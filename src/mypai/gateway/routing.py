"""Unified principal routing engine: inform/ask/approval routing, DecisionEngine & urgency dispatch."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, cast

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import (
    DecisionOriginType,
    DecisionRiskLevel,
    GatewayConfig,
)
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.decisions import (
    DecisionEngine,
    DecisionEvaluation,
    DecisionRequest,
    DecisionVerdict,
    derive_presence_state,
)
from mypai.gateway.delivery import (
    close_desktop_for_entity,
    deliver_with_desktop_fallback,
    should_fallback_to_messenger,
)
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.formatting import format_for_desktop, resolve_desktop_icon
from mypai.gateway.ids import new_ask_id, short_handle
from mypai.gateway.informs import InformService
from mypai.gateway.mesh_client import OmpMeshPusher, parse_caller_pid
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.schemas import (
    AttentionUrgency,
    TargetChannel,
    resolve_approval_urgency,
    resolve_ask_urgency,
)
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
    "DecisionEngine",
    "DecisionEvaluation",
    "DecisionRequest",
    "DecisionVerdict",
    "DesktopBridgeClient",
    "PrincipalRoutingEngine",
]

_VALID_ORIGIN_TYPES: frozenset[str] = frozenset(
    {"session", "terminal_escalate", "mcp", "workflow", "board"}
)


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "resolved_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


def _infer_decision_origin(
    *,
    source: str,
    metadata: dict[str, Any],
    origin_type: DecisionOriginType | None = None,
    caller_type: str | None = None,
) -> DecisionOriginType:
    if origin_type is not None:
        return origin_type
    raw_meta_origin = str(metadata.get("origin_type") or "").strip().lower()
    if raw_meta_origin in _VALID_ORIGIN_TYPES:
        return cast(DecisionOriginType, raw_meta_origin)
    if metadata.get("terminal_escalate") is True:
        return "terminal_escalate"
    src_low = source.strip().lower()
    if src_low.startswith("session:") or metadata.get("session"):
        return "session"
    if caller_type == "workflow" or src_low.startswith(("workflow:", "dagu:")):
        return "workflow"
    if src_low.startswith("board"):
        return "board"
    return "mcp"


def _normalize_decision_source(source: str, metadata: dict[str, Any]) -> str:
    clean_src = source.strip()
    if clean_src.startswith("session:"):
        return clean_src
    sess_name = str(metadata.get("session") or "").strip()
    if sess_name:
        return f"session:{sess_name}"
    return clean_src or "api"


def _resolve_decision_risk(
    risk: Literal["normal", "high"],
    metadata: dict[str, Any],
) -> DecisionRiskLevel:
    if risk == "high":
        return "high"
    raw_meta_risk = str(metadata.get("risk_level") or "").strip().lower()
    if raw_meta_risk == "high":
        return "high"
    if raw_meta_risk == "low":
        return "low"
    return "normal"


class PrincipalRoutingEngine:
    """Unified router coordinating presence, urgency policy, DecisionEngine, and system ops."""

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
        decision_engine: DecisionEngine | None = None,
        tool_runner: Any = None,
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
        self._decisions = decision_engine or DecisionEngine(
            config,
            db=db,
            tool_runner=tool_runner,
        )
        self._desktop = desktop_bridge or DesktopBridgeClient(config.presence.desktop_bridge_socket)
        self._mesh_pusher = mesh_pusher or OmpMeshPusher(config.omp_daemon_dir)
        self._dispatched_system_ops: set[str] = set()
        if hasattr(self._presence, "set_attention_policy"):
            self._presence.set_attention_policy(config.attention)
        if hasattr(self._approvals, "set_on_resolved"):
            self._approvals.set_on_resolved(self._on_item_resolved)
        if self._asks is not None and hasattr(self._asks, "set_on_resolved"):
            self._asks.set_on_resolved(self._on_item_resolved)

    async def _close_desktop_for_item(self, kind: str, item: dict[str, Any]) -> None:
        raw_nid = item.get("desktop_notification_id")
        await close_desktop_for_entity(
            self._desktop,
            self._db,
            kind=kind,
            entity_id=str(item.get("id") or ""),
            desktop_notification_id=int(raw_nid) if isinstance(raw_nid, int) else None,
        )

    async def _on_item_resolved(self, item: dict[str, Any]) -> None:
        req_id = str(item.get("id") or "").strip()
        kind = "ask" if req_id.startswith("AK-") or "question" in item else "approval"
        await self._close_desktop_for_item(kind, item)

        # Unified atomic system_op dispatch for every approval resolution path
        status = str(item.get("status") or "")
        if status == "approved":
            await self._dispatch_system_op_if_present(item)

        raw_meta = item.get("metadata")
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        if meta.get("async_follow_up") is True and status in (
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
                        f'[Async ask answer for {req_id}: "{item.get("question", "")}"] '
                        f"Principal answered: {ans_text}"
                    )
                else:
                    msg = (
                        f'[Async ask expired for {req_id}: "{item.get("question", "")}"] '
                        f"Status: {status}"
                    )
            else:
                note_raw = str(item.get("note") or "").strip()
                note_suffix = f" (note: {note_raw})" if note_raw else ""
                msg = (
                    f'[Async approval decision for {req_id}: "{item.get("title", "")}"] '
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
                        "Could not deliver async resolution follow_up to %s",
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
                            "Could not push async resolution to pid:%s",
                            caller_pid,
                            exc_info=True,
                        )

    async def handle_desktop_dismissed(
        self, *, request_id: str, kind: str = "approval"
    ) -> dict[str, Any]:
        """Fall back to messenger when the user dismisses a desktop approval/ask without answering."""
        if kind == "inform":
            return {"ok": True, "fallback": "noop", "request_id": request_id}

        if kind == "approval":
            approval = await self._approvals.get_approval(request_id)
            if (
                approval is not None
                and approval.get("status") == "pending"
                and approval.get("sent_ts") is None
            ):
                eff_urgency = str(approval.get("urgency") or "normal")
                is_urgent = eff_urgency == "urgent" or approval.get("risk") == "high"
                if (
                    not is_urgent and self._presence.routing_mode == "desktop"
                ) or not should_fallback_to_messenger(
                    self._presence, self._cfg, is_urgent=is_urgent
                ):
                    return {"ok": True, "fallback": "attention_queue", "request_id": request_id}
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
                is_urgent = str(ask.get("urgency") or "normal") == "urgent"
                if (
                    not is_urgent and self._presence.routing_mode == "desktop"
                ) or not should_fallback_to_messenger(
                    self._presence, self._cfg, is_urgent=is_urgent
                ):
                    return {"ok": True, "fallback": "attention_queue", "request_id": request_id}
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

    @property
    def decision_engine(self) -> DecisionEngine:
        return self._decisions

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
        urgency: AttentionUrgency | None = None,
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int | None = None,
        target_channel: TargetChannel = "auto",
        callback_url: str | None = None,
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        tool_call_id: str | None = None,
        parent_tool_call_id: str | None = None,
        plan_file_path: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        origin_type: DecisionOriginType | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Route an approval through DecisionEngine (with hard HIGH-RISK floor) and urgency matrix."""
        effective_risk: Literal["normal", "high"] = risk
        meta = dict(metadata or {})

        # Step 1: Unified DecisionEngine policy evaluation
        eff_origin = _infer_decision_origin(
            source=source,
            metadata=meta,
            origin_type=origin_type,
            caller_type=caller_type,
        )
        decision_risk = _resolve_decision_risk(effective_risk, meta)
        decision_req = DecisionRequest(
            kind="approval",
            source=_normalize_decision_source(source, meta),
            origin_type=eff_origin,
            risk_level=decision_risk,
            presence_state=derive_presence_state(self._presence),
            title=title,
            summary=summary,
            context_artifacts={"metadata": meta} if meta else {},
        )
        evaluation = await self._decisions.evaluate(decision_req)
        verdict = evaluation.verdict
        delegated_to = evaluation.judge_name
        verdict_dict = verdict.to_public_dict() if verdict is not None else None

        if verdict is not None and verdict_dict is not None:
            meta["delegation_verdict"] = verdict_dict
            if evaluation.policy_mode == "advisory":
                meta["decision_advisory"] = verdict_dict

            if (
                evaluation.auto_resolved
                and delegated_to
                and effective_risk != "high"
                and decision_risk != "high"
            ):
                eff_urgency = resolve_approval_urgency(effective_risk, urgency)
                if verdict.decision == "approve":
                    approval = await self._approvals.create_approval(
                        source=source,
                        title=title,
                        summary=summary,
                        risk=effective_risk,
                        urgency=eff_urgency,
                        mode=mode,
                        ttl_seconds=ttl_seconds,
                        target_channel=target_channel,
                        routing_reason="decision_delegated",
                        callback_url=callback_url,
                        action_hash=action_hash,
                        idempotency_key=idempotency_key,
                        tool_call_id=tool_call_id,
                        parent_tool_call_id=parent_tool_call_id,
                        plan_file_path=plan_file_path,
                        metadata=meta,
                        ui_surface=ui_surface,
                        deliver=False,
                        routing_target=f"decision:{delegated_to}",
                        delegated_to=delegated_to,
                        delegation_verdict=verdict_dict,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    resolved = await self._approvals.resolve_approval(
                        approval["id"],
                        decision="approved",
                        resolved_by=f"decision:{delegated_to}",
                        note=verdict.reason,
                    )
                    final = resolved or approval
                    await self._log_event(
                        "approval_delegated",
                        source=source,
                        channel=f"decision:{delegated_to}",
                        summary=(
                            f"[approval:{short_handle(str(final['id']))} auto-approved by {delegated_to}] "
                            f"{title}: {verdict.reason[:200]}"
                        ),
                        payload={"approval_id": final["id"], "verdict": verdict_dict},
                        caller_type=caller_type,
                        llm=llm,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    return final

                if verdict.decision in ("revise", "deny"):
                    approval = await self._approvals.create_approval(
                        source=source,
                        title=title,
                        summary=summary,
                        risk=effective_risk,
                        urgency=eff_urgency,
                        mode=mode,
                        ttl_seconds=ttl_seconds,
                        target_channel=target_channel,
                        routing_reason="decision_delegated",
                        callback_url=callback_url,
                        action_hash=action_hash,
                        idempotency_key=idempotency_key,
                        tool_call_id=tool_call_id,
                        parent_tool_call_id=parent_tool_call_id,
                        plan_file_path=plan_file_path,
                        metadata=meta,
                        ui_surface=ui_surface,
                        deliver=False,
                        routing_target=f"decision:{delegated_to}",
                        delegated_to=delegated_to,
                        delegation_verdict=verdict_dict,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    resolved = await self._approvals.resolve_approval(
                        approval["id"],
                        decision="denied",
                        resolved_by=f"decision:{delegated_to}",
                        note=f"[{verdict.decision}] {verdict.reason}",
                    )
                    final = resolved or approval
                    deny_body = (
                        f"⛔ **{short_handle(str(final['id']))}** denied by `{delegated_to}` "
                        f"({verdict.decision})\n{verdict.reason}"
                    )
                    if self._informs is not None:
                        await self._informs.create_inform(
                            title=f"Judge denied {short_handle(str(final['id']))}: {title}",
                            body=deny_body,
                            tier="info",
                            urgency="normal",
                            source=f"decision:{delegated_to}",
                            session_id=session_id,
                            session_title=session_title,
                        )
                    else:
                        await self._channel.send_message(deny_body, text_mode="styled")
                    await self._log_event(
                        "approval_delegated",
                        source=source,
                        channel=f"decision:{delegated_to}",
                        summary=(
                            f"[approval:{short_handle(str(final['id']))} {verdict.decision} by {delegated_to}] "
                            f"{title}: {verdict.reason[:200]}"
                        ),
                        payload={"approval_id": final["id"], "verdict": verdict_dict},
                        caller_type=caller_type,
                        llm=llm,
                        session_id=session_id,
                        session_title=session_title,
                    )
                    return final

            if verdict.decision == "escalate_high_risk":
                effective_risk = "high"

        # Step 2: Urgency x Channel Policy Matrix (risk='high' always enforces urgency='urgent')
        eff_urgency = resolve_approval_urgency(effective_risk, urgency)
        target, reason = self._presence.resolve_interactive_target_with_reason(
            target_channel=target_channel,
            high_risk=(effective_risk == "high"),
            urgency=eff_urgency,
            attention=self._cfg.attention,
        )

        deliver_messenger = target in ("messenger", "cc_both")
        approval = await self._approvals.create_approval(
            source=source,
            title=title,
            summary=summary,
            risk=effective_risk,
            urgency=eff_urgency,
            mode=mode,
            ttl_seconds=ttl_seconds,
            target_channel=target_channel,
            routing_reason=reason,
            callback_url=callback_url,
            action_hash=action_hash,
            idempotency_key=idempotency_key,
            tool_call_id=tool_call_id,
            parent_tool_call_id=parent_tool_call_id,
            plan_file_path=plan_file_path,
            metadata=meta,
            ui_surface=ui_surface,
            deliver=deliver_messenger,
            routing_target=target,
            delegated_to=delegated_to,
            delegation_verdict=verdict_dict,
            session_id=session_id,
            session_title=session_title,
        )

        if target in ("desktop", "cc_both"):
            is_urgent = effective_risk == "high" or eff_urgency == "urgent"
            g_title, g_body = format_for_desktop(
                title=f"{short_handle(str(approval['id']))} — {title}",
                body=summary,
                source=source,
                kind="approval",
                high_risk=is_urgent,
            )
            dialog_payload: dict[str, Any] = {
                "kind": "approval",
                "request_id": str(approval["id"]),
                "title": title,
                "summary": summary,
                "source": source,
                "risk": effective_risk,
                "urgency": eff_urgency,
            }
            if approval.get("tool_call_id"):
                dialog_payload["tool_call_id"] = approval["tool_call_id"]
            if approval.get("parent_tool_call_id"):
                dialog_payload["parent_tool_call_id"] = approval["parent_tool_call_id"]
            if approval.get("plan_file_path"):
                dialog_payload["plan_file_path"] = approval["plan_file_path"]

            async def _send_desktop_approval() -> bool:
                nid = await self._desktop.send_notification(
                    title=g_title,
                    body=g_body,
                    critical=is_urgent,
                    app_icon=resolve_desktop_icon(
                        title=title, kind="approval", high_risk=is_urgent
                    ),
                    actions=[
                        (f"approve:{approval['id']}", "Approve"),
                        (f"deny:{approval['id']}", "Deny"),
                        (f"details:{approval['id']}", "Details…"),
                    ],
                    request_id=str(approval["id"]),
                    kind="approval",
                    dialog=dialog_payload,
                )
                if nid is not None:
                    approval["desktop_notification_id"] = nid
                    if self._db is not None:
                        await self._approvals.set_desktop_notification_id(approval["id"], nid)
                    return True
                return False

            async def _send_messenger_fallback() -> bool:
                if deliver_messenger:
                    return True
                await self._approvals.deliver_to_channel(approval)
                return True

            if not is_urgent and self._presence.routing_mode == "desktop" and target == "desktop":
                d_ok = await _send_desktop_approval()
                final_target = "desktop" if d_ok else "attention_queue"
            else:
                final_target, _d_ok, _m_ok = await deliver_with_desktop_fallback(
                    routing_target=target,
                    presence=self._presence,
                    config=self._cfg,
                    is_urgent=is_urgent,
                    send_desktop=_send_desktop_approval,
                    send_messenger=_send_messenger_fallback,
                )
            if final_target != target:
                approval["routing_target"] = final_target
                if self._db is not None:
                    await self._db.pool.execute(
                        "UPDATE principal_approvals SET routing_target = $2 WHERE id = $1",
                        approval["id"],
                        final_target,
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
        urgency: AttentionUrgency = "normal",
        mode: Literal["wait", "async"] = "wait",
        ttl_seconds: int | None = None,
        target_channel: TargetChannel = "auto",
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        origin_type: DecisionOriginType | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Route a structured `ask` through DecisionEngine and the Urgency x Channel matrix."""
        if idempotency_key and self._db is not None:
            existing_ask = await self._db.pool.fetchrow(
                "SELECT * FROM principal_asks WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing_ask is not None:
                out_existing = _row_to_dict(existing_ask)
                out_existing.setdefault("async_follow_up", mode == "async")
                return out_existing

        clean_options = [o.strip() for o in (options or []) if o.strip()]
        meta = dict(metadata or {})
        eff_urgency = resolve_ask_urgency(urgency)
        ttl = (
            ttl_seconds
            if ttl_seconds is not None
            else self._cfg.routing.default_approval_ttl_seconds
        )

        eff_origin = _infer_decision_origin(
            source=source,
            metadata=meta,
            origin_type=origin_type,
            caller_type=caller_type,
        )
        decision_req = DecisionRequest(
            kind="ask",
            source=_normalize_decision_source(source, meta),
            origin_type=eff_origin,
            risk_level=_resolve_decision_risk("normal", meta),
            presence_state=derive_presence_state(self._presence),
            title=question[:120],
            summary=question,
            options=clean_options,
            context_artifacts={"metadata": meta} if meta else {},
        )
        evaluation = await self._decisions.evaluate(decision_req)
        verdict = evaluation.verdict
        delegated_to = evaluation.judge_name
        verdict_dict = verdict.to_public_dict() if verdict is not None else None

        if verdict is not None and verdict_dict is not None:
            meta["delegation_verdict"] = verdict_dict
            if evaluation.policy_mode == "advisory":
                meta["decision_advisory"] = verdict_dict

            if (
                evaluation.auto_resolved
                and delegated_to
                and verdict.decision == "approve"
                and verdict.cited_rule
                and verdict.answer
            ):
                ask_id = new_ask_id()
                if self._db is not None:
                    await self._db.pool.execute(
                        """
                        INSERT INTO principal_asks (
                            id, kind, source, question, options, allow_multiple, default_option,
                            urgency, status, selected_options, answer, resolved_by, channel,
                            idempotency_key, metadata, ui_surface, delegated_to, delegation_verdict,
                            target_channel, routing_target, routing_reason,
                            session_id, session_title, expires_at, resolved_at
                        )
                        VALUES (
                            $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                            $7, 'answered', $8::jsonb, $9, $10, $11,
                            $12, $13::jsonb, $14::jsonb, $15, $16::jsonb,
                            $17, $18, 'decision_delegated',
                            $19, $20, now(), now()
                        )
                        ON CONFLICT (idempotency_key) DO NOTHING
                        """,
                        ask_id,
                        source,
                        question,
                        clean_options,
                        allow_multiple,
                        default_option,
                        eff_urgency,
                        [verdict.answer],
                        verdict.answer,
                        f"decision:{delegated_to}",
                        f"decision:{delegated_to}",
                        idempotency_key,
                        meta,
                        ui_surface,
                        delegated_to,
                        verdict_dict,
                        target_channel,
                        f"decision:{delegated_to}",
                        session_id,
                        session_title,
                    )
                await self._log_event(
                    "ask_delegated",
                    source=source,
                    channel=f"decision:{delegated_to}",
                    summary=(
                        f"[ask:{short_handle(ask_id)} answered by {delegated_to} ({verdict.cited_rule})] "
                        f"{question[:160]} -> {verdict.answer[:160]}"
                    ),
                    payload={"ask_id": ask_id, "verdict": verdict_dict},
                    caller_type=caller_type,
                    llm=llm,
                    session_id=session_id,
                    session_title=session_title,
                )
                return {
                    "id": ask_id,
                    "kind": "ask",
                    "status": "answered",
                    "urgency": eff_urgency,
                    "question": question,
                    "options": clean_options,
                    "selected_options": [verdict.answer],
                    "answer": verdict.answer,
                    "cited_rule": verdict.cited_rule,
                    "resolved_by": f"decision:{delegated_to}",
                    "target_channel": target_channel,
                    "routing_target": f"decision:{delegated_to}",
                    "routing_reason": "decision_delegated",
                    "async_follow_up": False,
                }

        escalated_high_risk = verdict is not None and verdict.decision == "escalate_high_risk"
        if escalated_high_risk:
            eff_urgency = "urgent"

        target, reason = self._presence.resolve_interactive_target_with_reason(
            target_channel=target_channel,
            high_risk=escalated_high_risk,
            urgency=eff_urgency,
            attention=self._cfg.attention,
        )

        # Quiet Attention Queue only (status='pending', single TTL, zero interruption)
        if target == "attention_queue":
            ask_id = new_ask_id()
            if self._asks is not None:
                item = await self._asks.create_ask(
                    ask_id=ask_id,
                    source=source,
                    question=question,
                    options=clean_options,
                    allow_multiple=allow_multiple,
                    free_text=free_text or not clean_options,
                    default_option=default_option,
                    urgency=eff_urgency,
                    ttl_seconds=ttl,
                    target_channel=target_channel,
                    routing_target="attention_queue",
                    routing_reason=reason,
                    idempotency_key=idempotency_key,
                    metadata={**meta, "mode": mode},
                    ui_surface=ui_surface,
                    deliver=False,
                    delegated_to=delegated_to,
                    delegation_verdict=verdict_dict,
                    session_id=session_id,
                    session_title=session_title,
                )
                item["kind"] = "ask"
                item["async_follow_up"] = mode == "async"
                if mode == "wait":
                    final = await self._asks.wait_for_resolution(
                        str(item["id"]), timeout_seconds=float(ttl) + 2.0
                    )
                    final["kind"] = "ask"
                    final["async_follow_up"] = False
                    return final
                return item

            return {
                "id": ask_id,
                "kind": "ask",
                "source": source,
                "question": question,
                "options": clean_options,
                "urgency": eff_urgency,
                "status": "pending",
                "target_channel": target_channel,
                "routing_target": "attention_queue",
                "routing_reason": reason,
                "session_id": session_id,
                "session_title": session_title,
                "async_follow_up": mode == "async",
            }

        # Interactive delivery: desktop-first when desktop active (with messenger fallback on offline)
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
            dialog_spec: dict[str, Any] = {
                "kind": "ask",
                "request_id": ask_id,
                "title": question[:120],
                "question": question,
                "source": source,
                "urgency": eff_urgency,
                "options": clean_options,
                "allow_multiple": allow_multiple,
                "free_text": free_text,
                "default_option": default_option,
            }
            if isinstance(meta.get("questions"), list):
                dialog_spec["questions"] = meta["questions"]
            is_urgent = eff_urgency == "urgent"
            g_title, g_body = format_for_desktop(
                title=f"{short_handle(ask_id)} — {source}",
                body=question,
                source=source,
                kind="ask",
                high_risk=is_urgent,
            )
            desktop_nid_holder: list[int | None] = [None]

            async def _send_desktop_ask() -> bool:
                nid = await self._desktop.send_notification(
                    title=g_title,
                    body=g_body,
                    critical=is_urgent,
                    app_icon=resolve_desktop_icon(title=question, kind="ask", high_risk=is_urgent),
                    actions=actions,
                    request_id=ask_id,
                    kind="ask",
                    options=clean_options,
                    dialog=dialog_spec,
                )
                desktop_nid_holder[0] = nid
                return nid is not None

            async def _noop_messenger() -> bool:
                return True

            if not is_urgent and self._presence.routing_mode == "desktop" and target == "desktop":
                desktop_ok = await _send_desktop_ask()
                final_target = "desktop" if desktop_ok else "attention_queue"
            else:
                final_target, desktop_ok, _m_ok = await deliver_with_desktop_fallback(
                    routing_target=target,
                    presence=self._presence,
                    config=self._cfg,
                    is_urgent=is_urgent,
                    send_desktop=_send_desktop_ask,
                    send_messenger=_noop_messenger,
                )
            if desktop_ok:
                out = await self._asks.create_ask(
                    ask_id=ask_id,
                    source=source,
                    question=question,
                    options=clean_options,
                    allow_multiple=allow_multiple,
                    free_text=free_text or not clean_options,
                    default_option=default_option,
                    urgency=eff_urgency,
                    ttl_seconds=ttl,
                    target_channel=target_channel,
                    routing_target=target,
                    routing_reason=reason,
                    idempotency_key=idempotency_key,
                    metadata=meta,
                    ui_surface=ui_surface,
                    deliver=(target == "cc_both"),
                    desktop_notification_id=desktop_nid_holder[0],
                    delegated_to=delegated_to,
                    delegation_verdict=verdict_dict,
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
                    final["async_follow_up"] = False
                    return final
                return out

            if final_target == "attention_queue":
                out = await self._asks.create_ask(
                    ask_id=ask_id,
                    source=source,
                    question=question,
                    options=clean_options,
                    allow_multiple=allow_multiple,
                    free_text=free_text or not clean_options,
                    default_option=default_option,
                    urgency=eff_urgency,
                    ttl_seconds=ttl,
                    target_channel=target_channel,
                    routing_target="attention_queue",
                    routing_reason=reason,
                    idempotency_key=idempotency_key,
                    metadata=meta,
                    ui_surface=ui_surface,
                    deliver=False,
                    delegated_to=delegated_to,
                    delegation_verdict=verdict_dict,
                    session_id=session_id,
                    session_title=session_title,
                )
                out["kind"] = "ask"
                out["async_follow_up"] = mode == "async"
                if mode == "wait":
                    final = await self._asks.wait_for_resolution(
                        ask_id, timeout_seconds=float(ttl) + 2.0
                    )
                    final["kind"] = "ask"
                    final["async_follow_up"] = False
                    return final
                return out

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
                urgency=eff_urgency,
                ttl_seconds=ttl,
                target_channel=target_channel,
                routing_target=target,
                routing_reason=reason,
                idempotency_key=idempotency_key,
                metadata={**meta, "mode": mode},
                ui_surface=ui_surface,
                deliver=True,
                delegated_to=delegated_to,
                delegation_verdict=verdict_dict,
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
                final["async_follow_up"] = False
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
            "urgency": eff_urgency,
            "status": "pending",
            "sent_ts": send_res.sent_ts,
            "target_channel": target_channel,
            "routing_target": target,
            "routing_reason": reason,
            "session_id": session_id,
            "session_title": session_title,
            "async_follow_up": mode == "async",
        }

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
