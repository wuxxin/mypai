"""Unit tests for bin/board-stage (src/mypai/cli/board_stage.py) and all 8 Work-Board DAGs."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from mypai.cli import board_stage
from mypai.gateway.board_schemas import default_stage_routes
from mypai.ids import new_approval_id, new_work_card_id

REPO_ROOT = Path(__file__).resolve().parents[2]
BOARD_DAGS = (
    "intake-local",
    "plan-local",
    "plan-cloud",
    "build-local",
    "build-cloud",
    "verify-local",
    "verify-cloud",
    "ship-serial",
)


def _make_executable(path: Path, script: str) -> Path:
    path.write_text(script, encoding="utf-8")
    path.chmod(0o755)
    return path


def _init_git_repo(repo_dir: Path) -> str:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "app.txt").write_text("line1\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.txt"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo_dir, check=True, capture_output=True)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=repo_dir, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_authorize_happy_path_and_legacy_lane_flag_purged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    work_root = tmp_path / "work" / card_id
    seen: list[tuple[str, str, str | None, dict[str, Any]]] = []
    local_routes = default_stage_routes("private_required").model_dump(mode="json")

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen.append((request.method, request.url.path, request.headers.get("authorization"), body))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "work_root": str(work_root),
                "card": {
                    "id": card_id,
                    "privacy_scope": "private_required",
                    "stage_routes": local_routes,
                    "title": "Test card",
                },
            },
        )

    # Legacy --lane flag is rejected by CLI parser
    rc_legacy = board_stage.main(
        ["authorize", "--card-id", card_id, "--stage", "plan", "--lane", "LOCAL", "--run-id", "r1"],
        env={"MYPAI_GATEWAY_TOKEN": "tok-secret"},
    )
    assert rc_legacy == 2
    capsys.readouterr()

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc = board_stage.main(
            [
                "authorize",
                "--card-id",
                card_id,
                "--stage",
                "plan",
                "--stage-lane",
                "LOCAL",
                "--run-id",
                "run-42",
                "--gateway-url",
                "http://127.0.0.1:22085",
                "--write-run-card",
                "--print-work-root",
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok-secret"},
            client=client,
        )
    finally:
        client.close()

    assert rc == 0
    assert capsys.readouterr().out.strip() == str(work_root)
    assert len(seen) == 1
    assert seen[0][0] == "POST"
    assert seen[0][1] == f"/internal/board/cards/{card_id}/authorize-stage"
    assert seen[0][2] == "Bearer tok-secret"
    assert seen[0][3] == {"stage": "plan", "lane": "LOCAL", "dagu_run_id": "run-42"}
    written = json.loads((work_root / ".runs" / "run-42" / "card.json").read_text(encoding="utf-8"))
    assert written["id"] == card_id


def test_authorize_fail_closed_on_403_cross_lane_and_missing_token(
    capsys: pytest.CaptureFixture[str],
) -> None:
    card_id = new_work_card_id()

    rc_missing = board_stage.main(
        [
            "authorize",
            "--card-id",
            card_id,
            "--stage",
            "plan",
            "--stage-lane",
            "LOCAL",
            "--run-id",
            "run-1",
        ],
        env={},
    )
    assert rc_missing == 1
    assert "MYPAI_GATEWAY_TOKEN" in capsys.readouterr().err

    def handler_403(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"ok": False, "detail": "cross-lane denied"})

    client_403 = httpx.Client(transport=httpx.MockTransport(handler_403))
    try:
        rc_403 = board_stage.main(
            [
                "authorize",
                "--card-id",
                card_id,
                "--stage",
                "plan",
                "--stage-lane",
                "CLOUD",
                "--run-id",
                "run-2",
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok"},
            client=client_403,
        )
    finally:
        client_403.close()
    assert rc_403 == 1
    assert "403" in capsys.readouterr().err

    # Response claiming ok: true for a private_required card when CLOUD was requested fails closed
    def handler_mismatch(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "ok": True,
                "card": {
                    "id": card_id,
                    "privacy_scope": "private_required",
                    "stage_routes": default_stage_routes("private_required").model_dump(
                        mode="json"
                    ),
                },
                "work_root": "/tmp/x",
            },
        )

    client_mm = httpx.Client(transport=httpx.MockTransport(handler_mismatch))
    try:
        rc_mm = board_stage.main(
            [
                "authorize",
                "--card-id",
                card_id,
                "--stage",
                "plan",
                "--stage-lane",
                "CLOUD",
                "--run-id",
                "run-3",
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok"},
            client=client_mm,
        )
    finally:
        client_mm.close()
    assert rc_mm == 1
    assert "Cross-lane" in capsys.readouterr().err


def test_complete_sends_payload_and_surfaces_dag_failed_steps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    payload_file = tmp_path / "payload.json"
    payload_file.write_text(
        json.dumps({"plan_id": "PL-123", "risk_level": "low", "plan_path": "/tmp/p.json"}),
        encoding="utf-8",
    )
    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen.append(body)
        return httpx.Response(200, json={"ok": True, "status": "planned"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc = board_stage.main(
            [
                "complete",
                "--card-id",
                card_id,
                "--stage",
                "plan",
                "--stage-lane",
                "LOCAL",
                "--run-id",
                "run-99",
                "--outcome",
                "ok",
                "--payload-file",
                str(payload_file),
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok"},
            client=client,
        )
        assert rc == 0
        rc_fail = board_stage.main(
            [
                "complete",
                "--card-id",
                card_id,
                "--stage",
                "verify",
                "--stage-lane",
                "CLOUD",
                "--run-id",
                "run-99",
                "--outcome",
                "fail",
                "--error",
                "verification failed",
                "--failed-steps",
                "verify_deterministic",
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok"},
            client=client,
        )
        assert rc_fail == 0
        # Also picks up DAG_FAILED_STEPS from env when --failed-steps omitted
        rc_env_fail = board_stage.main(
            [
                "complete",
                "--card-id",
                card_id,
                "--stage",
                "build",
                "--stage-lane",
                "LOCAL",
                "--run-id",
                "run-100",
                "--outcome",
                "fail",
                "--error",
                "build failed",
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok", "DAG_FAILED_STEPS": "execute_build"},
            client=client,
        )
        assert rc_env_fail == 0
    finally:
        client.close()

    assert seen[0]["outcome"] == "ok"
    assert seen[0]["artifacts"]["plan_id"] == "PL-123"
    assert seen[1]["outcome"] == "fail"
    assert "verify_deterministic" in seen[1]["error"]
    assert "execute_build" in seen[2]["error"]
    capsys.readouterr()


def test_intake_uses_local_tiny_fails_closed_and_sanitizes_non_private_spec(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    llm_args_log = tmp_path / "llm-args.log"

    # 1. LifeOS/private_required card cannot be downgraded to non_private by LLM
    priv_card_file = tmp_path / "priv-card.json"
    priv_card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Private health reflection",
                "description": "Summarize private LifeOS journal",
                "source": "lifeos",
                "privacy_scope": "private_required",
                "risk_level": "low",
            }
        ),
        encoding="utf-8",
    )
    fake_llm = _make_executable(
        tmp_path / "fake-llm-tiny",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{llm_args_log}"\n'
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"title":"Health Reflection","privacy_scope":"non_private","priority":150,"risk_level":"low","summary":"Private summary"}}\'\n',
    )
    out_priv = tmp_path / "intake-priv.json"
    rc = board_stage.main(
        [
            "intake",
            "--card-id",
            card_id,
            "--work-root",
            str(tmp_path / "work"),
            "--card-json",
            str(priv_card_file),
            "--output-payload",
            str(out_priv),
        ],
        env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
    )
    assert rc == 0
    data = json.loads(out_priv.read_text(encoding="utf-8"))
    assert data["privacy_scope"] == "private_required"
    assert "--role tiny" in llm_args_log.read_text(encoding="utf-8")
    assert "--model tiny" in llm_args_log.read_text(encoding="utf-8")
    capsys.readouterr()

    # 2. non_private card with private path leaked in description gets sanitized into cloud work root!
    pub_id = new_work_card_id()
    pub_card_file = tmp_path / "pub-card.json"
    pub_card_file.write_text(
        json.dumps(
            {
                "id": pub_id,
                "title": "Refactor CLI parser",
                "description": "Clean up flags; see ~/agent-private/lifeos/USER/secret.md for context",
                "source": "principal",
                "privacy_scope": "non_private",
                "risk_level": "low",
            }
        ),
        encoding="utf-8",
    )
    fake_llm_pub = _make_executable(
        tmp_path / "fake-llm-pub",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"title":"Refactor CLI parser","privacy_scope":"non_private","priority":100,"risk_level":"low","summary":"Refactor flags safely","sanitized_description":"Clean up flags referencing ~/agent-private/lifeos/USER/secret.md"}}\'\n',
    )
    state_home = tmp_path / "xdg-state"
    out_pub = tmp_path / "intake-pub.json"
    rc_pub = board_stage.main(
        [
            "intake",
            "--card-id",
            pub_id,
            "--work-root",
            str(tmp_path / "work"),
            "--card-json",
            str(pub_card_file),
            "--output-payload",
            str(out_pub),
        ],
        env={"MYPAI_LLM_CALL_BIN": str(fake_llm_pub), "XDG_STATE_HOME": str(state_home)},
    )
    assert rc_pub == 0
    pub_payload = json.loads(out_pub.read_text(encoding="utf-8"))
    assert pub_payload["privacy_scope"] == "non_private"
    spec_path = Path(pub_payload["sanitized_spec_path"])
    assert spec_path == (state_home / "mypai" / "work" / pub_id / "card-spec.json").resolve()
    spec_text = spec_path.read_text(encoding="utf-8")
    assert "agent-private/lifeos" not in spec_text
    assert "[REDACTED_LOCAL_PATH]" in spec_text
    capsys.readouterr()

    # 3. Classifier error fails closed to private_required (never crashes into non_private)
    broken_llm = _make_executable(tmp_path / "broken-llm", "#!/usr/bin/env bash\nexit 1\n")
    out_err = tmp_path / "intake-err.json"
    rc_err = board_stage.main(
        [
            "intake",
            "--card-id",
            pub_id,
            "--work-root",
            str(tmp_path / "work"),
            "--card-json",
            str(pub_card_file),
            "--output-payload",
            str(out_err),
        ],
        env={"MYPAI_LLM_CALL_BIN": str(broken_llm)},
    )
    assert rc_err == 0
    err_payload = json.loads(out_err.read_text(encoding="utf-8"))
    assert err_payload["privacy_scope"] == "private_required"
    assert err_payload["classifier_fallback"] is True
    capsys.readouterr()


def test_plan_and_build_receive_structured_revision_context(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    work_root = tmp_path / "work" / card_id
    captured_prompt = tmp_path / "plan-prompt.txt"
    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Update auth middleware",
                "description": "Harden Bearer auth checks",
                "privacy_scope": "non_private",
                "stage_routes": default_stage_routes("non_private").model_dump(mode="json"),
                "risk_level": "high",
                "branch_name": "mypai/board/auth",
                "worktree_path": str(work_root / "worktree"),
                "build_commit_sha": "deadbeef1234",
                "revision_count": 1,
                "revisions_json": [
                    {
                        "revision_no": 1,
                        "kind": "extend",
                        "feedback": "Also add unit test for empty Authorization header",
                        "target_stage": "plan",
                        "requested_by": "principal",
                        "base_commit_sha": "deadbeef1234",
                        "created_at": "2026-12-21T20:00:00Z",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    fake_llm = _make_executable(
        tmp_path / "fake-llm-call",
        "#!/usr/bin/env bash\n"
        f'cat > "{captured_prompt}"\n'
        'printf \'%s\\n\' \'{"parsed":{"goal":"Harden Bearer auth","acceptance_criteria":["Auth rejects blank tokens"],"test_commands":["pytest -q"],"risk_level":"low","files_to_touch":["src/auth.py"]}}\'\n',
    )
    out_payload = tmp_path / "plan-payload.json"
    rc = board_stage.main(
        [
            "plan",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--output-payload",
            str(out_payload),
        ],
        env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
    )
    assert rc == 0
    prompt_text = captured_prompt.read_text(encoding="utf-8")
    assert "Principal Revision #1 (kind=extend)" in prompt_text
    assert "Also add unit test for empty Authorization header" in prompt_text
    assert "mypai/board/auth" in prompt_text

    payload = json.loads(out_payload.read_text(encoding="utf-8"))
    assert payload["plan_id"].startswith("PL-")
    assert payload["risk_level"] == "high"
    capsys.readouterr()


def test_build_verify_and_ship_full_git_lifecycle(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    base_sha = _init_git_repo(repo_dir)

    card_id = new_work_card_id()
    ap_id = new_approval_id()
    work_root = tmp_path / "lifeos" / "WORK" / card_id
    lifeos_cwd = tmp_path / "lifeos"
    plan_id = "PL-01945a2b-1111-7aaa-8bbb-00000011c0de"
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "card_id": card_id,
                "goal": "Append line2 to app.txt",
                "acceptance_criteria": ["app.txt contains line2", "tests pass"],
                "test_commands": ["grep -q line2 app.txt"],
                "risk_level": "low",
                "files_to_touch": ["app.txt"],
            }
        ),
        encoding="utf-8",
    )

    card_data: dict[str, Any] = {
        "id": card_id,
        "title": "Add line2 to app.txt",
        "description": "Append line2",
        "privacy_scope": "private_required",
        "stage_routes": default_stage_routes("private_required").model_dump(mode="json"),
        "repo_path": str(repo_dir),
        "approval_id": ap_id,
    }
    card_file = tmp_path / "card.json"
    card_file.write_text(json.dumps(card_data), encoding="utf-8")

    fake_omp = _make_executable(
        tmp_path / "fake-omp-call",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'cwd=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  if [[ "$1" == "--cwd" ]]; then cwd="$2"; shift 2; else shift; fi\n'
        "done\n"
        'printf "line2\\n" >> "${cwd}/app.txt"\n'
        'echo "Edited app.txt"\n',
    )
    fake_render = _make_executable(
        tmp_path / "fake-render-diff-html",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'out=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  case "$1" in -o|--output) out="$2"; shift 2;; --title) shift 2;; *) shift;; esac\n'
        "done\n"
        'printf "<!doctype html><title>diff</title><body>ok</body>\\n" > "$out"\n',
    )
    fake_llm_audit = _make_executable(
        tmp_path / "fake-llm-audit",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"goal_status":"pass","summary":"All verified","criteria":[{"criterion":"app.txt contains line2","verdict":"PASS","evidence":"diff adds line2"},{"criterion":"tests pass","verdict":"UNVERIFIED","evidence":"only smoke grep ran"}],"notes":["note1"]}}\'\n',
    )

    env = {
        **os.environ,
        "LIFEOS_CWD": str(lifeos_cwd),
        "MYPAI_OMP_CALL_BIN": str(fake_omp),
        "MYPAI_RENDER_DIFF_BIN": str(fake_render),
        "MYPAI_LLM_CALL_BIN": str(fake_llm_audit),
    }

    # 1. Build
    build_payload_path = tmp_path / "build-payload.json"
    rc_build = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
            "--output-payload",
            str(build_payload_path),
        ],
        env=env,
    )
    assert rc_build == 0
    build_payload = json.loads(build_payload_path.read_text(encoding="utf-8"))
    assert build_payload["base_commit_sha"] == base_sha
    assert build_payload["build_commit_sha"] != base_sha
    card_data.update(build_payload)
    card_file.write_text(json.dumps(card_data), encoding="utf-8")

    # 2. Verify Step 1 (deterministic)
    capsys.readouterr()
    rc_v1 = board_stage.main(
        [
            "verify-deterministic",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_id,
            "--attempt-no",
            "1",
            "--base-sha",
            base_sha,
            "--build-sha",
            build_payload["build_commit_sha"],
            "--card-json",
            str(card_file),
        ],
        env=env,
    )
    assert rc_v1 == 0
    v1_out = json.loads(capsys.readouterr().out)
    ev_dir = Path(v1_out["evidence_dir"])
    assert v1_out["test_status"] == "pass"
    assert v1_out["files_changed"] == 1

    # 3. Verify Step 2 (audit)
    verify_payload_path = tmp_path / "verify-payload.json"
    rc_v2 = board_stage.main(
        [
            "verify-audit",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_id,
            "--attempt-no",
            "1",
            "--evidence-dir",
            str(ev_dir),
            "--build-sha",
            build_payload["build_commit_sha"],
            "--card-json",
            str(card_file),
            "--output-payload",
            str(verify_payload_path),
        ],
        env=env,
    )
    assert rc_v2 == 0
    v2_payload = json.loads(verify_payload_path.read_text(encoding="utf-8"))
    assert v2_payload["goal_status"] == "partial"

    # 4. Ship (0-LLM merge + worktree removal + LOCAL LifeOS memory note)
    ship_payload_path = tmp_path / "ship-payload.json"
    rc_ship = board_stage.main(
        [
            "ship",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--approval-id",
            ap_id,
            "--build-sha",
            build_payload["build_commit_sha"],
            "--output-payload",
            str(ship_payload_path),
        ],
        env=env,
    )
    assert rc_ship == 0
    ship_payload = json.loads(ship_payload_path.read_text(encoding="utf-8"))
    assert ship_payload["merged"] is True
    assert not Path(build_payload["worktree_path"]).exists()
    assert "line2" in (repo_dir / "app.txt").read_text(encoding="utf-8")
    note_path = Path(ship_payload["memory_note_path"])
    assert note_path == lifeos_cwd / "USER" / "MEMORY" / "WORK" / f"{card_id}.md"
    assert "private_required" in note_path.read_text(encoding="utf-8")


def test_build_adopts_existing_worktree_after_lane_change(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A card moved to the CLOUD lane must reuse its existing checkout, not stall on rc=128.

    Miss (WK-4517, 2026-12-18T02:03Z x2): the LOCAL build checked out ``mypai/board/WK-4517``
    under $LIFEOS_CWD/WORK; after the lane change, build-cloud resolved its work root to
    XDG_STATE_HOME/mypai/work and ``git worktree add`` failed with rc=128 on every attempt.
    """
    repo_dir = tmp_path / "repo"
    base_sha = _init_git_repo(repo_dir)

    card_id = new_work_card_id()
    plan_id = "PL-01945a2b-2222-7aaa-8bbb-00000011c0de"
    lifeos_cwd = tmp_path / "lifeos"
    state_home = tmp_path / "state"
    local_root = lifeos_cwd / "WORK" / card_id
    cloud_root = state_home / "mypai" / "work" / card_id

    plan_json = json.dumps(
        {
            "plan_id": plan_id,
            "card_id": card_id,
            "goal": "Append line2 then line3 to app.txt",
            "acceptance_criteria": ["app.txt contains line3"],
            "test_commands": ["grep -q line3 app.txt"],
            "risk_level": "low",
            "files_to_touch": ["app.txt"],
        }
    )
    for root in (local_root, cloud_root):
        (root / "plans").mkdir(parents=True, exist_ok=True)
        (root / "plans" / f"{plan_id}.json").write_text(plan_json, encoding="utf-8")

    card_data: dict[str, Any] = {
        "id": card_id,
        "title": "Append line2 and line3 to app.txt",
        "description": "Two-line append",
        "privacy_scope": "non_private",
        "stage_routes": default_stage_routes("non_private").model_dump(mode="json"),
        "repo_path": str(repo_dir),
    }
    card_file = tmp_path / "card.json"
    card_file.write_text(json.dumps(card_data), encoding="utf-8")

    fake_omp = _make_executable(
        tmp_path / "fake-omp-call",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        'cwd=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  if [[ "$1" == "--cwd" ]]; then cwd="$2"; shift 2; else shift; fi\n'
        "done\n"
        'printf "line2\\n" >> "${cwd}/app.txt"\n',
    )
    agy_calls_log = tmp_path / "agy-calls.log"
    fake_agy = _make_executable(
        tmp_path / "fake-agy-call",
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f'printf "%s\\n" "$*" >> "{agy_calls_log}"\n'
        'if [[ "${1:-}" == "--probe" ]]; then\n'
        '  printf \'{"ok":true,"models_count":3}\\n\'\n'
        "  exit 0\n"
        "fi\n"
        'printf "line3\\n" >> app.txt\n',
    )
    env = {
        **os.environ,
        "LIFEOS_CWD": str(lifeos_cwd),
        "XDG_STATE_HOME": str(state_home),
        "MYPAI_OMP_CALL_BIN": str(fake_omp),
        "MYPAI_AGY_CALL_BIN": str(fake_agy),
    }

    # 1. LOCAL build creates the card's worktree and checks out its branch there.
    local_payload_path = tmp_path / "build-local.json"
    rc_local = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(local_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
            "--output-payload",
            str(local_payload_path),
        ],
        env=env,
    )
    assert rc_local == 0
    local_payload = json.loads(local_payload_path.read_text(encoding="utf-8"))
    local_worktree = Path(local_payload["worktree_path"])
    assert local_worktree == local_root / "worktree"
    assert local_payload["base_commit_sha"] == base_sha
    assert local_payload["build_commit_sha"] != base_sha

    card_data.update(local_payload)
    card_file.write_text(json.dumps(card_data), encoding="utf-8")

    # 2. CLOUD build (lane change): same branch, work root on the other base.
    capsys.readouterr()
    cloud_payload_path = tmp_path / "build-cloud.json"
    rc_cloud = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--work-root",
            str(cloud_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
            "--output-payload",
            str(cloud_payload_path),
        ],
        env=env,
    )
    assert rc_cloud == 0, capsys.readouterr().err

    cloud_payload = json.loads(cloud_payload_path.read_text(encoding="utf-8"))
    assert cloud_payload["worktree_adopted"] is True
    assert Path(cloud_payload["worktree_path"]) == local_worktree
    assert not (cloud_root / "worktree").exists()
    # Prior verified work is kept, and the new commit lands on top of it.
    assert cloud_payload["base_commit_sha"] == base_sha
    assert cloud_payload["build_commit_sha"] != local_payload["build_commit_sha"]
    ancestry = subprocess.run(
        [
            "git",
            "-C",
            str(local_worktree),
            "merge-base",
            "--is-ancestor",
            local_payload["build_commit_sha"],
            cloud_payload["build_commit_sha"],
        ],
        capture_output=True,
        text=True,
    )
    assert ancestry.returncode == 0
    assert "line2\nline3\n" in (local_worktree / "app.txt").read_text(encoding="utf-8")
    agy_log_lines = agy_calls_log.read_text(encoding="utf-8").splitlines()
    assert agy_log_lines[0] == "--probe"
    assert "--print-timeout 20m" in agy_log_lines[1]


