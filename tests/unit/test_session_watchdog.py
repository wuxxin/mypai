"""Unit tests for Formal Session Lifecycle State Machine & Two-Stage Stall Watchdog."""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.watchdog import (
    SessionKindClass,
    SessionLifecycleState,
    SessionStallWatchdog,
    WatchdogConfig,
    WatchdogTarget,
    build_stall_alert_metadata,
    can_transition,
    classify_session_kind,
    compute_steerability,
    derive_lifecycle_state,
    is_idle_abnormal,
)


class _RecordingInforms:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create_inform(self, req: Any) -> dict[str, Any]:
        inf_id = f"IN-wd-{len(self.created) + 1}"
        rec = {
            "id": inf_id,
            "title": req.title,
            "body": req.body,
            "tier": req.tier,
            "urgency": req.urgency,
            "source": req.source,
            "session_name": req.session_name,
            "metadata": dict(req.metadata or {}),
        }
        self.created.append(rec)
        return rec


class _DummyChannel:
    name = "signal"
    sse_connected = True

    async def send_message(self, text: str, **_kw: Any) -> OutboundResult:
        del text
        return OutboundResult(channel="signal", sent_ts=1)


def test_formal_lifecycle_states_classification_and_transitions() -> None:
    assert classify_session_kind("session:principal-chat") == SessionKindClass.NAMED_PERSISTENT
    assert classify_session_kind("session:lifeos-ops") == SessionKindClass.NAMED_PERSISTENT
    assert classify_session_kind("session:agy-ops") == SessionKindClass.NAMED_PERSISTENT
    assert classify_session_kind("dagu:build-cloud/run-1") == SessionKindClass.RPC_WORKFLOW
    assert classify_session_kind("pid:4242") == SessionKindClass.INTERACTIVE_TERMINAL
    assert classify_session_kind("agy:conv123") == SessionKindClass.INTERACTIVE_TERMINAL

    # Idle is normal for named persistent & interactive terminals, abnormal ONLY for RPC/workflows
    assert is_idle_abnormal(SessionKindClass.NAMED_PERSISTENT) is False
    assert is_idle_abnormal(SessionKindClass.INTERACTIVE_TERMINAL) is False
    assert is_idle_abnormal(SessionKindClass.RPC_WORKFLOW) is True

    # Valid named persistent transitions: standby <-> idle <-> waiting <-> running
    assert can_transition(
        SessionKindClass.NAMED_PERSISTENT,
        SessionLifecycleState.STANDBY,
        SessionLifecycleState.IDLE,
    )
    assert can_transition(
        SessionKindClass.NAMED_PERSISTENT,
        SessionLifecycleState.IDLE,
        SessionLifecycleState.STANDBY,
    )
    assert can_transition(
        SessionKindClass.NAMED_PERSISTENT,
        SessionLifecycleState.RUNNING,
        SessionLifecycleState.WAITING,
    )
    assert can_transition(
        SessionKindClass.NAMED_PERSISTENT,
        SessionLifecycleState.RUNNING,
        SessionLifecycleState.STALLED,
    )
    assert not can_transition(
        SessionKindClass.RPC_WORKFLOW,
        SessionLifecycleState.FINISHED,
        SessionLifecycleState.RUNNING,
    )

    # derive_lifecycle_state covers all 7 formal states
    assert (
        derive_lifecycle_state(
            raw_state="idle",
            active=False,
            busy=False,
            session_class=SessionKindClass.NAMED_PERSISTENT,
        )
        == SessionLifecycleState.STANDBY
    )
    assert (
        derive_lifecycle_state(
            raw_state="active",
            active=True,
            busy=False,
            session_class=SessionKindClass.NAMED_PERSISTENT,
        )
        == SessionLifecycleState.IDLE
    )
    assert (
        derive_lifecycle_state(
            raw_state="active",
            active=True,
            busy=True,
            waiting_on_principal=True,
            session_class=SessionKindClass.NAMED_PERSISTENT,
        )
        == SessionLifecycleState.WAITING
    )
    assert (
        derive_lifecycle_state(
            raw_state="active",
            active=True,
            busy=True,
            session_class=SessionKindClass.NAMED_PERSISTENT,
        )
        == SessionLifecycleState.RUNNING
    )
    assert (
        derive_lifecycle_state(
            raw_state="active",
            active=True,
            busy=True,
            stalled=True,
            session_class=SessionKindClass.NAMED_PERSISTENT,
        )
        == SessionLifecycleState.STALLED
    )
    assert (
        derive_lifecycle_state(
            raw_state="aborted",
            active=False,
            busy=False,
            session_class=SessionKindClass.RPC_WORKFLOW,
        )
        == SessionLifecycleState.ABORTED
    )
    assert (
        derive_lifecycle_state(
            raw_state="succeeded",
            active=False,
            busy=False,
            session_class=SessionKindClass.RPC_WORKFLOW,
        )
        == SessionLifecycleState.FINISHED
    )


