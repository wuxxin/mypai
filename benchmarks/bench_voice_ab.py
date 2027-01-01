#!/usr/bin/env python3
"""Repeatable M3 DE + EN Voice A/B benchmark harness (`parakeet` vs `whisper`, `pocket-tts` vs `kokoro`).

Benchmarks:
- **TTS A/B (`--tts-a`, `--tts-b`):** Synthesizes a fixed 5 DE + 5 EN natural sentence corpus
  across two OpenAI ``/v1/audio/speech`` endpoints (or ``cli:<command>`` invocations), measuring
  TTFA, total latency, RTF, process RSS, and saving labeled ``.wav`` listening samples in ``--out-dir``.
- **STT A/B (`--stt-a`, `--stt-b`):** Feeds DE + EN ``.wav`` files (from ``--audio-dir``,
  ``--stt-manifest``, or synthesized reference WAVs from TTS) to two ``/v1/audio/transcriptions``
  endpoints, measuring normalized WER, CER, punctuation/casing fidelity, cold/warm latency,
  RTF, and sysfs VRAM delta.
"""

from __future__ import annotations

import argparse
import io
import json
import re
import shlex
import subprocess
import sys
import tempfile
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx


@dataclass(frozen=True)
class VoicePrompt:
    id: str
    language: str
    text: str


CORPUS: tuple[VoicePrompt, ...] = (
    VoicePrompt(
        id="de_01",
        language="de",
        text=(
            "Guten Morgen! Heute um 14:30 Uhr prüfen wir die neue lokale Sprachsynthese "
            "auf unserem Linux-Rechner."
        ),
    ),
    VoicePrompt(
        id="de_02",
        language="de",
        text=(
            "Bitte vergiss nicht, die Größe der Datenbank-Sicherung auf über "
            "42 Gigabyte zu überprüfen."
        ),
    ),
    VoicePrompt(
        id="de_03",
        language="de",
        text="Warum stürzt der Dienst nach dem dritten Neustart mit Fehlercode 503 ab?",
    ),
    VoicePrompt(
        id="de_04",
        language="de",
        text="Schöne Grüße aus München — die Straße ist heute wegen Bauarbeiten teilweise gesperrt.",
    ),
    VoicePrompt(
        id="de_05",
        language="de",
        text=(
            "Für das Phase-10-Update brauchen wir 24 Gigabyte VRAM, eine saubere Konfiguration "
            "und präzise Tests."
        ),
    ),
    VoicePrompt(
        id="en_01",
        language="en",
        text=(
            "Good morning! At 14:30 today, we will benchmark the local text-to-speech "
            "pipeline on Linux."
        ),
    ),
    VoicePrompt(
        id="en_02",
        language="en",
        text=(
            "Please verify that the SQLite backup archive exceeds 42 gigabytes "
            "before deleting old snapshots."
        ),
    ),
    VoicePrompt(
        id="en_03",
        language="en",
        text="Why did the inference router return HTTP 503 after the third consecutive restart?",
    ),
    VoicePrompt(
        id="en_04",
        language="en",
        text=(
            "Check the systemd user slice and ensure all 4 local inference units "
            "start within 12.5 seconds."
        ),
    ),
    VoicePrompt(
        id="en_05",
        language="en",
        text=(
            "For Phase 10, we need deterministic JSON verdicts, low latency, "
            "and crisp bilingual audio."
        ),
    ),
)


