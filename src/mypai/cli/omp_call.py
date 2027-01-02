"""Unified Python CLI runner for Oh-My-Pi (`omp-call`).

Replaces the legacy `lifeos`, `ephemeral-omp`, `ephemeral-lifeos`, `dagu-omp`,
and `dagu-lifeos` bash wrappers with a single fail-closed, sandbox-aware CLI.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from mypai.cli.common import (
    DEFAULT_EPHEMERAL_MAX_OUTPUT_TOKENS,
    DEFAULT_PROBE_TIMEOUT_SECONDS,
    EXIT_ERROR,
    EXIT_NOT_FOUND,
    EXIT_OK,
    EXIT_TIMEOUT,
    EXIT_USAGE,
    build_caller_env,
    exit_code_to_telemetry_status,
    extract_flag_value,
    extract_omp_json_text,
    find_real_binary,
    infer_caller_type,
    is_inside_sandbox,
    normalize_json_schema_arg,
    parse_omp_events,
    parse_positive_float_flag,
    parse_positive_int_flag,
    reexec_in_sandbox,
)
from mypai.cli.shim_common import (
    LIFEOS_ROUTER_CLIENT_ID,
    ROUTER_CLIENT_ID_ENV,
)
from mypai.cli.telemetry import (
    CALL_ID_ENV,
    CALL_SOURCE_ENV,
    CALLER_TYPE_ENV,
    MAX_OUTPUT_TOKENS_ENV,
    TurnTelemetry,
    propagate_call_env,
    sanitize_call_id,
)
from mypai.defaults import (
    DEFAULT_LOCAL_CHAT_MODEL,
    DEFAULT_OMP_CLOUD_MODEL,
    default_lifeos_cwd,
    default_lifeos_dir,
)
from mypai.ingest.learning import load_local_additions_text

_ORIG_SUBPROCESS_RUN = subprocess.run


def _run_workflow_subprocess(
    cmd: list[str],
    *,
    workflow_prompt: str,
    env: dict[str, str],
    on_stdout_line: Any,
) -> tuple[int, str, str]:
    """Run ``omp -p --mode=json``, streaming stdout lines via Popen when ``subprocess.run`` is unpatched."""
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            input=workflow_prompt,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        raw_stdout = proc.stdout or ""
        raw_stderr = proc.stderr or ""
        if raw_stderr:
            sys.stderr.write(raw_stderr)
        for raw_line in raw_stdout.splitlines(keepends=True):
            on_stdout_line(raw_line)
        return proc.returncode, raw_stdout, raw_stderr

    stdout_lines: list[str] = []
    stderr_chunks: list[str] = []
    wf_proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
        bufsize=1,
    )
    wf_stdin = wf_proc.stdin
    wf_stderr = wf_proc.stderr

    def _feed_stdin() -> None:
        try:
            if wf_stdin is not None:
                wf_stdin.write(workflow_prompt)
                wf_stdin.close()
        except OSError:
            pass

    def _drain_stderr() -> None:
        try:
            if wf_stderr is not None:
                for chunk in wf_stderr:
                    stderr_chunks.append(chunk)
                    sys.stderr.write(chunk)
                    sys.stderr.flush()
        except OSError:
            pass

    stdin_thread = threading.Thread(target=_feed_stdin, daemon=True)
    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stdin_thread.start()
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
        stdin_thread.join(timeout=2.0)
        stderr_thread.join(timeout=2.0)
    return wf_proc.returncode, "".join(stdout_lines), "".join(stderr_chunks)


def resolve_omp_cloud_model(env: Mapping[str, str] | None = None) -> str:
    """Resolve the default cloud model for ``omp-call --cloud`` when caller omits ``-m``/``--model``."""
    source = os.environ if env is None else env
    override = (source.get("MYPAI_OMP_CLOUD_MODEL") or "").strip()
    return override or DEFAULT_OMP_CLOUD_MODEL


_EPHEMERAL_SYMLINKS = (
    "models.yml",
    "lsp.json",
    "mcp.json",
    "extensions",
    "skills",
    "tools",
    "commands",
    "prompts",
    "APPEND_SYSTEM.md",
    "COMMUNICATION_STYLE.md",
    "RULES.md",
    "rules",
)

LOCAL_PERSONA_ENV = "MYPAI_OMP_LOCAL_PERSONA"
_MEDIA_MODEL_KINDS: frozenset[str] = frozenset({"image", "tts", "stt"})


_USAGE = """Usage: omp-call --local|--cloud [options] [-- <omp-args...>]

Required mode (mutually exclusive; --probe defaults to --local if omitted):
  --local                     Run against local inference (MYPAI_CALLER_LLM=local)
  --cloud                     Run against cloud inference (MYPAI_CALLER_LLM=cloud; rejects --lifeos)

