"""HTTP routes for Hybrid Mood Review (/ui/mood/*, bridge-only /v1/mood/*, dual-token trigger)."""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.mood import MoodError
from mypai.gateway.mood_schemas import (
    MoodPatchRequest,
    MoodStartRequest,
    MoodTriggerRequest,
)

_NO_STORE = {"Cache-Control": "no-store"}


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


def _error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, MoodError):
        return JSONResponse(
            {"ok": False, "error": str(exc)},
            status_code=exc.status_code,
            headers=_NO_STORE,
        )
    if isinstance(exc, (ValidationError, ValueError)):
        return JSONResponse(
            {"ok": False, "error": str(exc)},
            status_code=422,
            headers=_NO_STORE,
        )
    return JSONResponse(
        {"ok": False, "error": "Unexpected mood review error"},
        status_code=500,
        headers=_NO_STORE,
    )


def build_mood_routes(ctx: GatewayContext) -> list[Route]:
    """Build UI cookie+CSRF, bridge-only, and dual-token trigger Mood Review routes."""

    def _require_mood() -> JSONResponse | None:
        if ctx.mood is None:
            return JSONResponse(
                {"ok": False, "error": "Mood review service is not configured"},
                status_code=503,
                headers=_NO_STORE,
            )
        return None

    async def _handle_get_state() -> JSONResponse:
        err = _require_mood()
        if err is not None:
            return err
        assert ctx.mood is not None
        try:
            state = await ctx.mood.get_state()
        except Exception as exc:
            return _error_response(exc)
        return JSONResponse(state.model_dump(mode="json"), headers=_NO_STORE)

    async def _handle_start_review(
        request: Request,
        *,
        default_source: str,
    ) -> JSONResponse:
        err = _require_mood()
        if err is not None:
            return err
        assert ctx.mood is not None
        try:
            raw = await _read_json_dict(request, allow_empty=True)
            if "source" not in raw or not str(raw.get("source") or "").strip():
                raw["source"] = default_source
            req = MoodStartRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return _error_response(exc)
        try:
            review, created, _signal_sent = await ctx.mood.start_or_resume_review(
                req.kind,
                notify_signal=req.notify_signal,
                recap_markdown=req.recap_markdown,
                source=req.source,
            )
        except Exception as exc:
            return _error_response(exc)
        return JSONResponse(
            review.model_dump(mode="json"),
            status_code=201 if created else 200,
            headers=_NO_STORE,
        )

    async def _handle_patch_review(request: Request) -> JSONResponse:
        err = _require_mood()
        if err is not None:
            return err
        assert ctx.mood is not None
        review_id = str(request.path_params["review_id"])
        try:
            raw = await _read_json_dict(request)
            patch = MoodPatchRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return _error_response(exc)
        try:
            review = await ctx.mood.patch_review(review_id, patch, from_signal=False)
        except Exception as exc:
            return _error_response(exc)
        return JSONResponse(review.model_dump(mode="json"), headers=_NO_STORE)

    async def _handle_submit_review(request: Request) -> JSONResponse:
        err = _require_mood()
        if err is not None:
            return err
        assert ctx.mood is not None
        review_id = str(request.path_params["review_id"])
        try:
            result = await ctx.mood.submit_review(review_id, from_signal=False)
        except Exception as exc:
            return _error_response(exc)
        return JSONResponse(result.model_dump(mode="json"), headers=_NO_STORE)

    async def _handle_cancel_review(request: Request) -> JSONResponse:
        err = _require_mood()
        if err is not None:
            return err
        assert ctx.mood is not None
        review_id = str(request.path_params["review_id"])
        try:
            result = await ctx.mood.cancel_review(review_id, from_signal=False)
        except Exception as exc:
            return _error_response(exc)
        return JSONResponse(result.model_dump(mode="json"), headers=_NO_STORE)

    # UI routes (cookie session + CSRF/Same-Origin guards)
    async def ui_mood_state(request: Request) -> Response:
        _session, err = await ctx.require_ui_session(request, allow_html_redirect=False)
        if err is not None:
            return err
        return await _handle_get_state()

    async def ui_mood_start(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        resp = await _handle_start_review(request, default_source="ui")
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    async def ui_mood_patch(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        resp = await _handle_patch_review(request)
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    async def ui_mood_submit(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        resp = await _handle_submit_review(request)
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    async def ui_mood_cancel(request: Request) -> Response:
        _session, err = await ctx.require_ui_mutation(request)
        if err is not None:
            return err
        resp = await _handle_cancel_review(request)
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    # Bridge-only /v1/mood/* routes (BearerAuthMiddleware enforces callback.token)
    async def v1_mood_state(_request: Request) -> Response:
        return await _handle_get_state()

    async def v1_mood_start(request: Request) -> Response:
        resp = await _handle_start_review(request, default_source="desktop")
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    async def v1_mood_patch(request: Request) -> Response:
        resp = await _handle_patch_review(request)
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    async def v1_mood_submit(request: Request) -> Response:
        resp = await _handle_submit_review(request)
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    async def v1_mood_cancel(request: Request) -> Response:
        resp = await _handle_cancel_review(request)
        if resp.status_code < 400 and ctx.presence is not None:
            ctx.presence.record_interaction("desktop")
        return resp

    # Dual-token trigger route (PRINCIPAL_GATEWAY_TOKEN or callback.token; strictly non-PII receipt)
    async def v1_mood_trigger(request: Request) -> Response:
        err = _require_mood()
        if err is not None:
            return err
        assert ctx.mood is not None
        try:
            raw = await _read_json_dict(request, allow_empty=True)
            req = MoodTriggerRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return _error_response(exc)
        try:
            receipt = await ctx.mood.trigger_review(req)
        except Exception as exc:
            return _error_response(exc)
        return JSONResponse(receipt.model_dump(mode="json"), headers=_NO_STORE)

    return [
        Route("/ui/mood", ui_mood_state, methods=["GET"]),
        Route("/ui/mood/reviews", ui_mood_start, methods=["POST"]),
        Route("/ui/mood/reviews/{review_id}", ui_mood_patch, methods=["PATCH"]),
        Route("/ui/mood/reviews/{review_id}/submit", ui_mood_submit, methods=["POST"]),
        Route("/ui/mood/reviews/{review_id}/cancel", ui_mood_cancel, methods=["POST"]),
        Route("/v1/mood", v1_mood_state, methods=["GET"]),
        Route("/v1/mood/reviews/trigger", v1_mood_trigger, methods=["POST"]),
        Route("/v1/mood/reviews", v1_mood_start, methods=["POST"]),
        Route("/v1/mood/reviews/{review_id}", v1_mood_patch, methods=["PATCH"]),
        Route("/v1/mood/reviews/{review_id}/submit", v1_mood_submit, methods=["POST"]),
        Route("/v1/mood/reviews/{review_id}/cancel", v1_mood_cancel, methods=["POST"]),
    ]
