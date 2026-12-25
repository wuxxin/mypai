#!/usr/bin/env python3
"""claude-shim - Claude CLI compatibility shim backed by Oh My Pi (omp)."""

from __future__ import annotations

import json
import math
import os
import re
import signal
import sys
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import FrameType
from typing import Any, Literal

from mypai.cli.common import (
    STOP_REASON_MAP,
    ParsedOmpResult,
    TokenUsage,
    find_real_binary,
    parse_omp_events,
)
from mypai.cli.shim_common import (
    CLOUD_PROVIDERS,
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    EFFORT_MAP,
    HAIKU_MODEL_ENV,
    IMAGE_MEDIA_EXT,
    LIFEOS_ROUTER_CLIENT_ID,
    MAX_INLINE_PROMPT_BYTES,
    MINIMAL_SYSTEM_PROMPT,
    ROUTER_CLIENT_ID_ENV,
    OmpRunResult,
    ShimError,
    _is_haiku_tier,
    build_isolated_omp_command,
    is_cloud_provider_prefix,
    resolve_effort,
    resolve_model,
    run_omp,
    stage_base64_image,
)
from mypai.cli.telemetry import (
    CALLER_TYPE_ENV,
    LIFEOS_HOOK_NAME_ENV,
    PARENT_CALL_ID_ENV,
    TurnTelemetry,
    normalize_hook_name,
    resolve_caller_type,
    resolve_parent_call_id,
    resolve_telemetry_source,
)
from mypai.defaults import DEFAULT_ROUTER_BASE_URL
from mypai.http_clients import (
    CALL_ID_HEADER,
    CLIENT_ID_HEADER,
    PARENT_CALL_ID_HEADER,
    sanitize_call_id,
)

HOOK_MODEL_ENV = "LIFEOS_HOOK_MODEL"

VERSION = "1.0.0"
VERSION_BANNER = f"{VERSION} (claude-shim omp backend)"

TOOL_NAME_MAP: dict[str, str] = {
    "read": "read",
    "bash": "bash",
    "edit": "edit",
    "multiedit": "edit",
    "write": "write",
    "glob": "glob",
    "grep": "grep",
    "ls": "read",
    "webfetch": "read",
    "websearch": "web_search",
    "task": "task",
    "agent": "task",
    "todowrite": "todo",
    "todo": "todo",
    "notebookedit": "notebook",
    "askuserquestion": "ask",
}

# LifeOS expects Claude Code's hook pipeline on calls that produce durable work. omp runs
# every child with extension discovery off, so the bridge is offered per run instead: a
# caller sets LIFEOS_BRIDGE=1 in its spawn environment and the shim appends an explicit
# `-e <bridge>` (omp honors -e even with --no-extensions). Bulk judges and Pulse text calls
# leave the gate unset and keep paying zero hook cost. $LIFEOS_BRIDGE_EXTENSION overrides
# the path; a missing file degrades to isolated, never to a failed call.
BRIDGE_REQUEST_ENV = "LIFEOS_BRIDGE"
BRIDGE_PATH_ENV = "LIFEOS_BRIDGE_EXTENSION"
DEFAULT_BRIDGE_EXTENSION = "~/.omp/agent/extensions/OmpHooksBridge.ts"
TRUTHY_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
FALSY_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})

# Direct fast-path to local-router for tool-less, bridge-less, image-less one-shot calls.
# Avoids spawning `omp -p` (which adds ~350 tokens of coding-agent workspace boilerplate that
# causes local-tiny utility models to hallucinate fake tool calls).
DIRECT_FAST_PATH_ENV = "LIFEOS_CLAUDE_SHIM_DIRECT"
LOCAL_ROUTER_BASE_URL_ENV = "LOCAL_ROUTER_BASE_URL"
DEFAULT_ROUTER_ORIGIN = DEFAULT_ROUTER_BASE_URL.removesuffix("/v1")
DEFAULT_DIRECT_TIMEOUT_SECONDS = 300.0
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

# Claude Code gives every run a session id and its hooks key state files on it. The bridge
# reads OMP_SESSION_ID; without one it reports the literal "omp"/"unknown" and LifeOS writes
# land under STATE/*/unknown.json, so the shim mints a uuid per child.
SESSION_ID_ENV = "OMP_SESSION_ID"

VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-m",
        "--model",
        "--effort",
        "--output-format",
        "--input-format",
        "--system-prompt",
        "--system-prompt-file",
        "--append-system-prompt",
        "--append-system-prompt-file",
        "--tools",
        "--allowedTools",
        "--allowed-tools",
        "--disallowedTools",
        "--disallowed-tools",
        "--setting-sources",
        "--session-id",
        "--session",
        "-s",
        "--resume",
        "-r",
        "--cwd",
        "-C",
        "--add-dir",
        "--project",
        "-d",
        "--config-dir",
        "--permission-mode",
        "--timeout",
        "--max-tokens",
        "--max-turns",
        "--temperature",
        "--profile",
        "--mcp-config",
        "--api-key",
        "--agent",
        "--agent-type",
        "--settings",
        "--fallback-model",
        "--json-schema",
        "--system-prompt-snapshot",
        "--max-budget-usd",
        "--source",
        "--parent-call-id",
    }
)

BOOL_FLAGS: frozenset[str] = frozenset(
    {
        "-p",
        "--print",
        "--exclude-dynamic-system-prompt-sections",
        "--dangerously-skip-permissions",
        "--allow-dangerously-skip-permissions",
        "--continue",
        "-c",
        "--fork-session",
        "--no-session",
        "--no-session-persistence",
        "--verbose",
        "--debug",
        "--strict",
        "--strict-mcp-config",
        "--safe-mode",
        "--restricted",
        "--bare",
        "--replay-user-messages",
        "--include-partial-messages",
    }
)

VALID_OUTPUT_FORMATS: frozenset[str] = frozenset({"json", "text", "stream-json"})
VALID_INPUT_FORMATS: frozenset[str] = frozenset({"text", "stream-json"})


