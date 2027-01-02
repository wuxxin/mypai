"""Scheduled personal signal ingestion pipelines & scanner orchestrator.

Implements the 4 bulk/archive media & document pipelines plus 0-LLM Bodyscale /
Lossless WellTrack import using the shared ``SignalIngestLedger`` and settle+batch
safety invariants:

1. **Public Bibliothek (`bibliothek_dirs`)**: SHA-256 dedup -> ``LocalMediaClient.extract_document``
   (``xberg``) -> Knowledge index metadata (NEVER auto-deleted).
2. **Phone Camera (`device_camera_globs`)**: SHA-256 verification against ``private_pics_archive``
   -> copy/file if missing -> safe 6-month cleanup deletes synced phone copy ONLY when
   SHA-256 is verified present in archive AND ``age > camera_prune_days`` (180d) AND never on
   unverified ``baseline`` items.
3. **Phone Documents (`device_documents_globs`)**: ``xberg`` / Strata Vision -> private
   archive + Markdown sidecar.
4. **Screenshots (`screenshots_dir`)**: Strata Elastic Vision + ``llguidance`` JSON schema
   disposition (``keep_archive``, ``public_fun``, ``keep_active``, ``retry``,
   ``ephemeral_junk`` auto-deleted ONLY after ``screenshot_junk_ttl_days`` grace TTL).
5. **Bodyscale + Lossless WellTrack (`bodyscale_globs`)**: 0-LLM deterministic parser ->
   Gateway ``POST /v1/biofeedback/log`` with ledger dedup.
"""

from __future__ import annotations

import asyncio
import base64
import csv
import hashlib
import io
import json
import logging
import mimetypes
import os
import re
import shutil
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal, cast

import httpx

from mypai.defaults import normalize_router_base_url, resolve_gateway_token, resolve_gateway_url
from mypai.gateway.biofeedback import (
    WELLTRACK_BODY_PARTS,
    parse_bodyscale_transcript,
)
from mypai.http_clients import (
    RouterClient,
    build_gateway_headers,
    extract_openai_choice_text,
    strip_code_fence,
)
from mypai.ingest.ledger import (
    SignalIngestLedger,
    compute_sha256,
    parse_iso_utc,
    utc_now_iso,
)
from mypai.ingest.settle import (
    check_ledger_file_settled,
    chunk_feasible_blocks,
    format_batch_digest,
    is_ignored_ingest_path,
)
from mypai.ingest.storage import InitialScanMode, StorageConfig
from mypai.media_client import LocalMediaClient
from mypai.privacy import contains_private_path_cue

log = logging.getLogger(__name__)

ScreenshotDisposition = Literal[
    "keep_archive", "public_fun", "keep_active", "retry", "ephemeral_junk"
]
VALID_SCREENSHOT_DISPOSITIONS: frozenset[str] = frozenset(
    {"keep_archive", "public_fun", "keep_active", "retry", "ephemeral_junk"}
)

IMAGE_SUFFIXES: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".heic", ".heif", ".tif", ".tiff"}
)
VIDEO_SUFFIXES: frozenset[str] = frozenset({".mp4", ".mov", ".mkv", ".webm", ".m4v", ".3gp"})
DOCUMENT_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pdf",
        ".docx",
        ".doc",
        ".odt",
        ".rtf",
        ".txt",
        ".md",
        ".html",
        ".htm",
        ".epub",
        ".pptx",
        ".xlsx",
        ".csv",
        ".json",
    }
)

SCREENSHOT_VISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "disposition": {
            "type": "string",
            "enum": ["keep_archive", "public_fun", "keep_active", "retry", "ephemeral_junk"],
        },
        "title": {"type": "string", "minLength": 1, "maxLength": 160},
        "tags": {
            "type": "array",
            "maxItems": 8,
            "items": {"type": "string", "minLength": 1, "maxLength": 40},
        },
        "category": {
            "type": "string",
            "enum": ["receipt", "code", "ui", "meme", "chat", "reference", "junk", "other"],
        },
        "reason": {"type": "string", "maxLength": 300},
        "contains_pii": {"type": "boolean"},
    },
    "required": ["disposition", "title", "tags", "category", "reason", "contains_pii"],
    "additionalProperties": False,
}

DOC_VISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 160},
        "summary": {"type": "string", "maxLength": 2000},
        "extracted_text": {"type": "string", "maxLength": 16000},
        "tags": {"type": "array", "maxItems": 8, "items": {"type": "string"}},
    },
    "required": ["title", "summary", "extracted_text", "tags"],
    "additionalProperties": False,
}

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_WEIGHT_COL_KEYS = ("weight_kg", "weight", "gewicht", "gewicht_kg", "body_weight", "mass_kg")
_FAT_COL_KEYS = ("body_fat_pct", "body_fat", "fat_pct", "fat", "korperfett", "koerperfett")
_MUSCLE_COL_KEYS = ("muscle_mass_kg", "muscle_kg", "muscle", "muskelmasse", "muskelmasse_kg")
_MIND_COL_KEYS = ("mind", "mood", "mind_score")
_BODY_COL_KEYS = ("body", "pain", "pain_level", "body_score", "intensity")
_REGION_COL_KEYS = ("regions", "body_parts", "body_part", "region")
_NOTE_COL_KEYS = ("note", "notes", "comment", "memo")
_TS_COL_KEYS = ("ts", "timestamp", "date", "datetime", "recorded_at", "time")


@dataclass(frozen=True)
class ScreenshotClassification:
    """Validated screenshot triage result from Strata Elastic Vision + ``llguidance``."""

    disposition: ScreenshotDisposition
    title: str
    tags: tuple[str, ...]
    category: str
    reason: str
    contains_pii: bool = True


@dataclass
class ScanReport:
    """Structured result from ``scan_personal_signals``."""

    roots_baselined: list[str] = field(default_factory=list)
    counts_by_root: dict[str, dict[str, int]] = field(default_factory=dict)
    deferred_count: int = 0
    batch_digest: str = ""
    notified: bool = False
    dry_run: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "roots_baselined": list(self.roots_baselined),
            "counts_by_root": {k: dict(v) for k, v in self.counts_by_root.items()},
            "deferred_count": self.deferred_count,
            "batch_digest": self.batch_digest,
            "notified": self.notified,
            "dry_run": self.dry_run,
        }


