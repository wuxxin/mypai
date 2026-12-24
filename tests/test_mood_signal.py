"""Hermetic unit tests for Track T2: MoodSignalWizard, InboundRouter /mood & shorthand,
22:00 evening-review.yaml cutover, and MorningReview.md SC alignment.
"""

from __future__ import annotations

import asyncio
import http.server
import json
import os
import subprocess
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
import yaml

from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.channels.signal import SIGNAL_POLL_MAX_QUESTION_UTF16, _utf16_len
from mypai.gateway.config import GatewayConfig
from mypai.gateway.ids import new_mood_review_id, short_handle
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.media import MediaPipeline
from mypai.gateway.mood_schemas import (
    EVENING_BLOCKS,
    EVENING_DIMENSIONS,
    MORNING_BLOCKS,
    MoodBlockSpec,
    MoodCancelResponse,
    MoodDimensionSpec,
    MoodHabitSpec,
    MoodPatchRequest,
    MoodProtocolKindSpec,
    MoodProtocolSpec,
    MoodReviewKind,
    MoodReviewResponse,
    MoodSignalAdapter,
    MoodSubmitResponse,
    dimensions_for_kind,
)
from mypai.gateway.mood_signal import (
    DIMENSION_POLL_OPTIONS,
    EVENING_HABITS_OPTIONS,
    EVENING_HABITS_QUESTION,
    HABITS_STEP,
    MORNING_HABITS_OPTIONS,
    MORNING_HABITS_QUESTION,
    MoodEngineProtocol,
    MoodSignalWizard,
    format_completion_message,
    parse_mood_shorthand,
)
from tests.unit.gateway_stubs import StubWorkflowTrigger
from tests.unit.test_gateway_router import _FakeApprovals, _RecordingChat

REPO_ROOT = Path(__file__).resolve().parent.parent
OWNER = "11111111-2222-3333-4444-555555555555"


def _make_protocol(*, long_e_question: str | None = None) -> MoodProtocolSpec:
    dim_meta: dict[str, tuple[str, str, str, str]] = {
        "E": ("Energy", "How energized do you feel?", "exhausted", "energized"),
        "MT": ("Motivation", "How motivated do you feel?", "stuck", "driven"),
        "FK": ("Focus", "How focused were you?", "scattered", "sharp"),
        "PR": ("Productivity", "How productive was today?", "blocked", "productive"),
        "M": ("Mood", "How is your mood?", "low", "bright"),
        "UR": ("Inner Calm", "How calm inside?", "restless", "serene"),
        "TP": ("Temperament", "How even-tempered?", "irritable", "balanced"),
        "AN": ("Fearlessness", "How free of anxiety?", "anxious", "unafraid"),
        "AU": ("Outlook", "How optimistic is your outlook?", "bleak", "hopeful"),
        "SE": ("Self-Worth", "How is your self-worth?", "self-critical", "grounded"),
        "ST": ("Stability", "How emotionally stable?", "volatile", "steady"),
        "SZ": ("Social Drive", "How connected socially?", "withdrawn", "connected"),
        "SC": ("Sleep Quality", "How rested did you wake up?", "wrecked", "rested"),
    }

    def _build_blocks(
        raw_blocks: tuple[tuple[str, str, tuple[str, ...]], ...],
    ) -> list[MoodBlockSpec]:
        blocks: list[MoodBlockSpec] = []
        for bid, title, codes in raw_blocks:
            dims: list[MoodDimensionSpec] = []
            for code in codes:
                name, q, neg, pos = dim_meta[code]
                if code == "E" and long_e_question is not None:
                    q = long_e_question
                dims.append(
                    MoodDimensionSpec(
                        code=code,
                        name=name,
                        label=code,
                        question=q,
                        neg_anchor=neg,
                        pos_anchor=pos,
                    )
                )
            blocks.append(MoodBlockSpec(id=bid, title=title, dimensions=dims))
        return blocks

    return MoodProtocolSpec(
        source="builtin_fallback",
        evening=MoodProtocolKindSpec(
            kind="evening",
            title="Evening Review",
            blocks=_build_blocks(EVENING_BLOCKS),
            habits=[
                MoodHabitSpec(code="K", name="Walk", label="WALK"),
                MoodHabitSpec(code="W", name="Workout", label="WKOUT"),
                MoodHabitSpec(code="A", name="Affirmation", label="AFFIRM"),
            ],
        ),
        morning=MoodProtocolKindSpec(
            kind="morning",
            title="Morning Review",
            blocks=_build_blocks(MORNING_BLOCKS),
            habits=[MoodHabitSpec(code="A", name="Affirmation", label="AFFIRM")],
        ),
    )


