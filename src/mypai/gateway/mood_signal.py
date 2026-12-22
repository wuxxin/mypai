"""Self-cleaning single-poll Signal Mood Review wizard & slash/shorthand handlers.

Implements ``MoodSignalAdapter`` from ``mood_schemas.py`` with zero LLM calls:
- Single-poll dimension progression (``remote_delete`` with ``terminate_poll`` fallback)
- Multi-select Evening Habits poll with explicit ``✅ Save & Finish`` trigger
- Single-select Morning Habits poll with immediate commit
- ``/mood`` slash commands, swipe-reply notes, and strict pure-shorthand parsing
  that never hijacks normal unquoted ``principal-chat`` prose.
"""

from __future__ import annotations

import logging
import re
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol, runtime_checkable

from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.channels.signal import (
    SIGNAL_POLL_MAX_QUESTION_UTF16,
    _truncate_utf16,
    _utf16_len,
    prepare_signal_poll,
)
from mypai.gateway.mood_schemas import (
    ALL_MOOD_DIMENSIONS,
    EVENING_DIMENSIONS,
    MORNING_DIMENSIONS,
    MoodAnswerValue,
    MoodCancelResponse,
    MoodDimensionSpec,
    MoodHabitCode,
    MoodPatchRequest,
    MoodProtocolSpec,
    MoodReviewKind,
    MoodReviewResponse,
    MoodSubmitResponse,
    dimensions_for_kind,
)

log = logging.getLogger(__name__)

HABITS_STEP = "HABITS"

DIMENSION_POLL_OPTIONS: tuple[str, ...] = ("+3", "+2", "+1", "-1", "-2", "-3", "Skip")
_DIMENSION_OPTION_VALUES: dict[int, MoodAnswerValue] = {
    0: 3,
    1: 2,
    2: 1,
    3: -1,
    4: -2,
    5: -3,
    6: "skip",
}

EVENING_HABITS_QUESTION = "Habits · Tap done habits, then Save & Finish"
EVENING_HABITS_OPTIONS: tuple[str, ...] = (
    "Walk (K)",
    "Workout (W)",
    "Affirmation (A)",
    "✅ Save & Finish",
)
_EVENING_HABIT_INDEX_MAP: dict[int, MoodHabitCode] = {0: "K", 1: "W", 2: "A"}
EVENING_SAVE_OPTION_INDEX = 3

MORNING_HABITS_QUESTION = "Morning Habit · Affirmation done?"
MORNING_HABITS_OPTIONS: tuple[str, ...] = ("Affirmation (A)", "Skip")

# Sort longest codes first so 2-letter codes (MT, SC, ...) match before 1-letter (M, E).
_SORTED_CODES = "|".join(sorted(ALL_MOOD_DIMENSIONS, key=lambda c: (-len(c), c)))
_SIGNED_TOKEN_RE = re.compile(rf"^({_SORTED_CODES})([+-])([0-9]+)$", re.IGNORECASE)
_UNSIGNED_ZERO_RE = re.compile(rf"^({_SORTED_CODES})0$", re.IGNORECASE)
_TOKEN_SCAN_RE = re.compile(r"\S+")


@runtime_checkable
class MoodEngineProtocol(Protocol):
    """Structural protocol matching T1's ``MoodReviewEngine`` public methods."""

    def get_protocol(self) -> MoodProtocolSpec: ...

    async def get_active_review(self, kind: MoodReviewKind) -> MoodReviewResponse | None: ...

    async def get_active_reviews(self) -> dict[str, MoodReviewResponse]: ...

    async def get_review_by_signal_poll_ts(self, poll_ts: int) -> MoodReviewResponse | None: ...

    async def start_or_resume_review(
        self,
        kind: MoodReviewKind,
        *,
        notify_signal: bool = False,
        recap_markdown: str = "",
        source: str = "ui",
    ) -> tuple[MoodReviewResponse, bool, bool]: ...

    async def patch_review(
        self,
        review_id: str,
        patch: MoodPatchRequest,
        *,
        from_signal: bool = False,
    ) -> MoodReviewResponse: ...

    async def set_signal_state(
        self,
        review_id: str,
        *,
        poll_ts: int | None,
        step: str | None,
        header_ts: int | None = None,
    ) -> MoodReviewResponse | None: ...

    async def submit_review(
        self,
        review_id: str,
        *,
        from_signal: bool = False,
    ) -> MoodSubmitResponse: ...

    async def cancel_review(
        self,
        review_id: str,
        *,
        from_signal: bool = False,
    ) -> MoodCancelResponse: ...


