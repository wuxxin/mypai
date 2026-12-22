"""Native GTK4/Libadwaita Quick-Attention & Mood Review GUI for Principal Gateway.

Structured into a headless, GTK-free controller layer (``AttentionController``)
and a lazy-imported GTK4/Libadwaita UI runner (``run_attention_gui``) so all
queue fetching, urgency grouping, inline resolution actions, and mood review
state/API logic can be verified offline without X11/Wayland.
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx

from mypai.defaults import (
    DEFAULT_GATEWAY_URL,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    default_desktop_bridge_socket,
    default_xdg_state_home,
    resolve_gateway_token,
)
from mypai.gateway.mood_schemas import (
    VALID_SIGNED_RATINGS,
    MoodAnswerValue,
    MoodCancelResponse,
    MoodHabitCode,
    MoodPatchRequest,
    MoodProtocolKindSpec,
    MoodReviewKind,
    MoodReviewResponse,
    MoodStartRequest,
    MoodStateResponse,
    MoodSubmitResponse,
    dimensions_for_kind,
    habits_for_kind,
    validate_answer_value,
)
from mypai.gateway.schemas import (
    ApprovalPlanResponse,
    AttentionItemResponse,
    AttentionQueueResponse,
    AttentionUrgency,
)

log = logging.getLogger("mypai.desktop.attention_gui")

URGENCY_ORDER: tuple[AttentionUrgency, ...] = ("urgent", "normal", "low")
_URGENCY_RANK: dict[str, int] = {"urgent": 3, "normal": 2, "low": 1}
MOOD_SCALE_VALUES: tuple[int, ...] = VALID_SIGNED_RATINGS
_DEFAULT_HABIT_LABELS: dict[MoodHabitCode, str] = {
    "K": "Walk (K)",
    "W": "Workout (W)",
    "A": "Affirmation (A)",
}

__all__ = [
    "AttentionController",
    "AttentionError",
    "MOOD_SCALE_VALUES",
    "URGENCY_ORDER",
    "copy_to_clipboard",
    "count_answered_dimensions",
    "format_active_review_summary",
    "format_signed_rating",
    "group_items_by_urgency",
    "habit_label_map",
    "main",
    "resolve_attention_token",
    "resolve_mood_kind",
    "run_attention_gui",
    "sort_attention_items",
    "toggle_habit_code",
    "toggle_pill_rating",
]


class AttentionError(RuntimeError):
    """Raised when a Principal Gateway attention API call fails."""


def _candidate_callback_token_paths() -> list[Path]:
    paths: list[Path] = []
    env_path = os.environ.get("MYPAI_BRIDGE_CALLBACK_TOKEN_PATH", "").strip()
    if env_path:
        paths.append(Path(env_path).expanduser())
    paths.append(default_desktop_bridge_socket().parent / "callback.token")
    paths.append(default_xdg_state_home() / "mypai" / "desktop-bridge" / "callback.token")
    return paths


def resolve_attention_token(
    explicit_token: str = "",
    *,
    callback_token_paths: list[Path] | None = None,
    allow_kpxc_fallback: bool = True,
) -> str:
    """Resolve Gateway auth token: explicit arg > host callback.token > env var > host kpxc.

    Prefers the host-only ``0600`` desktop-bridge ``callback.token`` over
    ``PRINCIPAL_GATEWAY_TOKEN`` because bridge-only routes (``/v1/approvals/{id}/resolve``,
    ``/v1/asks/{id}/answer``, ``/v1/ui/tickets``, ``/v1/mood*``) reject the general agent token
    with HTTP 403.
    """
    cleaned = explicit_token.strip()
    if cleaned:
        return cleaned

    candidates = (
        callback_token_paths
        if callback_token_paths is not None
        else _candidate_callback_token_paths()
    )
    for path in candidates:
        try:
            if path.is_file():
                tok = path.read_text(encoding="utf-8").strip()
                if tok:
                    return tok
        except OSError:
            continue

    env_tok = os.environ.get("PRINCIPAL_GATEWAY_TOKEN", "").strip()
    if env_tok:
        return env_tok

    if allow_kpxc_fallback:
        return resolve_gateway_token()
    return ""


def sort_attention_items(items: list[AttentionItemResponse]) -> list[AttentionItemResponse]:
    """Sort items by urgency descending (urgent > normal > low), then created_at ascending."""
    return sorted(
        items,
        key=lambda item: (
            -_URGENCY_RANK.get(item.urgency, 0),
            item.created_at or "",
            item.id,
        ),
    )


def group_items_by_urgency(
    items: list[AttentionItemResponse],
) -> dict[AttentionUrgency, list[AttentionItemResponse]]:
    """Group and sort attention items into ``{'urgent': [...], 'normal': [...], 'low': [...]}``."""
    grouped: dict[AttentionUrgency, list[AttentionItemResponse]] = {
        "urgent": [],
        "normal": [],
        "low": [],
    }
    for item in sort_attention_items(items):
        grouped[item.urgency].append(item)
    return grouped


def copy_to_clipboard(
    text: str,
    *,
    gdk_setter: Callable[[str], bool] | None = None,
    which: Callable[[str], str | None] = shutil.which,
    runner: Callable[..., Any] | None = None,
) -> tuple[bool, str]:
    """Copy text to the Wayland clipboard via ``wl-copy`` with optional GDK fallback."""
    cleaned = text.strip()
    if not cleaned:
        return False, "empty"

    wl_copy = which("wl-copy")
    if wl_copy:
        run_fn = runner or subprocess.run
        try:
            proc = run_fn(
                [wl_copy, "--", cleaned],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5.0,
                check=False,
            )
            if getattr(proc, "returncode", 1) == 0:
                return True, "wl-copy"
        except Exception as exc:
            log.debug("wl-copy failed (%s); falling back to GDK clipboard", exc)

    if gdk_setter is not None:
        try:
            if gdk_setter(cleaned):
                return True, "gdk"
        except Exception as exc:
            log.debug("GDK clipboard copy failed: %s", exc)

    return False, "unavailable"


def resolve_mood_kind(
    raw_kind: str | None,
    *,
    now: datetime | None = None,
) -> MoodReviewKind | None:
    """Resolve ``--mood`` CLI flag (``None``, ``auto``, ``evening``, ``morning``).

    When ``raw_kind == "auto"``, resolves to ``"evening"`` if local hour ``>= 16``
    or ``< 6``, otherwise ``"morning"``.
    """
    if raw_kind is None:
        return None
    cleaned = raw_kind.strip().lower()
    if not cleaned:
        return None
    if cleaned == "auto":
        current = now if now is not None else datetime.now().astimezone()
        return "evening" if (current.hour >= 16 or current.hour < 6) else "morning"
    if cleaned in ("evening", "morning"):
        return cleaned
    raise ValueError(f"Invalid mood review kind {raw_kind!r}; expected auto, evening, or morning")


def format_signed_rating(value: int) -> str:
    """Format a validated non-zero signed rating (``-3..-1``, ``+1..+3``)."""
    resolved = validate_answer_value(value)
    if not isinstance(resolved, int):
        raise ValueError(f"Expected signed integer rating, got {value!r}")
    return f"+{resolved}" if resolved > 0 else str(resolved)


def toggle_pill_rating(
    current: MoodAnswerValue | None,
    clicked: int,
) -> MoodAnswerValue | None:
    """Toggle a rating pill on click; clicking the active pill clears it (zero forbidden)."""
    resolved = validate_answer_value(clicked)
    if resolved is None or resolved == "skip":
        raise ValueError(f"Pill rating must be an integer in {VALID_SIGNED_RATINGS}")
    if current == resolved:
        return None
    return resolved


def toggle_habit_code(
    habits: list[MoodHabitCode],
    code: MoodHabitCode,
    active: bool,
    *,
    kind: MoodReviewKind = "evening",
) -> list[MoodHabitCode]:
    """Return canonical ordered habit codes after setting *code* to *active*."""
    selected = set(habits)
    if active:
        selected.add(code)
    else:
        selected.discard(code)
    allowed = habits_for_kind(kind)
    ordered = [h for h in allowed if h in selected]
    for h in habits:
        if h in selected and h not in ordered:
            ordered.append(h)
    return ordered


def count_answered_dimensions(review: MoodReviewResponse) -> tuple[int, int]:
    """Return ``(answered_count, total_dimensions)`` with safe fallback for fixtures."""
    total = review.total_dimensions or len(dimensions_for_kind(review.kind))
    if review.answered_count > 0 or not review.answers:
        return review.answered_count, total
    return sum(1 for val in review.answers.values() if val is not None), total


def format_active_review_summary(review: MoodReviewResponse) -> str:
    """Format concise active review status line, e.g. ``Evening Review · 4/12 answered``."""
    title = "Evening Review" if review.kind == "evening" else "Morning Review"
    answered, total = count_answered_dimensions(review)
    return f"{title} · {answered}/{total} answered"


def habit_label_map(kind_spec: MoodProtocolKindSpec) -> list[tuple[MoodHabitCode, str]]:
    """Return ordered ``(code, label)`` pairs for a protocol kind with clean fallback."""
    if kind_spec.habits:
        return [(h.code, h.label) for h in kind_spec.habits]
    return [(code, _DEFAULT_HABIT_LABELS[code]) for code in habits_for_kind(kind_spec.kind)]


class AttentionController:
    """Headless HTTP controller backing the GTK4 Quick-Attention GUI."""

    def __init__(
        self,
        *,
        gateway_url: str = DEFAULT_GATEWAY_URL,
        token: str = "",
        http_client: httpx.Client | None = None,
        url_opener: Callable[[str], Any] | None = None,
        capture_runner: Callable[..., Any] | None = None,
        clipboard_copier: Callable[[str], tuple[bool, str]] | None = None,
        timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    ) -> None:
        self._gateway_url = gateway_url.rstrip("/")
        self._token = token.strip()
        self._timeout = max(1.0, float(timeout))
        self._owns_client = http_client is None
        self._client = http_client or httpx.Client(
            base_url=self._gateway_url,
            timeout=self._timeout,
        )
        self._url_opener = url_opener
        self._capture_runner = capture_runner
        self._clipboard_copier = clipboard_copier

    @property
    def gateway_url(self) -> str:
        return self._gateway_url

    def close(self) -> None:
        if self._owns_client:
            self._client.close()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            resp = self._client.request(
                method,
                path,
                params=params,
                json=json_body,
                headers=self._headers(),
            )
        except Exception as exc:
            raise AttentionError(f"Gateway {method} {path} failed: {exc}") from exc

        if resp.status_code >= 400:
            detail = resp.text[:240].strip()
            with contextlib.suppress(Exception):
                body = resp.json()
                if isinstance(body, dict) and body.get("error"):
                    detail = str(body["error"])
            raise AttentionError(
                f"Gateway {method} {path} returned HTTP {resp.status_code}: {detail}"
            )

        if not resp.content:
            return {"ok": True}
        data = resp.json()
        if not isinstance(data, dict):
            raise AttentionError(f"Unexpected non-object JSON from {method} {path}")
        return data

    def fetch_queue(self, *, include_informs: bool = False) -> AttentionQueueResponse:
        """Fetch and validate ``GET /v1/attention``."""
        params: dict[str, Any] | None = {"include_informs": "true"} if include_informs else None
        data = self._request_json("GET", "/v1/attention", params=params)
        queue = AttentionQueueResponse.model_validate(data)
        sorted_items = sort_attention_items(list(queue.items))
        return AttentionQueueResponse(
            count=queue.count,
            urgent_count=queue.urgent_count,
            normal_count=queue.normal_count,
            low_count=queue.low_count,
            items=sorted_items,
        )

    def resolve_approval(
        self,
        approval_id: str,
        decision: Literal["approved", "denied"],
        *,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Resolve an open approval via ``POST /v1/approvals/{id}/resolve``."""
        payload: dict[str, Any] = {
            "decision": decision,
            "resolved_by": "desktop",
        }
        if note and note.strip():
            payload["note"] = note.strip()
        return self._request_json("POST", f"/v1/approvals/{approval_id}/resolve", json_body=payload)

    def fetch_approval_plan(self, approval_id: str) -> ApprovalPlanResponse:
        """Fetch read-only plan preview via ``GET /v1/approvals/{id}/plan``."""
        data = self._request_json("GET", f"/v1/approvals/{approval_id}/plan")
        return ApprovalPlanResponse.model_validate(data)

    def answer_ask(
        self,
        ask_id: str,
        *,
        selected_options: list[str] | None = None,
        answer: str | None = None,
    ) -> dict[str, Any]:
        """Submit an answer to an open ask via ``POST /v1/asks/{id}/answer``."""
        opts = [str(o).strip() for o in (selected_options or []) if str(o).strip()]
        clean_answer = answer.strip() if isinstance(answer, str) and answer.strip() else None
        if clean_answer is None and opts:
            clean_answer = ", ".join(opts)
        payload: dict[str, Any] = {
            "selected_options": opts,
            "answer": clean_answer,
            "resolved_by": "desktop",
        }
        return self._request_json("POST", f"/v1/asks/{ask_id}/answer", json_body=payload)

    def approve_board_plan(self, card_id: str) -> dict[str, Any]:
        """Approve a Work-Board card's plan gate via ``POST /v1/board/cards/{id}/approve-plan``."""
        return self._request_json("POST", f"/v1/board/cards/{card_id}/approve-plan", json_body={})

    def ship_board_card(self, card_id: str) -> dict[str, Any]:
        """Approve & ship a Work-Board review gate via ``POST /v1/board/cards/{id}/ship``."""
        return self._request_json("POST", f"/v1/board/cards/{card_id}/ship", json_body={})

    def mark_inform_read(self, inform_id: str) -> dict[str, Any]:
        """Mark an inform read via ``POST /v1/informs/{id}/read``."""
        return self._request_json(
            "POST",
            f"/v1/informs/{inform_id}/read",
            json_body={"read_channel": "desktop"},
        )

    def open_webui(self, next_path: str = "/ui") -> dict[str, Any]:
        """Mint a 30s UI launch ticket (falling back to direct URL) and open in the browser."""
        clean_next = (
            next_path.strip() if isinstance(next_path, str) and next_path.strip() else "/ui"
        )
        url = f"{self._gateway_url}{clean_next}"
        try:
            res = self._request_json("POST", "/v1/ui/tickets", json_body={"next": clean_next})
            if isinstance(res.get("url"), str) and res["url"].strip():
                url = res["url"].strip()
        except AttentionError:
            log.debug("UI ticket mint failed; falling back to %s", url)

        try:
            if self._url_opener is not None:
                self._url_opener(url)
            else:
                subprocess.Popen(
                    ["xdg-open", url],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                )
            return {"ok": True, "url": url}
        except Exception as exc:
            return {"ok": False, "url": url, "error": str(exc)}

    def _resolve_capture_command(self) -> list[str]:
        bin_path = shutil.which("mypai-capture")
        if not bin_path:
            candidate = Path.home() / ".local" / "bin" / "mypai-capture"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                bin_path = str(candidate)
        base = [bin_path] if bin_path else [sys.executable, "-m", "mypai.desktop.capture"]
        return [*base, "--upload", "--gateway-url", self._gateway_url]

    def capture_screen(
        self,
        *,
        timeout: float = 120.0,
        copy_clipboard: bool = True,
        gdk_clipboard_setter: Callable[[str], bool] | None = None,
    ) -> dict[str, Any]:
        """Invoke ``mypai-capture --upload`` and copy the returned ``AT-*`` ID to clipboard."""
        cmd = self._resolve_capture_command()
        env = dict(os.environ)
        if self._token:
            env["PRINCIPAL_GATEWAY_TOKEN"] = self._token
        src_dir = str(Path(__file__).resolve().parent.parent.parent)
        existing_py = env.get("PYTHONPATH", "")
        if src_dir not in existing_py.split(os.pathsep):
            env["PYTHONPATH"] = f"{src_dir}{os.pathsep}{existing_py}" if existing_py else src_dir

        run_fn = self._capture_runner or subprocess.run
        try:
            proc = run_fn(
                cmd,
                capture_output=True,
                text=True,
                timeout=max(5.0, float(timeout)),
                env=env,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise AttentionError("Screen capture timed out") from exc
        except Exception as exc:
            raise AttentionError(f"Failed to invoke mypai-capture: {exc}") from exc

        if proc.returncode == 2:
            return {"ok": False, "cancelled": True, "error": "Screen capture cancelled"}

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            for prefix in ("error:", "forbidden:"):
                if detail.lower().startswith(prefix):
                    detail = detail[len(prefix) :].strip()
                    break
            raise AttentionError(detail or f"mypai-capture exited with code {proc.returncode}")

        try:
            payload = json.loads(proc.stdout or "{}")
        except json.JSONDecodeError as exc:
            raise AttentionError(f"Invalid JSON from mypai-capture: {exc}") from exc

        if not isinstance(payload, dict):
            raise AttentionError("Unexpected non-object JSON from mypai-capture")

        attachment_id = str(payload.get("attachment_id") or "").strip()
        if not attachment_id:
            raise AttentionError("mypai-capture --upload returned no attachment_id")

        copied = False
        clipboard_backend = "skipped"
        if copy_clipboard:
            if self._clipboard_copier is not None:
                copied, clipboard_backend = self._clipboard_copier(attachment_id)
            else:
                copied, clipboard_backend = copy_to_clipboard(
                    attachment_id, gdk_setter=gdk_clipboard_setter
                )

        return {
            "ok": True,
            "cancelled": False,
            "attachment_id": attachment_id,
            "path": str(payload.get("path") or ""),
            "copied": copied,
            "clipboard_backend": clipboard_backend,
        }

    def fetch_mood_state(self) -> MoodStateResponse:
        """Fetch and validate ``GET /v1/mood`` (bridge-only)."""
        data = self._request_json("GET", "/v1/mood")
        try:
            return MoodStateResponse.model_validate(data)
        except Exception as exc:
            raise AttentionError(f"Invalid MoodStateResponse from GET /v1/mood: {exc}") from exc

    def start_mood_review(
        self,
        kind: MoodReviewKind = "evening",
        *,
        notify_signal: bool = False,
        source: str = "desktop",
        recap_markdown: str = "",
    ) -> MoodReviewResponse:
        """Start or resume an active Mood Review via ``POST /v1/mood/reviews``."""
        req = MoodStartRequest(
            kind=kind,
            notify_signal=notify_signal,
            source=source,
            recap_markdown=recap_markdown,
        )
        payload: dict[str, Any] = {
            "kind": req.kind,
            "notify_signal": req.notify_signal,
            "source": req.source,
        }
        if req.recap_markdown:
            payload["recap_markdown"] = req.recap_markdown
        data = self._request_json("POST", "/v1/mood/reviews", json_body=payload)
        try:
            return MoodReviewResponse.model_validate(data)
        except Exception as exc:
            raise AttentionError(
                f"Invalid MoodReviewResponse from POST /v1/mood/reviews: {exc}"
            ) from exc

    def patch_mood_review(
        self,
        review_id: str,
        *,
        answers: dict[str, MoodAnswerValue | None] | None = None,
        notes: dict[str, str | None] | None = None,
        session_note: str | None = None,
        habits: list[MoodHabitCode] | None = None,
    ) -> MoodReviewResponse:
        """Merge partial answers, notes, or habits via ``PATCH /v1/mood/reviews/{id}``."""
        rid = review_id.strip()
        if not rid:
            raise AttentionError("review_id must not be empty")
        req = MoodPatchRequest(
            answers=answers,
            notes=notes,
            session_note=session_note,
            habits=habits,
        )
        payload: dict[str, Any] = {}
        if req.answers is not None:
            payload["answers"] = req.answers
        if req.notes is not None:
            payload["notes"] = req.notes
        if req.session_note is not None:
            payload["session_note"] = req.session_note
        if req.habits is not None:
            payload["habits"] = req.habits
        path = f"/v1/mood/reviews/{quote(rid, safe='')}"
        data = self._request_json("PATCH", path, json_body=payload)
        try:
            return MoodReviewResponse.model_validate(data)
        except Exception as exc:
            raise AttentionError(f"Invalid MoodReviewResponse from PATCH {path}: {exc}") from exc

    def submit_mood_review(self, review_id: str) -> MoodSubmitResponse:
        """Commit an active Mood Review atomically via ``POST /v1/mood/reviews/{id}/submit``."""
        rid = review_id.strip()
        if not rid:
            raise AttentionError("review_id must not be empty")
        path = f"/v1/mood/reviews/{quote(rid, safe='')}/submit"
        data = self._request_json("POST", path, json_body={})
        try:
            return MoodSubmitResponse.model_validate(data)
        except Exception as exc:
            raise AttentionError(f"Invalid MoodSubmitResponse from POST {path}: {exc}") from exc

    def cancel_mood_review(self, review_id: str) -> MoodCancelResponse:
        """Cancel an active Mood Review via ``POST /v1/mood/reviews/{id}/cancel``."""
        rid = review_id.strip()
        if not rid:
            raise AttentionError("review_id must not be empty")
        path = f"/v1/mood/reviews/{quote(rid, safe='')}/cancel"
        data = self._request_json("POST", path, json_body={})
        try:
            return MoodCancelResponse.model_validate(data)
        except Exception as exc:
            raise AttentionError(f"Invalid MoodCancelResponse from POST {path}: {exc}") from exc


def _kind_label(kind: str) -> str:
    return {
        "approval": "APPROVAL",
        "ask": "ASK",
        "board_plan": "PLAN GATE",
        "board_review": "REVIEW GATE",
        "inform": "INFORM",
    }.get(kind, kind.upper())


def _urgency_section_title(urgency: AttentionUrgency, count: int) -> str:
    label = {"urgent": "Urgent", "normal": "Normal", "low": "Low"}[urgency]
    return f"{label} ({count})"


def _clear_box(box: Any) -> None:
    if box is None:
        return
    child = box.get_first_child()
    while child is not None:
        nxt = child.get_next_sibling()
        box.remove(child)
        child = nxt


def _build_scrolled_page(Adw: Any, Gtk: Any, *, max_width: int = 740) -> tuple[Any, Any]:
    scroller = Gtk.ScrolledWindow()
    scroller.set_vexpand(True)
    scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

    clamp = Adw.Clamp()
    clamp.set_maximum_size(max_width)
    clamp.set_margin_top(16)
    clamp.set_margin_bottom(24)
    clamp.set_margin_start(16)
    clamp.set_margin_end(16)

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
    clamp.set_child(box)
    scroller.set_child(clamp)
    return scroller, box


def run_attention_gui(
    controller: AttentionController,
    *,
    include_informs: bool = False,
    initial_mood_kind: MoodReviewKind | None = None,
) -> int:
    """Launch the native GTK4/Libadwaita Quick-Attention & Mood Review window."""
    gi: Any = importlib.import_module("gi")
    gi.require_version("Gdk", "4.0")
    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    Adw: Any = importlib.import_module("gi.repository.Adw")
    Gdk: Any = importlib.import_module("gi.repository.Gdk")
    Gio: Any = importlib.import_module("gi.repository.Gio")
    GLib: Any = importlib.import_module("gi.repository.GLib")
    Gtk: Any = importlib.import_module("gi.repository.Gtk")

    def _copy_via_gdk_clipboard(text: str) -> bool:
        try:
            display = Gdk.Display.get_default()
            if display is None:
                return False
            clipboard = display.get_clipboard()
            if clipboard is None:
                return False
            clipboard.set(text)
            return True
        except Exception:
            return False

    class _AttentionApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(
                application_id="dev.mypai.Attention",
                flags=Gio.ApplicationFlags.FLAGS_NONE,
            )
            self._win: Any = None
            self._title_widget: Any = None
            self._toast_overlay: Any = None
            self._view_stack: Any = None
            self._queue_page: Any = None
            self._mood_page: Any = None
            self._content_box: Any = None
            self._mood_box: Any = None
            self._spinner: Any = None
            self._capture_btn: Any = None
            self._pending_loads: int = 0

            self._last_queue: AttentionQueueResponse | None = None
            self._queue_error: str | None = None

            self._selected_mood_kind: MoodReviewKind = initial_mood_kind or "evening"
            self._mood_state: MoodStateResponse | None = None
            self._mood_error: str | None = None
            self._mood_submit_result: MoodSubmitResponse | None = None

            self._draft_answers: dict[str, MoodAnswerValue | None] = {}
            self._draft_notes: dict[str, str] = {}
            self._draft_session_note: str = ""
            self._draft_habits: list[MoodHabitCode] = []

            self._pending_answers: dict[str, MoodAnswerValue | None] = {}
            self._pending_notes: dict[str, str | None] = {}
            self._pending_session_note: str | None = None
            self._pending_habits: list[MoodHabitCode] | None = None
            self._mood_sync_in_flight: bool = False
            self._mood_debounce_id: int | None = None
            self._updating_mood_widgets: bool = False

            self._mood_progress_lbl: Any = None
            self._mood_save_btn: Any = None
            self._mood_cancel_btn: Any = None
            self._mood_start_btn: Any = None
            self._mood_dim_entries: dict[str, Any] = {}
            self._mood_session_entry: Any = None

        def do_activate(self) -> None:
            if self._win is not None:
                self._win.present()
                self._refresh_async()
                return

            win = Adw.ApplicationWindow(application=self)
            self._win = win
            win.set_title("MyPAI Attention")
            win.set_default_size(780, 720)
            win.set_resizable(True)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)

            view_stack = Adw.ViewStack()
            self._view_stack = view_stack

            queue_scroller, content_box = _build_scrolled_page(Adw, Gtk, max_width=740)
            self._content_box = content_box
            self._queue_page = view_stack.add_titled_with_icon(
                queue_scroller, "queue", "Queue", "view-list-symbolic"
            )

            mood_scroller, mood_box = _build_scrolled_page(Adw, Gtk, max_width=740)
            self._mood_box = mood_box
            self._mood_page = view_stack.add_titled_with_icon(
                mood_scroller, "mood", "Mood", "face-smile-symbolic"
            )

            if initial_mood_kind is not None:
                view_stack.set_visible_child_name("mood")
            view_stack.connect("notify::visible-child-name", lambda *_a: self._update_subtitle())

            header = Adw.HeaderBar()
            title_widget = Adw.WindowTitle(title="MyPAI Attention", subtitle="Loading…")
            self._title_widget = title_widget
            header.set_title_widget(title_widget)

            refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
            refresh_btn.set_tooltip_text("Refresh Queue and Mood Review")
            refresh_btn.connect("clicked", lambda _b: self._refresh_async())
            header.pack_start(refresh_btn)

            switcher = Adw.ViewSwitcher()
            switcher.set_stack(view_stack)
            switcher.set_policy(Adw.ViewSwitcherPolicy.WIDE)
            header.pack_start(switcher)

            spinner = Gtk.Spinner()
            self._spinner = spinner
            header.pack_start(spinner)

            webui_btn = Gtk.Button(label="Open WebUI")
            webui_btn.set_tooltip_text("Open Principal Gateway Control Plane in browser")
            webui_btn.connect("clicked", lambda _b: self._open_webui_async("/ui"))
            header.pack_end(webui_btn)

            capture_btn = Gtk.Button(label="Capture Screen")
            capture_btn.set_tooltip_text(
                "Capture interactive screenshot (mypai-capture --upload) and copy AT-ID"
            )
            capture_btn.connect("clicked", lambda _b: self._capture_screen_async())
            self._capture_btn = capture_btn
            header.pack_end(capture_btn)

            root.append(header)

            toast_overlay = Adw.ToastOverlay()
            self._toast_overlay = toast_overlay
            toast_overlay.set_vexpand(True)
            toast_overlay.set_child(view_stack)
            root.append(toast_overlay)

            win.set_content(root)
            win.present()
            self._refresh_async()

        def _toast(self, message: str) -> None:
            if self._toast_overlay is not None:
                self._toast_overlay.add_toast(Adw.Toast.new(message))

        def _clear_content(self) -> None:
            _clear_box(self._content_box)

        def _begin_load(self) -> None:
            self._pending_loads += 1
            if self._spinner is not None:
                self._spinner.start()

        def _end_load(self) -> None:
            self._pending_loads = max(0, self._pending_loads - 1)
            if self._pending_loads == 0 and self._spinner is not None:
                self._spinner.stop()

        def _update_subtitle(self) -> None:
            if self._title_widget is None:
                return
            visible = (
                self._view_stack.get_visible_child_name()
                if self._view_stack is not None
                else "queue"
            )
            if visible == "mood":
                if self._mood_error:
                    self._title_widget.set_subtitle("Mood unavailable")
                    return
                active = self._active_review(self._selected_mood_kind)
                if active is not None:
                    self._title_widget.set_subtitle(format_active_review_summary(active))
                    return
                kind_name = "Evening" if self._selected_mood_kind == "evening" else "Morning"
                self._title_widget.set_subtitle(f"{kind_name} Mood Review")
                return

            if self._queue_error:
                self._title_widget.set_subtitle("Gateway unreachable")
                return
            if self._last_queue is None:
                self._title_widget.set_subtitle("Loading…")
                return
            if self._last_queue.count == 0:
                self._title_widget.set_subtitle("All clear")
                return
            parts = [f"{self._last_queue.count} open"]
            if self._last_queue.urgent_count:
                parts.append(f"{self._last_queue.urgent_count} urgent")
            self._title_widget.set_subtitle(" • ".join(parts))

        def _run_bg(
            self,
            work: Callable[[], Any],
            on_ok: Callable[[Any], Any],
            on_err: Callable[[Exception], Any] | None = None,
        ) -> None:
            def _dispatch_ok(res: Any) -> bool:
                on_ok(res)
                return False

            def _dispatch_err(exc: Exception) -> bool:
                if on_err is not None:
                    on_err(exc)
                else:
                    self._toast(str(exc))
                return False

            def _worker() -> None:
                try:
                    result = work()
                except Exception as exc:
                    GLib.idle_add(_dispatch_err, exc)
                    return
                GLib.idle_add(_dispatch_ok, result)

            threading.Thread(target=_worker, daemon=True).start()

        def _open_webui_async(self, next_path: str) -> None:
            self._run_bg(
                lambda: controller.open_webui(next_path),
                lambda res: (
                    self._toast(f"Could not open WebUI: {res.get('error')}")
                    if not res.get("ok")
                    else None
                ),
            )

        def _capture_screen_async(self) -> None:
            if self._capture_btn is not None:
                self._capture_btn.set_sensitive(False)
            if self._spinner is not None:
                self._spinner.start()

            def _finish_ui() -> None:
                if self._capture_btn is not None:
                    self._capture_btn.set_sensitive(True)
                if self._spinner is not None and self._pending_loads == 0:
                    self._spinner.stop()

            def _ok(res: dict[str, Any]) -> None:
                _finish_ui()
                if res.get("cancelled"):
                    self._toast("Screen capture cancelled")
                    return
                att_id = str(res.get("attachment_id") or "").strip()
                copied = bool(res.get("copied"))
                if att_id and not copied:
                    copied = _copy_via_gdk_clipboard(att_id)
                if copied:
                    self._toast(f"Captured {att_id} (copied to clipboard)")
                else:
                    self._toast(f"Captured {att_id}")

            def _err(exc: Exception) -> None:
                _finish_ui()
                self._toast(f"Capture failed: {exc}")

            self._run_bg(
                lambda: controller.capture_screen(copy_clipboard=True),
                _ok,
                _err,
            )

        def _refresh_async(self) -> None:
            self._refresh_queue_async()
            self._refresh_mood_async()

        def _refresh_queue_async(self) -> None:
            self._begin_load()

            def _ok(queue: AttentionQueueResponse) -> None:
                self._end_load()
                self._queue_error = None
                self._last_queue = queue
                self._render_queue(queue)
                self._update_subtitle()

            def _err(exc: Exception) -> None:
                self._end_load()
                self._queue_error = str(exc)
                self._last_queue = None
                self._render_error(str(exc))
                self._update_subtitle()

            self._run_bg(
                lambda: controller.fetch_queue(include_informs=include_informs),
                _ok,
                _err,
            )

        def _refresh_mood_async(self) -> None:
            self._begin_load()

            def _ok(state: MoodStateResponse) -> None:
                self._end_load()
                self._mood_error = None
                self._mood_state = state
                self._sync_draft_from_state()
                self._render_mood()
                if self._last_queue is not None:
                    self._render_queue(self._last_queue)
                self._update_subtitle()

            def _err(exc: Exception) -> None:
                self._end_load()
                self._mood_error = str(exc)
                self._render_mood_error(str(exc))
                self._update_subtitle()

            self._run_bg(
                controller.fetch_mood_state,
                _ok,
                _err,
            )

        def _active_review(self, kind: MoodReviewKind | None = None) -> MoodReviewResponse | None:
            if self._mood_state is None:
                return None
            target = kind or self._selected_mood_kind
            review = self._mood_state.active_reviews.get(target)
            if review is not None and review.status == "active":
                return review
            return None

        def _ordered_active_reviews(self) -> list[MoodReviewResponse]:
            if self._mood_state is None or not self._mood_state.enabled:
                return []
            ordered: list[MoodReviewResponse] = []
            for kind in ("evening", "morning"):
                rev = self._mood_state.active_reviews.get(kind)
                if rev is not None and rev.status == "active":
                    ordered.append(rev)
            return ordered

        def _sync_draft_from_state(self) -> None:
            active = self._active_review(self._selected_mood_kind)
            if active is None:
                self._draft_answers = {}
                self._draft_notes = {}
                self._draft_session_note = ""
                self._draft_habits = []
            else:
                self._draft_answers = dict(active.answers)
                self._draft_notes = dict(active.notes)
                self._draft_session_note = active.session_note
                self._draft_habits = list(active.habits)
            self._pending_answers = {}
            self._pending_notes = {}
            self._pending_session_note = None
            self._pending_habits = None

        def _render_error(self, message: str) -> None:
            self._clear_content()
            if self._queue_page is not None:
                self._queue_page.set_badge_number(0)
            page = Adw.StatusPage()
            page.set_icon_name("network-error-symbolic")
            page.set_title("Unable to load Attention Queue")
            page.set_description(message)
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("suggested-action")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self._refresh_queue_async())
            page.set_child(retry_btn)
            self._content_box.append(page)

        def _build_active_mood_banner(self, review: MoodReviewResponse) -> Any:
            card = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            card.add_css_class("card")
            inner = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
            inner.set_margin_top(12)
            inner.set_margin_bottom(12)
            inner.set_margin_start(16)
            inner.set_margin_end(16)
            inner.set_hexpand(True)

            text_box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
            text_box.set_hexpand(True)
            cap = Gtk.Label(label="ACTIVE MOOD REVIEW")
            cap.set_xalign(0.0)
            cap.add_css_class("caption")
            cap.add_css_class("dim-label")
            text_box.append(cap)

            summary_lbl = Gtk.Label(label=format_active_review_summary(review))
            summary_lbl.set_xalign(0.0)
            summary_lbl.add_css_class("title-4")
            text_box.append(summary_lbl)
            inner.append(text_box)

            open_btn = Gtk.Button(label="Open Mood Form")
            open_btn.add_css_class("suggested-action")
            open_btn.set_valign(Gtk.Align.CENTER)
            open_btn.connect("clicked", lambda _b, k=review.kind: self._open_mood_tab(k))
            inner.append(open_btn)

            card.append(inner)
            return card

        def _open_mood_tab(self, kind: MoodReviewKind) -> None:
            if self._selected_mood_kind != kind:
                self._switch_mood_kind(kind)
            if self._view_stack is not None:
                self._view_stack.set_visible_child_name("mood")
            self._update_subtitle()

        def _render_queue(self, queue: AttentionQueueResponse) -> None:
            self._clear_content()
            if self._queue_page is not None:
                self._queue_page.set_badge_number(queue.count)

            for review in self._ordered_active_reviews():
                self._content_box.append(self._build_active_mood_banner(review))

            if not queue.items:
                page = Adw.StatusPage()
                page.set_icon_name("object-select-symbolic")
                page.set_title("All Clear")
                page.set_description("No pending approvals, asks, or board gates.")
                self._content_box.append(page)
                return

            grouped = group_items_by_urgency(queue.items)
            for urgency in URGENCY_ORDER:
                items = grouped[urgency]
                if not items:
                    continue
                sec_lbl = Gtk.Label(label=_urgency_section_title(urgency, len(items)))
                sec_lbl.set_xalign(0.0)
                sec_lbl.add_css_class("title-3")
                if urgency == "urgent":
                    sec_lbl.add_css_class("error")
                self._content_box.append(sec_lbl)

                for item in items:
                    self._content_box.append(self._build_item_card(item))

        def _open_plan_preview_dialog(self, approval_id: str, title: str) -> None:
            def _show(plan: ApprovalPlanResponse) -> None:
                dlg = Adw.Window()
                dlg.set_transient_for(self._win)
                dlg.set_modal(True)
                dlg.set_title(f"Plan Preview — {title}")
                dlg.set_default_size(680, 560)

                box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
                hdr = Adw.HeaderBar()
                box.append(hdr)

                path_lbl = Gtk.Label(
                    label=f"{plan.plan_file_path}{' (truncated)' if plan.truncated else ''}"
                )
                path_lbl.set_xalign(0.0)
                path_lbl.set_margin_top(10)
                path_lbl.set_margin_bottom(6)
                path_lbl.set_margin_start(14)
                path_lbl.set_margin_end(14)
                path_lbl.add_css_class("dim-label")
                path_lbl.set_selectable(True)
                box.append(path_lbl)

                sc = Gtk.ScrolledWindow()
                sc.set_vexpand(True)
                sc.set_policy(Gtk.PolicyType.AUTOMATIC, Gtk.PolicyType.AUTOMATIC)
                tv = Gtk.TextView()
                tv.set_editable(False)
                tv.set_monospace(True)
                tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
                tv.set_top_margin(12)
                tv.set_bottom_margin(16)
                tv.set_left_margin(14)
                tv.set_right_margin(14)
                tv.get_buffer().set_text(plan.content)
                sc.set_child(tv)
                box.append(sc)

                dlg.set_content(box)
                dlg.present()

            self._run_bg(
                lambda: controller.fetch_approval_plan(approval_id),
                _show,
                lambda exc: self._toast(f"Plan preview failed: {exc}"),
            )

        def _build_item_card(self, item: AttentionItemResponse) -> Any:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=10)
            card.add_css_class("card")
            card.set_margin_bottom(4)
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            inner.set_margin_top(14)
            inner.set_margin_bottom(14)
            inner.set_margin_start(16)
            inner.set_margin_end(16)
            card.append(inner)

            meta_parts = [_kind_label(item.kind), item.short_id]
            if item.risk == "high":
                meta_parts.insert(0, "HIGH RISK")
            if item.source:
                meta_parts.append(item.source)
            meta_lbl = Gtk.Label(label=" • ".join(meta_parts))
            meta_lbl.set_xalign(0.0)
            meta_lbl.add_css_class("caption")
            meta_lbl.add_css_class("dim-label")
            if item.risk == "high" or item.urgency == "urgent":
                meta_lbl.add_css_class("error")
            inner.append(meta_lbl)

            title_lbl = Gtk.Label(label=item.title)
            title_lbl.set_xalign(0.0)
            title_lbl.set_wrap(True)
            title_lbl.set_selectable(True)
            title_lbl.add_css_class("title-4")
            inner.append(title_lbl)

            if item.summary:
                sum_lbl = Gtk.Label(label=item.summary)
                sum_lbl.set_xalign(0.0)
                sum_lbl.set_wrap(True)
                sum_lbl.set_selectable(True)
                inner.append(sum_lbl)

            action_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            action_box.set_margin_top(4)

            if item.kind == "approval":
                approve_btn = Gtk.Button(label="Approve")
                approve_btn.add_css_class("suggested-action")
                deny_btn = Gtk.Button(label="Deny")
                deny_btn.add_css_class("destructive-action")

                def _resolve(decision: Literal["approved", "denied"]) -> None:
                    approve_btn.set_sensitive(False)
                    deny_btn.set_sensitive(False)
                    self._run_bg(
                        lambda: controller.resolve_approval(item.id, decision),
                        lambda _r: (
                            self._toast(f"{item.short_id}: {decision}"),
                            self._refresh_async(),
                        ),
                        lambda exc: (
                            approve_btn.set_sensitive(True),
                            deny_btn.set_sensitive(True),
                            self._toast(str(exc)),
                        ),
                    )

                approve_btn.connect("clicked", lambda _b: _resolve("approved"))
                deny_btn.connect("clicked", lambda _b: _resolve("denied"))
                action_box.append(approve_btn)
                action_box.append(deny_btn)

                if item.plan_file_path:
                    plan_btn = Gtk.Button(label="Preview Plan")
                    plan_btn.connect(
                        "clicked",
                        lambda _b, aid=item.id, t=item.title: self._open_plan_preview_dialog(
                            aid, t
                        ),
                    )
                    action_box.append(plan_btn)
                inner.append(action_box)

            elif item.kind == "ask":
                if item.options and not item.allow_multiple:
                    opt_row = Gtk.FlowBox()
                    opt_row.set_selection_mode(Gtk.SelectionMode.NONE)
                    opt_row.set_row_spacing(6)
                    opt_row.set_column_spacing(6)
                    for opt in item.options:
                        btn = Gtk.Button(label=opt)
                        btn.connect(
                            "clicked",
                            lambda _b, o=opt, aid=item.id, sid=item.short_id: self._run_bg(
                                lambda: controller.answer_ask(aid, selected_options=[o], answer=o),
                                lambda _r: (self._toast(f"{sid}: answered"), self._refresh_async()),
                            ),
                        )
                        opt_row.append(btn)
                    inner.append(opt_row)
                elif item.options and item.allow_multiple:
                    checks: list[tuple[str, Any]] = []
                    for opt in item.options:
                        cb = Gtk.CheckButton(label=opt)
                        inner.append(cb)
                        checks.append((opt, cb))
                    sub_btn = Gtk.Button(label="Submit Selection")
                    sub_btn.add_css_class("suggested-action")
                    sub_btn.connect(
                        "clicked",
                        lambda _b, ch=checks, aid=item.id, sid=item.short_id: self._run_bg(
                            lambda: controller.answer_ask(
                                aid, selected_options=[o for o, c in ch if c.get_active()]
                            ),
                            lambda _r: (self._toast(f"{sid}: answered"), self._refresh_async()),
                        ),
                    )
                    action_box.append(sub_btn)
                    inner.append(action_box)

                if item.free_text or not item.options:
                    entry_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
                    entry = Gtk.Entry()
                    entry.set_hexpand(True)
                    entry.set_placeholder_text("Type your answer…")
                    send_btn = Gtk.Button(label="Send")
                    send_btn.add_css_class("suggested-action")

                    def _send_text(
                        _w: Any, ent: Any = entry, aid: str = item.id, sid: str = item.short_id
                    ) -> None:
                        text = ent.get_text().strip()
                        if not text:
                            return
                        ent.set_sensitive(False)
                        send_btn.set_sensitive(False)
                        self._run_bg(
                            lambda: controller.answer_ask(aid, answer=text),
                            lambda _r: (self._toast(f"{sid}: answered"), self._refresh_async()),
                            lambda exc: (
                                ent.set_sensitive(True),
                                send_btn.set_sensitive(True),
                                self._toast(str(exc)),
                            ),
                        )

                    entry.connect("activate", _send_text)
                    send_btn.connect("clicked", _send_text)
                    entry_row.append(entry)
                    entry_row.append(send_btn)
                    inner.append(entry_row)

            elif item.kind == "board_plan":
                approve_btn = Gtk.Button(label="Approve Plan")
                approve_btn.add_css_class("suggested-action")
                approve_btn.connect(
                    "clicked",
                    lambda _b, cid=item.id, sid=item.short_id: self._run_bg(
                        lambda: controller.approve_board_plan(cid),
                        lambda _r: (self._toast(f"{sid}: plan approved"), self._refresh_async()),
                    ),
                )
                action_box.append(approve_btn)
                open_btn = Gtk.Button(label="Open WebUI")
                open_btn.connect("clicked", lambda _b: self._open_webui_async("/ui#board"))
                action_box.append(open_btn)
                inner.append(action_box)

            elif item.kind == "board_review":
                ship_btn = Gtk.Button(label="Ship")
                ship_btn.add_css_class("suggested-action")
                ship_btn.connect(
                    "clicked",
                    lambda _b, cid=item.id, sid=item.short_id: self._run_bg(
                        lambda: controller.ship_board_card(cid),
                        lambda _r: (self._toast(f"{sid}: shipping"), self._refresh_async()),
                    ),
                )
                action_box.append(ship_btn)
                open_btn = Gtk.Button(label="Open WebUI")
                open_btn.connect("clicked", lambda _b: self._open_webui_async("/ui#board"))
                action_box.append(open_btn)
                inner.append(action_box)

            else:
                read_btn = Gtk.Button(label="Mark Read")
                read_btn.connect(
                    "clicked",
                    lambda _b, iid=item.id, sid=item.short_id: self._run_bg(
                        lambda: controller.mark_inform_read(iid),
                        lambda _r: (self._toast(f"{sid}: marked read"), self._refresh_async()),
                    ),
                )
                action_box.append(read_btn)
                open_btn = Gtk.Button(label="Open WebUI")
                open_btn.connect("clicked", lambda _b: self._open_webui_async("/ui"))
                action_box.append(open_btn)
                inner.append(action_box)

            return card

        def _clear_mood(self) -> None:
            _clear_box(self._mood_box)
            self._mood_progress_lbl = None
            self._mood_save_btn = None
            self._mood_cancel_btn = None
            self._mood_start_btn = None
            self._mood_dim_entries = {}
            self._mood_session_entry = None

        def _render_mood_error(self, message: str) -> None:
            self._clear_mood()
            if self._mood_page is not None:
                self._mood_page.set_needs_attention(False)
            page = Adw.StatusPage()
            page.set_icon_name("network-error-symbolic")
            page.set_title("Unable to load Mood Review")
            page.set_description(message)
            retry_btn = Gtk.Button(label="Retry")
            retry_btn.add_css_class("suggested-action")
            retry_btn.set_halign(Gtk.Align.CENTER)
            retry_btn.connect("clicked", lambda _b: self._refresh_mood_async())
            page.set_child(retry_btn)
            self._mood_box.append(page)

        def _cancel_mood_debounce(self) -> None:
            if self._mood_debounce_id is not None:
                source_remove = getattr(GLib, "source_remove", None)
                if callable(source_remove):
                    with contextlib.suppress(Exception):
                        source_remove(self._mood_debounce_id)
                self._mood_debounce_id = None

        def _stage_note_entries_to_pending(self) -> None:
            for code, entry in self._mood_dim_entries.items():
                text = str(entry.get_text() or "").replace("\x00", "").strip()
                if text != self._draft_notes.get(code, ""):
                    self._draft_notes[code] = text
                    self._pending_notes[code] = text or None
            if self._mood_session_entry is not None:
                stext = str(self._mood_session_entry.get_text() or "").replace("\x00", "").strip()
                if stext != self._draft_session_note:
                    self._draft_session_note = stext
                    self._pending_session_note = stext

        def _schedule_note_debounce(self) -> None:
            self._cancel_mood_debounce()
            timeout_add = getattr(GLib, "timeout_add", None)
            if not callable(timeout_add):
                self._stage_note_entries_to_pending()
                self._flush_mood_sync()
                return

            def _fire() -> bool:
                self._mood_debounce_id = None
                self._stage_note_entries_to_pending()
                self._flush_mood_sync()
                return False

            self._mood_debounce_id = timeout_add(450, _fire)

        def _has_pending_mood_patch(self) -> bool:
            return bool(
                self._pending_answers
                or self._pending_notes
                or self._pending_session_note is not None
                or self._pending_habits is not None
            )

        def _pop_pending_mood_patch(self) -> dict[str, Any]:
            patch: dict[str, Any] = {}
            if self._pending_answers:
                patch["answers"] = dict(self._pending_answers)
                self._pending_answers.clear()
            if self._pending_notes:
                patch["notes"] = dict(self._pending_notes)
                self._pending_notes.clear()
            if self._pending_session_note is not None:
                patch["session_note"] = self._pending_session_note
                self._pending_session_note = None
            if self._pending_habits is not None:
                patch["habits"] = list(self._pending_habits)
                self._pending_habits = None
            return patch

        def _update_mood_controls(self) -> None:
            kind = self._selected_mood_kind
            active = self._active_review(kind)
            total = (
                active.total_dimensions
                if active is not None and active.total_dimensions > 0
                else len(dimensions_for_kind(kind))
            )
            answered = sum(1 for val in self._draft_answers.values() if val is not None)
            kind_title = "Evening" if kind == "evening" else "Morning"
            if self._mood_progress_lbl is not None:
                if active is not None or answered > 0 or self._draft_habits:
                    self._mood_progress_lbl.set_label(
                        f"{kind_title} Review · {answered}/{total} answered"
                    )
                else:
                    self._mood_progress_lbl.set_label(
                        f"{kind_title} · Not started (tap any rating or habit to start)"
                    )
            if self._mood_cancel_btn is not None:
                self._mood_cancel_btn.set_sensitive(active is not None)
            if self._mood_start_btn is not None:
                self._mood_start_btn.set_label(
                    f"Resume {kind_title}" if active is not None else f"Start {kind_title}"
                )
                self._mood_start_btn.set_sensitive(active is None)

        def _flush_mood_sync(self) -> None:
            if self._mood_sync_in_flight or not self._has_pending_mood_patch():
                return
            kind = self._selected_mood_kind
            patch_kwargs = self._pop_pending_mood_patch()
            active = self._active_review(kind)
            review_id = active.id if active is not None else None
            self._mood_sync_in_flight = True

            def _work() -> MoodReviewResponse:
                rid = review_id
                if rid is None:
                    started = controller.start_mood_review(
                        kind, notify_signal=False, source="desktop"
                    )
                    rid = started.id
                return controller.patch_mood_review(rid, **patch_kwargs)

            def _ok(updated: MoodReviewResponse) -> None:
                self._mood_sync_in_flight = False
                if self._mood_state is not None:
                    self._mood_state.active_reviews[updated.kind] = updated
                if self._mood_page is not None:
                    self._mood_page.set_needs_attention(bool(self._ordered_active_reviews()))
                if self._last_queue is not None:
                    self._render_queue(self._last_queue)
                if self._selected_mood_kind == updated.kind:
                    self._update_mood_controls()
                    self._update_subtitle()
                    if self._has_pending_mood_patch():
                        self._flush_mood_sync()

            def _err(exc: Exception) -> None:
                self._mood_sync_in_flight = False
                self._toast(f"Mood sync failed: {exc}")

            self._run_bg(_work, _ok, _err)

        def _switch_mood_kind(self, kind: MoodReviewKind) -> None:
            if kind == self._selected_mood_kind:
                return
            self._cancel_mood_debounce()
            self._stage_note_entries_to_pending()
            self._flush_mood_sync()
            self._selected_mood_kind = kind
            self._sync_draft_from_state()
            self._render_mood()
            self._update_subtitle()

        def _on_start_mood_clicked(self) -> None:
            kind = self._selected_mood_kind
            self._begin_load()
            if self._mood_start_btn is not None:
                self._mood_start_btn.set_sensitive(False)

            def _work() -> tuple[MoodReviewResponse, MoodStateResponse]:
                rev = controller.start_mood_review(kind, notify_signal=False, source="desktop")
                state = controller.fetch_mood_state()
                return rev, state

            def _ok(res: tuple[MoodReviewResponse, MoodStateResponse]) -> None:
                self._end_load()
                rev, state = res
                self._mood_state = state
                self._mood_state.active_reviews[rev.kind] = rev
                self._sync_draft_from_state()
                self._render_mood()
                if self._last_queue is not None:
                    self._render_queue(self._last_queue)
                self._update_subtitle()

            def _err(exc: Exception) -> None:
                self._end_load()
                if self._mood_start_btn is not None:
                    self._mood_start_btn.set_sensitive(True)
                self._toast(f"Could not start review: {exc}")

            self._run_bg(_work, _ok, _err)

        def _on_save_mood_clicked(self) -> None:
            self._cancel_mood_debounce()
            self._stage_note_entries_to_pending()
            kind = self._selected_mood_kind
            active = self._active_review(kind)
            has_rating_or_habit = any(
                val is not None and val != "skip" for val in self._draft_answers.values()
            ) or bool(self._draft_habits)
            if active is None and not has_rating_or_habit:
                self._toast("Select at least one rating or habit before saving")
                return

            patch_kwargs = self._pop_pending_mood_patch()
            if self._mood_save_btn is not None:
                self._mood_save_btn.set_sensitive(False)
            if self._mood_cancel_btn is not None:
                self._mood_cancel_btn.set_sensitive(False)
            self._begin_load()

            def _work() -> tuple[MoodSubmitResponse, MoodStateResponse]:
                rid = active.id if active is not None else None
                if rid is None:
                    rid = controller.start_mood_review(
                        kind, notify_signal=False, source="desktop"
                    ).id
                if patch_kwargs:
                    controller.patch_mood_review(rid, **patch_kwargs)
                submit_res = controller.submit_mood_review(rid)
                state = controller.fetch_mood_state()
                return submit_res, state

            def _ok(res: tuple[MoodSubmitResponse, MoodStateResponse]) -> None:
                self._end_load()
                submit_res, state = res
                self._mood_submit_result = submit_res
                self._mood_state = state
                self._sync_draft_from_state()
                self._render_mood()
                if self._last_queue is not None:
                    self._render_queue(self._last_queue)
                self._update_subtitle()
                self._toast("Mood review saved")

            def _err(exc: Exception) -> None:
                self._end_load()
                self._update_mood_controls()
                if self._mood_save_btn is not None:
                    self._mood_save_btn.set_sensitive(True)
                self._toast(f"Save failed: {exc}")

            self._run_bg(_work, _ok, _err)

        def _on_cancel_mood_clicked(self) -> None:
            self._cancel_mood_debounce()
            self._pop_pending_mood_patch()
            active = self._active_review(self._selected_mood_kind)
            if active is None:
                return
            if self._mood_save_btn is not None:
                self._mood_save_btn.set_sensitive(False)
            if self._mood_cancel_btn is not None:
                self._mood_cancel_btn.set_sensitive(False)
            self._begin_load()

            def _work() -> tuple[MoodCancelResponse, MoodStateResponse]:
                cancel_res = controller.cancel_mood_review(active.id)
                state = controller.fetch_mood_state()
                return cancel_res, state

            def _ok(res: tuple[MoodCancelResponse, MoodStateResponse]) -> None:
                self._end_load()
                cancel_res, state = res
                if (
                    self._mood_submit_result is not None
                    and self._mood_submit_result.review.id == cancel_res.id
                ):
                    self._mood_submit_result = None
                self._mood_state = state
                self._sync_draft_from_state()
                self._render_mood()
                if self._last_queue is not None:
                    self._render_queue(self._last_queue)
                self._update_subtitle()
                self._toast("Mood review cancelled")

            def _err(exc: Exception) -> None:
                self._end_load()
                if self._mood_save_btn is not None:
                    self._mood_save_btn.set_sensitive(True)
                self._update_mood_controls()
                self._toast(f"Cancel failed: {exc}")

            self._run_bg(_work, _ok, _err)

        def _build_submit_result_banner(self, result: MoodSubmitResponse) -> Any:
            card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            card.add_css_class("card")
            inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            inner.set_margin_top(14)
            inner.set_margin_bottom(14)
            inner.set_margin_start(16)
            inner.set_margin_end(16)

            kind_title = "Evening" if result.review.kind == "evening" else "Morning"
            hdr = Gtk.Label(label=f"Saved {kind_title} Review ({result.review.journal_day})")
            hdr.set_xalign(0.0)
            hdr.add_css_class("title-4")
            inner.append(hdr)

            row_lines = [line for line in (result.mood_md_header, result.mood_md_row) if line]
            if row_lines:
                row_lbl = Gtk.Label(label="\n".join(row_lines))
                row_lbl.set_xalign(0.0)
                row_lbl.set_wrap(True)
                row_lbl.set_selectable(True)
                row_lbl.add_css_class("monospace")
                inner.append(row_lbl)

            summary_parts: list[str] = []
            if result.logged_dims:
                summary_parts.append(f"Logged: {', '.join(result.logged_dims)}")
            if result.skipped_dims:
                summary_parts.append(f"Skipped: {', '.join(result.skipped_dims)}")
            if result.reset_habits:
                summary_parts.append(f"Habits: {', '.join(result.reset_habits)}")
            if summary_parts:
                meta = Gtk.Label(label=" · ".join(summary_parts))
                meta.set_xalign(0.0)
                meta.set_wrap(True)
                meta.add_css_class("caption")
                meta.add_css_class("dim-label")
                inner.append(meta)

            btn_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            if result.mood_md_row:
                copy_btn = Gtk.Button(label="Copy Row")
                copy_btn.add_css_class("suggested-action")

                def _copy_row(_b: Any, row_text: str = result.mood_md_row) -> None:
                    copied, _backend = copy_to_clipboard(
                        row_text, gdk_setter=_copy_via_gdk_clipboard
                    )
                    if copied:
                        self._toast("Copied mood-md row to clipboard")
                    else:
                        self._toast("Clipboard unavailable")

                copy_btn.connect("clicked", _copy_row)
                btn_row.append(copy_btn)

            dismiss_btn = Gtk.Button(label="Dismiss")

            def _dismiss(_b: Any) -> None:
                self._mood_submit_result = None
                self._render_mood()

            dismiss_btn.connect("clicked", _dismiss)
            btn_row.append(dismiss_btn)
            inner.append(btn_row)

            card.append(inner)
            return card

        def _render_mood(self) -> None:
            self._clear_mood()
            state = self._mood_state
            if state is None:
                return
            if self._mood_page is not None:
                self._mood_page.set_needs_attention(bool(self._ordered_active_reviews()))

            if not state.enabled:
                page = Adw.StatusPage()
                page.set_icon_name("dialog-information-symbolic")
                page.set_title("Mood Review Disabled")
                page.set_description("Mood Review is disabled in gateway configuration.")
                self._mood_box.append(page)
                return

            if self._mood_submit_result is not None:
                self._mood_box.append(self._build_submit_result_banner(self._mood_submit_result))

            kind = self._selected_mood_kind
            kind_spec = state.protocol.evening if kind == "evening" else state.protocol.morning
            active = self._active_review(kind)

            controls_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)

            kind_switcher = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=0)
            kind_switcher.add_css_class("linked")
            evening_btn = Gtk.ToggleButton(label="Evening")
            morning_btn = Gtk.ToggleButton(label="Morning")
            self._updating_mood_widgets = True
            evening_btn.set_active(kind == "evening")
            morning_btn.set_active(kind == "morning")
            self._updating_mood_widgets = False

            def _on_kind_toggled(btn: Any, target: MoodReviewKind) -> None:
                if self._updating_mood_widgets:
                    return
                if not btn.get_active():
                    self._updating_mood_widgets = True
                    btn.set_active(True)
                    self._updating_mood_widgets = False
                    return
                self._switch_mood_kind(target)

            evening_btn.connect("toggled", lambda b: _on_kind_toggled(b, "evening"))
            morning_btn.connect("toggled", lambda b: _on_kind_toggled(b, "morning"))
            kind_switcher.append(evening_btn)
            kind_switcher.append(morning_btn)
            controls_box.append(kind_switcher)

            progress_lbl = Gtk.Label(label="")
            progress_lbl.set_xalign(0.0)
            progress_lbl.set_hexpand(True)
            progress_lbl.add_css_class("dim-label")
            self._mood_progress_lbl = progress_lbl
            controls_box.append(progress_lbl)

            start_btn = Gtk.Button(label="Start")
            start_btn.connect("clicked", lambda _b: self._on_start_mood_clicked())
            self._mood_start_btn = start_btn
            controls_box.append(start_btn)

            refresh_mood_btn = Gtk.Button(icon_name="view-refresh-symbolic")
            refresh_mood_btn.set_tooltip_text("Refresh Mood State")
            refresh_mood_btn.connect("clicked", lambda _b: self._refresh_mood_async())
            controls_box.append(refresh_mood_btn)

            self._mood_box.append(controls_box)

            if active is not None and active.recap_markdown.strip():
                recap_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
                recap_card.add_css_class("card")
                expander = Gtk.Expander(label="Daily Recap")
                expander.set_expanded(False)
                expander.set_margin_top(10)
                expander.set_margin_bottom(10)
                expander.set_margin_start(14)
                expander.set_margin_end(14)
                recap_lbl = Gtk.Label(label=active.recap_markdown.strip())
                recap_lbl.set_xalign(0.0)
                recap_lbl.set_wrap(True)
                recap_lbl.set_selectable(True)
                recap_lbl.set_margin_top(6)
                expander.set_child(recap_lbl)
                recap_card.append(expander)
                self._mood_box.append(recap_card)

            for block in kind_spec.blocks:
                block_lbl = Gtk.Label(label=block.title)
                block_lbl.set_xalign(0.0)
                block_lbl.add_css_class("title-3")
                self._mood_box.append(block_lbl)

                block_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
                block_card.add_css_class("card")
                for idx, dim in enumerate(block.dimensions):
                    if idx > 0:
                        block_card.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))
                    block_card.append(self._build_dimension_row(dim))
                self._mood_box.append(block_card)

            session_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            session_card.add_css_class("card")
            session_inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            session_inner.set_margin_top(14)
            session_inner.set_margin_bottom(14)
            session_inner.set_margin_start(16)
            session_inner.set_margin_end(16)

            session_lbl = Gtk.Label(label="Session Note")
            session_lbl.set_xalign(0.0)
            session_lbl.add_css_class("heading")
            session_inner.append(session_lbl)

            session_entry = Gtk.Entry()
            session_entry.set_hexpand(True)
            session_entry.set_placeholder_text("Optional shared session note…")
            session_entry.set_text(self._draft_session_note)
            session_entry.connect("changed", lambda _e: self._schedule_note_debounce())
            session_entry.connect(
                "activate",
                lambda _e: (
                    self._cancel_mood_debounce(),
                    self._stage_note_entries_to_pending(),
                    self._flush_mood_sync(),
                ),
            )
            self._mood_session_entry = session_entry
            session_inner.append(session_entry)
            session_card.append(session_inner)
            self._mood_box.append(session_card)

            habits_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            habits_card.add_css_class("card")
            habits_inner = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            habits_inner.set_margin_top(14)
            habits_inner.set_margin_bottom(14)
            habits_inner.set_margin_start(16)
            habits_inner.set_margin_end(16)

            habits_lbl = Gtk.Label(label="Habits")
            habits_lbl.set_xalign(0.0)
            habits_lbl.add_css_class("heading")
            habits_inner.append(habits_lbl)

            habits_row = Gtk.FlowBox()
            habits_row.set_selection_mode(Gtk.SelectionMode.NONE)
            habits_row.set_row_spacing(6)
            habits_row.set_column_spacing(12)
            for h_code, h_label in habit_label_map(kind_spec):
                cb = Gtk.CheckButton(label=h_label)
                self._updating_mood_widgets = True
                cb.set_active(h_code in self._draft_habits)
                self._updating_mood_widgets = False

                def _on_habit_toggled(
                    btn: Any,
                    code: MoodHabitCode = h_code,
                    target_kind: MoodReviewKind = kind,
                ) -> None:
                    if self._updating_mood_widgets:
                        return
                    updated = toggle_habit_code(
                        self._draft_habits,
                        code,
                        bool(btn.get_active()),
                        kind=target_kind,
                    )
                    self._draft_habits = updated
                    self._pending_habits = list(updated)
                    self._update_mood_controls()
                    self._flush_mood_sync()

                cb.connect("toggled", _on_habit_toggled)
                habits_row.append(cb)
            habits_inner.append(habits_row)
            habits_card.append(habits_inner)
            self._mood_box.append(habits_card)

            action_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            save_btn = Gtk.Button(label="Save Review")
            save_btn.add_css_class("suggested-action")
            save_btn.connect("clicked", lambda _b: self._on_save_mood_clicked())
            self._mood_save_btn = save_btn
            action_row.append(save_btn)

            cancel_btn = Gtk.Button(label="Cancel")
            cancel_btn.add_css_class("destructive-action")
            cancel_btn.connect("clicked", lambda _b: self._on_cancel_mood_clicked())
            self._mood_cancel_btn = cancel_btn
            action_row.append(cancel_btn)
            self._mood_box.append(action_row)

            if state.recent_history:
                hist_card = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
                hist_card.add_css_class("card")
                hist_exp = Gtk.Expander(label="Recent Entries")
                hist_exp.set_expanded(False)
                hist_exp.set_margin_top(10)
                hist_exp.set_margin_bottom(10)
                hist_exp.set_margin_start(14)
                hist_exp.set_margin_end(14)
                lines = [
                    line
                    for line in (
                        state.mood_md_header,
                        *(entry.markdown_row for entry in state.recent_history),
                    )
                    if line
                ]
                hist_lbl = Gtk.Label(label="\n".join(lines))
                hist_lbl.set_xalign(0.0)
                hist_lbl.set_wrap(True)
                hist_lbl.set_selectable(True)
                hist_lbl.add_css_class("monospace")
                hist_lbl.set_margin_top(6)
                hist_exp.set_child(hist_lbl)
                hist_card.append(hist_exp)
                self._mood_box.append(hist_card)

            self._update_mood_controls()

        def _build_dimension_row(self, dim: Any) -> Any:
            row = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
            row.set_margin_top(12)
            row.set_margin_bottom(12)
            row.set_margin_start(16)
            row.set_margin_end(16)

            hdr_row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8)
            title_text = dim.label if dim.code in dim.label else f"{dim.label} ({dim.code})"
            title_lbl = Gtk.Label(label=title_text)
            title_lbl.set_xalign(0.0)
            title_lbl.set_hexpand(True)
            title_lbl.add_css_class("heading")
            hdr_row.append(title_lbl)

            current_val = self._draft_answers.get(dim.code)
            badge_lbl = Gtk.Label(label=self._format_dim_badge(current_val))
            badge_lbl.add_css_class("caption")
            badge_lbl.add_css_class("dim-label")
            hdr_row.append(badge_lbl)
            row.append(hdr_row)

            if dim.question:
                q_lbl = Gtk.Label(label=dim.question)
                q_lbl.set_xalign(0.0)
                q_lbl.set_wrap(True)
                row.append(q_lbl)

            if dim.neg_anchor or dim.pos_anchor:
                anchor_lbl = Gtk.Label(label=f"− {dim.neg_anchor}   |   + {dim.pos_anchor}")
                anchor_lbl.set_xalign(0.0)
                anchor_lbl.set_wrap(True)
                anchor_lbl.add_css_class("caption")
                anchor_lbl.add_css_class("dim-label")
                row.append(anchor_lbl)

            pills_box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
            pill_buttons: dict[int, Any] = {}
            self._updating_mood_widgets = True
            for rating in MOOD_SCALE_VALUES:
                pill = Gtk.ToggleButton(label=format_signed_rating(rating))
                pill.set_hexpand(True)
                pill.set_active(current_val == rating)
                pill_buttons[rating] = pill
                pills_box.append(pill)
            self._updating_mood_widgets = False

            def _on_pill_toggled(
                _btn: Any,
                clicked_val: int,
                code: str = dim.code,
                buttons: dict[int, Any] = pill_buttons,
                badge: Any = badge_lbl,
            ) -> None:
                if self._updating_mood_widgets:
                    return
                prev_val = self._draft_answers.get(code)
                next_val = toggle_pill_rating(prev_val, clicked_val)
                self._updating_mood_widgets = True
                for r_val, r_btn in buttons.items():
                    r_btn.set_active(next_val == r_val)
                self._updating_mood_widgets = False

                self._draft_answers[code] = next_val
                self._pending_answers[code] = next_val
                badge.set_label(self._format_dim_badge(next_val))
                self._update_mood_controls()
                self._flush_mood_sync()

            for rating, pill in pill_buttons.items():
                pill.connect("toggled", lambda b, r=rating: _on_pill_toggled(b, r))
            row.append(pills_box)

            note_entry = Gtk.Entry()
            note_entry.set_hexpand(True)
            note_entry.set_placeholder_text(f"Optional note for {dim.code}…")
            note_entry.set_text(self._draft_notes.get(dim.code, ""))
            note_entry.connect("changed", lambda _e: self._schedule_note_debounce())
            note_entry.connect(
                "activate",
                lambda _e: (
                    self._cancel_mood_debounce(),
                    self._stage_note_entries_to_pending(),
                    self._flush_mood_sync(),
                ),
            )
            self._mood_dim_entries[dim.code] = note_entry
            row.append(note_entry)

            return row

        @staticmethod
        def _format_dim_badge(value: MoodAnswerValue | None) -> str:
            if value is None:
                return ""
            if value == "skip":
                return "Skipped"
            return format_signed_rating(value)

    app = _AttentionApp()

    def _on_signal() -> bool:
        app.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_signal)
    return int(app.run([]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="MyPAI Quick-Attention & Mood Review GUI (GTK4/Libadwaita)"
    )
    parser.add_argument(
        "--gateway-url",
        default=os.environ.get("PRINCIPAL_GATEWAY_URL", DEFAULT_GATEWAY_URL),
        help="Principal Gateway base URL",
    )
    parser.add_argument(
        "--token",
        default="",
        help="Optional explicit Bearer token (defaults to env / desktop-bridge callback token)",
    )
    parser.add_argument(
        "--include-informs",
        action="store_true",
        help="Include unread normal/urgent informs in the Attention Queue",
    )
    parser.add_argument(
        "--mood",
        nargs="?",
        const="auto",
        default=None,
        choices=("auto", "evening", "morning"),
        help="Launch directly onto the Mood Review tab (auto resolves evening/morning by local hour)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Headless mode: fetch GET /v1/attention (or GET /v1/mood with --mood) and print JSON",
    )
    args = parser.parse_args(argv)

    initial_mood_kind = resolve_mood_kind(args.mood)
    token = resolve_attention_token(args.token)
    controller = AttentionController(gateway_url=args.gateway_url, token=token)
    try:
        if args.as_json:
            if initial_mood_kind is not None:
                state = controller.fetch_mood_state()
                print(json.dumps(state.model_dump(), indent=2))
            else:
                queue = controller.fetch_queue(include_informs=bool(args.include_informs))
                print(json.dumps(queue.model_dump(), indent=2))
            return 0
        return run_attention_gui(
            controller,
            include_informs=bool(args.include_informs),
            initial_mood_kind=initial_mood_kind,
        )
    except AttentionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        controller.close()


if __name__ == "__main__":
    raise SystemExit(main())
