"""Unit tests for RoleTokenRegistry, RoleBearerAuthMiddleware, /v1/ui/tickets, and MCP tool surface."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, cast

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.events import UiEventBus
from mypai.gateway.role_auth import (
    ROLE_TOKEN_ENV_VARS,
    CallerIdentity,
    RoleBearerAuthMiddleware,
    RoleTokenRegistry,
    compute_mcp_tool_surface,
    hash_role_token,
    is_cloud_restricted,
)
from mypai.gateway.routes.auth import build_auth_routes
from mypai.gateway.ui_auth import UiAuthManager

TOKENS: dict[str, str] = {
    "admin": "tok-admin-secret-111",
    "admin-cloud": "tok-admin-cloud-secret-112",
    "coordinator": "tok-coord-secret-222",
    "peer": "tok-peer-secret-333",
    "peer-cloud": "tok-peer-cloud-secret-334",
    "limited": "tok-limited-secret-444",
    "dagu-internal": "tok-dagu-secret-555",
    "desktop-bridge": "tok-bridge-secret-666",
}


class _InMemoryRoleTokenDB:
    """In-memory stub mirroring GatewayDatabase principal_role_tokens methods."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.touched: list[str] = []

    async def upsert_role_token(
        self,
        *,
        token_id: str,
        role: str,
        token_sha256: str,
        principal_verified: bool,
        cloud_restricted: bool = False,
        capabilities: list[str] | None = None,
        assigned_to: str = "",
    ) -> dict[str, Any]:
        rec = {
            "token_id": token_id,
            "role": role,
            "token_sha256": token_sha256,
            "principal_verified": principal_verified,
            "cloud_restricted": cloud_restricted,
            "capabilities": list(capabilities or []),
            "assigned_to": assigned_to,
            "revoked_at": None,
        }
        self.rows[token_id] = rec
        return rec

    async def lookup_role_token_by_hash(self, token_sha256: str) -> dict[str, Any] | None:
        for row in self.rows.values():
            if row["token_sha256"] == token_sha256 and row["revoked_at"] is None:
                return dict(row)
        return None

    async def touch_role_token_used(self, token_id: str) -> None:
        self.touched.append(token_id)

    async def revoke_role_token(self, token_id: str) -> bool:
        row = self.rows.get(token_id)
        if row is None or row["revoked_at"] is not None:
            return False
        row["revoked_at"] = datetime.now(timezone.utc)
        return True

    async def ping(self) -> bool:
        return True


def _seeded_registry(*, db: Any = None) -> RoleTokenRegistry:
    env = {
        env_var: TOKENS[token_id.removeprefix("token:")]
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items()
    }
    return RoleTokenRegistry.from_env(env=env, db=db)


def test_registry_seeds_eight_tokens_and_enforces_invariants() -> None:
    reg = _seeded_registry()
    assert len(reg.configured_token_ids) == 8

    for role, raw in TOKENS.items():
        ident = reg.verify_token(raw)
        assert ident is not None
        assert ident.role == role
        assert ident.token_id == f"token:{role}"
        assert ident.principal_verified is (role == "desktop-bridge")
        assert ident.cloud_restricted is (role in ("admin-cloud", "peer-cloud", "limited"))
        entry = reg.get_entry(role)
        assert entry is not None
        assert entry.token_sha256 == hash_role_token(raw)
        # Plaintext token is never stored in the entry
        assert raw not in repr(entry)

    assert reg.verify_token("wrong-token") is None
    assert reg.verify_token("") is None

    # Duplicate token secret across roles must be rejected
    with pytest.raises(ValueError, match="Duplicate token secret"):
        reg.seed_token("peer", TOKENS["admin"])

    # CallerIdentity invariants
    with pytest.raises(ValueError, match="principal_verified"):
        CallerIdentity(token_id="token:admin", role="admin", principal_verified=True)
    with pytest.raises(ValueError, match="principal_verified"):
        CallerIdentity(
            token_id="token:desktop-bridge", role="desktop-bridge", principal_verified=False
        )
    with pytest.raises(ValueError, match="cloud_restricted"):
        CallerIdentity(
            token_id="token:admin-cloud",
            role="admin-cloud",
            principal_verified=False,
            cloud_restricted=False,
        )
    with pytest.raises(ValueError, match="cloud_restricted"):
        CallerIdentity(
            token_id="token:admin",
            role="admin",
            principal_verified=False,
            cloud_restricted=True,
        )


