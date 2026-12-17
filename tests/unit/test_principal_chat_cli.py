"""Offline unit tests for src/mypai/cli/principal_chat.py (--once, --history, --inform-id, SSE)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli.principal_chat import format_turn_line, resolve_attachment_refs, run_cli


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
async def test_principal_chat_cli_repl_and_validation_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    posted: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/chat/turns" and request.method == "GET":
            return httpx.Response(
                200, json={"turns": [], "has_more": False, "next_before_id": None}
            )
        if request.url.path == "/v1/chat/turns" and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            posted.append(body)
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
    rc = await run_cli(
        ["--no-stream", "--token", "cli-tok", "--gateway-url", "http://test"],
        transport=httpx.MockTransport(_handler),
        stdin=io.StringIO("hello repl\n/steer pivot now\n/quit\n"),
        stdout=out,
        stderr=err,
    )
    assert rc == 0
    assert "echo:hello repl" in out.getvalue()
    assert len(posted) == 2
    assert posted[0]["mode"] == "prompt"
    assert posted[1]["mode"] == "steer"
    assert posted[1]["text"] == "pivot now"

    # Missing token -> exit 2
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    err_tok = io.StringIO()
    rc_tok = await run_cli(
        ["--once", "hi", "--token", ""],
        stderr=err_tok,
    )
    assert rc_tok == 2
    assert "token" in err_tok.getvalue().lower()

    # Missing attachment file -> FileNotFoundError / exit 2
    with pytest.raises(FileNotFoundError):
        resolve_attachment_refs([str(tmp_path / "does-not-exist.txt")])

    assert "assistant" in format_turn_line(
        {"role": "assistant", "source_channel": "ui", "content": "ok"}
    )
