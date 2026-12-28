"""Security & guardrail tests for /v1/board/*, /internal/board/*, privacy_scope & downgrade boundaries."""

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
    BoardPrivacyScopeUpdateRequest,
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
        token_dagu_internal=bearer_token,
        board=BoardConfig(
            local_work_root=tmp_path / "private-lifeos" / "WORK",
            cloud_work_root=tmp_path / "cloud-state" / "work",
            max_attempts=2,
        ),
    )
    db = InMemoryBoardDb()
    bus = UiEventBus()
    board = BoardService(cfg, db, event_bus=bus)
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


def test_bearer_auth_and_legacy_lane_route_purged(tmp_path: Path) -> None:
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

    # Valid Bearer token -> 200; legacy /lane and /routing aliases are purged (404)
    good_hdr = {"Authorization": "Bearer gw-secret-token"}
    resp = client.get("/v1/board/cards", headers=good_hdr)
    assert resp.status_code == 200
    assert resp.json()["cards"] == []
    assert client.post("/v1/board/cards/WK-1234/lane", headers=good_hdr, json={}).status_code == 404
    assert (
        client.post("/v1/board/cards/WK-1234/routing", headers=good_hdr, json={}).status_code == 404
    )


@pytest.mark.asyncio
async def test_authorize_stage_fail_fast_guards(tmp_path: Path) -> None:
    client, board, db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    local_card = await board.create_card(
        BoardCardCreateRequest(
            title="Private LifeOS task",
            description="Sensitive local data",
            privacy_scope="private_required",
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
        stage="plan",
        from_status="backlog",
        to_status="planning",
        stage_lane="LOCAL",
        dagu_dag="plan-local",
        dagu_run_id="wb-plan-local-1",
    )

    # 2. Cross-lane (private_required card requested by CLOUD DAG) -> hard 403 Forbidden!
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
    assert str((tmp_path / "private-lifeos" / "WORK" / cid).resolve()) == body["work_root"]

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
async def test_privacy_scope_downgrade_boundary_and_no_symlink_copy(tmp_path: Path) -> None:
    client, board, db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    local_card = await board.create_card(
        BoardCardCreateRequest(
            title="Private local card",
            description="Only approved spec may copy on downgrade",
            privacy_scope="private_required",
            status="ideas",
        )
    )
    cid = local_card["id"]
    plan_id = "PL-0195a000-0000-7000-8000-000000000077"
    await db.update_board_card(cid, {"plan_id": plan_id})

    local_plan_path = tmp_path / "private-lifeos" / "WORK" / cid / "plans" / f"{plan_id}.json"
    local_plan_path.parent.mkdir(parents=True, exist_ok=True)
    local_plan_path.write_text(json.dumps({"goal": "Test goal"}), encoding="utf-8")

    # 1. Agent API /privacy-scope CANNOT downgrade private_required -> non_private even with spoofed header!
    r_spoof = client.post(
        f"/v1/board/cards/{cid}/privacy-scope",
        headers={**hdr, "X-MyPAI-Source": "principal"},
        json={"privacy_scope": "non_private", "confirm_downgrade": True},
    )
    assert r_spoof.status_code == 403

    # 2. Agent API /promote CANNOT downgrade private_required -> non_private either!
    r_prom_spoof = client.post(
        f"/v1/board/cards/{cid}/promote",
        headers={**hdr, "X-MyPAI-Source": "principal"},
        json={"privacy_scope": "non_private", "confirm_downgrade": True},
    )
    assert r_prom_spoof.status_code == 403

    # 3. Principal without confirm_downgrade=True is STILL rejected with 403!
    with pytest.raises(BoardForbiddenError):
        await board.update_privacy_scope(
            cid,
            BoardPrivacyScopeUpdateRequest(privacy_scope="non_private", confirm_downgrade=False),
            actor="principal",
        )

    # 4. private_required with CLOUD stage_routes rejected with 422 on canonical /privacy-scope!
    r_bad_routes = client.post(
        f"/v1/board/cards/{cid}/privacy-scope",
        headers=hdr,
        json={
            "privacy_scope": "private_required",
            "stage_routes": {
                "intake": {"lane": "LOCAL", "runner": "lifeos-local"},
                "plan": {"lane": "CLOUD", "runner": "agy"},
                "build": {"lane": "LOCAL", "runner": "lifeos-local"},
                "verify": {"lane": "LOCAL", "runner": "lifeos-local"},
                "ship": {"lane": "LOCAL", "runner": "lifeos-local"},
            },
        },
    )
    assert r_bad_routes.status_code == 422

    # 5. Principal WITH confirm_downgrade=True succeeds & copies plain JSON files (NO symlinks!)
    downgraded = await board.update_privacy_scope(
        cid,
        BoardPrivacyScopeUpdateRequest(privacy_scope="non_private", confirm_downgrade=True),
        actor="principal",
    )
    assert downgraded["privacy_scope"] == "non_private"
    assert downgraded["stage_routes"]["plan"] == {"lane": "CLOUD", "runner": "agy"}
    assert downgraded["stage_routes"]["ship"] == {"lane": "LOCAL", "runner": "lifeos-local"}

    cloud_root = tmp_path / "cloud-state" / "work" / cid
    cloud_spec = cloud_root / "card-spec.json"
    cloud_plan = cloud_root / "plans" / f"{plan_id}.json"
    assert cloud_spec.is_file() and not cloud_spec.is_symlink()
    assert cloud_plan.is_file() and not cloud_plan.is_symlink()
    assert json.loads(cloud_plan.read_text(encoding="utf-8")) == {"goal": "Test goal"}

    # 6. Agent API CAN escalate non_private -> private_required (forces ALL stages LOCAL/lifeos-local)
    r_esc = client.post(
        f"/v1/board/cards/{cid}/privacy-scope",
        headers=hdr,
        json={"privacy_scope": "private_required"},
    )
    assert r_esc.status_code == 200
    esc_card = r_esc.json()["card"]
    assert esc_card["privacy_scope"] == "private_required"
    for stage in ("intake", "plan", "build", "verify", "ship"):
        assert esc_card["stage_routes"][stage] == {"lane": "LOCAL", "runner": "lifeos-local"}


@pytest.mark.asyncio
async def test_stage_complete_failure_and_intake_privacy_direction(tmp_path: Path) -> None:
    client, board, db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    priv_card = await board.create_card(
        BoardCardCreateRequest(
            title="Raw local idea",
            description="Needs intake classification",
            privacy_scope="private_required",
            status="ideas",
        )
    )
    cid = priv_card["id"]

    # Automated intake attempting privacy_scope="non_private" on private_required MUST stay private_required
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
                "privacy_scope": "non_private",
                "priority": 180,
                "risk_level": "high",
            },
        ),
    )
    assert res_intake["card"]["privacy_scope"] == "private_required"
    assert res_intake["card"]["title"] == "Classified idea"
    assert res_intake["card"]["priority"] == 180
    assert res_intake["card"]["risk_level"] == "high"

    # Automated intake CAN escalate non_private -> private_required (forcing all stages LOCAL)
    pub_card = await board.create_card(
        BoardCardCreateRequest(
            title="Seemingly public idea",
            description="Actually mentions private email",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    await db.update_board_card(
        pub_card["id"], {"active_dagu_run_id": "wb-intake-2", "active_dagu_dag": "intake-local"}
    )
    res_esc = await board.complete_stage(
        pub_card["id"],
        BoardStageCompleteRequest(
            stage="intake",
            lane="LOCAL",
            dagu_run_id="wb-intake-2",
            outcome="ok",
            artifacts={"privacy_scope": "private_required"},
        ),
    )
    assert res_esc["card"]["privacy_scope"] == "private_required"
    assert res_esc["card"]["stage_routes"]["build"] == {"lane": "LOCAL", "runner": "lifeos-local"}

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
            "error": "LLM timeout [failed_steps=generate_plan]",
        },
    )
    assert r1.status_code == 200
    assert r1.json()["card"]["status"] == "backlog"
    assert r1.json()["card"]["attempt_count"] == 1
    assert "generate_plan" in r1.json()["card"]["last_error"]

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