@dataclass
class CliConfig:
    cli_model: str = ""
    cli_effort: str = ""
    output_format: str = "json"
    input_format: str = "text"
    system_prompt: str | None = None
    system_prompt_file: str | None = None
    append_system_prompt: str | None = None
    append_system_prompt_file: str | None = None
    tools_flag: str | None = None
    allowed_tools: list[str] = field(default_factory=list)
    disallowed_tools: list[str] = field(default_factory=list)
    session_id: str = ""
    agent_name: str = ""
    source: str | None = None
    parent_call_id: str | None = None
    max_tokens: int | None = None
    temperature: float | None = None
    timeout_seconds: float | None = None
    validation_errors: list[str] = field(default_factory=list)
    positional_args: list[str] = field(default_factory=list)
    show_help: bool = False
    show_version: bool = False


def usage_text() -> str:
    return """claude-shim - Claude CLI compatibility shim for LifeOS inference via omp

Usage:
  claude [options] [prompt]
  echo "prompt" | claude [options]

Options:
  -p, --print                               Non-interactive print mode
  --model <model>                           Requested model; a local provider id (e.g. llama.cpp/x) is honoured,
                                            tool-less haiku-tier calls use $LIFEOS_TOOLS_HAIKU_MODEL when set,
                                            otherwise $LIFEOS_TOOLS_MODEL_NAME wins
  --effort <effort>                         Thinking effort (overridden by $LIFEOS_TOOLS_MODEL_EFFORT)
  --output-format <json|text|stream-json>   Output format (default: json)
  --input-format <text|stream-json>         Input format (default: text)
  --system-prompt <prompt>                  Inline system prompt
  --system-prompt-file <path>               Path to system prompt file
  --append-system-prompt <prompt>           Append inline text to system prompt
  --append-system-prompt-file <path>        Append file contents to system prompt
  --tools <tools>                           Tool allowlist (empty or "none" disables tools)
  --allowedTools <tools>                    Allowed tools list
  --disallowedTools <tools>                 Disallowed tools list
  --source <str>                            Provenance source label
  --parent-call-id <id>                     Parent turn telemetry call ID
  --max-tokens <int>                        Maximum output tokens (direct fast-path)
  --temperature <float>                     Sampling temperature (direct fast-path)
  --timeout <sec>                           HTTP timeout in seconds (direct fast-path, default: 300)
  -h, --help                                Show this help message and exit
  -v, --version                             Show version and exit

Environment:
  LIFEOS_TOOLS_MODEL_NAME                   Model every call runs on (overrides --model)
  LIFEOS_TOOLS_HAIKU_MODEL                  Optional local provider/model for tool-less haiku-tier calls
                                            (--tools "" or --tools none); cloud prefixes rejected fail-closed
  LIFEOS_TOOLS_MODEL_EFFORT                 Effort override (overrides --effort)
  LIFEOS_CLAUDE_SHIM_DIRECT                 Set to 0/false/no/off to disable the direct local-router fast-path
                                            for tool-less, bridge-less, image-less calls (default: 1)
  LOCAL_ROUTER_BASE_URL                     Loopback base URL for local-router (falls back to OPENAI_BASE_URL)
  LIFEOS_BRIDGE=1                           Load the LifeOS hook bridge for this run (-e);
                                            hooks fire only for calls that opt in
  LIFEOS_BRIDGE_EXTENSION                   Bridge path (default ~/.omp/agent/extensions/OmpHooksBridge.ts)"""


def _apply_value_flag(config: CliConfig, flag: str, value: str) -> None:
    if flag in ("-m", "--model"):
        config.cli_model = value
    elif flag == "--effort":
        config.cli_effort = value
    elif flag == "--output-format":
        config.output_format = value or "json"
    elif flag == "--input-format":
        config.input_format = value or "text"
    elif flag == "--system-prompt":
        config.system_prompt = value
        config.system_prompt_file = None
    elif flag == "--system-prompt-file":
        config.system_prompt_file = value
        config.system_prompt = None
    elif flag == "--append-system-prompt":
        config.append_system_prompt = value
        config.append_system_prompt_file = None
    elif flag == "--append-system-prompt-file":
        config.append_system_prompt_file = value
        config.append_system_prompt = None
    elif flag == "--tools":
        config.tools_flag = value
    elif flag in ("--allowedTools", "--allowed-tools"):
        config.allowed_tools.append(value)
    elif flag in ("--disallowedTools", "--disallowed-tools"):
        config.disallowed_tools.append(value)
    elif flag == "--session-id":
        config.session_id = value.strip()
    elif flag in ("--agent", "--agent-type"):
        config.agent_name = value.strip()
    elif flag == "--source":
        config.source = value.strip() or None
    elif flag == "--parent-call-id":
        config.parent_call_id = value.strip() or None
    elif flag == "--max-tokens":
        raw = value.strip()
        try:
            parsed_int = int(raw)
        except ValueError:
            config.validation_errors.append(
                f"Invalid --max-tokens {value!r}: expected positive integer"
            )
        else:
            if parsed_int <= 0:
                config.validation_errors.append(
                    f"Invalid --max-tokens {value!r}: must be a positive integer"
                )
            else:
                config.max_tokens = parsed_int
    elif flag == "--temperature":
        raw = value.strip()
        try:
            parsed_float = float(raw)
        except ValueError:
            config.validation_errors.append(
                f"Invalid --temperature {value!r}: expected finite float"
            )
        else:
            if not math.isfinite(parsed_float):
                config.validation_errors.append(
                    f"Invalid --temperature {value!r}: expected finite float"
                )
            else:
                config.temperature = parsed_float
    elif flag == "--timeout":
        raw = value.strip()
        try:
            parsed_timeout = float(raw)
        except ValueError:
            config.validation_errors.append(
                f"Invalid --timeout {value!r}: expected positive number"
            )
        else:
            if not math.isfinite(parsed_timeout) or parsed_timeout <= 0:
                config.validation_errors.append(f"Invalid --timeout {value!r}: must be > 0")
            else:
                config.timeout_seconds = parsed_timeout