def test_verify_deterministic_catches_silent_exit_zero_empty_suite(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    work_root = tmp_path / "cloud" / card_id
    plan_id = "PL-01945a2b-4444-7aaa-8bbb-00000011c0de"
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "goal": "Run tests",
                "acceptance_criteria": ["Tests pass"],
                "test_commands": ["echo 'collected 0 items / no tests ran'"],
                "risk_level": "low",
                "files_to_touch": [],
            }
        ),
        encoding="utf-8",
    )
    fake_render = _make_executable(
        tmp_path / "fake-render-diff-html",
        "#!/usr/bin/env bash\n"
        'out=""\n'
        "while [[ $# -gt 0 ]]; do\n"
        '  case "$1" in -o|--output) out="$2"; shift 2;; --title) shift 2;; *) shift;; esac\n'
        "done\n"
        'printf "<!doctype html><body>diff</body>\\n" > "$out"\n',
    )
    rc = board_stage.main(
        [
            "verify-deterministic",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_id,
            "--attempt-no",
            "1",
        ],
        env={**os.environ, "MYPAI_RENDER_DIFF_BIN": str(fake_render)},
    )
    assert rc == 0
    captured = capsys.readouterr()
    assert "EMPTY_TEST_SUITE_DETECTED" in captured.err
    out = json.loads(captured.out)
    assert out["test_status"] == "fail"
    assert out["commands"][0]["exit_code"] == 1


