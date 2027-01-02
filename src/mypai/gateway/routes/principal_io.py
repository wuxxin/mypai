"""Principal I/O routes: informs, attachments, reactions, approvals, asks, attention, plan preview & presence."""

from __future__ import annotations

import json
import logging
import os
import stat
from pathlib import Path
from typing import Any, Literal

from pydantic import ValidationError
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.defaults import default_lifeos_cwd
from mypai.gateway.biofeedback import BioFeedbackSnapshotReader, spawn_biofeedback_checkin
from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.overview import _is_private_overview_item
from mypai.gateway.role_auth import is_cloud_restricted
from mypai.gateway.routes.common import NO_STORE_HEADERS, caller_role, read_json_dict
from mypai.gateway.schemas import (
    ApprovalCreateRequest,
    ApprovalPlanResponse,
    ApprovalResolveRequest,
    AskAnswerRequest,
    AskCreateRequest,
    AttentionItemResponse,
    AttentionQueueResponse,
    AttentionUrgency,
    BioFeedbackLogRequest,
    BioFeedbackSummaryResponse,
    DesktopDismissedRequest,
    DesktopPresenceUpdateRequest,
    InformCreateRequest,
    InformReactRequest,
    InformReadRequest,
    ManualDndRequest,
    MobilePresenceUpdateRequest,
    ReactionRequest,
    RoutingModeUpdateRequest,
    resolve_approval_urgency,
    resolve_ask_urgency,
    resolve_caller_meta,
    resolve_inform_urgency,
    resolve_session_meta,
    strip_reserved_metadata,
)
from mypai.ids import short_handle
from mypai.privacy import is_private_path

log = logging.getLogger(__name__)

PLAN_PREVIEW_MAX_BYTES = 128 * 1024  # 128 KiB cap
_URGENCY_RANK: dict[str, int] = {"urgent": 3, "normal": 2, "low": 1}
_PRIVATE_ATTACHMENT_CHANNELS: frozenset[str] = frozenset(
    {"messenger", "signal", "ui", "console", "syncthing"}
)


def _allowed_plan_static_roots(config: GatewayConfig | None = None) -> list[Path]:
    """Return canonical resolved static roots allowed for GET /v1/approvals/{id}/plan."""
    raw_roots: list[Path] = [
        Path.home() / "agent-shared",
        Path.home() / "agent-private" / "workboard",
        default_lifeos_cwd() / "WORK",
        Path.home() / ".local" / "state" / "mypai" / "work",
    ]
    if config is not None:
        raw_roots.append(config.board.local_work_root)
        raw_roots.append(config.board.cloud_work_root)
    seen: set[Path] = set()
    resolved: list[Path] = []
    for candidate in raw_roots:
        real = Path(os.path.realpath(str(candidate.expanduser())))
        if real not in seen:
            seen.add(real)
            resolved.append(real)
    return resolved


def resolve_allowed_plan_path(
    raw_path: str,
    *,
    config: GatewayConfig | None = None,
) -> Path:
    """Resolve *raw_path* via ``realpath()`` and verify strict containment inside allowed roots.

    Allowed roots:
    - ``$HOME/agent-shared``
    - ``$LIFEOS_CWD/WORK`` (and ``config.board.local_work_root``)
    - ``~/.local/state/mypai/work`` (and ``config.board.cloud_work_root``)
    - ``/tmp/omp-*`` (direct child directories under ``/tmp`` matching ``omp-*``)

    Raises ``ValueError`` for malformed paths and ``PermissionError`` for paths/symlinks outside
    allowed roots.
    """
    cleaned = raw_path.strip()
    if not cleaned or "\x00" in cleaned:
        raise ValueError("Invalid plan_file_path")

    # Expand ONLY explicitly allowed path variables (~, $HOME, $LIFEOS_CWD) —
    # never arbitrary gateway process environment variables/secrets.
    home_val = str(Path.home())
    lifeos_val = str(default_lifeos_cwd())
    expanded = (
        cleaned.replace("${HOME}", home_val)
        .replace("$HOME", home_val)
        .replace("${LIFEOS_CWD}", lifeos_val)
        .replace("$LIFEOS_CWD", lifeos_val)
    )
    expanded = os.path.expanduser(expanded)
    resolved = Path(os.path.realpath(expanded))

    for root in _allowed_plan_static_roots(config):
        if resolved != root and resolved.is_relative_to(root):
            return resolved

    tmp_real = Path(os.path.realpath("/tmp"))
    if resolved != tmp_real and resolved.is_relative_to(tmp_real):
        rel = resolved.relative_to(tmp_real)
        if len(rel.parts) >= 2:
            top_dir_name = rel.parts[0]
            if top_dir_name.startswith("omp-") and len(top_dir_name) > len("omp-"):
                top_dir = tmp_real / top_dir_name
                if top_dir.is_dir() and not top_dir.is_symlink():
                    return resolved

    raise PermissionError("plan_file_path is outside allowed roots")


