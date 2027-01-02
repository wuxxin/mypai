#!/usr/bin/env python3
"""iGPU vs CPU ONNXRuntime audio benchmark for sherpa-onnx STT & kokoro-onnx TTS.

Measures latency (mean / p50 / min / max ms) and Real-Time Factor (RTF) for:
- STT: ``sherpa-onnx`` NeMo Parakeet-TDT-0.6B-v3
- TTS: ``kokoro-onnx``

Probes ONNXRuntime Execution Providers dynamically (CPU, ROCm, MIGraphX, Vulkan)
and marks unavailable providers as ``skipped`` cleanly. Supports ``--mock`` /
``--dry-run`` for offline CI verification and outputs both structured JSON and a
Markdown comparison table.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import statistics
import struct
import time
import wave
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_STT_MODEL_DIR = Path(
    "/data/public/machine-learning/models/speech-to-text/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8"
)
DEFAULT_TTS_MODEL_DIR = Path("/data/public/machine-learning/models/text-to-speech/kokoro-onnx")
DEFAULT_TTS_TEXT = (
    "Good morning. The local inference stack is online and ready for realtime voice tests."
)
DEFAULT_PROVIDERS: tuple[str, ...] = ("cpu", "rocm", "migraphx", "vulkan")

PROVIDER_TO_ORT_EP: dict[str, str] = {
    "cpu": "CPUExecutionProvider",
    "rocm": "ROCMExecutionProvider",
    "migraphx": "MIGraphXExecutionProvider",
    "vulkan": "VulkanExecutionProvider",
    "cuda": "CUDAExecutionProvider",
}

PROVIDER_TO_SHERPA: dict[str, str] = {
    "cpu": "cpu",
    "rocm": "rocm",
    "migraphx": "migraphx",
    "vulkan": "vulkan",
    "cuda": "cuda",
}


@dataclass(slots=True)
class ProviderBenchmarkResult:
    task: str  # "stt" | "tts"
    engine: str  # "sherpa-onnx" | "kokoro-onnx"
    provider: str
    ort_ep: str
    status: str  # "ok" | "skipped" | "error"
    runs: int = 0
    warmup: int = 0
    audio_duration_s: float = 0.0
    load_ms: float | None = None
    mean_ms: float | None = None
    p50_ms: float | None = None
    min_ms: float | None = None
    max_ms: float | None = None
    rtf: float | None = None
    sample_output_preview: str = ""
    reason: str = ""
    latencies_ms: list[float] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def generate_synthetic_wav_samples(
    duration_s: float = 5.0,
    sample_rate: int = 16000,
) -> tuple[bytes, float]:
    """Generate a deterministic mono 16-bit PCM WAV buffer with speech-band modulation."""
    n_samples = max(1, int(round(duration_s * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            env = 0.35 * (0.5 + 0.5 * math.sin(2.0 * math.pi * 2.5 * t))
            sample = env * (
                0.6 * math.sin(2.0 * math.pi * 220.0 * t)
                + 0.4 * math.sin(2.0 * math.pi * 440.0 * t)
            )
            val = max(-32767, min(32767, int(sample * 32767.0)))
            frames.extend(struct.pack("<h", val))
        wf.writeframes(bytes(frames))
    return buf.getvalue(), n_samples / float(sample_rate)


def load_wav_float32(
    audio_path: Path | None, *, fallback_duration_s: float = 5.0
) -> tuple[list[float], int, float]:
    """Read a WAV file into normalized float32 samples or synthesize a deterministic clip."""
    if audio_path is not None and audio_path.is_file():
        raw_bytes = audio_path.read_bytes()
    else:
        raw_bytes, _ = generate_synthetic_wav_samples(duration_s=fallback_duration_s)

    with wave.open(io.BytesIO(raw_bytes), "rb") as wf:
        sr = wf.getframerate()
        n_channels = wf.getnchannels()
        sampwidth = wf.getsampwidth()
        n_frames = wf.getnframes()
        raw = wf.readframes(n_frames)

    if sampwidth != 2:
        raise ValueError(f"Expected 16-bit PCM WAV, got {sampwidth * 8}-bit")
    total_ints = len(raw) // 2
    ints = struct.unpack(f"<{total_ints}h", raw)
    if n_channels > 1:
        mono = [
            sum(ints[i : i + n_channels]) / float(n_channels * 32768.0)
            for i in range(0, total_ints, n_channels)
        ]
    else:
        mono = [x / 32768.0 for x in ints]
    return mono, sr, len(mono) / float(sr)


def detect_available_ort_providers() -> list[str]:
    """Return available ONNXRuntime execution providers (empty list if onnxruntime absent)."""
    try:
        import onnxruntime as ort  # type: ignore[import-untyped]

        return list(ort.get_available_providers())
    except Exception:
        return []


def summarize_latencies(
    latencies_ms: list[float],
    audio_duration_s: float,
) -> tuple[float, float, float, float, float | None]:
    """Return ``(mean_ms, p50_ms, min_ms, max_ms, rtf)`` rounded cleanly."""
    if not latencies_ms:
        return 0.0, 0.0, 0.0, 0.0, None
    mean_ms = round(statistics.mean(latencies_ms), 2)
    p50_ms = round(statistics.median(latencies_ms), 2)
    min_ms = round(min(latencies_ms), 2)
    max_ms = round(max(latencies_ms), 2)
    rtf = round((mean_ms / 1000.0) / audio_duration_s, 4) if audio_duration_s > 0.0 else None
    return mean_ms, p50_ms, min_ms, max_ms, rtf


def _resolve_sherpa_files(model_dir: Path) -> dict[str, Path]:
    if not model_dir.is_dir():
        raise FileNotFoundError(f"STT model directory not found: {model_dir}")
    files: dict[str, Path] = {}
    for key, patterns in (
        ("encoder", ("encoder.int8.onnx", "encoder.onnx", "*encoder*.onnx")),
        ("decoder", ("decoder.int8.onnx", "decoder.onnx", "*decoder*.onnx")),
        ("joiner", ("joiner.int8.onnx", "joiner.onnx", "*joiner*.onnx")),
        ("tokens", ("tokens.txt", "*tokens*.txt")),
    ):
        found: Path | None = None
        for pat in patterns:
            matches = sorted(model_dir.glob(pat))
            if matches:
                found = matches[0]
                break
        if found is None:
            raise FileNotFoundError(f"Missing {key} model file in {model_dir}")
        files[key] = found
    return files


def benchmark_stt_provider(
    provider: str,
    *,
    model_dir: Path,
    samples: list[float],
    sample_rate: int,
    audio_duration_s: float,
    runs: int,
    warmup: int,
    threads: int,
    available_eps: list[str],
    mock: bool = False,
) -> ProviderBenchmarkResult:
    ort_ep = PROVIDER_TO_ORT_EP.get(provider, provider)
    if mock:
        base_ms = 140.0 if provider == "cpu" else 65.0
        lats = [round(base_ms + idx * 1.5, 2) for idx in range(max(1, runs))]
        mean_ms, p50_ms, min_ms, max_ms, rtf = summarize_latencies(lats, audio_duration_s)
        return ProviderBenchmarkResult(
            task="stt",
            engine="sherpa-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="ok",
            runs=len(lats),
            warmup=warmup,
            audio_duration_s=round(audio_duration_s, 3),
            load_ms=120.0,
            mean_ms=mean_ms,
            p50_ms=p50_ms,
            min_ms=min_ms,
            max_ms=max_ms,
            rtf=rtf,
            sample_output_preview="[mock transcript]",
            latencies_ms=lats,
        )

    if provider != "cpu" and ort_ep not in available_eps:
        return ProviderBenchmarkResult(
            task="stt",
            engine="sherpa-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="skipped",
            audio_duration_s=round(audio_duration_s, 3),
            reason=f"{ort_ep} not in onnxruntime available providers ({available_eps})",
        )

    try:
        import sherpa_onnx  # type: ignore[import-untyped]
    except ImportError as exc:
        return ProviderBenchmarkResult(
            task="stt",
            engine="sherpa-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="skipped",
            audio_duration_s=round(audio_duration_s, 3),
            reason=f"sherpa_onnx not installed: {exc}",
        )

    try:
        files = _resolve_sherpa_files(model_dir)
    except FileNotFoundError as exc:
        return ProviderBenchmarkResult(
            task="stt",
            engine="sherpa-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="skipped",
            audio_duration_s=round(audio_duration_s, 3),
            reason=str(exc),
        )

    sherpa_provider = PROVIDER_TO_SHERPA.get(provider, provider)
    try:
        t_load = time.perf_counter()
        recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(files["encoder"]),
            decoder=str(files["decoder"]),
            joiner=str(files["joiner"]),
            tokens=str(files["tokens"]),
            num_threads=threads,
            provider=sherpa_provider,
            model_type="nemo_transducer",
        )
        load_ms = round((time.perf_counter() - t_load) * 1000.0, 2)

        def _once() -> str:
            stream = recognizer.create_stream()
            stream.accept_waveform(sample_rate, samples)
            recognizer.decode_stream(stream)
            return str(stream.result.text).strip()

        for _ in range(max(0, warmup)):
            _once()

        lats: list[float] = []
        preview = ""
        for _ in range(max(1, runs)):
            t0 = time.perf_counter()
            preview = _once()
            lats.append(round((time.perf_counter() - t0) * 1000.0, 2))

        mean_ms, p50_ms, min_ms, max_ms, rtf = summarize_latencies(lats, audio_duration_s)
        return ProviderBenchmarkResult(
            task="stt",
            engine="sherpa-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="ok",
            runs=len(lats),
            warmup=warmup,
            audio_duration_s=round(audio_duration_s, 3),
            load_ms=load_ms,
            mean_ms=mean_ms,
            p50_ms=p50_ms,
            min_ms=min_ms,
            max_ms=max_ms,
            rtf=rtf,
            sample_output_preview=preview[:120],
            latencies_ms=lats,
        )
    except Exception as exc:
        return ProviderBenchmarkResult(
            task="stt",
            engine="sherpa-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="error",
            audio_duration_s=round(audio_duration_s, 3),
            reason=f"{type(exc).__name__}: {exc}"[:240],
        )


def benchmark_tts_provider(
    provider: str,
    *,
    model_dir: Path,
    text: str,
    voice: str,
    lang: str,
    runs: int,
    warmup: int,
    threads: int,
    available_eps: list[str],
    mock: bool = False,
) -> ProviderBenchmarkResult:
    ort_ep = PROVIDER_TO_ORT_EP.get(provider, provider)
    if mock:
        audio_dur = 4.2
        base_ms = 320.0 if provider == "cpu" else 110.0
        lats = [round(base_ms + idx * 2.0, 2) for idx in range(max(1, runs))]
        mean_ms, p50_ms, min_ms, max_ms, rtf = summarize_latencies(lats, audio_dur)
        return ProviderBenchmarkResult(
            task="tts",
            engine="kokoro-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="ok",
            runs=len(lats),
            warmup=warmup,
            audio_duration_s=audio_dur,
            load_ms=210.0,
            mean_ms=mean_ms,
            p50_ms=p50_ms,
            min_ms=min_ms,
            max_ms=max_ms,
            rtf=rtf,
            sample_output_preview=f"voice={voice} lang={lang}",
            latencies_ms=lats,
        )

    if provider != "cpu" and ort_ep not in available_eps:
        return ProviderBenchmarkResult(
            task="tts",
            engine="kokoro-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="skipped",
            reason=f"{ort_ep} not in onnxruntime available providers ({available_eps})",
        )

    try:
        import onnxruntime as ort  # type: ignore[import-untyped]
        from kokoro_onnx import Kokoro  # type: ignore[import-untyped]  # ty: ignore[import-not-found]
    except ImportError as exc:
        return ProviderBenchmarkResult(
            task="tts",
            engine="kokoro-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="skipped",
            reason=f"kokoro_onnx/onnxruntime not installed: {exc}",
        )

    model_onnx = model_dir / "kokoro-v1.0.onnx"
    voices_bin = model_dir / "voices-v1.0.bin"
    if not model_onnx.is_file() or not voices_bin.is_file():
        return ProviderBenchmarkResult(
            task="tts",
            engine="kokoro-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="skipped",
            reason=f"Missing kokoro-v1.0.onnx or voices-v1.0.bin in {model_dir}",
        )

    try:
        t_load = time.perf_counter()
        sess_opts = ort.SessionOptions()
        sess_opts.intra_op_num_threads = threads
        providers = (
            [ort_ep] if ort_ep == "CPUExecutionProvider" else [ort_ep, "CPUExecutionProvider"]
        )
        session = ort.InferenceSession(str(model_onnx), sess_options=sess_opts, providers=providers)
        kokoro = Kokoro.from_session(session, str(voices_bin))
        load_ms = round((time.perf_counter() - t_load) * 1000.0, 2)

        audio_dur = 0.0
        for _ in range(max(0, warmup)):
            wav, sr = kokoro.create(text, voice=voice, speed=1.0, lang=lang)
            audio_dur = len(wav) / float(sr) if sr else 0.0

        lats: list[float] = []
        for _ in range(max(1, runs)):
            t0 = time.perf_counter()
            wav, sr = kokoro.create(text, voice=voice, speed=1.0, lang=lang)
            lats.append(round((time.perf_counter() - t0) * 1000.0, 2))
            audio_dur = len(wav) / float(sr) if sr else audio_dur

        mean_ms, p50_ms, min_ms, max_ms, rtf = summarize_latencies(lats, audio_dur)
        return ProviderBenchmarkResult(
            task="tts",
            engine="kokoro-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="ok",
            runs=len(lats),
            warmup=warmup,
            audio_duration_s=round(audio_dur, 3),
            load_ms=load_ms,
            mean_ms=mean_ms,
            p50_ms=p50_ms,
            min_ms=min_ms,
            max_ms=max_ms,
            rtf=rtf,
            sample_output_preview=f"voice={voice} lang={lang} dur={audio_dur:.2f}s",
            latencies_ms=lats,
        )
    except Exception as exc:
        return ProviderBenchmarkResult(
            task="tts",
            engine="kokoro-onnx",
            provider=provider,
            ort_ep=ort_ep,
            status="error",
            reason=f"{type(exc).__name__}: {exc}"[:240],
        )


def render_markdown_table(report: dict[str, Any]) -> str:
    """Render benchmark report as a clean GitHub-Flavored Markdown table."""
    lines = [
        "# iGPU vs CPU Audio Benchmark (sherpa-onnx STT & kokoro-onnx TTS)",
        "",
        f"- **Generated:** `{report['generated_at']}`",
        f"- **Available ONNXRuntime EPs:** `{', '.join(report['available_ort_providers']) or 'none'}`",
        f"- **Mode:** `{'mock' if report.get('mock') else 'live'}`",
        "",
        "| Task | Engine | Provider | ORT EP | Status | Load (ms) | Mean (ms) | P50 (ms) | Audio (s) | RTF | Notes |",
        "| :--- | :--- | :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for row in report.get("results", []):
        load_s = f"{row['load_ms']:.1f}" if row.get("load_ms") is not None else "—"
        mean_s = f"{row['mean_ms']:.1f}" if row.get("mean_ms") is not None else "—"
        p50_s = f"{row['p50_ms']:.1f}" if row.get("p50_ms") is not None else "—"
        dur_s = f"{row['audio_duration_s']:.2f}" if row.get("audio_duration_s") else "—"
        rtf_s = f"{row['rtf']:.4f}" if row.get("rtf") is not None else "—"
        note = (row.get("reason") or row.get("sample_output_preview") or "").replace("|", "/")
        lines.append(
            f"| {row['task'].upper()} | {row['engine']} | {row['provider']} | {row['ort_ep']} "
            f"| {row['status']} | {load_s} | {mean_s} | {p50_s} | {dur_s} | {rtf_s} | {note} |"
        )
    lines.append("")
    return "\n".join(lines)


def run_benchmark(args: argparse.Namespace) -> dict[str, Any]:
    providers = [p.strip().lower() for p in args.providers.split(",") if p.strip()]
    available_eps = detect_available_ort_providers()
    audio_path = Path(args.audio).expanduser() if args.audio else None
    samples, sample_rate, audio_dur = load_wav_float32(
        audio_path, fallback_duration_s=args.duration_seconds
    )

    results: list[ProviderBenchmarkResult] = []
    if args.task in ("all", "stt"):
        for prov in providers:
            results.append(
                benchmark_stt_provider(
                    prov,
                    model_dir=Path(args.stt_model_dir).expanduser(),
                    samples=samples,
                    sample_rate=sample_rate,
                    audio_duration_s=audio_dur,
                    runs=args.runs,
                    warmup=args.warmup,
                    threads=args.threads,
                    available_eps=available_eps,
                    mock=args.mock,
                )
            )
    if args.task in ("all", "tts"):
        for prov in providers:
            results.append(
                benchmark_tts_provider(
                    prov,
                    model_dir=Path(args.tts_model_dir).expanduser(),
                    text=args.text,
                    voice=args.voice,
                    lang=args.lang,
                    runs=args.runs,
                    warmup=args.warmup,
                    threads=args.threads,
                    available_eps=available_eps,
                    mock=args.mock,
                )
            )

    return {
        "generated_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "mock": bool(args.mock),
        "available_ort_providers": available_eps,
        "providers_tested": providers,
        "runs": args.runs,
        "warmup": args.warmup,
        "threads": args.threads,
        "results": [r.to_dict() for r in results],
    }


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark sherpa-onnx STT and kokoro-onnx TTS across CPU vs iGPU ONNXRuntime EPs."
    )
    parser.add_argument(
        "--task",
        choices=("all", "stt", "tts"),
        default="all",
        help="Which audio task(s) to benchmark (default: all)",
    )
    parser.add_argument(
        "--providers",
        default=",".join(DEFAULT_PROVIDERS),
        help="Comma-separated providers to test (default: cpu,rocm,migraphx,vulkan)",
    )
    parser.add_argument("--runs", type=int, default=3, help="Measured iterations per provider")
    parser.add_argument("--warmup", type=int, default=1, help="Warmup iterations per provider")
    parser.add_argument("--threads", type=int, default=6, help="CPU thread count")
    parser.add_argument("--audio", default=None, help="Optional 16-bit PCM WAV file for STT")
    parser.add_argument(
        "--duration-seconds",
        type=float,
        default=5.0,
        help="Synthetic WAV duration when --audio is omitted (default: 5.0s)",
    )
    parser.add_argument("--text", default=DEFAULT_TTS_TEXT, help="Prompt text for TTS")
    parser.add_argument("--voice", default="af_heart", help="Kokoro voice ID (default: af_heart)")
    parser.add_argument("--lang", default="en-us", help="Kokoro language code (default: en-us)")
    parser.add_argument(
        "--stt-model-dir",
        default=str(DEFAULT_STT_MODEL_DIR),
        help="Path to sherpa-onnx parakeet-tdt-0.6b-v3 model dir",
    )
    parser.add_argument(
        "--tts-model-dir",
        default=str(DEFAULT_TTS_MODEL_DIR),
        help="Path to kokoro-onnx model dir",
    )
    parser.add_argument(
        "--mock",
        "--dry-run",
        dest="mock",
        action="store_true",
        help="Run deterministic synthetic mock timings (no model weights required)",
    )
    parser.add_argument("--json-out", default=None, help="Optional path to write JSON report")
    parser.add_argument("--md-out", default=None, help="Optional path to write Markdown table")
    parser.add_argument(
        "--format",
        choices=("both", "json", "markdown"),
        default="both",
        help="Stdout output format (default: both)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    report = run_benchmark(args)
    md = render_markdown_table(report)
    raw_json = json.dumps(report, indent=2, ensure_ascii=False)

    if args.json_out:
        p = Path(args.json_out).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(raw_json + "\n", encoding="utf-8")
    if args.md_out:
        p = Path(args.md_out).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(md, encoding="utf-8")

    if args.format == "json":
        print(raw_json)
    elif args.format == "markdown":
        print(md)
    else:
        print(md)
        print("```json")
        print(raw_json)
        print("```")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
