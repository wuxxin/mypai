"""Pure signal-cli 0.14.11 JSON-RPC (:20888/api/v1/rpc) + SSE (:20888/api/v1/events) adapter."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import random
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from httpx_sse import aconnect_sse

from mypai.defaults import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_OUTBOUND_CHUNK_CHARS,
    DEFAULT_RETRY_BACKOFFS,
)
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase

log = logging.getLogger(__name__)

_SAFE_URI_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_FENCE_OPEN_RE = re.compile(r"```[^\n]*\n")
_VALID_SIGNAL_STYLES = frozenset({"BOLD", "ITALIC", "SPOILER", "STRIKETHROUGH", "MONOSPACE"})

# Matches signal-cli 0.14.11 SendPollCreateCommand limits (measured in UTF-16 code units, #2174).
SIGNAL_POLL_MAX_QUESTION_UTF16 = 200
SIGNAL_POLL_MAX_OPTION_UTF16 = 100
SIGNAL_POLL_MIN_OPTIONS = 2
SIGNAL_POLL_MAX_OPTIONS = 10

# Signal edit-in-place limit (Seam 6: edit directly onto ⏳ bubble up to 3500 chars; chunk beyond).
SIGNAL_EDIT_MAX_CHARS = 3500


def _utf16_len(text: str) -> int:
    """Return exact UTF-16 code-unit length (handling multi-byte UTF-8 and surrogate pairs)."""
    return len(text.encode("utf-16-le")) // 2


def _truncate_utf16(text: str, max_utf16: int) -> str:
    """Truncate *text* cleanly to at most *max_utf16* UTF-16 code units without splitting surrogates."""
    if max_utf16 <= 0:
        return ""
    if _utf16_len(text) <= max_utf16:
        return text
    if max_utf16 == 1:
        return "…"
    budget = max_utf16 - 1  # reserve 1 UTF-16 code unit for "…" (U+2026)
    kept: list[str] = []
    used = 0
    for ch in text:
        ch_u16 = _utf16_len(ch)
        if used + ch_u16 > budget:
            break
        kept.append(ch)
        used += ch_u16
    return "".join(kept).rstrip() + "…"


def validate_signal_text_styles(text: str, styles: list[str]) -> list[str]:
    """Filter *styles* to those strictly within *text*'s UTF-16 code-unit bounds (signal-cli #2167)."""
    if not styles:
        return []
    text_u16_len = _utf16_len(text)
    valid: list[str] = []
    for entry in styles:
        parts = entry.split(":", 2)
        if len(parts) != 3:
            log.warning("Dropping malformed Signal textStyle %r", entry)
            continue
        start_s, length_s, style_name = parts
        try:
            start = int(start_s)
            length = int(length_s)
        except ValueError:
            log.warning("Dropping non-integer Signal textStyle %r", entry)
            continue
        if (
            style_name not in _VALID_SIGNAL_STYLES
            or start < 0
            or length <= 0
            or start + length > text_u16_len
        ):
            log.warning(
                "Dropping out-of-bounds Signal textStyle %r (message UTF-16 len=%d)",
                entry,
                text_u16_len,
            )
            continue
        valid.append(entry)
    return valid


def prepare_signal_poll(question: str, options: list[str]) -> tuple[str, list[str]]:
    """Sanitize and enforce signal-cli 0.14.11 poll limits (#2174) in UTF-16 code units."""
    clean_q = sanitize_signal_text(question).strip()
    if not clean_q:
        raise ValueError("Signal poll question must not be empty")
    if _utf16_len(clean_q) > SIGNAL_POLL_MAX_QUESTION_UTF16:
        log.warning(
            "Truncating Signal poll question from %d to %d UTF-16 code units",
            _utf16_len(clean_q),
            SIGNAL_POLL_MAX_QUESTION_UTF16,
        )
        clean_q = _truncate_utf16(clean_q, SIGNAL_POLL_MAX_QUESTION_UTF16)

    clean_opts: list[str] = []
    for raw_opt in options:
        opt = sanitize_signal_text(str(raw_opt)).strip()
        if not opt:
            continue
        if _utf16_len(opt) > SIGNAL_POLL_MAX_OPTION_UTF16:
            log.warning(
                "Truncating Signal poll option from %d to %d UTF-16 code units",
                _utf16_len(opt),
                SIGNAL_POLL_MAX_OPTION_UTF16,
            )
            opt = _truncate_utf16(opt, SIGNAL_POLL_MAX_OPTION_UTF16)
        clean_opts.append(opt)

    if len(clean_opts) > SIGNAL_POLL_MAX_OPTIONS:
        log.warning(
            "Capping Signal poll options from %d to %d",
            len(clean_opts),
            SIGNAL_POLL_MAX_OPTIONS,
        )
        clean_opts = clean_opts[:SIGNAL_POLL_MAX_OPTIONS]

    if len(clean_opts) < SIGNAL_POLL_MIN_OPTIONS:
        raise ValueError(
            f"Signal poll requires at least {SIGNAL_POLL_MIN_OPTIONS} non-empty options"
        )
    return clean_q, clean_opts


def _safe_data_uri_filename(name: str) -> str:
    """Sanitize a filename for RFC 2397 data:<mime>;filename=<safe_name>;base64,<b64>."""
    cleaned = _SAFE_URI_FILENAME_RE.sub("_", Path(name).name).strip("._")
    return cleaned or "attachment"


def _encode_data_uri(path_or_uri: str, *, max_bytes: int) -> str | None:
    """Encode a local file as an RFC 2397 data URI (or pass through an existing data: URI)."""
    raw = path_or_uri.strip()
    if not raw:
        return None
    if raw.startswith("data:"):
        return raw
    p = Path(raw).expanduser()
    if not p.is_file():
        return None
    size = p.stat().st_size
    if size > max_bytes:
        log.warning(
            "Skipping oversized outbound attachment %s (%d > %d bytes)",
            p.name,
            size,
            max_bytes,
        )
        return None
    mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
    safe_name = _safe_data_uri_filename(p.name)
    b64 = base64.b64encode(p.read_bytes()).decode("ascii")
    return f"data:{mime};filename={safe_name};base64,{b64}"


