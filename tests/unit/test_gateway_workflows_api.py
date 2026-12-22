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
        bearer_token="gateway-agent-token",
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
        bearer_token=bearer_token,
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