@pytest.mark.asyncio
async def test_registry_db_sync_lookup_revocation_and_tamper_rejection() -> None:
    db = _InMemoryRoleTokenDB()
    reg = _seeded_registry(db=db)
    count = await reg.sync_to_db()
    assert count == 8
    assert len(db.rows) == 8

    # Valid lookup via synced DB records usage
    bridge_id = await reg.verify_token_async(TOKENS["desktop-bridge"])
    assert bridge_id is not None
    assert bridge_id.token_id == "token:desktop-bridge"
    assert bridge_id.principal_verified is True
    assert bridge_id.cloud_restricted is False
    assert "token:desktop-bridge" in db.touched

    # DB revocation takes effect immediately
    assert await db.revoke_role_token("token:peer") is True
    assert await reg.verify_token_async(TOKENS["peer"]) is None

    # Tampered DB row (non-bridge claiming principal_verified=True) fails closed
    db.rows["token:admin"]["principal_verified"] = True
    assert await reg.verify_token_async(TOKENS["admin"]) is None

    # Tampered DB row (cloud token claiming cloud_restricted=False) fails closed
    db.rows["token:admin-cloud"]["cloud_restricted"] = False
    assert await reg.verify_token_async(TOKENS["admin-cloud"]) is None


def _build_middleware_test_app(registry: RoleTokenRegistry) -> TestClient:
    async def echo_state(request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "ok": True,
                "path": request.url.path,
                "caller_role": request.state.caller_role,
                "token_id": request.state.token_id,
                "principal_verified": request.state.principal_verified,
                "cloud_restricted": is_cloud_restricted(request),
                "capabilities": list(request.state.caller_capabilities),
            }
        )

    routes = [
        Route("/health", echo_state, methods=["GET"]),
        Route("/ui", echo_state, methods=["GET"]),
        Route("/ui/overview", echo_state, methods=["GET"]),
        Route("/dagu/api/v1/dags", echo_state, methods=["GET"]),
        Route("/pulse/api/telos", echo_state, methods=["GET"]),
        Route("/v1/overview", echo_state, methods=["GET"]),
        Route("/v1/pim/summary", echo_state, methods=["GET"]),
        Route("/v1/pim/sync", echo_state, methods=["POST"]),
        Route("/v1/pim/mail", echo_state, methods=["GET"]),
        Route("/v1/biofeedback/log", echo_state, methods=["POST"]),
        Route("/v1/informs", echo_state, methods=["POST"]),
        Route("/v1/asks", echo_state, methods=["POST"]),
        Route("/v1/media/models", echo_state, methods=["GET"]),
        Route("/v1/mcp/capabilities", echo_state, methods=["GET"]),
        Route("/v1/board/cards", echo_state, methods=["GET", "POST"]),
        Route("/v1/workflows/read", echo_state, methods=["POST"]),
        Route("/v1/privileged/run", echo_state, methods=["POST"]),
        Route("/v1/system/upgrade", echo_state, methods=["POST"]),
        Route("/v1/system/restart", echo_state, methods=["POST"]),
        Route("/v1/devices/{device_id}/action", echo_state, methods=["POST"]),
        Route("/v1/approvals/{approval_id}/resolve", echo_state, methods=["POST"]),
        Route("/v1/asks/{ask_id}/answer", echo_state, methods=["POST"]),
        Route("/v1/presence/desktop", echo_state, methods=["POST"]),
        Route("/v1/presence/mobile", echo_state, methods=["POST"]),
        Route("/v1/desktop/dismissed", echo_state, methods=["POST"]),
        Route("/v1/ui/tickets", echo_state, methods=["POST"]),
        Route("/internal/board/cards/{card_id}/authorize-stage", echo_state, methods=["POST"]),
        Route("/internal/privileged/run", echo_state, methods=["POST"]),
    ]
    app = Starlette(
        routes=routes,
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    return TestClient(app)


def test_middleware_fail_closed_and_ui_bypass() -> None:
    empty_client = _build_middleware_test_app(RoleTokenRegistry())
    assert empty_client.get("/health").status_code == 200
    assert empty_client.get("/ui/overview").status_code == 200
    assert empty_client.get("/dagu/api/v1/dags").status_code == 200
    assert empty_client.get("/pulse/api/telos").status_code == 200
    assert empty_client.get("/v1/overview").status_code == 503

    client = _build_middleware_test_app(_seeded_registry())
    assert client.get("/v1/overview").status_code == 401
    assert client.get("/v1/overview", headers={"Authorization": "Bearer wrong"}).status_code == 403


def test_middleware_route_access_matrix_and_zero_header_trust() -> None:
    client = _build_middleware_test_app(_seeded_registry())

    def hdr(role: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        out = {"Authorization": f"Bearer {TOKENS[role]}"}
        if extra:
            out.update(extra)
        return out

    # Spoofed X-MyPAI-Peers-Role: admin on non-admin tokens is completely ignored
    r_spoof = client.get(
        "/v1/overview",
        headers=hdr("peer", {"X-MyPAI-Peers-Role": "admin"}),
    )
    assert r_spoof.status_code == 200
    assert r_spoof.json()["caller_role"] == "peer"
    assert r_spoof.json()["token_id"] == "token:peer"
    assert r_spoof.json()["principal_verified"] is False

    # /v1/system/* strictly admin or admin-cloud
    assert client.post("/v1/system/upgrade", headers=hdr("admin")).status_code == 200
    assert client.post("/v1/system/upgrade", headers=hdr("admin-cloud")).status_code == 200
    for denied_role in (
        "coordinator",
        "peer",
        "peer-cloud",
        "limited",
        "dagu-internal",
        "desktop-bridge",
    ):
        r = client.post(
            "/v1/system/upgrade",
            headers=hdr(denied_role, {"X-MyPAI-Peers-Role": "admin"}),
        )
        assert r.status_code == 403, f"Expected 403 for {denied_role} on /v1/system/upgrade"

    # /v1/pim/* denied centrally at middleware for ALL cloud_restricted tokens
    for cloud_role in ("admin-cloud", "peer-cloud", "limited"):
        assert client.get("/v1/pim/summary", headers=hdr(cloud_role)).status_code == 403
        assert client.get("/v1/pim/mail", headers=hdr(cloud_role)).status_code == 403
        assert client.post("/v1/pim/sync", headers=hdr(cloud_role)).status_code == 403
        assert client.post("/v1/biofeedback/log", headers=hdr(cloud_role)).status_code == 403
    for local_role in ("admin", "coordinator", "peer", "dagu-internal", "desktop-bridge"):
        r_pim = client.get("/v1/pim/summary", headers=hdr(local_role))
        assert r_pim.status_code == 200
        assert r_pim.json()["cloud_restricted"] is False

    # GET /v1/overview denied for token:limited; allowed for admin-cloud / peer-cloud with cloud_restricted=True
    assert client.get("/v1/overview", headers=hdr("limited")).status_code == 403
    r_ov_cloud = client.get("/v1/overview", headers=hdr("admin-cloud"))
    assert r_ov_cloud.status_code == 200
    assert r_ov_cloud.json()["cloud_restricted"] is True

    # /internal/* strictly dagu-internal or desktop-bridge
    assert client.post("/internal/privileged/run", headers=hdr("dagu-internal")).status_code == 200
    assert client.post("/internal/privileged/run", headers=hdr("desktop-bridge")).status_code == 200
    for denied_role in ("admin", "admin-cloud", "coordinator", "peer", "peer-cloud", "limited"):
        assert client.post("/internal/privileged/run", headers=hdr(denied_role)).status_code == 403

    # Bridge-only routes strictly desktop-bridge (sole principal_verified=True token)
    bridge_paths = (
        "/v1/approvals/AP-1/resolve",
        "/v1/asks/AK-1/answer",
        "/v1/presence/desktop",
        "/v1/presence/mobile",
        "/v1/desktop/dismissed",
        "/v1/ui/tickets",
    )
    for path in bridge_paths:
        ok_resp = client.post(path, headers=hdr("desktop-bridge"))
        assert ok_resp.status_code == 200
        assert ok_resp.json()["principal_verified"] is True
        assert ok_resp.json()["caller_role"] == "desktop-bridge"
        for denied_role in (
            "admin",
            "admin-cloud",
            "coordinator",
            "peer",
            "peer-cloud",
            "limited",
            "dagu-internal",
        ):
            assert client.post(path, headers=hdr(denied_role)).status_code == 403

    # token:limited allowed minimal inform/ask/media/capabilities, denied workflows/board/priv-run
    assert client.post("/v1/informs", headers=hdr("limited")).status_code == 200
    assert client.post("/v1/asks", headers=hdr("limited")).status_code == 200
    assert client.get("/v1/media/models", headers=hdr("limited")).status_code == 200
    assert client.get("/v1/mcp/capabilities", headers=hdr("limited")).status_code == 200
    assert client.post("/v1/workflows/read", headers=hdr("limited")).status_code == 403
    assert client.post("/v1/privileged/run", headers=hdr("limited")).status_code == 403
    assert client.post("/v1/board/cards", headers=hdr("limited")).status_code == 403


def test_auth_ticket_route_with_role_auth_for_dropdown() -> None:
    cfg = GatewayConfig(ui_password="secret-ui-password")
    db = _InMemoryRoleTokenDB()
    ui_auth = UiAuthManager(db=db, ui_password=cfg.ui_password)
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, object()),
        approvals=cast(Any, object()),
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=None,
        routing=None,
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
    )
    app = Starlette(
        routes=build_auth_routes(ctx),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=_seeded_registry())],
    )
    client = TestClient(app)

    # token:desktop-bridge mints single-use ticket for mypai-console
    r_mint = client.post(
        "/v1/ui/tickets",
        headers={"Authorization": f"Bearer {TOKENS['desktop-bridge']}"},
        json={"next": "/ui#/chat?surface=console"},
    )
    assert r_mint.status_code == 200
    body = r_mint.json()
    assert body["ok"] is True
    assert body["next"] == "/ui#/chat?surface=console"

    # Exchange ticket once -> cookie + redirect; replay -> 401
    r_redeem = client.get(f"/ui/auth?ticket={body['ticket']}", follow_redirects=False)
    assert r_redeem.status_code == 303
    assert r_redeem.headers["location"] == "/ui#/chat?surface=console"
    assert "mypai_ui_session=" in r_redeem.headers.get("set-cookie", "")
    assert (
        client.get(f"/ui/auth?ticket={body['ticket']}", follow_redirects=False).status_code == 401
    )

    # Non-bridge tokens cannot mint tickets
    for role in (
        "admin",
        "admin-cloud",
        "coordinator",
        "peer",
        "peer-cloud",
        "limited",
        "dagu-internal",
    ):
        assert (
            client.post(
                "/v1/ui/tickets",
                headers={"Authorization": f"Bearer {TOKENS[role]}"},
                json={"next": "/ui#/chat?surface=console"},
            ).status_code
            == 403
        )


