"""Shared sandbox dispatch, caller telemetry, binary resolution, Dagu context, and NDJSON parsing for MyPAI CLIs."""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, NoReturn

from mypai.defaults import normalize_router_base_url

STOP_REASON_MAP: dict[str, str] = {
    "stop": "end_turn",
    "length": "max_tokens",
    "toolUse": "tool_use",
    "error": "error",
    "aborted": "aborted",
}


@dataclass
class TokenUsage:
    input_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class ParsedOmpResult:
    assistant_text: str
    model_name: str
    stop_reason: str
    found_assistant: bool
    error_message: str
    usage: TokenUsage


@dataclass(frozen=True)
class DaguCliContext:
    """Resolved Dagu workflow provenance metadata for ``--from-dagu`` principal CLIs."""

    dag_name: str
    run_id: str
    step_name: str
    source: str
    idempotency_key: str
    session_id: str
    session_title: str
    callback_url: str


def is_inside_sandbox(env: Mapping[str, str] | None = None) -> bool:
    """Return True when running inside a sandbox-ctl managed sandbox."""
    source = env if env is not None else os.environ
    return bool(source.get("SANDBOX_NAME") or source.get("SANDBOX"))


def find_real_binary(
    name: str,
    *,
    env_override: str | None = None,
    default_path: str | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    """Locate the real underlying binary (e.g. /usr/bin/omp or /usr/bin/agy), skipping ~/.local/bin wrappers."""
    source = env if env is not None else os.environ
    if env_override:
        override = (source.get(env_override) or "").strip()
        if override:
            cand = Path(override).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
            resolved = shutil.which(override, path=source.get("PATH"))
            if resolved:
                return resolved

    local_bin = (Path.home() / ".local" / "bin").resolve()
    raw_path = source.get("PATH", os.defpath)
    filtered_dirs: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).resolve() == local_bin:
                continue
        except OSError:
            pass
        filtered_dirs.append(entry)

    resolved = shutil.which(name, path=os.pathsep.join(filtered_dirs))
    if resolved:
        return resolved

    if default_path:
        cand = Path(default_path)
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)

    raise FileNotFoundError(f"Real binary '{name}' not found (checked {default_path or 'PATH'})")


def find_sandbox_ctl(env: Mapping[str, str] | None = None) -> str:
    """Locate the host sandbox-ctl binary."""
    source = env if env is not None else os.environ
    local_candidate = Path.home() / ".local" / "bin" / "sandbox-ctl"
    if local_candidate.is_file() and os.access(local_candidate, os.X_OK):
        return str(local_candidate)
    resolved = shutil.which("sandbox-ctl", path=source.get("PATH"))
    if resolved:
        return resolved
    raise FileNotFoundError("sandbox-ctl not found in ~/.local/bin or PATH")


def reexec_in_sandbox(
    *,
    sandbox_name: str,
    profile: str | None,
    command: str,
    argv: list[str],
    env: Mapping[str, str] | None = None,
) -> NoReturn:
    """Re-exec the current CLI inside the named sandbox via sandbox-ctl."""
    ctl = find_sandbox_ctl(env)
    cmd = [ctl, "run"]
    if profile:
        cmd.extend(["--profile", profile])
    cmd.extend([sandbox_name, command, *argv])
    os.execv(ctl, cmd)


def infer_caller_type(
    *,
    workflow: bool = False,
    headless: bool = False,
    stdin_is_tty: bool | None = None,
) -> str:
    """Determine canonical MYPAI_CALLER_TYPE (`workflow | interactive-terminal | headless-harness`)."""
    if workflow:
        return "workflow"
    if headless:
        return "headless-harness"
    is_tty = sys.stdin.isatty() if stdin_is_tty is None else stdin_is_tty
    return "interactive-terminal" if is_tty else "headless-harness"


