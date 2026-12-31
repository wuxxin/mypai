"""Control Plane Web UI routes (SPA static serving, PIM, capture, GSConnect actions, SSE, board, Dagu proxy)."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from starlette.routing import Route

from mypai.defaults import default_web_dist_dir
from mypai.gateway.attachments import is_inline_safe_mime
from mypai.gateway.biofeedback import BioFeedbackSnapshotReader, spawn_biofeedback_checkin
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardMergeRequest,
    BoardParkRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardReorderRequest,
    BoardReplanRequest,
    BoardRequestChangesRequest,
    BoardVerifyAllRequest,
    BoardVerifyApplicableRequest,
)
from mypai.gateway.context import UI_SPA_CSP, GatewayContext
from mypai.gateway.routes.board import serve_evidence_diff_html
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.gateway.routes.principal_io import build_attention_queue, read_approval_plan
from mypai.gateway.rpc_session_base import redact_trace_preview
from mypai.gateway.schemas import (
    BioFeedbackLogRequest,
    BioFeedbackUiSnapshotResponse,
    DeviceActionRequest,
    DeviceActionResponse,
    ManualDndRequest,
    PimUiSnapshotResponse,
    RoutingModeUpdateRequest,
    SessionSteerRequest,
    UiCaptureResponse,
)
from mypai.gateway.slash_commands import SlashCommandEnv, dispatch_session_steer
from mypai.gateway.telemetry import (
    TELEMETRY_SUMMARY_RANGES,
    TurnTelemetryService,
    sanitize_call_id,
)
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.ui_surface import (
    ChoiceGroupComponent,
    collect_surface_actions,
    collect_surface_controls,
    parse_ui_surface,
    validate_surface_submission,
)
from mypai.gateway.watchdog import (
    SessionKindClass,
    SessionLifecycleState,
    classify_session_kind,
    compute_steerability,
    derive_lifecycle_state,
)
from mypai.http_clients import DaguClient

log = logging.getLogger(__name__)

_LIVE_DAGU_IDENT_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_LIVE_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_DAGU_STEP_LOG_CHARS = 16_384


class _UiSessionAbortRequest(BaseModel):
    """CSRF + Same-Origin + UI-cookie gated abort payload for ``POST /ui/sessions/abort``."""

    target: str = Field(min_length=1, max_length=128)

    @field_validator("target")
    @classmethod
    def _clean_target(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("target must not be blank")
        return cleaned


class _UiHostMediaRequest(BaseModel):
    """CSRF + Same-Origin + UI-cookie gated MPRIS control payload for ``POST /ui/host/media``."""

    action: Literal["play_pause", "next", "previous"]
    player: str | None = Field(default=None, max_length=128)

    @field_validator("player")
    @classmethod
    def _clean_player(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


async def _fetch_router_turn_requests(
    router_base_url: str,
    *,
    call_id: str,
    limit: int = 50,
) -> dict[str, Any]:
    """Proxy ``local-router`` ``GET /v1/usage/requests`` fail-soft for UI turn drill-down."""
    router_root = router_base_url.rstrip("/").removesuffix("/v1")
    url = f"{router_root}/v1/usage/requests"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0)) as client:
            resp = await client.get(url, params={"call_id": call_id, "limit": limit})
        if resp.status_code >= 400:
            return {
                "call_id": call_id,
                "requests": [],
                "error": f"local-router returned HTTP {resp.status_code}",
            }
        data = resp.json() if resp.content else {}
        raw_reqs = data.get("requests") if isinstance(data, dict) else None
        requests = (
            [item for item in raw_reqs if isinstance(item, dict)]
            if isinstance(raw_reqs, list)
            else []
        )
        return {"call_id": call_id, "requests": requests}
    except Exception as exc:
        return {
            "call_id": call_id,
            "requests": [],
            "error": f"local-router unreachable: {str(exc)[:160]}",
        }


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


def build_ui_routes(ctx: GatewayContext) -> list[Route]:
    """Build Control Plane SPA, static asset, PIM, capture, device, SSE, board, and Dagu proxy routes."""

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

    async def ui_pim(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        if ctx.pim is None or not hasattr(ctx.pim, "ui_snapshot"):
            payload = PimUiSnapshotResponse()
        else:
            raw_snap = ctx.pim.ui_snapshot()
            payload = (
                raw_snap
                if isinstance(raw_snap, PimUiSnapshotResponse)
                else PimUiSnapshotResponse.model_validate(raw_snap)
            )
        return JSONResponse(
            payload.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    def _resolve_biofeedback_reader(request: Request) -> Any:
        if ctx.biofeedback is not None:
            return ctx.biofeedback
        state_reader = getattr(request.app.state, "biofeedback", None)
        if state_reader is not None:
            return state_reader
        return ctx.get_biofeedback_reader()

    async def ui_biofeedback(request: Request) -> Response:
        """Strictly cookie-only read-only (Bio)-Feedback Mind + Body snapshot (401 on Bearer)."""
        err = await _require_cookie_same_origin(request)
        if err is not None:
            return err
        reader = _resolve_biofeedback_reader(request)
        if reader is None or not hasattr(reader, "ui_snapshot"):
            payload = BioFeedbackUiSnapshotResponse()
        else:
            raw_snap = reader.ui_snapshot()
            payload = (
                raw_snap
                if isinstance(raw_snap, BioFeedbackUiSnapshotResponse)
                else BioFeedbackUiSnapshotResponse.model_validate(raw_snap)
            )
        return JSONResponse(
            payload.model_dump(mode="json"),
            headers=NO_STORE_HEADERS,
        )

    async def ui_biofeedback_log(request: Request) -> Response:
        """Cookie + CSRF-protected 0-LLM BioFeedback & Bodyscale write to ``body.jsonl``."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if not ctx.config.biofeedback.enabled:
            return JSONResponse(
                {"ok": False, "error": "Bio-Feedback is disabled in gateway config"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        try:
            req = BioFeedbackLogRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        reader = _resolve_biofeedback_reader(request)
        if reader is None or not hasattr(reader, "log_entry"):
            reader = BioFeedbackSnapshotReader(ctx.config.biofeedback)
        try:
            entry, snapshot = reader.log_entry(req)
        except PermissionError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=403, headers=NO_STORE_HEADERS
            )
        except OSError as exc:
            return JSONResponse(
                {"ok": False, "error": f"Failed to write biofeedback log: {exc}"},
                status_code=500,
                headers=NO_STORE_HEADERS,
            )
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        ctx.event_bus.publish(
            "biofeedback",
            {"action": "logged", "date": entry.get("date"), "kind": entry.get("kind")},
        )
        await ctx.log_ui_mutation(
            "biofeedback_log",
            f"logged 0-LLM biofeedback ({entry.get('kind')}) to body.jsonl",
            {"date": entry.get("date"), "kind": entry.get("kind"), "source": entry.get("source")},
        )
        return JSONResponse(
            {
                "ok": True,
                "entry": entry,
                "snapshot": snapshot.model_dump(mode="json"),
            },
            status_code=201,
            headers=NO_STORE_HEADERS,
        )

    async def ui_biofeedback_checkin(request: Request) -> Response:
        """Cookie + CSRF-protected async trigger for local ``BioFeedback.ts checkin``."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if not ctx.config.biofeedback.enabled:
            return JSONResponse(
                {"ok": False, "error": "Bio-Feedback is disabled in gateway config"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        reader = _resolve_biofeedback_reader(request)
        state_dir = getattr(reader, "state_dir", ctx.config.biofeedback.state_dir)
        ok, detail = await spawn_biofeedback_checkin(source="ui", state_dir=state_dir)
        if not ok:
            lowered = detail.lower()
            err_status = (
                409 if "already in progress" in lowered else (429 if "recently" in lowered else 503)
            )
            return JSONResponse(
                {"ok": False, "triggered": False, "error": detail},
                status_code=err_status,
                headers=NO_STORE_HEADERS,
            )
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        await ctx.log_ui_mutation(
            "biofeedback_checkin",
            "triggered local BioFeedback.ts A2UI check-in",
            {"detail": detail},
        )
        return JSONResponse(
            {"ok": True, "triggered": True, "detail": detail},
            status_code=202,
            headers=NO_STORE_HEADERS,
        )

    async def ui_capture(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        bridge = ctx.routing.desktop_bridge
        if not hasattr(bridge, "capture_screen"):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge capture RPC not available"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        rc, data = await bridge.capture_screen()
        if rc == 200 and isinstance(data, dict) and data.get("ok") and data.get("attachment_id"):
            resp_model = UiCaptureResponse(
                ok=True,
                attachment_id=str(data["attachment_id"]),
                filename=str(data["filename"]) if data.get("filename") else None,
                mime_type=str(data.get("mime_type") or "image/png"),
                size_bytes=int(data["size_bytes"])
                if isinstance(data.get("size_bytes"), int)
                else None,
            )
            if ctx.presence is not None:
                ctx.presence.record_interaction("desktop")
            await ctx.log_ui_mutation(
                "capture_screen",
                f"captured interactive screenshot ({resp_model.attachment_id})",
                {"attachment_id": resp_model.attachment_id},
            )
            return JSONResponse(
                resp_model.model_dump(mode="json"),
                headers={"Cache-Control": "no-store"},
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Capture failed"},
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
        )

    async def ui_device_action(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = DeviceActionRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=422)
        device_id = str(request.path_params["device_id"])
        bridge = ctx.routing.desktop_bridge
        if not hasattr(bridge, "device_action"):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge device_action RPC not available"},
                status_code=503,
                headers={"Cache-Control": "no-store"},
            )
        rc, data = await bridge.device_action(
            device_id,
            action=req.action,
            url=req.url,
            text=req.text,
            file_path=req.file_path,
            attachment_id=req.attachment_id,
        )
        if rc == 200 and isinstance(data, dict) and data.get("ok"):
            resp_model = DeviceActionResponse(
                ok=True,
                device_id=str(data.get("device_id") or device_id),
                action=req.action,
                detail=str(data.get("detail") or ""),
            )
            if ctx.presence is not None:
                ctx.presence.record_interaction("desktop")
            await ctx.log_ui_mutation(
                "device_action",
                f"GSConnect {req.action} on {resp_model.device_id}",
                {"device_id": resp_model.device_id, "action": req.action},
            )
            return JSONResponse(
                resp_model.model_dump(mode="json"),
                headers={"Cache-Control": "no-store"},
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Device action failed"},
            status_code=status_code,
            headers={"Cache-Control": "no-store"},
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

    async def _execute_ui_action(body: dict[str, Any]) -> JSONResponse:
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
            answer_text = (
                str(body.get("answer")).strip() if body.get("answer") is not None else None
            )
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
                read_channel="gnome-webview" if read_ch == "gnome-webview" else "webui",
                actor="ui",
                silent=silent_flag,
            )
            if updated is None:
                return JSONResponse({"error": "Inform not found"}, status_code=404)
            await ctx.log_ui_mutation(action, f"marked inform {req_id} read", {"inform_id": req_id})
            if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
                ctx.event_bus.publish(
                    "informs", {"inform_id": req_id, "read": True, "channel": "ui"}
                )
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
                    closed = await ctx.asks.close_ask(
                        target_id, status="cancelled", resolved_by="ui"
                    )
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

    async def ui_actions(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await _execute_ui_action(body)

    async def ui_presence(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await _execute_ui_action({"action": "set_dnd", **body})

    async def ui_presence_dnd(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = ManualDndRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        snap = ctx.presence.set_manual_dnd(req.enabled, duration_seconds=req.duration_seconds)
        await ctx.log_ui_mutation(
            "set_dnd",
            f"manual DND {'enabled' if req.enabled else 'disabled'}",
            {"enabled": req.enabled, "duration_seconds": req.duration_seconds},
        )
        ctx.event_bus.publish("presence", snap)
        return JSONResponse(
            {"ok": True, "presence": snap, **snap},
            headers=NO_STORE_HEADERS,
        )

    async def ui_presence_routing(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = RoutingModeUpdateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        snap = ctx.presence.set_routing_mode(req.mode, duration_seconds=req.duration_seconds)
        await ctx.log_ui_mutation(
            "set_routing_mode",
            f"routing mode set to {req.mode}",
            {"mode": req.mode, "duration_seconds": req.duration_seconds},
        )
        ctx.event_bus.publish("presence", snap)
        return JSONResponse(
            {"ok": True, "presence": snap, **snap},
            headers=NO_STORE_HEADERS,
        )

    async def _require_cookie_same_origin(request: Request) -> Response | None:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        origin_ok, reason = UiAuthManager.verify_same_origin(request)
        if not origin_ok:
            return JSONResponse({"error": reason}, status_code=403, headers=NO_STORE_HEADERS)
        return None

    async def ui_telemetry_summary(request: Request) -> Response:
        """Strictly cookie-only Total MyPAI Usage summary (24h | 7d | 30d; 401 on Bearer)."""
        err = await _require_cookie_same_origin(request)
        if err is not None:
            return err
        range_key = (request.query_params.get("range") or "7d").strip().lower()
        if range_key not in TELEMETRY_SUMMARY_RANGES:
            return JSONResponse(
                {"error": "Query parameter 'range' must be one of: 24h, 7d, 30d"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        service = TurnTelemetryService(
            ctx.db,
            event_bus=ctx.event_bus,
            retention_days=ctx.config.telemetry.retention_days,
        )
        summary = await service.summarize_turns(range_key=range_key)
        return JSONResponse(
            summary.model_dump(mode="json"),
            headers=NO_STORE_HEADERS,
        )

    async def ui_telemetry_turn_requests(request: Request) -> Response:
        err = await _require_cookie_same_origin(request)
        if err is not None:
            return err
        raw_call_id = str(request.path_params.get("call_id") or "")
        call_id = sanitize_call_id(raw_call_id)
        if call_id is None:
            return JSONResponse(
                {"error": "Invalid call_id (must match ^[A-Za-z0-9._:-]{1,128}$)"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        limit_raw = request.query_params.get("limit", "").strip()
        limit = 50
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 200))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'limit' must be an integer"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
        payload = await _fetch_router_turn_requests(
            ctx.config.router_base_url,
            call_id=call_id,
            limit=limit,
        )
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def ui_session_live_dagu(request: Request) -> Response:
        err = await _require_cookie_same_origin(request)
        if err is not None:
            return err
        dag_name = str(request.path_params.get("dag_name") or "").strip()
        run_id = str(request.path_params.get("run_id") or "").strip()
        if not _LIVE_DAGU_IDENT_RE.match(dag_name) or not _LIVE_DAGU_IDENT_RE.match(run_id):
            return JSONResponse(
                {"error": "Invalid dag_name or run_id"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        tail_raw = request.query_params.get("tail", "").strip()
        tail = 80
        if tail_raw:
            try:
                tail = max(1, min(int(tail_raw), 500))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'tail' must be an integer"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )

        owned_dagu: DaguClient | None = None
        workflows = ctx.workflows
        get_dag_run_fn = getattr(workflows, "get_dag_run", None) if workflows is not None else None
        get_step_log_fn = (
            getattr(workflows, "get_step_log", None) if workflows is not None else None
        )
        if not callable(get_dag_run_fn):
            dagu_attr = getattr(workflows, "dagu_client", None) if workflows is not None else None
            dagu_get = getattr(dagu_attr, "get_dag_run", None) if dagu_attr is not None else None
            if callable(dagu_get):
                get_dag_run_fn = dagu_get
                get_step_log_fn = getattr(dagu_attr, "get_step_log", None)
            else:
                owned_dagu = DaguClient(
                    base_url=ctx.config.dagu_base_url,
                    username=ctx.config.dagu_auth_user,
                    password=ctx.config.dagu_auth_password,
                    timeout=10.0,
                )
                get_dag_run_fn = owned_dagu.get_dag_run
                get_step_log_fn = owned_dagu.get_step_log

        assert callable(get_dag_run_fn)
        try:
            run_info = await get_dag_run_fn(dag_name, run_id)
        except Exception as exc:
            if owned_dagu is not None:
                await owned_dagu.close()
            return JSONResponse(
                {
                    "dag_name": dag_name,
                    "run_id": run_id,
                    "status": "unreachable",
                    "lifecycle_state": SessionLifecycleState.STALLED.value,
                    "stall_reason": "dagu_unreachable",
                    "steerable": False,
                    "steer_target": None,
                    "started_at": None,
                    "finished_at": None,
                    "steps": [],
                    "read_only": True,
                    "error": f"Unable to reach Dagu: {str(exc)[:160]}",
                },
                status_code=502,
                headers=NO_STORE_HEADERS,
            )

        if not isinstance(run_info, dict):
            if owned_dagu is not None:
                await owned_dagu.close()
            return JSONResponse(
                {"error": f"DAG run {dag_name}/{run_id} not found"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )

        try:
            raw_nodes = run_info.get("nodes")
            nodes = raw_nodes if isinstance(raw_nodes, list) else []
            steps: list[dict[str, Any]] = []
            for node in nodes[:20]:
                if not isinstance(node, dict):
                    continue
                step_meta = node.get("step") if isinstance(node.get("step"), dict) else {}
                step_name = str(step_meta.get("name") or node.get("name") or "").strip()
                if not step_name:
                    continue
                step_status = str(
                    node.get("statusLabel") or node.get("status_label") or node.get("status") or ""
                ).lower()
                stdout_tail = ""
                stderr_tail = ""
                if callable(get_step_log_fn):
                    try:
                        out_doc = await get_step_log_fn(
                            dag_name, run_id, step_name, tail=tail, stream="stdout"
                        )
                        if isinstance(out_doc, dict):
                            stdout_tail = str(out_doc.get("content") or out_doc.get("log") or "")
                    except Exception:
                        pass
                    try:
                        err_doc = await get_step_log_fn(
                            dag_name, run_id, step_name, tail=tail, stream="stderr"
                        )
                        if isinstance(err_doc, dict):
                            stderr_tail = str(err_doc.get("content") or err_doc.get("log") or "")
                    except Exception:
                        pass
                if stdout_tail and stderr_tail:
                    raw_log = f"{stdout_tail.rstrip()}\n--- stderr ---\n{stderr_tail.rstrip()}"
                else:
                    raw_log = stdout_tail or stderr_tail
                scrubbed_log = redact_trace_preview(raw_log[:_MAX_DAGU_STEP_LOG_CHARS])
                steps.append(
                    {
                        "name": step_name,
                        "status": step_status,
                        "started_at": node.get("startedAt") or node.get("started_at"),
                        "finished_at": node.get("finishedAt") or node.get("finished_at"),
                        "log_tail": scrubbed_log,
                    }
                )
        finally:
            if owned_dagu is not None:
                await owned_dagu.close()

        status_label = str(
            run_info.get("statusLabel")
            or run_info.get("status_label")
            or run_info.get("status")
            or "unknown"
        ).lower()
        lc_dagu = derive_lifecycle_state(
            raw_state=status_label,
            busy=status_label == "running",
            session_class=SessionKindClass.RPC_WORKFLOW,
        )
        return JSONResponse(
            {
                "dag_name": dag_name,
                "run_id": run_id,
                "status": status_label,
                "lifecycle_state": lc_dagu.value,
                "stall_reason": None,
                "steerable": False,
                "steer_target": None,
                "started_at": run_info.get("startedAt") or run_info.get("started_at"),
                "finished_at": run_info.get("finishedAt") or run_info.get("finished_at"),
                "steps": steps,
                "read_only": True,
            },
            headers=NO_STORE_HEADERS,
        )

    async def ui_session_live_rpc(request: Request) -> Response:
        err = await _require_cookie_same_origin(request)
        if err is not None:
            return err
        session_name = str(request.path_params.get("session_name") or "").strip()
        if not _LIVE_SESSION_NAME_RE.match(session_name):
            return JSONResponse(
                {"error": "Invalid session_name"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )

        snapshot: dict[str, Any] | None = None
        sess_status: dict[str, Any] | None = None
        if ctx.sessions is not None and hasattr(ctx.sessions, "get_live_trace"):
            try:
                snapshot = ctx.sessions.get_live_trace(session_name)
            except KeyError:
                snapshot = None
            if hasattr(ctx.sessions, "get_status"):
                try:
                    sess_status = ctx.sessions.get_status(session_name)
                except Exception:
                    sess_status = None
            elif hasattr(ctx.sessions, "get"):
                sess_obj = ctx.sessions.get(session_name)
                if sess_obj is not None and hasattr(sess_obj, "status"):
                    try:
                        sess_status = sess_obj.status()
                    except Exception:
                        sess_status = None
        elif ctx.chat is not None and getattr(ctx.chat, "name", None) == session_name:
            live_fn = getattr(ctx.chat, "live_trace_snapshot", None)
            if callable(live_fn):
                raw_snap = live_fn()
                if isinstance(raw_snap, dict):
                    snapshot = raw_snap
            if hasattr(ctx.chat, "status"):
                try:
                    sess_status = ctx.chat.status()
                except Exception:
                    sess_status = None

        if snapshot is None:
            return JSONResponse(
                {"error": f"Unknown session {session_name!r}"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )

        raw_state = str(
            (sess_status.get("state") if isinstance(sess_status, dict) else None)
            or snapshot.get("status")
            or ""
        )
        enabled = (
            sess_status.get("enabled") is not False
            if isinstance(sess_status, dict)
            else raw_state.lower() != "disabled"
        )
        stall_reason = (
            sess_status.get("stall_reason")
            if isinstance(sess_status, dict) and "stall_reason" in sess_status
            else snapshot.get("stall_reason")
        )
        if isinstance(sess_status, dict) and sess_status.get("lifecycle_state"):
            lc_str = str(sess_status["lifecycle_state"])
        elif snapshot.get("lifecycle_state"):
            lc_str = str(snapshot["lifecycle_state"])
        else:
            lc_str = derive_lifecycle_state(
                raw_state=raw_state,
                active=bool(
                    sess_status.get("active")
                    if isinstance(sess_status, dict) and "active" in sess_status
                    else raw_state.lower() in ("active", "running", "busy", "working")
                ),
                busy=bool(
                    sess_status.get("busy")
                    if isinstance(sess_status, dict) and "busy" in sess_status
                    else raw_state.lower() in ("running", "busy", "working")
                ),
                enabled=enabled,
                stalled=bool(stall_reason),
                session_class=SessionKindClass.NAMED_PERSISTENT,
            ).value

        steerable, steer_target = compute_steerability(
            target_id=f"session:{session_name}",
            enabled=enabled,
            raw_state=raw_state,
            lifecycle_state=lc_str,
        )
        snapshot = {
            **snapshot,
            "read_only": True,
            "steerable": steerable,
            "steer_target": steer_target,
            "lifecycle_state": lc_str,
            "stall_reason": stall_reason,
        }
        return JSONResponse(snapshot, headers=NO_STORE_HEADERS)

    async def ui_session_steer(request: Request) -> Response:
        """Explicit CSRF + Same-Origin + UI-cookie gated one-shot steering into live session:* / omp pid:*."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        try:
            req = SessionSteerRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )

        env = SlashCommandEnv.from_gateway_context(
            ctx,
            surface="ui",
            source_channel="ui",
            principal_verified=True,
        )
        outcome = await dispatch_session_steer(
            env,
            target=req.target,
            message=req.message,
            mode=req.mode,
            allow_self_alias=False,
        )
        if not outcome.ok:
            return JSONResponse(
                {
                    "ok": False,
                    "target": outcome.target,
                    "mode": outcome.mode,
                    "error": outcome.error or "Steer failed",
                },
                status_code=outcome.status_code,
                headers=NO_STORE_HEADERS,
            )
        if ctx.presence is not None:
            ctx.presence.record_interaction("webui")
        return JSONResponse(
            {
                "ok": True,
                "target": outcome.target,
                "mode": outcome.mode,
                "detail": outcome.detail,
            },
            headers=NO_STORE_HEADERS,
        )

    async def ui_session_abort(request: Request) -> Response:
        """Strictly cookie + X-CSRF-Token + Same-Origin gated session abort, audit-logged."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        try:
            req = _UiSessionAbortRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )

        raw_target = req.target
        lower_target = raw_target.lower()
        if lower_target in ("agy", "pulse", "dagu") or lower_target.startswith(
            ("agy:", "pulse:", "dagu:")
        ):
            return JSONResponse(
                {
                    "ok": False,
                    "target": raw_target,
                    "error": f"Target {raw_target!r} cannot be aborted via /ui/sessions/abort",
                },
                status_code=400,
                headers=NO_STORE_HEADERS,
            )
        if not raw_target.startswith("session:"):
            return JSONResponse(
                {
                    "ok": False,
                    "target": raw_target,
                    "error": "target must be a managed session (expected session:<name>)",
                },
                status_code=400,
                headers=NO_STORE_HEADERS,
            )

        session_name = raw_target[len("session:") :].strip()
        if not _LIVE_SESSION_NAME_RE.match(session_name):
            return JSONResponse(
                {
                    "ok": False,
                    "target": raw_target,
                    "error": f"Invalid session target {raw_target!r}",
                },
                status_code=400,
                headers=NO_STORE_HEADERS,
            )
        canonical = f"session:{session_name}"

        aborted = False
        state_after: str | None = None
        lifecycle_after: str = SessionLifecycleState.ABORTED.value

        if ctx.sessions is not None:
            sess = ctx.sessions.get(session_name) if hasattr(ctx.sessions, "get") else None
            if sess is None:
                return JSONResponse(
                    {"ok": False, "target": canonical, "error": f"Unknown session {canonical!r}"},
                    status_code=404,
                    headers=NO_STORE_HEADERS,
                )
            st_before = sess.status() if hasattr(sess, "status") else {}
            if (
                st_before.get("enabled") is False
                or str(st_before.get("state") or "").lower() == "disabled"
            ):
                return JSONResponse(
                    {
                        "ok": False,
                        "target": canonical,
                        "error": f"Session {canonical!r} is disabled",
                    },
                    status_code=400,
                    headers=NO_STORE_HEADERS,
                )
            if hasattr(ctx.sessions, "abort_session"):
                res = await ctx.sessions.abort_session(session_name)
                aborted = bool(res.get("aborted")) if isinstance(res, dict) else bool(res)
                state_after = (
                    str(res.get("state")) if isinstance(res, dict) and res.get("state") else None
                )
            elif hasattr(sess, "abort"):
                aborted = bool(await sess.abort())
                st_after = sess.status() if hasattr(sess, "status") else {}
                state_after = str(st_after.get("state")) if st_after.get("state") else None
            st_final = sess.status() if hasattr(sess, "status") else {}
            if st_final.get("lifecycle_state"):
                lifecycle_after = str(st_final["lifecycle_state"])
            if state_after is None and st_final.get("state"):
                state_after = str(st_final["state"])
        elif ctx.chat is not None and getattr(ctx.chat, "name", None) == session_name:
            aborted = bool(await ctx.chat.abort())
            st_final = ctx.chat.status() if hasattr(ctx.chat, "status") else {}
            state_after = str(st_final.get("state")) if st_final.get("state") else None
            if st_final.get("lifecycle_state"):
                lifecycle_after = str(st_final["lifecycle_state"])
        else:
            return JSONResponse(
                {"ok": False, "target": canonical, "error": f"Unknown session {canonical!r}"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )

        if ctx.db is not None and hasattr(ctx.db, "insert_gateway_event"):
            try:
                await ctx.db.insert_gateway_event(
                    event_kind="session_abort",
                    source="ui:abort",
                    channel="webui",
                    summary=f"[ui:abort] abort -> {canonical} (aborted={aborted})",
                    payload={
                        "target": canonical,
                        "session": session_name,
                        "aborted": aborted,
                        "state": state_after,
                        "lifecycle_state": lifecycle_after,
                    },
                    ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Could not audit-log session_abort event", exc_info=True)

        if ctx.presence is not None:
            ctx.presence.record_interaction("webui")
        ctx.event_bus.publish(
            "sessions",
            {
                "action": "abort",
                "target": canonical,
                "name": session_name,
                "aborted": aborted,
                "state": state_after,
                "lifecycle_state": lifecycle_after,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "target": canonical,
                "session": session_name,
                "aborted": aborted,
                "state": state_after,
                "lifecycle_state": lifecycle_after,
            },
            headers=NO_STORE_HEADERS,
        )

    async def ui_host_media(request: Request) -> Response:
        """Strictly cookie + X-CSRF-Token + Same-Origin gated MPRIS media control proxy."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        try:
            req = _UiHostMediaRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )

        bridge = getattr(ctx, "desktop_bridge", None)
        if bridge is None and ctx.routing is not None:
            bridge = getattr(ctx.routing, "desktop_bridge", None)
        media_fn = getattr(bridge, "media_control", None) if bridge is not None else None
        if not callable(media_fn):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge media_control RPC not available"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )

        try:
            sig = inspect.signature(media_fn)
            accepts_player = "player" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_player = False

        try:
            if accepts_player:
                raw_res = await media_fn(req.action, player=req.player)
            else:
                raw_res = await media_fn(req.action)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "action": req.action, "error": f"Desktop bridge error: {exc}"},
                status_code=502,
                headers=NO_STORE_HEADERS,
            )

        rc = 200
        data: dict[str, Any]
        if isinstance(raw_res, tuple) and len(raw_res) == 2:
            rc = int(raw_res[0])
            data = raw_res[1] if isinstance(raw_res[1], dict) else {}
        elif isinstance(raw_res, dict):
            data = dict(raw_res)
            if data.get("ok") is False:
                rc = 502
        else:
            data = {"ok": False, "error": "Invalid media_control response"}
            rc = 502

        if rc >= 400 or data.get("ok") is False:
            status_code = rc if 400 <= rc < 600 else 502
            return JSONResponse(
                {"ok": False, "action": req.action, **data},
                status_code=status_code,
                headers=NO_STORE_HEADERS,
            )

        if ctx.presence is not None:
            music_payload = data.get("desktop_music")
            if isinstance(music_payload, dict):
                if ctx.presence.update_desktop_music(music_payload):
                    ctx.event_bus.publish("presence", ctx.presence.snapshot())
            elif data.get("status") in ("playing", "paused", "stopped"):
                if ctx.presence.update_desktop_music(data):
                    ctx.event_bus.publish("presence", ctx.presence.snapshot())
            ctx.presence.record_interaction("webui")

        await ctx.log_ui_mutation(
            "host_media",
            f"MPRIS {req.action}" + (f" ({req.player})" if req.player else ""),
            {"action": req.action, "player": req.player},
        )
        return JSONResponse(
            {"ok": True, "action": req.action, **data},
            headers=NO_STORE_HEADERS,
        )

    def _board_service() -> tuple[Any, JSONResponse | None]:
        board = getattr(ctx, "board", None)
        if board is None:
            return None, JSONResponse(
                {"error": "Work Board service not configured"},
                status_code=503,
            )
        return board, None

    def _board_error_response(exc: Exception) -> JSONResponse:
        explicit_status = getattr(exc, "status_code", None)
        if isinstance(explicit_status, int) and 400 <= explicit_status < 600:
            status_code = explicit_status
        else:
            name = type(exc).__name__
            if name == "BoardNotFoundError":
                status_code = 404
            elif name in ("BoardAmbiguousHandleError", "BoardConflictError"):
                status_code = 409
            elif name == "BoardForbiddenError":
                status_code = 403
            else:
                status_code = 422
        return JSONResponse({"error": str(exc)}, status_code=status_code)

    async def _after_board_mutation(
        action: str, summary: str, payload: dict[str, Any] | None = None
    ) -> None:
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        await ctx.log_ui_mutation(action, summary, payload)
        ctx.event_bus.publish("board", {"action": action, **(payload or {})})

    def _parse_since_param(raw: str | None) -> datetime | None:
        if raw is None or not raw.strip():
            return None
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    async def ui_board_list_cards(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        status_q = request.query_params.get("status", "").strip() or None
        scope_q = request.query_params.get("privacy_scope", "").strip() or None
        limit_raw = request.query_params.get("limit", "").strip()
        limit = 200
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 500))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'limit' must be an integer"},
                    status_code=422,
                )
        try:
            since_dt = _parse_since_param(request.query_params.get("since"))
        except ValueError:
            return JSONResponse(
                {"error": "Query parameter 'since' must be an ISO-8601 timestamp"},
                status_code=422,
            )
        try:
            cards = await board.list_cards(
                status=status_q,
                privacy_scope=scope_q,
                since=since_dt,
                limit=limit,
            )
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse({"cards": cards}, headers={"Cache-Control": "no-store"})

    async def ui_board_create_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardCardCreateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            card = await board.create_card(req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_create",
            f"created board card {card.get('id', '')}",
            {"card_id": card.get("id")},
        )
        return JSONResponse({"ok": True, "card": card}, status_code=201)

    async def ui_board_get_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.get_card(card_id)
            canonical_id = str(card["id"])
            evidence_packs = await board.list_evidence_packs(canonical_id)
            events = await board.list_events(canonical_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"card": card, "evidence_packs": evidence_packs, "events": events},
            headers={"Cache-Control": "no-store"},
        )

    async def ui_board_patch_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardCardPatchRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.patch_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_patch",
            f"updated board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_delete_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            deleted = await board.delete_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        if not deleted:
            return JSONResponse({"error": "Board card not found"}, status_code=404)
        await _after_board_mutation(
            "board_delete",
            f"deleted board card {card_id}",
            {"card_id": card_id},
        )
        return JSONResponse({"ok": True, "deleted": True})

    async def ui_board_promote_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardPromoteRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.promote_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_promote",
            f"promoted board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_approve_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.approve_plan(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_approve_plan",
            f"approved plan for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_ship_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.ship_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_ship",
            f"approved shipping for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_request_changes(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardRequestChangesRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.request_changes(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_request_changes",
            f"requested changes on board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_replan_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardReplanRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.replan_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_replan",
            f"sent board card {card.get('id', card_id)} back for replan ({req.mode})",
            {"card_id": card.get("id", card_id), "mode": req.mode},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_park_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardParkRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.park_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_park",
            f"parked board card {card.get('id', card_id)} ({req.reason})",
            {"card_id": card.get("id", card_id), "reason": req.reason},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_resume_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.resume_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_resume",
            f"resumed board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_update_privacy_scope(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardPrivacyScopeUpdateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.update_privacy_scope(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_privacy_scope",
            f"updated privacy_scope for board card {card.get('id', card_id)} to {req.privacy_scope}",
            {"card_id": card.get("id", card_id), "privacy_scope": req.privacy_scope},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_reorder(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardReorderRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            cards = await board.reorder_backlog(req.ordered_ids, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_reorder",
            f"reordered {len(req.ordered_ids)} backlog card(s)",
            {"ordered_ids": req.ordered_ids},
        )
        return JSONResponse({"ok": True, "cards": cards})

    async def ui_board_validity_calibration(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            calibration = await board.get_validity_calibration()
        except Exception as exc:
            return _board_error_response(exc)
        payload = (
            calibration.model_dump(mode="json")
            if hasattr(calibration, "model_dump")
            else calibration
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    async def ui_board_merge_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardMergeRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        target_id = str(request.path_params["card_id"])
        effective_source = target_id if req.swap else req.source_id
        effective_target = req.source_id if req.swap else target_id
        try:
            card = await board.merge_cards(effective_source, effective_target, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_merge",
            f"merged board card {effective_source} into {card.get('id', effective_target)}",
            {
                "card_id": card.get("id", effective_target),
                "source_id": effective_source,
                "swapped": req.swap,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "card": card,
                "merged_source_id": effective_source,
                "swapped": req.swap,
            }
        )

    async def ui_board_verify_card_applicable(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardVerifyApplicableRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            result = await board.verify_card_applicable(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_verify_applicable",
            f"verified applicability of board card {result['card'].get('id', card_id)} ({result['outcome']})",
            {"card_id": result["card"].get("id", card_id), "outcome": result["outcome"]},
        )
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def ui_board_verify_all_cards(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardVerifyAllRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            result = await board.verify_all_cards(req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_verify_all",
            f"verified applicability of {result.get('checked', 0)} board card(s)",
            {"checked": result.get("checked", 0), "counts": result.get("counts", {})},
        )
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def ui_board_get_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            payload = await board.get_card_plan(card_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def ui_board_list_artifacts(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            artifacts = await board.list_card_artifacts(card_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"artifacts": artifacts, "count": len(artifacts)},
            headers=NO_STORE_HEADERS,
        )

    async def ui_board_read_artifact(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        name = str(request.path_params["name"])
        try:
            artifact = await board.read_card_artifact(card_id, name)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(artifact, headers=NO_STORE_HEADERS)

    async def ui_board_get_run(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        tail_raw = request.query_params.get("tail", "").strip()
        tail = 80
        if tail_raw:
            try:
                tail = max(1, min(int(tail_raw), 500))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'tail' must be an integer"},
                    status_code=422,
                )
        try:
            run_data = await board.get_card_run(card_id, tail=tail)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(run_data, headers=NO_STORE_HEADERS)

    async def ui_board_evidence_diff_html(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        pack_id = str(request.path_params["pack_id"])
        return await serve_evidence_diff_html(ctx, card_id, pack_id)

    return [
        Route("/ui", ui_page, methods=["GET"]),
        Route("/ui/app", ui_page, methods=["GET"]),
        Route("/ui/app/{path:path}", ui_page, methods=["GET"]),
        Route("/ui/assets/{path:path}", ui_asset, methods=["GET"]),
        Route("/ui/attachments/{attachment_id}", ui_attachment, methods=["GET"]),
        Route("/ui/overview", ui_overview, methods=["GET"]),
        Route("/ui/attention", ui_attention, methods=["GET"]),
        Route("/ui/pim", ui_pim, methods=["GET"]),
        Route("/ui/biofeedback", ui_biofeedback, methods=["GET"]),
        Route("/ui/biofeedback/log", ui_biofeedback_log, methods=["POST"]),
        Route("/ui/biofeedback/checkin", ui_biofeedback_checkin, methods=["POST"]),
        Route("/ui/capture", ui_capture, methods=["POST"]),
        Route("/ui/devices/{device_id}/action", ui_device_action, methods=["POST"]),
        Route("/ui/approvals/{approval_id}/plan", ui_approval_plan, methods=["GET"]),
        Route("/ui/events", ui_events, methods=["GET"]),
        Route("/ui/actions", ui_actions, methods=["POST"]),
        Route("/ui/presence", ui_presence, methods=["POST"]),
        Route("/ui/presence/dnd", ui_presence_dnd, methods=["POST"]),
        Route("/ui/presence/routing", ui_presence_routing, methods=["POST"]),
        Route(
            "/ui/telemetry/summary",
            ui_telemetry_summary,
            methods=["GET"],
        ),
        Route(
            "/ui/telemetry/turns/{call_id}/requests",
            ui_telemetry_turn_requests,
            methods=["GET"],
        ),
        Route(
            "/ui/sessions/live/dagu/{dag_name}/{run_id}",
            ui_session_live_dagu,
            methods=["GET"],
        ),
        Route(
            "/ui/sessions/live/rpc/{session_name}",
            ui_session_live_rpc,
            methods=["GET"],
        ),
        Route(
            "/ui/sessions/steer",
            ui_session_steer,
            methods=["POST"],
        ),
        Route(
            "/ui/sessions/abort",
            ui_session_abort,
            methods=["POST"],
        ),
        Route(
            "/ui/host/media",
            ui_host_media,
            methods=["POST"],
        ),
        Route("/ui/board/cards", ui_board_list_cards, methods=["GET"]),
        Route("/ui/board/cards", ui_board_create_card, methods=["POST"]),
        Route("/ui/board/reorder", ui_board_reorder, methods=["POST"]),
        Route("/ui/board/verify-all", ui_board_verify_all_cards, methods=["POST"]),
        Route(
            "/ui/board/validity-calibration",
            ui_board_validity_calibration,
            methods=["GET"],
        ),
        Route("/ui/board/cards/{card_id}", ui_board_get_card, methods=["GET"]),
        Route("/ui/board/cards/{card_id}", ui_board_patch_card, methods=["PATCH"]),
        Route("/ui/board/cards/{card_id}", ui_board_delete_card, methods=["DELETE"]),
        Route("/ui/board/cards/{card_id}/promote", ui_board_promote_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/approve-plan", ui_board_approve_plan, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/ship", ui_board_ship_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/request-changes",
            ui_board_request_changes,
            methods=["POST"],
        ),
        Route("/ui/board/cards/{card_id}/replan", ui_board_replan_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/park", ui_board_park_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/resume", ui_board_resume_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/privacy-scope",
            ui_board_update_privacy_scope,
            methods=["POST"],
        ),
        Route("/ui/board/cards/{card_id}/merge", ui_board_merge_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/verify-applicable",
            ui_board_verify_card_applicable,
            methods=["POST"],
        ),
        Route("/ui/board/cards/{card_id}/plan", ui_board_get_plan, methods=["GET"]),
        Route("/ui/board/cards/{card_id}/artifacts", ui_board_list_artifacts, methods=["GET"]),
        Route(
            "/ui/board/cards/{card_id}/artifacts/{name:path}",
            ui_board_read_artifact,
            methods=["GET"],
        ),
        Route("/ui/board/cards/{card_id}/run", ui_board_get_run, methods=["GET"]),
        Route(
            "/ui/board/cards/{card_id}/evidence/{pack_id}/diff.html",
            ui_board_evidence_diff_html,
            methods=["GET"],
        ),
    ]
