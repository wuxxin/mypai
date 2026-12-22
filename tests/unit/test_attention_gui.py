"""Offline unit tests for headless Quick-Attention GUI controller & CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from mypai.desktop import attention_gui as ag_mod
from mypai.desktop.attention_gui import (
    MOOD_SCALE_VALUES,
    AttentionController,
    AttentionError,
    copy_to_clipboard,
    format_active_review_summary,
    format_signed_rating,
    group_items_by_urgency,
    resolve_attention_token,
    resolve_mood_kind,
    run_attention_gui,
    toggle_habit_code,
    toggle_pill_rating,
)
from mypai.desktop.attention_gui import main as attention_main


def test_attention_gui_import_does_not_require_gtk() -> None:
    """Importing attention_gui headlessly must never eagerly import GTK/Adw."""
    assert "gi.repository.Gtk" not in sys.modules
    assert "gi.repository.Adw" not in sys.modules


def test_resolve_attention_token_precedence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rt_tok = tmp_path / "runtime" / "callback.token"
    rt_tok.parent.mkdir(parents=True)
    rt_tok.write_text("runtime-cb-tok\n", encoding="utf-8")

    st_tok = tmp_path / "state" / "callback.token"
    st_tok.parent.mkdir(parents=True)
    st_tok.write_text("state-cb-tok\n", encoding="utf-8")

    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    monkeypatch.delenv("MYPAI_BRIDGE_CALLBACK_TOKEN_PATH", raising=False)

    # 1. Explicit wins over everything
    assert (
        resolve_attention_token(
            "explicit-tok",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == "explicit-tok"
    )

    # 2. Runtime callback token file wins over env var PRINCIPAL_GATEWAY_TOKEN
    monkeypatch.setenv("PRINCIPAL_GATEWAY_TOKEN", "env-gw-tok")
    assert (
        resolve_attention_token(
            "",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == "runtime-cb-tok"
    )

    # 3. State callback token file still wins over env var when runtime missing
    rt_tok.unlink()
    assert (
        resolve_attention_token(
            "",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == "state-cb-tok"
    )

    # 4. Env var fallback used only when no callback token file exists
    st_tok.unlink()
    assert (
        resolve_attention_token(
            "",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == "env-gw-tok"
    )

    # 5. Returns empty string when nothing available and kpxc disabled
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    assert (
        resolve_attention_token(
            "",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == ""
    )


def _sample_attention_payload() -> dict[str, Any]:
    return {
        "count": 4,
        "urgent_count": 1,
        "normal_count": 2,
        "low_count": 1,
        "items": [
            {
                "id": "IN-01",
                "short_id": "IN-01",
                "kind": "inform",
                "urgency": "low",
                "title": "Digest ready",
                "summary": "Morning digest completed",
                "source": "dagu",
                "created_at": "2026-12-21T08:00:00Z",
            },
            {
                "id": "AK-02",
                "short_id": "AK-02",
                "kind": "ask",
                "urgency": "normal",
                "title": "Pick release channel",
                "summary": "Canary or Stable?",
                "source": "omp",
                "created_at": "2026-12-21T09:05:00Z",
                "options": ["Canary", "Stable"],
                "free_text": True,
            },
            {
                "id": "AP-09",
                "short_id": "AP-09",
                "kind": "approval",
                "urgency": "urgent",
                "title": "Upgrade mypai host stack",
                "summary": "High-risk system upgrade",
                "source": "agent:/system",
                "risk": "high",
                "created_at": "2026-12-21T09:10:00Z",
                "plan_file_path": "/home/user/agent-shared/plan.md",
                "tool_call_id": "tc-1",
            },
            {
                "id": "WB-04",
                "short_id": "WB-04",
                "kind": "board_plan",
                "urgency": "normal",
                "title": "Hybrid board migration",
                "summary": "Ready for plan approval",
                "source": "work-board",
                "created_at": "2026-12-21T09:01:00Z",
            },
        ],
    }


def test_attention_controller_fetch_grouping_and_all_actions() -> None:
    recorded: list[tuple[str, str, dict[str, Any] | None, str]] = []
    opened_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, str(request.url.path), body, auth))

        if request.method == "GET" and request.url.path == "/v1/attention":
            return httpx.Response(200, json=_sample_attention_payload())
        if request.method == "GET" and request.url.path == "/v1/approvals/AP-09/plan":
            return httpx.Response(
                200,
                json={
                    "id": "AP-09",
                    "short_id": "AP-09",
                    "plan_file_path": "/home/user/agent-shared/plan.md",
                    "content": "# Upgrade Plan\n- Step 1\n",
                    "truncated": True,
                },
            )
        if request.method == "POST" and request.url.path == "/v1/ui/tickets":
            return httpx.Response(200, json={"url": "http://127.0.0.1:22085/ui/auth?ticket=t-9"})
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://gateway")
    ctrl = AttentionController(
        gateway_url="http://gateway",
        token="cb-secret",
        http_client=client,
        url_opener=opened_urls.append,
    )

    queue = ctrl.fetch_queue(include_informs=True)
    assert queue.count == 4
    assert queue.urgent_count == 1
    # Sorted urgent -> normal (oldest first: WB-04 before AK-02) -> low
    assert [it.id for it in queue.items] == ["AP-09", "WB-04", "AK-02", "IN-01"]

    grouped = group_items_by_urgency(queue.items)
    assert [it.id for it in grouped["urgent"]] == ["AP-09"]
    assert [it.id for it in grouped["normal"]] == ["WB-04", "AK-02"]
    assert [it.id for it in grouped["low"]] == ["IN-01"]

    # Approval plan preview
    plan = ctrl.fetch_approval_plan("AP-09")
    assert plan.id == "AP-09"
    assert plan.truncated is True
    assert "Upgrade Plan" in plan.content

    # Approval approve / deny
    ctrl.resolve_approval("AP-09", "approved", note="looks good")
    ctrl.resolve_approval("AP-10", "denied")

    # Ask answer (options + free-text)
    ctrl.answer_ask("AK-02", selected_options=["Stable"])
    ctrl.answer_ask("AK-03", answer="custom reply")

    # Work-Board gates & inform read
    ctrl.approve_board_plan("WB-04")
    ctrl.ship_board_card("WB-05")
    ctrl.mark_inform_read("IN-01")

    # Open WebUI via ticket
    ui_res = ctrl.open_webui("/ui#board")
    assert ui_res["ok"] is True
    assert opened_urls == ["http://127.0.0.1:22085/ui/auth?ticket=t-9"]

    assert (
        "POST",
        "/v1/approvals/AP-09/resolve",
        {"decision": "approved", "resolved_by": "desktop", "note": "looks good"},
        "Bearer cb-secret",
    ) in recorded
    assert (
        "POST",
        "/v1/approvals/AP-10/resolve",
        {"decision": "denied", "resolved_by": "desktop"},
        "Bearer cb-secret",
    ) in recorded
    assert (
        "POST",
        "/v1/asks/AK-02/answer",
        {"selected_options": ["Stable"], "answer": "Stable", "resolved_by": "desktop"},
        "Bearer cb-secret",
    ) in recorded
    assert (
        "POST",
        "/v1/asks/AK-03/answer",
        {"selected_options": [], "answer": "custom reply", "resolved_by": "desktop"},
        "Bearer cb-secret",
    ) in recorded
    assert ("POST", "/v1/board/cards/WB-04/approve-plan", {}, "Bearer cb-secret") in recorded
    assert ("POST", "/v1/board/cards/WB-05/ship", {}, "Bearer cb-secret") in recorded
    assert (
        "POST",
        "/v1/informs/IN-01/read",
        {"read_channel": "desktop"},
        "Bearer cb-secret",
    ) in recorded
    client.close()


def test_attention_controller_errors_and_webui_fallback() -> None:
    opened_urls: list[str] = []

    def _err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"error": "gateway offline"})

    client = httpx.Client(transport=httpx.MockTransport(_err_handler), base_url="http://gateway")
    ctrl = AttentionController(
        gateway_url="http://gateway",
        token="tok",
        http_client=client,
        url_opener=opened_urls.append,
    )

    with pytest.raises(AttentionError, match="HTTP 503"):
        ctrl.fetch_queue()

    # Open WebUI falls back cleanly to direct URL when ticket mint fails
    res = ctrl.open_webui("/ui#board")
    assert res["ok"] is True
    assert opened_urls == ["http://gateway/ui#board"]
    client.close()


def test_attention_cli_headless_json_mode(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_sample_attention_payload())

    fake_client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://gateway")
    orig_init = AttentionController.__init__

    def _patched_init(self: AttentionController, **kwargs: Any) -> None:
        kwargs["http_client"] = fake_client
        orig_init(self, **kwargs)

    monkeypatch.setattr(AttentionController, "__init__", _patched_init)
    monkeypatch.setattr(ag_mod, "resolve_attention_token", lambda *_a, **_kw: "tok")

    rc = attention_main(["--json", "--gateway-url", "http://gateway"])
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["count"] == 4
    assert out["items"][0]["id"] == "AP-09"
    fake_client.close()


def test_attention_callback_token_through_real_bearer_auth_middleware() -> None:
    """Host callback.token works across ALL AttentionController endpoints while non-gate board routes stay 403."""
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient

    from mypai.gateway.api import BearerAuthMiddleware

    async def _ok(_request: Request) -> JSONResponse:
        return JSONResponse({"ok": True, "url": "http://127.0.0.1:22085/ui?ticket=t"})

    app = Starlette(
        routes=[
            Route("/v1/attention", _ok, methods=["GET"]),
            Route("/v1/approvals/{id}/plan", _ok, methods=["GET"]),
            Route("/v1/approvals/{id}/resolve", _ok, methods=["POST"]),
            Route("/v1/asks/{id}/answer", _ok, methods=["POST"]),
            Route("/v1/board/cards/{id}/approve-plan", _ok, methods=["POST"]),
            Route("/v1/board/cards/{id}/ship", _ok, methods=["POST"]),
            Route("/v1/board/cards/{id}/privacy-scope", _ok, methods=["POST"]),
            Route("/v1/ui/tickets", _ok, methods=["POST"]),
        ],
        middleware=[
            Middleware(
                BearerAuthMiddleware,
                token="agent-gw-tok",
                bridge_callback_token="host-cb-tok",
            )
        ],
    )
    client = TestClient(app)
    cb_hdr = {"Authorization": "Bearer host-cb-tok"}
    agent_hdr = {"Authorization": "Bearer agent-gw-tok"}

    for method, path in (
        ("GET", "/v1/attention"),
        ("GET", "/v1/approvals/AP-1/plan"),
        ("POST", "/v1/approvals/AP-1/resolve"),
        ("POST", "/v1/asks/AK-1/answer"),
        ("POST", "/v1/board/cards/WK-1/approve-plan"),
        ("POST", "/v1/board/cards/WK-1/ship"),
        ("POST", "/v1/ui/tickets"),
    ):
        assert client.request(method, path, headers=cb_hdr).status_code == 200, f"{method} {path}"

    # Host callback.token must NOT gain arbitrary board downgrade/mutation rights
    assert client.post("/v1/board/cards/WK-1/privacy-scope", headers=cb_hdr).status_code == 403
    # Agent token must remain rejected on bridge-only approval/ask/ticket routes
    assert client.post("/v1/approvals/AP-1/resolve", headers=agent_hdr).status_code == 403
    assert client.post("/v1/asks/AK-1/answer", headers=agent_hdr).status_code == 403
    assert client.post("/v1/ui/tickets", headers=agent_hdr).status_code == 403


def test_copy_to_clipboard_wl_copy_and_gdk_fallback() -> None:
    calls: list[tuple[list[str], dict[str, Any]]] = []
    gdk_calls: list[str] = []

    def _ok_runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        calls.append((cmd, kwargs))
        return SimpleNamespace(returncode=0)

    copied, backend = copy_to_clipboard(
        "  AT-0199test  ",
        gdk_setter=lambda t: gdk_calls.append(t) or True,
        which=lambda name: "/usr/bin/wl-copy" if name == "wl-copy" else None,
        runner=_ok_runner,
    )
    assert copied is True
    assert backend == "wl-copy"
    assert calls[0][0] == ["/usr/bin/wl-copy", "--", "AT-0199test"]
    assert calls[0][1]["stdin"] is subprocess.DEVNULL
    assert calls[0][1]["stdout"] is subprocess.DEVNULL
    assert calls[0][1]["stderr"] is subprocess.DEVNULL
    assert gdk_calls == []

    # Falls back to GDK when wl-copy is missing or fails
    def _fail_runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        return SimpleNamespace(returncode=1)

    copied2, backend2 = copy_to_clipboard(
        "AT-0199gdk",
        gdk_setter=lambda t: gdk_calls.append(t) or True,
        which=lambda _n: "/usr/bin/wl-copy",
        runner=_fail_runner,
    )
    assert copied2 is True
    assert backend2 == "gdk"
    assert gdk_calls == ["AT-0199gdk"]

    # Missing both wl-copy and GDK returns (False, "unavailable")
    assert copy_to_clipboard("AT-0199none", which=lambda _n: None) == (False, "unavailable")
    assert copy_to_clipboard("   ", which=lambda _n: None) == (False, "empty")


def test_attention_controller_capture_screen_success_cancel_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorded_cmds: list[tuple[list[str], dict[str, Any]]] = []
    copied_ids: list[str] = []

    def _happy_runner(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        recorded_cmds.append((cmd, kwargs))
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps(
                {
                    "ok": True,
                    "interactive": True,
                    "path": "/tmp/shot.png",
                    "attachment_id": "AT-0199cap1",
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(
        ag_mod.shutil, "which", lambda n: "/usr/bin/mypai-capture" if n == "mypai-capture" else None
    )
    ctrl = AttentionController(
        gateway_url="http://127.0.0.1:22085",
        token="secret-cb-tok",
        capture_runner=_happy_runner,
        clipboard_copier=lambda text: copied_ids.append(text) or (True, "wl-copy"),
    )
    res = ctrl.capture_screen()
    assert res == {
        "ok": True,
        "cancelled": False,
        "attachment_id": "AT-0199cap1",
        "path": "/tmp/shot.png",
        "copied": True,
        "clipboard_backend": "wl-copy",
    }
    assert copied_ids == ["AT-0199cap1"]
    cmd, kwargs = recorded_cmds[0]
    assert cmd == ["/usr/bin/mypai-capture", "--upload", "--gateway-url", "http://127.0.0.1:22085"]
    # Token must pass via env, never on CLI argv
    assert "--token" not in cmd
    assert "secret-cb-tok" not in cmd
    assert kwargs["env"]["PRINCIPAL_GATEWAY_TOKEN"] == "secret-cb-tok"
    ctrl.close()

    # Principal cancellation (exit code 2) returns cancelled=True without raising or copying
    cancel_ctrl = AttentionController(
        capture_runner=lambda *_a, **_kw: SimpleNamespace(
            returncode=2, stdout="", stderr="cancelled: Screenshot cancelled by Principal\n"
        ),
        clipboard_copier=lambda _t: pytest.fail("must not copy on cancel"),
    )
    cancel_res = cancel_ctrl.capture_screen()
    assert cancel_res == {"ok": False, "cancelled": True, "error": "Screen capture cancelled"}
    cancel_ctrl.close()

    # Sandbox forbidden (exit code 3) and error cases raise AttentionError
    for bad_rc, out, err, expected in [
        (3, "", "forbidden: host-only", "host-only"),
        (1, "", "error: portal missing", "portal missing"),
        (0, "not-json", "", "Invalid JSON"),
        (0, json.dumps({"ok": True}), "", "no attachment_id"),
    ]:
        bad_ctrl = AttentionController(
            capture_runner=lambda *_a, _rc=bad_rc, _o=out, _e=err, **_kw: SimpleNamespace(
                returncode=_rc, stdout=_o, stderr=_e
            ),
        )
        with pytest.raises(AttentionError, match=expected):
            bad_ctrl.capture_screen()
        bad_ctrl.close()

    def _timeout_runner(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=["mypai-capture"], timeout=5)

    timeout_ctrl = AttentionController(capture_runner=_timeout_runner)
    with pytest.raises(AttentionError, match="timed out"):
        timeout_ctrl.capture_screen()
    timeout_ctrl.close()


def _sample_mood_protocol() -> dict[str, Any]:
    return {
        "source": "builtin_fallback",
        "scale": [-3, -2, -1, 1, 2, 3],
        "evening": {
            "kind": "evening",
            "title": "Evening Review",
            "blocks": [
                {
                    "id": "block_1",
                    "title": "Energy & Drive",
                    "dimensions": [
                        {
                            "code": "E",
                            "name": "Energy",
                            "label": "Energy",
                            "question": "How was your energy today?",
                            "neg_anchor": "drained",
                            "pos_anchor": "energized",
                        },
                        {
                            "code": "MT",
                            "name": "Motivation",
                            "label": "Motivation",
                            "question": "How motivated were you?",
                            "neg_anchor": "avoidant",
                            "pos_anchor": "driven",
                        },
                    ],
                }
            ],
            "habits": [
                {"code": "K", "name": "Walk", "label": "Walk (K)"},
                {"code": "W", "name": "Workout", "label": "Workout (W)"},
                {"code": "A", "name": "Affirmation", "label": "Affirmation (A)"},
            ],
        },
        "morning": {
            "kind": "morning",
            "title": "Morning Check-In",
            "blocks": [
                {
                    "id": "morning",
                    "title": "Morning Check-In",
                    "dimensions": [
                        {
                            "code": "SC",
                            "name": "Sleep Quality",
                            "label": "Sleep Quality",
                            "question": "How did you sleep?",
                            "neg_anchor": "restless",
                            "pos_anchor": "restorative",
                        },
                        {
                            "code": "E",
                            "name": "Energy",
                            "label": "Energy",
                            "question": "How energized do you feel?",
                            "neg_anchor": "groggy",
                            "pos_anchor": "alert",
                        },
                    ],
                }
            ],
            "habits": [
                {"code": "A", "name": "Affirmation", "label": "Affirmation (A)"},
            ],
        },
    }


def _sample_mood_review(
    *,
    review_id: str = "MR-0199mood01",
    kind: str = "evening",
    status: str = "active",
    answers: dict[str, Any] | None = None,
    notes: dict[str, str] | None = None,
    session_note: str = "",
    habits: list[str] | None = None,
    recap_markdown: str = "",
    mood_md_row: str = "",
) -> dict[str, Any]:
    ans = answers or {}
    total = 12 if kind == "evening" else 2
    return {
        "id": review_id,
        "short_id": review_id,
        "kind": kind,
        "status": status,
        "journal_day": "2026-12-22",
        "answers": ans,
        "notes": notes or {},
        "session_note": session_note,
        "habits": habits or [],
        "answered_count": len(ans),
        "total_dimensions": total,
        "recap_markdown": recap_markdown,
        "mood_md_row": mood_md_row,
        "source": "desktop",
        "created_at": "2026-12-22T20:00:00Z",
        "updated_at": "2026-12-22T20:05:00Z",
        "completed_at": "2026-12-22T20:10:00Z" if status == "completed" else None,
        "expires_at": "2026-12-23T08:00:00Z",
    }


def _sample_mood_state(
    *,
    enabled: bool = True,
    active_reviews: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "enabled": enabled,
        "state_tool_available": True,
        "protocol_loaded": True,
        "protocol": _sample_mood_protocol(),
        "active_reviews": active_reviews or {},
        "recent_reviews": [],
        "mood_md_header": "| Day | E | MT | K | W | A |",
        "mood_md_rule": "| --- | --- | --- | --- | --- | --- |",
        "recent_history": [
            {
                "day": "2026-12-21",
                "markdown_row": "| 2026-12-21 | +2 | +1 | x | - | x |",
                "values": {"E": 2, "MT": 1},
            }
        ],
    }


def _install_fake_gtk(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Install deterministic in-memory GTK4/Libadwaita fakes without X11/Wayland."""
    toasts: list[str] = []
    gdk_clipboard_items: list[str] = []
    buttons: list[Any] = []
    toggle_buttons: list[Any] = []
    check_buttons: list[Any] = []
    entries: list[Any] = []
    labels: list[Any] = []
    view_stacks: list[Any] = []

    class _FakeWidget:
        def __init__(self, **kwargs: Any) -> None:
            self.kwargs = kwargs
            self.label = kwargs.get("label", "")
            self.sensitive = True
            self.spinning = False
            self.handlers: dict[str, list[Any]] = {}
            self.children: list[Any] = []
            self.child: Any = None
            self.css_classes: list[str] = []
            self.placeholder_text = ""

        def connect(self, sig: str, fn: Any) -> None:
            self.handlers.setdefault(sig, []).append(fn)

        def emit(self, sig: str, *args: Any) -> None:
            for fn in self.handlers.get(sig, []):
                fn(self, *args)

        def set_sensitive(self, val: bool) -> None:
            self.sensitive = bool(val)

        def set_label(self, val: str) -> None:
            self.label = val

        def add_css_class(self, cls: str) -> None:
            self.css_classes.append(cls)

        def start(self) -> None:
            self.spinning = True

        def stop(self) -> None:
            self.spinning = False

        def append(self, child: Any) -> None:
            self.children.append(child)

        def pack_start(self, child: Any) -> None:
            self.children.append(child)

        def pack_end(self, child: Any) -> None:
            self.children.append(child)

        def set_child(self, child: Any) -> None:
            self.child = child

        def get_first_child(self) -> Any:
            return self.children[0] if self.children else None

        def get_next_sibling(self) -> Any:
            return None

        def remove(self, child: Any) -> None:
            if child in self.children:
                self.children.remove(child)

        def set_placeholder_text(self, text: str) -> None:
            self.placeholder_text = text

        def __getattr__(self, _name: str) -> Any:
            return lambda *_a, **_kw: None

    class _FakeLabel(_FakeWidget):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            labels.append(self)

    class _FakeButton(_FakeWidget):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            buttons.append(self)

    class _FakeToggleButton(_FakeWidget):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.active = False
            toggle_buttons.append(self)

        def set_active(self, val: bool) -> None:
            val_b = bool(val)
            if self.active != val_b:
                self.active = val_b
                self.emit("toggled")

        def get_active(self) -> bool:
            return self.active

        def click(self) -> None:
            self.set_active(not self.active)

    class _FakeCheckButton(_FakeWidget):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.active = False
            check_buttons.append(self)

        def set_active(self, val: bool) -> None:
            val_b = bool(val)
            if self.active != val_b:
                self.active = val_b
                self.emit("toggled")

        def get_active(self) -> bool:
            return self.active

        def click(self) -> None:
            self.set_active(not self.active)

    class _FakeEntry(_FakeWidget):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self._text = ""
            entries.append(self)

        def set_text(self, text: str) -> None:
            self._text = text
            self.emit("changed")

        def get_text(self) -> str:
            return self._text

    class _FakeViewStackPage(_FakeWidget):
        def __init__(self, child: Any, name: str, title: str, icon_name: str = "") -> None:
            super().__init__()
            self.child = child
            self.name = name
            self.title = title
            self.icon_name = icon_name
            self.badge_number = 0
            self.needs_attention = False

        def set_badge_number(self, num: int) -> None:
            self.badge_number = num

        def set_needs_attention(self, val: bool) -> None:
            self.needs_attention = bool(val)

    class _FakeViewStack(_FakeWidget):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            self.pages: dict[str, _FakeViewStackPage] = {}
            self._visible_name: str | None = None
            view_stacks.append(self)

        def add_titled_with_icon(
            self, child: Any, name: str, title: str, icon_name: str
        ) -> _FakeViewStackPage:
            page = _FakeViewStackPage(child, name, title, icon_name)
            self.pages[name] = page
            if self._visible_name is None:
                self._visible_name = name
            return page

        def set_visible_child_name(self, name: str) -> None:
            self._visible_name = name
            self.emit("notify::visible-child-name")

        def get_visible_child_name(self) -> str | None:
            return self._visible_name

    class _FakeToastOverlay(_FakeWidget):
        def add_toast(self, toast: Any) -> None:
            toasts.append(toast.title)

    class _FakeApplication:
        def __init__(self, **_kwargs: Any) -> None:
            self._win = None

        def do_activate(self) -> None:
            return None

        def run(self, _argv: list[str]) -> int:
            self.do_activate()
            return 0

    class _FakeThread:
        def __init__(self, target: Any, daemon: bool = False) -> None:
            self._target = target

        def start(self) -> None:
            self._target()

    fake_adw = SimpleNamespace(
        Application=_FakeApplication,
        ApplicationWindow=_FakeWidget,
        HeaderBar=_FakeWidget,
        WindowTitle=_FakeWidget,
        ToastOverlay=_FakeToastOverlay,
        Toast=SimpleNamespace(new=lambda msg: SimpleNamespace(title=msg)),
        Clamp=_FakeWidget,
        StatusPage=_FakeWidget,
        Window=_FakeWidget,
        ViewStack=_FakeViewStack,
        ViewSwitcher=_FakeWidget,
        ViewSwitcherPolicy=SimpleNamespace(NARROW=0, WIDE=1),
    )
    fake_gtk = SimpleNamespace(
        Box=_FakeWidget,
        Button=_FakeButton,
        ToggleButton=_FakeToggleButton,
        CheckButton=_FakeCheckButton,
        Entry=_FakeEntry,
        Expander=_FakeWidget,
        FlowBox=_FakeWidget,
        Separator=_FakeWidget,
        Spinner=_FakeWidget,
        ScrolledWindow=_FakeWidget,
        Label=_FakeLabel,
        Orientation=SimpleNamespace(VERTICAL=1, HORIZONTAL=0),
        PolicyType=SimpleNamespace(NEVER=0, AUTOMATIC=1),
        Align=SimpleNamespace(CENTER=1),
        SelectionMode=SimpleNamespace(NONE=0),
    )
    fake_gdk = SimpleNamespace(
        Display=SimpleNamespace(
            get_default=lambda: SimpleNamespace(
                get_clipboard=lambda: SimpleNamespace(
                    set=lambda text: gdk_clipboard_items.append(text)
                )
            )
        )
    )
    fake_gio = SimpleNamespace(ApplicationFlags=SimpleNamespace(FLAGS_NONE=0))
    fake_glib = SimpleNamespace(
        PRIORITY_DEFAULT=0,
        idle_add=lambda fn, *args: fn(*args),
        timeout_add=lambda _ms, fn: (fn(), 1)[1],
        source_remove=lambda _tid: True,
        unix_signal_add=lambda *_a, **_kw: None,
    )
    fake_gi = SimpleNamespace(require_version=lambda *_a: None)

    modules = {
        "gi": fake_gi,
        "gi.repository.Adw": fake_adw,
        "gi.repository.Gdk": fake_gdk,
        "gi.repository.Gio": fake_gio,
        "gi.repository.GLib": fake_glib,
        "gi.repository.Gtk": fake_gtk,
    }
    orig_import = ag_mod.importlib.import_module
    monkeypatch.setattr(
        ag_mod.importlib,
        "import_module",
        lambda name: modules[name] if name in modules else orig_import(name),
    )
    monkeypatch.setattr(ag_mod.threading, "Thread", _FakeThread)
    return SimpleNamespace(
        toasts=toasts,
        gdk_clipboard_items=gdk_clipboard_items,
        buttons=buttons,
        toggle_buttons=toggle_buttons,
        check_buttons=check_buttons,
        entries=entries,
        labels=labels,
        view_stacks=view_stacks,
    )


