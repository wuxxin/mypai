"""Public (/v1/board/*), internal guardrail (/internal/board/*), and shared Work Board HTTP handlers."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.board import (
    BoardAmbiguousHandleError,
    BoardError,
    validate_board_artifact_dir,
)
from mypai.gateway.board_schemas import (
    BoardAuthorizeStageRequest,
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardMergeRequest,
    BoardParkRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardReorderRequest,
    BoardReplanRequest,
    BoardRequestChangesRequest,
    BoardStageCompleteRequest,
    BoardVerifyAllRequest,
    BoardVerifyApplicableRequest,
)
from mypai.gateway.context import GatewayContext
from mypai.gateway.overview import compute_board_summary
from mypai.gateway.role_auth import is_cloud_restricted
from mypai.gateway.routes.common import (
    NO_STORE_HEADERS,
    parse_limit_param,
    parse_since_param,
    read_json_dict,
)
from mypai.ids import short_handle

MutationHook = Callable[[str, str, dict[str, Any]], Awaitable[None]]

_DIFF_HTML_HEADERS: dict[str, str] = {
    "Content-Type": "text/html; charset=utf-8",
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": (
        "sandbox allow-scripts; default-src 'none'; "
        "style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "img-src data:; frame-ancestors 'self';"
    ),
}

_CLOUD_PRIVATE_CARD_ERROR = (
    "Cloud-restricted tokens cannot access or mutate private_required Work Board cards"
)


def _api_actor(request: Request) -> str:
    """Resolve an API caller actor label (never 'principal'; downgrades require UI or Signal)."""
    raw = (request.headers.get("x-mypai-source") or "").strip()
    if not raw or raw.lower() == "principal":
        return "api"
    return f"api:{raw[:64]}"


def _parse_tail(raw: str | None, *, default: int = 80) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'tail' must be an integer") from exc
    return max(1, min(value, 500))


def _board_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, BoardError):
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        if isinstance(exc, BoardAmbiguousHandleError):
            payload["matches"] = exc.matches
        return JSONResponse(payload, status_code=exc.status_code, headers=NO_STORE_HEADERS)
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
    return JSONResponse(
        {"ok": False, "error": str(exc)},
        status_code=status_code,
        headers=NO_STORE_HEADERS,
    )


def _require_board(ctx: GatewayContext) -> tuple[Any, JSONResponse | None]:
    board = getattr(ctx, "board", None)
    if board is None:
        return None, JSONResponse(
            {"ok": False, "error": "Work Board service is not configured"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    return board, None


def _ensure_v1_board_publish(
    ctx: GatewayContext, action: str, payload: dict[str, Any] | None = None
) -> None:
    if getattr(ctx.board, "_event_bus", None) is not ctx.event_bus:
        ctx.event_bus.publish("board", {"action": action, **(payload or {})})


def _is_non_private_card(card: Any) -> bool:
    if not isinstance(card, dict):
        return False
    return str(card.get("privacy_scope") or "private_required").strip().lower() == "non_private"


async def _enforce_cloud_card_access(
    board: Any,
    card_id: str,
    *,
    cloud_restricted: bool,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    """Fail-closed check blocking cloud-restricted tokens from reading/mutating private cards."""
    if not cloud_restricted:
        return None, None
    try:
        card = await board.get_card(card_id)
    except Exception as exc:
        return None, _board_error_response(exc)
    if not _is_non_private_card(card):
        return None, JSONResponse(
            {"ok": False, "error": _CLOUD_PRIVATE_CARD_ERROR},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    return card, None


async def _parse_body_json(
    request: Request,
    *,
    allow_empty: bool = False,
    bad_json_status: int = 422,
) -> tuple[dict[str, Any] | None, JSONResponse | None]:
    try:
        return await read_json_dict(request, allow_empty=allow_empty), None
    except ValueError as exc:
        return None, JSONResponse(
            {"ok": False, "error": str(exc)},
            status_code=bad_json_status,
            headers=NO_STORE_HEADERS,
        )


async def handle_board_list_cards(
    ctx: GatewayContext,
    request: Request,
    *,
    cloud_restricted: bool = False,
    include_count: bool = True,
) -> JSONResponse:
    """Shared GET /{v1,ui}/board/cards handler (filters private cards for cloud-restricted tokens)."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    try:
        limit = parse_limit_param(request.query_params.get("limit"), default=200, maximum=500)
        since = parse_since_param(request.query_params.get("since"))
    except ValueError as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    status = request.query_params.get("status", "").strip() or None
    privacy_scope = request.query_params.get("privacy_scope", "").strip().lower() or None
    if privacy_scope is not None and privacy_scope not in ("private_required", "non_private"):
        return JSONResponse(
            {
                "ok": False,
                "error": "Query parameter 'privacy_scope' must be 'private_required' or 'non_private'",
            },
            status_code=422,
            headers=NO_STORE_HEADERS,
        )
    if cloud_restricted:
        if privacy_scope == "private_required":
            return JSONResponse(
                {"ok": False, "error": _CLOUD_PRIVATE_CARD_ERROR},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        privacy_scope = "non_private"
    try:
        cards = await board.list_cards(
            status=status,
            privacy_scope=privacy_scope,
            since=since,
            limit=limit,
        )
    except Exception as exc:
        return _board_error_response(exc)
    if cloud_restricted:
        cards = [c for c in cards if _is_non_private_card(c)]
    payload: dict[str, Any] = {"cards": cards}
    if include_count:
        payload["count"] = len(cards)
    return JSONResponse(payload, headers=NO_STORE_HEADERS)


async def handle_board_create_card(
    ctx: GatewayContext,
    request: Request,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    raw, body_err = await _parse_body_json(request, bad_json_status=bad_json_status)
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    if not raw.get("idempotency_key"):
        hdr_idem = request.headers.get("idempotency-key", "").strip()
        if hdr_idem:
            raw["idempotency_key"] = hdr_idem
    try:
        req = BoardCardCreateRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    if cloud_restricted and req.privacy_scope != "non_private":
        return JSONResponse(
            {
                "ok": False,
                "error": "Cloud-restricted tokens may only create non_private Work Board cards",
            },
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    try:
        card = await board.create_card(req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_create",
            f"created board card {card.get('id', '')}",
            {"card_id": card.get("id")},
        )
    else:
        _ensure_v1_board_publish(ctx, "created", {"card_id": card.get("id")})
    return JSONResponse({"ok": True, "card": card}, status_code=201, headers=NO_STORE_HEADERS)


async def handle_board_get_card(
    ctx: GatewayContext,
    card_id: str,
    *,
    cloud_restricted: bool = False,
    include_details: bool = False,
) -> JSONResponse:
    """Shared GET /{v1,ui}/board/cards/{card_id} handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    try:
        card = await board.get_card(card_id)
    except Exception as exc:
        return _board_error_response(exc)
    if cloud_restricted and not _is_non_private_card(card):
        return JSONResponse(
            {"ok": False, "error": _CLOUD_PRIVATE_CARD_ERROR},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    if include_details:
        canonical_id = str(card["id"])
        try:
            evidence_packs = await board.list_evidence_packs(canonical_id)
            events = await board.list_events(canonical_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"card": card, "evidence_packs": evidence_packs, "events": events},
            headers=NO_STORE_HEADERS,
        )
    return JSONResponse({"card": card}, headers=NO_STORE_HEADERS)


async def handle_board_patch_card(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared PATCH /{v1,ui}/board/cards/{card_id} handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    raw, body_err = await _parse_body_json(request, bad_json_status=bad_json_status)
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardCardPatchRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    try:
        card = await board.patch_card(card_id, req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_patch",
            f"updated board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
    else:
        _ensure_v1_board_publish(ctx, "patched", {"card_id": card.get("id", card_id)})
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_delete_card(
    ctx: GatewayContext,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    ui_mode: bool = False,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared DELETE /{v1,ui}/board/cards/{card_id} handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        deleted = await board.delete_card(card_id, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if ui_mode:
        if not deleted:
            return JSONResponse(
                {"error": "Board card not found"}, status_code=404, headers=NO_STORE_HEADERS
            )
        if on_mutation is not None:
            await on_mutation(
                "board_delete",
                f"deleted board card {card_id}",
                {"card_id": card_id},
            )
        return JSONResponse({"ok": True, "deleted": True}, headers=NO_STORE_HEADERS)
    if deleted:
        _ensure_v1_board_publish(ctx, "deleted", {"card_id": card_id})
    return JSONResponse({"ok": deleted, "card_id": card_id}, headers=NO_STORE_HEADERS)


async def handle_board_promote_card(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/promote handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    raw, body_err = await _parse_body_json(
        request, allow_empty=True, bad_json_status=bad_json_status
    )
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardPromoteRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    if cloud_restricted and req.privacy_scope == "private_required":
        return JSONResponse(
            {"ok": False, "error": _CLOUD_PRIVATE_CARD_ERROR},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    try:
        card = await board.promote_card(card_id, req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_promote",
            f"promoted board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
    else:
        _ensure_v1_board_publish(ctx, "promoted", {"card_id": card.get("id", card_id)})
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_approve_plan(
    ctx: GatewayContext,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/approve-plan handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        card = await board.approve_plan(card_id, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_approve_plan",
            f"approved plan for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
    else:
        _ensure_v1_board_publish(ctx, "plan_approved", {"card_id": card.get("id", card_id)})
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_ship_card(
    ctx: GatewayContext,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/ship handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        card = await board.ship_card(card_id, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_ship",
            f"approved shipping for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
    else:
        _ensure_v1_board_publish(ctx, "ship_approved", {"card_id": card.get("id", card_id)})
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_request_changes(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/request-changes handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    raw, body_err = await _parse_body_json(request, bad_json_status=bad_json_status)
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardRequestChangesRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    try:
        card = await board.request_changes(card_id, req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_request_changes",
            f"requested changes on board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
    else:
        _ensure_v1_board_publish(ctx, "changes_requested", {"card_id": card.get("id", card_id)})
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_replan_card(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    include_mode: bool = True,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/replan handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    raw, body_err = await _parse_body_json(
        request, allow_empty=True, bad_json_status=bad_json_status
    )
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardReplanRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    try:
        card = await board.replan_card(card_id, req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_replan",
            f"sent board card {card.get('id', card_id)} back for replan ({req.mode})",
            {"card_id": card.get("id", card_id), "mode": req.mode},
        )
    else:
        _ensure_v1_board_publish(
            ctx,
            "replanned",
            {"card_id": card.get("id", card_id), "mode": req.mode},
        )
    payload: dict[str, Any] = {"ok": True, "card": card}
    if include_mode:
        payload["mode"] = req.mode
    return JSONResponse(payload, headers=NO_STORE_HEADERS)


async def handle_board_park_card(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/park handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    raw, body_err = await _parse_body_json(
        request, allow_empty=True, bad_json_status=bad_json_status
    )
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardParkRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    try:
        card = await board.park_card(card_id, req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_park",
            f"parked board card {card.get('id', card_id)} ({req.reason})",
            {"card_id": card.get("id", card_id), "reason": req.reason},
        )
    else:
        _ensure_v1_board_publish(ctx, "parked", {"card_id": card.get("id", card_id)})
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_resume_card(
    ctx: GatewayContext,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/resume handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        card = await board.resume_card(card_id, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_resume",
            f"resumed board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
    else:
        _ensure_v1_board_publish(ctx, "resumed", {"card_id": card.get("id", card_id)})
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_update_privacy_scope(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/privacy-scope handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    raw, body_err = await _parse_body_json(request, bad_json_status=bad_json_status)
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardPrivacyScopeUpdateRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    if cloud_restricted and req.privacy_scope == "private_required":
        return JSONResponse(
            {"ok": False, "error": _CLOUD_PRIVATE_CARD_ERROR},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    try:
        card = await board.update_privacy_scope(card_id, req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_privacy_scope",
            f"updated privacy_scope for board card {card.get('id', card_id)} to {req.privacy_scope}",
            {"card_id": card.get("id", card_id), "privacy_scope": req.privacy_scope},
        )
    else:
        _ensure_v1_board_publish(
            ctx,
            "privacy_scope_changed",
            {"card_id": card.get("id", card_id), "privacy_scope": req.privacy_scope},
        )
    return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)


async def handle_board_reorder(
    ctx: GatewayContext,
    request: Request,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/reorder handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    raw, body_err = await _parse_body_json(request, bad_json_status=bad_json_status)
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardReorderRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    if cloud_restricted:
        for cid in req.ordered_ids:
            _, access_err = await _enforce_cloud_card_access(board, cid, cloud_restricted=True)
            if access_err is not None:
                return access_err
    try:
        cards = await board.reorder_backlog(req.ordered_ids, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_reorder",
            f"reordered {len(req.ordered_ids)} backlog card(s)",
            {"ordered_ids": req.ordered_ids},
        )
    else:
        _ensure_v1_board_publish(ctx, "reordered", {"ordered_ids": req.ordered_ids})
    return JSONResponse({"ok": True, "cards": cards}, headers=NO_STORE_HEADERS)


async def handle_board_validity_calibration(
    ctx: GatewayContext,
    *,
    cloud_restricted: bool = False,
) -> JSONResponse:
    """Shared GET /{v1,ui}/board/validity-calibration handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    try:
        calibration = await board.get_validity_calibration()
    except Exception as exc:
        return _board_error_response(exc)
    payload = (
        calibration.model_dump(mode="json")
        if hasattr(calibration, "model_dump")
        else dict(calibration)
    )
    if cloud_restricted and isinstance(payload, dict) and isinstance(payload.get("recent"), list):
        try:
            non_private_cards = await board.list_cards(privacy_scope="non_private", limit=500)
            allowed_card_ids = {str(c["id"]) for c in non_private_cards if _is_non_private_card(c)}
        except Exception:
            allowed_card_ids = set()
        payload = dict(payload)
        payload["recent"] = [
            entry
            for entry in payload["recent"]
            if isinstance(entry, dict) and str(entry.get("card_id") or "") in allowed_card_ids
        ]
    return JSONResponse(payload, headers=NO_STORE_HEADERS)


async def handle_board_merge_card(
    ctx: GatewayContext,
    request: Request,
    target_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/merge handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    raw, body_err = await _parse_body_json(request, bad_json_status=bad_json_status)
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardMergeRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    effective_source = target_id if req.swap else req.source_id
    effective_target = req.source_id if req.swap else target_id
    if cloud_restricted:
        for cid in (effective_source, effective_target):
            _, access_err = await _enforce_cloud_card_access(board, cid, cloud_restricted=True)
            if access_err is not None:
                return access_err
    try:
        card = await board.merge_cards(effective_source, effective_target, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_merge",
            f"merged board card {effective_source} into {card.get('id', effective_target)}",
            {
                "card_id": card.get("id", effective_target),
                "source_id": effective_source,
                "swapped": req.swap,
            },
        )
    else:
        _ensure_v1_board_publish(
            ctx,
            "merged",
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
        },
        headers=NO_STORE_HEADERS,
    )


async def handle_board_verify_applicable(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/cards/{card_id}/verify-applicable handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    raw, body_err = await _parse_body_json(
        request, allow_empty=True, bad_json_status=bad_json_status
    )
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardVerifyApplicableRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    try:
        result = await board.verify_card_applicable(card_id, req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_verify_applicable",
            f"verified applicability of board card {result['card'].get('id', card_id)} ({result['outcome']})",
            {"card_id": result["card"].get("id", card_id), "outcome": result["outcome"]},
        )
    else:
        _ensure_v1_board_publish(
            ctx,
            "applicability_verified",
            {"card_id": result["card"].get("id", card_id), "outcome": result["outcome"]},
        )
    return JSONResponse(result, headers=NO_STORE_HEADERS)


async def handle_board_verify_all(
    ctx: GatewayContext,
    request: Request,
    *,
    actor: str,
    cloud_restricted: bool = False,
    bad_json_status: int = 422,
    on_mutation: MutationHook | None = None,
) -> JSONResponse:
    """Shared POST /{v1,ui}/board/verify-all handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    if cloud_restricted:
        return JSONResponse(
            {
                "ok": False,
                "error": "Cloud-restricted tokens cannot run bulk verify-all across private cards",
            },
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    raw, body_err = await _parse_body_json(
        request, allow_empty=True, bad_json_status=bad_json_status
    )
    if body_err is not None or raw is None:
        return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=400)
    try:
        req = BoardVerifyAllRequest.model_validate(raw)
    except (ValidationError, ValueError) as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    try:
        result = await board.verify_all_cards(req, actor=actor)
    except Exception as exc:
        return _board_error_response(exc)
    if on_mutation is not None:
        await on_mutation(
            "board_verify_all",
            f"verified applicability of {result.get('checked', 0)} board card(s)",
            {"checked": result.get("checked", 0), "counts": result.get("counts", {})},
        )
    else:
        _ensure_v1_board_publish(ctx, "verify_all", {"checked": result.get("checked", 0)})
    return JSONResponse(result, headers=NO_STORE_HEADERS)


async def handle_board_get_plan(
    ctx: GatewayContext,
    card_id: str,
    *,
    cloud_restricted: bool = False,
) -> JSONResponse:
    """Shared GET /{v1,ui}/board/cards/{card_id}/plan handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        payload = await board.get_card_plan(card_id)
    except Exception as exc:
        return _board_error_response(exc)
    return JSONResponse(payload, headers=NO_STORE_HEADERS)


async def handle_board_list_artifacts(
    ctx: GatewayContext,
    card_id: str,
    *,
    cloud_restricted: bool = False,
) -> JSONResponse:
    """Shared GET /{v1,ui}/board/cards/{card_id}/artifacts handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        artifacts = await board.list_card_artifacts(card_id)
    except Exception as exc:
        return _board_error_response(exc)
    return JSONResponse(
        {"artifacts": artifacts, "count": len(artifacts)},
        headers=NO_STORE_HEADERS,
    )


async def handle_board_read_artifact(
    ctx: GatewayContext,
    card_id: str,
    name: str,
    *,
    cloud_restricted: bool = False,
) -> JSONResponse:
    """Shared GET /{v1,ui}/board/cards/{card_id}/artifacts/{name:path} handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        artifact = await board.read_card_artifact(card_id, name)
    except Exception as exc:
        return _board_error_response(exc)
    return JSONResponse(artifact, headers=NO_STORE_HEADERS)


async def handle_board_get_run(
    ctx: GatewayContext,
    request: Request,
    card_id: str,
    *,
    cloud_restricted: bool = False,
) -> JSONResponse:
    """Shared GET /{v1,ui}/board/cards/{card_id}/run handler."""
    board, err = _require_board(ctx)
    if err is not None:
        return err
    _, access_err = await _enforce_cloud_card_access(
        board, card_id, cloud_restricted=cloud_restricted
    )
    if access_err is not None:
        return access_err
    try:
        tail = _parse_tail(request.query_params.get("tail"), default=80)
    except ValueError as exc:
        return JSONResponse(
            {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
        )
    try:
        run_data = await board.get_card_run(card_id, tail=tail)
    except Exception as exc:
        return _board_error_response(exc)
    return JSONResponse(run_data, headers=NO_STORE_HEADERS)


async def serve_evidence_diff_html(
    ctx: GatewayContext,
    card_id: str,
    pack_id: str,
    *,
    cloud_restricted: bool = False,
) -> Response:
    """Shared symlink-free diff.html reader for both ``/v1/board/...`` and ``/ui/board/...``."""
    board = getattr(ctx, "board", None)
    pack: dict[str, Any] | None = None
    if board is not None and hasattr(board, "get_evidence_pack"):
        try:
            pack = await board.get_evidence_pack(card_id, pack_id)
        except Exception as exc:
            return _board_error_response(exc)
    elif ctx.db is not None and hasattr(ctx.db, "get_board_evidence_pack"):
        pack = await ctx.db.get_board_evidence_pack(pack_id)
        if pack is None:
            return JSONResponse(
                {"error": "Evidence pack not found"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )
        pack_card_id = str(pack.get("card_id") or "")
        if (
            pack_card_id != card_id
            and short_handle(pack_card_id).upper() != card_id.strip().upper()
        ):
            return JSONResponse(
                {"error": "Evidence pack does not belong to card"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )
    else:
        return JSONResponse(
            {"error": "Work Board service not configured"},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )

    if pack is None:
        return JSONResponse(
            {"error": "Evidence pack not found"},
            status_code=404,
            headers=NO_STORE_HEADERS,
        )

    privacy_scope: str | None = None
    if board is not None and hasattr(board, "get_card"):
        try:
            card_rec = await board.get_card(str(pack.get("card_id") or card_id))
        except Exception:
            return JSONResponse(
                {"error": "Unable to verify card privacy scope"},
                status_code=500,
                headers=NO_STORE_HEADERS,
            )
        if not isinstance(card_rec, dict) or not card_rec.get("privacy_scope"):
            return JSONResponse(
                {"error": "Card privacy scope unavailable"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        privacy_scope = str(card_rec["privacy_scope"])
    elif ctx.db is not None and hasattr(ctx.db, "get_board_card"):
        try:
            card_rec = await ctx.db.get_board_card(str(pack.get("card_id") or card_id))
        except Exception:
            return JSONResponse(
                {"error": "Unable to verify card privacy scope"},
                status_code=500,
                headers=NO_STORE_HEADERS,
            )
        if not isinstance(card_rec, dict) or not card_rec.get("privacy_scope"):
            return JSONResponse(
                {"error": "Card privacy scope unavailable"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        privacy_scope = str(card_rec["privacy_scope"])

    if cloud_restricted and str(privacy_scope or "").strip().lower() != "non_private":
        return JSONResponse(
            {"ok": False, "error": _CLOUD_PRIVATE_CARD_ERROR},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )

    resolved_card_id = str(pack.get("card_id") or card_id).strip()
    try:
        artifact_dir = validate_board_artifact_dir(
            pack.get("artifact_dir") or "",
            local_work_root=ctx.config.board.local_work_root,
            cloud_work_root=ctx.config.board.cloud_work_root,
            privacy_scope=privacy_scope,
            card_id=resolved_card_id,
        )
        raw_diff_path = artifact_dir / "diff.html"
        if raw_diff_path.is_symlink():
            return JSONResponse(
                {"error": "Symlinked diff.html rejected"},
                status_code=403,
                headers=NO_STORE_HEADERS,
            )
        diff_path = raw_diff_path.resolve()
    except (ValueError, OSError) as exc:
        return JSONResponse({"error": str(exc)}, status_code=403, headers=NO_STORE_HEADERS)

    if diff_path.parent != artifact_dir:
        return JSONResponse(
            {"error": "Path traversal rejected"},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    if not diff_path.is_file():
        return JSONResponse(
            {"error": "diff.html not found"},
            status_code=404,
            headers=NO_STORE_HEADERS,
        )
    try:
        html_text = diff_path.read_text(encoding="utf-8")
    except OSError:
        return JSONResponse(
            {"error": "Unable to read diff.html"},
            status_code=404,
            headers=NO_STORE_HEADERS,
        )

    return HTMLResponse(html_text, headers=_DIFF_HTML_HEADERS)


def build_board_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/board/* and /internal/board/* routes (Bearer-authenticated)."""

    async def list_cards(request: Request) -> JSONResponse:
        return await handle_board_list_cards(
            ctx,
            request,
            cloud_restricted=is_cloud_restricted(request),
            include_count=True,
        )

    async def create_card(request: Request) -> JSONResponse:
        return await handle_board_create_card(
            ctx,
            request,
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def board_summary(request: Request) -> JSONResponse:
        board, err = _require_board(ctx)
        if err is not None:
            return err
        if is_cloud_restricted(request):
            cards = await board.list_cards(privacy_scope="non_private", limit=200)
            cards = [c for c in cards if _is_non_private_card(c)]
            summary = compute_board_summary(cards, ctx.config.board)
            return JSONResponse(summary, headers=NO_STORE_HEADERS)
        summary = await board.board_summary()
        return JSONResponse(summary, headers=NO_STORE_HEADERS)

    async def validity_calibration(request: Request) -> JSONResponse:
        return await handle_board_validity_calibration(
            ctx,
            cloud_restricted=is_cloud_restricted(request),
        )

    async def reorder_backlog(request: Request) -> JSONResponse:
        return await handle_board_reorder(
            ctx,
            request,
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def get_card(request: Request) -> JSONResponse:
        return await handle_board_get_card(
            ctx,
            str(request.path_params["card_id"]),
            cloud_restricted=is_cloud_restricted(request),
            include_details=False,
        )

    async def patch_card(request: Request) -> JSONResponse:
        return await handle_board_patch_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def delete_card(request: Request) -> JSONResponse:
        return await handle_board_delete_card(
            ctx,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
            ui_mode=False,
        )

    async def promote_card(request: Request) -> JSONResponse:
        return await handle_board_promote_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def approve_plan(request: Request) -> JSONResponse:
        return await handle_board_approve_plan(
            ctx,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def ship_card(request: Request) -> JSONResponse:
        return await handle_board_ship_card(
            ctx,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def request_changes(request: Request) -> JSONResponse:
        return await handle_board_request_changes(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def replan_card(request: Request) -> JSONResponse:
        return await handle_board_replan_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
            include_mode=True,
        )

    async def park_card(request: Request) -> JSONResponse:
        return await handle_board_park_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def resume_card(request: Request) -> JSONResponse:
        return await handle_board_resume_card(
            ctx,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def update_privacy_scope(request: Request) -> JSONResponse:
        return await handle_board_update_privacy_scope(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def merge_card(request: Request) -> JSONResponse:
        return await handle_board_merge_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def verify_card_applicable(request: Request) -> JSONResponse:
        return await handle_board_verify_applicable(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def verify_all_cards(request: Request) -> JSONResponse:
        return await handle_board_verify_all(
            ctx,
            request,
            actor=_api_actor(request),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def get_card_plan(request: Request) -> JSONResponse:
        return await handle_board_get_plan(
            ctx,
            str(request.path_params["card_id"]),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def list_card_artifacts(request: Request) -> JSONResponse:
        return await handle_board_list_artifacts(
            ctx,
            str(request.path_params["card_id"]),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def read_card_artifact(request: Request) -> JSONResponse:
        return await handle_board_read_artifact(
            ctx,
            str(request.path_params["card_id"]),
            str(request.path_params["name"]),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def get_card_run(request: Request) -> JSONResponse:
        return await handle_board_get_run(
            ctx,
            request,
            str(request.path_params["card_id"]),
            cloud_restricted=is_cloud_restricted(request),
        )

    async def list_evidence(request: Request) -> JSONResponse:
        board, err = _require_board(ctx)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        _, access_err = await _enforce_cloud_card_access(
            board, card_id, cloud_restricted=is_cloud_restricted(request)
        )
        if access_err is not None:
            return access_err
        try:
            packs = await board.list_evidence_packs(card_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"evidence_packs": packs, "count": len(packs)}, headers=NO_STORE_HEADERS
        )

    async def get_evidence(request: Request) -> JSONResponse:
        board, err = _require_board(ctx)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        pack_id = str(request.path_params["pack_id"])
        _, access_err = await _enforce_cloud_card_access(
            board, card_id, cloud_restricted=is_cloud_restricted(request)
        )
        if access_err is not None:
            return access_err
        try:
            pack = await board.get_evidence_pack(card_id, pack_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse({"evidence_pack": pack}, headers=NO_STORE_HEADERS)

    async def get_evidence_diff_html(request: Request) -> Response:
        card_id = str(request.path_params["card_id"])
        pack_id = str(request.path_params["pack_id"])
        return await serve_evidence_diff_html(
            ctx,
            card_id,
            pack_id,
            cloud_restricted=is_cloud_restricted(request),
        )

    async def list_events(request: Request) -> JSONResponse:
        board, err = _require_board(ctx)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        _, access_err = await _enforce_cloud_card_access(
            board, card_id, cloud_restricted=is_cloud_restricted(request)
        )
        if access_err is not None:
            return access_err
        try:
            limit = parse_limit_param(request.query_params.get("limit"), default=100, maximum=500)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            events = await board.list_events(card_id, limit=limit)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse({"events": events, "count": len(events)}, headers=NO_STORE_HEADERS)

    async def authorize_stage(request: Request) -> JSONResponse:
        board, err = _require_board(ctx)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        raw, body_err = await _parse_body_json(request)
        if body_err is not None or raw is None:
            return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=422)
        try:
            req = BoardAuthorizeStageRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await board.authorize_stage(card_id, req)
        except Exception as exc:
            return _board_error_response(exc)
        _ensure_v1_board_publish(ctx, "stage_authorized", {"card_id": card_id, "stage": req.stage})
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def stage_complete(request: Request) -> JSONResponse:
        board, err = _require_board(ctx)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        raw, body_err = await _parse_body_json(request)
        if body_err is not None or raw is None:
            return body_err or JSONResponse({"ok": False, "error": "Invalid body"}, status_code=422)
        try:
            req = BoardStageCompleteRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await board.complete_stage(card_id, req)
        except Exception as exc:
            return _board_error_response(exc)
        _ensure_v1_board_publish(ctx, "stage_completed", {"card_id": card_id, "stage": req.stage})
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    return [
        Route("/v1/board/cards", list_cards, methods=["GET"]),
        Route("/v1/board/cards", create_card, methods=["POST"]),
        Route("/v1/board/summary", board_summary, methods=["GET"]),
        Route("/v1/board/validity-calibration", validity_calibration, methods=["GET"]),
        Route("/v1/board/reorder", reorder_backlog, methods=["POST"]),
        Route("/v1/board/verify-all", verify_all_cards, methods=["POST"]),
        Route("/v1/board/cards/{card_id}", get_card, methods=["GET"]),
        Route("/v1/board/cards/{card_id}", patch_card, methods=["PATCH"]),
        Route("/v1/board/cards/{card_id}", delete_card, methods=["DELETE"]),
        Route("/v1/board/cards/{card_id}/promote", promote_card, methods=["POST"]),
        Route("/v1/board/cards/{card_id}/approve-plan", approve_plan, methods=["POST"]),
        Route("/v1/board/cards/{card_id}/ship", ship_card, methods=["POST"]),
        Route("/v1/board/cards/{card_id}/request-changes", request_changes, methods=["POST"]),
        Route("/v1/board/cards/{card_id}/replan", replan_card, methods=["POST"]),
        Route("/v1/board/cards/{card_id}/park", park_card, methods=["POST"]),
        Route("/v1/board/cards/{card_id}/resume", resume_card, methods=["POST"]),
        Route(
            "/v1/board/cards/{card_id}/privacy-scope",
            update_privacy_scope,
            methods=["POST"],
        ),
        Route("/v1/board/cards/{card_id}/merge", merge_card, methods=["POST"]),
        Route(
            "/v1/board/cards/{card_id}/verify-applicable",
            verify_card_applicable,
            methods=["POST"],
        ),
        Route("/v1/board/cards/{card_id}/plan", get_card_plan, methods=["GET"]),
        Route("/v1/board/cards/{card_id}/artifacts", list_card_artifacts, methods=["GET"]),
        Route(
            "/v1/board/cards/{card_id}/artifacts/{name:path}",
            read_card_artifact,
            methods=["GET"],
        ),
        Route("/v1/board/cards/{card_id}/run", get_card_run, methods=["GET"]),
        Route("/v1/board/cards/{card_id}/evidence", list_evidence, methods=["GET"]),
        Route("/v1/board/cards/{card_id}/evidence/{pack_id}", get_evidence, methods=["GET"]),
        Route(
            "/v1/board/cards/{card_id}/evidence/{pack_id}/diff.html",
            get_evidence_diff_html,
            methods=["GET"],
        ),
        Route("/v1/board/cards/{card_id}/events", list_events, methods=["GET"]),
        Route(
            "/internal/board/cards/{card_id}/authorize-stage",
            authorize_stage,
            methods=["POST"],
        ),
        Route(
            "/internal/board/cards/{card_id}/stage-complete",
            stage_complete,
            methods=["POST"],
        ),
    ]


__all__ = [
    "build_board_routes",
    "handle_board_approve_plan",
    "handle_board_create_card",
    "handle_board_delete_card",
    "handle_board_get_card",
    "handle_board_get_plan",
    "handle_board_get_run",
    "handle_board_list_artifacts",
    "handle_board_list_cards",
    "handle_board_merge_card",
    "handle_board_park_card",
    "handle_board_patch_card",
    "handle_board_promote_card",
    "handle_board_read_artifact",
    "handle_board_reorder",
    "handle_board_replan_card",
    "handle_board_request_changes",
    "handle_board_resume_card",
    "handle_board_ship_card",
    "handle_board_update_privacy_scope",
    "handle_board_validity_calibration",
    "handle_board_verify_all",
    "handle_board_verify_applicable",
    "serve_evidence_diff_html",
]
