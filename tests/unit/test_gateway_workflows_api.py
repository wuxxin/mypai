"""Unit and route tests for DaguWorkflowTrigger.list_dags and GET /v1/workflows/dags."""

from __future__ import annotations

import base64
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig
from mypai.gateway.workflow import DaguWorkflowTrigger

SAMPLE_DAGS: list[dict[str, Any]] = [
    {
        "fileName": "lifeos-memory-consolidation",
        "dag": {"name": "lifeos-memory-consolidation", "description": "Memory consolidation"},
        "suspended": False,
    },
    {
        "fileName": "lifeos-signal-digest",
        "dag": {"name": "lifeos-signal-digest", "description": "Signal digest"},
        "suspended": False,
    },
    {
        "fileName": "",
        "dag": {"name": "lifeos-fallback-name", "description": "Name fallback when fileName empty"},
        "suspended": True,
    },
    {
        "fileName": "Lifeos-WrongCase",
        "dag": {"name": "Lifeos-WrongCase", "description": "Case-sensitive check"},
        "suspended": False,
    },
    {
        "fileName": "daily-digest",
        "dag": {"name": "daily-digest", "description": "Daily digest"},
        "suspended": False,
    },
]


class _StubChannel:
    name = "signal"
    sse_connected = True


class _StubApprovals:
    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return []

    async def list_approvals(self) -> list[dict[str, Any]]:
        return []


class _StubDB:
    async def ping(self) -> bool:
        return True

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        del limit
        return []


def _make_dagu_trigger(
    handler: Any,
    *,
    password: str = "super-secret-dagu-pw",
) -> tuple[DaguWorkflowTrigger, httpx.AsyncClient, GatewayConfig]:
    cfg = GatewayConfig(
        token_admin="gateway-agent-token",
        dagu_base_url="http://127.0.0.1:22080",
        dagu_auth_user="mypai",
        dagu_auth_password=password,
    )
    client = httpx.AsyncClient(
        base_url=f"{cfg.dagu_base_url}/",
        auth=httpx.BasicAuth(cfg.dagu_auth_user, cfg.dagu_auth_password),
        transport=httpx.MockTransport(handler),
    )
    return DaguWorkflowTrigger(cfg, client=client), client, cfg


@pytest.mark.asyncio
async def test_list_dags_prefix_filtering_case_sensitivity_and_basic_auth() -> None:
    seen: list[tuple[str, str, dict[str, str], str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            (
                request.method,
                request.url.path,
                dict(request.url.params),
                request.headers.get("authorization"),
            )
        )
        return httpx.Response(200, json={"dags": SAMPLE_DAGS})

    dagu, client, cfg = _make_dagu_trigger(handler)
    expected_auth = "Basic " + base64.b64encode(
        f"{cfg.dagu_auth_user}:{cfg.dagu_auth_password}".encode()
    ).decode("ascii")

    try:
        all_dags = await dagu.list_dags()
        assert len(all_dags) == 5
        assert seen[0] == ("GET", "/api/v1/dags", {"perPage": "100"}, expected_auth)

        lifeos_dags = await dagu.list_dags(prefix="lifeos-", per_page=50)
        assert [d.get("fileName") or d["dag"]["name"] for d in lifeos_dags] == [
            "lifeos-memory-consolidation",
            "lifeos-signal-digest",
            "lifeos-fallback-name",
        ]
        assert seen[1] == ("GET", "/api/v1/dags", {"perPage": "50"}, expected_auth)

        # Case-sensitive prefix matching excludes lowercase "lifeos-*"
        upper_dags = await dagu.list_dags(prefix="Lifeos-")
        assert [d["fileName"] for d in upper_dags] == ["Lifeos-WrongCase"]
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_list_dags_handles_non_list_and_propagates_http_errors() -> None:
    def empty_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"dags": None})

    dagu_empty, client_empty, _ = _make_dagu_trigger(empty_handler)
    try:
        assert await dagu_empty.list_dags() == []
    finally:
        await client_empty.aclose()

    def err_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"message": "boom"})

    dagu_err, client_err, _ = _make_dagu_trigger(err_handler)
    try:
        with pytest.raises(httpx.HTTPStatusError):
            await dagu_err.list_dags()
    finally:
        await client_err.aclose()


