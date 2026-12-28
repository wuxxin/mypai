"""Stateless single-turn LLM completion wrapper (`llm-call`).

Supports:
- ``--local``: direct HTTP call to local-router (``/v1/chat/completions``)
  with ``X-Client-Id`` and ``X-MyPAI-Call-Id``, native JSON schema
  ``response_format`` + local schema validation, and base64 ``image_url`` blocks.
- ``--cloud``: delegates to ``agy-call --workflow`` (default) or
  ``omp-call --cloud --workflow`` (``--runner omp``), forwarding ``--json-schema``
  and ``--parent-call-id`` while holding zero raw cloud API keys.
"""

from __future__ import annotations

import base64
import json
import mimetypes
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx

from mypai.cli.omp_call import resolve_omp_cloud_model
from mypai.cli.shim_common import is_cloud_provider_prefix
from mypai.cli.telemetry import (
    CALL_TITLE_ENV,
    LIFEOS_HOOK_NAME_ENV,
    TurnTelemetry,
    normalize_hook_name,
    resolve_caller_type,
    resolve_telemetry_source,
)
from mypai.defaults import normalize_router_base_url
from mypai.http_clients import (
    RESOLVED_MODEL_HEADER,
    build_router_headers,
    extract_openai_choice_text,
    extract_openai_usage,
    strip_code_fence,
)

VALID_ROLES: frozenset[str] = frozenset({"chat", "fast", "tiny"})
VALID_RUNNERS: frozenset[str] = frozenset({"agy", "omp"})
MAX_IMAGE_BYTES = 25 * 1024 * 1024  # 25 MiB
DEFAULT_LOCAL_MAX_TOKENS_BY_ROLE: dict[str, int] = {
    "chat": 8192,
    "fast": 2048,
    "tiny": 2048,
}
DEFAULT_LOCAL_MAX_TOKENS = 4096


def resolve_local_max_tokens(explicit: int | None, role: str) -> int:
    """Resolve an explicit output-token budget for local-router completions (never omitted)."""
    if explicit is not None:
        return int(explicit)
    return DEFAULT_LOCAL_MAX_TOKENS_BY_ROLE.get(role.strip().lower(), DEFAULT_LOCAL_MAX_TOKENS)


_USAGE = """Usage: llm-call --local|--cloud [options] [prompt | -]

Required lane (mutually exclusive):
  --local                     Direct completion against local-router (/v1/chat/completions)
  --cloud                     Delegate to agy-call --workflow (or omp-call --cloud --workflow)

Options:
  --model ID                  Explicit model identifier
  --role chat|fast|tiny       Logical model role (default: chat)
  --runner agy|omp            Cloud runner for --cloud (default: agy)
  --system TEXT               Inline system prompt
  --system-file PATH          Read system prompt from PATH
  --prompt-file PATH          Read user prompt from PATH (or pass positional / stdin '-')
  --json-schema PATH|JSON     JSON Schema file path or inline JSON string
  --image PATH                Attach image file (repeatable)
  --temperature FLOAT         Sampling temperature
  --max-tokens INT            Maximum output tokens
  --timeout SEC               Request timeout in seconds (default: 120)
  --source STR                Provenance source label (default: $MYPAI_CALLER_SOURCE)
  --parent-call-id ID         Parent turn telemetry call ID (default: $MYPAI_PARENT_CALL_ID)
  --client-id STR             Router X-Client-Id header (default: $MYPAI_ROUTER_CLIENT_ID or omp)
  --fallback TEXT             Fallback output when assistant returns empty text
  --json                      Emit structured JSON envelope {call_id, model, text, parsed?, usage, duration_ms}
  -h, --help                  Show this help
"""


class LlmCallError(Exception):
    """Operational error during an ``llm-call`` invocation."""


