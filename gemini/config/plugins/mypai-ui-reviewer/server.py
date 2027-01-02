"""Dev-only Antigravity ``aux_pane`` MCP App server for visual UI wish annotation -> Work Board ``ideas``.

SECURITY INVARIANTS:
- ZERO ``frameDomains`` and ZERO iframe embedding of ``:22085/ui`` — live URLs open
  strictly via Antigravity's native ``com.google.antigravity/toggle-aux-pane``
  ``browserView`` tab (preserving ``X-Frame-Options: DENY`` and ``frame-ancestors 'none'``).
- Plugin-local scratchpad root is strictly contained with ``realpath()`` traversal rejection,
  ``0700``/``0600`` modes, and PNG header/size validation.
- Uses canonical ``mypai.privacy.contains_private_path_cue`` to refuse private LifeOS path cues
  in titles, notes, routes, and annotation labels.
- Promotes wishes directly into ``non_private`` Work Board ``ideas`` (``WK-*``) with
  ``metadata.origin="ui_wish"`` / ``metadata.source="ui_wish"``.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import fcntl
import io
import json
import math
import os
import re
import tempfile
from collections.abc import Generator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
import mcp.types as mcp_types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image, ImageDraw, ImageFont
from pydantic import BaseModel, Field, field_validator, model_validator

from mypai.defaults import resolve_gateway_token, resolve_gateway_url
from mypai.ids import (
    PREFIX_WORK_CARD,
    format_ambiguous_handle_error,
    is_valid_entity_id,
    new_work_card_id,
    resolve_handle,
    short_handle,
)
from mypai.privacy import contains_private_path_cue

APP_URI = "ui://mypai-ui-reviewer/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
ANNOTATED_IMAGE_URI_TEMPLATE = "ui://mypai-ui-reviewer/wishes/{wish_id}/annotated.png"

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MiB

ReviewSource = Literal["gtk4", "tray", "voice", "reviewer", "cli"]
ReviewSurface = Literal["webui", "router-ui", "gtk4", "tray", "desktop", "other"]
ReviewTheme = Literal["light", "dark", "unknown"]
ReviewStatus = Literal["open", "sent", "promoted"]
AnnotationKind = Literal["rect", "arrow"]

_IMAGE_REL_RE = re.compile(
    r"^images/WK-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.png$",
    re.IGNORECASE,
)

# Strictly zero frameDomains / connectDomains / proxy headers
APP_RESOURCE_META: dict[str, Any] = {
    "ui": {
        "prefersBorder": False,
    }
}

PANE_ENTRYPOINT_META: dict[str, Any] = {
    "ui": {"resourceUri": APP_URI},
    "com.google.antigravity/ui": {
        "entrypoints": [
            {
                "type": "aux_pane",
                "title": "MyPAI UI Reviewer",
                "hideFloatingComposer": True,
            }
        ]
    },
}

APP_ONLY_META: dict[str, Any] = {
    "ui": {
        "visibility": ["app"],
    }
}

DEFAULT_BROWSER_TARGETS: tuple[dict[str, str], ...] = (
    {"id": "gateway", "label": ":22085/ui", "url": "http://127.0.0.1:22085/ui"},
    {"id": "router", "label": ":21080/ui", "url": "http://127.0.0.1:21080/ui"},
    {"id": "vite", "label": ":5173/ui", "url": "http://127.0.0.1:5173/ui"},
)

_RECT_STROKE = (244, 63, 94, 245)
_RECT_FILL = (244, 63, 94, 34)
_ARROW_COLOR = (245, 158, 11, 245)
_TEXT_WHITE = (255, 255, 255, 255)
_LABEL_BG = (15, 23, 42, 224)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def validate_png_bytes(data: bytes) -> bytes:
    """Validate that *data* is a non-empty PNG payload within the size limit."""
    if not data:
        raise ValueError("PNG image payload is empty")
    if len(data) > MAX_IMAGE_BYTES:
        raise ValueError(f"PNG image exceeds max size ({len(data)} > {MAX_IMAGE_BYTES} bytes)")
    if not data.startswith(PNG_MAGIC):
        raise ValueError("Image must be a valid PNG file (missing PNG magic header)")
    return data


def _default_scratch_dir() -> Path:
    raw = (os.environ.get("MYPAI_UI_REVIEWER_DIR") or "").strip()
    if raw:
        return Path(raw).expanduser()
    xdg_cache = (os.environ.get("XDG_CACHE_HOME") or "").strip()
    base = Path(xdg_cache).expanduser() if xdg_cache else Path.home() / ".cache"
    return base / "mypai-ui-reviewer"


class ReviewAnnotation(BaseModel):
    """Normalized ``0..1`` rectangle or arrow callout drawn over a wish screenshot."""

    kind: AnnotationKind
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    w: float = Field(ge=-1.0, le=1.0)
    h: float = Field(ge=-1.0, le=1.0)
    label: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _validate_bounds(self) -> ReviewAnnotation:
        if self.kind == "rect" and (self.w < 0.0 or self.h < 0.0):
            raise ValueError("Rectangle annotations require non-negative width and height (0..1)")
        return self


class ReviewDraftItem(BaseModel):
    """One plugin-local visual UI wish draft staged for annotation & Work Board promotion."""

    id: str = Field(default_factory=new_work_card_id)
    created_at: str = Field(default_factory=_utc_now_iso)
    source: ReviewSource = "reviewer"
    surface: ReviewSurface = "webui"
    route: str | None = Field(default=None, max_length=512)
    theme: ReviewTheme = "unknown"
    title: str = Field(min_length=1, max_length=240)
    note: str = Field(default="", max_length=8000)
    image_path: str | None = None
    annotations: list[ReviewAnnotation] = Field(default_factory=list)
    status: ReviewStatus = "open"
    board_card_id: str | None = Field(default=None, max_length=64)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not is_valid_entity_id(cleaned, prefix=PREFIX_WORK_CARD):
            raise ValueError(f"Invalid draft ID {value!r} (expected WK-<uuidv7>)")
        return cleaned

    @field_validator("title")
    @classmethod
    def _clean_title(cls, value: str) -> str:
        cleaned = " ".join(value.split())
        if not cleaned:
            raise ValueError("title must not be empty")
        return cleaned

    @field_validator("image_path")
    @classmethod
    def _validate_image_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned:
            return None
        if not _IMAGE_REL_RE.match(cleaned):
            raise ValueError(
                f"Invalid image_path {value!r} (expected relative 'images/WK-<uuid>.png')"
            )
        return cleaned


class _DraftStoreModel(BaseModel):
    schema_version: int = 2
    items: list[ReviewDraftItem] = Field(default_factory=list)


ReviewAnnotation.model_rebuild()
ReviewDraftItem.model_rebuild()
_DraftStoreModel.model_rebuild()


class ReviewDraftStore:
    """Self-contained dev-plugin scratchpad backing Work Board ``ideas`` UI wish drafting."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = (root or _default_scratch_dir()).expanduser()

    @property
    def root(self) -> Path:
        return self._root

    @property
    def items_path(self) -> Path:
        return self._root / "drafts.json"

    @property
    def images_dir(self) -> Path:
        return self._root / "images"

    @property
    def lock_path(self) -> Path:
        return self._root / ".lock"

    def _ensure_dirs(self) -> None:
        self._root.mkdir(parents=True, exist_ok=True)
        os.chmod(self._root, 0o700)
        self.images_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.images_dir, 0o700)

    def _assert_contained(self, candidate: Path) -> Path:
        self._ensure_dirs()
        real_root = Path(os.path.realpath(self._root))
        real_candidate = Path(os.path.realpath(candidate))
        try:
            real_candidate.relative_to(real_root)
        except ValueError as exc:
            raise ValueError(f"Path escapes reviewer root {real_root}: {candidate}") from exc
        return real_candidate

    @contextlib.contextmanager
    def _locked(self, *, exclusive: bool = True) -> Generator[None]:
        self._ensure_dirs()
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o600)
        os.chmod(self.lock_path, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _read_unlocked(self) -> _DraftStoreModel:
        if not self.items_path.exists():
            return _DraftStoreModel()
        self._assert_contained(self.items_path)
        raw = self.items_path.read_text(encoding="utf-8")
        if not raw.strip():
            return _DraftStoreModel()
        return _DraftStoreModel.model_validate_json(raw)

    def _write_bytes_atomic(self, target: Path, payload: bytes) -> None:
        self._ensure_dirs()
        if target.is_symlink():
            raise ValueError(f"Refusing to write through symlink: {target}")
        self._assert_contained(target.parent)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            os.chmod(tmp_path, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, target)
            os.chmod(target, 0o600)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise

    def _write_unlocked(self, store: _DraftStoreModel) -> None:
        payload = (json.dumps(store.model_dump(mode="json"), indent=2) + "\n").encode("utf-8")
        self._write_bytes_atomic(self.items_path, payload)

    def _resolve_index_unlocked(self, store: _DraftStoreModel, handle: str) -> int:
        ids = [item.id for item in store.items]
        resolved, matches = resolve_handle(handle, ids, prefix=PREFIX_WORK_CARD)
        if resolved is None:
            if matches:
                raise ValueError(format_ambiguous_handle_error(handle, matches))
            raise KeyError(f"Review draft not found: {handle!r}")
        for idx, item in enumerate(store.items):
            if item.id == resolved:
                return idx
        raise KeyError(f"Review draft not found: {handle!r}")

    def resolve_image_path(self, item: ReviewDraftItem) -> Path | None:
        if not item.image_path:
            return None
        candidate = self._root / item.image_path
        real_images = Path(os.path.realpath(self.images_dir))
        real_candidate = self._assert_contained(candidate)
        try:
            real_candidate.relative_to(real_images)
        except ValueError as exc:
            raise ValueError(f"Image path escapes images/ directory: {item.image_path!r}") from exc
        if not real_candidate.is_file():
            return None
        return real_candidate

    def list_items(self, *, status: ReviewStatus | None = None) -> list[ReviewDraftItem]:
        with self._locked(exclusive=False):
            store = self._read_unlocked()
        if status is None:
            return list(store.items)
        return [item for item in store.items if item.status == status]

    def get_item(self, handle: str) -> ReviewDraftItem:
        with self._locked(exclusive=False):
            store = self._read_unlocked()
            idx = self._resolve_index_unlocked(store, handle)
            return store.items[idx]

    def add_item(
        self,
        *,
        title: str,
        note: str = "",
        source: ReviewSource = "reviewer",
        surface: ReviewSurface = "webui",
        route: str | None = None,
        theme: ReviewTheme = "unknown",
        image_bytes: bytes | None = None,
        annotations: list[ReviewAnnotation] | None = None,
    ) -> ReviewDraftItem:
        _assert_no_private_cues(title, note, route, *(a.label for a in (annotations or [])))
        if image_bytes is not None:
            validate_png_bytes(image_bytes)
        item_id = new_work_card_id()
        rel_image: str | None = None
        with self._locked(exclusive=True):
            store = self._read_unlocked()
            if image_bytes is not None:
                rel_image = f"images/{item_id}.png"
                self._write_bytes_atomic(self._root / rel_image, image_bytes)
            item = ReviewDraftItem(
                id=item_id,
                source=source,
                surface=surface,
                route=route,
                theme=theme,
                title=title,
                note=note,
                image_path=rel_image,
                annotations=list(annotations or []),
                status="open",
            )
            store.items.append(item)
            self._write_unlocked(store)
        return item

    def annotate_item(
        self,
        handle: str,
        *,
        annotations: list[ReviewAnnotation] | None = None,
        title: str | None = None,
        note: str | None = None,
        route: str | None = None,
        surface: ReviewSurface | None = None,
        theme: ReviewTheme | None = None,
        status: ReviewStatus | None = None,
        board_card_id: str | None = None,
    ) -> ReviewDraftItem:
        with self._locked(exclusive=True):
            store = self._read_unlocked()
            idx = self._resolve_index_unlocked(store, handle)
            current = store.items[idx]
            updates: dict[str, Any] = {}
            if annotations is not None:
                updates["annotations"] = list(annotations)
            if title is not None:
                updates["title"] = title
            if note is not None:
                updates["note"] = note
            if route is not None:
                updates["route"] = route or None
            if surface is not None:
                updates["surface"] = surface
            if theme is not None:
                updates["theme"] = theme
            if status is not None:
                updates["status"] = status
            if board_card_id is not None:
                updates["board_card_id"] = board_card_id or None
            updated = current.model_copy(update=updates)
            validated = ReviewDraftItem.model_validate(updated.model_dump())
            _assert_no_private_cues(
                validated.title,
                validated.note,
                validated.route,
                *(a.label for a in validated.annotations),
            )
            store.items[idx] = validated
            self._write_unlocked(store)
            return validated

    def delete_item(self, handle: str) -> ReviewDraftItem:
        with self._locked(exclusive=True):
            store = self._read_unlocked()
            idx = self._resolve_index_unlocked(store, handle)
            removed = store.items.pop(idx)
            self._write_unlocked(store)
            img = self.resolve_image_path(removed)
            if img is not None:
                with contextlib.suppress(OSError):
                    img.unlink()
            return removed

    def clear_items(
        self,
        *,
        status: Literal["resolved", "sent", "promoted", "all"] = "resolved",
    ) -> list[str]:
        with self._locked(exclusive=True):
            store = self._read_unlocked()
            if status == "all":
                to_remove = list(store.items)
                kept: list[ReviewDraftItem] = []
            elif status == "resolved":
                to_remove = [it for it in store.items if it.status in ("sent", "promoted")]
                kept = [it for it in store.items if it.status not in ("sent", "promoted")]
            else:
                to_remove = [it for it in store.items if it.status == status]
                kept = [it for it in store.items if it.status != status]
            removed_ids = [it.id for it in to_remove]
            if removed_ids:
                store.items = kept
                self._write_unlocked(store)
                for item in to_remove:
                    img = self.resolve_image_path(item)
                    if img is not None:
                        with contextlib.suppress(OSError):
                            img.unlink()
            return removed_ids

    def promote_item(
        self,
        handle: str,
        *,
        gateway_url: str | None = None,
        bearer_token: str | None = None,
        priority: int = 100,
        timeout_seconds: float = 15.0,
    ) -> tuple[ReviewDraftItem, dict[str, Any]]:
        """Promote a draft UI wish into a ``non_private`` Work Board ``ideas`` card (``WK-*``)."""
        item = self.get_item(handle)
        _assert_no_private_cues(
            item.title,
            item.note,
            item.route,
            *(a.label for a in item.annotations),
        )
        body_parts: list[str] = []
        if item.note:
            body_parts.append(item.note.strip())
        meta_lines = [
            f"- Source: `ui_wish` (`{item.source}`) · Surface: `{item.surface}` · Theme: `{item.theme}`",
        ]
        if item.route:
            meta_lines.append(f"- Route: `{item.route}`")
        if item.image_path:
            meta_lines.append(f"- Screenshot: `{item.image_path}`")
        if item.annotations:
            meta_lines.append(f"- Annotations: {len(item.annotations)}")
        body_parts.append("\n".join(meta_lines))

        payload: dict[str, Any] = {
            "title": item.title,
            "description": "\n\n".join(body_parts),
            "status": "ideas",
            "priority": priority,
            "privacy_scope": "non_private",
            "source": "principal",
            "metadata": {
                "origin": "ui_wish",
                "source": "ui_wish",
                "wish_source": "ui_wish",
                "surface": item.surface,
                "route": item.route,
                "theme": item.theme,
            },
        }
        url = f"{resolve_gateway_url(gateway_url)}/v1/board/cards"
        token = (bearer_token if bearer_token is not None else resolve_gateway_token()).strip()
        headers: dict[str, str] = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"

        with httpx.Client(timeout=timeout_seconds) as client:
            resp = client.post(url, json=payload, headers=headers)
            resp.raise_for_status()
            data = resp.json()

        card = data.get("card") if isinstance(data, dict) else None
        card_id = (
            str(card.get("id") or "")
            if isinstance(card, dict)
            else str(data.get("id") or "")
            if isinstance(data, dict)
            else ""
        ).strip()
        if not card_id:
            raise RuntimeError(f"Gateway did not return a card id: {data!r}")

        updated = self.annotate_item(item.id, status="promoted", board_card_id=card_id)
        return updated, data if isinstance(data, dict) else {"id": card_id}


def _assert_no_private_cues(*values: str | None) -> None:
    for val in values:
        if contains_private_path_cue(val):
            raise ValueError(
                "Refusing private LifeOS path cue in UI wish "
                "(delegate private LifeOS/PIM items locally instead)"
            )


def _default_app_html_path() -> Path:
    override = os.environ.get("MYPAI_UI_REVIEWER_HTML", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent / "assets" / "app.html"


def _annotated_dir(store: ReviewDraftStore) -> Path:
    ann_dir = store.root / "annotated"
    store.root.mkdir(parents=True, exist_ok=True)
    os.chmod(store.root, 0o700)
    ann_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ann_dir, 0o700)
    return ann_dir


def _assert_annotated_contained(store: ReviewDraftStore, target: Path) -> Path:
    real_root = Path(os.path.realpath(store.root))
    real_ann = Path(os.path.realpath(_annotated_dir(store)))
    real_target = Path(os.path.realpath(target))
    try:
        real_target.relative_to(real_ann)
        real_target.relative_to(real_root)
    except ValueError as exc:
        raise ValueError(f"Annotated PNG path escapes reviewer root {real_root}: {target}") from exc
    return real_target


def _write_png_atomic(store: ReviewDraftStore, target: Path, payload: bytes) -> Path:
    validate_png_bytes(payload)
    if target.is_symlink():
        raise ValueError(f"Refusing to write annotated PNG through symlink: {target}")
    _assert_annotated_contained(store, target)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=str(target.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        os.chmod(target, 0o600)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return _assert_annotated_contained(store, target)


def _remove_annotated_png(store: ReviewDraftStore, item_id: str) -> None:
    ann_dir = store.root / "annotated"
    if not ann_dir.is_dir():
        return
    target = ann_dir / f"{item_id}.png"
    with contextlib.suppress(ValueError, OSError):
        real_target = _assert_annotated_contained(store, target)
        if real_target.is_file():
            real_target.unlink()


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def render_annotated_png(store: ReviewDraftStore, item: ReviewDraftItem) -> Path | None:
    """Render a flattened PNG baking drawn rect/arrow callouts + badges inside ``store.root/annotated/``."""
    src_path = store.resolve_image_path(item)
    if src_path is None:
        return None

    ann_dir = _annotated_dir(store)
    target = ann_dir / f"{item.id}.png"

    with Image.open(src_path) as opened:
        base = opened.convert("RGBA")

    width, height = base.size
    if item.annotations:
        overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        scale = max(1.0, min(width, height) / 560.0)
        stroke_w = max(2, int(round(3.0 * scale)))
        badge_r = max(10, int(round(12.0 * scale)))
        font = ImageFont.load_default()

        for idx, ann in enumerate(item.annotations, start=1):
            label_num = str(idx)
            if ann.kind == "rect":
                x1 = int(round(_clamp(ann.x, 0.0, 1.0) * width))
                y1 = int(round(_clamp(ann.y, 0.0, 1.0) * height))
                x2 = int(round(_clamp(ann.x + ann.w, 0.0, 1.0) * width))
                y2 = int(round(_clamp(ann.y + ann.h, 0.0, 1.0) * height))
                left, right = min(x1, x2), max(x1, x2)
                top, bottom = min(y1, y2), max(y1, y2)
                if right - left < 2:
                    right = min(width - 1, left + 2)
                if bottom - top < 2:
                    bottom = min(height - 1, top + 2)
                draw.rectangle(
                    [left, top, right, bottom],
                    fill=_RECT_FILL,
                    outline=_RECT_STROKE,
                    width=stroke_w,
                )
                bx = int(_clamp(float(left), float(badge_r), float(max(badge_r, width - badge_r))))
                by = int(_clamp(float(top), float(badge_r), float(max(badge_r, height - badge_r))))
                badge_color = _RECT_STROKE
            else:
                x1 = _clamp(ann.x, 0.0, 1.0) * width
                y1 = _clamp(ann.y, 0.0, 1.0) * height
                x2 = _clamp(ann.x + ann.w, 0.0, 1.0) * width
                y2 = _clamp(ann.y + ann.h, 0.0, 1.0) * height
                draw.line([(x1, y1), (x2, y2)], fill=_ARROW_COLOR, width=stroke_w)
                angle = math.atan2(y2 - y1, x2 - x1)
                head_len = max(10.0, 14.0 * scale)
                head_spread = math.pi / 6.5
                p1 = (
                    x2 - head_len * math.cos(angle - head_spread),
                    y2 - head_len * math.sin(angle - head_spread),
                )
                p2 = (
                    x2 - head_len * math.cos(angle + head_spread),
                    y2 - head_len * math.sin(angle + head_spread),
                )
                draw.polygon([(x2, y2), p1, p2], fill=_ARROW_COLOR)
                bx = int(_clamp(x1, float(badge_r), float(max(badge_r, width - badge_r))))
                by = int(_clamp(y1, float(badge_r), float(max(badge_r, height - badge_r))))
                badge_color = _ARROW_COLOR

            draw.ellipse(
                [bx - badge_r, by - badge_r, bx + badge_r, by + badge_r],
                fill=badge_color,
                outline=_TEXT_WHITE,
                width=max(1, int(round(1.5 * scale))),
            )
            num_bbox = draw.textbbox((0, 0), label_num, font=font)
            nw = num_bbox[2] - num_bbox[0]
            nh = num_bbox[3] - num_bbox[1]
            draw.text((bx - nw / 2.0, by - nh / 2.0 - 1.0), label_num, fill=_TEXT_WHITE, font=font)

            clean_label = " ".join(ann.label.split())[:80]
            if clean_label:
                lb = draw.textbbox((0, 0), clean_label, font=font)
                lw = lb[2] - lb[0]
                lh = lb[3] - lb[1]
                pad_x = 6
                pad_y = 3
                pill_x = int(
                    _clamp(
                        float(bx + badge_r + 4),
                        4.0,
                        float(max(4, width - lw - pad_x * 2 - 4)),
                    )
                )
                pill_y = int(
                    _clamp(
                        float(by - (lh + pad_y * 2) / 2.0),
                        4.0,
                        float(max(4, height - lh - pad_y * 2 - 4)),
                    )
                )
                draw.rounded_rectangle(
                    [pill_x, pill_y, pill_x + lw + pad_x * 2, pill_y + lh + pad_y * 2],
                    radius=5,
                    fill=_LABEL_BG,
                    outline=badge_color,
                    width=1,
                )
                draw.text(
                    (pill_x + pad_x, pill_y + pad_y), clean_label, fill=_TEXT_WHITE, font=font
                )

        base = Image.alpha_composite(base, overlay)

    buf = io.BytesIO()
    base.save(buf, format="PNG")
    return _write_png_atomic(store, target, buf.getvalue())


def _serialize_item(item: ReviewDraftItem) -> dict[str, Any]:
    data = item.model_dump(mode="json")
    data["short_id"] = short_handle(item.id)
    data["has_image"] = bool(item.image_path)
    data["annotated_resource_uri"] = (
        f"ui://mypai-ui-reviewer/wishes/{item.id}/annotated.png" if item.image_path else None
    )
    return data


def _check_no_private_cues(*values: str | None) -> None:
    try:
        _assert_no_private_cues(*values)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def _decode_png_base64(raw: str) -> bytes:
    cleaned = raw.strip()
    if cleaned.lower().startswith("data:"):
        comma = cleaned.find(",")
        if comma < 0:
            raise ToolError("Malformed data URL for PNG image")
        header = cleaned[:comma].lower()
        if "image/png" not in header:
            raise ToolError("Only PNG images (image/png) are accepted")
        cleaned = cleaned[comma + 1 :].strip()
    if len(cleaned) > int(MAX_IMAGE_BYTES * 1.45):
        raise ToolError(f"PNG base64 payload exceeds max size ({MAX_IMAGE_BYTES} bytes)")
    try:
        decoded = base64.b64decode(cleaned, validate=True)
    except Exception as exc:
        raise ToolError(f"Invalid base64 PNG payload: {exc}") from exc
    try:
        return validate_png_bytes(decoded)
    except ValueError as exc:
        raise ToolError(str(exc)) from exc


def format_batch_markdown(
    items: list[ReviewDraftItem],
    annotated_paths: dict[str, Path],
) -> str:
    """Format selected UI wishes into clean structured Markdown for chat / model context."""
    lines: list[str] = [
        f"## MyPAI UI Feedback Batch ({len(items)} item{'s' if len(items) != 1 else ''})",
        "",
    ]
    for idx, item in enumerate(items, start=1):
        handle = short_handle(item.id)
        meta_parts = [f"source=`{item.source}`", f"surface=`{item.surface}`"]
        if item.route:
            meta_parts.append(f"route=`{item.route}`")
        if item.theme != "unknown":
            meta_parts.append(f"theme=`{item.theme}`")
        lines.append(f"### {idx}. {item.title} (`{handle}`)")
        lines.append(f"- Metadata: {' · '.join(meta_parts)}")
        if item.note.strip():
            lines.append(f"- Note: {item.note.strip()}")
        if item.annotations:
            lines.append("- Callouts (normalized 0..1):")
            for a_idx, ann in enumerate(item.annotations, start=1):
                lbl = f" — {ann.label.strip()}" if ann.label.strip() else ""
                lines.append(
                    f"  {a_idx}. `[{ann.kind}]` "
                    f"(x={ann.x:.3f}, y={ann.y:.3f}, w={ann.w:.3f}, h={ann.h:.3f}){lbl}"
                )
        ann_path = annotated_paths.get(item.id)
        if ann_path is not None:
            lines.append(
                f"- Annotated screenshot: `{ann_path}` "
                f"(`ui://mypai-ui-reviewer/wishes/{item.id}/annotated.png`)"
            )
        lines.append("")
    return "\n".join(lines).strip()


def build_context_pills(
    items: list[ReviewDraftItem],
    markdown: str,
    annotated_paths: dict[str, Path],
) -> list[dict[str, Any]]:
    """Build ``app.updateModelContext()`` content blocks (labelled text + PNG ``resource_link``s)."""
    pills: list[dict[str, Any]] = [
        {
            "type": "text",
            "text": markdown,
            "_meta": {
                "com.google.antigravity/ui": {
                    "label": f"UI Wishes ({len(items)})",
                }
            },
        }
    ]
    for item in items:
        if item.id in annotated_paths:
            handle = short_handle(item.id)
            title_snip = item.title[:56]
            pills.append(
                {
                    "type": "resource_link",
                    "uri": f"ui://mypai-ui-reviewer/wishes/{item.id}/annotated.png",
                    "name": f"{handle}.png",
                    "title": f"{handle}: {title_snip}",
                    "mimeType": "image/png",
                }
            )
    return pills


def create_reviewer_server(
    *,
    store: ReviewDraftStore | None = None,
    html_path: Path | None = None,
    gateway_url: str | None = None,
    bearer_token: str | None = None,
) -> MCPServer:
    """Create the ``mypai-ui-reviewer`` MCPServer with ``aux_pane`` entrypoint & app-only tools."""
    draft_store = store or ReviewDraftStore()
    ui_html_path = html_path or _default_app_html_path()
    mcp = MCPServer("mypai-ui-reviewer")

    @mcp.resource(
        APP_URI,
        name="MyPAI UI Reviewer App",
        description="Single-file MCP App UI for annotating UI wishes and promoting them to Work Board ideas (WK-*).",
        mime_type=APP_MIME_TYPE,
        meta=APP_RESOURCE_META,
    )
    def app_html_resource() -> str:
        if not ui_html_path.is_file():
            raise FileNotFoundError(f"Bundled UI reviewer HTML not found: {ui_html_path}")
        return ui_html_path.read_text(encoding="utf-8")

    @mcp.resource(
        ANNOTATED_IMAGE_URI_TEMPLATE,
        name="Annotated UI Wish PNG",
        description="Flattened PNG screenshot with numbered callout overlays baked in.",
        mime_type="image/png",
    )
    def wish_annotated_png_resource(wish_id: str) -> bytes:
        try:
            item = draft_store.get_item(wish_id)
        except (KeyError, ValueError) as exc:
            raise FileNotFoundError(str(exc)) from exc
        ann_path = render_annotated_png(draft_store, item)
        if ann_path is None or not ann_path.is_file():
            raise FileNotFoundError(f"Wish {item.id} has no screenshot image")
        return ann_path.read_bytes()

    @mcp.tool(
        name="open_ui_reviewer",
        title="MyPAI UI Reviewer",
        description=(
            "Open the MyPAI UI Reviewer side pane showing staged UI wish drafts "
            "ready for annotation and promotion to Work Board ideas (WK-*)."
        ),
        meta=PANE_ENTRYPOINT_META,
    )
    def open_ui_reviewer(
        status: Literal["all", "open", "sent", "promoted"] | None = None,
        selected_id: str | None = None,
    ) -> mcp_types.CallToolResult:
        filter_status = None if status in (None, "all") else status
        items = draft_store.list_items(status=filter_status)
        open_count = sum(1 for it in draft_store.list_items() if it.status == "open")
        serialized = [_serialize_item(it) for it in items]
        summary_text = (
            f"MyPAI UI Reviewer ready ({open_count} open, {len(serialized)} shown "
            f"from {draft_store.root})."
        )
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=summary_text)],
            structured_content={
                "items": serialized,
                "open_count": open_count,
                "selected_id": selected_id or (serialized[0]["id"] if serialized else None),
                "queue_dir": str(draft_store.root),
                "targets": list(DEFAULT_BROWSER_TARGETS),
            },
        )

    @mcp.tool(
        name="list_wishes",
        title="List UI Wishes",
        description="List staged UI wish drafts.",
        meta=APP_ONLY_META,
    )
    def list_wishes(
        status: Literal["all", "open", "sent", "promoted"] = "all",
    ) -> mcp_types.CallToolResult:
        filter_status = None if status == "all" else status
        all_items = draft_store.list_items()
        shown = (
            all_items
            if filter_status is None
            else [i for i in all_items if i.status == filter_status]
        )
        open_count = sum(1 for it in all_items if it.status == "open")
        serialized = [_serialize_item(it) for it in shown]
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=f"{len(serialized)} wish(es)")],
            structured_content={
                "items": serialized,
                "open_count": open_count,
                "total_count": len(all_items),
                "queue_dir": str(draft_store.root),
            },
        )

    @mcp.tool(
        name="get_wish_image",
        title="Get Wish Screenshot Image",
        description="Load a wish PNG screenshot (raw or flattened annotated) as a base64 data URL.",
        meta=APP_ONLY_META,
    )
    def get_wish_image(
        wish_id: str,
        annotated: bool = False,
    ) -> mcp_types.CallToolResult:
        try:
            item = draft_store.get_item(wish_id)
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

        img_path = (
            render_annotated_png(draft_store, item)
            if annotated
            else draft_store.resolve_image_path(item)
        )
        if img_path is None or not img_path.is_file():
            return mcp_types.CallToolResult(
                content=[mcp_types.TextContent(type="text", text="No screenshot image")],
                structured_content={"id": item.id, "has_image": False, "data_url": None},
            )

        raw_bytes = img_path.read_bytes()
        with Image.open(io.BytesIO(raw_bytes)) as opened:
            width, height = opened.size
        b64 = base64.b64encode(raw_bytes).decode("ascii")
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=f"Image loaded ({width}x{height})")],
            structured_content={
                "id": item.id,
                "has_image": True,
                "mime_type": "image/png",
                "data_url": f"data:image/png;base64,{b64}",
                "width": width,
                "height": height,
                "annotated": bool(annotated),
                "annotated_path": str(img_path) if annotated else None,
                "resource_uri": f"ui://mypai-ui-reviewer/wishes/{item.id}/annotated.png",
            },
        )

    @mcp.tool(
        name="save_annotations",
        title="Save Wish Annotations & Metadata",
        description="Persist normalized 0..1 rect/arrow callouts and edited metadata for a wish.",
        meta=APP_ONLY_META,
    )
    def save_annotations(
        wish_id: str,
        annotations: list[dict[str, Any]] | None = None,
        title: str | None = None,
        note: str | None = None,
        route: str | None = None,
        surface: ReviewSurface | None = None,
        theme: ReviewTheme | None = None,
    ) -> mcp_types.CallToolResult:
        _check_no_private_cues(title, note, route)
        parsed_ann: list[ReviewAnnotation] | None = None
        if annotations is not None:
            parsed_ann = []
            for entry in annotations:
                ann = ReviewAnnotation.model_validate(entry)
                _check_no_private_cues(ann.label)
                parsed_ann.append(ann)

        try:
            updated = draft_store.annotate_item(
                wish_id,
                annotations=parsed_ann,
                title=title,
                note=note,
                route=route,
                surface=surface,
                theme=theme,
            )
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

        ann_path = render_annotated_png(draft_store, updated) if updated.image_path else None
        payload = _serialize_item(updated)
        payload["annotated_path"] = str(ann_path) if ann_path is not None else None
        return mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(
                    type="text",
                    text=f"Saved {short_handle(updated.id)} ({len(updated.annotations)} callout(s))",
                )
            ],
            structured_content={"item": payload},
        )

    @mcp.tool(
        name="add_wish_from_drop",
        title="Add Wish From Drop or Paste",
        description="Create a new UI wish draft (WK-*) from a dropped/pasted PNG or text note.",
        meta=APP_ONLY_META,
    )
    def add_wish_from_drop(
        title: str,
        note: str = "",
        surface: ReviewSurface = "webui",
        route: str | None = None,
        theme: ReviewTheme = "unknown",
        image_base64: str | None = None,
    ) -> mcp_types.CallToolResult:
        _check_no_private_cues(title, note, route)
        image_bytes = _decode_png_base64(image_base64) if image_base64 else None
        try:
            item = draft_store.add_item(
                title=title,
                note=note,
                source="reviewer",
                surface=surface,
                route=(route or "").strip() or None,
                theme=theme,
                image_bytes=image_bytes,
            )
        except ValueError as exc:
            raise ToolError(str(exc)) from exc

        return mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(
                    type="text",
                    text=f"Added {short_handle(item.id)}: {item.title}",
                )
            ],
            structured_content={"item": _serialize_item(item)},
        )

    @mcp.tool(
        name="delete_wish",
        title="Delete UI Wish",
        description="Delete a staged UI wish draft and its PNG files.",
        meta=APP_ONLY_META,
    )
    def delete_wish(wish_id: str) -> mcp_types.CallToolResult:
        try:
            removed = draft_store.delete_item(wish_id)
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        _remove_annotated_png(draft_store, removed.id)
        return mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(type="text", text=f"Deleted {short_handle(removed.id)}")
            ],
            structured_content={"deleted_id": removed.id},
        )

    @mcp.tool(
        name="clear_resolved_wishes",
        title="Clear Resolved Wishes",
        description="Remove all sent and promoted UI wish drafts and their cached PNG files.",
        meta=APP_ONLY_META,
    )
    def clear_resolved_wishes() -> mcp_types.CallToolResult:
        removed_ids = draft_store.clear_items(status="resolved")
        for rid in removed_ids:
            _remove_annotated_png(draft_store, rid)
        return mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(
                    type="text", text=f"Cleared {len(removed_ids)} resolved wish(es)"
                )
            ],
            structured_content={"removed_ids": removed_ids, "count": len(removed_ids)},
        )

    @mcp.tool(
        name="mark_wishes_sent",
        title="Prepare & Mark Wishes Sent",
        description=(
            "Render flattened annotated PNGs for selected wishes, build structured Markdown "
            "+ context pills, and optionally mark items sent."
        ),
        meta=APP_ONLY_META,
    )
    def mark_wishes_sent(
        wish_ids: list[str],
        mark_sent: bool = True,
        render_annotated: bool = True,
    ) -> mcp_types.CallToolResult:
        if not wish_ids:
            raise ToolError("Select at least one wish item first")

        resolved_items: list[ReviewDraftItem] = []
        annotated_paths: dict[str, Path] = {}
        seen: set[str] = set()
        for raw_id in wish_ids:
            try:
                item = draft_store.get_item(raw_id)
            except (KeyError, ValueError) as exc:
                raise ToolError(str(exc)) from exc
            if item.id in seen:
                continue
            seen.add(item.id)
            if (
                contains_private_path_cue(item.title)
                or contains_private_path_cue(item.note)
                or contains_private_path_cue(item.route)
                or any(contains_private_path_cue(ann.label) for ann in item.annotations)
            ):
                raise ToolError(
                    f"Refusing to flush wish {item.id} containing private LifeOS path cues"
                )
            if render_annotated and item.image_path:
                ann_path = render_annotated_png(draft_store, item)
                if ann_path is not None:
                    annotated_paths[item.id] = ann_path
            if mark_sent and item.status == "open":
                item = draft_store.annotate_item(item.id, status="sent")
            resolved_items.append(item)

        markdown = format_batch_markdown(resolved_items, annotated_paths)
        pills = build_context_pills(resolved_items, markdown, annotated_paths)
        return mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(
                    type="text",
                    text=f"Prepared {len(resolved_items)} wish(es)"
                    + (" and marked sent" if mark_sent else ""),
                )
            ],
            structured_content={
                "items": [_serialize_item(it) for it in resolved_items],
                "markdown": markdown,
                "pills": pills,
                "annotated_paths": {k: str(v) for k, v in annotated_paths.items()},
                "marked_sent": bool(mark_sent),
            },
        )

    @mcp.tool(
        name="promote_to_board",
        title="Promote Wish to Work Board Idea",
        description="Promote a UI wish into a non_private Work Board idea card (WK-*) and stamp board_card_id.",
        meta=APP_ONLY_META,
    )
    def promote_to_board(
        wish_id: str,
        priority: int = 100,
    ) -> mcp_types.CallToolResult:
        try:
            updated, result = draft_store.promote_item(
                wish_id,
                gateway_url=gateway_url,
                bearer_token=bearer_token,
                priority=priority,
            )
        except Exception as exc:
            raise ToolError(str(exc)) from exc

        return mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(
                    type="text",
                    text=f"Promoted {short_handle(updated.id)} -> {updated.board_card_id}",
                )
            ],
            structured_content={
                "item": _serialize_item(updated),
                "board_card_id": updated.board_card_id,
                "result": result,
            },
        )

    return mcp


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="mypai-ui-reviewer",
        description="MyPAI UI Reviewer MCP App stdio server (dev-only Antigravity aux_pane).",
    )
    parser.add_argument(
        "--scratch-dir",
        type=Path,
        default=None,
        help="Override plugin scratch directory (defaults to MYPAI_UI_REVIEWER_DIR or ~/.cache/mypai-ui-reviewer).",
    )
    parser.add_argument(
        "--html",
        type=Path,
        default=None,
        help="Override bundled single-file MCP App HTML path.",
    )
    args = parser.parse_args(argv)
    store = ReviewDraftStore(args.scratch_dir) if args.scratch_dir else ReviewDraftStore()
    server = create_reviewer_server(store=store, html_path=args.html)
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
