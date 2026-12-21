"""Offline unit tests for headless Quick-Attention GUI controller & CLI."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from mypai.desktop import attention_gui as ag_mod
from mypai.desktop.attention_gui import (
    AttentionController,
    AttentionError,
    group_items_by_urgency,
    resolve_attention_token,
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

    # 2. Env var wins over files
    monkeypatch.setenv("PRINCIPAL_GATEWAY_TOKEN", "env-gw-tok")
    assert (
        resolve_attention_token(
            "",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == "env-gw-tok"
    )

    # 3. Runtime callback token file beats state fallback
    monkeypatch.delenv("PRINCIPAL_GATEWAY_TOKEN", raising=False)
    assert (
        resolve_attention_token(
            "",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == "runtime-cb-tok"
    )

    # 4. State callback token file used when runtime missing
    rt_tok.unlink()
    assert (
        resolve_attention_token(
            "",
            callback_token_paths=[rt_tok, st_tok],
            allow_kpxc_fallback=False,
        )
        == "state-cb-tok"
    )

    # 5. Returns empty string when nothing available and kpxc disabled
    st_tok.unlink()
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
