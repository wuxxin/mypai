"""Multi-surface PrincipalChatController (messenger | ui | terminal) with unpolluted restart recall."""

from __future__ import annotations

import asyncio
import json
import logging
import re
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
    ChatChannelName,
    _summary_prompt,
    attachments_to_json,
    build_inform_handoff_prefix,
    build_restart_gateway_context,
    embed_text,
    embed_turn,
    encode_rpc_images,
    fetch_unseen_gateway_activity,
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
from mypai.gateway.formatting import format_markdown_for_signal
from mypai.gateway.media import StagedAttachment
from mypai.gateway.sessions import (
    SessionTurnRecord,
    SessionTurnTracker,
    TurnStatus,
    format_peer_envelope,
    sanitize_peer_sender,
)
from mypai.rpc.process import (
    OmpRpcProcess,
    extract_assistant_text,
    extract_text_delta,
    iso_utc,
)

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.informs import InformService
    from mypai.gateway.presence import PrincipalPresenceState
    from mypai.gateway.routing import PrincipalRoutingEngine

log = logging.getLogger(__name__)

# Re-exported helper aliases for tests and sibling modules
_parse_summary_json = parse_summary_json

MAX_THINKING_CHUNK_CHARS = 1024
MAX_THINKING_TURN_CHARS = 16_384
MAX_TOOL_ARGS_PREVIEW_CHARS = 240
MAX_TOOL_OUTPUT_PREVIEW_CHARS = 400
_MAX_PRE_REDACT_CHARS = 8_192
_MAX_SANITIZE_DEPTH = 6
_MAX_SANITIZE_ITEMS = 32

_REDACTED = "[REDACTED]"
_PEM_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY-----[\s\S]*?(?:-----END [A-Z0-9 ]{0,40}PRIVATE KEY-----|$)"
)
_AUTH_HEADER_SCHEME_RE = re.compile(
    r"(?i)\b(Authorization)(\s*[:=]\s*)(Bearer|Basic|Token|Digest|Bot|ApiKey)\s+"
    r"(?!\[REDACTED\])([^\s'\"`,;)}\]]+)"
)
_AUTH_SCHEME_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+(?!\[REDACTED\])([A-Za-z0-9._~+/=-]{6,})")
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{4,}\.eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}(?![A-Za-z0-9_-])"
)
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"sk-(?:proj-|ant-|live-|test-)?[A-Za-z0-9_-]{12,}"
    r"|(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{12,}"
    r"|github_pat_[A-Za-z0-9_]{16,}"
    r"|hf_[A-Za-z0-9]{10,}"
    r"|AIza[0-9A-Za-z_-]{20,}"
    r"|xox[baprs]-[0-9A-Za-z-]{10,}"
    r"|(?:AKIA|ASIA)[0-9A-Z]{16}"
    r"|(?:glpat|gldt)-[A-Za-z0-9_-]{10,}"
    r"|npm_[A-Za-z0-9]{10,}"
    r"|pypi-[A-Za-z0-9_-]{10,}"
    r")(?![A-Za-z0-9_-])"
)
_KPXC_URI_RE = re.compile(r"(?i)(\??)kpxc://(?!\[REDACTED\])[^\s'\"`,;)}\]]+")
_URL_CREDENTIALS_RE = re.compile(
    r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,31}://[^:\s/@'\"`]{1,128}):([^@\s/'\"`]{1,512})@"
)
_SENSITIVE_KEY_RE = re.compile(
    r"(?:password|passwd|secret|apikey|api[_-]?key|authorization|"
    r"private[_-]?key|access[_-]?key|credential|cookie|kpxc)|token$",
    re.IGNORECASE,
)
_SENSITIVE_KEY_PART = (
    r"(?:"
    r"[A-Za-z0-9_.-]{0,64}(?:password|passwd|secret|apikey|api[_-]?key|authorization|"
    r"private[_-]?key|access[_-]?key|credential|cookie|kpxc)[A-Za-z0-9_.-]{0,64}"
    r"|(?:[A-Za-z0-9_.-]{0,64}[_-])?token"
    r")"
)
_KV_SECRET_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_.-])"
    r"(?:"
    r"(?P<q>['\"])(?P<qkey>" + _SENSITIVE_KEY_PART + r")(?P=q)"
    r"|(?P<bkey>" + _SENSITIVE_KEY_PART + r")"
    r")"
    r"(?P<sep>\s*[:=]\s*)"
    r"(?!//\[REDACTED\])"
    r"(?P<val>"
    r'"[^"\\]{0,512}(?:\\.[^"\\]{0,512}){0,8}"'
    r"|'[^'\\]{0,512}(?:\\.[^'\\]{0,512}){0,8}'"
    r"|(?:Bearer|Basic|Token|Digest|Bot|ApiKey)\s+\[REDACTED\]"
    r"|\??kpxc://\[REDACTED\]"
    r"|\[REDACTED\]"
    r"|['\"]?[^\s,;&)}\]\"']+"
    r")"
)
_CLI_SECRET_FLAG_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])"
    r"(--(?:[A-Za-z0-9_-]{0,48}-)?(?:password|passwd|secret|token|api-key|api_key|authorization))"
    r"(\s+)"
    r'("[^"\\]{0,512}(?:\\.[^"\\]{0,512}){0,8}"'
    r"|'[^'\\]{0,512}(?:\\.[^'\\]{0,512}){0,8}'"
    r"|['\"]?[^\s\"'-][^\s\"']*)"
)
_UNQUOTED_BENIGN_VALUES = frozenset({"null", "none", "true", "false", "[redacted]"})
_ALREADY_REDACTED_SCHEME_RE = re.compile(
    r"(?i)^(?:(?:bearer|basic|token|digest|bot|apikey)\s+|\??kpxc://)?\[redacted\]$"
)


