"""Unit tests for Synchronous Local LifeOS Validity Gate evaluator and BoardService integration."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardStageCompleteRequest,
    ValidityGateResult,
)
from mypai.gateway.config import BoardConfig, GatewayConfig, ValidityGateConfig
from mypai.gateway.validity_gate import ValidityGateEvaluator, can_auto_approve
from tests.unit.test_board import InMemoryBoardDb, _FakeInforms


def _sample_card_and_pack(tmp_path: Path) -> tuple[dict[str, Any], dict[str, Any], Path, Path]:
    lifeos_cwd = tmp_path / "lifeos"
    (lifeos_cwd / "USER" / "CONFIG").mkdir(parents=True)
    (lifeos_cwd / "USER" / "CONFIG" / "PREFERENCES.md").write_text(
        "- Always enforce fail-closed confinement.\n- Prefer explicit configuration.\n",
        encoding="utf-8",
    )
    (lifeos_cwd / "USER" / "GOALS.md").write_text(
        "- Keep repository public-pushable with zero private leaks.\n",
        encoding="utf-8",
    )

    work_root = tmp_path / "cloud-work" / "WK-019b0000-0000-7000-8000-00000000aa01"
    ev_dir = work_root / "evidence" / "1"
    ev_dir.mkdir(parents=True)
    (ev_dir / "changes.patch").write_text(
        "diff --git a/tests/test_x.py b/tests/test_x.py\n+def test_ok(): assert True\n",
        encoding="utf-8",
    )

    card = {
        "id": "WK-019b0000-0000-7000-8000-00000000aa01",
        "title": "Strengthen unit tests",
        "description": "Add confinement test assertions.",
        "privacy_scope": "non_private",
        "risk_level": "low",
        "revision_count": 0,
        "revisions_json": [],
    }
    pack = {
        "id": "EP-019b0000-0000-7000-8000-00000000cc01",
        "card_id": card["id"],
        "plan_id": "PL-1",
        "goal_status": "pass",
        "test_status": "pass",
        "artifact_dir": str(ev_dir),
        "summary_json": {
            "goal": {
                "summary": "All criteria verified.",
                "criteria": [
                    {"criterion": "Add assertions", "verdict": "PASS", "evidence": "pytest ok"}
                ],
            },
            "tests": {"files_changed": 1, "insertions": 12, "deletions": 0},
        },
    }
    return card, pack, work_root, lifeos_cwd


@pytest.mark.asyncio
async def test_validity_gate_evaluator_request_contract_and_lifeos_context(tmp_path: Path) -> None:
    card, pack, work_root, lifeos_cwd = _sample_card_and_pack(tmp_path)
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "url": str(request.url),
                "client_id": request.headers.get("x-client-id"),
                "body": json.loads(request.content.decode("utf-8")),
            }
        )
        return httpx.Response(
            200,
            json={
                "model": "qwen3.8-flash-next",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "approve",
                                    "confidence": "high",
                                    "reasoning": "Clean low-risk test addition with zero leaks.",
                                    "checks": ["confinement", "tests", "preferences"],
                                }
                            )
                        }
                    }
                ],
            },
        )

    cfg = GatewayConfig(
        router_base_url="http://127.0.0.1:21080/v1",
        board=BoardConfig(
            validity_gate=ValidityGateConfig(
                enabled=True,
                auto_approve_low_risk=False,
                model="qwen3.8-flash-next",
                reasoning_effort="medium",
                max_tokens=2048,
                timeout_seconds=25.0,
            )
        ),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evaluator = ValidityGateEvaluator(cfg, lifeos_cwd=lifeos_cwd, http_client=client)
        res = await evaluator.evaluate(card=card, evidence_pack=pack, work_root=work_root)

    assert res.verdict == "approve"
    assert res.confidence == "high"
    assert res.shadow_mode is True
    assert res.auto_approved is False
    assert res.model == "qwen3.8-flash-next"
    assert "confinement" in res.checks

    assert len(seen) == 1
    assert seen[0]["url"] == "http://127.0.0.1:21080/v1/chat/completions"
    assert seen[0]["client_id"] == "gateway-validity-gate"
    req_body = seen[0]["body"]
    assert req_body["model"] == "qwen3.8-flash-next"
    assert req_body["reasoning_effort"] == "medium"
    assert req_body["max_tokens"] == 2048
    user_msg = req_body["messages"][1]["content"]
    assert "Always enforce fail-closed confinement" in user_msg
    assert "public-pushable with zero private leaks" in user_msg
    assert "def test_ok()" in user_msg
    assert "1 file(s) changed (+12/-0)" in user_msg


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    ["timeout", "http_503", "invalid_json", "bad_verdict_enum"],
)
async def test_validity_gate_fails_closed_on_errors(tmp_path: Path, mode: str) -> None:
    card, pack, work_root, lifeos_cwd = _sample_card_and_pack(tmp_path)

    def handler(request: httpx.Request) -> httpx.Response:
        if mode == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        if mode == "http_503":
            return httpx.Response(503, text="backend offline")
        if mode == "invalid_json":
            return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "ship_it_now",
                                    "confidence": "high",
                                    "reasoning": "bogus enum",
                                    "checks": [],
                                }
                            )
                        }
                    }
                ]
            },
        )

    cfg = GatewayConfig(
        board=BoardConfig(validity_gate=ValidityGateConfig(auto_approve_low_risk=True))
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evaluator = ValidityGateEvaluator(cfg, lifeos_cwd=lifeos_cwd, http_client=client)
        res = await evaluator.evaluate(card=card, evidence_pack=pack, work_root=work_root)

    assert res.verdict == "needs_principal"
    assert res.confidence == "low"
    assert res.auto_approved is False
    assert "fail-closed" in res.reasoning.lower()
    assert res.checks == ["fail_closed"]


def test_can_auto_approve_strict_six_condition_matrix() -> None:
    cfg_on = ValidityGateConfig(enabled=True, auto_approve_low_risk=True)
    cfg_shadow = ValidityGateConfig(enabled=True, auto_approve_low_risk=False)
    approve_high = ValidityGateResult(verdict="approve", confidence="high", reasoning="ok")

    assert (
        can_auto_approve(
            config=cfg_on,
            risk_level="low",
            goal_status="pass",
            test_status="pass",
            result=approve_high,
        )
        is True
    )
    assert (
        can_auto_approve(
            config=cfg_on,
            risk_level="low",
            goal_status="pass",
            test_status="none",
            result=approve_high,
        )
        is True
    )
    # Any single violated condition MUST fail closed to False
    assert (
        can_auto_approve(
            config=cfg_shadow,
            risk_level="low",
            goal_status="pass",
            test_status="pass",
            result=approve_high,
        )
        is False
    )
    assert (
        can_auto_approve(
            config=cfg_on,
            risk_level="high",
            goal_status="pass",
            test_status="pass",
            result=approve_high,
        )
        is False
    )
    assert (
        can_auto_approve(
            config=cfg_on,
            risk_level="low",
            goal_status="partial",
            test_status="pass",
            result=approve_high,
        )
        is False
    )
    assert (
        can_auto_approve(
            config=cfg_on,
            risk_level="low",
            goal_status="pass",
            test_status="fail",
            result=approve_high,
        )
        is False
    )
    assert (
        can_auto_approve(
            config=cfg_on,
            risk_level="low",
            goal_status="pass",
            test_status="pass",
            result=ValidityGateResult(verdict="approve", confidence="medium", reasoning="ok"),
        )
        is False
    )
    assert (
        can_auto_approve(
            config=cfg_on,
            risk_level="low",
            goal_status="pass",
            test_status="pass",
            result=ValidityGateResult(verdict="revise", confidence="high", reasoning="bug"),
        )
        is False
    )


@pytest.mark.asyncio
async def test_board_service_validity_gate_auto_approve_and_low_urgency_inform(
    tmp_path: Path,
) -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "model": "qwen3.8-flash-next",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "verdict": "approve",
                                    "confidence": "high",
                                    "reasoning": "Zero security or regression flaws.",
                                    "checks": ["confinement", "tests"],
                                }
                            )
                        }
                    }
                ],
            },
        )

    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
            validity_gate=ValidityGateConfig(
                enabled=True,
                auto_approve_low_risk=True,
            ),
        )
    )
    db = InMemoryBoardDb()
    informs = _FakeInforms()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        evaluator = ValidityGateEvaluator(cfg, lifeos_cwd=tmp_path / "lifeos", http_client=client)
        board = BoardService(
            cfg,
            db,
            informs=cast(Any, informs),
            validity_gate=evaluator,
        )
        card = await board.create_card(
            BoardCardCreateRequest(
                title="Safe low-risk cleanup",
                description="Tidy docs comment",
                privacy_scope="non_private",
                status="backlog",
                risk_level="low",
            )
        )
        await db.update_board_card(
            card["id"],
            {
                "status": "verifying",
                "plan_id": "PL-1",
                "plan_approved": True,
                "build_commit_sha": "abc123",
                "active_dagu_dag": "verify-cloud",
                "active_dagu_run_id": "wb-ver-auto",
            },
        )
        res = await board.complete_stage(
            card["id"],
            BoardStageCompleteRequest(
                stage="verify",
                lane="CLOUD",
                dagu_run_id="wb-ver-auto",
                outcome="ok",
                artifacts={"attempt_no": 1, "goal_status": "pass", "test_status": "pass"},
            ),
        )

    assert res["card"]["status"] == "approved_to_ship"
    assert res["card"]["approval_id"].startswith("AP-")
    assert res["evidence_pack"]["validity_json"]["verdict"] == "approve"
    assert res["evidence_pack"]["validity_json"]["auto_approved"] is True
    assert "VALIDITY: AUTO-APPROVED" in json.dumps(res["evidence_pack"]["ui_surface"])

    events = await board.list_events(card["id"])
    assert any(e["event_type"] == "validity_gate_evaluated" for e in events)
    assert any(e["event_type"] == "validity_gate_auto_approved" for e in events)

    assert len(informs.created) == 1
    assert informs.created[0]["metadata"]["board_gate"] == "validity_auto_approved"
    assert informs.created[0]["tier"] == "work_complete"
    assert informs.created[0]["urgency"] == "low"
