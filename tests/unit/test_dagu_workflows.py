"""Unit and schema regression tests for Phase 17 Dagu v2.31.1 workflows.

Verifies:
- All YAML files under ``config/workflows/`` parse cleanly and pass ``bash -n`` on shell blocks.
- ``base.yaml`` is the single source of truth for ``LIFEOS_*`` env vars and default
  ``principal-inform --from-dagu --urgency normal`` failure handling.
- Zero references to deleted CLIs (``workflow-inform``, ``workflow-approval``, ``llm-judge``),
  obsolete env vars (``LOCAL_ROUTER_URL``, ``LLAMA_CPP_BASE_URL``), or physical local model names.
- Zero redundant ``LIFEOS_*`` env copies or redundant general-DAG ``handler_on.failure`` blocks
  (only ``lifeos-security-hygiene.yaml`` keeps ``--urgency urgent``, and Work Board DAGs stay quiet).
- Zero 30+ line inline ``python3 -c`` blocks; PIM DAGs use ``local-pim recap``.
- Work Board stage DAGs capture real error tails (``--error-class``, ``--error-file``), align build
  timeouts (``1800s`` / ``20m`` ``--print-timeout``), and capture ``lifeos-review-prove.txt`` stdout+stderr.
- ``hitl-smoke.yaml`` satisfies Dagu v2.31.1 ``human.task`` contracts, validated via
  ``dagu validate`` and ``dagu dry`` when ``dagu`` is installed.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
DAGU_ROOT = REPO_ROOT / "config" / "workflows"
DAGS_DIR = DAGU_ROOT / "dags"

WORK_BOARD_STAGE_DAGS: frozenset[str] = frozenset(
    {
        "intake-local.yaml",
        "plan-local.yaml",
        "plan-cloud.yaml",
        "build-local.yaml",
        "build-cloud.yaml",
        "verify-local.yaml",
        "verify-cloud.yaml",
        "ship-serial.yaml",
    }
)
WORK_BOARD_ALL_DAGS: frozenset[str] = WORK_BOARD_STAGE_DAGS

SHARED_LIFEOS_ENV_KEYS: frozenset[str] = frozenset(
    {
        "LIFEOS_DIR",
        "LIFEOS_CWD",
        "LIFEOS_CONFIG_DIR",
        "LIFEOS_NOTIFICATION_CHANNEL",
    }
)

RETIRED_TOKENS: tuple[str, ...] = (
    "workflow-inform",
    "workflow-approval",
    "llm-judge",
    "LOCAL_ROUTER_URL",
    "LLAMA_CPP_BASE_URL",
)

PHYSICAL_LOCAL_MODELS: tuple[str, ...] = (
    "qwen3.8-flash-next",
    "qwen3.6-35b-a3b",
    "qwen3.6-moe",
    "qwen3-embedding",
    "qwen3-reranker",
    "qwen2.5-coder",
    "nanbeige4.3-3b",
    "sweep-next-edit",
    "parakeet-tdt",
    "z-image-turbo",
    "whisper-1",
    "kokoro",
)

VALID_STEP_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]*$")
EXPECTED_QUEUES: frozenset[str] = frozenset(
    {
        "cron-local",
        "intake-local",
        "exec-local",
        "plan-cloud",
        "build-cloud",
        "verify-cloud",
        "ship-serial",
    }
)


def _all_yaml_paths() -> list[Path]:
    return [DAGU_ROOT / "config.yaml", DAGU_ROOT / "base.yaml", *sorted(DAGS_DIR.glob("*.yaml"))]


def _load_yaml(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert isinstance(data, dict), f"{path.name} must parse to a YAML mapping"
    return data


def _extract_env_keys(doc: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    raw_env = doc.get("env")
    if isinstance(raw_env, list):
        for item in raw_env:
            if isinstance(item, dict):
                keys.update(str(k) for k in item)
            elif isinstance(item, str) and "=" in item:
                keys.add(item.split("=", 1)[0].strip())
    elif isinstance(raw_env, dict):
        keys.update(str(k) for k in raw_env)
    return keys


def _steps_by_key(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for step in doc.get("steps") or []:
        if isinstance(step, dict):
            key = str(step.get("id") or step.get("name") or "").strip()
            if key:
                result[key] = step
    return result


def test_all_dagu_yaml_files_valid_and_free_of_retired_refs() -> None:
    yaml_paths = _all_yaml_paths()
    assert len(yaml_paths) >= 24, "Expected config.yaml, base.yaml, and 22 DAG definitions"
    assert not (DAGS_DIR / "work-board-pipeline.yaml").exists()
    assert not (DAGS_DIR / "daily-digest.yaml").exists()

    for path in yaml_paths:
        text = path.read_text(encoding="utf-8")
        _load_yaml(path)

        for token in RETIRED_TOKENS:
            assert token not in text, (
                f"Retired token {token!r} found in {path.relative_to(REPO_ROOT)}"
            )

        lowered = text.lower()
        for model_name in PHYSICAL_LOCAL_MODELS:
            assert model_name not in lowered, (
                f"Physical local model name {model_name!r} found in {path.relative_to(REPO_ROOT)}"
            )


def test_config_yaml_queues_and_env_passthrough() -> None:
    cfg = _load_yaml(DAGU_ROOT / "config.yaml")
    queues = {entry["name"] for entry in cfg["queues"]["config"]}
    assert queues == EXPECTED_QUEUES

    passthrough = set(cfg.get("env_passthrough") or [])
    assert "LOCAL_ROUTER_BASE_URL" in passthrough
    assert "OPENAI_BASE_URL" in passthrough
    assert "LLAMA_CPP_BASE_URL" not in passthrough


def test_base_yaml_is_ssot_for_lifeos_env_and_default_failure_handler() -> None:
    base = _load_yaml(DAGU_ROOT / "base.yaml")
    env_keys = _extract_env_keys(base)
    assert SHARED_LIFEOS_ENV_KEYS.issubset(env_keys)

    failure_run = str((base.get("handler_on") or {}).get("failure", {}).get("run") or "")
    assert "mypai inform --from-dagu" in failure_run
    assert "--urgency normal" in failure_run
    assert "workflow-inform" not in failure_run


def test_no_redundant_lifeos_env_or_general_failure_handlers() -> None:
    for dag_path in sorted(DAGS_DIR.glob("*.yaml")):
        doc = _load_yaml(dag_path)
        env_keys = _extract_env_keys(doc)
        redundant = env_keys & SHARED_LIFEOS_ENV_KEYS
        assert not redundant, (
            f"{dag_path.name} duplicates base.yaml LIFEOS_* env vars: {sorted(redundant)}"
        )

        failure = (doc.get("handler_on") or {}).get("failure")
        if dag_path.name == "lifeos-security-hygiene.yaml":
            assert isinstance(failure, dict)
            fail_run = str(failure.get("run") or "")
            assert "mypai inform --from-dagu" in fail_run
            assert "--urgency urgent" in fail_run
        elif dag_path.name in WORK_BOARD_ALL_DAGS:
            assert isinstance(failure, dict), (
                f"Work Board DAG {dag_path.name} must override base.yaml handler_on.failure to stay quiet"
            )
        else:
            assert failure is None, (
                f"General DAG {dag_path.name} must inherit handler_on.failure from base.yaml"
            )


def test_pim_dags_use_consolidated_clis_without_long_inline_python() -> None:
    assert not (DAGS_DIR / "daily-digest.yaml").exists()
    assert not (DAGS_DIR / "morning-review.yaml").exists()

    morning_path = DAGS_DIR / "morning-brief.yaml"
    evening_path = DAGS_DIR / "evening-review.yaml"
    assert morning_path.is_file()
    assert evening_path.is_file()

    morning_doc = _load_yaml(morning_path)
    morning_text = morning_path.read_text(encoding="utf-8")
    assert morning_doc.get("schedule") == "30 8 * * *"
    assert morning_doc.get("queue") == "exec-local"
    assert (morning_doc.get("worker_selector") or {}).get("lifeos") == "true"
    assert "mypai pim recap --style detailed" in morning_text
    assert "State.ts" in morning_text
    assert "BioFeedback.ts" in morning_text
    assert "mypai board list-ideas" in morning_text
    assert "mypai chat starter" in morning_text
    assert "urllib.request" not in morning_text
    assert "workflow:morning-brief" in morning_text
    assert "--lane" not in morning_text

    evening_doc = _load_yaml(evening_path)
    evening_text = evening_path.read_text(encoding="utf-8")
    assert evening_doc.get("schedule") == "30 21 * * *"
    assert evening_doc.get("queue") == "exec-local"
    assert (evening_doc.get("worker_selector") or {}).get("lifeos") == "true"
    assert "mypai pim recap --style compact" in evening_text
    assert "State.ts" in evening_text
    assert "BioFeedback.ts" in evening_text
    assert "mypai board summary" in evening_text
    assert "mypai chat starter" in evening_text
    assert "urllib.request" not in evening_text
    assert "workflow:evening-review" in evening_text
    assert "--lane" not in evening_text

    # Assert no DAG embeds a 30+ line inline `python3 -c` script block
    for dag_path in sorted(DAGS_DIR.glob("*.yaml")):
        doc = _load_yaml(dag_path)
        for step in doc.get("steps") or []:
            if not isinstance(step, dict):
                continue
            run_script = str(step.get("run") or "")
            if "python3 -c" in run_script:
                assert len(run_script.splitlines()) < 30, (
                    f"{dag_path.name} step {step.get('name') or step.get('id')} has a 30+ line inline python3 block"
                )


def test_work_board_stage_dags_quiet_failure_and_error_capture() -> None:
    for dag_name in sorted(WORK_BOARD_ALL_DAGS):
        dag_path = DAGS_DIR / dag_name
        text = dag_path.read_text(encoding="utf-8")
        assert "mypai inform" not in text and "principal-inform" not in text, (
            f"Work Board DAG {dag_name} must not call inform"
        )
        assert "--tier alert" not in text, f"Work Board DAG {dag_name} must not emit --tier alert"

    for dag_name in sorted(WORK_BOARD_STAGE_DAGS):
        doc = _load_yaml(DAGS_DIR / dag_name)
        fail_run = str((doc.get("handler_on") or {}).get("failure", {}).get("run") or "")
        assert "mypai board complete" in fail_run, (
            f"{dag_name} failure handler must call mypai board complete"
        )
        assert "--outcome fail" in fail_run
        assert "--error-class" in fail_run
        assert "--error-file" in fail_run

    for build_dag in ("build-cloud.yaml", "build-local.yaml"):
        doc = _load_yaml(DAGS_DIR / build_dag)
        steps = _steps_by_key(doc)
        assert steps["execute_build"]["timeout_sec"] == 1800
        build_run = str(steps["execute_build"]["run"])
        assert "--print-timeout" in build_run
        assert "20m" in build_run
        fail_run = str(doc["handler_on"]["failure"]["run"])
        for err_cls in ("infra_unavailable", "timeout", "build_error", "policy_violation"):
            assert err_cls in fail_run, f"{build_dag} failure handler missing {err_cls}"

    verify_local = _load_yaml(DAGS_DIR / "verify-local.yaml")
    v_steps = _steps_by_key(verify_local)
    prove_run = str(v_steps["lifeos_review_prove"]["run"])
    assert "lifeos-review-prove.txt" in prove_run
    assert "2>&1" in prove_run
    assert "verify_error" in prove_run
    assert "verify_error" in str(verify_local["handler_on"]["failure"]["run"])

    verify_cloud = _load_yaml(DAGS_DIR / "verify-cloud.yaml")
    assert "verify_error" in str(verify_cloud["handler_on"]["failure"]["run"])


def test_hitl_smoke_dag_structure() -> None:
    doc = _load_yaml(DAGS_DIR / "hitl-smoke.yaml")
    assert doc.get("type") == "graph"
    assert (doc.get("handler_on") or {}).get("failure") is None

    steps = _steps_by_key(doc)
    human_steps = [s for s in steps.values() if s.get("action") == "human.task"]
    assert len(human_steps) == 1
    gate = human_steps[0]
    assert VALID_STEP_ID_RE.match(str(gate.get("id") or ""))
    gate_with = gate["with"]
    assert gate_with["form"]["additionalProperties"] is False
    assert {"approved", "note"}.issubset(gate_with["form"]["properties"])
    assert gate_with["push_back"]["rewind_to"] in steps
    assert "feedback" in gate_with["push_back"]["form"]["properties"]
    assert gate_with["push_back"]["form"]["additionalProperties"] is False


def test_all_dag_shell_blocks_pass_bash_syntax_check() -> None:
    bash_bin = shutil.which("bash")
    if not bash_bin:
        pytest.skip("bash not available")

    for path in [DAGU_ROOT / "base.yaml", *sorted(DAGS_DIR.glob("*.yaml"))]:
        doc = _load_yaml(path)
        blocks: list[tuple[str, str]] = []
        for hook_name, hook_val in (doc.get("handler_on") or {}).items():
            if isinstance(hook_val, dict) and isinstance(hook_val.get("run"), str):
                blocks.append((f"handler_on.{hook_name}", hook_val["run"]))
        for idx, step in enumerate(doc.get("steps") or []):
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                label = str(step.get("id") or step.get("name") or idx)
                blocks.append((f"step.{label}", step["run"]))
        for label, script in blocks:
            sanitized = script.replace("${consts.PRINCIPAL_GATEWAY}", "${PRINCIPAL_GATEWAY}")
            proc = subprocess.run(
                [bash_bin, "-n"],
                input=sanitized,
                text=True,
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, f"bash -n failed in {path.name}:{label}: {proc.stderr}"


def test_dagu_cli_validate_and_dry_run_all_workflows(tmp_path: Path) -> None:
    dagu_bin = shutil.which("dagu")
    if not dagu_bin:
        pytest.skip("dagu binary not installed")

    dagu_copy = tmp_path / "dagu"
    shutil.copytree(DAGU_ROOT, dagu_copy)
    cfg_path = dagu_copy / "config.yaml"
    cfg_text = cfg_path.read_text(encoding="utf-8")
    cfg_text = cfg_text.replace("~/.config/dagu/dags", str(dagu_copy / "dags"))
    cfg_text = cfg_text.replace("~/.config/dagu/base.yaml", str(dagu_copy / "base.yaml"))
    cfg_text = cfg_text.replace("~/.local/share/dagu/logs", str(tmp_path / "logs"))
    cfg_text = cfg_text.replace("~/.local/share/dagu/data", str(tmp_path / "data"))
    cfg_path.write_text(cfg_text, encoding="utf-8")

    import os

    dagu_test_env = {
        **os.environ,
        "MYPAI_GATEWAY_TOKEN": "dagu-dry-run-token",
        "DAGU_AUTH_BASIC_USERNAME": os.environ.get("DAGU_AUTH_BASIC_USERNAME") or "test",
        "DAGU_AUTH_BASIC_PASSWORD": os.environ.get("DAGU_AUTH_BASIC_PASSWORD") or "test",
    }
    validate_proc = subprocess.run(
        [dagu_bin, "validate", "-c", str(cfg_path), str(dagu_copy / "dags")],
        env=dagu_test_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert validate_proc.returncode == 0, (
        f"dagu validate failed:\nSTDOUT:\n{validate_proc.stdout}\nSTDERR:\n{validate_proc.stderr}"
    )

    dry_cases: list[tuple[str, list[str]]] = [
        ("hitl-smoke.yaml", []),
        ("build-cloud.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("build-local.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("verify-local.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("verify-cloud.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("morning-brief.yaml", []),
        ("evening-review.yaml", []),
        ("lifeos-security-hygiene.yaml", []),
        ("hillclimb-local.yaml", ["--", "TARGET=prompt-tuning", "BUDGET=3"]),
    ]
    dry_env = dagu_test_env
    for dag_name, extra_args in dry_cases:
        dry_proc = subprocess.run(
            [
                dagu_bin,
                "dry",
                "--format",
                "json",
                "-c",
                str(cfg_path),
                str(dagu_copy / "dags" / dag_name),
                *extra_args,
            ],
            env=dry_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert dry_proc.returncode == 0, (
            f"dagu dry failed for {dag_name}:\nSTDOUT:\n{dry_proc.stdout}\nSTDERR:\n{dry_proc.stderr}"
        )
        parsed = json.loads(dry_proc.stdout)
        assert parsed == {"checks": []}, f"Unexpected dagu dry checks for {dag_name}: {parsed}"


def test_phase20_dag_hygiene_strata_purge_and_omp_prompt_guards() -> None:
    """Phase 20 T1 regression guard: broken DAG steps, stale model/skill refs, and bash policy prompts."""
    # 1. verify-local uses read-only `Review.ts proofs`, never broken argless `Review.ts prove`
    verify_local = _load_yaml(DAGS_DIR / "verify-local.yaml")
    prove_run = str(_steps_by_key(verify_local)["lifeos_review_prove"]["run"])
    assert 'bun run "${REVIEW_TS}" proofs' in prove_run
    assert 'bun run "${REVIEW_TS}" prove ' not in prove_run
    assert 'bun run "${REVIEW_TS}" prove\n' not in prove_run

    # 2. build-cloud parameterizes print timeout & heartbeat cleanly
    build_cloud = _load_yaml(DAGS_DIR / "build-cloud.yaml")
    bc_run = str(_steps_by_key(build_cloud)["execute_build"]["run"])
    assert "--heartbeat-seconds" in bc_run

    # 3. lifeos-security-hygiene bounds per-case timeout below Assay's 260s wall + preflights local-router
    sec_dag = _load_yaml(DAGS_DIR / "lifeos-security-hygiene.yaml")
    sec_env = _extract_env_keys(sec_dag)
    assert {"EVAL_CONCURRENCY", "SECRET_CANARY_CASE_TIMEOUT_MS"}.issubset(sec_env)
    sec_step = _steps_by_key(sec_dag)["secret_canary"]
    assert sec_step["timeout_sec"] == 1800
    assert "models" in str(sec_step["run"])

    # 4. config/inference/strata.json has zero stale `qwen3.8-moe` refs
    strata = json.loads((REPO_ROOT / "config" / "inference" / "strata.json").read_text("utf-8"))
    assert "qwen3.8-moe" not in strata.get("aliases", [])
    assert "qwen3.8-moe" not in json.dumps(strata)

    # 5. omp/agent/ has zero stale StateLog refs and enforces native grep/glob + no-bash on read-only agents
    for cfg_name in ("config.yml", "lifeos-config.yml"):
        cfg_text = (REPO_ROOT / "omp" / "agent" / cfg_name).read_text("utf-8")
        assert "StateLog" not in cfg_text
    base_cfg = yaml.safe_load((REPO_ROOT / "omp" / "agent" / "config.yml").read_text("utf-8"))
    interceptor_tools = {p["tool"] for p in base_cfg["bashInterceptor"]["patterns"]}
    assert {"grep", "glob"}.issubset(interceptor_tools)

    policy_judge = (
        REPO_ROOT / "omp" / "agent" / "prompts" / "judges" / "policy-judge.md"
    ).read_text("utf-8")
    assert "NEVER attempt to call `bash`" in policy_judge
    for agent_name in ("scout.md", "security-reviewer.md", "writer.md"):
        agent_text = (REPO_ROOT / "omp" / "agent" / "agents" / agent_name).read_text("utf-8")
        assert "NEVER attempt to call `bash`" in agent_text


def test_hillclimb_local_dag_and_verify_stop_reasons() -> None:
    """Wave 3: bounded local hillclimb-local DAG + verify-* STOP_REASONS without Assay coupling."""
    hc_path = DAGS_DIR / "hillclimb-local.yaml"
    assert hc_path.is_file()
    hc_doc = _load_yaml(hc_path)
    hc_text = hc_path.read_text(encoding="utf-8")

    assert hc_doc.get("queue") == "exec-local"
    ws = hc_doc.get("worker_selector") or {}
    assert ws.get("lane") == "local"
    assert str(ws.get("lifeos")).lower() == "true"
    assert ws.get("tier") == "exec"
    assert (hc_doc.get("handler_on") or {}).get("failure") is None

    param_names = {
        next(iter(p.keys())) for p in (hc_doc.get("params") or []) if isinstance(p, dict) and p
    }
    assert {"BUDGET", "TARGET", "EXPERIMENT_DIR"}.issubset(param_names)

    steps = _steps_by_key(hc_doc)
    assert {
        "survey",
        "start_climb",
        "exp_measure",
        "plateau_check",
        "close_climb",
        "submit_approval",
    } <= set(steps.keys())
    assert "HillClimb.ts" in hc_text
    assert "--budget" in hc_text
    assert "plateau" in hc_text
    assert "close" in hc_text
    assert "mypai approval" in hc_text
    assert "MYPAI_GATEWAY_TOKEN" in hc_text
    # Standard WK-* Work Board cards stay strictly decoupled from HillClimb/Assay
    assert "mypai board" not in hc_text and "board-stage" not in hc_text
    assert "WK-" not in hc_text

    for verify_name in ("verify-local.yaml", "verify-cloud.yaml"):
        v_doc = _load_yaml(DAGS_DIR / verify_name)
        v_text = (DAGS_DIR / verify_name).read_text(encoding="utf-8")
        v_params = {
            next(iter(p.keys())) for p in (v_doc.get("params") or []) if isinstance(p, dict) and p
        }
        assert {"MAX_ATTEMPTS", "STOP_REASON"}.issubset(v_params)
        assert "--max-attempts" in v_text
        assert "--stop-reason" in v_text
        assert "HillClimb.ts" not in v_text
        assert "EvalRunner.ts" not in v_text


def test_every_lifeos_or_local_queue_dag_is_blocked_for_cloud_callers() -> None:
    """Fail-closed invariant: every canonical DAG targeting lifeos=true or a private local queue
    must be denied by evaluate_gateway_workflow_policy(..., cloud_caller=True).
    """
    from mypai.gateway.routes.workflows import evaluate_gateway_workflow_policy

    private_queues = {"cron-local", "intake-local", "exec-local", "ship-serial"}
    checked_private = 0
    for dag_file in sorted(DAGS_DIR.glob("*.yaml")):
        doc = _load_yaml(dag_file)
        dag_name = dag_file.stem
        ws = doc.get("worker_selector") or doc.get("workerSelector") or {}
        queue = str(doc.get("queue") or "").strip().lower()
        is_private = bool(ws) or queue in private_queues
        denial = evaluate_gateway_workflow_policy(
            "execute",
            {"action": "enqueue", "name": dag_name},
            caller_role="admin",
            ephemeral=False,
            cloud_caller=True,
        )
        if is_private:
            checked_private += 1
            assert denial is not None, (
                f"Private/lifeos DAG {dag_name!r} (queue={queue!r}, worker_selector={ws!r}) "
                "was NOT blocked for cloud callers!"
            )
        else:
            assert denial is None, (
                f"Non-private DAG {dag_name!r} was unexpectedly blocked: {denial}"
            )
    assert checked_private >= 20


def test_all_dagu_workflow_shell_blocks_syntax_and_continuations() -> None:
    """Every Dagu YAML bash step/handler must pass ``bash -n`` and have zero stray ``\\ \\`` continuations."""
    for path in sorted(DAGU_ROOT.rglob("*.yaml")):
        raw_text = path.read_text(encoding="utf-8")
        assert "\\ \\" not in raw_text, (
            f"{path.name}: contains stray double-backslash continuation (`\\ \\`)"
        )
        data = yaml.safe_load(raw_text) or {}
        if not isinstance(data, dict):
            continue
        scripts: list[tuple[str, str]] = []
        for step in data.get("steps") or []:
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                scripts.append((str(step.get("name") or "?"), step["run"]))
        handler_on = data.get("handler_on") or {}
        if isinstance(handler_on, dict):
            for hk, hv in handler_on.items():
                if isinstance(hv, dict) and isinstance(hv.get("run"), str):
                    scripts.append((f"handler_on.{hk}", hv["run"]))
        for name, code in scripts:
            norm = code.replace("${consts.", "${CONSTS_")
            proc = subprocess.run(
                ["bash", "-n"],
                input=norm,
                text=True,
                capture_output=True,
                check=False,
            )
            assert proc.returncode == 0, (
                f"{path.name} [{name}] failed `bash -n`: {proc.stderr.strip()}"
            )

