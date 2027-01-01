"""Hermetic regression tests for Zed FIM routing through local-router."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.requests import ClientDisconnect

from mypai.inference import router as router_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_ROUTER_YML = REPO_ROOT / "config" / "inference" / "router.yml"
ZED_FIM_PATH = REPO_ROOT / "config" / "zed" / "settings.example.json"

QWEN_FIM_STOPS = ["<|endoftext|>", "<|fim_pad|>", "<|file_sep|>"]


def _noop_discover():
    async def _inner() -> None:
        return None

    return _inner


def _reset_router_state(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    monkeypatch.setattr(router_mod, "discover_services_background", _noop_discover())
    monkeypatch.setattr(router_mod, "available_services", set())
    monkeypatch.setattr(router_mod, "model_to_service", {})
    if router_mod._db_conn is not None:
        try:
            router_mod._db_conn.close()
        except Exception:
            pass
        router_mod._db_conn = None
    router_mod._fim_concurrency_gate.reset()


def test_zed_settings_fim_matches_openai_compatible_contract() -> None:
    cfg = json.loads(ZED_FIM_PATH.read_text(encoding="utf-8"))
    ep = cfg["edit_predictions"]
    assert ep["mode"] == "manual"
    assert ep["provider"] == "open_ai_compatible_api"
    oai = ep["open_ai_compatible_api"]
    assert oai["api_url"] == "http://127.0.0.1:21080/v1/completions"
    assert oai["model"] == "fim"
    assert oai["prompt_format"] == "qwen"
    assert oai["max_output_tokens"] == 128


def test_router_zed_fim_non_stream_and_sse_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_router_state(monkeypatch, tmp_path)
    monkeypatch.setenv("LROUT_FIM_ENABLED", "1")
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)

    seen_requests: list[dict[str, Any]] = []

    def backend_handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content.decode("utf-8"))
        seen_requests.append(
            {
                "url": str(request.url),
                "auth": request.headers.get("authorization"),
                "ua": request.headers.get("user-agent"),
                "payload": payload,
            }
        )
        if payload.get("stream"):
            sse_body = (
                'data: {"id":"cmpl-1","object":"text_completion","model":"qwen2.5-coder-fim",'
                '"choices":[{"text":"a + ","index":0,"finish_reason":null}]}\n\n'
                'data: {"id":"cmpl-1","object":"text_completion","model":"qwen2.5-coder-fim",'
                '"choices":[{"text":"b","index":0,"finish_reason":"stop"}]}\n\n'
                "data: [DONE]\n\n"
            ).encode("utf-8")
            return httpx.Response(
                200,
                content=sse_body,
                headers={"Content-Type": "text/event-stream"},
            )
        return httpx.Response(
            200,
            json={
                "id": "cmpl-1",
                "object": "text_completion",
                "model": "qwen2.5-coder-fim",
                "choices": [{"text": "a + b", "index": 0, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
            },
        )

    zed_payload = {
        "model": "fim",
        "prompt": "<|fim_prefix|>def add(a: int, b: int) -> int:\n    return <|fim_suffix|>\n<|fim_middle|>",
        "max_tokens": 128,
        "temperature": 0.0,
        "stop": QWEN_FIM_STOPS,
        "stream": False,
    }
    zed_headers = {
        "Authorization": "Bearer local-router",
        "User-Agent": "Zed/0.232.0 (linux; x86_64)",
        "Content-Type": "application/json",
    }

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(backend_handler)),
        )
        router_mod.available_services.add("fim")

        # 1. Non-streaming Zed FIM request dispatches physical_model and emits X-MyPAI-Resolved-Model
        r_sync = client.post("/v1/completions", json=zed_payload, headers=zed_headers)
        assert r_sync.status_code == 200
        assert r_sync.headers["X-MyPAI-Resolved-Model"] == "qwen2.5-coder-fim"
        body = r_sync.json()
        assert body["model"] == "qwen2.5-coder-fim"
        assert body["choices"][0]["text"] == "a + b"
        assert seen_requests[-1]["url"] == "http://127.0.0.1:20083/v1/completions"
        assert seen_requests[-1]["auth"] == "Bearer local-router"
        expected_dispatch = dict(zed_payload, model="qwen2.5-coder-fim")
        assert seen_requests[-1]["payload"] == expected_dispatch

        # 2. Streaming SSE Zed FIM request (including usage fallback without final usage block)
        stream_payload = dict(zed_payload, stream=True)
        r_sse = client.post("/v1/completions", json=stream_payload, headers=zed_headers)
        assert r_sse.status_code == 200
        assert r_sse.headers["X-MyPAI-Resolved-Model"] == "qwen2.5-coder-fim"
        assert r_sse.headers["content-type"].startswith("text/event-stream")
        assert '"text":"a + "' in r_sse.text
        assert "data: [DONE]" in r_sse.text
        assert seen_requests[-1]["url"] == "http://127.0.0.1:20083/v1/completions"

        # 3. Payload with optional suffix field passes through cleanly
        suffix_payload = {
            "model": "fim",
            "prompt": "def add(a: int, b: int) -> int:\n    return ",
            "suffix": "\n",
            "max_tokens": 64,
            "stop": QWEN_FIM_STOPS,
            "stream": False,
        }
        r_suffix = client.post("/v1/completions", json=suffix_payload, headers=zed_headers)
        assert r_suffix.status_code == 200
        assert seen_requests[-1]["payload"]["suffix"] == "\n"
        assert seen_requests[-1]["payload"]["model"] == "qwen2.5-coder-fim"


@pytest.mark.parametrize(
    "stale_alias",
    ["qwen2.5-coder-fim", "qwen2.5-coder-1.5b"],
)
def test_router_fim_rejects_stale_aliases(
    stale_alias: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_router_state(monkeypatch, tmp_path)
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)

    with TestClient(router_mod.app) as client:
        router_mod.available_services.add("fim")
        resp = client.post(
            "/v1/completions",
            json={"model": stale_alias, "prompt": "<|fim_prefix|>x = <|fim_middle|>"},
            headers={"User-Agent": "Zed/0.232.0"},
        )
        assert resp.status_code == 400
        assert resp.json()["error"]["code"] == "model_not_found"


def test_router_fim_disabled_returns_503_and_mock_mode_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_router_state(monkeypatch, tmp_path)
    monkeypatch.setenv("LROUT_FIM_ENABLED", "0")
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)

    with TestClient(router_mod.app) as client:
        r_disabled = client.post(
            "/v1/completions",
            json={"model": "fim", "prompt": "x = "},
        )
        assert r_disabled.status_code == 503
        assert "fim" in r_disabled.json()["error"]["message"]

    monkeypatch.setenv("LROUT_FIM_ENABLED", "1")
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)
    with TestClient(router_mod.app) as client:
        r_mock = client.post(
            "/v1/completions",
            json={"model": "fim", "prompt": "def f(): return ", "stream": False},
            headers={"User-Agent": "Zed/0.232.0"},
        )
        assert r_mock.status_code == 200
        assert r_mock.headers["X-MyPAI-Resolved-Model"] == "qwen2.5-coder-fim"
        assert r_mock.json()["choices"][0]["text"] == "a + b"

        r_mock_sse = client.post(
            "/v1/completions",
            json={"model": "fim", "prompt": "def f(): return ", "stream": True},
        )
        assert r_mock_sse.status_code == 200
        assert r_mock_sse.headers["X-MyPAI-Resolved-Model"] == "qwen2.5-coder-fim"
        assert r_mock_sse.headers["content-type"].startswith("text/event-stream")
        assert "data: [DONE]" in r_mock_sse.text

        r_infill = client.post(
            "/infill",
            json={
                "model": "fim",
                "input_prefix": "def f(): return ",
                "input_suffix": "\n",
            },
        )
        assert r_infill.status_code == 200
        assert r_infill.headers["X-MyPAI-Resolved-Model"] == "qwen2.5-coder-fim"
        assert r_infill.json()["content"] == "a + b"


def test_router_proxy_read_timeout_returns_504_not_500(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live Bug #2: httpx.ReadTimeout / TimeoutException returns HTTP 504 (gateway_timeout), not 500."""
    _reset_router_state(monkeypatch, tmp_path)
    monkeypatch.setenv("LROUT_FIM_ENABLED", "1")
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)

    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("backend timed out", request=request)

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler)),
        )
        router_mod.available_services.add("fim")

        resp = client.post(
            "/v1/completions",
            json={"model": "fim", "prompt": "<|fim_prefix|>x = <|fim_middle|>"},
            headers={"User-Agent": "Zed/0.232.0"},
        )
        assert resp.status_code == 504
        body = resp.json()
        assert body["error"]["type"] == "gateway_timeout"
        assert body["error"]["code"] == 504

        audit = client.get("/v1/usage/audit?service=fim").json()
        assert audit["errors_by_status"].get("504") == 1
        assert "500" not in audit["errors_by_status"]


