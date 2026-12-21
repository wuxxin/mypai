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
    SIGNAL_POLL_MAX_OPTION_UTF16,
    SIGNAL_POLL_MAX_OPTIONS,
    SIGNAL_POLL_MAX_QUESTION_UTF16,
    SignalChannel,
    _utf16_len,
    chunk_message,
    parse_markdown_to_signal_styles,
    parse_signal_envelope,
    prepare_signal_poll,
    sanitize_signal_text,
    validate_signal_text_styles,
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


def _assert_all_styles_within_utf16_bounds(
    plain: str, styles: list[str]
) -> list[tuple[int, int, str, str]]:
    """Verify signal-cli 0.14.11 (#2167) UTF-16 code-unit bounds and decode exact styled slices."""
    u16 = plain.encode("utf-16-le")
    total_u16 = len(u16) // 2
    decoded: list[tuple[int, int, str, str]] = []
    for entry in styles:
        start_s, len_s, style = entry.split(":", 2)
        start, length = int(start_s), int(len_s)
        assert start >= 0
        assert length > 0
        assert start + length <= total_u16, f"{entry} exceeds UTF-16 length {total_u16}"
        sub = u16[start * 2 : (start + length) * 2].decode("utf-16-le")
        decoded.append((start, length, style, sub))
    return decoded


def test_signal_styles_utf16_multibyte_zwj_flags_and_sanitize() -> None:
    """Regression suite for signal-cli 0.14.11 (#2167) UTF-16 offset validation."""
    # sanitize_signal_text replaces U+25C6 (1 UTF-16 unit) with 💎 (2 UTF-16 units) before styling
    raw = sanitize_signal_text(
        "◆ **Familie 👨‍👩‍👧‍👦** · Flagge 🇩🇪 *Übersicht* · Keycap 1️⃣ ~~alt~~ · "
        "`e\u0301 日本語 👩‍💻` · ||geheim 🔒||"
    )
    assert raw.startswith("💎 ")
    plain, styles = parse_markdown_to_signal_styles(raw)
    assert styles == validate_signal_text_styles(plain, styles)
    decoded = _assert_all_styles_within_utf16_bounds(plain, styles)
    by_style = {(style, sub) for _, _, style, sub in decoded}
    assert ("BOLD", "Familie 👨‍👩‍👧‍👦") in by_style
    assert ("ITALIC", "Übersicht") in by_style
    assert ("STRIKETHROUGH", "alt") in by_style
    assert ("MONOSPACE", "e\u0301 日本語 👩‍💻") in by_style
    assert ("SPOILER", "geheim 🔒") in by_style

    # Nested styles with surrogate-pair emojis and fenced code blocks
    nested = "**Header 🚀 ||hidden 🇩🇪||** and\n```py\nmsg = '👨‍👩‍👧‍👦'\n```"
    p_nest, s_nest = parse_markdown_to_signal_styles(nested)
    dec_nest = _assert_all_styles_within_utf16_bounds(p_nest, s_nest)
    nest_pairs = {(style, sub) for _, _, style, sub in dec_nest}
    assert ("BOLD", "Header 🚀 hidden 🇩🇪") in nest_pairs
    assert ("SPOILER", "hidden 🇩🇪") in nest_pairs
    assert ("MONOSPACE", "msg = '👨‍👩‍👧‍👦'") in nest_pairs

    # Multi-chunk messages preserve valid UTF-16 style bounds on every chunk
    long_md = "\n\n".join(f"🚀 **Abschnitt {i} (🇩🇪)** mit `code_{i}`" for i in range(40))
    chunks = chunk_message(sanitize_signal_text(long_md), max_chars=400)
    assert len(chunks) >= 3
    for chunk in chunks:
        c_plain, c_styles = parse_markdown_to_signal_styles(chunk)
        assert c_styles == validate_signal_text_styles(c_plain, c_styles)
        _assert_all_styles_within_utf16_bounds(c_plain, c_styles)


def test_validate_signal_text_styles_drops_out_of_bounds_and_malformed() -> None:
    # "🚀a" has UTF-16 length 3 (2 + 1)
    styles = [
        "0:3:BOLD",  # valid
        "2:1:ITALIC",  # valid
        "0:4:BOLD",  # OOB (#2167)
        "3:1:BOLD",  # OOB (#2167)
        "4:0:BOLD",  # OOB + zero length (#2167)
        "-1:2:BOLD",  # negative start
        "0:0:BOLD",  # zero length
        "0:2:UNDERLINE",  # unknown style
        "bad:fmt",  # malformed
    ]
    assert validate_signal_text_styles("🚀a", styles) == ["0:3:BOLD", "2:1:ITALIC"]


