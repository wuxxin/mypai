"""Structured-JSON LLM judge helper (`llm-judge`).

Evaluates a criterion against an input and optional context via local-router
(``:21080/v1/chat/completions``) using JSON-schema ``response_format`` and
returns a deterministic JSON verdict:

    {"verdict": "pass" | "fail" | "uncertain", "confidence": 0.0..1.0, "reason": str, "details": {...}}

Exit codes:
    0 -> verdict == "pass" (or ``--always-zero``)
    1 -> verdict == "fail"
    2 -> verdict == "uncertain", operational/timeout/parse error, or invalid CLI flags
"""

from __future__ import annotations

import json
import math
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from mypai.cli.common import normalize_router_base_url
from mypai.cli.llm_call import (
    VALID_ROLES,
    LlmCallError,
    _extract_choice_text,
    _extract_openai_usage,
    _strip_code_fence,
    resolve_local_model,
)
from mypai.cli.telemetry import TurnTelemetry, resolve_telemetry_source
from mypai.defaults import DEFAULT_ROUTER_BASE_URL

DEFAULT_JUDGE_MODEL = "nanbeige4.3-3b"
DEFAULT_JUDGE_ROLE = "tiny"
DEFAULT_JUDGE_TIMEOUT = 60.0
VALID_VERDICTS: frozenset[str] = frozenset({"pass", "fail", "uncertain"})

JUDGE_RESPONSE_SCHEMA: dict[str, Any] = {
    "title": "JudgeVerdict",
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["pass", "fail", "uncertain"]},
        "confidence": {"type": "number"},
        "reason": {"type": "string"},
        "details": {"type": "object"},
    },
    "required": ["verdict", "confidence", "reason"],
    "additionalProperties": False,
}

_JUDGE_SYSTEM_PROMPT = (
    "You are a strict, deterministic evaluation judge. "
    "Evaluate the provided input (and optional context) strictly against the criterion. "
    "Respond ONLY with a single JSON object matching the required schema: "
    '{"verdict": "pass"|"fail"|"uncertain", "confidence": <0.0..1.0>, '
    '"reason": "<concise justification>", "details": {<key: value observations>}}. '
    "Use 'uncertain' only if the input/context lacks enough evidence to decide."
)

_USAGE = """Usage: llm-judge --criterion TEXT [options]

Required:
  --criterion TEXT            Evaluation criterion / rubric to judge against

Input (at least one of --input, --input-file, --context, or stdin):
  --input TEXT                Text to evaluate (pass '-' to read from stdin)
  --input-file PATH           Read evaluation input from PATH
  --context TEXT              Optional supporting context
  --context-file PATH         Read supporting context from PATH

Options:
  --model ID                  Model ID (default: nanbeige4.3-3b)
  --role chat|fast|tiny       Logical router role (default: tiny)
  --base-url URL              Router /v1 base URL (default: http://127.0.0.1:21080/v1)
  --timeout SEC               HTTP timeout in seconds (default: 60)
  --temperature FLOAT         Sampling temperature (default: 0.0)
  --max-tokens INT            Max output tokens (default: 512)
  --reasoning-budget N        Optional bounded thinking token budget (>=0; default: off/0)
  --client-id STR             Router X-Client-Id header (default: $MYPAI_ROUTER_CLIENT_ID or omp)
  --source STR                Provenance source label (default: $MYPAI_CALLER_SOURCE)
  --parent-call-id ID         Parent telemetry call ID (default: $MYPAI_PARENT_CALL_ID)
  --json                      Emit JSON output (always emits deterministic JSON on stdout)
  --always-zero               Exit 0 on any evaluated verdict or runtime error (arg errors still exit 2)
  -h, --help                  Show this help
"""


class LlmJudgeError(Exception):
    """Operational or validation error during an ``llm-judge`` invocation."""


@dataclass
class LlmJudgeOptions:
    criterion: str | None = None
    input_text: str | None = None
    input_file: str | None = None
    context: str | None = None
    context_file: str | None = None
    model: str | None = None
    role: str = DEFAULT_JUDGE_ROLE
    base_url: str = DEFAULT_ROUTER_BASE_URL
    timeout: float = DEFAULT_JUDGE_TIMEOUT
    temperature: float = 0.0
    max_tokens: int = 512
    reasoning_budget: int | None = None
    client_id: str | None = None
    source: str | None = None
    parent_call_id: str | None = None
    json_output: bool = False
    always_zero: bool = False
    show_help: bool = False


