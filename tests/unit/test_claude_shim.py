"""test_claude_shim.py - Unit tests for mypai.cli.claude_shim and bin/claude-shim launcher."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import signal
import subprocess
import sys
import time
import uuid as uuidlib
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).parents[2]
SHIM_PATH = REPO_ROOT / "bin" / "claude-shim"
SHIM_MODULE_PATH = REPO_ROOT / "src" / "mypai" / "cli" / "claude_shim.py"

PNG_1X1_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
    "z8DwHwAFBQIAX8jx0gAAAABJRU5ErkJggg=="
)


def load_shim_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("claude_shim", SHIM_MODULE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


shim = load_shim_module()


def _write_fake_omp(bin_dir: Path, script_body: str) -> Path:
    omp_path = bin_dir / "omp"
    omp_path.write_text(script_body, encoding="utf-8")
    omp_path.chmod(0o755)
    return omp_path


def _hermetic_shim_env(tmp_path: Path) -> dict[str, str]:
    """Ensure `bin/claude-shim` subprocesses import this checkout's `src/`, not ~/.local/share/mypai/src."""
    env = os.environ.copy()
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg-empty")
    prev_pp = env.get("PYTHONPATH", "")
    repo_src = str(REPO_ROOT / "src")
    env["PYTHONPATH"] = f"{repo_src}{os.pathsep}{prev_pp}" if prev_pp else repo_src
    return env


