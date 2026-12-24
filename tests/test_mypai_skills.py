"""Validation tests for MyPAI agent skills, prompts, and privacy boundaries."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent

SHARED_SKILLS_DIR = REPO_ROOT / "skills"
OMP_SKILLS_DIR = REPO_ROOT / "omp" / "agent" / "skills"
GEMINI_SKILLS_DIR = REPO_ROOT / "gemini" / "config" / "skills"

LOCAL_ONLY_SKILLS: tuple[str, ...] = ("local-pim", "chat-history-recall")
SHARED_MYPAI_SKILLS: tuple[str, ...] = ("mypai", "sandbox-ctl")

MYPAI_OWNED_DOCS: tuple[Path, ...] = (
    SHARED_SKILLS_DIR / "mypai" / "SKILL.md",
    SHARED_SKILLS_DIR / "sandbox-ctl" / "SKILL.md",
    OMP_SKILLS_DIR / "local-pim" / "SKILL.md",
    OMP_SKILLS_DIR / "chat-history-recall" / "SKILL.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "principal-chat.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "lifeos-ops.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "judges" / "policy-judge.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "judges" / "review-judge.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "session-summary.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "voice-assistant.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "dictation-cleanup.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "board-privacy-classifier.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "board-planner.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "board-verifier.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "signal-harvester.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "media-briefing.md",
    REPO_ROOT / "omp" / "agent" / "LIFEOS_OMP_APPEND_SYSTEM.md",
    REPO_ROOT / "omp" / "agent" / "WATCHDOG.md",
    REPO_ROOT / "gemini" / "GEMINI.md",
)

BANNED_RETIRED_TOKENS: tuple[str, ...] = (
    ":20889",
    "signal-cli-rest-api",
    "hybrid-coding",
    "/v1/notifications",
    "/v1/deferred",
    "agents-shared",
    "principal_notify",
    "principal_start_conversation",
    "`local`/`cloud` queues",
)

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n(.*)\Z", re.DOTALL)
_SKILL_URI_RE = re.compile(r"skill://([a-zA-Z0-9_-]+)")


def _all_skill_files() -> list[Path]:
    files: list[Path] = []
    for root in (SHARED_SKILLS_DIR, OMP_SKILLS_DIR, GEMINI_SKILLS_DIR):
        if root.is_dir():
            files.extend(sorted(root.glob("*/SKILL.md")))
    return files


def _parse_skill_frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(text)
    assert match is not None, f"{path.relative_to(REPO_ROOT)} is missing valid YAML frontmatter"
    parsed = yaml.safe_load(match.group(1))
    assert isinstance(parsed, dict), f"{path.relative_to(REPO_ROOT)} frontmatter must be a mapping"
    return parsed, match.group(2).strip()


def _known_skill_names() -> set[str]:
    names: set[str] = set()
    for skill_md in _all_skill_files():
        meta, _ = _parse_skill_frontmatter(skill_md)
        names.add(skill_md.parent.name.lower())
        raw_name = meta.get("name")
        if isinstance(raw_name, str) and raw_name.strip():
            names.add(raw_name.strip().lower())
    return names


@pytest.mark.parametrize(
    "skill_path",
    _all_skill_files(),
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_all_skills_have_valid_frontmatter_and_body(skill_path: Path) -> None:
    """Every SKILL.md under shared, omp, or gemini must have valid YAML name/description and body."""
    meta, body = _parse_skill_frontmatter(skill_path)

    name = meta.get("name")
    assert isinstance(name, str) and name.strip(), f"{skill_path}: missing non-empty name"
    assert name.strip().lower() == skill_path.parent.name.lower(), (
        f"{skill_path}: frontmatter name '{name}' does not match directory '{skill_path.parent.name}'"
    )

    desc = meta.get("description")
    assert isinstance(desc, str) and len(desc.strip()) >= 20, (
        f"{skill_path}: description must be a non-empty string (>= 20 chars)"
    )
    assert len(body) >= 50, f"{skill_path}: body is unexpectedly short"


def test_required_mypai_skills_exist_in_correct_scopes() -> None:
    """Verify canonical shared and local-only MyPAI skills exist with strict privacy placement."""
    for name in SHARED_MYPAI_SKILLS:
        assert (SHARED_SKILLS_DIR / name / "SKILL.md").is_file(), (
            f"Missing shared skill skills/{name}/SKILL.md"
        )

    for name in LOCAL_ONLY_SKILLS:
        assert (OMP_SKILLS_DIR / name / "SKILL.md").is_file(), (
            f"Missing local-only skill omp/agent/skills/{name}/SKILL.md"
        )
        assert not (SHARED_SKILLS_DIR / name).exists(), (
            f"Privacy violation: local-only skill '{name}' MUST NOT live under shared skills/"
        )
        assert not (GEMINI_SKILLS_DIR / name).exists(), (
            f"Privacy violation: local-only skill '{name}' MUST NOT live under gemini/config/skills/"
        )


def test_mypai_manifest_skill_deployment_preserves_privacy_split() -> None:
    """Verify mypai.yml copies shared skills to both harnesses and omp/agent/skills only to omp."""
    manifest = yaml.safe_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    install_hooks = "\n".join(manifest["hooks"]["install"])
    assert '"$HOME/.omp/agent" "$HOME/.gemini/config"' in install_hooks
    assert 'omp/agent/$d"; dst="$HOME/.omp/agent/$d"' in install_hooks


@pytest.mark.parametrize(
    "doc_path",
    MYPAI_OWNED_DOCS,
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_zero_banned_or_retired_references(doc_path: Path) -> None:
    """MyPAI skills and agent prompts must contain zero retired endpoints, tools, or legacy queues."""
    assert doc_path.is_file(), f"Missing expected doc: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    lower = text.lower()
    for token in BANNED_RETIRED_TOKENS:
        assert token.lower() not in lower, (
            f"{doc_path.relative_to(REPO_ROOT)} contains retired reference '{token}'"
        )


@pytest.mark.parametrize(
    "doc_path",
    MYPAI_OWNED_DOCS,
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_skill_uri_references_resolve(doc_path: Path) -> None:
    """Every skill://<name> reference in owned skills/prompts must point to an existing skill."""
    known = _known_skill_names()
    text = doc_path.read_text(encoding="utf-8")
    for ref in _SKILL_URI_RE.findall(text):
        assert ref.lower() in known, (
            f"{doc_path.relative_to(REPO_ROOT)} references unknown skill://{ref}"
        )