def test_run_attention_gui_capture_button_toast_and_clipboard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify GTK4 HeaderBar Capture Screen button wiring, toast banner, and GDK clipboard fallback."""
    ui = _install_fake_gtk(monkeypatch)

    outcomes: list[tuple[int, str, str]] = [
        (0, json.dumps({"ok": True, "attachment_id": "AT-0199gui1"}), ""),
        (2, "", "cancelled: user aborted"),
        (1, "", "error: portal crashed"),
    ]

    def _seq_runner(*_a: Any, **_kw: Any) -> SimpleNamespace:
        rc, out, err = outcomes.pop(0)
        return SimpleNamespace(returncode=rc, stdout=out, stderr=err)

    def _queue_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"count": 0, "urgent_count": 0, "normal_count": 0, "low_count": 0, "items": []},
        )

    client = httpx.Client(transport=httpx.MockTransport(_queue_handler), base_url="http://gateway")
    ctrl = AttentionController(
        gateway_url="http://gateway",
        token="tok",
        http_client=client,
        capture_runner=_seq_runner,
        # Simulate wl-copy unavailable so UI main thread uses GDK clipboard fallback.
        clipboard_copier=lambda _t: (False, "unavailable"),
    )

    rc = run_attention_gui(ctrl)
    assert rc == 0

    cap_btns = [b for b in ui.buttons if b.label == "Capture Screen"]
    assert len(cap_btns) == 1
    cap_btn = cap_btns[0]

    # 1. Happy capture -> toast shows AT-ID and GDK clipboard receives it
    cap_btn.emit("clicked")
    assert cap_btn.sensitive is True
    assert ui.gdk_clipboard_items == ["AT-0199gui1"]
    assert any("AT-0199gui1" in t and "clipboard" in t for t in ui.toasts)

    # 2. Cancel -> subtle cancel toast, button re-enabled
    cap_btn.emit("clicked")
    assert cap_btn.sensitive is True
    assert "Screen capture cancelled" in ui.toasts

    # 3. Error -> error toast, button re-enabled
    cap_btn.emit("clicked")
    assert cap_btn.sensitive is True
    assert any("Capture failed: portal crashed" in t for t in ui.toasts)
    client.close()


def test_mood_scale_pill_habit_and_summary_helpers() -> None:
    """Zero is strictly excluded; pill re-click clears; habits & summary format cleanly."""
    assert MOOD_SCALE_VALUES == (-3, -2, -1, 1, 2, 3)
    assert 0 not in MOOD_SCALE_VALUES

    assert format_signed_rating(3) == "+3"
    assert format_signed_rating(-2) == "-2"
    with pytest.raises(ValueError):
        format_signed_rating(0)
    with pytest.raises(ValueError):
        format_signed_rating(4)

    # Pill toggle behavior
    assert toggle_pill_rating(None, 2) == 2
    assert toggle_pill_rating(2, -1) == -1
    assert toggle_pill_rating(2, 2) is None
    assert toggle_pill_rating("skip", 1) == 1
    with pytest.raises(ValueError):
        toggle_pill_rating(None, 0)

    # Habit canonical ordering
    habits = toggle_habit_code([], "A", True, kind="evening")
    assert habits == ["A"]
    habits = toggle_habit_code(habits, "K", True, kind="evening")
    assert habits == ["K", "A"]
    habits = toggle_habit_code(habits, "A", False, kind="evening")
    assert habits == ["K"]

    # Active review summary
    rev = ag_mod.MoodReviewResponse.model_validate(
        _sample_mood_review(
            kind="evening",
            answers={"E": 2, "MT": -1, "FK": 1, "PR": "skip"},
        )
    )
    assert format_active_review_summary(rev) == "Evening Review · 4/12 answered"


def test_resolve_mood_kind_and_cli_mood_flag(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Verify --mood resolution for None, auto (evening/morning hours), and explicit kinds."""
    assert resolve_mood_kind(None) is None
    assert resolve_mood_kind("evening") == "evening"
    assert resolve_mood_kind("MORNING") == "morning"
    assert (
        resolve_mood_kind("auto", now=datetime(2026, 12, 22, 16, 0, tzinfo=timezone.utc))
        == "evening"
    )
    assert (
        resolve_mood_kind("auto", now=datetime(2026, 12, 22, 23, 30, tzinfo=timezone.utc))
        == "evening"
    )
    assert (
        resolve_mood_kind("auto", now=datetime(2026, 12, 22, 4, 15, tzinfo=timezone.utc))
        == "evening"
    )
    assert (
        resolve_mood_kind("auto", now=datetime(2026, 12, 22, 6, 0, tzinfo=timezone.utc))
        == "morning"
    )
    assert (
        resolve_mood_kind("auto", now=datetime(2026, 12, 22, 15, 59, tzinfo=timezone.utc))
        == "morning"
    )
    with pytest.raises(ValueError):
        resolve_mood_kind("noon")

    launched: list[dict[str, Any]] = []
    monkeypatch.setattr(ag_mod, "resolve_attention_token", lambda *_a, **_kw: "cb-tok")
    monkeypatch.setattr(
        ag_mod,
        "run_attention_gui",
        lambda _ctrl, **kw: launched.append(kw) or 0,
    )

    assert attention_main([]) == 0
    assert launched[-1]["initial_mood_kind"] is None

    assert attention_main(["--mood", "morning"]) == 0
    assert launched[-1]["initial_mood_kind"] == "morning"

    assert attention_main(["--mood", "evening"]) == 0
    assert launched[-1]["initial_mood_kind"] == "evening"

    monkeypatch.setattr(
        ag_mod, "resolve_mood_kind", lambda raw: "evening" if raw == "auto" else None
    )
    assert attention_main(["--mood"]) == 0
    assert launched[-1]["initial_mood_kind"] == "evening"

    # Invalid --mood choice fails via argparse (SystemExit 2)
    with pytest.raises(SystemExit) as exc_info:
        attention_main(["--mood", "invalid"])
    assert exc_info.value.code == 2

    # --json --mood calls GET /v1/mood
    def _mood_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/mood"
        return httpx.Response(200, json=_sample_mood_state())

    fake_client = httpx.Client(
        transport=httpx.MockTransport(_mood_handler), base_url="http://gateway"
    )
    orig_init = AttentionController.__init__

    def _patched_init(self: AttentionController, **kwargs: Any) -> None:
        kwargs["http_client"] = fake_client
        orig_init(self, **kwargs)

    monkeypatch.setattr(AttentionController, "__init__", _patched_init)
    monkeypatch.setattr(ag_mod, "resolve_mood_kind", resolve_mood_kind)
    assert attention_main(["--json", "--mood", "evening"]) == 0
    dumped = json.loads(capsys.readouterr().out)
    assert dumped["enabled"] is True
    assert dumped["protocol"]["evening"]["kind"] == "evening"
    fake_client.close()