def test_server_side_compute_steerability_boundaries() -> None:
    assert compute_steerability(
        target_id="session:lifeos-ops", enabled=True, raw_state="active"
    ) == (
        True,
        "session:lifeos-ops",
    )
    assert compute_steerability(target_id="session:agy-ops", enabled=True, raw_state="idle") == (
        True,
        "session:agy-ops",
    )
    assert compute_steerability(
        target_id="pid:5150", enabled=True, raw_state="running", title="omp-worker"
    ) == (True, "pid:5150")

    # Non-steerable targets strictly return (False, None)
    non_steerable_cases: list[tuple[str, dict[str, Any]]] = [
        ("dagu:verify-local/run-1", {"raw_state": "running"}),
        ("agy:abc12345", {"raw_state": "running", "session_type": "interactive-gui"}),
        ("pulse", {"raw_state": "running"}),
        ("pulse:default", {"raw_state": "running"}),
        ("session:disabled-one", {"enabled": False, "raw_state": "disabled"}),
        ("session:lifeos-ops", {"enabled": True, "raw_state": "stopped"}),
        (
            "session:lifeos-ops",
            {"enabled": True, "lifecycle_state": SessionLifecycleState.FINISHED},
        ),
        ("pid:6160", {"raw_state": "idle", "title": "antigravity-bridge"}),
        ("pid:7777", {"raw_state": "stopped", "title": "omp-worker"}),
    ]
    for target_id, kwargs in non_steerable_cases:
        assert compute_steerability(target_id=target_id, **kwargs) == (False, None), (
            f"Expected non-steerable for {target_id} ({kwargs})"
        )


def test_watchdog_stage1_pid_orphaned_waits_and_idle_distinction() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    wd = SessionStallWatchdog(
        WatchdogConfig(
            default_turn_timeout_seconds=120.0,
            hard_abort_ceiling_seconds=600.0,
            workflow_idle_stall_seconds=60.0,
        ),
        pid_alive_fn=lambda pid: pid != 99999,
    )

    # 1. Dead PID -> pid_dead
    dead_probe = wd.probe_stage1(
        WatchdogTarget(
            target_id="session:lifeos-ops",
            session_name="lifeos-ops",
            lifecycle_state=SessionLifecycleState.RUNNING,
            pid=99999,
            busy=True,
            turn_started_at=now - timedelta(seconds=10),
            last_activity_at=now - timedelta(seconds=5),
        ),
        now=now,
    )
    assert dead_probe.stalled is True
    assert dead_probe.stall_reason == "pid_dead"

    # 2. Live pending AP- request -> NOT stalled (waiting legitimately on Principal)
    live_wait_probe = wd.probe_stage1(
        WatchdogTarget(
            target_id="session:lifeos-ops",
            session_name="lifeos-ops",
            lifecycle_state=SessionLifecycleState.WAITING,
            pid=1234,
            busy=True,
            turn_started_at=now - timedelta(seconds=500),
            last_activity_at=now - timedelta(seconds=500),
            pending_approval_ids=["AP-123"],
        ),
        now=now,
        open_approvals=[
            {
                "id": "AP-123",
                "status": "pending",
                "session_name": "lifeos-ops",
                "expires_at": (now + timedelta(minutes=5)).isoformat(),
            }
        ],
    )
    assert live_wait_probe.stalled is False
    assert live_wait_probe.waiting_on_live_principal_request is True

    # 3. Orphaned / expired AK- wait -> orphaned_wait
    orphan_probe = wd.probe_stage1(
        WatchdogTarget(
            target_id="session:lifeos-ops",
            session_name="lifeos-ops",
            lifecycle_state=SessionLifecycleState.WAITING,
            pid=1234,
            busy=True,
            pending_ask_ids=["AK-expired"],
        ),
        now=now,
        open_asks=[
            {
                "id": "AK-expired",
                "status": "pending",
                "session_name": "lifeos-ops",
                "expires_at": (now - timedelta(seconds=30)).isoformat(),
            }
        ],
    )
    assert orphan_probe.stalled is True
    assert orphan_probe.stall_reason == "orphaned_wait"
    assert orphan_probe.orphaned_wait_ids == ["AK-expired"]

    # 4. Named persistent & interactive terminal in IDLE are NEVER stalled
    named_idle = wd.probe_stage1(
        WatchdogTarget(
            target_id="session:principal-chat",
            session_name="principal-chat",
            session_class=SessionKindClass.NAMED_PERSISTENT,
            lifecycle_state=SessionLifecycleState.IDLE,
            pid=1234,
            busy=False,
            last_activity_at=now - timedelta(hours=2),
        ),
        now=now,
    )
    assert named_idle.stalled is False

    term_idle = wd.probe_stage1(
        WatchdogTarget(
            target_id="pid:1234",
            session_class=SessionKindClass.INTERACTIVE_TERMINAL,
            lifecycle_state=SessionLifecycleState.IDLE,
            pid=1234,
            busy=False,
            last_activity_at=now - timedelta(hours=5),
        ),
        now=now,
    )
    assert term_idle.stalled is False

    # 5. RPC/workflow sitting IDLE past threshold IS abnormal -> abnormal_workflow_idle
    wf_idle = wd.probe_stage1(
        WatchdogTarget(
            target_id="dagu:build-cloud/run-9",
            session_class=SessionKindClass.RPC_WORKFLOW,
            lifecycle_state=SessionLifecycleState.IDLE,
            busy=False,
            last_activity_at=now - timedelta(seconds=90),
        ),
        now=now,
    )
    assert wf_idle.stalled is True
    assert wf_idle.stall_reason == "abnormal_workflow_idle"


