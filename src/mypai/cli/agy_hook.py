"""Unified fail-silent Antigravity lifecycle hook (`SessionStart`, `PreInvocation`, `Stop`).

Strictly Python stdlib only so bare ``python3`` startup is instant with zero
third-party imports. Replaces the retired Stop-only ``agy_telemetry`` hook:

- ``SessionStart``: idempotently UPSERTs session root ``CL-<conversation_id>`` with
  ``root_session_class: "interactive-terminal"``, ``status: "running"``,
  ``harness_call: "agy:interactive"``, short non-secret title, and resolved model.
- ``PreInvocation``: refreshes root ``CL-<conversation_id>`` and emits per-turn child
  span ``CL-<conversation_id>-t<N>`` (``parent_call_id="CL-<conversation_id>"``,
  ``root_session_class="interactive-terminal"``) at turn start (gated on
  ``invocationNum == 0`` when provided so multi-tool turns stay fast) while
  recording numeric baseline counters and turn-start timing.
- ``Stop``: aggregates strictly numeric/metadata ``PLANNER_RESPONSE`` counters
  from ``transcriptPath`` (NEVER reading or transmitting prompt text,
  ``lastUserInput``, thinking, tool calls, or file paths), UPSERTs terminal
  status (``"done"`` / ``"error"`` / ``"cancelled"``) on both session root
  ``CL-<conversation_id>`` and per-turn child span ``CL-<conversation_id>-t<N>``,
  and optionally emits a ``low``-urgency ``/v1/informs`` notification when a turn
  exceeded an opt-in threshold (silent by default, ``DEFAULT_LONG_TURN_SECONDS = 0.0``;
  enable via ``MYPAI_AGY_LONG_TURN_SECONDS=<seconds>``) while the Principal is AFK or
  mobile.

Always fails silent (returns ``0``) when ``AGY_EPHEMERAL=1`` or Gateway is
unreachable.
"""

from __future__ import annotations

import json
import os
import re
import select
import sys
import time
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, TextIO

from mypai.defaults import DEFAULT_GATEWAY_URL

DEFAULT_TIMEOUT_SECONDS = 2.0
DEFAULT_LONG_TURN_SECONDS = 0.0
DEFAULT_HEARTBEAT_INTERVAL_SECONDS = 60.0
AGY_ROOT_SESSION_CLASS = "interactive-terminal"

HookEvent = Literal["SessionStart", "PreInvocation", "Stop"]

_DEFAULT_APP_DATA_DIR = "~/.gemini/antigravity"
_DEFAULT_CLI_APP_DATA_DIR = "~/.gemini/antigravity-cli"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_STDIN_BYTES = 65536
_MAX_TITLE_LEN = 120
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

PostFn = Callable[[str, Mapping[str, Any], str, float], bool]
GetJsonFn = Callable[[str, str, float], dict[str, Any] | None]


def is_valid_uuid(value: str | None) -> bool:
    """Return True if *value* is a canonical 8-4-4-4-12 UUID string."""
    if not value:
        return False
    return bool(_UUID_RE.match(value.strip()))


def resolve_gateway_url(environ: Mapping[str, str] | None = None) -> str:
    """Return loopback ``PRINCIPAL_GATEWAY_URL`` or fall back to ``DEFAULT_GATEWAY_URL``."""
    env = os.environ if environ is None else environ
    raw = (env.get("PRINCIPAL_GATEWAY_URL") or "").strip()
    if not raw:
        return DEFAULT_GATEWAY_URL
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return DEFAULT_GATEWAY_URL

    if parsed.scheme.lower() not in ("http", "https"):
        return DEFAULT_GATEWAY_URL
    if parsed.username is not None or parsed.password is not None:
        return DEFAULT_GATEWAY_URL
    if parsed.query or parsed.fragment:
        return DEFAULT_GATEWAY_URL
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return DEFAULT_GATEWAY_URL
    if port is not None and port <= 0:
        return DEFAULT_GATEWAY_URL

    path = parsed.path.rstrip("/")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{path}"


