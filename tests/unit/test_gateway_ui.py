"""Unit tests for Phase 13 server-gated login, /ui/session, Svelte SPA static serving, capture & device actions."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway import overview
from mypai.gateway.api import create_http_app
from mypai.gateway.board import BoardError, BoardService, validate_board_artifact_dir
from mypai.gateway.board_schemas import BoardCardCreateRequest, BoardStageCompleteRequest
from mypai.gateway.config import BoardConfig, GatewayConfig, UiConfig
from mypai.gateway.context import UI_LOGIN_CSP, UI_SPA_CSP
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.schemas import DeviceActionResponse, UiCaptureResponse, UiSessionResponse
from mypai.gateway.ui_login import render_login_page
from tests.unit.gateway_stubs import StubChatController


class _FakeChannel:
    name = "signal"
    sse_connected = True


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


class _FakeInforms:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = [
            {
                "id": "IN-019b0000-0000-7000-8000-00000000aa01",
                "tier": "info",
                "title": "Unread 1",
                "body": "Needs attention",
                "source": "worker",
                "delivery_status": "delivered",
                "read_at": None,
                "created_at": "2026-12-17T20:00:00Z",
            },
            {
                "id": "IN-019b0000-0000-7000-8000-00000000bb02",
                "tier": "work_complete",
                "title": "Unread 2",
                "body": "Job finished",
                "source": "workflow:daily-digest",
                "delivery_status": "delivered",
                "read_at": None,
                "created_at": "2026-12-17T20:05:00Z",
            },
        ]

    async def list_informs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return self.items[:limit]

    async def is_work_complete_enabled(self) -> bool:
        return True

    async def mark_read(
        self,
        inform_id: str,
        *,
        read_channel: str,
        actor: str,
        record_presence: bool = True,
        silent: bool = False,
    ) -> dict[str, Any] | None:
        del actor, record_presence, silent
        for item in self.items:
            if item["id"] == inform_id:
                item["read_at"] = "2026-12-17T20:10:00Z"
                item["read_channel"] = read_channel
                return item
        return None


class _FakeDb:
    def __init__(self) -> None:
        self.evidence_packs: dict[str, dict[str, Any]] = {}
        self.cards: dict[str, dict[str, Any]] = {}

    async def ping(self) -> bool:
        return True

    async def get_board_card(self, card_id: str) -> dict[str, Any] | None:
        return self.cards.get(card_id)

    async def get_board_evidence_pack(self, pack_id: str) -> dict[str, Any] | None:
        return self.evidence_packs.get(pack_id)

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return []


class _StubDesktopBridge:
    def __init__(self) -> None:
        self.capture_calls: int = 0
        self.capture_result: tuple[int, dict[str, Any]] = (
            200,
            {
                "ok": True,
                "attachment_id": "AT-019b0000-0000-7000-8000-00000000cafe",
                "filename": "screenshot.png",
                "mime_type": "image/png",
                "size_bytes": 4096,
            },
        )
        self.device_calls: list[dict[str, Any]] = []
        self.device_result: tuple[int, dict[str, Any]] = (
            200,
            {
                "ok": True,
                "device_id": "phone123",
                "action": "ping",
                "detail": "Dispatched ping to Pixel",
            },
        )

    async def capture_screen(self, *, timeout: float = 130.0) -> tuple[int, dict[str, Any]]:
        self.capture_calls += 1
        return self.capture_result

    async def device_action(
        self,
        device_id: str,
        *,
        action: str,
        url: str | None = None,
        text: str | None = None,
        file_path: str | None = None,
        attachment_id: str | None = None,
        timeout: float = 10.0,
    ) -> tuple[int, dict[str, Any]]:
        self.device_calls.append(
            {
                "device_id": device_id,
                "action": action,
                "url": url,
                "text": text,
                "file_path": file_path,
                "attachment_id": attachment_id,
            }
        )
        return self.device_result


def _make_spa_dist(dist_dir: Path) -> None:
    assets_dir = dist_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    (dist_dir / "index.html").write_text(
        "<!doctype html><html><head><title>MyPAI SPA</title></head>"
        '<body><div id="app"></div><script type="module" src="/ui/assets/index-abc123.js"></script></body></html>',
        encoding="utf-8",
    )
    (assets_dir / "index-abc123.js").write_text("console.log('spa');\n", encoding="utf-8")
    (assets_dir / "index-abc123.css").write_text("body{color:#fff}\n", encoding="utf-8")
    (assets_dir / "secret.html").write_text("<p>not allowed</p>", encoding="utf-8")


def _make_app_client(
    *,
    dist_dir: Path,
    informs: _FakeInforms | None = None,
    db: _FakeDb | None = None,
    bridge: _StubDesktopBridge | None = None,
    board_cfg: BoardConfig | None = None,
) -> tuple[TestClient, _StubDesktopBridge]:
    cfg = GatewayConfig(
        token_peer="secret-bearer",
        token_coordinator="coord-bearer",
        ui_password="ui-secret-password",
        ui=UiConfig(enabled=True, dist_dir=dist_dir),
        board=board_cfg or BoardConfig(),
    )
    pres = PrincipalPresenceState(cfg.presence)
    stub_bridge = bridge or _StubDesktopBridge()
    routing = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, _FakeChannel()),
        cast(Any, _FakeApprovals()),
        None,
        pres,
        desktop_bridge=cast(Any, stub_bridge),
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db or _FakeDb()),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        informs=cast(Any, informs or _FakeInforms()),
        chat=StubChatController(),
        presence=pres,
        routing=routing,
        probe_external_overview=False,
    )
    return TestClient(app), stub_bridge


def test_legacy_ui_assets_purged_and_login_has_zero_scripts() -> None:
    gateway_dir = Path(overview.__file__).resolve().parent
    assert not (gateway_dir / "ui_assets.py").exists()
    assert not (gateway_dir / "ui_assets").exists()
    assert not hasattr(overview, "render_control_plane_html")
    assert not hasattr(overview, "render_login_html")

    html = render_login_page(error="Bad <script>alert(1)</script>", next_path="/ui/app/board")
    assert "<script" not in html.lower()
    assert 'name="csrf-token"' not in html.lower()
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html
    assert 'autocomplete="username"' in html
    assert 'autocomplete="current-password"' in html


def test_server_gated_login_session_and_spa_static_serving(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dist_dir = tmp_path / "web-dist"
    client, _bridge = _make_app_client(dist_dir=dist_dir)

    # Unauthenticated HTML request to /ui redirects 303 to /ui/login?next=%2Fui
    r_unauth_html = client.get(
        "/ui",
        headers={"Accept": "text/html"},
        follow_redirects=False,
    )
    assert r_unauth_html.status_code == 303
    assert r_unauth_html.headers["location"] == "/ui/login?next=%2Fui"

    # Unauthenticated API requests & assets MUST return 401 (never ship SPA bundle)
    assert client.get("/ui").status_code == 401
    assert client.get("/ui/session").status_code == 401
    assert client.get("/ui/assets/index-abc123.js").status_code == 401
    assert client.get("/ui", headers={"Authorization": "Bearer secret-bearer"}).status_code == 401

    # GET /ui/login returns static zero-JS HTML with strict login CSP
    r_login_page = client.get("/ui/login?next=/ui/app/board")
    assert r_login_page.status_code == 200
    assert r_login_page.headers["content-security-policy"] == UI_LOGIN_CSP
    assert r_login_page.headers["x-frame-options"] == "DENY"
    assert r_login_page.headers["x-content-type-options"] == "nosniff"
    assert r_login_page.headers["cache-control"] == "no-store"
    assert "<script" not in r_login_page.text.lower()

    # Authenticate via JSON login
    r_auth = client.post(
        "/ui/login",
        json={"username": "mypai", "password": "ui-secret-password"},
    )
    assert r_auth.status_code == 200
    csrf = r_auth.json()["csrf_token"]

    # GET /ui/session returns UiSessionResponse with Cache-Control: no-store
    r_sess = client.get("/ui/session")
    assert r_sess.status_code == 200
    assert r_sess.headers["cache-control"] == "no-store"
    sess_model = UiSessionResponse.model_validate(r_sess.json())
    assert sess_model.ok is True
    assert sess_model.username == "mypai"
    assert sess_model.csrf_token == csrf
    assert sess_model.auth_method == "password"

    # Missing dist index.html fails clearly with HTTP 503 (zero fallback)
    r_missing = client.get("/ui")
    assert r_missing.status_code == 503
    assert "make web-build" in r_missing.json()["error"]

    # Populate SPA bundle & verify strict CSP + immutable assets + traversal defense
    _make_spa_dist(dist_dir)
    for spa_path in ("/ui", "/ui/app", "/ui/app/board/123"):
        r_spa = client.get(spa_path)
        assert r_spa.status_code == 200
        assert "MyPAI SPA" in r_spa.text
        assert r_spa.headers["content-security-policy"] == UI_SPA_CSP
        assert r_spa.headers["x-frame-options"] == "DENY"
        assert r_spa.headers["x-content-type-options"] == "nosniff"
        assert r_spa.headers["referrer-policy"] == "no-referrer"
        assert r_spa.headers["cache-control"] == "no-store"

    r_js = client.get("/ui/assets/index-abc123.js")
    assert r_js.status_code == 200
    assert "immutable" in r_js.headers["cache-control"]
    assert r_js.headers["x-content-type-options"] == "nosniff"
    assert "javascript" in r_js.headers["content-type"]

    r_css = client.get("/ui/assets/index-abc123.css")
    assert r_css.status_code == 200
    assert "text/css" in r_css.headers["content-type"]

    # Path traversal and HTML files under /ui/assets/ are rejected
    assert client.get("/ui/assets/../index.html").status_code == 404
    assert client.get("/ui/assets/secret.html").status_code == 404
    assert client.get("/ui/assets/missing.js").status_code == 404

    # MYPAI_UI_DIST_DIR env override takes precedence
    alt_dist = tmp_path / "alt-dist"
    alt_dist.mkdir()
    (alt_dist / "index.html").write_text("<html><body>ALT SPA</body></html>", encoding="utf-8")
    monkeypatch.setenv("MYPAI_UI_DIST_DIR", str(alt_dist))
    r_alt = client.get("/ui")
    assert r_alt.status_code == 200
    assert "ALT SPA" in r_alt.text


def test_sandboxed_diff_iframe_csp_preserved(tmp_path: Path) -> None:
    dist_dir = tmp_path / "web-dist"
    _make_spa_dist(dist_dir)
    local_root = tmp_path / "local-work"
    cloud_root = tmp_path / "cloud-work"
    ev_dir = cloud_root / "WK-001" / "evidence" / "1"
    ev_dir.mkdir(parents=True)
    (ev_dir / "diff.html").write_text("<html><body>diff</body></html>", encoding="utf-8")

    db = _FakeDb()
    db.cards["WK-001"] = {"id": "WK-001", "privacy_scope": "non_private"}
    db.evidence_packs["EP-001"] = {
        "id": "EP-001",
        "card_id": "WK-001",
        "artifact_dir": str(ev_dir),
    }
    client, _bridge = _make_app_client(
        dist_dir=dist_dir,
        db=db,
        board_cfg=BoardConfig(local_work_root=local_root, cloud_work_root=cloud_root),
    )
    assert (
        client.post(
            "/ui/login", json={"username": "mypai", "password": "ui-secret-password"}
        ).status_code
        == 200
    )

    r_diff = client.get("/ui/board/cards/WK-001/evidence/EP-001/diff.html")
    assert r_diff.status_code == 200
    csp = r_diff.headers["content-security-policy"]
    assert "sandbox allow-scripts" in csp
    assert "frame-ancestors 'self'" in csp
    assert r_diff.headers["x-frame-options"] == "SAMEORIGIN"


def test_board_artifact_dir_root_containment_on_read_and_helper(tmp_path: Path) -> None:
    """Phase 14 P2-3: validate_board_artifact_dir and /diff.html enforce strict root containment."""
    local_root = tmp_path / "local-work"
    cloud_root = tmp_path / "cloud-work"
    outside_dir = tmp_path / "outside"
    local_ev = local_root / "WK-LOC" / "evidence" / "1"
    cloud_ev = cloud_root / "WK-CLD" / "evidence" / "1"
    local_ev.mkdir(parents=True)
    cloud_ev.mkdir(parents=True)
    outside_dir.mkdir(parents=True)
    (local_ev / "diff.html").write_text("<html>local</html>", encoding="utf-8")
    (cloud_ev / "diff.html").write_text("<html>cloud</html>", encoding="utf-8")
    (outside_dir / "diff.html").write_text("<html>secret</html>", encoding="utf-8")

    # Symlink inside cloud_root pointing outside
    sym_ev = cloud_root / "WK-SYM" / "evidence"
    sym_ev.parent.mkdir(parents=True)
    sym_ev.symlink_to(outside_dir)

    # Symlinked diff.html inside valid cloud evidence dir
    sym_diff_ev = cloud_root / "WK-SYMDIFF" / "evidence" / "1"
    sym_diff_ev.mkdir(parents=True)
    (sym_diff_ev / "diff.html").symlink_to(outside_dir / "diff.html")

    # Direct helper checks
    assert (
        validate_board_artifact_dir(
            local_ev,
            local_work_root=local_root,
            cloud_work_root=cloud_root,
            privacy_scope="private_required",
        )
        == local_ev.resolve()
    )
    assert (
        validate_board_artifact_dir(
            cloud_ev,
            local_work_root=local_root,
            cloud_work_root=cloud_root,
            privacy_scope="non_private",
        )
        == cloud_ev.resolve()
    )
    assert (
        validate_board_artifact_dir(
            cloud_ev,
            local_work_root=local_root,
            cloud_work_root=cloud_root,
            privacy_scope=None,
        )
        == cloud_ev.resolve()
    )

    for bad_path, scope in (
        ("", None),
        ("   ", None),
        (f"{cloud_ev}\x00evil", "non_private"),
        ("relative/evidence/1", "non_private"),
        (str(outside_dir), None),
        (str(local_root), "private_required"),
        (str(cloud_root), "non_private"),
        (str(cloud_ev / ".." / ".." / ".." / ".." / "outside"), "non_private"),
        (str(sym_ev), "non_private"),
        (str(local_ev), "non_private"),
        (str(cloud_ev), "private_required"),
        (str(cloud_ev), "invalid_scope"),
    ):
        with pytest.raises(ValueError):
            validate_board_artifact_dir(
                bad_path,
                local_work_root=local_root,
                cloud_work_root=cloud_root,
                privacy_scope=scope,
            )

    # HTTP route checks (/ui/board/cards/{card_id}/evidence/{pack_id}/diff.html -> 403 on violations)
    dist_dir = tmp_path / "web-dist"
    _make_spa_dist(dist_dir)
    db = _FakeDb()
    db.cards["WK-LOC"] = {"id": "WK-LOC", "privacy_scope": "private_required"}
    db.cards["WK-CLD"] = {"id": "WK-CLD", "privacy_scope": "non_private"}
    db.evidence_packs["EP-OK-LOC"] = {
        "id": "EP-OK-LOC",
        "card_id": "WK-LOC",
        "artifact_dir": str(local_ev),
    }
    db.evidence_packs["EP-OUTSIDE"] = {
        "id": "EP-OUTSIDE",
        "card_id": "WK-CLD",
        "artifact_dir": str(outside_dir),
    }
    db.evidence_packs["EP-CROSS-SCOPE"] = {
        "id": "EP-CROSS-SCOPE",
        "card_id": "WK-CLD",
        "artifact_dir": str(local_ev),
    }
    db.evidence_packs["EP-SYMLINK-DIR"] = {
        "id": "EP-SYMLINK-DIR",
        "card_id": "WK-CLD",
        "artifact_dir": str(sym_ev),
    }
    db.evidence_packs["EP-SYMLINK-FILE"] = {
        "id": "EP-SYMLINK-FILE",
        "card_id": "WK-CLD",
        "artifact_dir": str(sym_diff_ev),
    }
    db.evidence_packs["EP-RELATIVE"] = {
        "id": "EP-RELATIVE",
        "card_id": "WK-CLD",
        "artifact_dir": "relative/path",
    }

    client, _bridge = _make_app_client(
        dist_dir=dist_dir,
        db=db,
        board_cfg=BoardConfig(local_work_root=local_root, cloud_work_root=cloud_root),
    )
    assert (
        client.post(
            "/ui/login", json={"username": "mypai", "password": "ui-secret-password"}
        ).status_code
        == 200
    )

    assert client.get("/ui/board/cards/WK-LOC/evidence/EP-OK-LOC/diff.html").status_code == 200
    assert client.get("/ui/board/cards/WK-CLD/evidence/EP-OUTSIDE/diff.html").status_code == 403
    assert client.get("/ui/board/cards/WK-CLD/evidence/EP-CROSS-SCOPE/diff.html").status_code == 403
    assert client.get("/ui/board/cards/WK-CLD/evidence/EP-SYMLINK-DIR/diff.html").status_code == 403
    assert (
        client.get("/ui/board/cards/WK-CLD/evidence/EP-SYMLINK-FILE/diff.html").status_code == 403
    )
    assert client.get("/ui/board/cards/WK-CLD/evidence/EP-RELATIVE/diff.html").status_code == 403

    # Audit P3 #8: get_board_card() failure must fail closed (500) instead of widening privacy_scope to None
    async def _boom(card_id: str) -> dict[str, Any] | None:
        del card_id
        raise RuntimeError("transient db error")

    db.get_board_card = _boom
    r_err = client.get("/ui/board/cards/WK-LOC/evidence/EP-OK-LOC/diff.html")
    assert r_err.status_code == 500
    assert "privacy scope" in r_err.json()["error"].lower()

    # Missing card / privacy_scope also fails closed (403)
    async def _missing(card_id: str) -> dict[str, Any] | None:
        del card_id
        return None

    db.get_board_card = _missing
    r_missing = client.get("/ui/board/cards/WK-LOC/evidence/EP-OK-LOC/diff.html")
    assert r_missing.status_code == 403


@pytest.mark.asyncio
async def test_board_complete_stage_verify_rejects_escaped_artifact_dir(tmp_path: Path) -> None:
    """Phase 14 P2-3: BoardService.complete_stage('verify') rejects invalid artifact_dir with 400."""
    from tests.unit.test_board import InMemoryBoardDb

    local_root = tmp_path / "local-work"
    cloud_root = tmp_path / "cloud-work"
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir(parents=True)

    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=local_root,
            cloud_work_root=cloud_root,
        ),
    )
    db = InMemoryBoardDb()
    board = BoardService(cfg, cast(Any, db))

    card = await board.create_card(
        BoardCardCreateRequest(
            title="Verify containment",
            description="Test artifact_dir write containment",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        card["id"],
        {"status": "verifying", "active_dagu_run_id": "run-verify-1", "active_dagu_dag": "verify"},
    )

    for bad_dir in ("", "rel/dir", str(outside_dir), str(local_root / card["id"] / "evidence")):
        with pytest.raises(BoardError) as exc_info:
            await board.complete_stage(
                card["id"],
                BoardStageCompleteRequest(
                    stage="verify",
                    lane="CLOUD",
                    dagu_run_id="run-verify-1",
                    outcome="ok",
                    artifacts={
                        "goal_status": "pass",
                        "test_status": "pass",
                        "artifact_dir": bad_dir,
                    },
                ),
            )
        assert exc_info.value.status_code == 400


def test_ui_capture_and_device_action_routes(tmp_path: Path) -> None:
    dist_dir = tmp_path / "web-dist"
    _make_spa_dist(dist_dir)
    client, bridge = _make_app_client(dist_dir=dist_dir)

    # Unauthenticated /ui/capture and /ui/devices/*/action fail closed
    assert client.post("/ui/capture").status_code == 401
    assert client.post("/ui/devices/phone123/action", json={"action": "ping"}).status_code == 401

    r_auth = client.post("/ui/login", json={"username": "mypai", "password": "ui-secret-password"})
    csrf = r_auth.json()["csrf_token"]
    ui_hdrs = {
        "X-CSRF-Token": csrf,
        "Origin": "http://testserver",
        "Sec-Fetch-Site": "same-origin",
    }

    # Missing CSRF -> 403
    assert client.post("/ui/capture", headers={"Origin": "http://testserver"}).status_code == 403
    assert (
        client.post(
            "/ui/devices/phone123/action",
            json={"action": "ping"},
            headers={"Origin": "http://testserver"},
        ).status_code
        == 403
    )

    # Valid POST /ui/capture -> UiCaptureResponse
    r_cap = client.post("/ui/capture", headers=ui_hdrs)
    assert r_cap.status_code == 200
    cap_model = UiCaptureResponse.model_validate(r_cap.json())
    assert cap_model.attachment_id == "AT-019b0000-0000-7000-8000-00000000cafe"
    assert bridge.capture_calls == 1

    # Cancelled capture propagates 409
    bridge.capture_result = (409, {"ok": False, "cancelled": True, "error": "Cancelled"})
    assert client.post("/ui/capture", headers=ui_hdrs).status_code == 409

    # Valid POST /ui/devices/{id}/action -> DeviceActionResponse
    r_dev = client.post(
        "/ui/devices/phone123/action",
        json={"action": "ping"},
        headers=ui_hdrs,
    )
    assert r_dev.status_code == 200
    dev_model = DeviceActionResponse.model_validate(r_dev.json())
    assert dev_model.ok is True
    assert dev_model.action == "ping"
    assert bridge.device_calls[-1]["device_id"] == "phone123"

    # Invalid URL rejected with 422 before calling bridge
    r_bad_url = client.post(
        "/ui/devices/phone123/action",
        json={"action": "share_url", "url": "javascript:alert(1)"},
        headers=ui_hdrs,
    )
    assert r_bad_url.status_code == 422

    # Bearer POST /v1/devices/{id}/action enforces token role (peer rejected even with spoofed header; coordinator accepted)
    peer_hdrs = {"Authorization": "Bearer secret-bearer"}
    assert (
        client.post(
            "/v1/devices/phone123/action", json={"action": "ping"}, headers=peer_hdrs
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/v1/devices/phone123/action",
            json={"action": "ping"},
            headers={**peer_hdrs, "X-MyPAI-Peers-Role": "coordinator"},
        ).status_code
        == 403
    )
    r_v1_ok = client.post(
        "/v1/devices/phone123/action",
        json={"action": "ping"},
        headers={"Authorization": "Bearer coord-bearer"},
    )
    assert r_v1_ok.status_code == 200
    assert r_v1_ok.json()["ok"] is True


def test_ui_mark_all_read_actions_endpoint(tmp_path: Path) -> None:
    """Verify Mark Read flow against POST /ui/actions."""
    dist_dir = tmp_path / "web-dist"
    _make_spa_dist(dist_dir)
    informs = _FakeInforms()
    client, _bridge = _make_app_client(dist_dir=dist_dir, informs=informs)

    r_auth = client.post("/ui/login", json={"username": "mypai", "password": "ui-secret-password"})
    csrf = r_auth.json()["csrf_token"]
    for item in list(informs.items):
        r = client.post(
            "/ui/actions",
            json={"action": "mark_inform_read", "inform_id": item["id"]},
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
        )
        assert r.status_code == 200
        assert r.json()["ok"] is True
    assert all(it["read_at"] is not None for it in informs.items)


def test_ui_board_phase17_parity_routes_and_deleted_routing_alias(tmp_path: Path) -> None:
    """Verify /ui/board/* plan, artifacts, read-only run, merge (incl. 409) & deleted /routing."""
    from tests.unit.test_board import InMemoryBoardDb

    dist_dir = tmp_path / "web-dist"
    _make_spa_dist(dist_dir)
    local_root = tmp_path / "local-work"
    cloud_root = tmp_path / "cloud-work"

    cfg = GatewayConfig(
        token_peer="secret-bearer",
        token_coordinator="coord-bearer",
        ui_password="ui-secret-password",
        ui=UiConfig(enabled=True, dist_dir=dist_dir),
        board=BoardConfig(local_work_root=local_root, cloud_work_root=cloud_root),
    )
    db = InMemoryBoardDb()
    board = BoardService(cfg, db)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        informs=cast(Any, _FakeInforms()),
        chat=StubChatController(),
        board=board,
        probe_external_overview=False,
    )
    client = TestClient(app)

    r_auth = client.post("/ui/login", json={"username": "mypai", "password": "ui-secret-password"})
    assert r_auth.status_code == 200
    csrf = r_auth.json()["csrf_token"]
    ui_hdrs = {"X-CSRF-Token": csrf, "Origin": "http://testserver"}

    # Create two cards in ideas (one private, one public)
    c_priv = client.post(
        "/ui/board/cards",
        json={"title": "Priv", "description": "secret", "privacy_scope": "private_required"},
        headers=ui_hdrs,
    ).json()["card"]
    c_pub = client.post(
        "/ui/board/cards",
        json={"title": "Pub", "description": "open", "privacy_scope": "non_private"},
        headers=ui_hdrs,
    ).json()["card"]

    # Deleted /ui/board/cards/{id}/routing returns 404
    assert (
        client.post(
            f"/ui/board/cards/{c_pub['id']}/routing",
            json={"privacy_scope": "private_required"},
            headers=ui_hdrs,
        ).status_code
        == 404
    )

    # Plan, artifacts, and read-only run viewer under /ui/board/*
    work_root = cloud_root / c_pub["id"]
    (work_root / "plans").mkdir(parents=True)
    plan_file = work_root / "plans" / "PL-ui.json"
    plan_file.write_text('{"goal": "UI goal"}', encoding="utf-8")
    db.cards[c_pub["id"]]["plan_id"] = "PL-ui"
    db.cards[c_pub["id"]]["metadata"] = {"plan_path": str(plan_file)}

    r_plan = client.get(f"/ui/board/cards/{c_pub['id']}/plan")
    assert r_plan.status_code == 200
    assert r_plan.json()["plan"]["goal"] == "UI goal"

    r_arts = client.get(f"/ui/board/cards/{c_pub['id']}/artifacts")
    assert r_arts.status_code == 200
    assert any(a["name"] == "plans/PL-ui.json" for a in r_arts.json()["artifacts"])

    r_art = client.get(f"/ui/board/cards/{c_pub['id']}/artifacts/plans/PL-ui.json")
    assert r_art.status_code == 200
    assert "UI goal" in r_art.json()["content"]

    assert client.get(f"/ui/board/cards/{c_pub['id']}/run").status_code == 200
    assert (
        client.post(f"/ui/board/cards/{c_pub['id']}/run", json={}, headers=ui_hdrs).status_code
        == 405
    )

    # Merge private -> non_private fails with 409 Conflict; non_private -> private succeeds
    assert (
        client.post(
            f"/ui/board/cards/{c_pub['id']}/merge",
            json={"source_id": c_priv["id"]},
            headers=ui_hdrs,
        ).status_code
        == 409
    )
    r_ok = client.post(
        f"/ui/board/cards/{c_priv['id']}/merge",
        json={"source_id": c_pub["id"]},
        headers=ui_hdrs,
    )
    assert r_ok.status_code == 200
    assert c_pub["id"] in r_ok.json()["card"]["merged_from_ids"]
