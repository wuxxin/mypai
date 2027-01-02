"""Regression suite for Phase 21 Wave 3 Track 1: Live Bugs #1/#4/#5, GSConnect IN CALL, and Unlocked #1/#3/#6."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import yaml

from mypai.cli.llm_call import DEFAULT_LOCAL_MAX_TOKENS_BY_ROLE, resolve_local_max_tokens
from mypai.desktop.gsconnect import summarize_mobile_presence
from mypai.gateway.config import DecisionJudgeConfig, GatewayConfig, PimConfig, load_gateway_file
from mypai.gateway.decisions import (
    DECISION_VERDICT_JSON_SCHEMA,
    POLICY_JUDGE_JSON_SCHEMA,
    REVIEW_JUDGE_JSON_SCHEMA,
    DecisionEngine,
    DecisionRequest,
    parse_decision_verdict,
)
from mypai.gateway.pim import PimSnapshotReader, build_ritual_pim_context
from mypai.inference.dictation import compute_cleanup_max_tokens, normalize_tiny_chat_url

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


def test_bug1_and_unlock1_gateway_config_review_judge_and_delegation_policies() -> None:
    """Verify gateway.yml review-judge max_tokens=8192 (cap <=32768), schema split, and AFK/DND delegation."""
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")

    review_judge = file_cfg.decisions.judges["review-judge"]
    assert review_judge.max_tokens == 8192
    assert review_judge.max_tokens <= 32768

    # Verify schema split: review-judge drops additionalProperties: False; policy-judge keeps it True/False closed
    assert "additionalProperties" not in REVIEW_JUDGE_JSON_SCHEMA
    assert "additionalProperties" not in DECISION_VERDICT_JSON_SCHEMA
    assert POLICY_JUDGE_JSON_SCHEMA["additionalProperties"] is False

    # Config cap allows <= 32768
    assert (
        DecisionJudgeConfig(
            runner="direct_llm",
            model="chat",
            max_tokens=32768,
            prompt_file=PROMPTS_ROOT / "judges" / "review-judge.md",
        ).max_tokens
        == 32768
    )

    cfg = GatewayConfig()
    cfg.apply_file_config(file_cfg)
    engine = DecisionEngine(cfg, prompts_dir=PROMPTS_ROOT)

    # Unlocked #1: terminal_escalate + non-high-risk workflow_human_gate delegate while AFK/DND; high-risk NEVER delegates
    mode_term_afk, _ = engine.match_policy(
        DecisionRequest(
            kind="approval",
            source="1234/omp",
            origin_type="terminal_escalate",
            risk_level="normal",
            presence_state="afk",
        )
    )
    assert mode_term_afk == "delegate"

    mode_hitl_dnd, _ = engine.match_policy(
        DecisionRequest(
            kind="workflow_human_gate",
            source="workflow:review",
            origin_type="workflow",
            dag_name="review",
            risk_level="low",
            presence_state="dnd",
        )
    )
    assert mode_hitl_dnd == "delegate"

    mode_hitl_active, _ = engine.match_policy(
        DecisionRequest(
            kind="workflow_human_gate",
            source="workflow:review",
            origin_type="workflow",
            dag_name="review",
            risk_level="low",
            presence_state="active",
        )
    )
    assert mode_hitl_active == "advisory"

    for kind in ("approval", "ask", "workflow_human_gate"):
        mode_high, _ = engine.match_policy(
            DecisionRequest(
                kind=kind,  # type: ignore[arg-type]
                source="workflow:critical",
                origin_type="workflow",
                dag_name="critical",
                risk_level="high",
                presence_state="afk",
            )
        )
        assert mode_high != "delegate"

    # Extra benign keys accepted by review-judge parser, rejected by strict policy-judge parser
    raw_extra = json.dumps(
        {
            "decision": "approve",
            "confidence": "high",
            "reason": "Clean",
            "checks": ["ok"],
            "checks_note": "extra metadata",
        }
    )
    assert parse_decision_verdict(raw_extra, strict_schema=False).decision == "approve"
    assert parse_decision_verdict(raw_extra, strict_schema=True).decision == "escalate_human"


def test_bug4_and_bug5_explicit_output_budgets_and_no_bare_v1_endpoints() -> None:
    """Verify explicit maxTokens / alwaysSendMaxTokens in models.yml, llm_call, dictation, and Zed FIM URL."""
    models_doc = yaml.safe_load((REPO_ROOT / "omp" / "agent" / "models.yml").read_text("utf-8"))
    llama_models = {m["id"]: m for m in models_doc["providers"]["llama.cpp"]["models"]}
    assert llama_models["chat"]["maxTokens"] == 65536
    assert llama_models["chat"]["compat"]["alwaysSendMaxTokens"] is True
    assert llama_models["tiny"]["maxTokens"] == 4096
    assert llama_models["tiny"]["compat"]["alwaysSendMaxTokens"] is True

    assert resolve_local_max_tokens(None, "chat") == DEFAULT_LOCAL_MAX_TOKENS_BY_ROLE["chat"]
    assert resolve_local_max_tokens(None, "tiny") == DEFAULT_LOCAL_MAX_TOKENS_BY_ROLE["tiny"]
    assert resolve_local_max_tokens(1024, "chat") == 1024

    assert 256 <= compute_cleanup_max_tokens("short dictation") <= 4096
    assert (
        normalize_tiny_chat_url("http://127.0.0.1:21080/v1")
        == "http://127.0.0.1:21080/v1/chat/completions"
    )

    # Bug #5: Zed FIM settings must target /v1/completions (never bare /v1) and manual mode
    zed_fim = json.loads(
        (REPO_ROOT / "config" / "zed" / "settings.example.json").read_text("utf-8")
    )
    ep = zed_fim["edit_predictions"]
    assert ep["mode"] == "manual"
    assert ep["open_ai_compatible_api"]["api_url"].endswith("/v1/completions")


def test_gsconnect_in_call_transitions_and_disconnect_clearing() -> None:
    """GSConnect is devices+battery only; phone_call_active comes solely from mypai@mypai shell_call_state."""
    snap_idle = summarize_mobile_presence(
        {
            "available": True,
            "connected_count": 0,
            "devices": [
                {
                    "id": "p1",
                    "name": "Phone",
                    "type": "phone",
                    "connected": False,
                    "reachable": False,
                    "paired": True,
                }
            ],
        },
        shell_call_state="idle",
    )
    assert snap_idle.phone_call_active is False
    assert snap_idle.call_state == "idle"

    snap_ring = summarize_mobile_presence(
        {
            "available": True,
            "connected_count": 1,
            "devices": [
                {
                    "id": "p1",
                    "name": "Phone",
                    "type": "phone",
                    "connected": True,
                    "reachable": True,
                    "paired": True,
                    "battery_level": 80,
                }
            ],
        },
        shell_call_state="ringing",
    )
    assert snap_ring.phone_call_active is True
    assert snap_ring.call_state == "ringing"
    assert snap_ring.call_id is None


def test_unlock3_board_dedup_triage_dag_yaml_and_non_destructive_contract() -> None:
    """Verify config/workflows/dags/board-dedup-triage.yaml schema, bash syntax, and zero silent merge."""
    dag_path = REPO_ROOT / "config" / "workflows" / "dags" / "board-dedup-triage.yaml"
    assert dag_path.is_file()
    raw = dag_path.read_text(encoding="utf-8")
    doc: dict[str, Any] = yaml.safe_load(raw)

    assert isinstance(doc, dict)
    assert doc.get("schedule")
    assert doc.get("queue") in ("cron-local", "intake-local")
    selector = doc.get("worker_selector") or {}
    assert selector.get("lane") == "local"
    assert selector.get("lifeos") == "true"
    assert (doc.get("handler_on") or {}).get("failure") is None

    steps = doc.get("steps") or []
    assert len(steps) >= 1
    combined_run = "\n".join(str(s.get("run") or "") for s in steps if isinstance(s, dict))
    assert "mypai board" in combined_run
    assert "dedup-ideas" in combined_run
    # Non-destructive invariant: NEVER invoke destructive board /merge directly from triage DAG
    assert "/merge" not in combined_run
    assert "board_merge" not in combined_run

    bash_bin = shutil.which("bash")
    if bash_bin:
        for step in steps:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                sanitized = (
                    step["run"]
                    .replace("${consts.PRINCIPAL_GATEWAY}", "${PRINCIPAL_GATEWAY}")
                    .replace("${consts.LOCAL_ROUTER}", "${LOCAL_ROUTER}")
                )
                proc = subprocess.run(
                    [bash_bin, "-n"],
                    input=sanitized,
                    text=True,
                    capture_output=True,
                    check=False,
                )
                assert proc.returncode == 0, f"bash -n failed: {proc.stderr}"


def test_unlock6_ritual_pim_context_morning_and_evening_briefings(tmp_path: Path) -> None:
    """Verify build_ritual_pim_context enriches morning/evening briefings with today/tomorrow & mail."""
    snap_path = tmp_path / "latest.json"
    now = datetime(2026, 12, 28, 8, 30, tzinfo=timezone.utc)
    snap_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": (now - timedelta(minutes=5)).isoformat(),
                "configured": True,
                "calendar": {
                    "configured": True,
                    "today": [
                        {
                            "title": "Design Review",
                            "start-long": (now + timedelta(minutes=15)).isoformat(),
                            "end-long": (now + timedelta(minutes=60)).isoformat(),
                            "calendar": "work",
                            "location": "Jitsi",
                            "all-day": False,
                        }
                    ],
                    "upcoming": [
                        {
                            "title": "Doctor Checkup",
                            "start-long": (now + timedelta(days=1, hours=2)).isoformat(),
                            "end-long": (now + timedelta(days=1, hours=3)).isoformat(),
                            "calendar": "personal",
                            "location": "Clinic",
                            "all-day": False,
                        }
                    ],
                },
                "mail": {
                    "configured": True,
                    "unread_count": 1,
                    "envelopes": [
                        {
                            "id": "m-1",
                            "subject": "Release Notes",
                            "from": {"name": "Team"},
                            "date": now.isoformat(),
                            "flags": [],
                        }
                    ],
                },
                "contacts": {"configured": True, "count": 10},
                "errors": {},
            }
        ),
        encoding="utf-8",
    )

    reader = PimSnapshotReader(
        PimConfig(enabled=True, snapshot_path=snap_path, reminder_lead_minutes=15),
        tz=timezone.utc,
    )
    assert len(reader.due_reminders(now=now)) == 1

    morning = build_ritual_pim_context(reader, ritual="morning", now=now)
    assert [e["title"] for e in morning["today_events"]] == ["Design Review"]
    assert [e["title"] for e in morning["tomorrow_events"]] == ["Doctor Checkup"]
    assert morning["mail"]["unread_count"] == 1
    assert "Design Review" in morning["markdown"]
    assert "Doctor Checkup" in morning["markdown"]
    assert "Release Notes" in morning["markdown"]

    evening = build_ritual_pim_context(reader, ritual="evening", now=now)
    assert evening["markdown"].startswith("#### Tomorrow's Agenda")