def test_cli_help_and_version(tmp_path: Path) -> None:
    env = _hermetic_shim_env(tmp_path)
    help_res = subprocess.run(
        [sys.executable, str(SHIM_PATH), "--help"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert help_res.returncode == 0
    assert "claude-shim" in help_res.stdout
    assert "--output-format" in help_res.stdout
    assert "LIFEOS_TOOLS_HAIKU_MODEL" in help_res.stdout

    ver_res = subprocess.run(
        [sys.executable, str(SHIM_PATH), "--version"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert ver_res.returncode == 0
    first_line = ver_res.stdout.splitlines()[0].strip()
    assert first_line.split()[0] == "1.0.0"
    assert "(claude-shim omp backend)" in first_line


def test_parse_args_callers_and_separator() -> None:
    cfg_inf = shim.parse_args(
        [
            "--print",
            "--model",
            "haiku",
            "--effort",
            "low",
            "--tools",
            "",
            "--output-format",
            "json",
            "--exclude-dynamic-system-prompt-sections",
            "--safe-mode",
            "--strict-mcp-config",
            "--settings",
            '{"verbose":false}',
            "--no-session-persistence",
            "--system-prompt-file",
            "/tmp/sp.md",
        ],
        stdin_is_tty=False,
    )
    assert cfg_inf.cli_model == "haiku"
    assert cfg_inf.cli_effort == "low"
    assert cfg_inf.tools_flag == ""
    assert cfg_inf.output_format == "json"
    assert cfg_inf.system_prompt_file == "/tmp/sp.md"
    assert cfg_inf.positional_args == []

    cfg_pulse = shim.parse_args(
        [
            "--print",
            "--model",
            "sonnet",
            "--tools",
            "",
            "--output-format",
            "text",
            "--safe-mode",
            "--system-prompt",
            "",
        ],
        stdin_is_tty=False,
    )
    assert cfg_pulse.output_format == "text"
    assert cfg_pulse.system_prompt == ""
    assert cfg_pulse.tools_flag == ""

    cfg_sep = shim.parse_args(
        ["--print", "--", "--not-a-flag", "literal prompt"],
        stdin_is_tty=True,
    )
    assert cfg_sep.positional_args == ["--not-a-flag", "literal prompt"]


def test_parse_args_unknown_flag_heuristic() -> None:
    # Remaining > 2 on TTY consumes flag + value and leaves prompt
    cfg1 = shim.parse_args(["--unknown-opt", "val", "hello"], stdin_is_tty=True)
    assert cfg1.positional_args == ["hello"]

    # Remaining == 2 on TTY preserves trailing argument as user prompt
    cfg2 = shim.parse_args(["--unknown-flag", "hello"], stdin_is_tty=True)
    assert cfg2.positional_args == ["hello"]

    # Remaining == 2 with piped stdin consumes value since prompt rides stdin
    cfg3 = shim.parse_args(["--unknown-opt", "val"], stdin_is_tty=False)
    assert cfg3.positional_args == []

    # Unrecognized --key=value discarded cleanly
    cfg4 = shim.parse_args(["--future-opt=123", "hello"], stdin_is_tty=True)
    assert cfg4.positional_args == ["hello"]


def test_model_and_effort_precedence() -> None:
    assert shim.resolve_model("", {}) == shim.DEFAULT_MODEL
    assert shim.resolve_model("", {"LIFEOS_TOOLS_MODEL_NAME": "llama.cpp/chat"}) == "llama.cpp/chat"
    # Explicit local provider overrides env/default; cloud providers and bare tiers do not
    assert (
        shim.resolve_model(
            "llama.cpp/tiny",
            {"LIFEOS_TOOLS_MODEL_NAME": "llama.cpp/chat"},
        )
        == "llama.cpp/tiny"
    )
    assert shim.resolve_model("anthropic/claude-opus-4", {}) == shim.DEFAULT_MODEL
    assert shim.resolve_model("opus", {}) == shim.DEFAULT_MODEL

    assert shim.resolve_effort("", {}) == "medium"
    assert shim.resolve_effort("min", {}) == "low"
    assert shim.resolve_effort("MED", {}) == "medium"
    assert shim.resolve_effort("highest", {}) == "xhigh"
    assert shim.resolve_effort("xhigh", {}) == "xhigh"
    assert shim.resolve_effort("0", {}) == "off"
    assert shim.resolve_effort("bogus", {}) == "medium"
    assert shim.resolve_effort("low", {"LIFEOS_TOOLS_MODEL_EFFORT": "xhigh"}) == "xhigh"


def test_resolve_tool_args_mapping_and_rules() -> None:
    assert shim.resolve_tool_args(None, [], []) == ["--no-tools"]
    assert shim.resolve_tool_args("", [], []) == ["--no-tools"]
    assert shim.resolve_tool_args("''", [], []) == ["--no-tools"]
    assert shim.resolve_tool_args("none", [], []) == ["--no-tools"]
    assert shim.resolve_tool_args(None, ["Read"], []) == ["--tools=read"]
    assert shim.resolve_tool_args(None, ["Skill"], []) == ["--no-tools"]

    agent_job_args = shim.resolve_tool_args(
        "Read,Grep,Glob,Bash",
        ["Read,Grep,Glob,Bash(bun /home/u/.claude/LIFEOS/TOOLS/gmail.ts:*)"],
        ["Bash(bun /home/u/.claude/LIFEOS/TOOLS/gmail.ts send:*)"],
    )
    assert agent_job_args == ["--tools=read,grep,glob,bash"]

    bare_denied = shim.resolve_tool_args(
        None,
        ["Read Grep Glob Bash WebFetch WebSearch"],
        ["Grep", "Bash"],
    )
    assert bare_denied == ["--tools=read,glob,web_search"]


def test_resolve_prompt_flags_and_spill(tmp_path: Path) -> None:
    # Omitted system prompt stays omitted while append passes through
    cfg_omitted = shim.CliConfig(append_system_prompt="JOB_SOUL")
    assert shim.resolve_prompt_flags(cfg_omitted, tmp_path) == ["--append-system-prompt=JOB_SOUL"]

    # Explicit empty system prompt uses minimal replacement prompt
    cfg_empty = shim.CliConfig(system_prompt="")
    assert shim.resolve_prompt_flags(cfg_empty, tmp_path) == [
        f"--system-prompt={shim.MINIMAL_SYSTEM_PROMPT}"
    ]

    # Empty system-prompt-file also maps to minimal replacement prompt
    empty_file = tmp_path / "empty.md"
    empty_file.write_text("", encoding="utf-8")
    cfg_empty_file = shim.CliConfig(system_prompt_file=str(empty_file))
    assert shim.resolve_prompt_flags(cfg_empty_file, tmp_path) == [
        f"--system-prompt={shim.MINIMAL_SYSTEM_PROMPT}"
    ]

    # Large inline system prompt spills to a 0600 file path
    big_prompt = "x" * (shim.MAX_INLINE_PROMPT_BYTES + 100)
    cfg_big = shim.CliConfig(system_prompt=big_prompt)
    flags = shim.resolve_prompt_flags(cfg_big, tmp_path)
    assert len(flags) == 1
    assert flags[0].startswith("--system-prompt=")
    spilled = Path(flags[0].split("=", 1)[1])
    assert spilled.exists()
    assert spilled.read_text(encoding="utf-8") == big_prompt
    assert (spilled.stat().st_mode & 0o777) == 0o600

    # Missing system-prompt-file fails with ShimError
    with pytest.raises(shim.ShimError):
        shim.resolve_prompt_flags(
            shim.CliConfig(system_prompt_file=str(tmp_path / "missing.md")),
            tmp_path,
        )


def test_parse_omp_events_sums_message_end_without_double_counting() -> None:
    events = [
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "provider": "llama.cpp",
                "model": "qwen3.8-flash-next",
                "content": [{"type": "thinking", "thinking": "reading"}],
                "usage": {"input": 100, "cacheRead": 10, "cacheWrite": 0, "output": 20},
                "stopReason": "toolUse",
            },
        },
        {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "provider": "llama.cpp",
                "model": "qwen3.8-flash-next",
                "content": [],
                "usage": {"input": 100, "cacheRead": 10, "cacheWrite": 0, "output": 20},
                "stopReason": "toolUse",
            },
        },
        {
            "type": "message_end",
            "message": {
                "role": "assistant",
                "provider": "llama.cpp",
                "model": "qwen3.8-flash-next",
                "content": [{"type": "text", "text": "MAGIC_TOKEN_42"}],
                "usage": {"input": 15, "cacheRead": 120, "cacheWrite": 5, "output": 8},
                "stopReason": "stop",
            },
        },
        {
            "type": "turn_end",
            "message": {
                "role": "assistant",
                "provider": "llama.cpp",
                "model": "qwen3.8-flash-next",
                "content": [{"type": "text", "text": "MAGIC_TOKEN_42"}],
                "usage": {"input": 15, "cacheRead": 120, "cacheWrite": 5, "output": 8},
                "stopReason": "stop",
            },
        },
        {
            "type": "agent_end",
            "messages": [
                {
                    "role": "assistant",
                    "provider": "llama.cpp",
                    "model": "qwen3.8-flash-next",
                    "content": [{"type": "text", "text": "MAGIC_TOKEN_42"}],
                    "usage": {"input": 15, "cacheRead": 120, "cacheWrite": 5, "output": 8},
                    "stopReason": "stop",
                }
            ],
        },
    ]
    raw = "\n".join(json.dumps(e) for e in events)
    parsed = shim.parse_omp_events(raw, "llama.cpp/qwen3.8-flash-next")
    assert parsed.assistant_text == "MAGIC_TOKEN_42"
    assert parsed.stop_reason == "end_turn"
    assert parsed.model_name == "llama.cpp/qwen3.8-flash-next"
    assert parsed.usage.input_tokens == 115
    assert parsed.usage.cache_read_input_tokens == 130
    assert parsed.usage.cache_creation_input_tokens == 5
    assert parsed.usage.output_tokens == 28

    env = shim.build_success_envelope(parsed)
    assert env["type"] == "result"
    assert env["is_error"] is False
    assert env["result"] == "MAGIC_TOKEN_42"
    assert env["usage"] == {
        "input_tokens": 115,
        "cache_read_input_tokens": 130,
        "cache_creation_input_tokens": 5,
        "output_tokens": 28,
    }
    assert env["modelUsage"]["llama.cpp/qwen3.8-flash-next"] == {
        "inputTokens": 115,
        "cacheReadInputTokens": 130,
        "cacheCreationInputTokens": 5,
        "outputTokens": 28,
    }


def test_subprocess_stream_json_inline_image_and_isolation_flags(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture_file = tmp_path / "captured.json"

    _write_fake_omp(
        bin_dir,
        f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
stdin_data = sys.stdin.read()
at_files = [a[1:] for a in args if a.startswith("@")]
img_sizes = [pathlib.Path(p).stat().st_size for p in at_files]
pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{
    "args": args,
    "stdin": stdin_data,
    "at_files": at_files,
    "img_sizes": img_sizes,
}}))
print(json.dumps({{
    "type": "message_end",
    "message": {{
        "role": "assistant",
        "provider": "llama.cpp",
        "model": "qwen3.8-flash-next",
        "content": [{{"type": "text", "text": "Red"}}],
        "usage": {{"input": 50, "cacheRead": 0, "cacheWrite": 0, "output": 1}},
        "stopReason": "stop",
    }},
}}))
""",
    )

    stream_in = (
        json.dumps(
            {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/png",
                                "data": PNG_1X1_B64,
                            },
                        },
                        {"type": "text", "text": "What color is this image?"},
                    ],
                },
            }
        )
        + "\n"
    )

    env = _hermetic_shim_env(tmp_path)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["PI_OMP_PATH"] = str(bin_dir / "omp")
    env["LIFEOS_TOOLS_MODEL_NAME"] = "llama.cpp/qwen3.8-flash-next"
    env["LIFEOS_TOOLS_MODEL_EFFORT"] = "low"

    res = subprocess.run(
        [
            sys.executable,
            str(SHIM_PATH),
            "--print",
            "--model",
            "claude-opus-4-6",
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--verbose",
            "--tools",
            "",
            "--system-prompt",
            "",
        ],
        input=stream_in,
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 0, res.stderr

    captured = json.loads(capture_file.read_text(encoding="utf-8"))
    args = captured["args"]
    assert "--no-extensions" in args
    assert "--no-context-files" in args
    assert "--profile=isolated" in args
    assert "--no-session" in args
    assert "--model=llama.cpp/qwen3.8-flash-next" in args
    assert "--thinking=low" in args
    assert "--no-tools" in args
    assert f"--system-prompt={shim.MINIMAL_SYSTEM_PROMPT}" in args
    assert captured["stdin"] == "What color is this image?"
    assert captured["img_sizes"] == [len(base64.b64decode(PNG_1X1_B64))]
    # Temp image directory must be cleaned up after exit
    assert not Path(captured["at_files"][0]).exists()

    lines = [json.loads(ln) for ln in res.stdout.splitlines() if ln.strip()]
    assert len(lines) == 3
    assert lines[0]["type"] == "system"
    assert lines[0]["subtype"] == "init"
    assert lines[0]["apiKeySource"] == "none"
    assert lines[1]["type"] == "assistant"
    assert lines[2]["type"] == "result"
    assert lines[2]["is_error"] is False
    assert lines[2]["result"] == "Red"


def test_subprocess_error_envelopes(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_fake_omp(
        bin_dir,
        """#!/usr/bin/env python3
