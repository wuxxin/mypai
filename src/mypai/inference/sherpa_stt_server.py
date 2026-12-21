#!/usr/bin/env python3
"""CPU-only OpenAI-compatible Speech-to-Text server backed by sherpa-onnx.

Serves NVIDIA Parakeet-TDT-0.6B-v3 (INT8 ONNX) or compatible NeMo transducer
models strictly on CPU via ``sherpa_onnx.OfflineRecognizer`` (``provider="cpu"``).

Usage:
1. OpenAI-compatible HTTP server mode:
     sherpa-stt-ctl --server --host 127.0.0.1 --port 20090

2. One-shot CLI transcription:
     sherpa-stt-ctl /path/to/audio.wav

3. Dependency diagnostics:
     sherpa-stt-ctl --check-deps
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import wave
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import numpy as np
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, Response
from starlette.routing import Route

logger = logging.getLogger("sherpa-stt-ctl")

DEFAULT_MODELS_DIR = os.environ.get("LOCAL_MODELS_DIR", "/data/public/machine-learning/models")
DEFAULT_STT_MODEL_DIR = os.environ.get(
    "LSTT_MODEL_DIR",
    os.path.join(
        DEFAULT_MODELS_DIR,
        "speech-to-text",
        "sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8",
    ),
)
DEFAULT_MODEL_ALIAS = "parakeet-tdt-0.6b-v3"
DEFAULT_MODEL_TYPE = "nemo_transducer"
DEFAULT_TARGET_SAMPLE_RATE = 16000
DEFAULT_MAX_CHUNK_SECONDS = 30.0
DEFAULT_CHUNK_SEARCH_WINDOW_SECONDS = 5.0
MAX_UPLOAD_BYTES = 100 * 1024 * 1024  # 100 MiB safety guard
ALLOWED_RESPONSE_FORMATS = frozenset({"json", "verbose_json", "text", "srt", "vtt"})

ARCH_DEPS: dict[str, tuple[str, str, str]] = {
    "numpy": ("python-numpy", "pacman", "Vector / waveform operations"),
    "sherpa_onnx": ("python-sherpa-onnx", "pacman", "CPU ONNX ASR runtime"),
    "starlette": ("python-starlette", "pacman", "ASGI HTTP framework"),
    "uvicorn": ("python-uvicorn", "pacman", "ASGI production server"),
    "multipart": ("python-multipart", "pacman", "Multipart form-data upload parsing"),
    "soundfile": ("python-soundfile", "pacman", "In-process WAV/FLAC/OGG audio decoding"),
}


class AudioDecodeError(ValueError):
    """Raised when uploaded audio bytes cannot be decoded into mono PCM samples."""


@dataclass(frozen=True)
class TranscriptSegment:
    """Single timestamped transcription segment."""

    id: int
    start: float
    end: float
    text: str


@dataclass(frozen=True)
class TranscriptionOutput:
    """Structured transcription result returned by an STT engine."""

    text: str
    duration: float
    language: str
    segments: list[TranscriptSegment] = field(default_factory=list)


@runtime_checkable
class SttEngine(Protocol):
    """Protocol implemented by SherpaSttEngine and test doubles."""

    model_dir: str
    model_alias: str
    num_threads: int
    max_chunk_seconds: float

    def transcribe(
        self,
        samples: np.ndarray,
        sample_rate: int,
        *,
        language: str | None = None,
    ) -> TranscriptionOutput: ...


def check_and_print_deps() -> int:
    """Print dependency status for Arch Linux / Manjaro and return exit code."""
    missing: list[str] = []
    print("Sherpa-ONNX STT Dependency Status")
    for mod, (pkg, mgr, desc) in ARCH_DEPS.items():
        try:
            __import__(mod)
            status = "Installed"
        except ImportError:
            status = "MISSING"
            missing.append(pkg)
        print(f"  {mod:<16} {status:<10} {pkg:<22} ({mgr}) - {desc}")

    ffmpeg_path = shutil.which("ffmpeg")
    print(
        f"  {'ffmpeg':<16} {'Installed' if ffmpeg_path else 'MISSING':<10} "
        f"{'ffmpeg':<22} (pacman) - Universal audio transcoding"
    )
    if not ffmpeg_path:
        missing.append("ffmpeg")

    if missing:
        print(f"\nInstall missing packages: sudo pacman -S {' '.join(missing)}")
        return 1
    print("\nAll required dependencies are installed.")
    return 0


def resolve_transducer_files(model_dir: str | Path) -> dict[str, Path]:
    """Locate encoder, decoder, joiner, and tokens files inside a sherpa-onnx model directory."""
    root = Path(model_dir)
    if not root.is_dir():
        raise FileNotFoundError(f"STT model directory not found: {root}")

    candidates: dict[str, tuple[str, ...]] = {
        "encoder": ("encoder.int8.onnx", "encoder.onnx"),
        "decoder": ("decoder.int8.onnx", "decoder.onnx"),
        "joiner": ("joiner.int8.onnx", "joiner.onnx"),
        "tokens": ("tokens.txt",),
    }

    resolved: dict[str, Path] = {}
    missing: list[str] = []
    for role, names in candidates.items():
        found = next((root / name for name in names if (root / name).is_file()), None)
        if found is None:
            missing.append(f"{role} ({' or '.join(names)})")
        else:
            resolved[role] = found

    if missing:
        raise FileNotFoundError(
            f"Missing required sherpa-onnx model files in {root}: {', '.join(missing)}"
        )
    return resolved


def _to_mono_float32(samples: np.ndarray) -> np.ndarray:
    """Normalize arbitrary PCM array to contiguous 1-D float32 mono."""
    arr = np.asarray(samples, dtype=np.float32)
    if arr.ndim == 2:
        arr = arr.mean(axis=1, dtype=np.float32)
    elif arr.ndim > 2:
        arr = arr.reshape(arr.shape[0], -1).mean(axis=1, dtype=np.float32)
    return np.ascontiguousarray(arr, dtype=np.float32)


def _decode_wav_stdlib(data: bytes) -> tuple[np.ndarray, int]:
    """Decode uncompressed PCM WAV using Python's standard ``wave`` module."""
    with wave.open(io.BytesIO(data), "rb") as wf:
        channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        sample_rate = wf.getframerate()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)

    if sample_rate <= 0 or channels <= 0:
        raise AudioDecodeError("Invalid WAV header parameters")

    if sampwidth == 1:
        pcm = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) / 128.0
    elif sampwidth == 2:
        pcm = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    elif sampwidth == 3:
        raw_u8 = np.frombuffer(raw, dtype=np.uint8).reshape(-1, 3)
        raw_i32 = (
            raw_u8[:, 0].astype(np.int32)
            | (raw_u8[:, 1].astype(np.int32) << 8)
            | (raw_u8[:, 2].astype(np.int32) << 16)
        )
        raw_i32 = np.where(raw_i32 >= 0x800000, raw_i32 - 0x1000000, raw_i32)
        pcm = raw_i32.astype(np.float32) / 8388608.0
    elif sampwidth == 4:
        pcm = np.frombuffer(raw, dtype="<i4").astype(np.float32) / 2147483648.0
    else:
        raise AudioDecodeError(f"Unsupported WAV sample width: {sampwidth} bytes")

    if channels > 1:
        pcm = pcm.reshape(-1, channels)
    return _to_mono_float32(pcm), int(sample_rate)


