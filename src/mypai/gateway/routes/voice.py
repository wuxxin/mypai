"""Authenticated WebSocket proxy for WebUI Voice Mode (WS /ui/voice/realtime).

Security invariants:
- Authenticates browser session cookie via ``UiAuthManager.validate_request_cookie()``
  BEFORE ``websocket.accept()``.
- Enforces strict same-origin ``Origin`` + ``Sec-Fetch-Site`` check BEFORE
  ``websocket.accept()`` (CSWSH defense; zero tokens exposed to browser JS).
- Optionally pauses connected phone media via GSConnect ``media_pause`` when
  ``config.voice.auto_pause_mobile_media`` is enabled.
- Injects concise read-only LifeOS/PIM/attention context into the initial
  upstream ``session.update`` sent to the configured loopback ``local-router`` realtime endpoint.
- Relays text and binary WebSocket frames bidirectionally with clean close propagation.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from contextlib import suppress
from typing import Any, cast
from urllib.parse import urlparse

from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route, WebSocketRoute
from starlette.websockets import WebSocket, WebSocketDisconnect

from mypai.defaults import DEFAULT_ROUTER_BASE_URL, normalize_router_base_url
from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.gateway.schemas import VoiceNoteIngestRequest, VoiceNoteSource
from mypai.prompts import load_prompt_asset

log = logging.getLogger(__name__)


def verify_ws_same_origin(websocket: WebSocket) -> tuple[bool, str]:
    """Enforce strict same-origin Origin & Sec-Fetch-Site check on WebSocket handshakes."""
    sec_fetch_site = websocket.headers.get("sec-fetch-site", "").strip().lower()
    origin = websocket.headers.get("origin", "").strip()

    if sec_fetch_site and sec_fetch_site != "same-origin":
        return False, f"Forbidden Sec-Fetch-Site: {sec_fetch_site}"

    if not origin:
        return False, "Missing Origin header for WebSocket handshake"

    parsed_origin = urlparse(origin)
    ws_url = websocket.url
    ws_scheme = (ws_url.scheme or "ws").lower()
    expected_scheme = "https" if ws_scheme in ("wss", "https") else "http"
    req_host = (ws_url.hostname or "").lower()
    req_port = ws_url.port or (443 if expected_scheme == "https" else 80)

    orig_scheme = (parsed_origin.scheme or "").lower()
    orig_host = (parsed_origin.hostname or "").lower()
    orig_port = parsed_origin.port or (443 if orig_scheme == "https" else 80)

    allowed_hosts = {req_host}
    if req_host in ("127.0.0.1", "localhost"):
        allowed_hosts.update(("127.0.0.1", "localhost"))

    if orig_scheme != expected_scheme or orig_host not in allowed_hosts or orig_port != req_port:
        return False, f"Cross-origin WebSocket rejected ({origin})"

    return True, ""


def resolve_realtime_upstream_url(router_base_url: str) -> str:
    """Convert a configured ``local-router`` HTTP(S) base URL into its ``ws(s)://.../v1/realtime`` URL."""
    raw = normalize_router_base_url(router_base_url or DEFAULT_ROUTER_BASE_URL)
    parsed = urlparse(raw)
    ws_scheme = "wss" if parsed.scheme == "https" else "ws"
    default_netloc = urlparse(DEFAULT_ROUTER_BASE_URL).netloc
    netloc = parsed.netloc or default_netloc
    path = parsed.path.rstrip("/")
    if not path.endswith("/v1"):
        path = f"{path}/v1"
    return f"{ws_scheme}://{netloc}{path}/realtime"


def _safe_ws_close_code(code: int | None) -> int:
    if isinstance(code, int) and (code == 1000 or 3000 <= code <= 4999):
        return code
    return 1000


def _resolve_desktop_bridge(ctx: GatewayContext) -> Any | None:
    direct = getattr(ctx, "desktop", None)
    if direct is not None:
        return direct
    routing = getattr(ctx, "routing", None)
    if routing is not None:
        return getattr(routing, "desktop_bridge", None)
    return None


