"""Fail-silent Antigravity Stop-hook turn telemetry emitter.

Strictly Python stdlib only so bare ``python3`` startup is instant with zero
third-party imports. Aggregates numeric/metadata ``PLANNER_RESPONSE`` counters
from local ``transcript.jsonl`` (never reading or transmitting prompt text,
content, thinking, tool calls, or file paths) and idempotently UPSERTs
``CL-<conversation_id>`` to ``POST /v1/telemetry/turns``.
"""

from __future__ import annotations

import json
import os
import re
import select
import sys
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, TextIO

from mypai.defaults import DEFAULT_GATEWAY_URL

DEFAULT_TIMEOUT_SECONDS = 2.0

_DEFAULT_APP_DATA_DIR = "~/.gemini/antigravity"
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_MAX_STDIN_BYTES = 65536
_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)

PostFn = Callable[[str, Mapping[str, Any], str, float], bool]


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


def resolve_hook_context(
    environ: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
) -> tuple[str, Path] | None:
    """Resolve validated ``(conversation_id, app_data_dir)`` from hook stdin or env."""
    env = os.environ if environ is None else environ
    hook_input = _read_stdin_json(stdin)

    raw_cid = (
        _non_empty_str(hook_input.get("conversation_id"))
        or _non_empty_str(hook_input.get("conversationId"))
        or _non_empty_str(env.get("ANTIGRAVITY_CONVERSATION_ID"))
    )
    if not raw_cid or not is_valid_uuid(raw_cid):
        return None

    raw_dir = (
        _non_empty_str(hook_input.get("app_data_dir"))
        or _non_empty_str(hook_input.get("appDataDir"))
        or _non_empty_str(env.get("ANTIGRAVITY_APP_DATA_DIR"))
        or _DEFAULT_APP_DATA_DIR
    )
    return raw_cid, Path(raw_dir).expanduser()


def transcript_path_for(app_data_dir: Path, conversation_id: str) -> Path:
    """Return the Antigravity ``transcript.jsonl`` path for *conversation_id*."""
    candidate = (
        app_data_dir / "brain" / conversation_id / ".system_generated" / "logs" / "transcript.jsonl"
    )
    if candidate.is_file() or conversation_id.lower() == conversation_id:
        return candidate
    lowered = (
        app_data_dir
        / "brain"
        / conversation_id.lower()
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )
    return lowered if lowered.is_file() else candidate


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


def _non_neg_float(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if float(value) >= 0.0 else None
    return None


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


def build_telemetry_payload(
    *,
    conversation_id: str,
    summary: Mapping[str, Any],
    title: str | None = None,
) -> dict[str, Any]:
    """Build a ``TurnTelemetryUpsertRequest``-compatible JSON payload."""
    clean_title = _non_empty_str(title)
    model_val = summary.get("model")
    return {
        "call_id": f"CL-{conversation_id.lower()}",
        "source": "agy:interactive",
        "caller_type": "interactive-gui",
        "client_id": "agy",
        "lane": "cloud",
        "runner": "agy",
        "model": model_val,
        "resolved_model": model_val,
        "session_id": conversation_id,
        "title": clean_title,
        "harness_call": "agy",
        "session_size_bytes": summary.get("session_size_bytes"),
        "status": "done",
        "input_tokens": summary["input_tokens"],
        "cached_input_tokens": summary["cached_input_tokens"],
        "output_tokens": summary["output_tokens"],
        "cost_usd": summary.get("cost_usd"),
        "duration_ms": summary.get("duration_ms"),
        "metadata": {
            "hook": "Stop",
            "planner_turns": summary["planner_turns"],
        },
        "started_at": summary.get("started_at"),
        "finished_at": summary.get("finished_at"),
    }


def post_turn_telemetry(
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


def run_hook(
    *,
    environ: Mapping[str, str] | None = None,
    stdin: TextIO | None = None,
    post_fn: PostFn | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> int:
    """Execute the Antigravity Stop-hook telemetry flow; always returns ``0``."""
    env = os.environ if environ is None else environ
    if (env.get("AGY_EPHEMERAL") or "").strip() == "1":
        return 0
    if (env.get("MYPAI_AGY_TELEMETRY") or "").strip() == "0":
        return 0
    token = (env.get("PRINCIPAL_GATEWAY_TOKEN") or "").strip()
    if not token:
        return 0

    ctx = resolve_hook_context(environ=env, stdin=stdin)
    if ctx is None:
        return 0
    conversation_id, app_data_dir = ctx

    summary = aggregate_planner_responses(transcript_path_for(app_data_dir, conversation_id))
    if summary is None:
        return 0

    payload = build_telemetry_payload(
        conversation_id=conversation_id,
        summary=summary,
        title=_non_empty_str(env.get("ANTIGRAVITY_CONVERSATION_TITLE")),
    )
    endpoint = f"{resolve_gateway_url(env)}/v1/telemetry/turns"
    sender = post_turn_telemetry if post_fn is None else post_fn
    try:
        sender(endpoint, payload, token, timeout)
    except Exception:
        pass
    return 0


def main() -> int:
    """CLI entrypoint for ``python3 -m mypai.cli.agy_telemetry``."""
    try:
        return run_hook(environ=os.environ, stdin=sys.stdin)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
