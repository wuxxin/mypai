"""Milestone 22 Wave 2 Track C hermetic unit tests.

Covers:
1. Zero-Wait Signal Response Choreography (0ms text start, 1.5s attachment-only grace,
   0ms typing, 3.0s minimal ⏳ bubble, 8.0s ⏳ Thinking…, >=2.0s tool edit throttle,
   mid-turn steer 👀 + same bubble edit-in-place, 0-delete promotion & >3500-char chunking).
2. Quiet Post-Reply Pending-Decisions Micro-Notice (noUrgent 1-liner, counts-change / 15m throttle).
3. Durable Signal UX State across restarts via principal_signal_ux_state (stepper, deny_note,
   edit_window, pending_notice).
4. Inbound editMessage & remoteDelete envelope parsing + handling, plus Seam 1 inline
   attachment/voice temp file unlink in finally:.
5. Decoupled 0-LLM BioFeedback & Bodyscale (body.jsonl canonical schema, /bio shorthand,
   Signal 1-tap /bio polls + votes, voice-note bodyscale parse, GET /ui/biofeedback trend_14d,
   CSRF-protected POST /ui/biofeedback/log & Bearer parity POST /v1/biofeedback/log).
6. New slash commands (/board verify [card_id], /hotkeys [filter], /bio [args]).
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.biofeedback import (
    BioFeedbackSnapshotReader,
    parse_bio_shorthand,
    parse_bodyscale_transcript,
)
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.channels.signal import (
    SIGNAL_EDIT_MAX_CHARS,
    SignalChannel,
    parse_signal_envelope,
)
from mypai.gateway.chat import PrincipalChatController
from mypai.gateway.config import BioFeedbackConfig, GatewayConfig, NamedSessionConfig
from mypai.gateway.delivery import promote_signal_progress_bubble
from mypai.gateway.events import UiEventBus
from mypai.gateway.inbound import (
    ATTACHMENT_ONLY_GRACE_SECONDS,
    InboundRouter,
)
from mypai.gateway.media import MediaPipeline, StagedAttachment
from mypai.gateway.slash_commands import (
    SLASH_COMMANDS,
    SlashCommandEnv,
    execute_slash_command,
    match_slash_command,
)
from mypai.gateway.ui_auth import UiAuthManager
from tests.unit.gateway_stubs import StubWorkflowTrigger

OWNER = "11111111-2222-3333-4444-555555555555"


class _StubSignalChannel:
    name = "signal"
    sse_connected = True

    def __init__(self, blobs: dict[str, bytes] | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self.reactions: list[tuple[str, int]] = []
        self.read_receipts: list[int] = []
        self.typing_events: list[bool] = []
        self.deleted: list[int] = []
        self._blobs = blobs or {}
        self._ts = 7000

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        self._ts += 1
        ts = int(kwargs["edit_timestamp"]) if kwargs.get("edit_timestamp") is not None else self._ts
        self.sent.append({"text": text, "ts": ts, **kwargs})
        return OutboundResult(channel=self.name, sent_ts=ts, chunks=1)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        del emoji, target_ts

    async def send_typing(self, *, active: bool = True) -> None:
        self.typing_events.append(active)

    async def send_read_receipt(self, target_ts: int) -> None:
        self.read_receipts.append(target_ts)

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        self._ts += 1
        rec = {
            "question": question,
            "options": list(options),
            "allow_multiple": allow_multiple,
            "ts": self._ts,
        }
        self.polls.append(rec)
        return OutboundResult(channel=self.name, sent_ts=self._ts, chunks=1)

    async def terminate_poll(self, poll_ts: int) -> None:
        del poll_ts

    async def remote_delete(self, target_ts: int) -> bool:
        self.deleted.append(target_ts)
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return self._blobs.get(attachment.attachment_id, b"audio-bytes")


class _DurableUxDb:
    """In-memory DB double supporting principal_signal_ux_state, gateway_state, message_refs & UI sessions."""

    def __init__(self) -> None:
        self.ux_state: dict[str, dict[str, Any]] = {}
        self.kv_state: dict[str, Any] = {}
        self.message_refs: dict[tuple[str, str], dict[str, Any]] = {}
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    async def upsert_signal_ux_state(
        self,
        state_key: str,
        *,
        kind: str,
        payload: dict[str, Any],
        expires_at: Any | None = None,
    ) -> dict[str, Any]:
        assert kind in ("stepper", "deny_note", "edit_window", "pending_notice")
        row = {
            "state_key": state_key,
            "kind": kind,
            "payload": dict(payload),
            "created_at": datetime.now(timezone.utc),
            "updated_at": datetime.now(timezone.utc),
            "expires_at": expires_at,
        }
        self.ux_state[state_key] = row
        return dict(row)

    async def get_signal_ux_state(
        self,
        state_key: str,
        *,
        include_expired: bool = False,
    ) -> dict[str, Any] | None:
        row = self.ux_state.get(state_key)
        if row is None:
            return None
        exp = row.get("expires_at")
        if not include_expired and isinstance(exp, datetime) and exp <= datetime.now(timezone.utc):
            return None
        return dict(row)

    async def delete_signal_ux_state(self, state_key: str) -> bool:
        return self.ux_state.pop(state_key, None) is not None

    async def get_state(self, key: str, default: Any = None) -> Any:
        return self.kv_state.get(key, default)

    async def set_state(self, key: str, value: Any) -> None:
        self.kv_state[key] = value

    async def save_message_ref(
        self,
        *,
        channel: str,
        external_id: str,
        target_kind: str,
        target_id: str,
        is_primary: bool = True,
    ) -> None:
        self.message_refs[(channel, str(external_id))] = {
            "channel": channel,
            "external_id": str(external_id),
            "target_kind": target_kind,
            "target_id": target_id,
            "is_primary": is_primary,
        }

    async def lookup_message_ref(self, channel: str, external_id: str) -> dict[str, Any] | None:
        return self.message_refs.get((channel, str(external_id)))

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        self.events.append(kwargs)
        return len(self.events)

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        self.ui_sessions[session_hash] = {
            "session_hash": session_hash,
            "csrf_token": csrf_token,
            "pw_fingerprint": pw_fingerprint,
            "auth_method": auth_method,
            "expires_at": expires_at,
        }

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        return self.ui_sessions.get(session_hash)

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)


class _FakeApprovals:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def add(self, ap_id: str, *, sent_ts: int, title: str = "Action") -> dict[str, Any]:
        row = {
            "id": ap_id,
            "sent_ts": sent_ts,
            "risk": "normal",
            "title": title,
            "summary": f"Summary for {title}",
            "status": "pending",
            "note": None,
            "resolved_by": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.items[ap_id] = row
        return row

    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [r for r in self.items.values() if r["status"] == "pending"]

    async def list_active_pending(self) -> list[dict[str, Any]]:
        return await self.list_open_approvals()

    async def get_pending_by_sent_ts(self, sent_ts: int) -> dict[str, Any] | None:
        for r in self.items.values():
            if r["sent_ts"] == sent_ts and r["status"] == "pending":
                return r
        return None

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        return self.items.get(approval_id)

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        r = self.items.get(approval_id)
        if r is None or r["status"] != "pending":
            return None
        r["status"] = decision
        r["resolved_by"] = resolved_by
        r["note"] = note
        return r


class _FakeAsks:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def add(
        self,
        ask_id: str,
        *,
        sent_ts: int,
        question: str = "Which option?",
        options: list[str] | None = None,
        allow_multiple: bool = True,
    ) -> dict[str, Any]:
        row = {
            "id": ask_id,
            "sent_ts": sent_ts,
            "question": question,
            "options": list(options or ["Alpha", "Beta", "Gamma"]),
            "allow_multiple": allow_multiple,
            "status": "pending",
            "selected_options": [],
            "answer": None,
        }
        self.items[ask_id] = row
        return row

    async def list_open_asks(self) -> list[dict[str, Any]]:
        return [r for r in self.items.values() if r["status"] == "pending"]

    async def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        return self.items.get(ask_id)

    async def get_pending_by_sent_ts(self, sent_ts: int) -> dict[str, Any] | None:
        for r in self.items.values():
            if r["sent_ts"] == sent_ts and r["status"] == "pending":
                return r
        return None

    async def answer_ask(
        self,
        ask_id: str,
        *,
        selected_options: list[str] | None = None,
        answer: str | None = None,
        resolved_by: str = "signal:reply",
    ) -> dict[str, Any] | None:
        r = self.items.get(ask_id)
        if r is None or r["status"] != "pending":
            return None
        r["status"] = "answered"
        r["selected_options"] = list(selected_options or [])
        r["answer"] = answer
        r["resolved_by"] = resolved_by
        return r


class _SteerableChatStub:
    """ChatController double supporting controllable turn completion, steer & progress bubble ts."""

    def __init__(self, *, reply_text: str = "Final answer ready.") -> None:
        self._active = True
        self._busy = False
        self.reply_text = reply_text
        self.turns: list[ChatTurnInput] = []
        self.steers: list[str] = []
        self.turn_started = asyncio.Event()
        self.release_turn: asyncio.Event | None = None
        self.progress_ts: int | None = None
        self.last_assistant_turn_id: int | None = 42

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_busy(self) -> bool:
        return self._busy

    def status(self) -> dict[str, Any]:
        return {"name": "principal-chat", "state": "active", "active": True, "busy": self._busy}

    def pop_signal_progress_ts(self) -> int | None:
        ts = self.progress_ts
        self.progress_ts = None
        return ts

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        self._busy = True
        self.turns.append(turn)
        self.turn_started.set()
        try:
            if self.release_turn is not None:
                await self.release_turn.wait()
            return self.reply_text
        finally:
            self._busy = False

    async def steer(self, text: str, attachments: list[StagedAttachment] | None = None) -> bool:
        del attachments
        if not self._active or not self._busy:
            return False
        self.steers.append(text)
        return True

    async def follow_up(self, text: str, attachments: list[StagedAttachment] | None = None) -> bool:
        del text, attachments
        return False

    async def abort(self) -> bool:
        self._busy = False
        return True


# 1. Zero-Wait Signal Choreography & Canonical Progress-Bubble Promotion


@pytest.mark.asyncio
async def test_zero_wait_plain_text_start_and_compact_attachment_grace(tmp_path: Path) -> None:
    """Plain inbound text starts at 0ms with zero coalescer; bare attachment uses <=1.5s grace."""
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        attachment_grace_seconds=5.0,  # Legacy config default MUST be capped at 1.5s
    )
    ch = _StubSignalChannel(blobs={"att-1": b"hello"})
    db = _DurableUxDb()
    approvals = _FakeApprovals()
    chat = _SteerableChatStub()
    media = MediaPipeline(cfg, None)
    router = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, approvals),
        media,
        StubWorkflowTrigger(),
        cast(Any, chat),
    )
    try:
        # Mandatory legacy deletion check: no 2.5s/8s text coalescer attributes/methods remain
        assert not hasattr(router, "_coalesce_task")
        assert not hasattr(router, "_coalesce_texts")
        assert not hasattr(router, "flush_coalesced")
        assert ATTACHMENT_ONLY_GRACE_SECONDS == 1.5

        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=1001,
                event_kind="message",
                text="Check GSConnect status",
            )
        )
        # Starts immediately (0ms, no 2.5s wait)
        await asyncio.wait_for(chat.turn_started.wait(), timeout=0.2)
        await asyncio.sleep(0.01)
        assert len(chat.turns) == 1
        assert chat.turns[0].text == "Check GSConnect status"
        assert 1001 in ch.read_receipts
        assert ch.sent[0]["text"] == "Final answer ready."
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_signal_choreography_timeline_3s_8s_tool_throttle_and_steer_same_bubble(
    tmp_path: Path,
) -> None:
    """Verify exact timeline: 0ms typing, 3s ⏳, 8s ⏳ Thinking…, tool edit throttle >=2s, steer 👀 + same bubble."""
    cfg = GatewayConfig(signal_owner_uuid=OWNER, chat_typing_interval_seconds=10.0)
    ch = _StubSignalChannel()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    ctrl = PrincipalChatController(cfg, None, ch, session_config=spec)

    # Verify canonical default constants
    assert ctrl._signal_progress_delay_seconds == 3.0
    assert ctrl._signal_thinking_delay_seconds == 8.0
    assert ctrl._signal_progress_edit_throttle_seconds == 2.0

    # Scale down strictly for fast hermetic testing
    ctrl._signal_progress_delay_seconds = 0.03
    ctrl._signal_thinking_delay_seconds = 0.08
    ctrl._signal_progress_edit_throttle_seconds = 0.06

    try:
        # 1. Start typing at 0ms
        await ctrl._start_typing_loop()
        assert ch.typing_events == [True]
        assert ch.sent == []

        # 2. At t=3s (scaled 30ms): minimal ⏳ ONLY (no "Working…" clutter)
        await asyncio.sleep(0.045)
        assert len(ch.sent) == 1
        assert ch.sent[0]["text"] == "⏳"
        assert ch.sent[0]["no_urgent"] is True
        bubble_ts = ch.sent[0]["ts"]

        # 3. At t=8s (scaled 80ms) without tool call: in-place edit -> ⏳ Thinking…
        await asyncio.sleep(0.055)
        assert len(ch.sent) == 2
        assert ch.sent[1]["text"] == "⏳ Thinking…"
        assert ch.sent[1]["edit_timestamp"] == bubble_ts

        # 4. Tool execution edits in-place -> ⏳ <tool>: <concise target>, throttled >= throttle
        await asyncio.sleep(0.07)
        ctrl._active_source_channel = "signal"
        ctrl._handle_rpc_frame(
            {
                "type": "tool_execution_start",
                "toolCallId": "tc-1",
                "toolName": "bash",
                "args": {"command": "pytest tests/unit/test_gsconnect.py"},
            }
        )
        await asyncio.sleep(0.01)
        assert len(ch.sent) == 3
        assert ch.sent[2]["text"] == "⏳ bash: pytest tests/unit/test_gsconnect.py"
        assert ch.sent[2]["edit_timestamp"] == bubble_ts

        # Immediate second tool call within throttle window MUST be throttled (no burst edit)
        ctrl._handle_rpc_frame(
            {
                "type": "tool_execution_start",
                "toolCallId": "tc-2",
                "toolName": "grep",
                "args": {"pattern": "mpris"},
            }
        )
        await asyncio.sleep(0.01)
        assert len(ch.sent) == 3

        # After throttle window passes, next tool edit updates the SAME bubble
        await asyncio.sleep(0.07)
        ctrl._handle_rpc_frame(
            {
                "type": "tool_execution_start",
                "toolCallId": "tc-3",
                "toolName": "grep",
                "args": {"pattern": "mpris"},
            }
        )
        await asyncio.sleep(0.01)
        assert len(ch.sent) == 4
        assert ch.sent[3]["text"] == "⏳ grep: mpris"
        assert ch.sent[3]["edit_timestamp"] == bubble_ts
        assert ch.deleted == []

        await ctrl._stop_typing_loop()
        assert ch.typing_events == [True, False]
    finally:
        await ctrl.stop()


@pytest.mark.asyncio
async def test_mid_turn_steer_eyes_and_promote_same_bubble_0_deleted(tmp_path: Path) -> None:
    """Mid-turn steer reacts 👀 on steer msg and completion edits SAME ⏳ bubble in-place (0 DELETED)."""
    cfg = GatewayConfig(signal_owner_uuid=OWNER, inbox_dir=tmp_path / "inbox")
    ch = _StubSignalChannel()
    db = _DurableUxDb()
    chat = _SteerableChatStub(reply_text="GSConnect is clean & Tauon MPRIS is Paused.")
    chat.release_turn = asyncio.Event()
    chat.progress_ts = 7010
    router = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, _FakeApprovals()),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        cast(Any, chat),
    )
    try:
        # Turn 1 starts at 0ms
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=2001,
                event_kind="message",
                text="Check GSConnect",
            )
        )
        await asyncio.wait_for(chat.turn_started.wait(), timeout=0.2)

        # Principal steers mid-turn -> instant 👀 reaction on steer msg (2002)
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=2002,
                event_kind="message",
                text="also check tauon mpris",
            )
        )
        assert ("👀", 2002) in ch.reactions
        assert chat.steers == ["also check tauon mpris"]

        # Release turn -> final answer edits SAME ⏳ bubble (7010) in-place with 0 deleted!
        chat.release_turn.set()
        await asyncio.sleep(0.03)
        assert ch.deleted == []
        assert len(ch.sent) == 1
        assert ch.sent[0]["edit_timestamp"] == 7010
        assert "GSConnect is clean" in ch.sent[0]["text"]
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_signal_channel_promote_progress_bubble_edit_and_3500_char_chunking() -> None:
    """SignalChannel.promote_progress_bubble edits in-place <=3500 chars and chunks >3500 with 0 deletes."""
    rpc_calls: list[dict[str, Any]] = []
    ts_counter = 9000

    def _handler(req: httpx.Request) -> httpx.Response:
        nonlocal ts_counter
        body = json.loads(req.content.decode())
        rpc_calls.append(body)
        ts_counter += 1
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": body.get("id", 1), "result": {"timestamp": ts_counter}},
        )

    cfg = GatewayConfig(
        signal_account="+43123456789",
        signal_owner_uuid=OWNER,
        outbound_pace_seconds=0.0,
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as hc:
        sig = SignalChannel(cfg, None, lambda _e: asyncio.sleep(0), http_client=hc)  # type: ignore[arg-type]
        await sig.start()
        try:
            # 1. Under 3500 chars -> single editTimestamp in-place, 0 remoteDelete
            res_short = await promote_signal_progress_bubble(
                sig,
                "Short final reply.",
                progress_ts=8888,
                text_mode="styled",
            )
            assert res_short.chunks == 1
            send_calls = [c for c in rpc_calls if c["method"] == "send"]
            del_calls = [c for c in rpc_calls if c["method"] == "remoteDelete"]
            assert len(send_calls) == 1
            assert send_calls[0]["params"]["editTimestamp"] == 8888
            assert del_calls == []

            # 2. Over 3500 chars -> chunk 1 edits 8889 in-place, chunk 2+ follow sequentially, 0 deletes
            rpc_calls.clear()
            long_text = ("Paragraph line of signal response.\n\n" * 160).strip()
            assert len(long_text) > SIGNAL_EDIT_MAX_CHARS
            res_long = await sig.promote_progress_bubble(
                long_text,
                progress_ts=8889,
                text_mode="styled",
            )
            assert res_long.chunks >= 2
            send_calls = [c for c in rpc_calls if c["method"] == "send"]
            del_calls = [c for c in rpc_calls if c["method"] == "remoteDelete"]
            assert len(send_calls) == res_long.chunks
            assert send_calls[0]["params"]["editTimestamp"] == 8889
            assert "editTimestamp" not in send_calls[1]["params"]
            assert del_calls == []
        finally:
            await sig.stop()


# 2. Quiet Post-Reply Pending-Decisions Micro-Notice


@pytest.mark.asyncio
async def test_quiet_pending_decisions_notice_throttle_and_persistence(tmp_path: Path) -> None:
    """Sends 1 noUrgent line after reply when pending gates exist; repeats only on count change or 15m."""
    cfg = GatewayConfig(signal_owner_uuid=OWNER, inbox_dir=tmp_path / "inbox")
    ch = _StubSignalChannel()
    db = _DurableUxDb()
    approvals = _FakeApprovals()
    approvals.add("AP-1", sent_ts=100, title="A1")
    approvals.add("AP-2", sent_ts=101, title="A2")
    asks = _FakeAsks()
    asks.add("AK-1", sent_ts=200, question="Q1?")

    class _BoardStub:
        def __init__(self, review_count: int) -> None:
            self.review_count = review_count

        async def board_summary(self) -> dict[str, Any]:
            return {
                "cards": [
                    {"id": f"WK-{i}", "status": "review", "needs_plan_approval": False}
                    for i in range(self.review_count)
                ]
            }

    board = _BoardStub(review_count=1)
    chat = _SteerableChatStub(reply_text="Done checking.")
    router = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, approvals),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        cast(Any, chat),
        asks=cast(Any, asks),
        board=board,
    )
    try:
        t0 = datetime(2026, 12, 31, 9, 14, tzinfo=timezone.utc)
        # First check -> sends 1 quiet noUrgent notice & persists to principal_signal_ux_state
        sent1 = await router._maybe_send_pending_decisions_notice(now=t0)
        assert sent1 is True
        assert len(ch.sent) == 1
        assert ch.sent[0]["no_urgent"] is True
        assert (
            ch.sent[0]["text"]
            == "📋 Waiting: 2 approvals · 1 question · 1 review — /update or /approve"
        )
        assert "signal:pending_notice" in db.ux_state
        assert db.ux_state["signal:pending_notice"]["kind"] == "pending_notice"

        # 5m later, same counts -> suppressed!
        sent2 = await router._maybe_send_pending_decisions_notice(now=t0 + timedelta(minutes=5))
        assert sent2 is False
        assert len(ch.sent) == 1

        # Restart simulation: brand-new InboundRouter sharing same DB still suppresses within 15m!
        router_after_restart = InboundRouter(
            cfg,
            cast(Any, db),
            ch,
            cast(Any, approvals),
            MediaPipeline(cfg, None),
            StubWorkflowTrigger(),
            cast(Any, chat),
            asks=cast(Any, asks),
            board=board,
        )
        try:
            sent_restart = await router_after_restart._maybe_send_pending_decisions_notice(
                now=t0 + timedelta(minutes=6)
            )
            assert sent_restart is False

            # Count changes -> sends updated notice immediately!
            approvals.add("AP-3", sent_ts=102, title="A3")
            sent3 = await router_after_restart._maybe_send_pending_decisions_notice(
                now=t0 + timedelta(minutes=7)
            )
            assert sent3 is True
            assert "3 approvals · 1 question · 1 review" in ch.sent[-1]["text"]

            # 16m later with same counts -> repeats cleanly!
            sent4 = await router_after_restart._maybe_send_pending_decisions_notice(
                now=t0 + timedelta(minutes=23)
            )
            assert sent4 is True
            assert len(ch.sent) == 3
        finally:
            await router_after_restart.stop()
    finally:
        await router.stop()


# 3. Durable Signal UX State Across Restarts


@pytest.mark.asyncio
async def test_durable_signal_ux_state_survives_router_restart(tmp_path: Path) -> None:
    """Stepper, deny_note, and 2m edit_window survive full InboundRouter restart via principal_signal_ux_state."""
    cfg = GatewayConfig(signal_owner_uuid=OWNER, inbox_dir=tmp_path / "inbox")
    db = _DurableUxDb()
    ch = _StubSignalChannel()
    approvals = _FakeApprovals()
    ap1 = approvals.add("AP-1001", sent_ts=3001, title="First")
    ap2 = approvals.add("AP-1002", sent_ts=3002, title="Second")
    asks = _FakeAsks()
    ask1 = asks.add("AK-2001", sent_ts=3100, options=["Opt A", "Opt B", "Opt C"])
    await db.save_message_ref(
        channel="messenger", external_id="3001", target_kind="approval", target_id="AP-1001"
    )
    await db.save_message_ref(
        channel="messenger", external_id="3100", target_kind="ask", target_id="AK-2001"
    )

    # Router instance 1 starts stepper, deny_note, and 2m edit window
    r1 = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, approvals),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        None,
        asks=cast(Any, asks),
    )
    try:
        # Stepper via /approve (0 args)
        await r1.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=4001,
                event_kind="message",
                text="/approve",
            )
        )
        assert "signal:stepper" in db.ux_state
        assert db.ux_state["signal:stepper"]["kind"] == "stepper"

        # 👎 starts durable deny_note
        await r1.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=4002,
                event_kind="reaction",
                reaction_emoji="👎",
                reaction_target_ts=3001,
            )
        )
        assert "signal:deny_note" in db.ux_state
        assert db.ux_state["signal:deny_note"]["kind"] == "deny_note"

        # Multi-select reply records durable 2m edit_window
        await r1.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=4003,
                event_kind="message",
                text="1,2 initial pick",
                quote_target_ts=3100,
            )
        )
        confirm_ts = ch.sent[-1]["ts"]
        assert f"signal:edit_window:{confirm_ts}" in db.ux_state
        assert db.ux_state[f"signal:edit_window:{confirm_ts}"]["kind"] == "edit_window"
    finally:
        await r1.stop()

    # Router instance 2 (fresh memory, simulating gateway restart) restores all 3 flows seamlessly!
    r2 = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, approvals),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        None,
        asks=cast(Any, asks),
    )
    try:
        # 1. Reply text completes persisted deny_note on AP-1001 AND advances persisted stepper to AP-1002!
        await r2.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=5001,
                event_kind="message",
                text="Need stricter scope",
            )
        )
        assert ap1["status"] == "denied"
        assert ap1["note"] == "Need stricter scope"
        assert "signal:deny_note" not in db.ux_state
        assert any("[2/2]" in m["text"] and ap2["title"] in m["text"] for m in ch.sent)

        # 2. ↩️ reaction on confirm_ts restores persisted 2m edit_window!
        await r2.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=5002,
                event_kind="reaction",
                reaction_emoji="↩️",
                reaction_target_ts=confirm_ts,
            )
        )
        assert "Editing" in ch.sent[-1]["text"]
        assert "signal:pending_edit_ask" in db.ux_state
        assert ask1["id"] == db.ux_state["signal:pending_edit_ask"]["payload"]["ask_id"]
    finally:
        await r2.stop()


# 4. Inbound editMessage / remoteDelete Envelope Hygiene & Inline Temp Unlink


@pytest.mark.asyncio
async def test_inbound_edit_message_remote_delete_and_temp_file_cleanup(tmp_path: Path) -> None:
    """Parse editMessage & remoteDelete envelopes, handle cleanly, and unlink staged temp files."""
    # Parse direct editMessage
    ev_edit = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 8100,
                "editMessage": {
                    "targetSentTimestamp": 8000,
                    "dataMessage": {
                        "timestamp": 8100,
                        "message": "updated question text",
                    },
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert ev_edit is not None
    assert ev_edit.event_kind == "edit_message"
    assert ev_edit.edit_target_ts == 8000
    assert ev_edit.text == "updated question text"

    # Parse syncMessage.sentMessage.editMessage (Note to Self)
    ev_sync_edit = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 8105,
                "syncMessage": {
                    "sentMessage": {
                        "destinationUuid": OWNER,
                        "timestamp": 8105,
                        "editMessage": {
                            "targetSentTimestamp": 8000,
                            "dataMessage": {
                                "timestamp": 8105,
                                "message": "sync edited text",
                            },
                        },
                    }
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert ev_sync_edit is not None
    assert ev_sync_edit.event_kind == "edit_message"
    assert ev_sync_edit.edit_target_ts == 8000

    # Parse dataMessage.remoteDelete
    ev_del = parse_signal_envelope(
        {
            "envelope": {
                "sourceUuid": OWNER,
                "timestamp": 8200,
                "dataMessage": {
                    "timestamp": 8200,
                    "remoteDelete": {"timestamp": 8050},
                },
            }
        },
        owner_uuid=OWNER,
    )
    assert ev_del is not None
    assert ev_del.event_kind == "remote_delete"
    assert ev_del.delete_target_ts == 8050

    # Router handling: remoteDelete clears matching grace attachment temp file (0 LLM), edit steers busy chat
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        attachment_grace_seconds=1.5,
    )
    ch = _StubSignalChannel(blobs={"att-del": b"temp-pdf", "att-inline": b"inline-img"})
    db = _DurableUxDb()
    bus = UiEventBus()
    chat = _SteerableChatStub()
    router = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, _FakeApprovals()),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        cast(Any, chat),
        event_bus=bus,
    )
    try:
        # Stage bare attachment at ts=8050, then remoteDelete ts=8050 -> file unlinked, 0 LLM turns
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=8050,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="att-del",
                        content_type="application/pdf",
                        filename="mistake.pdf",
                    )
                ],
            )
        )
        staged_file = tmp_path / "inbox" / "8050_mistake.pdf"
        assert staged_file.is_file()

        await router.handle_event(ev_del)
        assert not staged_file.exists()
        assert len(chat.turns) == 0

        # Inline attachment with text -> unlinked in finally: once turn finishes
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=8060,
                event_kind="message",
                text="Inspect this",
                attachments=[
                    InboundAttachment(
                        attachment_id="att-inline",
                        content_type="text/plain",
                        filename="note.txt",
                    )
                ],
            )
        )
        await asyncio.wait_for(chat.turn_started.wait(), timeout=0.2)
        await asyncio.sleep(0.02)
        assert not (tmp_path / "inbox" / "8060_note.txt").exists()

        # editMessage while busy steers active turn with 👀 reaction
        chat._busy = True
        await router.handle_event(ev_edit)
        assert ("👀", 8100) in ch.reactions
        assert chat.steers[-1] == "[Edited message] updated question text"
    finally:
        await router.stop()


# 5. Decoupled 0-LLM BioFeedback & Bodyscale (Signal + Voice + HTTP API)


@pytest.mark.asyncio
async def test_decoupled_0_llm_bio_shorthand_signal_polls_and_voice_bodyscale(
    tmp_path: Path,
) -> None:
    """/bio shorthand, 0-arg Signal 1-tap polls, and voice-note bodyscale write body.jsonl with 0 LLM calls."""
    # Deterministic parser unit assertions
    p1 = parse_bio_shorthand("/bio +2 b1 neck slept well")
    assert p1.mind == 2 and p1.body == 1 and p1.regions == ["neck"] and p1.note == "slept well"

    p2 = parse_bio_shorthand("/bio weight 78.4 fat 14.2 muscle 61.5")
    assert p2.weight_kg == 78.4 and p2.body_fat_pct == 14.2 and p2.muscle_mass_kg == 61.5

    with pytest.raises(ValueError, match="zero excluded"):
        parse_bio_shorthand("/bio +0 b1")

    pv = parse_bodyscale_transcript("weight 78.4 fat 14.2")
    assert pv is not None and pv.weight_kg == 78.4 and pv.body_fat_pct == 14.2
    assert parse_bodyscale_transcript("Remind me to call Alex tomorrow afternoon") is None

    # End-to-end InboundRouter with 0 LLM chat invocations
    state_dir = tmp_path / "STATE"
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        biofeedback=BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00"),
    )
    ch = _StubSignalChannel(blobs={"att-scale": b"OggS-scale"})
    db = _DurableUxDb()
    chat = _SteerableChatStub()
    reader = BioFeedbackSnapshotReader(cfg.biofeedback, tz=timezone.utc)

    def _whisper_scale(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "weight 78.4 fat 14.2", "duration": 3.0})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_whisper_scale)) as hc:
        router = InboundRouter(
            cfg,
            cast(Any, db),
            ch,
            cast(Any, _FakeApprovals()),
            MediaPipeline(cfg, None, http_client=hc),
            StubWorkflowTrigger(),
            cast(Any, chat),
            biofeedback=reader,
        )
        try:
            # 1. /bio shorthand -> writes body.jsonl, ✅ reply, 0 LLM calls
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=9001,
                    event_kind="message",
                    text="/bio +2 b1 neck slept well",
                )
            )
            assert len(chat.turns) == 0
            assert ch.sent[-1]["text"].startswith("✅")
            assert "Mind +2" in ch.sent[-1]["text"]

            # 2. /bio weight/fat/muscle shorthand -> writes body.jsonl, ✅ reply, 0 LLM calls
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=9002,
                    event_kind="message",
                    text="/bio weight 78.4 fat 14.2 muscle 61.5",
                )
            )
            assert len(chat.turns) == 0
            assert "78.4 kg" in ch.sent[-1]["text"]
            assert "14.2% fat" in ch.sent[-1]["text"]
            assert "61.5 kg muscle" in ch.sent[-1]["text"]

            # 3. /bio (no args) on Signal -> sends native Mind & Body 1-tap Signal polls (0 LLM)
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=9003,
                    event_kind="message",
                    text="/bio",
                )
            )
            assert len(chat.turns) == 0
            assert len(ch.polls) == 2
            mind_poll_ts = ch.polls[0]["ts"]
            body_poll_ts = ch.polls[1]["ts"]

            # Voting on Mind poll option index 1 (+2 Good) writes directly to body.jsonl (0 LLM)
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=9004,
                    event_kind="poll_vote",
                    poll_target_ts=mind_poll_ts,
                    poll_option_indexes=[1],
                )
            )
            # Voting on Body poll option index 0 (0 Pain-Free)
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=9005,
                    event_kind="poll_vote",
                    poll_target_ts=body_poll_ts,
                    poll_option_indexes=[0],
                )
            )
            assert len(chat.turns) == 0
            assert ("✅", mind_poll_ts) in ch.reactions
            assert ("✅", body_poll_ts) in ch.reactions

            # 4. Voice note "weight 78.4 fat 14.2" -> writes body.jsonl, ✅ confirm, temp audio unlinked, 0 chat LLM!
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=9006,
                    event_kind="attachment",
                    attachments=[
                        InboundAttachment(
                            attachment_id="att-scale",
                            content_type="audio/ogg",
                            filename="scale.ogg",
                        )
                    ],
                )
            )
            assert len(chat.turns) == 0
            assert ("✅", 9006) in ch.reactions
            assert "Scale logged" in ch.sent[-1]["text"]
            assert not (tmp_path / "inbox" / "9006_scale.ogg").exists()

            # Verify canonical body.jsonl records
            lines = (state_dir / "body.jsonl").read_text(encoding="utf-8").strip().splitlines()
            assert len(lines) == 5
            records = [json.loads(ln) for ln in lines]
            required_keys = {
                "ts",
                "date",
                "kind",
                "mind",
                "body",
                "regions",
                "note",
                "weight_kg",
                "body_fat_pct",
                "muscle_mass_kg",
                "source",
            }
            for rec in records:
                assert required_keys.issubset(rec.keys())
            assert records[0]["mind"] == 2 and records[0]["body"] == 1
            assert records[1]["weight_kg"] == 78.4 and records[1]["muscle_mass_kg"] == 61.5
            assert records[2]["mind"] == 2 and records[2]["source"] == "signal_poll"
            assert records[3]["body"] == 0 and records[3]["source"] == "signal_poll"
            assert records[4]["weight_kg"] == 78.4 and records[4]["source"] == "voice"
        finally:
            await router.stop()


def test_biofeedback_http_log_and_trend_14d_contract(tmp_path: Path) -> None:
    """Verify locked HTTP API contract: GET /ui/biofeedback trend_14d, POST /{ui,v1}/biofeedback/log."""
    state_dir = tmp_path / "STATE"
    cfg = GatewayConfig(
        token_admin="admin-tok",
        token_peer="peer-tok",
        ui_password="ui-password-123",
    )
    cfg.biofeedback = BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00")
    db = _DurableUxDb()
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password=cfg.ui_password)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubSignalChannel()),
        approvals=cast(Any, _FakeApprovals()),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )
    client = TestClient(app)

    # 1. POST /ui/biofeedback/log rejects Bearer with 401
    r_bearer = client.post(
        "/ui/biofeedback/log",
        json={"mind": 2, "body": 1},
        headers={"Authorization": "Bearer admin-tok"},
    )
    assert r_bearer.status_code == 401

    # 2. Authenticate UI cookie; verify CSRF enforcement (403 without CSRF token)
    cookie_val, session = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(cfg.ui.cookie_name, cookie_val)

    r_no_csrf = client.post(
        "/ui/biofeedback/log",
        json={"mind": 2},
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r_no_csrf.status_code == 403

    # 3. Invalid zero mind value rejected with 422
    r_zero = client.post(
        "/ui/biofeedback/log",
        json={"mind": 0},
        headers={
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
            "X-CSRF-Token": session.csrf_token,
        },
    )
    assert r_zero.status_code == 422

    # 4. Valid POST /ui/biofeedback/log appends to body.jsonl and returns {ok, entry, snapshot} with trend_14d
    r_log = client.post(
        "/ui/biofeedback/log",
        json={
            "mind": 2,
            "body": 1,
            "regions": ["neck"],
            "note": "slept well",
            "weight_kg": 78.4,
            "body_fat_pct": 14.2,
            "muscle_mass_kg": 61.5,
            "source": "webui",
        },
        headers={
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
            "X-CSRF-Token": session.csrf_token,
        },
    )
    assert r_log.status_code == 201
    body = r_log.json()
    assert body["ok"] is True
    assert body["entry"]["mind"] == 2
    assert body["entry"]["body"] == 1
    assert body["entry"]["regions"] == ["neck"]
    assert body["entry"]["weight_kg"] == 78.4
    assert body["snapshot"]["available"] is True
    assert len(body["snapshot"]["trend_14d"]) == 1
    pt = body["snapshot"]["trend_14d"][0]
    assert pt["mind"] == 2.0
    assert pt["body"] == 1
    assert pt["weight_kg"] == 78.4
    assert pt["body_fat_pct"] == 14.2
    assert pt["muscle_mass_kg"] == 61.5

    # 5. GET /ui/biofeedback reflects trend_14d & latest_scale cleanly
    r_get = client.get(
        "/ui/biofeedback",
        headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
    )
    assert r_get.status_code == 200
    snap = r_get.json()
    assert len(snap["trend_14d"]) == 1
    assert snap["latest_scale"]["weight_kg"] == 78.4

    # 6. Bearer parity POST /v1/biofeedback/log (201 for admin, 403 for peer)
    r_v1_peer = client.post(
        "/v1/biofeedback/log",
        json={"weight_kg": 78.1},
        headers={"Authorization": "Bearer peer-tok"},
    )
    assert r_v1_peer.status_code == 403

    r_v1_admin = client.post(
        "/v1/biofeedback/log",
        json={"weight_kg": 78.1, "body_fat_pct": 14.0},
        headers={"Authorization": "Bearer admin-tok"},
    )
    assert r_v1_admin.status_code == 201
    v1_body = r_v1_admin.json()
    assert v1_body["ok"] is True
    assert v1_body["entry"]["weight_kg"] == 78.1
    # P1-1: Bearer /v1/biofeedback/log returns strictly non-PII summary (never 14-day private snapshot)
    assert "snapshot" not in v1_body
    assert "summary" in v1_body and isinstance(v1_body["summary"], dict)


# 6. New Slash Commands (/board verify [card_id] & /hotkeys)


@pytest.mark.asyncio
async def test_slash_commands_board_verify_and_hotkeys() -> None:
    """Verify /board verify [card_id] and /hotkeys [filter] in slash_commands.py."""
    names = {s.name for s in SLASH_COMMANDS}
    assert "/hotkeys" in names
    assert match_slash_command("/keys") is not None

    class _VerifyBoardStub:
        def __init__(self) -> None:
            self.calls: list[tuple[Any, ...]] = []

        async def verify_card_applicable(
            self, card_id: str, *, actor: str = "principal"
        ) -> dict[str, Any]:
            self.calls.append(("single", card_id, actor))
            return {
                "ok": True,
                "outcome": "auto_archived_obsolete",
                "applicability": {
                    "status": "obsolete",
                    "confidence": "high",
                    "reasoning": "Already fixed on main.",
                },
                "card": {"id": "WK-0194420a-1111-7000-8000-00000000abcd", "short_id": "WK-abcd"},
            }

        async def verify_all_cards(self, *, actor: str = "principal") -> dict[str, Any]:
            self.calls.append(("all", actor))
            return {
                "ok": True,
                "checked": 4,
                "counts": {
                    "kept_valid": 2,
                    "skipped_precheck_unchanged": 1,
                    "auto_rewritten_partial": 0,
                    "auto_archived_obsolete": 1,
                    "parked_needs_principal": 0,
                },
            }

    board = _VerifyBoardStub()
    env = SlashCommandEnv(
        config=None,
        db=None,
        approvals=None,
        board=board,
        surface="ui",
        source_channel="webui",
        principal_verified=True,
    )

    # /board verify <card_id>
    r1 = await execute_slash_command(env, "/board verify abcd")
    assert r1 is not None and r1.ok is True
    assert "WK-abcd" in r1.reply and "auto_archived_obsolete" in r1.reply
    assert board.calls[0] == ("single", "abcd", "principal")

    # /board verify (all)
    r2 = await execute_slash_command(env, "/board verify")
    assert r2 is not None and r2.ok is True
    assert "Verified 4 card(s)" in r2.reply and "valid: 3" in r2.reply and "archived: 1" in r2.reply
    assert board.calls[1] == ("all", "principal")

    # /hotkeys & /hotkeys voice
    r_hk = await execute_slash_command(env, "/hotkeys")
    assert r_hk is not None and r_hk.ok is True
    assert "Super+Shift+<" in r_hk.reply
    assert "Alt+Shift+F" in r_hk.reply
    assert r_hk.data["ui_action"] == "open_hotkeys_modal"

    r_hk_filter = await execute_slash_command(env, "/hotkeys voice")
    assert r_hk_filter is not None and r_hk_filter.ok is True
    assert "Ctrl+Alt+Space" in r_hk_filter.reply
    assert "Super+Shift+S" not in r_hk_filter.reply
