#!/usr/bin/env python3
"""Unit tests for Phase 21 Wave 1A host-brokered Privileged Ephemeral Runner in bin/sandbox-ctl."""

from __future__ import annotations

import base64
import importlib.machinery
import importlib.util
import subprocess
import sys
import urllib.parse
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from tests.unit.test_sandbox_ctl import MockKeePassXCServer

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SANDBOX_CTL_PATH = REPO_ROOT / "bin" / "sandbox-ctl"


def _load_sandbox_ctl() -> ModuleType:
    if "sandbox_ctl" in sys.modules:
        return sys.modules["sandbox_ctl"]
    loader = importlib.machinery.SourceFileLoader("sandbox_ctl", str(SANDBOX_CTL_PATH))
    spec = importlib.util.spec_from_loader("sandbox_ctl", loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["sandbox_ctl"] = mod
    spec.loader.exec_module(mod)
    return mod


sctl = _load_sandbox_ctl()


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    home.mkdir()
    xdg_cfg.mkdir()
    xdg_run.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))
    monkeypatch.delenv("KPXC_CONFIG", raising=False)
    monkeypatch.delenv("KEEPASSXC_BROWSER_SOCKET_PATH", raising=False)
    return {"home": home, "xdg_cfg": xdg_cfg, "xdg_run": xdg_run}


def test_priv_run_resolves_kpxc_in_memory_hides_from_argv_and_scrubs_output(
    isolated_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """KeePassXC secret is resolved strictly in memory, passed via valueless --setenv=KEY, and scrubbed."""
    secret_val = "ghp_SuperSecretToken+Slash/1234567890"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()

    with MockKeePassXCServer(
        entries=[
            {
                "name": "github",
                "login": "mypai",
                "password": secret_val,
                "url": "https://github.com",
                "group": "mypai",
                "uuid": "entry-gh-1",
            }
        ]
    ) as srv:
        assoc_path = isolated_env["xdg_cfg"] / "sandbox-ctl" / "keepassxc-association.json"
        srv.pre_associate(assoc_path)
        monkeypatch.setenv("KEEPASSXC_BROWSER_SOCKET_PATH", srv.socket_path)
        monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)

        captured: dict[str, Any] = {}

        def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            captured["cmd"] = list(cmd)
            captured["env"] = dict(kwargs.get("env") or {})
            captured["timeout"] = kwargs.get("timeout")
            url_enc = urllib.parse.quote(secret_val, safe="")
            b64_enc = base64.b64encode(secret_val.encode("utf-8")).decode("ascii")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=f"pushed with {secret_val} and url={url_enc}\n",
                stderr=f"debug b64={b64_enc}\n",
            )

        monkeypatch.setattr(sctl.subprocess, "run", _fake_run)

        rc = sctl.main(
            [
                "sandbox-ctl",
                "run",
                "--secret",
                "GH_TOKEN=kpxc://mypai/mypai@github.com",
                "--profile",
                "git-push",
                "--mount",
                f"{repo_dir}:{repo_dir}:rw",
                "--timeout",
                "45",
                "--",
                "/usr/bin/git",
                "push",
                "origin",
                "main",
            ]
        )

    assert rc == 0
    cmd = captured["cmd"]
    assert cmd[0] == "systemd-run"
    assert "--user" in cmd
    assert "--expand-environment=no" in cmd
    assert "--wait" in cmd and "--collect" in cmd and "--pipe" in cmd

    unit_flags = [a for a in cmd if a.startswith("--unit=")]
    assert len(unit_flags) == 1
    assert unit_flags[0].startswith("--unit=mypai-priv-")
    assert unit_flags[0].endswith(".service")

    # Valueless --setenv=GH_TOKEN only; plaintext secret MUST NEVER appear anywhere on argv
    assert "--setenv=GH_TOKEN" in cmd
    assert all(secret_val not in arg for arg in cmd)
    assert captured["env"]["GH_TOKEN"] == secret_val
    assert captured["timeout"] == 45.0

    # Strict transient unit hardening properties
    props = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-p"]
    for required in (
        "Type=exec",
        "PrivateTmp=yes",
        "NoNewPrivileges=yes",
        "ProtectSystem=strict",
        "ProtectProc=invisible",
        "CapabilityBoundingSet=",
        "AmbientCapabilities=",
        "RestrictSUIDSGID=yes",
        "PrivateDevices=yes",
        "PrivateIPC=yes",
        "RuntimeMaxSec=45s",
        f"TemporaryFileSystem={isolated_env['home']}",
        f"BindPaths={repo_dir}:{repo_dir}",
        "Environment=SANDBOX_PRIV_PROFILE=git-push",
    ):
        assert required in props, f"Missing required property {required!r} in {props}"

    # Zero secret files written to XDG_RUNTIME_DIR or disk
    assert not list(isolated_env["xdg_run"].rglob("*.env"))

    # Captured stdout/stderr scrubbed of plain, URL-encoded, and base64-encoded secrets
    io_out = capsys.readouterr()
    assert secret_val not in io_out.out
    assert urllib.parse.quote(secret_val, safe="") not in io_out.out
    assert base64.b64encode(secret_val.encode("utf-8")).decode("ascii") not in io_out.err
    assert "[REDACTED]" in io_out.out
    assert "[REDACTED]" in io_out.err


