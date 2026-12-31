"""Unit tests for presence, routing engine, DecisionEngine delegation, and WebUI auth."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import (
    DecisionJudgeConfig,
    DecisionPolicyRule,
    DecisionsConfig,
    GatewayConfig,
    NamedSessionConfig,
    PresenceConfig,
    RoutingConfig,
    SilentHoursConfig,
)
from mypai.gateway.decisions import parse_decision_verdict
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import (
    DesktopBridgeClient,
    PrincipalRoutingEngine,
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

    async def list_turn_telemetry(self, *, limit: int = 50, **_kwargs: Any) -> list[dict[str, Any]]:
        return [
            {
                "call_id": "CL-019b0000-0000-7000-8000-000000000007",
                "source": "session:principal-chat",
                "caller_type": "session",
                "client_id": "lifeos",
                "lane": "local",
                "runner": "omp",
                "status": "done",
                "duration_ms": 3200,
                "metadata": {"ttft_ms": 1850, "turn_id": 7},
                "started_at": "2026-12-07T18:01:00Z",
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

    # Desktop offline: day -> messenger; night -> quiet attention_queue; urgent/high-risk -> messenger (bypass)
    assert pres.resolve_inform_target(urgency="normal", now=day) == (
        "messenger",
        "sticky_messenger",
    )
    assert pres.resolve_inform_target(now=day) == ("attention_queue", "low_urgency_quiet")
    assert pres.resolve_interactive_target(now=day) == "messenger"
    assert pres.resolve_inform_target(urgency="normal", now=night) == (
        "attention_queue",
        "silent_hours_deferred",
    )
    assert pres.resolve_interactive_target(now=night) == "attention_queue"
    assert pres.resolve_interactive_target(high_risk=True, now=night) == "messenger"

    # Desktop becomes active -> AFK-to-active returns True and flips target to desktop; high-risk -> cc_both
    flipped = pres.update_desktop_state(active=True, idle_ms=5000, now=day)
    assert flipped is True
    assert pres.resolve_inform_target(urgency="normal", now=day) == ("desktop", "desktop_present")
    assert pres.resolve_interactive_target(now=day) == "desktop"
    assert pres.resolve_interactive_target(high_risk=True, now=day) == "cc_both"

    # Real messenger interaction engages sticky_messenger during non-silent hours
    later = datetime(2026, 12, 7, 14, 5, tzinfo=timezone.utc)
    pres.record_messenger_input(now=later)
    assert pres.preferred_channel(now=later) == "messenger"
    assert pres.resolve_interactive_target(now=later) == "messenger"

    # Manual DND routes normal items quietly to attention_queue (no parked status)
    pres.set_manual_dnd(True, duration_seconds=600, now=later)
    assert pres.resolve_inform_target(urgency="normal", now=later) == (
        "attention_queue",
        "dnd_deferred",
    )
    assert pres.resolve_interactive_target(now=later) == "attention_queue"
    assert pres.resolve_interactive_target(high_risk=True, now=later) == "cc_both"


def test_parse_decision_verdict_strict_and_ask_rule_bar() -> None:
    v_ok = parse_decision_verdict(
        '{"decision": "approve", "confidence": "high", "reason": "Reversible local lint run", "cited_rule": "workspace.lint"}'
    )
    assert v_ok.decision == "approve"
    assert v_ok.confidence == "high"

    # Non-JSON fails closed to escalate_human
    v_bad = parse_decision_verdict("Sure, go ahead!")
    assert v_bad.decision == "escalate_human"
    assert v_bad.confidence == "low"

    # Stricter rule/TELOS-cited bar for `ask`: approving without cited_rule downgrades!
    v_ask_uncited = parse_decision_verdict(
        '{"decision": "approve", "confidence": "high", "reason": "Looks fine", "answer": "Option A"}',
        is_ask=True,
    )
    assert v_ask_uncited.decision == "escalate_human"

    v_ask_cited = parse_decision_verdict(
        '{"decision": "approve", "confidence": "high", "reason": "Matches preference", "cited_rule": "USER/TELOS/PREFS.md#style", "answer": "Option A"}',
        is_ask=True,
    )
    assert v_ask_cited.decision == "approve"
    assert v_ask_cited.answer == "Option A"
    assert v_ask_cited.cited_rule == "USER/TELOS/PREFS.md#style"


@pytest.mark.asyncio
async def test_routing_engine_delegation_high_risk_and_timeout_failsafe(tmp_path: Path) -> None:
    prompt_file = tmp_path / "policy-judge.md"
    prompt_file.write_text("# policy-judge test prompt\n", encoding="utf-8")
    decisions_cfg = DecisionsConfig(
        enabled=True,
        judges={
            "policy-judge": DecisionJudgeConfig(
                runner="tool_agent",
                command=["omp-call", "--local", "--ephemeral", "--tools", "read,grep,glob"],
                cwd=tmp_path,
                timeout_seconds=1.0,
                prompt_file=prompt_file,
            )
        },
        policies=[
            DecisionPolicyRule(kind="*", risk_levels=["high"], mode="human_only"),
            DecisionPolicyRule(
                kind="approval",
                source="session:lifeos-ops",
                risk_levels=["low", "normal"],
                mode="delegate",
                judge="policy-judge",
                require_high_confidence=True,
            ),
        ],
    )
    cfg = GatewayConfig(
        token_admin="tok",
        routing=RoutingConfig(controller_sla_seconds=1.0),
        decisions=decisions_cfg,
    )
    ch = _MemChannel()
    approvals = _FakeApprovals()
    desktop = _FakeDesktopBridge()
    pres = PrincipalPresenceState(cfg.presence)
    pres.update_desktop_state(active=True, idle_ms=1000)

    calls: list[list[str]] = []

    async def _approve_runner(cmd: list[str], _sla: float) -> str:
        calls.append(cmd)
        return json.dumps({"decision": "approve", "confidence": "high", "reason": "ok"})

    # 1. HIGH-RISK NEVER delegates -> CC BOTH (desktop CRITICAL + Signal)
    engine = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        desktop_bridge=desktop,
        tool_runner=_approve_runner,
    )
    ap_high = await engine.route_approval(
        source="session:lifeos-ops", title="Force push", summary="git push -f", risk="high"
    )
    assert ap_high["status"] == "pending"
    assert ap_high["routing_target"] == "cc_both"
    assert len(calls) == 0
    assert len(desktop.notifications) == 1
    assert desktop.notifications[0]["critical"] is True

    # 2. Normal-risk matching session:lifeos-ops auto-approves on valid high-confidence JSON verdict
    ap_norm = await engine.route_approval(
        source="session:lifeos-ops", title="Run ruff", summary="ruff check", risk="normal"
    )
    assert ap_norm["status"] == "approved"
    assert ap_norm["resolved_by"] == "decision:policy-judge"
    assert len(calls) == 1

    # 3. Judge revise/deny denies AND informs principal on active desktop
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

    async def _deny_runner(_cmd: list[str], _sla: float) -> str:
        return json.dumps(
            {"decision": "revise", "confidence": "high", "reason": "Use --check only"}
        )

    engine_deny = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        informs=informs,
        desktop_bridge=desktop,
        tool_runner=_deny_runner,
    )
    ap_denied = await engine_deny.route_approval(
        source="session:lifeos-ops", title="Format repo", summary="ruff format", risk="normal"
    )
    assert ap_denied["status"] == "denied"
    assert "revise" in (ap_denied.get("note") or "")
    assert any("Judge denied" in n["title"] for n in desktop.notifications)

    # 4. Judge timeout fails closed to interactive escalation (never fail-open)
    seen_sla: list[float] = []

    async def _slow_runner(_cmd: list[str], sla: float) -> str:
        seen_sla.append(sla)
        raise TimeoutError(f"simulated judge timeout after {sla}s")

    engine_slow = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        desktop_bridge=desktop,
        tool_runner=_slow_runner,
    )
    ap_esc = await engine_slow.route_approval(
        source="session:lifeos-ops", title="Slow review", summary="check", risk="normal"
    )
    assert seen_sla == [1.0]
    assert ap_esc["status"] == "pending"

    # 5. Manual DND keeps approval + ask pending quietly in Attention Queue (no parked state)
    pres.set_manual_dnd(True)
    ap_quiet = await engine.route_approval(
        source="api", title="Night task", summary="deploy?", risk="normal"
    )
    assert ap_quiet["status"] == "pending"
    assert ap_quiet["routing_target"] == "attention_queue"

    ask_quiet = await engine.route_ask(
        source="api", question="Choose tier?", options=["Fast", "Thorough"]
    )
    assert ask_quiet["status"] == "pending"
    assert ask_quiet["routing_target"] == "attention_queue"


def test_control_plane_ui_and_overview_auth() -> None:
    cfg = GatewayConfig(token_admin="secret-bearer", ui_password="ui-secret-password")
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
    # The Sessions tab binds canonical DB telemetry & idle countdown.
    assert body["agents"][0]["idle_remaining_s"] == 1234.5
    assert body["telemetry"][0]["call_id"] == "CL-019b0000-0000-7000-8000-000000000007"
    assert body["telemetry"][0]["duration_ms"] == 3200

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

    # Authenticated /ui/session returns CSRF token with Cache-Control: no-store
    r_sess = client.get("/ui/session")
    assert r_sess.status_code == 200
    assert r_sess.json()["csrf_token"]
    assert r_sess.headers.get("cache-control") == "no-store"

    # Path traversal and raw HTML shell reads on /ui/assets/* must be rejected
    assert client.get("/ui/assets/../index.html").status_code == 404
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


def test_retired_park_and_unpark_endpoints_return_404() -> None:
    cfg = GatewayConfig(token_admin="secret-bearer")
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
    assert r1.status_code == 202
    id1 = r1.json()["id"]
    notifs = [c for c in desktop_calls if c.get("request_id") == id1]
    assert len(notifs) == 1
    assert any(aid == f"details:{id1}" for aid, _ in notifs[0]["actions"])
    assert not any(aid.startswith("park:") for aid, _ in notifs[0]["actions"])
    assert notifs[0]["dialog"]["kind"] == "approval"
    assert notifs[0]["dialog"]["summary"] == "Body 1"

    # Retired park/unpark endpoints return 404
    assert client.post("/v1/park", headers=hdrs, json={"request_id": id1}).status_code == 404
    assert client.post("/v1/unpark", headers=hdrs).status_code == 404


@pytest.mark.asyncio
async def test_stateless_oneshot_policy_judge_and_sla_failsafe(tmp_path: Path) -> None:
    """DecisionEngine tool_agent policy-judge runs one-shot omp-call with fail-closed SLA."""
    preamble = tmp_path / "policy-judge.md"
    preamble.write_text("# policy-judge rules\n", encoding="utf-8")

    decisions_cfg = DecisionsConfig(
        enabled=True,
        judges={
            "policy-judge": DecisionJudgeConfig(
                runner="tool_agent",
                command=[
                    "omp-call",
                    "--local",
                    "--lifeos",
                    "--ephemeral",
                    "--silent",
                    "--tools",
                    "read,grep,glob",
                ],
                prompt_file=preamble,
                cwd=tmp_path,
                timeout_seconds=1.0,
            )
        },
        policies=[
            DecisionPolicyRule(
                kind="approval",
                source="session:lifeos-ops",
                risk_levels=["low", "normal"],
                mode="delegate",
                judge="policy-judge",
                require_high_confidence=True,
            ),
            DecisionPolicyRule(
                kind="ask",
                source="session:lifeos-ops",
                risk_levels=["low", "normal"],
                mode="delegate",
                judge="policy-judge",
                require_high_confidence=True,
                require_cited_rule_for_ask=True,
            ),
        ],
    )
    cfg = GatewayConfig(
        token_admin="tok",
        routing=RoutingConfig(controller_sla_seconds=1.0),
        decisions=decisions_cfg,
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
                    "confidence": "high",
                    "reason": "Low-risk local read/edit allowed by policy",
                    "cited_rule": "USER/TELOS/rules.md#local-safe",
                    "answer": "Proceed with Option A",
                }
            )
        if mode_state["behavior"] == "timeout":
            assert sla == 1.0
            raise TimeoutError(f"simulated policy-judge SLA timeout after {sla}s")
        return "not-json"

    routing = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, ch),
        cast(Any, approvals),
        None,
        pres,
        tool_runner=fake_runner,
    )

    # Unmatched source stays human_only (metadata.approver is never trusted)
    ap_untrusted = await routing.route_approval(
        source="untrusted",
        title="Run unit tests",
        summary="pytest -q",
        risk="normal",
        mode="async",
        metadata={"approver": "policy-judge"},
    )
    assert ap_untrusted["status"] == "pending"
    assert len(invocations) == 0

    # 1. Non-high-risk approval from session:lifeos-ops -> auto-approved by policy-judge
    ap = await routing.route_approval(
        source="lifeos-ops",
        title="Run unit tests",
        summary="pytest -q",
        risk="normal",
        mode="async",
        metadata={"session": "lifeos-ops"},
    )
    assert ap["status"] == "approved"
    assert ap["resolved_by"] == "decision:policy-judge"
    assert len(invocations) == 1
    assert "--ephemeral" in invocations[0]
    assert "--append-prompt-file" in invocations[0]
    assert str(preamble) in invocations[0]

    # 2. Ask with explicit cited_rule + answer -> resolved by policy-judge
    ask_res = await routing.route_ask(
        source="session:lifeos-ops",
        question="Which option?",
        options=["Option A", "Option B"],
        mode="async",
    )
    assert ask_res["status"] == "answered"
    assert ask_res["answer"] == "Proceed with Option A"
    assert ask_res["cited_rule"] == "USER/TELOS/rules.md#local-safe"

    # 3. Timeout -> fail-closed escalation to principal (pending on Signal)
    mode_state["behavior"] = "timeout"
    ap_timeout = await routing.route_approval(
        source="session:lifeos-ops",
        title="Slow check",
        summary="times out",
        risk="normal",
        mode="async",
    )
    assert ap_timeout["status"] == "pending"


def test_neutral_gateway_routes_a2ui_hook_and_status_ribbon() -> None:
    """Verify /v1/{informs,asks}, retired /v1/{notifications,deferred,conversations,notify,polls}, and ribbon."""
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.informs import InformService
    from mypai.gateway.overview import format_status_ribbon

    cfg = GatewayConfig(token_admin="secret-bearer")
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
    assert "informs" in ov and "asks" in ov and "parked_asks" not in ov
    assert "mobile_presence" in ov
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
