"""Unit tests for Phase 14 T2 Chat Live Trace SSE, secret redaction, and tool/thinking previews."""

from __future__ import annotations

import sys
import time
from pathlib import Path
from typing import Any, cast

import pytest

from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.chat import (
    MAX_THINKING_CHUNK_CHARS,
    MAX_THINKING_TURN_CHARS,
    MAX_TOOL_ARGS_PREVIEW_CHARS,
    MAX_TOOL_OUTPUT_PREVIEW_CHARS,
    PrincipalChatController,
    extract_thinking_delta,
    format_tool_args_preview,
    format_tool_output_preview,
    redact_trace_preview,
)
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.events import UiEvent, UiEventBus


class _DummyChannel:
    name = "signal"
    sse_connected = True

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        del text, kwargs
        return OutboundResult(channel=self.name, sent_ts=1)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        del emoji, target_ts

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        del emoji, target_ts

    async def send_typing(self, *, active: bool = True) -> None:
        del active

    async def send_read_receipt(self, target_ts: int) -> None:
        del target_ts

    async def send_poll(
        self, question: str, options: list[str], *, allow_multiple: bool = False
    ) -> OutboundResult:
        del question, options, allow_multiple
        return OutboundResult(channel=self.name, sent_ts=2)

    async def terminate_poll(self, poll_ts: int) -> None:
        del poll_ts

    async def remote_delete(self, target_ts: int) -> bool:
        del target_ts
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        del attachment
        return b""


def _make_controller(
    tmp_path: Path,
    *,
    bus: UiEventBus | None = None,
    cmd_override: list[str] | None = None,
) -> PrincipalChatController:
    cfg = GatewayConfig()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    ctrl = PrincipalChatController(
        cfg,
        None,
        _DummyChannel(),
        session_config=spec,
        event_bus=bus,
        lifeos_cmd_override=cmd_override,
    )
    ctrl._rpc.session_id = "sess-trace-1"
    ctrl._active_source_channel = "webui"
    return ctrl


def test_redact_trace_preview_scrubs_tokens_keys_kpxc_and_kv_assignments() -> None:
    jwt = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcDEF123456_-"
    raw = (
        f"Authorization: Bearer super_secret_bearer_token_99\n"
        f"Authorization: Token custom_scheme_secret_42\n"
        f"Basic dXNlcjpwYXNzMTIzNA==\n"
        f"jwt={jwt}\n"
        f"openai=sk-proj-AbCdEf0123456789xyz\n"
        f"github=ghp_1234567890abcdef1234567890abcdef\n"
        f"hf=hf_AbCdEfGhIjKlMnOpQrSt\n"
        f"google=AIzaSyD1234567890abcdefghijkLMN\n"
        f"slack=xoxb-1234567890-abcdef123456\n"
        f"kpxc_ref=?kpxc://mypai/imap/password\n"
        f"kpxc_inline=kpxc://mypai/gateway/token=rawvalue123\n"
        f"db_url=postgresql://mypai:s3cr3tPass@127.0.0.1:5432/mypai\n"
        f'json={{"password": "hunter2", "api_key": "raw-key-1", "secret": "s1", "access_token": "t1"}}\n'
        f"cli --password my_cli_pass --api-key 'quoted-key' --token=eq_tok\n"
        f"-----BEGIN PRIVATE KEY-----\nMIIEvAIBADANBgkq\n-----END PRIVATE KEY-----\n"
    )
    scrubbed = redact_trace_preview(raw)

    for leaked in (
        "super_secret_bearer_token_99",
        "custom_scheme_secret_42",
        "dXNlcjpwYXNzMTIzNA==",
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
        "sk-proj-AbCdEf0123456789xyz",
        "ghp_1234567890abcdef1234567890abcdef",
        "hf_AbCdEfGhIjKlMnOpQrSt",
        "AIzaSyD1234567890abcdefghijkLMN",
        "xoxb-1234567890-abcdef123456",
        "mypai/imap/password",
        "rawvalue123",
        "s3cr3tPass",
        "hunter2",
        "raw-key-1",
        "my_cli_pass",
        "quoted-key",
        "eq_tok",
        "MIIEvAIBADANBgkq",
    ):
        assert leaked not in scrubbed, f"Secret leaked in scrubbed output: {leaked!r}\n{scrubbed}"

    assert "Bearer [REDACTED]" in scrubbed
    assert "kpxc://[REDACTED]" in scrubbed
    assert "postgresql://mypai:[REDACTED]@127.0.0.1:5432/mypai" in scrubbed


