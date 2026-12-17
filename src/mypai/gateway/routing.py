"""Unified principal routing engine: inform/ask/approval routing, controller delegation, parking & auto-flush."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal

from mypai.gateway.approvals import ApprovalService, format_approval_badge
from mypai.gateway.asks import AskService
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.delegation import (
    ControllerVerdict,
    parse_controller_verdict,
)
from mypai.gateway.delegation import (
    delegate_to_controller as _delegate_to_controller,
)
from mypai.gateway.delegation import (
    resolve_session_approver as _resolve_session_approver,
)
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.formatting import format_for_desktop, resolve_desktop_icon
from mypai.gateway.ids import new_ask_id, short_handle
from mypai.gateway.informs import InformService, send_desktop_notification_compat
from mypai.gateway.mesh_client import OmpMeshPusher, parse_caller_pid
from mypai.gateway.presence import InteractionChannel, PrincipalPresenceState
from mypai.gateway.schemas import OnTimeoutPolicy, TargetChannel
from mypai.gateway.system_dispatch import (
    dispatch_system_op_if_present as _dispatch_system_op,
)
from mypai.gateway.system_dispatch import (
    request_system_op as _request_system_op,
)
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)

__all__ = [
    "ControllerVerdict",
    "DesktopBridgeClient",
    "PrincipalRoutingEngine",
    "parse_controller_verdict",
]


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "resolved_at", "parked_at", "parked_expires_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


class PrincipalRoutingEngine:
    """Unified router coordinating presence, controller delegation, parking, and auto-flush."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        channel: ChannelAdapter,
        approvals: ApprovalService,
        asks: AskService | None,
        presence: PrincipalPresenceState,
        *,
        informs: InformService | None = None,
        sessions: NamedSessionManager | None = None,
        desktop_bridge: DesktopBridgeClient | None = None,
        controller_runner: Any = None,
        mesh_pusher: OmpMeshPusher | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._channel = channel
        self._approvals = approvals
        self._asks = asks
        self._informs = informs
        self._presence = presence
        self._sessions = sessions
        self._controller_runner = controller_runner
        self._desktop = desktop_bridge or DesktopBridgeClient(config.presence.desktop_bridge_socket)
        self._mesh_pusher = mesh_pusher or OmpMeshPusher(config.omp_daemon_dir)
        self._dispatched_system_ops: set[str] = set()
        self._presence.set_return_callback(self._handle_presence_return)
        self._presence.set_flush_callback(self._handle_auto_flush)
        if hasattr(self._approvals, "set_on_resolved"):
            self._approvals.set_on_resolved(self._on_item_resolved)
        if self._asks is not None and hasattr(self._asks, "set_on_resolved"):
            self._asks.set_on_resolved(self._on_item_resolved)

    async def _close_desktop_for_item(self, kind: str, item: dict[str, Any]) -> None:
        req_id = str(item.get("id") or "").strip()
        if req_id:
            await self._desktop.close_request(req_id)
            if self._db is not None and hasattr(self._db, "list_message_refs"):
                try:
                    refs = await self._db.list_message_refs(kind, req_id, channel="desktop")
                    for ref in refs:
                        ext = str(ref.get("external_id") or "")
                        if ext.isdigit():
                            await self._desktop.close_notification(int(ext))
                except Exception:
                    pass
        elif isinstance(item.get("desktop_notification_id"), int):
            await self._desktop.close_notification(int(item["desktop_notification_id"]))

    async def _on_item_resolved(self, item: dict[str, Any]) -> None:
        req_id = str(item.get("id") or "").strip()
        kind = "ask" if req_id.startswith("AK-") or "question" in item else "approval"
        await self._close_desktop_for_item(kind, item)

        # Unified atomic system_op dispatch for every approval resolution path
        if str(item.get("status") or "") == "approved":
            await self._dispatch_system_op_if_present(item)

        # Deliver unparked ask answers or approval decisions/expirations to originating caller
        raw_meta = item.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        status = str(item.get("status") or "")
        if meta.get("was_parked") is True and status in (
            "answered",
            "approved",
            "denied",
            "expired",
        ):
            if kind == "ask":
                if status == "answered":
                    ans = item.get("answer")
                    sel = item.get("selected_options") or []
                    form_ans = item.get("form_answers")
                    if isinstance(form_ans, dict) and form_ans:
                        ans_text = json.dumps(form_ans, ensure_ascii=False)
                    elif ans:
                        ans_text = str(ans)
                    else:
                        ans_text = ", ".join(str(x) for x in sel)
                    msg = (
                        f'[Unparked ask answer for {req_id}: "{item.get("question", "")}"] '
                        f"Principal answered: {ans_text}"
                    )
                else:
                    msg = (
                        f'[Unparked ask expired for {req_id}: "{item.get("question", "")}"] '
                        f"Status: {status}"
                    )
            else:
                note_raw = str(item.get("note") or "").strip()
                note_suffix = f" (note: {note_raw})" if note_raw else ""
                msg = (
                    f'[Unparked approval decision for {req_id}: "{item.get("title", "")}"] '
                    f"Principal {status}{note_suffix}"
                )

            target_session = str(meta.get("session") or "").strip()
            if (
                self._sessions is not None
                and target_session
                and self._sessions.get(target_session) is not None
            ):
                try:
                    await self._sessions.send_session(
                        target_session,
                        message=msg,
                        mode="follow_up",
                        wait_reply=False,
                    )
                except Exception:
                    log.debug(
                        "Could not deliver unparked resolution follow_up to %s",
                        target_session,
                        exc_info=True,
                    )
            elif meta.get("caller_watch") is not True and self._mesh_pusher is not None:
                caller_pid = parse_caller_pid(item.get("source"), meta)
                if caller_pid is not None:
                    try:
                        await self._mesh_pusher.send_to_pid(caller_pid, body=msg)
                    except Exception:
                        log.debug(
                            "Could not push unparked resolution to pid:%s",
                            caller_pid,
                            exc_info=True,
                        )

    async def handle_desktop_dismissed(
        self, *, request_id: str, kind: str = "approval"
    ) -> dict[str, Any]:
        """Fall back to messenger when the user dismisses a desktop approval/ask without answering."""
        if kind in ("inform", "status_pad"):
            return {"ok": True, "fallback": "noop", "request_id": request_id}

        if kind == "approval":
            approval = await self._approvals.get_approval(request_id)
            if (
                approval is not None
                and approval.get("status") == "pending"
                and approval.get("sent_ts") is None
            ):
                await self._approvals.deliver_to_channel(approval)
                if self._db is not None:
                    await self._db.pool.execute(
                        "UPDATE principal_approvals SET routing_target = 'messenger' WHERE id = $1",
                        request_id,
                    )
                await self._log_event(
                    "desktop_dismissed_fallback",
                    source=str(approval.get("source") or "desktop"),
                    channel="messenger",
                    summary=f"[approval:{short_handle(request_id)}] dismissed on desktop -> fell back to messenger",
                    payload={"request_id": request_id, "kind": kind},
                )
                return {"ok": True, "fallback": "messenger", "request_id": request_id}
            return {"ok": True, "fallback": "noop", "request_id": request_id}

        if self._asks is not None:
            ask = await self._asks.get_ask(request_id)
            if ask is not None and ask.get("status") == "pending" and ask.get("sent_ts") is None:
                opts = list(ask.get("options") or [])
                if len(opts) >= 2:
                    send_res = await self._channel.send_poll(
                        str(ask.get("question") or ""),
                        opts,
                        allow_multiple=bool(ask.get("allow_multiple", False)),
                    )
                else:
                    send_res = await self._channel.send_message(
                        f"❓ **{short_handle(request_id)}** ({ask.get('source', 'ask')})\n\n{ask.get('question', '')}",
                        text_mode="styled",
                    )
                if send_res.sent_ts is not None:
                    await self._asks.record_messenger_sent_ts(
                        request_id,
                        send_res.sent_ts,
                        routing_target="messenger",
                    )
                await self._log_event(
                    "desktop_dismissed_fallback",
                    source=str(ask.get("source") or "desktop"),
                    channel="messenger",
                    summary=f"[ask:{short_handle(request_id)}] dismissed on desktop -> fell back to messenger",
                    payload={"request_id": request_id, "kind": kind},
                )
                return {"ok": True, "fallback": "messenger", "request_id": request_id}
        return {"ok": True, "fallback": "noop", "request_id": request_id}

    @property
    def presence(self) -> PrincipalPresenceState:
        return self._presence

    @property
    def desktop_bridge(self) -> DesktopBridgeClient:
        return self._desktop

    @property
    def informs(self) -> InformService | None:
        return self._informs

    def resolve_session_approver(
        self,
        *,
        source: str,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        """Resolve the configured approver strictly from server-side session config."""
        return _resolve_session_approver(
            config=self._cfg,
            sessions=self._sessions,
            source=source,
            metadata=metadata,
        )

    async def delegate_to_controller(
        self,
        approver_name: str,
        *,
        kind: Literal["approval", "ask"],
        source: str,
        title: str,
        summary: str,
        options: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> ControllerVerdict:
        """Run delegated policy review against stateless routing.controller or a named session."""
        return await _delegate_to_controller(
            config=self._cfg,
            sessions=self._sessions,
            controller_runner=self._controller_runner,
            approver_name=approver_name,
            kind=kind,
            source=source,
            title=title,
            summary=summary,
            options=options,
            metadata=metadata,
        )

    async def _log_event(
        self,
        event_kind: str,
        *,
        source: str,
        summary: str,
        channel: str = "gateway",
        payload: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> None:
        if self._db is None or not hasattr(self._db, "insert_gateway_event"):
            return
        try:
            await self._db.insert_gateway_event(
                event_kind=event_kind,
                source=source,
                channel=channel,
                summary=summary[:600],
                payload=payload or {},
                caller_type=caller_type,
                llm=llm,
                session_id=session_id,
                session_title=session_title,
                ttl_seconds=self._cfg.gateway_event_ttl_seconds,
            )
        except Exception:
            log.debug("Could not persist routing gateway event", exc_info=True)

    async def route_inform(self, **kwargs: Any) -> dict[str, Any]:
        """Delegate an inform creation/routing request to InformService."""
        if self._informs is None:
            raise RuntimeError("InformService is not configured on PrincipalRoutingEngine")
        return await self._informs.create_inform(**kwargs)

    async def route_approval(
        self,
        *,
        source: str,
        title: str,
        summary: str,
        risk: Literal["normal", "high"] = "normal",
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int | None = None,
        target_channel: TargetChannel = "auto",
        on_timeout: OnTimeoutPolicy | None = None,
        max_parked_seconds: int | None = None,
        callback_url: str | None = None,
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Route an approval through HIGH-RISK guard, optional controller delegation, and presence."""
        effective_risk: Literal["normal", "high"] = risk
        meta = dict(metadata or {})
        is_system_op = isinstance(meta.get("system_op"), dict)
        if is_system_op and on_timeout == "park":
            raise ValueError("system_ops approvals forbid on_timeout='park' (must expire)")
        eff_on_timeout: OnTimeoutPolicy | None = "expire" if is_system_op else on_timeout

        verdict: ControllerVerdict | None = None
        delegated_to: str | None = None

        # Step 1: Non-high-risk optional controller delegation
        if effective_risk != "high":
            approver_name = self.resolve_session_approver(source=source, metadata=meta)
            if approver_name is not None:
                delegated_to = approver_name
                verdict = await self.delegate_to_controller(
                    approver_name,
                    kind="approval",
                    source=source,
                    title=title,
                    summary=summary,
                    metadata=meta,
                )
                meta["delegation_verdict"] = verdict.to_dict()
                if verdict.decision == "approve":
                    approval = await self._approvals.create_approval(
                        source=source,
                        title=title,
                        summary=summary,
                        risk=effective_risk,
                        mode=mode,
                        ttl_seconds=ttl_seconds,
                        target_channel=target_channel,
                        routing_reason="controller_delegated",
                        on_timeout=eff_on_timeout,
                        max_parked_seconds=max_parked_seconds,
                        callback_url=callback_url,
                        action_hash=action_hash,
                        idempotency_key=idempotency_key,
                        metadata=meta,
                        ui_surface=ui_surface,
                        deliver=False,
                        routing_target=f"controller:{approver_name}",
                        delegated_to=approver_name,
                        delegation_verdict=verdict.to_dict(),
                        session_id=session_id,
                        session_title=session_title,
                    )
                    resolved = await self._approvals.resolve_approval(
                        approval["id"],
                        decision="approved",
                        resolved_by=f"controller:{approver_name}",
                        note=verdict.reason,
                    )
                    final = resolved or approval
                    await self._log_event(
                        "approval_delegated",
                        source=source,
                        channel=f"controller:{approver_name}",
                        summary=(
                            f"[approval:{short_handle(str(final['id']))} auto-approved by {approver_name}] "
                            f"{title}: {verdict.reason[:200]}"
                        ),
                        payload={"approval_id": final["id"], "verdict": verdict.to_dict()},
                        caller_type=caller_type,
                        llm=llm,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    return final

                if verdict.decision in ("deny_adjust", "deny_violation"):
                    approval = await self._approvals.create_approval(
                        source=source,
                        title=title,
                        summary=summary,
                        risk=effective_risk,
                        mode=mode,
                        ttl_seconds=ttl_seconds,
                        target_channel=target_channel,
                        routing_reason="controller_delegated",
                        on_timeout=eff_on_timeout,
                        max_parked_seconds=max_parked_seconds,
                        callback_url=callback_url,
                        action_hash=action_hash,
                        idempotency_key=idempotency_key,
                        metadata=meta,
                        ui_surface=ui_surface,
                        deliver=False,
                        routing_target=f"controller:{approver_name}",
                        delegated_to=approver_name,
                        delegation_verdict=verdict.to_dict(),
                        session_id=session_id,
                        session_title=session_title,
                    )
                    resolved = await self._approvals.resolve_approval(
                        approval["id"],
                        decision="denied",
                        resolved_by=f"controller:{approver_name}",
                        note=f"[{verdict.decision}] {verdict.reason}",
                    )
                    final = resolved or approval
                    deny_body = (
                        f"⛔ **{short_handle(str(final['id']))}** denied by `{approver_name}` "
                        f"({verdict.decision})\n{verdict.reason}"
                    )
                    if self._informs is not None:
                        await self._informs.create_inform(
                            title=f"Controller denied {short_handle(str(final['id']))}: {title}",
                            body=deny_body,
                            tier="info",
                            source=f"controller:{approver_name}",
                            session_id=session_id,
                            session_title=session_title,
                        )
                    else:
                        await self._channel.send_message(deny_body, text_mode="styled")
                    await self._log_event(
                        "approval_delegated",
                        source=source,
                        channel=f"controller:{approver_name}",
                        summary=(
                            f"[approval:{short_handle(str(final['id']))} {verdict.decision} by {approver_name}] "
                            f"{title}: {verdict.reason[:200]}"
                        ),
                        payload={"approval_id": final["id"], "verdict": verdict.to_dict()},
                        caller_type=caller_type,
                        llm=llm,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    return final

                if verdict.decision == "escalate_high_risk":
                    effective_risk = "high"

        # Step 2: Interactive Presence & Silent-Hours Resolver
        target, reason = self._presence.resolve_interactive_target_with_reason(
            target_channel=target_channel,
            high_risk=(effective_risk == "high"),
        )
        if target == "parked" and is_system_op:
            # system_ops hard-forbids parking; deliver fail-closed on messenger
            target = "messenger"
            reason = "alert_bypass"

        if target == "parked":
            meta["was_parked"] = True
            approval = await self._approvals.create_approval(
                source=source,
                title=title,
                summary=summary,
                risk=effective_risk,
                mode=mode,
                ttl_seconds=ttl_seconds,
                target_channel=target_channel,
                routing_reason=reason,
                on_timeout=eff_on_timeout,
                max_parked_seconds=max_parked_seconds,
                callback_url=callback_url,
                action_hash=action_hash,
                idempotency_key=idempotency_key,
                metadata=meta,
                ui_surface=ui_surface,
                deliver=False,
                parked=True,
                routing_target="parked",
                delegated_to=delegated_to,
                delegation_verdict=verdict.to_dict() if verdict else None,
                session_id=session_id,
                session_title=session_title,
            )
            await self._log_event(
                "approval_parked",
                source=source,
                channel="parked",
                summary=f"[approval:{short_handle(str(approval['id']))} PARKED] {title} (TTL paused)",
                payload={"approval_id": approval["id"], "risk": effective_risk, "reason": reason},
                caller_type=caller_type,
                llm=llm,
                session_id=session_id,
                session_title=session_title,
            )
            return approval

        deliver_messenger = target in ("messenger", "cc_both")
        approval = await self._approvals.create_approval(
            source=source,
            title=title,
            summary=summary,
            risk=effective_risk,
            mode=mode,
            ttl_seconds=ttl_seconds,
            target_channel=target_channel,
            routing_reason=reason,
            on_timeout=eff_on_timeout,
            max_parked_seconds=max_parked_seconds,
            callback_url=callback_url,
            action_hash=action_hash,
            idempotency_key=idempotency_key,
            metadata=meta,
            ui_surface=ui_surface,
            deliver=deliver_messenger,
            routing_target=target,
            delegated_to=delegated_to,
            delegation_verdict=verdict.to_dict() if verdict else None,
            session_id=session_id,
            session_title=session_title,
        )

        if target in ("desktop", "cc_both"):
            g_title, g_body = format_for_desktop(
                title=f"{short_handle(str(approval['id']))} — {title}",
                body=summary,
                source=source,
                kind="approval",
                high_risk=effective_risk == "high",
            )
            desktop_notif_id = await send_desktop_notification_compat(
                self._desktop,
                title=g_title,
                body=g_body,
                critical=True,
                app_icon=resolve_desktop_icon(
                    title=title, kind="approval", high_risk=effective_risk == "high"
                ),
                actions=[
                    (f"approve:{approval['id']}", "Approve"),
                    (f"deny:{approval['id']}", "Deny"),
                    (f"details:{approval['id']}", "Details…"),
                ],
                request_id=str(approval["id"]),
                kind="approval",
                dialog={
                    "kind": "approval",
                    "request_id": str(approval["id"]),
                    "title": title,
                    "summary": summary,
                    "source": source,
                    "risk": effective_risk,
                },
            )
            if desktop_notif_id is not None and self._db is not None:
                await self._approvals.set_desktop_notification_id(approval["id"], desktop_notif_id)
                approval["desktop_notification_id"] = desktop_notif_id
            elif target == "desktop" and not deliver_messenger:
                # Desktop bridge failed mid-flight: fall back to messenger cleanly
                await self._approvals.deliver_to_channel(approval)
                approval["routing_target"] = "messenger"
                if self._db is not None:
                    await self._db.pool.execute(
                        "UPDATE principal_approvals SET routing_target = 'messenger' WHERE id = $1",
                        approval["id"],
                    )

        return approval

    async def route_ask(
        self,
        *,
        source: str,
        question: str,
        options: list[str] | None = None,
        allow_multiple: bool = False,
        free_text: bool = False,
        default_option: str | None = None,
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int | None = None,
        target_channel: TargetChannel = "auto",
        on_timeout: OnTimeoutPolicy = "park",
        max_parked_seconds: int | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Route a structured `ask` through optional controller delegation, parking, desktop, or messenger."""
        if idempotency_key and self._db is not None:
            existing_ask = await self._db.pool.fetchrow(
                "SELECT * FROM principal_asks WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing_ask is not None:
                out_existing = _row_to_dict(existing_ask)
                out_existing.setdefault("async_follow_up", out_existing.get("status") == "parked")
                return out_existing

        clean_options = [o.strip() for o in (options or []) if o.strip()]
        meta = dict(metadata or {})
        ttl = (
            ttl_seconds
            if ttl_seconds is not None
            else self._cfg.routing.default_approval_ttl_seconds
        )
        delegated_to: str | None = None
        verdict: ControllerVerdict | None = None

        approver_name = self.resolve_session_approver(source=source, metadata=meta)
        if approver_name is not None:
            delegated_to = approver_name
            verdict = await self.delegate_to_controller(
                approver_name,
                kind="ask",
                source=source,
                title=question[:120],
                summary=question,
                options=clean_options,
                metadata=meta,
            )
            meta["delegation_verdict"] = verdict.to_public_dict()
            if verdict.decision == "approve" and verdict.cited_rule and verdict.answer:
                ask_id = new_ask_id()
                if self._db is not None:
                    await self._db.pool.execute(
                        """
                        INSERT INTO principal_asks (
                            id, kind, source, question, options, allow_multiple, default_option,
                            status, selected_options, answer, resolved_by, channel,
                            idempotency_key, metadata, ui_surface, delegated_to, delegation_verdict,
                            target_channel, routing_target, routing_reason,
                            on_timeout, max_parked_seconds,
                            session_id, session_title, expires_at, resolved_at
                        )
                        VALUES (
                            $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                            'answered', $7::jsonb, $8, $9, $10,
                            $11, $12::jsonb, $13::jsonb, $14, $15::jsonb,
                            $16, $17, 'controller_delegated',
                            $18, $19,
                            $20, $21, now(), now()
                        )
                        ON CONFLICT (idempotency_key) DO NOTHING
                        """,
                        ask_id,
                        source,
                        question,
                        clean_options,
                        allow_multiple,
                        default_option,
                        [verdict.answer],
                        verdict.answer,
                        f"controller:{approver_name}",
                        f"controller:{approver_name}",
                        idempotency_key,
                        meta,
                        ui_surface,
                        approver_name,
                        verdict.to_public_dict(),
                        target_channel,
                        f"controller:{approver_name}",
                        on_timeout,
                        max_parked_seconds,
                        session_id,
                        session_title,
                    )
                await self._log_event(
                    "ask_delegated",
                    source=source,
                    channel=f"controller:{approver_name}",
                    summary=(
                        f"[ask:{short_handle(ask_id)} answered by {approver_name} ({verdict.cited_rule})] "
                        f"{question[:160]} -> {verdict.answer[:160]}"
                    ),
                    payload={"ask_id": ask_id, "verdict": verdict.to_dict()},
                    caller_type=caller_type,
                    llm=llm,
                    session_id=session_id,
                    session_title=session_title,
                )
                return {
                    "id": ask_id,
                    "kind": "ask",
                    "status": "answered",
                    "question": question,
                    "options": clean_options,
                    "selected_options": [verdict.answer],
                    "answer": verdict.answer,
                    "cited_rule": verdict.cited_rule,
                    "resolved_by": f"controller:{approver_name}",
                    "target_channel": target_channel,
                    "routing_target": f"controller:{approver_name}",
                    "routing_reason": "controller_delegated",
                    "async_follow_up": False,
                }

        target, reason = self._presence.resolve_interactive_target_with_reason(
            target_channel=target_channel,
            high_risk=False,
        )
        if target == "parked":
            ask_id = new_ask_id()
            meta["was_parked"] = True
            if self._asks is not None:
                item = await self._asks.create_ask(
                    ask_id=ask_id,
                    source=source,
                    question=question,
                    options=clean_options,
                    allow_multiple=allow_multiple,
                    free_text=free_text or not clean_options,
                    default_option=default_option,
                    ttl_seconds=ttl,
                    target_channel=target_channel,
                    routing_target="parked",
                    routing_reason=reason,
                    on_timeout=on_timeout,
                    max_parked_seconds=max_parked_seconds,
                    idempotency_key=idempotency_key,
                    metadata=meta,
                    ui_surface=ui_surface,
                    deliver=False,
                    parked=True,
                    delegated_to=delegated_to,
                    delegation_verdict=verdict.to_dict() if verdict else None,
                    session_id=session_id,
                    session_title=session_title,
                )
            else:
                item = {
                    "id": ask_id,
                    "kind": "ask",
                    "source": source,
                    "question": question,
                    "options": clean_options,
                    "status": "parked",
                    "ttl_remaining_seconds": float(ttl),
                    "target_channel": target_channel,
                    "routing_target": "parked",
                    "routing_reason": reason,
                    "on_timeout": on_timeout,
                    "max_parked_seconds": max_parked_seconds,
                    "session_id": session_id,
                    "session_title": session_title,
                }
            item["async_follow_up"] = True
            await self._log_event(
                "ask_parked",
                source=source,
                channel="parked",
                summary=f"[ask:{short_handle(ask_id)} PARKED] {question[:200]} (async follow_up)",
                payload={"ask_id": ask_id, "options": clean_options, "reason": reason},
                caller_type=caller_type,
                llm=llm,
                session_id=session_id,
                session_title=session_title,
            )
            return item

        # Interactive delivery: desktop-first when desktop active (with messenger fallback on offline/dismiss)
        if target in ("desktop", "cc_both") and self._asks is not None:
            ask_id = new_ask_id()
            actions: list[tuple[str, str]] = []
            # GNOME Shell 51.1 caps action buttons at MAX_NOTIFICATION_BUTTONS = 3
            if len(clean_options) == 2 and not allow_multiple and not free_text:
                for idx, opt in enumerate(clean_options):
                    actions.append((f"pick:{ask_id}:{idx}", opt[:32]))
                actions.append((f"answer:{ask_id}", "Answer on Desktop"))
            else:
                actions.append((f"answer:{ask_id}", "Answer on Desktop"))
                actions.append((f"park:{ask_id}", "Park"))
            dialog_spec: dict[str, Any] = {
                "kind": "ask",
                "request_id": ask_id,
                "title": question[:120],
                "question": question,
                "source": source,
                "options": clean_options,
                "allow_multiple": allow_multiple,
                "free_text": free_text,
                "default_option": default_option,
            }
            if isinstance(meta.get("questions"), list):
                dialog_spec["questions"] = meta["questions"]
            g_title, g_body = format_for_desktop(
                title=f"{short_handle(ask_id)} — {source}",
                body=question,
                source=source,
                kind="ask",
            )
            desktop_nid = await send_desktop_notification_compat(
                self._desktop,
                title=g_title,
                body=g_body,
                critical=True,
                app_icon=resolve_desktop_icon(title=question, kind="ask"),
                actions=actions,
                request_id=ask_id,
                kind="ask",
                options=clean_options,
                dialog=dialog_spec,
            )
            if desktop_nid is not None:
                out = await self._asks.create_ask(
                    ask_id=ask_id,
                    source=source,
                    question=question,
                    options=clean_options,
                    allow_multiple=allow_multiple,
                    free_text=free_text or not clean_options,
                    default_option=default_option,
                    ttl_seconds=ttl,
                    target_channel=target_channel,
                    routing_target=target,
                    routing_reason=reason,
                    on_timeout=on_timeout,
                    max_parked_seconds=max_parked_seconds,
                    idempotency_key=idempotency_key,
                    metadata=meta,
                    ui_surface=ui_surface,
                    deliver=(target == "cc_both"),
                    desktop_notification_id=desktop_nid,
                    delegated_to=delegated_to,
                    delegation_verdict=verdict.to_dict() if verdict else None,
                    session_id=session_id,
                    session_title=session_title,
                )
                out["kind"] = "ask"
                out["routing_target"] = target
                out["routing_reason"] = reason
                out["async_follow_up"] = mode == "async"
                if mode == "wait":
                    final = await self._asks.wait_for_resolution(
                        ask_id, timeout_seconds=float(ttl) + 2.0
                    )
                    final["kind"] = "ask"
                    final["async_follow_up"] = final.get("status") == "parked"
                    return final
                return out
            # Desktop bridge offline: fall back to messenger
            target = "messenger"

        # Messenger delivery via AskService (native poll if >=2 options and not free_text, else text)
        if self._asks is not None:
            ask = await self._asks.create_ask(
                source=source,
                question=question,
                options=clean_options,
                allow_multiple=allow_multiple,
                free_text=free_text or len(clean_options) < 2,
                default_option=default_option,
                ttl_seconds=ttl,
                target_channel=target_channel,
                routing_target=target,
                routing_reason=reason,
                on_timeout=on_timeout,
                max_parked_seconds=max_parked_seconds,
                idempotency_key=idempotency_key,
                metadata={**meta, "mode": mode},
                ui_surface=ui_surface,
                deliver=True,
                delegated_to=delegated_to,
                delegation_verdict=verdict.to_dict() if verdict else None,
                session_id=session_id,
                session_title=session_title,
            )
            ask["kind"] = "ask"
            ask["routing_target"] = target
            ask["routing_reason"] = reason
            ask["async_follow_up"] = mode == "async"
            if mode == "wait":
                final = await self._asks.wait_for_resolution(
                    str(ask["id"]), timeout_seconds=float(ttl) + 2.0
                )
                final["kind"] = "ask"
                final["async_follow_up"] = final.get("status") == "parked"
                return final
            return ask

        # Fallback when AskService is not attached (no-DB unit test harnesses)
        ask_id = new_ask_id()
        prompt_text = f"❓ **{short_handle(ask_id)}** ({source})\n\n{question}"
        send_res = await self._channel.send_message(prompt_text, text_mode="styled")
        if (
            send_res.sent_ts is not None
            and self._db is not None
            and hasattr(self._db, "save_message_ref")
        ):
            try:
                await self._db.save_message_ref(
                    channel="messenger",
                    external_id=str(send_res.sent_ts),
                    target_kind="ask",
                    target_id=ask_id,
                    is_primary=True,
                )
            except Exception:
                log.debug("Could not record fallback ask message ref for %s", ask_id, exc_info=True)
        return {
            "id": ask_id,
            "kind": "ask",
            "source": source,
            "question": question,
            "status": "pending",
            "sent_ts": send_res.sent_ts,
            "target_channel": target_channel,
            "routing_target": target,
            "routing_reason": reason,
            "on_timeout": on_timeout,
            "max_parked_seconds": max_parked_seconds,
            "session_id": session_id,
            "session_title": session_title,
            "async_follow_up": True,
        }

    async def park_pending(
        self,
        *,
        reason: str = "manual",
        request_id: str | None = None,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Pause active pending approvals & asks (or a single request_id) into PARKED state."""
        parked_approvals = await self._approvals.park_pending(
            reason=reason, request_id=request_id, note=note
        )
        parked_asks: list[dict[str, Any]] = []
        if self._asks is not None and hasattr(self._asks, "park_pending"):
            parked_asks = await self._asks.park_pending(request_id=request_id)
        for item in (*parked_approvals, *parked_asks):
            item_id = str(item.get("id") or "")
            if item_id:
                await self._desktop.close_request(item_id)
        scope = f"request={request_id}, reason={reason}" if request_id else f"reason={reason}"
        await self._log_event(
            "park",
            source="router",
            channel="parked",
            summary=(
                f"Parked {len(parked_approvals)} approval(s) and {len(parked_asks)} ask(s) ({scope})"
            ),
        )
        return {
            "ok": True,
            "request_id": request_id,
            "parked_approvals": len(parked_approvals),
            "parked_asks": len(parked_asks),
            "approvals": parked_approvals,
            "asks": parked_asks,
        }

    async def _send_open_requests_summary_card(self, *, reason: str) -> bool:
        """Send a clickable open approvals/asks summary card on messenger after silence lifts."""
        open_aps = (
            await self._approvals.list_open_approvals()
            if hasattr(self._approvals, "list_open_approvals")
            else []
        )
        open_asks = (
            await self._asks.list_open_asks()
            if self._asks is not None and hasattr(self._asks, "list_open_asks")
            else []
        )
        if not open_aps and not open_asks:
            return False
        lines = [
            f"📋 **Open Requests** ({reason}) · {len(open_aps)} approval(s), {len(open_asks)} ask(s)"
        ]
        for ap in open_aps[:5]:
            lines.append(f"• 🟡 `{format_approval_badge(ap)}` {ap.get('title', '')}")
        for ak in open_asks[:5]:
            lines.append(
                f"• ❓ `{short_handle(str(ak.get('id', '')))}` {str(ak.get('question', ''))[:100]}"
            )
        lines.append(f"*UI: http://{self._cfg.host}:{self._cfg.port}/ui*")
        await self._channel.send_message("\n".join(lines), text_mode="styled")
        return True

    async def _handle_auto_flush(self, channel: InteractionChannel, reason: str) -> dict[str, Any]:
        """Auto-flush queued informs when Desktop DND or Messenger silent-hours/DND lifts."""
        flush_res: dict[str, Any] = {
            "flushed": 0,
            "batched": False,
            "channel": channel,
            "reason": reason,
        }
        if self._informs is not None:
            flush_res = await self._informs.deliver_queued(channel, reason=reason)
        if channel == "messenger":
            try:
                await self._send_open_requests_summary_card(reason=reason)
            except Exception:
                log.debug("Failed to send open requests summary card on flush", exc_info=True)
        return flush_res

    async def unpark_all(self, *, trigger: str = "manual") -> dict[str, Any]:
        """Resume PARKED approvals & asks with paused TTLs and flush queued informs."""
        target = self._presence.resolve_interactive_target(high_risk=False)
        resumed_approvals = await self._approvals.unpark_all(routing_target=target)
        resumed_asks: list[dict[str, Any]] = []
        if self._asks is not None and hasattr(self._asks, "unpark_all"):
            resumed_asks = await self._asks.unpark_all(routing_target=target)

        flushed_informs = 0
        if self._informs is not None:
            flush_channel: InteractionChannel = (
                "desktop"
                if (target in ("desktop", "cc_both") and trigger != "signal:/unpark")
                else "messenger"
            )
            flush_res = await self._informs.deliver_queued(flush_channel, reason=trigger)
            flushed_informs = int(flush_res.get("flushed", 0))

        for ap in resumed_approvals:
            ap_risk = str(ap.get("risk") or "normal")
            ap_title = str(ap.get("title") or ap["id"])
            ap_summary = str(ap.get("summary") or "")
            ap_source = str(ap.get("source") or "approval")
            if target in ("messenger", "cc_both") or trigger == "signal:/unpark":
                await self._approvals.deliver_to_channel(ap)
            if target in ("desktop", "cc_both"):
                g_title, g_body = format_for_desktop(
                    title=f"{short_handle(str(ap['id']))} — {ap_title}",
                    body=ap_summary,
                    source=ap_source,
                    kind="approval",
                    high_risk=ap_risk == "high",
                )
                nid = await send_desktop_notification_compat(
                    self._desktop,
                    title=g_title,
                    body=g_body,
                    critical=True,
                    app_icon=resolve_desktop_icon(
                        title=ap_title, kind="approval", high_risk=ap_risk == "high"
                    ),
                    actions=[
                        (f"approve:{ap['id']}", "Approve"),
                        (f"deny:{ap['id']}", "Deny"),
                        (f"details:{ap['id']}", "Details…"),
                    ],
                    request_id=str(ap["id"]),
                    kind="approval",
                    dialog={
                        "kind": "approval",
                        "request_id": str(ap["id"]),
                        "title": ap_title,
                        "summary": ap_summary,
                        "source": ap_source,
                        "risk": ap_risk,
                    },
                )
                if nid is not None:
                    await self._approvals.set_desktop_notification_id(ap["id"], nid)

        for ak in resumed_asks:
            opts = list(ak.get("options") or [])
            raw_ak_meta = ak.get("metadata")
            ak_meta: dict[str, Any] = raw_ak_meta if isinstance(raw_ak_meta, dict) else {}
            if target in ("desktop", "cc_both"):
                actions: list[tuple[str, str]] = []
                if len(opts) == 2 and not ak.get("allow_multiple"):
                    for idx, opt in enumerate(opts):
                        actions.append((f"pick:{ak['id']}:{idx}", str(opt)[:32]))
                    actions.append((f"answer:{ak['id']}", "Answer on Desktop"))
                else:
                    actions.append((f"answer:{ak['id']}", "Answer on Desktop"))
                    actions.append((f"park:{ak['id']}", "Park"))
                dialog_spec: dict[str, Any] = {
                    "kind": "ask",
                    "request_id": str(ak["id"]),
                    "title": str(ak["question"])[:120],
                    "question": str(ak["question"]),
                    "source": str(ak.get("source") or "ask"),
                    "options": opts,
                    "allow_multiple": bool(ak.get("allow_multiple")),
                    "free_text": not opts,
                    "default_option": ak.get("default_option"),
                }
                if isinstance(ak_meta.get("questions"), list):
                    dialog_spec["questions"] = ak_meta["questions"]
                g_title, g_body = format_for_desktop(
                    title=f"{short_handle(str(ak['id']))} — {ak.get('source', 'ask')}",
                    body=str(ak["question"]),
                    source=str(ak.get("source") or "ask"),
                    kind="ask",
                )
                nid = await send_desktop_notification_compat(
                    self._desktop,
                    title=g_title,
                    body=g_body,
                    critical=True,
                    app_icon=resolve_desktop_icon(title=str(ak["question"]), kind="ask"),
                    actions=actions,
                    request_id=str(ak["id"]),
                    kind="ask",
                    options=opts,
                    dialog=dialog_spec,
                )
                if nid is not None and self._asks is not None:
                    await self._asks.set_desktop_notification_id(str(ak["id"]), nid)
            if target in ("messenger", "cc_both") or trigger == "signal:/unpark":
                if len(opts) >= 2 and self._asks is not None:
                    sent = await self._channel.send_poll(
                        str(ak["question"]),
                        opts,
                        allow_multiple=bool(ak.get("allow_multiple")),
                    )
                    if sent.sent_ts is not None:
                        await self._asks.record_messenger_sent_ts(str(ak["id"]), sent.sent_ts)
                else:
                    sent = await self._channel.send_message(
                        f"❓ **{short_handle(str(ak['id']))}** ({ak.get('source', 'ask')})\n\n{ak['question']}",
                        text_mode="styled",
                    )
                    if sent.sent_ts is not None and self._asks is not None:
                        await self._asks.record_messenger_sent_ts(str(ak["id"]), sent.sent_ts)

        total_parked = len(resumed_approvals) + len(resumed_asks)
        if total_parked > 0 or flushed_informs > 0:
            await self._log_event(
                "unpark",
                source="router",
                channel=target,
                summary=(
                    f"Unparked {len(resumed_approvals)} approval(s), {len(resumed_asks)} ask(s), "
                    f"flushed {flushed_informs} inform(s) (trigger={trigger})"
                ),
            )
        return {
            "ok": True,
            "trigger": trigger,
            "resumed_approvals": len(resumed_approvals),
            "resumed_asks": len(resumed_asks),
            "flushed_informs": flushed_informs,
        }

    async def _handle_presence_return(self, reason: str) -> None:
        await self.unpark_all(trigger=reason)

    async def request_system_op(
        self,
        *,
        action: Literal["restart", "upgrade"],
        target: str | None = None,
        source: str = "signal:/system",
        caller_type: str | None = None,
        llm: str | None = None,
    ) -> tuple[int, dict[str, Any]]:
        """Run host preflight on mypai-desktop-bridge and create a mandatory HIGH-RISK approval."""
        return await _request_system_op(
            desktop=self._desktop,
            config=self._cfg,
            route_approval_fn=self.route_approval,
            action=action,
            target=target,
            source=source,
            caller_type=caller_type,
            llm=llm,
        )

    async def _dispatch_system_op_if_present(self, approval: dict[str, Any]) -> None:
        await _dispatch_system_op(
            desktop=self._desktop,
            channel=self._channel,
            log_event_fn=self._log_event,
            dispatched_ids=self._dispatched_system_ops,
            approval=approval,
        )