def sanitize_signal_text(text: str) -> str:
    """Replace leading U+25C6 Black Diamond (LifeOS prefix, tofu on some Signal fonts) with 💎."""
    stripped = text.lstrip()
    if stripped.startswith("◆"):
        prefix_ws = text[: len(text) - len(stripped)]
        return prefix_ws + "💎" + stripped[1:]
    return text


def _find_closing_delim(
    text: str,
    start: int,
    delim: str,
    *,
    allow_double_newline: bool = False,
    require_non_ws_before: bool = False,
    require_word_boundary_after: bool = False,
) -> int:
    """Find the matching closing delimiter index, skipping inline code spans."""
    n = len(text)
    dlen = len(delim)
    i = start
    while i <= n - dlen:
        # Respect inline code spans inside styled regions (e.g. *use `/approve 1234`*)
        if delim != "`" and text[i] == "`":
            close_bt = text.find("`", i + 1)
            if close_bt != -1 and "\n" not in text[i + 1 : close_bt]:
                i = close_bt + 1
                continue
        if not allow_double_newline and text.startswith("\n\n", i):
            return -1
        if text.startswith(delim, i):
            if require_non_ws_before and i > start and text[i - 1].isspace():
                i += 1
                continue
            # For single '*' don't match inside '**' unless it's the end of '***'
            if delim == "*" and i + 1 < n and text[i + 1] == "*":
                # Skip double-star bold marker inside italic span
                i += 2
                continue
            if require_word_boundary_after:
                after_idx = i + dlen
                if after_idx < n and (text[after_idx].isalnum() or text[after_idx] == "_"):
                    i += 1
                    continue
            if i > start:
                return i
        i += 1
    return -1


def parse_markdown_to_signal_styles(text: str) -> tuple[str, list[str]]:
    """Convert Markdown formatting into plain text + Signal UTF-16 ``start:length:STYLE`` ranges.

    Supports ``BOLD`` (``**...**``), ``ITALIC`` (``*...*`` and word-bounded ``_..._``),
    ``STRIKETHROUGH`` (``~~...~~``), ``MONOSPACE`` (inline `` `...` `` and fenced ```` ``` ````),
    and ``SPOILER`` (``||...||``), including nested spans and exact UTF-16 code-unit offsets
    for multi-byte UTF-8 characters and surrogate-pair emojis.
    """
    if not text:
        return "", []

    out_parts: list[str] = []
    styles: list[str] = []
    utf16_pos = 0

    def _emit_literal(chunk: str) -> None:
        nonlocal utf16_pos
        if not chunk:
            return
        out_parts.append(chunk)
        utf16_pos += _utf16_len(chunk)

    def _parse_segment(seg: str) -> None:
        nonlocal utf16_pos
        n = len(seg)
        i = 0
        while i < n:
            # 1. Fenced code block: ```[lang]\n...\n```
            if seg.startswith("```", i):
                m_open = _FENCE_OPEN_RE.match(seg, i)
                if m_open is not None:
                    code_start = m_open.end()
                    close_idx = seg.find("```", code_start)
                    if close_idx != -1:
                        code_body = seg[code_start:close_idx]
                        if code_body.endswith("\n"):
                            code_body = code_body[:-1]
                        range_start = utf16_pos
                        _emit_literal(code_body)
                        range_len = utf16_pos - range_start
                        if range_len > 0:
                            styles.append(f"{range_start}:{range_len}:MONOSPACE")
                        i = close_idx + 3
                        continue

            # 2. Inline code: `code`
            if seg[i] == "`":
                close_idx = seg.find("`", i + 1)
                if close_idx != -1 and close_idx > i + 1 and "\n" not in seg[i + 1 : close_idx]:
                    code_body = seg[i + 1 : close_idx]
                    range_start = utf16_pos
                    _emit_literal(code_body)
                    range_len = utf16_pos - range_start
                    if range_len > 0:
                        styles.append(f"{range_start}:{range_len}:MONOSPACE")
                    i = close_idx + 1
                    continue

            # 3. Spoiler: ||secret||
            if seg.startswith("||", i):
                close_idx = _find_closing_delim(seg, i + 2, "||", allow_double_newline=True)
                if close_idx != -1:
                    inner = seg[i + 2 : close_idx]
                    range_start = utf16_pos
                    _parse_segment(inner)
                    range_len = utf16_pos - range_start
                    if range_len > 0:
                        styles.append(f"{range_start}:{range_len}:SPOILER")
                    i = close_idx + 2
                    continue

            # 4. Strikethrough: ~~strike~~
            if seg.startswith("~~", i) and i + 2 < n and not seg[i + 2].isspace():
                close_idx = _find_closing_delim(
                    seg, i + 2, "~~", allow_double_newline=False, require_non_ws_before=True
                )
                if close_idx != -1:
                    inner = seg[i + 2 : close_idx]
                    range_start = utf16_pos
                    _parse_segment(inner)
                    range_len = utf16_pos - range_start
                    if range_len > 0:
                        styles.append(f"{range_start}:{range_len}:STRIKETHROUGH")
                    i = close_idx + 2
                    continue

            # 5. Bold + Italic: ***both***
            if seg.startswith("***", i) and i + 3 < n and not seg[i + 3].isspace():
                close_idx = _find_closing_delim(
                    seg, i + 3, "***", allow_double_newline=False, require_non_ws_before=True
                )
                if close_idx != -1:
                    inner = seg[i + 3 : close_idx]
                    range_start = utf16_pos
                    _parse_segment(inner)
                    range_len = utf16_pos - range_start
                    if range_len > 0:
                        styles.append(f"{range_start}:{range_len}:BOLD")
                        styles.append(f"{range_start}:{range_len}:ITALIC")
                    i = close_idx + 3
                    continue

            # 6. Bold: **bold**
            if seg.startswith("**", i) and i + 2 < n and not seg[i + 2].isspace():
                close_idx = _find_closing_delim(
                    seg, i + 2, "**", allow_double_newline=False, require_non_ws_before=True
                )
                if close_idx != -1:
                    inner = seg[i + 2 : close_idx]
                    range_start = utf16_pos
                    _parse_segment(inner)
                    range_len = utf16_pos - range_start
                    if range_len > 0:
                        styles.append(f"{range_start}:{range_len}:BOLD")
                    i = close_idx + 2
                    continue

            # 7. Italic with '*': *italic* (never matches bullet '* ' or '**')
            if (
                seg[i] == "*"
                and not seg.startswith("**", i)
                and i + 1 < n
                and not seg[i + 1].isspace()
            ):
                close_idx = _find_closing_delim(
                    seg, i + 1, "*", allow_double_newline=False, require_non_ws_before=True
                )
                if close_idx != -1:
                    inner = seg[i + 1 : close_idx]
                    range_start = utf16_pos
                    _parse_segment(inner)
                    range_len = utf16_pos - range_start
                    if range_len > 0:
                        styles.append(f"{range_start}:{range_len}:ITALIC")
                    i = close_idx + 1
                    continue

            # 8. Italic with '_': _italic_ (word-bounded so snake_case is preserved)
            if (
                seg[i] == "_"
                and (i == 0 or not (seg[i - 1].isalnum() or seg[i - 1] == "_"))
                and i + 1 < n
                and not seg[i + 1].isspace()
                and seg[i + 1] != "_"
            ):
                close_idx = _find_closing_delim(
                    seg,
                    i + 1,
                    "_",
                    allow_double_newline=False,
                    require_non_ws_before=True,
                    require_word_boundary_after=True,
                )
                if close_idx != -1:
                    inner = seg[i + 1 : close_idx]
                    range_start = utf16_pos
                    _parse_segment(inner)
                    range_len = utf16_pos - range_start
                    if range_len > 0:
                        styles.append(f"{range_start}:{range_len}:ITALIC")
                    i = close_idx + 1
                    continue

            _emit_literal(seg[i])
            i += 1

    _parse_segment(text)
    return "".join(out_parts), styles