@pytest.mark.asyncio
async def test_router_fim_fast_shed_when_saturated_and_client_disconnect_releases_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Live Bug #2: saturated FIM queue fast-sheds with 429 and client disconnects return 499 freeing slots."""
    _reset_router_state(monkeypatch, tmp_path)
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setenv("LROUT_FIM_MAX_CONCURRENCY", "1")
    monkeypatch.setenv("LROUT_FIM_QUEUE_WAIT_SECONDS", "0.05")
    router_mod.available_services.add("fim")

    first_started = asyncio.Event()
    release_first = asyncio.Event()

    class _BlockingTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            first_started.set()
            await release_first.wait()
            return httpx.Response(
                200,
                json={
                    "id": "cmpl-ok",
                    "object": "text_completion",
                    "model": "qwen2.5-coder-fim",
                    "choices": [{"text": "ok", "index": 0, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
                },
            )

    monkeypatch.setattr(router_mod, "client", httpx.AsyncClient(transport=_BlockingTransport()))

    class _FakeUrl:
        path = "/v1/completions"

    class _FakeRequest:
        def __init__(self, *, disconnected: bool = False, body_raises: bool = False) -> None:
            self.method = "POST"
            self.headers = {"content-type": "application/json", "user-agent": "Zed/0.232.0"}
            self.query_params: dict[str, str] = {}
            self.url = _FakeUrl()
            self._disconnected = disconnected
            self._disconnect_event = asyncio.Event()
            if disconnected:
                self._disconnect_event.set()
            self._body_raises = body_raises

        def trigger_disconnect(self) -> None:
            self._disconnected = True
            self._disconnect_event.set()

        async def body(self) -> bytes:
            if self._body_raises:
                raise ClientDisconnect()
            return b'{"model":"fim","prompt":"x="}'

        async def is_disconnected(self) -> bool:
            return self._disconnected

        async def receive(self) -> dict[str, Any]:
            await self._disconnect_event.wait()
            return {"type": "http.disconnect"}

    # 1. Start first FIM call holding the single slot while waiting on upstream
    req1 = _FakeRequest(disconnected=False)
    task1 = asyncio.create_task(
        router_mod.proxy_request(
            "http://127.0.0.1:20083/v1/completions",
            cast(Any, req1),
            content=b'{"model":"fim","prompt":"x="}',
            service="fim",
            model="qwen2.5-coder-fim",
            agent="zed",
            resolved_model="qwen2.5-coder-fim",
        )
    )
    await asyncio.wait_for(first_started.wait(), timeout=1.0)

    # 2. Second concurrent FIM call immediately fast-sheds with HTTP 429 instead of queuing 30s
    req2 = _FakeRequest(disconnected=False)
    resp2 = await router_mod.proxy_request(
        "http://127.0.0.1:20083/v1/completions",
        cast(Any, req2),
        content=b'{"model":"fim","prompt":"y="}',
        service="fim",
        model="qwen2.5-coder-fim",
        agent="zed",
        resolved_model="qwen2.5-coder-fim",
    )
    assert resp2.status_code == 429
    assert resp2.headers.get("retry-after") == "1"
    assert json.loads(bytes(resp2.body))["error"]["type"] == "fim_queue_saturated"

    # 3. Disconnect client #1 -> aborts upstream with HTTP 499 and immediately releases the FIM slot
    req1.trigger_disconnect()
    resp1 = await asyncio.wait_for(task1, timeout=1.0)
    assert resp1.status_code == 499
    assert json.loads(bytes(resp1.body))["error"]["type"] == "client_closed_request"

    # 4. Because slot was released immediately on disconnect, request #3 succeeds right away
    release_first.set()
    req3 = _FakeRequest(disconnected=False)
    resp3 = await router_mod.proxy_request(
        "http://127.0.0.1:20083/v1/completions",
        cast(Any, req3),
        content=b'{"model":"fim","prompt":"z="}',
        service="fim",
        model="qwen2.5-coder-fim",
        agent="zed",
        resolved_model="qwen2.5-coder-fim",
    )
    assert resp3.status_code == 200
    # Consume stream so finally releases slot cleanly
    if isinstance(resp3, StreamingResponse):
        async for _chunk in resp3.body_iterator:
            pass

    # 5. ClientDisconnect during request.body() also cleanly returns 499
    req_drop = _FakeRequest(body_raises=True)
    resp_drop = await router_mod.proxy_request(
        "http://127.0.0.1:20083/v1/completions",
        cast(Any, req_drop),
        content=None,
        service="fim",
        model="qwen2.5-coder-fim",
        agent="zed",
    )
    assert resp_drop.status_code == 499
    assert json.loads(bytes(resp_drop.body))["error"]["type"] == "client_closed_request"