def test_attention_controller_mood_endpoints_and_error_handling() -> None:
    """Verify all 5 AttentionController mood methods, auth headers, payloads, and errors."""
    recorded: list[tuple[str, str, dict[str, Any] | None, str]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        auth = request.headers.get("authorization", "")
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        recorded.append((request.method, str(request.url.path), body, auth))

        if request.method == "GET" and request.url.path == "/v1/mood":
            return httpx.Response(
                200,
                json=_sample_mood_state(
                    active_reviews={"evening": _sample_mood_review(answers={"E": 2})}
                ),
            )
        if request.method == "POST" and request.url.path == "/v1/mood/reviews":
            assert isinstance(body, dict)
            return httpx.Response(200, json=_sample_mood_review(kind=body["kind"]))
        if request.method == "PATCH" and request.url.path == "/v1/mood/reviews/MR-0199mood01":
            return httpx.Response(
                200,
                json=_sample_mood_review(
                    answers={"MT": -1},
                    notes={"MT": "slow start"},
                    session_note="steady evening",
                    habits=["K", "A"],
                ),
            )
        if request.method == "POST" and request.url.path == "/v1/mood/reviews/MR-0199mood01/submit":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "review": _sample_mood_review(
                        status="completed",
                        answers={"MT": -1},
                        habits=["K", "A"],
                        mood_md_row="| 2026-12-22 | - | -1 | x | - | x |",
                    ),
                    "mood_md_header": "| Day | E | MT | K | W | A |",
                    "mood_md_rule": "| --- | --- | --- | --- | --- | --- |",
                    "mood_md_row": "| 2026-12-22 | - | -1 | x | - | x |",
                    "logged_dims": ["MT"],
                    "skipped_dims": ["E"],
                    "reset_habits": ["K", "A"],
                    "signal_cleaned": True,
                },
            )
        if request.method == "POST" and request.url.path == "/v1/mood/reviews/MR-0199mood01/cancel":
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "id": "MR-0199mood01",
                    "kind": "evening",
                    "status": "cancelled",
                    "signal_cleaned": True,
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://gateway")
    ctrl = AttentionController(
        gateway_url="http://gateway", token="cb-mood-tok", http_client=client
    )

    state = ctrl.fetch_mood_state()
    assert state.enabled is True
    assert state.active_reviews["evening"].answers == {"E": 2}

    started = ctrl.start_mood_review("evening", notify_signal=False, source="desktop")
    assert started.id == "MR-0199mood01"

    patched = ctrl.patch_mood_review(
        "MR-0199mood01",
        answers={"E": None, "MT": -1},
        notes={"E": "   ", "MT": "slow start"},
        session_note="steady evening",
        habits=["K", "A"],
    )
    assert patched.habits == ["K", "A"]

    submitted = ctrl.submit_mood_review("MR-0199mood01")
    assert submitted.ok is True
    assert submitted.mood_md_row == "| 2026-12-22 | - | -1 | x | - | x |"
    assert submitted.reset_habits == ["K", "A"]

    cancelled = ctrl.cancel_mood_review("MR-0199mood01")
    assert cancelled.status == "cancelled"

    assert recorded[0] == ("GET", "/v1/mood", None, "Bearer cb-mood-tok")
    assert recorded[1] == (
        "POST",
        "/v1/mood/reviews",
        {"kind": "evening", "notify_signal": False, "source": "desktop"},
        "Bearer cb-mood-tok",
    )
    assert recorded[2] == (
        "PATCH",
        "/v1/mood/reviews/MR-0199mood01",
        {
            "answers": {"E": None, "MT": -1},
            "notes": {"E": None, "MT": "slow start"},
            "session_note": "steady evening",
            "habits": ["K", "A"],
        },
        "Bearer cb-mood-tok",
    )
    assert recorded[3] == (
        "POST",
        "/v1/mood/reviews/MR-0199mood01/submit",
        {},
        "Bearer cb-mood-tok",
    )
    assert recorded[4] == (
        "POST",
        "/v1/mood/reviews/MR-0199mood01/cancel",
        {},
        "Bearer cb-mood-tok",
    )

    # Client-side zero exclusion & empty review_id guards
    invalid_answers: dict[str, Any] = {"E": 0}
    with pytest.raises(ValidationError):
        ctrl.patch_mood_review("MR-0199mood01", answers=invalid_answers)
    with pytest.raises(AttentionError, match="empty"):
        ctrl.submit_mood_review("   ")
    with pytest.raises(AttentionError, match="empty"):
        ctrl.cancel_mood_review("")
    client.close()

    # HTTP 403 / 422 / malformed JSON raise AttentionError
    def _err_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/mood":
            return httpx.Response(403, json={"error": "bridge callback token required"})
        if request.url.path.endswith("/submit"):
            return httpx.Response(422, json={"error": "At least one rating or habit is required"})
        return httpx.Response(200, json={"unexpected": True})

    err_client = httpx.Client(
        transport=httpx.MockTransport(_err_handler), base_url="http://gateway"
    )
    err_ctrl = AttentionController(
        gateway_url="http://gateway", token="agent-tok", http_client=err_client
    )
    with pytest.raises(AttentionError, match="HTTP 403"):
        err_ctrl.fetch_mood_state()
    with pytest.raises(AttentionError, match="HTTP 422"):
        err_ctrl.submit_mood_review("MR-0199mood01")
    with pytest.raises(AttentionError, match="Invalid MoodReviewResponse"):
        err_ctrl.start_mood_review("evening")
    err_client.close()