def _build_client(
    workflows: Any,
    *,
    bearer_token: str = "gateway-agent-token",
    dagu_password: str = "super-secret-dagu-pw",
) -> TestClient:
    cfg = GatewayConfig(
        token_admin=bearer_token,
        dagu_base_url="http://127.0.0.1:22080",
        dagu_auth_user="mypai",
        dagu_auth_password=dagu_password,
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        workflows=workflows,
        probe_external_overview=False,
    )
    return TestClient(app)


def test_get_workflows_dags_auth_method_enforcement_and_filtering() -> None:
    dagu_pw = "super-secret-dagu-pw-never-leak"

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/v1/dags"
        return httpx.Response(200, json={"dags": SAMPLE_DAGS})

    dagu, async_client, _ = _make_dagu_trigger(handler, password=dagu_pw)
    client = _build_client(dagu, dagu_password=dagu_pw)
    auth_headers = {"Authorization": "Bearer gateway-agent-token"}

    try:
        # Missing or wrong bearer token fails closed
        assert client.get("/v1/workflows/dags").status_code == 401
        assert (
            client.get(
                "/v1/workflows/dags",
                headers={"Authorization": "Bearer wrong-token"},
            ).status_code
            == 403
        )

        # Strictly read-only (GET-only)
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            resp_m = client.request(method, "/v1/workflows/dags", headers=auth_headers)
            assert resp_m.status_code == 405

        # Unfiltered listing
        resp_all = client.get("/v1/workflows/dags", headers=auth_headers)
        assert resp_all.status_code == 200
        assert resp_all.headers.get("cache-control") == "no-store"
        body_all = resp_all.json()
        assert body_all["ok"] is True
        assert body_all["prefix"] is None
        assert body_all["count"] == 5
        assert len(body_all["dags"]) == 5
        assert dagu_pw not in resp_all.text

        # Prefix-filtered listing
        resp_pref = client.get("/v1/workflows/dags?prefix=lifeos-", headers=auth_headers)
        assert resp_pref.status_code == 200
        body_pref = resp_pref.json()
        assert body_pref["ok"] is True
        assert body_pref["prefix"] == "lifeos-"
        assert body_pref["count"] == 3
        assert [d.get("fileName") or d["dag"]["name"] for d in body_pref["dags"]] == [
            "lifeos-memory-consolidation",
            "lifeos-signal-digest",
            "lifeos-fallback-name",
        ]
        assert dagu_pw not in resp_pref.text

        # Invalid per_page returns 422
        assert (
            client.get("/v1/workflows/dags?per_page=abc", headers=auth_headers).status_code == 422
        )
        assert client.get("/v1/workflows/dags?per_page=0", headers=auth_headers).status_code == 422
    finally:
        client.close()
        import asyncio

        asyncio.run(async_client.aclose())


