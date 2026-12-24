#!/usr/bin/env python3
"""Reproducible German TTS benchmark: `local-router` (`tts`/Kokoro) vs Piper/Thorsten ONNX.

Evaluates German synthesis across a fixed corpus covering greetings, time/number formatting,
umlauts/eszett, prosody/questions, LifeOS conversational prompts, and bilingual tech terms:

- **TTFB / latency to first byte** (`ttfb_ms`, streaming HTTP chunks for `router-tts`, wall time
  for offline CLI/ONNX backends)
- **Total wall latency** (`total_ms`), **audio duration** (`audio_duration_s`), **RTF**
  (`total_s / audio_duration_s`), and **speedup** (`audio_duration_s / total_s`)
- **CPU time & RSS footprint** (server `/proc` `VmRSS` for localhost endpoints; child `ru_maxrss`
  delta / process RSS for offline backends)
- **WAV listening samples** written to ``--out-dir/samples/<engine>/<id>.wav`` for Wave 2 A/B review
- **Optional round-trip STT WER/CER** via ``local-router`` logical ``stt`` (``--with-stt``)

Run ``--dry-run`` for a hermetic offline smoke test with zero network, model, or subprocess access.

Examples:
    # Hermetic dry-run (CI / offline verification)
    python3 tools/benchmarks/bench_tts_de.py --dry-run --out-dir scratch/bench-tts-de

    # Live comparison: local-router Kokoro (df_victoria + dm_martin) vs Thorsten Piper ONNX
    python3 tools/benchmarks/bench_tts_de.py \\
        --router-url http://127.0.0.1:21080 \\
        --kokoro-voices df_victoria,dm_martin \\
        --thorsten-model /data/public/machine-learning/models/text-to-speech/piper/de_DE-thorsten-high.onnx \\
        --with-stt \\
        --out-dir scratch/bench-tts-de
"""

from __future__ import annotations

import argparse
import importlib
import io
import json
import os
import re
import resource
import shlex
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

DEFAULT_ROUTER_URL = "http://127.0.0.1:21080"
DEFAULT_THORSTEN_MODEL = (
    "/data/public/machine-learning/models/text-to-speech/piper/de_DE-thorsten-high.onnx"
)
DEFAULT_KOKORO_VOICES = ("df_victoria",)


@dataclass(frozen=True)
class GermanPrompt:
    id: str
    category: str
    text: str


DE_CORPUS: tuple[GermanPrompt, ...] = (
    GermanPrompt(
        id="de_greeting",
        category="greeting+time",
        text=(
            "Guten Morgen! Heute um 08:30 Uhr startet dein Tagesüberblick mit drei "
            "offenen Punkten und einem kurzen Check-in."
        ),
    ),
    GermanPrompt(
        id="de_umlauts",
        category="umlauts+eszett",
        text=(
            "Schöne Grüße aus München — die Straße ist heute wegen Bauarbeiten teilweise "
            "gesperrt, und die Größe des Pakets beträgt über zwölf Kilogramm."
        ),
    ),
    GermanPrompt(
        id="de_numbers",
        category="numbers+tech",
        text=(
            "Für das Phase-19-Update prüfen wir 42 Gigabyte Sicherungen, Fehlercode 503 "
            "und eine Ziel-Latenz unter 250 Millisekunden."
        ),
    ),
    GermanPrompt(
        id="de_question",
        category="prosody+question",
        text="Warum stürzt der lokale Dienst nach dem dritten Neustart eigentlich wieder ab?",
    ),
    GermanPrompt(
        id="de_reflection",
        category="evening+warmth",
        text=(
            "Nimm dir einen ruhigen Moment: Was lief heute erstaunlich leicht, und worauf "
            "darfst du heute Abend ganz ohne Druck zurückblicken?"
        ),
    ),
    GermanPrompt(
        id="de_bilingual",
        category="code-switching",
        text=(
            "Der MyPAI-Router läuft lokal auf Linux unter systemd und routet TTS sowie STT "
            "komplett ohne Cloud auf der CPU."
        ),
    ),
)


