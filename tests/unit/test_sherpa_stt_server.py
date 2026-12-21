"""Offline unit tests for mypai.inference.sherpa_stt_server."""

from __future__ import annotations

import io
import struct
import subprocess
import sys
import types
import wave
from pathlib import Path
from typing import Any

import numpy as np
import pytest
from starlette.testclient import TestClient

from mypai.inference import sherpa_stt_server as stt


def _make_wav_bytes(
    *,
    sample_rate: int = 16000,
    duration_sec: float = 0.5,
    channels: int = 1,
    sampwidth: int = 2,
    freq: float = 440.0,
) -> bytes:
    """Generate a valid in-memory PCM WAV byte payload."""
    n_frames = int(sample_rate * duration_sec)
    t = np.arange(n_frames, dtype=np.float32) / float(sample_rate)
    tone = 0.25 * np.sin(2.0 * np.pi * freq * t)
    if channels > 1:
        tone = np.repeat(tone[:, None], channels, axis=1).reshape(-1)

    if sampwidth == 1:
        raw = np.clip((tone * 127.0) + 128.0, 0, 255).astype(np.uint8).tobytes()
    elif sampwidth == 2:
        raw = np.clip(tone * 32767.0, -32768, 32767).astype("<i2").tobytes()
    elif sampwidth == 3:
        vals = np.clip(tone * 8388607.0, -8388608, 8388607).astype(np.int32)
        out = bytearray()
        for v in vals:
            out.extend(struct.pack("<i", int(v))[:3])
        raw = bytes(out)
    elif sampwidth == 4:
        raw = np.clip(tone * 2147483647.0, -2147483648, 2147483647).astype("<i4").tobytes()
    else:
        raise ValueError(f"Unsupported sampwidth={sampwidth}")

    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(channels)
        wf.setsampwidth(sampwidth)
        wf.setframerate(sample_rate)
        wf.writeframes(raw)
    return buf.getvalue()


class _FakeStream:
    def __init__(self) -> None:
        self.sample_rate: int = 0
        self.samples: np.ndarray = np.zeros(0, dtype=np.float32)
        self.result: Any = types.SimpleNamespace(text="")

    def accept_waveform(self, sample_rate: int, samples: np.ndarray) -> None:
        self.sample_rate = sample_rate
        self.samples = np.asarray(samples, dtype=np.float32)


class _FakeRecognizer:
    def __init__(self, texts: list[str] | None = None, *, fail: bool = False) -> None:
        self.texts = list(texts) if texts is not None else ["Hello world."]
        self.fail = fail
        self.calls: list[tuple[int, int]] = []

    def create_stream(self) -> _FakeStream:
        return _FakeStream()

    def decode_stream(self, stream: _FakeStream) -> None:
        if self.fail:
            raise RuntimeError("boom during decode")
        idx = len(self.calls)
        self.calls.append((stream.sample_rate, int(stream.samples.size)))
        text = self.texts[idx] if idx < len(self.texts) else self.texts[-1]
        stream.result = types.SimpleNamespace(text=text)


def _make_fake_engine(
    texts: list[str] | None = None,
    *,
    max_chunk_seconds: float = 30.0,
    fail: bool = False,
) -> tuple[stt.SherpaSttEngine, _FakeRecognizer]:
    rec = _FakeRecognizer(texts=texts, fail=fail)
    engine = stt.SherpaSttEngine(
        model_dir="/models/parakeet-tdt-0.6b-v3-int8",
        num_threads=8,
        model_alias="parakeet-tdt-0.6b-v3",
        max_chunk_seconds=max_chunk_seconds,
        recognizer=rec,
    )
    return engine, rec


def test_health_and_models_endpoints() -> None:
    engine, _ = _make_fake_engine()
    client = TestClient(stt.create_app(engine))

    r_health = client.get("/health")
    assert r_health.status_code == 200
    body = r_health.json()
    assert body == {
        "status": "ok",
        "engine": "sherpa-onnx",
        "provider": "cpu",
        "model": "parakeet-tdt-0.6b-v3",
        "model_dir": "/models/parakeet-tdt-0.6b-v3-int8",
        "num_threads": 8,
        "max_chunk_seconds": 30.0,
    }

    r_models = client.get("/v1/models")
    assert r_models.status_code == 200
    ids = [item["id"] for item in r_models.json()["data"]]
    assert ids == ["parakeet-tdt-0.6b-v3", "parakeet-tdt-v3", "whisper-1"]


