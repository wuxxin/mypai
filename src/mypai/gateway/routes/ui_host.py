"""Control Plane Web UI host, presence, PIM, BioFeedback, preferences, capture, devices & media routes."""

from __future__ import annotations

import inspect
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.biofeedback import spawn_biofeedback_checkin
from mypai.gateway.chat_memory import STATE_KEY_FRICTION_CAPTURE
from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.common import (
    NO_STORE_HEADERS,
    read_json_dict,
    require_ui_cookie_same_origin,
)
from mypai.gateway.routes.pim import pim_summary_response, pim_ui_snapshot_response
from mypai.gateway.routes.principal_io import (
    handle_biofeedback_checkin,
    handle_biofeedback_log,
    handle_presence_dnd,
    handle_presence_routing,
    resolve_biofeedback_reader,
)
from mypai.gateway.routes.ui_shell import execute_ui_action
from mypai.gateway.schemas import (
    BioFeedbackUiSnapshotResponse,
    DeviceActionRequest,
    DeviceActionResponse,
    UiCaptureResponse,
)

log = logging.getLogger(__name__)

STATE_KEY_UI_PREFERENCES = "ui_preferences"

ColorSchemeLiteral = Literal["system", "dark", "light"]
ConsoleModeLiteral = Literal["half", "full"]
PositionLiteral = Literal["left", "center", "right"]

DEFAULT_GATEWAY_UI_PREFERENCES: dict[str, Any] = {
    "theme": "system",
    "font_scale": 100,
    "focus_halo": True,
    "default_console_mode": "half",
    "friction_capture_enabled": False,
    "bauchbinde_enabled": True,
    "bauchbinde_source": "",
    "bauchbinde_interval_seconds": 30,
    "bauchbinde_duration_ms": 6000,
    "default_audio_player": "",
}

DEFAULT_HOST_UI_PREFERENCES: dict[str, Any] = {
    "half_console_position": "right",
    "show_myinfo": True,
    "show_net_disk": True,
    "hide_activities_button": True,
    "myinfo_position": "left",
    "mypai_position": "right",
    "myinfo_refresh_seconds": 2,
}

_GATEWAY_PREF_KEYS: frozenset[str] = frozenset(DEFAULT_GATEWAY_UI_PREFERENCES.keys())
_HOST_PREF_KEYS: frozenset[str] = frozenset(DEFAULT_HOST_UI_PREFERENCES.keys())
_HOST_MIRRORED_CONSOLE_KEYS: frozenset[str] = frozenset(
    {
        "theme",
        "font_scale",
        "focus_halo",
        "default_console_mode",
        "bauchbinde_enabled",
        "bauchbinde_source",
        "bauchbinde_interval_seconds",
        "bauchbinde_duration_ms",
        "default_audio_player",
    }
)
_ALL_HOST_OWNED_PREF_KEYS: frozenset[str] = _HOST_PREF_KEYS | _HOST_MIRRORED_CONSOLE_KEYS

MIN_FONT_SCALE = 80
MAX_FONT_SCALE = 140