def build_caller_env(
    *,
    harness: str,
    caller_type: str,
    llm: str,
    pid: int | None = None,
) -> dict[str, str]:
    """Return canonical MYPAI_CALLER_{SOURCE,TYPE,LLM} environment variables."""
    actual_pid = os.getpid() if pid is None else pid
    return {
        "MYPAI_CALLER_SOURCE": f"{actual_pid}/{harness}",
        "MYPAI_CALLER_TYPE": caller_type,
        "MYPAI_CALLER_LLM": llm,
    }


def resolve_dagu_cli_context(
    *,
    default_step: str,
    step: str | None = None,
    dag: str | None = None,
    run_id: str | None = None,
    env: Mapping[str, str] | None = None,
) -> DaguCliContext:
    """Resolve canonical Dagu provenance metadata for ``principal-{inform,approval,ask} --from-dagu``."""
    source_env = os.environ if env is None else env
    resolved_dag = (dag or "").strip() or (source_env.get("DAG_NAME") or "").strip() or "workflow"
    resolved_run = (
        (run_id or "").strip() or (source_env.get("DAG_RUN_ID") or "").strip() or "manual"
    )
    resolved_step = (
        (step or "").strip() or (source_env.get("DAG_RUN_STEP_NAME") or "").strip() or default_step
    )
    session_id = (
        source_env.get("MYPAI_SESSION_ID") or ""
    ).strip() or f"workflow:{resolved_dag}:{resolved_run}"
    session_title = (
        source_env.get("MYPAI_SESSION_TITLE") or ""
    ).strip() or f"{resolved_dag} ({resolved_step})"
    return DaguCliContext(
        dag_name=resolved_dag,
        run_id=resolved_run,
        step_name=resolved_step,
        source=f"workflow:{resolved_dag}",
        idempotency_key=f"workflow:{resolved_dag}:{resolved_run}:{resolved_step}",
        session_id=session_id,
        session_title=session_title,
        callback_url=f"dagu://{resolved_dag}/{resolved_run}/{resolved_step}",
    )


def _to_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def _iter_ndjson_dicts(raw_output: str) -> Iterator[dict[str, Any]]:
    """Yield valid top-level JSON objects from line-delimited stdout."""
    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            yield obj


def parse_omp_events(raw_output: str, default_model: str = "") -> ParsedOmpResult:
    """Parse ``omp -p --mode=json`` NDJSON output without double-counting turn/agent summaries."""
    assistant_text = ""
    model_name = default_model
    stop_reason = "end_turn"
    found_assistant = False
    error_message = ""
    usage_totals = TokenUsage()

    message_end_assistants: list[dict[str, Any]] = []
    turn_end_assistants: list[dict[str, Any]] = []
    agent_end_assistants: list[dict[str, Any]] = []

    for event in _iter_ndjson_dicts(raw_output):
        event_type = event.get("type")
        if event_type == "error":
            err_val = event.get("error") or event.get("message") or "Unknown error"
            error_message = str(err_val)
        elif event_type == "message_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                message_end_assistants.append(msg)
        elif event_type == "turn_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                turn_end_assistants.append(msg)
        elif event_type == "agent_end":
            msgs = event.get("messages")
            if isinstance(msgs, list):
                for item in msgs:
                    if isinstance(item, dict) and item.get("role") == "assistant":
                        agent_end_assistants.append(item)

    assistant_messages = message_end_assistants or turn_end_assistants or agent_end_assistants

    for msg in assistant_messages:
        content = msg.get("content", [])
        text_parts: list[str] = []
        if isinstance(content, list):
            for part in content:
                if isinstance(part, dict):
                    if part.get("type") == "text":
                        text_parts.append(str(part.get("text", "")))
                elif isinstance(part, str):
                    text_parts.append(part)
        elif isinstance(content, str):
            text_parts.append(content)

        if text_parts:
            assistant_text = "".join(text_parts)
            found_assistant = True

        usage = msg.get("usage")
        if isinstance(usage, dict):
            usage_totals.input_tokens += _to_nonneg_int(
                usage.get("input", usage.get("inputTokens", 0))
            )
            usage_totals.cache_read_input_tokens += _to_nonneg_int(
                usage.get("cacheRead", usage.get("cacheReadInputTokens", 0))
            )
            usage_totals.cache_creation_input_tokens += _to_nonneg_int(
                usage.get("cacheWrite", usage.get("cacheCreationInputTokens", 0))
            )
            usage_totals.output_tokens += _to_nonneg_int(
                usage.get("output", usage.get("outputTokens", 0))
            )

        prov = msg.get("provider")
        mod = msg.get("model")
        if isinstance(prov, str) and prov and isinstance(mod, str) and mod and "/" not in mod:
            model_name = f"{prov}/{mod}"
        elif isinstance(mod, str) and mod:
            model_name = mod

        sr = msg.get("stopReason")
        if isinstance(sr, str) and sr:
            stop_reason = STOP_REASON_MAP.get(sr, sr)
            if sr in ("error", "aborted"):
                msg_err = msg.get("errorMessage")
                if isinstance(msg_err, str) and msg_err and not error_message:
                    error_message = msg_err

    return ParsedOmpResult(
        assistant_text=assistant_text,
        model_name=model_name,
        stop_reason=stop_reason,
        found_assistant=found_assistant,
        error_message=error_message,
        usage=usage_totals,
    )