def test_transcriptions_json_verbose_text_srt_vtt() -> None:
    engine, rec = _make_fake_engine(["Alles hat ein Ende, nur die Wurst hat zwei."])
    client = TestClient(stt.create_app(engine))
    wav_bytes = _make_wav_bytes(sample_rate=16000, duration_sec=1.25)

    # Default JSON
    r_json = client.post(
        "/v1/audio/transcriptions",
        data={"model": "whisper-1", "language": "de", "prompt": "ignored hint"},
        files={"file": ("de.wav", wav_bytes, "audio/wav")},
    )
    assert r_json.status_code == 200
    assert r_json.json() == {"text": "Alles hat ein Ende, nur die Wurst hat zwei."}
    assert rec.calls[-1] == (16000, 20000)

    # verbose_json (used by mypai/gateway/media.py)
    r_verbose = client.post(
        "/v1/audio/transcriptions",
        data={"model": "parakeet-tdt-v3", "response_format": "verbose_json"},
        files={"file": ("de.wav", wav_bytes, "audio/wav")},
    )
    assert r_verbose.status_code == 200
    vbody = r_verbose.json()
    assert vbody["task"] == "transcribe"
    assert vbody["language"] == "auto"
    assert vbody["duration"] == pytest.approx(1.25, abs=0.01)
    assert vbody["text"] == "Alles hat ein Ende, nur die Wurst hat zwei."
    assert len(vbody["segments"]) == 1
    assert vbody["segments"][0]["start"] == 0.0
    assert vbody["segments"][0]["end"] == pytest.approx(1.25, abs=0.01)

    # text
    r_text = client.post(
        "/v1/audio/transcriptions",
        data={"response_format": "text"},
        files={"file": ("de.wav", wav_bytes, "audio/wav")},
    )
    assert r_text.status_code == 200
    assert r_text.text == "Alles hat ein Ende, nur die Wurst hat zwei."

    # srt
    r_srt = client.post(
        "/v1/audio/transcriptions",
        data={"response_format": "srt"},
        files={"file": ("de.wav", wav_bytes, "audio/wav")},
    )
    assert r_srt.status_code == 200
    assert "00:00:00,000 --> 00:00:01,250" in r_srt.text
    assert "Alles hat ein Ende" in r_srt.text

    # vtt
    r_vtt = client.post(
        "/v1/audio/transcriptions",
        data={"response_format": "vtt"},
        files={"file": ("de.wav", wav_bytes, "audio/wav")},
    )
    assert r_vtt.status_code == 200
    assert r_vtt.text.startswith("WEBVTT")
    assert "00:00:00.000 --> 00:00:01.250" in r_vtt.text


def test_transcriptions_error_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    engine, _ = _make_fake_engine()
    client = TestClient(stt.create_app(engine))
    wav_bytes = _make_wav_bytes(duration_sec=0.2)

    # Missing file
    r_missing = client.post("/v1/audio/transcriptions", data={"model": "whisper-1"})
    assert r_missing.status_code == 400
    assert "file" in r_missing.json()["error"]["message"].lower()

    # Empty file
    r_empty = client.post(
        "/v1/audio/transcriptions",
        files={"file": ("empty.wav", b"", "audio/wav")},
    )
    assert r_empty.status_code == 400
    assert "empty" in r_empty.json()["error"]["message"].lower()

    # Unsupported response_format
    r_fmt = client.post(
        "/v1/audio/transcriptions",
        data={"response_format": "xml"},
        files={"file": ("a.wav", wav_bytes, "audio/wav")},
    )
    assert r_fmt.status_code == 400
    assert "response_format" in r_fmt.json()["error"]["message"]

    # Oversized upload
    monkeypatch.setattr(stt, "MAX_UPLOAD_BYTES", 100)
    r_big = client.post(
        "/v1/audio/transcriptions",
        files={"file": ("big.wav", wav_bytes, "audio/wav")},
    )
    assert r_big.status_code == 413

    # Corrupt audio (force decode error)
    monkeypatch.setattr(stt, "MAX_UPLOAD_BYTES", 10_000_000)

    def _fail_decode(*_args: Any, **_kwargs: Any) -> tuple[np.ndarray, int]:
        raise stt.AudioDecodeError("corrupt payload")

    monkeypatch.setattr(stt, "decode_audio_bytes", _fail_decode)
    r_corrupt = client.post(
        "/v1/audio/transcriptions",
        files={"file": ("bad.ogg", b"not-audio", "audio/ogg")},
    )
    assert r_corrupt.status_code == 400
    assert "corrupt payload" in r_corrupt.json()["error"]["message"]

    # Engine runtime exception -> 500
    bad_engine, _ = _make_fake_engine(fail=True)
    bad_client = TestClient(stt.create_app(bad_engine))
    monkeypatch.setattr(
        stt,
        "decode_audio_bytes",
        lambda *_a, **_k: (np.zeros(1600, dtype=np.float32), 16000),
    )
    r_500 = bad_client.post(
        "/v1/audio/transcriptions",
        files={"file": ("ok.wav", wav_bytes, "audio/wav")},
    )
    assert r_500.status_code == 500
    assert "boom during decode" in r_500.json()["error"]["message"]


