"""Contract tests for principal-mcp (exact 15 tools: Human I/O, Work Board, admin Host Ops) and bin/principal-*."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.mcp.principal import PrincipalGatewayClient, build_server


def _tool_data(result: Any) -> dict[str, Any]:
    if getattr(result, "structured_content", None) is not None:
        return dict(result.structured_content)
    return dict(json.loads(result.content[0].text))


@pytest.mark.asyncio
async def test_principal_mcp_tools_contract() -> None:
    seen: list[tuple[str, str, dict[str, Any] | None, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else None
        seen.append((req.method, req.url.path, body, req.headers.get("authorization")))
        if req.url.path == "/health":
            return httpx.Response(200, json={"ok": True, "db": True})
        if req.url.path == "/v1/informs":
            return httpx.Response(
                200,
                json={"ok": True, "inform_id": "IN-01", "routing_target": "desktop"},
            )
        if req.url.path == "/v1/reactions":
            return httpx.Response(200, json={"ok": True, "emoji": "⏳", "target_ts": 999})
        if req.url.path == "/v1/approvals" and req.method == "POST":
            return httpx.Response(200, json={"id": "AP-01", "status": "approved"})
        if req.url.path == "/v1/approvals" and req.method == "GET":
            return httpx.Response(200, json={"approvals": [{"id": "AP-01", "status": "pending"}]})
        if req.url.path == "/v1/asks" and req.method == "POST":
            return httpx.Response(200, json={"id": "AK-01", "status": "answered", "answer": "Yes"})
        return httpx.Response(404)

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-123",
        transport=httpx.MockTransport(handler),
    )
    server = build_server(client)

    tools = await server.list_tools()
    tool_names = {t.name for t in tools}
    assert tool_names == {
        # Human I/O (6)
        "principal_inform",
        "principal_react",
        "principal_request_approval",
        "principal_list_approvals",
        "principal_ask_question",
        "principal_gateway_health",
        # Work Board (7)
        "board_list",
        "board_get",
        "board_create",
        "board_update",
        "board_action",
        "board_merge",
        "board_plan",
        # Host Ops (2)
        "gateway_system_upgrade",
        "gateway_system_restart",
    }
    assert len(tool_names) == 15

    assert (await client.health())["ok"] is True
    inform_res = await client.inform(
        "hello",
        title="Digest",
        fields=[["Run", "1"]],
        tier="work_complete",
        target_channel="desktop",
        conversation_seed={"topic": "Digest", "context_ref": {"a": 1}},
        idempotency_key="k1",
    )
    assert inform_res["inform_id"] == "IN-01"
    assert (await client.react("⏳", target_ts=999))["ok"] is True
    assert (
        await client.request_approval(
            title="T",
            summary="S",
            mode="wait",
            ttl_seconds=60,
            urgency="normal",
            target_channel="messenger",
            tool_call_id="tc-1",
            parent_tool_call_id="tc-0",
            plan_file_path="/tmp/omp-1/plan.md",
        )
    )["status"] == "approved"
    assert len((await client.list_approvals(status="pending"))["approvals"]) == 1
    assert (
        await client.ask_question(
            question="Proceed?",
            options=["Yes", "No"],
            urgency="normal",
            target_channel="auto",
        )
    )["id"] == "AK-01"

    for _, _, _, auth in seen:
        assert auth == "Bearer tok-123"


@pytest.mark.asyncio
async def test_principal_mcp_board_tools_canonical_routes() -> None:
    """All 7 Work Board tools hit canonical /v1/board/cards/* routes and NEVER /routing."""
    calls: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else None
        calls.append((req.method, req.url.path, dict(req.url.params), body))
        assert not req.url.path.endswith("/routing"), (
            "Deprecated /routing route must never be called"
        )
        return httpx.Response(200, json={"ok": True, "path": req.url.path})

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-board",
        transport=httpx.MockTransport(handler),
    )
    server = build_server(client)

    res_list = _tool_data(
        await server.call_tool(
            "board_list",
            {"status": "review", "privacy_scope": "non_private", "limit": 25},
        )
    )
    assert res_list["path"] == "/v1/board/cards"
    assert calls[-1][0] == "GET"
    assert calls[-1][2] == {"status": "review", "privacy_scope": "non_private", "limit": "25"}

    res_get = _tool_data(await server.call_tool("board_get", {"card_id": "WK-1"}))
    assert res_get["path"] == "/v1/board/cards/WK-1"

    res_plan = _tool_data(await server.call_tool("board_plan", {"card_id": "WK-1"}))
    assert res_plan["path"] == "/v1/board/cards/WK-1/plan"

    res_create = _tool_data(
        await server.call_tool(
            "board_create",
            {
                "title": "Fix probe",
                "description": "Add runner probe",
                "privacy_scope": "non_private",
                "status": "ideas",
                "priority": 150,
            },
        )
    )
    assert res_create["path"] == "/v1/board/cards"
    assert calls[-1][0] == "POST"
    assert calls[-1][3] is not None and calls[-1][3]["title"] == "Fix probe"

    res_update = _tool_data(
        await server.call_tool("board_update", {"card_id": "WK-1", "priority": 200})
    )
    assert res_update["path"] == "/v1/board/cards/WK-1"
    assert calls[-1][0] == "PATCH"
    assert calls[-1][3] == {"priority": 200}

    with pytest.raises(Exception, match="at least one field"):
        await server.call_tool("board_update", {"card_id": "WK-1"})

    # All 8 canonical board_action operations
    action_cases: list[tuple[dict[str, Any], str]] = [
        ({"card_id": "WK-1", "action": "promote", "priority": 50}, "/v1/board/cards/WK-1/promote"),
        ({"card_id": "WK-1", "action": "approve_plan"}, "/v1/board/cards/WK-1/approve-plan"),
        (
            {
                "card_id": "WK-1",
                "action": "request_changes",
                "feedback": "Tighten tests",
                "kind": "adjust",
            },
            "/v1/board/cards/WK-1/request-changes",
        ),
        ({"card_id": "WK-1", "action": "replan"}, "/v1/board/cards/WK-1/replan"),
        ({"card_id": "WK-1", "action": "ship"}, "/v1/board/cards/WK-1/ship"),
        (
            {"card_id": "WK-1", "action": "park", "reason": "someday", "note": "later"},
            "/v1/board/cards/WK-1/park",
        ),
        ({"card_id": "WK-1", "action": "resume"}, "/v1/board/cards/WK-1/resume"),
        (
            {
                "card_id": "WK-1",
                "action": "privacy_scope",
                "privacy_scope": "private_required",
            },
            "/v1/board/cards/WK-1/privacy-scope",
        ),
    ]
    for args, expected_path in action_cases:
        res = _tool_data(await server.call_tool("board_action", args))
        assert res["path"] == expected_path
        assert calls[-1][0] == "POST"

    # Validation guards on board_action
    with pytest.raises(Exception, match="requires non-empty feedback"):
        await server.call_tool("board_action", {"card_id": "WK-1", "action": "request_changes"})
    with pytest.raises(Exception, match="requires privacy_scope"):
        await server.call_tool("board_action", {"card_id": "WK-1", "action": "privacy_scope"})

    # board_merge
    res_merge = _tool_data(
        await server.call_tool("board_merge", {"source_id": "WK-2", "target_id": "WK-1"})
    )
    assert res_merge["path"] == "/v1/board/cards/WK-1/merge"
    assert calls[-1][0] == "POST"
    assert calls[-1][3] == {"source_id": "WK-2"}

    # Merge self and traversal guards reject before HTTP dispatch
    before = len(calls)
    with pytest.raises(Exception, match="distinct"):
        await server.call_tool("board_merge", {"source_id": "WK-1", "target_id": "WK-1"})
    with pytest.raises(Exception, match="Invalid card_id"):
        await server.call_tool("board_get", {"card_id": "../secret"})
    with pytest.raises(Exception, match="Invalid target_id"):
        await server.call_tool("board_merge", {"source_id": "WK-2", "target_id": "../WK-1"})
    assert len(calls) == before


@pytest.mark.asyncio
async def test_principal_mcp_gateway_system_ops_admin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """gateway_system_upgrade & gateway_system_restart enforce PEERS_ROLE=admin locally and send header."""
    calls: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else None
        calls.append((req.method, req.url.path, dict(req.headers), body))
        return httpx.Response(202, json={"ok": True, "approval_id": "AP-99"})

    # Non-admin roles fail closed BEFORE any HTTP request
    for non_admin in ("", "limited", "peer", "coordinator"):
        if non_admin:
            monkeypatch.setenv("PEERS_ROLE", non_admin)
        else:
            monkeypatch.delenv("PEERS_ROLE", raising=False)
        server = build_server(
            PrincipalGatewayClient(
                base_url="http://127.0.0.1:22085",
                bearer_token="tok-sys",
                transport=httpx.MockTransport(handler),
            )
        )
        with pytest.raises(Exception, match="requires PEERS_ROLE=admin"):
            await server.call_tool("gateway_system_upgrade", {"target": "mypai"})
        with pytest.raises(Exception, match="requires PEERS_ROLE=admin"):
            await server.call_tool("gateway_system_restart", {"target": "mypai-gateway.service"})
    assert calls == []

    # Admin role succeeds and sends X-MyPAI-Peers-Role: admin
    monkeypatch.setenv("PEERS_ROLE", "admin")
    monkeypatch.setenv("MYPAI_CALLER_SOURCE", "antigravity-bridge")
    admin_server = build_server(
        PrincipalGatewayClient(
            base_url="http://127.0.0.1:22085",
            bearer_token="tok-sys",
            transport=httpx.MockTransport(handler),
        )
    )
    up_res = _tool_data(await admin_server.call_tool("gateway_system_upgrade", {"target": "all"}))
    assert up_res["approval_id"] == "AP-99"
    assert calls[-1][0] == "POST"
    assert calls[-1][1] == "/v1/system/upgrade"
    assert calls[-1][2]["x-mypai-peers-role"] == "admin"
    assert calls[-1][2]["authorization"] == "Bearer tok-sys"
    assert calls[-1][3] is not None and calls[-1][3]["target"] == "all"
    assert calls[-1][3]["source"] == "antigravity-bridge"

    rs_res = _tool_data(
        await admin_server.call_tool("gateway_system_restart", {"target": "mypai-gateway.service"})
    )
    assert rs_res["approval_id"] == "AP-99"
    assert calls[-1][0] == "POST"
    assert calls[-1][1] == "/v1/system/restart"
    assert calls[-1][2]["x-mypai-peers-role"] == "admin"
    assert calls[-1][3] is not None and calls[-1][3]["unit"] == "mypai-gateway.service"


@pytest.mark.asyncio
async def test_principal_mcp_source_env_and_optional_react_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MYPAI_CALLER_SOURCE", "principal-chat")
    monkeypatch.setenv("MYPAI_PRINCIPAL_SOURCE", "legacy-should-be-ignored")
    captured: list[tuple[str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        captured.append((req.url.path, body))
        return httpx.Response(200, json={"ok": True})

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-123",
        transport=httpx.MockTransport(handler),
    )
    await client.inform("Hi from chat")
    await client.react("⏳")
    await client.request_approval(title="Check", summary="Ok?", mode="async")
    await client.ask_question(question="Which?", options=["A", "B"], mode="async")

    by_path = {path: body for path, body in captured}
    assert by_path["/v1/informs"]["source"] == "principal-chat"
    assert by_path["/v1/approvals"]["source"] == "principal-chat"
    assert by_path["/v1/asks"]["source"] == "principal-chat"
    assert by_path["/v1/reactions"] == {"emoji": "⏳"}

    # With MYPAI_CALLER_SOURCE unset, MYPAI_PRINCIPAL_SOURCE must NOT be read
    monkeypatch.delenv("MYPAI_CALLER_SOURCE", raising=False)
    captured.clear()
    await client.inform("Default source check")
    assert captured[0][1]["source"] == "principal-mcp"


def test_principal_cli_stdin_file_uniform_flags_and_source_env(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """principal-{inform,approval,ask} accept '-', -f/--file, uniform flags, and MYPAI_CALLER_SOURCE."""
    repo_root = Path(__file__).resolve().parents[2]
    captured: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    class _DummyResp:
        content = b'{"status":"approved","id":"ok"}'
        text = '{"status":"approved","id":"ok"}'

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"status": "approved", "id": "ok"}

    def _fake_post(
        url: str, *, json: dict[str, Any], headers: dict[str, str], **_kw: Any
    ) -> _DummyResp:
        captured.append((url, json, headers))
        return _DummyResp()

    def _load_cli(name: str) -> Any:
        path = repo_root / "bin" / name
        loader = importlib.machinery.SourceFileLoader(f"cli_{name.replace('-', '_')}", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    monkeypatch.setenv("MYPAI_CALLER_SOURCE", "principal-chat")
    monkeypatch.setenv("MYPAI_PRINCIPAL_SOURCE", "legacy-ignored")
    monkeypatch.setenv("MYPAI_SESSION_ID", "sid-cli-1")
    monkeypatch.setenv("MYPAI_SESSION_TITLE", "CLI Session")
    monkeypatch.setenv("MYPAI_SESSION_NAME", "principal-chat")
    monkeypatch.setattr(httpx, "post", _fake_post)

    inform_mod = _load_cli("principal-inform")
    monkeypatch.setattr("sys.stdin", io.StringIO("Checked `mypai.yml` ok"))
    assert inform_mod.main(["--tier", "work_complete", "--target-channel", "desktop", "-"]) == 0
    url, body, hdrs = captured[-1]
    assert url.endswith("/v1/informs")
    assert body["body"] == "Checked `mypai.yml` ok"
    assert body["tier"] == "work_complete"
    assert body["target_channel"] == "desktop"
    assert body["source"] == "principal-chat"
    assert body["session_id"] == "sid-cli-1"
    assert body["session_title"] == "CLI Session"
    assert body["session_name"] == "principal-chat"
    assert hdrs["X-MyPAI-Session-Name"] == "principal-chat"

    body_file = tmp_path / "msg.md"
    body_file.write_text("From file `docs/todo.md`", encoding="utf-8")
    assert (
        inform_mod.main(
            [
                "--title",
                "Report",
                "--file",
                str(body_file),
                "--field",
                "Run=42",
                "--urgency",
                "normal",
                "--voice-text",
                "Report ready",
                "--voice",
                "af_heart",
                "--ttl-seconds",
                "120",
                "--on-unread-timeout",
                "escalate_messenger",
            ]
        )
        == 0
    )
    _, body, _ = captured[-1]
    assert body["body"] == "From file `docs/todo.md`"
    assert body["fields"] == [["Run", "42"]]
    assert body["urgency"] == "normal"
    assert body["voice_text"] == "Report ready"
    assert body["voice"] == "af_heart"
    assert body["unread_timeout_seconds"] == 120
    assert body["on_unread_timeout"] == "escalate_messenger"
    assert body["source"] == "principal-chat"

    approval_mod = _load_cli("principal-approval")
    monkeypatch.setattr("sys.stdin", io.StringIO("Approve `deploy.sh`"))
    assert (
        approval_mod.main(
            [
                "--title",
                "Deploy",
                "--summary",
                "-",
                "--mode",
                "async",
                "--urgency",
                "urgent",
                "--target-channel",
                "messenger",
                "--ttl-seconds",
                "180",
            ]
        )
        == 0
    )
    url, body, _ = captured[-1]
    assert url.endswith("/v1/approvals")
    assert body["summary"] == "Approve `deploy.sh`"
    assert body["urgency"] == "urgent"
    assert body["target_channel"] == "messenger"
    assert body["ttl_seconds"] == 180
    assert "on_timeout" not in body
    assert "max_parked_seconds" not in body
    assert body["source"] == "principal-chat"
    assert body["session_name"] == "principal-chat"

    sum_file = tmp_path / "summary.txt"
    sum_file.write_text("Summary from -f", encoding="utf-8")
    assert approval_mod.main(["--title", "Deploy2", "-f", str(sum_file), "--ttl", "90"]) == 0
    assert captured[-1][1]["summary"] == "Summary from -f"
    assert captured[-1][1]["ttl_seconds"] == 90

    ask_mod = _load_cli("principal-ask")
    monkeypatch.setattr("sys.stdin", io.StringIO("Pick `mode`?"))
    assert (
        ask_mod.main(
            [
                "-q",
                "-",
                "-o",
                "A",
                "-o",
                "B",
                "--mode",
                "async",
                "--urgency",
                "urgent",
                "--target-channel",
                "desktop",
                "--ttl-seconds",
                "240",
            ]
        )
        == 0
    )
    url, body, _ = captured[-1]
    assert url.endswith("/v1/asks")
    assert body["question"] == "Pick `mode`?"
    assert body["options"] == ["A", "B"]
    assert body["urgency"] == "urgent"
    assert body["target_channel"] == "desktop"
    assert body["ttl_seconds"] == 240
    assert "on_timeout" not in body
    assert "max_parked_seconds" not in body
    assert body["source"] == "principal-chat"
    assert body["session_name"] == "principal-chat"

    q_file = tmp_path / "q.txt"
    q_file.write_text("Question from -f?", encoding="utf-8")
    assert ask_mod.main(["-f", str(q_file), "--mode", "async", "--ttl", "60"]) == 0
    assert captured[-1][1]["question"] == "Question from -f?"
    assert captured[-1][1]["options"] == []
    assert captured[-1][1]["free_text"] is True
    assert captured[-1][1]["ttl_seconds"] == 60


@pytest.mark.asyncio
async def test_principal_mcp_unified_fields_and_caller_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """principal-mcp forwards inform/ask/approval fields and top-level session attribution."""
    monkeypatch.setenv("MYPAI_CALLER_SOURCE", "4242/omp")
    monkeypatch.setenv("MYPAI_CALLER_TYPE", "workflow")
    monkeypatch.setenv("MYPAI_CALLER_LLM", "local")
    monkeypatch.setenv("MYPAI_SESSION_ID", "sid-top")
    monkeypatch.setenv("MYPAI_SESSION_TITLE", "Top Title")
    monkeypatch.setenv("MYPAI_SESSION_NAME", "principal-chat")

    captured: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        captured.append((req.url.path, body, dict(req.headers)))
        return httpx.Response(200, json={"ok": True})

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-m4",
        transport=httpx.MockTransport(handler),
    )
    server = build_server(client)

    surface = {"version": "a2ui/0.8", "components": [{"type": "card", "title": "Summary"}]}
    await server.call_tool(
        "principal_inform",
        {
            "body": "Build green",
            "title": "CI",
            "fields": {"Status": "OK"},
            "tier": "work_complete",
            "urgency": "normal",
            "interaction_mode": "reactions",
            "reaction_actions": {"🚀": {"type": "workflow", "workflow": "deploy", "params": {}}},
            "voice_text": "  Build is green.  ",
            "voice": "af_heart",
            "voice_model": "tts",
            "target_channel": "messenger",
            "unread_timeout_seconds": 600,
            "on_unread_timeout": "escalate_messenger",
            "ui_surface": surface,
        },
    )
    await server.call_tool(
        "principal_ask_question",
        {
            "question": "Proceed?",
            "options": ["Yes", "No"],
            "mode": "async",
            "ttl_seconds": 120,
            "urgency": "urgent",
            "target_channel": "desktop",
            "ui_surface": surface,
        },
    )
    await server.call_tool("principal_react", {"emoji": "⏳", "target_ts": 12345, "remove": True})
    await server.call_tool(
        "principal_request_approval",
        {
            "title": "Deploy",
            "summary": "Release v1",
            "mode": "async",
            "ttl_seconds": 180,
            "urgency": "urgent",
            "target_channel": "messenger",
            "tool_call_id": "tc-9",
            "parent_tool_call_id": "tc-0",
            "plan_file_path": "/tmp/omp-9/plan.md",
            "ui_surface": surface,
        },
    )

    by_path = {path: (body, hdrs) for path, body, hdrs in captured}
    inf, inf_hdrs = by_path["/v1/informs"]
    assert inf["source"] == "4242/omp"
    assert inf["caller_type"] == "workflow"
    assert inf["llm"] == "local"
    assert inf["body"] == "Build green"
    assert inf["fields"] == [["Status", "OK"]]
    assert inf["tier"] == "work_complete"
    assert inf["interaction_mode"] == "reactions"
    assert inf["voice_text"] == "Build is green."
    assert inf["voice"] == "af_heart"
    assert inf["voice_model"] == "tts"
    assert inf["target_channel"] == "messenger"
    assert inf["unread_timeout_seconds"] == 600
    assert inf["on_unread_timeout"] == "escalate_messenger"
    assert inf["ui_surface"] == surface
    assert inf["session_id"] == "sid-top"
    assert inf["session_title"] == "Top Title"
    assert inf["session_name"] == "principal-chat"
    assert inf_hdrs["x-mypai-session-name"] == "principal-chat"

    ask, _ = by_path["/v1/asks"]
    assert ask["caller_type"] == "workflow"
    assert ask["llm"] == "local"
    assert ask["urgency"] == "urgent"
    assert ask["target_channel"] == "desktop"
    assert ask["ui_surface"] == surface
    assert ask["session_id"] == "sid-top"
    assert ask["session_name"] == "principal-chat"

    react, _ = by_path["/v1/reactions"]
    assert react == {"emoji": "⏳", "target_ts": 12345, "remove": True}

    ap, _ = by_path["/v1/approvals"]
    assert ap["caller_type"] == "workflow"
    assert ap["llm"] == "local"
    assert ap["urgency"] == "urgent"
    assert ap["target_channel"] == "messenger"
    assert ap["tool_call_id"] == "tc-9"
    assert ap["parent_tool_call_id"] == "tc-0"
    assert ap["plan_file_path"] == "/tmp/omp-9/plan.md"
    assert ap["ui_surface"] == surface
    assert ap["session_id"] == "sid-top"
    assert ap["session_name"] == "principal-chat"


@pytest.mark.asyncio
async def test_principal_mcp_schema_enums_metadata_action_hash_and_tool_error() -> None:
    """Phase 20 schema hygiene: Literal enums, metadata/action_hash exposure, and ToolError on invalid fields."""
    from mcp.server.mcpserver.exceptions import ToolError

    from mypai.desktop.system_ops import ALLOWED_RESTART_UNITS, ALLOWED_UPGRADE_TARGETS

    captured: list[tuple[str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        captured.append((req.url.path, body))
        return httpx.Response(200, json={"ok": True})

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-schema",
        peers_role="admin",
        transport=httpx.MockTransport(handler),
    )
    server = build_server(client)
    tools_by_name = {t.name: t for t in await server.list_tools()}

    def _prop_enum(tool_name: str, prop_name: str) -> set[str]:
        prop = tools_by_name[tool_name].input_schema["properties"][prop_name]
        if "enum" in prop:
            return set(prop["enum"])
        for branch in prop.get("anyOf", []):
            if "enum" in branch:
                return set(branch["enum"])
        return set()

    assert _prop_enum("board_list", "status") == {
        "ideas",
        "backlog",
        "planning",
        "planned",
        "building",
        "verifying",
        "review",
        "approved_to_ship",
        "shipping",
        "done",
        "parked",
    }
    assert _prop_enum("board_action", "action") == {
        "promote",
        "approve_plan",
        "request_changes",
        "replan",
        "ship",
        "park",
        "resume",
        "privacy_scope",
    }
    assert _prop_enum("gateway_system_upgrade", "target") == set(ALLOWED_UPGRADE_TARGETS)
    assert _prop_enum("gateway_system_restart", "target") == set(ALLOWED_RESTART_UNITS)

    # metadata & action_hash exposed on both ask and approval tools
    ask_props = tools_by_name["principal_ask_question"].input_schema["properties"]
    assert "metadata" in ask_props and "action_hash" in ask_props
    app_props = tools_by_name["principal_request_approval"].input_schema["properties"]
    assert "metadata" in app_props and "action_hash" in app_props

    # Rich concrete examples on principal_inform and board_action
    assert "reaction_actions" in (tools_by_name["principal_inform"].description or "")
    assert "request_changes" in (tools_by_name["board_action"].description or "")
    assert "privacy_scope" in (tools_by_name["board_action"].description or "")

    # Round-trip forwarding of metadata + action_hash through MCP tools
    await server.call_tool(
        "principal_ask_question",
        {
            "question": "Approve merge?",
            "options": ["Yes", "No"],
            "mode": "async",
            "action_hash": "sha256:ask123",
            "metadata": {"card_id": "WK-42"},
        },
    )
    await server.call_tool(
        "principal_request_approval",
        {
            "title": "Ship release",
            "summary": "Merge branch",
            "mode": "async",
            "action_hash": "sha256:app456",
            "metadata": {"card_id": "WK-42", "stage": "ship"},
        },
    )
    by_path = dict(captured)
    assert by_path["/v1/asks"]["metadata"] == {"card_id": "WK-42", "action_hash": "sha256:ask123"}
    assert by_path["/v1/approvals"]["action_hash"] == "sha256:app456"
    assert by_path["/v1/approvals"]["metadata"] == {"card_id": "WK-42", "stage": "ship"}

    # Malformed fields raises ToolError (never raw ValueError) in both client and MCP tool
    with pytest.raises(ToolError, match="\\[key, value\\] pair"):
        await client.inform("bad fields", fields=[["only-key"]])
    with pytest.raises(ToolError, match="\\[key, value\\] pair"):
        await server.call_tool("principal_inform", {"body": "bad", "fields": [["only-key"]]})
