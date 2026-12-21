"""Offline unit & regression tests for Phase 6 M1 unified CLIs (`omp-call`, `agy-call`) and fail-closed deployment."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from mypai.cli import agy_call, common, omp_call
from mypai.gateway.chat_memory import load_prompt_asset as _load_prompt_asset
from mypai.gateway.config import NamedSessionConfig, load_gateway_file, resolve_config_file

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


class _ReexecIntercepted(BaseException):
    """Sentinel raised by monkeypatched reexec_in_sandbox to halt execution cleanly."""


class _ExecIntercepted(BaseException):
    """Sentinel raised by monkeypatched os.execvpe to halt execution cleanly."""


@pytest.fixture(autouse=True)
def _clean_mypai_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate tests from ambient sandbox, caller, routing, and config env vars."""
    for var in (
        "SANDBOX_NAME",
        "SANDBOX",
        "MYPAI_CALLER_SOURCE",
        "MYPAI_CALLER_TYPE",
        "MYPAI_CALLER_LLM",
        "MYPAI_PRINCIPAL_ROUTING",
        "OMP_VOICE",
        "OMP_EPHEMERAL",
        "AGY_EPHEMERAL",
        "LIFEOS_NOTIFICATION_CHANNEL",
        "MYPAI_PROMPTS_DIR",
        "MYPAI_GATEWAY_CONFIG_FILE",
        "LAUNCHER_INSTALL_SOURCE",
        "LIFEOS_DIR",
        "LIFEOS_CWD",
        "LIFEOS_CONFIG_DIR",
        "LIFEOS_OMP_CONFIG",
        "LIFEOS_OMP_APPEND_SYSTEM",
        "PI_OMP_PATH",
        "PI_AGY_PATH",
        "PEERS_ROLE",
    ):
        monkeypatch.delenv(var, raising=False)


def _make_fake_bin(tmp_path: Path, name: str) -> Path:
    bin_path = tmp_path / "fake-bin" / name
    bin_path.parent.mkdir(parents=True, exist_ok=True)
    bin_path.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    bin_path.chmod(0o755)
    return bin_path


def _setup_fake_omp_home(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    agent_dir = home / ".omp" / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "config.yml").write_text("memory:\n  backend: sqlite\n", encoding="utf-8")
    return home


# 1. omp-call argument validation & security


def test_omp_call_missing_mode_exits_2(capsys: pytest.CaptureFixture[str]) -> None:
    """Missing --local or --cloud must fail argument validation with exit code 2."""
    rc = omp_call.main([])
    assert rc == 2
    assert "Must specify either --local or --cloud" in capsys.readouterr().err


