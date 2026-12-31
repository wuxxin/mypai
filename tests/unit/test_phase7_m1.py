"""Unit and regression tests for Phase 7 M1 (session attribution, TTY escalation, RPC approval select, output_schema)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.requests import Request

import mypai.gateway.overview as ui_mod
import mypai.rpc.process as rpc_process_mod
from mypai.cli.omp_call import OmpCallOptions, _resolve_workflow_prompt, parse_args
from mypai.gateway.api import _resolve_session_meta
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.chat import PrincipalChatController
from mypai.gateway.config import (
    DecisionJudgeConfig,
    DecisionPolicyRule,
    DecisionsConfig,
    GatewayConfig,
    NamedSessionConfig,
    PresenceConfig,
    load_gateway_file,
)
from mypai.gateway.decisions import DecisionEngine, DecisionRequest
from mypai.gateway.presence import PrincipalPresenceState
from mypai.mcp.unified import UnifiedGatewayClient
from mypai.rpc.process import (
    RPC_SHUTDOWN_DEADLINE_S,
    OmpRpcProcess,
    OmpRpcTransport,
    extract_session_id_from_file,
    is_rpc_approval_select,
    pick_approval_select_option,
    read_omp_session_titles,
)
from tests.unit.gateway_stubs import StubChatController, StubWorkflowTrigger

REPO_ROOT = Path(__file__).resolve().parents[2]


def _make_request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/v1/notifications",
        "headers": headers or [],
    }
    return Request(scope)


class _DummyChannel:
    name = "signal"
    sse_connected = True

    async def send_message(self, text: str, **_kwargs: Any) -> OutboundResult:
        return OutboundResult(channel="signal", sent_ts=1700000000000)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        return None

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(self, question: str, options: list[str], **_kwargs: Any) -> OutboundResult:
        return OutboundResult(channel="signal", sent_ts=1700000000001)

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True


# ---------------------------------------------------------------------------
# 1. src/mypai/rpc/process.py
# ---------------------------------------------------------------------------


def test_is_rpc_approval_select() -> None:
    assert is_rpc_approval_select(
        {"type": "extension_ui_request", "method": "select", "approval": True}
    )
    assert not is_rpc_approval_select(
        {"type": "extension_ui_request", "method": "select", "approval": False}
    )
    assert not is_rpc_approval_select({"type": "extension_ui_request", "method": "select"})
    assert not is_rpc_approval_select(
        {"type": "extension_ui_request", "method": "form", "approval": True}
    )
    assert not is_rpc_approval_select(
        {"type": "prompt_result", "method": "select", "approval": True}
    )


def test_pick_approval_select_option() -> None:
    opts = ["Allow always", "Allow once", "Deny"]
    assert pick_approval_select_option(opts, approved=True) == "Allow once"
    assert pick_approval_select_option(opts, approved=False) == "Deny"

    dict_opts = [
        {"label": "Reject tool", "value": "deny"},
        {"label": "Approve once", "value": "once"},
    ]
    assert pick_approval_select_option(dict_opts, approved=True) == "Approve once"
    assert pick_approval_select_option(dict_opts, approved=False) == "Reject tool"

    assert pick_approval_select_option([], approved=True) is None
    assert pick_approval_select_option([], approved=False) is None


def test_extract_session_id_from_file() -> None:
    sid = "550e8400-e29b-41d4-a716-446655440000"
    assert extract_session_id_from_file(f"/tmp/sessions/2026-12-15_{sid}.jsonl") == sid
    assert extract_session_id_from_file(Path(f"{sid}.jsonl")) == sid
    assert extract_session_id_from_file("/tmp/sessions/plain-session.jsonl") is None
    assert extract_session_id_from_file("") is None
    assert extract_session_id_from_file(None) is None


def test_read_omp_session_titles_readonly_and_missing_invalid(tmp_path: Path) -> None:
    db_path = tmp_path / "history.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE session_titles (session_id TEXT PRIMARY KEY, title TEXT)")
        conn.execute(
            "INSERT INTO session_titles (session_id, title) VALUES (?, ?)",
            ("sid-1", "Phase 7 Architecture"),
        )
        conn.execute(
            "INSERT INTO session_titles (session_id, title) VALUES (?, ?)",
            ("sid-2", "  "),
        )
        conn.commit()
    finally:
        conn.close()

    assert read_omp_session_titles(db_path) == {"sid-1": "Phase 7 Architecture"}

    missing = tmp_path / "does-not-exist.db"
    assert read_omp_session_titles(missing) == {}
    assert not missing.exists()

    corrupt = tmp_path / "corrupt.db"
    corrupt.write_text("not sqlite bytes", encoding="utf-8")
    assert read_omp_session_titles(corrupt) == {}

    wrong_schema = tmp_path / "wrong_schema.db"
    conn2 = sqlite3.connect(str(wrong_schema))
    conn2.execute("CREATE TABLE other (k TEXT)")
    conn2.commit()
    conn2.close()
    assert read_omp_session_titles(wrong_schema) == {}


def test_omp_rpc_process_handle_frame_set_title_and_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMP_AGENT_DIR", str(tmp_path))
    spec = NamedSessionConfig(name="principal-chat", kind="chat")
    proc = OmpRpcProcess(spec)
    proc.session_id = "sid-set-title"

    proc._handle_frame(
        {
            "type": "extension_ui_request",
            "id": "ui-1",
            "method": "setTitle",
            "title": "  Gateway Review Session  ",
        }
    )
    assert proc.session_title == "Gateway Review Session"
    st = proc.status()
    assert st["session_id"] == "sid-set-title"
    assert st["session_title"] == "Gateway Review Session"


@pytest.mark.asyncio
async def test_omp_rpc_transport_shutdown_eof_bounds_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeStdin:
        def __init__(self) -> None:
            self.closed = False

        def is_closing(self) -> bool:
            return self.closed

        def close(self) -> None:
            self.closed = True

    class _FakeProc:
        def __init__(self) -> None:
            self.returncode: int | None = None
            self.stdin = _FakeStdin()
            self.terminated = False
            self.killed = False

        async def wait(self) -> int:
            return 0 if self.returncode is None else self.returncode

        def terminate(self) -> None:
            self.terminated = True
            self.returncode = -15

        def kill(self) -> None:
            self.killed = True
            self.returncode = -9

    transport = OmpRpcTransport(name="test-rpc")
    fake_proc = _FakeProc()
    transport._proc = cast(Any, fake_proc)

    recorded_timeouts: list[float] = []

    async def _fake_wait_for(aw: Any, *, timeout: float) -> Any:
        recorded_timeouts.append(timeout)
        if len(recorded_timeouts) == 1:
            # Close the passed coroutine cleanly before simulating EOF timeout.
            if asyncio.iscoroutine(aw):
                aw.close()
            raise TimeoutError
        return await aw

    monkeypatch.setattr(rpc_process_mod.asyncio, "wait_for", _fake_wait_for)

    rc = await transport.shutdown_eof(eof_timeout=60.0, term_timeout=40.0)
    assert rc == -15
    assert fake_proc.stdin.closed is True
    assert fake_proc.terminated is True
    assert fake_proc.killed is False
    assert len(recorded_timeouts) == 2
    assert sum(recorded_timeouts) <= RPC_SHUTDOWN_DEADLINE_S + 1e-6
    assert recorded_timeouts[0] == pytest.approx(15.0)
    assert recorded_timeouts[1] == pytest.approx(10.0)


# ---------------------------------------------------------------------------
# 2. src/mypai/gateway/chat.py
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_chat_dispatch_extension_ui_approval_select_approved_and_denied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "principal-chat.md").write_text("Test prompt", encoding="utf-8")
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(prompts_dir))

    spec = NamedSessionConfig(name="principal-chat", kind="chat")
    ctl = PrincipalChatController(
        GatewayConfig(),
        db=None,
        channel=cast(Any, _DummyChannel()),
        session_config=spec,
    )
    ctl._rpc.session_id = "sid-chat-1"
    ctl._rpc.session_title = "Signal Chat"

    sent_frames: list[dict[str, Any]] = []

    async def _fake_send_rpc(payload: dict[str, Any]) -> None:
        sent_frames.append(payload)

    ctl._rpc.send_rpc = _fake_send_rpc  # type: ignore[method-assign]

    routed_calls: list[dict[str, Any]] = []
    decisions = iter(["approved", "denied"])

    class _FakeRouting:
        async def route_approval(self, **kwargs: Any) -> dict[str, Any]:
            routed_calls.append(kwargs)
            return {"id": f"AP-{len(routed_calls)}", "status": next(decisions)}

    ctl.set_routing_engine(cast(Any, _FakeRouting()))

    ctl._dispatch_extension_ui_request(
        {
            "type": "extension_ui_request",
            "id": "ui-ap-1",
            "method": "select",
            "approval": True,
            "title": "Run git status?",
            "options": ["Allow once", "Allow always", "Deny"],
            "timeout": 30_000,
        }
    )
    ctl._dispatch_extension_ui_request(
        {
            "type": "extension_ui_request",
            "id": "ui-ap-2",
            "method": "select",
            "approval": True,
            "title": "Delete branch?",
            "options": ["Allow once", "Deny"],
        }
    )
    await asyncio.sleep(0.05)

    assert len(routed_calls) == 2
    assert routed_calls[0]["session_id"] == "sid-chat-1"
    assert routed_calls[0]["session_title"] == "Signal Chat"
    assert routed_calls[0]["ttl_seconds"] == 30
    assert sent_frames == [
        {"type": "extension_ui_response", "id": "ui-ap-1", "value": "Allow once"},
        {"type": "extension_ui_response", "id": "ui-ap-2", "value": "Deny"},
    ]


@pytest.mark.asyncio
async def test_chat_dispatch_extension_ui_search_select_cancels_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prompts_dir = tmp_path / "prompts"
    prompts_dir.mkdir()
    (prompts_dir / "principal-chat.md").write_text("Test prompt", encoding="utf-8")
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(prompts_dir))

    spec = NamedSessionConfig(name="principal-chat", kind="chat")
    ctl = PrincipalChatController(
        GatewayConfig(),
        db=None,
        channel=cast(Any, _DummyChannel()),
        session_config=spec,
    )

    sent_frames: list[dict[str, Any]] = []

    async def _fake_send_rpc(payload: dict[str, Any]) -> None:
        sent_frames.append(payload)

    ctl._rpc.send_rpc = _fake_send_rpc  # type: ignore[method-assign]

    ctl._dispatch_extension_ui_request(
        {
            "type": "extension_ui_request",
            "id": "ui-search-1",
            "method": "searchSelect",
            "title": "Pick file",
        }
    )
    await asyncio.sleep(0.02)

    assert sent_frames == [
        {"type": "extension_ui_response", "id": "ui-search-1", "cancelled": True}
    ]


# ---------------------------------------------------------------------------
# 3. src/mypai/gateway/routing.py & config.py
# ---------------------------------------------------------------------------


def test_gateway_yml_loads_decision_engine_judges() -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert file_cfg.decisions.enabled is True
    policy_judge = file_cfg.decisions.judges["policy-judge"]
    assert policy_judge.runner == "tool_agent"
    assert "--tools" in policy_judge.command
    assert "read,grep,glob" in policy_judge.command
    review_judge = file_cfg.decisions.judges["review-judge"]
    assert review_judge.runner == "direct_llm"
    assert review_judge.model == "chat"


@pytest.mark.asyncio
async def test_decision_engine_tool_agent_runner_invokes_prompt_and_parses_verdict(
    tmp_path: Path,
) -> None:
    prompt_file = tmp_path / "policy-judge.md"
    prompt_file.write_text("Return JSON verdict.", encoding="utf-8")

    cfg = GatewayConfig()
    cfg.decisions = DecisionsConfig(
        enabled=True,
        judges={
            "policy-judge": DecisionJudgeConfig(
                runner="tool_agent",
                command=["omp-call", "--local", "--ephemeral"],
                prompt_file=prompt_file,
                cwd=tmp_path,
                extra_args=["--no-lsp"],
                timeout_seconds=12.0,
            )
        },
        policies=[
            DecisionPolicyRule(
                kind="approval",
                source="session:lifeos-ops",
                risk_levels=["low", "normal"],
                mode="delegate",
                judge="policy-judge",
            )
        ],
    )

    seen_cmds: list[tuple[list[str], float]] = []

    async def _fake_runner(cmd: list[str], timeout: float) -> str:
        seen_cmds.append((cmd, timeout))
        return json.dumps({"decision": "approve", "confidence": "high", "reason": "ok"})

    engine = DecisionEngine(cfg, tool_runner=_fake_runner)
    evaluation = await engine.evaluate(
        DecisionRequest(
            kind="approval",
            source="session:lifeos-ops",
            origin_type="session",
            risk_level="normal",
            title="Check request",
            summary="Safe read",
        )
    )
    assert evaluation.auto_resolved is True
    assert evaluation.verdict is not None
    assert evaluation.verdict.decision == "approve"
    assert len(seen_cmds) == 1
    cmd, timeout = seen_cmds[0]
    assert timeout == 12.0
    assert cmd[0] == "omp-call"
    assert "-p" in cmd


# ---------------------------------------------------------------------------
# 4. src/mypai/gateway/api.py, ui.py, mcp/principal.py
# ---------------------------------------------------------------------------


def test_resolve_session_meta_precedence_and_normalization() -> None:
    req = _make_request(
        headers=[
            (b"x-mypai-session-id", b"hdr-sid"),
            (b"x-mypai-session-title", b"Header   Title"),
            (b"x-mypai-session-name", b"hdr-session"),
        ]
    )

    # Body fields win over headers
    sid, title, name = _resolve_session_meta(
        req,
        session_id=" body-sid ",
        session_title="  Body\n  Title  ",
        session_name="  worker-1  ",
    )
    assert sid == "body-sid"
    assert title == "Body Title"
    assert name == "worker-1"

    # Falls back to headers when body fields are None
    sid2, title2, name2 = _resolve_session_meta(
        req,
        session_id=None,
        session_title=None,
        session_name=None,
    )
    assert sid2 == "hdr-sid"
    assert title2 == "Header Title"
    assert name2 == "hdr-session"

    # Truncates to 128 / 200 / 128 chars
    empty_req = _make_request()
    sid4, title4, name4 = _resolve_session_meta(
        empty_req,
        session_id="x" * 200,
        session_title="y" * 250,
        session_name="z" * 200,
    )
    assert sid4 is not None and len(sid4) == 128
    assert title4 is not None and len(title4) == 200
    assert name4 is not None and len(name4) == 128


@pytest.mark.asyncio
async def test_principal_gateway_client_sends_session_attribution_explicit_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: list[tuple[str, str | None, str | None, dict[str, Any]]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        seen.append(
            (
                req.url.path,
                req.headers.get("x-mypai-session-id"),
                req.headers.get("x-mypai-session-title"),
                body,
            )
        )
        return httpx.Response(200, json={"ok": True, "id": "R-1", "status": "approved"})

    client = UnifiedGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-123",
        transport=httpx.MockTransport(_handler),
    )

    # 1. Env var fallback
    monkeypatch.setenv("MYPAI_SESSION_ID", "env-sid-1")
    monkeypatch.setenv("MYPAI_SESSION_TITLE", "Env   Session Title")
    await client.inform(body="Hello")
    await client.ask_question(question="Continue?", options=["Yes", "No"])

    # 2. Explicit args override env vars
    await client.request_approval(
        title="Deploy",
        summary="Run deploy",
        session_id="explicit-sid-2",
        session_title="Explicit Approval Title",
    )

    assert len(seen) == 3
    assert seen[0][0] == "/v1/informs"
    assert seen[0][1:3] == ("env-sid-1", "Env Session Title")
    assert seen[0][3]["session_id"] == "env-sid-1"
    assert seen[0][3]["session_title"] == "Env Session Title"

    assert seen[1][0] == "/v1/asks"
    assert seen[1][1:3] == ("env-sid-1", "Env Session Title")
    assert seen[1][3]["session_id"] == "env-sid-1"
    assert seen[1][3]["session_title"] == "Env Session Title"

    assert seen[2][0] == "/v1/approvals"
    assert seen[2][1:3] == ("explicit-sid-2", "Explicit Approval Title")
    assert seen[2][3]["session_id"] == "explicit-sid-2"
    assert seen[2][3]["session_title"] == "Explicit Approval Title"


@pytest.mark.asyncio
async def test_build_overview_session_attribution_mesh_dagu_requests_and_events(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Populate temporary history.db so read_omp_session_titles() enriches mesh peers
    db_path = tmp_path / "history.db"
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("CREATE TABLE session_titles (session_id TEXT PRIMARY KEY, title TEXT)")
        conn.execute(
            "INSERT INTO session_titles (session_id, title) VALUES (?, ?)",
            ("550e8400-e29b-41d4-a716-446655440000", "History DB Mesh Title"),
        )
        conn.commit()
    finally:
        conn.close()
    monkeypatch.setenv("OMP_AGENT_DIR", str(tmp_path))

    async def _fake_probe_http(_client: Any, _url: str, *, auth: Any = None) -> dict[str, Any]:
        return {"ok": True, "status_code": 200, "latency_ms": 2, "body": {"data": ["m1"]}}

    async def _fake_read_mesh(_cfg: GatewayConfig) -> list[dict[str, Any]]:
        return [
            {
                "pid": 4242,
                "title": "pid:4242",
                "state": {
                    "status": "working",
                    "sessionFile": "/tmp/sessions/2026-12-15_550e8400-e29b-41d4-a716-446655440000.jsonl",
                    "cwd": "/repo",
                    "createdAt": 1700000000,
                },
            }
        ]

    monkeypatch.setattr(ui_mod, "_probe_http", _fake_probe_http)
    monkeypatch.setattr(ui_mod, "_read_omp_mesh_peers", _fake_read_mesh)

    now = datetime.now(timezone.utc)

    class _FakeDb:
        async def ping(self) -> bool:
            return True

        async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
            return [
                {
                    "id": 7,
                    "event_kind": "approval_requested",
                    "source": "principal-chat",
                    "channel": "desktop",
                    "summary": "Requested approval",
                    "caller_type": "headless-harness",
                    "llm": "local",
                    "session_id": "sid-named-1",
                    "session_title": "Named Chat Title",
                    "created_at": now,
                }
            ]

        async def list_open_conversation_seeds(self, *, limit: int = 50) -> list[dict[str, Any]]:
            return []

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": "AP-99",
                    "status": "pending",
                    "risk": "normal",
                    "source": "principal-chat",
                    "title": "Run tests",
                    "session_id": "sid-named-1",
                    "session_title": "Named Chat Title",
                    "routing_target": "desktop",
                    "created_at": "2026-12-15T12:00:00Z",
                }
            ]

    class _FakeAsks:
        async def list_open_asks(self) -> list[dict[str, Any]]:
            return [
                {
                    "id": "AK-88",
                    "kind": "ask",
                    "status": "pending",
                    "source": "omp",
                    "question": "Which env?",
                    "session_id": "550e8400-e29b-41d4-a716-446655440000",
                    "session_title": "History DB Mesh Title",
                    "routing_target": "desktop",
                    "created_at": "2026-12-15T12:01:00Z",
                }
            ]

    class _FakeSessions:
        def status(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "principal-chat",
                    "kind": "chat",
                    "state": "active",
                    "busy": True,
                    "pid": 1111,
                    "cwd": "/lifeos",
                    "session_id": "sid-named-1",
                    "session_title": "Named Chat Title",
                    "started_at": "2026-12-15T11:55:00Z",
                }
            ]

        def telemetry(self, *, limit: int = 25) -> list[dict[str, Any]]:
            return []

    class _FakeWorkflows(StubWorkflowTrigger):
        async def active_runs(self) -> list[dict[str, Any]]:
            return [
                {
                    "name": "daily-digest",
                    "dagRunId": "abcdef12-3456-7890",
                    "status": "running",
                    "workerId": "local-worker",
                    "startedAt": "2026-12-15T12:02:00Z",
                }
            ]

    async def _fake_agy_probe() -> dict[str, Any]:
        return {"ok": True, "skipped": False, "latency_ms": 1, "detail": "stub"}

    overview = await ui_mod.build_overview(
        config=GatewayConfig(),
        db=cast(Any, _FakeDb()),
        channel=cast(Any, _DummyChannel()),
        approvals=cast(Any, _FakeApprovals()),
        asks=cast(Any, _FakeAsks()),
        chat=StubChatController(),
        sessions=cast(Any, _FakeSessions()),
        presence=PrincipalPresenceState(PresenceConfig()),
        routing=None,
        workflows=_FakeWorkflows(),
        started_at=now,
        probe_external=True,
        agy_probe_fn=_fake_agy_probe,
    )

    agents_by_id = {a["id"]: a for a in overview["agents"]}
    assert agents_by_id["session:principal-chat"]["session_id"] == "sid-named-1"
    assert agents_by_id["session:principal-chat"]["session_title"] == "Named Chat Title"

    mesh_agent = agents_by_id["pid:4242"]
    assert mesh_agent["session_id"] == "550e8400-e29b-41d4-a716-446655440000"
    assert mesh_agent["session_title"] == "History DB Mesh Title"
    assert mesh_agent["title"] == "History DB Mesh Title"

    dagu_agent = agents_by_id["dagu:daily-digest/abcdef12"]
    assert dagu_agent["session_id"] == "dagu:daily-digest:abcdef12-3456-7890"
    assert dagu_agent["session_title"] == "daily-digest"
    assert dagu_agent["type"] == "workflow"

    req_by_id = {r["id"]: r for r in overview["open_requests"]}
    assert req_by_id["AP-99"]["session_id"] == "sid-named-1"
    assert req_by_id["AP-99"]["session_title"] == "Named Chat Title"
    assert req_by_id["AK-88"]["session_id"] == "550e8400-e29b-41d4-a716-446655440000"
    assert req_by_id["AK-88"]["session_title"] == "History DB Mesh Title"

    assert len(overview["events"]) == 1
    assert overview["events"][0]["session_id"] == "sid-named-1"
    assert overview["events"][0]["session_title"] == "Named Chat Title"


# ---------------------------------------------------------------------------
# 5. src/mypai/cli/omp_call.py
# ---------------------------------------------------------------------------


def test_resolve_workflow_prompt_preserves_output_schema_flag() -> None:
    schema_json = (
        '{"type":"object","properties":{"decision":{"type":"string"}},"required":["decision"]}'
    )
    opts: OmpCallOptions = parse_args(
        [
            "--local",
            "--workflow",
            "--output-schema",
            schema_json,
            "--no-lsp",
            "Evaluate this action",
        ]
    )
    prompt, flags = _resolve_workflow_prompt(opts)
    assert prompt == "Evaluate this action"
    assert flags == ["--output-schema", schema_json, "--no-lsp"]