def redact_trace_preview(text: str) -> str:
    """Scrub tokens, API keys, kpxc:// URIs, URL creds, and secret assignments from trace text."""
    if text is None:
        return ""
    if isinstance(text, bytes):
        out = text.decode("utf-8", errors="replace")
    elif isinstance(text, str):
        out = text
    else:
        out = str(text)
    if not out:
        return ""

    out = _PEM_PRIVATE_KEY_RE.sub(_REDACTED, out)
    out = _KPXC_URI_RE.sub(rf"\1kpxc://{_REDACTED}", out)
    out = _URL_CREDENTIALS_RE.sub(rf"\1:{_REDACTED}@", out)
    out = _AUTH_HEADER_SCHEME_RE.sub(rf"\1\2\3 {_REDACTED}", out)
    out = _AUTH_SCHEME_RE.sub(rf"\1 {_REDACTED}", out)
    out = _JWT_RE.sub(_REDACTED, out)
    out = _API_KEY_RE.sub(_REDACTED, out)

    def _replace_kv(match: re.Match[str]) -> str:
        quote = match.group("q") or ""
        key = match.group("qkey") if quote else match.group("bkey")
        sep = match.group("sep")
        raw_val = match.group("val")
        val_stripped = raw_val.strip()
        if _ALREADY_REDACTED_SCHEME_RE.match(val_stripped):
            return match.group(0)
        if (
            len(val_stripped) >= 2
            and val_stripped[0] == val_stripped[-1]
            and val_stripped[0] in ('"', "'")
        ):
            inner = val_stripped[1:-1].strip()
            if not inner or _ALREADY_REDACTED_SCHEME_RE.match(inner):
                return match.group(0)
            q = val_stripped[0]
            return f"{quote}{key}{quote}{sep}{q}{_REDACTED}{q}"
        if val_stripped.lower() in _UNQUOTED_BENIGN_VALUES:
            return match.group(0)
        return f"{quote}{key}{quote}{sep}{_REDACTED}"

    out = _KV_SECRET_RE.sub(_replace_kv, out)

    def _replace_cli_flag(match: re.Match[str]) -> str:
        flag, ws, raw_val = match.groups()
        if raw_val.strip().lower() == _REDACTED.lower():
            return match.group(0)
        if len(raw_val) >= 2 and raw_val[0] == raw_val[-1] and raw_val[0] in ('"', "'"):
            q = raw_val[0]
            return f"{flag}{ws}{q}{_REDACTED}{q}"
        return f"{flag}{ws}{_REDACTED}"

    out = _CLI_SECRET_FLAG_RE.sub(_replace_cli_flag, out)
    return out


