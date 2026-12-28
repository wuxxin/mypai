"""Unit tests for `omp_call` system prompt loading, LifeOS StartupContext, and local persona isolation."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from mypai.cli.omp_call import (
    LOCAL_PERSONA_ENV,
    OmpCallOptions,
    _collect_system_prompt,
    _strip_yaml_frontmatter,
    main,
    parse_args,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


class _ExecIntercepted(BaseException):
    pass


def _write_rel(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_strip_yaml_frontmatter_handles_lf_crlf_empty_and_preserves_body_rules() -> None:
    assert _strip_yaml_frontmatter("---\nlast_reviewed: 2026-12-21\n---\n# Title\nBody\n") == (
        "# Title\nBody"
    )
    assert _strip_yaml_frontmatter("---\r\nfoo: bar\r\n---\r\nBody\r\n") == "Body"
    assert _strip_yaml_frontmatter("---\n---\nAfter empty\n") == "After empty"
    assert _strip_yaml_frontmatter("---\nonly: frontmatter\n---") == ""
    assert _strip_yaml_frontmatter("# No Frontmatter\n---\nHorizontal rule\n") == (
        "# No Frontmatter\n---\nHorizontal rule"
    )


def test_collect_system_prompt_loads_v10_startup_files_in_order_with_frontmatter_stripped(
    tmp_path: Path,
) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    _write_rel(
        lifeos_dir,
        "CONSTITUTION.md",
        "---\nversion: 10.0.311.1\nlast_reviewed: 2026-12-21\n---\n# Constitution\nRule 1\n---\nRule 2\n",
    )
    _write_rel(
        lifeos_dir,
        "USER/PRINCIPAL/PRINCIPAL_IDENTITY.md",
        "---\nkind: principal\n---\nPrincipal details\n",
    )
    _write_rel(
        lifeos_dir,
        "USER/DIGITAL_ASSISTANT/DA_IDENTITY.md",
        "DA details without frontmatter\n",
    )
    _write_rel(
        lifeos_dir,
        "USER/CONFIG/PREFERENCES.md",
        "---\nscope: user\n---\n## Routing\nPrefer local\n",
    )
    append_sys = _write_rel(
        tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "## Harness Operating Contract\n"
    )
    extra_file = _write_rel(tmp_path, "extra.md", "Extra file prompt\n")

    opts = OmpCallOptions(
        llm_mode="local",
        lifeos=True,
        append_prompt_files=[str(extra_file)],
        append_prompt_texts=["Inline tail"],
    )
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    prompt = _collect_system_prompt(opts, env)
    expected = "\n\n".join(
        [
            "<!-- LIFEOS/CONSTITUTION.md -->\n# Constitution\nRule 1\n---\nRule 2",
            "<!-- LIFEOS/USER/PRINCIPAL/PRINCIPAL_IDENTITY.md -->\nPrincipal details",
            "<!-- LIFEOS/USER/DIGITAL_ASSISTANT/DA_IDENTITY.md -->\nDA details without frontmatter",
            "<!-- LIFEOS/USER/CONFIG/PREFERENCES.md -->\n## Routing\nPrefer local",
            "## Harness Operating Contract",
            "Extra file prompt",
            "Inline tail",
        ]
    )
    assert prompt == expected
    assert "last_reviewed:" not in prompt
    assert "kind: principal" not in prompt
    assert "scope: user" not in prompt


def test_collect_system_prompt_skips_absent_optional_identity_files(tmp_path: Path) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    _write_rel(lifeos_dir, "CONSTITUTION.md", "Constitution body\n")
    _write_rel(lifeos_dir, "USER/CONFIG/PREFERENCES.md", "Preferences body\n")
    append_sys = _write_rel(tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "Harness contract\n")

    opts = OmpCallOptions(llm_mode="local", lifeos=True)
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    prompt = _collect_system_prompt(opts, env)
    assert prompt == "\n\n".join(
        [
            "<!-- LIFEOS/CONSTITUTION.md -->\nConstitution body",
            "<!-- LIFEOS/USER/CONFIG/PREFERENCES.md -->\nPreferences body",
            "Harness contract",
        ]
    )


def test_collect_system_prompt_fails_closed_without_constitution_even_if_v8_prompt_exists(
    tmp_path: Path,
) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    # Legacy v8 file must never be silently read as a fallback.
    _write_rel(lifeos_dir, "LIFEOS_SYSTEM_PROMPT.md", "LEGACY V8 PROMPT\n")
    _write_rel(lifeos_dir, "USER/CONFIG/PREFERENCES.md", "Preferences body\n")
    append_sys = _write_rel(tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "Harness contract\n")

    opts = OmpCallOptions(llm_mode="local", lifeos=True)
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    with pytest.raises(FileNotFoundError, match="CONSTITUTION.md"):
        _collect_system_prompt(opts, env)


def test_collect_system_prompt_fails_closed_when_preferences_or_append_missing(
    tmp_path: Path,
) -> None:
    lifeos_dir = tmp_path / "LIFEOS"
    _write_rel(lifeos_dir, "CONSTITUTION.md", "Constitution body\n")
    append_sys = _write_rel(tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "Harness contract\n")

    opts = OmpCallOptions(llm_mode="local", lifeos=True)
    env = {
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_sys),
    }

    with pytest.raises(FileNotFoundError, match="PREFERENCES.md"):
        _collect_system_prompt(opts, env)

    _write_rel(lifeos_dir, "USER/CONFIG/PREFERENCES.md", "Preferences body\n")
    env["LIFEOS_OMP_APPEND_SYSTEM"] = str(tmp_path / "missing-append.md")
    with pytest.raises(FileNotFoundError, match="missing-append.md"):
        _collect_system_prompt(opts, env)


def test_collect_system_prompt_no_lifeos_prompt_and_help_text(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    opts = OmpCallOptions(
        llm_mode="local",
        lifeos=True,
        no_lifeos_prompt=True,
        append_prompt_texts=["Controller override"],
    )
    prompt = _collect_system_prompt(opts, {"LIFEOS_DIR": str(tmp_path / "nonexistent")})
    assert prompt == "Controller override"

    assert main(["--help"]) == 0
    help_out = capsys.readouterr().out
    assert "CONSTITUTION.md" in help_out
    assert "LIFEOS_SYSTEM_PROMPT.md" not in help_out
    assert "--no-local-persona" in help_out


def _make_fake_omp_env(tmp_path: Path) -> tuple[Path, Path, Path]:
    home = tmp_path / "home"
    agent_dir = home / ".omp" / "agent"
    agent_dir.mkdir(parents=True, exist_ok=True)
    (agent_dir / "config.yml").write_text("memory:\n  backend: sqlite\n", encoding="utf-8")
    (agent_dir / "lifeos-config.yml").write_text("memory:\n  backend: off\n", encoding="utf-8")
    (agent_dir / "COMMUNICATION_STYLE.md").write_text(
        "## Communication Style\n\nDirect and grounded.\n", encoding="utf-8"
    )
    (agent_dir / "APPEND_SYSTEM.md").write_text(
        "# Orchestrator\n\n@~/.omp/agent/COMMUNICATION_STYLE.md\n\n## Coordination Rules\n",
        encoding="utf-8",
    )
    fake_omp = tmp_path / "fake-omp"
    fake_omp.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_omp.chmod(0o755)
    return home, agent_dir, fake_omp


def test_parse_args_supports_no_local_persona_flag() -> None:
    opts = parse_args(["--local", "--no-local-persona"])
    assert opts.llm_mode == "local"
    assert opts.no_local_persona is True

    default_opts = parse_args(["--local"])
    assert default_opts.no_local_persona is False


def test_collect_system_prompt_local_composes_append_system_and_persona_when_present(
    tmp_path: Path,
) -> None:
    home, agent_dir, _ = _make_fake_omp_env(tmp_path)
    persona = agent_dir / "PERSONA.local.md"
    persona.write_text(
        "---\nignored: true\n---\n<!-- Generated by ProjectPersona.ts -->\n\n## Vibe\n\nCalm and direct.\n",
        encoding="utf-8",
    )

    # 1. Default ~/.omp/agent/PERSONA.local.md discovery via HOME
    opts = OmpCallOptions(llm_mode="local")
    prompt = _collect_system_prompt(opts, {"HOME": str(home)})
    assert prompt == "\n\n".join(
        [
            "# Orchestrator\n\n@~/.omp/agent/COMMUNICATION_STYLE.md\n\n## Coordination Rules",
            "<!-- MYPAI/PERSONA.local.md -->\n<!-- Generated by ProjectPersona.ts -->\n\n## Vibe\n\nCalm and direct.",
        ]
    )
    assert "ignored: true" not in prompt

    # 2. Explicit MYPAI_OMP_LOCAL_PERSONA override
    alt_persona = tmp_path / "custom-persona.md"
    alt_persona.write_text("## Writing Style\n\nShort sentences.\n", encoding="utf-8")
    prompt_override = _collect_system_prompt(
        opts, {"HOME": str(home), LOCAL_PERSONA_ENV: str(alt_persona)}
    )
    assert "@~/.omp/agent/COMMUNICATION_STYLE.md" in prompt_override
    assert (
        "<!-- MYPAI/PERSONA.local.md -->\n## Writing Style\n\nShort sentences." in prompt_override
    )


def test_collect_system_prompt_local_noop_when_persona_absent_empty_or_opted_out(
    tmp_path: Path,
) -> None:
    home, agent_dir, _ = _make_fake_omp_env(tmp_path)
    persona = agent_dir / "PERSONA.local.md"

    # Absent PERSONA.local.md: returns empty and never synthesizes the file
    assert _collect_system_prompt(OmpCallOptions(llm_mode="local"), {"HOME": str(home)}) == ""
    assert not persona.exists()

    # Whitespace-only PERSONA.local.md: treated as absent
    persona.write_text("   \n\t\n", encoding="utf-8")
    assert _collect_system_prompt(OmpCallOptions(llm_mode="local"), {"HOME": str(home)}) == ""

    # Non-empty PERSONA.local.md with --no-local-persona: skipped
    persona.write_text("## Vibe\n\nLocal only.\n", encoding="utf-8")
    assert (
        _collect_system_prompt(
            OmpCallOptions(llm_mode="local", no_local_persona=True),
            {"HOME": str(home), LOCAL_PERSONA_ENV: str(persona)},
        )
        == ""
    )


def test_collect_system_prompt_hard_isolates_persona_from_cloud_ephemeral_workflow_and_lifeos(
    tmp_path: Path,
) -> None:
    home, agent_dir, _ = _make_fake_omp_env(tmp_path)
    persona = agent_dir / "PERSONA.local.md"
    persona.write_text("## Vibe\n\nPRIVATE_LOCAL_PERSONA_MARKER\n", encoding="utf-8")
    lifeos_dir = tmp_path / "LIFEOS"
    _write_rel(lifeos_dir, "CONSTITUTION.md", "Constitution body\n")
    _write_rel(lifeos_dir, "USER/CONFIG/PREFERENCES.md", "Preferences body\n")
    append_lifeos = _write_rel(tmp_path, "LIFEOS_OMP_APPEND_SYSTEM.md", "LifeOS harness\n")

    env = {
        "HOME": str(home),
        LOCAL_PERSONA_ENV: str(persona),
        "LIFEOS_DIR": str(lifeos_dir),
        "LIFEOS_OMP_APPEND_SYSTEM": str(append_lifeos),
    }

    # --cloud must NEVER read PERSONA.local.md
    assert _collect_system_prompt(OmpCallOptions(llm_mode="cloud"), env) == ""

    # --local --ephemeral must NEVER read PERSONA.local.md
    assert _collect_system_prompt(OmpCallOptions(llm_mode="local", ephemeral=True), env) == ""

    # --local --workflow must NEVER read PERSONA.local.md
    assert (
        _collect_system_prompt(OmpCallOptions(llm_mode="local", workflow=True, ephemeral=True), env)
        == ""
    )

    # --local --lifeos (both with and without --no-lifeos-prompt) must NEVER read PERSONA.local.md
    lifeos_prompt = _collect_system_prompt(OmpCallOptions(llm_mode="local", lifeos=True), env)
    assert "PRIVATE_LOCAL_PERSONA_MARKER" not in lifeos_prompt
    assert "MYPAI/PERSONA.local.md" not in lifeos_prompt
    assert "Constitution body" in lifeos_prompt

    assert (
        _collect_system_prompt(
            OmpCallOptions(llm_mode="local", lifeos=True, no_lifeos_prompt=True), env
        )
        == ""
    )


def test_main_delivers_local_persona_via_memfd_and_isolates_cloud_and_ephemeral(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, agent_dir, fake_omp = _make_fake_omp_env(tmp_path)
    persona = agent_dir / "PERSONA.local.md"
    persona.write_text("## Vibe\n\nLocal peer voice.\n", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))
    monkeypatch.setenv(LOCAL_PERSONA_ENV, str(persona))
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)

    captured_cmd: list[str] = []

    def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
        captured_cmd.clear()
        captured_cmd.extend(args)
        raise _ExecIntercepted

    monkeypatch.setattr(os, "execvpe", _fake_execvpe)

    # 1. --local with PERSONA.local.md passes --append-system-prompt /proc/self/fd/<fd>
    with pytest.raises(_ExecIntercepted):
        main(["--local"])
    assert "--append-system-prompt" in captured_cmd
    fd_arg = captured_cmd[captured_cmd.index("--append-system-prompt") + 1]
    assert fd_arg.startswith("/proc/self/fd/")
    fd_num = int(fd_arg.rsplit("/", 1)[1])
    try:
        memfd_content = Path(fd_arg).read_text(encoding="utf-8")
    finally:
        os.close(fd_num)
    assert "@~/.omp/agent/COMMUNICATION_STYLE.md" in memfd_content
    assert "<!-- MYPAI/PERSONA.local.md -->\n## Vibe\n\nLocal peer voice." in memfd_content

    # 2. --local --no-local-persona omits --append-system-prompt (auto-discovers APPEND_SYSTEM.md)
    with pytest.raises(_ExecIntercepted):
        main(["--local", "--no-local-persona"])
    assert "--append-system-prompt" not in captured_cmd

    # 3. --cloud omits --append-system-prompt even when PERSONA.local.md and env override exist
    with pytest.raises(_ExecIntercepted):
        main(["--cloud"])
    assert "--append-system-prompt" not in captured_cmd

    # 4. --local without PERSONA.local.md omits --append-system-prompt and never creates the file
    persona.unlink()
    monkeypatch.delenv(LOCAL_PERSONA_ENV, raising=False)
    with pytest.raises(_ExecIntercepted):
        main(["--local"])
    assert "--append-system-prompt" not in captured_cmd
    assert not persona.exists()

    # 5. --local --workflow never reads PERSONA.local.md
    persona.write_text("## Vibe\n\nMUST_NOT_APPEAR_IN_WORKFLOW\n", encoding="utf-8")
    monkeypatch.setenv(LOCAL_PERSONA_ENV, str(persona))
    workflow_cmds: list[list[str]] = []

    def _fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        workflow_cmds.append(list(cmd))
        payload = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "llama.cpp",
                    "model": "qwen3.8-flash-next",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input": 5, "cacheRead": 0, "cacheWrite": 0, "output": 2},
                    "stopReason": "stop",
                },
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload + "\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    rc = main(["--local", "--workflow", "Ping"])
    assert rc == 0
    assert "--append-system-prompt" not in workflow_cmds[-1]


def test_repo_communication_style_and_orchestrator_at_import_contract() -> None:
    style_path = REPO_ROOT / "omp" / "agent" / "COMMUNICATION_STYLE.md"
    orchestrator_path = REPO_ROOT / "omp" / "agent" / "agents" / "orchestrator.md"
    append_link = REPO_ROOT / "omp" / "agent" / "APPEND_SYSTEM.md"

    assert style_path.is_file()
    style_text = style_path.read_text(encoding="utf-8")
    assert "## Communication Style" in style_text
    assert "agent-private" not in style_text
    assert "/home/" not in style_text

    orchestrator_text = orchestrator_path.read_text(encoding="utf-8")
    assert "\n@~/.omp/agent/COMMUNICATION_STYLE.md\n" in orchestrator_text

    assert append_link.is_symlink()
    assert os.readlink(append_link) == "agents/orchestrator.md"


def test_ephemeral_disables_bridge_for_non_lifeos_and_preserves_lifeos_and_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home, _, fake_omp = _make_fake_omp_env(tmp_path)
    lifeos_cfg = tmp_path / "lifeos-private"
    lifeos_cfg.mkdir()
    (lifeos_cfg / "sentinel").write_text("ok", encoding="utf-8")

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))
    monkeypatch.setenv("LIFEOS_CONFIG_DIR", str(lifeos_cfg))
    monkeypatch.setenv("LIFEOS_CWD", str(lifeos_cfg))
    monkeypatch.delenv("OMP_BRIDGE_DISABLE", raising=False)

    captured_envs: list[dict[str, str]] = []

    def _fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        captured_envs.append(dict(env))
        payload = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "provider": "llama.cpp",
                    "model": "qwen3.8-flash-next",
                    "content": [{"type": "text", "text": "ok"}],
                    "usage": {"input": 5, "cacheRead": 0, "cacheWrite": 0, "output": 2},
                    "stopReason": "stop",
                },
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload + "\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    # 1. Non-LifeOS --ephemeral sets OMP_BRIDGE_DISABLE=1
    assert main(["--local", "--ephemeral", "-p", "hi"]) == 0
    assert captured_envs[-1].get("OMP_BRIDGE_DISABLE") == "1"

    # 2. Non-LifeOS --workflow (implies --ephemeral) sets OMP_BRIDGE_DISABLE=1
    assert main(["--local", "--workflow", "hi"]) == 0
    assert captured_envs[-1].get("OMP_BRIDGE_DISABLE") == "1"

    # 3. Caller explicit OMP_BRIDGE_DISABLE=0 is preserved via setdefault
    monkeypatch.setenv("OMP_BRIDGE_DISABLE", "0")
    assert main(["--local", "--ephemeral", "-p", "hi"]) == 0
    assert captured_envs[-1].get("OMP_BRIDGE_DISABLE") == "0"
    monkeypatch.delenv("OMP_BRIDGE_DISABLE", raising=False)

    # 4. --lifeos --ephemeral does NOT inject OMP_BRIDGE_DISABLE=1
    assert main(["--local", "--lifeos", "--ephemeral", "--no-lifeos-prompt", "-p", "hi"]) == 0
    assert "OMP_BRIDGE_DISABLE" not in captured_envs[-1]


def test_ephemeral_and_workflow_telemetry_try_finally_cancels_on_interrupt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from typing import Any

    from mypai.cli.telemetry import TurnTelemetry

    home, _, fake_omp = _make_fake_omp_env(tmp_path)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))

    finish_calls: list[dict[str, Any]] = []
    orig_finish = TurnTelemetry.finish

    def _spy_finish(self: TurnTelemetry, **kwargs: Any) -> dict[str, Any]:
        finish_calls.append(dict(kwargs))
        return orig_finish(self, **kwargs)

    def _interrupt_run(*_args: Any, **_kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(TurnTelemetry, "finish", _spy_finish)
    monkeypatch.setattr(subprocess, "run", _interrupt_run)

    # 1. --workflow interrupted -> telemetry.finish(status="cancelled") guaranteed
    with pytest.raises(KeyboardInterrupt):
        main(["--local", "--workflow", "interrupted workflow"])
    assert len(finish_calls) == 1
    assert finish_calls[0]["status"] == "cancelled"

    # 2. --ephemeral interrupted -> telemetry.finish(status="cancelled") guaranteed
    finish_calls.clear()
    with pytest.raises(KeyboardInterrupt):
        main(["--local", "--ephemeral", "-p", "interrupted ephemeral"])
    assert len(finish_calls) == 1
    assert finish_calls[0]["status"] == "cancelled"


def test_telemetry_disable_env_and_conftest_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from typing import Any

    from mypai.cli.telemetry import TELEMETRY_DISABLE_ENV, TurnTelemetry, is_telemetry_disabled

    # conftest autouse fixture sets MYPAI_TELEMETRY_DISABLE=1 for offline pytest runs
    assert os.environ.get(TELEMETRY_DISABLE_ENV) == "1"
    assert is_telemetry_disabled() is True

    posted: list[Any] = []
    disabled_tel = TurnTelemetry(
        runner="omp-call",
        lane="local",
        gateway_token="tok-live",
        post_fn=lambda *a: posted.append(a),
    )
    start_payload = disabled_tel.start()
    finish_payload = disabled_tel.finish(status="done")
    disabled_tel.flush(timeout=0.2)
    assert start_payload["status"] == "running"
    assert finish_payload["status"] == "done"
    assert posted == []

    # Unsetting MYPAI_TELEMETRY_DISABLE re-enables dispatch cleanly
    monkeypatch.delenv(TELEMETRY_DISABLE_ENV, raising=False)
    assert is_telemetry_disabled() is False
    enabled_tel = TurnTelemetry(
        runner="omp-call",
        lane="local",
        gateway_token="tok-live",
        post_fn=lambda *a: posted.append(a),
    )
    enabled_tel.start()
    enabled_tel.finish(status="done")
    enabled_tel.flush(timeout=0.5)
    assert len(posted) == 2


def test_omp_call_probe_healthy_failure_timeout_and_host_reexec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from typing import Any

    from mypai.cli import omp_call

    # 1. Host-side --probe dispatches into sandbox (defaults lane to local even without --local)
    reexec_calls: list[dict[str, Any]] = []

    def _fake_reexec(**kwargs: Any) -> None:
        reexec_calls.append(kwargs)
        raise _ExecIntercepted

    monkeypatch.setattr(omp_call, "is_inside_sandbox", lambda: False)
    monkeypatch.setattr(omp_call, "reexec_in_sandbox", _fake_reexec)
    with pytest.raises(_ExecIntercepted):
        omp_call.main(["--probe"])
    assert reexec_calls == [
        {
            "sandbox_name": "mypai",
            "profile": None,
            "command": "omp-call",
            "argv": ["--probe"],
        }
    ]

    # 2. Inside sandbox: healthy `omp --version` returns exit 0 with concise JSON
    home, _, fake_omp = _make_fake_omp_env(tmp_path)
    monkeypatch.setattr(omp_call, "is_inside_sandbox", lambda: True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))

    seen: list[tuple[list[str], float | None, dict[str, str]]] = []

    def _ok_run(
        cmd: list[str],
        *,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        timeout: float | None = None,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del capture_output, text, check
        seen.append((list(cmd), timeout, dict(env)))
        return subprocess.CompletedProcess(
            args=cmd, returncode=0, stdout="omp 19.8.15\n", stderr=""
        )

    monkeypatch.setattr(subprocess, "run", _ok_run)
    rc_ok = omp_call.main(["--probe", "--probe-timeout=8"])
    assert rc_ok == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["harness"] == "omp"
    assert payload["lane"] == "local"
    assert payload["version"] == "omp 19.8.15"
    assert seen[-1][0] == [str(fake_omp), "--version"]
    assert seen[-1][1] == 8.0
    assert seen[-1][2]["OMP_EPHEMERAL"] == "1"
    assert seen[-1][2]["OMP_BRIDGE_DISABLE"] == "1"

    # 3. Timeout -> exit 124
    def _timeout_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(cmd=cmd, timeout=5.0)

    monkeypatch.setattr(subprocess, "run", _timeout_run)
    rc_to = omp_call.main(["--probe", "--probe-timeout", "5"])
    assert rc_to == 124
    assert json.loads(capsys.readouterr().out)["ok"] is False

    # 4. Missing config.yml -> exit 1
    (home / ".omp" / "agent" / "config.yml").unlink()
    rc_missing = omp_call.main(["--probe"])
    assert rc_missing == 1
    missing_payload = json.loads(capsys.readouterr().out)
    assert missing_payload["ok"] is False
    assert "config.yml" in missing_payload["error"]


def test_omp_call_parity_flags_json_schema_model_max_tokens_and_call_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import yaml

    home, agent_dir, fake_omp = _make_fake_omp_env(tmp_path)
    (agent_dir / "models.yml").write_text(
        yaml.safe_dump(
            {
                "providers": {
                    "llama.cpp": {
                        "models": [
                            {"id": "chat", "name": "chat"},
                            {"id": "tts", "name": "tts", "kind": "tts"},
                        ]
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("SANDBOX_NAME", "mypai")
    monkeypatch.setenv("PI_OMP_PATH", str(fake_omp))
    monkeypatch.delenv("MYPAI_CALL_ID", raising=False)
    monkeypatch.delenv("MYPAI_PARENT_CALL_ID", raising=False)
    monkeypatch.delenv("MYPAI_MAX_OUTPUT_TOKENS", raising=False)

    # Invalid inline --json-schema fails fast with exit 2
    assert main(["--local", "--json-schema", "{bad-json", "-p", "hi"]) == 2
    capsys.readouterr()

    # Invalid --max-tokens fails fast with exit 2
    assert main(["--local", "--max-tokens", "0", "-p", "hi"]) == 2
    capsys.readouterr()

    captured_cmd: list[str] = []
    captured_env: dict[str, str] = {}
    captured_models: dict[str, object] = {}

    def _fake_run(
        cmd: list[str],
        *,
        input: str | None = None,
        env: dict[str, str],
        capture_output: bool = False,
        text: bool = False,
        check: bool = False,
    ) -> subprocess.CompletedProcess[str]:
        del input, capture_output, text, check
        captured_cmd.clear()
        captured_cmd.extend(cmd)
        captured_env.clear()
        captured_env.update(env)
        models_file = Path(env["PI_CODING_AGENT_DIR"]) / "models.yml"
        captured_models.clear()
        captured_models.update(yaml.safe_load(models_file.read_text(encoding="utf-8")))
        payload = json.dumps(
            {
                "type": "message_end",
                "message": {
                    "role": "assistant",
                    "model": "llama.cpp/chat",
                    "content": [{"type": "text", "text": '{"ok":true}'}],
                    "usage": {"input": 10, "cacheRead": 0, "output": 4},
                },
            }
        )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=payload + "\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    schema = '{"type":"object","properties":{"ok":{"type":"boolean"}}}'
    rc = main(
        [
            "--local",
            "--workflow",
            "--model",
            "llama.cpp/chat",
            "--json-schema",
            schema,
            "--max-tokens",
            "4096",
            "Respond with JSON",
        ]
    )
    assert rc == 0
    assert capsys.readouterr().out.strip() == '{"ok":true}'
    assert captured_cmd[captured_cmd.index("--model") + 1] == "llama.cpp/chat"
    assert captured_cmd[captured_cmd.index("--output-schema") + 1] == schema
    assert "--only-mcp=mypai" in captured_cmd
    assert "--only-mcp=local-tools" not in captured_cmd
    assert captured_env["OMP_EPHEMERAL"] == "1"
    assert captured_env["AGY_EPHEMERAL"] == "1"
    assert captured_env["MYPAI_MAX_OUTPUT_TOKENS"] == "4096"
    assert captured_env["MYPAI_CALL_ID"].startswith("CL-")
    assert captured_env["MYPAI_PARENT_CALL_ID"] == captured_env["MYPAI_CALL_ID"]

    providers = captured_models["providers"]
    assert isinstance(providers, dict)
    models = providers["llama.cpp"]["models"]
    assert models[0]["maxTokens"] == 4096
    assert "maxTokens" not in models[1]

    # When --max-tokens is omitted, models lacking maxTokens still receive an explicit budget (Bug #4)
    rc2 = main(["--local", "--workflow", "No explicit budget"])
    assert rc2 == 0
    capsys.readouterr()
    providers2 = captured_models["providers"]
    assert isinstance(providers2, dict)
    assert providers2["llama.cpp"]["models"][0]["maxTokens"] == 8192

    # Non-ephemeral exec also propagates CL- MYPAI_CALL_ID and MYPAI_PARENT_CALL_ID
    exec_env: dict[str, str] = {}

    def _fake_execvpe(file: str, args: list[str], env: dict[str, str]) -> None:
        del file, args
        exec_env.update(env)
        raise _ExecIntercepted

    monkeypatch.setattr(os, "execvpe", _fake_execvpe)
    with pytest.raises(_ExecIntercepted):
        main(["--local", "--rpc"])
    assert exec_env["MYPAI_CALL_ID"].startswith("CL-")
    assert exec_env["MYPAI_PARENT_CALL_ID"] == exec_env["MYPAI_CALL_ID"]


def test_omp_agent_configs_enforce_v19_8_15_steering_target_and_compaction_hygiene() -> None:
    import yaml

    for name in ("config.yml", "lifeos-config.yml", "principal-chat.yml"):
        cfg = yaml.safe_load((REPO_ROOT / "omp" / "agent" / name).read_text(encoding="utf-8"))
        assert cfg["steeringTarget"] == "steer", f"{name} must pin steeringTarget: steer"
    lifeos_cfg = yaml.safe_load(
        (REPO_ROOT / "omp" / "agent" / "lifeos-config.yml").read_text(encoding="utf-8")
    )
    assert lifeos_cfg["compaction"]["thresholdPercent"] == 70
    assert lifeos_cfg["compaction"]["summaryMaxTokens"] == 4096
    chat_cfg = yaml.safe_load(
        (REPO_ROOT / "omp" / "agent" / "principal-chat.yml").read_text(encoding="utf-8")
    )
    assert chat_cfg["advisor"]["enabled"] is False
    assert chat_cfg["compaction"]["summaryMaxTokens"] == 4096
