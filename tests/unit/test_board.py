"""Unit tests for BoardService lifecycle, handle resolution, informs, reactions & /board commands."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from mypai.gateway.board import (
    BoardAmbiguousHandleError,
    BoardConflictError,
    BoardNotFoundError,
    BoardService,
)
from mypai.gateway.board_schemas import (
    BoardAuthorizeStageRequest,
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardParkRequest,
    BoardPromoteRequest,
    BoardRequestChangesRequest,
    BoardStageCompleteRequest,
)
from mypai.gateway.channels.base import OutboundResult
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.events import UiEventBus
from mypai.gateway.ids import short_handle
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.inbound_commands import handle_board_inform_reaction, handle_slash_command
from tests.unit.gateway_stubs import StubChatController, StubWorkflowTrigger


class InMemoryBoardDb:
    """In-memory Postgres double matching GatewayDatabase's Work Board methods."""

    def __init__(self) -> None:
        self.cards: dict[str, dict[str, Any]] = {}
        self.packs: dict[str, dict[str, Any]] = {}
        self.events: list[dict[str, Any]] = []
        self._event_seq = 0
        self.gateway_events: list[dict[str, Any]] = []

    async def ping(self) -> bool:
        return True

    async def insert_gateway_event(self, **kwargs: Any) -> dict[str, Any]:
        self.gateway_events.append(dict(kwargs))
        return dict(kwargs)

    async def create_board_card(
        self,
        *,
        card_id: str,
        title: str,
        description: str,
        source: str,
        lane: str,
        runner: str,
        status: str = "ideas",
        priority: int = 100,
        risk_level: str = "low",
        repo_path: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if idempotency_key:
            existing = await self.get_board_card_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing
        now = datetime.now(timezone.utc)
        row: dict[str, Any] = {
            "id": card_id,
            "idempotency_key": idempotency_key,
            "title": title,
            "description": description,
            "source": source,
            "lane": lane,
            "runner": runner,
            "status": status,
            "park_reason": None,
            "resume_status": None,
            "priority": int(priority),
            "risk_level": risk_level,
            "repo_path": repo_path,
            "plan_id": None,
            "plan_approved": False,
            "worktree_path": None,
            "branch_name": None,
            "base_commit_sha": None,
            "build_commit_sha": None,
            "latest_evidence_id": None,
            "approval_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "attempt_count": 0,
            "last_error": None,
            "metadata": dict(metadata or {}),
            "created_at": now,
            "updated_at": now,
        }
        self.cards[card_id] = row
        return dict(row)

    async def get_board_card(self, card_id: str) -> dict[str, Any] | None:
        row = self.cards.get(card_id)
        return dict(row) if row is not None else None

    async def get_board_card_by_idempotency_key(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        for row in self.cards.values():
            if row.get("idempotency_key") == idempotency_key:
                return dict(row)
        return None

    async def list_board_card_ids(self) -> list[str]:
        ordered = sorted(self.cards.values(), key=lambda r: r["created_at"], reverse=True)
        return [str(r["id"]) for r in ordered]

    async def list_board_cards(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        since: Any | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        rows = list(self.cards.values())
        if status:
            rows = [r for r in rows if r["status"] == status]
        if lane:
            rows = [r for r in rows if r["lane"] == lane]
        if since is not None:
            since_dt = datetime.fromisoformat(since) if isinstance(since, str) else since
            rows = [r for r in rows if r["updated_at"] >= since_dt]
        rows.sort(key=lambda r: (-int(r["priority"]), r["created_at"]))
        return [dict(r) for r in rows[:limit]]

    async def update_board_card(
        self, card_id: str, fields: dict[str, Any]
    ) -> dict[str, Any] | None:
        row = self.cards.get(card_id)
        if row is None:
            return None
        row.update(fields)
        row["updated_at"] = datetime.now(timezone.utc)
        return dict(row)

    async def delete_board_card(self, card_id: str) -> bool:
        return self.cards.pop(card_id, None) is not None

    async def reorder_board_cards(self, ordered_ids: list[str]) -> list[dict[str, Any]]:
        updated: list[dict[str, Any]] = []
        base = max(1000, len(ordered_ids) * 10 + 100)
        for idx, cid in enumerate(ordered_ids):
            if cid in self.cards:
                self.cards[cid]["priority"] = base - idx * 10
                self.cards[cid]["updated_at"] = datetime.now(timezone.utc)
                updated.append(dict(self.cards[cid]))
        return updated

    async def claim_next_dispatchable_card(
        self,
        *,
        from_status: str,
        to_status: str,
        lane: str | None,
        dagu_dag: str,
        dagu_run_id: str,
        require_plan_approved: bool = False,
    ) -> dict[str, Any] | None:
        candidates = [
            r
            for r in self.cards.values()
            if r["status"] == from_status
            and r["active_dagu_run_id"] is None
            and (lane is None or r["lane"] == lane)
            and (not require_plan_approved or bool(r.get("plan_approved")))
        ]
        if not candidates:
            return None
        candidates.sort(key=lambda r: (-int(r["priority"]), r["created_at"]))
        chosen = candidates[0]
        chosen["status"] = to_status
        chosen["active_dagu_dag"] = dagu_dag
        chosen["active_dagu_run_id"] = dagu_run_id
        chosen["last_error"] = None
        chosen["updated_at"] = datetime.now(timezone.utc)
        return dict(chosen)

    async def list_active_board_cards(self) -> list[dict[str, Any]]:
        rows = [r for r in self.cards.values() if r["active_dagu_run_id"] is not None]
        rows.sort(key=lambda r: r["updated_at"])
        return [dict(r) for r in rows]

    async def count_board_cards_by_status_lane(self) -> list[dict[str, Any]]:
        buckets: dict[tuple[str, str, bool], int] = {}
        for r in self.cards.values():
            key = (str(r["status"]), str(r["lane"]), bool(r.get("plan_approved")))
            buckets[key] = buckets.get(key, 0) + 1
        return [
            {"status": st, "lane": ln, "plan_approved": pa, "cnt": cnt}
            for (st, ln, pa), cnt in buckets.items()
        ]

    async def create_board_evidence_pack(
        self,
        *,
        pack_id: str,
        card_id: str,
        attempt_no: int,
        dagu_run_id: str,
        plan_id: str,
        build_commit_sha: str | None,
        goal_status: str,
        test_status: str,
        artifact_dir: str,
        summary_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = {
            "id": pack_id,
            "card_id": card_id,
            "attempt_no": int(attempt_no),
            "dagu_run_id": dagu_run_id,
            "plan_id": plan_id,
            "build_commit_sha": build_commit_sha,
            "goal_status": goal_status,
            "test_status": test_status,
            "artifact_dir": artifact_dir,
            "summary_json": dict(summary_json),
            "ui_surface": ui_surface,
            "created_at": datetime.now(timezone.utc),
        }
        self.packs[pack_id] = row
        return dict(row)

    async def get_board_evidence_pack(self, pack_id: str) -> dict[str, Any] | None:
        row = self.packs.get(pack_id)
        return dict(row) if row is not None else None

    async def list_board_evidence_packs(self, card_id: str) -> list[dict[str, Any]]:
        rows = [r for r in self.packs.values() if r["card_id"] == card_id]
        rows.sort(key=lambda r: (-int(r["attempt_no"]), r["created_at"]))
        return [dict(r) for r in rows]

    async def insert_board_event(
        self,
        *,
        card_id: str,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        self._event_seq += 1
        ev = {
            "id": self._event_seq,
            "card_id": card_id,
            "actor": actor,
            "event_type": event_type,
            "payload": dict(payload or {}),
            "created_at": datetime.now(timezone.utc),
        }
        self.events.append(ev)
        return dict(ev)

    async def list_board_events(self, card_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = [e for e in self.events if e["card_id"] == card_id]
        rows.sort(key=lambda e: int(e["id"]), reverse=True)
        return [dict(e) for e in rows[:limit]]


class _FakeInforms:
    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []

    async def create_inform(self, **kwargs: Any) -> dict[str, Any]:
        entry = {"id": f"IN-{len(self.created) + 1:04d}", **kwargs}
        self.created.append(entry)
        return {"ok": True, "inform_id": entry["id"], "inform": entry}

    async def get_inform(self, inform_id: str) -> dict[str, Any] | None:
        for item in self.created:
            if item["id"] == inform_id:
                return item
        return None


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send_message(self, text: str, **_kwargs: Any) -> OutboundResult:
        self.messages.append(text)
        return OutboundResult(channel="messenger", sent_ts=1700000001000)

    async def send_reaction(self, _emoji: str, _target_ts: int) -> None:
        return None


def _make_board(tmp_path: Path) -> tuple[BoardService, InMemoryBoardDb, _FakeInforms, list[str]]:
    cfg = GatewayConfig(
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
            high_priority_threshold=200,
            max_attempts=3,
        )
    )
    db = InMemoryBoardDb()
    informs = _FakeInforms()
    bus = UiEventBus()
    wakes: list[str] = []
    board = BoardService(
        cfg,
        cast(Any, db),
        informs=cast(Any, informs),
        event_bus=bus,
        on_wake_dispatcher=lambda: wakes.append("wake"),
    )
    return board, db, informs, wakes


@pytest.mark.asyncio
async def test_full_low_risk_and_high_risk_lifecycle(tmp_path: Path) -> None:
    board, db, informs, wakes = _make_board(tmp_path)

    # Low-risk card auto-approves plan -> build -> verify -> review -> ship -> done
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Add telemetry badge",
            description="Show call count in header",
            source="principal",
            lane="CLOUD",
            status="ideas",
            risk_level="low",
        )
    )
    assert card["id"].startswith("WK-")
    assert card["status"] == "ideas"
    assert card["runner"] == "agy"

    promoted = await board.promote_card(card["short_id"], BoardPromoteRequest())
    assert promoted["status"] == "backlog"
    assert len(wakes) >= 1

    # Simulate dispatcher claiming for plan
    claimed = await db.claim_next_dispatchable_card(
        from_status="backlog",
        to_status="planning",
        lane="CLOUD",
        dagu_dag="plan-cloud",
        dagu_run_id="wb-plan-1",
    )
    assert claimed is not None

    auth_plan = await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(stage="plan", lane="CLOUD", dagu_run_id="wb-plan-1"),
    )
    assert auth_plan["ok"] is True
    assert auth_plan["work_root"].endswith(card["id"])

    done_plan = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="plan",
            lane="CLOUD",
            dagu_run_id="wb-plan-1",
            outcome="ok",
            artifacts={"risk_level": "low", "summary": "Simple header badge"},
        ),
    )
    assert done_plan["card"]["status"] == "planned"
    assert done_plan["card"]["plan_approved"] is True
    assert done_plan["card"]["plan_id"].startswith("PL-")
    assert len(informs.created) == 0  # low-risk auto-approved, no Needs Plan OK inform

    # Claim build -> authorize with plan_id -> complete build -> verifying
    claimed_build = await db.claim_next_dispatchable_card(
        from_status="planned",
        to_status="building",
        lane="CLOUD",
        dagu_dag="build-cloud",
        dagu_run_id="wb-build-1",
        require_plan_approved=True,
    )
    assert claimed_build is not None
    await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(
            stage="build",
            lane="CLOUD",
            dagu_run_id="wb-build-1",
            token=done_plan["card"]["plan_id"],
        ),
    )
    done_build = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="build",
            lane="CLOUD",
            dagu_run_id="wb-build-1",
            outcome="ok",
            artifacts={
                "worktree_path": str(tmp_path / "cloud-work" / card["id"] / "worktree"),
                "branch_name": f"board/{card['short_id']}",
                "base_commit_sha": "aaa111",
                "build_commit_sha": "bbb222",
            },
        ),
    )
    assert done_build["card"]["status"] == "verifying"
    assert done_build["card"]["build_commit_sha"] == "bbb222"

    # Claim verify -> authorize with build_commit_sha -> complete verify -> Evidence Pack + Review inform
    claimed_verify = await db.claim_next_dispatchable_card(
        from_status="verifying",
        to_status="verifying",
        lane="CLOUD",
        dagu_dag="verify-cloud",
        dagu_run_id="wb-verify-1",
    )
    assert claimed_verify is not None
    await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(
            stage="verify",
            lane="CLOUD",
            dagu_run_id="wb-verify-1",
            token="bbb222",
        ),
    )
    done_verify = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="verify",
            lane="CLOUD",
            dagu_run_id="wb-verify-1",
            outcome="ok",
            artifacts={
                "attempt_no": 1,
                "goal_status": "pass",
                "test_status": "pass",
                "summary_json": {
                    "summary": "All criteria met.",
                    "criteria": [
                        {"criterion": "Badge visible", "verdict": "PASS", "evidence": "UI test ok"}
                    ],
                },
            },
        ),
    )
    assert done_verify["card"]["status"] == "review"
    pack = done_verify["evidence_pack"]
    assert pack["id"].startswith("EP-")
    assert pack["ui_surface"]["version"] == "a2ui/0.8"
    assert len(informs.created) == 1
    assert informs.created[0]["metadata"]["board_gate"] == "review_ship"

    # Ship -> approved_to_ship with AP-<uuidv7> -> claim ship -> authorize -> complete -> done
    shipped = await board.ship_card(card["short_id"])
    assert shipped["status"] == "approved_to_ship"
    assert shipped["approval_id"].startswith("AP-")

    claimed_ship = await db.claim_next_dispatchable_card(
        from_status="approved_to_ship",
        to_status="shipping",
        lane=None,
        dagu_dag="ship-serial",
        dagu_run_id="wb-ship-1",
    )
    assert claimed_ship is not None
    await board.authorize_stage(
        card["id"],
        BoardAuthorizeStageRequest(
            stage="ship",
            lane="CLOUD",
            dagu_run_id="wb-ship-1",
            token=shipped["approval_id"],
        ),
    )
    done_ship = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="ship",
            lane="CLOUD",
            dagu_run_id="wb-ship-1",
            outcome="ok",
            artifacts={"merged": True, "build_commit_sha": "bbb222"},
        ),
    )
    assert done_ship["card"]["status"] == "done"
    assert done_ship["card"]["worktree_path"] is None
    assert len(await board.list_evidence_packs(card["id"])) == 1
    assert (await board.get_evidence_pack(card["id"], pack["short_id"]))["id"] == pack["id"]
    assert len(await board.list_events(card["id"])) >= 6