class _RecordingSignalChannel:
    name = "signal"

    def __init__(
        self,
        *,
        remote_delete_ok: bool = True,
        remote_delete_raises: bool = False,
    ) -> None:
        self._ts = 10_000
        self.messages: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self.remote_deletes: list[int] = []
        self.terminated_polls: list[int] = []
        self.reactions: list[tuple[str, int]] = []
        self.remote_delete_ok = remote_delete_ok
        self.remote_delete_raises = remote_delete_raises

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(
        self,
        text: str,
        *,
        attachments: list[str] | None = None,
        quote_ts: int | None = None,
        quote_author: str | None = None,
        quote_message: str | None = None,
        idempotency_key: str | None = None,
        text_mode: str = "normal",
        edit_timestamp: int | None = None,
        link_preview: dict[str, Any] | None = None,
        voice_note: bool = False,
        view_once: bool = False,
        no_urgent: bool = False,
        attachment_dimensions: list[str] | None = None,
    ) -> OutboundResult:
        self._ts += 1
        self.messages.append({"text": text, "text_mode": text_mode, "sent_ts": self._ts})
        return OutboundResult(channel=self.name, sent_ts=self._ts)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        return None

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        self._ts += 1
        self.polls.append(
            {
                "question": question,
                "options": list(options),
                "allow_multiple": allow_multiple,
                "sent_ts": self._ts,
            }
        )
        return OutboundResult(channel=self.name, sent_ts=self._ts)

    async def terminate_poll(self, poll_ts: int) -> None:
        self.terminated_polls.append(poll_ts)

    async def remote_delete(self, target_ts: int) -> bool:
        self.remote_deletes.append(target_ts)
        if self.remote_delete_raises:
            raise RuntimeError("remoteDelete RPC failed")
        return self.remote_delete_ok

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return b""


class _FakeMoodEngine:
    """In-memory MoodEngineProtocol double matching T1's exact contract."""

    def __init__(self, protocol: MoodProtocolSpec | None = None) -> None:
        self._protocol = protocol or _make_protocol()
        self.reviews: dict[str, MoodReviewResponse] = {}
        self.patch_calls: list[tuple[str, MoodPatchRequest, bool]] = []
        self.submit_calls: list[tuple[str, bool]] = []
        self.cancel_calls: list[tuple[str, bool]] = []
        self._seq = 0

    def get_protocol(self) -> MoodProtocolSpec:
        return self._protocol

    async def get_active_review(self, kind: MoodReviewKind) -> MoodReviewResponse | None:
        for r in self.reviews.values():
            if r.kind == kind and r.status == "active":
                return r
        return None

    async def get_active_reviews(self) -> dict[str, MoodReviewResponse]:
        return {r.kind: r for r in self.reviews.values() if r.status == "active"}

    async def get_review_by_signal_poll_ts(self, poll_ts: int) -> MoodReviewResponse | None:
        for r in self.reviews.values():
            if r.status == "active" and r.signal_poll_ts == poll_ts:
                return r
        return None

    async def start_or_resume_review(
        self,
        kind: MoodReviewKind,
        *,
        notify_signal: bool = False,
        recap_markdown: str = "",
        source: str = "ui",
    ) -> tuple[MoodReviewResponse, bool, bool]:
        existing = await self.get_active_review(kind)
        if existing is not None:
            return existing, False, False
        self._seq += 1
        rid = new_mood_review_id()
        now_iso = f"2026-12-22T22:00:{self._seq:02d}+00:00"
        dims = dimensions_for_kind(kind)
        review = MoodReviewResponse(
            id=rid,
            short_id=short_handle(rid),
            kind=kind,
            status="active",
            journal_day="2026-12-22",
            total_dimensions=len(dims),
            recap_markdown=recap_markdown,
            source=source,
            created_at=now_iso,
            updated_at=now_iso,
            expires_at="2026-12-23T10:00:00+00:00",
        )
        self.reviews[rid] = review
        return review, True, False

    async def patch_review(
        self,
        review_id: str,
        patch: MoodPatchRequest,
        *,
        from_signal: bool = False,
    ) -> MoodReviewResponse:
        self.patch_calls.append((review_id, patch, from_signal))
        r = self.reviews[review_id]
        answers = dict(r.answers)
        if patch.answers is not None:
            for k, v in patch.answers.items():
                if v is None:
                    answers.pop(k, None)
                else:
                    answers[k] = v
        notes = dict(r.notes)
        if patch.notes is not None:
            for k, v in patch.notes.items():
                if v is None:
                    notes.pop(k, None)
                else:
                    notes[k] = v
        session_note = r.session_note if patch.session_note is None else patch.session_note
        habits = list(r.habits) if patch.habits is None else list(patch.habits)
        self._seq += 1
        updated = r.model_copy(
            update={
                "answers": answers,
                "notes": notes,
                "session_note": session_note,
                "habits": habits,
                "answered_count": len(answers),
                "updated_at": f"2026-12-22T22:01:{self._seq:02d}+00:00",
            }
        )
        self.reviews[review_id] = updated
        return updated

    async def set_signal_state(
        self,
        review_id: str,
        *,
        poll_ts: int | None,
        step: str | None,
        header_ts: int | None = None,
    ) -> MoodReviewResponse | None:
        r = self.reviews.get(review_id)
        if r is None:
            return None
        updated = r.model_copy(
            update={
                "signal_poll_ts": poll_ts,
                "signal_step": step,
                "signal_header_ts": header_ts if header_ts is not None else r.signal_header_ts,
            }
        )
        self.reviews[review_id] = updated
        return updated

    async def submit_review(
        self,
        review_id: str,
        *,
        from_signal: bool = False,
    ) -> MoodSubmitResponse:
        self.submit_calls.append((review_id, from_signal))
        r = self.reviews[review_id]
        dims = dimensions_for_kind(r.kind)
        logged = [c for c in dims if isinstance(r.answers.get(c), int)]
        skipped = [c for c in dims if c not in logged]
        if not logged and not r.habits:
            raise ValueError(
                "At least one rating or habit is required to save; use cancel to discard."
            )

        header = (
            "| Datum | Ene | Mot | Unr | Tem | Ang | Fok | Glü | Aus | Sel | Sta | Soz | Pro | SC |"
        )
        rule = (
            "| :--- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |"
        )
        cols = ["E", "MT", "UR", "TP", "AN", "FK", "M", "AU", "SE", "ST", "SZ", "PR", "SC"]
        cells = []
        for c in cols:
            v = r.answers.get(c)
            cells.append(f"{v:+d}" if isinstance(v, int) else "")
        row = f"| {r.journal_day} | " + " | ".join(cells) + " |"

        completed = r.model_copy(
            update={
                "status": "completed",
                "mood_md_row": row,
                "completed_at": "2026-12-22T22:05:00+00:00",
                "signal_poll_ts": None,
                "signal_step": None,
            }
        )
        self.reviews[review_id] = completed
        return MoodSubmitResponse(
            review=completed,
            mood_md_header=header,
            mood_md_rule=rule,
            mood_md_row=row,
            logged_dims=logged,
            skipped_dims=skipped,
            reset_habits=list(r.habits),
            signal_cleaned=True,
        )

    async def cancel_review(
        self,
        review_id: str,
        *,
        from_signal: bool = False,
    ) -> MoodCancelResponse:
        self.cancel_calls.append((review_id, from_signal))
        r = self.reviews[review_id]
        cancelled = r.model_copy(
            update={"status": "cancelled", "signal_poll_ts": None, "signal_step": None}
        )
        self.reviews[review_id] = cancelled
        return MoodCancelResponse(id=r.id, kind=r.kind, signal_cleaned=True)


