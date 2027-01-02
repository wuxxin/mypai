"""Validation tests for MyPAI agent skills, prompts, and privacy boundaries."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]

SHARED_SKILLS_DIR = REPO_ROOT / "skills"
OMP_SKILLS_DIR = REPO_ROOT / "omp" / "agent" / "skills"
GEMINI_SKILLS_DIR = REPO_ROOT / "gemini" / "config" / "skills"

LOCAL_ONLY_SKILLS: tuple[str, ...] = ("local-pim", "chat-history-recall")
SHARED_MYPAI_SKILLS: tuple[str, ...] = ("mypai", "sandbox-ctl")

MYPAI_OWNED_DOCS: tuple[Path, ...] = (
    SHARED_SKILLS_DIR / "mypai" / "SKILL.md",
    SHARED_SKILLS_DIR / "mypai" / "references" / "http-api.md",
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
    REPO_ROOT / "omp" / "agent" / "prompts" / "board-dedup.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "morning-brief.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "evening-review.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "signal-harvester.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "media-briefing.md",
    REPO_ROOT / "omp" / "agent" / "APPEND_SYSTEM.md",
    REPO_ROOT / "omp" / "agent" / "LIFEOS_OMP_APPEND_SYSTEM.md",
    REPO_ROOT / "omp" / "agent" / "agents" / "orchestrator.md",
    REPO_ROOT / "omp" / "agent" / "agents" / "reviewer.md",
    REPO_ROOT / "omp" / "agent" / "agents" / "security-reviewer.md",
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


PHASE18_OWNED_SKILLS: tuple[Path, ...] = (
    SHARED_SKILLS_DIR / "mypai" / "SKILL.md",
    SHARED_SKILLS_DIR / "mypai" / "references" / "http-api.md",
    SHARED_SKILLS_DIR / "sandbox-ctl" / "SKILL.md",
    OMP_SKILLS_DIR / "local-pim" / "SKILL.md",
)

PHASE18_RETIRED_SKILL_TOKENS: tuple[str, ...] = (
    "principal-mood",
    "/v1/mood",
    "MR-",
    "status_pad",
    "#/activity",
    "--mood",
    "mood review",
)


@pytest.mark.parametrize(
    "skill_doc",
    PHASE18_OWNED_SKILLS,
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_owned_skills_have_zero_retired_phase18_references(skill_doc: Path) -> None:
    """Phase 18 owned skills must purge retired Mood, StatusPad, and #/activity references."""
    assert skill_doc.is_file(), f"Missing skill doc: {skill_doc}"
    text = skill_doc.read_text(encoding="utf-8")
    lower = text.lower()
    for token in PHASE18_RETIRED_SKILL_TOKENS:
        assert token.lower() not in lower, (
            f"{skill_doc.relative_to(REPO_ROOT)} contains retired Phase 18 reference '{token}'"
        )


PHASE21_OWNED_SKILLS_AND_PROMPTS: tuple[Path, ...] = (
    SHARED_SKILLS_DIR / "mypai" / "SKILL.md",
    SHARED_SKILLS_DIR / "mypai" / "references" / "http-api.md",
    SHARED_SKILLS_DIR / "sandbox-ctl" / "SKILL.md",
    OMP_SKILLS_DIR / "local-pim" / "SKILL.md",
    OMP_SKILLS_DIR / "chat-history-recall" / "SKILL.md",
    REPO_ROOT / "gemini" / "GEMINI.md",
    REPO_ROOT / "omp" / "agent" / "APPEND_SYSTEM.md",
    REPO_ROOT / "omp" / "agent" / "LIFEOS_OMP_APPEND_SYSTEM.md",
    REPO_ROOT / "omp" / "agent" / "agents" / "orchestrator.md",
    REPO_ROOT / "omp" / "agent" / "agents" / "reviewer.md",
    REPO_ROOT / "omp" / "agent" / "agents" / "security-reviewer.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "principal-chat.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "lifeos-ops.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "morning-brief.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "evening-review.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "board-verifier.md",
    REPO_ROOT / "omp" / "agent" / "prompts" / "board-dedup.md",
)