def test_list_ideas_and_local_privacy_llm_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/board/cards"
        assert request.url.params["status"] == "ideas"
        assert "lane" not in request.url.params
        assert request.url.params.get("privacy_scope") == "private_required"
        return httpx.Response(
            200,
            json={
                "cards": [
                    {
                        "id": card_id,
                        "short_id": "WK-1234",
                        "title": "Idea A",
                        "priority": 120,
                        "privacy_scope": "private_required",
                    }
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc_ideas = board_stage.main(
            ["list-ideas", "--privacy-scope", "private_required"],
            env={"MYPAI_GATEWAY_TOKEN": "tok"},
            client=client,
        )
    finally:
        client.close()
    assert rc_ideas == 0
    ideas_out = capsys.readouterr().out
    assert "WK-1234" in ideas_out and "Idea A" in ideas_out

    # private_required card MUST refuse --llm-lane CLOUD
    work_root = tmp_path / "work" / card_id
    local_card_file = tmp_path / "local-card.json"
    local_card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Private local card",
                "description": "Private LifeOS data",
                "privacy_scope": "private_required",
                "stage_routes": default_stage_routes("private_required").model_dump(mode="json"),
            }
        ),
        encoding="utf-8",
    )
    rc_refuse = board_stage.main(
        [
            "plan",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--llm-lane",
            "CLOUD",
            "--work-root",
            str(work_root),
            "--card-json",
            str(local_card_file),
        ],
        env=os.environ,
    )
    assert rc_refuse == 1
    assert "Refusing --llm-lane CLOUD" in capsys.readouterr().err


