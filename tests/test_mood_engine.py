"""Hermetic unit tests for MoodReviewEngine, MoodProtocol.md parser, State.ts runner, and MoodDatabaseMixin."""

from __future__ import annotations

import asyncio
import os
import shutil
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import pytest

from mypai.gateway.config import GatewayConfig, MoodConfig, PresenceConfig, SilentHoursConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.events import UiEvent, UiEventBus
from mypai.gateway.mood import (
    MoodConflictError,
    MoodDisabledError,
    MoodNotFoundError,
    MoodReviewEngine,
    MoodToolError,
    MoodValidationError,
    parse_mood_md_output,
    parse_mood_protocol_markdown,
    sanitize_note,
)
from mypai.gateway.mood_db import MoodDatabaseMixin
from mypai.gateway.mood_schemas import (
    MoodPatchRequest,
    MoodReviewResponse,
    MoodSubmitResponse,
    MoodTriggerRequest,
)
from mypai.gateway.presence import PrincipalPresenceState

REPO_ROOT = Path(__file__).resolve().parent.parent


class InMemoryMoodDB:
    """Hermetic in-memory MoodDbProtocol enforcing uq_mood_reviews_active_kind."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}

    async def create_mood_review(
        self,
        *,
        review_id: str,
        kind: str,
        journal_day: str,
        expires_at: datetime,
        source: str = "manual",
        recap_markdown: str = "",
        answers: Mapping[str, Any] | None = None,
        notes: Mapping[str, str] | None = None,
        session_note: str = "",
        habits: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        for existing in self.rows.values():
            if existing["kind"] == kind and existing["status"] == "active":
                err = RuntimeError("duplicate active review for kind")
                setattr(err, "sqlstate", "23505")
                raise err
        now = datetime.now(timezone.utc)
        row: dict[str, Any] = {
            "id": review_id,
            "kind": kind,
            "status": "active",
            "journal_day": journal_day,
            "answers_json": dict(answers or {}),
            "notes_json": dict(notes or {}),
            "session_note": session_note,
            "habits_json": list(habits or []),
            "signal_poll_ts": None,
            "signal_header_ts": None,
            "signal_step": None,
            "recap_markdown": recap_markdown,
            "mood_md_row": "",
            "source": source,
            "created_at": now,
            "updated_at": now,
            "completed_at": None,
            "expires_at": expires_at,
        }
        self.rows[review_id] = row
        return dict(row)

    async def get_mood_review(self, review_id: str) -> dict[str, Any] | None:
        row = self.rows.get(review_id)
        return dict(row) if row is not None else None

    async def get_active_mood_review_by_kind(self, kind: str) -> dict[str, Any] | None:
        matches = [r for r in self.rows.values() if r["kind"] == kind and r["status"] == "active"]
        matches.sort(key=lambda r: r["created_at"], reverse=True)
        return dict(matches[0]) if matches else None

    async def list_active_mood_reviews(self) -> list[dict[str, Any]]:
        matches = [r for r in self.rows.values() if r["status"] == "active"]
        matches.sort(key=lambda r: r["created_at"])
        return [dict(r) for r in matches]

    async def get_mood_review_by_signal_poll_ts(self, poll_ts: int) -> dict[str, Any] | None:
        for row in self.rows.values():
            if row["status"] == "active" and row["signal_poll_ts"] == int(poll_ts):
                return dict(row)
        return None

    async def list_recent_mood_reviews(
        self,
        *,
        limit: int = 20,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        matches = list(self.rows.values())
        if status is not None:
            matches = [r for r in matches if r["status"] == status]
        matches.sort(key=lambda r: r["created_at"], reverse=True)
        return [dict(r) for r in matches[:limit]]

    async def update_mood_review_draft(
        self,
        review_id: str,
        *,
        answers: Mapping[str, Any] | None = None,
        notes: Mapping[str, str] | None = None,
        session_note: str | None = None,
        habits: Sequence[str] | None = None,
        recap_markdown: str | None = None,
    ) -> dict[str, Any] | None:
        row = self.rows.get(review_id)
        if row is None or row["status"] != "active":
            return None
        if answers is not None:
            row["answers_json"] = dict(answers)
        if notes is not None:
            row["notes_json"] = dict(notes)
        if session_note is not None:
            row["session_note"] = session_note
        if habits is not None:
            row["habits_json"] = list(habits)
        if recap_markdown is not None:
            row["recap_markdown"] = recap_markdown
        row["updated_at"] = datetime.now(timezone.utc)
        return dict(row)

    async def update_mood_review_signal_state(
        self,
        review_id: str,
        *,
        poll_ts: int | None,
        step: str | None,
        header_ts: int | None = None,
        clear_header: bool = False,
    ) -> dict[str, Any] | None:
        row = self.rows.get(review_id)
        if row is None:
            return None
        row["signal_poll_ts"] = poll_ts
        row["signal_step"] = step
        if clear_header:
            row["signal_header_ts"] = None
        elif header_ts is not None:
            row["signal_header_ts"] = header_ts
        row["updated_at"] = datetime.now(timezone.utc)
        return dict(row)

    async def complete_mood_review(
        self,
        review_id: str,
        *,
        mood_md_row: str = "",
    ) -> dict[str, Any] | None:
        row = self.rows.get(review_id)
        if row is None or row["status"] != "active":
            return None
        now = datetime.now(timezone.utc)
        row["status"] = "completed"
        row["mood_md_row"] = mood_md_row
        row["signal_poll_ts"] = None
        row["signal_header_ts"] = None
        row["signal_step"] = None
        row["completed_at"] = now
        row["updated_at"] = now
        return dict(row)

    async def cancel_mood_review(self, review_id: str) -> dict[str, Any] | None:
        row = self.rows.get(review_id)
        if row is None or row["status"] != "active":
            return None
        row["status"] = "cancelled"
        row["signal_poll_ts"] = None
        row["signal_header_ts"] = None
        row["signal_step"] = None
        row["updated_at"] = datetime.now(timezone.utc)
        return dict(row)

    async def expire_stale_mood_reviews(
        self,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        cutoff = now if now is not None else datetime.now(timezone.utc)
        expired: list[dict[str, Any]] = []
        for row in self.rows.values():
            if row["status"] == "active" and row["expires_at"] <= cutoff:
                snapshot = dict(row)
                snapshot["status"] = "expired"
                row["status"] = "expired"
                row["signal_poll_ts"] = None
                row["signal_header_ts"] = None
                row["signal_step"] = None
                row["updated_at"] = cutoff
                expired.append(snapshot)
        return expired


class FakeSignalAdapter:
    """Stub MoodSignalAdapter tracking poll posts and cleanups."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, bool]] = []
        self.cleaned: list[tuple[str, int | None]] = []
        self.completed: list[str] = []
        self._next_ts = 1_700_000_001

    async def send_or_advance_poll(
        self,
        review: MoodReviewResponse,
        *,
        send_recap: bool = False,
    ) -> tuple[int | None, str | None, int | None]:
        self.sent.append((review.id, send_recap))
        # Find next unanswered dim
        from mypai.gateway.mood_schemas import dimensions_for_kind

        next_step: str | None = None
        for code in dimensions_for_kind(review.kind):
            if code not in review.answers:
                next_step = code
                break
        if next_step is None:
            next_step = "habits"
        ts = self._next_ts
        self._next_ts += 1
        header_ts = ts - 100 if send_recap else None
        return ts, next_step, header_ts

    async def cleanup_review_poll(self, review: MoodReviewResponse) -> bool:
        self.cleaned.append((review.id, review.signal_poll_ts))
        return review.signal_poll_ts is not None

    async def notify_completion(self, result: MoodSubmitResponse) -> None:
        self.completed.append(result.review.id)


