"""Offline unit tests for src/mypai/cli/principal_chat.py (SSE streaming, slash completion, REPL & Ctrl+C)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

import mypai.cli.principal_chat as pc_mod
from mypai.cli.principal_chat import (
    SlashCommandCompleter,
    format_turn_line,
    resolve_attachment_refs,
    run_cli,
)
from mypai.gateway.slash_commands import serialize_slash_commands


@pytest.mark.asyncio
async def test_principal_chat_cli_once_with_sse_delta_and_tool_status() -> None:
    """--once streams live chat_delta chunks to stdout and chat_tool_status to stderr without duplicate reply."""
    posted_bodies: list[dict[str, Any]] = []
    post_received = asyncio.Event()

    class _SseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: connected\ndata: {"seq":1,"ts":"2026-01-01T00:00:00Z"}\n\n'
            await asyncio.wait_for(post_received.wait(), timeout=2.0)
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_tool_status","tool":"read","status":"running","source_channel":"terminal"}\n\n'
            )
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_delta","delta":"Chunk 1 ","source_channel":"terminal"}\n\n'
            )
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_delta","delta":"Chunk 2","source_channel":"terminal"}\n\n'
            )
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_turn_done","reply":"Chunk 1 Chunk 2","source_channel":"terminal"}\n\n'
            )

    async def _handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer cli-tok"
        if request.url.path == "/v1/chat/stream":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_SseStream(),
            )
        if request.url.path == "/v1/chat/turns" and request.method == "POST":
            posted_bodies.append(json.loads(request.content.decode("utf-8")))
            post_received.set()
            await asyncio.sleep(0.05)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "turn_id": 10,
                    "assistant_turn_id": 11,
                    "reply": "Chunk 1 Chunk 2",
                    "session_id": "sess-1",
                    "source_channel": "terminal",
                },
            )
        return httpx.Response(404)

    out = io.StringIO()
    err = io.StringIO()
    rc = await run_cli(
        [
            "--once",
            "Summarize this",
            "--inform-id",
            "IN-01960000-0000-7000-8000-000000001234",
            "--mode",
            "prompt",
            "--token",
            "cli-tok",
            "--gateway-url",
            "http://test",
        ],
        transport=httpx.MockTransport(_handler),
        stdout=out,
        stderr=err,
    )
    assert rc == 0
    assert out.getvalue() == "Chunk 1 Chunk 2\n"
    assert "[tool] read: running" in err.getvalue()
    assert len(posted_bodies) == 1
    assert posted_bodies[0] == {
        "text": "Summarize this",
        "source_channel": "terminal",
        "attachment_ids": [],
        "inform_id": "IN-01960000-0000-7000-8000-000000001234",
        "mode": "prompt",
    }


@pytest.mark.asyncio
async def test_principal_chat_cli_history_and_attach_and_no_stream(tmp_path: Path) -> None:
    """Verify --history N formatting, --attach resolution, and --no-stream fallback."""
    sample_file = tmp_path / "report.md"
    sample_file.write_text("# Report\n", encoding="utf-8")

    seen_requests: list[tuple[str, str, dict[str, Any] | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/turns" and request.method == "GET":
            seen_requests.append(("GET", str(request.url), None))
            return httpx.Response(
                200,
                json={
                    "turns": [
                        {
                            "id": 1,
                            "session_id": "s1",
                            "source_channel": "messenger",
                            "role": "principal",
                            "content": "Hi from phone",
                            "attachments": [],
                            "created_at": "2026-04-01T10:15:00Z",
                        },
                        {
                            "id": 2,
                            "session_id": "s1",
                            "source_channel": "ui",
                            "role": "assistant",
                            "content": "Hi back!",
                            "attachments": [{"id": "AT-1", "filename": "chart.png"}],
                            "created_at": "2026-04-01T10:16:00Z",
                        },
                    ],
                    "has_more": False,
                    "next_before_id": None,
                },
            )
        if request.url.path == "/v1/chat/turns" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            seen_requests.append(("POST", str(request.url), body))
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "turn_id": 3,
                    "assistant_turn_id": 4,
                    "reply": "Reviewed report.md",
                    "session_id": "s1",
                    "source_channel": "terminal",
                },
            )
        return httpx.Response(404)

    # 1. --history 5 with non-TTY stdin prints history and exits 0
    out_hist = io.StringIO()
    err_hist = io.StringIO()
    rc_hist = await run_cli(
        ["--history", "5", "--token", "cli-tok", "--gateway-url", "http://test"],
        transport=httpx.MockTransport(_handler),
        stdin=io.StringIO(""),
        stdout=out_hist,
        stderr=err_hist,
    )
    assert rc_hist == 0
    hist_text = out_hist.getvalue()
    assert "[10:15Z | messenger | you] Hi from phone" in hist_text
    assert "[10:16Z | ui | assistant] Hi back! [attachments: chart.png]" in hist_text
    assert "limit=5" in seen_requests[0][1]

    # 2. --once with --attach + --no-stream
    out_once = io.StringIO()
    err_once = io.StringIO()
    rc_once = await run_cli(
        [
            "--once",
            "Check file",
            "--attach",
            str(sample_file),
            "--attach",
            "AT-01960000-0000-7000-8000-000000009999",
            "--no-stream",
            "--token",
            "cli-tok",
            "--gateway-url",
            "http://test",
        ],
        transport=httpx.MockTransport(_handler),
        stdout=out_once,
        stderr=err_once,
    )
    assert rc_once == 0
    assert out_once.getvalue() == "Reviewed report.md\n"
    post_payload = seen_requests[1][2]
    assert post_payload is not None
    assert post_payload["attachment_ids"] == [
        str(sample_file.resolve()),
        "AT-01960000-0000-7000-8000-000000009999",
    ]


@pytest.mark.asyncio
async def test_principal_chat_repl_gateway_slash_routing_local_controls_and_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REPL fetches /v1/chat/commands, routes Gateway / commands verbatim, maps /follow->/queue, and handles local /attach & /clear."""
    attach_file = tmp_path / "notes.txt"
    attach_file.write_text("hello", encoding="utf-8")

    posted: list[dict[str, Any]] = []
    commands_fetched = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal commands_fetched
        if request.url.path == "/v1/chat/commands" and request.method == "GET":
            commands_fetched += 1
            return httpx.Response(200, json={"commands": serialize_slash_commands()})
        if request.url.path == "/v1/chat/turns" and request.method == "GET":
            return httpx.Response(
                200, json={"turns": [], "has_more": False, "next_before_id": None}
            )
        if request.url.path == "/v1/chat/turns" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            posted.append(body)
            if str(body["text"]).startswith("/"):
                cmd_tok = str(body["text"]).split()[0]
                return httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "kind": "slash_command",
                        "slash_command": {"command": cmd_tok, "invoked_as": cmd_tok, "ok": True},
                        "reply": f"cmd_reply:{body['text']}",
                        "session_id": "gateway",
                        "source_channel": "terminal",
                    },
                )
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "reply": f"echo:{body['text']}",
                    "session_id": "s-repl",
                    "source_channel": "terminal",
                },
            )
        return httpx.Response(404)

    out = io.StringIO()
    err = io.StringIO()
    script = (
        f"/attach {attach_file}\n"
        "hello repl\n"
        "/steer session:lifeos-ops pivot now\n"
        "/follow summarize after\n"
        "/status\n"
        "/clear\n"
        "/quit\n"
    )
    rc = await run_cli(
        ["--no-stream", "--token", "cli-tok", "--gateway-url", "http://test"],
        transport=httpx.MockTransport(_handler),
        stdin=io.StringIO(script),
        stdout=out,
        stderr=err,
    )
    assert rc == 0
    assert commands_fetched == 1
    out_text = out.getvalue()
    assert "Attached:" in out_text
    assert "echo:hello repl" in out_text
    assert "[cmd /steer]" in out_text
    assert "cmd_reply:/queue summarize after" in out_text
    assert "[cmd /status]" in out_text
    assert "---" in out_text

    assert len(posted) == 4
    assert posted[0]["text"] == "hello repl"
    assert posted[0]["attachment_ids"] == [str(attach_file.resolve())]
    assert posted[1]["text"] == "/steer session:lifeos-ops pivot now"
    assert posted[1]["mode"] == "prompt"
    assert posted[2]["text"] == "/queue summarize after"
    assert posted[2]["mode"] == "prompt"
    assert posted[3]["text"] == "/status"

    # Missing token -> exit 2
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    err_tok = io.StringIO()
    rc_tok = await run_cli(
        ["--once", "hi", "--token", ""],
        stderr=err_tok,
    )
    assert rc_tok == 2
    assert "token" in err_tok.getvalue().lower()

    # Missing attachment file -> FileNotFoundError
    with pytest.raises(FileNotFoundError):
        resolve_attachment_refs([str(tmp_path / "does-not-exist.txt")])

    assert "assistant" in format_turn_line(
        {"role": "assistant", "source_channel": "ui", "content": "ok"}
    )
    assert "cmd:/status" in format_turn_line(
        {
            "role": "assistant",
            "source_channel": "terminal",
            "content": "ok",
            "kind": "slash_command",
            "slash_command": {"command": "/status"},
        }
    )


