"""Unit tests for DaguWorkflowTrigger queue APIs and hybrid BoardDispatcher JIT scheduling."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.gateway.board import BoardService
from mypai.gateway.board_dispatcher import BoardDispatcher, _classify_dagu_run_state
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardParkRequest,
    BoardStageRoutes,
    StageRouteSpec,
)
from mypai.gateway.config import BoardConfig, BoardStageTimeoutsConfig, GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.workflow import DaguWorkflowTrigger
from mypai.http_clients import (
    DAGU_STATUS_PARTIAL_SUCCESS,
    DAGU_STATUS_REJECTED,
    DAGU_STATUS_WAITING,
)
from tests.unit.test_board import InMemoryBoardDb


class _FakeWorkflows:
    def __init__(self) -> None:
        self.queues: dict[str, dict[str, int]] = {
            "ship-serial": {"running": 0, "queued": 0, "total": 0, "max_concurrency": 1},
            "exec-local": {"running": 0, "queued": 0, "total": 0, "max_concurrency": 1},
            "plan-cloud": {"running": 0, "queued": 0, "total": 0, "max_concurrency": 3},
            "build-cloud": {"running": 0, "queued": 0, "total": 0, "max_concurrency": 3},
            "verify-cloud": {"running": 0, "queued": 0, "total": 0, "max_concurrency": 3},
        }
        self.dag_runs: dict[tuple[str, str], dict[str, Any] | None] = {}
        self.enqueued: list[dict[str, Any]] = []
        self.stopped: list[tuple[str, str]] = []
        self.fail_enqueue: bool = False
        self.fail_list_queues: bool = False

    async def stop_dag_run(self, name: str, run_id: str) -> bool:
        self.stopped.append((name, run_id))
        if (name, run_id) in self.dag_runs:
            self.dag_runs[(name, run_id)] = {"statusLabel": "aborted", "status": 3}
            return True
        return False

    async def list_queues(self) -> dict[str, dict[str, int]]:
        if self.fail_list_queues:
            raise httpx.ConnectError("Dagu unreachable")
        return {k: dict(v) for k, v in self.queues.items()}

    async def queue_counts(self, queue: str) -> dict[str, int]:
        qs = await self.list_queues()
        return qs.get(queue, {"running": 0, "queued": 0, "total": 0, "max_concurrency": 0})

    async def get_dag_run(self, name: str, run_id: str) -> dict[str, Any] | None:
        return self.dag_runs.get((name, run_id))

    async def enqueue_dag(
        self,
        name: str,
        *,
        queue: str | None = None,
        params: str | dict[str, Any] = "",
        labels: list[str] | str | None = None,
        dag_run_id: str | None = None,
    ) -> dict[str, Any]:
        if self.fail_enqueue:
            raise httpx.HTTPError("enqueue rejected")
        run_id = dag_run_id or f"dagu-{len(self.enqueued) + 1}"
        entry = {
            "name": name,
            "queue": queue,
            "params": params,
            "labels": labels,
            "dagRunId": run_id,
        }
        self.enqueued.append(entry)
        self.dag_runs[(name, run_id)] = {"statusLabel": "running", "status": 1}
        if queue and queue in self.queues:
            self.queues[queue]["queued"] += 1
            self.queues[queue]["total"] += 1
        return {"dagRunId": run_id, "name": name, "queue": queue}


def _make_stack(
    tmp_path: Path,
    *,
    max_attempts: int = 3,
    stage_grace_seconds: int = 120,
) -> tuple[BoardDispatcher, BoardService, InMemoryBoardDb, _FakeWorkflows]:
    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
            wip_local_planning=1,
            wip_local_building=1,
            wip_cloud_planning=3,
            wip_cloud_building=3,
            wip_cloud_verifying=3,
            max_attempts=max_attempts,
            stage_timeouts=BoardStageTimeoutsConfig(plan=60, build=120, verify=60, ship=60),
            stage_grace_seconds=stage_grace_seconds,
        )
    )
    db = InMemoryBoardDb()
    bus = UiEventBus()
    wf = _FakeWorkflows()
    board = BoardService(cfg, db, workflows=wf, event_bus=bus)
    dispatcher = BoardDispatcher(cfg, db, board, wf, event_bus=bus)
    return dispatcher, board, db, wf


@pytest.mark.asyncio
async def test_dagu_workflow_trigger_enqueue_get_run_and_queues() -> None:
    seen: list[tuple[str, str, dict[str, Any] | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.method == "POST" and request.url.path == "/api/v1/dags/build-cloud/enqueue":
            assert isinstance(body, dict)
            return httpx.Response(200, json={"dagRunId": body["dagRunId"]})
        if request.method == "GET" and request.url.path == "/api/v1/dag-runs/build-cloud/wb-123":
            return httpx.Response(
                200, json={"dagRunDetails": {"dagRunId": "wb-123", "statusLabel": "running"}}
            )
        if request.method == "GET" and request.url.path == "/api/v1/dag-runs/build-cloud/missing":
            return httpx.Response(404, json={"message": "not found"})
        if request.method == "GET" and request.url.path == "/api/v1/queues":
            return httpx.Response(
                200,
                json={
                    "queues": [
                        {
                            "name": "exec-local",
                            "runningCount": 1,
                            "queuedCount": 0,
                            "maxConcurrency": 1,
                        },
                        {
                            "name": "build-cloud",
                            "running": [{"dagRunId": "r1"}],
                            "queued": [{"dagRunId": "r2"}, {"dagRunId": "r3"}],
                            "maxConcurrency": 3,
                        },
                    ]
                },
            )
        return httpx.Response(500)

    cfg = GatewayConfig(dagu_base_url="http://127.0.0.1:22080")
    client = httpx.AsyncClient(
        base_url=f"{cfg.dagu_base_url}/",
        transport=httpx.MockTransport(handler),
    )
    wf = DaguWorkflowTrigger(cfg, client=client)

    res = await wf.enqueue_dag(
        "build-cloud",
        queue="build-cloud",
        params={"CARD_ID": "WK-1", "PLAN_ID": "PL-1"},
        labels=["card_id=WK-1", "stage_lane=CLOUD", "stage=build"],
        dag_run_id="wb-123",
    )
    assert res["dagRunId"] == "wb-123"
    assert seen[0][2] == {
        "params": "CARD_ID=WK-1 PLAN_ID=PL-1",
        "queue": "build-cloud",
        "dagRunId": "wb-123",
        "labels": ["card_id=WK-1", "stage_lane=CLOUD", "stage=build"],
    }

    detail = await wf.get_dag_run("build-cloud", "wb-123")
    assert detail is not None and detail["statusLabel"] == "running"
    assert await wf.get_dag_run("build-cloud", "missing") is None

    queues = await wf.list_queues()
    assert queues["exec-local"] == {"running": 1, "queued": 0, "total": 1, "max_concurrency": 1}
    assert queues["build-cloud"] == {"running": 1, "queued": 2, "total": 3, "max_concurrency": 3}
    assert (await wf.queue_counts("ship-serial"))["total"] == 0
    await client.aclose()


@pytest.mark.asyncio
async def test_local_strict_priority_verify_over_build_over_plan(tmp_path: Path) -> None:
    dispatcher, board, db, wf = _make_stack(tmp_path)

    c_plan = await board.create_card(
        BoardCardCreateRequest(
            title="Backlog local",
            description="d",
            privacy_scope="private_required",
            status="backlog",
        )
    )
    c_build = await board.create_card(
        BoardCardCreateRequest(
            title="Planned local",
            description="d",
            privacy_scope="private_required",
            status="backlog",
        )
    )
    await db.update_board_card(
        c_build["id"],
        {"status": "planned", "plan_id": "PL-1", "plan_approved": True},
    )
    c_verify = await board.create_card(
        BoardCardCreateRequest(
            title="Verify local",
            description="d",
            privacy_scope="private_required",
            status="backlog",
        )
    )
    await db.update_board_card(
        c_verify["id"],
        {"status": "verifying", "plan_id": "PL-2", "build_commit_sha": "deadbeef"},
    )

    # Tick 1: exec-local free -> picks verify-local FIRST and dispatches ONLY 1 LOCAL card
    out1 = await dispatcher.tick()
    assert len(out1["dispatched"]) == 1
    assert out1["dispatched"][0]["dag"] == "verify-local"
    assert out1["dispatched"][0]["card_id"] == c_verify["id"]
    assert wf.enqueued[-1]["params"]["BUILD_COMMIT_SHA"] == "deadbeef"
    assert wf.enqueued[-1]["params"]["PRIVACY_SCOPE"] == "private_required"
    assert wf.enqueued[-1]["params"]["STAGE_LANE"] == "LOCAL"
    assert (
        wf.enqueued[-1]["dagRunId"] == (await board.get_card(c_verify["id"]))["active_dagu_run_id"]
    )

    # Tick 2 while exec-local busy -> dispatches 0 LOCAL cards
    out2 = await dispatcher.tick()
    assert out2["dispatched"] == []

    # Free exec-local & finish verify card -> next tick picks build-local over plan-local
    await db.update_board_card(
        c_verify["id"], {"status": "review", "active_dagu_run_id": None, "active_dagu_dag": None}
    )
    wf.queues["exec-local"] = {"running": 0, "queued": 0, "total": 0, "max_concurrency": 1}

    out3 = await dispatcher.tick()
    assert len(out3["dispatched"]) == 1
    assert out3["dispatched"][0]["dag"] == "build-local"
    assert out3["dispatched"][0]["card_id"] == c_build["id"]

    # Free exec-local & finish build -> next tick picks plan-local
    await db.update_board_card(
        c_build["id"], {"status": "review", "active_dagu_run_id": None, "active_dagu_dag": None}
    )
    wf.queues["exec-local"] = {"running": 0, "queued": 0, "total": 0, "max_concurrency": 1}

    out4 = await dispatcher.tick()
    assert len(out4["dispatched"]) == 1
    assert out4["dispatched"][0]["dag"] == "plan-local"
    assert out4["dispatched"][0]["card_id"] == c_plan["id"]


@pytest.mark.asyncio
async def test_hybrid_stage_routes_dispatch_per_stage_lane(tmp_path: Path) -> None:
    """A non_private card with custom stage_routes (plan=LOCAL, build=CLOUD, verify=LOCAL) dispatches each stage on its own lane."""
    dispatcher, board, db, wf = _make_stack(tmp_path)

    mixed_routes = BoardStageRoutes(
        intake=StageRouteSpec(lane="LOCAL", runner="lifeos-local"),
        plan=StageRouteSpec(lane="LOCAL", runner="lifeos-local"),
        build=StageRouteSpec(lane="CLOUD", runner="omp-cloud"),
        verify=StageRouteSpec(lane="LOCAL", runner="lifeos-local"),
        ship=StageRouteSpec(lane="LOCAL", runner="lifeos-local"),
    )
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Mixed hybrid card",
            description="Plan local, build cloud (omp-cloud), verify local",
            privacy_scope="non_private",
            stage_routes=mixed_routes,
            status="backlog",
        )
    )

    # 1. Backlog -> plan-local (NOT plan-cloud!)
    out_plan = await dispatcher.tick()
    assert len(out_plan["dispatched"]) == 1
    assert out_plan["dispatched"][0]["dag"] == "plan-local"
    assert out_plan["dispatched"][0]["stage_lane"] == "LOCAL"
    assert out_plan["dispatched"][0]["stage_runner"] == "lifeos-local"

    # 2. Planned (approved) -> build-cloud with RUNNER=omp-cloud!
    await db.update_board_card(
        card["id"],
        {
            "status": "planned",
            "plan_id": "PL-mix-1",
            "plan_approved": True,
            "active_dagu_dag": None,
            "active_dagu_run_id": None,
        },
    )
    wf.queues["exec-local"] = {"running": 0, "queued": 0, "total": 0, "max_concurrency": 1}
    out_build = await dispatcher.tick()
    assert len(out_build["dispatched"]) == 1
    assert out_build["dispatched"][0]["dag"] == "build-cloud"
    assert out_build["dispatched"][0]["stage_lane"] == "CLOUD"
    assert out_build["dispatched"][0]["stage_runner"] == "omp-cloud"
    assert wf.enqueued[-1]["params"]["RUNNER"] == "omp-cloud"

    # 3. Verifying -> verify-local (NOT verify-cloud!)
    await db.update_board_card(
        card["id"],
        {
            "status": "verifying",
            "build_commit_sha": "abc999",
            "active_dagu_dag": None,
            "active_dagu_run_id": None,
        },
    )
    out_verify = await dispatcher.tick()
    assert len(out_verify["dispatched"]) == 1
    assert out_verify["dispatched"][0]["dag"] == "verify-local"
    assert out_verify["dispatched"][0]["stage_lane"] == "LOCAL"


@pytest.mark.asyncio
async def test_cloud_parallel_wip_caps_unapproved_plan_gate_and_ship_serial(
    tmp_path: Path,
) -> None:
    dispatcher, board, db, wf = _make_stack(tmp_path)

    # 4 non_private backlog cards -> cap 3 dispatched to plan-cloud
    for i in range(4):
        await board.create_card(
            BoardCardCreateRequest(
                title=f"Cloud backlog {i}",
                description="desc",
                privacy_scope="non_private",
                status="backlog",
                priority=100 + i,
            )
        )

    # 1 unapproved planned non_private card -> MUST NOT dispatch to build-cloud
    unapproved = await board.create_card(
        BoardCardCreateRequest(
            title="Unapproved",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        unapproved["id"],
        {"status": "planned", "plan_id": "PL-unapproved", "plan_approved": False},
    )

    # 2 approved_to_ship cards (one private, one non_private) -> ONLY 1 dispatched to ship-serial (LOCAL)
    ship1 = await board.create_card(
        BoardCardCreateRequest(
            title="Ship 1",
            description="d",
            privacy_scope="private_required",
            status="backlog",
            priority=200,
        )
    )
    await db.update_board_card(
        ship1["id"],
        {"status": "approved_to_ship", "approval_id": "AP-111", "build_commit_sha": "sha111"},
    )
    ship2 = await board.create_card(
        BoardCardCreateRequest(
            title="Ship 2",
            description="d",
            privacy_scope="non_private",
            status="backlog",
            priority=100,
        )
    )
    await db.update_board_card(
        ship2["id"],
        {"status": "approved_to_ship", "approval_id": "AP-222", "build_commit_sha": "sha222"},
    )

    out = await dispatcher.tick()
    ship_dispatched = [d for d in out["dispatched"] if d["dag"] == "ship-serial"]
    plan_cloud_dispatched = [d for d in out["dispatched"] if d["dag"] == "plan-cloud"]
    build_cloud_dispatched = [d for d in out["dispatched"] if d["dag"] == "build-cloud"]

    assert len(ship_dispatched) == 1
    assert ship_dispatched[0]["card_id"] == ship1["id"]
    ship_call = next(e for e in wf.enqueued if e["name"] == "ship-serial")
    assert ship_call["params"]["APPROVAL_ID"] == "AP-111"
    assert ship_call["params"]["BUILD_COMMIT_SHA"] == "sha111"
    assert ship_call["params"]["STAGE_LANE"] == "LOCAL"
    assert ship_call["params"]["PRIVACY_SCOPE"] == "private_required"

    assert len(plan_cloud_dispatched) == 3  # WIP cap = 3
    assert len(build_cloud_dispatched) == 0  # unapproved plan stays blocked


@pytest.mark.asyncio
async def test_enqueue_failure_rolls_back_claim_cleanly(tmp_path: Path) -> None:
    dispatcher, board, _db, wf = _make_stack(tmp_path)
    wf.fail_enqueue = True

    card = await board.create_card(
        BoardCardCreateRequest(
            title="Will rollback",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    out = await dispatcher.tick()
    assert out["dispatched"] == []

    after = await board.get_card(card["id"])
    assert after["status"] == "backlog"
    assert after["active_dagu_run_id"] is None
    assert after["active_dagu_dag"] is None
    assert after["last_error"] and "enqueue" in after["last_error"].lower()
    events = await board.list_events(card["id"])
    assert any(e["event_type"] == "dispatch_rollback" for e in events)


@pytest.mark.asyncio
async def test_crash_reconciliation_retries_then_parks_blocked(tmp_path: Path) -> None:
    dispatcher, board, db, wf = _make_stack(tmp_path, max_attempts=2)

    card = await board.create_card(
        BoardCardCreateRequest(
            title="Crash test",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        card["id"],
        {
            "status": "planning",
            "active_dagu_dag": "plan-cloud",
            "active_dagu_run_id": "wb-dead-1",
            "attempt_count": 0,
        },
    )
    wf.dag_runs[("plan-cloud", "wb-dead-1")] = {"statusLabel": "failed", "status": 2}
    wf.queues["plan-cloud"] = {"running": 3, "queued": 0, "total": 3, "max_concurrency": 3}

    out1 = await dispatcher.tick()
    assert out1["reconciled"] == 1
    after1 = await board.get_card(card["id"])
    assert after1["status"] == "backlog"
    assert after1["active_dagu_run_id"] is None
    assert after1["attempt_count"] == 1

    await db.update_board_card(
        card["id"],
        {
            "status": "planning",
            "active_dagu_dag": "plan-cloud",
            "active_dagu_run_id": "wb-missing-2",
        },
    )
    out2 = await dispatcher.tick()
    assert out2["reconciled"] == 1
    after2 = await board.get_card(card["id"])
    assert after2["status"] == "parked"
    assert after2["park_reason"] == "blocked"
    assert after2["resume_status"] == "backlog"
    assert after2["attempt_count"] == 2
    events = await board.list_events(card["id"])
    assert any(e["event_type"] == "run_reconciled_failed" for e in events)


@pytest.mark.asyncio
async def test_dispatcher_fails_closed_when_dagu_queues_unreachable(tmp_path: Path) -> None:
    dispatcher, board, _db, wf = _make_stack(tmp_path)
    wf.fail_list_queues = True

    card = await board.create_card(
        BoardCardCreateRequest(
            title="No blind claim",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    out = await dispatcher.tick()
    assert out["dispatched"] == []
    assert (await board.get_card(card["id"]))["status"] == "backlog"
    assert (await board.get_card(card["id"]))["active_dagu_run_id"] is None


@pytest.mark.asyncio
async def test_dagu_stop_dag_run_and_park_card_aborts_active_run(tmp_path: Path) -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        if request.url.path == "/api/v1/dag-runs/build-cloud/wb-active/stop":
            return httpx.Response(200, json={})
        if request.url.path == "/api/v1/dag-runs/build-cloud/wb-gone/stop":
            return httpx.Response(404, json={"message": "not found"})
        return httpx.Response(500)

    cfg = GatewayConfig(dagu_base_url="http://127.0.0.1:22080")
    client = httpx.AsyncClient(
        base_url=f"{cfg.dagu_base_url}/",
        transport=httpx.MockTransport(handler),
    )
    dagu = DaguWorkflowTrigger(cfg, client=client)
    try:
        assert await dagu.stop_dag_run("build-cloud", "wb-active") is True
        assert await dagu.stop_dag_run("build-cloud", "wb-gone") is False
        assert seen == [
            ("POST", "/api/v1/dag-runs/build-cloud/wb-active/stop"),
            ("POST", "/api/v1/dag-runs/build-cloud/wb-gone/stop"),
        ]
    finally:
        await client.aclose()

    dispatcher, board, db, wf = _make_stack(tmp_path)
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Park active build",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        card["id"],
        {
            "status": "building",
            "plan_id": "PL-1",
            "plan_approved": True,
            "active_dagu_dag": "build-cloud",
            "active_dagu_run_id": "wb-run-park",
        },
    )
    wf.dag_runs[("build-cloud", "wb-run-park")] = {"statusLabel": "running", "status": 1}

    parked = await board.park_card(card["id"], BoardParkRequest(reason="someday", note="user stop"))
    assert parked["status"] == "parked"
    assert parked["park_reason"] == "someday"
    assert parked["resume_status"] == "planned"
    assert parked["active_dagu_run_id"] is None
    assert wf.stopped == [("build-cloud", "wb-run-park")]

    events = await board.list_events(card["id"])
    park_ev = next(e for e in events if e["event_type"] == "card_parked")
    assert park_ev["payload"]["aborted_dagu_run"] is True
    assert park_ev["payload"]["previous_dagu_run_id"] == "wb-run-park"

    tick_out = await dispatcher.tick()
    assert tick_out["dispatched"] == []


@pytest.mark.asyncio
async def test_manual_dagu_abort_reconciles_to_parked_without_auto_restart(tmp_path: Path) -> None:
    dispatcher, board, db, wf = _make_stack(tmp_path)

    card1 = await board.create_card(
        BoardCardCreateRequest(
            title="Abort label",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        card1["id"],
        {
            "status": "building",
            "plan_id": "PL-1",
            "plan_approved": True,
            "active_dagu_dag": "build-cloud",
            "active_dagu_run_id": "wb-aborted-1",
        },
    )
    wf.dag_runs[("build-cloud", "wb-aborted-1")] = {"statusLabel": "aborted", "status": 3}

    card2 = await board.create_card(
        BoardCardCreateRequest(
            title="Abort code 3",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        card2["id"],
        {
            "status": "verifying",
            "plan_id": "PL-2",
            "plan_approved": True,
            "active_dagu_dag": "verify-cloud",
            "active_dagu_run_id": "wb-aborted-2",
        },
    )
    wf.dag_runs[("verify-cloud", "wb-aborted-2")] = {"status": 3}

    out = await dispatcher.tick()
    assert out["reconciled"] == 2
    assert out["dispatched"] == []
    assert wf.stopped == []

    after1 = await board.get_card(card1["id"])
    assert after1["status"] == "parked"
    assert after1["park_reason"] == "someday"
    assert after1["resume_status"] == "planned"
    assert after1["attempt_count"] == 0

    after2 = await board.get_card(card2["id"])
    assert after2["status"] == "parked"
    assert after2["park_reason"] == "someday"
    assert after2["resume_status"] == "planned"
    assert after2["attempt_count"] == 0


@pytest.mark.asyncio
async def test_null_run_id_stuck_card_and_wall_clock_staleness_reconciler(tmp_path: Path) -> None:
    # Verified Dagu v2.31.1 numeric status codes
    assert _classify_dagu_run_state({"status": DAGU_STATUS_WAITING})[0] == "active"
    assert _classify_dagu_run_state({"status": DAGU_STATUS_REJECTED})[0] == "failed"
    assert _classify_dagu_run_state({"status": DAGU_STATUS_PARTIAL_SUCCESS})[0] == "failed"

    dispatcher, board, db, wf = _make_stack(tmp_path, max_attempts=3, stage_grace_seconds=30)
    # Pause cloud queues so reconciled cards stay observable before immediate re-dispatch
    wf.queues["plan-cloud"] = {"running": 3, "queued": 0, "total": 3, "max_concurrency": 3}
    wf.queues["build-cloud"] = {"running": 3, "queued": 0, "total": 3, "max_concurrency": 3}

    # 1. Card stuck in 'building' with active_dagu_run_id IS NULL -> reconciled back to 'planned'
    c_orphan = await board.create_card(
        BoardCardCreateRequest(
            title="Orphaned build",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        c_orphan["id"],
        {
            "status": "building",
            "plan_id": "PL-1",
            "plan_approved": True,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
        },
    )

    # 2. Card in 'planning' with NULL run_id BUT future backoff_until -> skipped while in backoff
    c_backoff = await board.create_card(
        BoardCardCreateRequest(
            title="Backoff card",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        c_backoff["id"],
        {
            "status": "planning",
            "active_dagu_run_id": None,
            "backoff_until": datetime.now(timezone.utc) + timedelta(seconds=300),
        },
    )

    # 3. Active Dagu run exceeding wall-clock timeout (build=120s + grace=30s = 150s) -> stopped & failed as timeout
    c_stale = await board.create_card(
        BoardCardCreateRequest(
            title="Stale zombie build",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    stale_started = (datetime.now(timezone.utc) - timedelta(seconds=400)).isoformat()
    await db.update_board_card(
        c_stale["id"],
        {
            "status": "building",
            "plan_id": "PL-2",
            "plan_approved": True,
            "active_dagu_dag": "build-cloud",
            "active_dagu_run_id": "wb-zombie-1",
            "stage_started_at": datetime.now(timezone.utc) - timedelta(seconds=400),
        },
    )
    wf.dag_runs[("build-cloud", "wb-zombie-1")] = {
        "statusLabel": "running",
        "status": 1,
        "startedAt": stale_started,
    }

    # 4. Waiting human.task run (status=7) older than stage timeout MUST NOT be killed!
    c_wait = await board.create_card(
        BoardCardCreateRequest(
            title="Waiting HITL card",
            description="d",
            privacy_scope="non_private",
            status="backlog",
        )
    )
    await db.update_board_card(
        c_wait["id"],
        {
            "status": "planning",
            "active_dagu_dag": "plan-cloud",
            "active_dagu_run_id": "wb-wait-hitl",
            "stage_started_at": datetime.now(timezone.utc) - timedelta(hours=2),
        },
    )
    wf.dag_runs[("plan-cloud", "wb-wait-hitl")] = {
        "statusLabel": "waiting",
        "status": DAGU_STATUS_WAITING,
        "startedAt": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
    }

    out = await dispatcher.tick()
    assert out["reconciled"] == 2  # orphan + stale zombie (NOT backoff, NOT waiting HITL)

    after_orphan = await board.get_card(c_orphan["id"])
    assert after_orphan["status"] == "planned"
    assert after_orphan["attempt_count"] == 1

    after_backoff = await board.get_card(c_backoff["id"])
    assert after_backoff["status"] == "planning"  # untouched during backoff!

    after_stale = await board.get_card(c_stale["id"])
    assert after_stale["status"] == "planned"
    assert after_stale["error_class"] == "timeout"
    assert ("build-cloud", "wb-zombie-1") in wf.stopped

    after_wait = await board.get_card(c_wait["id"])
    assert after_wait["status"] == "planning"
    assert ("plan-cloud", "wb-wait-hitl") not in wf.stopped
    assert not hasattr(dispatcher, "dispatch_pipeline")


@pytest.mark.asyncio
async def test_board_dispatcher_schedules_delayed_wake_when_exec_local_draining_exit_handler(
    tmp_path: Path,
) -> None:
    """When a finishing DAG's handler_on.exit wakes Gateway while exec-local still reads 1,
    dispatcher arms a delayed wake so waiting LOCAL backlog cards dispatch once the slot clears.
    """
    dispatcher, board, _db, wf = _make_stack(tmp_path)
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Queued private backlog card",
            description="Should dispatch as soon as exec-local releases",
            privacy_scope="private_required",
            status="backlog",
        )
    )

    # Simulate handler_on.exit still occupying exec-local while no board card is active
    wf.queues["exec-local"] = {"running": 1, "queued": 0, "total": 1, "max_concurrency": 1}
    out_busy = await dispatcher.tick()
    assert out_busy["dispatched"] == []
    assert dispatcher._delayed_wake_handle is not None
    assert dispatcher._drain_retry_counts.get("exec-local") == 1

    # Bounded retry cap: 2nd tick arms 2nd retry, 3rd tick stops arming (zero unbounded polling)
    dispatcher._cancel_all_deadlines()
    await dispatcher.tick()
    assert dispatcher._delayed_wake_handle is not None
    assert dispatcher._drain_retry_counts.get("exec-local") == 2
    dispatcher._cancel_all_deadlines()
    await dispatcher.tick()
    assert dispatcher._delayed_wake_handle is None

    # Clean up timer handle and simulate exec-local clearing later -> external wake resets cap
    dispatcher.wake()
    assert dispatcher._drain_retry_counts == {}
    wf.queues["exec-local"] = {"running": 0, "queued": 0, "total": 0, "max_concurrency": 1}
    out_ready = await dispatcher.tick()
    assert len(out_ready["dispatched"]) == 1
    assert out_ready["dispatched"][0]["card_id"] == card["id"]
    assert out_ready["dispatched"][0]["dag"] == "plan-local"
