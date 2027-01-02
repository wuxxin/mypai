"""Shared settle-down debounce, temp-file filter, and anti-spam feasible-block batching.

Enforces Safety Invariants #2 (Directory Settle-Down Debounce) and #3 (Smart
Anti-Spam Batching) uniformly across both live ``InstantDropWatcher`` and
scheduled Dagu ``mypai ingest scan`` runs.
"""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TypeVar

from mypai.ingest.ledger import LedgerEntry, SignalIngestLedger, parse_iso_utc

T = TypeVar("T")

IGNORED_TEMP_SUFFIXES: tuple[str, ...] = (".tmp", ".part", ".crdownload", ".partial")


def is_ignored_ingest_path(path: Path, root: Path | None = None) -> bool:
    """Return True for Syncthing/download temp files, hidden dotfiles, or escapes outside *root*.

    Specifically ignores ``.syncthing.*.tmp``, ``~syncthing~*``, ``*.part``, ``*.tmp``,
    ``.stfolder``, ``.stversions``, hidden dot-files/directories, and any path that does
    not live under *root* when *root* is supplied.
    """
    if root is not None:
        try:
            rel = path.resolve().relative_to(root.resolve())
        except (OSError, ValueError):
            return True
        parts = rel.parts
        if not parts:
            return True
    else:
        parts = (path.name,) if path.name else ()
        if not parts:
            return True

    for part in parts:
        lower_part = part.lower()
        if part.startswith("."):
            return True
        if lower_part.startswith("~syncthing~"):
            return True

    name = parts[-1].lower()
    if any(name.endswith(sfx) for sfx in IGNORED_TEMP_SUFFIXES):
        return True
    if ".syncthing." in name:
        return True
    return False


@dataclass(frozen=True)
class SettleDecision:
    """Outcome of checking whether a file has settled cleanly."""

    settled: bool
    reason: str
    mtime_ns: int
    size_bytes: int


def evaluate_file_settle(
    *,
    mtime_ns: int,
    size_bytes: int,
    prev_mtime_ns: int | None,
    prev_size_bytes: int | None,
    first_seen_ts: float | None,
    now_ts: float,
    settle_seconds: float,
) -> SettleDecision:
    """Evaluate settle-down debounce using ``(st_mtime_ns, st_size)`` stability and age.

    A file is settled only when:
    1. Its ``(st_mtime_ns, st_size)`` has NOT changed since the previous observation.
    2. Both file mtime age ``(now_ts - mtime_ns / 1e9)`` AND observation window (when
       previously seen) are at least ``settle_seconds``.
    """
    if prev_mtime_ns is not None and prev_size_bytes is not None:
        if (prev_mtime_ns, prev_size_bytes) != (mtime_ns, size_bytes):
            return SettleDecision(
                settled=False,
                reason="stat_changed",
                mtime_ns=mtime_ns,
                size_bytes=size_bytes,
            )

    file_age = now_ts - (mtime_ns / 1_000_000_000.0)
    if file_age < settle_seconds:
        return SettleDecision(
            settled=False,
            reason="mtime_too_recent",
            mtime_ns=mtime_ns,
            size_bytes=size_bytes,
        )

    if first_seen_ts is not None and (now_ts - first_seen_ts) < settle_seconds:
        return SettleDecision(
            settled=False,
            reason="observation_window_open",
            mtime_ns=mtime_ns,
            size_bytes=size_bytes,
        )

    return SettleDecision(
        settled=True,
        reason="settled",
        mtime_ns=mtime_ns,
        size_bytes=size_bytes,
    )


def check_ledger_file_settled(
    ledger: SignalIngestLedger,
    path: Path,
    root_kind: str,
    *,
    settle_seconds: float,
    now: datetime | None = None,
) -> tuple[SettleDecision, LedgerEntry | None]:
    """Check settle-down state against ``SignalIngestLedger`` and update ``seen`` rows."""
    st = path.stat()
    now_dt = now or datetime.now(timezone.utc)
    now_ts = now_dt.timestamp()
    existing = ledger.get(path)

    prev_mtime: int | None = None
    prev_size: int | None = None
    first_seen_ts: float | None = None

    if existing is not None:
        meta = existing.meta
        raw_mtime = meta.get("mtime_ns")
        raw_size = meta.get("size_bytes")
        if isinstance(raw_mtime, int) and isinstance(raw_size, int):
            prev_mtime = raw_mtime
            prev_size = raw_size
        if existing.status == "seen":
            fs_dt = parse_iso_utc(existing.first_seen_at)
            first_seen_ts = fs_dt.timestamp() if fs_dt is not None else now_ts

    decision = evaluate_file_settle(
        mtime_ns=st.st_mtime_ns,
        size_bytes=st.st_size,
        prev_mtime_ns=prev_mtime,
        prev_size_bytes=prev_size,
        first_seen_ts=first_seen_ts,
        now_ts=now_ts,
        settle_seconds=settle_seconds,
    )

    if not decision.settled:
        entry = ledger.upsert_seen(
            path,
            root_kind,
            mtime_ns=st.st_mtime_ns,
            size_bytes=st.st_size,
            now=now_dt,
            reset_first_seen=(decision.reason == "stat_changed"),
        )
        return decision, entry

    return decision, existing


def chunk_feasible_blocks(items: Sequence[T], batch_size: int) -> list[list[T]]:
    """Slice *items* into bounded anti-spam ``Feasible Blocks`` of size ``<= batch_size``."""
    cap = max(1, int(batch_size))
    return [list(items[i : i + cap]) for i in range(0, len(items), cap)]


def format_batch_digest(
    counts_by_root: Mapping[str, Mapping[str, int]],
    *,
    deferred_count: int = 0,
    title_prefix: str = "Personal signal ingest batch",
) -> str:
    """Format at most ONE concise anti-spam batch digest string (never per-file spam)."""
    parts: list[str] = []
    total_processed = 0
    for root_kind in sorted(counts_by_root):
        stats = counts_by_root[root_kind]
        processed = int(stats.get("processed", 0))
        pruned = int(stats.get("pruned", 0))
        retried = int(stats.get("retry", 0))
        total_processed += processed
        sub_bits: list[str] = []
        if processed:
            sub_bits.append(f"{processed} processed")
        if pruned:
            sub_bits.append(f"{pruned} pruned")
        if retried:
            sub_bits.append(f"{retried} retry")
        if sub_bits:
            parts.append(f"{root_kind}: {', '.join(sub_bits)}")

    if not parts:
        return ""
    header = f"📥 **{title_prefix}** · {total_processed} item(s) handled"
    if deferred_count > 0:
        header += f" ({deferred_count} deferred to next batch)"
    return header + "\n" + "\n".join(f"- {line}" for line in parts)


def monotonic_now() -> float:
    return time.monotonic()


__all__ = [
    "IGNORED_TEMP_SUFFIXES",
    "SettleDecision",
    "check_ledger_file_settled",
    "chunk_feasible_blocks",
    "evaluate_file_settle",
    "format_batch_digest",
    "is_ignored_ingest_path",
    "monotonic_now",
]
