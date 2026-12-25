"""Unified Python CLI runner for Antigravity CLI (`agy-call`).

Replaces the legacy `ephemeral-agy` and `dagu-agy` bash wrappers with a single
sandbox-aware CLI that selects `--profile headless-agy` on the host and
auto-exports `MYPAI_CALLER_{SOURCE,TYPE,LLM}`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from mypai.cli.common import (
    build_caller_env,
    extract_agy_stream_json_meta,
    extract_agy_stream_json_text,
    find_real_binary,
    find_single_updated_agy_transcript,
    infer_caller_type,
    is_inside_sandbox,
    read_agy_transcript_meta,
    reexec_in_sandbox,
    resolve_agy_transcript_path,
    snapshot_agy_brain_transcripts,
)
from mypai.cli.telemetry import (
    CALL_TITLE_ENV,
    PARENT_CALL_ID_ENV,
    ROUTER_CLIENT_ID_ENV,
    TurnTelemetry,
)

_USAGE = """Usage: agy-call [options] [-- <agy-args...>]

Options:
  --probe                         Fast liveness check (headless-agy sandbox + agy binary + backend/auth)
  --probe-timeout SEC             Timeout in seconds for --probe (default: 15)
  --ephemeral                     Stateless worker (AGY_EPHEMERAL=1, --disable-slash-commands, MYPAI_PRINCIPAL_ROUTING=0)
  --silent, --quiet               Disable voice & principal routing (MYPAI_PRINCIPAL_ROUTING=0, OMP_VOICE=0)
  --workflow                      Workflow mode (implies --ephemeral --silent, --output-format stream-json, extracts result)
  --timeout, --print-timeout VAL  Print timeout for --workflow (default: 5m)
  --dangerously-skip-permissions  Forward --dangerously-skip-permissions to agy
  --fallback TEXT                 Fallback text for --workflow when agy emits no result text
  --trace FILE                    Write raw JSONL output to FILE in --workflow mode
  --source VAL                    Provenance source label (default: $MYPAI_CALLER_SOURCE)
  --parent-call-id VAL            Parent turn telemetry call ID (default: $MYPAI_PARENT_CALL_ID)
  --agy-arg ARG                   Extra argument forwarded to agy (repeatable)
  -h, --help                      Show this help