def parse_args(argv: list[str], *, stdin_is_tty: bool = True) -> CliConfig:
    config = CliConfig()
    i = 0
    total = len(argv)

    while i < total:
        arg = argv[i]
        if arg in ("-h", "--help"):
            config.show_help = True
            i += 1
        elif arg in ("-v", "--version"):
            config.show_version = True
            i += 1
        elif arg == "--":
            config.positional_args.extend(argv[i + 1 :])
            break
        elif arg.startswith("--") and "=" in arg:
            flag, value = arg.split("=", 1)
            if flag in VALUE_FLAGS:
                _apply_value_flag(config, flag, value)
            i += 1
        elif arg in BOOL_FLAGS:
            i += 1
        elif arg in VALUE_FLAGS:
            if i + 1 < total:
                _apply_value_flag(config, arg, argv[i + 1])
                i += 2
            else:
                _apply_value_flag(config, arg, "")
                i += 1
        elif arg.startswith("-"):
            remaining = total - i
            if remaining >= 2 and not argv[i + 1].startswith("-"):
                if remaining > 2 or not stdin_is_tty:
                    i += 2
                else:
                    i += 1
            else:
                i += 1
        else:
            config.positional_args.append(arg)
            i += 1

    return config


def resolve_bridge_extension(
    environ: dict[str, str] | os._Environ[str] | None = None,
) -> str | None:
    """The bridge path to offer this run, or None when the gate is off.

    A missing file degrades to an isolated run rather than failing the call: the caller asked
    for hooks, not for a hard dependency on an installed extension.
    """
    env = os.environ if environ is None else environ
    if (env.get("OMP_BRIDGE_DISABLE") or "").strip().lower() in TRUTHY_VALUES:
        return None
    if (env.get(BRIDGE_REQUEST_ENV) or "").strip().lower() not in TRUTHY_VALUES:
        return None
    raw = (env.get(BRIDGE_PATH_ENV) or DEFAULT_BRIDGE_EXTENSION).strip()
    path = Path(os.path.expanduser(raw))
    return str(path) if path.is_file() else None


def new_session_id() -> str:
    """A Claude-shaped session id for the child, so hook state is attributable."""
    return str(uuid.uuid4())


def resolve_hook_model_override(
    environ: Mapping[str, str] | None = None,
) -> str | None:
    """Resolve optional fail-local ``LIFEOS_HOOK_MODEL`` override (e.g. ``tiny`` -> ``llama.cpp/tiny``)."""
    env = os.environ if environ is None else environ
    raw = (env.get(HOOK_MODEL_ENV) or "").strip()
    if not raw:
        return None
    if "/" in raw:
        prov, leaf = raw.split("/", 1)
        if not prov.strip() or not leaf.strip() or is_cloud_provider_prefix(prov):
            return None
        return f"{prov.strip()}/{leaf.strip()}"
    if is_cloud_provider_prefix(raw):
        return None
    return f"llama.cpp/{raw}"


def child_environment(
    session_id: str,
    environ: dict[str, str] | os._Environ[str] | None = None,
    *,
    call_id: str | None = None,
) -> dict[str, str]:
    """The caller's environment (scrubbed keys stay scrubbed) plus session/router attribution.

    The bridge gate is deliberately NOT inherited. Inference hooks (`PromptProcessing`) call
    `Inference.ts`, which spawns `claude` again; inheriting the gate loads the bridge in every
    nested child, and one 53-char prompt measured 85 SessionStart + 72 Stop dispatches across
    ~85 processes — a self-amplifying queue. One bridged run per caller opt-in; everything it
    spawns stays isolated.
    """
    env = dict(os.environ if environ is None else environ)
    env.pop(BRIDGE_REQUEST_ENV, None)
    env.pop(BRIDGE_PATH_ENV, None)
    env.pop(CALLER_TYPE_ENV, None)
    env[SESSION_ID_ENV] = session_id
    env["OMP_EPHEMERAL"] = "1"
    env[ROUTER_CLIENT_ID_ENV] = LIFEOS_ROUTER_CLIENT_ID
    clean_call_id = sanitize_call_id(call_id)
    if clean_call_id:
        env[PARENT_CALL_ID_ENV] = clean_call_id
    return env


def _split_tool_tokens(spec: str) -> list[str]:
    tokens: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in spec.strip():
        if ch == "(":
            depth += 1
            buf.append(ch)
        elif ch == ")":
            if depth > 0:
                depth -= 1
            buf.append(ch)
        elif depth == 0 and (ch == "," or ch.isspace()):
            if buf:
                tokens.append("".join(buf))
                buf.clear()
        else:
            buf.append(ch)
    if buf:
        tokens.append("".join(buf))
    return tokens


def _is_disabled_tool_spec(spec: str) -> bool:
    cleaned = spec.strip().strip("'\"").strip().lower()
    return cleaned in ("", "none")


def _extract_bare_tool_names(specs: list[str]) -> list[str]:
    mapped: list[str] = []
    seen: set[str] = set()
    for spec in specs:
        if _is_disabled_tool_spec(spec):
            continue
        for token in _split_tool_tokens(spec):
            base = token.split("(", 1)[0].strip().strip("'\"").lower()
            if not base:
                continue
            omp_name = TOOL_NAME_MAP.get(base)
            if omp_name and omp_name not in seen:
                seen.add(omp_name)
                mapped.append(omp_name)
    return mapped


def resolve_tool_args(
    tools_flag: str | None,
    allowed_tools: list[str],
    disallowed_tools: list[str],
) -> list[str]:
    if tools_flag is not None and _is_disabled_tool_spec(tools_flag):
        return ["--no-tools"]

    if allowed_tools:
        enabled = _extract_bare_tool_names(allowed_tools)
        if tools_flag is not None and tools_flag.strip().lower() != "default":
            allowed_base = set(_extract_bare_tool_names([tools_flag]))
            enabled = [t for t in enabled if t in allowed_base]
    elif tools_flag is not None:
        enabled = _extract_bare_tool_names([tools_flag])
    else:
        return ["--no-tools"]

    denied: set[str] = set()
    for spec in disallowed_tools:
        for token in _split_tool_tokens(spec):
            if "(" in token:
                continue
            omp_name = TOOL_NAME_MAP.get(token.strip().strip("'\"").lower())
            if omp_name:
                denied.add(omp_name)

    final_tools = [tool for tool in enabled if tool not in denied]
    if not final_tools:
        return ["--no-tools"]
    return [f"--tools={','.join(final_tools)}"]