def chunk_message(text: str, max_chars: int = DEFAULT_OUTBOUND_CHUNK_CHARS) -> list[str]:
    """Split text > max_chars on paragraph or code-fence boundaries with [i/n] prefix."""
    if len(text) <= max_chars:
        return [text]

    # Reserve room for prefix like "[10/10]\n"
    reserve = 12
    limit = max(100, max_chars - reserve)
    raw_chunks: list[str] = []
    remaining = text

    while remaining:
        if len(remaining) <= limit:
            raw_chunks.append(remaining)
            break

        window = remaining[:limit]
        split_idx = -1

        # Prefer paragraph boundary, then newline, then space
        para = window.rfind("\n\n")
        if para > limit // 3:
            split_idx = para + 2
        else:
            nl = window.rfind("\n")
            if nl > limit // 3:
                split_idx = nl + 1
            else:
                sp = window.rfind(" ")
                if sp > limit // 2:
                    split_idx = sp + 1
                else:
                    split_idx = limit

        piece = remaining[:split_idx].rstrip()
        remaining = remaining[split_idx:].lstrip("\n")

        # Track markdown code fences within this piece (previous chunks are already closed)
        in_fence = False
        fence_lang = ""
        for line in piece.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                if not in_fence:
                    in_fence = True
                    fence_lang = stripped[3:].strip()
                else:
                    in_fence = False
                    fence_lang = ""

        if in_fence and remaining:
            piece = piece + "\n```"
            remaining = f"```{fence_lang}\n" + remaining

        raw_chunks.append(piece)

    total = len(raw_chunks)
    if total == 1:
        return raw_chunks
    return [f"[{idx}/{total}]\n{chunk}" for idx, chunk in enumerate(raw_chunks, start=1)]


