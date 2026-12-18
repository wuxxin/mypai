"""Unit tests for router `tiny` backend routing, DE/EN voice routing, ffmpeg transcoding, and STT passthrough."""

from __future__ import annotations

import io
import json
import shutil
import wave
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from fastapi.testclient import TestClient

from mypai.inference import router as router_mod

REPO_ROOT = Path(__file__).resolve().parents[2]
CANONICAL_ROUTER_YML = REPO_ROOT / "config" / "inference" / "router.yml"
CANONICAL_MODELS_YML = REPO_ROOT / "omp" / "agent" / "models.yml"
CANONICAL_OMP_CONFIG_YML = REPO_ROOT / "omp" / "agent" / "config.yml"


def _make_tone_wav_bytes(duration_s: float = 0.15, sample_rate: int = 16000) -> bytes:
    """Create a minimal valid PCM WAV byte buffer for real ffmpeg transcode tests."""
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
  model: qwen3.8-flash-next
  connect_timeout_seconds: 2.0
backends:
  chat:
    host: 127.0.0.1
    port: 20080
    enabled: true
    timeout_seconds: 120.0
    alias: qwen3.8-flash-next
    aliases:
      - qwen3
  tiny:
    host: 127.0.0.1
    port: 20081
    enabled: {"true" if tiny_enabled else "false"}
    timeout_seconds: 60.0
    alias: nanbeige4.3-3b
    aliases:
      - tiny
      - fast
      - nanbeige4.3-3b
      - nanbeige
  stt:
    host: 127.0.0.1
    port: 20090
    enabled: true
    timeout_seconds: 60.0
    alias: whisper-1
    api_path: /v1/audio/transcriptions
  tts:
    host: 127.0.0.1
    port: 20095
    enabled: true
    timeout_seconds: 60.0
    alias: kokoro
voice:
  default_language: en
  auto_detect: true
  de_voice: df_victoria
  en_voice: af_heart
  supported_formats:
    - wav
    - mp3
    - opus