class FakeSubprocess:
    def __init__(self, *, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self._stdout = stdout.encode("utf-8")
        self._stderr = stderr.encode("utf-8")
        self.killed = False

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, self._stderr

    def kill(self) -> None:
        self.killed = True

    async def wait(self) -> int:
        return self.returncode


def _make_config(tmp_path: Path, *, enabled: bool = True) -> GatewayConfig:
    proto = tmp_path / "MoodProtocol.md"
    state_ts = tmp_path / "State.ts"
    state_ts.write_text("// stub\n", encoding="utf-8")
    return GatewayConfig(
        bearer_token="agent-token",
        mood=MoodConfig(
            enabled=enabled,
            protocol_path=proto,
            state_tool_path=state_ts,
            review_ttl_hours=12,
            signal_notify_on_trigger=True,
        ),
    )


def test_protocol_parser_fallback_and_mtime_cache(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    engine = MoodReviewEngine(cfg, InMemoryMoodDB())

    # 1. Missing file -> clean public-safe English fallback
    spec = engine.get_protocol()
    assert spec.source == "builtin_fallback"
    assert spec.scale == [-3, -2, -1, 1, 2, 3]
    assert len(spec.evening.blocks) == 3
    assert [len(b.dimensions) for b in spec.evening.blocks] == [4, 4, 4]
    assert [d.code for d in spec.morning.blocks[0].dimensions] == ["SC", "E"]
    assert [h.code for h in spec.evening.habits] == ["K", "W", "A"]
    assert [h.code for h in spec.morning.habits] == ["A"]
    assert engine.protocol_load_count == 0

    # 2. Write table + heading + bullet protocol file
    proto_path = Path(cfg.mood.protocol_path)
    proto_path.write_text(
        "\n".join(
            [
                "# Sample Test Protocol",
                "",
                "| Code | Dimension | Question | -3 | +3 |",
                "| :--- | :--- | :--- | :--- | :--- |",
                "| `E` | Vital Energy | How charged are your batteries? | Empty tank | Full charge |",
                "| **FK** | Deep Focus | Could you stay on one task? | Distracted | Laser sharp |",
                "",
                "## SC (Restorative Sleep)",
                "Question: Did you wake up refreshed?",
                "-3: Broken sleep",
                "+3: Deeply rested",
                "",
                "- **MT** — Drive: How eager were you to start? (− stalled | + unstoppable)",
            ]
        ),
        encoding="utf-8",
    )

    loaded1 = engine.get_protocol()
    loaded2 = engine.get_protocol()
    assert loaded1.source == "protocol_file"
    assert engine.protocol_load_count == 1  # mtime-cached on second read
    assert loaded1 == loaded2

    dims_evening = {d.code: d for b in loaded1.evening.blocks for d in b.dimensions}
    dims_morning = {d.code: d for b in loaded1.morning.blocks for d in b.dimensions}
    assert dims_evening["E"].name == "Vital Energy"
    assert dims_evening["E"].question == "How charged are your batteries?"
    assert dims_evening["E"].neg_anchor == "Empty tank"
    assert dims_evening["E"].pos_anchor == "Full charge"
    assert dims_evening["FK"].question == "Could you stay on one task?"
    assert dims_evening["MT"].neg_anchor == "stalled"
    assert dims_evening["MT"].pos_anchor == "unstoppable"
    assert dims_morning["SC"].name == "Restorative Sleep"
    assert dims_morning["SC"].question == "Did you wake up refreshed?"
    assert dims_morning["SC"].neg_anchor == "Broken sleep"
    assert dims_morning["SC"].pos_anchor == "Deeply rested"
    # Missing code (e.g. PR) falls back cleanly to built-in English
    assert dims_evening["PR"].name == "Productivity"

    # 3. Modify file + bump mtime -> cache invalidates
    proto_path.write_text(
        "| Code | Name | Question | − | + |\n| --- | --- | --- | --- | --- |\n| E | Power | Updated Q? | Low | High |\n",
        encoding="utf-8",
    )
    st = proto_path.stat()
    os.utime(proto_path, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000))
    loaded3 = engine.get_protocol()
    assert engine.protocol_load_count == 2
    dims3 = {d.code: d for b in loaded3.evening.blocks for d in b.dimensions}
    assert dims3["E"].question == "Updated Q?"

    # 4. Deleting file reverts cleanly to builtin_fallback
    proto_path.unlink()
    reverted = engine.get_protocol()
    assert reverted.source == "builtin_fallback"


def test_parse_mood_protocol_empty_and_sanitize_note() -> None:
    assert parse_mood_protocol_markdown("") == {}
    assert parse_mood_protocol_markdown("No codes here at all.") == {}
    assert sanitize_note("  hello\x00\nworld\r\t!  ") == "hello world !"


def test_parse_mood_md_output_extracts_header_rule_and_tail() -> None:
    sample = "\n".join(
        [
            "| Datum | Ene | Mot | Unr | Tem | Ang | Fok | Glü | Aus | Sel | Sta | Soz | Pro | SC |",
            "| :--- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |",
            "| 2026-12-20 | +1 | -1 |  |  |  | +2 | +1 |  |  |  |  |  | +2 |",
            "| 2026-12-21 | +2 | +3 | +1 | -2 | +1 | +2 | +3 | +1 | +2 | +2 | -1 | +2 | +3 |",
        ]
    )
    header, rule, entries = parse_mood_md_output(sample, tail_limit=1)
    assert header.startswith("| Datum | Ene |")
    assert rule.startswith("| :--- |")
    assert len(entries) == 1
    assert entries[0].day == "2026-12-21"
    assert entries[0].values["E"] == 2
    assert entries[0].values["M"] == 3
    assert entries[0].values["TP"] == -2
    assert entries[0].values["SC"] == 3


@pytest.mark.asyncio
async def test_journal_day_evening_before_0600_attributes_previous_day(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = InMemoryMoodDB()
    # 02:30 UTC (with UTC local_tz) -> evening belongs to 2026-12-21, morning belongs to 2026-12-22
    fixed_now = datetime(2026, 12, 22, 2, 30, tzinfo=timezone.utc)
    engine = MoodReviewEngine(cfg, db, now_fn=lambda: fixed_now, local_tz=timezone.utc)

    ev, ev_created, _ = await engine.start_or_resume_review("evening")
    mo, mo_created, _ = await engine.start_or_resume_review("morning")
    assert ev_created is True
    assert mo_created is True
    assert ev.journal_day == "2026-12-21"
    assert mo.journal_day == "2026-12-22"

    # Concurrent active evening and morning reviews both live simultaneously
    active = await engine.get_active_reviews()
    assert set(active.keys()) == {"evening", "morning"}
    summary = await engine.get_overview_summary()
    assert summary.enabled is True
    assert summary.active_count == 2
    assert summary.active_kinds == ["evening", "morning"]

    # Resuming evening returns same ID without duplicating
    ev2, ev2_created, _ = await engine.start_or_resume_review(
        "evening",
        recap_markdown="Today recap",
    )
    assert ev2_created is False
    assert ev2.id == ev.id
    assert ev2.recap_markdown == "Today recap"


@pytest.mark.asyncio
async def test_signal_suppression_during_dnd_and_silent_hours(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    cfg.presence = PresenceConfig(
        messenger_silent_hours=SilentHoursConfig(
            enabled=True,
            timezone="UTC",
            start="23:00",
            end="07:00",
        )
    )
    now_quiet = datetime(2026, 12, 22, 23, 30, tzinfo=timezone.utc)
    presence = PrincipalPresenceState(cfg.presence, now=now_quiet)
    adapter = FakeSignalAdapter()
    engine = MoodReviewEngine(
        cfg,
        InMemoryMoodDB(),
        presence=presence,
        signal_adapter=adapter,
        now_fn=lambda: now_quiet,
        local_tz=timezone.utc,
    )

    receipt = await engine.trigger_review(
        MoodTriggerRequest(kind="evening", source="dagu:evening-review", recap_markdown="PIM")
    )
    assert receipt.ok is True
    assert receipt.created is True
    assert receipt.signal_sent is False
    assert adapter.sent == []

    # Outside silent hours, manual DND still suppresses
    now_day = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)
    presence.set_manual_dnd(True, now=now_day)
    engine._now_fn = lambda: now_day
    _, _, sent_dnd = await engine.start_or_resume_review("morning", notify_signal=True)
    assert sent_dnd is False

    # Lifting manual DND allows Signal delivery and persists signal_poll_ts
    presence.set_manual_dnd(False, now=now_day)
    mo, _, sent_ok = await engine.start_or_resume_review("morning", notify_signal=True)
    assert sent_ok is True
    assert mo.signal_poll_ts is not None
    assert mo.signal_step == "SC"
    by_poll = await engine.get_review_by_signal_poll_ts(mo.signal_poll_ts)
    assert by_poll is not None and by_poll.id == mo.id


@pytest.mark.asyncio
async def test_patch_validation_cross_surface_signal_advance_and_sse(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)
    adapter = FakeSignalAdapter()
    engine = MoodReviewEngine(
        cfg,
        InMemoryMoodDB(),
        event_bus=bus,
        signal_adapter=adapter,
        local_tz=timezone.utc,
    )

    review, _, sent = await engine.start_or_resume_review("morning", notify_signal=True)
    assert sent is True
    first_poll_ts = review.signal_poll_ts
    assert review.signal_step == "SC"

    # Out-of-kind dim/habit rejected with MoodValidationError (422)
    with pytest.raises(MoodValidationError):
        await engine.patch_review(review.id, MoodPatchRequest(answers={"MT": 2}))
    with pytest.raises(MoodValidationError):
        await engine.patch_review(review.id, MoodPatchRequest(habits=["K"]))

    # Answering current signal_step ('SC') from UI cleans up old poll and advances to 'E'
    patched = await engine.patch_review(
        review.id,
        MoodPatchRequest(answers={"SC": 2}, notes={"SC": "slept deep"}, habits=["A"]),
        from_signal=False,
    )
    assert patched.answers == {"SC": 2}
    assert patched.notes == {"SC": "slept deep"}
    assert patched.habits == ["A"]
    assert patched.answered_count == 1
    assert patched.total_dimensions == 2
    assert (review.id, first_poll_ts) in adapter.cleaned
    assert patched.signal_step == "E"
    assert patched.signal_poll_ts != first_poll_ts

    # from_signal=True does NOT re-trigger cleanup/advance
    before_clean_count = len(adapter.cleaned)
    patched2 = await engine.patch_review(
        review.id,
        MoodPatchRequest(answers={"E": -1}),
        from_signal=True,
    )
    assert patched2.answers == {"SC": 2, "E": -1}
    assert len(adapter.cleaned) == before_clean_count

    # Clearing an answer removes it
    cleared = await engine.patch_review(
        review.id,
        MoodPatchRequest(answers={"E": None}),
        from_signal=True,
    )
    assert cleared.answers == {"SC": 2}
    assert any(ev.topic == "mood" and ev.data.get("action") == "updated" for ev in events)


@pytest.mark.asyncio
async def test_submit_empty_guard_argv_safety_session_note_and_signal_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    adapter = FakeSignalAdapter()
    bus = UiEventBus()
    events: list[UiEvent] = []
    bus.add_listener(events.append)
    fixed_now = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)
    engine = MoodReviewEngine(
        cfg,
        InMemoryMoodDB(),
        event_bus=bus,
        signal_adapter=adapter,
        now_fn=lambda: fixed_now,
        local_tz=timezone.utc,
    )

    review, _, _ = await engine.start_or_resume_review("evening", notify_signal=True)

    # Empty submit guard -> ValueError / MoodValidationError (422)
    with pytest.raises(MoodValidationError) as exc_info:
        await engine.submit_review(review.id)
    assert isinstance(exc_info.value, ValueError)
    assert exc_info.value.status_code == 422

    # All-skip with 0 habits still triggers empty submit guard
    await engine.patch_review(
        review.id,
        MoodPatchRequest(answers={"E": "skip", "MT": "skip"}),
        from_signal=True,
    )
    with pytest.raises(MoodValidationError):
        await engine.submit_review(review.id)

    # Add ratings, shell-metacharacter session_note (no per-dim notes), and checked habits
    await engine.patch_review(
        review.id,
        MoodPatchRequest(
            answers={"E": 2, "MT": -1, "FK": "skip"},
            session_note="focused $(rm -rf /); echo hi\nnext line\x00",
            habits=["K", "A"],
        ),
        from_signal=True,
    )

    recorded_argv: list[tuple[str, ...]] = []
    md_out = "\n".join(
        [
            "| Datum | Ene | Mot | Unr | Tem | Ang | Fok | Glü | Aus | Sel | Sta | Soz | Pro | SC |",
            "| :--- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |",
            "| 2026-12-22 | +2 | -1 |  |  |  |  |  |  |  |  |  |  |  |",
        ]
    )

    async def _fake_exec(*argv: str, **kwargs: Any) -> FakeSubprocess:
        assert "shell" not in kwargs
        recorded_argv.append(argv)
        if argv[2] == "mood-md":
            return FakeSubprocess(returncode=0, stdout=md_out)
        return FakeSubprocess(returncode=0, stdout="ok")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    res = await engine.submit_review(review.id)
    assert res.ok is True
    assert res.review.status == "completed"
    assert res.logged_dims == ["E", "MT"]
    assert "FK" in res.skipped_dims
    assert res.reset_habits == ["K", "A"]
    assert res.mood_md_header.startswith("| Datum | Ene |")
    assert res.mood_md_row.startswith("| 2026-12-22 | +2 | -1 |")
    assert res.signal_cleaned is True

    # Verify exact argv order, sanitized session_note passed via --note ONLY on first rated dim
    state_ts = str(cfg.mood.state_tool_path)
    assert recorded_argv == [
        (
            "bun",
            state_ts,
            "log",
            "E+2",
            "--note",
            "focused $(rm -rf /); echo hi next line",
            "--source",
            "interview",
            "--review",
            "evening",
        ),
        ("bun", state_ts, "log", "MT-1", "--source", "interview", "--review", "evening"),
        ("bun", state_ts, "reset", "K", "--source", "interview"),
        ("bun", state_ts, "reset", "A", "--source", "interview"),
        ("bun", state_ts, "mood-md"),
    ]
    assert any(ev.topic == "mood" and ev.data.get("action") == "submitted" for ev in events)

    # Submitting an already completed review raises 409 Conflict
    with pytest.raises(MoodConflictError):
        await engine.submit_review(review.id)


@pytest.mark.asyncio
async def test_submit_failure_preserves_active_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _make_config(tmp_path)
    engine = MoodReviewEngine(cfg, InMemoryMoodDB(), local_tz=timezone.utc)
    review, _, _ = await engine.start_or_resume_review("morning")
    await engine.patch_review(review.id, MoodPatchRequest(answers={"SC": 1}), from_signal=True)

    async def _failing_exec(*_argv: str, **_kwargs: Any) -> FakeSubprocess:
        return FakeSubprocess(returncode=1, stderr="disk full")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _failing_exec)
    with pytest.raises(MoodToolError) as exc_info:
        await engine.submit_review(review.id)
    assert exc_info.value.status_code == 502

    # Draft must remain active so principal loses nothing
    still_active = await engine.get_active_review("morning")
    assert still_active is not None
    assert still_active.id == review.id
    assert still_active.status == "active"