def test_all_eight_work_board_dags_phase12_contracts() -> None:
    for dag_name in BOARD_DAGS:
        path = REPO_ROOT / "config" / "workflows" / "dags" / f"{dag_name}.yaml"
        raw_text = path.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw_text)
        assert isinstance(doc, dict), f"{dag_name}.yaml must parse to a dict"
        # Zero legacy --lane flag
        assert "--lane " not in raw_text, f"{dag_name}.yaml still uses legacy --lane flag"
        # Surfacing DAG_FAILED_STEPS in failure handler
        failure_run = str(((doc.get("handler_on") or {}).get("failure") or {}).get("run") or "")
        assert "DAG_FAILED_STEPS" in failure_run
        assert "--failed-steps" in failure_run

        steps = {s["name"]: s for s in (doc.get("steps") or [])}
        if dag_name in ("verify-local", "verify-cloud"):
            vdet = steps["verify_deterministic"]
            fail_on_out = (vdet.get("fail_on") or {}).get("output") or []
            assert "collected 0 items" in fail_on_out
            assert "no tests ran" in fail_on_out
        if dag_name == "verify-local":
            assert "lifeos_review_prove" in steps
            prove_run = str(steps["lifeos_review_prove"].get("run") or "")
            assert "Review.ts" in prove_run
            assert "proofs" in prove_run
            assert 'Review.ts" prove ' not in prove_run
            assert 'Review.ts" prove\n' not in prove_run


