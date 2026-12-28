"""Unified MCP control-plane bridge routes for ``mypai-gateway``.

Exposes:
- ``GET /v1/mcp/capabilities``: server-computed role-gated MCP tool surface
- ``/v1/peers/*``: Gateway-owned persistent ``daemon.sock`` mesh & named-session peer operations
- ``/v1/media/*``: Gateway-mediated ``local-router`` media, local ``xberg`` extraction,
  and ``mypai-desktop-bridge`` desktop sound / MPRIS control (keeping ``mypai-gateway``
  strictly ``audio: false`` and ``dbus: false``)
"""

from __future__ import annotations

import base64
import binascii
import logging
import tempfile
from pathlib import Path
from typing import Any, Literal

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.defaults import DEFAULT_TTS_VOICE
from mypai.gateway.context import GatewayContext
from mypai.gateway.mesh_client import (
    GatewayMeshHub,
    PeerError,
    normalize_peer_role,
)
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.mcp.local_tools import (
    ALLOWED_AUDIO_FORMATS,
    ALLOWED_CONTENT_FORMATS,
    DEFAULT_DOCUMENT_MAX_CHARS,
    DEFAULT_LOCAL_EMBED_MODEL,
    DEFAULT_LOCAL_IMAGE_MODEL,
    DEFAULT_LOCAL_STT_MODEL,
    DEFAULT_LOCAL_TTS_MODEL,
    MAX_AUDIO_BYTES,
    LocalMediaClient,
)
from mypai.mcp.peers.policy import SESSION_ADDR_RE, Role

log = logging.getLogger(__name__)

# Canonical unified MCP tool groups (35 tools total)
MINIMAL_PRINCIPAL_IO_TOOLS: tuple[str, ...] = (
    "principal_inform",
    "principal_ask_question",
    "principal_gateway_health",
)
EXTENDED_PRINCIPAL_IO_TOOLS: tuple[str, ...] = (
    "principal_request_approval",
    "principal_list_approvals",
    "principal_react",
)
MEDIA_TOOLS: tuple[str, ...] = (
    "list_media_models",
    "transcribe_audio",
    "speak_text",
    "embed_text",
    "generate_image",
    "extract_document",
)
BOARD_TOOLS: tuple[str, ...] = (
    "board_list",
    "board_get",
    "board_create",
    "board_update",
    "board_action",
    "board_merge",
    "board_plan",
)
PEER_READ_SEND_TOOLS: tuple[str, ...] = (
    "peers_policy",
    "list_peers",
    "read_inbox",
    "send_peer",
)
PEER_MANAGE_TOOLS: tuple[str, ...] = (
    "start_peer",
    "abort_peer",
    "stop_peer",
)
WORKFLOW_READ_EXEC_TOOLS: tuple[str, ...] = (
    "dagu_read",
    "dagu_watch",
    "dagu_execute",
)
WORKFLOW_CHANGE_TOOLS: tuple[str, ...] = ("dagu_change",)
DESKTOP_MEDIA_TOOLS: tuple[str, ...] = (
    "desktop_play_sound",
    "desktop_mpris",
)
PRIVILEGED_TOOLS: tuple[str, ...] = ("privileged_run",)
SYSTEM_ADMIN_TOOLS: tuple[str, ...] = (
    "gateway_system_upgrade",
    "gateway_system_restart",
)

ALL_UNIFIED_MCP_TOOLS: tuple[str, ...] = tuple(
    sorted(
        {
            *MINIMAL_PRINCIPAL_IO_TOOLS,
            *EXTENDED_PRINCIPAL_IO_TOOLS,
            *MEDIA_TOOLS,
            *BOARD_TOOLS,
            *PEER_READ_SEND_TOOLS,
            *PEER_MANAGE_TOOLS,
            *WORKFLOW_READ_EXEC_TOOLS,
            *WORKFLOW_CHANGE_TOOLS,
            *DESKTOP_MEDIA_TOOLS,
            *PRIVILEGED_TOOLS,
            *SYSTEM_ADMIN_TOOLS,
        }
    )
)

ALLOWED_MPRIS_ACTIONS: tuple[str, ...] = (
    "play_pause",
    "play",
    "pause",
    "next",
    "previous",
    "status",
    "rescan",
)
MprisAction = Literal["play_pause", "play", "pause", "next", "previous", "status", "rescan"]


