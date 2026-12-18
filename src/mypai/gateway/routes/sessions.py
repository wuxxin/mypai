"""Named gateway-managed RPC session control routes (/v1/sessions/*)."""

from __future__ import annotations

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.schemas import SessionSendRequest
from mypai.gateway.sessions import SessionDisabledError


def build_session_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/sessions lifecycle and messaging routes."""

    async def list_sessions(_request: Request) -> JSONResponse:
        items = (
            ctx.sessions.status()
            if ctx.sessions is not None
            else ([ctx.chat.status()] if ctx.chat is not None else [])
        )
        return JSONResponse({"sessions": items})

    async def get_session(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        if ctx.sessions is None:
            if ctx.chat is not None:
                chat_st = ctx.chat.status()
                if chat_st.get("name") == name:
                    return JSONResponse(chat_st)
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        item = ctx.sessions.get_status(name)
        if item is None:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        return JSONResponse(item)

    async def start_session(request: Request) -> JSONResponse:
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
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def stop_session(request: Request) -> JSONResponse:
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
            body = SessionSendRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            res = await ctx.sessions.send_session(
                name,
                message=body.message,
                mode=body.mode,
                wait_reply=body.wait_reply,
                timeout_s=float(body.timeout_seconds),
            )
            ctx.event_bus.publish("sessions", {"action": "send", "name": name})
            return JSONResponse(res)
        except KeyError:
            return JSONResponse({"error": f"Unknown session {name!r}"}, status_code=404)
        except SessionDisabledError as exc:
            return JSONResponse({"error": str(exc)}, status_code=409)
        except (RuntimeError, TimeoutError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def abort_session(request: Request) -> JSONResponse:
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
        Route("/v1/sessions/{name}/abort", abort_session, methods=["POST"]),
    ]
