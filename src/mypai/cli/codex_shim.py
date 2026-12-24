"""codex-shim - Fail-local `codex exec` compatibility shim backed by Oh My Pi (omp).

Implements the exact LifeOS ``Inference.ts:796-850`` ``codex exec`` CLI surface:
``codex exec --model <m> [-c model_reasoning_effort=<e>] --sandbox read-only
--skip-git-repo-check --ephemeral --cd <cwd> -o <finalFile> [-i <img>...] -``
"""

from __future__ import annotations

import os
import sys
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from mypai.cli.common import find_real_binary, parse_omp_events
from mypai.cli.shim_common import (
    DEFAULT_EFFORT,
    DEFAULT_MODEL,
    LIFEOS_ROUTER_CLIENT_ID,
    ROUTER_CLIENT_ID_ENV,
    ShimError,
    build_isolated_omp_command,
    resolve_effort,
    resolve_model,
    run_omp,
    stage_image_paths,
)
from mypai.cli.telemetry import PARENT_CALL_ID_ENV, TurnTelemetry

VERSION = "1.0.0"
VERSION_BANNER = f"{VERSION} (codex-shim omp backend)"

SESSION_ID_ENV = "OMP_SESSION_ID"

_USAGE = """codex-shim - Fail-local Codex CLI compatibility shim for LifeOS inference via omp

Usage:
  codex exec [options] [prompt | -]

Options:
  -m, --model <model>                 Requested model (cloud / CROSS_VENDOR.openai* mapped to $LIFEOS_TOOLS_MODEL_NAME)
  -c, --config <key=value>            Config override (reads model_reasoning_effort=<effort>)
  -s, --sandbox <mode>                Sandbox mode (accepted; isolated --no-tools is always read-only)
  --skip-git-repo-check               Accepted no-op
  --ephemeral                         Accepted no-op (always ephemeral)
  -C, --cd <dir>                      Working directory
  -o, --output-last-message <file>    Write final assistant output to <file>
  -i, --image <path>                  Attach image file (repeatable)
  --output-schema <path|json>         Optional JSON output schema forwarded to omp
  --source <str>                      Provenance source label
  --parent-call-id <id>               Parent turn telemetry call ID
  -h, --help                          Show this help message and exit
  -v, -V, --version                   Show version and exit
"""

_VALUE_FLAGS: frozenset[str] = frozenset(
    {
        "-m",
        "--model",
        "-c",
        "--config",
        "-s",
        "--sandbox",
        "-C",
        "--cd",
        "-o",
        "--output-last-message",
        "-i",
        "--image",
        "--output-schema",
        "--source",
        "--parent-call-id",
        "--color",
        "-p",
        "--profile",
        "--add-dir",
    }
)

_BOOL_FLAGS: frozenset[str] = frozenset(
    {
        "--skip-git-repo-check",
        "--ephemeral",
        "--json",
        "--full-auto",
        "--oss",
        "--dangerously-bypass-approvals-and-sandbox",
    }
)


@dataclass
class CodexConfig:
    subcommand: str = ""
    cli_model: str = ""
    cli_effort: str = ""
    sandbox_mode: str = "read-only"
    cwd: str | None = None
    output_file: str | None = None
    images: list[str] = field(default_factory=list)
    output_schema: str | None = None
    source: str | None = None
    parent_call_id: str | None = None
    prompt_from_stdin: bool = False
    positional_args: list[str] = field(default_factory=list)
    show_help: bool = False
    show_version: bool = False


def _parse_config_override(config: CodexConfig, raw: str) -> None:
    if "=" not in raw:
        return
    key, val = raw.split("=", 1)
    if key.strip() == "model_reasoning_effort":
        config.cli_effort = val.strip().strip("\"'")


def _apply_value_flag(config: CodexConfig, flag: str, value: str) -> None:
    if flag in ("-m", "--model"):
        config.cli_model = value.strip()
    elif flag in ("-c", "--config"):
        _parse_config_override(config, value)
    elif flag in ("-s", "--sandbox"):
        config.sandbox_mode = value.strip()
    elif flag in ("-C", "--cd"):
        config.cwd = value.strip() or None
    elif flag in ("-o", "--output-last-message"):
        config.output_file = value.strip() or None
    elif flag in ("-i", "--image"):
        if value.strip():
            config.images.append(value.strip())
    elif flag == "--output-schema":
        config.output_schema = value.strip() or None
    elif flag == "--source":
        config.source = value.strip() or None
    elif flag == "--parent-call-id":
        config.parent_call_id = value.strip() or None


def parse_args(argv: list[str]) -> CodexConfig:
    config = CodexConfig()
    if not argv:
        config.show_help = True
        return config

    i = 0
    total = len(argv)

    # Top-level help/version before subcommand
    if argv[0] in ("-h", "--help"):
        config.show_help = True
        return config
    if argv[0] in ("-v", "-V", "--version"):
        config.show_version = True
        return config

    if not argv[0].startswith("-"):
        config.subcommand = argv[0]
        i = 1

    while i < total:
        arg = argv[i]
        if arg in ("-h", "--help"):
            config.show_help = True
            return config
        if arg in ("-v", "-V", "--version"):
            config.show_version = True
            return config
        if arg == "--":
            config.positional_args.extend(argv[i + 1 :])
            break
        if arg == "-":
            config.prompt_from_stdin = True
            i += 1
        elif arg.startswith("--") and "=" in arg:
            flag, value = arg.split("=", 1)
            if flag in _VALUE_FLAGS:
                _apply_value_flag(config, flag, value)
            i += 1
        elif arg in _BOOL_FLAGS:
            i += 1
        elif arg in _VALUE_FLAGS:
            if i + 1 >= total:
                raise ValueError(f"Missing value for {arg}")
            _apply_value_flag(config, arg, argv[i + 1])
            i += 2
        elif arg.startswith("-"):
            # Skip unknown option cleanly without swallowing trailing '-' stdin marker.
            if i + 1 < total and not argv[i + 1].startswith("-"):
                i += 2
            else:
                i += 1
        else:
            config.positional_args.append(arg)
            i += 1

    return config


