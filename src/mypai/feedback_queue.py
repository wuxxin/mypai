"""Shared atomic local visual feedback / wish-queue store (``FB-<uuidv7>``).

Canonical root: ``~/agent-shared/ui-feedback/`` (overrideable via ``MYPAI_FEEDBACK_DIR``).
Keeps ephemeral UI wishes and annotated PNG screenshots cleanly outside Gateway Postgres
and accessible across host GTK4, ``mypai-gateway``, ``omp``, and ``mypai-ui-reviewer``.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import re
import sys
import tempfile
from collections.abc import Generator, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, Field, field_validator, model_validator

from mypai.defaults import expand_env_path, resolve_gateway_token, resolve_gateway_url
from mypai.ids import (
    PREFIX_FEEDBACK,
    format_ambiguous_handle_error,
    is_valid_entity_id,
    new_feedback_id,
    resolve_handle,
    short_handle,
)

FeedbackSource = Literal["gtk4", "tray", "voice", "reviewer", "cli"]
FeedbackSurface = Literal["webui", "router-ui", "gtk4", "tray", "desktop", "other"]
FeedbackTheme = Literal["light", "dark", "unknown"]
FeedbackStatus = Literal["open", "sent", "promoted"]
AnnotationKind = Literal["rect", "arrow"]

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
MAX_IMAGE_BYTES = 15 * 1024 * 1024  # 15 MiB

_IMAGE_REL_RE = re.compile(
    r"^images/FB-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.png$",
    re.IGNORECASE,
)

_PRIVATE_PATH_MARKERS: tuple[str, ...] = (
    "agent-private",
    "LIFEOS_CWD",
    "LIFEOS_DIR",
    "MoodProtocol.md",
    "USER/",
    "MEMORY/",
    "PIM/",
    "USER/STATE",
    "USER/MEMORY",
    "PIM/state",
)


def default_feedback_dir(*, env: Mapping[str, str] | None = None) -> Path:
    """Resolve the shared wish-queue directory (``MYPAI_FEEDBACK_DIR`` or ``~/agent-shared/ui-feedback``)."""
    source = os.environ if env is None else env
    raw = (source.get("MYPAI_FEEDBACK_DIR") or "").strip()
    if raw:
        return expand_env_path(raw, env=source)
    return Path.home() / "agent-shared" / "ui-feedback"


def contains_private_path_cue(text: str | None) -> bool:
    """Return True if *text* references private LifeOS paths that must never enter the shared wish queue."""
    if not text:
        return False
    lowered = text.lower()
    return any(marker.lower() in lowered for marker in _PRIVATE_PATH_MARKERS)


def assert_no_private_path_cues(
    *,
    title: str | None = None,
    note: str | None = None,
    route: str | None = None,
    annotations: list[FeedbackAnnotation] | None = None,
    action: str = "store",
) -> None:
    """Raise ``ValueError`` if any wish field references private LifeOS paths."""
    fields: list[str | None] = [title, note, route]
    if annotations:
        fields.extend(ann.label for ann in annotations)
    if any(contains_private_path_cue(val) for val in fields):
        raise ValueError(
            f"Refusing to {action} wish containing private LifeOS path cues in shared wish queue"
        )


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


class FeedbackAnnotation(BaseModel):
    """Normalized ``0..1`` rectangle or arrow callout drawn over a wish screenshot."""

    kind: AnnotationKind
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    w: float = Field(ge=-1.0, le=1.0)
    h: float = Field(ge=-1.0, le=1.0)
    label: str = Field(default="", max_length=500)

    @model_validator(mode="after")
    def _validate_bounds(self) -> FeedbackAnnotation:
        if self.kind == "rect" and (self.w < 0.0 or self.h < 0.0):
            raise ValueError("Rectangle annotations require non-negative width and height (0..1)")
        return self


class FeedbackItem(BaseModel):
    """One persisted visual/voice UI wish item stored in ``items.json``."""

    id: str = Field(default_factory=new_feedback_id)
    created_at: str = Field(default_factory=_utc_now_iso)
    source: FeedbackSource = "cli"
    surface: FeedbackSurface = "webui"
    route: str | None = Field(default=None, max_length=512)
    theme: FeedbackTheme = "unknown"
    title: str = Field(min_length=1, max_length=240)
    note: str = Field(default="", max_length=8000)
    image_path: str | None = None
    annotations: list[FeedbackAnnotation] = Field(default_factory=list)
    status: FeedbackStatus = "open"
    board_card_id: str | None = Field(default=None, max_length=64)

    @field_validator("id")
    @classmethod
    def _validate_id(cls, value: str) -> str:
        cleaned = value.strip()
        if not is_valid_entity_id(cleaned, prefix=PREFIX_FEEDBACK):
            raise ValueError(f"Invalid feedback ID {value!r} (expected FB-<uuidv7>)")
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
                f"Invalid image_path {value!r} (expected relative 'images/FB-<uuid>.png')"
            )
        return cleaned


class FeedbackQueueStore(BaseModel):
    """Serialized envelope for ``items.json``."""

    schema_version: int = 1
    items: list[FeedbackItem] = Field(default_factory=list)


class FeedbackQueue:
    """Atomic, flock-synchronized local store for ``~/agent-shared/ui-feedback/``."""

    def __init__(self, root: Path | None = None) -> None:
        self._root = (root or default_feedback_dir()).expanduser()

    @property
    def root(self) -> Path:
        return self._root

    @property
    def items_path(self) -> Path:
        return self._root / "items.json"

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

    def _real_root(self) -> Path:
        self._ensure_dirs()
        return Path(os.path.realpath(self._root))

    def _assert_contained(self, candidate: Path) -> Path:
        """Verify *candidate* resolves strictly inside the real queue root (symlink-safe)."""
        real_root = self._real_root()
        real_candidate = Path(os.path.realpath(candidate))
        try:
            real_candidate.relative_to(real_root)
        except ValueError as exc:
            raise ValueError(f"Path escapes feedback queue root {real_root}: {candidate}") from exc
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

    def _read_store_unlocked(self) -> FeedbackQueueStore:
        if not self.items_path.exists():
            return FeedbackQueueStore()
        self._assert_contained(self.items_path)
        raw = self.items_path.read_text(encoding="utf-8")
        if not raw.strip():
            return FeedbackQueueStore()
        return FeedbackQueueStore.model_validate_json(raw)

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

    def _write_store_unlocked(self, store: FeedbackQueueStore) -> None:
        payload = (json.dumps(store.model_dump(mode="json"), indent=2) + "\n").encode("utf-8")
        self._write_bytes_atomic(self.items_path, payload)

    def _resolve_index_unlocked(self, store: FeedbackQueueStore, handle: str) -> int:
        ids = [item.id for item in store.items]
        resolved, matches = resolve_handle(handle, ids, prefix=PREFIX_FEEDBACK)
        if resolved is None:
            if matches:
                raise ValueError(format_ambiguous_handle_error(handle, matches))
            raise KeyError(f"Feedback item not found: {handle!r}")
        for idx, item in enumerate(store.items):
            if item.id == resolved:
                return idx
        raise KeyError(f"Feedback item not found: {handle!r}")

    def resolve_image_path(self, item: FeedbackItem) -> Path | None:
        """Return the contained real path to an item's PNG screenshot, or None."""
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

    def list_items(self, *, status: FeedbackStatus | None = None) -> list[FeedbackItem]:
        with self._locked(exclusive=False):
            store = self._read_store_unlocked()
        if status is None:
            return list(store.items)
        return [item for item in store.items if item.status == status]

    def get_item(self, handle: str) -> FeedbackItem:
        with self._locked(exclusive=False):
            store = self._read_store_unlocked()
            idx = self._resolve_index_unlocked(store, handle)
            return store.items[idx]

    def add_item(
        self,
        *,
        title: str,
        note: str = "",
        source: FeedbackSource = "cli",
        surface: FeedbackSurface = "webui",
        route: str | None = None,
        theme: FeedbackTheme = "unknown",
        image_bytes: bytes | None = None,
        image_file: Path | None = None,
        annotations: list[FeedbackAnnotation] | None = None,
    ) -> FeedbackItem:
        if image_bytes is not None and image_file is not None:
            raise ValueError("Provide either image_bytes or image_file, not both")
        assert_no_private_path_cues(
            title=title,
            note=note,
            route=route,
            annotations=annotations,
            action="add",
        )
        if image_file is not None:
            src_path = Path(image_file).expanduser()
            if not src_path.is_file():
                raise FileNotFoundError(f"Image file not found: {src_path}")
            image_bytes = src_path.read_bytes()
        if image_bytes is not None:
            validate_png_bytes(image_bytes)

        item_id = new_feedback_id()
        rel_image: str | None = None

        with self._locked(exclusive=True):
            store = self._read_store_unlocked()
            if image_bytes is not None:
                rel_image = f"images/{item_id}.png"
                target_img = self._root / rel_image
                self._write_bytes_atomic(target_img, image_bytes)
            item = FeedbackItem(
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
            self._write_store_unlocked(store)
        return item

    def annotate_item(
        self,
        handle: str,
        *,
        annotations: list[FeedbackAnnotation] | None = None,
        title: str | None = None,
        note: str | None = None,
        route: str | None = None,
        surface: FeedbackSurface | None = None,
        theme: FeedbackTheme | None = None,
        status: FeedbackStatus | None = None,
        board_card_id: str | None = None,
    ) -> FeedbackItem:
        with self._locked(exclusive=True):
            store = self._read_store_unlocked()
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
            # Re-validate updated model invariants (e.g. non-empty title)
            validated = FeedbackItem.model_validate(updated.model_dump())
            assert_no_private_path_cues(
                title=validated.title,
                note=validated.note,
                route=validated.route,
                annotations=validated.annotations,
                action="update",
            )
            store.items[idx] = validated
            self._write_store_unlocked(store)
            return validated

    def delete_item(self, handle: str) -> FeedbackItem:
        with self._locked(exclusive=True):
            store = self._read_store_unlocked()
            idx = self._resolve_index_unlocked(store, handle)
            removed = store.items.pop(idx)
            self._write_store_unlocked(store)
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
        """Remove items matching *status* ('resolved' removes both 'sent' and 'promoted')."""
        with self._locked(exclusive=True):
            store = self._read_store_unlocked()
            if status == "all":
                to_remove = list(store.items)
                kept: list[FeedbackItem] = []
            elif status == "resolved":
                to_remove = [it for it in store.items if it.status in ("sent", "promoted")]
                kept = [it for it in store.items if it.status not in ("sent", "promoted")]
            else:
                to_remove = [it for it in store.items if it.status == status]
                kept = [it for it in store.items if it.status != status]

            removed_ids = [it.id for it in to_remove]
            if removed_ids:
                store.items = kept
                self._write_store_unlocked(store)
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
        dry_run: bool = False,
        timeout_seconds: float = 15.0,
    ) -> tuple[FeedbackItem, dict[str, Any]]:
        """Promote a wish item into a ``non_private`` Work Board idea and stamp ``board_card_id``."""
        item = self.get_item(handle)
        assert_no_private_path_cues(
            title=item.title,
            note=item.note,
            route=item.route,
            annotations=item.annotations,
            action="promote",
        )

        body_parts: list[str] = []
        if item.note:
            body_parts.append(item.note.strip())
        meta_lines = [
            f"- Wish ID: `{item.id}`",
            f"- Source: `{item.source}` · Surface: `{item.surface}` · Theme: `{item.theme}`",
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
            "summary": "\n\n".join(body_parts),
            "lane": "ideas",
            "priority": priority,
            "privacy_scope": "non_private",
            "source": "feedback-queue",
            "metadata": {
                "feedback_id": item.id,
                "surface": item.surface,
                "route": item.route,
                "theme": item.theme,
            },
        }
        if dry_run:
            return item, {"dry_run": True, "payload": payload}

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


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mypai-feedback",
        description="Manage the shared MyPAI visual feedback / wish queue (FB-<uuidv7>).",
    )
    parser.add_argument(
        "--dir",
        dest="feedback_dir",
        type=Path,
        default=None,
        help="Override feedback queue directory (defaults to MYPAI_FEEDBACK_DIR or ~/agent-shared/ui-feedback).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_list = sub.add_parser("list", help="List queued feedback items.")
    p_list.add_argument(
        "--status",
        choices=["open", "sent", "promoted"],
        default=None,
        help="Filter by item status.",
    )
    p_list.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_add = sub.add_parser("add", help="Add a new feedback wish item.")
    p_add.add_argument("--title", required=True, help="Short wish title.")
    p_add.add_argument("--note", default="", help="Optional detailed wish note.")
    p_add.add_argument(
        "--source",
        choices=["gtk4", "tray", "voice", "reviewer", "cli"],
        default="cli",
    )
    p_add.add_argument(
        "--surface",
        choices=["webui", "router-ui", "gtk4", "tray", "desktop", "other"],
        default="webui",
    )
    p_add.add_argument("--route", default=None, help="Optional UI route or URL hint.")
    p_add.add_argument(
        "--theme",
        choices=["light", "dark", "unknown"],
        default="unknown",
    )
    p_add.add_argument("--image", type=Path, default=None, help="Optional PNG screenshot file.")
    p_add.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_ann = sub.add_parser("annotate", help="Update annotations or metadata on an existing item.")
    p_ann.add_argument("handle", help="Full FB-<uuidv7> ID or short handle (e.g. FB-a1b2).")
    p_ann.add_argument(
        "--annotations-json",
        default=None,
        help="JSON array of {kind, x, y, w, h, label} normalized annotations.",
    )
    p_ann.add_argument("--title", default=None)
    p_ann.add_argument("--note", default=None)
    p_ann.add_argument("--route", default=None)
    p_ann.add_argument(
        "--surface",
        choices=["webui", "router-ui", "gtk4", "tray", "desktop", "other"],
        default=None,
    )
    p_ann.add_argument(
        "--theme",
        choices=["light", "dark", "unknown"],
        default=None,
    )
    p_ann.add_argument(
        "--status",
        choices=["open", "sent", "promoted"],
        default=None,
    )
    p_ann.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_clear = sub.add_parser("clear", help="Remove resolved or matching items from the queue.")
    p_clear.add_argument(
        "--status",
        choices=["resolved", "sent", "promoted", "all"],
        default="resolved",
        help="Which items to remove (default: resolved = sent + promoted).",
    )
    p_clear.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    p_promote = sub.add_parser(
        "promote",
        help="Promote a feedback item into a non_private Work Board idea.",
    )
    p_promote.add_argument("handle", help="Full FB-<uuidv7> ID or short handle.")
    p_promote.add_argument("--gateway-url", default=None, help="Override Principal Gateway URL.")
    p_promote.add_argument("--priority", type=int, default=100, help="Work Board card priority.")
    p_promote.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview the Work Board payload without contacting Gateway.",
    )
    p_promote.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON output.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    queue = FeedbackQueue(args.feedback_dir)

    try:
        if args.command == "list":
            items = queue.list_items(status=args.status)
            if args.as_json:
                print(json.dumps([it.model_dump(mode="json") for it in items], indent=2))
            else:
                if not items:
                    print("No feedback items queued.")
                for it in items:
                    route_suffix = f" ({it.route})" if it.route else ""
                    card_suffix = f" -> {it.board_card_id}" if it.board_card_id else ""
                    print(
                        f"{short_handle(it.id)} [{it.status}] {it.surface}{route_suffix}: "
                        f"{it.title}{card_suffix}"
                    )
            return 0

        if args.command == "add":
            item = queue.add_item(
                title=args.title,
                note=args.note,
                source=args.source,
                surface=args.surface,
                route=args.route,
                theme=args.theme,
                image_file=args.image,
            )
            if args.as_json:
                print(json.dumps(item.model_dump(mode="json"), indent=2))
            else:
                print(f"Added {item.id} ({short_handle(item.id)}): {item.title}")
            return 0

        if args.command == "annotate":
            parsed_ann: list[FeedbackAnnotation] | None = None
            if args.annotations_json is not None:
                raw_ann = json.loads(args.annotations_json)
                if not isinstance(raw_ann, list):
                    raise ValueError("--annotations-json must be a JSON array")
                parsed_ann = [FeedbackAnnotation.model_validate(entry) for entry in raw_ann]
            item = queue.annotate_item(
                args.handle,
                annotations=parsed_ann,
                title=args.title,
                note=args.note,
                route=args.route,
                surface=args.surface,
                theme=args.theme,
                status=args.status,
            )
            if args.as_json:
                print(json.dumps(item.model_dump(mode="json"), indent=2))
            else:
                print(
                    f"Updated {item.id} ({short_handle(item.id)}): status={item.status} "
                    f"annotations={len(item.annotations)}"
                )
            return 0

        if args.command == "clear":
            removed = queue.clear_items(status=args.status)
            if args.as_json:
                print(json.dumps({"removed": removed, "count": len(removed)}, indent=2))
            else:
                print(f"Cleared {len(removed)} item(s) ({args.status}).")
            return 0

        if args.command == "promote":
            updated, result = queue.promote_item(
                args.handle,
                gateway_url=args.gateway_url,
                priority=args.priority,
                dry_run=args.dry_run,
            )
            if args.as_json:
                print(
                    json.dumps(
                        {"item": updated.model_dump(mode="json"), "result": result},
                        indent=2,
                    )
                )
            elif args.dry_run:
                print(f"Dry-run promote {updated.id}: {json.dumps(result['payload'])}")
            else:
                print(f"Promoted {updated.id} -> {updated.board_card_id}")
            return 0
    except (KeyError, ValueError, FileNotFoundError, httpx.HTTPError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
