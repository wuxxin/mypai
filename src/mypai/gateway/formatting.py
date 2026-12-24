"""Outbound notification formatting for Signal and GNOME Shell."""

from __future__ import annotations

import html
import re
import unicodedata

DESKTOP_TITLE_MAX_CHARS = 40
DESKTOP_PUNCHLINE_MAX_CHARS = 60
# GNOME Shell 51.1 expands up to DEFAULT_EXPAND_LINES=6 wrapped lines (~360 chars)
# with a hard MAX_BODY_LENGTH=850 grapheme cap in messageList.js.
DESKTOP_BODY_MAX_CHARS = 360

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+|───+)\s*$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_SIGNAL_STRIKE_RE = re.compile(r"(?<!\w)~([^~\n]+)~(?!\w)")
_BOLD_STAR_RE = re.compile(r"\*\*(.+?)\*\*")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)")
_ITALIC_STAR_RE = re.compile(r"(?<!\*)\*([^*\n]+)\*(?!\*)")
_ITALIC_UNDER_RE = re.compile(r"(?<!\w)_([^_\n]+)_(?!\w)")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_SPOILER_RE = re.compile(r"\|\|(.+?)\|\|", re.DOTALL)
_FENCE_RE = re.compile(r"^\s*```")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+|\s+—\s+")
_DETAILS_RE = re.compile(
    r"<details>\s*(?:<summary>(.*?)</summary>\s*)?(.*?)</details>",
    re.DOTALL | re.IGNORECASE,
)


def format_spoiler_block(spoiler: str) -> str:
    """Wrap text in Signal's ``||spoiler||`` syntax, escaping any embedded ``||``."""
    clean = spoiler.strip()
    if not clean:
        return ""
    safe = clean.replace("||", "¦¦")
    return f"||{safe}||"


def _replace_details_tags(md: str) -> str:
    def _sub(match: re.Match[str]) -> str:
        summary = (match.group(1) or "").strip()
        body = (match.group(2) or "").strip()
        block = format_spoiler_block(body)
        if summary and block:
            return f"**{summary}**\n{block}"
        return block or summary

    return _DETAILS_RE.sub(_sub, md)


def format_markdown_for_signal(md: str) -> str:
    """Convert common Markdown into Signal ``text_mode='styled'`` syntax.

    Signal's styled mode natively renders ``**bold**``, ``*italic*``,
    ``~strikethrough~``, `` `monospace` ``, and ``||spoiler||``.
    """
    md = _replace_details_tags(md)
    out: list[str] = []
    in_code = False

    for raw_line in md.splitlines():
        if _FENCE_RE.match(raw_line):
            in_code = not in_code
            continue

        if in_code:
            out.append(f"`{raw_line}`" if raw_line.strip() else "")
            continue

        if _HR_RE.match(raw_line):
            out.append("───")
            continue

        heading = _HEADING_RE.match(raw_line)
        if heading:
            title = _inline_markdown_to_signal(heading.group(1)).strip("*")
            out.append(f"**{title}**")
            continue

        bullet = _BULLET_RE.match(raw_line)
        if bullet:
            indent = "  " * (len(bullet.group(1)) // 2)
            body = _inline_markdown_to_signal(bullet.group(2))
            out.append(f"{indent}• {body}")
            continue

        out.append(_inline_markdown_to_signal(raw_line))

    return "\n".join(out).strip()


def _inline_markdown_to_signal(line: str) -> str:
    # Preserve inline code spans verbatim while converting surrounding syntax
    parts = re.split(r"(`[^`]+`)", line)
    for idx in range(0, len(parts), 2):
        seg = parts[idx]
        seg = _LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2)})", seg)
        seg = _STRIKE_RE.sub(r"~\1~", seg)
        seg = _BOLD_UNDER_RE.sub(r"**\1**", seg)
        parts[idx] = seg
    return "".join(parts)


def format_structured_card(
    *,
    title: str,
    description: str = "",
    icon: str = "",
    fields: dict[str, str] | None = None,
    footer: str = "",
    spoiler: str = "",
    render_markdown: bool = False,
) -> str:
    """Render a structured notification card using Signal ``text_mode='styled'`` syntax."""
    clean_title = title.strip()
    clean_icon = icon.strip()
    header = f"{clean_icon} **{clean_title}**" if clean_icon else f"**{clean_title}**"

    sections: list[str] = [header]

    desc = description.strip()
    if desc:
        sections.append(format_markdown_for_signal(desc) if render_markdown else desc)

    if fields:
        field_lines = [
            f"• **{str(k).strip()}:** {str(v).strip()}" for k, v in fields.items() if str(k).strip()
        ]
        if field_lines:
            sections.append("\n".join(field_lines))

    spoiler_block = format_spoiler_block(spoiler)
    if spoiler_block:
        sections.append(spoiler_block)

    clean_footer = footer.strip()
    if clean_footer:
        sections.append(f"*{clean_footer}*")

    return "\n\n".join(sections)


