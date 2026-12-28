"""OpenAI-Realtime-compatible WebSocket voice session handler for local-router.

Security invariants:
- Enforces loopback peer IP (``127.0.0.1``, ``::1``, ``::ffff:127.0.0.1``, ``localhost``,
  or Starlette ``testclient``) BEFORE ``websocket.accept()``.
- Rejects any non-loopback ``Origin`` header BEFORE ``websocket.accept()`` (CSWSH defense).

Streaming pipeline:
  PCM16 16 kHz mono -> Silero VAD (ONNX Runtime, with energy-VAD fallback when ONNX
  model file is absent) -> sherpa-onnx CPU STT -> Strata streaming chat
  -> sentence/clause chunker -> kokoro-ctl streaming PCM16 24 kHz.

Instant barge-in:
  New user speech detected by VAD (or client ``response.cancel``) immediately cancels
  the active Strata stream + pending Kokoro TTS tasks and emits ``response.done`` with
  ``status: "cancelled"``.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import logging
import math
import os
import re
import uuid
import wave
from collections import deque
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx
import numpy as np
from fastapi import WebSocket, WebSocketDisconnect

from mypai.defaults import (
    DEFAULT_LOCAL_CHAT_MODEL,
    DEFAULT_STT_MODEL,
    DEFAULT_TTS_MODEL,
    DEFAULT_TTS_VOICE,
    normalize_router_base_url,
)
from mypai.http_clients import build_router_headers
from mypai.inference.dictation import detect_transcript_language, strip_thinking_tags
from mypai.prompts import load_prompt_asset

log = logging.getLogger(__name__)

ALLOWED_LOOPBACK_HOSTS: frozenset[str] = frozenset(
    {"127.0.0.1", "::1", "::ffff:127.0.0.1", "localhost", "testclient"}
)
ALLOWED_ORIGIN_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_VAD_MODEL_PATH = (
    "/data/public/machine-learning/models/speech-to-text/silero-vad/silero_vad.onnx"
)
DEFAULT_SAMPLE_RATE_IN = 16000
DEFAULT_SAMPLE_RATE_OUT = 24000
DEFAULT_VAD_THRESHOLD = 0.5
DEFAULT_SILENCE_MS = 600
VAD_WINDOW_SAMPLES = 512  # 32 ms at 16 kHz (required by Silero VAD)
MAX_INPUT_AUDIO_BYTES = DEFAULT_SAMPLE_RATE_IN * 2 * 60  # 60s PCM16 cap
MAX_HISTORY_MESSAGES = 20
DEFAULT_REALTIME_MAX_TOKENS = 1024

VOICE_ASSISTANT_PROMPT_ASSET = "voice-assistant.md"


def load_default_voice_instructions() -> str:
    """Load the canonical voice-assistant system prompt from ``omp/agent/prompts/``."""
    return load_prompt_asset(VOICE_ASSISTANT_PROMPT_ASSET)


_SENTENCE_SPLIT_RE = re.compile(r"^(.*?[.!?](?:[\"'”’)]+)?)(?:\s+|$)", re.DOTALL)
_CLAUSE_SPLIT_RE = re.compile(r"^(.*?[,;:—–])(?:\s+|$)", re.DOTALL)


def validate_realtime_ws_connection(
    client_host: str | None,
    origin: str | None,
) -> tuple[bool, str]:
    """Validate loopback peer IP and reject non-loopback Origin headers (CSWSH defense)."""
    host = (client_host or "").strip().lower()
    if host not in ALLOWED_LOOPBACK_HOSTS:
        return False, f"Forbidden non-loopback client host: {client_host!r}"

    if origin is not None and origin.strip():
        raw_origin = origin.strip()
        parsed = urlparse(raw_origin)
        orig_scheme = (parsed.scheme or "").lower()
        orig_host = (parsed.hostname or "").lower()
        if orig_scheme not in ("http", "https") or orig_host not in ALLOWED_ORIGIN_HOSTS:
            return False, f"Forbidden cross-origin WebSocket Origin header: {raw_origin!r}"

    return True, ""


def pcm16_to_wav_bytes(pcm_bytes: bytes, sample_rate: int = DEFAULT_SAMPLE_RATE_IN) -> bytes:
    """Wrap raw 16-bit signed little-endian mono PCM into an in-memory WAV container."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_bytes)
    return buf.getvalue()


