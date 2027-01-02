"""Nightly personal signal ingestion adapters (GitHub stars & multi-track YouTube subtitles).

Note: LibreWolf/browser bookmarks are cleanly deferred to Milestone 24; this module
strictly does NOT access ``~/.librewolf`` or any browser profile directory.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import yaml
from pydantic import BaseModel, Field

from mypai.gateway.role_auth import sanitize_child_gateway_env
from mypai.ingest.ledger import SignalIngestLedger, utc_now_iso
from mypai.ingest.storage import StorageConfig

log = logging.getLogger(__name__)

DEFAULT_YTDLP_TIMEOUT_SECONDS = 120.0
DEFAULT_GITHUB_MAX_PAGES = 5

_VTT_TIMESTAMP_RE = re.compile(
    r"^\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}\s*-->\s*\d{1,2}:\d{2}(?::\d{2})?[.,]\d{3}"
)
_VTT_TAG_RE = re.compile(r"<[^>]+>")
_SAFE_SLUG_RE = re.compile(r"[^A-Za-z0-9._-]+")


class AdapterError(RuntimeError):
    """Operational error in a nightly ingestion adapter."""


class YouTubeTrack(BaseModel):
    """Single declarative YouTube subtitle track from ``youtube-tracks.yml``."""

    name: str = Field(min_length=1, max_length=80)
    urls: list[str] = Field(default_factory=list)
    languages: list[str] = Field(default_factory=lambda: ["en", "de"])
    max_items: int = Field(default=5, ge=1, le=50)
    output_subdir: str | None = None


class YouTubeTracksConfig(BaseModel):
    """Schema for ``$LIFEOS_CWD/USER/CONFIG/youtube-tracks.yml``."""

    tracks: list[YouTubeTrack] = Field(default_factory=list)


def _write_private_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(text, encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def load_youtube_tracks_config(path: Path) -> YouTubeTracksConfig:
    """Load and validate ``$LIFEOS_CWD/USER/CONFIG/youtube-tracks.yml``."""
    if not path.is_file():
        return YouTubeTracksConfig(tracks=[])
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise AdapterError(f"Failed to read YouTube tracks config {path}: {exc}") from exc
    if raw is None:
        return YouTubeTracksConfig(tracks=[])
    if not isinstance(raw, dict):
        raise AdapterError(f"YouTube tracks config {path} must be a YAML mapping")
    try:
        return YouTubeTracksConfig.model_validate(raw)
    except Exception as exc:
        raise AdapterError(f"Invalid YouTube tracks config {path}: {exc}") from exc


def parse_subtitle_text(raw_subtitle: str) -> str:
    """Convert VTT/SRT subtitle text into clean, deduplicated plain transcript lines."""
    lines: list[str] = []
    last_line = ""
    for raw_line in raw_subtitle.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        upper = line.upper()
        if upper.startswith("WEBVTT") or upper.startswith("KIND:") or upper.startswith("LANGUAGE:"):
            continue
        if upper.startswith("NOTE"):
            continue
        if line.isdigit():
            continue
        if _VTT_TIMESTAMP_RE.match(line):
            continue
        cleaned = _VTT_TAG_RE.sub("", line)
        cleaned = " ".join(cleaned.split())
        if not cleaned or cleaned == last_line:
            continue
        lines.append(cleaned)
        last_line = cleaned
    return "\n".join(lines).strip()


def _find_yt_dlp(env: Mapping[str, str]) -> str:
    override = (env.get("MYPAI_YT_DLP_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("yt-dlp", path=env.get("PATH"))
    if found:
        return found
    raise AdapterError("yt-dlp binary not found in PATH (install yt-dlp or set MYPAI_YT_DLP_BIN)")


def run_yt_dlp_subprocess(
    cmd: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float = DEFAULT_YTDLP_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
    """Run ``yt-dlp`` in a new process session and ``os.killpg`` the entire group on timeout."""
    safe_env = sanitize_child_gateway_env(env, role=None)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=safe_env,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired as exc:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()
        try:
            proc.wait(timeout=5.0)
        except subprocess.TimeoutExpired:
            pass
        raise AdapterError(f"yt-dlp timed out after {timeout_seconds:.0f}s") from exc
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def sync_youtube_tracks(
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    *,
    track_filter: str | None = None,
    dry_run: bool = False,
    timeout_seconds: float = DEFAULT_YTDLP_TIMEOUT_SECONDS,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Fetch subtitles across tracks declared in ``$LIFEOS_CWD/USER/CONFIG/youtube-tracks.yml``."""
    effective_env = os.environ if env is None else env
    now_dt = now or datetime.now(timezone.utc)
    tracks_cfg_path = storage.effective_youtube_tracks_path()
    tracks_cfg = load_youtube_tracks_config(tracks_cfg_path)

    selected = [
        t
        for t in tracks_cfg.tracks
        if track_filter is None or t.name.lower() == track_filter.strip().lower()
    ]
    if not selected:
        return {
            "config_path": str(tracks_cfg_path),
            "tracks_processed": 0,
            "videos_ingested": 0,
            "videos_skipped": 0,
            "errors": [],
            "dry_run": dry_run,
        }

    yt_dlp_bin = _find_yt_dlp(effective_env)
    out_base = storage.effective_knowledge_dir() / "youtube"
    videos_ingested = 0
    videos_skipped = 0
    errors: list[str] = []

    for track in selected:
        subdir = _SAFE_SLUG_RE.sub("-", (track.output_subdir or track.name).strip()) or "default"
        langs = ",".join(track.languages) if track.languages else "en,de"
        for url in track.urls:
            clean_url = url.strip()
            if not clean_url:
                continue
            with tempfile.TemporaryDirectory(prefix="mypai-ytdlp-") as tmp_dir_str:
                tmp_dir = Path(tmp_dir_str)
                cmd = [
                    yt_dlp_bin,
                    "--skip-download",
                    "--write-subs",
                    "--write-auto-subs",
                    "--sub-format",
                    "vtt/srt/best",
                    "--sub-langs",
                    langs,
                    "--playlist-end",
                    str(track.max_items),
                    "--ignore-errors",
                    "--no-warnings",
                    "--print-json",
                    "-o",
                    str(tmp_dir / "%(id)s.%(ext)s"),
                    clean_url,
                ]
                try:
                    proc = run_yt_dlp_subprocess(
                        cmd,
                        cwd=tmp_dir,
                        env=effective_env,
                        timeout_seconds=timeout_seconds,
                    )
                except AdapterError as exc:
                    errors.append(f"{track.name}: {exc}")
                    continue

                if proc.returncode != 0 and not proc.stdout.strip():
                    detail = (proc.stderr or "").strip()[:300]
                    errors.append(
                        f"{track.name} ({clean_url}): yt-dlp rc={proc.returncode} {detail}"
                    )
                    continue

                for line in proc.stdout.splitlines():
                    line = line.strip()
                    if not line.startswith("{"):
                        continue
                    try:
                        info = json.loads(line)
                    except ValueError:
                        continue
                    video_id = str(info.get("id") or "").strip()
                    if not video_id:
                        continue
                    ledger_key = f"youtube:{video_id}"
                    if ledger.get(ledger_key) is not None:
                        videos_skipped += 1
                        continue

                    sub_files = sorted(
                        p
                        for p in tmp_dir.glob(f"{video_id}.*")
                        if p.suffix.lower() in (".vtt", ".srt")
                    )
                    if not sub_files:
                        videos_skipped += 1
                        continue

                    transcript = parse_subtitle_text(
                        sub_files[0].read_text(encoding="utf-8", errors="replace")
                    )
                    if not transcript:
                        videos_skipped += 1
                        continue

                    title = str(info.get("title") or video_id).strip()
                    webpage_url = str(info.get("webpage_url") or clean_url).strip()
                    channel = str(info.get("channel") or info.get("uploader") or "").strip()
                    upload_date = str(info.get("upload_date") or "").strip()
                    sha = hashlib.sha256(transcript.encode("utf-8")).hexdigest()

                    md = (
                        f"# {title}\n\n"
                        f"- **Track:** `{track.name}`\n"
                        f"- **Video ID:** `{video_id}`\n"
                        f"- **Channel:** {channel or 'unknown'}\n"
                        f"- **Upload Date:** {upload_date or 'unknown'}\n"
                        f"- **URL:** {webpage_url}\n"
                        f"- **Ingested:** `{utc_now_iso(now_dt)}`\n\n"
                        f"## Transcript\n\n{transcript}\n"
                    )
                    target = out_base / subdir / f"{_SAFE_SLUG_RE.sub('_', video_id)}.md"
                    if not dry_run:
                        _write_private_text(target, md)
                        ledger.mark_processed(
                            ledger_key,
                            "youtube",
                            sha256=sha,
                            archive_path=target,
                            disposition="indexed",
                            now=now_dt,
                            meta={
                                "track": track.name,
                                "title": title[:160],
                                "url": webpage_url,
                                "subtitle_file": sub_files[0].name,
                            },
                        )
                    videos_ingested += 1

    return {
        "config_path": str(tracks_cfg_path),
        "tracks_processed": len(selected),
        "videos_ingested": videos_ingested,
        "videos_skipped": videos_skipped,
        "errors": errors,
        "dry_run": dry_run,
    }