DocumentExtractor = Callable[[Path], Awaitable[dict[str, Any]]]
ScreenshotClassifier = Callable[[Path], Awaitable[ScreenshotClassification]]
DocumentVisionExtractor = Callable[[Path], Awaitable[dict[str, Any]]]


def _inc(counts: dict[str, dict[str, int]], root_kind: str, bucket: str, n: int = 1) -> None:
    counts.setdefault(root_kind, {})[bucket] = counts.get(root_kind, {}).get(bucket, 0) + n


def _safe_filename(name: str) -> str:
    cleaned = _SAFE_NAME_RE.sub("_", name.strip())
    return cleaned or "file"


def _copy_preserving_metadata(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(f".{dst.name}.copy.tmp")
    shutil.copy2(src, tmp)
    os.replace(tmp, dst)
    return dst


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


def _file_age_days(path: Path, now: datetime) -> float:
    st = path.stat()
    mtime_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    return max(0.0, (now - mtime_dt).total_seconds() / 86400.0)


def _iter_root_files(root: Path) -> list[Path]:
    if not root.exists():
        return []
    if root.is_file():
        return [] if is_ignored_ingest_path(root) else [root.resolve()]
    files: list[Path] = []
    for candidate in sorted(root.rglob("*")):
        if is_ignored_ingest_path(candidate, root):
            continue
        try:
            if candidate.is_file():
                files.append(candidate.resolve())
        except OSError:
            continue
    return files


def _build_archive_sha_index(archive_dir: Path) -> dict[str, Path]:
    """Scan *archive_dir* into a ``sha256 -> Path`` map for verified camera deduplication."""
    index: dict[str, Path] = {}
    if not archive_dir.is_dir():
        return index
    for candidate in _iter_root_files(archive_dir):
        try:
            sha = compute_sha256(candidate)
        except OSError:
            continue
        index.setdefault(sha, candidate)
    return index


def _target_archive_path(archive_root: Path, src: Path, sha256: str) -> Path:
    st = src.stat()
    dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
    subdir = archive_root / f"{dt.year:04d}" / f"{dt.month:02d}"
    candidate = subdir / src.name
    if candidate.exists():
        try:
            if compute_sha256(candidate) == sha256:
                return candidate
        except OSError:
            pass
        candidate = subdir / f"{src.stem}_{sha256[:8]}{src.suffix}"
    return candidate


def parse_screenshot_classification(raw_text: str) -> ScreenshotClassification:
    """Strictly parse Strata Vision ``llguidance`` JSON; any defect fails closed to ``retry``."""
    cleaned = strip_code_fence(raw_text)
    if not cleaned:
        return ScreenshotClassification(
            disposition="retry",
            title="Unclassified screenshot",
            tags=(),
            category="other",
            reason="Empty classifier response",
            contains_pii=True,
        )
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return ScreenshotClassification(
            disposition="retry",
            title="Unclassified screenshot",
            tags=(),
            category="other",
            reason=f"Invalid JSON: {exc.msg}",
            contains_pii=True,
        )
    if not isinstance(parsed, dict):
        return ScreenshotClassification(
            disposition="retry",
            title="Unclassified screenshot",
            tags=(),
            category="other",
            reason="Non-object JSON response",
            contains_pii=True,
        )
    disp = str(parsed.get("disposition") or "").strip().lower()
    if disp not in VALID_SCREENSHOT_DISPOSITIONS:
        return ScreenshotClassification(
            disposition="retry",
            title="Unclassified screenshot",
            tags=(),
            category="other",
            reason=f"Unknown disposition {disp!r}",
            contains_pii=True,
        )
    title = str(parsed.get("title") or "Screenshot").strip()[:160] or "Screenshot"
    raw_tags = parsed.get("tags")
    tags = tuple(
        str(t).strip().lower()[:40]
        for t in (raw_tags if isinstance(raw_tags, list) else [])
        if str(t).strip()
    )[:8]
    category = str(parsed.get("category") or "other").strip().lower()
    if category not in {"receipt", "code", "ui", "meme", "chat", "reference", "junk", "other"}:
        category = "other"
    reason = str(parsed.get("reason") or "").strip()[:300]
    contains_pii = bool(parsed.get("contains_pii", True))
    # Fail-closed privacy downgrade: never route PII-bearing screenshots to public_fun!
    final_disp: ScreenshotDisposition = (
        "keep_archive"
        if (disp == "public_fun" and contains_pii)
        else cast(ScreenshotDisposition, disp)
    )
    return ScreenshotClassification(
        disposition=final_disp,
        title=title,
        tags=tags,
        category=category,
        reason=reason,
        contains_pii=contains_pii,
    )


async def classify_screenshot_strata(
    path: Path,
    *,
    router_base_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    timeout_seconds: float = 45.0,
) -> ScreenshotClassification:
    """Classify *path* via Strata Elastic Vision + ``llguidance`` strict JSON schema."""
    mime, _ = mimetypes.guess_type(path.name)
    img_mime = mime if (mime and mime.startswith("image/")) else "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    data_uri = f"data:{img_mime};base64,{b64}"

    body: dict[str, Any] = {
        "model": "chat",
        "temperature": 0.0,
        "max_tokens": 512,
        "messages": [
            {
                "role": "system",
                "content": (
                    "You triage personal desktop screenshots into one disposition: "
                    "keep_archive (useful receipt/reference/code/chat to archive with tags), "
                    "public_fun (strictly non-PII meme or funny image safe for a public folder), "
                    "keep_active (still needed in active screenshots dir), "
                    "retry (unclear or unreadable), or "
                    "ephemeral_junk (accidental/blank/transient UI capture safe to delete after TTL). "
                    "Set contains_pii=true whenever names, emails, keys, private paths, or chats appear."
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Classify screenshot `{path.name}` as strict JSON."},
                    {"type": "image_url", "image_url": {"url": data_uri}},
                ],
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "ScreenshotClassification",
                "strict": True,
                "schema": SCREENSHOT_VISION_SCHEMA,
            },
        },
    }
    try:
        async with RouterClient(
            base_url=normalize_router_base_url(router_base_url),
            client_id="mypai-ingest",
            timeout=timeout_seconds,
            client=http_client,
        ) as router:
            payload, _ = await router.chat_completions(body, timeout=timeout_seconds)
        raw = extract_openai_choice_text(payload)
        result = parse_screenshot_classification(raw)
        if result.disposition == "public_fun" and (
            contains_private_path_cue(path.name) or contains_private_path_cue(result.reason)
        ):
            return ScreenshotClassification(
                disposition="keep_archive",
                title=result.title,
                tags=result.tags,
                category=result.category,
                reason=f"Downgraded from public_fun due to private cue ({result.reason})",
                contains_pii=True,
            )
        return result
    except Exception as exc:
        log.warning("Strata screenshot vision classification failed for %s: %s", path.name, exc)
        return ScreenshotClassification(
            disposition="retry",
            title=path.stem,
            tags=(),
            category="other",
            reason=f"Vision classifier error: {exc}",
            contains_pii=True,
        )


async def extract_document_via_vision(
    path: Path,
    *,
    router_base_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    timeout_seconds: float = 60.0,
) -> dict[str, Any]:
    """Extract text & summary from a scanned document image via Strata Vision."""
    mime, _ = mimetypes.guess_type(path.name)
    img_mime = mime if (mime and mime.startswith("image/")) else "image/jpeg"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    body: dict[str, Any] = {
        "model": "chat",
        "temperature": 0.0,
        "max_tokens": 1500,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Extract clean Markdown text, a short title, a concise summary, and up to 8 "
                    "tags from this scanned document image."
                ),
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Extract document `{path.name}` as JSON."},
                    {"type": "image_url", "image_url": {"url": f"data:{img_mime};base64,{b64}"}},
                ],
            },
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "DocumentVisionExtract",
                "strict": True,
                "schema": DOC_VISION_SCHEMA,
            },
        },
    }
    async with RouterClient(
        base_url=normalize_router_base_url(router_base_url),
        client_id="mypai-ingest",
        timeout=timeout_seconds,
        client=http_client,
    ) as router:
        payload, _ = await router.chat_completions(body, timeout=timeout_seconds)
    raw = strip_code_fence(extract_openai_choice_text(payload))
    parsed = json.loads(raw)
    return {
        "title": str(parsed.get("title") or path.stem),
        "text": str(parsed.get("extracted_text") or ""),
        "summary": str(parsed.get("summary") or ""),
        "tags": parsed.get("tags") if isinstance(parsed.get("tags"), list) else [],
        "mime_type": img_mime,
    }