""",
        encoding="utf-8",
    )
    return cfg


def test_omp_models_and_role_split_contracts() -> None:
    models_cfg = yaml.safe_load(CANONICAL_MODELS_YML.read_text(encoding="utf-8"))
    llama_models = models_cfg["providers"]["llama.cpp"]["models"]
    nanbeige = next((m for m in llama_models if m["id"] == "nanbeige4.3-3b"), None)
    assert nanbeige is not None
    assert nanbeige["reasoning"] is False
    assert nanbeige["input"] == ["text"]
    assert nanbeige["contextWindow"] == 16384
    assert nanbeige["maxTokens"] == 4096

    omp_cfg = yaml.safe_load(CANONICAL_OMP_CONFIG_YML.read_text(encoding="utf-8"))
    roles = omp_cfg["modelRoles"]
    assert roles["tiny"] == "llama.cpp/nanbeige4.3-3b"
    assert roles["commit"] == "llama.cpp/nanbeige4.3-3b"
    assert roles["widget"] == "llama.cpp/nanbeige4.3-3b"
    assert roles["judge"] == "llama.cpp/nanbeige4.3-3b"
    # dGPU coding quality for scout/patcher/librarian must remain on qwen3.8-flash-next:low
    assert roles["smol"] == "llama.cpp/qwen3.8-flash-next:low"


def test_detect_speech_language_and_voice_resolution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_router_cfg(tmp_path)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg))
    for key in (
        "LROUT_VOICE_DEFAULT_LANGUAGE",
        "LROUT_VOICE_DE",
        "LROUT_VOICE_EN",
        "LROUT_VOICE_AUTO_DETECT",
    ):
        monkeypatch.delenv(key, raising=False)

    # Heuristic detection: umlauts & German stopwords -> de
    assert router_mod.detect_speech_language("Für die nächste Aufgabe ist das nicht nötig.") == "de"
    assert (
        router_mod.detect_speech_language("Guten Morgen, ich habe das mit dem Team geprüft.")
        == "de"
    )
    # English stopwords -> en
    assert (
        router_mod.detect_speech_language("Please check the service and report the status.") == "en"
    )
    # Neutral/ambiguous text -> default_language
    assert router_mod.detect_speech_language("OK 123", default_language="en") == "en"
    assert router_mod.detect_speech_language("OK 123", default_language="de") == "de"
    # Explicit language overrides heuristic
    assert (
        router_mod.detect_speech_language("Please check the service", explicit_language="de-DE")
        == "de"
    )
    assert (
        router_mod.detect_speech_language("Bitte prüfen Sie die Größe", explicit_language="en-US")
        == "en"
    )

    # Voice resolution
    v_de, lang_de = router_mod.resolve_speech_voice(
        {"input": "Das ist für den Test.", "voice": "auto"}
    )
    assert (v_de, lang_de) == ("df_victoria", "de")

    v_en, lang_en = router_mod.resolve_speech_voice({"input": "This is for the test."})
    assert (v_en, lang_en) == ("af_heart", "en")

    v_override, lang_override = router_mod.resolve_speech_voice(
        {"input": "Hello world", "language": "de", "voice": "auto"}
    )
    assert (v_override, lang_override) == ("df_victoria", "de")

    # Explicit custom voice is preserved
    v_explicit, _ = router_mod.resolve_speech_voice({"input": "Hallo Welt", "voice": "thorsten"})
    assert v_explicit == "thorsten"


def _noop_discover():
    async def _inner() -> None:
        return None

    return _inner


def test_router_audio_speech_formats_and_auto_voice_with_ffmpeg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert shutil.which("ffmpeg") is not None, "ffmpeg must be installed for router transcode tests"
    cfg = _write_router_cfg(tmp_path)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setattr(router_mod, "discover_services_background", _noop_discover())

    wav_sample = _make_tone_wav_bytes()
    captured: list[dict[str, Any]] = []

    def backend_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured.append({"url": str(request.url), "body": body})
        return httpx.Response(200, content=wav_sample, headers={"Content-Type": "audio/wav"})

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(backend_handler)),
        )
        router_mod.available_services.add("tts")

        # 1. WAV passthrough + DE auto-voice routing
        r_wav = client.post(
            "/v1/audio/speech",
            json={
                "model": "kokoro",
                "input": "Bitte prüfen Sie die Größe der Datei.",
                "voice": "auto",
                "response_format": "wav",
            },
        )
        assert r_wav.status_code == 200
        assert r_wav.headers["content-type"].startswith("audio/wav")
        assert r_wav.content.startswith(b"RIFF")
        assert captured[-1]["url"] == "http://127.0.0.1:20095/v1/audio/speech"
        assert captured[-1]["body"]["voice"] == "df_victoria"
        assert captured[-1]["body"]["response_format"] == "wav"

        # 2. MP3 transcode via ffmpeg + EN auto-voice routing
        r_mp3 = client.post(
            "/v1/audio/speech",
            json={
                "model": "kokoro",
                "input": "The build completed cleanly and all tests pass.",
                "response_format": "mp3",
            },
        )
        assert r_mp3.status_code == 200
        assert r_mp3.headers["content-type"].startswith("audio/mpeg")
        assert r_mp3.content.startswith(b"ID3") or (
            len(r_mp3.content) > 2
            and r_mp3.content[0] == 0xFF
            and (r_mp3.content[1] & 0xE0) == 0xE0
        )
        assert captured[-1]["body"]["voice"] == "af_heart"
        # Router asks backend for WAV before transcoding
        assert captured[-1]["body"]["response_format"] == "wav"

        # 3. Opus transcode via ffmpeg + explicit language="de" override
        r_opus = client.post(
            "/v1/audio/speech",
            json={
                "model": "pocket-tts",
                "input": "Status OK",
                "language": "de",
                "voice": "auto",
                "response_format": "opus",
            },
        )
        assert r_opus.status_code == 200
        assert r_opus.headers["content-type"] == "audio/ogg; codecs=opus"
        assert r_opus.content.startswith(b"OggS")
        assert captured[-1]["body"]["voice"] == "df_victoria"
        assert captured[-1]["body"]["response_format"] == "wav"

        # 4. Unsupported response_format -> 400
        r_bad = client.post(
            "/v1/audio/speech",
            json={"model": "kokoro", "input": "hello", "response_format": "exe"},
        )
        assert r_bad.status_code == 400


def test_router_stt_transcriptions_passthrough_for_whisper_and_parakeet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _write_router_cfg(tmp_path)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setattr(router_mod, "discover_services_background", _noop_discover())

    wav_sample = _make_tone_wav_bytes()
    seen_requests: list[dict[str, Any]] = []

    def stt_handler(request: httpx.Request) -> httpx.Response:
        body_bytes = request.content
        seen_requests.append(
            {
                "url": str(request.url),
                "content_type": request.headers.get("content-type", ""),
                "body_len": len(body_bytes),
                "has_whisper": b"whisper-1" in body_bytes,
                "has_parakeet": b"parakeet-tdt-v3" in body_bytes,
            }
        )
        model_label = "parakeet-tdt-v3" if b"parakeet-tdt-v3" in body_bytes else "whisper-1"
        return httpx.Response(200, json={"text": f"Transcribed via {model_label}"})

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(stt_handler)),
        )
        router_mod.available_services.add("stt")

        for model_id in ("whisper-1", "parakeet-tdt-v3"):
            r = client.post(
                "/v1/audio/transcriptions",
                data={"model": model_id, "language": "de"},
                files={"file": ("sample.wav", wav_sample, "audio/wav")},
            )
            assert r.status_code == 200
            assert r.json() == {"text": f"Transcribed via {model_id}"}
            assert seen_requests[-1]["url"] == "http://127.0.0.1:20090/v1/audio/transcriptions"
            assert "multipart/form-data" in seen_requests[-1]["content_type"]

        assert seen_requests[0]["has_whisper"] is True
        assert seen_requests[1]["has_parakeet"] is True


def test_router_tiny_backend_routing_and_disabled_503(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1. When tiny is disabled (canonical default), requesting tiny/fast/nanbeige returns clean 503 (no silent fallback)
    cfg_disabled = _write_router_cfg(tmp_path, tiny_enabled=False)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg_disabled))
    monkeypatch.setattr(router_mod, "LROUT_MOCK_BACKENDS", False)
    monkeypatch.setattr(router_mod, "discover_services_background", _noop_discover())

    with TestClient(router_mod.app) as client:
        for alias in ("tiny", "fast", "nanbeige4.3-3b"):
            r_dis = client.post(
                "/v1/chat/completions",
                json={"model": alias, "messages": [{"role": "user", "content": "hi"}]},
            )
            assert r_dis.status_code == 503
            assert "disabled" in r_dis.json()["error"]["message"].lower()

    # 2. When tiny is enabled, tiny/fast/nanbeige4.3-3b route to :20081 with enable_thinking=False
    cfg_enabled = _write_router_cfg(tmp_path, tiny_enabled=True)
    monkeypatch.setenv("LOCAL_ROUTER_CONFIG", str(cfg_enabled))

    routed: list[dict[str, Any]] = []

    def chat_and_tiny_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        routed.append({"url": str(request.url), "body": body})
        return httpx.Response(
            200,
            json={
                "model": body.get("model"),
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2},
            },
        )

    with TestClient(router_mod.app) as client:
        monkeypatch.setattr(
            router_mod,
            "client",
            httpx.AsyncClient(transport=httpx.MockTransport(chat_and_tiny_handler)),
        )
        router_mod.available_services.update({"chat", "tiny"})

        for alias in ("tiny", "fast", "nanbeige4.3-3b"):
            r_tiny = client.post(
                "/v1/chat/completions",
                json={"model": alias, "messages": [{"role": "user", "content": "ping"}]},
            )
            assert r_tiny.status_code == 200
            assert routed[-1]["url"] == "http://127.0.0.1:20081/v1/chat/completions"
            assert routed[-1]["body"]["model"] == "nanbeige4.3-3b"
            assert routed[-1]["body"]["chat_template_kwargs"]["enable_thinking"] is False

        # Standard dGPU chat route still goes to :20080 with enable_thinking=True
        r_chat = client.post(
            "/v1/chat/completions",
            json={"model": "qwen3.8-flash-next", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert r_chat.status_code == 200
        assert routed[-1]["url"] == "http://127.0.0.1:20080/v1/chat/completions"
        assert routed[-1]["body"]["chat_template_kwargs"]["enable_thinking"] is True
