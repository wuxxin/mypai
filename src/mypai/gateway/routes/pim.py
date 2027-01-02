"""Gateway sole PIM vault HTTP routes (``/v1/pim/*``) and shared PIM domain handlers.

Enforces defense-in-depth local-only role gating (alongside central
``RoleBearerAuthMiddleware`` enforcement of ``cloud_restricted -> 403``) and
exposes strictly read-only & reversible Milestone 23 PIM operations:

- ``GET  /v1/pim/summary``        (non-PII counts/status only)
- ``GET  /v1/pim/status``         (non-secret backend config + snapshot health)
- ``POST /v1/pim/sync``           (pull IMAP/CalDAV/CardDAV -> ``latest.json`` + DB metadata)
- ``GET  /v1/pim/mail``           (list/search envelopes)
- ``GET  /v1/pim/mail/{id}``      (read message detail without mutating ``\\Seen``)
- ``POST /v1/pim/mail/drafts``    (reversible IMAP draft creation — NEVER sends)
- ``POST /v1/pim/mail/{id}/move`` (move message between folders)
- ``POST /v1/pim/mail/{id}/flag`` (add/remove reversible flags; forbids ``Deleted``)
- ``GET  /v1/pim/calendar``       (list/search CalDAV events)
- ``POST /v1/pim/calendar/events`` (upsert CalDAV event — zero DELETE)
- ``GET  /v1/pim/contacts``       (list/search CardDAV contacts)
- ``POST /v1/pim/contacts``       (upsert CardDAV contact — zero DELETE)

Shared domain-to-HTTP helpers ``pim_summary_response`` and
``pim_ui_snapshot_response`` are reused by ``routes/ui_host.py`` under strict
UI-cookie authentication isolation.
"""

from __future__ import annotations

import logging
from typing import TypedDict

from pydantic import BaseModel, Field, ValidationError
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.pim import (
    PimBackendError,
    PimNotConfiguredError,
    PimPolicyError,
    PimService,
)
from mypai.gateway.pim_backend import scrub_pim_error_text
from mypai.gateway.routes.common import (
    NO_STORE_HEADERS,
    caller_role,
    is_truthy_flag,
    parse_limit_param,
    parse_since_param,
    read_json_dict,
)
from mypai.gateway.schemas import PimSummaryResponse, PimUiSnapshotResponse

log = logging.getLogger(__name__)

_LOCAL_PIM_ROLES: frozenset[str] = frozenset(
    {"admin", "coordinator", "peer", "dagu-internal", "desktop-bridge"}
)
_CLOUD_OR_LIMITED_ROLES: frozenset[str] = frozenset({"admin-cloud", "peer-cloud", "limited"})


class _PimSyncRequest(BaseModel):
    days: int | None = Field(default=None, ge=1, le=90)
    mail_limit: int | None = Field(default=None, ge=1, le=200)


class _PimMailDraftRequest(BaseModel):
    to: str = Field(min_length=1, max_length=512)
    subject: str = Field(min_length=1, max_length=256)
    body: str = Field(default="", max_length=128_000)
    cc: str | None = Field(default=None, max_length=512)
    reply_to_message_id: str | None = Field(default=None, max_length=256)
    folder: str | None = Field(default=None, max_length=128)


class _PimMailMoveRequest(BaseModel):
    dest_folder: str = Field(min_length=1, max_length=128)
    folder: str | None = Field(default=None, max_length=128)


class _PimMailFlagRequest(BaseModel):
    add_flags: list[str] = Field(default_factory=list)
    remove_flags: list[str] = Field(default_factory=list)
    folder: str | None = Field(default=None, max_length=128)


class _PimCalendarUpsertRequest(BaseModel):
    title: str = Field(min_length=1, max_length=256)
    start: str = Field(min_length=8, max_length=64)
    end: str | None = Field(default=None, max_length=64)
    uid: str | None = Field(default=None, max_length=128)
    all_day: bool = False
    location: str = Field(default="", max_length=256)
    description: str = Field(default="", max_length=16_000)
    calendar: str | None = Field(default=None, max_length=128)
    etag: str | None = Field(default=None, max_length=128)


class _PimContactUpsertRequest(BaseModel):
    name: str = Field(min_length=1, max_length=256)
    emails: list[str] = Field(default_factory=list)
    phone_numbers: list[str] = Field(default_factory=list)
    org: str = Field(default="", max_length=256)
    note: str = Field(default="", max_length=8_000)
    uid: str | None = Field(default=None, max_length=128)
    etag: str | None = Field(default=None, max_length=128)


def _is_request_cloud_restricted(request: Request) -> bool:
    if bool(getattr(request.state, "cloud_restricted", False)):
        return True
    role = caller_role(request)
    return role in _CLOUD_OR_LIMITED_ROLES