def test_redact_trace_preview_preserves_benign_fields_and_handles_non_string_inputs() -> None:
    benign = (
        '{"path": "/tmp/app.py", "max_tokens": 4096, "input_tokens": 250, '
        '"output_tokens": 80, "token_count": 330, "password": null, "use_token": true, '
        '"url": "http://127.0.0.1:22085/ui"}'
    )
    assert redact_trace_preview(benign) == benign
    assert redact_trace_preview("Token validation failed") == "Token validation failed"
    assert redact_trace_preview("Enter your password to continue") == (
        "Enter your password to continue"
    )

    # Defensive runtime behavior on binary / non-string values (zero crashes)
    assert (
        redact_trace_preview(cast(Any, b"\xff\xfeBearer secret_bytes_token"))
        == "\ufffd\ufffdBearer [REDACTED]"
    )
    assert redact_trace_preview(cast(Any, None)) == ""
    assert redact_trace_preview(cast(Any, 12345)) == "12345"


def test_format_tool_previews_handle_nested_binary_and_truncation() -> None:
    deep: dict[str, Any] = {"level": 0}
    cur = deep
    for i in range(1, 12):
        nxt: dict[str, Any] = {"level": i}
        cur["child"] = nxt
        cur = nxt

    args_preview = format_tool_args_preview(
        {
            "path": "/repo/file.py",
            "api_key": "sk-proj-verysecret1234567890",
            "payload": b"\x00\x01\x02binary",
            "nested": deep,
            "extra": "x" * 500,
        }
    )
    assert len(args_preview) <= MAX_TOOL_ARGS_PREVIEW_CHARS
    assert "sk-proj-verysecret1234567890" not in args_preview
    assert "<bytes len=9>" in args_preview
    assert args_preview.endswith("…")

    # AgentToolResult content array extraction + redaction + 400 char cap
    out_preview = format_tool_output_preview(
        {
            "content": [
                {"type": "text", "text": "Connected with token=secret_xyz_123 " + ("Z" * 600)},
                {"type": "image", "mimeType": "image/png"},
            ]
        }
    )
    assert len(out_preview) <= MAX_TOOL_OUTPUT_PREVIEW_CHARS
    assert "secret_xyz_123" not in out_preview
    assert "token=[REDACTED]" in out_preview
    assert out_preview.endswith("…")

    assert format_tool_args_preview(None) == ""
    assert format_tool_args_preview({}) == ""
    assert format_tool_output_preview(b"\x89PNG\r\n") == "<bytes len=6>"


def test_extract_thinking_delta_variants() -> None:
    assert (
        extract_thinking_delta(
            {
                "type": "message_update",
                "assistantMessageEvent": {
                    "type": "thinking_delta",
                    "contentIndex": 0,
                    "delta": "hmm",
                },
            }
        )
        == "hmm"
    )
    assert (
        extract_thinking_delta(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "reasoning_delta", "delta": "step 1"},
            }
        )
        == "step 1"
    )
    assert (
        extract_thinking_delta(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "text_delta", "delta": "visible"},
            }
        )
        is None
    )
    assert (
        extract_thinking_delta(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": ""},
            }
        )
        is None
    )
    assert extract_thinking_delta({"type": "tool_execution_start", "delta": "nope"}) is None