@pytest.mark.asyncio
async def test_cancel_and_expire_stale_reviews(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    adapter = FakeSignalAdapter()
    t0 = datetime(2026, 12, 22, 22, 0, tzinfo=timezone.utc)
    clock = [t0]
    engine = MoodReviewEngine(
        cfg,
        InMemoryMoodDB(),
        signal_adapter=adapter,
        now_fn=lambda: clock[0],
        local_tz=timezone.utc,
    )

    ev, _, _ = await engine.start_or_resume_review("evening", notify_signal=True)
    mo, _, _ = await engine.start_or_resume_review("morning", notify_signal=True)
    mo_poll_ts = mo.signal_poll_ts

    # Cancel evening -> cleans up Signal poll and prevents further patches
    cancelled = await engine.cancel_review(ev.id)
    assert cancelled.status == "cancelled"
    assert cancelled.signal_cleaned is True
    with pytest.raises(MoodConflictError):
        await engine.patch_review(ev.id, MoodPatchRequest(answers={"E": 1}))

    # Advance clock past 12h TTL -> morning expires and cleans up open Signal poll
    clock[0] = t0 + timedelta(hours=13)
    expired_count = await engine.expire_stale_reviews()
    assert expired_count == 1
    assert (mo.id, mo_poll_ts) in adapter.cleaned
    assert await engine.get_active_review("morning") is None

    # Unknown review ID raises 404
    with pytest.raises(MoodNotFoundError):
        await engine.cancel_review("MR-00000000-0000-7000-8000-000000000000")


@pytest.mark.asyncio
async def test_disabled_mood_config_fails_closed(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, enabled=False)
    engine = MoodReviewEngine(cfg, InMemoryMoodDB())
    summary = await engine.get_overview_summary()
    assert summary.enabled is False
    assert summary.active_count == 0
    with pytest.raises(MoodDisabledError):
        await engine.start_or_resume_review("evening")


@pytest.mark.asyncio
async def test_real_bun_state_ts_integration_hermetic(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify atomic commit against staged repo State.ts in an isolated LIFEOS_STATE_DIR."""
    if shutil.which("bun") is None:
        pytest.skip("bun binary not available")

    overlay_state = REPO_ROOT / "src" / "omp-lifeos-overlay" / "LIFEOS" / "TOOLS" / "State.ts"
    if not overlay_state.is_file():
        pytest.skip("overlay State.ts not present")

    tools_dir = tmp_path / "TOOLS"
    tools_dir.mkdir(parents=True)
    staged_state = tools_dir / "State.ts"
    shutil.copy2(overlay_state, staged_state)
    (tools_dir / "Invariant.ts").write_text(
        "export class InvariantViolation extends Error {}\n"
        "export function invariant(cond: unknown, msg: string): asserts cond {\n"
        "  if (!cond) throw new InvariantViolation(msg);\n"
        "}\n",
        encoding="utf-8",
    )
    (tools_dir / "LifeosConfig.ts").write_text(
        "export function loadLifeosConfig() { return { integrations: {} }; }\n",
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    monkeypatch.setenv("LIFEOS_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LIFEOS_STATE_ROSTER", str(tmp_path / "nonexistent-roster.json"))

    cfg = GatewayConfig(
        bearer_token="agent-tok",
        mood=MoodConfig(
            enabled=True,
            protocol_path=tmp_path / "missing-protocol.md",
            state_tool_path=staged_state,
        ),
    )
    engine = MoodReviewEngine(cfg, InMemoryMoodDB())
    review, _, _ = await engine.start_or_resume_review("morning")
    await engine.patch_review(
        review.id,
        MoodPatchRequest(
            answers={"SC": 2, "E": -1},
            notes={"SC": "quiet night"},
            habits=["A"],
        ),
        from_signal=True,
    )

    result = await engine.submit_review(review.id)
    assert result.ok is True
    assert result.logged_dims == ["SC", "E"]
    assert result.reset_habits == ["A"]
    assert "| Datum |" in result.mood_md_header
    assert "+2" in result.mood_md_row
    assert "-1" in result.mood_md_row

    # Verify State.ts journal actually wrote both ratings and the habit reset
    import json

    log_file = state_dir / "log.jsonl"
    assert log_file.is_file()
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    parsed_lines = [json.loads(line) for line in lines]
    assert parsed_lines[0]["dim"] == "SC"
    assert parsed_lines[0]["value"] == 2
    assert parsed_lines[0]["note"] == "quiet night"
    assert parsed_lines[1]["dim"] == "E"
    assert parsed_lines[1]["value"] == -1
    assert "note" not in parsed_lines[1]
    assert parsed_lines[2]["dim"] == "A"
    assert parsed_lines[2]["value"] is None

    # get_state reads back mood-md history cleanly
    state = await engine.get_state()
    assert state.state_tool_available is True
    assert len(state.recent_history) == 1
    assert state.recent_history[0].values["SC"] == 2
    assert state.recent_history[0].values["E"] == -1


@pytest.mark.asyncio
async def test_submit_verbatim_notes_starting_with_dimension_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Per-dimension notes starting with rating/habit codes pass via --note and never re-tokenize."""
    cfg = _make_config(tmp_path)
    engine = MoodReviewEngine(cfg, InMemoryMoodDB(), local_tz=timezone.utc)
    review, _, _ = await engine.start_or_resume_review("evening")
    await engine.patch_review(
        review.id,
        MoodPatchRequest(
            answers={"E": 2, "MT": -1, "FK": 3, "M": 1},
            notes={
                "E": "M1 MacBook",
                "MT": "A good day",
                "FK": "SC+2",
                "M": "E-3 test",
            },
        ),
        from_signal=True,
    )

    recorded_argv: list[tuple[str, ...]] = []

    async def _fake_exec(*argv: str, **kwargs: Any) -> FakeSubprocess:
        assert "shell" not in kwargs
        recorded_argv.append(argv)
        return FakeSubprocess(returncode=0, stdout="")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    res = await engine.submit_review(review.id)
    assert res.ok is True
    state_ts = str(cfg.mood.state_tool_path)
    assert recorded_argv[:4] == [
        (
            "bun",
            state_ts,
            "log",
            "E+2",
            "--note",
            "M1 MacBook",
            "--source",
            "interview",
            "--review",
            "evening",
        ),
        (
            "bun",
            state_ts,
            "log",
            "MT-1",
            "--note",
            "A good day",
            "--source",
            "interview",
            "--review",
            "evening",
        ),
        (
            "bun",
            state_ts,
            "log",
            "FK+3",
            "--note",
            "SC+2",
            "--source",
            "interview",
            "--review",
            "evening",
        ),
        (
            "bun",
            state_ts,
            "log",
            "M+1",
            "--note",
            "E-3 test",
            "--source",
            "interview",
            "--review",
            "evening",
        ),
    ]

    if shutil.which("bun") is None:
        return
    overlay_state = REPO_ROOT / "src" / "omp-lifeos-overlay" / "LIFEOS" / "TOOLS" / "State.ts"
    if not overlay_state.is_file():
        return

    # Real bun round-trip: verify zero phantom entries and exact verbatim notes in log.jsonl
    monkeypatch.undo()
    tools_dir = tmp_path / "TOOLS_VERBATIM"
    tools_dir.mkdir(parents=True)
    staged_state = tools_dir / "State.ts"
    shutil.copy2(overlay_state, staged_state)
    (tools_dir / "Invariant.ts").write_text(
        "export class InvariantViolation extends Error {}\n"
        "export function invariant(cond: unknown, msg: string): asserts cond {\n"
        "  if (!cond) throw new InvariantViolation(msg);\n"
        "}\n",
        encoding="utf-8",
    )
    (tools_dir / "LifeosConfig.ts").write_text(
        "export function loadLifeosConfig() { return { integrations: {} }; }\n",
        encoding="utf-8",
    )
    state_dir = tmp_path / "state_verbatim"
    monkeypatch.setenv("LIFEOS_STATE_DIR", str(state_dir))
    monkeypatch.setenv("LIFEOS_STATE_ROSTER", str(tmp_path / "no-roster.json"))

    real_cfg = GatewayConfig(
        bearer_token="agent-tok",
        mood=MoodConfig(
            enabled=True,
            protocol_path=tmp_path / "missing.md",
            state_tool_path=staged_state,
        ),
    )
    real_engine = MoodReviewEngine(real_cfg, InMemoryMoodDB(), local_tz=timezone.utc)
    rev2, _, _ = await real_engine.start_or_resume_review("evening")
    await real_engine.patch_review(
        rev2.id,
        MoodPatchRequest(
            answers={"E": 2, "MT": -1, "FK": 3, "M": 1},
            notes={
                "E": "M1 MacBook",
                "MT": "A good day",
                "FK": "SC+2",
                "M": "E-3 test",
            },
        ),
        from_signal=True,
    )
    res2 = await real_engine.submit_review(rev2.id)
    assert res2.ok is True

    import json

    rows = [
        json.loads(line)
        for line in (state_dir / "log.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(rows) == 4
    assert [(r["dim"], r["value"], r["note"]) for r in rows] == [
        ("E", 2, "M1 MacBook"),
        ("MT", -1, "A good day"),
        ("FK", 3, "SC+2"),
        ("M", 1, "E-3 test"),
    ]


@pytest.mark.asyncio
async def test_gateway_database_includes_mood_mixin_queries() -> None:
    """Verify GatewayDatabase inherits MoodDatabaseMixin and executes expected SQL statements."""
    assert issubclass(GatewayDatabase, MoodDatabaseMixin)

    class _FakePool:
        def __init__(self) -> None:
            self.queries: list[tuple[str, tuple[Any, ...]]] = []

        async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any]:
            self.queries.append((sql, args))
            return {"id": args[0] if args else "MR-1", "kind": "evening", "status": "active"}

        async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
            self.queries.append((sql, args))
            return []

    db = GatewayDatabase("postgresql://unused")
    fake_pool = _FakePool()
    db._pool = cast(Any, fake_pool)

    now = datetime.now(timezone.utc)
    await db.create_mood_review(
        review_id="MR-1",
        kind="evening",
        journal_day="2026-12-22",
        expires_at=now + timedelta(hours=12),
    )
    await db.get_mood_review("MR-1")
    await db.get_active_mood_review_by_kind("evening")
    await db.list_active_mood_reviews()
    await db.get_mood_review_by_signal_poll_ts(12345)
    await db.list_recent_mood_reviews(limit=10)
    await db.update_mood_review_draft("MR-1", answers={"E": 2}, session_note="note")
    await db.update_mood_review_signal_state("MR-1", poll_ts=12345, step="E", header_ts=12300)
    await db.complete_mood_review("MR-1", mood_md_row="| 2026-12-22 | +2 |")
    await db.cancel_mood_review("MR-1")
    await db.expire_stale_mood_reviews(now=now)

    assert len(fake_pool.queries) == 11
    assert "INSERT INTO mood_reviews" in fake_pool.queries[0][0]
    assert "signal_poll_ts = $1" in fake_pool.queries[4][0]
    assert "status = 'expired'" in fake_pool.queries[10][0]
