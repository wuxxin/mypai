# Local Voice & Audio Stack (`local-stt` `:20090`, `local-tts` `:20095`, Dictation & Realtime Voice)

MyPAI's voice pipeline executes speech-to-text, text-to-speech, transcript cleanup, audio briefings, and full-duplex WebUI Realtime Voice **100% locally on CPU (`0 MiB` GPU VRAM)** with `OMP_WAIT_POLICY=PASSIVE` so desktop rendering and dGPU Strata inference stay uncontended.

---

## 1. `local-stt` (`:20090`, CPU `sherpa-onnx` Parakeet-TDT-0.6B-v3)

`local-stt.service` runs `bin/sherpa-stt-ctl --server` (`src/mypai/inference/sherpa_stt_server.py`) inside `local-inference.slice` with `capabilities.hardware: false` (`PrivateDevices=yes`, `PrivateIPC=yes`), `OMP_NUM_THREADS=6`, and `OMP_WAIT_POLICY=PASSIVE`.

- **Model bundle:** `/data/public/machine-learning/models/speech-to-text/sherpa-onnx-nemo-parakeet-tdt-0.6b-v3-int8` (`encoder.int8.onnx`, `decoder.int8.onnx`, `joiner.int8.onnx`, `tokens.txt`), downloaded via `local-download active-models --only stt`.
- **Capabilities:** Auto-detects and punctuates **25 European languages** (including German `de` and English `en`) at **17–21× real-time** on Ryzen 7 PRO 5750G (`~162–218 ms` on short clips, freeing `~791 MiB` iGPU VRAM compared to the retired `whisper-server`).
- **3-stage audio decode:** In-process stdlib `wave` for PCM WAV → `python-soundfile` for FLAC/OGG/Opus → `ffmpeg` transcoding to 16 kHz mono `f32le` for `.mp3`, `.m4a`, `.aac`, `.mp4`, `.webm`, `.amr` (such as Signal voice notes).
- **Valley-RMS auto-chunking:** Splits audio longer than `--max-chunk-seconds` (`30 s`) at the lowest-RMS 50 ms valley in the trailing 5 s window to avoid Conformer attention limits and stitch timestamps cleanly.
- **Endpoints:** `POST /v1/audio/transcriptions` (`json`, `verbose_json`, `text`, `srt`, `vtt`), `GET /v1/models` (`parakeet-tdt-0.6b-v3`, `parakeet-tdt-v3`, `whisper-1`), and `GET /health`.

```bash
# Quick CLI and health verification
sherpa-stt-ctl --check-deps
curl -sf http://127.0.0.1:20090/health | jq
```

---

## 2. `local-tts` (`:20095`, CPU `kokoro-onnx` 82M)

`local-tts.service` runs `bin/kokoro-ctl --server` (`src/mypai/inference/kokoro_ctl.py`) inside `local-inference.slice` with `capabilities.hardware: false`, `OMP_NUM_THREADS=8`, and `OMP_WAIT_POLICY=PASSIVE` (`~84 MiB` RSS steady, `~4.6×` real-time, DE WER `0.050`).

- **Model bundle:** `/data/public/machine-learning/models/text-to-speech/kokoro-onnx` (`model.onnx`, `tokenizer.json`, `voices/*.bin`), downloaded via `local-download active-models --only tts`.
- **Automatic DE/EN routing & defaults (`config/inference/router.yml`):** When `voice` is omitted, `local-router` detects language (`de` → `df_victoria`, `en` → `af_heart`; supports `dm_martin`, `dm_heinrich`, `df_anna`, `df_kerstin`, `af_bella`, `af_sarah`, `bf_emma`, `am_adam`, `am_michael`, `bm_george`, plus OpenAI aliases `alloy`..`shimmer`).
- **Advanced synthesis features:**

  - **Voice blending:** `"voice": "df_kerstin(0.6)+dm_martin(0.4)"` or `POST /v1/audio/voices/combine`.
  - **Multi-speaker & pause tags:** `[voice:df_victoria] ... [pause:600ms] [voice:dm_martin] ...` (used by `local-media briefing --style dialogue`).
  - **Low-latency streaming & compression:** `stream: true` (`pcm`, `<250 ms` TTFA) and pipe-only `wav` / `mp3` / `opus` transcoding in `local-router` (`mp3` used for Signal voice notes; `pcm` 24 kHz used by Realtime Voice).

```bash
kokoro-ctl --check-deps
kokoro-ctl --list-voices
curl -sf http://127.0.0.1:20095/health | jq
```

---

## 3. Integrated Voice Pipelines (`Dictations`, `Briefings`, `Realtime Voice`)

### 1. Dictation & Cleanup (`POST /v1/audio/dictations`, `local-media dictate`)

`src/mypai/inference/dictation.py` transcribes speech via CPU `sherpa-onnx` (`:20090`) and passes raw text to iGPU `local-tiny` (`:20081`, `nanbeige4.3-3b`, `reasoning_budget=0`) for punctuation, filler removal, and formatting (`style`: `clean | verbatim | notes`, `language`: `en | de | auto`, optional `vocabulary`).

