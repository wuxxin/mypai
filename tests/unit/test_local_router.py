"""Unit tests for declarative local-router config, /v1/events SSE, and non-polling router_ui.html."""

from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from mypai.inference import router as router_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_ROUTER_YML = REPO_ROOT / "config" / "inference" / "router.yml"


@pytest.fixture(autouse=True)
def _isolate_router_sqlite_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    """Keep router unit tests isolated from ~/.local/state/local-router/local-router-usage.db."""
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    if router_mod._db_conn is not None:
        try:
            router_mod._db_conn.close()
        except Exception:
            pass
        router_mod._db_conn = None
    monkeypatch.setattr(router_mod, "_db_dirty", False)
    monkeypatch.setattr(router_mod, "usage_data_memory", {})
    yield
    if router_mod._db_conn is not None:
        try:
            router_mod._db_conn.close()
        except Exception:
            pass
        router_mod._db_conn = None


def test_canonical_router_yml_loads_all_backends(monkeypatch: pytest.MonkeyPatch) -> None:
    assert CANONICAL_ROUTER_YML.is_file()
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    for key in list(os.environ):
        if key.startswith(("LROUT_", "LCHAT_", "LMBD_", "LRR_", "LSTT_", "LTTS_", "LIMG_")):
            monkeypatch.delenv(key, raising=False)

    cfg = router_mod.load_router_config()
    assert cfg["listen"] == {"host": "127.0.0.1", "port": 21080}

    resolved = router_mod.resolve_config()
    assert resolved["chat"] == "http://127.0.0.1:20080"
    assert resolved["tiny"] == "http://127.0.0.1:20081"
    assert resolved["embedding"] == "http://127.0.0.1:20082"
    assert resolved["fim"] == "http://127.0.0.1:20083"
    assert resolved["rerank"] == "http://127.0.0.1:20086"
    assert resolved["stt"] == "http://127.0.0.1:20090"
    assert resolved["tts"] == "http://127.0.0.1:20095"
    assert resolved["image"] == "http://127.0.0.1:20100"
    assert resolved["rerank_api_path"] == "/v1/rerank"
    assert resolved["stt_api_path"] == "/v1/audio/transcriptions"

    enabled = router_mod.get_enabled_services()
    assert enabled == {
        "chat": True,
        "tiny": True,
        "embedding": True,
        "fim": False,
        "rerank": False,
        "stt": True,
        "tts": True,
        "image": False,
    }
    assert router_mod.resolve_service_alias("chat") == "chat"
    assert router_mod.resolve_service_alias("tiny") == "tiny"
    assert router_mod.resolve_service_alias("embedding") == "embedding"
    assert router_mod.resolve_service_alias("fim") == "fim"
    assert router_mod.resolve_service_alias("stt") == "stt"
    assert router_mod.resolve_service_alias("tts") == "tts"
    assert router_mod.resolve_service_alias("image") == "image"
    assert router_mod.resolve_service_alias("rerank") == "rerank"
    assert router_mod.resolve_service_physical_model("chat") == "qwen3.8-flash-next"
    assert router_mod.resolve_service_physical_model("tiny") == "nanbeige4.3-3b"
    assert router_mod.resolve_service_physical_model("embedding") == "qwen3-embedding"
    assert router_mod.resolve_service_physical_model("fim") == "qwen2.5-coder-fim"
    assert router_mod.resolve_service_physical_model("stt") == "parakeet-tdt-0.6b-v3"
    assert router_mod.resolve_service_physical_model("tts") == "kokoro"
    assert router_mod.resolve_service_physical_model("image") == "z-image-turbo"
    assert router_mod.resolve_service_physical_model("rerank") == "qwen3-reranker"
    assert router_mod.resolve_service_timeout("image") == 900.0
    assert router_mod.resolve_service_timeout("chat") == 600.0
    assert router_mod.resolve_service_timeout("tiny") == 120.0
    assert router_mod.resolve_default_model() == "chat"

    voice_cfg = router_mod.resolve_voice_config()
    assert voice_cfg["default_language"] == "en"
    assert voice_cfg["auto_detect"] is True
    assert voice_cfg["dictation_cleanup"]["model"] == "tiny"
    assert set(voice_cfg["supported_formats"]) >= {"wav", "mp3", "opus"}