async def _maybe_pause_mobile_media(ctx: GatewayContext) -> None:
    """Best-effort GSConnect ``media_pause`` when Voice Mode connects."""
    if not getattr(ctx.config.voice, "auto_pause_mobile_media", True):
        return
    desktop = _resolve_desktop_bridge(ctx)
    if desktop is None:
        return
    try:
        pause_fn = getattr(desktop, "pause_mobile_media", None)
        if callable(pause_fn):
            await pause_fn()
            return

        get_devices_fn = getattr(desktop, "get_devices", None)
        if not callable(get_devices_fn):
            return
        devices_payload = await get_devices_fn()
        if not isinstance(devices_payload, dict):
            return
        devices = devices_payload.get("devices")
        if not isinstance(devices, list):
            return

        action_fn = getattr(desktop, "device_action", None)
        post_fn = getattr(desktop, "_post", None)

        for dev in devices:
            if not isinstance(dev, dict):
                continue
            device_id = str(dev.get("id") or dev.get("device_id") or "").strip()
            if not device_id:
                continue
            connected = dev.get("connected", dev.get("reachable", True))
            if not connected:
                continue
            if callable(action_fn):
                await action_fn(device_id, action="media_pause")
            elif callable(post_fn):
                await post_fn(f"/v1/devices/{device_id}/action", {"action": "media_pause"})
    except Exception as exc:
        log.debug("Optional GSConnect media_pause skipped during voice connect: %s", exc)


async def _build_voice_context_instructions(ctx: GatewayContext) -> str:
    """Build concise read-only LifeOS/PIM & Attention context for initial ``session.update``."""
    parts: list[str] = [load_prompt_asset("voice-assistant.md")]
    context_bits: list[str] = []

    pim = getattr(ctx, "pim", None)
    if pim is not None:
        try:
            snap_obj: Any = None
            ui_snap_fn = getattr(pim, "ui_snapshot", None)
            summary_fn = getattr(pim, "summary", None)
            if callable(ui_snap_fn):
                snap_obj = ui_snap_fn()
            elif callable(summary_fn):
                snap_obj = summary_fn()
            if snap_obj is not None:
                snap = (
                    snap_obj.model_dump()
                    if hasattr(snap_obj, "model_dump")
                    else (snap_obj if isinstance(snap_obj, dict) else {})
                )
                if snap.get("configured"):
                    raw_cal = snap.get("calendar")
                    cal: dict[str, Any] = raw_cal if isinstance(raw_cal, dict) else {}
                    raw_today = cal.get("today")
                    today_events: list[Any] = raw_today if isinstance(raw_today, list) else []
                    today_count = (
                        len(today_events)
                        if "calendar" in snap
                        else int(snap.get("today_event_count") or 0)
                    )
                    raw_mail = snap.get("mail")
                    mail: dict[str, Any] = raw_mail if isinstance(raw_mail, dict) else {}
                    raw_unread = (
                        mail.get("unread_count")
                        if "unread_count" in mail
                        else snap.get("unread_count")
                    )
                    unread_mail = int(raw_unread or 0)
                    pim_line = f"PIM today: {today_count} event(s), {unread_mail} unread email(s)"
                    if snap.get("in_meeting"):
                        active = snap.get("active_event")
                        active_title = (
                            str(active.get("title") or "").strip()
                            if isinstance(active, dict)
                            else ""
                        )
                        pim_line += (
                            f"; currently in meeting ({active_title})"
                            if active_title
                            else "; currently in a meeting"
                        )
                    next_ev = snap.get("next_event")
                    next_mins = snap.get("next_event_in_minutes")
                    if isinstance(next_ev, dict) and next_ev.get("title"):
                        next_title = str(next_ev["title"]).strip()[:80]
                        if next_mins is not None:
                            pim_line += f"; next event '{next_title}' in {next_mins}m"
                        else:
                            pim_line += f"; next event '{next_title}'"
                    elif next_mins is not None:
                        pim_line += f"; next event in {next_mins}m"
                    context_bits.append(pim_line + ".")
        except Exception as exc:
            log.debug("Could not read PIM context for voice session: %s", exc)

    open_approvals = 0
    open_asks = 0
    try:
        if ctx.approvals is not None and hasattr(ctx.approvals, "list_open_approvals"):
            approvals = await ctx.approvals.list_open_approvals()
            open_approvals = len(approvals) if isinstance(approvals, list) else 0
    except Exception:
        pass
    try:
        if ctx.asks is not None and hasattr(ctx.asks, "list_open_asks"):
            asks = await ctx.asks.list_open_asks()
            open_asks = len(asks) if isinstance(asks, list) else 0
    except Exception:
        pass

    attention_total = open_approvals + open_asks
    if attention_total > 0:
        context_bits.append(
            f"Attention queue: {attention_total} pending item(s) "
            f"({open_approvals} approval(s), {open_asks} question(s))."
        )

    if context_bits:
        parts.append("Read-only live context: " + " ".join(context_bits))
    return "\n".join(parts)


async def _default_upstream_connect(url: str) -> Any:
    """Open loopback WebSocket client connection to ``local-router`` ``/v1/realtime``."""
    from websockets.asyncio.client import connect as ws_connect

    return await ws_connect(
        url,
        open_timeout=5.0,
        close_timeout=2.0,
        max_size=16 * 1024 * 1024,
    )