def _decode_with_soundfile(data: bytes) -> tuple[np.ndarray, int]:
    """Decode WAV/FLAC/OGG/Opus in-process via ``soundfile`` (libsndfile)."""
    import soundfile as sf  # type: ignore[import-untyped]  # ty: ignore[import-not-found]

    samples, sample_rate = sf.read(io.BytesIO(data), dtype="float32", always_2d=False)
    return _to_mono_float32(samples), int(sample_rate)


def _decode_with_ffmpeg(
    data: bytes,
    filename: str = "audio.bin",
    target_sample_rate: int = DEFAULT_TARGET_SAMPLE_RATE,
) -> tuple[np.ndarray, int]:
    """Decode any ffmpeg-supported container/codec to mono float32 PCM."""
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise AudioDecodeError("ffmpeg is not installed and in-process decoding failed")

    suffix = Path(filename).suffix if filename else ".bin"
    if not suffix or len(suffix) > 10 or any(c in suffix for c in ("/", "\\", "\x00")):
        suffix = ".bin"

    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="sherpa_stt_", suffix=suffix, delete=False) as tf:
            tf.write(data)
            tmp_path = tf.name

        proc = subprocess.run(
            [
                ffmpeg_bin,
                "-v",
                "error",
                "-nostdin",
                "-i",
                tmp_path,
                "-ar",
                str(target_sample_rate),
                "-ac",
                "1",
                "-f",
                "f32le",
                "pipe:1",
            ],
            capture_output=True,
            check=False,
            timeout=120,
        )
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise AudioDecodeError(f"ffmpeg failed to decode audio: {err or proc.returncode}")
        samples = np.frombuffer(proc.stdout, dtype="<f4").copy()
        return _to_mono_float32(samples), target_sample_rate
    except subprocess.TimeoutExpired as exc:
        raise AudioDecodeError("ffmpeg audio decoding timed out") from exc
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def decode_audio_bytes(
    data: bytes,
    filename: str = "audio.wav",
    *,
    target_sample_rate: int = DEFAULT_TARGET_SAMPLE_RATE,
) -> tuple[np.ndarray, int]:
    """Decode arbitrary uploaded audio bytes into mono float32 samples and sample rate."""
    if not data:
        raise AudioDecodeError("Audio payload is empty")

    # Fast zero-subprocess path for standard PCM WAV.
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        try:
            samples, sr = _decode_wav_stdlib(data)
            if samples.size > 0:
                return samples, sr
        except Exception:
            pass

    # Fast in-process path via libsndfile (WAV/FLAC/OGG/Opus).
    try:
        samples, sr = _decode_with_soundfile(data)
        if samples.size > 0:
            return samples, sr
    except Exception:
        pass

    # Universal fallback via ffmpeg (MP3, M4A, AAC, MP4, WebM, AMR, etc.).
    samples, sr = _decode_with_ffmpeg(
        data,
        filename=filename,
        target_sample_rate=target_sample_rate,
    )
    if samples.size == 0:
        raise AudioDecodeError("Decoded audio contains zero samples")
    return samples, sr


