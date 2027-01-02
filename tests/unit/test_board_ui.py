"""Unit tests for Hybrid Work Board Evidence Pack UiSurface, /v1/board/* API, and board.js."""

from __future__ import annotations

import io
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from PIL import Image
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import default_stage_routes
from mypai.gateway.card_renderer import render_ui_surface_png
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.events import UiEventBus
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.role_auth import RoleBearerAuthMiddleware, RoleTokenRegistry
from mypai.gateway.routes.board import build_board_routes
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.ui_surface import (
    build_board_card_evidence_surface,
    parse_ui_surface,
    render_evidence_pack_surface,
)
from tests.unit.gateway_stubs import StubChatController
from tests.unit.test_board import InMemoryBoardDb

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


class _FakeChannel:
    name = "signal"
    sse_connected = True


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


def _sample_card(
    card_id: str = "WK-019b0000-0000-7000-8000-00000000aa01",
    *,
    privacy_scope: str = "private_required",
    status: str = "review",
    plan_approved: bool = True,
    risk_level: str = "high",
) -> dict[str, Any]:
    scope = "non_private" if privacy_scope == "non_private" else "private_required"
    return {
        "id": card_id,
        "short_id": f"WK-{card_id[-4:]}",
        "title": "Harden gateway CSRF checks",
        "description": "Ensure all UI mutations verify Origin and X-CSRF-Token.",
        "source": "principal",
        "privacy_scope": scope,
        "stage_routes": default_stage_routes(scope).model_dump(mode="json"),
        "status": status,
        "priority": 120,
        "risk_level": risk_level,
        "repo_path": "/home/wuxxin/agent-shared/code/mypai",
        "plan_id": "PL-019b0000-0000-7000-8000-00000000bb01",
        "plan_approved": plan_approved,
        "build_commit_sha": "abcdef1234567890fedcba0987654321",
        "attempt_count": 2,
        "revision_count": 1,
        "revisions_json": [
            {
                "revision_no": 1,
                "kind": "adjust",
                "feedback": "Tighten CSRF header check",
                "target_stage": "build",
                "requested_by": "principal",
                "base_commit_sha": "abcdef1234567890fedcba0987654321",
                "created_at": "2026-12-21T18:00:00Z",
            }
        ],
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
        "validity_json": {
            "verdict": "needs_principal",
            "confidence": "medium",
            "reasoning": "High-risk CSRF change requires manual Principal sign-off.",
            "checks": ["confinement", "csrf"],
            "model": "qwen3.8-flash-next",
            "duration_ms": 1420,
            "shadow_mode": True,
            "auto_approved": False,
        },
        "summary_json": {
            "goal": {
                "goal_status": "partial",
                "summary": "Core guards verified; manual UI walkthrough pending.",
                "criteria": [
                    {
                        "criterion": "All board POST routes enforce auth",
                        "verdict": "PASS",
                        "evidence": "test_board_guardrails passed",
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


def test_build_board_card_evidence_surface_with_validity_gate_and_pillow_render() -> None:
    """Canonical Evidence Pack UiSurface renders hybrid privacy_scope, Validity Gate & PNG card."""
    card = _sample_card()
    pack = _sample_evidence_pack()
    assert render_evidence_pack_surface is build_board_card_evidence_surface
    surface = render_evidence_pack_surface(card, pack)

    parsed = parse_ui_surface(surface.model_dump(mode="json"))
    assert parsed.version == "a2ui/0.8"
    assert "WK-aa01" in (parsed.title or "")

    flat_json = json.dumps(parsed.model_dump(mode="json"))
    assert "GOAL: PARTIAL" in flat_json
    assert "TESTS: PASS" in flat_json
    assert "PRIVATE (LOCAL)" in flat_json
    assert "VALIDITY: NEEDS PRINCIPAL" in flat_json
    assert "High-risk CSRF change requires manual Principal sign-off." in flat_json
    assert "Attempt #2" in flat_json
    assert "1 UNVERIFIED" in flat_json
    assert "PL-bb01" in flat_json
    assert "abcdef123456" in flat_json
    assert "1 pass / 1 fail / 1 unverified" in flat_json

    png_bytes = render_ui_surface_png(parsed.model_dump(mode="json"), width=680)
    assert png_bytes.startswith(PNG_MAGIC)
    img = Image.open(io.BytesIO(png_bytes))
    assert img.width == 680


def test_board_v1_routes_crud_revision_and_privacy_scope(tmp_path: Path) -> None:
    """Directly exercise /v1/board/* routes cleanly without touching T1 routes/ui.py."""
    cfg = GatewayConfig(
        token_admin="secret-bearer",
        ui_password="pw",
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
        ),
    )
    db = InMemoryBoardDb()
    bus = UiEventBus()
    board = BoardService(cfg, db, event_bus=bus)
    pres = PrincipalPresenceState(cfg.presence)
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password=cfg.ui_password)
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, db),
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
        event_bus=bus,
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
        probe_external_overview=False,
        board=board,
    )
    registry = RoleTokenRegistry()
    registry.seed_token("admin", "secret-bearer")
    app = Starlette(
        routes=build_board_routes(ctx),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    client = TestClient(app, headers={"Authorization": "Bearer secret-bearer"})

    # Create non_private card
    r_create = client.post(
        "/v1/board/cards",
        json={
            "title": "Hybrid Card",
            "description": "Cloud build with local validity gate",
            "privacy_scope": "non_private",
            "status": "ideas",
        },
    )
    assert r_create.status_code == 201
    cid = r_create.json()["card"]["id"]
    assert r_create.json()["card"]["privacy_scope"] == "non_private"

    # List filtered by privacy_scope
    r_list = client.get("/v1/board/cards?privacy_scope=non_private")
    assert r_list.status_code == 200
    assert len(r_list.json()["cards"]) == 1

    # Escalate to private_required via /privacy-scope
    r_esc = client.post(
        f"/v1/board/cards/{cid}/privacy-scope",
        json={"privacy_scope": "private_required"},
    )
    assert r_esc.status_code == 200
    assert r_esc.json()["card"]["privacy_scope"] == "private_required"

    # Move card to review & submit structured request-changes (extend)
    db.cards[cid]["status"] = "review"
    r_rc = client.post(
        f"/v1/board/cards/{cid}/request-changes",
        json={"kind": "extend", "feedback": "Add metrics counter", "skip_replan": True},
    )
    assert r_rc.status_code == 200
    card_after = r_rc.json()["card"]
    assert card_after["status"] == "planned"
    assert card_after["revision_count"] == 1
    assert card_after["revisions_json"][0]["kind"] == "extend"

    # Legacy /lane and /routing routes return 404
    assert client.post(f"/v1/board/cards/{cid}/lane", json={}).status_code == 404
    assert client.post(f"/v1/board/cards/{cid}/routing", json={}).status_code == 404

    # Plan-stage request-changes on planned card works cleanly
    r_plan_rc = client.post(
        f"/v1/board/cards/{cid}/request-changes",
        json={"feedback": "Tighten plan scope"},
    )
    assert r_plan_rc.status_code == 200
    assert r_plan_rc.json()["card"]["status"] == "backlog"

    # Plan, artifacts, and strictly read-only run endpoints work
    assert client.get(f"/v1/board/cards/{cid}/plan").status_code == 200
    assert client.get(f"/v1/board/cards/{cid}/artifacts").status_code == 200
    assert client.get(f"/v1/board/cards/{cid}/run").status_code == 200
    assert client.post(f"/v1/board/cards/{cid}/run", json={}).status_code == 405
