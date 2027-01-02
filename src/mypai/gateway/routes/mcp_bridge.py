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
from datetime import date, datetime
from pathlib import Path
from typing import Any

import httpx
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.defaults import (
    ALLOWED_BANNER_LEVELS,
    ALLOWED_MPRIS_ACTIONS,
    DEFAULT_TTS_VOICE,
    BannerLevel,
    MprisAction,
)
from mypai.gateway.context import GatewayContext
from mypai.gateway.mesh_client import (
    GatewayMeshHub,
    PeerError,
    normalize_peer_role,
)
from mypai.gateway.role_auth import (
    ALL_MCP_TOOLS as ALL_UNIFIED_MCP_TOOLS,
)
from mypai.gateway.role_auth import (
    compute_mcp_tool_surface,
    is_cloud_restricted,
    is_reserved_principal_sender,
)
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.gateway.rpc_session_base import sanitize_peer_sender
from mypai.mcp.peers.policy import SESSION_ADDR_RE, Role
from mypai.media_client import (
    ALLOWED_AUDIO_FORMATS,
    ALLOWED_CONTENT_FORMATS,
    DEFAULT_DOCUMENT_MAX_CHARS,
    DEFAULT_LOCAL_EMBED_MODEL,
    DEFAULT_LOCAL_IMAGE_MODEL,
    DEFAULT_LOCAL_STT_MODEL,
    DEFAULT_LOCAL_TTS_MODEL,
    MAX_AUDIO_BYTES,
    LocalMediaClient,
    _default_output_dir,
    validate_media_input_path,
    validate_media_output_path,
)
from mypai.privacy import contains_private_path_cue, is_private_path

log = logging.getLogger(__name__)


def _raw_caller_role(request: Request) -> str:
    """Return raw Gateway token role populated by ``RoleBearerAuthMiddleware``."""
    raw = getattr(request.state, "caller_role", None)
    return raw.strip().lower() if isinstance(raw, str) else ""


def _caller_role(request: Request) -> Role:
    """Derive 4-tier peer policy role from middleware-verified ``request.state.caller_role``.

    Maps cloud-scoped variants (``admin-cloud`` -> ``admin``, ``peer-cloud`` -> ``peer``)
    strictly for peer-airlock policy evaluation; capability & PIM gating always uses
    ``_raw_caller_role(request)``.
    """
    raw = _raw_caller_role(request)
    if raw == "admin-cloud":
        return "admin"
    if raw == "peer-cloud":
        return "peer"
    return normalize_peer_role(raw or None)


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


