"""Control Plane Web UI shell, overview, attention, SSE events, attachments & actions routes."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from mypai.defaults import default_web_dist_dir
from mypai.gateway.attachments import is_inline_safe_mime
from mypai.gateway.context import UI_SPA_CSP, GatewayContext
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.gateway.routes.principal_io import build_attention_queue, read_approval_plan
from mypai.gateway.schemas import RoutingModeUpdateRequest
from mypai.gateway.ui_surface import (
    ChoiceGroupComponent,
    collect_surface_actions,
    collect_surface_controls,
    parse_ui_surface,
    validate_surface_submission,
)
from mypai.gateway.watchdog import (
    classify_session_kind,
    compute_steerability,
    derive_lifecycle_state,
)

log = logging.getLogger(__name__)

_SPA_ASSET_CONTENT_TYPES: dict[str, str] = {
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
}


def _resolve_ui_dist_dir(ctx: GatewayContext) -> Path:
    return default_web_dist_dir(getattr(ctx.config.ui, "dist_dir", None))


def _resolve_spa_asset_path(dist_dir: Path, rel_path: str) -> Path | None:
    """Resolve a static asset strictly inside ``dist_dir/assets`` (rejects traversal & HTML)."""
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned or "\\" in cleaned or "\x00" in cleaned or ".." in Path(cleaned).parts:
        return None
    assets_root = (dist_dir / "assets").resolve()
    try:
        candidate = (assets_root / cleaned).resolve()
    except OSError:
        return None
    if not candidate.is_relative_to(assets_root) or not candidate.is_file():
        return None
    if candidate.suffix.lower() not in _SPA_ASSET_CONTENT_TYPES:
        return None
    return candidate


async def execute_ui_action(ctx: GatewayContext, body: dict[str, Any]) -> JSONResponse:
    action = str(body.get("action") or "").strip().lower()
    req_id = str(body.get("request_id") or body.get("inform_id") or "").strip()
    note = str(body.get("note")).strip() if body.get("note") is not None else None
    if note == "":
        note = None

    if ctx.presence is not None and action:
        ctx.presence.record_interaction("desktop")

    if action in ("approve", "deny", "cancel_approval"):
        if not req_id:
            return JSONResponse({"error": "request_id is required"}, status_code=422)
        decision = (
            "approved" if action == "approve" else "denied" if action == "deny" else "cancelled"
        )
        resolved = await ctx.approvals.resolve_approval(
            req_id,
            decision=decision,
            resolved_by="ui",
            note=note,
        )
        if resolved is None:
            existing = await ctx.approvals.get_approval(req_id)
            if existing is None:
                return JSONResponse({"error": "Approval not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        if ctx.routing is not None:
            try:
                await ctx.routing.desktop_bridge.close_request(req_id)
            except Exception:
                pass
        await ctx.log_ui_mutation(
            action,
            f"{decision} approval {req_id}",
            {"request_id": req_id, "decision": decision, "note": note},
        )
        ctx.event_bus.publish("approvals", {"request_id": req_id, "status": decision})
        return JSONResponse({"ok": True, "action": action, "approval": resolved})

    if action == "answer_ask":
        if ctx.asks is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        if not req_id:
            return JSONResponse({"error": "request_id is required"}, status_code=422)
        raw_opts = body.get("selected_options")
        selected_options = [str(x) for x in raw_opts] if isinstance(raw_opts, list) else None
        answer_text = str(body.get("answer")).strip() if body.get("answer") is not None else None
        if answer_text == "":
            answer_text = None
        raw_form = body.get("form_answers")
        if raw_form is None:
            raw_form = body.get("answers")
        form_answers = raw_form if isinstance(raw_form, dict) else None
        if not selected_options and not answer_text and not form_answers:
            return JSONResponse(
                {"error": "Provide answer, selected_options, or form_answers"},
                status_code=422,
            )
        res = await ctx.asks.answer_ask(
            req_id,
            selected_options=selected_options,
            answer=answer_text,
            form_answers=form_answers,
            resolved_by="ui",
        )
        if res is None:
            existing = await ctx.asks.get_ask(req_id)
            if existing is None:
                return JSONResponse({"error": "Ask not found"}, status_code=404)
            return JSONResponse(
                {"error": "Ask already finalized", "ask": existing},
                status_code=409,
            )
        if ctx.routing is not None:
            try:
                await ctx.routing.desktop_bridge.close_request(req_id)
            except Exception:
                pass
        await ctx.log_ui_mutation(
            action,
            f"answered ask {req_id}",
            {"request_id": req_id, "answer": answer_text, "selected_options": selected_options},
        )
        ctx.event_bus.publish("asks", {"request_id": req_id, "status": "answered"})
        return JSONResponse({"ok": True, "action": action, "ask": res})

    if action == "cancel_ask":
        if ctx.asks is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        if not req_id:
            return JSONResponse({"error": "request_id is required"}, status_code=422)
        closed = await ctx.asks.close_ask(req_id, status="cancelled", resolved_by="ui")
        if closed is None:
            existing = await ctx.asks.get_ask(req_id)
            if existing is None:
                return JSONResponse({"error": "Ask not found"}, status_code=404)
            return JSONResponse(
                {"error": "Ask already finalized", "ask": existing},
                status_code=409,
            )
        if ctx.routing is not None:
            try:
                await ctx.routing.desktop_bridge.close_request(req_id)
            except Exception:
                pass
        await ctx.log_ui_mutation(action, f"cancelled ask {req_id}", {"request_id": req_id})
        ctx.event_bus.publish("asks", {"request_id": req_id, "status": "cancelled"})
        return JSONResponse({"ok": True, "action": action, "ask": closed})

    if action == "mark_inform_read":
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        if not req_id:
            return JSONResponse({"error": "inform_id is required"}, status_code=422)
        silent_flag = bool(body.get("silent", False))
        read_ch = str(body.get("source_channel") or "webui").strip() or "webui"
        updated = await ctx.informs.mark_read(
            req_id,
            read_channel="console" if read_ch == "console" else "webui",
            actor="ui",
            silent=silent_flag,
        )
        if updated is None:
            return JSONResponse({"error": "Inform not found"}, status_code=404)
        await ctx.log_ui_mutation(action, f"marked inform {req_id} read", {"inform_id": req_id})
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("informs", {"inform_id": req_id, "read": True, "channel": "ui"})
        return JSONResponse({"ok": True, "action": action, "inform": updated})

    if action == "react_inform":
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        emoji = str(body.get("emoji") or "").strip()
        if not req_id or not emoji:
            return JSONResponse({"error": "inform_id and emoji are required"}, status_code=422)
        res = await ctx.informs.react(req_id, emoji=emoji, channel="ui")
        if res is None:
            return JSONResponse({"error": "Inform not found"}, status_code=404)
        await ctx.log_ui_mutation(
            action,
            f"reacted {emoji} to inform {req_id}",
            {"inform_id": req_id, "emoji": emoji},
        )
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {"inform_id": req_id, "reacted_emoji": emoji, "channel": "ui"},
            )
        return JSONResponse({"ok": True, "action": action, **res})

    if action == "toggle_work_complete":
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        if "enabled" in body:
            desired = bool(body["enabled"])
        else:
            desired = not await ctx.informs.is_work_complete_enabled()
        effective = await ctx.informs.set_work_complete_enabled(desired)
        await ctx.log_ui_mutation(
            action,
            f"work_complete_enabled set to {effective}",
            {"work_complete_enabled": effective},
        )
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("informs", {"work_complete_enabled": effective})
        return JSONResponse({"ok": True, "action": action, "work_complete_enabled": effective})

    if action == "set_dnd":
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        enabled = bool(body.get("enabled"))
        dur_raw = body.get("duration_seconds")
        duration_s = float(dur_raw) if dur_raw is not None else None
        snap = ctx.presence.set_manual_dnd(enabled, duration_seconds=duration_s)
        await ctx.log_ui_mutation(
            action,
            f"manual DND {'enabled' if enabled else 'disabled'}",
            {"enabled": enabled, "duration_seconds": duration_s},
        )
        ctx.event_bus.publish("presence", snap)
        return JSONResponse({"ok": True, "action": action, "presence": snap})

    if action == "set_routing_mode":
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            req = RoutingModeUpdateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        snap = ctx.presence.set_routing_mode(req.mode, duration_seconds=req.duration_seconds)
        await ctx.log_ui_mutation(
            action,
            f"routing mode set to {req.mode}",
            {"mode": req.mode, "duration_seconds": req.duration_seconds},
        )
        ctx.event_bus.publish("presence", snap)
        return JSONResponse({"ok": True, "action": action, "presence": snap, **snap})

    if action == "submit_surface":
        target_kind = str(body.get("target_kind") or "").strip().lower()
        target_id = str(body.get("target_id") or "").strip()
        action_id = str(body.get("action_id") or "").strip()
        raw_values = body.get("values")
        if raw_values is None:
            raw_values = {}
        if target_kind not in ("ask", "approval", "inform"):
            return JSONResponse(
                {"error": "target_kind must be 'ask', 'approval', or 'inform'"},
                status_code=422,
            )
        if not target_id:
            return JSONResponse({"error": "target_id is required"}, status_code=422)
        if not action_id:
            return JSONResponse({"error": "action_id is required"}, status_code=422)
        if not isinstance(raw_values, dict):
            return JSONResponse({"error": "values must be a JSON object"}, status_code=422)

        if target_kind == "ask":
            if ctx.asks is None:
                return JSONResponse({"error": "Ask service not configured"}, status_code=503)
            target_rec = await ctx.asks.get_ask(target_id)
            if target_rec is None:
                return JSONResponse({"error": "Ask not found"}, status_code=404)
            if target_rec.get("status") != "pending":
                return JSONResponse(
                    {"error": "Ask already finalized", "ask": target_rec},
                    status_code=409,
                )
        elif target_kind == "approval":
            target_rec = await ctx.approvals.get_approval(target_id)
            if target_rec is None:
                return JSONResponse({"error": "Approval not found"}, status_code=404)
            if target_rec.get("status") != "pending":
                return JSONResponse(
                    {"error": "Approval already finalized", "approval": target_rec},
                    status_code=409,
                )
        else:
            if ctx.informs is None:
                return JSONResponse({"error": "Inform service not configured"}, status_code=503)
            target_rec = await ctx.informs.get_inform(target_id)
            if target_rec is None:
                return JSONResponse({"error": "Inform not found"}, status_code=404)

        raw_surface = target_rec.get("ui_surface")
        if not isinstance(raw_surface, dict):
            return JSONResponse(
                {"error": f"{target_kind} {target_id} does not have a ui_surface"},
                status_code=422,
            )
        try:
            surface = parse_ui_surface(raw_surface)
            validated = validate_surface_submission(
                surface,
                action_id=action_id,
                values=raw_values,
            )
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        if target_kind == "ask":
            assert ctx.asks is not None
            if action_id.lower() == "cancel":
                closed = await ctx.asks.close_ask(target_id, status="cancelled", resolved_by="ui")
                if closed is None:
                    existing = await ctx.asks.get_ask(target_id)
                    return JSONResponse(
                        {"error": "Ask already finalized", "ask": existing},
                        status_code=409,
                    )
                if ctx.routing is not None:
                    try:
                        await ctx.routing.desktop_bridge.close_request(target_id)
                    except Exception:
                        pass
                await ctx.log_ui_mutation(
                    action,
                    f"cancelled ask {target_id} via surface ({action_id})",
                    {
                        "target_kind": "ask",
                        "target_id": target_id,
                        "action_id": action_id,
                        "values": validated,
                    },
                )
                ctx.event_bus.publish("asks", {"request_id": target_id, "status": "cancelled"})
                return JSONResponse(
                    {
                        "ok": True,
                        "action": action,
                        "target_kind": "ask",
                        "target_id": target_id,
                        "action_id": action_id,
                        "values": validated,
                        "ask": closed,
                    }
                )

            controls = collect_surface_controls(surface)
            selected_opts: list[str] = []
            for cid, ctrl in controls.items():
                if isinstance(ctrl, ChoiceGroupComponent) and cid in validated:
                    val = validated[cid]
                    if isinstance(val, list):
                        selected_opts.extend(str(x) for x in val if str(x).strip())
                    elif isinstance(val, str) and val.strip():
                        selected_opts.append(val)

            declared_acts = collect_surface_actions(surface)
            act_obj = declared_acts.get(action_id)
            if len(validated) == 1:
                only_val = next(iter(validated.values()))
                if isinstance(only_val, list):
                    ans_summary = ", ".join(str(x) for x in only_val)
                elif only_val is None:
                    ans_summary = act_obj.label if act_obj is not None else action_id
                else:
                    ans_summary = str(only_val)
            elif validated:
                ans_summary = json.dumps(validated, ensure_ascii=False)
            else:
                ans_summary = act_obj.label if act_obj is not None else action_id

            answered = await ctx.asks.answer_ask(
                target_id,
                selected_options=selected_opts or None,
                answer=ans_summary,
                form_answers=validated or None,
                resolved_by="ui",
            )
            if answered is None:
                existing = await ctx.asks.get_ask(target_id)
                return JSONResponse(
                    {"error": "Ask already finalized", "ask": existing},
                    status_code=409,
                )
            if ctx.routing is not None:
                try:
                    await ctx.routing.desktop_bridge.close_request(target_id)
                except Exception:
                    pass
            await ctx.log_ui_mutation(
                action,
                f"answered ask {target_id} via surface ({action_id})",
                {
                    "target_kind": "ask",
                    "target_id": target_id,
                    "action_id": action_id,
                    "values": validated,
                },
            )
            ctx.event_bus.publish("asks", {"request_id": target_id, "status": "answered"})
            return JSONResponse(
                {
                    "ok": True,
                    "action": action,
                    "target_kind": "ask",
                    "target_id": target_id,
                    "action_id": action_id,
                    "values": validated,
                    "ask": answered,
                }
            )

        if target_kind == "approval":
            act_lower = action_id.lower()
            if act_lower in ("approve", "approved", "confirm", "allow", "accept", "yes"):
                decision = "approved"
            elif act_lower in ("deny", "denied", "reject", "no"):
                decision = "denied"
            elif act_lower in ("cancel", "cancelled", "dismiss"):
                decision = "cancelled"
            else:
                return JSONResponse(
                    {"error": f"Unsupported approval surface action_id: {action_id!r}"},
                    status_code=422,
                )
            eff_note: str | None = note
            if isinstance(validated.get("note"), str) and validated["note"].strip():
                eff_note = validated["note"].strip()
            elif eff_note is None and validated:
                eff_note = json.dumps(validated, ensure_ascii=False)

            resolved = await ctx.approvals.resolve_approval(
                target_id,
                decision=decision,
                resolved_by="ui",
                note=eff_note,
            )
            if resolved is None:
                existing = await ctx.approvals.get_approval(target_id)
                return JSONResponse(
                    {"error": "Approval already finalized", "approval": existing},
                    status_code=409,
                )
            if ctx.routing is not None:
                try:
                    await ctx.routing.desktop_bridge.close_request(target_id)
                except Exception:
                    pass
            await ctx.log_ui_mutation(
                action,
                f"{decision} approval {target_id} via surface ({action_id})",
                {
                    "target_kind": "approval",
                    "target_id": target_id,
                    "action_id": action_id,
                    "decision": decision,
                    "values": validated,
                },
            )
            ctx.event_bus.publish("approvals", {"request_id": target_id, "status": decision})
            return JSONResponse(
                {
                    "ok": True,
                    "action": action,
                    "target_kind": "approval",
                    "target_id": target_id,
                    "action_id": action_id,
                    "values": validated,
                    "approval": resolved,
                }
            )

        # target_kind == "inform"
        assert ctx.informs is not None
        raw_reactions = target_rec.get("reaction_actions") or {}
        reactions_map = raw_reactions if isinstance(raw_reactions, dict) else {}
        chosen_emoji: str | None = None
        if action_id in reactions_map:
            chosen_emoji = action_id
        elif target_rec.get("interaction_mode") == "confirm":
            if action_id.lower() in ("confirm", "approve", "yes", "ok"):
                chosen_emoji = "👍"
            elif action_id.lower() in ("dismiss", "deny", "no", "cancel"):
                chosen_emoji = "👎"

        if chosen_emoji is not None:
            react_res = await ctx.informs.react(target_id, emoji=chosen_emoji, channel="ui")
            extra = react_res if isinstance(react_res, dict) else {}
        else:
            updated_inf = await ctx.informs.mark_read(target_id, read_channel="ui", actor="ui")
            extra = {"inform": updated_inf}

        await ctx.log_ui_mutation(
            action,
            f"submitted surface for inform {target_id} ({action_id})",
            {
                "target_kind": "inform",
                "target_id": target_id,
                "action_id": action_id,
                "values": validated,
            },
        )
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {"inform_id": target_id, "action_id": action_id, "channel": "ui"},
            )
        return JSONResponse(
            {
                "ok": True,
                "action": action,
                "target_kind": "inform",
                "target_id": target_id,
                "action_id": action_id,
                "values": validated,
                **extra,
            }
        )

    return JSONResponse({"error": f"Unsupported UI action: {action!r}"}, status_code=422)


def build_ui_shell_routes(ctx: GatewayContext) -> list[Route]:
    """Build SPA static, attachment, overview, attention, SSE event, and UI action routes."""

    spa_headers = {**ctx.ui_sec_headers, "Content-Security-Policy": UI_SPA_CSP}

    async def ui_page(request: Request) -> Response:
        session, err = await ctx.require_ui_session(request, allow_html_redirect=True)
        if err is not None or session is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        dist_dir = _resolve_ui_dist_dir(ctx)
        index_path = dist_dir / "index.html"
        if not index_path.is_file():
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Control-plane UI bundle not built — run `make web-build`",
                },
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        try:
            html_text = index_path.read_text(encoding="utf-8")
        except OSError:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Control-plane UI bundle unreadable — run `make web-build`",
                },
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        return HTMLResponse(html_text, headers=spa_headers)

    async def ui_asset(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        rel_path = str(request.path_params.get("path") or "")
        dist_dir = _resolve_ui_dist_dir(ctx)
        target = _resolve_spa_asset_path(dist_dir, rel_path)
        if target is None:
            return JSONResponse({"error": "Asset not found"}, status_code=404)
        media_type = _SPA_ASSET_CONTENT_TYPES.get(target.suffix.lower(), "application/octet-stream")
        return Response(
            content=target.read_bytes(),
            media_type=media_type,
            headers={
                "Cache-Control": "public, max-age=31536000, immutable",
                "X-Content-Type-Options": "nosniff",
            },
        )

    async def ui_attachment(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        if ctx.attachments is None:
            return JSONResponse({"error": "Attachment store not configured"}, status_code=503)
        att_id = request.path_params["attachment_id"]
        rec = await ctx.attachments.get(att_id)
        if rec is None:
            return JSONResponse({"error": "Attachment not found"}, status_code=404)
        try:
            data = ctx.attachments.read_bytes(rec)
        except OSError:
            return JSONResponse({"error": "Attachment content missing"}, status_code=404)
        disposition = (
            f'inline; filename="{rec.filename}"'
            if is_inline_safe_mime(rec.mime_type)
            else f'attachment; filename="{rec.filename}"'
        )
        return Response(
            content=data,
            media_type=rec.mime_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "sandbox",
                "Content-Disposition": disposition,
                "Cache-Control": "no-store",
            },
        )

    def _enrich_overview_payload(data: dict[str, Any]) -> dict[str, Any]:
        sess_by_id: dict[str, dict[str, Any]] = {}
        raw_statuses = (
            ctx.sessions.status()
            if ctx.sessions is not None
            else ([ctx.chat.status()] if ctx.chat is not None else [])
        )
        for st in raw_statuses:
            if isinstance(st, dict) and st.get("name"):
                sess_by_id[f"session:{st['name']}"] = st

        raw_agents = data.get("agents")
        if isinstance(raw_agents, list):
            enriched_agents: list[Any] = []
            for item in raw_agents:
                if not isinstance(item, dict):
                    enriched_agents.append(item)
                    continue
                agent = dict(item)
                tid = str(agent.get("id") or "").strip()
                sess_st = sess_by_id.get(tid)
                sclass = classify_session_kind(
                    tid,
                    kind=str(agent.get("kind") or "") or None,
                    owner=str(agent.get("owner") or "") or None,
                    session_type=str(agent.get("type") or "") or None,
                )
                raw_state = str(
                    (sess_st.get("state") if sess_st else None) or agent.get("status") or ""
                )
                enabled = (
                    sess_st.get("enabled") is not False
                    if sess_st is not None
                    else raw_state.lower() != "disabled"
                )
                stall_reason = (
                    sess_st.get("stall_reason")
                    if sess_st is not None
                    else agent.get("stall_reason")
                )
                if sess_st is not None and sess_st.get("lifecycle_state"):
                    lc_str = str(sess_st["lifecycle_state"])
                elif agent.get("lifecycle_state"):
                    lc_str = str(agent["lifecycle_state"])
                else:
                    lc_str = derive_lifecycle_state(
                        raw_state=raw_state,
                        active=bool(
                            sess_st.get("active")
                            if sess_st is not None
                            else (
                                bool(agent.get("busy"))
                                or raw_state.lower() in ("active", "running", "busy", "working")
                            )
                        ),
                        busy=bool(
                            sess_st.get("busy") if sess_st is not None else agent.get("busy")
                        ),
                        enabled=enabled,
                        stalled=bool(stall_reason),
                        session_class=sclass,
                    ).value

                steerable, steer_target = compute_steerability(
                    target_id=tid,
                    enabled=enabled,
                    raw_state=raw_state,
                    lifecycle_state=lc_str,
                    session_type=str(agent.get("type") or "") or None,
                    title=str(agent.get("title") or agent.get("session_title") or "") or None,
                    harness=str(agent.get("harness") or "") or None,
                )
                agent["lifecycle_state"] = lc_str
                agent["stall_reason"] = stall_reason
                agent["steerable"] = steerable
                agent["steer_target"] = steer_target
                if sess_st is not None:
                    agent["context_tokens"] = sess_st.get("context_tokens", 0)
                    agent["max_context_tokens"] = sess_st.get("max_context_tokens")
                    agent["idle_standby_remaining_seconds"] = sess_st.get(
                        "idle_standby_remaining_seconds", sess_st.get("idle_remaining_s")
                    )
                enriched_agents.append(agent)
            data["agents"] = enriched_agents

        if ctx.presence is not None:
            pres_snap = ctx.presence.snapshot()
            data["presence"] = pres_snap
            data["last_interaction_surface"] = pres_snap.get("last_interaction_surface")
            data["last_interaction_at"] = pres_snap.get("last_interaction_at")
        return data

    async def ui_overview(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        include_host_raw = request.query_params.get("include_host", "1").strip().lower()
        include_host = include_host_raw not in ("0", "false", "no")
        resp = await ctx.overview_response(include_host=include_host)
        if resp.status_code == 200 and resp.body:
            try:
                parsed = json.loads(bytes(resp.body))
                if isinstance(parsed, dict):
                    return JSONResponse(
                        _enrich_overview_payload(parsed),
                        headers=NO_STORE_HEADERS,
                    )
            except Exception:
                pass
        return resp

    async def ui_attention(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        include_informs = request.query_params.get("include_informs", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        queue = await build_attention_queue(ctx, include_informs=include_informs)
        return JSONResponse(
            queue.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    async def ui_approval_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        approval_id = request.path_params["approval_id"]
        status_code, payload = await read_approval_plan(ctx, approval_id)
        return JSONResponse(
            payload,
            status_code=status_code,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def ui_events(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err

        async def _stream() -> AsyncIterator[str]:
            init_payload = json.dumps(
                {
                    "seq": ctx.event_bus.last_seq,
                    "ts": ctx.event_bus.last_event_ts or datetime.now(timezone.utc).isoformat(),
                },
                separators=(",", ":"),
            )
            yield f"event: connected\ndata: {init_payload}\n\n"
            async with ctx.event_bus.subscribe() as queue:
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(queue.get(), timeout=25.0)
                        yield evt.format_sse()
                    except asyncio.TimeoutError:
                        yield ": keepalive\n\n"

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    async def ui_actions(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await execute_ui_action(ctx, body)

    return [
        Route("/ui", ui_page, methods=["GET"]),
        Route("/ui/app", ui_page, methods=["GET"]),
        Route("/ui/app/{path:path}", ui_page, methods=["GET"]),
        Route("/ui/assets/{path:path}", ui_asset, methods=["GET"]),
        Route("/ui/attachments/{attachment_id}", ui_attachment, methods=["GET"]),
        Route("/ui/overview", ui_overview, methods=["GET"]),
        Route("/ui/attention", ui_attention, methods=["GET"]),
        Route("/ui/approvals/{approval_id}/plan", ui_approval_plan, methods=["GET"]),
        Route("/ui/events", ui_events, methods=["GET"]),
        Route("/ui/actions", ui_actions, methods=["POST"]),
    ]


__all__ = ["build_ui_shell_routes", "execute_ui_action"]
