"""Unit tests for Phase 9 M3 Work Board WebUI, diff.html CSP endpoint, UiSurface & Overview."""

from __future__ import annotations

import io
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from PIL import Image
from starlette.applications import Starlette
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardLaneChangeRequest,
    BoardParkRequest,
    BoardPromoteRequest,
    BoardRequestChangesRequest,
)
from mypai.gateway.card_renderer import render_ui_surface_png
from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.events import UiEventBus
from mypai.gateway.overview import build_overview
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routes import build_auth_routes, build_ui_routes
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.ui_assets import ASSETS_DIR
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.ui_surface import build_board_card_evidence_surface, parse_ui_surface
from tests.unit.gateway_stubs import StubChatController

JS_DIR = ASSETS_DIR / "js"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class _FakeChannel:
    name = "signal"
    sse_connected = True


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


class _LegacyDbStub:
    """Stub lacking list_board_cards to verify graceful empty-board fallback."""

    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return []


class _BoardDbStub:
    def __init__(self, cards: list[dict[str, Any]], packs: dict[str, dict[str, Any]] | None = None):
        self.cards = cards
        self.packs = packs or {}
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []

    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        return []

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        row = {"id": len(self.events) + 1, **kwargs}
        self.events.append(row)
        return int(row["id"])

    async def create_ui_session(self, **kwargs: Any) -> None:
        self.ui_sessions[kwargs["session_hash"]] = dict(kwargs)

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        row = self.ui_sessions.get(session_hash)
        if row is None or row["expires_at"] <= datetime.now(timezone.utc):
            return None
        return dict(row)

    async def list_board_cards(self, *, limit: int = 200) -> list[dict[str, Any]]:
        return self.cards[:limit]

    async def get_board_evidence_pack(self, pack_id: str) -> dict[str, Any] | None:
        return self.packs.get(pack_id)


class BoardNotFoundError(Exception):
    status_code = 404


class BoardForbiddenError(Exception):
    status_code = 403


