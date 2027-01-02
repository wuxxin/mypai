# Local Inference Stack (`local-inference.yml`)

MyPAI's local inference plane runs inside a dedicated deny-by-default `sandbox-ctl` v2 container (`local-inference.yml`, slice `local-inference.slice`, target `local-inference.target`) with `xdg_runtime: false` and `dbus: false`. Every service binds strictly to `127.0.0.1` (`:20080–:21080`), fronted by `local-router` (`:21080`).

```mermaid
flowchart LR
    CLR["Harnesses · Gateway · Dagu · Zed"]
    RTR["local-router (:21080)"]
    STR["Strata v0.2.48 dGPU hip0 (:20080)"]
    TNY["local-tiny iGPU (:20081)"]
    EMB["local-embedding iGPU (:20082)"]
    FIM["local-fim (paused M23 :20083)"]
    STT["local-stt CPU (:20090)"]
    TTS["local-tts CPU (:20095)"]

    CLR --> RTR
    RTR --> STR & TNY & EMB & FIM & STT & TTS
```

---

## 1. Service Lineup, Ports & Logical Aliases

Every backend is addressed strictly by its **logical alias** in `config/inference/router.yml` (responses include `X-MyPAI-Resolved-Model`):

| Service | Port | Logical Alias | Engine & Model | Device / Isolation |
| :--- | :---: | :---: | :--- | :--- |
| **`local-router`** | `21080` | — | FastAPI / `uvicorn` (`src/mypai/inference/router.py`) | CPU (`hardware: false`, RO models & `pricing.yml`) |
| **`local-chat-strata`** | `20080` | `chat` | `strata` `v0.2.48` + `python-llguidance 1.11.0` (`qwen3.8-flash-next` + vision) | dGPU `gfx1100` (`hip0`, `concurrency=1`) |
| **`local-tiny`** | `20081` | `tiny` | `llama-server` (`Nanbeige4.3-3B-Q4_K_M`, `ggml 1.3.0` / `llama-cpp 1.2.0`) | iGPU `Vulkan0` (`0 MiB` dGPU) |
| **`local-embedding`** | `20082` | `embedding` | `llama-server` (`Qwen3-Embedding-0.6B-Q8_0`) | iGPU `Vulkan0` (`0 MiB` dGPU) |
| **`local-fim`** *(disabled M23)* | `20083` | `fim` | `llama-server` (`Qwen2.5-Coder-1.5B-Q4_K_M`, `f16` KV) | iGPU `Vulkan0` (`enabled: false` to free audio headroom) |
| **`local-stt`** | `20090` | `stt` | `bin/local-stt` (`parakeet-tdt-0.6b-v3-int8`) | CPU (`OMP_NUM_THREADS=6`, `PASSIVE`) |
| **`local-tts`** | `20095` | `tts` | `bin/local-tts` (`kokoro-onnx` 82M) | CPU (`OMP_NUM_THREADS=8`, `PASSIVE`) |
| `local-rerank` *(disabled)* | `20086` | `rerank` | `llama-server` (`Qwen3-Reranker-0.6B`) | iGPU `Vulkan0` (on-demand) |
| `local-image` *(disabled)* | `20100` | `image` | `sd-server` (`z_image_turbo-Q8_0`) | `vulkan0,te=cpu` (on-demand) |

---

## 2. Hardware & VRAM / RAM Budget

Target host: AMD RX 7900 XTX (**24,560 MiB** dGPU VRAM, `gfx1100` / `hip0`), integrated Radeon Graphics (**8,192 MiB** UMA iGPU VRAM, `Vulkan0`), and **117.76 GiB** DDR4 ECC host RAM.