def make_silent_wav(duration_s: float = 1.0, sample_rate: int = 24000) -> bytes:
    """Create a valid mono 16-bit PCM WAV byte buffer for offline/mock testing."""
    n_frames = max(1, int(round(duration_s * sample_rate)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * n_frames)
    return buf.getvalue()


def wav_duration_seconds(wav_bytes: bytes) -> float:
    """Compute audio duration in seconds from WAV bytes (0.0 if invalid)."""
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as wf:
            frames = wf.getnframes()
            rate = wf.getframerate()
            return frames / rate if rate > 0 else 0.0
    except Exception:
        return 0.0


def read_gpu_vram_used_mib() -> float | None:
    """Sum DRM sysfs VRAM used across AMD/DRM cards (zero ROCm/KFD ioctls)."""
    drm_root = Path("/sys/class/drm")
    if not drm_root.is_dir():
        return None
    total_bytes = 0
    found = False
    for used_path in sorted(drm_root.glob("card[0-9]*/device/mem_info_vram_used")):
        try:
            total_bytes += int(used_path.read_text(encoding="utf-8").strip())
            found = True
        except (OSError, ValueError):
            continue
    return round(total_bytes / (1024 * 1024), 2) if found else None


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
                if len(cols) >= 10 and cols[3] == "0A":  # TCP_LISTEN
                    local_addr = cols[1]
                    if local_addr.endswith(f":{target_port}"):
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
                                kb = int(sline.split()[1])
                                return round(kb / 1024.0, 1)
                except OSError:
                    continue
        except OSError:
            continue
    return None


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


def compute_punct_case_fidelity(reference: str, hypothesis: str) -> float:
    """Compute combined punctuation + capitalization fidelity score in [0.0, 1.0]."""
    ref_punct = re.findall(r"[.,!?;:—\-]", reference)
    hyp_punct = re.findall(r"[.,!?;:—\-]", hypothesis)
    if not ref_punct:
        punct_score = 1.0 if not hyp_punct else 0.5
    else:
        punct_score = max(0.0, 1.0 - (_levenshtein(ref_punct, hyp_punct) / len(ref_punct)))

    ref_caps = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß]+", reference) if w[0].isupper()]
    hyp_caps = [w for w in re.findall(r"[A-Za-zÄÖÜäöüß]+", hypothesis) if w[0].isupper()]
    if not ref_caps:
        case_score = 1.0 if not hyp_caps else 0.5
    else:
        case_score = max(0.0, 1.0 - (_levenshtein(ref_caps, hyp_caps) / len(ref_caps)))

    return round((punct_score + case_score) / 2.0, 4)


def _tts_endpoint(spec: str) -> str:
    cleaned = spec.strip().rstrip("/")
    if cleaned.startswith("cli:"):
        return cleaned
    if cleaned.endswith("/audio/speech"):
        return cleaned
    if cleaned.endswith("/v1"):
        return f"{cleaned}/audio/speech"
    return f"{cleaned}/v1/audio/speech"


def _stt_endpoint(spec: str, path: str) -> str:
    cleaned = spec.strip().rstrip("/")
    norm_path = path if path.startswith("/") else f"/{path}"
    if cleaned.endswith(norm_path):
        return cleaned
    if cleaned.endswith("/v1") and norm_path.startswith("/v1"):
        return f"{cleaned[:-3]}{norm_path}"
    return f"{cleaned}{norm_path}"


def _run_tts_cli(
    cmd_template: str, text: str, voice: str, out_wav: Path
) -> tuple[float, float, bytes]:
    """Run a CLI-based TTS engine supporting ``{text}``, ``{voice}``, ``{out}`` placeholders."""
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp_path = Path(tmp.name)
    try:
        rendered = cmd_template.format(text=text, voice=voice, out=str(tmp_path))
        argv = shlex.split(rendered)
        t0 = time.perf_counter()
        proc = subprocess.run(argv, capture_output=True, check=False, timeout=120.0)
        total_s = time.perf_counter() - t0
        if proc.returncode != 0:
            raise RuntimeError(
                f"TTS CLI failed (rc={proc.returncode}): {proc.stderr.decode('utf-8', 'replace')[:200]}"
            )
        wav_bytes = (
            tmp_path.read_bytes()
            if tmp_path.is_file() and tmp_path.stat().st_size > 0
            else proc.stdout
        )
        out_wav.write_bytes(wav_bytes)
        return total_s, total_s, wav_bytes
    finally:
        tmp_path.unlink(missing_ok=True)


