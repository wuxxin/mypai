"""Live instant-drop watcher (``InstantDropWatcher``) absorbing ``gateway/channels/syncthing.py``.

Enforces Safety Invariant #1 (Zero Parallel Watchers):
- Uses ``watchfiles.awatch`` **strictly** on instant drop roots:
  ``~/device/*/audionotes`` and ``~/device/inbox``.
- Bulk/archive roots (``~/document``, ``~/download``, ``~/device/*/camera``,
  ``~/device/*/documents``, ``~/picture/Bildschirmfotos``) are NEVER watched here;
  they are scanned exclusively via scheduled Dagu ``mypai ingest scan`` sharing the
  same ``SignalIngestLedger``.
- Enforces settle-down debounce (unchanged ``(st_mtime_ns, st_size)`` + age
  ``>= settle_seconds``), anti-spam bounded batching (``Feasible Blocks``), and
  safe ``baseline_only`` startup watermarking.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import logging
import mimetypes
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from mypai.gateway.channels.base import InboundAttachment, InboundEvent
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.schemas import VoiceNoteIngestRequest
from mypai.ingest.ledger import SignalIngestLedger, compute_sha256
from mypai.ingest.settle import (
    chunk_feasible_blocks,
    format_batch_digest,
    is_ignored_ingest_path,
)
from mypai.ingest.storage import StorageConfig, load_storage_config

log = logging.getLogger(__name__)

_STORM_COOLDOWN_SECONDS = 30.0
_AUDIO_SUFFIXES: frozenset[str] = frozenset(
    {".ogg", ".opus", ".mp3", ".wav", ".m4a", ".flac", ".aac", ".webm", ".amr"}
)
_INSTANT_ROOT_KINDS: frozenset[str] = frozenset({"device_audionotes", "device_inbox"})


@dataclass(frozen=True)
class WatchedRoot:
    """Single instant-drop directory monitored by ``InstantDropWatcher``."""

    path: Path
    root_kind: str


@dataclass(frozen=True)
class _ObservedStat:
    mtime_ns: int
    size_bytes: int
    observed_mono: float


def _stable_attachment_id(rel_path: str, mtime_ns: int) -> str:
    digest = hashlib.sha256(f"{rel_path}:{mtime_ns}".encode()).hexdigest()[:16]
    return f"st-{digest}"


def _is_audio_file(path: Path) -> bool:
    if path.suffix.lower() in _AUDIO_SUFFIXES:
        return True
    mime, _ = mimetypes.guess_type(path.name)
    return bool(mime and mime.startswith("audio/"))


def _classify_instant_root(path: Path) -> str:
    parts = [p.lower() for p in path.parts]
    if "audionotes" in parts or path.name.lower() == "audionotes":
        return "device_audionotes"
    return "device_inbox"


class InstantDropWatcher:
    """Watches instant drop roots (``~/device/*/audionotes`` + ``~/device/inbox``) with settle+batch."""

    name = "instant_drop"

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        on_event: Callable[[InboundEvent], Awaitable[None]],
        *,
        voice_notes: Any | None = None,
        storage_config: StorageConfig | None = None,
        ledger: SignalIngestLedger | None = None,
        watch_roots: list[WatchedRoot] | None = None,
        on_storm: Callable[[list[Path]], Awaitable[None]] | None = None,
        on_batch_digest: Callable[[str], Awaitable[None]] | None = None,
        storm_cooldown_seconds: float = _STORM_COOLDOWN_SECONDS,
        settle_seconds: float | None = None,
        batch_size: int | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._on_event = on_event
        self._voice_notes = voice_notes
        self._on_storm = on_storm
        self._on_batch_digest = on_batch_digest
        self._storm_cooldown_seconds = storm_cooldown_seconds

        self._storage = storage_config
        self._ledger = ledger
        self._owns_ledger = False

        if watch_roots is not None:
            for wr in watch_roots:
                if wr.root_kind not in _INSTANT_ROOT_KINDS:
                    raise ValueError(
                        f"InstantDropWatcher only watches instant drop roots "
                        f"({sorted(_INSTANT_ROOT_KINDS)}), got {wr.root_kind!r}"
                    )
            self._roots = list(watch_roots)
        else:
            self._roots = self._discover_instant_roots()

        self._inbox_dir = config.syncthing.inbox_dir
        self._settle_seconds = (
            float(settle_seconds)
            if settle_seconds is not None
            else float(
                self._storage.settle_seconds
                if (self._storage is not None and self._storage.configured)
                else config.syncthing.debounce_seconds
            )
        )
        self._batch_size = max(
            1,
            int(
                batch_size
                if batch_size is not None
                else (
                    self._storage.batch_size
                    if (self._storage is not None and self._storage.configured)
                    else min(25, max(10, config.syncthing.storm_threshold_files))
                )
            ),
        )

        self._seen_stat: dict[Path, tuple[int, int]] = {}
        self._pending_obs: dict[Path, _ObservedStat] = {}
        self._flush_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._running: bool = False
        self._last_storm_monotonic: float = -1e9
        self._last_event_at: float | None = None
        self._storm_count: int = 0
        self._ingested_files: int = 0
        self._routed_audionotes: int = 0

    def _discover_instant_roots(self) -> list[WatchedRoot]:
        roots: list[WatchedRoot] = []
        seen: set[Path] = set()

        def _add(p: Path, kind: str) -> None:
            resolved = p.expanduser().resolve()
            if resolved not in seen:
                seen.add(resolved)
                roots.append(WatchedRoot(path=resolved, root_kind=kind))

        if self._storage is None:
            try:
                loaded = load_storage_config()
                if loaded.configured:
                    self._storage = loaded
            except Exception:
                log.debug("Could not load storage.yml for InstantDropWatcher", exc_info=True)

        if self._storage is not None and self._storage.configured:
            for audio_root in self._storage.resolve_audionote_roots():
                _add(audio_root, _classify_instant_root(audio_root))

        if self._cfg.syncthing.inbox_dir is not None:
            _add(self._cfg.syncthing.inbox_dir, "device_inbox")

        return roots

    def _ensure_ledger(self) -> SignalIngestLedger | None:
        if self._ledger is not None:
            return self._ledger
        if self._storage is not None and self._storage.configured:
            try:
                self._ledger = SignalIngestLedger(self._storage.effective_ledger_path())
                self._owns_ledger = True
                return self._ledger
            except Exception:
                log.debug("Could not open signal ingest ledger for watcher", exc_info=True)
        return None

    @property
    def inbox_dir(self) -> Path:
        return self._inbox_dir

    @property
    def watch_roots(self) -> list[WatchedRoot]:
        return list(self._roots)

    @property
    def running(self) -> bool:
        return self._running

    @property
    def _pending_paths(self) -> set[Path]:
        """Mutable set view of currently pending paths (convenience for introspection/tests)."""
        return set(self._pending_obs.keys())

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self._cfg.syncthing.enabled,
            "running": self._running,
            "inbox_dir": str(self._inbox_dir),
            "watch_roots": [{"path": str(r.path), "root_kind": r.root_kind} for r in self._roots],
            "watermark_files": len(self._seen_stat),
            "ingested_files": self._ingested_files,
            "routed_audionotes": self._routed_audionotes,
            "storm_events": self._storm_count,
            "settle_seconds": self._settle_seconds,
            "batch_size": self._batch_size,
            "storm_threshold_files": self._cfg.syncthing.storm_threshold_files,
        }

    def _match_root(self, path: Path) -> WatchedRoot | None:
        try:
            resolved = path.resolve()
        except OSError:
            return None
        # Prefer the most specific (deepest) root match.
        best: WatchedRoot | None = None
        for root in self._roots:
            try:
                resolved.relative_to(root.path.resolve())
            except (OSError, ValueError):
                continue
            if best is None or len(root.path.parts) > len(best.path.parts):
                best = root
        return best

    def snapshot_watermark(self) -> int:
        """Record ``(mtime_ns, size_bytes)`` (and baseline ledger entries) of all existing files.

        Enforces Safety Invariant #4: existing files on startup are recorded as baseline
        without emitting notifications or destructive deletes.
        """
        self._seen_stat.clear()
        ledger = self._ensure_ledger()
        now = datetime.now(timezone.utc)
        total_count = 0

        for root in self._roots:
            if not root.path.exists():
                continue
            root_count = 0
            root_key = f"{root.root_kind}:{root.path.resolve()}"
            already_baselined = ledger.is_root_baselined(root_key) if ledger is not None else True

            for path in root.path.rglob("*"):
                if is_ignored_ingest_path(path, root.path):
                    continue
                try:
                    if not path.is_file():
                        continue
                    resolved = path.resolve()
                    st = resolved.stat()
                except OSError:
                    continue
                self._seen_stat[resolved] = (st.st_mtime_ns, st.st_size)
                root_count += 1
                total_count += 1

                if ledger is not None and not already_baselined and ledger.get(resolved) is None:
                    try:
                        sha = compute_sha256(resolved)
                        ledger.mark_baseline(
                            resolved,
                            root.root_kind,
                            sha256=sha,
                            mtime_ns=st.st_mtime_ns,
                            size_bytes=st.st_size,
                            now=now,
                        )
                    except OSError:
                        continue

            if ledger is not None and not already_baselined:
                mode = self._storage.initial_scan if self._storage is not None else "baseline_only"
                ledger.mark_root_baselined(root_key, root.root_kind, mode, root_count, now=now)

        return total_count

    async def start(self) -> None:
        if not self._cfg.syncthing.enabled:
            log.info("InstantDropWatcher disabled in gateway.yml")
            return
        self._stop_event.clear()
        active_roots: list[WatchedRoot] = []
        for root in self._roots:
            try:
                root.path.mkdir(parents=True, exist_ok=True)
                active_roots.append(root)
            except OSError as exc:
                log.warning("Could not create instant drop dir %s: %s", root.path, exc)
        self._roots = active_roots
        if not self._roots:
            return
        initial = self.snapshot_watermark()
        self._running = True
        self._watch_task = asyncio.create_task(self._watch_loop(), name="instant-drop-watcher")
        log.info(
            "InstantDropWatcher active on %d root(s) (%s; watermarked %d file(s), "
            "settle=%.1fs, batch_size=%d, storm_cap=%d)",
            len(self._roots),
            ", ".join(str(r.path) for r in self._roots),
            initial,
            self._settle_seconds,
            self._batch_size,
            self._cfg.syncthing.storm_threshold_files,
        )

    async def stop(self) -> None:
        self._running = False
        self._stop_event.set()
        for task in (self._flush_task, self._watch_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._flush_task = None
        self._watch_task = None
        self._pending_obs.clear()
        if self._owns_ledger and self._ledger is not None:
            self._ledger.close()
            self._ledger = None
            self._owns_ledger = False

    def enqueue_paths(self, paths: list[Path] | set[Path]) -> None:
        """Queue candidate instant-drop paths into the settle-down debounce window."""
        added = False
        now_mono = time.monotonic()
        for raw in paths:
            p = Path(raw)
            root = self._match_root(p)
            if root is None or is_ignored_ingest_path(p, root.path):
                continue
            try:
                resolved = p.resolve()
                st = resolved.stat()
            except OSError:
                continue
            if not resolved.is_file():
                continue
            prev = self._pending_obs.get(resolved)
            if prev is None or (prev.mtime_ns, prev.size_bytes) != (st.st_mtime_ns, st.st_size):
                self._pending_obs[resolved] = _ObservedStat(
                    mtime_ns=st.st_mtime_ns,
                    size_bytes=st.st_size,
                    observed_mono=now_mono,
                )
            added = True
        if not added:
            return
        self._schedule_flush(self._settle_seconds)

    def _schedule_flush(self, delay_seconds: float) -> None:
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = asyncio.create_task(
            self._debounced_flush(max(0.0, delay_seconds)),
            name="instant-drop-settle",
        )

    async def _debounced_flush(self, delay_seconds: float) -> None:
        try:
            await asyncio.sleep(delay_seconds)
        except asyncio.CancelledError:
            return
        await self.flush_pending()

    async def _dispatch_audionote(self, path: Path, sha256: str) -> dict[str, Any]:
        """Dispatch a settled ``device_audionotes`` file to ``VoiceNoteRouter`` / ``AudioIntentRouter``."""
        assert self._voice_notes is not None

        # Prefer W2-D's dedicated process_audio_file(..., channel_hint="device_audionotes") seam.
        process_fn = getattr(self._voice_notes, "process_audio_file", None)
        if callable(process_fn):
            sig = inspect.signature(process_fn)
            kwargs: dict[str, Any] = {}
            if "channel_hint" in sig.parameters:
                kwargs["channel_hint"] = "device_audionotes"
            if "metadata" in sig.parameters:
                kwargs["metadata"] = {
                    "channel_hint": "device_audionotes",
                    "root_kind": "device_audionotes",
                    "sha256": sha256,
                }
            res = await process_fn(path, **kwargs)
            route = getattr(res, "route", "note") if res is not None else "note"
            return {"route": str(route), "path": str(path)}

        req_fields = getattr(VoiceNoteIngestRequest, "model_fields", {})
        req_kwargs: dict[str, Any] = {
            "audio_path": str(path),
            "source": "syncthing",
            "metadata": {
                "channel_hint": "device_audionotes",
                "root_kind": "device_audionotes",
                "sha256": sha256,
            },
        }
        if "channel_hint" in req_fields:
            req_kwargs["channel_hint"] = "device_audionotes"
        req = VoiceNoteIngestRequest(**req_kwargs)

        ingest_fn = self._voice_notes.ingest
        sig = inspect.signature(ingest_fn)
        call_kwargs: dict[str, Any] = {"forward_chat": False}
        if "channel_hint" in sig.parameters:
            call_kwargs["channel_hint"] = "device_audionotes"

        res = await ingest_fn(req, **call_kwargs)
        route = getattr(res, "route", "chat") if res is not None else "chat"
        return {"route": str(route), "path": str(path)}

    async def flush_pending(self, *, force_settled: bool = False) -> dict[str, Any]:
        """Verify settle-down stability, enforce storm/batch caps, dedup, and dispatch."""
        snapshot = dict(self._pending_obs)
        self._pending_obs.clear()
        self._flush_task = None
        if not snapshot:
            return {"emitted": 0, "audionotes": 0, "storm": False, "rescheduled": 0}

        now_mono = time.monotonic()
        settled_items: list[tuple[WatchedRoot, Path, str, int, int]] = []
        still_settling: dict[Path, _ObservedStat] = {}

        for path, obs in sorted(snapshot.items(), key=lambda kv: str(kv[0])):
            root = self._match_root(path)
            if root is None or is_ignored_ingest_path(path, root.path):
                continue
            try:
                resolved = path.resolve()
                if not resolved.is_file():
                    continue
                st = resolved.stat()
            except OSError:
                continue

            # Safety Invariant #2: stat must remain unchanged over settle_seconds.
            if (st.st_mtime_ns, st.st_size) != (obs.mtime_ns, obs.size_bytes):
                still_settling[resolved] = _ObservedStat(
                    mtime_ns=st.st_mtime_ns,
                    size_bytes=st.st_size,
                    observed_mono=now_mono,
                )
                continue

            if not force_settled and (now_mono - obs.observed_mono) < self._settle_seconds:
                still_settling[resolved] = obs
                continue

            prev_stat = self._seen_stat.get(resolved)
            if prev_stat is not None and prev_stat == (st.st_mtime_ns, st.st_size):
                continue

            try:
                rel_str = str(resolved.relative_to(root.path.resolve()))
            except ValueError:
                continue
            settled_items.append((root, resolved, rel_str, st.st_mtime_ns, st.st_size))

        if still_settling:
            self._pending_obs.update(still_settling)
            remaining = max(
                0.01,
                min(
                    max(0.0, self._settle_seconds - (now_mono - o.observed_mono))
                    for o in still_settling.values()
                ),
            )
            self._schedule_flush(remaining)

        if not settled_items:
            return {
                "emitted": 0,
                "audionotes": 0,
                "storm": False,
                "rescheduled": len(still_settling),
            }

        # Update watermark immediately for settled items so repeats are suppressed.
        for _root, resolved, _rel, mtime_ns, size_bytes in settled_items:
            self._seen_stat[resolved] = (mtime_ns, size_bytes)

        threshold = self._cfg.syncthing.storm_threshold_files
        if len(settled_items) > threshold:
            self._storm_count += 1
            paths_only = [item[1] for item in settled_items]
            if (now_mono - self._last_storm_monotonic) >= self._storm_cooldown_seconds:
                self._last_storm_monotonic = now_mono
                log.warning(
                    "InstantDropWatcher resync storm detected: %d files (> %d cap)",
                    len(settled_items),
                    threshold,
                )
                if self._on_storm is not None:
                    try:
                        await self._on_storm(paths_only)
                    except Exception:
                        log.warning("InstantDropWatcher storm handler failed", exc_info=True)
            else:
                log.debug(
                    "Suppressed repeated Syncthing storm notice (%d files within cooldown)",
                    len(settled_items),
                )
            return {
                "emitted": 0,
                "audionotes": 0,
                "storm": True,
                "count": len(settled_items),
                "rescheduled": len(still_settling),
            }

        ledger = self._ensure_ledger()
        now_dt = datetime.now(timezone.utc)
        blocks = chunk_feasible_blocks(settled_items, self._batch_size)
        audionote_count = 0
        emitted_count = 0
        counts_by_root: dict[str, dict[str, int]] = {}

        for block in blocks:
            inbox_attachments: list[InboundAttachment] = []
            latest_mtime_ms = 0
            first_rel = ""

            for root, resolved, rel_str, mtime_ns, size_bytes in block:
                try:
                    sha = compute_sha256(resolved)
                except OSError:
                    continue

                if ledger is not None:
                    existing = ledger.get(resolved)
                    if (
                        existing is not None
                        and existing.sha256 == sha
                        and existing.status
                        in (
                            "processed",
                            "baseline",
                        )
                    ):
                        continue
                    ledger.mark_settled(
                        resolved,
                        root.root_kind,
                        sha256=sha,
                        mtime_ns=mtime_ns,
                        size_bytes=size_bytes,
                        now=now_dt,
                    )

                if (
                    root.root_kind == "device_audionotes"
                    and _is_audio_file(resolved)
                    and self._voice_notes is not None
                ):
                    try:
                        outcome = await self._dispatch_audionote(resolved, sha)
                        audionote_count += 1
                        counts_by_root.setdefault("device_audionotes", {})["processed"] = (
                            counts_by_root.get("device_audionotes", {}).get("processed", 0) + 1
                        )
                        if ledger is not None:
                            ledger.mark_processed(
                                resolved,
                                "device_audionotes",
                                sha256=sha,
                                disposition=f"audionote:{outcome.get('route', 'chat')}",
                                now=now_dt,
                                meta={"channel_hint": "device_audionotes"},
                            )
                    except Exception as exc:
                        log.warning("Failed to route audionote %s: %s", resolved.name, exc)
                        counts_by_root.setdefault("device_audionotes", {})["retry"] = (
                            counts_by_root.get("device_audionotes", {}).get("retry", 0) + 1
                        )
                        if ledger is not None:
                            ledger.mark_retry(
                                resolved,
                                "device_audionotes",
                                error=str(exc),
                                sha256=sha,
                                now=now_dt,
                            )
                    continue

                mtime_ms = max(1, mtime_ns // 1_000_000)
                sender_key = f"syncthing:{rel_str}"
                if self._db is not None:
                    try:
                        is_new = await self._db.record_inbound_dedup(
                            "syncthing",
                            sender_key,
                            mtime_ms,
                            "file",
                        )
                        if not is_new:
                            continue
                    except Exception:
                        log.debug("InstantDrop dedup check failed for %s", rel_str, exc_info=True)

                mime, _ = mimetypes.guess_type(resolved.name)
                inbox_attachments.append(
                    InboundAttachment(
                        attachment_id=_stable_attachment_id(rel_str, mtime_ns),
                        content_type=mime or "application/octet-stream",
                        filename=resolved.name,
                        size_bytes=size_bytes,
                        local_path=resolved,
                    )
                )
                if not first_rel:
                    first_rel = rel_str
                latest_mtime_ms = max(latest_mtime_ms, mtime_ms)
                counts_by_root.setdefault(root.root_kind, {})["processed"] = (
                    counts_by_root.get(root.root_kind, {}).get("processed", 0) + 1
                )
                if ledger is not None:
                    ledger.mark_processed(
                        resolved,
                        root.root_kind,
                        sha256=sha,
                        disposition="emitted_inbound",
                        now=now_dt,
                    )

            if inbox_attachments:
                emitted_count += len(inbox_attachments)
                self._ingested_files += len(inbox_attachments)
                self._last_event_at = time.time()
                event = InboundEvent(
                    channel="syncthing",
                    sender_id=f"syncthing:{first_rel}",
                    envelope_ts=latest_mtime_ms or int(time.time() * 1000),
                    event_kind="file",
                    text="",
                    attachments=inbox_attachments,
                )
                await self._on_event(event)

        if audionote_count > 0:
            self._routed_audionotes += audionote_count
            self._last_event_at = time.time()
            if self._on_batch_digest is not None:
                digest = format_batch_digest(
                    counts_by_root,
                    title_prefix="Instant drop batch",
                )
                if digest:
                    try:
                        await self._on_batch_digest(digest)
                    except Exception:
                        log.warning("InstantDropWatcher digest callback failed", exc_info=True)

        return {
            "emitted": emitted_count,
            "audionotes": audionote_count,
            "storm": False,
            "rescheduled": len(still_settling),
        }

    async def _watch_loop(self) -> None:
        try:
            from watchfiles import Change, awatch
        except ImportError:
            log.warning("python-watchfiles not installed; InstantDropWatcher inactive")
            self._running = False
            return

        watch_dirs = [root.path for root in self._roots]
        while not self._stop_event.is_set():
            try:
                async for changes in awatch(
                    *watch_dirs,
                    stop_event=self._stop_event,
                    recursive=True,
                ):
                    if self._stop_event.is_set():
                        break
                    touched = [
                        Path(path_str)
                        for change, path_str in changes
                        if change in (Change.added, Change.modified)
                    ]
                    if touched:
                        self.enqueue_paths(touched)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("InstantDropWatcher loop error (%s); retrying in 5s", exc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                except TimeoutError:
                    continue


__all__ = [
    "InstantDropWatcher",
    "WatchedRoot",
    "is_ignored_ingest_path",
]
