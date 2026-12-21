"""Unit tests for the 7-level InboundRouter priority ladder, voice STT, 5s grace, and coalescer."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.media import MediaPipeline, StagedAttachment
from tests.unit.gateway_stubs import StubWorkflowTrigger

OWNER = "11111111-2222-3333-4444-555555555555"


class _FakeChannel:
    name = "signal"

    def __init__(self, blobs: dict[str, bytes] | None = None) -> None:
        self.sent: list[str] = []
        self.reactions: list[tuple[str, int]] = []
        self._blobs = blobs or {}
        self._ts = 5000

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
        self._ts += 1
        self.sent.append(text)
        self.sent_records = getattr(self, "sent_records", [])
        self.sent_records.append(
            {
                "text": text,
                "quote_ts": quote_ts,
                "edit_timestamp": edit_timestamp,
                "sent_ts": self._ts,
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
        self.read_receipts = getattr(self, "read_receipts", [])
        self.read_receipts.append(target_ts)

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        self._ts += 1
        return OutboundResult(channel=self.name, sent_ts=self._ts)

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return self._blobs.get(attachment.attachment_id, b"dummy-bytes")


class _FakeApprovals:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def add(
        self,
        ap_id: str,
        *,
        sent_ts: int,
        risk: str = "normal",
        title: str = "Action",
    ) -> dict[str, Any]:
        item = {
            "id": ap_id,
            "sent_ts": sent_ts,
            "risk": risk,
            "title": title,
            "summary": f"Summary for {title}",
            "status": "pending",
            "note": None,
            "resolved_by": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        self.items[ap_id] = item
        return item

    async def get_pending_by_sent_ts(self, sent_ts: int) -> dict[str, Any] | None:
        for item in self.items.values():
            if item["sent_ts"] == sent_ts and item["status"] == "pending":
                return item
        return None

    async def list_active_pending(self) -> list[dict[str, Any]]:
        return [i for i in self.items.values() if i["status"] == "pending"]

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        item = self.items.get(approval_id)
        if not item or item["status"] != "pending":
            return None
        item["status"] = decision
        item["resolved_by"] = resolved_by
        item["note"] = note
        return item


class _RecordingChat:
    def __init__(self) -> None:
        self._active = False
        self._busy = False
        self.turns: list[ChatTurnInput] = []
        self.steers: list[tuple[str, list[StagedAttachment] | None]] = []
        self.follow_ups: list[tuple[str, list[StagedAttachment] | None]] = []
        self.aborted = False
        self.last_assistant_turn_id: int | None = None

    @property
    def state(self) -> str:
        return "active" if self._active else "idle"

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_busy(self) -> bool:
        return self._busy

    @property
    def last_inbound_envelope_ts(self) -> int | None:
        return None

    def status(self) -> dict[str, Any]:
        return {"state": self.state, "active": self._active, "busy": self._busy}

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def note_outbound_reply(self, text: str, *, source: str = "principal-mcp") -> bool:
        return False

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        self.turns.append(turn)
        return f"ACK:{turn.text}"

    async def steer(self, text: str, attachments: list[StagedAttachment] | None = None) -> bool:
        self.steers.append((text, attachments))
        return self._active and self._busy

    async def follow_up(self, text: str, attachments: list[StagedAttachment] | None = None) -> bool:
        self.follow_ups.append((text, attachments))
        return self._active and self._busy

    async def abort(self) -> bool:
        self.aborted = True
        return self._active

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        was = self._active
        self._active = False
        return {"closed": was, "reason": reason}

    async def reset_session(self) -> dict[str, Any]:
        self._active = False
        return {"reset": True}


def _make_router(
    tmp_path: Path,
    *,
    whisper_handler: Any = None,
    blobs: dict[str, bytes] | None = None,
) -> tuple[InboundRouter, _FakeChannel, _FakeApprovals, _RecordingChat, httpx.AsyncClient | None]:
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        attachment_grace_seconds=0.06,
        coalesce_window_seconds=0.05,
        coalesce_max_seconds=0.14,
    )
    ch = _FakeChannel(blobs=blobs)
    approvals = _FakeApprovals()
    chat = _RecordingChat()
    client = (
        httpx.AsyncClient(transport=httpx.MockTransport(whisper_handler))
        if whisper_handler
        else None
    )
    media = MediaPipeline(cfg, None, http_client=client)
    router = InboundRouter(
        cfg,
        cast(Any, None),
        ch,
        cast(Any, approvals),
        media,
        StubWorkflowTrigger(),
        chat,
    )
    return router, ch, approvals, chat, client


@pytest.mark.asyncio
async def test_priority_1_2_3_4_approvals_and_risk_guards(tmp_path: Path) -> None:
    router, ch, approvals, chat, _ = _make_router(tmp_path)
    try:
        # P1: Reaction resolves immediately (0 LLM)
        ap1 = approvals.add("AP-01", sent_ts=100, title="Deploy")
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=101,
                event_kind="reaction",
                reaction_emoji="👍",
                reaction_target_ts=100,
            )
        )
        assert ap1["status"] == "approved"
        assert ap1["resolved_by"] == "messenger:reaction"
        assert len(chat.turns) == 0

        # P2: Swipe-reply question keeps approval pending & forwards to chat with context
        ap2 = approvals.add("AP-02", sent_ts=200, title="Delete old backups")
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=201,
                event_kind="message",
                text="Which files are included?",
                quote_target_ts=200,
            )
        )
        await asyncio.sleep(0.08)
        assert ap2["status"] == "pending"
        assert len(chat.turns) == 1
        assert chat.turns[0].approval_context is not None
        assert chat.turns[0].approval_context["id"] == "AP-02"

        # P2: Swipe-reply decision resolves with note
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=202,
                event_kind="message",
                text="yes only older than 30d",
                quote_target_ts=200,
            )
        )
        assert ap2["status"] == "approved"
        assert ap2["note"] == "only older than 30d"

        # P4: High-risk approval refuses bare 'y'
        ap3 = approvals.add("AP-03", sent_ts=300, risk="high", title="Drop table")
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=301,
                event_kind="message",
                text="y",
            )
        )
        assert ap3["status"] == "pending"
        assert any("HIGH RISK" in msg for msg in ch.sent)

        # P3: /approve resolves high-risk explicitly
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=302,
                event_kind="message",
                text="/approve AP-03 verified backup",
            )
        )
        assert ap3["status"] == "approved"
        assert ap3["note"] == "verified backup"
        # P3: /approve resolves trailing 4-hex UUIDv7 handle and fails closed on collision
        ap_u1 = approvals.add(
            "AP-0194420a-1111-7000-8000-00000011affe", sent_ts=310, title="Task A"
        )
        ap_u2 = approvals.add(
            "AP-0194420a-2222-7000-8000-00000022affe", sent_ts=311, title="Task B"
        )
        ch.sent.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=312,
                event_kind="message",
                text="/approve affe",
            )
        )
        assert ap_u1["status"] == "pending" and ap_u2["status"] == "pending"
        assert any("Ambiguous handle" in m and "6 trailing hex chars" in m for m in ch.sent)

        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=313,
                event_kind="message",
                text="/approve 11affe",
            )
        )
        assert ap_u1["status"] == "approved"
        assert ap_u2["status"] == "pending"
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_priority_5_voice_note_whisper_and_error_fallback(tmp_path: Path) -> None:
    def ok_whisper(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"text": "Remind me tomorrow", "duration": 12.0})

    router, ch, _, chat, client = _make_router(
        tmp_path,
        whisper_handler=ok_whisper,
        blobs={"att-voice": b"OggS-fake-audio"},
    )
    try:
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=400,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="att-voice",
                        content_type="audio/ogg",
                        filename="voice.ogg",
                    )
                ],
            )
        )
        await asyncio.sleep(0.08)
        assert ("🎵", 400) in ch.reactions
        assert len(chat.turns) == 1
        assert "[Dictated via Signal voice note (00:12, Whisper transcript)]" in chat.turns[0].text
        assert "Remind me tomorrow" in chat.turns[0].text
    finally:
        await router.stop()
        if client:
            await client.aclose()

    # Failure fallback saves file and replies with error
    def fail_whisper(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(504, text="timeout")

    router2, ch2, _, chat2, client2 = _make_router(
        tmp_path,
        whisper_handler=fail_whisper,
        blobs={"att-voice-2": b"OggS-fake-audio"},
    )
    try:
        await router2.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=401,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="att-voice-2",
                        content_type="audio/ogg",
                        filename="fail.ogg",
                    )
                ],
            )
        )
        assert len(chat2.turns) == 0
        assert any("Whisper transcription failed" in m for m in ch2.sent)
        assert (tmp_path / "inbox" / "401_fail.ogg").is_file()
    finally:
        await router2.stop()
        if client2:
            await client2.aclose()


@pytest.mark.asyncio
async def test_priority_6_grace_and_priority_7_coalescer_and_steer(tmp_path: Path) -> None:
    router, ch, _, chat, _ = _make_router(
        tmp_path,
        blobs={"pdf-1": b"%PDF-1.4", "pdf-2": b"%PDF-1.4"},
    )
    try:
        # Case A: Attachment-only with no caption -> deterministic ack after grace
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=500,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="pdf-1",
                        content_type="application/pdf",
                        filename="report.pdf",
                    )
                ],
            )
        )
        await asyncio.sleep(0.09)
        assert len(chat.turns) == 0
        assert any("📎 Saved 500_report.pdf" in m for m in ch.sent)

        # Case B: Attachment followed by caption within grace -> bundled together
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=501,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="pdf-2",
                        content_type="application/pdf",
                        filename="invoice.pdf",
                    )
                ],
            )
        )
        await asyncio.sleep(0.02)
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=502,
                event_kind="message",
                text="Summarize this invoice",
            )
        )
        # Second bubble within coalesce window -> merged into single turn
        await asyncio.sleep(0.02)
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=503,
                event_kind="message",
                text="especially VAT",
            )
        )
        await asyncio.sleep(0.10)
        assert len(chat.turns) == 1
        assert "Summarize this invoice" in chat.turns[0].text
        assert "especially VAT" in chat.turns[0].text
        assert len(chat.turns[0].attachments) == 1
        assert chat.turns[0].attachments[0].file_path.name == "501_invoice.pdf"

        # Case C: In-flight message while chat is active + busy -> immediate 👀 + steer
        chat._active = True
        chat._busy = True
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=504,
                event_kind="message",
                text="Actually focus on net total",
            )
        )
        assert ("👀", 504) in ch.reactions
        assert len(chat.steers) == 1
        assert chat.steers[0][0] == "Actually focus on net total"

        # Case D: /close & /new when active react ⏳ immediately and run in background
        chat._busy = False
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=505,
                event_kind="message",
                text="/close",
            )
        )
        assert ("⏳", 505) in ch.reactions
        await asyncio.sleep(0.05)
        assert any("Closed" in m for m in ch.sent)

        # Case E: /status does not repeat idle (idle) when lifecycle == state
        chat._active = False
        ch.sent.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=506,
                event_kind="message",
                text="/status",
            )
        )
        assert any("`idle`" in m and "`idle` (idle)" not in m for m in ch.sent)

        # Case F: principal-chat async ask vote auto-continues straight into chat
        class _FakeAsks:
            async def handle_vote(self, **_kw: Any) -> dict[str, Any]:
                return {
                    "id": "AK-0194420a-1111-7000-8000-000000009c2d",
                    "source": "principal-chat",
                    "mode": "async",
                    "status": "answered",
                    "question": "Next step?",
                    "selected_options": ["Alpha"],
                }

        router._asks = cast(Any, _FakeAsks())
        turns_before = len(chat.turns)
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=507,
                event_kind="poll_vote",
                poll_target_ts=500,
                poll_option_indexes=[0],
            )
        )
        await asyncio.sleep(0.08)
        assert len(chat.turns) == turns_before + 1
        assert "AK-9c2d" in chat.turns[-1].text
        assert "Alpha" in chat.turns[-1].text

        # Case G: Poll vote arriving while chat is still busy uses follow_up (not steer)
        chat._active = True
        chat._busy = True
        chat.follow_ups.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=508,
                event_kind="poll_vote",
                poll_target_ts=501,
                poll_option_indexes=[0],
            )
        )
        assert len(chat.follow_ups) == 1
        assert "Alpha" in chat.follow_ups[0][0]
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_m3_read_receipt_reaction_disambiguation_quoted_inform_and_commands(
    tmp_path: Path,
) -> None:
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.informs import InformService
    from mypai.gateway.presence import PrincipalPresenceState
    from tests.unit.test_gateway_informs import (
        _FakeDesktopBridge,
        _FakeSessions,
        _InMemoryInformDb,
    )

    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        attachments_dir=tmp_path / "attachments",
        attachment_grace_seconds=0.05,
        coalesce_window_seconds=0.02,
        coalesce_max_seconds=0.06,
    )
    db = _InMemoryInformDb()
    ch = _FakeChannel()
    desktop = _FakeDesktopBridge()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    store = AttachmentStore(cfg, cast(Any, db))

    class _SubquestSessions(_FakeSessions):
        async def send_session(self, name: str, **kwargs: Any) -> dict[str, Any]:
            self.sent.append({"name": name, **kwargs})
            return {"ok": True, "name": name, "text": "Subquest analysis ready."}

    sessions = _SubquestSessions()
    informs = InformService(
        cfg,
        cast(Any, db),
        ch,
        store,
        pres,
        desktop_bridge=cast(Any, desktop),
        sessions=cast(Any, sessions),
    )
    approvals = _FakeApprovals()
    chat = _RecordingChat()
    chat.last_assistant_turn_id = 777
    media = MediaPipeline(cfg, None)
    router = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        cast(Any, approvals),
        media,
        StubWorkflowTrigger(),
        chat,
        informs=informs,
        presence=pres,
    )

    try:
        # 1. Create two informs delivered to both desktop & messenger (cc_both via desktop + manual ref)
        pres.update_desktop_state(active=True, idle_ms=0, locked=False, dnd=False, connected=True)
        inf1 = await informs.create_inform(
            title="Build A",
            body="First build summary",
            urgency="normal",
            target_channel="desktop",
            source="omp",
        )
        # Also deliver inf1 to messenger so it has BOTH desktop nid and messenger sent_ts
        inf1_ts = await informs._send_to_messenger(inf1["inform"], att_records=[])
        assert inf1_ts is not None

        inf2 = await informs.create_inform(
            title="Build B",
            body="Second build summary",
            urgency="normal",
            target_channel="messenger",
            interaction_mode="reactions",
            reaction_actions={
                "👍": {
                    "type": "session",
                    "session": "principal-chat",
                    "prompt": "Investigate Build B",
                    "quote_original": True,
                }
            },
            source="omp",
        )
        inf2_refs = await db.list_message_refs("inform", inf2["inform_id"], channel="messenger")
        inf2_ts = int(inf2_refs[0]["external_id"])

        # Add a pending approval with its own sent_ts in principal_message_refs
        ap = approvals.add("AP-0194420a-1111-7000-8000-000000009999", sent_ts=9001, title="Deploy")
        await db.save_message_ref(
            channel="messenger",
            external_id="9001",
            target_kind="approval",
            target_id=ap["id"],
        )

        # 2. Inbound read_receipt on inf1_ts -> marks inf1 read (messenger) & closes GNOME banner!
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=inf1_ts + 50,
                event_kind="read_receipt",
                read_timestamps=[inf1_ts],
            )
        )
        inf1_after = await informs.get_inform(inf1["inform_id"])
        assert inf1_after is not None
        assert inf1_after["read_channel"] == "messenger"
        assert inf1["inform_id"] in desktop.closed_requests
        assert 500 in desktop.closed_nids

        # 3. Exact reaction disambiguation: 👍 on inf2_ts dispatches inf2's session action (NOT ap!)
        #    and replies on Signal with quote_ts == inf2_ts!
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=inf2_ts + 10,
                event_kind="reaction",
                reaction_emoji="👍",
                reaction_target_ts=inf2_ts,
            )
        )
        assert ap["status"] == "pending"  # approval untouched!
        inf2_after = await informs.get_inform(inf2["inform_id"])
        assert inf2_after is not None and inf2_after["reacted_emoji"] == "👍"
        assert any(
            r["quote_ts"] == inf2_ts and "Subquest analysis ready." in r["text"]
            for r in ch.sent_records
        )

        # 4. Quoted reply to an inform -> inform-to-chat handoff + marks inform read + records chat_turn ref
        inf3 = await informs.create_inform(
            title="Morning Brief",
            body="3 tasks overdue",
            urgency="normal",
            target_channel="desktop",
            source="dagu",
        )
        inf3_ts = await informs._send_to_messenger(inf3["inform"], att_records=[])
        assert inf3_ts is not None
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=inf3_ts + 20,
                event_kind="message",
                text="Which tasks are overdue?",
                quote_target_ts=inf3_ts,
            )
        )
        await asyncio.sleep(0.08)
        assert len(chat.turns) == 1
        assert chat.turns[0].inform_id == inf3["inform_id"]
        inf3_after = await informs.get_inform(inf3["inform_id"])
        assert inf3_after is not None and inf3_after["read_channel"] == "messenger"
        assert inf3["inform_id"] in desktop.closed_requests
        # Assistant chat reply sent_ts recorded in principal_message_refs as chat_turn
        chat_refs = await db.list_message_refs("chat_turn", "777", channel="messenger")
        assert len(chat_refs) == 1

        # 5. Extracted inbound_commands.py slash commands (/dnd, /approvals, unknown)
        ch.sent.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=inf3_ts + 30,
                event_kind="message",
                text="/approvals",
            )
        )
        assert any("Open Approvals" in m for m in ch.sent)

        ch.sent.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=inf3_ts + 31,
                event_kind="message",
                text="/dnd status",
            )
        )
        assert any("DND" in m for m in ch.sent)
    finally:
        await informs.stop()
        await router.stop()