@dataclass(slots=True)
class ParsedShorthand:
    """Result of parsing signed mood shorthand (e.g. ``E+2 MT-1`` or ``MT-2 schiebe auf``)."""

    answers: dict[str, MoodAnswerValue]
    notes: dict[str, str]
    session_note: str | None = None
    error: str | None = None

    @property
    def matched(self) -> bool:
        return bool(self.answers) or self.error is not None


def parse_mood_shorthand(
    text: str,
    *,
    allow_unsigned_zero: bool = False,
) -> ParsedShorthand:
    """Parse leading signed ``<CODE><±1..3>`` tokens and optional verbatim trailing note.

    Strict against false positives so normal prose (e.g. ``"M1 MacBook"`` or ``"K thanks"``)
    never matches. Explicit zero ratings (``E+0``, ``E-0``, or standalone/command ``E0``)
    return a clean ``error`` instead of silently passing through or coercing.
    """
    stripped = text.strip()
    if not stripped:
        return ParsedShorthand(answers={}, notes={})

    matches = list(_TOKEN_SCAN_RE.finditer(stripped))
    answers: dict[str, MoodAnswerValue] = {}
    last_end = 0
    matched_count = 0

    for idx, tok_match in enumerate(matches):
        raw_tok = tok_match.group(0)
        clean_tok = raw_tok.rstrip(",;")

        m_signed = _SIGNED_TOKEN_RE.match(clean_tok)
        if m_signed is not None:
            code = m_signed.group(1).upper()
            sign = m_signed.group(2)
            mag = int(m_signed.group(3))
            if mag == 0:
                return ParsedShorthand(
                    answers={},
                    notes={},
                    error=(
                        f"Rating 0 for {code} is forbidden — use -3..-1 or +1..+3 (or tap Skip)."
                    ),
                )
            if mag < 1 or mag > 3:
                return ParsedShorthand(
                    answers={},
                    notes={},
                    error=(
                        f"Rating {sign}{mag} for {code} is out of range — allowed: -3..-1 and +1..+3."
                    ),
                )
            val: MoodAnswerValue = _DIMENSION_OPTION_VALUES[
                {3: 0, 2: 1, 1: 2, -1: 3, -2: 4, -3: 5}[mag if sign == "+" else -mag]
            ]
            answers[code] = val
            last_end = tok_match.end()
            matched_count += 1
            continue

        m_zero = _UNSIGNED_ZERO_RE.match(clean_tok)
        if m_zero is not None and (allow_unsigned_zero or len(matches) == 1 or matched_count > 0):
            code = m_zero.group(1).upper()
            return ParsedShorthand(
                answers={},
                notes={},
                error=f"Rating 0 for {code} is forbidden — use -3..-1 or +1..+3 (or tap Skip).",
            )

        # First non-rating token ends the shorthand prefix; remaining text is trailing note
        if idx == 0:
            return ParsedShorthand(answers={}, notes={})
        break

    if not answers:
        return ParsedShorthand(answers={}, notes={})

    trailing = stripped[last_end:].strip()
    notes: dict[str, str] = {}
    session_note: str | None = None
    if trailing:
        if len(answers) == 1:
            sole_code = next(iter(answers))
            notes[sole_code] = trailing
        else:
            session_note = trailing

    return ParsedShorthand(answers=answers, notes=notes, session_note=session_note)


