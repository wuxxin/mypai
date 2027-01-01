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


def test_system_routes_ignore_spoofed_peers_role_header_and_require_role_token(
    tmp_path: Path,
) -> None:
    """POST /v1/system/{upgrade,restart} and /v1/devices/{id}/action trust request.state.caller_role ONLY."""
    from datetime import datetime, timezone
    from typing import cast
    from unittest.mock import AsyncMock

    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.testclient import TestClient

    from mypai.gateway.config import GatewayConfig
    from mypai.gateway.context import GatewayContext
    from mypai.gateway.dagu_proxy import DaguReverseProxy
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.role_auth import (
        ROLE_TOKEN_ENV_VARS,
        RoleBearerAuthMiddleware,
        RoleTokenRegistry,
    )
    from mypai.gateway.routes.system import build_system_routes
    from mypai.gateway.ui_auth import UiAuthManager

    class _StubDB:
        async def ping(self) -> bool:
            return True

    class _StubChannel:
        name = "signal"
        sse_connected = True

    cfg = GatewayConfig()
    cfg.system_ops.allow_agent_requests = True
    ui_auth = UiAuthManager(db=object(), ui_password="pw")

    fake_routing = AsyncMock()
    fake_routing.request_system_op = AsyncMock(
        return_value=(202, {"ok": True, "approval_id": "AP-SYS-ROLE"})
    )
    fake_bridge = AsyncMock()
    fake_bridge.device_action = AsyncMock(
        return_value=(200, {"ok": True, "device_id": "dev1", "detail": "rung"})
    )
    fake_routing.desktop_bridge = fake_bridge

    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, AsyncMock()),
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=None,
        routing=cast(Any, fake_routing),
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
    )

    tokens = {
        "admin": "sys-admin-tok",
        "coordinator": "sys-coord-tok",
        "peer": "sys-peer-tok",
    }
    env = {
        env_var: tokens[token_id.removeprefix("token:")]
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items()
        if token_id.removeprefix("token:") in tokens
    }
    registry = RoleTokenRegistry.from_env(env=env)
    app = Starlette(
        routes=build_system_routes(ctx),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    client = TestClient(app)

    # Spoofed X-MyPAI-Peers-Role: admin with coordinator/peer token is REJECTED on /v1/system/*
    for role in ("coordinator", "peer"):
        r = client.post(
            "/v1/system/upgrade",
            headers={
                "Authorization": f"Bearer {tokens[role]}",
                "X-MyPAI-Peers-Role": "admin",
            },
            json={"target": "mypai"},
        )
        assert r.status_code == 403

    # Real token:admin succeeds WITHOUT any X-MyPAI-Peers-Role header
    r_ok = client.post(
        "/v1/system/upgrade",
        headers={"Authorization": f"Bearer {tokens['admin']}"},
        json={"target": "mypai"},
    )
    assert r_ok.status_code == 202
    r_restart = client.post(
        "/v1/system/restart",
        headers={"Authorization": f"Bearer {tokens['admin']}"},
        json={"unit": "mypai-gateway"},
    )
    assert r_restart.status_code == 202

    # /v1/devices/{id}/action ignores spoofed X-MyPAI-Peers-Role: admin on peer token
    assert (
        client.post(
            "/v1/devices/dev1/action",
            headers={
                "Authorization": f"Bearer {tokens['peer']}",
                "X-MyPAI-Peers-Role": "admin",
            },
            json={"action": "ring"},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/devices/dev1/action",
            headers={"Authorization": f"Bearer {tokens['coordinator']}"},
            json={"action": "ring"},
        ).status_code
        == 200
    )

    # Even without middleware, X-MyPAI-Peers-Role header alone is never trusted (fail-closed)
    bare_app = Starlette(routes=build_system_routes(ctx))
    bare_client = TestClient(bare_app)
    assert (
        bare_client.post(
            "/v1/system/upgrade",
            headers={"X-MyPAI-Peers-Role": "admin"},
            json={"target": "mypai"},
        ).status_code
        == 403
    )


def test_detached_upgrade_and_restart_scripts_wait_health_and_notify_desktop(
    tmp_path: Path,
) -> None:
    mgr = SystemOpsManager(enabled=True, upgrade_source=tmp_path)
    up_script = mgr._build_detached_upgrade_script(
        target="mypai",
        source_dir=tmp_path,
        approval_id="AP-NOTIFY-1",
    )
    assert "notify-send" in up_script
    assert "x-canonical-private-synchronous:mypai-system-ops" in up_script
    assert "wait_gateway_ready" in up_script
    assert "$GW/health" in up_script
    assert "MyPAI Reload Complete" in up_script
    assert "MyPAI Upgrade Failed" in up_script

    rs_script = mgr._build_detached_restart_script("mypai-gateway.service", "AP-NOTIFY-2")
    assert "notify-send" in rs_script
    assert "wait_gateway_ready" in rs_script
    assert "MyPAI Reload Complete" in rs_script