@pytest.mark.asyncio
async def test_high_risk_plan_approval_changes_replan_park_resume(tmp_path: Path) -> None:
    board, db, informs, _wakes = _make_board(tmp_path)

    card = await board.create_card(
        BoardCardCreateRequest(
            title="Refactor DB pool",
            description="High-risk refactor",
            lane="LOCAL",
            status="backlog",
            risk_level="high",
        )
    )
    await db.claim_next_dispatchable_card(
        from_status="backlog",
        to_status="planning",
        lane="LOCAL",
        dagu_dag="plan-local",
        dagu_run_id="wb-p-hi",
    )
    res = await board.complete_stage(
        card["id"],
        BoardStageCompleteRequest(
            stage="plan",
            lane="LOCAL",
            dagu_run_id="wb-p-hi",
            outcome="ok",
            artifacts={"risk_level": "high"},
        ),
    )
    assert res["card"]["status"] == "planned"
    assert res["card"]["plan_approved"] is False
    assert res["card"]["needs_plan_approval"] is True
    assert len(informs.created) == 1
    assert informs.created[0]["metadata"]["board_gate"] == "plan_approval"

    # Approve via reaction 👍
    reply = await board.handle_inform_reaction(informs.created[0], "👍")
    assert reply is not None and "Plan approved" in reply
    assert (await board.get_card(card["id"]))["plan_approved"] is True

    # Move card directly into review to test request_changes, replan, park & resume
    await db.update_board_card(
        card["id"],
        {"status": "review", "worktree_path": "/tmp/wt", "branch_name": "board/test"},
    )
    changed = await board.request_changes(
        card["id"],
        BoardRequestChangesRequest(feedback="Add timeout unit test"),
    )
    assert changed["status"] == "planned"
    assert changed["plan_approved"] is True
    assert changed["worktree_path"] == "/tmp/wt"
    assert changed["metadata"]["latest_feedback"] == "Add timeout unit test"

    replanned = await board.replan_card(card["id"])
    assert replanned["status"] == "backlog"
    assert replanned["plan_approved"] is False

    parked = await board.park_card(card["id"], BoardParkRequest(reason="someday", note="Later"))
    assert parked["status"] == "parked"
    assert parked["park_reason"] == "someday"
    assert parked["resume_status"] == "backlog"

    resumed = await board.resume_card(card["id"])
    assert resumed["status"] == "backlog"
    assert resumed["park_reason"] is None