def chunk_audio(
    samples: np.ndarray,
    sample_rate: int,
    *,
    max_chunk_seconds: float = DEFAULT_MAX_CHUNK_SECONDS,
    search_window_seconds: float = DEFAULT_CHUNK_SEARCH_WINDOW_SECONDS,
) -> list[tuple[float, np.ndarray]]:
    """Split long audio at low-energy boundaries to avoid Conformer attention limits.

    NeMo Parakeet-TDT Conformer models have a finite encoder sequence limit (~400s)
    and quadratic self-attention memory growth. Splitting recordings longer than
    ``max_chunk_seconds`` at the quietest 50 ms frame inside the trailing search
    window preserves word boundaries while keeping memory and latency linear.
    """
    if sample_rate <= 0:
        raise ValueError(f"sample_rate must be positive, got {sample_rate}")
    total = int(samples.size)
    if total == 0:
        return []
    max_samples = int(max_chunk_seconds * sample_rate)
    if max_samples <= 0 or total <= max_samples:
        return [(0.0, samples)]

    window_samples = min(int(search_window_seconds * sample_rate), max_samples // 2)
    frame_samples = max(1, int(0.05 * sample_rate))  # 50 ms RMS window

    chunks: list[tuple[float, np.ndarray]] = []
    pos = 0
    while pos < total:
        end = min(pos + max_samples, total)
        if end < total and window_samples >= frame_samples:
            search_start = max(pos + frame_samples, end - window_samples)
            region = samples[search_start:end]
            n_frames = len(region) // frame_samples
            if n_frames > 0:
                trimmed = region[: n_frames * frame_samples].reshape(n_frames, frame_samples)
                energies = np.mean(trimmed * trimmed, axis=1)
                min_idx = int(np.argmin(energies))
                split_point = search_start + min_idx * frame_samples + (frame_samples // 2)
                if split_point > pos:
                    end = split_point

        chunks.append((pos / float(sample_rate), samples[pos:end]))
        pos = end

    return chunks


class SherpaSttEngine:
    """CPU-only sherpa-onnx OfflineRecognizer wrapper for NeMo transducer ASR."""

    def __init__(
        self,
        model_dir: str | Path = DEFAULT_STT_MODEL_DIR,
        *,
        num_threads: int = 6,
        model_type: str = DEFAULT_MODEL_TYPE,
        model_alias: str = DEFAULT_MODEL_ALIAS,
        max_chunk_seconds: float = DEFAULT_MAX_CHUNK_SECONDS,
        recognizer: Any | None = None,
    ) -> None:
        self.model_dir = str(model_dir)
        self.num_threads = max(1, int(num_threads))
        self.model_type = model_type
        self.model_alias = model_alias
        self.max_chunk_seconds = float(max_chunk_seconds)
        self._lock = threading.Lock()

        if recognizer is not None:
            self._recognizer = recognizer
            return

        files = resolve_transducer_files(self.model_dir)
        try:
            import sherpa_onnx  # type: ignore[import-untyped]  # ty: ignore[import-not-found]
        except ImportError as exc:
            raise RuntimeError(
                "Missing 'sherpa_onnx' Python bindings (Arch package: python-sherpa-onnx)"
            ) from exc

        t0 = time.perf_counter()
        logger.info(
            "Loading sherpa-onnx CPU transducer model from %s (threads=%d, type=%s)...",
            self.model_dir,
            self.num_threads,
            self.model_type,
        )
        self._recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(files["encoder"]),
            decoder=str(files["decoder"]),
            joiner=str(files["joiner"]),
            tokens=str(files["tokens"]),
            num_threads=self.num_threads,
            sample_rate=DEFAULT_TARGET_SAMPLE_RATE,
            feature_dim=80,
            decoding_method="greedy_search",
            provider="cpu",
            model_type=self.model_type,
        )
        logger.info("Loaded sherpa-onnx model in %.2fs (provider=cpu)", time.perf_counter() - t0)

    def _decode_chunk(self, samples: np.ndarray, sample_rate: int) -> str:
        stream = self._recognizer.create_stream()
        stream.accept_waveform(int(sample_rate), samples)
        self._recognizer.decode_stream(stream)
        result = getattr(stream, "result", None)
        text = getattr(result, "text", "") if result is not None else ""
        return str(text).strip()

    def transcribe(
        self,
        samples: np.ndarray,
        sample_rate: int,
        *,
        language: str | None = None,
    ) -> TranscriptionOutput:
        """Transcribe mono float32 audio samples strictly on CPU."""
        mono = _to_mono_float32(samples)
        duration = float(mono.size) / float(sample_rate) if sample_rate > 0 else 0.0
        if mono.size == 0:
            return TranscriptionOutput(
                text="",
                duration=0.0,
                language=_normalize_language(language),
                segments=[],
            )

        chunks = chunk_audio(
            mono,
            sample_rate,
            max_chunk_seconds=self.max_chunk_seconds,
        )

        segments: list[TranscriptSegment] = []
        texts: list[str] = []
        with self._lock:
            for idx, (offset_sec, chunk) in enumerate(chunks):
                chunk_text = self._decode_chunk(chunk, sample_rate)
                chunk_end = offset_sec + (float(chunk.size) / float(sample_rate))
                if chunk_text:
                    texts.append(chunk_text)
                    segments.append(
                        TranscriptSegment(
                            id=idx,
                            start=round(offset_sec, 3),
                            end=round(chunk_end, 3),
                            text=chunk_text,
                        )
                    )

        full_text = " ".join(texts).strip()
        return TranscriptionOutput(
            text=full_text,
            duration=round(duration, 3),
            language=_normalize_language(language),
            segments=segments,
        )


def _normalize_language(language: str | None) -> str:
    if not language:
        return "auto"
    cleaned = language.strip().lower()
    return cleaned or "auto"


def _format_timestamp_srt(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _format_timestamp_vtt(seconds: float) -> str:
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def format_srt(output: TranscriptionOutput) -> str:
    """Format transcription output as SubRip (.srt)."""
    segs = output.segments
    if not segs and output.text:
        segs = [TranscriptSegment(id=0, start=0.0, end=output.duration, text=output.text)]
    blocks: list[str] = []
    for idx, seg in enumerate(segs, start=1):
        blocks.append(
            f"{idx}\n"
            f"{_format_timestamp_srt(seg.start)} --> {_format_timestamp_srt(seg.end)}\n"
            f"{seg.text}\n"
        )
    return "\n".join(blocks)


def format_vtt(output: TranscriptionOutput) -> str:
    """Format transcription output as WebVTT (.vtt)."""
    segs = output.segments
    if not segs and output.text:
        segs = [TranscriptSegment(id=0, start=0.0, end=output.duration, text=output.text)]
    blocks = ["WEBVTT\n"]
    for seg in segs:
        blocks.append(
            f"{_format_timestamp_vtt(seg.start)} --> {_format_timestamp_vtt(seg.end)}\n{seg.text}\n"
        )
    return "\n".join(blocks)


def create_app(engine: SttEngine) -> Starlette:
    """Create the OpenAI-compatible Starlette HTTP application."""

    async def health(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "status": "ok",
                "engine": "sherpa-onnx",
                "provider": "cpu",
                "model": engine.model_alias,
                "model_dir": engine.model_dir,
                "num_threads": engine.num_threads,
                "max_chunk_seconds": engine.max_chunk_seconds,
            }
        )

    async def list_models(_request: Request) -> JSONResponse:
        now = int(time.time())
        model_ids: list[str] = []
        for mid in (engine.model_alias, "parakeet-tdt-v3", "whisper-1"):
            if mid and mid not in model_ids:
                model_ids.append(mid)
        return JSONResponse(
            {
                "object": "list",
                "data": [
                    {
                        "id": mid,
                        "object": "model",
                        "created": now,
                        "owned_by": "sherpa-onnx",
                    }
                    for mid in model_ids
                ],
            }
        )

    async def transcriptions(request: Request) -> Response:
        try:
            form = await request.form()
        except Exception as exc:
            return JSONResponse(
                {
                    "error": {
                        "message": f"Invalid multipart form-data: {exc}",
                        "type": "invalid_request_error",
                    }
                },
                status_code=400,
            )

        file_field = form.get("file")
        if file_field is None or not isinstance(file_field, UploadFile):
            return JSONResponse(
                {
                    "error": {
                        "message": "Missing required multipart field 'file'",
                        "type": "invalid_request_error",
                    }
                },
                status_code=400,
            )

        raw_fmt = form.get("response_format")
        response_format = str(raw_fmt).strip().lower() if raw_fmt is not None else "json"
        if not response_format:
            response_format = "json"
        if response_format not in ALLOWED_RESPONSE_FORMATS:
            return JSONResponse(
                {
                    "error": {
                        "message": (
                            f"Unsupported response_format '{response_format}'. "
                            f"Allowed: {sorted(ALLOWED_RESPONSE_FORMATS)}"
                        ),
                        "type": "invalid_request_error",
                    }
                },
                status_code=400,
            )

        raw_lang = form.get("language")
        language = str(raw_lang).strip() if isinstance(raw_lang, str) and raw_lang.strip() else None

        audio_bytes = await file_field.read()
        if not audio_bytes:
            return JSONResponse(
                {
                    "error": {
                        "message": "Uploaded audio file is empty",
                        "type": "invalid_request_error",
                    }
                },
                status_code=400,
            )
        if len(audio_bytes) > MAX_UPLOAD_BYTES:
            return JSONResponse(
                {
                    "error": {
                        "message": f"Uploaded audio exceeds {MAX_UPLOAD_BYTES} bytes limit",
                        "type": "invalid_request_error",
                    }
                },
                status_code=413,
            )

        filename = file_field.filename or "audio.wav"
        t0 = time.perf_counter()
        try:
            samples, sample_rate = await asyncio.to_thread(
                decode_audio_bytes, audio_bytes, filename
            )
        except AudioDecodeError as exc:
            return JSONResponse(
                {"error": {"message": str(exc), "type": "invalid_request_error"}},
                status_code=400,
            )

        try:
            result = await asyncio.to_thread(
                engine.transcribe,
                samples,
                sample_rate,
                language=language,
            )
        except Exception as exc:
            logger.exception("Transcription failed for %s", filename)
            return JSONResponse(
                {"error": {"message": f"Transcription error: {exc}", "type": "server_error"}},
                status_code=500,
            )

        wall = time.perf_counter() - t0
        rtf = wall / result.duration if result.duration > 0 else 0.0
        logger.info(
            "Transcribed %s (%.2fs audio) in %.3fs (RTF=%.4f, %.1fx RT) -> %d chars",
            filename,
            result.duration,
            wall,
            rtf,
            (1.0 / rtf) if rtf > 0 else 0.0,
            len(result.text),
        )

        if response_format == "text":
            return PlainTextResponse(result.text)
        if response_format == "srt":
            return PlainTextResponse(format_srt(result))
        if response_format == "vtt":
            return PlainTextResponse(format_vtt(result))
        if response_format == "verbose_json":
            return JSONResponse(
                {
                    "task": "transcribe",
                    "language": result.language,
                    "duration": result.duration,
                    "text": result.text,
                    "segments": [
                        {
                            "id": seg.id,
                            "start": seg.start,
                            "end": seg.end,
                            "text": seg.text,
                        }
                        for seg in result.segments
                    ],
                }
            )
        return JSONResponse({"text": result.text})

    routes = [
        Route("/health", health, methods=["GET"]),
        Route("/v1/models", list_models, methods=["GET"]),
        Route("/v1/audio/transcriptions", transcriptions, methods=["POST"]),
    ]
    return Starlette(routes=routes)


def build_arg_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for sherpa-stt-ctl."""
    parser = argparse.ArgumentParser(
        prog="sherpa-stt-ctl",
        description="CPU-only OpenAI-compatible Speech-to-Text server and CLI (sherpa-onnx)",
    )
    parser.add_argument(
        "audio_file",
        nargs="?",
        help="Optional audio file path for one-shot CLI transcription",
    )
    parser.add_argument(
        "--server",
        action="store_true",
        help="Run as OpenAI-compatible HTTP server (default when no audio_file is given)",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Host interface to bind to")
    parser.add_argument("--port", type=int, default=20090, help="Port to bind to (default: 20090)")
    parser.add_argument(
        "-m",
        "--model-dir",
        default=DEFAULT_STT_MODEL_DIR,
        help="Path to sherpa-onnx transducer model directory",
    )
    parser.add_argument(
        "--model-type",
        default=DEFAULT_MODEL_TYPE,
        help="sherpa-onnx transducer model_type (default: nemo_transducer)",
    )
    parser.add_argument(
        "--model-alias",
        default=DEFAULT_MODEL_ALIAS,
        help="Model alias reported by /health and /v1/models (default: parakeet-tdt-0.6b-v3)",
    )
    parser.add_argument(
        "-t",
        "--threads",
        type=int,
        default=6,
        help="CPU thread count for ONNX Runtime (default: 6)",
    )
    parser.add_argument(
        "--max-chunk-seconds",
        type=float,
        default=DEFAULT_MAX_CHUNK_SECONDS,
        help="Maximum single-pass audio chunk duration in seconds (default: 30.0)",
    )
    parser.add_argument(
        "--language",
        default=None,
        help="Optional language hint for one-shot CLI mode",
    )
    parser.add_argument("--log-level", default="info", help="Uvicorn/logging level")
    parser.add_argument(
        "--check-deps",
        action="store_true",
        help="Check and display Arch Linux dependency status",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for sherpa-stt-ctl."""
    parser = build_arg_parser()
    args = parser.parse_args(argv)

    if args.check_deps:
        return check_and_print_deps()

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    engine = SherpaSttEngine(
        model_dir=args.model_dir,
        num_threads=args.threads,
        model_type=args.model_type,
        model_alias=args.model_alias,
        max_chunk_seconds=args.max_chunk_seconds,
    )

    if args.audio_file and not args.server:
        audio_path = Path(args.audio_file)
        if not audio_path.is_file():
            logger.error("Audio file not found: %s", audio_path)
            return 1
        samples, sr = decode_audio_bytes(audio_path.read_bytes(), filename=audio_path.name)
        t0 = time.perf_counter()
        out = engine.transcribe(samples, sr, language=args.language)
        wall = time.perf_counter() - t0
        logger.info(
            "Transcribed %s (%.2fs) in %.3fs (%.1fx RT)",
            audio_path.name,
            out.duration,
            wall,
            (out.duration / wall) if wall > 0 else 0.0,
        )
        print(out.text)
        return 0

    import uvicorn

    app = create_app(engine)
    logger.info(
        "Starting sherpa-onnx CPU STT server on http://%s:%d (model=%s, threads=%d)...",
        args.host,
        args.port,
        args.model_alias,
        args.threads,
    )
    uvicorn.run(app, host=args.host, port=args.port, log_level=args.log_level)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