def _read_prompt_file(path_str: str, label: str) -> str:
    try:
        return Path(path_str).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ShimError(f"Failed to read {label} '{path_str}': {exc}") from exc


def _write_temp_text(temp_dir: Path, filename: str, content: str) -> Path:
    target = temp_dir / filename
    target.write_text(content, encoding="utf-8")
    target.chmod(0o600)
    return target


def resolve_prompt_flags(
    config: CliConfig,
    temp_dir: Path,
    *,
    tools_disabled: bool = False,
) -> list[str]:
    flags: list[str] = []

    if config.system_prompt_file is not None:
        text = _read_prompt_file(config.system_prompt_file, "system-prompt-file")
        if not text:
            flags.append(f"--system-prompt={MINIMAL_SYSTEM_PROMPT}")
        elif len(text.encode("utf-8")) > MAX_INLINE_PROMPT_BYTES:
            flags.append(f"--system-prompt={config.system_prompt_file}")
        else:
            flags.append(f"--system-prompt={text}")
    elif config.system_prompt is not None:
        if not config.system_prompt:
            flags.append(f"--system-prompt={MINIMAL_SYSTEM_PROMPT}")
        elif len(config.system_prompt.encode("utf-8")) > MAX_INLINE_PROMPT_BYTES:
            sp_file = _write_temp_text(temp_dir, "system-prompt.md", config.system_prompt)
            flags.append(f"--system-prompt={sp_file}")
        else:
            flags.append(f"--system-prompt={config.system_prompt}")
    elif tools_disabled:
        # Tool-less one-shot calls (e.g. haiku -> local-tiny classification/extraction) do not need
        # omp's ~3.3k-token coding-agent system prompt; using the minimal prompt keeps iGPU prefill
        # sub-second and prevents hook/eval timeouts.
        flags.append(f"--system-prompt={MINIMAL_SYSTEM_PROMPT}")

    if config.append_system_prompt_file is not None:
        append_text = _read_prompt_file(
            config.append_system_prompt_file, "append-system-prompt-file"
        )
        if append_text:
            if len(append_text.encode("utf-8")) > MAX_INLINE_PROMPT_BYTES:
                flags.append(f"--append-system-prompt={config.append_system_prompt_file}")
            else:
                flags.append(f"--append-system-prompt={append_text}")
    elif config.append_system_prompt:
        if len(config.append_system_prompt.encode("utf-8")) > MAX_INLINE_PROMPT_BYTES:
            ap_file = _write_temp_text(
                temp_dir, "append-system-prompt.md", config.append_system_prompt
            )
            flags.append(f"--append-system-prompt={ap_file}")
        else:
            flags.append(f"--append-system-prompt={config.append_system_prompt}")

    return flags


def _decode_stream_json_stdin(stdin_text: str, temp_dir: Path) -> tuple[str, list[str]]:
    text_messages: list[str] = []
    attachments: list[str] = []

    for line_no, raw_line in enumerate(stdin_text.splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            event = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ShimError(f"Invalid JSON on stream-json stdin line {line_no}: {exc}") from exc

        if not isinstance(event, dict):
            raise ShimError(f"Expected JSON object on stream-json stdin line {line_no}")

        msg = event.get("message")
        is_user = event.get("type") == "user" or (
            isinstance(msg, dict) and msg.get("role") == "user"
        )
        if not is_user:
            continue

        content: Any = msg.get("content") if isinstance(msg, dict) else event.get("content")
        if isinstance(content, str):
            if content:
                text_messages.append(content)
            continue
        if not isinstance(content, list):
            continue

        line_texts: list[str] = []
        for block in content:
            if isinstance(block, str):
                line_texts.append(block)
                continue
            if not isinstance(block, dict):
                continue

            btype = block.get("type")
            if btype == "text":
                text_val = block.get("text")
                if isinstance(text_val, str) and text_val:
                    line_texts.append(text_val)
            elif btype == "image":
                source = block.get("source")
                if not isinstance(source, dict) or source.get("type") != "base64":
                    raise ShimError("Unsupported image block source in stream-json input")
                media_type = str(source.get("media_type", "")).lower()
                data_val = source.get("data")
                if not isinstance(data_val, str) or not data_val:
                    raise ShimError("Missing base64 image payload in stream-json input")
                attachments.append(
                    stage_base64_image(media_type, data_val, temp_dir, len(attachments))
                )

        if line_texts:
            text_messages.append("".join(line_texts))

    return "\n\n".join(text_messages), attachments


def prepare_prompt(
    config: CliConfig,
    stdin_text: str,
    temp_dir: Path,
) -> tuple[str, list[str]]:
    if config.input_format == "stream-json":
        parsed_stdin, attachments = _decode_stream_json_stdin(stdin_text, temp_dir)
    else:
        parsed_stdin, attachments = stdin_text, []

    positional_prompt = " ".join(config.positional_args)
    if parsed_stdin and positional_prompt:
        prompt_text = f"{parsed_stdin}\n\n{positional_prompt}"
    elif parsed_stdin:
        prompt_text = parsed_stdin
    else:
        prompt_text = positional_prompt

    if not prompt_text.strip() and not attachments:
        raise ShimError("No prompt provided on stdin or positional arguments")

    return prompt_text, attachments


def build_success_envelope(
    parsed: ParsedOmpResult,
    *,
    session_id: str | None = None,
) -> dict[str, Any]:
    envelope: dict[str, Any] = {
        "type": "result",
        "subtype": "success",
        "is_error": False,
        "result": parsed.assistant_text,
        "stop_reason": parsed.stop_reason,
        "usage": {
            "input_tokens": parsed.usage.input_tokens,
            "cache_read_input_tokens": parsed.usage.cache_read_input_tokens,
            "cache_creation_input_tokens": parsed.usage.cache_creation_input_tokens,
            "output_tokens": parsed.usage.output_tokens,
        },
        "modelUsage": {
            parsed.model_name: {
                "inputTokens": parsed.usage.input_tokens,
                "cacheReadInputTokens": parsed.usage.cache_read_input_tokens,
                "cacheCreationInputTokens": parsed.usage.cache_creation_input_tokens,
                "outputTokens": parsed.usage.output_tokens,
            }
        },
    }
    if session_id is not None:
        envelope["session_id"] = session_id
    return envelope


def format_stream_json_success(
    parsed: ParsedOmpResult,
    *,
    session_id: str | None = None,
) -> list[str]:
    sid = session_id or str(uuid.uuid4())
    init_event = {
        "type": "system",
        "subtype": "init",
        "session_id": sid,
        "model": parsed.model_name,
        "apiKeySource": "none",
    }
    assistant_event = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "model": parsed.model_name,
            "content": [{"type": "text", "text": parsed.assistant_text}],
        },
    }
    result_event = build_success_envelope(parsed, session_id=sid)
    return [
        json.dumps(init_event),
        json.dumps(assistant_event),
        json.dumps(result_event),
    ]


