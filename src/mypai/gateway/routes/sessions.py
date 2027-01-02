"""Named gateway-managed RPC session control routes (/v1/sessions/*)."""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.role_auth import is_cloud_restricted, is_reserved_principal_sender
from mypai.gateway.rpc_session_base import parent_call_scope
from mypai.gateway.schemas import SessionSendRequest
from mypai.gateway.sessions import SessionDisabledError, sanitize_peer_sender
from mypai.gateway.telemetry import sanitize_call_id
from mypai.gateway.watchdog import SessionKindClass, enrich_session_status
from mypai.privacy import contains_private_path_cue, is_private_path

_PRIVATE_SESSION_NAMES: frozenset[str] = frozenset({"principal-chat", "lifeos-ops"})


def _is_private_session(name: str, status: dict[str, Any] | None = None) -> bool:
    if name.strip().lower() in _PRIVATE_SESSION_NAMES:
        return True
    if isinstance(status, dict):
        cwd = status.get("cwd")
        if isinstance(cwd, str) and is_private_path(cwd):
            return True
    return False


def _redact_session_for_cloud(item: dict[str, Any]) -> dict[str, Any]:
    out = dict(item)
    name = str(out.get("name") or "")
    stitle = out.get("session_title")
    is_priv = _is_private_session(name, out) or (
        isinstance(stitle, str) and contains_private_path_cue(stitle) is not None
    )
    if is_priv:
        out["cwd"] = None
        out["session_title"] = None
        if "session_file" in out:
            out["session_file"] = None
    return out


def _caller_role(request: Request) -> str:
    raw = getattr(request.state, "caller_role", None)
    return str(raw).strip().lower() if isinstance(raw, str) else ""


