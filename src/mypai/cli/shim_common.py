"""Shared isolated `omp -p` helpers for `claude-shim`, `codex-shim`, and `omp-call`."""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import shutil
import signal
import subprocess
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from types import FrameType
from typing import Any

from mypai.defaults import DEFAULT_LOCAL_CHAT_MODEL

DEFAULT_MODEL = DEFAULT_LOCAL_CHAT_MODEL
HAIKU_MODEL_ENV = "LIFEOS_TOOLS_HAIKU_MODEL"
_HAIKU_MODEL_RE = re.compile(
    r"^claude-(?:haiku(?:[-.].*)?|[34](?:[.-][a-z0-9]+)*-haiku(?:[-.].*)?)$"
)
_TINY_NON_REASONING_MODELS: frozenset[str] = frozenset({"tiny", "fast"})
# Provider prefixes that must never reach a call from fail-local shims: LifeOS names tiers or
# cross-vendor cloud labels, it does not pick providers. An explicit id is honoured ONLY when its
# prefix is local, so a tier or cloud name can never turn into a network call.
CLOUD_PROVIDERS: frozenset[str] = frozenset(
    {
        "anthropic",
        "openai",
        "google",
        "gemini",
        "deepseek",
        "xai",
        "cohere",
        "mistral",
        "openrouter",
        "bedrock",
        "vertex",
        "azure",
    }
)
DEFAULT_EFFORT = "medium"
MINIMAL_SYSTEM_PROMPT = "Follow the user prompt."
MAX_INLINE_PROMPT_BYTES = 65_536

LIFEOS_ROUTER_CLIENT_ID = "lifeos"
ROUTER_CLIENT_ID_ENV = "MYPAI_ROUTER_CLIENT_ID"

EFFORT_MAP: dict[str, str] = {
    "off": "off",
    "none": "off",
    "0": "off",
    "minimal": "low",
    "min": "low",
    "low": "low",
    "medium": "medium",
    "med": "medium",
    "high": "medium",
    "xhigh": "xhigh",
    "max": "xhigh",
    "highest": "xhigh",
    "auto": "auto",
}

IMAGE_MEDIA_EXT: dict[str, str] = {
    "image/png": ".png",
    "image/jpeg": ".jpg",
    "image/gif": ".gif",
    "image/webp": ".webp",
}

STOP_REASON_MAP: dict[str, str] = {
    "stop": "end_turn",
    "length": "max_tokens",
    "toolUse": "tool_use",
    "error": "error",
    "aborted": "aborted",
}


class ShimError(Exception):
    """Operational error raised by a fail-local CLI shim."""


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


@dataclass
class OmpRunResult:
    returncode: int
    stdout: str
    stderr: str


def is_cloud_provider_prefix(provider: str) -> bool:
    """Return True if *provider* refers to a cloud or cross-vendor prefix."""
    low = provider.strip().lower()
    if not low:
        return True
    if low in CLOUD_PROVIDERS:
        return True
    if low.startswith("cross_vendor"):
        return True
    return any(tok in low for tok in ("openai", "anthropic", "google", "gemini", "deepseek"))


def _is_valid_local_model_id(model_id: str) -> bool:
    """Return True if *model_id* is a non-empty local ``provider/model`` identifier."""
    cleaned = (model_id or "").strip()
    if "/" not in cleaned:
        return False
    provider, model_name = cleaned.split("/", 1)
    if not provider.strip() or not model_name.strip():
        return False
    return not is_cloud_provider_prefix(provider)


def _is_haiku_tier(cli_model: str) -> bool:
    """Return True if *cli_model* requests the Claude haiku / low tier."""
    low = (cli_model or "").strip().lower()
    if not low:
        return False
    if low in ("haiku", "low"):
        return True
    return bool(_HAIKU_MODEL_RE.match(low))