def test_run_attention_gui_mood_form_auto_start_patch_submit_and_cancel(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify GTK4 Mood tab auto-start, zero-excluded pills, habits, notes, Save Review, and Cancel."""
    ui = _install_fake_gtk(monkeypatch)
    requests_seen: list[tuple[str, str, dict[str, Any] | None]] = []
    copied_rows: list[str] = []
    active_review: dict[str, Any] | None = None

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_review
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        requests_seen.append((request.method, str(request.url.path), body))

        if request.method == "GET" and request.url.path == "/v1/attention":
            return httpx.Response(
                200,
                json={
                    "count": 0,
                    "urgent_count": 0,
                    "normal_count": 0,
                    "low_count": 0,
                    "items": [],
                },
            )
        if request.method == "GET" and request.url.path == "/v1/mood":
            active = {"evening": active_review} if active_review is not None else {}
            return httpx.Response(200, json=_sample_mood_state(active_reviews=active))
        if request.method == "POST" and request.url.path == "/v1/mood/reviews":
            assert isinstance(body, dict)
            active_review = _sample_mood_review(
                review_id="MR-0199gui01",
                kind=body["kind"],
                recap_markdown="- 2 completed tasks",
            )
            return httpx.Response(200, json=active_review)
        if request.method == "PATCH" and request.url.path == "/v1/mood/reviews/MR-0199gui01":
            assert active_review is not None
            assert isinstance(body, dict)
            if "answers" in body:
                for k, v in body["answers"].items():
                    if v is None:
                        active_review["answers"].pop(k, None)
                    else:
                        active_review["answers"][k] = v
            if "notes" in body:
                for k, v in body["notes"].items():
                    if v is None:
                        active_review["notes"].pop(k, None)
                    else:
                        active_review["notes"][k] = v
            if "session_note" in body:
                active_review["session_note"] = body["session_note"]
            if "habits" in body:
                active_review["habits"] = list(body["habits"])
            active_review["answered_count"] = len(active_review["answers"])
            return httpx.Response(200, json=active_review)
        if request.method == "POST" and request.url.path == "/v1/mood/reviews/MR-0199gui01/submit":
            assert active_review is not None
            completed = dict(active_review)
            completed["status"] = "completed"
            completed["mood_md_row"] = "| 2026-12-22 | +1 | - | x | - | - |"
            active_review = None
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "review": completed,
                    "mood_md_header": "| Day | E | MT | K | W | A |",
                    "mood_md_rule": "| --- | --- | --- | --- | --- | --- |",
                    "mood_md_row": "| 2026-12-22 | +1 | - | x | - | - |",
                    "logged_dims": ["E"],
                    "skipped_dims": ["MT"],
                    "reset_habits": ["K"],
                    "signal_cleaned": False,
                },
            )
        if request.method == "POST" and request.url.path == "/v1/mood/reviews/MR-0199gui01/cancel":
            active_review = None
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "id": "MR-0199gui01",
                    "kind": "evening",
                    "status": "cancelled",
                    "signal_cleaned": False,
                },
            )
        return httpx.Response(404, json={"error": "not found"})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://gateway")
    ctrl = AttentionController(
        gateway_url="http://gateway",
        token="cb-tok",
        http_client=client,
        clipboard_copier=lambda t: copied_rows.append(t) or (True, "wl-copy"),
    )

    rc = run_attention_gui(ctrl, initial_mood_kind="evening")
    assert rc == 0
    assert ui.view_stacks[0].get_visible_child_name() == "mood"

    # Zero is never rendered as a pill
    pill_labels = [tb.label for tb in ui.toggle_buttons if tb.label not in ("Evening", "Morning")]
    assert "0" not in pill_labels
    assert "+3" in pill_labels and "-3" in pill_labels

    # First tap auto-starts draft and patches E=+2
    plus_two_pills = [tb for tb in ui.toggle_buttons if tb.label == "+2"]
    plus_two_pills[0].click()
    assert any(m == "POST" and p == "/v1/mood/reviews" for m, p, _ in requests_seen)
    assert any(m == "PATCH" and b == {"answers": {"E": 2}} for m, _p, b in requests_seen)

    # Re-clicking +2 clears E to null
    plus_two_pills[0].click()
    assert plus_two_pills[0].get_active() is False
    assert any(m == "PATCH" and b == {"answers": {"E": None}} for m, _p, b in requests_seen)

    # Clicking +1 sets E=+1
    plus_one_pills = [tb for tb in ui.toggle_buttons if tb.label == "+1"]
    plus_one_pills[0].click()
    assert any(m == "PATCH" and b == {"answers": {"E": 1}} for m, _p, b in requests_seen)

    # Habit toggle Walk (K)
    walk_cbs = [cb for cb in ui.check_buttons if cb.label == "Walk (K)"]
    assert len(walk_cbs) == 1
    walk_cbs[0].click()
    assert any(m == "PATCH" and b == {"habits": ["K"]} for m, _p, b in requests_seen)

    # Entry note & session note
    dim_note_entries = [e for e in ui.entries if "Optional note for E" in e.placeholder_text]
    assert len(dim_note_entries) == 1
    dim_note_entries[0].set_text("good sleep")
    assert any(m == "PATCH" and b == {"notes": {"E": "good sleep"}} for m, _p, b in requests_seen)

    # Save Review commits and displays mood_md_row banner with Copy Row
    save_btns = [b for b in ui.buttons if b.label == "Save Review"]
    save_btns[-1].emit("clicked")
    assert any(
        m == "POST" and p == "/v1/mood/reviews/MR-0199gui01/submit" for m, p, _ in requests_seen
    )
    assert "Mood review saved" in ui.toasts
    assert any("| 2026-12-22 | +1 | - | x | - | - |" in lbl.label for lbl in ui.labels)

    copy_btns = [b for b in ui.buttons if b.label == "Copy Row"]
    assert len(copy_btns) >= 1
    copy_btns[-1].emit("clicked")
    assert "Copied mood-md row to clipboard" in ui.toasts

    # Start again and Cancel
    plus_one_pills = [tb for tb in ui.toggle_buttons if tb.label == "+1"]
    plus_one_pills[-2].click()  # select E=+1 on refreshed form
    cancel_btns = [b for b in ui.buttons if b.label == "Cancel"]
    cancel_btns[-1].emit("clicked")
    assert any(
        m == "POST" and p == "/v1/mood/reviews/MR-0199gui01/cancel" for m, p, _ in requests_seen
    )
    assert "Mood review cancelled" in ui.toasts
    client.close()


def test_run_attention_gui_queue_pinned_mood_banner_switches_to_mood(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active mood review shows pinned card on Queue page and switches ViewStack to Mood."""
    ui = _install_fake_gtk(monkeypatch)
    active_rev = _sample_mood_review(
        kind="evening",
        answers={"E": 2, "MT": 1, "FK": -1, "PR": 2},
    )

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/attention":
            return httpx.Response(
                200,
                json={
                    "count": 0,
                    "urgent_count": 0,
                    "normal_count": 0,
                    "low_count": 0,
                    "items": [],
                },
            )
        if request.url.path == "/v1/mood":
            return httpx.Response(
                200, json=_sample_mood_state(active_reviews={"evening": active_rev})
            )
        return httpx.Response(404)

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://gateway")
    ctrl = AttentionController(gateway_url="http://gateway", token="cb-tok", http_client=client)

    assert run_attention_gui(ctrl) == 0
    assert ui.view_stacks[0].get_visible_child_name() == "queue"
    assert any("Evening Review · 4/12 answered" in lbl.label for lbl in ui.labels)

    open_mood_btns = [b for b in ui.buttons if b.label == "Open Mood Form"]
    assert len(open_mood_btns) == 1
    open_mood_btns[0].emit("clicked")
    assert ui.view_stacks[0].get_visible_child_name() == "mood"
    client.close()