def classify_error_status(err: str, *, status_code: int | None = None) -> int:
    """Resolve an HTTP-style ``api_error_status`` for *err* without misclassifying 4xx as 500."""
    if status_code is not None and 100 <= status_code <= 599:
        return status_code
    low = (err or "").lower()
    http_match = re.search(r"\b(?:http|status)\s*[:=]?\s*([45]\d\d)\b", low)
    if http_match:
        return int(http_match.group(1))
    if any(
        needle in low
        for needle in (
            "not found",
            "does not exist",
            "unknown model",
            "no such model",
            "model_not_found",
        )
    ):
        return 404
    if any(
        needle in low
        for needle in (
            "unsupported",
            "invalid",
            "bad request",
            "no prompt provided",
            "missing base64",
            "expected json object",
            "must be",
        )
    ):
        return 400
    if any(needle in low for needle in ("unauthorized", "authentication", "invalid api key")):
        return 401
    if "forbidden" in low:
        return 403
    if any(needle in low for needle in ("rate limit", "too many requests")):
        return 429
    if any(needle in low for needle in ("timed out", "timeout", "deadline exceeded")):
        return 504
    if any(
        needle in low
        for needle in (
            "unreachable",
            "connection refused",
            "service unavailable",
            "failed to reach",
        )
    ):
        return 503
    return 500


def emit_error(
    output_format: str,
    err: str,
    *,
    model_name: str = DEFAULT_MODEL,
    session_id: str | None = None,
    status_code: int | None = None,
) -> int:
    resolved_status = classify_error_status(err, status_code=status_code)
    if output_format == "json":
        envelope = {
            "type": "error",
            "is_error": True,
            "api_error_status": resolved_status,
            "result": err,
            "error": err,
        }
        print(json.dumps(envelope))
    elif output_format == "stream-json":
        sid = session_id or str(uuid.uuid4())
        init_event = {
            "type": "system",
            "subtype": "init",
            "session_id": sid,
            "model": model_name,
            "apiKeySource": "none",
        }
        result_event = {
            "type": "result",
            "subtype": "error_during_execution",
            "session_id": sid,
            "is_error": True,
            "api_error_status": resolved_status,
            "result": err,
            "error": err,
        }
        print(json.dumps(init_event))
        print(json.dumps(result_event))
    else:
        print(err, file=sys.stderr)
    return 1


class _SignalTerminated(BaseException):
    """Raised by the main-thread signal handler to interrupt direct HTTP calls cleanly."""

    def __init__(self, signum: int) -> None:
        super().__init__(f"Terminated by signal {signum}")
        self.signum = signum


@dataclass
class DirectRunResult:
    parsed: ParsedOmpResult
    ok: bool
    status_code: int
    cancelled: bool = False
    error_message: str = ""


def is_direct_fast_path_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Return True unless ``LIFEOS_CLAUDE_SHIM_DIRECT`` is explicitly disabled."""
    env = os.environ if environ is None else environ
    return (env.get(DIRECT_FAST_PATH_ENV, "1") or "").strip().lower() not in FALSY_VALUES


def should_use_direct_fast_path(
    *,
    tool_args: list[str],
    bridge_extension: str | None,
    attachment_args: list[str],
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Return True when the call can hit local-router directly without spawning ``omp``."""
    return (
        tool_args == ["--no-tools"]
        and bridge_extension is None
        and not attachment_args
        and is_direct_fast_path_enabled(environ)
    )


def resolve_local_router_url(environ: Mapping[str, str] | None = None) -> str:
    """Return loopback ``LOCAL_ROUTER_BASE_URL`` (or ``OPENAI_BASE_URL``) without trailing ``/v1``."""
    env = os.environ if environ is None else environ
    raw = (env.get(LOCAL_ROUTER_BASE_URL_ENV) or env.get("OPENAI_BASE_URL") or "").strip()
    if not raw:
        return DEFAULT_ROUTER_ORIGIN
    try:
        parsed = urllib.parse.urlsplit(raw)
        port = parsed.port
    except ValueError:
        return DEFAULT_ROUTER_ORIGIN

    if parsed.scheme.lower() not in ("http", "https"):
        return DEFAULT_ROUTER_ORIGIN
    if parsed.username is not None or parsed.password is not None:
        return DEFAULT_ROUTER_ORIGIN
    if parsed.query or parsed.fragment:
        return DEFAULT_ROUTER_ORIGIN
    host = (parsed.hostname or "").lower()
    if host not in _LOOPBACK_HOSTS:
        return DEFAULT_ROUTER_ORIGIN
    if port is not None and port <= 0:
        return DEFAULT_ROUTER_ORIGIN

    path = parsed.path.rstrip("/")
    if path.endswith("/v1"):
        path = path[:-3].rstrip("/")
    return f"{parsed.scheme.lower()}://{parsed.netloc}{path}"


def strip_local_provider_prefix(model_id: str) -> str:
    """Strip a local ``provider/`` prefix for the OpenAI wire ``model`` field."""
    cleaned = (model_id or "").strip()
    if "/" in cleaned:
        _, leaf = cleaned.split("/", 1)
        if leaf.strip():
            return leaf.strip()
    return cleaned