class ClauseChunker:
    """Incrementally splits streaming LLM text into low-latency speakable sentences/clauses."""

    def __init__(self, *, min_clause_chars: int = 24, max_buffer_chars: int = 180) -> None:
        self._min_clause_chars = max(8, int(min_clause_chars))
        self._max_buffer_chars = max(self._min_clause_chars + 16, int(max_buffer_chars))
        self._buf: str = ""

    def push(self, delta: str) -> list[str]:
        if not delta:
            return []
        self._buf += delta
        out: list[str] = []

        while self._buf:
            # Flush immediately on newline boundaries
            nl_idx = self._buf.find("\n")
            if nl_idx != -1:
                piece = self._buf[:nl_idx].strip()
                self._buf = self._buf[nl_idx + 1 :]
                if piece:
                    out.append(piece)
                continue

            # Flush on complete sentence endings followed by whitespace
            m_sent = _SENTENCE_SPLIT_RE.match(self._buf)
            if m_sent and (m_sent.end() < len(self._buf) or m_sent.group(0)[-1].isspace()):
                piece = m_sent.group(1).strip()
                self._buf = self._buf[m_sent.end() :]
                if piece:
                    out.append(piece)
                continue

            # Flush on clause punctuation once buffer reaches minimum clause length
            if len(self._buf) >= self._min_clause_chars:
                m_clause = _CLAUSE_SPLIT_RE.match(self._buf)
                if m_clause and (
                    m_clause.end() < len(self._buf) or m_clause.group(0)[-1].isspace()
                ):
                    candidate = m_clause.group(1).strip()
                    if len(candidate) >= self._min_clause_chars:
                        self._buf = self._buf[m_clause.end() :]
                        out.append(candidate)
                        continue

            # Safety valve for long punctuation-free runs: split on last whitespace
            if len(self._buf) >= self._max_buffer_chars:
                cut = self._buf.rfind(" ", 0, self._max_buffer_chars)
                if cut <= 0:
                    cut = self._max_buffer_chars
                piece = self._buf[:cut].strip()
                self._buf = self._buf[cut:].lstrip()
                if piece:
                    out.append(piece)
                continue

            break

        return out

    def flush(self) -> list[str]:
        rem = self._buf.strip()
        self._buf = ""
        return [rem] if rem else []


