"""Unit tests for the bidirectional Dagu v2.31.1 HITL Bridge (general workflows)."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.hitl_bridge import HitlBridge
from mypai.http_clients import (
    DAGU_STATUS_REJECTED,
    DAGU_STATUS_RUNNING,
    DAGU_STATUS_SUCCESS,
    DAGU_STATUS_WAITING,
)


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
        self.by_id: dict[str, dict[str, Any]] = {}
        self.resolutions: list[dict[str, Any]] = []

    async def create_approval(self, **kwargs: Any) -> dict[str, Any]:
        entry = {"id": f"AP-{len(self.created) + 1:04d}", "status": "pending", **kwargs}
        self.created.append(entry)
        self.by_id[entry["id"]] = entry
        return entry

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        item = self.by_id.get(approval_id)
        return dict(item) if item is not None else None

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        item = self.by_id.get(approval_id)
        if item is None or item.get("status") != "pending":
            return None
        item["status"] = decision
        item["resolved_by"] = resolved_by
        item["note"] = note
        rec = {
            "approval_id": approval_id,
            "decision": decision,
            "resolved_by": resolved_by,
            "note": note,
        }
        self.resolutions.append(rec)
        return dict(item)


class _FakeRouting:
    def __init__(self, approvals: _FakeApprovals) -> None:
        self.routed: list[dict[str, Any]] = []
        self._approvals = approvals

    async def route_approval(self, **kwargs: Any) -> dict[str, Any]:
        self.routed.append(dict(kwargs))
        return await self._approvals.create_approval(**kwargs)


def _make_bridge(
    tmp_path: Path,
    *,
    decision_engine: Any = None,
    with_routing: bool = True,
) -> tuple[HitlBridge, _FakeHitlWorkflows, _FakeApprovals, _FakeRouting | None]:
    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
        )
    )
    wf = _FakeHitlWorkflows()
    approvals = _FakeApprovals()
    routing = _FakeRouting(approvals) if with_routing else None
    bus = UiEventBus()
    bridge = HitlBridge(
        cfg,
        workflows=wf,
        approvals=approvals,
        routing=routing,
        decision_engine=decision_engine,
        event_bus=bus,
    )
    return bridge, wf, approvals, routing


@pytest.mark.asyncio
async def test_hitl_bridge_ignores_work_board_stage_dags(tmp_path: Path) -> None:
    """Path A: Work Board stage DAGs belong strictly to BoardDispatcher + BoardService."""
    bridge, wf, approvals, routing = _make_bridge(tmp_path)
    wf.waiting_runs = [
        {"name": "plan-local", "dagRunId": "wb-plan-1", "status": DAGU_STATUS_WAITING},
        {"name": "build-cloud", "dagRunId": "wb-build-1", "status": DAGU_STATUS_WAITING},
    ]
    wf.run_details[("plan-local", "wb-plan-1")] = {
        "nodes": [
            {
                "step": {"id": "plan", "action": "human.task"},
                "status": DAGU_STATUS_WAITING,
            }
        ]
    }
    res = await bridge.tick()
    assert res == {"processed": 0, "auto_resolved": 0, "surfaced": 0, "reconciled": 0}
    assert approvals.created == []
    assert routing is not None and routing.routed == []


@pytest.mark.asyncio
async def test_hitl_bridge_delegate_auto_completes_and_pushes_back_general_dag(
    tmp_path: Path,
) -> None:
    engine = _StubDecisionEngine(
        _StubEval(
            policy_mode="delegate",
            verdict=_StubVerdict(decision="approve", confidence="high", reason="Smoke approved"),
            auto_resolved=True,
        )
    )
    bridge, wf, _approvals, _routing = _make_bridge(tmp_path, decision_engine=engine)
    wf.waiting_runs = [
        {"name": "hitl-smoke", "dagRunId": "smoke-ok", "status": DAGU_STATUS_WAITING}
    ]
    wf.run_details[("hitl-smoke", "smoke-ok")] = {
        "dagRunId": "smoke-ok",
        "nodes": [
            {
                "step": {"id": "review_draft", "name": "review_draft", "action": "human.task"},
                "status": DAGU_STATUS_WAITING,
                "statusLabel": "waiting",
                "humanTask": {"iteration": 1, "prompt": "Review draft"},
            }
        ],
    }

    res = await bridge.tick()
    assert res["auto_resolved"] == 1
    assert wf.calls[0][0] == "complete_human_task"
    assert wf.calls[0][1]["name"] == "hitl-smoke"
    assert wf.calls[0][1]["step_id"] == "review_draft"
    assert wf.calls[0][1]["inputs"]["approved"] is True
    assert engine.requests[0].kind == "workflow_human_gate"
    assert engine.requests[0].origin_type == "workflow"

    # Delegate revise pushes back with optimistic expected_iteration
    engine.evaluation = _StubEval(
        policy_mode="delegate",
        verdict=_StubVerdict(
            decision="revise",
            confidence="high",
            reason="Missing section",
            inputs={"feedback": "Add summary"},
        ),
        auto_resolved=True,
    )
    wf.calls.clear()
    wf.waiting_runs = [
        {"name": "hitl-smoke", "dagRunId": "smoke-rev", "status": DAGU_STATUS_WAITING}
    ]
    wf.run_details[("hitl-smoke", "smoke-rev")] = {
        "dagRunId": "smoke-rev",
        "nodes": [
            {
                "step": {"id": "review_draft", "name": "review_draft", "action": "human.task"},
                "status": DAGU_STATUS_WAITING,
                "humanTask": {"iteration": 3, "prompt": "Review draft"},
            }
        ],
    }

    res2 = await bridge.tick()
    assert res2["auto_resolved"] == 1
    assert wf.calls[0][0] == "push_back_human_task"
    assert wf.calls[0][1]["expected_iteration"] == 3
    assert wf.calls[0][1]["inputs"]["feedback"] == "Add summary"


@pytest.mark.asyncio
async def test_hitl_bridge_high_risk_floor_routes_through_routing_engine(
    tmp_path: Path,
) -> None:
    """High-risk general DAG step NEVER auto-resolves and routes via PrincipalRoutingEngine (P3-1)."""
    engine = _StubDecisionEngine(
        _StubEval(
            policy_mode="delegate",
            verdict=_StubVerdict(decision="approve", confidence="high", reason="Advisory ok"),
            auto_resolved=True,
        )
    )
    bridge, wf, approvals, routing = _make_bridge(
        tmp_path, decision_engine=engine, with_routing=True
    )
    assert routing is not None
    wf.waiting_runs = [{"name": "release-dag", "dagRunId": "rel-1", "status": DAGU_STATUS_WAITING}]
    wf.run_details[("release-dag", "rel-1")] = {
        "dagRunId": "rel-1",
        "params": "RISK_LEVEL=high",
        "nodes": [
            {
                "step": {"id": "deploy_gate", "name": "deploy_gate", "action": "human.task"},
                "status": DAGU_STATUS_WAITING,
                "attemptId": "att-hi-1",
                "humanTask": {"iteration": 0, "prompt": "Deploy to prod?"},
            }
        ],
    }

    res = await bridge.tick()
    assert res["auto_resolved"] == 0
    assert res["surfaced"] == 1
    assert wf.calls == []
    assert len(routing.routed) == 1
    assert routing.routed[0]["risk"] == "high"
    assert routing.routed[0]["origin_type"] == "workflow"
    assert routing.routed[0]["callback_url"] == "dagu://release-dag/rel-1/deploy_gate"
    assert routing.routed[0]["metadata"]["advisory"]["reason"] == "Advisory ok"
    assert len(approvals.created) == 1

    # Re-polling the same waiting attempt does NOT duplicate processing
    res2 = await bridge.tick()
    assert res2["processed"] == 0


@pytest.mark.asyncio
async def test_hitl_bridge_fallback_to_approvals_and_409_conflict(tmp_path: Path) -> None:
    """When routing is None, falls back to approvals.create_approval and handles 409 conflict."""
    bridge, wf, approvals, routing = _make_bridge(
        tmp_path, decision_engine=None, with_routing=False
    )
    assert routing is None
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
async def test_hitl_bridge_reconciles_external_dagu_ui_decisions_into_approvals(
    tmp_path: Path,
) -> None:
    """Direct Dagu UI approve/reject/push-back reconciles pending Gateway approvals cleanly."""
    bridge, wf, approvals, _routing = _make_bridge(tmp_path, decision_engine=None)

    wf.waiting_runs = [
        {"name": "hitl-smoke", "dagRunId": "ui-1", "status": DAGU_STATUS_WAITING},
        {"name": "hitl-smoke", "dagRunId": "ui-2", "status": DAGU_STATUS_WAITING},
        {"name": "hitl-smoke", "dagRunId": "ui-3", "status": DAGU_STATUS_WAITING},
    ]
    for run_id in ("ui-1", "ui-2", "ui-3"):
        wf.run_details[("hitl-smoke", run_id)] = {
            "dagRunId": run_id,
            "nodes": [
                {
                    "step": {"id": "review_draft", "action": "human.task"},
                    "status": DAGU_STATUS_WAITING,
                    "attemptId": f"att-{run_id}",
                }
            ],
        }

    first = await bridge.tick()
    assert first["surfaced"] == 3
    assert len(approvals.created) == 3

    # All 3 resolved directly in Dagu Web UI: succeeded, rejected, rewound/running
    wf.waiting_runs = []
    wf.run_details[("hitl-smoke", "ui-1")] = {
        "nodes": [
            {
                "step": {"id": "review_draft"},
                "status": DAGU_STATUS_SUCCESS,
                "statusLabel": "succeeded",
            }
        ]
    }
    wf.run_details[("hitl-smoke", "ui-2")] = {
        "nodes": [
            {
                "step": {"id": "review_draft"},
                "status": DAGU_STATUS_REJECTED,
                "statusLabel": "rejected",
            }
        ]
    }
    wf.run_details[("hitl-smoke", "ui-3")] = {
        "nodes": [
            {
                "step": {"id": "review_draft"},
                "status": DAGU_STATUS_RUNNING,
                "statusLabel": "running",
            }
        ]
    }

    second = await bridge.tick()
    assert second["reconciled"] == 3
    assert wf.calls == []  # Never double-posts back to Dagu
    decisions = [r["decision"] for r in approvals.resolutions]
    assert decisions == ["approved", "denied", "cancelled"]
    assert all(r["resolved_by"] == "dagu:ui" for r in approvals.resolutions)


@pytest.mark.asyncio
async def test_deliver_callback_skips_dagu_echo_on_external_dagu_resolution() -> None:
    """Reconciled Dagu UI/push_back resolutions (resolved_by='dagu:*') never echo stop/reject back."""
    from typing import cast

    from mypai.gateway.delivery import deliver_callback_with_retry

    wf = _FakeHitlWorkflows()
    delivered, err = await deliver_callback_with_retry(
        url="dagu://hitl-smoke/run-1/review_gate",
        payload={
            "id": "AP-1",
            "status": "cancelled",
            "resolved_by": "dagu:ui",
            "metadata": {"dagu_step_kind": "human_task"},
        },
        http_client=cast(Any, None),
        workflows=cast(Any, wf),
        dagu_decision="cancelled",
        dagu_note="Pushed back or rewound in Dagu UI",
        backoffs=(),
    )
    assert delivered is True
    assert err is None
    assert wf.calls == []
