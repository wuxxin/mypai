"""Native GTK4/Libadwaita Quick-Attention GUI for Principal Gateway.

Structured into a headless, GTK-free controller layer (``AttentionController``)
and a lazy-imported GTK4/Libadwaita UI runner (``run_attention_gui``) so all
queue fetching, urgency grouping, and inline resolution actions can be verified
offline without X11/Wayland.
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
from pathlib import Path
from typing import Any, Literal

import httpx

from mypai.defaults import (
    DEFAULT_GATEWAY_URL,
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    default_desktop_bridge_socket,
    default_xdg_state_home,
    resolve_gateway_token,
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

__all__ = [
    "AttentionController",
    "AttentionError",
    "URGENCY_ORDER",
    "copy_to_clipboard",
    "group_items_by_urgency",
    "main",
    "resolve_attention_token",
    "run_attention_gui",
    "sort_attention_items",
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
    ``/v1/asks/{id}/answer``, ``/v1/ui/tickets``) reject the general agent token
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
) -> int:
    """Launch the native GTK4/Libadwaita Quick-Attention window."""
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
            self._content_box: Any = None
            self._spinner: Any = None
            self._capture_btn: Any = None
            self._pending_loads: int = 0

            self._last_queue: AttentionQueueResponse | None = None
            self._queue_error: str | None = None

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

            queue_scroller, content_box = _build_scrolled_page(Adw, Gtk, max_width=740)
            self._content_box = content_box

            header = Adw.HeaderBar()
            title_widget = Adw.WindowTitle(title="MyPAI Attention", subtitle="Loading…")
            self._title_widget = title_widget
            header.set_title_widget(title_widget)

            refresh_btn = Gtk.Button(icon_name="view-refresh-symbolic")
            refresh_btn.set_tooltip_text("Refresh Attention Queue")
            refresh_btn.connect("clicked", lambda _b: self._refresh_async())
            header.pack_start(refresh_btn)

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
            toast_overlay.set_child(queue_scroller)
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

        def _render_error(self, message: str) -> None:
            self._clear_content()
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

        def _render_queue(self, queue: AttentionQueueResponse) -> None:
            self._clear_content()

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

    app = _AttentionApp()

    def _on_signal() -> bool:
        app.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_signal)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_signal)
    return int(app.run([]))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="MyPAI Quick-Attention GUI (GTK4/Libadwaita)")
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
        "--json",
        action="store_true",
        dest="as_json",
        help="Headless mode: fetch GET /v1/attention and print JSON",
    )
    args = parser.parse_args(argv)

    token = resolve_attention_token(args.token)
    controller = AttentionController(gateway_url=args.gateway_url, token=token)
    try:
        if args.as_json:
            queue = controller.fetch_queue(include_informs=bool(args.include_informs))
            print(json.dumps(queue.model_dump(), indent=2))
            return 0
        return run_attention_gui(
            controller,
            include_informs=bool(args.include_informs),
        )
    except AttentionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        controller.close()


if __name__ == "__main__":
    raise SystemExit(main())