def compute_mcp_tool_surface(
    role: str | None,
    *,
    ephemeral: bool = False,
) -> dict[str, Any]:
    """Compute the exact server-side role-gated MCP tool surface for ``bin/mypai-mcp``.

    Rules (fail-closed):
    - Unknown/missing role falls back to ``"limited"``.
    - ``limited`` OR ``ephemeral=True`` exposes minimal inform/ask/health + media only
      (strips all workflow, board, peer, desktop, privileged, and system tools).
    - ``peer`` adds approvals/react, Work Board, peer read/send, workflow read/watch/execute,
      and ``privileged_run`` (strips peer start/abort/stop, ``dagu_change``, desktop sound/MPRIS,
      and ``gateway_system_*``).
    - ``coordinator`` adds peer start/abort/stop, ``dagu_change``, and desktop sound/MPRIS
      (strips ``gateway_system_*``).
    - ``admin`` exposes all 35 tools including ``gateway_system_{upgrade,restart}``.
    """
    effective_role: Role = normalize_peer_role(role)
    is_ephemeral = bool(ephemeral)

    principal_io: list[str] = list(MINIMAL_PRINCIPAL_IO_TOOLS)
    media: list[str] = list(MEDIA_TOOLS)
    board: list[str] = []
    peers: list[str] = []
    workflows: list[str] = []
    desktop: list[str] = []
    privileged: list[str] = []
    system: list[str] = []

    if not is_ephemeral and effective_role in ("peer", "coordinator", "admin"):
        principal_io.extend(EXTENDED_PRINCIPAL_IO_TOOLS)
        board.extend(BOARD_TOOLS)
        peers.extend(PEER_READ_SEND_TOOLS)
        workflows.extend(WORKFLOW_READ_EXEC_TOOLS)
        privileged.extend(PRIVILEGED_TOOLS)

    if not is_ephemeral and effective_role in ("coordinator", "admin"):
        peers.extend(PEER_MANAGE_TOOLS)
        workflows.extend(WORKFLOW_CHANGE_TOOLS)
        desktop.extend(DESKTOP_MEDIA_TOOLS)

    if not is_ephemeral and effective_role == "admin":
        system.extend(SYSTEM_ADMIN_TOOLS)

    tools = sorted(
        {
            *principal_io,
            *board,
            *peers,
            *workflows,
            *media,
            *desktop,
            *privileged,
            *system,
        }
    )
    allowed_set = set(tools)
    denied_tools = [t for t in ALL_UNIFIED_MCP_TOOLS if t not in allowed_set]
    groups = {
        "principal_io": sorted(principal_io),
        "board": sorted(board),
        "peers": sorted(peers),
        "workflows": sorted(workflows),
        "media": sorted(media),
        "desktop": sorted(desktop),
        "privileged": sorted(privileged),
        "system": sorted(system),
    }
    return {
        "role": effective_role,
        "effective_role": "limited" if is_ephemeral else effective_role,
        "ephemeral": is_ephemeral,
        "tools": tools,
        "tool_count": len(tools),
        "groups": groups,
        "categories": groups,
        "denied_tools": denied_tools,
        "can_system_ops": not is_ephemeral and effective_role == "admin",
        "can_manage_peers": not is_ephemeral and effective_role in ("coordinator", "admin"),
        "can_mutate_workflows": not is_ephemeral and effective_role in ("coordinator", "admin"),
        "can_privileged_run": not is_ephemeral
        and effective_role in ("peer", "coordinator", "admin"),
    }


def _caller_role(request: Request) -> Role:
    """Derive caller role strictly from middleware-populated ``request.state.caller_role``."""
    raw = getattr(request.state, "caller_role", None)
    return normalize_peer_role(raw if isinstance(raw, str) else None)


def _caller_key(request: Request, role: Role) -> str:
    """Derive per-caller inbox key from verified token_id and optional caller discriminator."""
    token_id = getattr(request.state, "token_id", None)
    base = (
        str(token_id).strip() if isinstance(token_id, str) and token_id.strip() else f"role:{role}"
    )
    sub = (
        request.query_params.get("caller_id")
        or request.headers.get("x-mypai-caller-id")
        or request.headers.get("x-mypai-session-name")
        or ""
    ).strip()
    if sub:
        safe_sub = "".join(ch for ch in sub if ch.isalnum() or ch in "._:-")[:64]
        if safe_sub:
            return f"{base}:{safe_sub}"
    return base