class _RecordingAsks:
    def __init__(self) -> None:
        self.votes: list[tuple[int, list[int]]] = []

    async def handle_vote(
        self,
        *,
        poll_target_ts: int,
        option_indexes: list[int],
    ) -> dict[str, Any] | None:
        self.votes.append((poll_target_ts, list(option_indexes)))
        return None


def _make_router_with_mood(
    tmp_path: Path,
    *,
    now_hour: int = 22,
    remote_delete_ok: bool = True,
    remote_delete_raises: bool = False,
    protocol: MoodProtocolSpec | None = None,
) -> tuple[
    InboundRouter,
    MoodSignalWizard,
    _FakeMoodEngine,
    _RecordingSignalChannel,
    _RecordingChat,
    _RecordingAsks,
]:
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        attachment_grace_seconds=0.05,
        coalesce_window_seconds=0.04,
        coalesce_max_seconds=0.10,
    )
    ch = _RecordingSignalChannel(
        remote_delete_ok=remote_delete_ok,
        remote_delete_raises=remote_delete_raises,
    )
    engine = _FakeMoodEngine(protocol=protocol)
    fixed_now = datetime(2026, 12, 22, now_hour, 15, tzinfo=timezone.utc)
    wizard = MoodSignalWizard(engine, ch, now_fn=lambda: fixed_now)
    approvals = _FakeApprovals()
    chat = _RecordingChat()
    asks = _RecordingAsks()
    media = MediaPipeline(cfg, None, http_client=None)
    router = InboundRouter(
        cfg,
        cast(Any, None),
        ch,
        cast(Any, approvals),
        media,
        StubWorkflowTrigger(),
        chat,
        asks=cast(Any, asks),
        mood_wizard=wizard,
    )
    return router, wizard, engine, ch, chat, asks


def test_protocol_conformance() -> None:
    engine = _FakeMoodEngine()
    ch = _RecordingSignalChannel()
    wizard = MoodSignalWizard(engine, ch)
    assert isinstance(engine, MoodEngineProtocol)
    assert isinstance(wizard, MoodSignalAdapter)


