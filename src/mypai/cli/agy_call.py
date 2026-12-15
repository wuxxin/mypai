"""Unified Python CLI runner for Antigravity CLI (`agy-call`).

Replaces the legacy `ephemeral-agy` and `dagu-agy` bash wrappers with a single
sandbox-aware CLI that selects `--profile headless-agy` on the host and
auto-exports `MYPAI_CALLER_{SOURCE,TYPE,LLM}`.
"""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from mypai.cli.common import (
    build_caller_env,
    extract_agy_stream_json_text,
    find_real_binary,
    infer_caller_type,
    is_inside_sandbox,
    reexec_in_sandbox,
)

_USAGE = """Usage: agy-call [options] [-- <agy-args...>]

Options:
  --ephemeral                     Stateless worker (AGY_EPHEMERAL=1, --disable-slash-commands, MYPAI_PRINCIPAL_ROUTING=0)
  --silent, --quiet               Disable voice & principal routing (MYPAI_PRINCIPAL_ROUTING=0, OMP_VOICE=0)
  --workflow                      Workflow mode (implies --ephemeral --silent, --output-format stream-json, extracts result)
  --timeout, --print-timeout VAL  Print timeout for --workflow (default: 5m)
  --dangerously-skip-permissions  Forward --dangerously-skip-permissions to agy
  --fallback TEXT                 Fallback text for --workflow when agy emits no result text
  --trace FILE                    Write raw JSONL output to FILE in --workflow mode
  --agy-arg ARG                   Extra argument forwarded to agy (repeatable)
  -h, --help                      Show this help
"""


@dataclass
class AgyCallOptions:
    ephemeral: bool = False
    silent: bool = False
    workflow: bool = False
    print_timeout: str = "5m"
    skip_permissions: bool = False
    fallback: str = ""
    trace_file: str | None = None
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
        if arg == "--ephemeral":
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
    env.update(build_caller_env(harness="agy", caller_type=caller_type, llm="cloud"))

    cmd: list[str] = [agy_bin]
    if opts.ephemeral:
        cmd.append("--disable-slash-commands")

    if opts.workflow:
        try:
            workflow_prompt, extra_flags = _resolve_workflow_prompt(opts)
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        cmd.extend(
            [
                "--output-format",
                "stream-json",
                "--print-timeout",
                opts.print_timeout,
                *extra_flags,
                "-p",
                "--",
                workflow_prompt,
            ]
        )
        proc = subprocess.run(cmd, env=env, capture_output=True, text=True, check=False)
        if opts.trace_file:
            trace_path = Path(opts.trace_file).expanduser()
            trace_path.parent.mkdir(parents=True, exist_ok=True)
            trace_path.write_text(proc.stdout, encoding="utf-8")
        if proc.stderr:
            sys.stderr.write(proc.stderr)
        if proc.returncode != 0:
            return proc.returncode
        extracted = extract_agy_stream_json_text(proc.stdout)
        if extracted:
            print(extracted)
        elif opts.fallback:
            print(opts.fallback)
        return 0

    if opts.skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(opts.extra_agy_args)
    cmd.extend(opts.passthrough)
    os.execvpe(agy_bin, cmd, env)


if __name__ == "__main__":
    raise SystemExit(main())