PHASE21_RETIRED_TOKENS: tuple[str, ...] = (
    "PRINCIPAL_GATEWAY_TOKEN",
    "X-MyPAI-Peers-Role",
    "callback.token",
    "principal-mcp",
    "peers-mcp",
    "workflow-mcp",
    "local-tools-mcp",
    "mypai-attention",
    "bin/principal-chat",
    "principal-chat --history",
    "claude-shim",
)


@pytest.mark.parametrize(
    "doc_path",
    PHASE21_OWNED_SKILLS_AND_PROMPTS,
    ids=lambda p: str(p.relative_to(REPO_ROOT)),
)
def test_phase21_skills_and_prompts_purge_retired_auth_mcp_and_cli_tokens(doc_path: Path) -> None:
    """Live-deployed Phase 21 skills & prompts must contain zero retired auth, 4-MCP, or CLI tokens."""
    assert doc_path.is_file(), f"Missing doc: {doc_path}"
    text = doc_path.read_text(encoding="utf-8")
    for token in PHASE21_RETIRED_TOKENS:
        assert token not in text, (
            f"{doc_path.relative_to(REPO_ROOT)} still contains retired Phase 21 token '{token}'"
        )


def test_mypai_skill_operational_contracts() -> None:
    """skills/mypai/SKILL.md leads with the unified mypai MCP server and links references/http-api.md."""
    skill_path = SHARED_SKILLS_DIR / "mypai" / "SKILL.md"
    http_ref_path = SHARED_SKILLS_DIR / "mypai" / "references" / "http-api.md"
    text = skill_path.read_text(encoding="utf-8")

    # MCP-first ordering: Section 1 unified MCP must precede Architecture/Ports and Daily CLIs
    mcp_heading_pos = text.find("## 1. Unified Role-Gated MCP Server")
    arch_heading_pos = text.find("## 2. Architecture, Ports, UX & Daily CLIs")
    cli_heading_pos = text.find("### Daily & Workflow CLIs")
    assert mcp_heading_pos != -1, "skills/mypai/SKILL.md missing Section 1 Unified MCP heading"
    assert arch_heading_pos != -1, "skills/mypai/SKILL.md missing Section 2 Architecture heading"
    assert cli_heading_pos != -1, "skills/mypai/SKILL.md missing Daily & Workflow CLIs section"
    assert mcp_heading_pos < arch_heading_pos < cli_heading_pos, (
        "skills/mypai/SKILL.md must present the unified mypai MCP server before Architecture and CLIs"
    )
    mcp_bin_pos = text.find("bin/mypai-mcp")
    assert mcp_bin_pos != -1 and mcp_bin_pos < arch_heading_pos, (
        "skills/mypai/SKILL.md must list 'bin/mypai-mcp' inside Section 1 before Architecture"
    )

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
        "MYPAI_GATEWAY_TOKEN",
        "token:admin",
        "token:desktop-bridge",
        "--only-mcp=mypai",
        "AGY_EPHEMERAL=1",
        "mypai-console",
        "mypai@mypai",
        "sandbox-ctl run --secret",
        "gateway_system_upgrade",
        "gateway_system_restart",
        "desktop_play_sound",
        "desktop_mpris",
        "desktop_banner",
        "privileged_run",
        "board_action",
        "dagu_watch",
        "extract_document",
        "session:lifeos-ops",
        "session:agy-ops",
        "403",
        "#/chat",
        "#/sessions",
        "auto | desktop | mobile | dnd",
        "/v1/presence/routing",
        "/ui/presence/routing",
        "org.mypai.DesktopBridge",
        "Ctrl + Alt + Space",
        "/v1/audio/dictations",
        "/ui/sessions/live/dagu/",
        "/ui/sessions/live/rpc/",
        "/pulse/*",
        "/dagu/*",
        "/update",
        "/approve",
        "/askme",
        "/wish",
        "/bio",
        "/friction",
        "hillclimb-local",
        "board-dedup-triage",
        "25 canonical DAGs",
        "bench_pipeline_cost.py",
        "Milestone 21",
        "agy-hook",
        "references/http-api.md",
        "skill://sandbox-ctl",
    )
    for snippet in required_snippets:
        assert snippet in text, f"skills/mypai/SKILL.md missing required contract '{snippet}'"

    # Every tool in ALL_MCP_TOOLS (47 tools) must be documented in skills/mypai/SKILL.md
    from mypai.gateway.role_auth import ALL_MCP_TOOLS

    assert len(ALL_MCP_TOOLS) == 47
    for tool_name in ALL_MCP_TOOLS:
        assert tool_name in text, f"skills/mypai/SKILL.md missing unified MCP tool '{tool_name}'"

    # On-demand HTTP API reference must exist and carry raw /v1/* curl & payload details
    assert http_ref_path.is_file(), "Missing skills/mypai/references/http-api.md"
    http_text = http_ref_path.read_text(encoding="utf-8")
    for snippet in (
        "../SKILL.md",
        "MYPAI_GATEWAY_TOKEN",
        "token:admin",
        "token:desktop-bridge",
        "/v1/mcp/capabilities",
        "/v1/peers/",
        "/v1/media/desktop-sound",
        "/v1/media/desktop-banner",
        "/v1/media/mpris",
        "/v1/workflows/",
        "/v1/privileged/run",
        "/v1/chat/starters",
        "/v1/biofeedback/checkin",
        "/v1/system/upgrade",
        "/v1/system/restart",
        "/v1/overview",
        "/v1/attention",
        "/v1/devices",
        "/v1/board/cards",
        "/v1/presence/routing",
        "/ui/presence/routing",
        "/v1/telemetry/turns",
        "/ui/telemetry/turns/{call_id}/requests",
        "/ui/telemetry/weekly",
        "/ui/sessions/live/dagu/{dag_name}/{run_id}",
        "/ui/sessions/live/rpc/{session_name}",
        "/ui/sessions/abort",
        "/ui/host/media",
        "/ui/preferences",
        "/pulse/*",
        "/dagu/*",
        "/v1/usage/weekly",
        "/v1/usage/requests",
        "/v1/usage/audit",
        "/v1/audio/dictations",
    ):
        assert snippet in http_text, (
            f"skills/mypai/references/http-api.md missing required endpoint '{snippet}'"
        )