def _starts_with_emoji(text: str) -> bool:
    """Return True if *text* begins with an emoji/pictographic symbol."""
    s = text.lstrip()
    if not s:
        return False
    ch = s[0]
    cat = unicodedata.category(ch)
    if cat == "So":
        return True
    # Keycap / variation-selector emojis (e.g. 1️⃣, ⚠️, ℹ️)
    if len(s) >= 2 and s[1] in ("\ufe0f", "\u20e3"):
        return True
    return False


def _truncate_clean(text: str, max_chars: int) -> str:
    """Truncate *text* to at most *max_chars* characters on a word boundary with '…'."""
    s = text.strip()
    if len(s) <= max_chars:
        return s
    if max_chars <= 1:
        return "…"[:max_chars]
    cut = s[: max_chars - 1].rstrip()
    if " " in cut and len(cut) > max_chars // 2:
        word_cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-—")
        if word_cut:
            cut = word_cut
    return f"{cut}…"


def _strip_inline_markdown(line: str) -> str:
    """Strip Markdown and Signal styled delimiters from a single line."""
    s = _LINK_RE.sub(lambda m: f"{m.group(1)} ({m.group(2)})", line)
    s = _INLINE_CODE_RE.sub(r"\1", s)
    s = _SPOILER_RE.sub(r"\1", s)
    s = _BOLD_STAR_RE.sub(r"\1", s)
    s = _BOLD_UNDER_RE.sub(r"\1", s)
    s = _STRIKE_RE.sub(r"\1", s)
    s = _SIGNAL_STRIKE_RE.sub(r"\1", s)
    s = _ITALIC_STAR_RE.sub(r"\1", s)
    s = _ITALIC_UNDER_RE.sub(r"\1", s)
    return re.sub(r"[ \t]+", " ", s).strip()


def strip_markdown_for_plain(text: str) -> str:
    """Convert Markdown or Signal-styled text into clean plain text preserving line breaks."""
    if not text:
        return ""
    # Unwrap <details><summary>...</summary>...</details>
    cleaned = _DETAILS_RE.sub(
        lambda m: "\n".join(
            part.strip() for part in (m.group(1) or "", m.group(2) or "") if part.strip()
        ),
        text,
    )
    out: list[str] = []
    in_code = False
    for raw_line in cleaned.splitlines():
        if _FENCE_RE.match(raw_line):
            in_code = not in_code
            continue
        if in_code:
            stripped = raw_line.strip()
            if stripped:
                out.append(stripped)
            continue
        if _HR_RE.match(raw_line):
            continue
        heading = _HEADING_RE.match(raw_line)
        if heading:
            line = _strip_inline_markdown(heading.group(1))
            if line:
                out.append(line)
            continue
        bullet = _BULLET_RE.match(raw_line)
        if bullet:
            line = _strip_inline_markdown(bullet.group(2))
            if line:
                out.append(f"• {line}")
            continue
        line = _strip_inline_markdown(raw_line)
        if line:
            out.append(line)
    return "\n".join(out)


def _split_punchline(
    first_line: str, max_chars: int = DESKTOP_PUNCHLINE_MAX_CHARS
) -> tuple[str, str]:
    """Split *first_line* into a <=max_chars standalone punchline and any overflow text."""
    line = first_line.strip()
    if len(line) <= max_chars:
        return line, ""

    # Prefer a complete first sentence if it fits within max_chars
    parts = _SENTENCE_SPLIT_RE.split(line, maxsplit=1)
    if len(parts) == 2 and 0 < len(parts[0].strip()) <= max_chars:
        return parts[0].strip(), parts[1].strip()

    # Otherwise break on a word boundary so the collapsed banner never cuts mid-word
    cut_idx = line.rfind(" ", 0, max_chars)
    if cut_idx > max_chars // 3:
        punch = line[:cut_idx].rstrip(" ,;:-—")
        rest = line[cut_idx:].strip()
        return f"{punch}…", rest

    return f"{line[: max_chars - 1].rstrip()}…", line[max_chars - 1 :].strip()


