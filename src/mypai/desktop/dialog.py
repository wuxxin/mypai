"""Opt-in native GTK4 / Libadwaita dialogs for mypai-desktop-bridge.

Invoked ONLY when the user explicitly clicks `[Details…]` or `[Answer on Desktop]`
on a GNOME notification — never steals focus unsolicited. Reads a JSON spec from
stdin, writes a JSON result to stdout on submit (exit 0), or exits 2 on cancel/SIGTERM.
"""

from __future__ import annotations

import json
import signal
import sys
from dataclasses import dataclass, field
from typing import Any, Literal


@dataclass
class AskQuestionSpec:
    """Single question inside a structured `ask` dialog."""

    id: str
    question: str
    options: list[str] = field(default_factory=list)
    allow_multiple: bool = False
    free_text: bool = False
    default_option: str | None = None


@dataclass
class DialogSpec:
    """Normalized specification for either an approval details or structured ask dialog."""

    kind: Literal["approval", "ask"]
    request_id: str
    title: str
    summary: str = ""
    source: str = ""
    risk: Literal["normal", "high"] = "normal"
    questions: list[AskQuestionSpec] = field(default_factory=list)


def parse_dialog_spec(raw: dict[str, Any]) -> DialogSpec:
    """Parse and validate a JSON dialog spec dict."""
    kind_raw = str(raw.get("kind") or "approval").strip().lower()
    kind: Literal["approval", "ask"] = "ask" if kind_raw == "ask" else "approval"
    request_id = str(raw.get("request_id") or "").strip()
    title = str(raw.get("title") or request_id or "MyPAI").strip()
    summary = str(raw.get("summary") or "").strip()
    source = str(raw.get("source") or "").strip()
    risk_raw = str(raw.get("risk") or "normal").strip().lower()
    risk: Literal["normal", "high"] = "high" if risk_raw == "high" else "normal"

    questions: list[AskQuestionSpec] = []
    raw_qs = raw.get("questions")
    if isinstance(raw_qs, list) and raw_qs:
        for idx, q in enumerate(raw_qs):
            if not isinstance(q, dict):
                continue
            q_opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
            questions.append(
                AskQuestionSpec(
                    id=str(q.get("id") or f"q{idx + 1}"),
                    question=str(q.get("question") or title),
                    options=q_opts,
                    allow_multiple=bool(q.get("allow_multiple", False)),
                    free_text=bool(q.get("free_text", not q_opts)),
                    default_option=(
                        str(q["default_option"]) if q.get("default_option") is not None else None
                    ),
                )
            )
    elif kind == "ask":
        q_opts = [str(o).strip() for o in (raw.get("options") or []) if str(o).strip()]
        questions.append(
            AskQuestionSpec(
                id="q1",
                question=str(raw.get("question") or summary or title),
                options=q_opts,
                allow_multiple=bool(raw.get("allow_multiple", False)),
                free_text=bool(raw.get("free_text", not q_opts)),
                default_option=(
                    str(raw["default_option"]) if raw.get("default_option") is not None else None
                ),
            )
        )

    return DialogSpec(
        kind=kind,
        request_id=request_id,
        title=title,
        summary=summary,
        source=source,
        risk=risk,
        questions=questions,
    )


