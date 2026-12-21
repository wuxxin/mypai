"""Contract tests for principal-mcp and bin/principal-*."""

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
        "principal_inform",
        "principal_react",
        "principal_request_approval",
        "principal_list_approvals",
        "principal_ask_question",
        "principal_gateway_health",
    }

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

    # 1. principal-inform: '-' stdin sentinel preserves backticks verbatim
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

    # 2. principal-inform: --file, --field, --urgency, --voice-text, --voice, --ttl-seconds, --on-unread-timeout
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

    # 3. principal-approval: '-' stdin sentinel, -f/--file, --urgency, --target-channel, --ttl-seconds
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

    # 4. principal-ask: '-' stdin sentinel, -f/--file, --urgency, uniform flags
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
    """principal-mcp forwards inform/ask/approval Phase 8 fields and top-level session attribution."""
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
            "voice_model": "kokoro",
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
    assert inf["voice_model"] == "kokoro"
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
    assert "on_timeout" not in ask
    assert "max_parked_seconds" not in ask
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
    assert "on_timeout" not in ap
    assert "max_parked_seconds" not in ap
    assert ap["ui_surface"] == surface
    assert ap["session_id"] == "sid-top"
    assert ap["session_name"] == "principal-chat"