def extract_omp_json_text(raw_output: str) -> str:
    """Extract the final assistant text message from ``omp -p --mode=json`` NDJSON output."""
    return parse_omp_events(raw_output, "").assistant_text.strip()


def extract_agy_stream_json_text(raw_output: str) -> str:
    """Extract the final result response from ``agy --output-format stream-json`` NDJSON output."""
    last_text = ""
    for obj in _iter_ndjson_dicts(raw_output):
        if obj.get("event") == "result":
            res = obj.get("result")
            if isinstance(res, dict):
                if isinstance(res.get("response"), str) and res["response"].strip():
                    last_text = res["response"].strip()
                elif res.get("structured_output") is not None:
                    last_text = json.dumps(res["structured_output"], ensure_ascii=False)
        elif obj.get("type") == "result" and isinstance(obj.get("result"), str):
            text = obj["result"].strip()
            if text:
                last_text = text
    return last_text


def extract_agy_stream_json_meta(raw_output: str) -> dict[str, Any]:
    """Best-effort extraction of model and token usage from ``agy --output-format stream-json``."""
    model: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None

    def _as_int(val: Any) -> int | None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        return max(0, int(val))

    for obj in _iter_ndjson_dicts(raw_output):
        containers: list[dict[str, Any]] = [obj]
        for key in ("result", "stats", "usage", "message"):
            sub = obj.get(key)
            if isinstance(sub, dict):
                containers.append(sub)
                for nested in ("usage", "stats", "tokens"):
                    sub2 = sub.get(nested)
                    if isinstance(sub2, dict):
                        containers.append(sub2)
        for item in containers:
            m = item.get("model")
            if isinstance(m, str) and m.strip():
                model = m.strip()
            inp = _as_int(
                item.get("input_tokens")
                if "input_tokens" in item
                else item.get("prompt_tokens", item.get("inputTokens"))
            )
            if inp is not None:
                input_tokens = inp
            cached = _as_int(
                item.get("cached_input_tokens")
                if "cached_input_tokens" in item
                else item.get("cache_read_input_tokens", item.get("cachedTokens"))
            )
            if cached is not None:
                cached_input_tokens = cached
            out = _as_int(
                item.get("output_tokens")
                if "output_tokens" in item
                else item.get("completion_tokens", item.get("outputTokens"))
            )
            if out is not None:
                output_tokens = out

    return {
        "model": model,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
    }


__all__ = [
    "STOP_REASON_MAP",
    "DaguCliContext",
    "ParsedOmpResult",
    "TokenUsage",
    "build_caller_env",
    "extract_agy_stream_json_meta",
    "extract_agy_stream_json_text",
    "extract_omp_json_text",
    "find_real_binary",
    "find_sandbox_ctl",
    "infer_caller_type",
    "is_inside_sandbox",
    "normalize_router_base_url",
    "parse_omp_events",
    "reexec_in_sandbox",
    "resolve_dagu_cli_context",
]