import json, sys
print(json.dumps({
    "type": "message_end",
    "message": {
        "role": "assistant",
        "provider": "llama.cpp",
        "model": "qwen3.8-flash-next",
        "content": [],
        "stopReason": "error",
        "errorMessage": "backend unreachable",
    },
}))
sys.exit(1)
""",
    )
    env = _hermetic_shim_env(tmp_path)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["PI_OMP_PATH"] = str(bin_dir / "omp")
    env["LIFEOS_CLAUDE_SHIM_DIRECT"] = "0"

    res_json = subprocess.run(
        [sys.executable, str(SHIM_PATH), "--print", "--output-format", "json", "hi"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res_json.returncode == 1
    err_env = json.loads(res_json.stdout)
    assert err_env["is_error"] is True
    assert "backend unreachable" in err_env["result"]

    res_stream = subprocess.run(
        [
            sys.executable,
            str(SHIM_PATH),
            "--print",
            "--output-format",
            "stream-json",
            "hi",
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res_stream.returncode == 1
    stream_lines = [json.loads(ln) for ln in res_stream.stdout.splitlines()]
    assert stream_lines[0]["subtype"] == "init"
    assert stream_lines[0]["apiKeySource"] == "none"
    assert stream_lines[1]["type"] == "result"
    assert stream_lines[1]["is_error"] is True

    res_text = subprocess.run(
        [sys.executable, str(SHIM_PATH), "--print", "--output-format", "text", "hi"],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res_text.returncode == 1
    assert "backend unreachable" in res_text.stderr


def test_sigterm_terminates_child_omp(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pid_file = tmp_path / "omp.pid"

    _write_fake_omp(
        bin_dir,
        f"""#!/usr/bin/env python3
import os, pathlib, time
pathlib.Path({str(pid_file)!r}).write_text(str(os.getpid()))
time.sleep(30)
""",
    )
    env = _hermetic_shim_env(tmp_path)
    env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
    env["PI_OMP_PATH"] = str(bin_dir / "omp")
    env["LIFEOS_CLAUDE_SHIM_DIRECT"] = "0"

    proc = subprocess.Popen(
        [sys.executable, str(SHIM_PATH), "--print", "sleep"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    try:
        deadline = time.monotonic() + 5.0
        while not pid_file.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert pid_file.exists(), "fake omp never started"
        child_pid = int(pid_file.read_text().strip())

        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=5)
        assert proc.returncode != 0

        # Ensure child omp process is gone and not orphaned
        dead = False
        wait_child = time.monotonic() + 3.0
        while time.monotonic() < wait_child:
            try:
                os.kill(child_pid, 0)
                time.sleep(0.05)
            except ProcessLookupError:
                dead = True
                break
        assert dead, f"child omp pid {child_pid} left running after SIGTERM"
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()


# --- Hook bridge opt-in (LIFEOS_BRIDGE) and session identity ---------------------
# The shim runs every child isolated, which drops the LifeOS hook bridge (an omp
# extension). A caller opts in per spawn; the gate must be exact, a missing bridge file
# must degrade to an isolated run, and every child must carry a real session id so hook
# state stops landing in STATE/*/unknown.json.


def test_bridge_gate_units(tmp_path: Path) -> None:
    ext = tmp_path / "OmpHooksBridge.ts"
    ext.write_text("// bridge stub", encoding="utf-8")

    # Gate off by default; only truthy spellings opt in.
    assert shim.resolve_bridge_extension({}) is None
    for value in ("0", "", "false", "off"):
        assert (
            shim.resolve_bridge_extension(
                {"LIFEOS_BRIDGE": value, "LIFEOS_BRIDGE_EXTENSION": str(ext)}
            )
            is None
        )

    # Opted in: the explicit path wins.
    assert shim.resolve_bridge_extension(
        {"LIFEOS_BRIDGE": "1", "LIFEOS_BRIDGE_EXTENSION": str(ext)}
    ) == str(ext)
    assert shim.resolve_bridge_extension(
        {"LIFEOS_BRIDGE": "TRUE", "LIFEOS_BRIDGE_EXTENSION": str(ext)}
    ) == str(ext)

    # OMP_BRIDGE_DISABLE=1 hard-blocks bridge loading even if LIFEOS_BRIDGE=1 is set (hook recursion guard).
    assert (
        shim.resolve_bridge_extension(
            {
                "LIFEOS_BRIDGE": "1",
                "OMP_BRIDGE_DISABLE": "1",
                "LIFEOS_BRIDGE_EXTENSION": str(ext),
            }
        )
        is None
    )

    # A missing bridge degrades to isolated, never to a failed inference call.
    missing = tmp_path / "absent.ts"
    assert (
        shim.resolve_bridge_extension(
            {"LIFEOS_BRIDGE": "yes", "LIFEOS_BRIDGE_EXTENSION": str(missing)}
        )
        is None
    )

    # The gate is never inherited: an inference hook spawns `claude` again, and an inherited
    # gate loads the bridge in every nested child (measured 85 SessionStart + 72 Stop
    # dispatches from one prompt). The session id is set; the caller's other keys survive.
    sid = shim.new_session_id()
    child = shim.child_environment(
        sid,
        {shim.BRIDGE_REQUEST_ENV: "1", shim.BRIDGE_PATH_ENV: str(ext), "PATH": "/usr/bin"},
    )
    assert child[shim.SESSION_ID_ENV] == sid
    assert child["PATH"] == "/usr/bin"
    assert shim.BRIDGE_REQUEST_ENV not in child
    assert shim.BRIDGE_PATH_ENV not in child


def test_build_omp_command_appends_bridge_flag() -> None:
    base = shim.build_omp_command("omp", "llama.cpp/x", "high", [], [], [])
    assert "-e" not in base
    assert "--no-judge" in base
    assert "--no-spotlight" in base
    assert "--only-mcp=local-tools" in base
    assert shim.child_environment("sid-1")["OMP_EPHEMERAL"] == "1"

    gated = shim.build_omp_command(
        "omp", "llama.cpp/x", "high", [], [], [], "/ext/OmpHooksBridge.ts"
    )
    idx = gated.index("-e")
    assert gated[idx + 1] == "/ext/OmpHooksBridge.ts"
    # Isolation is untouched: the opt-in adds one extension, not discovery.
    assert "--no-extensions" in gated and "--profile=isolated" in gated


def test_gated_run_loads_bridge_and_exports_session_id(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture_file = tmp_path / "captured.json"
    ext = tmp_path / "OmpHooksBridge.ts"
    ext.write_text("// bridge stub", encoding="utf-8")

    _write_fake_omp(
        bin_dir,
        f"""#!/usr/bin/env python3
