"""Zero-LLM Hybrid Mood Review engine (MoodProtocol.md runtime parser + atomic State.ts commits)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import shutil
from collections.abc import Callable
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from mypai.gateway.config import GatewayConfig
from mypai.gateway.ids import new_mood_review_id, short_handle
from mypai.gateway.mood_db import MoodDbProtocol
from mypai.gateway.mood_schemas import (
    ALL_MOOD_DIMENSIONS,
    EVENING_BLOCKS,
    MORNING_BLOCKS,
    VALID_HABIT_CODES,
    VALID_SIGNED_RATINGS,
    MoodAnswerValue,
    MoodBlockSpec,
    MoodCancelResponse,
    MoodDimensionSpec,
    MoodHabitCode,
    MoodHabitSpec,
    MoodHistoryEntry,
    MoodOverviewSummary,
    MoodPatchRequest,
    MoodProtocolKindSpec,
    MoodProtocolSpec,
    MoodReviewKind,
    MoodReviewResponse,
    MoodReviewStatus,
    MoodSignalAdapter,
    MoodStateResponse,
    MoodSubmitResponse,
    MoodTriggerRequest,
    MoodTriggerResponse,
    dimensions_for_kind,
    habits_for_kind,
    validate_answer_value,
)
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.presence import PrincipalPresenceState

log = logging.getLogger(__name__)

STATE_TOOL_TIMEOUT_SECONDS = 15.0
RECENT_HISTORY_TAIL_LIMIT = 14
_DIM_CODE_RE = re.compile(r"^[A-Z]{1,2}$")
_MD_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{1,}:?\s*\|)+\s*:?-{1,}:?\s*\|?\s*$")
_MD_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_MD_BULLET_RE = re.compile(r"^\s*(?:[-*+]|\d+[.)])\s+(.+?)\s*$")
_MD_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MD_SIGNED_INT_RE = re.compile(r"^[+-]?[1-3]$")

# Reverse map from State.ts MOOD_COLUMNS header labels (and canonical codes) to canonical codes.
_MOOD_COLUMN_HEADER_MAP: dict[str, str] = {
    "ene": "E",
    "e": "E",
    "mot": "MT",
    "mt": "MT",
    "unr": "UR",
    "ur": "UR",
    "tem": "TP",
    "tp": "TP",
    "ang": "AN",
    "an": "AN",
    "fok": "FK",
    "fk": "FK",
    "glü": "M",
    "glu": "M",
    "glue": "M",
    "m": "M",
    "aus": "AU",
    "au": "AU",
    "sel": "SE",
    "se": "SE",
    "sta": "ST",
    "st": "ST",
    "soz": "SZ",
    "sz": "SZ",
    "pro": "PR",
    "pr": "PR",
    "sc": "SC",
}

# Public-safe English fallback metadata derived from State.ts built-in DIMENSIONS.
_BUILTIN_DIMENSIONS: dict[str, MoodDimensionSpec] = {
    "E": MoodDimensionSpec(
        code="E",
        name="Energy",
        label="ENRG",
        question="How is your physical energy level?",
        neg_anchor="Drained / exhausted",
        pos_anchor="Energized / vibrant",
    ),
    "MT": MoodDimensionSpec(
        code="MT",
        name="Motivation",
        label="MOTIV",
        question="How strong is your motivation and drive?",
        neg_anchor="Unmotivated / stuck",
        pos_anchor="Driven / eager",
    ),
    "FK": MoodDimensionSpec(
        code="FK",
        name="Focus",
        label="FOKUS",
        question="How clear and sustained was your focus?",
        neg_anchor="Scattered / distracted",
        pos_anchor="Sharp / deeply focused",
    ),
    "PR": MoodDimensionSpec(
        code="PR",
        name="Productivity",
        label="PROD",
        question="How productive did your day feel?",
        neg_anchor="Unproductive / stalled",
        pos_anchor="Highly productive",
    ),
    "M": MoodDimensionSpec(
        code="M",
        name="Mood",
        label="MOOD",
        question="How is your overall mood and happiness?",
        neg_anchor="Low / down",
        pos_anchor="Bright / joyful",
    ),
    "UR": MoodDimensionSpec(
        code="UR",
        name="Inner Calm",
        label="UNRUH",
        question="How calm and settled do you feel inside?",
        neg_anchor="Restless / agitated",
        pos_anchor="Calm / grounded",
    ),
    "TP": MoodDimensionSpec(
        code="TP",
        name="Temperament",
        label="TEMP",
        question="How patient and even-tempered were you?",
        neg_anchor="Irritable / reactive",
        pos_anchor="Patient / composed",
    ),
    "AN": MoodDimensionSpec(
        code="AN",
        name="Fearlessness",
        label="ANGST",
        question="How free from worry or anxiety did you feel?",
        neg_anchor="Anxious / worried",
        pos_anchor="Confident / at ease",
    ),
    "AU": MoodDimensionSpec(
        code="AU",
        name="Outlook",
        label="AUSBL",
        question="How positive is your outlook going forward?",
        neg_anchor="Bleak / pessimistic",
        pos_anchor="Optimistic / hopeful",
    ),
    "SE": MoodDimensionSpec(
        code="SE",
        name="Self-Worth",
        label="SELBW",
        question="How grounded is your sense of self-worth?",
        neg_anchor="Self-critical / doubtful",
        pos_anchor="Self-assured / accepting",
    ),
    "ST": MoodDimensionSpec(
        code="ST",
        name="Stability",
        label="STAB",
        question="How emotionally steady and balanced did you feel?",
        neg_anchor="Volatile / unsteady",
        pos_anchor="Steady / balanced",
    ),
    "SZ": MoodDimensionSpec(
        code="SZ",
        name="Social Drive",
        label="SOZ",
        question="How open and connected did you feel socially?",
        neg_anchor="Withdrawn / isolated",
        pos_anchor="Connected / social",
    ),
    "SC": MoodDimensionSpec(
        code="SC",
        name="Sleep Quality",
        label="SLQAL",
        question="How restful was your sleep quality?",
        neg_anchor="Restless / poor sleep",
        pos_anchor="Deep / restorative sleep",
    ),
}

_BUILTIN_HABITS: dict[MoodHabitCode, MoodHabitSpec] = {
    "K": MoodHabitSpec(code="K", name="Walk", label="WALK"),
    "W": MoodHabitSpec(code="W", name="Workout", label="WKOUT"),
    "A": MoodHabitSpec(code="A", name="Affirmation", label="AFFIRM"),
}


class MoodError(Exception):
    """Base error for mood review operations carrying an HTTP status code."""

    status_code: int = 400


class MoodValidationError(MoodError, ValueError):
    """Invalid input or empty submit refusal (HTTP 422)."""

    status_code: int = 422


class MoodNotFoundError(MoodError):
    """Requested mood review does not exist (HTTP 404)."""

    status_code: int = 404


class MoodConflictError(MoodError):
    """Mood review is no longer active (HTTP 409)."""

    status_code: int = 409


class MoodDisabledError(MoodError):
    """Mood review feature is disabled in configuration (HTTP 503)."""

    status_code: int = 503


class MoodToolError(MoodError):
    """State.ts binary/script unavailable or returned an execution error."""

    def __init__(self, message: str, *, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


def sanitize_note(raw: str | None) -> str:
    """Strip NUL bytes and collapse CR/LF/control whitespace into single spaces."""
    if not raw:
        return ""
    cleaned = raw.replace("\x00", "").replace("\r", " ").replace("\n", " ")
    return " ".join(cleaned.split()).strip()


def _strip_md(text: str) -> str:
    cleaned = text.replace("\x00", "").strip()
    cleaned = re.sub(r"`([^`]+)`", r"\1", cleaned)
    cleaned = re.sub(r"\*\*([^*]+)\*\*", r"\1", cleaned)
    cleaned = re.sub(r"__([^_]+)__", r"\1", cleaned)
    cleaned = re.sub(r"(?<!\w)\*([^*]+)\*(?!\w)", r"\1", cleaned)
    return " ".join(cleaned.split()).strip()


def _strip_anchor_prefix(text: str) -> str:
    cleaned = _strip_md(text)
    cleaned = re.sub(
        r"^(?:(?:[-−]\s*3|[+]\s*3|[-−+]|neg(?:ativ(?:e)?)?|pos(?:itiv(?:e)?)?|minus|plus|low|high)\s*[:=\-–—]?\s*)",
        "",
        cleaned,
        flags=re.IGNORECASE,
    )
    return cleaned.strip(" |·/()")


def _extract_anchor_pair(text: str) -> tuple[str | None, str | None]:
    """Extract (neg_anchor, pos_anchor) from inline anchor syntax like '− foo | + bar' or '-3: foo / +3: bar'."""
    norm = _strip_md(text)
    if not norm:
        return None, None

    # Pattern 1: explicit -3 / +3 pair
    m_num = re.search(
        r"(?:^|[\s(|·/])[-−]3\s*[:=\-–—]?\s*(.+?)\s*(?:\||/|↔|⟷|;|·)\s*\+3\s*[:=\-–—]?\s*(.+?)(?:\)|$)",
        norm,
    )
    if m_num:
        neg = _strip_anchor_prefix(m_num.group(1))
        pos = _strip_anchor_prefix(m_num.group(2))
        if neg or pos:
            return neg or None, pos or None

    # Pattern 2: symbolic − / + pair (e.g. "− erschöpft | + wach" or "(- niedrig / + hoch)")
    m_sym = re.search(
        r"(?:^|[\s(])[-−]\s*:?\s*([^|+↔⟷;]+?)\s*(?:\||/|↔|⟷|;)\s*\+\s*:?\s*([^)|;]+?)(?:\)|$)",
        norm,
    )
    if m_sym:
        neg = _strip_anchor_prefix(m_sym.group(1))
        pos = _strip_anchor_prefix(m_sym.group(2))
        if neg or pos:
            return neg or None, pos or None

    return None, None


def _split_md_table_row(line: str) -> list[str]:
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [cell.strip() for cell in stripped.split("|")]


def _match_canonical_code_cell(cell: str) -> str | None:
    cleaned = _strip_md(cell).strip("()[] ")
    if cleaned in ALL_MOOD_DIMENSIONS:
        return cleaned
    # Also accept "E (Energy)" or "MT — Motivation" inside first column
    m = re.match(r"^([A-Z]{1,2})(?:\s*[:\-–—(]|$)", cleaned)
    if m and m.group(1) in ALL_MOOD_DIMENSIONS:
        return m.group(1)
    return None


def _extract_code_from_heading(text: str) -> tuple[str | None, str]:
    """Match a canonical uppercase dimension code in a heading and return (code, remainder)."""
    raw = text.strip()
    # Strip optional leading numbering like "1. " or "12) "
    without_num = re.sub(r"^\d+[.)]\s+", "", raw)

    # Leading code: `E` — Title, **MT**: Title, FK - Title
    m_lead = re.match(
        r"^(?:[`*_]{1,2})?([A-Z]{1,2})(?:[`*_]{1,2})?\s*(?:[:\-–—·|]|(?=\())\s*(.*)$",
        without_num,
    )
    if m_lead and m_lead.group(1) in ALL_MOOD_DIMENSIONS:
        return m_lead.group(1), _strip_md(m_lead.group(2)).strip("() ")

    # Parenthesized/bracketed/backticked code anywhere: "Energy (E)", "Motivation [`MT`]"
    m_paren = re.search(
        r"[\(\[]\s*(?:[`*_]{1,2})?([A-Z]{1,2})(?:[`*_]{1,2})?\s*[\)\]]", without_num
    )
    if m_paren and m_paren.group(1) in ALL_MOOD_DIMENSIONS:
        rest = (without_num[: m_paren.start()] + " " + without_num[m_paren.end() :]).strip()
        return m_paren.group(1), _strip_md(rest).strip(" :-–—·|")

    m_tick = re.search(r"`([A-Z]{1,2})`", without_num)
    if m_tick and m_tick.group(1) in ALL_MOOD_DIMENSIONS:
        rest = (without_num[: m_tick.start()] + " " + without_num[m_tick.end() :]).strip()
        return m_tick.group(1), _strip_md(rest).strip(" :-–—·|")

    return None, _strip_md(without_num)


def _merge_override(
    target: dict[str, dict[str, str]],
    code: str,
    *,
    name: str | None = None,
    question: str | None = None,
    neg_anchor: str | None = None,
    pos_anchor: str | None = None,
) -> None:
    entry = target.setdefault(code, {})
    if name and not entry.get("name"):
        entry["name"] = name
    if question and not entry.get("question"):
        entry["question"] = question
    if neg_anchor and not entry.get("neg_anchor"):
        entry["neg_anchor"] = neg_anchor
    if pos_anchor and not entry.get("pos_anchor"):
        entry["pos_anchor"] = pos_anchor


def _parse_table_sections(lines: list[str], overrides: dict[str, dict[str, str]]) -> None:
    i = 0
    total = len(lines)
    while i < total:
        line = lines[i]
        if "|" in line and i + 1 < total and _MD_TABLE_SEP_RE.match(lines[i + 1]):
            headers = [_strip_md(h).lower() for h in _split_md_table_row(line)]
            i += 2
            col_code: int | None = None
            col_name: int | None = None
            col_question: int | None = None
            col_neg: int | None = None
            col_pos: int | None = None
            col_anchors: int | None = None

            for idx, hdr in enumerate(headers):
                if col_code is None and any(
                    k in hdr for k in ("code", "kürzel", "kuerzel", "id", "letter", "dim")
                ):
                    col_code = idx
                elif col_neg is None and (
                    hdr in ("-", "−", "-3", "−3")
                    or any(k in hdr for k in ("-3", "−3", "neg", "minus", "low", "schlecht"))
                ):
                    col_neg = idx
                elif col_pos is None and (
                    hdr in ("+", "+3")
                    or any(k in hdr for k in ("+3", "pos", "plus", "high", "gut"))
                ):
                    col_pos = idx
                elif col_anchors is None and any(
                    k in hdr for k in ("anchor", "anker", "pol", "skala", "scale")
                ):
                    col_anchors = idx
                elif col_question is None and any(
                    k in hdr for k in ("question", "frage", "prompt", "desc", "beschr")
                ):
                    col_question = idx
                elif col_name is None and any(
                    k in hdr for k in ("name", "dimension", "titel", "title", "label", "thema")
                ):
                    col_name = idx

            while i < total and "|" in lines[i] and lines[i].strip():
                cells = _split_md_table_row(lines[i])
                i += 1
                if not cells:
                    continue

                code: str | None = None
                detected_code_idx: int | None = None
                if col_code is not None and col_code < len(cells):
                    code = _match_canonical_code_cell(cells[col_code])
                    if code is not None:
                        detected_code_idx = col_code
                if code is None:
                    for idx, cell in enumerate(cells):
                        cand = _match_canonical_code_cell(cell)
                        if cand is not None:
                            code = cand
                            detected_code_idx = idx
                            break
                if code is None:
                    continue

                name_val: str | None = None
                question_val: str | None = None
                neg_val: str | None = None
                pos_val: str | None = None

                if col_name is not None and col_name < len(cells) and col_name != detected_code_idx:
                    name_val = _strip_md(cells[col_name]) or None
                if (
                    col_question is not None
                    and col_question < len(cells)
                    and col_question != detected_code_idx
                ):
                    question_val = _strip_md(cells[col_question]) or None
                if col_neg is not None and col_neg < len(cells):
                    neg_val = _strip_anchor_prefix(cells[col_neg]) or None
                if col_pos is not None and col_pos < len(cells):
                    pos_val = _strip_anchor_prefix(cells[col_pos]) or None
                if col_anchors is not None and col_anchors < len(cells):
                    a_neg, a_pos = _extract_anchor_pair(cells[col_anchors])
                    neg_val = neg_val or a_neg
                    pos_val = pos_val or a_pos

                # Heuristic fallback when table headers were generic or omitted
                used = {
                    idx
                    for idx in (
                        detected_code_idx,
                        col_name,
                        col_question,
                        col_neg,
                        col_pos,
                        col_anchors,
                    )
                    if idx is not None
                }
                remaining = [
                    _strip_md(c)
                    for idx, c in enumerate(cells)
                    if idx not in used and _strip_md(c) and not _strip_md(c).isdigit()
                ]
                for cell_text in remaining:
                    if not (neg_val and pos_val):
                        a_neg, a_pos = _extract_anchor_pair(cell_text)
                        if a_neg or a_pos:
                            neg_val = neg_val or a_neg
                            pos_val = pos_val or a_pos
                            continue
                    if "?" in cell_text and not question_val:
                        question_val = cell_text
                    elif not name_val:
                        name_val = cell_text
                    elif not question_val:
                        question_val = cell_text

                # If cell holding code also had "E (Energie)" or "E — Energie"
                if detected_code_idx is not None and not name_val:
                    raw_code_cell = _strip_md(cells[detected_code_idx])
                    if len(raw_code_cell) > len(code):
                        tail = raw_code_cell[len(code) :].strip(" :-–—()[]")
                        if tail:
                            name_val = tail

                _merge_override(
                    overrides,
                    code,
                    name=name_val,
                    question=question_val,
                    neg_anchor=neg_val,
                    pos_anchor=pos_val,
                )
        else:
            i += 1


def _parse_body_lines_for_meta(
    body_lines: list[str],
) -> tuple[str | None, str | None, str | None]:
    question: str | None = None
    neg_anchor: str | None = None
    pos_anchor: str | None = None

    for raw_line in body_lines:
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("---"):
            continue
        cleaned = _strip_md(re.sub(r"^(?:>\s*|[-*+]\s+)", "", stripped))
        if not cleaned:
            continue

        # Explicit question prefix
        m_q = re.match(r"^(?:question|frage|prompt)\s*[:\-–—]\s*(.+)$", cleaned, re.IGNORECASE)
        if m_q and not question:
            question = m_q.group(1).strip()
            continue

        # Combined anchor line
        a_neg, a_pos = _extract_anchor_pair(cleaned)
        if a_neg or a_pos:
            neg_anchor = neg_anchor or a_neg
            pos_anchor = pos_anchor or a_pos
            continue

        # Separate negative / positive anchor lines
        m_neg = re.match(
            r"^(?:[-−]3|[-−]|neg(?:ativ(?:e)?)?|minus|low)\s*[:=\-–—]\s*(.+)$",
            cleaned,
            re.IGNORECASE,
        )
        if m_neg and not neg_anchor:
            neg_anchor = m_neg.group(1).strip()
            continue
        m_pos = re.match(
            r"^(?:\+3|\+|pos(?:itiv(?:e)?)?|plus|high)\s*[:=\-–—]\s*(.+)$",
            cleaned,
            re.IGNORECASE,
        )
        if m_pos and not pos_anchor:
            pos_anchor = m_pos.group(1).strip()
            continue

        # Sentence ending with '?' or blockquote question
        if not question and (cleaned.endswith("?") or stripped.startswith(">")):
            question = cleaned

    return question, neg_anchor, pos_anchor


def _parse_heading_sections(lines: list[str], overrides: dict[str, dict[str, str]]) -> None:
    total = len(lines)
    i = 0
    while i < total:
        m = _MD_HEADING_RE.match(lines[i])
        if not m:
            i += 1
            continue
        heading_text = m.group(2)
        code, remainder = _extract_code_from_heading(heading_text)
        i += 1
        body: list[str] = []
        while i < total and not _MD_HEADING_RE.match(lines[i]):
            body.append(lines[i])
            i += 1
        if code is None:
            continue

        name_val: str | None = None
        question_val: str | None = None
        if remainder:
            if "?" in remainder:
                # Could be "Energy: How is your energy?" or just "How is your energy?"
                parts = re.split(r"\s*[:\-–—]\s*", remainder, maxsplit=1)
                if len(parts) == 2 and "?" in parts[1]:
                    name_val = parts[0].strip() or None
                    question_val = parts[1].strip() or None
                else:
                    question_val = remainder
            else:
                name_val = remainder

        body_q, neg_val, pos_val = _parse_body_lines_for_meta(body)
        question_val = question_val or body_q
        _merge_override(
            overrides,
            code,
            name=name_val,
            question=question_val,
            neg_anchor=neg_val,
            pos_anchor=pos_val,
        )


def _parse_bullet_sections(lines: list[str], overrides: dict[str, dict[str, str]]) -> None:
    total = len(lines)
    i = 0
    while i < total:
        m = _MD_BULLET_RE.match(lines[i])
        if not m:
            i += 1
            continue
        item_text = m.group(1)
        code, remainder = _extract_code_from_heading(item_text)
        i += 1
        sub_lines: list[str] = []
        while i < total and (lines[i].startswith(("  ", "\t")) and lines[i].strip()):
            sub_lines.append(lines[i])
            i += 1
        if code is None:
            continue

        neg_val, pos_val = _extract_anchor_pair(remainder)
        # Remove inline parenthesized anchor clause from remainder before parsing name/question
        clean_rem = re.sub(
            r"\(\s*[-−][^)]*(?:\||/|↔|⟷|;)\s*\+[^)]*\)",
            "",
            remainder,
        ).strip(" :-–—·|")

        name_val: str | None = None
        question_val: str | None = None
        if clean_rem:
            parts = re.split(r"\s*[:\-–—]\s*", clean_rem, maxsplit=1)
            if len(parts) == 2:
                first, second = parts[0].strip(), parts[1].strip()
                if "?" in second:
                    name_val = first or None
                    question_val = second or None
                else:
                    name_val = first or None
                    if second and not _extract_anchor_pair(second)[0]:
                        question_val = second
            elif "?" in clean_rem:
                question_val = clean_rem
            else:
                name_val = clean_rem

        sub_q, sub_neg, sub_pos = _parse_body_lines_for_meta(sub_lines)
        _merge_override(
            overrides,
            code,
            name=name_val,
            question=question_val or sub_q,
            neg_anchor=neg_val or sub_neg,
            pos_anchor=pos_val or sub_pos,
        )


def parse_mood_protocol_markdown(text: str) -> dict[str, dict[str, str]]:
    """Dynamically extract per-dimension metadata from a runtime MoodProtocol.md document.

    Supports Markdown tables, headings, and bullet definitions keyed by canonical dimension codes.
    """
    if not text or not text.strip():
        return {}
    lines = text.splitlines()
    overrides: dict[str, dict[str, str]] = {}
    _parse_table_sections(lines, overrides)
    _parse_heading_sections(lines, overrides)
    _parse_bullet_sections(lines, overrides)
    return overrides


def build_protocol_spec(
    overrides: dict[str, dict[str, str]] | None = None,
) -> MoodProtocolSpec:
    """Assemble the complete MoodProtocolSpec by overlaying runtime overrides onto public-safe defaults."""
    ovr = overrides or {}
    source: Any = "protocol_file" if ovr else "builtin_fallback"

    def _dim(code: str) -> MoodDimensionSpec:
        base = _BUILTIN_DIMENSIONS[code]
        patch = ovr.get(code)
        if not patch:
            return base.model_copy()
        return MoodDimensionSpec(
            code=base.code,
            name=patch.get("name") or base.name,
            label=base.label,
            question=patch.get("question") or base.question,
            neg_anchor=patch.get("neg_anchor") or base.neg_anchor,
            pos_anchor=patch.get("pos_anchor") or base.pos_anchor,
        )

    evening_blocks = [
        MoodBlockSpec(
            id=block_id,
            title=title,
            dimensions=[_dim(code) for code in codes],
        )
        for block_id, title, codes in EVENING_BLOCKS
    ]
    morning_blocks = [
        MoodBlockSpec(
            id=block_id,
            title=title,
            dimensions=[_dim(code) for code in codes],
        )
        for block_id, title, codes in MORNING_BLOCKS
    ]

    return MoodProtocolSpec(
        source=source,
        scale=list(VALID_SIGNED_RATINGS),
        evening=MoodProtocolKindSpec(
            kind="evening",
            title="Evening Review",
            blocks=evening_blocks,
            habits=[_BUILTIN_HABITS[h].model_copy() for h in habits_for_kind("evening")],
        ),
        morning=MoodProtocolKindSpec(
            kind="morning",
            title="Morning Review",
            blocks=morning_blocks,
            habits=[_BUILTIN_HABITS[h].model_copy() for h in habits_for_kind("morning")],
        ),
    )


def parse_mood_md_output(
    output: str,
    *,
    tail_limit: int = RECENT_HISTORY_TAIL_LIMIT,
) -> tuple[str, str, list[MoodHistoryEntry]]:
    """Parse `State.ts mood-md` stdout into (header, rule, recent_history tail)."""
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    header = ""
    rule = ""
    col_codes: list[str | None] = []
    entries: list[MoodHistoryEntry] = []

    for line in lines:
        if not line.startswith("|"):
            continue
        if not header:
            header = line
            hdr_cells = _split_md_table_row(line)
            for cell in hdr_cells[1:]:
                key = cell.strip().lower()
                col_codes.append(_MOOD_COLUMN_HEADER_MAP.get(key))
            continue
        if not rule and _MD_TABLE_SEP_RE.match(line):
            rule = line
            continue

        cells = _split_md_table_row(line)
        if not cells:
            continue
        day = cells[0].strip()
        if not _MD_DATE_RE.match(day):
            continue
        values: dict[str, int] = {}
        for idx, raw_val in enumerate(cells[1:]):
            if idx >= len(col_codes):
                break
            code = col_codes[idx]
            if code is None:
                continue
            token = raw_val.strip()
            if token and _MD_SIGNED_INT_RE.match(token):
                num = int(token)
                if num in VALID_SIGNED_RATINGS:
                    values[code] = num
        entries.append(MoodHistoryEntry(day=day, markdown_row=line, values=values))

    if tail_limit > 0 and len(entries) > tail_limit:
        entries = entries[-tail_limit:]
    return header, rule, entries


def _is_unique_violation(exc: Exception) -> bool:
    name = type(exc).__name__
    sqlstate = getattr(exc, "sqlstate", None)
    return name == "UniqueViolationError" or sqlstate == "23505"


class MoodReviewEngine:
    """Zero-LLM Hybrid Mood Review state machine, protocol loader, and atomic State.ts committer."""

    def __init__(
        self,
        config: GatewayConfig,
        db: MoodDbProtocol | None,
        *,
        event_bus: UiEventBus | None = None,
        presence: PrincipalPresenceState | None = None,
        signal_adapter: MoodSignalAdapter | None = None,
        bun_bin: str = "bun",
        now_fn: Callable[[], datetime] | None = None,
        local_tz: tzinfo | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._event_bus = event_bus
        self._presence = presence
        self._signal_adapter = signal_adapter
        self._bun_bin = bun_bin
        self._now_fn = now_fn
        self._local_tz = local_tz

        # Mtime-cached MoodProtocol.md state
        self._protocol_sig: tuple[int, int] | None = None
        self._protocol_cache: MoodProtocolSpec | None = None
        self._protocol_load_count: int = 0

        # Background stale-review expiry loop
        self._expiry_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    @property
    def protocol_load_count(self) -> int:
        return self._protocol_load_count

    def set_signal_adapter(self, adapter: MoodSignalAdapter | None) -> None:
        """Register or replace the Signal wizard adapter (wired in Coordinator integration)."""
        self._signal_adapter = adapter

    def set_event_bus(self, event_bus: UiEventBus | None) -> None:
        self._event_bus = event_bus

    async def start(self) -> None:
        """Start the periodic background expiry task for stale active mood reviews."""
        if self._expiry_task is not None and not self._expiry_task.done():
            return
        self._stop_event.clear()
        self._expiry_task = asyncio.create_task(
            self._expiry_loop(),
            name="gateway-mood-expiry-reaper",
        )

    async def stop(self) -> None:
        """Stop the periodic background expiry task cleanly."""
        self._stop_event.set()
        if self._expiry_task is not None:
            self._expiry_task.cancel()
            try:
                await self._expiry_task
            except asyncio.CancelledError:
                pass
            self._expiry_task = None

    async def _expiry_loop(self) -> None:
        interval = max(5.0, float(self._cfg.lifecycle_reaper_interval_seconds))
        while not self._stop_event.is_set():
            try:
                await self.expire_stale_reviews()
            except Exception:
                log.warning("Mood stale-review expiry tick failed", exc_info=True)
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except TimeoutError:
                continue

    def _now_utc(self) -> datetime:
        if self._now_fn is not None:
            dt = self._now_fn()
            return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc)

    def _compute_journal_day(self, kind: MoodReviewKind, now_utc: datetime) -> str:
        """Compute journal day matching State.ts (< 06:00 local evening attributes to previous day)."""
        local_dt = (
            now_utc.astimezone(self._local_tz)
            if self._local_tz is not None
            else now_utc.astimezone()
        )
        if kind == "evening" and local_dt.hour < 6:
            return (local_dt.date() - timedelta(days=1)).isoformat()
        return local_dt.date().isoformat()

    def _publish(self, data: dict[str, Any]) -> None:
        if self._event_bus is not None:
            try:
                self._event_bus.publish("mood", data)
            except Exception:
                log.debug("Could not publish mood SSE event", exc_info=True)

    def _is_messenger_suppressed(self, now_utc: datetime) -> bool:
        if self._presence is None:
            return False
        fn = getattr(self._presence, "is_messenger_silent", None)
        if callable(fn):
            try:
                return bool(fn(now_utc))
            except Exception:
                return False
        return False

    def is_state_tool_available(self) -> bool:
        """Return True if the configured State.ts path exists on disk and bun is resolvable."""
        tool_path = Path(self._cfg.mood.state_tool_path)
        if not tool_path.is_file():
            return False
        if "/" in self._bun_bin:
            return Path(self._bun_bin).is_file() and os.access(self._bun_bin, os.X_OK)
        return shutil.which(self._bun_bin) is not None

    def get_protocol(self) -> MoodProtocolSpec:
        """Return mtime-cached MoodProtocolSpec parsed from protocol_path (or public-safe fallback)."""
        path = Path(self._cfg.mood.protocol_path)
        try:
            st = path.stat()
            if not path.is_file():
                raise FileNotFoundError(path)
            sig = (st.st_mtime_ns, st.st_size)
        except OSError:
            if self._protocol_sig is not None or self._protocol_cache is None:
                self._protocol_sig = None
                self._protocol_cache = build_protocol_spec(None)
            return self._protocol_cache.model_copy(deep=True)

        if self._protocol_cache is not None and self._protocol_sig == sig:
            return self._protocol_cache.model_copy(deep=True)

        try:
            text = path.read_text(encoding="utf-8")
            overrides = parse_mood_protocol_markdown(text)
            spec = build_protocol_spec(overrides if overrides else None)
            self._protocol_load_count += 1
        except OSError:
            log.warning("Could not read MoodProtocol.md at %s; using fallback", path, exc_info=True)
            spec = build_protocol_spec(None)

        self._protocol_sig = sig
        self._protocol_cache = spec
        return spec.model_copy(deep=True)

    @staticmethod
    def _serialize_ts(val: Any) -> str:
        if isinstance(val, datetime):
            return iso_utc(val) or val.isoformat()
        return str(val) if val is not None else ""

    @staticmethod
    def _serialize_opt_ts(val: Any) -> str | None:
        if val is None:
            return None
        if isinstance(val, datetime):
            return iso_utc(val) or val.isoformat()
        text = str(val).strip()
        return text or None

    def _serialize_row(self, row: dict[str, Any]) -> MoodReviewResponse:
        kind = cast(MoodReviewKind, str(row["kind"]))
        status = cast(MoodReviewStatus, str(row["status"]))
        dims = dimensions_for_kind(kind)
        dim_set = set(dims)
        allowed_habits = set(habits_for_kind(kind))

        raw_answers = row.get("answers_json")
        answers: dict[str, MoodAnswerValue] = {}
        if isinstance(raw_answers, dict):
            for k, v in raw_answers.items():
                code = str(k).strip().upper()
                if code not in dim_set:
                    continue
                try:
                    val = validate_answer_value(v)
                except ValueError:
                    continue
                if val is not None:
                    answers[code] = val

        raw_notes = row.get("notes_json")
        notes: dict[str, str] = {}
        if isinstance(raw_notes, dict):
            for k, v in raw_notes.items():
                code = str(k).strip().upper()
                if code in dim_set and isinstance(v, str):
                    cleaned = sanitize_note(v)
                    if cleaned:
                        notes[code] = cleaned

        raw_habits = row.get("habits_json")
        habits: list[MoodHabitCode] = []
        if isinstance(raw_habits, list):
            seen: set[str] = set()
            for item in raw_habits:
                code = str(item).strip().upper()
                if code in allowed_habits and code not in seen:
                    seen.add(code)
                    habits.append(code)

        review_id = str(row["id"])
        return MoodReviewResponse(
            id=review_id,
            short_id=short_handle(review_id),
            kind=kind,
            status=status,
            journal_day=str(row["journal_day"]),
            answers=answers,
            notes=notes,
            session_note=sanitize_note(str(row.get("session_note") or "")),
            habits=habits,
            answered_count=sum(1 for code in dims if code in answers),
            total_dimensions=len(dims),
            signal_poll_ts=int(row["signal_poll_ts"])
            if row.get("signal_poll_ts") is not None
            else None,
            signal_header_ts=int(row["signal_header_ts"])
            if row.get("signal_header_ts") is not None
            else None,
            signal_step=str(row["signal_step"]) if row.get("signal_step") else None,
            recap_markdown=str(row.get("recap_markdown") or ""),
            mood_md_row=str(row.get("mood_md_row") or ""),
            source=str(row.get("source") or "manual"),
            created_at=self._serialize_ts(row.get("created_at")),
            updated_at=self._serialize_ts(row.get("updated_at")),
            completed_at=self._serialize_opt_ts(row.get("completed_at")),
            expires_at=self._serialize_ts(row.get("expires_at")),
        )

    def _require_enabled_and_db(self) -> MoodDbProtocol:
        if not self._cfg.mood.enabled:
            raise MoodDisabledError("Mood review subsystem is disabled in configuration")
        if self._db is None:
            raise MoodDisabledError("Mood review database is not configured")
        return self._db

    async def _run_state_tool(self, args: list[str]) -> str:
        """Execute State.ts strictly via create_subprocess_exec (never shell=True)."""
        tool_path = Path(self._cfg.mood.state_tool_path)
        if not tool_path.is_file():
            raise MoodToolError(
                f"State.ts tool not found at {tool_path}",
                status_code=503,
            )

        cmd = [self._bun_bin, str(tool_path), *args]
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as exc:
            raise MoodToolError(
                f"Bun runtime not found ({self._bun_bin!r}); cannot run State.ts",
                status_code=503,
            ) from exc
        except OSError as exc:
            raise MoodToolError(
                f"Failed to launch State.ts: {exc}",
                status_code=502,
            ) from exc

        try:
            stdout_b, stderr_b = await asyncio.wait_for(
                proc.communicate(),
                timeout=STATE_TOOL_TIMEOUT_SECONDS,
            )
        except TimeoutError as exc:
            try:
                proc.kill()
                await proc.wait()
            except Exception:
                pass
            raise MoodToolError(
                f"State.ts timed out after {STATE_TOOL_TIMEOUT_SECONDS:.0f}s",
                status_code=502,
            ) from exc

        stdout_text = stdout_b.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_b.decode("utf-8", errors="replace").strip()
        if proc.returncode != 0:
            detail = stderr_text or stdout_text or f"exit code {proc.returncode}"
            raise MoodToolError(f"State.ts failed: {detail}", status_code=502)
        return stdout_text

    async def _read_mood_md(self) -> tuple[str, str, list[MoodHistoryEntry]]:
        if not self.is_state_tool_available():
            return "", "", []
        try:
            out = await self._run_state_tool(["mood-md"])
        except MoodToolError:
            log.warning("Could not fetch mood-md history from State.ts", exc_info=True)
            return "", "", []
        return parse_mood_md_output(out)

    async def get_state(self) -> MoodStateResponse:
        """Return full authenticated Mood Review snapshot for /ui/mood and bridge-only /v1/mood."""
        protocol = self.get_protocol()
        state_tool_available = self.is_state_tool_available()
        active_reviews: dict[str, MoodReviewResponse] = {}
        recent_reviews: list[MoodReviewResponse] = []

        if self._cfg.mood.enabled and self._db is not None:
            await self.expire_stale_reviews()
            active_reviews = await self.get_active_reviews()
            recent_rows = await self._db.list_recent_mood_reviews(limit=20)
            recent_reviews = [self._serialize_row(r) for r in recent_rows]

        mood_md_header, mood_md_rule, recent_history = await self._read_mood_md()
        return MoodStateResponse(
            enabled=bool(self._cfg.mood.enabled),
            state_tool_available=state_tool_available,
            protocol_loaded=protocol.source == "protocol_file",
            protocol=protocol,
            active_reviews=active_reviews,
            recent_reviews=recent_reviews,
            mood_md_header=mood_md_header,
            mood_md_rule=mood_md_rule,
            recent_history=recent_history,
        )

    async def get_overview_summary(self) -> MoodOverviewSummary:
        """Return strictly non-PII summary for /v1/overview and /ui/overview."""
        if not self._cfg.mood.enabled:
            return MoodOverviewSummary(enabled=False, active_count=0, active_kinds=[])
        if self._db is None:
            return MoodOverviewSummary(enabled=True, active_count=0, active_kinds=[])
        try:
            await self.expire_stale_reviews()
            active_rows = await self._db.list_active_mood_reviews()
        except Exception:
            log.debug("Could not query active mood reviews for overview", exc_info=True)
            return MoodOverviewSummary(enabled=True, active_count=0, active_kinds=[])
        kinds: list[MoodReviewKind] = []
        for candidate in ("evening", "morning"):
            if any(str(r.get("kind")) == candidate for r in active_rows):
                kinds.append(candidate)
        return MoodOverviewSummary(
            enabled=True,
            active_count=len(kinds),
            active_kinds=kinds,
        )

    async def get_active_review(self, kind: MoodReviewKind) -> MoodReviewResponse | None:
        """Return the active review for *kind*, expiring stale rows first."""
        if self._db is None:
            return None
        await self.expire_stale_reviews()
        row = await self._db.get_active_mood_review_by_kind(kind)
        return self._serialize_row(row) if row is not None else None

    async def get_active_reviews(self) -> dict[str, MoodReviewResponse]:
        """Return all active reviews keyed by kind ('evening' / 'morning')."""
        if self._db is None:
            return {}
        await self.expire_stale_reviews()
        rows = await self._db.list_active_mood_reviews()
        out: dict[str, MoodReviewResponse] = {}
        for row in rows:
            serialized = self._serialize_row(row)
            out[serialized.kind] = serialized
        return out

    async def get_review_by_signal_poll_ts(self, poll_ts: int) -> MoodReviewResponse | None:
        """Look up an active review by its open Signal poll timestamp."""
        if self._db is None:
            return None
        await self.expire_stale_reviews()
        row = await self._db.get_mood_review_by_signal_poll_ts(poll_ts)
        return self._serialize_row(row) if row is not None else None

    async def start_or_resume_review(
        self,
        kind: MoodReviewKind,
        *,
        notify_signal: bool = False,
        recap_markdown: str = "",
        source: str = "ui",
    ) -> tuple[MoodReviewResponse, bool, bool]:
        """Start a new active review for *kind* or resume the existing active one.

        Returns ``(review, created, signal_sent)``. Suppresses Signal delivery when
        messenger DND or silent hours are currently active.
        """
        db = self._require_enabled_and_db()
        if kind not in ("evening", "morning"):
            raise MoodValidationError(f"Unsupported mood review kind: {kind!r}")

        await self.expire_stale_reviews()
        now_utc = self._now_utc()
        clean_recap = recap_markdown.replace("\x00", "").strip()
        clean_source = sanitize_note(source) or "manual"

        existing = await db.get_active_mood_review_by_kind(kind)
        created = False
        if existing is not None:
            if clean_recap and not str(existing.get("recap_markdown") or "").strip():
                updated = await db.update_mood_review_draft(
                    str(existing["id"]),
                    recap_markdown=clean_recap,
                )
                if updated is not None:
                    existing = updated
            review = self._serialize_row(existing)
        else:
            journal_day = self._compute_journal_day(kind, now_utc)
            expires_at = now_utc + timedelta(hours=int(self._cfg.mood.review_ttl_hours))
            review_id = new_mood_review_id()
            try:
                row = await db.create_mood_review(
                    review_id=review_id,
                    kind=kind,
                    journal_day=journal_day,
                    expires_at=expires_at,
                    source=clean_source,
                    recap_markdown=clean_recap,
                )
                review = self._serialize_row(row)
                created = True
            except Exception as exc:
                if not _is_unique_violation(exc):
                    raise
                raced = await db.get_active_mood_review_by_kind(kind)
                if raced is None:
                    raise
                review = self._serialize_row(raced)
                created = False

        signal_sent = False
        if notify_signal and self._signal_adapter is not None:
            if self._is_messenger_suppressed(now_utc):
                log.info(
                    "Suppressing Signal notification for mood review %s (messenger silent/DND)",
                    review.id,
                )
            else:
                try:
                    poll_ts, step, header_ts = await self._signal_adapter.send_or_advance_poll(
                        review,
                        send_recap=bool(review.recap_markdown),
                    )
                    if poll_ts is not None or step is not None or header_ts is not None:
                        updated_sig = await self.set_signal_state(
                            review.id,
                            poll_ts=poll_ts,
                            step=step,
                            header_ts=header_ts,
                        )
                        if updated_sig is not None:
                            review = updated_sig
                        signal_sent = poll_ts is not None
                except Exception:
                    log.warning(
                        "Signal adapter failed to notify for mood review %s",
                        review.id,
                        exc_info=True,
                    )

        if created or signal_sent:
            self._publish(
                {
                    "action": "started" if created else "resumed",
                    "id": review.id,
                    "kind": review.kind,
                    "status": review.status,
                    "journal_day": review.journal_day,
                }
            )

        return review, created, signal_sent

    async def trigger_review(self, req: MoodTriggerRequest) -> MoodTriggerResponse:
        """Start or resume a review and return a strictly non-PII receipt."""
        notify = (
            self._cfg.mood.signal_notify_on_trigger
            if req.notify_signal is None
            else bool(req.notify_signal)
        )
        review, created, signal_sent = await self.start_or_resume_review(
            req.kind,
            notify_signal=notify,
            recap_markdown=req.recap_markdown,
            source=req.source,
        )
        return MoodTriggerResponse(
            ok=True,
            id=review.id,
            kind=review.kind,
            status=review.status,
            journal_day=review.journal_day,
            created=created,
            signal_sent=signal_sent,
        )

    async def _get_active_review_or_raise(self, review_id: str) -> MoodReviewResponse:
        db = self._require_enabled_and_db()
        await self.expire_stale_reviews()
        row = await db.get_mood_review(review_id)
        if row is None:
            raise MoodNotFoundError(f"Mood review {review_id!r} not found")
        review = self._serialize_row(row)
        if review.status != "active":
            raise MoodConflictError(
                f"Mood review {review_id!r} is already {review.status} and cannot be modified"
            )
        return review

    async def patch_review(
        self,
        review_id: str,
        patch: MoodPatchRequest,
        *,
        from_signal: bool = False,
    ) -> MoodReviewResponse:
        """Merge partial answers, notes, session_note, and habits into an active draft."""
        db = self._require_enabled_and_db()
        current = await self._get_active_review_or_raise(review_id)

        allowed_dims = set(dimensions_for_kind(current.kind))
        allowed_habits = set(habits_for_kind(current.kind))

        next_answers: dict[str, MoodAnswerValue] = dict(current.answers)
        if patch.answers is not None:
            for code, val in patch.answers.items():
                if code not in allowed_dims:
                    raise MoodValidationError(
                        f"Dimension {code!r} is not part of a {current.kind} review"
                    )
                if val is None:
                    next_answers.pop(code, None)
                else:
                    validated = validate_answer_value(val)
                    if validated is None:
                        next_answers.pop(code, None)
                    else:
                        next_answers[code] = validated

        next_notes: dict[str, str] = dict(current.notes)
        if patch.notes is not None:
            for code, note_val in patch.notes.items():
                if code not in allowed_dims:
                    raise MoodValidationError(
                        f"Dimension {code!r} is not part of a {current.kind} review"
                    )
                cleaned_note = sanitize_note(note_val)
                if cleaned_note:
                    next_notes[code] = cleaned_note
                else:
                    next_notes.pop(code, None)

        next_session_note = (
            sanitize_note(patch.session_note)
            if patch.session_note is not None
            else current.session_note
        )

        next_habits: list[MoodHabitCode] = list(current.habits)
        if patch.habits is not None:
            next_habits = []
            seen_habits: set[str] = set()
            for h in patch.habits:
                if h not in allowed_habits:
                    raise MoodValidationError(f"Habit {h!r} is not part of a {current.kind} review")
                if h not in seen_habits:
                    seen_habits.add(h)
                    next_habits.append(h)

        updated_row = await db.update_mood_review_draft(
            review_id,
            answers=next_answers,
            notes=next_notes,
            session_note=next_session_note,
            habits=next_habits,
        )
        if updated_row is None:
            raise MoodConflictError(f"Mood review {review_id!r} is no longer active")
        updated = self._serialize_row(updated_row)

        # If edited from WebUI/GTK and the currently open Signal poll dimension was just answered,
        # clean up the answered Signal poll and advance to the next unanswered step.
        if (
            not from_signal
            and self._signal_adapter is not None
            and updated.signal_poll_ts is not None
            and updated.signal_step
            and updated.signal_step in updated.answers
        ):
            try:
                await self._signal_adapter.cleanup_review_poll(updated)
                advance_view = updated.model_copy(
                    update={"signal_poll_ts": None, "signal_step": None}
                )
                (
                    next_poll_ts,
                    next_step,
                    next_header_ts,
                ) = await self._signal_adapter.send_or_advance_poll(
                    advance_view,
                    send_recap=False,
                )
                sig_updated = await self.set_signal_state(
                    updated.id,
                    poll_ts=next_poll_ts,
                    step=next_step,
                    header_ts=next_header_ts,
                )
                if sig_updated is not None:
                    updated = sig_updated
            except Exception:
                log.warning(
                    "Signal poll sync failed after cross-surface patch on %s",
                    updated.id,
                    exc_info=True,
                )

        self._publish(
            {
                "action": "updated",
                "id": updated.id,
                "kind": updated.kind,
                "status": updated.status,
                "answered_count": updated.answered_count,
                "total_dimensions": updated.total_dimensions,
            }
        )
        return updated

    async def set_signal_state(
        self,
        review_id: str,
        *,
        poll_ts: int | None,
        step: str | None,
        header_ts: int | None = None,
    ) -> MoodReviewResponse | None:
        """Update Signal poll tracking metadata on a mood review."""
        db = self._require_enabled_and_db()
        row = await db.update_mood_review_signal_state(
            review_id,
            poll_ts=poll_ts,
            step=step,
            header_ts=header_ts,
        )
        return self._serialize_row(row) if row is not None else None

    async def submit_review(
        self,
        review_id: str,
        *,
        from_signal: bool = False,
    ) -> MoodSubmitResponse:
        """Atomically commit rated dimensions and checked habits to State.ts and complete the review."""
        del from_signal
        db = self._require_enabled_and_db()
        current = await self._get_active_review_or_raise(review_id)

        ordered_dims = dimensions_for_kind(current.kind)
        ordered_habits = habits_for_kind(current.kind)

        rated_dims: list[tuple[str, int]] = []
        skipped_dims: list[str] = []
        for code in ordered_dims:
            raw_val = current.answers.get(code)
            if isinstance(raw_val, int) and not isinstance(raw_val, bool):
                if raw_val not in VALID_SIGNED_RATINGS or not _DIM_CODE_RE.match(code):
                    raise MoodValidationError(f"Invalid rating {raw_val!r} for dimension {code!r}")
                rated_dims.append((code, raw_val))
            else:
                skipped_dims.append(code)

        checked_habits: list[MoodHabitCode] = []
        for habit in ordered_habits:
            if habit in current.habits:
                if habit not in VALID_HABIT_CODES:
                    raise MoodValidationError(f"Invalid habit code {habit!r}")
                checked_habits.append(habit)

        if not rated_dims and not checked_habits:
            raise MoodValidationError(
                "At least one rating or habit is required to save; use cancel to discard."
            )

        # Build safe argv invocations before touching State.ts.
        clean_notes = {code: sanitize_note(current.notes.get(code)) for code, _ in rated_dims}
        has_per_dim_notes = any(bool(n) for n in clean_notes.values())
        clean_session_note = sanitize_note(current.session_note)

        log_commands: list[list[str]] = []
        for idx, (code, rating) in enumerate(rated_dims):
            note = clean_notes.get(code, "")
            if not note and idx == 0 and clean_session_note and not has_per_dim_notes:
                note = clean_session_note
            val_str = f"{rating:+d}"
            argv = ["log", f"{code}{val_str}"]
            if note:
                argv.extend(["--note", note])
            argv.extend(["--source", "interview", "--review", current.kind])
            log_commands.append(argv)

        reset_commands: list[list[str]] = [
            ["reset", habit, "--source", "interview"] for habit in checked_habits
        ]

        # Ensure State.ts exists before attempting any writes.
        tool_path = Path(self._cfg.mood.state_tool_path)
        if not tool_path.is_file():
            raise MoodToolError(
                f"State.ts tool not found at {tool_path}",
                status_code=503,
            )

        for argv in log_commands:
            await self._run_state_tool(argv)
        for argv in reset_commands:
            await self._run_state_tool(argv)

        mood_md_header = ""
        mood_md_rule = ""
        mood_md_row = ""
        try:
            md_out = await self._run_state_tool(["mood-md"])
            mood_md_header, mood_md_rule, history = parse_mood_md_output(md_out, tail_limit=0)
            for entry in reversed(history):
                if entry.day == current.journal_day:
                    mood_md_row = entry.markdown_row
                    break
            if not mood_md_row and history:
                mood_md_row = history[-1].markdown_row
        except MoodToolError:
            log.warning(
                "State.ts mood-md capture failed after submit of %s", review_id, exc_info=True
            )

        signal_cleaned = False
        if self._signal_adapter is not None and (
            current.signal_poll_ts is not None or current.signal_header_ts is not None
        ):
            try:
                signal_cleaned = bool(await self._signal_adapter.cleanup_review_poll(current))
            except Exception:
                log.warning(
                    "Signal poll cleanup failed during submit of %s",
                    review_id,
                    exc_info=True,
                )

        completed_row = await db.complete_mood_review(review_id, mood_md_row=mood_md_row)
        if completed_row is None:
            raise MoodConflictError(f"Mood review {review_id!r} could not be finalized")
        completed = self._serialize_row(completed_row)

        self._publish(
            {
                "action": "submitted",
                "id": completed.id,
                "kind": completed.kind,
                "status": completed.status,
                "journal_day": completed.journal_day,
            }
        )

        return MoodSubmitResponse(
            ok=True,
            review=completed,
            mood_md_header=mood_md_header,
            mood_md_rule=mood_md_rule,
            mood_md_row=mood_md_row,
            logged_dims=[code for code, _ in rated_dims],
            skipped_dims=skipped_dims,
            reset_habits=checked_habits,
            signal_cleaned=signal_cleaned,
        )

    async def cancel_review(
        self,
        review_id: str,
        *,
        from_signal: bool = False,
    ) -> MoodCancelResponse:
        """Cancel an active mood review, cleaning up any open Signal poll."""
        del from_signal
        db = self._require_enabled_and_db()
        current = await self._get_active_review_or_raise(review_id)

        signal_cleaned = False
        if self._signal_adapter is not None and (
            current.signal_poll_ts is not None or current.signal_header_ts is not None
        ):
            try:
                signal_cleaned = bool(await self._signal_adapter.cleanup_review_poll(current))
            except Exception:
                log.warning(
                    "Signal poll cleanup failed during cancel of %s",
                    review_id,
                    exc_info=True,
                )

        cancelled_row = await db.cancel_mood_review(review_id)
        if cancelled_row is None:
            raise MoodConflictError(f"Mood review {review_id!r} is no longer active")

        self._publish(
            {
                "action": "cancelled",
                "id": current.id,
                "kind": current.kind,
                "status": "cancelled",
            }
        )
        return MoodCancelResponse(
            ok=True,
            id=current.id,
            kind=current.kind,
            status="cancelled",
            signal_cleaned=signal_cleaned,
        )

    async def expire_stale_reviews(self) -> int:
        """Expire active mood reviews past expires_at and clean up any open Signal polls."""
        if self._db is None:
            return 0
        now_utc = self._now_utc()
        expired_rows = await self._db.expire_stale_mood_reviews(now=now_utc)
        if not expired_rows:
            return 0

        expired_ids: list[str] = []
        for row in expired_rows:
            serialized = self._serialize_row(row)
            expired_ids.append(serialized.id)
            if self._signal_adapter is not None and (
                serialized.signal_poll_ts is not None or serialized.signal_header_ts is not None
            ):
                try:
                    await self._signal_adapter.cleanup_review_poll(serialized)
                except Exception:
                    log.warning(
                        "Signal poll cleanup failed while expiring mood review %s",
                        serialized.id,
                        exc_info=True,
                    )

        self._publish(
            {
                "action": "expired",
                "count": len(expired_ids),
                "ids": expired_ids,
            }
        )
        return len(expired_ids)