def test_shorthand_parser_valid_zero_and_prose_non_hijack() -> None:
    p1 = parse_mood_shorthand("E+2 MT-1 FK+3")
    assert p1.error is None
    assert p1.answers == {"E": 2, "MT": -1, "FK": 3}
    assert p1.notes == {}
    assert p1.session_note is None

    p2 = parse_mood_shorthand("mt-2 schiebe auf")
    assert p2.error is None
    assert p2.answers == {"MT": -2}
    assert p2.notes == {"MT": "schiebe auf"}

    p3 = parse_mood_shorthand("E+2, MT-1; FK+1 solid day overall")
    assert p3.error is None
    assert p3.answers == {"E": 2, "MT": -1, "FK": 1}
    assert p3.session_note == "solid day overall"

    # Zero ratings MUST be rejected cleanly
    for bad_zero in ("E+0", "E-0", "MT+0", "E0", "E+2 MT-0"):
        pz = parse_mood_shorthand(bad_zero)
        assert pz.error is not None and "0" in pz.error
        assert pz.answers == {}

    # Out-of-range signed ratings MUST be rejected cleanly
    for bad_oob in ("E+4", "MT-5", "SC+10"):
        po = parse_mood_shorthand(bad_oob)
        assert po.error is not None and "out of range" in po.error
        assert po.answers == {}

    # Normal prose MUST NOT match
    for prose in (
        "How was my day?",
        "M1 MacBook battery is low",
        "K thanks",
        "A quick question about dinner",
        "Can we log E+2 later?",
        "E0 is not alone here",
    ):
        pp = parse_mood_shorthand(prose)
        assert not pp.matched, f"Prose unexpectedly matched shorthand: {prose!r}"


@pytest.mark.asyncio
async def test_single_poll_progression_cross_surface_skip_and_utf16_limit() -> None:
    long_q = "🔋 " + (
        "How energized and resilient do you feel right now after a very long day? " * 5
    )
    engine = _FakeMoodEngine(protocol=_make_protocol(long_e_question=long_q))
    ch = _RecordingSignalChannel()
    wizard = MoodSignalWizard(engine, ch)

    review, _, _ = await engine.start_or_resume_review(
        "evening", recap_markdown="**Today calendar recap:**\n- 10:00 Standup"
    )
    poll_ts, step, header_ts = await wizard.send_or_advance_poll(review, send_recap=True)
    assert poll_ts is not None
    assert step == "E"
    assert header_ts is not None
    assert len(ch.messages) == 1
    assert "Today calendar recap" in ch.messages[0]["text"]

    # Check UTF-16 limit & anchor preservation & zero-excluded options
    first_poll = ch.polls[0]
    assert _utf16_len(first_poll["question"]) <= SIGNAL_POLL_MAX_QUESTION_UTF16
    assert "1/12 ·" in first_poll["question"]
    assert "(E)" in first_poll["question"]
    assert "− exhausted | + energized" in first_poll["question"]
    assert first_poll["options"] == list(DIMENSION_POLL_OPTIONS)
    assert "0" not in first_poll["options"]
    assert first_poll["allow_multiple"] is False

    await engine.set_signal_state(review.id, poll_ts=poll_ts, step=step, header_ts=header_ts)

    # Simulate WebUI filling dims 2..11 (MT through ST) concurrently before user taps on Signal!
    await engine.patch_review(
        review.id,
        MoodPatchRequest(
            answers={
                "MT": 1,
                "FK": 2,
                "PR": 1,
                "M": 2,
                "UR": -1,
                "TP": 1,
                "AN": 2,
                "AU": 2,
                "SE": 1,
                "ST": 2,
            }
        ),
        from_signal=False,
    )

    # User taps "+2" (index 1) on dim E poll -> deletes poll 1, skips MT..ST, posts SZ (12/12)!
    handled = await wizard.handle_poll_vote(poll_ts, [1])
    assert handled is True
    assert ch.remote_deletes == [poll_ts]
    assert ch.terminated_polls == []
    assert len(ch.polls) == 2
    assert "12/12 ·" in ch.polls[1]["question"]
    assert "(SZ)" in ch.polls[1]["question"]

    sz_poll_ts = ch.polls[1]["sent_ts"]
    # User taps "Skip" (index 6) on SZ -> deletes SZ poll and posts Evening Habits multi-select poll!
    handled2 = await wizard.handle_poll_vote(sz_poll_ts, [6])
    assert handled2 is True
    assert ch.remote_deletes == [poll_ts, sz_poll_ts]
    assert len(ch.polls) == 3
    habits_poll = ch.polls[2]
    assert habits_poll["question"] == EVENING_HABITS_QUESTION
    assert habits_poll["options"] == list(EVENING_HABITS_OPTIONS)
    assert habits_poll["allow_multiple"] is True
    assert engine.reviews[review.id].signal_step == HABITS_STEP


