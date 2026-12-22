"""Shared hermetic test fixtures for MyPAI unit tests."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _hermetic_test_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep offline/CI tests hermetic: repo prompts dir, telemetry off, + active venv bin on PATH."""
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(REPO_ROOT / "omp" / "agent" / "prompts"))
    monkeypatch.setenv("MYPAI_TELEMETRY_DISABLE", "1")
    venv_bin = str(Path(sys.executable).parent.absolute())
    cur_path = os.environ.get("PATH", "")
    parts = cur_path.split(os.pathsep) if cur_path else []
    if venv_bin not in parts:
        monkeypatch.setenv("PATH", f"{venv_bin}{os.pathsep}{cur_path}" if cur_path else venv_bin)
