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

from mypai.gateway.approvals import (
    ApprovalService,
    dagu_run_url,
    format_approval_badge,
    format_approval_outcome,
)
from mypai.gateway.asks import AskService
from mypai.gateway.backends import ChatController, ChatTurnInput, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter, InboundAttachment, InboundEvent
from mypai.gateway.config import GatewayConfig, parse_idle_duration
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import (
    PREFIX_APPROVAL,
    format_ambiguous_handle_error,
    resolve_handle,
    short_handle,
)
from mypai.gateway.informs import InformService
from mypai.gateway.media import MediaPipeline, StagedAttachment
from mypai.gateway.overview import compute_status_summary, format_status_ribbon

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
        from mypai.gateway.overview import read_omp_mesh_peers

        return await read_omp_mesh_peers(self._cfg.omp_daemon_dir, build_label="gateway-status")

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

        # Priority 1: Emoji reaction on pending approval, ask, or inform (0 ms)
        if event.event_kind == "reaction":
            await self._handle_reaction(event)
            return

        # Priority 1b: Native Signal poll vote (0 ms)
        if event.event_kind == "poll_vote":
            if self._asks is not None and event.poll_target_ts is not None:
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

        # Check if quoting an inform (marking read and extracting optional conversation_seed)
        seed: dict[str, Any] | None = None
        if event.quote_target_ts is not None:
            seed = await self._consume_inform_seed(event.quote_target_ts)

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
        emoji = (event.reaction_emoji or "").strip()
        if not emoji:
            return

        decision: str | None = None
        if emoji in APPROVE_EMOJIS:
            decision = "approved"
        elif emoji in DENY_EMOJIS:
            decision = "denied"

        if decision is not None:
            pending_ap = await self._approvals.get_pending_by_sent_ts(event.reaction_target_ts)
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
                    event.reaction_target_ts,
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

        # Inform reaction via principal_message_refs (supports any emoji in reaction_actions)
        if self._informs is not None:
            inform = await self._informs.get_inform_by_message_ref(
                "messenger", str(event.reaction_target_ts)
            )
            if inform is not None:
                await self._informs.react(str(inform["id"]), emoji=emoji, channel="messenger")
                await self._log_system_event(
                    f"Principal reacted {emoji} on inform {short_handle(str(inform['id']))}"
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
            await self._handle_voice_note(event, voice_atts[0])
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
                        channel=event.channel,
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
        parts = text.split(maxsplit=2)
        cmd = parts[0].lower()
        arg1 = parts[1] if len(parts) > 1 else ""
        rest = parts[2] if len(parts) > 2 else ""

        if cmd in ("/approve", "/deny"):
            if not arg1:
                await self._channel.send_message(
                    f"⚠️ **Usage** · `{cmd} <handle|AP-ID> [note]`",
                    text_mode="styled",
                )
                return

            open_aps = (
                await self._approvals.list_open_approvals()
                if hasattr(self._approvals, "list_open_approvals")
                else await self._approvals.list_active_pending()
            )
            resolved_id, matches = resolve_handle(
                arg1,
                [str(ap["id"]) for ap in open_aps],
                prefix=PREFIX_APPROVAL,
            )
            if resolved_id is None and len(matches) > 1:
                await self._channel.send_message(
                    f"⚠️ **Ambiguous handle** · {format_ambiguous_handle_error(arg1, matches)}",
                    text_mode="styled",
                )
                return

            ap_id = resolved_id or (f"AP-{arg1}" if arg1.isdigit() else arg1.upper())
            decision = "approved" if cmd == "/approve" else "denied"
            resolved = await self._approvals.resolve_approval(
                ap_id,
                decision=decision,
                resolved_by="messenger:cmd",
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
                outcome_msg = format_approval_outcome(
                    resolved, decision, dagu_base_url=self._cfg.dagu_base_url
                )
                await self._channel.send_message(outcome_msg, text_mode="styled")
                await self._log_system_event(f"Principal ran `{text}` -> {outcome_msg}")
            return

        if cmd == "/status":
            if hasattr(self._approvals, "list_open_approvals"):
                open_approvals = await self._approvals.list_open_approvals()
            else:
                open_approvals = await self._approvals.list_active_pending()
            open_asks: list[dict[str, Any]] = []
            if self._asks is not None and hasattr(self._asks, "list_open_asks"):
                open_asks = await self._asks.list_open_asks()
            parked_asks = [a for a in open_asks if a.get("status") == "parked"]
            unread_informs: list[dict[str, Any]] = []
            if self._informs is not None and hasattr(self._informs, "list_informs"):
                all_unread = await self._informs.list_informs(unread_only=True, limit=50)
                unread_informs = [
                    it for it in all_unread if it.get("delivery_status") != "suppressed"
                ]

            chat_st = (
                self._chat.status()
                if self._chat is not None
                else {"state": "unconfigured", "active": False, "busy": False}
            )
            active_wf = await self._workflows.active_runs()
            mesh_peers = await self._read_live_mesh_peers()

            session_statuses = (
                self._sessions.status()
                if self._sessions is not None
                else ([chat_st] if self._chat is not None else [])
            )
            seen_pids: set[int] = set()
            agent_rows: list[dict[str, Any]] = []
            for s in session_statuses:
                pid = s.get("pid")
                if isinstance(pid, int):
                    seen_pids.add(pid)
                agent_rows.append(
                    {
                        "type": "headless-harness",
                        "status": str(s.get("state") or "idle").lower(),
                        "busy": bool(s.get("busy")),
                    }
                )
            for p in mesh_peers:
                pid = p.get("pid")
                if isinstance(pid, int) and pid in seen_pids:
                    continue
                p_status = str(p.get("status") or "active").lower()
                agent_rows.append(
                    {
                        "type": "interactive-terminal",
                        "status": p_status,
                        "busy": p_status in ("running", "busy", "working"),
                    }
                )
            status_summary = compute_status_summary(
                agents=agent_rows,
                running_workflows=len(active_wf),
                unread_informs=len(unread_informs),
                open_approvals=len(open_approvals),
                open_asks=len(open_asks),
                parked_asks=len(parked_asks),
            )
            ribbon = format_status_ribbon(status_summary)

            state_str = str(chat_st.get("state", "IDLE")).lower()
            lifecycle_str = str(chat_st.get("lifecycle") or chat_st.get("phase") or "ready")
            chat_detail = (
                f"`{state_str}`"
                if lifecycle_str.lower() == state_str
                else f"`{state_str}` ({lifecycle_str})"
            )
            if chat_st.get("active"):
                turns = chat_st.get("turn_count", 0)
                idle_rem = chat_st.get("idle_remaining_s")
                idle_min = (
                    f", {int(round(float(idle_rem) / 60.0))}m idle left"
                    if idle_rem is not None
                    else ""
                )
                chat_detail = f"`{state_str}` · {turns} turns{idle_min}"
            sections = [ribbon]
            bullets = [
                f"• **Chat:** {chat_detail}",
            ]
            if self._sessions is not None:
                extra_sessions = [
                    s for s in session_statuses if s.get("name") != chat_st.get("name")
                ]
                if extra_sessions:
                    summary_parts = [
                        f"`{s['name']}` ({str(s.get('state', 'IDLE')).lower()}, {s.get('start', 'on_demand')})"
                        for s in extra_sessions[:6]
                    ]
                    bullets.append(f"• **Sessions:** {', '.join(summary_parts)}")
            if open_approvals:
                bullets.append(f"• **Approvals:** {len(open_approvals)}")
                for ap in open_approvals[:5]:
                    bullets.append(f"  • `{format_approval_badge(ap)}` {ap['title']}")
            if open_asks:
                bullets.append(f"• **Asks:** {len(open_asks)}")
                for ak in open_asks[:5]:
                    bullets.append(
                        f"  • `{short_handle(str(ak['id']))}` {str(ak.get('question', ''))[:100]}"
                    )
            if active_wf:
                bullets.append(f"• **Active workflows:** {len(active_wf)}")
                for run in active_wf[:5]:
                    bullets.append(f"  • `{run['name']}` ({run['status']}) `{run['dagRunId'][:8]}`")
            if mesh_peers:
                peer_names = ", ".join(
                    str(p.get("title") or p.get("pid") or "?") for p in mesh_peers[:5]
                )
                bullets.append(f"• **Mesh peers:** {len(mesh_peers)} ({peer_names})")
            bullets.append(f"• **Dagu UI:** {self._cfg.dagu_base_url.rstrip('/')}/")
            sections.append("\n".join(bullets))
            status_msg = "\n\n".join(sections)
            await self._channel.send_message(status_msg, text_mode="styled")
            await self._log_system_event(f"Principal ran `/status` -> {ribbon}")
            return

        if cmd in ("/workflow", "/workflows", "/run"):
            if not arg1 or arg1.lower() == "list":
                reply = await self._workflows.list_workflows()
            else:
                reply = await self._workflows.trigger(arg1, rest, attachments=attachments or None)
            await self._channel.send_message(reply, text_mode="styled")
            await self._log_system_event(f"Principal ran `{text}` -> {reply[:240]}")
            return

        if cmd in ("/abort", "/stop"):
            if self._chat is None:
                await self._channel.send_message(
                    "ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
                    text_mode="styled",
                )
                return
            aborted = await self._chat.abort()
            msg = (
                "🛑 **Aborted** active LifeOS turn."
                if aborted
                else "ℹ️ **Idle** · no active LifeOS turn to abort."
            )
            await self._channel.send_message(msg, text_mode="styled")
            await self._log_system_event(f"Principal ran `{cmd}` -> {msg}")
            return

        if cmd == "/close":
            if self._chat is None:
                await self._channel.send_message(
                    "ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
                    text_mode="styled",
                )
                return
            chat_ctrl = self._chat

            async def _run_close() -> None:
                if chat_ctrl.is_busy:
                    await chat_ctrl.abort()
                res = await chat_ctrl.close_session(reason="slash-close")
                msg = (
                    "💤 **Closed** LifeOS session."
                    if res.get("closed")
                    else "ℹ️ **Idle** · no active LifeOS session."
                )
                await self._channel.send_message(msg, text_mode="styled")
                await self._log_system_event(f"Principal ran `/close` -> {msg}")

            if chat_ctrl.is_active or chat_ctrl.is_busy:
                if envelope_ts is not None:
                    await self._channel.send_reaction("⏳", envelope_ts)
                self._spawn_bg(_run_close(), name="slash-close")
            else:
                await _run_close()
            return

        if cmd == "/new":
            if self._chat is None:
                await self._channel.send_message(
                    "ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
                    text_mode="styled",
                )
                return
            chat_ctrl = self._chat

            async def _run_new() -> None:
                if chat_ctrl.is_busy:
                    await chat_ctrl.abort()
                await chat_ctrl.reset_session()
                msg = "💎 **Ready** for a fresh LifeOS session."
                await self._channel.send_message(msg, text_mode="styled")
                await self._log_system_event(
                    "Principal ran `/new` -> started fresh LifeOS session."
                )

            if chat_ctrl.is_active or chat_ctrl.is_busy:
                if envelope_ts is not None:
                    await self._channel.send_reaction("⏳", envelope_ts)
                self._spawn_bg(_run_new(), name="slash-new")
            else:
                await _run_new()
            return

        if cmd == "/queue":
            queued_text = text[len(parts[0]) :].strip()
            if not queued_text and not attachments:
                await self._channel.send_message(
                    "⚠️ **Usage** · `/queue <message>`", text_mode="styled"
                )
                return
            if self._chat is not None and self._chat.is_active and self._chat.is_busy:
                if await self._chat.follow_up(queued_text, attachments or None):
                    await self._channel.send_message(
                        "📥 **Queued** follow-up message.", text_mode="styled"
                    )
                    return
            await self._route_chat_text(
                "messenger",
                queued_text,
                attachments=attachments,
            )
            return

        if cmd in ("/dnd",):
            if self._presence is None:
                await self._channel.send_message(
                    "⚠️ **Presence** is not configured on this gateway.", text_mode="styled"
                )
                return
            arg = arg1.strip().lower()
            if not arg or arg == "status":
                snap = self._presence.snapshot()
                parts_lbl: list[str] = []
                if snap.get("manual_dnd"):
                    until_s = (
                        f" until `{snap['manual_dnd_until']}`"
                        if snap.get("manual_dnd_until")
                        else ""
                    )
                    parts_lbl.append(f"manual ON{until_s}")
                if snap.get("burst_dnd"):
                    b_until = (
                        f" until `{snap['burst_dnd_until']}`" if snap.get("burst_dnd_until") else ""
                    )
                    parts_lbl.append(f"burst auto-DND ON{b_until}")
                state_lbl = ", ".join(parts_lbl) if parts_lbl else "`OFF`"
                await self._channel.send_message(
                    f"🌙 **DND** · {state_lbl} · route → `{snap['interactive_target']}`",
                    text_mode="styled",
                )
                return
            if arg in ("off", "0", "false", "no"):
                self._presence.set_manual_dnd(False)
                await self._channel.send_message(
                    "🔔 **DND disabled** · routing active.", text_mode="styled"
                )
                if self._routing is not None:
                    await self._routing.unpark_all(trigger="signal:/dnd-off")
                return
            dur_s: float | None = None
            if arg not in ("on", "1", "true", "yes"):
                try:
                    dur_s = parse_idle_duration(arg)
                except ValueError:
                    await self._channel.send_message(
                        "⚠️ **Usage** · `/dnd [on|off|30m|2h|status]`", text_mode="styled"
                    )
                    return
            snap = self._presence.set_manual_dnd(True, duration_seconds=dur_s)
            suffix = f" for `{arg}`" if dur_s is not None else ""
            await self._channel.send_message(
                f"🌙 **DND enabled**{suffix} · non-high-risk alerts deferred/parked.",
                text_mode="styled",
            )
            await self._log_system_event(
                f"Principal ran `{text}` -> DND on ({snap.get('manual_dnd_until')})"
            )
            return

        if cmd == "/park":
            if self._routing is None:
                await self._channel.send_message(
                    "⚠️ **Parking** is not configured on this gateway.", text_mode="styled"
                )
                return
            res = await self._routing.park_pending(reason="signal:/park")
            await self._channel.send_message(
                f"🅿️ **Parked** · {res['parked_approvals']} approval(s), {res['parked_asks']} ask(s) (TTL paused).",
                text_mode="styled",
            )
            return

        if cmd == "/unpark":
            if self._routing is None:
                await self._channel.send_message(
                    "⚠️ **Unparking** is not configured on this gateway.", text_mode="styled"
                )
                return
            res = await self._routing.unpark_all(trigger="signal:/unpark")
            if (
                res["resumed_approvals"] == 0
                and res["resumed_asks"] == 0
                and res.get("flushed_informs", 0) == 0
            ):
                await self._channel.send_message(
                    "ℹ️ **Nothing parked** · 0 parked requests, 0 queued informs.",
                    text_mode="styled",
                )
            return

        if cmd == "/approvals":
            items = (
                await self._approvals.list_open_approvals()
                if hasattr(self._approvals, "list_open_approvals")
                else await self._approvals.list_active_pending()
            )
            if not items:
                await self._channel.send_message(
                    "✅ **Approvals** · none pending or parked.", text_mode="styled"
                )
                return
            lines = [f"📋 **Open Approvals** · {len(items)}"]
            for ap in items[:10]:
                st_tag = (
                    "🅿️"
                    if ap.get("status") == "parked"
                    else ("🔴" if ap.get("risk") == "high" else "🟡")
                )
                lines.append(
                    f"• {st_tag} `{format_approval_badge(ap)}` {ap['title']} ({ap.get('status')})"
                )
            await self._channel.send_message("\n".join(lines), text_mode="styled")
            return

        if cmd == "/ps":
            mesh_peers = await self._read_live_mesh_peers()
            active_wf = await self._workflows.active_runs()
            lines = ["🧭 **Active Agents & Sessions**"]
            if self._sessions is not None:
                for s in self._sessions.status():
                    lines.append(
                        f"• `session:{s['name']}` ({s.get('kind', 'agent')}) · `{str(s.get('state', 'idle')).lower()}` · turns={s.get('turn_count', 0)}"
                    )
            for p in mesh_peers[:8]:
                raw_st = p.get("state")
                st: dict[str, Any] = raw_st if isinstance(raw_st, dict) else {}
                lines.append(
                    f"• `pid:{p.get('pid')}` · {st.get('title') or p.get('title') or 'omp'} (`{str(st.get('status', 'active')).lower()}`)"
                )
            for run in active_wf[:5]:
                lines.append(f"• `dagu:{run['name']}/{run['dagRunId'][:8]}` · `{run['status']}`")
            lines.append(f"*UI: http://{self._cfg.host}:{self._cfg.port}/ui*")
            await self._channel.send_message("\n".join(lines), text_mode="styled")
            return

        if cmd == "/system":
            if self._routing is None:
                await self._channel.send_message(
                    "⚠️ **System ops** require the routing engine.", text_mode="styled"
                )
                return
            sub = arg1.strip().lower()
            target_arg = rest.strip()
            if sub == "restart":
                if not target_arg:
                    await self._channel.send_message(
                        "⚠️ **Usage** · `/system restart <unit>` (e.g. `mypai-gateway.service`, `mypai-io.target`, `mypai.target`)",
                        text_mode="styled",
                    )
                    return
                rc, res = await self._routing.request_system_op(
                    action="restart",
                    target=target_arg,
                    source="signal:/system",
                )
            elif sub == "upgrade":
                rc, res = await self._routing.request_system_op(
                    action="upgrade",
                    target=target_arg or "mypai",
                    source="signal:/system",
                )
            else:
                await self._channel.send_message(
                    "⚠️ **Usage** · `/system restart <unit>` or `/system upgrade [mypai|signal|syncthing|all]`",
                    text_mode="styled",
                )
                return

            if rc >= 400 or not res.get("ok"):
                err = str(res.get("error") or f"HTTP {rc}")
                await self._channel.send_message(
                    f"❌ **System {sub} rejected** · {err}",
                    text_mode="styled",
                )
            else:
                ap = res.get("approval") or {}
                ap_id = short_handle(str(ap.get("id", "?")))
                await self._log_system_event(
                    f"Principal ran `{text}` -> HIGH-RISK approval {ap_id} created"
                )
            return

        await self._channel.send_message(
            f"⚠️ **Unknown command** `{cmd}` · try `/ps`, `/system`, `/approvals`, `/approve`, `/deny`, `/park`, `/unpark`, `/dnd`, `/status`, `/workflows`, `/abort`, `/close`, `/new`, `/queue`.",
            text_mode="styled",
        )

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
    ) -> None:
        if event.channel in ("signal", "messenger"):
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
                    channel=channel_name,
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
                await self._channel.send_message(reply, text_mode="styled")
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
        seed: dict[str, Any] | None = None,
        approval_ctx: dict[str, Any] | None = None,
        envelope_ts: int | None = None,
    ) -> None:
        # In-flight message while LifeOS is actively generating -> steer first, react 👀 on success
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
        if seed is not None:
            self._coalesce_seed = seed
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
        seed = self._coalesce_seed
        approval_ctx = self._coalesce_approval_ctx
        envelope_ts = self._coalesce_envelope_ts
        channel_name = self._coalesce_channel

        self._coalesce_texts.clear()
        self._coalesce_attachments.clear()
        self._coalesce_seed = None
        self._coalesce_approval_ctx = None
        self._coalesce_envelope_ts = None

        db_atts = await self._media.consume_pending_attachments(channel_name)
        seen_paths = {a.file_path for a in in_mem_atts}
        merged_atts = in_mem_atts + [a for a in db_atts if a.file_path not in seen_paths]

        task = self._spawn_bg(
            self._run_turn_safe(
                ChatTurnInput(
                    channel=channel_name,
                    text=combined_text,
                    attachments=merged_atts,
                    seed=seed,
                    approval_context=approval_ctx,
                    envelope_ts=envelope_ts,
                )
            ),
            name="chat-turn",
        )
        await task

    async def _consume_inform_seed(self, sent_ts: int) -> dict[str, Any] | None:
        """Look up a quoted inform via principal_message_refs, mark read, and extract seed context."""
        inform: dict[str, Any] | None = None
        if self._informs is not None:
            inform = await self._informs.get_inform_by_message_ref("messenger", str(sent_ts))
            if inform is not None:
                await self._informs.mark_read(str(inform["id"]), read_channel="messenger")
        elif self._db is not None and hasattr(self._db, "lookup_message_ref"):
            ref = await self._db.lookup_message_ref("messenger", str(sent_ts))
            if ref is not None and ref.get("target_kind") == "inform":
                row = await self._db.pool.fetchrow(
                    "SELECT * FROM principal_informs WHERE id = $1",
                    str(ref["target_id"]),
                )
                inform = dict(row) if row is not None else None

        if inform is None:
            return None

        raw_seed = inform.get("conversation_seed")
        if isinstance(raw_seed, dict):
            return {
                "id": inform["id"],
                "source": inform.get("source") or "inform",
                "topic": str(raw_seed.get("topic") or inform.get("title") or "Inform"),
                "message": str(inform.get("body") or ""),
                "context_ref": raw_seed.get("context_ref") or {},
                "system_hint": raw_seed.get("system_hint"),
            }
        return {
            "id": inform["id"],
            "source": inform.get("source") or "inform",
            "topic": str(inform.get("title") or inform.get("source") or "Inform"),
            "message": str(inform.get("body") or ""),
            "context_ref": {},
        }
