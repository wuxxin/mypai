"""Formal Session Lifecycle State Machine & Two-Stage Stall Watchdog."""

from __future__ import annotations

import inspect
import logging
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from mypai.gateway.schemas import InformCreateRequest
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)


class SessionLifecycleState(str, Enum):
    """Canonical Phase 21 formal session lifecycle states."""

    STANDBY = "standby"
    IDLE = "idle"
    WAITING = "waiting"
    RUNNING = "running"
    STALLED = "stalled"
    ABORTED = "aborted"
    FINISHED = "finished"


class SessionKindClass(str, Enum):
    """Session taxonomy governing normal vs abnormal idle and auto-standby behavior."""

    NAMED_PERSISTENT = "named_persistent"
    RPC_WORKFLOW = "rpc_workflow"
    INTERACTIVE_TERMINAL = "interactive_terminal"


StallReason = Literal[
    "pid_dead",
    "orphaned_wait",
    "turn_inactivity_timeout",
    "hard_ceiling_exceeded",
    "abnormal_workflow_idle",
]

_ALL_STATES = frozenset(SessionLifecycleState)

VALID_TRANSITIONS: dict[
    SessionKindClass,
    dict[SessionLifecycleState, frozenset[SessionLifecycleState]],
] = {
    SessionKindClass.NAMED_PERSISTENT: {
        SessionLifecycleState.STANDBY: frozenset(
            {
                SessionLifecycleState.IDLE,
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.STANDBY,
            }
        ),
        SessionLifecycleState.IDLE: frozenset(
            {
                SessionLifecycleState.STANDBY,
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.WAITING,
                SessionLifecycleState.STALLED,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.IDLE,
            }
        ),
        SessionLifecycleState.WAITING: frozenset(
            {
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.IDLE,
                SessionLifecycleState.STANDBY,
                SessionLifecycleState.STALLED,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.WAITING,
            }
        ),
        SessionLifecycleState.RUNNING: frozenset(
            {
                SessionLifecycleState.IDLE,
                SessionLifecycleState.WAITING,
                SessionLifecycleState.STANDBY,
                SessionLifecycleState.STALLED,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.RUNNING,
            }
        ),
        SessionLifecycleState.STALLED: frozenset(
            {
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.IDLE,
                SessionLifecycleState.STANDBY,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.STALLED,
            }
        ),
        SessionLifecycleState.ABORTED: frozenset(
            {
                SessionLifecycleState.IDLE,
                SessionLifecycleState.STANDBY,
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.ABORTED,
            }
        ),
        SessionLifecycleState.FINISHED: frozenset(
            {
                SessionLifecycleState.STANDBY,
                SessionLifecycleState.IDLE,
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.FINISHED,
            }
        ),
    },
    SessionKindClass.RPC_WORKFLOW: {
        SessionLifecycleState.RUNNING: frozenset(
            {
                SessionLifecycleState.WAITING,
                SessionLifecycleState.IDLE,
                SessionLifecycleState.STALLED,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.FINISHED,
                SessionLifecycleState.RUNNING,
            }
        ),
        SessionLifecycleState.WAITING: frozenset(
            {
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.STALLED,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.FINISHED,
                SessionLifecycleState.WAITING,
            }
        ),
        SessionLifecycleState.IDLE: frozenset(
            {
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.STALLED,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.FINISHED,
                SessionLifecycleState.IDLE,
            }
        ),
        SessionLifecycleState.STALLED: frozenset(
            {
                SessionLifecycleState.RUNNING,
                SessionLifecycleState.ABORTED,
                SessionLifecycleState.FINISHED,
                SessionLifecycleState.STALLED,
            }
        ),
        SessionLifecycleState.ABORTED: frozenset({SessionLifecycleState.ABORTED}),
        SessionLifecycleState.FINISHED: frozenset({SessionLifecycleState.FINISHED}),
        SessionLifecycleState.STANDBY: frozenset(
            {SessionLifecycleState.RUNNING, SessionLifecycleState.STANDBY}
        ),
    },
    SessionKindClass.INTERACTIVE_TERMINAL: {state: _ALL_STATES for state in SessionLifecycleState},
}