def test_mcp_configs_stay_on_canonical_single_mypai_server() -> None:
    """Both Antigravity and omp MCP configs use the single unified role-gated `mypai` MCP server."""
    gemini_mcp = json.loads(
        (REPO_ROOT / "gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8")
    )
    omp_mcp = json.loads((REPO_ROOT / "omp" / "agent" / "mcp.json").read_text(encoding="utf-8"))
    expected = {"mypai"}
    assert set(gemini_mcp["mcpServers"].keys()) == expected
    assert set(omp_mcp["mcpServers"].keys()) == expected
    assert gemini_mcp["mcpServers"]["mypai"]["command"] == "mypai-mcp"
    assert omp_mcp["mcpServers"]["mypai"]["command"] == "mypai-mcp"
    assert "figcraft" not in omp_mcp["mcpServers"]


def test_sandbox_ctl_skill_v2_and_gateway_contracts() -> None:
    """skills/sandbox-ctl/SKILL.md covers v2 manifests, capabilities, ?kpxc://, run --secret, and Gateway deploy."""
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
        "sandbox-ctl run --secret",
        "sandbox-ctl secret add",
        "sandbox-ctl secret get",
        "--generate",
        "DAGU_AUTH_BASIC_",
        "MYPAI_TOKEN_ADMIN",
        "MYPAI_TOKEN_DESKTOP_BRIDGE",
        "MYPAI_GATEWAY_TOKEN",
        "token:admin",
        "/v1/system/upgrade",
    )
    for snippet in required_snippets:
        assert snippet in text, f"skills/sandbox-ctl/SKILL.md missing required contract '{snippet}'"


def test_local_pim_and_chat_history_recall_contracts() -> None:
    """Verify local-only skills match current Gateway sole PIM vault (`mypai pim`) and chat history API."""
    pim_text = (OMP_SKILLS_DIR / "local-pim" / "SKILL.md").read_text(encoding="utf-8")
    for snippet in (
        "mypai pim",
        "PimService",
        "/ui/pim",
        "/v1/pim/summary",
        "?kpxc://",
        "config/gateway.yml",
        "pim-sync-local.yaml",
        "build_ritual_pim_context()",
    ):
        assert snippet in pim_text, f"local-pim/SKILL.md missing '{snippet}'"
    for retired in ("himalaya.toml", "pimsync.conf", "khal.conf", "khard.conf"):
        assert retired not in pim_text, f"local-pim/SKILL.md still cites retired '{retired}'"

    recall_text = (OMP_SKILLS_DIR / "chat-history-recall" / "SKILL.md").read_text(encoding="utf-8")
    for snippet in (
        "/v1/chat/turns",
        "session_id",
        "before_id",
        "next_before_id",
        "previous_session_file",
        "webui",
        "console",
        "signal",
    ):
        assert snippet in recall_text, f"chat-history-recall/SKILL.md missing '{snippet}'"