def make_silent_wav(duration_s: float = 2.0, sample_rate: int = 22050) -> bytes:
    """Create a valid mono 16-bit PCM WAV buffer for dry-run testing."""
    n_frames = max(1, int(round(duration_s * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return buf.getvalue()


def wav_duration_seconds(wav_bytes: bytes) -> float:
    """Compute duration in seconds from WAV bytes (0.0 if unreadable)."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return frames / rate if rate > 0 else 0.0
    except Exception:
        return 0.0


def _levenshtein(seq_a: list[str] | str, seq_b: list[str] | str) -> int:
    m, n = len(seq_a), len(seq_b)
    if m == 0:
        return n
    if n == 0:
        return m
    prev = list(range(n + 1))
    for i in range(1, m + 1):
        curr = [i] + [0] * n
        a_i = seq_a[i - 1]
        for j in range(1, n + 1):
            cost = 0 if a_i == seq_b[j - 1] else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return prev[n]


def _normalize_words(text: str) -> list[str]:
    cleaned = re.sub(r"[^\w\s]", " ", text.lower(), flags=re.UNICODE)
    return [w for w in cleaned.split() if w]


def _normalize_chars(text: str) -> str:
    cleaned = re.sub(r"[^\w\s]", " ", text.lower(), flags=re.UNICODE)
    return re.sub(r"\s+", " ", cleaned).strip()


def compute_wer(reference: str, hypothesis: str) -> float:
    """Compute normalized Word Error Rate (WER)."""
    ref_words = _normalize_words(reference)
    hyp_words = _normalize_words(hypothesis)
    if not ref_words:
        return 0.0 if not hyp_words else 1.0
    return round(_levenshtein(ref_words, hyp_words) / len(ref_words), 4)


def compute_cer(reference: str, hypothesis: str) -> float:
    """Compute normalized Character Error Rate (CER)."""
    ref_chars = _normalize_chars(reference)
    hyp_chars = _normalize_chars(hypothesis)
    if not ref_chars:
        return 0.0 if not hyp_chars else 1.0
    return round(_levenshtein(ref_chars, hyp_chars) / len(ref_chars), 4)


def find_listening_pid_rss_mib(url: str) -> float | None:
    """Best-effort RSS lookup (MiB) for a localhost process listening on ``url``'s port."""
    parsed = urlparse(url)
    if parsed.hostname not in ("127.0.0.1", "localhost", "::1") or not parsed.port:
        return None
    target_port = f"{parsed.port:04X}"
    inodes: set[str] = set()
    for tcp_file in ("/proc/net/tcp", "/proc/net/tcp6"):
        p = Path(tcp_file)
        if not p.is_file():
            continue
        try:
            for line in p.read_text(encoding="utf-8").splitlines()[1:]:
                cols = line.split()
                if len(cols) >= 10 and cols[3] == "0A" and cols[1].endswith(f":{target_port}"):
                    inodes.add(f"socket:[{cols[9]}]")
        except OSError:
            continue
    if not inodes:
        return None

    for proc_dir in Path("/proc").iterdir():
        if not proc_dir.name.isdigit():
            continue
        fd_dir = proc_dir / "fd"
        try:
            for fd in fd_dir.iterdir():
                try:
                    if fd.readlink().name in inodes:
                        status_text = (proc_dir / "status").read_text(encoding="utf-8")
                        for sline in status_text.splitlines():
                            if sline.startswith("VmRSS:"):
                                return round(int(sline.split()[1]) / 1024.0, 1)
                except OSError:
                    continue
        except OSError:
            continue
    return None


def generate_sherpa_tokens_from_piper_config(config_path: Path, out_tokens_path: Path) -> int:
    """Write a sherpa-onnx ``tokens.txt`` from a Piper ``*.onnx.json`` ``phoneme_id_map``."""
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    phoneme_map = cfg.get("phoneme_id_map")
    if not isinstance(phoneme_map, dict) or not phoneme_map:
        raise ValueError(f"Missing phoneme_id_map in {config_path}")

    entries: list[tuple[int, str]] = []
    for symbol, ids in phoneme_map.items():
        if isinstance(ids, list) and ids and isinstance(ids[0], int):
            entries.append((ids[0], str(symbol)))
    entries.sort(key=lambda pair: pair[0])

    lines = [f"{sym} {idx}" for idx, sym in entries]
    out_tokens_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return len(lines)


def text_to_piper_phoneme_ids(
    text: str, config: dict[str, Any], espeak_voice: str = "de"
) -> list[int]:
    """Phonemize German text via ``espeak-ng --ipa=3`` and encode using Piper's ``phoneme_id_map``."""
    proc = subprocess.run(
        ["espeak-ng", "--ipa=3", "-v", espeak_voice, "-q", text],
        capture_output=True,
        check=True,
        timeout=30.0,
    )
    ipa = proc.stdout.decode("utf-8", errors="replace").replace("\u200d", "").strip()
    phoneme_map: dict[str, list[int]] = config["phoneme_id_map"]
    bos = phoneme_map.get("^", [1])
    eos = phoneme_map.get("$", [2])
    pad = phoneme_map.get("_", [0])

    ids: list[int] = list(bos) + list(pad)
    for ch in ipa:
        if ch == "\n":
            mapped = phoneme_map.get(".", phoneme_map.get(" ", []))
        else:
            mapped = phoneme_map.get(ch, [])
        if not mapped:
            continue
        ids.extend(mapped)
        ids.extend(pad)
    ids.extend(eos)
    return ids


def _float_pcm_to_wav_bytes(samples: Any, sample_rate: int) -> bytes:
    """Convert a 1-D float32 array in [-1, 1] into mono 16-bit PCM WAV bytes."""
    import array

    clamped = [max(-1.0, min(1.0, float(s))) for s in samples]
    pcm = array.array("h", (int(round(s * 32767.0)) for s in clamped))
    if sys.byteorder != "little":
        pcm.byteswap()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm.tobytes())
    return buf.getvalue()


def _current_rss_mib() -> float:
    return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)


def _child_max_rss_mib() -> float:
    return round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024.0, 1)