import json, os, pathlib, sys
pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{
    "args": sys.argv[1:],
    "session_id": os.environ.get("OMP_SESSION_ID"),
}}))
print(json.dumps({{
    "type": "message_end",
    "message": {{
        "role": "assistant",
        "provider": "llama.cpp",
        "model": "qwen3.8-flash-next",
        "content": [{{"type": "text", "text": "ok"}}],
        "usage": {{"input": 1, "cacheRead": 0, "cacheWrite": 0, "output": 1}},
        "stopReason": "stop",
    }},
}}))
""",
    )

    def run(extra_env: dict[str, str]) -> dict:
        env = _hermetic_shim_env(tmp_path)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["PI_OMP_PATH"] = str(bin_dir / "omp")
        env["LIFEOS_TOOLS_MODEL_NAME"] = "llama.cpp/qwen3.8-flash-next"
        env.update(extra_env)
        res = subprocess.run(
            [sys.executable, str(SHIM_PATH), "--print", "--output-format", "text"],
            input="ping",
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        return json.loads(capture_file.read_text(encoding="utf-8"))

    plain = run({"LIFEOS_CLAUDE_SHIM_DIRECT": "0"})
    assert "-e" not in plain["args"], "default path must stay hook-free"
    # Every child carries a session id, gated or not: hooks key state on it.
    uuidlib.UUID(plain["session_id"])

    # Bridged runs always route through omp even when direct fast-path is enabled.
    gated = run({"LIFEOS_BRIDGE": "1", "LIFEOS_BRIDGE_EXTENSION": str(ext)})
    idx = gated["args"].index("-e")
    assert gated["args"][idx + 1] == str(ext)
    uuidlib.UUID(gated["session_id"])

    # Missing bridge file: call succeeds, no -e appended.
    absent = run(
        {
            "LIFEOS_BRIDGE": "1",
            "LIFEOS_BRIDGE_EXTENSION": str(tmp_path / "gone.ts"),
            "LIFEOS_CLAUDE_SHIM_DIRECT": "0",
        }
    )
    assert "-e" not in absent["args"]
    # Session id is unified across --session-id flag and OMP_SESSION_ID env.
    assert f"--session-id={plain['session_id']}" in plain["args"]
    assert f"--session-id={gated['session_id']}" in gated["args"]


def test_session_id_and_agent_name_forwarded() -> None:
    cfg = shim.parse_args(["--print", "--session-id", "custom-sid-123", "--agent", "reviewer"])
    assert cfg.session_id == "custom-sid-123"
    assert cfg.agent_name == "reviewer"

    cmd = shim.build_omp_command(
        "omp",
        "llama.cpp/x",
        "medium",
        [],
        [],
        [],
        session_id=cfg.session_id,
        agent_name=cfg.agent_name,
    )
    assert "--session-id=custom-sid-123" in cmd
    assert "--agent-name=reviewer" in cmd


def test_source_parent_call_id_router_client_id_and_telemetry(tmp_path: Path) -> None:
    import http.server
    import threading
    from typing import Any

    cfg = shim.parse_args(
        ["--print", "--source", "lifeos:judge", "--parent-call-id", "CL-root-1", "hi"]
    )
    assert cfg.source == "lifeos:judge"
    assert cfg.parent_call_id == "CL-root-1"

    child_env = shim.child_environment("sid-abc", {"PATH": "/usr/bin"}, call_id="CL-child-1")
    assert child_env["MYPAI_ROUTER_CLIENT_ID"] == "lifeos"
    assert child_env["MYPAI_PARENT_CALL_ID"] == "CL-child-1"

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture_file = tmp_path / "captured.json"
    _write_fake_omp(
        bin_dir,
        f"""#!/usr/bin/env python3
import json, os, pathlib
pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{
    "router_client_id": os.environ.get("MYPAI_ROUTER_CLIENT_ID"),
    "parent_call_id": os.environ.get("MYPAI_PARENT_CALL_ID"),
}}))
print(json.dumps({{
    "type": "message_end",
    "message": {{
        "role": "assistant",
        "provider": "llama.cpp",
        "model": "qwen3.8-flash-next",
        "content": [{{"type": "text", "text": "telemetry ok"}}],
        "usage": {{"input": 25, "cacheRead": 5, "cacheWrite": 0, "output": 10}},
        "stopReason": "stop",
    }},
}}))
""",
    )

    posts: list[dict[str, Any]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = _hermetic_shim_env(tmp_path)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["PI_OMP_PATH"] = str(bin_dir / "omp")
        env["LIFEOS_CLAUDE_SHIM_DIRECT"] = "0"
        env.pop("MYPAI_TELEMETRY_DISABLE", None)
        env["PRINCIPAL_GATEWAY_URL"] = f"http://127.0.0.1:{port}"
        env["PRINCIPAL_GATEWAY_TOKEN"] = "tok-claude"
        res = subprocess.run(
            [
                sys.executable,
                str(SHIM_PATH),
                "--print",
                "--output-format",
                "text",
                "--source",
                "lifeos:judge",
                "--parent-call-id",
                "CL-root-1",
                "hi",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        assert res.stdout.strip() == "telemetry ok"

        cap = json.loads(capture_file.read_text(encoding="utf-8"))
        assert cap["router_client_id"] == "lifeos"
        assert cap["parent_call_id"].startswith("CL-")

        done = [p for p in posts if p.get("status") == "done"]
        assert len(done) == 1
        assert done[0]["runner"] == "claude-shim"
        assert done[0]["lane"] == "local"
        assert done[0]["client_id"] == "lifeos"
        assert done[0]["source"] == "lifeos:judge"
        assert done[0]["parent_call_id"] == "CL-root-1"
        assert done[0]["call_id"] == cap["parent_call_id"]
        assert done[0]["input_tokens"] == 25
        assert done[0]["cached_input_tokens"] == 5
        assert done[0]["output_tokens"] == 10
    finally:
        server.shutdown()
        server.server_close()


def test_parse_args_bare_bool_flag_does_not_swallow_prompt() -> None:
    shim = load_shim_module()
    cfg = shim.parse_args(["--print", "--bare", "hello from v10 worker"], stdin_is_tty=True)
    assert cfg.positional_args == ["hello from v10 worker"]


def test_haiku_tier_detection_and_local_tiny_offload_resolution() -> None:
    base_env = {
        "LIFEOS_TOOLS_MODEL_NAME": "llama.cpp/qwen3.8-flash-next",
        "LIFEOS_TOOLS_HAIKU_MODEL": "llama.cpp/nanbeige4.3-3b",
    }

    # Tier matching helper covers all documented haiku spellings and rejects non-haiku models
    for model_name in (
        "haiku",
        "HAIKU",
        "low",
        "claude-haiku-4-5",
        "claude-haiku-4-5-20251001",
        "claude-3-haiku-20240307",
        "claude-3-5-haiku-20241022",
        "claude-3.5-haiku",
        "claude-4-haiku-20251001",
        "claude-4-5-haiku",
    ):
        assert shim._is_haiku_tier(model_name) is True
        assert shim.resolve_model(model_name, base_env, tools_disabled=True) == (
            "llama.cpp/nanbeige4.3-3b"
        )

    for non_haiku in (
        "",
        "sonnet",
        "opus",
        "medium",
        "high",
        "claude-sonnet-4-5",
        "claude-opus-4-6",
        "anthropic/claude-haiku-4-5",
    ):
        assert shim._is_haiku_tier(non_haiku) is False

    # Case 2: haiku + tools enabled -> stays on $LIFEOS_TOOLS_MODEL_NAME
    assert shim.resolve_model("haiku", base_env, tools_disabled=False) == (
        "llama.cpp/qwen3.8-flash-next"
    )
    assert shim.resolve_model("claude-haiku-4-5", base_env) == "llama.cpp/qwen3.8-flash-next"

    # Case 3: sonnet / opus + tools disabled -> stays on $LIFEOS_TOOLS_MODEL_NAME
    assert shim.resolve_model("sonnet", base_env, tools_disabled=True) == (
        "llama.cpp/qwen3.8-flash-next"
    )
    assert shim.resolve_model("opus", base_env, tools_disabled=True) == (
        "llama.cpp/qwen3.8-flash-next"
    )
    assert shim.resolve_model("claude-sonnet-4-5", base_env, tools_disabled=True) == (
        "llama.cpp/qwen3.8-flash-next"
    )

    # Case 4: Cloud prefix or invalid model id in LIFEOS_TOOLS_HAIKU_MODEL fails closed
    for bad_haiku_env in (
        "anthropic/claude-haiku-4-5",
        "openai/gpt-4o-mini",
        "CROSS_VENDOR.openai/gpt-4o",
        "nanbeige4.3-3b",
        "llama.cpp/",
        "/nanbeige4.3-3b",
    ):
        env_bad = {
            "LIFEOS_TOOLS_MODEL_NAME": "llama.cpp/qwen3.8-flash-next",
            "LIFEOS_TOOLS_HAIKU_MODEL": bad_haiku_env,
        }
        assert shim.resolve_model("haiku", env_bad, tools_disabled=True) == (
            "llama.cpp/qwen3.8-flash-next"
        )

    # Case 5: Unset / empty LIFEOS_TOOLS_HAIKU_MODEL preserves existing fallback behavior
    assert (
        shim.resolve_model(
            "haiku",
            {"LIFEOS_TOOLS_MODEL_NAME": "llama.cpp/qwen3.8-flash-next"},
            tools_disabled=True,
        )
        == "llama.cpp/qwen3.8-flash-next"
    )
    assert shim.resolve_model("haiku", {}, tools_disabled=True) == shim.DEFAULT_MODEL

    # Precedence 1: Explicit local provider/model in --model always wins over haiku offload
    assert (
        shim.resolve_model("llama.cpp/qwen3.6-35B-A3B", base_env, tools_disabled=True)
        == "llama.cpp/qwen3.6-35B-A3B"
    )

    # Effort resolution forces thinking=off for non-reasoning local-tiny (nanbeige4.3-3b)
    assert (
        shim.resolve_effort(
            "low",
            {"LIFEOS_TOOLS_MODEL_EFFORT": "medium"},
            model="llama.cpp/nanbeige4.3-3b",
        )
        == "off"
    )
    assert (
        shim.resolve_effort(
            "low",
            {"LIFEOS_TOOLS_MODEL_EFFORT": "medium"},
            model="llama.cpp/qwen3.8-flash-next",
        )
        == "medium"
    )


def test_subprocess_haiku_offload_tools_disabled_and_enabled(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    capture_file = tmp_path / "captured_haiku.json"

    _write_fake_omp(
        bin_dir,
        f"""#!/usr/bin/env python3
