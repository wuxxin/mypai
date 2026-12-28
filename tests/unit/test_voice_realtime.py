"""Hermetic unit tests for local-router OpenAI-Realtime WebSocket."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import struct
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from mypai.inference import router as router_mod
from mypai.inference.voice_realtime import (
    ClauseChunker,
    RealtimeVoiceConfig,
    VoiceActivityDetector,
    handle_realtime_websocket,
    load_default_voice_instructions,
    validate_realtime_ws_connection,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


@pytest.fixture(autouse=True)
def _use_canonical_prompts_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYPAI_PROMPTS_DIR", str(PROMPTS_ROOT))


def test_voice_realtime_loads_prompt_ssot_and_uses_logical_defaults() -> None:
    expected_prompt = (PROMPTS_ROOT / "voice-assistant.md").read_text(encoding="utf-8").strip()
    assert load_default_voice_instructions() == expected_prompt
    cfg = RealtimeVoiceConfig()
    assert cfg.chat_model == "chat"
    assert cfg.stt_model == "stt"
    assert cfg.tts_model == "tts"
    # Verify no inline voice assistant prompt remains in module source
    src = (REPO_ROOT / "src" / "mypai" / "inference" / "voice_realtime.py").read_text(
        encoding="utf-8"
    )
    assert "Respond in natural spoken sentences" not in src


def _pcm16_tone(duration_ms: int, amplitude: int = 12000, sample_rate: int = 16000) -> bytes:
    """Generate a 440 Hz PCM16 mono tone buffer."""
    n = max(1, int(sample_rate * duration_ms / 1000))
    samples = [int(amplitude * math.sin(2.0 * math.pi * 440.0 * i / sample_rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


def _pcm16_silence(duration_ms: int, sample_rate: int = 16000) -> bytes:
    n = max(1, int(sample_rate * duration_ms / 1000))
    return b"\x00\x00" * n


def _make_sse_stream(chunks: list[str], *, delay_s: float = 0.0) -> httpx.AsyncByteStream:
    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for text in chunks:
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                payload = json.dumps({"choices": [{"delta": {"content": text}, "index": 0}]})
                yield f"data: {payload}\n\n".encode("utf-8")
            yield b"data: [DONE]\n\n"

    return _Stream()


def _make_pcm_stream(pcm_chunks: list[bytes], *, delay_s: float = 0.0) -> httpx.AsyncByteStream:
    class _Stream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            for raw in pcm_chunks:
                if delay_s > 0:
                    await asyncio.sleep(delay_s)
                yield raw

    return _Stream()


def test_validate_realtime_ws_connection_loopback_and_cswsh_origin() -> None:
    # Allowed loopback hosts without Origin (CLI / Gateway proxy)
    for host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost", "testclient"):
        ok, _ = validate_realtime_ws_connection(host, None)
        assert ok is True

    # Allowed loopback Origin headers
    for origin in ("http://127.0.0.1:22085", "http://localhost:5173", "https://127.0.0.1:8443"):
        ok, _ = validate_realtime_ws_connection("127.0.0.1", origin)
        assert ok is True

    # Non-loopback peer IP rejected
    for bad_host in (None, "", "192.168.1.50", "10.0.0.5", "evil.example"):
        ok, reason = validate_realtime_ws_connection(bad_host, None)
        assert ok is False
        assert "non-loopback" in reason.lower()

    # Cross-origin CSWSH Origin rejected even from 127.0.0.1
    for bad_origin in (
        "https://evil.example",
        "http://192.168.1.10:22085",
        "null",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ):
        ok, reason = validate_realtime_ws_connection("127.0.0.1", bad_origin)
        assert ok is False
        assert "origin" in reason.lower()


def test_clause_chunker_splits_sentences_and_clauses() -> None:
    chunker = ClauseChunker(min_clause_chars=20)
    out = chunker.push("Hello there. ")
    assert out == ["Hello there."]

    out2 = chunker.push("This is a longer first clause, ")
    assert out2 == ["This is a longer first clause,"]

    out3 = chunker.push("and the ending")
    assert out3 == []
    assert chunker.flush() == ["and the ending"]


def test_vad_energy_fallback_detects_speech_start_and_stop(tmp_path: Path) -> None:
    missing_model = str(tmp_path / "does_not_exist.onnx")
    vad = VoiceActivityDetector(
        model_path=missing_model,
        threshold=0.5,
        silence_ms=128,
        sample_rate=16000,
    )
    assert vad.backend == "energy"

    # Initial silence produces no events
    assert vad.feed_pcm16(_pcm16_silence(128)) == []

    # Loud tone triggers speech_started
    ev_start = vad.feed_pcm16(_pcm16_tone(160, amplitude=16000))
    assert any(name == "speech_started" for name, _, _ in ev_start)
    assert vad.in_speech is True

    # Trailing silence >= silence_ms triggers speech_stopped with captured audio
    ev_stop = vad.feed_pcm16(_pcm16_silence(192))
    stops = [(name, ms, seg) for name, ms, seg in ev_stop if name == "speech_stopped"]
    assert len(stops) == 1
    assert len(stops[0][2]) > 0
    assert vad.in_speech is False


def test_router_realtime_rejects_cswsh_origin_before_accept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _noop() -> None:
        return None

    monkeypatch.setattr(router_mod, "discover_services_background", _noop)
    with TestClient(router_mod.app) as client:
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect(
                "/v1/realtime",
                headers={"Origin": "https://evil.example"},
            ):
                pass


@pytest.mark.asyncio
async def test_realtime_rejects_non_loopback_peer_ip_before_accept() -> None:
    accepted = False
    closed_codes: list[int] = []

    class _FakeWS:
        client = type("_Addr", (), {"host": "192.168.1.99", "port": 55555})()
        headers: dict[str, str] = {}

        async def accept(self) -> None:
            nonlocal accepted
            accepted = True

        async def close(self, code: int = 1000) -> None:
            closed_codes.append(code)

    await handle_realtime_websocket(
        cast(Any, _FakeWS()),
        RealtimeVoiceConfig(vad_model_path="/nonexistent/silero_vad.onnx"),
    )
    assert accepted is False
    assert closed_codes == [1008]


def _make_realtime_test_app(
    transport: httpx.AsyncBaseTransport,
    *,
    silence_ms: int = 128,
) -> FastAPI:
    test_app = FastAPI()

    @test_app.websocket("/v1/realtime")
    async def _ws_endpoint(websocket: WebSocket) -> None:
        cfg = RealtimeVoiceConfig(
            stt_url="http://mock-stt/v1/audio/transcriptions",
            chat_url="http://mock-chat/v1/chat/completions",
            tts_url="http://mock-tts/v1/audio/speech",
            vad_model_path="/nonexistent/silero_vad.onnx",
            vad_threshold=0.5,
            silence_ms=silence_ms,
        )
        async with httpx.AsyncClient(transport=transport) as http_client:
            await handle_realtime_websocket(websocket, cfg, http_client=http_client)

    return test_app


def test_realtime_full_vad_turn_streaming_stt_chat_and_kokoro_pcm() -> None:
    seen_tts_payloads: list[dict[str, Any]] = []
    seen_chat_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://mock-stt/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "Hello MyPAI"})
        if url == "http://mock-chat/v1/chat/completions":
            seen_chat_payloads.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                stream=_make_sse_stream(["Hi there! ", "All systems are green."]),
                headers={"Content-Type": "text/event-stream"},
            )
        if url == "http://mock-tts/v1/audio/speech":
            body = json.loads(request.content.decode("utf-8"))
            seen_tts_payloads.append(body)
            return httpx.Response(
                200,
                stream=_make_pcm_stream([b"\x10\x00\x20\x00", b"\x30\x00\x40\x00"]),
                headers={"Content-Type": "audio/pcm"},
            )
        return httpx.Response(404)

    test_app = _make_realtime_test_app(httpx.MockTransport(handler), silence_ms=128)
    with TestClient(test_app) as client:
        with client.websocket_connect(
            "/v1/realtime",
            headers={"Origin": "http://127.0.0.1:22085"},
        ) as ws:
            created = ws.receive_json()
            assert created["type"] == "session.created"
            assert created["session"]["vad_backend"] == "energy"

            # Update session voice + instructions
            ws.send_json(
                {
                    "type": "session.update",
                    "session": {
                        "voice": "df_victoria",
                        "language": "en",
                        "instructions": "Be brief.",
                        "silence_ms": 128,
                    },
                }
            )
            updated = ws.receive_json()
            assert updated["type"] == "session.updated"
            assert updated["session"]["voice"] == "df_victoria"

            # Feed speech tone + trailing silence to trigger VAD turn
            pcm_turn = _pcm16_tone(160, amplitude=16000) + _pcm16_silence(192)
            ws.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(pcm_turn).decode("ascii"),
                }
            )

            events: list[dict[str, Any]] = []
            while True:
                ev = ws.receive_json()
                events.append(ev)
                if ev["type"] == "response.done":
                    break

            ev_types = [e["type"] for e in events]
            assert "input_audio_buffer.speech_started" in ev_types
            assert "input_audio_buffer.speech_stopped" in ev_types
            assert "conversation.item.input_audio_transcription.completed" in ev_types
            assert "response.created" in ev_types
            assert "response.text.delta" in ev_types
            assert "response.audio.delta" in ev_types
            assert "response.audio.done" in ev_types

            tx = next(
                e
                for e in events
                if e["type"] == "conversation.item.input_audio_transcription.completed"
            )
            assert tx["transcript"] == "Hello MyPAI"

            text_deltas = "".join(e["delta"] for e in events if e["type"] == "response.text.delta")
            assert text_deltas == "Hi there! All systems are green."

            audio_deltas = [e for e in events if e["type"] == "response.audio.delta"]
            assert len(audio_deltas) >= 2
            assert all(e["sample_rate"] == 24000 for e in audio_deltas)
            decoded_audio = b"".join(base64.b64decode(e["delta"]) for e in audio_deltas)
            assert len(decoded_audio) >= 8

            done_ev = events[-1]
            assert done_ev["response"]["status"] == "completed"
            assert done_ev["response"]["text"] == "Hi there! All systems are green."

            # Two sentences -> two Kokoro streaming PCM calls
            assert len(seen_tts_payloads) == 2
            assert all(
                p["response_format"] == "pcm" and p["stream"] is True for p in seen_tts_payloads
            )
            assert seen_chat_payloads[0]["max_tokens"] == 1024
            assert seen_chat_payloads[0]["chat_template_kwargs"]["enable_thinking"] is False


def test_realtime_barge_in_via_response_cancel_and_vad_speech_started() -> None:
    def slow_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "http://mock-stt/v1/audio/transcriptions":
            return httpx.Response(200, json={"text": "Tell me a long story"})
        if url == "http://mock-chat/v1/chat/completions":
            # Emit first token quickly, then stall long enough for barge-in cancel
            return httpx.Response(
                200,
                stream=_make_sse_stream(
                    ["First sentence. ", "Second slow sentence. ", "Third sentence."],
                    delay_s=0.15,
                ),
                headers={"Content-Type": "text/event-stream"},
            )
        if url == "http://mock-tts/v1/audio/speech":
            return httpx.Response(
                200,
                stream=_make_pcm_stream([b"\x01\x00\x02\x00", b"\x03\x00\x04\x00"], delay_s=0.15),
                headers={"Content-Type": "audio/pcm"},
            )
        return httpx.Response(404)

    test_app = _make_realtime_test_app(httpx.MockTransport(slow_handler), silence_ms=128)
    with TestClient(test_app) as client:
        with client.websocket_connect("/v1/realtime") as ws:
            assert ws.receive_json()["type"] == "session.created"

            # Case 1: Explicit response.cancel interrupts in-flight stream
            ws.send_json({"type": "response.create", "text": "Start talking"})
            ev_created = ws.receive_json()
            assert ev_created["type"] == "response.created"
            ws.send_json({"type": "response.cancel"})

            cancelled_ev = None
            for _ in range(10):
                ev = ws.receive_json()
                if ev["type"] == "response.done":
                    cancelled_ev = ev
                    break
            assert cancelled_ev is not None
            assert cancelled_ev["response"]["status"] == "cancelled"

            # Case 2: Instant VAD barge-in when user starts speaking during active response
            ws.send_json({"type": "response.create", "text": "Start talking again"})
            ev_created2 = ws.receive_json()
            assert ev_created2["type"] == "response.created"

            # Send loud PCM tone -> VAD detects speech_started -> cancels active response immediately
            ws.send_json(
                {
                    "type": "input_audio_buffer.append",
                    "audio": base64.b64encode(_pcm16_tone(128, amplitude=18000)).decode("ascii"),
                }
            )

            seen_types: list[str] = []
            barge_done = None
            for _ in range(12):
                ev = ws.receive_json()
                seen_types.append(ev["type"])
                if ev["type"] == "response.done":
                    barge_done = ev
                if ev["type"] == "input_audio_buffer.speech_started" and barge_done is not None:
                    break
            assert barge_done is not None
            assert barge_done["response"]["status"] == "cancelled"
            assert "input_audio_buffer.speech_started" in seen_types

            # Clear input audio buffer works cleanly
            ws.send_json({"type": "input_audio_buffer.clear"})
            cleared = ws.receive_json()
            assert cleared["type"] == "input_audio_buffer.cleared"