def test_mypai_skill_operational_contracts() -> None:
    """skills/mypai/SKILL.md covers ports, Gateway ops, MCP spine, CLIs, Mood Review, and privacy."""
    text = (SHARED_SKILLS_DIR / "mypai" / "SKILL.md").read_text(encoding="utf-8")
    required_snippets = (
        "22085",
        "21080",
        "20080",
        "20081",
        "20082",
        "20083",
        "20090",
        "20095",
        "22080",
        "31337",
        "20888",
        "/v1/system/upgrade",
        "/v1/system/restart",
        "X-MyPAI-Peers-Role: admin",
        "/v1/overview",
        "/v1/attention",
        "/v1/devices",
        "/v1/board",
        "/v1/mood/reviews/trigger",
        "callback.token",
        "403",
        "/mood",
        "#/mood",
        "mypai-attention --mood",
        "agy-telemetry-hook",
        "principal-mcp",
        "peers-mcp",
        "workflow-mcp",
        "local-tools-mcp",
        "dagu_watch",
        "extract_document",
        "session:lifeos-ops",
        "skill://sandbox-ctl",
    )
    for snippet in required_snippets:
        assert snippet in text, f"skills/mypai/SKILL.md missing required contract '{snippet}'"


def test_sandbox_ctl_skill_v2_and_gateway_contracts() -> None:
    """skills/sandbox-ctl/SKILL.md covers v2 manifests, capabilities, ?kpxc://, and Gateway deploy."""
    text = (SHARED_SKILLS_DIR / "sandbox-ctl" / "SKILL.md").read_text(encoding="utf-8")
    required_snippets = (
        "SANDBOX_CAPS",
        "mypai.yml",
        "local-inference.yml",
        "signal.yml",
        "syncthing.yml",
        "?kpxc://",
        "persistent_home",
        "xdg_runtime",
        "audio",
        "network",
        "limit_memlock",
        "memory_max",
        "sandbox-ctl render",
        "/v1/system/upgrade",
        "X-MyPAI-Peers-Role: admin",
    )
    for snippet in required_snippets:
        assert snippet in text, f"skills/sandbox-ctl/SKILL.md missing required contract '{snippet}'"