Options:
  --probe                     Fast liveness check (sandbox + omp binary + config/mount; no LLM turn)
  --probe-timeout SEC         Timeout in seconds for --probe (default: 15)
  --lifeos                    Load LifeOS config & prompts (requires --local; selects --profile local-lifeos on host)
  --ephemeral                 Stateless run (memory.backend=off, --no-session, --only-mcp=mypai, AGY_EPHEMERAL=1)
  --silent                    Disable voice & principal routing (OMP_VOICE=0, MYPAI_PRINCIPAL_ROUTING=0)
  --quiet, --no-voice         Disable local TTS voice only (OMP_VOICE=0; keeps principal routing)
  --workflow                  Workflow mode (implies --ephemeral --silent, runs -p --mode=json, extracts final text)
  -m, --model VAL             Explicit model identifier forwarded to omp (--model VAL)
  --json-schema VAL           JSON schema string or file path (translated to omp --output-schema)
  --max-tokens N              Explicit output-token budget (sets MYPAI_MAX_OUTPUT_TOKENS and ephemeral models.yml maxTokens)
  --rpc                       Run omp in headless RPC mode (--mode=rpc)
  --rpc-ui                    Run omp in headless RPC UI mode (--mode=rpc-ui --no-ui)
  --no-lifeos-prompt          Skip LifeOS startup prompt (CONSTITUTION.md + StartupContext files + LIFEOS_OMP_APPEND_SYSTEM.md)
  --no-local-persona          Skip local-only ~/.omp/agent/PERSONA.local.md projection on --local runs
  --config-overlay PATH       Layer an extra omp config YAML (repeatable)
  --cwd DIR                   Working directory passed to omp (--cwd)
  --name VAL                  Agent name (--agent-name=VAL)
  --session-id VAL            Session ID (--session-id=VAL)
  --peers-role VAL            Export PEERS_ROLE=VAL
  --append-prompt-file PATH   Append prompt file to system prompt (repeatable)
  --append-prompt-text TEXT   Append inline text to system prompt (repeatable)
  --fallback TEXT             Fallback text for --workflow when assistant emits no text
  --trace FILE                Write raw JSONL output to FILE in --workflow mode
  --source VAL                Provenance source label (default: $MYPAI_CALLER_SOURCE)
  --parent-call-id VAL        Parent turn telemetry call ID (default: $MYPAI_PARENT_CALL_ID)
  --omp-arg ARG               Extra argument forwarded to omp (repeatable)
  -h, --help                  Show this help