def test_get_workflows_dags_upstream_errors_and_secret_hygiene() -> None:
    dagu_pw = "ultra-secret-basic-auth-pw"
    auth_headers = {"Authorization": "Bearer gateway-agent-token"}

    # 1. Unconfigured workflows -> 503
    client_none = _build_client(None, dagu_password=dagu_pw)
    try:
        r = client_none.get("/v1/workflows/dags", headers=auth_headers)
        assert r.status_code == 503
        assert r.json()["ok"] is False
        assert dagu_pw not in r.text
    finally:
        client_none.close()

    # 2. Dagu HTTP 500 -> 502 JSON without leaking password
    def err_500(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text=f"internal error {dagu_pw}")

    dagu_500, async_500, _ = _make_dagu_trigger(err_500, password=dagu_pw)
    client_500 = _build_client(dagu_500, dagu_password=dagu_pw)
    try:
        r = client_500.get("/v1/workflows/dags", headers=auth_headers)
        assert r.status_code == 502
        payload = r.json()
        assert payload["ok"] is False
        assert "500" in payload["error"]
        assert dagu_pw not in r.text
    finally:
        client_500.close()
        import asyncio

        asyncio.run(async_500.aclose())

    # 3. Dagu connection error -> 503 JSON without leaking password
    def conn_err(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"failed connecting with {dagu_pw}", request=request)

    dagu_conn, async_conn, _ = _make_dagu_trigger(conn_err, password=dagu_pw)
    client_conn = _build_client(dagu_conn, dagu_password=dagu_pw)
    try:
        r = client_conn.get("/v1/workflows/dags", headers=auth_headers)
        assert r.status_code == 503
        payload = r.json()
        assert payload["ok"] is False
        assert "ConnectError" in payload["error"]
        assert dagu_pw not in r.text
    finally:
        client_conn.close()
        import asyncio

        asyncio.run(async_conn.aclose())


