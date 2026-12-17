"""Unit tests for Phase 5 M3 Track 2 presence, routing engine, controller delegation, PARKED, and :22085/ui."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import (
    GatewayConfig,
    NamedSessionConfig,
    PresenceConfig,
    RoutingConfig,
    SilentHoursConfig,
)
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import (
    DesktopBridgeClient,
    PrincipalRoutingEngine,
    parse_controller_verdict,
)
from tests.unit.gateway_stubs import StubChatController


class _MemChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        self.messages.append({"text": text, **kwargs})
        return OutboundResult(channel="signal", sent_ts=1700000000000 + len(self.messages))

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
        return OutboundResult(channel="signal", sent_ts=1700000050000 + len(self.polls))

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True


class _FakeDesktopBridge(DesktopBridgeClient):
    def __init__(self) -> None:
        self.notifications: list[dict[str, Any]] = []
        self.closed: list[int] = []
        self.closed_requests: list[str] = []

    async def send_notification(
        self,
        *,
        title: str,
        body: str,
        critical: bool = False,
        urgency: Any = None,
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        request_id: str | None = None,
        kind: str = "inform",
        options: list[str] | None = None,
        dialog: dict[str, Any] | None = None,
        attachment_ids: list[str] | None = None,
        preview_attachment_id: str | None = None,
        replaces_id: int = 0,
        resident: bool = False,
        expire_timeout: int | None = None,
    ) -> int | None:
        nid = 100 + len(self.notifications)
        self.notifications.append(
            {
                "id": nid,
                "title": title,
                "body": body,
                "critical": critical,
                "urgency": urgency,
                "actions": actions or [],
                "request_id": request_id,
                "kind": kind,
                "options": options or [],
                "dialog": dialog,
                "attachment_ids": attachment_ids or [],
                "preview_attachment_id": preview_attachment_id,
                "replaces_id": replaces_id,
                "resident": resident,
                "expire_timeout": expire_timeout,
            }
        )
        return nid

    async def close_notification(self, notification_id: int) -> bool:
        self.closed.append(notification_id)
        return True

    async def close_request(self, request_id: str) -> bool:
        self.closed_requests.append(request_id)
        return True


class _FakeApprovals:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}
        self._seq = 0

    async def create_approval(self, **kwargs: Any) -> dict[str, Any]:
        self._seq += 1
        aid = f"AP-{self._seq:02d}"
        parked = bool(kwargs.get("parked"))
        item = {
            "id": aid,
            "source": kwargs["source"],
            "title": kwargs["title"],
            "summary": kwargs["summary"],
            "risk": kwargs.get("risk", "normal"),
            "status": "parked" if parked else "pending",
            "routing_target": kwargs.get("routing_target"),
            "delegated_to": kwargs.get("delegated_to"),
            "delegation_verdict": kwargs.get("delegation_verdict"),
            "desktop_notification_id": None,
            "ttl_remaining_seconds": float(kwargs.get("ttl_seconds") or 300) if parked else None,
            "created_at": "2026-12-07T18:00:00Z",
        }
        self.items[aid] = item
        return item

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        item = self.items.get(approval_id)
        if not item or item["status"] not in ("pending", "parked"):
            return None
        item["status"] = decision
        item["resolved_by"] = resolved_by
        item["note"] = note
        return item

    async def set_desktop_notification_id(self, approval_id: str, nid: int) -> None:
        if approval_id in self.items:
            self.items[approval_id]["desktop_notification_id"] = nid

    async def deliver_to_channel(self, approval: dict[str, Any]) -> None:
        approval["delivered_channel"] = True

    async def park_pending(
        self,
        *,
        reason: str = "manual",
        request_id: str | None = None,
        note: str | None = None,
    ) -> list[dict[str, Any]]:
        parked = []
        for item in self.items.values():
            if item["status"] == "pending" and (request_id is None or item["id"] == request_id):
                item["status"] = "parked"
                item["ttl_remaining_seconds"] = 240.0
                if note:
                    item["note"] = note
                parked.append(item)
        return parked

    async def unpark_all(self, *, routing_target: str | None = None) -> list[dict[str, Any]]:
        resumed = []
        for item in self.items.values():
            if item["status"] == "parked":
                item["status"] = "pending"
                if routing_target:
                    item["routing_target"] = routing_target
                resumed.append(item)
        return resumed

    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [i for i in self.items.values() if i["status"] in ("pending", "parked")]

    async def list_active_pending(self) -> list[dict[str, Any]]:
        return [i for i in self.items.values() if i["status"] == "pending"]

    async def list_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            return [i for i in self.items.values() if i["status"] == status]
        return list(self.items.values())


class _FakeSessions:
    def __init__(self, reply_text: str = "", *, sleep_s: float = 0.0) -> None:
        self.reply_text = reply_text
        self.sleep_s = sleep_s
        self.calls: list[dict[str, Any]] = []
        self._specs = {
            "worker": NamedSessionConfig(name="worker", kind="agent", approver="peer-controller"),
            "peer-controller": NamedSessionConfig(
                name="peer-controller", kind="agent", approver=None
            ),
        }

    def get(self, name: str) -> Any:
        spec = self._specs.get(name)
        if spec is None:
            return None
        return type("Sess", (), {"session_config": spec})()

    def status(self) -> list[dict[str, Any]]:
        return [
            {
                "name": s.name,
                "kind": s.kind,
                "state": "idle",
                "busy": False,
                "peers_role": s.peers_role,
                "approver": s.approver,
                "turn_count": 1,
                "idle_remaining_s": 1234.5,
                "session_id": f"sess-{s.name}",
                "cwd": str(s.cwd),
            }
            for s in self._specs.values()
        ]

    def telemetry(self, *, limit: int = 25) -> list[dict[str, Any]]:
        return [
            {
                "session": "principal-chat",
                "turn_id": 7,
                "status": "completed",
                "ttft_ms": 1850,
                "duration_ms": 3200,
                "uncached_tokens": 4100,
                "cached_tokens": 35000,
                "native_mcp_calls": 2,
                "bash_calls": 0,
                "advisor_yielded": 0,
            }
        ]

    async def send_session(self, name: str, **kwargs: Any) -> dict[str, Any]:
        self.calls.append({"name": name, **kwargs})
        if self.sleep_s > 0:
            await asyncio.sleep(self.sleep_s)
        return {"name": name, "status": "completed", "text": self.reply_text}


class _FakeDb:
    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return [
            {
                "id": 1,
                "event_kind": "approval_parked",
                "source": "worker",
                "channel": "parked",
                "summary": "[approval:AP-01 PARKED] Test item",
                "created_at": "2026-12-07T18:01:00Z",
            }
        ]


def test_presence_silent_hours_and_desktop_messenger_resolution() -> None:
    cfg = PresenceConfig(
        desktop_idle_afk_seconds=300,
        messenger_silent_hours=SilentHoursConfig(
            enabled=True, timezone="UTC", start="23:00", end="07:30"
        ),
        high_risk_bypass_silent_hours=True,
    )
    pres = PrincipalPresenceState(cfg)

    day = datetime(2026, 12, 7, 14, 0, tzinfo=timezone.utc)
    night = datetime(2026, 12, 7, 23, 30, tzinfo=timezone.utc)

    # Desktop offline: day -> messenger; night -> deferred/parked; high-risk -> messenger (bypass)
    assert pres.resolve_inform_target(now=day) == ("messenger", "sticky_messenger")
    assert pres.resolve_interactive_target(now=day) == "messenger"
    assert pres.resolve_inform_target(now=night) == ("deferred", "silent_hours_deferred")
    assert pres.resolve_interactive_target(now=night) == "parked"
    assert pres.resolve_interactive_target(high_risk=True, now=night) == "messenger"

    # Desktop becomes active -> AFK-to-active returns True and flips target to desktop; high-risk -> cc_both
    flipped = pres.update_desktop_state(active=True, idle_ms=5000, now=day)
    assert flipped is True
    assert pres.resolve_inform_target(now=day) == ("desktop", "desktop_present")
    assert pres.resolve_interactive_target(now=day) == "desktop"
    assert pres.resolve_interactive_target(high_risk=True, now=day) == "cc_both"

    # Real messenger interaction engages sticky_messenger during non-silent hours
    later = datetime(2026, 12, 7, 14, 5, tzinfo=timezone.utc)
    pres.record_messenger_input(now=later)
    assert pres.preferred_channel(now=later) == "messenger"
    assert pres.resolve_interactive_target(now=later) == "messenger"

    # Manual DND parks normal items and defers normal informs
    pres.set_manual_dnd(True, duration_seconds=600, now=later)
    assert pres.resolve_inform_target(now=later) == ("deferred", "dnd_deferred")
    assert pres.resolve_interactive_target(now=later) == "parked"
    assert pres.resolve_interactive_target(high_risk=True, now=later) == "cc_both"


def test_parse_controller_verdict_strict_and_ask_rule_bar() -> None:
    v_ok = parse_controller_verdict(
        '{"decision": "approve", "reason": "Reversible local lint run", "cited_rule": "workspace.lint"}'
    )
    assert v_ok.decision == "approve"

    # Non-JSON fails safe to escalate_principal
    v_bad = parse_controller_verdict("Sure, go ahead!")
    assert v_bad.decision == "escalate_principal"

    # Stricter rule/TELOS-cited bar for `ask`: approving without cited_rule downgrades!
    v_ask_uncited = parse_controller_verdict(
        '{"decision": "approve", "reason": "Looks fine", "answer": "Option A"}',
        is_ask=True,
    )
    assert v_ask_uncited.decision == "escalate_principal"

    v_ask_cited = parse_controller_verdict(
        '{"decision": "approve", "reason": "Matches preference", "cited_rule": "USER/TELOS/PREFS.md#style", "answer": "Option A"}',
        is_ask=True,
    )
    assert v_ask_cited.decision == "approve"
    assert v_ask_cited.answer == "Option A"
    assert v_ask_cited.cited_rule == "USER/TELOS/PREFS.md#style"


@pytest.mark.asyncio
async def test_routing_engine_delegation_high_risk_and_timeout_failsafe() -> None:
    cfg = GatewayConfig(
        bearer_token="tok",
        routing=RoutingConfig(controller_sla_seconds=1.0),
    )
    ch = _MemChannel()
    approvals = _FakeApprovals()
    desktop = _FakeDesktopBridge()
    pres = PrincipalPresenceState(cfg.presence)
    pres.update_desktop_state(active=True, idle_ms=1000)

    # 1. HIGH-RISK NEVER delegates -> CC BOTH (desktop CRITICAL + Signal)
    sessions = _FakeSessions('{"decision": "approve", "reason": "ok"}')
    engine = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        sessions=cast(Any, sessions),
        desktop_bridge=desktop,
    )
    ap_high = await engine.route_approval(
        source="worker", title="Force push", summary="git push -f", risk="high"
    )
    assert ap_high["status"] == "pending"
    assert ap_high["routing_target"] == "cc_both"
    assert len(sessions.calls) == 0
    assert len(desktop.notifications) == 1
    assert desktop.notifications[0]["critical"] is True

    # 2. Normal-risk with approver=peer-controller auto-approves on valid JSON verdict
    ap_norm = await engine.route_approval(
        source="worker", title="Run ruff", summary="ruff check", risk="normal"
    )
    assert ap_norm["status"] == "approved"
    assert ap_norm["resolved_by"] == "controller:peer-controller"
    assert len(sessions.calls) == 1

    # 3. Controller deny_adjust denies AND informs principal on active desktop
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.informs import InformService

    informs = InformService(
        cfg,
        None,
        cast(Any, ch),
        AttachmentStore(cfg, None),
        pres,
        desktop_bridge=desktop,
    )
    sessions_deny = _FakeSessions('{"decision": "deny_adjust", "reason": "Use --check only"}')
    engine_deny = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        informs=informs,
        sessions=cast(Any, sessions_deny),
        desktop_bridge=desktop,
    )
    ap_denied = await engine_deny.route_approval(
        source="worker", title="Format repo", summary="ruff format", risk="normal"
    )
    assert ap_denied["status"] == "denied"
    assert "deny_adjust" in (ap_denied.get("note") or "")
    assert any("Controller denied" in n["title"] for n in desktop.notifications)

    # 4. Controller timeout fails safe to interactive escalation (never fail-open)
    sessions_slow = _FakeSessions('{"decision": "approve", "reason": "late"}', sleep_s=2.0)
    engine_slow = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        sessions=cast(Any, sessions_slow),
        desktop_bridge=desktop,
    )
    ap_esc = await engine_slow.route_approval(
        source="worker", title="Slow review", summary="check", risk="normal"
    )
    assert ap_esc["status"] == "pending"

    # 5. Manual DND parks approval + parks ask with async_follow_up=True
    pres.set_manual_dnd(True)
    ap_parked = await engine.route_approval(
        source="api", title="Night task", summary="deploy?", risk="normal"
    )
    assert ap_parked["status"] == "parked"

    ask_parked = await engine.route_ask(
        source="api", question="Choose tier?", options=["Fast", "Thorough"]
    )
    assert ask_parked["status"] == "parked"
    assert ask_parked["async_follow_up"] is True

    # Unpark resumes parked approval
    pres.set_manual_dnd(False)
    unpark = await engine.unpark_all(trigger="signal:/unpark")
    assert unpark["resumed_approvals"] == 1
    assert approvals.items[ap_parked["id"]]["status"] == "pending"


def test_control_plane_ui_and_overview_auth() -> None:
    cfg = GatewayConfig(bearer_token="secret-bearer", ui_password="ui-secret-password")
    ch = _MemChannel()
    db = _FakeDb()
    approvals = _FakeApprovals()
    pres = PrincipalPresenceState(cfg.presence)
    sessions = _FakeSessions()
    routing = PrincipalRoutingEngine(
        cfg, None, cast(Any, ch), cast(Any, approvals), None, pres, sessions=cast(Any, sessions)
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, approvals),
        chat=StubChatController(),
        sessions=cast(Any, sessions),
        presence=pres,
        routing=routing,
        probe_external_overview=False,
    )
    client = TestClient(app)

    # /v1/overview stays protected by Bearer auth
    assert client.get("/v1/overview").status_code == 401
    r_api = client.get("/v1/overview", headers={"Authorization": "Bearer secret-bearer"})
    assert r_api.status_code == 200
    body = r_api.json()
    assert "daemons" in body and "presence" in body and "agents" in body and "telemetry" in body
    assert len(body["agents"]) == 2
    # The Sessions tab binds these exact producer keys (idle countdown, turn ordinal).
    assert body["agents"][0]["idle_remaining_s"] == 1234.5
    assert body["telemetry"][0]["ttft_ms"] == 1850
    assert body["telemetry"][0]["turn_id"] == 7

    # /ui and /ui/overview reject unauthenticated requests (and Bearer tokens)
    assert client.get("/ui").status_code == 401
    assert client.get("/ui", headers={"Authorization": "Bearer secret-bearer"}).status_code == 401
    assert client.get("/ui/overview").status_code == 401

    # Authenticate via /ui/login -> sets HttpOnly session cookie
    r_login = client.post(
        "/ui/login",
        json={"username": "mypai", "password": "ui-secret-password"},
    )
    assert r_login.status_code == 200
    assert r_login.json()["ok"] is True

    # Authenticated /ui renders the 5-tab Control Plane HTML + cache-busted static assets
    r_ui = client.get("/ui")
    assert r_ui.status_code == 200
    assert "MyPAI Control Plane" in r_ui.text
    assert "Theme: System" in r_ui.text
    assert "Systemd Services" in r_ui.text
    assert "Cgroup Process Tree" in r_ui.text
    assert "/ui/assets/styles.css?v=" in r_ui.text
    assert "/ui/assets/js/app.js?v=" in r_ui.text
    cfg_match = re.search(
        r'<script id="mypai-ui-config" type="application/json">([^<]+)</script>', r_ui.text
    )
    assert cfg_match is not None
    assert json.loads(cfg_match.group(1))["csrfToken"]

    r_app_js = client.get("/ui/assets/js/app.js")
    r_sess_js = client.get("/ui/assets/js/sessions.js")
    r_req_js = client.get("/ui/assets/js/requests.js")
    assert r_app_js.status_code == 200
    assert r_sess_js.status_code == 200
    assert r_req_js.status_code == 200
    assert "fmtDur(ag.idle_remaining_s)" in r_sess_js.text
    assert "ag.idle_remaining_seconds" not in r_sess_js.text
    # A typed approval note must survive an SSE-triggered re-render (stable ids + focus restore).
    assert "captureFocus()" in r_app_js.text and "restoreFocus(focusSpot)" in r_app_js.text
    assert 'trackedInput("input", "req-note-" + req.id' in r_req_js.text
    # Path traversal and raw HTML shell reads on /ui/assets/* must be rejected
    assert client.get("/ui/assets/../ui_assets.py").status_code == 404
    assert client.get("/ui/assets/index.html").status_code == 404

    # Authenticated /ui/overview succeeds with session cookie
    r_data = client.get("/ui/overview")
    assert r_data.status_code == 200
    assert r_data.json()["daemons"]["gateway"]["ok"] is True

    # Presence & DND endpoints require Bearer auth
    r_dnd = client.post(
        "/v1/presence/dnd",
        headers={"Authorization": "Bearer secret-bearer"},
        json={"enabled": True, "duration_seconds": 120},
    )
    assert r_dnd.status_code == 200
    assert r_dnd.json()["manual_dnd"] is True


def test_single_item_park_api_and_unpark_details_dialog() -> None:
    cfg = GatewayConfig(bearer_token="secret-bearer")
    ch = _MemChannel()
    db = _FakeDb()
    approvals = _FakeApprovals()
    pres = PrincipalPresenceState(cfg.presence)
    pres.update_desktop_state(active=True, idle_ms=0)
    desktop_calls: list[dict[str, Any]] = []

    class _RecordingDesktop:
        async def send_notification(self, **kwargs: Any) -> int:
            desktop_calls.append(kwargs)
            return len(desktop_calls) + 100

        async def close_request(self, request_id: str) -> None:
            desktop_calls.append({"closed": request_id})

    routing = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        desktop_bridge=cast(Any, _RecordingDesktop()),
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, approvals),
        chat=StubChatController(),
        presence=pres,
        routing=routing,
        probe_external_overview=False,
    )
    client = TestClient(app)
    hdrs = {"Authorization": "Bearer secret-bearer"}

    r1 = client.post(
        "/v1/approvals",
        headers=hdrs,
        json={"source": "worker", "title": "First", "summary": "Body 1", "mode": "async"},
    )
    r2 = client.post(
        "/v1/approvals",
        headers=hdrs,
        json={"source": "worker", "title": "Second", "summary": "Body 2", "mode": "async"},
    )
    id1 = r1.json()["id"]
    id2 = r2.json()["id"]

    # Park only id1 via Desktop Defer payload
    r_park = client.post(
        "/v1/park",
        headers=hdrs,
        json={"request_id": id1, "reason": "desktop_defer", "note": "check later"},
    )
    assert r_park.status_code == 200
    assert r_park.json()["parked_approvals"] == 1
    assert approvals.items[id1]["status"] == "parked"
    assert approvals.items[id1]["note"] == "check later"
    assert approvals.items[id2]["status"] == "pending"
    assert {"closed": id1} in desktop_calls

    desktop_calls.clear()
    r_unpark = client.post("/v1/unpark", headers=hdrs)
    assert r_unpark.status_code == 200
    assert r_unpark.json()["resumed_approvals"] == 1
    assert approvals.items[id1]["routing_target"] == "desktop"
    resumed_notifs = [c for c in desktop_calls if c.get("request_id") == id1]
    assert len(resumed_notifs) == 1
    assert any(aid == f"details:{id1}" for aid, _ in resumed_notifs[0]["actions"])
    assert resumed_notifs[0]["dialog"]["kind"] == "approval"
    assert resumed_notifs[0]["dialog"]["summary"] == "Body 1"


@pytest.mark.asyncio
async def test_stateless_oneshot_peer_controller_and_sla_failsafe(tmp_path: Path) -> None:
    """Stateless routing.controller runs one-shot omp-call with 0 persistent sessions and fail-safe SLA."""
    from mypai.gateway.config import RoutingConfig, StatelessControllerConfig

    preamble = tmp_path / "peer-controller.md"
    preamble.write_text("# peer-controller rules\n", encoding="utf-8")

    ctrl_cfg = StatelessControllerConfig(
        name="peer-controller",
        enabled=True,
        command=[
            "omp-call",
            "--local",
            "--lifeos",
            "--ephemeral",
            "--silent",
            "--tools",
            "read,grep,glob",
        ],
        preamble_file=preamble,
        cwd=tmp_path,
        timeout_seconds=1.0,
    )
    cfg = GatewayConfig(
        bearer_token="tok",
        routing=RoutingConfig(controller_sla_seconds=1.0, controller=ctrl_cfg),
    )
    ch = _MemChannel()
    approvals = _FakeApprovals()
    pres = PrincipalPresenceState(cfg.presence)
    pres.update_desktop_state(active=False, locked=True)

    invocations: list[list[str]] = []
    mode_state = {"behavior": "approve"}

    async def fake_runner(cmd: list[str], sla: float) -> str:
        invocations.append(cmd)
        if mode_state["behavior"] == "approve":
            return json.dumps(
                {
                    "decision": "approve",
                    "reason": "Low-risk local read/edit allowed by policy",
                    "cited_rule": "USER/TELOS/rules.md#local-safe",
                    "answer": "Proceed with Option A",
                }
            )
        if mode_state["behavior"] == "timeout":
            await asyncio.sleep(sla + 2.0)
            return "{}"
        return "not-json"

    class _FakeSessions:
        def get(self, name: str) -> Any:
            if name == "worker":
                return SimpleNamespace(session_config=SimpleNamespace(approver="peer-controller"))
            return None

    routing = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        sessions=cast(
            Any, _FakeSessions()
        ),  # Server-side session config delegates to stateless controller
        controller_runner=fake_runner,
    )

    # Caller metadata.approver alone is ignored for unconfigured sources (D1-6)
    assert (
        routing.resolve_session_approver(
            source="untrusted", metadata={"approver": "peer-controller"}
        )
        is None
    )
    assert routing.resolve_session_approver(source="worker", metadata={}) == "peer-controller"

    # 1. Non-high-risk approval delegated to stateless controller -> auto-approved
    ap = await routing.route_approval(
        source="worker",
        title="Run unit tests",
        summary="pytest -q",
        risk="normal",
        mode="async",
        metadata={"approver": "peer-controller"},
    )
    assert ap["status"] == "approved"
    assert ap["resolved_by"] == "controller:peer-controller"
    assert len(invocations) == 1
    assert "--ephemeral" in invocations[0]
    assert "--append-prompt-file" in invocations[0]
    assert str(preamble) in invocations[0]

    # 2. Ask with explicit cited_rule + answer -> resolved by stateless controller
    ask_res = await routing.route_ask(
        source="worker",
        question="Which option?",
        options=["Option A", "Option B"],
        mode="async",
        metadata={"approver": "peer-controller"},
    )
    assert ask_res["status"] == "answered"
    assert ask_res["answer"] == "Proceed with Option A"
    assert ask_res["cited_rule"] == "USER/TELOS/rules.md#local-safe"

    # 3. Timeout -> fail-safe escalation to principal (pending on Signal)
    mode_state["behavior"] = "timeout"
    ap_timeout = await routing.route_approval(
        source="worker",
        title="Slow check",
        summary="times out",
        risk="normal",
        mode="async",
        metadata={"approver": "peer-controller"},
    )
    assert ap_timeout["status"] == "pending"


def test_neutral_gateway_routes_a2ui_hook_and_status_ribbon() -> None:
    """Verify /v1/{informs,asks}, retired /v1/{notifications,deferred,conversations,notify,polls}, and ribbon."""
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.informs import InformService
    from mypai.gateway.overview import format_status_ribbon

    cfg = GatewayConfig(bearer_token="secret-bearer")
    ch = _MemChannel()
    db = _FakeDb()
    approvals = _FakeApprovals()
    pres = PrincipalPresenceState(cfg.presence)
    pres.update_desktop_state(active=False, locked=True)
    store = AttachmentStore(cfg, None)
    informs = InformService(cfg, None, cast(Any, ch), store, pres)
    routing = PrincipalRoutingEngine(
        cfg, None, cast(Any, ch), cast(Any, approvals), None, pres, informs=informs
    )
    sessions = _FakeSessions()
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, approvals),
        informs=informs,
        attachments=store,
        chat=StubChatController(),
        sessions=cast(Any, sessions),
        presence=pres,
        routing=routing,
        probe_external_overview=False,
    )
    client = TestClient(app)
    hdrs = {
        "Authorization": "Bearer secret-bearer",
        "X-Mypai-Caller-Type": "interactive-terminal",
        "X-Mypai-Caller-Llm": "local",
    }

    # Retired routes return 404
    assert client.post("/v1/notify", headers=hdrs, json={"text": "old"}).status_code == 404
    assert client.get("/v1/polls", headers=hdrs).status_code == 404
    assert client.post("/v1/notifications", headers=hdrs, json={"text": "old"}).status_code == 404
    assert client.get("/v1/deferred", headers=hdrs).status_code == 404
    assert client.get("/v1/conversations", headers=hdrs).status_code == 404
    assert (
        client.post(
            "/v1/conversations/start", headers=hdrs, json={"topic": "t", "message": "m"}
        ).status_code
        == 404
    )

    # Unified /v1/informs with ui_surface
    r_inf = client.post(
        "/v1/informs",
        headers=hdrs,
        json={
            "body": "Hello unified inform",
            "ui_surface": {"version": "a2ui/0.8", "surface_id": "card-1", "components": []},
        },
    )
    assert r_inf.status_code == 201
    assert r_inf.json()["ok"] is True
    assert r_inf.json()["inform_id"].startswith("IN-")

    assert client.get("/v1/informs", headers=hdrs).status_code == 200
    assert client.get("/v1/asks", headers=hdrs).status_code == 200

    # Unified /v1/overview schema + status ribbon
    r_ov = client.get("/v1/overview", headers=hdrs)
    assert r_ov.status_code == 200
    ov = r_ov.json()
    assert "status_summary" in ov and "status_ribbon" in ov
    assert "informs" in ov and "asks" in ov and "parked_asks" in ov
    assert "work_complete_enabled" in ov and "last_interaction_channel" in ov
    assert "deferred_notifications" not in ov and "open_conversations" not in ov
    assert ov["status_ribbon"] == format_status_ribbon(ov["status_summary"])
    assert ov["status_ribbon"].startswith("🤖 ")
    assert "🔔 " in ov["status_ribbon"]
    assert "🟡 " in ov["status_ribbon"]
    assert "❓ " in ov["status_ribbon"]
    for agent in ov["agents"]:
        assert agent["type"] in {
            "workflow",
            "interactive-terminal",
            "headless-harness",
            "interactive-gui",
        }
        assert agent["llm"] in {"cloud", "local", None}
        assert "source" in agent and "created_at" in agent