def _json_safe(value: Any) -> Any:
    """Recursively normalize DB/runtime values (e.g. datetime/date) for JSONResponse."""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _json_safe(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_json_safe(v) for v in value]
    if isinstance(value, tuple):
        return [_json_safe(v) for v in value]
    return value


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
    cloud_owned_session_turns: dict[str, list[tuple[str, str]]] = {}

    def _record_cloud_owned_turn(request: Request, sess_name: str, turn_id: Any) -> None:
        if not isinstance(turn_id, str) or not turn_id.strip():
            return
        token_id = str(getattr(request.state, "token_id", "") or "").strip()
        if not token_id:
            return
        key = (sess_name.strip().lower(), turn_id.strip())
        bucket = cloud_owned_session_turns.setdefault(token_id, [])
        if key not in bucket:
            bucket.append(key)
            if len(bucket) > 512:
                del bucket[:-512]

    def _is_cloud_owned_turn(
        request: Request,
        caller_key: str,
        sess_name: str,
        turn_id: str,
        turn: Any,
    ) -> bool:
        token_id = str(getattr(request.state, "token_id", "") or "").strip()
        norm_key = (sess_name.strip().lower(), turn_id.strip())
        if token_id and norm_key in cloud_owned_session_turns.get(token_id, ()):
            return True
        if isinstance(turn, dict):
            sender = str(turn.get("sender") or "").strip()
            if sender and sender in {token_id, caller_key}:
                return True
        return False

    def _is_private_session_name(sess_name: str) -> bool:
        norm = sess_name.strip().lower()
        if norm in ("principal-chat", "lifeos-ops"):
            return True
        if ctx.sessions is not None:
            st = ctx.sessions.get_status(sess_name)
            if (
                isinstance(st, dict)
                and isinstance(st.get("cwd"), str)
                and is_private_path(st["cwd"])
            ):
                return True
        return False

    def _redact_peer_agent_for_cloud(agent: dict[str, Any]) -> dict[str, Any]:
        out = dict(agent)
        aid = str(out.get("id") or "")
        aid_low = aid.lower()
        meta = out.get("meta")
        meta_dict = dict(meta) if isinstance(meta, dict) else None
        cwd = out.get("cwd")
        meta_cwd = meta_dict.get("cwd") if meta_dict is not None else None
        is_priv = (
            aid_low in ("session:principal-chat", "session:lifeos-ops")
            or (isinstance(cwd, str) and is_private_path(cwd))
            or (isinstance(meta_cwd, str) and is_private_path(meta_cwd))
            or contains_private_path_cue(str(out.get("title") or "")) is not None
            or contains_private_path_cue(str(out.get("session_title") or "")) is not None
            or (
                meta_dict is not None
                and contains_private_path_cue(str(meta_dict.get("session_title") or "")) is not None
            )
        )
        if is_priv:
            out["cwd"] = None
            out["session_title"] = None
            out["title"] = (
                aid.split(":", 1)[1] if aid.startswith("session:") else (aid or "local-agent")
            )
            if meta_dict is not None:
                meta_dict["cwd"] = None
                meta_dict["session_title"] = None
                meta_dict.pop("session_file", None)
                out["meta"] = meta_dict
        return out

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

    def _allowed_media_input_roots(
        media: LocalMediaClient,
        *,
        cloud_restricted: bool = False,
    ) -> tuple[Path, ...]:
        """Strict allowlist for caller-supplied /v1/media/{stt,extract-document} paths."""
        if cloud_restricted:
            return (
                (Path.home() / "agent-shared").resolve(),
                _default_output_dir(),
                media.output_dir.expanduser().resolve(),
            )
        return (
            (Path.home() / "agent-shared").resolve(),
            ctx.config.inbox_dir.expanduser().resolve(),
            ctx.config.syncthing.inbox_dir.expanduser().resolve(),
            ctx.config.attachments_dir.expanduser().resolve(),
            _default_output_dir(),
            media.output_dir.expanduser().resolve(),
        )

    def _allowed_media_output_roots(media: LocalMediaClient) -> tuple[Path, ...]:
        """Strict allowlist for caller-supplied /v1/media/{tts,image,extract-document} output_path."""
        return (
            (Path.home() / "agent-shared").resolve(),
            _default_output_dir(),
            media.output_dir.expanduser().resolve(),
        )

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
            return [_json_safe(dict(r)) for r in rows if isinstance(r, dict)]
        except Exception:
            return []

    # 1. Server-computed role-gated MCP capabilities
    async def mcp_capabilities(request: Request) -> JSONResponse:
        role = _raw_caller_role(request)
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
        return JSONResponse(_json_safe(payload), headers=NO_STORE_HEADERS)

    async def peers_list(request: Request) -> JSONResponse:
        role = _caller_role(request)
        caller_key = _caller_key(request, role)
        hub = _get_hub()
        active_gui_turns = await _recent_gui_turns()
        sessions_status = _sessions_status_list()
        payload = await hub.list_peers(
            role=role,
            caller_key=caller_key,
            sessions_status=sessions_status,
            active_gui_turns=active_gui_turns,
            include_host_procs=ctx.probe_external_overview,
            include_pulse=ctx.probe_external_overview,
        )
        # Ensure every session agent accurately reflects its configured lane/backend
        sessions_by_name = {
            str(s.get("name") or ""): s for s in sessions_status if isinstance(s, dict)
        }
        for agent in payload.get("agents", []):
            if not isinstance(agent, dict):
                continue
            aid = str(agent.get("id") or "")
            if not aid.startswith("session:"):
                continue
            sname = aid.split(":", 1)[1]
            sdata = sessions_by_name.get(sname)
            if not isinstance(sdata, dict):
                continue
            raw_lane = str(sdata.get("lane") or "").strip().lower()
            backend = str(sdata.get("backend") or "").strip().lower()
            eff_lane = (
                raw_lane
                if raw_lane in ("local", "cloud")
                else ("cloud" if backend == "headless-agy" or "agy" in sname.lower() else "local")
            )
            agent["llm"] = eff_lane
            agent["lane"] = eff_lane
            meta = agent.get("meta")
            if isinstance(meta, dict):
                meta["lane"] = eff_lane
                if backend:
                    meta["backend"] = backend
        if is_cloud_restricted(request) and isinstance(payload.get("agents"), list):
            payload["agents"] = [
                _redact_peer_agent_for_cloud(a) if isinstance(a, dict) else a
                for a in payload["agents"]
            ]
        return JSONResponse(_json_safe(payload), headers=NO_STORE_HEADERS)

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
        clean_sender = sanitize_peer_sender(sender)
        principal_verified = bool(getattr(request.state, "principal_verified", False))
        if not principal_verified and (
            is_reserved_principal_sender(sender) or is_reserved_principal_sender(clean_sender)
        ):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Sender prefix 'principal:' requires verified token:desktop-bridge",
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )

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
            sess_name = target.split(":", 1)[1]
            _record_cloud_owned_turn(request, sess_name, res.get("turn_id"))
            ctx.event_bus.publish(
                "sessions",
                {
                    "action": "send",
                    "name": sess_name,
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

        cloud_restricted = is_cloud_restricted(request)
        private_sess_name: str | None = None
        if cloud_restricted and peer_id:
            sess_match = SESSION_ADDR_RE.match(peer_id)
            if sess_match:
                sess_name = sess_match.group(1).strip().lower()
                if sess_name == "principal-chat":
                    return JSONResponse(
                        {
                            "ok": False,
                            "error": (
                                "Reading inbox/turns for session:principal-chat is denied "
                                "for cloud-restricted tokens"
                            ),
                        },
                        status_code=403,
                        headers=NO_STORE_HEADERS,
                    )
                if _is_private_session_name(sess_name):
                    if not turn_id:
                        return JSONResponse(
                            {
                                "ok": False,
                                "error": (
                                    f"Bulk turn history for private session '{peer_id}' is denied "
                                    "for cloud-restricted tokens; specify your own turn_id"
                                ),
                            },
                            status_code=403,
                            headers=NO_STORE_HEADERS,
                        )
                    private_sess_name = sess_name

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

        if cloud_restricted and private_sess_name is not None:
            turn_obj = res.get("turn") if isinstance(res, dict) else None
            if not _is_cloud_owned_turn(request, caller_key, private_sess_name, turn_id, turn_obj):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": (
                            f"Turn {turn_id!r} on private session '{peer_id}' is not owned "
                            "by caller and is denied for cloud-restricted tokens"
                        ),
                    },
                    status_code=403,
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
                raw_audio_path = str(body.get("audio_path") or "").strip()
                if not raw_audio_path:
                    return JSONResponse(
                        {"ok": False, "error": "audio_path or audio_b64 is required"},
                        status_code=422,
                        headers=NO_STORE_HEADERS,
                    )
                audio_path = str(
                    validate_media_input_path(
                        raw_audio_path,
                        allowed_roots=_allowed_media_input_roots(
                            media, cloud_restricted=is_cloud_restricted(request)
                        ),
                    )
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
            if output_path is not None:
                output_path = str(
                    validate_media_output_path(
                        output_path,
                        allowed_roots=_allowed_media_output_roots(media),
                    )
                )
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
            if output_path is not None:
                out_roots = _allowed_media_output_roots(media)
                validated_out = validate_media_output_path(output_path, allowed_roots=out_roots)
                if raw_n > 1:
                    for idx in range(raw_n):
                        suffixed = validated_out.with_name(
                            f"{validated_out.stem}_{idx + 1}{validated_out.suffix or '.png'}"
                        )
                        validate_media_output_path(str(suffixed), allowed_roots=out_roots)
                output_path = str(validated_out)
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
            validated_doc = validate_media_input_path(
                document_path,
                allowed_roots=_allowed_media_input_roots(
                    media, cloud_restricted=is_cloud_restricted(request)
                ),
            )
            if output_path is not None:
                output_path = str(
                    validate_media_output_path(
                        output_path,
                        allowed_roots=_allowed_media_output_roots(media),
                    )
                )
            res = await media.extract_document(
                document_path=str(validated_doc),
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

    async def media_desktop_banner(request: Request) -> JSONResponse:
        role = _caller_role(request)
        if _is_ephemeral_request(request) or role not in ("coordinator", "admin"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        f"Desktop banner requires role 'coordinator' or 'admin' "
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

        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse(
                {"ok": False, "error": "text must not be empty"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        title = str(body.get("title") or "").strip()
        level = str(body.get("level") or "info").strip().lower()
        if level not in ALLOWED_BANNER_LEVELS:
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"Unsupported level {level!r}; allowed: {list(ALLOWED_BANNER_LEVELS)}",
                },
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        raw_dur = body.get("duration_ms", 4500)
        if isinstance(raw_dur, bool) or not isinstance(raw_dur, (int, float)):
            return JSONResponse(
                {"ok": False, "error": "duration_ms must be an integer between 1000 and 60000"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        duration_ms = int(raw_dur)
        if not (1000 <= duration_ms <= 60000):
            return JSONResponse(
                {"ok": False, "error": "duration_ms must be between 1000 and 60000"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        source = str(body.get("source") or "gateway").strip() or "gateway"

        bridge = _resolve_desktop_bridge(ctx, desktop_bridge)
        if bridge is None or not hasattr(bridge, "show_banner"):
            return JSONResponse(
                {"ok": False, "error": "mypai-desktop-bridge show_banner RPC unavailable"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        try:
            raw_res = await bridge.show_banner(
                text,
                title=title,
                level=level,
                duration_ms=duration_ms,
                source=source,
            )
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "error": f"Desktop banner dispatch failed: {exc}"},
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
        Route("/v1/media/desktop-banner", media_desktop_banner, methods=["POST"]),
        Route("/v1/media/mpris", media_mpris, methods=["POST"]),
    ]


__all__ = [
    "ALLOWED_BANNER_LEVELS",
    "ALLOWED_MPRIS_ACTIONS",
    "ALL_UNIFIED_MCP_TOOLS",
    "BannerLevel",
    "MprisAction",
    "build_mcp_bridge_routes",
    "compute_mcp_tool_surface",
]
