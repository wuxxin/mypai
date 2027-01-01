"""Comprehensive unit tests for Phase 17 unified DecisionEngine & delivery/cooldown contracts."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.config import (
    DecisionJudgeConfig,
    DecisionPolicyRule,
    DecisionsConfig,
    GatewayConfig,
    PresenceConfig,
    load_gateway_file,
)
from mypai.gateway.decisions import (
    DecisionEngine,
    DecisionRequest,
    derive_presence_state,
    parse_decision_verdict,
)
from mypai.gateway.delivery import format_resolved_via
from mypai.gateway.presence import PrincipalPresenceState
from mypai.http_clients import RESOLVED_MODEL_HEADER

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


class _StubAuditDb:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def insert_decision_audit(self, **kwargs: Any) -> str:
        self.rows.append(dict(kwargs))
        return str(kwargs["audit_id"])


def _gateway_config_from_repo() -> GatewayConfig:
    cfg = GatewayConfig()
    cfg.apply_file_config(load_gateway_file(REPO_ROOT / "config" / "gateway.yml"))
    return cfg


def _make_mock_router_client(
    handler: Any,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="http://127.0.0.1:21080/v1/",
        transport=httpx.MockTransport(handler),
    )


@pytest.mark.asyncio
async def test_high_risk_hard_python_safety_floor_overrides_misconfigured_yaml() -> None:
    """Even if YAML misconfigures mode=delegate for risk=high, Python floor blocks auto-resolve."""
    cfg = GatewayConfig()
    cfg.decisions = DecisionsConfig(
        enabled=True,
        judges={
            "review-judge": DecisionJudgeConfig(
                runner="direct_llm",
                model="chat",
                prompt_file=PROMPTS_ROOT / "judges" / "review-judge.md",
            )
        },
        policies=[
            DecisionPolicyRule(
                kind="*",
                risk_levels=["high"],
                mode="delegate",
                judge="review-judge",
                require_high_confidence=True,
            )
        ],
    )

    def _approve_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "approve",
                                    "confidence": "high",
                                    "reason": "Looks good",
                                    "cited_rule": None,
                                    "answer": None,
                                    "inputs": None,
                                    "checks": ["ok"],
                                }
                            )
                        }
                    }
                ]
            },
            headers={RESOLVED_MODEL_HEADER: "qwen3.8-flash-next"},
        )

    audit_db = _StubAuditDb()
    async with _make_mock_router_client(_approve_handler) as client:
        engine = DecisionEngine(
            cfg,
            db=cast(Any, audit_db),
            http_client=client,
            prompts_dir=PROMPTS_ROOT,
        )
        req = DecisionRequest(
            kind="approval",
            source="session:lifeos-ops",
            origin_type="session",
            risk_level="high",
            title="Upgrade host system",
            summary="Run sandbox-ctl install",
            target_entity_id="AP-test-high",
        )
        mode, _rule = engine.match_policy(req)
        assert mode == "advisory"

        evaluation = await engine.evaluate(req)
        assert evaluation.policy_mode == "advisory"
        assert evaluation.auto_resolved is False
        assert evaluation.verdict is not None
        assert evaluation.verdict.decision == "approve"
        assert evaluation.audit_id is not None
        assert len(audit_db.rows) == 1
        assert audit_db.rows[0]["auto_resolved"] is False
        assert audit_db.rows[0]["policy_mode"] == "advisory"
        assert audit_db.rows[0]["target_entity_id"] == "AP-test-high"


@pytest.mark.asyncio
async def test_direct_llm_review_judge_packs_lifeos_context_and_strips_fences(
    tmp_path: Path,
) -> None:
    """review-judge loads prompt SSOT, packs bounded symlink-safe LifeOS prefs/goals, parses fenced JSON."""
    lifeos_dir = tmp_path / "lifeos"
    (lifeos_dir / "USER" / "CONFIG").mkdir(parents=True)
    (lifeos_dir / "USER" / "CONFIG" / "PREFERENCES.md").write_text(
        "Prefer minimal surgical diffs.", encoding="utf-8"
    )
    # Symlinked GOALS.md must be ignored by symlink-safe reader
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP_SECRET_LEAK", encoding="utf-8")
    (lifeos_dir / "USER" / "GOALS.md").symlink_to(secret)

    seen_bodies: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(request.content))
        fenced = '```json\n{"decision":"approve","confidence":"high","reason":"Clean plan","checks":["scope_ok"]}\n```'
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": fenced}}]},
            headers={RESOLVED_MODEL_HEADER: "qwen3.8-flash-next"},
        )

    cfg = _gateway_config_from_repo()
    audit_db = _StubAuditDb()
    async with _make_mock_router_client(_handler) as client:
        engine = DecisionEngine(
            cfg,
            db=cast(Any, audit_db),
            http_client=client,
            lifeos_cwd=lifeos_dir,
            prompts_dir=PROMPTS_ROOT,
        )
        req = DecisionRequest(
            kind="approval",
            source="board:plan",
            origin_type="board",
            step_name="plan_review",
            risk_level="low",
            title="Refactor widget",
            summary="Small low-risk plan",
            context_artifacts={"plan": {"steps": ["edit", "test"]}},
            target_entity_id="WK-plan-1",
        )
        ev = await engine.evaluate(req)

    assert ev.policy_mode == "delegate"
    assert ev.judge_name == "review-judge"
    assert ev.auto_resolved is True
    assert ev.verdict is not None
    assert ev.verdict.decision == "approve"
    assert ev.verdict.model == "qwen3.8-flash-next"
    assert ev.verdict.checks == ["scope_ok"]
    assert seen_bodies[0]["model"] == "chat"
    user_msg = seen_bodies[0]["messages"][1]["content"]
    assert "Prefer minimal surgical diffs." in user_msg
    assert "TOP_SECRET_LEAK" not in user_msg

    validity = engine.to_validity_dict(ev)
    assert validity["verdict"] == "approve"
    assert validity["confidence"] == "high"
    assert validity["shadow_mode"] is False
    assert validity["auto_approved"] is True
    assert len(audit_db.rows) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure_mode",
    [
        "timeout",
        "http_500",
        "bad_json",
        "non_object_json",
        "empty",
        "low_confidence",
        "medium_confidence",
    ],
)
async def test_direct_llm_fail_closed_on_errors_and_sub_high_confidence(
    failure_mode: str,
) -> None:
    cfg = _gateway_config_from_repo()
    cfg.decisions.judges["review-judge"].timeout_seconds = 1.0

    def _handler(_req: httpx.Request) -> httpx.Response:
        if failure_mode == "timeout":
            raise httpx.ReadTimeout("timed out")
        if failure_mode == "http_500":
            return httpx.Response(500, text="router down")
        if failure_mode == "bad_json":
            return httpx.Response(200, json={"choices": [{"message": {"content": "not json"}}]})
        if failure_mode == "non_object_json":
            return httpx.Response(200, json={"choices": [{"message": {"content": "[1, 2]"}}]})
        if failure_mode == "empty":
            return httpx.Response(200, json={"choices": [{"message": {"content": ""}}]})
        conf = "low" if failure_mode == "low_confidence" else "medium"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "approve",
                                    "confidence": conf,
                                    "reason": "Uncertain",
                                    "checks": ["maybe"],
                                }
                            )
                        }
                    }
                ]
            },
        )

    async with _make_mock_router_client(_handler) as client:
        engine = DecisionEngine(cfg, http_client=client, prompts_dir=PROMPTS_ROOT)
        req = DecisionRequest(
            kind="approval",
            source="board:plan",
            origin_type="board",
            step_name="plan_review",
            risk_level="low",
            title="Plan",
        )
        ev = await engine.evaluate(req)

    assert ev.policy_mode == "delegate"
    assert ev.auto_resolved is False
    assert ev.verdict is not None
    assert ev.verdict.decision == "escalate_human"
    vdict = engine.to_validity_dict(ev)
    assert vdict["verdict"] == "needs_principal"
    assert vdict["auto_approved"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("risk_level", "test_status", "goal_status", "decision", "confidence", "expected_auto"),
    [
        ("low", "pass", "pass", "approve", "high", True),
        ("low", "none", "pass", "approve", "high", True),
        ("normal", "pass", "pass", "approve", "high", False),  # advisory mode on normal
        ("high", "pass", "pass", "approve", "high", False),  # hard safety floor
        ("low", "fail", "pass", "approve", "high", False),  # test_status != pass/none
        ("low", "pass", "fail", "approve", "high", False),  # goal_status != pass
        ("low", "pass", "pass", "approve", "medium", False),  # confidence != high
        ("low", "pass", "pass", "revise", "high", True),  # revise auto-routes push_back on low
        ("low", "pass", "pass", "escalate_human", "high", False),
    ],
)
async def test_ship_review_six_condition_invariant(
    risk_level: str,
    test_status: str,
    goal_status: str,
    decision: str,
    confidence: str,
    expected_auto: bool,
) -> None:
    cfg = _gateway_config_from_repo()

    def _handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": decision,
                                    "confidence": confidence,
                                    "reason": "Evaluated ship review",
                                    "checks": ["checked"],
                                }
                            )
                        }
                    }
                ]
            },
        )

    async with _make_mock_router_client(_handler) as client:
        engine = DecisionEngine(cfg, http_client=client, prompts_dir=PROMPTS_ROOT)
        req = DecisionRequest(
            kind="approval",
            source="board:verify",
            origin_type="board",
            step_name="ship_review",
            risk_level=cast(Any, risk_level),
            deterministic_checks={"test_status": test_status, "goal_status": goal_status},
        )
        ev = await engine.evaluate(req)

    assert ev.auto_resolved is expected_auto
    if decision == "approve" and not expected_auto and risk_level == "low":
        assert ev.verdict is not None
        assert ev.verdict.decision == "escalate_human"


@pytest.mark.asyncio
async def test_tool_agent_policy_judge_approvals_and_ask_cited_rule_guard() -> None:
    cfg = _gateway_config_from_repo()
    captured_cmds: list[list[str]] = []
    next_stdout: list[str] = []

    async def _fake_runner(cmd: list[str], _sla: float) -> str:
        captured_cmds.append(list(cmd))
        return next_stdout.pop(0)

    audit_db = _StubAuditDb()
    engine = DecisionEngine(
        cfg,
        db=cast(Any, audit_db),
        tool_runner=_fake_runner,
        prompts_dir=PROMPTS_ROOT,
    )

    # 1. Approval from session:lifeos-ops -> delegates to read-only policy-judge
    next_stdout.append(
        json.dumps(
            {
                "decision": "approve",
                "confidence": "high",
                "reason": "Bounded local LifeOS note update",
                "cited_rule": "USER/CONFIG/PREFERENCES.md#notes",
                "answer": None,
                "inputs": None,
                "checks": ["read_only_ok"],
            }
        )
    )
    ev_ap = await engine.evaluate(
        DecisionRequest(
            kind="approval",
            source="session:lifeos-ops",
            origin_type="session",
            risk_level="normal",
            title="Append daily note",
            summary="Append task summary to today's note",
        )
    )
    assert ev_ap.policy_mode == "delegate"
    assert ev_ap.judge_name == "policy-judge"
    assert ev_ap.auto_resolved is True
    assert ev_ap.verdict is not None and ev_ap.verdict.decision == "approve"
    assert "--tools" in captured_cmds[0]
    tools_idx = captured_cmds[0].index("--tools")
    assert captured_cmds[0][tools_idx + 1] == "read,grep,glob"
    assert "--append-prompt-file" in captured_cmds[0]
    assert "--output-schema" in captured_cmds[0]

    # 2. Ask approved WITHOUT cited_rule -> MUST fail closed to escalate_human
    next_stdout.append(
        json.dumps(
            {
                "decision": "approve",
                "confidence": "high",
                "reason": "I think option A is nicer",
                "cited_rule": None,
                "answer": "Option A",
            }
        )
    )
    ev_ask_missing_rule = await engine.evaluate(
        DecisionRequest(
            kind="ask",
            source="session:lifeos-ops",
            origin_type="session",
            risk_level="normal",
            title="Pick format?",
            summary="Which output format?",
            options=["Option A", "Option B"],
        )
    )
    assert ev_ask_missing_rule.auto_resolved is False
    assert ev_ask_missing_rule.verdict is not None
    assert ev_ask_missing_rule.verdict.decision == "escalate_human"
    assert "missing_cited_rule_or_answer" in ev_ask_missing_rule.verdict.checks

    # 3. Ask approved WITH cited_rule + answer + high confidence -> auto_resolved=True
    next_stdout.append(
        json.dumps(
            {
                "decision": "approve",
                "confidence": "high",
                "reason": "Explicitly defined in preferences",
                "cited_rule": "USER/CONFIG/PREFERENCES.md#format",
                "answer": "Option A",
            }
        )
    )
    ev_ask_ok = await engine.evaluate(
        DecisionRequest(
            kind="ask",
            source="session:lifeos-ops",
            origin_type="session",
            risk_level="normal",
            title="Pick format?",
            summary="Which output format?",
            options=["Option A", "Option B"],
        )
    )
    assert ev_ask_ok.auto_resolved is True
    assert ev_ask_ok.verdict is not None
    assert ev_ask_ok.verdict.decision == "approve"
    assert ev_ask_ok.verdict.cited_rule == "USER/CONFIG/PREFERENCES.md#format"
    assert ev_ask_ok.verdict.answer == "Option A"

    # 4. tool_agent timeout -> fail closed (deterministic TimeoutError, asserting SLA passed)
    seen_sla: list[float] = []

    async def _slow_runner(_cmd: list[str], sla: float) -> str:
        seen_sla.append(sla)
        raise TimeoutError(f"simulated tool_agent timeout after {sla}s")

    cfg.decisions.judges["policy-judge"].timeout_seconds = 1.0
    slow_engine = DecisionEngine(cfg, tool_runner=_slow_runner, prompts_dir=PROMPTS_ROOT)
    ev_timeout = await slow_engine.evaluate(
        DecisionRequest(
            kind="approval",
            source="session:lifeos-ops",
            origin_type="session",
            risk_level="low",
            title="Slow check",
        )
    )
    assert seen_sla == [1.0]
    assert ev_timeout.auto_resolved is False
    assert ev_timeout.verdict is not None
    assert ev_timeout.verdict.decision == "escalate_human"
    assert "timed out" in ev_timeout.verdict.reason.lower()
    assert len(audit_db.rows) == 3


@pytest.mark.asyncio
async def test_terminal_escalate_presence_matching_and_human_only_audit() -> None:
    cfg = _gateway_config_from_repo()
    audit_db = _StubAuditDb()

    async def _approve_tool(_cmd: list[str], _sla: float) -> str:
        return json.dumps(
            {
                "decision": "approve",
                "confidence": "high",
                "reason": "Safe read-only command while AFK",
                "cited_rule": "USER/CONFIG/PREFERENCES.md#safe-commands",
                "answer": "Proceed with read-only pytest run",
            }
        )

    engine = DecisionEngine(
        cfg,
        db=cast(Any, audit_db),
        tool_runner=_approve_tool,
        prompts_dir=PROMPTS_ROOT,
    )

    # 1. Active at keyboard -> falls through when_presence=[afk, dnd] to human_only
    ev_active = await engine.evaluate(
        DecisionRequest(
            kind="approval",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="normal",
            presence_state="active",
            title="Run pytest",
        )
    )
    assert ev_active.policy_mode == "human_only"
    assert ev_active.verdict is None
    assert ev_active.auto_resolved is False
    assert ev_active.audit_id is not None
    assert audit_db.rows[-1]["policy_mode"] == "human_only"
    assert audit_db.rows[-1]["decision"] == "escalate_human"

    # 2. Unknown / None / stale presence -> MUST fail closed to human_only
    for req_fail_closed in (
        DecisionRequest(
            kind="approval",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="normal",
            presence_state="unknown",
            title="Run pytest",
        ),
        DecisionRequest(
            kind="approval",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="normal",
            presence_state=None,
            title="Run pytest",
        ),
        DecisionRequest(
            kind="approval",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="normal",
            presence_state="afk",
            presence_stale=True,
            title="Run pytest",
        ),
        DecisionRequest(
            kind="approval",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="normal",
            presence_state="mobile",
            title="Run pytest",
        ),
    ):
        ev_fc = await engine.evaluate(req_fail_closed)
        assert ev_fc.policy_mode == "human_only"
        assert ev_fc.auto_resolved is False

    # 3. AFK & DND match when_presence=[afk, dnd] -> delegate to policy-judge
    for presence_val in ("afk", "dnd"):
        ev_ok = await engine.evaluate(
            DecisionRequest(
                kind="approval",
                source="1234/omp",
                origin_type="terminal_escalate",
                risk_level="normal",
                presence_state=cast(Any, presence_val),
                title="Run pytest",
            )
        )
        assert ev_ok.policy_mode == "delegate"
        assert ev_ok.judge_name == "policy-judge"
        assert ev_ok.auto_resolved is True
        assert ev_ok.verdict is not None and ev_ok.verdict.decision == "approve"

    # 4. Ask while AFK delegates with require_cited_rule_for_ask=True
    ev_ask_afk = await engine.evaluate(
        DecisionRequest(
            kind="ask",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="low",
            presence_state="afk",
            title="Which runner?",
        )
    )
    assert ev_ask_afk.policy_mode == "delegate"
    assert ev_ask_afk.auto_resolved is True

    # 5. High risk while AFK/DND -> ALWAYS human_only (hard floor unaffected by when_presence)
    ev_high_afk = await engine.evaluate(
        DecisionRequest(
            kind="approval",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="high",
            presence_state="afk",
            title="Delete database",
        )
    )
    assert ev_high_afk.policy_mode == "human_only"
    assert ev_high_afk.auto_resolved is False

    # 6. workflow_human_gate (low/normal) -> advisory mode with policy-judge (never auto-resolves)
    ev_hitl = await engine.evaluate(
        DecisionRequest(
            kind="workflow_human_gate",
            source="workflow:hitl-smoke",
            origin_type="workflow",
            dag_name="hitl-smoke",
            risk_level="normal",
            presence_state="active",
            title="Confirm release step",
        )
    )
    assert ev_hitl.policy_mode == "advisory"
    assert ev_hitl.judge_name == "policy-judge"
    assert ev_hitl.auto_resolved is False
    assert ev_hitl.verdict is not None and ev_hitl.verdict.decision == "approve"

    # 7. Legacy DecisionPolicyRule.presence field is removed
    assert not hasattr(DecisionPolicyRule(), "presence")


def test_derive_presence_state_and_parse_verdict_and_format_via() -> None:
    # Disconnected desktop bridge with no explicit DND/mobile -> fail-closed 'unknown'
    pres = PrincipalPresenceState(PresenceConfig())
    assert derive_presence_state(pres) == "unknown"
    assert derive_presence_state(None) == "unknown"
    assert derive_presence_state({"stale": True, "desktop_available": False}) == "unknown"

    # Connected & active -> 'active'
    pres.update_desktop_state(active=True, idle_ms=0, locked=False, dnd=False, connected=True)
    assert derive_presence_state(pres) == "active"
    assert derive_presence_state(pres.snapshot()) == "active"

    # Connected & locked/idle -> 'afk'
    pres.update_desktop_state(active=False, idle_ms=600_000, locked=True, dnd=False, connected=True)
    assert derive_presence_state(pres) == "afk"
    assert derive_presence_state(pres.snapshot()) == "afk"

    # Mobile routing mode -> 'mobile'
    pres.set_routing_mode("mobile")
    assert derive_presence_state(pres) == "mobile"

    # Manual DND -> 'dnd'
    pres.set_manual_dnd(True)
    assert derive_presence_state(pres) == "dnd"

    bad = parse_decision_verdict('{"decision":"unknown","confidence":"high","reason":"x"}')
    assert bad.decision == "escalate_human"
    assert bad.confidence == "low"

    assert format_resolved_via("decision:policy-judge") == "via policy-judge"
    assert format_resolved_via("controller:peer-controller") == "via peer-controller"
    assert format_resolved_via("ui:mypai") == "via UI"
    assert format_resolved_via("desktop") == "via Desktop"
    assert format_resolved_via("dagu:ui") == "via Dagu"


def test_read_lifeos_context_rejects_symlinked_intermediate_directories(tmp_path: Path) -> None:
    """P2-4 regression: _read_lifeos_context must reject symlinked parent/intermediate dirs."""
    from mypai.gateway.decisions import _read_lifeos_context

    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "PREFERENCES.md").write_text("SECRET_PREFS", encoding="utf-8")
    (outside / "GOALS.md").write_text("SECRET_GOALS", encoding="utf-8")

    # Case 1: USER/CONFIG is a symlink to outside (leaf PREFERENCES.md is a regular file)
    lifeos_a = tmp_path / "lifeos-a"
    (lifeos_a / "USER").mkdir(parents=True)
    (lifeos_a / "USER" / "CONFIG").symlink_to(outside)
    prefs_a, goals_a = _read_lifeos_context(lifeos_a)
    assert prefs_a == ""
    assert goals_a == ""

    # Case 2: USER itself is a symlink to outside
    lifeos_b = tmp_path / "lifeos-b"
    lifeos_b.mkdir()
    (lifeos_b / "USER").symlink_to(outside)
    prefs_b, goals_b = _read_lifeos_context(lifeos_b)
    assert prefs_b == ""
    assert goals_b == ""

    # Case 3: lifeos_cwd itself is a symlink
    real_lifeos = tmp_path / "real-lifeos"
    (real_lifeos / "USER" / "CONFIG").mkdir(parents=True)
    (real_lifeos / "USER" / "CONFIG" / "PREFERENCES.md").write_text("REAL_PREFS", encoding="utf-8")
    (real_lifeos / "USER" / "GOALS.md").write_text("REAL_GOALS", encoding="utf-8")
    link_lifeos = tmp_path / "link-lifeos"
    link_lifeos.symlink_to(real_lifeos)
    assert _read_lifeos_context(link_lifeos) == ("", "")

    # Control: real non-symlink tree reads cleanly
    assert _read_lifeos_context(real_lifeos) == ("REAL_PREFS", "REAL_GOALS")


@pytest.mark.asyncio
async def test_review_judge_max_tokens_schema_relax_retry_and_extra_keys() -> None:
    """Bug #1 regression: review-judge >=8192 (cap <=32768), no additionalProperties:False, relax retry."""
    from pydantic import ValidationError

    from mypai.gateway.decisions import POLICY_JUDGE_JSON_SCHEMA, REVIEW_JUDGE_JSON_SCHEMA

    cfg = _gateway_config_from_repo()
    assert cfg.decisions.judges["review-judge"].max_tokens == 8192
    assert "additionalProperties" not in REVIEW_JUDGE_JSON_SCHEMA
    assert POLICY_JUDGE_JSON_SCHEMA.get("additionalProperties") is False

    # Config cap allows up to 32768 and rejects > 32768
    ok_judge = DecisionJudgeConfig(
        runner="direct_llm",
        model="chat",
        max_tokens=32768,
        prompt_file=PROMPTS_ROOT / "judges" / "review-judge.md",
    )
    assert ok_judge.max_tokens == 32768
    with pytest.raises(ValidationError):
        DecisionJudgeConfig(
            runner="direct_llm",
            model="chat",
            max_tokens=32769,
            prompt_file=PROMPTS_ROOT / "judges" / "review-judge.md",
        )

    # 1. HTTP 502 structured_output_failed -> automatic schema-relax retry without response_format
    calls_502: list[dict[str, Any]] = []

    def _handler_502(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls_502.append(body)
        if len(calls_502) == 1:
            return httpx.Response(502, text='{"error":"structured_output_failed"}')
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "approve",
                                    "confidence": "high",
                                    "reason": "Clean diff after relaxed retry",
                                    "checks": ["diff_ok"],
                                    "checks_note": "extra benign field allowed",
                                }
                            )
                        },
                    }
                ]
            },
            headers={RESOLVED_MODEL_HEADER: "qwen3.8-flash-next"},
        )

    async with _make_mock_router_client(_handler_502) as client:
        engine = DecisionEngine(cfg, http_client=client, prompts_dir=PROMPTS_ROOT)
        ev_502 = await engine.evaluate(
            DecisionRequest(
                kind="approval",
                source="board:plan",
                origin_type="board",
                step_name="plan_review",
                risk_level="low",
                title="Plan retry test",
            )
        )

    assert len(calls_502) == 2
    assert calls_502[0]["max_tokens"] == 8192
    assert "response_format" in calls_502[0]
    assert "additionalProperties" not in calls_502[0]["response_format"]["json_schema"]["schema"]
    assert "response_format" not in calls_502[1]
    assert ev_502.auto_resolved is True
    assert ev_502.verdict is not None
    assert ev_502.verdict.decision == "approve"
    assert "schema_relax_retry" in ev_502.verdict.checks

    # 2. Empty content with finish_reason=length -> automatic schema-relax retry with bumped max_tokens & low reasoning
    calls_len: list[dict[str, Any]] = []

    def _handler_length(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        calls_len.append(body)
        if len(calls_len) == 1:
            return httpx.Response(
                200,
                json={"choices": [{"finish_reason": "length", "message": {"content": ""}}]},
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                {
                                    "decision": "revise",
                                    "confidence": "high",
                                    "reason": "Missing unit test coverage",
                                    "checks": ["tests_checked"],
                                }
                            )
                        },
                    }
                ]
            },
        )

    async with _make_mock_router_client(_handler_length) as client:
        engine = DecisionEngine(cfg, http_client=client, prompts_dir=PROMPTS_ROOT)
        ev_len = await engine.evaluate(
            DecisionRequest(
                kind="approval",
                source="board:plan",
                origin_type="board",
                step_name="plan_review",
                risk_level="low",
                title="Length retry test",
            )
        )

    assert len(calls_len) == 2
    assert calls_len[1]["max_tokens"] == 16384
    assert calls_len[1]["reasoning_effort"] == "low"
    assert "response_format" not in calls_len[1]
    assert ev_len.auto_resolved is True
    assert ev_len.verdict is not None
    assert ev_len.verdict.decision == "revise"
    assert "schema_relax_retry" in ev_len.verdict.checks