def _to_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    text = str(raw).strip().replace(",", ".")
    if not text:
        return None
    text = re.sub(r"\s*(?:kg|%|lb|lbs)$", "", text, flags=re.IGNORECASE).strip()
    try:
        return float(text)
    except ValueError:
        return None


def _to_int(raw: Any) -> int | None:
    val = _to_float(raw)
    if val is None:
        return None
    return int(round(val))


def _first_field(mapping: Mapping[str, Any], keys: Sequence[str]) -> Any:
    lowered = {str(k).strip().lower(): v for k, v in mapping.items()}
    for key in keys:
        if key in lowered and lowered[key] not in (None, ""):
            return lowered[key]
    return None


def _normalize_regions(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = [p.strip().lower() for p in re.split(r"[;,|]+", raw) if p.strip()]
    elif isinstance(raw, list):
        parts = [str(p).strip().lower() for p in raw if str(p).strip()]
    else:
        return []
    out: list[str] = []
    for p in parts:
        if p in WELLTRACK_BODY_PARTS or p:
            if p not in out:
                out.append(p)
    return out


def _normalize_bio_record(raw: Mapping[str, Any], *, default_source: str) -> dict[str, Any] | None:
    weight_kg = _to_float(_first_field(raw, _WEIGHT_COL_KEYS))
    body_fat_pct = _to_float(_first_field(raw, _FAT_COL_KEYS))
    muscle_mass_kg = _to_float(_first_field(raw, _MUSCLE_COL_KEYS))
    mind = _to_int(_first_field(raw, _MIND_COL_KEYS))
    body = _to_int(_first_field(raw, _BODY_COL_KEYS))
    regions = _normalize_regions(_first_field(raw, _REGION_COL_KEYS))
    note_raw = _first_field(raw, _NOTE_COL_KEYS)
    ts_raw = _first_field(raw, _TS_COL_KEYS)

    # Validate bounds matching BioFeedbackLogRequest
    if weight_kg is not None and not (20.0 < weight_kg < 400.0):
        weight_kg = None
    if body_fat_pct is not None and not (1.0 <= body_fat_pct <= 75.0):
        body_fat_pct = None
    if muscle_mass_kg is not None and not (5.0 < muscle_mass_kg < 200.0):
        muscle_mass_kg = None
    if mind is not None and (mind == 0 or not (-3 <= mind <= 3)):
        mind = None
    if body is not None and not (0 <= body <= 5):
        body = None

    if all(v is None for v in (weight_kg, body_fat_pct, muscle_mass_kg, mind, body)):
        return None

    # Lossless WellTrack extra metadata preservation in note suffix when extra fields exist
    known_keys = {
        *_WEIGHT_COL_KEYS,
        *_FAT_COL_KEYS,
        *_MUSCLE_COL_KEYS,
        *_MIND_COL_KEYS,
        *_BODY_COL_KEYS,
        *_REGION_COL_KEYS,
        *_NOTE_COL_KEYS,
        *_TS_COL_KEYS,
    }
    extras = {
        str(k): v
        for k, v in raw.items()
        if str(k).strip().lower() not in known_keys and v not in (None, "", [])
    }
    note_parts: list[str] = []
    if note_raw is not None and str(note_raw).strip():
        note_parts.append(str(note_raw).strip())
    if ts_raw is not None and str(ts_raw).strip():
        note_parts.append(f"recorded_at={str(ts_raw).strip()}")
    if extras:
        note_parts.append(
            "welltrack_extra=" + json.dumps(extras, sort_keys=True, ensure_ascii=False)
        )
    note = " | ".join(note_parts)[:1000]

    payload: dict[str, Any] = {
        "source": str(raw.get("source") or default_source)[:64],
        "note": note,
    }
    if weight_kg is not None:
        payload["weight_kg"] = round(weight_kg, 2)
    if body_fat_pct is not None:
        payload["body_fat_pct"] = round(body_fat_pct, 2)
    if muscle_mass_kg is not None:
        payload["muscle_mass_kg"] = round(muscle_mass_kg, 2)
    if mind is not None:
        payload["mind"] = mind
    if body is not None:
        payload["body"] = body
    if regions:
        payload["regions"] = regions

    dedup_basis = json.dumps(
        {
            "ts": str(ts_raw or ""),
            "weight_kg": payload.get("weight_kg"),
            "body_fat_pct": payload.get("body_fat_pct"),
            "muscle_mass_kg": payload.get("muscle_mass_kg"),
            "mind": payload.get("mind"),
            "body": payload.get("body"),
            "regions": payload.get("regions", []),
            "note": note,
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    payload["_record_hash"] = hashlib.sha256(dedup_basis.encode("utf-8")).hexdigest()
    return payload


def parse_bodyscale_and_welltrack_file(path: Path) -> list[dict[str, Any]]:
    """Deterministic 0-LLM parser for Bodyscale CSV/JSON/TXT and lossless WellTrack exports."""
    raw_text = path.read_text(encoding="utf-8", errors="replace").strip()
    if not raw_text:
        return []

    suffix = path.suffix.lower()
    is_welltrack = "welltrack" in path.name.lower()
    default_source = "ingest:welltrack" if is_welltrack else "ingest:bodyscale"
    records: list[dict[str, Any]] = []

    if suffix == ".jsonl":
        for line in raw_text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue
            if isinstance(obj, Mapping):
                norm = _normalize_bio_record(obj, default_source=default_source)
                if norm is not None:
                    records.append(norm)
        return records

    if suffix == ".json":
        try:
            data = json.loads(raw_text)
        except ValueError:
            return []
        items: list[Any]
        if isinstance(data, list):
            items = data
        elif isinstance(data, dict):
            for key in ("entries", "records", "measurements", "items", "logs"):
                if isinstance(data.get(key), list):
                    items = data[key]
                    break
            else:
                items = [data]
        else:
            items = []
        for item in items:
            if isinstance(item, Mapping):
                norm = _normalize_bio_record(item, default_source=default_source)
                if norm is not None:
                    records.append(norm)
        return records

    if suffix == ".csv":
        sample = raw_text[:2048]
        delimiter = ";" if sample.count(";") > sample.count(",") else ","
        reader = csv.DictReader(io.StringIO(raw_text), delimiter=delimiter)
        for row in reader:
            if not row:
                continue
            norm = _normalize_bio_record(row, default_source=default_source)
            if norm is not None:
                records.append(norm)
        return records

    # Plain-text shorthand fallback (0-LLM via biofeedback.parse_bodyscale_transcript)
    for line in raw_text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parsed_req = parse_bodyscale_transcript(line, source=default_source)
        if parsed_req is not None:
            norm = _normalize_bio_record(
                parsed_req.model_dump(exclude_none=True),
                default_source=default_source,
            )
            if norm is not None:
                records.append(norm)
    return records


def _post_biofeedback_record(
    record: Mapping[str, Any],
    *,
    gateway_url: str,
    token: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    payload = {k: v for k, v in record.items() if not k.startswith("_")}
    headers = build_gateway_headers(bearer_token=token)
    url = f"{gateway_url.rstrip('/')}/v1/biofeedback/log"
    if client is not None:
        resp = client.post(url, json=payload, headers=headers, timeout=15.0)
    else:
        with httpx.Client(timeout=15.0) as owned:
            resp = owned.post(url, json=payload, headers=headers)
    if resp.status_code >= 400:
        raise RuntimeError(f"POST /v1/biofeedback/log HTTP {resp.status_code}: {resp.text[:300]}")
    try:
        data = resp.json()
    except ValueError:
        return {"ok": True}
    return data if isinstance(data, dict) else {"ok": True}


def _send_batch_digest_inform(
    digest: str,
    *,
    gateway_url: str,
    token: str,
    client: httpx.Client | None = None,
) -> bool:
    if not digest or not token:
        return False
    headers = build_gateway_headers(bearer_token=token)
    url = f"{gateway_url.rstrip('/')}/v1/informs"
    payload = {
        "title": "Personal Signal Ingest Batch",
        "body": digest,
        "tier": "info",
        "urgency": "low",
        "source": "ingest",
    }
    try:
        if client is not None:
            resp = client.post(url, json=payload, headers=headers, timeout=15.0)
        else:
            with httpx.Client(timeout=15.0) as owned:
                resp = owned.post(url, json=payload, headers=headers)
        return resp.status_code < 400
    except httpx.HTTPError as exc:
        log.warning("Could not send ingest batch digest inform: %s", exc)
        return False


def baseline_root(
    ledger: SignalIngestLedger,
    root_kind: str,
    root_path: Path,
    *,
    mode: InitialScanMode = "baseline_only",
    now: datetime | None = None,
) -> int:
    """Record existing files under *root_path* in the ledger without notifications or deletes."""
    now_dt = now or datetime.now(timezone.utc)
    resolved_root = root_path.expanduser().resolve()
    root_key = f"{root_kind}:{resolved_root}"
    files = _iter_root_files(resolved_root)
    count = 0
    if mode == "baseline_only":
        for path in files:
            try:
                st = path.stat()
                sha = compute_sha256(path)
            except OSError:
                continue
            if ledger.get(path) is None:
                ledger.mark_baseline(
                    path,
                    root_kind,
                    sha256=sha,
                    mtime_ns=st.st_mtime_ns,
                    size_bytes=st.st_size,
                    now=now_dt,
                )
            count += 1
    else:
        # gradual_backfill: record root as initialized in gradual_backfill mode so subsequent
        # scans process bounded blocks with zero destructive deletes on legacy backlog.
        for path in files:
            try:
                st = path.stat()
            except OSError:
                continue
            if ledger.get(path) is None:
                mtime_dt = datetime.fromtimestamp(st.st_mtime, tz=timezone.utc)
                ledger.upsert_seen(
                    path,
                    root_kind,
                    mtime_ns=st.st_mtime_ns,
                    size_bytes=st.st_size,
                    now=mtime_dt,
                    meta={"legacy_backfill": True},
                )
            count += 1

    ledger.mark_root_baselined(root_key, root_kind, mode, count, now=now_dt)
    return count


def baseline_configured_roots(
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    *,
    root_filter: str | None = None,
    mode: InitialScanMode | None = None,
    now: datetime | None = None,
) -> dict[str, int]:
    """Baseline all configured roots (or a single *root_filter*) safely."""
    eff_mode = mode or storage.initial_scan
    results: dict[str, int] = {}
    targets = _configured_scan_targets(storage, root_filter=root_filter)
    for root_kind, root_path in targets:
        cnt = baseline_root(ledger, root_kind, root_path, mode=eff_mode, now=now)
        results[f"{root_kind}:{root_path}"] = cnt
    return results


def _configured_scan_targets(
    storage: StorageConfig,
    *,
    root_filter: str | None = None,
) -> list[tuple[str, Path]]:
    targets: list[tuple[str, Path]] = []
    if root_filter in (None, "bibliothek"):
        for d in storage.bibliothek_dirs:
            if d.exists():
                targets.append(("bibliothek", d.resolve()))
    if root_filter in (None, "device_camera"):
        for d in storage.resolve_camera_roots():
            targets.append(("device_camera", d))
    if root_filter in (None, "device_documents"):
        for d in storage.resolve_document_roots():
            targets.append(("device_documents", d))
    if root_filter in (None, "screenshots") and storage.screenshots_dir is not None:
        if storage.screenshots_dir.exists():
            targets.append(("screenshots", storage.screenshots_dir.resolve()))
    if root_filter in (None, "bodyscale"):
        for p in storage.resolve_bodyscale_paths():
            targets.append(("bodyscale", p))
    return targets


async def _default_document_extractor(path: Path) -> dict[str, Any]:
    client = LocalMediaClient()
    return await client.extract_document(str(path), content_format="markdown")


async def _process_bibliothek_file(
    path: Path,
    sha256: str,
    *,
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    doc_extractor: DocumentExtractor,
    now: datetime,
    dry_run: bool,
) -> str:
    """Pipeline 1: Public Bibliothek (NEVER auto-deleted)."""
    existing_same_sha = ledger.find_by_sha256(
        sha256, root_kind="bibliothek", statuses=("processed",)
    )
    if existing_same_sha and any(e.path != str(path) for e in existing_same_sha):
        if not dry_run:
            ledger.mark_processed(
                path,
                "bibliothek",
                sha256=sha256,
                archive_path=existing_same_sha[0].archive_path,
                disposition="duplicate_skipped",
                status="skipped",
                now=now,
            )
        return "skipped"

    extracted = await doc_extractor(path)
    knowledge_dir = storage.effective_knowledge_dir() / "bibliothek"
    index_path = knowledge_dir / f"{sha256[:16]}.json"
    record = {
        "source_path": str(path),
        "filename": path.name,
        "sha256": sha256,
        "mime_type": extracted.get("mime_type"),
        "total_chars": int(extracted.get("total_chars") or len(str(extracted.get("text") or ""))),
        "tables_count": int(extracted.get("tables_count") or 0),
        "metadata": extracted.get("metadata")
        if isinstance(extracted.get("metadata"), dict)
        else {},
        "excerpt": str(extracted.get("text") or "")[:4000],
        "indexed_at": utc_now_iso(now),
    }
    if not dry_run:
        _write_private_text(index_path, json.dumps(record, indent=2, ensure_ascii=False) + "\n")
        ledger.mark_processed(
            path,
            "bibliothek",
            sha256=sha256,
            archive_path=index_path,
            disposition="indexed",
            now=now,
            meta={"total_chars": record["total_chars"]},
        )
    return "processed"


def _process_camera_file(
    path: Path,
    sha256: str,
    *,
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    archive_sha_index: dict[str, Path],
    now: datetime,
    dry_run: bool,
) -> str:
    """Pipeline 2: Phone Camera -> verified copy into private_pics_archive."""
    archive_root = storage.private_pics_archive
    if archive_root is None:
        raise ValueError("private_pics_archive is not configured in storage.yml")

    existing_archive = archive_sha_index.get(sha256)
    if existing_archive is not None and existing_archive.is_file():
        # Verify on-disk hash before trusting archive entry
        if compute_sha256(existing_archive) == sha256:
            if not dry_run:
                ledger.mark_processed(
                    path,
                    "device_camera",
                    sha256=sha256,
                    archive_path=existing_archive,
                    disposition="already_archived",
                    now=now,
                )
            return "processed"

    target = _target_archive_path(archive_root, path, sha256)
    if not dry_run:
        _copy_preserving_metadata(path, target)
        copied_sha = compute_sha256(target)
        if copied_sha != sha256:
            target.unlink(missing_ok=True)
            raise RuntimeError(f"Camera archive SHA-256 verification failed for {path.name}")
        archive_sha_index[sha256] = target.resolve()
        ledger.mark_processed(
            path,
            "device_camera",
            sha256=sha256,
            archive_path=target,
            disposition="archived",
            now=now,
        )
    return "processed"


def prune_verified_camera_copies(
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Safe 6-month phone camera cleanup (ONLY when verified in archive AND age > camera_prune_days).

    Strict safety invariants:
    - NEVER deletes ``baseline``-only items unless independently verified archived & transitioned.
    - NEVER deletes items flagged ``legacy_backfill=True``.
    - Re-computes SHA-256 of the archive copy on disk before unlinking the synced phone copy.
    - Refuses to unlink if ``archive_path`` resolves to the same path as the source file.
    """
    now_dt = now or datetime.now(timezone.utc)
    pruned: list[str] = []
    prune_days = float(storage.camera_prune_days)

    candidates = ledger.list_entries(root_kind="device_camera", status="processed", limit=10_000)
    for entry in candidates:
        if entry.meta.get("baseline_only") or entry.meta.get("legacy_backfill"):
            continue
        if not entry.archive_path or not entry.sha256:
            continue
        src_path = Path(entry.path)
        archive_path = Path(entry.archive_path)
        if not src_path.is_file() or not archive_path.is_file():
            continue
        try:
            if src_path.resolve() == archive_path.resolve():
                continue
            age_days = _file_age_days(src_path, now_dt)
            if age_days <= prune_days:
                continue
            if compute_sha256(archive_path) != entry.sha256:
                continue
            if compute_sha256(src_path) != entry.sha256:
                continue
        except OSError:
            continue

        if not dry_run:
            src_path.unlink()
            ledger.mark_deleted(
                src_path,
                disposition="pruned_verified_180d",
                now=now_dt,
                meta={"pruned_age_days": round(age_days, 1), "verified_archive": str(archive_path)},
            )
        pruned.append(str(src_path))
    return pruned


async def _process_phone_document_file(
    path: Path,
    sha256: str,
    *,
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    doc_extractor: DocumentExtractor,
    doc_vision_extractor: DocumentVisionExtractor,
    now: datetime,
    dry_run: bool,
) -> str:
    """Pipeline 3: Phone Documents -> xberg or Strata Vision -> private archive + sidecar."""
    existing_same_sha = ledger.find_by_sha256(
        sha256, root_kind="device_documents", statuses=("processed",)
    )
    if existing_same_sha and any(e.path != str(path) for e in existing_same_sha):
        if not dry_run:
            ledger.mark_processed(
                path,
                "device_documents",
                sha256=sha256,
                archive_path=existing_same_sha[0].archive_path,
                disposition="duplicate_skipped",
                status="skipped",
                now=now,
            )
        return "skipped"

    if path.suffix.lower() in IMAGE_SUFFIXES:
        extracted = await doc_vision_extractor(path)
    else:
        extracted = await doc_extractor(path)

    archive_root = storage.effective_docs_archive_dir()
    target = _target_archive_path(archive_root, path, sha256)
    sidecar = target.with_suffix(target.suffix + ".md")

    title = str(extracted.get("title") or path.stem)
    body_text = str(extracted.get("text") or "").strip()
    summary = str(extracted.get("summary") or "").strip()
    md_lines = [
        f"# {title}",
        "",
        f"- **Source:** `{path.name}`",
        f"- **SHA-256:** `{sha256}`",
        f"- **Archived:** `{utc_now_iso(now)}`",
    ]
    if summary:
        md_lines.extend(["", "## Summary", "", summary])
    if body_text:
        md_lines.extend(["", "## Extracted Content", "", body_text])
    md_content = "\n".join(md_lines).rstrip() + "\n"

    if not dry_run:
        _copy_preserving_metadata(path, target)
        _write_private_text(sidecar, md_content)
        ledger.mark_processed(
            path,
            "device_documents",
            sha256=sha256,
            archive_path=target,
            disposition="archived_doc",
            now=now,
            meta={"sidecar_path": str(sidecar)},
        )
    return "processed"


async def _process_screenshot_file(
    path: Path,
    sha256: str,
    *,
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    screenshot_classifier: ScreenshotClassifier,
    now: datetime,
    dry_run: bool,
) -> str:
    """Pipeline 4: Screenshots -> Strata Elastic Vision + llguidance disposition."""
    classification = await screenshot_classifier(path)
    disp = classification.disposition

    if disp == "retry":
        if not dry_run:
            ledger.mark_retry(
                path,
                "screenshots",
                error=classification.reason or "Classifier requested retry",
                sha256=sha256,
                disposition="retry",
                now=now,
                meta={"category": classification.category},
            )
        return "retry"

    if disp == "keep_archive":
        archive_root = storage.effective_screenshots_archive_dir()
        month_dir = archive_root / _safe_filename(classification.category) / now.strftime("%Y-%m")
        dest = month_dir / path.name
        if dest.exists() and compute_sha256(dest) != sha256:
            dest = month_dir / f"{path.stem}_{sha256[:8]}{path.suffix}"
        tags_sidecar = dest.with_name(f"{dest.name}.tags.json")
        sidecar_payload = {
            "title": classification.title,
            "tags": list(classification.tags),
            "category": classification.category,
            "reason": classification.reason,
            "contains_pii": classification.contains_pii,
            "sha256": sha256,
            "classified_at": utc_now_iso(now),
            "original_path": str(path),
        }
        if not dry_run:
            _copy_preserving_metadata(path, dest)
            _write_private_text(
                tags_sidecar, json.dumps(sidecar_payload, indent=2, ensure_ascii=False) + "\n"
            )
            ledger.mark_processed(
                path,
                "screenshots",
                sha256=sha256,
                archive_path=dest,
                disposition="keep_archive",
                now=now,
                meta={
                    "tags": list(classification.tags),
                    "category": classification.category,
                    "tags_sidecar": str(tags_sidecar),
                },
            )
        return "processed"

    if disp == "public_fun":
        if storage.public_fun_pics_dir is None or classification.contains_pii:
            # Downgrade safely to keep_active if public_fun_pics_dir is unconfigured or PII present
            if not dry_run:
                ledger.mark_processed(
                    path,
                    "screenshots",
                    sha256=sha256,
                    disposition="keep_active",
                    now=now,
                    meta={"downgraded_from": "public_fun", "reason": classification.reason},
                )
            return "processed"
        dest = storage.public_fun_pics_dir / path.name
        if dest.exists() and compute_sha256(dest) != sha256:
            dest = storage.public_fun_pics_dir / f"{path.stem}_{sha256[:8]}{path.suffix}"
        if not dry_run:
            _copy_preserving_metadata(path, dest)
            ledger.mark_processed(
                path,
                "screenshots",
                sha256=sha256,
                archive_path=dest,
                disposition="public_fun",
                now=now,
                meta={"tags": list(classification.tags), "title": classification.title},
            )
        return "processed"

    if disp == "ephemeral_junk":
        # Never delete immediately: record junk_marked_at and wait for screenshot_junk_ttl_days!
        if not dry_run:
            ledger.mark_processed(
                path,
                "screenshots",
                sha256=sha256,
                disposition="ephemeral_junk",
                now=now,
                meta={
                    "junk_marked_at": utc_now_iso(now),
                    "reason": classification.reason,
                    "title": classification.title,
                },
            )
        return "processed"

    # keep_active
    if not dry_run:
        ledger.mark_processed(
            path,
            "screenshots",
            sha256=sha256,
            disposition="keep_active",
            now=now,
            meta={"tags": list(classification.tags), "title": classification.title},
        )
    return "processed"


def prune_expired_junk_screenshots(
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    *,
    now: datetime | None = None,
    dry_run: bool = False,
) -> list[str]:
    """Auto-delete ``ephemeral_junk`` screenshots ONLY after ``screenshot_junk_ttl_days`` grace TTL."""
    now_dt = now or datetime.now(timezone.utc)
    ttl = timedelta(days=int(storage.screenshot_junk_ttl_days))
    pruned: list[str] = []

    entries = ledger.list_entries(
        root_kind="screenshots",
        status="processed",
        disposition="ephemeral_junk",
        limit=10_000,
    )
    for entry in entries:
        if entry.meta.get("baseline_only") or entry.meta.get("legacy_backfill"):
            continue
        marked_at = parse_iso_utc(str(entry.meta.get("junk_marked_at") or entry.processed_at or ""))
        if marked_at is None or (now_dt - marked_at) < ttl:
            continue
        target = Path(entry.path)
        if not target.is_file():
            continue
        if not dry_run:
            target.unlink()
            ledger.mark_deleted(
                target,
                disposition="ephemeral_junk_pruned",
                now=now_dt,
                meta={"ttl_days": storage.screenshot_junk_ttl_days},
            )
        pruned.append(str(target))
    return pruned


def _process_bodyscale_file(
    path: Path,
    sha256: str,
    *,
    ledger: SignalIngestLedger,
    gateway_url: str,
    token: str,
    gateway_client: httpx.Client | None,
    now: datetime,
    dry_run: bool,
) -> int:
    """0-LLM Bodyscale / Lossless WellTrack import -> POST /v1/biofeedback/log with ledger dedup."""
    records = parse_bodyscale_and_welltrack_file(path)
    posted = 0
    for rec in records:
        rec_hash = str(rec.get("_record_hash") or "")
        rec_key = f"bodyscale_record:{rec_hash}"
        if rec_hash and ledger.get(rec_key) is not None:
            continue
        if not dry_run:
            _post_biofeedback_record(
                rec,
                gateway_url=gateway_url,
                token=token,
                client=gateway_client,
            )
            if rec_hash:
                ledger.mark_processed(
                    rec_key,
                    "bodyscale_record",
                    sha256=rec_hash,
                    disposition="logged",
                    now=now,
                    meta={"source_file": str(path)},
                )
        posted += 1

    if not dry_run:
        ledger.mark_processed(
            path,
            "bodyscale",
            sha256=sha256,
            disposition="logged" if posted > 0 else "no_new_records",
            now=now,
            meta={"records_parsed": len(records), "records_posted": posted},
        )
    return posted


async def scan_personal_signals(
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    *,
    root_filter: str | None = None,
    batch_size: int | None = None,
    prune_camera: bool = False,
    notify: bool = False,
    dry_run: bool = False,
    now: datetime | None = None,
    gateway_url: str | None = None,
    gateway_token: str | None = None,
    gateway_client: httpx.Client | None = None,
    doc_extractor: DocumentExtractor | None = None,
    doc_vision_extractor: DocumentVisionExtractor | None = None,
    screenshot_classifier: ScreenshotClassifier | None = None,
) -> ScanReport:
    """Run one settle-debounced, anti-spam bounded scan across configured bulk/archive roots."""
    now_dt = now or datetime.now(timezone.utc)
    eff_batch = max(1, int(batch_size if batch_size is not None else storage.batch_size))
    eff_gw_url = resolve_gateway_url(gateway_url)
    eff_token = (gateway_token if gateway_token is not None else resolve_gateway_token()).strip()
    eff_doc_ext = doc_extractor or _default_document_extractor
    eff_doc_vision = doc_vision_extractor or extract_document_via_vision
    eff_shot_cls = screenshot_classifier or classify_screenshot_strata

    report = ScanReport(dry_run=dry_run)
    targets = _configured_scan_targets(storage, root_filter=root_filter)
    archive_sha_index: dict[str, Path] | None = None

    for root_kind, root_path in targets:
        root_key = f"{root_kind}:{root_path}"
        if not ledger.is_root_baselined(root_key):
            # Safety Invariant #4: initial spool baseline
            if storage.initial_scan == "baseline_only":
                if not dry_run:
                    cnt = baseline_root(
                        ledger, root_kind, root_path, mode="baseline_only", now=now_dt
                    )
                else:
                    cnt = len(_iter_root_files(root_path))
                report.roots_baselined.append(root_key)
                _inc(report.counts_by_root, root_kind, "baselined", cnt)
                continue
            else:
                if not dry_run:
                    baseline_root(ledger, root_kind, root_path, mode="gradual_backfill", now=now_dt)
                report.roots_baselined.append(root_key)

        candidates: list[tuple[Path, str, bool]] = []
        for file_path in _iter_root_files(root_path):
            existing = ledger.get(file_path)
            if existing is not None and existing.status in (
                "baseline",
                "processed",
                "deleted",
                "skipped",
            ):
                # Re-process only if modified on disk (mtime_ns or size changed)
                try:
                    st = file_path.stat()
                except OSError:
                    continue
                prev_m = existing.meta.get("mtime_ns")
                prev_s = existing.meta.get("size_bytes")
                if prev_m == st.st_mtime_ns and prev_s == st.st_size:
                    continue

            decision, entry = check_ledger_file_settled(
                ledger,
                file_path,
                root_kind,
                settle_seconds=storage.settle_seconds,
                now=now_dt,
            )
            if not decision.settled:
                _inc(report.counts_by_root, root_kind, "settling")
                continue

            try:
                sha = compute_sha256(file_path)
            except OSError:
                continue

            if (
                existing is not None
                and existing.sha256 == sha
                and existing.status
                in (
                    "processed",
                    "baseline",
                    "skipped",
                )
            ):
                continue

            is_legacy = bool(entry is not None and entry.meta.get("legacy_backfill"))
            if not dry_run:
                st = file_path.stat()
                ledger.mark_settled(
                    file_path,
                    root_kind,
                    sha256=sha,
                    mtime_ns=st.st_mtime_ns,
                    size_bytes=st.st_size,
                    now=now_dt,
                )
            candidates.append((file_path, sha, is_legacy))

        # Safety Invariant #3: bounded Feasible Blocks (process at most 1 block of eff_batch per scan)
        blocks = chunk_feasible_blocks(candidates, eff_batch)
        active_block = blocks[0] if blocks else []
        deferred_here = sum(len(b) for b in blocks[1:])
        report.deferred_count += deferred_here
        if deferred_here:
            _inc(report.counts_by_root, root_kind, "deferred", deferred_here)

        if root_kind == "device_camera" and active_block and archive_sha_index is None:
            if storage.private_pics_archive is not None:
                archive_sha_index = _build_archive_sha_index(storage.private_pics_archive)
            else:
                archive_sha_index = {}

        for file_path, sha, _is_legacy in active_block:
            try:
                if root_kind == "bibliothek":
                    outcome = await _process_bibliothek_file(
                        file_path,
                        sha,
                        storage=storage,
                        ledger=ledger,
                        doc_extractor=eff_doc_ext,
                        now=now_dt,
                        dry_run=dry_run,
                    )
                    _inc(report.counts_by_root, root_kind, outcome)
                elif root_kind == "device_camera":
                    outcome = _process_camera_file(
                        file_path,
                        sha,
                        storage=storage,
                        ledger=ledger,
                        archive_sha_index=archive_sha_index
                        if archive_sha_index is not None
                        else {},
                        now=now_dt,
                        dry_run=dry_run,
                    )
                    _inc(report.counts_by_root, root_kind, outcome)
                elif root_kind == "device_documents":
                    outcome = await _process_phone_document_file(
                        file_path,
                        sha,
                        storage=storage,
                        ledger=ledger,
                        doc_extractor=eff_doc_ext,
                        doc_vision_extractor=eff_doc_vision,
                        now=now_dt,
                        dry_run=dry_run,
                    )
                    _inc(report.counts_by_root, root_kind, outcome)
                elif root_kind == "screenshots":
                    outcome = await _process_screenshot_file(
                        file_path,
                        sha,
                        storage=storage,
                        ledger=ledger,
                        screenshot_classifier=eff_shot_cls,
                        now=now_dt,
                        dry_run=dry_run,
                    )
                    _inc(report.counts_by_root, root_kind, outcome)
                elif root_kind == "bodyscale":
                    posted = _process_bodyscale_file(
                        file_path,
                        sha,
                        ledger=ledger,
                        gateway_url=eff_gw_url,
                        token=eff_token,
                        gateway_client=gateway_client,
                        now=now_dt,
                        dry_run=dry_run,
                    )
                    _inc(report.counts_by_root, root_kind, "processed")
                    if posted:
                        _inc(report.counts_by_root, root_kind, "records_posted", posted)
            except Exception as exc:
                log.warning("Ingest failed for %s (%s): %s", file_path.name, root_kind, exc)
                if not dry_run:
                    ledger.mark_retry(
                        file_path,
                        root_kind,
                        error=str(exc),
                        sha256=sha,
                        now=now_dt,
                    )
                _inc(report.counts_by_root, root_kind, "retry")

    # Safe TTL & 6-month cleanup passes (never touch baseline-only or legacy_backfill items)
    if root_filter in (None, "screenshots") and storage.screenshots_dir is not None:
        pruned_shots = prune_expired_junk_screenshots(storage, ledger, now=now_dt, dry_run=dry_run)
        if pruned_shots:
            _inc(report.counts_by_root, "screenshots", "pruned", len(pruned_shots))

    if prune_camera and root_filter in (None, "device_camera"):
        pruned_cams = prune_verified_camera_copies(storage, ledger, now=now_dt, dry_run=dry_run)
        if pruned_cams:
            _inc(report.counts_by_root, "device_camera", "pruned", len(pruned_cams))

    # Safety Invariant #3: emit at most ONE concise batch digest (never on baseline-only runs)
    report.batch_digest = format_batch_digest(
        report.counts_by_root,
        deferred_count=report.deferred_count,
    )
    if notify and not dry_run and report.batch_digest:
        report.notified = _send_batch_digest_inform(
            report.batch_digest,
            gateway_url=eff_gw_url,
            token=eff_token,
            client=gateway_client,
        )
    return report


def run_scan_sync(
    storage: StorageConfig,
    ledger: SignalIngestLedger,
    **kwargs: Any,
) -> ScanReport:
    """Synchronous convenience wrapper around ``scan_personal_signals``."""
    return asyncio.run(scan_personal_signals(storage, ledger, **kwargs))


__all__ = [
    "DOC_VISION_SCHEMA",
    "DOCUMENT_SUFFIXES",
    "IMAGE_SUFFIXES",
    "SCREENSHOT_VISION_SCHEMA",
    "VALID_SCREENSHOT_DISPOSITIONS",
    "VIDEO_SUFFIXES",
    "ScanReport",
    "ScreenshotClassification",
    "ScreenshotDisposition",
    "baseline_configured_roots",
    "baseline_root",
    "classify_screenshot_strata",
    "extract_document_via_vision",
    "parse_bodyscale_and_welltrack_file",
    "parse_screenshot_classification",
    "prune_expired_junk_screenshots",
    "prune_verified_camera_copies",
    "run_scan_sync",
    "scan_personal_signals",
]