def test_router_yml_custom_file_and_env_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    custom = tmp_path / "router.yml"
    custom.write_text(
        """
listen:
  host: 127.0.0.1
  port: 21080
defaults:
  model: custom-chat
  connect_timeout_seconds: 3.5
backends:
  chat:
    host: 127.0.0.1
    port: 20180
    enabled: true
    timeout_seconds: 450.0
    alias: custom-chat
    aliases:
      - custom-alias
  tiny:
    host: 127.0.0.1
    port: 20081
    enabled: true
    timeout_seconds: 60.0
    alias: nanbeige4.3-3b
    aliases: []
  image:
    host: 127.0.0.1
    port: 20100
    enabled: false
    timeout_seconds: 900.0
    alias: z-image-turbo
""",
        encoding="utf-8",
    )
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(custom))
    for key in list(os.environ):
        if key.startswith(("LROUT_", "LCHAT_", "LMBD_", "LRR_", "LSTT_", "LTTS_", "LIMG_")):
            monkeypatch.delenv(key, raising=False)

    resolved = router_mod.resolve_config()
    assert resolved["chat"] == "http://127.0.0.1:20180"
    assert resolved["tiny"] == "http://127.0.0.1:20081"
    assert router_mod.get_enabled_services()["tiny"] is True
    assert router_mod.get_enabled_services()["image"] is False
    assert router_mod.resolve_service_timeout("chat") == 450.0
    assert router_mod.resolve_connect_timeout() == 3.5
    assert router_mod.resolve_service_alias("tiny") == "nanbeige4.3-3b"

    # Explicit env overrides take precedence over YAML
    monkeypatch.setenv("LROUT_CHAT_PORT", "29999")
    monkeypatch.setenv("LROUT_IMAGE_ENABLED", "1")
    assert router_mod.resolve_config()["chat"] == "http://127.0.0.1:29999"
    assert router_mod.get_enabled_services()["image"] is True


def test_router_ui_and_non_polling_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)

    with TestClient(router_mod.app) as client:
        r_root = client.get("/", follow_redirects=False)
        assert r_root.status_code == 302
        assert r_root.headers["location"] == "/ui"

        r_ui = client.get("/ui")
        assert r_ui.status_code == 200
        html = r_ui.text
        assert "Local Inference Router" in html
        assert client.get("/routing/ui").status_code == 200

        # Default refreshInterval must be Off (Manual), with 10s and 30s opt-in choices
        assert '<option value="0" selected>Off (Manual)</option>' in html
        assert '<option value="5000" selected>' not in html
        assert '<option value="10000">10s</option>' in html
        assert '<option value="30000">30s</option>' in html

        # Subscribes to /v1/events via EventSource and updates charts in-place via update('none')
        assert "EventSource(`${origin}/v1/events`)" in html
        assert "addEventListener('request_done'" in html
        assert "addEventListener('health_change'" in html
        assert "visibilitychange" in html
        assert "chartInstance.update('none')" in html
        # Destroy only happens on metric switch, not unconditionally every render
        assert re.search(
            r"if\s*\(\s*chartInstance\s*&&\s*chartInstanceMetric\s*===\s*chartMetric\s*\)", html
        )
        # Phase 18: redundant #searchInput removed; hierarchical model -> |_ agent table present
        assert "searchInput" not in html
        assert "filterTable" not in html
        assert "models_hierarchy" in html
        assert "sortModelsHierarchy" in html
        assert "MODEL / |_ AGENT" in html
        assert "if (document.hidden || sseConnected)" in html


def test_router_health_exposes_backend_details_without_api_paths(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)

    with TestClient(router_mod.app) as client:
        resp = client.get("/health")
        assert resp.status_code == 200
        body = resp.json()
        assert "rerank_api_path" not in body["backends"]
        assert "stt_api_path" not in body["backends"]
        details = body["backend_details"]
        assert details["chat"]["port"] == 20080
        assert details["chat"]["enabled"] is True
        assert details["chat"]["alias"] == "chat"
        assert details["chat"]["physical_model"] == "qwen3.8-flash-next"
        assert details["tiny"]["port"] == 20081
        assert details["tiny"]["enabled"] is True
        assert details["tiny"]["status"] in ("online", "offline")
        assert details["tiny"]["alias"] == "tiny"
        assert details["tiny"]["physical_model"] == "nanbeige4.3-3b"
        assert details["rerank"]["enabled"] is False
        assert details["rerank"]["status"] == "disabled"
        assert details["image"]["enabled"] is False
        assert details["image"]["status"] == "disabled"


