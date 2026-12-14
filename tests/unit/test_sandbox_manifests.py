"""Regression tests verifying mypai.yml, signal.yml, and syncthing.yml against sandbox-ctl v2."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SANDBOX_CTL_PATH = REPO_ROOT / "submodules" / "agents-shared" / "scripts" / "sandbox-ctl"


def _load_sandbox_ctl() -> ModuleType:
    loader = importlib.machinery.SourceFileLoader("mypai_test_sandbox_ctl", str(SANDBOX_CTL_PATH))
    spec = importlib.util.spec_from_loader("mypai_test_sandbox_ctl", loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["mypai_test_sandbox_ctl"] = mod
    spec.loader.exec_module(mod)
    return mod


sctl = _load_sandbox_ctl()


def test_mypai_signal_syncthing_v2_manifests_and_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Validate all 3 production v2 manifests parse cleanly and enforce strict least-privilege."""
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    home.mkdir()
    xdg_cfg.mkdir()
    xdg_run.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))

    u_dir = xdg_cfg / "systemd" / "user"

    # 1. mypai.yml
    mypai_raw = sctl._yaml_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    mypai_raw["install_source"] = str(REPO_ROOT)
    mypai_cfg = sctl.parse_yaml_config(mypai_raw, "mypai")
    assert mypai_cfg.schema_version == 2
    mypai_units = set(sctl.write_units_and_desktops(mypai_cfg))

    expected_mypai = {
        "mypai.slice",
        "mypai-io.slice",
        "mypai-core.slice",
        "mypai-workflows.slice",
        "mypai.target",
        "mypai.timer",
        "mypai-io.target",
        "mypai-core.target",
        "mypai-workflows.target",
        "mypai-desktop-bridge.service",
        "mypai-desktop-bridge-secrets.service",
        "mypai-dbus-secrets-proxy.service",
        "mypai-gateway.service",
        "mypai-gateway-secrets.service",
        "mypai-pulse.service",
        "mypai-pulse-secrets.service",
        "mypai-dagu.service",
        "mypai-dagu-secrets.service",
        "mypai-dagu-local.service",
        "mypai-dagu-local-secrets.service",
    }
    assert expected_mypai == mypai_units

    # Least-privilege helper socket directory check (per-helper subdir avoids socket-file startup/restart inode races)
    gw_text = (u_dir / "mypai-gateway.service").read_text(encoding="utf-8")
    pulse_text = (u_dir / "mypai-pulse.service").read_text(encoding="utf-8")
    dagu_text = (u_dir / "mypai-dagu.service").read_text(encoding="utf-8")
    dagu_local_text = (u_dir / "mypai-dagu-local.service").read_text(encoding="utf-8")
    assert "mypai/desktop-bridge" in gw_text
    assert "mypai/dbus-secrets" not in gw_text
    assert "mypai/dbus-secrets" not in pulse_text
    assert "mypai/desktop-bridge" not in pulse_text
    assert "mypai/dbus-secrets" in dagu_text
    assert "DBUS_SESSION_BUS_ADDRESS=unix:path=" in dagu_text
    assert "--coordinator.host 127.0.0.1" in dagu_text
    assert "--coordinator.port 50055" in dagu_text
    assert "--peer.insecure" in dagu_text
    assert "mypai/dbus-secrets" not in dagu_local_text
    assert "mypai/desktop-bridge" not in dagu_local_text
    assert "--worker.labels lane=local,lifeos=true" in dagu_local_text
    assert "--worker.max-active-runs 1" in dagu_local_text

    # Kernel mount isolation: ~/agent-private/lifeos ONLY in local-lifeos, gateway, pulse, dagu-local
    lifeos_bind = f"BindPaths={home}/agent-private/lifeos:{home}/agent-private/lifeos"
    assert lifeos_bind in gw_text
    assert lifeos_bind in pulse_text
    assert lifeos_bind in dagu_local_text
    assert lifeos_bind not in dagu_text
    assert "LIFEOS_CWD=" not in dagu_text

    # Default & cloud profiles must NOT get lifeos or dbus-secrets (except headless-agy gets dbus-secrets)
    prof_default = sctl.build_effective_profile(mypai_cfg)
    assert prof_default.expose_sockets == []
    assert prof_default.mounts.private == []
    prof_gui = sctl.build_effective_profile(mypai_cfg, profile_name="antigravity-gui")
    assert prof_gui.mounts.private == []
    prof_headless = sctl.build_effective_profile(mypai_cfg, profile_name="headless-agy")
    assert [Path(s.dst).name for s in prof_headless.expose_sockets] == ["dbus-secrets"]
    assert prof_headless.mounts.private == []
    prof_lifeos = sctl.build_effective_profile(mypai_cfg, profile_name="local-lifeos")
    assert prof_lifeos.mounts.private == ["lifeos"]
    assert prof_lifeos.expose_sockets == []

    # Timer delay & slice resource weights
    assert "OnActiveSec=60s" in (u_dir / "mypai.timer").read_text(encoding="utf-8")
    assert "CPUWeight=200" in (u_dir / "mypai-io.slice").read_text(encoding="utf-8")
    wf_slice = (u_dir / "mypai-workflows.slice").read_text(encoding="utf-8")
    assert "CPUWeight=50" in wf_slice and "MemoryMax=8G" in wf_slice

    # 2. signal.yml
    sig_raw = sctl._yaml_load((REPO_ROOT / "signal.yml").read_text(encoding="utf-8"))
    sig_cfg = sctl.parse_yaml_config(sig_raw, "signal")
    assert sig_cfg.schema_version == 2
    sig_units = set(sctl.write_units_and_desktops(sig_cfg))
    assert sig_units == {
        "mypai-signal-cli.service",
        "mypai-signal-rest-api.service",
        "mypai-signal-rest-api-secrets.service",
    }
    sc_text = (u_dir / "mypai-signal-cli.service").read_text(encoding="utf-8")
    assert "Slice=mypai-io.slice" in sc_text
    assert "PartOf=mypai-io.target" in sc_text
    assert "signal-cli daemon" in sc_text
    assert ".local/sandbox/signal-cli:" in sc_text

    # 3. syncthing.yml
    st_raw = sctl._yaml_load((REPO_ROOT / "syncthing.yml").read_text(encoding="utf-8"))
    st_cfg = sctl.parse_yaml_config(st_raw, "syncthing")
    assert st_cfg.schema_version == 2
    st_units = set(sctl.write_units_and_desktops(st_cfg))
    assert st_units == {"syncthing.service"}
    st_text = (u_dir / "syncthing.service").read_text(encoding="utf-8")
    assert "Slice=mypai-io.slice" in st_text
    assert "SuccessExitStatus=3 4" in st_text
    assert "RestartForceExitStatus=3 4" in st_text
    assert "SyslogIdentifier=syncthing" in st_text
    assert f"BindPaths={home}/.config/syncthing:{home}/.config/syncthing" in st_text
    assert f"BindPaths={home}/.local/state/syncthing:{home}/.local/state/syncthing" in st_text

    # 4. Dagu config: preserve DBUS_SESSION_BUS_ADDRESS, enable coordinator, no global LIFEOS_ passthrough
    dagu_cfg = sctl._yaml_load(
        (REPO_ROOT / "workflows" / "dagu" / "config.yaml").read_text("utf-8")
    )
    passthrough = set(dagu_cfg.get("env_passthrough") or [])
    assert "DBUS_SESSION_BUS_ADDRESS" in passthrough
    assert "XDG_RUNTIME_DIR" in passthrough
    assert "LIFEOS_" not in (dagu_cfg.get("env_passthrough_prefixes") or [])
    assert (dagu_cfg.get("coordinator") or {}).get("port") == 50055
    assert (dagu_cfg.get("peer") or {}).get("insecure") is True
