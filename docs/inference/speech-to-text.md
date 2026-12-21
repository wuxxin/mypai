# Local Speech-to-Text Service Guide (`sherpa-onnx` CPU)

`local-stt.service` (defined in `local-inference.yml`, served on `127.0.0.1:20090`) runs a CPU-only OpenAI-compatible Speech-to-Text (STT) server backed by [`sherpa-onnx`](https://github.com/k2-fsa/sherpa-onnx) and NVIDIA **Parakeet-TDT-0.6B-v3** (INT8 ONNX).

- **Launcher & Implementation:** `bin/sherpa-stt-ctl` → `src/mypai/inference/sherpa_stt_server.py` (mirrors `bin/kokoro-ctl` on `:20095`).
- **Model Bundle:** `/data/public/machine-learning/models/speech-to-text/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` (`csukuangfj/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8`, ~670 MB total across `encoder.int8.onnx`, `decoder.int8.onnx`, `joiner.int8.onnx`, `tokens.txt`).
- **Arch Packages:** `sherpa-onnx`, `python-sherpa-onnx`, `python-onnxruntime-cpu`, `python-soundfile`, `python-starlette`, `python-uvicorn`, `python-multipart`, `ffmpeg`.
- **Execution Profile:** Strictly CPU (`provider="cpu"`, `--threads 6`, `OMP_NUM_THREADS=6`, `OMP_WAIT_POLICY=PASSIVE`), `capabilities.hardware: false` (`PrivateDevices=yes`, `PrivateIPC=yes`), reclaiming iGPU `Vulkan0` VRAM while running **17–21× faster than real-time** on Ryzen 7 PRO 5750G without starving the desktop compositor.

## Architecture & Endpoints (Port `20090`)

`local-router` (`:21080`) proxies `POST /v1/audio/transcriptions` transparently to `http://127.0.0.1:20090/v1/audio/transcriptions`. Direct endpoints exposed by `sherpa-stt-ctl --server`:

| Endpoint | Method | Purpose |
| :--- | :--- | :--- |
| `/v1/audio/transcriptions` | `POST` | OpenAI-compatible multipart/form-data transcription (`file`, optional `model`, `language`, `prompt`, `response_format`) |
| `/v1/models` | `GET` | OpenAI model list (`parakeet-tdt-0.6b-v3`, `parakeet-tdt-v3`, `whisper-1`) |
| `/health` | `GET` | Health status, engine metadata, model directory, thread count, and chunk limit |

### Response Formats

The `response_format` multipart field supports:

- `json` (default): `{"text": "..."}`
- `verbose_json`: `{"task": "transcribe", "language": "...", "duration": <seconds>, "text": "...", "segments": [{"id", "start", "end", "text"}]}` (used by `mypai-principal-gateway` Signal voice notes)
- `text`: Plain UTF-8 transcript string
- `srt`: SubRip subtitle format
- `vtt`: WebVTT subtitle format

### Supported Languages

NVIDIA Parakeet-TDT-0.6B-v3 natively transcribes and auto-handles **25 European languages** (including **German `de`** and **English `en`**) with automatic punctuation and capitalization—no per-request model swap is required.

### Supported Audio Input Formats

`sherpa_stt_server.py` decodes incoming uploads via a three-stage pipeline:

1. **Standard PCM WAV** (`RIFF`/`WAVE`): decoded directly in-process via Python stdlib `wave` (zero subprocess overhead).
2. **WAV / FLAC / OGG / Opus**: decoded in-process via `python-soundfile` (`libsndfile`).
3. **All other containers & codecs** (`.mp3`, `.m4a`, `.aac`, `.mp4`, `.webm`, `.mkv`, `.amr`, etc.): transcoded via host `ffmpeg` to 16 kHz mono 32-bit float PCM (`-ar 16000 -ac 1 -f f32le`) using a temporary file so non-seekable MP4/M4A containers (e.g. Signal voice notes) decode reliably.

### Automatic Long-Audio Chunking

NeMo Conformer encoders have a finite relative-attention sequence limit (~400 seconds / 5,000 frames) and quadratic memory growth on very long recordings. To guarantee bounded RAM and linear latency on arbitrary audio lengths, `sherpa-stt-ctl` automatically splits recordings longer than `--max-chunk-seconds` (default `30` seconds) at the lowest-RMS 50 ms energy valley within the trailing 5-second search window, then stitches the chunk transcripts and timestamps together.

## CLI Usage

```bash
# Run as OpenAI-compatible HTTP server (systemd unit default)
sherpa-stt-ctl --server --host 127.0.0.1 --port 20090 --threads 6

# One-shot CLI transcription
sherpa-stt-ctl /data/public/machine-learning/models/speech-to-text/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/test_wavs/de.wav

# Verify Arch Linux Python & ffmpeg dependencies
sherpa-stt-ctl --check-deps
```

### Quick API Verification

```bash
curl -sf http://127.0.0.1:20090/health

curl -sf -X POST http://127.0.0.1:20090/v1/audio/transcriptions \
  -F "file=@/data/public/machine-learning/models/speech-to-text/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8/test_wavs/de.wav" \
  -F "response_format=verbose_json"
```

## Security & Confinement

Defined in `local-inference.yml` under `local-inference.slice`:

- **Zero GPU / Device Access:** `capabilities.hardware: false` and `capabilities.ipc_share: false` (`PrivateDevices=yes`, `PrivateIPC=yes`), with zero Vulkan/ROCm/HIP environment variables.
- **CPU Threadpool Guardrail:** `OMP_NUM_THREADS=6` (matching `--threads 6`) and `OMP_WAIT_POLICY=PASSIVE` prevent OpenMP busy-spinning or desktop starvation while preserving 18–19× real-time DE/EN latency (`de.wav`: 152.5 ms, `en.wav`: 202.0 ms).
- **Read-Only Model Mount:** `/data/public/machine-learning` is bind-mounted read-only (`BindReadOnlyPaths=`).
- **Systemd Hardening:** `ProtectProc=invisible`, `RestrictNamespaces=yes`, `RestrictSUIDSGID=yes`, `SystemCallArchitectures=native`, `UnsetEnvironment=XDG_RUNTIME_DIR`, and masked system D-Bus socket.

## Benchmark: CPU `sherpa-onnx` vs. Previous iGPU `whisper-server`

Measured on AMD Ryzen 7 PRO 5750G (8 cores / 16 threads, Radeon iGPU `Vulkan0`), 3-run averages comparing previous live iGPU `whisper-server` (`ggml-large-v3-turbo-q5_0.bin`) against CPU `sherpa-onnx` (`parakeet-tdt-0.6b-v3-int8`, `num_threads=8`, `provider="cpu"`):

| Sample | Duration | Previous iGPU `whisper-server` | CPU `sherpa-onnx` (`t=8`) | Speedup | CPU Speed (×RT) |
| :--- | :---: | :---: | :---: | :---: | :---: |
| `test_de` (`de.wav`) | 2.75 s | 4,210 ms | **162 ms** | **26.0×** | 17.0× |
| `test_en` (`en.wav`) | 3.85 s | 4,242 ms | **218 ms** | **19.5×** | 17.7× |
| `de_short` (Kokoro DE) | 6.70 s | 4,341 ms | **330 ms** | **13.2×** | 20.3× |
| `en_short` (Kokoro EN) | 9.45 s | 4,291 ms | **437 ms** | **9.8×** | 21.6× |
| `de_long` (Kokoro DE) | 25.85 s | 4,899 ms | **1,195 ms** | **4.1×** | 21.6× |
| `en_long` (Kokoro EN) | 31.07 s | 6,846 ms | **1,513 ms** | **4.5×** | 20.5× |
| `en_real_45s` (1892 speech OGG) | 45.03 s | 7,147 ms | **2,404 ms** | **3.0×** | 18.7× |

Model cold-load time is ~1.9 s with ~1.8 GiB peak host RAM and **0 MiB GPU VRAM**.
