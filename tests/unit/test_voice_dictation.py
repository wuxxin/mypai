"""Hermetic unit tests for unified dictation cleanup."""

from __future__ import annotations

import io
import json
import wave
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient

from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.media import MediaPipeline
from mypai.inference import router as router_mod
from mypai.inference.dictation import (
    build_cleanup_messages,
    normalize_dictation_language,
    normalize_dictation_style,
    parse_vocabulary,
    strip_thinking_tags,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


@pytest.fixture(autouse=True)
def _use_canonical_prompts_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(PROMPTS_ROOT))


def _make_wav_bytes(duration_s: float = 0.2, sample_rate: int = 16000) -> bytes:
    n_frames = max(1, int(round(duration_s * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x01\x00" * n_frames)
    return buf.getvalue()


def _write_router_cfg(tmp_path: Path, *, tiny_enabled: bool = True) -> Path:
    cfg = tmp_path / "router.yml"
    cfg.write_text(
        f"""
listen:
  host: 127.0.0.1
  port: 21080
defaults:
  model: chat
backends:
  chat:
    host: 127.0.0.1
    port: 20080
    enabled: true
    alias: chat
    physical_model: qwen3.8-flash-next
  tiny:
    host: 127.0.0.1
    port: 20081
    enabled: {"true" if tiny_enabled else "false"}
    alias: tiny
    physical_model: nanbeige4.3-3b
  stt:
    host: 127.0.0.1
    port: 20090
    enabled: true
    alias: stt
    physical_model: parakeet-tdt-0.6b-v3
    api_path: /v1/audio/transcriptions
  tts:
    host: 127.0.0.1
    port: 20095
    enabled: true
    alias: tts
    physical_model: kokoro
voice:
  default_language: en
  auto_detect: true
  de_voice: df_victoria
  en_voice: af_heart
  dictation_cleanup:
    enabled: true
    model: tiny
    timeout_seconds: 10.0
""",
        encoding="utf-8",
    )
    return cfg


def _noop_discover():
    async def _inner() -> None:
        return None

    return _inner


def test_dictation_helpers() -> None:
    assert normalize_dictation_language("DE-at") == "de"
    assert normalize_dictation_language("en_US") == "en"
    assert normalize_dictation_language("auto") == "auto"
    assert normalize_dictation_language(None) == "auto"
    with pytest.raises(ValueError):
        normalize_dictation_language("fr")

    assert normalize_dictation_style("clean") == "clean"
    assert normalize_dictation_style("verbatim") == "verbatim"
    assert normalize_dictation_style("notes") == "notes"
    with pytest.raises(ValueError):
        normalize_dictation_style("poem")

    assert parse_vocabulary("MyPAI, sherpa-onnx,  mypai , Kokoro ") == [
        "MyPAI",
        "sherpa-onnx",
        "Kokoro",
    ]
    assert (
        strip_thinking_tags("<think>internal reasoning</think>\nCleaned text.") == "Cleaned text."
    )

    msgs = build_cleanup_messages(
        "äh ich wollte sagen my pai läuft",
        language="de",
        style="notes",
        vocabulary=["MyPAI"],
    )
    assert msgs[0]["role"] == "system"
    assert "German (de)" in msgs[0]["content"]
    assert "bullet-point notes" in msgs[0]["content"]
    assert "MyPAI" in msgs[0]["content"]
    assert msgs[1] == {"role": "user", "content": "äh ich wollte sagen my pai läuft"}

    # Verify no inline dictation-cleanup system prompt remains in module source
    src = (REPO_ROOT / "src" / "mypai" / "inference" / "dictation.py").read_text(encoding="utf-8")
    assert "You are a fast, deterministic speech-to-text dictation cleaner." not in src

    # Bug #4/#5 regression: explicit bounded max_tokens and clean /v1 URL normalization
    from mypai.inference.dictation import compute_cleanup_max_tokens, normalize_tiny_chat_url

    assert compute_cleanup_max_tokens("hi") == 256
    assert compute_cleanup_max_tokens("x" * 10000) == 4096
    assert (
        normalize_tiny_chat_url("http://127.0.0.1:20081")
        == "http://127.0.0.1:20081/v1/chat/completions"
    )
    assert (
        normalize_tiny_chat_url("http://127.0.0.1:21080/v1/")
        == "http://127.0.0.1:21080/v1/chat/completions"
    )
    assert (
        normalize_tiny_chat_url("http://127.0.0.1:21080/v1/chat/completions")
        == "http://127.0.0.1:21080/v1/chat/completions"
    )


def test_router_dictations_happy_path_and_vocabulary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_router_cfg(tmp_path, tiny_enabled=True)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setattr(router_mod, "discover_services_background", _noop_discover())

    captured_tiny: list[dict[str, Any]] = []
    captured_stt: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://127.0.0.1:20090/v1/audio/transcriptions":
            captured_stt.append(url)
            return httpx.Response(
                200,
                json={
                    "text": "um hello uh please check my pai and sherpa onx",
                    "language": "en",
                    "duration": 3.45,
                },
            )
        if url == "http://127.0.0.1:20081/v1/chat/completions":
            body = json.loads(request.content.decode("utf-8"))
            captured_tiny.append(body)
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "<think>ignored</think>Hello, please check MyPAI and sherpa-onnx.",
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404)

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        router_mod.available_services.update({"stt", "tiny"})

        resp = client.post(
            "/v1/audio/dictations",
            data={
                "language": "en",
                "style": "clean",
                "vocabulary": "MyPAI, sherpa-onnx",
            },
            files={"file": ("note.wav", _make_wav_bytes(), "audio/wav")},
            headers={"X-Client-Id": "test-dictation"},
        )
        assert resp.status_code == 200
        assert resp.headers["X-MyPAI-Resolved-Model"] == "parakeet-tdt-0.6b-v3"
        body = resp.json()
        assert body["raw_text"] == "um hello uh please check my pai and sherpa onx"
        assert body["text"] == "Hello, please check MyPAI and sherpa-onnx."
        assert body["language"] == "en"
        assert body["duration_s"] == pytest.approx(3.45)
        assert body["model_stt"] == "parakeet-tdt-0.6b-v3"
        assert body["model_cleanup"] == "nanbeige4.3-3b"
        assert isinstance(body["stt_ms"], int) and body["stt_ms"] >= 0
        assert isinstance(body["cleanup_ms"], int) and body["cleanup_ms"] >= 0
        assert "cleanup_fallback" not in body

        assert len(captured_stt) == 1
        assert len(captured_tiny) == 1
        assert captured_tiny[0]["model"] == "nanbeige4.3-3b"
        assert captured_tiny[0]["reasoning_budget"] == 0
        assert captured_tiny[0]["chat_template_kwargs"]["enable_thinking"] is False
        assert "MyPAI, sherpa-onnx" in captured_tiny[0]["messages"][0]["content"]


@pytest.mark.parametrize("failure_mode", ["timeout", "http_500", "empty_response", "tiny_disabled"])
def test_router_dictations_fail_safe_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_mode: str,
) -> None:
    cfg = _write_router_cfg(tmp_path, tiny_enabled=(failure_mode != "tiny_disabled"))
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setattr(router_mod, "discover_services_background", _noop_discover())

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://127.0.0.1:20090/v1/audio/transcriptions":
            return httpx.Response(
                200,
                json={"text": "ähm guten morgen das ist ein test", "duration": 2.1},
            )
        if url == "http://127.0.0.1:20081/v1/chat/completions":
            if failure_mode == "timeout":
                raise httpx.ReadTimeout("tiny timed out")
            if failure_mode == "http_500":
                return httpx.Response(500, json={"error": "boom"})
            if failure_mode == "empty_response":
                return httpx.Response(
                    200,
                    json={"choices": [{"message": {"role": "assistant", "content": "   "}}]},
                )
        return httpx.Response(404)

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        router_mod.available_services.update({"stt", "tiny"})

        resp = client.post(
            "/v1/audio/dictations",
            data={"language": "auto", "style": "clean"},
            files={"file": ("de.wav", _make_wav_bytes(), "audio/wav")},
        )
        assert resp.status_code == 200
        assert resp.headers["X-MyPAI-Resolved-Model"] == "parakeet-tdt-0.6b-v3"
        body = resp.json()
        assert body["raw_text"] == "ähm guten morgen das ist ein test"
        assert body["text"] == "ähm guten morgen das ist ein test"
        assert body["language"] == "de"
        assert body["cleanup_fallback"] is True


def test_router_transcriptions_opt_in_cleanup_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_router_cfg(tmp_path, tiny_enabled=True)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setattr(router_mod, "discover_services_background", _noop_discover())

    tiny_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tiny_calls
        url = str(request.url)
        if url == "http://127.0.0.1:20090/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "uh raw stt output", "duration": 1.5})
        if url == "http://127.0.0.1:20081/v1/chat/completions":
            tiny_calls += 1
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": "Raw STT output."}}]},
            )
        return httpx.Response(404)

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(handler)),
        )
        router_mod.available_services.update({"stt", "tiny"})

        # Default (no cleanup flag): pure passthrough, zero calls to local-tiny
        r_plain = client.post(
            "/v1/audio/transcriptions",
            data={"model": "stt"},
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
        )
        assert r_plain.status_code == 200
        assert r_plain.headers["X-MyPAI-Resolved-Model"] == "parakeet-tdt-0.6b-v3"
        assert r_plain.json()["text"] == "uh raw stt output"
        assert tiny_calls == 0

        # Opt-in cleanup=true: cleans transcript via local-tiny
        r_clean = client.post(
            "/v1/audio/transcriptions",
            data={"model": "stt", "cleanup": "true", "style": "clean"},
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
        )
        assert r_clean.status_code == 200
        assert r_clean.headers["X-MyPAI-Resolved-Model"] == "parakeet-tdt-0.6b-v3"
        cleaned = r_clean.json()
        assert cleaned["text"] == "Raw STT output."
        assert cleaned["raw_text"] == "uh raw stt output"
        assert tiny_calls == 1

        # Opt-in cleanup=true with response_format=text
        r_text = client.post(
            "/v1/audio/transcriptions",
            data={"model": "stt", "cleanup": "true", "response_format": "text"},
            files={"file": ("a.wav", _make_wav_bytes(), "audio/wav")},
        )
        assert r_text.status_code == 200
        assert r_text.headers["X-MyPAI-Resolved-Model"] == "parakeet-tdt-0.6b-v3"
        assert r_text.text == "Raw STT output."


