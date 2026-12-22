"""Hermetic FastAPI/Starlette route and fail-closed auth isolation tests for Mood Review."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

from mypai.defaults import DEFAULT_UI_USERNAME
from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig, MoodConfig
from mypai.gateway.mood import MoodReviewEngine
from mypai.gateway.mood_schemas import MoodReviewResponse
from mypai.gateway.presence import PrincipalPresenceState
from tests.test_mood_engine import FakeSignalAdapter, FakeSubprocess, InMemoryMoodDB


class _StubChannel:
    name = "signal"
    sse_connected = True


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


class _StubGatewayDB(InMemoryMoodDB):
    """Combined minimal GatewayDatabase stub supporting UI sessions, overview, and MoodDB."""

    def __init__(self) -> None:
        super().__init__()
        self._ui_sessions: dict[str, dict[str, Any]] = {}

    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        del limit
        return []

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        self._ui_sessions[session_hash] = {
            "session_hash": session_hash,
            "csrf_token": csrf_token,
            "pw_fingerprint": pw_fingerprint,
            "auth_method": auth_method,
            "expires_at": expires_at,
        }

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        return self._ui_sessions.get(session_hash)

    async def delete_ui_session(self, session_hash: str) -> None:
        self._ui_sessions.pop(session_hash, None)


def _build_test_app(
    tmp_path: Path,
    *,
    bridge_token: str | None = "bridge-secret-token",
    gateway_token: str = "agent-gateway-token",
    ui_password: str = "ui-test-pass",
) -> tuple[TestClient, MoodReviewEngine, FakeSignalAdapter, _StubGatewayDB]:
    proto = tmp_path / "MoodProtocol.md"
    proto.write_text(
        "| Code | Name | Question | − | + |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| E | SecretProtoEnergy | Private protocol question? | Very tired | Super fresh |\n",
        encoding="utf-8",
    )
    state_ts = tmp_path / "State.ts"
    state_ts.write_text("// stub\n", encoding="utf-8")

    cfg = GatewayConfig(
        bearer_token=gateway_token,
        ui_password=ui_password,
        mood=MoodConfig(
            enabled=True,
            protocol_path=proto,
            state_tool_path=state_ts,
            review_ttl_hours=12,
            signal_notify_on_trigger=True,
        ),
    )
    db = _StubGatewayDB()
    presence = PrincipalPresenceState(cfg.presence)
    adapter = FakeSignalAdapter()
    fixed_now = datetime(2026, 12, 22, 22, 15, tzinfo=timezone.utc)
    mood = MoodReviewEngine(
        cfg,
        db,
        presence=presence,
        signal_adapter=adapter,
        now_fn=lambda: fixed_now,
        local_tz=timezone.utc,
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        presence=presence,
        mood=mood,
        probe_external_overview=False,
        bridge_callback_token=bridge_token,
        bridge_callback_token_path=tmp_path / "missing-callback.token",
    )
    return TestClient(app), mood, adapter, db


def _login_ui(client: TestClient, password: str = "ui-test-pass") -> str:
    resp = client.post(
        "/ui/login",
        json={"username": DEFAULT_UI_USERNAME, "password": password},
        headers={"Origin": "http://testserver"},
    )
    assert resp.status_code == 200
    csrf = str(resp.json()["csrf_token"])
    assert csrf
    return csrf


def test_v1_mood_bridge_only_auth_isolation(tmp_path: Path) -> None:
    client, _mood, _adapter, _db = _build_test_app(tmp_path)
    agent_headers = {"Authorization": "Bearer agent-gateway-token"}
    bridge_headers = {"Authorization": "Bearer bridge-secret-token"}

    # Start one review using bridge token so we have a real review_id to probe
    started = client.post(
        "/v1/mood/reviews",
        json={"kind": "evening"},
        headers=bridge_headers,
    )
    assert started.status_code == 201
    review_id = started.json()["id"]

    bridge_only_cases: list[tuple[str, str, dict[str, Any] | None]] = [
        ("GET", "/v1/mood", None),
        ("POST", "/v1/mood/reviews", {"kind": "evening"}),
        ("PATCH", f"/v1/mood/reviews/{review_id}", {"answers": {"E": 2}}),
        ("POST", f"/v1/mood/reviews/{review_id}/submit", None),
        ("POST", f"/v1/mood/reviews/{review_id}/cancel", None),
    ]

    for method, path, body in bridge_only_cases:
        # 1. Unauthenticated -> 401
        r_unauth = client.request(method, path, json=body)
        assert r_unauth.status_code == 401, f"{method} {path} unauthenticated must be 401"

        # 2. PRINCIPAL_GATEWAY_TOKEN (cloud/agent) -> 403
        r_agent = client.request(method, path, json=body, headers=agent_headers)
        assert r_agent.status_code == 403, f"{method} {path} with agent token must be 403"

        # 3. Invalid token -> 403
        r_bad = client.request(
            method,
            path,
            json=body,
            headers={"Authorization": "Bearer wrong-token"},
        )
        assert r_bad.status_code == 403, f"{method} {path} with bad token must be 403"

    # Bridge token can read GET /v1/mood and patch/cancel cleanly
    r_state = client.get("/v1/mood", headers=bridge_headers)
    assert r_state.status_code == 200
    assert r_state.headers.get("cache-control") == "no-store"
    assert r_state.json()["protocol_loaded"] is True
    assert review_id in r_state.json()["active_reviews"]["evening"]["id"]

    r_patch = client.patch(
        f"/v1/mood/reviews/{review_id}",
        json={"answers": {"E": 2}, "notes": {"E": "bridge private note"}},
        headers=bridge_headers,
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["answers"] == {"E": 2}
    assert r_patch.json()["notes"] == {"E": "bridge private note"}

    r_cancel = client.post(f"/v1/mood/reviews/{review_id}/cancel", headers=bridge_headers)
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"


def test_v1_mood_fails_closed_when_bridge_token_missing(tmp_path: Path) -> None:
    client, _mood, _adapter, _db = _build_test_app(tmp_path, bridge_token="")
    resp = client.get("/v1/mood", headers={"Authorization": "Bearer agent-gateway-token"})
    assert resp.status_code == 503


def test_v1_mood_trigger_dual_token_and_strictly_non_pii(tmp_path: Path) -> None:
    client, _mood, _adapter, _db = _build_test_app(tmp_path)
    agent_headers = {"Authorization": "Bearer agent-gateway-token"}
    bridge_headers = {"Authorization": "Bearer bridge-secret-token"}

    # Unauthenticated -> 401; wrong token -> 403
    assert client.post("/v1/mood/reviews/trigger", json={"kind": "evening"}).status_code == 401
    assert (
        client.post(
            "/v1/mood/reviews/trigger",
            json={"kind": "evening"},
            headers={"Authorization": "Bearer nope"},
        ).status_code
        == 403
    )

    # PRINCIPAL_GATEWAY_TOKEN allowed on trigger -> strictly non-PII receipt
    r_agent = client.post(
        "/v1/mood/reviews/trigger",
        json={
            "kind": "evening",
            "source": "dagu:evening-review",
            "recap_markdown": "CONFIDENTIAL CALENDAR EVENT",
            "notify_signal": True,
        },
        headers=agent_headers,
    )
    assert r_agent.status_code == 200
    body = r_agent.json()
    assert set(body.keys()) == {
        "ok",
        "id",
        "kind",
        "status",
        "journal_day",
        "created",
        "signal_sent",
    }
    assert body["ok"] is True
    assert body["kind"] == "evening"
    assert body["created"] is True
    assert body["signal_sent"] is True
    assert "CONFIDENTIAL" not in r_agent.text
    assert "SecretProtoEnergy" not in r_agent.text

    # Bridge token also allowed on trigger (resumes existing active review)
    r_bridge = client.post(
        "/v1/mood/reviews/trigger",
        json={"kind": "evening", "notify_signal": False},
        headers=bridge_headers,
    )
    assert r_bridge.status_code == 200
    assert r_bridge.json()["id"] == body["id"]
    assert r_bridge.json()["created"] is False


def test_ui_mood_full_lifecycle_csrf_and_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, _mood, _adapter, _db = _build_test_app(tmp_path)

    # Unauthenticated UI routes -> 401
    assert client.get("/ui/mood").status_code == 401
    assert client.post("/ui/mood/reviews", json={"kind": "evening"}).status_code == 401

    csrf = _login_ui(client)
    csrf_headers = {"X-CSRF-Token": csrf, "Origin": "http://testserver"}

    # Missing CSRF on UI mutation -> 403
    assert client.post("/ui/mood/reviews", json={"kind": "evening"}).status_code == 403

    # Start evening review via UI
    started = client.post("/ui/mood/reviews", json={"kind": "evening"}, headers=csrf_headers)
    assert started.status_code == 201
    review = MoodReviewResponse.model_validate(started.json())
    assert review.kind == "evening"
    assert review.status == "active"

    # Rating 0 -> 422
    r_zero = client.patch(
        f"/ui/mood/reviews/{review.id}",
        json={"answers": {"E": 0}},
        headers=csrf_headers,
    )
    assert r_zero.status_code == 422

    # Out-of-kind dim 'SC' on evening -> 422
    r_wrong_dim = client.patch(
        f"/ui/mood/reviews/{review.id}",
        json={"answers": {"SC": 2}},
        headers=csrf_headers,
    )
    assert r_wrong_dim.status_code == 422

    # Empty submit -> 422
    r_empty = client.post(f"/ui/mood/reviews/{review.id}/submit", headers=csrf_headers)
    assert r_empty.status_code == 422

    # Valid patch + atomic submit
    r_patch = client.patch(
        f"/ui/mood/reviews/{review.id}",
        json={
            "answers": {"E": 3, "MT": -2},
            "notes": {"MT": "private procrastination note"},
            "habits": ["W"],
        },
        headers=csrf_headers,
    )
    assert r_patch.status_code == 200
    assert r_patch.json()["answered_count"] == 2

    md_out = "\n".join(
        [
            "| Datum | Ene | Mot | Unr | Tem | Ang | Fok | Glü | Aus | Sel | Sta | Soz | Pro | SC |",
            "| :--- | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: | :-: |",
            "| 2026-12-22 | +3 | -2 |  |  |  |  |  |  |  |  |  |  |  |",
        ]
    )

    async def _fake_exec(*argv: str, **_kwargs: Any) -> FakeSubprocess:
        if argv[2] == "mood-md":
            return FakeSubprocess(returncode=0, stdout=md_out)
        return FakeSubprocess(returncode=0, stdout="ok")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    r_sub = client.post(f"/ui/mood/reviews/{review.id}/submit", headers=csrf_headers)
    assert r_sub.status_code == 200
    sub = r_sub.json()
    assert sub["ok"] is True
    assert sub["logged_dims"] == ["E", "MT"]
    assert sub["reset_habits"] == ["W"]
    assert sub["mood_md_row"].startswith("| 2026-12-22 | +3 | -2 |")

    # GET /ui/mood reflects completed review in recent_reviews and parsed recent_history
    r_state = client.get("/ui/mood")
    assert r_state.status_code == 200
    state = r_state.json()
    assert state["active_reviews"] == {}
    assert len(state["recent_reviews"]) == 1
    assert state["recent_reviews"][0]["status"] == "completed"
    assert len(state["recent_history"]) == 1
    assert state["recent_history"][0]["values"]["E"] == 3


def test_overview_exposes_only_non_pii_mood_summary(tmp_path: Path) -> None:
    client, _mood, _adapter, _db = _build_test_app(tmp_path)
    agent_headers = {"Authorization": "Bearer agent-gateway-token"}
    bridge_headers = {"Authorization": "Bearer bridge-secret-token"}

    # Start both evening and morning reviews and store sensitive private notes
    ev = client.post("/v1/mood/reviews", json={"kind": "evening"}, headers=bridge_headers).json()
    mo = client.post("/v1/mood/reviews", json={"kind": "morning"}, headers=bridge_headers).json()
    client.patch(
        f"/v1/mood/reviews/{ev['id']}",
        json={
            "answers": {"E": -3},
            "notes": {"E": "SUPER_SECRET_DIARY_TEXT"},
            "session_note": "PRIVATE_SESSION_NOTE",
        },
        headers=bridge_headers,
    )
    client.patch(
        f"/v1/mood/reviews/{mo['id']}",
        json={"answers": {"SC": 2}},
        headers=bridge_headers,
    )

    # /v1/overview (accessible to PRINCIPAL_GATEWAY_TOKEN) must contain ONLY non-PII summary
    ov_resp = client.get("/v1/overview", headers=agent_headers)
    assert ov_resp.status_code == 200
    ov = ov_resp.json()
    assert ov["mood"] == {
        "enabled": True,
        "active_count": 2,
        "active_kinds": ["evening", "morning"],
    }
    assert "SUPER_SECRET_DIARY_TEXT" not in ov_resp.text
    assert "PRIVATE_SESSION_NOTE" not in ov_resp.text
    assert "SecretProtoEnergy" not in ov_resp.text
    assert "Private protocol question" not in ov_resp.text

    # /ui/overview returns the same non-PII summary
    _login_ui(client)
    ui_ov_resp = client.get("/ui/overview")
    assert ui_ov_resp.status_code == 200
    assert ui_ov_resp.json()["mood"] == {
        "enabled": True,
        "active_count": 2,
        "active_kinds": ["evening", "morning"],
    }


def test_head_v1_mood_cannot_bypass_bridge_only_auth(tmp_path: Path) -> None:
    """P1 regression: Starlette auto-serves HEAD for GET /v1/mood; must enforce bridge token."""
    client, _mood, _adapter, _db = _build_test_app(tmp_path)
    agent_headers = {"Authorization": "Bearer agent-gateway-token"}
    bridge_headers = {"Authorization": "Bearer bridge-secret-token"}

    for path in ("/v1/mood", "/v1/mood/"):
        assert client.head(path).status_code == 401
        assert client.head(path, headers=agent_headers).status_code == 403

    head_ok = client.head("/v1/mood", headers=bridge_headers)
    assert head_ok.status_code == 200
