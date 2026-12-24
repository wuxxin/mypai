"""Dev-only Antigravity ``aux_pane`` MCP App server for the shared MyPAI UI Wish-Queue.

SECURITY INVARIANTS (Phase 19 §2):
- ZERO ``frameDomains`` and ZERO iframe embedding of ``:22085/ui`` — live URLs open
  strictly via Antigravity's native ``com.google.antigravity/toggle-aux-pane``
  ``browserView`` tab (preserving ``X-Frame-Options: DENY`` and ``frame-ancestors 'none'``).
- Queue root is strictly contained to ``~/agent-shared/ui-feedback/`` (or
  ``MYPAI_FEEDBACK_DIR`` in hermetic tests) with ``realpath()`` traversal rejection,
  ``0700``/``0600`` modes, and PNG header/size validation.
- Refuses private LifeOS path cues (``agent-private``, ``LIFEOS_CWD``, ``USER/STATE``,
  ``USER/MEMORY``, ``PIM/state``, ``MoodProtocol.md``) in titles, notes, routes,
  and annotation labels.
- Dev-only plugin under ``gemini/config/plugins/mypai-ui-reviewer/`` (never added to
  ``omp/agent/mcp.json`` or the 4 core runtime MCP servers).
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import io
import math
import os
import tempfile
from pathlib import Path
from typing import Any, Literal

import mcp.types as mcp_types
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image, ImageDraw, ImageFont

from mypai.feedback_queue import (
    MAX_IMAGE_BYTES,
    FeedbackAnnotation,
    FeedbackItem,
    FeedbackQueue,
    FeedbackSurface,
    FeedbackTheme,
    contains_private_path_cue,
    validate_png_bytes,
)
from mypai.ids import short_handle

APP_URI = "ui://mypai-ui-reviewer/app.html"
APP_MIME_TYPE = "text/html;profile=mcp-app"
ANNOTATED_IMAGE_URI_TEMPLATE = "ui://mypai-ui-reviewer/wishes/{wish_id}/annotated.png"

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


def _default_app_html_path() -> Path:
    override = os.environ.get("MYPAI_UI_REVIEWER_HTML", "").strip()
    if override:
        return Path(override).expanduser()
    return Path(__file__).resolve().parent / "assets" / "app.html"


def _annotated_dir(queue: FeedbackQueue) -> Path:
    ann_dir = queue.root / "annotated"
    queue.root.mkdir(parents=True, exist_ok=True)
    os.chmod(queue.root, 0o700)
    ann_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(ann_dir, 0o700)
    return ann_dir


def _assert_annotated_contained(queue: FeedbackQueue, target: Path) -> Path:
    real_root = Path(os.path.realpath(queue.root))
    real_ann = Path(os.path.realpath(_annotated_dir(queue)))
    real_target = Path(os.path.realpath(target))
    try:
        real_target.relative_to(real_ann)
        real_target.relative_to(real_root)
    except ValueError as exc:
        raise ValueError(f"Annotated PNG path escapes queue root {real_root}: {target}") from exc
    return real_target


def _write_png_atomic(queue: FeedbackQueue, target: Path, payload: bytes) -> Path:
    validate_png_bytes(payload)
    if target.is_symlink():
        raise ValueError(f"Refusing to write annotated PNG through symlink: {target}")
    _assert_annotated_contained(queue, target)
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
    return _assert_annotated_contained(queue, target)


def _remove_annotated_png(queue: FeedbackQueue, item_id: str) -> None:
    ann_dir = queue.root / "annotated"
    if not ann_dir.is_dir():
        return
    target = ann_dir / f"{item_id}.png"
    with contextlib.suppress(ValueError, OSError):
        real_target = _assert_annotated_contained(queue, target)
        if real_target.is_file():
            real_target.unlink()


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def render_annotated_png(queue: FeedbackQueue, item: FeedbackItem) -> Path | None:
    """Render a flattened PNG baking drawn rect/arrow callouts + badges inside ``queue.root/annotated/``."""
    src_path = queue.resolve_image_path(item)
    if src_path is None:
        return None

    ann_dir = _annotated_dir(queue)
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
    return _write_png_atomic(queue, target, buf.getvalue())


def _serialize_item(item: FeedbackItem) -> dict[str, Any]:
    data = item.model_dump(mode="json")
    data["short_id"] = short_handle(item.id)
    data["has_image"] = bool(item.image_path)
    data["annotated_resource_uri"] = (
        f"ui://mypai-ui-reviewer/wishes/{item.id}/annotated.png" if item.image_path else None
    )
    return data


def _check_no_private_cues(*values: str | None) -> None:
    for val in values:
        if contains_private_path_cue(val):
            raise ToolError(
                "Refusing private LifeOS path cue in shared UI wish queue "
                "(delegate private LifeOS/PIM items locally instead)"
            )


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
    # Rough pre-check before allocating decoded buffer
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
    items: list[FeedbackItem],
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
    items: list[FeedbackItem],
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
    queue: FeedbackQueue | None = None,
    html_path: Path | None = None,
    gateway_url: str | None = None,
    bearer_token: str | None = None,
) -> MCPServer:
    """Create the ``mypai-ui-reviewer`` MCPServer with ``aux_pane`` entrypoint & app-only tools."""
    store = queue or FeedbackQueue()
    ui_html_path = html_path or _default_app_html_path()
    mcp = MCPServer("mypai-ui-reviewer")

    @mcp.resource(
        APP_URI,
        name="MyPAI UI Reviewer App",
        description="Single-file MCP App UI for reviewing and annotating FB-* UI wishes.",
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
            item = store.get_item(wish_id)
        except (KeyError, ValueError) as exc:
            raise FileNotFoundError(str(exc)) from exc
        ann_path = render_annotated_png(store, item)
        if ann_path is None or not ann_path.is_file():
            raise FileNotFoundError(f"Wish {item.id} has no screenshot image")
        return ann_path.read_bytes()

    @mcp.tool(
        name="open_ui_reviewer",
        title="MyPAI UI Reviewer",
        description=(
            "Open the MyPAI UI Reviewer side pane showing queued visual/voice UI wishes "
            "(FB-<uuidv7>) from ~/agent-shared/ui-feedback/."
        ),
        meta=PANE_ENTRYPOINT_META,
    )
    def open_ui_reviewer(
        status: Literal["all", "open", "sent", "promoted"] | None = None,
        selected_id: str | None = None,
    ) -> mcp_types.CallToolResult:
        filter_status = None if status in (None, "all") else status
        items = store.list_items(status=filter_status)
        open_count = sum(1 for it in store.list_items() if it.status == "open")
        serialized = [_serialize_item(it) for it in items]
        summary_text = (
            f"MyPAI UI Reviewer ready ({open_count} open, {len(serialized)} shown "
            f"from {store.root})."
        )
        return mcp_types.CallToolResult(
            content=[mcp_types.TextContent(type="text", text=summary_text)],
            structured_content={
                "items": serialized,
                "open_count": open_count,
                "selected_id": selected_id or (serialized[0]["id"] if serialized else None),
                "queue_dir": str(store.root),
                "targets": list(DEFAULT_BROWSER_TARGETS),
            },
        )

    @mcp.tool(
        name="list_wishes",
        title="List UI Wishes",
        description="List queued FB-* UI wishes from the shared feedback queue.",
        meta=APP_ONLY_META,
    )
    def list_wishes(
        status: Literal["all", "open", "sent", "promoted"] = "all",
    ) -> mcp_types.CallToolResult:
        filter_status = None if status == "all" else status
        all_items = store.list_items()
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
                "queue_dir": str(store.root),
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
            item = store.get_item(wish_id)
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc

        img_path = (
            render_annotated_png(store, item) if annotated else store.resolve_image_path(item)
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
        surface: FeedbackSurface | None = None,
        theme: FeedbackTheme | None = None,
    ) -> mcp_types.CallToolResult:
        _check_no_private_cues(title, note, route)
        parsed_ann: list[FeedbackAnnotation] | None = None
        if annotations is not None:
            parsed_ann = []
            for entry in annotations:
                ann = FeedbackAnnotation.model_validate(entry)
                _check_no_private_cues(ann.label)
                parsed_ann.append(ann)

        try:
            updated = store.annotate_item(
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

        ann_path = render_annotated_png(store, updated) if updated.image_path else None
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
        description="Create a new FB-* UI wish from a dropped/pasted PNG or text note.",
        meta=APP_ONLY_META,
    )
    def add_wish_from_drop(
        title: str,
        note: str = "",
        surface: FeedbackSurface = "webui",
        route: str | None = None,
        theme: FeedbackTheme = "unknown",
        image_base64: str | None = None,
    ) -> mcp_types.CallToolResult:
        _check_no_private_cues(title, note, route)
        image_bytes = _decode_png_base64(image_base64) if image_base64 else None
        try:
            item = store.add_item(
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
        description="Delete a wish item and its stored PNG files from the queue.",
        meta=APP_ONLY_META,
    )
    def delete_wish(wish_id: str) -> mcp_types.CallToolResult:
        try:
            removed = store.delete_item(wish_id)
        except (KeyError, ValueError) as exc:
            raise ToolError(str(exc)) from exc
        _remove_annotated_png(store, removed.id)
        return mcp_types.CallToolResult(
            content=[
                mcp_types.TextContent(type="text", text=f"Deleted {short_handle(removed.id)}")
            ],
            structured_content={"deleted_id": removed.id},
        )

    @mcp.tool(
        name="clear_resolved_wishes",
        title="Clear Resolved Wishes",
        description="Remove all sent and promoted wishes and their cached PNG files.",
        meta=APP_ONLY_META,
    )
    def clear_resolved_wishes() -> mcp_types.CallToolResult:
        removed_ids = store.clear_items(status="resolved")
        for rid in removed_ids:
            _remove_annotated_png(store, rid)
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

        resolved_items: list[FeedbackItem] = []
        annotated_paths: dict[str, Path] = {}
        seen: set[str] = set()
        for raw_id in wish_ids:
            try:
                item = store.get_item(raw_id)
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
                ann_path = render_annotated_png(store, item)
                if ann_path is not None:
                    annotated_paths[item.id] = ann_path
            if mark_sent and item.status == "open":
                item = store.annotate_item(item.id, status="sent")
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
        description="Promote a UI wish into a non_private Work Board idea card and stamp board_card_id.",
        meta=APP_ONLY_META,
    )
    def promote_to_board(
        wish_id: str,
        priority: int = 100,
    ) -> mcp_types.CallToolResult:
        try:
            updated, result = store.promote_item(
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
        "--feedback-dir",
        type=Path,
        default=None,
        help="Override feedback queue directory (defaults to MYPAI_FEEDBACK_DIR or ~/agent-shared/ui-feedback).",
    )
    parser.add_argument(
        "--html",
        type=Path,
        default=None,
        help="Override bundled single-file MCP App HTML path.",
    )
    args = parser.parse_args(argv)
    queue = FeedbackQueue(args.feedback_dir) if args.feedback_dir else FeedbackQueue()
    server = create_reviewer_server(queue=queue, html_path=args.html)
    server.run(transport="stdio")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
