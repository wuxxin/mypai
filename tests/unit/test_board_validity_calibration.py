"""Unit tests for Phase 13 Work-Board Validity Gate Calibration stamping and API routes."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardParkRequest,
    BoardRequestChangesRequest,
    ValidityCalibrationResponse,
)
from mypai.gateway.config import BoardConfig, GatewayConfig, ValidityGateConfig
from mypai.gateway.ids import new_evidence_pack_id, new_plan_id
from tests.unit.gateway_stubs import StubChatController
from tests.unit.test_board import InMemoryBoardDb


class CalibrationBoardDb(InMemoryBoardDb):
    """Extends InMemoryBoardDb with migration 013 outcome stamping and calibration query."""

    async def stamp_board_evidence_pack_outcome(
        self,
        card_id: str,
        *,
        principal_outcome: str,
        pack_id: str | None = None,
    ) -> dict[str, Any] | None:
        target: dict[str, Any] | None = None
        if pack_id and pack_id in self.packs and self.packs[pack_id]["card_id"] == card_id:
            target = self.packs[pack_id]
        else:
            card_packs = [p for p in self.packs.values() if p["card_id"] == card_id]
            card_packs.sort(key=lambda p: (int(p["attempt_no"]), p["created_at"]), reverse=True)
            if card_packs:
                target = card_packs[0]
        if target is None or target.get("principal_outcome") is not None:
            return None
        target["principal_outcome"] = principal_outcome
        target["principal_decided_at"] = datetime.now(timezone.utc)
        return dict(target)

    async def list_validity_evaluated_packs(
        self,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for pack in self.packs.values():
            if pack.get("validity_json") is None:
                continue
            card = self.cards.get(str(pack["card_id"]))
            if card is None:
                continue
            rows.append(
                {
                    "id": pack["id"],
                    "card_id": pack["card_id"],
                    "title": card["title"],
                    "risk_level": card["risk_level"],
                    "validity_json": pack["validity_json"],
                    "principal_outcome": pack.get("principal_outcome"),
                    "principal_decided_at": pack.get("principal_decided_at"),
                    "created_at": pack["created_at"],
                }
            )
        rows.sort(key=lambda r: r["created_at"], reverse=True)
        return rows[:limit] if limit is not None else rows


def _make_board(tmp_path: Path) -> tuple[BoardService, CalibrationBoardDb, GatewayConfig]:
    cfg = GatewayConfig(
        bearer_token="bearer-secret",
        ui_password="ui-password",
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
            validity_gate=ValidityGateConfig(enabled=True, auto_approve_low_risk=False),
        ),
    )
    db = CalibrationBoardDb()
    board = BoardService(cfg, db)
    return board, db, cfg


async def _seed_review_card(
    board: BoardService,
    db: CalibrationBoardDb,
    *,
    title: str,
    risk_level: str = "low",
    verdict: str = "approve",
    confidence: str = "high",
    auto_approved: bool = False,
    created_at: datetime | None = None,
) -> tuple[str, str]:
    card = await board.create_card(
        BoardCardCreateRequest(
            title=title,
            description=f"Desc for {title}",
            risk_level=cast(Any, risk_level),
            status="backlog",
        )
    )
    cid = card["id"]
    pid = new_evidence_pack_id()
    pack = await db.create_board_evidence_pack(
        pack_id=pid,
        card_id=cid,
        attempt_no=1,
        dagu_run_id="run-1",
        plan_id=new_plan_id(),
        build_commit_sha="deadbeef1234",
        goal_status="pass",
        test_status="pass",
        artifact_dir="/tmp/ev",
        summary_json={},
        validity_json={
            "verdict": verdict,
            "confidence": confidence,
            "reasoning": "Shadow check",
            "checks": ["tests"],
            "model": "qwen3.8-flash-next",
            "duration_ms": 250,
            "shadow_mode": not auto_approved,
            "auto_approved": auto_approved,
        },
    )
    if created_at is not None:
        db.packs[pid]["created_at"] = created_at
    db.cards[cid]["status"] = "review"
    db.cards[cid]["latest_evidence_id"] = pack["id"]
    return cid, pid


@pytest.mark.asyncio
async def test_review_outcomes_stamped_once_and_non_review_park_ignored(tmp_path: Path) -> None:
    board, db, _cfg = _make_board(tmp_path)

    # 1. ship -> 'shipped'
    c1, p1 = await _seed_review_card(board, db, title="Card Ship", verdict="approve")
    await board.ship_card(c1)
    assert db.packs[p1]["principal_outcome"] == "shipped"
    assert db.packs[p1]["principal_decided_at"] is not None

    # First-decision-wins: re-entering review and parking MUST NOT overwrite stamped pack
    first_ts = db.packs[p1]["principal_decided_at"]
    db.cards[c1]["status"] = "review"
    await board.park_card(c1, BoardParkRequest(reason="paused-in-review"))
    assert db.packs[p1]["principal_outcome"] == "shipped"
    assert db.packs[p1]["principal_decided_at"] == first_ts

    # 2. request-changes adjust -> 'adjusted'
    c2, p2 = await _seed_review_card(board, db, title="Card Adjust", verdict="approve")
    await board.request_changes(c2, BoardRequestChangesRequest(kind="adjust", feedback="Fix edge"))
    assert db.packs[p2]["principal_outcome"] == "adjusted"

    # 3. request-changes extend -> 'extended'
    c3, p3 = await _seed_review_card(board, db, title="Card Extend", verdict="needs_principal")
    await board.request_changes(c3, BoardRequestChangesRequest(kind="extend", feedback="Add logs"))
    assert db.packs[p3]["principal_outcome"] == "extended"

    # 4. request-changes replan -> 'replanned'
    c4, p4 = await _seed_review_card(board, db, title="Card Replan", verdict="revise")
    await board.request_changes(c4, BoardRequestChangesRequest(kind="replan", feedback="Rethink"))
    assert db.packs[p4]["principal_outcome"] == "replanned"

    # 5. park from review -> 'parked'
    c5, p5 = await _seed_review_card(board, db, title="Card Park Review", verdict="needs_principal")
    await board.park_card(c5, BoardParkRequest(reason="blocked"))
    assert db.packs[p5]["principal_outcome"] == "parked"

    # 6. park from backlog (NOT review) -> stays NULL
    c6, p6 = await _seed_review_card(board, db, title="Card Park Backlog", verdict="approve")
    db.cards[c6]["status"] = "backlog"
    await board.park_card(c6, BoardParkRequest(reason="someday"))
    assert db.packs[p6].get("principal_outcome") is None


@pytest.mark.asyncio
async def test_validity_calibration_metrics_matrix_cap_and_routes(tmp_path: Path) -> None:
    board, db, cfg = _make_board(tmp_path)
    base_time = datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc)

    # Low-risk approve: 3 shipped, 1 overridden (adjusted), 1 undecided -> precision 3/4 = 0.75
    for idx in range(3):
        cid, _ = await _seed_review_card(
            board,
            db,
            title=f"Low Ship {idx}",
            risk_level="low",
            verdict="approve",
            created_at=base_time + timedelta(minutes=idx),
        )
        await board.ship_card(cid)

    cid_ov, _ = await _seed_review_card(
        board,
        db,
        title="Low Override",
        risk_level="low",
        verdict="approve",
        created_at=base_time + timedelta(minutes=10),
    )
    await board.request_changes(
        cid_ov, BoardRequestChangesRequest(kind="adjust", feedback="Needed tweak")
    )

    # High-risk approve shipped (must NOT count in low_risk_approve precision!)
    cid_hi, _ = await _seed_review_card(
        board,
        db,
        title="High Risk Ship",
        risk_level="high",
        verdict="approve",
        created_at=base_time + timedelta(minutes=11),
    )
    await board.ship_card(cid_hi)

    # Add 25 more undecided low-risk evaluations to verify recent cap at 25
    for idx in range(25):
        await _seed_review_card(
            board,
            db,
            title=f"Pending {idx}",
            risk_level="low",
            verdict="needs_principal" if idx % 2 else "approve",
            created_at=base_time + timedelta(minutes=20 + idx),
        )

    cal = await board.get_validity_calibration()
    assert cal.auto_approve_low_risk is False
    assert cal.totals.evaluated == 30
    assert cal.totals.decided == 5
    assert cal.totals.undecided == 25
    assert cal.totals.auto_approved == 0

    assert cal.matrix["approve"]["shipped"] == 4  # 3 low + 1 high
    assert cal.matrix["approve"]["adjusted"] == 1
    assert cal.low_risk_approve.total == 4
    assert cal.low_risk_approve.shipped == 3
    assert cal.low_risk_approve.overridden == 1
    assert cal.low_risk_approve.precision == 0.75

    # Recent list is capped at 25 and sorted newest-first
    assert len(cal.recent) == 25
    assert cal.recent[0].title == "Pending 24"

    # Verify both Bearer /v1/board/validity-calibration and UI-cookie /ui/board/validity-calibration
    class _FakeCh:
        name = "signal"
        sse_connected = True

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

        async def list_approvals(self) -> list[dict[str, Any]]:
            return []

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeCh()),
        approvals=cast(Any, _FakeApprovals()),
        chat=StubChatController(),
        board=board,
        probe_external_overview=False,
    )
    client = TestClient(app)

    assert client.get("/v1/board/validity-calibration").status_code == 401
    r_v1 = client.get(
        "/v1/board/validity-calibration",
        headers={"Authorization": "Bearer bearer-secret"},
    )
    assert r_v1.status_code == 200
    parsed_v1 = ValidityCalibrationResponse.model_validate(r_v1.json())
    assert parsed_v1.low_risk_approve.precision == 0.75

    assert client.get("/ui/board/validity-calibration").status_code == 401
    assert (
        client.post("/ui/login", json={"username": "mypai", "password": "ui-password"}).status_code
        == 200
    )
    r_ui = client.get("/ui/board/validity-calibration")
    assert r_ui.status_code == 200
    parsed_ui = ValidityCalibrationResponse.model_validate(r_ui.json())
    assert parsed_ui.totals.evaluated == 30