def test_router_models_inventory_and_stale_alias_rejection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)

    with TestClient(router_mod.app) as client:
        models_resp = client.get("/v1/models")
        assert models_resp.status_code == 200
        model_ids = {m["id"] for m in models_resp.json()["data"]}
        assert model_ids == {
            "chat",
            "chat-thinking",
            "tiny",
            "embedding",
            "fim",
            "rerank",
            "stt",
            "tts",
            "image",
        }

        for stale in (
            "qwen3.6-35B-A3B",
            "qwen3",
            "qwen3-thinking",
            "qwen3.6-moe",
            "qwen3.6",
            "qwen2.5-coder-fim",
            "qwen2.5-coder-1.5b",
            "nanbeige",
            "kokoro-tts",
        ):
            r = client.post(
                "/v1/chat/completions",
                json={"model": stale, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r.status_code == 400, (
                f"Expected 400 for stale alias {stale!r}, got {r.status_code}"
            )
            assert r.json()["error"]["code"] == "model_not_found"

        # /v1/status exposes X-MyPAI-Resolved-Model header and physical_model metadata
        r_status = client.get("/v1/status")
        assert r_status.status_code == 200
        assert r_status.headers["X-MyPAI-Resolved-Model"] == "qwen3.8-flash-next"
        assert r_status.json()["physical_model"] == "qwen3.8-flash-next"
        assert r_status.json()["alias"] == "chat"

        # Logical chat request returns X-MyPAI-Resolved-Model header
        r_chat = client.post(
            "/v1/chat/completions",
            json={"model": "chat", "messages": [{"role": "user", "content": "ping"}]},
        )
        assert r_chat.status_code == 200
        assert r_chat.headers["X-MyPAI-Resolved-Model"] == "qwen3.8-flash-next"


def test_defaults_module_uses_logical_model_aliases() -> None:
    from mypai import defaults

    assert defaults.DEFAULT_LOCAL_CHAT_MODEL == "llama.cpp/chat"
    assert defaults.DEFAULT_TINY_MODEL == "tiny"
    assert defaults.DEFAULT_STT_MODEL == "stt"
    assert defaults.DEFAULT_TTS_MODEL == "tts"
    assert defaults.DEFAULT_EMBED_MODEL == "embedding"
    assert defaults.DEFAULT_FIM_MODEL == "fim"
    assert defaults.DEFAULT_IMAGE_MODEL == "image"


@pytest.mark.asyncio
async def test_router_event_bus_coalescing_and_health_transitions() -> None:
    bus = router_mod.RouterEventBus(coalesce_interval_s=0.12, keepalive_interval_s=0.2)

    async with bus.subscribe() as queue:
        # Burst of 10 request_done completions inside < 20ms:
        # 1st emits immediately, remaining 9 coalesce into 1 trailing event after 120ms.
        for i in range(10):
            bus.publish_request_done(
                service="chat",
                model="qwen3.8-flash-next",
                agent="oh-my-pi",
                status_code=200,
                streaming=True,
                duration_ms=40 + i,
                input_tokens=100,
                cached_input_tokens=50,
                output_tokens=20,
                active_calls=0,
            )

        seq1, ev1, p1 = await asyncio.wait_for(queue.get(), timeout=0.5)
        assert ev1 == "request_done"
        assert p1["coalesced_count"] == 1
        assert p1["input_tokens"] == 100

        # No second event should have fired yet before the coalesce window elapses
        assert queue.empty()

        seq2, ev2, p2 = await asyncio.wait_for(queue.get(), timeout=0.5)
        assert seq2 > seq1
        assert ev2 == "request_done"
        assert p2["coalesced_count"] == 9
        assert p2["input_tokens"] == 900
        assert p2["output_tokens"] == 180
        assert queue.empty()

        # health_change emits immediately on up/down transitions
        bus.publish_health_change(
            service="chat",
            online=False,
            status={"expected": ["chat"], "online": [], "missing": ["chat"], "degraded": True},
        )
        _seq3, ev3, p3 = await asyncio.wait_for(queue.get(), timeout=0.5)
        assert ev3 == "health_change"
        assert p3["service"] == "chat"
        assert p3["online"] is False
        assert p3["degraded"] is True


@pytest.mark.asyncio
async def test_router_sse_events_localhost_only_no_payload_leakage_and_keepalive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bus = router_mod.RouterEventBus(coalesce_interval_s=0.5, keepalive_interval_s=0.08)
    monkeypatch.setattr(router_mod, "router_event_bus", bus)
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))

    # 1. Non-localhost client is rejected with 403
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=router_mod.app, client=("192.168.1.50", 54321)),
        base_url="http://127.0.0.1:21080",
    ) as remote_client:
        r_forbid = await remote_client.get("/v1/events")
        assert r_forbid.status_code == 403

    # 2. Localhost subscriber receives metadata-only request_done (zero prompt/response leakage),
    # health_change, and : keepalive comments.
    received_chunks: list[str] = []

    class _FakeClient:
        host = "127.0.0.1"

    class _FakeRequest:
        client = _FakeClient()

        async def is_disconnected(self) -> bool:
            return False

    resp = await router_mod.route_events(cast(Any, _FakeRequest()))
    assert resp.status_code == 200
    assert resp.media_type == "text/event-stream"

    async def _reader() -> None:
        async for chunk in resp.body_iterator:
            text = chunk.decode("utf-8") if isinstance(chunk, (bytes, bytearray)) else str(chunk)
            received_chunks.append(text)
            joined_now = "".join(received_chunks)
            if (
                ": keepalive" in joined_now
                and "event: request_done" in joined_now
                and "event: health_change" in joined_now
            ):
                break

    reader_task = asyncio.create_task(_reader())
    await asyncio.sleep(0.03)

    secret_prompt = "TOP_SECRET_USER_PROMPT_9911"
    secret_reply = "TOP_SECRET_ASSISTANT_REPLY_8822"
    req_body = json.dumps(
        {"model": "qwen3.8-flash-next", "messages": [{"role": "user", "content": secret_prompt}]}
    ).encode("utf-8")
    resp_body = json.dumps(
        {
            "choices": [{"message": {"role": "assistant", "content": secret_reply}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8},
        }
    ).encode("utf-8")
    await router_mod.process_response_usage(
        agent="oh-my-pi",
        service="chat",
        model="qwen3.8-flash-next",
        is_sse=False,
        response_body=resp_body,
        request_body=req_body,
        is_streaming=False,
        status_code=200,
        duration=0.125,
    )

    # Trigger a health transition down -> up
    router_mod.available_services.add("tts")
    router_mod._set_service_availability("tts", False)
    # Redundant same-state call should not emit duplicate
    before_seq = bus._seq
    router_mod._set_service_availability("tts", False)
    assert bus._seq == before_seq
    router_mod._set_service_availability("tts", True)

    await asyncio.wait_for(reader_task, timeout=2.0)

    joined = "".join(received_chunks)
    received_lines = joined.splitlines()
    assert ": keepalive" in joined
    assert "event: request_done" in joined
    assert "event: health_change" in joined
    # ZERO prompt/response text leakage in SSE payload!
    assert secret_prompt not in joined
    assert secret_reply not in joined

    # Verify JSON payloads are strictly metadata
    data_events: list[dict[str, Any]] = [
        json.loads(line[5:].strip()) for line in received_lines if line.startswith("data:")
    ]
    req_events = [ev for ev in data_events if ev.get("event") == "request_done"]
    assert len(req_events) == 1
    assert req_events[0]["service"] == "chat"
    assert req_events[0]["model"] == "qwen3.8-flash-next"
    assert req_events[0]["input_tokens"] == 12
    assert req_events[0]["output_tokens"] == 8
    assert set(req_events[0].keys()).issubset(
        {
            "seq",
            "event",
            "ts",
            "service",
            "model",
            "agent",
            "status_code",
            "streaming",
            "duration_ms",
            "input_tokens",
            "cached_input_tokens",
            "output_tokens",
            "active_calls",
            "coalesced_count",
        }
    )


def test_local_inference_yml_tiny_uses_jinja_deepseek_reasoning_flags() -> None:
    """Phase 12 T5: local-tiny uses --jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0."""
    import yaml

    manifest = yaml.safe_load((REPO_ROOT / "local-inference.yml").read_text(encoding="utf-8"))
    tiny_args = manifest["services"]["local-tiny"]["args"]
    assert "--no-jinja" not in tiny_args
    assert "--jinja" in tiny_args
    rf_idx = tiny_args.index("--reasoning-format")
    assert tiny_args[rf_idx + 1] == "deepseek"
    rea_idx = tiny_args.index("--reasoning")
    assert tiny_args[rea_idx + 1] == "auto"
    rb_idx = tiny_args.index("--reasoning-budget")
    assert tiny_args[rb_idx + 1] == "0"


def test_tiny_reasoning_budget_defaults_zero_and_supports_bounded_override(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default tiny calls stay strictly reasoning_budget=0; optional positive budget is capped."""
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))

    # 1. Default tiny call (omitted reasoning_budget) -> enable_thinking=False, reasoning_budget=0
    d_default: dict[str, Any] = {
        "model": "tiny",
        "messages": [{"role": "user", "content": "summarize"}],
    }
    router_mod._apply_chat_thinking_defaults(d_default, target_svc="tiny", model="tiny")
    assert d_default["model"] == "nanbeige4.3-3b"
    assert d_default["chat_template_kwargs"]["enable_thinking"] is False
    assert d_default["reasoning_budget"] == 0

    # 2. Explicit bounded reasoning_budget -> enable_thinking=True, reasoning_budget forwarded
    d_bounded: dict[str, Any] = {
        "model": "nanbeige4.3-3b",
        "reasoning_budget": 256,
        "messages": [{"role": "user", "content": "classify"}],
    }
    router_mod._apply_chat_thinking_defaults(d_bounded, target_svc="tiny", model="nanbeige4.3-3b")
    assert d_bounded["chat_template_kwargs"]["enable_thinking"] is True
    assert d_bounded["reasoning_budget"] == 256

    # 3. Excessive reasoning_budget is clamped cleanly to TINY_MAX_REASONING_BUDGET
    d_capped: dict[str, Any] = {
        "model": "nanbeige4.3-3b",
        "reasoning_budget": 999999,
        "messages": [{"role": "user", "content": "classify"}],
    }
    router_mod._apply_chat_thinking_defaults(d_capped, target_svc="tiny", model="nanbeige4.3-3b")
    assert d_capped["chat_template_kwargs"]["enable_thinking"] is True
    assert d_capped["reasoning_budget"] == router_mod.TINY_MAX_REASONING_BUDGET

    # 4. Negative or zero reasoning_budget stays strictly zero-thinking
    d_neg: dict[str, Any] = {
        "model": "nanbeige4.3-3b",
        "reasoning_budget": -1,
        "messages": [{"role": "user", "content": "classify"}],
    }
    router_mod._apply_chat_thinking_defaults(d_neg, target_svc="tiny", model="nanbeige4.3-3b")
    assert d_neg["chat_template_kwargs"]["enable_thinking"] is False
    assert d_neg["reasoning_budget"] == 0

    # 5. Explicit disable overrides reasoning_budget
    d_dis: dict[str, Any] = {
        "model": "nanbeige4.3-3b",
        "reasoning_effort": "none",
        "reasoning_budget": 256,
        "messages": [{"role": "user", "content": "classify"}],
    }
    router_mod._apply_chat_thinking_defaults(d_dis, target_svc="tiny", model="nanbeige4.3-3b")
    assert d_dis["chat_template_kwargs"]["enable_thinking"] is False
    assert d_dis["reasoning_budget"] == 0

    # 6. Chat requests keep enable_thinking=True, rewrite logical alias to physical_model,
    #    and do NOT inject tiny reasoning_budget.
    d_chat: dict[str, Any] = {
        "model": "chat",
        "messages": [{"role": "user", "content": "design"}],
    }
    router_mod._apply_chat_thinking_defaults(d_chat, target_svc="chat", model="chat")
    assert d_chat["model"] == "qwen3.8-flash-next"
    assert d_chat["chat_template_kwargs"]["enable_thinking"] is True
    assert "reasoning_budget" not in d_chat


def test_merge_discovered_models_keeps_inventory_strictly_canonical(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    router_mod._init_fallback_inventory()

    # Upstream backends advertise physical/retired model IDs during live discovery.
    router_mod._merge_discovered_models(
        "chat",
        [{"id": "qwen3.8-flash-next"}, {"id": "qwen3"}, {"id": "swift-1.5"}],
    )
    router_mod._merge_discovered_models("fim", [{"id": "qwen2.5-coder-fim"}])
    router_mod._merge_discovered_models("tts", [{"id": "kokoro"}, {"id": "kokoro-tts"}])

    model_ids = {m["id"] for m in router_mod.model_inventory_list}
    assert model_ids == {
        "chat",
        "chat-thinking",
        "tiny",
        "embedding",
        "fim",
        "rerank",
        "stt",
        "tts",
        "image",
    }
    assert "qwen3" not in router_mod.model_to_service
    assert "qwen2.5-coder-fim" not in router_mod.model_to_service
    assert "kokoro-tts" not in router_mod.model_to_service
    assert "chat" in router_mod.available_services
    assert "fim" in router_mod.available_services
    assert "tts" in router_mod.available_services


def test_usage_requests_and_audit_support_service_filters_and_higher_limit_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Live Bug #2: service/exclude_service filters & 1000-row cap keep FIM noise from hiding non-FIM errors."""
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(CANONICAL_ROUTER_YML))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", True)

    # Seed 220 noisy FIM errors (exceeding the old 200-row cap) plus 2 critical non-FIM errors
    for i in range(220):
        router_mod.add_usage_record(
            agent="zed",
            service="fim",
            model="qwen2.5-coder-fim",
            uncached_input=50,
            cached_input=0,
            cached_write=0,
            output=0,
            is_streaming=False,
            status_code=504,
            duration=30.0,
            call_id=f"CL-fim-{i:03d}",
            endpoint="/v1/completions",
            error="HTTP 504 (gateway_timeout)",
        )
    router_mod.add_usage_record(
        agent="oh-my-pi",
        service="chat",
        model="qwen3.8-flash-next",
        uncached_input=500,
        cached_input=100,
        cached_write=0,
        output=0,
        is_streaming=True,
        status_code=502,
        duration=1.0,
        call_id="CL-chat-err",
        endpoint="/v1/chat/completions",
        error="HTTP 502 (backend_unreachable)",
    )
    router_mod.add_usage_record(
        agent="mypai",
        service="tiny",
        model="nanbeige4.3-3b",
        uncached_input=100,
        cached_input=0,
        cached_write=0,
        output=0,
        is_streaming=False,
        status_code=500,
        duration=0.4,
        call_id="CL-tiny-err",
        endpoint="/v1/chat/completions",
        error="HTTP 500 (backend_error)",
    )

    with TestClient(router_mod.app) as client:
        # 1. Higher cap allows >200 rows (up to 1000)
        r_all_reqs = client.get("/v1/usage/requests", params={"limit": 500})
        assert r_all_reqs.status_code == 200
        assert len(r_all_reqs.json()["requests"]) == 222

        # 2. exclude_service=fim surfaces ONLY chat & tiny on both /requests and /audit
        r_non_fim_reqs = client.get(
            "/v1/usage/requests", params={"exclude_service": "fim", "limit": 50}
        )
        assert r_non_fim_reqs.status_code == 200
        assert {r["service"] for r in r_non_fim_reqs.json()["requests"]} == {"chat", "tiny"}

        r_only_chat = client.get("/v1/usage/requests", params={"service": "chat", "limit": 50})
        assert r_only_chat.status_code == 200
        assert [r["call_id"] for r in r_only_chat.json()["requests"]] == ["CL-chat-err"]

        r_audit_non_fim = client.get(
            "/v1/usage/audit", params={"exclude_service": "fim", "limit": 50}
        )
        assert r_audit_non_fim.status_code == 200
        audit_nf = r_audit_non_fim.json()
        assert audit_nf["total_calls"] == 2
        assert audit_nf["total_errors"] == 2
        assert audit_nf["errors_by_status"] == {"502": 1, "500": 1}
        assert {e["service"] for e in audit_nf["recent_errors"]} == {"chat", "tiny"}

        # 3. High limit on /v1/usage/audit returns all 222 errors without truncating at 200
        r_audit_all = client.get("/v1/usage/audit", params={"limit": 1000})
        assert r_audit_all.status_code == 200
        assert len(r_audit_all.json()["recent_errors"]) == 222

        # 4. service=chat,tiny filters audit cleanly
        r_audit_svc = client.get("/v1/usage/audit", params={"service": "chat,tiny", "limit": 50})
        assert r_audit_svc.status_code == 200
        assert r_audit_svc.json()["total_errors"] == 2
