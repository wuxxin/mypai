"""Offline unit tests for headless Quick-Attention GUI controller & CLI."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import httpx
import pytest

from mypai.desktop import attention_gui as ag_mod
from mypai.desktop.attention_gui import (
    AttentionController,
    AttentionError,
    copy_to_clipboard,
    extract_item_ui_surface,
    format_routing_pill_label,
    group_items_by_urgency,
    item_symbolic_icon,
    resolve_attention_token,
    run_attention_gui,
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

    def _queue_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/presence":
            return httpx.Response(
                200, json={"routing_mode": "auto", "preferred_channel": "desktop"}
            )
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


def test_run_attention_gui_routing_pill_and_inline_a2ui_surface(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify HeaderBar 4-mode routing pill, symbolic cards, and inline A2UI submission."""
    ui = _install_fake_gtk(monkeypatch)
    recorded: list[tuple[str, str, dict[str, Any] | None]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8")) if req.content else None
        recorded.append((req.method, req.url.path, body))
        if req.url.path == "/v1/presence":
            return httpx.Response(
                200, json={"routing_mode": "auto", "preferred_channel": "desktop"}
            )
        if req.url.path == "/v1/presence/routing":
            return httpx.Response(
                200,
                json={
                    "routing_mode": (body or {}).get("mode", "auto"),
                    "preferred_channel": "desktop",
                },
            )
        if req.url.path == "/v1/attention":
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "urgent_count": 0,
                    "normal_count": 1,
                    "low_count": 0,
                    "items": [
                        {
                            "id": "AK-ui1",
                            "short_id": "AK-ui1",
                            "kind": "ask",
                            "urgency": "normal",
                            "title": "Bio Check-In",
                            "summary": "Quick energy check",
                            "source": "lifeos",
                            "metadata": {
                                "ui_surface": {
                                    "version": "a2ui/0.8",
                                    "surface_id": "surf-bio-1",
                                    "components": [
                                        {
                                            "type": "choice_group",
                                            "id": "energy",
                                            "label": "Energy",
                                            "options": ["low", "high"],
                                            "default": "high",
                                        },
                                        {
                                            "type": "toggle",
                                            "id": "rested",
                                            "label": "Rested",
                                            "default": True,
                                        },
                                    ],
                                    "actions": [
                                        {
                                            "id": "submit",
                                            "label": "Save Check-In",
                                            "style": "primary",
                                        }
                                    ],
                                }
                            },
                        }
                    ],
                },
            )
        return httpx.Response(200, json={"ok": True})

    client = httpx.Client(transport=httpx.MockTransport(_handler), base_url="http://gateway")
    ctrl = AttentionController(gateway_url="http://gateway", token="cb-tok", http_client=client)

    assert format_routing_pill_label("auto", "desktop") == "Auto · Desktop"
    queue = ctrl.fetch_queue()
    assert item_symbolic_icon(queue.items[0]) == "dialog-question-symbolic"
    assert extract_item_ui_surface(queue.items[0]) is not None

    assert run_attention_gui(ctrl) == 0

    # HeaderBar routing pill exists and clicking cycles routing mode via POST /v1/presence/routing
    routing_btns = [b for b in ui.buttons if "Auto · Desktop" in b.label]
    assert len(routing_btns) == 1
    routing_btns[0].emit("clicked")
    assert ("POST", "/v1/presence/routing", {"mode": "desktop"}) in recorded
    assert routing_btns[0].label == "Desktop"

    # Inline A2UI surface rendered and submits validated form_answers to POST /v1/asks/{id}/answer
    save_btns = [b for b in ui.buttons if b.label == "Save Check-In"]
    assert len(save_btns) == 1
    save_btns[0].emit("clicked")
    ask_posts = [b for m, p, b in recorded if m == "POST" and p == "/v1/asks/AK-ui1/answer"]
    assert len(ask_posts) == 1
    assert ask_posts[0] is not None
    assert ask_posts[0]["form_answers"] == {"energy": "high", "rested": True}
    client.close()