def _is_tiny_non_reasoning_model(model_id: str) -> bool:
    """Return True if *model_id* targets the non-reasoning ``local-tiny`` utility model."""
    leaf = (model_id or "").strip().rsplit("/", 1)[-1].strip().lower()
    if not leaf:
        return False
    return leaf in _TINY_NON_REASONING_MODELS or "nanbeige" in leaf


def resolve_model(
    cli_model: str = "",
    environ: Mapping[str, str] | None = None,
    *,
    tools_disabled: bool = False,
) -> str:
    """Resolve the fail-local model for a shim invocation.

    Order:
    1. Explicit local ``provider/model`` from ``--model`` (e.g. ``llama.cpp/qwen3.6-35B-A3B``).
    2. When *tools_disabled* is True and *cli_model* names a haiku tier, ``$LIFEOS_TOOLS_HAIKU_MODEL``
       if set to a valid local ``provider/model`` (cloud prefixes fail closed).
    3. ``$LIFEOS_TOOLS_MODEL_NAME``, then ``DEFAULT_MODEL``.
    """
    env = os.environ if environ is None else environ
    requested = (cli_model or "").strip()
    if _is_valid_local_model_id(requested):
        return requested
    if tools_disabled and _is_haiku_tier(requested):
        haiku_model = (env.get(HAIKU_MODEL_ENV) or "").strip()
        if _is_valid_local_model_id(haiku_model):
            return haiku_model
    model = (env.get("LIFEOS_TOOLS_MODEL_NAME") or "").strip()
    return model or DEFAULT_MODEL


def resolve_effort(
    cli_effort: str = "",
    environ: Mapping[str, str] | None = None,
    *,
    model: str = "",
) -> str:
    """Resolve omp ``--thinking`` effort from ``$LIFEOS_TOOLS_MODEL_EFFORT`` or CLI effort.

    Non-reasoning ``local-tiny`` utility models (such as ``nanbeige4.3-3b``) always resolve to
    ``"off"`` so ambient ``LIFEOS_TOOLS_MODEL_EFFORT`` never enables thinking tokens on them.
    """
    if _is_tiny_non_reasoning_model(model):
        return "off"
    env = os.environ if environ is None else environ
    raw = (env.get("LIFEOS_TOOLS_MODEL_EFFORT") or cli_effort or DEFAULT_EFFORT).strip().lower()
    return EFFORT_MAP.get(raw, DEFAULT_EFFORT)