def run_tts_benchmark(
    *,
    name: str,
    spec: str,
    model: str,
    voice_de: str,
    voice_en: str,
    out_dir: Path,
    timeout: float,
    mock: bool,
) -> dict[str, Any]:
    """Benchmark a TTS engine across the 5 DE + 5 EN corpus and save listening sample WAVs."""
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", name.strip().lower()).strip("_") or "tts"
    sample_dir = out_dir / "samples" / slug
    sample_dir.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    endpoint = _tts_endpoint(spec)
    rss_mib = None if mock or endpoint.startswith("cli:") else find_listening_pid_rss_mib(endpoint)

    with httpx.Client(timeout=timeout) as client:
        for item in CORPUS:
            voice = voice_de if item.language == "de" else voice_en
            sample_path = sample_dir / f"{item.id}.wav"

            if mock:
                wav_bytes = make_silent_wav(duration_s=2.4)
                sample_path.write_bytes(wav_bytes)
                ttfa_ms = 85.0
                total_ms = 190.0
            elif endpoint.startswith("cli:"):
                ttfa_s, total_s, wav_bytes = _run_tts_cli(
                    endpoint[4:], item.text, voice, sample_path
                )
                ttfa_ms = ttfa_s * 1000.0
                total_ms = total_s * 1000.0
            else:
                payload = {
                    "model": model,
                    "input": item.text,
                    "voice": voice,
                    "language": item.language,
                    "response_format": "wav",
                }
                t0 = time.perf_counter()
                first_byte_t: float | None = None
                chunks: list[bytes] = []
                with client.stream(
                    "POST",
                    endpoint,
                    json=payload,
                    headers={"Content-Type": "application/json", "X-Client-Id": "bench-voice-ab"},
                    timeout=timeout,
                ) as resp:
                    resp.raise_for_status()
                    for chunk in resp.iter_bytes():
                        if chunk:
                            if first_byte_t is None:
                                first_byte_t = time.perf_counter()
                            chunks.append(chunk)
                t_end = time.perf_counter()
                wav_bytes = b"".join(chunks)
                sample_path.write_bytes(wav_bytes)
                ttfa_ms = ((first_byte_t or t_end) - t0) * 1000.0
                total_ms = (t_end - t0) * 1000.0

            dur_s = wav_duration_seconds(wav_bytes)
            rtf = round((total_ms / 1000.0) / dur_s, 4) if dur_s > 0 else None
            rows.append(
                {
                    "id": item.id,
                    "language": item.language,
                    "voice": voice,
                    "text": item.text,
                    "sample_wav": str(sample_path),
                    "ttfa_ms": round(ttfa_ms, 1),
                    "total_ms": round(total_ms, 1),
                    "audio_duration_s": round(dur_s, 3),
                    "rtf": rtf,
                }
            )

    ttfas = [r["ttfa_ms"] for r in rows]
    totals = [r["total_ms"] for r in rows]
    rtfs = [r["rtf"] for r in rows if r["rtf"] is not None]
    return {
        "name": name,
        "spec": endpoint,
        "model": model,
        "rss_mib": rss_mib,
        "summary": {
            "mean_ttfa_ms": round(sum(ttfas) / len(ttfas), 1),
            "mean_total_ms": round(sum(totals) / len(totals), 1),
            "mean_rtf": round(sum(rtfs) / len(rtfs), 4) if rtfs else None,
        },
        "items": rows,
    }


def _load_stt_corpus(
    audio_dir: Path | None,
    manifest_path: Path | None,
    tts_samples: list[dict[str, Any]] | None,
    out_dir: Path,
    mock: bool,
) -> list[dict[str, Any]]:
    """Build STT evaluation corpus from manifest, audio dir, TTS samples, or synthetic WAVs."""
    if manifest_path is not None:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
        entries = raw if isinstance(raw, list) else raw.get("items", [])
        return [
            {
                "id": str(e.get("id") or f"item_{idx:02d}"),
                "language": str(e.get("language") or "en"),
                "text": str(e["text"]),
                "wav_path": Path(e["wav_path"]),
            }
            for idx, e in enumerate(entries, start=1)
        ]

    if audio_dir is not None:
        items: list[dict[str, Any]] = []
        for item in CORPUS:
            cand = audio_dir / f"{item.id}.wav"
            if cand.is_file():
                items.append(
                    {
                        "id": item.id,
                        "language": item.language,
                        "text": item.text,
                        "wav_path": cand,
                    }
                )
        if items:
            return items

    if tts_samples:
        return [
            {
                "id": s["id"],
                "language": s["language"],
                "text": s["text"],
                "wav_path": Path(s["sample_wav"]),
            }
            for s in tts_samples
            if Path(s["sample_wav"]).is_file()
        ]

    # Fallback: synthesize silent reference WAVs for dry-run/mock or connectivity probes
    ref_dir = out_dir / "stt_ref"
    ref_dir.mkdir(parents=True, exist_ok=True)
    fallback_items: list[dict[str, Any]] = []
    for item in CORPUS:
        p = ref_dir / f"{item.id}.wav"
        if not p.is_file() or mock:
            p.write_bytes(make_silent_wav(duration_s=2.0))
        fallback_items.append(
            {"id": item.id, "language": item.language, "text": item.text, "wav_path": p}
        )
    return fallback_items