async def read_approval_plan(
    ctx: GatewayContext,
    approval_id: str,
    *,
    cloud_restricted: bool = False,
) -> tuple[int, dict[str, Any]]:
    """Safely read the registered plan_file_path for *approval_id* (never client-supplied)."""
    approval = await ctx.approvals.get_approval(approval_id)
    if approval is None:
        return 404, {"error": "Approval not found"}

    if cloud_restricted and _is_private_overview_item(approval):
        return 403, {
            "error": "Access to private approval plan is denied for cloud-restricted tokens"
        }

    raw_plan_path = approval.get("plan_file_path")
    if not isinstance(raw_plan_path, str) or not raw_plan_path.strip():
        meta = approval.get("metadata")
        if isinstance(meta, dict) and isinstance(meta.get("plan_file_path"), str):
            raw_plan_path = meta["plan_file_path"]
        else:
            return 404, {"error": "Approval has no registered plan_file_path"}

    try:
        resolved = resolve_allowed_plan_path(raw_plan_path, config=ctx.config)
    except ValueError as exc:
        return 400, {"error": str(exc)}
    except PermissionError as exc:
        return 403, {"error": str(exc)}

    if cloud_restricted:
        local_work_root = Path(os.path.realpath(str(ctx.config.board.local_work_root.expanduser())))
        if (
            is_private_path(resolved)
            or is_private_path(raw_plan_path)
            or resolved == local_work_root
            or resolved.is_relative_to(local_work_root)
        ):
            return (
                403,
                {"error": "Access to private plan file is denied for cloud-restricted tokens"},
            )

    try:
        st = resolved.stat()
    except OSError:
        return 404, {"error": "Plan file not found"}

    if not stat.S_ISREG(st.st_mode):
        return 403, {"error": "Plan path is not a regular file"}

    try:
        with resolved.open("rb") as fh:
            raw_bytes = fh.read(PLAN_PREVIEW_MAX_BYTES + 1)
    except OSError:
        return 404, {"error": "Unable to read plan file"}

    truncated = len(raw_bytes) > PLAN_PREVIEW_MAX_BYTES
    content = raw_bytes[:PLAN_PREVIEW_MAX_BYTES].decode("utf-8", errors="replace")
    resp = ApprovalPlanResponse(
        id=str(approval["id"]),
        short_id=short_handle(str(approval["id"])),
        plan_file_path=str(raw_plan_path.strip()),
        content=content,
        truncated=truncated,
        content_type="text/markdown; charset=utf-8",
    )
    return 200, resp.model_dump(mode="json")


def _norm_urgency(val: Any, fallback: AttentionUrgency = "normal") -> AttentionUrgency:
    if val in ("low", "normal", "urgent"):
        return val
    return fallback


async def build_attention_queue(
    ctx: GatewayContext,
    *,
    include_informs: bool = False,
    cloud_restricted: bool = False,
) -> AttentionQueueResponse:
    """Build the unified Principal Attention Queue sorted by (urgency_rank DESC, created_at ASC)."""
    items: list[AttentionItemResponse] = []

    # 1. Open approvals (status='pending')
    open_approvals: list[dict[str, Any]] = []
    if hasattr(ctx.approvals, "list_open_approvals"):
        try:
            open_approvals = await ctx.approvals.list_open_approvals()
        except Exception:
            open_approvals = []
    elif hasattr(ctx.approvals, "list_active_pending"):
        try:
            open_approvals = await ctx.approvals.list_active_pending()
        except Exception:
            open_approvals = []

    for ap in open_approvals:
        if str(ap.get("status") or "pending") != "pending":
            continue
        if cloud_restricted and _is_private_overview_item(ap):
            continue
        ap_id = str(ap["id"])
        raw_risk = str(ap.get("risk") or "normal")
        eff_risk: Literal["normal", "high"] = "high" if raw_risk == "high" else "normal"
        raw_urg = ap.get("urgency")
        eff_urg = resolve_approval_urgency(
            eff_risk,
            raw_urg if raw_urg in ("low", "normal", "urgent") else None,
        )
        raw_meta = ap.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        items.append(
            AttentionItemResponse(
                id=ap_id,
                short_id=short_handle(ap_id),
                kind="approval",
                urgency=eff_urg,
                title=str(ap.get("title") or ap_id),
                summary=str(ap.get("summary") or ""),
                source=str(ap.get("source") or ""),
                status="pending",
                risk=eff_risk,
                created_at=str(ap["created_at"]) if ap.get("created_at") else None,
                expires_at=str(ap["expires_at"]) if ap.get("expires_at") else None,
                tool_call_id=ap.get("tool_call_id") or meta.get("tool_call_id"),
                parent_tool_call_id=ap.get("parent_tool_call_id")
                or meta.get("parent_tool_call_id"),
                plan_file_path=ap.get("plan_file_path") or meta.get("plan_file_path"),
                metadata=meta,
            )
        )

    # 2. Open asks (status='pending')
    open_asks: list[dict[str, Any]] = []
    if ctx.asks is not None and hasattr(ctx.asks, "list_open_asks"):
        try:
            open_asks = await ctx.asks.list_open_asks()
        except Exception:
            open_asks = []

    for ak in open_asks:
        if str(ak.get("status") or "pending") != "pending":
            continue
        if cloud_restricted and _is_private_overview_item(ak):
            continue
        ak_id = str(ak["id"])
        raw_urg = ak.get("urgency")
        eff_urg = resolve_ask_urgency(raw_urg if raw_urg in ("low", "normal", "urgent") else None)
        raw_meta = ak.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        opts = [str(o) for o in (ak.get("options") or [])]
        items.append(
            AttentionItemResponse(
                id=ak_id,
                short_id=short_handle(ak_id),
                kind="ask",
                urgency=eff_urg,
                title=str(ak.get("question") or ak_id),
                summary=str(ak.get("summary") or ""),
                source=str(ak.get("source") or ""),
                status="pending",
                created_at=str(ak["created_at"]) if ak.get("created_at") else None,
                expires_at=str(ak["expires_at"]) if ak.get("expires_at") else None,
                options=opts,
                allow_multiple=bool(ak.get("allow_multiple", False)),
                free_text=bool(meta.get("free_text", len(opts) < 2)),
                metadata=meta,
            )
        )

    # 3. Open Work-Board gates (needs_plan_approval & review)
    board_cards: list[dict[str, Any]] = []
    board = getattr(ctx, "board", None)
    if board is not None and hasattr(board, "list_cards"):
        try:
            board_cards = await board.list_cards(limit=200)
        except Exception:
            board_cards = []
    elif ctx.db is not None and hasattr(ctx.db, "list_board_cards"):
        try:
            board_cards = await ctx.db.list_board_cards(limit=200)
        except Exception:
            board_cards = []

    for card in board_cards:
        if (
            cloud_restricted
            and str(card.get("privacy_scope") or "private_required").strip().lower()
            != "non_private"
        ):
            continue
        st = str(card.get("status") or "")
        needs_plan = (
            st == "needs_plan_approval"
            or bool(card.get("needs_plan_approval"))
            or (st == "planned" and not bool(card.get("plan_approved", False)))
        )
        is_review = st == "review"
        if not needs_plan and not is_review:
            continue
        card_id = str(card["id"])
        raw_risk = str(card.get("risk_level") or "low").lower()
        card_urg: AttentionUrgency = "urgent" if raw_risk == "high" else "normal"
        card_risk: Literal["normal", "high"] = "high" if raw_risk == "high" else "normal"
        raw_meta = card.get("metadata")
        meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
        meta["card_status"] = st
        if card.get("privacy_scope"):
            meta["privacy_scope"] = card["privacy_scope"]
        if card.get("priority") is not None:
            meta["priority"] = card["priority"]
        if card.get("validity"):
            meta["validity"] = card["validity"]
        created_val = card.get("created_at")
        created_str = (
            created_val.isoformat()
            if hasattr(created_val, "isoformat")
            else (str(created_val) if created_val else None)
        )
        items.append(
            AttentionItemResponse(
                id=card_id,
                short_id=str(card.get("short_id") or short_handle(card_id)),
                kind="board_plan" if needs_plan else "board_review",
                urgency=card_urg,
                title=str(card.get("title") or card_id),
                summary=str(card.get("description") or "")[:400],
                source=str(card.get("source") or "board"),
                status=st,
                risk=card_risk,
                created_at=created_str,
                plan_file_path=meta.get("plan_file_path")
                if isinstance(meta.get("plan_file_path"), str)
                else None,
                metadata=meta,
            )
        )

    # 4. Optional unread normal/urgent informs
    if include_informs and ctx.informs is not None and hasattr(ctx.informs, "list_informs"):
        try:
            unread = await ctx.informs.list_informs(unread_only=True, limit=100)
        except Exception:
            unread = []
        for inf in unread:
            if inf.get("delivery_status") == "suppressed":
                continue
            if cloud_restricted and _is_private_overview_item(inf):
                continue
            raw_tier = str(inf.get("tier") or "info")
            eff_tier: Literal["work_complete", "alert", "info"] = (
                "alert"
                if raw_tier == "alert"
                else ("work_complete" if raw_tier == "work_complete" else "info")
            )
            raw_urg = inf.get("urgency")
            eff_urg = resolve_inform_urgency(
                eff_tier,
                raw_urg if raw_urg in ("low", "normal", "urgent") else None,
            )
            if eff_urg not in ("normal", "urgent"):
                continue
            inf_id = str(inf["id"])
            raw_meta = inf.get("metadata")
            meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
            meta["tier"] = eff_tier
            items.append(
                AttentionItemResponse(
                    id=inf_id,
                    short_id=short_handle(inf_id),
                    kind="inform",
                    urgency=_norm_urgency(eff_urg, "normal"),
                    title=str(inf.get("title") or inf.get("source") or inf_id),
                    summary=str(inf.get("body") or "")[:400],
                    source=str(inf.get("source") or "api"),
                    status="unread",
                    created_at=str(inf["created_at"]) if inf.get("created_at") else None,
                    metadata=meta,
                )
            )

    items.sort(key=lambda it: (-_URGENCY_RANK.get(it.urgency, 2), it.created_at or ""))
    return AttentionQueueResponse(
        count=len(items),
        urgent_count=sum(1 for i in items if i.urgency == "urgent"),
        normal_count=sum(1 for i in items if i.urgency == "normal"),
        low_count=sum(1 for i in items if i.urgency == "low"),
        items=items,
    )


