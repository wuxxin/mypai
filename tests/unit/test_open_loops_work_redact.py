"""Unit tests for LifeOS OpenLoops fail-soft reader and WorkRedact write-boundary redactor."""

from __future__ import annotations

import json
from pathlib import Path

from mypai.gateway.board_schemas import BoardStageRoutes, StageRouteSpec
from mypai.gateway.open_loops import (
    MAX_OPEN_LOOPS_BYTES,
    build_open_loops_context,
    read_open_loops,
    resolve_open_loops_path,
    snapshot_to_context,
    summarize_open_loops,
)
from mypai.gateway.work_redact import (
    redact_card_fields,
    redact_text,
    should_redact_card,
    should_redact_scope,
)


def test_open_loops_fail_soft_when_unmounted_or_missing(tmp_path: Path) -> None:
    missing_root = tmp_path / "unmounted-lifeos"
    snap = read_open_loops(lifeos_cwd=missing_root)
    assert snap.available is False
    assert snap.count == 0
    assert snap.loops == []
    assert snap.summary_lines == []
    assert summarize_open_loops(snap) == ""

    ctx = build_open_loops_context(lifeos_cwd=missing_root)
    assert ctx["available"] is False
    assert ctx["count"] == 0
    assert ctx["briefing_text"] == ""
    assert ctx["top_loops"] == []


def test_open_loops_reads_user_state_json_and_sorts_oldest_first(tmp_path: Path) -> None:
    state_dir = tmp_path / "USER" / "STATE"
    state_dir.mkdir(parents=True)
    payload = {
        "updated": "2026-12-28T01:00:00Z",
        "count": 3,
        "loops": [
            {
                "id": "mail:main:t1",
                "kind": "mail",
                "title": "Reply to vendor quote",
                "who": "Vendor",
                "since": "2026-12-25",
                "age_days": 3,
                "move": "Send confirmation",
                "ref": "gmail main thread t1",
            },
            {
                "id": "followup:tax-prep",
                "kind": "followup",
                "title": "Quarterly filing check",
                "who": "a follow-up whose date passed",
                "since": "2026-12-18",
                "age_days": 10,
                "move": "Verify receipt",
                "ref": "workflow followup-tax-prep",
            },
            {
                "id": "mail:main:t-closed",
                "kind": "mail",
                "title": "Already handled",
                "age_days": 20,
                "closed": True,
            },
        ],
    }
    (state_dir / "open-loops.json").write_text(json.dumps(payload), encoding="utf-8")

    snap = read_open_loops(lifeos_cwd=tmp_path)
    assert snap.available is True
    assert snap.updated_at == "2026-12-28T01:00:00Z"
    assert snap.count == 2
    assert snap.oldest_age_days == 10
    assert snap.counts_by_kind == {"followup": 1, "mail": 1}
    assert [item.id for item in snap.loops] == ["followup:tax-prep", "mail:main:t1"]

    brief = summarize_open_loops(snap)
    assert "Open Loops (2, oldest 10d):" in brief
    assert "People waiting on a reply: 1" in brief
    assert "Follow-ups past their date: 1" in brief

    ctx = build_open_loops_context(lifeos_cwd=tmp_path, max_items=1)
    assert ctx["count"] == 2
    assert len(ctx["top_loops"]) == 1
    assert ctx["top_loops"][0]["id"] == "followup:tax-prep"