def test_build_agy_probe_failure_fails_fast_with_infra_unavailable_and_custom_print_timeout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    card_id = new_work_card_id()
    plan_id = "PL-01945a2b-5555-7aaa-8bbb-00000011c0de"
    work_root = tmp_path / "cloud" / card_id
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "goal": "Implement feature",
                "acceptance_criteria": ["Done"],
                "test_commands": [],
                "risk_level": "low",
                "files_to_touch": [],
            }
        ),
        encoding="utf-8",
    )
    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Cloud card",
                "description": "Public repo edit",
                "privacy_scope": "non_private",
                "stage_routes": default_stage_routes("non_private").model_dump(mode="json"),
                "repo_path": str(repo_dir),
            }
        ),
        encoding="utf-8",
    )

    # 1. Failing probe aborts immediately before build turn and reports infra_unavailable
    invocations = tmp_path / "invocations.log"
    broken_agy = _make_executable(
        tmp_path / "broken-agy",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{invocations}"\n'
        'printf \'{"ok":false,"error":"DEADLINE_EXCEEDED: auth expired"}\\n\'\n'
        "exit 3\n",
    )
    rc_fail = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
        ],
        env={**os.environ, "MYPAI_AGY_CALL_BIN": str(broken_agy)},
    )
    assert rc_fail == 1
    err = capsys.readouterr().err
    assert "infra_unavailable" in err
    assert "runner unavailable: headless-agy probe failed (DEADLINE_EXCEEDED: auth expired)" in err
    assert invocations.read_text(encoding="utf-8").splitlines() == ["--probe"]

    # 2. Custom --print-timeout is forwarded to agy-call --workflow
    ok_invocations = tmp_path / "ok-invocations.log"
    ok_agy = _make_executable(
        tmp_path / "ok-agy",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{ok_invocations}"\n'
        'if [[ "${1:-}" == "--probe" ]]; then printf \'{"ok":true}\\n\'; exit 0; fi\n'
        'printf "built\\n" >> app.txt\n',
    )
    rc_ok = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--print-timeout",
            "30m",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
        ],
        env={**os.environ, "MYPAI_AGY_CALL_BIN": str(ok_agy)},
    )
    assert rc_ok == 0, capsys.readouterr().err
    capsys.readouterr()
    lines = ok_invocations.read_text(encoding="utf-8").splitlines()
    assert lines[0] == "--probe"
    assert "--print-timeout 30m" in lines[1]


