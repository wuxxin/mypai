"""Unified Python CLI runner for Antigravity CLI (`agy-call`).

Replaces the legacy `ephemeral-agy` and `dagu-agy` bash wrappers with a single
sandbox-aware CLI that selects `--profile headless-agy` on the host and
auto-exports `MYPAI_CALLER_{SOURCE,TYPE,LLM}`.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mypai.cli.common import (
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    build_caller_env,
    exit_code_to_telemetry_status,
    extract_agy_stream_json_meta,
    extract_agy_stream_json_text,
    extract_flag_value,
    find_real_binary,
    find_single_updated_agy_transcript,
    infer_caller_type,
    is_inside_sandbox,
    normalize_json_schema_arg,
    parse_positive_float_flag,
    parse_positive_int_flag,
    read_agy_transcript_meta,
    reexec_in_sandbox,
    resolve_agy_transcript_path,
    snapshot_agy_brain_transcripts,
)
from mypai.cli.telemetry import (
    CALL_TITLE_ENV,
    MAX_OUTPUT_TOKENS_ENV,
    ROUTER_CLIENT_ID_ENV,
    TurnTelemetry,
    propagate_call_env,
)

_ORIG_SUBPROCESS_RUN = subprocess.run


def _run_agy_workflow_subprocess(
    cmd: list[str],
    *,
    env: dict[str, str],
    on_stdout_line: Callable[[str], None],
) -> tuple[int, str, str]:
    """Run ``agy --output-format stream-json`` streaming stdout lines unless ``subprocess.run`` is patched."""
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        raw_stdout = proc.stdout or ""
        raw_stderr = proc.stderr or ""
        for raw_line in raw_stdout.splitlines(keepends=True):
            on_stdout_line(raw_line)
        return proc.returncode, raw_stdout, raw_stderr

    stdout_lines: list[str] = []
    stderr_chunks: list[str] = []
    wf_proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        bufsize=1,
    )
    wf_stderr = wf_proc.stderr

    def _drain_stderr() -> None:
        try:
            if wf_stderr is not None:
                for chunk in wf_stderr:
                    stderr_chunks.append(chunk)
        except OSError:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    def _terminate_child() -> None:
        if wf_proc.poll() is not None:
            return
        try:
            wf_proc.terminate()
            wf_proc.wait(timeout=1.5)
        except Exception:
            try:
                wf_proc.kill()
                wf_proc.wait(timeout=1.0)
            except Exception:
                pass

    prev_sigterm = None
    in_main_thread = threading.current_thread() is threading.main_thread()
    if in_main_thread:

        def _on_sigterm(_signum: int, _frame: Any) -> None:
            _terminate_child()
            raise SystemExit(143)

        prev_sigterm = signal.signal(signal.SIGTERM, _on_sigterm)

    try:
        if wf_proc.stdout is not None:
            for raw_line in wf_proc.stdout:
                stdout_lines.append(raw_line)
                on_stdout_line(raw_line)
        wf_proc.wait()
    except BaseException:
        _terminate_child()
        raise
    finally:
        if in_main_thread and prev_sigterm is not None:
            signal.signal(signal.SIGTERM, prev_sigterm)
        stderr_thread.join(timeout=2.0)
    return wf_proc.returncode, "".join(stdout_lines), "".join(stderr_chunks)


_USAGE = """Usage: agy-call [options] [-- <agy-args...>]

