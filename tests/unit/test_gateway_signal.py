"""Unit tests for pure signal-cli JSON-RPC SignalChannel, UTF-16 textStyle parser, and SSE parsing."""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.channels.base import InboundAttachment, InboundEvent
from mypai.gateway.channels.signal import (
    SignalChannel,
    chunk_message,
    parse_markdown_to_signal_styles,
    parse_signal_envelope,
    sanitize_signal_text,
)
from mypai.gateway.config import GatewayConfig

OWNER = "11111111-2222-3333-4444-555555555555"


def test_parse_envelope_allowlist_and_drops() -> None:
    # Unknown sender dropped (including read receipt from unknown sender)
    assert (
        parse_signal_envelope(
            {
                "envelope": {
                    "sourceUuid": "99999999-9999-9999-9999-999999999999",
                    "timestamp": 1000,
                    "dataMessage": {"timestamp": 1000, "message": "hi"},
                }
            },
            owner_uuid=OWNER,
        )
        is None
    )
    assert (
        parse_signal_envelope(
            {
                "envelope": {
                    "sourceUuid": "99999999-9999-9999-9999-999999999999",
                    "timestamp": 1000,
                    "receiptMessage": {"isRead": True, "timestamps": [1234]},
                }
            },
            owner_uuid=OWNER,
        )
        is None
    )

    # Group message dropped
    assert (
        parse_signal_envelope(
            {
                "envelope": {
                    "sourceUuid": OWNER,
                    "timestamp": 1001,
                    "dataMessage": {
                        "timestamp": 1001,
                        "message": "hi group",
                        "groupInfo": {"groupId": "abc"},
                    },
                }
            },
            owner_uuid=OWNER,
        )
        is None
    )

    # Typing, story, and non-read (delivery) receipt dropped
    for kind, body in (
        ("typingMessage", {"action": "STARTED"}),
        ("storyMessage", {"x": 1}),
        ("receiptMessage", {"isDelivery": True, "isRead": False, "timestamps": [1002]}),
    ):
        assert (
            parse_signal_envelope(
                {"envelope": {"sourceUuid": OWNER, "timestamp": 1002, kind: body}},
                owner_uuid=OWNER,
            )
            is None
        )

    # Self-echo dropped
    assert (
        parse_signal_envelope(
            {
                "envelope": {
                    "sourceUuid": OWNER,
                    "timestamp": 1003,
                    "dataMessage": {"timestamp": 1003, "message": "echo"},
                }
            },
            owner_uuid=OWNER,
            own_sent_timestamps={1003},
        )
        is None
    )


