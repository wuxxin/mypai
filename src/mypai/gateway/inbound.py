"""Deterministic inbound priority ladder, 5s attachment grace, and 2.5s/8s coalescer."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from mypai.gateway.presence import PrincipalPresenceState
    from mypai.gateway.routing import PrincipalRoutingEngine
    from mypai.gateway.sessions import NamedSessionManager
    from mypai.gateway.voice_notes import VoiceNoteRouter

from mypai.gateway.approvals import ApprovalService, format_approval_outcome
from mypai.gateway.asks import AskService
from mypai.gateway.backends import ChatController, ChatTurnInput, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter, InboundAttachment, InboundEvent
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import short_handle
from mypai.gateway.inbound_commands import handle_slash_command
from mypai.gateway.informs import InformService
from mypai.gateway.media import MediaPipeline, StagedAttachment

log = logging.getLogger(__name__)

APPROVE_EMOJIS = frozenset({"👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿", "✅"})
DENY_EMOJIS = frozenset({"👎", "👎🏻", "👎🏼", "👎🏽", "👎🏾", "👎🏿", "❌"})

_APPROVE_WORDS = frozenset({"y", "yes", "ja", "ok", "approve"})
_DENY_WORDS = frozenset({"n", "no", "nein", "deny"})
_BARE_APPROVE_WORDS = frozenset({"y", "yes", "ja"})
_BARE_DENY_WORDS = frozenset({"n", "no", "nein"})
_QUOTE_DECISION_RE = re.compile(r"^\s*([A-Za-z]+)(?:\s+(.*))?$", re.DOTALL)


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
            self._presence.record_interaction("messenger")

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

        # Priority 2: Swipe-reply (quote) on pending approval sent_ts (0 ms)
        if event.quote_target_ts is not None:
            pending_ap = await self._approvals.get_pending_by_sent_ts(event.quote_target_ts)
            if pending_ap is not None:
                decision, note = _parse_quote_decision(text)
                if decision is not None:
                    resolved = await self._approvals.resolve_approval(
                        pending_ap["id"],
                        decision=decision,
                        resolved_by="messenger:reply",
                        note=note,
                    )
                    if resolved is not None:
                        outcome_msg = format_approval_outcome(
                            resolved, decision, dagu_base_url=self._cfg.dagu_base_url
                        )
                        await self._channel.send_message(outcome_msg, text_mode="styled")
                        note_part = f" (note: {note})" if note else ""
                        await self._log_system_event(
                            f"Principal swipe-replied {decision} on {short_handle(str(resolved['id']))} "
                            f"({resolved['title']}){note_part}"
                        )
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
        """Sync inbound Signal read receipts to principal_informs and close GNOME banners."""
        if not event.read_timestamps or self._informs is None:
            return
        for ts in event.read_timestamps:
            inform_id: str | None = None
            ref = await self._lookup_messenger_ref(ts)
            if ref is not None and ref.get("target_kind") == "inform":
                inform_id = str(ref["target_id"])
            else:
                for chan in ("messenger", "signal"):
                    inf = await self._informs.get_inform_by_message_ref(chan, str(ts))
                    if inf is not None:
                        inform_id = str(inf["id"])
                        break
            if inform_id is not None:
                await self._informs.mark_read(
                    inform_id,
                    read_channel="messenger",
                    actor="signal:read_receipt",
                )

    async def _handle_reaction(self, event: InboundEvent) -> None:
        if event.reaction_is_remove or event.reaction_target_ts is None:
            return
        emoji = (event.reaction_emoji or "").strip()
        if not emoji:
            return

        target_ts = event.reaction_target_ts
        decision: str | None = None
        if emoji in APPROVE_EMOJIS:
            decision = "approved"
        elif emoji in DENY_EMOJIS:
            decision = "denied"

        # 1. Exact disambiguation via principal_message_refs FIRST across informs, approvals, asks
        ref = await self._lookup_messenger_ref(target_ts)
        if ref is not None:
            kind = str(ref.get("target_kind") or "")
            target_id = str(ref.get("target_id") or "")
            if kind == "inform" and self._informs is not None and target_id:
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
            if kind == "approval" and decision is not None and target_id:
                resolved = await self._approvals.resolve_approval(
                    target_id,
                    decision=decision,
                    resolved_by="messenger:reaction",
                )
                if resolved is not None:
                    outcome_msg = format_approval_outcome(
                        resolved, decision, dagu_base_url=self._cfg.dagu_base_url
                    )
                    await self._channel.send_message(outcome_msg, text_mode="styled")
                    await self._log_system_event(
                        f"Principal reacted {emoji} -> {decision} on {short_handle(str(resolved['id']))} "
                        f"({resolved['title']})"
                    )
                return
            if kind == "ask" and decision is not None and self._asks is not None:
                if hasattr(self._asks, "finalize_ask_by_sent_ts"):
                    action = "finalize" if decision == "approved" else "cancel"
                    finalized = await self._asks.finalize_ask_by_sent_ts(
                        target_ts,
                        action=action,
                        resolved_by="messenger:reaction",
                    )
                    if finalized is not None:
                        await self._handle_ask_resolved_ux(
                            finalized,
                            channel=event.channel,
                            envelope_ts=event.envelope_ts,
                        )
                return

        # 2. Inform reaction fallback when informs holds its own ref store (e.g. unit test doubles)
        if self._informs is not None:
            for chan in ("messenger", "signal"):
                inform = await self._informs.get_inform_by_message_ref(chan, str(target_ts))
                if inform is not None:
                    await self._informs.react(
                        str(inform["id"]),
                        emoji=emoji,
                        channel="messenger",
                        original_ts=target_ts,
                    )
                    await self._log_system_event(
                        f"Principal reacted {emoji} on inform {short_handle(str(inform['id']))}"
                    )
                    return

        # 3. Legacy sent_ts lookup fallback for approvals & asks (when db is None in unit tests)
        if decision is not None:
            pending_ap = await self._approvals.get_pending_by_sent_ts(target_ts)
            if pending_ap is not None:
                resolved = await self._approvals.resolve_approval(
                    pending_ap["id"],
                    decision=decision,
                    resolved_by="messenger:reaction",
                )
                if resolved is not None:
                    outcome_msg = format_approval_outcome(
                        resolved, decision, dagu_base_url=self._cfg.dagu_base_url
                    )
                    await self._channel.send_message(outcome_msg, text_mode="styled")
                    await self._log_system_event(
                        f"Principal reacted {emoji} -> {decision} on {short_handle(str(resolved['id']))} "
                        f"({resolved['title']})"
                    )
                return

            if self._asks is not None and hasattr(self._asks, "finalize_ask_by_sent_ts"):
                action = "finalize" if decision == "approved" else "cancel"
                finalized = await self._asks.finalize_ask_by_sent_ts(
                    target_ts,
                    action=action,
                    resolved_by="messenger:reaction",
                )
                if finalized is not None:
                    await self._handle_ask_resolved_ux(
                        finalized,
                        channel=event.channel,
                        envelope_ts=event.envelope_ts,
                    )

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
            if reply:
                send_res = await self._channel.send_message(reply, text_mode="styled")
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