def child_environment(
    session_id: str,
    *,
    call_id: str | None = None,
    environ: dict[str, str] | os._Environ[str] | None = None,
) -> dict[str, str]:
    """Build isolated fail-local child env with ``MYPAI_ROUTER_CLIENT_ID=lifeos``."""
    env = dict(os.environ if environ is None else environ)
    for key in list(env):
        if key.startswith("OPENAI_API_KEY") or key.startswith("ANTHROPIC_API_KEY"):
            env.pop(key, None)
    env[SESSION_ID_ENV] = session_id
    env["OMP_EPHEMERAL"] = "1"
    env[ROUTER_CLIENT_ID_ENV] = LIFEOS_ROUTER_CLIENT_ID
    env["MYPAI_PRINCIPAL_ROUTING"] = "0"
    env["OMP_VOICE"] = "0"
    if call_id:
        env[PARENT_CALL_ID_ENV] = call_id
    return env


def main(argv: list[str] | None = None, *, stdin_text: str | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        config = parse_args(raw_argv)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if config.show_help:
        print(_USAGE.rstrip())
        return 0
    if config.show_version:
        print(VERSION_BANNER)
        return 0

    if config.subcommand != "exec":
        print(
            f"ERROR: codex-shim only supports 'codex exec ...' (got {config.subcommand or '<none>'!r})",
            file=sys.stderr,
        )
        return 2

    if config.prompt_from_stdin:
        prompt_text = sys.stdin.read() if stdin_text is None else stdin_text
    elif config.positional_args:
        prompt_text = " ".join(config.positional_args)
    elif stdin_text is not None:
        prompt_text = stdin_text
    elif not sys.stdin.isatty():
        prompt_text = sys.stdin.read()
    else:
        prompt_text = ""

    if not prompt_text.strip():
        print("ERROR: No prompt provided on stdin or positional arguments", file=sys.stderr)
        return 1

    target_model = resolve_model(config.cli_model)
    target_effort = resolve_effort(config.cli_effort)
    sid = str(uuid.uuid4())

    telemetry = TurnTelemetry(
        runner="codex-shim",
        lane="local",
        source=config.source,
        parent_call_id=config.parent_call_id,
        client_id=LIFEOS_ROUTER_CLIENT_ID,
        model=target_model,
        session_id=sid,
        metadata={
            "requested_model": config.cli_model or None,
            "effort": target_effort,
            "image_count": len(config.images),
        },
    )

    try:
        attachment_args = stage_image_paths(config.images)
    except ShimError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    try:
        omp_bin = find_real_binary("omp", env_override="PI_OMP_PATH", default_path="/usr/bin/omp")
    except FileNotFoundError:
        print("ERROR: omp executable not found on PATH", file=sys.stderr)
        return 1

    target_cwd: str | None = None
    if config.cwd:
        cwd_path = Path(config.cwd).expanduser()
        if not cwd_path.is_dir():
            print(f"ERROR: --cd directory does not exist: {cwd_path}", file=sys.stderr)
            return 1
        target_cwd = str(cwd_path)

    prompt_flags: list[str] = []
    if config.output_schema:
        prompt_flags.extend(["--output-schema", config.output_schema])

    child_env = child_environment(sid, call_id=telemetry.call_id)
    cmd = build_isolated_omp_command(
        omp_bin,
        target_model,
        target_effort,
        ["--no-tools"],
        prompt_flags,
        attachment_args,
        session_id=sid,
        cwd=target_cwd,
    )

    telemetry.start()
    run_res = run_omp(cmd, prompt_text, child_env, cwd=target_cwd)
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
            "cancelled" if run_res.returncode >= 128 or parsed.stop_reason == "aborted" else "error"
        )
        telemetry.finish(
            status=status,
            model=parsed.model_name,
            input_tokens=parsed.usage.input_tokens,
            cached_input_tokens=parsed.usage.cache_read_input_tokens,
            output_tokens=parsed.usage.output_tokens,
            error_summary=err,
        )
        print(err, file=sys.stderr)
        return run_res.returncode if run_res.returncode != 0 else 1

    if config.output_file:
        out_path = Path(config.output_file).expanduser()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(parsed.assistant_text, encoding="utf-8")

    telemetry.finish(
        status="done",
        model=parsed.model_name,
        input_tokens=parsed.usage.input_tokens,
        cached_input_tokens=parsed.usage.cache_read_input_tokens,
        output_tokens=parsed.usage.output_tokens,
    )

    print(parsed.assistant_text)
    return 0


__all__ = [
    "CodexConfig",
    "DEFAULT_EFFORT",
    "DEFAULT_MODEL",
    "VERSION",
    "VERSION_BANNER",
    "child_environment",
    "main",
    "parse_args",
    "resolve_effort",
    "resolve_model",
]


if __name__ == "__main__":
    raise SystemExit(main())
