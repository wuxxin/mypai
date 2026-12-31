"""Public (/v1/board/*) and internal guardrail (/internal/board/*) Work Board HTTP routes."""

from __future__ import annotations

from datetime import datetime, timezone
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
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.ids import short_handle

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


def _parse_tail(raw: str | None, *, default: int = 80) -> int:
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError as exc:
        raise ValueError("Query parameter 'tail' must be an integer") from exc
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


def _board_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, BoardError):
        payload: dict[str, Any] = {"ok": False, "error": str(exc)}
        if isinstance(exc, BoardAmbiguousHandleError):
            payload["matches"] = exc.matches
        return JSONResponse(payload, status_code=exc.status_code, headers=NO_STORE_HEADERS)
    explicit_status = getattr(exc, "status_code", None)
    status_code = (
        explicit_status
        if isinstance(explicit_status, int) and 400 <= explicit_status < 600
        else 422
    )
    return JSONResponse(
        {"ok": False, "error": str(exc)},
        status_code=status_code,
        headers=NO_STORE_HEADERS,
    )


async def serve_evidence_diff_html(
    ctx: GatewayContext,
    card_id: str,
    pack_id: str,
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

    def _require_board() -> JSONResponse | None:
        if ctx.board is None:
            return JSONResponse(
                {"ok": False, "error": "Work Board service is not configured"},
                status_code=503,
                headers=NO_STORE_HEADERS,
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
        cards = await ctx.board.list_cards(
            status=status,
            privacy_scope=privacy_scope,
            since=since,
            limit=limit,
        )
        return JSONResponse({"cards": cards, "count": len(cards)}, headers=NO_STORE_HEADERS)

    async def create_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        try:
            raw = await read_json_dict(request)
            if not raw.get("idempotency_key"):
                hdr_idem = request.headers.get("idempotency-key", "").strip()
                if hdr_idem:
                    raw["idempotency_key"] = hdr_idem
            req = BoardCardCreateRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            card = await ctx.board.create_card(req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("created", {"card_id": card.get("id")})
        return JSONResponse({"ok": True, "card": card}, status_code=201, headers=NO_STORE_HEADERS)

    async def board_summary(_request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        summary = await ctx.board.board_summary()
        return JSONResponse(summary, headers=NO_STORE_HEADERS)

    async def validity_calibration(_request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        calibration = await ctx.board.get_validity_calibration()
        return JSONResponse(calibration.model_dump(mode="json"), headers=NO_STORE_HEADERS)

    async def reorder_backlog(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        try:
            raw = await read_json_dict(request)
            req = BoardReorderRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            cards = await ctx.board.reorder_backlog(req.ordered_ids, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("reordered", {"ordered_ids": req.ordered_ids})
        return JSONResponse({"ok": True, "cards": cards}, headers=NO_STORE_HEADERS)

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
        return JSONResponse({"card": card}, headers=NO_STORE_HEADERS)

    async def patch_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request)
            req = BoardCardPatchRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            card = await ctx.board.patch_card(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("patched", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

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
        return JSONResponse({"ok": deleted, "card_id": card_id}, headers=NO_STORE_HEADERS)

    async def promote_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = BoardPromoteRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            card = await ctx.board.promote_card(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("promoted", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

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
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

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
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

    async def request_changes(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request)
            req = BoardRequestChangesRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            card = await ctx.board.request_changes(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("changes_requested", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

    async def replan_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = BoardReplanRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            card = await ctx.board.replan_card(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish(
            "replanned",
            {"card_id": card.get("id", card_id), "mode": req.mode},
        )
        return JSONResponse({"ok": True, "card": card, "mode": req.mode}, headers=NO_STORE_HEADERS)

    async def park_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = BoardParkRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            card = await ctx.board.park_card(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("parked", {"card_id": card.get("id", card_id)})
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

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
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

    async def update_privacy_scope(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request)
            req = BoardPrivacyScopeUpdateRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            card = await ctx.board.update_privacy_scope(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish(
            "privacy_scope_changed",
            {"card_id": card.get("id", card_id), "privacy_scope": req.privacy_scope},
        )
        return JSONResponse({"ok": True, "card": card}, headers=NO_STORE_HEADERS)

    async def merge_card(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        target_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request)
            req = BoardMergeRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        effective_source = target_id if req.swap else req.source_id
        effective_target = req.source_id if req.swap else target_id
        try:
            card = await ctx.board.merge_cards(
                effective_source, effective_target, actor=_api_actor(request)
            )
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish(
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

    async def verify_card_applicable(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = BoardVerifyApplicableRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await ctx.board.verify_card_applicable(card_id, req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish(
            "applicability_verified",
            {"card_id": result["card"].get("id", card_id), "outcome": result["outcome"]},
        )
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def verify_all_cards(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = BoardVerifyAllRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await ctx.board.verify_all_cards(req, actor=_api_actor(request))
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("verify_all", {"checked": result.get("checked", 0)})
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def ui_verify_card_applicable(request: Request) -> Response:
        _session, auth_err = await ctx.require_ui_mutation(request)
        if auth_err is not None:
            return auth_err
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = str(request.path_params["card_id"])
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = BoardVerifyApplicableRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await ctx.board.verify_card_applicable(card_id, req, actor="principal")
        except BoardError as exc:
            return _board_error_response(exc)
        await ctx.log_ui_mutation(
            "board_verify_applicable",
            f"verified applicability of board card {result['card'].get('id', card_id)} ({result['outcome']})",
            {"card_id": result["card"].get("id", card_id), "outcome": result["outcome"]},
        )
        _ensure_board_publish(
            "applicability_verified",
            {"card_id": result["card"].get("id", card_id), "outcome": result["outcome"]},
        )
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def ui_verify_all_cards(request: Request) -> Response:
        _session, auth_err = await ctx.require_ui_mutation(request)
        if auth_err is not None:
            return auth_err
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = BoardVerifyAllRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await ctx.board.verify_all_cards(req, actor="principal")
        except BoardError as exc:
            return _board_error_response(exc)
        await ctx.log_ui_mutation(
            "board_verify_all",
            f"verified applicability of {result.get('checked', 0)} board card(s)",
            {"checked": result.get("checked", 0), "counts": result.get("counts", {})},
        )
        _ensure_board_publish("verify_all", {"checked": result.get("checked", 0)})
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def get_card_plan(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            payload = await ctx.board.get_card_plan(card_id)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def list_card_artifacts(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            artifacts = await ctx.board.list_card_artifacts(card_id)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"artifacts": artifacts, "count": len(artifacts)},
            headers=NO_STORE_HEADERS,
        )

    async def read_card_artifact(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        name = request.path_params["name"]
        try:
            artifact = await ctx.board.read_card_artifact(card_id, name)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse(artifact, headers=NO_STORE_HEADERS)

    async def get_card_run(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            tail = _parse_tail(request.query_params.get("tail"), default=80)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            run_data = await ctx.board.get_card_run(card_id, tail=tail)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse(run_data, headers=NO_STORE_HEADERS)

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
        return JSONResponse(
            {"evidence_packs": packs, "count": len(packs)}, headers=NO_STORE_HEADERS
        )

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
        return JSONResponse({"evidence_pack": pack}, headers=NO_STORE_HEADERS)

    async def get_evidence_diff_html(request: Request) -> Response:
        card_id = str(request.path_params["card_id"])
        pack_id = str(request.path_params["pack_id"])
        return await serve_evidence_diff_html(ctx, card_id, pack_id)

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
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            events = await ctx.board.list_events(card_id, limit=limit)
        except BoardError as exc:
            return _board_error_response(exc)
        return JSONResponse({"events": events, "count": len(events)}, headers=NO_STORE_HEADERS)

    async def authorize_stage(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request)
            req = BoardAuthorizeStageRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await ctx.board.authorize_stage(card_id, req)
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("stage_authorized", {"card_id": card_id, "stage": req.stage})
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def stage_complete(request: Request) -> JSONResponse:
        err = _require_board()
        if err is not None:
            return err
        assert ctx.board is not None
        card_id = request.path_params["card_id"]
        try:
            raw = await read_json_dict(request)
            req = BoardStageCompleteRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        try:
            result = await ctx.board.complete_stage(card_id, req)
        except BoardError as exc:
            return _board_error_response(exc)
        _ensure_board_publish("stage_completed", {"card_id": card_id, "stage": req.stage})
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    return [
        Route("/v1/board/cards", list_cards, methods=["GET"]),
        Route("/v1/board/cards", create_card, methods=["POST"]),
        Route("/v1/board/summary", board_summary, methods=["GET"]),
        Route("/v1/board/validity-calibration", validity_calibration, methods=["GET"]),
        Route("/v1/board/reorder", reorder_backlog, methods=["POST"]),
        Route("/v1/board/verify-all", verify_all_cards, methods=["POST"]),
        Route("/ui/board/verify-all", ui_verify_all_cards, methods=["POST"]),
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
        Route(
            "/ui/board/cards/{card_id}/verify-applicable",
            ui_verify_card_applicable,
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
