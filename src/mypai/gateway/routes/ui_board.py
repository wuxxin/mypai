"""Control Plane Web UI Work Board routes (strictly UI-cookie + CSRF gated).

Delegates all domain-to-HTTP validation, execution, and error mapping to the shared
handlers in ``mypai.gateway.routes.board`` while strictly preserving cookie-only +
same-origin/CSRF authentication isolation on ``/ui/board/*``.
"""

from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.board import (
    handle_board_approve_plan,
    handle_board_create_card,
    handle_board_delete_card,
    handle_board_get_card,
    handle_board_get_plan,
    handle_board_get_run,
    handle_board_list_artifacts,
    handle_board_list_cards,
    handle_board_merge_card,
    handle_board_park_card,
    handle_board_patch_card,
    handle_board_promote_card,
    handle_board_read_artifact,
    handle_board_reorder,
    handle_board_replan_card,
    handle_board_request_changes,
    handle_board_resume_card,
    handle_board_ship_card,
    handle_board_update_privacy_scope,
    handle_board_validity_calibration,
    handle_board_verify_all,
    handle_board_verify_applicable,
    serve_evidence_diff_html,
)


def build_ui_board_routes(ctx: GatewayContext) -> list[Route]:
    """Build UI-cookie + CSRF gated Work Board endpoints (``/ui/board/*``)."""

    async def _after_board_mutation(action: str, summary: str, payload: dict[str, Any]) -> None:
        if ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        await ctx.log_ui_mutation(action, summary, payload)
        ctx.event_bus.publish("board", {"action": action, **payload})

    async def ui_board_list_cards(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await handle_board_list_cards(
            ctx, request, cloud_restricted=False, include_count=False
        )

    async def ui_board_create_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_create_card(
            ctx,
            request,
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_get_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await handle_board_get_card(
            ctx,
            str(request.path_params["card_id"]),
            cloud_restricted=False,
            include_details=True,
        )

    async def ui_board_patch_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_patch_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_delete_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_delete_card(
            ctx,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            ui_mode=True,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_promote_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_promote_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_approve_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_approve_plan(
            ctx,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_ship_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_ship_card(
            ctx,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_request_changes(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_request_changes(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_replan_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_replan_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            include_mode=False,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_park_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_park_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_resume_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_resume_card(
            ctx,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_update_privacy_scope(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_update_privacy_scope(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_reorder(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_reorder(
            ctx,
            request,
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_validity_calibration(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await handle_board_validity_calibration(ctx)

    async def ui_board_merge_card(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_merge_card(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_verify_card_applicable(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_verify_applicable(
            ctx,
            request,
            str(request.path_params["card_id"]),
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_verify_all_cards(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        return await handle_board_verify_all(
            ctx,
            request,
            actor="principal",
            cloud_restricted=False,
            bad_json_status=400,
            on_mutation=_after_board_mutation,
        )

    async def ui_board_get_plan(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await handle_board_get_plan(
            ctx, str(request.path_params["card_id"]), cloud_restricted=False
        )

    async def ui_board_list_artifacts(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await handle_board_list_artifacts(
            ctx, str(request.path_params["card_id"]), cloud_restricted=False
        )

    async def ui_board_read_artifact(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await handle_board_read_artifact(
            ctx,
            str(request.path_params["card_id"]),
            str(request.path_params["name"]),
            cloud_restricted=False,
        )

    async def ui_board_get_run(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await handle_board_get_run(
            ctx, request, str(request.path_params["card_id"]), cloud_restricted=False
        )

    async def ui_board_evidence_diff_html(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        card_id = str(request.path_params["card_id"])
        pack_id = str(request.path_params["pack_id"])
        return await serve_evidence_diff_html(ctx, card_id, pack_id, cloud_restricted=False)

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
