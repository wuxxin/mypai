"""RPC extension_ui_request bridge for PrincipalChatController (form dialogs & approval selects)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.form_bridge import (
    build_form_data,
    build_ui_cancel_response,
    build_ui_data_response,
    parse_omp_form_html,
)
from mypai.rpc.process import (
    RPC_UNHANDLED_DIALOG_METHODS,
    OmpRpcProcess,
    is_rpc_approval_select,
    pick_approval_select_option,
)

if TYPE_CHECKING:
    from mypai.gateway.routing import PrincipalRoutingEngine

log = logging.getLogger(__name__)


class ChatRpcFormBridge:
    """Bridges omp RPC ``extension_ui_request`` frames to ``PrincipalRoutingEngine`` without locking chat."""

    def __init__(
        self,
        *,
        config: GatewayConfig,
        session_config: NamedSessionConfig,
        rpc: OmpRpcProcess,
        on_cancel_typing: Callable[[], None],
        spawn_bg: Callable[[Any], None],
    ) -> None:
        self._cfg = config
        self._spec = session_config
        self._rpc = rpc
        self._on_cancel_typing = on_cancel_typing
        self._spawn_bg = spawn_bg
        self._routing: PrincipalRoutingEngine | None = None
        self._active_ui_tasks: dict[str, asyncio.Task[None]] = {}

    def set_routing_engine(self, routing: PrincipalRoutingEngine | None) -> None:
        """Attach ``PrincipalRoutingEngine`` for omp ``form`` & ``approval: true`` select requests."""
        self._routing = routing

    def cancel_all(self) -> None:
        """Cancel all in-flight RPC UI tasks immediately (e.g. on unexpected subprocess exit)."""
        for ui_task in list(self._active_ui_tasks.values()):
            ui_task.cancel()
        self._active_ui_tasks.clear()

    async def stop(self) -> None:
        """Cancel and await all active RPC UI tasks cleanly during controller shutdown."""
        for ui_task in list(self._active_ui_tasks.values()):
            ui_task.cancel()
        if self._active_ui_tasks:
            await asyncio.gather(*self._active_ui_tasks.values(), return_exceptions=True)
        self._active_ui_tasks.clear()

    def dispatch(self, frame: dict[str, Any]) -> None:
        """Handle omp ``extension_ui_request`` frames asynchronously (never acquires chat lock)."""
        method = str(frame.get("method") or "")
        req_id = str(frame.get("id") or "")

        if method == "cancel":
            target_id = str(frame.get("targetId") or "")
            existing = self._active_ui_tasks.pop(target_id, None)
            if existing is not None and not existing.done():
                existing.cancel()
            return

        if method == "form" and req_id:
            prev = self._active_ui_tasks.pop(req_id, None)
            if prev is not None and not prev.done():
                prev.cancel()
            task = asyncio.create_task(
                self._handle_form_ui_request(req_id, frame),
                name=f"{self._spec.name}-form-{req_id}",
            )
            self._active_ui_tasks[req_id] = task
            return

        if is_rpc_approval_select(frame) and req_id:
            prev = self._active_ui_tasks.pop(req_id, None)
            if prev is not None and not prev.done():
                prev.cancel()
            task = asyncio.create_task(
                self._handle_approval_select_ui_request(req_id, frame),
                name=f"{self._spec.name}-approval-{req_id}",
            )
            self._active_ui_tasks[req_id] = task
            return

        # Fire-and-forget UI notifications (`setTitle`, `notify`, etc.) need no reply;
        # unsupported interactive dialogs (including v19.6.1 `searchSelect`) must cancel cleanly.
        if method in RPC_UNHANDLED_DIALOG_METHODS and req_id:
            self._spawn_bg(self._send_ui_response_safe(build_ui_cancel_response(req_id)))

    async def _send_ui_response_safe(self, payload: dict[str, Any]) -> None:
        try:
            await self._rpc.send_rpc(payload)
        except Exception:
            log.debug(
                "%s could not write extension_ui_response id=%s",
                self._spec.name,
                payload.get("id"),
                exc_info=True,
            )

    async def _handle_approval_select_ui_request(self, req_id: str, frame: dict[str, Any]) -> None:
        """Bridge an omp v19.5.1+ RPC ``select`` (``approval: true``) prompt through routing."""
        try:
            if self._routing is None:
                await self._send_ui_response_safe(build_ui_cancel_response(req_id))
                return

            self._on_cancel_typing()

            title = str(frame.get("title") or "Tool approval required").strip()
            raw_options = frame.get("options")
            options: list[Any] = raw_options if isinstance(raw_options, list) else []
            option_labels = [
                str(opt.get("label") or opt.get("value") or "")
                if isinstance(opt, dict)
                else str(opt)
                for opt in options
            ]
            summary = f"RPC approval prompt ({self._spec.name}): {title}"
            if option_labels:
                summary += f"\nOptions: {', '.join(lbl for lbl in option_labels if lbl)}"

            tool_call_id = str(frame.get("toolCallId") or "").strip()
            parent_tool_call_id = str(frame.get("parentToolCallId") or "").strip()
            plan_file_path = str(frame.get("planFilePath") or "").strip()
            if plan_file_path:
                summary += f"\nPlan: {plan_file_path}"

            raw_timeout = frame.get("timeout")
            if isinstance(raw_timeout, (int, float)) and raw_timeout > 0:
                ttl_seconds = max(5, int(round(float(raw_timeout) / 1000.0)))
            else:
                ttl_seconds = self._cfg.routing.default_approval_ttl_seconds

            metadata: dict[str, Any] = {
                "session": self._spec.name,
                "session_id": self._rpc.session_id,
                "rpc_ui_request_id": req_id,
                "approver": self._spec.approver,
            }
            if tool_call_id:
                metadata["tool_call_id"] = tool_call_id
            if parent_tool_call_id:
                metadata["parent_tool_call_id"] = parent_tool_call_id
            if plan_file_path:
                metadata["plan_file_path"] = plan_file_path

            result = await self._routing.route_approval(
                source=self._spec.name,
                title=title[:200],
                summary=summary,
                risk="normal",
                mode="wait",
                ttl_seconds=ttl_seconds,
                idempotency_key=f"rpc-approval:{self._rpc.session_id or self._spec.name}:{req_id}",
                tool_call_id=tool_call_id or None,
                parent_tool_call_id=parent_tool_call_id or None,
                plan_file_path=plan_file_path or None,
                metadata=metadata,
                caller_type="headless-harness",
                llm="local",
                session_id=self._rpc.session_id,
                session_title=self._rpc.session_title,
            )
            status = str(result.get("status") or "").lower()
            if status == "approved":
                chosen = pick_approval_select_option(options, approved=True)
                if chosen is not None:
                    await self._send_ui_response_safe(
                        {"type": "extension_ui_response", "id": req_id, "value": chosen}
                    )
                    return
            chosen_deny = pick_approval_select_option(options, approved=False)
            if chosen_deny is not None:
                await self._send_ui_response_safe(
                    {"type": "extension_ui_response", "id": req_id, "value": chosen_deny}
                )
            else:
                await self._send_ui_response_safe(build_ui_cancel_response(req_id))
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("%s approval select bridge failed for id=%s", self._spec.name, req_id)
            await self._send_ui_response_safe(build_ui_cancel_response(req_id))
        finally:
            self._active_ui_tasks.pop(req_id, None)

    async def _handle_form_ui_request(self, req_id: str, frame: dict[str, Any]) -> None:
        """Bridge an omp ``formDialog`` HTML <form> to ``PrincipalRoutingEngine`` (Desktop / Signal / Attention Queue)."""
        try:
            html = str(frame.get("html") or "")
            parsed = parse_omp_form_html(html)
            if self._routing is None or not parsed.fields:
                await self._send_ui_response_safe(build_ui_cancel_response(req_id))
                return

            self._on_cancel_typing()

            raw_timeout = frame.get("timeout")
            if isinstance(raw_timeout, (int, float)) and raw_timeout > 0:
                ttl_seconds = max(5, int(round(float(raw_timeout) / 1000.0)))
            else:
                ttl_seconds = self._cfg.routing.default_approval_ttl_seconds

            target = self._routing.presence.resolve_interactive_target(high_risk=False)
            desktop_ready = (
                target in ("desktop", "cc_both")
                and self._routing.desktop_bridge.is_socket_present()
            )

            answers: dict[str, Any] = {}
            if len(parsed.fields) == 1 or desktop_ready or target == "attention_queue":
                first = parsed.fields[0]
                is_single = len(parsed.fields) == 1
                question_text = (
                    first.question
                    if is_single
                    else " · ".join(f.question for f in parsed.fields[:3])
                )
                opts = first.option_labels() if is_single else []
                res = await self._routing.route_ask(
                    source=self._spec.name,
                    question=question_text,
                    options=opts,
                    allow_multiple=first.allow_multiple if is_single else False,
                    free_text=(is_single and (first.kind == "text" or not opts)),
                    default_option=first.default_option_label() if is_single else None,
                    mode="wait",
                    ttl_seconds=ttl_seconds,
                    metadata={
                        "session": self._spec.name,
                        "rpc_ui_id": req_id,
                        "questions": [f.to_dialog_dict() for f in parsed.fields],
                    },
                    caller_type="headless-harness",
                    llm="local",
                    session_id=self._rpc.session_id,
                    session_title=self._rpc.session_title,
                )
                status = str(res.get("status") or "")
                if status != "answered":
                    await self._send_ui_response_safe(
                        build_ui_cancel_response(req_id, timed_out=(status == "expired"))
                    )
                    return

                raw_meta = res.get("metadata")
                meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                form_answers = res.get("form_answers")
                if not isinstance(form_answers, dict) or not form_answers:
                    form_answers = meta.get("desktop_answers")
                if isinstance(form_answers, dict) and form_answers:
                    answers.update(form_answers)
                elif is_single:
                    sel = res.get("selected_options") or []
                    if first.allow_multiple and len(first.options) > 1:
                        answers[first.name] = list(sel)
                    elif res.get("answer") is not None:
                        answers[first.name] = res["answer"]
                    elif sel:
                        answers[first.name] = sel[0]
            else:
                # Multi-field form on messenger: walk fields sequentially as native polls
                for fld in parsed.fields:
                    opts = fld.option_labels()
                    res = await self._routing.route_ask(
                        source=self._spec.name,
                        question=fld.question,
                        options=opts,
                        allow_multiple=fld.allow_multiple,
                        free_text=(fld.kind == "text" or not opts),
                        default_option=fld.default_option_label(),
                        mode="wait",
                        ttl_seconds=ttl_seconds,
                        metadata={
                            "session": self._spec.name,
                            "rpc_ui_id": req_id,
                            "field": fld.name,
                            "questions": [fld.to_dialog_dict()],
                        },
                        caller_type="headless-harness",
                        llm="local",
                        session_id=self._rpc.session_id,
                        session_title=self._rpc.session_title,
                    )
                    status = str(res.get("status") or "")
                    if status != "answered":
                        await self._send_ui_response_safe(
                            build_ui_cancel_response(req_id, timed_out=(status == "expired"))
                        )
                        return
                    sel = res.get("selected_options") or []
                    if fld.allow_multiple and len(fld.options) > 1:
                        answers[fld.name] = list(sel)
                    elif res.get("answer") is not None:
                        answers[fld.name] = res["answer"]
                    elif sel:
                        answers[fld.name] = sel[0]

            data = build_form_data(parsed, answers)
            await self._send_ui_response_safe(build_ui_data_response(req_id, data))
        except asyncio.CancelledError:
            # Cancelled by omp (`method == 'cancel'`) or session shutdown — emit nothing
            return
        except Exception:
            log.warning(
                "%s formDialog bridge failed for id=%s", self._spec.name, req_id, exc_info=True
            )
            await self._send_ui_response_safe(build_ui_cancel_response(req_id))
        finally:
            self._active_ui_tasks.pop(req_id, None)