def test_slash_command_completer_tab_completion() -> None:
    """SlashCommandCompleter completes Gateway commands, aliases, local controls, and subcommands."""
    comp = SlashCommandCompleter(serialize_slash_commands())
    assert "/status" in comp.all_commands
    assert "/steer" in comp.all_commands
    assert "/dnd" in comp.all_commands
    assert "/exit" in comp.all_commands
    assert "/attach" in comp.all_commands

    st_matches = comp.matches_for_line("/st", "/st")
    assert st_matches == ["/status", "/steer", "/stop"]

    mode_subs = comp.matches_for_line("/mode d", "d")
    assert mode_subs == ["desktop", "dnd"]

    board_subs = comp.matches_for_line("/board p", "p")
    assert board_subs == ["park", "promote"]

    sys_subs = comp.matches_for_line("/system ", "")
    assert sys_subs == ["restart", "upgrade"]

    help_subs = comp.matches_for_line("/help st", "st")
    assert help_subs == ["status", "steer"]

    # Non-slash input produces no completions
    assert comp.matches_for_line("hello st", "st") == []


@pytest.mark.asyncio
async def test_principal_chat_repl_streaming_headers_provenance_and_ctrl_c_abort(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """REPL renders live SSE turn headers + provenance badges and gracefully aborts active turns on Ctrl+C."""
    aborts: list[str] = []
    post_started = asyncio.Event()

    class _ReplSseStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'event: connected\ndata: {"seq":1,"ts":"2026-12-25T00:00:00Z"}\n\n'
            await asyncio.wait_for(post_started.wait(), timeout=2.0)
            # Simulate cross-surface Signal message + live assistant delta
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_turn_start","source_channel":"messenger","text":"Hi from Signal"}\n\n'
            )
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_delta","source_channel":"terminal","delta":"Streamed "}\n\n'
            )
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_delta","source_channel":"terminal","delta":"reply"}\n\n'
            )
            yield (
                b"event: chat\n"
                b'data: {"type":"chat_turn_done","source_channel":"terminal","reply":"Streamed reply"}\n\n'
            )

    async def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/commands":
            return httpx.Response(200, json={"commands": serialize_slash_commands()})
        if request.url.path == "/v1/chat/turns" and request.method == "GET":
            return httpx.Response(
                200, json={"turns": [], "has_more": False, "next_before_id": None}
            )
        if request.url.path == "/v1/chat/stream":
            return httpx.Response(
                200,
                headers={"Content-Type": "text/event-stream"},
                stream=_ReplSseStream(),
            )
        if request.url.path == "/v1/chat/turns" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            post_started.set()
            await asyncio.sleep(0.05)
            return httpx.Response(
                200,
                json={"ok": True, "reply": f"done:{body['text']}", "source_channel": "terminal"},
            )
        if request.url.path == "/v1/sessions/principal-chat/abort" and request.method == "POST":
            aborts.append("principal-chat")
            return httpx.Response(200, json={"name": "principal-chat", "aborted": True})
        return httpx.Response(404)

    # Simulate: 1) normal streamed turn, 2) Ctrl+C at prompt, 3) Ctrl+C during active turn -> abort, 4) /exit
    inputs: list[str | BaseException] = [
        "first message",
        KeyboardInterrupt(),
        "cancel me",
        "/exit",
    ]
    input_idx = 0

    def _fake_read_prompt(_stdin: Any, _stdout: Any, *, prompt: str, is_tty: bool) -> str | None:
        del prompt, is_tty
        nonlocal input_idx
        if input_idx >= len(inputs):
            return None
        item = inputs[input_idx]
        input_idx += 1
        if isinstance(item, BaseException):
            raise item
        return item

    orig_dispatch = pc_mod._dispatch_turn_interruptible

    async def _fake_dispatch(
        client: httpx.AsyncClient,
        *,
        text: str,
        attachment_ids: list[str],
        inform_id: str | None,
        mode: str,
        is_tty: bool,
    ) -> tuple[dict[str, Any] | None, bool]:
        if text == "cancel me":
            return None, True
        return await orig_dispatch(
            client,
            text=text,
            attachment_ids=attachment_ids,
            inform_id=inform_id,
            mode=mode,
            is_tty=is_tty,
        )

    monkeypatch.setattr(pc_mod, "_read_prompt_line", _fake_read_prompt)
    monkeypatch.setattr(pc_mod, "_dispatch_turn_interruptible", _fake_dispatch)

    out = io.StringIO()
    err = io.StringIO()
    rc = await run_cli(
        ["--token", "cli-tok", "--gateway-url", "http://test"],
        transport=httpx.MockTransport(_handler),
        stdin=io.StringIO(""),
        stdout=out,
        stderr=err,
    )
    assert rc == 0
    out_text = out.getvalue()
    assert "[Signal | you] Hi from Signal" in out_text
    assert "[Terminal | assistant]" in out_text
    assert "Streamed reply" in out_text
    assert "^C" in out_text
    assert aborts == ["principal-chat"]
    assert "[aborted active turn]" in err.getvalue()


