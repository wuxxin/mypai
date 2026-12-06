"""Outbound notification formatting for Signal: plain text, Markdown -> styled, and structured cards."""

from __future__ import annotations

import re

_HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:---+|\*\*\*+|___+)\s*$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_STRIKE_RE = re.compile(r"~~(.+?)~~")
_BOLD_UNDER_RE = re.compile(r"(?<!\w)__(.+?)__(?!\w)")
_FENCE_RE = re.compile(r"^\s*```")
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