def parse_args(argv: list[str]) -> LlmJudgeOptions:
    """Parse CLI arguments for ``llm-judge``."""
    opts = LlmJudgeOptions()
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
        if raw in ("-h", "--help"):
            opts.show_help = True
            return opts

        flag, inline = raw.split("=", 1) if raw.startswith("--") and "=" in raw else (raw, None)

        if flag == "--criterion":
            opts.criterion = _need_val(flag, inline)
        elif flag == "--input":
            opts.input_text = _need_val(flag, inline)
            opts.input_file = None
        elif flag == "--input-file":
            opts.input_file = _need_val(flag, inline)
            opts.input_text = None
        elif flag == "--context":
            opts.context = _need_val(flag, inline)
            opts.context_file = None
        elif flag == "--context-file":
            opts.context_file = _need_val(flag, inline)
            opts.context = None
        elif flag in ("-m", "--model"):
            opts.model = _need_val(flag, inline).strip()
        elif flag == "--role":
            role = _need_val(flag, inline).strip().lower()
            if role not in VALID_ROLES:
                raise ValueError(f"Invalid --role {role!r}; expected one of: chat, fast, tiny")
            opts.role = role
        elif flag == "--base-url":
            opts.base_url = _need_val(flag, inline).strip()
        elif flag == "--timeout":
            raw_to = _need_val(flag, inline)
            try:
                to = float(raw_to)
            except ValueError as exc:
                raise ValueError(f"Invalid --timeout {raw_to!r}: expected positive number") from exc
            if to <= 0 or math.isnan(to) or math.isinf(to):
                raise ValueError("--timeout must be > 0")
            opts.timeout = to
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
        elif flag == "--reasoning-budget":
            raw_rb = _need_val(flag, inline)
            try:
                rb = int(raw_rb)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid --reasoning-budget {raw_rb!r}: expected non-negative integer"
                ) from exc
            if rb < 0:
                raise ValueError("--reasoning-budget must be >= 0")
            opts.reasoning_budget = rb
        elif flag == "--client-id":
            opts.client_id = _need_val(flag, inline).strip()
        elif flag == "--source":
            opts.source = _need_val(flag, inline).strip()
        elif flag == "--parent-call-id":
            opts.parent_call_id = _need_val(flag, inline).strip()
        elif flag == "--json":
            opts.json_output = True
        elif flag == "--always-zero":
            opts.always_zero = True
        elif raw == "-":
            opts.input_text = "-"
        elif raw.startswith("-"):
            raise ValueError(f"Unknown option: {raw}")
        else:
            raise ValueError(f"Unexpected positional argument: {raw}")
        i += 1

    if not opts.criterion or not opts.criterion.strip():
        raise ValueError("--criterion is required and must not be empty")
    return opts


def resolve_judge_model(
    model: str | None,
    role: str,
    environ: dict[str, str] | os._Environ[str] | None = None,
) -> str:
    """Resolve judge model ID, defaulting ``tiny``/``fast`` roles to ``nanbeige4.3-3b``."""
    env = os.environ if environ is None else environ
    if model and model.strip():
        return resolve_local_model(model, role, environ=env)

    role_env_key = f"MYPAI_LLM_MODEL_{role.upper()}"
    env_candidate = (env.get(role_env_key) or "").strip()
    if env_candidate:
        return resolve_local_model(env_candidate, role, environ=env)

    if role in ("tiny", "fast"):
        return DEFAULT_JUDGE_MODEL
    return resolve_local_model(None, role, environ=env)


def _read_optional_file(path_str: str, label: str) -> str:
    path = Path(path_str).expanduser()
    if not path.is_file():
        raise LlmJudgeError(f"{label} file not found: {path}")
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise LlmJudgeError(f"Failed to read {label} file {path}: {exc}") from exc


def _resolve_inputs(
    opts: LlmJudgeOptions,
    *,
    stdin_text: str | None = None,
) -> tuple[str | None, str | None]:
    resolved_input: str | None = None
    if opts.input_file is not None:
        resolved_input = _read_optional_file(opts.input_file, "--input-file")
    elif opts.input_text == "-":
        raw = sys.stdin.read() if stdin_text is None else stdin_text
        if not raw.strip():
            raise LlmJudgeError("No input provided on stdin")
        resolved_input = raw
    elif opts.input_text is not None:
        resolved_input = opts.input_text
    elif stdin_text is not None:
        if stdin_text.strip():
            resolved_input = stdin_text
    elif not sys.stdin.isatty():
        raw = sys.stdin.read()
        if raw.strip():
            resolved_input = raw

    resolved_context: str | None = None
    if opts.context_file is not None:
        resolved_context = _read_optional_file(opts.context_file, "--context-file")
    elif opts.context is not None:
        resolved_context = opts.context

    has_input = resolved_input is not None and bool(resolved_input.strip())
    has_context = resolved_context is not None and bool(resolved_context.strip())
    if not has_input and not has_context:
        raise LlmJudgeError("No evaluation input provided (pass --input, --input-file, or stdin)")

    return resolved_input, resolved_context


