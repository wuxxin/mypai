"""Phase 17 M0 contract & foundation tests.

Covers centralized defaults, fail-closed prompt SSOT loading/rendering, shared HTTP
clients & OpenAI helpers, migration 015, board schemas, DecisionEngine/notification
configs, config/gateway.yml policy ordering, and routes/common.py read_json_dict.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError
from starlette.requests import Request

from mypai.defaults import (
    DEFAULT_BUILD_PRINT_TIMEOUT,
    DEFAULT_DAGU_AUTH_USER,
    DEFAULT_DAGU_BASE_URL,
    DEFAULT_GATEWAY_URL,
    DEFAULT_ROUTER_BASE_URL,
    DEFAULT_STAGE_GRACE_SECONDS,
    LOGICAL_MODEL_ALIASES,
    default_cloud_work_root,
    default_local_work_root,
    default_mood_protocol_path,
    default_mood_state_tool_path,
    default_pim_snapshot_path,
    env_optional_path,
    expand_env_path,
    normalize_router_base_url,
    resolve_dagu_auth,
    resolve_dagu_base_url,
    resolve_gateway_token,
    resolve_gateway_url,
)
from mypai.gateway.board_schemas import (
    ERROR_CLASSES,
    MERGEABLE_LANES,
    BoardMergeRequest,
    BoardStageCompleteRequest,
    parse_string_list_json,
    serialize_board_card,
    serialize_board_event,
)
from mypai.gateway.config import (
    DecisionJudgeConfig,
    DecisionPolicyRule,
    DecisionsConfig,
    GatewayConfig,
    load_gateway_file,
)
from mypai.gateway.routes.common import NO_STORE_HEADERS, read_json_dict
from mypai.http_clients import (
    RESOLVED_MODEL_HEADER,
    DaguClient,
    GatewayClient,
    RouterClient,
    extract_openai_choice_text,
    extract_openai_usage,
    format_dagu_params,
    strip_code_fence,
)
from mypai.prompts import load_prompt_asset, render_prompt_asset, resolve_prompt_path

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


def _make_request(body: bytes) -> Request:
    sent = False

    async def _receive() -> dict[str, Any]:
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, _receive)


def test_defaults_centralized_url_and_path_helpers(tmp_path: Path) -> None:
    assert LOGICAL_MODEL_ALIASES == (
        "chat",
        "tiny",
        "embedding",
        "fim",
        "stt",
        "tts",
        "image",
        "rerank",
    )
    assert DEFAULT_BUILD_PRINT_TIMEOUT == "20m"
    assert DEFAULT_STAGE_GRACE_SECONDS == 120

    # Precedence: explicit -> LOCAL_ROUTER_BASE_URL -> OPENAI_BASE_URL -> default
    assert normalize_router_base_url("http://127.0.0.1:21080") == "http://127.0.0.1:21080/v1"
    assert normalize_router_base_url("http://127.0.0.1:21080/v1/") == "http://127.0.0.1:21080/v1"
    assert (
        normalize_router_base_url(
            env={
                "LOCAL_ROUTER_BASE_URL": "http://127.0.0.1:29000",
                "OPENAI_BASE_URL": "http://127.0.0.1:29001/v1",
            }
        )
        == "http://127.0.0.1:29000/v1"
    )
    assert (
        normalize_router_base_url(env={"OPENAI_BASE_URL": "http://127.0.0.1:29001"})
        == "http://127.0.0.1:29001/v1"
    )
    # Retired env vars are intentionally ignored
    assert (
        normalize_router_base_url(
            env={
                "LOCAL_ROUTER_URL": "http://127.0.0.1:19999",
                "LLAMA_CPP_BASE_URL": "http://127.0.0.1:19998",
            }
        )
        == DEFAULT_ROUTER_BASE_URL
    )

    assert resolve_gateway_url(env={}) == DEFAULT_GATEWAY_URL
    assert (
        resolve_gateway_url(env={"PRINCIPAL_GATEWAY_URL": "http://127.0.0.1:22085/"})
        == "http://127.0.0.1:22085"
    )
    assert resolve_dagu_base_url(env={}) == DEFAULT_DAGU_BASE_URL
    assert resolve_dagu_base_url("http://127.0.0.1:22080/dagu/") == "http://127.0.0.1:22080/dagu"
    assert resolve_dagu_auth(env={}) == (DEFAULT_DAGU_AUTH_USER, "")
    assert resolve_dagu_auth(
        env={"DAGU_AUTH_BASIC_USERNAME": "ops", "DAGU_AUTH_BASIC_PASSWORD": "pw"}
    ) == ("ops", "pw")

    assert resolve_gateway_token(env={"PRINCIPAL_GATEWAY_TOKEN": "tok"}) == "tok"
    assert resolve_gateway_token(env={"SANDBOX": "mypai"}) == ""

    env_map = {
        "XDG_STATE_HOME": str(tmp_path / "state"),
        "LIFEOS_CWD": str(tmp_path / "lifeos"),
        "LIFEOS_DIR": str(tmp_path / "lifeos-runtime"),
        "XDG_RUNTIME_DIR": "",
    }
    assert default_cloud_work_root(env=env_map) == tmp_path / "state" / "mypai" / "work"
    assert default_local_work_root(env=env_map) == tmp_path / "lifeos" / "WORK"
    assert (
        default_pim_snapshot_path(env=env_map)
        == tmp_path / "lifeos" / "PIM" / "state" / "latest.json"
    )
    assert default_mood_protocol_path(env=env_map).name == "MoodProtocol.md"
    assert (
        default_mood_state_tool_path(env=env_map)
        == tmp_path / "lifeos-runtime" / "TOOLS" / "State.ts"
    )
    assert env_optional_path("MISSING", env=env_map) is None
    assert env_optional_path("LIFEOS_DIR", env=env_map) == tmp_path / "lifeos-runtime"
    assert str(expand_env_path("$XDG_RUNTIME_DIR/mypai.sock", env=env_map)).startswith("/run/user/")


def test_prompts_ssot_assets_and_security(tmp_path: Path) -> None:
    assert not (PROMPTS_ROOT / "peer-controller.md").exists()

    expected_assets = (
        "judges/policy-judge.md",
        "judges/review-judge.md",
        "voice-assistant.md",
        "dictation-cleanup.md",
        "board-privacy-classifier.md",
        "board-planner.md",
        "board-verifier.md",
        "signal-harvester.md",
        "media-briefing.md",
        "session-summary.md",
        "principal-chat.md",
        "lifeos-ops.md",
    )
    for rel in expected_assets:
        text = load_prompt_asset(rel, prompts_dir=PROMPTS_ROOT)
        assert len(text) >= 40, f"Prompt asset unexpectedly short: {rel}"

    # Physical model identifiers must stay out of externalized prompts
    for rel in expected_assets:
        lower = load_prompt_asset(rel, prompts_dir=PROMPTS_ROOT).lower()
        assert "nanbeige4.3-3b" not in lower
        assert "qwen3.8-flash-next" not in lower

    # Strict template rendering preserves literal JSON braces and rejects missing keys
    tpl = tmp_path / "tpl.md"
    tpl.write_text('JSON: {"ok": true}\nLang: {{lang}}\n', encoding="utf-8")
    assert render_prompt_asset("tpl.md", {"lang": "English"}, prompts_dir=tmp_path) == (
        'JSON: {"ok": true}\nLang: English'
    )
    with pytest.raises(KeyError, match="lang"):
        render_prompt_asset("tpl.md", {}, prompts_dir=tmp_path)

    # Path traversal & absolute paths fail closed
    for bad in ("", "/etc/passwd", "../secret.md", "judges/../../x.md", "a\\b.md"):
        with pytest.raises(ValueError):
            resolve_prompt_path(bad, prompts_dir=tmp_path)

    with pytest.raises(FileNotFoundError, match="missing.md"):
        load_prompt_asset("missing.md", prompts_dir=tmp_path)

    empty = tmp_path / "empty.md"
    empty.write_text("  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        load_prompt_asset("empty.md", prompts_dir=tmp_path)


def test_http_client_openai_and_fence_helpers() -> None:
    assert strip_code_fence('```json\n{"a": 1}\n```') == '{"a": 1}'
    assert strip_code_fence("plain text") == "plain text"

    assert extract_openai_choice_text({"choices": [{"message": {"content": "hi"}}]}) == "hi"
    assert (
        extract_openai_choice_text(
            {
                "choices": [
                    {
                        "message": {
                            "content": [
                                {"type": "text", "text": "hello "},
                                {"type": "image_url", "image_url": {}},
                                {"type": "text", "text": "world"},
                            ]
                        }
                    }
                ]
            }
        )
        == "hello world"
    )
    assert extract_openai_choice_text({}) == ""

    assert extract_openai_usage(
        {
            "usage": {
                "prompt_tokens": 120,
                "completion_tokens": 30,
                "prompt_tokens_details": {"cached_tokens": 40},
            }
        }
    ) == {"input_tokens": 120, "cached_input_tokens": 40, "output_tokens": 30}
    assert extract_openai_usage({"usage": {"prompt_tokens": True, "completion_tokens": -5}}) == {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
    }
    assert format_dagu_params({"A": "hello world", "B": None, "C": 3}) == "A='hello world' C=3"


@pytest.mark.asyncio
async def test_shared_router_gateway_and_dagu_clients() -> None:
    seen: list[tuple[str, str, dict[str, str], Any]] = []

    def _router_handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (request.method, str(request.url), dict(request.headers), json.loads(request.content))
        )
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "ok"}}]},
            headers={RESOLVED_MODEL_HEADER: "qwen3.8-flash-next"},
        )

    async with RouterClient(
        base_url="http://127.0.0.1:21080",
        client_id="gateway-test",
        call_id="CL-123",
        transport=httpx.MockTransport(_router_handler),
    ) as router:
        payload, resolved = await router.chat_completions({"model": "chat", "messages": []})
    assert extract_openai_choice_text(payload) == "ok"
    assert resolved == "qwen3.8-flash-next"
    assert seen[0][2]["x-client-id"] == "gateway-test"
    assert seen[0][2]["x-mypai-call-id"] == "CL-123"
    assert seen[0][1].endswith("/v1/chat/completions")

    gw_seen: list[httpx.Request] = []

    def _gw_handler(request: httpx.Request) -> httpx.Response:
        gw_seen.append(request)
        return httpx.Response(200, json={"ok": True})

    async with GatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="secret-tok",
        peers_role="admin",
        transport=httpx.MockTransport(_gw_handler),
    ) as gw:
        res = await gw.post_json(
            "/v1/system/restart",
            {"target": "mypai"},
            idempotency_key="idem-1",
            session_title="ÄÖÜ Title",
        )
    assert res == {"ok": True}
    assert gw_seen[0].headers["authorization"] == "Bearer secret-tok"
    assert gw_seen[0].headers["x-mypai-peers-role"] == "admin"
    assert gw_seen[0].headers["idempotency-key"] == "idem-1"
    assert gw_seen[0].headers["x-mypai-session-title"] == "Title"

    dagu_seen: list[httpx.Request] = []

    def _dagu_handler(request: httpx.Request) -> httpx.Response:
        dagu_seen.append(request)
        if request.url.path.endswith("/dag-runs"):
            return httpx.Response(200, json={"dagRuns": [{"dagRunId": "wb-1"}]})
        if request.url.path.endswith("/steps/build/log"):
            return httpx.Response(200, json={"content": "line 1"})
        return httpx.Response(200, json={"ok": True})

    async with DaguClient(
        base_url="http://127.0.0.1:22080/dagu",
        username="mypai",
        password="pw",
        transport=httpx.MockTransport(_dagu_handler),
    ) as dagu:
        runs = await dagu.list_dag_runs(status=1)
        assert runs == [{"dagRunId": "wb-1"}]
        await dagu.approve_step(
            "work-board-pipeline",
            "wb-1",
            "plan_review",
            inputs={"approved": "true"},
        )
        await dagu.push_back_step(
            "work-board-pipeline",
            "wb-1",
            "plan_review",
            feedback="tighten tests",
        )
        await dagu.reject_step(
            "work-board-pipeline",
            "wb-1",
            "ship_review",
            reason="unsafe",
        )
        await dagu.complete_human_task(
            "work-board-pipeline",
            "wb-1",
            "plan_review",
            inputs={"approved": True},
        )
        await dagu.push_back_human_task(
            "work-board-pipeline",
            "wb-1",
            "plan_review",
            inputs={"feedback": "add edge test"},
            expected_iteration=2,
        )
        await dagu.resume_human_tasks("work-board-pipeline", "wb-1")
        step_log = await dagu.get_step_log(
            "work-board-pipeline", "wb-1", "build", tail=50, stream="stderr"
        )
    assert step_log == {"content": "line 1"}
    assert dagu_seen[0].url.params["status"] == "1"
    assert dagu_seen[0].headers["authorization"].startswith("Basic ")
    assert json.loads(dagu_seen[1].content) == {"inputs": {"approved": "true"}}
    assert json.loads(dagu_seen[2].content) == {"inputs": {"feedback": "tighten tests"}}
    assert json.loads(dagu_seen[3].content) == {"reason": "unsafe"}
    assert dagu_seen[4].url.path.endswith("/human-tasks/plan_review/complete")
    assert json.loads(dagu_seen[4].content) == {"approved": True}
    assert dagu_seen[5].url.path.endswith("/human-tasks/plan_review/push-back")
    assert dagu_seen[5].url.params["expectedIteration"] == "2"
    assert json.loads(dagu_seen[5].content) == {"feedback": "add edge test"}
    assert dagu_seen[6].url.path.endswith("/human-tasks/resume")
    assert dagu_seen[7].url.path.endswith("/steps/build/log")
    assert dagu_seen[7].url.params["tail"] == "50"
    assert dagu_seen[7].url.params["stream"] == "stderr"


def test_migration_015_and_board_schemas_phase17_contracts() -> None:
    sql_path = (
        REPO_ROOT
        / "src"
        / "mypai"
        / "gateway"
        / "migrations"
        / "015_phase17_board_reliability_and_hitl.sql"
    )
    sql = sql_path.read_text(encoding="utf-8")
    for token in (
        "error_class TEXT",
        "error_detail TEXT NOT NULL DEFAULT ''",
        "infra_retry_count INTEGER NOT NULL DEFAULT 0",
        "backoff_until TIMESTAMPTZ",
        "stage_started_at TIMESTAMPTZ",
        "dagu_pipeline_run_id TEXT",
        "dagu_hitl_step TEXT",
        "dagu_hitl_attempt_id TEXT",
        "merged_from_ids JSONB NOT NULL DEFAULT '[]'::jsonb",
        "workflow_failure_cooldowns",
        "decision_audit",
    ):
        assert token in sql, f"migration 015 missing {token!r}"

    assert ERROR_CLASSES == {
        "infra_unavailable",
        "timeout",
        "build_error",
        "verify_error",
        "policy_violation",
        "unknown",
    }
    assert MERGEABLE_LANES == {"ideas", "blocked", "someday"}
    assert BoardMergeRequest(source_id="  WK-123  ").source_id == "WK-123"
    with pytest.raises(ValidationError):
        BoardMergeRequest(source_id="   ")

    complete = BoardStageCompleteRequest(
        stage="verify",
        lane="LOCAL",
        dagu_run_id="wb-1",
        outcome="fail",
        error_class="verify_error",
        error_detail="pytest failed",
    )
    assert complete.error_class == "verify_error"
    assert parse_string_list_json('["WK-1", " ", "WK-2"]') == ["WK-1", "WK-2"]

    card = serialize_board_card(
        {
            "id": "WK-1",
            "title": "Test",
            "description": "Desc",
            "source": "principal",
            "status": "ideas",
            "error_class": "infra_unavailable",
            "error_detail": "probe failed",
            "infra_retry_count": 2,
            "merged_from_ids": '["WK-0"]',
        }
    )
    assert card["error_class"] == "infra_unavailable"
    assert card["error_detail"] == "probe failed"
    assert card["infra_retry_count"] == 2
    assert card["merged_from_ids"] == ["WK-0"]

    ev = serialize_board_event(
        {
            "id": 1,
            "card_id": "WK-1",
            "actor": "gateway",
            "event_type": "stage_failed",
            "stage": "build",
            "error_class": "timeout",
            "payload": {},
        }
    )
    assert ev["stage"] == "build"
    assert ev["error_class"] == "timeout"


def test_gateway_config_and_yml_phase17_decisions_and_notifications() -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")

    assert set(file_cfg.decisions.judges.keys()) == {"review-judge", "policy-judge"}
    assert file_cfg.decisions.judges["review-judge"].runner == "direct_llm"
    assert file_cfg.decisions.judges["review-judge"].model == "chat"
    assert file_cfg.decisions.judges["policy-judge"].runner == "tool_agent"

    # Work Board high-risk advisory rules must precede the catch-all high-risk human_only rule
    policies = file_cfg.decisions.policies
    plan_high_idx = next(
        i
        for i, r in enumerate(policies)
        if r.dag_name == "work-board-pipeline"
        and r.step_name == "plan_review"
        and "high" in r.risk_levels
    )
    catch_all_high_idx = next(
        i for i, r in enumerate(policies) if r.kind == "*" and r.risk_levels == ["high"]
    )
    assert plan_high_idx < catch_all_high_idx
    assert policies[plan_high_idx].mode == "advisory"
    assert policies[catch_all_high_idx].mode == "human_only"

    assert file_cfg.notifications.workflows.default_failure_urgency == "normal"
    assert file_cfg.notifications.workflows.urgent_dags == ["lifeos-security-hygiene"]
    assert file_cfg.notifications.workflows.failure_cooldown_seconds == 3600
    assert file_cfg.board.stage_timeouts.for_stage("build") == 1200
    assert file_cfg.board.build_print_timeout == "20m"

    cfg = GatewayConfig()
    cfg.apply_file_config(file_cfg)
    assert cfg.decisions.enabled is True
    assert cfg.notifications.workflows.failure_cooldown_seconds == 3600

    # Validation errors on malformed judge/policy definitions
    with pytest.raises(ValidationError, match="model"):
        DecisionJudgeConfig(
            runner="direct_llm", prompt_file=PROMPTS_ROOT / "judges/review-judge.md"
        )
    with pytest.raises(ValidationError, match="command"):
        DecisionJudgeConfig(
            runner="tool_agent", prompt_file=PROMPTS_ROOT / "judges/policy-judge.md"
        )
    with pytest.raises(ValidationError, match="judge"):
        DecisionPolicyRule(mode="delegate")
    with pytest.raises(ValidationError, match="unknown judge"):
        DecisionsConfig(policies=[DecisionPolicyRule(mode="delegate", judge="nope")])


@pytest.mark.asyncio
async def test_routes_common_read_json_dict() -> None:
    assert NO_STORE_HEADERS == {"Cache-Control": "no-store"}
    assert await read_json_dict(_make_request(b'{"a": 1}')) == {"a": 1}
    assert await read_json_dict(_make_request(b"   "), allow_empty=True) == {}
    with pytest.raises(ValueError, match="required"):
        await read_json_dict(_make_request(b""))
    with pytest.raises(ValueError, match="Invalid JSON"):
        await read_json_dict(_make_request(b"{bad"))
    with pytest.raises(ValueError, match="JSON object"):
        await read_json_dict(_make_request(b"[1, 2]"))