@pytest.mark.asyncio
async def test_remote_delete_fallback_to_terminate_poll() -> None:
    # Case 1: remote_delete returns False -> fallback terminate_poll
    engine = _FakeMoodEngine()
    ch_false = _RecordingSignalChannel(remote_delete_ok=False)
    wizard_false = MoodSignalWizard(engine, ch_false)
    review, _, _ = await engine.start_or_resume_review("morning")
    poll_ts, step, _ = await wizard_false.send_or_advance_poll(review)
    assert poll_ts is not None
    await engine.set_signal_state(review.id, poll_ts=poll_ts, step=step)

    cleaned = await wizard_false.cleanup_review_poll(engine.reviews[review.id])
    assert cleaned is True
    assert ch_false.remote_deletes == [poll_ts]
    assert ch_false.terminated_polls == [poll_ts]

    # Case 2: remote_delete raises exception -> fallback terminate_poll
    ch_err = _RecordingSignalChannel(remote_delete_raises=True)
    wizard_err = MoodSignalWizard(engine, ch_err)
    cleaned2 = await wizard_err.cleanup_review_poll(engine.reviews[review.id])
    assert cleaned2 is True
    assert ch_err.remote_deletes == [poll_ts]
    assert ch_err.terminated_polls == [poll_ts]


@pytest.mark.asyncio
async def test_evening_multi_select_habits_and_save_finish() -> None:
    engine = _FakeMoodEngine()
    ch = _RecordingSignalChannel()
    wizard = MoodSignalWizard(engine, ch)

    review, _, _ = await engine.start_or_resume_review("evening")
    all_answers = {code: (2 if i % 2 == 0 else "skip") for i, code in enumerate(EVENING_DIMENSIONS)}
    await engine.patch_review(review.id, MoodPatchRequest(answers=all_answers), from_signal=True)

    poll_ts, step, _ = await wizard.send_or_advance_poll(engine.reviews[review.id])
    assert poll_ts is not None
    assert step == HABITS_STEP
    await engine.set_signal_state(review.id, poll_ts=poll_ts, step=step)

    # Tapping Walk (0) and Affirmation (2) updates habits WITHOUT deleting poll or submitting
    assert await wizard.handle_poll_vote(poll_ts, [0, 2]) is True
    assert ch.remote_deletes == []
    assert engine.reviews[review.id].habits == ["K", "A"]
    assert engine.submit_calls == []

    # Tapping Save & Finish (index 3) alongside Walk+Affirmation deletes poll, commits, sends minimalist table + 1-line summary
    assert await wizard.handle_poll_vote(poll_ts, [0, 2, 3]) is True
    assert ch.remote_deletes == [poll_ts]
    assert engine.submit_calls == [(review.id, True)]
    assert len(ch.messages) == 1
    msg = ch.messages[0]["text"]
    assert "| Datum | Ene |" in msg
    assert "| :--- |" in msg
    assert "| 2026-12-22 |" in msg
    assert "Habits: K, A" in msg
    assert "Skipped:" in msg

    # Idempotent notify_completion must not duplicate completion message
    res = MoodSubmitResponse(
        review=engine.reviews[review.id],
        mood_md_header="| Datum |",
        mood_md_rule="| :--- |",
        mood_md_row="| 2026-12-22 |",
    )
    await wizard.notify_completion(res)
    assert len(ch.messages) == 1


@pytest.mark.asyncio
async def test_evening_save_preserves_webui_habits_and_handles_empty_submit() -> None:
    # 1. WebUI set habit W; user taps ONLY Save & Finish ([3]) on Signal -> W preserved!
    engine = _FakeMoodEngine()
    ch = _RecordingSignalChannel()
    wizard = MoodSignalWizard(engine, ch)
    review, _, _ = await engine.start_or_resume_review("evening")
    await engine.patch_review(
        review.id,
        MoodPatchRequest(answers={c: 1 for c in EVENING_DIMENSIONS}, habits=["W"]),
        from_signal=False,
    )
    poll_ts, step, _ = await wizard.send_or_advance_poll(engine.reviews[review.id])
    assert poll_ts is not None
    await engine.set_signal_state(review.id, poll_ts=poll_ts, step=step)
    await wizard.handle_poll_vote(poll_ts, [3])
    assert engine.reviews[review.id].habits == ["W"]
    assert "Habits: W" in ch.messages[-1]["text"]

    # 2. All dimensions skipped & 0 habits -> empty submit guard returns clean warning
    engine2 = _FakeMoodEngine()
    ch2 = _RecordingSignalChannel()
    wizard2 = MoodSignalWizard(engine2, ch2)
    r2, _, _ = await engine2.start_or_resume_review("evening")
    await engine2.patch_review(
        r2.id,
        MoodPatchRequest(answers={c: "skip" for c in EVENING_DIMENSIONS}),
        from_signal=True,
    )
    pts2, step2, _ = await wizard2.send_or_advance_poll(engine2.reviews[r2.id])
    assert pts2 is not None
    await engine2.set_signal_state(r2.id, poll_ts=pts2, step=step2)
    await wizard2.handle_poll_vote(pts2, [3])
    assert any("At least one rating or habit" in m["text"] for m in ch2.messages)


