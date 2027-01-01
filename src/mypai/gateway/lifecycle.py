"""Unified event-driven lifecycle engine: min-heap next-deadline scheduler, PIM watcher & startup cleanup."""

from __future__ import annotations

import asyncio
import heapq
import logging
import os
import re
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

import httpx

from mypai.defaults import default_xdg_state_home
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.chat_memory import reconcile_orphaned_sessions
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.informs import InformService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.telemetry import (
    DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    TurnTelemetryService,
)
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

STATE_KEY_PIM_REMINDED = "pim_reminded_events"
PIM_REMINDER_DEDUP_RETENTION = timedelta(hours=48)
DEFAULT_RETENTION_INTERVAL_SECONDS = 3600.0
DEFAULT_AGY_HOOK_MAX_AGE_SECONDS = 86400.0
DEFAULT_STARTUP_TMP_MAX_AGE_SECONDS = 60.0
_RPC_TURN_PID_RE = re.compile(r"-(\d+)-\d+\.json(?:\.tmp)?$")


def _is_pid_alive(pid: int) -> bool:
    """Return True if *pid* currently exists in the host/container process table."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _parse_utc_iso(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw.astimezone(timezone.utc) if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


class LifecycleEngine:
    """Min-heap ``loop.call_at`` deadline scheduler, PIM watchfiles monitor & startup cleanup."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        *,
        approvals: ApprovalService | None = None,
        asks: AskService | None = None,
        informs: InformService | None = None,
        attachments: AttachmentStore | None = None,
        presence: PrincipalPresenceState | None = None,
        event_bus: UiEventBus | None = None,
        pim: Any = None,
        retention_interval_seconds: float = DEFAULT_RETENTION_INTERVAL_SECONDS,
    ) -> None:
        self._cfg = config
        self._db = db
        self._approvals = approvals
        self._asks = asks
        self._informs = informs
        self._attachments = attachments
        self._presence = presence
        self._event_bus = event_bus
        self._pim = pim
        self._reminded_fallback: dict[str, str] = {}
        self._task: asyncio.Task[None] | None = None
        self._pim_watch_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._tick_count: int = 0
        self._retention_interval_s = max(60.0, float(retention_interval_seconds))
        self._next_retention_at: datetime | None = None
        self._deadline_heap: list[tuple[float, int, str]] = []
        self._deadline_seq: int = 0
        self._timer_handle: asyncio.TimerHandle | None = None
        self._armed_deadline_ts: float | None = None
        self._bus_listener_attached: bool = False

    def set_pim(self, pim: Any) -> None:
        self._pim = pim
        self.reschedule()

    def build_ritual_pim_context(
        self,
        *,
        ritual: Literal["morning", "evening"] = "morning",
        now: datetime | None = None,
        max_events: int = 10,
        max_unread_mail: int = 8,
    ) -> dict[str, Any] | None:
        """Build structured PIM context for morning/evening ConversationStarter rituals."""
        if self._pim is None or not self._cfg.pim.enabled:
            return None
        from mypai.gateway.pim import PimSnapshotReader, build_ritual_pim_context

        if isinstance(self._pim, PimSnapshotReader):
            return build_ritual_pim_context(
                self._pim,
                ritual=ritual,
                now=now,
                max_events=max_events,
                max_unread_mail=max_unread_mail,
            )
        ritual_fn = getattr(self._pim, "ritual_context", None)
        if callable(ritual_fn):
            res = ritual_fn(
                ritual=ritual,
                now=now,
                max_events=max_events,
                max_unread_mail=max_unread_mail,
            )
            return res if isinstance(res, dict) else None
        return None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    @property
    def armed_deadline(self) -> datetime | None:
        if self._armed_deadline_ts is None:
            return None
        return datetime.fromtimestamp(self._armed_deadline_ts, tz=timezone.utc)

    def _on_bus_event(self, ev: object) -> None:
        if self._stop_event.is_set() or not self.running:
            return
        topic = getattr(ev, "topic", "")
        if topic in ("approvals", "asks", "informs", "presence"):
            self.reschedule()

    def schedule_deadline(self, when: datetime, kind: str = "custom") -> None:
        """Push an exact UTC deadline onto the min-heap and re-arm ``loop.call_at`` if earlier."""
        utc_dt = when.astimezone(timezone.utc) if when.tzinfo else when.replace(tzinfo=timezone.utc)
        ts = utc_dt.timestamp()
        self._deadline_seq += 1
        heapq.heappush(self._deadline_heap, (ts, self._deadline_seq, kind))
        if self._armed_deadline_ts is None or ts < self._armed_deadline_ts:
            self._arm_next_timer()

    def reschedule(self) -> None:
        """Wake the scheduler to recompute exact min-heap deadlines after state mutations."""
        self._wake_event.set()

    def _cancel_timer(self) -> None:
        if self._timer_handle is not None:
            self._timer_handle.cancel()
            self._timer_handle = None
        self._armed_deadline_ts = None

    def _on_timer_fired(self) -> None:
        self._timer_handle = None
        self._armed_deadline_ts = None
        if not self._stop_event.is_set():
            self._wake_event.set()

    def _arm_next_timer(self, *, now: datetime | None = None) -> datetime | None:
        """Arm a single ``loop.call_at`` handle for the earliest deadline in the min-heap."""
        self._cancel_timer()
        if self._stop_event.is_set() or not self._deadline_heap:
            return None
        cur = now if now is not None else datetime.now(timezone.utc)
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        else:
            cur = cur.astimezone(timezone.utc)
        earliest_ts = self._deadline_heap[0][0]
        delay_s = max(0.0, earliest_ts - cur.timestamp())
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return datetime.fromtimestamp(earliest_ts, tz=timezone.utc)
        self._armed_deadline_ts = earliest_ts
        self._timer_handle = loop.call_at(loop.time() + delay_s, self._on_timer_fired)
        return datetime.fromtimestamp(earliest_ts, tz=timezone.utc)

    async def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._wake_event.clear()
        if (
            self._event_bus is not None
            and not self._bus_listener_attached
            and hasattr(self._event_bus, "add_listener")
        ):
            self._event_bus.add_listener(self._on_bus_event)
            self._bus_listener_attached = True
        # Leave orphan chat summarization strictly to PrincipalChatController.start()
        # (non-blocking background task) so startup neither blocks 30s nor runs it twice.
        await self.run_startup_cleanup(reconcile_orphans=False)
        self._task = asyncio.create_task(self._scheduler_loop(), name="gateway-lifecycle-scheduler")
        if self._pim is not None and self._cfg.pim.enabled:
            snap_path = getattr(self._pim, "snapshot_path", None)
            if isinstance(snap_path, Path):
                self._pim_watch_task = asyncio.create_task(
                    self._pim_watch_loop(snap_path),
                    name="gateway-pim-snapshot-watcher",
                )

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self._cancel_timer()
        if self._event_bus is not None and self._bus_listener_attached:
            remove_fn = getattr(self._event_bus, "remove_listener", None)
            if callable(remove_fn):
                remove_fn(self._on_bus_event)
            else:
                listeners = getattr(self._event_bus, "_listeners", None)
                if isinstance(listeners, list):
                    try:
                        listeners.remove(self._on_bus_event)
                    except ValueError:
                        pass
            self._bus_listener_attached = False
        for task in (self._pim_watch_task, self._task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._pim_watch_task = None
        self._task = None

    async def run_startup_cleanup(
        self,
        *,
        rpc_turns_dirs: list[Path] | None = None,
        tmp_scan_dirs: list[Path] | None = None,
        agy_hook_dirs: list[Path] | None = None,
        agy_hook_max_age_seconds: float = DEFAULT_AGY_HOOK_MAX_AGE_SECONDS,
        tmp_min_age_seconds: float = DEFAULT_STARTUP_TMP_MAX_AGE_SECONDS,
        reconcile_orphans: bool = True,
        now_epoch: float | None = None,
    ) -> dict[str, int]:
        """Startup-only crash-safety sweep (zero steady-state loop)."""
        now_ts = time.time() if now_epoch is None else float(now_epoch)
        summary: dict[str, int] = {
            "rpc_turn_files_removed": 0,
            "tmp_files_removed": 0,
            "agy_hook_files_removed": 0,
            "orphaned_sessions_recovered": 0,
        }

        runtime_dir = (
            Path(os.environ["XDG_RUNTIME_DIR"]) if os.environ.get("XDG_RUNTIME_DIR") else None
        )
        sys_tmp = Path(tempfile.gettempdir())
        uid = os.getuid()

        if rpc_turns_dirs is None:
            rpc_turns_dirs = [sys_tmp / f"mypai-rpc-turns-{uid}"]
            if runtime_dir is not None:
                rpc_turns_dirs.insert(0, runtime_dir / "mypai-rpc-turns")

        for turn_dir in rpc_turns_dirs:
            if not turn_dir.is_dir():
                continue
            try:
                entries = list(turn_dir.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file():
                    continue
                remove = False
                m = _RPC_TURN_PID_RE.search(entry.name)
                if m:
                    pid = int(m.group(1))
                    if not _is_pid_alive(pid):
                        remove = True
                elif entry.name.endswith(".tmp"):
                    try:
                        if (now_ts - entry.stat().st_mtime) >= tmp_min_age_seconds:
                            remove = True
                    except OSError:
                        pass
                if remove:
                    try:
                        entry.unlink(missing_ok=True)
                        summary["rpc_turn_files_removed"] += 1
                    except OSError:
                        pass

        if tmp_scan_dirs is None:
            tmp_scan_dirs = []
            att_dir = getattr(getattr(self._cfg, "attachments", None), "storage_dir", None)
            if isinstance(att_dir, (str, Path)):
                tmp_scan_dirs.append(Path(att_dir).expanduser())
            if runtime_dir is not None:
                tmp_scan_dirs.append(runtime_dir / "mypai")
                tmp_scan_dirs.append(runtime_dir / "mypai-gateway")

        for scan_dir in tmp_scan_dirs:
            if not scan_dir.is_dir():
                continue
            try:
                entries = list(scan_dir.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file():
                    continue
                is_tmp = (
                    entry.name.startswith(".tts-tmp")
                    or ".tts-tmp" in entry.name
                    or entry.name.endswith(".tmp")
                )
                if not is_tmp:
                    continue
                try:
                    if (now_ts - entry.stat().st_mtime) < tmp_min_age_seconds:
                        continue
                    entry.unlink(missing_ok=True)
                    summary["tmp_files_removed"] += 1
                except OSError:
                    pass

        if agy_hook_dirs is None:
            agy_hook_dirs = [
                default_xdg_state_home() / "mypai" / "agy-hook",
                sys_tmp / f"agy-hook-{uid}",
            ]
            if runtime_dir is not None:
                agy_hook_dirs.insert(0, runtime_dir / "agy-hook")

        for hook_dir in agy_hook_dirs:
            if not hook_dir.is_dir():
                continue
            try:
                entries = list(hook_dir.iterdir())
            except OSError:
                continue
            for entry in entries:
                if not entry.is_file() or not entry.name.endswith(".json"):
                    continue
                try:
                    if (now_ts - entry.stat().st_mtime) > agy_hook_max_age_seconds:
                        entry.unlink(missing_ok=True)
                        summary["agy_hook_files_removed"] += 1
                except OSError:
                    pass

        if (
            reconcile_orphans
            and self._db is not None
            and hasattr(self._db, "fetch_orphaned_sessions")
            and hasattr(self._db, "upsert_chat_summary")
        ):
            try:
                async with httpx.AsyncClient(timeout=5.0) as http_client:
                    summary["orphaned_sessions_recovered"] = await reconcile_orphaned_sessions(
                        self._cfg,
                        self._db,
                        http_client,
                    )
            except Exception:
                log.debug("Startup orphaned chat summary sweep skipped", exc_info=True)

        if any(summary.values()):
            log.info("Lifecycle startup crash-safety sweep: %s", summary)
        return summary

    def register_waiter(self, kind: str, item_id: str) -> asyncio.Event:
        if self._db is None:
            return asyncio.Event()
        return self._db.register_request_waiter(kind, item_id)

    def unregister_waiter(self, kind: str, item_id: str, event: asyncio.Event) -> None:
        if self._db is not None:
            self._db.unregister_request_waiter(kind, item_id, event)

    async def notify_resolved(self, kind: str, item_id: str) -> None:
        if self._db is not None:
            await self._db.notify_request_resolved(kind, item_id)

    def _publish(self, topic: str, data: dict[str, Any]) -> None:
        if self._event_bus is not None:
            try:
                self._event_bus.publish(topic, data)
            except Exception:
                pass

    @staticmethod
    def _prune_reminded_map(
        raw_map: Any,
        now: datetime,
    ) -> tuple[dict[str, str], bool]:
        if not isinstance(raw_map, dict):
            return {}, False
        cutoff = now - PIM_REMINDER_DEDUP_RETENTION
        kept: dict[str, str] = {}
        pruned = False
        for fp, ts_val in raw_map.items():
            if not isinstance(fp, str) or not isinstance(ts_val, str):
                pruned = True
                continue
            try:
                text = ts_val[:-1] + "+00:00" if ts_val.endswith(("Z", "z")) else ts_val
                parsed = datetime.fromisoformat(text)
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                else:
                    parsed = parsed.astimezone(timezone.utc)
            except ValueError:
                pruned = True
                continue
            if parsed < cutoff:
                pruned = True
                continue
            kept[fp] = ts_val
        return kept, pruned

    async def _run_pim_tick(self, *, now: datetime | None = None) -> int:
        """Sync PIM in_meeting presence and emit deterministic upcoming-event reminders."""
        if self._pim is None or not self._cfg.pim.enabled:
            return 0
        cur = now if now is not None else datetime.now(timezone.utc)
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        else:
            cur = cur.astimezone(timezone.utc)

        # 1. Read PIM summary once and sync soft in_meeting presence (never touches Pulse call-hold)
        calendar_untrusted = False
        pim_summary: Any = None
        if hasattr(self._pim, "summary"):
            try:
                try:
                    pim_summary = self._pim.summary(now=cur)
                except TypeError:
                    pim_summary = self._pim.summary()
                is_configured = bool(getattr(pim_summary, "configured", True))
                is_stale = bool(getattr(pim_summary, "stale", False))
                err_sources = {
                    str(s).strip().lower()
                    for s in (getattr(pim_summary, "error_sources", None) or ())
                    if str(s).strip()
                }
                calendar_untrusted = (
                    (not is_configured)
                    or is_stale
                    or ("calendar" in err_sources)
                    or ("snapshot" in err_sources)
                )
                if self._presence is not None:
                    in_meeting = (
                        False
                        if calendar_untrusted
                        else bool(getattr(pim_summary, "in_meeting", False))
                    )
                    changed = self._presence.update_meeting_state(
                        in_meeting,
                        quiet_presence=self._cfg.pim.in_meeting_quiet_presence,
                    )
                    if changed:
                        self._publish("presence", self._presence.snapshot(cur))
            except Exception:
                log.warning("Lifecycle PIM presence sync failed", exc_info=True)
                calendar_untrusted = True
                if self._presence is not None:
                    changed = self._presence.update_meeting_state(
                        False,
                        quiet_presence=self._cfg.pim.in_meeting_quiet_presence,
                    )
                    if changed:
                        self._publish("presence", self._presence.snapshot(cur))

        # 2. Deterministic calendar reminders (concise title + time + calendar/location only)
        if (
            calendar_untrusted
            or not self._cfg.pim.reminder_enabled
            or self._informs is None
            or not hasattr(self._pim, "due_reminders")
        ):
            return 0

        try:
            candidates = self._pim.due_reminders(
                now=cur,
                lead_minutes=self._cfg.pim.reminder_lead_minutes,
            )
        except Exception:
            log.warning("Lifecycle PIM reminder scan failed", exc_info=True)
            return 0

        use_db = (
            self._db is not None
            and hasattr(self._db, "get_state")
            and hasattr(self._db, "set_state")
        )
        if use_db:
            assert self._db is not None
            try:
                stored = await self._db.get_state(STATE_KEY_PIM_REMINDED, {})
            except Exception:
                log.debug("Could not read pim_reminded_events state", exc_info=True)
                return 0
        else:
            stored = self._reminded_fallback

        reminded_map, dirty = self._prune_reminded_map(stored, cur)
        sent = 0

        for cand in candidates:
            fp = str(cand.fingerprint)
            if fp in reminded_map:
                continue

            time_range = f"{cand.start} – {cand.end}" if cand.end else cand.start
            body_lines = [f"Time: {time_range}"]
            fields: list[tuple[str, str]] = [("Time", time_range)]
            if cand.calendar:
                body_lines.append(f"Calendar: {cand.calendar}")
                fields.append(("Calendar", cand.calendar))
            if cand.location:
                body_lines.append(f"Location: {cand.location}")
                fields.append(("Location", cand.location))

            mins_until = int(cand.minutes_until)
            title = (
                f"Starting now: {cand.title}"
                if mins_until <= 0
                else f"Upcoming in {mins_until}m: {cand.title}"
            )
            try:
                await self._informs.create_inform(
                    body="\n".join(body_lines),
                    title=title,
                    fields=fields,
                    tier="info",
                    urgency="normal",
                    source="pim-calendar",
                    idempotency_key=f"pim-reminder:{fp}",
                    metadata={
                        "pim_event_fingerprint": fp,
                        "minutes_until": mins_until,
                        "reminder_lead_minutes": int(self._cfg.pim.reminder_lead_minutes),
                    },
                )
                reminded_map[fp] = iso_utc(cur) or cur.isoformat()
                dirty = True
                sent += 1
            except Exception:
                log.warning("Failed to emit PIM calendar reminder %s", fp, exc_info=True)

        if dirty:
            if use_db:
                assert self._db is not None
                try:
                    await self._db.set_state(STATE_KEY_PIM_REMINDED, reminded_map)
                except Exception:
                    log.warning("Failed to persist pim_reminded_events state", exc_info=True)
            else:
                self._reminded_fallback = reminded_map

        return sent

    async def tick(
        self,
        *,
        prune_housekeeping: bool = False,
        now: datetime | None = None,
    ) -> dict[str, int]:
        """Run one unified lifecycle sweep across approvals, asks, informs, PIM, and timers."""
        self._tick_count += 1
        summary: dict[str, int] = {
            "approvals_expired": 0,
            "asks_answered": 0,
            "asks_expired": 0,
            "informs_timed_out": 0,
            "presence_timers_cleared": 0,
            "attachments_pruned": 0,
        }

        if self._approvals is not None:
            try:
                ap_res = await self._approvals.reap_overdue()
                summary["approvals_expired"] = len(ap_res.get("expired", []))
                if summary["approvals_expired"]:
                    self._publish(
                        "approvals",
                        {
                            "action": "lifecycle_reap",
                            "expired": summary["approvals_expired"],
                        },
                    )
            except Exception:
                log.warning("Lifecycle approval sweep failed", exc_info=True)

        if self._asks is not None:
            try:
                ask_res = await self._asks.reap_overdue()
                summary["asks_answered"] = len(ask_res.get("answered", []))
                summary["asks_expired"] = len(ask_res.get("expired", []))
                if summary["asks_answered"] or summary["asks_expired"]:
                    self._publish(
                        "asks",
                        {
                            "action": "lifecycle_reap",
                            "answered": summary["asks_answered"],
                            "expired": summary["asks_expired"],
                        },
                    )
            except Exception:
                log.warning("Lifecycle ask sweep failed", exc_info=True)

        if self._informs is not None:
            try:
                fired = await self._informs.reap_unread_timeouts()
                summary["informs_timed_out"] = len(fired)
                if summary["informs_timed_out"]:
                    self._publish(
                        "informs",
                        {"action": "unread_timeout", "count": summary["informs_timed_out"]},
                    )
            except Exception:
                log.warning("Lifecycle inform unread-timeout sweep failed", exc_info=True)

        if self._presence is not None:
            try:
                cleared = (
                    self._presence.check_timers(now=now)
                    if now is not None
                    else self._presence.check_timers()
                )
                summary["presence_timers_cleared"] = len(cleared)
                if cleared:
                    snap = (
                        self._presence.snapshot(now)
                        if now is not None
                        else self._presence.snapshot()
                    )
                    self._publish("presence", snap)
            except Exception:
                log.warning("Lifecycle presence timer check failed", exc_info=True)

        if self._pim is not None and self._cfg.pim.enabled:
            summary["pim_reminders_sent"] = 0
            try:
                summary["pim_reminders_sent"] = await self._run_pim_tick(now=now)
            except Exception:
                log.warning("Lifecycle PIM sweep failed", exc_info=True)

        if prune_housekeeping:
            if self._attachments is not None:
                try:
                    summary["attachments_pruned"] = await self._attachments.prune_expired()
                except Exception:
                    log.debug("Attachment expiry pruning skipped", exc_info=True)
            if self._db is not None:
                try:
                    await self._db.prune_expired_gateway_events()
                    await self._db.prune_expired_ui_sessions()
                except Exception:
                    log.debug("Gateway event/session pruning skipped", exc_info=True)
                for method_name, summary_key in (
                    ("prune_inbound_dedup", "inbound_dedup_pruned"),
                    ("prune_outbound_dedup", "outbound_dedup_pruned"),
                    ("prune_expired_informs", "informs_pruned"),
                    ("prune_signal_ux_state", "signal_ux_pruned"),
                ):
                    prune_fn = getattr(self._db, method_name, None)
                    if prune_fn is None and method_name == "prune_signal_ux_state":
                        prune_fn = getattr(self._db, "prune_expired_signal_ux_state", None)
                    if callable(prune_fn):
                        try:
                            pruned = await prune_fn()
                            if isinstance(pruned, int) and pruned > 0:
                                summary[summary_key] = pruned
                        except Exception:
                            log.debug("Retention prune %s skipped", method_name, exc_info=True)

        if self._db is not None and hasattr(self._db, "reap_stale_running_turn_telemetry"):
            try:
                reaped = await self._db.reap_stale_running_turn_telemetry(
                    max_age_seconds=DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
                )
                if reaped > 0:
                    summary["telemetry_reaped"] = reaped
                    log.info("Reaped %d stale running turn telemetry row(s)", reaped)
                    self._publish(
                        "telemetry",
                        {
                            "action": "stale_reap",
                            "reaped": reaped,
                        },
                    )
            except Exception:
                log.debug("Stale running turn telemetry reaping skipped", exc_info=True)

        if prune_housekeeping:
            if self._db is not None and hasattr(self._db, "prune_expired_turn_telemetry"):
                try:
                    await self._db.prune_expired_turn_telemetry()
                except Exception:
                    log.debug("Turn telemetry expiry pruning skipped", exc_info=True)
            if self._db is not None and hasattr(self._db, "upsert_weekly_telemetry_rollup"):
                try:
                    telemetry_svc = TurnTelemetryService(
                        self._db,
                        event_bus=self._event_bus,
                        retention_days=self._cfg.telemetry.retention_days,
                    )
                    await telemetry_svc.refresh_weekly_rollups()
                except Exception:
                    log.debug("Periodic weekly telemetry rollup refresh skipped", exc_info=True)

        return summary

    def _collect_pim_deadlines(self, now: datetime) -> list[tuple[datetime, str]]:
        """Extract exact meeting start/end, reminder fire, and staleness deadlines from PIM."""
        if self._pim is None or not self._cfg.pim.enabled:
            return []
        deadlines: list[tuple[datetime, str]] = []
        lead = timedelta(minutes=max(0, int(self._cfg.pim.reminder_lead_minutes)))

        compute_fn = getattr(self._pim, "_compute_state", None)
        if callable(compute_fn):
            try:
                state = compute_fn(now=now)
            except Exception:
                return deadlines
            if getattr(state, "configured", False) and not getattr(state, "stale", False):
                gen_dt = _parse_utc_iso(getattr(state, "generated_at", None))
                if gen_dt is not None:
                    stale_at = gen_dt + timedelta(minutes=int(self._cfg.pim.stale_after_minutes))
                    if stale_at > now:
                        deadlines.append((stale_at, "pim_stale"))
                active_ev = getattr(state, "active_event", None)
                if active_ev is not None and getattr(active_ev, "end_dt", None) is not None:
                    end_dt = _parse_utc_iso(active_ev.end_dt)
                    if end_dt is not None and end_dt > now:
                        deadlines.append((end_dt, "pim_meeting_end"))
                events = list(getattr(state, "today", ()) or ()) + list(
                    getattr(state, "upcoming", ()) or ()
                )
                for ev in events:
                    start_dt = _parse_utc_iso(getattr(ev, "start_dt", None))
                    end_dt = _parse_utc_iso(getattr(ev, "end_dt", None))
                    if start_dt is not None:
                        if start_dt > now:
                            deadlines.append((start_dt, "pim_meeting_start"))
                        if self._cfg.pim.reminder_enabled:
                            remind_at = start_dt - lead
                            if remind_at > now:
                                deadlines.append((remind_at, "pim_reminder"))
                    if end_dt is not None and end_dt > now:
                        deadlines.append((end_dt, "pim_meeting_end"))
        return deadlines

    async def compute_next_deadlines(
        self, *, now: datetime | None = None
    ) -> list[tuple[datetime, str]]:
        """Collect all exact future deadlines across DB, presence, PIM, and bounded retention."""
        cur = now if now is not None else datetime.now(timezone.utc)
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        else:
            cur = cur.astimezone(timezone.utc)

        deadlines: list[tuple[datetime, str]] = []

        if self._db is not None and hasattr(self._db, "get_next_lifecycle_deadlines"):
            try:
                row = await self._db.get_next_lifecycle_deadlines()
                if isinstance(row, dict):
                    for key, kind in (
                        ("next_approval_expiry", "approval_expiry"),
                        ("next_ask_expiry", "ask_expiry"),
                        ("next_inform_timeout", "inform_unread_timeout"),
                    ):
                        dt = _parse_utc_iso(row.get(key))
                        if dt is not None:
                            deadlines.append((dt, kind))
            except Exception:
                log.debug("Failed to query DB lifecycle deadlines", exc_info=True)

        if self._presence is not None:
            for attr, kind in (
                ("manual_dnd_until", "manual_dnd"),
                ("burst_dnd_until", "burst_dnd"),
            ):
                dt = _parse_utc_iso(getattr(self._presence, attr, None))
                if dt is not None and dt > cur:
                    deadlines.append((dt, kind))
            sh_fn = getattr(self._presence, "silent_hours_status", None)
            if callable(sh_fn):
                try:
                    sh = sh_fn(cur)
                    next_sh = _parse_utc_iso(getattr(sh, "next_change_at", None))
                    if next_sh is not None and next_sh > cur:
                        deadlines.append((next_sh, "silent_hours"))
                except Exception:
                    log.debug("Failed to compute silent-hours deadline", exc_info=True)

        deadlines.extend(self._collect_pim_deadlines(cur))

        if self._next_retention_at is None or self._next_retention_at <= cur:
            self._next_retention_at = cur + timedelta(seconds=self._retention_interval_s)
        deadlines.append((self._next_retention_at, "retention_prune"))
        return deadlines

    async def _rebuild_heap_and_arm(self, *, now: datetime | None = None) -> datetime | None:
        cur = now if now is not None else datetime.now(timezone.utc)
        if cur.tzinfo is None:
            cur = cur.replace(tzinfo=timezone.utc)
        else:
            cur = cur.astimezone(timezone.utc)
        cur_ts = cur.timestamp()

        # Keep externally scheduled future custom deadlines
        preserved = [
            entry for entry in self._deadline_heap if entry[2] == "custom" and entry[0] > cur_ts
        ]
        self._deadline_heap = preserved
        heapq.heapify(self._deadline_heap)

        for dt, kind in await self.compute_next_deadlines(now=cur):
            self._deadline_seq += 1
            heapq.heappush(self._deadline_heap, (dt.timestamp(), self._deadline_seq, kind))

        return self._arm_next_timer(now=cur)

    async def _pim_watch_loop(self, snapshot_path: Path) -> None:
        """Watch ``PIM/state/latest.json`` via ``watchfiles.awatch`` and resync on change."""
        try:
            from watchfiles import awatch
        except ImportError:
            log.warning("python-watchfiles not installed; PIM snapshot watcher inactive")
            return

        target_name = snapshot_path.name
        while not self._stop_event.is_set():
            watch_dir = snapshot_path.parent
            if not watch_dir.is_dir():
                watch_dir = next((p for p in snapshot_path.parents if p.is_dir()), Path("/"))
            try:
                async for changes in awatch(
                    watch_dir,
                    stop_event=self._stop_event,
                    recursive=False,
                ):
                    if self._stop_event.is_set():
                        return
                    if any(
                        Path(p).name in (target_name, snapshot_path.parent.name) for _, p in changes
                    ):
                        try:
                            await self._run_pim_tick()
                        except Exception:
                            log.warning("PIM watcher sync failed", exc_info=True)
                        self.reschedule()
                        if watch_dir != snapshot_path.parent and snapshot_path.parent.is_dir():
                            break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log.warning("PIM snapshot watcher error (%s); retrying in 5s", exc)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=5.0)
                except TimeoutError:
                    continue

    async def _scheduler_loop(self) -> None:
        """Pure event-driven min-heap deadline loop (zero steady-state 10s polling)."""
        first_pass = True
        while not self._stop_event.is_set():
            self._wake_event.clear()
            now = datetime.now(timezone.utc)
            due_retention = first_pass or (
                self._next_retention_at is not None and now >= self._next_retention_at
            )
            first_pass = False
            try:
                await self.tick(prune_housekeeping=due_retention, now=now)
                if due_retention:
                    self._next_retention_at = now + timedelta(seconds=self._retention_interval_s)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("Lifecycle scheduler tick failed", exc_info=True)

            if self._stop_event.is_set():
                break

            await self._rebuild_heap_and_arm()
            try:
                await self._wake_event.wait()
            except asyncio.CancelledError:
                raise