class _RichTurnTelemetry(TurnTelemetry):
    """TurnTelemetry subclass adding Phase 18 top-level metadata columns without altering base API."""

    def __init__(
        self,
        *,
        title: str | None = None,
        harness_call: str | None = None,
        session_size_bytes: int | None = None,
        cost_usd: float | None = None,
        resolved_model: str | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(**kwargs)
        self.title: str | None = title
        self.harness_call: str | None = harness_call
        self.session_size_bytes: int | None = session_size_bytes
        self.cost_usd: float | None = cost_usd
        self.resolved_model: str | None = resolved_model

    def _build_payload(self, **kwargs: Any) -> dict[str, Any]:
        payload = super()._build_payload(**kwargs)
        if self.title is not None:
            payload["title"] = self.title
        if self.harness_call is not None:
            payload["harness_call"] = self.harness_call
        if self.session_size_bytes is not None:
            payload["session_size_bytes"] = self.session_size_bytes
        if self.cost_usd is not None:
            payload["cost_usd"] = self.cost_usd
        if self.resolved_model is not None:
            payload["resolved_model"] = self.resolved_model
        return payload


@dataclass
class LlmCallOptions:
    lane: str = ""  # "local" | "cloud"
    model: str | None = None
    role: str = "chat"
    runner: str = "agy"
    system: str | None = None
    system_file: str | None = None
    prompt_file: str | None = None
    json_schema: str | None = None
    images: list[str] = field(default_factory=list)
    temperature: float | None = None
    max_tokens: int | None = None
    timeout: float = 120.0
    source: str | None = None
    parent_call_id: str | None = None
    client_id: str | None = None
    fallback: str | None = None
    json_output: bool = False
    positionals: list[str] = field(default_factory=list)
    show_help: bool = False


def parse_args(argv: list[str]) -> LlmCallOptions:
    opts = LlmCallOptions()
    i = 0
    n = len(argv)

    def _need_val(flag: str, inline: str | None) -> str:
        nonlocal i
        if inline is not None:
            return inline
        if i + 1 >= n:
            raise ValueError(f"Missing value for {flag}")
        i += 1
        return argv[i]

    while i < n:
        raw = argv[i]
        if raw == "--":
            opts.positionals.extend(argv[i + 1 :])
            break
        if raw in ("-h", "--help"):
            opts.show_help = True
            return opts

        flag, inline = raw.split("=", 1) if raw.startswith("--") and "=" in raw else (raw, None)

        if flag == "--local":
            if opts.lane == "cloud":
                raise ValueError("--local and --cloud are mutually exclusive")
            opts.lane = "local"
        elif flag == "--cloud":
            if opts.lane == "local":
                raise ValueError("--local and --cloud are mutually exclusive")
            opts.lane = "cloud"
        elif flag in ("-m", "--model"):
            opts.model = _need_val(flag, inline).strip()
        elif flag == "--role":
            role = _need_val(flag, inline).strip().lower()
            if role not in VALID_ROLES:
                raise ValueError(f"Invalid --role {role!r}; expected one of: chat, fast, tiny")
            opts.role = role
        elif flag == "--runner":
            runner = _need_val(flag, inline).strip().lower()
            if runner not in VALID_RUNNERS:
                raise ValueError(f"Invalid --runner {runner!r}; expected one of: agy, omp")
            opts.runner = runner
        elif flag == "--system":
            opts.system = _need_val(flag, inline)
            opts.system_file = None
        elif flag == "--system-file":
            opts.system_file = _need_val(flag, inline)
            opts.system = None
        elif flag == "--prompt-file":
            opts.prompt_file = _need_val(flag, inline)
        elif flag == "--json-schema":
            opts.json_schema = _need_val(flag, inline)
        elif flag in ("-i", "--image"):
            opts.images.append(_need_val(flag, inline))
        elif flag == "--temperature":
            raw_t = _need_val(flag, inline)
            try:
                opts.temperature = float(raw_t)
            except ValueError as exc:
                raise ValueError(f"Invalid --temperature {raw_t!r}: expected float") from exc
        elif flag == "--max-tokens":
            raw_mt = _need_val(flag, inline)
            try:
                mt = int(raw_mt)
            except ValueError as exc:
                raise ValueError(f"Invalid --max-tokens {raw_mt!r}: expected integer") from exc
            if mt <= 0:
                raise ValueError("--max-tokens must be a positive integer")
            opts.max_tokens = mt
        elif flag == "--timeout":
            raw_to = _need_val(flag, inline)
            try:
                to = float(raw_to)
            except ValueError as exc:
                raise ValueError(f"Invalid --timeout {raw_to!r}: expected positive number") from exc
            if to <= 0:
                raise ValueError("--timeout must be > 0")
            opts.timeout = to
        elif flag == "--source":
            opts.source = _need_val(flag, inline).strip()
        elif flag == "--parent-call-id":
            opts.parent_call_id = _need_val(flag, inline).strip()
        elif flag == "--client-id":
            opts.client_id = _need_val(flag, inline).strip()
        elif flag == "--fallback":
            opts.fallback = _need_val(flag, inline)
        elif flag == "--json":
            opts.json_output = True
        elif raw == "-":
            opts.positionals.append("-")
        elif raw.startswith("-"):
            raise ValueError(f"Unknown option: {raw}")
        else:
            opts.positionals.append(raw)
        i += 1

    if not opts.lane:
        raise ValueError("Must specify either --local or --cloud")
    return opts


def resolve_local_model(
    model: str | None,
    role: str,
    environ: dict[str, str] | os._Environ[str] | None = None,
) -> str:
    """Resolve the model name sent to local-router ``/v1/chat/completions``."""
    env = os.environ if environ is None else environ
    if model:
        cleaned = model.strip()
        if "/" in cleaned:
            prov, bare = cleaned.split("/", 1)
            if is_cloud_provider_prefix(prov):
                raise LlmCallError(
                    f"Cloud model {cleaned!r} is forbidden with --local (use --cloud instead)"
                )
            if prov.lower() == "llama.cpp":
                return bare.strip()
        return cleaned

    hook_override = (env.get("LIFEOS_HOOK_MODEL") or "").strip()
    if hook_override:
        if "/" in hook_override:
            prov, bare = hook_override.split("/", 1)
            if not is_cloud_provider_prefix(prov) and bare.strip():
                return bare.strip() if prov.lower() == "llama.cpp" else hook_override
        elif not is_cloud_provider_prefix(hook_override):
            return hook_override

    role_env_key = f"MYPAI_LLM_MODEL_{role.upper()}"
    role_override = env.get(role_env_key, "").strip()
    if role_override:
        return role_override.removeprefix("llama.cpp/")

    if role in ("tiny", "fast"):
        return "tiny"

    lifeos_default = env.get("LIFEOS_TOOLS_MODEL_NAME", "").strip()
    if lifeos_default:
        return lifeos_default.removeprefix("llama.cpp/")
    return "chat"


def load_json_schema(raw: str) -> tuple[dict[str, Any], str]:
    """Load a JSON Schema from an inline JSON object string or file path."""
    cleaned = raw.strip()
    if not cleaned:
        raise LlmCallError("--json-schema must not be empty")
    if cleaned.startswith("{"):
        text = cleaned
    else:
        path = Path(cleaned).expanduser()
        if not path.is_file():
            raise LlmCallError(f"JSON schema file not found: {path}")
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise LlmCallError(f"Failed to read JSON schema file {path}: {exc}") from exc
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LlmCallError(f"Invalid JSON schema: {exc}") from exc
    if not isinstance(parsed, dict):
        raise LlmCallError("JSON schema must be a JSON object")
    compact = json.dumps(parsed, separators=(",", ":"), ensure_ascii=False)
    return parsed, compact


def _matches_schema_type(value: Any, expected: str) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def validate_against_schema(value: Any, schema: dict[str, Any], path: str = "$") -> None:
    """Validate *value* against core JSON Schema keywords (type, enum, required, properties, items)."""
    if "enum" in schema and isinstance(schema["enum"], list):
        if value not in schema["enum"]:
            raise LlmCallError(
                f"Schema validation failed at {path}: {value!r} not in {schema['enum']!r}"
            )

    expected_type = schema.get("type")
    if isinstance(expected_type, str):
        if not _matches_schema_type(value, expected_type):
            raise LlmCallError(
                f"Schema validation failed at {path}: expected {expected_type}, got {type(value).__name__}"
            )
    elif isinstance(expected_type, list):
        if not any(isinstance(t, str) and _matches_schema_type(value, t) for t in expected_type):
            raise LlmCallError(
                f"Schema validation failed at {path}: expected one of {expected_type!r}, got {type(value).__name__}"
            )

    if isinstance(value, dict):
        required = schema.get("required")
        if isinstance(required, list):
            for key in required:
                if key not in value:
                    raise LlmCallError(
                        f"Schema validation failed at {path}: missing required key {key!r}"
                    )
        props = schema.get("properties")
        props_dict = props if isinstance(props, dict) else {}
        if schema.get("additionalProperties") is False:
            extra = [k for k in value if k not in props_dict]
            if extra:
                raise LlmCallError(
                    f"Schema validation failed at {path}: unexpected key(s) {extra!r}"
                )
        for key, prop_schema in props_dict.items():
            if key in value and isinstance(prop_schema, dict):
                validate_against_schema(value[key], prop_schema, f"{path}.{key}")

    if isinstance(value, list):
        items_schema = schema.get("items")
        if isinstance(items_schema, dict):
            for idx, elem in enumerate(value):
                validate_against_schema(elem, items_schema, f"{path}[{idx}]")


def parse_and_validate_json_response(raw_text: str, schema: dict[str, Any]) -> Any:
    """Parse assistant JSON text and validate against *schema*."""
    candidate = strip_code_fence(raw_text)
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise LlmCallError(f"Model response is not valid JSON: {exc}") from exc
    validate_against_schema(parsed, schema)
    return parsed


def _read_system_prompt(opts: LlmCallOptions) -> str | None:
    if opts.system_file is not None:
        path = Path(opts.system_file).expanduser()
        if not path.is_file():
            raise LlmCallError(f"System prompt file not found: {path}")
        try:
            return path.read_text(encoding="utf-8")
        except OSError as exc:
            raise LlmCallError(f"Failed to read --system-file {path}: {exc}") from exc
    return opts.system


def _read_user_prompt(opts: LlmCallOptions, *, stdin_text: str | None = None) -> str:
    if opts.prompt_file is not None:
        path = Path(opts.prompt_file).expanduser()
        if not path.is_file():
            raise LlmCallError(f"Prompt file not found: {path}")
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise LlmCallError(f"Failed to read --prompt-file {path}: {exc}") from exc
        if not text.strip():
            raise LlmCallError(f"Prompt file is empty: {path}")
        return text

    if opts.positionals == ["-"]:
        text = sys.stdin.read() if stdin_text is None else stdin_text
        if not text.strip():
            raise LlmCallError("No prompt provided on stdin")
        return text

    if opts.positionals:
        text = " ".join(opts.positionals)
        if text.strip():
            return text

    if stdin_text is not None:
        if stdin_text.strip():
            return stdin_text
    elif not sys.stdin.isatty():
        text = sys.stdin.read()
        if text.strip():
            return text

    raise LlmCallError("No prompt provided (pass positional text, --prompt-file, or stdin)")


def encode_image_data_url(image_path: str) -> str:
    """Read a local image file and return a ``data:<mime>;base64,...`` URL."""
    path = Path(image_path).expanduser().resolve()
    if not path.is_file():
        raise LlmCallError(f"Image file not found: {path}")
    size = path.stat().st_size
    if size == 0:
        raise LlmCallError(f"Image file is empty: {path}")
    if size > MAX_IMAGE_BYTES:
        raise LlmCallError(f"Image file exceeds {MAX_IMAGE_BYTES} bytes limit: {path}")
    mime, _ = mimetypes.guess_type(path.name)
    if not mime or not mime.startswith("image/"):
        mime = "image/png"
    b64 = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{b64}"


def _resolve_delegate_cmd(name: str, module_name: str) -> list[str]:
    found = shutil.which(name)
    if found:
        return [found]
    local_bin = Path.home() / ".local" / "bin" / name
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return [str(local_bin)]
    return [sys.executable, "-m", module_name]


def _run_local(
    opts: LlmCallOptions,
    *,
    system_prompt: str | None,
    user_prompt: str,
    schema: dict[str, Any] | None,
    client_id: str,
    call_id: str,
    parent_call_id: str | None = None,
    env: dict[str, str],
    http_client: httpx.Client | None = None,
) -> tuple[str, str, dict[str, int]]:
    target_model = resolve_local_model(opts.model, opts.role, environ=env)
    base_url = normalize_router_base_url(env=env)
    url = f"{base_url}/chat/completions"

    messages: list[dict[str, Any]] = []
    if system_prompt is not None and system_prompt.strip():
        messages.append({"role": "system", "content": system_prompt})

    if opts.images:
        content_blocks: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for img in opts.images:
            content_blocks.append(
                {
                    "type": "image_url",
                    "image_url": {"url": encode_image_data_url(img)},
                }
            )
        messages.append({"role": "user", "content": content_blocks})
    else:
        messages.append({"role": "user", "content": user_prompt})

    body: dict[str, Any] = {
        "model": target_model,
        "messages": messages,
        "max_tokens": resolve_local_max_tokens(opts.max_tokens, opts.role),
    }
    if opts.temperature is not None:
        body["temperature"] = opts.temperature
    if schema is not None:
        schema_name = str(schema.get("title") or "response").strip() or "response"
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {
                "name": schema_name,
                "strict": True,
                "schema": schema,
            },
        }

    headers = build_router_headers(
        client_id=client_id,
        call_id=call_id,
        parent_call_id=parent_call_id,
        extra={"Content-Type": "application/json"},
        env=env,
    )

    try:
        if http_client is not None:
            resp = http_client.post(url, json=body, headers=headers, timeout=opts.timeout)
        else:
            with httpx.Client(timeout=opts.timeout) as client:
                resp = client.post(url, json=body, headers=headers)
        resp.raise_for_status()
        payload = resp.json()
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text.strip()[:300]
        raise LlmCallError(
            f"Local router returned HTTP {exc.response.status_code}: {detail}"
        ) from exc
    except httpx.RequestError as exc:
        raise LlmCallError(f"Failed to reach local router ({url}): {exc}") from exc
    except (ValueError, json.JSONDecodeError) as exc:
        raise LlmCallError(f"Local router returned invalid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise LlmCallError("Local router returned unexpected non-object response")

    text = extract_openai_choice_text(payload)
    resolved_header = (resp.headers.get(RESOLVED_MODEL_HEADER) or "").strip()
    resolved_model = (
        resolved_header or str(payload.get("model") or target_model).strip() or target_model
    )
    usage = extract_openai_usage(payload)
    return text, resolved_model, usage


def _run_cloud(
    opts: LlmCallOptions,
    *,
    system_prompt: str | None,
    user_prompt: str,
    schema_compact: str | None,
    source: str,
    telemetry: TurnTelemetry,
    env: dict[str, str],
) -> tuple[str, str, dict[str, int]]:
    child_env = telemetry.child_env(env)
    child_env["MYPAI_CALL_ID"] = telemetry.call_id
    if telemetry.client_id:
        child_env.setdefault("MYPAI_ROUTER_CLIENT_ID", telemetry.client_id)
    # Never hold or expose raw cloud API keys from llm-call; delegation handles cloud auth.
    prompt_input = user_prompt

    if opts.runner == "agy":
        cmd = [
            *_resolve_delegate_cmd("agy-call", "mypai.cli.agy_call"),
            "--workflow",
            "--dangerously-skip-permissions",
            "--mode",
            "plan",
            "--source",
            source,
            "--parent-call-id",
            telemetry.call_id,
            "--print-timeout",
            f"{max(1, int(round(opts.timeout)))}s",
        ]
        if opts.model:
            cmd.extend(["--model", opts.model])
        if schema_compact:
            cmd.extend(["--json-schema", schema_compact])
        if opts.fallback:
            cmd.extend(["--fallback", opts.fallback])
        if opts.images:
            # Validate paths eagerly even for agy delegation.
            for img in opts.images:
                path = Path(img).expanduser().resolve()
                if not path.is_file():
                    raise LlmCallError(f"Image file not found: {path}")
        if system_prompt and system_prompt.strip():
            prompt_input = f"{system_prompt.strip()}\n\n---\n\n{user_prompt}"
        default_model = opts.model or "agy"
    else:
        cmd = [
            *_resolve_delegate_cmd("omp-call", "mypai.cli.omp_call"),
            "--cloud",
            "--workflow",
            "--source",
            source,
            "--parent-call-id",
            telemetry.call_id,
        ]
        if opts.model:
            cmd.extend(["--model", opts.model])
        if opts.system_file:
            cmd.extend(["--append-prompt-file", str(Path(opts.system_file).expanduser())])
        elif system_prompt and system_prompt.strip():
            cmd.extend(["--append-prompt-text", system_prompt])
        if schema_compact:
            cmd.extend(["--output-schema", schema_compact])
        if opts.fallback:
            cmd.extend(["--fallback", opts.fallback])
        for img in opts.images:
            path = Path(img).expanduser().resolve()
            if not path.is_file():
                raise LlmCallError(f"Image file not found: {path}")
            cmd.extend(["--omp-arg", f"@{path}"])
        default_model = opts.model or resolve_omp_cloud_model(env)

    try:
        proc = subprocess.run(
            cmd,
            input=prompt_input,
            env=child_env,
            capture_output=True,
            text=True,
            timeout=opts.timeout + 15.0,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise LlmCallError(f"Cloud runner {opts.runner!r} timed out after {opts.timeout}s") from exc
    except OSError as exc:
        raise LlmCallError(f"Failed to launch cloud runner {opts.runner!r}: {exc}") from exc

    if proc.returncode != 0:
        err = proc.stderr.strip() or f"{opts.runner} runner exited with code {proc.returncode}"
        raise LlmCallError(err)

    text = proc.stdout.strip()
    usage = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 0}
    return text, default_model, usage


def main(
    argv: list[str] | None = None,
    *,
    http_client: httpx.Client | None = None,
    stdin_text: str | None = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        opts = parse_args(raw_argv)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if opts.show_help:
        print(_USAGE.rstrip())
        return 0

    env = dict(os.environ)
    client_id = (
        (opts.client_id or "").strip() or (env.get("MYPAI_ROUTER_CLIENT_ID") or "").strip() or "omp"
    )
    source = resolve_telemetry_source(opts.source, runner="llm-call", environ=env)

    try:
        system_prompt = _read_system_prompt(opts)
        user_prompt = _read_user_prompt(opts, stdin_text=stdin_text)
        schema_obj: dict[str, Any] | None = None
        schema_compact: str | None = None
        if opts.json_schema is not None:
            schema_obj, schema_compact = load_json_schema(opts.json_schema)
        initial_model = (
            resolve_local_model(opts.model, opts.role, environ=env)
            if opts.lane == "local"
            else (
                opts.model
                or (resolve_omp_cloud_model(env) if opts.runner == "omp" else opts.runner)
            )
        )
    except LlmCallError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    harness_parts = ["llm-call", f"--{opts.lane}", "--role", opts.role]
    if opts.lane == "cloud":
        harness_parts.extend(["--runner", opts.runner])
    telemetry_title = (
        (env.get(CALL_TITLE_ENV) or "").strip()
        or (env.get("MYPAI_SESSION_TITLE") or "").strip()
        or None
    )
    caller_type = resolve_caller_type(environ=env, allow_gui=False)
    hook_label = normalize_hook_name(env.get(LIFEOS_HOOK_NAME_ENV))
    telemetry = _RichTurnTelemetry(
        runner="llm-call",
        lane="local" if opts.lane == "local" else "cloud",
        source=source,
        parent_call_id=opts.parent_call_id,
        caller_type=caller_type,
        allow_gui_caller_type=False,
        client_id=client_id,
        model=initial_model,
        title=telemetry_title,
        harness_call=" ".join(harness_parts),
        metadata={
            "role": opts.role,
            **({"cloud_runner": opts.runner} if opts.lane == "cloud" else {}),
            **({"hook_name": hook_label} if hook_label else {}),
        },
        environ=env,
    )
    t0 = time.monotonic()
    telemetry.start()

    try:
        if opts.lane == "local":
            text, resolved_model, usage = _run_local(
                opts,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema=schema_obj,
                client_id=client_id,
                call_id=telemetry.call_id,
                parent_call_id=telemetry.parent_call_id,
                env=env,
                http_client=http_client,
            )
        else:
            text, resolved_model, usage = _run_cloud(
                opts,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                schema_compact=schema_compact,
                source=source,
                telemetry=telemetry,
                env=env,
            )

        if not text.strip() and opts.fallback is not None and schema_obj is None:
            text = opts.fallback

        parsed_obj: Any = None
        has_parsed = False
        if schema_obj is not None:
            parsed_obj = parse_and_validate_json_response(text, schema_obj)
            has_parsed = True
    except LlmCallError as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        telemetry.finish(status="error", duration_ms=duration_ms, error_summary=str(exc))
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
    telemetry.resolved_model = resolved_model
    telemetry.session_size_bytes = len(text.encode("utf-8"))
    telemetry.finish(
        status="done",
        model=resolved_model,
        input_tokens=usage["input_tokens"],
        cached_input_tokens=usage["cached_input_tokens"],
        output_tokens=usage["output_tokens"],
        duration_ms=duration_ms,
    )

    if opts.json_output:
        envelope: dict[str, Any] = {
            "call_id": telemetry.call_id,
            "model": resolved_model,
            "text": text,
            "usage": usage,
            "duration_ms": duration_ms,
        }
        if has_parsed:
            envelope["parsed"] = parsed_obj
        print(json.dumps(envelope, ensure_ascii=False))
    else:
        print(text)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
