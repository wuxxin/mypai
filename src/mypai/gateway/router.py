"""Deterministic 7-level inbound priority ladder, 5s attachment grace, and 2.5s/8s coalescer."""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

from mypai.gateway.approvals import (
    ApprovalService,
    dagu_run_url,
    format_approval_badge,
    format_approval_outcome,
)
from mypai.gateway.backends import ChatController, ChatTurnInput, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter, InboundAttachment, InboundEvent
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.media import MediaPipeline, StagedAttachment
from mypai.gateway.polls import PollService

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


def _is_image_attachment(att: StagedAttachment) -> bool:
    return att.mime_type.lower().startswith("image/")


class InboundRouter:
    """Routes normalized InboundEvents through the 7-level deterministic priority ladder."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase,
        channel: ChannelAdapter,
        approvals: ApprovalService,
        media: MediaPipeline,
        workflows: WorkflowTrigger,
        chat: ChatController,
        polls: PollService | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._channel = channel
        self._approvals = approvals
        self._media = media
        self._workflows = workflows
        self._chat = chat
        self._polls = polls

        # 5s attachment-only grace state
        self._grace_task: asyncio.Task[None] | None = None
        self._grace_attachments: list[StagedAttachment] = []

        # 2.5s sliding / 8s hard-cap coalescer state
        self._coalesce_task: asyncio.Task[None] | None = None
        self._coalesce_cap_task: asyncio.Task[None] | None = None
        self._coalesce_texts: list[str] = []
        self._coalesce_attachments: list[StagedAttachment] = []
        self._coalesce_seed: dict[str, Any] | None = None
        self._coalesce_approval_ctx: dict[str, Any] | None = None
        self._coalesce_channel: str = channel.name

    async def stop(self) -> None:
        for task in (self._grace_task, self._coalesce_task, self._coalesce_cap_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

    async def handle_event(self, event: InboundEvent) -> None:
        """Main entrypoint for all allowlisted, deduplicated inbound events."""
        # Priority 1: Emoji reaction on pending approval sent_ts (0 ms)
        if event.event_kind == "reaction":
            await self._handle_reaction(event)
            return

        # Priority 1b: Native Signal poll vote (0 ms)
        if event.event_kind == "poll_vote":
            if self._polls is not None and event.poll_target_ts is not None:
                await self._polls.handle_vote(
                    poll_target_ts=event.poll_target_ts,
                    option_indexes=event.poll_option_indexes,
                )
            return

        # Priority 5: Voice note (audio/*) -> Whisper -> re-enter router
        voice_atts = [a for a in event.attachments if _is_voice_attachment(a)]
        if voice_atts:
            await self._handle_voice_note(event, voice_atts[0])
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
                        resolved_by="signal:reply",
                        note=note,
                    )
                    if resolved is not None:
                        await self._channel.send_message(
                            format_approval_outcome(
                                resolved, decision, dagu_base_url=self._cfg.dagu_base_url
                            ),
                            text_mode="styled",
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
            await self._handle_slash_command(text, all_attachments)
            return

        # Priority 4: Optional bare single-approval shortcut (normal risk, <5m old)
        if self._cfg.allow_bare_single_approval and not all_attachments:
            bare = text.lower()
            if bare in _BARE_APPROVE_WORDS or bare in _BARE_DENY_WORDS:
                handled = await self._try_bare_approval(bare)
                if handled:
                    return

        # Check if quoting a LifeOS conversation seed
        seed: dict[str, Any] | None = None
        if event.quote_target_ts is not None:
            seed = await self._consume_seed(event.quote_target_ts)

        # Priority 7: Normal chat (in-flight steer vs 2.5s/8s coalescer)
        await self._route_chat_text(
            event.channel,
            text,
            attachments=all_attachments,
            seed=seed,
            envelope_ts=event.envelope_ts,
        )

    async def _handle_reaction(self, event: InboundEvent) -> None:
        if event.reaction_is_remove or event.reaction_target_ts is None:
            return
        emoji = event.reaction_emoji or ""
        if emoji in APPROVE_EMOJIS:
            decision = "approved"
        elif emoji in DENY_EMOJIS:
            decision = "denied"
        else:
            return

        pending_ap = await self._approvals.get_pending_by_sent_ts(event.reaction_target_ts)
        if pending_ap is None:
            return

        resolved = await self._approvals.resolve_approval(
            pending_ap["id"],
            decision=decision,
            resolved_by="signal:reaction",
        )
        if resolved is not None:
            await self._channel.send_message(
                format_approval_outcome(resolved, decision, dagu_base_url=self._cfg.dagu_base_url),
                text_mode="styled",
            )

    async def _handle_slash_command(
        self,
        text: str,
        attachments: list[StagedAttachment],
    ) -> None:
        parts = text.split(maxsplit=2)
        cmd = parts[0].lower()
        arg1 = parts[1] if len(parts) > 1 else ""
        rest = parts[2] if len(parts) > 2 else ""

        if cmd in ("/approve", "/deny"):
            if not arg1:
                await self._channel.send_message(
                    f"⚠️ **Usage** · `{cmd} <number|AP-ID> [note]`",
                    text_mode="styled",
                )
                return
            ap_id = f"AP-{arg1}" if arg1.isdigit() else arg1.upper()
            decision = "approved" if cmd == "/approve" else "denied"
            resolved = await self._approvals.resolve_approval(
                ap_id,
                decision=decision,
                resolved_by="signal:cmd",
                note=rest or None,
            )
            if resolved is None:
                existing = (
                    await self._approvals.get_approval(ap_id)
                    if hasattr(self._approvals, "get_approval")
                    else None
                )
                if existing is not None:
                    badge = format_approval_badge(existing)
                    msg = f"⚠️ **Not pending** · `{badge}` ({existing.get('status', 'closed')})"
                    run_url = dagu_run_url(existing.get("callback_url"), self._cfg.dagu_base_url)
                    if run_url:
                        msg = f"{msg}\n{run_url}"
                else:
                    msg = f"⚠️ **Not pending** · `{ap_id}` is not pending or has expired."
                await self._channel.send_message(msg, text_mode="styled")
            else:
                await self._channel.send_message(
                    format_approval_outcome(
                        resolved, decision, dagu_base_url=self._cfg.dagu_base_url
                    ),
                    text_mode="styled",
                )
            return

        if cmd == "/status":
            pending = await self._approvals.list_active_pending()
            chat_st = self._chat.status()
            active_wf = await self._workflows.active_runs()
            state_str = str(chat_st.get("state", "IDLE")).lower()
            sections = [f"⚙️ **Status** · Chat {state_str} · {len(pending)} pending"]
            bullets = [
                f"• **Chat:** `{state_str}` ({chat_st.get('phase', 'ready')})",
                f"• **Pending:** {len(pending)}",
            ]
            for ap in pending[:5]:
                bullets.append(f"  • `{format_approval_badge(ap)}` {ap['title']}")
            bullets.append(f"• **Active workflows:** {len(active_wf)}")
            for run in active_wf[:5]:
                bullets.append(f"  • `{run['name']}` ({run['status']}) `{run['dagRunId'][:8]}`")
            bullets.append(f"• **Dagu UI:** {self._cfg.dagu_base_url.rstrip('/')}/")
            sections.append("\n".join(bullets))
            await self._channel.send_message("\n\n".join(sections), text_mode="styled")
            return

        if cmd in ("/workflow", "/run"):
            if not arg1 or arg1.lower() == "list":
                reply = await self._workflows.list_workflows()
            else:
                reply = await self._workflows.trigger(arg1, rest, attachments=attachments or None)
            await self._channel.send_message(reply, text_mode="styled")
            return

        if cmd in ("/abort", "/stop"):
            aborted = await self._chat.abort()
            msg = (
                "🛑 **Aborted** active LifeOS turn."
                if aborted
                else "ℹ️ **Idle** · no active LifeOS turn to abort."
            )
            await self._channel.send_message(msg, text_mode="styled")
            return

        if cmd == "/close":
            res = await self._chat.close_session(reason="slash-close")
            msg = (
                "💤 **Closed** LifeOS session."
                if res.get("closed")
                else "ℹ️ **Idle** · no active LifeOS session."
            )
            await self._channel.send_message(msg, text_mode="styled")
            return

        if cmd == "/new":
            await self._chat.reset_session()
            await self._channel.send_message(
                "💎 **Ready** for a fresh LifeOS session.", text_mode="styled"
            )
            return

        if cmd == "/queue":
            queued_text = text[len(parts[0]) :].strip()
            if not queued_text and not attachments:
                await self._channel.send_message(
                    "⚠️ **Usage** · `/queue <message>`", text_mode="styled"
                )
                return
            if self._chat.is_active:
                await self._chat.follow_up(queued_text, attachments or None)
                await self._channel.send_message(
                    "📥 **Queued** follow-up message.", text_mode="styled"
                )
            else:
                await self._route_chat_text(
                    self._channel.name,
                    queued_text,
                    attachments=attachments,
                )
            return

        await self._channel.send_message(
            f"⚠️ **Unknown command** `{cmd}` · try `/approve`, `/deny`, `/status`, `/workflow`, `/abort`, `/close`, `/new`, `/queue`.",
            text_mode="styled",
        )

    async def _try_bare_approval(self, bare_word: str) -> bool:
        pending = await self._approvals.list_active_pending()
        if not pending:
            return False
        if len(pending) > 1:
            ids = ", ".join(p["id"] for p in pending[:5])
            await self._channel.send_message(
                f"⚠️ {len(pending)} approvals pending ({ids}) — react 👍/👎, swipe-reply, or use /approve <ID>."
            )
            return True

        ap = pending[0]
        if ap["risk"] == "high":
            await self._channel.send_message(
                f"🔴 [{ap['id']}] is HIGH RISK — refusing bare '{bare_word}'. React 👍/👎, swipe-reply, or use /approve {ap['id']}."
            )
            return True

        created_raw = ap.get("created_at")
        if isinstance(created_raw, str):
            created_dt = datetime.fromisoformat(created_raw)
            age_s = (datetime.now(timezone.utc) - created_dt).total_seconds()
            if age_s > self._cfg.bare_approval_max_age_seconds:
                await self._channel.send_message(
                    f"⚠️ [{ap['id']}] is older than 5m — confirm with 👍/👎, swipe-reply, or /approve {ap['id']}."
                )
                return True

        decision = "approved" if bare_word in _BARE_APPROVE_WORDS else "denied"
        resolved = await self._approvals.resolve_approval(
            ap["id"],
            decision=decision,
            resolved_by="signal:bare",
        )
        if resolved is not None:
            await self._channel.send_message(
                format_approval_outcome(resolved, decision, dagu_base_url=self._cfg.dagu_base_url),
                text_mode="styled",
            )
        return True

    async def _handle_voice_note(
        self,
        event: InboundEvent,
        voice_att: InboundAttachment,
    ) -> None:
        await self._channel.send_reaction("🎙️", event.envelope_ts)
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

        # Re-enter router with dictated text (preserving quote context & remaining attachments)
        remaining_atts = [a for a in event.attachments if a is not voice_att]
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
            attachments=remaining_atts,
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

        # If LifeOS is actively generating, late attachment -> react 👀 + steer immediately
        if self._chat.is_active and self._chat.is_busy:
            await self._channel.send_reaction("👀", event.envelope_ts)
            await self._chat.steer("", attachments=staged_list)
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

        if self._chat.is_active and all(_is_image_attachment(a) for a in items):
            reply = await self._chat.handle_turn(
                ChatTurnInput(channel=channel_name, text="", attachments=items)
            )
            if reply:
                await self._channel.send_message(reply)
            return

        names = ", ".join(a.file_path.name for a in items)
        await self._channel.send_message(f"📎 Saved {names}. Reply with instructions.")

    async def _route_chat_text(
        self,
        channel_name: str,
        text: str,
        *,
        attachments: list[StagedAttachment] | None = None,
        seed: dict[str, Any] | None = None,
        approval_ctx: dict[str, Any] | None = None,
        envelope_ts: int | None = None,
    ) -> None:
        # In-flight message while LifeOS is actively generating -> default steer immediately
        if self._chat.is_active and self._chat.is_busy:
            if envelope_ts is not None:
                await self._channel.send_reaction("👀", envelope_ts)
            await self._chat.steer(text, attachments=attachments)
            return

        # Sliding 2.5s coalescer with 8s hard cap
        self._coalesce_channel = channel_name
        self._coalesce_texts.append(text)
        if attachments:
            self._coalesce_attachments.extend(attachments)
        if seed is not None:
            self._coalesce_seed = seed
        if approval_ctx is not None:
            self._coalesce_approval_ctx = approval_ctx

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
        seed = self._coalesce_seed
        approval_ctx = self._coalesce_approval_ctx
        channel_name = self._coalesce_channel

        self._coalesce_texts.clear()
        self._coalesce_attachments.clear()
        self._coalesce_seed = None
        self._coalesce_approval_ctx = None

        db_atts = await self._media.consume_pending_attachments(channel_name)
        seen_paths = {a.file_path for a in in_mem_atts}
        merged_atts = in_mem_atts + [a for a in db_atts if a.file_path not in seen_paths]

        reply = await self._chat.handle_turn(
            ChatTurnInput(
                channel=channel_name,
                text=combined_text,
                attachments=merged_atts,
                seed=seed,
                approval_context=approval_ctx,
            )
        )
        if reply:
            await self._channel.send_message(reply)

    async def _consume_seed(self, sent_ts: int) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_conversation_seeds
            SET consumed_at = now()
            WHERE sent_ts = $1 AND consumed_at IS NULL AND expires_at > now()
            RETURNING id, sent_ts, channel, source, topic, message, context_ref
            """,
            sent_ts,
        )
        return dict(row) if row is not None else None