def format_completion_message(result: MoodSubmitResponse) -> str:
    """Format the minimalist completion reply (zero commentary, advice, or charts)."""
    review = result.review
    if review.kind == "morning":
        parts: list[str] = []
        for code in MORNING_DIMENSIONS:
            val = review.answers.get(code)
            if isinstance(val, int):
                parts.append(f"{code}{val:+d}")
            else:
                parts.append(f"{code} skipped")
        if "A" in result.reset_habits:
            parts.append("A reset")
        else:
            parts.append("A skipped")
        return f"Morning ({review.journal_day}): " + " · ".join(parts)

    table_lines = [
        line.strip()
        for line in (result.mood_md_header, result.mood_md_rule, result.mood_md_row)
        if line and line.strip()
    ]
    total = review.total_dimensions or len(EVENING_DIMENSIONS)
    skipped_str = ", ".join(result.skipped_dims) if result.skipped_dims else "none"
    habits_str = ", ".join(result.reset_habits) if result.reset_habits else "none"
    summary_line = (
        f"Logged: {len(result.logged_dims)}/{total} · Skipped: {skipped_str} · Habits: {habits_str}"
    )
    if table_lines:
        return "```\n" + "\n".join(table_lines) + "\n```\n" + summary_line
    return summary_line


def _default_local_now() -> datetime:
    return datetime.now().astimezone()