def test_resolve_principal_chat_token_prefers_host_callback_token_then_falls_back(
    tmp_path: Path,
) -> None:
    """Host principal-chat prefers host-only desktop-bridge callback.token over shared PRINCIPAL_GATEWAY_TOKEN."""
    cb_dir = tmp_path / "mypai" / "desktop-bridge"
    cb_dir.mkdir(parents=True)
    cb_file = cb_dir / "callback.token"
    cb_file.write_text("host-bridge-secret\n", encoding="utf-8")

    env_with_both = {
        "XDG_RUNTIME_DIR": str(tmp_path),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PRINCIPAL_GATEWAY_TOKEN": "shared-agent-token",
    }
    assert pc_mod.resolve_principal_chat_token(None, env=env_with_both) == "host-bridge-secret"

    # Explicit --token overrides callback.token (including explicit empty string)
    assert pc_mod.resolve_principal_chat_token("explicit-tok", env=env_with_both) == "explicit-tok"
    assert pc_mod.resolve_principal_chat_token("", env=env_with_both) == ""

    # Explicit MYPAI_BRIDGE_CALLBACK_TOKEN_PATH override works
    alt_cb = tmp_path / "alt.token"
    alt_cb.write_text("alt-bridge-secret\n", encoding="utf-8")
    assert (
        pc_mod.resolve_principal_chat_token(
            None,
            env={**env_with_both, "MYPAI_BRIDGE_CALLBACK_TOKEN_PATH": str(alt_cb)},
        )
        == "alt-bridge-secret"
    )

    # When callback.token is absent/unreadable, falls back cleanly to PRINCIPAL_GATEWAY_TOKEN
    cb_file.unlink()
    assert pc_mod.resolve_principal_chat_token(None, env=env_with_both) == "shared-agent-token"
