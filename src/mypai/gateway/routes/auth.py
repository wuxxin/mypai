"""Authentication routes for WebUI (/ui/login, /ui/auth, /ui/session, /ui/logout, /v1/ui/tickets)."""

from __future__ import annotations

import json
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from mypai.gateway.context import UI_LOGIN_CSP, GatewayContext
from mypai.gateway.schemas import UiSessionResponse
from mypai.gateway.ui_auth import sanitize_next_path
from mypai.gateway.ui_login import render_login_page
from mypai.rpc.process import iso_utc


def build_auth_routes(ctx: GatewayContext) -> list[Route]:
    """Build UI login, logout, ticket exchange, and bridge ticket-mint routes."""

    login_headers = {
        **ctx.ui_sec_headers,
        "Content-Security-Policy": UI_LOGIN_CSP,
        # Chromium/WebView sends `Origin: null` on form POSTs from `no-referrer` documents;
        # `same-origin` leaks zero external referrers while preserving real `Origin` for verify_same_origin().
        "Referrer-Policy": "same-origin",
    }

    async def ui_login_get(request: Request) -> Response:
        if not ctx.config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not ctx.ui_auth.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        next_path = sanitize_next_path(request.query_params.get("next"))
        err_code = request.query_params.get("error", "").strip()
        err_msg = (
            "Your launch ticket expired or was already used — please sign in."
            if err_code == "ticket_expired"
            else None
        )
        return HTMLResponse(
            render_login_page(
                error=err_msg,
                next_path=next_path,
                default_username=ctx.ui_auth.username,
            ),
            headers=login_headers,
        )

    async def ui_login_post(request: Request) -> Response:
        if not ctx.config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not ctx.ui_auth.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        if request.headers.get("origin") or request.headers.get("sec-fetch-site"):
            origin_ok, origin_reason = ctx.ui_auth.verify_same_origin(request)
            if not origin_ok:
                return JSONResponse({"error": origin_reason}, status_code=403)
        content_type = request.headers.get("content-type", "").lower()
        username = ""
        password = ""
        next_path = "/ui"
        if "application/json" in content_type:
            try:
                body = await request.json()
                if isinstance(body, dict):
                    username = str(body.get("username") or "")
                    password = str(body.get("password") or "")
                    next_path = sanitize_next_path(str(body.get("next") or "/ui"))
            except Exception:
                return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        else:
            form = await request.form()
            username = str(form.get("username") or "")
            password = str(form.get("password") or "")
            next_path = sanitize_next_path(str(form.get("next") or "/ui"))

        if not ctx.ui_auth.verify_credentials(username, password):
            if "application/json" in content_type:
                return JSONResponse({"error": "Invalid credentials"}, status_code=401)
            return HTMLResponse(
                render_login_page(
                    error="Invalid username or password.",
                    next_path=next_path,
                    default_username=ctx.ui_auth.username,
                ),
                status_code=401,
                headers=login_headers,
            )

        raw_token, session = await ctx.ui_auth.create_session(auth_method="password")
        await ctx.log_ui_mutation("login", f"UI login via password ({ctx.ui_auth.username})")
        if "application/json" in content_type:
            resp: Response = JSONResponse(
                {"ok": True, "csrf_token": session.csrf_token, "next": next_path},
                headers=ctx.ui_sec_headers,
            )
        else:
            resp = RedirectResponse(url=next_path, status_code=303, headers=ctx.ui_sec_headers)
        ctx.ui_auth.set_session_cookie(resp, raw_token)
        return resp

    async def ui_auth_ticket(request: Request) -> Response:
        if not ctx.config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not ctx.ui_auth.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        ticket = request.query_params.get("ticket", "")
        next_path = ctx.ui_auth.consume_ticket(ticket)
        if next_path is None:
            accept = request.headers.get("accept", "")
            if "text/html" in accept:
                return RedirectResponse(
                    url="/ui/login?error=ticket_expired",
                    status_code=303,
                    headers=ctx.ui_sec_headers,
                )
            return JSONResponse(
                {"error": "Invalid or expired launch ticket"},
                status_code=401,
                headers=ctx.ui_sec_headers,
            )
        raw_token, _session = await ctx.ui_auth.create_session(auth_method="ticket")
        await ctx.log_ui_mutation("login", "UI login via desktop-bridge one-time ticket")
        resp = RedirectResponse(url=next_path, status_code=303, headers=ctx.ui_sec_headers)
        ctx.ui_auth.set_session_cookie(resp, raw_token)
        return resp

    async def ui_session(request: Request) -> Response:
        session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None or session is None:
            return err or JSONResponse({"error": "UI authentication required"}, status_code=401)
        payload = UiSessionResponse(
            ok=True,
            username=ctx.ui_auth.username,
            csrf_token=session.csrf_token,
            auth_method=session.auth_method,
            expires_at=iso_utc(session.expires_at) or session.expires_at.isoformat(),
        )
        return JSONResponse(
            payload.model_dump(mode="json"),
            headers=ctx.ui_sec_headers,
        )

    async def ui_logout(request: Request) -> Response:
        session, err = await ctx.require_ui_mutation(request)
        if err is not None or session is None:
            return err or JSONResponse({"error": "Unauthorized"}, status_code=401)
        await ctx.ui_auth.revoke_session(session.session_hash)
        await ctx.log_ui_mutation("logout", "UI session signed out")
        resp = JSONResponse({"ok": True}, headers=ctx.ui_sec_headers)
        ctx.ui_auth.clear_session_cookie(resp)
        return resp

    async def create_ui_ticket(request: Request) -> JSONResponse:
        principal_verified = bool(getattr(request.state, "principal_verified", False))
        caller_role = str(getattr(request.state, "caller_role", "") or "").strip().lower()
        if not principal_verified or (caller_role and caller_role != "desktop-bridge"):
            return JSONResponse(
                {"error": "Ticket minting requires verified token:desktop-bridge"},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )
        if not ctx.config.ui.enabled:
            return JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not ctx.ui_auth.configured:
            return JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        next_path = "/ui"
        try:
            raw_body = await request.body()
            if raw_body.strip():
                parsed = json.loads(raw_body)
                if isinstance(parsed, dict) and isinstance(parsed.get("next"), str):
                    next_path = parsed["next"]
        except Exception:
            return JSONResponse({"error": "Invalid JSON body"}, status_code=400)
        token, safe_next, ttl = ctx.ui_auth.mint_ticket(next_path)
        base_url = f"http://{ctx.config.host}:{ctx.config.port}"
        launch_url = f"{base_url}/ui/auth?{urlencode({'ticket': token})}"
        return JSONResponse(
            {
                "ok": True,
                "ticket": token,
                "url": launch_url,
                "next": safe_next,
                "expires_in": ttl,
            },
            headers={"Cache-Control": "no-store"},
        )

    return [
        Route("/ui/login", ui_login_get, methods=["GET"]),
        Route("/ui/login", ui_login_post, methods=["POST"]),
        Route("/ui/auth", ui_auth_ticket, methods=["GET"]),
        Route("/ui/session", ui_session, methods=["GET"]),
        Route("/ui/logout", ui_logout, methods=["POST"]),
        Route("/v1/ui/tickets", create_ui_ticket, methods=["POST"]),
    ]