"""

DEFAULT_PROBE_TIMEOUT_SECONDS = 15.0


class _RichTurnTelemetry(TurnTelemetry):
    """TurnTelemetry subclass adding Phase 18 top-level metadata columns."""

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
class AgyCallOptions:
    probe: bool = False
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS
    ephemeral: bool = False
    silent: bool = False
    workflow: bool = False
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
            raw_pt = _need_val(arg)
            try:
                pt = float(raw_pt)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid --probe-timeout {raw_pt!r}: expected positive number"
                ) from exc
            if pt <= 0:
                raise ValueError("--probe-timeout must be > 0")
            opts.probe_timeout = pt
        elif arg.startswith("--probe-timeout="):
            raw_pt = arg.split("=", 1)[1]
            try:
                pt = float(raw_pt)
            except ValueError as exc:
                raise ValueError(
                    f"Invalid --probe-timeout {raw_pt!r}: expected positive number"
                ) from exc
            if pt <= 0:
                raise ValueError("--probe-timeout must be > 0")
            opts.probe_timeout = pt
        elif arg == "--ephemeral":
            opts.ephemeral = True
        elif arg in ("--silent", "--quiet"):
            opts.silent = True
        elif arg == "--workflow":
            opts.workflow = True
            opts.ephemeral = True
            opts.silent = True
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


def _extract_flag_value(args: list[str], names: tuple[str, ...]) -> str | None:
    i = 0
    n = len(args)
    while i < n:
        tok = args[i]
        if tok == "--":
            break
        for name in names:
            if tok == name and i + 1 < n:
                return args[i + 1].strip() or None
            if tok.startswith(f"{name}="):
                return tok.split("=", 1)[1].strip() or None
        i += 1
    return None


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
                "sandbox": sandbox_name,
                "binary": None,
                "duration_ms": duration_ms,
                "error": str(exc),
            }
        )
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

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
                "sandbox": sandbox_name,
                "binary": agy_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return 124
    except OSError as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        err = f"failed to execute {agy_bin}: {exc}"
        _emit(
            {
                "ok": False,
                "sandbox": sandbox_name,
                "binary": agy_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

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
                "sandbox": sandbox_name,
                "binary": agy_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return 1

    _emit(
        {
            "ok": True,
            "sandbox": sandbox_name,
            "binary": agy_bin,
            "models_count": len(model_lines),
            "duration_ms": duration_ms,
        }
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        opts = parse_args(raw_argv)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if opts.show_help:
        print(_USAGE.rstrip())
        return 0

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
            return 127

    env = dict(os.environ)
    if opts.probe:
        return _run_probe(env, timeout_seconds=opts.probe_timeout)

    try:
        agy_bin = find_real_binary(
            "agy", env_override="PI_AGY_PATH", default_path="/usr/bin/agy", env=env
        )
    except FileNotFoundError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if opts.ephemeral:
        env["HISTFILE"] = "/dev/null"
        env["AGY_EPHEMERAL"] = "1"
        env["MYPAI_PRINCIPAL_ROUTING"] = "0"
    if opts.silent:
        env["MYPAI_PRINCIPAL_ROUTING"] = "0"
        env["OMP_VOICE"] = "0"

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

    if opts.workflow:
        try:
            workflow_prompt, extra_flags = _resolve_workflow_prompt(opts)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        req_model = _extract_flag_value(extra_flags, ("-m", "--model"))
        req_conv = _extract_flag_value(extra_flags, ("--conversation", "-r", "--resume"))
        telemetry_title = (
            (env.get(CALL_TITLE_ENV) or "").strip()
            or (env.get("MYPAI_SESSION_TITLE") or "").strip()
            or None
        )
        telemetry = _RichTurnTelemetry(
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
            metadata={"workflow": True, "ephemeral": opts.ephemeral},
            environ=env,
        )
        env["MYPAI_CALL_ID"] = telemetry.call_id
        env[PARENT_CALL_ID_ENV] = telemetry.call_id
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
        telemetry.start()
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if opts.trace_file:
            trace_path = Path(opts.trace_file).expanduser()
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            trace_path.write_text(proc.stdout, encoding="utf-8")
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        meta = extract_agy_stream_json_meta(proc.stdout)
        resolved_conv_id = meta.get("conversation_id") or req_conv
        resolved_model = meta.get("model")
        in_tok = meta.get("input_tokens")
        cached_tok = meta.get("cached_input_tokens")
        out_tok = meta.get("output_tokens")
        session_size_bytes = len(proc.stdout.encode("utf-8"))

        # Backfill model and PLANNER_RESPONSE token usage from transcript.jsonl when
        # stream-json omits model or token counters.
        tokens_missing = (in_tok is None and out_tok is None) or (
            (in_tok or 0) == 0 and (out_tok or 0) == 0
        )
        if not resolved_model or tokens_missing:
            tx_path = resolve_agy_transcript_path(
                conversation_id=resolved_conv_id or env.get("ANTIGRAVITY_CONVERSATION_ID"),
                transcript_path=meta.get("transcript_path"),
                env=env,
            )
            if tx_path is None:
                detected = find_single_updated_agy_transcript(before_transcripts, env=env)
                if detected is not None:
                    detected_cid, tx_path = detected
                    resolved_conv_id = resolved_conv_id or detected_cid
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
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool) and raw_cost >= 0:
            telemetry.cost_usd = float(raw_cost)
        telemetry.finish(
            status="done" if proc.returncode == 0 else "error",
            model=final_model,
            session_id=resolved_conv_id,
            input_tokens=in_tok,
            cached_input_tokens=cached_tok,
            output_tokens=out_tok,
            error_summary=(proc.stderr.strip() or f"agy exited with code {proc.returncode}")
            if proc.returncode != 0
            else None,
        )
        if proc.returncode != 0:
            return proc.returncode
        extracted = extract_agy_stream_json_text(proc.stdout)
        if extracted:
            print(extracted)
        elif opts.fallback:
            print(opts.fallback)
        return 0

    if opts.parent_call_id:
        env[PARENT_CALL_ID_ENV] = opts.parent_call_id
    if opts.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(opts.extra_agy_args)
    cmd.extend(opts.passthrough)
    os.execvpe(agy_bin, cmd, env)


if __name__ == "__main__":
    raise SystemExit(main())
