"""Unit and schema regression tests for Phase 17 Dagu v2.31.1 workflows.

Verifies:
- All YAML files under ``workflows/dagu/`` parse cleanly and pass ``bash -n`` on shell blocks.
- ``base.yaml`` is the single source of truth for ``LIFEOS_*`` env vars and default
  ``principal-inform --from-dagu --urgency normal`` failure handling.
- Zero references to deleted CLIs (``workflow-inform``, ``workflow-approval``, ``llm-judge``),
  obsolete env vars (``LOCAL_ROUTER_URL``, ``LLAMA_CPP_BASE_URL``), or physical local model names.
- Zero redundant ``LIFEOS_*`` env copies or redundant general-DAG ``handler_on.failure`` blocks
  (only ``lifeos-security-hygiene.yaml`` keeps ``--urgency urgent``, and Work Board DAGs stay quiet).
- Zero 30+ line inline ``python3 -c`` blocks; mood & PIM DAGs use ``principal-mood trigger`` and
  ``local-pim recap``.
- Work Board stage DAGs capture real error tails (``--error-class``, ``--error-file``), align build
  timeouts (``1800s`` / ``20m`` ``--print-timeout``), and capture ``lifeos-review-prove.txt`` stdout+stderr.
- ``work-board-pipeline.yaml`` and ``hitl-smoke.yaml`` satisfy Dagu v2.31.1 ``human.task`` and
  ``dag.run`` contracts, validated via ``dagu validate`` and ``dagu dry`` when ``dagu`` is installed.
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
DAGU_ROOT = REPO_ROOT / "workflows" / "dagu"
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
WORK_BOARD_ALL_DAGS: frozenset[str] = WORK_BOARD_STAGE_DAGS | {"work-board-pipeline.yaml"}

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
    assert len(yaml_paths) >= 26, "Expected config.yaml, base.yaml, and 24 DAG definitions"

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
    assert "principal-inform --from-dagu" in failure_run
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
            assert "principal-inform --from-dagu" in fail_run
            assert "--urgency urgent" in fail_run
        elif dag_path.name in WORK_BOARD_ALL_DAGS:
            assert isinstance(failure, dict), (
                f"Work Board DAG {dag_path.name} must override base.yaml handler_on.failure to stay quiet"
            )
        else:
            assert failure is None, (
                f"General DAG {dag_path.name} must inherit handler_on.failure from base.yaml"
            )


def test_mood_and_pim_dags_use_consolidated_clis_without_long_inline_python() -> None:
    morning = (DAGS_DIR / "morning-review.yaml").read_text(encoding="utf-8")
    evening = (DAGS_DIR / "evening-review.yaml").read_text(encoding="utf-8")
    digest = (DAGS_DIR / "daily-digest.yaml").read_text(encoding="utf-8")

    assert "principal-mood trigger" in morning
    assert "--period morning" in morning
    assert "principal-mood trigger" in evening
    assert "--period evening" in evening
    assert "local-pim recap" in evening
    assert "local-pim recap" in digest
    assert "principal-inform --from-dagu" in digest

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
        assert "principal-inform" not in text, (
            f"Work Board DAG {dag_name} must not call principal-inform"
        )
        assert "--tier alert" not in text, f"Work Board DAG {dag_name} must not emit --tier alert"

    for dag_name in sorted(WORK_BOARD_STAGE_DAGS):
        doc = _load_yaml(DAGS_DIR / dag_name)
        fail_run = str((doc.get("handler_on") or {}).get("failure", {}).get("run") or "")
        assert "board-stage complete" in fail_run, (
            f"{dag_name} failure handler must call board-stage complete"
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


def test_work_board_pipeline_root_hitl_structure() -> None:
    doc = _load_yaml(DAGS_DIR / "work-board-pipeline.yaml")
    assert doc.get("type") == "graph"

    param_names: set[str] = set()
    for item in doc.get("params") or []:
        if isinstance(item, dict):
            param_names.update(str(k) for k in item)
    expected_params = {
        "CARD_ID",
        "PRIVACY_SCOPE",
        "PLAN_LANE",
        "PLAN_RUNNER",
        "BUILD_LANE",
        "BUILD_RUNNER",
        "VERIFY_LANE",
        "VERIFY_RUNNER",
        "PLAN_ID",
        "BUILD_COMMIT_SHA",
        "APPROVAL_ID",
    }
    assert expected_params.issubset(param_names)

    steps = _steps_by_key(doc)
    for dag_step in ("plan", "build", "verify", "ship"):
        assert dag_step in steps, f"Missing {dag_step} step in work-board-pipeline.yaml"
        assert steps[dag_step].get("action") == "dag.run"
        assert "dag" in (steps[dag_step].get("with") or {})

    # plan_review human.task contract
    plan_review = steps["plan_review"]
    assert plan_review.get("id") == "plan_review"
    assert VALID_STEP_ID_RE.match(plan_review["id"])
    assert plan_review.get("action") == "human.task"
    pr_with = plan_review["with"]
    assert pr_with.get("artifacts")
    assert pr_with["form"]["additionalProperties"] is False
    assert "approved" in pr_with["form"]["properties"]
    assert pr_with["push_back"]["rewind_to"] == "plan"
    pr_pb_props = pr_with["push_back"]["form"]["properties"]
    assert "PLAN_FEEDBACK" in pr_pb_props
    assert "feedback" in pr_pb_props
    assert pr_with["push_back"]["form"]["additionalProperties"] is False

    # ship_review human.task contract
    ship_review = steps["ship_review"]
    assert ship_review.get("id") == "ship_review"
    assert VALID_STEP_ID_RE.match(ship_review["id"])
    assert ship_review.get("action") == "human.task"
    sr_with = ship_review["with"]
    assert sr_with.get("artifacts")
    assert sr_with["form"]["additionalProperties"] is False
    assert {"approved", "note", "approval_id"}.issubset(sr_with["form"]["properties"])
    assert sr_with["push_back"]["rewind_to"] == "build"
    sr_pb_props = sr_with["push_back"]["form"]["properties"]
    assert "REVIEW_FEEDBACK" in sr_pb_props
    assert "feedback" in sr_pb_props
    assert sr_with["push_back"]["form"]["additionalProperties"] is False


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

    validate_proc = subprocess.run(
        [dagu_bin, "validate", "-c", str(cfg_path), str(dagu_copy / "dags")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert validate_proc.returncode == 0, (
        f"dagu validate failed:\nSTDOUT:\n{validate_proc.stdout}\nSTDERR:\n{validate_proc.stderr}"
    )

    dry_cases: list[tuple[str, list[str]]] = [
        ("work-board-pipeline.yaml", ["--", "CARD_ID=WK-test"]),
        ("hitl-smoke.yaml", []),
        ("build-cloud.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("build-local.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("verify-local.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("verify-cloud.yaml", ["--", "CARD_ID=WK-test", "PLAN_ID=PL-test"]),
        ("morning-review.yaml", []),
        ("evening-review.yaml", []),
        ("daily-digest.yaml", []),
        ("lifeos-security-hygiene.yaml", []),
    ]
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
            capture_output=True,
            text=True,
            check=False,
        )
        assert dry_proc.returncode == 0, (
            f"dagu dry failed for {dag_name}:\nSTDOUT:\n{dry_proc.stdout}\nSTDERR:\n{dry_proc.stderr}"
        )
        parsed = json.loads(dry_proc.stdout)
        assert parsed == {"checks": []}, f"Unexpected dagu dry checks for {dag_name}: {parsed}"