def test_local_pim_and_chat_history_recall_contracts() -> None:
    """Verify local-only skills match current local-pim, PimSnapshotReader, and chat history API."""
    pim_text = (OMP_SKILLS_DIR / "local-pim" / "SKILL.md").read_text(encoding="utf-8")
    for snippet in (
        "$LIFEOS_CWD/PIM/state/latest.json",
        "PimSnapshotReader",
        "/ui/pim",
        "/v1/pim/summary",
        "?kpxc://",
        "--seen",
        "--preview",
        "read_only",
        "pim-sync-local.yaml",
    ):
        assert snippet in pim_text, f"local-pim/SKILL.md missing '{snippet}'"

    recall_text = (OMP_SKILLS_DIR / "chat-history-recall" / "SKILL.md").read_text(encoding="utf-8")
    for snippet in (
        "/v1/chat/turns",
        "session_id",
        "before_id",
        "next_before_id",
        "previous_session_file",
    ):
        assert snippet in recall_text, f"chat-history-recall/SKILL.md missing '{snippet}'"


def test_agent_prompts_and_gemini_contract_alignment() -> None:
    """Verify principal-chat, lifeos-ops, peer-controller, and GEMINI.md reflect Phase 15/16 contracts."""
    pc_text = (REPO_ROOT / "omp" / "agent" / "prompts" / "principal-chat.md").read_text(
        encoding="utf-8"
    )
    for snippet in ("/mood", "#/mood", "dagu_watch", "extract_document", "[peer:<caller>]", "120s"):
        assert snippet in pc_text, f"principal-chat.md missing '{snippet}'"

    ops_text = (REPO_ROOT / "omp" / "agent" / "prompts" / "lifeos-ops.md").read_text(
        encoding="utf-8"
    )
    for snippet in (
        "[peer:<caller>]",
        "peer-controller",
        "local-pim",
        "latest.json",
        "PREFERENCES.md",
        "settings.user.json",
        "MoodProtocol.md",
        "/v1/system/",
    ):
        assert snippet in ops_text, f"lifeos-ops.md missing '{snippet}'"

    # Unified Phase 17 judge prompts must stay in lockstep with DecisionAction literals
    expected_decisions = (
        "approve",
        "revise",
        "deny",
        "escalate_human",
        "escalate_high_risk",
    )
    for judge_name in ("policy-judge.md", "review-judge.md"):
        judge_text = (REPO_ROOT / "omp" / "agent" / "prompts" / "judges" / judge_name).read_text(
            encoding="utf-8"
        )
        for decision in expected_decisions:
            assert decision in judge_text, f"{judge_name} missing DecisionAction '{decision}'"

    # config/gateway.yml decisions.judges must point to existing judge prompts
    gw_cfg = yaml.safe_load((REPO_ROOT / "config" / "gateway.yml").read_text(encoding="utf-8"))
    for judge_id, spec in gw_cfg["decisions"]["judges"].items():
        rel_name = Path(spec["prompt_file"]).name
        assert (REPO_ROOT / "omp" / "agent" / "prompts" / "judges" / rel_name).is_file(), (
            f"decisions.judges.{judge_id} references missing prompt {rel_name}"
        )

    gemini_text = (REPO_ROOT / "gemini" / "GEMINI.md").read_text(encoding="utf-8")
    for snippet in (
        "dagu_watch",
        "extract_document",
        "cron-local",
        "exec-local",
        "plan-cloud",
        "session:lifeos-ops",
        "/v1/mood",
        "403",
        "agy-telemetry-hook",
        "/v1/system/",
        "skill://mypai",
        "skill://sandbox-ctl",
    ):
        assert snippet in gemini_text, f"gemini/GEMINI.md missing '{snippet}'"
