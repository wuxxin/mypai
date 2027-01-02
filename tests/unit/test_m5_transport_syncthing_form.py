"""Phase 5 M5 unit & regression tests: Syncthing watcher, Signal transport/polls, omp formDialog RPC bridge."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.asks import AskService
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.channels.signal import SignalChannel
from mypai.gateway.chat import PrincipalChatController
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.form_bridge import (
    build_form_data,
    build_ui_cancel_response,
    build_ui_data_response,
    parse_omp_form_html,
)
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.media import MediaPipeline
from mypai.gateway.presence import PrincipalPresenceState
from mypai.ingest.settle import is_ignored_ingest_path
from mypai.ingest.watcher import InstantDropWatcher, WatchedRoot


class _FakeChannel:
    name = "signal"

    def __init__(self, *, remote_delete_ok: bool = True) -> None:
        self.sent: list[dict[str, Any]] = []
        self.reactions: list[tuple[str, int]] = []
        self.polls: list[dict[str, Any]] = []
        self.terminated: list[int] = []
        self.remote_deleted: list[int] = []
        self._remote_delete_ok = remote_delete_ok
        self._ts = 1700001000000

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(
        self,
        text: str,
        *,
        attachments: list[str] | None = None,
        quote_ts: int | None = None,
        quote_author: str | None = None,
        quote_message: str | None = None,
        idempotency_key: str | None = None,
        text_mode: str = "normal",
        edit_timestamp: int | None = None,
        link_preview: dict[str, Any] | None = None,
        voice_note: bool = False,
        view_once: bool = False,
        no_urgent: bool = False,
        attachment_dimensions: list[str] | None = None,
    ) -> OutboundResult:
        self._ts += 1000
        self.sent.append(
            {
                "text": text,
                "attachments": attachments,
                "quote_ts": quote_ts,
                "text_mode": text_mode,
                "ts": self._ts,
            }
        )
        return OutboundResult(channel=self.name, sent_ts=self._ts)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        return None

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        self._ts += 1000
        self.polls.append(
            {"question": question, "options": options, "allow_multiple": allow_multiple}
        )
        return OutboundResult(channel=self.name, sent_ts=self._ts)

    async def terminate_poll(self, poll_ts: int) -> None:
        self.terminated.append(poll_ts)

    async def remote_delete(self, target_ts: int) -> bool:
        self.remote_deleted.append(target_ts)
        return self._remote_delete_ok

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        if attachment.local_path and attachment.local_path.is_file():
            return attachment.local_path.read_bytes()
        return b"mock-bytes"


class _FakeDedupDb:
    def __init__(self) -> None:
        self.seen: set[tuple[str, str, int, str]] = set()
        self.events: list[dict[str, Any]] = []
        self.pool = self  # simple stub for router/media calls

    async def record_inbound_dedup(
        self, channel: str, sender_id: str, envelope_ts: int, event_kind: str
    ) -> bool:
        key = (channel, sender_id, envelope_ts, event_kind)
        if key in self.seen:
            return False
        self.seen.add(key)
        return True

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        self.events.append(kwargs)
        return len(self.events)

    async def fetchval(self, *_args: Any, **_kwargs: Any) -> int:
        return 1

    async def fetch(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return []


class _FakeApprovals:
    async def get_pending_by_sent_ts(self, _ts: int) -> dict[str, Any] | None:
        return None

    async def list_active_pending(self) -> list[dict[str, Any]]:
        return []


class _FakeWorkflows:
    async def list_workflows(self) -> str:
        return ""

    async def trigger(self, name: str, args: str = "", attachments: Any = None) -> str:
        return f"{name}:{args}"

    async def active_runs(self) -> list[dict[str, Any]]:
        return []


class _FakeChat:
    def __init__(self, *, name: str = "principal-chat") -> None:
        self._name = name
        self.is_active = False
        self.is_busy = False
        self.last_inbound_envelope_ts: int | None = None
        self.turns: list[ChatTurnInput] = []
        self.follow_ups: list[str] = []
        self.steers: list[tuple[str, Any]] = []

    @property
    def state(self) -> str:
        return "active" if self.is_active else "idle"

    def status(self) -> dict[str, Any]:
        return {"name": self._name, "state": self.state, "active": self.is_active}

    def note_outbound_reply(self, _text: str, *, source: str = "principal-mcp") -> bool:
        return False

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        self.turns.append(turn)
        return None

    async def steer(self, text: str, attachments: Any = None) -> bool:
        self.steers.append((text, attachments))
        return True

    async def follow_up(self, text: str, attachments: Any = None) -> bool:
        self.follow_ups.append(text)
        return True

    async def abort(self) -> bool:
        return False

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        return {"closed": False, "reason": reason}

    async def reset_session(self) -> dict[str, Any]:
        return {"reset": True}


# ---------------------------------------------------------------------------
# 1. Syncthing Inbox Drop-Folder Watcher
# ---------------------------------------------------------------------------


def test_syncthing_ignored_paths(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    assert is_ignored_ingest_path(inbox / ".syncthing.note.pdf.tmp", inbox) is True
    assert is_ignored_ingest_path(inbox / "~syncthing~photo.jpg.tmp", inbox) is True
    assert is_ignored_ingest_path(inbox / "partial.part", inbox) is True
    assert is_ignored_ingest_path(inbox / "scratch.tmp", inbox) is True
    assert is_ignored_ingest_path(inbox / ".stfolder", inbox) is True
    assert is_ignored_ingest_path(inbox / ".stversions" / "old.txt", inbox) is True
    assert is_ignored_ingest_path(inbox / ".hidden", inbox) is True
    assert is_ignored_ingest_path(tmp_path / "outside.txt", inbox) is True
    assert is_ignored_ingest_path(inbox / "receipt.pdf", inbox) is False
    assert is_ignored_ingest_path(inbox / "sub" / "scan.png", inbox) is False


@pytest.mark.asyncio
async def test_syncthing_watermark_debounce_and_storm_cap(tmp_path: Path) -> None:
    inbox = tmp_path / "device_inbox"
    inbox.mkdir()
    old_file = inbox / "old_before_boot.txt"
    old_file.write_text("already here", encoding="utf-8")

    cfg = GatewayConfig(token_admin="tok")
    cfg.syncthing.enabled = True
    cfg.syncthing.inbox_dir = inbox
    cfg.syncthing.debounce_seconds = 0.02
    cfg.syncthing.storm_threshold_files = 3

    emitted: list[InboundEvent] = []
    storms: list[list[Path]] = []
    db = _FakeDedupDb()

    async def _on_event(ev: InboundEvent) -> None:
        emitted.append(ev)

    async def _on_storm(paths: list[Path]) -> None:
        storms.append(paths)

    watcher = InstantDropWatcher(
        cfg,
        cast(Any, db),
        _on_event,
        watch_roots=[WatchedRoot(path=inbox, root_kind="device_inbox")],
        on_storm=_on_storm,
        storm_cooldown_seconds=60.0,
        settle_seconds=0.02,
    )
    assert watcher.snapshot_watermark() == 1

    # Re-enqueueing old file with unchanged mtime must not emit
    watcher.enqueue_paths([old_file])
    await asyncio.sleep(0.04)
    assert emitted == []

    # Drop 2 fresh files + 1 ignored temp file -> coalesced into ONE InboundEvent with 2 attachments
    tmp_file = inbox / ".syncthing.invoice.pdf.tmp"
    tmp_file.write_bytes(b"partial")
    f1 = inbox / "invoice.pdf"
    f2 = inbox / "photo.png"
    f1.write_bytes(b"%PDF-1.4")
    f2.write_bytes(b"\x89PNG\r\n")
    watcher.enqueue_paths([tmp_file, f1, f2])
    for _ in range(20):
        if len(emitted) >= 1:
            break
        await asyncio.sleep(0.01)

    assert len(emitted) == 1
    assert emitted[0].channel == "syncthing"
    assert emitted[0].event_kind == "file"
    assert sorted(a.filename or "" for a in emitted[0].attachments) == ["invoice.pdf", "photo.png"]
    assert all(a.local_path is not None and a.local_path.is_file() for a in emitted[0].attachments)
    assert storms == []

    # Drop 4 fresh files (> threshold=3) -> triggers storm notice ONCE, emits 0 InboundEvents
    burst = []
    for i in range(4):
        p = inbox / f"bulk_{i}.txt"
        p.write_text(f"bulk {i}", encoding="utf-8")
        burst.append(p)
    watcher.enqueue_paths(burst)
    for _ in range(20):
        if len(storms) >= 1:
            break
        await asyncio.sleep(0.01)

    assert len(emitted) == 1
    assert len(storms) == 1
    assert len(storms[0]) == 4

    # A second storm within cooldown is suppressed (still 0 extra InboundEvents and 1 storm notice)
    burst2 = []
    for i in range(4, 8):
        p = inbox / f"bulk_{i}.txt"
        p.write_text(f"bulk {i}", encoding="utf-8")
        burst2.append(p)
    watcher.enqueue_paths(burst2)
    await asyncio.sleep(0.04)
    assert len(emitted) == 1
    assert len(storms) == 1

    # Modifying an already-watermarked file with newer mtime_ns DOES emit
    st = old_file.stat()
    os.utime(old_file, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    watcher.enqueue_paths([old_file])
    await asyncio.sleep(0.12)
    assert len(emitted) == 2
    assert emitted[1].attachments[0].filename == "old_before_boot.txt"


@pytest.mark.asyncio
async def test_router_handles_syncthing_file_without_signal_reactions(tmp_path: Path) -> None:
    cfg = GatewayConfig(token_admin="tok", inbox_dir=tmp_path / "staged")
    ch = _FakeChannel()
    db = _FakeDedupDb()
    media = MediaPipeline(cfg, None)
    chat = _FakeChat()
    presence = PrincipalPresenceState(cfg.presence)

    router = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, _FakeApprovals()),
        media,
        cast(Any, _FakeWorkflows()),
        cast(Any, chat),
        presence=presence,
    )

    drop_file = tmp_path / "note.txt"
    drop_file.write_text("hello from phone", encoding="utf-8")
    ev = InboundEvent(
        channel="syncthing",
        sender_id="syncthing:note.txt",
        envelope_ts=1700009999000,
        event_kind="file",
        attachments=[
            InboundAttachment(
                attachment_id="st-1",
                content_type="text/plain",
                filename="note.txt",
                size_bytes=drop_file.stat().st_size,
                local_path=drop_file,
            )
        ],
    )
    await router.handle_event(ev)

    # Must NOT record messenger input or send Signal reactions on synthetic ts
    assert presence.snapshot()["last_messenger_input_at"] is None
    assert ch.reactions == []
    assert len(ch.sent) == 1
    assert "Syncthing drop staged" in ch.sent[0]["text"]
    assert any(p.name.endswith("note.txt") for p in (tmp_path / "staged").iterdir())


@pytest.mark.asyncio
async def test_signal_account_autodiscovery_v0102_object_format() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/rpc":
            rpc = json.loads(request.content.decode("utf-8"))
            assert rpc["method"] == "listAccounts"
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": rpc["id"],
                    "result": [
                        {"number": "+436701950714", "aci": "45da7765-ce90-45a4-9033-6d3286f76cf3"}
                    ],
                },
            )
        return httpx.Response(404)

    cfg = GatewayConfig(token_admin="tok", signal_account="", signal_owner_uuid="owner-1")

    async def _on_ev(_ev: InboundEvent) -> None:
        return None

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ch = SignalChannel(cfg, None, _on_ev, http_client=client)
        acct = await ch._resolve_account_if_unset()
        assert acct == "+436701950714"
        assert cfg.signal_account == "+436701950714"


def test_signal_burst_auto_dnd_only_when_xyz_configured() -> None:
    from datetime import datetime, timedelta, timezone

    base = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)

    # Unconfigured (None) -> never triggers
    cfg_off = GatewayConfig(token_admin="tok")
    p_off = PrincipalPresenceState(cfg_off.presence)
    for i in range(10):
        assert p_off.record_messenger_outbound(now=base + timedelta(seconds=i)) is False
    assert p_off.is_messenger_silent(base + timedelta(seconds=10)) is False

    # Partially configured (missing dnd_minutes) -> still disabled (no implicit magic)
    cfg_partial = GatewayConfig(token_admin="tok")
    cfg_partial.presence.messenger_burst_dnd.max_messages = 2
    cfg_partial.presence.messenger_burst_dnd.window_minutes = 5.0
    p_partial = PrincipalPresenceState(cfg_partial.presence)
    for i in range(5):
        assert p_partial.record_messenger_outbound(now=base + timedelta(seconds=i)) is False
    assert p_partial.burst_dnd is False

    # All 3 configured: > 3 msgs in 2 min -> DND for 15 min
    cfg_on = GatewayConfig(token_admin="tok")
    cfg_on.presence.messenger_burst_dnd.max_messages = 3
    cfg_on.presence.messenger_burst_dnd.window_minutes = 2.0
    cfg_on.presence.messenger_burst_dnd.dnd_minutes = 15.0
    p_on = PrincipalPresenceState(cfg_on.presence)

    # First 3 messages within 2 minutes: NOT triggered (strictly > x)
    assert p_on.record_messenger_outbound(now=base + timedelta(seconds=10)) is False
    assert p_on.record_messenger_outbound(now=base + timedelta(seconds=20)) is False
    assert p_on.record_messenger_outbound(now=base + timedelta(seconds=30)) is False
    assert p_on.is_messenger_silent(base + timedelta(seconds=31)) is False

    # 4th message within 2 minutes -> triggers 15-min burst DND!
    assert p_on.record_messenger_outbound(now=base + timedelta(seconds=40)) is True
    assert p_on.burst_dnd is True
    assert p_on.is_messenger_silent(base + timedelta(minutes=5)) is True
    assert p_on.resolve_inform_target(urgency="normal", now=base + timedelta(minutes=5)) == (
        "attention_queue",
        "dnd_deferred",
    )
    assert p_on.resolve_interactive_target(now=base + timedelta(minutes=5)) == "attention_queue"
    # High-risk / alert still bypasses if high_risk_bypass_silent_hours=True
    assert p_on.resolve_inform_target(tier="alert", now=base + timedelta(minutes=5)) == (
        "messenger",
        "alert_bypass",
    )

    # Expires automatically after 15 minutes
    assert p_on.is_messenger_silent(base + timedelta(minutes=16)) is False
    assert p_on.burst_dnd is False

    # Re-trigger and verify manual /dnd off clears burst_dnd immediately
    for i in range(4):
        p_on.record_messenger_outbound(now=base + timedelta(minutes=20, seconds=i))
    assert p_on.burst_dnd is True
    p_on.set_manual_dnd(False, now=base + timedelta(minutes=21))
    assert p_on.burst_dnd is False
    assert p_on.is_messenger_silent(base + timedelta(minutes=21)) is False


# ---------------------------------------------------------------------------
# 2. Signal Last-Event-ID SSE Resume, remote-delete, & Multi-Select Polls
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_remote_delete_and_last_event_id_resume() -> None:
    seen_requests: list[httpx.Request] = []
    sse_attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal sse_attempt
        seen_requests.append(request)
        if request.url.path == "/api/v1/rpc":
            assert request.method == "POST"
            rpc = json.loads(request.content.decode("utf-8"))
            assert rpc["method"] == "remoteDelete"
            assert rpc["params"] == {
                "account": "+4312345",
                "recipient": ["owner-uuid-1"],
                "targetTimestamp": 1700001234000,
            }
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": rpc["id"], "result": {"timestamp": 1700001234999}},
            )
        if request.url.path == "/api/v1/events":
            sse_attempt += 1
            if sse_attempt == 1:
                # First connection sends an SSE event with id: 77 then closes
                payload = json.dumps({"envelope": {"typingMessage": {"action": "STARTED"}}})
                stream_body = f"id: 77\nevent: receive\ndata: {payload}\n\n"
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    content=stream_body.encode("utf-8"),
                )
            # Second connection verifies Last-Event-ID header and stops loop
            assert request.headers.get("last-event-id") == "77"
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                content=b"",
            )
        return httpx.Response(404)

    cfg = GatewayConfig(
        token_admin="tok",
        signal_account="+4312345",
        signal_owner_uuid="owner-uuid-1",
        sse_reconnect_min_seconds=0.01,
        sse_reconnect_max_seconds=0.02,
    )
    events: list[InboundEvent] = []

    async def _on_ev(ev: InboundEvent) -> None:
        events.append(ev)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        ch = SignalChannel(cfg, None, _on_ev, http_client=client)
        ok = await ch.remote_delete(1700001234000)
        assert ok is True

        # Run SSE loop briefly so it reconnects with Last-Event-ID: 77
        task = asyncio.create_task(ch._sse_loop())
        for _ in range(50):
            if sse_attempt >= 2:
                break
            await asyncio.sleep(0.02)
        ch._stop_event.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

        assert ch.last_sse_event_id == "77"
        assert sse_attempt >= 2
        sse_reqs = [r for r in seen_requests if r.url.path == "/api/v1/events"]
        assert sse_reqs[0].headers.get("last-event-id") is None
        assert sse_reqs[1].headers.get("last-event-id") == "77"


@pytest.mark.asyncio
async def test_ask_cleanup_modes_and_init_without_callback() -> None:
    cfg = GatewayConfig(token_admin="tok")

    ch_ok = _FakeChannel(remote_delete_ok=True)
    svc = AskService(cfg, cast(Any, _FakeDedupDb()), ch_ok)
    cfg.signal.ask_cleanup = "remote_delete"
    await svc._cleanup_ask_message(1700001000)
    assert ch_ok.remote_deleted == [1700001000]
    assert ch_ok.terminated == []

    # Fallback to terminate_poll when remote_delete fails
    ch_fail = _FakeChannel(remote_delete_ok=False)
    svc_fail = AskService(cfg, cast(Any, _FakeDedupDb()), ch_fail)
    await svc_fail._cleanup_ask_message(1700002000)
    assert ch_fail.remote_deleted == [1700002000]
    assert ch_fail.terminated == [1700002000]

    # Explicit terminate mode
    cfg.signal.ask_cleanup = "terminate"
    ch_term = _FakeChannel(remote_delete_ok=True)
    svc_term = AskService(cfg, cast(Any, _FakeDedupDb()), ch_term)
    await svc_term._cleanup_ask_message(1700003000)
    assert ch_term.remote_deleted == []
    assert ch_term.terminated == [1700003000]

    # Explicit none mode
    cfg.signal.ask_cleanup = "none"
    ch_none = _FakeChannel(remote_delete_ok=True)
    svc_none = AskService(cfg, cast(Any, _FakeDedupDb()), ch_none)
    await svc_none._cleanup_ask_message(1700004000)
    assert ch_none.remote_deleted == []
    assert ch_none.terminated == []


class _FakeAsksForRouter:
    def __init__(self, ask_row: dict[str, Any]) -> None:
        self.row = dict(ask_row)
        self.finalize_calls: list[tuple[int, str]] = []

    async def handle_vote(
        self, *, poll_target_ts: int, option_indexes: list[int]
    ) -> dict[str, Any] | None:
        if poll_target_ts != self.row["sent_ts"]:
            return None
        opts = self.row["options"]
        self.row["selected_options"] = [opts[i] for i in option_indexes]
        if not self.row.get("allow_multiple"):
            self.row["status"] = "answered"
        return dict(self.row)

    async def finalize_ask_by_sent_ts(
        self,
        poll_target_ts: int,
        *,
        action: str = "finalize",
        resolved_by: str = "messenger:reaction",
    ) -> dict[str, Any] | None:
        if poll_target_ts != self.row["sent_ts"] or self.row["status"] != "pending":
            return None
        self.finalize_calls.append((poll_target_ts, action))
        self.row["status"] = "answered" if action == "finalize" else "cancelled"
        self.row["resolved_by"] = resolved_by
        return dict(self.row)


@pytest.mark.asyncio
async def test_multiselect_ask_reaction_finalization_and_split_outcome_ux() -> None:
    cfg = GatewayConfig(token_admin="tok")

    # Case 1: External Dagu multi-select ask -> vote keeps pending, 👍 finalizes + emits 🟢 bubble
    ch = _FakeChannel()
    chat = _FakeChat()
    asks = _FakeAsksForRouter(
        {
            "id": "AK-MULTI1",
            "source": "dagu:daily-brief",
            "question": "Select modules",
            "options": ["News", "Weather", "Tasks"],
            "allow_multiple": True,
            "status": "pending",
            "selected_options": [],
            "sent_ts": 1700005555000,
            "metadata": {"mode": "wait"},
        }
    )
    router = InboundRouter(
        cfg,
        cast(Any, _FakeDedupDb()),
        ch,
        cast(Any, _FakeApprovals()),
        MediaPipeline(cfg, None),
        cast(Any, _FakeWorkflows()),
        cast(Any, chat),
        asks=cast(Any, asks),
    )

    await router.handle_event(
        InboundEvent(
            channel="signal",
            sender_id="owner",
            envelope_ts=1700005556000,
            event_kind="poll_vote",
            poll_target_ts=1700005555000,
            poll_option_indexes=[0, 2],
        )
    )
    # Multi-select stays pending until 👍 reaction -> no outcome bubble yet
    assert ch.sent == []

    await router.handle_event(
        InboundEvent(
            channel="signal",
            sender_id="owner",
            envelope_ts=1700005557000,
            event_kind="reaction",
            reaction_emoji="👍",
            reaction_target_ts=1700005555000,
        )
    )
    assert asks.finalize_calls == [(1700005555000, "finalize")]
    assert len(ch.sent) == 1
    assert "🟢 **Ask answered**" in ch.sent[0]["text"]
    assert "News, Tasks" in ch.sent[0]["text"]

    # Case 2: principal-chat async ask -> silent (no 🟢 bubble), delivers follow_up directly to chat
    ch2 = _FakeChannel()
    chat2 = _FakeChat()
    chat2.is_active = True
    chat2.is_busy = True
    asks2 = _FakeAsksForRouter(
        {
            "id": "AK-CHAT1",
            "source": "principal-chat",
            "question": "Pick style",
            "options": ["Short", "Detailed"],
            "allow_multiple": False,
            "status": "pending",
            "selected_options": [],
            "sent_ts": 1700006666000,
            "metadata": {"mode": "async"},
        }
    )
    router2 = InboundRouter(
        cfg,
        cast(Any, _FakeDedupDb()),
        ch2,
        cast(Any, _FakeApprovals()),
        MediaPipeline(cfg, None),
        cast(Any, _FakeWorkflows()),
        cast(Any, chat2),
        asks=cast(Any, asks2),
    )
    await router2.handle_event(
        InboundEvent(
            channel="signal",
            sender_id="owner",
            envelope_ts=1700006667000,
            event_kind="poll_vote",
            poll_target_ts=1700006666000,
            poll_option_indexes=[1],
        )
    )
    assert ch2.sent == []
    assert len(chat2.follow_ups) == 1
    assert "Detailed" in chat2.follow_ups[0]

    # Case 3: 👎 reaction cancels pending external ask and emits ⚪ outcome bubble
    ch3 = _FakeChannel()
    asks3 = _FakeAsksForRouter(
        {
            "id": "AK-CANCEL1",
            "source": "dagu:cleanup",
            "question": "Prune logs?",
            "options": ["Yes", "No"],
            "allow_multiple": True,
            "status": "pending",
            "selected_options": [],
            "sent_ts": 1700007777000,
            "metadata": {"mode": "wait"},
        }
    )
    router3 = InboundRouter(
        cfg,
        cast(Any, _FakeDedupDb()),
        ch3,
        cast(Any, _FakeApprovals()),
        MediaPipeline(cfg, None),
        cast(Any, _FakeWorkflows()),
        cast(Any, _FakeChat()),
        asks=cast(Any, asks3),
    )
    await router3.handle_event(
        InboundEvent(
            channel="signal",
            sender_id="owner",
            envelope_ts=1700007778000,
            event_kind="reaction",
            reaction_emoji="👎",
            reaction_target_ts=1700007777000,
        )
    )
    assert asks3.finalize_calls == [(1700007777000, "cancel")]
    assert len(ch3.sent) == 1
    assert "⚪ **Ask cancelled**" in ch3.sent[0]["text"]


# ---------------------------------------------------------------------------
# 3. omp formDialog HTML Parser & RPC Bridge
# ---------------------------------------------------------------------------


def test_parse_omp_form_html_and_build_data() -> None:
    html = """
    <form>
      <input type="hidden" name="token" value="abc123">
      <fieldset>
        <legend>Which database should we use?</legend>
        <label><input type="radio" name="db" value="pg" checked> PostgreSQL</label>
        <label><input type="radio" name="db" value="sqlite"> SQLite</label>
      </fieldset>
      <fieldset>
        <legend>Enable features</legend>
        <label><input type="checkbox" name="feats" value="vector" checked> pgvector</label>
        <label><input type="checkbox" name="feats" value="fts"> pgroonga</label>
      </fieldset>
      <label for="retries">Max retries</label>
      <input id="retries" type="number" name="retries" value="3">
      <label>Notes <textarea name="notes">default note</textarea></label>
      <select name="region">
        <option value="eu">Europe</option>
        <option value="us" selected>United States</option>
      </select>
    </form>
    """
    parsed = parse_omp_form_html(html)
    assert parsed.hidden == {"token": "abc123"}
    assert [f.name for f in parsed.fields] == ["db", "feats", "retries", "notes", "region"]
    assert parsed.fields[0].question == "Which database should we use?"
    assert parsed.fields[0].default_option_label() == "PostgreSQL"
    assert parsed.fields[1].allow_multiple is True
    assert parsed.fields[2].question == "Max retries"
    assert parsed.fields[2].input_type == "number"
    assert parsed.fields[3].default_value == "default note"
    assert parsed.fields[4].default_option_label() == "United States"

    data = build_form_data(
        parsed,
        {
            "db": "SQLite",
            "feats": ["pgvector", "pgroonga"],
            "retries": "5",
            "notes": "ship it",
            "region": "Europe",
        },
    )
    assert data == {
        "token": "abc123",
        "db": "sqlite",
        "feats": ["vector", "fts"],
        "retries": 5,
        "notes": "ship it",
        "region": "eu",
    }


def test_parse_omp_booldeck_form() -> None:
    html = """
    <form>
      <booldeck yes="Keep" no="Drop">
        <card name="cache">Keep Redis cache?</card>
        <card name="legacy" yes="Migrate" no="Delete">Handle legacy shim?</card>
      </booldeck>
    </form>
    """
    parsed = parse_omp_form_html(html)
    assert len(parsed.fields) == 2
    assert parsed.fields[0].kind == "bool"
    assert parsed.fields[0].option_labels() == ["Keep", "Drop"]
    assert parsed.fields[1].option_labels() == ["Migrate", "Delete"]

    data = build_form_data(parsed, {"cache": "Keep", "legacy": "Delete"})
    assert data == {"cache": True, "legacy": False}
    assert build_ui_data_response("ui-1", data) == {
        "type": "extension_ui_response",
        "id": "ui-1",
        "data": {"cache": True, "legacy": False},
    }
    assert build_ui_cancel_response("ui-2", timed_out=True) == {
        "type": "extension_ui_response",
        "id": "ui-2",
        "cancelled": True,
        "timedOut": True,
    }


class _FakeRoutingForFormBridge:
    def __init__(
        self,
        *,
        target: str = "signal",
        desktop_present: bool = False,
        responses: list[dict[str, Any]] | None = None,
        delay: float = 0.0,
    ) -> None:
        self._target = target
        self._desktop_present = desktop_present
        self._responses = list(responses or [])
        self._delay = delay
        self.calls: list[dict[str, Any]] = []
        self.presence = self
        self.desktop_bridge = self

    def resolve_interactive_target(self, *, high_risk: bool = False) -> str:
        return self._target

    def is_socket_present(self) -> bool:
        return self._desktop_present

    async def route_ask(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        if self._delay > 0:
            await asyncio.sleep(self._delay)
        if self._responses:
            return self._responses.pop(0)
        return {"id": "AK-1", "status": "cancelled"}


@pytest.mark.asyncio
async def test_chat_form_dialog_rpc_bridge_signal_desktop_parked_and_cancel() -> None:
    cfg = GatewayConfig(token_admin="tok")
    spec = NamedSessionConfig(name="principal-chat", kind="chat")
    ch = _FakeChannel()
    ctrl = PrincipalChatController(cfg, None, ch, session_config=spec)

    sent_rpc: list[dict[str, Any]] = []

    async def _fake_send_rpc(payload: dict[str, Any]) -> None:
        sent_rpc.append(payload)

    ctrl._rpc.send_rpc = _fake_send_rpc  # type: ignore[method-assign]

    # 1. Single-field form answered while self._lock is HELD (deadlock regression check!)
    routing_sig = _FakeRoutingForFormBridge(
        target="signal",
        responses=[{"id": "AK-1", "status": "answered", "selected_options": ["Fast"]}],
    )
    ctrl.set_routing_engine(cast(Any, routing_sig))

    async with ctrl._lock:
        ctrl._handle_rpc_frame(
            {
                "type": "extension_ui_request",
                "id": "ui-single",
                "method": "form",
                "html": (
                    "<form><fieldset><legend>Mode?</legend>"
                    '<label><input type="radio" name="mode" value="fast"> Fast</label>'
                    '<label><input type="radio" name="mode" value="deep"> Deep</label>'
                    "</fieldset></form>"
                ),
                "timeout": 45000,
            }
        )
        await asyncio.sleep(0.05)

    assert len(sent_rpc) == 1
    assert sent_rpc[0] == {
        "type": "extension_ui_response",
        "id": "ui-single",
        "data": {"mode": "fast"},
    }
    assert routing_sig.calls[0]["ttl_seconds"] == 45

    # 2. Multi-field form on active Desktop -> ONE route_ask call returning form_answers
    sent_rpc.clear()
    routing_desk = _FakeRoutingForFormBridge(
        target="desktop",
        desktop_present=True,
        responses=[
            {
                "id": "AK-2",
                "status": "answered",
                "form_answers": {"env": "Prod", "notes": "deploy now"},
            }
        ],
    )
    ctrl.set_routing_engine(cast(Any, routing_desk))
    ctrl._handle_rpc_frame(
        {
            "type": "extension_ui_request",
            "id": "ui-desk",
            "method": "form",
            "html": (
                "<form>"
                "<fieldset><legend>Environment?</legend>"
                '<label><input type="radio" name="env" value="prod"> Prod</label>'
                '<label><input type="radio" name="env" value="dev"> Dev</label>'
                "</fieldset>"
                '<label>Notes <input type="text" name="notes"></label>'
                "</form>"
            ),
        }
    )
    await asyncio.sleep(0.05)
    assert len(routing_desk.calls) == 1
    assert len(routing_desk.calls[0]["metadata"]["questions"]) == 2
    assert sent_rpc == [
        {
            "type": "extension_ui_response",
            "id": "ui-desk",
            "data": {"env": "prod", "notes": "deploy now"},
        }
    ]

    # 3. PARKED (silent hours) -> immediate cancel response so omp never hangs
    sent_rpc.clear()
    routing_parked = _FakeRoutingForFormBridge(
        target="parked",
        responses=[{"id": "AK-3", "status": "parked", "async_follow_up": True}],
    )
    ctrl.set_routing_engine(cast(Any, routing_parked))
    ctrl._handle_rpc_frame(
        {
            "type": "extension_ui_request",
            "id": "ui-parked",
            "method": "form",
            "html": '<form><label>Confirm <input type="text" name="c"></label></form>',
        }
    )
    await asyncio.sleep(0.05)
    assert sent_rpc == [{"type": "extension_ui_response", "id": "ui-parked", "cancelled": True}]

    # 4. method == 'cancel' aborts in-flight UI task cleanly without emitting a response
    sent_rpc.clear()
    routing_slow = _FakeRoutingForFormBridge(target="signal", delay=5.0)
    ctrl.set_routing_engine(cast(Any, routing_slow))
    ctrl._handle_rpc_frame(
        {
            "type": "extension_ui_request",
            "id": "ui-slow",
            "method": "form",
            "html": (
                "<form><fieldset><legend>Wait?</legend>"
                '<label><input type="radio" name="w" value="y"> Yes</label>'
                '<label><input type="radio" name="w" value="n"> No</label>'
                "</fieldset></form>"
            ),
        }
    )
    await asyncio.sleep(0.02)
    assert "ui-slow" in ctrl._active_ui_tasks
    ctrl._handle_rpc_frame(
        {"type": "extension_ui_request", "id": "ui-c1", "method": "cancel", "targetId": "ui-slow"}
    )
    await asyncio.sleep(0.05)
    assert "ui-slow" not in ctrl._active_ui_tasks
    assert sent_rpc == []
