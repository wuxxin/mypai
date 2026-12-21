"""Hermetic regression tests for Zed FIM routing through local-router (:21080 -> :20083)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mypai.inference import router as router_mod

REPO_ROOT = Path(__file__).resolve().parents[1]
CANONICAL_ROUTER_YML = REPO_ROOT / "config" / "inference" / "router.yml"
ZED_FIM_PATH = REPO_ROOT / "config" / "zed" / "settings.fim.json"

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


def test_zed_settings_fim_matches_openai_compatible_contract() -> None:
    cfg = json.loads(ZED_FIM_PATH.read_text(encoding="utf-8"))
    ep = cfg["edit_predictions"]
    assert ep["provider"] == "open_ai_compatible_api"
    oai = ep["open_ai_compatible_api"]
    assert oai["api_url"] == "http://127.0.0.1:21080/v1/completions"
    assert oai["model"] == "qwen2.5-coder-fim"
    assert oai["prompt_format"] == "qwen"
    assert oai["max_output_tokens"] == 128


def test_router_zed_fim_non_stream_and_sse_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_router_state(monkeypatch, tmp_path)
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
        "model": "qwen2.5-coder-fim",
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

        # 1. Non-streaming Zed FIM request -> mocked :20083/v1/completions
        r_sync = client.post("/v1/completions", json=zed_payload, headers=zed_headers)
        assert r_sync.status_code == 200
        body = r_sync.json()
        assert body["model"] == "qwen2.5-coder-fim"
        assert body["choices"][0]["text"] == "a + b"
        assert seen_requests[-1]["url"] == "http://127.0.0.1:20083/v1/completions"
        assert seen_requests[-1]["auth"] == "Bearer local-router"
        assert seen_requests[-1]["payload"] == zed_payload

        # 2. Streaming SSE Zed FIM request (including usage fallback without final usage block)
        stream_payload = dict(zed_payload, stream=True)
        r_sse = client.post("/v1/completions", json=stream_payload, headers=zed_headers)
        assert r_sse.status_code == 200
        assert r_sse.headers["content-type"].startswith("text/event-stream")
        assert '"text":"a + "' in r_sse.text
        assert "data: [DONE]" in r_sse.text
        assert seen_requests[-1]["url"] == "http://127.0.0.1:20083/v1/completions"

        # 3. Payload with optional suffix field passes through cleanly
        suffix_payload = {
            "model": "qwen2.5-coder-fim",
            "prompt": "def add(a: int, b: int) -> int:\n    return ",
            "suffix": "\n",
            "max_tokens": 64,
            "stop": QWEN_FIM_STOPS,
            "stream": False,
        }
        r_suffix = client.post("/v1/completions", json=suffix_payload, headers=zed_headers)
        assert r_suffix.status_code == 200
        assert seen_requests[-1]["payload"]["suffix"] == "\n"


@pytest.mark.parametrize(
    "model_alias",
    ["qwen2.5-coder-fim", "fim", "autocomplete", "qwen2.5-coder-1.5b"],
)
def test_router_fim_aliases_route_exclusively_to_igpu_backend(
    model_alias: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_router_state(monkeypatch, tmp_path)
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)

    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "id": "cmpl-alias",
                "object": "text_completion",
                "model": model_alias,
                "choices": [{"text": "ok", "index": 0, "finish_reason": "stop"}],
            },
        )

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        router_mod.available_services.add("fim")
        resp = client.post(
            "/v1/completions",
            json={"model": model_alias, "prompt": "<|fim_prefix|>x = <|fim_middle|>"},
            headers={"User-Agent": "Zed/0.232.0"},
        )
        assert resp.status_code == 200
        assert seen_urls == ["http://127.0.0.1:20083/v1/completions"]


def test_router_fim_disabled_returns_503_and_mock_mode_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _reset_router_state(monkeypatch, tmp_path)
    monkeypatch.setenv("LROUT_FIM_ENABLED", "0")
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)

    with TestClient(router_mod.app) as client:
        r_disabled = client.post(
            "/v1/completions",
            json={"model": "qwen2.5-coder-fim", "prompt": "x = "},
        )
        assert r_disabled.status_code == 503
        assert "fim" in r_disabled.json()["error"]["message"]

    monkeypatch.setenv("LROUT_FIM_ENABLED", "1")
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)
    with TestClient(router_mod.app) as client:
        r_mock = client.post(
            "/v1/completions",
            json={"model": "qwen2.5-coder-fim", "prompt": "def f(): return ", "stream": False},
            headers={"User-Agent": "Zed/0.232.0"},
        )
        assert r_mock.status_code == 200
        assert r_mock.json()["choices"][0]["text"] == "a + b"

        r_mock_sse = client.post(
            "/v1/completions",
            json={"model": "qwen2.5-coder-fim", "prompt": "def f(): return ", "stream": True},
        )
        assert r_mock_sse.status_code == 200
        assert r_mock_sse.headers["content-type"].startswith("text/event-stream")
        assert "data: [DONE]" in r_mock_sse.text

        r_infill = client.post(
            "/infill",
            json={
                "model": "qwen2.5-coder-fim",
                "input_prefix": "def f(): return ",
                "input_suffix": "\n",
            },
        )
        assert r_infill.status_code == 200
        assert r_infill.json()["content"] == "a + b"