- **Fail-safe guarantee:** If `local-tiny` times out (`15 s`), is offline, or returns empty output, `/v1/audio/dictations` returns `raw_text` as `text` with `cleanup_fallback: true`.
- **Legacy fallback purged:** Gateway `media.py` calls `:21080/v1/audio/dictations` directly (temporary `404/405/501` legacy fallback removed in Phase 14).

### 2. Audio Briefings (`local-media briefing` & `multimodal-ingest`)

`local-media briefing` summarizes documents or notes with Strata (`qwen3.8-flash-next`, or a passed `--script-file`) into natural spoken `solo` (`df_victoria` / `af_heart`) or `dialogue` (`df_victoria` + `dm_martin` / `af_heart` + `am_adam`) scripts rendered via Kokoro into `mp3` / `opus` / `wav`:

```bash
local-media briefing --lang de --style solo --input notes.md -o scratch/briefing.mp3
```

### 3. Bidirectional Realtime Voice (`WS /v1/realtime` ↔ Gateway `WS /ui/voice/realtime`)

```mermaid
sequenceDiagram
    autonumber
    actor P as Principal (Svelte 5 Chat Voice Mode)
    participant GW as Gateway WS /ui/voice/realtime (:22085)
    participant GSC as GSConnect (Bridge D-Bus)
    participant RT as Router WS /v1/realtime (:21080)
    participant STT as sherpa-stt (:20090)
    participant LLM as Strata (:20080)
    participant TTS as kokoro-ctl (:20095)

    P->>GW: WebSocket upgrade (UI Cookie + same-origin Origin)
    GW->>GSC: media_pause (if voice.auto_pause_mobile_media=true)
    GW->>RT: Loopback WS connect + initial session.update (read-only PIM + Attention context)
    loop Full-Duplex PCM16 16 kHz Audio
        P->>GW: input_audio_buffer.append (base64 PCM16 16 kHz)
        GW->>RT: Forward frame (VAD: silero_vad.onnx 512-sample / 32 ms)
        RT-->>GW: input_audio_buffer.speech_started (cancels active turn on barge-in!)
        RT->>STT: Committed speech WAV
        STT-->>RT: Transcript
        RT->>LLM: Streaming chat completions (max 20 history msgs)
        LLM-->>RT: Delta -> ClauseChunker
        RT->>TTS: Clause PCM16 24 kHz stream
        TTS-->>RT: Audio chunks
        RT-->>GW: response.audio.delta + transcript deltas -> P
    end
```

- **Silero VAD ONNX (`silero_vad.onnx`):** Configured at `/data/public/machine-learning/models/speech-to-text/silero-vad/silero_vad.onnx` (`local-download active-models` fetches it cleanly; if missing, `VoiceActivityDetector` falls back safely to RMS energy VAD).
- **Auth & CSWSH boundary:** Gateway `WS /ui/voice/realtime` (`src/mypai/gateway/routes/voice.py`) validates both the `mypai_ui_session` cookie and strict same-origin `Origin` before `websocket.accept()`; router `WS /v1/realtime` validates loopback peer IP and loopback `Origin` before `websocket.accept()`.
- **Instant barge-in & Chat handoff:** New user speech detected by VAD (or client `response.cancel`) cancels active Strata/Kokoro tasks immediately (`response.done` `status: "cancelled"`). WebUI Voice Mode provides a 1-click **Continue in Chat** action forwarding the spoken transcript into `principal-chat`.

---

## 4. German TTS Evaluation: Marmalade TTS / Thorsten vs. `kokoro-onnx` (Phase 19)

Phase 19 evaluated F-Droid **Marmalade TTS** and the **Thorsten-Voice** German voice ecosystem as candidates against the active CPU `kokoro-onnx` backend (`:20095`, logical alias `tts`).

### Architecture & Licensing Findings

- **Marmalade TTS (`maxwhipw/marmalade-tts-android` on F-Droid, `maxwhipw/marmalade-tts` CLI):** GPL-3.0-or-later open-source Android drop-in TTS replacement and companion desktop CLI wrapping local offline neural engines (**Pocket TTS**, **Kokoro**, **Piper**, **Matcha**, **Coqui**). As of Marmalade v2.0.0, **Pocket TTS** became the primary on-device mobile engine and phased out unofficial Kokoro German voice clones in favor of explicitly consented speakers — using **Thorsten** (`Thorsten-Voice`, 44.1 kHz recordings with treble tuning) for German.
- **Thorsten-Voice German VITS Models (`de_DE-thorsten`):** Created by Thorsten Müller under permissive **CC0 / MIT** licensing (safe for both private and commercial use), exported as Piper VITS ONNX models and supported in **sherpa-onnx** (Apache-2.0):

  - `de_DE-thorsten-low` (`~22–25 MiB` ONNX, lightweight / IoT)
  - `de_DE-thorsten-medium` (`~60–65 MiB` ONNX, `22.05 kHz`)
  - `de_DE-thorsten-high` (`~108.6 MiB` ONNX, `22.05 kHz`, **already staged locally** at `/data/public/machine-learning/models/text-to-speech/piper/de_DE-thorsten-high.onnx` + `.onnx.json`)
  - `de_DE-thorsten_emotional-medium` (`~60–65 MiB` ONNX, multi-emotion style tags)