@pytest.mark.asyncio
async def test_v1_board_parity_routes_diff_html_readonly_run_and_merge_409(tmp_path: Path) -> None:
    client, board, db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    priv = await board.create_card(
        BoardCardCreateRequest(
            title="Private Card",
            description="Sensitive",
            privacy_scope="private_required",
            status="ideas",
        )
    )
    pub = await board.create_card(
        BoardCardCreateRequest(
            title="Public Card",
            description="Open",
            privacy_scope="non_private",
            status="ideas",
        )
    )

    # POST /v1/board/cards/{target}/merge hard-refuses private_required -> non_private with 409!
    r_priv_merge = client.post(
        f"/v1/board/cards/{pub['id']}/merge",
        headers=hdr,
        json={"source_id": priv["id"]},
    )
    assert r_priv_merge.status_code == 409

    # GET /v1/board/cards/{id}/run is strictly GET-only (POST -> 405)
    assert client.get(f"/v1/board/cards/{pub['id']}/run", headers=hdr).status_code == 200
    assert client.post(f"/v1/board/cards/{pub['id']}/run", headers=hdr, json={}).status_code == 405

    # /v1/board/cards/{id}/evidence/{pack_id}/diff.html parity + symlink 403
    ev_dir = tmp_path / "cloud-state" / "work" / pub["id"] / "evidence" / "1"
    ev_dir.mkdir(parents=True)
    (ev_dir / "diff.html").write_text("<html><body>v1 diff</body></html>", encoding="utf-8")
    await db.create_board_evidence_pack(
        pack_id="EP-v1-ok",
        card_id=pub["id"],
        attempt_no=1,
        dagu_run_id="r-1",
        plan_id="PL-1",
        build_commit_sha="abc",
        goal_status="pass",
        test_status="pass",
        artifact_dir=str(ev_dir),
        summary_json={},
    )
    r_diff = client.get(
        f"/v1/board/cards/{pub['id']}/evidence/EP-v1-ok/diff.html",
        headers=hdr,
    )
    assert r_diff.status_code == 200
    assert "v1 diff" in r_diff.text
    assert "sandbox allow-scripts" in r_diff.headers["content-security-policy"]

    # P2-1 regression: cross-card artifact_dir and intermediate symlinked dir rejected with 403
    other_pub = await board.create_card(
        BoardCardCreateRequest(
            title="Other pub card",
            description="d",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    other_ev = tmp_path / "cloud-state" / "work" / other_pub["id"] / "evidence" / "1"
    other_ev.mkdir(parents=True)
    (other_ev / "diff.html").write_text(
        "<html><body>other card diff</body></html>", encoding="utf-8"
    )
    await db.create_board_evidence_pack(
        pack_id="EP-v1-cross-card",
        card_id=pub["id"],
        attempt_no=2,
        dagu_run_id="r-2",
        plan_id="PL-1",
        build_commit_sha="abc",
        goal_status="pass",
        test_status="pass",
        artifact_dir=str(other_ev),
        summary_json={},
    )
    r_cross = client.get(
        f"/v1/board/cards/{pub['id']}/evidence/EP-v1-cross-card/diff.html",
        headers=hdr,
    )
    assert r_cross.status_code == 403

    sym_card = await board.create_card(
        BoardCardCreateRequest(
            title="Symlink dir card",
            description="d",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    sym_root = tmp_path / "cloud-state" / "work" / sym_card["id"]
    sym_root.mkdir(parents=True)
    (sym_root / "evidence").symlink_to(other_ev.parent)
    await db.create_board_evidence_pack(
        pack_id="EP-v1-sym-parent",
        card_id=sym_card["id"],
        attempt_no=1,
        dagu_run_id="r-3",
        plan_id="PL-1",
        build_commit_sha="abc",
        goal_status="pass",
        test_status="pass",
        artifact_dir=str(sym_root / "evidence" / "1"),
        summary_json={},
    )
    r_sym = client.get(
        f"/v1/board/cards/{sym_card['id']}/evidence/EP-v1-sym-parent/diff.html",
        headers=hdr,
    )
    assert r_sym.status_code == 403


def test_http_board_write_boundary_redacts_non_private_cards(tmp_path: Path) -> None:
    """POST/PATCH /v1/board/cards redacts PII, tokens, and private paths on non_private cards."""
    client, _board, _db = _build_client(tmp_path)
    hdr = {"Authorization": "Bearer gw-secret-token"}

    r_create = client.post(
        "/v1/board/cards",
        headers=hdr,
        json={
            "title": "Cloud card for user@example.com",
            "description": "Use sk-1234567890abcdef12345678 and ~/agent-private/lifeos/USER/a.md",
            "privacy_scope": "non_private",
            "status": "ideas",
        },
    )
    assert r_create.status_code in (200, 201)
    created = r_create.json()
    card_obj = created.get("card", created)
    assert "user@example.com" not in card_obj["title"]
    assert "sk-1234567890" not in card_obj["description"]
    assert "agent-private" not in card_obj["description"]

    r_patch = client.patch(
        f"/v1/board/cards/{card_obj['id']}",
        headers=hdr,
        json={"description": "Check MoodProtocol.md and call +1-415-555-0144"},
    )
    assert r_patch.status_code == 200
    patched = r_patch.json()
    patched_card = patched.get("card", patched)
    assert "MoodProtocol.md" not in patched_card["description"]
    assert "555-0144" not in patched_card["description"]