class _UiHostMediaRequest(BaseModel):
    """CSRF + Same-Origin + UI-cookie gated MPRIS+ control payload for ``POST /ui/host/media``."""

    action: Literal[
        "play_pause",
        "play",
        "pause",
        "next",
        "previous",
        "players",
        "select_player",
        "launch_default",
    ]
    player: str | None = Field(default=None, max_length=128)

    @field_validator("player")
    @classmethod
    def _clean_player(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        return cleaned or None


class UiPreferencesPatchRequest(BaseModel):
    """Unified validated PATCH payload for ``PATCH /ui/preferences`` (Gateway + Host GSettings/Console)."""

    model_config = ConfigDict(extra="forbid")

    # Gateway-persisted / host-mirrored preferences
    theme: ColorSchemeLiteral | None = None
    font_scale: int | None = Field(default=None, ge=MIN_FONT_SCALE, le=MAX_FONT_SCALE)
    focus_halo: bool | None = None
    default_console_mode: ConsoleModeLiteral | None = None
    friction_capture_enabled: bool | None = None
    bauchbinde_enabled: bool | None = None
    bauchbinde_source: str | None = Field(default=None, max_length=256)
    bauchbinde_interval_seconds: int | None = Field(default=None, ge=5, le=3600)
    bauchbinde_duration_ms: int | None = Field(default=None, ge=1000, le=60000)
    default_audio_player: str | None = Field(default=None, max_length=128)

    # Host-managed GSettings / GNOME Shell extension preferences
    half_console_position: PositionLiteral | None = None
    show_myinfo: bool | None = None
    show_net_disk: bool | None = None
    hide_activities_button: bool | None = None
    myinfo_position: PositionLiteral | None = None
    mypai_position: PositionLiteral | None = None
    myinfo_refresh_seconds: int | None = Field(default=None, ge=1, le=30)

    @field_validator("bauchbinde_source", "default_audio_player")
    @classmethod
    def _clean_optional_str(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip()
        if "\x00" in cleaned or "\n" in cleaned or "\r" in cleaned:
            raise ValueError("Preference string must be single-line without control characters")
        return cleaned


def _resolve_desktop_bridge(ctx: GatewayContext) -> Any | None:
    bridge = getattr(ctx, "desktop_bridge", None)
    if bridge is None and ctx.routing is not None:
        bridge = getattr(ctx.routing, "desktop_bridge", None)
    return bridge


async def _load_persisted_ui_preferences(
    ctx: GatewayContext,
    request: Request,
) -> dict[str, Any]:
    """Load Gateway-persisted UI preferences from DB (or app.state fallback in stubbed tests)."""
    stored: dict[str, Any] = {}
    if ctx.db is not None and hasattr(ctx.db, "get_state"):
        try:
            raw = await ctx.db.get_state(STATE_KEY_UI_PREFERENCES, {})
            if isinstance(raw, dict):
                stored = dict(raw)
        except Exception:
            log.debug("Could not load ui_preferences from DB", exc_info=True)
    else:
        fallback = getattr(request.app.state, "ui_preferences_cache", None)
        if isinstance(fallback, dict):
            stored = dict(fallback)

    merged = dict(DEFAULT_GATEWAY_UI_PREFERENCES)
    for k in _GATEWAY_PREF_KEYS:
        if k in stored and stored[k] is not None:
            merged[k] = stored[k]
    merged["friction_capture_enabled"] = bool(ctx.config.chat.friction_capture_enabled)
    # Preserve last-known host preference values if cached
    cached_host = stored.get("_host_cache")
    if isinstance(cached_host, dict):
        merged["_host_cache"] = {k: cached_host[k] for k in _HOST_PREF_KEYS if k in cached_host}
    return merged


async def _save_persisted_ui_preferences(
    ctx: GatewayContext,
    request: Request,
    prefs: dict[str, Any],
) -> None:
    payload = {k: prefs[k] for k in _GATEWAY_PREF_KEYS if k in prefs}
    if isinstance(prefs.get("_host_cache"), dict):
        payload["_host_cache"] = dict(prefs["_host_cache"])
    if ctx.db is not None and hasattr(ctx.db, "set_state"):
        try:
            await ctx.db.set_state(STATE_KEY_UI_PREFERENCES, payload)
        except Exception:
            log.debug("Could not persist ui_preferences to DB", exc_info=True)
    request.app.state.ui_preferences_cache = dict(payload)


def _normalize_host_prefs_payload(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    nested = raw.get("preferences") if isinstance(raw.get("preferences"), dict) else raw
    out: dict[str, Any] = {}
    for k in _ALL_HOST_OWNED_PREF_KEYS:
        if k in nested and nested[k] is not None:
            out[k] = nested[k]
    # Also accept kebab-case GSettings key names cleanly
    kebab_map = {
        "half-console-position": "half_console_position",
        "default-console-mode": "default_console_mode",
        "show-myinfo": "show_myinfo",
        "show-net-disk": "show_net_disk",
        "hide-activities-button": "hide_activities_button",
        "myinfo-position": "myinfo_position",
        "mypai-position": "mypai_position",
        "myinfo-refresh-seconds": "myinfo_refresh_seconds",
        "bauchbinde-enabled": "bauchbinde_enabled",
        "bauchbinde-source-file": "bauchbinde_source",
        "bauchbinde-interval-sec": "bauchbinde_interval_seconds",
        "bauchbinde-duration-ms": "bauchbinde_duration_ms",
    }
    for kebab, snake in kebab_map.items():
        if kebab in nested and nested[kebab] is not None and snake not in out:
            out[snake] = nested[kebab]
    return out


async def _fetch_host_preferences(
    bridge: Any | None,
) -> tuple[bool, dict[str, Any], str | None]:
    if bridge is None:
        return False, {}, "Desktop bridge not configured"
    get_fn = getattr(bridge, "get_preferences", None)
    if not callable(get_fn):
        return False, {}, "Desktop bridge preferences RPC not available"
    try:
        raw_res = await get_fn()
    except Exception as exc:
        return False, {}, f"Desktop bridge error: {exc}"

    if isinstance(raw_res, tuple) and len(raw_res) == 2:
        rc, data = int(raw_res[0]), raw_res[1]
        if rc >= 400 or (isinstance(data, dict) and data.get("ok") is False):
            err = str(data.get("error") or f"HTTP {rc}") if isinstance(data, dict) else f"HTTP {rc}"
            return False, {}, err
        return True, _normalize_host_prefs_payload(data), None

    if isinstance(raw_res, dict):
        if raw_res.get("ok") is False:
            return False, {}, str(raw_res.get("error") or "Host preferences unavailable")
        return True, _normalize_host_prefs_payload(raw_res), None

    return False, {}, "Invalid desktop bridge preferences response"


async def _push_host_preferences(
    bridge: Any | None,
    updates: dict[str, Any],
) -> tuple[bool, dict[str, Any], str | None]:
    if bridge is None:
        return False, {}, "Desktop bridge not configured"
    patch_fn = getattr(bridge, "patch_preferences", None)
    if not callable(patch_fn):
        return False, {}, "Desktop bridge preferences RPC not available"
    try:
        raw_res = await patch_fn(updates)
    except Exception as exc:
        return False, {}, f"Desktop bridge error: {exc}"

    if isinstance(raw_res, tuple) and len(raw_res) == 2:
        rc, data = int(raw_res[0]), raw_res[1]
        if rc >= 400 or (isinstance(data, dict) and data.get("ok") is False):
            err = str(data.get("error") or f"HTTP {rc}") if isinstance(data, dict) else f"HTTP {rc}"
            return False, {}, err
        return True, _normalize_host_prefs_payload(data), None

    if isinstance(raw_res, dict):
        if raw_res.get("ok") is False:
            return False, {}, str(raw_res.get("error") or "Host preferences update failed")
        return True, _normalize_host_prefs_payload(raw_res), None

    return False, {}, "Invalid desktop bridge preferences response"


def _compose_preferences_response(
    *,
    gateway_prefs: dict[str, Any],
    host_prefs: dict[str, Any],
    host_online: bool,
    host_synced: bool | None = None,
    host_error: str | None = None,
) -> dict[str, Any]:
    gw_clean = {
        k: gateway_prefs.get(k, DEFAULT_GATEWAY_UI_PREFERENCES[k]) for k in _GATEWAY_PREF_KEYS
    }
    host_clean = {k: host_prefs.get(k, DEFAULT_HOST_UI_PREFERENCES[k]) for k in _HOST_PREF_KEYS}
    combined = {**gw_clean, **host_clean}
    payload: dict[str, Any] = {
        "ok": True,
        "partial": not host_online,
        "host_bridge_online": host_online,
        "preferences": combined,
        "gateway": gw_clean,
        "host": host_clean,
    }
    if host_synced is not None:
        payload["host_synced"] = host_synced
    if host_error:
        payload["host_error"] = host_error
    return payload


def build_ui_host_routes(ctx: GatewayContext) -> list[Route]:
    """Build UI-cookie-gated PIM, BioFeedback, preferences, capture, device, presence & media routes."""

    async def ui_pim(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return pim_ui_snapshot_response(ctx)

    async def ui_pim_summary(request: Request) -> Response:
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        return pim_summary_response(ctx)

    async def ui_biofeedback(request: Request) -> Response:
        """Strictly cookie-only read-only (Bio)-Feedback Mind + Body snapshot (401 on Bearer)."""
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        reader = resolve_biofeedback_reader(ctx, request)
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
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        return await handle_biofeedback_log(
            ctx,
            request,
            body=body,
            include_ui_snapshot=True,
            record_desktop_interaction=True,
            audit_ui_mutation=True,
        )

    async def ui_biofeedback_checkin(request: Request) -> Response:
        """Cookie + CSRF-protected async trigger for local ``BioFeedback.ts checkin``."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_biofeedback_checkin(
            ctx,
            request,
            source="ui",
            audit_ui_mutation=True,
            spawn_fn=spawn_biofeedback_checkin,
        )

    async def ui_preferences_get(request: Request) -> Response:
        """Unified UI-cookie-gated preferences facade (Gateway DB + host GSettings/Console)."""
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        gw_prefs = await _load_persisted_ui_preferences(ctx, request)
        raw_host_cache = gw_prefs.get("_host_cache")
        cached_host: dict[str, Any] = (
            dict(raw_host_cache) if isinstance(raw_host_cache, dict) else {}
        )
        bridge = _resolve_desktop_bridge(ctx)
        host_online, live_host, host_error = await _fetch_host_preferences(bridge)
        effective_host = dict(DEFAULT_HOST_UI_PREFERENCES)
        effective_host.update(cached_host)
        if host_online:
            for key in _HOST_PREF_KEYS:
                if key in live_host:
                    effective_host[key] = live_host[key]
            # Host bridge (GSettings + console-prefs.json) is authoritative on read for host-owned keys
            for key in _HOST_MIRRORED_CONSOLE_KEYS:
                if key in live_host:
                    gw_prefs[key] = live_host[key]
        payload = _compose_preferences_response(
            gateway_prefs=gw_prefs,
            host_prefs=effective_host,
            host_online=host_online,
            host_error=host_error,
        )
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def ui_preferences_patch(request: Request) -> Response:
        """Unified UI-cookie + CSRF-protected preferences update (Gateway + host bridge)."""
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            raw_body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=400, headers=NO_STORE_HEADERS
            )
        try:
            req = UiPreferencesPatchRequest.model_validate(raw_body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )

        updates = req.model_dump(exclude_none=True)
        if not updates:
            return JSONResponse(
                {"ok": False, "error": "Provide at least one preference field to update"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )

        gw_prefs = await _load_persisted_ui_preferences(ctx, request)
        raw_host_cache = gw_prefs.get("_host_cache")
        cached_host: dict[str, Any] = (
            dict(raw_host_cache) if isinstance(raw_host_cache, dict) else {}
        )

        # Apply Gateway-persisted updates immediately
        for key in _GATEWAY_PREF_KEYS:
            if key in updates:
                gw_prefs[key] = updates[key]

        # Sync friction_capture_enabled directly with chat service & persisted state
        if "friction_capture_enabled" in updates:
            enabled = bool(updates["friction_capture_enabled"])
            ctx.config.chat.friction_capture_enabled = enabled
            if ctx.chat is not None and hasattr(ctx.chat, "set_friction_capture_enabled"):
                await getattr(ctx.chat, "set_friction_capture_enabled")(enabled)
            elif ctx.db is not None and hasattr(ctx.db, "set_state"):
                try:
                    await ctx.db.set_state(STATE_KEY_FRICTION_CAPTURE, enabled)
                except Exception:
                    log.debug("Could not persist friction_capture_enabled state", exc_info=True)
            ctx.event_bus.publish(
                "chat",
                {"type": "chat_settings", "friction_capture_enabled": enabled},
            )

        # Prepare host bridge patch payload (host-owned GSettings + mirrored Console prefs)
        host_updates: dict[str, Any] = {}
        for key in _HOST_PREF_KEYS:
            if key in updates:
                host_updates[key] = updates[key]
                cached_host[key] = updates[key]
        for key in _HOST_MIRRORED_CONSOLE_KEYS:
            if key in updates:
                host_updates[key] = updates[key]

        bridge = _resolve_desktop_bridge(ctx)
        host_online = False
        host_synced = False
        host_error: str | None = None
        live_host: dict[str, Any] = {}
        if host_updates:
            host_online, live_host, host_error = await _push_host_preferences(bridge, host_updates)
            host_synced = host_online
        else:
            host_online, live_host, host_error = await _fetch_host_preferences(bridge)
            host_synced = host_online

        effective_host = dict(DEFAULT_HOST_UI_PREFERENCES)
        effective_host.update(cached_host)
        if host_online:
            for key in _HOST_PREF_KEYS:
                if key in live_host:
                    effective_host[key] = live_host[key]
            for key in _HOST_MIRRORED_CONSOLE_KEYS:
                if key in live_host:
                    gw_prefs[key] = live_host[key]
        gw_prefs["_host_cache"] = {k: effective_host[k] for k in _HOST_PREF_KEYS}

        await _save_persisted_ui_preferences(ctx, request, gw_prefs)

        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        payload = _compose_preferences_response(
            gateway_prefs=gw_prefs,
            host_prefs=effective_host,
            host_online=host_online,
            host_synced=host_synced,
            host_error=host_error,
        )
        ctx.event_bus.publish("preferences", payload["preferences"])
        await ctx.log_ui_mutation(
            "preferences_update",
            f"updated UI preferences ({', '.join(sorted(updates.keys()))})",
            {"keys": sorted(updates.keys()), "host_synced": host_synced},
        )
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def ui_capture(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"},
                status_code=503,
                headers=NO_STORE_HEADERS,
            )
        bridge = ctx.routing.desktop_bridge
        if not hasattr(bridge, "capture_screen"):
            return JSONResponse(
                {"ok": False, "error": "Desktop bridge capture RPC not available"},
                status_code=503,
                headers=NO_STORE_HEADERS,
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
                headers=NO_STORE_HEADERS,
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Capture failed"},
            status_code=status_code,
            headers=NO_STORE_HEADERS,
        )

    async def ui_device_action(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        if ctx.routing is None:
            return JSONResponse(
                {"ok": False, "error": "Routing engine not configured"},
                status_code=503,
                headers=NO_STORE_HEADERS,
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
                headers=NO_STORE_HEADERS,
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
                headers=NO_STORE_HEADERS,
            )
        status_code = rc if 400 <= rc < 600 else 502
        return JSONResponse(
            data if isinstance(data, dict) else {"ok": False, "error": "Device action failed"},
            status_code=status_code,
            headers=NO_STORE_HEADERS,
        )

    async def ui_presence(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await execute_ui_action(ctx, {"action": "set_dnd", **body})

    async def ui_presence_dnd(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await handle_presence_dnd(
            ctx,
            body=body,
            wrap_ui_ok=True,
            audit_ui_mutation=True,
        )

    async def ui_presence_routing(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        return await handle_presence_routing(
            ctx,
            body=body,
            wrap_ui_ok=True,
            audit_ui_mutation=True,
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

        bridge = _resolve_desktop_bridge(ctx)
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

    return [
        Route("/ui/pim", ui_pim, methods=["GET"]),
        Route("/ui/pim/summary", ui_pim_summary, methods=["GET"]),
        Route("/ui/biofeedback", ui_biofeedback, methods=["GET"]),
        Route("/ui/biofeedback/log", ui_biofeedback_log, methods=["POST"]),
        Route("/ui/biofeedback/checkin", ui_biofeedback_checkin, methods=["POST"]),
        Route("/ui/preferences", ui_preferences_get, methods=["GET"]),
        Route("/ui/preferences", ui_preferences_patch, methods=["PATCH"]),
        Route("/ui/capture", ui_capture, methods=["POST"]),
        Route("/ui/devices/{device_id}/action", ui_device_action, methods=["POST"]),
        Route("/ui/presence", ui_presence, methods=["POST"]),
        Route("/ui/presence/dnd", ui_presence_dnd, methods=["POST"]),
        Route("/ui/presence/routing", ui_presence_routing, methods=["POST"]),
        Route("/ui/host/media", ui_host_media, methods=["POST"]),
    ]


__all__ = [
    "DEFAULT_GATEWAY_UI_PREFERENCES",
    "DEFAULT_HOST_UI_PREFERENCES",
    "STATE_KEY_UI_PREFERENCES",
    "UiPreferencesPatchRequest",
    "build_ui_host_routes",
    "spawn_biofeedback_checkin",
]
