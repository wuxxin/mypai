"""Automated confinement regression suite for all 4 MyPAI sandbox-ctl v2 manifests.

Verifies Phase 10 M2 security invariants across mypai.yml, signal.yml,
syncthing.yml, and local-inference.yml:
- Deny-by-default general.capabilities (network=True, all others False)
- Strict per-service / per-profile capability grants
- Zero real-$HOME config/state bind mounts across all 4 manifests
- Zero xdg_runtime=True on any daemon service across all 4 manifests
- Uniform systemd hardening (ProtectProc=invisible, RestrictNamespaces=yes,
  RestrictSUIDSGID=yes, SystemCallArchitectures=native)
- Zero unused private_basepath / secrets_wait_unlock on manifests without
  mounts.private / secrets
- Legacy sandbox cleanup (no deep-research-profiles, HINDSIGHT_API_URL, or
  retired principal-notify/workflow-notify ghosts)
- Zero retired submodule path references across manifests, bin/, src/mypai/, tests/
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SANDBOX_CTL_PATH = REPO_ROOT / "bin" / "sandbox-ctl"
MANIFEST_FILES = (
    "mypai.yml",
    "signal.yml",
    "syncthing.yml",
    "local-inference.yml",
)

# Forbidden real-$HOME config/state/secret subpaths that must never be bind-mounted
# from host $HOME into a sandbox (self-remounts inside persistent_home are allowed).
_FORBIDDEN_REAL_HOME_PREFIXES = (
    ".config",
    ".local/state",
    ".local/share",
    ".local/bin",
    ".cache",
    ".ssh",
    ".gnupg",
    ".omp",
    ".claude",
    ".gemini",
    ".codex",
)

# Retired submodule path constructed dynamically so this test file does not self-match.
_RETIRED_SUBMODULE_TOKEN = "submodules/" + "agents-shared"


def _load_sandbox_ctl() -> ModuleType:
    mod_name = "mypai_confinement_sandbox_ctl"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    loader = importlib.machinery.SourceFileLoader(mod_name, str(SANDBOX_CTL_PATH))
    spec = importlib.util.spec_from_loader(mod_name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


sctl = _load_sandbox_ctl()


def _load_manifest(name: str) -> tuple[dict[str, Any], Any]:
    path = REPO_ROOT / name
    raw = sctl._yaml_load(path.read_text(encoding="utf-8"))
    raw_copy = dict(raw)
    raw_copy["install_source"] = str(REPO_ROOT)
    cfg = sctl.parse_yaml_config(raw_copy, Path(name).stem, config_path=path)
    return raw, cfg


def _configure_fake_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    home.mkdir(exist_ok=True)
    xdg_cfg.mkdir(exist_ok=True)
    xdg_run.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")
    return home, xdg_run


def _assert_not_real_home_config_or_state(
    src_resolved: str,
    home: Path,
    persistent_home: str,
    *,
    context: str,
) -> None:
    home_str = str(home).rstrip("/")
    ph_str = persistent_home.rstrip("/")
    # Self-remounts inside the sandbox's own persistent_home (e.g. RO config remount)
    # do not expose host real-$HOME files.
    if src_resolved == ph_str or src_resolved.startswith(ph_str + "/"):
        return
    if src_resolved == home_str:
        pytest.fail(f"{context}: mounts entire real $HOME ({src_resolved})")
    if src_resolved.startswith(home_str + "/"):
        rel = src_resolved[len(home_str) + 1 :]
        for forbidden in _FORBIDDEN_REAL_HOME_PREFIXES:
            if rel == forbidden or rel.startswith(forbidden + "/"):
                pytest.fail(
                    f"{context}: mounts real-$HOME config/state path {src_resolved!r} "
                    f"(forbidden prefix ~/{forbidden})"
                )


def test_all_four_manifests_deny_by_default_general_capabilities() -> None:
    """Every manifest must explicitly declare all capabilities with ONLY network=True."""
    expected_keys = set(sctl.DEFAULT_CAPABILITIES.keys())
    for manifest_name in MANIFEST_FILES:
        raw, cfg = _load_manifest(manifest_name)
        assert cfg.schema_version == 2, f"{manifest_name}: must be schema_version 2"

        raw_caps = (raw.get("general") or {}).get("capabilities")
        assert isinstance(raw_caps, dict), f"{manifest_name}: general.capabilities missing"
        assert set(raw_caps.keys()) == expected_keys, (
            f"{manifest_name}: general.capabilities must explicitly list all "
            f"{len(expected_keys)} capabilities (missing={expected_keys - set(raw_caps.keys())}, "
            f"extra={set(raw_caps.keys()) - expected_keys})"
        )

        for cap_name in expected_keys:
            expected_val = cap_name == "network"
            assert raw_caps[cap_name] is expected_val, (
                f"{manifest_name}: raw general.capabilities.{cap_name} must be {expected_val}"
            )
            assert cfg.capabilities[cap_name] is expected_val, (
                f"{manifest_name}: parsed general.capabilities.{cap_name} must be {expected_val}"
            )


def test_per_service_and_per_profile_capability_matrix() -> None:
    """Enforce the exact Phase 10 M2 §4A least-privilege capability matrix."""
    all_false_except_net = {k: (k == "network") for k in sctl.DEFAULT_CAPABILITIES}

    _, mypai_cfg = _load_manifest("mypai.yml")
    expected_mypai_services: dict[str, dict[str, bool]] = {
        "mypai-gateway": dict(all_false_except_net),
        "mypai-agy-ops": dict(all_false_except_net),
        "mypai-pulse": {**all_false_except_net, "audio": True},
        "mypai-dagu": dict(all_false_except_net),
        "mypai-dagu-local": dict(all_false_except_net),
        "mypai-dagu-cron": dict(all_false_except_net),
    }
    assert set(mypai_cfg.services.keys()) == set(expected_mypai_services.keys())
    for svc_name, expected_caps in expected_mypai_services.items():
        prof = sctl.build_effective_profile(mypai_cfg, service_name=svc_name)
        assert prof.capabilities == expected_caps, (
            f"mypai.yml services.{svc_name} capability mismatch: {prof.capabilities}"
        )

    # Explicitly confirm zero audio/hardware/pid_share on gateway, agy-ops, and all dagu services
    for svc_name in (
        "mypai-gateway",
        "mypai-agy-ops",
        "mypai-dagu",
        "mypai-dagu-local",
        "mypai-dagu-cron",
    ):
        prof = sctl.build_effective_profile(mypai_cfg, service_name=svc_name)
        assert prof.capabilities["audio"] is False
        assert prof.capabilities["hardware"] is False
        assert prof.capabilities["pid_share"] is False

    expected_mypai_profiles: dict[str, dict[str, bool]] = {
        "headless-agy": dict(all_false_except_net),
        "local-lifeos": {**all_false_except_net, "audio": True, "pid_share": True},
        "antigravity-gui": {
            **all_false_except_net,
            "audio": True,
            "hardware": True,
            "ipc_share": True,
            "pid_share": True,
            "xdg_runtime": True,
            "dbus": True,
            "wayland": True,
            "x11": True,
        },
    }
    assert set(mypai_cfg.profiles.keys()) == set(expected_mypai_profiles.keys())
    for prof_name, expected_caps in expected_mypai_profiles.items():
        prof = sctl.build_effective_profile(mypai_cfg, profile_name=prof_name)
        assert prof.capabilities == expected_caps, (
            f"mypai.yml profiles.{prof_name} capability mismatch: {prof.capabilities}"
        )

    # signal.yml
    _, sig_cfg = _load_manifest("signal.yml")
    assert sig_cfg.persistent_home == "~/.local/sandbox/signal-cli"
    sig_prof = sctl.build_effective_profile(sig_cfg, service_name="mypai-signal-cli")
    assert sig_prof.capabilities == all_false_except_net

    # syncthing.yml
    _, st_cfg = _load_manifest("syncthing.yml")
    assert st_cfg.persistent_home == "~/.local/sandbox/syncthing"
    st_prof = sctl.build_effective_profile(st_cfg, service_name="syncthing")
    assert st_prof.capabilities == all_false_except_net

    # local-inference.yml
    _, inf_cfg = _load_manifest("local-inference.yml")
    expected_inf_services: dict[str, dict[str, bool]] = {
        "local-router": dict(all_false_except_net),
        "local-chat-strata": {**all_false_except_net, "hardware": True, "ipc_share": True},
        "local-tiny": {**all_false_except_net, "hardware": True},
        "local-embedding": {**all_false_except_net, "hardware": True},
        "local-fim": {**all_false_except_net, "hardware": True},
        "local-stt": dict(all_false_except_net),
        "local-tts": dict(all_false_except_net),
        "local-rerank": {**all_false_except_net, "hardware": True},
        "local-image": {**all_false_except_net, "hardware": True},
    }
    assert set(inf_cfg.services.keys()) == set(expected_inf_services.keys())
    for svc_name, expected_caps in expected_inf_services.items():
        prof = sctl.build_effective_profile(inf_cfg, service_name=svc_name)
        assert prof.capabilities == expected_caps, (
            f"local-inference.yml services.{svc_name} capability mismatch: {prof.capabilities}"
        )

    # Explicitly confirm zero hardware/ipc_share on CPU-only router, stt, and tts
    for cpu_svc in ("local-router", "local-stt", "local-tts"):
        prof = sctl.build_effective_profile(inf_cfg, service_name=cpu_svc)
        assert prof.capabilities["hardware"] is False
        assert prof.capabilities["ipc_share"] is False


def test_zero_real_home_config_or_state_bind_mounts_across_all_manifests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No manifest service, profile, or general section may bind-mount real-$HOME config/state."""
    home, _xdg_run = _configure_fake_env(tmp_path, monkeypatch)

    for manifest_name in MANIFEST_FILES:
        _, cfg = _load_manifest(manifest_name)
        default_prof = sctl.build_effective_profile(cfg)
        for item in default_prof.mounts.extra:
            spec = sctl.parse_extra_mount(item, default_prof.env)
            _assert_not_real_home_config_or_state(
                spec.src,
                home,
                default_prof.persistent_home,
                context=f"{manifest_name}:general.mounts.extra",
            )
        assert default_prof.mounts.sandbox == [], (
            f"{manifest_name}: unexpected general.mounts.sandbox entries: "
            f"{default_prof.mounts.sandbox}"
        )

        for svc_name in cfg.services:
            prof = sctl.build_effective_profile(cfg, service_name=svc_name)
            for item in prof.mounts.extra:
                spec = sctl.parse_extra_mount(item, prof.env)
                _assert_not_real_home_config_or_state(
                    spec.src,
                    home,
                    prof.persistent_home,
                    context=f"{manifest_name}:services.{svc_name}",
                )
            unit_text = sctl.render_service_unit(cfg, svc_name, dry_run=True)
            for line in unit_text.splitlines():
                if line.startswith(("BindPaths=", "BindReadOnlyPaths=")):
                    rhs = line.split("=", 1)[1].lstrip("-")
                    src_path = rhs.split(":", 1)[0]
                    _assert_not_real_home_config_or_state(
                        src_path,
                        home,
                        prof.persistent_home,
                        context=f"{manifest_name}:rendered {svc_name}.service",
                    )

        for prof_name in cfg.profiles:
            prof = sctl.build_effective_profile(cfg, profile_name=prof_name)
            for item in prof.mounts.extra:
                spec = sctl.parse_extra_mount(item, prof.env)
                _assert_not_real_home_config_or_state(
                    spec.src,
                    home,
                    prof.persistent_home,
                    context=f"{manifest_name}:profiles.{prof_name}",
                )

    # Specifically verify syncthing.yml mounts ONLY sync roots (~/agent-shared, ~/device, ~/public)
    _, st_cfg = _load_manifest("syncthing.yml")
    st_prof = sctl.build_effective_profile(st_cfg, service_name="syncthing")
    st_mount_srcs = {sctl.parse_extra_mount(item, st_prof.env).src for item in st_prof.mounts.extra}
    assert st_mount_srcs == {
        str(home / "agent-shared"),
        str(home / "device"),
        str(home / "public"),
    }


