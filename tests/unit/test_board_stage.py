"""Unit tests for bin/board-stage (src/mypai/cli/board_stage.py)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.cli import board_stage
from mypai.gateway.ids import new_approval_id, new_work_card_id, short_handle

REPO_ROOT = Path(__file__).resolve().parents[2]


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


def test_authorize_happy_path_and_write_run_card(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    work_root = tmp_path / "work" / card_id
    seen: list[tuple[str, str, str | None, dict[str, Any]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        seen.append((request.method, request.url.path, request.headers.get("authorization"), body))
        return httpx.Response(
            200,
            json={
                "ok": True,
                "work_root": str(work_root),
                "card": {"id": card_id, "lane": "LOCAL", "title": "Test card"},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc = board_stage.main(
            [
                "authorize",
                "--card-id",
                card_id,
                "--stage",
                "plan",
                "--lane",
                "LOCAL",
                "--run-id",
                "run-42",
                "--gateway-url",
                "http://127.0.0.1:22085",
                "--write-run-card",
                "--print-work-root",
            ],
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok-secret"},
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

    # Missing token fails closed
    rc_missing = board_stage.main(
        [
            "authorize",
            "--card-id",
            card_id,
            "--stage",
            "plan",
            "--lane",
            "LOCAL",
            "--run-id",
            "run-1",
        ],
        env={},
    )
    assert rc_missing == 1
    assert "PRINCIPAL_GATEWAY_TOKEN" in capsys.readouterr().err

    # HTTP 403 fails closed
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
                "--lane",
                "CLOUD",
                "--run-id",
                "run-2",
            ],
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok"},
            client=client_403,
        )
    finally:
        client_403.close()
    assert rc_403 == 1
    assert "403" in capsys.readouterr().err

    # Response claiming ok: true but mismatched card lane fails closed
    def handler_mismatch(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"ok": True, "card": {"id": card_id, "lane": "LOCAL"}, "work_root": "/tmp/x"},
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
                "--lane",
                "CLOUD",
                "--run-id",
                "run-3",
            ],
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok"},
            client=client_mm,
        )
    finally:
        client_mm.close()
    assert rc_mm == 1
    assert "Cross-lane" in capsys.readouterr().err

    # --lane auto is rejected on non-ship stages
    rc_auto = board_stage.main(
        [
            "authorize",
            "--card-id",
            card_id,
            "--stage",
            "plan",
            "--lane",
            "auto",
            "--run-id",
            "run-4",
        ],
        env={"PRINCIPAL_GATEWAY_TOKEN": "tok"},
    )
    assert rc_auto == 1


def test_authorize_ship_auto_lane_resolution(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    ap_id = new_approval_id()
    work_root = tmp_path / "cloud" / card_id
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(f"{request.method} {request.url.path}")
        if request.method == "GET":
            return httpx.Response(200, json={"card": {"id": card_id, "lane": "CLOUD"}})
        body = json.loads(request.content.decode("utf-8"))
        assert body == {
            "stage": "ship",
            "lane": "CLOUD",
            "dagu_run_id": "run-ship-1",
            "token": ap_id,
        }
        return httpx.Response(
            200,
            json={
                "ok": True,
                "work_root": str(work_root),
                "card": {"id": card_id, "lane": "CLOUD", "approval_id": ap_id},
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc = board_stage.main(
            [
                "authorize",
                "--card-id",
                card_id,
                "--stage",
                "ship",
                "--lane",
                "auto",
                "--run-id",
                "run-ship-1",
                "--token",
                ap_id,
            ],
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok"},
            client=client,
        )
    finally:
        client.close()

    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["lane"] == "CLOUD"
    assert paths == [
        f"GET /v1/board/cards/{card_id}",
        f"POST /internal/board/cards/{card_id}/authorize-stage",
    ]


def test_complete_sends_payload_and_handles_failure(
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
                "--lane",
                "LOCAL",
                "--run-id",
                "run-99",
                "--outcome",
                "ok",
                "--payload-file",
                str(payload_file),
            ],
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok"},
            client=client,
        )
        assert rc == 0
        rc_fail = board_stage.main(
            [
                "complete",
                "--card-id",
                card_id,
                "--stage",
                "plan",
                "--lane",
                "LOCAL",
                "--run-id",
                "run-99",
                "--outcome",
                "fail",
                "--error",
                "planner crashed",
            ],
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok"},
            client=client,
        )
        assert rc_fail == 0
    finally:
        client.close()

    assert seen[0]["outcome"] == "ok"
    assert seen[0]["artifacts"]["plan_id"] == "PL-123"
    assert seen[1]["outcome"] == "fail"
    assert seen[1]["error"] == "planner crashed"
    capsys.readouterr()


def test_intake_preserves_local_lane_privacy(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Private health reflection",
                "description": "Summarize private LifeOS journal",
                "source": "lifeos",
                "lane": "LOCAL",
                "risk_level": "low",
            }
        ),
        encoding="utf-8",
    )
    fake_llm = _make_executable(
        tmp_path / "fake-llm-call",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"title":"Health Reflection","lane":"CLOUD","priority":150,"risk_level":"low","summary":"Private summary"}}\'\n',
    )
    out_payload = tmp_path / "intake-payload.json"
    rc = board_stage.main(
        [
            "intake",
            "--card-id",
            card_id,
            "--work-root",
            str(tmp_path / "work"),
            "--card-json",
            str(card_file),
            "--output-payload",
            str(out_payload),
        ],
        env={"MYPAI_LLM_CALL_BIN": str(fake_llm)},
    )
    assert rc == 0
    data = json.loads(out_payload.read_text(encoding="utf-8"))
    assert data["lane"] == "LOCAL"
    assert data["title"] == "Health Reflection"
    assert data["priority"] == 150
    capsys.readouterr()


def test_plan_mints_plan_id_and_preserves_high_risk(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    work_root = tmp_path / "work" / card_id
    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Update auth middleware",
                "description": "Harden Bearer auth checks",
                "lane": "CLOUD",
                "runner": "agy",
                "risk_level": "high",
            }
        ),
        encoding="utf-8",
    )
    fake_llm = _make_executable(
        tmp_path / "fake-llm-call",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"goal":"Harden Bearer auth","acceptance_criteria":["Auth rejects blank tokens"],"test_commands":["pytest -q"],"risk_level":"low","files_to_touch":["src/auth.py"]}}\'\n',
    )
    out_payload = tmp_path / "plan-payload.json"
    rc = board_stage.main(
        [
            "plan",
            "--card-id",
            card_id,
            "--lane",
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
    payload = json.loads(out_payload.read_text(encoding="utf-8"))
    assert payload["plan_id"].startswith("PL-")
    assert payload["risk_level"] == "high"
    plan_file = Path(payload["plan_path"])
    assert plan_file.is_file()
    saved_plan = json.loads(plan_file.read_text(encoding="utf-8"))
    assert saved_plan["goal"] == "Harden Bearer auth"
    assert saved_plan["acceptance_criteria"] == ["Auth rejects blank tokens"]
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
        "lane": "LOCAL",
        "runner": "lifeos-local",
        "repo_path": str(repo_dir),
        "approval_id": ap_id,
    }
    card_file = tmp_path / "card.json"
    card_file.write_text(json.dumps(card_data), encoding="utf-8")

    # Fake omp-call that edits app.txt inside worktree (--cwd DIR)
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
            "--lane",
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
    assert build_payload["branch_name"] == f"mypai/board/{short_handle(card_id)}"
    assert Path(build_payload["worktree_path"]).is_dir()

    # Persist build outputs into card.json as Gateway would
    card_data.update(build_payload)
    card_file.write_text(json.dumps(card_data), encoding="utf-8")

    # 2. Verify Step 1 (deterministic)
    capsys.readouterr()
    rc_v1 = board_stage.main(
        [
            "verify-deterministic",
            "--card-id",
            card_id,
            "--lane",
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
    assert v1_out["insertions"] == 1
    assert (ev_dir / "changes.patch").is_file()
    assert "+line2" in (ev_dir / "changes.patch").read_text(encoding="utf-8")
    assert (ev_dir / "diff.html").is_file()
    assert (ev_dir / "test-evidence.json").is_file()
    assert (ev_dir / "test-evidence.md").is_file()

    # 3. Verify Step 2 (audit) — verifies UNVERIFIED criterion downgrades goal_status from pass -> partial!
    verify_payload_path = tmp_path / "verify-payload.json"
    rc_v2 = board_stage.main(
        [
            "verify-audit",
            "--card-id",
            card_id,
            "--lane",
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
    assert v2_payload["test_status"] == "pass"
    assert v2_payload["attempt_no"] == 1
    assert (ev_dir / "goal-evidence.json").is_file()
    assert (ev_dir / "goal-evidence.md").is_file()
    assert "UNVERIFIED" in (ev_dir / "goal-evidence.md").read_text(encoding="utf-8")

    # 4. Ship (0-LLM merge + worktree removal + LOCAL LifeOS memory note)
    ship_payload_path = tmp_path / "ship-payload.json"
    rc_ship = board_stage.main(
        [
            "ship",
            "--card-id",
            card_id,
            "--lane",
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
    assert note_path == lifeos_cwd / "MEMORY" / "WORK" / f"{card_id}.md"
    assert note_path.is_file()
    assert ap_id in note_path.read_text(encoding="utf-8")


def test_ship_aborts_cleanly_on_merge_conflict(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    base_sha = _init_git_repo(repo_dir)
    card_id = new_work_card_id()
    ap_id = new_approval_id()
    work_root = tmp_path / "cloud" / card_id
    wt_dir = work_root / "worktree"
    branch = f"mypai/board/{short_handle(card_id)}"
    work_root.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "worktree", "add", "-b", branch, str(wt_dir), base_sha],
        check=True,
        capture_output=True,
    )
    (wt_dir / "app.txt").write_text("branch-change\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_dir), "add", "app.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(wt_dir), "commit", "-m", "branch change"],
        check=True,
        capture_output=True,
    )
    build_sha = subprocess.run(
        ["git", "-C", str(wt_dir), "rev-parse", "HEAD"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()

    # Conflicting commit on main
    (repo_dir / "app.txt").write_text("main-conflict\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "app.txt"], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(repo_dir), "commit", "-m", "main conflict"],
        check=True,
        capture_output=True,
    )

    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Conflicting card",
                "lane": "CLOUD",
                "repo_path": str(repo_dir),
                "worktree_path": str(wt_dir),
                "branch_name": branch,
                "build_commit_sha": build_sha,
                "approval_id": ap_id,
            }
        ),
        encoding="utf-8",
    )

    rc = board_stage.main(
        [
            "ship",
            "--card-id",
            card_id,
            "--lane",
            "CLOUD",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--approval-id",
            ap_id,
            "--build-sha",
            build_sha,
        ],
        env=os.environ,
    )
    assert rc == 1
    assert "conflict" in capsys.readouterr().err.lower()
    # Target repo remains clean after aborted merge
    status = subprocess.run(
        ["git", "-C", str(repo_dir), "status", "--porcelain"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert status == ""
    # Worktree preserved so Principal/agent can inspect or resolve
    assert wt_dir.is_dir()


def test_build_non_coding_card_and_list_ideas(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    work_root = tmp_path / "work" / card_id
    plan_id = "PL-01945a2b-2222-7aaa-8bbb-00000011c0de"
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "goal": "Draft research brief",
                "acceptance_criteria": ["Includes 3 bullet points"],
                "test_commands": [],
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
                "title": "Research brief",
                "description": "Write brief",
                "lane": "LOCAL",
                "runner": "lifeos-local",
                "repo_path": None,
            }
        ),
        encoding="utf-8",
    )
    fake_omp = _make_executable(
        tmp_path / "fake-omp",
        "#!/usr/bin/env bash\nprintf '# Brief\\n\\n- Point 1\\n- Point 2\\n- Point 3\\n'\n",
    )
    rc = board_stage.main(
        [
            "build",
            "--card-id",
            card_id,
            "--lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--plan-id",
            plan_id,
        ],
        env={"MYPAI_OMP_CALL_BIN": str(fake_omp)},
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["build_commit_sha"] is None
    assert "Point 1" in (work_root / "worktree" / "result.md").read_text(encoding="utf-8")

    # list-ideas happy path + fail-open empty path
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/board/cards"
        assert request.url.params["status"] == "ideas"
        assert request.url.params["lane"] == "LOCAL"
        return httpx.Response(
            200,
            json={
                "cards": [
                    {"id": card_id, "short_id": "WK-1234", "title": "Idea A", "priority": 120}
                ]
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        rc_ideas = board_stage.main(
            ["list-ideas", "--lane", "LOCAL"],
            env={"PRINCIPAL_GATEWAY_TOKEN": "tok"},
            client=client,
        )
    finally:
        client.close()
    assert rc_ideas == 0
    ideas_out = capsys.readouterr().out
    assert "WK-1234" in ideas_out and "Idea A" in ideas_out

    # Fail-open when token missing
    rc_no_tok = board_stage.main(["list-ideas", "--lane", "LOCAL"], env={})
    assert rc_no_tok == 0
    assert capsys.readouterr().out == ""


def test_bin_board_stage_launcher_help() -> None:
    proc = subprocess.run(
        [str(REPO_ROOT / "bin" / "board-stage"), "--help"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert "authorize" in proc.stdout
    assert "verify-deterministic" in proc.stdout
    assert "verify-audit" in proc.stdout


def test_verify_empty_diff_and_failing_tests_hard_cap_goal_status_fail(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_dir = tmp_path / "repo"
    base_sha = _init_git_repo(repo_dir)
    card_id = new_work_card_id()
    work_root = tmp_path / "cloud" / card_id
    wt_dir = work_root / "worktree"
    plan_id = "PL-01945a2b-3333-7aaa-8bbb-00000011c0de"
    (work_root / "plans").mkdir(parents=True, exist_ok=True)
    (work_root / "plans" / f"{plan_id}.json").write_text(
        json.dumps(
            {
                "plan_id": plan_id,
                "card_id": card_id,
                "goal": "Modify app.txt",
                "acceptance_criteria": ["app.txt has changes"],
                "test_commands": ["true"],
                "risk_level": "low",
                "files_to_touch": ["app.txt"],
            }
        ),
        encoding="utf-8",
    )
    subprocess.run(
        [
            "git",
            "-C",
            str(repo_dir),
            "worktree",
            "add",
            "-b",
            f"mypai/board/{short_handle(card_id)}",
            str(wt_dir),
            base_sha,
        ],
        check=True,
        capture_output=True,
    )

    card_file = tmp_path / "card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Empty diff coding card",
                "lane": "CLOUD",
                "runner": "omp-cloud",
                "repo_path": str(repo_dir),
                "base_commit_sha": base_sha,
                "build_commit_sha": base_sha,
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
        'printf "<!doctype html><body>empty</body>\\n" > "$out"\n',
    )
    # Audit LLM falsely claims PASS despite empty diff / test_status == "fail"
    fake_llm_overoptimistic = _make_executable(
        tmp_path / "fake-llm-pass",
        "#!/usr/bin/env bash\n"
        "cat >/dev/null\n"
        'printf \'%s\\n\' \'{"parsed":{"goal_status":"pass","summary":"Looks good","criteria":[{"criterion":"app.txt has changes","verdict":"PASS","evidence":"trust me"}],"notes":[]}}\'\n',
    )
    env = {
        **os.environ,
        "MYPAI_RENDER_DIFF_BIN": str(fake_render),
        "MYPAI_LLM_CALL_BIN": str(fake_llm_overoptimistic),
    }

    rc_det = board_stage.main(
        [
            "verify-deterministic",
            "--card-id",
            card_id,
            "--lane",
            "CLOUD",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_id,
            "--attempt-no",
            "1",
            "--base-sha",
            base_sha,
            "--build-sha",
            base_sha,
            "--card-json",
            str(card_file),
        ],
        env=env,
    )
    assert rc_det == 0
    det_out = json.loads(capsys.readouterr().out)
    assert det_out["files_changed"] == 0
    assert det_out["test_status"] == "fail"
    assert any(
        "non-empty diff check" in c["command"] and c["exit_code"] == 1 for c in det_out["commands"]
    )

    payload_out = tmp_path / "verify-payload.json"
    rc_aud = board_stage.main(
        [
            "verify-audit",
            "--card-id",
            card_id,
            "--lane",
            "CLOUD",
            "--runner",
            "omp-cloud",
            "--llm-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_id,
            "--attempt-no",
            "1",
            "--evidence-dir",
            det_out["evidence_dir"],
            "--build-sha",
            base_sha,
            "--card-json",
            str(card_file),
            "--output-payload",
            str(payload_out),
        ],
        env=env,
    )
    assert rc_aud == 0
    capsys.readouterr()
    aud = json.loads(payload_out.read_text(encoding="utf-8"))
    assert aud["test_status"] == "fail"
    assert aud["goal_status"] == "fail"
    assert aud["summary_json"]["audit_llm_lane"] == "LOCAL"
    assert any("hard-capped to 'fail'" in n for n in aud["summary_json"]["notes"])


def test_hybrid_local_plan_and_verify_for_cloud_card_and_local_privacy_guard(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    card_id = new_work_card_id()
    work_root = tmp_path / "cloud" / card_id
    card_file = tmp_path / "cloud-card.json"
    card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Hybrid cloud build card",
                "description": "Plan locally, build on cloud, verify locally",
                "lane": "CLOUD",
                "runner": "omp-cloud",
                "risk_level": "low",
            }
        ),
        encoding="utf-8",
    )
    llm_args_log = tmp_path / "llm-args.log"
    fake_llm = _make_executable(
        tmp_path / "fake-llm-record",
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{llm_args_log}"\n'
        "cat >/dev/null\n"
        'if [[ "$*" == *"workflow:plan-cloud"* ]]; then\n'
        '  printf \'%s\\n\' \'{"parsed":{"goal":"Implement feature","acceptance_criteria":["Criterion 1"],"test_commands":[],"risk_level":"low","files_to_touch":[]}}\'\n'
        "else\n"
        '  printf \'%s\\n\' \'{"parsed":{"goal_status":"pass","summary":"Verified locally","criteria":[{"criterion":"Criterion 1","verdict":"PASS","evidence":"confirmed"}],"notes":[]}}\'\n'
        "fi\n",
    )
    env = {**os.environ, "MYPAI_LLM_CALL_BIN": str(fake_llm)}

    # 1. CLOUD card with --llm-lane LOCAL uses llm-call --local
    plan_payload_path = tmp_path / "plan-payload.json"
    rc_plan = board_stage.main(
        [
            "plan",
            "--card-id",
            card_id,
            "--lane",
            "CLOUD",
            "--runner",
            "omp-cloud",
            "--llm-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--card-json",
            str(card_file),
            "--output-payload",
            str(plan_payload_path),
        ],
        env=env,
    )
    assert rc_plan == 0
    capsys.readouterr()
    plan_payload = json.loads(plan_payload_path.read_text(encoding="utf-8"))
    saved_plan = json.loads(Path(plan_payload["plan_path"]).read_text(encoding="utf-8"))
    assert saved_plan["lane"] == "CLOUD"
    assert saved_plan["runner"] == "omp-cloud"
    assert saved_plan["plan_llm_lane"] == "LOCAL"

    # Prepare passing deterministic evidence for verify-audit
    ev_dir = work_root / "evidence" / "1"
    ev_dir.mkdir(parents=True, exist_ok=True)
    (ev_dir / "changes.patch").write_text("", encoding="utf-8")
    (ev_dir / "test-evidence.json").write_text(
        json.dumps(
            {
                "test_status": "none",
                "commands": [],
                "files_changed": 0,
                "insertions": 0,
                "deletions": 0,
                "diff_html_path": str(ev_dir / "diff.html"),
                "patch_path": str(ev_dir / "changes.patch"),
            }
        ),
        encoding="utf-8",
    )
    rc_aud = board_stage.main(
        [
            "verify-audit",
            "--card-id",
            card_id,
            "--lane",
            "CLOUD",
            "--runner",
            "omp-cloud",
            "--llm-lane",
            "LOCAL",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_payload["plan_id"],
            "--attempt-no",
            "1",
            "--evidence-dir",
            str(ev_dir),
            "--card-json",
            str(card_file),
        ],
        env=env,
    )
    assert rc_aud == 0
    aud_out = json.loads(capsys.readouterr().out)
    assert aud_out["goal_status"] == "pass"
    assert aud_out["summary_json"]["audit_llm_lane"] == "LOCAL"

    logged_calls = llm_args_log.read_text(encoding="utf-8").splitlines()
    assert len(logged_calls) == 2
    assert all("--local" in line and "--cloud" not in line for line in logged_calls)

    # 2. LOCAL card MUST fail closed if --llm-lane CLOUD is ever passed
    local_card_file = tmp_path / "local-card.json"
    local_card_file.write_text(
        json.dumps(
            {
                "id": card_id,
                "title": "Private local card",
                "description": "Private LifeOS data",
                "lane": "LOCAL",
                "runner": "lifeos-local",
            }
        ),
        encoding="utf-8",
    )
    rc_refuse_plan = board_stage.main(
        [
            "plan",
            "--card-id",
            card_id,
            "--lane",
            "LOCAL",
            "--llm-lane",
            "CLOUD",
            "--work-root",
            str(work_root),
            "--card-json",
            str(local_card_file),
        ],
        env=env,
    )
    assert rc_refuse_plan == 1
    assert "Refusing --llm-lane CLOUD" in capsys.readouterr().err

    rc_refuse_audit = board_stage.main(
        [
            "verify-audit",
            "--card-id",
            card_id,
            "--lane",
            "LOCAL",
            "--llm-lane",
            "CLOUD",
            "--work-root",
            str(work_root),
            "--plan-id",
            plan_payload["plan_id"],
            "--attempt-no",
            "1",
            "--evidence-dir",
            str(ev_dir),
            "--card-json",
            str(local_card_file),
        ],
        env=env,
    )
    assert rc_refuse_audit == 1
    assert "Refusing --llm-lane CLOUD" in capsys.readouterr().err