- **dGPU (`hip0`, `~23,978–24,116 MiB` used):** Exclusively `local-chat-strata` (`--vram-reserve-mib 576`, `concurrency=1`). Zero other services touch `hip0`.
- **iGPU (`Vulkan0`, `ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, `GGML_VK_VISIBLE_DEVICES="0"`):** `local-tiny` and `local-embedding` (`~2,010 MiB`) coexist with GNOME Wayland (`~1,120 MiB`) inside `8,192 MiB` UMA with `0 MiB` dGPU leakage. `local-fim` (`enabled: false` in `local-inference.yml` and `config/inference/router.yml`) is paused in Milestone 23 to free iGPU VRAM/Vulkan headroom for audio benchmarks while keeping its config ready for opt-in reuse.
- **CPU (`0 MiB` VRAM, `OMP_WAIT_POLICY=PASSIVE`):** `local-stt` (`~350 MiB` RSS steady), `local-tts` (`~84 MiB` RSS steady), and `local-router` (`~39 MiB` RSS).

---

## 3. `local-router` (`:21080`), 2-Year Weekly Rollups & Resilience

- **Core routes:** `GET /ui` (SSE-driven non-polling dashboard with grouped `model → |_ agent` table), `GET /v1/events` (localhost-only SSE), `GET /health`, `GET /v1/models`, `GET /v1/usage` (SQLite WAL), `GET /v1/usage/requests?call_id=...&service=...&exclude_service=...` (limit cap `1000`), `GET /v1/usage/audit` (with `service`/`exclude_service` filters + `1000` cap), **`GET /v1/usage/weekly?weeks=1..104`**, `GET /v1/metrics`, `POST /v1/{chat/completions,completions,infill,embeddings,audio/transcriptions,audio/dictations,audio/speech}`, `WS /v1/realtime`.
- **2-Year ISO-Week Rollups (`weekly_aggregates`):** Persists up to `104` ISO-week (`Monday–Sunday`, `Europe/Berlin`) snapshots matching real `request_events` / `daily_aggregates` metrics (`service`, `model`, `agent`, calls, prompt/cached/completion tokens, cache-hit %, median/p95 `tok/s` & duration, HTTP error counts) with incremental upsert and periodic rollup refresh, surfaced alongside Gateway rollups in `#/sessions → Weekly (2y)`.
- **Zero-polling runtime & bounded SQLite retention (Milestone 22):**

  - **ASGI `http.disconnect` race:** Replaces the legacy `50ms` disconnect poll with native ASGI `http.disconnect` racing alongside backend streaming for immediate concurrency-slot release (`499`).
  - **Systemd D-Bus watcher:** Replaces `60s` backend probe loops with systemd D-Bus `PropertiesChanged`/`JobRemoved` unit signals plus passive offline transitions on `ECONNREFUSED`.
  - **Dirty-flag debounced save:** Replaces periodic `10m` unconditional saves with dirty-flag debounced persistence (`LROUT_SAVE_DEBOUNCE_SECONDS`, default `30s`).
  - **SQLite TTL retention:** Automatically prunes expired raw `request_events` (**`30d`**) and `daily_aggregates` (**`90d`**) after rolling up into 104-week `weekly_aggregates`.
- **Timeout, disconnect, overflow escalation & FIM fast-shed resilience:**

  - Catches `httpx.TimeoutException` cleanly as HTTP **`504`** (instead of generic `500 proxy_error`).
  - Separates benign client disconnects (**HTTP `499`**) cleanly from real router errors in usage/weekly metrics and normalizes `range=24h` alongside `range=1d`.
  - Escalates **`local-tiny` `16k` context overflow** automatically to `chat` (`X-MyPAI-Fallback-From: tiny`).
  - Fast-sheds saturated `fim` queues with HTTP **`429`** when `local-fim` is enabled.
- **Explicit token budgets (Milestone 21 Live Bug #4 & #5 fix):** `omp/agent/models.yml` enables `compat.alwaysSendMaxTokens: true` on `chat` and `tiny`, `llm-call --local` and `dictation.py` send explicit role-aware `max_tokens` (with `/v1` URL normalization), and zero callers POST to bare `/v1`.
- **Correlation & SSOT pricing (`config/pricing.yml`):** Extracts `X-Client-Id`, `X-MyPAI-Call-Id`, and `X-MyPAI-Parent-Call-Id` (`^[A-Za-z0-9._:-]{1,128}$`) into SQLite `request_events` (gating periodic flushes on `_db_dirty` for zero idle disk writes). Loads reference rates exclusively from `~/.config/mypai/pricing.yml` (`src/mypai/pricing.py`); monthly `pricing-check.yaml` checks drift without auto-overwriting.

---

## 4. `local-chat-strata` (`:20080`), `v0.2.48`, `llguidance`, NVMe Spill & S3 Sleep Reclaim

Configured via `config/inference/strata.json` and 48-row `gfx1100` `hipBLASLt 100500` table `config/inference/strata-hipblaslt.txt` (`bin/strata-launcher` expands paths, sets `ENGINE_ENV_DEFAULTS`, and removes `memlock`/`as`/`data` limits):

- **Strata `v0.2.48` (`0ad1f3d`) + `python-llguidance 1.11.0-1`:** Regenerated `strata-clear-cache.patch` (`CLEAR_CACHE` `SIGUSR1` S3 reclaim intact) alongside live-verified **`llguidance`** constrained JSON schema token masks (wired into `DecisionEngine` `board-verify-applicable.md` and `omp` `compat.supportsArgumentGrammars: true`), Universal Dynamic Elastic Vision (desktop-safe tail borrow), ARCH-15 3-tier session offload + chunked SSD spill, default-ON `Q4_0` DFlash2/attention/QSA on `gfx1100`, and multi-agent parked-conversation isolation (`#12649`).
- **Resettable `IdleCacheClearTimer` (`strata_launcher.py`):** Replaced the legacy `30s` idle-clear polling loop with a resettable `threading.Timer` (`IdleCacheClearTimer`).
- **Hybrid memory:** 24 GiB dGPU holds dense layers, attention, elastic `--kv k8v4 --kv-grow` KV cache, bilingual MTP speculative draft head (`--drafting mtp --spec 4`), projective control vector, and `strata-vision-hip` BF16 projector (`1,244 MiB`). Host RAM (`~89 GiB` RSS) holds the `42,000 MiB` expert arena (`STRATA_ARENA_RELEASE=0`), RAM-locked PLE n-gram table, and `8` in-RAM conversation slots (`16,384 MiB` cap, `4,096` min-tokens filter).
- **Persistent NVMe spill (`24,576 MiB` LRU):** Spills evicted contexts to `~/.local/state/strata/spill/` (dedicated ZFS `recordsize=1M` dataset) surviving restarts.
- **S3 suspend reclaim (`bin/strata-sleep-hook`):** Installs `/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `SYSTEMD_SLEEP_FREEZE_USER_SESSIONS=false`. Pre-suspend sends `SIGUSR1` (flushes cache, unloads GPU/vision weights, touches `strata-reclaimed`); wake accepts `SIGUSR2` as a no-op and reloads transparently on next request.

---

## 5. Confined iGPU Backends (`:20081–:20083`)

- **`local-tiny` (`:20081`, `Nanbeige4.3-3B-Q4_K_M`):** `--ctx-size 16384 --parallel 2 --cache-type-k q4_0 --cache-type-v q4_0 --jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0`. Powers `omp` utility roles, Gateway idle summaries (`chat.summary_model: tiny`), `intake-local` privacy classification, dictation cleanup, and **lightweight LifeOS hooks** (`PromptProcessing.hook.ts`, lightweight `MicroIntegrity.hook.ts`) — dropping hook stalls from `~18.6 s` dGPU contention to `<2 s` on `Vulkan0`. *Security note: `DecisionEngine` judges stay pinned to `chat` (`medium` reasoning).*
- **`local-embedding` (`:20082`, `Qwen3-Embedding-0.6B-Q8_0`):** L2-normalized **1024-dim** vectors (`--pooling last --embd-normalize 2`, `iyanello` GGUF with `add_eos_token`). Feeds Postgres `pgvector` RRF recall, Mnemopi, and unified `mypai` MCP `embed_text`.
- **`local-fim` (`:20083`, `Qwen2.5-Coder-1.5B-Q4_K_M`, `f16` KV — paused in M23):** Disabled via `enabled: false` in `local-inference.yml` and `config/inference/router.yml` to free iGPU VRAM/Vulkan headroom for STT/TTS testing. When re-enabled, keep `--cache-type-k f16 --cache-type-v f16` (`q4_0` breaks attention on 2-KV-head GQA) and use unified **`config/zed/settings.example.json`** (Local Chat `local-inference` → `chat`/`tiny` with `X-Client-Id: zed`, Agent defaults, and optional `"mode": "manual"` FIM).

---

## 6. CPU Voice & Realtime Audio (`:20090` / `:20095`)

- **`local-stt` (`:20090`, `bin/local-stt`, `sherpa-onnx` Parakeet-TDT-0.6B-v3-int8):** Engine-agnostic CLI (renamed from `bin/sherpa-stt-ctl`). Auto-detects 25 European languages (DE/EN) at 17–21× real-time on CPU; 3-stage decode (`wave` → `soundfile` → `ffmpeg`) + valley-RMS auto-chunking over `30 s`.
- **`local-tts` (`:20095`, `bin/local-tts`, `kokoro-onnx` 82M):** Engine-agnostic CLI (renamed from `bin/kokoro-ctl`). Kept after head-to-head German A/B evaluation vs. Piper/Thorsten High (Kokoro `df_victoria` achieved ~2× better round-trip intelligibility: WER `0.109` vs `0.215`, CER `0.042` vs `0.087`, single bilingual EN/DE server with `<250 ms` streaming TTFA, voice blending, and `[voice:...]` / `[pause:...]` tags).
- **iGPU STT/TTS Benchmark (`benchmarks/bench_audio_igpu.py`):** Probes ONNXRuntime Execution Providers dynamically (CPU, ROCm, MIGraphX, Vulkan) to measure STT/TTS latency and Real-Time Factor (RTF) on freed iGPU headroom (supports `--mock` / `--dry-run` for offline CI) informing Milestone 24 realtime voice deployment. Live Milestone 23 host run (`onnxruntime 1.32.0`, `CPUExecutionProvider` only — ROCm/MIGraphX/Vulkan EPs absent from Arch stock package; pausing `local-fim` freed **1.31 GiB** iGPU VRAM from `7.29 → 5.98 GiB`):

  - **STT (`sherpa-onnx` `parakeet-tdt-0.6b-v3-int8`, CPU):** `load = 1,754 ms`, `mean = 166.7 ms` (`p50 = 168.3 ms`) on `5.00 s` audio → **`RTF = 0.0333`** (~30× realtime headroom).
  - **TTS (`kokoro` ONNX live `:20095`, `af_heart`, CPU):** `mean = 1,986 ms` on `6.65 s` audio → **`RTF = 0.2986`** (~3.3× realtime headroom).
  - **Decision:** Keep STT & TTS on CPU for Milestone 24 realtime voice — CPU already provides 3–30× realtime headroom with zero ROCm ORT build burden.
- **Dictation (`POST /v1/audio/dictations`):** Accessed via single shared client `LocalMediaClient.dictate_audio()` (bypasses Gateway, zero side-effects): `local-stt` → `tiny` cleanup (`clean | verbatim | notes`, `15 s` timeout, fails safe to raw STT with `cleanup_fallback: true`).
- **Realtime Voice (`WS /ui/voice/realtime` ↔ `WS /v1/realtime`):** Both endpoints enforce CSWSH `Origin` checks before `websocket.accept()`.

```mermaid
sequenceDiagram
    participant User as WebUI / Console Audio Dock
    participant Gateway as Gateway WS /ui/voice/realtime
    participant Router as Router WS /v1/realtime
    participant STT as local-stt (:20090)
    participant LLM as Strata (:20080)
    participant TTS as local-tts (:20095)

    User->>Gateway: PCM16 16 kHz audio (UI cookie + Origin)
    Gateway->>Router: Loopback WS + PIM/Attention context
    Router->>STT: Committed speech (Silero VAD)
    STT-->>Router: Transcript
    Router->>LLM: Streaming chat (max 20 history msgs)
    LLM-->>Router: Clause chunks (cancel on barge-in)
    Router->>TTS: PCM16 24 kHz stream
    TTS-->>User: Audio + transcript deltas
```

---

## 7. Model Acquisition & Quick Diagnostics

`bin/local-download` derives every active model artifact dynamically from `local-inference.yml`, `config/inference/router.yml`, and `config/inference/strata.json`:

```bash
local-download active-models --dry-run          # inspect planned artifacts & SHA-256
local-download active-models                    # download all missing active models
local-download active-models --only fim,stt     # subset download
curl -sf http://127.0.0.1:21080/health | jq
curl -sf "http://127.0.0.1:21080/v1/usage/weekly?weeks=12" | jq
curl -sf "http://127.0.0.1:21080/usage?range=today&format=text"
mypai pricing check --json                      # validate SSOT config/pricing.yml bounds
local-media models --quiet                      # verify active router models
python3 benchmarks/bench_audio_igpu.py --mock   # offline smoke of STT/TTS EP benchmark
```
