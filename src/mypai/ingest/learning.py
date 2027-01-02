"""Unified nightly LifeOS learning synthesis & host-local ``LOCAL_ADDITIONS.local.md`` guard.

Routes nightly local LifeOS learning synthesis cleanly into two strictly separated targets:
1. **Non-PII technical/code/workflow fixes** -> Work Board ``ideas`` cards
   (``privacy_scope="non_private"``, deterministically scrubbed via
   ``mypai.gateway.work_redact.redact_card_fields``).
2. **Personal preferences & habits** -> host-local ``0600``
   ``~/.omp/agent/LOCAL_ADDITIONS.local.md`` (NEVER sent to Work Board or cloud, and
   explicitly blocked from loading in ``--cloud`` / ``--ephemeral`` / ``--workflow``
   contexts via ``should_load_local_additions``).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from mypai.defaults import default_lifeos_cwd, resolve_gateway_url
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.gateway.work_redact import (
    contains_private_lifeos_path,
    redact_card_fields,
    redact_text,
)
from mypai.privacy import contains_private_path_cue

MAX_LEARNING_FIXES = 5
MAX_PREFERENCES_PER_RUN = 15
HTTP_TIMEOUT_SECONDS = 15.0

_CLOUD_OR_WORKFLOW_ROLES: frozenset[str] = frozenset(
    {"admin-cloud", "peer-cloud", "limited", "dagu-internal"}
)
_CLOUD_OR_WORKFLOW_SANDBOXES: frozenset[str] = frozenset(
    {"antigravity-gui", "headless-agy", "mypai-agy-ops", "mypai-dagu"}
)
_SLUG_RE = re.compile(r"[^a-z0-9]+")

LEARNING_CONSOLIDATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "code_fixes": {
            "type": "array",
            "maxItems": MAX_LEARNING_FIXES,
            "items": {
                "type": "object",
                "properties": {
                    "slug": {"type": "string", "minLength": 1, "maxLength": 64},
                    "title": {"type": "string", "minLength": 1, "maxLength": 240},
                    "description": {"type": "string", "minLength": 1, "maxLength": 4000},
                    "priority": {"type": "integer", "minimum": 0, "maximum": 199},
                    "repo_path": {"type": ["string", "null"]},
                },
                "required": ["slug", "title", "description"],
                "additionalProperties": False,
            },
        },
        "personal_preferences": {
            "type": "array",
            "maxItems": MAX_PREFERENCES_PER_RUN,
            "items": {
                "type": "object",
                "properties": {
                    "category": {"type": "string", "minLength": 1, "maxLength": 60},
                    "preference": {"type": "string", "minLength": 1, "maxLength": 400},
                },
                "required": ["category", "preference"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["code_fixes", "personal_preferences"],
    "additionalProperties": False,
}


class LearningConsolidationError(RuntimeError):
    """Operational error during unified learning consolidation."""


def default_local_additions_path(*, env: Mapping[str, str] | None = None) -> Path:
    """Return the canonical host-local ``~/.omp/agent/LOCAL_ADDITIONS.local.md`` path."""
    effective_env = os.environ if env is None else env
    override = (effective_env.get("MYPAI_LOCAL_ADDITIONS_PATH") or "").strip()
    if override:
        return Path(override).expanduser()
    home_raw = (effective_env.get("HOME") or "").strip()
    home = Path(home_raw).expanduser() if home_raw else Path.home()
    return home / ".omp" / "agent" / "LOCAL_ADDITIONS.local.md"


def should_load_local_additions(
    *,
    cloud: bool = False,
    ephemeral: bool = False,
    workflow: bool = False,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Return True ONLY in local interactive sessions; False for cloud/ephemeral/workflow.

    Fail-closed guard ensuring host-local personal preferences in
    ``~/.omp/agent/LOCAL_ADDITIONS.local.md`` are NEVER loaded under ``--cloud``,
    ``--ephemeral``, ``--workflow``, Dagu runs, or cloud-scoped sandboxes/roles.
    """
    if cloud or ephemeral or workflow:
        return False
    effective_env = os.environ if env is None else env

    truthy_flags = (
        "AGY_EPHEMERAL",
        "MYPAI_EPHEMERAL",
        "MYPAI_CLOUD_MODE",
        "MYPAI_WORKFLOW_MODE",
    )
    for flag in truthy_flags:
        val = str(effective_env.get(flag) or "").strip().lower()
        if val in ("1", "true", "yes", "on"):
            return False

    if (effective_env.get("DAG_NAME") or "").strip() or (
        effective_env.get("DAG_RUN_ID") or ""
    ).strip():
        return False

    role = str(effective_env.get("MYPAI_GATEWAY_ROLE") or "").strip().lower()
    if role in _CLOUD_OR_WORKFLOW_ROLES:
        return False

    sandbox = str(effective_env.get("SANDBOX_NAME") or "").strip().lower()
    if sandbox in _CLOUD_OR_WORKFLOW_SANDBOXES:
        return False

    return True