def can_transition(
    session_class: SessionKindClass,
    from_state: SessionLifecycleState,
    to_state: SessionLifecycleState,
) -> bool:
    """Return True when ``from_state -> to_state`` is allowed for *session_class*."""
    allowed = VALID_TRANSITIONS.get(session_class, {}).get(from_state, frozenset())
    return to_state in allowed


def classify_session_kind(
    target_id: str,
    *,
    kind: str | None = None,
    owner: str | None = None,
    session_type: str | None = None,
) -> SessionKindClass:
    """Classify a session target into named persistent, RPC/workflow, or interactive terminal."""
    tid = target_id.strip().lower()
    st_low = (session_type or "").strip().lower()
    owner_low = (owner or "").strip().lower()
    kind_low = (kind or "").strip().lower()

    if tid.startswith("dagu:") or st_low == "workflow" or owner_low == "dagu":
        return SessionKindClass.RPC_WORKFLOW
    if (
        tid.startswith("pid:")
        or tid.startswith("agy:")
        or st_low in ("interactive-terminal", "interactive-gui")
    ):
        return SessionKindClass.INTERACTIVE_TERMINAL
    if tid.startswith("session:") or owner_low == "gateway" or kind_low in ("chat", "agent"):
        return SessionKindClass.NAMED_PERSISTENT
    return SessionKindClass.RPC_WORKFLOW


def is_idle_abnormal(session_class: SessionKindClass) -> bool:
    """Return True when sitting in ``idle`` indicates an abnormal unfinished state."""
    return session_class == SessionKindClass.RPC_WORKFLOW


def derive_lifecycle_state(
    *,
    raw_state: str | None = None,
    active: bool = False,
    busy: bool = False,
    enabled: bool = True,
    last_outcome: str | None = None,
    waiting_on_principal: bool = False,
    stalled: bool = False,
    session_class: SessionKindClass = SessionKindClass.NAMED_PERSISTENT,
) -> SessionLifecycleState:
    """Map raw runtime state flags into the canonical Phase 21 ``SessionLifecycleState``."""
    if stalled:
        return SessionLifecycleState.STALLED

    st = (raw_state or "").strip().lower()
    outcome = (last_outcome or "").strip().lower()

    if st == "stalled":
        return SessionLifecycleState.STALLED

    if session_class == SessionKindClass.NAMED_PERSISTENT:
        if not enabled or st == "disabled":
            return SessionLifecycleState.STANDBY
        if st in ("aborted", "cancelled", "canceled"):
            return SessionLifecycleState.ABORTED
        if st in ("finished", "done", "completed"):
            return SessionLifecycleState.FINISHED
        if not active:
            if st in ("waking", "running", "busy"):
                return SessionLifecycleState.RUNNING
            if outcome == "aborted" and st == "aborted":
                return SessionLifecycleState.ABORTED
            return SessionLifecycleState.STANDBY
        if waiting_on_principal or st == "waiting":
            return SessionLifecycleState.WAITING
        if busy or st in ("running", "busy", "working", "waking"):
            return SessionLifecycleState.RUNNING
        return SessionLifecycleState.IDLE

    if session_class == SessionKindClass.RPC_WORKFLOW:
        if st in ("aborted", "cancelled", "canceled"):
            return SessionLifecycleState.ABORTED
        if st in (
            "finished",
            "done",
            "completed",
            "succeeded",
            "success",
            "failed",
            "error",
            "stopped",
            "exited",
            "dead",
        ):
            return SessionLifecycleState.FINISHED
        if waiting_on_principal or st in ("waiting", "wait", "paused", "hitl"):
            return SessionLifecycleState.WAITING
        if busy or st in ("running", "busy", "working", "active", "queued", "started"):
            return SessionLifecycleState.RUNNING
        return SessionLifecycleState.IDLE

    # INTERACTIVE_TERMINAL
    if st in ("aborted", "cancelled", "canceled"):
        return SessionLifecycleState.ABORTED
    if st in ("finished", "done", "completed", "stopped", "exited", "dead", "offline"):
        return SessionLifecycleState.FINISHED
    if waiting_on_principal or st == "waiting":
        return SessionLifecycleState.WAITING
    if busy or st in ("running", "busy", "working"):
        return SessionLifecycleState.RUNNING
    return SessionLifecycleState.IDLE