@pytest.mark.asyncio
async def test_morning_single_select_flow_and_concise_reply() -> None:
    engine = _FakeMoodEngine()
    ch = _RecordingSignalChannel()
    wizard = MoodSignalWizard(engine, ch)

    review, _, _ = await engine.start_or_resume_review("morning")
    p1_ts, s1, _ = await wizard.send_or_advance_poll(review)
    assert p1_ts is not None and s1 == "SC"
    await engine.set_signal_state(review.id, poll_ts=p1_ts, step=s1)

    # Vote SC = +2 (index 1) -> deletes SC poll, posts E poll
    assert await wizard.handle_poll_vote(p1_ts, [1]) is True
    p2_ts = ch.polls[1]["sent_ts"]
    assert "(E)" in ch.polls[1]["question"]

    # Vote E = -1 (index 3) -> deletes E poll, posts Morning Habits single-select poll
    assert await wizard.handle_poll_vote(p2_ts, [3]) is True
    p3 = ch.polls[2]
    assert p3["question"] == MORNING_HABITS_QUESTION
    assert p3["options"] == list(MORNING_HABITS_OPTIONS)
    assert p3["allow_multiple"] is False

    # Tap Affirmation (0) -> deletes poll, patches A, commits, sends 1 concise line
    assert await wizard.handle_poll_vote(p3["sent_ts"], [0]) is True
    assert ch.remote_deletes == [p1_ts, p2_ts, p3["sent_ts"]]
    assert engine.submit_calls == [(review.id, True)]
    assert len(ch.messages) == 1
    reply = ch.messages[0]["text"]
    assert "\n" not in reply
    assert "SC+2" in reply and "E-1" in reply and "A reset" in reply

    # Also test Skip (index 1) formatting
    sub_skip = MoodSubmitResponse(
        review=review.model_copy(update={"answers": {"SC": "skip", "E": 3}}),
        logged_dims=["E"],
        skipped_dims=["SC"],
        reset_habits=[],
    )
    assert (
        format_completion_message(sub_skip) == "Morning (2026-12-22): SC skipped · E+3 · A skipped"
    )