def load_local_additions_text(
    *,
    path: Path | None = None,
    cloud: bool = False,
    ephemeral: bool = False,
    workflow: bool = False,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Load ``LOCAL_ADDITIONS.local.md`` ONLY when ``should_load_local_additions`` permits it."""
    if not should_load_local_additions(
        cloud=cloud,
        ephemeral=ephemeral,
        workflow=workflow,
        env=env,
    ):
        return None
    target = path or default_local_additions_path(env=env)
    if not target.exists() or target.is_symlink() or not target.is_file():
        return None
    try:
        return target.read_text(encoding="utf-8")
    except OSError:
        return None


def update_local_additions_file(
    path: Path,
    preferences: Sequence[Mapping[str, str]],
    *,
    date_str: str,
) -> dict[str, Any]:
    """Atomically append deduplicated personal preferences to ``LOCAL_ADDITIONS.local.md`` (``0600``)."""
    existing_text = ""
    if path.exists():
        if path.is_symlink():
            raise LearningConsolidationError(
                f"Refusing to write symlinked LOCAL_ADDITIONS file: {path}"
            )
        existing_text = path.read_text(encoding="utf-8")

    existing_norm = {
        " ".join(line.strip().lower().split())
        for line in existing_text.splitlines()
        if line.strip().startswith("- ")
    }

    added: list[str] = []
    for item in preferences:
        cat = " ".join(str(item.get("category") or "general").split())[:60] or "general"
        pref = " ".join(str(item.get("preference") or "").split())[:400]
        if not pref:
            continue
        bullet = f"- [{cat}] {pref}"
        norm = " ".join(bullet.lower().split())
        if norm in existing_norm:
            continue
        existing_norm.add(norm)
        added.append(bullet)

    if not added and path.exists():
        os.chmod(path, 0o600)
        return {"path": str(path), "added_count": 0, "added": []}

    if not existing_text.strip():
        header = (
            "# Local Personal Additions (Host-Local Only — 0600)\n\n"
            "> Automatically consolidated by MyPAI LifeOS nightly learning.\n"
            "> Strictly excluded from `--cloud`, `--ephemeral`, and `--workflow` runs.\n"
        )
        base_text = header
    else:
        base_text = existing_text.rstrip() + "\n"

    if added:
        section = f"\n## Learned Preferences ({date_str})\n\n" + "\n".join(added) + "\n"
        new_text = base_text + section
    else:
        new_text = base_text

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new_text)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)

    return {"path": str(path), "added_count": len(added), "added": added}


def _sanitize_slug(raw: str, idx: int) -> str:
    cleaned = _SLUG_RE.sub("-", raw.strip().lower()).strip("-")
    return cleaned[:48].rstrip("-") or f"fix-{idx}"


def _collect_local_learning_context(lifeos_cwd: Path, *, max_chars: int = 16_000) -> str:
    """Gather recent local LifeOS harvest/learning notes (bounded) for nightly synthesis."""
    chunks: list[str] = []
    used = 0
    candidate_dirs = (
        lifeos_cwd / "USER" / "MEMORY" / "HARVEST",
        lifeos_cwd / "USER" / "MEMORY" / "LEARNING",
    )
    files: list[Path] = []
    for directory in candidate_dirs:
        if directory.is_dir():
            for md in sorted(
                directory.rglob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True
            ):
                files.append(md)
                if len(files) >= 10:
                    break

    for path in files:
        if used >= max_chars:
            break
        try:
            text = path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if not text:
            continue
        remaining = max_chars - used
        snippet = text[:remaining]
        chunks.append(f"### Source: {path.name}\n\n{snippet}")
        used += len(snippet)

    return "\n\n---\n\n".join(chunks).strip()


def _resolve_llm_bin(env: Mapping[str, str]) -> str:
    override = (env.get("MYPAI_LLM_CALL_BIN") or "").strip()
    if override:
        return override
    found = shutil.which("llm-call", path=env.get("PATH"))
    if found:
        return found
    repo_bin = Path(__file__).resolve().parents[3] / "bin" / "llm-call"
    if repo_bin.is_file() and os.access(repo_bin, os.X_OK):
        return str(repo_bin)
    return "llm-call"


def _synthesize_via_local_llm(
    *,
    context_text: str,
    date_str: str,
    max_fixes: int,
    env: Mapping[str, str],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    llm_bin = _resolve_llm_bin(env)
    prompt = (
        f"Consolidate recent local LifeOS learnings ({date_str}) into two strictly separated lists:\n"
        f"1. `code_fixes` (max {max_fixes}): non-PII technical/code/tooling improvements suitable "
        f"for the MyPAI Work Board `ideas` queue (never include personal names, emails, secrets, "
        f"or private LifeOS paths).\n"
        f"2. `personal_preferences`: personal habits, tone, schedule, or workflow preferences "
        f"to append to host-local `LOCAL_ADDITIONS.local.md`.\n"
        f"Return empty arrays when nothing warrants filing.\n\n"
        f"{context_text}"
    )
    cmd = [
        llm_bin,
        "--local",
        "--role",
        "chat",
        "--json-schema",
        json.dumps(LEARNING_CONSOLIDATION_SCHEMA, separators=(",", ":"), ensure_ascii=False),
        "--system",
        "You are a local LifeOS learning synthesizer. Strictly separate non-PII engineering fixes "
        "from private personal preferences.",
        "--timeout",
        "180",
        "--source",
        "workflow:lifeos-memory-consolidation",
        "--json",
        "-",
    ]
    proc = subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=210.0,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:400]
        raise LearningConsolidationError(
            f"llm-call failed during learning consolidation (rc={proc.returncode}): {detail}"
        )
    raw = proc.stdout.strip()
    if not raw:
        return [], []
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise LearningConsolidationError(f"llm-call returned invalid JSON: {exc}") from exc

    obj: Any = envelope
    if isinstance(envelope, dict) and isinstance(envelope.get("parsed"), dict):
        obj = envelope["parsed"]
    elif isinstance(envelope, dict) and isinstance(envelope.get("text"), str):
        try:
            obj = json.loads(envelope["text"])
        except json.JSONDecodeError as exc:
            raise LearningConsolidationError(f"llm-call text field is invalid JSON: {exc}") from exc

    if not isinstance(obj, dict):
        return [], []

    raw_fixes = obj.get("code_fixes") if isinstance(obj.get("code_fixes"), list) else []
    raw_prefs = (
        obj.get("personal_preferences") if isinstance(obj.get("personal_preferences"), list) else []
    )
    fixes = [dict(x) for x in raw_fixes if isinstance(x, dict)][: max(0, int(max_fixes))]
    prefs = [
        {
            "category": str(x.get("category") or "general"),
            "preference": str(x.get("preference") or ""),
        }
        for x in raw_prefs
        if isinstance(x, dict) and str(x.get("preference") or "").strip()
    ][:MAX_PREFERENCES_PER_RUN]
    return fixes, prefs


def scrub_non_pii_board_fix(
    fix: Mapping[str, Any],
    *,
    date_str: str,
    idx: int,
) -> dict[str, Any] | None:
    """Strictly scrub a proposed Work Board ``ideas`` fix through ``work_redact.py``."""
    raw_title = str(fix.get("title") or "").strip()
    raw_desc = str(fix.get("description") or "").strip()
    raw_repo = str(fix.get("repo_path")).strip() if fix.get("repo_path") else None
    if not raw_title or not raw_desc:
        return None

    redacted = redact_card_fields(
        privacy_scope="non_private",
        title=raw_title,
        description=raw_desc,
        repo_path=raw_repo,
        metadata={"origin": "lifeos-learning-consolidation", "date": date_str},
    )
    title = (redacted.title or "").strip()[:240]
    desc = (redacted.description or "").strip()[:4000]
    if not title or not desc:
        return None

    # Double-check slug and repo_path are strictly non-private
    slug_res = redact_text(str(fix.get("slug") or title))
    slug = _sanitize_slug(slug_res.text, idx)
    repo_path = redacted.repo_path
    if repo_path and (
        contains_private_lifeos_path(repo_path) or contains_private_path_cue(repo_path)
    ):
        repo_path = None

    raw_prio = fix.get("priority", 100)
    try:
        prio = max(0, min(199, int(raw_prio)))
    except (TypeError, ValueError):
        prio = 100

    return {
        "slug": slug,
        "title": title,
        "description": desc,
        "priority": prio,
        "repo_path": repo_path,
        "source": "lifeos",
        "privacy_scope": "non_private",
        "status": "ideas",
        "idempotency_key": f"learning:{date_str}:{slug}",
        "redacted": redacted.redacted,
        "redaction_categories": list(redacted.categories),
        "metadata": redacted.metadata or {},
    }


def consolidate_learning(
    *,
    lifeos_cwd: Path | None = None,
    date_str: str | None = None,
    local_additions_path: Path | None = None,
    gateway_url: str | None = None,
    token: str | None = None,
    max_fixes: int = MAX_LEARNING_FIXES,
    dry_run: bool = False,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Run nightly unified LifeOS learning consolidation."""
    effective_env = os.environ if env is None else env
    eff_lifeos = lifeos_cwd or default_lifeos_cwd()
    eff_date = (date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")).strip()
    eff_additions = local_additions_path or default_local_additions_path(env=effective_env)
    eff_gw_url = resolve_gateway_url(gateway_url, env=effective_env)
    eff_token = (
        token if token is not None else (effective_env.get("MYPAI_GATEWAY_TOKEN") or "")
    ).strip()

    context_text = _collect_local_learning_context(eff_lifeos)
    if not context_text:
        return {
            "date": eff_date,
            "context_chars": 0,
            "scrubbed_fixes": [],
            "created_cards": [],
            "personal_preferences": [],
            "local_additions": {"path": str(eff_additions), "added_count": 0, "added": []},
            "dry_run": dry_run,
        }

    raw_fixes, prefs = _synthesize_via_local_llm(
        context_text=context_text,
        date_str=eff_date,
        max_fixes=max_fixes,
        env=effective_env,
    )

    scrubbed_fixes: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()
    for idx, raw_fix in enumerate(raw_fixes, start=1):
        clean = scrub_non_pii_board_fix(raw_fix, date_str=eff_date, idx=idx)
        if clean is None or clean["slug"] in seen_slugs:
            continue
        seen_slugs.add(clean["slug"])
        scrubbed_fixes.append(clean)

    created_cards: list[dict[str, Any]] = []
    if not dry_run and scrubbed_fixes:
        if not eff_token:
            raise LearningConsolidationError(
                "MYPAI_GATEWAY_TOKEN is required to post non-PII learning fixes to Work Board"
            )
        headers = {
            "Authorization": f"Bearer {eff_token}",
            "Content-Type": "application/json",
        }
        owned = client is None
        http = client or httpx.Client(timeout=HTTP_TIMEOUT_SECONDS)
        try:
            for fix in scrubbed_fixes:
                req = BoardCardCreateRequest(
                    title=fix["title"],
                    description=fix["description"],
                    source="lifeos",
                    privacy_scope="non_private",
                    status="ideas",
                    priority=fix["priority"],
                    repo_path=fix["repo_path"],
                    idempotency_key=fix["idempotency_key"],
                    metadata=fix["metadata"],
                )
                try:
                    resp = http.post(
                        f"{eff_gw_url.rstrip('/')}/v1/board/cards",
                        headers=headers,
                        json=req.model_dump(exclude_none=True),
                        timeout=HTTP_TIMEOUT_SECONDS,
                    )
                except httpx.HTTPError as exc:
                    raise LearningConsolidationError(f"POST /v1/board/cards failed: {exc}") from exc
                if resp.status_code not in (200, 201):
                    raise LearningConsolidationError(
                        f"POST /v1/board/cards rejected (HTTP {resp.status_code}): {resp.text[:300]}"
                    )
                try:
                    created_cards.append(resp.json())
                except ValueError:
                    created_cards.append({"idempotency_key": fix["idempotency_key"]})
        finally:
            if owned:
                http.close()

    if dry_run:
        additions_res = {
            "path": str(eff_additions),
            "added_count": 0,
            "added": [],
            "would_add": len(prefs),
        }
    else:
        additions_res = update_local_additions_file(eff_additions, prefs, date_str=eff_date)

    return {
        "date": eff_date,
        "context_chars": len(context_text),
        "scrubbed_fixes": scrubbed_fixes,
        "created_cards": created_cards,
        "personal_preferences": prefs,
        "local_additions": additions_res,
        "dry_run": dry_run,
    }


__all__ = [
    "LEARNING_CONSOLIDATION_SCHEMA",
    "MAX_LEARNING_FIXES",
    "MAX_PREFERENCES_PER_RUN",
    "LearningConsolidationError",
    "consolidate_learning",
    "default_local_additions_path",
    "load_local_additions_text",
    "scrub_non_pii_board_fix",
    "should_load_local_additions",
    "update_local_additions_file",
]
