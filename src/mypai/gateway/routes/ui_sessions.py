"""Control Plane Web UI live sessions, steer/abort, and telemetry drill-down routes."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from mypai.gateway.context import GatewayContext
from mypai.gateway.routes.common import (
    NO_STORE_HEADERS,
    read_json_dict,
    require_ui_cookie_same_origin,
)
from mypai.gateway.rpc_session_base import redact_trace_preview
from mypai.gateway.schemas import SessionSteerRequest
from mypai.gateway.slash_commands import SlashCommandEnv, dispatch_session_steer
from mypai.gateway.telemetry import (
    TELEMETRY_SUMMARY_RANGES,
    TurnTelemetryService,
    sanitize_call_id,
)
from mypai.gateway.watchdog import (
    SessionKindClass,
    SessionLifecycleState,
    compute_steerability,
    derive_lifecycle_state,
)
from mypai.http_clients import DaguClient

log = logging.getLogger(__name__)

_LIVE_DAGU_IDENT_RE = re.compile(r"^[A-Za-z0-9._:@-]{1,128}$")
_LIVE_SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_MAX_DAGU_STEP_LOG_CHARS = 16_384


class _UiSessionAbortRequest(BaseModel):
    """CSRF + Same-Origin + UI-cookie gated abort payload for ``POST /ui/sessions/abort``."""

    target: str = Field(min_length=1, max_length=128)

    @field_validator("target")
    @classmethod
    def _clean_target(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("target must not be blank")
        return cleaned


async def _fetch_router_turn_requests(
    router_base_url: str,
    *,
    call_id: str,
    limit: int = 50,
) -> dict[str, Any]:
    """Proxy ``local-router`` ``GET /v1/usage/requests`` fail-soft for UI turn drill-down."""
    router_root = router_base_url.rstrip("/").removesuffix("/v1")
    url = f"{router_root}/v1/usage/requests"
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(3.0, connect=1.0)) as client:
            resp = await client.get(url, params={"call_id": call_id, "limit": limit})
        if resp.status_code >= 400:
            return {
                "call_id": call_id,
                "requests": [],
                "error": f"local-router returned HTTP {resp.status_code}",
            }
        data = resp.json() if resp.content else {}
        raw_reqs = data.get("requests") if isinstance(data, dict) else None
        requests = (
            [item for item in raw_reqs if isinstance(item, dict)]
            if isinstance(raw_reqs, list)
            else []
        )
        return {"call_id": call_id, "requests": requests}
    except Exception as exc:
        return {
            "call_id": call_id,
            "requests": [],
            "error": f"local-router unreachable: {str(exc)[:160]}",
        }


def build_ui_sessions_routes(ctx: GatewayContext) -> list[Route]:
    """Build strictly UI-cookie-gated live session, steer/abort, and telemetry UI routes."""

    async def ui_telemetry_summary(request: Request) -> Response:
        """Strictly cookie-only Total MyPAI Usage summary (24h | 7d | 30d; 401 on Bearer)."""
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        range_key = (request.query_params.get("range") or "7d").strip().lower()
        if range_key not in TELEMETRY_SUMMARY_RANGES:
            return JSONResponse(
                {"error": "Query parameter 'range' must be one of: 24h, 7d, 30d"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        service = TurnTelemetryService(
            ctx.db,
            event_bus=ctx.event_bus,
            retention_days=ctx.config.telemetry.retention_days,
        )
        summary = await service.summarize_turns(range_key=range_key)
        return JSONResponse(
            summary.model_dump(mode="json"),
            headers=NO_STORE_HEADERS,
        )

    async def ui_telemetry_turn_requests(request: Request) -> Response:
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        raw_call_id = str(request.path_params.get("call_id") or "")
        call_id = sanitize_call_id(raw_call_id)
        if call_id is None:
            return JSONResponse(
                {"error": "Invalid call_id (must match ^[A-Za-z0-9._:-]{1,128}$)"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        limit_raw = request.query_params.get("limit", "").strip()
        limit = 50
        if limit_raw:
            try:
                limit = max(1, min(int(limit_raw), 200))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'limit' must be an integer"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )
        payload = await _fetch_router_turn_requests(
            ctx.config.router_base_url,
            call_id=call_id,
            limit=limit,
        )
        return JSONResponse(payload, headers=NO_STORE_HEADERS)

    async def ui_session_live_dagu(request: Request) -> Response:
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        dag_name = str(request.path_params.get("dag_name") or "").strip()
        run_id = str(request.path_params.get("run_id") or "").strip()
        if not _LIVE_DAGU_IDENT_RE.match(dag_name) or not _LIVE_DAGU_IDENT_RE.match(run_id):
            return JSONResponse(
                {"error": "Invalid dag_name or run_id"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )
        tail_raw = request.query_params.get("tail", "").strip()
        tail = 80
        if tail_raw:
            try:
                tail = max(1, min(int(tail_raw), 500))
            except ValueError:
                return JSONResponse(
                    {"error": "Query parameter 'tail' must be an integer"},
                    status_code=422,
                    headers=NO_STORE_HEADERS,
                )

        owned_dagu: DaguClient | None = None
        workflows = ctx.workflows
        get_dag_run_fn = getattr(workflows, "get_dag_run", None) if workflows is not None else None
        get_step_log_fn = (
            getattr(workflows, "get_step_log", None) if workflows is not None else None
        )
        if not callable(get_dag_run_fn):
            dagu_attr = getattr(workflows, "dagu_client", None) if workflows is not None else None
            dagu_get = getattr(dagu_attr, "get_dag_run", None) if dagu_attr is not None else None
            if callable(dagu_get):
                get_dag_run_fn = dagu_get
                get_step_log_fn = getattr(dagu_attr, "get_step_log", None)
            else:
                owned_dagu = DaguClient(
                    base_url=ctx.config.dagu_base_url,
                    username=ctx.config.dagu_auth_user,
                    password=ctx.config.dagu_auth_password,
                    timeout=10.0,
                )
                get_dag_run_fn = owned_dagu.get_dag_run
                get_step_log_fn = owned_dagu.get_step_log

        assert callable(get_dag_run_fn)
        try:
            run_info = await get_dag_run_fn(dag_name, run_id)
        except Exception as exc:
            if owned_dagu is not None:
                await owned_dagu.close()
            return JSONResponse(
                {
                    "dag_name": dag_name,
                    "run_id": run_id,
                    "status": "unreachable",
                    "lifecycle_state": SessionLifecycleState.STALLED.value,
                    "stall_reason": "dagu_unreachable",
                    "steerable": False,
                    "steer_target": None,
                    "started_at": None,
                    "finished_at": None,
                    "steps": [],
                    "read_only": True,
                    "error": f"Unable to reach Dagu: {str(exc)[:160]}",
                },
                status_code=502,
                headers=NO_STORE_HEADERS,
            )

        if not isinstance(run_info, dict):
            if owned_dagu is not None:
                await owned_dagu.close()
            return JSONResponse(
                {"error": f"DAG run {dag_name}/{run_id} not found"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )

        try:
            raw_nodes = run_info.get("nodes")
            nodes = raw_nodes if isinstance(raw_nodes, list) else []
            steps: list[dict[str, Any]] = []
            for node in nodes[:20]:
                if not isinstance(node, dict):
                    continue
                step_meta = node.get("step") if isinstance(node.get("step"), dict) else {}
                step_name = str(step_meta.get("name") or node.get("name") or "").strip()
                if not step_name:
                    continue
                step_status = str(
                    node.get("statusLabel") or node.get("status_label") or node.get("status") or ""
                ).lower()
                stdout_tail = ""
                stderr_tail = ""
                if callable(get_step_log_fn):
                    try:
                        out_doc = await get_step_log_fn(
                            dag_name, run_id, step_name, tail=tail, stream="stdout"
                        )
                        if isinstance(out_doc, dict):
                            stdout_tail = str(out_doc.get("content") or out_doc.get("log") or "")
                    except Exception:
                        pass
                    try:
                        err_doc = await get_step_log_fn(
                            dag_name, run_id, step_name, tail=tail, stream="stderr"
                        )
                        if isinstance(err_doc, dict):
                            stderr_tail = str(err_doc.get("content") or err_doc.get("log") or "")
                    except Exception:
                        pass
                if stdout_tail and stderr_tail:
                    raw_log = f"{stdout_tail.rstrip()}\n--- stderr ---\n{stderr_tail.rstrip()}"
                else:
                    raw_log = stdout_tail or stderr_tail
                scrubbed_log = redact_trace_preview(raw_log[:_MAX_DAGU_STEP_LOG_CHARS])
                steps.append(
                    {
                        "name": step_name,
                        "status": step_status,
                        "started_at": node.get("startedAt") or node.get("started_at"),
                        "finished_at": node.get("finishedAt") or node.get("finished_at"),
                        "log_tail": scrubbed_log,
                    }
                )
        finally:
            if owned_dagu is not None:
                await owned_dagu.close()

        status_label = str(
            run_info.get("statusLabel")
            or run_info.get("status_label")
            or run_info.get("status")
            or "unknown"
        ).lower()
        lc_dagu = derive_lifecycle_state(
            raw_state=status_label,
            busy=status_label == "running",
            session_class=SessionKindClass.RPC_WORKFLOW,
        )
        return JSONResponse(
            {
                "dag_name": dag_name,
                "run_id": run_id,
                "status": status_label,
                "lifecycle_state": lc_dagu.value,
                "stall_reason": None,
                "steerable": False,
                "steer_target": None,
                "started_at": run_info.get("startedAt") or run_info.get("started_at"),
                "finished_at": run_info.get("finishedAt") or run_info.get("finished_at"),
                "steps": steps,
                "read_only": True,
            },
            headers=NO_STORE_HEADERS,
        )

    async def ui_session_live_rpc(request: Request) -> Response:
        err = await require_ui_cookie_same_origin(ctx, request)
        if err is not None:
            return err
        session_name = str(request.path_params.get("session_name") or "").strip()
        if not _LIVE_SESSION_NAME_RE.match(session_name):
            return JSONResponse(
                {"error": "Invalid session_name"},
                status_code=422,
                headers=NO_STORE_HEADERS,
            )

        snapshot: dict[str, Any] | None = None
        sess_status: dict[str, Any] | None = None
        if ctx.sessions is not None and hasattr(ctx.sessions, "get_live_trace"):
            try:
                snapshot = ctx.sessions.get_live_trace(session_name)
            except KeyError:
                snapshot = None
            if hasattr(ctx.sessions, "get_status"):
                try:
                    sess_status = ctx.sessions.get_status(session_name)
                except Exception:
                    sess_status = None
            elif hasattr(ctx.sessions, "get"):
                sess_obj = ctx.sessions.get(session_name)
                if sess_obj is not None and hasattr(sess_obj, "status"):
                    try:
                        sess_status = sess_obj.status()
                    except Exception:
                        sess_status = None
        elif ctx.chat is not None and getattr(ctx.chat, "name", None) == session_name:
            live_fn = getattr(ctx.chat, "live_trace_snapshot", None)
            if callable(live_fn):
                raw_snap = live_fn()
                if isinstance(raw_snap, dict):
                    snapshot = raw_snap
            if hasattr(ctx.chat, "status"):
                try:
                    sess_status = ctx.chat.status()
                except Exception:
                    sess_status = None

        if snapshot is None:
            return JSONResponse(
                {"error": f"Unknown session {session_name!r}"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )

        raw_state = str(
            (sess_status.get("state") if isinstance(sess_status, dict) else None)
            or snapshot.get("status")
            or ""
        )
        enabled = (
            sess_status.get("enabled") is not False
            if isinstance(sess_status, dict)
            else raw_state.lower() != "disabled"
        )
        stall_reason = (
            sess_status.get("stall_reason")
            if isinstance(sess_status, dict) and "stall_reason" in sess_status
            else snapshot.get("stall_reason")
        )
        if isinstance(sess_status, dict) and sess_status.get("lifecycle_state"):
            lc_str = str(sess_status["lifecycle_state"])
        elif snapshot.get("lifecycle_state"):
            lc_str = str(snapshot["lifecycle_state"])
        else:
            lc_str = derive_lifecycle_state(
                raw_state=raw_state,
                active=bool(
                    sess_status.get("active")
                    if isinstance(sess_status, dict) and "active" in sess_status
                    else raw_state.lower() in ("active", "running", "busy", "working")
                ),
                busy=bool(
                    sess_status.get("busy")
                    if isinstance(sess_status, dict) and "busy" in sess_status
                    else raw_state.lower() in ("running", "busy", "working")
                ),
                enabled=enabled,
                stalled=bool(stall_reason),
                session_class=SessionKindClass.NAMED_PERSISTENT,
            ).value

        steerable, steer_target = compute_steerability(
            target_id=f"session:{session_name}",
            enabled=enabled,
            raw_state=raw_state,
            lifecycle_state=lc_str,
        )
        snapshot = {
            **snapshot,
            "read_only": True,
            "steerable": steerable,
            "steer_target": steer_target,
            "lifecycle_state": lc_str,
            "stall_reason": stall_reason,
        }
        return JSONResponse(snapshot, headers=NO_STORE_HEADERS)

    async def ui_session_steer(request: Request) -> Response:
        """Explicit CSRF + Same-Origin + UI-cookie gated one-shot steering into live session:* / omp pid:*."""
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
            req = SessionSteerRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )

        env = SlashCommandEnv.from_gateway_context(
            ctx,
            surface="ui",
            source_channel="ui",
            principal_verified=True,
        )
        outcome = await dispatch_session_steer(
            env,
            target=req.target,
            message=req.message,
            mode=req.mode,
            allow_self_alias=False,
        )
        if not outcome.ok:
            return JSONResponse(
                {
                    "ok": False,
                    "target": outcome.target,
                    "mode": outcome.mode,
                    "error": outcome.error or "Steer failed",
                },
                status_code=outcome.status_code,
                headers=NO_STORE_HEADERS,
            )
        if ctx.presence is not None:
            ctx.presence.record_interaction("webui")
        return JSONResponse(
            {
                "ok": True,
                "target": outcome.target,
                "mode": outcome.mode,
                "detail": outcome.detail,
            },
            headers=NO_STORE_HEADERS,
        )

    async def ui_session_abort(request: Request) -> Response:
        """Strictly cookie + X-CSRF-Token + Same-Origin gated session abort, audit-logged."""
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
            req = _UiSessionAbortRequest.model_validate(body)
        except (ValidationError, ValueError) as exc:
            return JSONResponse(
                {"ok": False, "error": str(exc)}, status_code=422, headers=NO_STORE_HEADERS
            )

        raw_target = req.target
        lower_target = raw_target.lower()
        if lower_target in ("agy", "pulse", "dagu") or lower_target.startswith(
            ("agy:", "pulse:", "dagu:")
        ):
            return JSONResponse(
                {
                    "ok": False,
                    "target": raw_target,
                    "error": f"Target {raw_target!r} cannot be aborted via /ui/sessions/abort",
                },
                status_code=400,
                headers=NO_STORE_HEADERS,
            )
        if not raw_target.startswith("session:"):
            return JSONResponse(
                {
                    "ok": False,
                    "target": raw_target,
                    "error": "target must be a managed session (expected session:<name>)",
                },
                status_code=400,
                headers=NO_STORE_HEADERS,
            )

        session_name = raw_target[len("session:") :].strip()
        if not _LIVE_SESSION_NAME_RE.match(session_name):
            return JSONResponse(
                {
                    "ok": False,
                    "target": raw_target,
                    "error": f"Invalid session target {raw_target!r}",
                },
                status_code=400,
                headers=NO_STORE_HEADERS,
            )
        canonical = f"session:{session_name}"

        aborted = False
        state_after: str | None = None
        lifecycle_after: str = SessionLifecycleState.ABORTED.value

        if ctx.sessions is not None:
            sess = ctx.sessions.get(session_name) if hasattr(ctx.sessions, "get") else None
            if sess is None:
                return JSONResponse(
                    {"ok": False, "target": canonical, "error": f"Unknown session {canonical!r}"},
                    status_code=404,
                    headers=NO_STORE_HEADERS,
                )
            st_before = sess.status() if hasattr(sess, "status") else {}
            if (
                st_before.get("enabled") is False
                or str(st_before.get("state") or "").lower() == "disabled"
            ):
                return JSONResponse(
                    {
                        "ok": False,
                        "target": canonical,
                        "error": f"Session {canonical!r} is disabled",
                    },
                    status_code=400,
                    headers=NO_STORE_HEADERS,
                )
            if hasattr(ctx.sessions, "abort_session"):
                res = await ctx.sessions.abort_session(session_name)
                aborted = bool(res.get("aborted")) if isinstance(res, dict) else bool(res)
                state_after = (
                    str(res.get("state")) if isinstance(res, dict) and res.get("state") else None
                )
            elif hasattr(sess, "abort"):
                aborted = bool(await sess.abort())
                st_after = sess.status() if hasattr(sess, "status") else {}
                state_after = str(st_after.get("state")) if st_after.get("state") else None
            st_final = sess.status() if hasattr(sess, "status") else {}
            if st_final.get("lifecycle_state"):
                lifecycle_after = str(st_final["lifecycle_state"])
            if state_after is None and st_final.get("state"):
                state_after = str(st_final["state"])
        elif ctx.chat is not None and getattr(ctx.chat, "name", None) == session_name:
            aborted = bool(await ctx.chat.abort())
            st_final = ctx.chat.status() if hasattr(ctx.chat, "status") else {}
            state_after = str(st_final.get("state")) if st_final.get("state") else None
            if st_final.get("lifecycle_state"):
                lifecycle_after = str(st_final["lifecycle_state"])
        else:
            return JSONResponse(
                {"ok": False, "target": canonical, "error": f"Unknown session {canonical!r}"},
                status_code=404,
                headers=NO_STORE_HEADERS,
            )

        if ctx.db is not None and hasattr(ctx.db, "insert_gateway_event"):
            try:
                await ctx.db.insert_gateway_event(
                    event_kind="session_abort",
                    source="ui:abort",
                    channel="webui",
                    summary=f"[ui:abort] abort -> {canonical} (aborted={aborted})",
                    payload={
                        "target": canonical,
                        "session": session_name,
                        "aborted": aborted,
                        "state": state_after,
                        "lifecycle_state": lifecycle_after,
                    },
                    ttl_seconds=ctx.config.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Could not audit-log session_abort event", exc_info=True)

        if ctx.presence is not None:
            ctx.presence.record_interaction("webui")
        ctx.event_bus.publish(
            "sessions",
            {
                "action": "abort",
                "target": canonical,
                "name": session_name,
                "aborted": aborted,
                "state": state_after,
                "lifecycle_state": lifecycle_after,
            },
        )
        return JSONResponse(
            {
                "ok": True,
                "target": canonical,
                "session": session_name,
                "aborted": aborted,
                "state": state_after,
                "lifecycle_state": lifecycle_after,
            },
            headers=NO_STORE_HEADERS,
        )

    return [
        Route("/ui/telemetry/summary", ui_telemetry_summary, methods=["GET"]),
        Route(
            "/ui/telemetry/turns/{call_id}/requests",
            ui_telemetry_turn_requests,
            methods=["GET"],
        ),
        Route(
            "/ui/sessions/live/dagu/{dag_name}/{run_id}",
            ui_session_live_dagu,
            methods=["GET"],
        ),
        Route(
            "/ui/sessions/live/rpc/{session_name}",
            ui_session_live_rpc,
            methods=["GET"],
        ),
        Route("/ui/sessions/steer", ui_session_steer, methods=["POST"]),
        Route("/ui/sessions/abort", ui_session_abort, methods=["POST"]),
    ]


__all__ = ["build_ui_sessions_routes"]