def build_session_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/sessions lifecycle and messaging routes."""

    async def list_sessions(request: Request) -> JSONResponse:
        raw_items = (
            ctx.sessions.status()
            if ctx.sessions is not None
            else ([ctx.chat.status()] if ctx.chat is not None else [])
        )
        items = [
            enrich_session_status(item, session_class=SessionKindClass.NAMED_PERSISTENT)
            for item in raw_items
        ]
        if is_cloud_restricted(request):
            items = [_redact_session_for_cloud(item) for item in items]
        return JSONResponse({"sessions": items})

    async def get_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        cloud_restricted = is_cloud_restricted(request)
        if ctx.sessions is None:
            if ctx.chat is not None:
                chat_st = ctx.chat.status()
                if chat_st.get("name") == name:
                    enriched = enrich_session_status(
                        chat_st, session_class=SessionKindClass.NAMED_PERSISTENT
                    )
                    return JSONResponse(
                        _redact_session_for_cloud(enriched) if cloud_restricted else enriched
                    )
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        item = ctx.sessions.get_status(name)
        if item is None:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        enriched = enrich_session_status(item, session_class=SessionKindClass.NAMED_PERSISTENT)
        return JSONResponse(_redact_session_for_cloud(enriched) if cloud_restricted else enriched)

    async def start_session(request: Request) -> JSONResponse:
        if _caller_role(request) not in ("admin", "coordinator"):
            return JSONResponse(
                {"error": "Session lifecycle route requires admin or coordinator role token"},
                status_code=403,
            )
        name = request.path_params["name"]
        if ctx.sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await ctx.sessions.start_session(name)
            ctx.event_bus.publish(
                "sessions",
                {"action": "start", "name": name, "status": res.get("state")},
            )
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def stop_session(request: Request) -> JSONResponse:
        if _caller_role(request) not in ("admin", "coordinator"):
            return JSONResponse(
                {"error": "Session lifecycle route requires admin or coordinator role token"},
                status_code=403,
            )
        name = request.path_params["name"]
        if ctx.sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await ctx.sessions.stop_session(name, reason="api")
            ctx.event_bus.publish(
                "sessions",
                {"action": "stop", "name": name, "status": res.get("state")},
            )
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)

    async def send_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if ctx.sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            raw_payload = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
        if not isinstance(raw_payload, dict):
            return JSONResponse({"error": "Request body must be a JSON object"}, status_code=422)
        try:
            body = SessionSendRequest.model_validate(raw_payload)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        raw_parent_hdr = request.headers.get("x-mypai-parent-call-id")
        raw_parent_body = raw_payload.get("parent_call_id")
        raw_parent = (
            raw_parent_hdr.strip()
            if isinstance(raw_parent_hdr, str) and raw_parent_hdr.strip()
            else (
                raw_parent_body.strip()
                if isinstance(raw_parent_body, str) and raw_parent_body.strip()
                else None
            )
        )
        parent_call_id: str | None = None
        if raw_parent is not None:
            parent_call_id = sanitize_call_id(raw_parent)
            if parent_call_id is None:
                return JSONResponse(
                    {"error": "Invalid parent_call_id (must match ^[A-Za-z0-9._:-]{1,128}$)"},
                    status_code=422,
                )
        raw_hdr_sender = request.headers.get("x-mypai-peer-sender")
        hdr_sender = sanitize_peer_sender(raw_hdr_sender)
        body_sender = sanitize_peer_sender(body.sender)
        eff_sender = hdr_sender or body_sender or "api"
        principal_verified = bool(getattr(request.state, "principal_verified", False))
        if not principal_verified and any(
            is_reserved_principal_sender(cand)
            for cand in (raw_hdr_sender, hdr_sender, body.sender, body_sender, eff_sender)
        ):
            return JSONResponse(
                {"error": "Sender prefix 'principal:' requires verified token:desktop-bridge"},
                status_code=403,
            )
        try:
            with parent_call_scope(parent_call_id):
                res = await ctx.sessions.send_session(
                    name,
                    message=body.message,
                    mode=body.mode,
                    wait_reply=body.wait_reply,
                    timeout_s=float(body.timeout_seconds),
                    sender=eff_sender,
                    principal_verified=principal_verified,
                )
            ctx.event_bus.publish(
                "sessions",
                {
                    "action": "send",
                    "name": name,
                    "turn_id": res.get("turn_id"),
                    "status": res.get("status"),
                    **({"parent_call_id": parent_call_id} if parent_call_id else {}),
                },
            )
            status_code = 202 if res.get("status") == "running" else 200
            return JSONResponse(res, status_code=status_code)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403)
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (RuntimeError, TimeoutError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def list_session_turns(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if is_cloud_restricted(request):
            status = ctx.sessions.get_status(name) if ctx.sessions is not None else None
            if _is_private_session(name, status):
                return JSONResponse(
                    {
                        "error": (
                            f"Reading turns for private session {name!r} is denied "
                            "for cloud-restricted tokens"
                        )
                    },
                    status_code=403,
                )
        if ctx.sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        raw_limit = request.query_params.get("limit", "20")
        try:
            limit = max(1, min(int(raw_limit), 100))
        except ValueError:
            return JSONResponse({"error": f"Invalid limit {raw_limit!r}"}, status_code=422)
        try:
            turns = ctx.sessions.list_turns(name, limit=limit)
            return JSONResponse({"session": name, "turns": turns})
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)

    async def get_session_turn(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        turn_id = request.path_params["turn_id"]
        if is_cloud_restricted(request):
            status = ctx.sessions.get_status(name) if ctx.sessions is not None else None
            if _is_private_session(name, status):
                return JSONResponse(
                    {
                        "error": (
                            f"Reading turns for private session {name!r} is denied "
                            "for cloud-restricted tokens"
                        )
                    },
                    status_code=403,
                )
        if ctx.sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            turn = ctx.sessions.get_turn(name, turn_id)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        if turn is None:
            return JSONResponse(
                {"error": f"Unknown turn {turn_id!r} for session {name!r}"},
                status_code=404,
            )
        return JSONResponse(turn)

    async def abort_session(request: Request) -> JSONResponse:
        if _caller_role(request) not in ("admin", "coordinator"):
            return JSONResponse(
                {"error": "Session lifecycle route requires admin or coordinator role token"},
                status_code=403,
            )
        name = request.path_params["name"]
        if ctx.sessions is None:
            return JSONResponse({"error": "Session manager not configured"}, status_code=503)
        try:
            res = await ctx.sessions.abort_session(name)
            ctx.event_bus.publish("sessions", {"action": "abort", "name": name})
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)

    return [
        Route("/v1/sessions", list_sessions, methods=["GET"]),
        Route("/v1/sessions/{name}", get_session, methods=["GET"]),
        Route("/v1/sessions/{name}/start", start_session, methods=["POST"]),
        Route("/v1/sessions/{name}/stop", stop_session, methods=["POST"]),
        Route("/v1/sessions/{name}/send", send_session, methods=["POST"]),
        Route("/v1/sessions/{name}/turns", list_session_turns, methods=["GET"]),
        Route("/v1/sessions/{name}/turns/{turn_id}", get_session_turn, methods=["GET"]),
        Route("/v1/sessions/{name}/abort", abort_session, methods=["POST"]),
    ]
