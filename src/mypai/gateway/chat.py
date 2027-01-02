"""Multi-surface PrincipalChatController (messenger | ui | terminal) with unpolluted restart recall."""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

import httpx

from mypai.defaults import DEFAULT_HTTP_TIMEOUT_SECONDS
from mypai.gateway.attachments import AttachmentRecord, AttachmentStore
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.chat_forms import ChatRpcFormBridge
from mypai.gateway.chat_memory import (
    MAX_INLINE_IMAGE_BYTES,
    STATE_KEY_FRICTION_CAPTURE,
    ChatChannelName,
    _summary_prompt,
    append_timeline_fold,
    attachments_to_json,
    build_inform_handoff_prefix,
    build_passive_gateway_context,
    build_restart_gateway_context,
    embed_text,
    embed_turn,
    encode_rpc_images,
    extract_referenced_inform_ids,
    fetch_unread_informs_list,
    format_attachments_note,
    load_prompt_asset,
    normalize_source_channel,
    parse_summary_json,
    persist_chat_turn,
    reconcile_orphaned_sessions,
    summarize_session_from_db,
)
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.delivery import promote_signal_progress_bubble
from mypai.gateway.formatting import format_markdown_for_signal
from mypai.gateway.media import StagedAttachment
from mypai.gateway.rpc_session_base import (
    _MAX_PRE_REDACT_CHARS,
    MAX_THINKING_CHUNK_CHARS,
    MAX_THINKING_TURN_CHARS,
    MAX_TOOL_ARGS_PREVIEW_CHARS,
    MAX_TOOL_OUTPUT_PREVIEW_CHARS,
    BaseRpcSession,
    SessionTurnRecord,
    TurnStatus,
    extract_thinking_delta,
    format_peer_envelope,
    format_tool_args_preview,
    format_tool_output_preview,
    redact_trace_preview,
    sanitize_peer_sender,
)
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.board import BoardService
    from mypai.gateway.desktop_client import DesktopBridgeClient
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.gateway_llm import GatewayLlmRunner
    from mypai.gateway.informs import InformService
    from mypai.gateway.presence import PrincipalPresenceState
    from mypai.gateway.routing import PrincipalRoutingEngine

log = logging.getLogger(__name__)

# Re-exported helper aliases for tests and sibling modules
_parse_summary_json = parse_summary_json


def resolve_starter_surface(
    presence: PrincipalPresenceState | None,
    *,
    preferred_if_unsure: ChatChannelName | None = None,
    inactivity_threshold_seconds: int = 7200,
    urgency: str = "normal",
    now: datetime | None = None,
) -> tuple[ChatChannelName, str, bool]:
    """Resolve ``(surface, reason, notify_allowed)`` for a ``ConversationStarter``.

    Routing contract (Phase 21 §1.5):
    - If Principal activity was ``<= inactivity_threshold_seconds`` ago and a concrete
      ``last_interaction_surface`` is known, route to that last active surface.
    - Otherwise (inactive ``> threshold`` or uncertain presence), route to
      ``preferred_if_unsure`` when specified; else derive from presence preference.
    - Respect DND / silent hours unless ``urgency == "urgent"`` (always persists turn + SSE).
    """
    cur = now or datetime.now(timezone.utc)
    if cur.tzinfo is None:
        cur = cur.replace(tzinfo=timezone.utc)

    surface: ChatChannelName = "webui"
    reason = "default"
    if presence is not None:
        last_at = getattr(presence, "last_interaction_at", None)
        last_surface = getattr(presence, "last_interaction_surface", None)
        inactivity_s: float | None = None
        if isinstance(last_at, datetime):
            ref_dt = last_at if last_at.tzinfo is not None else last_at.replace(tzinfo=timezone.utc)
            inactivity_s = max(0.0, (cur - ref_dt).total_seconds())

        if (
            inactivity_s is not None
            and inactivity_s <= float(inactivity_threshold_seconds)
            and last_surface in ("webui", "console", "signal")
        ):
            surface = last_surface
            reason = "active_surface"
        elif preferred_if_unsure is not None:
            surface = preferred_if_unsure
            reason = "preferred_if_unsure"
        else:
            pref_ch = presence.preferred_channel(cur)
            surface = "signal" if pref_ch == "messenger" else "webui"
            reason = "presence_fallback"

        is_urgent = str(urgency or "normal").strip().lower() == "urgent"
        if surface == "signal":
            silent = bool(presence.is_messenger_silent(cur))
            notify_allowed = (not silent) or is_urgent
        else:
            dnd_active = bool(
                getattr(presence, "manual_dnd", False) or getattr(presence, "desktop_dnd", False)
            )
            notify_allowed = (not dnd_active) or is_urgent
        return surface, reason, notify_allowed

    if preferred_if_unsure is not None:
        return preferred_if_unsure, "preferred_if_unsure", True
    return "webui", "default", True


__all__ = [
    "ChatTurnExecutionResult",
    "ChatTurnInput",
    "MAX_INLINE_IMAGE_BYTES",
    "MAX_THINKING_CHUNK_CHARS",
    "MAX_THINKING_TURN_CHARS",
    "MAX_TOOL_ARGS_PREVIEW_CHARS",
    "MAX_TOOL_OUTPUT_PREVIEW_CHARS",
    "PrincipalChatController",
    "_parse_summary_json",
    "_summary_prompt",
    "extract_thinking_delta",
    "format_tool_args_preview",
    "format_tool_output_preview",
    "redact_trace_preview",
    "resolve_starter_surface",
]


@dataclass(slots=True)
class ChatTurnExecutionResult:
    """Structured outcome of executing one principal chat turn."""

    turn_id: int | None
    assistant_turn_id: int | None
    reply: str
    session_id: str | None
    source_channel: ChatChannelName
    suppressed: bool = False
    aborted: bool = False
    exited: bool = False
    error: str | None = None
    attachments: list[dict[str, Any]] = field(default_factory=list)


