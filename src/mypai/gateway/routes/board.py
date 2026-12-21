"""Public (/v1/board/*) and internal guardrail (/internal/board/*) Work Board HTTP routes."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.board import (
    BoardAmbiguousHandleError,
    BoardError,
)
from mypai.gateway.board_schemas import (
    BoardAuthorizeStageRequest,
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardParkRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardReorderRequest,
    BoardRequestChangesRequest,
    BoardStageCompleteRequest,
)
from mypai.gateway.context import GatewayContext

_NO_STORE = {"Cache-Control": "no-store"}


def _api_actor(request: Request) -> str:
    """Resolve an API caller actor label (never 'principal'; downgrades require UI or Signal)."""
    raw = (request.headers.get("x-mypai-source") or "").strip()
    if not raw or raw.lower() == "principal":
        return "api"
    return f"api:{raw[:64]}"


def _parse_limit(raw: str | None, *, default: int = 200) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'limit' must be an integer") from exc
    return max(1, min(value, 500))


def _parse_since(raw: str | None) -> datetime | None:
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("Query parameter 'since' must be an ISO-8601 timestamp") from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


async def _read_json_dict(request: Request, *, allow_empty: bool = False) -> dict[str, Any]:
    raw = await request.body()
    if not raw.strip():
        if allow_empty:
            return {}
        raise ValueError("Request body is required")
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except Exception as exc:
        raise ValueError("Invalid JSON body") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Request body must be a JSON object")
    return parsed


def _board_error_response(exc: BoardError) -> JSONResponse:
    payload: dict[str, Any] = {"ok": False, "error": str(exc)}
    if isinstance(exc, BoardAmbiguousHandleError):
        payload["matches"] = exc.matches
    return JSONResponse(payload, status_code=exc.status_code, headers=_NO_STORE)


def build_board_routes(ctx: GatewayContext) -> list[Route]:
    """Build /v1/board/* and /internal/board/* routes (Bearer-authenticated)."""

    def _require_board() -> JSONResponse | None:
        if ctx.board is None:
            return JSONResponse(
                {"ok": False, "error": "Work Board service is not configured"},
                status_code=503,
                headers=_NO_STORE,
            )
        return None

    def _ensure_board_publish(action: str, payload: dict[str, Any] | None = None) -> None:
        if getattr(ctx.board, "_event_bus", None) is not ctx.event_bus:
            ctx.event_bus.publish("board", {"action": action, **(payload or {})})

    async def list_cards(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        try:
            limit = _parse_limit(request.query_params.get("limit"), default=200)
            since = _parse_since(request.query_params.get("since"))
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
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
                headers=_NO_STORE,
            )
        cards = await ctx.board.list_cards(
            status=status,
            privacy_scope=privacy_scope,
            since=since,
            limit=limit,
        )
        return JSONResponse({"cards": cards, "count": len(cards)}, headers=_NO_STORE)

    async def create_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        try:
            raw = await _read_json_dict(request)
            if not raw.get("idempotency_key"):
                hdr_idem = request.headers.get("idempotency-key", "").strip()
                if hdr_idem:
                    raw["idempotency_key"] = hdr_idem
            req = BoardCardCreateRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            card = await ctx.board.create_card(req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("created", {"card_id": card.get("id")})
        return JSONResponse({"ok": True, "card": card}, status_code=201, headers=_NO_STORE)

    async def board_summary(_request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        summary = await ctx.board.board_summary()
        return JSONResponse(summary, headers=_NO_STORE)

    async def validity_calibration(_request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        calibration = await ctx.board.get_validity_calibration()
        return JSONResponse(calibration.model_dump(mode="json"), headers=_NO_STORE)

    async def reorder_backlog(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        try:
            raw = await _read_json_dict(request)
            req = BoardReorderRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            cards = await ctx.board.reorder_backlog(req.ordered_ids, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("reordered", {"ordered_ids": req.ordered_ids})
        return JSONResponse({"ok": True, "cards": cards}, headers=_NO_STORE)

    async def get_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            card = await ctx.board.get_card(card_id)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse({"card": card}, headers=_NO_STORE)

    async def patch_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await _read_json_dict(request)
            req = BoardCardPatchRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            card = await ctx.board.patch_card(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("patched", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def delete_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            deleted = await ctx.board.delete_card(card_id, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        if deleted:
            _ensure_board_publish("deleted", {"card_id": card_id})
        return JSONResponse({"ok": deleted, "card_id": card_id}, headers=_NO_STORE)

    async def promote_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await _read_json_dict(request, allow_empty=True)
            req = BoardPromoteRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            card = await ctx.board.promote_card(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("promoted", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def approve_plan(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            card = await ctx.board.approve_plan(card_id, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("plan_approved", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def ship_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            card = await ctx.board.ship_card(card_id, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("ship_approved", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def request_changes(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await _read_json_dict(request)
            req = BoardRequestChangesRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            card = await ctx.board.request_changes(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("changes_requested", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def replan_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            card = await ctx.board.replan_card(card_id, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("replanned", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def park_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await _read_json_dict(request, allow_empty=True)
            req = BoardParkRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            card = await ctx.board.park_card(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("parked", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def resume_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            card = await ctx.board.resume_card(card_id, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("resumed", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def update_privacy_scope(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await _read_json_dict(request)
            req = BoardPrivacyScopeUpdateRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            card = await ctx.board.update_privacy_scope(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish(
            "privacy_scope_changed",
            {"card_id": card.get("id", card_id), "privacy_scope": req.privacy_scope},
        )
        return JSONResponse({"ok": True, "card": card}, headers=_NO_STORE)

    async def list_evidence(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            packs = await ctx.board.list_evidence_packs(card_id)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse({"evidence_packs": packs, "count": len(packs)}, headers=_NO_STORE)

    async def get_evidence(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        pack_id = request.path_params["pack_id"]
        try:
            pack = await ctx.board.get_evidence_pack(card_id, pack_id)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse({"evidence_pack": pack}, headers=_NO_STORE)

    async def list_events(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            limit = _parse_limit(request.query_params.get("limit"), default=100)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            events = await ctx.board.list_events(card_id, limit=limit)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse({"events": events, "count": len(events)}, headers=_NO_STORE)

    async def authorize_stage(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await _read_json_dict(request)
            req = BoardAuthorizeStageRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            result = await ctx.board.authorize_stage(card_id, req)
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("stage_authorized", {"card_id": card_id, "stage": req.stage})
        return JSONResponse(result, headers=_NO_STORE)

    async def stage_complete(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await _read_json_dict(request)
            req = BoardStageCompleteRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=_NO_STORE
            )
        try:
            result = await ctx.board.complete_stage(card_id, req)
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("stage_completed", {"card_id": card_id, "stage": req.stage})
        return JSONResponse(result, headers=_NO_STORE)

    return [
        Route("/v1/board/cards", list_cards, methods=["GET"]),
        Route("/v1/board/cards", create_card, methods=["POST"]),
        Route("/v1/board/summary", board_summary, methods=["GET"]),
        Route("/v1/board/validity-calibration", validity_calibration, methods=["GET"]),
        Route("/v1/board/reorder", reorder_backlog, methods=["POST"]),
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
        Route(
            "/v1/board/cards/{card_id}/routing",
            update_privacy_scope,
            methods=["POST"],
        ),
        Route("/v1/board/cards/{card_id}/evidence", list_evidence, methods=["GET"]),
        Route("/v1/board/cards/{card_id}/evidence/{pack_id}", get_evidence, methods=["GET"]),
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
