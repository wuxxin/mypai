"""Contract tests for principal-mcp and bin/principal-*."""

from __future__ import annotations

import json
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
        if req.url.path == "/v1/notifications":
            return httpx.Response(200, json={"ok": True, "sent_ts": 1234, "chunks": 1})
        if req.url.path == "/v1/reactions":
            return httpx.Response(200, json={"ok": True, "emoji": "⏳", "target_ts": 999})
        if req.url.path == "/v1/approvals" and req.method == "POST":
            return httpx.Response(200, json={"id": "AP-01", "status": "approved"})
        if req.url.path == "/v1/approvals" and req.method == "GET":
            return httpx.Response(200, json={"approvals": [{"id": "AP-01", "status": "pending"}]})
        if req.url.path == "/v1/conversations/start":
            return httpx.Response(201, json={"ok": True, "seed_id": 7, "sent_ts": 5678})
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
        "principal_notify",
        "principal_react",
        "principal_ask_approval",
        "principal_list_approvals",
        "principal_ask_question",
        "principal_start_conversation",
        "principal_gateway_health",
    }

    assert (await client.health())["ok"] is True
    assert (await client.notify("hello", idempotency_key="k1"))["sent_ts"] == 1234
    assert (await client.react("⏳", target_ts=999))["ok"] is True
    assert (await client.ask_approval(title="T", summary="S", mode="wait", ttl_seconds=60))[
        "status"
    ] == "approved"
    assert len((await client.list_approvals(status="pending"))["approvals"]) == 1
    assert (await client.start_conversation(topic="Digest", message="Ready", context_ref={"a": 1}))[
        "seed_id"
    ] == 7

    for _, _, _, auth in seen:
        assert auth == "Bearer tok-123"


@pytest.mark.asyncio
async def test_principal_mcp_source_env_and_optional_react_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MYPAI_PRINCIPAL_SOURCE", "principal-chat")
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
    await client.notify("Hi from chat")
    await client.react("⏳")
    await client.ask_approval(title="Check", summary="Ok?", mode="async")
    await client.start_conversation(topic="T", message="M")

    by_path = {path: body for path, body in captured}
    assert by_path["/v1/notifications"]["source"] == "principal-chat"
    assert by_path["/v1/approvals"]["source"] == "principal-chat"
    assert by_path["/v1/conversations/start"]["source"] == "principal-chat"
    assert by_path["/v1/reactions"] == {"emoji": "⏳"}


def test_principal_cli_stdin_file_and_source_env(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """principal-{notify,approval,poll} accept '-' stdin, --file, and MYPAI_PRINCIPAL_SOURCE."""
    import importlib.machinery
    import importlib.util
    import io
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    captured: list[tuple[str, dict[str, Any]]] = []

    class _DummyResp:
        content = b'{"status":"approved","id":"ok"}'
        text = '{"status":"approved","id":"ok"}'

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {"status": "approved", "id": "ok"}

    def _fake_post(url: str, *, json: dict[str, Any], **_kw: Any) -> _DummyResp:
        captured.append((url, json))
        return _DummyResp()

    def _load_cli(name: str) -> Any:
        path = repo_root / "bin" / name
        loader = importlib.machinery.SourceFileLoader(f"cli_{name.replace('-', '_')}", str(path))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        assert spec is not None
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)
        return mod

    monkeypatch.setenv("MYPAI_PRINCIPAL_SOURCE", "principal-chat")
    monkeypatch.setattr(httpx, "post", _fake_post)

    # 1. principal-notify: '-' stdin sentinel preserves backticks verbatim
    notify_mod = _load_cli("principal-notify")
    monkeypatch.setattr("sys.stdin", io.StringIO("Checked `mypai.yml` ok"))
    assert notify_mod.main(["--markdown", "-"]) == 0
    assert captured[-1][1]["text"] == "Checked `mypai.yml` ok"
    assert captured[-1][1]["source"] == "principal-chat"

    # 2. principal-notify: --file reads UTF-8 body cleanly
    body_file = tmp_path / "msg.md"
    body_file.write_text("From file `docs/todo.md`", encoding="utf-8")
    assert notify_mod.main(["--title", "Report", "--file", str(body_file)]) == 0
    assert captured[-1][1]["description"] == "From file `docs/todo.md`"
    assert captured[-1][1]["source"] == "principal-chat"

    # 3. principal-approval: '-' stdin sentinel + --summary-file
    approval_mod = _load_cli("principal-approval")
    monkeypatch.setattr("sys.stdin", io.StringIO("Approve `deploy.sh`"))
    assert approval_mod.main(["--title", "Deploy", "--summary", "-", "--mode", "async"]) == 0
    assert captured[-1][1]["summary"] == "Approve `deploy.sh`"
    assert captured[-1][1]["source"] == "principal-chat"

    # 4. principal-ask: '-' stdin sentinel for question (choices + free-text)
    ask_mod = _load_cli("principal-ask")
    monkeypatch.setattr("sys.stdin", io.StringIO("Pick `mode`?"))
    assert ask_mod.main(["-q", "-", "-o", "A", "-o", "B", "--mode", "async"]) == 0
    assert captured[-1][0].endswith("/v1/asks")
    assert captured[-1][1]["question"] == "Pick `mode`?"
    assert captured[-1][1]["options"] == ["A", "B"]
    assert captured[-1][1]["source"] == "principal-chat"

    # Free-text principal-ask (no --option required)
    assert ask_mod.main(["-q", "What note?", "--mode", "async"]) == 0
    assert captured[-1][1]["options"] == []
    assert captured[-1][1]["free_text"] is True


