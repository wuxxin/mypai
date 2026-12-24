"""Hermetic unit tests for Phase 19 Track T4: BioFeedback.ts, BioFeedback skill, and ritual prompts."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from mypai.gateway.ui_surface import parse_ui_surface, validate_surface_submission

REPO_ROOT = Path(__file__).resolve().parents[2]
OVERLAY_ROOT = REPO_ROOT / "src" / "omp-lifeos-overlay"
BIOFEEDBACK_TS = OVERLAY_ROOT / "LIFEOS" / "TOOLS" / "BioFeedback.ts"
STATE_TS = OVERLAY_ROOT / "LIFEOS" / "TOOLS" / "State.ts"
BIOFEEDBACK_SKILL = OVERLAY_ROOT / "skills" / "BioFeedback" / "SKILL.md"
OVERLAY_CLI = OVERLAY_ROOT / "tools" / "lifeos-overlay.ts"
MORNING_PROMPT = REPO_ROOT / "omp" / "agent" / "prompts" / "morning-brief.md"
EVENING_PROMPT = REPO_ROOT / "omp" / "agent" / "prompts" / "evening-review.md"

BUN_BIN = shutil.which("bun")


def _require_bun() -> str:
    if not BUN_BIN:
        pytest.skip("bun binary not available")
    assert BUN_BIN is not None
    return BUN_BIN


def _run_bio(
    args: list[str],
    *,
    lifeos_cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    bun = _require_bun()
    env = os.environ.copy()
    env.pop("LIFEOS_STATE_DIR", None)
    env["LIFEOS_CWD"] = str(lifeos_cwd)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [bun, str(BIOFEEDBACK_TS), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _stage_state_tool(tmp_path: Path) -> Path:
    """Stage overlay State.ts alongside minimal Invariant & LifeosConfig stubs for hermetic runs."""
    tools_dir = tmp_path / "staged-tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    staged_state = tools_dir / "State.ts"
    shutil.copy2(STATE_TS, staged_state)
    (tools_dir / "Invariant.ts").write_text(
        "export class InvariantViolation extends Error {}\n"
        "export function invariant(cond: unknown, msg: string): asserts cond { "
        "if (!cond) throw new InvariantViolation(msg); }\n",
        encoding="utf-8",
    )
    (tools_dir / "LifeosConfig.ts").write_text(
        "export function loadLifeosConfig() { return { integrations: {} }; }\n",
        encoding="utf-8",
    )
    return staged_state


def test_canonical_43_body_parts_and_english_labels(tmp_path: Path) -> None:
    proc = _run_bio(["parts", "--json"], lifeos_cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    parts: list[dict[str, Any]] = json.loads(proc.stdout)
    assert len(parts) == 43

    ids = [p["id"] for p in parts]
    assert len(set(ids)) == 43
    front = [p for p in parts if p["side"] == "front"]
    back = [p for p in parts if p["side"] == "back"]
    assert len(front) == 23
    assert len(back) == 20

    for required_id in (
        "front_head",
        "back_neck",
        "back_upper_back_middle",
        "back_lower_back_middle",
        "front_left_shoulder",
        "back_right_calf",
    ):
        assert required_id in ids

    for item in parts:
        assert item["label"].strip()
        assert "Schmerz" not in item["label"]


def test_empty_state_distinguishes_no_entry_from_pain_free(tmp_path: Path) -> None:
    proc = _run_bio(["current", "--json"], lifeos_cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    snap = json.loads(proc.stdout)
    assert snap["day_start"] == "05:00"
    assert snap["last_body_at"] is None
    assert snap["pain_free_today"] is None
    assert snap["active_regions"] == []
    assert snap["pain_free_days_14d"] == 0
    assert snap["logged_days_14d"] == 0


def test_log_body_pain_free_pain_and_validation(tmp_path: Path) -> None:
    # 1. Explicit 0 Pain-Free
    p1 = _run_bio(
        ["log-body", "--pain-free", "--note", "feeling loose", "--source", "manual", "--json"],
        lifeos_cwd=tmp_path,
    )
    assert p1.returncode == 0, p1.stderr
    res1 = json.loads(p1.stdout)
    assert res1["ok"] is True
    assert res1["record"]["kind"] == "pain_free"
    assert res1["record"]["entries"] == []
    assert res1["record"]["note"] == "feeling loose"
    assert res1["current"]["pain_free_today"] is True
    assert res1["current"]["pain_free_days_14d"] == 1
    assert res1["current"]["logged_days_14d"] == 1

    state_dir = tmp_path / "USER" / "STATE"
    assert (state_dir / "body.jsonl").is_file()
    assert (state_dir / "body-current.json").is_file()

    # 2. Localized pain across multiple regions
    p2 = _run_bio(
        [
            "log-body",
            "--part",
            "back_neck",
            "--level",
            "2",
            "--entry",
            "back_lower_back_middle:4",
            "--note",
            "long desk day",
            "--source",
            "ui",
            "--json",
        ],
        lifeos_cwd=tmp_path,
    )
    assert p2.returncode == 0, p2.stderr
    res2 = json.loads(p2.stdout)
    assert res2["record"]["kind"] == "pain"
    assert res2["current"]["pain_free_today"] is False
    active = res2["current"]["active_regions"]
    assert len(active) == 2
    assert active[0]["body_part"] == "back_lower_back_middle"
    assert active[0]["level"] == 4
    assert active[0]["level_label"] == "Horrible"
    assert active[1]["body_part"] == "back_neck"
    assert active[1]["level"] == 2
    assert active[1]["level_label"] == "Uncomfortable"
    # Day had pain, so pain_free_days_14d drops back to 0 while logged_days_14d stays 1
    assert res2["current"]["pain_free_days_14d"] == 0
    assert res2["current"]["logged_days_14d"] == 1

    # 3. Validation failures
    bad_part = _run_bio(
        ["log-body", "--part", "unknown_elbow_99", "--level", "2"],
        lifeos_cwd=tmp_path,
    )
    assert bad_part.returncode != 0
    assert "Unknown body_part" in bad_part.stderr

    bad_level = _run_bio(
        ["log-body", "--part", "back_neck", "--level", "6"],
        lifeos_cwd=tmp_path,
    )
    assert bad_level.returncode != 0

    bad_combo = _run_bio(
        ["log-body", "--pain-free", "--part", "back_neck", "--level", "2"],
        lifeos_cwd=tmp_path,
    )
    assert bad_combo.returncode != 0


def test_welltrack_0500_day_boundary_and_export(tmp_path: Path) -> None:
    bun = _require_bun()
    # Verify 05:00 local boundary directly via imported welltrackDay()
    script = (
        f"import {{ welltrackDay }} from {json.dumps(str(BIOFEEDBACK_TS))};"
        "const before = welltrackDay(new Date(2026, 11, 24, 4, 59));"
        "const atBoundary = welltrackDay(new Date(2026, 11, 24, 5, 0));"
        "const evening = welltrackDay(new Date(2026, 11, 24, 23, 30));"
        "console.log(JSON.stringify({ before, atBoundary, evening }));"
    )
    proc = subprocess.run([bun, "-e", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    days = json.loads(proc.stdout)
    assert days == {
        "before": "2026-12-23",
        "atBoundary": "2026-12-24",
        "evening": "2026-12-24",
    }

    # Log entries across two days and verify lossless export-welltrack
    r1 = _run_bio(
        ["log-body", "--pain-free", "--day", "2026-12-23", "--ts", "2026-12-23T18:00:00.000Z"],
        lifeos_cwd=tmp_path,
    )
    assert r1.returncode == 0, r1.stderr
    r2 = _run_bio(
        [
            "log-body",
            "--entry",
            "front_head:1",
            "--entry",
            "back_upper_back_middle:3",
            "--day",
            "2026-12-24",
            "--ts",
            "2026-12-24T12:00:00.000Z",
            "--note",
            "mild tension",
        ],
        lifeos_cwd=tmp_path,
    )
    assert r2.returncode == 0, r2.stderr

    out_file = tmp_path / "welltrack-export.json"
    exp = _run_bio(["export-welltrack", "--output", str(out_file)], lifeos_cwd=tmp_path)
    assert exp.returncode == 0, exp.stderr
    data = json.loads(out_file.read_text(encoding="utf-8"))
    assert data["schema"] == "welltrack/1.0"
    assert data["day_start"] == "05:00"
    assert len(data["body_parts_catalog"]) == 43
    assert data["scale"]["0"] == {"en": "Pain-Free", "de": "Schmerz Frei"}
    assert data["scale"]["5"] == {"en": "Excruciating", "de": "Vernichtend"}
    assert [d["day"] for d in data["days"]] == ["2026-12-23", "2026-12-24"]
    assert data["days"][0]["pain_free"] is True
    assert data["days"][1]["max_level"] == 3
    assert len(data["records"]) == 2


def test_checkin_surface_validates_against_gateway_a2ui_schema(tmp_path: Path) -> None:
    proc = _run_bio(["checkin", "--print-surface", "--review", "morning"], lifeos_cwd=tmp_path)
    assert proc.returncode == 0, proc.stderr
    raw_surface = json.loads(proc.stdout)

    # Must strictly validate against Gateway's canonical a2ui/0.8 UiSurface model
    surface = parse_ui_surface(raw_surface)
    assert surface.version == "a2ui/0.8"
    assert surface.surface_id == "biofeedback-checkin-morning"

    # Validate realistic submission against Gateway's submission validator
    cleaned = validate_surface_submission(
        surface,
        action_id="submit",
        values={
            "mind_sc": "+2",
            "mind_e": "+1",
            "mind_m": "+2",
            "mind_au": "+1",
            "mind_se": "+2",
            "body_pain_free": False,
            "body_parts": ["back_neck", "back_lower_back_middle"],
            "body_level": "2",
            "note": "solid sleep, stiff neck",
        },
    )
    assert cleaned["mind_sc"] == "+2"
    assert cleaned["body_parts"] == ["back_neck", "back_lower_back_middle"]
    assert cleaned["body_level"] == "2"

    # Zero MUST be rejected on Mind choice groups
    with pytest.raises(ValueError, match="invalid option"):
        validate_surface_submission(surface, action_id="submit", values={"mind_e": "0"})

    # Mandatory English labels present in serialized surface
    serialized = json.dumps(raw_surface)
    for label in (
        "0 Pain-Free",
        "1 Mild",
        "2 Uncomfortable",
        "3 Severe",
        "4 Horrible",
        "5 Excruciating",
        "back_neck",
        "back_lower_back_middle",
    ):
        assert label in serialized


def test_checkin_delegates_mind_to_state_ts_and_logs_body(tmp_path: Path) -> None:
    staged_state = _stage_state_tool(tmp_path)

    # Create mock principal-ask executable returning structured A2UI form_answers
    mock_ask = tmp_path / "mock-principal-ask"
    mock_ask.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        "print(json.dumps({\n"
        '  "id": "AK-test",\n'
        '  "status": "answered",\n'
        '  "form_answers": {\n'
        '    "action_id": "submit",\n'
        '    "values": {\n'
        '      "mind_sc": "+2",\n'
        '      "mind_e": "+1",\n'
        '      "body_pain_free": False,\n'
        '      "body_parts": ["back_neck"],\n'
        '      "body_level": "2",\n'
        '      "note": "morning check"\n'
        "    }\n"
        "  }\n"
        "}))\n",
        encoding="utf-8",
    )
    mock_ask.chmod(mock_ask.stat().st_mode | stat.S_IXUSR)

    proc = _run_bio(
        [
            "checkin",
            "--source",
            "morning",
            "--review",
            "morning",
            "--ask-cmd",
            str(mock_ask),
        ],
        lifeos_cwd=tmp_path,
        extra_env={"LIFEOS_STATE_TOOL": str(staged_state)},
    )
    assert proc.returncode == 0, f"STDOUT={proc.stdout}\nSTDERR={proc.stderr}"
    result = json.loads(proc.stdout)
    assert result["ok"] is True
    assert result["skipped"] is False
    assert set(result["mind_logged"]) == {"SC+2", "E+1"}
    assert result["body_logged"]["kind"] == "pain"
    assert result["body_logged"]["entries"][0]["body_part"] == "back_neck"

    state_dir = tmp_path / "USER" / "STATE"
    # Mind log written strictly by State.ts (with signed scale marker + derived current.json)
    mind_lines = [
        json.loads(line)
        for line in (state_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert len(mind_lines) == 2
    assert {entry["dim"]: entry["value"] for entry in mind_lines} == {"SC": 2, "E": 1}
    assert all(entry.get("scale") == "signed" for entry in mind_lines)
    assert all(entry.get("note") == "morning check" for entry in mind_lines)
    assert (state_dir / "current.json").is_file()

    # Body log written to sibling body.jsonl + body-current.json
    body_current = json.loads((state_dir / "body-current.json").read_text(encoding="utf-8"))
    assert body_current["pain_free_today"] is False
    assert body_current["active_regions"][0]["body_part"] == "back_neck"
    assert body_current["active_regions"][0]["level"] == 2


def test_biofeedback_never_directly_opens_mind_state_files() -> None:
    """Static guard: BioFeedback.ts must delegate Mind writes strictly to State.ts."""
    source = BIOFEEDBACK_TS.read_text(encoding="utf-8")
    code_lines = [
        line for line in source.splitlines() if not line.lstrip().startswith(("//", "*", "/*"))
    ]
    code_only = "\n".join(code_lines)
    assert "log.jsonl" not in code_only
    assert '"current.json"' not in code_only
    assert "'current.json'" not in code_only


def test_skill_prompts_and_overlay_privacy_scan() -> None:
    assert BIOFEEDBACK_SKILL.is_file()
    skill_text = BIOFEEDBACK_SKILL.read_text(encoding="utf-8")
    assert "name: BioFeedback" in skill_text
    assert "0 Pain-Free" in skill_text
    assert "5 Excruciating" in skill_text
    assert "State.ts" in skill_text

    morning_text = MORNING_PROMPT.read_text(encoding="utf-8")
    for token in ("SC", "E", "AU", "SE", "BioFeedback.ts checkin"):
        assert token in morning_text

    evening_text = EVENING_PROMPT.read_text(encoding="utf-8")
    for token in ("@PsychToonsHQ", "BioFeedback.ts checkin", "0 Pain-Free", "5 Excruciating"):
        assert token in evening_text

    bun = _require_bun()
    scan = subprocess.run(
        [bun, str(OVERLAY_CLI), "--privacy-scan"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert scan.returncode == 0, f"Privacy scan failed:\n{scan.stdout}\n{scan.stderr}"
