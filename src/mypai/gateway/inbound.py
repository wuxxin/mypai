"""Deterministic inbound priority ladder, 5s attachment grace, and 2.5s/8s coalescer."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from mypai.gateway.board import BoardService
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.presence import PrincipalPresenceState
    from mypai.gateway.routing import PrincipalRoutingEngine
    from mypai.gateway.sessions import NamedSessionManager
    from mypai.gateway.voice_notes import VoiceNoteRouter

from mypai.gateway.approvals import ApprovalService, format_approval_outcome
from mypai.gateway.asks import AskService
from mypai.gateway.backends import ChatController, ChatTurnInput, WorkflowTrigger
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardParkRequest,
    BoardRequestChangesRequest,
)
from mypai.gateway.channels.base import ChannelAdapter, InboundAttachment, InboundEvent
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import short_handle
from mypai.gateway.informs import InformService
from mypai.gateway.media import MediaPipeline, StagedAttachment
from mypai.gateway.slash_commands import (
    format_approval_stepper_card,
    format_ask_stepper_card,
    handle_slash_command,
)
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)

APPROVE_EMOJIS = frozenset({"👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿", "✅"})
DENY_EMOJIS = frozenset({"👎", "👎🏻", "👎🏼", "👎🏽", "👎🏾", "👎🏿", "❌"})
INSPECT_EMOJIS = frozenset({"🔍", "🔎"})
PARK_EMOJIS = frozenset({"⏸️", "⏸"})
SKIP_EMOJIS = frozenset({"⏭️", "⏭"})
ELABORATE_EMOJIS = frozenset({"❓", "❔"})
PIN_EMOJIS = frozenset({"📌", "📍"})
EYES_EMOJIS = frozenset({"👀"})
UNDO_EMOJIS = frozenset({"↩️", "↩"})

SINGLE_SELECT_EMOJIS: dict[str, int] = {
    "1️⃣": 0,
    "1⃣": 0,
    "2️⃣": 1,
    "2⃣": 1,
    "3️⃣": 2,
    "3⃣": 2,
    "4️⃣": 3,
    "4⃣": 3,
}

EMERGENCY_STOP_REPLY = "ok, stopped, cleared pending sends too, waiting for you."
DENY_NOTE_PROMPT = "✏️ Note for Deny/Revision? Reply with text or voice, or react ⏭️ to skip"
_EDIT_WINDOW_SECONDS = 120.0
_DENY_NOTE_TTL_SECONDS = 300.0

_APPROVE_WORDS = frozenset({"y", "yes", "ja", "ok", "approve"})
_DENY_WORDS = frozenset({"n", "no", "nein", "deny"})
_BARE_APPROVE_WORDS = frozenset({"y", "yes", "ja"})
_BARE_DENY_WORDS = frozenset({"n", "no", "nein"})
_QUOTE_DECISION_RE = re.compile(r"^\s*([A-Za-z]+)(?:\s+(.*))?$", re.DOTALL)
_REVISION_REPLY_RE = re.compile(
    r"^\s*(adjust|extend|replan)\s*:\s*(.+)$", re.IGNORECASE | re.DOTALL
)
_SELECTION_LEAD_RE = re.compile(
    r"^\s*([1-9]\d*(?:\s*(?:,|\s)\s*[1-9]\d*)*)(?:(?:\s+|,\s*|\s*[-:]\s*)(.*))?$",
    re.DOTALL,
)


def parse_selection_reply(
    text: str,
    options: list[str],
    *,
    allow_multiple: bool = True,
) -> tuple[list[int], list[str], str | None] | None:
    """Deterministic 0-LLM parser for leading option numbers + optional free-text note.

    Examples:
    - ``"1,2,4 keep backhatch strictly loopback-only"`` -> ``([0, 1, 3], [...], "keep ...")``
    - ``"2 3 also check mobile"`` -> ``([1, 2], [...], "also check mobile")``
    - ``"1"`` -> ``([0], [options[0]], None)``
    """
    cleaned = text.strip()
    if not cleaned or not options:
        return None
    match = _SELECTION_LEAD_RE.match(cleaned)
    if not match:
        return None
    raw_nums = match.group(1)
    raw_note = (match.group(2) or "").strip() or None
    num_tokens = [tok for tok in re.split(r"[\s,]+", raw_nums.strip()) if tok]
    if not num_tokens:
        return None
    indexes: list[int] = []
    seen: set[int] = set()
    for tok in num_tokens:
        if not tok.isdigit():
            return None
        val = int(tok)
        if val < 1 or val > len(options):
            return None
        idx = val - 1
        if idx not in seen:
            seen.add(idx)
            indexes.append(idx)
    if not indexes:
        return None
    if not allow_multiple and len(indexes) > 1:
        return None
    selected = [options[i] for i in indexes]
    return indexes, selected, raw_note


def parse_revision_reply(text: str) -> tuple[Literal["adjust", "extend", "replan"], str] | None:
    """Parse direct swipe-reply revision syntax: ``adjust|extend|replan: <feedback>``."""
    match = _REVISION_REPLY_RE.match(text.strip())
    if not match:
        return None
    raw_kind = match.group(1).lower()
    feedback = match.group(2).strip()
    if not feedback:
        return None
    kind: Literal["adjust", "extend", "replan"] = (
        "extend" if raw_kind == "extend" else "replan" if raw_kind == "replan" else "adjust"
    )
    return kind, feedback


def _parse_quote_decision(text: str) -> tuple[str | None, str | None]:
    """Return ('approved'|'denied', note) if text starts with a decision word, else (None, None)."""
    match = _QUOTE_DECISION_RE.match(text.strip())
    if not match:
        return None, None
    word = match.group(1).lower()
    note = match.group(2).strip() if match.group(2) else None
    if word in _APPROVE_WORDS:
        return "approved", note
    if word in _DENY_WORDS:
        return "denied", note
    return None, None


def _is_voice_attachment(att: InboundAttachment) -> bool:
    return att.content_type.lower().startswith("audio/")


def _is_image_attachment(att: StagedAttachment | InboundAttachment) -> bool:
    mime = getattr(att, "mime_type", None) or getattr(att, "content_type", "")
    return str(mime).lower().startswith("image/")


class InboundRouter:
    """Routes normalized InboundEvents through the deterministic priority ladder."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase,
        channel: ChannelAdapter,
        approvals: ApprovalService,
        media: MediaPipeline,
        workflows: WorkflowTrigger,
        chat: ChatController | None,
        asks: AskService | None = None,
        informs: InformService | None = None,
        sessions: NamedSessionManager | None = None,
        presence: PrincipalPresenceState | None = None,
        routing: PrincipalRoutingEngine | None = None,
        voice_notes: VoiceNoteRouter | None = None,
        board: BoardService | Any | None = None,
        event_bus: UiEventBus | Any | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._channel = channel
        self._approvals = approvals
        self._media = media
        self._workflows = workflows
        self._chat = chat
        self._asks = asks
        self._informs = informs
        self._sessions = sessions
        self._presence = presence
        self._routing = routing
        self._voice_notes = voice_notes
        self._board = board
        self._event_bus = event_bus

        # 5s attachment-only grace state
        self._grace_task: asyncio.Task[None] | None = None
        self._grace_attachments: list[StagedAttachment] = []

        # 2.5s sliding / 8s hard-cap coalescer state
        self._coalesce_task: asyncio.Task[None] | None = None
        self._coalesce_cap_task: asyncio.Task[None] | None = None
        self._coalesce_texts: list[str] = []
        self._coalesce_attachments: list[StagedAttachment] = []
        self._coalesce_inform_id: str | None = None
        self._coalesce_approval_ctx: dict[str, Any] | None = None
        self._coalesce_envelope_ts: int | None = None
        self._coalesce_channel: str = "messenger"
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        # Phase 21 Signal Companion state: steppers, 👎 deny-note prompt, ↩️ 2m edit window, ✓✓ read tracking
        self._pending_deny_note: dict[str, Any] | None = None
        self._active_stepper: dict[str, Any] | None = None
        self._recent_selection_confirmations: dict[int, dict[str, Any]] = {}
        self._pending_edit_ask_id: str | None = None
        self._read_receipt_times: dict[int, str] = {}

    def set_active_stepper(
        self,
        stepper_kind: str,
        *,
        queue: list[dict[str, Any]],
        current_ts: int | None = None,
    ) -> None:
        """Register an active Signal triage stepper (``/approve`` or ``/askme``)."""
        if not queue:
            self._active_stepper = None
            return
        self._active_stepper = {
            "kind": stepper_kind,
            "queue": list(queue),
            "index": 0,
            "current_ts": current_ts,
        }

    async def _advance_stepper(self, *, match_target_id: str | None = None) -> bool:
        """Advance the active Signal stepper to the next waiting card, if any."""
        st = self._active_stepper
        if st is None:
            return False
        queue: list[dict[str, Any]] = st.get("queue") or []
        idx = int(st.get("index") or 0)
        if match_target_id is not None and idx < len(queue):
            cur_id = str(queue[idx].get("target_id") or "")
            if cur_id and cur_id != match_target_id:
                return False
        next_idx = idx + 1
        if next_idx >= len(queue):
            self._active_stepper = None
            return False
        st["index"] = next_idx
        item = queue[next_idx]
        if st["kind"] == "askme":
            text = format_ask_stepper_card(item["ask"], index=next_idx, total=len(queue))
        else:
            text = format_approval_stepper_card(
                item, index=next_idx, total=len(queue), dagu_base_url=self._cfg.dagu_base_url
            )
        send_res = await self._channel.send_message(text, text_mode="styled")
        st["current_ts"] = send_res.sent_ts
        if (
            send_res.sent_ts is not None
            and self._db is not None
            and hasattr(self._db, "save_message_ref")
        ):
            try:
                await self._db.save_message_ref(
                    channel="messenger",
                    external_id=str(send_res.sent_ts),
                    target_kind=str(item.get("target_kind") or "approval"),
                    target_id=str(item.get("target_id") or ""),
                    is_primary=False,
                )
            except Exception:
                log.debug("Could not save stepper next-card ref", exc_info=True)
        return True

    async def _handle_emergency_stop(self) -> None:
        """Priority-0 ``xxx`` / ``/stop`` instant stop: abort chat, cancel timers, purge queue."""
        for task in (self._grace_task, self._coalesce_task, self._coalesce_cap_task):
            if task is not None and not task.done():
                task.cancel()
        self._grace_task = None
        self._coalesce_task = None
        self._coalesce_cap_task = None
        self._grace_attachments.clear()
        self._coalesce_texts.clear()
        self._coalesce_attachments.clear()
        self._coalesce_inform_id = None
        self._coalesce_approval_ctx = None
        self._coalesce_envelope_ts = None
        self._pending_deny_note = None
        self._pending_edit_ask_id = None

        if self._chat is not None:
            try:
                await self._chat.abort()
            except Exception:
                log.debug("Emergency stop chat.abort() failed", exc_info=True)

        purge_fn = getattr(self._channel, "purge_queue", None)
        if callable(purge_fn):
            purge_fn(reason="emergency_stop")

        await self._channel.send_message(EMERGENCY_STOP_REPLY)
        await self._log_system_event("Principal triggered Priority-0 emergency stop (xxx)")

    async def _log_system_event(self, content: str) -> None:
        """Persist a gateway-handled operational event so principal-chat never loses context."""
        if self._db is None or not hasattr(self._db, "insert_gateway_event"):
            return
        try:
            await self._db.insert_gateway_event(
                event_kind="router",
                source="router",
                channel="messenger",
                summary=content[:600],
                ttl_seconds=self._cfg.gateway_event_ttl_seconds,
            )
        except Exception:
            log.debug("Could not log gateway operational event", exc_info=True)

    async def _read_live_mesh_peers(self) -> list[dict[str, Any]]:
        """Deterministic 0-LLM probe of omp daemon.sock roster for /status (never wakes an LLM)."""
        from mypai.omp_mesh import probe_mesh_peers

        return await probe_mesh_peers(self._cfg.omp_daemon_dir, build_label="gateway-status")

    async def _lookup_messenger_ref(self, ts: int) -> dict[str, Any] | None:
        """Look up a Signal sent_ts in principal_message_refs across 'messenger' and 'signal'."""
        if self._db is None or not hasattr(self._db, "lookup_message_ref"):
            return None
        ext = str(ts)
        for chan in ("messenger", "signal"):
            ref = await self._db.lookup_message_ref(chan, ext)
            if ref is not None:
                return ref
        return None

    def _spawn_bg(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.warning("Router background task %s failed: %s", name, exc)

        task.add_done_callback(_done)
        return task

    async def stop(self) -> None:
        tasks: list[asyncio.Task[Any]] = [
            t
            for t in (self._grace_task, self._coalesce_task, self._coalesce_cap_task)
            if t is not None and not t.done()
        ]
        tasks.extend(t for t in list(self._bg_tasks) if not t.done())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()

    async def handle_event(self, event: InboundEvent) -> None:
        """Main entrypoint for all allowlisted, deduplicated inbound events."""
        # Priority 0: Inbound Signal read receipt -> mark matching informs read & close GNOME
        if event.event_kind == "read_receipt":
            await self._handle_read_receipt(event)
            return

        is_messenger = event.channel in ("signal", "messenger")
        if (
            self._presence is not None
            and is_messenger
            and event.event_kind in ("message", "reaction", "poll_vote", "attachment")
        ):
            self._presence.record_interaction("signal")

        if (
            is_messenger
            and event.event_kind in ("message", "attachment")
            and event.envelope_ts > 0
            and hasattr(self._channel, "send_read_receipt")
        ):
            self._spawn_bg(
                self._channel.send_read_receipt(event.envelope_ts),
                name=f"read-receipt-{event.envelope_ts}",
            )

        # Priority 0b: Instant emergency stop (`xxx` / `/stop`) — aborts chat, cancels timers, purges queue
        if (
            event.event_kind == "message"
            and not event.attachments
            and event.text.strip().lower() in ("xxx", "/stop")
        ):
            await self._handle_emergency_stop()
            return

        # Priority 1: Emoji reaction on pending inform, approval, or ask (0 ms)
        if event.event_kind == "reaction":
            await self._handle_reaction(event)
            return

        # Priority 1b: Native Signal poll vote (0 ms) -> Asks
        if event.event_kind == "poll_vote":
            if event.poll_target_ts is not None and self._asks is not None:
                voted = await self._asks.handle_vote(
                    poll_target_ts=event.poll_target_ts,
                    option_indexes=event.poll_option_indexes,
                )
                if voted is not None:
                    await self._handle_ask_resolved_ux(
                        voted,
                        channel=event.channel,
                        envelope_ts=event.envelope_ts,
                    )
            return

        # Priority 1c: Syncthing inbox file drops (debounced local files, no Signal reactions)
        if event.channel == "syncthing" and event.event_kind == "file":
            await self._handle_syncthing_files(event)
            return

        # Priority 5: Voice note(s) (audio/*) -> Dictation -> VoiceNoteRouter -> re-enter router on chat
        voice_atts = [a for a in event.attachments if _is_voice_attachment(a)]
        if voice_atts:
            non_voice_atts = [a for a in event.attachments if not _is_voice_attachment(a)]
            if event.channel in ("signal", "messenger"):
                await self._channel.send_reaction("🎵", event.envelope_ts)
            for idx, voice_att in enumerate(voice_atts):
                is_last = idx == len(voice_atts) - 1
                await self._handle_voice_note(
                    event,
                    voice_att,
                    remaining_atts=non_voice_atts if is_last else [],
                    signal_explicit_cue_only=self._cfg.voice_notes.signal_explicit_cue_only,
                    send_reaction=False,
                )
            return

        # Priority 6: Non-voice attachment-only (no text) -> 5s grace
        if event.attachments and not event.text.strip():
            await self._handle_attachment_only(event)
            return

        # Stage any inline attachments accompanying text right away
        inline_staged: list[StagedAttachment] = []
        for att in event.attachments:
            try:
                staged = await self._media.stage_attachment(
                    self._channel,
                    att,
                    envelope_ts=event.envelope_ts,
                    persist_pending=False,
                )
                inline_staged.append(staged)
            except Exception as exc:
                await self._channel.send_message(f"⚠️ Could not save attachment: {exc}")

        # Cancel any running 5s attachment grace timer and absorb its attachments
        absorbed = self._absorb_grace_attachments()
        all_attachments = absorbed + inline_staged

        text = event.text.strip()
        if not text:
            return

        # Priority 1d: Pending 👎 deny/revision note capture (accepts text or transcribed voice reply)
        if self._pending_deny_note is not None and not text.startswith("/"):
            pdn = self._pending_deny_note
            if (time.monotonic() - float(pdn.get("created_mono") or 0.0)) > _DENY_NOTE_TTL_SECONDS:
                self._pending_deny_note = None
            else:
                matches_quote = event.quote_target_ts in (
                    None,
                    pdn.get("prompt_ts"),
                    pdn.get("card_ts"),
                )
                if matches_quote:
                    self._pending_deny_note = None
                    await self._complete_pending_deny_note(
                        pdn, note=text, envelope_ts=event.envelope_ts
                    )
                    return

        # Priority 1e: Pending ↩️ 2-minute selection edit reply
        if (
            self._pending_edit_ask_id is not None
            and not text.startswith("/")
            and self._asks is not None
        ):
            edit_ask_id = self._pending_edit_ask_id
            self._pending_edit_ask_id = None
            ask_row = (
                await self._asks.get_ask(edit_ask_id) if hasattr(self._asks, "get_ask") else None
            )
            if ask_row is not None:
                opts = list(ask_row.get("options") or [])
                parsed_sel = parse_selection_reply(
                    text, opts, allow_multiple=bool(ask_row.get("allow_multiple", True))
                )
                if parsed_sel is not None:
                    idxs, selected, sel_note = parsed_sel
                    await self._log_system_event(
                        f"Principal edited selection on {short_handle(edit_ask_id)} -> {selected}"
                    )
                    await self._send_selection_confirmation(
                        ask_id=edit_ask_id,
                        indexes=idxs,
                        selected=selected,
                        note=sel_note,
                        card_ts=event.quote_target_ts,
                        reply_ts=event.envelope_ts,
                    )
                    return

        # Priority 2: Swipe-reply (quote) on pending approval, board card, or ask (0 ms)
        if event.quote_target_ts is not None:
            # 2a. Check pending ask (deterministic 0-LLM `1,2,4 <optional note>` grammar)
            if self._asks is not None:
                pending_ask = await self._lookup_pending_ask_by_ts(event.quote_target_ts)
                if pending_ask is not None:
                    handled_ask = await self._handle_ask_swipe_reply(
                        pending_ask,
                        text=text,
                        card_ts=event.quote_target_ts,
                        envelope_ts=event.envelope_ts,
                    )
                    if handled_ask:
                        return

            # 2b. Check board card or board-gate inform (direct `adjust|extend|replan: ...` 1-step revision)
            rev_parsed = parse_revision_reply(text)
            if rev_parsed is not None:
                board_card_id = await self._lookup_board_card_id_by_ts(event.quote_target_ts)
                if board_card_id is not None and self._board is not None:
                    rev_kind, rev_feedback = rev_parsed
                    card = await self._board.request_changes(
                        board_card_id,
                        BoardRequestChangesRequest(kind=rev_kind, feedback=rev_feedback),
                        actor="signal:reply",
                    )
                    await self._channel.send_reaction("✅", event.envelope_ts)
                    await self._channel.send_message(
                        f"🔁 **Changes requested** · `{card['short_id']}` (`{rev_kind}`) — {rev_feedback[:160]}",
                        text_mode="styled",
                    )
                    await self._advance_stepper(match_target_id=board_card_id)
                    return

            # 2c. Pending AP- approval swipe-reply (decision word or `adjust|extend|replan: ...`)
            pending_ap = await self._approvals.get_pending_by_sent_ts(event.quote_target_ts)
            if pending_ap is not None:
                if rev_parsed is not None:
                    rev_kind, rev_feedback = rev_parsed
                    resolved = await self._approvals.resolve_approval(
                        pending_ap["id"],
                        decision="denied",
                        resolved_by="messenger:reply",
                        note=f"{rev_kind}: {rev_feedback}",
                    )
                    if resolved is not None:
                        await self._channel.send_reaction("✅", event.envelope_ts)
                        outcome_msg = format_approval_outcome(
                            resolved, "denied", dagu_base_url=self._cfg.dagu_base_url
                        )
                        await self._channel.send_message(outcome_msg, text_mode="styled")
                        await self._log_system_event(
                            f"Principal swipe-replied {rev_kind} on {short_handle(str(resolved['id']))}: {rev_feedback}"
                        )
                        await self._advance_stepper(match_target_id=str(resolved["id"]))
                    return
                decision, note = _parse_quote_decision(text)
                if decision is not None:
                    resolved = await self._approvals.resolve_approval(
                        pending_ap["id"],
                        decision=decision,
                        resolved_by="messenger:reply",
                        note=note,
                    )
                    if resolved is not None:
                        await self._channel.send_reaction("✅", event.envelope_ts)
                        outcome_msg = format_approval_outcome(
                            resolved, decision, dagu_base_url=self._cfg.dagu_base_url
                        )
                        await self._channel.send_message(outcome_msg, text_mode="styled")
                        note_part = f" (note: {note})" if note else ""
                        await self._log_system_event(
                            f"Principal swipe-replied {decision} on {short_handle(str(resolved['id']))} "
                            f"({resolved['title']}){note_part}"
                        )
                        await self._advance_stepper(match_target_id=str(resolved["id"]))
                    return
                # Question on a pending approval -> keep pending, route to chat with context
                await self._route_chat_text(
                    event.channel,
                    text,
                    attachments=all_attachments,
                    approval_ctx=pending_ap,
                    envelope_ts=event.envelope_ts,
                )
                return

        # Priority 3: Slash command (0 ms, deterministic)
        if text.startswith("/"):
            await self._handle_slash_command(text, all_attachments, envelope_ts=event.envelope_ts)
            return

        # Priority 4: Optional bare single-approval shortcut (normal risk, <5m old)
        if self._cfg.allow_bare_single_approval and not all_attachments:
            bare = text.lower()
            if bare in _BARE_APPROVE_WORDS or bare in _BARE_DENY_WORDS:
                handled = await self._try_bare_approval(bare)
                if handled:
                    return

        # Check if quoting an inform (inform-to-chat handoff + immediate cross-channel read sync)
        inform_id: str | None = None
        if event.quote_target_ts is not None:
            inform_id = await self._resolve_quoted_inform_id(event.quote_target_ts)
            if inform_id is not None and self._informs is not None:
                try:
                    await self._informs.mark_read(
                        inform_id,
                        read_channel="messenger",
                        actor="signal:quote",
                    )
                except Exception:
                    log.debug(
                        "Failed to mark quoted inform %s read on reply", inform_id, exc_info=True
                    )

        # Priority 7: Normal chat (in-flight steer vs 2.5s/8s coalescer)
        await self._route_chat_text(
            event.channel,
            text,
            attachments=all_attachments,
            inform_id=inform_id,
            envelope_ts=event.envelope_ts,
        )

    async def _handle_read_receipt(self, event: InboundEvent) -> None:
        """Sync inbound Signal ✓✓ read receipts: track read_at, cancel unread-timeout escalations & close GNOME."""
        if not event.read_timestamps:
            return
        now_iso = iso_utc(datetime.now(timezone.utc)) or ""
        for ts in event.read_timestamps:
            self._read_receipt_times[ts] = now_iso
            inform_id: str | None = None
            ref = await self._lookup_messenger_ref(ts)
            if ref is not None:
                ref_kind = str(ref.get("target_kind") or "")
                ref_id = str(ref.get("target_id") or "")
                if ref_kind == "inform" and ref_id:
                    inform_id = ref_id
                elif ref_kind == "chat_turn" and ref_id and self._event_bus is not None:
                    try:
                        self._event_bus.publish(
                            "chat",
                            {
                                "type": "chat_read_receipt",
                                "turn_id": int(ref_id) if ref_id.isdigit() else ref_id,
                                "sent_ts": ts,
                                "read_at": now_iso,
                                "source_channel": "signal",
                            },
                        )
                    except Exception:
                        pass
            if inform_id is None and self._informs is not None:
                for chan in ("messenger", "signal"):
                    inf = await self._informs.get_inform_by_message_ref(chan, str(ts))
                    if inf is not None:
                        inform_id = str(inf["id"])
                        break
            if inform_id is not None and self._informs is not None:
                await self._informs.mark_read(
                    inform_id,
                    read_channel="signal",
                    actor="signal:read_receipt",
                    silent=True,
                )

    async def _lookup_pending_ask_by_ts(self, sent_ts: int) -> dict[str, Any] | None:
        if self._asks is None:
            return None
        if hasattr(self._asks, "get_pending_by_sent_ts"):
            ask = await self._asks.get_pending_by_sent_ts(sent_ts)
            if ask is not None:
                return ask
        ref = await self._lookup_messenger_ref(sent_ts)
        if ref is not None and ref.get("target_kind") == "ask" and hasattr(self._asks, "get_ask"):
            ask = await self._asks.get_ask(str(ref["target_id"]))
            if ask is not None and ask.get("status") == "pending":
                return ask
        return None

    async def _lookup_board_card_id_by_ts(self, sent_ts: int) -> str | None:
        ref = await self._lookup_messenger_ref(sent_ts)
        if ref is not None:
            kind = str(ref.get("target_kind") or "")
            tid = str(ref.get("target_id") or "")
            if kind == "board_card" and tid:
                return tid
            if kind == "inform" and tid and self._informs is not None:
                inf = await self._informs.get_inform(tid)
                if isinstance(inf, dict):
                    meta = inf.get("metadata")
                    if isinstance(meta, dict) and meta.get("board_card_id"):
                        return str(meta["board_card_id"])
        if self._informs is not None:
            for chan in ("messenger", "signal"):
                inf = await self._informs.get_inform_by_message_ref(chan, str(sent_ts))
                if isinstance(inf, dict):
                    meta = inf.get("metadata")
                    if isinstance(meta, dict) and meta.get("board_card_id"):
                        return str(meta["board_card_id"])
        return None

    async def _send_selection_confirmation(
        self,
        *,
        ask_id: str,
        indexes: list[int],
        selected: list[str],
        note: str | None,
        card_ts: int | None,
        reply_ts: int | None,
    ) -> None:
        badge = short_handle(ask_id)
        num_str = ", ".join(str(i + 1) for i in indexes)
        sel_str = ", ".join(selected)
        note_bit = f" · note: {note}" if note else ""
        msg = f"✅ **{badge}** → {num_str} ({sel_str}){note_bit}\n*React ↩️ within 2m to edit*"
        if reply_ts is not None:
            await self._channel.send_reaction("✅", reply_ts)
        elif card_ts is not None:
            await self._channel.send_reaction("✅", card_ts)
        res = await self._channel.send_message(msg, text_mode="styled")
        if res.sent_ts is not None:
            self._recent_selection_confirmations[res.sent_ts] = {
                "ask_id": ask_id,
                "card_ts": card_ts,
                "expires_mono": time.monotonic() + _EDIT_WINDOW_SECONDS,
                "selected": list(selected),
                "note": note,
            }

    async def _handle_ask_swipe_reply(
        self,
        ask: dict[str, Any],
        *,
        text: str,
        card_ts: int,
        envelope_ts: int,
    ) -> bool:
        assert self._asks is not None
        ask_id = str(ask["id"])
        options: list[str] = list(ask.get("options") or [])
        allow_multiple = bool(ask.get("allow_multiple"))
        if options:
            parsed = parse_selection_reply(text, options, allow_multiple=allow_multiple)
            if parsed is None:
                return False
            indexes, selected, note = parsed
            ans_text = ", ".join(selected) + (f" — {note}" if note else "")
            resolved = await self._asks.answer_ask(
                ask_id,
                selected_options=selected,
                answer=ans_text,
                resolved_by="signal:reply",
            )
            if resolved is not None:
                await self._send_selection_confirmation(
                    ask_id=ask_id,
                    indexes=indexes,
                    selected=selected,
                    note=note,
                    card_ts=card_ts,
                    reply_ts=envelope_ts,
                )
                await self._log_system_event(
                    f"Principal answered ask {short_handle(ask_id)} via swipe-reply -> {ans_text}"
                )
                await self._advance_stepper(match_target_id=ask_id)
            return True

        # Free-text ask swipe-reply
        resolved = await self._asks.answer_ask(
            ask_id,
            answer=text,
            resolved_by="signal:reply",
        )
        if resolved is not None:
            await self._channel.send_reaction("✅", envelope_ts)
            await self._log_system_event(
                f"Principal answered free-text ask {short_handle(ask_id)} via swipe-reply"
            )
            await self._advance_stepper(match_target_id=ask_id)
            return True
        return False

    async def _start_deny_note_prompt(
        self,
        *,
        target_kind: str,
        target_id: str,
        card_ts: int,
        gate: str | None = None,
    ) -> None:
        res = await self._channel.send_message(DENY_NOTE_PROMPT, text_mode="styled")
        self._pending_deny_note = {
            "target_kind": target_kind,
            "target_id": target_id,
            "card_ts": card_ts,
            "prompt_ts": res.sent_ts,
            "gate": gate,
            "created_mono": time.monotonic(),
        }

    async def _complete_pending_deny_note(
        self,
        pdn: dict[str, Any],
        *,
        note: str | None,
        envelope_ts: int | None = None,
    ) -> None:
        kind = str(pdn.get("target_kind") or "")
        tid = str(pdn.get("target_id") or "")
        card_ts = pdn.get("card_ts")
        ack_ts = envelope_ts or card_ts

        if kind == "approval":
            resolved = await self._approvals.resolve_approval(
                tid,
                decision="denied",
                resolved_by="messenger:reaction",
                note=note,
            )
            if resolved is not None:
                if ack_ts is not None:
                    await self._channel.send_reaction("✅", int(ack_ts))
                note_part = f" ({note})" if note else ""
                await self._log_system_event(f"Principal denied {short_handle(tid)}{note_part}")
                await self._advance_stepper(match_target_id=tid)
            return

        if kind == "board_card" and self._board is not None:
            if note and note.strip():
                rev = parse_revision_reply(note)
                rev_kind: Literal["adjust", "extend", "replan"] = rev[0] if rev else "adjust"
                rev_fb = rev[1] if rev else note.strip()
                card = await self._board.request_changes(
                    tid,
                    BoardRequestChangesRequest(kind=rev_kind, feedback=rev_fb),
                    actor="signal:reaction",
                )
                if ack_ts is not None:
                    await self._channel.send_reaction("✅", int(ack_ts))
                await self._log_system_event(
                    f"Principal requested changes ({rev_kind}) on {card['short_id']}: {rev_fb[:140]}"
                )
            else:
                card = await self._board.park_card(
                    tid,
                    BoardParkRequest(reason="paused-in-review", note="Skipped deny note on Signal"),
                    actor="signal:reaction",
                )
                if ack_ts is not None:
                    await self._channel.send_reaction("✅", int(ack_ts))
                await self._log_system_event(
                    f"Principal parked {card['short_id']} (paused-in-review)"
                )
            await self._advance_stepper(match_target_id=tid)

    async def _attach_inspect_artifacts(
        self,
        *,
        target_kind: str,
        target_id: str,
    ) -> bool:
        """Handle ``🔍`` reaction: attach full plan and/or ``diff.png`` + ``diff.html``."""
        attach_paths: list[str] = []
        caption_lines: list[str] = []

        if target_kind == "approval":
            ap = (
                await self._approvals.get_approval(target_id)
                if hasattr(self._approvals, "get_approval")
                else None
            )
            if ap is None:
                return False
            caption_lines.append(f"🔍 **{short_handle(target_id)}** · {ap.get('title', '')}")
            plan_path = str(ap.get("plan_file_path") or "").strip()
            if plan_path and Path(plan_path).expanduser().is_file():
                attach_paths.append(str(Path(plan_path).expanduser()))
            elif ap.get("summary"):
                caption_lines.append(str(ap["summary"])[:1800])
            await self._channel.send_message(
                "\n\n".join(caption_lines),
                attachments=attach_paths or None,
                text_mode="styled",
            )
            return True

        if target_kind == "board_card" and self._board is not None:
            card = await self._board.get_card(target_id)
            if card is None:
                return False
            caption_lines.append(f"🔍 **{card['short_id']}** · {card.get('title', '')}")
            try:
                plan_info = await self._board.get_card_plan(target_id)
                p_path = str(plan_info.get("plan_path") or "").strip()
                if p_path and Path(p_path).is_file():
                    attach_paths.append(p_path)
                if plan_info.get("plan_summary"):
                    caption_lines.append(str(plan_info["plan_summary"])[:1000])
            except Exception:
                pass
            try:
                artifacts = await self._board.list_card_artifacts(target_id)
                raw_scope = str(card.get("privacy_scope") or "private_required")
                scope: Literal["non_private", "private_required"] = (
                    "non_private" if raw_scope == "non_private" else "private_required"
                )
                work_root = self._board.resolve_work_root(scope, str(card["id"])).resolve()
                for art in artifacts:
                    rel_name = str(art.get("name") or "").strip()
                    base_name = Path(rel_name).name
                    if base_name not in ("diff.png", "diff.html"):
                        continue
                    raw_path = str(art.get("path") or art.get("file_path") or "").strip()
                    cand = Path(raw_path) if raw_path else (work_root / rel_name)
                    try:
                        resolved_cand = cand.resolve()
                        if resolved_cand.is_relative_to(work_root) and resolved_cand.is_file():
                            fpath = str(resolved_cand)
                            if fpath not in attach_paths:
                                attach_paths.append(fpath)
                    except OSError:
                        continue
            except Exception:
                pass
            await self._channel.send_message(
                "\n\n".join(caption_lines),
                attachments=attach_paths or None,
                text_mode="styled",
            )
            return True

        return False

    async def _fetch_referenced_text(
        self,
        *,
        target_kind: str,
        target_id: str,
    ) -> tuple[str, str]:
        """Return ``(title, body)`` for a referenced ``chat_turn``, ``inform``, ``approval``, or ``board_card``."""
        if (
            target_kind == "chat_turn"
            and self._db is not None
            and hasattr(self._db, "get_chat_turn")
        ):
            row = await self._db.get_chat_turn(int(target_id)) if target_id.isdigit() else None
            if row is not None:
                content = str(row.get("content") or "").strip()
                first_line = content.splitlines()[0].strip()[:100] if content else "Chat note"
                return first_line, content
        if target_kind == "inform" and self._informs is not None:
            inf = await self._informs.get_inform(target_id)
            if inf is not None:
                title = str(inf.get("title") or inf.get("source") or "Notice").strip()
                body = str(inf.get("body") or title).strip()
                return title, body
        if target_kind == "approval" and hasattr(self._approvals, "get_approval"):
            ap = await self._approvals.get_approval(target_id)
            if ap is not None:
                return str(ap.get("title") or target_id), str(ap.get("summary") or "")
        if target_kind == "board_card" and self._board is not None:
            card = await self._board.get_card(target_id)
            if card is not None:
                return str(card.get("title") or target_id), str(card.get("description") or "")
        return "", ""

    async def _handle_reaction(self, event: InboundEvent) -> None:
        if event.reaction_is_remove or event.reaction_target_ts is None:
            return
        emoji = (event.reaction_emoji or "").strip()
        if not emoji:
            return

        target_ts = event.reaction_target_ts

        # 0a. ⏭️ Skip pending deny note or skip active stepper item
        if emoji in SKIP_EMOJIS:
            if self._pending_deny_note is not None:
                pdn = self._pending_deny_note
                if target_ts in (pdn.get("prompt_ts"), pdn.get("card_ts")):
                    self._pending_deny_note = None
                    await self._complete_pending_deny_note(pdn, note=None, envelope_ts=target_ts)
                    return
            if self._active_stepper is not None:
                advanced = await self._advance_stepper()
                if not advanced:
                    await self._channel.send_message(
                        "✅ **Stepper complete** · no more items.", text_mode="styled"
                    )
                return

        # 0b. ↩️ Edit selection within 2-minute window
        if emoji in UNDO_EMOJIS and target_ts in self._recent_selection_confirmations:
            rec = self._recent_selection_confirmations[target_ts]
            if time.monotonic() <= float(rec.get("expires_mono") or 0.0):
                ask_id = str(rec["ask_id"])
                self._pending_edit_ask_id = ask_id
                await self._channel.send_message(
                    f"↩️ **Editing `{short_handle(ask_id)}`** — reply with updated option numbers "
                    "(e.g. `1,3 <optional note>`).",
                    text_mode="styled",
                )
                return
            self._recent_selection_confirmations.pop(target_ts, None)

        decision: str | None = None
        if emoji in APPROVE_EMOJIS:
            decision = "approved"
        elif emoji in DENY_EMOJIS:
            decision = "denied"

        # 1. Exact disambiguation via principal_message_refs FIRST across informs, approvals, asks, board_card, chat_turn
        ref = await self._lookup_messenger_ref(target_ts)
        if ref is not None:
            kind = str(ref.get("target_kind") or "")
            target_id = str(ref.get("target_id") or "")

            # Universal 📌 save to Work Board ideas
            if emoji in PIN_EMOJIS and self._board is not None and target_id:
                title, body = await self._fetch_referenced_text(
                    target_kind=kind, target_id=target_id
                )
                if body:
                    card = await self._board.create_card(
                        BoardCardCreateRequest(
                            title=(title or body[:100])[:160],
                            description=body,
                            source="principal",
                            privacy_scope="private_required",
                            status="ideas",
                            metadata={
                                "ref_kind": kind,
                                "ref_id": target_id,
                                "origin": "signal:pin",
                                "tags": ["pinned", f"ref:{kind}"],
                            },
                        ),
                        actor="signal:pin",
                    )
                    await self._channel.send_reaction("✅", target_ts)
                    await self._log_system_event(
                        f"Principal pinned {kind} {target_id} -> Work Board idea {card['short_id']}"
                    )
                    return

            # Universal ❓ elaborate in principal-chat
            if emoji in ELABORATE_EMOJIS and target_id:
                title, body = await self._fetch_referenced_text(
                    target_kind=kind, target_id=target_id
                )
                if body:
                    await self._route_chat_text(
                        event.channel,
                        f"Please elaborate concisely on this item ({title}):\n\n{body[:1200]}",
                        envelope_ts=event.envelope_ts,
                    )
                    return

            # Handle chat_turn reactions (👍 approve attached draft/proposal)
            if kind == "chat_turn" and target_id:
                if emoji in APPROVE_EMOJIS:
                    title, body = await self._fetch_referenced_text(
                        target_kind="chat_turn", target_id=target_id
                    )
                    await self._channel.send_reaction("✅", target_ts)
                    if body:
                        await self._route_chat_text(
                            event.channel,
                            f"Approved (👍) — please proceed with the proposal/draft from your previous message ({title}):\n\n{body[:1000]}",
                            envelope_ts=event.envelope_ts,
                        )
                    return
                return

            # Handle board_card reactions directly (from /approve stepper)
            if kind == "board_card" and self._board is not None and target_id:
                if emoji in INSPECT_EMOJIS:
                    await self._attach_inspect_artifacts(
                        target_kind="board_card", target_id=target_id
                    )
                    return
                if emoji in PARK_EMOJIS:
                    card = await self._board.park_card(
                        target_id,
                        BoardParkRequest(reason="paused-in-review"),
                        actor="signal:reaction",
                    )
                    await self._channel.send_reaction("✅", target_ts)
                    await self._log_system_event(f"Principal parked {card['short_id']} via ⏸️")
                    await self._advance_stepper(match_target_id=target_id)
                    return
                if emoji in APPROVE_EMOJIS:
                    card_row = await self._board.get_card(target_id)
                    if card_row is not None:
                        if (
                            card_row.get("needs_plan_approval")
                            or card_row.get("status") == "planned"
                        ):
                            await self._board.approve_plan(target_id, actor="signal:reaction")
                        elif card_row.get("status") == "review":
                            await self._board.ship_card(target_id, actor="signal:reaction")
                        await self._channel.send_reaction("✅", target_ts)
                        await self._advance_stepper(match_target_id=target_id)
                    return
                if emoji in DENY_EMOJIS:
                    await self._start_deny_note_prompt(
                        target_kind="board_card", target_id=target_id, card_ts=target_ts
                    )
                    return
                return

            # Handle inform reactions (including 👀 silent mark-read and board-gate 🔍/⏸️/👎)
            if kind == "inform" and self._informs is not None and target_id:
                if emoji in EYES_EMOJIS:
                    await self._informs.mark_read(
                        target_id,
                        read_channel="signal",
                        actor="signal:eyes",
                        silent=True,
                    )
                    await self._channel.send_reaction("✅", target_ts)
                    return
                inf_row = await self._informs.get_inform(target_id)
                inf_meta = inf_row.get("metadata") if isinstance(inf_row, dict) else None
                board_card_id = (
                    str(inf_meta.get("board_card_id") or "").strip()
                    if isinstance(inf_meta, dict)
                    else ""
                )
                board_gate = (
                    str(inf_meta.get("board_gate") or "").strip()
                    if isinstance(inf_meta, dict)
                    else ""
                )
                if board_card_id and self._board is not None:
                    if emoji in INSPECT_EMOJIS:
                        await self._attach_inspect_artifacts(
                            target_kind="board_card", target_id=board_card_id
                        )
                        return
                    if emoji in PARK_EMOJIS:
                        card = await self._board.park_card(
                            board_card_id,
                            BoardParkRequest(reason="paused-in-review"),
                            actor="signal:reaction",
                        )
                        await self._channel.send_reaction("✅", target_ts)
                        await self._log_system_event(f"Principal parked {card['short_id']} via ⏸️")
                        return
                    if emoji in DENY_EMOJIS and board_gate in ("plan_approval", "review_ship"):
                        await self._start_deny_note_prompt(
                            target_kind="board_card",
                            target_id=board_card_id,
                            card_ts=target_ts,
                            gate=board_gate,
                        )
                        return

                await self._informs.react(
                    target_id,
                    emoji=emoji,
                    channel="messenger",
                    original_ts=target_ts,
                )
                await self._log_system_event(
                    f"Principal reacted {emoji} on inform {short_handle(target_id)}"
                )
                return

            # Handle approval reactions
            if kind == "approval" and target_id:
                if emoji in INSPECT_EMOJIS:
                    await self._attach_inspect_artifacts(
                        target_kind="approval", target_id=target_id
                    )
                    return
                if decision == "approved":
                    resolved = await self._approvals.resolve_approval(
                        target_id,
                        decision="approved",
                        resolved_by="messenger:reaction",
                    )
                    if resolved is not None:
                        await self._channel.send_reaction("✅", target_ts)
                        await self._log_system_event(
                            f"Principal reacted {emoji} -> approved on {short_handle(str(resolved['id']))} "
                            f"({resolved['title']})"
                        )
                        await self._advance_stepper(match_target_id=str(resolved["id"]))
                    return
                if decision == "denied":
                    await self._start_deny_note_prompt(
                        target_kind="approval", target_id=target_id, card_ts=target_ts
                    )
                    return
                return

            # Handle ask reactions (1️⃣–4️⃣ single-select & 👍/👎 finalize/cancel)
            if kind == "ask" and self._asks is not None and target_id:
                if emoji in SINGLE_SELECT_EMOJIS:
                    ask_row = (
                        await self._asks.get_ask(target_id)
                        if hasattr(self._asks, "get_ask")
                        else None
                    )
                    if ask_row is not None and ask_row.get("status") == "pending":
                        opt_idx = SINGLE_SELECT_EMOJIS[emoji]
                        opts = list(ask_row.get("options") or [])
                        if 0 <= opt_idx < len(opts):
                            picked = opts[opt_idx]
                            answered = await self._asks.answer_ask(
                                target_id,
                                selected_options=[picked],
                                answer=picked,
                                resolved_by="signal:reaction",
                            )
                            if answered is not None:
                                await self._channel.send_reaction("✅", target_ts)
                                await self._log_system_event(
                                    f"Principal selected {emoji} ({picked}) on ask {short_handle(target_id)}"
                                )
                                await self._advance_stepper(match_target_id=target_id)
                    return
                if decision is not None and hasattr(self._asks, "finalize_ask_by_sent_ts"):
                    action = "finalize" if decision == "approved" else "cancel"
                    finalized = await self._asks.finalize_ask_by_sent_ts(
                        target_ts,
                        action=action,
                        resolved_by="messenger:reaction",
                    )
                    if finalized is not None:
                        await self._channel.send_reaction("✅", target_ts)
                        await self._handle_ask_resolved_ux(
                            finalized,
                            channel=event.channel,
                            envelope_ts=event.envelope_ts,
                        )
                        await self._advance_stepper(match_target_id=target_id)
                return

        # 2. Inform reaction fallback when informs holds its own ref store (e.g. unit test doubles)
        if self._informs is not None:
            for chan in ("messenger", "signal"):
                inform = await self._informs.get_inform_by_message_ref(chan, str(target_ts))
                if inform is not None:
                    inf_id = str(inform["id"])
                    if emoji in EYES_EMOJIS:
                        await self._informs.mark_read(
                            inf_id, read_channel="signal", actor="signal:eyes", silent=True
                        )
                        await self._channel.send_reaction("✅", target_ts)
                        return
                    await self._informs.react(
                        inf_id,
                        emoji=emoji,
                        channel="messenger",
                        original_ts=target_ts,
                    )
                    await self._log_system_event(
                        f"Principal reacted {emoji} on inform {short_handle(inf_id)}"
                    )
                    return

        # 3. Legacy sent_ts lookup fallback for approvals & asks (when db is None in unit tests)
        if emoji in SINGLE_SELECT_EMOJIS and self._asks is not None:
            pending_ask = await self._lookup_pending_ask_by_ts(target_ts)
            if pending_ask is not None:
                opt_idx = SINGLE_SELECT_EMOJIS[emoji]
                opts = list(pending_ask.get("options") or [])
                if 0 <= opt_idx < len(opts):
                    picked = opts[opt_idx]
                    answered = await self._asks.answer_ask(
                        str(pending_ask["id"]),
                        selected_options=[picked],
                        answer=picked,
                        resolved_by="signal:reaction",
                    )
                    if answered is not None:
                        await self._channel.send_reaction("✅", target_ts)
                        await self._advance_stepper(match_target_id=str(pending_ask["id"]))
                return

        if decision is not None:
            pending_ap = await self._approvals.get_pending_by_sent_ts(target_ts)
            if pending_ap is not None:
                if decision == "denied":
                    await self._start_deny_note_prompt(
                        target_kind="approval",
                        target_id=str(pending_ap["id"]),
                        card_ts=target_ts,
                    )
                    return
                resolved = await self._approvals.resolve_approval(
                    pending_ap["id"],
                    decision="approved",
                    resolved_by="messenger:reaction",
                )
                if resolved is not None:
                    await self._channel.send_reaction("✅", target_ts)
                    await self._log_system_event(
                        f"Principal reacted {emoji} -> approved on {short_handle(str(resolved['id']))} "
                        f"({resolved['title']})"
                    )
                    await self._advance_stepper(match_target_id=str(resolved["id"]))
                return

            if self._asks is not None and hasattr(self._asks, "finalize_ask_by_sent_ts"):
                action = "finalize" if decision == "approved" else "cancel"
                finalized = await self._asks.finalize_ask_by_sent_ts(
                    target_ts,
                    action=action,
                    resolved_by="messenger:reaction",
                )
                if finalized is not None:
                    await self._channel.send_reaction("✅", target_ts)
                    await self._handle_ask_resolved_ux(
                        finalized,
                        channel=event.channel,
                        envelope_ts=event.envelope_ts,
                    )
                    await self._advance_stepper(match_target_id=str(finalized["id"]))

    async def _handle_ask_resolved_ux(
        self,
        ask: dict[str, Any],
        *,
        channel: str,
        envelope_ts: int | None = None,
    ) -> None:
        """Apply split ask outcome UX: silent/follow-up for principal-chat vs compact bubble for external asks."""
        selected = ask.get("selected_options") or []
        status = str(ask.get("status") or "pending")
        badge = short_handle(str(ask["id"]))
        await self._log_system_event(
            f"Principal resolved ask {badge} ({ask['question']}): status={status}, selected={selected}"
        )
        if status not in ("answered", "cancelled"):
            return

        source = str(ask.get("source") or "")
        chat_name = (
            str(self._chat.status().get("name") or "principal-chat")
            if self._chat is not None
            else "principal-chat"
        )
        is_chat_ask = self._chat is not None and (
            source == chat_name
            or source.startswith((f"{chat_name}:", f"{chat_name} ", f"{chat_name}-"))
        )
        raw_meta = ask.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        ask_mode = str(meta.get("mode") or ask.get("mode") or "")

        if is_chat_ask:
            if status == "answered" and ask_mode == "async":
                choice_str = ", ".join(str(x) for x in selected)
                vote_msg = (
                    f'[Ask answer on {badge}: "{ask["question"]}"] Principal selected: {choice_str}'
                )
                if self._chat is not None and self._chat.is_active and self._chat.is_busy:
                    if await self._chat.follow_up(vote_msg):
                        return
                await self._route_chat_text(
                    channel,
                    vote_msg,
                    envelope_ts=envelope_ts,
                )
            return

        # External / Dagu / wait ask: emit compact confirmation bubble after cleanup
        if status == "cancelled":
            msg = f"⚪ **Ask cancelled** · `{badge}` — {ask['question']}"
        else:
            choices = ", ".join(str(x) for x in selected) or "(none)"
            msg = f"🟢 **Ask answered** · `{badge}` → {choices}"
        await self._channel.send_message(msg, text_mode="styled")

    async def _handle_syncthing_files(self, event: InboundEvent) -> None:
        """Stage Syncthing drop-folder files into MediaPipeline without Signal-only reactions."""
        voice_atts = [a for a in event.attachments if _is_voice_attachment(a)]
        other_atts = [a for a in event.attachments if not _is_voice_attachment(a)]

        if voice_atts:
            for voice_att in voice_atts:
                await self._handle_voice_note(
                    event,
                    voice_att,
                    remaining_atts=[],
                    signal_explicit_cue_only=False,
                    send_reaction=False,
                )
            if not other_atts:
                return

        all_images = all(_is_image_attachment(a) for a in other_atts)
        staged_list: list[StagedAttachment] = []
        for att in other_atts:
            try:
                staged = await self._media.stage_attachment(
                    self._channel,
                    att,
                    envelope_ts=event.envelope_ts,
                    # Images dropped into ~/device/inbox are dispatched inline immediately
                    persist_pending=not all_images,
                )
                staged_list.append(staged)
            except Exception as exc:
                log.warning("Syncthing attachment %s rejected: %s", att.filename, exc)

        if not staged_list:
            return

        names = ", ".join(a.file_path.name for a in staged_list)
        await self._log_system_event(
            f"[syncthing] Staged {len(staged_list)} file(s) from ~/device/inbox: {names}"
        )

        if self._chat is not None and self._chat.is_active and self._chat.is_busy:
            if await self._chat.steer("", attachments=staged_list):
                return

        if all_images:
            # Inline image drops directly into principal-chat with removable 👀 feedback
            ack = await self._channel.send_message(
                f"🖼️ **Syncthing image** · {names}",
                text_mode="styled",
            )
            self._spawn_bg(
                self._run_turn_safe(
                    ChatTurnInput(
                        source_channel="messenger",
                        text=(
                            f"Analyze the attached image(s) dropped into ~/device/inbox ({names})."
                        ),
                        attachments=staged_list,
                        envelope_ts=ack.sent_ts,
                    )
                ),
                name="syncthing-vision",
            )
            return

        notice = (
            f"📁 **Syncthing drop staged** · {names}\n"
            "Reply with instructions, or they will attach automatically to your next message."
        )
        if self._informs is not None:
            await self._informs.create_inform(
                title=f"Syncthing drop ({len(staged_list)} file{'s' if len(staged_list) != 1 else ''})",
                body=notice,
                tier="info",
                source="syncthing",
            )
        else:
            await self._channel.send_message(notice, text_mode="styled")

    async def _handle_slash_command(
        self,
        text: str,
        attachments: list[StagedAttachment],
        *,
        envelope_ts: int | None = None,
    ) -> None:
        await handle_slash_command(self, text, attachments, envelope_ts=envelope_ts)

    async def _try_bare_approval(self, bare_word: str) -> bool:
        pending = await self._approvals.list_active_pending()
        if not pending:
            return False
        if len(pending) > 1:
            ids = ", ".join(short_handle(str(p["id"])) for p in pending[:5])
            await self._channel.send_message(
                f"⚠️ {len(pending)} approvals pending ({ids}) — react 👍/👎, swipe-reply, or use /approve <ID>."
            )
            return True

        ap = pending[0]
        ap_handle = short_handle(str(ap["id"]))
        if ap["risk"] == "high":
            await self._channel.send_message(
                f"⚠️ [{ap_handle}] is HIGH RISK — refusing bare '{bare_word}'. React 👍/👎 on the approval message, swipe-reply to it, or use /approve {ap_handle}."
            )
            return True

        created_raw = ap.get("created_at")
        if isinstance(created_raw, str):
            created_dt = datetime.fromisoformat(created_raw)
            age_s = (datetime.now(timezone.utc) - created_dt).total_seconds()
            if age_s > self._cfg.bare_approval_max_age_seconds:
                await self._channel.send_message(
                    f"⚠️ [{ap_handle}] is older than 5m — confirm with 👍/👎, swipe-reply, or /approve {ap_handle}."
                )
                return True

        decision = "approved" if bare_word in _BARE_APPROVE_WORDS else "denied"
        resolved = await self._approvals.resolve_approval(
            ap["id"],
            decision=decision,
            resolved_by="messenger:bare",
        )
        if resolved is not None:
            outcome_msg = format_approval_outcome(
                resolved, decision, dagu_base_url=self._cfg.dagu_base_url
            )
            await self._channel.send_message(outcome_msg, text_mode="styled")
            await self._log_system_event(
                f"Principal bare-replied '{bare_word}' -> {decision} on {short_handle(str(resolved['id']))} "
                f"({resolved['title']})"
            )
        return True

    async def _handle_voice_note(
        self,
        event: InboundEvent,
        voice_att: InboundAttachment,
        *,
        remaining_atts: list[InboundAttachment] | None = None,
        signal_explicit_cue_only: bool | None = None,
        send_reaction: bool = True,
    ) -> None:
        if send_reaction and event.channel in ("signal", "messenger"):
            await self._channel.send_reaction("🎵", event.envelope_ts)
        result = await self._media.transcribe_voice_note(
            self._channel,
            voice_att,
            envelope_ts=event.envelope_ts,
        )
        if not result.ok:
            await self._channel.send_message(
                f"⚠️ Voice note saved to {result.file_path.name}, but Whisper transcription failed: {result.error}"
            )
            return

        effective_remaining = (
            list(remaining_atts)
            if remaining_atts is not None
            else [a for a in event.attachments if a is not voice_att]
        )

        # Route through contextual VoiceNoteRouter when enabled & configured.
        # Signal voice notes enforce signal_explicit_cue_only=True; Syncthing allows full routing.
        if (
            self._voice_notes is not None
            and self._cfg.voice_notes.enabled
            and result.raw_text.strip()
        ):
            vn_source = "syncthing" if event.channel == "syncthing" else "signal"
            eff_cue_only = (
                bool(signal_explicit_cue_only)
                if signal_explicit_cue_only is not None
                else (vn_source == "signal" and self._cfg.voice_notes.signal_explicit_cue_only)
            )
            try:
                outcome = await self._voice_notes.route_transcript(
                    result.raw_text,
                    source=vn_source,
                    signal_explicit_cue_only=eff_cue_only,
                    forward_chat=False,
                    metadata={
                        "filename": voice_att.filename,
                        "local_path": str(voice_att.local_path) if voice_att.local_path else None,
                    },
                )
                if outcome.auto_filed:
                    await self._log_system_event(
                        f"[voice-note:{vn_source}] Auto-filed to {outcome.route} "
                        f"({outcome.target_entity_id or 'ok'}): {outcome.title}"
                    )
                    if effective_remaining:
                        remainder = InboundEvent(
                            channel=event.channel,
                            sender_id=event.sender_id,
                            envelope_ts=event.envelope_ts,
                            event_kind="message",
                            text=event.text,
                            quote_target_ts=event.quote_target_ts,
                            quote_text=event.quote_text,
                            attachments=effective_remaining,
                        )
                        await self.handle_event(remainder)
                    return
            except Exception:
                log.warning(
                    "VoiceNoteRouter failed for %s; falling back safely to chat",
                    voice_att.filename,
                    exc_info=True,
                )

        # Re-enter router with dictated text (preserving quote context & remaining attachments)
        combined_text = (
            f"{result.formatted_text}\n{event.text}".strip()
            if event.text.strip()
            else result.formatted_text
        )
        reentered = InboundEvent(
            channel=event.channel,
            sender_id=event.sender_id,
            envelope_ts=event.envelope_ts,
            event_kind="message",
            text=combined_text,
            quote_target_ts=event.quote_target_ts,
            quote_text=event.quote_text,
            attachments=effective_remaining,
        )
        await self.handle_event(reentered)

    async def _handle_attachment_only(self, event: InboundEvent) -> None:
        staged_list: list[StagedAttachment] = []
        for att in event.attachments:
            try:
                staged = await self._media.stage_attachment(
                    self._channel,
                    att,
                    envelope_ts=event.envelope_ts,
                    persist_pending=True,
                )
                staged_list.append(staged)
            except Exception as exc:
                await self._channel.send_message(f"⚠️ Attachment rejected: {exc}")

        if not staged_list:
            return

        # If LifeOS is actively generating, late attachment -> steer first, then react 👀
        if self._chat is not None and self._chat.is_active and self._chat.is_busy:
            if await self._chat.steer("", attachments=staged_list):
                await self._channel.send_reaction("👀", event.envelope_ts)
                return

        self._grace_attachments.extend(staged_list)
        if self._grace_task is not None and not self._grace_task.done():
            self._grace_task.cancel()
        self._grace_task = asyncio.create_task(
            self._attachment_grace_timer(event.channel),
            name="attachment-grace",
        )

    def _absorb_grace_attachments(self) -> list[StagedAttachment]:
        if self._grace_task is not None and not self._grace_task.done():
            self._grace_task.cancel()
        self._grace_task = None
        items = list(self._grace_attachments)
        self._grace_attachments.clear()
        return items

    async def _attachment_grace_timer(self, channel_name: str) -> None:
        try:
            await asyncio.sleep(self._cfg.attachment_grace_seconds)
        except asyncio.CancelledError:
            return

        items = list(self._grace_attachments)
        self._grace_attachments.clear()
        self._grace_task = None
        if not items:
            return

        if all(_is_image_attachment(a) for a in items):
            await self._run_turn_safe(
                ChatTurnInput(
                    source_channel="messenger" if channel_name == "signal" else channel_name,
                    text="",
                    attachments=items,
                    envelope_ts=items[-1].envelope_ts,
                )
            )
            return

        names = ", ".join(a.file_path.name for a in items)
        await self._channel.send_message(f"📎 Saved {names}. Reply with instructions.")

    async def _run_turn_safe(self, turn: ChatTurnInput) -> None:
        if self._chat is None:
            await self._channel.send_message(
                "ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
                text_mode="styled",
            )
            return
        has_images = any(_is_image_attachment(a) for a in turn.attachments)
        react_ts = turn.envelope_ts if (has_images and turn.envelope_ts is not None) else None
        if react_ts is not None:
            await self._channel.send_reaction("👀", react_ts)
        try:
            reply = await self._chat.handle_turn(turn)
            pop_progress = getattr(self._chat, "pop_signal_progress_ts", None)
            prog_ts = pop_progress() if callable(pop_progress) else None
            if reply:
                use_edit = prog_ts is not None and len(reply) <= self._cfg.outbound_chunk_chars
                if prog_ts is not None and not use_edit:
                    rm_fn = getattr(self._channel, "remote_delete", None)
                    if callable(rm_fn):
                        try:
                            await rm_fn(prog_ts)
                        except Exception:
                            pass
                send_res = await self._channel.send_message(
                    reply,
                    edit_timestamp=prog_ts if use_edit else None,
                    text_mode="styled",
                )
                turn_id = getattr(self._chat, "last_assistant_turn_id", None)
                if (
                    send_res.sent_ts is not None
                    and turn_id is not None
                    and self._db is not None
                    and hasattr(self._db, "save_message_ref")
                ):
                    try:
                        await self._db.save_message_ref(
                            channel="messenger",
                            external_id=str(send_res.sent_ts),
                            target_kind="chat_turn",
                            target_id=str(turn_id),
                            is_primary=True,
                        )
                    except Exception:
                        log.debug(
                            "Could not save chat_turn message ref for turn %s",
                            turn_id,
                            exc_info=True,
                        )
            elif prog_ts is not None:
                rm_fn = getattr(self._channel, "remote_delete", None)
                if callable(rm_fn):
                    try:
                        await rm_fn(prog_ts)
                    except Exception:
                        pass
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("Chat turn execution failed", exc_info=True)
            try:
                await self._channel.send_message(
                    f"⚠️ **LifeOS error** · {exc}",
                    text_mode="styled",
                )
            except Exception:
                pass
        finally:
            if react_ts is not None:
                remove_fn = getattr(self._channel, "remove_reaction", None)
                if remove_fn is not None:
                    await remove_fn("👀", react_ts)

    async def _route_chat_text(
        self,
        channel_name: str,
        text: str,
        *,
        attachments: list[StagedAttachment] | None = None,
        inform_id: str | None = None,
        approval_ctx: dict[str, Any] | None = None,
        envelope_ts: int | None = None,
    ) -> None:
        # In-flight message while chat is actively generating -> steer first, react 👀 on success
        if self._chat is not None and self._chat.is_active and self._chat.is_busy:
            steer_text = text
            steer_atts = list(attachments) if attachments else []
            if self._coalesce_texts or self._coalesce_attachments:
                buffered_text = "\n\n".join(self._coalesce_texts)
                steer_text = "\n\n".join(p for p in (buffered_text, steer_text) if p)
                steer_atts = list(self._coalesce_attachments) + steer_atts
                self._coalesce_texts.clear()
                self._coalesce_attachments.clear()
            if await self._chat.steer(steer_text, attachments=steer_atts or None):
                if envelope_ts is not None:
                    await self._channel.send_reaction("👀", envelope_ts)
                return

        # Sliding 2.5s coalescer with 8s hard cap
        self._coalesce_channel = channel_name
        self._coalesce_texts.append(text)
        if attachments:
            self._coalesce_attachments.extend(attachments)
        if inform_id is not None:
            self._coalesce_inform_id = inform_id
        if approval_ctx is not None:
            self._coalesce_approval_ctx = approval_ctx
        if envelope_ts is not None:
            self._coalesce_envelope_ts = envelope_ts

        if self._coalesce_task is not None and not self._coalesce_task.done():
            self._coalesce_task.cancel()
        self._coalesce_task = asyncio.create_task(
            self._coalesce_slide_timer(),
            name="coalesce-slide",
        )
        if self._coalesce_cap_task is None or self._coalesce_cap_task.done():
            self._coalesce_cap_task = asyncio.create_task(
                self._coalesce_hard_cap_timer(),
                name="coalesce-cap",
            )

    async def _coalesce_slide_timer(self) -> None:
        try:
            await asyncio.sleep(self._cfg.coalesce_window_seconds)
        except asyncio.CancelledError:
            return
        await self.flush_coalesced()

    async def _coalesce_hard_cap_timer(self) -> None:
        try:
            await asyncio.sleep(self._cfg.coalesce_max_seconds)
        except asyncio.CancelledError:
            return
        await self.flush_coalesced()

    async def flush_coalesced(self) -> None:
        """Flush buffered bubbles + staged DB attachments into a single ChatController turn."""
        current = asyncio.current_task()
        for task in (self._coalesce_task, self._coalesce_cap_task):
            if task is not None and task is not current and not task.done():
                task.cancel()
        self._coalesce_task = None
        self._coalesce_cap_task = None

        if not self._coalesce_texts and not self._coalesce_attachments:
            return

        combined_text = "\n\n".join(self._coalesce_texts)
        in_mem_atts = list(self._coalesce_attachments)
        inform_id = self._coalesce_inform_id
        approval_ctx = self._coalesce_approval_ctx
        envelope_ts = self._coalesce_envelope_ts
        channel_name = self._coalesce_channel

        self._coalesce_texts.clear()
        self._coalesce_attachments.clear()
        self._coalesce_inform_id = None
        self._coalesce_approval_ctx = None
        self._coalesce_envelope_ts = None

        db_atts = await self._media.consume_pending_attachments(channel_name)
        seen_paths = {a.file_path for a in in_mem_atts}
        merged_atts = in_mem_atts + [a for a in db_atts if a.file_path not in seen_paths]

        task = self._spawn_bg(
            self._run_turn_safe(
                ChatTurnInput(
                    source_channel="messenger" if channel_name == "signal" else channel_name,
                    text=combined_text,
                    attachments=merged_atts,
                    inform_id=inform_id,
                    approval_context=approval_ctx,
                    envelope_ts=envelope_ts,
                )
            ),
            name="chat-turn",
        )
        await task

    async def _resolve_quoted_inform_id(self, sent_ts: int) -> str | None:
        """Look up a quoted inform via principal_message_refs and return its inform ID."""
        ref = await self._lookup_messenger_ref(sent_ts)
        if ref is not None and ref.get("target_kind") == "inform":
            return str(ref["target_id"])
        if self._informs is not None:
            for chan in ("messenger", "signal"):
                inform = await self._informs.get_inform_by_message_ref(chan, str(sent_ts))
                if inform is not None:
                    return str(inform["id"])
        return None