def compute_steerability(
    *,
    target_id: str,
    enabled: bool = True,
    raw_state: str | None = None,
    lifecycle_state: SessionLifecycleState | str | None = None,
    session_type: str | None = None,
    title: str | None = None,
    harness: str | None = None,
) -> tuple[bool, str | None]:
    """Compute authoritative server-side ``(steerable, steer_target)`` for any session target.

    Non-steerable targets (``dagu:*``, ``agy:*``, ``pulse``, ``stopped``, ``finished``,
    disabled sessions, and Antigravity GUI peers) strictly return ``(False, None)``.
    """
    tid = target_id.strip()
    if not tid or not enabled:
        return False, None

    low = tid.lower()
    if low in ("pulse", "dagu", "agy") or low.startswith(("pulse:", "dagu:", "agy:")):
        return False, None

    st_low = (raw_state or "").strip().lower()
    lc_low = (
        lifecycle_state.value
        if isinstance(lifecycle_state, SessionLifecycleState)
        else str(lifecycle_state or "").strip().lower()
    )
    if st_low in ("disabled", "stopped", "finished", "dead", "exited", "offline", "unreachable"):
        return False, None
    if lc_low in ("finished",):
        return False, None

    type_low = (session_type or "").strip().lower()
    title_low = (title or "").strip().lower()
    harness_low = (harness or "").strip().lower()
    if (
        type_low in ("interactive-gui", "workflow")
        or harness_low in ("antigravity", "agy", "pulse", "dagu")
        or "antigravity" in title_low
        or title_low.startswith("agy:")
        or title_low == "agy"
    ):
        return False, None

    if tid.startswith("session:"):
        sname = tid[len("session:") :].strip()
        if not sname:
            return False, None
        return True, f"session:{sname}"

    if tid.startswith("pid:"):
        pid_raw = tid[len("pid:") :].strip()
        if not pid_raw.isdigit() or int(pid_raw) <= 0:
            return False, None
        if lc_low == "aborted":
            return False, None
        return True, f"pid:{int(pid_raw)}"

    return False, None


def enrich_session_status(
    raw: dict[str, Any],
    *,
    session_class: SessionKindClass | None = None,
) -> dict[str, Any]:
    """Ensure a session status dict carries canonical Phase 21 lifecycle and steerability fields."""
    out = dict(raw)
    name = str(out.get("name") or "").strip()
    target_id = str(out.get("id") or (f"session:{name}" if name else "")).strip()
    sclass = session_class or classify_session_kind(
        target_id,
        kind=str(out.get("kind") or "") or None,
        owner=str(out.get("owner") or "") or None,
        session_type=str(out.get("type") or "") or None,
    )
    enabled = out.get("enabled") is not False
    raw_state = str(out.get("state") or out.get("status") or "").strip() or None
    active = bool(out.get("active", raw_state in ("active", "running", "busy", "working")))
    busy = bool(out.get("busy", raw_state in ("running", "busy", "working")))
    stall_reason = out.get("stall_reason")
    waiting = bool(out.get("waiting_on_principal", False)) or (
        str(out.get("lifecycle_state") or "").lower() == "waiting"
    )

    if "lifecycle_state" not in out or not out.get("lifecycle_state"):
        lc = derive_lifecycle_state(
            raw_state=raw_state,
            active=active,
            busy=busy,
            enabled=enabled,
            last_outcome=str(out.get("lifecycle") or "") or None,
            waiting_on_principal=waiting,
            stalled=bool(stall_reason),
            session_class=sclass,
        )
        out["lifecycle_state"] = lc.value
    else:
        lc = derive_lifecycle_state(
            raw_state=str(out["lifecycle_state"]),
            active=active,
            busy=busy,
            enabled=enabled,
            stalled=bool(stall_reason),
            session_class=sclass,
        )

    out.setdefault("stall_reason", None)
    out.setdefault("context_tokens", 0)
    out.setdefault("max_context_tokens", None)
    if "idle_standby_remaining_seconds" not in out:
        out["idle_standby_remaining_seconds"] = out.get("idle_remaining_s")

    steerable, steer_target = compute_steerability(
        target_id=target_id,
        enabled=enabled,
        raw_state=raw_state,
        lifecycle_state=lc,
        session_type=str(out.get("type") or "") or None,
        title=str(out.get("title") or out.get("session_title") or "") or None,
        harness=str(out.get("harness") or "") or None,
    )
    out["steerable"] = steerable
    out["steer_target"] = steer_target
    return out