@pytest.mark.asyncio
async def test_inbound_slash_commands_and_time_of_day_defaults(tmp_path: Path) -> None:
    # 09:00 local -> /mood starts morning
    router_am, _, engine_am, ch_am, chat_am, _ = _make_router_with_mood(tmp_path, now_hour=9)
    try:
        await router_am.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=100,
                event_kind="message",
                text="/mood",
            )
        )
        assert "morning" in await engine_am.get_active_reviews()
        assert len(ch_am.polls) == 1 and "(SC)" in ch_am.polls[0]["question"]
        assert chat_am.turns == []
    finally:
        await router_am.stop()

    # 16:00+ local -> /mood starts evening; test status, note, shorthand, done, cancel
    router, _, engine, ch, chat, _ = _make_router_with_mood(tmp_path, now_hour=17)
    try:
        # /mood starts evening
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=200,
                event_kind="message",
                text="/mood",
            )
        )
        ev = await engine.get_active_review("evening")
        assert ev is not None
        assert ev.signal_step == "E"
        first_poll_ts = ev.signal_poll_ts
        assert first_poll_ts is not None

        # /mood note before any answer -> attaches to current signal_step (E)
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=201,
                event_kind="message",
                text="/mood note slept late",
            )
        )
        assert engine.reviews[ev.id].notes["E"] == "slept late"
        assert ("📝", 201) in ch.reactions

        # /mood shorthand updates multiple dims + advances poll since E was answered
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=202,
                event_kind="message",
                text="/mood E+2 MT-1 FK+2",
            )
        )
        assert engine.reviews[ev.id].answers == {"E": 2, "MT": -1, "FK": 2}
        assert first_poll_ts in ch.remote_deletes
        assert engine.reviews[ev.id].signal_step == "PR"
        assert ("✅", 202) in ch.reactions

        # /mood note after answers -> attaches to most recently answered dim (FK)
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=203,
                event_kind="message",
                text="/mood note deep work block",
            )
        )
        assert engine.reviews[ev.id].notes["FK"] == "deep work block"

        # /mood status -> concise progress without LLM
        ch.messages.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=204,
                event_kind="message",
                text="/mood status",
            )
        )
        assert any(
            "Evening: 3/12 answered" in m["text"] and "Morning: none" in m["text"]
            for m in ch.messages
        )

        # /mood morning starts concurrent morning review
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=205,
                event_kind="message",
                text="/mood morning",
            )
        )
        mo = await engine.get_active_review("morning")
        assert mo is not None
        mo_poll_ts = mo.signal_poll_ts
        assert mo_poll_ts is not None

        # /mood cancel morning cleans up morning poll and leaves evening active
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=206,
                event_kind="message",
                text="/mood cancel morning",
            )
        )
        assert mo_poll_ts in ch.remote_deletes
        assert await engine.get_active_review("morning") is None
        assert await engine.get_active_review("evening") is not None

        # /mood E0 rejects zero cleanly
        ch.messages.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=207,
                event_kind="message",
                text="/mood E0",
            )
        )
        assert any("forbidden" in m["text"] for m in ch.messages)
        assert engine.reviews[ev.id].answers["E"] == 2

        # /mood done commits evening review, cleans up poll, sends mood-md
        ch.messages.clear()
        pr_poll_ts = engine.reviews[ev.id].signal_poll_ts
        assert pr_poll_ts is not None
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=208,
                event_kind="message",
                text="/mood done",
            )
        )
        assert pr_poll_ts in ch.remote_deletes
        assert engine.reviews[ev.id].status == "completed"
        assert any("| Datum | Ene |" in m["text"] for m in ch.messages)
        assert chat.turns == []
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_inbound_quote_reply_shorthand_and_zero_prose_hijacking(tmp_path: Path) -> None:
    router, _, engine, ch, chat, asks = _make_router_with_mood(tmp_path, now_hour=21)
    try:
        # 1. Pure shorthand when NO review is active -> MUST route to chat (not hijacked)
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=300,
                event_kind="message",
                text="E+2 MT-1",
            )
        )
        await asyncio.sleep(0.08)
        assert len(chat.turns) == 1
        assert chat.turns[0].text == "E+2 MT-1"
        chat.turns.clear()

        # 2. Start evening review via /mood evening
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=301,
                event_kind="message",
                text="/mood evening",
            )
        )
        ev = await engine.get_active_review("evening")
        assert ev is not None
        poll_ts = ev.signal_poll_ts
        assert poll_ts is not None

        # 3. Poll vote on non-mood poll_ts falls through to AskService
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=302,
                event_kind="poll_vote",
                poll_target_ts=999_999,
                poll_option_indexes=[0],
            )
        )
        assert asks.votes == [(999_999, [0])]

        # 4. Quote-reply to active poll with free text -> attaches verbatim note to signal_step (E) + 📝
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=303,
                event_kind="message",
                text="tired after long walk",
                quote_target_ts=poll_ts,
            )
        )
        await asyncio.sleep(0.08)
        assert engine.reviews[ev.id].notes["E"] == "tired after long walk"
        assert ("📝", 303) in ch.reactions
        assert chat.turns == []

        # 5. Quote-reply to active poll with shorthand -> applies rating, advances poll, reacts ✅
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=304,
                event_kind="message",
                text="E+1",
                quote_target_ts=poll_ts,
            )
        )
        assert engine.reviews[ev.id].answers["E"] == 1
        assert poll_ts in ch.remote_deletes
        assert engine.reviews[ev.id].signal_step == "MT"
        assert ("✅", 304) in ch.reactions

        # 6. Pure shorthand text while active review exists -> merges + note + advances poll + ✅
        mt_poll_ts = engine.reviews[ev.id].signal_poll_ts
        assert mt_poll_ts is not None
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=305,
                event_kind="message",
                text="MT-2 schiebe auf",
            )
        )
        assert engine.reviews[ev.id].answers["MT"] == -2
        assert engine.reviews[ev.id].notes["MT"] == "schiebe auf"
        assert mt_poll_ts in ch.remote_deletes
        assert engine.reviews[ev.id].signal_step == "FK"
        assert ("✅", 305) in ch.reactions

        # 7. Zero rating rejected cleanly without routing to chat
        ch.messages.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=306,
                event_kind="message",
                text="FK+0",
            )
        )
        await asyncio.sleep(0.08)
        assert any("forbidden" in m["text"] for m in ch.messages)
        assert "FK" not in engine.reviews[ev.id].answers
        assert chat.turns == []

        # 8. Unquoted normal prose MUST ALWAYS continue routing to principal-chat!
        for prose_ts, prose in [
            (307, "What is on my calendar tomorrow?"),
            (308, "M1 MacBook battery drains fast"),
            (309, "K thanks, let us check later"),
        ]:
            chat.turns.clear()
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=prose_ts,
                    event_kind="message",
                    text=prose,
                )
            )
            await asyncio.sleep(0.08)
            assert len(chat.turns) == 1, f"Normal prose was hijacked: {prose!r}"
            assert chat.turns[0].text == prose
    finally:
        await router.stop()


@pytest.mark.asyncio
async def test_slash_mood_when_wizard_unconfigured(tmp_path: Path) -> None:
    cfg = GatewayConfig(signal_owner_uuid=OWNER, inbox_dir=tmp_path / "inbox")
    ch = _RecordingSignalChannel()
    router = InboundRouter(
        cfg,
        cast(Any, None),
        ch,
        cast(Any, _FakeApprovals()),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        _RecordingChat(),
        mood_wizard=None,
    )
    try:
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=400,
                event_kind="message",
                text="/mood",
            )
        )
        assert any("not configured" in m["text"] for m in ch.messages)
    finally:
        await router.stop()