_DESKTOP_STRIP_EMOJI_RE = re.compile(r"(?:🔴|🟡|🟢|🅿️|🅿)\ufe0f?\s*")
_DESKTOP_INFERENCE_LINE_RE = re.compile(
    r"^\s*(?:[•*-]\s*)?inference(?:\s+model)?\s*:", re.IGNORECASE
)
_DESKTOP_INFERENCE_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:·|•|\|)\s*")
_DESKTOP_INFERENCE_FIELD_KEYS: frozenset[str] = frozenset(
    {"inference", "inference model", "inference_model"}
)

_EMOJI_TO_DESKTOP_ICON: dict[str, str] = {
    "✅": "emblem-ok-symbolic",
    "🟢": "emblem-ok-symbolic",
    "⚠️": "dialog-warning-symbolic",
    "🚨": "dialog-error-symbolic",
    "🔴": "dialog-error-symbolic",
    "❌": "dialog-error-symbolic",
    "🟡": "dialog-warning-symbolic",
    "❓": "dialog-question-symbolic",
    "💬": "mail-unread-symbolic",
    "🔔": "dialog-information-symbolic",
    "ℹ️": "dialog-information-symbolic",
}


def strip_desktop_indicator_emojis(text: str) -> str:
    """Remove color-circle / status indicator emojis that GNOME Shell magnifies in notifications."""
    if not text:
        return ""
    cleaned = _DESKTOP_STRIP_EMOJI_RE.sub("", text)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


def _is_desktop_inference_line(text: str) -> bool:
    """Return True if *text* is a noisy ``Inference: <model>`` metadata line."""
    return bool(_DESKTOP_INFERENCE_LINE_RE.match(text.strip()))


def strip_desktop_inference_lines(text: str) -> str:
    """Strip ``Inference: <model>`` lines or inline footer segments from GNOME notification text."""
    if not text:
        return ""
    kept_lines: list[str] = []
    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or _is_desktop_inference_line(stripped):
            continue
        if any(sep in stripped for sep in ("·", "•", "|")):
            segments = _DESKTOP_INFERENCE_SEGMENT_SPLIT_RE.split(stripped)
            filtered = [
                seg.strip()
                for seg in segments
                if seg.strip() and not _is_desktop_inference_line(seg)
            ]
            if filtered:
                kept_lines.append(" · ".join(filtered))
            continue
        kept_lines.append(stripped)
    return "\n".join(kept_lines)


def resolve_desktop_icon(
    *,
    icon: str = "",
    title: str = "",
    kind: str = "notify",
    high_risk: bool = False,
) -> str:
    """Map semantic emoji/kind to a native Freedesktop/Adwaita symbolic `app_icon` name.

    Avoids placing Noto Color Emoji glyphs inside GNOME Shell 51.1's `.message-title`
    (where Clutter/Pango scales bitmap color emoji strikes to ~96px).
    """
    if high_risk:
        return "dialog-error-symbolic"
    chosen = icon.strip().split()[0] if icon.strip() else ""
    if chosen in _EMOJI_TO_DESKTOP_ICON:
        return _EMOJI_TO_DESKTOP_ICON[chosen]
    clean_t = title.lstrip()
    if clean_t:
        first_tok = clean_t.split()[0]
        if first_tok in _EMOJI_TO_DESKTOP_ICON:
            return _EMOJI_TO_DESKTOP_ICON[first_tok]
    return {
        "approval": "dialog-warning-symbolic",
        "ask": "dialog-question-symbolic",
        "conversation": "mail-unread-symbolic",
    }.get(kind, "dialog-information-symbolic")