def build_judge_prompt(
    criterion: str,
    input_text: str | None,
    context: str | None = None,
) -> str:
    """Format the structured user prompt sent to the judge model."""
    sections = [f"Criterion:\n{criterion.strip()}"]
    if input_text is not None and input_text.strip():
        sections.append(f"Input:\n{input_text.strip()}")
    if context is not None and context.strip():
        sections.append(f"Context:\n{context.strip()}")
    return "\n\n".join(sections)


def parse_judge_response(raw_text: str) -> dict[str, Any]:
    """Parse and normalize a judge JSON payload (supports markdown code-fence fallback)."""
    candidate = _strip_code_fence(raw_text)
    if not candidate:
        raise LlmJudgeError("Judge model returned an empty response")
    try:
        parsed = json.loads(candidate)
    except json.JSONDecodeError as exc:
        raise LlmJudgeError(f"Judge response is not valid JSON: {exc}") from exc

    if not isinstance(parsed, dict):
        raise LlmJudgeError(
            f"Judge schema validation failed: expected object, got {type(parsed).__name__}"
        )

    raw_verdict = parsed.get("verdict")
    if not isinstance(raw_verdict, str):
        raise LlmJudgeError("Judge schema validation failed: missing or non-string 'verdict'")
    verdict = raw_verdict.strip().lower()
    if verdict not in VALID_VERDICTS:
        raise LlmJudgeError(
            f"Judge schema validation failed: invalid verdict {raw_verdict!r} (expected pass|fail|uncertain)"
        )

    raw_conf = parsed.get("confidence")
    if isinstance(raw_conf, bool) or not isinstance(raw_conf, (int, float)):
        raise LlmJudgeError("Judge schema validation failed: 'confidence' must be a number")
    conf_f = float(raw_conf)
    if math.isnan(conf_f) or math.isinf(conf_f):
        raise LlmJudgeError("Judge schema validation failed: 'confidence' must be finite")
    confidence = max(0.0, min(1.0, conf_f))

    raw_reason = parsed.get("reason")
    if not isinstance(raw_reason, str) or not raw_reason.strip():
        raise LlmJudgeError("Judge schema validation failed: 'reason' must be a non-empty string")
    reason = raw_reason.strip()

    raw_details = parsed.get("details")
    if raw_details is None:
        details: dict[str, Any] = {}
    elif isinstance(raw_details, dict):
        details = dict(raw_details)
    else:
        raise LlmJudgeError("Judge schema validation failed: 'details' must be an object")

    return {
        "verdict": verdict,
        "confidence": confidence,
        "reason": reason,
        "details": details,
    }


def verdict_exit_code(verdict: str, *, always_zero: bool = False) -> int:
    """Map normalized judge verdict to deterministic CLI exit code."""
    if always_zero:
        return 0
    if verdict == "pass":
        return 0
    if verdict == "fail":
        return 1
    return 2