def test_zero_xdg_runtime_and_uniform_hardening_on_all_daemon_services(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every daemon service across all 4 manifests must disable xdg_runtime and set full hardening."""
    _configure_fake_env(tmp_path, monkeypatch)

    for manifest_name in MANIFEST_FILES:
        _, cfg = _load_manifest(manifest_name)
        assert cfg.services, f"{manifest_name}: expected at least one service"
        for svc_name, svc in cfg.services.items():
            prof = sctl.build_effective_profile(cfg, service_name=svc_name)
            assert prof.capabilities["xdg_runtime"] is False, (
                f"{manifest_name}: daemon services.{svc_name} must not grant xdg_runtime=True"
            )
            assert svc.systemd.protect_proc == "invisible", (
                f"{manifest_name}: services.{svc_name} must set protect_proc: invisible"
            )
            assert svc.systemd.restrict_namespaces == "yes", (
                f"{manifest_name}: services.{svc_name} must set restrict_namespaces: yes"
            )
            assert svc.systemd.restrict_suidsgid is True, (
                f"{manifest_name}: services.{svc_name} must set restrict_suidsgid: yes"
            )
            assert svc.systemd.system_call_architectures == "native", (
                f"{manifest_name}: services.{svc_name} must set system_call_architectures: native"
            )

            unit_text = sctl.render_service_unit(cfg, svc_name, dry_run=True)
            assert "UnsetEnvironment=XDG_RUNTIME_DIR" in unit_text, (
                f"{manifest_name}: rendered {svc_name}.service missing UnsetEnvironment=XDG_RUNTIME_DIR"
            )
            assert "ProtectProc=invisible" in unit_text
            assert "ProtectProc=noaccess" not in unit_text
            assert "RestrictNamespaces=yes" in unit_text
            assert "RestrictSUIDSGID=yes" in unit_text
            assert "SystemCallArchitectures=native" in unit_text
            assert "InaccessiblePaths=-/run/dbus/system_bus_socket" in unit_text


def test_no_unused_private_basepath_or_secrets_wait_unlock() -> None:
    """Manifests with no mounts.private or secrets must omit private_basepath / secrets_wait_unlock."""
    for manifest_name in MANIFEST_FILES:
        raw, cfg = _load_manifest(manifest_name)
        uses_private = (
            bool(cfg.mounts.private)
            or any(bool(s.mounts.private) for s in cfg.services.values())
            or any(bool(p.mounts.private) for p in cfg.profiles.values())
            or any(bool(h.mounts.private) for h in cfg.helpers.values())
        )
        uses_secrets = (
            bool(cfg.secrets)
            or any(bool(s.secrets) for s in cfg.services.values())
            or any(bool(p.secrets) for p in cfg.profiles.values())
            or any(bool(h.secrets) for h in cfg.helpers.values())
        )

        if not uses_private:
            assert "private_basepath" not in raw, (
                f"{manifest_name}: declares unused private_basepath with zero mounts.private"
            )
        if not uses_secrets:
            assert "secrets_wait_unlock" not in raw, (
                f"{manifest_name}: declares unused secrets_wait_unlock with zero secrets"
            )

    for clean_manifest in ("signal.yml", "syncthing.yml", "local-inference.yml"):
        raw, _ = _load_manifest(clean_manifest)
        assert "private_basepath" not in raw
        assert "secrets_wait_unlock" not in raw


def test_mypai_legacy_sandbox_cleanup_and_local_tiny_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify legacy ghosts are purged from mypai.yml and local-tiny (:20081) is wired cleanly."""
    _configure_fake_env(tmp_path, monkeypatch)

    mypai_text = (REPO_ROOT / "mypai.yml").read_text(encoding="utf-8")
    for legacy_token in (
        "deep-research-profiles",
        "HINDSIGHT_API_URL",
        "principal-notify",
        "workflow-notify",
    ):
        assert legacy_token not in mypai_text, (
            f"Legacy token {legacy_token!r} must be removed from mypai.yml"
        )

    _, inf_cfg = _load_manifest("local-inference.yml")
    tiny = inf_cfg.services["local-tiny"]
    assert tiny.enabled is True
    assert tiny.cmd == "/usr/bin/llama-server"
    assert tiny.slice == "local-inference.slice"
    assert "/data/public/machine-learning/models/text/Nanbeige4.3-3B-Q4_K_M.gguf" in tiny.args
    assert "--alias" in tiny.args and "nanbeige4.3-3b" in tiny.args
    assert "--host" in tiny.args and "127.0.0.1" in tiny.args
    assert "--port" in tiny.args and "20081" in tiny.args
    assert "--device" in tiny.args and "Vulkan0" in tiny.args
    assert "--n-gpu-layers" in tiny.args and "999" in tiny.args
    assert "--ctx-size" in tiny.args and "16384" in tiny.args
    assert "--parallel" in tiny.args and "2" in tiny.args
    assert "--jinja" in tiny.args
    assert "--no-jinja" not in tiny.args
    assert "--reasoning-format" in tiny.args and "deepseek" in tiny.args
    assert "--reasoning" in tiny.args and "auto" in tiny.args
    assert "--reasoning-budget" in tiny.args and "0" in tiny.args

    tiny_unit = sctl.render_service_unit(inf_cfg, "local-tiny", dry_run=True)
    assert "PrivateDevices=no" in tiny_unit
    assert "PrivateIPC=yes" in tiny_unit
    assert (
        "BindReadOnlyPaths=/data/public/machine-learning:/data/public/machine-learning" in tiny_unit
    )


def test_zero_retired_agents_shared_submodule_references() -> None:
    """No manifests, bin/, src/mypai/, or tests/ files may reference the retired submodule."""
    targets: list[Path] = [REPO_ROOT / m for m in MANIFEST_FILES]
    for subdir in ("bin", "src/mypai", "tests"):
        root = REPO_ROOT / subdir
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in {
                ".pyc",
                ".pyo",
                ".png",
                ".jpg",
                ".wav",
                ".ogg",
            }:
                continue
            targets.append(path)

    hits: list[str] = []
    for path in targets:
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if _RETIRED_SUBMODULE_TOKEN in text:
            hits.append(str(path.relative_to(REPO_ROOT)))

    assert hits == [], f"Stale {_RETIRED_SUBMODULE_TOKEN!r} references found in: {hits}"


def test_confined_services_resolve_runtime_sockets_with_xdg_runtime_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify gateway, pulse, dagu, and headless-agy resolve runtime sockets with XDG_RUNTIME_DIR unset."""
    import os

    from mypai.gateway.config import load_gateway_file

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    expected_rt = f"/run/user/{os.getuid()}"

    # 1. Gateway config.yml expands $XDG_RUNTIME_DIR -> /run/user/<uid> when XDG_RUNTIME_DIR is unset
    gw_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert gw_cfg.presence.desktop_bridge_socket == Path(
        f"{expected_rt}/mypai/desktop-bridge/desktop-bridge.sock"
    )

    # 2. mypai-pulse gets PipeWire sockets + PIPEWIRE_RUNTIME_DIR/PULSE_RUNTIME_PATH with XDG_RUNTIME_DIR unset
    _, mypai_cfg = _load_manifest("mypai.yml")
    pulse_unit = sctl.render_service_unit(mypai_cfg, "mypai-pulse", dry_run=True)
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in pulse_unit
    assert f"TemporaryFileSystem={expected_rt}" in pulse_unit
    assert f"BindPaths=-{expected_rt}/pipewire-0:{expected_rt}/pipewire-0" in pulse_unit
    assert f"BindPaths=-{expected_rt}/pulse:{expected_rt}/pulse" in pulse_unit
    assert f"Environment=PIPEWIRE_RUNTIME_DIR={expected_rt}" in pulse_unit
    assert f"Environment=PULSE_RUNTIME_PATH={expected_rt}/pulse" in pulse_unit

    # 3. mypai-dagu and profiles.headless-agy expand DBUS_SESSION_BUS_ADDRESS cleanly with XDG_RUNTIME_DIR unset
    expected_dbus = f"unix:path={expected_rt}/mypai/dbus-secrets/dbus-secrets.sock"
    dagu_unit = sctl.render_service_unit(mypai_cfg, "mypai-dagu", dry_run=True)
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in dagu_unit
    assert f"TemporaryFileSystem={expected_rt}" in dagu_unit
    assert (
        f"BindPaths=-{expected_rt}/mypai/dbus-secrets:{expected_rt}/mypai/dbus-secrets" in dagu_unit
    )
    assert f"Environment=DBUS_SESSION_BUS_ADDRESS={expected_dbus}" in dagu_unit

    headless_prof = sctl.build_effective_profile(mypai_cfg, profile_name="headless-agy")
    assert headless_prof.env["DBUS_SESSION_BUS_ADDRESS"] == expected_dbus
    assert [s.dst for s in headless_prof.expose_sockets] == [f"{expected_rt}/mypai/dbus-secrets"]


def test_local_pim_secret_skill_and_mount_confinement() -> None:
    """Enforce Phase 12 local-only PIM secret, skill, and mount confinement invariants."""
    pim_secret_keys = {
        "PIM_IMAP_PASSWORD",
        "PIM_CALDAV_PASSWORD",
        "PIM_CARDDAV_PASSWORD",
    }
    raw, mypai_cfg = _load_manifest("mypai.yml")

    # 1. Zero PIM secrets in general.secrets, helpers, cloud profiles, mypai-dagu, or mypai-pulse
    general_secrets = set((raw.get("general") or {}).get("secrets") or {})
    assert general_secrets.isdisjoint(pim_secret_keys), (
        f"PIM secrets must NEVER appear in general.secrets: {general_secrets & pim_secret_keys}"
    )

    for helper_name, helper_cfg in mypai_cfg.helpers.items():
        assert set(helper_cfg.secrets.keys()).isdisjoint(pim_secret_keys), (
            f"PIM secrets must NEVER appear in helpers.{helper_name}"
        )

    for forbidden_profile in ("antigravity-gui", "headless-agy"):
        prof = sctl.build_effective_profile(mypai_cfg, profile_name=forbidden_profile)
        assert set(prof.secrets.keys()).isdisjoint(pim_secret_keys), (
            f"PIM secrets leaked into cloud profile '{forbidden_profile}': "
            f"{set(prof.secrets.keys()) & pim_secret_keys}"
        )

    for forbidden_svc in ("mypai-dagu", "mypai-pulse"):
        prof = sctl.build_effective_profile(mypai_cfg, service_name=forbidden_svc)
        assert set(prof.secrets.keys()).isdisjoint(pim_secret_keys), (
            f"PIM secrets leaked into service '{forbidden_svc}': "
            f"{set(prof.secrets.keys()) & pim_secret_keys}"
        )

    # 2. PIM secrets declared ONLY with optional '?kpxc://' syntax in the 4 local-only targets
    allowed_services = ("mypai-gateway", "mypai-dagu-local", "mypai-dagu-cron")
    for svc_name in allowed_services:
        prof = sctl.build_effective_profile(mypai_cfg, service_name=svc_name)
        assert pim_secret_keys.issubset(set(prof.secrets.keys())), (
            f"Service '{svc_name}' missing PIM secret placeholders: "
            f"{pim_secret_keys - set(prof.secrets.keys())}"
        )
        for key in pim_secret_keys:
            uri = prof.secrets[key]
            assert sctl.SecretResolver.is_optional_uri(uri), (
                f"Service '{svc_name}' PIM secret '{key}' must be optional ('?kpxc://...'): {uri!r}"
            )
            assert sctl.SecretResolver.normalize_uri(uri).startswith("kpxc://")

    local_lifeos_prof = sctl.build_effective_profile(mypai_cfg, profile_name="local-lifeos")
    assert pim_secret_keys.issubset(set(local_lifeos_prof.secrets.keys()))
    for key in pim_secret_keys:
        uri = local_lifeos_prof.secrets[key]
        assert sctl.SecretResolver.is_optional_uri(uri)
        assert sctl.SecretResolver.normalize_uri(uri).startswith("kpxc://")

    # 3. Symmetric Private Tier mounts (lifeos, pim, workboard) stay confined to local-lifeos
    assert local_lifeos_prof.mounts.private == ["lifeos", "pim", "workboard"]
    for item in local_lifeos_prof.mounts.extra:
        assert "PIM" not in str(item) and "pim" not in str(item).lower()

    # 4. local-pim skill exists STRICTLY in omp/agent/skills/ (NEVER shared skills/ or gemini/)
    omp_skill = REPO_ROOT / "omp" / "agent" / "skills" / "local-pim" / "SKILL.md"
    assert omp_skill.is_file(), "omp/agent/skills/local-pim/SKILL.md is missing"
    assert not (REPO_ROOT / "skills" / "local-pim").exists(), (
        "local-pim skill must NEVER live in shared skills/"
    )
    assert not list((REPO_ROOT / "gemini").rglob("*local-pim*")), (
        "local-pim skill/config must NEVER live in gemini/"
    )

    # 5. morning-brief.yaml & evening-review.yaml replace daily-digest.yaml with zero legacy --lane
    assert not (REPO_ROOT / "config" / "workflows" / "dags" / "daily-digest.yaml").exists()
    for ritual in ("morning-brief.yaml", "evening-review.yaml"):
        ritual_text = (REPO_ROOT / "config" / "workflows" / "dags" / ritual).read_text(
            encoding="utf-8"
        )
        assert "--lane" not in ritual_text, f"Legacy --lane flag must be purged from {ritual}"