def _read_stdin_json(stdin: TextIO | None) -> dict[str, Any]:
    """Read an optional JSON object from *stdin* without blocking."""
    if stdin is None:
        return {}
    try:
        if stdin.isatty():
            return {}
    except Exception:
        return {}

    raw = ""
    try:
        fd = stdin.fileno()
    except (AttributeError, OSError, ValueError):
        try:
            raw = stdin.read(_MAX_STDIN_BYTES)
        except Exception:
            return {}
    else:
        chunks: list[bytes] = []
        total = 0
        try:
            readable, _, _ = select.select([fd], [], [], 0.05)
            while readable and total < _MAX_STDIN_BYTES:
                chunk = os.read(fd, _MAX_STDIN_BYTES - total)
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
                readable, _, _ = select.select([fd], [], [], 0.0)
        except (OSError, ValueError):
            return {}
        raw = b"".join(chunks).decode("utf-8", errors="replace")

    text = raw.strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except (ValueError, TypeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _non_empty_str(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    return cleaned or None


def _clean_title(value: Any) -> str | None:
    raw = _non_empty_str(value)
    if not raw:
        return None
    collapsed = " ".join(raw.split())[:_MAX_TITLE_LEN]
    return collapsed or None


def _normalize_event(raw: Any) -> HookEvent | None:
    text = _non_empty_str(raw)
    if not text:
        return None
    mapping: dict[str, HookEvent] = {
        "sessionstart": "SessionStart",
        "session_start": "SessionStart",
        "preinvocation": "PreInvocation",
        "pre_invocation": "PreInvocation",
        "stop": "Stop",
    }
    return mapping.get(text.lower())


def _parse_event_arg(argv: Sequence[str] | None) -> HookEvent | None:
    if not argv:
        return None
    items = list(argv)
    for idx, arg in enumerate(items):
        if arg == "--event" and idx + 1 < len(items):
            return _normalize_event(items[idx + 1])
        if arg.startswith("--event="):
            return _normalize_event(arg.split("=", 1)[1])
    return _normalize_event(items[0]) if len(items) == 1 and not items[0].startswith("-") else None


def resolve_hook_context(
    *,
    environ: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    argv: Sequence[str] | None = None,
) -> dict[str, Any] | None:
    """Resolve validated non-secret hook metadata from CLI args, stdin JSON, and env."""
    env = os.environ if environ is None else environ
    hook_input = _read_stdin_json(stdin)

    raw_cid = (
        _non_empty_str(hook_input.get("conversationId"))
        or _non_empty_str(hook_input.get("conversation_id"))
        or _non_empty_str(env.get("ANTIGRAVITY_CONVERSATION_ID"))
    )
    if not raw_cid or not is_valid_uuid(raw_cid):
        return None

    event = (
        _parse_event_arg(argv)
        or _normalize_event(hook_input.get("hookEventName"))
        or _normalize_event(hook_input.get("hook_event_name"))
        or _normalize_event(hook_input.get("event"))
        or "Stop"
    )

    explicit_dir = (
        _non_empty_str(hook_input.get("appDataDir"))
        or _non_empty_str(hook_input.get("app_data_dir"))
        or _non_empty_str(env.get("ANTIGRAVITY_APP_DATA_DIR"))
    )
    app_data_dir = Path(explicit_dir or _DEFAULT_APP_DATA_DIR).expanduser()
    fallback_dirs: tuple[Path, ...] = (
        () if explicit_dir else (Path(_DEFAULT_CLI_APP_DATA_DIR).expanduser(),)
    )

    raw_tx = _non_empty_str(hook_input.get("transcriptPath")) or _non_empty_str(
        hook_input.get("transcript_path")
    )
    transcript_path = (
        Path(raw_tx).expanduser()
        if raw_tx is not None
        else transcript_path_for(app_data_dir, raw_cid, fallback_app_data_dirs=fallback_dirs)
    )

    model = (
        _non_empty_str(hook_input.get("modelName"))
        or _non_empty_str(hook_input.get("model_name"))
        or _non_empty_str(hook_input.get("model"))
        or _non_empty_str(env.get("ANTIGRAVITY_MODEL"))
    )

    # Never read `lastUserInput`, prompts, workspace paths, or tool arguments into title.
    title = (
        _clean_title(env.get("ANTIGRAVITY_CONVERSATION_TITLE"))
        or _clean_title(hook_input.get("conversationTitle"))
        or _clean_title(hook_input.get("title"))
    )

    raw_inv = hook_input.get("invocationNum")
    if raw_inv is None:
        raw_inv = hook_input.get("invocation_num")
    invocation_num: int | None = None
    if isinstance(raw_inv, int) and not isinstance(raw_inv, bool) and raw_inv >= 0:
        invocation_num = raw_inv

    termination_reason = _non_empty_str(hook_input.get("terminationReason")) or _non_empty_str(
        hook_input.get("termination_reason")
    )

    raw_duration_ms = hook_input.get("durationMs")
    if raw_duration_ms is None:
        raw_duration_ms = hook_input.get("duration_ms")
    hook_duration_ms = _non_neg_int(raw_duration_ms) if raw_duration_ms is not None else None

    return {
        "event": event,
        "conversation_id": raw_cid,
        "app_data_dir": app_data_dir,
        "transcript_path": transcript_path,
        "model": model,
        "title": title,
        "invocation_num": invocation_num,
        "termination_reason": termination_reason,
        "hook_duration_ms": hook_duration_ms,
    }


def transcript_path_for(
    app_data_dir: Path,
    conversation_id: str,
    *,
    fallback_app_data_dirs: Sequence[Path] = (),
) -> Path:
    """Return the Antigravity ``transcript.jsonl`` path for *conversation_id*."""
    primary = (
        app_data_dir / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    variants = (
        (conversation_id,)
        if conversation_id.lower() == conversation_id
        else (conversation_id, conversation_id.lower())
    )
    for base_dir in (app_data_dir, *fallback_app_data_dirs):
        for variant in variants:
            candidate = (
                base_dir / "brain" / variant / ".system_generated" / "logs" / "transcript.jsonl"
            )
            if candidate.is_file():
                return candidate
    return primary


def _non_neg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return max(0, value)
    if isinstance(value, float):
        return max(0, int(value))
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.isdigit():
            return int(stripped)
    return 0


def _non_neg_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if float(value) >= 0.0 else None
    return None


def _parse_created_at(value: Any) -> datetime | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def _format_utc(dt: datetime) -> str:
    utc_dt = dt.astimezone(timezone.utc)
    if utc_dt.microsecond:
        return utc_dt.isoformat().replace("+00:00", "Z")
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _extract_planner_metrics(
    row: Mapping[str, Any],
) -> tuple[str | None, int, int, int, float | None, datetime | None]:
    """Extract only model, numeric counters, cost, and timestamp from a PLANNER_RESPONSE row."""
    response_obj = row.get("response")
    response_map: Mapping[str, Any] = response_obj if isinstance(response_obj, Mapping) else {}
    usage_obj = row.get("usage")
    if not isinstance(usage_obj, Mapping):
        usage_obj = response_map.get("usage")
    usage_map: Mapping[str, Any] = usage_obj if isinstance(usage_obj, Mapping) else {}

    model = (
        _non_empty_str(row.get("model"))
        or _non_empty_str(response_map.get("model"))
        or _non_empty_str(usage_map.get("model"))
    )

    raw_input = row.get("input_tokens")
    if raw_input is None:
        raw_input = usage_map.get("input_tokens")

    raw_cached = row.get("cache_read_tokens")
    if raw_cached is None:
        raw_cached = row.get("cached_input_tokens")
    if raw_cached is None:
        raw_cached = usage_map.get("cache_read_tokens")
    if raw_cached is None:
        raw_cached = usage_map.get("cached_input_tokens")

    raw_output = row.get("output_tokens")
    if raw_output is None:
        raw_output = usage_map.get("output_tokens")

    raw_cost = row.get("cost_usd")
    if raw_cost is None:
        raw_cost = usage_map.get("cost_usd")
    if raw_cost is None:
        raw_cost = response_map.get("cost_usd")

    raw_created_at = row.get("created_at")
    if raw_created_at is None:
        raw_created_at = response_map.get("created_at")

    return (
        model,
        _non_neg_int(raw_input),
        _non_neg_int(raw_cached),
        _non_neg_int(raw_output),
        _non_neg_float(raw_cost),
        _parse_created_at(raw_created_at),
    )


def aggregate_planner_responses(transcript_path: Path) -> dict[str, Any] | None:
    """Stream *transcript_path* and aggregate ``PLANNER_RESPONSE`` numeric/metadata fields."""
    if not transcript_path.is_file():
        return None

    planner_turns = 0
    input_tokens = 0
    cached_input_tokens = 0
    output_tokens = 0
    total_cost_usd: float | None = None
    last_model: str | None = None
    first_ts: datetime | None = None
    last_ts: datetime | None = None
    session_size_bytes: int | None = None

    try:
        session_size_bytes = max(0, int(transcript_path.stat().st_size))
        with transcript_path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    row = json.loads(stripped)
                except (ValueError, TypeError):
                    continue
                if not isinstance(row, dict) or row.get("type") != "PLANNER_RESPONSE":
                    continue

                planner_turns += 1
                model, in_tok, cache_tok, out_tok, row_cost, ts = _extract_planner_metrics(row)
                input_tokens += in_tok
                cached_input_tokens += cache_tok
                output_tokens += out_tok
                if row_cost is not None:
                    total_cost_usd = (total_cost_usd or 0.0) + row_cost
                if model:
                    last_model = model
                if ts is not None:
                    if first_ts is None:
                        first_ts = ts
                    last_ts = ts
    except OSError:
        return None

    if planner_turns == 0:
        return None

    duration_ms: int | None = None
    if first_ts is not None and last_ts is not None:
        delta = last_ts - first_ts
        raw_ms = (delta.days * 86400 + delta.seconds) * 1000 + delta.microseconds // 1000
        duration_ms = max(0, raw_ms)

    return {
        "planner_turns": planner_turns,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "cost_usd": round(total_cost_usd, 6) if total_cost_usd is not None else None,
        "session_size_bytes": session_size_bytes,
        "model": last_model,
        "started_at": _format_utc(first_ts) if first_ts is not None else None,
        "finished_at": _format_utc(last_ts) if last_ts is not None else None,
        "duration_ms": duration_ms,
    }


def _turn_state_path(conversation_id: str, environ: Mapping[str, str]) -> Path | None:
    runtime_dir = _non_empty_str(environ.get("XDG_RUNTIME_DIR"))
    if not runtime_dir:
        return None
    return Path(runtime_dir) / "mypai" / "agy-hook" / f"{conversation_id.lower()}.json"


def _read_turn_state(conversation_id: str, environ: Mapping[str, str]) -> dict[str, Any]:
    path = _turn_state_path(conversation_id, environ)
    if path is None or not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _write_turn_state(
    conversation_id: str,
    environ: Mapping[str, str],
    state: Mapping[str, Any],
) -> None:
    path = _turn_state_path(conversation_id, environ)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(dict(state), fh, separators=(",", ":"))
        os.replace(tmp, path)
    except OSError:
        return


def _begin_turn_state(
    conversation_id: str,
    environ: Mapping[str, str],
    now_epoch: float,
    baseline_summary: Mapping[str, Any] | None = None,
) -> int:
    prev = _read_turn_state(conversation_id, environ)
    prev_index = _non_neg_int(prev.get("turn_index"))
    turn_index = prev_index + 1
    base = baseline_summary or {}
    state: dict[str, Any] = {
        "turn_index": turn_index,
        "turn_started_at": now_epoch,
        "last_heartbeat_at": now_epoch,
        "active": True,
        "baseline_planner_turns": _non_neg_int(
            base.get("planner_turns", prev.get("last_planner_turns", 0))
        ),
        "baseline_input_tokens": _non_neg_int(
            base.get("input_tokens", prev.get("last_input_tokens", 0))
        ),
        "baseline_cached_input_tokens": _non_neg_int(
            base.get("cached_input_tokens", prev.get("last_cached_input_tokens", 0))
        ),
        "baseline_output_tokens": _non_neg_int(
            base.get("output_tokens", prev.get("last_output_tokens", 0))
        ),
        "baseline_cost_usd": _non_neg_float(base.get("cost_usd", prev.get("last_cost_usd"))),
        "last_planner_turns": _non_neg_int(
            base.get("planner_turns", prev.get("last_planner_turns", 0))
        ),
        "last_input_tokens": _non_neg_int(
            base.get("input_tokens", prev.get("last_input_tokens", 0))
        ),
        "last_cached_input_tokens": _non_neg_int(
            base.get("cached_input_tokens", prev.get("last_cached_input_tokens", 0))
        ),
        "last_output_tokens": _non_neg_int(
            base.get("output_tokens", prev.get("last_output_tokens", 0))
        ),
        "last_cost_usd": _non_neg_float(base.get("cost_usd", prev.get("last_cost_usd"))),
    }
    _write_turn_state(conversation_id, environ, state)
    return turn_index


def _finish_turn_state(
    conversation_id: str,
    environ: Mapping[str, str],
    now_epoch: float,
    summary: Mapping[str, Any] | None,
) -> tuple[int, int | None, float | None, dict[str, Any]]:
    """Advance per-conversation turn state on Stop and compute per-turn numeric deltas."""
    prev = _read_turn_state(conversation_id, environ)
    was_active = bool(prev.get("active"))
    prev_index = _non_neg_int(prev.get("turn_index"))
    turn_index = prev_index if (was_active and prev_index > 0) else (prev_index + 1)

    started_at_epoch = _non_neg_float(prev.get("turn_started_at")) if was_active else None
    elapsed_ms = (
        max(0, int((now_epoch - started_at_epoch) * 1000)) if started_at_epoch is not None else None
    )

    base_turns = _non_neg_int(
        prev.get("baseline_planner_turns" if was_active else "last_planner_turns", 0)
    )
    base_in = _non_neg_int(
        prev.get("baseline_input_tokens" if was_active else "last_input_tokens", 0)
    )
    base_cached = _non_neg_int(
        prev.get("baseline_cached_input_tokens" if was_active else "last_cached_input_tokens", 0)
    )
    base_out = _non_neg_int(
        prev.get("baseline_output_tokens" if was_active else "last_output_tokens", 0)
    )
    base_cost = _non_neg_float(prev.get("baseline_cost_usd" if was_active else "last_cost_usd"))

    cur = summary or {}
    cur_turns = _non_neg_int(cur.get("planner_turns"))
    cur_in = _non_neg_int(cur.get("input_tokens"))
    cur_cached = _non_neg_int(cur.get("cached_input_tokens"))
    cur_out = _non_neg_int(cur.get("output_tokens"))
    cur_cost = _non_neg_float(cur.get("cost_usd"))

    delta_cost: float | None = None
    if cur_cost is not None:
        delta_cost = round(max(0.0, cur_cost - (base_cost or 0.0)), 6)

    delta_summary: dict[str, Any] = {
        "planner_turns": max(0, cur_turns - base_turns),
        "input_tokens": max(0, cur_in - base_in),
        "cached_input_tokens": max(0, cur_cached - base_cached),
        "output_tokens": max(0, cur_out - base_out),
        "cost_usd": delta_cost,
        "session_size_bytes": cur.get("session_size_bytes"),
        "model": cur.get("model"),
        "started_at": (
            _format_utc(datetime.fromtimestamp(started_at_epoch, tz=timezone.utc))
            if started_at_epoch is not None
            else cur.get("started_at")
        ),
        "finished_at": cur.get("finished_at"),
        "duration_ms": elapsed_ms if elapsed_ms is not None else cur.get("duration_ms"),
    }

    next_state: dict[str, Any] = {
        "turn_index": turn_index,
        "turn_started_at": None,
        "active": False,
        "last_planner_turns": cur_turns if cur else base_turns,
        "last_input_tokens": cur_in if cur else base_in,
        "last_cached_input_tokens": cur_cached if cur else base_cached,
        "last_output_tokens": cur_out if cur else base_out,
        "last_cost_usd": cur_cost if cur_cost is not None else base_cost,
    }
    _write_turn_state(conversation_id, environ, next_state)
    return turn_index, elapsed_ms, started_at_epoch, delta_summary


def root_call_id_for(conversation_id: str) -> str:
    """Return canonical session root call ID ``CL-<conversation_id>``."""
    return f"CL-{conversation_id.lower()}"


def turn_child_call_id_for(conversation_id: str, turn_index: int) -> str:
    """Return canonical per-turn child span call ID ``CL-<conversation_id>-t<N>``."""
    return f"CL-{conversation_id.lower()}-t{max(1, int(turn_index))}"


def _resolve_stop_status(termination_reason: str | None) -> Literal["done", "error", "cancelled"]:
    if not termination_reason:
        return "done"
    upper = termination_reason.strip().upper()
    if upper == "ERROR":
        return "error"
    if upper == "USER_CANCELED":
        return "cancelled"
    return "done"


def _resolve_long_turn_threshold(environ: Mapping[str, str]) -> float:
    if (environ.get("MYPAI_AGY_AFK_INFORM") or "").strip() == "0":
        return 0.0
    raw = (environ.get("MYPAI_AGY_LONG_TURN_SECONDS") or "").strip()
    if not raw:
        return DEFAULT_LONG_TURN_SECONDS
    try:
        val = float(raw)
    except ValueError:
        return DEFAULT_LONG_TURN_SECONDS
    return max(0.0, val)


def build_running_payload(
    *,
    event: Literal["SessionStart", "PreInvocation"],
    conversation_id: str,
    model: str | None = None,
    title: str | None = None,
    invocation_num: int | None = None,
    turn_index: int | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build a ``TurnTelemetryUpsertRequest``-compatible payload for ``SessionStart`` / ``PreInvocation``."""
    ts = _format_utc(now_utc or datetime.now(timezone.utc))
    clean_model = _non_empty_str(model)
    root_cid = root_call_id_for(conversation_id)
    is_child = turn_index is not None and turn_index > 0
    metadata: dict[str, Any] = {"hook": event}
    if invocation_num is not None:
        metadata["invocation_num"] = invocation_num
    if is_child and turn_index is not None:
        metadata["turn_index"] = turn_index
    payload: dict[str, Any] = {
        "call_id": turn_child_call_id_for(conversation_id, turn_index)
        if is_child and turn_index is not None
        else root_cid,
        "parent_call_id": root_cid if is_child else None,
        "root_session_class": AGY_ROOT_SESSION_CLASS,
        "source": "agy:interactive",
        "caller_type": "interactive-gui",
        "client_id": "agy",
        "lane": "cloud",
        "runner": "agy",
        "model": clean_model,
        "resolved_model": clean_model,
        "session_id": conversation_id,
        "title": _clean_title(title),
        "harness_call": "agy:interactive",
        "status": "running",
        "metadata": metadata,
    }
    if event == "SessionStart" or is_child:
        payload["started_at"] = ts
    return payload


def build_stop_payload(
    *,
    conversation_id: str,
    summary: Mapping[str, Any] | None,
    fallback_model: str | None = None,
    title: str | None = None,
    termination_reason: str | None = None,
    turn_duration_ms: int | None = None,
    turn_index: int | None = None,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Build a ``TurnTelemetryUpsertRequest``-compatible JSON payload for ``Stop``."""
    summary_map = summary or {}
    model_val = _non_empty_str(summary_map.get("model")) or _non_empty_str(fallback_model)
    status = _resolve_stop_status(termination_reason)
    root_cid = root_call_id_for(conversation_id)
    is_child = turn_index is not None and turn_index > 0
    summary_duration = summary_map.get("duration_ms")
    if is_child:
        effective_duration_ms = (
            turn_duration_ms
            if turn_duration_ms is not None
            else (summary_duration if isinstance(summary_duration, int) else None)
        )
    else:
        effective_duration_ms = (
            summary_duration
            if isinstance(summary_duration, int) and summary_duration > 0
            else (turn_duration_ms if turn_duration_ms is not None else summary_duration)
        )
    metadata: dict[str, Any] = {
        "hook": "Stop",
        "planner_turns": int(summary_map.get("planner_turns") or 0),
    }
    if is_child and turn_index is not None:
        metadata["turn_index"] = turn_index
    if termination_reason:
        metadata["termination_reason"] = termination_reason
    if turn_duration_ms is not None:
        metadata["turn_duration_ms"] = turn_duration_ms

    finished_at = summary_map.get("finished_at") or _format_utc(
        now_utc or datetime.now(timezone.utc)
    )

    return {
        "call_id": turn_child_call_id_for(conversation_id, turn_index)
        if is_child and turn_index is not None
        else root_cid,
        "parent_call_id": root_cid if is_child else None,
        "root_session_class": AGY_ROOT_SESSION_CLASS,
        "source": "agy:interactive",
        "caller_type": "interactive-gui",
        "client_id": "agy",
        "lane": "cloud",
        "runner": "agy",
        "model": model_val,
        "resolved_model": model_val,
        "session_id": conversation_id,
        "title": _clean_title(title),
        "harness_call": "agy:interactive",
        "session_size_bytes": summary_map.get("session_size_bytes"),
        "status": status,
        "input_tokens": int(summary_map.get("input_tokens") or 0),
        "cached_input_tokens": int(summary_map.get("cached_input_tokens") or 0),
        "output_tokens": int(summary_map.get("output_tokens") or 0),
        "cost_usd": summary_map.get("cost_usd"),
        "duration_ms": effective_duration_ms,
        "metadata": metadata,
        "started_at": summary_map.get("started_at"),
        "finished_at": finished_at,
    }


def is_principal_afk_or_mobile(presence: Mapping[str, Any] | None) -> bool:
    """Return True when the Principal Gateway presence snapshot indicates AFK or mobile."""
    if not isinstance(presence, Mapping) or not presence:
        return False
    routing_mode = str(presence.get("routing_mode") or "").strip().lower()
    if routing_mode == "mobile":
        return True
    preferred = str(presence.get("preferred_channel") or "").strip().lower()
    if preferred == "messenger":
        return True
    inform_target = str(presence.get("inform_target") or "").strip().lower()
    if inform_target == "messenger":
        return True
    if presence.get("desktop_locked") is True:
        return True
    if presence.get("desktop_available") is False:
        return True
    return False


def build_long_turn_inform_payload(
    *,
    conversation_id: str,
    title: str | None,
    model: str | None,
    duration_seconds: float,
    planner_turns: int,
    status: str,
) -> dict[str, Any]:
    """Build a strictly non-secret ``low``-urgency ``/v1/informs`` payload for long AFK turns."""
    clean_title = _clean_title(title)
    rounded_s = max(1, int(round(duration_seconds)))
    parts: list[str] = []
    if clean_title:
        parts.append(clean_title)
    parts.append(f"duration {rounded_s}s")
    if model:
        parts.append(f"model {model}")
    if planner_turns > 0:
        parts.append(f"{planner_turns} planner turns")
    if status != "done":
        parts.append(f"status {status}")

    return {
        "source": "agy:interactive",
        "caller_type": "interactive-gui",
        "llm": "cloud",
        "tier": "info",
        "urgency": "low",
        "title": "Antigravity turn completed",
        "body": " · ".join(parts),
        "session_id": conversation_id,
        "session_title": clean_title,
        "idempotency_key": f"agy-stop:{conversation_id.lower()}:{planner_turns}",
        "metadata": {
            "hook": "Stop",
            "call_id": f"CL-{conversation_id.lower()}",
            "duration_seconds": rounded_s,
            "planner_turns": planner_turns,
            "status": status,
        },
    }


def post_json(
    endpoint: str,
    payload: Mapping[str, Any],
    token: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> bool:
    """POST *payload* to *endpoint* with stdlib ``urllib.request``, failing silently."""
    body = json.dumps(dict(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            resp.read()
        return True
    except Exception:
        return False


def get_json(
    endpoint: str,
    token: str,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """GET JSON from *endpoint* with stdlib ``urllib.request``, failing silently."""
    req = urllib.request.Request(
        endpoint,
        method="GET",
        headers={"Authorization": f"Bearer {token}"},
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read(_MAX_STDIN_BYTES).decode("utf-8", errors="replace")
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except Exception:
        return None


def run_hook(
    *,
    environ: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    argv: Sequence[str] | None = None,
    post_fn: PostFn | None = None,
    get_fn: GetJsonFn | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    now_epoch: float | None = None,
) -> int:
    """Execute the unified Antigravity lifecycle hook; always returns ``0``."""
    env = os.environ if environ is None else environ
    if (env.get("AGY_EPHEMERAL") or "").strip() == "1":
        return 0
    if (env.get("MYPAI_AGY_TELEMETRY") or "").strip() == "0":
        return 0
    if (env.get("MYPAI_AGY_HOOK") or "").strip() == "0":
        return 0
    token = (env.get("MYPAI_GATEWAY_TOKEN") or "").strip()
    if not token:
        return 0

    ctx = resolve_hook_context(environ=env, stdin=stdin, argv=argv)
    if ctx is None:
        return 0

    event: HookEvent = ctx["event"]
    conversation_id: str = ctx["conversation_id"]
    gateway_base = resolve_gateway_url(env)
    telemetry_endpoint = f"{gateway_base}/v1/telemetry/turns"
    sender = post_json if post_fn is None else post_fn
    fetcher = get_json if get_fn is None else get_fn
    cur_epoch = time.time() if now_epoch is None else now_epoch
    cur_utc = datetime.fromtimestamp(cur_epoch, tz=timezone.utc)

    if event == "SessionStart":
        payload = build_running_payload(
            event="SessionStart",
            conversation_id=conversation_id,
            model=ctx["model"],
            title=ctx["title"],
            now_utc=cur_utc,
        )
        try:
            sender(telemetry_endpoint, payload, token, timeout)
        except Exception:
            pass
        return 0

    if event == "PreInvocation":
        inv_num: int | None = ctx["invocation_num"]
        prev_state = _read_turn_state(conversation_id, env)
        # PreInvocation fires before every model call in a turn; emit a coarse heartbeat
        # when >= 60s have elapsed inside a long multi-tool turn so the stale-running
        # reaper never kills active turns, while skipping redundant immediate POSTs.
        if inv_num is not None and inv_num > 0:
            prev_hb = _non_neg_float(prev_state.get("last_heartbeat_at")) or _non_neg_float(
                prev_state.get("turn_started_at")
            )
            active_idx = _non_neg_int(prev_state.get("turn_index"))
            if (
                bool(prev_state.get("active"))
                and prev_hb is not None
                and (cur_epoch - prev_hb) >= DEFAULT_HEARTBEAT_INTERVAL_SECONDS
            ):
                prev_state["last_heartbeat_at"] = cur_epoch
                _write_turn_state(conversation_id, env, prev_state)
                hb_root = build_running_payload(
                    event="PreInvocation",
                    conversation_id=conversation_id,
                    model=ctx["model"],
                    title=ctx["title"],
                    invocation_num=inv_num,
                    now_utc=cur_utc,
                )
                try:
                    sender(telemetry_endpoint, hb_root, token, timeout)
                    if active_idx > 0:
                        hb_child = build_running_payload(
                            event="PreInvocation",
                            conversation_id=conversation_id,
                            model=ctx["model"],
                            title=ctx["title"],
                            invocation_num=inv_num,
                            turn_index=active_idx,
                            now_utc=cur_utc,
                        )
                        sender(telemetry_endpoint, hb_child, token, timeout)
                except Exception:
                    pass
            return 0

        baseline_summary = aggregate_planner_responses(ctx["transcript_path"])
        # If the previous turn was still marked active (e.g. a Stop hook was skipped),
        # close its orphaned child span cleanly before opening the next turn index.
        if bool(prev_state.get("active")) and _non_neg_int(prev_state.get("turn_index")) > 0:
            prev_idx, prev_elapsed_ms, _prev_start, prev_delta = _finish_turn_state(
                conversation_id, env, cur_epoch, baseline_summary
            )
            rollover_child = build_stop_payload(
                conversation_id=conversation_id,
                summary=prev_delta,
                fallback_model=ctx["model"],
                title=ctx["title"],
                termination_reason=None,
                turn_duration_ms=prev_elapsed_ms,
                turn_index=prev_idx,
                now_utc=cur_utc,
            )
            try:
                sender(telemetry_endpoint, rollover_child, token, timeout)
            except Exception:
                pass

        turn_index = _begin_turn_state(conversation_id, env, cur_epoch, baseline_summary)
        root_payload = build_running_payload(
            event="PreInvocation",
            conversation_id=conversation_id,
            model=ctx["model"],
            title=ctx["title"],
            invocation_num=inv_num,
            now_utc=cur_utc,
        )
        child_payload = build_running_payload(
            event="PreInvocation",
            conversation_id=conversation_id,
            model=ctx["model"],
            title=ctx["title"],
            invocation_num=inv_num,
            turn_index=turn_index,
            now_utc=cur_utc,
        )
        try:
            sender(telemetry_endpoint, root_payload, token, timeout)
            sender(telemetry_endpoint, child_payload, token, timeout)
        except Exception:
            pass
        return 0

    # Stop event
    summary = aggregate_planner_responses(ctx["transcript_path"])
    stop_status = _resolve_stop_status(ctx["termination_reason"])
    prev_stop_state = _read_turn_state(conversation_id, env)
    if summary is None and stop_status == "done" and not bool(prev_stop_state.get("active")):
        return 0

    turn_index, turn_elapsed_ms, _turn_started_epoch, delta_summary = _finish_turn_state(
        conversation_id, env, cur_epoch, summary
    )
    if turn_elapsed_ms is None and ctx["hook_duration_ms"] is not None:
        turn_elapsed_ms = int(ctx["hook_duration_ms"])

    payload = build_stop_payload(
        conversation_id=conversation_id,
        summary=summary,
        fallback_model=ctx["model"],
        title=ctx["title"],
        termination_reason=ctx["termination_reason"],
        turn_duration_ms=turn_elapsed_ms,
        now_utc=cur_utc,
    )
    child_payload = build_stop_payload(
        conversation_id=conversation_id,
        summary=delta_summary,
        fallback_model=ctx["model"],
        title=ctx["title"],
        termination_reason=ctx["termination_reason"],
        turn_duration_ms=turn_elapsed_ms,
        turn_index=turn_index,
        now_utc=cur_utc,
    )
    try:
        sender(telemetry_endpoint, payload, token, timeout)
        sender(telemetry_endpoint, child_payload, token, timeout)
    except Exception:
        pass

    # Optional AFK/mobile long-turn low-urgency inform
    threshold_s = _resolve_long_turn_threshold(env)
    effective_ms = (
        turn_elapsed_ms
        if turn_elapsed_ms is not None
        else (payload["duration_ms"] if isinstance(payload.get("duration_ms"), int) else 0)
    )
    duration_s = float(effective_ms) / 1000.0
    if threshold_s > 0.0 and duration_s >= threshold_s and stop_status in ("done", "error"):
        try:
            presence = fetcher(f"{gateway_base}/v1/presence", token, timeout)
            if is_principal_afk_or_mobile(presence):
                inform_payload = build_long_turn_inform_payload(
                    conversation_id=conversation_id,
                    title=payload.get("title"),
                    model=payload.get("resolved_model"),
                    duration_seconds=duration_s,
                    planner_turns=int(payload["metadata"].get("planner_turns") or 0),
                    status=stop_status,
                )
                sender(f"{gateway_base}/v1/informs", inform_payload, token, timeout)
        except Exception:
            pass

    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``python3 -m mypai.cli.agy_hook``."""
    try:
        return run_hook(
            environ=os.environ,
            stdin=sys.stdin,
            argv=sys.argv[1:] if argv is None else argv,
        )
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