import json, pathlib, sys
pathlib.Path({str(capture_file)!r}).write_text(json.dumps({{"args": sys.argv[1:]}}))
print(json.dumps({{
    "type": "message_end",
    "message": {{
        "role": "assistant",
        "provider": "llama.cpp",
        "model": "nanbeige4.3-3b",
        "content": [{{"type": "text", "text": "fast-ok"}}],
        "usage": {{"input": 10, "cacheRead": 0, "cacheWrite": 0, "output": 2}},
        "stopReason": "stop",
    }},
}}))
""",
    )

    def _run(cli_args: list[str], extra_env: dict[str, str] | None = None) -> list[str]:
        env = _hermetic_shim_env(tmp_path)
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["PI_OMP_PATH"] = str(bin_dir / "omp")
        env["LIFEOS_CLAUDE_SHIM_DIRECT"] = "0"
        env["LIFEOS_TOOLS_MODEL_NAME"] = "llama.cpp/qwen3.8-flash-next"
        env["LIFEOS_TOOLS_MODEL_EFFORT"] = "medium"
        env["LIFEOS_TOOLS_HAIKU_MODEL"] = "llama.cpp/nanbeige4.3-3b"
        if extra_env:
            env.update(extra_env)
        res = subprocess.run(
            [sys.executable, str(SHIM_PATH), "--print", "--output-format", "text", *cli_args],
            input="classify this",
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        return json.loads(capture_file.read_text(encoding="utf-8"))["args"]

    # Tool-less haiku (--tools "" and --tools NONE) offloads to local-tiny with --thinking=off
    # and strips omp's coding-agent prompt via MINIMAL_SYSTEM_PROMPT when --system-prompt is omitted
    args_empty = _run(["--model", "haiku", "--tools", ""])
    assert "--model=llama.cpp/nanbeige4.3-3b" in args_empty
    assert "--thinking=off" in args_empty
    assert "--no-tools" in args_empty
    assert f"--system-prompt={shim.MINIMAL_SYSTEM_PROMPT}" in args_empty

    args_none = _run(["--model", "claude-haiku-4-5", "--tools", "NONE"])
    assert "--model=llama.cpp/nanbeige4.3-3b" in args_none
    assert "--thinking=off" in args_none
    assert "--no-tools" in args_none
    assert f"--system-prompt={shim.MINIMAL_SYSTEM_PROMPT}" in args_none

    # Tool-enabled haiku (--tools Read,Bash or omitted --tools) stays on qwen3.8-flash-next
    args_tools = _run(["--model", "haiku", "--tools", "Read,Bash"])
    assert "--model=llama.cpp/qwen3.8-flash-next" in args_tools
    assert "--thinking=medium" in args_tools
    assert "--tools=read,bash" in args_tools

    args_default = _run(["--model", "haiku"])
    assert "--model=llama.cpp/qwen3.8-flash-next" in args_default
    assert "--thinking=medium" in args_default

    # Sonnet with --tools none stays on qwen3.8-flash-next
    args_sonnet = _run(["--model", "sonnet", "--tools", "none"])
    assert "--model=llama.cpp/qwen3.8-flash-next" in args_sonnet
    assert "--thinking=medium" in args_sonnet

    # Cloud prefix in LIFEOS_TOOLS_HAIKU_MODEL fails closed to qwen3.8-flash-next
    args_cloud = _run(
        ["--model", "haiku", "--tools", "none"],
        extra_env={"LIFEOS_TOOLS_HAIKU_MODEL": "anthropic/claude-haiku-4-5"},
    )
    assert "--model=llama.cpp/qwen3.8-flash-next" in args_cloud
    assert "--thinking=medium" in args_cloud


def test_direct_fast_path_gating_loopback_guard_and_helpers(tmp_path: Path) -> None:
    # Default gating: tool-less, bridge-less, image-less -> direct fast-path
    assert (
        shim.should_use_direct_fast_path(
            tool_args=["--no-tools"],
            bridge_extension=None,
            attachment_args=[],
            environ={},
        )
        is True
    )
    # Opt-out spellings disable direct fast-path
    for disabled in ("0", "false", "FALSE", "no", "off", " Off "):
        assert (
            shim.should_use_direct_fast_path(
                tool_args=["--no-tools"],
                bridge_extension=None,
                attachment_args=[],
                environ={"LIFEOS_CLAUDE_SHIM_DIRECT": disabled},
            )
            is False
        )
    # Tools enabled, bridge active, or attachments present -> omp path
    assert (
        shim.should_use_direct_fast_path(
            tool_args=["--tools=read,bash"],
            bridge_extension=None,
            attachment_args=[],
            environ={},
        )
        is False
    )
    assert (
        shim.should_use_direct_fast_path(
            tool_args=["--no-tools"],
            bridge_extension="/ext/OmpHooksBridge.ts",
            attachment_args=[],
            environ={},
        )
        is False
    )
    assert (
        shim.should_use_direct_fast_path(
            tool_args=["--no-tools"],
            bridge_extension=None,
            attachment_args=["@/tmp/image_0.png"],
            environ={},
        )
        is False
    )

    # Loopback guard enforces loopback-only LOCAL_ROUTER_BASE_URL / OPENAI_BASE_URL and strips trailing /v1
    assert shim.resolve_local_router_url({}) == "http://127.0.0.1:21080"
    assert (
        shim.resolve_local_router_url({"LOCAL_ROUTER_BASE_URL": "http://127.0.0.1:21999"})
        == "http://127.0.0.1:21999"
    )
    assert (
        shim.resolve_local_router_url({"LOCAL_ROUTER_BASE_URL": "http://localhost:21080/v1/"})
        == "http://localhost:21080"
    )
    assert (
        shim.resolve_local_router_url({"OPENAI_BASE_URL": "http://[::1]:21080/v1"})
        == "http://[::1]:21080"
    )
    # Retired LOCAL_ROUTER_URL is no longer honored
    assert (
        shim.resolve_local_router_url({"LOCAL_ROUTER_URL": "http://127.0.0.1:29999"})
        == "http://127.0.0.1:21080"
    )
    for bad_url in (
        "https://evil.example.com:21080",
        "http://192.168.1.50:21080",
        "http://user:pass@127.0.0.1:21080",
        "http://127.0.0.1@evil.example.com:21080",
        "ftp://127.0.0.1:21080",
        "http://127.0.0.1:21080?q=1",
        "http://127.0.0.1:21080#frag",
    ):
        assert shim.resolve_local_router_url({"LOCAL_ROUTER_BASE_URL": bad_url}) == (
            "http://127.0.0.1:21080"
        )

    # Wire model stripping preserves leaf model
    assert shim.strip_local_provider_prefix("llama.cpp/nanbeige4.3-3b") == "nanbeige4.3-3b"
    assert shim.strip_local_provider_prefix("llama.cpp/qwen3.8-flash-next") == "qwen3.8-flash-next"
    assert shim.strip_local_provider_prefix("tiny") == "tiny"

    # Direct system prompt assembly (zero boilerplate)
    assert shim.resolve_direct_system_prompt(shim.CliConfig()) == shim.MINIMAL_SYSTEM_PROMPT
    assert (
        shim.resolve_direct_system_prompt(shim.CliConfig(system_prompt=""))
        == shim.MINIMAL_SYSTEM_PROMPT
    )
    sp_file = tmp_path / "sys.md"
    sp_file.write_text("Classify intent.", encoding="utf-8")
    ap_file = tmp_path / "append.md"
    ap_file.write_text("Return JSON only.", encoding="utf-8")
    assert (
        shim.resolve_direct_system_prompt(
            shim.CliConfig(system_prompt_file=str(sp_file), append_system_prompt_file=str(ap_file))
        )
        == "Classify intent.\n\nReturn JSON only."
    )
    assert (
        shim.resolve_direct_system_prompt(
            shim.CliConfig(system_prompt="System A", append_system_prompt="Tail B")
        )
        == "System A\n\nTail B"
    )

    # Numeric CLI flags parsing & validation
    cfg = shim.parse_args(
        ["--print", "--max-tokens", "256", "--temperature", "0.25", "--timeout", "15", "hi"]
    )
    assert cfg.max_tokens == 256
    assert cfg.temperature == pytest.approx(0.25)
    assert cfg.timeout_seconds == pytest.approx(15.0)
    assert cfg.validation_errors == []

    bad_cfg = shim.parse_args(["--max-tokens", "0", "--temperature", "nan", "--timeout", "-2"])
    assert len(bad_cfg.validation_errors) == 3


def test_direct_fast_path_end_to_end_request_response_and_telemetry(tmp_path: Path) -> None:
    import http.server
    import threading
    from typing import Any

    router_reqs: list[dict[str, Any]] = []
    telemetry_posts: list[dict[str, Any]] = []

    class _RouterHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            body = json.loads(raw)
            router_reqs.append(
                {
                    "path": self.path,
                    "client_id": self.headers.get("X-Client-Id"),
                    "call_id": self.headers.get("X-MyPAI-Call-Id"),
                    "body": body,
                }
            )
            resp = {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "OK"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 18,
                    "completion_tokens": 2,
                    "prompt_tokens_details": {"cached_tokens": 6},
                },
            }
            payload = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    class _GatewayHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            telemetry_posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    router_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RouterHandler)
    gw_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    router_thread = threading.Thread(target=router_srv.serve_forever, daemon=True)
    gw_thread = threading.Thread(target=gw_srv.serve_forever, daemon=True)
    router_thread.start()
    gw_thread.start()
    try:
        router_port = router_srv.server_address[1]
        gw_port = gw_srv.server_address[1]

        env = _hermetic_shim_env(tmp_path)
        # Deliberately omit omp from PATH to prove direct fast-path never spawns omp
        env["PATH"] = str(tmp_path / "empty-bin")
        env.pop("PI_OMP_PATH", None)
        env.pop("MYPAI_TELEMETRY_DISABLE", None)
        env["LOCAL_ROUTER_BASE_URL"] = f"http://127.0.0.1:{router_port}/v1"
        env["LIFEOS_TOOLS_MODEL_NAME"] = "llama.cpp/qwen3.8-flash-next"
        env["LIFEOS_TOOLS_MODEL_EFFORT"] = "medium"
        env["LIFEOS_TOOLS_HAIKU_MODEL"] = "llama.cpp/nanbeige4.3-3b"
        env["PRINCIPAL_GATEWAY_URL"] = f"http://127.0.0.1:{gw_port}"
        env["PRINCIPAL_GATEWAY_TOKEN"] = "tok-direct"

        # 1. Tool-less haiku -> local-tiny direct with reasoning_budget=0 and canonical modelUsage
        res = subprocess.run(
            [
                sys.executable,
                str(SHIM_PATH),
                "-p",
                "--model",
                "haiku",
                "--tools",
                "none",
                "--output-format",
                "json",
                "--max-tokens",
                "128",
                "--temperature",
                "0.1",
                "--timeout",
                "15",
                "--source",
                "lifeos:hook",
                "Reply OK",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        envelope = json.loads(res.stdout)
        assert envelope["is_error"] is False
        assert envelope["result"] == "OK"
        assert envelope["stop_reason"] == "end_turn"
        assert envelope["usage"] == {
            "input_tokens": 18,
            "cache_read_input_tokens": 6,
            "cache_creation_input_tokens": 0,
            "output_tokens": 2,
        }
        assert "llama.cpp/nanbeige4.3-3b" in envelope["modelUsage"]
        assert envelope["modelUsage"]["llama.cpp/nanbeige4.3-3b"]["outputTokens"] == 2

        assert len(router_reqs) == 1
        req0 = router_reqs[0]
        assert req0["path"] == "/v1/chat/completions"
        assert req0["client_id"] == "lifeos"
        assert req0["call_id"].startswith("CL-")
        assert req0["body"]["model"] == "nanbeige4.3-3b"
        assert req0["body"]["reasoning_budget"] == 0
        assert req0["body"]["chat_template_kwargs"] == {"enable_thinking": False}
        assert req0["body"]["max_tokens"] == 128
        assert req0["body"]["temperature"] == pytest.approx(0.1)
        assert req0["body"]["messages"] == [
            {"role": "system", "content": shim.MINIMAL_SYSTEM_PROMPT},
            {"role": "user", "content": "Reply OK"},
        ]

        done_rows = [p for p in telemetry_posts if p.get("status") == "done"]
        assert len(done_rows) == 1
        assert done_rows[0]["model"] == "llama.cpp/nanbeige4.3-3b"
        assert done_rows[0]["metadata"]["transport"] == "direct"
        assert done_rows[0]["input_tokens"] == 18
        assert done_rows[0]["cached_input_tokens"] == 6
        assert done_rows[0]["output_tokens"] == 2

        # 2. Tool-less sonnet -> qwen3.8-flash-next direct (effort=medium => no reasoning_budget=0)
        res2 = subprocess.run(
            [
                sys.executable,
                str(SHIM_PATH),
                "-p",
                "--model",
                "sonnet",
                "--tools",
                "",
                "--system-prompt",
                "Be terse.",
                "--append-system-prompt",
                "One word.",
                "--output-format",
                "stream-json",
                "Ping",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert res2.returncode == 0, res2.stderr
        req1 = router_reqs[1]
        assert req1["body"]["model"] == "qwen3.8-flash-next"
        assert "reasoning_budget" not in req1["body"]
        assert "chat_template_kwargs" not in req1["body"]
        assert req1["body"]["messages"] == [
            {"role": "system", "content": "Be terse.\n\nOne word."},
            {"role": "user", "content": "Ping"},
        ]
        stream_events = [json.loads(ln) for ln in res2.stdout.splitlines() if ln.strip()]
        assert len(stream_events) == 3
        assert stream_events[0]["model"] == "llama.cpp/qwen3.8-flash-next"
        assert stream_events[2]["result"] == "OK"
        assert "llama.cpp/qwen3.8-flash-next" in stream_events[2]["modelUsage"]
    finally:
        router_srv.shutdown()
        router_srv.server_close()
        gw_srv.shutdown()
        gw_srv.server_close()


def test_http_error_status_mapping_and_direct_router_errors(tmp_path: Path) -> None:
    import http.server
    import threading
    from typing import Any

    # Unit checks for classify_error_status
    assert shim.classify_error_status("Model 'dead-id' not found") == 404
    assert shim.classify_error_status("Unknown model foo") == 404
    assert shim.classify_error_status("Unsupported --output-format: xml") == 400
    assert shim.classify_error_status("Invalid JSON on stdin") == 400
    assert shim.classify_error_status("Local router returned HTTP 429: slow down") == 429
    assert shim.classify_error_status("backend unreachable") == 503
    assert shim.classify_error_status("Request timed out") == 504
    assert shim.classify_error_status("unexpected crash") == 500
    assert shim.classify_error_status("omp executable not found on PATH", status_code=500) == 500
    assert shim.classify_error_status("generic", status_code=404) == 404

    next_status: dict[str, Any] = {
        "code": 404,
        "body": {"error": {"message": "model 'dead' not found"}},
    }

    class _ErrRouter(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            payload = json.dumps(next_status["body"]).encode("utf-8")
            self.send_response(int(next_status["code"]))
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ErrRouter)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        env = _hermetic_shim_env(tmp_path)
        env["LOCAL_ROUTER_BASE_URL"] = f"http://127.0.0.1:{srv.server_address[1]}/v1"

        # HTTP 404 propagates exact api_error_status=404
        res_404 = subprocess.run(
            [
                sys.executable,
                str(SHIM_PATH),
                "-p",
                "--model",
                "llama.cpp/dead",
                "--tools",
                "none",
                "--output-format",
                "json",
                "hi",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert res_404.returncode == 1
        err_404 = json.loads(res_404.stdout)
        assert err_404["is_error"] is True
        assert err_404["api_error_status"] == 404
        assert "not found" in err_404["error"]

        # HTTP 400 propagates exact api_error_status=400 in stream-json too
        next_status["code"] = 400
        next_status["body"] = {"error": "invalid max_tokens"}
        res_400 = subprocess.run(
            [
                sys.executable,
                str(SHIM_PATH),
                "-p",
                "--tools",
                "none",
                "--output-format",
                "stream-json",
                "hi",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert res_400.returncode == 1
        lines = [json.loads(ln) for ln in res_400.stdout.splitlines() if ln.strip()]
        assert lines[1]["api_error_status"] == 400

        # Invalid CLI numeric flag fails fast with api_error_status=400
        res_bad_flag = subprocess.run(
            [
                sys.executable,
                str(SHIM_PATH),
                "-p",
                "--max-tokens",
                "0",
                "--output-format",
                "json",
                "hi",
            ],
            capture_output=True,
            text=True,
            env=env,
        )
        assert res_bad_flag.returncode == 1
        assert json.loads(res_bad_flag.stdout)["api_error_status"] == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_direct_fast_path_sigterm_and_try_finally_telemetry_cancellation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import http.server
    import threading
    from typing import Any

    # 1. Subprocess SIGTERM during blocking direct HTTP call exits promptly and posts cancelled telemetry
    req_started = threading.Event()
    release_server = threading.Event()
    telemetry_posts: list[dict[str, Any]] = []

    class _SlowRouter(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            req_started.set()
            release_server.wait(timeout=10.0)
            try:
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"{}")
            except OSError:
                pass

        def log_message(self, format: str, *args: Any) -> None:
            return

    class _GatewayHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            telemetry_posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    router_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SlowRouter)
    gw_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _GatewayHandler)
    threading.Thread(target=router_srv.serve_forever, daemon=True).start()
    threading.Thread(target=gw_srv.serve_forever, daemon=True).start()
    try:
        env = _hermetic_shim_env(tmp_path)
        env.pop("MYPAI_TELEMETRY_DISABLE", None)
        env["LOCAL_ROUTER_BASE_URL"] = f"http://127.0.0.1:{router_srv.server_address[1]}/v1"
        env["PRINCIPAL_GATEWAY_URL"] = f"http://127.0.0.1:{gw_srv.server_address[1]}"
        env["PRINCIPAL_GATEWAY_TOKEN"] = "tok-cancel"

        proc = subprocess.Popen(
            [sys.executable, str(SHIM_PATH), "-p", "--tools", "none", "wait"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        try:
            assert req_started.wait(timeout=5.0), "direct HTTP request never reached slow router"
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=5.0)
            assert proc.returncode != 0
        finally:
            release_server.set()
            if proc.poll() is None:
                proc.kill()
                proc.wait()

        cancelled_rows = [p for p in telemetry_posts if p.get("status") == "cancelled"]
        assert len(cancelled_rows) == 1
        assert cancelled_rows[0]["runner"] == "claude-shim"
        assert "signal" in (cancelled_rows[0]["error_summary"] or "").lower()
    finally:
        router_srv.shutdown()
        router_srv.server_close()
        gw_srv.shutdown()
        gw_srv.server_close()

    # 2. In-process KeyboardInterrupt inside main() still invokes telemetry.finish(status="cancelled")
    finish_calls: list[dict[str, Any]] = []
    orig_finish = shim.TurnTelemetry.finish

    def _spy_finish(self: Any, **kwargs: Any) -> dict[str, Any]:
        finish_calls.append(dict(kwargs))
        return orig_finish(self, **kwargs)

    def _raise_kb_interrupt(**_kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(shim.TurnTelemetry, "finish", _spy_finish)
    monkeypatch.setattr(shim, "run_direct_router", _raise_kb_interrupt)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    with pytest.raises(KeyboardInterrupt):
        shim.main(["-p", "--tools", "none", "interrupt me"])
    assert len(finish_calls) == 1
    assert finish_calls[0]["status"] == "cancelled"


def test_phase20_caller_type_leak_prevention_hook_source_parent_headers_and_hook_model(
    tmp_path: Path,
) -> None:
    import http.server
    import threading
    from typing import Any

    from mypai.cli.telemetry import resolve_caller_type, resolve_telemetry_source

    # 1. Never inherit MYPAI_CALLER_TYPE=interactive-gui into headless claude-shim
    assert (
        resolve_caller_type(
            environ={"MYPAI_CALLER_TYPE": "interactive-gui"},
            allow_gui=False,
            stdin_is_tty=False,
        )
        == "headless-harness"
    )
    assert (
        resolve_caller_type(
            environ={
                "MYPAI_CALLER_TYPE": "interactive-gui",
                "LIFEOS_HOOK_NAME": "PromptProcessing.hook.ts",
            },
            allow_gui=False,
            stdin_is_tty=True,
        )
        == "hook"
    )
    assert (
        resolve_caller_type(
            environ={"MYPAI_CALLER_TYPE": "interactive-gui", "DAG_RUN_ID": "run-7"},
            allow_gui=False,
            stdin_is_tty=True,
        )
        == "workflow"
    )
    assert (
        resolve_caller_type(
            environ={"MYPAI_CALLER_TYPE": "interactive-gui"},
            allow_gui=False,
            stdin_is_tty=True,
        )
        == "interactive-terminal"
    )

    # 2. Hook source normalizes to hook:<HookName>
    assert (
        resolve_telemetry_source(
            None,
            runner="claude-shim",
            environ={
                "LIFEOS_HOOK_NAME": "PromptProcessing.hook.ts",
                "MYPAI_CALLER_SOURCE": "999/omp",
            },
        )
        == "hook:PromptProcessing"
    )

    # 3. child_environment scrubs stale MYPAI_CALLER_TYPE
    scrubbed = shim.child_environment(
        "sid-scrub",
        {"PATH": "/usr/bin", "MYPAI_CALLER_TYPE": "interactive-gui"},
        call_id="CL-parent-99",
    )
    assert "MYPAI_CALLER_TYPE" not in scrubbed
    assert scrubbed["MYPAI_PARENT_CALL_ID"] == "CL-parent-99"

    # 4. LIFEOS_HOOK_MODEL routes fail-local and rejects cloud prefixes fail-closed
    assert shim.resolve_hook_model_override({"LIFEOS_HOOK_MODEL": "tiny"}) == "llama.cpp/tiny"
    assert (
        shim.resolve_hook_model_override({"LIFEOS_HOOK_MODEL": "llama.cpp/tiny"})
        == "llama.cpp/tiny"
    )
    assert shim.resolve_hook_model_override({"LIFEOS_HOOK_MODEL": "openai/gpt-5"}) is None
    assert shim.resolve_hook_model_override({"LIFEOS_HOOK_MODEL": "google/gemini-pro"}) is None

    # 5. End-to-end direct router call sends BOTH X-MyPAI-Call-Id and X-MyPAI-Parent-Call-Id,
    #    records caller_type=hook + source=hook:PromptProcessing, and uses tiny model with effort=off
    router_headers: list[dict[str, str]] = []
    router_bodies: list[dict[str, Any]] = []
    telemetry_posts: list[dict[str, Any]] = []

    class _Router(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            router_headers.append({k.lower(): v for k, v in self.headers.items()})
            router_bodies.append(json.loads(self.rfile.read(length).decode("utf-8")))
            resp = json.dumps(
                {
                    "model": "tiny",
                    "choices": [
                        {"message": {"role": "assistant", "content": "OK"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 2},
                }
            ).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return

    class _Gw(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            telemetry_posts.append(json.loads(self.rfile.read(length).decode("utf-8")))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, format: str, *args: Any) -> None:
            return

    r_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Router)
    g_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Gw)
    threading.Thread(target=r_srv.serve_forever, daemon=True).start()
    threading.Thread(target=g_srv.serve_forever, daemon=True).start()
    try:
        env = _hermetic_shim_env(tmp_path)
        env.pop("MYPAI_TELEMETRY_DISABLE", None)
        env["LOCAL_ROUTER_BASE_URL"] = f"http://127.0.0.1:{r_srv.server_address[1]}/v1"
        env["PRINCIPAL_GATEWAY_URL"] = f"http://127.0.0.1:{g_srv.server_address[1]}"
        env["PRINCIPAL_GATEWAY_TOKEN"] = "tok-hook"
        env["MYPAI_CALLER_TYPE"] = "interactive-gui"  # leaked GUI env must NOT leak
        env["LIFEOS_HOOK_NAME"] = "PromptProcessing.hook.ts"
        env["LIFEOS_HOOK_MODEL"] = "tiny"
        env["MYPAI_PARENT_CALL_ID"] = "CL-parent-rpc-turn"

        res = subprocess.run(
            [sys.executable, str(SHIM_PATH), "-p", "--tools", "none", "Name this prompt"],
            input="",
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0, res.stderr
        assert router_headers[0]["x-mypai-call-id"].startswith("CL-")
        assert router_headers[0]["x-mypai-parent-call-id"] == "CL-parent-rpc-turn"
        assert router_bodies[0]["model"] == "tiny"
        assert router_bodies[0]["reasoning_budget"] == 0

        done = [p for p in telemetry_posts if p.get("status") == "done"]
        assert len(done) == 1
        assert done[0]["caller_type"] == "hook"
        assert done[0]["source"] == "hook:PromptProcessing"
        assert done[0]["parent_call_id"] == "CL-parent-rpc-turn"
        assert done[0]["model"] == "llama.cpp/tiny"
    finally:
        r_srv.shutdown()
        r_srv.server_close()
        g_srv.shutdown()
        g_srv.server_close()