@pytest.mark.asyncio
async def test_policy_judge_strict_schema_and_dagu_hitl_afk_delegation() -> None:
    """Unlocked #1 + policy-judge strict validation: AFK/DND workflow_human_gate delegation & strict JSON checks."""
    cfg = _gateway_config_from_repo()

    # Strict parser rejects extra keys and non-string cited_rule/checks items, extracts single fenced block
    extracted = parse_decision_verdict(
        'Checked PREFERENCES.md.\n```json\n{"decision":"approve","confidence":"high","reason":"Safe","checks":["ok"]}\n```',
        strict_schema=True,
    )
    assert extracted.decision == "approve"
    assert extracted.confidence == "high"

    bad_extra = parse_decision_verdict(
        json.dumps(
            {
                "decision": "approve",
                "confidence": "high",
                "reason": "Safe",
                "unexpected_key": True,
            }
        ),
        strict_schema=True,
    )
    assert bad_extra.decision == "escalate_human"
    assert "strict_schema_extra_keys" in bad_extra.checks

    bad_type = parse_decision_verdict(
        json.dumps(
            {
                "decision": "approve",
                "confidence": "high",
                "reason": "Safe",
                "cited_rule": 42,
            }
        ),
        strict_schema=True,
    )
    assert bad_type.decision == "escalate_human"
    assert "strict_schema_type_error" in bad_type.checks

    # Unlocked #1: non-high-risk workflow_human_gate delegates while AFK/DND, never on high risk or active presence
    async def _approve_tool(_cmd: list[str], _sla: float) -> str:
        return json.dumps(
            {
                "decision": "approve",
                "confidence": "high",
                "reason": "Bounded workflow step approved while AFK",
                "cited_rule": "USER/CONFIG/PREFERENCES.md#workflows",
                "checks": ["policy_ok"],
            }
        )

    engine = DecisionEngine(cfg, tool_runner=_approve_tool, prompts_dir=PROMPTS_ROOT)

    for pres_val in ("afk", "dnd"):
        ev_afk = await engine.evaluate(
            DecisionRequest(
                kind="workflow_human_gate",
                source="workflow:hitl-smoke",
                origin_type="workflow",
                dag_name="hitl-smoke",
                risk_level="normal",
                presence_state=cast(Any, pres_val),
                title="Confirm routine workflow gate",
            )
        )
        assert ev_afk.policy_mode == "delegate"
        assert ev_afk.judge_name == "policy-judge"
        assert ev_afk.auto_resolved is True

    # High-risk workflow_human_gate while AFK -> NEVER delegates (hard floor -> human_only)
    ev_high = await engine.evaluate(
        DecisionRequest(
            kind="workflow_human_gate",
            source="workflow:deploy-prod",
            origin_type="workflow",
            dag_name="deploy-prod",
            risk_level="high",
            presence_state="afk",
            title="Production destructive migration",
        )
    )
    assert ev_high.policy_mode == "human_only"
    assert ev_high.auto_resolved is False

    # Stale AFK presence -> falls through to advisory (never auto-resolves)
    ev_stale = await engine.evaluate(
        DecisionRequest(
            kind="workflow_human_gate",
            source="workflow:hitl-smoke",
            origin_type="workflow",
            dag_name="hitl-smoke",
            risk_level="normal",
            presence_state="afk",
            presence_stale=True,
            title="Confirm step with stale presence",
        )
    )
    assert ev_stale.policy_mode == "advisory"
    assert ev_stale.auto_resolved is False


@pytest.mark.asyncio
async def test_plan_review_invariant_blocks_incomplete_plan_even_at_high_confidence(
    tmp_path: Path,
) -> None:
    from mypai.gateway.decisions import DecisionVerdict, _passes_plan_review_invariant

    req_incomplete = DecisionRequest(
        kind="approval",
        source="board:plan",
        origin_type="board",
        step_name="plan_review",
        risk_level="low",
        deterministic_checks={
            "plan_loaded": True,
            "has_goal": True,
            "has_acceptance_criteria": False,
            "criteria_complete": False,
        },
    )
    high_approve = DecisionVerdict(
        decision="approve",
        confidence="high",
        reason="Looks good semantically",
    )
    assert (
        _passes_plan_review_invariant(
            req=req_incomplete,
            policy_mode="delegate",
            verdict=high_approve,
        )
        is False
    )

    req_complete = req_incomplete.model_copy(
        update={
            "deterministic_checks": {
                "plan_loaded": True,
                "has_goal": True,
                "has_acceptance_criteria": True,
                "criteria_complete": True,
            }
        }
    )
    assert (
        _passes_plan_review_invariant(
            req=req_complete,
            policy_mode="delegate",
            verdict=high_approve,
        )
        is True
    )