def resolve_direct_system_prompt(config: CliConfig) -> str:
    """Assemble the clean system message for direct fast-path calls (zero workspace boilerplate)."""
    if config.system_prompt_file is not None:
        text = _read_prompt_file(config.system_prompt_file, "system-prompt-file")
        base = text if text else MINIMAL_SYSTEM_PROMPT
    elif config.system_prompt is not None:
        base = config.system_prompt if config.system_prompt else MINIMAL_SYSTEM_PROMPT
    else:
        base = MINIMAL_SYSTEM_PROMPT

    if config.append_system_prompt_file is not None:
        append_text = _read_prompt_file(
            config.append_system_prompt_file, "append-system-prompt-file"
        )
    elif config.append_system_prompt:
        append_text = config.append_system_prompt
    else:
        append_text = ""

    return f"{base}\n\n{append_text}" if append_text else base


def _to_nonneg_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def parse_chat_completion_response(payload: Any, canonical_model: str) -> ParsedOmpResult:
    """Parse an OpenAI ``chat.completions`` JSON object into ``ParsedOmpResult``."""
    if not isinstance(payload, dict):
        return ParsedOmpResult(
            assistant_text="",
            model_name=canonical_model,
            stop_reason="error",
            found_assistant=False,
            error_message="Local router returned unexpected non-object JSON response",
            usage=TokenUsage(),
        )

    usage = TokenUsage()
    raw_usage = payload.get("usage")
    if isinstance(raw_usage, dict):
        details = raw_usage.get("prompt_tokens_details")
        cached = 0
        if isinstance(details, dict):
            cached = _to_nonneg_int(details.get("cached_tokens", 0))
        if cached == 0:
            cached = _to_nonneg_int(
                raw_usage.get("cached_tokens", raw_usage.get("cache_read_input_tokens", 0))
            )
        usage.input_tokens = _to_nonneg_int(
            raw_usage.get("prompt_tokens", raw_usage.get("input_tokens", 0))
        )
        usage.cache_read_input_tokens = cached
        usage.cache_creation_input_tokens = _to_nonneg_int(
            raw_usage.get("cache_creation_input_tokens", 0)
        )
        usage.output_tokens = _to_nonneg_int(
            raw_usage.get("completion_tokens", raw_usage.get("output_tokens", 0))
        )

    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ParsedOmpResult(
            assistant_text="",
            model_name=canonical_model,
            stop_reason="error",
            found_assistant=False,
            error_message="Local router response missing choices",
            usage=usage,
        )

    choice = choices[0]
    msg = choice.get("message")
    assistant_text = ""
    found_assistant = False
    if isinstance(msg, dict):
        content = msg.get("content")
        if isinstance(content, str):
            assistant_text = content
            found_assistant = True
        elif isinstance(content, list):
            parts = [
                str(part.get("text", ""))
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            ]
            if parts:
                assistant_text = "".join(parts)
                found_assistant = True

    raw_finish = choice.get("finish_reason")
    if isinstance(raw_finish, str) and raw_finish:
        if raw_finish == "tool_calls":
            stop_reason = "tool_use"
        else:
            stop_reason = STOP_REASON_MAP.get(raw_finish, raw_finish)
    else:
        stop_reason = "end_turn"

    return ParsedOmpResult(
        assistant_text=assistant_text,
        model_name=canonical_model,
        stop_reason=stop_reason,
        found_assistant=found_assistant,
        error_message="",
        usage=usage,
    )


def _extract_http_error_detail(raw_body: str, fallback_reason: str) -> str:
    text = raw_body.strip()
    if text:
        try:
            parsed = json.loads(text)
        except ValueError:
            return text[:300]
        if isinstance(parsed, dict):
            err_obj = parsed.get("error")
            if isinstance(err_obj, dict):
                msg = err_obj.get("message")
                if isinstance(msg, str) and msg.strip():
                    return msg.strip()[:300]
            elif isinstance(err_obj, str) and err_obj.strip():
                return err_obj.strip()[:300]
            detail = parsed.get("detail")
            if isinstance(detail, str) and detail.strip():
                return detail.strip()[:300]
        return text[:300]
    return fallback_reason or "HTTP error"


