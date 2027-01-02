"""Unit tests for Milestone 23 Wave 1 Track A (W1-A) security, audit fixes & hygiene."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.routing import Route
from starlette.testclient import TestClient

from mypai.desktop.system_ops import (
    SystemOpsManager,
    _run_cmd,
    build_privileged_command,
    scrub_real_home_paths,
)
from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy, rewrite_dagu_location
from mypai.gateway.events import UiEventBus
from mypai.gateway.media import MediaPipeline
from mypai.gateway.overview import build_overview
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.role_auth import (
    ROLE_TOKEN_ENV_VARS,
    RoleBearerAuthMiddleware,
    RoleTokenRegistry,
)
from mypai.gateway.routes.auth import LoginRateLimiter, build_auth_routes
from mypai.gateway.routes.board import build_board_routes
from mypai.gateway.routes.mcp_bridge import build_mcp_bridge_routes
from mypai.gateway.routes.system import build_system_routes
from mypai.gateway.routes.ui_board import build_ui_board_routes
from mypai.gateway.schemas import PimSummaryResponse, PimUiSnapshotResponse
from mypai.gateway.ui_auth import UiAuthManager
from mypai.media_client import LocalMediaClient
from mypai.omp_mesh import OmpMeshClient, close_stream_writer, write_json_line
from mypai.privileged_profiles import compute_privileged_digest
from tests.unit.test_board import InMemoryBoardDb

TOKENS_8: dict[str, str] = {
    "admin": "w1a-tok-admin",
    "admin-cloud": "w1a-tok-admin-cloud",
    "coordinator": "w1a-tok-coordinator",
    "peer": "w1a-tok-peer",
    "peer-cloud": "w1a-tok-peer-cloud",
    "limited": "w1a-tok-limited",
    "dagu-internal": "w1a-tok-dagu",
    "desktop-bridge": "w1a-tok-bridge",
}


def _registry_8() -> RoleTokenRegistry:
    env = {
        env_var: TOKENS_8[token_id.removeprefix("token:")]
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items()
    }
    return RoleTokenRegistry.from_env(env=env)


def _auth_hdr(role: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {TOKENS_8[role]}"}


class _StubChannel:
    name = "signal"
    sse_connected = True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        del attachment
        return b"RIFF\x00\x00\x00\x00WAVEfmt "

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        del text, kwargs
        return OutboundResult(sent_ts=1, channel="signal")


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [
            {
                "id": "AP-pub",
                "status": "pending",
                "risk": "normal",
                "source": "dagu:build-cloud",
                "title": "Public build approval",
                "summary": "Safe summary",
            },
            {
                "id": "AP-priv",
                "status": "pending",
                "risk": "normal",
                "source": "session:lifeos-ops",
                "title": "Private LifeOS approval",
                "summary": "Touches ~/agent-private/lifeos/USER/profile.md",
            },
        ]

    async def list_approvals(self) -> list[dict[str, Any]]:
        return await self.list_open_approvals()


class _StubInforms:
    async def list_informs(self, limit: int = 50) -> list[dict[str, Any]]:
        del limit
        return [
            {
                "id": "IN-pub",
                "source": "dagu:verify-cloud",
                "title": "Cloud verify ok",
                "body": "All tests passed",
                "read_at": None,
                "delivery_status": "delivered",
            },
            {
                "id": "IN-priv",
                "source": "pim",
                "title": "Unread email from Alice",
                "body": "Private mail details",
                "read_at": None,
                "delivery_status": "delivered",
            },
        ]

    async def is_work_complete_enabled(self) -> bool:
        return True


class _StubPim:
    def summary(self) -> PimSummaryResponse:
        return PimSummaryResponse(
            configured=True,
            today_event_count=3,
            upcoming_event_count=5,
            unread_count=12,
            contacts_count=42,
            in_meeting=True,
        )

    def ui_snapshot(self) -> PimUiSnapshotResponse:
        return PimUiSnapshotResponse(configured=True, in_meeting=True)


class _StubSessions:
    def status(self) -> list[dict[str, Any]]:
        return [
            {
                "name": "principal-chat",
                "kind": "chat",
                "enabled": True,
                "state": "idle",
                "busy": False,
                "pid": 40001,
                "cwd": "/home/wuxxin/agent-private/lifeos",
                "lane": "local",
                "backend": "omp-rpc",
                "session_title": "Private medical notes",
                "last_message": "Secret chat preview",
                "turn_count": 7,
            },
            {
                "name": "lifeos-ops",
                "kind": "agent",
                "enabled": True,
                "state": "idle",
                "busy": False,
                "pid": 40002,
                "cwd": "/home/wuxxin/agent-private/lifeos",
                "lane": "local",
                "backend": "omp-rpc",
                "turn_count": 2,
            },
            {
                "name": "agy-ops",
                "kind": "agent",
                "enabled": True,
                "state": "idle",
                "busy": False,
                "pid": 40003,
                "cwd": "/home/wuxxin/agent-shared/code/mypai",
                "lane": "cloud",
                "backend": "headless-agy",
                "turn_count": 4,
            },
        ]


# ---------------------------------------------------------------------------
# 1. DaguReverseProxy Location header confinement
# ---------------------------------------------------------------------------
def test_rewrite_dagu_location_confines_redirects_under_dagu() -> None:
    origin = "http://127.0.0.1:22080"
    assert (
        rewrite_dagu_location("/dagu/dags/morning", upstream_origin=origin) == "/dagu/dags/morning"
    )
    assert (
        rewrite_dagu_location("/dags/morning?tab=1", upstream_origin=origin)
        == "/dagu/dags/morning?tab=1"
    )
    assert (
        rewrite_dagu_location("http://127.0.0.1:22080/dagu/runs/1?x=2", upstream_origin=origin)
        == "/dagu/runs/1?x=2"
    )
    assert (
        rewrite_dagu_location("http://127.0.0.1:22080/login", upstream_origin=origin)
        == "/dagu/login"
    )
    # External, scheme-relative, javascript, traversal, and header-injection attempts confined to /dagu
    for malicious in (
        "https://evil.example/phish",
        "//evil.example/phish",
        "javascript:alert(1)",
        "/dagu/../ui/login",
        "../../etc/passwd",
        "/dagu/ok\r\nX-Injected: 1",
        "http://127.0.0.1:22080@evil.example/x",
        "\\evil.example",
    ):
        assert rewrite_dagu_location(malicious, upstream_origin=origin) == "/dagu", malicious


def test_dagu_proxy_rewrites_upstream_location_header() -> None:
    cfg = GatewayConfig(
        dagu_base_url="http://127.0.0.1:22080",
        ui_password="secret-pw",
    )

    class _SessDb:
        def __init__(self) -> None:
            self.rows: dict[str, dict[str, Any]] = {}

        async def create_ui_session(self, **kw: Any) -> None:
            self.rows[kw["session_hash"]] = dict(kw)

        async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
            return self.rows.get(session_hash)

    db = _SessDb()
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password="secret-pw")

    def upstream_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302,
            headers={"Location": "https://attacker.example/steal-session"},
        )

    proxy = DaguReverseProxy(cfg, ui_auth, transport=httpx.MockTransport(upstream_handler))
    app = Starlette(routes=[Route("/dagu/{path:path}", proxy.handle, methods=["GET"])])
    client = TestClient(app)

    raw_tok, _sess = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(cfg.ui.cookie_name, raw_tok)
    resp = client.get(
        "/dagu/runs",
        follow_redirects=False,
    )
    assert resp.status_code == 302
    assert resp.headers["location"] == "/dagu"


# ---------------------------------------------------------------------------
# 2. POST /ui/login brute-force backoff (5 failures -> 30s lockout / 429)
# ---------------------------------------------------------------------------
def test_ui_login_brute_force_backoff_5_failures_30s_lockout() -> None:
    now = [1000.0]
    limiter = LoginRateLimiter(max_failures=5, lockout_seconds=30.0, clock=lambda: now[0])

    class _SessDb:
        async def insert_ui_session(self, **kw: Any) -> None:
            del kw

        async def insert_gateway_event(self, **kw: Any) -> None:
            del kw

    cfg = GatewayConfig(ui_password="correct-password")
    ui_auth = UiAuthManager(db=cast(Any, _SessDb()), ui_password="correct-password")
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, _SessDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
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
    app = Starlette(routes=build_auth_routes(ctx, login_limiter=limiter))
    client = TestClient(app)

    # First 4 failures return 401
    for attempt in range(4):
        r = client.post(
            "/ui/login",
            json={"username": cfg.ui.username, "password": f"wrong-{attempt}"},
        )
        assert r.status_code == 401

    # 5th failure triggers 30s lockout -> 429 + Retry-After
    r5 = client.post(
        "/ui/login",
        json={"username": cfg.ui.username, "password": "wrong-4"},
    )
    assert r5.status_code == 429
    assert int(r5.headers["retry-after"]) == 30

    # Even correct credentials are rejected with 429 while locked out
    now[0] += 10.0
    r_locked = client.post(
        "/ui/login",
        json={"username": cfg.ui.username, "password": "correct-password"},
    )
    assert r_locked.status_code == 429
    assert int(r_locked.headers["retry-after"]) == 20

    # After 30s lockout expires, valid login succeeds and resets failure count
    now[0] += 21.0
    r_ok = client.post(
        "/ui/login",
        json={"username": cfg.ui.username, "password": "correct-password"},
    )
    assert r_ok.status_code == 200
    assert r_ok.json()["ok"] is True


# ---------------------------------------------------------------------------
# 3. Overview redaction for cloud_restricted tokens + Board cloud isolation & shared UI handlers
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_build_overview_redacts_private_data_for_cloud_restricted(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
        )
    )
    db = InMemoryBoardDb()
    board = BoardService(cfg, db, event_bus=UiEventBus())
    await board.create_card(
        BoardCardCreateRequest(
            title="Private LifeOS task",
            description="Private notes",
            privacy_scope="private_required",
            status="ideas",
        ),
        actor="principal",
    )
    await board.create_card(
        BoardCardCreateRequest(
            title="Public UI tweak",
            description="Safe CSS fix",
            privacy_scope="non_private",
            status="ideas",
        ),
        actor="principal",
    )

    sessions = _StubSessions()
    ov_local = await build_overview(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        informs=cast(Any, _StubInforms()),
        sessions=cast(Any, sessions),
        pim=_StubPim(),
        started_at=datetime.now(timezone.utc),
        probe_external=False,
        cloud_restricted=False,
    )
    assert ov_local["cloud_restricted"] is False
    assert len(ov_local["board"]["cards"]) == 2
    assert ov_local["pim"]["unread_count"] == 12
    assert ov_local["chat"].get("last_message") == "Secret chat preview"
    by_id_local = {a["id"]: a for a in ov_local["agents"]}
    assert by_id_local["session:agy-ops"]["llm"] == "cloud"
    assert by_id_local["session:lifeos-ops"]["llm"] == "local"

    ov_cloud = await build_overview(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        informs=cast(Any, _StubInforms()),
        sessions=cast(Any, sessions),
        pim=_StubPim(),
        started_at=datetime.now(timezone.utc),
        probe_external=False,
        cloud_restricted=True,
    )
    assert ov_cloud["cloud_restricted"] is True
    # Only non_private card survives
    assert [c["title"] for c in ov_cloud["board"]["cards"]] == ["Public UI tweak"]
    assert ov_cloud["board"]["counts"]["ideas"] == 1
    # Chat previews stripped
    assert "last_message" not in ov_cloud["chat"]
    assert "session_title" not in ov_cloud["chat"]
    assert ov_cloud["chat"]["redacted"] is True
    # PIM suppressed
    assert ov_cloud["pim"]["configured"] is False
    assert ov_cloud["pim"]["unread_count"] == 0
    # Private informs/approvals filtered out
    assert [it["id"] for it in ov_cloud["informs"]] == ["IN-pub"]
    assert [ap["id"] for ap in ov_cloud["approvals"]] == ["AP-pub"]
    # Private agent CWD & session title redacted
    by_id_cloud = {a["id"]: a for a in ov_cloud["agents"]}
    assert by_id_cloud["session:principal-chat"]["cwd"] is None
    assert by_id_cloud["session:principal-chat"]["session_title"] is None


def test_board_cloud_restricted_isolation_and_shared_ui_board_cookie_only(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        ui_password="pw",
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
        ),
    )
    db = InMemoryBoardDb()
    bus = UiEventBus()
    board = BoardService(cfg, db, event_bus=bus)
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password="pw")
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=cast(Any, _StubSessions()),
        presence=PrincipalPresenceState(cfg.presence),
        routing=None,
        workflows=None,
        media=None,
        event_bus=bus,
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
        probe_external_overview=False,
        board=board,
    )
    app = Starlette(
        routes=[
            *build_board_routes(ctx),
            *build_ui_board_routes(ctx),
            *build_system_routes(ctx),
        ],
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=_registry_8())],
    )
    client = TestClient(app)

    # Local admin creates one private_required card and one non_private card
    r_priv = client.post(
        "/v1/board/cards",
        headers=_auth_hdr("admin"),
        json={
            "title": "Private card",
            "description": "Secret LifeOS card",
            "privacy_scope": "private_required",
        },
    )
    assert r_priv.status_code == 201
    priv_id = r_priv.json()["card"]["id"]

    r_pub = client.post(
        "/v1/board/cards",
        headers=_auth_hdr("admin"),
        json={
            "title": "Public card",
            "description": "Non-private card",
            "privacy_scope": "non_private",
        },
    )
    assert r_pub.status_code == 201
    pub_id = r_pub.json()["card"]["id"]

    # Cloud-restricted tokens see ONLY non_private cards on GET /v1/board/cards
    for cloud_role in ("admin-cloud", "peer-cloud"):
        r_list = client.get("/v1/board/cards", headers=_auth_hdr(cloud_role))
        assert r_list.status_code == 200
        assert [c["id"] for c in r_list.json()["cards"]] == [pub_id]

        # Explicit private_required query -> 403
        assert (
            client.get(
                "/v1/board/cards?privacy_scope=private_required", headers=_auth_hdr(cloud_role)
            ).status_code
            == 403
        )
        # Detail, patch, delete, plan, artifacts, run on private card -> 403
        assert (
            client.get(f"/v1/board/cards/{priv_id}", headers=_auth_hdr(cloud_role)).status_code
            == 403
        )
        assert (
            client.patch(
                f"/v1/board/cards/{priv_id}",
                headers=_auth_hdr(cloud_role),
                json={"title": "Hacked"},
            ).status_code
            == 403
        )
        assert (
            client.delete(f"/v1/board/cards/{priv_id}", headers=_auth_hdr(cloud_role)).status_code
            == 403
        )
        assert (
            client.get(f"/v1/board/cards/{priv_id}/plan", headers=_auth_hdr(cloud_role)).status_code
            == 403
        )
        # Creating a private_required card with a cloud token -> 403
        assert (
            client.post(
                "/v1/board/cards",
                headers=_auth_hdr(cloud_role),
                json={
                    "title": "Forbidden private",
                    "description": "Nope",
                    "privacy_scope": "private_required",
                },
            ).status_code
            == 403
        )
        # Non-private card remains accessible to cloud tokens
        assert (
            client.get(f"/v1/board/cards/{pub_id}", headers=_auth_hdr(cloud_role)).status_code
            == 200
        )

    # /v1/overview returns redacted payload for admin-cloud and 403 for token:limited
    assert client.get("/v1/overview", headers=_auth_hdr("limited")).status_code == 403
    r_ov = client.get("/v1/overview", headers=_auth_hdr("admin-cloud"))
    assert r_ov.status_code == 200
    assert r_ov.json()["cloud_restricted"] is True
    assert [c["id"] for c in r_ov.json()["board"]["cards"]] == [pub_id]

    # /ui/board/* remains strictly cookie-only (rejects Bearer token with 401)
    assert client.get("/ui/board/cards", headers=_auth_hdr("admin")).status_code == 401


# ---------------------------------------------------------------------------
# 4. mcp_bridge: list_peers lane fix & 8-token /v1/mcp/capabilities
# ---------------------------------------------------------------------------
def test_mcp_bridge_capabilities_8_token_and_list_peers_lane_mapping(tmp_path: Path) -> None:
    cfg = GatewayConfig(omp_daemon_dir=tmp_path / "missing-daemon")
    ui_auth = UiAuthManager(db=object(), ui_password="pw")
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, InMemoryBoardDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=cast(Any, _StubSessions()),
        presence=None,
        routing=None,
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
        probe_external_overview=False,
    )
    app = Starlette(
        routes=build_mcp_bridge_routes(ctx),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=_registry_8())],
    )
    client = TestClient(app)

    # 8-token capabilities: local admin includes 11 pim_* tools; admin-cloud & peer-cloud exclude them
    r_admin = client.get("/v1/mcp/capabilities", headers=_auth_hdr("admin"))
    assert r_admin.status_code == 200
    assert r_admin.json()["cloud_restricted"] is False
    assert r_admin.json()["can_pim"] is True
    assert "pim_mail_draft" in r_admin.json()["tools"]

    r_ac = client.get("/v1/mcp/capabilities", headers=_auth_hdr("admin-cloud"))
    assert r_ac.status_code == 200
    assert r_ac.json()["role"] == "admin-cloud"
    assert r_ac.json()["cloud_restricted"] is True
    assert r_ac.json()["can_pim"] is False
    assert "gateway_system_upgrade" in r_ac.json()["tools"]
    assert not any(t.startswith("pim_") for t in r_ac.json()["tools"])

    r_pc = client.get("/v1/mcp/capabilities", headers=_auth_hdr("peer-cloud"))
    assert r_pc.status_code == 200
    assert r_pc.json()["role"] == "peer-cloud"
    assert r_pc.json()["cloud_restricted"] is True
    assert "list_peers" in r_pc.json()["tools"]
    assert not any(t.startswith("pim_") for t in r_pc.json()["tools"])

    # list_peers accurately maps session:agy-ops -> llm="cloud", meta.lane="cloud"
    r_peers = client.get("/v1/peers", headers=_auth_hdr("admin-cloud"))
    assert r_peers.status_code == 200
    by_id = {a["id"]: a for a in r_peers.json()["agents"]}
    assert by_id["session:agy-ops"]["llm"] == "cloud"
    assert by_id["session:agy-ops"]["lane"] == "cloud"
    assert by_id["session:agy-ops"]["meta"]["lane"] == "cloud"
    assert by_id["session:agy-ops"]["meta"]["backend"] == "headless-agy"
    assert by_id["session:lifeos-ops"]["llm"] == "local"
    assert by_id["session:lifeos-ops"]["meta"]["lane"] == "local"


# ---------------------------------------------------------------------------
# 5. omp_mesh disconnect recovery (post-receipt reconnect preserving reply waiter)
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_omp_mesh_recovers_after_post_receipt_disconnect_and_receives_reply(
    tmp_path: Path,
) -> None:
    daemon_dir = tmp_path / "mesh-recover"
    daemon_dir.mkdir()
    (daemon_dir / "token").write_text("tok-recover\n", encoding="utf-8")
    sock_path = daemon_dir / "daemon.sock"
    conn_count = 0

    async def _handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal conn_count
        conn_count += 1
        cid = conn_count
        try:
            await reader.readline()  # hello
            await write_json_line(writer, {"v": 1, "daemon": {"pid": 70000 + cid}})
            attach = json.loads((await reader.readline()).decode("utf-8"))
            await write_json_line(writer, {"id": attach["id"], "ok": True})
            await write_json_line(
                writer,
                {"t": "roster", "peers": [{"pid": 88001, "title": "target-omp"}]},
            )
            if cid == 2:
                # Second connection immediately delivers the delayed reply from pid:88001
                await asyncio.sleep(0.02)
                await write_json_line(
                    writer,
                    {
                        "t": "deliver",
                        "id": "del-after-reconnect",
                        "fromPid": 88001,
                        "from": "88001",
                        "to": "gw",
                        "body": "recovered reply!",
                    },
                )
            while True:
                raw = await reader.readline()
                if not raw:
                    break
                msg = json.loads(raw.decode("utf-8"))
                if msg.get("t") == "send":
                    # Confirm delivery receipt, then abruptly drop the socket!
                    await write_json_line(
                        writer,
                        {
                            "t": "receipt",
                            "id": msg["id"],
                            "receipt": {"to": msg["to"], "outcome": "delivered"},
                        },
                    )
                    return
        finally:
            await close_stream_writer(writer)

    srv = await asyncio.start_unix_server(_handler, path=str(sock_path))
    client = OmpMeshClient(daemon_dir=daemon_dir, title="gw", my_pid=12345)
    try:
        res = await client.send(to_pid=88001, body="hello", wait_reply=True, timeout_s=3.0)
        assert res["status"] == "delivered"
        assert res["text"] == "recovered reply!"
        assert res["matched_via"] == "exact_pid"
        assert res["mesh_reconnected"] is True
        assert conn_count >= 2
    finally:
        await client.close()
        srv.close()
        await srv.wait_closed()


# ---------------------------------------------------------------------------
# 6. system_ops: start_new_session + os.killpg on timeout & hotrun-omp-real-home
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_system_ops_run_cmd_uses_new_session_and_killpg_on_timeout(tmp_path: Path) -> None:
    child_pid_file = tmp_path / "grandchild.pid"
    # Spawn a shell that backgrounds a sleep child and records its PID
    script = f"sleep 30 &\necho $! > {child_pid_file}\nwait\n"
    rc, _out, err = await _run_cmd(["/bin/bash", "-c", script], timeout=0.35)
    assert rc == 124
    assert "timed out" in err.lower()
    await asyncio.sleep(0.1)
    if child_pid_file.is_file():
        gpid = int(child_pid_file.read_text(encoding="utf-8").strip())
        # Process group kill must have killed the grandchild too
        with pytest.raises(ProcessLookupError):
            os.kill(gpid, 0)


@pytest.mark.asyncio
async def test_hotrun_omp_real_home_profile_validation_toctou_and_scrubbing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec, cmd_argv, mounts, workdir = build_privileged_command(
        "hotrun-omp-real-home",
        ["--title", "zfs-inventory", "--timeout", "900"],
    )
    assert spec.name == "hotrun-omp-real-home"
    assert spec.execution_mode == "hotrun_detached"
    assert spec.secret_keys == ()
    assert "--mode=rpc" in cmd_argv
    assert "llama.cpp/chat:medium" in cmd_argv
    assert "--title" in cmd_argv and "zfs-inventory" in cmd_argv
    assert mounts == []
    assert workdir is None

    # Disallowed flags & kpxc:// injection rejected
    with pytest.raises(ValueError, match="not allowed"):
        build_privileged_command("hotrun-omp-real-home", ["--shell", "/bin/sh"])
    with pytest.raises(ValueError, match="kpxc://"):
        build_privileged_command("hotrun-omp-real-home", ["--title", "kpxc://mypai/a"])

    # Scrub real $HOME filenames
    home = str(Path.home())
    scrubbed = scrub_real_home_paths(
        f"error reading {home}/private/taxes.pdf and ~/real_home/secret.txt"
    )
    assert "taxes.pdf" not in scrubbed
    assert "secret.txt" not in scrubbed

    # Execute dispatches detached systemd-run -> sandbox-ctl hotrun --all-access
    seen_cmd: list[str] = []

    async def _fake_run_cmd(argv: list[str], **_kwargs: Any) -> tuple[int, str, str]:
        seen_cmd.extend(argv)
        return 0, "", ""

    fake_sctl = tmp_path / "sandbox-ctl"
    fake_sctl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    fake_sctl.chmod(0o755)
    monkeypatch.setattr("mypai.desktop.system_ops._run_cmd", _fake_run_cmd)
    monkeypatch.setattr(
        "mypai.desktop.system_ops._find_host_sandbox_ctl", lambda _src=None: fake_sctl
    )

    mgr = SystemOpsManager(enabled=True)
    args = ["--title", "storage-audit"]
    digest = compute_privileged_digest("hotrun-omp-real-home", args)
    res = await mgr.execute_privileged_profile(
        profile="hotrun-omp-real-home",
        args=args,
        expected_digest=digest,
        approval_id="AP-HOTRUN-1",
    )
    assert res["ok"] is True
    assert res["profile"] == "hotrun-omp-real-home"
    assert "hotrun" in seen_cmd
    assert "--all-access" in seen_cmd
    assert "local-lifeos" in seen_cmd
    assert "--setenv=MYPAI_LOCAL_ONLY=1" in seen_cmd
    assert res["transient_unit"].startswith("mypai-hotrun-omp-")
    assert "daemon.sock" in res["stdout"]
    assert str(Path.home()) not in res["stdout"]


# ---------------------------------------------------------------------------
# 7. Consolidated media_client + gateway/media.py + xberg killpg on timeout
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_gateway_media_delegates_to_shared_media_client_with_call_id(tmp_path: Path) -> None:
    seen_headers: list[tuple[str, str | None]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append((request.url.path, request.headers.get("x-mypai-call-id")))
        if request.url.path.endswith("/audio/dictations"):
            return httpx.Response(
                200, json={"text": "hello world", "raw_text": "hello world", "duration_s": 1.2}
            )
        if request.url.path.endswith("/audio/speech"):
            return httpx.Response(200, content=b"ID3-fake-mp3")
        return httpx.Response(404)

    cfg = GatewayConfig(inbox_dir=tmp_path / "inbox", router_base_url="http://mock:21080/v1")
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        pipeline = MediaPipeline(cfg, None, http_client=http_client)
        assert isinstance(pipeline.media_client, LocalMediaClient)

        stt = await pipeline.transcribe_voice_note(
            cast(Any, _StubChannel()),
            InboundAttachment(attachment_id="a1", content_type="audio/wav", filename="m.wav"),
            envelope_ts=100,
            call_id="CL-stt-test-1",
        )
        assert stt.ok is True
        assert stt.raw_text == "hello world"

        tts_path = await pipeline.synthesize_tts(
            "Hello from TTS",
            response_format="mp3",
            call_id="CL-tts-test-2",
        )
        assert tts_path.is_file()
        assert tts_path.read_bytes() == b"ID3-fake-mp3"
        tts_path.unlink(missing_ok=True)

    assert seen_headers == [
        ("/v1/audio/dictations", "CL-stt-test-1"),
        ("/v1/audio/speech", "CL-tts-test-2"),
    ]


@pytest.mark.asyncio
async def test_media_client_xberg_timeout_kills_process_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = tmp_path / "sample.txt"
    doc.write_text("hello", encoding="utf-8")
    gpid_file = tmp_path / "xberg-child.pid"
    fake_xberg = tmp_path / "fake-xberg"
    fake_xberg.write_text(
        f"#!/bin/bash\nsleep 30 &\necho $! > {gpid_file}\nwait\n",
        encoding="utf-8",
    )
    fake_xberg.chmod(0o755)
    monkeypatch.setenv("XBERG_BIN", str(fake_xberg))

    client = LocalMediaClient(timeout_seconds=0.35)
    with pytest.raises(RuntimeError, match="xberg timed out"):
        await client.extract_document(str(doc))

    await asyncio.sleep(0.1)
    if gpid_file.is_file():
        gpid = int(gpid_file.read_text(encoding="utf-8").strip())
        with pytest.raises(ProcessLookupError):
            os.kill(gpid, 0)