def resolve_biofeedback_reader(ctx: GatewayContext, request: Request) -> Any:
    """Resolve active BioFeedbackSnapshotReader from context, app.state, or lazy factory."""
    if ctx.biofeedback is not None:
        return ctx.biofeedback
    state_reader = getattr(request.app.state, "biofeedback", None)
    if state_reader is not None:
        return state_reader
    return ctx.get_biofeedback_reader()


async def handle_biofeedback_log(
    ctx: GatewayContext,
    request: Request,
    *,
    body: dict[str, Any],
    default_source: str | None = None,
    include_ui_snapshot: bool = False,
    record_desktop_interaction: bool = False,
    audit_ui_mutation: bool = False,
) -> JSONResponse:
    """Shared domain-to-HTTP handler for 0-LLM BioFeedback writes across ``/v1`` and ``/ui``."""
    if not ctx.config.biofeedback.enabled:
        return JSONResponse(
            {"ok": False, "error": "Bio-Feedback is disabled in gateway config"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    payload_in = dict(body)
    if default_source is not None and "source" not in payload_in:
        payload_in["source"] = default_source
    try:
        req = BioFeedbackLogRequest.model_validate(payload_in)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)},
            status_code=422,
            headers=NO_STORE_HEADERS,
        )
    reader = resolve_biofeedback_reader(ctx, request)
    if reader is None or not hasattr(reader, "log_entry"):
        reader = BioFeedbackSnapshotReader(ctx.config.biofeedback)
    try:
        entry, snapshot = reader.log_entry(req)
    except PermissionError as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    except OSError as exc:
        return JSONResponse(
            {"ok": False, "error": f"Failed to write biofeedback log: {exc}"},
            status_code=500,
            headers=NO_STORE_HEADERS,
        )
    if record_desktop_interaction and ctx.presence is not None:
        ctx.presence.record_interaction("desktop")
    ctx.event_bus.publish(
        "biofeedback",
        {"action": "logged", "date": entry.get("date"), "kind": entry.get("kind")},
    )
    if audit_ui_mutation:
        await ctx.log_ui_mutation(
            "biofeedback_log",
            f"logged 0-LLM biofeedback ({entry.get('kind')}) to body.jsonl",
            {"date": entry.get("date"), "kind": entry.get("kind"), "source": entry.get("source")},
        )
    if include_ui_snapshot:
        return JSONResponse(
            {
                "ok": True,
                "entry": entry,
                "snapshot": snapshot.model_dump(mode="json"),
            },
            status_code=201,
            headers=NO_STORE_HEADERS,
        )
    # Strict Bearer non-PII boundary: return only BioFeedbackSummaryResponse (never 14-day snapshot)
    summary = reader.summary()
    return JSONResponse(
        {
            "ok": True,
            "entry": entry,
            "summary": summary.model_dump(mode="json"),
        },
        status_code=201,
        headers=NO_STORE_HEADERS,
    )