def test_gateway_fronted_workflows_routes_role_and_cloud_privacy_guards() -> None:
    """Verify build_workflow_proxy_routes (/v1/workflows/{read,change,execute,watch}, /dagu/*, /pulse/*)."""
    import asyncio
    import json
    from datetime import datetime, timezone

    from starlette.applications import Starlette
    from starlette.middleware import Middleware

    from mypai.gateway.context import GatewayContext
    from mypai.gateway.dagu_proxy import DaguReverseProxy
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.pulse_proxy import PulseReverseProxy
    from mypai.gateway.role_auth import (
        ROLE_TOKEN_ENV_VARS,
        RoleBearerAuthMiddleware,
        RoleTokenRegistry,
    )
    from mypai.gateway.routes.workflows import build_workflow_proxy_routes
    from mypai.gateway.ui_auth import UiAuthManager

    dagu_pw = "dagu-mcp-never-leak-pw"
    mcp_calls: list[tuple[str, dict[str, Any]]] = []

    def dagu_mcp_handler(request: httpx.Request) -> httpx.Response:
        expected_basic = "Basic " + base64.b64encode(f"mypai:{dagu_pw}".encode()).decode("ascii")
        assert request.headers.get("authorization") == expected_basic
        payload = json.loads(request.content.decode("utf-8"))
        method = payload.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Mcp-Session-Id": "dagu-sess-1"},
                json={"jsonrpc": "2.0", "id": payload["id"], "result": {"ok": True}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "tools/call":
            params = payload["params"]
            mcp_calls.append((params["name"], params["arguments"]))
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json"},
                json={
                    "jsonrpc": "2.0",
                    "id": payload["id"],
                    "result": {
                        "content": [{"type": "text", "text": f"ok:{params['name']}"}],
                        "isError": False,
                    },
                },
            )
        return httpx.Response(400)

    def dagu_ui_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"dagu_ui": True})

    def pulse_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"pulse_ui": True})

    tokens = {
        "admin": "wf-admin-tok",
        "admin-cloud": "wf-admin-cloud-tok",
        "coordinator": "wf-coord-tok",
        "peer": "wf-peer-tok",
        "peer-cloud": "wf-peer-cloud-tok",
        "limited": "wf-limited-tok",
        "dagu-internal": "wf-dagu-tok",
        "desktop-bridge": "wf-bridge-tok",
    }
    env = {
        env_var: tokens[token_id.removeprefix("token:")]
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items()
    }
    registry = RoleTokenRegistry.from_env(env=env)
    cfg = GatewayConfig(
        ui_password="wf-ui-password",
        dagu_base_url="http://127.0.0.1:22080/dagu",
        dagu_auth_user="mypai",
        dagu_auth_password=dagu_pw,
    )
    ui_auth = UiAuthManager(db=object(), ui_password=cfg.ui_password)
    dagu_proxy = DaguReverseProxy(cfg, ui_auth, transport=httpx.MockTransport(dagu_ui_handler))
    pulse_proxy = PulseReverseProxy(
        cfg,
        ui_auth,
        pulse_token="wf-pulse-tok",
        transport=httpx.MockTransport(pulse_handler),
    )
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=None,
        routing=None,
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=ui_auth,
        dagu_proxy=dagu_proxy,
        started_at=datetime.now(timezone.utc),
    )
    app = Starlette(
        routes=build_workflow_proxy_routes(
            ctx,
            pulse_proxy=pulse_proxy,
            dagu_mcp_transport=httpx.MockTransport(dagu_mcp_handler),
        ),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    client = TestClient(app)

    def hdr(role: str, extra: dict[str, str] | None = None) -> dict[str, str]:
        out = {"Authorization": f"Bearer {tokens[role]}"}
        if extra:
            out.update(extra)
        return out

    try:
        # 1. token:limited denied on all /v1/workflows/*
        for op in ("read", "change", "execute", "watch"):
            assert (
                client.post(f"/v1/workflows/{op}", headers=hdr("limited"), json={}).status_code
                == 403
            )

        # 2. Ephemeral flag denies even admin
        assert (
            client.post(
                "/v1/workflows/read?ephemeral=1",
                headers=hdr("admin"),
                json={"target": "dags"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/v1/workflows/execute",
                headers=hdr("admin", {"X-MyPAI-Ephemeral": "1"}),
                json={"action": "start", "name": "pricing-check"},
            ).status_code
            == 403
        )

        # 3. Role gating: peer can read/watch/execute stored DAG, denied change & inline_spec
        r_peer_read = client.post(
            "/v1/workflows/read",
            headers=hdr("peer"),
            json={"target": "dags", "query": "perPage=10"},
        )
        assert r_peer_read.status_code == 200
        assert r_peer_read.json()["tool"] == "dagu_read"
        assert dagu_pw not in r_peer_read.text

        r_peer_watch = client.post(
            "/v1/workflows/watch",
            headers=hdr("peer"),
            json={"target": "run", "name": "hitl-smoke", "dagRunId": "run-1"},
        )
        assert r_peer_watch.status_code == 200

        assert (
            client.post(
                "/v1/workflows/change",
                headers=hdr("peer"),
                json={
                    "type": "upsert_dag",
                    "name": "test-dag",
                    "spec": "steps:\n  - name: a\n    command: echo ok",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/v1/workflows/execute",
                headers=hdr("peer"),
                json={
                    "action": "enqueue",
                    "targetType": "inline_spec",
                    "name": "ad-hoc",
                    "spec": "steps:\n  - name: a\n    command: echo ok",
                },
            ).status_code
            == 403
        )

        # 4. Coordinator allowed change (defaults mode="preview") & inline_spec, denied admin op
        r_coord_change = client.post(
            "/v1/workflows/change",
            headers=hdr("coordinator"),
            json={
                "type": "upsert_dag",
                "name": "cloud-safe-dag",
                "spec": "steps:\n  - name: ping\n    command: echo ok",
            },
        )
        assert r_coord_change.status_code == 200
        assert mcp_calls[-1] == (
            "dagu_change",
            {
                "type": "upsert_dag",
                "name": "cloud-safe-dag",
                "spec": "steps:\n  - name: ping\n    command: echo ok",
                "mode": "preview",
            },
        )
        assert (
            client.post(
                "/v1/workflows/execute",
                headers=hdr("coordinator"),
                json={"action": "start", "name": "admin-upgrade"},
            ).status_code
            == 403
        )

        # 5. Fail-closed cloud privacy-boundary guard blocks lifeos=true and all private paths
        cloud_hdr = hdr(
            "admin", {"X-MyPAI-Caller-Llm": "cloud", "X-MyPAI-Sandbox": "antigravity-gui"}
        )
        blocked_payloads = [
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "sneaky-1",
                "spec": "workerSelector:\n  lifeos: 'true'\nsteps:\n  - name: x\n    command: echo hi",
            },
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "sneaky-2",
                "spec": "steps:\n  - name: x\n    command: cat ~/agent-private/notes.md",
            },
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "sneaky-3",
                "spec": "steps:\n  - name: x\n    command: ls $LIFEOS_CWD/USER/state.json",
            },
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "sneaky-4",
                "spec": "steps:\n  - name: x\n    command: cat MEMORY/log.md",
            },
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "sneaky-5",
                "spec": "steps:\n  - name: x\n    command: cat PIM/state/latest.json",
            },
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "sneaky-6",
                "spec": "steps:\n  - name: x\n    command: cat MoodProtocol.md",
            },
            {
                "action": "start",
                "name": "lifeos-memory-consolidation",
            },
            {
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "bad-yaml",
                "spec": "steps: [unclosed",
            },
        ]
        for bad in blocked_payloads:
            r_blk = client.post("/v1/workflows/execute", headers=cloud_hdr, json=bad)
            assert r_blk.status_code == 403, f"Expected cloud privacy block for {bad}"
            assert "cloud privacy boundary" in r_blk.json()["error"].lower()

        # Safe non-private cloud spec succeeds
        r_cloud_ok = client.post(
            "/v1/workflows/execute",
            headers=cloud_hdr,
            json={
                "action": "enqueue",
                "targetType": "inline_spec",
                "name": "cloud-lint-check",
                "spec": "queue: verify-cloud\nsteps:\n  - name: lint\n    command: echo ok",
            },
        )
        assert r_cloud_ok.status_code == 200

        # 6. Mounted /dagu/* and /pulse/* strictly reject Bearer tokens, accept UI cookie
        assert client.get("/dagu/api/v1/dags", headers=hdr("admin")).status_code == 401
        assert client.get("/pulse/api/telos", headers=hdr("admin")).status_code == 401

        raw_cookie, _ = asyncio.run(ui_auth.create_session(auth_method="password"))
        client.cookies.set(ui_auth.cookie_name, raw_cookie)
        assert client.get("/dagu/api/v1/dags").status_code == 200
        assert client.get("/pulse/api/telos").status_code == 200
    finally:
        client.close()