def test_agent_prompts_and_gemini_contract_alignment() -> None:
    """Verify principal-chat, lifeos-ops, peer-controller, and GEMINI.md reflect Phase 15/16 contracts."""
    pc_text = (REPO_ROOT / "omp" / "agent" / "prompts" / "principal-chat.md").read_text(
        encoding="utf-8"
    )
    for snippet in (
        "/ui#/sessions",
        "dagu_watch",
        "extract_document",
        "[peer:<caller>]",
        "120s",
        "<gateway-context>",
        "desktop_mpris",
        "desktop_play_sound",
        "privileged_run",
        "/update",
        "/approve",
        "/askme",
        "/wish",
        "/bio",
        "/friction",
    ):
        assert snippet in pc_text, f"principal-chat.md missing '{snippet}'"
    for retired in ("/mood", "#/mood", "--mood", "Zero-LLM Hybrid Mood Review"):
        assert retired not in pc_text, f"principal-chat.md still mentions retired '{retired}'"

    for ritual_name in ("morning-brief.md", "evening-review.md"):
        ritual_text = (REPO_ROOT / "omp" / "agent" / "prompts" / ritual_name).read_text(
            encoding="utf-8"
        )
        for snippet in ("POST /v1/chat/starters", "build_ritual_pim_context()"):
            assert snippet in ritual_text, f"{ritual_name} missing '{snippet}'"

    verifier_text = (REPO_ROOT / "omp" / "agent" / "prompts" / "board-verifier.md").read_text(
        encoding="utf-8"
    )
    for snippet in (
        "measured_keep",
        "STOP_REASONS",
        "plateau",
        "target",
        "budget",
        "abort",
        "reviewed",
    ):
        assert snippet in verifier_text, f"board-verifier.md missing '{snippet}'"

    for append_path in (
        REPO_ROOT / "omp" / "agent" / "APPEND_SYSTEM.md",
        REPO_ROOT / "omp" / "agent" / "LIFEOS_OMP_APPEND_SYSTEM.md",
    ):
        append_text = append_path.read_text(encoding="utf-8")
        for snippet in (
            "desktop_play_sound",
            "desktop_mpris",
            "privileged_run",
            "POST /v1/chat/starters",
            "OpenLoops",
            "WorkRedact",
            "hillclimb-local",
            "board-dedup-triage",
            "STOP_REASONS",
            "TranscriptSource.ts",
            "Inference.ts",
            "mypai-console",
        ):
            assert snippet in append_text, (
                f"{append_path.relative_to(REPO_ROOT)} missing '{snippet}'"
            )

    ops_text = (REPO_ROOT / "omp" / "agent" / "prompts" / "lifeos-ops.md").read_text(
        encoding="utf-8"
    )
    for snippet in (
        "[peer:<caller>]",
        "peer-controller",
        "mypai pim",
        "/v1/pim/*",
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
        "desktop_play_sound",
        "desktop_mpris",
        "privileged_run",
        "MYPAI_GATEWAY_TOKEN",
        "POST /v1/chat/starters",
        "sandbox-ctl run --secret",
        "/pulse/*",
        "/dagu/*",
        "cron-local",
        "exec-local",
        "plan-cloud",
        "session:lifeos-ops",
        "/v1/mood*",
        "retired",
        "/ui/sessions/live/*",
        "401",
        "agy-hook",
        "/v1/system/",
        "skill://mypai",
        "skill://sandbox-ctl",
    ):
        assert snippet in gemini_text, f"gemini/GEMINI.md missing '{snippet}'"
    assert "reject `PRINCIPAL_GATEWAY_TOKEN` with HTTP `403`" not in gemini_text
