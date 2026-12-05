"""Unit tests for SignalChannel envelope parsing, allowlist, chunking, retry, and dedup."""

from __future__ import annotations

import json
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.channels.base import InboundEvent
from mypai.gateway.channels.signal import (
    SignalChannel,
    chunk_message,
    parse_signal_envelope,
    sanitize_signal_text,
)
from mypai.gateway.config import GatewayConfig

OWNER = "11111111-2222-3333-4444-555555555555"


def test_parse_envelope_allowlist_and_drops() -> None:
    # Unknown sender dropped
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

    # Typing / receipt / story dropped
    for kind in ("typingMessage", "receiptMessage", "storyMessage"):
        assert (
            parse_signal_envelope(
                {"envelope": {"sourceUuid": OWNER, "timestamp": 1002, kind: {"x": 1}}},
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


def test_parse_envelope_reaction_and_quote() -> None:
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
                    "message": "yes ship it",
                    "quote": {"id": 1500, "text": "Approve deploy?"},
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert qt is not None
    assert qt.event_kind == "message"
    assert qt.quote_target_ts == 1500
    assert qt.text == "yes ship it"


def test_chunk_message_preserves_code_fences() -> None:
    short = "hello world"
    assert chunk_message(short, 3500) == [short]
    assert sanitize_signal_text("◆\n\nHello") == "🔹\n\nHello"
    assert sanitize_signal_text("  ◆ Hello") == "  🔹 Hello"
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
        ts_counter += 1
        sent_payloads.append(json.loads(request.content.decode()))
        return httpx.Response(201, json={"timestamp": ts_counter})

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
    # Start outbound worker only (no live SSE needed)
    import asyncio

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

        # Outbound Idempotency-Key dedup
        r1 = await ch.send_message("alert 1", idempotency_key="alert-key-1")
        r2 = await ch.send_message("alert 1", idempotency_key="alert-key-1")
        assert r1.deduplicated is False
        assert r2.deduplicated is True
        assert r1.sent_ts == r2.sent_ts
        assert len(sent_payloads) == 1
    finally:
        await ch.stop()
        await client.aclose()
