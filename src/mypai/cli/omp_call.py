"""Unified Python CLI runner for Oh-My-Pi (`omp-call`).

Replaces the legacy `lifeos`, `ephemeral-omp`, `ephemeral-lifeos`, `dagu-omp`,
and `dagu-lifeos` bash wrappers with a single fail-closed, sandbox-aware CLI.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from mypai.cli.common import (
    build_caller_env,
    extract_omp_json_text,
    find_real_binary,
    infer_caller_type,
    is_inside_sandbox,
    parse_omp_events,
    reexec_in_sandbox,
)
from mypai.cli.shim_common import (
    LIFEOS_ROUTER_CLIENT_ID,
    ROUTER_CLIENT_ID_ENV,
)
from mypai.cli.telemetry import PARENT_CALL_ID_ENV, TurnTelemetry
from mypai.defaults import DEFAULT_OMP_CLOUD_MODEL, default_lifeos_cwd, default_lifeos_dir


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


_USAGE = """Usage: omp-call --local|--cloud [options] [-- <omp-args...>]

Required mode (mutually exclusive):
  --local                     Run against local inference (MYPAI_CALLER_LLM=local)
  --cloud                     Run against cloud inference (MYPAI_CALLER_LLM=cloud; rejects --lifeos)

Options:
  --lifeos                    Load LifeOS config & prompts (requires --local; selects --profile local-lifeos on host)
  --ephemeral                 Stateless run (memory.backend=off, --no-session, --only-mcp=local-tools)
  --silent                    Disable voice & principal routing (OMP_VOICE=0, MYPAI_PRINCIPAL_ROUTING=0)
  --quiet, --no-voice         Disable local TTS voice only (OMP_VOICE=0; keeps principal routing)
  --workflow                  Workflow mode (implies --ephemeral --silent, runs -p --mode=json, extracts final text)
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
    lifeos: bool = False
    ephemeral: bool = False
    silent: bool = False
    quiet: bool = False
    workflow: bool = False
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
        raise ValueError("Must specify either --local or --cloud")
    if opts.llm_mode == "cloud" and opts.lifeos:
        raise ValueError(
            "--cloud and --lifeos are mutually exclusive "
            "(private LifeOS data must never be exposed to cloud LLMs)"
        )
    return opts


