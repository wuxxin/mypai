"""Milestone 22 Wave 1 Track C tests: Auto-Decision Work Board + Inline Cleanup + Rewind.

Covers all 4 W1-C deliverables hermetically:
1. Unified inline resource cleanup (`_cleanup_card_resources`) on delete, merge(source),
   update_privacy_scope(old_root), replan(fresh), and ship (both `cmd_ship` and `complete_stage`).
2. Verify Still Applicable gate (0-LLM pre-check, read-only policy-judge + local Strata llguidance
   JSON schema `response_format`, hard high-risk floor, locked auto-decision outcomes, persistence,
   and `/v1` + `/ui` routes).
3. Verify-Before-Merge DAG pipeline (`board-dedup-triage.yaml`) + real `board:dedup` execution
   callback (Approve Merge, Swap & Merge, Dismiss, structured Target vs. Source rationale).
4. Rewind from `review` and `approved_to_ship` -> `planning` (`fresh` vs. `extend`, pending
   `ship-serial` cancellation, optional note, HTTP routes).
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from mypai.cli import board_stage
from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import (
    BoardCardCreateRequest,
    BoardPrivacyScopeUpdateRequest,
    BoardReplanRequest,
    BoardRequestChangesRequest,
    BoardStageCompleteRequest,
    BoardVerifyAllRequest,
    BoardVerifyApplicableRequest,
)
from mypai.gateway.config import (
    BoardConfig,
    DecisionJudgeConfig,
    DecisionsConfig,
    GatewayConfig,
)
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.decisions import (
    APPLICABILITY_VERDICT_JSON_SCHEMA,
    ApplicabilityVerdictResult,
    DecisionEngine,
    build_llguidance_response_format,
    is_local_strata_route,
    parse_applicability_verdict,
)
from mypai.gateway.events import UiEventBus
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routes import build_ui_routes
from mypai.gateway.routes.board import build_board_routes
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.ui_auth import UiAuthManager
from mypai.ids import short_handle
from tests.unit.gateway_stubs import StubChatController
from tests.unit.test_board import InMemoryBoardDb

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


class _TrackingBoardDb(InMemoryBoardDb):
    """InMemoryBoardDb extended with principal_message_refs & principal_asks tracking."""

    def __init__(self) -> None:
        super().__init__()
        self.message_refs: dict[tuple[str, str], list[str]] = {}
        self.deleted_message_refs: list[tuple[str, str]] = []
        self.asks: dict[str, dict[str, Any]] = {}
        self.ui_sessions: dict[str, dict[str, Any]] = {}

    async def delete_message_refs(
        self,
        target_kind: str,
        target_id: str,
        *,
        channel: str | None = None,
    ) -> int:
        self.deleted_message_refs.append((target_kind, target_id))
        existed = self.message_refs.pop((target_kind, target_id), [])
        return len(existed)

    async def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        row = self.asks.get(ask_id)
        return dict(row) if row is not None else None


class _FakeWorkflows:
    def __init__(self) -> None:
        self.stopped: list[tuple[str, str]] = []

    async def stop_dag_run(self, dag_name: str, run_id: str) -> bool:
        self.stopped.append((dag_name, run_id))
        return True


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send_message(self, text: str, **_kwargs: Any) -> Any:
        self.messages.append(text)
        return {"sent_ts": 12345}


class _FakeApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


class _StubApplicabilityEngine:
    def __init__(self, verdict: ApplicabilityVerdictResult) -> None:
        self.verdict = verdict
        self.calls: list[dict[str, Any]] = []

    async def evaluate_applicability(
        self,
        card: dict[str, Any],
        *,
        precheck: dict[str, Any],
        repo_path: Path | None = None,
        judge_name: str = "policy-judge",
    ) -> ApplicabilityVerdictResult:
        self.calls.append(
            {
                "card_id": card.get("id"),
                "precheck": dict(precheck),
                "repo_path": repo_path,
                "judge_name": judge_name,
            }
        )
        return self.verdict


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_git_repo(repo: Path) -> str:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@mypai.local")
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "feature.py").write_text("VALUE = 1\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "init")
    return _git(repo, "rev-parse", "HEAD")


def _create_card_worktree(repo: Path, work_root: Path, branch_name: str) -> Path:
    wt = work_root / "worktree"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _git(repo, "worktree", "add", "-b", branch_name, str(wt), "HEAD")
    (wt / "src" / "feature.py").write_text("VALUE = 2\n", encoding="utf-8")
    _git(wt, "add", "-A")
    _git(wt, "commit", "-m", "card work")
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / "PL-test.json").write_text('{"goal": "x"}\n', encoding="utf-8")
    return wt


def _branch_exists(repo: Path, branch_name: str) -> bool:
    proc = subprocess.run(
        ["git", "-C", str(repo), "show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        check=False,
    )
    return proc.returncode == 0


def _make_board(
    tmp_path: Path,
    *,
    decision_engine: Any = None,
    workflows: Any = None,
    channel: Any = None,
) -> tuple[BoardService, _TrackingBoardDb, UiEventBus, GatewayConfig]:
    cfg = GatewayConfig(
        token_admin="secret-bearer",
        ui_password="pw",
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
        ),
    )
    db = _TrackingBoardDb()
    bus = UiEventBus()
    board = BoardService(
        cfg,
        db,
        workflows=workflows,
        channel=channel,
        event_bus=bus,
        decision_engine=decision_engine,
    )
    return board, db, bus, cfg


# Deliverable 1: Unified Inline Resource Cleanup (Seam 1)


@pytest.mark.asyncio
async def test_inline_cleanup_on_delete_merge_scope_change_replan_fresh_and_ship(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    head_sha = _init_git_repo(repo)
    board, db, _bus, cfg = _make_board(tmp_path)

    # 1. delete_card cleans up worktree, branch, work_root dir, and principal_message_refs
    c_del = await board.create_card(
        BoardCardCreateRequest(
            title="Delete target",
            description="Has worktree and branch",
            privacy_scope="private_required",
            repo_path=str(repo),
        )
    )
    cid_del = c_del["id"]
    br_del = f"board/{short_handle(cid_del)}"
    wr_del = cfg.board.local_work_root / cid_del
    wt_del = _create_card_worktree(repo, wr_del, br_del)
    await db.update_board_card(cid_del, {"worktree_path": str(wt_del), "branch_name": br_del})
    db.message_refs[("board_card", cid_del)] = ["ts-1"]

    assert await board.delete_card(cid_del) is True
    assert not wt_del.exists()
    assert not wr_del.exists()
    assert not _branch_exists(repo, br_del)
    assert ("board_card", cid_del) in db.deleted_message_refs

    # 2. merge_cards cleans up source worktree, branch, work_root dir, and message_refs
    c_tgt = await board.create_card(
        BoardCardCreateRequest(
            title="Keep target",
            description="Target idea",
            privacy_scope="non_private",
            status="ideas",
            repo_path=str(repo),
        )
    )
    c_src = await board.create_card(
        BoardCardCreateRequest(
            title="Merge source",
            description="Source idea",
            privacy_scope="non_private",
            status="ideas",
            repo_path=str(repo),
        )
    )
    src_id = c_src["id"]
    br_src = f"mypai/board/{short_handle(src_id)}"
    wr_src = cfg.board.cloud_work_root / src_id
    wt_src = _create_card_worktree(repo, wr_src, br_src)
    await db.update_board_card(src_id, {"worktree_path": str(wt_src), "branch_name": br_src})
    db.message_refs[("board_card", src_id)] = ["ts-src"]

    merged = await board.merge_cards(src_id, c_tgt["id"])
    assert merged["id"] == c_tgt["id"]
    assert not wt_src.exists()
    assert not wr_src.exists()
    assert not _branch_exists(repo, br_src)
    assert ("board_card", src_id) in db.deleted_message_refs

    # 3. update_privacy_scope cleans up old_root (and its worktree/branch) while populating new_root
    c_scope = await board.create_card(
        BoardCardCreateRequest(
            title="Scope switcher",
            description="Starts private then moves non_private",
            privacy_scope="private_required",
            status="ideas",
            repo_path=str(repo),
        )
    )
    sid = c_scope["id"]
    br_scope = f"mypai/board/{short_handle(sid)}"
    old_wr = cfg.board.local_work_root / sid
    new_wr = cfg.board.cloud_work_root / sid
    wt_scope = _create_card_worktree(repo, old_wr, br_scope)
    await db.update_board_card(sid, {"worktree_path": str(wt_scope), "branch_name": br_scope})

    moved = await board.update_privacy_scope(
        sid,
        BoardPrivacyScopeUpdateRequest(privacy_scope="non_private", confirm_downgrade=True),
        actor="principal",
    )
    assert moved["privacy_scope"] == "non_private"
    assert moved["worktree_path"] is None
    assert moved["branch_name"] is None
    assert not old_wr.exists()
    assert not _branch_exists(repo, br_scope)
    assert (new_wr / "card-spec.json").is_file()

    # 4. replan(mode="fresh") synchronously removes worktree, branch, and work_root
    c_rep = await board.create_card(
        BoardCardCreateRequest(
            title="Replan fresh card",
            description="Needs clean restart",
            privacy_scope="non_private",
            status="backlog",
            repo_path=str(repo),
        )
    )
    rid = c_rep["id"]
    br_rep = f"board/{short_handle(rid)}"
    wr_rep = cfg.board.cloud_work_root / rid
    wt_rep = _create_card_worktree(repo, wr_rep, br_rep)
    await db.update_board_card(
        rid,
        {
            "status": "review",
            "worktree_path": str(wt_rep),
            "branch_name": br_rep,
            "base_commit_sha": head_sha,
            "build_commit_sha": _git(wt_rep, "rev-parse", "HEAD"),
        },
    )

    replanned = await board.replan_card(
        rid, BoardReplanRequest(mode="fresh", note="Start clean from main")
    )
    assert replanned["status"] == "backlog"
    assert replanned["worktree_path"] is None
    assert replanned["branch_name"] is None
    assert replanned["build_commit_sha"] is None
    assert not wt_rep.exists()
    assert not wr_rep.exists()
    assert not _branch_exists(repo, br_rep)

    # 5. ship stage completion cleans up remaining work_root (including .runs/) + message_refs
    c_ship = await board.create_card(
        BoardCardCreateRequest(
            title="Ship cleanup card",
            description="Ships to done",
            privacy_scope="private_required",
            status="backlog",
            repo_path=str(repo),
        )
    )
    shid = c_ship["id"]
    br_ship = f"mypai/board/{short_handle(shid)}"
    wr_ship = cfg.board.local_work_root / shid
    wt_ship = _create_card_worktree(repo, wr_ship, br_ship)
    (wr_ship / ".runs" / "run-ship").mkdir(parents=True, exist_ok=True)
    (wr_ship / ".runs" / "run-ship" / "payload.json").write_text("{}", encoding="utf-8")
    await db.update_board_card(
        shid,
        {
            "status": "shipping",
            "active_dagu_run_id": "run-ship",
            "active_dagu_dag": "ship-serial",
            "worktree_path": str(wt_ship),
            "branch_name": br_ship,
        },
    )
    db.message_refs[("board_card", shid)] = ["ts-ship"]

    res_ship = await board.complete_stage(
        shid,
        BoardStageCompleteRequest(
            stage="ship",
            lane="LOCAL",
            dagu_run_id="run-ship",
            outcome="ok",
            artifacts={"merged": True, "branch_name": br_ship},
        ),
    )
    assert res_ship["card"]["status"] == "done"
    assert not wt_ship.exists()
    assert not wr_ship.exists()
    assert not _branch_exists(repo, br_ship)
    assert ("board_card", shid) in db.deleted_message_refs


def test_cmd_ship_inline_cleanup_removes_worktree_branch_and_work_root(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    lifeos_cwd = tmp_path / "lifeos"
    card_id = "WK-0194f000-0000-7000-8000-000000009911"
    work_root = lifeos_cwd / "WORK" / card_id
    branch_name = f"mypai/board/{short_handle(card_id)}"
    wt = _create_card_worktree(repo, work_root, branch_name)
    build_sha = _git(wt, "rev-parse", "HEAD")

    card_json = tmp_path / "card.json"
    card_json.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Ship CLI cleanup",
                "privacy_scope": "private_required",
                "repo_path": str(repo),
                "worktree_path": str(wt),
                "branch_name": branch_name,
                "build_commit_sha": build_sha,
                "approval_id": "AP-ship-1",
            }
        ),
        encoding="utf-8",
    )
    out_payload = tmp_path / "ship-out.json"
    env = {
        "LIFEOS_CWD": str(lifeos_cwd),
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "PATH": "/usr/bin:/bin",
    }

    rc = board_stage.main(
        [
            "ship",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_json),
            "--approval-id",
            "AP-ship-1",
            "--build-sha",
            build_sha,
            "--output-payload",
            str(out_payload),
        ],
        env=env,
    )
    assert rc == 0
    assert not wt.exists()
    assert not work_root.exists()
    assert not _branch_exists(repo, branch_name)
    assert "VALUE = 2" in (repo / "src" / "feature.py").read_text(encoding="utf-8")


# Deliverable 2: Verify Still Applicable Gate (Seam 3)


@pytest.mark.asyncio
async def test_verify_applicable_zero_llm_precheck_and_locked_auto_decision_outcomes(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)

    # 1. 0-LLM unchanged pre-check fast-path: HEAD == plan_base_commit_sha & path exists
    stub_engine = _StubApplicabilityEngine(
        ApplicabilityVerdictResult(
            status="obsolete",
            confidence="high",
            still_valid_summary="",
            evidence_refs=["should-not-be-called"],
        )
    )
    board, db, _bus, _cfg = _make_board(tmp_path, decision_engine=stub_engine)
    c_unchanged = await board.create_card(
        BoardCardCreateRequest(
            title="Touch feature.py",
            description="Modify `src/feature.py` to support caching.",
            privacy_scope="non_private",
            status="backlog",
            repo_path=str(repo),
        )
    )
    await db.update_board_card(c_unchanged["id"], {"plan_base_commit_sha": base_sha})

    res_fast = await board.verify_card_applicable(c_unchanged["id"])
    assert res_fast["llm_invoked"] is False
    assert res_fast["outcome"] == "skipped_precheck_unchanged"
    assert res_fast["card"]["status"] == "backlog"
    assert res_fast["card"]["applicability_checked_at"] is not None
    assert res_fast["card"]["applicability_json"]["status"] == "valid"
    assert len(stub_engine.calls) == 0

    # Advance repo HEAD so Step 1 triggers Step 2 LLM verifier
    (repo / "src" / "feature.py").write_text("VALUE = 99\n", encoding="utf-8")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "implement caching")
    new_head = _git(repo, "rev-parse", "HEAD")

    # 2. obsolete + high confidence + risk_level=low -> auto-archived (park_reason="obsolete") + 1-click restore
    stub_engine.verdict = ApplicabilityVerdictResult(
        status="obsolete",
        confidence="high",
        still_valid_summary="",
        evidence_refs=[f"commit:{new_head[:12]}", "src/feature.py:L1"],
        reasoning="Caching already implemented in HEAD.",
        model="policy-judge",
    )
    res_obs = await board.verify_card_applicable(c_unchanged["id"])
    assert res_obs["llm_invoked"] is True
    assert res_obs["outcome"] == "auto_archived_obsolete"
    assert res_obs["card"]["status"] == "parked"
    assert res_obs["card"]["park_reason"] == "obsolete"
    assert res_obs["card"]["resume_status"] == "backlog"
    assert "Auto-archived obsolete" in res_obs["card"]["metadata"]["applicability_note"]
    assert res_obs["card"]["applicability_json"]["evidence_refs"] == [
        f"commit:{new_head[:12]}",
        "src/feature.py:L1",
    ]
    # 1-click restore back to backlog
    restored = await board.resume_card(c_unchanged["id"])
    assert restored["status"] == "backlog"
    assert restored["park_reason"] is None

    # 3. obsolete + high confidence + risk_level=high -> HARD SAFETY FLOOR parks paused-in-review (NEVER auto-archives!)
    c_high = await board.create_card(
        BoardCardCreateRequest(
            title="High-risk auth cleanup",
            description="Modify `src/feature.py` auth guard.",
            privacy_scope="non_private",
            status="ideas",
            risk_level="high",
            repo_path=str(repo),
        )
    )
    await db.update_board_card(c_high["id"], {"plan_base_commit_sha": base_sha})
    res_high = await board.verify_card_applicable(c_high["id"])
    assert res_high["outcome"] == "parked_needs_principal"
    assert res_high["card"]["status"] == "parked"
    assert res_high["card"]["park_reason"] == "paused-in-review"
    assert res_high["card"]["resume_status"] == "ideas"
    assert "high-risk safety floor" in res_high["card"]["metadata"]["applicability_note"]

    # 4. partially_valid + high confidence + risk_level=low -> auto-rewrites description & keeps lane
    c_part = await board.create_card(
        BoardCardCreateRequest(
            title="Add caching and telemetry",
            description="Part A: caching in `src/feature.py`. Part B: emit metric counter.",
            privacy_scope="non_private",
            status="ideas",
            risk_level="low",
            repo_path=str(repo),
        )
    )
    await db.update_board_card(c_part["id"], {"plan_base_commit_sha": base_sha})
    stub_engine.verdict = ApplicabilityVerdictResult(
        status="partially_valid",
        confidence="high",
        still_valid_summary="Emit metric counter for cache hits in src/feature.py (caching already landed).",
        evidence_refs=["src/feature.py:L1"],
        reasoning="Part A is done; Part B remains.",
        model="policy-judge",
    )
    res_part = await board.verify_card_applicable(c_part["id"])
    assert res_part["outcome"] == "auto_rewritten_partial"
    assert res_part["card"]["status"] == "ideas"
    assert "Emit metric counter for cache hits" in res_part["card"]["description"]
    assert "Applicability Verification" in res_part["card"]["description"]
    assert "Part A: caching" in res_part["card"]["metadata"]["previous_description"]

    # 5. medium/low confidence -> annotate arguments & park paused-in-review
    c_med = await board.create_card(
        BoardCardCreateRequest(
            title="Uncertain refactor",
            description="Refactor `src/feature.py` helper.",
            privacy_scope="non_private",
            status="backlog",
            risk_level="low",
            repo_path=str(repo),
        )
    )
    await db.update_board_card(c_med["id"], {"plan_base_commit_sha": base_sha})
    stub_engine.verdict = ApplicabilityVerdictResult(
        status="obsolete",
        confidence="medium",
        still_valid_summary="",
        evidence_refs=["src/feature.py:L1"],
        reasoning="File changed, unclear whether all edge cases are covered.",
        model="policy-judge",
    )
    res_med = await board.verify_card_applicable(c_med["id"])
    assert res_med["outcome"] == "parked_needs_principal"
    assert res_med["card"]["status"] == "parked"
    assert res_med["card"]["park_reason"] == "paused-in-review"
    assert res_med["card"]["resume_status"] == "backlog"

    # 6. dry_run & verify_all_cards respect non-mutation and aggregate counts cleanly
    dry_single = await board.verify_card_applicable(
        c_part["id"], BoardVerifyApplicableRequest(force_llm=True, dry_run=True)
    )
    assert dry_single["dry_run"] is True
    assert dry_single["llm_invoked"] is True

    summary_all = await board.verify_all_cards(
        BoardVerifyAllRequest(statuses=["ideas", "backlog"], dry_run=True)
    )
    assert summary_all["ok"] is True
    assert summary_all["dry_run"] is True
    assert summary_all["checked"] >= 1


@pytest.mark.asyncio
async def test_decision_engine_applicability_policy_judge_and_strata_llguidance(
    tmp_path: Path,
) -> None:
    # 1. Verify canonical prompt file exists and parser fails closed on defects
    prompt_file = PROMPTS_ROOT / "board-verify-applicable.md"
    assert prompt_file.is_file()
    assert parse_applicability_verdict("not json").confidence == "low"
    # High-confidence obsolete without evidence_refs fails closed to low confidence
    no_ev = parse_applicability_verdict(
        json.dumps(
            {
                "status": "obsolete",
                "confidence": "high",
                "still_valid_summary": "",
                "evidence_refs": [],
            }
        )
    )
    assert no_ev.confidence == "low"

    # 2. policy-judge (tool_agent) passes read-only command + canonical prompt + strict schema
    seen_cmds: list[list[str]] = []

    async def _fake_tool_runner(cmd: list[str], _timeout: float) -> str:
        seen_cmds.append(list(cmd))
        return json.dumps(
            {
                "status": "partially_valid",
                "confidence": "high",
                "still_valid_summary": "Remaining metric hook only.",
                "evidence_refs": ["src/mypai/gateway/board.py:L10"],
            }
        )

    cfg_tool = GatewayConfig(
        decisions=DecisionsConfig(
            enabled=True,
            judges={
                "policy-judge": DecisionJudgeConfig(
                    runner="tool_agent",
                    command=["omp-call", "--local", "--tools", "read,grep,glob"],
                    extra_args=["--no-tools"],
                    prompt_file=PROMPTS_ROOT / "judges" / "policy-judge.md",
                    timeout_seconds=15.0,
                )
            },
        )
    )
    engine_tool = DecisionEngine(
        cfg_tool,
        tool_runner=_fake_tool_runner,
        prompts_dir=PROMPTS_ROOT,
    )
    res_tool = await engine_tool.evaluate_applicability(
        {"id": "WK-1", "title": "Test", "description": "Desc", "risk_level": "low"},
        precheck={"commits_since_base": 3},
        repo_path=tmp_path,
    )
    assert res_tool.status == "partially_valid"
    assert res_tool.confidence == "high"
    assert len(seen_cmds) == 1
    cmd_str = " ".join(seen_cmds[0])
    assert "board-verify-applicable.md" in cmd_str
    assert "--output-schema" in seen_cmds[0]
    assert "--no-tools" in seen_cmds[0]
    assert "read,grep,glob" in cmd_str

    # 2a. Fail-closed guard rejects policy-judge missing --no-tools (which would expose MCP/extensions)
    cfg_no_guard = GatewayConfig(
        decisions=DecisionsConfig(
            enabled=True,
            judges={
                "policy-judge": DecisionJudgeConfig(
                    runner="tool_agent",
                    command=["omp-call", "--local", "--tools", "read,grep,glob"],
                    prompt_file=PROMPTS_ROOT / "judges" / "policy-judge.md",
                    timeout_seconds=15.0,
                )
            },
        )
    )
    res_no_guard = await DecisionEngine(
        cfg_no_guard,
        tool_runner=_fake_tool_runner,
        prompts_dir=PROMPTS_ROOT,
    ).evaluate_applicability(
        {"id": "WK-missing-notools", "title": "Unsafe", "description": "Desc", "risk_level": "low"},
        precheck={"commits_since_base": 1},
        repo_path=tmp_path,
    )
    assert res_no_guard.status == "valid"
    assert res_no_guard.confidence == "low"
    assert "--no-tools" in res_no_guard.reasoning

    # 2b. Fail-closed guard rejects any policy-judge configured with write/edit/bash tools
    cfg_unsafe = GatewayConfig(
        decisions=DecisionsConfig(
            enabled=True,
            judges={
                "policy-judge": DecisionJudgeConfig(
                    runner="tool_agent",
                    command=["omp-call", "--local", "--tools", "read,write,bash"],
                    prompt_file=PROMPTS_ROOT / "judges" / "policy-judge.md",
                    timeout_seconds=15.0,
                )
            },
        )
    )
    engine_unsafe = DecisionEngine(
        cfg_unsafe,
        tool_runner=_fake_tool_runner,
        prompts_dir=PROMPTS_ROOT,
    )
    res_unsafe = await engine_unsafe.evaluate_applicability(
        {"id": "WK-unsafe", "title": "Unsafe", "description": "Desc", "risk_level": "low"},
        precheck={"commits_since_base": 1},
    )
    assert res_unsafe.confidence == "low"
    assert "forbids non-read-only tools" in res_unsafe.reasoning
    assert len(seen_cmds) == 1  # tool runner was NEVER called!

    # 3. Direct LLM route to local Strata uses llguidance strict json_schema response_format
    assert is_local_strata_route("http://127.0.0.1:21080/v1", "chat") is True
    assert is_local_strata_route("https://api.example.com/v1", "chat") is False
    rf = build_llguidance_response_format(
        "BoardApplicabilityVerdict", APPLICABILITY_VERDICT_JSON_SCHEMA, strict=True
    )
    assert rf["type"] == "json_schema"
    assert rf["json_schema"]["strict"] is True
    assert rf["json_schema"]["schema"]["additionalProperties"] is False

    captured_bodies: list[dict[str, Any]] = []

    def _strata_handler(request: httpx.Request) -> httpx.Response:
        captured_bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "qwen-strata",
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "status": "obsolete",
                                    "confidence": "high",
                                    "still_valid_summary": "",
                                    "evidence_refs": ["src/a.py:L1"],
                                }
                            )
                        }
                    }
                ],
            },
        )

    cfg_strata = GatewayConfig(
        router_base_url="http://127.0.0.1:21080/v1",
        decisions=DecisionsConfig(
            enabled=True,
            judges={
                "review-judge": DecisionJudgeConfig(
                    runner="direct_llm",
                    model="chat",
                    prompt_file=PROMPTS_ROOT / "judges" / "review-judge.md",
                    timeout_seconds=15.0,
                )
            },
        ),
    )
    async with httpx.AsyncClient(
        base_url="http://127.0.0.1:21080/v1",
        transport=httpx.MockTransport(_strata_handler),
    ) as client:
        engine_strata = DecisionEngine(
            cfg_strata,
            http_client=client,
            prompts_dir=PROMPTS_ROOT,
        )
        res_strata = await engine_strata.evaluate_applicability(
            {"id": "WK-2", "title": "Strata check", "description": "Desc", "risk_level": "low"},
            precheck={"commits_since_base": 1},
        )
    assert res_strata.status == "obsolete"
    assert res_strata.confidence == "high"
    assert len(captured_bodies) == 1
    assert captured_bodies[0]["response_format"]["type"] == "json_schema"
    assert captured_bodies[0]["response_format"]["json_schema"]["strict"] is True


# Deliverable 3: Verify-Before-Merge Pipeline & Real Merge Callback (Seam 3)


def test_board_dedup_triage_dag_runs_verify_all_first() -> None:
    dag_path = REPO_ROOT / "config" / "workflows" / "dags" / "board-dedup-triage.yaml"
    doc = yaml.safe_load(dag_path.read_text(encoding="utf-8"))
    steps = doc["steps"]
    assert len(steps) >= 3
    assert steps[0]["name"] == "verify_applicable_cards"
    assert "verify-all" in steps[0]["run"]
    assert "mypai board" in steps[0]["run"]
    assert steps[1]["name"] == "triage_duplicate_ideas"
    assert "verify_applicable_cards" in (steps[1].get("depends") or [])
    assert "dedup-ideas" in steps[1]["run"]


@pytest.mark.asyncio
async def test_board_dedup_ask_callback_approve_swap_dismiss_and_event_bus(
    tmp_path: Path,
) -> None:
    channel = _FakeChannel()
    board, db, bus, _cfg = _make_board(tmp_path, channel=channel)

    # 1. Approve Merge executes merge_cards(source_id, target_id) atomically
    c_tgt = await board.create_card(
        BoardCardCreateRequest(
            title="Target Card",
            description="Keep this one",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    c_src = await board.create_card(
        BoardCardCreateRequest(
            title="Source Card",
            description="Merge into target",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    ask_approve = {
        "id": "AK-0194f000-0000-7000-8000-00000000aa01",
        "source": "board:dedup",
        "status": "answered",
        "selected_options": ["Approve Merge"],
        "answer": "Approve Merge",
        "resolved_by": "messenger:poll_vote",
        "metadata": {
            "source_id": c_src["id"],
            "target_id": c_tgt["id"],
        },
    }
    db.asks[ask_approve["id"]] = ask_approve
    bus.publish("asks", {"request_id": ask_approve["id"], "status": "answered"})
    await asyncio.sleep(0.05)

    assert await db.get_board_card(c_src["id"]) is None
    surviving = await db.get_board_card(c_tgt["id"])
    assert surviving is not None
    assert "Source Card" in surviving["description"]
    assert c_src["id"] in surviving["merged_from_ids"]
    assert any("Merged" in m for m in channel.messages)

    # 2. Swap & Merge reverses direction cleanly (target -> source so source survives!)
    c_a = await board.create_card(
        BoardCardCreateRequest(
            title="Card A",
            description="Originally proposed as target",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    c_b = await board.create_card(
        BoardCardCreateRequest(
            title="Card B",
            description="Originally proposed as source",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    res_swap = await board.handle_dedup_ask_resolved(
        {
            "id": "AK-0194f000-0000-7000-8000-00000000aa02",
            "source": "board:dedup",
            "status": "answered",
            "selected_options": ["Swap & Merge"],
            "metadata": {"source_id": c_b["id"], "target_id": c_a["id"]},
        }
    )
    assert res_swap is not None
    assert res_swap["action"] == "merged"
    assert res_swap["swapped"] is True
    assert res_swap["target_id"] == c_b["id"]
    assert await db.get_board_card(c_a["id"]) is None
    assert await db.get_board_card(c_b["id"]) is not None

    # 3. Dismiss keeps both cards intact
    c_k1 = await board.create_card(
        BoardCardCreateRequest(
            title="Keep 1",
            description="Distinct A",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    c_k2 = await board.create_card(
        BoardCardCreateRequest(
            title="Keep 2",
            description="Distinct B",
            privacy_scope="non_private",
            status="ideas",
        )
    )
    res_dis = await board.handle_dedup_ask_resolved(
        {
            "id": "AK-0194f000-0000-7000-8000-00000000aa03",
            "source": "board:dedup",
            "status": "answered",
            "selected_options": ["Dismiss / Keep Both"],
            "metadata": {"source_id": c_k2["id"], "target_id": c_k1["id"]},
        }
    )
    assert res_dis is not None
    assert res_dis["action"] == "dismissed"
    assert await db.get_board_card(c_k1["id"]) is not None
    assert await db.get_board_card(c_k2["id"]) is not None


def test_dedup_ideas_emits_structured_rationale_and_swap_option(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(PROMPTS_ROOT))
    cards = [
        {
            "id": "WK-0194f000-0000-7000-8000-000000001001",
            "title": "Idea Target",
            "description": "Detailed target description",
            "status": "ideas",
            "privacy_scope": "non_private",
            "priority": 150,
            "active_dagu_run_id": None,
        },
        {
            "id": "WK-0194f000-0000-7000-8000-000000001002",
            "title": "Idea Source",
            "description": "Shorter duplicate description",
            "status": "ideas",
            "privacy_scope": "non_private",
            "priority": 100,
            "active_dagu_run_id": None,
        },
    ]
    posted_asks: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/v1/board/cards":
            return httpx.Response(200, json={"cards": cards})
        if request.method == "POST" and request.url.path.endswith("/embeddings"):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": 0, "embedding": [1.0, 0.0]},
                        {"index": 1, "embedding": [0.99, 0.1]},
                    ]
                },
            )
        if request.method == "POST" and request.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "is_duplicate": True,
                                        "confidence": "high",
                                        "recommended_target_id": cards[0]["id"],
                                        "reason": "Same goal; Target has fuller scope.",
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        if request.method == "POST" and request.url.path == "/v1/asks":
            posted_asks.append(json.loads(request.content))
            return httpx.Response(202, json={"id": "AK-dedup-1"})
        return httpx.Response(404)

    env = {
        "MYPAI_GATEWAY_TOKEN": "gw-tok",
        "PRINCIPAL_GATEWAY_URL": "http://gateway.test",
        "LOCAL_ROUTER_BASE_URL": "http://router.test/v1",
        "MYPAI_PROMPTS_DIR": str(PROMPTS_ROOT),
    }
    with httpx.Client(transport=httpx.MockTransport(_handler)) as http_client:
        rc = board_stage.main(["dedup-ideas", "--json"], env=env, client=http_client)
    assert rc == 0
    assert len(posted_asks) == 1
    ask = posted_asks[0]
    assert ask["options"] == ["Approve Merge", "Swap & Merge", "Dismiss / Keep Both"]
    rationale = ask["metadata"]["merge_rationale"]
    assert rationale["swappable"] is True
    assert rationale["target"]["id"] == cards[0]["id"]
    assert rationale["source"]["id"] == cards[1]["id"]
    assert rationale["target"]["title"] == "Idea Target"
    assert rationale["source"]["title"] == "Idea Source"


# Deliverable 4: Rewind from review / approved_to_ship -> planning + HTTP routes


@pytest.mark.asyncio
async def test_rewind_from_approved_to_ship_fresh_vs_extend_cancels_ship_serial(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    workflows = _FakeWorkflows()
    board, db, _bus, cfg = _make_board(tmp_path, workflows=workflows)

    # 1. Rewind approved_to_ship with mode="extend" preserves branch/worktree & cancels ship-serial
    c_ext = await board.create_card(
        BoardCardCreateRequest(
            title="Ship-ready extend",
            description="Extend on existing branch",
            privacy_scope="non_private",
            status="backlog",
            repo_path=str(repo),
        )
    )
    eid = c_ext["id"]
    br_ext = f"mypai/board/{short_handle(eid)}"
    wr_ext = cfg.board.cloud_work_root / eid
    wt_ext = _create_card_worktree(repo, wr_ext, br_ext)
    build_sha = _git(wt_ext, "rev-parse", "HEAD")
    await db.update_board_card(
        eid,
        {
            "status": "approved_to_ship",
            "approval_id": "AP-ship-ext",
            "active_dagu_dag": "ship-serial",
            "active_dagu_run_id": "run-ship-ext",
            "worktree_path": str(wt_ext),
            "branch_name": br_ext,
            "base_commit_sha": base_sha,
            "build_commit_sha": build_sha,
        },
    )

    ext_after = await board.replan_card(
        eid,
        BoardReplanRequest(mode="extend", note="Also add CLI flag on top of current diff"),
    )
    assert ext_after["status"] == "backlog"
    assert ext_after["approval_id"] is None
    assert ext_after["active_dagu_run_id"] is None
    assert ext_after["worktree_path"] == str(wt_ext)
    assert ext_after["branch_name"] == br_ext
    assert ext_after["build_commit_sha"] == build_sha
    assert wt_ext.exists()
    assert _branch_exists(repo, br_ext)
    assert ("ship-serial", "run-ship-ext") in workflows.stopped
    assert ext_after["revisions_json"][-1]["kind"] == "extend"
    assert "CLI flag" in ext_after["revisions_json"][-1]["feedback"]

    # 2. Rewind approved_to_ship via request_changes(kind="replan", mode="fresh") cleans up & cancels ship-serial
    c_fr = await board.create_card(
        BoardCardCreateRequest(
            title="Ship-ready fresh",
            description="Restart fresh from main",
            privacy_scope="non_private",
            status="backlog",
            repo_path=str(repo),
        )
    )
    fid = c_fr["id"]
    br_fr = f"board/{short_handle(fid)}"
    wr_fr = cfg.board.cloud_work_root / fid
    wt_fr = _create_card_worktree(repo, wr_fr, br_fr)
    await db.update_board_card(
        fid,
        {
            "status": "approved_to_ship",
            "approval_id": "AP-ship-fr",
            "active_dagu_dag": "ship-serial",
            "active_dagu_run_id": "run-ship-fr",
            "worktree_path": str(wt_fr),
            "branch_name": br_fr,
            "base_commit_sha": base_sha,
            "build_commit_sha": _git(wt_fr, "rev-parse", "HEAD"),
        },
    )

    fr_after = await board.request_changes(
        fid,
        BoardRequestChangesRequest(
            kind="replan",
            mode="fresh",
            feedback="Re-approach from scratch on main",
        ),
    )
    assert fr_after["status"] == "backlog"
    assert fr_after["approval_id"] is None
    assert fr_after["worktree_path"] is None
    assert fr_after["branch_name"] is None
    assert not wt_fr.exists()
    assert not wr_fr.exists()
    assert not _branch_exists(repo, br_fr)
    assert ("ship-serial", "run-ship-fr") in workflows.stopped


def test_board_http_routes_verify_applicable_verify_all_replan_and_merge_swap(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    base_sha = _init_git_repo(repo)
    stub_engine = _StubApplicabilityEngine(
        ApplicabilityVerdictResult(
            status="valid",
            confidence="high",
            still_valid_summary="",
            evidence_refs=["src/feature.py:L1"],
        )
    )
    board, db, bus, cfg = _make_board(tmp_path, decision_engine=stub_engine)
    pres = PrincipalPresenceState(cfg.presence)
    ui_auth = UiAuthManager(db=None, ui_password=cfg.ui_password)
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
    from mypai.gateway.role_auth import RoleBearerAuthMiddleware, RoleTokenRegistry

    registry = RoleTokenRegistry()
    registry.seed_token("admin", "secret-board-tok")
    app = Starlette(
        routes=[*build_board_routes(ctx), *build_ui_routes(ctx)],
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    client = TestClient(app, headers={"Authorization": "Bearer secret-board-tok"})

    # Create two cards
    r1 = client.post(
        "/v1/board/cards",
        json={
            "title": "Card One",
            "description": "Touches `src/feature.py`",
            "privacy_scope": "non_private",
            "status": "ideas",
            "repo_path": str(repo),
        },
    )
    assert r1.status_code == 201
    c1_id = r1.json()["card"]["id"]
    db.cards[c1_id]["plan_base_commit_sha"] = base_sha

    r2 = client.post(
        "/v1/board/cards",
        json={
            "title": "Card Two",
            "description": "Second idea",
            "privacy_scope": "non_private",
            "status": "ideas",
            "repo_path": str(repo),
        },
    )
    assert r2.status_code == 201
    c2_id = r2.json()["card"]["id"]

    # POST /v1/board/cards/{id}/verify-applicable
    rv1 = client.post(f"/v1/board/cards/{c1_id}/verify-applicable", json={})
    assert rv1.status_code == 200
    assert rv1.json()["outcome"] == "skipped_precheck_unchanged"

    # POST /v1/board/verify-all
    rv_all = client.post("/v1/board/verify-all", json={"statuses": ["ideas", "backlog"]})
    assert rv_all.status_code == 200
    assert rv_all.json()["checked"] == 2

    # POST /ui/board/verify-all and /ui/board/cards/{id}/verify-applicable require UI auth (401 without cookie)
    assert client.post("/ui/board/verify-all", json={}).status_code == 401
    assert client.post(f"/ui/board/cards/{c1_id}/verify-applicable", json={}).status_code == 401

    # POST /v1/board/cards/{id}/replan accepts approved_to_ship + mode/note
    db.cards[c1_id]["status"] = "approved_to_ship"
    r_rep = client.post(
        f"/v1/board/cards/{c1_id}/replan",
        json={"mode": "extend", "note": "Keep branch and plan extra tests"},
    )
    assert r_rep.status_code == 200
    assert r_rep.json()["mode"] == "extend"
    assert r_rep.json()["card"]["status"] == "backlog"

    # POST /v1/board/cards/{id}/merge with swap=True swaps target <-> source cleanly
    db.cards[c1_id]["status"] = "ideas"
    r_m = client.post(
        f"/v1/board/cards/{c1_id}/merge",
        json={"source_id": c2_id, "swap": True},
    )
    assert r_m.status_code == 200
    assert r_m.json()["swapped"] is True
    assert r_m.json()["card"]["id"] == c2_id

    # P1-2: POST /ui/board/cards/{id}/merge with swap=True honors swap identically (keeps swapped target)
    r3 = client.post(
        "/v1/board/cards",
        json={
            "title": "Card Three (UI Swap)",
            "description": "Will be kept when swapped",
            "privacy_scope": "non_private",
            "status": "ideas",
            "repo_path": str(repo),
        },
    )
    assert r3.status_code == 201
    c3_id = r3.json()["card"]["id"]
    raw_cookie, sess = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(ui_auth.cookie_name, raw_cookie)
    r_ui_m = client.post(
        f"/ui/board/cards/{c2_id}/merge",
        json={"source_id": c3_id, "swap": True},
        headers={"X-CSRF-Token": sess.csrf_token, "Origin": "http://testserver"},
    )
    assert r_ui_m.status_code == 200
    assert r_ui_m.json()["swapped"] is True
    assert r_ui_m.json()["card"]["id"] == c3_id
    assert r_ui_m.json()["merged_source_id"] == c2_id
    assert c3_id in db.cards and c2_id not in db.cards
    assert r_m.json()["merged_source_id"] == c1_id