def parse_signal_envelope(
    payload: dict[str, Any],
    *,
    owner_uuid: str,
    own_sent_timestamps: set[int] | None = None,
) -> InboundEvent | None:
    """Parse a signal-cli SSE envelope into an InboundEvent, enforcing allowlist & filters."""
    envelope = payload.get("envelope") if isinstance(payload.get("envelope"), dict) else payload
    if not isinstance(envelope, dict):
        return None

    # Drop typing and story envelopes immediately
    if envelope.get("typingMessage") or envelope.get("storyMessage"):
        return None

    source_uuid = str(envelope.get("sourceUuid") or envelope.get("source") or "").strip()
    if not owner_uuid or source_uuid.lower() != owner_uuid.lower():
        return None

    raw_unidentified = envelope.get("isUnidentifiedSender")
    is_unidentified_sender = bool(raw_unidentified) if raw_unidentified is not None else None

    # Inbound read receipts (receiptMessage with isRead=True or type=READ -> read_receipt event)
    receipt = envelope.get("receiptMessage")
    if isinstance(receipt, dict):
        if receipt.get("isRead") or str(receipt.get("type") or "").upper() == "READ":
            raw_ts_list = receipt.get("timestamps") or []
            read_timestamps = [
                int(t)
                for t in raw_ts_list
                if isinstance(t, int) or (isinstance(t, str) and t.isdigit())
            ]
            if read_timestamps:
                ev_ts = int(receipt.get("when") or envelope.get("timestamp") or read_timestamps[0])
                return InboundEvent(
                    channel="signal",
                    sender_id=source_uuid,
                    envelope_ts=ev_ts,
                    event_kind="read_receipt",
                    read_timestamps=read_timestamps,
                    is_unidentified_sender=is_unidentified_sender,
                )
        return None

    edit_target_ts: int | None = None
    data_msg = envelope.get("dataMessage")

    # Inbound editMessage envelope (direct or inside syncMessage.sentMessage addressed to self)
    raw_edit = envelope.get("editMessage")
    if not isinstance(data_msg, dict) and isinstance(raw_edit, dict):
        inner = raw_edit.get("dataMessage")
        raw_target = raw_edit.get("targetSentTimestamp")
        if isinstance(inner, dict) and raw_target is not None:
            data_msg = inner
            edit_target_ts = int(raw_target)

    if not isinstance(data_msg, dict):
        sync = envelope.get("syncMessage")
        if isinstance(sync, dict):
            # Multi-device sync read receipts (syncMessage.readMessages)
            read_msgs = sync.get("readMessages")
            if isinstance(read_msgs, list) and read_msgs:
                sync_read_ts: list[int] = []
                for entry in read_msgs:
                    if not isinstance(entry, dict):
                        continue
                    raw_t = entry.get("timestamp")
                    if isinstance(raw_t, int) or (isinstance(raw_t, str) and raw_t.isdigit()):
                        sync_read_ts.append(int(raw_t))
                if sync_read_ts:
                    ev_ts = int(envelope.get("timestamp") or sync_read_ts[0])
                    return InboundEvent(
                        channel="signal",
                        sender_id=source_uuid,
                        envelope_ts=ev_ts,
                        event_kind="read_receipt",
                        read_timestamps=sync_read_ts,
                        is_unidentified_sender=is_unidentified_sender,
                    )

            # Allow syncMessage.sentMessage only if explicitly addressed to self (Note to Self)
            if isinstance(sync.get("sentMessage"), dict):
                sent = sync["sentMessage"]
                ts = int(sent.get("timestamp") or envelope.get("timestamp") or 0)
                if own_sent_timestamps and ts in own_sent_timestamps:
                    return None
                dest_uuid = str(sent.get("destinationUuid") or "").strip()
                if dest_uuid.lower() != owner_uuid.lower():
                    return None
                sent_edit = sent.get("editMessage")
                if isinstance(sent_edit, dict) and isinstance(sent_edit.get("dataMessage"), dict):
                    raw_target = sent_edit.get("targetSentTimestamp")
                    if raw_target is not None:
                        edit_target_ts = int(raw_target)
                        data_msg = sent_edit["dataMessage"]
                if not isinstance(data_msg, dict):
                    data_msg = sent
            else:
                return None
        else:
            return None

    # Drop all group messages
    if data_msg.get("groupInfo") or data_msg.get("groupV2"):
        return None

    envelope_ts = int(data_msg.get("timestamp") or envelope.get("timestamp") or 0)
    if envelope_ts <= 0:
        return None

    if own_sent_timestamps and envelope_ts in own_sent_timestamps:
        return None

    # Remote delete event (dataMessage.remoteDelete)
    remote_del = data_msg.get("remoteDelete")
    if isinstance(remote_del, dict):
        raw_del_ts = remote_del.get("timestamp") or remote_del.get("targetSentTimestamp")
        if raw_del_ts is not None and (
            isinstance(raw_del_ts, int) or (isinstance(raw_del_ts, str) and raw_del_ts.isdigit())
        ):
            return InboundEvent(
                channel="signal",
                sender_id=source_uuid,
                envelope_ts=envelope_ts,
                event_kind="remote_delete",
                delete_target_ts=int(raw_del_ts),
                is_unidentified_sender=is_unidentified_sender,
            )
        return None

    # Reaction event
    reaction = data_msg.get("reaction")
    if isinstance(reaction, dict) and reaction.get("emoji"):
        target_ts = reaction.get("targetSentTimestamp")
        return InboundEvent(
            channel="signal",
            sender_id=source_uuid,
            envelope_ts=envelope_ts,
            event_kind="reaction",
            reaction_emoji=str(reaction["emoji"]),
            reaction_target_ts=int(target_ts) if target_ts is not None else None,
            reaction_is_remove=bool(reaction.get("isRemove", False)),
            is_unidentified_sender=is_unidentified_sender,
        )

    # Native Signal poll vote event
    poll_vote = data_msg.get("pollVote")
    if isinstance(poll_vote, dict):
        target_ts = poll_vote.get("targetSentTimestamp") or poll_vote.get("pollTimestamp")
        raw_indexes = poll_vote.get("optionIndexes") or poll_vote.get("options") or []
        option_indexes = [int(i) for i in raw_indexes if isinstance(i, int) or str(i).isdigit()]
        if target_ts is not None:
            return InboundEvent(
                channel="signal",
                sender_id=source_uuid,
                envelope_ts=envelope_ts,
                event_kind="poll_vote",
                poll_target_ts=int(target_ts),
                poll_option_indexes=option_indexes,
                is_unidentified_sender=is_unidentified_sender,
            )

    text = str(data_msg.get("message") or "").strip()
    quote = data_msg.get("quote") if isinstance(data_msg.get("quote"), dict) else None
    quote_target_ts = int(quote["id"]) if quote and quote.get("id") is not None else None
    quote_text = str(quote.get("text") or "") if quote else None

    attachments: list[InboundAttachment] = []
    for raw_att in data_msg.get("attachments") or []:
        if not isinstance(raw_att, dict):
            continue
        att_id = str(raw_att.get("id") or "")
        if not att_id:
            continue
        attachments.append(
            InboundAttachment(
                attachment_id=att_id,
                content_type=str(raw_att.get("contentType") or "application/octet-stream"),
                filename=str(raw_att["filename"]) if raw_att.get("filename") else None,
                size_bytes=int(raw_att["size"]) if raw_att.get("size") is not None else None,
            )
        )

    previews: list[dict[str, Any]] = []
    for raw_prev in data_msg.get("previews") or []:
        if not isinstance(raw_prev, dict):
            continue
        prev_entry: dict[str, Any] = {}
        if raw_prev.get("url"):
            prev_entry["url"] = str(raw_prev["url"])
        if raw_prev.get("title"):
            prev_entry["title"] = str(raw_prev["title"])
        if raw_prev.get("description"):
            prev_entry["description"] = str(raw_prev["description"])
        if isinstance(raw_prev.get("image"), dict):
            prev_entry["image"] = dict(raw_prev["image"])
        if prev_entry:
            previews.append(prev_entry)

    mentions: list[dict[str, Any]] = []
    for raw_m in data_msg.get("mentions") or []:
        if not isinstance(raw_m, dict):
            continue
        mention_entry: dict[str, Any] = {}
        for key in ("name", "number", "uuid"):
            if raw_m.get(key) is not None:
                mention_entry[key] = str(raw_m[key])
        for key in ("start", "length"):
            if raw_m.get(key) is not None:
                mention_entry[key] = int(raw_m[key])
        if mention_entry:
            mentions.append(mention_entry)

    if not text and not attachments:
        return None

    if edit_target_ts is not None:
        event_kind = "edit_message"
    else:
        event_kind = "attachment" if (attachments and not text) else "message"
    return InboundEvent(
        channel="signal",
        sender_id=source_uuid,
        envelope_ts=envelope_ts,
        event_kind=event_kind,
        text=text,
        quote_target_ts=quote_target_ts,
        quote_text=quote_text,
        edit_target_ts=edit_target_ts,
        attachments=attachments,
        previews=previews,
        mentions=mentions,
        is_unidentified_sender=is_unidentified_sender,
    )