def test_parse_envelope_reaction_quote_read_receipt_previews_and_mentions() -> None:
    rx = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 2000,
                "dataMessage": {
                    "timestamp": 2000,
                    "reaction": {"emoji": "👍", "targetSentTimestamp": 1500, "isRemove": False},
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert rx is not None
    assert rx.event_kind == "reaction"
    assert rx.reaction_emoji == "👍"
    assert rx.reaction_target_ts == 1500

    qt = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 2001,
                "dataMessage": {
                    "timestamp": 2001,
                    "message": "yes ship it https://example.org",
                    "quote": {"id": 1500, "text": "Approve deploy?"},
                    "previews": [
                        {
                            "url": "https://example.org",
                            "title": "Example",
                            "description": "Demo link",
                        }
                    ],
                    "mentions": [
                        {
                            "name": "Principal",
                            "uuid": OWNER,
                            "start": 0,
                            "length": 1,
                        }
                    ],
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert qt is not None
    assert qt.event_kind == "message"
    assert qt.quote_target_ts == 1500
    assert qt.text == "yes ship it https://example.org"
    assert qt.previews == [
        {"url": "https://example.org", "title": "Example", "description": "Demo link"}
    ]
    assert qt.mentions == [{"name": "Principal", "uuid": OWNER, "start": 0, "length": 1}]

    # Inbound receiptMessage (isRead=True) -> read_receipt event
    rr = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 2010,
                "receiptMessage": {
                    "when": 2010,
                    "isDelivery": False,
                    "isRead": True,
                    "isViewed": False,
                    "timestamps": [1700000100, 1700000200],
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert rr is not None
    assert rr.event_kind == "read_receipt"
    assert rr.read_timestamps == [1700000100, 1700000200]

    # Multi-device syncMessage.readMessages -> read_receipt event
    sync_rr = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 2020,
                "syncMessage": {
                    "readMessages": [
                        {"senderUuid": OWNER, "timestamp": 1700000300},
                    ]
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert sync_rr is not None
    assert sync_rr.event_kind == "read_receipt"
    assert sync_rr.read_timestamps == [1700000300]


def test_parse_markdown_to_signal_styles_utf16_and_all_styles() -> None:
    # Plain text untouched
    assert parse_markdown_to_signal_styles("hello world") == ("hello world", [])
    assert parse_markdown_to_signal_styles("") == ("", [])

    # All 5 Signal textStyle types
    plain, styles = parse_markdown_to_signal_styles(
        "**bold** *italic* _under_ ~~strike~~ `code` ||secret||"
    )
    assert plain == "bold italic under strike code secret"
    assert "0:4:BOLD" in styles
    assert "5:6:ITALIC" in styles
    assert "12:5:ITALIC" in styles
    assert "18:6:STRIKETHROUGH" in styles
    assert "25:4:MONOSPACE" in styles
    assert "30:6:SPOILER" in styles

    # Multi-byte UTF-8 (umlauts, BMP symbols) + surrogate-pair emojis (2 UTF-16 units) + skin tones (4 UTF-16 units)
    # "🔴 " = 2 + 1 = 3 UTF-16 code units; "AP-3b7e⚡" = 7 + 1 = 8 UTF-16 code units
    p_emoji, s_emoji = parse_markdown_to_signal_styles("🔴 **AP-3b7e⚡** Über 👍🏻 **OK**")
    assert p_emoji == "🔴 AP-3b7e⚡ Über 👍🏻 OK"
    # Verify exact UTF-16 slicing matches intended substrings
    u16 = p_emoji.encode("utf-16-le")
    decoded_spans = []
    for entry in s_emoji:
        start_s, len_s, style = entry.split(":")
        st_u16, ln_u16 = int(start_s), int(len_s)
        sub = u16[st_u16 * 2 : (st_u16 + ln_u16) * 2].decode("utf-16-le")
        decoded_spans.append((st_u16, ln_u16, style, sub))
    assert (3, 8, "BOLD", "AP-3b7e⚡") in decoded_spans
    # "🔴 AP-3b7e⚡ Über 👍🏻 " -> 2+1 + 8 + 1 + 4 + 1 + 4 + 1 = 22
    assert (22, 2, "BOLD", "OK") in decoded_spans

    # Nested styles (italic wrapping inline code + surrogate emojis) and bold+italic
    p_nest, s_nest = parse_markdown_to_signal_styles("*React 👍/👎 or `/approve 3b7e`*")
    assert p_nest == "React 👍/👎 or /approve 3b7e"
    u16_nest = p_nest.encode("utf-16-le")
    nest_map = {
        style: u16_nest[int(st) * 2 : (int(st) + int(ln)) * 2].decode("utf-16-le")
        for st, ln, style in (x.split(":") for x in s_nest)
    }
    assert nest_map["ITALIC"] == "React 👍/👎 or /approve 3b7e"
    assert nest_map["MONOSPACE"] == "/approve 3b7e"

    p_bi, s_bi = parse_markdown_to_signal_styles("***urgent***")
    assert p_bi == "urgent"
    assert set(s_bi) == {"0:6:BOLD", "0:6:ITALIC"}

    # Fenced code block preserves markdown markers literally as MONOSPACE
    p_code, s_code = parse_markdown_to_signal_styles("Run:\n```python\nx = a * b_c\n```")
    assert p_code == "Run:\nx = a * b_c"
    assert s_code == ["5:11:MONOSPACE"]

    # snake_case identifiers and bullet stars are never mangled
    p_snake, s_snake = parse_markdown_to_signal_styles("* item one\nuse my_var_name here")
    assert p_snake == "* item one\nuse my_var_name here"
    assert s_snake == []


def test_chunk_message_preserves_code_fences() -> None:
    short = "hello world"
    assert chunk_message(short, 3500) == [short]
    assert sanitize_signal_text("◆\n\nHello") == "💎\n\nHello"
    assert sanitize_signal_text("  ◆ Hello") == "  💎 Hello"
    assert sanitize_signal_text("Hello ◆ mid-text") == "Hello ◆ mid-text"

    long_code = "Intro\n\n```python\n" + ("print('hello world')\n" * 250) + "```\n\nOutro"
    chunks = chunk_message(long_code, 1000)
    assert len(chunks) >= 3
    for idx, chunk in enumerate(chunks, start=1):
        assert chunk.startswith(f"[{idx}/{len(chunks)}]\n")
        assert len(chunk) <= 1020
        assert chunk.count("```") % 2 == 0


class _FakeDedupDB:
    def __init__(self) -> None:
        self.inbound: set[tuple[str, str, int, str]] = set()
        self.outbound: dict[str, dict[str, Any]] = {}

    async def record_inbound_dedup(
        self, channel: str, sender_id: str, envelope_ts: int, event_kind: str
    ) -> bool:
        key = (channel, sender_id, envelope_ts, event_kind)
        if key in self.inbound:
            return False
        self.inbound.add(key)
        return True

    async def check_outbound_idempotency(self, key: str) -> dict[str, Any] | None:
        return self.outbound.get(key)

    async def save_outbound_idempotency(
        self, key: str, channel: str, sent_ts: int | None, _ttl: int
    ) -> None:
        self.outbound[key] = {"idempotency_key": key, "channel": channel, "sent_ts": sent_ts}


@pytest.mark.asyncio
async def test_signal_channel_dedup_and_outbound_idempotency() -> None:
    sent_payloads: list[dict[str, Any]] = []
    ts_counter = 5000

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ts_counter
        assert request.url.path == "/api/v1/rpc"
        rpc = json.loads(request.content.decode())
        ts_counter += 1
        sent_payloads.append(rpc)
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": rpc["id"], "result": {"timestamp": ts_counter}},
        )

    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        signal_account="+43123456789",
        outbound_pace_seconds=0.0,
    )
    fake_db = _FakeDedupDB()
    received: list[InboundEvent] = []

    async def on_event(ev: InboundEvent) -> None:
        received.append(ev)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ch = SignalChannel(cfg, cast(Any, fake_db), on_event, http_client=client)
    ch._sender_task = asyncio.create_task(ch._outbound_worker())
    try:
        # Inbound SSE replay dedup
        raw = {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 9001,
                "dataMessage": {"timestamp": 9001, "message": "hello"},
            }
        }
        assert await ch.handle_raw_envelope(raw) is True
        assert await ch.handle_raw_envelope(raw) is False
        assert len(received) == 1

        # Outbound Idempotency-Key dedup via JSON-RPC send
        r1 = await ch.send_message("alert 1", idempotency_key="alert-key-1")
        r2 = await ch.send_message("alert 1", idempotency_key="alert-key-1")
        assert r1.deduplicated is False
        assert r2.deduplicated is True
        assert r1.sent_ts == r2.sent_ts
        assert len(sent_payloads) == 1
        assert sent_payloads[0]["method"] == "send"
        assert sent_payloads[0]["params"]["message"] == "alert 1"
    finally:
        await ch.stop()
        await client.aclose()


@pytest.mark.asyncio
async def test_signal_channel_all_jsonrpc_methods_and_rich_send_params(tmp_path: Path) -> None:
    calls: list[dict[str, Any]] = []
    ts_counter = 1700005000000

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal ts_counter
        assert request.method == "POST"
        assert str(request.url) == "http://127.0.0.1:20888/api/v1/rpc"
        rpc = json.loads(request.content.decode())
        calls.append(rpc)
        method = rpc["method"]
        if method == "listAccounts":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "result": [{"number": None, "aci": "aci-numberless-1"}],
                },
            )
        if method == "getAttachment":
            raw_b64 = base64.b64encode(b"hello-attachment-bytes").decode("ascii")
            return httpx.Response(
                200, json={"jsonrpc": "2.0", "id": rpc["id"], "result": {"data": raw_b64}}
            )
        ts_counter += 1
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": rpc["id"], "result": {"timestamp": ts_counter}},
        )

    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        signal_account="",  # triggers listAccounts ACI discovery
        outbound_pace_seconds=0.0,
    )
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    ch = SignalChannel(cfg, None, lambda _e: asyncio.sleep(0), http_client=client)  # type: ignore[arg-type]
    ch._sender_task = asyncio.create_task(ch._outbound_worker())

    att_file = tmp_path / "my report;v1.png"
    att_file.write_bytes(b"\x89PNG\r\n\x1a\npng-data")
    thumb_file = tmp_path / "thumb.png"
    thumb_file.write_bytes(b"\x89PNG\r\n\x1a\nthumb-data")

    try:
        # 1. Rich send with styled markdown, RFC 2397 attachment, link preview, quote, native flags
        res = await ch.send_message(
            "🚀 **Deployed** successfully",
            attachments=[str(att_file)],
            quote_ts=1700001111111,
            quote_author=OWNER,
            quote_message="Deploy now?",
            text_mode="styled",
            link_preview={
                "url": "https://example.org/deploy",
                "title": "Deploy #42",
                "description": "All checks green",
                "image": str(thumb_file),
            },
            voice_note=True,
            view_once=True,
            no_urgent=True,
            attachment_dimensions=["720x480"],
        )
        assert res.sent_ts is not None
        assert cfg.signal_account == "aci-numberless-1"

        assert calls[0]["method"] == "listAccounts"
        send_rpc = calls[1]
        assert send_rpc["method"] == "send"
        p = send_rpc["params"]
        assert p["account"] == "aci-numberless-1"
        assert p["recipient"] == [OWNER]
        assert p["message"] == "🚀 Deployed successfully\nhttps://example.org/deploy"
        assert p["textStyle"] == ["3:8:BOLD"]
        assert p["voiceNote"] is True
        assert p["viewOnce"] is True
        assert p["noUrgent"] is True
        assert p["quoteTimestamp"] == 1700001111111
        assert p["quoteAuthor"] == OWNER
        assert p["quoteMessage"] == "Deploy now?"
        assert p["attachmentDimensions"] == ["720x480"]
        assert len(p["attachments"]) == 1
        assert p["attachments"][0].startswith("data:image/png;filename=my_report_v1.png;base64,")
        assert p["previewUrl"] == "https://example.org/deploy"
        assert p["previewTitle"] == "Deploy #42"
        assert p["previewDescription"] == "All checks green"
        assert p["previewImage"].startswith("data:image/png;filename=thumb.png;base64,")

        # 2. In-place edit (editTimestamp)
        edit_res = await ch.send_message(
            "✅ **Approved** via UI",
            edit_timestamp=res.sent_ts,
            text_mode="styled",
        )
        assert edit_res.sent_ts is not None
        edit_params = calls[-1]["params"]
        assert edit_params["editTimestamp"] == res.sent_ts
        assert edit_params["message"] == "✅ Approved via UI"
        assert edit_params["textStyle"] == ["2:8:BOLD"]

        # 3. sendReaction, remove_reaction, sendTyping, sendReceipt, remoteDelete, getAttachment, polls
        await ch.send_reaction("👍", 111)
        assert calls[-1]["method"] == "sendReaction"
        assert calls[-1]["params"]["emoji"] == "👍"
        assert "remove" not in calls[-1]["params"]

        await ch.remove_reaction("👍", 111)
        assert calls[-1]["method"] == "sendReaction"
        assert calls[-1]["params"]["remove"] is True

        await ch.send_typing(active=True)
        assert calls[-1]["method"] == "sendTyping"
        assert "stop" not in calls[-1]["params"]

        await ch.send_typing(active=False)
        assert calls[-1]["method"] == "sendTyping"
        assert calls[-1]["params"]["stop"] is True

        await ch.send_read_receipt(222)
        assert calls[-1]["method"] == "sendReceipt"
        assert calls[-1]["params"] == {
            "account": "aci-numberless-1",
            "recipient": OWNER,
            "targetTimestamp": [222],
            "type": "read",
        }

        assert await ch.remote_delete(333) is True
        assert calls[-1]["method"] == "remoteDelete"
        assert calls[-1]["params"]["targetTimestamp"] == 333

        blob = await ch.download_attachment(
            InboundAttachment(attachment_id="att-99", content_type="application/octet-stream")
        )
        assert blob == b"hello-attachment-bytes"
        assert calls[-1]["method"] == "getAttachment"
        assert calls[-1]["params"] == {
            "account": "aci-numberless-1",
            "id": "att-99",
            "recipient": OWNER,
        }

        poll_res = await ch.send_poll("Lunch?", ["Pizza", "Sushi"], allow_multiple=False)
        assert poll_res.sent_ts is not None
        assert calls[-1]["method"] == "sendPollCreate"
        assert calls[-1]["params"]["noMulti"] is True

        await ch.terminate_poll(poll_res.sent_ts)
        assert calls[-1]["method"] == "sendPollTerminate"
        assert calls[-1]["params"]["pollTimestamp"] == poll_res.sent_ts
    finally:
        await ch.stop()
        await client.aclose()
