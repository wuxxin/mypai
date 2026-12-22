"""RFC 9562 prefixed UUIDv7 entity IDs and trailing-hex short-handle resolution."""

from __future__ import annotations

import os
import re
import time
import uuid
from collections.abc import Sequence
from typing import Literal

EntityPrefix = Literal["IN", "AK", "AP", "AT", "CL", "WK", "EP", "PL", "TN", "MR"]

PREFIX_INFORM: EntityPrefix = "IN"
PREFIX_ASK: EntityPrefix = "AK"
PREFIX_APPROVAL: EntityPrefix = "AP"
PREFIX_ATTACHMENT: EntityPrefix = "AT"
PREFIX_CALL: EntityPrefix = "CL"
PREFIX_WORK_CARD: EntityPrefix = "WK"
PREFIX_EVIDENCE_PACK: EntityPrefix = "EP"
PREFIX_PLAN: EntityPrefix = "PL"
PREFIX_TURN: EntityPrefix = "TN"
PREFIX_MOOD_REVIEW: EntityPrefix = "MR"

VALID_PREFIXES: frozenset[str] = frozenset(
    {
        PREFIX_INFORM,
        PREFIX_ASK,
        PREFIX_APPROVAL,
        PREFIX_ATTACHMENT,
        PREFIX_CALL,
        PREFIX_WORK_CARD,
        PREFIX_EVIDENCE_PACK,
        PREFIX_PLAN,
        PREFIX_TURN,
        PREFIX_MOOD_REVIEW,
    }
)

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
_PREFIXED_ID_RE = re.compile(
    r"^(IN|AK|AP|AT|CL|WK|EP|PL|TN|MR)-([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$",
    re.IGNORECASE,
)


def generate_uuidv7() -> str:
    """Return a canonical lowercase RFC 9562 UUIDv7 string.

    Uses ``uuid.uuid7()`` on Python 3.14+ with a stdlib-only 3.10+ fallback.
    """
    native_uuid7 = getattr(uuid, "uuid7", None)
    if callable(native_uuid7):
        return str(native_uuid7())

    ts_ms = time.time_ns() // 1_000_000
    rand_bytes = os.urandom(10)
    rand_a = int.from_bytes(rand_bytes[:2], "big") & 0x0FFF
    rand_b = int.from_bytes(rand_bytes[2:], "big") & ((1 << 62) - 1)
    value = ((ts_ms & ((1 << 48) - 1)) << 80) | (0x7 << 76) | (rand_a << 64) | (0b10 << 62) | rand_b
    return str(uuid.UUID(int=value))


def new_entity_id(prefix: EntityPrefix) -> str:
    """Generate a new prefixed UUIDv7 entity identifier (e.g. ``IN-<uuidv7>``)."""
    if prefix not in VALID_PREFIXES:
        raise ValueError(f"Unsupported entity ID prefix: {prefix!r}")
    return f"{prefix}-{generate_uuidv7()}"


def new_inform_id() -> str:
    return new_entity_id(PREFIX_INFORM)


def new_ask_id() -> str:
    return new_entity_id(PREFIX_ASK)


def new_approval_id() -> str:
    return new_entity_id(PREFIX_APPROVAL)


def new_attachment_id() -> str:
    return new_entity_id(PREFIX_ATTACHMENT)


def new_call_id() -> str:
    return new_entity_id(PREFIX_CALL)


def new_work_card_id() -> str:
    return new_entity_id(PREFIX_WORK_CARD)


def new_evidence_pack_id() -> str:
    return new_entity_id(PREFIX_EVIDENCE_PACK)


def new_plan_id() -> str:
    return new_entity_id(PREFIX_PLAN)


def new_turn_id() -> str:
    return new_entity_id(PREFIX_TURN)


def new_mood_review_id() -> str:
    return new_entity_id(PREFIX_MOOD_REVIEW)


def split_entity_id(entity_id: str) -> tuple[str | None, str]:
    """Split ``PREFIX-body`` into ``(PREFIX, body)`` if prefixed with a known entity prefix."""
    cleaned = entity_id.strip()
    if "-" in cleaned:
        head, body = cleaned.split("-", 1)
        upper_head = head.upper()
        if upper_head in VALID_PREFIXES:
            return upper_head, body
    return None, cleaned


def is_valid_entity_id(value: str, *, prefix: EntityPrefix | None = None) -> bool:
    """Return True if *value* is a valid prefixed UUID entity ID."""
    match = _PREFIXED_ID_RE.match(value.strip())
    if not match:
        return False
    if prefix is not None and match.group(1).upper() != prefix:
        return False
    return True


def short_suffix(entity_id: str, *, chars: int = 4) -> str:
    """Return the trailing *chars* random hex characters of a UUIDv7 entity ID.

    For legacy non-UUID IDs (e.g. ``AP-75``), returns the unprefixed body unchanged.
    """
    if chars < 1:
        raise ValueError("chars must be >= 1")
    _prefix, body = split_entity_id(entity_id)
    if _UUID_RE.match(body):
        hex_body = body.replace("-", "").lower()
        return hex_body[-chars:]
    return body.lower()


def short_handle(entity_id: str, *, chars: int = 4) -> str:
    """Format a compact display badge such as ``IN-affe`` or ``AP-3b7e``."""
    prefix, _body = split_entity_id(entity_id)
    tail = short_suffix(entity_id, chars=chars)
    return f"{prefix}-{tail}" if prefix else tail


def resolve_handle(
    handle: str,
    candidates: Sequence[str],
    *,
    prefix: EntityPrefix | None = None,
) -> tuple[str | None, list[str]]:
    """Resolve a full ID, prefixed short handle (``AP-affe``), or bare suffix (``affe``).

    Returns ``(resolved_id, matches)``:
    - ``(id, [id])`` when uniquely matched.
    - ``(None, [])`` when nothing matches.
    - ``(None, [id1, id2, ...])`` when ambiguous (caller fails closed and asks for 6 chars).
    """
    raw = handle.strip()
    if not raw:
        return None, []

    handle_prefix, handle_body = split_entity_id(raw)
    if prefix is not None and handle_prefix is not None and handle_prefix != prefix:
        return None, []
    required_prefix = handle_prefix or prefix

    filtered: list[str] = []
    for cid in candidates:
        c_prefix, _ = split_entity_id(cid)
        if required_prefix is not None and c_prefix != required_prefix:
            continue
        filtered.append(cid)

    # 1. Exact case-insensitive full ID match
    raw_lower = raw.lower()
    for cid in filtered:
        if cid.lower() == raw_lower:
            return cid, [cid]

    # 2. Exact body match or trailing-hex suffix match
    body_hex = handle_body.replace("-", "").lower()
    if not body_hex:
        return None, []

    matches: list[str] = []
    for cid in filtered:
        _, c_body = split_entity_id(cid)
        c_body_lower = c_body.lower()
        if _UUID_RE.match(c_body):
            c_hex = c_body_lower.replace("-", "")
            if c_hex.endswith(body_hex):
                matches.append(cid)
        elif c_body_lower == handle_body.lower():
            matches.append(cid)

    if len(matches) == 1:
        return matches[0], matches
    return None, matches


def format_ambiguous_handle_error(handle: str, matches: Sequence[str]) -> str:
    """Format a fail-closed disambiguation error asking the user for 6 trailing hex chars."""
    suggestions = ", ".join(short_handle(m, chars=6) for m in matches[:5])
    suffix = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
    return (
        f"Handle {handle!r} matches {len(matches)} open items; "
        f"retry with 6 trailing hex chars (e.g. {suggestions}{suffix})."
    )
