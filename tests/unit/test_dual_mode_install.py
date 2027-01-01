"""Comprehensive tests for Phase 14 T1 dual-mode (/usr/share/mypai vs dev-repo) install plumbing."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

from mypai import defaults
from mypai.defaults import SYSTEM_MYPAI_SHARE_DIR, default_web_dist_dir
from mypai.gateway.config import load_gateway_file

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
SANDBOX_CTL_PATH = REPO_ROOT / "bin" / "sandbox-ctl"


def _load_sandbox_ctl() -> ModuleType:
    mod_name = "mypai_dual_mode_sandbox_ctl"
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


def _make_executable(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH)


def test_defaults_system_share_dir_and_web_dist_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert SYSTEM_MYPAI_SHARE_DIR == Path("/usr/share/mypai")

    xdg_data = tmp_path / "xdg-data"
    local_dist = xdg_data / "mypai" / "web-dist"
    sys_share = tmp_path / "sys-share"
    sys_dist = sys_share / "web-dist"
    custom_dist = tmp_path / "custom-dist"
    env_dist = tmp_path / "env-dist"

    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.delenv("MYPAI_UI_DIST_DIR", raising=False)
    monkeypatch.setattr(defaults, "SYSTEM_MYPAI_SHARE_DIR", sys_share)

    # 5. Neither local nor system exists -> fallback to local_dist (so /ui returns 503)
    assert default_web_dist_dir() == local_dist

    # 4. System web-dist exists with index.html -> selects system_dist
    sys_dist.mkdir(parents=True)
    (sys_dist / "index.html").write_text("<html>sys</html>", encoding="utf-8")
    assert default_web_dist_dir() == sys_dist

    # 3. Local web-dist exists with index.html -> overrides system_dist (dev-repo precedence)
    local_dist.mkdir(parents=True)
    (local_dist / "index.html").write_text("<html>local</html>", encoding="utf-8")
    assert default_web_dist_dir() == local_dist

    # 2. Explicit configured dist_dir overrides local & system
    assert default_web_dist_dir(custom_dist) == custom_dist

    # 1. MYPAI_UI_DIST_DIR overrides everything including explicit config
    monkeypatch.setenv("MYPAI_UI_DIST_DIR", str(env_dist))
    assert default_web_dist_dir(custom_dist) == env_dist


def test_canonical_gateway_yml_uses_null_dist_dir_and_resolves_system_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw = sctl._yaml_load((REPO_ROOT / "config" / "gateway.yml").read_text(encoding="utf-8"))
    assert raw["ui"]["dist_dir"] is None

    xdg_data = tmp_path / "xdg-data"
    sys_share = tmp_path / "sys-share"
    sys_dist = sys_share / "web-dist"
    sys_dist.mkdir(parents=True)
    (sys_dist / "index.html").write_text("<html>sys</html>", encoding="utf-8")

    monkeypatch.setenv("XDG_DATA_HOME", str(xdg_data))
    monkeypatch.delenv("MYPAI_UI_DIST_DIR", raising=False)
    monkeypatch.setattr(defaults, "SYSTEM_MYPAI_SHARE_DIR", sys_share)

    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert file_cfg.ui.dist_dir == sys_dist


def test_render_diff_html_resolution_order(tmp_path: Path) -> None:
    fake_bin = tmp_path / "fake-bin"
    _make_executable(
        fake_bin / "bun",
        '#!/usr/bin/env bash\nprintf "BUN_ARGS:%s\\n" "$*"\n',
    )
    xdg_data = tmp_path / "xdg-data"
    local_renderer = xdg_data / "mypai" / "diff-renderer"
    (local_renderer / "node_modules").mkdir(parents=True)
    (local_renderer / "render.ts").write_text("// local\n", encoding="utf-8")

    env = {
        **os.environ,
        "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin')}",
        "XDG_DATA_HOME": str(xdg_data),
        "MYPAI_DIFF_RENDERER_DIR": "",
    }
    # 1. Local XDG diff-renderer wins when present
    res_local = subprocess.run(
        [str(REPO_ROOT / "bin" / "render-diff-html"), "--title", "test"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_local.returncode == 0
    assert f"run {local_renderer / 'render.ts'} --title test" in res_local.stdout

    # 2. Without local XDG renderer, falls back to /usr/share/mypai/diff-renderer (if installed) else repo src/diff-renderer
    shutil.rmtree(local_renderer)
    res_repo = subprocess.run(
        [str(REPO_ROOT / "bin" / "render-diff-html"), "--title", "test"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_repo.returncode == 0
    assert (
        "/usr/share/mypai/diff-renderer/render.ts" in res_repo.stdout
        or str(REPO_ROOT / "src" / "diff-renderer" / "render.ts") in res_repo.stdout
    )

    # Verify script explicitly checks /usr/share/mypai/diff-renderer between XDG and REPO_ROOT
    script_text = (REPO_ROOT / "bin" / "render-diff-html").read_text(encoding="utf-8")
    idx_xdg = script_text.index("${XDG_DATA}/mypai/diff-renderer/render.ts")
    idx_sys = script_text.index("/usr/share/mypai/diff-renderer/render.ts")
    idx_repo = script_text.index("${REPO_ROOT}/src/diff-renderer/render.ts")
    assert idx_xdg < idx_sys < idx_repo


def test_thin_wrappers_resolve_sibling_then_path(tmp_path: Path) -> None:
    """bin/{omp,agy,lifeos} check sibling omp-call/agy-call first, then PATH."""
    for wrapper_name, target_call, expected_prefix in (
        ("omp", "omp-call", "--local hello"),
        ("agy", "agy-call", "hello"),
        ("lifeos", "omp-call", "--local --lifeos hello"),
    ):
        # Case 1: Sibling exists -> sibling wins over PATH
        sib_dir = tmp_path / f"{wrapper_name}-sib"
        path_dir = tmp_path / f"{wrapper_name}-path"
        sib_dir.mkdir()
        path_dir.mkdir()
        shutil.copy2(REPO_ROOT / "bin" / wrapper_name, sib_dir / wrapper_name)
        _make_executable(sib_dir / target_call, '#!/usr/bin/env bash\necho "SIB:$*"\n')
        _make_executable(path_dir / target_call, '#!/usr/bin/env bash\necho "PATH:$*"\n')

        env = {**os.environ, "PATH": f"{path_dir}:/usr/bin:/bin"}
        res1 = subprocess.run(
            [str(sib_dir / wrapper_name), "hello"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res1.returncode == 0, res1.stderr
        assert res1.stdout.strip() == f"SIB:{expected_prefix}"

        # Case 2: No sibling (user ~/.local/bin wrapper + /usr/bin/*-call) -> PATH wins
        (sib_dir / target_call).unlink()
        res2 = subprocess.run(
            [str(sib_dir / wrapper_name), "hello"],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res2.returncode == 0, res2.stderr
        assert res2.stdout.strip() == f"PATH:{expected_prefix}"


def test_python_launchers_bootstrap_local_src_before_site_packages(tmp_path: Path) -> None:
    """Every Python launcher with _bootstrap_src() prioritizes XDG_DATA_HOME/mypai/src over site-packages."""
    bootstrap_scripts = sorted(
        p
        for p in (REPO_ROOT / "bin").iterdir()
        if p.is_file() and "_bootstrap_src" in p.read_text(encoding="utf-8", errors="ignore")
    )
    assert len(bootstrap_scripts) == 14

    for script in bootstrap_scripts:
        text = script.read_text(encoding="utf-8")
        idx_local = text.index('local_src = xdg_data / "mypai" / "src"')
        idx_import = text.index("import mypai")
        idx_repo = text.index('repo_src = Path(__file__).resolve().parent.parent / "src"')
        assert idx_local < idx_import < idx_repo, f"{script.name} has wrong _bootstrap_src order"

    # Runtime execution check: fake local_src overrides fake site-packages mypai
    xdg_data = tmp_path / "xdg-data"
    local_pkg = xdg_data / "mypai" / "src" / "mypai"
    local_pkg.mkdir(parents=True)
    (local_pkg / "__init__.py").write_text('ORIGIN = "local"\n', encoding="utf-8")

    site_dir = tmp_path / "site"
    site_pkg = site_dir / "mypai"
    site_pkg.mkdir(parents=True)
    (site_pkg / "__init__.py").write_text('ORIGIN = "site"\n', encoding="utf-8")

    probe_code = (
        "import importlib.machinery, importlib.util, sys\n"
        f"loader = importlib.machinery.SourceFileLoader('_launcher', {str(REPO_ROOT / 'bin' / 'omp-call')!r})\n"
        "spec = importlib.util.spec_from_loader('_launcher', loader)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "mod._bootstrap_src()\n"
        "import mypai\n"
        "print(mypai.ORIGIN)\n"
    )
    env_local = {
        **os.environ,
        "XDG_DATA_HOME": str(xdg_data),
        "PYTHONPATH": str(site_dir),
    }
    res_local = subprocess.run(
        [sys.executable, "-c", probe_code],
        env=env_local,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_local.stdout.strip() == "local"

    # When local_src absent, site-packages wins cleanly
    shutil.rmtree(local_pkg)
    res_site = subprocess.run(
        [sys.executable, "-c", probe_code],
        env=env_local,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res_site.stdout.strip() == "site"


def test_sandbox_ctl_dual_mode_manifest_discovery_normalization_and_launcher_bin_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    sys_share = tmp_path / "usr-share-mypai"
    sys_manifests = sys_share / "manifests"
    home.mkdir()
    xdg_cfg.mkdir()
    xdg_run.mkdir()
    sys_manifests.mkdir(parents=True)

    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))
    monkeypatch.setattr(sctl, "SYSTEM_SHARE_DIR", sys_share)
    monkeypatch.setattr(sctl, "is_systemd_running", lambda: False)

    # Place minimal manifest in fake /usr/share/mypai/manifests/demo.yml
    demo_manifest = sys_manifests / "demo.yml"
    demo_manifest.write_text(
        sctl._yaml_dump(
            {
                "schema_version": 2,
                "name": "demo",
                "engine": "bwrap",
                "wrapper": ["mytool"],
                "helpers": {
                    "demo-helper": {
                        "enabled": True,
                        "cmd": "${LAUNCHER_BIN_DIR}/demo-helper",
                        "args": ["--src", "${LAUNCHER_INSTALL_SOURCE}"],
                    }
                },
                "services": {
                    "demo-svc": {
                        "enabled": True,
                        "cmd": "${LAUNCHER_BIN_DIR}/demo-svc",
                        "secrets": {"TOK": "kpxc://mypai/tok@localhost"},
                    }
                },
                "desktop": [
                    {
                        "id": "demo-app",
                        "name": "Demo",
                        "exec": "${LAUNCHER_BIN_DIR}/demo-ui",
                        "try_exec": "${LAUNCHER_BIN_DIR}/demo-ui",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    # 1. Auto-discovery without --new-config-from picks /usr/share/mypai/manifests/demo.yml
    assert sctl.cmd_install(["demo", "--no-seeds"]) == 0
    installed_yml = xdg_cfg / "systemd" / "user" / "demo.yml"
    assert installed_yml.is_file()
    installed_data = sctl._yaml_load(installed_yml.read_text(encoding="utf-8"))
    assert installed_data["install_source"] == str(sys_share)

    # Check ${LAUNCHER_BIN_DIR} resolved to /usr/bin in units, secrets unit, and desktop entry
    u_dir = xdg_cfg / "systemd" / "user"
    helper_unit = (u_dir / "demo-helper.service").read_text(encoding="utf-8")
    svc_unit = (u_dir / "demo-svc.service").read_text(encoding="utf-8")
    sec_unit = (u_dir / "demo-svc-secrets.service").read_text(encoding="utf-8")
    desktop_text = (home / ".local" / "share" / "applications" / "demo-app.desktop").read_text(
        encoding="utf-8"
    )
    assert f"ExecStart=/usr/bin/demo-helper --src {sys_share}" in helper_unit
    assert "ExecStart=/usr/bin/demo-svc" in svc_unit
    assert "ExecStart=/usr/bin/sandbox-ctl secret-export demo --service demo-svc" in sec_unit
    assert "Exec=/usr/bin/demo-ui" in desktop_text
    assert "TryExec=/usr/bin/demo-ui" in desktop_text

    # Check generated wrapper stub falls back from ~/.local/bin/sandbox-ctl to /usr/bin/sandbox-ctl
    wrapper_text = (home / ".local" / "bin" / "mytool").read_text(encoding="utf-8")
    assert f"{home}/.local/bin/sandbox-ctl" in wrapper_text
    assert "/usr/bin/sandbox-ctl" in wrapper_text

    # 2. --new-config-from /usr/share/mypai/manifests AND .../demo.yml normalize to /usr/share/mypai
    installed_yml.unlink()
    assert sctl.cmd_install(["demo", "--no-seeds", "--new-config-from", str(sys_manifests)]) == 0
    assert sctl._yaml_load(installed_yml.read_text(encoding="utf-8"))["install_source"] == str(
        sys_share
    )

    installed_yml.unlink()
    assert sctl.cmd_install(["demo", "--no-seeds", "--new-config-from", str(demo_manifest)]) == 0
    assert sctl._yaml_load(installed_yml.read_text(encoding="utf-8"))["install_source"] == str(
        sys_share
    )

    # 3. Invoked from /usr/bin/sandbox-ctl does NOT overwrite ~/.local/bin/sandbox-ctl
    local_sctl = home / ".local" / "bin" / "sandbox-ctl"
    if local_sctl.exists():
        local_sctl.unlink()
    assert sctl._is_system_launcher_path(Path("/usr/bin/sandbox-ctl")) is True
    assert sctl._is_system_launcher_path(SANDBOX_CTL_PATH) is False
    monkeypatch.setattr(sctl, "_is_system_launcher_path", lambda _p: True)
    assert sctl.cmd_install(["demo", "--no-seeds"]) == 0
    assert not local_sctl.exists()


def test_mypai_and_local_inference_render_dual_mode_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    home.mkdir()
    xdg_cfg.mkdir()
    xdg_run.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))

    # System-package mode (/usr/share/mypai)
    mypai_raw = sctl._yaml_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    mypai_raw["install_source"] = "/usr/share/mypai"
    mypai_sys_cfg = sctl.parse_yaml_config(mypai_raw, "mypai")
    sctl.write_units_and_desktops(mypai_sys_cfg)

    u_dir = xdg_cfg / "systemd" / "user"
    bridge_sys = (u_dir / "mypai-desktop-bridge.service").read_text(encoding="utf-8")
    gw_sys = (u_dir / "mypai-gateway.service").read_text(encoding="utf-8")
    gw_sec_sys = (u_dir / "mypai-gateway-secrets.service").read_text(encoding="utf-8")
    dd_desk_sys = (
        home / ".local" / "share" / "applications" / "org.mypai.Console.desktop"
    ).read_text(encoding="utf-8")
    assert "ExecStart=/usr/bin/mypai-desktop-bridge" in bridge_sys
    assert "--upgrade-source /usr/share/mypai" in bridge_sys
    assert "ExecStart=/usr/bin/mypai-gateway" in gw_sys
    assert (
        "ExecStart=/usr/bin/sandbox-ctl secret-export mypai --service mypai-gateway" in gw_sec_sys
    )
    assert "Exec=/usr/bin/mypai-console --toggle" in dd_desk_sys
    assert "Icon=mypai\n" in dd_desk_sys
    assert "StartupWMClass=org.mypai.Console\n" in dd_desk_sys
    assert not (home / ".local" / "share" / "applications" / "mypai-attention.desktop").exists()

    inf_raw = sctl._yaml_load((REPO_ROOT / "local-inference.yml").read_text(encoding="utf-8"))
    inf_raw["install_source"] = "/usr/share/mypai"
    inf_sys_cfg = sctl.parse_yaml_config(inf_raw, "local-inference")
    sctl.write_units_and_desktops(inf_sys_cfg)
    assert "ExecStart=/usr/bin/local-router" in (u_dir / "local-router.service").read_text(
        encoding="utf-8"
    )
    assert "ExecStart=/usr/bin/strata-launcher" in (u_dir / "local-chat-strata.service").read_text(
        encoding="utf-8"
    )
    assert "ExecStart=/usr/bin/sherpa-stt-ctl" in (u_dir / "local-stt.service").read_text(
        encoding="utf-8"
    )
    assert "ExecStart=/usr/bin/kokoro-ctl" in (u_dir / "local-tts.service").read_text(
        encoding="utf-8"
    )

    # Dev-repo mode
    mypai_raw["install_source"] = str(REPO_ROOT)
    mypai_dev_cfg = sctl.parse_yaml_config(mypai_raw, "mypai")
    sctl.write_units_and_desktops(mypai_dev_cfg)
    bridge_dev = (u_dir / "mypai-desktop-bridge.service").read_text(encoding="utf-8")
    gw_dev = (u_dir / "mypai-gateway.service").read_text(encoding="utf-8")
    assert f"ExecStart={home}/.local/bin/mypai-desktop-bridge" in bridge_dev
    assert f"--upgrade-source {REPO_ROOT}" in bridge_dev
    assert f"ExecStart={home}/.local/bin/mypai-gateway" in gw_dev


def test_mypai_hooks_system_package_mode_and_dev_missing_bun_fail_fast(tmp_path: Path) -> None:
    mypai_raw = sctl._yaml_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    host_hooks: list[str] = mypai_raw["hooks"]["host_install"]
    install_hooks: list[str] = mypai_raw["hooks"]["install"]

    # 1. System-package mode: host_install deploys ONLY wrappers {omp, agy, codex} + codex auth.json
    sys_src = tmp_path / "sys-share"
    (sys_src / "web-dist").mkdir(parents=True)
    (sys_src / "wrappers").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "bin" / "omp", sys_src / "wrappers" / "omp")
    shutil.copy2(REPO_ROOT / "bin" / "agy", sys_src / "wrappers" / "agy")

    sys_home = tmp_path / "sys-home"
    sys_home.mkdir()
    sys_env = {
        "HOME": str(sys_home),
        "PATH": "/usr/bin:/bin",
        "LAUNCHER_INSTALL_SOURCE": str(sys_src),
        "LAUNCHER_BIN_DIR": "/usr/bin",
    }
    for cmd in host_hooks:
        res = subprocess.run(
            ["/bin/bash", "-euo", "pipefail", "-c", cmd],
            env=sys_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"Hook failed: {cmd}\n{res.stderr}"

    local_bin = sys_home / ".local" / "bin"
    assert sorted(p.name for p in local_bin.iterdir()) == ["agy", "codex", "omp"]
    assert (local_bin / "codex").is_symlink()
    assert os.readlink(local_bin / "codex") == "/usr/bin/codex-shim"
    assert not (sys_home / ".local" / "share" / "mypai" / "src").exists()
    assert not (sys_home / ".local" / "share" / "mypai" / "web-dist").exists()
    assert not (sys_home / ".local" / "share" / "mypai" / "diff-renderer").exists()

    # 2. local-inference.yml host_install in system-package mode deploys configs AND cleans stale dev copies
    inf_raw = sctl._yaml_load((REPO_ROOT / "local-inference.yml").read_text(encoding="utf-8"))
    (sys_src / "config" / "inference").mkdir(parents=True)
    (sys_src / "config" / "inference" / "router.yml").write_text("models: {}\n", encoding="utf-8")
    # Pre-seed stale dev-repo copies that must be removed so AUR site-packages is never shadowed
    stale_inf_src = (
        sys_home / ".local" / "sandbox" / "local-inference" / ".local" / "share" / "mypai" / "src"
    )
    (stale_inf_src / "mypai").mkdir(parents=True)
    (stale_inf_src / "mypai" / "__init__.py").write_text("# stale\n", encoding="utf-8")
    stale_host_src = sys_home / ".local" / "share" / "mypai" / "src"
    (stale_host_src / "mypai").mkdir(parents=True)
    (stale_host_src / "mypai" / "__init__.py").write_text("# stale\n", encoding="utf-8")
    stale_inf_bin = sys_home / ".local" / "sandbox" / "local-inference" / ".local" / "bin"
    stale_inf_bin.mkdir(parents=True)
    inf_host_bins = (
        "local-router",
        "strata-launcher",
        "kokoro-ctl",
        "sherpa-stt-ctl",
        "local-download",
        "strata-sleep-hook",
    )
    for b in inf_host_bins:
        _make_executable(local_bin / b, "#!/bin/sh\n")
        if b != "strata-sleep-hook":
            _make_executable(stale_inf_bin / b, "#!/bin/sh\n")

    for cmd in inf_raw["hooks"]["host_install"]:
        res = subprocess.run(
            ["/bin/bash", "-euo", "pipefail", "-c", cmd],
            env=sys_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode == 0, f"local-inference hook failed: {cmd}\n{res.stderr}"
    assert (sys_home / ".config" / "mypai" / "inference" / "router.yml").is_file()
    assert not stale_inf_src.exists()
    assert not stale_host_src.exists()
    for b in inf_host_bins:
        assert not (local_bin / b).exists(), f"Stale dev ~/.local/bin/{b} was not cleaned"
        if b != "strata-sleep-hook":
            assert not (stale_inf_bin / b).exists(), f"Stale sandbox bin {b} was not cleaned"
    # Existing mypai wrappers {agy, codex, omp} remain intact
    assert sorted(p.name for p in local_bin.iterdir()) == ["agy", "codex", "omp"]

    # 3. Bash launchers check ${XDG_DATA}/mypai/src before ${REPO_ROOT}/src (matching _bootstrap_src)
    for launcher_name in (
        "board-stage",
        "lifeos-signal-harvest",
        "local-pim",
        "mypai-capture",
        "mypai-hotkey-setup",
    ):
        text = (REPO_ROOT / "bin" / launcher_name).read_text(encoding="utf-8")
        assert '"${XDG_DATA}/mypai/src" "${REPO_ROOT}/src"' in text, (
            f"bin/{launcher_name} must prioritize XDG_DATA/mypai/src before REPO_ROOT/src"
        )

    # 4. Dev-repo mode: missing bun fails fast on web-dist build hook (both host_install and install)
    dev_src = tmp_path / "dev-repo"
    (dev_src / "src" / "webui").mkdir(parents=True)
    dev_home = tmp_path / "dev-home"
    dev_home.mkdir()
    no_bun_bin = tmp_path / "no-bun-bin"
    no_bun_bin.mkdir()
    dev_env = {
        "HOME": str(dev_home),
        "PATH": str(no_bun_bin),
        "LAUNCHER_INSTALL_SOURCE": str(dev_src),
    }
    web_host_hook = next(h for h in host_hooks if "bun is required to build web-dist" in h)
    web_install_hook = next(h for h in install_hooks if "bun is required to build web-dist" in h)
    for hook in (web_host_hook, web_install_hook):
        res = subprocess.run(
            ["/bin/bash", "-c", hook],
            env=dev_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert res.returncode != 0
        assert "bun is required to build web-dist from source" in res.stderr