def test_thinking_delta_chunking_turn_cap_redaction_and_maintenance_suppression(
    tmp_path: Path,
) -> None:
    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)
    ctrl = _make_controller(tmp_path, bus=bus)

    # 1. Secret inside thinking delta is redacted and oversized delta is split <= 1024 chars
    big_delta = "Checking Bearer my_secret_jwt_token_12345 " + ("A" * 2500)
    ctrl._handle_rpc_frame(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": big_delta},
        }
    )
    thinking_ev = [
        e for e in events if e.topic == "chat" and e.data.get("type") == "chat_thinking_delta"
    ]
    assert len(thinking_ev) >= 3
    assert all(len(str(e.data["delta"])) <= MAX_THINKING_CHUNK_CHARS for e in thinking_ev)
    combined = "".join(str(e.data["delta"]) for e in thinking_ev)
    assert "my_secret_jwt_token_12345" not in combined
    assert "Bearer [REDACTED]" in combined
    assert all(e.data["session_id"] == "sess-trace-1" for e in thinking_ev)
    assert all(e.data["source_channel"] == "webui" for e in thinking_ev)

    # 2. Per-turn accumulator caps strictly at MAX_THINKING_TURN_CHARS (16_384)
    events.clear()
    for _ in range(25):
        ctrl._handle_rpc_frame(
            {
                "type": "message_update",
                "assistantMessageEvent": {"type": "thinking_delta", "delta": "B" * 1000},
            }
        )
    total_chars = len(combined) + sum(
        len(str(e.data["delta"]))
        for e in events
        if e.topic == "chat" and e.data.get("type") == "chat_thinking_delta"
    )
    assert total_chars == MAX_THINKING_TURN_CHARS
    assert ctrl._turn_thinking_chars == MAX_THINKING_TURN_CHARS

    # Additional delta after cap is silently dropped
    events.clear()
    ctrl._handle_rpc_frame(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": "overflow"},
        }
    )
    assert not [e for e in events if e.data.get("type") == "chat_thinking_delta"]

    # 3. Maintenance turn suppresses both thinking deltas and tool status frames
    ctrl._turn_thinking_chars = 0
    ctrl._is_maintenance_turn = True
    events.clear()
    ctrl._handle_rpc_frame(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": "maintenance thought"},
        }
    )
    ctrl._handle_rpc_frame(
        {
            "type": "tool_execution_start",
            "toolCallId": "tc-m1",
            "toolName": "read",
            "args": {"path": "/tmp/a"},
        }
    )
    ctrl._handle_rpc_frame(
        {
            "type": "tool_execution_update",
            "toolCallId": "tc-m1",
            "toolName": "read",
            "partialResult": "chunk",
        }
    )
    ctrl._handle_rpc_frame(
        {
            "type": "tool_execution_end",
            "toolCallId": "tc-m1",
            "toolName": "read",
            "result": "done",
            "isError": False,
        }
    )
    assert events == []


def test_tool_execution_start_update_end_duration_error_and_truncation(tmp_path: Path) -> None:
    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)
    ctrl = _make_controller(tmp_path, bus=bus)

    ctrl._handle_rpc_frame(
        {
            "type": "tool_execution_start",
            "toolCallId": "tc-100",
            "toolName": "bash",
            "args": {
                "command": "curl -H 'Authorization: Bearer topsecret_999' https://example.com",
                "pad": "p" * 300,
            },
        }
    )
    # Simulate measurable execution duration
    ctrl._tool_start_times["tc-100"] = time.monotonic() - 0.045

    ctrl._handle_rpc_frame(
        {
            "type": "tool_execution_update",
            "toolCallId": "tc-100",
            "toolName": "bash",
            "partialResult": {
                "content": [{"type": "text", "text": "step 1 hf_AbCdEfGhIjKlMnOp " + ("q" * 500)}]
            },
        }
    )
    ctrl._handle_rpc_frame(
        {
            "type": "tool_execution_end",
            "toolCallId": "tc-100",
            "toolName": "bash",
            "result": {"stdout": "exit 1", "stderr": "password=my_db_pass failed"},
            "isError": True,
        }
    )

    tool_events = [
        e.data for e in events if e.topic == "chat" and e.data.get("type") == "chat_tool_status"
    ]
    assert len(tool_events) == 3

    start_ev, update_ev, end_ev = tool_events
    assert start_ev["tool_call_id"] == "tc-100"
    assert start_ev["tool"] == "bash"
    assert start_ev["status"] == "running"
    assert len(start_ev["args_preview"]) <= MAX_TOOL_ARGS_PREVIEW_CHARS
    assert "topsecret_999" not in start_ev["args_preview"]
    assert "Bearer [REDACTED]" in start_ev["args_preview"]

    assert update_ev["tool_call_id"] == "tc-100"
    assert update_ev["tool"] == "bash"
    assert update_ev["status"] == "running"
    assert len(update_ev["partial_output"]) <= MAX_TOOL_OUTPUT_PREVIEW_CHARS
    assert "hf_AbCdEfGhIjKlMnOp" not in update_ev["partial_output"]
    assert "[REDACTED]" in update_ev["partial_output"]

    assert end_ev["tool_call_id"] == "tc-100"
    assert end_ev["tool"] == "bash"
    assert end_ev["status"] == "error"
    assert isinstance(end_ev["duration_ms"], int) and end_ev["duration_ms"] >= 30
    assert len(end_ev["result_preview"]) <= MAX_TOOL_OUTPUT_PREVIEW_CHARS
    assert "my_db_pass" not in end_ev["result_preview"]
    assert "password=[REDACTED]" in end_ev["result_preview"]
    assert "tc-100" not in ctrl._tool_start_times