@pytest.mark.asyncio
async def test_lifeos_idea_spam_policy_and_reaction_triage(tmp_path: Path) -> None:
    board, _db, informs, _wakes = _make_board(tmp_path)

    # Normal priority LifeOS LOCAL idea -> 0 mid-day informs (batched in daily-digest)
    normal = await board.create_card(
        BoardCardCreateRequest(
            title="Routine note cleanup",
            description="Tidy weekly archive",
            source="lifeos",
            lane="LOCAL",
            status="ideas",
            priority=100,
        )
    )
    assert len(informs.created) == 0

    # High priority (>= 200) LifeOS LOCAL idea -> single interactive confirm inform
    urgent = await board.create_card(
        BoardCardCreateRequest(
            title="Urgent backup check",
            description="Disk near threshold",
            source="lifeos",
            lane="LOCAL",
            status="ideas",
            priority=250,
            idempotency_key="harvest:2026-12-17:backup",
        )
    )
    assert len(informs.created) == 1
    assert informs.created[0]["metadata"]["board_gate"] == "idea_promote"

    # Idempotent replay does NOT duplicate card or inform
    replay = await board.create_card(
        BoardCardCreateRequest(
            title="Urgent backup check",
            description="Disk near threshold",
            source="lifeos",
            lane="LOCAL",
            status="ideas",
            priority=250,
            idempotency_key="harvest:2026-12-17:backup",
        )
    )
    assert replay["id"] == urgent["id"]
    assert len(informs.created) == 1

    # 👍 promotes keeping LOCAL
    reply = await board.handle_inform_reaction(informs.created[0], "👍")
    assert reply is not None and "Promoted" in reply
    updated = await board.get_card(urgent["id"])
    assert updated["status"] == "backlog"
    assert updated["lane"] == "LOCAL"

    # 👎 on another idea dismisses/parks someday
    reply_dismiss = await board.handle_inform_reaction(
        {"metadata": {"board_card_id": normal["id"], "board_gate": "idea_promote"}},
        "👎",
    )
    assert reply_dismiss is not None and "Dismissed" in reply_dismiss
    assert (await board.get_card(normal["id"]))["status"] == "parked"