def default_pid_is_alive(pid: int) -> bool:
    """Zero-subprocess POSIX PID liveness probe."""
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


def _parse_iso_utc(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@dataclass(slots=True)
class WatchdogConfig:
    """Configuration knobs for the Two-Stage Stall Watchdog."""

    default_turn_timeout_seconds: float = 300.0
    hard_abort_ceiling_seconds: float | None = 900.0
    workflow_idle_stall_seconds: float = 120.0
    alert_cooldown_seconds: float = 300.0


@dataclass(slots=True)
class WatchdogTarget:
    """Normalized session/run state inspected by Stage 1 of the Stall Watchdog."""

    target_id: str
    session_name: str | None = None
    session_class: SessionKindClass = SessionKindClass.NAMED_PERSISTENT
    lifecycle_state: SessionLifecycleState = SessionLifecycleState.RUNNING
    pid: int | None = None
    busy: bool = False
    turn_id: str | None = None
    turn_started_at: datetime | None = None
    last_activity_at: datetime | None = None
    turn_timeout_seconds: float | None = None
    hard_abort_ceiling_seconds: float | None = None
    steerable: bool = False
    steer_target: str | None = None
    pending_approval_ids: list[str] = field(default_factory=list)
    pending_ask_ids: list[str] = field(default_factory=list)
    live_view_route: str | None = None


@dataclass(slots=True)
class Stage1ProbeResult:
    """Deterministic zero-LLM probe output for one session target."""

    target_id: str
    stalled: bool
    stall_reason: StallReason | None = None
    detail: str = ""
    inactivity_seconds: float = 0.0
    turn_elapsed_seconds: float = 0.0
    hard_ceiling_exceeded: bool = False
    waiting_on_live_principal_request: bool = False
    orphaned_wait_ids: list[str] = field(default_factory=list)
    checked_at: str = ""


@dataclass(slots=True)
class WatchdogActionResult:
    """Outcome of running Stage 1 + Stage 2 escalation on one target."""

    target_id: str
    probe: Stage1ProbeResult
    marked_stalled: bool = False
    cleared_stall: bool = False
    alert_emitted: bool = False
    inform_id: str | None = None
    auto_aborted: bool = False


def build_stall_alert_metadata(
    target: WatchdogTarget,
    probe: Stage1ProbeResult,
) -> dict[str, Any]:
    """Build 1-click ``[Live View] [Steer] [Abort]`` attention metadata for a stalled session."""
    live_route = target.live_view_route
    if not live_route:
        if target.session_name:
            live_route = f"/ui/sessions/live/rpc/{target.session_name}"
        elif target.target_id.startswith("session:"):
            sname = target.target_id[len("session:") :]
            live_route = f"/ui/sessions/live/rpc/{sname}"
        elif target.target_id.startswith("dagu:"):
            rest = target.target_id[len("dagu:") :]
            live_route = f"/ui/sessions/live/dagu/{rest}"
        else:
            live_route = "#/sessions"

    actions: list[dict[str, Any]] = [
        {
            "id": "live_view",
            "label": "Live View",
            "route": live_route,
            "target": target.target_id,
        },
        {
            "id": "steer",
            "label": "Steer",
            "enabled": bool(target.steerable and target.steer_target),
            "target": target.steer_target,
            "endpoint": "/ui/sessions/steer",
        },
        {
            "id": "abort",
            "label": "Abort",
            "enabled": target.target_id.startswith("session:"),
            "target": target.target_id,
            "endpoint": "/ui/sessions/abort",
        },
    ]
    return {
        "watchdog": {
            "stage": 2,
            "target_id": target.target_id,
            "session_name": target.session_name,
            "session_class": target.session_class.value,
            "turn_id": target.turn_id,
            "pid": target.pid,
            "stall_reason": probe.stall_reason,
            "detail": probe.detail,
            "inactivity_seconds": round(probe.inactivity_seconds, 1),
            "turn_elapsed_seconds": round(probe.turn_elapsed_seconds, 1),
            "hard_ceiling_exceeded": probe.hard_ceiling_exceeded,
            "orphaned_wait_ids": list(probe.orphaned_wait_ids),
            "actions": actions,
        }
    }


def _matches_target_request(req: dict[str, Any], target: WatchdogTarget) -> bool:
    req_sess = str(req.get("session_name") or "").strip()
    req_src = str(req.get("source") or "").strip()
    candidates = {target.target_id}
    if target.session_name:
        candidates.add(target.session_name)
        candidates.add(f"session:{target.session_name}")
    return bool((req_sess and req_sess in candidates) or (req_src and req_src in candidates))


class SessionStallWatchdog:
    """Two-Stage Stall Watchdog (Stage 1: Zero-LLM Probe; Stage 2: Escalate + Hard Ceiling Abort)."""

    def __init__(
        self,
        config: WatchdogConfig | None = None,
        *,
        informs: Any = None,
        approvals: Any = None,
        asks: Any = None,
        event_bus: Any = None,
        pid_alive_fn: Callable[[int], bool] | None = None,
    ) -> None:
        self._cfg = config or WatchdogConfig()
        self._informs = informs
        self._approvals = approvals
        self._asks = asks
        self._event_bus = event_bus
        self._pid_alive_fn = pid_alive_fn or default_pid_is_alive
        self._last_alert_at: dict[tuple[str, str | None, str | None], datetime] = {}
        self._stalled_targets: dict[str, str] = {}

    @property
    def config(self) -> WatchdogConfig:
        return self._cfg

    @property
    def stalled_targets(self) -> dict[str, str]:
        return dict(self._stalled_targets)

    def attach_services(
        self,
        *,
        informs: Any = None,
        approvals: Any = None,
        asks: Any = None,
        event_bus: Any = None,
    ) -> None:
        """Attach gateway services constructed after initial watchdog instantiation."""
        if informs is not None:
            self._informs = informs
        if approvals is not None:
            self._approvals = approvals
        if asks is not None:
            self._asks = asks
        if event_bus is not None:
            self._event_bus = event_bus

    def _now(self, now: datetime | None) -> datetime:
        if now is None:
            return datetime.now(timezone.utc)
        return now if now.tzinfo is not None else now.replace(tzinfo=timezone.utc)

    def probe_stage1(
        self,
        target: WatchdogTarget,
        *,
        now: datetime | None = None,
        open_approvals: list[dict[str, Any]] | None = None,
        open_asks: list[dict[str, Any]] | None = None,
    ) -> Stage1ProbeResult:
        """Stage 1 (Zero-LLM deterministic probe): PID liveness, orphaned AP/AK waits, activity timeout."""
        cur = self._now(now)
        checked_iso = iso_utc(cur) or ""

        # Terminal or standby states are never stalled.
        if target.lifecycle_state in (
            SessionLifecycleState.STANDBY,
            SessionLifecycleState.FINISHED,
            SessionLifecycleState.ABORTED,
        ):
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=False,
                checked_at=checked_iso,
            )

        ref_activity = target.last_activity_at or target.turn_started_at
        inactivity_s = (
            max(0.0, (cur - ref_activity).total_seconds()) if ref_activity is not None else 0.0
        )
        turn_elapsed_s = (
            max(0.0, (cur - target.turn_started_at).total_seconds())
            if target.turn_started_at is not None
            else inactivity_s
        )

        # 1. PID liveness probe
        if target.pid is not None and not self._pid_alive_fn(target.pid):
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=True,
                stall_reason="pid_dead",
                detail=f"Process PID {target.pid} is no longer alive",
                inactivity_seconds=inactivity_s,
                turn_elapsed_seconds=turn_elapsed_s,
                hard_ceiling_exceeded=False,
                checked_at=checked_iso,
            )

        # 2. Orphaned AP- / AK- wait probe
        approvals_by_id: dict[str, dict[str, Any]] = {
            str(item.get("id")): item
            for item in (open_approvals or [])
            if isinstance(item, dict) and item.get("id")
        }
        asks_by_id: dict[str, dict[str, Any]] = {
            str(item.get("id")): item
            for item in (open_asks or [])
            if isinstance(item, dict) and item.get("id")
        }

        all_open_by_id = {**approvals_by_id, **asks_by_id}
        tracked_wait_ids = [
            wid for wid in (*target.pending_approval_ids, *target.pending_ask_ids) if wid
        ]

        live_wait_ids: list[str] = []
        orphaned_ids: list[str] = []

        if tracked_wait_ids:
            for wid in tracked_wait_ids:
                rec = all_open_by_id.get(wid)
                if rec is None:
                    orphaned_ids.append(wid)
                    continue
                status = str(rec.get("status") or "pending").lower()
                exp = _parse_iso_utc(rec.get("expires_at"))
                if status != "pending" or (exp is not None and exp <= cur):
                    orphaned_ids.append(wid)
                else:
                    live_wait_ids.append(wid)
        else:
            # Match open AP-/AK- records attributed to this target by session_name / source
            for wid, rec in all_open_by_id.items():
                if not _matches_target_request(rec, target):
                    continue
                status = str(rec.get("status") or "pending").lower()
                exp = _parse_iso_utc(rec.get("expires_at"))
                if status != "pending" or (exp is not None and exp <= cur):
                    orphaned_ids.append(wid)
                else:
                    live_wait_ids.append(wid)

        if orphaned_ids and not live_wait_ids:
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=True,
                stall_reason="orphaned_wait",
                detail=f"Orphaned or expired AP/AK wait(s): {', '.join(orphaned_ids)}",
                inactivity_seconds=inactivity_s,
                turn_elapsed_seconds=turn_elapsed_s,
                hard_ceiling_exceeded=False,
                orphaned_wait_ids=orphaned_ids,
                checked_at=checked_iso,
            )

        if target.lifecycle_state == SessionLifecycleState.WAITING and not live_wait_ids:
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=True,
                stall_reason="orphaned_wait",
                detail="Session is in WAITING state with no live pending AP-/AK- request",
                inactivity_seconds=inactivity_s,
                turn_elapsed_seconds=turn_elapsed_s,
                hard_ceiling_exceeded=False,
                checked_at=checked_iso,
            )

        if live_wait_ids:
            # Legitimately waiting for human principal input; do not flag inactivity stall.
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=False,
                inactivity_seconds=inactivity_s,
                turn_elapsed_seconds=turn_elapsed_s,
                waiting_on_live_principal_request=True,
                checked_at=checked_iso,
            )

        # 3. Idle distinction: normal for named persistent & interactive terminals, abnormal for RPC/workflows
        if target.lifecycle_state == SessionLifecycleState.IDLE and not target.busy:
            if not is_idle_abnormal(target.session_class):
                return Stage1ProbeResult(
                    target_id=target.target_id,
                    stalled=False,
                    inactivity_seconds=inactivity_s,
                    turn_elapsed_seconds=turn_elapsed_s,
                    checked_at=checked_iso,
                )
            wf_idle_limit = max(0.01, float(self._cfg.workflow_idle_stall_seconds))
            if inactivity_s >= wf_idle_limit:
                hard_ceiling = (
                    target.hard_abort_ceiling_seconds
                    if target.hard_abort_ceiling_seconds is not None
                    else self._cfg.hard_abort_ceiling_seconds
                )
                hard_hit = (
                    hard_ceiling is not None and hard_ceiling > 0 and inactivity_s >= hard_ceiling
                )
                return Stage1ProbeResult(
                    target_id=target.target_id,
                    stalled=True,
                    stall_reason="abnormal_workflow_idle",
                    detail=(
                        f"RPC/workflow session sat idle for {int(inactivity_s)}s "
                        f"(threshold {int(wf_idle_limit)}s)"
                    ),
                    inactivity_seconds=inactivity_s,
                    turn_elapsed_seconds=turn_elapsed_s,
                    hard_ceiling_exceeded=hard_hit,
                    checked_at=checked_iso,
                )
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=False,
                inactivity_seconds=inactivity_s,
                turn_elapsed_seconds=turn_elapsed_s,
                checked_at=checked_iso,
            )

        # 4. Running / busy inactivity & hard safety ceiling check
        turn_timeout = (
            float(target.turn_timeout_seconds)
            if target.turn_timeout_seconds is not None and target.turn_timeout_seconds > 0
            else float(self._cfg.default_turn_timeout_seconds)
        )
        hard_ceiling = (
            target.hard_abort_ceiling_seconds
            if target.hard_abort_ceiling_seconds is not None
            else self._cfg.hard_abort_ceiling_seconds
        )
        hard_hit = bool(
            hard_ceiling is not None
            and hard_ceiling > 0
            and max(inactivity_s, turn_elapsed_s) >= float(hard_ceiling)
        )

        if inactivity_s >= turn_timeout:
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=True,
                stall_reason="turn_inactivity_timeout",
                detail=(
                    f"No tool/stream activity for {inactivity_s:.1f}s "
                    f"(turn timeout {turn_timeout:.1f}s)"
                ),
                inactivity_seconds=inactivity_s,
                turn_elapsed_seconds=turn_elapsed_s,
                hard_ceiling_exceeded=hard_hit,
                checked_at=checked_iso,
            )

        if hard_hit:
            assert hard_ceiling is not None
            return Stage1ProbeResult(
                target_id=target.target_id,
                stalled=True,
                stall_reason="hard_ceiling_exceeded",
                detail=(
                    f"Turn exceeded upper hard safety ceiling ({turn_elapsed_s:.1f}s >= "
                    f"{float(hard_ceiling):.1f}s)"
                ),
                inactivity_seconds=inactivity_s,
                turn_elapsed_seconds=turn_elapsed_s,
                hard_ceiling_exceeded=True,
                checked_at=checked_iso,
            )

        return Stage1ProbeResult(
            target_id=target.target_id,
            stalled=False,
            inactivity_seconds=inactivity_s,
            turn_elapsed_seconds=turn_elapsed_s,
            checked_at=checked_iso,
        )

    async def _maybe_await(self, fn: Callable[..., Any] | None, *args: Any) -> Any:
        if fn is None:
            return None
        res = fn(*args)
        if inspect.isawaitable(res):
            return await res
        return res

    async def _emit_stall_inform(
        self,
        target: WatchdogTarget,
        probe: Stage1ProbeResult,
        *,
        now: datetime,
    ) -> str | None:
        if self._informs is None or not hasattr(self._informs, "create_inform"):
            return None
        dedup_key = (target.target_id, target.turn_id, probe.stall_reason)
        last_sent = self._last_alert_at.get(dedup_key)
        if (
            last_sent is not None
            and (now - last_sent).total_seconds() < self._cfg.alert_cooldown_seconds
        ):
            return None

        meta = build_stall_alert_metadata(target, probe)
        actions_hint = "[Live View] [Steer] [Abort]" if target.steerable else "[Live View] [Abort]"
        body = (
            f"Session `{target.target_id}` appears stalled ({probe.stall_reason}).\n"
            f"{probe.detail}\n"
            f"Actions: {actions_hint}"
        )
        req = InformCreateRequest(
            title=f"Session stalled: {target.target_id}",
            body=body,
            tier="alert",
            urgency="urgent",
            source="gateway:watchdog",
            session_name=target.session_name,
            metadata=meta,
        )
        try:
            created = await self._informs.create_inform(req)
            self._last_alert_at[dedup_key] = now
            if isinstance(created, dict) and created.get("id"):
                return str(created["id"])
        except Exception:
            log.warning(
                "Failed to emit watchdog stall alert for %s", target.target_id, exc_info=True
            )
        return None

    async def evaluate_target(
        self,
        target: WatchdogTarget,
        *,
        now: datetime | None = None,
        open_approvals: list[dict[str, Any]] | None = None,
        open_asks: list[dict[str, Any]] | None = None,
        on_mark_stalled: Callable[[str, str], Any] | None = None,
        on_clear_stall: Callable[[str], Any] | None = None,
        on_abort: Callable[[WatchdogTarget], Awaitable[bool]] | None = None,
    ) -> WatchdogActionResult:
        """Run Stage 1 deterministic probe and Stage 2 Principal escalation + hard-ceiling abort."""
        cur = self._now(now)
        probe = self.probe_stage1(
            target,
            now=cur,
            open_approvals=open_approvals,
            open_asks=open_asks,
        )

        if not probe.stalled:
            cleared = False
            if target.target_id in self._stalled_targets:
                self._stalled_targets.pop(target.target_id, None)
                cleared = True
                await self._maybe_await(on_clear_stall, target.target_id)
            return WatchdogActionResult(
                target_id=target.target_id,
                probe=probe,
                cleared_stall=cleared,
            )

        reason = probe.stall_reason or "turn_inactivity_timeout"
        prev_reason = self._stalled_targets.get(target.target_id)
        self._stalled_targets[target.target_id] = reason
        marked = prev_reason != reason
        await self._maybe_await(on_mark_stalled, target.target_id, reason)

        inform_id = await self._emit_stall_inform(target, probe, now=cur)
        alert_emitted = inform_id is not None

        if self._event_bus is not None and hasattr(self._event_bus, "publish"):
            try:
                self._event_bus.publish(
                    "sessions",
                    {
                        "action": "stalled",
                        "target": target.target_id,
                        "name": target.session_name,
                        "lifecycle_state": SessionLifecycleState.STALLED.value,
                        "stall_reason": reason,
                        "detail": probe.detail,
                        "inform_id": inform_id,
                        "hard_ceiling_exceeded": probe.hard_ceiling_exceeded,
                    },
                )
            except Exception:
                log.debug("Failed to publish watchdog stall SSE event", exc_info=True)

        auto_aborted = False
        if probe.hard_ceiling_exceeded and on_abort is not None:
            try:
                auto_aborted = bool(await on_abort(target))
            except Exception:
                log.warning(
                    "Watchdog hard-ceiling auto-abort failed for %s",
                    target.target_id,
                    exc_info=True,
                )
            if auto_aborted:
                self._stalled_targets.pop(target.target_id, None)
                if self._event_bus is not None and hasattr(self._event_bus, "publish"):
                    try:
                        self._event_bus.publish(
                            "sessions",
                            {
                                "action": "watchdog_auto_abort",
                                "target": target.target_id,
                                "name": target.session_name,
                                "lifecycle_state": SessionLifecycleState.ABORTED.value,
                                "stall_reason": reason,
                            },
                        )
                    except Exception:
                        pass

        return WatchdogActionResult(
            target_id=target.target_id,
            probe=probe,
            marked_stalled=marked,
            alert_emitted=alert_emitted,
            inform_id=inform_id,
            auto_aborted=auto_aborted,
        )

    async def sweep(
        self,
        targets: list[WatchdogTarget],
        *,
        now: datetime | None = None,
        open_approvals: list[dict[str, Any]] | None = None,
        open_asks: list[dict[str, Any]] | None = None,
        on_mark_stalled: Callable[[str, str], Any] | None = None,
        on_clear_stall: Callable[[str], Any] | None = None,
        on_abort: Callable[[WatchdogTarget], Awaitable[bool]] | None = None,
    ) -> list[WatchdogActionResult]:
        """Sweep all targets in one pass, querying open AP-/AK- records once if attached."""
        cur = self._now(now)
        aps = open_approvals
        if aps is None and self._approvals is not None:
            for attr in ("list_open_approvals", "list_active_pending"):
                fn = getattr(self._approvals, attr, None)
                if callable(fn):
                    try:
                        res = await fn()
                        aps = list(res) if isinstance(res, list) else []
                    except Exception:
                        aps = []
                    break

        aks = open_asks
        if aks is None and self._asks is not None:
            fn = getattr(self._asks, "list_open_asks", None)
            if callable(fn):
                try:
                    res = await fn()
                    aks = list(res) if isinstance(res, list) else []
                except Exception:
                    aks = []

        results: list[WatchdogActionResult] = []
        for target in targets:
            results.append(
                await self.evaluate_target(
                    target,
                    now=cur,
                    open_approvals=aps,
                    open_asks=aks,
                    on_mark_stalled=on_mark_stalled,
                    on_clear_stall=on_clear_stall,
                    on_abort=on_abort,
                )
            )
        return results


__all__ = [
    "VALID_TRANSITIONS",
    "SessionKindClass",
    "SessionLifecycleState",
    "SessionStallWatchdog",
    "Stage1ProbeResult",
    "StallReason",
    "WatchdogActionResult",
    "WatchdogConfig",
    "WatchdogTarget",
    "build_stall_alert_metadata",
    "can_transition",
    "classify_session_kind",
    "compute_steerability",
    "default_pid_is_alive",
    "derive_lifecycle_state",
    "enrich_session_status",
    "is_idle_abnormal",
]