def test_attention_gui_wish_button_dialog_and_voice_note_toggle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify GTK4 Wish header button -> Wish dialog -> atomic FeedbackQueue save & host mic toggle."""
    from mypai.desktop.attention_gui import VoiceNoteCaptureResult
    from mypai.feedback_queue import FeedbackQueue

    ui = _install_fake_gtk(monkeypatch)
    shot = tmp_path / "portal-shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
    queue = FeedbackQueue(tmp_path / "ui-feedback")

    voice_calls = 0

    class _FakeVoiceCtrl:
        def __init__(self) -> None:
            self.recording = False

        async def toggle(self) -> VoiceNoteCaptureResult:
            nonlocal voice_calls
            voice_calls += 1
            if not self.recording:
                self.recording = True
                return VoiceNoteCaptureResult(ok=True, recording=True)
            self.recording = False
            return VoiceNoteCaptureResult(
                ok=True,
                recording=False,
                transcript="Add dark mode contrast tweak to wish queue",
                route="wish",
                target_entity_id="FB-0199test",
                auto_filed=True,
            )

        async def shutdown(self) -> None:
            self.recording = False

    def _capture_runner(cmd: list[str], **_kw: Any) -> SimpleNamespace:
        assert "--upload" not in cmd
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"ok": True, "path": str(shot), "uri": shot.as_uri()}),
            stderr="",
        )

    def _gw_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/presence":
            return httpx.Response(
                200, json={"routing_mode": "auto", "preferred_channel": "desktop"}
            )
        return httpx.Response(
            200,
            json={"count": 0, "urgent_count": 0, "normal_count": 0, "low_count": 0, "items": []},
        )

    client = httpx.Client(transport=httpx.MockTransport(_gw_handler), base_url="http://gateway")
    bio_calls: list[str] = []
    ctrl = AttentionController(
        gateway_url="http://gateway",
        token="cb-tok",
        http_client=client,
        capture_runner=_capture_runner,
        feedback_queue=queue,
        voice_note_controller=cast(Any, _FakeVoiceCtrl()),
        biofeedback_runner=lambda: (bio_calls.append("bio"), {"ok": True})[1],
    )

    assert run_attention_gui(ctrl, open_biofeedback=True) == 0
    assert bio_calls == ["bio"]

    # 1. Click "Wish" header button -> opens dialog -> fill note & route -> click Save to Wish Queue
    wish_btns = [b for b in ui.buttons if b.label == "Wish"]
    assert len(wish_btns) == 1
    wish_btns[0].emit("clicked")

    route_entries = [e for e in ui.entries if "route" in e.placeholder_text.lower()]
    note_entries = [e for e in ui.entries if "polish" in e.placeholder_text.lower()]
    assert len(route_entries) == 1
    assert len(note_entries) == 1
    route_entries[0].set_text("#/sessions")
    note_entries[0].set_text("Tighten KPI card horizontal gap")

    save_btns = [b for b in ui.buttons if b.label == "Save to Wish Queue"]
    assert len(save_btns) == 1
    save_btns[0].emit("clicked")

    saved = queue.list_items()
    assert len(saved) == 1
    assert saved[0].source == "gtk4"
    assert saved[0].surface == "webui"
    assert saved[0].route == "#/sessions"
    assert saved[0].title == "Tighten KPI card horizontal gap"
    assert saved[0].image_path is not None
    assert any("Saved UI Wish FB-" in t for t in ui.toasts)

    # 2. Private LifeOS cues are rejected cleanly from wish queue
    with pytest.raises(AttentionError, match="private LifeOS"):
        ctrl.save_wish(note="Check ~/agent-private/lifeos/USER/STATE/current.json")

    # 3. Click compact mic button twice -> starts then stops and shows routing receipt toast
    mic_btns = [
        b for b in ui.buttons if b.kwargs.get("icon_name") == "audio-input-microphone-symbolic"
    ]
    assert len(mic_btns) == 1
    mic_btns[0].emit("clicked")
    assert any("Recording voice note" in t for t in ui.toasts)
    mic_btns[0].emit("clicked")
    assert voice_calls == 2
    assert any("UI Wish Queue (FB-0199test)" in t for t in ui.toasts)

    ctrl.close()
    client.close()