@pytest.mark.asyncio
async def test_short_handle_ambiguity_patch_reorder_and_delete(tmp_path: Path) -> None:
    board, db, _informs, _wakes = _make_board(tmp_path)

    id_a = "WK-0195a000-0000-7000-8000-00000011abcd"
    id_b = "WK-0195a000-0000-7000-8000-00000022abcd"
    await db.create_board_card(
        card_id=id_a,
        title="Card A",
        description="First",
        source="principal",
        lane="LOCAL",
        runner="lifeos-local",
        status="backlog",
    )
    await db.create_board_card(
        card_id=id_b,
        title="Card B",
        description="Second",
        source="principal",
        lane="LOCAL",
        runner="lifeos-local",
        status="backlog",
    )

    with pytest.raises(BoardAmbiguousHandleError) as exc_info:
        await board.get_card("WK-abcd")
    assert len(exc_info.value.matches) == 2

    # 6-hex disambiguates cleanly
    got_a = await board.get_card("WK-11abcd")
    assert got_a["id"] == id_a

    patched = await board.patch_card("WK-11abcd", BoardCardPatchRequest(title="Card A2"))
    assert patched["title"] == "Card A2"

    reordered = await board.reorder_backlog(["WK-22abcd", "WK-11abcd"])
    assert [c["id"] for c in reordered] == [id_b, id_a]
    assert reordered[0]["priority"] > reordered[1]["priority"]

    assert await board.delete_card("WK-22abcd") is True
    with pytest.raises(BoardNotFoundError):
        await board.get_card(id_b)

    # Cannot delete active card
    await db.update_board_card(id_a, {"active_dagu_run_id": "wb-run-busy"})
    with pytest.raises(BoardConflictError):
        await board.delete_card(id_a)