@pytest.mark.asyncio
async def test_live_trace_end_to_end_turn_reset_and_sessions_sse(tmp_path: Path) -> None:
    mock_rpc = tmp_path / "mock_trace_omp.py"
    mock_rpc.write_text(
        """#!/usr/bin/env python3
import json, sys, time

print(json.dumps({"type": "ready", "protocolVersion": 1}), flush=True)
turn_no = 0
for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    cmd = json.loads(line)
    if cmd.get("type") == "prompt":
        turn_no += 1
        req_id = cmd.get("id")
        print(json.dumps({
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": f"Turn {turn_no} reasoning sk-proj-secret1234567890"},
        }), flush=True)
        print(json.dumps({
            "type": "tool_execution_start",
            "toolCallId": f"tc-{turn_no}",
            "toolName": "read",
            "args": {"path": "/tmp/demo.txt", "token": "tok_secret_9"},
        }), flush=True)
        time.sleep(0.015)
        print(json.dumps({
            "type": "tool_execution_update",
            "toolCallId": f"tc-{turn_no}",
            "toolName": "read",
            "partialResult": "partial line 1",
        }), flush=True)
        print(json.dumps({
            "type": "tool_execution_end",
            "toolCallId": f"tc-{turn_no}",
            "toolName": "read",
            "result": {"content": [{"type": "text", "text": f"read ok {turn_no}"}]},
            "isError": False,
        }), flush=True)
        print(json.dumps({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": f"Reply {turn_no}"},
        }), flush=True)
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"Reply {turn_no}"}]},
        }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": req_id, "status": "completed"}), flush=True)
""",
        encoding="utf-8",
    )

    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)
    ctrl = _make_controller(
        tmp_path,
        bus=bus,
        cmd_override=[sys.executable, "-u", str(mock_rpc)],
    )
    try:
        # Turn 1
        reply1 = await ctrl.handle_turn(ChatTurnInput(source_channel="ui", text="first"))
        assert reply1 == "Reply 1"

        # Fill thinking cap artificially, then verify Turn 2 resets accumulator cleanly
        ctrl._turn_thinking_chars = MAX_THINKING_TURN_CHARS
        events_before_t2 = len(events)

        reply2 = await ctrl.handle_turn(ChatTurnInput(source_channel="ui", text="second"))
        assert reply2 == "Reply 2"

        t2_events = events[events_before_t2:]
        t2_thinking = [
            e.data
            for e in t2_events
            if e.topic == "chat" and e.data.get("type") == "chat_thinking_delta"
        ]
        assert len(t2_thinking) == 1
        assert "Turn 2 reasoning [REDACTED]" in t2_thinking[0]["delta"]
        assert "sk-proj-secret1234567890" not in t2_thinking[0]["delta"]

        t2_tools = [
            e.data
            for e in t2_events
            if e.topic == "chat" and e.data.get("type") == "chat_tool_status"
        ]
        assert [t["status"] for t in t2_tools] == ["running", "running", "done"]
        assert t2_tools[0]["tool_call_id"] == "tc-2"
        assert "tok_secret_9" not in t2_tools[0]["args_preview"]
        assert t2_tools[1]["partial_output"] == "partial line 1"
        assert t2_tools[2]["result_preview"] == "read ok 2"
        assert isinstance(t2_tools[2]["duration_ms"], int) and t2_tools[2]["duration_ms"] >= 0

        # Lightweight sessions SSE emitted busy -> idle transitions
        sess_events = [e.data for e in events if e.topic == "sessions"]
        assert any(s.get("name") == "principal-chat" and s.get("busy") is True for s in sess_events)
        assert any(
            s.get("name") == "principal-chat" and s.get("busy") is False for s in sess_events
        )
    finally:
        await ctrl.stop()