Options:
  --probe                         Fast liveness check (headless-agy sandbox + agy binary + backend/auth)
  --probe-timeout SEC             Timeout in seconds for --probe (default: 15)
  --ephemeral                     Stateless worker (AGY_EPHEMERAL=1, --disable-slash-commands, MYPAI_PRINCIPAL_ROUTING=0)
  --silent                        Disable voice & principal routing (MYPAI_PRINCIPAL_ROUTING=0, OMP_VOICE=0)
  --quiet, --no-voice             Disable local TTS voice only (OMP_VOICE=0; keeps principal routing)
  --workflow                      Workflow mode (implies --ephemeral --silent, --output-format stream-json, extracts result)
  -m, --model VAL                 Explicit model identifier forwarded to agy (--model VAL)
  --json-schema VAL               JSON schema string or file path forwarded to agy (--json-schema VAL)
  --max-tokens N                  Explicit output-token budget metadata (exports MYPAI_MAX_OUTPUT_TOKENS)
  --timeout, --print-timeout VAL  Print timeout for --workflow (default: 5m)
  --dangerously-skip-permissions  Forward --dangerously-skip-permissions to agy
  --fallback TEXT                 Fallback text for --workflow when agy emits no result text
  --trace FILE                    Write raw JSONL output to FILE in --workflow mode
  --source VAL                    Provenance source label (default: $MYPAI_CALLER_SOURCE)
  --parent-call-id VAL            Parent turn telemetry call ID (default: $MYPAI_PARENT_CALL_ID)
  --agy-arg ARG                   Extra argument forwarded to agy (repeatable)
  -h, --help                      Show this help