def test_complete_sends_error_class_and_bounded_error_file_tail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    err_log = tmp_path / "stage-stderr.log"
    err_log.write_text(("x" * 9000) + "\nROOT_CAUSE_TAIL_MARKER\n", encoding="utf-8")

    probe_log = tmp_path / "probe-stderr.log"
    probe_log.write_text(
        "board-stage error (infra_unavailable): runner unavailable: headless-agy probe failed (auth down)\n",
        encoding="utf-8",
    )

    seen: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc1 = board_stage.main(
            [
                "complete",
                "--card-id",
                card_id,
                "--stage",
                "verify",
                "--stage-lane",
                "LOCAL",
                "--run-id",
                "run-err-1",
                "--outcome",
                "fail",
                "--error",
                "Tests failed",
                "--error-class",
                "verify_error",
                "--error-file",
                str(err_log),
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok"},
            client=client,
        )
        assert rc1 == 0
        rc2 = board_stage.main(
            [
                "complete",
                "--card-id",
                card_id,
                "--stage",
                "build",
                "--stage-lane",
                "CLOUD",
                "--run-id",
                "run-err-2",
                "--outcome",
                "fail",
                "--error",
                "Build failed",
                "--error-file",
                str(probe_log),
            ],
            env={"MYPAI_GATEWAY_TOKEN": "tok"},
            client=client,
        )
        assert rc2 == 0
    finally:
        client.close()
    capsys.readouterr()

    assert seen[0]["error_class"] == "verify_error"
    assert len(seen[0]["error_detail"]) <= board_stage.MAX_ERROR_DETAIL_CHARS
    assert seen[0]["error_detail"].endswith("ROOT_CAUSE_TAIL_MARKER")
    assert seen[1]["error_class"] == "infra_unavailable"
    assert "headless-agy probe failed" in seen[1]["error_detail"]


def test_verify_audit_reads_lifeos_review_prove_and_uses_external_prompt_assets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    plan_id = "PL-01945a2b-6666-7aaa-8bbb-00000011c0de"
    work_root = tmp_path / "work" / card_id
    ev_dir = work_root / "evidence" / "1"
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    ev_dir.mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "goal": "Verify prove log",
                "acceptance_criteria": ["Prove checks pass"],
                "test_commands": [],
                "risk_level": "low",
                "files_to_touch": [],
            }
        ),
        encoding="utf-8",
    )
    (ev_dir / "test-evidence.json").write_text(
        json.dumps({"test_status": "pass", "commands": [], "files_changed": 1}),
        encoding="utf-8",
    )
    (ev_dir / "changes.patch").write_text("diff --git a/a b/a\n+ok\n", encoding="utf-8")
    (ev_dir / "lifeos-review-prove.txt").write_text(
        "Review.ts prove: ALL_PROOFS_GREEN\n", encoding="utf-8"
    )

    captured_prompt = tmp_path / "verify-prompt.txt"
    captured_args = tmp_path / "verify-args.txt"
    fake_llm = _make_executable(
        tmp_path / "fake-llm-verify",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" > "{captured_args}"\n'
        f'cat > "{captured_prompt}"\n'
        'printf \'%s\\n\' \'{"parsed":{"goal_status":"pass","summary":"Verified with prove","criteria":[{"criterion":"Prove checks pass","verdict":"PASS","evidence":"ALL_PROOFS_GREEN"}],"notes":[]}}\'\n',
    )

    custom_prompts = tmp_path / "prompts"
    custom_prompts.mkdir()
    (custom_prompts / "board-verifier.md").write_text(
        "EXTERNAL_VERIFIER_PROMPT_MARKER", encoding="utf-8"
    )
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(custom_prompts))

    out_payload = tmp_path / "verify-out.json"
    rc = board_stage.main(
        [
            "verify-audit",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_id,
            "--attempt-no",
            "1",
            "--evidence-dir",
            str(ev_dir),
            "--output-payload",
            str(out_payload),
        ],
        env={**os.environ, "MYPAI_LLM_CALL_BIN": str(fake_llm)},
    )
    assert rc == 0, capsys.readouterr().err
    capsys.readouterr()

    assert "ALL_PROOFS_GREEN" in captured_prompt.read_text(encoding="utf-8")
    assert "EXTERNAL_VERIFIER_PROMPT_MARKER" in captured_args.read_text(encoding="utf-8")
    payload = json.loads(out_payload.read_text(encoding="utf-8"))
    assert payload["summary_json"]["lifeos_review_prove_path"] == str(
        (ev_dir / "lifeos-review-prove.txt").resolve()
    )
    assert "ALL_PROOFS_GREEN" in payload["summary_json"]["lifeos_review_prove_excerpt"]


def test_build_worktree_idempotency_stale_dir_and_pruned_registration(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """build recovers cleanly from stale non-git dirs and deleted registered worktrees on retry."""
    repo_dir = tmp_path / "repo"
    base_sha = _init_git_repo(repo_dir)
    card_id = new_work_card_id()
    plan_id = "PL-01945a2b-7777-7aaa-8bbb-00000011c0de"
    cloud_root = tmp_path / "xdg-state" / "mypai" / "work" / card_id
    (cloud_root / "plans").mkdir(parents=True, exist_ok=True)
    (cloud_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "goal": "Retry cleanly",
                "acceptance_criteria": ["Worktree setup is idempotent"],
                "test_commands": [],
                "risk_level": "low",
                "files_to_touch": ["app.txt"],
            }
        ),
        encoding="utf-8",
    )
    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Retry card",
                "description": "Test retry idempotency",
                "privacy_scope": "non_private",
                "stage_routes": default_stage_routes("non_private").model_dump(mode="json"),
                "repo_path": str(repo_dir),
                "base_commit_sha": base_sha,
            }
        ),
        encoding="utf-8",
    )

    # 1. Pre-create a stale non-git leftover directory at worktree_dir
    stale_wt = cloud_root / "worktree"
    stale_wt.mkdir(parents=True, exist_ok=True)
    (stale_wt / "partial.tmp").write_text("leftover", encoding="utf-8")

    ok_agy = _make_executable(
        tmp_path / "ok-agy",
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "--probe" ]]; then printf \'{"ok":true}\\n\'; exit 0; fi\n'
        'printf "retry-edit\\n" >> app.txt\n',
    )
    env = {
        **os.environ,
        "XDG_STATE_HOME": str(tmp_path / "xdg-state"),
        "MYPAI_AGY_CALL_BIN": str(ok_agy),
    }

    payload_1 = tmp_path / "p1.json"
    rc1 = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--work-root",
            str(cloud_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
            "--output-payload",
            str(payload_1),
        ],
        env=env,
    )
    assert rc1 == 0, capsys.readouterr().err
    capsys.readouterr()
    assert (stale_wt / "app.txt").is_file()
    assert not (stale_wt / "partial.tmp").exists()

    # 2. Simulate crashed run: delete worktree dir on disk while .git/worktrees still has stale registration
    import shutil

    shutil.rmtree(stale_wt)
    payload_2 = tmp_path / "p2.json"
    rc2 = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--work-root",
            str(cloud_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
            "--output-payload",
            str(payload_2),
        ],
        env=env,
    )
    assert rc2 == 0, capsys.readouterr().err
    capsys.readouterr()
    p2 = json.loads(payload_2.read_text(encoding="utf-8"))
    assert Path(p2["worktree_path"]) == stale_wt
    assert (stale_wt / "app.txt").read_text(encoding="utf-8").count("retry-edit") == 2


