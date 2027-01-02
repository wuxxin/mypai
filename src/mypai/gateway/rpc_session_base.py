"""Shared OmpRpcProcess supervision base for PrincipalChatController & ManagedAgentSession."""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import json
import logging
import os
import re
import shutil
import tempfile
import time
from collections import OrderedDict, deque
from collections.abc import Callable, Coroutine, Generator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal

from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.telemetry import (
    RootSessionClass,
    TurnTelemetryService,
    TurnTelemetryStatus,
    TurnTelemetryUpsertRequest,
    infer_root_session_class,
    sanitize_call_id,
)
from mypai.gateway.watchdog import (
    SessionKindClass,
    SessionLifecycleState,
    WatchdogTarget,
    compute_steerability,
    derive_lifecycle_state,
)
from mypai.ids import new_call_id, new_turn_id
from mypai.rpc.process import (
    OmpRpcProcess,
    extract_assistant_text,
    extract_text_delta,
    iso_utc,
    read_omp_session_titles,
)

if TYPE_CHECKING:
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

GATEWAY_ROUTER_CLIENT_ID = "mypai"
DEFAULT_MAX_TRACKED_TURNS = 100
DEFAULT_OPS_MAX_CONTEXT_TOKENS = 32_000
DEFAULT_SHUTDOWN_EOF_TIMEOUT_S = 4.0
DEFAULT_SHUTDOWN_TERM_TIMEOUT_S = 2.0
DEFAULT_SHUTDOWN_ABORT_WAIT_S = 1.0
DEFAULT_CLOSE_EOF_TIMEOUT_S = 8.0
DEFAULT_CLOSE_TERM_TIMEOUT_S = 3.0
DEFAULT_HARD_CEILING_MULTIPLIER = 3.0
AGY_BACKEND_BINS: frozenset[str] = frozenset({"agy", "agy-call", "headless-agy"})
_OPS_SESSION_NAMES: frozenset[str] = frozenset({"lifeos-ops", "agy-ops"})
_MAX_PEER_SENDER_LEN = 120
_SENDER_ALLOWED_RE = re.compile(r"[^A-Za-z0-9_./:@ -]+")
MAX_CALL_TITLE_LEN = 128
MYPAI_TURN_CONTEXT_FILE_ENV = "MYPAI_TURN_CONTEXT_FILE"
_CALL_TITLE_SAFE_RE = re.compile(r"[^\x20-\x7e]+")

CURRENT_PARENT_CALL_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mypai_current_parent_call_id", default=None
)


def get_current_parent_call_id() -> str | None:
    """Return the active ambient ``parent_call_id`` in the current async task context, if any."""
    return sanitize_call_id(CURRENT_PARENT_CALL_ID.get())


@contextlib.contextmanager
def parent_call_scope(parent_call_id: str | None) -> Generator[str | None, None, None]:
    """Bind a sanitized ``parent_call_id`` for the current async execution context."""
    clean = sanitize_call_id(parent_call_id)
    token = CURRENT_PARENT_CALL_ID.set(clean)
    try:
        yield clean
    finally:
        CURRENT_PARENT_CALL_ID.reset(token)


def sanitize_context_breakdown(raw: Any) -> dict[str, Any] | None:
    """Sanitize an ``omp v19.9.1`` ``get_context_breakdown`` payload to strict numeric/label fields."""
    if not isinstance(raw, Mapping):
        return None

    def _nn_int(val: Any) -> int:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return 0
        return max(0, int(val))

    window = _nn_int(raw.get("contextWindow") or raw.get("context_window"))
    used = _nn_int(raw.get("usedTokens") or raw.get("used_tokens"))
    free = _nn_int(raw.get("freeTokens") or raw.get("free_tokens"))
    buf = _nn_int(raw.get("autoCompactBufferTokens") or raw.get("auto_compact_buffer_tokens"))
    categories: list[dict[str, Any]] = []
    raw_cats = raw.get("categories")
    if isinstance(raw_cats, Sequence) and not isinstance(raw_cats, (str, bytes)):
        for entry in raw_cats[:32]:
            if not isinstance(entry, Mapping):
                continue
            cid = str(entry.get("id") or "").strip()[:64]
            if not cid:
                continue
            label = str(entry.get("label") or cid).strip()[:96] or cid
            categories.append({"id": cid, "label": label, "tokens": _nn_int(entry.get("tokens"))})
    if window <= 0 and used <= 0 and not categories:
        return None
    out: dict[str, Any] = {
        "contextWindow": window,
        "usedTokens": used,
        "autoCompactBufferTokens": buf,
        "freeTokens": free,
        "categories": categories,
    }
    raw_thresh = raw.get("thresholdTokens") or raw.get("threshold_tokens")
    if isinstance(raw_thresh, (int, float)) and not isinstance(raw_thresh, bool):
        out["thresholdTokens"] = max(0, int(raw_thresh))
    return out


TurnStatus = Literal["running", "completed", "error", "aborted", "exited"]
TurnMode = Literal["prompt", "steer", "follow_up"]

MAX_THINKING_CHUNK_CHARS = 1024
MAX_THINKING_TURN_CHARS = 16_384
MAX_TOOL_ARGS_PREVIEW_CHARS = 240
MAX_TOOL_OUTPUT_PREVIEW_CHARS = 400
MAX_LIVE_TRACE_EVENTS = 120
MAX_LIVE_TRACE_TOOLS = 50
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


def _map_turn_status_to_telemetry(status: TurnStatus) -> TurnTelemetryStatus:
    if status == "completed":
        return "done"
    if status == "aborted":
        return "cancelled"
    return "error"