def test_format_tool_args_preview_and_redact_scrub_json_wrapped_kv_secrets() -> None:
    """Audit P1 #1: JSON strings starting with KEY=VALUE must never bypass secret redaction."""
    cases = [
        (
            {"command": "PRINCIPAL_GATEWAY_TOKEN=supersecret12345 curl http://127.0.0.1:22085"},
            "supersecret12345",
            "PRINCIPAL_GATEWAY_TOKEN=[REDACTED]",
        ),
        (
            {"command": "PASSWORD=my_secret_pw psql -U mypai"},
            "my_secret_pw",
            "PASSWORD=[REDACTED]",
        ),
        (
            {"content": "secret_key=abcdef123456\nother=ok"},
            "abcdef123456",
            "secret_key=[REDACTED]",
        ),
    ]
    for args, leaked, expected in cases:
        preview = format_tool_args_preview(args)
        assert leaked not in preview, f"Leaked {leaked!r} in preview: {preview!r}"
        assert expected in preview, f"Expected {expected!r} in preview: {preview!r}"

    # Direct redact_trace_preview() on already-serialized JSON strings must also redact cleanly
    raw_json_cases = [
        (
            '{"command": "PRINCIPAL_GATEWAY_TOKEN=supersecret12345 curl http://127.0.0.1"}',
            "supersecret12345",
            "PRINCIPAL_GATEWAY_TOKEN=[REDACTED]",
        ),
        (
            '{"command": "PASSWORD=my_secret_pw psql"}',
            "my_secret_pw",
            "PASSWORD=[REDACTED]",
        ),
        (
            '{"content": "secret_key=abcdef123456\\nother=ok"}',
            "abcdef123456",
            "secret_key=[REDACTED]",
        ),
    ]
    for raw_json, leaked, expected in raw_json_cases:
        scrubbed = redact_trace_preview(raw_json)
        assert leaked not in scrubbed, f"Leaked {leaked!r} in direct JSON: {scrubbed!r}"
        assert expected in scrubbed, f"Expected {expected!r} in direct JSON: {scrubbed!r}"


def test_redact_trace_preview_kpxc_uri_clean_and_idempotent() -> None:
    """Audit P3 #7: kpxc:// URIs must redact cleanly to kpxc://[REDACTED] without bracket mangling."""
    for sample, expected in (
        ("kpxc://mypai/imap/password", "kpxc://[REDACTED]"),
        ("?kpxc://mypai/imap/password", "?kpxc://[REDACTED]"),
        ('{"uri": "kpxc://mypai/imap/password"}', '{"uri": "kpxc://[REDACTED]"}'),
    ):
        once = redact_trace_preview(sample)
        assert once == expected, f"Unexpected kpxc redaction: {once!r}"
        assert "kpxc:[REDACTED]]" not in once
        assert "]]" not in once
        # Strictly idempotent on repeated calls
        assert redact_trace_preview(once) == once

    preview = format_tool_args_preview({"uri": "kpxc://mypai/imap/password"})
    assert preview == '{"uri": "kpxc://[REDACTED]"}'


def test_redact_trace_preview_and_thinking_delta_resist_redos_within_50ms(tmp_path: Path) -> None:
    """Audit P1 #2: 32k adversarial ReDoS inputs and oversized thinking frames stay < 50ms."""
    adversarial_inputs = [
        ("url_creds_32k", "https://" + ("a" * 32_000) + ":" + ("b" * 32_000)),
        ("kv_prefix_32k", ("a" * 32_000) + "password=secret"),
        ("kv_unclosed_quote_32k", 'password="' + ("a" * 32_000)),
        ("cli_unclosed_quote_32k", '--token "' + ("a" * 32_000)),
        ("cli_dashes_32k", "--" * 16_000),
        ("pem_header_32k", "-----BEGIN " + ("A" * 32_000)),
    ]
    for label, payload in adversarial_inputs:
        t0 = time.perf_counter()
        out = redact_trace_preview(payload)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 50.0, f"{label} took {elapsed_ms:.1f}ms (expected < 50ms)"
        if label in ("kv_unclosed_quote_32k", "cli_unclosed_quote_32k"):
            assert "[REDACTED]" in out

    # Oversized thinking delta in _handle_rpc_frame is pre-bounded before redaction
    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)
    ctrl = _make_controller(tmp_path, bus=bus)
    huge_thinking = "https://" + ("a" * 32_000) + ":" + ("b" * 32_000)
    t0 = time.perf_counter()
    ctrl._handle_rpc_frame(
        {
            "type": "message_update",
            "assistantMessageEvent": {"type": "thinking_delta", "delta": huge_thinking},
        }
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert elapsed_ms < 50.0, f"huge thinking frame took {elapsed_ms:.1f}ms (expected < 50ms)"
    emitted = "".join(
        str(e.data["delta"])
        for e in events
        if e.topic == "chat" and e.data.get("type") == "chat_thinking_delta"
    )
    assert len(emitted) <= 8_192
