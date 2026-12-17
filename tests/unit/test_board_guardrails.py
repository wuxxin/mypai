"""Security & guardrail tests for /v1/board/*, /internal/board/*, cross-lane & downgrade boundaries."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.board import BoardForbiddenError, BoardService
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardLaneChangeRequest,
    BoardStageCompleteRequest,
)
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.events import UiEventBus
from tests.unit.test_board import InMemoryBoardDb


class _DummyChannel:
    name = "signal"
    sse_connected = True


def _build_client(
    tmp_path: Path,
    *,
    bearer_token: str = "gw-secret-token",
) -> tuple[TestClient, BoardService, InMemoryBoardDb]:
    cfg = GatewayConfig(
        bearer_token=bearer_token,
        board=BoardConfig(
            local_work_root=tmp_path / "private-lifeos" / "WORK",
            cloud_work_root=tmp_path / "cloud-state" / "work",
            max_attempts=2,
        ),
    )
    db = InMemoryBoardDb()
    bus = UiEventBus()
    board = BoardService(cfg, cast(Any, db), event_bus=bus)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _DummyChannel()),
        approvals=cast(Any, None),
        event_bus=bus,
        board=board,
        probe_external_overview=False,
    )
    return TestClient(app), board, db


def test_bearer_auth_enforced_on_v1_and_internal_board_routes(tmp_path: Path) -> None:
    client, _board, _db = _build_client(tmp_path)

    # Missing Bearer token -> 401 on both /v1/board/* and /internal/board/*
    assert client.get("/v1/board/cards").status_code == 401
    assert client.post("/internal/board/cards/WK-1234/authorize-stage", json={}).status_code == 401
    assert client.post("/internal/board/cards/WK-1234/stage-complete", json={}).status_code == 401

    # Wrong Bearer token -> 403
    bad_hdr = {"Authorization": "Bearer wrong-token"}
    assert client.get("/v1/board/cards", headers=bad_hdr).status_code == 403
    assert (
        client.post(
            "/internal/board/cards/WK-1234/authorize-stage",
            headers=bad_hdr,
            json={"stage": "plan", "lane": "LOCAL", "dagu_run_id": "r1"},
        ).status_code
        == 403
    )

    # Valid Bearer token -> 200
    good_hdr = {"Authorization": "Bearer gw-secret-token"}
    resp = client.get("/v1/board/cards", headers=good_hdr)
    assert resp.status_code == 200
    assert resp.json()["cards"] == []


@pytest.mark.asyncio
async def test_authorize_stage_fail_fast_guards(tmp_path: Path) -> None:
    client, board, db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    local_card = await board.create_card(
        BoardCardCreateRequest(
            title="Private LifeOS task",
            description="Sensitive local data",
            lane="LOCAL",
            status="backlog",
        )
    )
    cid = local_card["id"]

    # 1. Manual run without active_dagu_run_id -> 409 Conflict
    r_no_run = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={"stage": "plan", "lane": "LOCAL", "dagu_run_id": "manual-run-1"},
    )
    assert r_no_run.status_code == 409

    # Claim card legitimately for plan-local
    await db.claim_next_dispatchable_card(
        from_status="backlog",
        to_status="planning",
        lane="LOCAL",
        dagu_dag="plan-local",
        dagu_run_id="wb-plan-local-1",
    )

    # 2. Cross-lane (LOCAL card requested by CLOUD DAG) -> hard 403 Forbidden!
    r_cross = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={"stage": "plan", "lane": "CLOUD", "dagu_run_id": "wb-plan-local-1"},
    )
    assert r_cross.status_code == 403

    # 3. Wrong run ID -> 409 Conflict
    r_wrong_run = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={"stage": "plan", "lane": "LOCAL", "dagu_run_id": "wb-other-run"},
    )
    assert r_wrong_run.status_code == 409

    # 4. Out-of-order stage (build while card is planning) -> 409 Conflict
    r_order = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={"stage": "build", "lane": "LOCAL", "dagu_run_id": "wb-plan-local-1", "token": "PL-x"},
    )
    assert r_order.status_code == 409

    # 5. Valid authorize-stage -> 200 with kernel-isolated LOCAL work_root
    r_ok = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={"stage": "plan", "lane": "LOCAL", "dagu_run_id": "wb-plan-local-1"},
    )
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert body["ok"] is True
    assert str(tmp_path / "private-lifeos" / "WORK" / cid) == body["work_root"]

    # 6. Build stage checks plan_approved and plan_id token strictly
    await db.update_board_card(
        cid,
        {
            "status": "building",
            "plan_id": "PL-0195a000-0000-7000-8000-000000000010",
            "plan_approved": False,
            "active_dagu_run_id": "wb-build-1",
        },
    )
    r_unapproved = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={
            "stage": "build",
            "lane": "LOCAL",
            "dagu_run_id": "wb-build-1",
            "token": "PL-0195a000-0000-7000-8000-000000000010",
        },
    )
    assert r_unapproved.status_code == 409

    await db.update_board_card(cid, {"plan_approved": True})
    r_bad_tok = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={"stage": "build", "lane": "LOCAL", "dagu_run_id": "wb-build-1", "token": "PL-wrong"},
    )
    assert r_bad_tok.status_code == 409

    r_build_ok = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={
            "stage": "build",
            "lane": "LOCAL",
            "dagu_run_id": "wb-build-1",
            "token": "PL-0195a000-0000-7000-8000-000000000010",
        },
    )
    assert r_build_ok.status_code == 200

    # 7. Ship stage requires valid approval_id token (403 on missing/mismatched)
    await db.update_board_card(
        cid,
        {
            "status": "shipping",
            "approval_id": "AP-0195a000-0000-7000-8000-000000000099",
            "active_dagu_run_id": "wb-ship-1",
        },
    )
    r_ship_bad = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={"stage": "ship", "lane": "LOCAL", "dagu_run_id": "wb-ship-1", "token": "AP-forged"},
    )
    assert r_ship_bad.status_code == 403

    r_ship_ok = client.post(
        f"/internal/board/cards/{cid}/authorize-stage",
        headers=hdr,
        json={
            "stage": "ship",
            "lane": "LOCAL",
            "dagu_run_id": "wb-ship-1",
            "token": "AP-0195a000-0000-7000-8000-000000000099",
        },
    )
    assert r_ship_ok.status_code == 200


@pytest.mark.asyncio
async def test_local_to_cloud_downgrade_boundary_and_no_symlink_copy(tmp_path: Path) -> None:
    client, board, db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    # Create LOCAL card + local plan artifact
    local_card = await board.create_card(
        BoardCardCreateRequest(
            title="Private local card",
            description="Only approved spec may copy on downgrade",
            lane="LOCAL",
            status="ideas",
        )
    )
    cid = local_card["id"]
    plan_id = "PL-0195a000-0000-7000-8000-000000000077"
    await db.update_board_card(cid, {"plan_id": plan_id})

    local_plan_path = tmp_path / "private-lifeos" / "WORK" / cid / "plans" / f"{plan_id}.json"
    local_plan_path.parent.mkdir(parents=True, exist_ok=True)
    local_plan_path.write_text(json.dumps({"goal": "Test goal"}), encoding="utf-8")

    # 1. Agent API /v1/board/cards/{id}/lane CANNOT downgrade LOCAL -> CLOUD even with confirm_downgrade + spoofed header!
    r_spoof = client.post(
        f"/v1/board/cards/{cid}/lane",
        headers={**hdr, "X-MyPAI-Source": "principal"},
        json={"lane": "CLOUD", "confirm_downgrade": True},
    )
    assert r_spoof.status_code == 403

    # 2. Agent API /v1/board/cards/{id}/promote CANNOT downgrade LOCAL -> CLOUD either!
    r_prom_spoof = client.post(
        f"/v1/board/cards/{cid}/promote",
        headers={**hdr, "X-MyPAI-Source": "principal"},
        json={"lane": "CLOUD", "confirm_downgrade": True},
    )
    assert r_prom_spoof.status_code == 403

    # 3. Principal without confirm_downgrade=True is STILL rejected with 403!
    with pytest.raises(BoardForbiddenError):
        await board.change_lane(
            cid,
            BoardLaneChangeRequest(lane="CLOUD", confirm_downgrade=False),
            actor="principal",
        )

    # 4. Principal WITH confirm_downgrade=True succeeds & copies plain JSON files (NO symlinks!)
    downgraded = await board.change_lane(
        cid,
        BoardLaneChangeRequest(lane="CLOUD", confirm_downgrade=True),
        actor="principal",
    )
    assert downgraded["lane"] == "CLOUD"
    assert downgraded["runner"] == "agy"

    cloud_root = tmp_path / "cloud-state" / "work" / cid
    cloud_spec = cloud_root / "card-spec.json"
    cloud_plan = cloud_root / "plans" / f"{plan_id}.json"
    assert cloud_spec.is_file() and not cloud_spec.is_symlink()
    assert cloud_plan.is_file() and not cloud_plan.is_symlink()
    assert json.loads(cloud_plan.read_text(encoding="utf-8")) == {"goal": "Test goal"}

    # 5. Agent API CAN escalate CLOUD -> LOCAL (flips runner to lifeos-local)
    r_esc = client.post(
        f"/v1/board/cards/{cid}/lane",
        headers=hdr,
        json={"lane": "LOCAL"},
    )
    assert r_esc.status_code == 200
    esc_card = r_esc.json()["card"]
    assert esc_card["lane"] == "LOCAL"
    assert esc_card["runner"] == "lifeos-local"


@pytest.mark.asyncio
async def test_stage_complete_failure_and_intake_cannot_downgrade(tmp_path: Path) -> None:
    client, board, db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    card = await board.create_card(
        BoardCardCreateRequest(
            title="Raw local idea",
            description="Needs intake classification",
            lane="LOCAL",
            status="ideas",
        )
    )
    cid = card["id"]

    # Automated intake attempting lane="CLOUD" on a LOCAL card MUST keep lane="LOCAL"
    await db.update_board_card(
        cid, {"active_dagu_run_id": "wb-intake-1", "active_dagu_dag": "intake-local"}
    )
    res_intake = await board.complete_stage(
        cid,
        BoardStageCompleteRequest(
            stage="intake",
            lane="LOCAL",
            dagu_run_id="wb-intake-1",
            outcome="ok",
            artifacts={
                "title": "Classified idea",
                "lane": "CLOUD",
                "priority": 180,
                "risk_level": "high",
            },
        ),
    )
    assert res_intake["card"]["lane"] == "LOCAL"
    assert res_intake["card"]["title"] == "Classified idea"
    assert res_intake["card"]["priority"] == 180
    assert res_intake["card"]["risk_level"] == "high"

    # Stage-complete failure over HTTP retries then parks blocked at max_attempts=2
    await db.update_board_card(
        cid, {"status": "planning", "active_dagu_run_id": "wb-fail-1", "attempt_count": 0}
    )
    r1 = client.post(
        f"/internal/board/cards/{cid}/stage-complete",
        headers=hdr,
        json={
            "stage": "plan",
            "lane": "LOCAL",
            "dagu_run_id": "wb-fail-1",
            "outcome": "fail",
            "error": "LLM timeout",
        },
    )
    assert r1.status_code == 200
    assert r1.json()["card"]["status"] == "backlog"
    assert r1.json()["card"]["attempt_count"] == 1

    await db.update_board_card(cid, {"status": "planning", "active_dagu_run_id": "wb-fail-2"})
    r2 = client.post(
        f"/internal/board/cards/{cid}/stage-complete",
        headers=hdr,
        json={
            "stage": "plan",
            "lane": "LOCAL",
            "dagu_run_id": "wb-fail-2",
            "outcome": "fail",
            "error": "LLM timeout again",
        },
    )
    assert r2.status_code == 200
    assert r2.json()["card"]["status"] == "parked"
    assert r2.json()["card"]["park_reason"] == "blocked"
    assert r2.json()["card"]["attempt_count"] == 2
