"""Pure-Python Pillow PNG card renderer for UiSurface cards, GNOME status pad, and link previews."""

from __future__ import annotations

import io
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image, ImageDraw, ImageFont

from mypai.gateway.ui_surface import (
    ActionBarComponent,
    BadgeComponent,
    CardComponent,
    ChoiceGroupComponent,
    DividerComponent,
    KvTableComponent,
    ListComponent,
    SectionComponent,
    TextComponent,
    TextInputComponent,
    ToggleComponent,
    UiAction,
    UiComponent,
    UiSurface,
    parse_ui_surface,
)

# :22085/ui dark palette
PALETTE: dict[str, str] = {
    "bg": "#0f1117",
    "card": "#161a23",
    "card_inner": "#1c212d",
    "border": "#262c3a",
    "text": "#e6edf3",
    "muted": "#8b949e",
    "accent": "#58a6ff",
    "ok": "#3fb950",
    "warn": "#d29922",
    "bad": "#f85149",
}

_TONE_COLORS: dict[str, str] = {
    "default": PALETTE["text"],
    "muted": PALETTE["muted"],
    "accent": PALETTE["accent"],
    "ok": PALETTE["ok"],
    "warn": PALETTE["warn"],
    "bad": PALETTE["bad"],
}

_BADGE_BG_COLORS: dict[str, str] = {
    "default": "#222735",
    "accent": "#16263d",
    "ok": "#132a1d",
    "warn": "#2e2412",
    "bad": "#331719",
}

_ACTION_COLORS: dict[str, tuple[str, str, str]] = {
    # style -> (bg, border, text)
    "default": ("#1f2533", "#31394b", PALETTE["text"]),
    "primary": ("#1b3556", PALETTE["accent"], "#dbeeff"),
    "ok": ("#153322", PALETTE["ok"], "#d3f8dc"),
    "warn": ("#362812", PALETTE["warn"], "#fae3b0"),
    "danger": ("#3a191c", PALETTE["bad"], "#ffd5d2"),
}

_FONT_DIRS: tuple[Path, ...] = (
    Path("/usr/share/fonts/noto"),
    Path("/usr/share/fonts/liberation"),
    Path("/usr/share/fonts/TTF"),
    Path("/usr/share/fonts/inter"),
    Path("/usr/share/fonts/truetype/dejavu"),
    Path("/usr/share/fonts/truetype/liberation"),
    Path("/usr/share/fonts/truetype/noto"),
    Path("/usr/share/fonts/dejavu"),
    Path.home() / ".local/share/fonts",
)

_SANS_REGULAR_CANDIDATES: tuple[str, ...] = (
    "Inter-Regular.ttf",
    "NotoSans-Regular.ttf",
    "DejaVuSans.ttf",
    "LiberationSans-Regular.ttf",
)
_SANS_BOLD_CANDIDATES: tuple[str, ...] = (
    "Inter-Bold.ttf",
    "Inter-SemiBold.ttf",
    "NotoSans-Bold.ttf",
    "DejaVuSans-Bold.ttf",
    "LiberationSans-Bold.ttf",
)
_MONO_REGULAR_CANDIDATES: tuple[str, ...] = (
    "JetBrainsMono-Regular.ttf",
    "DejaVuSansMono.ttf",
    "NotoSansMono-Regular.ttf",
    "LiberationMono-Regular.ttf",
)
_MONO_BOLD_CANDIDATES: tuple[str, ...] = (
    "JetBrainsMono-Bold.ttf",
    "DejaVuSansMono-Bold.ttf",
    "NotoSansMono-Bold.ttf",
    "LiberationMono-Bold.ttf",
)

FontType = ImageFont.FreeTypeFont | ImageFont.ImageFont


@lru_cache(maxsize=8)
def discover_font_path(*, monospace: bool = False, bold: bool = False) -> Path | None:
    """Discover a system sans or mono TTF font on disk (returns None to trigger default fallback)."""
    if monospace:
        candidates = _MONO_BOLD_CANDIDATES if bold else _MONO_REGULAR_CANDIDATES
    else:
        candidates = _SANS_BOLD_CANDIDATES if bold else _SANS_REGULAR_CANDIDATES

    for name in candidates:
        for base in _FONT_DIRS:
            cand = base / name
            if cand.is_file():
                return cand
    if bold:
        return discover_font_path(monospace=monospace, bold=False)
    return None