def _build_ephemeral_agent_dir(tmpdir: Path, omp_agent_dir: Path) -> Path:
    """Create a temporary PI_CODING_AGENT_DIR with memory.backend=off (fail closed if config.yml missing)."""
    cfg_src = omp_agent_dir / "config.yml"
    if not cfg_src.is_file():
        raise FileNotFoundError(
            f"Canonical omp config not found: {cfg_src} "
            "(deploy via `sandbox-ctl install mypai --new-config-from .`)"
        )
    for item in _EPHEMERAL_SYMLINKS:
        src = omp_agent_dir / item
        if src.exists():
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
            return 127

    env = dict(os.environ)
    env.setdefault("LIFEOS_DIR", str(default_lifeos_dir()))
    env.setdefault("LIFEOS_CWD", str(default_lifeos_cwd()))
    env.setdefault("LIFEOS_CONFIG_DIR", str(default_lifeos_cwd()))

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
        return 1

    # Resolve target working directory
    if opts.cwd:
        target_cwd = Path(opts.cwd).expanduser()
    elif opts.lifeos and opts.ephemeral:
        target_cwd = Path(env["LIFEOS_CWD"]).expanduser()
    else:
        target_cwd = Path.cwd()
    if not target_cwd.is_dir():
        print(f"ERROR: Target --cwd directory does not exist: {target_cwd}", file=sys.stderr)
        return 1

    # Environment setup
    if opts.quiet or opts.silent:
        env["OMP_VOICE"] = "0"
    if opts.silent:
        env["MYPAI_PRINCIPAL_ROUTING"] = "0"
        env["LIFEOS_NOTIFICATION_CHANNEL"] = "headless"
    headless_hint = bool(
        opts.rpc_mode
        or opts.ephemeral
        or opts.workflow
        or "-p" in opts.passthrough
        or "--print" in opts.passthrough
    )
    caller_type = infer_caller_type(workflow=opts.workflow, headless=headless_hint)
    incoming_source = (env.get("MYPAI_CALLER_SOURCE") or "").strip()
    env.update(build_caller_env(harness="omp", caller_type=caller_type, llm=opts.llm_mode))
    if opts.source:
        env["MYPAI_CALLER_SOURCE"] = opts.source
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
            ["--no-session", "--no-title", "--no-judge", "--no-spotlight", "--only-mcp=local-tools"]
        )
    if opts.cwd or opts.lifeos:
        cmd.extend(["--cwd", str(target_cwd)])
    if opts.lifeos and not opts.ephemeral and lifeos_omp_config is not None:
        cmd.extend(["--config", str(lifeos_omp_config)])
    for overlay in opts.config_overlays:
        p = Path(overlay).expanduser()
        if not p.is_file():
            print(f"ERROR: Config overlay not found: {p}", file=sys.stderr)
            return 1
        cmd.extend(["--config", str(p)])
    if opts.rpc_mode == "rpc":
        cmd.append("--mode=rpc")
    elif opts.rpc_mode == "rpc-ui":
        cmd.extend(["--mode=rpc-ui", "--no-ui"])
    if opts.name:
        cmd.append(f"--agent-name={opts.name}")
    if opts.session_id:
        cmd.append(f"--session-id={opts.session_id}")

    explicit_model = _extract_flag_value(
        [*opts.extra_omp_args, *opts.passthrough], ("-m", "--model")
    )
    resolved_model = explicit_model
    if opts.llm_mode == "cloud" and not explicit_model:
        resolved_model = resolve_omp_cloud_model(env)
        cmd.extend(["--model", resolved_model])

    # Ephemeral or workflow mode uses a managed tempdir and subprocess.run so cleanup is guaranteed.
    if opts.ephemeral or opts.workflow:
        tmpdir = Path(tempfile.mkdtemp(prefix="omp-ephemeral-"))
        try:
            omp_agent_dir = Path.home() / ".omp" / "agent"
            _build_ephemeral_agent_dir(tmpdir, omp_agent_dir)
            env["HISTFILE"] = "/dev/null"
            env["PI_CODING_AGENT_DIR"] = str(tmpdir)
            env["OMP_EPHEMERAL"] = "1"
            env["MYPAI_PRINCIPAL_ROUTING"] = "0"
            if opts.ephemeral and not opts.lifeos:
                # Non-LifeOS ephemeral runs must not fire LifeOS hooks via OmpHooksBridge.
                env.setdefault("OMP_BRIDGE_DISABLE", "1")

            if prompt_text:
                prompt_file = tmpdir / "append-system-prompt.md"
                prompt_file.write_text(prompt_text, encoding="utf-8")
                cmd.extend(["--append-system-prompt", str(prompt_file)])

            req_model = resolved_model
            harness_flags = ["omp-call", f"--{opts.llm_mode}"]
            if opts.lifeos:
                harness_flags.append("--lifeos")
            if opts.workflow:
                harness_flags.append("--workflow")
            elif opts.ephemeral:
                harness_flags.append("--ephemeral")
            telemetry_title = (opts.name or (env.get("MYPAI_SESSION_TITLE") or "")).strip() or None
            telemetry = _RichTurnTelemetry(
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
                metadata={
                    "lifeos": opts.lifeos,
                    "workflow": opts.workflow,
                    "ephemeral": opts.ephemeral,
                },
                environ=env,
            )
            env["MYPAI_CALL_ID"] = telemetry.call_id
            env[PARENT_CALL_ID_ENV] = telemetry.call_id

            if opts.workflow:
                workflow_prompt, extra_flags = _resolve_workflow_prompt(opts)
                cmd.extend(["-p", "--mode=json", *extra_flags])
                telemetry_finished = False
                telemetry.start()
                try:
                    proc = subprocess.run(
                        cmd,
                        input=workflow_prompt,
                        env=env,
                        capture_output=True,
                        text=True,
                        check=False,
                    )
                    if opts.trace_file:
                        trace_path = Path(opts.trace_file).expanduser()
                        trace_path.parent.mkdir(parents=True, exist_ok=True)
                        trace_path.write_text(proc.stdout, encoding="utf-8")
                    if proc.stderr:
                        sys.stderr.write(proc.stderr)
                    parsed = parse_omp_events(proc.stdout, req_model or "")
                    wf_status: Literal["done", "error", "cancelled"] = (
                        "done"
                        if proc.returncode == 0
                        else (
                            "cancelled"
                            if proc.returncode >= 128 or proc.returncode < 0
                            else "error"
                        )
                    )
                    telemetry.resolved_model = parsed.model_name or req_model
                    telemetry.session_size_bytes = len(proc.stdout.encode("utf-8"))
                    telemetry.finish(
                        status=wf_status,
                        model=parsed.model_name or req_model,
                        input_tokens=parsed.usage.input_tokens,
                        cached_input_tokens=parsed.usage.cache_read_input_tokens,
                        output_tokens=parsed.usage.output_tokens,
                        error_summary=(
                            parsed.error_message or proc.stderr.strip() or f"exit {proc.returncode}"
                        )
                        if proc.returncode != 0
                        else None,
                    )
                    telemetry_finished = True
                finally:
                    if not telemetry_finished:
                        telemetry.finish(
                            status="cancelled",
                            model=req_model,
                            error_summary="omp-call interrupted before completion",
                        )
                if proc.returncode != 0:
                    return proc.returncode
                extracted = extract_omp_json_text(proc.stdout)
                if extracted:
                    print(extracted)
                elif opts.fallback:
                    print(opts.fallback)
                return 0

            cmd.extend(opts.extra_omp_args)
            cmd.extend(opts.passthrough)
            telemetry_finished = False
            telemetry.start()
            try:
                proc = subprocess.run(cmd, env=env, check=False)
                ephem_status: Literal["done", "error", "cancelled"] = (
                    "done"
                    if proc.returncode == 0
                    else ("cancelled" if proc.returncode >= 128 or proc.returncode < 0 else "error")
                )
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
            return 1
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)

    # Non-ephemeral interactive or RPC mode: exec directly so parent gets the real omp PID.
    if opts.parent_call_id:
        env[PARENT_CALL_ID_ENV] = opts.parent_call_id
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