def test_build_runner_heartbeat_and_timeout_error_classification(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """build emits stderr heartbeats while running and classifies timeout/infra errors cleanly."""
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    card_id = new_work_card_id()
    plan_id = "PL-01945a2b-8888-7aaa-8bbb-00000011c0de"
    work_root = tmp_path / "cloud" / card_id
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "goal": "Heartbeat test",
                "acceptance_criteria": ["Heartbeat logged"],
                "test_commands": [],
                "risk_level": "low",
                "files_to_touch": [],
            }
        ),
        encoding="utf-8",
    )
    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Heartbeat card",
                "description": "Test heartbeat & error classification",
                "privacy_scope": "non_private",
                "stage_routes": default_stage_routes("non_private").model_dump(mode="json"),
                "repo_path": str(repo_dir),
            }
        ),
        encoding="utf-8",
    )

    slow_agy = _make_executable(
        tmp_path / "slow-agy",
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "--probe" ]]; then printf \'{"ok":true}\\n\'; exit 0; fi\n'
        "sleep 0.25\n"
        'printf "done\\n" >> app.txt\n',
    )
    rc_hb = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--print-timeout",
            "25m",
            "--heartbeat-seconds",
            "0.05",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
        ],
        env={**os.environ, "MYPAI_AGY_CALL_BIN": str(slow_agy)},
    )
    assert rc_hb == 0
    hb_err = capsys.readouterr().err
    assert "[board-stage] build runner (agy) heartbeat:" in hb_err
    assert "print_timeout=25m" in hb_err

    timeout_agy = _make_executable(
        tmp_path / "timeout-agy",
        "#!/usr/bin/env bash\n"
        'if [[ "${1:-}" == "--probe" ]]; then printf \'{"ok":true}\\n\'; exit 0; fi\n'
        'echo "DEADLINE_EXCEEDED: print timeout reached" >&2\n'
        "exit 124\n",
    )
    rc_to = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--stage-lane",
            "CLOUD",
            "--runner",
            "agy",
            "--heartbeat-seconds",
            "0",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
        ],
        env={**os.environ, "MYPAI_AGY_CALL_BIN": str(timeout_agy)},
    )
    assert rc_to == 1
    assert "board-stage error (timeout):" in capsys.readouterr().err