class VoiceActivityDetector:
    """Silero VAD (via onnxruntime) with graceful RMS energy-VAD fallback when model absent."""

    def __init__(
        self,
        *,
        model_path: str | None = DEFAULT_VAD_MODEL_PATH,
        threshold: float = DEFAULT_VAD_THRESHOLD,
        silence_ms: int = DEFAULT_SILENCE_MS,
        sample_rate: int = DEFAULT_SAMPLE_RATE_IN,
        pre_speech_frames: int = 6,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.threshold = float(threshold)
        self.silence_ms = max(64, int(silence_ms))
        self.window_samples = VAD_WINDOW_SAMPLES
        self.window_bytes = self.window_samples * 2
        self._frame_ms = (self.window_samples / float(self.sample_rate)) * 1000.0

        self._ort_session: Any | None = None
        self._silero_version: int = 0
        self._state: np.ndarray | None = None
        self._h: np.ndarray | None = None
        self._c: np.ndarray | None = None
        self._backend: str = "energy"

        self._pending_bytes = bytearray()
        self._pre_roll: deque[bytes] = deque(maxlen=max(1, pre_speech_frames))
        self._in_speech: bool = False
        self._silence_ms_accum: float = 0.0
        self._total_ms: float = 0.0
        self._speech_buf = bytearray()

        self._try_load_silero(model_path)
        self.reset_state()

    @property
    def backend(self) -> str:
        return self._backend

    @property
    def in_speech(self) -> bool:
        return self._in_speech

    def _try_load_silero(self, model_path: str | None) -> None:
        if not model_path or not os.path.isfile(model_path):
            self._backend = "energy"
            return
        try:
            import onnxruntime as ort  # type: ignore[import-untyped]  # ty: ignore[import-not-found]

            opts = ort.SessionOptions()
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            sess = ort.InferenceSession(model_path, opts, providers=["CPUExecutionProvider"])
            input_names = {inp.name for inp in sess.get_inputs()}
            if "state" in input_names:
                self._silero_version = 5
            elif "h" in input_names and "c" in input_names:
                self._silero_version = 4
            else:
                log.warning(
                    "Unrecognized Silero VAD ONNX input signature %s; using energy VAD", input_names
                )
                self._backend = "energy"
                return
            self._ort_session = sess
            self._backend = "silero"
        except Exception as exc:
            log.debug("Silero VAD ONNX unavailable (%s); falling back to energy VAD", exc)
            self._ort_session = None
            self._backend = "energy"

    def reset_state(self) -> None:
        """Reset streaming VAD buffers and recurrent state."""
        self._pending_bytes.clear()
        self._pre_roll.clear()
        self._speech_buf.clear()
        self._in_speech = False
        self._silence_ms_accum = 0.0
        if self._silero_version == 5:
            self._state = np.zeros((2, 1, 128), dtype=np.float32)
        elif self._silero_version == 4:
            self._h = np.zeros((2, 1, 64), dtype=np.float32)
            self._c = np.zeros((2, 1, 64), dtype=np.float32)

    def update_config(
        self,
        *,
        threshold: float | None = None,
        silence_ms: int | None = None,
    ) -> None:
        if threshold is not None:
            self.threshold = min(0.99, max(0.01, float(threshold)))
        if silence_ms is not None:
            self.silence_ms = max(64, int(silence_ms))

    def score_frame(self, pcm_frame: bytes) -> float:
        """Compute speech probability in ``[0.0, 1.0]`` for one 512-sample PCM16 frame."""
        samples = np.frombuffer(pcm_frame, dtype="<i2").astype(np.float32) / 32768.0
        if self._ort_session is not None:
            try:
                inp = samples.reshape(1, -1)
                sr = np.array(self.sample_rate, dtype=np.int64)
                if self._silero_version == 5:
                    out, self._state = self._ort_session.run(
                        None, {"input": inp, "state": self._state, "sr": sr}
                    )
                    return float(np.asarray(out).reshape(-1)[0])
                if self._silero_version == 4:
                    out, self._h, self._c = self._ort_session.run(
                        None, {"input": inp, "h": self._h, "c": self._c, "sr": sr}
                    )
                    return float(np.asarray(out).reshape(-1)[0])
            except Exception as exc:
                log.warning("Silero VAD inference failed (%s); switching to energy VAD", exc)
                self._ort_session = None
                self._backend = "energy"

        # Graceful RMS energy-VAD fallback (0.05 RMS ~= 1.0 score)
        rms = float(math.sqrt(float(np.mean(samples * samples)))) if samples.size else 0.0
        return min(1.0, rms / 0.05)

    def feed_pcm16(self, pcm_bytes: bytes) -> list[tuple[str, int, bytes]]:
        """Feed PCM16 16 kHz bytes and return VAD events: ``(event_name, audio_ms, segment_bytes)``."""
        if not pcm_bytes:
            return []
        self._pending_bytes.extend(pcm_bytes)
        events: list[tuple[str, int, bytes]] = []

        while len(self._pending_bytes) >= self.window_bytes:
            frame = bytes(self._pending_bytes[: self.window_bytes])
            del self._pending_bytes[: self.window_bytes]
            self._total_ms += self._frame_ms
            prob = self.score_frame(frame)
            is_speech = prob >= self.threshold

            if is_speech:
                self._silence_ms_accum = 0.0
                if not self._in_speech:
                    self._in_speech = True
                    self._speech_buf.clear()
                    for prev in self._pre_roll:
                        self._speech_buf.extend(prev)
                    self._pre_roll.clear()
                    self._speech_buf.extend(frame)
                    events.append(("speech_started", int(round(self._total_ms)), b""))
                else:
                    if len(self._speech_buf) < MAX_INPUT_AUDIO_BYTES:
                        self._speech_buf.extend(frame)
            else:
                if self._in_speech:
                    if len(self._speech_buf) < MAX_INPUT_AUDIO_BYTES:
                        self._speech_buf.extend(frame)
                    self._silence_ms_accum += self._frame_ms
                    if self._silence_ms_accum >= self.silence_ms:
                        segment = bytes(self._speech_buf)
                        self._speech_buf.clear()
                        self._in_speech = False
                        self._silence_ms_accum = 0.0
                        events.append(("speech_stopped", int(round(self._total_ms)), segment))
                else:
                    self._pre_roll.append(frame)

        return events


def _default_router_endpoint(path: str) -> str:
    return f"{normalize_router_base_url().rstrip('/')}/{path.lstrip('/')}"


@dataclass(slots=True)
class RealtimeVoiceConfig:
    """Backend URLs and logical defaults for a ``/v1/realtime`` session."""

    stt_url: str = _default_router_endpoint("audio/transcriptions")
    chat_url: str = _default_router_endpoint("chat/completions")
    tts_url: str = _default_router_endpoint("audio/speech")
    chat_model: str = DEFAULT_LOCAL_CHAT_MODEL.removeprefix("llama.cpp/")
    stt_model: str = DEFAULT_STT_MODEL
    tts_model: str = DEFAULT_TTS_MODEL
    default_voice: str = DEFAULT_TTS_VOICE
    en_voice: str = DEFAULT_TTS_VOICE
    de_voice: str = "df_victoria"
    default_language: str = "auto"
    vad_model_path: str = DEFAULT_VAD_MODEL_PATH
    vad_threshold: float = DEFAULT_VAD_THRESHOLD
    silence_ms: int = DEFAULT_SILENCE_MS
    sample_rate_in: int = DEFAULT_SAMPLE_RATE_IN
    sample_rate_out: int = DEFAULT_SAMPLE_RATE_OUT
    max_tokens: int = DEFAULT_REALTIME_MAX_TOKENS
    client_id: str = "voice-realtime"


class RealtimeVoiceSession:
    """Manages one bidirectional OpenAI-Realtime WebSocket session on ``local-router``."""

    def __init__(
        self,
        websocket: WebSocket,
        config: RealtimeVoiceConfig,
        *,
        http_client: httpx.AsyncClient | None = None,
        vad_factory: Callable[..., VoiceActivityDetector] | None = None,
    ) -> None:
        self._ws = websocket
        self._cfg = config
        self._owns_client = http_client is None
        self._http = http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(120.0, connect=5.0),
        )
        self._send_lock = asyncio.Lock()

        self.session_id = f"sess_{uuid.uuid4().hex[:16]}"
        self.model = config.chat_model
        self.voice = config.default_voice
        self.language = config.default_language
        self.instructions = load_default_voice_instructions()
        self.server_vad_enabled = True

        factory = vad_factory or VoiceActivityDetector
        self._vad = factory(
            model_path=config.vad_model_path,
            threshold=config.vad_threshold,
            silence_ms=config.silence_ms,
            sample_rate=config.sample_rate_in,
        )

        self._input_audio = bytearray()
        self._history: list[dict[str, str]] = []
        self._active_response_task: asyncio.Task[None] | None = None
        self._active_response_id: str | None = None
        self._active_response_text: list[str] = []
        self._active_response_done_emitted: bool = False
        self._cancel_lock = asyncio.Lock()
        self._closed: bool = False

    def _session_payload(self) -> dict[str, Any]:
        return {
            "id": self.session_id,
            "model": self.model,
            "voice": self.voice,
            "language": self.language,
            "instructions": self.instructions,
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "sample_rate_in": self._cfg.sample_rate_in,
            "sample_rate_out": self._cfg.sample_rate_out,
            "turn_detection": (
                {
                    "type": "server_vad",
                    "threshold": self._vad.threshold,
                    "silence_duration_ms": self._vad.silence_ms,
                }
                if self.server_vad_enabled
                else None
            ),
            "vad_backend": self._vad.backend,
        }

    async def _send_event(self, event_type: str, **payload: Any) -> None:
        if self._closed:
            return
        body = {
            "type": event_type,
            "event_id": f"evt_{uuid.uuid4().hex[:16]}",
            **payload,
        }
        async with self._send_lock:
            if self._closed:
                return
            try:
                await self._ws.send_text(json.dumps(body, ensure_ascii=False))
            except Exception:
                self._closed = True

    async def _send_error(self, message: str, *, error_type: str = "invalid_request_error") -> None:
        await self._send_event(
            "error",
            error={"type": error_type, "message": message},
        )

    def _resolve_tts_voice(self, text: str) -> str:
        if self.voice and self.voice.lower() != "auto":
            return self.voice
        lang = (
            self.language
            if self.language in ("de", "en")
            else detect_transcript_language(text, default="en")
        )
        return self._cfg.de_voice if lang == "de" else self._cfg.en_voice

    async def _cancel_active_response(self, *, emit_done: bool = True) -> bool:
        """Immediately cancel any in-flight Strata + Kokoro response task (instant barge-in)."""
        async with self._cancel_lock:
            task = self._active_response_task
            resp_id = self._active_response_id
            if task is None:
                return False
            self._active_response_task = None
            partial_text = "".join(self._active_response_text).strip()
            already_emitted = self._active_response_done_emitted
            self._active_response_done_emitted = True
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError, Exception):
                    await task
            if emit_done and resp_id and not already_emitted:
                await self._send_event(
                    "response.done",
                    response={
                        "id": resp_id,
                        "status": "cancelled",
                        "text": partial_text,
                    },
                )
            self._active_response_id = None
            return True

    async def _transcribe_pcm16(self, pcm_bytes: bytes) -> str:
        """Send buffered PCM16 audio as WAV to the configured STT endpoint."""
        if not pcm_bytes:
            return ""
        wav_bytes = pcm16_to_wav_bytes(pcm_bytes, sample_rate=self._cfg.sample_rate_in)
        form_data: dict[str, str] = {
            "model": self._cfg.stt_model,
            "response_format": "json",
        }
        if self.language in ("de", "en"):
            form_data["language"] = self.language
        files = {"file": ("utterance.wav", wav_bytes, "audio/wav")}
        resp = await self._http.post(
            self._cfg.stt_url,
            data=form_data,
            files=files,
            headers=build_router_headers(client_id=self._cfg.client_id),
            timeout=60.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict):
            return str(data.get("text") or "").strip()
        return ""

    async def _synthesize_clause_stream(
        self,
        clause: str,
        response_id: str,
        cancel_event: asyncio.Event,
    ) -> None:
        """Stream one clause through the configured TTS endpoint and emit ``response.audio.delta`` frames."""
        clean_clause = strip_thinking_tags(clause)
        if not clean_clause or cancel_event.is_set():
            return

        voice = self._resolve_tts_voice(clean_clause)
        payload = {
            "model": self._cfg.tts_model,
            "input": clean_clause,
            "voice": voice,
            "response_format": "pcm",
            "stream": True,
        }
        if self.language in ("de", "en"):
            payload["language"] = self.language

        remainder = b""
        async with self._http.stream(
            "POST",
            self._cfg.tts_url,
            json=payload,
            headers=build_router_headers(client_id=self._cfg.client_id),
            timeout=60.0,
        ) as tts_resp:
            tts_resp.raise_for_status()
            async for chunk in tts_resp.aiter_bytes():
                if cancel_event.is_set():
                    return
                if not chunk:
                    continue
                buf = remainder + chunk
                # Preserve 2-byte PCM16 sample alignment across network chunks
                if len(buf) % 2 == 1:
                    remainder = buf[-1:]
                    buf = buf[:-1]
                else:
                    remainder = b""
                if buf:
                    await self._send_event(
                        "response.audio.delta",
                        response_id=response_id,
                        delta=base64.b64encode(buf).decode("ascii"),
                        sample_rate=self._cfg.sample_rate_out,
                    )

    async def _run_response(
        self,
        response_id: str,
        *,
        override_instructions: str | None = None,
    ) -> None:
        """Stream Strata chat completion, chunk on sentence/clause boundaries, and stream Kokoro PCM."""
        cancel_event = asyncio.Event()
        clause_queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._active_response_text = []
        self._active_response_done_emitted = False

        await self._send_event(
            "response.created",
            response={"id": response_id, "status": "in_progress"},
        )

        async def tts_worker() -> None:
            while True:
                clause = await clause_queue.get()
                if clause is None:
                    return
                if cancel_event.is_set():
                    return
                await self._synthesize_clause_stream(clause, response_id, cancel_event)

        tts_task = asyncio.create_task(tts_worker())
        chunker = ClauseChunker()

        messages: list[dict[str, str]] = [
            {"role": "system", "content": override_instructions or self.instructions},
            *self._history[-MAX_HISTORY_MESSAGES:],
        ]
        chat_payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": self._cfg.max_tokens,
            "stream": True,
            "temperature": 0.4,
            "chat_template_kwargs": {"enable_thinking": False},
        }

        try:
            async with self._http.stream(
                "POST",
                self._cfg.chat_url,
                json=chat_payload,
                headers=build_router_headers(client_id=self._cfg.client_id),
                timeout=120.0,
            ) as chat_resp:
                chat_resp.raise_for_status()
                async for line in chat_resp.aiter_lines():
                    if cancel_event.is_set():
                        break
                    text_line = line.strip()
                    if not text_line or not text_line.startswith("data:"):
                        continue
                    data_str = text_line[5:].strip()
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk_json = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    choices = chunk_json.get("choices") if isinstance(chunk_json, dict) else None
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta_obj = choices[0].get("delta") if isinstance(choices[0], dict) else None
                    content = delta_obj.get("content") if isinstance(delta_obj, dict) else None
                    if not isinstance(content, str) or not content:
                        continue

                    self._active_response_text.append(content)
                    await self._send_event(
                        "response.text.delta",
                        response_id=response_id,
                        delta=content,
                    )
                    for clause in chunker.push(content):
                        await clause_queue.put(clause)

            for tail in chunker.flush():
                await clause_queue.put(tail)
            await clause_queue.put(None)
            await tts_task

            full_text = "".join(self._active_response_text).strip()
            if full_text:
                self._history.append({"role": "assistant", "content": full_text})
                if len(self._history) > MAX_HISTORY_MESSAGES:
                    del self._history[:-MAX_HISTORY_MESSAGES]

            await self._send_event("response.audio.done", response_id=response_id)
            if not self._active_response_done_emitted:
                self._active_response_done_emitted = True
                await self._send_event(
                    "response.done",
                    response={
                        "id": response_id,
                        "status": "completed",
                        "text": full_text,
                    },
                )
        except asyncio.CancelledError:
            cancel_event.set()
            tts_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await tts_task
            raise
        except Exception as exc:
            cancel_event.set()
            tts_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await tts_task
            log.warning("Realtime response %s failed: %s", response_id, exc)
            await self._send_error(f"Realtime generation failed: {exc}", error_type="server_error")
            if not self._active_response_done_emitted:
                self._active_response_done_emitted = True
                await self._send_event(
                    "response.done",
                    response={
                        "id": response_id,
                        "status": "failed",
                        "text": "".join(self._active_response_text).strip(),
                    },
                )
        finally:
            if self._active_response_id == response_id:
                self._active_response_task = None
                self._active_response_id = None

    async def _start_response(self, *, override_instructions: str | None = None) -> None:
        await self._cancel_active_response(emit_done=True)
        resp_id = f"resp_{uuid.uuid4().hex[:16]}"
        self._active_response_id = resp_id
        self._active_response_task = asyncio.create_task(
            self._run_response(resp_id, override_instructions=override_instructions)
        )

    async def _commit_audio_segment(
        self,
        pcm_bytes: bytes,
        *,
        trigger_response: bool,
    ) -> str:
        item_id = f"item_{uuid.uuid4().hex[:16]}"
        if not pcm_bytes:
            return ""
        try:
            transcript = await self._transcribe_pcm16(pcm_bytes)
        except Exception as exc:
            log.warning("Realtime STT failed: %s", exc)
            await self._send_error(f"STT transcription failed: {exc}", error_type="stt_error")
            return ""

        await self._send_event(
            "conversation.item.input_audio_transcription.completed",
            item_id=item_id,
            transcript=transcript,
        )
        if transcript:
            self._history.append({"role": "user", "content": transcript})
            if len(self._history) > MAX_HISTORY_MESSAGES:
                del self._history[:-MAX_HISTORY_MESSAGES]
            if trigger_response:
                await self._start_response()
        return transcript

    async def _handle_session_update(self, event: dict[str, Any]) -> None:
        raw_sess = event.get("session")
        sess: dict[str, Any] = raw_sess if isinstance(raw_sess, dict) else event
        raw_voice = sess.get("voice")
        if isinstance(raw_voice, str) and raw_voice.strip():
            self.voice = raw_voice.strip()
        raw_lang = sess.get("language")
        if isinstance(raw_lang, str) and raw_lang.strip():
            low = raw_lang.strip().lower()
            if low in ("en", "de", "auto"):
                self.language = low
        raw_instr = sess.get("instructions")
        if isinstance(raw_instr, str):
            self.instructions = raw_instr.strip() or load_default_voice_instructions()
        raw_model = sess.get("model")
        if isinstance(raw_model, str) and raw_model.strip():
            self.model = raw_model.strip()

        if "turn_detection" in sess:
            td = sess["turn_detection"]
            if td is None:
                self.server_vad_enabled = False
            elif isinstance(td, dict):
                self.server_vad_enabled = True
                self._vad.update_config(
                    threshold=td.get("threshold"),
                    silence_ms=td.get("silence_duration_ms") or td.get("silence_ms"),
                )
        raw_thr = sess.get("vad_threshold")
        if raw_thr is not None:
            self._vad.update_config(threshold=float(raw_thr))
        raw_sil = sess.get("silence_ms")
        if raw_sil is not None:
            self._vad.update_config(silence_ms=int(raw_sil))

        await self._send_event("session.updated", session=self._session_payload())

    async def _handle_audio_append(self, event: dict[str, Any]) -> None:
        raw_b64 = event.get("audio")
        if not isinstance(raw_b64, str) or not raw_b64:
            await self._send_error("input_audio_buffer.append requires non-empty base64 'audio'")
            return
        max_frame_bytes = min(512 * 1024, MAX_INPUT_AUDIO_BYTES)
        max_b64_chars = ((max_frame_bytes + 2) // 3) * 4 + 4
        if len(raw_b64) > max_b64_chars:
            await self._send_error(f"Audio frame exceeds per-frame limit ({max_frame_bytes} bytes)")
            return
        try:
            pcm_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception:
            await self._send_error("Invalid base64 payload in input_audio_buffer.append")
            return
        if len(pcm_bytes) > max_frame_bytes:
            await self._send_error(f"Audio frame exceeds per-frame limit ({max_frame_bytes} bytes)")
            return

        if len(self._input_audio) + len(pcm_bytes) > MAX_INPUT_AUDIO_BYTES:
            keep = max(0, MAX_INPUT_AUDIO_BYTES - len(pcm_bytes))
            self._input_audio = self._input_audio[-keep:] if keep else bytearray()
        self._input_audio.extend(pcm_bytes)

        if not self.server_vad_enabled:
            return

        vad_events = self._vad.feed_pcm16(pcm_bytes)
        for ev_name, audio_ms, segment in vad_events:
            if ev_name == "speech_started":
                # Instant barge-in: cancel active assistant speech immediately
                await self._cancel_active_response(emit_done=True)
                await self._send_event(
                    "input_audio_buffer.speech_started",
                    audio_start_ms=audio_ms,
                )
            elif ev_name == "speech_stopped":
                await self._send_event(
                    "input_audio_buffer.speech_stopped",
                    audio_end_ms=audio_ms,
                )
                self._input_audio.clear()
                await self._commit_audio_segment(segment, trigger_response=True)

    async def _handle_audio_commit(self, event: dict[str, Any]) -> None:
        pcm_bytes = bytes(self._input_audio)
        self._input_audio.clear()
        self._vad.reset_state()
        if not pcm_bytes:
            await self._send_error("Cannot commit empty input audio buffer")
            return
        trigger = bool(event.get("create_response", False))
        await self._commit_audio_segment(pcm_bytes, trigger_response=trigger)

    async def _handle_audio_clear(self) -> None:
        self._input_audio.clear()
        self._vad.reset_state()
        await self._send_event("input_audio_buffer.cleared")

    async def _handle_response_create(self, event: dict[str, Any]) -> None:
        raw_opts = event.get("response")
        resp_opts: dict[str, Any] = raw_opts if isinstance(raw_opts, dict) else {}
        raw_instr = resp_opts.get("instructions")
        override_instructions = (
            raw_instr.strip() if isinstance(raw_instr, str) and raw_instr.strip() else None
        )
        # Allow direct text prompt injection for testing / text-assist in voice mode
        text_prompt = resp_opts.get("text") or event.get("text")
        if isinstance(text_prompt, str) and text_prompt.strip():
            self._history.append({"role": "user", "content": text_prompt.strip()})
            if len(self._history) > 20:
                self._history = self._history[-20:]
        elif self._input_audio:
            pcm_bytes = bytes(self._input_audio)
            self._input_audio.clear()
            self._vad.reset_state()
            await self._commit_audio_segment(pcm_bytes, trigger_response=False)

        await self._start_response(override_instructions=override_instructions)

    async def handle_event(self, event: dict[str, Any]) -> None:
        ev_type = str(event.get("type") or "").strip()
        if ev_type == "session.update":
            await self._handle_session_update(event)
        elif ev_type == "input_audio_buffer.append":
            await self._handle_audio_append(event)
        elif ev_type == "input_audio_buffer.commit":
            await self._handle_audio_commit(event)
        elif ev_type == "input_audio_buffer.clear":
            await self._handle_audio_clear()
        elif ev_type == "response.create":
            await self._handle_response_create(event)
        elif ev_type == "response.cancel":
            await self._cancel_active_response(emit_done=True)
        else:
            await self._send_error(f"Unsupported realtime event type: {ev_type!r}")

    async def run(self) -> None:
        """Accept validated WebSocket and process OpenAI-Realtime events until disconnect."""
        await self._ws.accept()
        await self._send_event("session.created", session=self._session_payload())
        try:
            while True:
                raw_text = await self._ws.receive_text()
                try:
                    parsed = json.loads(raw_text)
                except json.JSONDecodeError:
                    await self._send_error("Invalid JSON frame")
                    continue
                if not isinstance(parsed, dict):
                    await self._send_error("Realtime event frame must be a JSON object")
                    continue
                await self.handle_event(parsed)
        except WebSocketDisconnect:
            pass
        finally:
            self._closed = True
            await self._cancel_active_response(emit_done=False)
            if self._owns_client:
                await self._http.aclose()


async def handle_realtime_websocket(
    websocket: WebSocket,
    config: RealtimeVoiceConfig,
    *,
    http_client: httpx.AsyncClient | None = None,
    vad_factory: Callable[..., VoiceActivityDetector] | None = None,
) -> None:
    """Validate loopback + CSWSH Origin BEFORE accept, then run a ``RealtimeVoiceSession``."""
    client_host = websocket.client.host if websocket.client is not None else None
    origin = websocket.headers.get("origin")
    ok, reason = validate_realtime_ws_connection(client_host, origin)
    if not ok:
        log.warning("Rejected /v1/realtime WebSocket handshake: %s", reason)
        await websocket.close(code=1008)
        return

    session = RealtimeVoiceSession(
        websocket,
        config,
        http_client=http_client,
        vad_factory=vad_factory,
    )
    await session.run()