def run_stt_benchmark(
    *,
    name: str,
    spec: str,
    api_path: str,
    model: str,
    corpus_items: list[dict[str, Any]],
    timeout: float,
    mock: bool,
) -> dict[str, Any]:
    """Benchmark an STT endpoint across the DE + EN audio corpus."""
    endpoint = _stt_endpoint(spec, api_path)
    vram_before = read_gpu_vram_used_mib()
    rows: list[dict[str, Any]] = []

    with httpx.Client(timeout=timeout) as client:
        for idx, item in enumerate(corpus_items):
            wav_path = Path(item["wav_path"])
            wav_bytes = wav_path.read_bytes()
            dur_s = wav_duration_seconds(wav_bytes)
            ref_text = str(item["text"])

            if mock:
                hyp_text = ref_text
                latency_ms = 210.0 if idx == 0 else 65.0
            else:
                t0 = time.perf_counter()
                resp = client.post(
                    endpoint,
                    data={"model": model, "language": item["language"], "response_format": "json"},
                    files={"file": (wav_path.name, wav_bytes, "audio/wav")},
                    headers={"X-Client-Id": "bench-voice-ab"},
                    timeout=timeout,
                )
                latency_ms = (time.perf_counter() - t0) * 1000.0
                resp.raise_for_status()
                hyp_text = str(resp.json().get("text") or "").strip()

            wer = compute_wer(ref_text, hyp_text)
            cer = compute_cer(ref_text, hyp_text)
            fidelity = compute_punct_case_fidelity(ref_text, hyp_text)
            rtf = round((latency_ms / 1000.0) / dur_s, 4) if dur_s > 0 else None
            rows.append(
                {
                    "id": item["id"],
                    "language": item["language"],
                    "wav_path": str(wav_path),
                    "reference": ref_text,
                    "hypothesis": hyp_text,
                    "wer": wer,
                    "cer": cer,
                    "punct_case_fidelity": fidelity,
                    "latency_ms": round(latency_ms, 1),
                    "audio_duration_s": round(dur_s, 3),
                    "rtf": rtf,
                }
            )

    vram_after = read_gpu_vram_used_mib()
    vram_delta = (
        round(vram_after - vram_before, 2)
        if vram_before is not None and vram_after is not None
        else None
    )

    cold_ms = rows[0]["latency_ms"] if rows else 0.0
    warm_list = [r["latency_ms"] for r in rows[1:]] if len(rows) > 1 else [cold_ms]
    warm_mean_ms = round(sum(warm_list) / len(warm_list), 1)
    rtfs = [r["rtf"] for r in rows if r["rtf"] is not None]

    def _lang_avg(lang: str, field: str) -> float | None:
        vals = [r[field] for r in rows if r["language"] == lang]
        return round(sum(vals) / len(vals), 4) if vals else None

    return {
        "name": name,
        "spec": endpoint,
        "model": model,
        "vram_delta_mib": vram_delta,
        "summary": {
            "mean_wer": round(sum(r["wer"] for r in rows) / len(rows), 4) if rows else 0.0,
            "mean_cer": round(sum(r["cer"] for r in rows) / len(rows), 4) if rows else 0.0,
            "de_mean_wer": _lang_avg("de", "wer"),
            "en_mean_wer": _lang_avg("en", "wer"),
            "mean_punct_case_fidelity": (
                round(sum(r["punct_case_fidelity"] for r in rows) / len(rows), 4) if rows else 0.0
            ),
            "cold_ms": cold_ms,
            "warm_mean_ms": warm_mean_ms,
            "mean_rtf": round(sum(rtfs) / len(rtfs), 4) if rtfs else None,
        },
        "items": rows,
    }