class PrincipalChatController(BaseRpcSession):
    """On-demand multi-surface RPC chat controller with Postgres RRF recall and SSE live-sync."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        channel: ChannelAdapter,
        *,
        session_config: NamedSessionConfig,
        http_client: httpx.AsyncClient | None = None,
        lifeos_cmd_override: list[str] | None = None,
        event_bus: UiEventBus | None = None,
        attachments: AttachmentStore | None = None,
        informs: InformService | None = None,
        presence: PrincipalPresenceState | None = None,
        gateway_llm: GatewayLlmRunner | None = None,
    ) -> None:
        default_preamble = (
            load_prompt_asset("principal-chat.md")
            if session_config.preamble is None and session_config.preamble_file is None
            else ""
        )
        super().__init__(
            config,
            session_config,
            db=db,
            default_preamble=default_preamble,
            cmd_override=lifeos_cmd_override,
            event_bus=event_bus,
            bind_client_id=False,
        )
        self._db = db
        self._channel = channel
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
        self._attachments: AttachmentStore | None = attachments
        self._informs: InformService | None = informs
        self._presence: PrincipalPresenceState | None = presence
        self._gateway_llm: GatewayLlmRunner | None = gateway_llm
        self._routing: PrincipalRoutingEngine | None = None
        self._board: BoardService | None = None
        self._desktop_bridge: DesktopBridgeClient | None = None

        self._forms = ChatRpcFormBridge(
            config=config,
            session_config=session_config,
            rpc=self._rpc,
            on_cancel_typing=self._cancel_typing_keepalive,
            spawn_bg=self._spawn_bg,
        )

        self._last_seen_event_id: int = 0
        self._last_seen_resolution_turn_id: int = 0
        self._last_inbound_envelope_ts: int | None = None
        self._last_assistant_turn_id: int | None = None
        self._previous_session_id: str | None = None
        self._previous_session_file: str | None = None

        self._typing_task: asyncio.Task[None] | None = None
        self._typing_active: bool = False
        self._typing_sent: bool = False
        self._progress_task: asyncio.Task[None] | None = None
        self._signal_progress_ts: int | None = None
        self._signal_progress_delay_seconds: float = 3.0
        self._signal_thinking_delay_seconds: float = 8.0
        self._signal_progress_edit_throttle_seconds: float = 2.0
        self._signal_progress_last_edit_mono: float = 0.0
        self._signal_progress_had_tool: bool = False
        self._signal_progress_tool_line: str = ""
        self._signal_progress_last_text: str = ""

        self._turn_assistant_text: str = ""
        self._turn_thinking_chars: int = 0
        self._tool_start_times: dict[str, float] = {}
        self._tool_names_by_id: dict[str, str] = {}
        self._turn_notified: bool = False
        self._turn_notified_texts: list[str] = []
        self._active_source_channel: ChatChannelName = "signal"
        self._is_maintenance_turn: bool = False
        self._active_tracked_turn_id: str | None = None
        self._active_principal_turn_id: int | None = None

    @property
    def last_inbound_envelope_ts(self) -> int | None:
        return self._last_inbound_envelope_ts

    @property
    def last_assistant_turn_id(self) -> int | None:
        return self._last_assistant_turn_id

    @property
    def previous_session_id(self) -> str | None:
        return self._previous_session_id

    @property
    def previous_session_file(self) -> str | None:
        return self._previous_session_file

    @property
    def _active_ui_tasks(self) -> dict[str, asyncio.Task[None]]:
        return self._forms._active_ui_tasks

    def status(self) -> dict[str, Any]:
        st = self._rpc.status()
        st["previous_session_id"] = self._previous_session_id
        return st

    def set_routing_engine(self, routing: PrincipalRoutingEngine | None) -> None:
        """Attach PrincipalRoutingEngine for omp formDialog/approval RPC UI requests."""
        self._routing = routing
        self._forms.set_routing_engine(routing)

    def set_informs(self, informs: InformService | None) -> None:
        self._informs = informs

    def set_attachments(self, attachments: AttachmentStore | None) -> None:
        self._attachments = attachments

    def set_presence(self, presence: PrincipalPresenceState | None) -> None:
        self._presence = presence

    def set_board(self, board: BoardService | None) -> None:
        self._board = board

    def set_desktop_bridge(self, desktop_bridge: DesktopBridgeClient | None) -> None:
        self._desktop_bridge = desktop_bridge

    def is_friction_capture_enabled(self) -> bool:
        return bool(self._cfg.chat.friction_capture_enabled)

    async def set_friction_capture_enabled(self, enabled: bool) -> bool:
        val = bool(enabled)
        self._cfg.chat.friction_capture_enabled = val
        if self._db is not None and hasattr(self._db, "set_state"):
            try:
                await self._db.set_state(STATE_KEY_FRICTION_CAPTURE, val)
            except Exception:
                log.debug("Could not persist friction_capture_enabled state", exc_info=True)
        self._publish_chat({"type": "chat_settings", "friction_capture_enabled": val})
        return val

    def pop_signal_progress_ts(self) -> int | None:
        """Consume the active editable ``⏳ Working`` progress message timestamp (if any)."""
        ts = self._signal_progress_ts
        self._signal_progress_ts = None
        return ts

    async def _mark_inform_read_safe(
        self,
        inform_id: str,
        *,
        read_channel: ChatChannelName,
        actor: str,
        record_presence: bool = True,
        silent: bool = True,
    ) -> None:
        """Invoke ``self._informs.mark_read`` while staying compatible with minimal test doubles."""
        if self._informs is None or not hasattr(self._informs, "mark_read"):
            return
        fn = self._informs.mark_read
        kwargs: dict[str, Any] = {"read_channel": read_channel, "actor": actor}
        try:
            params = inspect.signature(fn).parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
            if has_varkw or "record_presence" in params:
                kwargs["record_presence"] = record_presence
            if has_varkw or "silent" in params:
                kwargs["silent"] = silent
        except (TypeError, ValueError):
            pass
        await fn(inform_id, **kwargs)

    def _effective_presence(self) -> PrincipalPresenceState | None:
        if self._presence is not None:
            return self._presence
        if self._routing is not None:
            return self._routing.presence
        return None

    def _record_presence_interaction(self, source_channel: ChatChannelName) -> None:
        pres = self._effective_presence()
        if pres is None:
            return
        pres.record_interaction(source_channel)

    def _publish_chat(self, payload: dict[str, Any]) -> None:
        if self._event_bus is None:
            return
        try:
            body = dict(payload)
            body.setdefault("ts", iso_utc(datetime.now(timezone.utc)))
            self._event_bus.publish("chat", body)
        except Exception:
            log.debug("Failed to publish chat SSE event", exc_info=True)

    def _cancel_typing_keepalive(self) -> None:
        """Stop periodic typing refreshes and pending progress banner after a reply has been sent."""
        if self._typing_task is not None and not self._typing_task.done():
            self._typing_task.cancel()
        self._typing_task = None
        if self._progress_task is not None and not self._progress_task.done():
            self._progress_task.cancel()
        self._progress_task = None

    def note_outbound_reply(self, text: str, *, source: str = "mypai-mcp") -> bool:
        """Record that THIS chat session delivered a reply via principal_inform / principal_ask_question."""
        if not self._rpc.busy:
            return False
        name = self._spec.name
        if source == name or source.startswith((f"{name}:", f"{name} ", f"{name}-")):
            self._turn_notified = True
            self._cancel_typing_keepalive()
            if text.strip():
                self._turn_notified_texts.append(text.strip())
            return True
        return False

    async def start(self) -> None:
        """Startup hook: hydrate settings, recover orphaned unsummarized sessions, prune expired events."""
        if self._db is not None:
            if hasattr(self._db, "get_state"):
                try:
                    saved_friction = await self._db.get_state(STATE_KEY_FRICTION_CAPTURE)
                    if isinstance(saved_friction, bool):
                        self._cfg.chat.friction_capture_enabled = saved_friction
                    elif isinstance(saved_friction, dict) and isinstance(
                        saved_friction.get("enabled"), bool
                    ):
                        self._cfg.chat.friction_capture_enabled = saved_friction["enabled"]
                except Exception:
                    log.debug("Could not restore friction_capture_enabled state", exc_info=True)
            try:
                self._last_seen_event_id = await self._db.latest_gateway_event_id()
            except Exception:
                log.debug("Could not read initial gateway event watermark", exc_info=True)
            try:
                await self._db.prune_expired_gateway_events()
            except Exception:
                log.debug("Could not prune expired gateway events", exc_info=True)
            self._spawn_bg(self.reconcile_orphaned_sessions())

    async def stop(self) -> None:
        """Graceful shutdown hook: retain/close active session and cancel background tasks."""
        await self._rpc.cancel_and_await_idle_timer()
        await self._stop_typing_loop()
        if self.is_busy:
            await self.abort()
        if self._rpc.proc is not None:
            await self.close_session(reason="shutdown")
        await self._forms.stop()
        await self._cancel_bg_tasks()
        if self._owns_client:
            await self._client.aclose()

    async def _run_tracked_send_turn(
        self,
        rec: SessionTurnRecord,
        turn: ChatTurnInput,
        peer_sender: str | None,
    ) -> dict[str, Any]:
        """Run a tracked /v1/sessions/{name}/send turn in the background without wedging RPC."""
        try:
            res = await self._execute_turn(
                turn,
                peer_sender=peer_sender,
                tracked_turn_id=rec.turn_id,
            )
        except Exception as exc:
            err_msg = str(exc)
            self._turns.finish(
                rec.turn_id,
                status="error",
                text=self._turn_assistant_text,
                error=err_msg,
            )
            self._finish_linked_turns(
                status="error",
                text=self._turn_assistant_text,
                error=err_msg,
            )
            raise

        status: TurnStatus
        if res.exited:
            status = "exited"
        elif res.aborted:
            status = "aborted"
        elif res.error is not None:
            status = "error"
        else:
            status = "completed"

        final_text = res.reply or ""
        self._turns.finish(
            rec.turn_id,
            status=status,
            text=final_text,
            error=res.error,
        )
        self._finish_linked_turns(status=status, text=final_text, error=res.error)
        return rec.to_dict(dispatched="prompt")

    async def send_message(
        self,
        message: str,
        *,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
        sender: str | None = None,
        principal_verified: bool = False,
    ) -> dict[str, Any]:
        """Uniform /v1/sessions/{name}/send entrypoint for chat sessions (non-wedging)."""
        del principal_verified
        clean_sender = sanitize_peer_sender(sender)
        wire_msg = format_peer_envelope(message, clean_sender)

        if mode in ("steer", "follow_up") and self.is_active and self.is_busy:
            rec = self._turns.create(self.name, mode=mode, sender=clean_sender)
            ok = (
                await self.steer(wire_msg, source_channel="webui")
                if mode == "steer"
                else await self.follow_up(wire_msg, source_channel="webui")
            )
            if ok:
                self._linked_turn_ids.append(rec.turn_id)
                return rec.to_dict(dispatched=mode, include_partial=True)
            # Fall through to prompt dispatch if the active turn finished before steer/follow_up landed
        else:
            rec = self._turns.create(self.name, mode=mode, sender=clean_sender)

        turn = ChatTurnInput(text=message, source_channel="webui")
        return await self._await_tracked_send(
            rec,
            lambda: self._run_tracked_send_turn(rec, turn, clean_sender),
            wait_reply=wait_reply,
            timeout_s=timeout_s,
            task_name=f"{self.name}-send-{rec.turn_id}",
        )

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        self._remove_turn_context_file()
        self._forms.cancel_all()
        self._tool_start_times.clear()
        self._tool_names_by_id.clear()
        prev_sid = self._rpc.session_id
        prev_sfile = self._rpc.session_file
        if prev_sid:
            self._previous_session_id = prev_sid
        if prev_sfile:
            self._previous_session_file = prev_sfile
        self._publish_session_state(reason="crash")
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(
                {
                    "status": "exited",
                    "text": self._turn_assistant_text,
                    "returncode": rc,
                }
            )
        if prev_state != "retaining":
            self._publish_chat(
                {
                    "type": "chat_error",
                    "session_id": prev_sid,
                    "source_channel": self._active_source_channel,
                    "error": (
                        "Chat session restarted — send your next message to continue with full memory."
                    ),
                }
            )

    def _dispatch_extension_ui_request(self, frame: dict[str, Any]) -> None:
        """Delegate omp extension_ui_request frames to ChatRpcFormBridge."""
        self._forms.dispatch(frame)

    def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
        self._observe_frame_durable_telemetry(frame)
        self._observe_live_trace_frame(frame, skip=self._is_maintenance_turn)
        ftype = frame.get("type")
        if ftype == "extension_ui_request":
            self._dispatch_extension_ui_request(frame)
            return

        if ftype == "message_update":
            if not self._is_maintenance_turn:
                delta = self._extract_frame_text_delta(frame)
                if delta:
                    self._turn_stream_chunks.append(delta)
                    self._turns.update_partial(
                        self._active_tracked_turn_id,
                        "".join(self._turn_stream_chunks),
                    )
                    self._publish_chat(
                        {
                            "type": "chat_delta",
                            "turn_id": self._active_principal_turn_id,
                            "session_id": self._rpc.session_id,
                            "source_channel": self._active_source_channel,
                            "delta": delta,
                        }
                    )
                thinking = extract_thinking_delta(frame)
                if thinking:
                    remaining = MAX_THINKING_TURN_CHARS - self._turn_thinking_chars
                    if remaining > 0:
                        bounded = thinking[: min(remaining * 2, _MAX_PRE_REDACT_CHARS)]
                        scrubbed = redact_trace_preview(bounded)
                        capped = scrubbed[:remaining]
                        if capped:
                            self._turn_thinking_chars += len(capped)
                            for offset in range(0, len(capped), MAX_THINKING_CHUNK_CHARS):
                                chunk = capped[offset : offset + MAX_THINKING_CHUNK_CHARS]
                                self._publish_chat(
                                    {
                                        "type": "chat_thinking_delta",
                                        "turn_id": self._active_principal_turn_id,
                                        "session_id": self._rpc.session_id,
                                        "source_channel": self._active_source_channel,
                                        "delta": chunk,
                                    }
                                )
            return

        if ftype == "tool_execution_start":
            tool_name = str(frame.get("toolName") or "")
            tool_call_id = str(frame.get("toolCallId") or "")
            if tool_call_id:
                self._tool_start_times[tool_call_id] = time.monotonic()
                if tool_name:
                    self._tool_names_by_id[tool_call_id] = tool_name
            if tool_name and not self._is_maintenance_turn:
                args_preview = format_tool_args_preview(frame.get("args"))
                self._publish_chat(
                    {
                        "type": "chat_tool_status",
                        "session_id": self._rpc.session_id,
                        "source_channel": self._active_source_channel,
                        "tool_call_id": tool_call_id,
                        "tool": tool_name,
                        "status": "running",
                        "args_preview": args_preview,
                    }
                )
                if self._active_source_channel == "signal":
                    self._signal_progress_had_tool = True
                    line = self._format_signal_tool_progress(tool_name, frame.get("args"))
                    self._signal_progress_tool_line = line
                    self._maybe_update_signal_progress(line)
            return

        if ftype == "tool_execution_update":
            tool_call_id = str(frame.get("toolCallId") or "")
            tool_name = str(frame.get("toolName") or self._tool_names_by_id.get(tool_call_id) or "")
            if tool_name and not self._is_maintenance_turn:
                partial_output = format_tool_output_preview(frame.get("partialResult"))
                self._publish_chat(
                    {
                        "type": "chat_tool_status",
                        "session_id": self._rpc.session_id,
                        "source_channel": self._active_source_channel,
                        "tool_call_id": tool_call_id,
                        "tool": tool_name,
                        "status": "running",
                        "partial_output": partial_output,
                    }
                )
            return

        if ftype == "tool_execution_end":
            tool_call_id = str(frame.get("toolCallId") or "")
            tool_name = str(
                frame.get("toolName") or self._tool_names_by_id.pop(tool_call_id, "") or ""
            )
            if tool_call_id:
                self._tool_names_by_id.pop(tool_call_id, None)
            started_mono = self._tool_start_times.pop(tool_call_id, None) if tool_call_id else None
            duration_ms = (
                int(round(max(0.0, (time.monotonic() - started_mono) * 1000.0)))
                if started_mono is not None
                else None
            )
            is_error = bool(frame.get("isError"))
            if tool_name and not self._is_maintenance_turn:
                result_preview = format_tool_output_preview(frame.get("result"))
                self._publish_chat(
                    {
                        "type": "chat_tool_status",
                        "session_id": self._rpc.session_id,
                        "source_channel": self._active_source_channel,
                        "tool_call_id": tool_call_id,
                        "tool": tool_name,
                        "status": "error" if is_error else "done",
                        "duration_ms": duration_ms,
                        "result_preview": result_preview,
                    }
                )
            is_principal_reply_tool = tool_name in (
                "principal_inform",
                "principal_ask_question",
            ) or tool_name.endswith(("_principal_inform", "_principal_ask_question"))
            if is_principal_reply_tool and not is_error:
                self._turn_notified = True
                self._cancel_typing_keepalive()
            return

        if ftype == "message_end":
            text = self._extract_frame_assistant_text(frame)
            if text:
                self._turn_assistant_text = text
                self._turns.update_partial(self._active_tracked_turn_id, text)
            return

        if ftype == "prompt_result":
            req_id = frame.get("id")
            if self._turn_req_id and req_id and req_id != self._turn_req_id:
                return
            status = str(frame.get("status") or "completed")
            raw_err = frame.get("error")
            err = str(raw_err.get("message") or raw_err) if isinstance(raw_err, dict) else raw_err
            self._settle_turn_future(
                {
                    "status": status,
                    "text": self._turn_assistant_text,
                    "error": err,
                }
            )
            return

        if ftype == "agent_end":
            if frame.get("isTerminal") is False:
                return
            self._settle_turn_future(
                {
                    "status": "aborted" if self._turn_aborted else "completed",
                    "text": self._turn_assistant_text,
                }
            )
            return

        if ftype == "response" and frame.get("success") is False:
            req_id = frame.get("id")
            if self._turn_req_id and req_id == self._turn_req_id:
                self._settle_turn_future(
                    {
                        "status": "error",
                        "text": self._turn_assistant_text,
                        "error": frame.get("error") or "RPC error",
                    }
                )

    @staticmethod
    def _format_signal_tool_progress(tool_name: str, args: Any) -> str:
        """Build a concise, redacted ``⏳ <tool>: <target>`` line for Signal in-place edits."""
        short_tool = tool_name.split("__")[-1].strip()[:32] or "tool"
        target = ""
        if isinstance(args, dict):
            for key in ("command", "cmd", "path", "file_path", "pattern", "query", "url", "target"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    target = " ".join(val.strip().split())
                    break
        if not target:
            preview = format_tool_args_preview(args)
            if preview:
                target = " ".join(preview.strip().split())
        if target:
            target = redact_trace_preview(target)[:56].strip()
        if target:
            return f"⏳ {short_tool}: {target}"
        return f"⏳ {short_tool}"

    def _maybe_update_signal_progress(self, progress_text: str) -> None:
        """Throttle in-place edits (>= 2.0s) of the single ``⏳`` progress bubble on Signal."""
        ts = self._signal_progress_ts
        if ts is None or self._turn_notified:
            return
        if progress_text == self._signal_progress_last_text:
            return
        now_m = time.monotonic()
        throttle = max(0.0, float(self._signal_progress_edit_throttle_seconds))
        if (now_m - self._signal_progress_last_edit_mono) < throttle:
            return
        self._signal_progress_last_edit_mono = now_m
        self._signal_progress_last_text = progress_text

        async def _edit() -> None:
            try:
                await self._channel.send_message(
                    progress_text,
                    edit_timestamp=ts,
                    text_mode="styled",
                    no_urgent=True,
                )
            except Exception:
                log.debug("Signal progress edit failed (non-fatal)", exc_info=True)

        self._spawn_bg(_edit())

    async def _start_typing_loop(self) -> None:
        await self._stop_typing_loop()
        self._typing_active = True
        self._typing_sent = False
        self._signal_progress_ts = None
        self._signal_progress_had_tool = False
        self._signal_progress_tool_line = ""
        self._signal_progress_last_text = ""
        self._signal_progress_last_edit_mono = 0.0

        # 0ms: send native Signal typing indicator immediately (zero artificial delay).
        try:
            await self._channel.send_typing(active=True)
            self._typing_sent = True
        except Exception:
            pass

        async def _loop() -> None:
            interval = max(1.0, float(self._cfg.chat_typing_interval_seconds))
            while True:
                await asyncio.sleep(interval)
                try:
                    await self._channel.send_typing(active=True)
                    self._typing_sent = True
                except Exception:
                    pass

        async def _progress_timer() -> None:
            progress_delay = max(0.01, float(self._signal_progress_delay_seconds))
            thinking_delay = max(progress_delay, float(self._signal_thinking_delay_seconds))

            # t = 3.0s: send single minimal editable ⏳ bubble (no "Working…" clutter).
            await asyncio.sleep(progress_delay)
            if (
                not self._typing_active
                or self._turn_notified
                or self._signal_progress_ts is not None
            ):
                return
            initial_text = (
                self._signal_progress_tool_line
                if (self._signal_progress_had_tool and self._signal_progress_tool_line)
                else "⏳"
            )
            try:
                res = await self._channel.send_message(
                    initial_text,
                    text_mode="styled",
                    no_urgent=True,
                )
                if res.sent_ts is not None and self._typing_active:
                    self._signal_progress_ts = res.sent_ts
                    self._signal_progress_last_edit_mono = time.monotonic()
                    self._signal_progress_last_text = initial_text
            except Exception:
                log.debug("Signal progress bubble send failed (non-fatal)", exc_info=True)
                return

            # t = 8.0s: if extended reasoning without any tool call, edit in-place -> ⏳ Thinking…
            rem_thinking = max(0.0, thinking_delay - progress_delay)
            if rem_thinking > 0.0:
                await asyncio.sleep(rem_thinking)
            if (
                not self._typing_active
                or self._turn_notified
                or self._signal_progress_had_tool
                or self._signal_progress_ts is None
            ):
                return
            thinking_text = "⏳ Thinking…"
            try:
                await self._channel.send_message(
                    thinking_text,
                    edit_timestamp=self._signal_progress_ts,
                    text_mode="styled",
                    no_urgent=True,
                )
                self._signal_progress_last_edit_mono = time.monotonic()
                self._signal_progress_last_text = thinking_text
            except Exception:
                log.debug("Signal thinking progress edit failed (non-fatal)", exc_info=True)

        self._typing_task = asyncio.create_task(_loop(), name=f"{self._spec.name}-typing")
        self._progress_task = asyncio.create_task(
            _progress_timer(), name=f"{self._spec.name}-signal-progress"
        )

    async def _stop_typing_loop(self, *, clear_progress_banner: bool = False) -> None:
        was_sent = self._typing_sent
        self._typing_active = False
        self._typing_sent = False
        for attr in ("_typing_task", "_progress_task"):
            task = getattr(self, attr)
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                setattr(self, attr, None)
        if clear_progress_banner and self._signal_progress_ts is not None:
            prog_ts = self._signal_progress_ts
            self._signal_progress_ts = None
            rm_fn = getattr(self._channel, "remote_delete", None)
            if callable(rm_fn):
                try:
                    await rm_fn(prog_ts)
                except Exception:
                    pass
        if was_sent:
            try:
                await self._channel.send_typing(active=False)
            except Exception:
                pass

    async def _resolve_surface_attachments(
        self,
        attachment_ids: list[str] | None,
        *,
        source_channel: ChatChannelName,
    ) -> tuple[list[StagedAttachment], list[AttachmentRecord]]:
        if not attachment_ids:
            return [], []
        if self._attachments is None:
            raise ValueError("Attachment store is not configured")
        records = await self._attachments.resolve_attachments(
            list(attachment_ids),
            owner_kind="chat_turn",
            owner_id=None,
            source_channel=source_channel,
        )
        staged: list[StagedAttachment] = []
        for rec in records:
            staged.append(
                StagedAttachment(
                    id=rec.id,
                    channel=source_channel,
                    envelope_ts=0,
                    file_path=self._attachments.file_path(rec),
                    mime_type=rec.mime_type,
                    size_bytes=rec.size_bytes,
                )
            )
        return staged, records

    async def _execute_turn(
        self,
        turn: ChatTurnInput,
        *,
        attachment_records: list[AttachmentRecord] | None = None,
        peer_sender: str | None = None,
        tracked_turn_id: str | None = None,
    ) -> ChatTurnExecutionResult:
        """Run one full multi-surface chat turn under lock, publishing live SSE events."""
        source_channel = normalize_source_channel(turn.source_channel)
        clean_sender = sanitize_peer_sender(peer_sender)
        if clean_sender is None:
            self._record_presence_interaction(source_channel)

        async with self._lock:
            self._active_source_channel = source_channel
            self._active_tracked_turn_id = tracked_turn_id
            self._turn_stream_chunks = []
            self._turn_thinking_chars = 0
            self._tool_start_times.clear()
            self._tool_names_by_id.clear()
            self._last_assistant_turn_id = None
            if turn.envelope_ts is not None:
                self._last_inbound_envelope_ts = turn.envelope_ts
            self._rpc.cancel_idle_timer()
            if source_channel == "signal" and clean_sender is None:
                await self._start_typing_loop()

            try:
                just_woke = await self._rpc.ensure_awake()
                assert self._rpc.session_id is not None
                if just_woke:
                    self._publish_session_state(reason="wake")
                sid = self._rpc.session_id

                # Build STRICTLY EPHEMERAL prompt prefix blocks (NEVER persisted or summarized).
                prefix_blocks: list[str] = []
                unread_informs: list[dict[str, Any]] = []
                if just_woke:
                    gw_ctx, self._last_seen_event_id = await build_restart_gateway_context(
                        config=self._cfg,
                        db=self._db,
                        client=self._client,
                        query_text=turn.text,
                        current_session_id=sid,
                        previous_session_id=self._previous_session_id,
                        previous_session_file=self._previous_session_file,
                        informs=self._informs,
                        last_seen_event_id=self._last_seen_event_id,
                        gateway_llm=self._gateway_llm,
                    )
                    if gw_ctx:
                        prefix_blocks.append(gw_ctx)
                    unread_informs = await fetch_unread_informs_list(self._informs, self._db)
                else:
                    (
                        gw_passive,
                        self._last_seen_event_id,
                        self._last_seen_resolution_turn_id,
                        unread_informs,
                    ) = await build_passive_gateway_context(
                        db=self._db,
                        informs=self._informs,
                        last_seen_event_id=self._last_seen_event_id,
                        last_seen_resolution_turn_id=self._last_seen_resolution_turn_id,
                    )
                    if gw_passive:
                        prefix_blocks.append(gw_passive)

                # Auto-mark any unread IN-* explicitly referenced by handle/ID in the Principal's turn
                # and inject its full <inform-handoff> so principal-chat can answer immediately.
                auto_marked_informs: set[str] = set()
                if turn.inform_id:
                    auto_marked_informs.add(turn.inform_id)
                if unread_informs and turn.text.strip():
                    ref_ids = extract_referenced_inform_ids(turn.text, unread_informs)
                    unread_by_id = {str(inf.get("id") or ""): inf for inf in unread_informs}
                    for ref_inf_id in ref_ids:
                        if ref_inf_id in auto_marked_informs:
                            continue
                        auto_marked_informs.add(ref_inf_id)
                        ref_inf = unread_by_id.get(ref_inf_id)
                        if ref_inf is not None:
                            prefix_blocks.append(build_inform_handoff_prefix(ref_inf))
                        if self._informs is not None:
                            try:
                                await self._mark_inform_read_safe(
                                    ref_inf_id,
                                    read_channel=source_channel,
                                    actor="chat:auto_ref",
                                    record_presence=False,
                                    silent=True,
                                )
                            except Exception:
                                log.debug(
                                    "Could not auto-mark referenced inform %s read",
                                    ref_inf_id,
                                    exc_info=True,
                                )

                # inform-to-chat handoff: load full inform + seed, inject prefix, mark read
                if turn.inform_id and self._informs is not None:
                    try:
                        inform = await self._informs.get_inform(turn.inform_id)
                        if inform is not None:
                            prefix_blocks.append(build_inform_handoff_prefix(inform))
                            try:
                                await self._mark_inform_read_safe(
                                    turn.inform_id,
                                    read_channel=source_channel,
                                    actor=source_channel,
                                    silent=True,
                                )
                            except Exception:
                                log.debug(
                                    "Could not mark inform %s read on chat handoff",
                                    turn.inform_id,
                                    exc_info=True,
                                )
                    except Exception:
                        log.warning(
                            "Could not load inform %s for chat handoff",
                            turn.inform_id,
                            exc_info=True,
                        )

                if turn.approval_context:
                    ap = turn.approval_context
                    prefix_blocks.append(
                        "[Question about pending approval — remains pending until explicitly resolved]\n"
                        f"ID: {ap.get('id')} | Risk: {ap.get('risk')} | Title: {ap.get('title')}\n"
                        f"Summary: {ap.get('summary', '')}"
                    )

                att_note = format_attachments_note(turn.attachments)
                user_parts = [p for p in (turn.text.strip(), att_note) if p]
                raw_user_body = "\n\n".join(user_parts) or "(attachment)"
                user_body = format_peer_envelope(raw_user_body, clean_sender)
                if clean_sender is not None:
                    full_prompt = (
                        "\n\n".join([*prefix_blocks, user_body]) if prefix_blocks else user_body
                    )
                else:
                    full_prompt = (
                        "\n\n".join([*prefix_blocks, f"[Principal message]\n{user_body}"])
                        if prefix_blocks
                        else user_body
                    )

                # Persist ONLY clean principal message (NEVER <gateway-context> or <inform-handoff>)
                att_json = attachments_to_json(turn.attachments)
                principal_turn_id = await persist_chat_turn(
                    self._db,
                    session_id=sid,
                    source_channel=source_channel,
                    role="principal",
                    content=user_body,
                    attachments=att_json,
                )
                if principal_turn_id is not None:
                    self._spawn_bg(
                        embed_turn(
                            self._cfg,
                            self._db,
                            self._client,
                            principal_turn_id,
                            user_body,
                            gateway_llm=self._gateway_llm,
                        )
                    )
                    if (
                        source_channel == "signal"
                        and turn.envelope_ts is not None
                        and self._db is not None
                        and hasattr(self._db, "save_message_ref")
                    ):
                        try:
                            await self._db.save_message_ref(
                                channel="messenger",
                                external_id=str(turn.envelope_ts),
                                target_kind="chat_turn",
                                target_id=str(principal_turn_id),
                                is_primary=False,
                            )
                        except Exception:
                            log.debug(
                                "Could not save principal chat_turn message ref %s",
                                principal_turn_id,
                                exc_info=True,
                            )
                    if attachment_records and self._attachments is not None:
                        for rec in attachment_records:
                            try:
                                await self._attachments.claim_attachment(
                                    rec.id,
                                    owner_kind="chat_turn",
                                    owner_id=str(principal_turn_id),
                                )
                            except Exception:
                                log.debug("Could not claim attachment %s", rec.id, exc_info=True)

                self._active_principal_turn_id = principal_turn_id
                self._publish_chat(
                    {
                        "type": "chat_turn_start",
                        "turn_id": principal_turn_id,
                        "session_id": sid,
                        "source_channel": source_channel,
                        "text": user_body,
                        "attachments": att_json,
                        "inform_id": turn.inform_id,
                    }
                )

                images = encode_rpc_images(turn.attachments)
                live_tid = tracked_turn_id or (
                    str(principal_turn_id)
                    if principal_turn_id is not None
                    else f"chat-{self._rpc_seq + 1}"
                )
                self._start_live_trace_turn(live_tid)
                await self._begin_durable_turn_telemetry(
                    turn_id=live_tid,
                    metadata={"source_channel": source_channel},
                )
                try:
                    result = await self._dispatch_prompt_and_wait(full_prompt, images=images)
                except Exception as exc:
                    dur_ms = await self._finish_durable_turn_telemetry(
                        status="error",
                        error_summary=str(exc),
                    )
                    self._finish_live_trace_turn("error", duration_ms=dur_ms)
                    raise

                status = str(result.get("status") or "completed")
                raw_text = str(result.get("text") or "").strip()

                if status == "exited":
                    dur_ms = await self._finish_durable_turn_telemetry(
                        status="exited",
                        error_summary=f"Session exited (rc={result.get('returncode')})",
                    )
                    self._finish_live_trace_turn("exited", duration_ms=dur_ms)
                    return ChatTurnExecutionResult(
                        turn_id=principal_turn_id,
                        assistant_turn_id=None,
                        reply="",
                        session_id=sid,
                        source_channel=source_channel,
                        exited=True,
                        attachments=att_json,
                    )

                self._rpc.turn_count += 1
                self._rpc.touch_activity()

                if status == "error":
                    raw_err = result.get("error") or "Unknown error"
                    err_msg = (
                        str(raw_err.get("message") or raw_err)
                        if isinstance(raw_err, dict)
                        else str(raw_err)
                    )
                    dur_ms = await self._finish_durable_turn_telemetry(
                        status="error",
                        error_summary=err_msg,
                    )
                    self._finish_live_trace_turn("error", duration_ms=dur_ms)
                    self._publish_chat(
                        {
                            "type": "chat_error",
                            "session_id": sid,
                            "source_channel": source_channel,
                            "error": err_msg,
                        }
                    )
                    return ChatTurnExecutionResult(
                        turn_id=principal_turn_id,
                        assistant_turn_id=None,
                        reply=f"⚠️ **Chat error** · {err_msg}",
                        session_id=sid,
                        source_channel=source_channel,
                        error=err_msg,
                        attachments=att_json,
                    )

                if status == "aborted" or self._turn_aborted:
                    self._rpc.last_outcome = "aborted"
                    dur_ms = await self._finish_durable_turn_telemetry(
                        status="aborted",
                        error_summary="Turn aborted",
                    )
                    self._finish_live_trace_turn("aborted", duration_ms=dur_ms)
                    self._publish_chat(
                        {
                            "type": "chat_error",
                            "session_id": sid,
                            "source_channel": source_channel,
                            "error": "Turn aborted",
                        }
                    )
                    return ChatTurnExecutionResult(
                        turn_id=principal_turn_id,
                        assistant_turn_id=None,
                        reply="",
                        session_id=sid,
                        source_channel=source_channel,
                        aborted=True,
                        attachments=att_json,
                    )

                dur_ms = await self._finish_durable_turn_telemetry(status="completed")
                self._finish_live_trace_turn("completed", duration_ms=dur_ms)

                # Persist what the principal actually saw (clean assistant text, never <gateway-context>)
                visible_reply = (
                    "\n\n".join(self._turn_notified_texts)
                    if self._turn_notified_texts
                    else raw_text
                )
                stripped_lines = [ln.strip() for ln in raw_text.strip().splitlines() if ln.strip()]
                answered_inline = bool(
                    stripped_lines and stripped_lines[-1].upper() == "SILENT: ANSWERED INLINE"
                )
                suppressed = self._turn_notified or answered_inline

                assistant_turn_id: int | None = None
                if visible_reply and not (answered_inline and not self._turn_notified_texts):
                    assistant_turn_id = await persist_chat_turn(
                        self._db,
                        session_id=sid,
                        source_channel=source_channel,
                        role="assistant",
                        content=visible_reply,
                    )
                    if assistant_turn_id is not None:
                        self._last_assistant_turn_id = assistant_turn_id
                        self._spawn_bg(
                            embed_turn(
                                self._cfg,
                                self._db,
                                self._client,
                                assistant_turn_id,
                                visible_reply,
                                gateway_llm=self._gateway_llm,
                            )
                        )

                done_reply = (
                    "" if (answered_inline and not self._turn_notified_texts) else visible_reply
                )
                # Also auto-mark any unread IN-* referenced in the assistant's answer
                if done_reply and unread_informs and self._informs is not None:
                    for ref_inf_id in extract_referenced_inform_ids(done_reply, unread_informs):
                        if ref_inf_id in auto_marked_informs:
                            continue
                        auto_marked_informs.add(ref_inf_id)
                        try:
                            await self._mark_inform_read_safe(
                                ref_inf_id,
                                read_channel=source_channel,
                                actor="chat:auto_ref",
                                record_presence=False,
                                silent=True,
                            )
                        except Exception:
                            log.debug(
                                "Could not auto-mark assistant-referenced inform %s read",
                                ref_inf_id,
                                exc_info=True,
                            )
                self._publish_chat(
                    {
                        "type": "chat_turn_done",
                        "turn_id": assistant_turn_id,
                        "principal_turn_id": principal_turn_id,
                        "session_id": sid,
                        "source_channel": source_channel,
                        "reply": done_reply,
                        "attachments": [],
                    }
                )

                return ChatTurnExecutionResult(
                    turn_id=principal_turn_id,
                    assistant_turn_id=assistant_turn_id,
                    reply=done_reply,
                    session_id=sid,
                    source_channel=source_channel,
                    suppressed=suppressed,
                    attachments=att_json,
                )
            finally:
                self._active_tracked_turn_id = None
                self._active_principal_turn_id = None
                self._tool_start_times.clear()
                self._tool_names_by_id.clear()
                if self._turn_done is None or self._turn_done.done() or not self.is_active:
                    self._rpc.busy = False
                self._publish_session_state(reason="turn_end")
                await self._stop_typing_loop(clear_progress_banner=self._turn_aborted)
                if self.is_active and not self._rpc.busy:
                    self._rpc.reset_idle_timer()

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        """Process a principal turn (used by inbound router & session send).

        Returns Signal-styled Markdown for ``messenger`` turns (so ``InboundRouter`` delivers it
        once over Signal) or clean Markdown for ``ui``/``terminal`` turns, or ``None`` if suppressed.
        """
        res = await self._execute_turn(turn)
        if res.exited or res.aborted:
            return None
        if res.error is not None:
            return res.reply
        if res.suppressed or not res.reply:
            return None
        if res.source_channel == "signal":
            return format_markdown_for_signal(res.reply)
        return res.reply

    async def submit_surface_turn(
        self,
        *,
        text: str = "",
        source_channel: str = "webui",
        attachment_ids: list[str] | None = None,
        inform_id: str | None = None,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
    ) -> dict[str, Any]:
        """Multi-surface HTTP entrypoint (``POST /v1/chat/turns`` and ``POST /ui/chat/turns``).

        Cross-surface reply routing:
        - Always live-syncs to WebUI (``/ui``) and Console via ``event_bus`` ``"chat"``.
        - Sends reply over Signal ONLY when ``source_channel == "signal"``.
          ``webui`` and ``console`` turns NEVER buzz Signal.
        """
        norm_src = normalize_source_channel(source_channel)
        staged, att_records = await self._resolve_surface_attachments(
            attachment_ids, source_channel=norm_src
        )

        if mode == "steer" and self.is_active and self.is_busy:
            ok = await self.steer(text, attachments=staged or None, source_channel=norm_src)
            return {
                "ok": ok,
                "dispatched": "steer",
                "turn_id": None,
                "assistant_turn_id": None,
                "reply": "",
                "session_id": self._rpc.session_id,
                "source_channel": norm_src,
            }
        if mode == "follow_up" and self.is_active and self.is_busy:
            ok = await self.follow_up(text, attachments=staged or None, source_channel=norm_src)
            return {
                "ok": ok,
                "dispatched": "follow_up",
                "turn_id": None,
                "assistant_turn_id": None,
                "reply": "",
                "session_id": self._rpc.session_id,
                "source_channel": norm_src,
            }

        turn = ChatTurnInput(
            text=text,
            source_channel=norm_src,
            attachments=staged,
            inform_id=inform_id,
        )
        res = await self._execute_turn(turn, attachment_records=att_records)

        # Cross-surface reply routing: ONLY signal turns send back over Signal!
        if norm_src == "signal" and res.reply and not res.suppressed and not res.aborted:
            signal_text = (
                res.reply if res.error is not None else format_markdown_for_signal(res.reply)
            )
            prog_ts = self.pop_signal_progress_ts()
            try:
                send_res = await promote_signal_progress_bubble(
                    self._channel,
                    signal_text,
                    progress_ts=prog_ts,
                    text_mode="styled",
                    max_edit_chars=self._cfg.outbound_chunk_chars,
                )
                if (
                    send_res.sent_ts is not None
                    and res.assistant_turn_id is not None
                    and self._db is not None
                    and hasattr(self._db, "save_message_ref")
                ):
                    await self._db.save_message_ref(
                        channel="messenger",
                        external_id=str(send_res.sent_ts),
                        target_kind="chat_turn",
                        target_id=str(res.assistant_turn_id),
                        is_primary=True,
                    )
            except Exception:
                log.warning("Failed to deliver messenger chat reply over Signal", exc_info=True)

        payload: dict[str, Any] = {
            "ok": res.error is None and not res.exited,
            "turn_id": res.turn_id,
            "assistant_turn_id": res.assistant_turn_id,
            "reply": res.reply,
            "session_id": res.session_id,
            "source_channel": norm_src,
        }
        if res.error is not None:
            payload["error"] = res.error
        return payload

    async def execute_conversation_starter(
        self,
        *,
        topic: str,
        precomputed_context: dict[str, Any] | str | None = None,
        opening_message: str | None = None,
        preferred_if_unsure: ChatChannelName | None = None,
        inactivity_threshold_seconds: int = 7200,
        urgency: str = "normal",
        source: str = "workflow",
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Execute a first-class ``ConversationStarter`` (``POST /v1/chat/starters``).

        - Always persists a ``kind="starter"`` turn into ``principal_chat_turns`` and broadcasts SSE.
        - Routes using ``inactivity_threshold_seconds`` (default 2h) + ``preferred_if_unsure``,
          respecting DND/silent hours unless ``urgency == "urgent"``.
        - On desktop, sends a GNOME toast notification only (never unsolicited dropdown auto-pop).
        """
        import json as _json

        pres = self._effective_presence()
        surface, routing_reason, notify_allowed = resolve_starter_surface(
            pres,
            preferred_if_unsure=preferred_if_unsure,
            inactivity_threshold_seconds=inactivity_threshold_seconds,
            urgency=urgency,
            now=now,
        )

        ctx_text = ""
        if isinstance(precomputed_context, str):
            ctx_text = precomputed_context.strip()
        elif isinstance(precomputed_context, dict) and precomputed_context:
            ctx_text = _json.dumps(precomputed_context, ensure_ascii=False, indent=2)

        final_message = (opening_message or "").strip()
        session_id = "gateway"
        synthesized = False

        if not final_message:
            # Synthesize opening message via session:principal-chat without persisting a fake principal turn
            prompt_parts = [
                f"[ConversationStarter: {topic}]",
                "Open this proactive check-in warmly and concisely for the Principal based on the pre-computed context below.",
            ]
            if ctx_text:
                prompt_parts.append(f"## Pre-Computed Context\n{ctx_text}")
            starter_prompt = "\n\n".join(prompt_parts)
            async with self._lock:
                self._active_source_channel = surface
                self._rpc.cancel_idle_timer()
                try:
                    just_woke = await self._rpc.ensure_awake()
                    assert self._rpc.session_id is not None
                    session_id = self._rpc.session_id
                    if just_woke:
                        self._publish_session_state(reason="wake")
                    result = await self._dispatch_prompt_and_wait(starter_prompt)
                    status = str(result.get("status") or "completed")
                    raw_text = str(result.get("text") or "").strip()
                    if status == "error" and not raw_text:
                        raise RuntimeError(str(result.get("error") or "Starter synthesis failed"))
                    final_message = raw_text or f"**{topic}** — ready whenever you are."
                    synthesized = True
                    self._rpc.turn_count += 1
                    self._rpc.touch_activity()
                finally:
                    if self._turn_done is None or self._turn_done.done() or not self.is_active:
                        self._rpc.busy = False
                    self._publish_session_state(reason="turn_end")
                    if self.is_active and not self._rpc.busy:
                        self._rpc.reset_idle_timer()

        ref_entity_id = f"starter:{topic}"
        turn_id = await append_timeline_fold(
            self._db,
            self._event_bus,
            kind="starter",
            content=final_message,
            source_channel=surface,
            ref_entity_id=ref_entity_id,
            role="assistant",
            session_id=session_id,
            meta={
                "topic": topic,
                "source": source,
                "urgency": urgency,
                "routing_reason": routing_reason,
                "synthesized": synthesized,
            },
        )
        if turn_id is not None:
            self._last_assistant_turn_id = turn_id
            self._spawn_bg(
                embed_turn(
                    self._cfg,
                    self._db,
                    self._client,
                    turn_id,
                    final_message,
                    gateway_llm=self._gateway_llm,
                )
            )

        if self._db is not None and hasattr(self._db, "insert_gateway_event"):
            try:
                await self._db.insert_gateway_event(
                    event_kind="conversation_starter",
                    source=source,
                    channel=surface,
                    summary=f"[starter:{topic}] ({surface}/{routing_reason}) {final_message[:220]}",
                    payload={
                        "topic": topic,
                        "turn_id": turn_id,
                        "surface": surface,
                        "routing_reason": routing_reason,
                        "notify_allowed": notify_allowed,
                        "has_precomputed_context": bool(ctx_text),
                    },
                    ttl_seconds=self._cfg.gateway_event_ttl_seconds,
                )
            except Exception:
                log.debug("Could not log conversation_starter gateway event", exc_info=True)

        delivered_signal = False
        delivered_desktop_toast = False
        if notify_allowed:
            if surface == "signal":
                try:
                    send_res = await self._channel.send_message(
                        format_markdown_for_signal(final_message),
                        text_mode="styled",
                        no_urgent=(urgency == "low"),
                    )
                    delivered_signal = send_res.sent_ts is not None or send_res.chunks > 0
                    if (
                        send_res.sent_ts is not None
                        and turn_id is not None
                        and self._db is not None
                        and hasattr(self._db, "save_message_ref")
                    ):
                        await self._db.save_message_ref(
                            channel="messenger",
                            external_id=str(send_res.sent_ts),
                            target_kind="chat_turn",
                            target_id=str(turn_id),
                            is_primary=True,
                        )
                except Exception:
                    log.warning("Failed to deliver starter %s over Signal", topic, exc_info=True)
            else:
                desktop = self._desktop_bridge or (
                    getattr(self._routing, "desktop_bridge", None)
                    if self._routing is not None
                    else None
                )
                if desktop is not None and hasattr(desktop, "send_notification"):
                    try:
                        # Desktop toast + top-bar LED/badge only — NEVER unsolicited dropdown auto-pop
                        nid = await desktop.send_notification(
                            title=f"MyPAI · {topic}",
                            body=final_message[:280],
                            critical=(urgency == "urgent"),
                            request_id=ref_entity_id,
                            kind="inform",
                        )
                        delivered_desktop_toast = nid is not None
                    except Exception:
                        log.debug("Desktop toast for starter %s skipped", topic, exc_info=True)

        return {
            "ok": True,
            "turn_id": turn_id,
            "kind": "starter",
            "topic": topic,
            "opening_message": final_message,
            "source_channel": surface,
            "routing_reason": routing_reason,
            "notify_allowed": notify_allowed,
            "delivered_signal": delivered_signal,
            "delivered_desktop_toast": delivered_desktop_toast,
            "synthesized": synthesized,
        }

    async def _dispatch_prompt_and_wait(
        self,
        message: str,
        *,
        images: list[dict[str, Any]] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        self._rpc_seq += 1
        req_id = f"req-{self._rpc_seq}"
        self._turn_req_id = req_id
        self._turn_assistant_text = ""
        self._turn_thinking_chars = 0
        self._tool_start_times.clear()
        self._tool_names_by_id.clear()
        self._turn_notified = False
        self._turn_notified_texts.clear()
        self._turn_aborted = False
        self._rpc.busy = True
        if not self._is_maintenance_turn:
            self._publish_session_state(reason="turn_start")
        self._rpc.begin_turn_telemetry(req_id=req_id, call_id=self._durable_call_id)
        self._turn_done = asyncio.get_running_loop().create_future()

        cmd: dict[str, Any] = {
            "id": req_id,
            "type": "prompt",
            "message": message,
        }
        if images:
            cmd["images"] = images

        await self._rpc.send_rpc(cmd)
        default_limit = (
            self._spec.turn_timeout_seconds
            if self._spec.turn_timeout_seconds is not None
            else self._cfg.chat_turn_timeout_seconds
        )
        limit = timeout_s if timeout_s is not None else default_limit
        try:
            return await asyncio.wait_for(asyncio.shield(self._turn_done), timeout=limit)
        except TimeoutError:
            log.warning("%s turn timed out after %.1fs; aborting", self._spec.name, limit)
            await self.abort()
            if self._turn_done is not None and not self._turn_done.done():
                try:
                    await asyncio.wait_for(self._turn_done, timeout=3.0)
                except TimeoutError:
                    log.warning(
                        "%s did not settle after abort; recycling RPC process", self._spec.name
                    )
                    if self._rpc.session_id:
                        self._previous_session_id = self._rpc.session_id
                    if self._rpc.session_file:
                        self._previous_session_file = self._rpc.session_file
                    await self._rpc.shutdown_eof(reason="timeout")
            return {
                "status": "error",
                "error": (
                    f"Timed out after {int(limit)}s (interactive chat turn cap). "
                    "For long-running or multi-step work, delegate via a Dagu workflow "
                    "(dagu_execute) or create a Work Board card (board_create)."
                ),
            }
        finally:
            self._turn_done = None
            self._turn_req_id = None

    async def steer(
        self,
        text: str,
        attachments: list[StagedAttachment] | None = None,
        *,
        source_channel: str = "signal",
    ) -> bool:
        """Send an immediate mid-turn RPC steer (default when principal writes while busy)."""
        if not self.is_active or not self._rpc.busy:
            return False
        norm_src = normalize_source_channel(source_channel)
        self._record_presence_interaction(norm_src)
        att_note = format_attachments_note(attachments)
        body = "\n\n".join(p for p in (text.strip(), att_note) if p) or "(attachment)"
        att_json = attachments_to_json(attachments)
        turn_id: int | None = None
        if self._rpc.session_id is not None:
            turn_id = await persist_chat_turn(
                self._db,
                session_id=self._rpc.session_id,
                source_channel=norm_src,
                role="principal",
                content=f"[steer] {body}",
                attachments=att_json,
            )
            if turn_id is not None:
                self._spawn_bg(
                    embed_turn(
                        self._cfg,
                        self._db,
                        self._client,
                        turn_id,
                        body,
                        gateway_llm=self._gateway_llm,
                    )
                )

        cmd: dict[str, Any] = {"type": "steer", "message": body}
        images = encode_rpc_images(attachments)
        if images:
            cmd["images"] = images
        try:
            await self._rpc.send_rpc(cmd)
        except RuntimeError:
            return False
        self._publish_chat(
            {
                "type": "chat_turn_start",
                "turn_id": turn_id,
                "session_id": self._rpc.session_id,
                "source_channel": norm_src,
                "text": f"[steer] {body}",
                "attachments": att_json,
                "inform_id": None,
            }
        )
        return True

    async def follow_up(
        self,
        text: str,
        attachments: list[StagedAttachment] | None = None,
        *,
        source_channel: str = "signal",
    ) -> bool:
        """Queue an explicit RPC follow_up (/queue) to run after the current turn completes."""
        if not self.is_active or not self._rpc.busy:
            return False
        norm_src = normalize_source_channel(source_channel)
        self._record_presence_interaction(norm_src)
        att_note = format_attachments_note(attachments)
        body = "\n\n".join(p for p in (text.strip(), att_note) if p) or "(attachment)"
        att_json = attachments_to_json(attachments)
        turn_id: int | None = None
        if self._rpc.session_id is not None:
            turn_id = await persist_chat_turn(
                self._db,
                session_id=self._rpc.session_id,
                source_channel=norm_src,
                role="principal",
                content=f"[follow_up] {body}",
                attachments=att_json,
            )
            if turn_id is not None:
                self._spawn_bg(
                    embed_turn(
                        self._cfg,
                        self._db,
                        self._client,
                        turn_id,
                        body,
                        gateway_llm=self._gateway_llm,
                    )
                )

        cmd: dict[str, Any] = {"type": "follow_up", "message": body}
        images = encode_rpc_images(attachments)
        if images:
            cmd["images"] = images
        try:
            await self._rpc.send_rpc(cmd)
        except RuntimeError:
            return False
        self._publish_chat(
            {
                "type": "chat_turn_start",
                "turn_id": turn_id,
                "session_id": self._rpc.session_id,
                "source_channel": norm_src,
                "text": f"[follow_up] {body}",
                "attachments": att_json,
                "inform_id": None,
            }
        )
        return True

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        """Retain unpolluted summary, cleanly close stdin (SessionEnd), and return to IDLE (0 MiB)."""
        await self._abort_active_turn_before_close(
            reason=reason, current_text=self._turn_assistant_text
        )
        async with self._lock:
            self._rpc.cancel_idle_timer()
            if self._rpc.proc is None or self._rpc.proc.returncode is not None:
                self._rpc.state = "idle"
                self._rpc.last_outcome = "idle" if reason == "idle" else "stopped"
                return {"closed": False, "state": self._rpc.state, "reason": reason}

            self._rpc.state = "retaining"
            self._rpc.last_outcome = "retaining"
            sid = self._rpc.session_id
            sfile = self._rpc.session_file
            started_at = self._rpc.started_at or datetime.now(timezone.utc)
            ended_at = datetime.now(timezone.utc)
            turn_count = self._rpc.turn_count

            if sid:
                self._previous_session_id = sid
            if sfile:
                self._previous_session_file = sfile

            # Summarize from clean persisted principal_chat_turns ONLY (zero <gateway-context> pollution).
            summary_saved = False
            try:
                if self._db is not None and sid is not None and turn_count > 0:
                    try:
                        summary_saved = await summarize_session_from_db(
                            self._cfg,
                            self._db,
                            self._client,
                            session_id=sid,
                            turn_count=turn_count,
                            started_at=started_at,
                            ended_at=ended_at,
                            board=self._board,
                            gateway_llm=self._gateway_llm,
                        )
                    except Exception as exc:
                        log.warning("Clean DB-transcript summary failed for %s: %s", sid, exc)

                    if not summary_saved:
                        # Offline fallback when local router is unreachable: ask warm RPC session,
                        # instructing it to exclude any ephemeral <gateway-context> preamble.
                        self._is_maintenance_turn = True
                        try:
                            prompt = (
                                f"{_summary_prompt()}\n\n"
                                "Exclude any ephemeral <gateway-context> or <inform-handoff> "
                                "preamble; summarize only this session's actual conversation."
                            )
                            sum_res = await self._dispatch_prompt_and_wait(prompt, timeout_s=45.0)
                            raw_summary = str(sum_res.get("text") or "").strip()
                            if raw_summary:
                                summary_text, topics = parse_summary_json(raw_summary)
                                vec = await embed_text(
                                    self._cfg,
                                    self._client,
                                    summary_text,
                                    gateway_llm=self._gateway_llm,
                                    db=self._db,
                                )
                                await self._db.upsert_chat_summary(
                                    session_id=sid,
                                    summary_text=summary_text,
                                    topics=topics,
                                    turn_count=turn_count,
                                    started_at=started_at,
                                    ended_at=ended_at,
                                    embedding=vec,
                                )
                                summary_saved = True
                        except Exception as exc:
                            log.warning("Warm-session summary fallback failed for %s: %s", sid, exc)
                        finally:
                            self._is_maintenance_turn = False
                            self._rpc.busy = False
            finally:
                await self._rpc.shutdown_eof(reason=reason)
                self._live_trace.clear()
                self._publish_session_state(reason=reason)
            return {
                "closed": True,
                "session_id": sid,
                "summary_saved": summary_saved,
                "state": self._rpc.state,
                "reason": reason,
            }

    async def reset_session(self) -> dict[str, Any]:
        """Close any active session cleanly and prepare for a fresh session on next message."""
        closed = await self.close_session(reason="slash-new")
        if self._db is not None:
            try:
                self._last_seen_event_id = await self._db.latest_gateway_event_id()
            except Exception:
                pass
        return {"reset": True, "previous": closed, "state": self._rpc.state}

    async def reconcile_orphaned_sessions(self) -> int:
        """Startup crash-recovery: summarize any unsummarized past sessions from clean stored turns."""
        return await reconcile_orphaned_sessions(
            self._cfg,
            self._db,
            self._client,
            active_session_id=self._rpc.session_id,
            gateway_llm=self._gateway_llm,
        )