def test_omp_call_local_and_cloud_mutually_exclusive_exits_2(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--local and --cloud together must be rejected with exit code 2."""
    rc = omp_call.main(["--local", "--cloud"])
    assert rc == 2
    assert "mutually exclusive" in capsys.readouterr().err


@pytest.mark.parametrize("inside_sandbox", [False, True])
@pytest.mark.parametrize(
    "argv",
    [
        ["--cloud", "--lifeos"],
        ["--lifeos", "--cloud"],
    ],
)
def test_omp_call_cloud_lifeos_hard_rejected(
    inside_sandbox: bool,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """--cloud --lifeos must be hard-rejected with exit code 2 both on host and inside sandbox."""
    reexec_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(omp_call, "is_inside_sandbox", lambda: inside_sandbox)
    monkeypatch.setattr(
        omp_call,
        "reexec_in_sandbox",
        lambda **kwargs: reexec_calls.append(kwargs),
    )

    rc = omp_call.main(argv)
    assert rc == 2
    assert reexec_calls == []
    assert "--cloud and --lifeos are mutually exclusive" in capsys.readouterr().err


# 2. Host-side sandbox dispatch


@pytest.mark.parametrize(
    ("argv", "expected_profile"),
    [
        (["--local", "--lifeos", "-p", "hello"], "local-lifeos"),
        (["--local", "-p", "hello"], None),
        (["--cloud", "-p", "hello"], None),
    ],
)
def test_omp_call_host_dispatch_profiles(
    argv: list[str],
    expected_profile: str | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-side omp-call selects local-lifeos for --lifeos and None otherwise."""
    recorded: list[dict[str, Any]] = []

    def _fake_reexec(**kwargs: Any) -> None:
        recorded.append(kwargs)
        raise _ReexecIntercepted

    monkeypatch.setattr(omp_call, "is_inside_sandbox", lambda: False)
    monkeypatch.setattr(omp_call, "reexec_in_sandbox", _fake_reexec)

    with pytest.raises(_ReexecIntercepted):
        omp_call.main(argv)

    assert len(recorded) == 1
    assert recorded[0] == {
        "sandbox_name": "mypai",
        "profile": expected_profile,
        "command": "omp-call",
        "argv": argv,
    }


def test_agy_call_host_dispatch_selects_headless_agy_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Host-side agy-call always dispatches into sandbox with profile='headless-agy'."""
    recorded: list[dict[str, Any]] = []

    def _fake_reexec(**kwargs: Any) -> None:
        recorded.append(kwargs)
        raise _ReexecIntercepted

    monkeypatch.setattr(agy_call, "is_inside_sandbox", lambda: False)
    monkeypatch.setattr(agy_call, "reexec_in_sandbox", _fake_reexec)

    argv = ["--ephemeral", "-p", "check"]
    with pytest.raises(_ReexecIntercepted):
        agy_call.main(argv)

    assert len(recorded) == 1
    assert recorded[0] == {
        "sandbox_name": "mypai",
        "profile": "headless-agy",
        "command": "agy-call",
        "argv": argv,
    }


# 3. Inside-sandbox fail-closed checks


def test_omp_call_lifeos_fails_closed_when_lifeos_config_dir_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Inside sandbox, --local --lifeos exits 1 when LIFEOS_CONFIG_DIR does not exist."""
    home = _setup_fake_omp_home(tmp_path)
    missing_dir = tmp_path / "missing-lifeos-private"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("LIFEOS_CONFIG_DIR", str(missing_dir))
    monkeypatch.setenv("LIFEOS_CWD", str(missing_dir))
    monkeypatch.setenv("PI_OMP_PATH", str(_make_fake_bin(tmp_path, "omp")))

    assert common.is_inside_sandbox() is True
    rc = omp_call.main(["--local", "--lifeos"])
    assert rc == 1
    err = capsys.readouterr().err
    assert "not mounted/accessible" in err
    assert str(missing_dir) in err

    # An empty mountpoint stub directory left in the shared sandbox home must also fail closed
    missing_dir.mkdir()
    rc2 = omp_call.main(["--local", "--lifeos"])
    assert rc2 == 1
    assert "not mounted/accessible" in capsys.readouterr().err


def test_omp_call_ephemeral_fails_closed_when_omp_config_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Inside sandbox, --local --ephemeral exits 1 when ~/.omp/agent/config.yml is missing."""
    home = tmp_path / "empty-home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(_make_fake_bin(tmp_path, "omp")))

    run_calls: list[Any] = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: run_calls.append((a, kw)))

    rc = omp_call.main(["--local", "--ephemeral", "-p", "hello"])
    assert rc == 1
    assert run_calls == []
    err = capsys.readouterr().err
    assert "Canonical omp config not found" in err


# 4. MYPAI_CALLER_{SOURCE,TYPE,LLM} auto-export


def test_omp_call_local_workflow_auto_exports_caller_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """omp-call --local --workflow exports workflow caller telemetry, silent/ephemeral vars, and extracts JSON text."""
    home = _setup_fake_omp_home(tmp_path)
    fake_omp = _make_fake_bin(tmp_path, "omp")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))

    captured: dict[str, Any] = {}

    def _fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["input"] = input
        captured["env"] = dict(env)
        captured["capture_output"] = capture_output
        captured["text"] = text
        captured["check"] = check
        payload = (
            '{"type":"message_end","message":{"role":"assistant",'
            '"content":[{"type":"text","text":"workflow result"}]}}\n'
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    rc = omp_call.main(["--local", "--workflow", "Run diagnostic"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "workflow result"
    assert captured["input"] == "Run diagnostic"
    assert "Run diagnostic" not in captured["cmd"]

    env = captured["env"]
    assert env["MYPAI_CALLER_TYPE"] == "workflow"
    assert env["MYPAI_CALLER_LLM"] == "local"
    assert env["MYPAI_CALLER_SOURCE"] == f"{os.getpid()}/omp"
    assert env["OMP_VOICE"] == "0"
    assert env["MYPAI_PRINCIPAL_ROUTING"] == "0"
    assert env["OMP_EPHEMERAL"] == "1"


def test_omp_call_local_quiet_disables_voice_without_disabling_principal_routing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """omp-call --local --quiet sets OMP_VOICE=0 without setting MYPAI_PRINCIPAL_ROUTING=0."""
    home = _setup_fake_omp_home(tmp_path)
    fake_omp = _make_fake_bin(tmp_path, "omp")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))

    exec_call: dict[str, Any] = {}

    def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
        exec_call["file"] = file
        exec_call["args"] = args
        exec_call["env"] = dict(env)
        raise _ExecIntercepted

    monkeypatch.setattr(os, "execvpe", _fake_execvpe)

    with pytest.raises(_ExecIntercepted):
        omp_call.main(["--local", "--quiet", "--rpc"])

    env = exec_call["env"]
    assert env["OMP_VOICE"] == "0"
    assert "MYPAI_PRINCIPAL_ROUTING" not in env
    assert env["MYPAI_CALLER_LLM"] == "local"
    assert env["MYPAI_CALLER_SOURCE"] == f"{os.getpid()}/omp"


def test_omp_call_peers_role_defaults_and_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Interactive omp-call defaults PEERS_ROLE=admin; headless modes do not; --peers-role overrides."""
    home = _setup_fake_omp_home(tmp_path)
    fake_omp = _make_fake_bin(tmp_path, "omp")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))
    monkeypatch.setattr(common.sys.stdin, "isatty", lambda: True)

    exec_calls: list[dict[str, str]] = []
    run_calls: list[dict[str, str]] = []

    def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
        exec_calls.append(dict(env))
        raise _ExecIntercepted

    def _fake_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[str]:
        run_calls.append(dict(env))
        payload = (
            '{"type":"message_end","message":{"role":"assistant",'
            '"content":[{"type":"text","text":"ok"}]}}\n'
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(os, "execvpe", _fake_execvpe)
    monkeypatch.setattr(subprocess, "run", _fake_run)

    # 1. Interactive terminal -> defaults PEERS_ROLE=admin
    with pytest.raises(_ExecIntercepted):
        omp_call.main(["--local"])
    assert exec_calls[-1]["MYPAI_CALLER_TYPE"] == "interactive-terminal"
    assert exec_calls[-1]["PEERS_ROLE"] == "admin"

    # 2. --ephemeral does not force PEERS_ROLE=admin
    assert omp_call.main(["--local", "--ephemeral", "-p", "hi"]) == 0
    assert "PEERS_ROLE" not in run_calls[-1]

    # 3. --workflow does not force PEERS_ROLE=admin
    assert omp_call.main(["--local", "--workflow", "hi"]) == 0
    assert "PEERS_ROLE" not in run_calls[-1]

    # 4. --rpc does not force PEERS_ROLE=admin
    with pytest.raises(_ExecIntercepted):
        omp_call.main(["--local", "--rpc"])
    assert exec_calls[-1]["MYPAI_CALLER_TYPE"] == "headless-harness"
    assert "PEERS_ROLE" not in exec_calls[-1]

    # 5. Explicit --peers-role coordinator overrides default
    with pytest.raises(_ExecIntercepted):
        omp_call.main(["--local", "--peers-role", "coordinator"])
    assert exec_calls[-1]["PEERS_ROLE"] == "coordinator"


def test_agy_call_workflow_auto_exports_caller_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """agy-call --workflow exports cloud workflow caller telemetry, AGY_EPHEMERAL=1, and MYPAI_PRINCIPAL_ROUTING=0."""
    fake_agy = _make_fake_bin(tmp_path, "agy")
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))

    captured: dict[str, Any] = {}

    def _fake_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        captured["cmd"] = cmd
        captured["env"] = dict(env)
        payload = '{"event":"result","result":{"response":"agy done"}}\n'
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    rc = agy_call.main(["--workflow", "Summarize"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "agy done"

    env = captured["env"]
    assert env["MYPAI_CALLER_TYPE"] == "workflow"
    assert env["MYPAI_CALLER_LLM"] == "cloud"
    assert env["MYPAI_CALLER_SOURCE"] == f"{os.getpid()}/agy"
    assert env["AGY_EPHEMERAL"] == "1"
    assert env["MYPAI_PRINCIPAL_ROUTING"] == "0"
    assert env["OMP_VOICE"] == "0"


# 5. Fail-closed prompt & config assets


def test_load_prompt_asset_fails_closed_when_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """_load_prompt_asset raises FileNotFoundError when MYPAI_PROMPTS_DIR lacks the file (zero prose fallbacks)."""
    empty_prompts = tmp_path / "prompts"
    empty_prompts.mkdir()
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(empty_prompts))

    with pytest.raises(FileNotFoundError, match="session-summary.md"):
        _load_prompt_asset("session-summary.md")

    # Empty / whitespace-only prompt files also fail closed.
    (empty_prompts / "session-summary.md").write_text("   \n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        _load_prompt_asset("session-summary.md")


def test_named_session_resolved_preamble_fails_closed_on_missing_file(tmp_path: Path) -> None:
    """NamedSessionConfig.resolved_preamble() raises FileNotFoundError when preamble_file is missing."""
    missing_file = tmp_path / "missing.md"
    cfg = NamedSessionConfig(name="x", preamble_file=missing_file)

    with pytest.raises(FileNotFoundError, match="missing.md"):
        cfg.resolved_preamble()

    empty_file = tmp_path / "empty.md"
    empty_file.write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        NamedSessionConfig(name="x", preamble_file=empty_file).resolved_preamble()


def test_resolve_config_file_never_falls_back_to_repo_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """resolve_config_file() never falls back to LAUNCHER_INSTALL_SOURCE or ~/agent-shared/code/mypai."""
    home = tmp_path / "home"
    home.mkdir()
    fake_repo = tmp_path / "agent-shared" / "code" / "mypai"
    (fake_repo / "config").mkdir(parents=True)
    (fake_repo / "config" / "gateway.yml").write_text("schema_version: 1\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.delenv("MYPAI_GATEWAY_CONFIG_FILE", raising=False)
    monkeypatch.setenv("LAUNCHER_INSTALL_SOURCE", str(fake_repo))

    resolved = resolve_config_file()
    assert resolved == home / ".config" / "mypai" / "gateway.yml"
    assert "LAUNCHER_INSTALL_SOURCE" not in str(resolved)
    assert "agent-shared/code/mypai" not in str(resolved)

    with pytest.raises(FileNotFoundError, match="Gateway config file not found"):
        load_gateway_file(None)


# 6. Zero runtime repo-path lookups regression guard


def test_zero_runtime_repo_path_lookups_in_bin_and_src() -> None:
    """Scan all non-binary files under bin/ and src/mypai/ for forbidden repo-path lookups."""
    forbidden = ("LAUNCHER_INSTALL_SOURCE", "agent-shared/code/mypai")
    # bin/sandbox-ctl is the installer engine itself and exports LAUNCHER_INSTALL_SOURCE to install hooks.
    installer_allow_env = {Path("bin/sandbox-ctl")}
    violations: list[str] = []

    for root_dir in (REPO_ROOT / "bin", REPO_ROOT / "src" / "mypai"):
        assert root_dir.is_dir(), f"Expected directory missing: {root_dir}"
        for path in sorted(root_dir.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            raw = path.read_bytes()
            if b"\x00" in raw:
                continue
            text = raw.decode("utf-8")
            rel = path.relative_to(REPO_ROOT)
            for lineno, line in enumerate(text.splitlines(), start=1):
                for needle in forbidden:
                    if needle == "LAUNCHER_INSTALL_SOURCE" and rel in installer_allow_env:
                        continue
                    if needle in line:
                        violations.append(f"{rel}:{lineno}: contains {needle!r}")

    assert violations == [], "Forbidden runtime repo-path lookups found:\n" + "\n".join(violations)


def test_mypai_yml_helpers_use_local_bin_not_install_source() -> None:
    """mypai.yml helpers: commands must use ${LAUNCHER_BIN_DIR}/ and never $LAUNCHER_INSTALL_SOURCE."""
    raw = yaml.safe_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    helpers = raw.get("helpers")
    assert isinstance(helpers, dict) and helpers, "mypai.yml must define helpers:"

    for name, cfg in helpers.items():
        assert isinstance(cfg, dict), f"helper {name!r} must be a mapping"
        cmd = cfg.get("cmd")
        assert isinstance(cmd, str), f"helper {name!r} must define cmd"
        assert cmd.startswith("${LAUNCHER_BIN_DIR}/"), (
            f"helper {name!r} cmd must start with ${{LAUNCHER_BIN_DIR}}/, got {cmd!r}"
        )
        assert "LAUNCHER_INSTALL_SOURCE" not in cmd


def test_omp_call_workflow_stdin_leading_dash_and_value_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D3-6 & D3-8: omp-call --workflow passes prompt via stdin and preserves space-separated value flags."""
    import io

    home = _setup_fake_omp_home(tmp_path)
    fake_omp = _make_fake_bin(tmp_path, "omp")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))

    recorded: list[dict[str, Any]] = []

    def _fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        recorded.append({"cmd": list(cmd), "input": input})
        payload = (
            '{"type":"message_end","message":{"role":"assistant",'
            '"content":[{"type":"text","text":"ok"}]}}\n'
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    # 1. Space-separated value flags (--model, --thinking) stay in cmd, not in prompt
    rc = omp_call.main(
        ["--local", "--workflow", "--model", "llama.cpp/qwen", "--thinking", "high", "Audit code"]
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert recorded[-1]["input"] == "Audit code"
    cmd = recorded[-1]["cmd"]
    assert cmd[cmd.index("--model") + 1] == "llama.cpp/qwen"
    assert cmd[cmd.index("--thinking") + 1] == "high"
    assert "Audit code" not in cmd

    # 2. Leading-dash prompt via stdin is passed on stdin, never as a CLI flag
    monkeypatch.setattr("sys.stdin", io.StringIO("- bullet one\n- bullet two\n"))
    rc2 = omp_call.main(["--local", "--workflow", "--model", "llama.cpp/qwen"])
    assert rc2 == 0
    assert capsys.readouterr().out.strip() == "ok"
    assert recorded[-1]["input"] == "- bullet one\n- bullet two\n"
    assert "- bullet one\n- bullet two\n" not in recorded[-1]["cmd"]


def test_agy_call_workflow_leading_dash_and_value_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """D3-6: agy-call --workflow preserves value flags and places '--' before workflow prompt."""
    import io

    fake_agy = _make_fake_bin(tmp_path, "agy")
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_AGY_PATH", str(fake_agy))

    recorded: list[list[str]] = []

    def _fake_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        recorded.append(list(cmd))
        payload = '{"event":"result","result":{"response":"agy-ok"}}\n'
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload, stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    # 1. Value flags preserved without leaking into prompt
    rc = agy_call.main(["--workflow", "--model", "gemini-pro", "--effort", "high", "Summarize"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "agy-ok"
    cmd = recorded[-1]
    assert cmd[cmd.index("--model") + 1] == "gemini-pro"
    assert cmd[cmd.index("--effort") + 1] == "high"
    assert cmd[-1] == "-p=Summarize"

    # 2. Leading-dash prompt via stdin is safely separated with '--'
    monkeypatch.setattr("sys.stdin", io.StringIO("- item 1\n- item 2"))
    rc2 = agy_call.main(["--workflow", "--model", "gemini-pro"])
    assert rc2 == 0
    assert capsys.readouterr().out.strip() == "agy-ok"
    assert recorded[-1][-1] == "-p=- item 1\n- item 2"


def test_membank_ctl_exits_nonzero_on_write_failure(tmp_path: Path) -> None:
    """D3-7: bin/membank-ctl logs write failures to stderr and exits non-zero."""
    import http.server
    import threading

    bank_file = tmp_path / "test-bank.json"
    bank_file.write_text(
        '{"bank": {"id": "test-bank", "name": "Test"}, "mental_models": []}',
        encoding="utf-8",
    )

    class _FailWriteHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(404)
            self.end_headers()

        def do_PATCH(self) -> None:
            self.send_response(500)
            self.end_headers()
            self.wfile.write(b"internal error")

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _FailWriteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        proc = subprocess.run(
            [
                str(REPO_ROOT / "bin" / "membank-ctl"),
                "update",
                f"http://127.0.0.1:{port}",
                str(bank_file),
                "--yes",
            ],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert proc.returncode != 0
        assert "Config status error" in proc.stderr
    finally:
        server.shutdown()
        server.server_close()


def test_zero_legacy_principal_source_or_notify_refs_in_callers() -> None:
    """Phase 8 M1: callers consolidate on MYPAI_CALLER_SOURCE, /v1/informs, and principal-inform/workflow-inform."""
    forbidden = (
        "MYPAI_PRINCIPAL_SOURCE",
        "principal-notify",
        "workflow-notify",
        "/v1/notifications",
        "/v1/conversations/start",
    )
    roots = (
        REPO_ROOT / "bin",
        REPO_ROOT / "src" / "mypai" / "mcp",
        REPO_ROOT / "src" / "omp-extensions",
        REPO_ROOT / "gemini",
        REPO_ROOT / "omp" / "agent" / "prompts",
    )
    violations: list[str] = []
    for root_dir in roots:
        for path in sorted(root_dir.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            text = path.read_text(encoding="utf-8")
            for lineno, line in enumerate(text.splitlines(), start=1):
                for needle in forbidden:
                    if needle in line:
                        violations.append(f"{path.relative_to(REPO_ROOT)}:{lineno}: {needle!r}")
    assert violations == [], "Legacy Phase 7 caller refs found:\n" + "\n".join(violations)
