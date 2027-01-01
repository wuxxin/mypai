"""Control Plane Web UI Work Board routes (strictly UI-cookie + CSRF gated)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardMergeRequest,
    BoardParkRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardReorderRequest,
    BoardReplanRequest,
    BoardRequestChangesRequest,
    BoardVerifyAllRequest,
    BoardVerifyApplicableRequest,
)
from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.board import serve_evidence_diff_html
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict


def build_ui_board_routes(ctx: GatewayContext) -> list[Route]:
    """Build UI-cookie + CSRF gated Work Board endpoints (``/ui/board/*``)."""

    def _board_service() -> tuple[Any, JSONResponse | None]:
        board = getattr(ctx, "board", None)
        if board is None:
            return None, JSONResponse(
                {"error": "Work Board service not configured"},
                status_code=503,
            )
        return board, None

    def _board_error_response(exc: Exception) -> JSONResponse:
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
        return JSONResponse({"error": str(exc)}, status_code=status_code)

    async def _after_board_mutation(
        action: str, summary: str, payload: dict[str, Any] | None = None
    ) -> None:
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        await ctx.log_ui_mutation(action, summary, payload)
        ctx.event_bus.publish("board", {"action": action, **(payload or {})})

    def _parse_since_param(raw: str | None) -> datetime | None:
        if raw is None or not raw.strip():
            return None
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)

    async def ui_board_list_cards(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        status_q = request.query_params.get("status", "").strip() or None
        scope_q = request.query_params.get("privacy_scope", "").strip() or None
        limit_raw = request.query_params.get("limit", "").strip()
        limit = 200
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 500))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'limit' must be an integer"},
                    status_code=422,
                )
        try:
            since_dt = _parse_since_param(request.query_params.get("since"))
        except ValueError:
            return JSONResponse(
                {"error": "Query parameter 'since' must be an ISO-8601 timestamp"},
                status_code=422,
            )
        try:
            cards = await board.list_cards(
                status=status_q,
                privacy_scope=scope_q,
                since=since_dt,
                limit=limit,
            )
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse({"cards": cards}, headers={"Cache-Control": "no-store"})

    async def ui_board_create_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardCardCreateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            card = await board.create_card(req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_create",
            f"created board card {card.get('id', '')}",
            {"card_id": card.get("id")},
        )
        return JSONResponse({"ok": True, "card": card}, status_code=201)

    async def ui_board_get_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.get_card(card_id)
            canonical_id = str(card["id"])
            evidence_packs = await board.list_evidence_packs(canonical_id)
            events = await board.list_events(canonical_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"card": card, "evidence_packs": evidence_packs, "events": events},
            headers={"Cache-Control": "no-store"},
        )

    async def ui_board_patch_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardCardPatchRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.patch_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_patch",
            f"updated board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_delete_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            deleted = await board.delete_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        if not deleted:
            return JSONResponse({"error": "Board card not found"}, status_code=404)
        await _after_board_mutation(
            "board_delete",
            f"deleted board card {card_id}",
            {"card_id": card_id},
        )
        return JSONResponse({"ok": True, "deleted": True})

    async def ui_board_promote_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardPromoteRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.promote_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_promote",
            f"promoted board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_approve_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.approve_plan(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_approve_plan",
            f"approved plan for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_ship_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.ship_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_ship",
            f"approved shipping for board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_request_changes(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardRequestChangesRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.request_changes(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_request_changes",
            f"requested changes on board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_replan_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardReplanRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.replan_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_replan",
            f"sent board card {card.get('id', card_id)} back for replan ({req.mode})",
            {"card_id": card.get("id", card_id), "mode": req.mode},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_park_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardParkRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.park_card(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_park",
            f"parked board card {card.get('id', card_id)} ({req.reason})",
            {"card_id": card.get("id", card_id), "reason": req.reason},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_resume_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.resume_card(card_id, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_resume",
            f"resumed board card {card.get('id', card_id)}",
            {"card_id": card.get("id", card_id)},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_update_privacy_scope(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardPrivacyScopeUpdateRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        card_id = str(request.path_params["card_id"])
        try:
            card = await board.update_privacy_scope(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_privacy_scope",
            f"updated privacy_scope for board card {card.get('id', card_id)} to {req.privacy_scope}",
            {"card_id": card.get("id", card_id), "privacy_scope": req.privacy_scope},
        )
        return JSONResponse({"ok": True, "card": card})

    async def ui_board_reorder(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardReorderRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            cards = await board.reorder_backlog(req.ordered_ids, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_reorder",
            f"reordered {len(req.ordered_ids)} backlog card(s)",
            {"ordered_ids": req.ordered_ids},
        )
        return JSONResponse({"ok": True, "cards": cards})

    async def ui_board_validity_calibration(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            calibration = await board.get_validity_calibration()
        except Exception as exc:
            return _board_error_response(exc)
        payload = (
            calibration.model_dump(mode="json")
            if hasattr(calibration, "model_dump")
            else calibration
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})

    async def ui_board_merge_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardMergeRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        target_id = str(request.path_params["card_id"])
        effective_source = target_id if req.swap else req.source_id
        effective_target = req.source_id if req.swap else target_id
        try:
            card = await board.merge_cards(effective_source, effective_target, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_merge",
            f"merged board card {effective_source} into {card.get('id', effective_target)}",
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
            }
        )

    async def ui_board_verify_card_applicable(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardVerifyApplicableRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            result = await board.verify_card_applicable(card_id, req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_verify_applicable",
            f"verified applicability of board card {result['card'].get('id', card_id)} ({result['outcome']})",
            {"card_id": result["card"].get("id", card_id), "outcome": result["outcome"]},
        )
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def ui_board_verify_all_cards(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        try:
            body = await read_json_dict(request, allow_empty=True)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        try:
            req = BoardVerifyAllRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        try:
            result = await board.verify_all_cards(req, actor="principal")
        except Exception as exc:
            return _board_error_response(exc)
        await _after_board_mutation(
            "board_verify_all",
            f"verified applicability of {result.get('checked', 0)} board card(s)",
            {"checked": result.get("checked", 0), "counts": result.get("counts", {})},
        )
        return JSONResponse(result, headers=NO_STORE_HEADERS)

    async def ui_board_get_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            payload = await board.get_card_plan(card_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def ui_board_list_artifacts(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        try:
            artifacts = await board.list_card_artifacts(card_id)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(
            {"artifacts": artifacts, "count": len(artifacts)},
            headers=NO_STORE_HEADERS,
        )

    async def ui_board_read_artifact(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        name = str(request.path_params["name"])
        try:
            artifact = await board.read_card_artifact(card_id, name)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(artifact, headers=NO_STORE_HEADERS)

    async def ui_board_get_run(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        board, b_err = _board_service()
        if b_err is not None:
            return b_err
        card_id = str(request.path_params["card_id"])
        tail_raw = request.query_params.get("tail", "").strip()
        tail = 80
        if tail_raw:
            try:
                tail = max(1, min(int(tail_raw), 500))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'tail' must be an integer"},
                    status_code=422,
                )
        try:
            run_data = await board.get_card_run(card_id, tail=tail)
        except Exception as exc:
            return _board_error_response(exc)
        return JSONResponse(run_data, headers=NO_STORE_HEADERS)

    async def ui_board_evidence_diff_html(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        pack_id = str(request.path_params["pack_id"])
        return await serve_evidence_diff_html(ctx, card_id, pack_id)

    return [
        Route("/ui/board/cards", ui_board_list_cards, methods=["GET"]),
        Route("/ui/board/cards", ui_board_create_card, methods=["POST"]),
        Route("/ui/board/reorder", ui_board_reorder, methods=["POST"]),
        Route("/ui/board/verify-all", ui_board_verify_all_cards, methods=["POST"]),
        Route(
            "/ui/board/validity-calibration",
            ui_board_validity_calibration,
            methods=["GET"],
        ),
        Route("/ui/board/cards/{card_id}", ui_board_get_card, methods=["GET"]),
        Route("/ui/board/cards/{card_id}", ui_board_patch_card, methods=["PATCH"]),
        Route("/ui/board/cards/{card_id}", ui_board_delete_card, methods=["DELETE"]),
        Route("/ui/board/cards/{card_id}/promote", ui_board_promote_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/approve-plan", ui_board_approve_plan, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/ship", ui_board_ship_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/request-changes",
            ui_board_request_changes,
            methods=["POST"],
        ),
        Route("/ui/board/cards/{card_id}/replan", ui_board_replan_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/park", ui_board_park_card, methods=["POST"]),
        Route("/ui/board/cards/{card_id}/resume", ui_board_resume_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/privacy-scope",
            ui_board_update_privacy_scope,
            methods=["POST"],
        ),
        Route("/ui/board/cards/{card_id}/merge", ui_board_merge_card, methods=["POST"]),
        Route(
            "/ui/board/cards/{card_id}/verify-applicable",
            ui_board_verify_card_applicable,
            methods=["POST"],
        ),
        Route("/ui/board/cards/{card_id}/plan", ui_board_get_plan, methods=["GET"]),
        Route("/ui/board/cards/{card_id}/artifacts", ui_board_list_artifacts, methods=["GET"]),
        Route(
            "/ui/board/cards/{card_id}/artifacts/{name:path}",
            ui_board_read_artifact,
            methods=["GET"],
        ),
        Route("/ui/board/cards/{card_id}/run", ui_board_get_run, methods=["GET"]),
        Route(
            "/ui/board/cards/{card_id}/evidence/{pack_id}/diff.html",
            ui_board_evidence_diff_html,
            methods=["GET"],
        ),
    ]


__all__ = ["build_ui_board_routes"]