def test_open_loops_reads_jsonl_and_ignores_corrupt_or_oversized(tmp_path: Path) -> None:
    state_dir = tmp_path / "USER" / "STATE"
    state_dir.mkdir(parents=True)
    jsonl_path = state_dir / "open-loops.jsonl"
    jsonl_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {"id": "invoice:inv-1", "kind": "invoice", "title": "Inv 1", "age_days": 5}
                ),
                "{not valid json",
                json.dumps(
                    {
                        "id": "invoice:inv-1",
                        "kind": "invoice",
                        "title": "Inv 1 updated",
                        "age_days": 7,
                    }
                ),
                json.dumps(
                    {
                        "id": "card:42",
                        "kind": "card",
                        "title": "Stale card",
                        "age_days": 2,
                        "status": "resolved",
                    }
                ),
                json.dumps(
                    {
                        "id": "workflow:nightly",
                        "kind": "workflow",
                        "title": "Nightly failed",
                        "age_days": 1,
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    snap = read_open_loops(env={"LIFEOS_CWD": str(tmp_path)})
    assert snap.available is True
    assert snap.count == 2
    assert snap.loops[0].id == "invoice:inv-1"
    assert snap.loops[0].title == "Inv 1 updated"
    assert snap.loops[0].age_days == 7
    assert snap.loops[1].id == "workflow:nightly"

    # Symlinked state file is rejected fail-soft
    sym_root = tmp_path / "sym-root"
    (sym_root / "USER" / "STATE").mkdir(parents=True)
    (sym_root / "USER" / "STATE" / "open-loops.json").symlink_to(jsonl_path)
    assert read_open_loops(lifeos_cwd=sym_root).available is False

    # Oversized file is skipped fail-soft
    big_path = tmp_path / "big.json"
    big_path.write_bytes(b" " * (MAX_OPEN_LOOPS_BYTES + 10))
    assert read_open_loops(path=big_path).available is False

    # resolve_open_loops_path prefers USER/STATE over MEMORY/STATE and rejects symlinks
    assert resolve_open_loops_path(lifeos_cwd=sym_root) is None
    assert resolve_open_loops_path(lifeos_cwd=tmp_path) == jsonl_path
    mem_dir = tmp_path / "MEMORY" / "STATE"
    mem_dir.mkdir(parents=True)
    mem_file = mem_dir / "open-loops.json"
    mem_file.write_text("[]", encoding="utf-8")
    assert resolve_open_loops_path(lifeos_cwd=tmp_path) == jsonl_path
    assert snapshot_to_context(snap)["count"] == 2


def test_work_redact_scopes_and_hybrid_routes() -> None:
    assert should_redact_scope("non_private") is True
    assert should_redact_scope("cloud_allowed") is True
    assert should_redact_scope("hybrid") is True
    assert should_redact_scope("private_required") is False
    assert should_redact_scope(None) is False

    hybrid_routes = BoardStageRoutes(
        plan=StageRouteSpec(lane="CLOUD", runner="agy"),
        build=StageRouteSpec(lane="LOCAL", runner="lifeos-local"),
        verify=StageRouteSpec(lane="LOCAL", runner="lifeos-local"),
    )
    assert should_redact_card("private_required", hybrid_routes) is True
    assert should_redact_card("private_required", BoardStageRoutes()) is False


def test_work_redact_scrubs_pii_secrets_private_paths_idempotently() -> None:
    raw = (
        "Contact alice.smith@example.com or +49 151 2345 6789 / (415) 555-0199.\n"
        "Use api_key=sk-proj-1234567890abcdef12345678 and ghp_ABCDEFGHIJKLMNOPQRSTUVWXYZ1234.\n"
        "Authorization: Bearer tok_super_secret_value_1234567890\n"
        'password="two secret words" and SSN 123-45-6789.\n'
        "Private files: ~/agent-private/lifeos/USER/STATE/mood.json, "
        "$LIFEOS_CWD/PIM/calendar.ics, MEMORY/STATE/work.json, and MoodProtocol.md.\n"
        "Home path /home/alice/code/mypai on port 22085 for issue #1234 ($42.50)."
    )
    first = redact_text(raw)
    assert first.redacted is True
    assert {"credential", "email", "phone", "private_path", "gov_id", "home_path"}.issubset(
        set(first.categories)
    )
    assert "alice.smith@example.com" not in first.text
    assert "151 2345 6789" not in first.text
    assert "555-0199" not in first.text
    assert "sk-proj-" not in first.text
    assert "ghp_" not in first.text
    assert "tok_super_secret_value" not in first.text
    assert "two secret words" not in first.text
    assert "123-45-6789" not in first.text
    assert "agent-private" not in first.text
    assert "LIFEOS_CWD" not in first.text
    assert "MEMORY/STATE/work.json" not in first.text
    assert "MoodProtocol.md" not in first.text
    assert "/home/alice" not in first.text
    assert "~/code/mypai" in first.text
    # Non-sensitive numbers and currency stay intact
    assert "22085" in first.text
    assert "#1234" in first.text
    assert "$42.50" in first.text

    # Strictly idempotent
    second = redact_text(first.text)
    assert second.text == first.text
    assert second.redacted is False


def test_redact_card_fields_respects_privacy_scope() -> None:
    priv = redact_card_fields(
        privacy_scope="private_required",
        title="Email bob@example.com",
        description="Read ~/agent-private/lifeos/USER/MoodProtocol.md",
        repo_path="/home/alice/agent-private/lifeos",
        metadata={"note": "password=mysecretvalue123"},
    )
    assert priv.applied is False
    assert priv.redacted is False
    assert priv.title == "Email bob@example.com"
    assert priv.repo_path == "/home/alice/agent-private/lifeos"

    pub = redact_card_fields(
        privacy_scope="non_private",
        title="Email bob@example.com",
        description="Read ~/agent-private/lifeos/USER/MoodProtocol.md",
        repo_path="/home/alice/agent-private/lifeos",
        metadata={"note": "password=mysecretvalue123", "nested": ["+1-415-555-0100"]},
    )
    assert pub.applied is True
    assert pub.redacted is True
    assert pub.title == "Email [REDACTED:email]"
    assert pub.description is not None and "agent-private" not in pub.description
    assert pub.repo_path is None
    assert pub.metadata == {"note": "[REDACTED:credential]", "nested": ["[REDACTED:phone]"]}
