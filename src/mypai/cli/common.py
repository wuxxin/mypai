"""Shared sandbox dispatch, caller telemetry, binary resolution, and JSON extraction for MyPAI CLIs."""

from __future__ import annotations

import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any, NoReturn

from mypai.defaults import DEFAULT_ROUTER_BASE_URL


def is_inside_sandbox(env: dict[str, str] | None = None) -> bool:
    """Return True when running inside a sandbox-ctl managed sandbox."""
    source = env if env is not None else os.environ
    return bool(source.get("SANDBOX_NAME") or source.get("SANDBOX"))


def find_real_binary(
    name: str,
    *,
    env_override: str | None = None,
    default_path: str | None = None,
    env: dict[str, str] | None = None,
) -> str:
    """Locate the real underlying binary (e.g. /usr/bin/omp or /usr/bin/agy), skipping ~/.local/bin wrappers."""
    source = env if env is not None else os.environ
    if env_override:
        override = source.get(env_override, "").strip()
        if override:
            cand = Path(override).expanduser()
            if cand.is_file() and os.access(cand, os.X_OK):
                return str(cand)
            resolved = shutil.which(override)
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


def find_sandbox_ctl(env: dict[str, str] | None = None) -> str:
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
    env: dict[str, str] | None = None,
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


def extract_omp_json_text(raw_output: str) -> str:
    """Extract the final assistant text message from `omp -p --mode=json` JSONL output."""
    last_text = ""
    for line in raw_output.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict) or obj.get("type") != "message_end":
            continue
        msg = obj.get("message")
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if isinstance(content, list):
            parts = [
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            ]
            joined = "".join(parts).strip()
            if joined:
                last_text = joined
        elif isinstance(content, str) and content.strip():
            last_text = content.strip()
    return last_text


def extract_agy_stream_json_text(raw_output: str) -> str:
    """Extract the final result response from `agy --output-format stream-json` JSONL output."""
    last_text = ""
    for line in raw_output.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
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


def normalize_router_base_url(raw: str | None = None, *, env: dict[str, str] | None = None) -> str:
    """Normalize a local-router URL so it always ends with ``/v1`` (no trailing slash)."""
    source = os.environ if env is None else env
    candidate = (
        (raw or "").strip()
        or (source.get("LOCAL_ROUTER_BASE_URL") or "").strip()
        or (source.get("OPENAI_BASE_URL") or "").strip()
        or (source.get("LOCAL_ROUTER") or "").strip()
        or DEFAULT_ROUTER_BASE_URL
    ).rstrip("/")
    if not candidate.endswith("/v1"):
        candidate = f"{candidate}/v1"
    return candidate


def extract_agy_stream_json_meta(raw_output: str) -> dict[str, Any]:
    """Best-effort extraction of model and token usage from `agy --output-format stream-json`."""
    model: str | None = None
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None

    def _as_int(val: Any) -> int | None:
        if isinstance(val, bool) or not isinstance(val, (int, float)):
            return None
        return max(0, int(val))

    for line in raw_output.splitlines():
        line = line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(obj, dict):
            continue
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
