"""Zero-LLM mtime-cached (Bio)-Feedback snapshot reader & direct JSONL logger for Principal Gateway.

Reads ``$LIFEOS_CWD/USER/STATE/{current.json,log.jsonl,body-current.json,body.jsonl}``
via per-file ``(st_mtime_ns, st_size)`` caching and appends structured Mind/Body/Bodyscale
records directly to ``$LIFEOS_CWD/USER/STATE/body.jsonl`` with **zero LLM calls**.

Enforces a strict privacy split mirroring ``PimSnapshotReader``:
- ``summary()`` returns ``BioFeedbackSummaryResponse`` (strictly non-PII availability,
  timestamps, and stale-dimension counts — safe for Bearer ``GET /v1/biofeedback/summary``).
- ``ui_snapshot()`` returns ``BioFeedbackUiSnapshotResponse`` (full Mind/Mood +
  WellTrack Body/Pain + 14-day Mind/Body/Weight trend — strictly for UI-cookie ``GET /ui/biofeedback``).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import Field

from mypai.defaults import default_lifeos_cwd
from mypai.gateway.config import BioFeedbackConfig
from mypai.gateway.schemas import (
    BioFeedbackBodyEntry,
    BioFeedbackHistoryEntry,
    BioFeedbackLogRequest,
    BioFeedbackMindDimension,
    BioFeedbackSummaryResponse,
    BioFeedbackTrendPoint,
    BioFeedbackUiSnapshotResponse,
)

log = logging.getLogger(__name__)

# Pure English display labels for WellTrack's 0..5 pain intensity scale.
PAIN_LEVEL_LABELS: dict[int, str] = {
    0: "Pain-Free",
    1: "Mild",
    2: "Uncomfortable",
    3: "Severe",
    4: "Horrible",
    5: "Excruciating",
}

# Canonical 43 front/back WellTrack body_part IDs mapped to pure English region titles.
# Front: 23 regions; Back: 20 regions (total = 43).
WELLTRACK_BODY_PARTS: dict[str, str] = {
    # Front (23)
    "front_head": "Head (Front)",
    "front_face": "Face",
    "front_neck": "Neck (Front)",
    "front_left_shoulder": "Left Shoulder (Front)",
    "front_right_shoulder": "Right Shoulder (Front)",
    "front_chest": "Chest",
    "front_upper_abdomen": "Upper Abdomen",
    "front_lower_abdomen": "Lower Abdomen",
    "front_pelvis": "Pelvis / Groin",
    "front_left_upper_arm": "Left Upper Arm (Front)",
    "front_right_upper_arm": "Right Upper Arm (Front)",
    "front_left_forearm": "Left Forearm (Front)",
    "front_right_forearm": "Right Forearm (Front)",
    "front_left_hand": "Left Hand (Front)",
    "front_right_hand": "Right Hand (Front)",
    "front_left_thigh": "Left Thigh (Front)",
    "front_right_thigh": "Right Thigh (Front)",
    "front_left_knee": "Left Knee",
    "front_right_knee": "Right Knee",
    "front_left_shin": "Left Shin",
    "front_right_shin": "Right Shin",
    "front_left_foot": "Left Foot (Front)",
    "front_right_foot": "Right Foot (Front)",
    # Back (20)
    "back_head": "Head (Back)",
    "back_neck": "Neck (Back / Cervical Spine)",
    "back_left_shoulder": "Left Shoulder (Back)",
    "back_right_shoulder": "Right Shoulder (Back)",
    "back_upper_back_left": "Upper Back (Left)",
    "back_upper_back_middle": "Upper Back (Middle / Thoracic Spine)",
    "back_upper_back_right": "Upper Back (Right)",
    "back_lower_back_left": "Lower Back (Left)",
    "back_lower_back_middle": "Lower Back (Middle / Lumbar Spine)",
    "back_lower_back_right": "Lower Back (Right)",
    "back_left_glute": "Left Glute / Hip",
    "back_right_glute": "Right Glute / Hip",
    "back_left_upper_arm": "Left Upper Arm (Back)",
    "back_right_upper_arm": "Right Upper Arm (Back)",
    "back_left_forearm": "Left Forearm (Back)",
    "back_right_forearm": "Right Forearm (Back)",
    "back_left_thigh": "Left Thigh (Back / Hamstring)",
    "back_right_thigh": "Right Thigh (Back / Hamstring)",
    "back_left_calf": "Left Calf",
    "back_right_calf": "Right Calf",
}

_WELLTRACK_GROUP_MAP: dict[str, str] = {
    "front_head": "head_neck",
    "front_face": "head_neck",
    "front_neck": "head_neck",
    "back_head": "head_neck",
    "back_neck": "back_spine",
    "back_upper_back_left": "back_spine",
    "back_upper_back_middle": "back_spine",
    "back_upper_back_right": "back_spine",
    "back_lower_back_left": "back_spine",
    "back_lower_back_middle": "back_spine",
    "back_lower_back_right": "back_spine",
    "front_chest": "torso",
    "front_upper_abdomen": "torso",
    "front_lower_abdomen": "torso",
    "front_pelvis": "torso",
    "front_left_shoulder": "shoulders_arms",
    "front_right_shoulder": "shoulders_arms",
    "front_left_upper_arm": "shoulders_arms",
    "front_right_upper_arm": "shoulders_arms",
    "front_left_forearm": "shoulders_arms",
    "front_right_forearm": "shoulders_arms",
    "front_left_hand": "shoulders_arms",
    "front_right_hand": "shoulders_arms",
    "back_left_shoulder": "shoulders_arms",
    "back_right_shoulder": "shoulders_arms",
    "back_left_upper_arm": "shoulders_arms",
    "back_right_upper_arm": "shoulders_arms",
    "back_left_forearm": "shoulders_arms",
    "back_right_forearm": "shoulders_arms",
    "front_left_thigh": "legs_feet",
    "front_right_thigh": "legs_feet",
    "front_left_knee": "legs_feet",
    "front_right_knee": "legs_feet",
    "front_left_shin": "legs_feet",
    "front_right_shin": "legs_feet",
    "front_left_foot": "legs_feet",
    "front_right_foot": "legs_feet",
    "back_left_glute": "legs_feet",
    "back_right_glute": "legs_feet",
    "back_left_thigh": "legs_feet",
    "back_right_thigh": "legs_feet",
    "back_left_calf": "legs_feet",
    "back_right_calf": "legs_feet",
}


def build_body_parts_catalog() -> list[dict[str, str]]:
    """Return the canonical 43 WellTrack body-part catalog entries in deterministic order."""
    return [
        {
            "id": part_id,
            "side": "front" if part_id.startswith("front_") else "back",
            "group": _WELLTRACK_GROUP_MAP.get(part_id, "torso"),
            "label": label,
        }
        for part_id, label in WELLTRACK_BODY_PARTS.items()
    ]


def biofeedback_schema_payload() -> dict[str, Any]:
    """Return the canonical non-PII BioFeedback schema SSOT for WebUI and thin writers."""
    return {
        "schema_version": "welltrack/1.0",
        "body_part_labels": dict(WELLTRACK_BODY_PARTS),
        "body_parts_catalog": build_body_parts_catalog(),
        "pain_level_labels": {str(k): v for k, v in PAIN_LEVEL_LABELS.items()},
        "mind_dimensions": {
            code: {"label": spec[0], "stale_after_hours": spec[1]}
            for code, spec in MIND_DIMENSION_SPECS.items()
        },
        "region_aliases": dict(REGION_SHORT_ALIASES),
    }


class BioFeedbackSummaryWithSchema(BioFeedbackSummaryResponse):
    """Bearer-safe non-PII summary enriched with canonical 43 WellTrack body-part labels."""

    body_part_labels: dict[str, str] = Field(default_factory=lambda: dict(WELLTRACK_BODY_PARTS))
    pain_level_labels: dict[str, str] = Field(
        default_factory=lambda: {str(k): v for k, v in PAIN_LEVEL_LABELS.items()}
    )


class BioFeedbackUiSnapshotWithSchema(BioFeedbackUiSnapshotResponse):
    """Cookie-only UI snapshot enriched with canonical 43 WellTrack body-part labels & catalog."""

    body_part_labels: dict[str, str] = Field(default_factory=lambda: dict(WELLTRACK_BODY_PARTS))
    body_parts_catalog: list[dict[str, str]] = Field(default_factory=build_body_parts_catalog)
    pain_level_labels: dict[str, str] = Field(
        default_factory=lambda: {str(k): v for k, v in PAIN_LEVEL_LABELS.items()}
    )


# Pure English display titles and default staleness windows (hours) for State.ts Mind dimensions.
# Mirrors State.ts builtInDimensions while guaranteeing pure English UI labels.
MIND_DIMENSION_SPECS: dict[str, tuple[str, float]] = {
    "H": ("Overall", 72.0),
    "E": ("Energy", 36.0),
    "MT": ("Motivation", 72.0),
    "UR": ("Inner Calm", 72.0),
    "TP": ("Temperament", 72.0),
    "AN": ("Fearlessness", 72.0),
    "FK": ("Focus", 72.0),
    "M": ("Mood", 36.0),
    "AU": ("Outlook", 72.0),
    "SE": ("Self-Worth", 72.0),
    "ST": ("Stability", 72.0),
    "SZ": ("Social Drive", 72.0),
    "PR": ("Productivity", 72.0),
    "S": ("Sleep", 36.0),
    "SC": ("Sleep Quality", 36.0),
    "R": ("Relationships", 168.0),
    "F": ("Financial", 168.0),
    "C": ("Creativity", 72.0),
    "CF": ("Creative Freedom", 72.0),
}

_FRESHNESS_ONLY_DIMS: frozenset[str] = frozenset({"W", "K", "A"})
_HISTORY_WINDOW_DAYS = 14
_MAX_HISTORY_ENTRIES = 200

# Short UI/Signal region chip aliases -> canonical WellTrack body_part IDs.
REGION_SHORT_ALIASES: dict[str, str] = {
    "neck": "back_neck",
    "hws": "back_neck",
    "back": "back_lower_back_middle",
    "lower_back": "back_lower_back_middle",
    "lower-back": "back_lower_back_middle",
    "lws": "back_lower_back_middle",
    "upper_back": "back_upper_back_middle",
    "upper-back": "back_upper_back_middle",
    "bws": "back_upper_back_middle",
    "shoulder": "back_left_shoulder",
    "shoulders": "back_left_shoulder",
    "head": "front_head",
    "face": "front_face",
    "chest": "front_chest",
    "abdomen": "front_lower_abdomen",
    "stomach": "front_lower_abdomen",
    "pelvis": "front_pelvis",
    "hip": "back_left_glute",
    "hips": "back_left_glute",
    "glute": "back_left_glute",
    "glutes": "back_left_glute",
    "arm": "front_left_upper_arm",
    "arms": "front_left_upper_arm",
    "forearm": "front_left_forearm",
    "hand": "front_left_hand",
    "hands": "front_left_hand",
    "thigh": "front_left_thigh",
    "thighs": "front_left_thigh",
    "hamstring": "back_left_thigh",
    "knee": "front_left_knee",
    "knees": "front_left_knee",
    "shin": "front_left_shin",
    "calf": "back_left_calf",
    "calves": "back_left_calf",
    "foot": "front_left_foot",
    "feet": "front_left_foot",
}

SIGNAL_BIO_MIND_POLL_QUESTION = "Bio Check-In · Mind (±3, zero excluded)"
SIGNAL_BIO_MIND_POLL_OPTIONS: list[str] = [
    "+3 Peak",
    "+2 Good",
    "+1 Steady",
    "-1 Low",
    "-2 Drained",
    "-3 Rough",
]
SIGNAL_BIO_MIND_POLL_VALUES: tuple[int, ...] = (3, 2, 1, -1, -2, -3)

SIGNAL_BIO_BODY_POLL_QUESTION = "Bio Check-In · Body / Pain (0–5)"
SIGNAL_BIO_BODY_POLL_OPTIONS: list[str] = [
    "0 Pain-Free",
    "1 Mild",
    "2 Uncomfortable",
    "3 Severe",
    "4 Horrible",
    "5 Excruciating",
]
SIGNAL_BIO_BODY_POLL_VALUES: tuple[int, ...] = (0, 1, 2, 3, 4, 5)

_NUMBER_RE_STR = r"(\d+(?:[.,]\d+)?)"
_SCALE_WEIGHT_RE = re.compile(
    rf"(?:^|\b)(?:weight|wt|gewicht|scale|waage|w)\s*[:=]?\s*{_NUMBER_RE_STR}\s*(?:kg|kilos?)?\b",
    re.IGNORECASE,
)
_SCALE_WEIGHT_UNIT_RE = re.compile(
    rf"(?:^|\b){_NUMBER_RE_STR}\s*kg\b",
    re.IGNORECASE,
)
_SCALE_FAT_RE = re.compile(
    rf"(?:^|\b)(?:body\s*fat|body_fat|fat|k[oö]rperfett|fett|bf|f)\s*[:=]?\s*{_NUMBER_RE_STR}\s*(?:%|pct|percent|prozent)?\b",
    re.IGNORECASE,
)
_SCALE_FAT_UNIT_RE = re.compile(
    rf"(?:^|\b){_NUMBER_RE_STR}\s*%",
    re.IGNORECASE,
)
_SCALE_MUSCLE_RE = re.compile(
    rf"(?:^|\b)(?:muscle(?:\s*mass)?|muscle_mass|muskel(?:masse)?|mm)\s*[:=]?\s*{_NUMBER_RE_STR}\s*(?:kg|kilos?)?\b",
    re.IGNORECASE,
)
_SCALE_CUE_RE = re.compile(
    r"\b(?:weight|gewicht|scale|waage|body\s*fat|k[oö]rperfett|fat|fett|muscle|muskelmasse)\b",
    re.IGNORECASE,
)
_MIND_TOKEN_RE = re.compile(r"^(?:(?:m|mind)[:=]?)?([+-][0-9])$", re.IGNORECASE)
_MIND_WORD_VAL_RE = re.compile(r"^([+-]?[0-9])$")
_BODY_TOKEN_RE = re.compile(r"^(?:b|body)[:=]?([0-9])$", re.IGNORECASE)


def _to_float(raw: str) -> float:
    return float(raw.replace(",", "."))


def _safe_float(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    return float(raw)


def resolve_region_body_part(region: str) -> str:
    """Resolve a short region chip name or canonical WellTrack ID into a ``body_part`` ID."""
    cleaned = region.strip().lower().replace(" ", "_")
    if cleaned in WELLTRACK_BODY_PARTS:
        return cleaned
    if cleaned in REGION_SHORT_ALIASES:
        return REGION_SHORT_ALIASES[cleaned]
    hyphen = cleaned.replace("_", "-")
    if hyphen in REGION_SHORT_ALIASES:
        return REGION_SHORT_ALIASES[hyphen]
    return cleaned


def _format_mind_val(val: int) -> str:
    return f"+{val}" if val > 0 else str(val)


def format_bio_log_confirmation(entry: dict[str, Any]) -> str:
    """Format a crisp ``✅`` Signal/UI confirmation for an appended ``body.jsonl`` entry."""
    parts: list[str] = []
    mind = entry.get("mind")
    body = entry.get("body")
    regions = [str(r) for r in (entry.get("regions") or []) if str(r).strip()]
    weight = entry.get("weight_kg")
    fat = entry.get("body_fat_pct")
    muscle = entry.get("muscle_mass_kg")
    note = str(entry.get("note") or "").strip()

    has_scale = any(v is not None for v in (weight, fat, muscle))
    has_mind_body = mind is not None or body is not None

    if has_scale and not has_mind_body:
        scale_bits: list[str] = []
        if weight is not None:
            scale_bits.append(f"{float(weight):.1f} kg")
        if fat is not None:
            scale_bits.append(f"{float(fat):.1f}% fat")
        if muscle is not None:
            scale_bits.append(f"{float(muscle):.1f} kg muscle")
        detail = " · ".join(scale_bits)
        note_bit = f" · {note}" if note else ""
        return f"✅ **Scale logged:** {detail}{note_bit} → `USER/STATE/body.jsonl`"

    if mind is not None:
        parts.append(f"Mind {_format_mind_val(int(mind))}")
    if body is not None:
        reg_bit = f" ({', '.join(regions)})" if regions else ""
        parts.append(f"Body {int(body)}{reg_bit}")
    if weight is not None:
        parts.append(f"{float(weight):.1f} kg")
    if fat is not None:
        parts.append(f"{float(fat):.1f}% fat")
    if muscle is not None:
        parts.append(f"{float(muscle):.1f} kg muscle")
    if note:
        parts.append("Note saved")

    return f"✅ **Logged** · {' · '.join(parts)} → `USER/STATE/body.jsonl`"


def parse_bio_shorthand(raw: str, *, source: str = "signal") -> BioFeedbackLogRequest:
    """Deterministic 0-LLM parser for ``/bio`` shorthand and bodyscale commands.

    Examples:
    - ``"+2 b1 neck slept well"`` -> ``mind=2, body=1, regions=["neck"], note="slept well"``
    - ``"weight 78.4 fat 14.2 muscle 61.5"`` -> ``weight_kg=78.4, body_fat_pct=14.2, muscle_mass_kg=61.5``
    - ``"scale 78.4kg 14.2% 61.5kg"`` -> ``weight_kg=78.4, body_fat_pct=14.2, muscle_mass_kg=61.5``
    """
    text = raw.strip()
    if text.lower().startswith("/bio"):
        text = text[4:].strip()
    if not text:
        raise ValueError("Empty /bio shorthand")

    working = text
    weight_kg: float | None = None
    body_fat_pct: float | None = None
    muscle_mass_kg: float | None = None

    m_weight = _SCALE_WEIGHT_RE.search(working)
    if m_weight:
        weight_kg = _to_float(m_weight.group(1))
        working = working[: m_weight.start()] + " " + working[m_weight.end() :]

    m_fat = _SCALE_FAT_RE.search(working)
    if m_fat:
        body_fat_pct = _to_float(m_fat.group(1))
        working = working[: m_fat.start()] + " " + working[m_fat.end() :]

    m_muscle = _SCALE_MUSCLE_RE.search(working)
    if m_muscle:
        muscle_mass_kg = _to_float(m_muscle.group(1))
        working = working[: m_muscle.start()] + " " + working[m_muscle.end() :]

    # Unit-based scale fallback (e.g. "78.4kg 14.2% 61.5kg")
    if weight_kg is None:
        m_wu = _SCALE_WEIGHT_UNIT_RE.search(working)
        if m_wu:
            weight_kg = _to_float(m_wu.group(1))
            working = working[: m_wu.start()] + " " + working[m_wu.end() :]
    if body_fat_pct is None:
        m_fu = _SCALE_FAT_UNIT_RE.search(working)
        if m_fu:
            body_fat_pct = _to_float(m_fu.group(1))
            working = working[: m_fu.start()] + " " + working[m_fu.end() :]
    if muscle_mass_kg is None and weight_kg is not None:
        m_mu = _SCALE_WEIGHT_UNIT_RE.search(working)
        if m_mu:
            muscle_mass_kg = _to_float(m_mu.group(1))
            working = working[: m_mu.start()] + " " + working[m_mu.end() :]

    tokens = [tok for tok in working.split() if tok]
    mind: int | None = None
    body: int | None = None
    regions: list[str] = []
    note_tokens: list[str] = []

    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower().strip(",;")

        if low in ("scale", "waage") and (
            weight_kg is not None or body_fat_pct is not None or muscle_mass_kg is not None
        ):
            i += 1
            continue

        # Explicit "mind +2" / "mind -1"
        if low == "mind" and mind is None and i + 1 < len(tokens):
            m_val = _MIND_WORD_VAL_RE.match(tokens[i + 1].strip(",;"))
            if m_val:
                val = int(m_val.group(1))
                if val == 0 or val < -3 or val > 3:
                    raise ValueError("Mind value must be in -3..+3 (zero excluded)")
                mind = val
                i += 2
                continue

        # Explicit "body 1" / "pain 2"
        if low in ("body", "pain") and body is None and i + 1 < len(tokens):
            nxt = tokens[i + 1].strip(",;")
            if nxt.isdigit():
                val = int(nxt)
                if val < 0 or val > 5:
                    raise ValueError("Body/Pain value must be in 0..5")
                body = val
                i += 2
                continue

        # Compact mind token: "+2", "-1", "m+2", "m-3"
        if mind is None and not note_tokens:
            m_tok = _MIND_TOKEN_RE.match(low)
            if m_tok:
                val = int(m_tok.group(1))
                if val == 0 or val < -3 or val > 3:
                    raise ValueError("Mind value must be in -3..+3 (zero excluded)")
                mind = val
                i += 1
                continue

        # Compact body token: "b0".."b5", "body:1"
        if body is None and not note_tokens:
            b_tok = _BODY_TOKEN_RE.match(low)
            if b_tok:
                val = int(b_tok.group(1))
                if val < 0 or val > 5:
                    raise ValueError("Body/Pain value must be in 0..5")
                body = val
                i += 1
                continue

        # Leading region chips immediately after mind/body tokens (before free-text note starts)
        if not note_tokens and (body is not None or mind is not None):
            clean_reg = low.replace("-", "_")
            if clean_reg in ("pain_free", "painfree"):
                if body is None:
                    body = 0
                i += 1
                continue
            if (
                low in REGION_SHORT_ALIASES
                or clean_reg in REGION_SHORT_ALIASES
                or clean_reg in WELLTRACK_BODY_PARTS
            ):
                if low not in regions:
                    regions.append(low)
                i += 1
                continue

        note_tokens.append(tok)
        i += 1

    note = " ".join(note_tokens).strip(" ,;-")
    return BioFeedbackLogRequest(
        mind=mind,
        body=body,
        regions=regions,
        note=note,
        weight_kg=weight_kg,
        body_fat_pct=body_fat_pct,
        muscle_mass_kg=muscle_mass_kg,
        source=source,
    )


def parse_bodyscale_transcript(
    transcript: str,
    *,
    source: str = "voice",
) -> BioFeedbackLogRequest | None:
    """Deterministic 0-LLM parser for voice-note bodyscale dictations (e.g. ``'weight 78.4 fat 14.2'``).

    Returns ``None`` if the transcript is not a concise bodyscale dictation so normal voice notes
    continue cleanly to VoiceNoteRouter / chat.
    """
    cleaned = " ".join(transcript.strip().split())
    if not cleaned or len(cleaned) > 240:
        return None
    if not _SCALE_CUE_RE.search(cleaned):
        return None

    working = cleaned
    weight_kg: float | None = None
    body_fat_pct: float | None = None
    muscle_mass_kg: float | None = None

    m_weight = _SCALE_WEIGHT_RE.search(working)
    if m_weight:
        weight_kg = _to_float(m_weight.group(1))
        working = working[: m_weight.start()] + " " + working[m_weight.end() :]
    else:
        m_wu = _SCALE_WEIGHT_UNIT_RE.search(working)
        if m_wu:
            weight_kg = _to_float(m_wu.group(1))
            working = working[: m_wu.start()] + " " + working[m_wu.end() :]

    m_fat = _SCALE_FAT_RE.search(working)
    if m_fat:
        body_fat_pct = _to_float(m_fat.group(1))
        working = working[: m_fat.start()] + " " + working[m_fat.end() :]
    else:
        m_fu = _SCALE_FAT_UNIT_RE.search(working)
        if m_fu:
            body_fat_pct = _to_float(m_fu.group(1))
            working = working[: m_fu.start()] + " " + working[m_fu.end() :]

    m_muscle = _SCALE_MUSCLE_RE.search(working)
    if m_muscle:
        muscle_mass_kg = _to_float(m_muscle.group(1))
        working = working[: m_muscle.start()] + " " + working[m_muscle.end() :]

    if weight_kg is None and body_fat_pct is None and muscle_mass_kg is None:
        return None

    # Guard against long conversational sentences that merely mention a weight incidentally
    filler_stripped = re.sub(
        r"\b(?:scale|waage|log|logged|today|heute|morning|morgens|and|und|is|ist|my|mein|percent|prozent|kg|kilos?)\b",
        " ",
        working,
        flags=re.IGNORECASE,
    )
    residual_words = [w for w in re.split(r"[\s,;.:!?/-]+", filler_stripped) if w]
    if len(residual_words) > 6:
        return None

    note = " ".join(residual_words).strip()
    try:
        return BioFeedbackLogRequest(
            weight_kg=weight_kg,
            body_fat_pct=body_fat_pct,
            muscle_mass_kg=muscle_mass_kg,
            note=note,
            source=source,
        )
    except ValueError:
        return None


_SYMPTOM_REGION_CUES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\b(?:headache|migraine|kopfschmerz\w*|kopfweh|forehead|temple)\b", re.IGNORECASE
        ),
        "front_head",
    ),
    (re.compile(r"\b(?:neck|nacken|cervical|hws)\b", re.IGNORECASE), "back_neck"),
    (
        re.compile(r"\b(?:lower\s*back|lumbar|lws|kreuzschmerz\w*)\b", re.IGNORECASE),
        "back_lower_back_middle",
    ),
    (re.compile(r"\b(?:upper\s*back|thoracic|bws)\b", re.IGNORECASE), "back_upper_back_middle"),
    (
        re.compile(r"\b(?:back\s*pain|r[uü]ckenschmerz\w*)\b", re.IGNORECASE),
        "back_lower_back_middle",
    ),
    (re.compile(r"\b(?:shoulder|schulter)\b", re.IGNORECASE), "back_left_shoulder"),
    (re.compile(r"\b(?:knee|knie)\b", re.IGNORECASE), "front_left_knee"),
    (re.compile(r"\b(?:chest|brust)\b", re.IGNORECASE), "front_chest"),
    (re.compile(r"\b(?:stomach|abdomen|bauch)\b", re.IGNORECASE), "front_lower_abdomen"),
)
_SEVERE_PAIN_RE = re.compile(
    r"\b(?:severe|bad|pounding|intense|terrible|stark\w*|heftig\w*|schlimm\w*)\b", re.IGNORECASE
)
_MILD_PAIN_RE = re.compile(r"\b(?:mild|slight|light|minor|leicht\w*|bisschen)\b", re.IGNORECASE)


def build_biofeedback_request_from_intent(
    payload: Mapping[str, Any] | None,
    *,
    fallback_note: str = "",
    source: str = "voice",
) -> BioFeedbackLogRequest | None:
    """Build a validated ``BioFeedbackLogRequest`` from a Stage-2 multi-intent biofeedback payload.

    Keeps ``biofeedback.py`` as the sole schema & validation SSOT for ``body.jsonl`` writes.
    Returns ``None`` (fail-closed) if no valid metric or body symptom can be extracted.
    """
    data = payload if isinstance(payload, Mapping) else {}
    note = str(data.get("note") or "").strip() or fallback_note.strip()

    raw_mind = data.get("mind")
    mind: int | None = None
    if (
        isinstance(raw_mind, int)
        and not isinstance(raw_mind, bool)
        and -3 <= raw_mind <= 3
        and raw_mind != 0
    ):
        mind = raw_mind

    raw_body = data.get("body")
    body: int | None = None
    if isinstance(raw_body, int) and not isinstance(raw_body, bool) and 0 <= raw_body <= 5:
        body = raw_body

    weight_kg = _safe_float(data.get("weight_kg"))
    body_fat_pct = _safe_float(data.get("body_fat_pct"))
    muscle_mass_kg = _safe_float(data.get("muscle_mass_kg"))

    raw_regions = data.get("regions")
    regions: list[str] = []
    if isinstance(raw_regions, list):
        for item in raw_regions:
            cleaned = str(item).strip().lower()
            if cleaned and cleaned not in regions:
                regions.append(cleaned)

    if not regions and note:
        for pattern, region_id in _SYMPTOM_REGION_CUES:
            if pattern.search(note) and region_id not in regions:
                regions.append(region_id)

    # If the model put a scale reading only in text, extract it cleanly.
    if weight_kg is None and body_fat_pct is None and muscle_mass_kg is None and note:
        scale_probe = parse_bodyscale_transcript(note, source=source)
        if scale_probe is not None:
            weight_kg = scale_probe.weight_kg
            body_fat_pct = scale_probe.body_fat_pct
            muscle_mass_kg = scale_probe.muscle_mass_kg

    # Physical symptom with identified region but omitted numeric intensity -> default WellTrack intensity.
    if (
        mind is None
        and body is None
        and weight_kg is None
        and body_fat_pct is None
        and muscle_mass_kg is None
        and regions
    ):
        if _SEVERE_PAIN_RE.search(note):
            body = 3
        elif _MILD_PAIN_RE.search(note):
            body = 1
        else:
            body = 2

    if (
        mind is None
        and body is None
        and weight_kg is None
        and body_fat_pct is None
        and muscle_mass_kg is None
    ):
        return None

    try:
        return BioFeedbackLogRequest(
            mind=mind,
            body=body,
            regions=regions,
            note=note,
            weight_kg=weight_kg,
            body_fat_pct=body_fat_pct,
            muscle_mass_kg=muscle_mass_kg,
            source=source,
        )
    except ValueError:
        return None


async def parse_bodyscale_with_tiny_fallback(
    transcript: str,
    *,
    router_base_url: str | None = None,
    http_client: httpx.AsyncClient | None = None,
    source: str = "voice",
) -> BioFeedbackLogRequest | None:
    """Parse bodyscale transcript deterministically (0 LLM), with optional local-tiny JSON fallback."""
    direct = parse_bodyscale_transcript(transcript, source=source)
    if direct is not None:
        return direct
    if not router_base_url or not _SCALE_CUE_RE.search(transcript):
        return None
    if not re.search(r"\d", transcript) or len(transcript.strip()) > 240:
        return None

    url = f"{router_base_url.rstrip('/')}/chat/completions"
    payload = {
        "model": "tiny",
        "temperature": 0.0,
        "max_tokens": 120,
        "response_format": {"type": "json_object"},
        "messages": [
            {
                "role": "system",
                "content": (
                    "Extract bodyscale measurements from the user's short dictation. "
                    "Return JSON ONLY: "
                    '{"is_scale": bool, "weight_kg": number|null, "body_fat_pct": number|null, '
                    '"muscle_mass_kg": number|null, "note": string}. '
                    "Set is_scale=false if this is not a bodyscale measurement."
                ),
            },
            {"role": "user", "content": transcript.strip()},
        ],
    }
    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(timeout=8.0)
    try:
        resp = await client.post(url, json=payload, headers={"X-Client-Id": "mypai-bio"})
        resp.raise_for_status()
        body = resp.json()
        choices = body.get("choices") or []
        content = (
            str((choices[0].get("message") or {}).get("content") or "").strip() if choices else ""
        )
        if not content:
            return None
        parsed = json.loads(content)
        if not isinstance(parsed, dict) or not parsed.get("is_scale"):
            return None
        return BioFeedbackLogRequest(
            weight_kg=_safe_float(parsed.get("weight_kg")),
            body_fat_pct=_safe_float(parsed.get("body_fat_pct")),
            muscle_mass_kg=_safe_float(parsed.get("muscle_mass_kg")),
            note=str(parsed.get("note") or "").strip(),
            source=source,
        )
    except Exception:
        log.debug("Optional local-tiny bodyscale parse skipped/failed", exc_info=True)
        return None
    finally:
        if owns_client:
            await client.aclose()


def append_body_log_entry(
    state_dir: Path,
    req: BioFeedbackLogRequest,
    *,
    day_start: str = "05:00",
    tz: tzinfo | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Append one canonical Mind/Body/Bodyscale JSONL record to ``<state_dir>/body.jsonl`` (0 LLM)."""
    root = state_dir.expanduser()
    if root.is_symlink():
        raise PermissionError("Refusing to write biofeedback log to symlinked state_dir")
    root.mkdir(parents=True, exist_ok=True)
    resolved_root = root.resolve()

    target = root / "body.jsonl"
    if target.is_symlink():
        raise PermissionError("Refusing to write biofeedback log to symlinked body.jsonl")
    resolved_target = target.resolve()
    if not resolved_target.is_relative_to(resolved_root):
        raise PermissionError("body.jsonl resolved outside state_dir")

    cur = _normalize_now(now)
    eff_tz = tz if tz is not None else _default_local_tz()
    ts_str = cur.isoformat().replace("+00:00", "Z")
    journal_day = compute_welltrack_day(cur, day_start=day_start, tz=eff_tz)

    has_scale = any(v is not None for v in (req.weight_kg, req.body_fat_pct, req.muscle_mass_kg))
    if req.mind is None and req.body is None and has_scale:
        kind: Literal["bio", "scale", "mind", "pain_free", "pain"] = "scale"
    elif req.mind is not None and req.body is None and not has_scale:
        kind = "mind"
    elif req.mind is None and req.body == 0 and not has_scale:
        kind = "pain_free"
    elif req.mind is None and req.body is not None and req.body > 0 and not has_scale:
        kind = "pain"
    else:
        kind = "bio"

    entries: list[dict[str, Any]] = []
    if req.body is not None and req.body > 0:
        for reg in req.regions:
            if reg in ("pain-free", "pain_free"):
                continue
            bp = resolve_region_body_part(reg)
            entries.append(
                {
                    "body_part": bp,
                    "label": body_part_label(bp, fallback=reg),
                    "level": int(req.body),
                }
            )

    record: dict[str, Any] = {
        "ts": ts_str,
        "date": journal_day,
        "day": journal_day,
        "kind": kind,
        "mind": req.mind,
        "body": req.body,
        "regions": list(req.regions),
        "note": req.note,
        "weight_kg": req.weight_kg,
        "body_fat_pct": req.body_fat_pct,
        "muscle_mass_kg": req.muscle_mass_kg,
        "source": req.source,
        "entries": entries,
    }

    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with resolved_target.open("a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()

    return record


def pain_level_label(level: int) -> str:
    """Return the canonical pure-English label for WellTrack intensity ``0..5``."""
    clamped = max(0, min(5, int(level)))
    return PAIN_LEVEL_LABELS[clamped]


def format_pain_level(level: int) -> str:
    """Return ``'<level> <English Label>'`` (e.g. ``'0 Pain-Free'``, ``'3 Severe'``)."""
    clamped = max(0, min(5, int(level)))
    return f"{clamped} {PAIN_LEVEL_LABELS[clamped]}"


def body_part_label(body_part: str, fallback: str | None = None) -> str:
    """Resolve pure-English anatomical region title for a canonical WellTrack ``body_part`` ID."""
    clean = body_part.strip().lower()
    if clean in WELLTRACK_BODY_PARTS:
        return WELLTRACK_BODY_PARTS[clean]
    if fallback and fallback.strip():
        return fallback.strip()
    return clean.replace("_", " ").title() if clean else "Unknown Region"


def _default_local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_datetime(raw: Any, *, default_tz: tzinfo = timezone.utc) -> datetime | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _parse_day_start_minutes(day_start: str) -> int:
    try:
        hours_s, mins_s = day_start.strip().split(":", 1)
        hours = int(hours_s)
        mins = int(mins_s)
        if 0 <= hours <= 23 and 0 <= mins <= 59:
            return hours * 60 + mins
    except (ValueError, AttributeError):
        pass
    return 5 * 60  # WellTrack canonical 05:00 boundary


def compute_welltrack_day(
    dt: datetime,
    *,
    day_start: str = "05:00",
    tz: tzinfo | None = None,
) -> str:
    """Compute the WellTrack journal day (``YYYY-MM-DD``) respecting the ``05:00`` day boundary."""
    eff_tz = tz if tz is not None else _default_local_tz()
    local_dt = dt.astimezone(eff_tz)
    boundary_mins = _parse_day_start_minutes(day_start)
    cur_mins = local_dt.hour * 60 + local_dt.minute
    journal_date: date = local_dt.date()
    if cur_mins < boundary_mins:
        journal_date = journal_date - timedelta(days=1)
    return journal_date.isoformat()


def _parse_date_iso(raw: Any) -> date | None:
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if len(text) < 10:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _safe_signed_value(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = int(raw)
    if val == 0 or val < -3 or val > 3:
        return None
    return val


def _safe_pain_level(raw: Any) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return None
    val = int(raw)
    if val < 0 or val > 5:
        return None
    return val


@dataclass(slots=True)
class _CachedFile:
    sig: tuple[int, int]
    data: Any


class BioFeedbackSnapshotReader:
    """Mtime-cached, strictly read-only reader for ``$LIFEOS_CWD/USER/STATE/`` Mind & Body files."""

    def __init__(
        self,
        config: BioFeedbackConfig | None = None,
        *,
        tz: tzinfo | None = None,
    ) -> None:
        self._cfg = config or BioFeedbackConfig()
        self._state_dir = self._cfg.state_dir
        self._tz = tz
        self._file_cache: dict[str, _CachedFile] = {}
        self._load_count: int = 0

    @property
    def config(self) -> BioFeedbackConfig:
        return self._cfg

    @property
    def state_dir(self) -> Path:
        return self._state_dir

    @property
    def load_count(self) -> int:
        """Total disk reads across cached state files (useful for verifying mtime cache hits)."""
        return self._load_count

    def _effective_tz(self) -> tzinfo:
        return self._tz if self._tz is not None else _default_local_tz()

    def _resolve_safe_file(self, filename: str) -> Path | None:
        """Return *filename* strictly inside non-symlinked ``state_dir``, or None."""
        root = self._state_dir
        try:
            if root.is_symlink() or not root.is_dir():
                return None
            resolved_root = root.resolve()
            candidate = root / filename
            if candidate.is_symlink():
                return None
            if not candidate.is_file():
                return None
            resolved = candidate.resolve()
            if not resolved.is_relative_to(resolved_root):
                return None
            return resolved
        except OSError:
            return None

    def _read_cached_json(
        self, filename: str, errors: dict[str, str]
    ) -> tuple[dict[str, Any] | None, bool]:
        """Load a JSON object file using ``(st_mtime_ns, st_size)`` caching.

        Returns ``(parsed_dict_or_none, file_exists)``.
        """
        path = self._resolve_safe_file(filename)
        if path is None:
            self._file_cache.pop(filename, None)
            return None, False
        try:
            st = path.stat()
        except OSError:
            self._file_cache.pop(filename, None)
            return None, False

        sig = (st.st_mtime_ns, st.st_size)
        cached = self._file_cache.get(filename)
        if cached is not None and cached.sig == sig:
            return cached.data, True

        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            log.warning("Could not read biofeedback JSON %s: %s", path, exc)
            errors[filename] = f"invalid_json: {exc}"
            self._file_cache.pop(filename, None)
            return None, True

        if not isinstance(parsed, dict):
            errors[filename] = "expected JSON object"
            self._file_cache.pop(filename, None)
            return None, True

        self._file_cache[filename] = _CachedFile(sig=sig, data=parsed)
        self._load_count += 1
        return parsed, True

    def _read_cached_jsonl(
        self, filename: str, errors: dict[str, str]
    ) -> tuple[list[dict[str, Any]], bool]:
        """Load a JSONL file using ``(st_mtime_ns, st_size)`` caching.

        Returns ``(rows, file_exists)``.
        """
        path = self._resolve_safe_file(filename)
        if path is None:
            self._file_cache.pop(filename, None)
            return [], False
        try:
            st = path.stat()
        except OSError:
            self._file_cache.pop(filename, None)
            return [], False

        sig = (st.st_mtime_ns, st.st_size)
        cached = self._file_cache.get(filename)
        if cached is not None and cached.sig == sig:
            return cached.data, True

        rows: list[dict[str, Any]] = []
        bad_lines = 0
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            log.warning("Could not read biofeedback JSONL %s: %s", path, exc)
            errors[filename] = f"read_error: {exc}"
            self._file_cache.pop(filename, None)
            return [], True

        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                bad_lines += 1
                continue
            if isinstance(item, dict):
                rows.append(item)
            else:
                bad_lines += 1

        if bad_lines:
            errors[filename] = f"skipped {bad_lines} malformed line(s)"

        self._file_cache[filename] = _CachedFile(sig=sig, data=rows)
        self._load_count += 1
        return rows, True

    def _compute_snapshot(self, *, now: datetime | None = None) -> BioFeedbackUiSnapshotResponse:
        cur = _normalize_now(now)
        eff_tz = self._effective_tz()
        day_start = self._cfg.day_start
        current_day = compute_welltrack_day(cur, day_start=day_start, tz=eff_tz)
        cutoff_date = date.fromisoformat(current_day) - timedelta(days=_HISTORY_WINDOW_DAYS - 1)

        if not self._cfg.enabled:
            return BioFeedbackUiSnapshotWithSchema(
                configured=False,
                available=False,
                day_start=day_start,
                current_day=current_day,
            )

        dir_exists = not self._state_dir.is_symlink() and self._state_dir.is_dir()
        if not dir_exists:
            self._file_cache.clear()
            return BioFeedbackUiSnapshotWithSchema(
                configured=True,
                available=False,
                day_start=day_start,
                current_day=current_day,
            )

        errors: dict[str, str] = {}
        mind_current, has_mind_current = self._read_cached_json("current.json", errors)
        mind_log, has_mind_log = self._read_cached_jsonl("log.jsonl", errors)
        body_current, has_body_current = self._read_cached_json("body-current.json", errors)
        body_log, has_body_log = self._read_cached_jsonl("body.jsonl", errors)

        any_file = has_mind_current or has_mind_log or has_body_current or has_body_log
        if not any_file:
            return BioFeedbackUiSnapshotWithSchema(
                configured=True,
                available=False,
                day_start=day_start,
                current_day=current_day,
                errors=errors,
            )

        # 1. Mind/Mood dimensions from current.json (with fallback derivation from log.jsonl)
        mind_dims_raw: dict[str, dict[str, Any]] = {}
        windows_raw: dict[str, Any] = {}
        if isinstance(mind_current, dict):
            raw_dims = mind_current.get("dims")
            if isinstance(raw_dims, dict):
                for code, entry in raw_dims.items():
                    if isinstance(code, str) and isinstance(entry, dict):
                        mind_dims_raw[code.upper()] = entry
            raw_win = mind_current.get("windows")
            if isinstance(raw_win, dict):
                windows_raw = raw_win

        if not mind_dims_raw and mind_log:
            for row in mind_log:
                dim = str(row.get("dim") or "").strip().upper()
                if not dim or dim in _FRESHNESS_ONLY_DIMS:
                    continue
                mind_dims_raw[dim] = row

        mind_dimensions: list[BioFeedbackMindDimension] = []
        last_mind_dt: datetime | None = None
        last_mind_at: str | None = None
        latest_mind_note: str | None = None
        latest_note_dt: datetime | None = None
        stale_dimensions_count = 0

        # Order known Mind dimensions first, then any custom rating dims from current.json
        ordered_codes: list[str] = list(MIND_DIMENSION_SPECS.keys())
        for code in mind_dims_raw:
            if code not in MIND_DIMENSION_SPECS and code not in _FRESHNESS_ONLY_DIMS:
                ordered_codes.append(code)

        for code in ordered_codes:
            entry = mind_dims_raw.get(code)
            if entry is None:
                continue
            val = _safe_signed_value(entry.get("value"))
            if val is None and code not in MIND_DIMENSION_SPECS:
                continue

            ts_raw = entry.get("ts")
            ts_str = str(ts_raw).strip() if isinstance(ts_raw, str) and ts_raw.strip() else None
            ts_dt = _parse_iso_datetime(ts_str, default_tz=eff_tz) if ts_str else None

            default_label, default_stale_h = MIND_DIMENSION_SPECS.get(code, (code, 72.0))
            stale_h = default_stale_h
            win_obj = windows_raw.get(code)
            if isinstance(win_obj, dict):
                raw_stale = win_obj.get("stale")
                if isinstance(raw_stale, (int, float)) and raw_stale > 0:
                    stale_h = float(raw_stale)

            if ts_dt is None:
                is_stale = True
            else:
                age_hours = (cur - ts_dt).total_seconds() / 3600.0
                is_stale = age_hours > stale_h
                if last_mind_dt is None or ts_dt > last_mind_dt:
                    last_mind_dt = ts_dt
                    last_mind_at = ts_str

            note_raw = entry.get("note")
            if isinstance(note_raw, str) and note_raw.strip():
                if latest_note_dt is None or (ts_dt is not None and ts_dt >= latest_note_dt):
                    latest_note_dt = ts_dt or cur
                    latest_mind_note = note_raw.strip()

            if is_stale:
                stale_dimensions_count += 1

            mind_dimensions.append(
                BioFeedbackMindDimension(
                    key=code.lower(),
                    label=default_label,
                    code=code,
                    value=val,
                    updated_at=ts_str,
                    stale=is_stale,
                )
            )

        # Also check log.jsonl for newer mind timestamp / note
        for row in mind_log:
            ts_raw = row.get("ts")
            ts_str = str(ts_raw).strip() if isinstance(ts_raw, str) and ts_raw.strip() else None
            ts_dt = _parse_iso_datetime(ts_str, default_tz=eff_tz) if ts_str else None
            if ts_dt is not None and (last_mind_dt is None or ts_dt > last_mind_dt):
                last_mind_dt = ts_dt
                last_mind_at = ts_str
            note_raw = row.get("note")
            if isinstance(note_raw, str) and note_raw.strip():
                if latest_note_dt is None or (ts_dt is not None and ts_dt >= latest_note_dt):
                    latest_note_dt = ts_dt or cur
                    latest_mind_note = note_raw.strip()

        # 2. Body/Pain & Unified Bio/Scale from body.jsonl & body-current.json (WellTrack 0..5 + 05:00 day boundary)
        last_body_dt: datetime | None = None
        last_body_at: str | None = None
        body_history_14d: list[BioFeedbackHistoryEntry] = []

        # Track per-day body status for 14-day stats and current-day derivation
        day_has_pain: dict[str, bool] = {}
        day_has_pain_free: dict[str, bool] = {}
        latest_today_record: tuple[datetime, str, list[BioFeedbackBodyEntry]] | None = None
        latest_scale: dict[str, Any] | None = None
        latest_scale_dt: datetime | None = None
        trend_by_day: dict[str, dict[str, Any]] = {}

        for row in body_log:
            ts_raw = row.get("ts")
            ts_str = str(ts_raw).strip() if isinstance(ts_raw, str) and ts_raw.strip() else None
            ts_dt = _parse_iso_datetime(ts_str, default_tz=eff_tz) if ts_str else None
            if ts_dt is None or ts_str is None:
                continue

            raw_day = row.get("day") or row.get("date")
            parsed_day = _parse_date_iso(raw_day)
            row_day = (
                parsed_day.isoformat()
                if parsed_day is not None
                else compute_welltrack_day(ts_dt, day_start=day_start, tz=eff_tz)
            )
            row_date = date.fromisoformat(row_day)

            raw_kind = str(row.get("kind") or "").strip().lower()
            row_mind = _safe_signed_value(row.get("mind"))
            row_body = _safe_pain_level(row.get("body"))
            row_weight = _safe_float(row.get("weight_kg"))
            row_fat = _safe_float(row.get("body_fat_pct"))
            row_muscle = _safe_float(row.get("muscle_mass_kg"))
            raw_regions = row.get("regions")
            row_regions = (
                [str(r).strip().lower() for r in raw_regions if str(r).strip()]
                if isinstance(raw_regions, list)
                else []
            )
            note_str = str(row.get("note") or "").strip()
            source_str = str(row.get("source") or "").strip()

            if row_mind is not None:
                if last_mind_dt is None or ts_dt > last_mind_dt:
                    last_mind_dt = ts_dt
                    last_mind_at = ts_str
                if note_str and (latest_note_dt is None or ts_dt >= latest_note_dt):
                    latest_note_dt = ts_dt
                    latest_mind_note = note_str

            has_scale_metrics = any(v is not None for v in (row_weight, row_fat, row_muscle))
            if has_scale_metrics and (latest_scale_dt is None or ts_dt >= latest_scale_dt):
                latest_scale_dt = ts_dt
                latest_scale = {
                    "ts": ts_str,
                    "date": row_day,
                    "weight_kg": row_weight,
                    "body_fat_pct": row_fat,
                    "muscle_mass_kg": row_muscle,
                }

            raw_entries = row.get("entries")
            parsed_entries: list[BioFeedbackBodyEntry] = []
            if isinstance(raw_entries, list):
                for item in raw_entries:
                    if not isinstance(item, dict):
                        continue
                    bp = str(item.get("body_part") or "").strip()
                    lvl = _safe_pain_level(item.get("level"))
                    if not bp or lvl is None:
                        continue
                    parsed_entries.append(
                        BioFeedbackBodyEntry(
                            body_part=bp,
                            label=body_part_label(
                                bp,
                                fallback=str(item.get("label") or "").strip() or None,
                            ),
                            level=lvl,
                            level_label=pain_level_label(lvl),
                            updated_at=ts_str,
                        )
                    )

            has_body_signal = (
                raw_kind in ("pain", "pain_free") or row_body is not None or bool(parsed_entries)
            )
            if has_body_signal or has_scale_metrics:
                if last_body_dt is None or ts_dt > last_body_dt:
                    last_body_dt = ts_dt
                    last_body_at = ts_str

            if raw_kind == "scale" and not has_body_signal and row_mind is None:
                hist_kind: Literal["mind", "pain_free", "pain", "bio", "scale"] = "scale"
            elif raw_kind == "bio":
                hist_kind = "bio"
            elif raw_kind == "mind" and not has_body_signal and not has_scale_metrics:
                hist_kind = "mind"
            elif raw_kind == "pain_free":
                hist_kind = "pain_free"
            elif raw_kind == "pain":
                hist_kind = "pain"
            elif (row_body is not None and row_body > 0) or any(
                e.level > 0 for e in parsed_entries
            ):
                hist_kind = "pain"
            elif has_body_signal:
                hist_kind = "pain_free"
            elif has_scale_metrics:
                hist_kind = "scale"
            else:
                hist_kind = "bio"

            effective_body_level: int | None = row_body
            if effective_body_level is None and has_body_signal:
                effective_body_level = max((e.level for e in parsed_entries), default=0)

            if row_date >= cutoff_date:
                if has_body_signal:
                    is_pain_row = (
                        hist_kind == "pain"
                        or (effective_body_level is not None and effective_body_level > 0)
                        or any(e.level > 0 for e in parsed_entries)
                    )
                    if is_pain_row:
                        day_has_pain[row_day] = True
                    else:
                        day_has_pain_free[row_day] = True

                day_bucket = trend_by_day.setdefault(
                    row_day,
                    {
                        "date": row_day,
                        "mind": None,
                        "body": None,
                        "weight_kg": None,
                        "body_fat_pct": None,
                        "muscle_mass_kg": None,
                        "regions": [],
                        "note": "",
                    },
                )
                if row_mind is not None:
                    day_bucket["mind"] = float(row_mind)
                if effective_body_level is not None:
                    day_bucket["body"] = int(effective_body_level)
                if row_weight is not None:
                    day_bucket["weight_kg"] = row_weight
                if row_fat is not None:
                    day_bucket["body_fat_pct"] = row_fat
                if row_muscle is not None:
                    day_bucket["muscle_mass_kg"] = row_muscle
                if row_regions:
                    day_bucket["regions"] = list(row_regions)
                elif parsed_entries:
                    day_bucket["regions"] = [e.body_part for e in parsed_entries if e.level > 0]
                if note_str:
                    day_bucket["note"] = note_str

                summary_payload: dict[str, Any] = {}
                if effective_body_level is not None:
                    summary_payload["max_level"] = effective_body_level
                    summary_payload["max_level_label"] = pain_level_label(effective_body_level)
                    summary_payload["region_count"] = len(
                        [e for e in parsed_entries if e.level > 0]
                    ) or (len(row_regions) if effective_body_level > 0 else 0)
                if row_mind is not None:
                    summary_payload["mind"] = row_mind
                if row_weight is not None:
                    summary_payload["weight_kg"] = row_weight
                if row_fat is not None:
                    summary_payload["body_fat_pct"] = row_fat
                if row_muscle is not None:
                    summary_payload["muscle_mass_kg"] = row_muscle

                body_history_14d.append(
                    BioFeedbackHistoryEntry(
                        ts=ts_str,
                        day=row_day,
                        kind=hist_kind,
                        summary=summary_payload,
                        entries=parsed_entries,
                        note=note_str,
                        source=source_str,
                    )
                )

            if row_day == current_day and has_body_signal:
                body_day_kind = (
                    "pain"
                    if (
                        hist_kind == "pain"
                        or (effective_body_level is not None and effective_body_level > 0)
                        or any(e.level > 0 for e in parsed_entries)
                    )
                    else "pain_free"
                )
                if latest_today_record is None or ts_dt >= latest_today_record[0]:
                    latest_today_record = (ts_dt, body_day_kind, parsed_entries)

        # Merge body-current.json if present (and newer/authoritative when body.jsonl is absent)
        body_active_regions: list[BioFeedbackBodyEntry] = []
        body_pain_free_today: bool | None = None

        if latest_today_record is not None:
            _ts_today, today_kind, today_entries = latest_today_record
            if today_kind == "pain_free" and not any(e.level > 0 for e in today_entries):
                body_pain_free_today = True
                body_active_regions = []
            else:
                body_pain_free_today = False
                body_active_regions = [e for e in today_entries if e.level > 0]
        elif isinstance(body_current, dict):
            bc_day = str(body_current.get("current_day") or "").strip()
            bc_last = body_current.get("last_body_at") or body_current.get("updated")
            if isinstance(bc_last, str) and bc_last.strip():
                bc_dt = _parse_iso_datetime(bc_last, default_tz=eff_tz)
                if bc_dt is not None and (last_body_dt is None or bc_dt > last_body_dt):
                    last_body_dt = bc_dt
                    last_body_at = bc_last.strip()
            if not bc_day or bc_day == current_day:
                raw_pf = body_current.get("pain_free_today")
                if isinstance(raw_pf, bool):
                    body_pain_free_today = raw_pf
                raw_regions = body_current.get("active_regions")
                if isinstance(raw_regions, list):
                    for item in raw_regions:
                        if not isinstance(item, dict):
                            continue
                        bp = str(item.get("body_part") or "").strip()
                        lvl = _safe_pain_level(item.get("level"))
                        if not bp or lvl is None or lvl == 0:
                            continue
                        body_active_regions.append(
                            BioFeedbackBodyEntry(
                                body_part=bp,
                                label=body_part_label(
                                    bp,
                                    fallback=str(item.get("label") or "").strip() or None,
                                ),
                                level=lvl,
                                level_label=pain_level_label(lvl),
                                updated_at=(
                                    str(item["updated_at"]).strip()
                                    if isinstance(item.get("updated_at"), str)
                                    and item["updated_at"].strip()
                                    else last_body_at
                                ),
                            )
                        )

        all_logged_days = set(day_has_pain.keys()) | set(day_has_pain_free.keys())
        pain_free_days = {d for d in day_has_pain_free if d not in day_has_pain}
        body_logged_days_14d = len(all_logged_days)
        body_pain_free_days_14d = len(pain_free_days)
        if not body_log and isinstance(body_current, dict):
            raw_logged = body_current.get("logged_days_14d")
            raw_pf_days = body_current.get("pain_free_days_14d")
            if isinstance(raw_logged, int) and not isinstance(raw_logged, bool):
                body_logged_days_14d = max(0, raw_logged)
            if isinstance(raw_pf_days, int) and not isinstance(raw_pf_days, bool):
                body_pain_free_days_14d = max(0, raw_pf_days)

        # 3. Mind 14-day history from log.jsonl (group ratings sharing exact ts + source + note)
        mind_history_groups: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        for row in mind_log:
            ts_raw = row.get("ts")
            ts_str = str(ts_raw).strip() if isinstance(ts_raw, str) and ts_raw.strip() else None
            ts_dt = _parse_iso_datetime(ts_str, default_tz=eff_tz) if ts_str else None
            if ts_dt is None or ts_str is None:
                continue
            dim = str(row.get("dim") or "").strip().upper()
            val = _safe_signed_value(row.get("value"))
            if not dim or dim in _FRESHNESS_ONLY_DIMS or val is None:
                continue
            parsed_day = _parse_date_iso(row.get("day"))
            row_day = (
                parsed_day.isoformat()
                if parsed_day is not None
                else compute_welltrack_day(ts_dt, day_start=day_start, tz=eff_tz)
            )
            if date.fromisoformat(row_day) < cutoff_date:
                continue
            note_str = str(row.get("note") or "").strip()
            source_str = str(row.get("source") or "").strip()
            gkey = (ts_str, row_day, source_str, note_str)
            group = mind_history_groups.setdefault(gkey, {})
            group[dim] = val

        mind_history_14d: list[BioFeedbackHistoryEntry] = [
            BioFeedbackHistoryEntry(
                ts=ts_str,
                day=row_day,
                kind="mind",
                summary=ratings,
                entries=[],
                note=note_str,
                source=source_str,
            )
            for (ts_str, row_day, source_str, note_str), ratings in mind_history_groups.items()
        ]

        # Backfill trend_14d mind points from log.jsonl for days not already populated by body.jsonl
        for entry in mind_history_14d:
            day_bucket = trend_by_day.setdefault(
                entry.day,
                {
                    "date": entry.day,
                    "mind": None,
                    "body": None,
                    "weight_kg": None,
                    "body_fat_pct": None,
                    "muscle_mass_kg": None,
                    "regions": [],
                    "note": "",
                },
            )
            if day_bucket["mind"] is None and entry.summary:
                vals = [
                    float(v)
                    for v in entry.summary.values()
                    if isinstance(v, (int, float)) and not isinstance(v, bool)
                ]
                if vals:
                    day_bucket["mind"] = round(sum(vals) / len(vals), 2)
            if not day_bucket["note"] and entry.note:
                day_bucket["note"] = entry.note

        trend_14d: list[BioFeedbackTrendPoint] = [
            BioFeedbackTrendPoint.model_validate(trend_by_day[d])
            for d in sorted(trend_by_day.keys())[-_HISTORY_WINDOW_DAYS:]
        ]

        combined_history = [*mind_history_14d, *body_history_14d]
        combined_history.sort(key=lambda item: item.ts, reverse=True)
        combined_history = combined_history[:_MAX_HISTORY_ENTRIES]

        generated_at: str | None = None
        for cand in (
            body_current.get("updated") if isinstance(body_current, dict) else None,
            mind_current.get("updated") if isinstance(mind_current, dict) else None,
            last_body_at,
            last_mind_at,
        ):
            if isinstance(cand, str) and cand.strip():
                generated_at = cand.strip()
                break

        return BioFeedbackUiSnapshotWithSchema(
            configured=True,
            available=True,
            day_start=day_start,
            current_day=current_day,
            generated_at=generated_at,
            last_mind_at=last_mind_at,
            last_body_at=last_body_at,
            stale_dimensions_count=stale_dimensions_count,
            mind_dimensions=mind_dimensions,
            latest_mind_note=latest_mind_note,
            body_active_regions=body_active_regions,
            body_pain_free_today=body_pain_free_today,
            body_pain_free_days_14d=body_pain_free_days_14d,
            body_logged_days_14d=body_logged_days_14d,
            history_14d=combined_history,
            trend_14d=trend_14d,
            latest_scale=latest_scale,
            errors=errors,
        )

    def schema(self) -> dict[str, Any]:
        """Return canonical BioFeedback schema SSOT (43 WellTrack body parts, pain & mind scales)."""
        return biofeedback_schema_payload()

    def log_entry(
        self,
        req: BioFeedbackLogRequest,
        *,
        now: datetime | None = None,
    ) -> tuple[dict[str, Any], BioFeedbackUiSnapshotResponse]:
        """Append one 0-LLM BioFeedback/Bodyscale record to ``body.jsonl`` and return ``(entry, snapshot)``."""
        entry = append_body_log_entry(
            self._state_dir,
            req,
            day_start=self._cfg.day_start,
            tz=self._effective_tz(),
            now=now,
        )
        self._file_cache.pop("body.jsonl", None)
        snap = self.ui_snapshot(now=now)
        return entry, snap

    def summary(self, *, now: datetime | None = None) -> BioFeedbackSummaryResponse:
        """Return strictly non-PII availability, timestamps, and stale count (Bearer-safe)."""
        snap = self._compute_snapshot(now=now)
        return BioFeedbackSummaryResponse(
            configured=snap.configured,
            available=snap.available,
            last_mind_at=snap.last_mind_at,
            last_body_at=snap.last_body_at,
            stale_dimensions_count=snap.stale_dimensions_count,
        )

    def ui_snapshot(self, *, now: datetime | None = None) -> BioFeedbackUiSnapshotResponse:
        """Return full read-only (Bio)-Feedback projection (strictly for UI-cookie ``/ui/biofeedback``)."""
        return self._compute_snapshot(now=now)


def resolve_biofeedback_tool_path(
    *,
    lifeos_dir: Path | None = None,
    lifeos_cwd: Path | None = None,
) -> Path | None:
    """Locate local ``BioFeedback.ts`` (``$LIFEOS_DIR/TOOLS/BioFeedback.ts``, fallback ``~/.claude/LIFEOS/TOOLS``)."""
    candidates: list[Path] = []
    if lifeos_dir is not None:
        base_dir = lifeos_dir.expanduser()
        candidates.extend(
            [
                base_dir / "TOOLS" / "BioFeedback.ts",
                base_dir / "LIFEOS" / "TOOLS" / "BioFeedback.ts",
            ]
        )
    else:
        env_dir = (os.environ.get("LIFEOS_DIR") or "").strip()
        if env_dir:
            base_dir = Path(os.path.expandvars(env_dir)).expanduser()
            candidates.extend(
                [
                    base_dir / "TOOLS" / "BioFeedback.ts",
                    base_dir / "LIFEOS" / "TOOLS" / "BioFeedback.ts",
                ]
            )
        candidates.append(Path.home() / ".claude" / "LIFEOS" / "TOOLS" / "BioFeedback.ts")

    cwd_base = (lifeos_cwd or default_lifeos_cwd()).expanduser()
    candidates.extend(
        [cwd_base / "TOOLS" / "BioFeedback.ts", cwd_base / "LIFEOS" / "TOOLS" / "BioFeedback.ts"]
    )

    for candidate in candidates:
        if candidate.is_file() and not candidate.is_symlink():
            return candidate
    return None


_CHECKIN_COOLDOWN_SECONDS = 5.0
_ACTIVE_CHECKIN_PROC: asyncio.subprocess.Process | None = None
_LAST_CHECKIN_SPAWN_MONO: float = 0.0
_CHECKIN_REAPER_TASKS: set[asyncio.Task[None]] = set()


def reset_biofeedback_checkin_state() -> None:
    """Reset module-level single-flight check-in tracker (for hermetic unit tests)."""
    global _ACTIVE_CHECKIN_PROC, _LAST_CHECKIN_SPAWN_MONO
    _ACTIVE_CHECKIN_PROC = None
    _LAST_CHECKIN_SPAWN_MONO = 0.0
    for task in list(_CHECKIN_REAPER_TASKS):
        if not task.done():
            task.cancel()
    _CHECKIN_REAPER_TASKS.clear()


async def _reap_checkin_process(proc: asyncio.subprocess.Process) -> None:
    global _ACTIVE_CHECKIN_PROC
    try:
        rc = await proc.wait()
        log.debug("BioFeedback check-in process exited (pid=%s, rc=%s)", proc.pid, rc)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.debug("BioFeedback check-in reaper failed (pid=%s)", proc.pid, exc_info=True)
    finally:
        if _ACTIVE_CHECKIN_PROC is proc:
            _ACTIVE_CHECKIN_PROC = None


async def spawn_biofeedback_checkin(
    *,
    source: str = "ui",
    lifeos_dir: Path | None = None,
    lifeos_cwd: Path | None = None,
    state_dir: Path | None = None,
    bun_bin: str | None = None,
    cooldown_seconds: float = _CHECKIN_COOLDOWN_SECONDS,
) -> tuple[bool, str]:
    """Trigger local ``BioFeedback.ts checkin`` asynchronously (single-flight + reaped)."""
    global _ACTIVE_CHECKIN_PROC, _LAST_CHECKIN_SPAWN_MONO

    if _ACTIVE_CHECKIN_PROC is not None and _ACTIVE_CHECKIN_PROC.returncode is None:
        return False, "Bio-Feedback check-in already in progress"

    now_mono = time.monotonic()
    if (
        cooldown_seconds > 0.0
        and _LAST_CHECKIN_SPAWN_MONO > 0.0
        and (now_mono - _LAST_CHECKIN_SPAWN_MONO) < cooldown_seconds
    ):
        return False, "Bio-Feedback check-in already triggered recently; please wait a moment"

    tool_path = resolve_biofeedback_tool_path(lifeos_dir=lifeos_dir, lifeos_cwd=lifeos_cwd)
    if tool_path is None:
        return False, "BioFeedback.ts not found under LIFEOS_DIR or LIFEOS_CWD"

    bun_exe = bun_bin or shutil.which("bun")
    if not bun_exe:
        return False, "bun executable not found on PATH"

    cmd = [bun_exe, str(tool_path), "checkin", "--source", source]
    cwd_path = (lifeos_cwd or default_lifeos_cwd()).expanduser()
    cwd_str = str(cwd_path) if cwd_path.is_dir() else None
    from mypai.gateway.role_auth import sanitize_child_gateway_env

    child_env = sanitize_child_gateway_env(os.environ, role="limited")
    if state_dir is not None:
        child_env["LIFEOS_STATE_DIR"] = str(state_dir)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd_str,
            env=child_env,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
        _ACTIVE_CHECKIN_PROC = proc
        _LAST_CHECKIN_SPAWN_MONO = now_mono
        reaper = asyncio.create_task(
            _reap_checkin_process(proc),
            name=f"biofeedback-checkin-reap-{proc.pid}",
        )
        _CHECKIN_REAPER_TASKS.add(reaper)
        reaper.add_done_callback(_CHECKIN_REAPER_TASKS.discard)
        log.info(
            "Spawned async BioFeedback check-in (pid=%s, source=%s)",
            proc.pid,
            source,
        )
        return True, f"Check-in triggered (pid={proc.pid})"
    except OSError as exc:
        log.warning("Failed to spawn BioFeedback.ts checkin: %s", exc)
        return False, f"Failed to start BioFeedback check-in: {exc}"


def build_biofeedback_checkin_surface() -> dict[str, Any]:
    """Build a canonical A2UI ``a2ui/0.8`` form surface for on-demand ``(Bio)-Feedback`` check-ins."""
    mood_options = [
        {"value": "-3", "label": "-3 (Very Low)"},
        {"value": "-2", "label": "-2 (Low)"},
        {"value": "-1", "label": "-1 (Slightly Low)"},
        {"value": "+1", "label": "+1 (Slightly High)"},
        {"value": "+2", "label": "+2 (High)"},
        {"value": "+3", "label": "+3 (Very High)"},
    ]
    pain_options = [
        {"value": str(lvl), "label": f"{lvl} — {lbl}"}
        for lvl, lbl in sorted(PAIN_LEVEL_LABELS.items())
    ]
    components: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": "Quick Mind & Body check-in (zero-excluded -3..+3 mood scale; 0..5 WellTrack pain).",
        },
    ]
    for code, (label, _staleness_h) in MIND_DIMENSION_SPECS.items():
        components.append(
            {
                "type": "choice_group",
                "id": f"mind_{code.lower()}",
                "label": f"{label} ({code})",
                "options": mood_options,
                "allow_multiple": False,
                "required": False,
            }
        )
    components.append(
        {
            "type": "choice_group",
            "id": "body_pain_level",
            "label": "Body / Pain Level",
            "options": pain_options,
            "allow_multiple": False,
            "required": False,
        }
    )
    components.append(
        {
            "type": "text_input",
            "id": "note",
            "label": "Optional Note",
            "placeholder": "Any context, trigger, or body region...",
            "multiline": True,
            "required": False,
        }
    )
    return {
        "version": "a2ui/0.8",
        "surface_id": "biofeedback-checkin",
        "title": "(Bio)-Feedback Check-In",
        "components": components,
        "actions": [
            {"id": "submit", "label": "Save Check-In", "style": "primary"},
            {"id": "cancel", "label": "Skip", "style": "secondary"},
        ],
    }