class MoodSignalWizard:
    """Self-cleaning single-poll Signal Mood Review wizard (implements ``MoodSignalAdapter``)."""

    def __init__(
        self,
        engine: MoodEngineProtocol,
        channel: ChannelAdapter,
        *,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self._engine = engine
        self._channel = channel
        self._now_fn = now_fn or _default_local_now
        self._last_answered_dim: dict[str, str] = {}
        self._notified_review_ids: deque[str] = deque(maxlen=64)

    def _default_kind_for_now(self) -> MoodReviewKind:
        return "evening" if self._now_fn().hour >= 16 else "morning"

    def _ordered_dimension_specs(self, kind: MoodReviewKind) -> list[MoodDimensionSpec]:
        protocol = self._engine.get_protocol()
        kind_spec = protocol.evening if kind == "evening" else protocol.morning
        by_code: dict[str, MoodDimensionSpec] = {}
        for block in kind_spec.blocks:
            for dim in block.dimensions:
                by_code[dim.code.upper()] = dim
        ordered: list[MoodDimensionSpec] = []
        for code in dimensions_for_kind(kind):
            spec = by_code.get(code)
            if spec is not None:
                ordered.append(spec)
            else:
                ordered.append(
                    MoodDimensionSpec(
                        code=code,
                        name=code,
                        label=code,
                        question=code,
                        neg_anchor="-3",
                        pos_anchor="+3",
                    )
                )
        return ordered

    def _next_step_for_review(self, review: MoodReviewResponse) -> str:
        for code in dimensions_for_kind(review.kind):
            if code not in review.answers:
                return code
        return HABITS_STEP

    def _format_dimension_question(
        self,
        review: MoodReviewResponse,
        code: str,
    ) -> str:
        specs = self._ordered_dimension_specs(review.kind)
        total = len(specs)
        dim_idx = 1
        dim_spec: MoodDimensionSpec | None = None
        for i, spec in enumerate(specs, start=1):
            if spec.code.upper() == code:
                dim_idx = i
                dim_spec = spec
                break
        if dim_spec is None:
            return f"{dim_idx}/{total} · {code} ({code})"

        title = (dim_spec.question or dim_spec.name or dim_spec.label or dim_spec.code).strip()
        neg = (dim_spec.neg_anchor or "-3").strip()
        pos = (dim_spec.pos_anchor or "+3").strip()
        anchor_line = f"− {neg} | + {pos}"
        prefix = f"{dim_idx}/{total} · "
        suffix = f" ({dim_spec.code})"
        full = f"{prefix}{title}{suffix}\n{anchor_line}"

        if _utf16_len(full) <= SIGNAL_POLL_MAX_QUESTION_UTF16:
            return full

        # Preserve progress prefix, code suffix, and anchor line before truncating title
        overhead = _utf16_len(f"{prefix}{suffix}\n{anchor_line}")
        title_budget = SIGNAL_POLL_MAX_QUESTION_UTF16 - overhead
        if title_budget >= 10:
            trimmed_title = _truncate_utf16(title, title_budget)
            return f"{prefix}{trimmed_title}{suffix}\n{anchor_line}"
        return _truncate_utf16(full, SIGNAL_POLL_MAX_QUESTION_UTF16)

    async def _cleanup_poll_ts(self, poll_ts: int) -> bool:
        """Delete a Signal poll via ``remote_delete``, falling back to ``terminate_poll``."""
        remote_delete = getattr(self._channel, "remote_delete", None)
        if callable(remote_delete):
            try:
                ok = await remote_delete(poll_ts)
                if ok:
                    return True
                log.warning(
                    "remote_delete returned False for mood poll ts=%s; falling back to terminate_poll",
                    poll_ts,
                )
            except Exception:
                log.warning(
                    "remote_delete failed for mood poll ts=%s; falling back to terminate_poll",
                    poll_ts,
                    exc_info=True,
                )

        terminate_poll = getattr(self._channel, "terminate_poll", None)
        if callable(terminate_poll):
            try:
                await terminate_poll(poll_ts)
                return True
            except Exception:
                log.warning(
                    "terminate_poll failed for mood poll ts=%s",
                    poll_ts,
                    exc_info=True,
                )
        return False

    async def cleanup_review_poll(self, review: MoodReviewResponse) -> bool:
        """Delete (fallback terminate) any open Signal poll associated with *review*."""
        if review.signal_poll_ts is None:
            return False
        return await self._cleanup_poll_ts(review.signal_poll_ts)

    async def send_or_advance_poll(
        self,
        review: MoodReviewResponse,
        *,
        send_recap: bool = False,
    ) -> tuple[int | None, str | None, int | None]:
        """Post the next unanswered Signal poll; returns ``(poll_ts, step, header_ts)``."""
        header_ts = review.signal_header_ts
        if send_recap and review.recap_markdown.strip() and header_ts is None:
            icon = "🌙" if review.kind == "evening" else "☀️"
            label = "Evening Review" if review.kind == "evening" else "Morning Review"
            header_text = (
                f"{icon} **{label}** ({review.journal_day})\n\n{review.recap_markdown.strip()}"
            )
            header_res = await self._channel.send_message(header_text, text_mode="styled")
            header_ts = header_res.sent_ts

        if review.signal_poll_ts is not None:
            await self._cleanup_poll_ts(review.signal_poll_ts)

        next_step = self._next_step_for_review(review)
        if next_step == HABITS_STEP:
            if review.kind == "evening":
                question, options = prepare_signal_poll(
                    EVENING_HABITS_QUESTION, list(EVENING_HABITS_OPTIONS)
                )
                allow_multiple = True
            else:
                question, options = prepare_signal_poll(
                    MORNING_HABITS_QUESTION, list(MORNING_HABITS_OPTIONS)
                )
                allow_multiple = False
        else:
            raw_question = self._format_dimension_question(review, next_step)
            question, options = prepare_signal_poll(raw_question, list(DIMENSION_POLL_OPTIONS))
            allow_multiple = False

        res = await self._channel.send_poll(question, options, allow_multiple=allow_multiple)
        return res.sent_ts, next_step, header_ts

    async def _advance_and_persist(
        self,
        review: MoodReviewResponse,
        *,
        send_recap: bool = False,
    ) -> MoodReviewResponse:
        poll_ts, step, header_ts = await self.send_or_advance_poll(review, send_recap=send_recap)
        updated = await self._engine.set_signal_state(
            review.id,
            poll_ts=poll_ts,
            step=step,
            header_ts=header_ts,
        )
        return updated or review.model_copy(
            update={"signal_poll_ts": poll_ts, "signal_step": step, "signal_header_ts": header_ts}
        )

    async def notify_completion(self, result: MoodSubmitResponse) -> None:
        """Send the minimalist completion reply (mood-md row + summary) idempotently."""
        review_id = result.review.id
        if review_id in self._notified_review_ids:
            return
        self._notified_review_ids.append(review_id)
        self._last_answered_dim.pop(review_id, None)
        msg = format_completion_message(result)
        await self._channel.send_message(msg, text_mode="styled")

    def _pick_active_review(
        self,
        active: dict[str, MoodReviewResponse],
        *,
        preferred_kind: MoodReviewKind | None = None,
        codes: set[str] | None = None,
    ) -> MoodReviewResponse | None:
        if not active:
            return None
        if preferred_kind is not None:
            return active.get(preferred_kind)

        candidates = list(active.values())
        if codes:
            matching = [r for r in candidates if codes.issubset(set(dimensions_for_kind(r.kind)))]
            if len(matching) == 1:
                return matching[0]
            if matching:
                candidates = matching

        if len(candidates) == 1:
            return candidates[0]

        # Prefer review with an active Signal poll, then time-of-day default, then most recently updated
        default_kind = self._default_kind_for_now()
        candidates.sort(
            key=lambda r: (
                r.signal_poll_ts is not None,
                r.kind == default_kind,
                r.updated_at,
            ),
            reverse=True,
        )
        return candidates[0]

    async def handle_poll_vote(
        self,
        poll_target_ts: int,
        option_indexes: list[int],
    ) -> bool:
        """Handle an inbound Signal ``poll_vote`` if it targets an active mood poll."""
        review = await self._engine.get_review_by_signal_poll_ts(poll_target_ts)
        if review is None:
            return False

        step = review.signal_step or self._next_step_for_review(review)

        # Case 1: Dimension rating poll (single-select)
        if step in ALL_MOOD_DIMENSIONS:
            if not option_indexes:
                return True
            selected_idx = option_indexes[0]
            value = _DIMENSION_OPTION_VALUES.get(selected_idx)
            if value is None:
                return True

            await self._cleanup_poll_ts(poll_target_ts)
            await self._engine.set_signal_state(
                review.id,
                poll_ts=None,
                step=step,
                header_ts=review.signal_header_ts,
            )
            self._last_answered_dim[review.id] = step
            updated = await self._engine.patch_review(
                review.id,
                MoodPatchRequest(answers={step: value}),
                from_signal=True,
            )
            # Ensure signal_poll_ts is cleared so _advance_and_persist does not double-delete
            updated_clean = updated.model_copy(update={"signal_poll_ts": None})
            await self._advance_and_persist(updated_clean)
            return True

        # Case 2: Evening Habits poll (multi-select; index 3 = Save & Finish)
        if review.kind == "evening":
            selected_habits: list[MoodHabitCode] = []
            for idx in (0, 1, 2):
                if idx in option_indexes:
                    selected_habits.append(_EVENING_HABIT_INDEX_MAP[idx])

            if EVENING_SAVE_OPTION_INDEX not in option_indexes:
                await self._engine.patch_review(
                    review.id,
                    MoodPatchRequest(habits=selected_habits),
                    from_signal=True,
                )
                return True

            await self._cleanup_poll_ts(poll_target_ts)
            await self._engine.set_signal_state(
                review.id,
                poll_ts=None,
                step=None,
                header_ts=review.signal_header_ts,
            )
            if selected_habits:
                await self._engine.patch_review(
                    review.id,
                    MoodPatchRequest(habits=selected_habits),
                    from_signal=True,
                )
            try:
                result = await self._engine.submit_review(review.id, from_signal=True)
            except ValueError as exc:
                await self._channel.send_message(f"⚠️ {exc}", text_mode="styled")
                return True
            await self.notify_completion(result)
            return True

        # Case 3: Morning Habits poll (single-select: 0 = Affirmation, 1 = Skip)
        if not option_indexes:
            return True
        selected_idx = option_indexes[0]
        await self._cleanup_poll_ts(poll_target_ts)
        await self._engine.set_signal_state(
            review.id,
            poll_ts=None,
            step=None,
            header_ts=review.signal_header_ts,
        )
        if selected_idx == 0:
            await self._engine.patch_review(
                review.id,
                MoodPatchRequest(habits=["A"]),
                from_signal=True,
            )
        try:
            result = await self._engine.submit_review(review.id, from_signal=True)
        except ValueError as exc:
            await self._channel.send_message(f"⚠️ {exc}", text_mode="styled")
            return True
        await self.notify_completion(result)
        return True

    async def _apply_shorthand_to_review(
        self,
        review: MoodReviewResponse,
        parsed: ParsedShorthand,
        *,
        envelope_ts: int | None = None,
        send_summary_reply: bool = False,
        ensure_poll: bool = False,
    ) -> str:
        allowed = set(dimensions_for_kind(review.kind))
        invalid = [code for code in parsed.answers if code not in allowed]
        if invalid:
            other_kind = "morning" if review.kind == "evening" else "evening"
            err = (
                f"⚠️ {', '.join(invalid)} not part of `{review.kind}` review — "
                f"use `/mood {other_kind}`."
            )
            await self._channel.send_message(err, text_mode="styled")
            return err

        merged_notes: dict[str, str | None] | None = None
        if parsed.notes:
            merged_notes = {}
            for code, note_text in parsed.notes.items():
                existing = (review.notes.get(code) or "").strip()
                merged_notes[code] = f"{existing}; {note_text}" if existing else note_text

        merged_session_note: str | None = None
        if parsed.session_note:
            existing_sn = review.session_note.strip()
            merged_session_note = (
                f"{existing_sn}\n{parsed.session_note}" if existing_sn else parsed.session_note
            )

        patch = MoodPatchRequest(
            answers=dict(parsed.answers),
            notes=merged_notes,
            session_note=merged_session_note,
        )
        updated = await self._engine.patch_review(review.id, patch, from_signal=True)
        last_code = list(parsed.answers)[-1]
        self._last_answered_dim[review.id] = last_code

        step_was_answered = bool(review.signal_step and review.signal_step in parsed.answers)
        if review.signal_poll_ts is not None and step_was_answered:
            await self._advance_and_persist(updated)
        elif ensure_poll and updated.signal_poll_ts is None:
            await self._advance_and_persist(updated)

        if envelope_ts is not None:
            await self._channel.send_reaction("✅", envelope_ts)

        formatted_pairs = ", ".join(
            f"{code}{val:+d}" if isinstance(val, int) else f"{code}:skip"
            for code, val in parsed.answers.items()
        )
        total = updated.total_dimensions or len(dimensions_for_kind(updated.kind))
        summary = f"✅ **Mood updated** ({updated.kind}, {updated.answered_count}/{total}) · {formatted_pairs}"
        if send_summary_reply:
            await self._channel.send_message(summary, text_mode="styled")
        return summary

    async def handle_quote_reply(
        self,
        quote_target_ts: int,
        text: str,
        *,
        envelope_ts: int | None = None,
    ) -> bool:
        """Handle a swipe-reply targeting an active mood review's ``signal_poll_ts``."""
        review = await self._engine.get_review_by_signal_poll_ts(quote_target_ts)
        if review is None:
            return False

        cleaned = text.strip()
        if not cleaned:
            return True

        parsed = parse_mood_shorthand(cleaned, allow_unsigned_zero=True)
        if parsed.error:
            await self._channel.send_message(f"⚠️ {parsed.error}", text_mode="styled")
            return True
        if parsed.answers:
            await self._apply_shorthand_to_review(
                review,
                parsed,
                envelope_ts=envelope_ts,
                send_summary_reply=False,
            )
            return True

        # Attach verbatim note to current signal_step (or session_note if on Habits)
        step = review.signal_step
        allowed = set(dimensions_for_kind(review.kind))
        if step and step in allowed:
            existing = (review.notes.get(step) or "").strip()
            combined = f"{existing}; {cleaned}" if existing else cleaned
            patch = MoodPatchRequest(notes={step: combined})
        else:
            existing_sn = review.session_note.strip()
            combined_sn = f"{existing_sn}\n{cleaned}" if existing_sn else cleaned
            patch = MoodPatchRequest(session_note=combined_sn)

        await self._engine.patch_review(review.id, patch, from_signal=True)
        if envelope_ts is not None:
            await self._channel.send_reaction("📝", envelope_ts)
        return True

    async def handle_shorthand_message(
        self,
        text: str,
        *,
        envelope_ts: int | None = None,
    ) -> bool:
        """Intercept pure signed shorthand while an active review exists; never hijack prose."""
        parsed = parse_mood_shorthand(text, allow_unsigned_zero=False)
        if not parsed.matched:
            return False

        active = await self._engine.get_active_reviews()
        if not active:
            return False

        if parsed.error:
            await self._channel.send_message(f"⚠️ {parsed.error}", text_mode="styled")
            return True

        review = self._pick_active_review(active, codes=set(parsed.answers))
        if review is None:
            return False

        await self._apply_shorthand_to_review(
            review,
            parsed,
            envelope_ts=envelope_ts,
            send_summary_reply=False,
        )
        return True

    async def handle_command(
        self,
        text: str,
        *,
        envelope_ts: int | None = None,
    ) -> str:
        """Handle deterministic 0-LLM ``/mood`` slash commands."""
        raw_arg = text[len("/mood") :].strip() if text.lower().startswith("/mood") else text.strip()
        if not raw_arg:
            return await self._cmd_start_or_resume(kind=None)

        tokens = raw_arg.split(maxsplit=1)
        sub = tokens[0].lower()
        tail = tokens[1].strip() if len(tokens) > 1 else ""

        if sub in ("evening", "morning"):
            return await self._cmd_start_or_resume(kind=sub)

        if sub == "status":
            return await self._cmd_status()

        if sub == "note":
            return await self._cmd_note(tail, envelope_ts=envelope_ts)

        if sub == "done":
            done_kind: MoodReviewKind | None = None
            if tail:
                t_low = tail.lower()
                if t_low not in ("evening", "morning"):
                    msg = "⚠️ **Usage** · `/mood done [evening|morning]`"
                    await self._channel.send_message(msg, text_mode="styled")
                    return msg
                done_kind = t_low
            return await self._cmd_done(kind=done_kind)

        if sub == "cancel":
            cancel_kind: MoodReviewKind | None = None
            if tail:
                t_low = tail.lower()
                if t_low not in ("evening", "morning"):
                    msg = "⚠️ **Usage** · `/mood cancel [evening|morning]`"
                    await self._channel.send_message(msg, text_mode="styled")
                    return msg
                cancel_kind = t_low
            return await self._cmd_cancel(kind=cancel_kind)

        # Otherwise try signed shorthand: e.g. `/mood E+2 MT-1 FK+2` or `/mood MT-2 schiebe auf`
        parsed = parse_mood_shorthand(raw_arg, allow_unsigned_zero=True)
        if parsed.error:
            msg = f"⚠️ {parsed.error}"
            await self._channel.send_message(msg, text_mode="styled")
            return msg
        if parsed.answers:
            return await self._cmd_shorthand(parsed, envelope_ts=envelope_ts)

        usage = "⚠️ **Usage** · `/mood [evening|morning|status|note <text>|done|cancel [evening|morning]|E+2 MT-1 ...]`"
        await self._channel.send_message(usage, text_mode="styled")
        return usage

    async def _cmd_start_or_resume(self, *, kind: MoodReviewKind | None) -> str:
        if kind is None:
            active = await self._engine.get_active_reviews()
            existing = self._pick_active_review(active)
            if existing is not None:
                resumed = await self._advance_and_persist(
                    existing,
                    send_recap=bool(
                        existing.recap_markdown.strip() and existing.signal_header_ts is None
                    ),
                )
                return f"resumed {resumed.kind} ({resumed.signal_step})"
            target_kind = self._default_kind_for_now()
        else:
            target_kind = kind

        review, created, _ = await self._engine.start_or_resume_review(
            target_kind,
            notify_signal=False,
            source="signal:/mood",
        )
        updated = await self._advance_and_persist(
            review,
            send_recap=bool(review.recap_markdown.strip() and review.signal_header_ts is None),
        )
        verb = "started" if created else "resumed"
        return f"{verb} {updated.kind} ({updated.signal_step})"

    async def _cmd_status(self) -> str:
        active = await self._engine.get_active_reviews()
        ev = active.get("evening")
        mo = active.get("morning")
        ev_str = (
            f"Evening: {ev.answered_count}/{ev.total_dimensions or len(EVENING_DIMENSIONS)} answered"
            if ev is not None
            else "Evening: none"
        )
        mo_str = (
            f"Morning: {mo.answered_count}/{mo.total_dimensions or len(MORNING_DIMENSIONS)} answered"
            if mo is not None
            else "Morning: none"
        )
        msg = f"📊 **Mood Status** · {ev_str} · {mo_str}"
        await self._channel.send_message(msg, text_mode="styled")
        return f"{ev_str} · {mo_str}"

    async def _cmd_note(self, note_text: str, *, envelope_ts: int | None) -> str:
        if not note_text:
            msg = "⚠️ **Usage** · `/mood note <text>`"
            await self._channel.send_message(msg, text_mode="styled")
            return msg

        active = await self._engine.get_active_reviews()
        review = self._pick_active_review(active)
        if review is None:
            msg = (
                "ℹ️ **Mood** · no active review. Start one with `/mood evening` or `/mood morning`."
            )
            await self._channel.send_message(msg, text_mode="styled")
            return msg

        allowed = set(dimensions_for_kind(review.kind))
        target_dim: str | None = None

        last_dim = self._last_answered_dim.get(review.id)
        if last_dim and last_dim in allowed and last_dim in review.answers:
            target_dim = last_dim
        else:
            for code in reversed(dimensions_for_kind(review.kind)):
                if code in review.answers:
                    target_dim = code
                    break

        if target_dim is None and review.signal_step in allowed:
            target_dim = review.signal_step

        if target_dim is not None:
            existing = (review.notes.get(target_dim) or "").strip()
            combined = f"{existing}; {note_text}" if existing else note_text
            patch = MoodPatchRequest(notes={target_dim: combined})
            confirm = f"📝 **Note saved** · `{target_dim}` ({review.kind})"
        else:
            existing_sn = review.session_note.strip()
            combined_sn = f"{existing_sn}\n{note_text}" if existing_sn else note_text
            patch = MoodPatchRequest(session_note=combined_sn)
            confirm = f"📝 **Session note saved** ({review.kind})"

        await self._engine.patch_review(review.id, patch, from_signal=True)
        if envelope_ts is not None:
            await self._channel.send_reaction("📝", envelope_ts)
        await self._channel.send_message(confirm, text_mode="styled")
        return confirm

    async def _cmd_done(self, *, kind: MoodReviewKind | None) -> str:
        active = await self._engine.get_active_reviews()
        review = self._pick_active_review(active, preferred_kind=kind)
        if review is None:
            msg = "ℹ️ **Mood** · no active review to finish."
            await self._channel.send_message(msg, text_mode="styled")
            return msg

        if review.signal_poll_ts is not None:
            await self._cleanup_poll_ts(review.signal_poll_ts)
            await self._engine.set_signal_state(
                review.id,
                poll_ts=None,
                step=None,
                header_ts=review.signal_header_ts,
            )

        try:
            result = await self._engine.submit_review(review.id, from_signal=True)
        except ValueError as exc:
            msg = f"⚠️ {exc}"
            await self._channel.send_message(msg, text_mode="styled")
            return msg

        await self.notify_completion(result)
        return f"completed {review.kind} ({len(result.logged_dims)} logged)"

    async def _cmd_cancel(self, *, kind: MoodReviewKind | None) -> str:
        active = await self._engine.get_active_reviews()
        review = self._pick_active_review(active, preferred_kind=kind)
        if review is None:
            msg = "ℹ️ **Mood** · no active review to cancel."
            await self._channel.send_message(msg, text_mode="styled")
            return msg

        if review.signal_poll_ts is not None:
            await self._cleanup_poll_ts(review.signal_poll_ts)
            await self._engine.set_signal_state(
                review.id,
                poll_ts=None,
                step=None,
                header_ts=review.signal_header_ts,
            )

        self._last_answered_dim.pop(review.id, None)
        await self._engine.cancel_review(review.id, from_signal=True)
        msg = f"⚪ **Mood review cancelled** · {review.kind} ({review.journal_day})"
        await self._channel.send_message(msg, text_mode="styled")
        return msg

    async def _cmd_shorthand(
        self,
        parsed: ParsedShorthand,
        *,
        envelope_ts: int | None,
    ) -> str:
        codes = set(parsed.answers)
        active = await self._engine.get_active_reviews()
        review = self._pick_active_review(active, codes=codes)

        # If no active review matches these codes, start morning (if SC present) or evening
        if review is None or not codes.issubset(set(dimensions_for_kind(review.kind))):
            if "SC" in codes and codes.issubset(set(MORNING_DIMENSIONS)):
                target_kind: MoodReviewKind = "morning"
            elif codes.issubset(set(EVENING_DIMENSIONS)):
                target_kind = "evening"
            else:
                msg = "⚠️ Cannot mix morning-only (`SC`) and evening-only dimensions in one shorthand command."
                await self._channel.send_message(msg, text_mode="styled")
                return msg
            review, _, _ = await self._engine.start_or_resume_review(
                target_kind,
                notify_signal=False,
                source="signal:/mood",
            )

        return await self._apply_shorthand_to_review(
            review,
            parsed,
            envelope_ts=envelope_ts,
            send_summary_reply=True,
            ensure_poll=True,
        )
