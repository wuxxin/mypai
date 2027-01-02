"""Integration & contract regression tests for Wave 1B control-plane wiring & cutover."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
import yaml
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig, load_gateway_file
from mypai.gateway.role_auth import (
    RoleTokenRegistry,
    compute_mcp_tool_surface,
    sanitize_child_gateway_env,
)
from mypai.gateway.routes import mcp_bridge

REPO_ROOT = Path(__file__).resolve().parents[2]


class _StubDb:
    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        del limit
        return []


class _StubChannel:
    async def send_message(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"ok": True}


class _StubApprovals:
    async def list_approvals(self, *_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return []


def test_compute_mcp_tool_surface_single_source_of_truth() -> None:
    """mcp_bridge must reuse role_auth.compute_mcp_tool_surface with zero duplicate definitions."""
    assert mcp_bridge.compute_mcp_tool_surface is compute_mcp_tool_surface

    admin_surface = compute_mcp_tool_surface("admin")
    peer_surface = compute_mcp_tool_surface("peer")
    limited_surface = compute_mcp_tool_surface("limited")

    assert admin_surface["role"] == "admin"
    assert admin_surface["tool_count"] == len(admin_surface["tools"])
    assert "gateway_system_upgrade" in admin_surface["tools"]
    assert "gateway_system_upgrade" not in peer_surface["tools"]
    assert "list_peers" in peer_surface["tools"]
    assert "list_peers" not in limited_surface["tools"]
    assert "dagu_change" not in limited_surface["tools"]
    assert "principal_gateway_health" in limited_surface["tools"]


def test_sanitize_child_gateway_env_scrubs_server_secrets_and_scopes_role_token() -> None:
    """Spawned child processes must never inherit MYPAI_TOKEN_* or server-only credentials."""
    parent_env = {
        "PATH": "/usr/bin",
        "MYPAI_TOKEN_ADMIN": "secret-admin",
        "MYPAI_TOKEN_COORDINATOR": "secret-coord",
        "MYPAI_TOKEN_PEER": "secret-peer",
        "MYPAI_TOKEN_LIMITED": "secret-limited",
        "MYPAI_TOKEN_DAGU_INTERNAL": "secret-dagu",
        "MYPAI_TOKEN_DESKTOP_BRIDGE": "secret-bridge",
        "PRINCIPAL_GATEWAY_UI_PASSWORD": "secret-ui-password",
        "DAGU_AUTH_BASIC_PASSWORD": "secret-dagu-password",
        "MYPAI_PULSE_TOKEN": "secret-pulse-token",
        "PULSE_TOKEN": "secret-pulse-token-2",
        "MYPAI_GATEWAY_TOKEN": "stale-token",
    }

    child_peer = sanitize_child_gateway_env(parent_env, role="peer")
    assert child_peer["PATH"] == "/usr/bin"
    assert child_peer["MYPAI_GATEWAY_TOKEN"] == "secret-peer"
    for forbidden in (
        "MYPAI_TOKEN_ADMIN",
        "MYPAI_TOKEN_COORDINATOR",
        "MYPAI_TOKEN_PEER",
        "MYPAI_TOKEN_LIMITED",
        "MYPAI_TOKEN_DAGU_INTERNAL",
        "MYPAI_TOKEN_DESKTOP_BRIDGE",
        "PRINCIPAL_GATEWAY_UI_PASSWORD",
        "DAGU_AUTH_BASIC_PASSWORD",
        "MYPAI_PULSE_TOKEN",
        "PULSE_TOKEN",
    ):
        assert forbidden not in child_peer

    # Coordinator role receives strictly MYPAI_TOKEN_COORDINATOR
    child_coord = sanitize_child_gateway_env(parent_env, role="coordinator")
    assert child_coord["MYPAI_GATEWAY_TOKEN"] == "secret-coord"
    assert "MYPAI_TOKEN_ADMIN" not in child_coord

    # Missing role token removes MYPAI_GATEWAY_TOKEN instead of leaking stale/admin token
    child_missing = sanitize_child_gateway_env(
        {"MYPAI_TOKEN_ADMIN": "secret-admin", "MYPAI_GATEWAY_TOKEN": "secret-admin"},
        role="peer",
    )
    assert "MYPAI_GATEWAY_TOKEN" not in child_missing
    assert "MYPAI_TOKEN_ADMIN" not in child_missing


def test_create_http_app_mounts_wave1_control_plane_and_ignores_spoofed_role_header() -> None:
    """create_http_app wires RoleBearerAuthMiddleware, MCP bridge, workflows, and Pulse routes."""
    cfg = GatewayConfig(
        token_admin="tok-admin",
        token_coordinator="tok-coord",
        token_peer="tok-peer",
        token_limited="tok-limited",
        token_dagu_internal="tok-dagu",
        token_desktop_bridge="tok-bridge",
        ui_password="ui-secret-password",
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        probe_external_overview=False,
    )

    route_paths = {getattr(r, "path", "") for r in app.routes}
    for expected in (
        "/v1/mcp/capabilities",
        "/v1/peers",
        "/v1/media/models",
        "/v1/workflows/dags",
        "/v1/workflows/read",
        "/v1/workflows/change",
        "/v1/workflows/execute",
        "/v1/workflows/watch",
        "/dagu",
        "/dagu/{path:path}",
        "/pulse",
        "/pulse/{path:path}",
    ):
        assert expected in route_paths, f"Missing expected control-plane route: {expected}"

    assert isinstance(app.state.role_tokens, RoleTokenRegistry)

    client = TestClient(app)

    # Unauthenticated request rejected with 401
    assert client.get("/v1/mcp/capabilities").status_code == 401

    # Spoofed X-MyPAI-Peers-Role: admin on limited token is strictly ignored
    r_lim = client.get(
        "/v1/mcp/capabilities",
        headers={
            "Authorization": "Bearer tok-limited",
            "X-MyPAI-Peers-Role": "admin",
        },
    )
    assert r_lim.status_code == 200
    assert r_lim.json()["role"] == "limited"
    assert "gateway_system_upgrade" not in r_lim.json()["tools"]

    # Admin token yields full surface without any role header
    r_adm = client.get(
        "/v1/mcp/capabilities",
        headers={"Authorization": "Bearer tok-admin"},
    )
    assert r_adm.status_code == 200
    assert r_adm.json()["role"] == "admin"
    assert "gateway_system_upgrade" in r_adm.json()["tools"]

    # /pulse/* requires UI cookie (rejects even admin Bearer with 401/302 login redirect)
    r_pulse = client.get(
        "/pulse/health",
        headers={"Authorization": "Bearer tok-admin"},
        follow_redirects=False,
    )
    assert r_pulse.status_code in (401, 302)


def test_repo_gateway_yml_wave1b_schema() -> None:
    """config/gateway.yml exposes agy-ops, lifeos-ops reset/ctx limits, watchdog, and friction flag."""
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")

    assert file_cfg.chat.friction_capture_enabled is False
    assert file_cfg.watchdog.default_turn_timeout_seconds > 0
    assert file_cfg.watchdog.hard_abort_ceiling_seconds is not None
    assert (
        file_cfg.watchdog.hard_abort_ceiling_seconds
        >= file_cfg.watchdog.default_turn_timeout_seconds
    )
    assert file_cfg.watchdog.workflow_idle_stall_seconds > 0
    assert file_cfg.watchdog.alert_cooldown_seconds > 0

    by_name = {s.name: s for s in file_cfg.sessions}
    assert set(by_name) == {"principal-chat", "lifeos-ops", "agy-ops"}

    lifeos = by_name["lifeos-ops"]
    assert lifeos.max_context_tokens == 32000
    assert lifeos.auto_reset_on_caller_change is True
    assert lifeos.turn_timeout_seconds is not None and lifeos.turn_timeout_seconds > 0
    assert (
        lifeos.hard_turn_timeout_seconds is not None
        and lifeos.hard_turn_timeout_seconds >= lifeos.turn_timeout_seconds
    )

    agy = by_name["agy-ops"]
    assert agy.kind == "agent"
    assert agy.enabled is True
    assert agy.socket_path.endswith("mypai/agy-ops/agy-ops.sock")
    assert agy.bin == "headless-agy"
    assert agy.lane == "cloud"
    assert agy.peers_role == "peer"
    assert agy.start == "on_demand"
    assert agy.unload_on_idle == 1800.0
    assert agy.max_context_tokens == 32000
    assert agy.auto_reset_on_caller_change is True
    assert "agent-private" not in str(agy.cwd)
    assert "LIFEOS_CWD" not in str(agy.cwd)


def test_repo_mypai_yml_and_mcp_configs_cutover_invariants() -> None:
    """mypai.yml and harness MCP configs enforce role-bound tokens, confinement, and single mypai-mcp."""
    manifest = yaml.safe_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    general_caps = manifest["general"].get("capabilities", {})
    assert general_caps.get("audio") is False
    assert general_caps.get("dbus") is False

    general_env = manifest["general"].get("env", {})
    general_secrets = manifest["general"].get("secrets", {})
    for forbidden in (
        "PRINCIPAL_GATEWAY_TOKEN",
        "DAGU_AUTH_BASIC_USERNAME",
        "DAGU_AUTH_BASIC_PASSWORD",
    ):
        assert forbidden not in general_env
        assert forbidden not in general_secrets

    services = manifest["services"]
    profiles = manifest["profiles"]

    gw = services["mypai-gateway"]
    gw_caps = gw.get("capabilities", {})
    assert gw_caps.get("audio", general_caps.get("audio")) is False
    assert gw_caps.get("dbus", general_caps.get("dbus")) is False

    gw_env = gw.get("env", {})
    gw_secrets = gw.get("secrets", {})
    assert "DAGU_AUTH_BASIC_USERNAME" in gw_env
    for token_var in (
        "MYPAI_TOKEN_ADMIN",
        "MYPAI_TOKEN_ADMIN_CLOUD",
        "MYPAI_TOKEN_COORDINATOR",
        "MYPAI_TOKEN_PEER",
        "MYPAI_TOKEN_PEER_CLOUD",
        "MYPAI_TOKEN_LIMITED",
        "MYPAI_TOKEN_DAGU_INTERNAL",
        "MYPAI_TOKEN_DESKTOP_BRIDGE",
        "DAGU_AUTH_BASIC_PASSWORD",
    ):
        assert token_var in gw_secrets, f"mypai-gateway missing {token_var} in secrets"

    # Verify exact scoped role tokens on each sandbox/service/helper
    expected_tokens = {
        ("profiles", "antigravity-gui"): "gateway-token-admin-cloud.localhost",
        ("profiles", "local-lifeos"): "gateway-token-admin.localhost",
        ("profiles", "headless-agy"): "gateway-token-peer-cloud.localhost",
        ("services", "mypai-agy-ops"): "gateway-token-peer-cloud.localhost",
        ("services", "mypai-dagu"): "gateway-token-dagu-internal.localhost",
        ("services", "mypai-dagu-local"): "gateway-token-dagu-internal.localhost",
        ("services", "mypai-dagu-cron"): "gateway-token-dagu-internal.localhost",
        ("helpers", "mypai-desktop-bridge"): "gateway-token-desktop-bridge.localhost",
    }
    for (section, name), kpxc_suffix in expected_tokens.items():
        secrets = manifest[section][name].get("secrets", {})
        env = manifest[section][name].get("env", {})
        assert kpxc_suffix in str(secrets.get("MYPAI_GATEWAY_TOKEN", "")), (
            f"{section}.{name} must bind MYPAI_GATEWAY_TOKEN to {kpxc_suffix}"
        )
        assert "PRINCIPAL_GATEWAY_TOKEN" not in env
        assert "PRINCIPAL_GATEWAY_TOKEN" not in secrets
        assert "MYPAI_TOKEN_ADMIN" not in secrets

    # Gateway is the sole PIM secret vault (zero PIM_* passwords in Dagu/agent sandboxes)
    for section, name in (
        ("services", "mypai-dagu"),
        ("services", "mypai-dagu-local"),
        ("services", "mypai-dagu-cron"),
        ("profiles", "local-lifeos"),
        ("profiles", "antigravity-gui"),
        ("profiles", "headless-agy"),
    ):
        secrets = manifest[section][name].get("secrets", {})
        for pim_key in ("PIM_IMAP_PASSWORD", "PIM_CALDAV_PASSWORD", "PIM_CARDDAV_PASSWORD"):
            assert pim_key not in secrets, f"{section}.{name} must not carry {pim_key}"

    # Agent sandboxes must never receive Dagu Basic Auth credentials
    for sandbox_name in ("antigravity-gui", "headless-agy", "local-lifeos"):
        env = profiles[sandbox_name].get("env", {})
        secrets = profiles[sandbox_name].get("secrets", {})
        for dagu_key in (
            "DAGU_AUTH_BASIC_USERNAME",
            "DAGU_AUTH_BASIC_USER",
            "DAGU_AUTH_BASIC_PASSWORD",
        ):
            assert dagu_key not in env
            assert dagu_key not in secrets

    # Both omp and gemini MCP configs must declare ONLY the single 'mypai' server running mypai-mcp
    for rel_path in ("omp/agent/mcp.json", "gemini/config/mcp_config.json"):
        cfg = json.loads((REPO_ROOT / rel_path).read_text(encoding="utf-8"))
        servers = cfg.get("mcpServers", {})
        assert list(servers.keys()) == ["mypai"], f"{rel_path} must declare only 'mypai'"
        cmd = str(servers["mypai"].get("command", ""))
        assert cmd.endswith("mypai-mcp"), f"{rel_path} mypai command must run mypai-mcp"


@pytest.mark.parametrize(
    "legacy_path",
    [
        "bin/principal-mcp",
        "bin/peers-mcp",
        "bin/workflow-mcp",
        "bin/local-tools-mcp",
        "src/mypai/mcp/principal.py",
        "src/mypai/mcp/workflow.py",
        "src/mypai/mcp/local_tools.py",
        "src/mypai/mcp/peers/server.py",
        "src/mypai/mcp/peers/mesh.py",
    ],
)
def test_legacy_mcp_scripts_and_modules_deleted(legacy_path: str) -> None:
    """All superseded 4-server MCP scripts and modules must stay permanently deleted."""
    assert not (REPO_ROOT / legacy_path).exists()
