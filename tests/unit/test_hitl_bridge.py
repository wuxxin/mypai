"""Unit tests for the bidirectional Dagu v2.31.1 HITL Bridge (``HitlBridge``)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.hitl_bridge import HitlBridge
from mypai.http_clients import (
    DAGU_STATUS_REJECTED,
    DAGU_STATUS_RUNNING,
    DAGU_STATUS_SUCCESS,
    DAGU_STATUS_WAITING,
)
from tests.unit.test_board import InMemoryBoardDb


@dataclass
class _StubVerdict:
    decision: str
    confidence: str = "high"
    reason: str = "Looks good"
    cited_rule: str | None = None
    answer: str | None = None
    inputs: dict[str, Any] | None = None
    checks: list[str] = field(default_factory=lambda: ["tests", "confinement"])
    model: str = "chat"
    duration_ms: int = 120


@dataclass
class _StubEval:
    policy_mode: str
    judge_name: str | None = "review-judge"
    verdict: _StubVerdict | None = None
    auto_resolved: bool = False
    audit_id: str | None = "DA-1"


class _StubDecisionEngine:
    def __init__(self, evaluation: _StubEval) -> None:
        self.evaluation = evaluation
        self.requests: list[Any] = []

    async def evaluate(self, req: Any) -> _StubEval:
        self.requests.append(req)
        return self.evaluation

    def to_validity_dict(self, evaluation: _StubEval) -> dict[str, Any]:
        v = evaluation.verdict
        raw = v.decision if v else "escalate_human"
        mapped = (
            "approve" if raw == "approve" else ("revise" if raw == "revise" else "needs_principal")
        )
        return {
            "verdict": mapped,
            "confidence": v.confidence if v else "low",
            "reasoning": v.reason if v else "",
            "checks": list(v.checks) if v else [],
            "model": v.model if v else "",
            "duration_ms": v.duration_ms if v else 0,
            "shadow_mode": evaluation.policy_mode != "delegate",
            "auto_approved": evaluation.auto_resolved,
        }


class _FakeHitlWorkflows:
    def __init__(self) -> None:
        self.waiting_runs: list[dict[str, Any]] = []
        self.run_details: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.next_status_code: int = 200

    async def list_dag_runs(
        self,
        *,
        status: int | None = None,
        name: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        assert status == DAGU_STATUS_WAITING
        return list(self.waiting_runs)

    async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any] | None:
        return self.run_details.get((name, run_id))

    async def complete_human_task(
        self, name: str, run_id: str, step_id: str, *, inputs: dict[str, Any] | None = None
    ) -> httpx.Response:
        self.calls.append(
            (
                "complete_human_task",
                {"name": name, "run_id": run_id, "step_id": step_id, "inputs": inputs},
            )
        )
        return httpx.Response(
            self.next_status_code, text="conflict" if self.next_status_code == 409 else "ok"
        )

    async def push_back_human_task(
        self,
        name: str,
        run_id: str,
        step_id: str,
        *,
        inputs: dict[str, Any] | None = None,
        expected_iteration: int | None = None,
    ) -> httpx.Response:
        self.calls.append(
            (
                "push_back_human_task",
                {
                    "name": name,
                    "run_id": run_id,
                    "step_id": step_id,
                    "inputs": inputs,
                    "expected_iteration": expected_iteration,
                },
            )
        )
        return httpx.Response(
            self.next_status_code, text="stale iteration" if self.next_status_code == 409 else "ok"
        )

    async def approve_step(
        self, name: str, run_id: str, step_name: str, *, inputs: dict[str, Any] | None = None
    ) -> httpx.Response:
        self.calls.append(
            (
                "approve_step",
                {"name": name, "run_id": run_id, "step_name": step_name, "inputs": inputs},
            )
        )
        return httpx.Response(self.next_status_code, text="ok")

    async def reject_step(
        self, name: str, run_id: str, step_name: str, *, reason: str = ""
    ) -> httpx.Response:
        self.calls.append(
            (
                "reject_step",
                {"name": name, "run_id": run_id, "step_name": step_name, "reason": reason},
            )
        )
        return httpx.Response(self.next_status_code, text="ok")

    async def push_back_step(
        self,
        name: str,
        run_id: str,
        step_name: str,
        *,
        feedback: str = "",
        inputs: dict[str, Any] | None = None,
    ) -> httpx.Response:
        self.calls.append(
            (
                "push_back_step",
                {
                    "name": name,
                    "run_id": run_id,
                    "step_name": step_name,
                    "feedback": feedback,
                    "inputs": inputs,
                },
            )
        )
        return httpx.Response(self.next_status_code, text="ok")


class _FakeApprovals:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create_approval(self, **kwargs: Any) -> dict[str, Any]:
        entry = {"id": f"AP-{len(self.created) + 1:04d}", **kwargs}
        self.created.append(entry)
        return entry


def _make_bridge(
    tmp_path: Path,
    *,
    decision_engine: Any = None,
) -> tuple[HitlBridge, BoardService, InMemoryBoardDb, _FakeHitlWorkflows, _FakeApprovals]:
    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
        )
    )
    db = InMemoryBoardDb()
    wf = _FakeHitlWorkflows()
    approvals = _FakeApprovals()
    bus = UiEventBus()
    board = BoardService(cfg, db, workflows=wf, event_bus=bus, decision_engine=decision_engine)
    bridge = HitlBridge(
        cfg,
        workflows=wf,
        db=db,
        board=board,
        approvals=approvals,
        decision_engine=decision_engine,
        event_bus=bus,
    )
    return bridge, board, db, wf, approvals


@pytest.mark.asyncio
async def test_hitl_bridge_delegate_auto_completes_low_risk_plan_review(tmp_path: Path) -> None:
    engine = _StubDecisionEngine(
        _StubEval(
            policy_mode="delegate",
            verdict=_StubVerdict(decision="approve", confidence="high", reason="Plan clean"),
            auto_resolved=True,
        )
    )
    bridge, board, db, wf, _approvals = _make_bridge(tmp_path, decision_engine=engine)
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Low risk task", description="desc", risk_level="low", status="backlog"
        )
    )
    await db.update_board_card(
        card["id"],
        {
            "status": "planned",
            "plan_id": "PL-1",
            "plan_approved": False,
            "dagu_pipeline_run_id": "wb-pipe-1",
        },
    )
    wf.waiting_runs = [
        {"name": "work-board-pipeline", "dagRunId": "wb-pipe-1", "status": DAGU_STATUS_WAITING}
    ]
    wf.run_details[("work-board-pipeline", "wb-pipe-1")] = {
        "dagRunId": "wb-pipe-1",
        "params": f"CARD_ID={card['id']}",
        "nodes": [
            {
                "step": {"id": "plan_review", "name": "plan_review", "action": "human.task"},
                "status": DAGU_STATUS_WAITING,
                "statusLabel": "waiting",
                "humanTask": {"iteration": 1, "prompt": "Review plan"},
            }
        ],
    }

    res = await bridge.tick()
    assert res["auto_resolved"] == 1
    assert wf.calls[0][0] == "complete_human_task"
    assert wf.calls[0][1]["step_id"] == "plan_review"
    assert wf.calls[0][1]["inputs"]["approved"] is True
    updated = await board.get_card(card["id"])
    assert updated["plan_approved"] is True


@pytest.mark.asyncio
async def test_hitl_bridge_delegate_revise_pushes_back_with_expected_iteration(
    tmp_path: Path,
) -> None:
    engine = _StubDecisionEngine(
        _StubEval(
            policy_mode="delegate",
            verdict=_StubVerdict(
                decision="revise",
                confidence="high",
                reason="Missing rollback step",
                inputs={"feedback": "Add rollback step"},
            ),
            auto_resolved=True,
        )
    )
    bridge, board, db, wf, _approvals = _make_bridge(tmp_path, decision_engine=engine)
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Revise plan", description="desc", risk_level="low", status="backlog"
        )
    )
    await db.update_board_card(card["id"], {"dagu_pipeline_run_id": "wb-pipe-rev"})
    wf.waiting_runs = [
        {"name": "work-board-pipeline", "dagRunId": "wb-pipe-rev", "status": DAGU_STATUS_WAITING}
    ]
    wf.run_details[("work-board-pipeline", "wb-pipe-rev")] = {
        "dagRunId": "wb-pipe-rev",
        "nodes": [
            {
                "step": {"id": "plan_review", "name": "plan_review", "action": "human.task"},
                "status": DAGU_STATUS_WAITING,
                "humanTask": {"iteration": 3, "prompt": "Review plan"},
            }
        ],
    }

    res = await bridge.tick()
    assert res["auto_resolved"] == 1
    assert wf.calls[0][0] == "push_back_human_task"
    assert wf.calls[0][1]["expected_iteration"] == 3
    assert wf.calls[0][1]["inputs"]["PLAN_FEEDBACK"] == "Add rollback step"


@pytest.mark.asyncio
async def test_hitl_bridge_high_risk_floor_never_auto_resolves_and_attaches_advisory(
    tmp_path: Path,
) -> None:
    # Even if a misconfigured engine returns policy_mode="delegate" + auto_resolved=True on high risk,
    # HitlBridge MUST enforce the hard safety floor and surface to human!
    engine = _StubDecisionEngine(
        _StubEval(
            policy_mode="delegate",
            verdict=_StubVerdict(decision="approve", confidence="high", reason="Advisory ok"),
            auto_resolved=True,
        )
    )
    bridge, board, db, wf, _approvals = _make_bridge(tmp_path, decision_engine=engine)
    card = await board.create_card(
        BoardCardCreateRequest(
            title="High risk card", description="desc", risk_level="high", status="backlog"
        )
    )
    await db.update_board_card(
        card["id"], {"status": "planned", "plan_id": "PL-hi", "dagu_pipeline_run_id": "wb-hi-1"}
    )
    wf.waiting_runs = [
        {"name": "work-board-pipeline", "dagRunId": "wb-hi-1", "status": DAGU_STATUS_WAITING}
    ]
    wf.run_details[("work-board-pipeline", "wb-hi-1")] = {
        "dagRunId": "wb-hi-1",
        "nodes": [
            {
                "step": {"id": "plan_review", "name": "plan_review", "action": "human.task"},
                "status": DAGU_STATUS_WAITING,
                "attemptId": "att-hi-1",
                "humanTask": {"iteration": 0, "prompt": "High risk plan"},
            }
        ],
    }

    res = await bridge.tick()
    assert res["auto_resolved"] == 0
    assert res["surfaced"] == 1
    assert wf.calls == []

    updated = await board.get_card(card["id"])
    assert updated["dagu_hitl_step"] == "plan_review"
    assert updated["dagu_hitl_attempt_id"] == "att-hi-1"
    assert updated["metadata"]["hitl_advisory"]["reason"] == "Advisory ok"

    # Re-polling the same waiting attempt does NOT duplicate processing
    res2 = await bridge.tick()
    assert res2["processed"] == 0


@pytest.mark.asyncio
async def test_hitl_bridge_general_dag_surfaces_in_attention_and_handles_409_conflict(
    tmp_path: Path,
) -> None:
    bridge, _board, _db, wf, approvals = _make_bridge(tmp_path, decision_engine=None)
    wf.waiting_runs = [{"name": "hitl-smoke", "dagRunId": "smoke-1", "status": DAGU_STATUS_WAITING}]
    wf.run_details[("hitl-smoke", "smoke-1")] = {
        "dagRunId": "smoke-1",
        "nodes": [
            {
                "step": {
                    "id": "confirm_release",
                    "name": "confirm_release",
                    "action": "human.task",
                    "form": [{"name": "approved", "type": "boolean"}],
                },
                "status": DAGU_STATUS_WAITING,
                "attemptId": "att-smoke-1",
                "humanTask": {"iteration": 2, "prompt": "Approve smoke release?"},
            }
        ],
    }

    res = await bridge.tick()
    assert res["surfaced"] == 1
    assert len(approvals.created) == 1
    assert approvals.created[0]["callback_url"] == "dagu://hitl-smoke/smoke-1/confirm_release"
    assert approvals.created[0]["metadata"]["dagu_step_kind"] == "human_task"
    assert len(bridge.pending_steps) == 1

    # Simulate stale iteration 409 Conflict from Dagu
    wf.next_status_code = 409
    conflict_res = await bridge.resolve_hitl_step(
        dag_name="hitl-smoke",
        dag_run_id="smoke-1",
        step_id="confirm_release",
        action="push_back",
        feedback="Fix copy",
        step_kind="human_task",
        expected_iteration=2,
    )
    assert conflict_res["ok"] is False
    assert conflict_res["conflict"] is True
    assert conflict_res["status_code"] == 409

    # Valid resolution succeeds and clears pending cache
    wf.next_status_code = 200
    ok_res = await bridge.resolve_hitl_step(
        dag_name="hitl-smoke",
        dag_run_id="smoke-1",
        step_id="confirm_release",
        action="complete",
        inputs={"approved": True},
        step_kind="human_task",
    )
    assert ok_res["ok"] is True
    assert bridge.pending_steps == []


@pytest.mark.asyncio
async def test_hitl_bridge_reconciles_direct_dagu_ui_decisions_into_board_cards(
    tmp_path: Path,
) -> None:
    bridge, board, db, wf, _approvals = _make_bridge(tmp_path, decision_engine=None)

    # Card 1: plan_review approved directly in Dagu UI
    c1 = await board.create_card(
        BoardCardCreateRequest(
            title="Direct UI approve", description="d", risk_level="high", status="backlog"
        )
    )
    await db.update_board_card(
        c1["id"],
        {
            "status": "planned",
            "plan_id": "PL-ui-1",
            "plan_approved": False,
            "dagu_pipeline_run_id": "wb-ui-1",
            "dagu_hitl_step": "plan_review",
            "dagu_hitl_attempt_id": "att-1",
        },
    )
    # Card 2: ship_review rejected directly in Dagu UI
    c2 = await board.create_card(
        BoardCardCreateRequest(
            title="Direct UI reject", description="d", risk_level="low", status="backlog"
        )
    )
    await db.update_board_card(
        c2["id"],
        {
            "status": "review",
            "dagu_pipeline_run_id": "wb-ui-2",
            "dagu_hitl_step": "ship_review",
            "dagu_hitl_attempt_id": "att-2",
        },
    )
    # Card 3: plan_review pushed back directly in Dagu UI
    c3 = await board.create_card(
        BoardCardCreateRequest(
            title="Direct UI pushback", description="d", risk_level="high", status="backlog"
        )
    )
    await db.update_board_card(
        c3["id"],
        {
            "status": "planned",
            "plan_id": "PL-ui-3",
            "plan_approved": False,
            "dagu_pipeline_run_id": "wb-ui-3",
            "dagu_hitl_step": "plan_review",
            "dagu_hitl_attempt_id": "att-3",
        },
    )

    wf.waiting_runs = []  # None are waiting anymore!
    wf.run_details[("work-board-pipeline", "wb-ui-1")] = {
        "nodes": [
            {
                "step": {"id": "plan_review"},
                "status": DAGU_STATUS_SUCCESS,
                "statusLabel": "succeeded",
            }
        ]
    }
    wf.run_details[("work-board-pipeline", "wb-ui-2")] = {
        "nodes": [
            {
                "step": {"id": "ship_review"},
                "status": DAGU_STATUS_REJECTED,
                "statusLabel": "rejected",
            }
        ]
    }
    wf.run_details[("work-board-pipeline", "wb-ui-3")] = {
        "nodes": [
            {"step": {"id": "plan_review"}, "status": DAGU_STATUS_RUNNING, "statusLabel": "running"}
        ]
    }

    res = await bridge.tick()
    assert res["reconciled"] == 3
    assert wf.calls == []  # Never double-posts back to Dagu!

    after1 = await board.get_card(c1["id"])
    assert after1["plan_approved"] is True
    assert after1["dagu_hitl_step"] is None

    after2 = await board.get_card(c2["id"])
    assert after2["status"] == "parked"
    assert after2["park_reason"] == "paused-in-review"
    assert after2["dagu_hitl_step"] is None

    after3 = await board.get_card(c3["id"])
    assert after3["status"] == "backlog"
    assert after3["dagu_hitl_step"] is None
    assert (
        cast(list[dict[str, Any]], await board.list_events(c3["id"]))[0]["event_type"]
        == "hitl_pushed_back_external"
    )
