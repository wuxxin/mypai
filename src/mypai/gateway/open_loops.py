"""Fail-soft reader for LifeOS OpenLoops state (Gateway attention & briefing context).

Reads ``$LIFEOS_CWD/USER/STATE/open-loops.{json,jsonl}`` (falling back to upstream
``$LIFEOS_CWD/MEMORY/STATE/open-loops.{json,jsonl}``) and returns a structured,
JSON-serializable snapshot. When ``$LIFEOS_CWD`` is unmounted (e.g. cloud sandboxes)
or the state file is absent/unreadable, fails soft with an empty snapshot.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from mypai.defaults import default_lifeos_cwd

log = logging.getLogger(__name__)

MAX_OPEN_LOOPS_BYTES = 2 * 1024 * 1024
DEFAULT_MAX_ITEMS = 50

KIND_ORDER: tuple[str, ...] = (
    "forward",
    "mail",
    "invoice",
    "followup",
    "card",
    "workflow",
    "paused",
    "queue",
    "collector",
    "other",
)

KIND_LABELS: dict[str, str] = {
    "forward": "Requests to DA unanswered",
    "mail": "People waiting on a reply",
    "invoice": "Invoices unpaid past due",
    "followup": "Follow-ups past their date",
    "card": "Top-priority cards untouched",
    "workflow": "Workflows failing",
    "paused": "Workflows paused",
    "queue": "Queues full",
    "collector": "Sources unreadable",
    "other": "Other open loops",
}


class OpenLoopItem(BaseModel):
    """Single normalized open loop entry read from LifeOS state."""

    id: str
    kind: str = "other"
    title: str
    who: str = ""
    since: str = ""
    age_days: int = Field(default=0, ge=0)
    move: str = ""
    ref: str = ""


class OpenLoopsSnapshot(BaseModel):
    """Structured snapshot of LifeOS open loops for Gateway attention/briefings."""

    available: bool = False
    source_path: str | None = None
    updated_at: str | None = None
    count: int = 0
    counts_by_kind: dict[str, int] = Field(default_factory=dict)
    oldest_age_days: int = 0
    summary_lines: list[str] = Field(default_factory=list)
    loops: list[OpenLoopItem] = Field(default_factory=list)


def _normalize_kind(raw: Any) -> str:
    cleaned = str(raw or "").strip().lower()
    if cleaned in KIND_LABELS:
        return cleaned
    return "other"


def _normalize_age_days(raw: Any) -> int:
    if isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        return max(0, int(raw))
    if isinstance(raw, str) and raw.strip():
        try:
            return max(0, int(float(raw.strip())))
        except ValueError:
            return 0
    return 0


def _is_closed_entry(raw: Mapping[str, Any]) -> bool:
    if raw.get("closed") is True:
        return True
    status = str(raw.get("status") or "").strip().lower()
    return status in ("closed", "resolved", "done", "dismissed")


def _parse_loop_entry(raw: Any, *, idx: int) -> OpenLoopItem | None:
    if not isinstance(raw, Mapping) or _is_closed_entry(raw):
        return None
    title = str(raw.get("title") or raw.get("subject") or raw.get("summary") or "").strip()
    loop_id = str(raw.get("id") or "").strip()
    if not title and not loop_id:
        return None
    kind = _normalize_kind(raw.get("kind") or raw.get("type"))
    if not loop_id:
        loop_id = f"{kind}:{idx}"
    if not title:
        title = loop_id
    return OpenLoopItem(
        id=loop_id[:200],
        kind=kind,
        title=title[:240],
        who=str(raw.get("who") or raw.get("owner") or raw.get("from") or "").strip()[:160],
        since=str(raw.get("since") or raw.get("date") or "").strip()[:40],
        age_days=_normalize_age_days(raw.get("age_days")),
        move=str(raw.get("move") or raw.get("next_action") or "").strip()[:300],
        ref=str(raw.get("ref") or "").strip()[:200],
    )


def _candidate_paths(
    explicit_path: Path | str | None,
    *,
    lifeos_cwd: Path | str | None,
    env: Mapping[str, str] | None,
) -> list[Path]:
    if explicit_path is not None:
        return [Path(explicit_path).expanduser()]
    base = Path(lifeos_cwd).expanduser() if lifeos_cwd is not None else default_lifeos_cwd(env=env)
    return [
        base / "USER" / "STATE" / "open-loops.json",
        base / "USER" / "STATE" / "open-loops.jsonl",
        base / "MEMORY" / "STATE" / "open-loops.json",
        base / "MEMORY" / "STATE" / "open-loops.jsonl",
    ]


def resolve_open_loops_path(
    path: Path | str | None = None,
    *,
    lifeos_cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> Path | None:
    """Return the first existing non-symlink open-loops state file, or None when absent/unmounted."""
    for candidate in _candidate_paths(path, lifeos_cwd=lifeos_cwd, env=env):
        try:
            if not candidate.is_symlink() and candidate.is_file():
                return candidate
        except OSError:
            continue
    return None


def _build_summary_lines(loops: list[OpenLoopItem]) -> list[str]:
    lines: list[str] = []
    for kind in KIND_ORDER:
        bucket = [item for item in loops if item.kind == kind]
        if not bucket:
            continue
        bucket.sort(key=lambda item: (-item.age_days, item.id))
        label = KIND_LABELS[kind]
        oldest = bucket[0]
        who_prefix = f"{oldest.who}: " if oldest.who else ""
        lines.append(
            f"- {label}: {len(bucket)}, oldest {oldest.age_days}d ({who_prefix}{oldest.title})"
        )
    return lines


def _read_bounded_text(path: Path) -> str | None:
    try:
        if path.is_symlink() or not path.is_file():
            return None
        stat = path.stat()
        if stat.st_size > MAX_OPEN_LOOPS_BYTES:
            log.warning(
                "Skipping oversized open-loops file %s (%d bytes > %d)",
                path,
                stat.st_size,
                MAX_OPEN_LOOPS_BYTES,
            )
            return None
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _parse_file_contents(
    path: Path, raw_text: str
) -> tuple[list[OpenLoopItem], str | None, list[str]] | None:
    stripped = raw_text.strip()
    if not stripped:
        return [], None, []

    if path.suffix.lower() == ".jsonl":
        items: list[OpenLoopItem] = []
        updated_at: str | None = None
        for idx, line in enumerate(stripped.splitlines()):
            line_str = line.strip()
            if not line_str:
                continue
            try:
                rec = json.loads(line_str)
            except json.JSONDecodeError:
                continue
            if isinstance(rec, dict) and isinstance(rec.get("updated"), str) and "loops" in rec:
                updated_at = rec["updated"].strip() or updated_at
                for sub_idx, sub in enumerate(rec.get("loops") or []):
                    parsed_sub = _parse_loop_entry(sub, idx=sub_idx)
                    if parsed_sub is not None:
                        items.append(parsed_sub)
                continue
            parsed = _parse_loop_entry(rec, idx=idx)
            if parsed is not None:
                items.append(parsed)
        return items, updated_at, []

    try:
        doc = json.loads(stripped)
    except json.JSONDecodeError:
        return None

    updated_at = None
    explicit_summary: list[str] = []
    raw_entries: list[Any] = []
    if isinstance(doc, dict):
        raw_updated = doc.get("updated") or doc.get("updated_at")
        if isinstance(raw_updated, str) and raw_updated.strip():
            updated_at = raw_updated.strip()
        if isinstance(doc.get("summary"), list):
            explicit_summary = [str(s).strip() for s in doc["summary"] if str(s).strip()]
        raw_loops = doc.get("loops")
        if isinstance(raw_loops, list):
            raw_entries = raw_loops
    elif isinstance(doc, list):
        raw_entries = doc
    else:
        return None

    items = []
    for idx, entry in enumerate(raw_entries):
        parsed = _parse_loop_entry(entry, idx=idx)
        if parsed is not None:
            items.append(parsed)
    return items, updated_at, explicit_summary


def read_open_loops(
    path: Path | str | None = None,
    *,
    lifeos_cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    max_items: int = DEFAULT_MAX_ITEMS,
) -> OpenLoopsSnapshot:
    """Read LifeOS open-loops state fail-soft; returns an empty snapshot when unmounted/missing."""
    bounded_max = max(1, min(int(max_items), 500))
    for candidate in _candidate_paths(path, lifeos_cwd=lifeos_cwd, env=env):
        raw_text = _read_bounded_text(candidate)
        if raw_text is None:
            continue
        parsed = _parse_file_contents(candidate, raw_text)
        if parsed is None:
            continue
        items, updated_at, explicit_summary = parsed
        # Deduplicate by id (keeping the last/newest occurrence for JSONL append logs)
        deduped: dict[str, OpenLoopItem] = {}
        for item in items:
            deduped[item.id] = item
        ordered = sorted(deduped.values(), key=lambda it: (-it.age_days, it.id))

        counts_by_kind: dict[str, int] = {}
        for item in ordered:
            counts_by_kind[item.kind] = counts_by_kind.get(item.kind, 0) + 1

        summary_lines = explicit_summary or _build_summary_lines(ordered)
        oldest_age = ordered[0].age_days if ordered else 0
        return OpenLoopsSnapshot(
            available=True,
            source_path=str(candidate),
            updated_at=updated_at,
            count=len(ordered),
            counts_by_kind=counts_by_kind,
            oldest_age_days=oldest_age,
            summary_lines=summary_lines,
            loops=ordered[:bounded_max],
        )

    return OpenLoopsSnapshot()


def summarize_open_loops(snapshot: OpenLoopsSnapshot, *, max_lines: int = 5) -> str:
    """Render a compact Markdown briefing block for Gateway attention/briefing context."""
    if not snapshot.available or snapshot.count <= 0:
        return ""
    lines = list(snapshot.summary_lines or _build_summary_lines(snapshot.loops))[
        : max(1, max_lines)
    ]
    header = f"Open Loops ({snapshot.count}, oldest {snapshot.oldest_age_days}d):"
    return "\n".join([header, *lines])


def snapshot_to_context(snap: OpenLoopsSnapshot) -> dict[str, Any]:
    """Serialize an OpenLoopsSnapshot into the canonical Gateway briefing/attention dict."""
    return {
        "available": snap.available,
        "count": snap.count,
        "oldest_age_days": snap.oldest_age_days,
        "counts_by_kind": dict(snap.counts_by_kind),
        "updated_at": snap.updated_at,
        "summary_lines": list(snap.summary_lines),
        "briefing_text": summarize_open_loops(snap),
        "top_loops": [item.model_dump(mode="json") for item in snap.loops],
    }


def build_open_loops_context(
    path: Path | str | None = None,
    *,
    lifeos_cwd: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    max_items: int = 20,
) -> dict[str, Any]:
    """Build a JSON-serializable OpenLoops summary payload for Gateway briefings & attention."""
    snap = read_open_loops(path=path, lifeos_cwd=lifeos_cwd, env=env, max_items=max_items)
    return snapshot_to_context(snap)