def format_for_desktop(
    *,
    title: str = "",
    body: str = "",
    icon: str = "",
    fields: dict[str, str] | None = None,
    footer: str = "",
    source: str = "",
    kind: str = "notify",
    high_risk: bool = False,
) -> tuple[str, str]:
    """Format a notification for GNOME Shell 51.1's two-state banner (collapsed & expanded).

    Verified against GNOME Shell 51.1 ``messageList.js`` / ``notificationDaemon.js`` and live UI:
    - Title: plain text (GNOME runs ``Util.fixMarkup(title, false)``, so do NOT XML-escape
      the title or entities render literally). Color-circle emojis (``🔴``, ``🟡``, ``🟢``, ``🅿️``)
      and leading emoji glyphs are stripped so Clutter/Pango does not render a ~96px Noto Color
      Emoji strike; semantic iconography is carried via ``resolve_desktop_icon()`` -> symbolic
      ``app_icon`` plus crisp text tags (``[HIGH]``, ``[ACTION]``). Limited to <=40 chars.
    - Body: ``useBodyMarkup=true`` (only ``<b>``, ``<i>``, ``<u>`` & XML entities allowed;
      all ``\\n`` are collapsed to ``' '`` by ``Message.set body``, wrapped at ``34em`` up to
      1 line collapsed / ``DEFAULT_EXPAND_LINES=6`` lines expanded, hard cap 850 graphemes).
      We place a <=60-char standalone punchline on line 1, structured ``• `` details on
      lines 2+ (which remain cleanly delimited even after GNOME flattens ``\\n`` -> ``' '``),
      cap unescaped body at 360 chars, and XML-escape ``&``, ``<``, ``>``.
    """
    clean_title = strip_desktop_indicator_emojis(
        strip_markdown_for_plain(title).replace("\n", " ").strip()
    )
    while clean_title and _starts_with_emoji(clean_title):
        # Strip only the leading emoji grapheme (and any variation selector / ZWJ / whitespace)
        idx = 1
        while idx < len(clean_title) and (
            ord(clean_title[idx]) in (0xFE0F, 0xFE0E, 0x200D)
            or 0x1F3FB <= ord(clean_title[idx]) <= 0x1F3FF
            or clean_title[idx].isspace()
        ):
            idx += 1
        clean_title = clean_title[idx:].strip()
    if not clean_title:
        clean_title = f"MyPAI ({source})" if source else "MyPAI"
    upper_title = clean_title.upper()
    if high_risk and not upper_title.startswith(("[HIGH]", "HIGH RISK")):
        clean_title = f"[HIGH] {clean_title}"
    elif kind in ("approval", "ask") and not upper_title.startswith(("[ACTION]", "[HIGH]")):
        clean_title = f"[ACTION] {clean_title}"

    desktop_title = _truncate_clean(clean_title, DESKTOP_TITLE_MAX_CHARS)

    plain_body = strip_desktop_inference_lines(strip_markdown_for_plain(body))
    body_lines = [
        strip_desktop_indicator_emojis(ln.strip()) for ln in plain_body.splitlines() if ln.strip()
    ]
    body_lines = [ln for ln in body_lines if ln and not _is_desktop_inference_line(ln)]

    # Drop a duplicate leading header line if it merely repeats the title
    norm_title = re.sub(r"^\W+", "", clean_title).lower()
    if body_lines and norm_title:
        norm_first = re.sub(r"^\W+", "", body_lines[0]).lower()
        if norm_first == norm_title:
            body_lines = body_lines[1:]

    detail_lines: list[str] = []
    if body_lines:
        punchline, overflow = _split_punchline(body_lines[0], DESKTOP_PUNCHLINE_MAX_CHARS)
        if overflow:
            detail_lines.append(overflow)
        detail_lines.extend(body_lines[1:])
    else:
        punchline = ""

    if fields:
        for k, v in fields.items():
            ks = strip_desktop_indicator_emojis(
                strip_markdown_for_plain(str(k)).replace("\n", " ").strip()
            )
            if ks.lower() in _DESKTOP_INFERENCE_FIELD_KEYS:
                continue
            vs = strip_desktop_indicator_emojis(
                strip_markdown_for_plain(str(v)).replace("\n", " ").strip()
            )
            if ks and vs:
                detail_lines.append(f"{ks}: {vs}")

    clean_footer = strip_desktop_indicator_emojis(
        strip_desktop_inference_lines(strip_markdown_for_plain(footer)).replace("\n", " ").strip()
    )
    if clean_footer and not _is_desktop_inference_line(clean_footer):
        detail_lines.append(clean_footer)

    if not punchline and detail_lines:
        punchline, overflow = _split_punchline(detail_lines[0], DESKTOP_PUNCHLINE_MAX_CHARS)
        detail_lines = ([overflow] if overflow else []) + detail_lines[1:]

    formatted_details: list[str] = []
    for d in detail_lines:
        item = d.strip()
        if not item:
            continue
        if not item.startswith("• "):
            item = f"• {item}"
        formatted_details.append(item)

    if punchline and formatted_details:
        raw_body = "\n".join([punchline, *formatted_details])
    elif punchline:
        raw_body = punchline
    else:
        raw_body = ""

    raw_body = _truncate_clean(raw_body, DESKTOP_BODY_MAX_CHARS)
    desktop_body = html.escape(raw_body, quote=False)
    return desktop_title, desktop_body