def _slug(name: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_") or "engine"


def _synthesize_router_item(
    client: httpx.Client,
    endpoint: str,
    *,
    model: str,
    voice: str,
    text: str,
    timeout: float,
) -> tuple[float, float, float, bytes]:
    """Stream one utterance from OpenAI-compatible ``/v1/audio/speech``."""
    payload = {
        "model": model,
        "input": text,
        "voice": voice,
        "language": "de",
        "response_format": "wav",
    }
    cpu0 = time.process_time()
    t0 = time.perf_counter()
    first_byte_t: float | None = None
    chunks: list[bytes] = []
    with client.stream(
        "POST",
        endpoint,
        json=payload,
        headers={"Content-Type": "application/json", "X-Client-Id": "bench-tts-de"},
        timeout=timeout,
    ) as resp:
        resp.raise_for_status()
        for chunk in resp.iter_bytes():
            if chunk:
                if first_byte_t is None:
                    first_byte_t = time.perf_counter()
                chunks.append(chunk)
    t_end = time.perf_counter()
    cpu_ms = (time.process_time() - cpu0) * 1000.0
    ttfb_ms = ((first_byte_t or t_end) - t0) * 1000.0
    total_ms = (t_end - t0) * 1000.0
    return ttfb_ms, total_ms, cpu_ms, b"".join(chunks)


def _synthesize_cli_item(
    cmd_template: str,
    *,
    text: str,
    voice: str,
    out_wav: Path,
) -> tuple[float, float, float, bytes]:
    """Run an arbitrary CLI TTS template supporting ``{text}``, ``{voice}``, ``{out}``."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        rendered = cmd_template.format(text=text, voice=voice, out=str(tmp_path))
        argv = shlex.split(rendered)
        cpu0 = resource.getrusage(resource.RUSAGE_CHILDREN).ru_utime
        t0 = time.perf_counter()
        proc = subprocess.run(argv, capture_output=True, check=False, timeout=120.0)
        total_ms = (time.perf_counter() - t0) * 1000.0
        cpu_ms = (resource.getrusage(resource.RUSAGE_CHILDREN).ru_utime - cpu0) * 1000.0
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"TTS CLI failed (rc={proc.returncode}): {err}")
        wav_bytes = (
            tmp_path.read_bytes()
            if tmp_path.is_file() and tmp_path.stat().st_size > 0
            else proc.stdout
        )
        out_wav.write_bytes(wav_bytes)
        return total_ms, total_ms, cpu_ms, wav_bytes
    finally:
        tmp_path.unlink(missing_ok=True)


def _run_roundtrip_stt(
    client: httpx.Client,
    stt_url: str,
    *,
    wav_bytes: bytes,
    reference_text: str,
    model: str,
    timeout: float,
    dry_run: bool,
) -> dict[str, Any]:
    if dry_run:
        hyp = reference_text
        latency_ms = 95.0
    else:
        t0 = time.perf_counter()
        resp = client.post(
            stt_url,
            data={"model": model, "language": "de", "response_format": "json"},
            files={"file": ("sample.wav", wav_bytes, "audio/wav")},
            headers={"X-Client-Id": "bench-tts-de"},
            timeout=timeout,
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        resp.raise_for_status()
        data = resp.json()
        hyp = str(data.get("text") or "").strip() if isinstance(data, dict) else ""
    return {
        "hypothesis": hyp,
        "latency_ms": round(latency_ms, 1),
        "wer": compute_wer(reference_text, hyp),
        "cer": compute_cer(reference_text, hyp),
    }


def _summarize_engine_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    ttfas = [r["ttfb_ms"] for r in rows]
    totals = [r["total_ms"] for r in rows]
    cpu_vals = [r["cpu_ms"] for r in rows]
    rtfs = [r["rtf"] for r in rows if r["rtf"] is not None]
    speedups = [round(1.0 / r["rtf"], 2) for r in rows if r["rtf"] and r["rtf"] > 0]
    wers = [r["stt"]["wer"] for r in rows if "stt" in r]
    cers = [r["stt"]["cer"] for r in rows if "stt" in r]
    summary: dict[str, Any] = {
        "items": len(rows),
        "mean_ttfb_ms": round(sum(ttfas) / len(ttfas), 1) if ttfas else 0.0,
        "mean_total_ms": round(sum(totals) / len(totals), 1) if totals else 0.0,
        "mean_cpu_ms": round(sum(cpu_vals) / len(cpu_vals), 1) if cpu_vals else 0.0,
        "mean_rtf": round(sum(rtfs) / len(rtfs), 4) if rtfs else None,
        "mean_speedup_x_rt": round(sum(speedups) / len(speedups), 2) if speedups else None,
    }
    if wers:
        summary["mean_wer"] = round(sum(wers) / len(wers), 4)
        summary["mean_cer"] = round(sum(cers) / len(cers), 4)
    return summary


def benchmark_router_voice(
    *,
    router_url: str,
    model: str,
    voice: str,
    corpus: tuple[GermanPrompt, ...],
    out_dir: Path,
    timeout: float,
    with_stt: bool,
    stt_model: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Benchmark one voice behind ``local-router`` logical ``tts`` alias."""
    base = router_url.rstrip("/")
    tts_endpoint = f"{base}/v1/audio/speech"
    stt_endpoint = f"{base}/v1/audio/transcriptions"
    name = f"kokoro_{voice}"
    sample_dir = out_dir / "samples" / _slug(name)
    sample_dir.mkdir(parents=True, exist_ok=True)
    rss_mib = None if dry_run else find_listening_pid_rss_mib(tts_endpoint)

    rows: list[dict[str, Any]] = []
    with httpx.Client(timeout=timeout) as client:
        for item in corpus:
            sample_path = sample_dir / f"{item.id}.wav"
            if dry_run:
                wav_bytes = make_silent_wav(duration_s=2.8, sample_rate=24000)
                ttfb_ms, total_ms, cpu_ms = 140.0, 560.0, 420.0
            else:
                ttfb_ms, total_ms, cpu_ms, wav_bytes = _synthesize_router_item(
                    client,
                    tts_endpoint,
                    model=model,
                    voice=voice,
                    text=item.text,
                    timeout=timeout,
                )
            sample_path.write_bytes(wav_bytes)
            dur_s = wav_duration_seconds(wav_bytes)
            rtf = round((total_ms / 1000.0) / dur_s, 4) if dur_s > 0 else None
            row: dict[str, Any] = {
                "id": item.id,
                "category": item.category,
                "text": item.text,
                "sample_wav": str(sample_path),
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round(total_ms, 1),
                "cpu_ms": round(cpu_ms, 1),
                "audio_duration_s": round(dur_s, 3),
                "rtf": rtf,
            }
            if with_stt:
                row["stt"] = _run_roundtrip_stt(
                    client,
                    stt_endpoint,
                    wav_bytes=wav_bytes,
                    reference_text=item.text,
                    model=stt_model,
                    timeout=timeout,
                    dry_run=dry_run,
                )
            rows.append(row)

    return {
        "name": name,
        "engine": "router-tts (kokoro-onnx)",
        "voice": voice,
        "model": model,
        "endpoint": tts_endpoint,
        "rss_mib": rss_mib if not dry_run else 84.0,
        "summary": _summarize_engine_rows(rows),
        "items": rows,
    }


def benchmark_piper_onnx(
    *,
    model_path: Path,
    threads: int,
    corpus: tuple[GermanPrompt, ...],
    out_dir: Path,
    router_url: str,
    timeout: float,
    with_stt: bool,
    stt_model: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Benchmark a Piper/Thorsten German VITS ONNX model via ``onnxruntime`` + ``espeak-ng``."""
    voice_label = model_path.stem
    name = f"piper_{voice_label}"
    sample_dir = out_dir / "samples" / _slug(name)
    sample_dir.mkdir(parents=True, exist_ok=True)
    stt_endpoint = f"{router_url.rstrip('/')}/v1/audio/transcriptions"

    session: Any = None
    cfg: dict[str, Any] = {}
    sample_rate = 22050
    espeak_voice = "de"
    noise_scale = 0.667
    length_scale = 1.0
    noise_w = 0.8

    if not dry_run:
        if not model_path.is_file():
            raise FileNotFoundError(f"Piper ONNX model not found: {model_path}")
        cfg_path = Path(f"{model_path}.json")
        if not cfg_path.is_file():
            raise FileNotFoundError(f"Piper model config not found: {cfg_path}")
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        sample_rate = int(cfg.get("audio", {}).get("sample_rate", 22050))
        espeak_voice = str(cfg.get("espeak", {}).get("voice", "de"))
        inf = cfg.get("inference", {})
        noise_scale = float(inf.get("noise_scale", 0.667))
        length_scale = float(inf.get("length_scale", 1.0))
        noise_w = float(inf.get("noise_w", 0.8))

        ort: Any = importlib.import_module("onnxruntime")

        opts = ort.SessionOptions()
        opts.intra_op_num_threads = max(1, int(threads))
        opts.inter_op_num_threads = 1
        session = ort.InferenceSession(str(model_path), opts, providers=["CPUExecutionProvider"])

    rows: list[dict[str, Any]] = []
    with httpx.Client(timeout=timeout) as client:
        for item in corpus:
            sample_path = sample_dir / f"{item.id}.wav"
            if dry_run:
                wav_bytes = make_silent_wav(duration_s=2.6, sample_rate=22050)
                ttfb_ms, total_ms, cpu_ms = 180.0, 180.0, 175.0
            else:
                import numpy as np

                cpu0 = time.process_time()
                t0 = time.perf_counter()
                phoneme_ids = text_to_piper_phoneme_ids(item.text, cfg, espeak_voice=espeak_voice)
                inputs = {
                    "input": np.array([phoneme_ids], dtype=np.int64),
                    "input_lengths": np.array([len(phoneme_ids)], dtype=np.int64),
                    "scales": np.array([noise_scale, length_scale, noise_w], dtype=np.float32),
                }
                outputs = session.run(None, inputs)
                audio = np.asarray(outputs[0]).squeeze()
                wav_bytes = _float_pcm_to_wav_bytes(audio, sample_rate)
                total_ms = (time.perf_counter() - t0) * 1000.0
                cpu_ms = (time.process_time() - cpu0) * 1000.0
                ttfb_ms = total_ms
            sample_path.write_bytes(wav_bytes)
            dur_s = wav_duration_seconds(wav_bytes)
            rtf = round((total_ms / 1000.0) / dur_s, 4) if dur_s > 0 else None
            row: dict[str, Any] = {
                "id": item.id,
                "category": item.category,
                "text": item.text,
                "sample_wav": str(sample_path),
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round(total_ms, 1),
                "cpu_ms": round(cpu_ms, 1),
                "audio_duration_s": round(dur_s, 3),
                "rtf": rtf,
            }
            if with_stt:
                row["stt"] = _run_roundtrip_stt(
                    client,
                    stt_endpoint,
                    wav_bytes=wav_bytes,
                    reference_text=item.text,
                    model=stt_model,
                    timeout=timeout,
                    dry_run=dry_run,
                )
            rows.append(row)

    model_mb = round(model_path.stat().st_size / (1024 * 1024), 1) if model_path.is_file() else None
    return {
        "name": name,
        "engine": "piper-onnx (espeak-ng + onnxruntime)",
        "voice": voice_label,
        "model": str(model_path),
        "model_size_mib": model_mb,
        "threads": threads,
        "rss_mib": _current_rss_mib() if not dry_run else 210.0,
        "summary": _summarize_engine_rows(rows),
        "items": rows,
    }


def benchmark_cli_engine(
    *,
    name: str,
    cmd_template: str,
    voice: str,
    corpus: tuple[GermanPrompt, ...],
    out_dir: Path,
    router_url: str,
    timeout: float,
    with_stt: bool,
    stt_model: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Benchmark any CLI TTS command (e.g. ``piper``, ``marmalade-tts``, or ``sherpa-onnx``)."""
    sample_dir = out_dir / "samples" / _slug(name)
    sample_dir.mkdir(parents=True, exist_ok=True)
    stt_endpoint = f"{router_url.rstrip('/')}/v1/audio/transcriptions"

    rows: list[dict[str, Any]] = []
    with httpx.Client(timeout=timeout) as client:
        for item in corpus:
            sample_path = sample_dir / f"{item.id}.wav"
            if dry_run:
                wav_bytes = make_silent_wav(duration_s=2.5, sample_rate=22050)
                sample_path.write_bytes(wav_bytes)
                ttfb_ms, total_ms, cpu_ms = 220.0, 220.0, 200.0
            else:
                ttfb_ms, total_ms, cpu_ms, wav_bytes = _synthesize_cli_item(
                    cmd_template,
                    text=item.text,
                    voice=voice,
                    out_wav=sample_path,
                )
            dur_s = wav_duration_seconds(wav_bytes)
            rtf = round((total_ms / 1000.0) / dur_s, 4) if dur_s > 0 else None
            row: dict[str, Any] = {
                "id": item.id,
                "category": item.category,
                "text": item.text,
                "sample_wav": str(sample_path),
                "ttfb_ms": round(ttfb_ms, 1),
                "total_ms": round(total_ms, 1),
                "cpu_ms": round(cpu_ms, 1),
                "audio_duration_s": round(dur_s, 3),
                "rtf": rtf,
            }
            if with_stt:
                row["stt"] = _run_roundtrip_stt(
                    client,
                    stt_endpoint,
                    wav_bytes=wav_bytes,
                    reference_text=item.text,
                    model=stt_model,
                    timeout=timeout,
                    dry_run=dry_run,
                )
            rows.append(row)

    return {
        "name": name,
        "engine": "cli",
        "voice": voice,
        "command": cmd_template,
        "rss_mib": _child_max_rss_mib() if not dry_run else 180.0,
        "summary": _summarize_engine_rows(rows),
        "items": rows,
    }


def render_markdown_report(payload: dict[str, Any]) -> str:
    """Render a compact Markdown summary table for Wave 2 Principal A/B listening review."""
    lines = [
        "# German TTS Benchmark Report",
        "",
        f"- **Generated:** `{payload['timestamp']}`",
        f"- **Mode:** `{'dry-run' if payload['dry_run'] else 'live'}`",
        f"- **Corpus items:** `{payload['corpus_count']}`",
        "",
        "| Engine / Voice | Mean TTFB (ms) | Mean Total (ms) | Mean CPU (ms) | RTF | Speed (xRT) | RSS (MiB) | Mean WER | Mean CER |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for entry in payload["engines"]:
        s = entry["summary"]
        rss = f"{entry['rss_mib']:.1f}" if entry.get("rss_mib") is not None else "n/a"
        rtf = f"{s['mean_rtf']:.4f}" if s.get("mean_rtf") is not None else "n/a"
        spd = f"{s['mean_speedup_x_rt']:.2f}x" if s.get("mean_speedup_x_rt") is not None else "n/a"
        wer = f"{s['mean_wer']:.4f}" if "mean_wer" in s else "n/a"
        cer = f"{s['mean_cer']:.4f}" if "mean_cer" in s else "n/a"
        lines.append(
            f"| `{entry['name']}` | {s['mean_ttfb_ms']:.1f} | {s['mean_total_ms']:.1f} | "
            f"{s['mean_cpu_ms']:.1f} | {rtf} | {spd} | {rss} | {wer} | {cer} |"
        )
    lines.extend(["", "## Listening Samples", ""])
    for entry in payload["engines"]:
        sample_dir = Path(entry["items"][0]["sample_wav"]).parent if entry["items"] else ""
        lines.append(f"- **`{entry['name']}`** (`{entry['engine']}`): `{sample_dir}`")
    lines.append("")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Benchmark local-router Kokoro German TTS vs Piper/Thorsten ONNX."
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=Path("scratch/bench-tts-de"),
        help="Output directory for WAV samples, summary.json, and report.md.",
    )
    parser.add_argument(
        "--router-url",
        default=os.environ.get("LOCAL_ROUTER_URL", DEFAULT_ROUTER_URL),
        help=f"local-router base URL (default: {DEFAULT_ROUTER_URL}).",
    )
    parser.add_argument(
        "--tts-model",
        default="tts",
        help="Logical TTS model alias on local-router (default: tts).",
    )
    parser.add_argument(
        "--stt-model",
        default="stt",
        help="Logical STT model alias for --with-stt round-trip WER (default: stt).",
    )
    parser.add_argument(
        "--kokoro-voices",
        default=",".join(DEFAULT_KOKORO_VOICES),
        help="Comma-separated Kokoro German voices to test (e.g. df_victoria,dm_martin).",
    )
    parser.add_argument(
        "--thorsten-model",
        type=Path,
        default=Path(DEFAULT_THORSTEN_MODEL),
        help="Path to Piper Thorsten German ONNX model (expects sibling .onnx.json).",
    )
    parser.add_argument(
        "--skip-router",
        action="store_true",
        help="Skip benchmarking local-router Kokoro TTS.",
    )
    parser.add_argument(
        "--skip-thorsten",
        action="store_true",
        help="Skip benchmarking Piper/Thorsten ONNX directly.",
    )
    parser.add_argument(
        "--candidate-cli",
        default=None,
        help="Optional CLI template with {text}, {voice}, {out} (e.g. marmalade-tts or piper).",
    )
    parser.add_argument(
        "--candidate-name",
        default="candidate_cli",
        help="Label for --candidate-cli results.",
    )
    parser.add_argument(
        "--candidate-voice",
        default="thorsten",
        help="Voice value substituted for {voice} in --candidate-cli.",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=6,
        help="CPU intra-op threads for direct Piper ONNX inference (default: 6).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=60.0,
        help="HTTP timeout per request in seconds (default: 60).",
    )
    parser.add_argument(
        "--with-stt",
        action="store_true",
        help="Compute round-trip German STT WER/CER via local-router logical 'stt' alias.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run hermetically with synthetic WAVs and mock metrics (zero network/model access).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    out_dir: Path = args.out_dir
    out_dir.mkdir(parents=True, exist_ok=True)

    engines: list[dict[str, Any]] = []
    if not args.skip_router:
        voices = [v.strip() for v in str(args.kokoro_voices).split(",") if v.strip()]
        for voice in voices:
            engines.append(
                benchmark_router_voice(
                    router_url=args.router_url,
                    model=args.tts_model,
                    voice=voice,
                    corpus=DE_CORPUS,
                    out_dir=out_dir,
                    timeout=args.timeout,
                    with_stt=args.with_stt,
                    stt_model=args.stt_model,
                    dry_run=args.dry_run,
                )
            )

    if not args.skip_thorsten:
        engines.append(
            benchmark_piper_onnx(
                model_path=args.thorsten_model,
                threads=args.threads,
                corpus=DE_CORPUS,
                out_dir=out_dir,
                router_url=args.router_url,
                timeout=args.timeout,
                with_stt=args.with_stt,
                stt_model=args.stt_model,
                dry_run=args.dry_run,
            )
        )

    if args.candidate_cli:
        engines.append(
            benchmark_cli_engine(
                name=args.candidate_name,
                cmd_template=args.candidate_cli,
                voice=args.candidate_voice,
                corpus=DE_CORPUS,
                out_dir=out_dir,
                router_url=args.router_url,
                timeout=args.timeout,
                with_stt=args.with_stt,
                stt_model=args.stt_model,
                dry_run=args.dry_run,
            )
        )

    payload: dict[str, Any] = {
        "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "dry_run": bool(args.dry_run),
        "corpus_count": len(DE_CORPUS),
        "corpus": [asdict(p) for p in DE_CORPUS],
        "engines": engines,
    }

    summary_path = out_dir / "summary.json"
    summary_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )

    report_md = render_markdown_report(payload)
    report_path = out_dir / "report.md"
    report_path.write_text(report_md, encoding="utf-8")

    print(report_md)
    print(f"Wrote {summary_path} and {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