def stage_base64_image(
    media_type: str,
    data_b64: str,
    temp_dir: Path,
    index: int,
) -> str:
    """Decode a base64 image payload into *temp_dir* (0600) and return ``@<path>``."""
    ext = IMAGE_MEDIA_EXT.get(media_type.lower())
    if not ext:
        raise ShimError(f"Unsupported inline image media type: {media_type}")
    if not data_b64:
        raise ShimError("Missing base64 image payload")
    try:
        raw_bytes = base64.b64decode(data_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ShimError(f"Invalid base64 image payload: {exc}") from exc
    img_path = temp_dir / f"image_{index}{ext}"
    img_path.write_bytes(raw_bytes)
    img_path.chmod(0o600)
    return f"@{img_path}"


def stage_image_paths(image_paths: Sequence[str]) -> list[str]:
    """Validate local image paths and convert them into omp ``@<abs_path>`` attachment args."""
    attachments: list[str] = []
    for raw in image_paths:
        cleaned = raw.strip()
        if not cleaned:
            continue
        path = Path(cleaned).expanduser().resolve()
        if not path.is_file():
            raise ShimError(f"Image file not found: {path}")
        attachments.append(f"@{path}")
    return attachments


def find_omp_binary(environ: Mapping[str, str] | None = None) -> str | None:
    """Locate the real ``omp`` binary, honoring ``PI_OMP_PATH`` and skipping ``~/.local/bin``."""
    env = os.environ if environ is None else environ
    override = (env.get("PI_OMP_PATH") or "").strip()
    if override:
        cand = Path(override).expanduser()
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
        resolved_override = shutil.which(override, path=env.get("PATH"))
        if resolved_override:
            return resolved_override

    local_bin = (Path.home() / ".local" / "bin").resolve()
    raw_path = env.get("PATH", os.defpath)
    filtered: list[str] = []
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        try:
            if Path(entry).resolve() == local_bin:
                continue
        except OSError:
            pass
        filtered.append(entry)

    resolved = shutil.which("omp", path=os.pathsep.join(filtered))
    if resolved:
        return resolved
    return shutil.which("omp", path=raw_path)


def _to_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def parse_omp_events(raw_output: str, default_model: str) -> ParsedOmpResult:
    """Parse ``omp -p --mode=json`` JSONL output without double-counting turn/agent summaries."""
    assistant_text = ""
    model_name = default_model
    stop_reason = "end_turn"
    found_assistant = False
    error_message = ""
    usage_totals = TokenUsage()

    message_end_assistants: list[dict[str, Any]] = []
    turn_end_assistants: list[dict[str, Any]] = []
    agent_end_assistants: list[dict[str, Any]] = []

    for raw_line in raw_output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue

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


def run_omp(
    cmd: list[str],
    prompt_text: str,
    env: dict[str, str] | None = None,
    *,
    cwd: str | None = None,
) -> OmpRunResult:
    """Invoke ``omp`` with signal forwarding (SIGTERM/SIGINT) and clean child teardown."""
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            cwd=cwd,
        )
    except OSError as exc:
        return OmpRunResult(returncode=127, stdout="", stderr=str(exc))

    received_signal: int | None = None

    def _terminate_child() -> None:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        nonlocal received_signal
        received_signal = signum
        _terminate_child()

    install_signals = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.getsignal(signal.SIGTERM) if install_signals else None
    prev_sigint = signal.getsignal(signal.SIGINT) if install_signals else None
    if install_signals:
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    try:
        stdout, stderr = proc.communicate(input=prompt_text)
    except BaseException:
        _terminate_child()
        raise
    finally:
        if install_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)

    if received_signal is not None:
        return OmpRunResult(
            returncode=128 + received_signal,
            stdout=stdout,
            stderr=stderr or f"Terminated by signal {received_signal}",
        )

    return OmpRunResult(returncode=proc.returncode, stdout=stdout, stderr=stderr)


def build_isolated_omp_command(
    omp_bin: str,
    target_model: str,
    target_effort: str,
    tool_args: list[str],
    prompt_flags: list[str],
    attachment_args: list[str],
    bridge_extension: str | None = None,
    *,
    session_id: str | None = None,
    agent_name: str | None = None,
    cwd: str | None = None,
) -> list[str]:
    """Build the isolated fail-local ``omp -p`` argv shared by shims."""
    args = [
        omp_bin,
        "-p",
        "--no-session",
        "--no-skills",
        "--no-rules",
        "--no-title",
        "--no-judge",
        "--no-spotlight",
        "--only-mcp=local-tools",
        "--no-extensions",
        "--no-context-files",
        "--profile=isolated",
        "--mode=json",
        f"--model={target_model}",
        f"--thinking={target_effort}",
    ]
    if cwd:
        args.extend(["--cwd", cwd])
    if session_id:
        args.append(f"--session-id={session_id}")
    if agent_name:
        args.append(f"--agent-name={agent_name}")
    if bridge_extension:
        # omp honors an explicit -e with --no-extensions, so a caller's opt-in restores hook
        # dispatch for this run alone; skills, rules, context files and session state stay off.
        args += ["-e", bridge_extension]
        if tool_args == ["--no-tools"]:
            # omp refuses --no-tools together with -e: a --no-tools session loads no extensions,
            # so an explicit one would be silently ignored (cli/args.ts). `--tools=` is the same
            # empty built-in surface and pairs with -e; the bridge registers hooks only, no tools.
            tool_args = ["--tools="]
    return [*args, *tool_args, *prompt_flags, *attachment_args]
