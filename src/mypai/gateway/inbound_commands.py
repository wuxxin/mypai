"""Deterministic Signal slash-command dispatch extracted from InboundRouter."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from mypai.gateway.approvals import (
    dagu_run_url,
    format_approval_badge,
    format_approval_outcome,
)
from mypai.gateway.board import BoardError, BoardService
from mypai.gateway.board_schemas import (
    BoardParkRequest,
    BoardPrivacyScope,
    BoardPromoteRequest,
    BoardRequestChangesRequest,
)
from mypai.gateway.config import parse_idle_duration
from mypai.gateway.ids import (
    PREFIX_APPROVAL,
    format_ambiguous_handle_error,
    resolve_handle,
    short_handle,
)
from mypai.gateway.media import StagedAttachment
from mypai.gateway.overview import compute_status_summary, format_status_ribbon

if TYPE_CHECKING:
    from mypai.gateway.inbound import InboundRouter


async def handle_slash_command(
    router: InboundRouter,
    text: str,
    attachments: list[StagedAttachment],
    *,
    envelope_ts: int | None = None,
) -> None:
    """Dispatch deterministic 0-LLM Signal slash commands."""
    parts = text.split(maxsplit=2)
    cmd = parts[0].lower()
    arg1 = parts[1] if len(parts) > 1 else ""
    rest = parts[2] if len(parts) > 2 else ""

    if cmd in ("/approve", "/deny"):
        await _cmd_approve_or_deny(router, text=text, cmd=cmd, arg1=arg1, rest=rest)
        return

    if cmd == "/status":
        await _cmd_status(router)
        return

    if cmd in ("/workflow", "/workflows", "/run"):
        if not arg1 or arg1.lower() == "list":
            reply = await router._workflows.list_workflows()
        else:
            reply = await router._workflows.trigger(arg1, rest, attachments=attachments or None)
        await router._channel.send_message(reply, text_mode="styled")
        await router._log_system_event(f"Principal ran `{text}` -> {reply[:240]}")
        return

    if cmd in ("/abort", "/stop"):
        if router._chat is None:
            await router._channel.send_message(
                "ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
                text_mode="styled",
            )
            return
        aborted = await router._chat.abort()
        msg = (
            "🛑 **Aborted** active LifeOS turn."
            if aborted
            else "ℹ️ **Idle** · no active LifeOS turn to abort."
        )
        await router._channel.send_message(msg, text_mode="styled")
        await router._log_system_event(f"Principal ran `{cmd}` -> {msg}")
        return

    if cmd == "/close":
        await _cmd_close(router, envelope_ts=envelope_ts)
        return

    if cmd == "/new":
        await _cmd_new(router, envelope_ts=envelope_ts)
        return

    if cmd == "/queue":
        queued_text = text[len(parts[0]) :].strip()
        if not queued_text and not attachments:
            await router._channel.send_message(
                "⚠️ **Usage** · `/queue <message>`", text_mode="styled"
            )
            return
        if router._chat is not None and router._chat.is_active and router._chat.is_busy:
            if await router._chat.follow_up(queued_text, attachments or None):
                await router._channel.send_message(
                    "📥 **Queued** follow-up message.", text_mode="styled"
                )
                return
        await router._route_chat_text(
            "messenger",
            queued_text,
            attachments=attachments,
        )
        return

    if cmd == "/dnd":
        await _cmd_dnd(router, text=text, arg1=arg1)
        return

    if cmd == "/approvals":
        await _cmd_approvals(router)
        return

    if cmd == "/ps":
        await _cmd_ps(router)
        return

    if cmd == "/system":
        await _cmd_system(router, text=text, arg1=arg1, rest=rest)
        return

    if cmd == "/board":
        await _cmd_board(router, text=text, arg1=arg1, rest=rest)
        return

    if cmd == "/mood":
        await _cmd_mood(router, text=text, envelope_ts=envelope_ts)
        return

    await router._channel.send_message(
        f"⚠️ **Unknown command** `{cmd}` · try `/mood`, `/board`, `/ps`, `/system`, `/approvals`, `/approve`, `/deny`, `/dnd`, `/status`, `/workflows`, `/abort`, `/close`, `/new`, `/queue`.",
        text_mode="styled",
    )


async def _cmd_approve_or_deny(
    router: InboundRouter, *, text: str, cmd: str, arg1: str, rest: str
) -> None:
    if not arg1:
        await router._channel.send_message(
            f"⚠️ **Usage** · `{cmd} <handle|AP-ID> [note]`",
            text_mode="styled",
        )
        return

    open_aps = (
        await router._approvals.list_open_approvals()
        if hasattr(router._approvals, "list_open_approvals")
        else await router._approvals.list_active_pending()
    )
    resolved_id, matches = resolve_handle(
        arg1,
        [str(ap["id"]) for ap in open_aps],
        prefix=PREFIX_APPROVAL,
    )
    if resolved_id is None and len(matches) > 1:
        await router._channel.send_message(
            f"⚠️ **Ambiguous handle** · {format_ambiguous_handle_error(arg1, matches)}",
            text_mode="styled",
        )
        return

    ap_id = resolved_id or (f"AP-{arg1}" if arg1.isdigit() else arg1.upper())
    decision = "approved" if cmd == "/approve" else "denied"
    resolved = await router._approvals.resolve_approval(
        ap_id,
        decision=decision,
        resolved_by="messenger:cmd",
        note=rest or None,
    )
    if resolved is None:
        existing = (
            await router._approvals.get_approval(ap_id)
            if hasattr(router._approvals, "get_approval")
            else None
        )
        if existing is not None:
            badge = format_approval_badge(existing)
            msg = f"⚠️ **Not pending** · `{badge}` ({existing.get('status', 'closed')})"
            run_url = dagu_run_url(existing.get("callback_url"), router._cfg.dagu_base_url)
            if run_url:
                msg = f"{msg}\n{run_url}"
        else:
            msg = f"⚠️ **Not pending** · `{ap_id}` is not pending or has expired."
        await router._channel.send_message(msg, text_mode="styled")
    else:
        outcome_msg = format_approval_outcome(
            resolved, decision, dagu_base_url=router._cfg.dagu_base_url
        )
        await router._channel.send_message(outcome_msg, text_mode="styled")
        await router._log_system_event(f"Principal ran `{text}` -> {outcome_msg}")


async def _cmd_status(router: InboundRouter) -> None:
    if hasattr(router._approvals, "list_open_approvals"):
        open_approvals = await router._approvals.list_open_approvals()
    else:
        open_approvals = await router._approvals.list_active_pending()
    open_asks: list[dict[str, Any]] = []
    if router._asks is not None and hasattr(router._asks, "list_open_asks"):
        open_asks = await router._asks.list_open_asks()
    unread_informs: list[dict[str, Any]] = []
    if router._informs is not None and hasattr(router._informs, "list_informs"):
        all_unread = await router._informs.list_informs(unread_only=True, limit=50)
        unread_informs = [it for it in all_unread if it.get("delivery_status") != "suppressed"]

    chat_st = (
        router._chat.status()
        if router._chat is not None
        else {"state": "unconfigured", "active": False, "busy": False}
    )
    active_wf = await router._workflows.active_runs()
    mesh_peers = await router._read_live_mesh_peers()

    session_statuses = (
        router._sessions.status()
        if router._sessions is not None
        else ([chat_st] if router._chat is not None else [])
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
            f", {int(round(float(idle_rem) / 60.0))}m idle left" if idle_rem is not None else ""
        )
        chat_detail = f"`{state_str}` · {turns} turns{idle_min}"
    sections = [ribbon]
    bullets = [f"• **Chat:** {chat_detail}"]
    if router._sessions is not None:
        extra_sessions = [s for s in session_statuses if s.get("name") != chat_st.get("name")]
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
        peer_names = ", ".join(str(p.get("title") or p.get("pid") or "?") for p in mesh_peers[:5])
        bullets.append(f"• **Mesh peers:** {len(mesh_peers)} ({peer_names})")
    bullets.append(f"• **Dagu UI:** {router._cfg.dagu_base_url.rstrip('/')}/")
    sections.append("\n".join(bullets))
    status_msg = "\n\n".join(sections)
    await router._channel.send_message(status_msg, text_mode="styled")
    await router._log_system_event(f"Principal ran `/status` -> {ribbon}")


async def _cmd_close(router: InboundRouter, *, envelope_ts: int | None) -> None:
    if router._chat is None:
        await router._channel.send_message(
            "ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
            text_mode="styled",
        )
        return
    chat_ctrl = router._chat

    async def _run_close() -> None:
        if chat_ctrl.is_busy:
            await chat_ctrl.abort()
        res = await chat_ctrl.close_session(reason="slash-close")
        msg = (
            "💤 **Closed** LifeOS session."
            if res.get("closed")
            else "ℹ️ **Idle** · no active LifeOS session."
        )
        await router._channel.send_message(msg, text_mode="styled")
        await router._log_system_event(f"Principal ran `/close` -> {msg}")

    if chat_ctrl.is_active or chat_ctrl.is_busy:
        if envelope_ts is not None:
            await router._channel.send_reaction("⏳", envelope_ts)
        router._spawn_bg(_run_close(), name="slash-close")
    else:
        await _run_close()


async def _cmd_new(router: InboundRouter, *, envelope_ts: int | None) -> None:
    if router._chat is None:
        await router._channel.send_message(
            "ℹ️ **Unconfigured** · no primary chat session in gateway.yml.",
            text_mode="styled",
        )
        return
    chat_ctrl = router._chat

    async def _run_new() -> None:
        if chat_ctrl.is_busy:
            await chat_ctrl.abort()
        await chat_ctrl.reset_session()
        msg = "💎 **Ready** for a fresh LifeOS session."
        await router._channel.send_message(msg, text_mode="styled")
        await router._log_system_event("Principal ran `/new` -> started fresh LifeOS session.")

    if chat_ctrl.is_active or chat_ctrl.is_busy:
        if envelope_ts is not None:
            await router._channel.send_reaction("⏳", envelope_ts)
        router._spawn_bg(_run_new(), name="slash-new")
    else:
        await _run_new()


async def _cmd_dnd(router: InboundRouter, *, text: str, arg1: str) -> None:
    if router._presence is None:
        await router._channel.send_message(
            "⚠️ **Presence** is not configured on this gateway.", text_mode="styled"
        )
        return
    arg = arg1.strip().lower()
    if not arg or arg == "status":
        snap = router._presence.snapshot()
        parts_lbl: list[str] = []
        if snap.get("manual_dnd"):
            until_s = f" until `{snap['manual_dnd_until']}`" if snap.get("manual_dnd_until") else ""
            parts_lbl.append(f"manual ON{until_s}")
        if snap.get("burst_dnd"):
            b_until = f" until `{snap['burst_dnd_until']}`" if snap.get("burst_dnd_until") else ""
            parts_lbl.append(f"burst auto-DND ON{b_until}")
        state_lbl = ", ".join(parts_lbl) if parts_lbl else "`OFF`"
        await router._channel.send_message(
            f"🌙 **DND** · {state_lbl} · route → `{snap['interactive_target']}`",
            text_mode="styled",
        )
        return
    if arg in ("off", "0", "false", "no"):
        router._presence.set_manual_dnd(False)
        await router._channel.send_message(
            "🔔 **DND disabled** · routing active.", text_mode="styled"
        )
        return
    dur_s: float | None = None
    if arg not in ("on", "1", "true", "yes"):
        try:
            dur_s = parse_idle_duration(arg)
        except ValueError:
            await router._channel.send_message(
                "⚠️ **Usage** · `/dnd [on|off|30m|2h|status]`", text_mode="styled"
            )
            return
    snap = router._presence.set_manual_dnd(True, duration_seconds=dur_s)
    suffix = f" for `{arg}`" if dur_s is not None else ""
    await router._channel.send_message(
        f"🌙 **DND enabled**{suffix} · non-urgent alerts held quietly in Attention Queue.",
        text_mode="styled",
    )
    await router._log_system_event(
        f"Principal ran `{text}` -> DND on ({snap.get('manual_dnd_until')})"
    )


async def _cmd_approvals(router: InboundRouter) -> None:
    items = (
        await router._approvals.list_open_approvals()
        if hasattr(router._approvals, "list_open_approvals")
        else await router._approvals.list_active_pending()
    )
    if not items:
        await router._channel.send_message("✅ **Approvals** · none pending.", text_mode="styled")
        return
    lines = [f"📋 **Open Approvals** · {len(items)}"]
    for ap in items[:10]:
        st_tag = "🔴" if ap.get("risk") == "high" else "🟡"
        lines.append(f"• {st_tag} `{format_approval_badge(ap)}` {ap['title']} ({ap.get('status')})")
    await router._channel.send_message("\n".join(lines), text_mode="styled")


async def _cmd_ps(router: InboundRouter) -> None:
    mesh_peers = await router._read_live_mesh_peers()
    active_wf = await router._workflows.active_runs()
    lines = ["🧭 **Active Agents & Sessions**"]
    if router._sessions is not None:
        for s in router._sessions.status():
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
    lines.append(f"*UI: http://{router._cfg.host}:{router._cfg.port}/ui*")
    await router._channel.send_message("\n".join(lines), text_mode="styled")


async def _cmd_system(router: InboundRouter, *, text: str, arg1: str, rest: str) -> None:
    if router._routing is None:
        await router._channel.send_message(
            "⚠️ **System ops** require the routing engine.", text_mode="styled"
        )
        return
    sub = arg1.strip().lower()
    target_arg = rest.strip()
    if sub == "restart":
        if not target_arg:
            await router._channel.send_message(
                "⚠️ **Usage** · `/system restart <unit>` (e.g. `mypai-gateway.service`, `mypai-io.target`, `mypai.target`)",
                text_mode="styled",
            )
            return
        rc, res = await router._routing.request_system_op(
            action="restart",
            target=target_arg,
            source="signal:/system",
        )
    elif sub == "upgrade":
        rc, res = await router._routing.request_system_op(
            action="upgrade",
            target=target_arg or "mypai",
            source="signal:/system",
        )
    else:
        await router._channel.send_message(
            "⚠️ **Usage** · `/system restart <unit>` or `/system upgrade [mypai|signal|syncthing|all]`",
            text_mode="styled",
        )
        return

    if rc >= 400 or not res.get("ok"):
        err = str(res.get("error") or f"HTTP {rc}")
        await router._channel.send_message(
            f"❌ **System {sub} rejected** · {err}",
            text_mode="styled",
        )
    else:
        ap = res.get("approval") or {}
        ap_id = short_handle(str(ap.get("id", "?")))
        await router._log_system_event(
            f"Principal ran `{text}` -> HIGH-RISK approval {ap_id} created"
        )


def _get_router_board(router: InboundRouter) -> BoardService | None:
    board = getattr(router, "_board", None)
    return board if isinstance(board, BoardService) else board


async def handle_board_inform_reaction(
    router: InboundRouter,
    inform_row: dict[str, Any],
    emoji: str,
) -> bool:
    """Handle Signal 👍/👎 reactions on board interactive informs."""
    board = _get_router_board(router)
    if board is None:
        return False
    reply = await board.handle_inform_reaction(inform_row, emoji, actor="principal")
    if reply is None:
        return False
    await router._channel.send_message(reply, text_mode="styled")
    await router._log_system_event(f"Principal reacted {emoji} on board inform -> {reply[:240]}")
    return True


async def _cmd_board(router: InboundRouter, *, text: str, arg1: str, rest: str) -> None:
    board = _get_router_board(router)
    if board is None:
        await router._channel.send_message(
            "⚠️ **Work Board** is not configured on this gateway.",
            text_mode="styled",
        )
        return

    sub = arg1.strip().lower()
    if not sub or sub in ("list", "status"):
        summary = await board.board_summary()
        cards: list[dict[str, Any]] = summary.get("cards") or []
        counts: dict[str, int] = summary.get("counts") or {}
        wip: dict[str, Any] = summary.get("wip") or {}
        local_wip = wip.get("local") or {}
        cloud_wip = wip.get("cloud") or {}

        needs_plan = [c for c in cards if c.get("needs_plan_approval")]
        in_review = [c for c in cards if c.get("status") == "review"]
        active = [
            c for c in cards if c.get("status") in ("planning", "building", "verifying", "shipping")
        ]

        lines = [
            f"📌 **Work Board** · Attention: {summary.get('attention_count', 0)} · "
            f"Ideas: {counts.get('ideas', 0)} · Backlog: {counts.get('backlog', 0)} · "
            f"Parked: {counts.get('parked', 0)}"
        ]
        lines.append(
            f"• **WIP:** LOCAL plan {local_wip.get('planning', 0)}/{local_wip.get('planning_cap', 1)} "
            f"build {local_wip.get('building', 0)}/{local_wip.get('building_cap', 1)} · "
            f"CLOUD plan {cloud_wip.get('planning', 0)}/{cloud_wip.get('planning_cap', 3)} "
            f"build {cloud_wip.get('building', 0)}/{cloud_wip.get('building_cap', 3)} "
            f"verify {cloud_wip.get('verifying', 0)}/{cloud_wip.get('verifying_cap', 3)}"
        )
        if needs_plan:
            lines.append(f"• **Needs Plan OK ({len(needs_plan)}):**")
            for c in needs_plan[:6]:
                scope_tag = c.get("privacy_scope", "private_required")
                lines.append(f"  • `{c['short_id']}` [{scope_tag}] {c['title']}")
        if in_review:
            lines.append(f"• **Review ({len(in_review)}):**")
            for c in in_review[:6]:
                scope_tag = c.get("privacy_scope", "private_required")
                lines.append(f"  • `{c['short_id']}` [{scope_tag}] {c['title']}")
        if active:
            lines.append(f"• **Active ({len(active)}):**")
            for c in active[:6]:
                scope_tag = c.get("privacy_scope", "private_required")
                lines.append(f"  • `{c['short_id']}` [{scope_tag}] `{c['status']}` — {c['title']}")
        lines.append("*Commands: `/board promote|ok|ship|changes|merge|park|resume <WK-xxxx>`*")
        msg = "\n".join(lines)
        await router._channel.send_message(msg, text_mode="styled")
        await router._log_system_event(
            f"Principal ran `/board` -> attention={summary.get('attention_count', 0)}"
        )
        return

    rest_tokens = rest.split(maxsplit=1)
    target_id = rest_tokens[0].strip() if rest_tokens else ""
    tail = rest_tokens[1].strip() if len(rest_tokens) > 1 else ""

    try:
        if sub == "promote":
            if not target_id:
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board promote <id> [private_required|non_private]`",
                    text_mode="styled",
                )
                return
            scope_arg: BoardPrivacyScope | None = None
            confirm_downgrade = False
            if tail:
                raw_scope = tail.split()[0].lower()
                if raw_scope in ("private", "private_required", "local"):
                    scope_arg = "private_required"
                elif raw_scope in ("non_private", "hybrid", "cloud"):
                    scope_arg = "non_private"
                    confirm_downgrade = True
                else:
                    await router._channel.send_message(
                        "⚠️ **Usage** · `/board promote <id> [private_required|non_private]`",
                        text_mode="styled",
                    )
                    return
            card = await board.promote_card(
                target_id,
                BoardPromoteRequest(
                    privacy_scope=scope_arg,
                    confirm_downgrade=confirm_downgrade,
                ),
                actor="principal",
            )
            msg = (
                f"⬆️ **Promoted** · `{card['short_id']}` {card['title']} "
                f"→ `backlog` (`{card['privacy_scope']}`)"
            )

        elif sub == "ok":
            if not target_id:
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board ok <id>`", text_mode="styled"
                )
                return
            card = await board.approve_plan(target_id, actor="principal")
            msg = f"✅ **Plan approved** · `{card['short_id']}` {card['title']} — queued for build."

        elif sub == "ship":
            if not target_id:
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board ship <id>`", text_mode="styled"
                )
                return
            card = await board.ship_card(target_id, actor="principal")
            ap_short = card.get("approval_short_id") or "AP"
            msg = (
                f"🚀 **Approved to ship** · `{card['short_id']}` {card['title']} "
                f"(`{ap_short}` → `ship-serial`)"
            )

        elif sub == "changes":
            if not target_id or not tail:
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board changes <id> <feedback...>`",
                    text_mode="styled",
                )
                return
            card = await board.request_changes(
                target_id,
                BoardRequestChangesRequest(feedback=tail),
                actor="principal",
            )
            dest = "plan" if card.get("status") == "backlog" else "build"
            msg = (
                f"🔁 **Changes requested** · `{card['short_id']}` {card['title']} "
                f"→ re-queued for {dest}."
            )

        elif sub == "merge":
            merge_target = tail.split()[0].strip() if tail else ""
            if not target_id or not merge_target:
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board merge <source_id> <target_id>`",
                    text_mode="styled",
                )
                return
            card = await board.merge_cards(target_id, merge_target, actor="principal")
            msg = f"🔀 **Merged** · `{target_id}` → `{card['short_id']}` {card['title']}"

        elif sub == "park":
            if not target_id:
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board park <id> [someday|blocked|paused-in-review]`",
                    text_mode="styled",
                )
                return
            reason_raw = tail.split()[0].lower() if tail else "someday"
            if reason_raw not in ("someday", "blocked", "paused-in-review"):
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board park <id> [someday|blocked|paused-in-review]`",
                    text_mode="styled",
                )
                return
            card = await board.park_card(
                target_id,
                BoardParkRequest(reason=reason_raw),
                actor="principal",
            )
            msg = f"🅿️ **Parked** · `{card['short_id']}` {card['title']} (`{reason_raw}`)"

        elif sub == "resume":
            if not target_id:
                await router._channel.send_message(
                    "⚠️ **Usage** · `/board resume <id>`", text_mode="styled"
                )
                return
            card = await board.resume_card(target_id, actor="principal")
            msg = f"▶️ **Resumed** · `{card['short_id']}` {card['title']} → `{card['status']}`"

        else:
            await router._channel.send_message(
                "⚠️ **Usage** · `/board [promote|ok|ship|changes|merge|park|resume] ...`",
                text_mode="styled",
            )
            return
    except BoardError as exc:
        await router._channel.send_message(f"❌ **Board error** · {exc}", text_mode="styled")
        return

    await router._channel.send_message(msg, text_mode="styled")
    await router._log_system_event(f"Principal ran `{text}` -> {msg}")


async def _cmd_mood(
    router: InboundRouter,
    *,
    text: str,
    envelope_ts: int | None,
) -> None:
    wizard = getattr(router, "_mood_wizard", None)
    if wizard is None:
        await router._channel.send_message(
            "⚠️ **Mood Review** is not configured on this gateway.",
            text_mode="styled",
        )
        return
    # Never log raw `/mood` arguments or replies into gateway_events (which are
    # surfaced in GET /v1/overview to Bearer callers including cloud agents).
    await wizard.handle_command(text, envelope_ts=envelope_ts)