def run_direct_router(
    *,
    target_model: str,
    target_effort: str,
    system_prompt: str,
    prompt_text: str,
    max_tokens: int | None = None,
    temperature: float | None = None,
    timeout_seconds: float | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> DirectRunResult:
    """Invoke local-router ``/v1/chat/completions`` directly via stdlib urllib (no proxy, loopback-only)."""
    router_base = resolve_local_router_url(environ)
    endpoint = f"{router_base}/v1/chat/completions"
    effective_timeout = (
        timeout_seconds if timeout_seconds is not None else DEFAULT_DIRECT_TIMEOUT_SECONDS
    )

    body: dict[str, Any] = {
        "model": strip_local_provider_prefix(target_model),
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt_text},
        ],
    }
    if target_effort == "off":
        body["reasoning_budget"] = 0
        body["chat_template_kwargs"] = {"enable_thinking": False}
    if max_tokens is not None:
        body["max_tokens"] = max_tokens
    if temperature is not None:
        body["temperature"] = temperature

    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        CLIENT_ID_HEADER: LIFEOS_ROUTER_CLIENT_ID,
    }
    clean_call_id = sanitize_call_id(call_id)
    if clean_call_id:
        headers[CALL_ID_HEADER] = clean_call_id
    resolved_parent = resolve_parent_call_id(parent_call_id, environ=environ)
    if resolved_parent:
        headers[PARENT_CALL_ID_HEADER] = resolved_parent

    raw_body = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(endpoint, data=raw_body, method="POST", headers=headers)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    empty_error = ParsedOmpResult(
        assistant_text="",
        model_name=target_model,
        stop_reason="error",
        found_assistant=False,
        error_message="",
        usage=TokenUsage(),
    )

    def _on_signal(signum: int, _frame: FrameType | None) -> None:
        raise _SignalTerminated(signum)

    install_signals = threading.current_thread() is threading.main_thread()
    prev_sigterm = signal.getsignal(signal.SIGTERM) if install_signals else None
    prev_sigint = signal.getsignal(signal.SIGINT) if install_signals else None
    if install_signals:
        signal.signal(signal.SIGTERM, _on_signal)
        signal.signal(signal.SIGINT, _on_signal)

    try:
        with opener.open(req, timeout=effective_timeout) as resp:
            resp_bytes = resp.read()
        data = json.loads(resp_bytes.decode("utf-8", errors="replace"))
    except _SignalTerminated as sig:
        msg = f"Terminated by signal {sig.signum}"
        return DirectRunResult(
            parsed=ParsedOmpResult(
                assistant_text="",
                model_name=target_model,
                stop_reason="aborted",
                found_assistant=False,
                error_message=msg,
                usage=TokenUsage(),
            ),
            ok=False,
            status_code=499,
            cancelled=True,
            error_message=msg,
        )
    except urllib.error.HTTPError as exc:
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            err_body = ""
        detail = _extract_http_error_detail(err_body, str(exc.reason))
        msg = f"Local router returned HTTP {exc.code}: {detail}"
        empty_error.error_message = msg
        return DirectRunResult(
            parsed=empty_error,
            ok=False,
            status_code=int(exc.code),
            error_message=msg,
        )
    except TimeoutError as exc:
        msg = f"Local router request timed out after {effective_timeout:g}s: {exc}"
        empty_error.error_message = msg
        return DirectRunResult(
            parsed=empty_error,
            ok=False,
            status_code=504,
            error_message=msg,
        )
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, TimeoutError):
            msg = f"Local router request timed out after {effective_timeout:g}s: {exc.reason}"
            code = 504
        else:
            msg = f"Failed to reach local router ({endpoint}): {exc.reason}"
            code = 503
        empty_error.error_message = msg
        return DirectRunResult(
            parsed=empty_error,
            ok=False,
            status_code=code,
            error_message=msg,
        )
    except (ValueError, json.JSONDecodeError) as exc:
        msg = f"Local router returned invalid JSON: {exc}"
        empty_error.error_message = msg
        return DirectRunResult(
            parsed=empty_error,
            ok=False,
            status_code=502,
            error_message=msg,
        )
    finally:
        if install_signals:
            signal.signal(signal.SIGTERM, prev_sigterm)
            signal.signal(signal.SIGINT, prev_sigint)

    parsed = parse_chat_completion_response(data, target_model)
    if parsed.stop_reason == "error" or (not parsed.found_assistant and not parsed.assistant_text):
        msg = parsed.error_message or "Local router returned empty assistant response"
        return DirectRunResult(
            parsed=parsed,
            ok=False,
            status_code=502,
            error_message=msg,
        )
    return DirectRunResult(parsed=parsed, ok=True, status_code=200)


def build_omp_command(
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
) -> list[str]:
    return build_isolated_omp_command(
        omp_bin,
        target_model,
        target_effort,
        tool_args,
        prompt_flags,
        attachment_args,
        bridge_extension,
        session_id=session_id,
        agent_name=agent_name,
    )