class _FakeBoardService:
    def __init__(
        self,
        *,
        cards: list[dict[str, Any]] | None = None,
        packs: dict[str, list[dict[str, Any]]] | None = None,
        events: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.cards: dict[str, dict[str, Any]] = {str(c["id"]): dict(c) for c in (cards or [])}
        self.packs: dict[str, list[dict[str, Any]]] = packs or {}
        self.events: dict[str, list[dict[str, Any]]] = events or {}
        self.calls: list[tuple[str, Any]] = []

    async def list_cards(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        since: Any = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        self.calls.append(("list_cards", {"status": status, "lane": lane, "limit": limit}))
        items = list(self.cards.values())
        if status:
            items = [c for c in items if c["status"] == status]
        if lane:
            items = [c for c in items if c["lane"] == lane]
        return items[:limit]

    async def create_card(
        self, req: BoardCardCreateRequest, *, actor: str = "principal"
    ) -> dict[str, Any]:
        cid = f"WK-019b0000-0000-7000-8000-00000000{len(self.cards) + 1:04x}"
        card = {
            "id": cid,
            "short_id": f"WK-{len(self.cards) + 1:04x}",
            "title": req.title,
            "description": req.description,
            "source": req.source,
            "lane": req.lane,
            "runner": req.runner,
            "status": req.status,
            "priority": req.priority,
            "risk_level": req.risk_level,
            "repo_path": req.repo_path,
            "plan_approved": False,
            "attempt_count": 0,
        }
        self.cards[cid] = card
        self.calls.append(("create_card", {"actor": actor, "id": cid}))
        return card

    async def get_card(self, card_id: str) -> dict[str, Any]:
        if card_id not in self.cards:
            raise BoardNotFoundError(f"Card not found: {card_id}")
        return dict(self.cards[card_id])

    async def patch_card(
        self, card_id: str, req: BoardCardPatchRequest, *, actor: str = "principal"
    ) -> dict[str, Any]:
        card = await self.get_card(card_id)
        if req.title is not None:
            card["title"] = req.title
        if req.priority is not None:
            card["priority"] = req.priority
        self.cards[card_id] = card
        self.calls.append(("patch_card", {"actor": actor, "id": card_id}))
        return card

    async def delete_card(self, card_id: str, *, actor: str = "principal") -> bool:
        self.calls.append(("delete_card", {"actor": actor, "id": card_id}))
        return self.cards.pop(card_id, None) is not None

    async def promote_card(
        self, card_id: str, req: BoardPromoteRequest, *, actor: str = "principal"
    ) -> dict[str, Any]:
        card = await self.get_card(card_id)
        if req.lane == "CLOUD" and card["lane"] == "LOCAL" and not req.confirm_downgrade:
            raise BoardForbiddenError("Downgrading LOCAL -> CLOUD requires confirm_downgrade=true")
        if req.lane:
            card["lane"] = req.lane
        card["status"] = "backlog"
        self.cards[card_id] = card
        self.calls.append(("promote_card", {"actor": actor, "id": card_id, "lane": req.lane}))
        return card

    async def approve_plan(self, card_id: str, *, actor: str = "principal") -> dict[str, Any]:
        card = await self.get_card(card_id)
        card["plan_approved"] = True
        self.cards[card_id] = card
        self.calls.append(("approve_plan", {"actor": actor, "id": card_id}))
        return card

    async def ship_card(self, card_id: str, *, actor: str = "principal") -> dict[str, Any]:
        card = await self.get_card(card_id)
        card["status"] = "approved_to_ship"
        self.cards[card_id] = card
        self.calls.append(("ship_card", {"actor": actor, "id": card_id}))
        return card

    async def request_changes(
        self, card_id: str, req: BoardRequestChangesRequest, *, actor: str = "principal"
    ) -> dict[str, Any]:
        card = await self.get_card(card_id)
        card["status"] = "planned"
        card["plan_approved"] = True
        self.cards[card_id] = card
        self.calls.append(("request_changes", {"actor": actor, "feedback": req.feedback}))
        return card

    async def replan_card(self, card_id: str, *, actor: str = "principal") -> dict[str, Any]:
        card = await self.get_card(card_id)
        card["status"] = "backlog"
        card["plan_approved"] = False
        self.cards[card_id] = card
        self.calls.append(("replan_card", {"actor": actor, "id": card_id}))
        return card

    async def park_card(
        self, card_id: str, req: BoardParkRequest, *, actor: str = "principal"
    ) -> dict[str, Any]:
        card = await self.get_card(card_id)
        card["resume_status"] = card["status"]
        card["status"] = "parked"
        card["park_reason"] = req.reason
        self.cards[card_id] = card
        self.calls.append(("park_card", {"actor": actor, "reason": req.reason}))
        return card

    async def resume_card(self, card_id: str, *, actor: str = "principal") -> dict[str, Any]:
        card = await self.get_card(card_id)
        card["status"] = card.get("resume_status") or "backlog"
        card["park_reason"] = None
        self.cards[card_id] = card
        self.calls.append(("resume_card", {"actor": actor, "id": card_id}))
        return card

    async def change_lane(
        self, card_id: str, req: BoardLaneChangeRequest, *, actor: str = "principal"
    ) -> dict[str, Any]:
        card = await self.get_card(card_id)
        if card["lane"] == "LOCAL" and req.lane == "CLOUD" and not req.confirm_downgrade:
            raise BoardForbiddenError("LOCAL -> CLOUD downgrade requires confirm_downgrade=true")
        card["lane"] = req.lane
        card["runner"] = req.runner
        self.cards[card_id] = card
        self.calls.append(
            ("change_lane", {"actor": actor, "lane": req.lane, "confirm": req.confirm_downgrade})
        )
        return card

    async def reorder_backlog(
        self, ordered_ids: list[str], *, actor: str = "principal"
    ) -> list[dict[str, Any]]:
        self.calls.append(("reorder_backlog", {"actor": actor, "ordered_ids": ordered_ids}))
        return [self.cards[cid] for cid in ordered_ids if cid in self.cards]

    async def list_evidence_packs(self, card_id: str) -> list[dict[str, Any]]:
        return self.packs.get(card_id, [])

    async def get_evidence_pack(self, card_id: str, pack_id: str) -> dict[str, Any]:
        for p in self.packs.get(card_id, []):
            if p["id"] == pack_id:
                return p
        raise BoardNotFoundError(f"Pack not found: {pack_id}")

    async def list_events(self, card_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        return self.events.get(card_id, [])[:limit]


class _TestGatewayContext(GatewayContext):
    """Subclass adding optional board attribute cleanly before Wave 2A updates GatewayContext."""

    def __init__(self, *args: Any, board: Any = None, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.board = board


def _make_board_ui_client(
    *,
    board: _FakeBoardService | None = None,
    db: Any = None,
) -> tuple[TestClient, str]:
    cfg = GatewayConfig(bearer_token="secret-bearer", ui_password="ui-secret-password")
    pres = PrincipalPresenceState(cfg.presence)
    db_obj = db or _BoardDbStub([])
    ui_auth = UiAuthManager(db=cast(Any, db_obj), ui_password=cfg.ui_password)
    ctx = _TestGatewayContext(
        config=cfg,
        db=cast(Any, db_obj),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        chat=StubChatController(),
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=pres,
        routing=PrincipalRoutingEngine(
            cfg, None, cast(Any, _FakeChannel()), cast(Any, _FakeApprovals()), None, pres
        ),
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
        probe_external_overview=False,
        board=board,
    )
    app = Starlette(routes=[*build_auth_routes(ctx), *build_ui_routes(ctx)])
    client = TestClient(app)
    r_login = client.post("/ui/login", json={"username": "mypai", "password": "ui-secret-password"})
    assert r_login.status_code == 200
    csrf_match = re.search(
        r'<script id="mypai-ui-config" type="application/json">([^<]+)</script>',
        client.get("/ui").text,
    )
    assert csrf_match is not None
    csrf = json.loads(csrf_match.group(1))["csrfToken"]
    return client, csrf


def _sample_card(
    card_id: str = "WK-019b0000-0000-7000-8000-00000000aa01",
    *,
    lane: str = "LOCAL",
    runner: str = "lifeos-local",
    status: str = "review",
    plan_approved: bool = True,
    risk_level: str = "high",
) -> dict[str, Any]:
    return {
        "id": card_id,
        "title": "Harden gateway CSRF checks",
        "description": "Ensure all UI mutations verify Origin and X-UI-CSRF.",
        "source": "principal",
        "lane": lane,
        "runner": runner,
        "status": status,
        "priority": 120,
        "risk_level": risk_level,
        "repo_path": "/home/wuxxin/agent-shared/code/mypai",
        "plan_id": "PL-019b0000-0000-7000-8000-00000000bb01",
        "plan_approved": plan_approved,
        "build_commit_sha": "abcdef1234567890fedcba0987654321",
        "attempt_count": 2,
    }


def _sample_evidence_pack(artifact_dir: str = "/tmp/ev") -> dict[str, Any]:
    return {
        "id": "EP-019b0000-0000-7000-8000-00000000cc01",
        "card_id": "WK-019b0000-0000-7000-8000-00000000aa01",
        "attempt_no": 2,
        "dagu_run_id": "run-123",
        "plan_id": "PL-019b0000-0000-7000-8000-00000000bb01",
        "build_commit_sha": "abcdef1234567890fedcba0987654321",
        "goal_status": "partial",
        "test_status": "pass",
        "artifact_dir": artifact_dir,
        "summary_json": {
            "goal": {
                "goal_status": "partial",
                "summary": "Core guards verified; manual UI walkthrough pending.",
                "criteria": [
                    {
                        "criterion": "All /ui/board POST routes reject missing CSRF",
                        "verdict": "PASS",
                        "evidence": "test_ui_board_routes_and_csrf passed",
                    },
                    {
                        "criterion": "Live Signal reaction flow checked",
                        "verdict": "UNVERIFIED",
                        "evidence": "Signal daemon offline in unit run",
                    },
                    {
                        "criterion": "No regressions in existing suite",
                        "verdict": "FAIL",
                        "evidence": "1 flaky timeout observed",
                    },
                ],
            },
            "test": {
                "test_status": "pass",
                "files_changed": 4,
                "insertions": 142,
                "deletions": 19,
                "commands": [
                    {
                        "command": "pytest tests/unit/test_board_ui.py -v",
                        "exit_code": 0,
                        "duration_ms": 845,
                        "output_excerpt": "12 passed in 0.85s",
                    }
                ],
            },
        },
    }


def test_build_board_card_evidence_surface_and_pillow_render() -> None:
    """Canonical Evidence Pack UiSurface renders all required badges, counts, and PNG card."""
    card = _sample_card()
    pack = _sample_evidence_pack()
    surface = build_board_card_evidence_surface(card, pack)

    parsed = parse_ui_surface(surface.model_dump(mode="json"))
    assert parsed.version == "a2ui/0.8"
    assert "WK-aa01" in (parsed.title or "")

    flat_json = json.dumps(parsed.model_dump(mode="json"))
    assert "GOAL: PARTIAL" in flat_json
    assert "TESTS: PASS" in flat_json
    assert "LOCAL" in flat_json
    assert "Attempt #2" in flat_json
    assert "1 UNVERIFIED" in flat_json
    assert "PL-bb01" in flat_json
    assert "abcdef123456" in flat_json
    assert "1 pass / 1 fail / 1 unverified" in flat_json
    assert "Core guards verified; manual UI walkthrough pending." in flat_json

    png_bytes = render_ui_surface_png(parsed.model_dump(mode="json"), width=680)
    assert png_bytes.startswith(PNG_MAGIC)
    img = Image.open(io.BytesIO(png_bytes))
    assert img.width == 680


def test_overview_board_summary_and_legacy_fallback() -> None:
    """build_overview computes board counts/WIP and falls back cleanly on legacy DB stubs."""
    cfg = GatewayConfig(bearer_token="secret", ui_password="pw")
    pres = PrincipalPresenceState(cfg.presence)

    import asyncio

    # 1. Legacy stub lacking list_board_cards
    legacy_ov = asyncio.run(
        build_overview(
            config=cfg,
            db=cast(Any, _LegacyDbStub()),
            channel=cast(Any, _FakeChannel()),
            approvals=cast(Any, _FakeApprovals()),
            presence=pres,
            started_at=datetime.now(timezone.utc),
            probe_external=False,
        )
    )
    assert legacy_ov["board"]["cards"] == []
    assert legacy_ov["board"]["attention_count"] == 0
    assert legacy_ov["board"]["wip"]["local_planning_cap"] == 1
    assert legacy_ov["board"]["wip"]["cloud_building_cap"] == 3
    assert legacy_ov["counts"]["board_attention"] == 0
    assert legacy_ov["counts"]["board_ideas"] == 0

    # 2. Populated board DB
    cards = [
        _sample_card("WK-019b0000-0000-7000-8000-000000000001", status="ideas", lane="LOCAL"),
        _sample_card("WK-019b0000-0000-7000-8000-000000000002", status="backlog", lane="LOCAL"),
        _sample_card("WK-019b0000-0000-7000-8000-000000000003", status="planning", lane="LOCAL"),
        _sample_card(
            "WK-019b0000-0000-7000-8000-000000000004",
            status="planned",
            lane="LOCAL",
            plan_approved=False,
        ),
        _sample_card(
            "WK-019b0000-0000-7000-8000-000000000005",
            status="planned",
            lane="CLOUD",
            runner="agy",
            plan_approved=True,
        ),
        _sample_card(
            "WK-019b0000-0000-7000-8000-000000000006",
            status="building",
            lane="CLOUD",
            runner="agy",
        ),
        _sample_card(
            "WK-019b0000-0000-7000-8000-000000000007",
            status="verifying",
            lane="CLOUD",
            runner="omp-cloud",
        ),
        _sample_card("WK-019b0000-0000-7000-8000-000000000008", status="review", lane="LOCAL"),
        _sample_card("WK-019b0000-0000-7000-8000-000000000009", status="parked", lane="LOCAL"),
    ]
    pop_ov = asyncio.run(
        build_overview(
            config=cfg,
            db=cast(Any, _BoardDbStub(cards)),
            channel=cast(Any, _FakeChannel()),
            approvals=cast(Any, _FakeApprovals()),
            presence=pres,
            started_at=datetime.now(timezone.utc),
            probe_external=False,
        )
    )
    b = pop_ov["board"]
    assert len(b["cards"]) == 9
    assert b["counts"] == {
        "ideas": 1,
        "backlog": 1,
        "planning": 1,
        "planned": 2,
        "needs_plan_ok": 1,
        "building": 1,
        "verifying": 1,
        "review": 1,
        "approved_to_ship": 0,
        "shipping": 0,
        "done": 0,
        "parked": 1,
    }
    assert b["attention_count"] == 2  # 1 needs_plan_ok + 1 review
    assert b["wip"]["local_planning"] == 1
    assert b["wip"]["local_building"] == 0
    assert b["wip"]["cloud_planning"] == 0
    assert b["wip"]["cloud_building"] == 1
    assert b["wip"]["cloud_verifying"] == 1
    assert pop_ov["counts"]["board_attention"] == 2
    assert pop_ov["counts"]["board_ideas"] == 1


def test_ui_board_routes_auth_csrf_and_actions() -> None:
    """All /ui/board/* routes enforce session + CSRF, handle 503, and delegate actor='principal'."""
    # 1. Unconfigured board returns 503 cleanly on create_http_app
    cfg = GatewayConfig(bearer_token="secret-bearer", ui_password="ui-secret-password")
    pres = PrincipalPresenceState(cfg.presence)
    app_no_board = create_http_app(
        config=cfg,
        db=cast(Any, _BoardDbStub([])),
        channel=cast(Any, _FakeChannel()),
        approvals=cast(Any, _FakeApprovals()),
        chat=StubChatController(),
        presence=pres,
        routing=PrincipalRoutingEngine(
            cfg, None, cast(Any, _FakeChannel()), cast(Any, _FakeApprovals()), None, pres
        ),
        probe_external_overview=False,
    )
    c_no = TestClient(app_no_board)
    assert (
        c_no.post(
            "/ui/login", json={"username": "mypai", "password": "ui-secret-password"}
        ).status_code
        == 200
    )
    assert c_no.get("/ui/board/cards").status_code == 503

    # 2. Full /ui/board/* CRUD & workflow actions
    card = _sample_card(status="ideas", lane="LOCAL", plan_approved=False)
    pack = _sample_evidence_pack()
    board = _FakeBoardService(
        cards=[card],
        packs={card["id"]: [pack]},
        events={
            card["id"]: [
                {
                    "id": 1,
                    "card_id": card["id"],
                    "actor": "principal",
                    "event_type": "created",
                    "payload": {},
                }
            ]
        },
    )
    client, csrf = _make_board_ui_client(board=board)
    hdrs = {"X-UI-CSRF": csrf, "Origin": "http://testserver"}

    # Missing CSRF rejected
    assert (
        client.post(
            "/ui/board/cards",
            headers={"Origin": "http://testserver"},
            json={"title": "Test", "description": "Desc"},
        ).status_code
        == 403
    )

    # Create
    r_create = client.post(
        "/ui/board/cards",
        headers=hdrs,
        json={
            "title": "New Card",
            "description": "Build something",
            "lane": "CLOUD",
            "runner": "agy",
        },
    )
    assert r_create.status_code == 201
    new_id = r_create.json()["card"]["id"]

    # List & Get detail
    assert len(client.get("/ui/board/cards").json()["cards"]) == 2
    r_detail = client.get(f"/ui/board/cards/{card['id']}")
    assert r_detail.status_code == 200
    assert len(r_detail.json()["evidence_packs"]) == 1
    assert len(r_detail.json()["events"]) == 1

    # Patch & Promote (with LOCAL -> CLOUD downgrade guard)
    assert (
        client.patch(
            f"/ui/board/cards/{card['id']}", headers=hdrs, json={"priority": 250}
        ).status_code
        == 200
    )
    assert (
        client.post(
            f"/ui/board/cards/{card['id']}/promote",
            headers=hdrs,
            json={"lane": "CLOUD", "confirm_downgrade": False},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/ui/board/cards/{card['id']}/promote",
            headers=hdrs,
            json={"lane": "LOCAL"},
        ).status_code
        == 200
    )

    # Approve plan, Ship, Request changes, Replan, Park, Resume, Change lane, Reorder, Delete
    assert (
        client.post(f"/ui/board/cards/{card['id']}/approve-plan", headers=hdrs).status_code == 200
    )
    assert client.post(f"/ui/board/cards/{card['id']}/ship", headers=hdrs).status_code == 200
    assert (
        client.post(
            f"/ui/board/cards/{card['id']}/request-changes",
            headers=hdrs,
            json={"feedback": "Add edge-case test"},
        ).status_code
        == 200
    )
    assert client.post(f"/ui/board/cards/{card['id']}/replan", headers=hdrs).status_code == 200
    assert (
        client.post(
            f"/ui/board/cards/{card['id']}/park",
            headers=hdrs,
            json={"reason": "blocked"},
        ).status_code
        == 200
    )
    assert client.post(f"/ui/board/cards/{card['id']}/resume", headers=hdrs).status_code == 200
    assert (
        client.post(
            f"/ui/board/cards/{card['id']}/lane",
            headers=hdrs,
            json={"lane": "CLOUD", "runner": "agy", "confirm_downgrade": False},
        ).status_code
        == 403
    )
    assert (
        client.post(
            f"/ui/board/cards/{card['id']}/lane",
            headers=hdrs,
            json={"lane": "CLOUD", "runner": "agy", "confirm_downgrade": True},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/ui/board/reorder",
            headers=hdrs,
            json={"ordered_ids": [new_id, card["id"]]},
        ).status_code
        == 200
    )
    assert client.delete(f"/ui/board/cards/{new_id}", headers=hdrs).status_code == 200
    assert client.get(f"/ui/board/cards/{new_id}").status_code == 404


def test_diff_html_sandbox_csp_headers_and_traversal_guard(tmp_path: Path) -> None:
    """diff.html endpoint enforces cookie auth, path-traversal guard, and sandboxed CSP headers."""
    ev_dir = tmp_path / "evidence" / "1"
    ev_dir.mkdir(parents=True)
    diff_file = ev_dir / "diff.html"
    diff_file.write_text("<html><body><h1>Safe Diff</h1></body></html>", encoding="utf-8")

    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("TOP SECRET", encoding="utf-8")

    card = _sample_card()
    pack_ok = _sample_evidence_pack(artifact_dir=str(ev_dir))

    # Symlink escape test directory
    sym_dir = tmp_path / "evidence" / "2"
    sym_dir.mkdir(parents=True)
    (sym_dir / "diff.html").symlink_to(outside_file)
    pack_sym = {
        **_sample_evidence_pack(artifact_dir=str(sym_dir)),
        "id": "EP-019b0000-0000-7000-8000-00000000cc02",
    }

    # Missing file directory
    missing_dir = tmp_path / "evidence" / "3"
    missing_dir.mkdir(parents=True)
    pack_missing = {
        **_sample_evidence_pack(artifact_dir=str(missing_dir)),
        "id": "EP-019b0000-0000-7000-8000-00000000cc03",
    }

    board = _FakeBoardService(cards=[card], packs={card["id"]: [pack_ok, pack_sym, pack_missing]})
    client, _csrf = _make_board_ui_client(board=board)

    # Unauthenticated must fail closed (401)
    unauth_client = TestClient(client.app)
    assert (
        unauth_client.get(
            f"/ui/board/cards/{card['id']}/evidence/{pack_ok['id']}/diff.html"
        ).status_code
        == 401
    )

    # Valid diff.html returns exact sandbox CSP + SAMEORIGIN headers
    r_ok = client.get(f"/ui/board/cards/{card['id']}/evidence/{pack_ok['id']}/diff.html")
    assert r_ok.status_code == 200
    assert "Safe Diff" in r_ok.text
    assert r_ok.headers["content-type"] == "text/html; charset=utf-8"
    assert r_ok.headers["x-content-type-options"] == "nosniff"
    assert r_ok.headers["cache-control"] == "no-store"
    assert r_ok.headers["referrer-policy"] == "no-referrer"
    assert r_ok.headers["x-frame-options"] == "SAMEORIGIN"
    assert (
        r_ok.headers["content-security-policy"]
        == "sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; frame-ancestors 'self';"
    )

    # Symlink escaping artifact_dir rejected with 403
    r_sym = client.get(f"/ui/board/cards/{card['id']}/evidence/{pack_sym['id']}/diff.html")
    assert r_sym.status_code == 403
    assert "TOP SECRET" not in r_sym.text

    # Missing diff.html returns 404
    r_miss = client.get(f"/ui/board/cards/{card['id']}/evidence/{pack_missing['id']}/diff.html")
    assert r_miss.status_code == 404

    # Fallback via ctx.db.get_board_evidence_pack when ctx.board is None
    db_only_client, _ = _make_board_ui_client(
        board=None,
        db=_BoardDbStub([card], packs={pack_ok["id"]: pack_ok}),
    )
    r_db = db_only_client.get(f"/ui/board/cards/{card['id']}/evidence/{pack_ok['id']}/diff.html")
    assert r_db.status_code == 200
    assert "Safe Diff" in r_db.text
    r_wrong_card = db_only_client.get(
        f"/ui/board/cards/WK-other/evidence/{pack_ok['id']}/diff.html"
    )
    assert r_wrong_card.status_code == 404


def test_board_js_columns_drawer_iframe_sandbox_and_actions_in_node() -> None:
    """Verify board.js columns, Needs Plan OK, UNVERIFIED highlight, lazy sandboxed iframe, and actions."""
    client, _csrf = _make_board_ui_client(board=_FakeBoardService())
    html = client.get("/ui").text
    assert 'id="tab-board"' in html
    assert 'id="panel-board"' in html
    assert 'id="badge-board"' in html
    assert '"board"' in (JS_DIR / "sse.js").read_text(encoding="utf-8")
    assert '"#board": "tab-board"' in (JS_DIR / "app.js").read_text(encoding="utf-8")

    board_js_url = (JS_DIR / "board.js").resolve().as_uri()
    from tests.unit.test_gateway_ui import _DOM_HARNESS_JS, _run_node_module_test

    card = _sample_card(status="review", lane="LOCAL", plan_approved=True)
    pack = _sample_evidence_pack()
    pack["ui_surface"] = build_board_card_evidence_surface(card, pack).model_dump(mode="json")

    script = (
        _DOM_HARNESS_JS
        + f"""
const {{ renderBoard, initBoard }} = await import({json.dumps(board_js_url)});

const ids = [
  "board-wip-bar",
  "board-lane-filter",
  "board-new-card-btn",
  "board-col-count-ideas", "board-col-ideas",
  "board-col-count-backlog", "board-col-backlog",
  "board-col-count-planning", "board-col-planning",
  "board-col-count-building", "board-col-building",
  "board-col-count-review", "board-col-review",
  "board-col-count-done", "board-col-done",
  "board-parked-count", "board-parked-list",
  "board-new-modal", "board-new-form", "board-new-title", "board-new-desc",
  "board-new-lane", "board-new-runner", "board-new-status", "board-new-risk",
  "board-new-priority", "board-new-repo", "board-new-cancel", "board-new-cancel-top",
  "board-detail-dialog", "board-detail-title", "board-detail-close", "board-detail-body",
  "board-downgrade-dialog", "board-downgrade-summary", "board-downgrade-cancel", "board-downgrade-confirm",
];
for (const id of ids) {{
  const tag = id.includes("dialog") || id.includes("modal") ? "dialog"
    : (id.includes("select") || id.endsWith("-lane") || id.endsWith("-runner") || id.endsWith("-status") || id.endsWith("-risk") || id === "board-lane-filter" ? "select"
    : (id.endsWith("-form") ? "form" : (id.endsWith("-desc") ? "textarea" : (id.endsWith("-title") || id.endsWith("-priority") || id.endsWith("-repo") ? "input" : "div"))));
  const n = document.createElement(tag);
  n.setAttribute("id", id);
  document.documentElement.appendChild(n);
  registerTree(n);
}}

const fetchCalls = [];
const cardReview = {json.dumps(card)};
const packObj = {json.dumps(pack)};
const state = {{
  board: {{
    wip: {{
      local_planning: 1, local_building: 0, local_planning_cap: 1, local_building_cap: 1,
      cloud_planning: 0, cloud_building: 1, cloud_verifying: 1, cloud_planning_cap: 3, cloud_building_cap: 3, cloud_verifying_cap: 3,
    }},
    cards: [
      {{ id: "WK-019b0000-0000-7000-8000-000000000001", short_id: "WK-0001", title: "<script>xss</script>", lane: "LOCAL", runner: "lifeos-local", status: "ideas", risk_level: "low" }},
      {{ id: "WK-019b0000-0000-7000-8000-000000000002", short_id: "WK-0002", title: "Plan awaiting OK", lane: "LOCAL", runner: "lifeos-local", status: "planned", plan_approved: false, risk_level: "high" }},
      {{ id: "WK-019b0000-0000-7000-8000-000000000003", short_id: "WK-0003", title: "Active Verify", lane: "CLOUD", runner: "omp-cloud", status: "verifying", risk_level: "low" }},
      cardReview,
      {{ id: "WK-019b0000-0000-7000-8000-000000000005", short_id: "WK-0005", title: "Parked task", lane: "LOCAL", runner: "lifeos-local", status: "parked", park_reason: "blocked", resume_status: "backlog", risk_level: "low" }},
    ],
  }},
}};

globalThis.fetch = async (url, opts = {{}}) => {{
  fetchCalls.push({{ url, method: opts.method || "GET", headers: opts.headers || {{}}, body: opts.body ? JSON.parse(opts.body) : null }});
  if (url.endsWith("/cards/" + encodeURIComponent(cardReview.id))) {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{ card: cardReview, evidence_packs: [packObj], events: [] }}),
    }};
  }}
  return {{
    ok: true,
    status: 200,
    json: async () => ({{ ok: true, card: cardReview }}),
  }};
}};

const ctrl = initBoard({{
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  csrfToken: "csrf-123",
  showToast: () => {{}},
  loadOverview: () => {{}},
}});
ctrl.render(state);

const wipText = document.getElementById("board-wip-bar").textContent;
const ideasText = document.getElementById("board-col-ideas").textContent;
const planningText = document.getElementById("board-col-planning").textContent;
const buildingText = document.getElementById("board-col-building").textContent;
const parkedText = document.getElementById("board-parked-list").textContent;

await ctrl.openCardDetail(cardReview.id);
const detailBody = document.getElementById("board-detail-body");
const hasSurface = detailBody.querySelectorAll(".a2ui-surface").length === 1;
const unverifiedRows = detailBody.querySelectorAll(".criterion-unverified").length;

// Switch to Test Evidence subtab
detailBody.querySelector("#board-subtab-test").click();
const testText = detailBody.textContent;

// Switch to Source Diff subtab: collapsed by default, lazy-loads sandboxed iframe WITHOUT allow-same-origin
detailBody.querySelector("#board-subtab-diff").click();
const iframesBeforeOpen = detailBody.querySelectorAll("iframe").length;
const diffDetails = detailBody.querySelector(".board-diff-details");
diffDetails.open = true;
diffDetails.dispatchEvent({{ type: "toggle", target: diffDetails }});
const iframesAfterOpen = detailBody.querySelectorAll("iframe");
const iframeSandbox = iframesAfterOpen[0] ? iframesAfterOpen[0].getAttribute("sandbox") : "";
const iframeSrc = iframesAfterOpen[0] ? iframesAfterOpen[0].getAttribute("src") : "";

// Trigger Ship action
const shipBtn = detailBody.querySelectorAll("button").find((b) => b.textContent.includes("Ship"));
await shipBtn.click();

// Trigger Change Lane LOCAL -> CLOUD downgrade confirmation
const changeLaneBtn = detailBody.querySelectorAll("button").find((b) => b.textContent === "Change Lane");
const selects = detailBody.querySelectorAll("select");
const laneSel = selects.find((s) => s.getAttribute("aria-label") === "Target lane");
laneSel.value = "CLOUD";
await changeLaneBtn.click();
const downgradeOpen = document.getElementById("board-downgrade-dialog").getAttribute("open") !== null;
await document.getElementById("board-downgrade-confirm").click();

console.log(JSON.stringify({{
  wipText,
  ideasText,
  planningText,
  buildingText,
  parkedText,
  hasSurface,
  unverifiedRows,
  testTextHasCmd: testText.includes("pytest tests/unit/test_board_ui.py -v"),
  iframesBeforeOpen,
  iframesAfterOpenCount: iframesAfterOpen.length,
  iframeSandbox,
  iframeSrc,
  downgradeOpen,
  fetchCalls,
}}));
"""
    )
    res = _run_node_module_test(script)
    assert "LOCALPlan 1/1 · Build 0/1" in res["wipText"]
    assert "CLOUDPlan 0/3 · Build 1/3 · Verify 1/3" in res["wipText"]
    assert "<script>xss</script>" in res["ideasText"]
    assert "Needs Plan OK" in res["planningText"]
    assert "Verifying…" in res["buildingText"]
    assert "Parked task" in res["parkedText"]
    assert res["hasSurface"] is True
    assert res["unverifiedRows"] == 1
    assert res["testTextHasCmd"] is True
    assert res["iframesBeforeOpen"] == 0
    assert res["iframesAfterOpenCount"] == 1
    assert res["iframeSandbox"] == "allow-scripts"
    assert "allow-same-origin" not in res["iframeSandbox"]
    assert res["iframeSrc"] == f"/ui/board/cards/{card['id']}/evidence/{pack['id']}/diff.html"
    assert res["downgradeOpen"] is True

    ship_call = next(c for c in res["fetchCalls"] if c["url"].endswith("/ship"))
    assert ship_call["headers"]["X-UI-CSRF"] == "csrf-123"
    lane_call = next(c for c in res["fetchCalls"] if c["url"].endswith("/lane"))
    assert lane_call["body"]["lane"] == "CLOUD"
    assert lane_call["body"]["confirm_downgrade"] is True


def test_board_gate_inform_review_button_opens_card_drawer_in_node() -> None:
    """Verify board-gate Information cards render a Review button that switches to Work Items and opens the drawer."""
    activity_js_url = (JS_DIR / "activity.js").resolve().as_uri()
    board_js_url = (JS_DIR / "board.js").resolve().as_uri()
    from tests.unit.test_gateway_ui import _DOM_HARNESS_JS, _run_node_module_test

    card = _sample_card(status="review", lane="LOCAL", plan_approved=True)
    pack = _sample_evidence_pack()
    pack["ui_surface"] = build_board_card_evidence_surface(card, pack).model_dump(mode="json")

    script = (
        _DOM_HARNESS_JS
        + f"""
const {{ renderNews }} = await import({json.dumps(activity_js_url)});
const {{ initBoard }} = await import({json.dumps(board_js_url)});

for (const id of [
  "informs-filter-unread",
  "informs-filter-all",
  "informs-collapse-toggle-btn",
  "mark-all-read-btn",
  "work-complete-toggle-btn",
  "informs-container",
  "audit-events-count",
  "news-search",
  "events-tbody",
  "tab-news",
  "tab-board",
  "panel-news",
  "panel-board",
  "board-wip-bar",
  "board-lane-filter",
  "board-new-card-btn",
  "board-col-count-ideas", "board-col-ideas",
  "board-col-count-backlog", "board-col-backlog",
  "board-col-count-planning", "board-col-planning",
  "board-col-count-building", "board-col-building",
  "board-col-count-review", "board-col-review",
  "board-col-count-done", "board-col-done",
  "board-parked-count", "board-parked-list",
  "board-new-modal", "board-new-form", "board-new-title", "board-new-desc",
  "board-new-lane", "board-new-runner", "board-new-status", "board-new-risk",
  "board-new-priority", "board-new-repo", "board-new-cancel", "board-new-cancel-top",
  "board-detail-dialog", "board-detail-title", "board-detail-close", "board-detail-body",
  "board-downgrade-dialog", "board-downgrade-summary", "board-downgrade-cancel", "board-downgrade-confirm",
]) {{
  const tag = id.includes("dialog") || id.includes("modal") ? "dialog"
    : (id.endsWith("tbody") ? "tbody" : (id === "news-search" ? "input" : "div"));
  const n = document.createElement(tag);
  n.setAttribute("id", id);
  document.documentElement.appendChild(n);
  registerTree(n);
}}

const cardReview = {json.dumps(card)};
const packObj = {json.dumps(pack)};
globalThis.fetch = async (url) => {{
  if (url.endsWith("/cards/" + encodeURIComponent(cardReview.id))) {{
    return {{
      ok: true,
      status: 200,
      json: async () => ({{ card: cardReview, evidence_packs: [packObj], events: [] }}),
    }};
  }}
  return {{ ok: true, status: 200, json: async () => ({{ ok: true }}) }};
}};

const boardCtrl = initBoard({{
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  csrfToken: "tok",
  showToast: () => {{}},
  loadOverview: () => {{}},
}});

let switchedToBoard = false;
const state = {{
  work_complete_enabled: true,
  board: {{ cards: [cardReview], wip: {{}} }},
  informs: [
    {{
      id: "IN-019b0000-0000-7000-8000-00000000aa10",
      tier: "info",
      title: "Ready for Review: WK-aa01",
      body: "Evidence pack attached.",
      source: "board",
      delivery_status: "delivered",
      read_at: null,
      created_at: "2026-12-17T20:00:00Z",
      metadata: {{ board_card_id: cardReview.id, board_gate: "review_ship", board_lane: "LOCAL" }},
    }},
    {{
      id: "IN-019b0000-0000-7000-8000-00000000bb20",
      tier: "info",
      title: "General info without board card",
      body: "No review button expected.",
      source: "worker",
      delivery_status: "delivered",
      read_at: null,
      created_at: "2026-12-17T20:01:00Z",
    }},
  ],
  events: [],
}};

renderNews({{
  state,
  el: makeEl,
  fmtTime: (x) => String(x || ""),
  postAction: async () => ({{ ok: true }}),
  showToast: () => {{}},
  loadOverview: () => {{}},
  informsFilter: "unread",
  onReviewBoardCard: async (cardId) => {{
    switchedToBoard = true;
    await boardCtrl.openCardDetail(cardId);
  }},
}});

const cards = document.getElementById("informs-container").querySelectorAll(".inform-card");
const firstCardReviewBtns = cards[0].querySelectorAll("button").filter((b) => b.textContent === "Review");
const secondCardReviewBtns = cards[1].querySelectorAll("button").filter((b) => b.textContent === "Review");

await firstCardReviewBtns[0].click();
await new Promise((r) => setTimeout(r, 20));

const dialogOpen = document.getElementById("board-detail-dialog").getAttribute("open") !== null;
const detailTitle = document.getElementById("board-detail-title").textContent;
const detailBodyText = document.getElementById("board-detail-body").textContent;

console.log(JSON.stringify({{
  firstReviewBtnCount: firstCardReviewBtns.length,
  secondReviewBtnCount: secondCardReviewBtns.length,
  firstBtnCardId: firstCardReviewBtns[0].getAttribute("data-board-card-id"),
  switchedToBoard,
  dialogOpen,
  detailTitle,
  hasEvidenceSurface: detailBodyText.includes("GOAL: PARTIAL"),
}}));
"""
    )
    res = _run_node_module_test(script)
    assert res["firstReviewBtnCount"] == 1
    assert res["secondReviewBtnCount"] == 0
    assert res["firstBtnCardId"] == card["id"]
    assert res["switchedToBoard"] is True
    assert res["dialogOpen"] is True
    assert "WK-aa01" in res["detailTitle"]
    assert res["hasEvidenceSurface"] is True
