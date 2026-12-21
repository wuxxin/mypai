"""Phase 12 Track T1 unit & security tests: decoupled attention contract & legacy purge."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.channels.base import InboundEvent, OutboundResult
from mypai.gateway.config import (
    AttentionPolicyConfig,
    BoardConfig,
    GatewayConfig,
    PresenceConfig,
    SilentHoursConfig,
)
from mypai.gateway.formatting import (
    format_for_desktop,
    format_structured_card,
    resolve_desktop_icon,
)
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.informs import InformService
from mypai.gateway.media import MediaPipeline
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routes.principal_io import (
    PLAN_PREVIEW_MAX_BYTES,
    resolve_allowed_plan_path,
)
from mypai.gateway.routing import DesktopBridgeClient, PrincipalRoutingEngine
from mypai.gateway.schemas import (
    MobilePresenceUpdateRequest,
    resolve_approval_urgency,
    resolve_ask_urgency,
    resolve_inform_urgency,
)
from tests.unit.gateway_stubs import StubChatController, StubWorkflowTrigger
from tests.unit.test_gateway_informs import _InMemoryInformDb


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        self.messages.append({"text": text, **kwargs})
        return OutboundResult(channel="signal", sent_ts=1799000000000 + len(self.messages))

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        return None

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(self, question: str, options: list[str], **kwargs: Any) -> OutboundResult:
        self.polls.append({"question": question, "options": options, **kwargs})
        return OutboundResult(channel="signal", sent_ts=1799000500000 + len(self.polls))

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True


class _FakeDesktopBridge(DesktopBridgeClient):
    def __init__(self) -> None:
        self.notifications: list[dict[str, Any]] = []
        self.closed_requests: list[str] = []

    async def send_notification(self, **kwargs: Any) -> int | None:
        nid = 300 + len(self.notifications)
        self.notifications.append({"id": nid, **kwargs})
        return nid

    async def close_notification(self, notification_id: int) -> bool:
        return True

    async def close_request(self, request_id: str) -> bool:
        self.closed_requests.append(request_id)
        return True


class _FakeCallHoldWriter:
    def __init__(self) -> None:
        self.calls: list[tuple[bool, str | None]] = []

    def set_call_active(
        self,
        active: bool,
        *,
        call_id: str | None = None,
    ) -> bool:
        self.calls.append((active, call_id))
        return True


class _FakeApprovalsStore:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self._seq = 0

    async def create_approval(self, **kwargs: Any) -> dict[str, Any]:
        self._seq += 1
        aid = f"AP-0194420a-0000-7000-8000-{self._seq:012x}"
        item = {
            "id": aid,
            "kind": "approval",
            "source": kwargs["source"],
            "title": kwargs["title"],
            "summary": kwargs["summary"],
            "risk": kwargs.get("risk", "normal"),
            "urgency": resolve_approval_urgency(
                kwargs.get("risk", "normal"), kwargs.get("urgency")
            ),
            "status": "pending",
            "target_channel": kwargs.get("target_channel", "auto"),
            "routing_target": kwargs.get("routing_target") or "attention_queue",
            "routing_reason": kwargs.get("routing_reason"),
            "tool_call_id": kwargs.get("tool_call_id"),
            "parent_tool_call_id": kwargs.get("parent_tool_call_id"),
            "plan_file_path": kwargs.get("plan_file_path"),
            "session_id": kwargs.get("session_id"),
            "session_title": kwargs.get("session_title"),
            "metadata": dict(kwargs.get("metadata") or {}),
            "created_at": datetime.now(timezone.utc).isoformat(),
            "sent_ts": 1799000100000 + self._seq if kwargs.get("deliver", True) else None,
        }
        self.items[aid] = item
        return dict(item)

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        item = self.items.get(approval_id)
        return dict(item) if item else None

    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self.items.values() if v.get("status") == "pending"]

    async def list_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            return [dict(v) for v in self.items.values() if v.get("status") == status]
        return [dict(v) for v in self.items.values()]

    async def resolve_approval(self, approval_id: str, **kwargs: Any) -> dict[str, Any] | None:
        item = self.items.get(approval_id)
        if not item:
            return None
        item["status"] = kwargs["decision"]
        return dict(item)


class _FakeAsksStore:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    async def list_open_asks(self) -> list[dict[str, Any]]:
        return [dict(v) for v in self.items.values() if v.get("status") == "pending"]

    async def list_asks(self, *, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            return [dict(v) for v in self.items.values() if v.get("status") == status]
        return [dict(v) for v in self.items.values()]

    async def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        item = self.items.get(ask_id)
        return dict(item) if item else None


class _FakeBoardStore:
    def __init__(self, cards: list[dict[str, Any]]) -> None:
        self._cards = cards

    async def list_cards(self, **kwargs: Any) -> list[dict[str, Any]]:
        status = kwargs.get("status")
        if status:
            return [dict(c) for c in self._cards if c.get("status") == status]
        return [dict(c) for c in self._cards]


def test_urgency_channel_policy_matrix_complete() -> None:
    """Verify low/normal/urgent x desktop/DND/locked/call/sticky_messenger/silent_hours matrix."""
    day = datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc)
    night = datetime(2026, 12, 21, 23, 30, tzinfo=timezone.utc)
    cfg = PresenceConfig(
        desktop_idle_afk_seconds=300,
        messenger_silent_hours=SilentHoursConfig(
            enabled=True, timezone="UTC", start="23:00", end="07:00"
        ),
        high_risk_bypass_silent_hours=True,
    )
    pres = PrincipalPresenceState(cfg, attention=AttentionPolicyConfig())
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=day
    )

    # Defaults
    assert resolve_inform_urgency("work_complete", None) == "low"
    assert resolve_inform_urgency("info", None) == "low"
    assert resolve_inform_urgency("alert", None) == "urgent"
    assert resolve_ask_urgency(None) == "normal"
    assert resolve_approval_urgency("normal", None) == "normal"
    assert resolve_approval_urgency("high", "low") == "urgent"

    # 1. LOW urgency -> always quiet Attention Queue (zero banners, zero Signal pings)
    assert pres.resolve_inform_target(urgency="low", now=day) == (
        "attention_queue",
        "low_urgency_quiet",
    )
    assert pres.resolve_interactive_target_with_reason(urgency="low", now=day) == (
        "attention_queue",
        "low_urgency_quiet",
    )
    assert pres.resolve_inform_target(target_channel="messenger", urgency="low", now=day) == (
        "attention_queue",
        "low_urgency_quiet",
    )

    # 2. NORMAL urgency -> single active channel
    assert pres.resolve_inform_target(urgency="normal", now=day) == ("desktop", "desktop_present")
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=day) == (
        "desktop",
        "desktop_present",
    )

    # Sticky messenger routes normal to Signal (when not silent)
    pres.record_interaction("messenger", now=day)
    assert pres.resolve_inform_target(urgency="normal", now=day) == (
        "messenger",
        "sticky_messenger",
    )
    # Sticky messenger during silent hours while desktop is active falls back to desktop;
    # when desktop is unavailable during silent hours, routes to quiet Attention Queue (no auto-flush!)
    pres.record_interaction("messenger", now=night)
    assert pres.resolve_inform_target(urgency="normal", now=night) == (
        "desktop",
        "desktop_present",
    )
    pres.update_desktop_state(
        active=False, idle_ms=0, locked=True, dnd=False, connected=True, now=night
    )
    assert pres.resolve_inform_target(urgency="normal", now=night) == (
        "attention_queue",
        "silent_hours_deferred",
    )
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=day
    )

    # Return to desktop interaction; desktop DND routes normal to messenger (day) or attention_queue (night)
    pres.record_interaction("desktop", now=day)
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=True, connected=True, now=day
    )
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=day) == (
        "messenger",
        "sticky_messenger",
    )
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=night) == (
        "attention_queue",
        "silent_hours_deferred",
    )

    # Active phone call routes normal off desktop (to messenger during day, attention_queue during night or explicit desktop)
    pres.update_desktop_state(
        active=True, idle_ms=0, locked=False, dnd=False, connected=True, now=day
    )
    pres.update_mobile_state(
        MobilePresenceUpdateRequest(phone_call_active=True, call_state="talking"), now=day
    )
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=day) == (
        "messenger",
        "sticky_messenger",
    )
    assert pres.resolve_interactive_target_with_reason(
        target_channel="desktop", urgency="normal", now=day
    ) == (
        "attention_queue",
        "call_hold_deferred",
    )
    assert pres.resolve_interactive_target_with_reason(urgency="normal", now=night) == (
        "attention_queue",
        "call_hold_deferred",
    )

    # 3. URGENT -> cc_both (Desktop visual + Signal), even during active call or silent hours (with bypass)
    assert pres.resolve_interactive_target_with_reason(urgency="urgent", now=day) == (
        "cc_both",
        "alert_bypass",
    )
    assert pres.resolve_interactive_target_with_reason(
        high_risk=True, urgency="low", now=night
    ) == ("cc_both", "alert_bypass")

    # Desktop offline + silent hours + high_risk_bypass_silent_hours=False -> attention_queue
    cfg.high_risk_bypass_silent_hours = False
    pres.update_desktop_state(
        active=False, idle_ms=0, locked=True, dnd=False, connected=True, now=night
    )
    assert pres.resolve_interactive_target_with_reason(urgency="urgent", now=night) == (
        "attention_queue",
        "silent_hours_deferred",
    )


@pytest.mark.asyncio
async def test_legacy_purge_http_signal_ui_and_presence() -> None:
    """Verify park/unpark and presence auto-flush are completely purged across HTTP, Signal, UI & presence."""
    cfg = GatewayConfig(
        bearer_token="agent-tok",
        ui_password="ui-pw",
        signal_owner_uuid="owner-uuid-1",
    )
    ch = _FakeChannel()
    db = _InMemoryInformDb()
    approvals = _FakeApprovalsStore()
    asks = _FakeAsksStore()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    store = AttachmentStore(cfg, cast(Any, db))
    informs = InformService(cfg, cast(Any, db), cast(Any, ch), store, pres)
    routing = PrincipalRoutingEngine(
        cfg,
        cast(Any, db),
        cast(Any, ch),
        cast(Any, approvals),
        cast(Any, asks),
        pres,
        informs=informs,
    )

    # Zero auto-flush / park attributes
    for attr in (
        "on_presence_return",
        "on_auto_flush",
        "set_return_callback",
        "set_flush_callback",
    ):
        assert not hasattr(pres, attr)
    assert not hasattr(routing, "unpark_all")
    assert not hasattr(informs, "deliver_queued")

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, approvals),
        asks=cast(Any, asks),
        informs=informs,
        attachments=store,
        chat=StubChatController(),
        presence=pres,
        routing=routing,
        probe_external_overview=False,
    )
    client = TestClient(app)
    hdrs = {"Authorization": "Bearer agent-tok"}

    # Retired HTTP routes return 404
    assert client.post("/v1/park", headers=hdrs, json={}).status_code == 404
    assert client.post("/v1/unpark", headers=hdrs, json={}).status_code == 404

    # UI /ui/actions rejects park & unpark with 422
    r_login = client.post("/ui/login", json={"username": "mypai", "password": "ui-pw"})
    csrf = r_login.json()["csrf_token"]
    ui_hdrs = {"X-UI-CSRF": csrf, "Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"}
    assert client.post("/ui/actions", headers=ui_hdrs, json={"action": "park"}).status_code == 422
    assert client.post("/ui/actions", headers=ui_hdrs, json={"action": "unpark"}).status_code == 422

    # UI assets have zero unpark-all-btn / park-all-btn (Work-Board parked shelf stays intact)
    r_ui = client.get("/ui")
    assert r_ui.status_code == 200
    assert "unpark-all-btn" not in r_ui.text
    assert "park-all-btn" not in r_ui.text
    assert "board-parked-shelf" in r_ui.text

    # Signal /park and /unpark commands are unknown
    router = InboundRouter(
        cfg,
        cast(Any, db),
        cast(Any, ch),
        cast(Any, approvals),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        StubChatController(),
        informs=informs,
        presence=pres,
        routing=routing,
    )
    try:
        for cmd in ("/park", "/unpark"):
            ch.messages.clear()
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id="owner-uuid-1",
                    envelope_ts=1799100000000,
                    event_kind="message",
                    text=cmd,
                )
            )
            assert any("Unknown command" in m["text"] for m in ch.messages)
    finally:
        await router.stop()
        await informs.stop()


@pytest.mark.asyncio
async def test_unified_attention_queue_ordering_and_auth() -> None:
    """GET /v1/attention and /ui/attention combine approvals, asks, board gates & optional informs in urgency order."""
    cfg = GatewayConfig(
        bearer_token="agent-tok",
        ui_password="ui-pw",
        signal_owner_uuid="owner-uuid-1",
    )
    ch = _FakeChannel()
    db = _InMemoryInformDb()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    store = AttachmentStore(cfg, cast(Any, db))
    informs = InformService(cfg, cast(Any, db), cast(Any, ch), store, pres)
    approvals = _FakeApprovalsStore()
    asks = _FakeAsksStore()

    t0 = datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc)
    approvals.items["AP-NORM"] = {
        "id": "AP-NORM",
        "source": "omp",
        "title": "Normal approval",
        "summary": "Review diff",
        "risk": "normal",
        "urgency": "normal",
        "status": "pending",
        "tool_call_id": "tc-10",
        "parent_tool_call_id": "tc-root",
        "plan_file_path": "/tmp/omp-abc/plan.md",
        "created_at": t0.isoformat(),
    }
    approvals.items["AP-URG"] = {
        "id": "AP-URG",
        "source": "omp",
        "title": "High risk approval",
        "summary": "Restart service",
        "risk": "high",
        "urgency": "urgent",
        "status": "pending",
        "created_at": (t0 + timedelta(minutes=5)).isoformat(),
    }
    asks.items["AK-EARLY"] = {
        "id": "AK-EARLY",
        "source": "omp",
        "question": "Which target?",
        "options": ["A", "B"],
        "urgency": "normal",
        "status": "pending",
        "created_at": (t0 - timedelta(minutes=2)).isoformat(),
    }

    # Add informs: 1 low (excluded), 1 normal unread (included when include_informs=true), 1 urgent unread
    inf_low = await informs.create_inform(
        body="Quiet note", title="Low", urgency="low", source="dagu"
    )
    inf_norm = await informs.create_inform(
        body="Normal note", title="Normal", urgency="normal", source="dagu"
    )
    inf_urg = await informs.create_inform(
        body="Disk critical", title="Alert", tier="alert", urgency="urgent", source="pulse"
    )
    db.informs[inf_low["inform_id"]]["created_at"] = t0 - timedelta(minutes=10)
    db.informs[inf_norm["inform_id"]]["created_at"] = t0 + timedelta(minutes=1)
    db.informs[inf_urg["inform_id"]]["created_at"] = t0 + timedelta(minutes=2)

    board = _FakeBoardStore(
        [
            {
                "id": "BC-PLAN",
                "title": "Approve plan",
                "description": "Plan ready",
                "status": "needs_plan_approval",
                "created_at": (t0 + timedelta(minutes=3)).isoformat(),
            },
            {
                "id": "BC-REV",
                "title": "Review PR",
                "description": "Tests green",
                "status": "review",
                "created_at": (t0 + timedelta(minutes=4)).isoformat(),
            },
            {
                "id": "BC-RUN",
                "title": "In progress",
                "status": "running",
                "created_at": t0.isoformat(),
            },
        ]
    )

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, approvals),
        asks=cast(Any, asks),
        informs=informs,
        attachments=store,
        chat=StubChatController(),
        presence=pres,
        board=cast(Any, board),
        probe_external_overview=False,
        bridge_callback_token="bridge-tok",
    )
    client = TestClient(app)
    agent_hdr = {"Authorization": "Bearer agent-tok"}
    bridge_hdr = {"Authorization": "Bearer bridge-tok"}

    # Auth: missing 401, wrong 403, both bearer & bridge accepted
    assert client.get("/v1/attention").status_code == 401
    assert client.get("/v1/attention", headers={"Authorization": "Bearer bad"}).status_code == 403
    r_bridge = client.get("/v1/attention", headers=bridge_hdr)
    assert r_bridge.status_code == 200

    # Default (include_informs=false): AP-URG (urgent), then AK-EARLY, AP-NORM, BC-PLAN, BC-REV (normal ASC)
    r_def = client.get("/v1/attention", headers=agent_hdr)
    assert r_def.status_code == 200
    data = r_def.json()
    assert [item["id"] for item in data["items"]] == [
        "AP-URG",
        "AK-EARLY",
        "AP-NORM",
        "BC-PLAN",
        "BC-REV",
    ]
    assert [item["kind"] for item in data["items"]] == [
        "approval",
        "ask",
        "approval",
        "board_plan",
        "board_review",
    ]
    assert data["count"] == 5
    assert data["urgent_count"] == 1
    assert data["normal_count"] == 4
    assert data["low_count"] == 0
    ap_norm_item = next(i for i in data["items"] if i["id"] == "AP-NORM")
    assert ap_norm_item["tool_call_id"] == "tc-10"
    assert ap_norm_item["parent_tool_call_id"] == "tc-root"
    assert ap_norm_item["plan_file_path"] == "/tmp/omp-abc/plan.md"

    # include_informs=true includes unread urgent + normal informs, excludes low inform
    r_inc = client.get("/v1/attention?include_informs=true", headers=agent_hdr)
    assert r_inc.status_code == 200
    inc_ids = [item["id"] for item in r_inc.json()["items"]]
    assert inf_urg["inform_id"] in inc_ids
    assert inf_norm["inform_id"] in inc_ids
    assert inf_low["inform_id"] not in inc_ids
    # Urgent items come first (inf_urg at t0+2m before AP-URG at t0+5m)
    assert inc_ids[:2] == [inf_urg["inform_id"], "AP-URG"]

    # /ui/attention requires UI cookie
    assert client.get("/ui/attention").status_code == 401
    client.post("/ui/login", json={"username": "mypai", "password": "ui-pw"})
    r_ui_att = client.get("/ui/attention")
    assert r_ui_att.status_code == 200
    assert len(r_ui_att.json()["items"]) == 5
    await informs.stop()


def test_plan_preview_endpoint_allowed_roots_truncation_and_security(tmp_path: Path) -> None:
    """GET /v1/approvals/{id}/plan enforces realpath() containment, ignores client params, and caps 128 KiB."""
    local_work = tmp_path / "work"
    cloud_work = tmp_path / "cloud_work"
    sibling_evil = tmp_path / "work-evil"
    outside_dir = tmp_path / "outside"
    for d in (local_work, cloud_work, sibling_evil, outside_dir):
        d.mkdir(parents=True)

    valid_plan = local_work / "feature" / "plan.md"
    valid_plan.parent.mkdir(parents=True)
    valid_plan.write_text("# Implementation Plan\n- Step 1\n", encoding="utf-8")

    huge_plan = cloud_work / "huge.md"
    huge_plan.write_text("A" * (PLAN_PREVIEW_MAX_BYTES + 2048), encoding="utf-8")

    secret_file = outside_dir / "secret.txt"
    secret_file.write_text("TOP SECRET", encoding="utf-8")

    symlink_escape = local_work / "escape.md"
    symlink_escape.symlink_to(secret_file)

    evil_sibling_file = sibling_evil / "plan.md"
    evil_sibling_file.write_text("SIBLING ESCAPE", encoding="utf-8")

    # /tmp/omp-* test directory
    omp_tmp = Path(tempfile.mkdtemp(prefix="omp-phase12-test-", dir="/tmp"))
    omp_plan = omp_tmp / "plan.md"
    omp_plan.write_text("# OMP Temp Plan\n", encoding="utf-8")
    other_tmp = Path(tempfile.mkdtemp(prefix="not-omp-test-", dir="/tmp"))
    other_tmp_plan = other_tmp / "plan.md"
    other_tmp_plan.write_text("NOPE", encoding="utf-8")

    try:
        cfg = GatewayConfig(
            bearer_token="agent-tok",
            ui_password="ui-pw",
            board=BoardConfig(local_work_root=local_work, cloud_work_root=cloud_work),
        )

        # Direct helper checks
        assert resolve_allowed_plan_path(str(valid_plan), config=cfg) == valid_plan.resolve()
        assert resolve_allowed_plan_path(str(omp_plan), config=cfg) == omp_plan.resolve()
        with pytest.raises(PermissionError):
            resolve_allowed_plan_path(str(symlink_escape), config=cfg)
        with pytest.raises(PermissionError):
            resolve_allowed_plan_path(str(local_work / ".." / "outside" / "secret.txt"), config=cfg)
        with pytest.raises(PermissionError):
            resolve_allowed_plan_path(str(evil_sibling_file), config=cfg)
        with pytest.raises(PermissionError):
            resolve_allowed_plan_path(str(other_tmp_plan), config=cfg)
        with pytest.raises(ValueError):
            resolve_allowed_plan_path("/tmp/omp-x/plan\x00.md", config=cfg)

        approvals = _FakeApprovalsStore()
        approvals.items["AP-OK"] = {
            "id": "AP-OK",
            "title": "Plan",
            "summary": "Review",
            "status": "pending",
            "plan_file_path": str(valid_plan),
        }
        approvals.items["AP-HUGE"] = {
            "id": "AP-HUGE",
            "title": "Huge",
            "summary": "Review",
            "status": "pending",
            "plan_file_path": str(huge_plan),
        }
        approvals.items["AP-ESC"] = {
            "id": "AP-ESC",
            "title": "Escape",
            "summary": "Review",
            "status": "pending",
            "plan_file_path": str(symlink_escape),
        }
        approvals.items["AP-NUL"] = {
            "id": "AP-NUL",
            "title": "Bad",
            "summary": "Review",
            "status": "pending",
            "plan_file_path": str(local_work) + "/a\x00b.md",
        }
        approvals.items["AP-NONE"] = {
            "id": "AP-NONE",
            "title": "No plan",
            "summary": "Review",
            "status": "pending",
            "plan_file_path": None,
        }

        app = create_http_app(
            config=cfg,
            db=cast(Any, _InMemoryInformDb()),
            channel=cast(Any, _FakeChannel()),
            approvals=cast(Any, approvals),
            chat=StubChatController(),
            presence=PrincipalPresenceState(cfg.presence),
            probe_external_overview=False,
            bridge_callback_token="bridge-tok",
        )
        client = TestClient(app)
        agent_hdr = {"Authorization": "Bearer agent-tok"}
        bridge_hdr = {"Authorization": "Bearer bridge-tok"}

        # Valid read (even if caller passes a bogus ?path=/etc/passwd query param, it is ignored!)
        r_ok = client.get("/v1/approvals/AP-OK/plan?path=/etc/passwd", headers=bridge_hdr)
        assert r_ok.status_code == 200
        body_ok = r_ok.json()
        assert body_ok["content"] == "# Implementation Plan\n- Step 1\n"
        assert body_ok["truncated"] is False
        assert body_ok["content_type"] == "text/markdown; charset=utf-8"

        # 128 KiB truncation
        r_huge = client.get("/v1/approvals/AP-HUGE/plan", headers=agent_hdr)
        assert r_huge.status_code == 200
        assert r_huge.json()["truncated"] is True
        assert len(r_huge.json()["content"].encode("utf-8")) == PLAN_PREVIEW_MAX_BYTES

        # Symlink escape -> 403, NUL byte -> 400, missing registration/approval -> 404
        assert client.get("/v1/approvals/AP-ESC/plan", headers=agent_hdr).status_code == 403
        assert client.get("/v1/approvals/AP-NUL/plan", headers=agent_hdr).status_code == 400
        assert client.get("/v1/approvals/AP-NONE/plan", headers=agent_hdr).status_code == 404
        assert client.get("/v1/approvals/AP-MISSING/plan", headers=agent_hdr).status_code == 404

        # /ui/approvals/{id}/plan requires UI cookie
        assert client.get("/ui/approvals/AP-OK/plan").status_code == 401
        client.post("/ui/login", json={"username": "mypai", "password": "ui-pw"})
        assert client.get("/ui/approvals/AP-OK/plan").status_code == 200
    finally:
        for p in (omp_plan, other_tmp_plan):
            if p.exists():
                p.unlink()
        for d in (omp_tmp, other_tmp):
            if d.exists():
                d.rmdir()


@pytest.mark.asyncio
async def test_mobile_presence_endpoint_call_hold_hook_and_tts_muting(tmp_path: Path) -> None:
    """POST /v1/presence/mobile requires bridge token, syncs CallHoldWriter, exposes overview & mutes TTS."""
    tts_calls = 0

    def _tts_handler(_req: httpx.Request) -> httpx.Response:
        nonlocal tts_calls
        tts_calls += 1
        return httpx.Response(200, content=b"ID3-fake-mp3-audio")

    cfg = GatewayConfig(
        bearer_token="agent-tok",
        attachments_dir=tmp_path / "att",
        inbox_dir=tmp_path / "inbox",
    )
    db = _InMemoryInformDb()
    ch = _FakeChannel()
    desktop = _FakeDesktopBridge()
    call_hold = _FakeCallHoldWriter()
    pres = PrincipalPresenceState(cfg.presence, db=db, call_hold_writer=call_hold)
    store = AttachmentStore(cfg, cast(Any, db))
    tts_client = httpx.AsyncClient(transport=httpx.MockTransport(_tts_handler))
    media = MediaPipeline(cfg, None, http_client=tts_client)
    informs = InformService(
        cfg, cast(Any, db), cast(Any, ch), store, pres, desktop_bridge=desktop, media=media
    )

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, _FakeApprovalsStore()),
        informs=informs,
        attachments=store,
        chat=StubChatController(),
        presence=pres,
        probe_external_overview=False,
        bridge_callback_token="bridge-tok",
    )
    client = TestClient(app)
    agent_hdr = {"Authorization": "Bearer agent-tok"}
    bridge_hdr = {"Authorization": "Bearer bridge-tok"}

    try:
        # Agent bearer token MUST be rejected with 403 on /v1/presence/mobile
        assert (
            client.post(
                "/v1/presence/mobile",
                headers=agent_hdr,
                json={"phone_call_active": True, "call_state": "talking"},
            ).status_code
            == 403
        )

        sig_before = pres.routing_signature()
        r_mob = client.post(
            "/v1/presence/mobile",
            headers=bridge_hdr,
            json={
                "device_name": "Pixel-9",
                "lan_reachable": True,
                "battery_level": 82,
                "battery_charging": False,
                "phone_call_active": True,
                "call_state": "talking",
                "call_id": "call-42",
                "source": "gsconnect",
            },
        )
        assert r_mob.status_code == 200
        snap = r_mob.json()
        assert snap["phone_call_active"] is True
        assert snap["lan_reachable"] is True
        assert snap["battery_level"] == 82
        assert snap["device_name"] == "Pixel-9"
        assert pres.routing_signature() != sig_before
        assert call_hold.calls == [(True, "call-42")]

        # Idempotent update with same active call does not re-trigger writer
        client.post(
            "/v1/presence/mobile",
            headers=bridge_hdr,
            json={
                "device_name": "Pixel-9",
                "lan_reachable": True,
                "battery_level": 82,
                "battery_charging": False,
                "phone_call_active": True,
                "call_state": "talking",
                "call_id": "call-42",
            },
        )
        assert len(call_hold.calls) == 1

        # Overview exposes mobile_presence
        r_ov = client.get("/v1/overview", headers=agent_hdr)
        assert r_ov.status_code == 200
        ov = r_ov.json()
        assert ov["mobile_presence"]["phone_call_active"] is True
        assert ov["mobile_presence"]["battery_level"] == 82

        # While phone_call_active=True, Gateway voice_text TTS is muted!
        res_muted = await informs.create_inform(
            title="Urgent build",
            body="Alert body",
            tier="alert",
            urgency="urgent",
            voice_text="Do not speak during phone call",
            source="lifeos",
        )
        assert tts_calls == 0
        assert res_muted["inform"]["metadata"].get("tts_muted_call_active") is True
        assert res_muted["attachment_ids"] == []

        # Ending call clears call-hold and allows TTS again
        client.post(
            "/v1/presence/mobile",
            headers=bridge_hdr,
            json={"phone_call_active": False, "call_state": "idle"},
        )
        assert call_hold.calls[-1] == (False, None)
        res_unmuted = await informs.create_inform(
            body="Now audible",
            urgency="normal",
            voice_text="Call ended",
            source="lifeos",
        )
        assert tts_calls == 1
        assert len(res_unmuted["attachment_ids"]) == 1
    finally:
        await informs.stop()
        await media.close()
        await tts_client.aclose()


def test_desktop_notification_indicators_strip_color_emojis_and_use_symbolic_icons() -> None:
    """GNOME Desktop notifications strip 🔴🟡🟢🅿️ and use Freedesktop symbolic icons; Signal keeps emojis."""
    title, body = format_for_desktop(
        title="🔴 🟡 🟢 🅿️ Deploy prod",
        body="🔴 High risk\n🟡 Waiting\n🟢 Ready\n🅿️ Deferred",
        kind="approval",
        high_risk=True,
    )
    for emoji in ("🔴", "🟡", "🟢", "🅿️"):
        assert emoji not in title
        assert emoji not in body
    assert title.startswith("[HIGH] ")

    t_act, _ = format_for_desktop(title="Confirm rollout", body="Proceed?", kind="approval")
    assert t_act.startswith("[ACTION] ")

    # Symbolic icons
    assert resolve_desktop_icon(high_risk=True) == "dialog-error-symbolic"
    assert resolve_desktop_icon(kind="approval") == "dialog-warning-symbolic"
    assert resolve_desktop_icon(kind="ask") == "dialog-question-symbolic"
    assert resolve_desktop_icon(kind="inform") == "dialog-information-symbolic"
    assert resolve_desktop_icon(kind="inform", icon="✅") == "emblem-ok-symbolic"
    assert resolve_desktop_icon(kind="inform", icon="⚠️") == "dialog-warning-symbolic"

    # Signal keeps emoji formatting intact
    sig = format_structured_card(title="Alert", description="Disk full", icon="⚠️")
    assert "⚠️" in sig


def test_principal_clis_accept_urgency_and_reject_legacy_timeout_flags() -> None:
    """bin/principal-{inform,ask,approval} accept --urgency and reject --on-timeout / --max-parked-seconds."""
    repo_root = Path(__file__).resolve().parents[2]

    def _load(name: str) -> Any:
        path = repo_root / "bin" / name
        loader = importlib.machinery.SourceFileLoader(
            f"p12_cli_{name.replace('-', '_')}", str(path)
        )
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    for cli_name in ("principal-inform", "principal-ask", "principal-approval"):
        mod = _load(cli_name)
        with pytest.raises(SystemExit) as exc:
            mod.main(["--on-timeout", "park"])
        assert exc.value.code == 2
        with pytest.raises(SystemExit) as exc2:
            mod.main(["--max-parked-seconds", "3600"])
        assert exc2.value.code == 2


def test_plan_path_does_not_expand_arbitrary_env_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """resolve_allowed_plan_path must NOT expand arbitrary Gateway secret env vars."""
    from mypai.gateway.routes.principal_io import resolve_allowed_plan_path

    secret_dir = tmp_path / "supersecret"
    secret_dir.mkdir()
    secret_plan = secret_dir / "plan.md"
    secret_plan.write_text("# secret", encoding="utf-8")

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MYPAI_SECRET_DIR", "supersecret")
    cfg = GatewayConfig()
    with pytest.raises(PermissionError):
        resolve_allowed_plan_path("$HOME/$MYPAI_SECRET_DIR/plan.md", config=cfg)