@pytest.mark.asyncio
async def test_gateway_media_pipeline_uses_dictations_without_legacy_fallback(
    tmp_path: Path,
) -> None:
    class _FakeChan:
        name = "signal"

        async def download_attachment(self, attachment: InboundAttachment) -> bytes:
            return _make_wav_bytes()

        async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
            return OutboundResult(sent_ts=1, channel="signal")

    # 1. Primary path: /v1/audio/dictations
    seen_paths: list[str] = []

    def dictations_handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/audio/dictations"):
            return httpx.Response(
                200,
                json={
                    "raw_text": "ähm hallo welt",
                    "text": "Hallo Welt.",
                    "duration_s": 2.0,
                    "language": "de",
                },
            )
        return httpx.Response(404)

    cfg = GatewayConfig(inbox_dir=tmp_path / "inbox", router_base_url="http://mock:21080/v1")
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(dictations_handler))
    pipeline = MediaPipeline(cfg, None, http_client=http_client)
    res = await pipeline.transcribe_voice_note(
        cast(Any, _FakeChan()),
        InboundAttachment(attachment_id="1", content_type="audio/wav", filename="vn.wav"),
        envelope_ts=100,
    )
    assert res.ok is True
    assert res.raw_text == "Hallo Welt."
    assert res.stt_raw_text == "ähm hallo welt"
    assert res.cleanup_fallback is False
    assert res.duration_seconds == pytest.approx(2.0)
    assert seen_paths == ["/v1/audio/dictations"]
    await http_client.aclose()

    # 2. Post-cutover: 404 on /audio/dictations fails cleanly with zero fallback to /audio/transcriptions
    error_paths: list[str] = []

    def not_found_handler(request: httpx.Request) -> httpx.Response:
        error_paths.append(request.url.path)
        return httpx.Response(404)

    http_client2 = httpx.AsyncClient(transport=httpx.MockTransport(not_found_handler))
    pipeline2 = MediaPipeline(cfg, None, http_client=http_client2)
    res2 = await pipeline2.transcribe_voice_note(
        cast(Any, _FakeChan()),
        InboundAttachment(attachment_id="2", content_type="audio/wav", filename="vn2.wav"),
        envelope_ts=101,
    )
    assert res2.ok is False
    assert res2.error is not None and "404" in res2.error
    assert error_paths == ["/v1/audio/dictations"]
    await http_client2.aclose()