async def handle_biofeedback_checkin(
    ctx: GatewayContext,
    request: Request,
    *,
    source: str,
    audit_ui_mutation: bool = False,
    spawn_fn: Any = None,
) -> JSONResponse:
    """Shared domain-to-HTTP handler for async ``BioFeedback.ts checkin`` across ``/v1`` and ``/ui``."""
    if not ctx.config.biofeedback.enabled:
        return JSONResponse(
            {"ok": False, "error": "Bio-Feedback is disabled in gateway config"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    reader = resolve_biofeedback_reader(ctx, request)
    state_dir = getattr(reader, "state_dir", ctx.config.biofeedback.state_dir)
    spawner = spawn_fn or spawn_biofeedback_checkin
    ok, detail = await spawner(source=source, state_dir=state_dir)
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
    if ctx.presence is not None and source in ("desktop", "ui"):
        ctx.presence.record_interaction("desktop")
    if audit_ui_mutation:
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


async def handle_presence_dnd(
    ctx: GatewayContext,
    *,
    body: dict[str, Any],
    wrap_ui_ok: bool = False,
    audit_ui_mutation: bool = False,
) -> JSONResponse:
    """Shared domain-to-HTTP handler for manual DND updates across ``/v1`` and ``/ui``."""
    if ctx.presence is None:
        return JSONResponse({"error": "Presence state not configured"}, status_code=503)
    try:
        req = ManualDndRequest.model_validate(body)
    except (ValidationError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    snap = ctx.presence.set_manual_dnd(req.enabled, duration_seconds=req.duration_seconds)
    if audit_ui_mutation:
        await ctx.log_ui_mutation(
            "set_dnd",
            f"manual DND {'enabled' if req.enabled else 'disabled'}",
            {"enabled": req.enabled, "duration_seconds": req.duration_seconds},
        )
    ctx.event_bus.publish("presence", snap)
    payload = {"ok": True, "presence": snap, **snap} if wrap_ui_ok else snap
    return JSONResponse(payload, headers=NO_STORE_HEADERS)


async def handle_presence_routing(
    ctx: GatewayContext,
    *,
    body: dict[str, Any],
    wrap_ui_ok: bool = False,
    audit_ui_mutation: bool = False,
) -> JSONResponse:
    """Shared domain-to-HTTP handler for routing mode updates across ``/v1`` and ``/ui``."""
    if ctx.presence is None:
        return JSONResponse({"error": "Presence state not configured"}, status_code=503)
    try:
        req = RoutingModeUpdateRequest.model_validate(body)
    except (ValidationError, ValueError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=422)
    snap = ctx.presence.set_routing_mode(req.mode, duration_seconds=req.duration_seconds)
    if audit_ui_mutation:
        await ctx.log_ui_mutation(
            "set_routing_mode",
            f"routing mode set to {req.mode}",
            {"mode": req.mode, "duration_seconds": req.duration_seconds},
        )
    ctx.event_bus.publish("presence", snap)
    payload = {"ok": True, "presence": snap, **snap} if wrap_ui_ok else snap
    return JSONResponse(payload, headers=NO_STORE_HEADERS)


def build_principal_io_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/{informs,attachments,reactions,approvals,asks,attention,desktop,presence}."""

    async def create_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        try:
            body = InformCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        eff_sid, eff_title, eff_name = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            session_name=body.session_name,
        )
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        meta = strip_reserved_metadata(body.metadata)
        if eff_name and "session" not in meta:
            meta["session"] = eff_name

        summary_text = body.body.strip() or (
            f"[voice note] {body.voice_text.strip()}"
            if body.voice_text
            else (body.title or "inform")
        )
        attributed = bool(
            ctx.chat is not None
            and ctx.chat.is_busy
            and ctx.chat.note_outbound_reply(summary_text, source=eff_source)
        )

        try:
            result = await ctx.informs.create_inform(
                body=body.body,
                title=body.title,
                fields=body.fields,
                tier=body.tier,
                urgency=body.urgency,
                interaction_mode=body.interaction_mode,
                reaction_actions=body.reaction_actions,
                follow_up=body.follow_up,
                conversation_seed=(
                    body.conversation_seed.model_dump(mode="json")
                    if body.conversation_seed is not None
                    else None
                ),
                attachments=body.attachments,
                ui_surface=body.ui_surface,
                link_preview=(
                    body.link_preview.model_dump(mode="json")
                    if body.link_preview is not None
                    else None
                ),
                render_preview_card=body.render_preview_card,
                voice_note=body.voice_note,
                view_once=body.view_once,
                no_urgent=body.no_urgent,
                voice_text=body.voice_text,
                voice=body.voice,
                voice_model=body.voice_model,
                target_channel=body.target_channel,
                unread_timeout_seconds=body.unread_timeout_seconds,
                on_unread_timeout=body.on_unread_timeout,
                unread_timeout_action=body.unread_timeout_action,
                source=eff_source,
                caller_type=eff_type,
                llm=eff_llm,
                session_id=eff_sid,
                session_title=eff_title,
                idempotency_key=idem,
                metadata=meta,
                force_messenger=attributed,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except RuntimeError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        except Exception as exc:
            log.warning("Failed to create inform: %s", exc, exc_info=True)
            return JSONResponse({"error": f"Inform creation failed: {exc}"}, status_code=502)

        payload = {
            "ok": True,
            "inform_id": result["inform_id"],
            "urgency": result.get("urgency"),
            "routing_target": result["routing_target"],
            "routing_reason": result["routing_reason"],
            "delivery_status": result["delivery_status"],
            "attachment_ids": result["attachment_ids"],
            "deduplicated": result["deduplicated"],
        }
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {
                    "inform_id": result["inform_id"],
                    "delivery_status": result["delivery_status"],
                },
            )
        status_code = 200 if result.get("deduplicated") else 201
        return JSONResponse(payload, status_code=status_code)

    async def list_informs(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"informs": []})
        unread_only = request.query_params.get("unread", "").lower() in ("1", "true", "yes")
        delivery_status = request.query_params.get("delivery_status") or None
        tier = request.query_params.get("tier") or None
        try:
            limit = int(request.query_params.get("limit", "50"))
        except ValueError:
            limit = 50
        items = await ctx.informs.list_informs(
            unread_only=unread_only,
            delivery_status=delivery_status,
            tier=tier,
            limit=limit,
        )
        if is_cloud_restricted(request):
            items = [it for it in items if not _is_private_overview_item(it)]
        return JSONResponse({"informs": items})

    async def get_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        inform_id = request.path_params["inform_id"]
        item = await ctx.informs.get_inform(inform_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if is_cloud_restricted(request) and _is_private_overview_item(item):
            return JSONResponse(
                {"error": "Access to private inform is denied for cloud-restricted tokens"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        return JSONResponse(item)

    async def delete_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        inform_id = request.path_params["inform_id"]
        deleted = await ctx.informs.delete_inform(inform_id)
        if not deleted:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("informs", {"inform_id": inform_id, "deleted": True})
        return JSONResponse({"ok": True, "inform_id": inform_id})

    async def mark_inform_read(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        inform_id = request.path_params["inform_id"]
        raw = await request.body()
        if raw.strip():
            try:
                body = InformReadRequest.model_validate(json.loads(raw.decode("utf-8")))
            except (ValidationError, ValueError) as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
        else:
            body = InformReadRequest()
        updated = await ctx.informs.mark_read(
            inform_id,
            read_channel=body.read_channel,
            actor=body.actor,
            silent=body.silent,
        )
        if updated is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {"inform_id": inform_id, "read": True, "channel": body.read_channel},
            )
        return JSONResponse({"ok": True, "inform": updated})

    async def react_inform(request: Request) -> JSONResponse:
        if ctx.informs is None:
            return JSONResponse({"error": "Inform service not configured"}, status_code=503)
        inform_id = request.path_params["inform_id"]
        try:
            body = InformReactRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        res = await ctx.informs.react(inform_id, emoji=body.emoji, channel=body.channel)
        if res is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if getattr(ctx.informs, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "informs",
                {"inform_id": inform_id, "reacted_emoji": body.emoji, "channel": body.channel},
            )
        return JSONResponse(res)

    async def upload_attachment(request: Request) -> JSONResponse:
        if ctx.attachments is None:
            return JSONResponse({"error": "Attachment store not configured"}, status_code=503)
        try:
            form = await request.form()
        except Exception as exc:
            return JSONResponse({"error": f"Invalid multipart upload: {exc}"}, status_code=422)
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
                {"error": "Multipart form field 'file' is required"}, status_code=422
            )
        data = await upload.read()
        if not data:
            return JSONResponse({"error": "Uploaded file is empty"}, status_code=422)
        if len(data) > ctx.config.max_attachment_bytes:
            return JSONResponse(
                {"error": f"Attachment exceeds max size ({ctx.config.max_attachment_bytes} bytes)"},
                status_code=413,
            )
        try:
            rec = await ctx.attachments.store_bytes(
                data,
                owner_kind="upload",
                owner_id=None,
                source_channel="api",
                filename=upload.filename,
                mime_type=upload.content_type,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return JSONResponse(
            {"ok": True, "attachment_id": rec.id, "attachment": rec.to_dict()},
            status_code=201,
        )

    async def get_attachment(request: Request) -> Response:
        if ctx.attachments is None:
            return JSONResponse({"error": "Attachment store not configured"}, status_code=503)
        att_id = request.path_params["attachment_id"]
        rec = await ctx.attachments.get(att_id)
        if rec is None:
            return JSONResponse({"error": "Attachment not found"}, status_code=404)
        if is_cloud_restricted(request):
            src_ch = str(rec.source_channel or "").strip().lower()
            owner_k = str(rec.owner_kind or "").strip().lower()
            if src_ch in _PRIVATE_ATTACHMENT_CHANNELS or owner_k == "chat_turn":
                return JSONResponse(
                    {"error": "Access to private attachment is denied for cloud-restricted tokens"},
                    status_code=403,
                    headers=NO_STORE_HEADERS,
                )
            if owner_k == "inform" and rec.owner_id and ctx.informs is not None:
                inf = await ctx.informs.get_inform(rec.owner_id)
                if inf is not None and _is_private_overview_item(inf):
                    return JSONResponse(
                        {
                            "error": (
                                "Access to private attachment is denied for cloud-restricted tokens"
                            )
                        },
                        status_code=403,
                        headers=NO_STORE_HEADERS,
                    )
        try:
            data = ctx.attachments.read_bytes(rec)
        except OSError:
            return JSONResponse({"error": "Attachment content missing"}, status_code=404)
        return Response(
            content=data,
            media_type=rec.mime_type,
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Disposition": f'attachment; filename="{rec.filename}"',
                "Cache-Control": "private, no-store",
            },
        )

    async def send_reaction(request: Request) -> JSONResponse:
        try:
            body = ReactionRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        target_ts = body.target_ts
        if target_ts is None and ctx.chat is not None:
            target_ts = ctx.chat.last_inbound_envelope_ts
        if target_ts is None:
            return JSONResponse(
                {"error": "target_ts is required when no recent inbound message exists"},
                status_code=400,
            )
        if body.remove:
            await ctx.channel.remove_reaction(body.emoji, int(target_ts))
            return JSONResponse(
                {"ok": True, "emoji": body.emoji, "target_ts": int(target_ts), "removed": True}
            )
        await ctx.channel.send_reaction(body.emoji, int(target_ts))
        return JSONResponse({"ok": True, "emoji": body.emoji, "target_ts": int(target_ts)})

    async def create_approval(request: Request) -> JSONResponse:
        try:
            body = ApprovalCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        clean_metadata = strip_reserved_metadata(body.metadata)
        eff_sid, eff_title, eff_name = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            session_name=body.session_name,
        )
        if eff_name and "session" not in clean_metadata:
            clean_metadata["session"] = eff_name

        try:
            if ctx.routing is not None:
                approval = await ctx.routing.route_approval(
                    source=eff_source,
                    title=body.title,
                    summary=body.summary,
                    risk=body.risk,
                    urgency=body.urgency,
                    mode=body.mode,
                    ttl_seconds=body.ttl_seconds,
                    target_channel=body.target_channel,
                    callback_url=body.callback_url,
                    action_hash=body.action_hash,
                    idempotency_key=idem,
                    tool_call_id=body.tool_call_id,
                    parent_tool_call_id=body.parent_tool_call_id,
                    plan_file_path=body.plan_file_path,
                    metadata=clean_metadata,
                    ui_surface=body.ui_surface,
                    origin_type=body.origin_type,
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                )
            else:
                approval = await ctx.approvals.create_approval(
                    source=eff_source,
                    title=body.title,
                    summary=body.summary,
                    risk=body.risk,
                    urgency=body.urgency,
                    mode=body.mode,
                    ttl_seconds=body.ttl_seconds,
                    target_channel=body.target_channel,
                    callback_url=body.callback_url,
                    action_hash=body.action_hash,
                    idempotency_key=idem,
                    tool_call_id=body.tool_call_id,
                    parent_tool_call_id=body.parent_tool_call_id,
                    plan_file_path=body.plan_file_path,
                    metadata=clean_metadata,
                    ui_surface=body.ui_surface,
                    session_id=eff_sid,
                    session_title=eff_title,
                )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        if approval.get("status") == "pending" and ctx.db is not None:
            try:
                await ctx.db.insert_gateway_event(
                    event_kind="approval",
                    source=eff_source,
                    channel=str(approval.get("routing_target") or "attention_queue"),
                    summary=(
                        f"[approval:{approval['id']} pending] {body.title} "
                        f"(source={eff_source}, risk={approval.get('risk', body.risk)}, "
                        f"urgency={approval.get('urgency', 'normal')})"
                    ),
                    payload={
                        "approval_id": approval["id"],
                        "risk": approval.get("risk", body.risk),
                        "urgency": approval.get("urgency", "normal"),
                        "status": "pending",
                    },
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Failed to record approval gateway event", exc_info=True)

        if getattr(ctx.approvals, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "approvals", {"request_id": approval.get("id"), "status": approval.get("status")}
            )
        if approval.get("status") != "pending":
            return JSONResponse(approval, status_code=200)

        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else ctx.config.routing.default_approval_ttl_seconds
            )
            final = await ctx.approvals.wait_for_resolution(
                approval["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(approval, status_code=202)

    async def list_approvals(request: Request) -> JSONResponse:
        status = request.query_params.get("status")
        items = await ctx.approvals.list_approvals(status=status)
        if is_cloud_restricted(request):
            items = [it for it in items if not _is_private_overview_item(it)]
        return JSONResponse({"approvals": items})

    async def get_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        item = await ctx.approvals.get_approval(approval_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if is_cloud_restricted(request) and _is_private_overview_item(item):
            return JSONResponse(
                {"error": "Access to private approval is denied for cloud-restricted tokens"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        return JSONResponse(item)

    async def get_approval_plan(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        status_code, payload = await read_approval_plan(
            ctx,
            approval_id,
            cloud_restricted=is_cloud_restricted(request),
        )
        return JSONResponse(
            payload,
            status_code=status_code,
            headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
        )

    async def resolve_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        try:
            body = ApprovalResolveRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        resolved = await ctx.approvals.resolve_approval(
            approval_id,
            decision=body.decision,
            resolved_by=body.resolved_by,
            note=body.note,
        )
        if resolved is None:
            existing = await ctx.approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        if ctx.presence is not None and body.resolved_by.startswith(("desktop", "ui", "terminal")):
            ctx.presence.record_interaction("desktop")
        if getattr(ctx.approvals, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "approvals", {"request_id": approval_id, "status": resolved.get("status")}
            )
        return JSONResponse(resolved)

    async def cancel_approval(request: Request) -> JSONResponse:
        approval_id = request.path_params["approval_id"]
        resolved = await ctx.approvals.resolve_approval(
            approval_id,
            decision="cancelled",
            resolved_by="api:cancel",
        )
        if resolved is None:
            existing = await ctx.approvals.get_approval(approval_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Approval already finalized", "approval": existing},
                status_code=409,
            )
        if getattr(ctx.approvals, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("approvals", {"request_id": approval_id, "status": "cancelled"})
        return JSONResponse(resolved)

    async def create_ask(request: Request) -> JSONResponse:
        try:
            body = AskCreateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        eff_source, eff_type, eff_llm = resolve_caller_meta(
            request,
            source=body.source,
            caller_type=body.caller_type,
            llm=body.llm,
        )
        ui_surface = body.ui_surface
        idem = body.idempotency_key or request.headers.get("idempotency-key")
        meta = strip_reserved_metadata(body.metadata)
        eff_sid, eff_title, eff_name = resolve_session_meta(
            request,
            session_id=body.session_id,
            session_title=body.session_title,
            session_name=body.session_name,
        )
        if eff_name and "session" not in meta:
            meta["session"] = eff_name

        if ctx.routing is not None:
            try:
                res = await ctx.routing.route_ask(
                    source=eff_source,
                    question=body.question,
                    options=body.options,
                    allow_multiple=body.allow_multiple,
                    free_text=body.free_text,
                    default_option=body.default_option,
                    urgency=body.urgency,
                    mode=body.mode,
                    ttl_seconds=body.ttl_seconds,
                    target_channel=body.target_channel,
                    idempotency_key=idem,
                    metadata=meta,
                    ui_surface=ui_surface,
                    origin_type=body.origin_type,
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                )
            except ValueError as exc:
                return JSONResponse({"error": str(exc)}, status_code=422)
            if ctx.chat is not None and ctx.chat.is_busy:
                ctx.chat.note_outbound_reply(f"[Question] {body.question}", source=eff_source)
            if ctx.asks is None or getattr(ctx.asks, "_event_bus", None) is not ctx.event_bus:
                ctx.event_bus.publish(
                    "asks", {"request_id": res.get("id"), "status": res.get("status")}
                )
            code = 202 if res.get("status") == "pending" else 200
            return JSONResponse(res, status_code=code)

        if ctx.asks is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        try:
            ask = await ctx.asks.create_ask(
                source=eff_source,
                question=body.question,
                options=body.options,
                allow_multiple=body.allow_multiple,
                free_text=body.free_text or len(body.options) < 2,
                default_option=body.default_option,
                urgency=body.urgency,
                ttl_seconds=body.ttl_seconds,
                target_channel=body.target_channel,
                idempotency_key=idem,
                metadata={**meta, "mode": body.mode},
                ui_surface=ui_surface,
                session_id=eff_sid,
                session_title=eff_title,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)

        attributed = bool(
            ctx.chat is not None
            and ctx.chat.is_busy
            and ctx.chat.note_outbound_reply(f"[Question] {body.question}", source=eff_source)
        )
        if not attributed and ctx.db is not None:
            try:
                await ctx.db.insert_gateway_event(
                    event_kind="ask",
                    source=eff_source,
                    channel="messenger",
                    summary=f"[ask:{ask['id']}] {body.question} ({', '.join(body.options)})",
                    payload={"ask_id": ask["id"], "options": body.options},
                    caller_type=eff_type,
                    llm=eff_llm,
                    session_id=eff_sid,
                    session_title=eff_title,
                    ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Failed to record ask gateway event", exc_info=True)

        if getattr(ctx.asks, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish(
                "asks", {"request_id": ask.get("id"), "status": ask.get("status")}
            )
        if body.mode == "wait":
            ttl = (
                body.ttl_seconds
                if body.ttl_seconds is not None
                else ctx.config.routing.default_approval_ttl_seconds
            )
            final = await ctx.asks.wait_for_resolution(
                ask["id"],
                timeout_seconds=float(ttl) + 2.0,
            )
            return JSONResponse(final, status_code=200)
        return JSONResponse(ask, status_code=202)

    async def list_asks(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"asks": []})
        status = request.query_params.get("status")
        items = await ctx.asks.list_asks(status=status)
        if is_cloud_restricted(request):
            items = [it for it in items if not _is_private_overview_item(it)]
        return JSONResponse({"asks": items})

    async def get_ask(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        item = await ctx.asks.get_ask(ask_id)
        if item is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        if is_cloud_restricted(request) and _is_private_overview_item(item):
            return JSONResponse(
                {"error": "Access to private ask is denied for cloud-restricted tokens"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        return JSONResponse(item)

    async def answer_ask(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"error": "Ask service not configured"}, status_code=503)
        ask_id = request.path_params["ask_id"]
        try:
            body = AskAnswerRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        res = await ctx.asks.answer_ask(
            ask_id,
            selected_options=body.selected_options,
            answer=body.answer,
            form_answers=body.form_answers,
            resolved_by=body.resolved_by,
        )
        if res is None:
            return JSONResponse(
                {"error": f"Ask {ask_id} not found or already resolved"}, status_code=409
            )
        if ctx.presence is not None and body.resolved_by.startswith(("desktop", "ui", "terminal")):
            ctx.presence.record_interaction("desktop")
        if getattr(ctx.asks, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("asks", {"request_id": ask_id, "status": res.get("status")})
        return JSONResponse(res)

    async def cancel_ask(request: Request) -> JSONResponse:
        if ctx.asks is None:
            return JSONResponse({"error": "Not found"}, status_code=404)
        ask_id = request.path_params["ask_id"]
        closed = await ctx.asks.close_ask(ask_id, status="cancelled", resolved_by="api:cancel")
        if closed is None:
            existing = await ctx.asks.get_ask(ask_id)
            if existing is None:
                return JSONResponse({"error": "Not found"}, status_code=404)
            return JSONResponse(
                {"error": "Ask already finalized", "ask": existing},
                status_code=409,
            )
        if getattr(ctx.asks, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("asks", {"request_id": ask_id, "status": "cancelled"})
        return JSONResponse(closed)

    async def get_attention(request: Request) -> JSONResponse:
        include_informs = request.query_params.get("include_informs", "").strip().lower() in (
            "1",
            "true",
            "yes",
        )
        queue = await build_attention_queue(
            ctx,
            include_informs=include_informs,
            cloud_restricted=is_cloud_restricted(request),
        )
        return JSONResponse(
            queue.model_dump(mode="json"),
            headers={"Cache-Control": "no-store"},
        )

    async def get_biofeedback_summary(request: Request) -> JSONResponse:
        """Strictly non-PII (Bio)-Feedback availability/timestamps/staleness for Bearer clients."""
        reader = resolve_biofeedback_reader(ctx, request)
        if reader is None or not hasattr(reader, "summary"):
            payload = BioFeedbackSummaryResponse()
        else:
            raw = reader.summary()
            payload = (
                raw
                if isinstance(raw, BioFeedbackSummaryResponse)
                else BioFeedbackSummaryResponse.model_validate(raw)
            )
        return JSONResponse(
            payload.model_dump(mode="json"),
            headers=NO_STORE_HEADERS,
        )

    async def log_biofeedback(request: Request) -> JSONResponse:
        """Role-gated 0-LLM BioFeedback & Bodyscale write to ``body.jsonl`` (Bearer parity with ``/ui/biofeedback/log``)."""
        if caller_role(request) not in ("admin", "coordinator", "desktop-bridge"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Bio-Feedback log requires admin, coordinator, or desktop-bridge role token",
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            raw = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        return await handle_biofeedback_log(
            ctx,
            request,
            body=raw,
            default_source="api",
            include_ui_snapshot=False,
        )

    async def trigger_biofeedback_checkin(request: Request) -> JSONResponse:
        """Role-gated async trigger for local ``BioFeedback.ts checkin`` (spawns with role='limited')."""
        if caller_role(request) not in ("admin", "coordinator", "desktop-bridge"):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Bio-Feedback check-in requires admin, coordinator, or desktop-bridge role token",
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        source = "desktop"
        raw_body = await request.body()
        if raw_body.strip():
            try:
                parsed = json.loads(raw_body.decode("utf-8"))
                if isinstance(parsed, dict) and isinstance(parsed.get("source"), str):
                    cand = parsed["source"].strip().lower()
                    if cand in ("desktop", "ui", "api", "cli", "signal"):
                        source = cand
            except ValueError:
                return JSONResponse(
                    {"ok": False, "error": "Invalid JSON body"},
                    status_code=400,
                    headers=NO_STORE_HEADERS,
                )
        return await handle_biofeedback_checkin(ctx, request, source=source)

    async def get_presence(_request: Request) -> JSONResponse:
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        return JSONResponse(ctx.presence.snapshot())

    async def update_desktop_presence(request: Request) -> JSONResponse:
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = DesktopPresenceUpdateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        before = ctx.presence.routing_signature()
        returned = ctx.presence.update_desktop_state(
            active=body.active,
            idle_ms=body.idle_ms,
            locked=body.locked,
            dnd=body.dnd,
            connected=body.connected,
            desktop_music=body.desktop_music,
            mic_recording=body.mic_recording,
        )
        snap = ctx.presence.snapshot()
        snap["returned_from_afk"] = returned
        if ctx.presence.routing_signature() != before:
            ctx.event_bus.publish("presence", snap)
        return JSONResponse(snap)

    async def update_mobile_presence(request: Request) -> JSONResponse:
        if ctx.presence is None:
            return JSONResponse({"error": "Presence state not configured"}, status_code=503)
        try:
            body = MobilePresenceUpdateRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        before = ctx.presence.routing_signature()
        call_changed = ctx.presence.update_mobile_state(body)
        snap = ctx.presence.snapshot()
        snap["call_state_changed"] = call_changed
        if ctx.presence.routing_signature() != before:
            ctx.event_bus.publish("presence", snap)
        return JSONResponse(snap)

    async def set_dnd(request: Request) -> JSONResponse:
        if caller_role(request) not in ("admin", "coordinator", "desktop-bridge"):
            return JSONResponse(
                {
                    "error": "Presence control route requires admin, coordinator, or desktop-bridge role token"
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            raw = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return await handle_presence_dnd(ctx, body=raw)

    async def set_routing_mode(request: Request) -> JSONResponse:
        if caller_role(request) not in ("admin", "coordinator", "desktop-bridge"):
            return JSONResponse(
                {
                    "error": "Presence control route requires admin, coordinator, or desktop-bridge role token"
                },
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        try:
            raw = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        return await handle_presence_routing(ctx, body=raw)

    async def desktop_dismissed(request: Request) -> JSONResponse:
        try:
            body = DesktopDismissedRequest.model_validate(await request.json())
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        if ctx.routing is None:
            return JSONResponse({"error": "Routing engine not configured"}, status_code=503)
        dismissed_res = await ctx.routing.handle_desktop_dismissed(
            request_id=body.request_id, kind=body.kind
        )
        topic = "approvals" if body.kind == "approval" else "asks"
        ctx.event_bus.publish(
            topic,
            {"action": "desktop_dismissed", "request_id": body.request_id, "kind": body.kind},
        )
        return JSONResponse(dismissed_res)

    return [
        Route("/v1/informs", create_inform, methods=["POST"]),
        Route("/v1/informs", list_informs, methods=["GET"]),
        Route("/v1/informs/{inform_id}", get_inform, methods=["GET"]),
        Route("/v1/informs/{inform_id}", delete_inform, methods=["DELETE"]),
        Route("/v1/informs/{inform_id}/read", mark_inform_read, methods=["POST"]),
        Route("/v1/informs/{inform_id}/react", react_inform, methods=["POST"]),
        Route("/v1/attachments", upload_attachment, methods=["POST"]),
        Route("/v1/attachments/{attachment_id}", get_attachment, methods=["GET"]),
        Route("/v1/reactions", send_reaction, methods=["POST"]),
        Route("/v1/attention", get_attention, methods=["GET"]),
        Route("/v1/approvals", create_approval, methods=["POST"]),
        Route("/v1/approvals", list_approvals, methods=["GET"]),
        Route("/v1/approvals/{approval_id}", get_approval, methods=["GET"]),
        Route("/v1/approvals/{approval_id}/plan", get_approval_plan, methods=["GET"]),
        Route("/v1/approvals/{approval_id}/resolve", resolve_approval, methods=["POST"]),
        Route("/v1/approvals/{approval_id}", cancel_approval, methods=["DELETE"]),
        Route("/v1/asks", create_ask, methods=["POST"]),
        Route("/v1/asks", list_asks, methods=["GET"]),
        Route("/v1/asks/{ask_id}", get_ask, methods=["GET"]),
        Route("/v1/asks/{ask_id}/answer", answer_ask, methods=["POST"]),
        Route("/v1/asks/{ask_id}", cancel_ask, methods=["DELETE"]),
        Route("/v1/desktop/dismissed", desktop_dismissed, methods=["POST"]),
        Route("/v1/biofeedback/summary", get_biofeedback_summary, methods=["GET"]),
        Route("/v1/biofeedback/log", log_biofeedback, methods=["POST"]),
        Route("/v1/biofeedback/checkin", trigger_biofeedback_checkin, methods=["POST"]),
        Route("/v1/presence", get_presence, methods=["GET"]),
        Route("/v1/presence/desktop", update_desktop_presence, methods=["POST"]),
        Route("/v1/presence/mobile", update_mobile_presence, methods=["POST"]),
        Route("/v1/presence/dnd", set_dnd, methods=["POST"]),
        Route("/v1/presence/routing", set_routing_mode, methods=["POST"]),
    ]