def _require_local_pim_access(request: Request) -> JSONResponse | None:
    """Defense-in-depth local-only check for ``/v1/pim/*`` (complements central middleware)."""
    role = caller_role(request)
    if _is_request_cloud_restricted(request) or role not in _LOCAL_PIM_ROLES:
        return JSONResponse(
            {
                "ok": False,
                "error": "PIM routes are restricted to local role tokens (cloud/limited tokens denied)",
            },
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    return None


class _CallerAuditMeta(TypedDict):
    caller_token_id: str
    caller_role: str
    caller_source: str


def _caller_audit_meta(request: Request) -> _CallerAuditMeta:
    token_id = str(getattr(request.state, "token_id", "") or "").strip()
    role = caller_role(request)
    source = (
        request.headers.get("x-mypai-caller-source")
        or request.headers.get("x-mypai-session-name")
        or ""
    ).strip()[:128]
    return {
        "caller_token_id": token_id,
        "caller_role": role,
        "caller_source": source,
    }


def _resolve_pim_service(ctx: GatewayContext) -> PimService:
    """Return configured ``PimService``, lazily instantiating from ``ctx.config.pim`` if needed."""
    if isinstance(ctx.pim, PimService):
        return ctx.pim
    if ctx.pim is not None and hasattr(ctx.pim, "sync") and hasattr(ctx.pim, "mail_list"):
        return ctx.pim
    pim_cfg = getattr(ctx.pim, "config", None) or ctx.config.pim
    svc = PimService(pim_cfg, db=ctx.db, event_bus=ctx.event_bus)
    if ctx.pim is None:
        ctx.pim = svc
    return svc


def _scrub_route_error(exc: Exception, svc: PimService | None = None) -> str:
    if svc is not None and hasattr(svc, "_scrub_secret_error"):
        scrubbed = str(svc._scrub_secret_error(exc))
    else:
        scrubbed = str(exc)
    return scrub_pim_error_text(scrubbed)


def _map_pim_error(exc: Exception, *, svc: PimService | None = None) -> JSONResponse:
    clean_msg = _scrub_route_error(exc, svc)
    if isinstance(exc, PimPolicyError):
        return JSONResponse(
            {"ok": False, "error": clean_msg, "policy_violation": True},
            status_code=403,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, PimNotConfiguredError):
        return JSONResponse(
            {"ok": False, "configured": False, "error": clean_msg},
            status_code=503,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, ValueError):
        return JSONResponse(
            {"ok": False, "error": clean_msg},
            status_code=422,
            headers=NO_STORE_HEADERS,
        )
    if isinstance(exc, PimBackendError):
        log.warning("PIM backend error: %s", clean_msg)
        return JSONResponse(
            {"ok": False, "error": clean_msg},
            status_code=502,
            headers=NO_STORE_HEADERS,
        )
    log.warning("Unexpected PIM route error (%s): %s", type(exc).__name__, clean_msg)
    return JSONResponse(
        {"ok": False, "error": "PIM operation failed"},
        status_code=502,
        headers=NO_STORE_HEADERS,
    )


def pim_summary_response(ctx: GatewayContext) -> JSONResponse:
    """Shared domain-to-HTTP handler for strictly non-PII PIM summary counts."""
    if ctx.pim is None or not hasattr(ctx.pim, "summary"):
        payload = PimSummaryResponse()
    else:
        raw = ctx.pim.summary()
        payload = (
            raw if isinstance(raw, PimSummaryResponse) else PimSummaryResponse.model_validate(raw)
        )
    return JSONResponse(payload.model_dump(mode="json"), headers=NO_STORE_HEADERS)


def pim_ui_snapshot_response(ctx: GatewayContext) -> JSONResponse:
    """Shared domain-to-HTTP handler for full UI-cookie-gated Agenda & Inbox snapshot."""
    if ctx.pim is None or not hasattr(ctx.pim, "ui_snapshot"):
        payload = PimUiSnapshotResponse()
    else:
        raw_snap = ctx.pim.ui_snapshot()
        payload = (
            raw_snap
            if isinstance(raw_snap, PimUiSnapshotResponse)
            else PimUiSnapshotResponse.model_validate(raw_snap)
        )
    return JSONResponse(payload.model_dump(mode="json"), headers=NO_STORE_HEADERS)


def build_pim_routes(ctx: GatewayContext) -> list[Route]:
    """Build ``/v1/pim/*`` routes backed strictly by Gateway's sole PIM vault."""

    async def get_pim_summary(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        return pim_summary_response(ctx)

    async def get_pim_status(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        svc = _resolve_pim_service(ctx)
        return JSONResponse(svc.status(), headers=NO_STORE_HEADERS)

    async def post_pim_sync(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        try:
            raw = await read_json_dict(request, allow_empty=True)
            req = _PimSyncRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.sync(
                days=req.days,
                mail_limit=req.mail_limit,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def get_pim_mail_list(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        try:
            limit = parse_limit_param(request.query_params.get("limit"), default=20, maximum=200)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        folder = request.query_params.get("folder") or None
        query = request.query_params.get("q") or request.query_params.get("query") or None
        unread_only = is_truthy_flag(request.query_params.get("unread"))
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.mail_list(
                folder=folder,
                limit=limit,
                query=query,
                unread_only=unread_only,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def get_pim_mail_read(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        message_id = str(request.path_params["message_id"])
        folder = request.query_params.get("folder") or None
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.mail_read(
                message_id,
                folder=folder,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def post_pim_mail_draft(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        try:
            raw = await read_json_dict(request)
            req = _PimMailDraftRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.mail_draft(
                to=req.to,
                subject=req.subject,
                body=req.body,
                cc=req.cc,
                reply_to_message_id=req.reply_to_message_id,
                drafts_folder=req.folder,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, status_code=201, headers=NO_STORE_HEADERS)

    async def post_pim_mail_move(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        message_id = str(request.path_params["message_id"])
        try:
            raw = await read_json_dict(request)
            req = _PimMailMoveRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.mail_move(
                message_id,
                dest_folder=req.dest_folder,
                src_folder=req.folder,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def post_pim_mail_flag(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        message_id = str(request.path_params["message_id"])
        try:
            raw = await read_json_dict(request)
            req = _PimMailFlagRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.mail_flag(
                message_id,
                folder=req.folder,
                add_flags=req.add_flags,
                remove_flags=req.remove_flags,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def get_pim_calendar(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        raw_days = request.query_params.get("days")
        days = 7
        if raw_days is not None and raw_days.strip():
            try:
                days = max(1, min(int(raw_days.strip()), 365))
            except ValueError:
                return JSONResponse(
                    {"ok": False, "error": "Query parameter 'days' must be an integer"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
        try:
            start_dt = parse_since_param(request.query_params.get("start"))
            end_dt = parse_since_param(request.query_params.get("end"))
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        query = request.query_params.get("q") or request.query_params.get("query") or None
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.calendar_list(
                days=days,
                start=start_dt,
                end=end_dt,
                query=query,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def post_pim_calendar_upsert(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        try:
            raw = await read_json_dict(request)
            req = _PimCalendarUpsertRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.calendar_upsert(
                title=req.title,
                start=req.start,
                end=req.end,
                uid=req.uid,
                all_day=req.all_day,
                location=req.location,
                description=req.description,
                calendar=req.calendar,
                etag=req.etag,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def get_pim_contacts(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        try:
            limit = parse_limit_param(request.query_params.get("limit"), default=200, maximum=1000)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        query = request.query_params.get("q") or request.query_params.get("query") or None
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.contacts_list(
                query=query,
                limit=limit,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    async def post_pim_contacts_upsert(request: Request) -> JSONResponse:
        denied = _require_local_pim_access(request)
        if denied is not None:
            return denied
        try:
            raw = await read_json_dict(request)
            req = _PimContactUpsertRequest.model_validate(raw)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )
        svc = _resolve_pim_service(ctx)
        try:
            res = await svc.contacts_upsert(
                name=req.name,
                emails=req.emails,
                phone_numbers=req.phone_numbers,
                org=req.org,
                note=req.note,
                uid=req.uid,
                etag=req.etag,
                **_caller_audit_meta(request),
            )
        except Exception as exc:
            return _map_pim_error(exc, svc=svc)
        return JSONResponse(res, headers=NO_STORE_HEADERS)

    return [
        Route("/v1/pim/summary", get_pim_summary, methods=["GET"]),
        Route("/v1/pim/status", get_pim_status, methods=["GET"]),
        Route("/v1/pim/sync", post_pim_sync, methods=["POST"]),
        Route("/v1/pim/mail", get_pim_mail_list, methods=["GET"]),
        Route("/v1/pim/mail/drafts", post_pim_mail_draft, methods=["POST"]),
        Route("/v1/pim/mail/{message_id}", get_pim_mail_read, methods=["GET"]),
        Route("/v1/pim/mail/{message_id}/move", post_pim_mail_move, methods=["POST"]),
        Route("/v1/pim/mail/{message_id}/flag", post_pim_mail_flag, methods=["POST"]),
        Route("/v1/pim/calendar", get_pim_calendar, methods=["GET"]),
        Route("/v1/pim/calendar/events", post_pim_calendar_upsert, methods=["POST"]),
        Route("/v1/pim/contacts", get_pim_contacts, methods=["GET"]),
        Route("/v1/pim/contacts", post_pim_contacts_upsert, methods=["POST"]),
    ]


__all__ = [
    "build_pim_routes",
    "pim_summary_response",
    "pim_ui_snapshot_response",
]