"""


@dataclass
class OmpCallOptions:
    llm_mode: str = ""  # "local" | "cloud"
    probe: bool = False
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT_SECONDS
    lifeos: bool = False
    ephemeral: bool = False
    silent: bool = False
    quiet: bool = False
    workflow: bool = False
    model: str | None = None
    json_schema: str | None = None
    max_tokens: int | None = None
    rpc_mode: str = ""  # "" | "rpc" | "rpc-ui"
    no_lifeos_prompt: bool = False
    no_local_persona: bool = False
    config_overlays: list[str] = field(default_factory=list)
    cwd: str | None = None
    name: str | None = None
    session_id: str | None = None
    peers_role: str | None = None
    append_prompt_files: list[str] = field(default_factory=list)
    append_prompt_texts: list[str] = field(default_factory=list)
    fallback: str = ""
    trace_file: str | None = None
    source: str | None = None
    parent_call_id: str | None = None
    extra_omp_args: list[str] = field(default_factory=list)
    passthrough: list[str] = field(default_factory=list)
    show_help: bool = False


def parse_args(argv: list[str]) -> OmpCallOptions:
    opts = OmpCallOptions()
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
        if arg == "--local":
            if opts.llm_mode == "cloud":
                raise ValueError("--local and --cloud are mutually exclusive")
            opts.llm_mode = "local"
        elif arg == "--cloud":
            if opts.llm_mode == "local":
                raise ValueError("--local and --cloud are mutually exclusive")
            opts.llm_mode = "cloud"
        elif arg == "--probe":
            opts.probe = True
        elif arg == "--probe-timeout":
            opts.probe_timeout = parse_positive_float_flag(arg, _need_val(arg))
        elif arg.startswith("--probe-timeout="):
            opts.probe_timeout = parse_positive_float_flag("--probe-timeout", arg.split("=", 1)[1])
        elif arg == "--lifeos":
            opts.lifeos = True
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
        elif arg == "--rpc":
            if opts.rpc_mode == "rpc-ui":
                raise ValueError("--rpc and --rpc-ui are mutually exclusive")
            opts.rpc_mode = "rpc"
        elif arg == "--rpc-ui":
            if opts.rpc_mode == "rpc":
                raise ValueError("--rpc and --rpc-ui are mutually exclusive")
            opts.rpc_mode = "rpc-ui"
        elif arg == "--no-lifeos-prompt":
            opts.no_lifeos_prompt = True
        elif arg == "--no-local-persona":
            opts.no_local_persona = True
        elif arg == "--config-overlay":
            opts.config_overlays.append(_need_val(arg))
        elif arg == "--cwd":
            opts.cwd = _need_val(arg)
        elif arg == "--name":
            opts.name = _need_val(arg)
        elif arg == "--session-id":
            opts.session_id = _need_val(arg)
        elif arg == "--peers-role":
            opts.peers_role = _need_val(arg)
        elif arg == "--append-prompt-file":
            opts.append_prompt_files.append(_need_val(arg))
        elif arg == "--append-prompt-text":
            opts.append_prompt_texts.append(_need_val(arg))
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
        elif arg == "--omp-arg":
            opts.extra_omp_args.append(_need_val(arg))
        else:
            opts.passthrough.append(arg)
        i += 1

    if not opts.llm_mode:
        if opts.probe:
            opts.llm_mode = "local"
        else:
            raise ValueError("Must specify either --local or --cloud")
    if opts.llm_mode == "cloud" and opts.lifeos:
        raise ValueError(
            "--cloud and --lifeos are mutually exclusive "
            "(private LifeOS data must never be exposed to cloud LLMs)"
        )
    return opts


def _write_or_link_ephemeral_models(
    tmpdir: Path,
    models_src: Path,
    *,
    max_tokens: int | None = None,
) -> None:
    """Symlink ``models.yml`` or materialize an explicit-``maxTokens`` copy to prevent silent fallbacks."""
    if not models_src.is_file():
        return
    try:
        parsed = yaml.safe_load(models_src.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        os.symlink(models_src, tmpdir / "models.yml")
        return

    needs_rewrite = False
    if isinstance(parsed, dict) and isinstance(parsed.get("providers"), dict):
        for prov in parsed["providers"].values():
            if not isinstance(prov, dict):
                continue
            models = prov.get("models")
            if not isinstance(models, list):
                continue
            for entry in models:
                if not isinstance(entry, dict):
                    continue
                kind = str(entry.get("kind") or "").strip().lower()
                if kind in _MEDIA_MODEL_KINDS:
                    continue
                if max_tokens is not None:
                    entry["maxTokens"] = max_tokens
                    needs_rewrite = True
                elif entry.get("maxTokens") is None:
                    entry["maxTokens"] = DEFAULT_EPHEMERAL_MAX_OUTPUT_TOKENS
                    needs_rewrite = True

    if needs_rewrite:
        (tmpdir / "models.yml").write_text(
            yaml.safe_dump(parsed, sort_keys=False), encoding="utf-8"
        )
    else:
        os.symlink(models_src, tmpdir / "models.yml")


def _build_ephemeral_agent_dir(
    tmpdir: Path,
    omp_agent_dir: Path,
    *,
    max_tokens: int | None = None,
) -> Path:
    """Create a temporary PI_CODING_AGENT_DIR with memory.backend=off (fail closed if config.yml missing)."""
    cfg_src = omp_agent_dir / "config.yml"
    if not cfg_src.is_file():
        raise FileNotFoundError(
            f"Canonical omp config not found: {cfg_src} "
            "(deploy via `sandbox-ctl install mypai --new-config-from .`)"
        )
    for item in _EPHEMERAL_SYMLINKS:
        src = omp_agent_dir / item
        if not src.exists():
            continue
        if item == "models.yml":
            _write_or_link_ephemeral_models(tmpdir, src, max_tokens=max_tokens)
        else:
            os.symlink(src, tmpdir / item)

    raw = yaml.safe_load(cfg_src.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"Invalid omp config YAML (expected mapping): {cfg_src}")
    mem = raw.get("memory")
    if not isinstance(mem, dict):
        mem = {}
    mem["backend"] = "off"
    raw["memory"] = mem
    (tmpdir / "config.yml").write_text(yaml.safe_dump(raw, sort_keys=False), encoding="utf-8")
    return tmpdir


_YAML_FRONTMATTER_RE = re.compile(r"\A---\r?\n(?:.*?\r?\n)?---(?:\r?\n|\Z)", re.DOTALL)

# Mirrors LifeOS v10 `LIFEOS/TOOLS/StartupContext.ts` (`STARTUP_FILES` order & required files).
_LIFEOS_STARTUP_FILES: tuple[tuple[str, bool], ...] = (
    ("CONSTITUTION.md", True),
    ("USER/PRINCIPAL/PRINCIPAL_IDENTITY.md", False),
    ("USER/DIGITAL_ASSISTANT/DA_IDENTITY.md", False),
    ("USER/CONFIG/PREFERENCES.md", True),
)


def _strip_yaml_frontmatter(text: str) -> str:
    """Return a markdown document's body with leading YAML frontmatter stripped."""
    return _YAML_FRONTMATTER_RE.sub("", text, count=1).strip()


def _resolve_omp_agent_dir(env: Mapping[str, str]) -> Path:
    """Resolve the active `~/.omp/agent` directory honoring `PI_CODING_AGENT_DIR` and `HOME`."""
    override = (env.get("PI_CODING_AGENT_DIR") or "").strip()
    if override:
        return Path(override).expanduser()
    home_override = (env.get("HOME") or "").strip()
    base_home = Path(home_override).expanduser() if home_override else Path.home()
    return base_home / ".omp" / "agent"


def _should_load_local_persona(opts: OmpCallOptions) -> bool:
    """Return True strictly for local, non-LifeOS, non-ephemeral, non-workflow runs unless opted out."""
    return (
        opts.llm_mode == "local"
        and not opts.lifeos
        and not opts.ephemeral
        and not opts.workflow
        and not opts.no_local_persona
    )