def test_priv_run_timeout_stops_transient_unit_and_scrubs_partial_output(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Timeout stops the transient unit, scrubs partial output, and returns exit code 124."""
    secret_val = "tok_timeout_secret_987654"
    monkeypatch.setenv("TEST_PRIV_SECRET", secret_val)
    monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)

    stopped_units: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if cmd[0] == "systemd-run":
            raise subprocess.TimeoutExpired(
                cmd=cmd,
                timeout=2.0,
                output=f"partial leak {secret_val}\n",
                stderr=f"err leak {secret_val}\n",
            )
        stopped_units.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(sctl.subprocess, "run", _fake_run)

    rc = sctl.main(
        [
            "sandbox-ctl",
            "run",
            "--secret",
            "API_KEY=env://TEST_PRIV_SECRET",
            "--timeout",
            "2",
            "--",
            "/usr/bin/sleep",
            "60",
        ]
    )

    assert rc == 124
    assert len(stopped_units) == 1
    assert stopped_units[0][:3] == ["systemctl", "--user", "stop"]
    assert stopped_units[0][3].startswith("mypai-priv-")
    assert stopped_units[0][3].endswith(".service")

    io_out = capsys.readouterr()
    assert secret_val not in io_out.out
    assert secret_val not in io_out.err
    assert "[REDACTED]" in io_out.out
    assert "timed out" in io_out.err.lower()


def test_priv_run_ssh_auth_and_no_network_and_ro_mount(
    isolated_env: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify --ssh-auth binds only the SSH socket, --no-network isolates net, and :ro mounts RO."""
    ssh_sock = isolated_env["xdg_run"] / "ssh-agent.socket"
    ssh_sock.write_text("", encoding="utf-8")
    data_dir = tmp_path / "readonly-data"
    data_dir.mkdir()

    monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)
    monkeypatch.setattr(sctl, "find_ssh_agent_socket", lambda: str(ssh_sock))

    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_cmds.append(list(cmd))
        return subprocess.CompletedProcess(cmd, 0, stdout="ok\n", stderr="")

    monkeypatch.setattr(sctl.subprocess, "run", _fake_run)

    rc = sctl.main(
        [
            "sandbox-ctl",
            "run",
            "--profile",
            "git-push",
            "--mount",
            f"{data_dir}:{data_dir}:ro",
            "--ssh-auth",
            "--no-network",
            "--",
            "/usr/bin/true",
        ]
    )
    assert rc == 0
    cmd = captured_cmds[0]
    props = [cmd[i + 1] for i in range(len(cmd) - 1) if cmd[i] == "-p"]
    assert "PrivateNetwork=yes" in props
    assert f"BindReadOnlyPaths={data_dir}:{data_dir}" in props
    assert f"Environment=SSH_AUTH_SOCK={ssh_sock}" in props
    assert f"BindPaths=-{ssh_sock}:{ssh_sock}" in props
    assert f"TemporaryFileSystem={isolated_env['xdg_run']}" in props


def test_priv_run_fail_closed_validation(
    isolated_env: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Privileged ephemeral run fails closed on bad flags, missing systemd, or invalid keys."""
    monkeypatch.setattr(sctl, "is_systemd_running", lambda: False)
    assert sctl.main(["sandbox-ctl", "run", "--profile", "git-push", "--", "/usr/bin/true"]) == 1
    assert "systemd" in capsys.readouterr().err.lower()

    monkeypatch.setattr(sctl, "is_systemd_running", lambda: True)
    # Forbidden --sudo / --all-access
    assert sctl.main(["sandbox-ctl", "run", "--sudo", "--", "/usr/bin/true"]) == 1
    assert "forbidden" in capsys.readouterr().err.lower()
    assert sctl.main(["sandbox-ctl", "run", "--all-access", "--", "/usr/bin/true"]) == 1
    assert "forbidden" in capsys.readouterr().err.lower()

    # Empty command after '--'
    assert sctl.main(["sandbox-ctl", "run", "--profile", "git-push", "--"]) == 1
    assert "command" in capsys.readouterr().err.lower()

    # Invalid secret key
    assert (
        sctl.main(["sandbox-ctl", "run", "--secret", "BAD-KEY=env://HOME", "--", "/usr/bin/true"])
        == 1
    )
    assert "invalid secret" in capsys.readouterr().err.lower()

    # Invalid profile name
    assert sctl.main(["sandbox-ctl", "run", "--profile", "../bad", "--", "/usr/bin/true"]) == 1
    assert "invalid privileged profile" in capsys.readouterr().err.lower()

    # Non-positive timeout
    assert sctl.main(["sandbox-ctl", "run", "--timeout", "0", "--", "/usr/bin/true"]) == 1
    assert "--timeout" in capsys.readouterr().err.lower()


def test_scrub_secrets_text_handles_overlapping_and_encoded_secrets() -> None:
    """Longer overlapping secrets and encoded variants are scrubbed cleanly."""
    short = "secret123"
    longer = "secret123_extra_suffix"
    raw = f"a={longer} b={short} c={base64.b64encode(longer.encode()).decode()}"
    scrubbed = sctl.scrub_secrets_text(raw, [short, longer])
    assert short not in scrubbed
    assert longer not in scrubbed
    assert scrubbed == "a=[REDACTED] b=[REDACTED] c=[REDACTED]"