@lru_cache(maxsize=64)
def load_font(size: int, *, monospace: bool = False, bold: bool = False) -> FontType:
    """Load a sized TTF font or cleanly fall back to Pillow's built-in font."""
    path = discover_font_path(monospace=monospace, bold=bold)
    if path is not None:
        try:
            return ImageFont.truetype(str(path), size=size)
        except OSError:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _text_width(draw: ImageDraw.ImageDraw, text: str, font: FontType) -> float:
    if not text:
        return 0.0
    try:
        return float(draw.textlength(text, font=font))
    except Exception:
        bbox = draw.textbbox((0, 0), text, font=font)
        return float(bbox[2] - bbox[0])


def _line_height(font: FontType, size: int) -> int:
    try:
        bbox = font.getbbox("Ag")
        measured = int(bbox[3] - bbox[1])
        return max(size + 4, measured + 4)
    except Exception:
        return size + 6


def _wrap_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: FontType,
    max_width: int,
    *,
    max_lines: int | None = None,
) -> list[str]:
    """Word-wrap text cleanly to fit inside ``max_width`` pixels."""
    if not text:
        return []
    limit = max(40, int(max_width))
    lines: list[str] = []

    for paragraph in text.splitlines() or [""]:
        if not paragraph.strip():
            lines.append("")
            continue
        words = paragraph.split(" ")
        current = ""
        for word in words:
            trial = f"{current} {word}".strip() if current else word
            if _text_width(draw, trial, font) <= limit:
                current = trial
                continue
            if current:
                lines.append(current)
                current = ""
            # Break overly long single words/URLs cleanly
            if _text_width(draw, word, font) <= limit:
                current = word
            else:
                chunk = ""
                for ch in word:
                    if chunk and _text_width(draw, chunk + ch, font) > limit:
                        lines.append(chunk)
                        chunk = ch
                    else:
                        chunk += ch
                current = chunk
        if current:
            lines.append(current)

    if max_lines is not None and len(lines) > max_lines:
        trimmed = lines[:max_lines]
        last = trimmed[-1]
        while last and _text_width(draw, last + "…", font) > limit:
            last = last[:-1]
        trimmed[-1] = (last.rstrip() + "…") if last else "…"
        return trimmed
    return lines