def test_decode_audio_wav_variants_and_ffmpeg_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    # 8-bit, 16-bit stereo, 24-bit, 32-bit PCM WAV via stdlib
    for width, channels in ((1, 1), (2, 2), (3, 1), (4, 1)):
        payload = _make_wav_bytes(
            sample_rate=24000, duration_sec=0.1, channels=channels, sampwidth=width
        )
        samples, sr = stt.decode_audio_bytes(payload, filename="test.wav")
        assert sr == 24000
        assert samples.ndim == 1
        assert samples.dtype == np.float32
        assert samples.size == 2400

    with pytest.raises(stt.AudioDecodeError):
        stt.decode_audio_bytes(b"", filename="empty.wav")

    # Non-WAV payload triggers ffmpeg fallback when soundfile fails
    monkeypatch.setattr(
        stt, "_decode_with_soundfile", lambda _b: (_ for _ in ()).throw(RuntimeError("no sf"))
    )
    monkeypatch.setattr(stt.shutil, "which", lambda _name: "/usr/bin/ffmpeg")

    seen_cmd: list[str] = []
    expected_pcm = np.linspace(-0.5, 0.5, 1600, dtype="<f4")

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        seen_cmd.extend(cmd)
        # Input temp file must exist while ffmpeg runs
        in_path = Path(cmd[cmd.index("-i") + 1])
        assert in_path.is_file()
        assert in_path.suffix == ".m4a"
        return subprocess.CompletedProcess(cmd, 0, stdout=expected_pcm.tobytes(), stderr=b"")

    monkeypatch.setattr(stt.subprocess, "run", _fake_run)
    samples, sr = stt.decode_audio_bytes(b"FAKE_M4A_DATA", filename="voice_note.m4a")
    assert sr == 16000
    assert np.allclose(samples, expected_pcm)
    # Temp file cleaned up after decode
    tmp_input = Path(seen_cmd[seen_cmd.index("-i") + 1])
    assert not tmp_input.exists()

    # ffmpeg failure surfaces clean AudioDecodeError
    def _fake_fail(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(cmd, 1, stdout=b"", stderr=b"Invalid data")

    monkeypatch.setattr(stt.subprocess, "run", _fake_fail)
    with pytest.raises(stt.AudioDecodeError, match="Invalid data"):
        stt.decode_audio_bytes(b"BAD_M4A", filename="bad.m4a")


def test_chunk_audio_splits_at_silence_valley_and_preserves_samples() -> None:
    sr = 16000
    # 10s signal with silence around 4.5s..5.0s; max_chunk_seconds=5.5, search_window=2.0
    t = np.arange(10 * sr, dtype=np.float32) / sr
    signal = 0.4 * np.sin(2.0 * np.pi * 220.0 * t)
    signal[int(4.5 * sr) : int(5.0 * sr)] = 0.0

    chunks = stt.chunk_audio(signal, sr, max_chunk_seconds=5.5, search_window_seconds=2.0)
    assert len(chunks) == 2
    assert chunks[0][0] == 0.0
    # Split point should fall inside the [4.5s, 5.0s] silence valley
    assert 4.5 <= chunks[1][0] <= 5.0
    # Exact sample count preserved without dropping/duplicating frames
    reconstructed = np.concatenate([c for _, c in chunks])
    assert reconstructed.size == signal.size
    assert np.array_equal(reconstructed, signal)

    # Multi-chunk engine transcribe merges segments cleanly
    engine, rec = _make_fake_engine(["First sentence.", "Second sentence."], max_chunk_seconds=5.5)
    out = engine.transcribe(signal, sr, language="en")
    assert len(rec.calls) == 2
    assert out.text == "First sentence. Second sentence."
    assert out.language == "en"
    assert out.duration == pytest.approx(10.0, abs=0.01)
    assert len(out.segments) == 2
    assert out.segments[0].start == 0.0
    assert 4.5 <= out.segments[1].start <= 5.0


def test_resolve_transducer_files_and_cpu_provider_init(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Missing directory fails clearly
    with pytest.raises(FileNotFoundError, match="model directory not found"):
        stt.resolve_transducer_files(tmp_path / "does-not-exist")

    # Missing required file fails clearly
    incomplete = tmp_path / "incomplete"
    incomplete.mkdir()
    (incomplete / "tokens.txt").write_text("a\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="encoder"):
        stt.resolve_transducer_files(incomplete)

    # Prefers .int8.onnx when present
    model_dir = tmp_path / "parakeet"
    model_dir.mkdir()
    for fname in ("encoder.int8.onnx", "decoder.int8.onnx", "joiner.int8.onnx", "tokens.txt"):
        (model_dir / fname).write_bytes(b"stub")
    files = stt.resolve_transducer_files(model_dir)
    assert files["encoder"].name == "encoder.int8.onnx"
    assert files["tokens"].name == "tokens.txt"

    # Mock sherpa_onnx.OfflineRecognizer.from_transducer to assert strict CPU provider
    captured: dict[str, Any] = {}

    class _MockOfflineRecognizer:
        @staticmethod
        def from_transducer(**kwargs: Any) -> _FakeRecognizer:
            captured.update(kwargs)
            return _FakeRecognizer()

    fake_mod = types.SimpleNamespace(OfflineRecognizer=_MockOfflineRecognizer)
    monkeypatch.setitem(sys.modules, "sherpa_onnx", fake_mod)

    engine = stt.SherpaSttEngine(model_dir=model_dir, num_threads=6)
    assert engine.num_threads == 6
    assert captured["provider"] == "cpu"
    assert captured["num_threads"] == 6
    assert captured["model_type"] == "nemo_transducer"
    assert captured["decoding_method"] == "greedy_search"
    assert captured["encoder"] == str(model_dir / "encoder.int8.onnx")


def test_cli_arg_parser_and_one_shot_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = stt.build_arg_parser()
    defaults = parser.parse_args([])
    assert defaults.host == "127.0.0.1"
    assert defaults.port == 20090
    assert defaults.threads == 6
    assert defaults.model_type == "nemo_transducer"
    assert defaults.max_chunk_seconds == 30.0
    assert defaults.server is False

    custom = parser.parse_args(
        [
            "--server",
            "--host",
            "0.0.0.0",
            "--port",
            "20190",
            "--threads",
            "4",
            "--model-dir",
            "/tmp/m",
            "--max-chunk-seconds",
            "45",
        ]
    )
    assert custom.server is True
    assert custom.host == "0.0.0.0"
    assert custom.port == 20190
    assert custom.threads == 4
    assert custom.model_dir == "/tmp/m"
    assert custom.max_chunk_seconds == 45.0

    # One-shot CLI transcription mode
    wav_path = tmp_path / "sample.wav"
    wav_path.write_bytes(_make_wav_bytes(duration_sec=0.3))
    fake_engine, _ = _make_fake_engine(["CLI test output."])
    monkeypatch.setattr(stt, "SherpaSttEngine", lambda **_kwargs: fake_engine)

    rc = stt.main([str(wav_path), "--language", "en"])
    assert rc == 0
    assert capsys.readouterr().out.strip() == "CLI test output."

    # Missing file returns exit code 1
    rc_missing = stt.main([str(tmp_path / "missing.wav")])
    assert rc_missing == 1