- **Host Runtime Note (`sherpa-onnx` v2.0.4):** The installed Arch `sherpa-onnx-offline-tts` v2.0.4 binary deprecated `--vits-data-dir` / bundled `espeak-ng` phonemization in favor of explicit lexicons or `GenerationConfig.phoneme_codepoints`. For direct reproducible benchmarking of Piper VITS ONNX models without extra dependencies, `tools/benchmarks/bench_tts_de.py` encodes German IPA via system `espeak-ng --ipa=3 -v de` and runs `onnxruntime` CPU inference directly against `de_DE-thorsten-high.onnx` (and also exposes `--candidate-cli` for `piper` / `marmalade-tts` / `sherpa-onnx` comparisons).

### Trade-Off Matrix

| Dimension | `kokoro-onnx` (Current `local-tts`) | Piper / Thorsten `high` (VITS ONNX) | Marmalade Pocket TTS (German Thorsten) |
| :--- | :--- | :--- | :--- |
| **Voice License** | Apache-2.0 weights (community DE fine-tunes) | **CC0 / MIT** (`Thorsten-Voice`) | **CC0 / MIT** speaker + GPL-3.0 app wrapper |
| **Sample Rate** | `24 kHz` | `22.05 kHz` | `24 kHz` (44.1 kHz source training) |
| **Voices (DE)** | Multiple (`df_victoria`, `dm_martin`, `df_kerstin`, `dm_heinrich`, `df_anna`, `df_eva`, `dm_bernd`) + blending | Single male speaker (`thorsten`; separate `emotional` model) | Single consented male speaker (`thorsten`) |
| **Streaming / Pause Tags** | Built-in `stream: true` (`<250 ms` TTFA) + `[voice:...]` / `[pause:...]` | Non-streaming per sentence (fast CPU VITS) | Mobile-first; desktop server still experimental |
| **Model Footprint** | `~310–321 MiB` ONNX + `voices/*.bin` | **`~108.6 MiB` ONNX** (medium `~63 MiB`) | Compact on-device pack |
| **Bilingual EN/DE** | Single server routes both DE and EN (`af_heart`, `df_victoria`, ...) | Separate English Piper model required | Per-language engine download |

### Reproducible Benchmark (`tools/benchmarks/bench_tts_de.py`)

The Phase 19 benchmark evaluates a 6-item German corpus (greetings/time, umlauts/`ß`, numbers/HTTP codes, prosody/questions, LifeOS reflection tone, and bilingual tech code-switching) and saves labeled WAV listening samples for Wave 2 Principal A/B review.

```bash
# Hermetic dry-run (CI / offline verification — zero network or model access)
uv run python tools/benchmarks/bench_tts_de.py --dry-run --out-dir scratch/bench-tts-de

# Live Wave 2 A/B comparison against local-router Kokoro + round-trip STT WER
/usr/bin/python3 tools/benchmarks/bench_tts_de.py \
    --router-url http://127.0.0.1:21080 \
    --kokoro-voices df_victoria,dm_martin \
    --thorsten-model /data/public/machine-learning/models/text-to-speech/piper/de_DE-thorsten-high.onnx \
    --with-stt \
    --out-dir scratch/bench-tts-de
```

Output artifacts in `--out-dir`:

- `summary.json`: machine-readable metrics (`mean_ttfb_ms`, `mean_total_ms`, `mean_cpu_ms`, `mean_rtf`, `mean_speedup_x_rt`, `rss_mib`, and optional `mean_wer` / `mean_cer`).
- `report.md`: Markdown comparison table ready for Wave 2 Principal A/B sign-off.
- `samples/<engine>/<id>.wav`: per-prompt listening WAVs for blind prosody/naturalness comparison.

### Phase 19 Wave 2 Live A/B Decision (2026-12-24)

Head-to-head live benchmark across the 6-prompt German corpus (round-trip STT via `local-stt` `parakeet-tdt-0.6b-v3-int8`):

| Engine / Voice | Mean TTFB (ms) | Mean Total (ms) | RTF | Speed | RSS (MiB) | Round-Trip WER | Round-Trip CER |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `kokoro_df_victoria` (`local-router` `kokoro-onnx`) | 1910.1 | 1910.7 | 0.2681 | 3.75x | resident | **0.1089** | **0.0416** |
| `piper_de_DE-thorsten-high` (`espeak-ng` + ONNX) | 1537.0 | 1537.0 | 0.2066 | 4.84x | 451.4 | **0.2150** | **0.0873** |

- **Principal decision:** **Keep `kokoro-onnx` (`local-tts` `:20095`)** behind logical alias `tts`. While Thorsten High was ~23% faster on raw CPU synthesis, Kokoro `df_victoria` delivered ~2x better German round-trip intelligibility (WER `0.109` vs. `0.215`, CER `0.042` vs. `0.087`) and keeps EN + DE inside a single resident service with zero `espeak-ng` runtime dependency. Temporary Thorsten ONNX weights and WAV samples in `scratch/tts-bench-de/` were deleted immediately after sign-off.
