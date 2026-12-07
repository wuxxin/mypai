"""Unit tests for atomic LifeOS state & observability log pruner (src/mypai/maintenance/prune.py)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

from mypai.maintenance.prune import prune_artifact_dir, prune_lifeos_state, trim_jsonl_file


def test_trim_jsonl_file_keeps_valid_tail_lines(tmp_path: Path) -> None:
    log_file = tmp_path / "memory-health.jsonl"
    lines = [json.dumps({"i": i, "payload": "x" * 80}) + "\n" for i in range(100)]
    log_file.write_text("".join(lines), encoding="utf-8")
    before = log_file.stat().st_size

    # Dry run does not mutate disk
    dry = trim_jsonl_file(log_file, max_bytes=1024, dry_run=True)
    assert dry is not None
    assert dry.before_bytes == before
    assert dry.after_bytes <= 1024
    assert log_file.stat().st_size == before

    # Live trim replaces atomically and preserves valid JSONL on every line
    act = trim_jsonl_file(log_file, max_bytes=1024, dry_run=False)
    assert act is not None
    retained = log_file.read_text(encoding="utf-8").splitlines()
    assert len(retained) > 0
    assert log_file.stat().st_size <= 1024
    parsed = [json.loads(line) for line in retained]
    assert parsed[-1]["i"] == 99


def test_prune_artifact_dir_respects_age_and_max_entries(tmp_path: Path) -> None:
    art = tmp_path / "artifacts"
    art.mkdir()
    now = time.time()

    # 2 expired dirs (>14d) + 5 recent dirs; max_entries=3 -> should keep newest 3
    for idx in range(7):
        d = art / f"run-{idx}"
        d.mkdir()
        (d / "out.txt").write_text("hello world", encoding="utf-8")
        age_days = 20 - idx if idx < 2 else (6 - idx)
        ts = now - age_days * 86400.0
        os.utime(d, (ts, ts))

    act = prune_artifact_dir(art, max_age_days=14.0, max_entries=3, now_ts=now)
    assert act is not None
    assert act.removed_items == 4
    survivors = sorted(p.name for p in art.iterdir())
    assert survivors == ["run-4", "run-5", "run-6"]


def test_prune_lifeos_state_end_to_end(tmp_path: Path) -> None:
    wf = tmp_path / "USER" / "MEMORY" / "STATE" / "workflows"
    obs = tmp_path / "USER" / "MEMORY" / "OBSERVABILITY"
    (wf / "artifacts").mkdir(parents=True)
    obs.mkdir(parents=True)

    (wf / "runs.jsonl").write_text(
        "".join(json.dumps({"run": i}) + "\n" for i in range(400)), encoding="utf-8"
    )
    (obs / "memory-health.jsonl").write_text(
        "".join(json.dumps({"m": i, "pad": "a" * 64}) + "\n" for i in range(300)), encoding="utf-8"
    )

    report = prune_lifeos_state(
        tmp_path,
        workflow_runs_max_bytes=1024,
        observability_max_bytes=2048,
        dry_run=False,
    )
    assert report["ok"] is True
    assert report["actions_count"] == 2
    assert report["reclaimed_bytes"] > 0
    assert (wf / "runs.jsonl").stat().st_size <= 1024
    assert (obs / "memory-health.jsonl").stat().st_size <= 2048