def extract_thinking_delta(frame: dict[str, Any]) -> str | None:
    """Extract a streamed assistant thinking/reasoning delta from an omp RPC ``message_update`` frame."""
    if frame.get("type") != "message_update":
        return None
    ev = frame.get("assistantMessageEvent")
    if isinstance(ev, dict):
        if ev.get("type") in ("thinking_delta", "reasoning_delta") and isinstance(
            ev.get("delta"), str
        ):
            return ev["delta"] or None
        return None
    for key in ("thinking_delta", "thinkingDelta"):
        raw = frame.get(key)
        if isinstance(raw, str) and raw:
            return raw
    return None


def _truncate_preview(text: str, max_chars: int) -> str:
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    if max_chars == 1:
        return "…"
    return text[: max_chars - 1].rstrip() + "…"


def _sanitize_trace_value(value: Any, *, _depth: int = 0) -> Any:
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return f"<bytes len={len(value)}>"
    if isinstance(value, str):
        return redact_trace_preview(value[:_MAX_PRE_REDACT_CHARS])
    if _depth >= _MAX_SANITIZE_DEPTH:
        return "…"
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for idx, (k, v) in enumerate(value.items()):
            if idx >= _MAX_SANITIZE_ITEMS:
                out["…"] = f"+{len(value) - idx} more"
                break
            key_str = str(k)
            if _SENSITIVE_KEY_RE.search(key_str) and v not in (None, "", False, True):
                out[key_str] = _REDACTED
            else:
                out[key_str] = _sanitize_trace_value(v, _depth=_depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        items = [
            _sanitize_trace_value(item, _depth=_depth + 1) for item in value[:_MAX_SANITIZE_ITEMS]
        ]
        if len(value) > _MAX_SANITIZE_ITEMS:
            items.append(f"+{len(value) - _MAX_SANITIZE_ITEMS} more")
        return items
    return redact_trace_preview(str(value)[:_MAX_PRE_REDACT_CHARS])


def _extract_tool_output_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return f"<bytes len={len(value)}>"
    if isinstance(value, dict):
        content = value.get("content")
        if isinstance(content, str) and content.strip():
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict):
                    btype = block.get("type")
                    if btype == "text" and isinstance(block.get("text"), str):
                        parts.append(block["text"])
                    elif btype == "image":
                        parts.append("[image]")
                elif isinstance(block, str):
                    parts.append(block)
            joined = "\n".join(p for p in parts if p)
            if joined.strip():
                return joined
        stdout = value.get("stdout")
        stderr = value.get("stderr")
        if isinstance(stdout, str) or isinstance(stderr, str):
            combined = "\n".join(
                s.strip() for s in (stdout, stderr) if isinstance(s, str) and s.strip()
            )
            if combined:
                return combined
        for key in ("output", "text", "message", "error"):
            candidate = value.get(key)
            if isinstance(candidate, str) and candidate.strip():
                return candidate
        try:
            return json.dumps(
                _sanitize_trace_value(value),
                ensure_ascii=False,
                separators=(", ", ": "),
                default=str,
            )
        except Exception:
            return str(value)
    if isinstance(value, list):
        parts = []
        for block in value:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                parts.append(block["text"])
        if parts:
            return "\n".join(parts)
        try:
            return json.dumps(
                _sanitize_trace_value(value),
                ensure_ascii=False,
                separators=(", ", ": "),
                default=str,
            )
        except Exception:
            return str(value)
    return str(value)


def format_tool_args_preview(
    args: Any,
    *,
    max_chars: int = MAX_TOOL_ARGS_PREVIEW_CHARS,
) -> str:
    """Build a bounded, secret-scrubbed single-line preview of tool execution args."""
    if args is None or args == {} or args == [] or args == "":
        return ""
    if isinstance(args, str):
        raw = args[:_MAX_PRE_REDACT_CHARS]
    elif isinstance(args, bytes):
        raw = f"<bytes len={len(args)}>"
    else:
        try:
            raw = json.dumps(
                _sanitize_trace_value(args),
                ensure_ascii=False,
                separators=(", ", ": "),
                default=str,
            )[:_MAX_PRE_REDACT_CHARS]
        except Exception:
            raw = str(args)[:_MAX_PRE_REDACT_CHARS]
    scrubbed = redact_trace_preview(raw)
    compact = " ".join(scrubbed.split())
    return _truncate_preview(compact, max_chars)