def format_markdown_report(report: dict[str, Any]) -> str:
    """Render Markdown comparison tables for TTS A/B, STT A/B, and listening samples."""
    lines = ["# M3 DE/EN Voice A/B Benchmark Report", ""]

    tts_results: list[dict[str, Any]] = report.get("tts") or []
    if tts_results:
        lines.extend(
            [
                "## TTS A/B Comparison",
                "",
                "| Engine | Model | Mean TTFA (ms) | Mean Latency (ms) | Mean RTF | Process RSS (MiB) |",
                "| :--- | :--- | :---: | :---: | :---: | :---: |",
            ]
        )
        for t in tts_results:
            s = t["summary"]
            rss = f"{t['rss_mib']}" if t.get("rss_mib") is not None else "n/a"
            rtf = f"{s['mean_rtf']}" if s.get("mean_rtf") is not None else "n/a"
            lines.append(
                f"| {t['name']} | `{t['model']}` | {s['mean_ttfa_ms']} | {s['mean_total_ms']} | {rtf} | {rss} |"
            )
        lines.append("")

    stt_results: list[dict[str, Any]] = report.get("stt") or []
    if stt_results:
        lines.extend(
            [
                "## STT A/B Comparison",
                "",
                "| Engine | Model | Mean WER | DE WER | EN WER | Mean CER | Punct/Case Fidelity | Cold (ms) | Warm (ms) | Mean RTF | VRAM Delta (MiB) |",
                "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
            ]
        )
        for st in stt_results:
            s = st["summary"]
            rtf = f"{s['mean_rtf']}" if s.get("mean_rtf") is not None else "n/a"
            vd = f"{st['vram_delta_mib']}" if st.get("vram_delta_mib") is not None else "n/a"
            lines.append(
                f"| {st['name']} | `{st['model']}` | {s['mean_wer']} | {s['de_mean_wer']} | "
                f"{s['en_mean_wer']} | {s['mean_cer']} | {s['mean_punct_case_fidelity']} | "
                f"{s['cold_ms']} | {s['warm_mean_ms']} | {rtf} | {vd} |"
            )
        lines.append("")

    samples: list[dict[str, Any]] = report.get("samples") or []
    if samples:
        lines.extend(
            [
                "## Listening Sample Index",
                "",
                "| Engine | ID | Lang | Voice | WAV Path |",
                "| :--- | :--- | :---: | :--- | :--- |",
            ]
        )
        for smp in samples:
            lines.append(
                f"| {smp['engine']} | `{smp['id']}` | {smp['language']} | `{smp['voice']}` | `{smp['sample_wav']}` |"
            )
        lines.append("")

    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="bench_voice_ab.py",
        description="Repeatable DE + EN Voice A/B benchmark harness for TTS and STT engines.",
    )
    parser.add_argument("--tts-a", default=None, help="TTS Engine A URL or 'cli:<template>'")
    parser.add_argument("--tts-a-name", default="tts-a", help="Display name for TTS Engine A")
    parser.add_argument("--tts-a-model", default="kokoro", help="Model ID for TTS Engine A")
    parser.add_argument("--tts-a-voice-de", default="df_victoria", help="DE voice for TTS A")
    parser.add_argument("--tts-a-voice-en", default="af_heart", help="EN voice for TTS A")

    parser.add_argument("--tts-b", default=None, help="TTS Engine B URL or 'cli:<template>'")
    parser.add_argument("--tts-b-name", default="tts-b", help="Display name for TTS Engine B")
    parser.add_argument("--tts-b-model", default="pocket-tts", help="Model ID for TTS Engine B")
    parser.add_argument("--tts-b-voice-de", default="thorsten", help="DE voice for TTS B")
    parser.add_argument("--tts-b-voice-en", default="kathleen", help="EN voice for TTS B")

    parser.add_argument("--stt-a", default=None, help="STT Engine A base URL")
    parser.add_argument("--stt-a-name", default="whisper-server", help="Display name for STT A")
    parser.add_argument("--stt-a-model", default="whisper-1", help="Model ID for STT A")
    parser.add_argument("--stt-a-path", default="/v1/audio/transcriptions", help="STT A path")

    parser.add_argument("--stt-b", default=None, help="STT Engine B base URL")
    parser.add_argument(
        "--stt-b-name", default="parakeet.cpp-server", help="Display name for STT B"
    )
    parser.add_argument("--stt-b-model", default="parakeet-tdt-v3", help="Model ID for STT B")
    parser.add_argument("--stt-b-path", default="/v1/audio/transcriptions", help="STT B path")

    parser.add_argument(
        "--audio-dir", default=None, help="Directory with <id>.wav reference files for STT A/B"
    )
    parser.add_argument(
        "--stt-manifest",
        default=None,
        help="Optional JSON manifest [{id, language, text, wav_path}, ...] for STT A/B",
    )
    parser.add_argument(
        "--out-dir",
        default="scratch/voice-ab",
        help="Output directory for listening .wav samples and reports (default: scratch/voice-ab)",
    )
    parser.add_argument("--out-json", default=None, help="Write JSON report to PATH")
    parser.add_argument("--out-md", default=None, help="Write Markdown report to PATH")
    parser.add_argument(
        "--timeout", type=float, default=120.0, help="HTTP timeout in seconds (default: 120)"
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        help="Run in deterministic offline mock mode (generates silent sample WAVs)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    tts_specs: list[tuple[str, str, str, str, str]] = []
    if args.tts_a or args.mock:
        tts_specs.append(
            (
                args.tts_a_name,
                args.tts_a or "http://127.0.0.1:20095",
                args.tts_a_model,
                args.tts_a_voice_de,
                args.tts_a_voice_en,
            )
        )
    if args.tts_b or args.mock:
        tts_specs.append(
            (
                args.tts_b_name,
                args.tts_b or "http://127.0.0.1:20096",
                args.tts_b_model,
                args.tts_b_voice_de,
                args.tts_b_voice_en,
            )
        )

    tts_results: list[dict[str, Any]] = []
    samples: list[dict[str, Any]] = []
    for name, spec, model, v_de, v_en in tts_specs:
        res = run_tts_benchmark(
            name=name,
            spec=spec,
            model=model,
            voice_de=v_de,
            voice_en=v_en,
            out_dir=out_dir,
            timeout=args.timeout,
            mock=args.mock,
        )
        tts_results.append(res)
        for item in res["items"]:
            samples.append(
                {
                    "engine": name,
                    "id": item["id"],
                    "language": item["language"],
                    "voice": item["voice"],
                    "sample_wav": item["sample_wav"],
                }
            )

    stt_specs: list[tuple[str, str, str, str]] = []
    if args.stt_a or args.mock:
        stt_specs.append(
            (
                args.stt_a_name,
                args.stt_a or "http://127.0.0.1:20090",
                args.stt_a_path,
                args.stt_a_model,
            )
        )
    if args.stt_b or args.mock:
        stt_specs.append(
            (
                args.stt_b_name,
                args.stt_b or "http://127.0.0.1:20091",
                args.stt_b_path,
                args.stt_b_model,
            )
        )

    stt_results: list[dict[str, Any]] = []
    if stt_specs:
        corpus_items = _load_stt_corpus(
            Path(args.audio_dir) if args.audio_dir else None,
            Path(args.stt_manifest) if args.stt_manifest else None,
            tts_results[0]["items"] if tts_results else None,
            out_dir,
            mock=args.mock,
        )
        for name, spec, api_path, model in stt_specs:
            stt_results.append(
                run_stt_benchmark(
                    name=name,
                    spec=spec,
                    api_path=api_path,
                    model=model,
                    corpus_items=corpus_items,
                    timeout=args.timeout,
                    mock=args.mock,
                )
            )

    if not tts_results and not stt_results:
        parser.error("Provide at least one --tts-a/--tts-b or --stt-a/--stt-b target (or --mock)")

    report: dict[str, Any] = {
        "corpus_size": len(CORPUS),
        "tts": tts_results,
        "stt": stt_results,
        "samples": samples,
    }
    md = format_markdown_report(report)

    out_json = Path(args.out_json) if args.out_json else (out_dir / "voice_ab_report.json")
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    out_md = Path(args.out_md) if args.out_md else (out_dir / "voice_ab_report.md")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md, encoding="utf-8")

    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