def test_sanitize_cloud_workflow_data_dagu_v2_32_nested_wrappers() -> None:
    """Verify recursive sanitization of Dagu v2.32+ nested ``data`` mappings and lists."""
    import json

    from mypai.gateway.routes.workflows import (
        _sanitize_cloud_workflow_data,
        _sanitize_cloud_workflow_result,
    )

    # 1. structuredContent.data.items runs list filters private runs and updates total/count
    runs_payload: dict[str, Any] = {
        "target": "runs",
        "data": {
            "items": [
                {"name": "lifeos-memory-consolidation", "dagRunId": "run-1"},
                {"name": "pim-sync-local", "dagRunId": "run-2"},
                {"name": "personal-signal-ingest", "dagRunId": "run-3"},
                {"name": "morning-brief", "dagRunId": "run-4"},
                {"name": "hitl-smoke", "dagRunId": "run-5"},
                {"name": "board-build-cloud", "dagRunId": "run-6"},
            ],
            "total": 6,
            "count": 6,
        },
    }
    clean_runs, blocked = _sanitize_cloud_workflow_data(runs_payload)
    assert blocked is False
    assert clean_runs["target"] == "runs"
    assert [it["name"] for it in clean_runs["data"]["items"]] == [
        "hitl-smoke",
        "board-build-cloud",
    ]
    assert clean_runs["data"]["total"] == 2
    assert clean_runs["data"]["count"] == 2

    # 2. structuredContent.data.items dags list filters private path patterns without blocking safe DAGs
    dags_payload: dict[str, Any] = {
        "target": "dags",
        "data": {
            "items": [
                {
                    "fileName": "custom-notes.yaml",
                    "dag": {
                        "name": "custom-notes",
                        "description": "Reads ~/agent-private/lifeos/USER/profile.md",
                    },
                },
                {
                    "fileName": "memory-reader.yaml",
                    "dag": {
                        "name": "memory-reader",
                        "spec": "steps:\n  - command: cat MEMORY/daily.md",
                    },
                },
                {
                    "fileName": "hitl-smoke.yaml",
                    "dag": {
                        "name": "hitl-smoke",
                        "queue": "verify-cloud",
                    },
                },
            ],
            "total": 3,
            "count": 3,
        },
    }
    clean_dags, blocked = _sanitize_cloud_workflow_data(dags_payload)
    assert blocked is False
    assert [it["dag"]["name"] for it in clean_dags["data"]["items"]] == ["hitl-smoke"]
    assert clean_dags["data"]["total"] == 1
    assert clean_dags["data"]["count"] == 1

    # 3. Single private DAG wrapped in structuredContent.data fails closed
    clean_priv, blocked = _sanitize_cloud_workflow_data(
        {"target": "dag", "data": {"name": "pim-sync-local"}}
    )
    assert clean_priv is None
    assert blocked is True

    # 4. Nested list directly under data filters private entries and updates outer total/count
    clean_list_data, blocked = _sanitize_cloud_workflow_data(
        {
            "target": "runs",
            "total": 3,
            "count": 3,
            "data": [
                {"name": "lifeos-daily"},
                {"name": "morning-brief"},
                {"name": "hitl-smoke"},
            ],
        }
    )
    assert blocked is False
    assert [it["name"] for it in clean_list_data["data"]] == ["hitl-smoke"]
    assert clean_list_data["total"] == 1
    assert clean_list_data["count"] == 1

    # 5. Outer keys (excluding data) are still validated via is_private_dag_entry()
    clean_outer_priv_name, blocked = _sanitize_cloud_workflow_data(
        {
            "target": "dag",
            "name": "lifeos-daily",
            "data": {"items": [{"name": "hitl-smoke"}], "total": 1},
        }
    )
    assert clean_outer_priv_name is None
    assert blocked is True

    clean_outer_priv_path, blocked = _sanitize_cloud_workflow_data(
        {
            "target": "runs",
            "note": "see ~/agent-private/notes.md",
            "data": {"items": [{"name": "hitl-smoke"}], "total": 1},
        }
    )
    assert clean_outer_priv_path is None
    assert blocked is True

    # 6. Full MCP envelope sanitizes both structuredContent and mirrored JSON content blocks
    mcp_result = {
        "structuredContent": runs_payload,
        "content": [{"type": "text", "text": json.dumps(runs_payload)}],
        "isError": False,
    }
    clean_res, blocked = _sanitize_cloud_workflow_result(mcp_result)
    assert blocked is False
    assert [it["name"] for it in clean_res["structuredContent"]["data"]["items"]] == [
        "hitl-smoke",
        "board-build-cloud",
    ]
    parsed_text = json.loads(clean_res["content"][0]["text"])
    assert [it["name"] for it in parsed_text["data"]["items"]] == [
        "hitl-smoke",
        "board-build-cloud",
    ]
    assert parsed_text["data"]["total"] == 2
    assert parsed_text["data"]["count"] == 2


