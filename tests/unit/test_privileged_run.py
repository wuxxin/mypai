"""Unit tests for POST /{v1,internal}/privileged/run, TOCTOU digest, and approval dispatch."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.testclient import TestClient

from mypai.gateway.config import GatewayConfig
from mypai.gateway.context import GatewayContext
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.events import UiEventBus
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.role_auth import (
    ROLE_TOKEN_ENV_VARS,
    RoleBearerAuthMiddleware,
    RoleTokenRegistry,
)
from mypai.gateway.routes.system import build_system_routes
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.system_dispatch import (
    PRIVILEGED_PROFILES,
    compute_privileged_digest,
    dispatch_privileged_run_if_present,
    dispatch_system_op_if_present,
    validate_privileged_run_request,
)
from mypai.gateway.ui_auth import UiAuthManager

TOKENS: dict[str, str] = {
    "admin": "priv-admin-tok",
    "admin-cloud": "priv-admin-cloud-tok",
    "coordinator": "priv-coord-tok",
    "peer": "priv-peer-tok",
    "peer-cloud": "priv-peer-cloud-tok",
    "limited": "priv-limited-tok",
    "dagu-internal": "priv-dagu-tok",
    "desktop-bridge": "priv-bridge-tok",
}


@dataclass
class _SendResult:
    sent_ts: int


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send_message(self, text: str, **kwargs: Any) -> _SendResult:
        del kwargs
        self.messages.append(text)
        return _SendResult(sent_ts=123456)


class _StubDB:
    async def ping(self) -> bool:
        return True


def _make_privileged_app(
    tmp_path: Path,
) -> tuple[TestClient, AsyncMock, DesktopBridgeClient, _FakeChannel, PrincipalRoutingEngine]:
    cfg = GatewayConfig()
    presence = PrincipalPresenceState(cfg.presence)
    presence.update_desktop_state(active=True, idle_ms=0, locked=False, dnd=False, connected=True)
    channel = _FakeChannel()
    created_approvals: list[dict[str, Any]] = []

    async def _create_approval(**kwargs: Any) -> dict[str, Any]:
        ap = {
            "id": f"AP-PRIV-{len(created_approvals) + 1}",
            "status": "pending",
            **kwargs,
        }
        created_approvals.append(ap)
        return ap

    approvals = AsyncMock()
    approvals.set_on_resolved = MagicMock()
    approvals.create_approval = AsyncMock(side_effect=_create_approval)

    desktop = DesktopBridgeClient(tmp_path / "missing.sock")
    desktop.send_notification = AsyncMock(return_value=77)  # type: ignore[method-assign]
    desktop.close_notification = AsyncMock(return_value=True)  # type: ignore[method-assign]
    desktop.close_request = AsyncMock(return_value=True)  # type: ignore[method-assign]
    run_priv_mock = AsyncMock(
        return_value={
            "ok": True,
            "exit_code": 0,
            "stdout": "pushed",
            "unit": "mypai-priv-1.service",
        }
    )
    setattr(desktop, "run_privileged", run_priv_mock)

    routing = PrincipalRoutingEngine(
        cfg,
        None,
        cast(Any, channel),
        approvals,
        None,
        presence,
        desktop_bridge=desktop,
    )
    ui_auth = UiAuthManager(db=object(), ui_password="pw")
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, channel),
        approvals=approvals,
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=presence,
        routing=routing,
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=ui_auth,
        dagu_proxy=DaguReverseProxy(cfg, ui_auth),
        started_at=datetime.now(timezone.utc),
    )
    env = {
        env_var: TOKENS[token_id.removeprefix("token:")]
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items()
    }
    registry = RoleTokenRegistry.from_env(env=env)
    app = Starlette(
        routes=build_system_routes(ctx),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    return TestClient(app), approvals, desktop, channel, routing


def test_privileged_digest_matches_cross_track_contract() -> None:
    assert set(PRIVILEGED_PROFILES.keys()) == {
        "git-push",
        "gh-pr-merge",
        "web-task",
        "hotrun-omp-real-home",
    }
    assert PRIVILEGED_PROFILES["git-push"].secret_keys == ("GH_TOKEN",)
    assert PRIVILEGED_PROFILES["gh-pr-merge"].secret_keys == ("GH_TOKEN",)
    assert PRIVILEGED_PROFILES["web-task"].secret_keys == ("WEB_TASK_CREDENTIAL",)
    assert PRIVILEGED_PROFILES["hotrun-omp-real-home"].secret_keys == ()

    args = ["origin", "main"]
    expected = hashlib.sha256(
        json.dumps(
            {"args": args, "profile": "git-push", "secret_keys": ["GH_TOKEN"]},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    assert (
        compute_privileged_digest(profile="git-push", args=args, secret_keys=["GH_TOKEN"])
        == expected
    )


def test_validate_privileged_run_rejects_kpxc_and_unknown_profiles() -> None:
    spec, clean = validate_privileged_run_request(profile="git-push", args=["origin", "main"])
    assert spec.name == "git-push"
    assert clean == ["origin", "main"]

    with pytest.raises(ValueError, match="Unknown privileged capability profile"):
        validate_privileged_run_request(profile="arbitrary-shell", args=["whoami"])

    with pytest.raises(ValueError, match="kpxc://"):
        validate_privileged_run_request(profile="git-push", args=["kpxc://mypai/secret-entry"])

    with pytest.raises(ValueError, match="kpxc://"):
        validate_privileged_run_request(
            profile="web-task",
            args=["https://example.com"],
            raw_payload={"profile": "web-task", "secret_keys": ["GH_TOKEN"]},
        )

    with pytest.raises(ValueError, match="--secret"):
        validate_privileged_run_request(profile="gh-pr-merge", args=["--secret=GH_TOKEN=foo", "42"])

    with pytest.raises(ValueError, match="metacharacter"):
        validate_privileged_run_request(profile="git-push", args=["origin; rm -rf /"])


def test_privileged_run_routes_role_gating_and_high_risk_cc_both(tmp_path: Path) -> None:
    client, approvals, _desktop, _channel, _routing = _make_privileged_app(tmp_path)

    # POST /v1/privileged/run succeeds for peer/coordinator/admin -> 202 + HIGH-RISK cc_both
    for role, profile, args in (
        ("peer", "git-push", ["origin", "main"]),
        ("coordinator", "gh-pr-merge", ["123", "--squash"]),
        ("admin", "web-task", ["https://example.com/form"]),
    ):
        resp = client.post(
            "/v1/privileged/run",
            headers={"Authorization": f"Bearer {TOKENS[role]}"},
            json={"profile": profile, "args": args, "reason": "verified release"},
        )
        assert resp.status_code == 202, resp.text
        data = resp.json()
        assert data["ok"] is True
        assert data["profile"] == profile
        assert data["args"] == args
        assert data["digest"] == compute_privileged_digest(
            profile=profile,
            args=args,
            secret_keys=PRIVILEGED_PROFILES[profile].secret_keys,
        )
        ap = data["approval"]
        assert ap["risk"] == "high"
        assert ap["urgency"] == "urgent"
        assert ap["routing_target"] == "cc_both"
        assert ap["action_hash"] == data["digest"]

    assert approvals.create_approval.await_count == 3

    # token:limited denied on /v1/privileged/run (even with spoofed header)
    r_lim = client.post(
        "/v1/privileged/run",
        headers={
            "Authorization": f"Bearer {TOKENS['limited']}",
            "X-MyPAI-Peers-Role": "admin",
        },
        json={"profile": "git-push", "args": ["origin", "main"]},
    )
    assert r_lim.status_code == 403

    # Arbitrary kpxc:// URI rejected with 422
    r_kpxc = client.post(
        "/v1/privileged/run",
        headers={"Authorization": f"Bearer {TOKENS['admin']}"},
        json={"profile": "git-push", "args": ["kpxc://mypai/gh-token"]},
    )
    assert r_kpxc.status_code == 422
    assert "kpxc://" in r_kpxc.json()["error"]

    # Caller-supplied secret_keys rejected with 422
    r_sec = client.post(
        "/v1/privileged/run",
        headers={"Authorization": f"Bearer {TOKENS['admin']}"},
        json={"profile": "git-push", "args": ["origin"], "secret_keys": ["CUSTOM_KEY"]},
    )
    assert r_sec.status_code == 422

    # POST /internal/privileged/run allowed for dagu-internal & desktop-bridge ONLY
    r_int_ok = client.post(
        "/internal/privileged/run",
        headers={"Authorization": f"Bearer {TOKENS['dagu-internal']}"},
        json={"profile": "gh-pr-merge", "args": ["42"]},
    )
    assert r_int_ok.status_code == 202
    assert r_int_ok.json()["approval"]["risk"] == "high"

    for denied_role in ("admin", "coordinator", "peer", "limited"):
        assert (
            client.post(
                "/internal/privileged/run",
                headers={"Authorization": f"Bearer {TOKENS[denied_role]}"},
                json={"profile": "gh-pr-merge", "args": ["42"]},
            ).status_code
            == 403
        )


@pytest.mark.asyncio
async def test_privileged_run_approval_dispatch_and_toctou_tamper_guard(tmp_path: Path) -> None:
    desktop = DesktopBridgeClient(tmp_path / "missing.sock")
    run_priv_mock = AsyncMock(return_value={"ok": True, "exit_code": 0, "stdout": "merged"})
    setattr(desktop, "run_privileged", run_priv_mock)
    channel = _FakeChannel()
    events: list[tuple[str, dict[str, Any]]] = []

    async def log_event(event_kind: str, **kwargs: Any) -> None:
        events.append((event_kind, kwargs))

    args = ["42", "--squash"]
    digest = compute_privileged_digest(profile="gh-pr-merge", args=args, secret_keys=["GH_TOKEN"])
    approval = {
        "id": "AP-PRIV-OK",
        "source": "agent:/privileged",
        "status": "approved",
        "metadata": {
            "privileged_run": {
                "profile": "gh-pr-merge",
                "args": args,
                "secret_keys": ["GH_TOKEN"],
                "digest": digest,
            }
        },
    }

    dispatched: set[str] = set()
    # Dispatches cleanly via unified dispatch_system_op_if_present hook
    await dispatch_system_op_if_present(
        desktop=desktop,
        channel=cast(Any, channel),
        log_event_fn=log_event,
        dispatched_ids=dispatched,
        approval=approval,
    )
    run_priv_mock.assert_awaited_once_with(
        profile="gh-pr-merge",
        args=args,
        digest=digest,
        approval_id="AP-PRIV-OK",
    )
    assert events[-1][0] == "privileged_run_dispatched"

    # Idempotent: second call for same approval_id is a no-op
    await dispatch_privileged_run_if_present(
        desktop=desktop,
        channel=cast(Any, channel),
        log_event_fn=log_event,
        dispatched_ids=dispatched,
        approval=approval,
    )
    assert run_priv_mock.await_count == 1

    # TOCTOU tamper detection: args modified after digest was computed -> aborted, never dispatched
    tampered = {
        "id": "AP-PRIV-TAMPER",
        "source": "agent:/privileged",
        "status": "approved",
        "metadata": {
            "privileged_run": {
                "profile": "gh-pr-merge",
                "args": ["999", "--admin"],
                "secret_keys": ["GH_TOKEN"],
                "digest": digest,
            }
        },
    }
    await dispatch_privileged_run_if_present(
        desktop=desktop,
        channel=cast(Any, channel),
        log_event_fn=log_event,
        dispatched_ids=dispatched,
        approval=tampered,
    )
    assert run_priv_mock.await_count == 1
    assert events[-1][0] == "privileged_run_failed"
    assert any("TOCTOU digest mismatch" in msg for msg in channel.messages)