@pytest.mark.asyncio
async def test_signal_board_slash_commands_and_reactions(tmp_path: Path) -> None:
    board, db, _informs, _wakes = _make_board(tmp_path)
    cfg = GatewayConfig()
    channel = _FakeChannel()
    router = InboundRouter(
        cfg,
        cast(Any, db),
        cast(Any, channel),
        cast(Any, None),
        cast(Any, None),
        StubWorkflowTrigger(),
        StubChatController(),
    )
    setattr(router, "_board", board)

    c1 = await board.create_card(
        BoardCardCreateRequest(
            title="Idea one", description="Details", lane="LOCAL", status="ideas"
        )
    )
    short1 = short_handle(c1["id"])

    await handle_slash_command(router, "/board", [])
    assert "Work Board" in channel.messages[-1]

    # Principal Signal `/board promote <id> cloud` confirms downgrade explicitly
    await handle_slash_command(router, f"/board promote {short1} cloud", [])
    assert "Promoted" in channel.messages[-1]
    assert (await board.get_card(c1["id"]))["lane"] == "CLOUD"
    assert (await board.get_card(c1["id"]))["status"] == "backlog"

    # Set up Needs Plan OK -> `/board ok <id>`
    await db.update_board_card(
        c1["id"], {"status": "planned", "plan_id": "PL-0195a000-0000-7000-8000-000000000001"}
    )
    await handle_slash_command(router, f"/board ok {short1}", [])
    assert "Plan approved" in channel.messages[-1]
    assert (await board.get_card(c1["id"]))["plan_approved"] is True

    # Set up Review -> `/board changes <id> fix lint` -> back to planned
    await db.update_board_card(c1["id"], {"status": "review"})
    await handle_slash_command(router, f"/board changes {short1} fix lint warnings", [])
    assert "Changes requested" in channel.messages[-1]
    got = await board.get_card(c1["id"])
    assert got["status"] == "planned"
    assert got["metadata"]["latest_feedback"] == "fix lint warnings"

    # Review -> `/board ship <id>`
    await db.update_board_card(c1["id"], {"status": "review"})
    await handle_slash_command(router, f"/board ship {short1}", [])
    assert "Approved to ship" in channel.messages[-1]
    assert (await board.get_card(c1["id"]))["status"] == "approved_to_ship"

    # `/board park` and `/board resume`
    await handle_slash_command(router, f"/board park {short1} paused-in-review", [])
    assert "Parked" in channel.messages[-1]
    assert (await board.get_card(c1["id"]))["park_reason"] == "paused-in-review"

    await handle_slash_command(router, f"/board resume {short1}", [])
    assert "Resumed" in channel.messages[-1]
    assert (await board.get_card(c1["id"]))["status"] == "review"

    # Signal 👍 reaction helper ships review card
    handled = await handle_board_inform_reaction(
        router,
        {"metadata": {"board_card_id": c1["id"], "board_gate": "review_ship"}},
        "👍",
    )
    assert handled is True
    assert "Approved to ship" in channel.messages[-1]