class SessionLiveTraceBuffer:
    """Strictly in-memory bounded ring buffer for cookie-only read-only live RPC traces."""

    def __init__(
        self,
        *,
        max_events: int = MAX_LIVE_TRACE_EVENTS,
        max_tools: int = MAX_LIVE_TRACE_TOOLS,
        max_thinking_chars: int = MAX_THINKING_TURN_CHARS,
    ) -> None:
        self._max_events = max(1, int(max_events))
        self._max_tools = max(1, int(max_tools))
        self._max_thinking_chars = max(64, int(max_thinking_chars))
        self.active_turn_id: str | None = None
        self.started_at: str | None = None
        self.status: str = "idle"
        self._thinking_chunks: list[str] = []
        self._thinking_len: int = 0
        self._tools: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._events: deque[dict[str, Any]] = deque(maxlen=self._max_events)

    def clear(self) -> None:
        self.active_turn_id = None
        self.started_at = None
        self.status = "idle"
        self._thinking_chunks.clear()
        self._thinking_len = 0
        self._tools.clear()
        self._events.clear()

    def begin_turn(self, turn_id: str, *, started_at: str | None = None) -> dict[str, Any]:
        ts = started_at or iso_utc(datetime.now(timezone.utc)) or ""
        self.active_turn_id = turn_id
        self.started_at = ts
        self.status = "running"
        self._thinking_chunks.clear()
        self._thinking_len = 0
        self._tools.clear()
        self._events.clear()
        ev = {
            "ts": ts,
            "kind": "turn_start",
            "text": "",
            "tool_name": None,
            "status": "running",
            "duration_ms": None,
        }
        self._events.append(ev)
        return ev

    def record_thinking(self, raw_delta: str) -> tuple[str, dict[str, Any] | None]:
        remaining = self._max_thinking_chars - self._thinking_len
        if remaining <= 0 or not raw_delta:
            return "", None
        bounded = raw_delta[: min(remaining * 2, _MAX_PRE_REDACT_CHARS)]
        scrubbed = redact_trace_preview(bounded)[:remaining]
        if not scrubbed:
            return "", None
        self._thinking_chunks.append(scrubbed)
        self._thinking_len += len(scrubbed)
        ev = {
            "ts": iso_utc(datetime.now(timezone.utc)) or "",
            "kind": "thinking",
            "text": scrubbed,
            "tool_name": None,
            "status": "running",
            "duration_ms": None,
        }
        self._events.append(ev)
        return scrubbed, ev

    def record_tool_start(
        self,
        *,
        tool_id: str,
        tool_name: str,
        raw_args: Any,
    ) -> dict[str, Any]:
        preview = redact_trace_preview(format_tool_args_preview(raw_args))
        entry = {
            "id": tool_id,
            "name": tool_name,
            "status": "running",
            "duration_ms": None,
            "preview": preview,
        }
        self._tools[tool_id] = entry
        while len(self._tools) > self._max_tools:
            self._tools.popitem(last=False)
        ev = {
            "ts": iso_utc(datetime.now(timezone.utc)) or "",
            "kind": "tool_start",
            "text": preview,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "status": "running",
            "duration_ms": None,
        }
        self._events.append(ev)
        return ev

    def record_tool_update(
        self,
        *,
        tool_id: str,
        tool_name: str,
        raw_partial: Any,
    ) -> dict[str, Any]:
        preview = redact_trace_preview(format_tool_output_preview(raw_partial))
        existing = self._tools.get(tool_id)
        if existing is None:
            existing = {
                "id": tool_id,
                "name": tool_name,
                "status": "running",
                "duration_ms": None,
                "preview": preview,
            }
            self._tools[tool_id] = existing
            while len(self._tools) > self._max_tools:
                self._tools.popitem(last=False)
        elif preview:
            existing["preview"] = preview
        ev = {
            "ts": iso_utc(datetime.now(timezone.utc)) or "",
            "kind": "tool_update",
            "text": preview,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "status": "running",
            "duration_ms": None,
        }
        self._events.append(ev)
        return ev

    def record_tool_end(
        self,
        *,
        tool_id: str,
        tool_name: str,
        raw_result: Any,
        is_error: bool,
        duration_ms: int | None,
    ) -> dict[str, Any]:
        preview = redact_trace_preview(format_tool_output_preview(raw_result))
        status = "error" if is_error else "done"
        existing = self._tools.get(tool_id)
        if existing is None:
            existing = {
                "id": tool_id,
                "name": tool_name,
                "status": status,
                "duration_ms": duration_ms,
                "preview": preview,
            }
            self._tools[tool_id] = existing
            while len(self._tools) > self._max_tools:
                self._tools.popitem(last=False)
        else:
            existing["status"] = status
            existing["duration_ms"] = duration_ms
            if preview:
                existing["preview"] = preview
        ev = {
            "ts": iso_utc(datetime.now(timezone.utc)) or "",
            "kind": "tool_end",
            "text": preview,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "status": status,
            "duration_ms": duration_ms,
        }
        self._events.append(ev)
        return ev

    def finish_turn(self, status: str, *, duration_ms: int | None = None) -> dict[str, Any]:
        self.status = status
        ev = {
            "ts": iso_utc(datetime.now(timezone.utc)) or "",
            "kind": "turn_end",
            "text": "",
            "tool_name": None,
            "status": status,
            "duration_ms": duration_ms,
        }
        self._events.append(ev)
        return ev

    def snapshot(
        self,
        session_name: str,
        *,
        status_override: str | None = None,
    ) -> dict[str, Any]:
        return {
            "session_name": session_name,
            "status": status_override or self.status,
            "active_turn_id": self.active_turn_id if self.status == "running" else None,
            "started_at": self.started_at,
            "thinking_preview": "".join(self._thinking_chunks),
            "tools": [dict(t) for t in self._tools.values()],
            "events": [dict(e) for e in self._events],
            "read_only": True,
        }


def sanitize_peer_sender(raw: str | None) -> str | None:
    """Sanitize a peer caller identity against newlines, brackets, and prompt injection."""
    if not raw or not isinstance(raw, str):
        return None
    first_line = raw.replace("\r", "\n").split("\n", 1)[0]
    cleaned = _SENDER_ALLOWED_RE.sub("", first_line)
    cleaned = " ".join(cleaned.split()).strip()
    if not cleaned:
        return None
    return cleaned[:_MAX_PEER_SENDER_LEN]


def format_peer_envelope(message: str, sender: str | None) -> str:
    """Prepend a server-side ``[peer:<caller>] `` envelope when *sender* is present."""
    clean_sender = sanitize_peer_sender(sender)
    if not clean_sender:
        return message
    return f"[peer:{clean_sender}] {message}"


def normalize_turn_status(raw: str | None) -> TurnStatus:
    """Normalize an RPC turn completion status into the canonical TurnStatus enum."""
    low = (raw or "").strip().lower()
    if low == "running":
        return "running"
    if low == "completed":
        return "completed"
    if low == "error":
        return "error"
    if low in ("aborted", "cancelled", "canceled"):
        return "aborted"
    if low == "exited":
        return "exited"
    if low in ("failed", "timeout"):
        return "error"
    return "completed"


@dataclass(slots=True)
class SessionTurnRecord:
    """Tracked turn state for a named session dispatch (conforms to SessionTurnResponse)."""

    turn_id: str
    session: str
    status: TurnStatus
    mode: TurnMode
    sender: str | None
    text: str
    error: str | None
    started_at: str
    completed_at: str | None = None

    def to_dict(
        self,
        *,
        dispatched: str | None = None,
        include_partial: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "turn_id": self.turn_id,
            "session": self.session,
            "name": self.session,
            "status": self.status,
            "mode": self.mode,
            "dispatched": dispatched or self.mode,
            "sender": self.sender,
            "text": self.text,
            "error": self.error,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
        }
        if include_partial or self.status == "running":
            payload["partial_text"] = self.text
        return payload


class SessionTurnTracker:
    """Bounded per-session registry of TN-<uuidv7> dispatches."""

    def __init__(self, *, max_turns: int = DEFAULT_MAX_TRACKED_TURNS) -> None:
        self._max_turns = max(1, int(max_turns))
        self._turns: OrderedDict[str, SessionTurnRecord] = OrderedDict()

    def create(
        self,
        session: str,
        *,
        mode: TurnMode = "prompt",
        sender: str | None = None,
    ) -> SessionTurnRecord:
        turn_id = new_turn_id()
        now_iso = iso_utc(datetime.now(timezone.utc)) or ""
        rec = SessionTurnRecord(
            turn_id=turn_id,
            session=session,
            status="running",
            mode=mode,
            sender=sanitize_peer_sender(sender),
            text="",
            error=None,
            started_at=now_iso,
            completed_at=None,
        )
        self._turns[turn_id] = rec
        self._evict_overflow()
        return rec

    def _evict_overflow(self) -> None:
        while len(self._turns) > self._max_turns:
            evict_key: str | None = None
            for tid, rec in self._turns.items():
                if rec.status != "running":
                    evict_key = tid
                    break
            if evict_key is None:
                evict_key = next(iter(self._turns))
            self._turns.pop(evict_key, None)

    def update_partial(self, turn_id: str | None, text: str) -> None:
        if not turn_id:
            return
        rec = self._turns.get(turn_id)
        if rec is not None and rec.status == "running":
            rec.text = text

    def finish(
        self,
        turn_id: str | None,
        *,
        status: TurnStatus,
        text: str | None = None,
        error: str | None = None,
    ) -> SessionTurnRecord | None:
        if not turn_id:
            return None
        rec = self._turns.get(turn_id)
        if rec is None:
            return None
        rec.status = status
        if text is not None:
            rec.text = text
        rec.error = error
        rec.completed_at = iso_utc(datetime.now(timezone.utc))
        return rec

    def get(self, turn_id: str) -> dict[str, Any] | None:
        rec = self._turns.get(turn_id)
        return rec.to_dict() if rec is not None else None

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        capped = max(1, min(int(limit), self._max_turns))
        items = list(self._turns.values())
        items.reverse()
        return [rec.to_dict() for rec in items[:capped]]