def format_tool_output_preview(
    value: Any,
    *,
    max_chars: int = MAX_TOOL_OUTPUT_PREVIEW_CHARS,
) -> str:
    """Build a bounded, secret-scrubbed preview of tool partial/final output."""
    raw = _extract_tool_output_text(value)
    if not raw:
        return ""
    scrubbed = redact_trace_preview(raw[:_MAX_PRE_REDACT_CHARS]).strip()
    return _truncate_preview(scrubbed, max_chars)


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


class PrincipalChatController:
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
    ) -> None:
        self._cfg = config
        self._spec = session_config
        self._db = db
        self._channel = channel
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
        self._event_bus: UiEventBus | None = event_bus
        self._attachments: AttachmentStore | None = attachments
        self._informs: InformService | None = informs
        self._presence: PrincipalPresenceState | None = presence
        self._routing: PrincipalRoutingEngine | None = None
        self._lock = asyncio.Lock()

        default_preamble = (
            load_prompt_asset("principal-chat.md")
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
        self._forms = ChatRpcFormBridge(
            config=config,
            session_config=session_config,
            rpc=self._rpc,
            on_cancel_typing=self._cancel_typing_keepalive,
            spawn_bg=self._spawn_bg,
        )

        self._last_seen_event_id: int = 0
        self._last_inbound_envelope_ts: int | None = None
        self._last_assistant_turn_id: int | None = None
        self._previous_session_id: str | None = None
        self._previous_session_file: str | None = None

        self._typing_task: asyncio.Task[None] | None = None
        self._typing_active: bool = False
        self._typing_sent: bool = False
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        self._rpc_seq: int = 0
        self._turn_done: asyncio.Future[dict[str, Any]] | None = None
        self._turn_req_id: str | None = None
        self._turn_assistant_text: str = ""
        self._turn_stream_chunks: list[str] = []
        self._turn_thinking_chars: int = 0
        self._tool_start_times: dict[str, float] = {}
        self._tool_names_by_id: dict[str, str] = {}
        self._turn_notified: bool = False
        self._turn_notified_texts: list[str] = []
        self._turn_aborted: bool = False
        self._active_source_channel: ChatChannelName = "messenger"
        self._is_maintenance_turn: bool = False
        self._turns = SessionTurnTracker()
        self._active_tracked_turn_id: str | None = None
        self._linked_turn_ids: list[str] = []
        self._last_published_session_state: tuple[str, bool, bool] | None = None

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
    def last_assistant_turn_id(self) -> int | None:
        return self._last_assistant_turn_id

    @property
    def previous_session_id(self) -> str | None:
        return self._previous_session_id

    @property
    def previous_session_file(self) -> str | None:
        return self._previous_session_file

    @property
    def _proc(self) -> asyncio.subprocess.Process | None:
        return self._rpc.proc

    @property
    def _active_ui_tasks(self) -> dict[str, asyncio.Task[None]]:
        return self._forms._active_ui_tasks

    def status(self) -> dict[str, Any]:
        st = self._rpc.status()
        st["previous_session_id"] = self._previous_session_id
        return st

    def telemetry(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._rpc.telemetry_snapshot(limit=limit)

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._turns.list_turns(limit=limit)

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        return self._turns.get(turn_id)

    def record_restart(self) -> None:
        self._rpc.record_restart()

    def set_routing_engine(self, routing: PrincipalRoutingEngine | None) -> None:
        """Attach PrincipalRoutingEngine for omp formDialog/approval RPC UI requests."""
        self._routing = routing
        self._forms.set_routing_engine(routing)

    def set_event_bus(self, event_bus: UiEventBus | None) -> None:
        self._event_bus = event_bus

    def set_informs(self, informs: InformService | None) -> None:
        self._informs = informs

    def set_attachments(self, attachments: AttachmentStore | None) -> None:
        self._attachments = attachments

    def set_presence(self, presence: PrincipalPresenceState | None) -> None:
        self._presence = presence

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
        pres.record_interaction("desktop" if source_channel in ("ui", "terminal") else "messenger")

    def _publish_chat(self, payload: dict[str, Any]) -> None:
        if self._event_bus is None:
            return
        try:
            body = dict(payload)
            body.setdefault("ts", iso_utc(datetime.now(timezone.utc)))
            self._event_bus.publish("chat", body)
        except Exception:
            log.debug("Failed to publish chat SSE event", exc_info=True)

    def _publish_session_state(self, *, reason: str | None = None) -> None:
        if self._event_bus is None:
            return
        key = (self._rpc.state, self._rpc.is_active, self._rpc.busy)
        if key == self._last_published_session_state:
            return
        self._last_published_session_state = key
        payload: dict[str, Any] = {
            "name": self._spec.name,
            "kind": self._spec.kind,
            "state": self._rpc.state,
            "active": self._rpc.is_active,
            "busy": self._rpc.busy,
            "session_id": self._rpc.session_id,
        }
        if reason:
            payload["reason"] = reason
        try:
            self._event_bus.publish("sessions", payload)
        except Exception:
            log.debug("Failed to publish sessions SSE event", exc_info=True)

    def _cancel_typing_keepalive(self) -> None:
        """Stop periodic typing refreshes after a reply has already been sent."""
        if self._typing_task is not None and not self._typing_task.done():
            self._typing_task.cancel()
        self._typing_task = None

    def note_outbound_reply(self, text: str, *, source: str = "principal-mcp") -> bool:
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
        await self._forms.stop()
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
                self._publish_session_state(reason="wake")
            return self.status()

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
            for linked_id in self._linked_turn_ids:
                self._turns.finish(
                    linked_id,
                    status="error",
                    text=self._turn_assistant_text,
                    error=err_msg,
                )
            self._linked_turn_ids = []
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
        for linked_id in self._linked_turn_ids:
            self._turns.finish(
                linked_id,
                status=status,
                text=final_text,
                error=res.error,
            )
        self._linked_turn_ids = []
        return rec.to_dict(dispatched="prompt")

    async def send_message(
        self,
        message: str,
        *,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
        wait_reply: bool = True,
        timeout_s: float = 120.0,
        sender: str | None = None,
    ) -> dict[str, Any]:
        """Uniform /v1/sessions/{name}/send entrypoint for chat sessions (non-wedging)."""
        clean_sender = sanitize_peer_sender(sender)
        wire_msg = format_peer_envelope(message, clean_sender)

        if mode in ("steer", "follow_up") and self.is_active and self.is_busy:
            rec = self._turns.create(self.name, mode=mode, sender=clean_sender)
            ok = (
                await self.steer(wire_msg, source_channel="terminal")
                if mode == "steer"
                else await self.follow_up(wire_msg, source_channel="terminal")
            )
            if ok:
                self._linked_turn_ids.append(rec.turn_id)
                return rec.to_dict(dispatched=mode, include_partial=True)
            # Fall through to prompt dispatch if the active turn finished before steer/follow_up landed
        else:
            rec = self._turns.create(self.name, mode=mode, sender=clean_sender)

        turn = ChatTurnInput(text=message, source_channel="terminal")
        task = asyncio.create_task(
            self._run_tracked_send_turn(rec, turn, clean_sender),
            name=f"{self.name}-send-{rec.turn_id}",
        )
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.debug("%s send_message task ended with error: %s", self.name, exc)

        task.add_done_callback(_done)

        if not wait_reply:
            return rec.to_dict(dispatched="prompt", include_partial=True)

        try:
            return await asyncio.wait_for(asyncio.shield(task), timeout=timeout_s)
        except TimeoutError:
            cur = self._turns.get(rec.turn_id)
            if cur is not None:
                cur["dispatched"] = "prompt"
                cur.setdefault("partial_text", cur.get("text", ""))
                return cur
            return rec.to_dict(dispatched="prompt", include_partial=True)

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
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
        ftype = frame.get("type")
        if ftype == "extension_ui_request":
            self._dispatch_extension_ui_request(frame)
            return

        if ftype == "message_update":
            if not self._is_maintenance_turn:
                delta = extract_text_delta(frame)
                if delta:
                    self._turn_stream_chunks.append(delta)
                    self._turns.update_partial(
                        self._active_tracked_turn_id,
                        "".join(self._turn_stream_chunks),
                    )
                    self._publish_chat(
                        {
                            "type": "chat_delta",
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
            msg = frame.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                text = extract_assistant_text(msg.get("content"))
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
            if source_channel == "messenger" and clean_sender is None:
                await self._start_typing_loop()

            try:
                just_woke = await self._rpc.ensure_awake()
                assert self._rpc.session_id is not None
                if just_woke:
                    self._publish_session_state(reason="wake")
                sid = self._rpc.session_id

                # Build STRICTLY EPHEMERAL prompt prefix blocks (NEVER persisted or summarized).
                prefix_blocks: list[str] = []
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
                    )
                    if gw_ctx:
                        prefix_blocks.append(gw_ctx)
                else:
                    gw_activity, self._last_seen_event_id = await fetch_unseen_gateway_activity(
                        self._db, self._last_seen_event_id
                    )
                    if gw_activity:
                        prefix_blocks.append(gw_activity)

                # inform-to-chat handoff: load full inform + seed, inject prefix, mark read
                if turn.inform_id and self._informs is not None:
                    try:
                        inform = await self._informs.get_inform(turn.inform_id)
                        if inform is not None:
                            prefix_blocks.append(build_inform_handoff_prefix(inform))
                            try:
                                await self._informs.mark_read(
                                    turn.inform_id,
                                    read_channel=source_channel,
                                    actor=source_channel,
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
                        embed_turn(self._cfg, self._db, self._client, principal_turn_id, user_body)
                    )
                    if (
                        source_channel == "messenger"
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
                result = await self._dispatch_prompt_and_wait(full_prompt, images=images)

                status = str(result.get("status") or "completed")
                raw_text = str(result.get("text") or "").strip()

                if status == "exited":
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
                                self._cfg, self._db, self._client, assistant_turn_id, visible_reply
                            )
                        )

                done_reply = (
                    "" if (answered_inline and not self._turn_notified_texts) else visible_reply
                )
                self._publish_chat(
                    {
                        "type": "chat_turn_done",
                        "turn_id": assistant_turn_id,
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
                self._tool_start_times.clear()
                self._tool_names_by_id.clear()
                if self._turn_done is None or self._turn_done.done() or not self.is_active:
                    self._rpc.busy = False
                self._publish_session_state(reason="turn_end")
                await self._stop_typing_loop()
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
        if res.source_channel == "messenger":
            return format_markdown_for_signal(res.reply)
        return res.reply

    async def submit_surface_turn(
        self,
        *,
        text: str = "",
        source_channel: ChatChannelName = "ui",
        attachment_ids: list[str] | None = None,
        inform_id: str | None = None,
        mode: Literal["prompt", "steer", "follow_up"] = "prompt",
    ) -> dict[str, Any]:
        """Multi-surface HTTP entrypoint (``POST /v1/chat/turns`` and ``POST /ui/chat/turns``).

        Cross-surface reply routing (spec §3G):
        - Always live-syncs to ``:22085/ui`` and ``bin/principal-chat`` via ``event_bus`` ``"chat"``.
        - Sends reply over Signal ONLY when ``source_channel == "messenger"``.
          ``ui`` and ``terminal`` turns NEVER buzz Signal.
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

        # Cross-surface reply routing: ONLY messenger turns send back over Signal!
        if norm_src == "messenger" and res.reply and not res.suppressed and not res.aborted:
            signal_text = (
                res.reply if res.error is not None else format_markdown_for_signal(res.reply)
            )
            try:
                send_res = await self._channel.send_message(signal_text, text_mode="styled")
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
                    if self._rpc.session_id:
                        self._previous_session_id = self._rpc.session_id
                    if self._rpc.session_file:
                        self._previous_session_file = self._rpc.session_file
                    await self._rpc.shutdown_eof(reason="timeout")
            return {"status": "error", "error": f"Timed out after {int(limit)}s"}
        finally:
            self._turn_done = None
            self._turn_req_id = None

    async def steer(
        self,
        text: str,
        attachments: list[StagedAttachment] | None = None,
        *,
        source_channel: ChatChannelName = "messenger",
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
                self._spawn_bg(embed_turn(self._cfg, self._db, self._client, turn_id, body))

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
        source_channel: ChatChannelName = "messenger",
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
                self._spawn_bg(embed_turn(self._cfg, self._db, self._client, turn_id, body))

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
        """Retain unpolluted summary, cleanly close stdin (SessionEnd), and return to IDLE (0 MiB)."""
        if self._rpc.busy and self._turn_done is not None and not self._turn_done.done():
            await self.abort()
            try:
                await asyncio.wait_for(asyncio.shield(self._turn_done), timeout=2.0)
            except TimeoutError:
                if self._turn_done is not None and not self._turn_done.done():
                    self._turn_done.set_result(
                        {
                            "status": "aborted",
                            "text": self._turn_assistant_text,
                            "error": f"Closed ({reason})",
                        }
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
                                vec = await embed_text(self._cfg, self._client, summary_text)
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
        )