def _collect_system_prompt(opts: OmpCallOptions, env: dict[str, str]) -> str:
    """Assemble appended system prompt chunks (fail closed on any missing required file)."""
    parts: list[str] = []
    if opts.lifeos and not opts.no_lifeos_prompt:
        lifeos_dir = Path(env.get("LIFEOS_DIR") or str(default_lifeos_dir())).expanduser()
        for rel, required in _LIFEOS_STARTUP_FILES:
            prompt_file = lifeos_dir / rel
            if not prompt_file.is_file():
                if required:
                    raise FileNotFoundError(f"LifeOS startup prompt not found: {prompt_file}")
                continue
            body = _strip_yaml_frontmatter(prompt_file.read_text(encoding="utf-8"))
            marker = f"<!-- LIFEOS/{rel} -->"
            parts.append(f"{marker}\n{body}" if body else marker)

        append_path = Path(
            env.get("LIFEOS_OMP_APPEND_SYSTEM")
            or str(Path.home() / ".omp" / "agent" / "LIFEOS_OMP_APPEND_SYSTEM.md")
        ).expanduser()
        if not append_path.is_file():
            raise FileNotFoundError(f"LifeOS omp append prompt not found: {append_path}")
        parts.append(append_path.read_text(encoding="utf-8").rstrip())
    elif _should_load_local_persona(opts):
        agent_dir = _resolve_omp_agent_dir(env)
        persona_override = (env.get(LOCAL_PERSONA_ENV) or "").strip()
        persona_path = (
            Path(persona_override).expanduser()
            if persona_override
            else (agent_dir / "PERSONA.local.md")
        )
        if persona_path.is_file():
            persona_body = _strip_yaml_frontmatter(persona_path.read_text(encoding="utf-8"))
            if persona_body:
                append_system = agent_dir / "APPEND_SYSTEM.md"
                if append_system.is_file():
                    append_body = append_system.read_text(encoding="utf-8").rstrip()
                    if append_body:
                        parts.append(append_body)
                parts.append(f"<!-- MYPAI/PERSONA.local.md -->\n{persona_body}")

    # Host-local learned preferences (fail-closed exclusion on --cloud / --ephemeral / --workflow).
    local_additions_path: Path | None = None
    if not (env.get("MYPAI_LOCAL_ADDITIONS_PATH") or "").strip():
        local_additions_path = _resolve_omp_agent_dir(env) / "LOCAL_ADDITIONS.local.md"
    local_additions_raw = load_local_additions_text(
        path=local_additions_path,
        cloud=(opts.llm_mode == "cloud"),
        ephemeral=opts.ephemeral,
        workflow=opts.workflow,
        env=env,
    )
    if local_additions_raw:
        local_additions_body = _strip_yaml_frontmatter(local_additions_raw)
        if local_additions_body:
            if not opts.lifeos and not parts:
                append_system = _resolve_omp_agent_dir(env) / "APPEND_SYSTEM.md"
                if append_system.is_file():
                    append_body = append_system.read_text(encoding="utf-8").rstrip()
                    if append_body:
                        parts.append(append_body)
            parts.append(f"<!-- MYPAI/LOCAL_ADDITIONS.local.md -->\n{local_additions_body}")

    for pf in opts.append_prompt_files:
        p = Path(pf).expanduser()
        if not p.is_file():
            raise FileNotFoundError(f"Prompt file not found: {p}")
        parts.append(p.read_text(encoding="utf-8").rstrip())

    for text in opts.append_prompt_texts:
        if text:
            parts.append(text.rstrip())

    return "\n\n".join(p for p in parts if p)


def _validate_lifeos_mount(env: dict[str, str]) -> tuple[Path, Path]:
    """Fail closed inside the sandbox when --lifeos is requested without ~/agent-private/lifeos."""
    lifeos_cfg_dir = Path(env.get("LIFEOS_CONFIG_DIR") or str(default_lifeos_cwd())).expanduser()
    if not lifeos_cfg_dir.is_dir() or not any(lifeos_cfg_dir.iterdir()):
        raise FileNotFoundError(
            f"LifeOS private directory is not mounted/accessible in this sandbox: {lifeos_cfg_dir} "
            "(launch from the host with `lifeos` or `omp-call --local --lifeos`)"
        )
    lifeos_omp_config = Path(
        env.get("LIFEOS_OMP_CONFIG") or str(Path.home() / ".omp" / "agent" / "lifeos-config.yml")
    ).expanduser()
    if not lifeos_omp_config.is_file():
        raise FileNotFoundError(f"LifeOS omp config not found: {lifeos_omp_config}")
    return lifeos_cfg_dir, lifeos_omp_config


_OMP_VALUE_FLAGS = frozenset(
    {
        "-m",
        "--model",
        "-t",
        "--thinking",
        "--provider",
        "--api-key",
        "--tools",
        "--system-prompt",
        "--append-system-prompt",
        "--config",
        "--cwd",
        "--session",
        "--session-dir",
        "--session-id",
        "--agent-name",
        "--mode",
        "--only-mcp",
        "--mcp",
        "-e",
        "--extension",
        "--skill",
        "--max-turns",
        "--timeout",
        "-o",
        "--output",
        "--output-schema",
    }
)


