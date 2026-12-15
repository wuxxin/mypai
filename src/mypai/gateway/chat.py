"""Phase 4 on-demand LifeOS RPC chat controller (principal-chat) and hybrid RRF recall."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

import httpx

from mypai.defaults import DEFAULT_HTTP_TIMEOUT_SECONDS, default_prompts_dir
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.form_bridge import (
    build_form_data,
    build_ui_cancel_response,
    build_ui_data_response,
    parse_omp_form_html,
)
from mypai.gateway.formatting import format_markdown_for_signal
from mypai.gateway.media import StagedAttachment
from mypai.rpc.process import (
    RPC_UNHANDLED_DIALOG_METHODS,
    OmpRpcProcess,
    extract_assistant_text,
    is_rpc_approval_select,
    pick_approval_select_option,
)

if TYPE_CHECKING:
    from mypai.gateway.routing import PrincipalRoutingEngine

log = logging.getLogger(__name__)

MAX_INLINE_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MiB cap for base64 RPC frames


def _load_prompt_asset(filename: str) -> str:
    """Load a canonical prompt file from ~/.omp/agent/prompts/ (fail closed if missing or empty)."""
    path = default_prompts_dir() / filename
    if not path.is_file():
        raise FileNotFoundError(
            f"Canonical prompt asset not found: {path} "
            "(deploy via `sandbox-ctl install mypai --new-config-from .` or set MYPAI_PROMPTS_DIR)"
        )
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Canonical prompt asset is empty: {path}")
    return text


def _summary_prompt() -> str:
    return _load_prompt_asset("session-summary.md")


def _parse_summary_json(raw: str) -> tuple[str, list[str]]:
    """Parse JSON summary output with graceful plain-text fallback."""
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if len(lines) >= 2:
            cleaned = "\n".join(lines[1:-1] if lines[-1].strip().startswith("```") else lines[1:])
            cleaned = cleaned.strip()
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and isinstance(parsed.get("summary"), str):
            summary = parsed["summary"].strip()
            raw_topics = parsed.get("topics")
            topics = (
                [str(t).strip() for t in raw_topics if str(t).strip()][:12]
                if isinstance(raw_topics, list)
                else []
            )
            if summary:
                return summary, topics
    except json.JSONDecodeError:
        pass
    return raw.strip() or "(empty session)", []


def _encode_rpc_images(attachments: list[StagedAttachment] | None) -> list[dict[str, Any]]:
    """Convert staged image/* attachments into omp RPC ImageContent objects."""
    if not attachments:
        return []
    images: list[dict[str, Any]] = []
    for att in attachments:
        if not att.mime_type.lower().startswith("image/"):
            continue
        if not att.file_path.is_file():
            continue
        try:
            raw = att.file_path.read_bytes()
        except OSError:
            continue
        if len(raw) > MAX_INLINE_IMAGE_BYTES:
            log.info(
                "Skipping inline base64 for oversized image %s (%d bytes)", att.file_path, len(raw)
            )
            continue
        images.append(
            {
                "type": "image",
                "data": base64.b64encode(raw).decode("ascii"),
                "mimeType": att.mime_type.split(";")[0].strip(),
            }
        )
    return images


def _format_attachments_note(attachments: list[StagedAttachment] | None) -> str:
    if not attachments:
        return ""
    lines = ["[Staged attachments]"]
    for att in attachments:
        lines.append(f"- {att.file_path} ({att.mime_type}, {att.size_bytes} bytes)")
    return "\n".join(lines)


def _attachments_to_json(attachments: list[StagedAttachment] | None) -> list[dict[str, Any]]:
    if not attachments:
        return []
    return [
        {
            "file_path": str(att.file_path),
            "mime_type": att.mime_type,
            "size_bytes": att.size_bytes,
            "envelope_ts": att.envelope_ts,
        }
        for att in attachments
    ]


class LifeOSChatController:
    """On-demand LifeOS (`bin/lifeos --rpc`) chat controller with Postgres RRF recall."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        channel: ChannelAdapter,
        *,
        session_config: NamedSessionConfig,
        http_client: httpx.AsyncClient | None = None,
        lifeos_cmd_override: list[str] | None = None,
    ) -> None:
        self._cfg = config
        self._spec = session_config
        self._db = db
        self._channel = channel
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
        self._lock = asyncio.Lock()

        default_preamble = (
            _load_prompt_asset("principal-chat.md")
            if session_config.preamble is None and session_config.preamble_file is None
            else ""
        )
        self._rpc = OmpRpcProcess(
            session_config,
            default_preamble=default_preamble,
            cmd_override=lifeos_cmd_override,
            on_frame=self._handle_rpc_frame,
            on_unexpected_exit=self._on_unexpected_exit,
            on_idle=lambda: self.close_session(reason="idle"),
        )

        self._last_seen_event_id: int = 0
        self._last_inbound_envelope_ts: int | None = None
        self._deferred_consumer: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None
        self._routing: PrincipalRoutingEngine | None = None
        self._active_ui_tasks: dict[str, asyncio.Task[None]] = {}
        self._typing_task: asyncio.Task[None] | None = None
        self._typing_active: bool = False
        self._typing_sent: bool = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        self._rpc_seq: int = 0
        self._turn_done: asyncio.Future[dict[str, Any]] | None = None
        self._turn_req_id: str | None = None
        self._turn_assistant_text: str = ""
        self._turn_notified: bool = False
        self._turn_notified_texts: list[str] = []
        self._turn_aborted: bool = False

    @property
    def name(self) -> str:
        return self._spec.name

    @property
    def session_config(self) -> NamedSessionConfig:
        return self._spec

    @property
    def state(self) -> str:
        return self._rpc.state

    @property
    def is_active(self) -> bool:
        return self._rpc.is_active

    @property
    def is_busy(self) -> bool:
        return self._rpc.busy

    @property
    def last_inbound_envelope_ts(self) -> int | None:
        return self._last_inbound_envelope_ts

    @property
    def _proc(self) -> asyncio.subprocess.Process | None:
        return self._rpc.proc

    def status(self) -> dict[str, Any]:
        return self._rpc.status()

    def telemetry(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._rpc.telemetry_snapshot(limit=limit)

    def record_restart(self) -> None:
        self._rpc.record_restart()

    def set_deferred_consumer(
        self, consumer: Callable[[], Awaitable[list[dict[str, Any]]]] | None
    ) -> None:
        """Attach Track 2 deferred notification digest consumer injected on next chat turn."""
        self._deferred_consumer = consumer

    def set_routing_engine(self, routing: PrincipalRoutingEngine | None) -> None:
        """Attach Track 2 PrincipalRoutingEngine for omp formDialog RPC UI requests."""
        self._routing = routing

    def _cancel_typing_keepalive(self) -> None:
        """Stop periodic typing refreshes after a reply has already been sent."""
        if self._typing_task is not None and not self._typing_task.done():
            self._typing_task.cancel()
        self._typing_task = None

    def note_outbound_reply(self, text: str, *, source: str = "principal-mcp") -> bool:
        """Record that THIS chat session delivered a reply via principal_notify / principal_ask_question."""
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

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.warning("%s background task failed: %s", self._spec.name, exc)

        task.add_done_callback(_done)

    async def start(self) -> None:
        """Startup hook: recover any orphaned unsummarized sessions and prune expired events."""
        if self._db is not None:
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
        for ui_task in list(self._active_ui_tasks.values()):
            ui_task.cancel()
        if self._active_ui_tasks:
            await asyncio.gather(*self._active_ui_tasks.values(), return_exceptions=True)
        self._active_ui_tasks.clear()
        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)
        self._bg_tasks.clear()
        if self._owns_client:
            await self._client.aclose()

    async def ensure_running(self) -> dict[str, Any]:
        """Wake the session if idle (used by start: always supervisor and POST /v1/sessions/{name}/start)."""
        async with self._lock:
            woke = await self._rpc.ensure_awake()
            if woke:
                self._rpc.reset_idle_timer()
            return self.status()

    async def send_message(
        self,
        message: str,
        *,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
    ) -> dict[str, Any]:
        """Uniform /v1/sessions/{name}/send entrypoint for chat sessions."""
        if mode == "steer" and self.is_busy:
            ok = await self.steer(message)
            return {"name": self.name, "dispatched": "steer", "status": "running" if ok else "idle"}
        if mode == "follow_up" and self.is_busy:
            ok = await self.follow_up(message)
            return {
                "name": self.name,
                "dispatched": "follow_up",
                "status": "running" if ok else "idle",
            }
        turn = ChatTurnInput(channel="api", text=message)
        if not wait_reply:
            self._spawn_bg(self.handle_turn(turn))
            return {"name": self.name, "dispatched": "prompt", "status": "running"}
        reply = await asyncio.wait_for(self.handle_turn(turn), timeout=timeout_s)
        return {
            "name": self.name,
            "dispatched": "prompt",
            "status": "completed",
            "text": reply or "",
        }

    async def _embed_text(self, text: str) -> list[float] | None:
        clean = text.strip()
        if not clean:
            return None
        url = f"{self._cfg.router_base_url.rstrip('/')}/embeddings"
        try:
            resp = await self._client.post(
                url,
                json={"model": self._cfg.chat_embedding_model, "input": clean[:8000]},
                timeout=10.0,
            )
            resp.raise_for_status()
            payload = resp.json()
            data = payload.get("data")
            if isinstance(data, list) and data and isinstance(data[0], dict):
                vec = data[0].get("embedding")
                if isinstance(vec, list) and vec:
                    return [float(x) for x in vec]
        except Exception as exc:
            log.debug("Embedding call unavailable (%s); falling back to pgroonga-only", exc)
        return None

    async def _embed_turn_bg(self, turn_id: int, text: str) -> None:
        if self._db is None:
            return
        vec = await self._embed_text(text)
        if vec is not None:
            try:
                await self._db.update_chat_turn_embedding(turn_id, vec)
            except Exception:
                log.debug("Failed to persist turn embedding for id=%d", turn_id, exc_info=True)

    async def _build_wake_context(self, turn: ChatTurnInput) -> str:
        """Assemble hybrid RRF summaries + recent turns + gateway activity + quoted seed on wake."""
        sections: list[str] = []

        if self._db is not None:
            query_text = turn.text.strip()
            query_vec = await self._embed_text(query_text) if query_text else None
            try:
                recalled = await self._db.hybrid_rrf_recall(
                    query_text=query_text,
                    query_embedding=query_vec,
                    summary_limit=self._cfg.chat_recall_summary_limit,
                    turn_limit=self._cfg.chat_recall_turn_limit,
                )
            except Exception as exc:
                log.warning("Hybrid RRF recall failed: %s", exc)
                recalled = {"summaries": [], "turns": []}

            summaries = recalled.get("summaries") or []
            if summaries:
                lines = ["[Recalled past Signal session summaries]"]
                for s in summaries:
                    topics = ", ".join(s.get("topics") or [])
                    tag = f" ({topics})" if topics else ""
                    lines.append(f"- Session {s['session_id']}{tag}:\n{s['summary_text']}")
                sections.append("\n".join(lines))

            old_turns = recalled.get("turns") or []
            if old_turns:
                lines = ["[Recalled relevant earlier turns]"]
                for t in old_turns:
                    lines.append(f"- {t['role']}: {str(t['content'])[:400]}")
                sections.append("\n".join(lines))

            try:
                recent = await self._db.fetch_recent_chat_turns(
                    limit=self._cfg.chat_recent_turn_limit
                )
            except Exception:
                recent = []
            if recent:
                lines = ["[Recent Signal conversation turns]"]
                for t in recent:
                    lines.append(f"- {t['role']}: {str(t['content'])[:500]}")
                sections.append("\n".join(lines))

            gw_block = await self._fetch_unseen_gateway_activity()
            if gw_block:
                sections.append(gw_block)

        if turn.seed:
            seed = turn.seed
            ctx_json = json.dumps(seed.get("context_ref") or {}, ensure_ascii=False)
            sections.append(
                "[Replying to proactive conversation opener]\n"
                f"Topic: {seed.get('topic', '')}\n"
                f"Opener: {seed.get('message', '')}\n"
                f"Context: {ctx_json}"
            )

        if turn.approval_context:
            ap = turn.approval_context
            sections.append(
                "[Question about pending approval — remains pending until explicitly resolved]\n"
                f"ID: {ap.get('id')} | Risk: {ap.get('risk')} | Title: {ap.get('title')}\n"
                f"Summary: {ap.get('summary', '')}"
            )

        return "\n\n".join(sections)

    async def _fetch_unseen_gateway_activity(self) -> str:
        """Fetch operational gateway events & undelivered deferred notifications since last turn."""
        sections: list[str] = []
        if self._db is not None:
            try:
                events = await self._db.fetch_gateway_events_since(self._last_seen_event_id)
            except Exception:
                events = []
            if events:
                self._last_seen_event_id = max(
                    self._last_seen_event_id, max(int(e["id"]) for e in events)
                )
                lines = ["[Gateway activity since last message]"]
                for ev in events:
                    lines.append(f"- {ev['summary']}")
                sections.append("\n".join(lines))

        if self._deferred_consumer is not None:
            try:
                deferred = await self._deferred_consumer()
            except Exception:
                deferred = []
            if deferred:
                lines = ["[Deferred notifications while away/silent]"]
                for item in deferred:
                    title = f"{item['title']}: " if item.get("title") else ""
                    lines.append(
                        f"- [{item.get('source', 'api')}] {title}{str(item.get('body', ''))[:240]}"
                    )
                sections.append("\n".join(lines))

        return "\n\n".join(sections)

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        for ui_task in list(self._active_ui_tasks.values()):
            ui_task.cancel()
        self._active_ui_tasks.clear()
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(
                {
                    "status": "exited",
                    "text": self._turn_assistant_text,
                    "returncode": rc,
                }
            )
        if prev_state != "retaining":
            self._spawn_bg(self._notify_crash())

    async def _notify_crash(self) -> None:
        try:
            await self._channel.send_message(
                "⚠️ **LifeOS session restarted** — send your next message to continue with full memory.",
                text_mode="styled",
            )
        except Exception:
            log.debug("Failed to send crash notice", exc_info=True)

    def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
        ftype = frame.get("type")
        if ftype == "extension_ui_request":
            self._dispatch_extension_ui_request(frame)
            return

        if ftype == "tool_execution_end":
            tool_name = str(frame.get("toolName") or "")
            is_principal_reply_tool = tool_name in (
                "principal_notify",
                "principal_ask_question",
            ) or tool_name.endswith(("_principal_notify", "_principal_ask_question"))
            if is_principal_reply_tool and not frame.get("isError"):
                self._turn_notified = True
                self._cancel_typing_keepalive()
            return

        if ftype == "message_end":
            msg = frame.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = extract_assistant_text(msg.get("content"))
                if text:
                    self._turn_assistant_text = text
            return

        if ftype == "prompt_result":
            req_id = frame.get("id")
            if self._turn_req_id and req_id and req_id != self._turn_req_id:
                return
            status = str(frame.get("status") or "completed")
            raw_err = frame.get("error")
            err = str(raw_err.get("message") or raw_err) if isinstance(raw_err, dict) else raw_err
            if self._turn_done is not None and not self._turn_done.done():
                self._turn_done.set_result(
                    {
                        "status": status,
                        "text": self._turn_assistant_text,
                        "error": err,
                    }
                )
            return

        if ftype == "agent_end":
            # In omp 19.4.3, non-terminal pauses set isTerminal=false; wait for terminal end.
            if frame.get("isTerminal") is False:
                return
            if self._turn_done is not None and not self._turn_done.done():
                self._turn_done.set_result(
                    {
                        "status": "aborted" if self._turn_aborted else "completed",
                        "text": self._turn_assistant_text,
                    }
                )
            return

        if ftype == "response" and frame.get("success") is False:
            req_id = frame.get("id")
            if self._turn_req_id and req_id == self._turn_req_id:
                if self._turn_done is not None and not self._turn_done.done():
                    self._turn_done.set_result(
                        {
                            "status": "error",
                            "text": self._turn_assistant_text,
                            "error": frame.get("error") or "RPC error",
                        }
                    )

    def _dispatch_extension_ui_request(self, frame: dict[str, Any]) -> None:
        """Handle omp extension_ui_request frames asynchronously (never acquires self._lock)."""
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

    async def _handle_approval_select_ui_request(self, req_id: str, frame: dict[str, Any]) -> None:
        """Bridge an omp v19.5.1+ RPC `select` (`approval: true`) prompt through PrincipalRoutingEngine."""
        try:
            if self._routing is None:
                await self._send_ui_response_safe(build_ui_cancel_response(req_id))
                return

            self._cancel_typing_keepalive()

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

            raw_timeout = frame.get("timeout")
            if isinstance(raw_timeout, (int, float)) and raw_timeout > 0:
                ttl_seconds = max(5, int(round(float(raw_timeout) / 1000.0)))
            else:
                ttl_seconds = self._cfg.approval_default_ttl_seconds

            result = await self._routing.route_approval(
                source=self._spec.name,
                title=title[:200],
                summary=summary,
                risk="normal",
                mode="wait",
                ttl_seconds=ttl_seconds,
                idempotency_key=f"rpc-approval:{self._rpc.session_id or self._spec.name}:{req_id}",
                metadata={
                    "session": self._spec.name,
                    "session_id": self._rpc.session_id,
                    "rpc_ui_request_id": req_id,
                    "approver": self._spec.approver,
                },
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

    async def _handle_form_ui_request(self, req_id: str, frame: dict[str, Any]) -> None:
        """Bridge an omp `formDialog` HTML <form> to Track 2 PrincipalRoutingEngine (Desktop / Signal / PARKED)."""
        try:
            html = str(frame.get("html") or "")
            parsed = parse_omp_form_html(html)
            if self._routing is None or not parsed.fields:
                await self._send_ui_response_safe(build_ui_cancel_response(req_id))
                return

            self._cancel_typing_keepalive()

            raw_timeout = frame.get("timeout")
            if isinstance(raw_timeout, (int, float)) and raw_timeout > 0:
                ttl_seconds = max(5, int(round(float(raw_timeout) / 1000.0)))
            else:
                ttl_seconds = self._cfg.approval_default_ttl_seconds

            target = self._routing.presence.resolve_interactive_target(high_risk=False)
            desktop_ready = (
                target in ("desktop", "cc_both")
                and self._routing.desktop_bridge.is_socket_present()
            )

            answers: dict[str, Any] = {}
            if len(parsed.fields) == 1 or desktop_ready or target == "parked":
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
                        "parked_follow_up": True,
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
                desktop_answers = meta.get("desktop_answers")
                if isinstance(desktop_answers, dict) and desktop_answers:
                    answers.update(desktop_answers)
                elif is_single:
                    sel = res.get("selected_options") or []
                    if first.allow_multiple and len(first.options) > 1:
                        answers[first.name] = list(sel)
                    elif res.get("answer") is not None:
                        answers[first.name] = res["answer"]
                    elif sel:
                        answers[first.name] = sel[0]
            else:
                # Multi-field form on Signal: walk fields sequentially as native polls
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
                            "parked_follow_up": True,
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

    async def _start_typing_loop(self) -> None:
        await self._stop_typing_loop()
        self._typing_active = True
        self._typing_sent = False
        initial_delay = max(0.0, float(self._cfg.chat_typing_delay_seconds))

        async def _loop() -> None:
            if initial_delay > 0.0:
                await asyncio.sleep(initial_delay)
            while True:
                try:
                    await self._channel.send_typing(active=True)
                    self._typing_sent = True
                except Exception:
                    pass
                await asyncio.sleep(max(1.0, self._cfg.chat_typing_interval_seconds))

        self._typing_task = asyncio.create_task(_loop(), name=f"{self._spec.name}-typing")

    async def _stop_typing_loop(self) -> None:
        was_sent = self._typing_sent
        self._typing_active = False
        self._typing_sent = False
        if self._typing_task is not None:
            self._typing_task.cancel()
            try:
                await self._typing_task
            except asyncio.CancelledError:
                pass
            self._typing_task = None
        if was_sent:
            try:
                await self._channel.send_typing(active=False)
            except Exception:
                pass

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        """Process a coalesced principal turn, waking LifeOS on demand if IDLE."""
        async with self._lock:
            if turn.envelope_ts is not None:
                self._last_inbound_envelope_ts = turn.envelope_ts
            self._rpc.cancel_idle_timer()
            if turn.channel == "signal":
                await self._start_typing_loop()
            try:
                just_woke = await self._rpc.ensure_awake()
                assert self._rpc.session_id is not None

                prefix_blocks: list[str] = []
                if just_woke:
                    wake_ctx = await self._build_wake_context(turn)
                    if wake_ctx:
                        prefix_blocks.append(wake_ctx)
                else:
                    gw_activity = await self._fetch_unseen_gateway_activity()
                    if gw_activity:
                        prefix_blocks.append(gw_activity)
                    if turn.seed:
                        ctx_json = json.dumps(
                            turn.seed.get("context_ref") or {}, ensure_ascii=False
                        )
                        prefix_blocks.append(
                            f"[Replying to proactive opener: {turn.seed.get('topic', '')}]\n"
                            f"{turn.seed.get('message', '')}\nContext: {ctx_json}"
                        )
                    if turn.approval_context:
                        ap = turn.approval_context
                        prefix_blocks.append(
                            f"[Question about pending approval {ap.get('id')}: {ap.get('title')}]\n"
                            f"{ap.get('summary', '')}"
                        )

                att_note = _format_attachments_note(turn.attachments)
                user_parts = [p for p in (turn.text.strip(), att_note) if p]
                user_body = "\n\n".join(user_parts) or "(attachment)"
                full_prompt = (
                    "\n\n".join([*prefix_blocks, f"[Principal message]\n{user_body}"])
                    if prefix_blocks
                    else user_body
                )

                # Persist principal turn immediately (zero data loss on crash).
                # Note: do NOT advance _last_seen_turn_id here so role='system' events
                # inserted during this turn (e.g. poll votes) are still surfaced next turn.
                if self._db is not None:
                    turn_id = await self._db.insert_chat_turn(
                        session_id=self._rpc.session_id,
                        channel=turn.channel,
                        role="principal",
                        content=user_body,
                        attachments=_attachments_to_json(turn.attachments),
                    )
                    self._spawn_bg(self._embed_turn_bg(turn_id, user_body))

                images = _encode_rpc_images(turn.attachments)
                result = await self._dispatch_prompt_and_wait(full_prompt, images=images)

                status = str(result.get("status") or "completed")
                raw_text = str(result.get("text") or "").strip()

                if status == "exited":
                    return None

                self._rpc.turn_count += 1
                self._rpc.touch_activity()

                if status == "error":
                    raw_err = result.get("error") or "Unknown error"
                    err_msg = (
                        str(raw_err.get("message") or raw_err)
                        if isinstance(raw_err, dict)
                        else str(raw_err)
                    )
                    return f"⚠️ **LifeOS error** · {err_msg}"

                if status == "aborted" or self._turn_aborted:
                    self._rpc.last_outcome = "aborted"
                    return None

                # Persist what the principal actually saw
                visible_reply = (
                    "\n\n".join(self._turn_notified_texts)
                    if self._turn_notified_texts
                    else raw_text
                )
                if self._db is not None and visible_reply and self._rpc.session_id is not None:
                    asst_id = await self._db.insert_chat_turn(
                        session_id=self._rpc.session_id,
                        channel=turn.channel,
                        role="assistant",
                        content=visible_reply,
                    )
                    self._spawn_bg(self._embed_turn_bg(asst_id, visible_reply))

                if self._turn_notified:
                    # Agent explicitly delivered a structured/out-of-band reply via principal_notify
                    # or principal_ask_question; avoid duplicating it.
                    return None

                if raw_text:
                    # Explicit safety-net footer: if the assistant signals that it already
                    # answered inline via a tool (e.g. principal_notify / voice note), suppress.
                    stripped_lines = [
                        ln.strip() for ln in raw_text.strip().splitlines() if ln.strip()
                    ]
                    if stripped_lines and stripped_lines[-1].upper() == "SILENT: ANSWERED INLINE":
                        return None
                    return format_markdown_for_signal(raw_text)
                return None
            finally:
                self._rpc.busy = False
                await self._stop_typing_loop()
                if self.is_active:
                    self._rpc.reset_idle_timer()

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
        self._turn_notified = False
        self._turn_notified_texts.clear()
        self._turn_aborted = False
        self._rpc.busy = True
        self._rpc.begin_turn_telemetry(req_id=req_id)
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
                    await self._rpc.shutdown_eof(reason="timeout")
            return {"status": "error", "error": f"Timed out after {int(limit)}s"}
        finally:
            self._turn_done = None
            self._turn_req_id = None

    async def steer(self, text: str, attachments: list[StagedAttachment] | None = None) -> bool:
        """Send an immediate mid-turn RPC steer (default when principal writes while busy)."""
        if not self.is_active or not self._rpc.busy:
            return False
        att_note = _format_attachments_note(attachments)
        body = "\n\n".join(p for p in (text.strip(), att_note) if p) or "(attachment)"
        if self._db is not None and self._rpc.session_id is not None:
            turn_id = await self._db.insert_chat_turn(
                session_id=self._rpc.session_id,
                channel=self._channel.name,
                role="principal",
                content=f"[steer] {body}",
                attachments=_attachments_to_json(attachments),
            )
            self._spawn_bg(self._embed_turn_bg(turn_id, body))

        cmd: dict[str, Any] = {"type": "steer", "message": body}
        images = _encode_rpc_images(attachments)
        if images:
            cmd["images"] = images
        try:
            await self._rpc.send_rpc(cmd)
        except RuntimeError:
            return False
        return True

    async def follow_up(self, text: str, attachments: list[StagedAttachment] | None = None) -> bool:
        """Queue an explicit RPC follow_up (/queue) to run after the current turn completes."""
        if not self.is_active or not self._rpc.busy:
            return False
        att_note = _format_attachments_note(attachments)
        body = "\n\n".join(p for p in (text.strip(), att_note) if p) or "(attachment)"
        if self._db is not None and self._rpc.session_id is not None:
            turn_id = await self._db.insert_chat_turn(
                session_id=self._rpc.session_id,
                channel=self._channel.name,
                role="principal",
                content=f"[follow_up] {body}",
                attachments=_attachments_to_json(attachments),
            )
            self._spawn_bg(self._embed_turn_bg(turn_id, body))

        cmd: dict[str, Any] = {"type": "follow_up", "message": body}
        images = _encode_rpc_images(attachments)
        if images:
            cmd["images"] = images
        try:
            await self._rpc.send_rpc(cmd)
        except RuntimeError:
            return False
        return True

    async def abort(self) -> bool:
        """Abort an in-flight RPC turn immediately."""
        if not self.is_active or not self._rpc.busy:
            return False
        self._turn_aborted = True
        self._rpc.last_outcome = "aborted"
        try:
            await self._rpc.send_rpc({"type": "abort"})
        except Exception:
            log.debug("Failed to send RPC abort", exc_info=True)
        return True

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        """Retain summary, cleanly close stdin (firing SessionEnd), and return to IDLE (0 MiB)."""
        async with self._lock:
            self._rpc.cancel_idle_timer()
            if self._rpc.proc is None or self._rpc.proc.returncode is not None:
                self._rpc.state = "idle"
                self._rpc.last_outcome = "idle" if reason == "idle" else "stopped"
                return {"closed": False, "state": self._rpc.state, "reason": reason}

            self._rpc.state = "retaining"
            self._rpc.last_outcome = "retaining"
            sid = self._rpc.session_id
            started_at = self._rpc.started_at or datetime.now(timezone.utc)
            ended_at = datetime.now(timezone.utc)
            turn_count = self._rpc.turn_count

            # Summarize warm session before EOF shutdown (always run EOF shutdown in finally)
            summary_saved = False
            try:
                if self._db is not None and sid is not None and turn_count > 0:
                    try:
                        sum_res = await self._dispatch_prompt_and_wait(
                            _summary_prompt(), timeout_s=45.0
                        )
                        raw_summary = str(sum_res.get("text") or "").strip()
                        if raw_summary:
                            summary_text, topics = _parse_summary_json(raw_summary)
                            vec = await self._embed_text(summary_text)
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
                        log.warning("Warm-session summary failed for %s: %s", sid, exc)
                    finally:
                        self._rpc.busy = False
            finally:
                await self._rpc.shutdown_eof(reason=reason)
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
        """Startup crash-recovery: summarize any unsummarized past sessions via local Strata."""
        if self._db is None:
            return 0
        try:
            orphans = await self._db.fetch_orphaned_sessions()
        except Exception as exc:
            log.debug("Orphan session scan skipped: %s", exc)
            return 0

        recovered = 0
        for orphan in orphans:
            sid = str(orphan["session_id"])
            if sid == self._rpc.session_id:
                continue
            try:
                turns = await self._db.fetch_session_turns(sid)
                if not turns:
                    continue
                transcript = "\n".join(
                    f"{t['role']}: {str(t['content'])[:600]}" for t in turns[-40:]
                )
                summary_raw = await self._summarize_transcript_via_router(transcript)
                if not summary_raw:
                    # Local router offline at boot — leave intact so a future pass can retry
                    continue
                summary_text, topics = _parse_summary_json(summary_raw)
                vec = await self._embed_text(summary_text)
                await self._db.upsert_chat_summary(
                    session_id=sid,
                    summary_text=summary_text,
                    topics=topics,
                    turn_count=int(orphan["turn_count"]),
                    started_at=orphan["started_at"],
                    ended_at=orphan["ended_at"],
                    embedding=vec,
                )
                recovered += 1
                log.info("Recovered orphaned chat session %s (%d turns)", sid, orphan["turn_count"])
            except Exception as exc:
                log.warning("Orphan recovery failed for %s: %s", sid, exc)
        return recovered

    async def _summarize_transcript_via_router(self, transcript: str) -> str | None:
        url = f"{self._cfg.router_base_url.rstrip('/')}/chat/completions"
        model = self._cfg.chat_summary_model.removeprefix("llama.cpp/")
        try:
            resp = await self._client.post(
                url,
                json={
                    "model": model,
                    "temperature": 0.2,
                    "messages": [
                        {
                            "role": "system",
                            "content": _summary_prompt(),
                        },
                        {"role": "user", "content": transcript[:12000]},
                    ],
                },
                timeout=DEFAULT_HTTP_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            payload = resp.json()
            choices = payload.get("choices")
            if isinstance(choices, list) and choices:
                msg = choices[0].get("message")
                if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                    return msg["content"].strip()
        except Exception as exc:
            log.debug("Crash-recovery summary call failed (will retry later): %s", exc)
        return None