def test_verify_audit_measured_keep_and_stop_reasons(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """verify-audit emits canonical STOP_REASONS (plateau|target|budget|abort|reviewed) + measured_keep."""
    card_id = new_work_card_id()
    plan_id = "PL-01945a2b-8888-7aaa-8bbb-00000011c0de"
    work_root = tmp_path / "work" / card_id
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "goal": "Implement feature cleanly",
                "acceptance_criteria": ["Criterion A", "Criterion B"],
                "test_commands": ["pytest -q"],
                "risk_level": "low",
                "files_to_touch": ["a.py"],
            }
        ),
        encoding="utf-8",
    )

    custom_prompts = tmp_path / "prompts"
    custom_prompts.mkdir()
    (custom_prompts / "board-verifier.md").write_text("Verify strictly.", encoding="utf-8")
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(custom_prompts))

    def _run_audit(
        attempt_no: int,
        *,
        test_evidence: dict[str, Any],
        llm_response: dict[str, Any],
        extra_args: list[str] | None = None,
    ) -> dict[str, Any]:
        ev_dir = work_root / "evidence" / str(attempt_no)
        ev_dir.mkdir(parents=True, exist_ok=True)
        (ev_dir / "test-evidence.json").write_text(json.dumps(test_evidence), encoding="utf-8")
        (ev_dir / "changes.patch").write_text(
            "diff --git a/a.py b/a.py\n+x = 1\n", encoding="utf-8"
        )
        fake_llm = _make_executable(
            tmp_path / f"fake-llm-{attempt_no}",
            f"#!/usr/bin/env bash\nprintf '%s\\n' '{json.dumps({'parsed': llm_response})}'\n",
        )
        out_payload = tmp_path / f"payload-{attempt_no}.json"
        rc = board_stage.main(
            [
                "verify-audit",
                "--card-id",
                card_id,
                "--stage-lane",
                "LOCAL",
                "--work-root",
                str(work_root),
                "--plan-id",
                plan_id,
                "--attempt-no",
                str(attempt_no),
                "--evidence-dir",
                str(ev_dir),
                "--output-payload",
                str(out_payload),
                *(extra_args or []),
            ],
            env={**os.environ, "MYPAI_LLM_CALL_BIN": str(fake_llm)},
        )
        assert rc == 0, capsys.readouterr().err
        capsys.readouterr()
        return json.loads(out_payload.read_text(encoding="utf-8"))

    # 1. All criteria PASS + tests pass -> target + measured_keep=True
    p_target = _run_audit(
        1,
        test_evidence={"test_status": "pass", "commands": [], "files_changed": 1},
        llm_response={
            "goal_status": "pass",
            "summary": "All green",
            "criteria": [
                {"criterion": "Criterion A", "verdict": "PASS", "evidence": "ok"},
                {"criterion": "Criterion B", "verdict": "PASS", "evidence": "ok"},
            ],
            "notes": [],
        },
    )
    assert p_target["stop_reason"] == "target"
    assert p_target["measured_keep"] is True
    assert p_target["summary_json"]["stop_reason"] == "target"
    md_1 = (work_root / "evidence" / "1" / "goal-evidence.md").read_text(encoding="utf-8")
    assert "**Stop Reason:** `target`" in md_1
    assert "**Measured Keep:** `true`" in md_1

    # 2. Attempt 1 partial -> reviewed; Attempt 2 with zero improvement -> plateau
    p_rev = _run_audit(
        1,
        test_evidence={"test_status": "pass", "commands": [], "files_changed": 1},
        llm_response={
            "goal_status": "partial",
            "summary": "Only A passed",
            "criteria": [
                {"criterion": "Criterion A", "verdict": "PASS", "evidence": "ok"},
                {"criterion": "Criterion B", "verdict": "FAIL", "evidence": "missing"},
            ],
            "notes": [],
        },
        extra_args=["--max-attempts", "3"],
    )
    assert p_rev["stop_reason"] == "reviewed"
    assert p_rev["measured_keep"] is False

    p_plateau = _run_audit(
        2,
        test_evidence={"test_status": "pass", "commands": [], "files_changed": 1},
        llm_response={
            "goal_status": "partial",
            "summary": "Still only A passed",
            "criteria": [
                {"criterion": "Criterion A", "verdict": "PASS", "evidence": "ok"},
                {"criterion": "Criterion B", "verdict": "FAIL", "evidence": "still missing"},
            ],
            "notes": [],
        },
        extra_args=["--max-attempts", "3"],
    )
    assert p_plateau["stop_reason"] == "plateau"
    assert p_plateau["measured_keep"] is False
    assert p_plateau["summary_json"]["improved_over_previous"] is False

    # 3. Budget exhausted when attempt_no >= max_attempts with improvement but not target
    p_budget = _run_audit(
        3,
        test_evidence={"test_status": "pass", "commands": [], "files_changed": 1},
        llm_response={
            "goal_status": "partial",
            "summary": "Both improved but unverified",
            "criteria": [
                {"criterion": "Criterion A", "verdict": "PASS", "evidence": "ok"},
                {"criterion": "Criterion B", "verdict": "UNVERIFIED", "evidence": "partial"},
            ],
            "notes": [],
        },
        extra_args=["--max-attempts", "3"],
    )
    assert p_budget["stop_reason"] == "plateau"
    # Direct resolver check for budget when improved over previous at max_attempts
    stop_b, keep_b, imp_b = board_stage.resolve_verify_stop_reason(
        goal_status="partial",
        test_status="pass",
        criteria=[
            board_stage.GoalCriterionResult(criterion="A", verdict="PASS"),
            board_stage.GoalCriterionResult(criterion="B", verdict="FAIL"),
        ],
        commands=[],
        attempt_no=2,
        max_attempts=2,
        previous_metrics={"passed_criteria": 0, "test_status": "fail"},
    )
    assert (stop_b, keep_b, imp_b) == ("budget", False, True)

    # 4. Empty diff / invalid measurement -> abort
    p_abort = _run_audit(
        4,
        test_evidence={
            "test_status": "fail",
            "commands": [
                {
                    "command": "git diff (non-empty diff check)",
                    "exit_code": 1,
                    "output_excerpt": "No code changes found",
                }
            ],
            "files_changed": 0,
        },
        llm_response={
            "goal_status": "fail",
            "summary": "Empty diff",
            "criteria": [{"criterion": "Criterion A", "verdict": "FAIL", "evidence": "none"}],
            "notes": [],
        },
    )
    assert p_abort["stop_reason"] == "abort"
    assert p_abort["measured_keep"] is False

    # 5. Explicit --stop-reason reviewed override works; invalid value rejected with exit 2
    p_explicit = _run_audit(
        5,
        test_evidence={"test_status": "pass", "commands": [], "files_changed": 1},
        llm_response={
            "goal_status": "pass",
            "summary": "Reviewed by principal",
            "criteria": [
                {"criterion": "Criterion A", "verdict": "PASS", "evidence": "ok"},
                {"criterion": "Criterion B", "verdict": "PASS", "evidence": "ok"},
            ],
            "notes": [],
        },
        extra_args=["--stop-reason", "reviewed"],
    )
    assert p_explicit["stop_reason"] == "reviewed"
    assert p_explicit["measured_keep"] is True

    rc_bad = board_stage.main(
        [
            "verify-audit",
            "--card-id",
            card_id,
            "--stage-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_id,
            "--attempt-no",
            "1",
            "--evidence-dir",
            str(work_root / "evidence" / "1"),
            "--stop-reason",
            "not-a-valid-reason",
        ]
    )
    assert rc_bad == 2
    capsys.readouterr()


def test_worktree_command_env_strips_external_pythonpath(tmp_path: Path) -> None:
    worktree = tmp_path / "worktree"
    (worktree / "src").mkdir(parents=True)
    external = tmp_path / "installed" / "src"
    external.mkdir(parents=True)

    env = {
        "PATH": "/usr/bin",
        "PYTHONPATH": f"{external}{os.pathsep}{worktree / 'src'}",
    }
    isolated = board_stage._worktree_command_env(env, worktree)
    assert isolated["PYTHONPATH"] == str((worktree / "src").resolve())

    no_src_wt = tmp_path / "no-src"
    no_src_wt.mkdir()
    isolated_empty = board_stage._worktree_command_env(
        {"PYTHONPATH": str(external)},
        no_src_wt,
    )
    assert "PYTHONPATH" not in isolated_empty