def run_gtk_dialog(spec: DialogSpec) -> dict[str, Any] | None:
    """Display a native GTK4/Libadwaita window and return the submitted payload or None."""
    import importlib

    gi: Any = importlib.import_module("gi")

    gi.require_version("Gtk", "4.0")
    gi.require_version("Adw", "1")
    Adw: Any = importlib.import_module("gi.repository.Adw")
    Gio: Any = importlib.import_module("gi.repository.Gio")
    GLib: Any = importlib.import_module("gi.repository.GLib")
    Gtk: Any = importlib.import_module("gi.repository.Gtk")

    result_holder: dict[str, Any] = {"payload": None}

    class _DialogApp(Adw.Application):
        def __init__(self) -> None:
            super().__init__(
                application_id="dev.mypai.DesktopDialog",
                flags=Gio.ApplicationFlags.NON_UNIQUE,
            )
            self._window: Adw.ApplicationWindow | None = None

        def do_activate(self) -> None:
            win = Adw.ApplicationWindow(application=self)
            self._window = win
            win.set_title(spec.title)
            win.set_default_size(580, 500)
            win.set_resizable(True)

            root = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=0)
            header = Adw.HeaderBar()
            root.append(header)

            scroller = Gtk.ScrolledWindow()
            scroller.set_vexpand(True)
            scroller.set_min_content_height(320)
            scroller.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)

            clamp = Adw.Clamp()
            clamp.set_maximum_size(580)
            clamp.set_margin_top(16)
            clamp.set_margin_bottom(22)
            clamp.set_margin_start(18)
            clamp.set_margin_end(18)

            content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=16)
            clamp.set_child(content)
            scroller.set_child(clamp)
            root.append(scroller)

            subtitle_parts = [p for p in (spec.request_id, spec.source) if p]
            if spec.risk == "high":
                subtitle_parts.insert(0, "HIGH RISK")
            if subtitle_parts:
                meta_lbl = Gtk.Label(label=" • ".join(subtitle_parts))
                meta_lbl.set_xalign(0.0)
                meta_lbl.add_css_class("dim-label")
                if spec.risk == "high":
                    meta_lbl.add_css_class("error")
                content.append(meta_lbl)

            if spec.kind == "approval":
                self._build_approval_ui(win, content, root, Gtk, Adw)
            else:
                self._build_ask_ui(win, content, root, Gtk, Adw)

            win.set_content(root)
            win.present()

        def _build_approval_ui(
            self,
            win: Any,
            content: Any,
            root: Any,
            Gtk: Any,
            Adw: Any,
        ) -> None:
            title_lbl = Gtk.Label(label=spec.title)
            title_lbl.set_xalign(0.0)
            title_lbl.set_wrap(True)
            title_lbl.add_css_class("title-3")
            content.append(title_lbl)

            if spec.summary:
                frame = Gtk.Frame()
                frame.set_vexpand(True)
                frame.set_margin_bottom(8)
                tv_scroll = Gtk.ScrolledWindow()
                tv_scroll.set_policy(Gtk.PolicyType.NEVER, Gtk.PolicyType.AUTOMATIC)
                tv_scroll.set_propagate_natural_height(True)
                tv_scroll.set_min_content_height(180)
                tv_scroll.set_max_content_height(300)
                tv_scroll.set_vexpand(True)
                tv = Gtk.TextView()
                tv.set_editable(False)
                tv.set_cursor_visible(False)
                tv.set_wrap_mode(Gtk.WrapMode.WORD_CHAR)
                tv.set_top_margin(12)
                tv.set_bottom_margin(16)
                tv.set_left_margin(14)
                tv.set_right_margin(14)
                tv.set_pixels_above_lines(2)
                tv.set_pixels_below_lines(2)
                tv.set_vexpand(True)
                tv.get_buffer().set_text(spec.summary)
                tv_scroll.set_child(tv)
                frame.set_child(tv_scroll)
                content.append(frame)

            note_group = Adw.PreferencesGroup(title="Optional Note")
            note_group.set_margin_top(4)
            note_entry = Adw.EntryRow(title="Note")
            note_group.add(note_entry)
            content.append(note_group)

            root.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

            bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            bar.set_margin_top(14)
            bar.set_margin_bottom(16)
            bar.set_margin_start(18)
            bar.set_margin_end(18)

            cancel_btn = Gtk.Button(label="Cancel")
            defer_btn = Gtk.Button(label="Later")
            defer_btn.set_tooltip_text("Pause TTL and return to this later (/unpark)")
            spacer = Gtk.Box()
            spacer.set_hexpand(True)
            deny_btn = Gtk.Button(label="Deny")
            deny_btn.add_css_class("destructive-action")
            approve_btn = Gtk.Button(label="Approve")
            approve_btn.add_css_class("suggested-action")

            def _finish(decision: str) -> None:
                result_holder["payload"] = {
                    "submitted": True,
                    "action": "resolve",
                    "kind": "approval",
                    "request_id": spec.request_id,
                    "decision": decision,
                    "note": note_entry.get_text().strip() or None,
                }
                win.close()

            def _defer(_b: Any) -> None:
                result_holder["payload"] = {
                    "submitted": True,
                    "action": "defer",
                    "kind": "approval",
                    "request_id": spec.request_id,
                    "note": note_entry.get_text().strip() or None,
                }
                win.close()

            cancel_btn.connect("clicked", lambda _b: win.close())
            defer_btn.connect("clicked", _defer)
            deny_btn.connect("clicked", lambda _b: _finish("denied"))
            approve_btn.connect("clicked", lambda _b: _finish("approved"))

            bar.append(cancel_btn)
            bar.append(defer_btn)
            bar.append(spacer)
            bar.append(deny_btn)
            bar.append(approve_btn)
            root.append(bar)

        def _build_ask_ui(
            self,
            win: Any,
            content: Any,
            root: Any,
            Gtk: Any,
            Adw: Any,
        ) -> None:
            widgets: list[tuple[AskQuestionSpec, list[tuple[str, Any]], Any | None]] = []

            for q in spec.questions:
                group = Adw.PreferencesGroup(title=q.question)
                checks: list[tuple[str, Any]] = []
                radio_head: Any = None
                for opt in q.options:
                    row = Adw.ActionRow(title=opt)
                    row.set_use_markup(False)
                    btn = Gtk.CheckButton()
                    if not q.allow_multiple:
                        if radio_head is None:
                            radio_head = btn
                        else:
                            btn.set_group(radio_head)
                    if q.default_option and opt == q.default_option:
                        btn.set_active(True)
                    row.add_prefix(btn)
                    row.set_activatable_widget(btn)
                    group.add(row)
                    checks.append((opt, btn))

                if not q.allow_multiple and checks and not any(b.get_active() for _, b in checks):
                    checks[0][1].set_active(True)

                text_entry: Any = None
                if q.free_text or not q.options:
                    entry = Adw.EntryRow(title="Answer")
                    group.add(entry)
                    text_entry = entry

                content.append(group)
                widgets.append((q, checks, text_entry))

            root.append(Gtk.Separator(orientation=Gtk.Orientation.HORIZONTAL))

            bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=10)
            bar.set_margin_top(14)
            bar.set_margin_bottom(16)
            bar.set_margin_start(18)
            bar.set_margin_end(18)

            cancel_btn = Gtk.Button(label="Cancel")
            defer_btn = Gtk.Button(label="Later")
            defer_btn.set_tooltip_text("Pause TTL and return to this later (/unpark)")
            spacer = Gtk.Box()
            spacer.set_hexpand(True)
            submit_btn = Gtk.Button(label="Submit")
            submit_btn.add_css_class("suggested-action")

            def _submit(_b: Any) -> None:
                answers: dict[str, Any] = {}
                first_selected: list[str] = []
                first_answer = ""
                for idx, (q, checks, text_entry) in enumerate(widgets):
                    sel = [opt for opt, btn in checks if btn.get_active()]
                    free = text_entry.get_text().strip() if text_entry is not None else ""
                    if free:
                        if q.allow_multiple:
                            sel.append(free)
                        elif not sel:
                            sel = [free]
                    val: Any = sel if q.allow_multiple else (sel[0] if sel else free)
                    answers[q.id] = val
                    if idx == 0:
                        first_selected = sel
                        first_answer = free if (free and not q.options) else ", ".join(sel)
                result_holder["payload"] = {
                    "submitted": True,
                    "action": "submit",
                    "kind": "ask",
                    "request_id": spec.request_id,
                    "selected_options": first_selected,
                    "answer": first_answer,
                    "answers": answers,
                }
                win.close()

            def _defer(_b: Any) -> None:
                result_holder["payload"] = {
                    "submitted": True,
                    "action": "defer",
                    "kind": "ask",
                    "request_id": spec.request_id,
                }
                win.close()

            cancel_btn.connect("clicked", lambda _b: win.close())
            defer_btn.connect("clicked", _defer)
            submit_btn.connect("clicked", _submit)
            bar.append(cancel_btn)
            bar.append(defer_btn)
            bar.append(spacer)
            bar.append(submit_btn)
            root.append(bar)

    app = _DialogApp()

    def _on_sigterm() -> bool:
        app.quit()
        return False

    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGTERM, _on_sigterm)
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGINT, _on_sigterm)
    app.run([])
    return result_holder["payload"]


def main() -> int:
    """CLI entrypoint: read DialogSpec JSON from stdin, print result JSON to stdout."""
    raw_text = sys.stdin.read().strip()
    if not raw_text:
        return 2
    spec = parse_dialog_spec(json.loads(raw_text))
    result = run_gtk_dialog(spec)
    if result is None:
        return 2
    sys.stdout.write(json.dumps(result) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
