"""Unit tests for dual-mode SystemOpsManager (/usr/share/mypai vs dev-repo, Phase 14 T1)."""

from __future__ import annotations

import shutil
from pathlib import Path
from typing import Any

import pytest

from mypai.desktop import system_ops as sysops_mod
from mypai.desktop.system_ops import (
    SystemOpsManager,
    compute_upgrade_digest,
    is_system_upgrade_source,
)

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _make_fake_system_share(tmp_path: Path) -> Path:
    share = tmp_path / "usr-share-mypai"
    manifests = share / "manifests"
    wrappers = share / "wrappers"
    web_dist = share / "web-dist"
    manifests.mkdir(parents=True)
    wrappers.mkdir(parents=True)
    web_dist.mkdir(parents=True)
    for name in ("mypai.yml", "local-inference.yml", "signal.yml", "syncthing.yml"):
        shutil.copy2(REPO_ROOT / name, manifests / name)
    return share


def test_is_system_upgrade_source_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert is_system_upgrade_source(REPO_ROOT) is False
    assert is_system_upgrade_source(Path("/usr/share/mypai")) is True

    share = _make_fake_system_share(tmp_path)
    assert is_system_upgrade_source(share) is True

    monkeypatch.setattr(sysops_mod, "SYSTEM_MYPAI_SHARE_DIR", tmp_path / "alt-share")
    assert is_system_upgrade_source(tmp_path / "alt-share") is True


@pytest.mark.asyncio
async def test_system_package_preflight_skips_git_and_scriptcopy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    share = _make_fake_system_share(tmp_path)
    repo_sctl = REPO_ROOT / "bin" / "sandbox-ctl"
    monkeypatch.setattr(sysops_mod, "_find_host_sandbox_ctl", lambda _src=None: repo_sctl)

    orig_run_cmd = sysops_mod._run_cmd
    seen_argvs: list[list[str]] = []

    async def spy_run_cmd(argv: list[str], **kwargs: Any) -> tuple[int, str, str]:
        seen_argvs.append(list(argv))
        return await orig_run_cmd(argv, **kwargs)

    monkeypatch.setattr(sysops_mod, "_run_cmd", spy_run_cmd)

    mgr = SystemOpsManager(enabled=True, upgrade_source=share)
    pf = await mgr.preflight("upgrade", "mypai")

    assert pf["ok"] is True
    assert pf["valid"] is True
    assert pf["system_package_mode"] is True
    assert pf["run_scriptcopy"] is False
    assert pf["git_status"] == []
    assert pf["highlighted_edits"] == []
    assert "mypai.yml: OK" in pf["validate_output"]
    assert "system-package" in pf["summary"]
    assert "scriptcopy" not in pf["summary"]
    assert all(argv[0] != "git" for argv in seen_argvs), f"Unexpected git call: {seen_argvs}"

    script = mgr._build_detached_upgrade_script(
        target="mypai",
        source_dir=share,
        approval_id="AP-SYS-PKG",
    )
    assert "scriptcopy" not in script
    assert f"install mypai --new-config-from {share / 'manifests'}" in script
    assert "systemctl --user restart mypai.target" in script


@pytest.mark.asyncio
async def test_system_package_digest_detects_manifest_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    share = _make_fake_system_share(tmp_path)
    d1 = await compute_upgrade_digest(share, ("mypai",))
    manifest = share / "manifests" / "mypai.yml"
    manifest.write_text(manifest.read_text(encoding="utf-8") + "\n# touch\n", encoding="utf-8")
    d2 = await compute_upgrade_digest(share, ("mypai",))
    assert d1 != d2

    mgr = SystemOpsManager(enabled=True, upgrade_source=share)
    with pytest.raises(ValueError, match="Upgrade source changed after preflight"):
        await mgr.execute_upgrade("mypai", approval_id="AP-MISMATCH", expected_digest=d1)


@pytest.mark.asyncio
async def test_dev_repo_upgrade_preserves_git_and_scriptcopy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_sctl = REPO_ROOT / "bin" / "sandbox-ctl"
    monkeypatch.setattr(sysops_mod, "_find_host_sandbox_ctl", lambda _src=None: repo_sctl)

    mgr = SystemOpsManager(enabled=True, upgrade_source=REPO_ROOT)
    pf = await mgr.preflight("upgrade", "mypai")
    assert pf["ok"] is True
    assert pf["valid"] is True
    assert pf["system_package_mode"] is False
    assert pf["run_scriptcopy"] is True

    script = mgr._build_detached_upgrade_script(
        target="mypai",
        source_dir=REPO_ROOT,
        approval_id="AP-DEV",
    )
    assert f"{repo_sctl} scriptcopy" in script
    assert f"install mypai --new-config-from {REPO_ROOT}" in script