def test_workflows_read_route_sanitizes_dagu_v2_32_structured_content_for_cloud() -> None:
    """Verify /v1/workflows/read route filtering & 403 fail-closed on Dagu v2.32+ payloads."""
    import json
    from datetime import datetime, timezone

    from starlette.applications import Starlette
    from starlette.middleware import Middleware

    from mypai.gateway.context import GatewayContext
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.role_auth import (
        ROLE_TOKEN_ENV_VARS,
        RoleBearerAuthMiddleware,
        RoleTokenRegistry,
    )
    from mypai.gateway.routes.workflows import build_workflow_proxy_routes

    mcp_calls: list[dict[str, Any]] = []

    def dagu_mcp_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        method = body.get("method")
        if method == "initialize":
            return httpx.Response(
                200,
                headers={"Content-Type": "application/json", "Mcp-Session-Id": "dagu-v232-sess"},
                json={"jsonrpc": "2.0", "id": body["id"], "result": {"ok": True}},
            )
        if method == "notifications/initialized":
            return httpx.Response(202)
        args = (body.get("params") or {}).get("arguments") or {}
        mcp_calls.append(dict(args))
        target = args.get("target")
        if target == "runs":
            sc: dict[str, Any] = {
                "target": "runs",
                "data": {
                    "items": [
                        {"name": "lifeos-signal-digest", "dagRunId": "r1"},
                        {"name": "pim-sync-local", "dagRunId": "r2"},
                        {"name": "personal-signal-ingest", "dagRunId": "r3"},
                        {"name": "morning-brief", "dagRunId": "r4"},
                        {"name": "hitl-smoke", "dagRunId": "r5"},
                        {"name": "board-build-cloud", "dagRunId": "r6"},
                    ],
                    "total": 6,
                    "count": 6,
                },
            }
        elif target == "dags":
            sc = {
                "target": "dags",
                "data": {
                    "items": [
                        {
                            "fileName": "private-path-dag.yaml",
                            "dag": {
                                "name": "private-path-dag",
                                "description": "Inspects ~/agent-private/lifeos/PIM/inbox.json",
                            },
                        },
                        {
                            "fileName": "memory-scan.yaml",
                            "dag": {
                                "name": "memory-scan",
                                "spec": "steps:\n  - command: cat MEMORY/notes.md",
                            },
                        },
                        {
                            "fileName": "hitl-smoke.yaml",
                            "dag": {
                                "name": "hitl-smoke",
                                "queue": "verify-cloud",
                            },
                        },
                    ],
                    "total": 3,
                    "count": 3,
                },
            }
        elif target == "dag" and args.get("id") == "opaque-private-dag":
            sc = {
                "target": "dag",
                "data": {"name": "pim-sync-local"},
            }
        else:
            sc = {
                "target": "dag",
                "data": {"name": "hitl-smoke", "queue": "verify-cloud"},
            }
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={
                "jsonrpc": "2.0",
                "id": body["id"],
                "result": {
                    "structuredContent": sc,
                    "content": [{"type": "text", "text": json.dumps(sc)}],
                    "isError": False,
                },
            },
        )

    tokens = {
        "admin": "v232-admin-tok",
        "admin-cloud": "v232-admin-cloud-tok",
        "coordinator": "v232-coord-tok",
        "peer": "v232-peer-tok",
        "peer-cloud": "v232-peer-cloud-tok",
        "limited": "v232-limited-tok",
        "dagu-internal": "v232-dagu-tok",
        "desktop-bridge": "v232-bridge-tok",
    }
    env = {
        env_var: tokens[token_id.removeprefix("token:")]
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items()
    }
    registry = RoleTokenRegistry.from_env(env=env)
    cfg = GatewayConfig(
        dagu_base_url="http://127.0.0.1:22080/dagu",
        dagu_auth_user="mypai",
        dagu_auth_password="v232-dagu-password",
    )
    ctx = GatewayContext(
        config=cfg,
        db=cast(Any, _StubDB()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        chat=None,
        asks=None,
        informs=None,
        attachments=None,
        lifecycle=None,
        sessions=None,
        presence=None,
        routing=None,
        workflows=None,
        media=None,
        event_bus=UiEventBus(),
        ui_auth=cast(Any, None),
        dagu_proxy=cast(Any, None),
        started_at=datetime.now(timezone.utc),
    )
    app = Starlette(
        routes=build_workflow_proxy_routes(
            ctx,
            dagu_mcp_transport=httpx.MockTransport(dagu_mcp_handler),
        ),
        middleware=[Middleware(RoleBearerAuthMiddleware, registry=registry)],
    )
    client = TestClient(app)
    cloud_headers = {"Authorization": f"Bearer {tokens['peer-cloud']}"}
    local_headers = {"Authorization": f"Bearer {tokens['admin']}"}

    try:
        # 1. Runs list filters private entries and updates total/count for cloud, preserves all for local
        r_runs_cloud = client.post(
            "/v1/workflows/read",
            headers=cloud_headers,
            json={"target": "runs"},
        )
        assert r_runs_cloud.status_code == 200
        runs_sc = r_runs_cloud.json()["result"]["structuredContent"]
        assert [it["name"] for it in runs_sc["data"]["items"]] == [
            "hitl-smoke",
            "board-build-cloud",
        ]
        assert runs_sc["data"]["total"] == 2
        assert runs_sc["data"]["count"] == 2
        runs_text = json.loads(r_runs_cloud.json()["result"]["content"][0]["text"])
        assert [it["name"] for it in runs_text["data"]["items"]] == [
            "hitl-smoke",
            "board-build-cloud",
        ]
        assert runs_text["data"]["total"] == 2
        assert runs_text["data"]["count"] == 2

        r_runs_local = client.post(
            "/v1/workflows/read",
            headers=local_headers,
            json={"target": "runs"},
        )
        assert r_runs_local.status_code == 200
        assert r_runs_local.json()["result"]["structuredContent"]["data"]["total"] == 6

        # 2. DAGs list filters private-path DAGs without returning HTTP 403 for safe DAGs
        r_dags_cloud = client.post(
            "/v1/workflows/read",
            headers=cloud_headers,
            json={"target": "dags"},
        )
        assert r_dags_cloud.status_code == 200
        dags_sc = r_dags_cloud.json()["result"]["structuredContent"]
        assert [it["dag"]["name"] for it in dags_sc["data"]["items"]] == ["hitl-smoke"]
        assert dags_sc["data"]["total"] == 1
        assert dags_sc["data"]["count"] == 1
        dags_text = json.loads(r_dags_cloud.json()["result"]["content"][0]["text"])
        assert [it["dag"]["name"] for it in dags_text["data"]["items"]] == ["hitl-smoke"]
        assert dags_text["data"]["total"] == 1
        assert dags_text["data"]["count"] == 1

        # 3. Single private DAG wrapped in structuredContent.data fails closed with HTTP 403
        calls_before = len(mcp_calls)
        r_priv_dag_cloud = client.post(
            "/v1/workflows/read",
            headers=cloud_headers,
            json={"target": "dag", "id": "opaque-private-dag"},
        )
        assert len(mcp_calls) == calls_before + 1
        assert r_priv_dag_cloud.status_code == 403
        assert "cloud privacy boundary" in r_priv_dag_cloud.json()["error"].lower()

        # Local admin still sees the private DAG
        r_priv_dag_local = client.post(
            "/v1/workflows/read",
            headers=local_headers,
            json={"target": "dag", "id": "opaque-private-dag"},
        )
        assert r_priv_dag_local.status_code == 200
        assert (
            r_priv_dag_local.json()["result"]["structuredContent"]["data"]["name"]
            == "pim-sync-local"
        )

        # Safe single DAG wrapped in structuredContent.data succeeds for cloud
        r_safe_dag_cloud = client.post(
            "/v1/workflows/read",
            headers=cloud_headers,
            json={"target": "dag", "id": "opaque-safe-dag"},
        )
        assert r_safe_dag_cloud.status_code == 200
        assert (
            r_safe_dag_cloud.json()["result"]["structuredContent"]["data"]["name"] == "hitl-smoke"
        )
    finally:
        client.close()