@dataclass(slots=True)
class _OutboundItem:
    text: str
    attachments: list[str]
    quote_ts: int | None
    quote_author: str | None
    quote_message: str | None
    idempotency_key: str | None
    text_mode: str
    edit_timestamp: int | None
    link_preview: dict[str, Any] | None
    voice_note: bool
    view_once: bool
    no_urgent: bool
    attachment_dimensions: list[str] | None
    future: asyncio.Future[OutboundResult]


class SignalChannel:
    """Signal adapter: pure signal-cli 0.14.11 SSE (:20888/api/v1/events) + JSON-RPC (:20888/api/v1/rpc)."""

    name = "signal"

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        on_event: Callable[[InboundEvent], Awaitable[None]],
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._on_event = on_event
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
        self._queue: asyncio.Queue[_OutboundItem] = asyncio.Queue()
        self._own_sent_timestamps: set[int] = set()
        self._stop_event = asyncio.Event()
        self._sse_task: asyncio.Task[None] | None = None
        self._sender_task: asyncio.Task[None] | None = None
        self._last_send_monotonic: float = 0.0
        self._sse_connected: bool = False
        self._last_sse_event_id: str | None = None
        self._on_outbound_sent: Callable[[], Awaitable[None]] | None = None
        self._rpc_id: int = 0

    def _next_rpc_id(self) -> int:
        self._rpc_id += 1
        return self._rpc_id

    def set_on_outbound_sent(self, callback: Callable[[], Awaitable[None]] | None) -> None:
        """Register an optional async hook fired after each real outbound Signal send."""
        self._on_outbound_sent = callback

    async def _fire_outbound_hook(self) -> None:
        if self._on_outbound_sent is None:
            return
        try:
            await self._on_outbound_sent()
        except Exception:
            log.debug("Signal outbound hook failed", exc_info=True)

    @property
    def sse_connected(self) -> bool:
        return self._sse_connected

    @property
    def last_sse_event_id(self) -> str | None:
        return self._last_sse_event_id

    async def start(self) -> None:
        self._stop_event.clear()
        await self._resolve_account_if_unset()
        self._sender_task = asyncio.create_task(self._outbound_worker(), name="signal-outbound")
        self._sse_task = asyncio.create_task(self._sse_loop(), name="signal-sse")

    async def _rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 15.0,
    ) -> Any:
        """Execute a single JSON-RPC 2.0 request against signal-cli (:20888/api/v1/rpc)."""
        rpc_body: dict[str, Any] = {
            "jsonrpc": "2.0",
            "id": self._next_rpc_id(),
            "method": method,
        }
        if params:
            rpc_body["params"] = params
        resp = await self._client.post(self._cfg.signal_rpc_url, json=rpc_body, timeout=timeout)
        resp.raise_for_status()
        data = resp.json() if resp.content else {}
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(f"signal-cli {method} error: {data['error']}")
        return data.get("result") if isinstance(data, dict) else data

    async def _resolve_account_if_unset(self) -> str:
        """Auto-discover the linked Signal account via JSON-RPC listAccounts when SIGNAL_ACCOUNT is unset."""
        if self._cfg.signal_account:
            return self._cfg.signal_account
        try:
            accounts = await self._rpc_call("listAccounts", timeout=5.0)
            if isinstance(accounts, list) and len(accounts) == 1:
                entry = accounts[0]
                if isinstance(entry, str) and entry.strip():
                    self._cfg.signal_account = entry.strip()
                    log.info("Auto-discovered Signal account via JSON-RPC listAccounts")
                elif isinstance(entry, dict):
                    acct = str(entry.get("number") or entry.get("aci") or "").strip()
                    if acct:
                        self._cfg.signal_account = acct
                        log.info("Auto-discovered Signal account via JSON-RPC listAccounts")
        except Exception:
            log.debug(
                "Could not auto-discover Signal account from %s",
                self._cfg.signal_rpc_url,
                exc_info=True,
            )
        return self._cfg.signal_account

    def purge_queue(self, *, reason: str = "emergency_stop") -> int:
        """Immediately purge all pending outbound messages from ``self._queue`` (Priority-0 stop).

        Resolves pending futures cleanly with a deduplicated empty ``OutboundResult`` so
        in-flight callers never hang or raise unhandled future exceptions.
        """
        purged = 0
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not item.future.done():
                item.future.set_result(
                    OutboundResult(channel=self.name, sent_ts=None, chunks=0, deduplicated=True)
                )
            self._queue.task_done()
            purged += 1
        if purged:
            log.info("Purged %d pending outbound Signal message(s) (%s)", purged, reason)
        return purged

    async def stop(self) -> None:
        self._stop_event.set()
        for task in (self._sse_task, self._sender_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        # Fail any remaining queued outbound callers so shutdown never hangs
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not item.future.done():
                item.future.set_exception(RuntimeError("SignalChannel stopped"))
            self._queue.task_done()
        if self._owns_client:
            await self._client.aclose()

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
        if idempotency_key and self._db is not None:
            existing = await self._db.check_outbound_idempotency(idempotency_key)
            if existing is not None:
                return OutboundResult(
                    channel=self.name,
                    sent_ts=existing.get("sent_ts"),
                    chunks=0,
                    deduplicated=True,
                )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[OutboundResult] = loop.create_future()
        await self._queue.put(
            _OutboundItem(
                text=sanitize_signal_text(text),
                attachments=list(attachments or []),
                quote_ts=quote_ts,
                quote_author=quote_author,
                quote_message=quote_message,
                idempotency_key=idempotency_key,
                text_mode=text_mode,
                edit_timestamp=edit_timestamp,
                link_preview=dict(link_preview) if link_preview else None,
                voice_note=voice_note,
                view_once=view_once,
                no_urgent=no_urgent,
                attachment_dimensions=list(attachment_dimensions)
                if attachment_dimensions
                else None,
                future=future,
            )
        )
        return await future

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        params = {
            "account": account,
            "recipient": [self._cfg.signal_owner_uuid],
            "emoji": emoji,
            "targetAuthor": self._cfg.signal_owner_uuid,
            "targetTimestamp": int(target_ts),
        }
        try:
            await self._rpc_call("sendReaction", params, timeout=10.0)
        except Exception:
            log.warning(
                "Failed to send Signal reaction %s for ts=%s", emoji, target_ts, exc_info=True
            )

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        """Silently remove a previously sent Signal reaction via JSON-RPC sendReaction (remove=True)."""
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        params = {
            "account": account,
            "recipient": [self._cfg.signal_owner_uuid],
            "emoji": emoji,
            "targetAuthor": self._cfg.signal_owner_uuid,
            "targetTimestamp": int(target_ts),
            "remove": True,
        }
        try:
            await self._rpc_call("sendReaction", params, timeout=10.0)
        except Exception:
            log.warning(
                "Failed to remove Signal reaction %s for ts=%s", emoji, target_ts, exc_info=True
            )

    async def send_typing(self, *, active: bool = True) -> None:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        params: dict[str, Any] = {
            "account": account,
            "recipient": [self._cfg.signal_owner_uuid],
        }
        if not active:
            params["stop"] = True
        try:
            await self._rpc_call("sendTyping", params, timeout=5.0)
        except Exception:
            log.debug(
                "Signal typing indicator (active=%s) failed (non-fatal)", active, exc_info=True
            )

    async def send_read_receipt(self, target_ts: int) -> None:
        """Send a silent Signal read receipt (double filled checkmarks) via JSON-RPC sendReceipt."""
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid or target_ts <= 0:
            return
        params = {
            "account": account,
            "recipient": self._cfg.signal_owner_uuid,
            "targetTimestamp": [int(target_ts)],
            "type": "read",
        }
        try:
            await self._rpc_call("sendReceipt", params, timeout=5.0)
        except Exception:
            log.debug("Signal read receipt for ts=%s failed (non-fatal)", target_ts, exc_info=True)

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            raise RuntimeError("Signal account and owner UUID must be configured to send polls")
        clean_question, clean_options = prepare_signal_poll(question, options)
        params = {
            "account": account,
            "recipient": [self._cfg.signal_owner_uuid],
            "question": clean_question,
            "option": clean_options,
            "noMulti": not allow_multiple,
        }
        result = await self._rpc_call("sendPollCreate", params, timeout=15.0)
        sent_ts: int | None = None
        if isinstance(result, dict) and result.get("timestamp") is not None:
            sent_ts = int(result["timestamp"])
            self._remember_sent_ts(sent_ts)
        await self._fire_outbound_hook()
        return OutboundResult(channel=self.name, sent_ts=sent_ts, chunks=1)

    async def terminate_poll(self, poll_ts: int) -> None:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        params = {
            "account": account,
            "recipient": [self._cfg.signal_owner_uuid],
            "pollTimestamp": int(poll_ts),
        }
        try:
            await self._rpc_call("sendPollTerminate", params, timeout=15.0)
        except Exception:
            log.warning("Failed to terminate Signal poll ts=%s", poll_ts, exc_info=True)

    async def promote_progress_bubble(
        self,
        text: str,
        *,
        progress_ts: int | None = None,
        text_mode: str = "styled",
        no_urgent: bool = False,
        max_edit_chars: int | None = None,
    ) -> OutboundResult:
        """Canonical Signal progress-bubble promotion: edit ``⏳`` in-place (0 deleted) or chunk beyond 3500 chars.

        - If *text* is empty and *progress_ts* is set, deletes the orphaned placeholder bubble.
        - If *progress_ts* is set and ``len(text) <= edit_limit`` (default ``3500``), edits the
          existing ``⏳`` bubble directly in-place with zero remote deletes.
        - If *progress_ts* is set and ``len(text) > edit_limit``, chunks with ``chunk_message``:
          edits chunk 1 directly onto ``progress_ts`` (0 deleted) and sends chunks 2..N sequentially.
        - If *progress_ts* is ``None``, sends normally via ``send_message``.
        """
        clean_text = text.strip()
        if not clean_text:
            if progress_ts is not None:
                await self.remote_delete(progress_ts)
            return OutboundResult(channel=self.name, sent_ts=None, chunks=0)

        if progress_ts is None:
            return await self.send_message(
                clean_text,
                text_mode=text_mode,
                no_urgent=no_urgent,
            )

        cfg_limit = int(getattr(self._cfg, "outbound_chunk_chars", SIGNAL_EDIT_MAX_CHARS))
        eff_limit = min(
            int(max_edit_chars) if max_edit_chars is not None else SIGNAL_EDIT_MAX_CHARS,
            SIGNAL_EDIT_MAX_CHARS,
            cfg_limit if cfg_limit > 0 else SIGNAL_EDIT_MAX_CHARS,
        )
        eff_limit = max(200, eff_limit)

        if len(clean_text) <= eff_limit:
            return await self.send_message(
                clean_text,
                edit_timestamp=progress_ts,
                text_mode=text_mode,
                no_urgent=no_urgent,
            )

        parts = chunk_message(clean_text, eff_limit)
        first_res = await self.send_message(
            parts[0],
            edit_timestamp=progress_ts,
            text_mode=text_mode,
            no_urgent=no_urgent,
        )
        last_ts = first_res.sent_ts
        for extra in parts[1:]:
            extra_res = await self.send_message(
                extra,
                text_mode=text_mode,
                no_urgent=no_urgent,
            )
            if extra_res.sent_ts is not None:
                last_ts = extra_res.sent_ts
        return OutboundResult(
            channel=self.name,
            sent_ts=first_res.sent_ts if first_res.sent_ts is not None else last_ts,
            chunks=len(parts),
        )

    async def remote_delete(self, target_ts: int) -> bool:
        """Delete a previously sent Signal message/poll via JSON-RPC remoteDelete."""
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return False
        params = {
            "account": account,
            "recipient": [self._cfg.signal_owner_uuid],
            "targetTimestamp": int(target_ts),
        }
        try:
            await self._rpc_call("remoteDelete", params, timeout=15.0)
            return True
        except Exception:
            log.warning("Failed to remote-delete Signal message ts=%s", target_ts, exc_info=True)
            return False

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        if attachment.local_path and attachment.local_path.is_file():
            return attachment.local_path.read_bytes()
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            raise RuntimeError(
                "Signal account and owner UUID must be configured to fetch attachments"
            )
        params = {
            "account": account,
            "id": attachment.attachment_id,
            "recipient": self._cfg.signal_owner_uuid,
        }
        result = await self._rpc_call("getAttachment", params, timeout=60.0)
        b64_data: str | None = None
        if isinstance(result, dict) and isinstance(result.get("data"), str):
            b64_data = result["data"]
        elif isinstance(result, str):
            b64_data = result
        if b64_data is None:
            raise RuntimeError(
                f"signal-cli getAttachment returned unexpected payload for id={attachment.attachment_id}"
            )
        return base64.b64decode(b64_data)

    async def _outbound_worker(self) -> None:
        while not self._stop_event.is_set():
            item = await self._queue.get()
            try:
                result = await self._deliver_item(item)
                if not item.future.done():
                    item.future.set_result(result)
            except asyncio.CancelledError:
                if not item.future.done():
                    item.future.set_exception(RuntimeError("SignalChannel stopped"))
                raise
            except Exception as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
            finally:
                self._queue.task_done()

    async def _deliver_item(self, item: _OutboundItem) -> OutboundResult:
        account = await self._resolve_account_if_unset()
        encoded_attachments: list[str] = []
        for path_str in item.attachments:
            uri = _encode_data_uri(path_str, max_bytes=self._cfg.max_attachment_bytes)
            if uri is not None:
                encoded_attachments.append(uri)

        preview_url = ""
        preview_title = ""
        preview_description = ""
        encoded_preview_image: str | None = None
        if item.link_preview:
            preview_url = str(item.link_preview.get("url") or "").strip()
            preview_title = str(item.link_preview.get("title") or preview_url).strip()
            preview_description = str(item.link_preview.get("description") or "").strip()
            raw_img = (
                item.link_preview.get("image")
                or item.link_preview.get("preview_image")
                or item.link_preview.get("thumbnail_path")
            )
            if isinstance(raw_img, str) and raw_img.strip():
                encoded_preview_image = _encode_data_uri(
                    raw_img, max_bytes=self._cfg.max_attachment_bytes
                )

        body_text = item.text
        if preview_url and preview_url not in body_text:
            body_text = f"{body_text}\n{preview_url}" if body_text else preview_url

        if item.edit_timestamp is not None:
            chunks = [body_text]
        else:
            chunks = (
                chunk_message(body_text, self._cfg.outbound_chunk_chars)
                if body_text
                else ([""] if encoded_attachments else [])
            )

        last_ts: int | None = None
        for idx, chunk in enumerate(chunks):
            elapsed = time.monotonic() - self._last_send_monotonic
            if elapsed < self._cfg.outbound_pace_seconds:
                await asyncio.sleep(self._cfg.outbound_pace_seconds - elapsed)

            if item.text_mode == "styled":
                msg_text, raw_styles = parse_markdown_to_signal_styles(chunk)
                text_styles = validate_signal_text_styles(msg_text, raw_styles)
            else:
                msg_text, text_styles = chunk, []

            params: dict[str, Any] = {
                "account": account,
                "recipient": [self._cfg.signal_owner_uuid],
                "message": msg_text,
            }
            if text_styles:
                params["textStyle"] = text_styles
            if item.no_urgent:
                params["noUrgent"] = True

            if idx == 0:
                if encoded_attachments:
                    params["attachments"] = encoded_attachments
                if item.attachment_dimensions:
                    params["attachmentDimensions"] = list(item.attachment_dimensions)
                if item.edit_timestamp is not None:
                    params["editTimestamp"] = int(item.edit_timestamp)
                if item.quote_ts is not None:
                    params["quoteTimestamp"] = int(item.quote_ts)
                    params["quoteAuthor"] = item.quote_author or self._cfg.signal_owner_uuid
                    if item.quote_message:
                        params["quoteMessage"] = item.quote_message
                if item.voice_note:
                    params["voiceNote"] = True
                if item.view_once:
                    params["viewOnce"] = True
                if preview_url and preview_title:
                    params["previewUrl"] = preview_url
                    params["previewTitle"] = preview_title
                    if preview_description:
                        params["previewDescription"] = preview_description
                    if encoded_preview_image:
                        params["previewImage"] = encoded_preview_image

            sent_ts = await self._rpc_send_with_retry(params)
            self._last_send_monotonic = time.monotonic()
            if sent_ts is not None:
                last_ts = sent_ts
                self._remember_sent_ts(sent_ts)

        if item.idempotency_key and self._db is not None:
            await self._db.save_outbound_idempotency(
                item.idempotency_key,
                self.name,
                last_ts,
                self._cfg.outbound_idempotency_ttl_seconds,
            )

        await self._fire_outbound_hook()
        return OutboundResult(channel=self.name, sent_ts=last_ts, chunks=len(chunks))

    def _remember_sent_ts(self, ts: int) -> None:
        self._own_sent_timestamps.add(ts)
        if len(self._own_sent_timestamps) > 1000:
            # Keep most recent timestamps bounded
            oldest = sorted(self._own_sent_timestamps)[:500]
            self._own_sent_timestamps.difference_update(oldest)

    async def _rpc_send_with_retry(self, params: dict[str, Any]) -> int | None:
        last_exc: Exception | None = None
        for attempt, delay in enumerate((0.0, *DEFAULT_RETRY_BACKOFFS)):
            if delay > 0:
                await asyncio.sleep(delay)
            rpc_body = {
                "jsonrpc": "2.0",
                "id": self._next_rpc_id(),
                "method": "send",
                "params": params,
            }
            try:
                resp = await self._client.post(self._cfg.signal_rpc_url, json=rpc_body)
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                status = exc.response.status_code
                log.warning(
                    "Signal JSON-RPC send attempt %d failed (HTTP %d): %s",
                    attempt + 1,
                    status,
                    exc,
                )
                if 400 <= status < 500 and status != 429:
                    raise
                continue
            except Exception as exc:
                last_exc = exc
                log.warning(
                    "Signal JSON-RPC send attempt %d failed: %s",
                    attempt + 1,
                    exc,
                )
                continue

            # Delivery HTTP 2xx — inspect JSON-RPC envelope
            try:
                data: Any = resp.json() if resp.content else {}
            except Exception:
                log.debug("Could not decode JSON-RPC send response", exc_info=True)
                return None

            if isinstance(data, dict) and data.get("error"):
                raise RuntimeError(f"signal-cli send error: {data['error']}")

            result = data.get("result") if isinstance(data, dict) else data
            if isinstance(result, dict):
                raw_ts = result.get("timestamp")
                if raw_ts is not None:
                    return int(raw_ts)
            elif isinstance(data, dict) and data.get("timestamp") is not None:
                return int(data["timestamp"])
            return None

        assert last_exc is not None
        raise last_exc

    async def _sse_loop(self) -> None:
        backoff = self._cfg.sse_reconnect_min_seconds
        announce_connect = True
        while not self._stop_event.is_set():
            try:
                sse_headers: dict[str, str] = {}
                if self._last_sse_event_id:
                    sse_headers["Last-Event-ID"] = self._last_sse_event_id
                async with aconnect_sse(
                    self._client,
                    "GET",
                    self._cfg.signal_sse_url,
                    headers=sse_headers,
                    timeout=None,
                ) as event_source:
                    self._sse_connected = True
                    backoff = self._cfg.sse_reconnect_min_seconds
                    connect_log = log.info if announce_connect else log.debug
                    connect_log(
                        "Connected to signal-cli SSE at %s%s",
                        self._cfg.signal_sse_url,
                        f" (Last-Event-ID={self._last_sse_event_id})"
                        if self._last_sse_event_id
                        else "",
                    )
                    announce_connect = False
                    async for sse in event_source.aiter_sse():
                        if self._stop_event.is_set():
                            break
                        if sse.id:
                            self._last_sse_event_id = str(sse.id)
                        if not sse.data:
                            continue
                        try:
                            raw = json.loads(sse.data)
                        except json.JSONDecodeError:
                            log.debug("Ignoring non-JSON SSE event: %s", sse.data[:120])
                            continue
                        try:
                            await self.handle_raw_envelope(raw)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.warning("Error handling inbound Signal SSE event", exc_info=True)
                self._sse_connected = False
                if not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._sse_connected = False
                announce_connect = True
                jitter = random.uniform(0.0, min(1.0, backoff * 0.25))
                sleep_s = min(self._cfg.sse_reconnect_max_seconds, backoff) + jitter
                log.warning("Signal SSE disconnected (%s); reconnecting in %.1fs", exc, sleep_s)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_s)
                except TimeoutError:
                    pass
                backoff = min(self._cfg.sse_reconnect_max_seconds, backoff * 2.0)

    async def handle_raw_envelope(self, payload: dict[str, Any]) -> bool:
        """Parse, allowlist, dedup, and dispatch a single raw SSE JSON payload."""
        event = parse_signal_envelope(
            payload,
            owner_uuid=self._cfg.signal_owner_uuid,
            own_sent_timestamps=self._own_sent_timestamps,
        )
        if event is None:
            return False

        if self._db is not None:
            is_new = await self._db.record_inbound_dedup(
                event.channel,
                event.sender_id,
                event.envelope_ts,
                event.event_kind,
            )
            if not is_new:
                log.debug(
                    "Dropped duplicate inbound event (%s, %s, %s)",
                    event.channel,
                    event.envelope_ts,
                    event.event_kind,
                )
                return False

        await self._on_event(event)
        return True