__all__ = [
    "MIND_DIMENSION_SPECS",
    "PAIN_LEVEL_LABELS",
    "REGION_SHORT_ALIASES",
    "SIGNAL_BIO_BODY_POLL_OPTIONS",
    "SIGNAL_BIO_BODY_POLL_QUESTION",
    "SIGNAL_BIO_BODY_POLL_VALUES",
    "SIGNAL_BIO_MIND_POLL_OPTIONS",
    "SIGNAL_BIO_MIND_POLL_QUESTION",
    "SIGNAL_BIO_MIND_POLL_VALUES",
    "WELLTRACK_BODY_PARTS",
    "BioFeedbackSnapshotReader",
    "BioFeedbackSummaryWithSchema",
    "BioFeedbackUiSnapshotWithSchema",
    "append_body_log_entry",
    "biofeedback_schema_payload",
    "body_part_label",
    "build_biofeedback_checkin_surface",
    "build_biofeedback_request_from_intent",
    "build_body_parts_catalog",
    "compute_welltrack_day",
    "format_bio_log_confirmation",
    "format_pain_level",
    "pain_level_label",
    "parse_bio_shorthand",
    "parse_bodyscale_transcript",
    "parse_bodyscale_with_tiny_fallback",
    "reset_biofeedback_checkin_state",
    "resolve_biofeedback_tool_path",
    "resolve_region_body_part",
    "spawn_biofeedback_checkin",
]