@pytest.mark.asyncio
async def test_watchdog_stage2_escalation_in_alert_cooldown_and_hard_ceiling_abort() -> None:
    now = datetime(2026, 12, 28, 12, 0, tzinfo=timezone.utc)
    informs = _RecordingInforms()
    bus = UiEventBus()
    wd = SessionStallWatchdog(
        WatchdogConfig(
            default_turn_timeout_seconds=120.0,
            hard_abort_ceiling_seconds=600.0,
            alert_cooldown_seconds=300.0,
        ),
        informs=informs,
        event_bus=bus,
        pid_alive_fn=lambda _pid: True,
    )

    marked: list[tuple[str, str]] = []
    cleared: list[str] = []
    aborted_targets: list[str] = []

    async def _on_abort(target: WatchdogTarget) -> bool:
        aborted_targets.append(target.target_id)
        return True

    # Soft stall (150s inactivity > 120s turn timeout, < 600s hard ceiling): escalates IN-, does NOT abort
    soft_target = WatchdogTarget(
        target_id="session:lifeos-ops",
        session_name="lifeos-ops",
        lifecycle_state=SessionLifecycleState.RUNNING,
        pid=2222,
        busy=True,
        turn_id="TN-1",
        turn_started_at=now - timedelta(seconds=180),
        last_activity_at=now - timedelta(seconds=150),
        steerable=True,
        steer_target="session:lifeos-ops",
    )
    res1 = await wd.evaluate_target(
        soft_target,
        now=now,
        on_mark_stalled=lambda tid, r: marked.append((tid, r)),
        on_abort=_on_abort,
    )
    assert res1.probe.stalled is True
    assert res1.probe.stall_reason == "turn_inactivity_timeout"
    assert res1.probe.hard_ceiling_exceeded is False
    assert res1.marked_stalled is True
    assert res1.alert_emitted is True
    assert res1.inform_id == "IN-wd-1"
    assert res1.auto_aborted is False
    assert aborted_targets == []
    assert marked == [("session:lifeos-ops", "turn_inactivity_timeout")]

    # Inspect 1-click [Live View] [Steer] [Abort] metadata on emitted IN- alert
    alert = informs.created[0]
    assert alert["tier"] == "alert"
    assert alert["urgency"] == "urgent"
    wd_meta = alert["metadata"]["watchdog"]
    action_ids = [a["id"] for a in wd_meta["actions"]]
    assert action_ids == ["live_view", "steer", "abort"]
    assert wd_meta["actions"][0]["route"] == "/ui/sessions/live/rpc/lifeos-ops"
    assert wd_meta["actions"][1]["enabled"] is True
    assert wd_meta["actions"][1]["target"] == "session:lifeos-ops"
    assert wd_meta["actions"][2]["endpoint"] == "/ui/sessions/abort"

    # Re-evaluating within cooldown does not spam duplicate IN- alerts
    res2 = await wd.evaluate_target(
        soft_target, now=now + timedelta(seconds=30), on_abort=_on_abort
    )
    assert res2.alert_emitted is False
    assert len(informs.created) == 1

    # Exceeding hard safety ceiling (650s > 600s) triggers auto-abort
    hard_target = WatchdogTarget(
        target_id="session:lifeos-ops",
        session_name="lifeos-ops",
        lifecycle_state=SessionLifecycleState.RUNNING,
        pid=2222,
        busy=True,
        turn_id="TN-1",
        turn_started_at=now - timedelta(seconds=650),
        last_activity_at=now - timedelta(seconds=650),
        steerable=True,
        steer_target="session:lifeos-ops",
    )
    res_hard = await wd.evaluate_target(
        hard_target,
        now=now + timedelta(seconds=400),
        on_abort=_on_abort,
    )
    assert res_hard.probe.hard_ceiling_exceeded is True
    assert res_hard.auto_aborted is True
    assert aborted_targets == ["session:lifeos-ops"]

    # Recovery clears stall state
    wd._stalled_targets["session:lifeos-ops"] = "turn_inactivity_timeout"
    healthy_target = WatchdogTarget(
        target_id="session:lifeos-ops",
        session_name="lifeos-ops",
        lifecycle_state=SessionLifecycleState.RUNNING,
        pid=2222,
        busy=True,
        turn_id="TN-2",
        turn_started_at=now + timedelta(seconds=410),
        last_activity_at=now + timedelta(seconds=415),
    )
    res_rec = await wd.evaluate_target(
        healthy_target,
        now=now + timedelta(seconds=420),
        on_clear_stall=lambda tid: cleared.append(tid),
    )
    assert res_rec.probe.stalled is False
    assert res_rec.cleared_stall is True
    assert cleared == ["session:lifeos-ops"]

    # Metadata helper works cleanly for non-steerable dagu target too
    dagu_meta = build_stall_alert_metadata(
        WatchdogTarget(
            target_id="dagu:build-cloud/run-2",
            session_class=SessionKindClass.RPC_WORKFLOW,
            steerable=False,
            steer_target=None,
        ),
        res1.probe,
    )
    assert (
        dagu_meta["watchdog"]["actions"][0]["route"] == "/ui/sessions/live/dagu/build-cloud/run-2"
    )
    assert dagu_meta["watchdog"]["actions"][1]["enabled"] is False