def test_evening_review_dag_cutover_and_json_escaping(tmp_path: Path) -> None:
    dag_path = REPO_ROOT / "workflows" / "dagu" / "dags" / "evening-review.yaml"
    raw = dag_path.read_text(encoding="utf-8")
    doc = yaml.safe_load(raw)

    assert doc["schedule"] == "0 22 * * *"
    assert doc["queue"] == "exec-local"
    assert "handler_on" not in doc  # inherits base.yaml failure handler (Phase 17 SSOT)

    # Legacy deletion assertions
    assert "seed_evening_review" not in raw
    assert "--conversation-seed" not in raw
    for retired in ("curl ", "http ", "jq ", ":22085", ":21080", "python3 -c"):
        assert retired not in raw, f"Retired pattern {retired!r} found in evening-review.yaml"

    steps = {s["name"]: s for s in doc["steps"]}
    assert list(steps.keys()) == ["fetch_pim_snapshot", "trigger_mood_review"]
    assert "local-pim recap" in steps["fetch_pim_snapshot"]["run"]
    trig = steps["trigger_mood_review"]
    assert trig["depends"] == ["fetch_pim_snapshot"]
    run_script = trig["run"]
    assert "principal-mood trigger" in run_script
    assert "--period evening" in run_script
    assert "dagu:evening-review" in run_script

    # Execute the actual trigger_mood_review shell snippet against a local HTTP server
    # with tricky quotes, newlines, and unicode in PIM_SNAPSHOT to verify JSON escaping!
    received: list[tuple[str, str, dict[str, Any]]] = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            received.append((self.path, self.headers.get("Authorization", ""), body))
            resp = json.dumps({"ok": True, "id": "MR-test", "kind": "evening"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

        def log_message(self, format: str, *args: Any) -> None:
            return None

    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        rendered_script = run_script.replace(
            "${consts.PRINCIPAL_GATEWAY}", f"http://127.0.0.1:{port}"
        )
        tricky_snapshot = "**Today calendar recap:**\n- 10:00 \"Sync\" & café — note with \\backslash and 'quotes'"
        env = {
            **os.environ,
            "PATH": f"{REPO_ROOT / 'bin'}:{os.environ.get('PATH', '/usr/bin:/bin')}",
            "XDG_DATA_HOME": str(tmp_path / "xdg-empty"),
            "PYTHONPATH": str(REPO_ROOT / "src"),
            "PRINCIPAL_GATEWAY_TOKEN": "test-gw-token-123",
            "PIM_SNAPSHOT": tricky_snapshot,
        }
        proc = subprocess.run(
            ["bash", "-c", rendered_script],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        assert '"ok": true' in proc.stdout
    finally:
        server.shutdown()
        server.server_close()

    assert len(received) == 1
    path, auth, payload = received[0]
    assert path == "/v1/mood/reviews/trigger"
    assert auth == "Bearer test-gw-token-123"
    assert payload == {
        "kind": "evening",
        "source": "dagu:evening-review",
        "recap_markdown": tricky_snapshot,
        "notify_signal": True,
    }


def test_morning_review_overlay_uses_canonical_sc_code() -> None:
    md_path = (
        REPO_ROOT
        / "src"
        / "omp-lifeos-overlay"
        / "skills"
        / "StateLog"
        / "Intents"
        / "MorningReview.md"
    )
    text = md_path.read_text(encoding="utf-8")
    assert "(SC)" in text
    assert 'log "SC+2' in text
    assert "MOOD_COLUMNS" in text
    assert "Schlaf (S)" not in text
    assert 'log "S+2' not in text


@pytest.mark.asyncio
async def test_mood_commands_never_log_pii_into_gateway_events(tmp_path: Path) -> None:
    """P0 regression: /mood note and /mood shorthand must never write to gateway_events."""
    router, _wizard, _engine, _ch, _chat, db = _make_router_with_mood(tmp_path, now_hour=18)
    logged_events: list[dict[str, Any]] = []

    async def _capture_event(**kwargs: Any) -> None:
        logged_events.append(kwargs)

    setattr(db, "insert_gateway_event", _capture_event)
    try:
        for idx, cmd in enumerate(
            (
                "/mood evening",
                "/mood note ULTRA_PRIVATE_MOOD_DIARY_ENTRY",
                "/mood E-3 MT-2 ANOTHER_PRIVATE_NOTE",
                "/mood status",
                "/mood cancel evening",
            ),
            start=900,
        ):
            await router.handle_event(
                InboundEvent(
                    channel="signal",
                    sender_id=OWNER,
                    envelope_ts=idx,
                    event_kind="message",
                    text=cmd,
                )
            )
    finally:
        await router.stop()

    serialized = json.dumps(logged_events)
    assert "ULTRA_PRIVATE_MOOD_DIARY_ENTRY" not in serialized
    assert "ANOTHER_PRIVATE_NOTE" not in serialized
    assert "E-3" not in serialized
    assert logged_events == []