def sanitize_call_title(raw: Any) -> str | None:
    """Sanitize a telemetry call title to strict printable ASCII (<= 128 chars)."""
    if raw is None or not isinstance(raw, str):
        return None
    ascii_only = _CALL_TITLE_SAFE_RE.sub(" ", raw)
    collapsed = " ".join(ascii_only.split()).strip()
    if not collapsed:
        return None
    return collapsed[:MAX_CALL_TITLE_LEN]


def _default_turn_context_file(session_name: str, instance_id: int) -> Path:
    runtime_base = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
    if runtime_base and Path(runtime_base).is_dir():
        root = Path(runtime_base) / "mypai-rpc-turns"
    else:
        root = Path(tempfile.gettempdir()) / f"mypai-rpc-turns-{os.getuid()}"
    safe_name = re.sub(r"[^A-Za-z0-9._-]+", "-", session_name).strip("-") or "session"
    return root / f"{safe_name}-{os.getpid()}-{instance_id}.json"


def _write_turn_context_file(
    path: Path,
    *,
    session_name: str,
    parent_call_id: str | None,
    call_title: str | None,
) -> None:
    """Atomically write strict non-secret per-turn attribution metadata (0600)."""
    clean_id = sanitize_call_id(parent_call_id)
    clean_title = sanitize_call_title(call_title)
    payload = {
        "session": sanitize_call_title(session_name) or "session",
        "parent_call_id": clean_id,
        "call_title": clean_title,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            path.parent.chmod(0o700)
        except OSError:
            pass
        tmp = path.with_suffix(".json.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            os.write(
                fd, json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("ascii")
            )
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except OSError:
        log.debug("Failed to update RPC turn context file %s", path, exc_info=True)


def is_agy_backend(spec: NamedSessionConfig) -> bool:
    """Return True when *spec* uses the cloud ``agy`` / ``headless-agy`` runner backend."""
    bin_name = Path(spec.bin).name.lower()
    if bin_name in AGY_BACKEND_BINS:
        return True
    name_low = spec.name.strip().lower()
    if (name_low == "agy-ops" or name_low.startswith("agy.")) and bin_name not in ("lifeos", "omp"):
        return True
    return False


def is_private_lifeos_path(path: Path | str | None) -> bool:
    """Return True if *path* points inside private LifeOS / ``agent-private`` storage."""
    if path is None:
        return False
    raw = str(path).strip()
    if not raw:
        return False
    parts_lower = [part.lower() for part in Path(raw).parts]
    if "agent-private" in parts_lower:
        return True
    try:
        resolved_target = Path(raw).expanduser().resolve()
    except OSError:
        resolved_target = None
    if resolved_target is not None:
        if any(part.lower() == "agent-private" for part in resolved_target.parts):
            return True
        lifeos_env = os.environ.get("LIFEOS_CWD", "").strip()
        if lifeos_env:
            try:
                resolved_lifeos = Path(lifeos_env).expanduser().resolve()
                if resolved_target == resolved_lifeos or resolved_target.is_relative_to(
                    resolved_lifeos
                ):
                    return True
            except OSError:
                pass
    return False


def is_lifeos_mounted_in_namespace(home_dir: Path | None = None) -> bool:
    """Return True if ``~/agent-private/lifeos`` exists in the current mount namespace."""
    base = Path.home() if home_dir is None else home_dir
    return (base / "agent-private" / "lifeos").exists()


def ensure_agy_namespace_safe(session_name: str, *, home_dir: Path | None = None) -> None:
    """Fail closed if a cloud ``agy`` session would launch inside a lifeos-mounted namespace."""
    if is_lifeos_mounted_in_namespace(home_dir=home_dir):
        raise PermissionError(
            f"Refusing to launch cloud agy session {session_name!r}: "
            "~/agent-private/lifeos is mounted in the current mount namespace"
        )


def build_agy_rpc_command(spec: NamedSessionConfig, session_id: str) -> list[str]:
    """Build a cloud non-private ``agy`` / ``headless-agy`` streaming command (zero lifeos mount)."""
    ensure_agy_namespace_safe(spec.name)
    if is_private_lifeos_path(spec.cwd):
        raise ValueError(
            f"Cloud agy session {spec.name!r} cannot use private LifeOS cwd: {spec.cwd}"
        )
    bin_name = Path(spec.bin).name.lower()
    if bin_name == "headless-agy":
        raw_bin = "agy-call"
    else:
        raw_bin = spec.resolved_bin()
    resolved = shutil.which(raw_bin) or raw_bin
    cmd: list[str] = [resolved]
    uses_agy_call = Path(resolved).name.lower() == "agy-call"
    if uses_agy_call and spec.quiet:
        cmd.append("--silent")
    if uses_agy_call:
        cmd.append("--")
    cmd.extend(
        [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--conversation",
            session_id,
            "--project",
            str(spec.cwd),
        ]
    )
    if spec.extra_args:
        cmd.extend(spec.extra_args)
    return cmd


def sanitize_agy_child_env(
    env: dict[str, str] | None,
    *,
    session_name: str,
) -> dict[str, str]:
    """Strip LifeOS/private/server-secret env vars and stamp cloud ``headless-agy`` metadata."""
    from mypai.gateway.role_auth import _GATEWAY_PRIVATE_ENV_KEYS

    child_env = dict(os.environ) if env is None else dict(env)
    for key in list(child_env.keys()):
        if key == "LIFEOS_CWD" or key.startswith("LIFEOS_"):
            child_env.pop(key, None)
    for secret_key in _GATEWAY_PRIVATE_ENV_KEYS:
        child_env.pop(secret_key, None)
    child_env["MYPAI_CALLER_LLM"] = "cloud"
    child_env["MYPAI_CALLER_TYPE"] = "headless-harness"
    child_env["MYPAI_CALLER_SOURCE"] = f"{os.getpid()}/agy"
    child_env["MYPAI_ROUTER_CLIENT_ID"] = "agy"
    child_env["MYPAI_SESSION_NAME"] = session_name
    child_env["MYPAI_AGY_PROFILE"] = "headless-agy"
    return child_env


def bind_agy_backend(
    rpc: OmpRpcProcess,
    spec: NamedSessionConfig,
    *,
    has_cmd_override: bool = False,
) -> None:
    """Bind cloud ``headless-agy`` command resolution and private-env stripping onto *rpc*."""
    if not has_cmd_override:
        setattr(rpc, "resolve_cmd", lambda sid: build_agy_rpc_command(spec, sid))

    transport = rpc._transport
    orig_start = transport.start

    async def _start_agy(
        cmd: list[str],
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        headless_notifications: bool = True,
    ) -> asyncio.subprocess.Process:
        ensure_agy_namespace_safe(spec.name)
        if cwd is not None and is_private_lifeos_path(cwd):
            raise ValueError(f"Cloud agy session {spec.name!r} refused private cwd: {cwd}")
        clean_env = sanitize_agy_child_env(env, session_name=spec.name)
        return await orig_start(
            cmd,
            cwd=cwd,
            env=clean_env,
            headless_notifications=False,
        )

    setattr(transport, "start", _start_agy)


def bind_fast_shutdown(
    rpc: OmpRpcProcess,
    *,
    shutdown_eof_timeout_s: float = DEFAULT_SHUTDOWN_EOF_TIMEOUT_S,
    shutdown_term_timeout_s: float = DEFAULT_SHUTDOWN_TERM_TIMEOUT_S,
    close_eof_timeout_s: float = DEFAULT_CLOSE_EOF_TIMEOUT_S,
    close_term_timeout_s: float = DEFAULT_CLOSE_TERM_TIMEOUT_S,
) -> None:
    """Tighten EOF/SIGTERM shutdown deadlines so gateway stops cleanly under systemd TimeoutStopSec."""

    async def _tight_shutdown_eof(*, reason: str = "manual") -> str | None:
        rpc.cancel_idle_timer()
        proc = rpc._transport.proc
        sid = rpc.session_id
        if proc is None or proc.returncode is not None:
            await rpc._transport.shutdown_eof(eof_timeout=0.5, term_timeout=0.5)
            rpc.state = "idle"
            rpc.last_outcome = "idle" if reason == "idle" else "stopped"
            return None

        if reason == "shutdown":
            eof_t = max(0.2, float(shutdown_eof_timeout_s))
            term_t = max(0.2, float(shutdown_term_timeout_s))
        else:
            eof_t = max(0.2, float(close_eof_timeout_s))
            term_t = max(0.2, float(close_term_timeout_s))

        try:
            await rpc._transport.shutdown_eof(eof_timeout=eof_t, term_timeout=term_t)
        finally:
            rpc.session_id = None
            rpc.session_file = None
            rpc.session_title = None
            rpc.started_at = None
            rpc.last_activity_at = None
            rpc.busy = False
            rpc.turn_count = 0
            rpc.state = "idle"
            rpc.last_outcome = "idle" if reason == "idle" else "stopped"

        return sid

    setattr(rpc, "shutdown_eof", _tight_shutdown_eof)


def bind_router_client_id(
    rpc: OmpRpcProcess,
    client_id: str = GATEWAY_ROUTER_CLIENT_ID,
) -> None:
    """Ensure child processes spawned by *rpc* export ``MYPAI_ROUTER_CLIENT_ID=mypai``."""
    transport = rpc._transport
    orig_start = transport.start

    async def _start_with_client_id(
        cmd: list[str],
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        headless_notifications: bool = True,
    ) -> asyncio.subprocess.Process:
        child_env = dict(os.environ) if env is None else dict(env)
        child_env["MYPAI_ROUTER_CLIENT_ID"] = client_id
        return await orig_start(
            cmd,
            cwd=cwd,
            env=child_env,
            headless_notifications=headless_notifications,
        )

    setattr(transport, "start", _start_with_client_id)


def bind_turn_context_env(
    rpc: OmpRpcProcess,
    *,
    context_file: Path,
    get_turn_env: Callable[[], dict[str, str]],
) -> None:
    """Ensure child RPC processes inherit per-turn attribution env and context file path."""
    transport = rpc._transport
    orig_start = transport.start

    async def _start_with_turn_context(
        cmd: list[str],
        *,
        cwd: str | Path | None = None,
        env: dict[str, str] | None = None,
        headless_notifications: bool = True,
    ) -> asyncio.subprocess.Process:
        child_env = dict(os.environ) if env is None else dict(env)
        child_env[MYPAI_TURN_CONTEXT_FILE_ENV] = str(context_file)
        child_env.pop("MYPAI_PARENT_CALL_ID", None)
        child_env.pop("MYPAI_CALL_TITLE", None)
        for key, val in get_turn_env().items():
            if val:
                child_env[key] = val
        return await orig_start(
            cmd,
            cwd=cwd,
            env=child_env,
            headless_notifications=headless_notifications,
        )

    setattr(transport, "start", _start_with_turn_context)


class BaseRpcSession:
    """Shared OmpRpcProcess lifecycle, state publishing, turn tracking, and frame settlement."""

    def __init__(
        self,
        config: GatewayConfig,
        session_config: NamedSessionConfig,
        *,
        db: GatewayDatabase | None = None,
        default_preamble: str = "",
        cmd_override: list[str] | None = None,
        event_bus: UiEventBus | None = None,
        bind_client_id: bool = False,
        max_context_tokens: int | None = None,
        shutdown_eof_timeout_s: float = DEFAULT_SHUTDOWN_EOF_TIMEOUT_S,
        shutdown_term_timeout_s: float = DEFAULT_SHUTDOWN_TERM_TIMEOUT_S,
    ) -> None:
        self._cfg = config
        self._spec = session_config
        self._db: GatewayDatabase | None = db
        self._event_bus: UiEventBus | None = event_bus
        self._lock = asyncio.Lock()
        self._last_published_session_state: tuple[str, bool, bool, str, str | None] | None = None
        self._is_agy_backend: bool = is_agy_backend(session_config)

        # Formal lifecycle, stall watchdog, and context-hygiene state
        self._stall_reason: str | None = None
        self._waiting_on_principal: bool = False
        self._context_tokens: int = 0
        raw_max_ctx = (
            max_context_tokens
            if max_context_tokens is not None
            else getattr(session_config, "max_context_tokens", None)
        )
        if raw_max_ctx is None and session_config.name in _OPS_SESSION_NAMES:
            raw_max_ctx = DEFAULT_OPS_MAX_CONTEXT_TOKENS
        self._max_context_tokens: int | None = (
            int(raw_max_ctx) if raw_max_ctx is not None and int(raw_max_ctx) > 0 else None
        )
        self._turn_started_at: datetime | None = None
        self._last_turn_activity_at: datetime | None = None
        self._last_turn_activity_mono: float | None = None
        self._active_caller: str | None = None
        self._context_reset_count: int = 0
        self._last_reset_reason: str | None = None

        self._rpc = OmpRpcProcess(
            session_config,
            default_preamble=default_preamble,
            cmd_override=cmd_override,
            on_frame=self._handle_rpc_frame,
            on_unexpected_exit=self._handle_unexpected_exit,
            on_idle=lambda: self.close_session(reason="idle"),
        )
        bind_fast_shutdown(
            self._rpc,
            shutdown_eof_timeout_s=shutdown_eof_timeout_s,
            shutdown_term_timeout_s=shutdown_term_timeout_s,
        )
        if self._is_agy_backend:
            bind_agy_backend(self._rpc, session_config, has_cmd_override=cmd_override is not None)
        elif bind_client_id:
            bind_router_client_id(self._rpc)

        self._rpc_raw_status = self._rpc.status
        setattr(self._rpc, "status", self._enriched_rpc_status)

        self._turn_context_file: Path = _default_turn_context_file(self._spec.name, id(self))
        self._active_turn_env: dict[str, str] = {}
        setattr(self._rpc, "active_turn_env", self._active_turn_env)
        setattr(self._rpc, "turn_context_file", str(self._turn_context_file))
        bind_turn_context_env(
            self._rpc,
            context_file=self._turn_context_file,
            get_turn_env=self._current_turn_propagation_env,
        )

        self._rpc_seq: int = 0
        self._turn_done: asyncio.Future[dict[str, Any]] | None = None
        self._turn_req_id: str | None = None
        self._turn_stream_chunks: list[str] = []
        self._turn_aborted: bool = False
        self._turns = SessionTurnTracker()
        self._linked_turn_ids: list[str] = []
        self._bg_tasks: set[asyncio.Task[Any]] = set()

        # Strictly in-memory bounded ring buffer for cookie-only live views (zero disk persistence)
        self._live_trace = SessionLiveTraceBuffer()
        self._live_tool_starts: dict[str, float] = {}
        self._live_tool_names: dict[str, str] = {}
        self._live_tool_seq: int = 0

        # Durable principal_turn_telemetry state for the active RPC turn
        self._durable_call_id: str | None = None
        self._durable_parent_call_id: str | None = None
        self._durable_root_session_class: RootSessionClass | None = None
        self._pending_parent_call_id: str | None = None
        self._durable_started_at: datetime | None = None
        self._durable_start_mono: float | None = None
        self._durable_input_tokens: int = 0
        self._durable_cached_tokens: int = 0
        self._durable_output_tokens: int = 0
        self._durable_cost_usd: float | None = None
        self._durable_model: str | None = None
        self._durable_resolved_model: str | None = None
        self._durable_metadata: dict[str, Any] = {}
        self._context_breakdown: dict[str, Any] | None = None
        self._pending_rpc_responses: dict[str, asyncio.Future[dict[str, Any]]] = {}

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
    def _proc(self) -> asyncio.subprocess.Process | None:
        return self._rpc.proc

    @property
    def is_agy_backend(self) -> bool:
        return self._is_agy_backend

    @property
    def active_call_id(self) -> str | None:
        return self._durable_call_id

    @property
    def context_breakdown(self) -> dict[str, Any] | None:
        return dict(self._context_breakdown) if self._context_breakdown is not None else None

    def set_pending_parent_call_id(self, parent_call_id: str | None) -> None:
        """Set a one-shot incoming ``parent_call_id`` consumed by the next RPC turn start."""
        self._pending_parent_call_id = sanitize_call_id(parent_call_id)

    def _root_session_class(self) -> RootSessionClass:
        return infer_root_session_class(
            caller_type="session",
            source=f"session:{self.name}",
            harness_call=self._session_harness_call(),
        )

    @property
    def turn_timeout_seconds(self) -> float:
        """Unified configurable per-session turn timeout shared across chat & agent sessions."""
        raw = self._spec.turn_timeout_seconds
        if raw is not None and float(raw) > 0:
            return float(raw)
        return max(0.05, float(self._cfg.chat_turn_timeout_seconds))

    @property
    def hard_turn_timeout_seconds(self) -> float:
        """Upper hard safety ceiling for auto-aborting genuinely wedged turns."""
        raw = getattr(self._spec, "hard_turn_timeout_seconds", None)
        if raw is not None and float(raw) > 0:
            return float(raw)
        return self.turn_timeout_seconds * DEFAULT_HARD_CEILING_MULTIPLIER

    @property
    def stall_reason(self) -> str | None:
        return self._stall_reason

    @property
    def context_tokens(self) -> int:
        return self._context_tokens

    @property
    def max_context_tokens(self) -> int | None:
        return self._max_context_tokens

    @property
    def lifecycle_state(self) -> SessionLifecycleState:
        return derive_lifecycle_state(
            raw_state=self._rpc.state,
            active=self._rpc.is_active,
            busy=self._rpc.busy,
            enabled=self._spec.enabled,
            last_outcome=self._rpc.last_outcome,
            waiting_on_principal=self._waiting_on_principal,
            stalled=self._stall_reason is not None,
            session_class=SessionKindClass.NAMED_PERSISTENT,
        )

    def mark_stalled(self, reason: str) -> None:
        """Mark this session stalled with an explicit reason and publish an SSE update."""
        self._stall_reason = reason
        self._publish_session_state(reason="stalled")

    def clear_stall(self) -> None:
        """Clear any active stall flag on fresh activity or recovery."""
        if self._stall_reason is not None:
            self._stall_reason = None
            self._publish_session_state(reason="stall_cleared")

    def set_waiting_on_principal(self, waiting: bool) -> None:
        """Mark whether this session is currently blocked waiting on a Principal AP-/AK- request."""
        next_val = bool(waiting)
        if next_val != self._waiting_on_principal:
            self._waiting_on_principal = next_val
            self._publish_session_state(reason="waiting" if next_val else "resumed")

    def touch_turn_activity(self) -> None:
        """Record fresh tool/stream activity during an active turn and clear stale stall flags."""
        self._last_turn_activity_at = datetime.now(timezone.utc)
        self._last_turn_activity_mono = time.monotonic()
        if self._stall_reason is not None:
            self.clear_stall()

    def _enriched_rpc_status(self) -> dict[str, Any]:
        raw = self._rpc_raw_status()
        lc = self.lifecycle_state
        target_id = f"session:{self._spec.name}"
        steerable, steer_target = compute_steerability(
            target_id=target_id,
            enabled=self._spec.enabled,
            raw_state=str(raw.get("state") or ""),
            lifecycle_state=lc,
        )
        raw["lifecycle_state"] = lc.value
        raw["stall_reason"] = self._stall_reason
        raw["context_tokens"] = self._context_tokens
        raw["max_context_tokens"] = self._max_context_tokens
        raw["idle_standby_remaining_seconds"] = raw.get("idle_remaining_s")
        raw["steerable"] = steerable
        raw["steer_target"] = steer_target
        raw["turn_timeout_seconds"] = self.turn_timeout_seconds
        raw["hard_turn_timeout_seconds"] = self.hard_turn_timeout_seconds
        raw["backend"] = "headless-agy" if self._is_agy_backend else "omp-rpc"
        raw["lane"] = "cloud" if self._is_agy_backend else "local"
        raw["active_caller"] = self._active_caller
        raw["active_call_id"] = self._durable_call_id
        raw["root_session_class"] = self._root_session_class()
        raw["context_breakdown"] = self._context_breakdown
        raw["context_reset_count"] = self._context_reset_count
        raw["last_reset_reason"] = self._last_reset_reason
        return raw

    def status(self) -> dict[str, Any]:
        return self._enriched_rpc_status()

    def watchdog_target(self) -> WatchdogTarget:
        """Build a normalized Stage 1 watchdog target snapshot for this session."""
        lc = self.lifecycle_state
        target_id = f"session:{self._spec.name}"
        steerable, steer_target = compute_steerability(
            target_id=target_id,
            enabled=self._spec.enabled,
            raw_state=self._rpc.state,
            lifecycle_state=lc,
        )
        return WatchdogTarget(
            target_id=target_id,
            session_name=self._spec.name,
            session_class=SessionKindClass.NAMED_PERSISTENT,
            lifecycle_state=lc,
            pid=self._rpc._transport.pid,
            busy=self._rpc.busy,
            turn_id=self._live_trace.active_turn_id,
            turn_started_at=self._turn_started_at,
            last_activity_at=self._last_turn_activity_at or self._rpc.last_activity_at,
            turn_timeout_seconds=self.turn_timeout_seconds,
            hard_abort_ceiling_seconds=self.hard_turn_timeout_seconds,
            steerable=steerable,
            steer_target=steer_target,
        )

    def telemetry(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._rpc.telemetry_snapshot(limit=limit)

    def list_turns(self, *, limit: int = 20) -> list[dict[str, Any]]:
        return self._turns.list_turns(limit=limit)

    def get_turn(self, turn_id: str) -> dict[str, Any] | None:
        return self._turns.get(turn_id)

    def record_restart(self) -> None:
        self._rpc.record_restart()

    def set_event_bus(self, event_bus: UiEventBus | None) -> None:
        self._event_bus = event_bus

    def live_trace_snapshot(self) -> dict[str, Any]:
        """Return bounded, redacted, strictly in-memory live trace snapshot for cookie-only UI."""
        status_override = "running" if self._rpc.busy else self._rpc.state
        snap = self._live_trace.snapshot(self.name, status_override=status_override)
        lc = self.lifecycle_state
        steerable, steer_target = compute_steerability(
            target_id=f"session:{self.name}",
            enabled=self._spec.enabled,
            raw_state=self._rpc.state,
            lifecycle_state=lc,
        )
        snap["lifecycle_state"] = lc.value
        snap["stall_reason"] = self._stall_reason
        snap["steerable"] = steerable
        snap["steer_target"] = steer_target
        snap["context_tokens"] = self._context_tokens
        snap["max_context_tokens"] = self._max_context_tokens
        return snap

    def _publish_session_live(self, event: dict[str, Any]) -> None:
        if self._event_bus is None:
            return
        safe_text = redact_trace_preview(str(event.get("text") or ""))
        payload: dict[str, Any] = {
            "session_name": self.name,
            "active_turn_id": self._live_trace.active_turn_id,
            "kind": str(event.get("kind") or ""),
            "text": safe_text,
            "tool_id": event.get("tool_id"),
            "tool_name": event.get("tool_name"),
            "status": event.get("status"),
            "duration_ms": event.get("duration_ms"),
            "ts": event.get("ts"),
        }
        try:
            self._event_bus.publish("session_live", payload)
        except Exception:
            log.debug("Failed to publish session_live SSE event", exc_info=True)

    def _start_live_trace_turn(self, turn_id: str) -> None:
        self._live_tool_starts.clear()
        self._live_tool_names.clear()
        ev = self._live_trace.begin_turn(turn_id)
        self._publish_session_live(ev)

    def _finish_live_trace_turn(
        self,
        status: TurnStatus,
        *,
        duration_ms: int | None = None,
    ) -> None:
        self._live_tool_starts.clear()
        self._live_tool_names.clear()
        ev = self._live_trace.finish_turn(status, duration_ms=duration_ms)
        self._publish_session_live(ev)

    def _observe_live_trace_frame(self, frame: dict[str, Any], *, skip: bool = False) -> None:
        """Capture redacted thinking deltas & tool lifecycle into in-memory ring buffer + SSE."""
        if skip:
            return
        ftype = frame.get("type")
        if ftype == "message_update":
            thinking = extract_thinking_delta(frame)
            if thinking:
                _scrubbed, ev = self._live_trace.record_thinking(thinking)
                if ev is not None:
                    self._publish_session_live(ev)
            return
        if ftype == "tool_execution_start":
            tool_name = str(frame.get("toolName") or "").strip()
            if not tool_name:
                return
            tool_call_id = str(frame.get("toolCallId") or "").strip()
            if not tool_call_id:
                self._live_tool_seq += 1
                tool_call_id = f"tool-{self._live_tool_seq}"
            self._live_tool_starts[tool_call_id] = time.monotonic()
            self._live_tool_names[tool_call_id] = tool_name
            ev = self._live_trace.record_tool_start(
                tool_id=tool_call_id,
                tool_name=tool_name,
                raw_args=frame.get("args"),
            )
            self._publish_session_live(ev)
            return
        if ftype == "tool_execution_update":
            tool_call_id = str(frame.get("toolCallId") or "").strip()
            tool_name = str(
                frame.get("toolName") or self._live_tool_names.get(tool_call_id) or ""
            ).strip()
            if not tool_name:
                return
            if not tool_call_id:
                self._live_tool_seq += 1
                tool_call_id = f"tool-{self._live_tool_seq}"
            ev = self._live_trace.record_tool_update(
                tool_id=tool_call_id,
                tool_name=tool_name,
                raw_partial=frame.get("partialResult"),
            )
            self._publish_session_live(ev)
            return
        if ftype == "tool_execution_end":
            tool_call_id = str(frame.get("toolCallId") or "").strip()
            tool_name = str(
                frame.get("toolName") or self._live_tool_names.pop(tool_call_id, "") or ""
            ).strip()
            if tool_call_id:
                self._live_tool_names.pop(tool_call_id, None)
            started_mono = self._live_tool_starts.pop(tool_call_id, None) if tool_call_id else None
            duration_ms = (
                int(round(max(0.0, (time.monotonic() - started_mono) * 1000.0)))
                if started_mono is not None
                else None
            )
            if not tool_name:
                return
            ev = self._live_trace.record_tool_end(
                tool_id=tool_call_id or tool_name,
                tool_name=tool_name,
                raw_result=frame.get("result"),
                is_error=bool(frame.get("isError")),
                duration_ms=duration_ms,
            )
            self._publish_session_live(ev)

    def _session_file_size_bytes(self) -> int | None:
        sfile = self._rpc.session_file
        if not sfile:
            return None
        try:
            return Path(sfile).stat().st_size
        except OSError:
            return None

    def _session_harness_call(self) -> str:
        bin_name = Path(self._spec.resolved_bin()).name or "omp"
        if self._is_agy_backend:
            return f"{bin_name} --conversation {self._spec.name}"
        return f"{bin_name} --rpc --name {self._spec.name}"

    def _session_title(self) -> str:
        if self._rpc.session_title:
            return self._rpc.session_title
        if self._rpc.session_id:
            try:
                title = read_omp_session_titles().get(self._rpc.session_id)
                if title:
                    return title
            except Exception:
                pass
        return self._spec.name

    def _current_turn_propagation_env(self) -> dict[str, str]:
        """Return sanitized per-turn attribution env vars for ``OmpRpcProcess`` and child hooks."""
        env: dict[str, str] = {}
        clean_id = sanitize_call_id(self._durable_call_id)
        if clean_id:
            env["MYPAI_PARENT_CALL_ID"] = clean_id
        clean_title = sanitize_call_title(self._session_title())
        if clean_title:
            env["MYPAI_CALL_TITLE"] = clean_title
        return env

    def _sync_rpc_turn_propagation(
        self,
        *,
        parent_call_id: str | None,
        call_title: str | None,
    ) -> None:
        clean_id = sanitize_call_id(parent_call_id)
        clean_title = sanitize_call_title(call_title)
        self._active_turn_env.clear()
        if clean_id:
            self._active_turn_env["MYPAI_PARENT_CALL_ID"] = clean_id
        if clean_title:
            self._active_turn_env["MYPAI_CALL_TITLE"] = clean_title
        active_turn = getattr(self._rpc, "_active_turn", None)
        if isinstance(active_turn, dict):
            active_turn["parent_call_id"] = clean_id
            active_turn["call_title"] = clean_title
        _write_turn_context_file(
            self._turn_context_file,
            session_name=self.name,
            parent_call_id=clean_id,
            call_title=clean_title,
        )

    def _remove_turn_context_file(self) -> None:
        try:
            self._turn_context_file.unlink(missing_ok=True)
        except OSError:
            pass

    def _reset_durable_telemetry_state(self) -> None:
        self._durable_call_id = None
        self._durable_parent_call_id = None
        self._durable_root_session_class = None
        self._durable_started_at = None
        self._durable_start_mono = None
        self._durable_input_tokens = 0
        self._durable_cached_tokens = 0
        self._durable_output_tokens = 0
        self._durable_cost_usd = None
        self._durable_model = None
        self._durable_resolved_model = None
        self._durable_metadata = {}
        self._sync_rpc_turn_propagation(parent_call_id=None, call_title=self._session_title())

    async def _begin_durable_turn_telemetry(
        self,
        *,
        turn_id: str | None = None,
        parent_call_id: str | None = None,
        root_session_class: RootSessionClass | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> str:
        """Persist the start of a managed RPC session turn into ``principal_turn_telemetry``."""
        call_id = new_call_id()
        now = datetime.now(timezone.utc)
        pending_parent = self._pending_parent_call_id
        self._pending_parent_call_id = None
        eff_parent = (
            sanitize_call_id(parent_call_id)
            or sanitize_call_id(pending_parent)
            or get_current_parent_call_id()
        )
        eff_root_class = root_session_class or self._root_session_class()
        self._durable_call_id = call_id
        self._durable_parent_call_id = eff_parent
        self._durable_root_session_class = eff_root_class
        self._durable_started_at = now
        self._durable_start_mono = time.monotonic()
        self._durable_input_tokens = 0
        self._durable_cached_tokens = 0
        self._durable_output_tokens = 0
        self._durable_cost_usd = None
        self._durable_model = None
        self._durable_resolved_model = None
        meta = dict(metadata or {})
        meta.setdefault("session", self.name)
        if turn_id:
            meta["turn_id"] = turn_id
        call_title = sanitize_call_title(self._session_title())
        if call_title:
            meta.setdefault("call_title", call_title)
        self._durable_metadata = meta
        self._sync_rpc_turn_propagation(parent_call_id=call_id, call_title=call_title)

        if self._db is None or not hasattr(self._db, "upsert_turn_telemetry"):
            return call_id
        try:
            retention_days = getattr(getattr(self._cfg, "telemetry", None), "retention_days", 30)
            svc = TurnTelemetryService(
                self._db, event_bus=self._event_bus, retention_days=retention_days
            )
            await svc.upsert_turn(
                TurnTelemetryUpsertRequest(
                    call_id=call_id,
                    parent_call_id=eff_parent,
                    root_session_class=eff_root_class,
                    source=f"session:{self.name}",
                    caller_type="session",
                    client_id="agy" if self._is_agy_backend else GATEWAY_ROUTER_CLIENT_ID,
                    lane="cloud" if self._is_agy_backend else "local",
                    runner="headless-agy" if self._is_agy_backend else "omp-rpc",
                    session_id=self._rpc.session_id,
                    title=self._session_title(),
                    harness_call=self._session_harness_call(),
                    session_size_bytes=self._session_file_size_bytes(),
                    status="running",
                    metadata=meta,
                    started_at=now,
                )
            )
        except Exception:
            log.debug("Failed to persist RPC turn telemetry start for %s", self.name, exc_info=True)
        return call_id

    async def fetch_context_breakdown(self, *, timeout_s: float = 1.5) -> dict[str, Any] | None:
        """Query ``omp v19.9.1`` ``get_context_breakdown`` over RPC fail-soft (non-blocking)."""
        if self._is_agy_backend or not self.is_active:
            return None
        self._rpc_seq += 1
        req_id = f"ctx-bd-{self._rpc_seq}"
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending_rpc_responses[req_id] = fut
        try:
            await self._rpc.send_rpc({"id": req_id, "type": "get_context_breakdown"})
            resp = await asyncio.wait_for(fut, timeout=max(0.1, float(timeout_s)))
            if resp.get("success") is True:
                parsed = sanitize_context_breakdown(resp.get("data"))
                if parsed is not None:
                    self._context_breakdown = parsed
                    if self._durable_call_id is not None:
                        self._durable_metadata["context_breakdown"] = parsed
                return parsed
            return None
        except Exception:
            return None
        finally:
            self._pending_rpc_responses.pop(req_id, None)

    def _observe_frame_durable_telemetry(self, frame: dict[str, Any]) -> None:
        """Extract assistant token usage, context breakdown/occupancy, cost, and model info."""
        ftype = frame.get("type")
        if ftype == "response":
            resp_id = frame.get("id")
            if isinstance(resp_id, str) and resp_id in self._pending_rpc_responses:
                fut = self._pending_rpc_responses.pop(resp_id, None)
                if fut is not None and not fut.done():
                    fut.set_result(frame)
            if frame.get("command") == "get_context_breakdown" and frame.get("success") is True:
                parsed_bd = sanitize_context_breakdown(frame.get("data"))
                if parsed_bd is not None:
                    self._context_breakdown = parsed_bd
                    if parsed_bd.get("usedTokens"):
                        self._context_tokens = int(parsed_bd["usedTokens"])
                    if self._durable_call_id is not None:
                        self._durable_metadata["context_breakdown"] = parsed_bd
            return

        if isinstance(frame.get("compactionBoundaries"), Mapping) and self._durable_call_id:
            cb_raw = frame["compactionBoundaries"]
            safe_cb = {
                str(k)[:64]: int(v)
                for k, v in cb_raw.items()
                if isinstance(v, (int, float)) and not isinstance(v, bool)
            }
            if safe_cb:
                self._durable_metadata["compaction_boundaries"] = safe_cb

        usage: dict[str, Any] | None = None
        msg: dict[str, Any] | None = None

        if ftype == "message_end":
            raw_msg = frame.get("message")
            if isinstance(raw_msg, dict) and raw_msg.get("role") == "assistant":
                msg = raw_msg
                raw_usage = raw_msg.get("usage")
                if isinstance(raw_usage, dict):
                    usage = raw_usage
        elif ftype in ("assistant", "result"):
            raw_msg = frame.get("message")
            if isinstance(raw_msg, dict):
                msg = raw_msg
                raw_usage = raw_msg.get("usage")
                if isinstance(raw_usage, dict):
                    usage = raw_usage
            if usage is None and isinstance(frame.get("usage"), dict):
                usage = frame["usage"]

        if msg is not None and self._durable_call_id is not None:
            raw_model = msg.get("model") or frame.get("model")
            if isinstance(raw_model, str) and raw_model.strip():
                self._durable_model = raw_model.strip()
            raw_resolved = msg.get("resolvedModel") or msg.get("resolved_model") or raw_model
            if isinstance(raw_resolved, str) and raw_resolved.strip():
                self._durable_resolved_model = raw_resolved.strip()

        if usage is None:
            return

        inp = int(usage.get("input") or usage.get("inputTokens") or usage.get("input_tokens") or 0)
        cache_read = int(
            usage.get("cacheRead")
            or usage.get("cachedInputTokens")
            or usage.get("cache_read_input_tokens")
            or 0
        )
        cache_write = int(usage.get("cacheWrite") or usage.get("cache_creation_input_tokens") or 0)
        out = int(
            usage.get("output") or usage.get("outputTokens") or usage.get("output_tokens") or 0
        )
        explicit_ctx = usage.get("contextTokens") or usage.get("context_tokens")
        if isinstance(explicit_ctx, (int, float)) and not isinstance(explicit_ctx, bool):
            step_ctx = max(0, int(explicit_ctx))
        else:
            step_ctx = max(0, inp) + max(0, cache_read) + max(0, cache_write) + max(0, out)
        if step_ctx > 0:
            self._context_tokens = step_ctx

        if self._durable_call_id is None:
            return
        self._durable_input_tokens += max(0, inp) + max(0, cache_read) + max(0, cache_write)
        self._durable_cached_tokens += max(0, cache_read)
        self._durable_output_tokens += max(0, out)
        raw_cost = usage.get("cost")
        cost_val: float | None = None
        if isinstance(raw_cost, dict):
            total = raw_cost.get("total")
            if isinstance(total, (int, float)) and not isinstance(total, bool):
                cost_val = float(total)
        elif isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            cost_val = float(raw_cost)
        elif isinstance(usage.get("costUsd"), (int, float)):
            cost_val = float(usage["costUsd"])
        elif isinstance(usage.get("cost_usd"), (int, float)):
            cost_val = float(usage["cost_usd"])
        elif isinstance(frame.get("total_cost_usd"), (int, float)):
            cost_val = float(frame["total_cost_usd"])
        if cost_val is not None and cost_val >= 0.0:
            self._durable_cost_usd = round((self._durable_cost_usd or 0.0) + cost_val, 8)

    async def _finish_durable_turn_telemetry(
        self,
        *,
        status: TurnStatus,
        error_summary: str | None = None,
    ) -> int | None:
        """Persist terminal status, tokens, duration, model, and size into ``principal_turn_telemetry``."""
        call_id = self._durable_call_id
        if call_id is None:
            return None
        # Capture fresh omp v19.9.1 context breakdown fail-soft on completed local RPC turns
        # so /v1/telemetry/roi reports context_breakdown.samples > 0.
        if status == "completed" and not self._is_agy_backend and self.is_active:
            try:
                fetched_bd = await self.fetch_context_breakdown(timeout_s=0.2)
                if fetched_bd is not None:
                    self._durable_metadata["context_breakdown"] = fetched_bd
            except Exception:
                log.debug(
                    "Post-turn context_breakdown fetch skipped for %s", self.name, exc_info=True
                )
        now = datetime.now(timezone.utc)
        start_mono = self._durable_start_mono
        duration_ms = (
            int(round(max(0.0, (time.monotonic() - start_mono) * 1000.0)))
            if start_mono is not None
            else None
        )
        started_at = self._durable_started_at
        parent_call_id = self._durable_parent_call_id
        root_session_class = self._durable_root_session_class or self._root_session_class()
        in_tok = self._durable_input_tokens
        cached_tok = self._durable_cached_tokens
        out_tok = self._durable_output_tokens
        cost_usd = self._durable_cost_usd
        model = self._durable_model
        resolved_model = self._durable_resolved_model or model
        meta = dict(self._durable_metadata)
        if self._context_breakdown is not None and "context_breakdown" not in meta:
            meta["context_breakdown"] = self._context_breakdown
        self._reset_durable_telemetry_state()

        if self._db is None or not hasattr(self._db, "upsert_turn_telemetry"):
            return duration_ms
        try:
            retention_days = getattr(getattr(self._cfg, "telemetry", None), "retention_days", 30)
            svc = TurnTelemetryService(
                self._db, event_bus=self._event_bus, retention_days=retention_days
            )
            await svc.upsert_turn(
                TurnTelemetryUpsertRequest(
                    call_id=call_id,
                    parent_call_id=parent_call_id,
                    root_session_class=root_session_class,
                    source=f"session:{self.name}",
                    caller_type="session",
                    client_id="agy" if self._is_agy_backend else GATEWAY_ROUTER_CLIENT_ID,
                    lane="cloud" if self._is_agy_backend else "local",
                    runner="headless-agy" if self._is_agy_backend else "omp-rpc",
                    model=model,
                    resolved_model=resolved_model,
                    session_id=self._rpc.session_id,
                    title=self._session_title(),
                    harness_call=self._session_harness_call(),
                    session_size_bytes=self._session_file_size_bytes(),
                    status=_map_turn_status_to_telemetry(status),
                    input_tokens=in_tok,
                    cached_input_tokens=cached_tok,
                    output_tokens=out_tok,
                    cost_usd=cost_usd,
                    duration_ms=duration_ms,
                    error_summary=(error_summary[:500] if error_summary else None),
                    metadata=meta,
                    started_at=started_at,
                    finished_at=now,
                )
            )
        except Exception:
            log.debug("Failed to persist RPC turn telemetry end for %s", self.name, exc_info=True)
        return duration_ms

    def _publish_session_state(self, *, reason: str | None = None) -> None:
        if self._event_bus is None:
            return
        lc = self.lifecycle_state.value
        key = (self._rpc.state, self._rpc.is_active, self._rpc.busy, lc, self._stall_reason)
        if key == self._last_published_session_state:
            return
        self._last_published_session_state = key
        payload: dict[str, Any] = {
            "name": self._rpc.name,
            "kind": self._rpc.spec.kind,
            "state": self._rpc.state,
            "lifecycle_state": lc,
            "stall_reason": self._stall_reason,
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

    def _track_bg_task(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.debug("%s background task ended with error: %s", self.name, exc)

        task.add_done_callback(_done)

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._track_bg_task(task)

    async def _cancel_bg_tasks(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()

    def _finish_linked_turns(
        self,
        *,
        status: TurnStatus,
        text: str | None = None,
        error: str | None = None,
    ) -> None:
        for linked_id in self._linked_turn_ids:
            self._turns.finish(linked_id, status=status, text=text, error=error)
        self._linked_turn_ids = []

    async def ensure_running(self) -> dict[str, Any]:
        """Wake the RPC session if currently idle."""
        if self._is_agy_backend:
            ensure_agy_namespace_safe(self._spec.name)
        async with self._lock:
            woke = await self._rpc.ensure_awake()
            if woke:
                self._rpc.reset_idle_timer()
                self._publish_session_state(reason="wake")
            return self.status()

    async def _await_tracked_send(
        self,
        rec: SessionTurnRecord,
        coro_factory: Callable[[], Coroutine[Any, Any, dict[str, Any]]],
        *,
        wait_reply: bool,
        timeout_s: float,
        task_name: str,
    ) -> dict[str, Any]:
        """Run a tracked send task non-wedging and return either full result or running snapshot."""
        task = asyncio.create_task(coro_factory(), name=task_name)
        self._track_bg_task(task)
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

    async def _abort_active_turn_before_close(self, *, reason: str, current_text: str) -> None:
        """Abort an in-flight turn cleanly before EOF shutdown."""
        if self._rpc.busy and self._turn_done is not None and not self._turn_done.done():
            await self.abort()
            wait_s = DEFAULT_SHUTDOWN_ABORT_WAIT_S if reason == "shutdown" else 2.0
            try:
                await asyncio.wait_for(asyncio.shield(self._turn_done), timeout=wait_s)
            except TimeoutError:
                if self._turn_done is not None and not self._turn_done.done():
                    self._turn_done.set_result(
                        {
                            "status": "aborted",
                            "text": current_text,
                            "error": f"Closed ({reason})",
                        }
                    )
        self._remove_turn_context_file()

    def _settle_turn_future(self, payload: dict[str, Any]) -> None:
        if self._turn_done is not None and not self._turn_done.done():
            self._turn_done.set_result(payload)

    def _extract_frame_text_delta(self, frame: dict[str, Any]) -> str | None:
        return extract_text_delta(frame)

    def _extract_frame_assistant_text(self, frame: dict[str, Any]) -> str:
        msg = frame.get("message")
        if isinstance(msg, dict) and msg.get("role") == "assistant":
            return extract_assistant_text(msg.get("content"))
        return ""

    async def abort(self) -> bool:
        """Abort an in-flight RPC turn."""
        if not self.is_active or not self._rpc.busy:
            return False
        self._turn_aborted = True
        self._stall_reason = None
        self._rpc.last_outcome = "aborted"
        try:
            await self._rpc.send_rpc({"type": "abort"})
            self._publish_session_state(reason="abort")
            return True
        except Exception:
            log.debug("Failed to send RPC abort for %s", self.name, exc_info=True)
            return False

    def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
        raise NotImplementedError

    def _handle_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        self._remove_turn_context_file()
        self._on_unexpected_exit(rc, prev_state)

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        self._remove_turn_context_file()
        raise NotImplementedError

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        raise NotImplementedError


__all__ = [
    "AGY_BACKEND_BINS",
    "CURRENT_PARENT_CALL_ID",
    "DEFAULT_CLOSE_EOF_TIMEOUT_S",
    "DEFAULT_CLOSE_TERM_TIMEOUT_S",
    "DEFAULT_HARD_CEILING_MULTIPLIER",
    "DEFAULT_MAX_TRACKED_TURNS",
    "DEFAULT_OPS_MAX_CONTEXT_TOKENS",
    "DEFAULT_SHUTDOWN_ABORT_WAIT_S",
    "DEFAULT_SHUTDOWN_EOF_TIMEOUT_S",
    "DEFAULT_SHUTDOWN_TERM_TIMEOUT_S",
    "GATEWAY_ROUTER_CLIENT_ID",
    "MAX_CALL_TITLE_LEN",
    "MAX_LIVE_TRACE_EVENTS",
    "MAX_LIVE_TRACE_TOOLS",
    "MAX_THINKING_CHUNK_CHARS",
    "MAX_THINKING_TURN_CHARS",
    "MAX_TOOL_ARGS_PREVIEW_CHARS",
    "MAX_TOOL_OUTPUT_PREVIEW_CHARS",
    "MYPAI_TURN_CONTEXT_FILE_ENV",
    "BaseRpcSession",
    "SessionLiveTraceBuffer",
    "SessionTurnRecord",
    "SessionTurnTracker",
    "TurnMode",
    "TurnStatus",
    "bind_agy_backend",
    "bind_fast_shutdown",
    "bind_router_client_id",
    "bind_turn_context_env",
    "build_agy_rpc_command",
    "ensure_agy_namespace_safe",
    "extract_thinking_delta",
    "format_peer_envelope",
    "format_tool_args_preview",
    "format_tool_output_preview",
    "get_current_parent_call_id",
    "is_agy_backend",
    "is_lifeos_mounted_in_namespace",
    "is_private_lifeos_path",
    "normalize_turn_status",
    "parent_call_scope",
    "redact_trace_preview",
    "sanitize_agy_child_env",
    "sanitize_call_title",
    "sanitize_context_breakdown",
    "sanitize_peer_sender",
]