def sync_github_stars(
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    *,
    username: str | None = None,
    max_pages: int = DEFAULT_GITHUB_MAX_PAGES,
    dry_run: bool = False,
    now: datetime | None = None,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Sync GitHub starred repositories into local Knowledge index with ledger deduplication."""
    effective_env = os.environ if env is None else env
    now_dt = now or datetime.now(timezone.utc)
    eff_user = (
        (username or "").strip()
        or (effective_env.get("MYPAI_GITHUB_USERNAME") or "").strip()
        or (storage.github_stars_username or "").strip()
    )
    if not eff_user:
        raise AdapterError(
            "GitHub username not configured (pass --username, set MYPAI_GITHUB_USERNAME, "
            "or set github_stars_username in storage.yml)"
        )

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "mypai-ingest/1.0",
    }
    gh_token = (effective_env.get("GITHUB_TOKEN") or "").strip()
    if gh_token:
        headers["Authorization"] = f"Bearer {gh_token}"

    owned = client is None
    http = client or httpx.Client(timeout=20.0)
    repos: list[dict[str, Any]] = []
    try:
        for page in range(1, max(1, int(max_pages)) + 1):
            url = f"https://api.github.com/users/{eff_user}/starred"
            try:
                resp = http.get(
                    url,
                    params={"per_page": "100", "page": str(page)},
                    headers=headers,
                    timeout=20.0,
                )
            except httpx.HTTPError as exc:
                raise AdapterError(f"GitHub stars request failed: {exc}") from exc
            if resp.status_code != 200:
                raise AdapterError(
                    f"GitHub stars API returned HTTP {resp.status_code}: {resp.text[:300]}"
                )
            page_items = resp.json()
            if not isinstance(page_items, list) or not page_items:
                break
            for item in page_items:
                if isinstance(item, dict) and item.get("full_name"):
                    repos.append(item)
            if len(page_items) < 100:
                break
    finally:
        if owned:
            http.close()

    new_count = 0
    updated_count = 0
    unchanged_count = 0
    normalized_records: list[dict[str, Any]] = []

    for repo in repos:
        full_name = str(repo.get("full_name") or "").strip()
        record = {
            "full_name": full_name,
            "html_url": str(repo.get("html_url") or ""),
            "description": str(repo.get("description") or "").strip(),
            "language": str(repo.get("language") or "").strip(),
            "topics": repo.get("topics") if isinstance(repo.get("topics"), list) else [],
            "stargazers_count": int(repo.get("stargazers_count") or 0),
            "pushed_at": str(repo.get("pushed_at") or ""),
        }
        normalized_records.append(record)
        digest = hashlib.sha256(
            json.dumps(record, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        ledger_key = f"github_star:{full_name}"
        existing = ledger.get(ledger_key)
        if existing is None:
            new_count += 1
        elif existing.sha256 != digest:
            updated_count += 1
        else:
            unchanged_count += 1
            continue

        if not dry_run:
            ledger.mark_processed(
                ledger_key,
                "github_stars",
                sha256=digest,
                disposition="indexed",
                now=now_dt,
                meta={"url": record["html_url"], "language": record["language"]},
            )

    out_dir = storage.effective_knowledge_dir() / "github-stars"
    jsonl_path = out_dir / "stars.jsonl"
    readme_path = out_dir / "README.md"
    if not dry_run and normalized_records:
        jsonl_text = (
            "\n".join(
                json.dumps(rec, sort_keys=True, ensure_ascii=False) for rec in normalized_records
            )
            + "\n"
        )
        _write_private_text(jsonl_path, jsonl_text)
        md_lines = [
            f"# GitHub Stars — `{eff_user}`",
            "",
            f"- **Synced:** `{utc_now_iso(now_dt)}`",
            f"- **Total:** {len(normalized_records)} (new: {new_count}, updated: {updated_count})",
            "",
        ]
        for rec in normalized_records:
            lang = f" [{rec['language']}]" if rec["language"] else ""
            desc = f" — {rec['description']}" if rec["description"] else ""
            md_lines.append(f"- [{rec['full_name']}]({rec['html_url']}){lang}{desc}")
        _write_private_text(readme_path, "\n".join(md_lines).rstrip() + "\n")

    return {
        "username": eff_user,
        "fetched": len(normalized_records),
        "new": new_count,
        "updated": updated_count,
        "unchanged": unchanged_count,
        "output_path": str(jsonl_path),
        "dry_run": dry_run,
    }


__all__ = [
    "DEFAULT_GITHUB_MAX_PAGES",
    "DEFAULT_YTDLP_TIMEOUT_SECONDS",
    "AdapterError",
    "YouTubeTrack",
    "YouTubeTracksConfig",
    "load_youtube_tracks_config",
    "parse_subtitle_text",
    "run_yt_dlp_subprocess",
    "sync_github_stars",
    "sync_youtube_tracks",
]