def _encode_png(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


class _SurfacePainter:
    """Two-pass (measure + paint) layout engine for UiSurface cards."""

    def __init__(self, width: int) -> None:
        self.width = max(320, int(width))
        self.outer_pad = 20
        self.card_pad = 16
        self.gap = 10
        self.font_title = load_font(20, bold=True)
        self.font_h2 = load_font(16, bold=True)
        self.font_section = load_font(13, bold=True)
        self.font_body = load_font(14)
        self.font_body_bold = load_font(14, bold=True)
        self.font_mono = load_font(13, monospace=True)
        self.font_small = load_font(12)
        self.font_badge = load_font(12, bold=True)
        self._measure_img = Image.new("RGB", (1, 1), PALETTE["bg"])
        self._measure_draw = ImageDraw.Draw(self._measure_img)

    def render(self, surface: UiSurface) -> bytes:
        total_h = self._render_pass(self._measure_draw, surface, paint=False)
        height = max(120, total_h)
        img = Image.new("RGB", (self.width, height), PALETTE["bg"])
        draw = ImageDraw.Draw(img)
        self._render_pass(draw, surface, paint=True)
        return _encode_png(img)

    def _render_pass(
        self,
        draw: ImageDraw.ImageDraw,
        surface: UiSurface,
        *,
        paint: bool,
    ) -> int:
        x0 = self.outer_pad
        x1 = self.width - self.outer_pad
        y = self.outer_pad
        inner_w = x1 - x0 - 2 * self.card_pad

        # Measure inner content height first when painting outer card
        content_top = y + self.card_pad
        if not paint:
            cy = self._paint_surface_body(
                draw, surface, x0 + self.card_pad, content_top, inner_w, paint=False
            )
            return cy + self.card_pad + self.outer_pad

        end_y = self._paint_surface_body(
            self._measure_draw, surface, x0 + self.card_pad, content_top, inner_w, paint=False
        )
        card_bottom = end_y + self.card_pad
        draw.rounded_rectangle(
            [x0, y, x1, card_bottom],
            radius=12,
            fill=PALETTE["card"],
            outline=PALETTE["border"],
            width=1,
        )
        self._paint_surface_body(
            draw, surface, x0 + self.card_pad, content_top, inner_w, paint=True
        )
        return card_bottom + self.outer_pad

    def _paint_surface_body(
        self,
        draw: ImageDraw.ImageDraw,
        surface: UiSurface,
        x: int,
        y: int,
        w: int,
        *,
        paint: bool,
    ) -> int:
        cur_y = y
        if surface.title:
            tag = surface.version
            tag_w = int(_text_width(draw, tag, self.font_small)) + 16
            title_lines = _wrap_text(draw, surface.title, self.font_title, max(80, w - tag_w - 12))
            lh = _line_height(self.font_title, 20)
            if paint:
                # Subtle version pill top-right
                tx1 = x + w
                tx0 = tx1 - tag_w
                draw.rounded_rectangle(
                    [tx0, cur_y + 2, tx1, cur_y + 22],
                    radius=6,
                    fill=PALETTE["card_inner"],
                    outline=PALETTE["border"],
                    width=1,
                )
                draw.text((tx0 + 8, cur_y + 5), tag, font=self.font_small, fill=PALETTE["muted"])
                for idx, line in enumerate(title_lines):
                    draw.text(
                        (x, cur_y + idx * lh),
                        line,
                        font=self.font_title,
                        fill=PALETTE["text"],
                    )
            cur_y += max(26, len(title_lines) * lh) + 8
            if paint:
                draw.line([(x, cur_y), (x + w, cur_y)], fill=PALETTE["border"], width=1)
            cur_y += self.gap

        cur_y = self._paint_components(draw, surface.components, x, cur_y, w, paint=paint)

        if surface.actions:
            cur_y += 4
            cur_y = self._paint_actions(draw, surface.actions, x, cur_y, w, paint=paint)

        return cur_y

    def _paint_components(
        self,
        draw: ImageDraw.ImageDraw,
        components: list[UiComponent],
        x: int,
        y: int,
        w: int,
        *,
        paint: bool,
    ) -> int:
        cur_y = y
        idx = 0
        while idx < len(components):
            comp = components[idx]
            # Flow consecutive badges horizontally on one wrapping row
            if isinstance(comp, BadgeComponent):
                badges: list[BadgeComponent] = []
                while idx < len(components) and isinstance(components[idx], BadgeComponent):
                    b_comp = components[idx]
                    assert isinstance(b_comp, BadgeComponent)
                    badges.append(b_comp)
                    idx += 1
                cur_y = self._paint_badges(draw, badges, x, cur_y, w, paint=paint)
                cur_y += self.gap
                continue

            cur_y = self._paint_component(draw, comp, x, cur_y, w, paint=paint)
            cur_y += self.gap
            idx += 1

        if components:
            cur_y -= self.gap
        return cur_y

    def _paint_badges(
        self,
        draw: ImageDraw.ImageDraw,
        badges: list[BadgeComponent],
        x: int,
        y: int,
        w: int,
        *,
        paint: bool,
    ) -> int:
        cur_x = x
        cur_y = y
        pill_h = 24
        for badge in badges:
            text_w = int(_text_width(draw, badge.label, self.font_badge))
            pill_w = text_w + 18
            if cur_x > x and cur_x + pill_w > x + w:
                cur_x = x
                cur_y += pill_h + 6
            if paint:
                fg = _TONE_COLORS.get(badge.tone, PALETTE["text"])
                bg = _BADGE_BG_COLORS.get(badge.tone, _BADGE_BG_COLORS["default"])
                draw.rounded_rectangle(
                    [cur_x, cur_y, cur_x + pill_w, cur_y + pill_h],
                    radius=12,
                    fill=bg,
                    outline=fg if badge.tone != "default" else PALETTE["border"],
                    width=1,
                )
                draw.text((cur_x + 9, cur_y + 5), badge.label, font=self.font_badge, fill=fg)
            cur_x += pill_w + 8
        return cur_y + pill_h

    def _paint_actions(
        self,
        draw: ImageDraw.ImageDraw,
        actions: list[UiAction],
        x: int,
        y: int,
        w: int,
        *,
        paint: bool,
    ) -> int:
        cur_x = x
        cur_y = y
        btn_h = 30
        for act in actions:
            text_w = int(_text_width(draw, act.label, self.font_body_bold))
            btn_w = text_w + 24
            if cur_x > x and cur_x + btn_w > x + w:
                cur_x = x
                cur_y += btn_h + 8
            if paint:
                bg, border, fg = _ACTION_COLORS.get(act.style, _ACTION_COLORS["default"])
                draw.rounded_rectangle(
                    [cur_x, cur_y, cur_x + btn_w, cur_y + btn_h],
                    radius=8,
                    fill=bg,
                    outline=border,
                    width=1,
                )
                draw.text((cur_x + 12, cur_y + 7), act.label, font=self.font_body_bold, fill=fg)
            cur_x += btn_w + 8
        return cur_y + btn_h

    def _paint_component(
        self,
        draw: ImageDraw.ImageDraw,
        comp: UiComponent,
        x: int,
        y: int,
        w: int,
        *,
        paint: bool,
    ) -> int:
        if isinstance(comp, CardComponent):
            pad = 12
            inner_x = x + pad
            inner_w = max(80, w - 2 * pad)
            end_y = self._paint_card_contents(
                self._measure_draw, comp, inner_x, y + pad, inner_w, paint=False
            )
            box_bottom = end_y + pad
            if paint:
                draw.rounded_rectangle(
                    [x, y, x + w, box_bottom],
                    radius=10,
                    fill=PALETTE["card_inner"],
                    outline=PALETTE["border"],
                    width=1,
                )
                self._paint_card_contents(draw, comp, inner_x, y + pad, inner_w, paint=True)
            return box_bottom

        if isinstance(comp, SectionComponent):
            cur_y = y
            if comp.title:
                lh = _line_height(self.font_section, 13)
                if paint:
                    draw.text(
                        (x, cur_y),
                        comp.title.upper(),
                        font=self.font_section,
                        fill=PALETTE["muted"],
                    )
                cur_y += lh + 4
            return self._paint_components(draw, comp.children, x, cur_y, w, paint=paint)

        if isinstance(comp, TextComponent):
            font = self.font_mono if comp.monospace else self.font_body
            lh = _line_height(font, 13 if comp.monospace else 14)
            lines = _wrap_text(draw, comp.text, font, w)
            color = _TONE_COLORS.get(comp.tone, PALETTE["text"])
            if paint:
                for idx, line in enumerate(lines):
                    draw.text((x, y + idx * lh), line, font=font, fill=color)
            return y + max(lh, len(lines) * lh)

        if isinstance(comp, KvTableComponent):
            cur_y = y
            key_col_w = min(180, max(90, int(w * 0.34)))
            val_x = x + key_col_w + 12
            val_w = max(80, w - key_col_w - 12)
            lh = _line_height(self.font_body, 14)
            for idx, row in enumerate(comp.rows):
                k_lines = _wrap_text(draw, row.key, self.font_small, key_col_w)
                v_lines = _wrap_text(draw, row.value, self.font_body, val_w)
                row_h = max(len(k_lines) * _line_height(self.font_small, 12), len(v_lines) * lh, lh)
                if paint:
                    if idx > 0:
                        draw.line([(x, cur_y - 3), (x + w, cur_y - 3)], fill=PALETTE["border"])
                    for li, ln in enumerate(k_lines):
                        draw.text(
                            (x, cur_y + li * _line_height(self.font_small, 12) + 1),
                            ln,
                            font=self.font_small,
                            fill=PALETTE["muted"],
                        )
                    for li, ln in enumerate(v_lines):
                        draw.text(
                            (val_x, cur_y + li * lh),
                            ln,
                            font=self.font_body,
                            fill=PALETTE["text"],
                        )
                cur_y += row_h + 6
            return cur_y - (6 if comp.rows else 0)

        if isinstance(comp, ListComponent):
            cur_y = y
            lh = _line_height(self.font_body, 14)
            for idx, item in enumerate(comp.items):
                marker = f"{idx + 1}." if comp.ordered else "•"
                indent = 22 if comp.ordered else 16
                lines = _wrap_text(draw, item, self.font_body, max(60, w - indent))
                if paint:
                    draw.text((x, cur_y), marker, font=self.font_body_bold, fill=PALETTE["accent"])
                    for li, ln in enumerate(lines):
                        draw.text(
                            (x + indent, cur_y + li * lh),
                            ln,
                            font=self.font_body,
                            fill=PALETTE["text"],
                        )
                cur_y += max(lh, len(lines) * lh) + 4
            return cur_y - (4 if comp.items else 0)

        if isinstance(comp, ChoiceGroupComponent):
            cur_y = y
            lbl = f"{comp.label} *" if comp.required else comp.label
            lh_lbl = _line_height(self.font_body_bold, 14)
            if paint:
                draw.text((x, cur_y), lbl, font=self.font_body_bold, fill=PALETTE["text"])
            cur_y += lh_lbl + 4
            defaults = (
                set(comp.default)
                if isinstance(comp.default, list)
                else ({comp.default} if isinstance(comp.default, str) else set())
            )
            lh = _line_height(self.font_body, 14)
            for opt in comp.options:
                selected = opt.value in defaults
                if comp.multiple:
                    mark = "[x]" if selected else "[ ]"
                else:
                    mark = "(o)" if selected else "( )"
                if paint:
                    draw.text(
                        (x + 4, cur_y),
                        mark,
                        font=self.font_mono,
                        fill=PALETTE["accent"] if selected else PALETTE["muted"],
                    )
                    draw.text(
                        (x + 36, cur_y),
                        opt.label,
                        font=self.font_body,
                        fill=PALETTE["text"],
                    )
                cur_y += lh + 3
            return cur_y

        if isinstance(comp, TextInputComponent):
            cur_y = y
            lbl = f"{comp.label} *" if comp.required else comp.label
            lh_lbl = _line_height(self.font_body_bold, 14)
            if paint:
                draw.text((x, cur_y), lbl, font=self.font_body_bold, fill=PALETTE["text"])
            cur_y += lh_lbl + 4
            box_h = 54 if comp.multiline else 32
            if paint:
                draw.rounded_rectangle(
                    [x, cur_y, x + w, cur_y + box_h],
                    radius=6,
                    fill=PALETTE["bg"],
                    outline=PALETTE["border"],
                    width=1,
                )
                shown = comp.default or comp.placeholder or ""
                color = PALETTE["text"] if comp.default else PALETTE["muted"]
                if shown:
                    lines = _wrap_text(
                        draw,
                        shown,
                        self.font_body,
                        max(60, w - 16),
                        max_lines=2 if comp.multiline else 1,
                    )
                    lh = _line_height(self.font_body, 14)
                    for li, ln in enumerate(lines):
                        draw.text((x + 8, cur_y + 7 + li * lh), ln, font=self.font_body, fill=color)
            return cur_y + box_h

        if isinstance(comp, ToggleComponent):
            cur_y = y
            pill_w = 42
            pill_h = 22
            if paint:
                bg = "#163324" if comp.default else "#232938"
                border = PALETTE["ok"] if comp.default else PALETTE["border"]
                knob_x = x + pill_w - 18 if comp.default else x + 4
                draw.rounded_rectangle(
                    [x, cur_y + 1, x + pill_w, cur_y + 1 + pill_h],
                    radius=11,
                    fill=bg,
                    outline=border,
                    width=1,
                )
                draw.ellipse(
                    [knob_x, cur_y + 5, knob_x + 14, cur_y + 19],
                    fill=PALETTE["ok"] if comp.default else PALETTE["muted"],
                )
                draw.text(
                    (x + pill_w + 10, cur_y + 2),
                    comp.label,
                    font=self.font_body_bold,
                    fill=PALETTE["text"],
                )
            text_h = max(pill_h + 2, _line_height(self.font_body_bold, 14))
            cur_y += text_h
            if comp.description:
                desc_lines = _wrap_text(
                    draw, comp.description, self.font_small, max(60, w - pill_w - 10)
                )
                lh_s = _line_height(self.font_small, 12)
                if paint:
                    for li, ln in enumerate(desc_lines):
                        draw.text(
                            (x + pill_w + 10, cur_y + li * lh_s),
                            ln,
                            font=self.font_small,
                            fill=PALETTE["muted"],
                        )
                cur_y += len(desc_lines) * lh_s
            return cur_y

        if isinstance(comp, ActionBarComponent):
            return self._paint_actions(draw, comp.actions, x, y, w, paint=paint)

        if isinstance(comp, DividerComponent):
            if paint:
                draw.line([(x, y + 4), (x + w, y + 4)], fill=PALETTE["border"], width=1)
            return y + 9

        return y

    def _paint_card_contents(
        self,
        draw: ImageDraw.ImageDraw,
        card: CardComponent,
        x: int,
        y: int,
        w: int,
        *,
        paint: bool,
    ) -> int:
        cur_y = y
        if card.title:
            lh = _line_height(self.font_h2, 16)
            lines = _wrap_text(draw, card.title, self.font_h2, w)
            if paint:
                for idx, ln in enumerate(lines):
                    draw.text((x, cur_y + idx * lh), ln, font=self.font_h2, fill=PALETTE["text"])
            cur_y += len(lines) * lh + 2
        if card.subtitle:
            lh_s = _line_height(self.font_small, 12)
            lines = _wrap_text(draw, card.subtitle, self.font_small, w)
            if paint:
                for idx, ln in enumerate(lines):
                    draw.text(
                        (x, cur_y + idx * lh_s), ln, font=self.font_small, fill=PALETTE["muted"]
                    )
            cur_y += len(lines) * lh_s + 4
        if (card.title or card.subtitle) and card.children:
            cur_y += 4
        if card.children:
            cur_y = self._paint_components(draw, card.children, x, cur_y, w, paint=paint)
        return cur_y


def render_ui_surface_png(
    surface: UiSurface | dict[str, Any],
    *,
    width: int = 720,
) -> bytes:
    """Render a canonical UiSurface into a dark-theme PNG card (default 720px wide)."""
    parsed = parse_ui_surface(surface)
    painter = _SurfacePainter(width=width)
    return painter.render(parsed)


def render_status_pad_png(
    *,
    open_approvals: int,
    open_asks: int,
    unread_informs: int,
    active_sessions: int,
    inference_label: str,
    dnd_active: bool,
    active_mood_count: int = 0,
    active_mood_kinds: tuple[str, ...] | list[str] = (),
    width: int = 540,
) -> bytes:
    """Render a compact dark-theme GNOME status pad PNG card (default 540px wide)."""
    clean_mood_kinds = tuple(
        k
        for k in ("evening", "morning")
        if k in {str(x).strip().lower() for x in active_mood_kinds}
    )
    mood_count = max(0, int(active_mood_count), len(clean_mood_kinds))
    has_mood = mood_count > 0

    w = max(360, int(width))
    h = 218 if has_mood else 186
    img = Image.new("RGB", (w, h), PALETTE["bg"])
    draw = ImageDraw.Draw(img)

    font_title = load_font(16, bold=True)
    font_pill = load_font(11, bold=True)
    font_num = load_font(22, bold=True)
    font_lbl = load_font(11)
    font_foot = load_font(12)

    pad = 14
    draw.rounded_rectangle(
        [pad, pad, w - pad, h - pad],
        radius=12,
        fill=PALETTE["card"],
        outline=PALETTE["border"],
        width=1,
    )

    inner_x = pad + 14
    inner_right = w - pad - 14
    top_y = pad + 12

    draw.text((inner_x, top_y), "MyPAI Status", font=font_title, fill=PALETTE["text"])

    # Right-aligned status pills: DND + inference
    dnd_text = "DND ON" if dnd_active else "ACTIVE"
    dnd_tone = "warn" if dnd_active else "ok"
    dnd_fg = _TONE_COLORS[dnd_tone]
    dnd_bg = _BADGE_BG_COLORS[dnd_tone]
    dnd_w = int(_text_width(draw, dnd_text, font_pill)) + 16
    dnd_x0 = inner_right - dnd_w
    draw.rounded_rectangle(
        [dnd_x0, top_y, inner_right, top_y + 22],
        radius=11,
        fill=dnd_bg,
        outline=dnd_fg,
        width=1,
    )
    draw.text((dnd_x0 + 8, top_y + 4), dnd_text, font=font_pill, fill=dnd_fg)

    inf_text = (inference_label.strip() or "local")[:24]
    inf_w = int(_text_width(draw, inf_text, font_pill)) + 16
    inf_x1 = dnd_x0 - 8
    inf_x0 = inf_x1 - inf_w
    if inf_x0 > inner_x + 120:
        draw.rounded_rectangle(
            [inf_x0, top_y, inf_x1, top_y + 22],
            radius=11,
            fill=_BADGE_BG_COLORS["accent"],
            outline=PALETTE["accent"],
            width=1,
        )
        draw.text((inf_x0 + 8, top_y + 4), inf_text, font=font_pill, fill=PALETTE["accent"])

    # 4 metric tiles across the middle
    tiles: list[tuple[str, int, str]] = [
        ("Approvals", open_approvals, PALETTE["warn"] if open_approvals > 0 else PALETTE["ok"]),
        ("Asks", open_asks, PALETTE["accent"] if open_asks > 0 else PALETTE["muted"]),
        ("Informs", unread_informs, PALETTE["accent"] if unread_informs > 0 else PALETTE["muted"]),
        ("Sessions", active_sessions, PALETTE["ok"] if active_sessions > 0 else PALETTE["muted"]),
    ]
    tile_top = top_y + 34
    tile_h = 68
    tile_gap = 8
    avail_w = inner_right - inner_x
    tile_w = (avail_w - tile_gap * (len(tiles) - 1)) // len(tiles)

    for idx, (label, count, color) in enumerate(tiles):
        tx0 = inner_x + idx * (tile_w + tile_gap)
        tx1 = tx0 + tile_w
        draw.rounded_rectangle(
            [tx0, tile_top, tx1, tile_top + tile_h],
            radius=8,
            fill=PALETTE["card_inner"],
            outline=color if count > 0 else PALETTE["border"],
            width=1,
        )
        num_str = str(max(0, int(count)))
        nw = _text_width(draw, num_str, font_num)
        draw.text(
            (tx0 + (tile_w - nw) / 2, tile_top + 10),
            num_str,
            font=font_num,
            fill=color,
        )
        lw = _text_width(draw, label, font_lbl)
        draw.text(
            (tx0 + (tile_w - lw) / 2, tile_top + 44),
            label,
            font=font_lbl,
            fill=PALETTE["muted"],
        )

    # Optional strictly non-PII active Mood Review badge row
    foot_y = tile_top + tile_h + 14
    if has_mood:
        mood_label = (
            f"MOOD: {mood_count} ACTIVE ({', '.join(clean_mood_kinds).upper()})"
            if clean_mood_kinds
            else f"MOOD: {mood_count} ACTIVE"
        )
        pill_h = 24
        pill_w = min(avail_w, int(_text_width(draw, mood_label, font_pill)) + 20)
        draw.rounded_rectangle(
            [inner_x, foot_y - 2, inner_x + pill_w, foot_y - 2 + pill_h],
            radius=12,
            fill=_BADGE_BG_COLORS["accent"],
            outline=PALETTE["accent"],
            width=1,
        )
        draw.text((inner_x + 10, foot_y + 3), mood_label, font=font_pill, fill=PALETTE["accent"])
        foot_y += pill_h + 10

    # Compact footer summary
    attention = open_approvals + open_asks
    if attention > 0:
        footer = f"{attention} item(s) awaiting attention · {unread_informs} unread"
        foot_color = PALETTE["warn"]
    elif unread_informs > 0:
        footer = f"No blocking requests · {unread_informs} unread"
        foot_color = PALETTE["text"]
    else:
        footer = f"All clear · {active_sessions} active session(s) · {inf_text}"
        foot_color = PALETTE["muted"]
    draw.text((inner_x, foot_y), footer, font=font_foot, fill=foot_color)

    return _encode_png(img)


def render_link_preview_png(
    *,
    title: str,
    url: str,
    description: str | None = None,
    width: int = 540,
) -> bytes:
    """Render a compact dark-theme link preview PNG card (default 540px wide)."""
    w = max(320, int(width))
    pad = 14
    inner_x = pad + 18
    inner_w = w - pad - 14 - inner_x

    font_host = load_font(11, bold=True)
    font_title = load_font(16, bold=True)
    font_desc = load_font(13)
    font_url = load_font(12, monospace=True)

    probe_img = Image.new("RGB", (1, 1), PALETTE["bg"])
    probe_draw = ImageDraw.Draw(probe_img)

    parsed_url = urlparse(url.strip())
    host = parsed_url.netloc or parsed_url.path[:32] or "link"

    title_lines = _wrap_text(
        probe_draw, title.strip() or url.strip(), font_title, inner_w, max_lines=2
    )
    desc_lines = (
        _wrap_text(probe_draw, description.strip(), font_desc, inner_w, max_lines=3)
        if description and description.strip()
        else []
    )
    url_lines = _wrap_text(probe_draw, url.strip(), font_url, inner_w, max_lines=1)

    lh_title = _line_height(font_title, 16)
    lh_desc = _line_height(font_desc, 13)
    lh_url = _line_height(font_url, 12)

    content_h = 24  # host pill
    content_h += 8 + len(title_lines) * lh_title
    if desc_lines:
        content_h += 6 + len(desc_lines) * lh_desc
    content_h += 10 + max(lh_url, len(url_lines) * lh_url)

    h = pad + 14 + content_h + 14 + pad
    img = Image.new("RGB", (w, h), PALETTE["bg"])
    draw = ImageDraw.Draw(img)

    draw.rounded_rectangle(
        [pad, pad, w - pad, h - pad],
        radius=12,
        fill=PALETTE["card"],
        outline=PALETTE["border"],
        width=1,
    )
    # Left accent stripe
    draw.rounded_rectangle(
        [pad + 1, pad + 10, pad + 5, h - pad - 10],
        radius=2,
        fill=PALETTE["accent"],
    )

    cur_y = pad + 14
    host_w = int(_text_width(draw, host, font_host)) + 16
    draw.rounded_rectangle(
        [inner_x, cur_y, inner_x + host_w, cur_y + 22],
        radius=11,
        fill=_BADGE_BG_COLORS["accent"],
        outline=PALETTE["accent"],
        width=1,
    )
    draw.text((inner_x + 8, cur_y + 4), host, font=font_host, fill=PALETTE["accent"])
    cur_y += 30

    for line in title_lines:
        draw.text((inner_x, cur_y), line, font=font_title, fill=PALETTE["text"])
        cur_y += lh_title

    if desc_lines:
        cur_y += 6
        for line in desc_lines:
            draw.text((inner_x, cur_y), line, font=font_desc, fill=PALETTE["muted"])
            cur_y += lh_desc

    cur_y += 10
    for line in url_lines:
        draw.text((inner_x, cur_y), line, font=font_url, fill=PALETTE["accent"])
        cur_y += lh_url

    return _encode_png(img)