"""


@dataclass
class AgyCallOptions:
    probe: bool = False
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS
    ephemeral: bool = False
    silent: bool = False
    quiet: bool = False
    workflow: bool = False
    model: str | None = None
    json_schema: str | None = None
    max_tokens: int | None = None
    print_timeout: str = "5m"
    skip_permissions: bool = False
    fallback: str = ""
    trace_file: str | None = None
    source: str | None = None
    parent_call_id: str | None = None
    extra_agy_args: list[str] = field(default_factory=list)
    passthrough: list[str] = field(default_factory=list)
    show_help: bool = False


def parse_args(argv: list[str]) -> AgyCallOptions:
    opts = AgyCallOptions()
    i = 0
    n = len(argv)

    def _need_val(flag: str) -> str:
        nonlocal i
        if i + 1 >= n:
            raise ValueError(f"Missing value for {flag}")
        i += 1
        return argv[i]

    while i < n:
        arg = argv[i]
        if arg == "--":
            opts.passthrough.extend(argv[i + 1 :])
            break
        if arg in ("-h", "--help"):
            opts.show_help = True
            return opts
        if arg == "--probe":
            opts.probe = True
        elif arg == "--probe-timeout":
            opts.probe_timeout = parse_positive_float_flag(arg, _need_val(arg))
        elif arg.startswith("--probe-timeout="):
            opts.probe_timeout = parse_positive_float_flag("--probe-timeout", arg.split("=", 1)[1])
        elif arg == "--ephemeral":
            opts.ephemeral = True
        elif arg == "--silent":
            opts.silent = True
            opts.quiet = True
        elif arg in ("--quiet", "--no-voice"):
            opts.quiet = True
        elif arg == "--workflow":
            opts.workflow = True
            opts.ephemeral = True
            opts.silent = True
            opts.quiet = True
        elif arg in ("-m", "--model"):
            val = _need_val(arg).strip()
            if not val:
                raise ValueError(f"{arg} value must not be empty")
            opts.model = val
        elif arg.startswith("--model="):
            val = arg.split("=", 1)[1].strip()
            if not val:
                raise ValueError("--model value must not be empty")
            opts.model = val
        elif arg == "--json-schema":
            opts.json_schema = normalize_json_schema_arg(_need_val(arg))
        elif arg.startswith("--json-schema="):
            opts.json_schema = normalize_json_schema_arg(arg.split("=", 1)[1])
        elif arg == "--max-tokens":
            opts.max_tokens = parse_positive_int_flag(arg, _need_val(arg))
        elif arg.startswith("--max-tokens="):
            opts.max_tokens = parse_positive_int_flag("--max-tokens", arg.split("=", 1)[1])
        elif arg in ("--timeout", "--print-timeout"):
            opts.print_timeout = _need_val(arg)
        elif arg == "--dangerously-skip-permissions":
            opts.skip_permissions = True
        elif arg == "--fallback":
            opts.fallback = _need_val(arg)
        elif arg == "--trace":
            opts.trace_file = _need_val(arg)
        elif arg == "--source":
            opts.source = _need_val(arg).strip() or None
        elif arg.startswith("--source="):
            opts.source = arg.split("=", 1)[1].strip() or None
        elif arg == "--parent-call-id":
            opts.parent_call_id = _need_val(arg).strip() or None
        elif arg.startswith("--parent-call-id="):
            opts.parent_call_id = arg.split("=", 1)[1].strip() or None
        elif arg == "--agy-arg":
            opts.extra_agy_args.append(_need_val(arg))
        else:
            opts.passthrough.append(arg)
        i += 1

    return opts


_AGY_VALUE_FLAGS = frozenset(
    {
        "--add-dir",
        "--agent",
        "--conversation",
        "-r",
        "--resume",
        "--effort",
        "-i",
        "--prompt-interactive",
        "--input-format",
        "--json-schema",
        "--log-file",
        "--mode",
        "-m",
        "--model",
        "--output-format",
        "--print-timeout",
        "--timeout",
        "--project",
        "--remote-agent",
        "--settings",
    }
)


def _resolve_workflow_prompt(opts: AgyCallOptions) -> tuple[str, list[str]]:
    flags: list[str] = list(opts.extra_agy_args)
    if opts.skip_permissions:
        flags.append("--dangerously-skip-permissions")
    positionals: list[str] = []
    i = 0
    n = len(opts.passthrough)
    while i < n:
        item = opts.passthrough[i]
        if item == "--":
            positionals.extend(opts.passthrough[i + 1 :])
            break
        if item in _AGY_VALUE_FLAGS and i + 1 < n:
            flags.extend([item, opts.passthrough[i + 1]])
            i += 2
            continue
        if item.startswith("-"):
            flags.append(item)
        else:
            positionals.append(item)
        i += 1

    if positionals:
        return " ".join(positionals), flags
    if not sys.stdin.isatty():
        text = sys.stdin.read()
        if text.strip():
            return text, flags
    raise ValueError("agy-call --workflow requires a prompt (positional argument or stdin)")


def _run_probe(env: dict[str, str], *, timeout_seconds: float) -> int:
    """Fast headless-agy liveness check: verifies binary + backend/auth reachability without a turn."""
    t0 = time.monotonic()
    sandbox_name = (env.get("SANDBOX_NAME") or env.get("SANDBOX") or "").strip()

    def _emit(payload: dict[str, Any]) -> None:
        print(json.dumps(payload, ensure_ascii=False))

    try:
        agy_bin = find_real_binary(
            "agy", env_override="PI_AGY_PATH", default_path="/usr/bin/agy", env=env
        )
    except FileNotFoundError as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        _emit(
            {
                "ok": False,
                "harness": "agy",
                "sandbox": sandbox_name,
                "binary": None,
                "duration_ms": duration_ms,
                "error": str(exc),
            }
        )
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR

    probe_env = dict(env)
    probe_env["HISTFILE"] = "/dev/null"
    probe_env["AGY_EPHEMERAL"] = "1"
    probe_env["MYPAI_PRINCIPAL_ROUTING"] = "0"
    probe_env["OMP_VOICE"] = "0"

    try:
        proc = subprocess.run(
            [agy_bin, "models"],
            env=probe_env,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
            check=False,
        )
    except subprocess.TimeoutExpired:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        err = f"agy models probe timed out after {timeout_seconds:g}s"
        _emit(
            {
                "ok": False,
                "harness": "agy",
                "sandbox": sandbox_name,
                "binary": agy_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return EXIT_TIMEOUT
    except OSError as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        err = f"failed to execute {agy_bin}: {exc}"
        _emit(
            {
                "ok": False,
                "harness": "agy",
                "sandbox": sandbox_name,
                "binary": agy_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return EXIT_ERROR

    duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
    if proc.returncode != 0:
        detail = (
            proc.stderr.strip()
            or proc.stdout.strip()
            or f"agy models exited with code {proc.returncode}"
        )[:400]
        _emit(
            {
                "ok": False,
                "harness": "agy",
                "sandbox": sandbox_name,
                "binary": agy_bin,
                "returncode": proc.returncode,
                "duration_ms": duration_ms,
                "error": detail,
            }
        )
        print(f"ERROR: {detail}", file=sys.stderr)
        return proc.returncode

    model_lines = [
        line.strip()
        for line in proc.stdout.splitlines()
        if line.strip() and not line.strip().lower().startswith("fetching available models")
    ]
    if not model_lines:
        err = "agy models returned no models"
        _emit(
            {
                "ok": False,
                "harness": "agy",
                "sandbox": sandbox_name,
                "binary": agy_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return EXIT_ERROR

    _emit(
        {
            "ok": True,
            "harness": "agy",
            "sandbox": sandbox_name,
            "binary": agy_bin,
            "models_count": len(model_lines),
            "duration_ms": duration_ms,
        }
    )
    return EXIT_OK


def _resolve_effective_max_tokens(opts: AgyCallOptions, env: Mapping[str, str]) -> int | None:
    if opts.max_tokens is not None:
        return opts.max_tokens
    raw_env = (env.get(MAX_OUTPUT_TOKENS_ENV) or "").strip()
    if raw_env:
        try:
            return parse_positive_int_flag(MAX_OUTPUT_TOKENS_ENV, raw_env)
        except ValueError:
            return None
    return None


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        opts = parse_args(raw_argv)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_USAGE

    if opts.show_help:
        print(_USAGE.rstrip())
        return EXIT_OK

    # Host-side dispatch: always enter the sandbox with --profile headless-agy.
    if not is_inside_sandbox():
        try:
            reexec_in_sandbox(
                sandbox_name="mypai",
                profile="headless-agy",
                command="agy-call",
                argv=raw_argv,
            )
        except FileNotFoundError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_NOT_FOUND

    env = dict(os.environ)
    if opts.probe:
        return _run_probe(env, timeout_seconds=opts.probe_timeout)

    try:
        agy_bin = find_real_binary(
            "agy", env_override="PI_AGY_PATH", default_path="/usr/bin/agy", env=env
        )
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR

    if opts.ephemeral:
        env["HISTFILE"] = "/dev/null"
        env["AGY_EPHEMERAL"] = "1"
        env["MYPAI_PRINCIPAL_ROUTING"] = "0"
    if opts.quiet or opts.silent:
        env["OMP_VOICE"] = "0"
    if opts.silent:
        env["MYPAI_PRINCIPAL_ROUTING"] = "0"

    effective_max_tokens = _resolve_effective_max_tokens(opts, env)
    if effective_max_tokens is not None:
        env[MAX_OUTPUT_TOKENS_ENV] = str(effective_max_tokens)

    headless_hint = bool(
        opts.ephemeral
        or opts.workflow
        or "-p" in opts.passthrough
        or "--print" in opts.passthrough
        or "acp" in opts.passthrough
    )
    caller_type = infer_caller_type(workflow=opts.workflow, headless=headless_hint)
    incoming_source = (env.get("MYPAI_CALLER_SOURCE") or "").strip()
    env.update(build_caller_env(harness="agy", caller_type=caller_type, llm="cloud"))
    if opts.source:
        env["MYPAI_CALLER_SOURCE"] = opts.source
    telemetry_source = opts.source or incoming_source or env["MYPAI_CALLER_SOURCE"]
    if not (env.get(ROUTER_CLIENT_ID_ENV) or "").strip():
        env[ROUTER_CLIENT_ID_ENV] = "agy"

    cmd: list[str] = [agy_bin]
    if opts.ephemeral:
        cmd.append("--disable-slash-commands")

    passthrough_model = extract_flag_value(
        [*opts.extra_agy_args, *opts.passthrough], ("-m", "--model")
    )
    if opts.model and not passthrough_model:
        cmd.extend(["--model", opts.model])
    passthrough_schema = extract_flag_value(
        [*opts.extra_agy_args, *opts.passthrough], ("--json-schema",)
    )
    if opts.json_schema and not passthrough_schema:
        cmd.extend(["--json-schema", opts.json_schema])

    telemetry_title = (
        (env.get(CALL_TITLE_ENV) or "").strip()
        or (env.get("MYPAI_SESSION_TITLE") or "").strip()
        or None
    )

    if opts.workflow:
        try:
            workflow_prompt, extra_flags = _resolve_workflow_prompt(opts)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_USAGE
        req_model = opts.model or extract_flag_value(extra_flags, ("-m", "--model"))
        req_conv = extract_flag_value(extra_flags, ("--conversation", "-r", "--resume"))
        telemetry_meta: dict[str, Any] = {"workflow": True, "ephemeral": opts.ephemeral}
        if effective_max_tokens is not None:
            telemetry_meta["max_output_tokens"] = effective_max_tokens
        telemetry = TurnTelemetry(
            runner="agy-call",
            lane="cloud",
            source=telemetry_source,
            parent_call_id=opts.parent_call_id,
            caller_type=caller_type,
            client_id=env.get(ROUTER_CLIENT_ID_ENV),
            model=req_model,
            session_id=req_conv,
            title=telemetry_title,
            harness_call="agy-call --workflow",
            resolved_model=req_model,
            metadata=telemetry_meta,
            environ=env,
        )
        telemetry.apply_child_env(env)
        cmd.extend(
            [
                "--output-format",
                "stream-json",
                "--print-timeout",
                opts.print_timeout,
                *extra_flags,
                f"-p={workflow_prompt}",
            ]
        )
        before_transcripts = snapshot_agy_brain_transcripts(env=env)
        telemetry_finished = False
        telemetry.start()
        live_thinking_parts: list[str] = []
        live_text_parts: list[str] = []
        live_tool_entries: dict[str, dict[str, Any]] = {}
        live_model = req_model or ""
        live_in_tok = 0
        live_cached_tok = 0
        live_out_tok = 0

        def _on_agy_line(raw_line: str) -> None:
            nonlocal live_model, live_in_tok, live_cached_tok, live_out_tok
            line = raw_line.strip()
            if not line.startswith("{"):
                return
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                return
            if not isinstance(ev, dict):
                return
            ev_type = str(ev.get("type") or "").lower()
            should_push = False
            force_push = False

            raw_model = ev.get("model") or ev.get("modelName")
            if isinstance(raw_model, str) and raw_model.strip():
                live_model = raw_model.strip()

            usage = ev.get("usage")
            if not isinstance(usage, dict) and isinstance(ev.get("message"), dict):
                usage = ev["message"].get("usage")
            if isinstance(usage, dict):
                live_in_tok = max(
                    live_in_tok,
                    int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
                )
                live_cached_tok = max(
                    live_cached_tok,
                    int(usage.get("cache_read_tokens") or usage.get("cached_input_tokens") or 0),
                )
                live_out_tok = max(
                    live_out_tok,
                    int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
                )
                should_push = True

            if ev_type in ("thinking", "reasoning"):
                delta = str(ev.get("delta") or ev.get("text") or ev.get("thinking") or "")
                if delta and sum(len(p) for p in live_thinking_parts) < 8192:
                    live_thinking_parts.append(delta)
                    should_push = True
            elif ev_type in ("assistant", "message", "text", "result"):
                msg = ev.get("message")
                if isinstance(msg, dict):
                    content = msg.get("content")
                    if isinstance(content, list):
                        for blk in content:
                            if not isinstance(blk, dict):
                                continue
                            btype = str(blk.get("type") or "").lower()
                            if btype == "tool_use":
                                tid = str(blk.get("id") or f"t-{len(live_tool_entries)}")
                                tname = str(blk.get("name") or "tool")
                                inp_raw = blk.get("input") or ""
                                prev = (
                                    inp_raw
                                    if isinstance(inp_raw, str)
                                    else json.dumps(inp_raw, ensure_ascii=False, default=str)
                                )[:240]
                                live_tool_entries[tid] = {
                                    "id": tid,
                                    "name": tname,
                                    "status": "running",
                                    "duration_ms": None,
                                    "preview": prev,
                                }
                                should_push = True
                                force_push = True
                            elif btype == "thinking":
                                ttxt = str(blk.get("thinking") or blk.get("text") or "")
                                if ttxt and sum(len(p) for p in live_thinking_parts) < 8192:
                                    live_thinking_parts.append(ttxt)
                                    should_push = True
                            elif btype == "text":
                                ttxt = str(blk.get("text") or "")
                                if ttxt and sum(len(p) for p in live_text_parts) < 4096:
                                    live_text_parts.append(ttxt)
                                    should_push = True
                raw_result = ev.get("result") or ev.get("delta")
                if isinstance(raw_result, str) and raw_result:
                    if sum(len(p) for p in live_text_parts) < 4096:
                        live_text_parts.append(raw_result)
                    should_push = True
            elif ev_type in ("tool_use", "tool_call"):
                tid = str(ev.get("id") or ev.get("tool_use_id") or f"t-{len(live_tool_entries)}")
                tname = str(ev.get("name") or ev.get("tool_name") or "tool")
                live_tool_entries[tid] = {
                    "id": tid,
                    "name": tname,
                    "status": "running",
                    "duration_ms": None,
                    "preview": str(ev.get("input") or "")[:240],
                }
                should_push = True
                force_push = True
            elif ev_type == "tool_result":
                tid = str(ev.get("tool_use_id") or ev.get("id") or "")
                if tid and tid in live_tool_entries:
                    live_tool_entries[tid]["status"] = "error" if ev.get("is_error") else "done"
                should_push = True
                force_push = True

            if should_push:
                telemetry.push_live(
                    model=live_model or req_model,
                    resolved_model=live_model or req_model,
                    tools=list(live_tool_entries.values())[-50:],
                    thinking="".join(live_thinking_parts),
                    text_preview="".join(live_text_parts),
                    input_tokens=live_in_tok,
                    cached_input_tokens=live_cached_tok,
                    output_tokens=live_out_tok,
                    status="running",
                    force=force_push,
                )
                telemetry.update(
                    model=live_model or req_model,
                    resolved_model=live_model or req_model,
                    input_tokens=live_in_tok,
                    cached_input_tokens=live_cached_tok,
                    output_tokens=live_out_tok,
                    metadata={"tool_count": len(live_tool_entries)},
                    min_db_interval_seconds=15.0,
                )

        try:
            wf_rc, raw_stdout, raw_stderr = _run_agy_workflow_subprocess(
                cmd,
                env=env,
                on_stdout_line=_on_agy_line,
            )
            if opts.trace_file:
                trace_path = Path(opts.trace_file).expanduser()
                trace_path.parent.mkdir(parents=True, exist_ok=True)
                trace_path.write_text(raw_stdout, encoding="utf-8")
            if raw_stderr:
                sys.stderr.write(raw_stderr)
            meta = extract_agy_stream_json_meta(raw_stdout)
            resolved_conv_id = meta.get("conversation_id") or req_conv
            resolved_model = meta.get("model")
            in_tok = meta.get("input_tokens")
            cached_tok = meta.get("cached_input_tokens")
            out_tok = meta.get("output_tokens")
            session_size_bytes = len(raw_stdout.encode("utf-8"))

            # Backfill model and PLANNER_RESPONSE token usage from transcript.jsonl when
            # stream-json omits model or token counters.
            tokens_missing = (in_tok is None and out_tok is None) or (
                (in_tok or 0) == 0 and (out_tok or 0) == 0
            )
            if not resolved_model or tokens_missing:
                tx_path = resolve_agy_transcript_path(
                    conversation_id=resolved_conv_id,
                    transcript_path=meta.get("transcript_path"),
                    env=env,
                )
                if tx_path is None:
                    detected = find_single_updated_agy_transcript(before_transcripts, env=env)
                    if detected is not None:
                        detected_cid, tx_path = detected
                        resolved_conv_id = resolved_conv_id or detected_cid
                if tx_path is None and env.get("ANTIGRAVITY_CONVERSATION_ID"):
                    tx_path = resolve_agy_transcript_path(
                        conversation_id=env.get("ANTIGRAVITY_CONVERSATION_ID"),
                        env=env,
                    )
                if tx_path is not None:
                    tx_meta = read_agy_transcript_meta(tx_path)
                    if tx_meta is not None:
                        if not resolved_model and tx_meta.get("model"):
                            resolved_model = tx_meta["model"]
                        if tokens_missing and (
                            (tx_meta.get("input_tokens") or 0) > 0
                            or (tx_meta.get("output_tokens") or 0) > 0
                        ):
                            in_tok = tx_meta["input_tokens"]
                            cached_tok = tx_meta["cached_input_tokens"]
                            out_tok = tx_meta["output_tokens"]
                        if tx_meta.get("session_size_bytes") is not None:
                            session_size_bytes = int(tx_meta["session_size_bytes"])

            final_model = resolved_model or req_model
            telemetry.resolved_model = final_model
            telemetry.session_size_bytes = session_size_bytes
            raw_cost = meta.get("cost_usd")
            if (
                isinstance(raw_cost, (int, float))
                and not isinstance(raw_cost, bool)
                and raw_cost >= 0
            ):
                telemetry.cost_usd = float(raw_cost)
            wf_status = exit_code_to_telemetry_status(wf_rc)
            err_sum = (
                (raw_stderr.strip() or f"agy exited with code {wf_rc}") if wf_rc != 0 else None
            )
            telemetry.finish(
                status=wf_status,
                model=final_model,
                session_id=resolved_conv_id,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                error_summary=err_sum,
            )
            telemetry_finished = True
        finally:
            if not telemetry_finished:
                telemetry.finish(
                    status="cancelled",
                    model=req_model,
                    error_summary="agy-call interrupted before completion",
                )
        if wf_rc != 0:
            return wf_rc
        extracted = extract_agy_stream_json_text(raw_stdout)
        if extracted:
            print(extracted)
        elif opts.fallback:
            print(opts.fallback)
        return EXIT_OK

    if opts.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(opts.extra_agy_args)
    cmd.extend(opts.passthrough)

    if opts.ephemeral:
        req_model = opts.model or passthrough_model
        ephem_meta: dict[str, Any] = {"workflow": False, "ephemeral": True}
        if effective_max_tokens is not None:
            ephem_meta["max_output_tokens"] = effective_max_tokens
        telemetry = TurnTelemetry(
            runner="agy-call",
            lane="cloud",
            source=telemetry_source,
            parent_call_id=opts.parent_call_id,
            caller_type=caller_type,
            client_id=env.get(ROUTER_CLIENT_ID_ENV),
            model=req_model,
            title=telemetry_title,
            harness_call="agy-call --ephemeral",
            resolved_model=req_model,
            metadata=ephem_meta,
            environ=env,
        )
        telemetry.apply_child_env(env)
        before_transcripts = snapshot_agy_brain_transcripts(env=env)
        telemetry_finished = False
        telemetry.start()
        try:
            proc = subprocess.run(cmd, env=env, check=False)
            resolved_conv_id: str | None = None
            resolved_model: str | None = None
            in_tok: int | None = None
            cached_tok: int | None = None
            out_tok: int | None = None
            tx_path: Path | None = None
            detected = find_single_updated_agy_transcript(before_transcripts, env=env)
            if detected is not None:
                resolved_conv_id, tx_path = detected
            if tx_path is not None:
                tx_meta = read_agy_transcript_meta(tx_path)
                if tx_meta is not None:
                    if tx_meta.get("model"):
                        resolved_model = tx_meta["model"]
                    if (tx_meta.get("input_tokens") or 0) > 0 or (
                        tx_meta.get("output_tokens") or 0
                    ) > 0:
                        in_tok = tx_meta["input_tokens"]
                        cached_tok = tx_meta["cached_input_tokens"]
                        out_tok = tx_meta["output_tokens"]
                    if tx_meta.get("session_size_bytes") is not None:
                        telemetry.session_size_bytes = int(tx_meta["session_size_bytes"])
                    if isinstance(tx_meta.get("cost_usd"), (int, float)):
                        telemetry.cost_usd = float(tx_meta["cost_usd"])
            final_model = resolved_model or req_model
            telemetry.resolved_model = final_model
            telemetry.finish(
                status=exit_code_to_telemetry_status(proc.returncode),
                model=final_model,
                session_id=resolved_conv_id,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                error_summary=f"agy exited with code {proc.returncode}"
                if proc.returncode != 0
                else None,
            )
            telemetry_finished = True
            return proc.returncode
        finally:
            if not telemetry_finished:
                telemetry.finish(
                    status="cancelled",
                    model=req_model,
                    error_summary="agy-call interrupted before completion",
                )

    propagate_call_env(env, parent_call_id=opts.parent_call_id)
    os.execvpe(agy_bin, cmd, env)


if __name__ == "__main__":
    raise SystemExit(main())