def evaluate_judgment(
    *,
    criterion: str,
    input_text: str | None = None,
    context: str | None = None,
    model: str | None = None,
    role: str = DEFAULT_JUDGE_ROLE,
    base_url: str = DEFAULT_ROUTER_BASE_URL,
    timeout: float = DEFAULT_JUDGE_TIMEOUT,
    temperature: float = 0.0,
    max_tokens: int = 512,
    reasoning_budget: int | None = None,
    client_id: str = "omp",
    call_id: str = "",
    environ: dict[str, str] | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[dict[str, Any], str, dict[str, int]]:
    """Call local-router chat completions with JSON schema and return normalized verdict."""
    env = dict(os.environ if environ is None else environ)
    try:
        target_model = resolve_judge_model(model, role, environ=env)
    except LlmCallError as exc:
        raise LlmJudgeError(str(exc)) from exc

    resolved_base = normalize_router_base_url(base_url, env=env)
    url = f"{resolved_base}/chat/completions"
    user_prompt = build_judge_prompt(criterion, input_text, context)

    enable_thinking = bool(reasoning_budget is not None and reasoning_budget > 0)
    body: dict[str, Any] = {
        "model": target_model,
        "messages": [
            {"role": "system", "content": _JUDGE_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": temperature,
        "max_tokens": max_tokens,
        "chat_template_kwargs": {"enable_thinking": enable_thinking},
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "JudgeVerdict",
                "schema": JUDGE_RESPONSE_SCHEMA,
            },
        },
    }
    if reasoning_budget is not None:
        body["reasoning_budget"] = int(reasoning_budget)
    headers: dict[str, str] = {
        "Content-Type": "application/json",
        "X-Client-Id": client_id,
    }
    if call_id:
        headers["X-MyPAI-Call-Id"] = call_id

    try:
        if http_client is not None:
            resp = http_client.post(url, json=body, headers=headers, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as client:
                resp = client.post(url, json=body, headers=headers)
        resp.raise_for_status()
        payload = resp.json()
    except httpx.TimeoutException as exc:
        raise LlmJudgeError(f"Judge request timed out after {timeout}s ({url}): {exc}") from exc
    except httpx.HTTPStatusError as exc:
        detail = exc.response.text.strip()[:300]
        raise LlmJudgeError(
            f"Local router returned HTTP {exc.response.status_code}: {detail}"
        ) from exc
    except httpx.RequestError as exc:
        raise LlmJudgeError(f"Failed to reach local router ({url}): {exc}") from exc
    except (ValueError, json.JSONDecodeError) as exc:
        raise LlmJudgeError(f"Local router returned invalid JSON: {exc}") from exc

    if not isinstance(payload, dict):
        raise LlmJudgeError("Local router returned unexpected non-object response")

    raw_text = _extract_choice_text(payload)
    verdict_obj = parse_judge_response(raw_text)
    resolved_model = str(payload.get("model") or target_model).strip() or target_model
    usage = _extract_openai_usage(payload)
    return verdict_obj, resolved_model, usage


def main(
    argv: list[str] | None = None,
    *,
    http_client: httpx.Client | None = None,
    stdin_text: str | None = None,
) -> int:
    """CLI entrypoint for ``llm-judge``."""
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
    source = resolve_telemetry_source(opts.source, runner="llm-judge", environ=env)

    try:
        input_text, context_text = _resolve_inputs(opts, stdin_text=stdin_text)
        initial_model = resolve_judge_model(opts.model, opts.role, environ=env)
    except (LlmJudgeError, LlmCallError) as exc:
        err_msg = str(exc)
        print(f"ERROR: {err_msg}", file=sys.stderr)
        if opts.json_output:
            err_payload = {
                "verdict": "uncertain",
                "confidence": 0.0,
                "reason": err_msg,
                "details": {"error": err_msg},
            }
            print(json.dumps(err_payload, ensure_ascii=False))
        return 0 if opts.always_zero else 2

    telemetry_meta: dict[str, Any] = {"role": opts.role}
    if opts.reasoning_budget is not None:
        telemetry_meta["reasoning_budget"] = opts.reasoning_budget
    telemetry = TurnTelemetry(
        runner="llm-judge",
        lane="local",
        source=source,
        parent_call_id=opts.parent_call_id,
        client_id=client_id,
        model=initial_model,
        metadata=telemetry_meta,
        environ=env,
    )
    t0 = time.monotonic()
    telemetry.start()

    try:
        assert opts.criterion is not None
        verdict_obj, resolved_model, usage = evaluate_judgment(
            criterion=opts.criterion,
            input_text=input_text,
            context=context_text,
            model=opts.model,
            role=opts.role,
            base_url=opts.base_url,
            timeout=opts.timeout,
            temperature=opts.temperature,
            max_tokens=opts.max_tokens,
            reasoning_budget=opts.reasoning_budget,
            client_id=client_id,
            call_id=telemetry.call_id,
            environ=env,
            http_client=http_client,
        )
    except LlmJudgeError as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        telemetry.finish(status="error", duration_ms=duration_ms, error_summary=str(exc))
        print(f"ERROR: {exc}", file=sys.stderr)
        if opts.json_output:
            err_payload = {
                "verdict": "uncertain",
                "confidence": 0.0,
                "reason": str(exc),
                "details": {"error": str(exc)},
            }
            print(json.dumps(err_payload, ensure_ascii=False))
        return 0 if opts.always_zero else 2

    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
    telemetry.finish(
        status="done",
        model=resolved_model,
        input_tokens=usage["input_tokens"],
        cached_input_tokens=usage["cached_input_tokens"],
        output_tokens=usage["output_tokens"],
        duration_ms=duration_ms,
    )

    print(json.dumps(verdict_obj, ensure_ascii=False))
    return verdict_exit_code(verdict_obj["verdict"], always_zero=opts.always_zero)


if __name__ == "__main__":
    raise SystemExit(main())