def main(argv: list[str] | None = None) -> int:
    raw_argv = sys.argv[1:] if argv is None else argv
    stdin_is_tty = sys.stdin.isatty()
    config = parse_args(raw_argv, stdin_is_tty=stdin_is_tty)

    if config.show_help:
        print(usage_text())
        return 0

    if config.show_version:
        print(VERSION_BANNER)
        return 0

    if config.output_format not in VALID_OUTPUT_FORMATS:
        return emit_error(
            "text",
            f"Unsupported --output-format: {config.output_format}",
            status_code=400,
        )

    if config.input_format not in VALID_INPUT_FORMATS:
        return emit_error(
            config.output_format,
            f"Unsupported --input-format: {config.input_format}",
            status_code=400,
        )

    if config.validation_errors:
        return emit_error(
            config.output_format,
            config.validation_errors[0],
            status_code=400,
        )

    tools_disabled = config.tools_flag is not None and _is_disabled_tool_spec(config.tools_flag)
    hook_model_override = resolve_hook_model_override(os.environ)
    target_model = hook_model_override or resolve_model(
        config.cli_model, tools_disabled=tools_disabled
    )
    target_effort = resolve_effort(config.cli_effort, model=target_model)
    tool_args = resolve_tool_args(config.tools_flag, config.allowed_tools, config.disallowed_tools)
    bridge_extension = resolve_bridge_extension()

    stdin_text = "" if stdin_is_tty else sys.stdin.read()
    sid = config.session_id or new_session_id()
    caller_type = resolve_caller_type(
        environ=os.environ,
        allow_gui=False,
        stdin_is_tty=stdin_is_tty,
    )
    source = resolve_telemetry_source(config.source, runner="claude-shim", environ=os.environ)
    hook_label = normalize_hook_name(os.environ.get(LIFEOS_HOOK_NAME_ENV))
    telemetry = TurnTelemetry(
        runner="claude-shim",
        lane="local",
        source=source,
        parent_call_id=config.parent_call_id,
        caller_type=caller_type,
        allow_gui_caller_type=False,
        client_id=LIFEOS_ROUTER_CLIENT_ID,
        model=target_model,
        session_id=sid,
        metadata={
            "requested_model": config.cli_model or None,
            "effort": target_effort,
            "agent_name": config.agent_name or None,
            **({"hook_name": hook_label} if hook_label else {}),
        },
    )

    telemetry_started = False
    telemetry_finished = False
    try:
        with tempfile.TemporaryDirectory(prefix="claude-shim-") as tmp:
            temp_dir = Path(tmp)
            prompt_text, attachment_args = prepare_prompt(config, stdin_text, temp_dir)
            use_direct = should_use_direct_fast_path(
                tool_args=tool_args,
                bridge_extension=bridge_extension,
                attachment_args=attachment_args,
            )

            if use_direct:
                direct_system_prompt = resolve_direct_system_prompt(config)
                telemetry.metadata["transport"] = "direct"
                telemetry.start()
                telemetry_started = True
                direct_res = run_direct_router(
                    target_model=target_model,
                    target_effort=target_effort,
                    system_prompt=direct_system_prompt,
                    prompt_text=prompt_text,
                    max_tokens=config.max_tokens,
                    temperature=config.temperature,
                    timeout_seconds=config.timeout_seconds,
                    call_id=telemetry.call_id,
                    parent_call_id=telemetry.parent_call_id,
                )
                parsed = direct_res.parsed
                failed = (
                    not direct_res.ok
                    or parsed.stop_reason in ("error", "aborted")
                    or (not parsed.found_assistant and not parsed.assistant_text)
                )
                if failed:
                    err = (
                        direct_res.error_message
                        or parsed.error_message
                        or "Local router returned empty assistant response"
                    )
                    status: Literal["error", "cancelled"] = (
                        "cancelled"
                        if direct_res.cancelled or parsed.stop_reason == "aborted"
                        else "error"
                    )
                    err_status = (
                        direct_res.status_code
                        if not direct_res.ok
                        else (499 if status == "cancelled" else 502)
                    )
                    telemetry.finish(
                        status=status,
                        model=parsed.model_name,
                        input_tokens=parsed.usage.input_tokens,
                        cached_input_tokens=parsed.usage.cache_read_input_tokens,
                        output_tokens=parsed.usage.output_tokens,
                        error_summary=err,
                    )
                    telemetry_finished = True
                    return emit_error(
                        config.output_format,
                        err,
                        model_name=parsed.model_name,
                        session_id=sid,
                        status_code=err_status,
                    )
            else:
                prompt_flags = resolve_prompt_flags(config, temp_dir, tools_disabled=tools_disabled)
                try:
                    omp_bin = find_real_binary(
                        "omp", env_override="PI_OMP_PATH", default_path="/usr/bin/omp"
                    )
                except FileNotFoundError:
                    return emit_error(
                        config.output_format,
                        "omp executable not found on PATH",
                        model_name=target_model,
                        session_id=sid,
                        status_code=500,
                    )
                # Opt-in hook bridge + a session id unified across omp (--session-id) and bridge env.
                child_env = child_environment(sid, call_id=telemetry.call_id)
                cmd = build_omp_command(
                    omp_bin,
                    target_model,
                    target_effort,
                    tool_args,
                    prompt_flags,
                    attachment_args,
                    bridge_extension,
                    session_id=sid,
                    agent_name=config.agent_name or None,
                )
                telemetry.metadata["transport"] = "omp"
                telemetry.start()
                telemetry_started = True
                run_res = run_omp(cmd, prompt_text, child_env)
                parsed = parse_omp_events(run_res.stdout, target_model)
                stderr_text = run_res.stderr.strip()

                failed = (
                    run_res.returncode != 0
                    or parsed.stop_reason in ("error", "aborted")
                    or (not parsed.found_assistant and not parsed.assistant_text)
                )
                if failed:
                    err = (
                        parsed.error_message
                        or stderr_text
                        or f"omp process failed with exit code {run_res.returncode}"
                    )
                    status = (
                        "cancelled"
                        if run_res.returncode >= 128 or parsed.stop_reason == "aborted"
                        else "error"
                    )
                    telemetry.finish(
                        status=status,
                        model=parsed.model_name,
                        input_tokens=parsed.usage.input_tokens,
                        cached_input_tokens=parsed.usage.cache_read_input_tokens,
                        output_tokens=parsed.usage.output_tokens,
                        error_summary=err,
                    )
                    telemetry_finished = True
                    return emit_error(
                        config.output_format,
                        err,
                        model_name=parsed.model_name,
                        session_id=sid,
                        status_code=499 if status == "cancelled" else None,
                    )

        telemetry.finish(
            status="done",
            model=parsed.model_name,
            input_tokens=parsed.usage.input_tokens,
            cached_input_tokens=parsed.usage.cache_read_input_tokens,
            output_tokens=parsed.usage.output_tokens,
        )
        telemetry_finished = True
    except ShimError as exc:
        return emit_error(config.output_format, str(exc), model_name=target_model, session_id=sid)
    finally:
        if telemetry_started and not telemetry_finished:
            telemetry.finish(
                status="cancelled",
                model=target_model,
                error_summary="Interrupted before completion",
            )

    if config.output_format == "text":
        print(parsed.assistant_text)
    elif config.output_format == "stream-json":
        for line in format_stream_json_success(parsed, session_id=sid):
            print(line)
    else:
        print(json.dumps(build_success_envelope(parsed)))

    return 0


__all__ = [
    "BOOL_FLAGS",
    "BRIDGE_PATH_ENV",
    "BRIDGE_REQUEST_ENV",
    "CLOUD_PROVIDERS",
    "CliConfig",
    "DEFAULT_BRIDGE_EXTENSION",
    "DEFAULT_DIRECT_TIMEOUT_SECONDS",
    "DEFAULT_EFFORT",
    "DEFAULT_MODEL",
    "DEFAULT_ROUTER_ORIGIN",
    "DIRECT_FAST_PATH_ENV",
    "DirectRunResult",
    "EFFORT_MAP",
    "FALSY_VALUES",
    "HAIKU_MODEL_ENV",
    "IMAGE_MEDIA_EXT",
    "LOCAL_ROUTER_BASE_URL_ENV",
    "MAX_INLINE_PROMPT_BYTES",
    "MINIMAL_SYSTEM_PROMPT",
    "OmpRunResult",
    "ParsedOmpResult",
    "SESSION_ID_ENV",
    "STOP_REASON_MAP",
    "ShimError",
    "TOOL_NAME_MAP",
    "TRUTHY_VALUES",
    "TokenUsage",
    "VALID_INPUT_FORMATS",
    "VALID_OUTPUT_FORMATS",
    "VALUE_FLAGS",
    "VERSION",
    "VERSION_BANNER",
    "_is_haiku_tier",
    "build_omp_command",
    "build_success_envelope",
    "child_environment",
    "classify_error_status",
    "emit_error",
    "format_stream_json_success",
    "is_direct_fast_path_enabled",
    "main",
    "new_session_id",
    "parse_args",
    "parse_chat_completion_response",
    "parse_omp_events",
    "prepare_prompt",
    "resolve_bridge_extension",
    "resolve_direct_system_prompt",
    "resolve_effort",
    "resolve_local_router_url",
    "resolve_model",
    "resolve_prompt_flags",
    "resolve_tool_args",
    "run_direct_router",
    "run_omp",
    "should_use_direct_fast_path",
    "strip_local_provider_prefix",
    "usage_text",
]


if __name__ == "__main__":
    raise SystemExit(main())