def test_compute_mcp_tool_surface_role_gating_and_ephemeral() -> None:
    admin = compute_mcp_tool_surface("admin")
    assert admin["cloud_restricted"] is False
    assert admin["can_pim"] is True
    assert admin["can_system_ops"] is True
    assert admin["can_manage_peers"] is True
    assert admin["can_mutate_workflows"] is True
    assert admin["can_privileged_run"] is True
    assert "gateway_system_upgrade" in admin["tools"]
    assert "gateway_system_restart" in admin["tools"]
    assert "desktop_mpris" in admin["tools"]
    assert "privileged_run" in admin["tools"]
    assert "pim_summary" in admin["tools"]
    assert "pim_mail_draft" in admin["tools"]
    assert len(admin["groups"]["pim"]) == 11
    assert admin["denied_tools"] == []

    # admin-cloud has full admin tools EXCEPT zero pim_* tools
    admin_cloud = compute_mcp_tool_surface("admin-cloud")
    assert admin_cloud["cloud_restricted"] is True
    assert admin_cloud["can_pim"] is False
    assert admin_cloud["can_system_ops"] is True
    assert admin_cloud["can_manage_peers"] is True
    assert "gateway_system_upgrade" in admin_cloud["tools"]
    assert admin_cloud["groups"]["pim"] == []
    assert not any(t.startswith("pim_") for t in admin_cloud["tools"])
    assert len(admin_cloud["denied_tools"]) == 11

    coord = compute_mcp_tool_surface("coordinator")
    assert coord["cloud_restricted"] is False
    assert coord["can_pim"] is True
    assert coord["can_system_ops"] is False
    assert coord["can_manage_peers"] is True
    assert coord["can_mutate_workflows"] is True
    assert "gateway_system_upgrade" not in coord["tools"]
    assert "gateway_system_restart" not in coord["tools"]
    assert "start_peer" in coord["tools"]
    assert "dagu_change" in coord["tools"]
    assert "desktop_mpris" in coord["tools"]
    assert "privileged_run" in coord["tools"]
    assert "pim_sync" in coord["tools"]

    peer = compute_mcp_tool_surface("peer")
    assert peer["cloud_restricted"] is False
    assert peer["can_pim"] is True
    assert peer["can_system_ops"] is False
    assert peer["can_manage_peers"] is False
    assert peer["can_mutate_workflows"] is False
    assert peer["can_privileged_run"] is True
    assert "list_peers" in peer["tools"]
    assert "board_list" in peer["tools"]
    assert "privileged_run" in peer["tools"]
    assert "pim_mail_list" in peer["tools"]
    assert "start_peer" not in peer["tools"]
    assert "stop_peer" not in peer["tools"]
    assert "dagu_change" not in peer["tools"]
    assert "gateway_system_upgrade" not in peer["tools"]

    # peer-cloud has peer tools EXCEPT zero pim_* tools
    peer_cloud = compute_mcp_tool_surface("peer-cloud")
    assert peer_cloud["cloud_restricted"] is True
    assert peer_cloud["can_pim"] is False
    assert "list_peers" in peer_cloud["tools"]
    assert "board_list" in peer_cloud["tools"]
    assert peer_cloud["groups"]["pim"] == []
    assert not any(t.startswith("pim_") for t in peer_cloud["tools"])

    limited = compute_mcp_tool_surface("limited")
    assert limited["cloud_restricted"] is True
    assert limited["can_pim"] is False
    assert limited["can_system_ops"] is False
    assert limited["can_manage_peers"] is False
    assert limited["can_mutate_workflows"] is False
    assert limited["can_privileged_run"] is False
    assert "principal_inform" in limited["tools"]
    assert "principal_ask_question" in limited["tools"]
    assert "transcribe_audio" in limited["tools"]
    for forbidden in (
        "dagu_read",
        "dagu_execute",
        "dagu_change",
        "list_peers",
        "send_peer",
        "start_peer",
        "board_create",
        "privileged_run",
        "gateway_system_upgrade",
        "pim_summary",
        "pim_mail_list",
    ):
        assert forbidden not in limited["tools"]

    # ephemeral=True downgrades even admin to minimal inform/ask/media only
    eph_admin = compute_mcp_tool_surface("admin", ephemeral=True)
    assert eph_admin["effective_role"] == "limited"
    assert eph_admin["ephemeral"] is True
    assert eph_admin["cloud_restricted"] is True
    assert eph_admin["can_pim"] is False
    assert eph_admin["tools"] == limited["tools"]
