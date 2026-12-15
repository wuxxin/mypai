"""Shared hermetic test fixtures for MyPAI unit tests."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _hermetic_prompts_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point MYPAI_PROMPTS_DIR at the repo's canonical prompts dir for offline/CI runs."""
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(REPO_ROOT / "omp" / "agent" / "prompts"))