def voice_routes(
    ctx: GatewayContext,
    *,
    upstream_connect: Callable[[str], Any] | None = None,
) -> list[Route | WebSocketRoute]:
    """Build authenticated WebSocket proxy routes for WebUI Voice Mode (WS /ui/voice/realtime)."""
    connector = upstream_connect or _default_upstream_connect

    async def ui_voice_realtime(websocket: WebSocket) -> None:
        # 1. Fail-closed pre-accept checks: feature flags, cookie auth, and strict same-origin Origin
        if not ctx.config.ui.enabled or not ctx.config.voice.enabled or not ctx.ui_auth.configured:
            await websocket.close(code=1008)
            return

        session = await ctx.ui_auth.validate_request_cookie(cast(Any, websocket))
        if session is None:
            await websocket.close(code=1008)
            return

        origin_ok, reason = verify_ws_same_origin(websocket)
        if not origin_ok:
            log.warning("Rejected /ui/voice/realtime handshake: %s", reason)
            await websocket.close(code=1008)
            return

        # 2. Handshake accepted — pause phone media & open loopback upstream WS
        await websocket.accept()
        await _maybe_pause_mobile_media(ctx)

        upstream_url = resolve_realtime_upstream_url(ctx.config.router_base_url)
        try:
            upstream = await connector(upstream_url)
        except Exception as exc:
            log.warning("Could not connect to upstream realtime voice %s: %s", upstream_url, exc)
            with suppress(Exception):
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "error",
                            "error": {
                                "type": "upstream_unavailable",
                                "message": f"Realtime voice backend unavailable: {exc}",
                            },
                        }
                    )
                )
            with suppress(Exception):
                await websocket.close(code=1011)
            return

        # 3. Send initial session.update with voice defaults + read-only PIM/attention context
        try:
            instructions = await _build_voice_context_instructions(ctx)
            init_update = {
                "type": "session.update",
                "session": {
                    "voice": ctx.config.voice.default_voice,
                    "language": ctx.config.voice.default_language,
                    "instructions": instructions,
                },
            }
            await upstream.send(json.dumps(init_update, ensure_ascii=False))
        except Exception as exc:
            log.warning("Failed sending initial voice session.update: %s", exc)
            with suppress(Exception):
                await upstream.close(code=1011)
            with suppress(Exception):
                await websocket.close(code=1011)
            return

        # 4. Bidirectional frame relay with clean close propagation
        client_close_code: int | None = None
        upstream_close_code: int | None = None

        async def client_to_upstream() -> None:
            nonlocal client_close_code
            try:
                while True:
                    msg = await websocket.receive()
                    msg_type = msg.get("type")
                    if msg_type == "websocket.disconnect":
                        client_close_code = _safe_ws_close_code(msg.get("code"))
                        return
                    if msg.get("text") is not None:
                        await upstream.send(msg["text"])
                    elif msg.get("bytes") is not None:
                        await upstream.send(msg["bytes"])
            except WebSocketDisconnect as exc:
                client_close_code = _safe_ws_close_code(exc.code)
            except Exception as exc:
                log.debug("Voice client->upstream relay ended: %s", exc)
                client_close_code = 1000

        async def upstream_to_client() -> None:
            nonlocal upstream_close_code
            try:
                async for frame in upstream:
                    if isinstance(frame, str):
                        await websocket.send_text(frame)
                    elif isinstance(frame, (bytes, bytearray)):
                        await websocket.send_bytes(bytes(frame))
                upstream_close_code = _safe_ws_close_code(getattr(upstream, "close_code", 1000))
            except Exception as exc:
                log.debug("Voice upstream->client relay ended: %s", exc)
                upstream_close_code = _safe_ws_close_code(getattr(upstream, "close_code", 1000))

        t_c2u = asyncio.create_task(client_to_upstream())
        t_u2c = asyncio.create_task(upstream_to_client())
        try:
            done, pending = await asyncio.wait(
                {t_c2u, t_u2c},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await asyncio.gather(*pending, return_exceptions=True)
            # Re-read any finished exception cleanly so nothing logs unhandled task errors
            for task in done:
                with suppress(Exception):
                    task.result()
        finally:
            if client_close_code is not None:
                with suppress(Exception):
                    await upstream.close(code=_safe_ws_close_code(client_close_code))
            else:
                with suppress(Exception):
                    await upstream.close(code=1000)
                with suppress(Exception):
                    await websocket.close(code=_safe_ws_close_code(upstream_close_code))

    _VALID_VN_SOURCES: frozenset[str] = frozenset({"syncthing", "desktop", "signal", "ui", "api"})

    def _resolve_voice_note_router(request: Request) -> Any:
        if ctx.voice_notes is not None:
            return ctx.voice_notes
        state_router = getattr(request.app.state, "voice_notes", None)
        if state_router is not None:
            return state_router
        return ctx.get_voice_note_router()

    async def _handle_voice_note_ingest(
        request: Request,
        *,
        default_source: VoiceNoteSource,
    ) -> Response:
        vn_router = _resolve_voice_note_router(request)
        content_type = request.headers.get("content-type", "").lower()

        if content_type.startswith("multipart/form-data"):
            try:
                form = await request.form()
            except Exception as exc:
                return JSONResponse(
                    {"error": f"Invalid multipart upload: {exc}"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
            upload: UploadFile | None = None
            candidate = form.get("file")
            if isinstance(candidate, UploadFile):
                upload = candidate
            else:
                for val in form.values():
                    if isinstance(val, UploadFile):
                        upload = val
                        break
            if upload is None:
                return JSONResponse(
                    {"error": "Multipart form field 'file' is required"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
            max_bytes = ctx.config.max_attachment_bytes
            chunks: list[bytes] = []
            total_read = 0
            while True:
                chunk = await upload.read(65536)
                if not chunk:
                    break
                total_read += len(chunk)
                if total_read > max_bytes:
                    return JSONResponse(
                        {"error": f"Audio file exceeds max size ({max_bytes} bytes)"},
                        status_code=413,
                        headers=NO_STORE_HEADERS,
                    )
                chunks.append(chunk)
            audio_bytes = b"".join(chunks)
            if not audio_bytes:
                return JSONResponse(
                    {"error": "Uploaded audio file is empty"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
            raw_source = str(form.get("source") or default_source).strip().lower()
            eff_source: VoiceNoteSource = (
                cast(VoiceNoteSource, raw_source)
                if raw_source in _VALID_VN_SOURCES
                else default_source
            )
            raw_lang = str(form.get("language") or "").strip() or None
            raw_cue = str(form.get("signal_explicit_cue_only") or "").strip().lower()
            cue_override: bool | None = (
                True
                if raw_cue in ("1", "true", "yes")
                else (False if raw_cue in ("0", "false", "no") else None)
            )
            try:
                outcome = await vn_router.ingest_audio_bytes(
                    audio_bytes,
                    filename=upload.filename or "voice-note.wav",
                    mime_type=upload.content_type or "audio/wav",
                    source=eff_source,
                    language=raw_lang,
                    signal_explicit_cue_only=cue_override,
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS)
            except Exception as exc:
                log.warning("Voice note audio ingestion failed: %s", exc, exc_info=True)
                return JSONResponse(
                    {"error": f"Voice note ingestion failed: {exc}"},
                    status_code=502,
                    headers=NO_STORE_HEADERS,
                )
            return JSONResponse(
                outcome.model_dump(mode="json"),
                status_code=201 if outcome.auto_filed else 200,
                headers=NO_STORE_HEADERS,
            )

        try:
            raw_body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS)

        if "audio_path" in raw_body and raw_body.get("audio_path"):
            return JSONResponse(
                {
                    "error": (
                        "audio_path is not accepted over HTTP; send transcript, attachment_id, "
                        "or multipart audio upload"
                    )
                },
                status_code=400,
                headers=NO_STORE_HEADERS,
            )

        if "source" not in raw_body:
            raw_body = {**raw_body, "source": default_source}
        try:
            req = VoiceNoteIngestRequest.model_validate(raw_body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS)

        try:
            outcome = await vn_router.ingest(req)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=403, headers=NO_STORE_HEADERS)
        except FileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404, headers=NO_STORE_HEADERS)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503, headers=NO_STORE_HEADERS)
        except Exception as exc:
            log.warning("Voice note ingestion failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Voice note ingestion failed: {exc}"},
                status_code=502,
                headers=NO_STORE_HEADERS,
            )

        return JSONResponse(
            outcome.model_dump(mode="json"),
            status_code=201 if outcome.auto_filed else 200,
            headers=NO_STORE_HEADERS,
        )

    async def v1_voice_notes(request: Request) -> Response:
        return await _handle_voice_note_ingest(request, default_source="api")

    async def ui_voice_notes(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        resp = await _handle_voice_note_ingest(request, default_source="ui")
        if ctx.presence is not None and resp.status_code < 400:
            ctx.presence.record_interaction("desktop")
        return resp

    return [
        WebSocketRoute("/ui/voice/realtime", ui_voice_realtime),
        Route("/v1/voice-notes", v1_voice_notes, methods=["POST"]),
        Route("/ui/voice-notes", ui_voice_notes, methods=["POST"]),
    ]


build_voice_routes = voice_routes

__all__ = [
    "build_voice_routes",
    "resolve_realtime_upstream_url",
    "verify_ws_same_origin",
    "voice_routes",
]