def test_prepare_signal_poll_validation_and_utf16_clamping() -> None:
    """Regression suite for signal-cli 0.14.11 (#2174) poll question/option validation."""
    # Exact 200 UTF-16 code units with surrogate-pair emojis (100 * 2 = 200) passes untouched
    exact_q = "🚀" * 100
    assert _utf16_len(exact_q) == SIGNAL_POLL_MAX_QUESTION_UTF16
    q_ok, opts_ok = prepare_signal_poll(exact_q, ["Yes ✅", "No ❌"])
    assert q_ok == exact_q
    assert opts_ok == ["Yes ✅", "No ❌"]

    # 101 emojis = 202 UTF-16 units (> 200): truncated cleanly without splitting surrogate pairs
    over_q = "🚀" * 101
    q_trunc, _ = prepare_signal_poll(over_q, ["A", "B"])
    assert _utf16_len(q_trunc) <= SIGNAL_POLL_MAX_QUESTION_UTF16
    assert q_trunc.endswith("…")
    q_trunc.encode("utf-16-le")  # valid UTF-16 (no lone surrogate)

    # Leading ◆ sanitized to 💎 (expands 1 -> 2 UTF-16 units) before length check
    diamond_q = "◆" + ("a" * 199)
    q_dia, _ = prepare_signal_poll(diamond_q, ["A", "B"])
    assert q_dia.startswith("💎")
    assert _utf16_len(q_dia) <= SIGNAL_POLL_MAX_QUESTION_UTF16

    # Option > 100 UTF-16 units with emojis truncated cleanly; >10 options capped; blanks dropped
    over_opt = "🔥" * 55  # 110 UTF-16 units
    many_opts = [over_opt, "   ", *[f"Opt {i}" for i in range(12)]]
    _, clean_opts = prepare_signal_poll("Pick one", many_opts)
    assert len(clean_opts) == SIGNAL_POLL_MAX_OPTIONS
    assert _utf16_len(clean_opts[0]) <= SIGNAL_POLL_MAX_OPTION_UTF16
    assert clean_opts[0].endswith("…")

    # Blank question or < 2 non-empty options rejected cleanly before hitting signal-cli
    with pytest.raises(ValueError, match="question"):
        prepare_signal_poll("   ", ["A", "B"])
    with pytest.raises(ValueError, match="at least 2"):
        prepare_signal_poll("Valid?", ["Only one", "   "])


def test_parse_envelope_is_unidentified_sender_propagation() -> None:
    """signal-cli 0.14.11 (#2172) includes isUnidentifiedSender in receive envelopes."""
    ev_true = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 3001,
                "isUnidentifiedSender": True,
                "dataMessage": {"timestamp": 3001, "message": "sealed"},
            }
        },
        owner_uuid=OWNER,
    )
    assert ev_true is not None
    assert ev_true.is_unidentified_sender is True

    ev_false = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 3002,
                "isUnidentifiedSender": False,
                "dataMessage": {
                    "timestamp": 3002,
                    "reaction": {"emoji": "👍", "targetSentTimestamp": 3001},
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert ev_false is not None
    assert ev_false.is_unidentified_sender is False

    ev_absent = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 3003,
                "dataMessage": {"timestamp": 3003, "message": "legacy"},
            }
        },
        owner_uuid=OWNER,
    )
    assert ev_absent is not None
    assert ev_absent.is_unidentified_sender is None


@pytest.mark.asyncio
async def test_signal_sse_preconnect_replay_and_dedup() -> None:
    """Verify signal-cli 0.14.11 (#2166) pre-connect SSE replay works with Last-Event-ID + DB dedup."""
    cfg = GatewayConfig(signal_owner_uuid=OWNER, signal_account="+43123456789")
    fake_db = _FakeDedupDB()
    received: list[InboundEvent] = []

    async def on_event(ev: InboundEvent) -> None:
        received.append(ev)

    seen_last_event_ids: list[str | None] = []
    attempt = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        attempt["n"] += 1
        seen_last_event_ids.append(request.headers.get("last-event-id"))
        if attempt["n"] == 1:
            body = (
                "id: 1\n"
                'data: {"envelope":{"sourceUuid":"'
                + OWNER
                + '","timestamp":4001,"isUnidentifiedSender":true,'
                '"dataMessage":{"timestamp":4001,"message":"before-disconnect"}}}\n\n'
            )
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=body)
        # Reconnect replay from signal-cli 0.14.11 pre-connect buffer: replays event 1 + new event 2
        body = (
            "id: 1\n"
            'data: {"envelope":{"sourceUuid":"'
            + OWNER
            + '","timestamp":4001,"isUnidentifiedSender":true,'
            '"dataMessage":{"timestamp":4001,"message":"before-disconnect"}}}\n\n'
            "id: 2\n"
            'data: {"envelope":{"sourceUuid":"'
            + OWNER
            + '","timestamp":4002,"isUnidentifiedSender":true,'
            '"dataMessage":{"timestamp":4002,"message":"buffered-during-restart"}}}\n\n'
        )
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, text=body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    cfg.sse_reconnect_min_seconds = 0.01
    ch = SignalChannel(cfg, cast(Any, fake_db), on_event, http_client=client)
    task = asyncio.create_task(ch._sse_loop())
    try:
        for _ in range(50):
            if len(received) >= 2:
                break
            await asyncio.sleep(0.01)
    finally:
        ch._stop_event.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await client.aclose()

    assert len(seen_last_event_ids) >= 2
    assert seen_last_event_ids[0] is None
    assert seen_last_event_ids[1] == "1"
    assert [ev.text for ev in received] == ["before-disconnect", "buffered-during-restart"]
    assert all(ev.is_unidentified_sender is True for ev in received)
