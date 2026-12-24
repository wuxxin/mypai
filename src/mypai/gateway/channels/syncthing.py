"""Syncthing drop-folder watcher (~/device/inbox) with startup watermark, debounce, and storm cap."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import mimetypes
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from mypai.gateway.channels.base import InboundAttachment, InboundEvent
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase

log = logging.getLogger(__name__)

_STORM_COOLDOWN_SECONDS = 30.0


def is_ignored_syncthing_path(path: Path, inbox_root: Path) -> bool:
    """Return True for Syncthing temp/metadata files, hidden dotfiles, or paths outside inbox."""
    try:
        rel = path.resolve().relative_to(inbox_root.resolve())
    except ValueError:
        return True
    if not rel.parts:
        return True
    for part in rel.parts:
        if part.startswith("."):
            return True
        if part.startswith("~syncthing~"):
            return True
    name = rel.name.lower()
    if name.endswith(".tmp") and ("syncthing" in name or name.startswith("~")):
        return True
    return False


def _stable_attachment_id(rel_path: str, mtime_ns: int) -> str:
    digest = hashlib.sha256(f"{rel_path}:{mtime_ns}".encode()).hexdigest()[:16]
    return f"st-{digest}"


class SyncthingInboxWatcher:
    """Watches ~/device/inbox via watchfiles.awatch and emits debounced InboundEvent(channel='syncthing')."""

    name = "syncthing"

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        on_event: Callable[[InboundEvent], Awaitable[None]],
        *,
        on_storm: Callable[[list[Path]], Awaitable[None]] | None = None,
        storm_cooldown_seconds: float = _STORM_COOLDOWN_SECONDS,
    ) -> None:
        self._cfg = config
        self._db = db
        self._on_event = on_event
        self._on_storm = on_storm
        self._storm_cooldown_seconds = storm_cooldown_seconds

        self._inbox_dir = config.syncthing.inbox_dir
        self._seen_mtime_ns: dict[Path, int] = {}
        self._pending_paths: set[Path] = set()
        self._flush_task: asyncio.Task[None] | None = None
        self._watch_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._running: bool = False
        self._last_storm_monotonic: float = -1e9
        self._last_event_at: float | None = None
        self._storm_count: int = 0
        self._ingested_files: int = 0

    @property
    def inbox_dir(self) -> Path:
        return self._inbox_dir

    @property
    def running(self) -> bool:
        return self._running

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self._cfg.syncthing.enabled,
            "running": self._running,
            "inbox_dir": str(self._inbox_dir),
            "watermark_files": len(self._seen_mtime_ns),
            "ingested_files": self._ingested_files,
            "storm_events": self._storm_count,
            "debounce_seconds": self._cfg.syncthing.debounce_seconds,
            "storm_threshold_files": self._cfg.syncthing.storm_threshold_files,
        }

    def snapshot_watermark(self) -> int:
        """Record mtime_ns of all existing files so restarts never replay old drops."""
        self._seen_mtime_ns.clear()
        if not self._inbox_dir.exists():
            return 0
        count = 0
        for path in self._inbox_dir.rglob("*"):
            if is_ignored_syncthing_path(path, self._inbox_dir):
                continue
            try:
                if not path.is_file():
                    continue
                st = path.stat()
            except OSError:
                continue
            self._seen_mtime_ns[path.resolve()] = st.st_mtime_ns
            count += 1
        return count

    async def start(self) -> None:
        if not self._cfg.syncthing.enabled:
            log.info("Syncthing inbox watcher disabled in gateway.yml")
            return
        self._stop_event.clear()
        try:
            self._inbox_dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log.warning("Could not create Syncthing inbox dir %s: %s", self._inbox_dir, exc)
            return
        initial = self.snapshot_watermark()
        self._running = True
        self._watch_task = asyncio.create_task(self._watch_loop(), name="syncthing-inbox-watcher")
        log.info(
            "Syncthing inbox watcher active on %s (watermarked %d existing file(s), "
            "debounce=%.1fs, storm_cap=%d)",
            self._inbox_dir,
            initial,
            self._cfg.syncthing.debounce_seconds,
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
        self._pending_paths.clear()

    def enqueue_paths(self, paths: list[Path] | set[Path]) -> None:
        """Queue candidate file paths into the debounce window (used by awatch and tests)."""
        added = False
        for raw in paths:
            p = Path(raw)
            if is_ignored_syncthing_path(p, self._inbox_dir):
                continue
            self._pending_paths.add(p)
            added = True
        if not added:
            return
        if self._flush_task is not None and not self._flush_task.done():
            self._flush_task.cancel()
        self._flush_task = asyncio.create_task(self._debounced_flush(), name="syncthing-debounce")

    async def _debounced_flush(self) -> None:
        try:
            await asyncio.sleep(self._cfg.syncthing.debounce_seconds)
        except asyncio.CancelledError:
            return
        await self.flush_pending()

    async def flush_pending(self) -> dict[str, Any]:
        """Process all debounced paths: filter, watermark, enforce storm cap, dedup, and emit."""
        candidates = sorted(self._pending_paths)
        self._pending_paths.clear()
        self._flush_task = None
        if not candidates:
            return {"emitted": 0, "storm": False}

        fresh: list[tuple[Path, str, int, int]] = []
        root_resolved = self._inbox_dir.resolve()
        for path in candidates:
            if is_ignored_syncthing_path(path, self._inbox_dir):
                continue
            try:
                resolved = path.resolve()
                if not resolved.is_file():
                    continue
                st = resolved.stat()
            except OSError:
                continue

            prev_mtime = self._seen_mtime_ns.get(resolved)
            if prev_mtime is not None and st.st_mtime_ns <= prev_mtime:
                continue

            self._seen_mtime_ns[resolved] = st.st_mtime_ns
            try:
                rel_str = str(resolved.relative_to(root_resolved))
            except ValueError:
                continue
            fresh.append((resolved, rel_str, st.st_mtime_ns, st.st_size))

        if not fresh:
            return {"emitted": 0, "storm": False}

        threshold = self._cfg.syncthing.storm_threshold_files
        if len(fresh) > threshold:
            self._storm_count += 1
            now_mono = time.monotonic()
            paths_only = [item[0] for item in fresh]
            if (now_mono - self._last_storm_monotonic) >= self._storm_cooldown_seconds:
                self._last_storm_monotonic = now_mono
                log.warning(
                    "Syncthing resync storm detected: %d files (> %d cap) in %s",
                    len(fresh),
                    threshold,
                    self._inbox_dir,
                )
                if self._on_storm is not None:
                    try:
                        await self._on_storm(paths_only)
                    except Exception:
                        log.warning("Syncthing storm handler failed", exc_info=True)
            else:
                log.debug(
                    "Suppressed repeated Syncthing storm notice (%d files within cooldown)",
                    len(fresh),
                )
            return {"emitted": 0, "storm": True, "count": len(fresh)}

        attachments: list[InboundAttachment] = []
        latest_mtime_ms = 0
        first_rel = ""
        for resolved, rel_str, mtime_ns, size_bytes in fresh:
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
                    log.debug("Syncthing dedup check failed for %s", rel_str, exc_info=True)

            mime, _ = mimetypes.guess_type(resolved.name)
            attachments.append(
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

        if not attachments:
            return {"emitted": 0, "storm": False}

        self._ingested_files += len(attachments)
        self._last_event_at = time.time()
        event = InboundEvent(
            channel="syncthing",
            sender_id=f"syncthing:{first_rel}",
            envelope_ts=latest_mtime_ms or int(time.time() * 1000),
            event_kind="file",
            text="",
            attachments=attachments,
        )
        await self._on_event(event)
        return {"emitted": len(attachments), "storm": False}

    async def _watch_loop(self) -> None:
        try:
            from watchfiles import Change, awatch
        except ImportError:
            log.warning("python-watchfiles not installed; Syncthing inbox watcher inactive")
            self._running = False
            return

        while not self._stop_event.is_set():
            try:
                async for changes in awatch(
                    self._inbox_dir,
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
                log.warning("Syncthing watch loop error (%s); retrying in 5s", exc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                except TimeoutError:
                    continue