def _is_truthy_flag(raw: str | None) -> bool:
    if not isinstance(raw, str):
        return False
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _is_ephemeral_request(request: Request) -> bool:
    """Return True when the caller signals AGY_EPHEMERAL=1 via query param or header."""
    if _is_truthy_flag(request.query_params.get("ephemeral")):
        return True
    if _is_truthy_flag(request.headers.get("x-mypai-ephemeral")):
        return True
    return False


def _parse_bool_query(raw: str | None, *, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in ("1", "true", "yes", "on"):
        return True
    if norm in ("0", "false", "no", "off"):
        return False
    return default


def _resolve_desktop_bridge(ctx: GatewayContext, explicit: Any | None = None) -> Any | None:
    if explicit is not None:
        return explicit
    direct = getattr(ctx, "desktop_bridge", None)
    if direct is not None:
        return direct
    if ctx.routing is not None:
        bridge = getattr(ctx.routing, "desktop_bridge", None)
        if bridge is not None:
            return bridge
    if ctx.informs is not None:
        bridge = getattr(ctx.informs, "_desktop_bridge", None)
        if bridge is not None:
            return bridge
    return None


def _normalize_bridge_result(res: Any) -> tuple[int, dict[str, Any]]:
    """Normalize either ``dict | None`` or ``(status_code, dict)`` desktop-bridge responses."""
    if res is None:
        return 503, {"ok": False, "error": "mypai-desktop-bridge unavailable"}
    if isinstance(res, tuple) and len(res) == 2:
        code, payload = res
        data = dict(payload) if isinstance(payload, dict) else {"result": payload}
        status = int(code) if isinstance(code, int) and 200 <= code < 600 else 502
        return status, data
    if isinstance(res, dict):
        if res.get("ok") is False:
            raw_code = res.get("status_code")
            code = int(raw_code) if isinstance(raw_code, int) and 400 <= raw_code < 600 else 502
            return code, res
        return 200, res
    return 200, {"ok": True, "result": res}


def _map_media_exception(action: str, exc: Exception) -> JSONResponse:
    if isinstance(exc, FileNotFoundError):
        return JSONResponse(
            {"ok": False, "error": f"{action}: {exc}"},
            status_code=404,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, PermissionError):
        return JSONResponse(
            {"ok": False, "error": f"{action}: {exc}"},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, ValueError):
        return JSONResponse(
            {"ok": False, "error": f"{action}: {exc}"},
            status_code=422,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, httpx.HTTPStatusError):
        detail = exc.response.text.strip()[:400]
        return JSONResponse(
            {
                "ok": False,
                "error": f"{action} upstream HTTP {exc.response.status_code}: {detail}",
            },
            status_code=502,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, httpx.HTTPError):
        return JSONResponse(
            {"ok": False, "error": f"{action} upstream local-router unreachable: {exc}"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    return JSONResponse(
        {"ok": False, "error": f"{action} failed: {exc}"},
        status_code=502,
        headers=NO_STORE_HEADERS,
    )


def build_mcp_bridge_routes(
    ctx: GatewayContext,
    *,
    mesh_hub: GatewayMeshHub | None = None,
    media_client: LocalMediaClient | None = None,
    desktop_bridge: Any | None = None,
) -> list[Route]:
    """Build ``/v1/mcp/capabilities``, ``/v1/peers/*``, and ``/v1/media/*`` routes."""

    lazy_hub: list[GatewayMeshHub | None] = [mesh_hub]
    lazy_media: list[LocalMediaClient | None] = [media_client]

    def _get_hub() -> GatewayMeshHub:
        if lazy_hub[0] is not None:
            return lazy_hub[0]
        ctx_hub = getattr(ctx, "mesh_client", None) or getattr(ctx, "mesh_hub", None)
        if isinstance(ctx_hub, GatewayMeshHub):
            lazy_hub[0] = ctx_hub
            return ctx_hub
        hub = GatewayMeshHub(ctx.config.omp_daemon_dir)
        lazy_hub[0] = hub
        return hub

    def _get_media() -> LocalMediaClient:
        if lazy_media[0] is not None:
            return lazy_media[0]
        ctx_media = getattr(ctx, "media_client", None)
        if isinstance(ctx_media, LocalMediaClient):
            lazy_media[0] = ctx_media
            return ctx_media
        client = LocalMediaClient(
            base_url=ctx.config.router_base_url,
            client_id="mypai-gateway",
        )
        lazy_media[0] = client
        return client

    def _sessions_status_list() -> list[dict[str, Any]]:
        if ctx.sessions is not None:
            return ctx.sessions.status()
        if ctx.chat is not None:
            return [ctx.chat.status()]
        return []

    async def _recent_gui_turns() -> list[dict[str, Any]]:
        if ctx.db is None or not hasattr(ctx.db, "list_turn_telemetry"):
            return []
        try:
            rows = await ctx.db.list_turn_telemetry(source="agy:interactive", limit=20)
            return [dict(r) for r in rows if isinstance(r, dict)]
        except Exception:
            return []

    # 1. Server-computed role-gated MCP capabilities
    async def mcp_capabilities(request: Request) -> JSONResponse:
        role = _caller_role(request)
        ephemeral = _is_ephemeral_request(request)
        surface = compute_mcp_tool_surface(role, ephemeral=ephemeral)
        token_id = getattr(request.state, "token_id", None)
        surface["token_id"] = str(token_id) if isinstance(token_id, str) and token_id else None
        surface["principal_verified"] = bool(getattr(request.state, "principal_verified", False))
        return JSONResponse(surface, headers=NO_STORE_HEADERS)

    # 2. Gateway-owned /v1/peers/* routes
    async def peers_policy(request: Request) -> JSONResponse:
        role = _caller_role(request)
        hub = _get_hub()
        payload = await hub.policy_summary(role)
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def peers_list(request: Request) -> JSONResponse:
        role = _caller_role(request)
        caller_key = _caller_key(request, role)
        hub = _get_hub()
        active_gui_turns = await _recent_gui_turns()
        payload = await hub.list_peers(
            role=role,
            caller_key=caller_key,
            sessions_status=_sessions_status_list(),
            active_gui_turns=active_gui_turns,
            include_host_procs=ctx.probe_external_overview,
            include_pulse=ctx.probe_external_overview,
        )
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def peers_send(request: Request) -> JSONResponse:
        role = _caller_role(request)
        if _is_ephemeral_request(request):
            return JSONResponse(
                {"ok": False, "error": "Peer messaging is blocked for ephemeral callers"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )

        target = str(body.get("target") or "").strip()
        message = str(body.get("message") or "")
        mode_raw = str(body.get("mode") or "prompt").strip().lower()
        if mode_raw not in ("prompt", "steer", "follow_up"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Invalid mode {mode_raw!r}; expected prompt, steer, or follow_up",
                },
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        wait_reply = bool(body.get("wait_reply", True))
        raw_timeout = body.get("timeout_s", 60)
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            return JSONResponse(
                {"ok": False, "error": "timeout_s must be a number"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        sender_raw = body.get("sender")
        sender = (
            str(sender_raw).strip() if isinstance(sender_raw, str) and sender_raw.strip() else None
        )
        if sender is None:
            hdr_sender = request.headers.get("x-mypai-peer-sender", "").strip()
            sender = hdr_sender or None

        hub = _get_hub()
        try:
            res = await hub.send_peer(
                role=role,
                target=target,
                message=message,
                mode=mode_raw,  # type: ignore[arg-type]
                wait_reply=wait_reply,
                timeout_s=float(raw_timeout),
                sender=sender,
                sessions=ctx.sessions,
            )
        except PeerError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=exc.status_code,
                headers=NO_STORE_HEADERS,
            )

        if SESSION_ADDR_RE.match(target):
            ctx.event_bus.publish(
                "sessions",
                {
                    "action": "send",
                    "name": target.split(":", 1)[1],
                    "turn_id": res.get("turn_id"),
                    "status": res.get("status"),
                },
            )
        status_code = 202 if res.get("status") == "running" else 200
        return JSONResponse(res, status_code=status_code, headers=NO_STORE_HEADERS)

    async def peers_inbox(request: Request) -> JSONResponse:
        role = _caller_role(request)
        caller_key = _caller_key(request, role)
        peer_id = request.query_params.get("peer_id", "").strip()
        turn_id = request.query_params.get("turn_id", "").strip()
        clear = _parse_bool_query(request.query_params.get("clear"), default=True)
        raw_limit = request.query_params.get("limit", "20").strip()
        try:
            limit = max(1, min(int(raw_limit), 100))
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": f"Invalid limit {raw_limit!r}"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        hub = _get_hub()
        try:
            res = await hub.read_inbox(
                role=role,
                caller_key=caller_key,
                peer_id=peer_id,
                clear=clear,
                turn_id=turn_id,
                limit=limit,
                sessions=ctx.sessions,
            )
        except PeerError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=exc.status_code,
                headers=NO_STORE_HEADERS,
            )
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def peers_start(request: Request) -> JSONResponse:
        role = _caller_role(request)
        if _is_ephemeral_request(request):
            return JSONResponse(
                {"ok": False, "error": "Peer start is blocked for ephemeral callers"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        peer_id = str(body.get("peer_id") or "").strip()
        hub = _get_hub()
        try:
            res = await hub.start_peer(role=role, peer_id=peer_id, sessions=ctx.sessions)
        except PeerError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=exc.status_code,
                headers=NO_STORE_HEADERS,
            )
        if SESSION_ADDR_RE.match(peer_id):
            ctx.event_bus.publish(
                "sessions",
                {"action": "start", "name": peer_id.split(":", 1)[1], "status": res.get("state")},
            )
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def peers_abort(request: Request) -> JSONResponse:
        role = _caller_role(request)
        if _is_ephemeral_request(request):
            return JSONResponse(
                {"ok": False, "error": "Peer abort is blocked for ephemeral callers"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        peer_id = str(body.get("peer_id") or "").strip()
        hub = _get_hub()
        try:
            res = await hub.abort_peer(role=role, peer_id=peer_id, sessions=ctx.sessions)
        except PeerError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=exc.status_code,
                headers=NO_STORE_HEADERS,
            )
        if SESSION_ADDR_RE.match(peer_id):
            ctx.event_bus.publish("sessions", {"action": "abort", "name": peer_id.split(":", 1)[1]})
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def peers_stop(request: Request) -> JSONResponse:
        role = _caller_role(request)
        if _is_ephemeral_request(request):
            return JSONResponse(
                {"ok": False, "error": "Peer stop is blocked for ephemeral callers"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        peer_id = str(body.get("peer_id") or "").strip()
        hub = _get_hub()
        try:
            res = await hub.stop_peer(role=role, peer_id=peer_id, sessions=ctx.sessions)
        except PeerError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=exc.status_code,
                headers=NO_STORE_HEADERS,
            )
        if SESSION_ADDR_RE.match(peer_id):
            ctx.event_bus.publish(
                "sessions",
                {"action": "stop", "name": peer_id.split(":", 1)[1], "status": res.get("state")},
            )
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    # 3. Gateway-mediated /v1/media/* routes
    async def media_models(_request: Request) -> JSONResponse:
        media = _get_media()
        try:
            res = await media.list_models()
        except Exception as exc:
            return _map_media_exception("media/models", exc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def media_stt(request: Request) -> JSONResponse:
        media = _get_media()
        ctype = request.headers.get("content-type", "").lower()
        temp_path: Path | None = None
        try:
            if "multipart/form-data" in ctype:
                form = await request.form()
                upload = form.get("file")
                read_fn = getattr(upload, "read", None)
                if upload is None or not callable(read_fn):
                    return JSONResponse(
                        {"ok": False, "error": "Multipart STT upload requires a 'file' field"},
                        status_code=422,
                        headers=NO_STORE_HEADERS,
                    )
                raw_result = await read_fn()
                raw_bytes = raw_result if isinstance(raw_result, (bytes, bytearray)) else b""
                if not raw_bytes:
                    return JSONResponse(
                        {"ok": False, "error": "Uploaded audio file is empty"},
                        status_code=422,
                        headers=NO_STORE_HEADERS,
                    )
                if len(raw_bytes) > MAX_AUDIO_BYTES:
                    return JSONResponse(
                        {"ok": False, "error": f"Audio file exceeds {MAX_AUDIO_BYTES} bytes limit"},
                        status_code=413,
                        headers=NO_STORE_HEADERS,
                    )
                filename = Path(str(getattr(upload, "filename", "audio.wav") or "audio.wav")).name
                suffix = Path(filename).suffix or ".wav"
                with tempfile.NamedTemporaryFile(
                    prefix="gw-stt-", suffix=suffix, delete=False
                ) as fh:
                    fh.write(raw_bytes)
                    temp_path = Path(fh.name)
                model = (
                    str(form.get("model") or DEFAULT_LOCAL_STT_MODEL).strip()
                    or DEFAULT_LOCAL_STT_MODEL
                )
                language_raw = form.get("language")
                language = (
                    str(language_raw).strip()
                    if isinstance(language_raw, str) and language_raw.strip()
                    else None
                )
                prompt_raw = form.get("prompt")
                prompt = (
                    str(prompt_raw).strip()
                    if isinstance(prompt_raw, str) and prompt_raw.strip()
                    else None
                )
                res = await media.transcribe_audio(
                    audio_path=str(temp_path),
                    language=language,
                    model=model,
                    prompt=prompt,
                )
                return JSONResponse(res, headers=NO_STORE_HEADERS)

            try:
                body = await read_json_dict(request)
            except ValueError as exc:
                return JSONResponse(
                    {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
                )

            model = (
                str(body.get("model") or DEFAULT_LOCAL_STT_MODEL).strip() or DEFAULT_LOCAL_STT_MODEL
            )
            language_raw = body.get("language")
            language = (
                str(language_raw).strip()
                if isinstance(language_raw, str) and language_raw.strip()
                else None
            )
            prompt_raw = body.get("prompt")
            prompt = (
                str(prompt_raw).strip()
                if isinstance(prompt_raw, str) and prompt_raw.strip()
                else None
            )

            audio_b64 = body.get("audio_b64")
            if isinstance(audio_b64, str) and audio_b64.strip():
                try:
                    raw_bytes = base64.b64decode(audio_b64, validate=True)
                except (binascii.Error, ValueError) as exc:
                    return JSONResponse(
                        {"ok": False, "error": f"Invalid base64 audio_b64: {exc}"},
                        status_code=422,
                        headers=NO_STORE_HEADERS,
                    )
                if not raw_bytes:
                    return JSONResponse(
                        {"ok": False, "error": "Decoded audio_b64 is empty"},
                        status_code=422,
                        headers=NO_STORE_HEADERS,
                    )
                if len(raw_bytes) > MAX_AUDIO_BYTES:
                    return JSONResponse(
                        {"ok": False, "error": f"Audio exceeds {MAX_AUDIO_BYTES} bytes limit"},
                        status_code=413,
                        headers=NO_STORE_HEADERS,
                    )
                filename = Path(str(body.get("filename") or "audio.wav")).name
                suffix = Path(filename).suffix or ".wav"
                with tempfile.NamedTemporaryFile(
                    prefix="gw-stt-", suffix=suffix, delete=False
                ) as fh:
                    fh.write(raw_bytes)
                    temp_path = Path(fh.name)
                audio_path = str(temp_path)
            else:
                audio_path = str(body.get("audio_path") or "").strip()
                if not audio_path:
                    return JSONResponse(
                        {"ok": False, "error": "audio_path or audio_b64 is required"},
                        status_code=422,
                        headers=NO_STORE_HEADERS,
                    )

            res = await media.transcribe_audio(
                audio_path=audio_path,
                language=language,
                model=model,
                prompt=prompt,
            )
            return JSONResponse(res, headers=NO_STORE_HEADERS)
        except Exception as exc:
            return _map_media_exception("media/stt", exc)
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    async def media_tts(request: Request) -> JSONResponse:
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )

        text = str(body.get("text") or "")
        if not text.strip():
            return JSONResponse(
                {"ok": False, "error": "text must not be empty"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        voice = str(body.get("voice") or DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE
        model = str(body.get("model") or DEFAULT_LOCAL_TTS_MODEL).strip() or DEFAULT_LOCAL_TTS_MODEL
        response_format = str(body.get("response_format") or "wav").strip().lower()
        if response_format not in ALLOWED_AUDIO_FORMATS:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Unsupported response_format {response_format!r}; allowed: {sorted(ALLOWED_AUDIO_FORMATS)}",
                },
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        raw_speed = body.get("speed", 1.0)
        if isinstance(raw_speed, bool) or not isinstance(raw_speed, (int, float)):
            return JSONResponse(
                {"ok": False, "error": "speed must be a number between 0.25 and 4.0"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        output_path_raw = body.get("output_path")
        output_path = (
            str(output_path_raw).strip()
            if isinstance(output_path_raw, str) and output_path_raw.strip()
            else None
        )
        media = _get_media()
        try:
            res = await media.speak_text(
                text=text,
                voice=voice,
                model=model,
                response_format=response_format,
                speed=float(raw_speed),
                output_path=output_path,
            )
        except Exception as exc:
            return _map_media_exception("media/tts", exc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def media_embedding(request: Request) -> JSONResponse:
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )

        texts = body.get("texts")
        if texts is None:
            texts = body.get("input")
        if not isinstance(texts, (str, list)):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "texts must be a non-empty string or list of non-empty strings",
                },
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        model = (
            str(body.get("model") or DEFAULT_LOCAL_EMBED_MODEL).strip() or DEFAULT_LOCAL_EMBED_MODEL
        )
        query_prefix = bool(body.get("query_prefix", False))
        media = _get_media()
        try:
            res = await media.embed_text(
                texts=texts,
                model=model,
                query_prefix=query_prefix,
            )
        except Exception as exc:
            return _map_media_exception("media/embedding", exc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def media_image(request: Request) -> JSONResponse:
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )

        prompt = str(body.get("prompt") or "")
        if not prompt.strip():
            return JSONResponse(
                {"ok": False, "error": "prompt must not be empty"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        model = (
            str(body.get("model") or DEFAULT_LOCAL_IMAGE_MODEL).strip() or DEFAULT_LOCAL_IMAGE_MODEL
        )
        size = str(body.get("size") or "1024x1024").strip()
        raw_n = body.get("n", 1)
        if isinstance(raw_n, bool) or not isinstance(raw_n, int):
            return JSONResponse(
                {"ok": False, "error": "n must be an integer between 1 and 4"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        output_path_raw = body.get("output_path")
        output_path = (
            str(output_path_raw).strip()
            if isinstance(output_path_raw, str) and output_path_raw.strip()
            else None
        )
        media = _get_media()
        try:
            res = await media.generate_image(
                prompt=prompt,
                model=model,
                size=size,
                n=raw_n,
                output_path=output_path,
            )
        except Exception as exc:
            return _map_media_exception("media/image", exc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def media_extract_document(request: Request) -> JSONResponse:
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )

        document_path = str(body.get("document_path") or "").strip()
        if not document_path:
            return JSONResponse(
                {"ok": False, "error": "document_path is required"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        content_format = str(body.get("content_format") or "markdown").strip().lower()
        if content_format not in ALLOWED_CONTENT_FORMATS:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Unsupported content_format {content_format!r}; allowed: {sorted(ALLOWED_CONTENT_FORMATS)}",
                },
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        ocr = bool(body.get("ocr", False))
        force_ocr = bool(body.get("force_ocr", False))
        ocr_lang_raw = body.get("ocr_language")
        ocr_language = (
            str(ocr_lang_raw).strip()
            if isinstance(ocr_lang_raw, str) and ocr_lang_raw.strip()
            else None
        )
        raw_page_limit = body.get("pdf_page_limit")
        pdf_page_limit: int | None = None
        if raw_page_limit is not None:
            if isinstance(raw_page_limit, bool) or not isinstance(raw_page_limit, int):
                return JSONResponse(
                    {"ok": False, "error": "pdf_page_limit must be a positive integer"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
            pdf_page_limit = raw_page_limit
        raw_max_chars = body.get("max_chars", DEFAULT_DOCUMENT_MAX_CHARS)
        if isinstance(raw_max_chars, bool) or not isinstance(raw_max_chars, int):
            return JSONResponse(
                {"ok": False, "error": "max_chars must be a positive integer"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        output_path_raw = body.get("output_path")
        output_path = (
            str(output_path_raw).strip()
            if isinstance(output_path_raw, str) and output_path_raw.strip()
            else None
        )
        media = _get_media()
        try:
            res = await media.extract_document(
                document_path=document_path,
                content_format=content_format,
                ocr=ocr,
                force_ocr=force_ocr,
                ocr_language=ocr_language,
                pdf_page_limit=pdf_page_limit,
                max_chars=raw_max_chars,
                output_path=output_path,
            )
        except Exception as exc:
            return _map_media_exception("media/extract-document", exc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def media_desktop_sound(request: Request) -> JSONResponse:
        role = _caller_role(request)
        if _is_ephemeral_request(request) or role not in ("coordinator", "admin"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        f"Desktop sound playback requires role 'coordinator' or 'admin' "
                        f"(active role: '{role}')"
                    ),
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )

        sound_raw = body.get("sound")
        sound = str(sound_raw).strip() if isinstance(sound_raw, str) and sound_raw.strip() else None
        file_raw = body.get("file_path")
        file_path = (
            str(file_raw).strip() if isinstance(file_raw, str) and file_raw.strip() else None
        )
        if sound is None and file_path is None:
            return JSONResponse(
                {"ok": False, "error": "Either 'sound' or 'file_path' is required"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        raw_vol = body.get("volume")
        volume: float | None = None
        if raw_vol is not None:
            if isinstance(raw_vol, bool) or not isinstance(raw_vol, (int, float)):
                return JSONResponse(
                    {"ok": False, "error": "volume must be a number between 0.0 and 2.0"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
            volume = float(raw_vol)
            if not (0.0 <= volume <= 2.0):
                return JSONResponse(
                    {"ok": False, "error": "volume must be between 0.0 and 2.0"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )

        bridge = _resolve_desktop_bridge(ctx, desktop_bridge)
        if bridge is None or not hasattr(bridge, "play_sound"):
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge play_sound RPC unavailable"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        try:
            raw_res = await bridge.play_sound(
                sound=sound,
                file_path=file_path,
                volume=volume,
            )
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": f"Desktop sound playback failed: {exc}"},
                status_code=502,
                headers=NO_STORE_HEADERS,
            )
        code, payload = _normalize_bridge_result(raw_res)
        return JSONResponse(payload, status_code=code, headers=NO_STORE_HEADERS)

    async def media_mpris(request: Request) -> JSONResponse:
        role = _caller_role(request)
        if _is_ephemeral_request(request) or role not in ("coordinator", "admin"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        f"MPRIS media control requires role 'coordinator' or 'admin' "
                        f"(active role: '{role}')"
                    ),
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )

        action = str(body.get("action") or "").strip().lower()
        if action not in ALLOWED_MPRIS_ACTIONS:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Unsupported MPRIS action {action!r}; allowed: {list(ALLOWED_MPRIS_ACTIONS)}",
                },
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        player_raw = body.get("player")
        player = (
            str(player_raw).strip() if isinstance(player_raw, str) and player_raw.strip() else None
        )

        bridge = _resolve_desktop_bridge(ctx, desktop_bridge)
        if bridge is None or not hasattr(bridge, "media_control"):
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge media_control RPC unavailable"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        try:
            raw_res = await bridge.media_control(action, player=player)
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": f"MPRIS control failed: {exc}"},
                status_code=502,
                headers=NO_STORE_HEADERS,
            )
        code, payload = _normalize_bridge_result(raw_res)
        return JSONResponse(payload, status_code=code, headers=NO_STORE_HEADERS)

    return [
        Route("/v1/mcp/capabilities", mcp_capabilities, methods=["GET"]),
        Route("/v1/peers/policy", peers_policy, methods=["GET"]),
        Route("/v1/peers", peers_list, methods=["GET"]),
        Route("/v1/peers/send", peers_send, methods=["POST"]),
        Route("/v1/peers/inbox", peers_inbox, methods=["GET"]),
        Route("/v1/peers/start", peers_start, methods=["POST"]),
        Route("/v1/peers/abort", peers_abort, methods=["POST"]),
        Route("/v1/peers/stop", peers_stop, methods=["POST"]),
        Route("/v1/media/models", media_models, methods=["GET"]),
        Route("/v1/media/stt", media_stt, methods=["POST"]),
        Route("/v1/media/tts", media_tts, methods=["POST"]),
        Route("/v1/media/embedding", media_embedding, methods=["POST"]),
        Route("/v1/media/image", media_image, methods=["POST"]),
        Route("/v1/media/extract-document", media_extract_document, methods=["POST"]),
        Route("/v1/media/desktop-sound", media_desktop_sound, methods=["POST"]),
        Route("/v1/media/mpris", media_mpris, methods=["POST"]),
    ]


__all__ = [
    "ALLOWED_MPRIS_ACTIONS",
    "ALL_UNIFIED_MCP_TOOLS",
    "BOARD_TOOLS",
    "DESKTOP_MEDIA_TOOLS",
    "EXTENDED_PRINCIPAL_IO_TOOLS",
    "MEDIA_TOOLS",
    "MINIMAL_PRINCIPAL_IO_TOOLS",
    "PEER_MANAGE_TOOLS",
    "PEER_READ_SEND_TOOLS",
    "PRIVILEGED_TOOLS",
    "SYSTEM_ADMIN_TOOLS",
    "WORKFLOW_CHANGE_TOOLS",
    "WORKFLOW_READ_EXEC_TOOLS",
    "MprisAction",
    "build_mcp_bridge_routes",
    "compute_mcp_tool_surface",
]