@pytest.mark.asyncio
async def test_principal_mcp_m4_fields_and_caller_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D3-8: principal-mcp forwards voice_text, ui_surface, remove=True, and MYPAI_CALLER_{TYPE,LLM}."""
    monkeypatch.setenv("MYPAI_CALLER_SOURCE", "4242/omp")
    monkeypatch.setenv("MYPAI_CALLER_TYPE", "workflow")
    monkeypatch.setenv("MYPAI_CALLER_LLM", "local")
    monkeypatch.delenv("MYPAI_PRINCIPAL_SOURCE", raising=False)

    captured: list[tuple[str, dict[str, Any]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode()) if req.content else {}
        captured.append((req.url.path, body))
        return httpx.Response(200, json={"ok": True})

    client = PrincipalGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-m4",
        transport=httpx.MockTransport(handler),
    )
    server = build_server(client)

    surface = {"version": "0.1", "components": [{"type": "card", "title": "Summary"}]}
    await server.call_tool(
        "principal_notify",
        {
            "text": "Build green",
            "voice_text": "  Build is green.  ",
            "voice": "af_heart",
            "voice_model": "kokoro",
            "ui_surface": surface,
        },
    )
    await server.call_tool(
        "principal_ask_question",
        {
            "question": "Proceed?",
            "options": ["Yes", "No"],
            "mode": "async",
            "ui_surface": surface,
        },
    )
    await server.call_tool("principal_react", {"emoji": "⏳", "target_ts": 12345, "remove": True})
    await server.call_tool(
        "principal_ask_approval",
        {"title": "Deploy", "summary": "Release v1", "mode": "async"},
    )
    await server.call_tool(
        "principal_start_conversation",
        {"topic": "digest", "message": "Ready"},
    )

    by_path = {path: body for path, body in captured}
    notif = by_path["/v1/notifications"]
    assert notif["source"] == "4242/omp"
    assert notif["caller_type"] == "workflow"
    assert notif["llm"] == "local"
    assert notif["voice_text"] == "Build is green."
    assert notif["voice"] == "af_heart"
    assert notif["voice_model"] == "kokoro"
    assert notif["ui_surface"] == surface

    ask = by_path["/v1/asks"]
    assert ask["caller_type"] == "workflow"
    assert ask["llm"] == "local"
    assert ask["ui_surface"] == surface

    react = by_path["/v1/reactions"]
    assert react == {"emoji": "⏳", "target_ts": 12345, "remove": True}

    assert by_path["/v1/approvals"]["caller_type"] == "workflow"
    assert by_path["/v1/approvals"]["llm"] == "local"
    assert by_path["/v1/conversations/start"]["caller_type"] == "workflow"
    assert by_path["/v1/conversations/start"]["llm"] == "local"