def _resolve_workflow_prompt(opts: OmpCallOptions) -> tuple[str, list[str]]:
    """Extract workflow prompt from positional args or stdin, preserving flag args."""
    flags: list[str] = list(opts.extra_omp_args)
    positionals: list[str] = []
    i = 0
    n = len(opts.passthrough)
    while i < n:
        item = opts.passthrough[i]
        if item == "--":
            positionals.extend(opts.passthrough[i + 1 :])
            break
        if item in ("-p", "--print"):
            i += 1
            continue
        if item in _OMP_VALUE_FLAGS and i + 1 < n:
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
    raise ValueError("omp-call --workflow requires a prompt (positional argument or stdin)")


def _run_probe(opts: OmpCallOptions, env: dict[str, str]) -> int:
    """Fast omp liveness check: verifies binary, version, config, and optional LifeOS mount without a turn."""
    t0 = time.monotonic()
    sandbox_name = (env.get("SANDBOX_NAME") or env.get("SANDBOX") or "").strip()

    def _emit(payload: dict[str, Any]) -> None:
        print(json.dumps(payload, ensure_ascii=False))

    try:
        if opts.lifeos:
            _validate_lifeos_mount(env)
        agent_dir = _resolve_omp_agent_dir(env)
        cfg_path = agent_dir / "config.yml"
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Canonical omp config not found: {cfg_path}")
        omp_bin = find_real_binary(
            "omp", env_override="PI_OMP_PATH", default_path="/usr/bin/omp", env=env
        )
    except (FileNotFoundError, ValueError) as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        _emit(
            {
                "ok": False,
                "harness": "omp",
                "lane": opts.llm_mode,
                "lifeos": opts.lifeos,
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
    probe_env["OMP_EPHEMERAL"] = "1"
    probe_env["AGY_EPHEMERAL"] = "1"
    probe_env["OMP_BRIDGE_DISABLE"] = "1"
    probe_env["MYPAI_PRINCIPAL_ROUTING"] = "0"
    probe_env["OMP_VOICE"] = "0"

    try:
        proc = subprocess.run(
            [omp_bin, "--version"],
            env=probe_env,
            capture_output=True,
            text=True,
            timeout=opts.probe_timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        err = f"omp --version probe timed out after {opts.probe_timeout:g}s"
        _emit(
            {
                "ok": False,
                "harness": "omp",
                "lane": opts.llm_mode,
                "lifeos": opts.lifeos,
                "sandbox": sandbox_name,
                "binary": omp_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return EXIT_TIMEOUT
    except OSError as exc:
        duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        err = f"failed to execute {omp_bin}: {exc}"
        _emit(
            {
                "ok": False,
                "harness": "omp",
                "lane": opts.llm_mode,
                "lifeos": opts.lifeos,
                "sandbox": sandbox_name,
                "binary": omp_bin,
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
            or f"omp --version exited with code {proc.returncode}"
        )[:400]
        _emit(
            {
                "ok": False,
                "harness": "omp",
                "lane": opts.llm_mode,
                "lifeos": opts.lifeos,
                "sandbox": sandbox_name,
                "binary": omp_bin,
                "returncode": proc.returncode,
                "duration_ms": duration_ms,
                "error": detail,
            }
        )
        print(f"ERROR: {detail}", file=sys.stderr)
        return proc.returncode

    version_line = next(
        (line.strip() for line in proc.stdout.splitlines() if line.strip()),
        "",
    )
    if not version_line:
        err = "omp --version returned empty output"
        _emit(
            {
                "ok": False,
                "harness": "omp",
                "lane": opts.llm_mode,
                "lifeos": opts.lifeos,
                "sandbox": sandbox_name,
                "binary": omp_bin,
                "duration_ms": duration_ms,
                "error": err,
            }
        )
        print(f"ERROR: {err}", file=sys.stderr)
        return EXIT_ERROR

    _emit(
        {
            "ok": True,
            "harness": "omp",
            "lane": opts.llm_mode,
            "lifeos": opts.lifeos,
            "sandbox": sandbox_name,
            "binary": omp_bin,
            "version": version_line,
            "duration_ms": duration_ms,
        }
    )
    return EXIT_OK


def _resolve_effective_max_tokens(opts: OmpCallOptions, env: Mapping[str, str]) -> int | None:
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

    # Host-side dispatch: enter the sandbox with the appropriate profile.
    if not is_inside_sandbox():
        profile = "local-lifeos" if opts.lifeos else None
        try:
            reexec_in_sandbox(
                sandbox_name="mypai",
                profile=profile,
                command="omp-call",
                argv=raw_argv,
            )
        except FileNotFoundError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_NOT_FOUND

    env = dict(os.environ)
    env.setdefault("LIFEOS_DIR", str(default_lifeos_dir()))
    env.setdefault("LIFEOS_CWD", str(default_lifeos_cwd()))
    env.setdefault("LIFEOS_CONFIG_DIR", str(default_lifeos_cwd()))

    if opts.probe:
        return _run_probe(opts, env)

    lifeos_omp_config: Path | None = None
    try:
        if opts.lifeos:
            _, lifeos_omp_config = _validate_lifeos_mount(env)
        prompt_text = _collect_system_prompt(opts, env)
        omp_bin = find_real_binary(
            "omp", env_override="PI_OMP_PATH", default_path="/usr/bin/omp", env=env
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR

    # Resolve target working directory
    if opts.cwd:
        target_cwd = Path(opts.cwd).expanduser()
    elif opts.lifeos and opts.ephemeral:
        target_cwd = Path(env["LIFEOS_CWD"]).expanduser()
    else:
        target_cwd = Path.cwd()
    if not target_cwd.is_dir():
        print(f"ERROR: Target --cwd directory does not exist: {target_cwd}", file=sys.stderr)
        return EXIT_ERROR

    # Environment setup
    if opts.quiet or opts.silent:
        env["OMP_VOICE"] = "0"
    if opts.silent:
        env["MYPAI_PRINCIPAL_ROUTING"] = "0"
        env["LIFEOS_NOTIFICATION_CHANNEL"] = "headless"
    effective_max_tokens = _resolve_effective_max_tokens(opts, env)
    if effective_max_tokens is not None:
        env[MAX_OUTPUT_TOKENS_ENV] = str(effective_max_tokens)

    headless_hint = bool(
        opts.rpc_mode
        or opts.ephemeral
        or opts.workflow
        or "-p" in opts.passthrough
        or "--print" in opts.passthrough
    )
    incoming_caller_type = (env.get(CALLER_TYPE_ENV) or "").strip()
    caller_type = (
        incoming_caller_type
        if incoming_caller_type
        else infer_caller_type(workflow=opts.workflow, headless=headless_hint)
    )
    incoming_source = (env.get(CALL_SOURCE_ENV) or "").strip() or (
        env.get("MYPAI_CALLER_SOURCE") or ""
    ).strip()
    env.update(build_caller_env(harness="omp", caller_type=caller_type, llm=opts.llm_mode))
    if opts.source:
        env["MYPAI_CALLER_SOURCE"] = opts.source
    elif incoming_source:
        env["MYPAI_CALLER_SOURCE"] = incoming_source
    telemetry_source = opts.source or incoming_source or env["MYPAI_CALLER_SOURCE"]
    if not (env.get(ROUTER_CLIENT_ID_ENV) or "").strip():
        env[ROUTER_CLIENT_ID_ENV] = "omp"
    if opts.llm_mode == "local" and opts.lifeos:
        current_client = (env.get(ROUTER_CLIENT_ID_ENV) or "").strip()
        if not current_client or current_client == "omp":
            env[ROUTER_CLIENT_ID_ENV] = LIFEOS_ROUTER_CLIENT_ID
    if opts.peers_role:
        env["PEERS_ROLE"] = opts.peers_role
    elif caller_type == "interactive-terminal":
        env.setdefault("PEERS_ROLE", "admin")

    # Build omp command
    cmd: list[str] = [omp_bin]
    if opts.ephemeral:
        cmd.extend(
            ["--no-session", "--no-title", "--no-judge", "--no-spotlight", "--only-mcp=mypai"]
        )
    if opts.cwd or opts.lifeos:
        cmd.extend(["--cwd", str(target_cwd)])
    if opts.lifeos and not opts.ephemeral and lifeos_omp_config is not None:
        cmd.extend(["--config", str(lifeos_omp_config)])
    for overlay in opts.config_overlays:
        p = Path(overlay).expanduser()
        if not p.is_file():
            print(f"ERROR: Config overlay not found: {p}", file=sys.stderr)
            return EXIT_ERROR
        cmd.extend(["--config", str(p)])
    if opts.rpc_mode == "rpc":
        cmd.append("--mode=rpc")
    elif opts.rpc_mode == "rpc-ui":
        cmd.extend(["--mode=rpc-ui", "--no-ui"])
    if opts.name:
        cmd.append(f"--agent-name={opts.name}")
    if opts.session_id:
        cmd.append(f"--session-id={opts.session_id}")

    passthrough_model = extract_flag_value(
        [*opts.extra_omp_args, *opts.passthrough], ("-m", "--model")
    )
    resolved_model = opts.model or passthrough_model
    if opts.model and not passthrough_model:
        cmd.extend(["--model", opts.model])
    elif opts.llm_mode == "cloud" and not resolved_model:
        resolved_model = resolve_omp_cloud_model(env)
        cmd.extend(["--model", resolved_model])

    passthrough_schema = extract_flag_value(
        [*opts.extra_omp_args, *opts.passthrough], ("--output-schema",)
    )
    if opts.json_schema and not passthrough_schema:
        cmd.extend(["--output-schema", opts.json_schema])

    # Ephemeral or workflow mode uses a managed tempdir and subprocess.run so cleanup is guaranteed.
    if opts.ephemeral or opts.workflow:
        tmpdir = Path(tempfile.mkdtemp(prefix="omp-ephemeral-"))
        try:
            omp_agent_dir = _resolve_omp_agent_dir(env)
            _build_ephemeral_agent_dir(tmpdir, omp_agent_dir, max_tokens=effective_max_tokens)
            env["HISTFILE"] = "/dev/null"
            env["PI_CODING_AGENT_DIR"] = str(tmpdir)
            env["OMP_EPHEMERAL"] = "1"
            env["AGY_EPHEMERAL"] = "1"
            env["MYPAI_PRINCIPAL_ROUTING"] = "0"
            if opts.ephemeral and not opts.lifeos:
                # Non-LifeOS ephemeral runs must not fire LifeOS hooks via OmpHooksBridge.
                env.setdefault("OMP_BRIDGE_DISABLE", "1")

            if prompt_text:
                prompt_file = tmpdir / "append-system-prompt.md"
                prompt_file.write_text(prompt_text, encoding="utf-8")
                cmd.extend(["--append-system-prompt", str(prompt_file)])

            req_model = resolved_model or (
                DEFAULT_LOCAL_CHAT_MODEL if opts.llm_mode == "local" else None
            )
            harness_flags = ["omp-call", f"--{opts.llm_mode}"]
            if opts.lifeos:
                harness_flags.append("--lifeos")
            if opts.workflow:
                harness_flags.append("--workflow")
            elif opts.ephemeral:
                harness_flags.append("--ephemeral")
            telemetry_title = (opts.name or (env.get("MYPAI_SESSION_TITLE") or "")).strip() or None
            telemetry_meta: dict[str, Any] = {
                "lifeos": opts.lifeos,
                "workflow": opts.workflow,
                "ephemeral": opts.ephemeral,
            }
            if effective_max_tokens is not None:
                telemetry_meta["max_output_tokens"] = effective_max_tokens
            inherited_call_id = sanitize_call_id(env.get(CALL_ID_ENV))
            telemetry = TurnTelemetry(
                runner="omp-call",
                lane="local" if opts.llm_mode == "local" else "cloud",
                source=telemetry_source,
                parent_call_id=opts.parent_call_id,
                caller_type=caller_type,
                client_id=env.get(ROUTER_CLIENT_ID_ENV),
                model=req_model,
                session_id=opts.session_id,
                title=telemetry_title,
                harness_call=" ".join(harness_flags),
                resolved_model=req_model,
                metadata=telemetry_meta,
                call_id=inherited_call_id,
                environ=env,
            )
            telemetry.apply_child_env(env)

            if opts.workflow:
                try:
                    workflow_prompt, extra_flags = _resolve_workflow_prompt(opts)
                except ValueError as exc:
                    print(f"ERROR: {exc}", file=sys.stderr)
                    return EXIT_USAGE
                cmd.extend(["-p", "--mode=json", *extra_flags])
                telemetry_finished = False
                telemetry.start()
                live_input = 0
                live_cached = 0
                live_output = 0
                live_tools = 0
                live_model = req_model or ""
                live_thinking_parts: list[str] = []
                live_text_parts: list[str] = []
                live_tool_entries: dict[str, dict[str, Any]] = {}
                last_push_mono = time.monotonic()

                def _on_stdout_line(raw_line: str) -> None:
                    nonlocal live_input, live_cached, live_output, live_tools
                    nonlocal live_model, last_push_mono
                    line = raw_line.strip()
                    if not line.startswith("{"):
                        return
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        return
                    if not isinstance(ev, dict):
                        return
                    ev_type = ev.get("type")
                    should_push_db = False
                    should_push_live = False
                    force_live = False
                    if ev_type == "message_update":
                        ame = ev.get("assistantMessageEvent")
                        if isinstance(ame, dict):
                            ame_type = ame.get("type")
                            delta = ame.get("delta")
                            if isinstance(delta, str) and delta:
                                if ame_type in ("thinking_delta", "reasoning_delta"):
                                    if sum(len(p) for p in live_thinking_parts) < 8192:
                                        live_thinking_parts.append(delta)
                                    should_push_live = True
                                elif ame_type == "text_delta":
                                    if sum(len(p) for p in live_text_parts) < 4096:
                                        live_text_parts.append(delta)
                                    should_push_live = True
                    elif ev_type == "tool_execution_start":
                        tid = str(ev.get("toolCallId") or ev.get("id") or f"t-{live_tools}")
                        tname = str(ev.get("toolName") or ev.get("name") or "tool")
                        args_raw = ev.get("args") or ev.get("input") or ""
                        args_preview = (
                            args_raw
                            if isinstance(args_raw, str)
                            else json.dumps(args_raw, ensure_ascii=False, default=str)
                        )[:240]
                        live_tool_entries[tid] = {
                            "id": tid,
                            "name": tname,
                            "status": "running",
                            "duration_ms": None,
                            "preview": args_preview,
                        }
                        should_push_live = True
                        force_live = True
                    elif ev_type == "tool_execution_update":
                        tid = str(ev.get("toolCallId") or ev.get("id") or "")
                        if tid and tid in live_tool_entries:
                            partial = str(ev.get("partialResult") or ev.get("output") or "")[:240]
                            if partial:
                                live_tool_entries[tid]["preview"] = partial
                            should_push_live = True
                    elif ev_type == "tool_execution_end":
                        live_tools += 1
                        tid = str(ev.get("toolCallId") or ev.get("id") or f"t-{live_tools}")
                        tname = str(ev.get("toolName") or ev.get("name") or "tool")
                        is_err = bool(ev.get("isError"))
                        dur_raw = ev.get("durationMs") or ev.get("duration_ms")
                        entry = live_tool_entries.get(tid) or {
                            "id": tid,
                            "name": tname,
                            "preview": "",
                        }
                        entry["status"] = "error" if is_err else "done"
                        if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool):
                            entry["duration_ms"] = max(0, int(dur_raw))
                        live_tool_entries[tid] = entry
                        should_push_live = True
                        force_live = True
                        if time.monotonic() - last_push_mono >= 15.0:
                            should_push_db = True
                    elif ev_type == "message_end":
                        msg = ev.get("message")
                        if isinstance(msg, dict) and msg.get("role") == "assistant":
                            usage = msg.get("usage")
                            if isinstance(usage, dict):
                                live_input += max(
                                    0,
                                    int(usage.get("input", usage.get("inputTokens", 0)) or 0),
                                )
                                live_cached += max(
                                    0,
                                    int(
                                        usage.get(
                                            "cacheRead",
                                            usage.get("cacheReadInputTokens", 0),
                                        )
                                        or 0
                                    ),
                                )
                                live_output += max(
                                    0,
                                    int(usage.get("output", usage.get("outputTokens", 0)) or 0),
                                )
                            prov = msg.get("provider")
                            mod = msg.get("model")
                            if (
                                isinstance(prov, str)
                                and prov
                                and isinstance(mod, str)
                                and mod
                                and "/" not in mod
                            ):
                                live_model = f"{prov}/{mod}"
                            elif isinstance(mod, str) and mod:
                                live_model = mod
                            should_push_db = True
                            should_push_live = True
                            force_live = True
                    if should_push_live:
                        telemetry.push_live(
                            model=live_model or req_model,
                            resolved_model=live_model or req_model,
                            tools=list(live_tool_entries.values())[-50:],
                            thinking="".join(live_thinking_parts),
                            text_preview="".join(live_text_parts),
                            input_tokens=live_input,
                            cached_input_tokens=live_cached,
                            output_tokens=live_output,
                            status="running",
                            force=force_live,
                        )
                    if should_push_db:
                        last_push_mono = time.monotonic()
                        telemetry.update(
                            model=live_model or req_model,
                            resolved_model=live_model or req_model,
                            input_tokens=live_input,
                            cached_input_tokens=live_cached,
                            output_tokens=live_output,
                            metadata={"tool_count": live_tools},
                        )

                try:
                    wf_rc, raw_stdout, raw_stderr = _run_workflow_subprocess(
                        cmd,
                        workflow_prompt=workflow_prompt,
                        env=env,
                        on_stdout_line=_on_stdout_line,
                    )
                    if opts.trace_file:
                        trace_path = Path(opts.trace_file).expanduser()
                        trace_path.parent.mkdir(parents=True, exist_ok=True)
                        trace_path.write_text(raw_stdout, encoding="utf-8")
                    parsed = parse_omp_events(raw_stdout, req_model or "")
                    wf_status = exit_code_to_telemetry_status(wf_rc)
                    telemetry.resolved_model = parsed.model_name or live_model or req_model
                    telemetry.session_size_bytes = len(raw_stdout.encode("utf-8"))
                    telemetry.finish(
                        status=wf_status,
                        model=parsed.model_name or live_model or req_model,
                        input_tokens=parsed.usage.input_tokens,
                        cached_input_tokens=parsed.usage.cache_read_input_tokens,
                        output_tokens=parsed.usage.output_tokens,
                        metadata={"tool_count": live_tools} if live_tools > 0 else None,
                        error_summary=(
                            parsed.error_message or raw_stderr.strip() or f"exit {wf_rc}"
                        )
                        if wf_rc != 0
                        else None,
                    )
                    telemetry_finished = True
                finally:
                    if not telemetry_finished:
                        telemetry.finish(
                            status="cancelled",
                            model=live_model or req_model,
                            input_tokens=live_input or None,
                            cached_input_tokens=live_cached or None,
                            output_tokens=live_output or None,
                            metadata={"tool_count": live_tools} if live_tools > 0 else None,
                            error_summary="omp-call interrupted before completion",
                        )
                if wf_rc != 0:
                    return wf_rc
                extracted = extract_omp_json_text(raw_stdout)
                if extracted:
                    print(extracted)
                elif opts.fallback:
                    print(opts.fallback)
                return EXIT_OK

            cmd.extend(opts.extra_omp_args)
            cmd.extend(opts.passthrough)
            telemetry_finished = False
            telemetry.start()
            try:
                proc = subprocess.run(cmd, env=env, check=False)
                ephem_status = exit_code_to_telemetry_status(proc.returncode)
                telemetry.finish(
                    status=ephem_status,
                    error_summary=f"omp exited with code {proc.returncode}"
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
                        error_summary="omp-call interrupted before completion",
                    )
        except (FileNotFoundError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return EXIT_ERROR
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # Non-ephemeral interactive or RPC mode: exec directly so parent gets the real omp PID.
    propagate_call_env(env, parent_call_id=opts.parent_call_id)
    if prompt_text:
        fd = os.memfd_create("mypai-omp-prompt")
        os.write(fd, prompt_text.encode("utf-8"))
        os.lseek(fd, 0, os.SEEK_SET)
        os.set_inheritable(fd, True)
        cmd.extend(["--append-system-prompt", f"/proc/self/fd/{fd}"])

    cmd.extend(opts.extra_omp_args)
    cmd.extend(opts.passthrough)
    os.execvpe(omp_bin, cmd, env)


if __name__ == "__main__":
    raise SystemExit(main())