@pytest.mark.asyncio
async def test_managed_agent_session_unified_turn_timeout_and_active_stream_survival(
    tmp_path: Path,
) -> None:
    """Bug #3 unification: silent hang stalls & aborts at hard ceiling; active stream stays alive."""
    script = tmp_path / "watchdog_rpc.py"
    script.write_text(
        """#!/usr/bin/env python3
import json, sys, time

print(json.dumps({"type": "ready", "protocolVersion": 1}), flush=True)
for line in sys.stdin:
    if not line.strip():
        continue
    req = json.loads(line)
    if req.get("type") == "prompt":
        msg = req.get("message", "")
        if "STREAM_ALIVE" in msg:
            for i in range(5):
                time.sleep(0.025)
                print(json.dumps({
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": f"chunk{i}-"},
                }), flush=True)
            print(json.dumps({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "stream-ok"}]},
            }), flush=True)
            print(json.dumps({"type": "prompt_result", "id": req.get("id"), "status": "completed"}), flush=True)
        elif "HANG_SILENT" in msg:
            # Stay silent until aborted
            continue
    elif req.get("type") == "abort":
        print(json.dumps({"type": "aborted"}), flush=True)
""",
        encoding="utf-8",
    )
    script.chmod(0o755)

    informs = _RecordingInforms()
    cfg = GatewayConfig()
    spec = NamedSessionConfig(
        name="lifeos-ops",
        kind="agent",
        enabled=True,
        start="on_demand",
        unload_on_idle=None,
        cwd=tmp_path,
        turn_timeout_seconds=0.09,
    )
    mgr = NamedSessionManager(
        cfg,
        None,
        cast(Any, _DummyChannel()),
        [spec],
        cmd_overrides={"lifeos-ops": [sys.executable, "-u", str(script)]},
        informs=cast(Any, informs),
    )
    await mgr.start()
    try:
        # 1. Active stream (~0.36s > 0.18s turn_timeout, < 0.54s hard ceiling) completes cleanly!
        ok_res = await asyncio.wait_for(
            mgr.send_session(
                "lifeos-ops",
                message="STREAM_ALIVE test",
                wait_reply=True,
                timeout_s=5.0,
                sender="caller-1",
            ),
            timeout=5.0,
        )
        assert ok_res["status"] == "completed"
        assert ok_res["text"] == "stream-ok"

        # 2. Silent hang triggers Stage 2 IN- stall alert at 0.18s and auto-aborts at hard ceiling (~0.54s)
        hang_res = await asyncio.wait_for(
            mgr.send_session(
                "lifeos-ops",
                message="HANG_SILENT test",
                wait_reply=True,
                timeout_s=5.0,
                sender="caller-1",
            ),
            timeout=5.0,
        )
        assert hang_res["status"] in ("error", "aborted")
        assert len(informs.created) >= 1
        assert (
            informs.created[0]["metadata"]["watchdog"]["stall_reason"] == "turn_inactivity_timeout"
        )
    finally:
        await mgr.stop()
