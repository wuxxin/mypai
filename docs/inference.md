# Local Inference Stack (`local-inference.yml`)

MyPAI's local inference plane runs inside a dedicated deny-by-default `sandbox-ctl` v2 container (`local-inference.yml`, slice `local-inference.slice`, target `local-inference.target`) with `xdg_runtime: false` and `dbus: false`. Every service binds strictly to `127.0.0.1` (`:20080–:21080`), fronted by `local-router` (`:21080`).

```mermaid
flowchart LR
    CLR["Harnesses · Gateway · Dagu · Zed"]
    RTR["local-router (:21080)"]
    STR["Strata dGPU hip0 (:20080)"]
    TNY["local-tiny iGPU (:20081)"]
    EMB["local-embedding iGPU (:20082)"]
    FIM["local-fim iGPU (:20083)"]
    STT["sherpa-stt CPU (:20090)"]
    TTS["kokoro-tts CPU (:20095)"]

    CLR --> RTR
    RTR --> STR & TNY & EMB & FIM & STT & TTS
```

---

## 1. Service Lineup, Ports & Logical Aliases

Every backend is addressed strictly by its **logical alias** in `config/inference/router.yml` (responses include `X-MyPAI-Resolved-Model`):

| Service | Port | Logical Alias | Engine & Model | Device / Isolation |
| :--- | :---: | :---: | :--- | :--- |
| **`local-router`** | `21080` | — | FastAPI / `uvicorn` (`src/mypai/inference/router.py`) | CPU (`hardware: false`, RO models) |
| **`local-chat-strata`** | `20080` | `chat` | `strata` `v0.2.36.1` (`qwen3.8-flash-next` + vision) | dGPU `gfx1100` (`hip0`, `concurrency=1`) |
| **`local-tiny`** | `20081` | `tiny` | `llama-server` (`Nanbeige4.3-3B-Q4_K_M`) | iGPU `Vulkan0` (`0 MiB` dGPU) |
| **`local-embedding`** | `20082` | `embedding` | `llama-server` (`Qwen3-Embedding-0.6B-Q8_0`) | iGPU `Vulkan0` (`0 MiB` dGPU) |
| **`local-fim`** | `20083` | `fim` | `llama-server` (`Qwen2.5-Coder-1.5B-Q4_K_M`, `f16` KV) | iGPU `Vulkan0` (`0 MiB` dGPU) |
| **`local-stt`** | `20090` | `stt` | `sherpa-stt-ctl` (`parakeet-tdt-0.6b-v3-int8`) | CPU (`OMP_NUM_THREADS=6`, `PASSIVE`) |
| **`local-tts`** | `20095` | `tts` | `kokoro-ctl` (`kokoro-onnx` 82M) | CPU (`OMP_NUM_THREADS=8`, `PASSIVE`) |
| `local-rerank` *(disabled)* | `20086` | `rerank` | `llama-server` (`Qwen3-Reranker-0.6B`) | iGPU `Vulkan0` (on-demand) |
| `local-image` *(disabled)* | `20100` | `image` | `sd-server` (`z_image_turbo-Q8_0`) | `vulkan0,te=cpu` (on-demand) |

---

## 2. Hardware & VRAM / RAM Budget

Target host: AMD RX 7900 XTX (**24,560 MiB** dGPU VRAM, `gfx1100` / `hip0`), integrated Radeon Graphics (**8,192 MiB** UMA iGPU VRAM, `Vulkan0`), and **117.76 GiB** DDR4 ECC host RAM.

- **dGPU (`hip0`, `~23,978–24,116 MiB` used):** Exclusively `local-chat-strata` (`--vram-reserve-mib 576`, `concurrency=1`). Zero other services touch `hip0`.
- **iGPU (`Vulkan0`, `ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, `GGML_VK_VISIBLE_DEVICES="0"`):** `local-tiny`, `local-embedding` (`~2,010 MiB`), and `local-fim` (`~1,475 MiB` with `f16` KV) coexist with GNOME Wayland (`~1,120 MiB`) inside `8,192 MiB` UMA with `0 MiB` dGPU leakage.
- **CPU (`0 MiB` VRAM, `OMP_WAIT_POLICY=PASSIVE`):** `local-stt` (`~350 MiB` RSS steady), `local-tts` (`~84 MiB` RSS steady), and `local-router` (`~39 MiB` RSS).

---

## 3. `local-router` (`:21080`) & SSOT Pricing (`config/pricing.yml`)

- **Core routes:** `GET /ui` (SSE-driven non-polling dashboard with grouped `model → |_ agent` table), `GET /v1/events` (localhost-only SSE), `GET /health`, `GET /v1/models`, `GET /v1/usage` (SQLite WAL), `GET /v1/usage/requests?call_id=...` (drill-down), `GET /v1/usage/audit`, `GET /v1/metrics`, `POST /v1/{chat/completions,completions,infill,embeddings,audio/transcriptions,audio/dictations,audio/speech}`, `WS /v1/realtime`.
- **Correlation & telemetry:** Extracts `X-Client-Id`, `X-MyPAI-Call-Id`, and `X-MyPAI-Parent-Call-Id` (strict ASCII `^[A-Za-z0-9._:-]{1,128}$`) into SQLite `request_events` (`call_id`, `parent_call_id`, `resolved_model`, `endpoint`, `error`). Periodic flushes gate on `_db_dirty` for zero idle disk writes.
- **SSOT pricing (`config/pricing.yml` + `src/mypai/pricing.py`):** Deployed to `~/.config/mypai/pricing.yml` and mounted read-only in both `local-router` and `mypai-gateway` (no hardcoded `PRICING_REGISTRY`). Defines USD per 1M token reference rates for `local_services` (`chat`, `tiny`, `fim`, `embedding`, `rerank`, `image`, `tts`, `stt`) and `cloud_models` (`gemini-4-neon*`, `gemini-pro*`, `gemini-4-hydrogen*`, `gemini-helium*`, `gemini-flash-lite*`, `gemini-flash*`, `deepseek-*`). Monthly `pricing-check.yaml` DAG validates bounds (`0 <= rate <= 1000`), staleness (`>90d`), and public vendor URLs without auto-overwriting.

---

## 4. `local-chat-strata` (`:20080`), NVMe Spill & S3 Sleep Reclaim

Configured via `config/inference/strata.json` and 48-row `gfx1100` `hipBLASLt 100500` table `config/inference/strata-hipblaslt.txt` (`bin/strata-launcher` expands paths, sets `ENGINE_ENV_DEFAULTS`, and removes `memlock`/`as`/`data` limits):

- **Hybrid memory:** 24 GiB dGPU holds dense layers, attention, elastic `--kv k8v4 --kv-grow` KV cache, bilingual MTP speculative draft head (`--drafting mtp --spec 4`), projective control vector, and `strata-vision-hip` BF16 projector (`1,244 MiB`). Host RAM (`~89 GiB` RSS) holds the `42,000 MiB` expert arena (`STRATA_ARENA_RELEASE=0`), RAM-locked PLE n-gram table, and `8` in-RAM conversation slots (`16,384 MiB` cap, `4,096` min-tokens filter).
- **Persistent NVMe spill (`24,576 MiB` LRU):** Spills evicted contexts to `~/.local/state/strata/spill/` (dedicated ZFS `recordsize=1M` dataset) surviving restarts.
- **S3 suspend reclaim (`bin/strata-sleep-hook`):** Installs `/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `SYSTEMD_SLEEP_FREEZE_USER_SESSIONS=false`. Pre-suspend sends `SIGUSR1` (flushes cache, unloads GPU/vision weights, touches `strata-reclaimed`); wake accepts `SIGUSR2` as a no-op and reloads transparently on next request.

---

## 5. Confined iGPU Backends (`:20081–:20083`)

- **`local-tiny` (`:20081`, `Nanbeige4.3-3B-Q4_K_M`):** `--ctx-size 16384 --parallel 2 --cache-type-k q4_0 --cache-type-v q4_0 --jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0`. Powers `omp` utility roles, Gateway idle summaries (`chat.summary_model: tiny`), `intake-local` privacy classification, dictation cleanup, and **lightweight LifeOS hooks** (`PromptProcessing.hook.ts`, lightweight `MicroIntegrity.hook.ts`) — dropping hook stalls from `~18.6 s` dGPU contention to `<2 s` on `Vulkan0`. *Security note: `DecisionEngine` judges stay pinned to `chat` (`medium` reasoning).*
- **`local-embedding` (`:20082`, `Qwen3-Embedding-0.6B-Q8_0`):** L2-normalized **1024-dim** vectors (`--pooling last --embd-normalize 2`, `iyanello` GGUF with `add_eos_token`). Feeds Postgres `pgvector` RRF recall, Mnemopi, and `local-tools-mcp:embed_text`.
- **`local-fim` (`:20083`, `Qwen2.5-Coder-1.5B-Q4_K_M`, `f16` KV):** **Invariant:** Keep `--cache-type-k f16 --cache-type-v f16` (`q4_0` breaks attention on 2-KV-head GQA). Merge `config/zed/settings.fim.json` into Zed with full `api_url: "http://127.0.0.1:21080/v1/completions"`, `"prompt_format": "qwen"`, and dummy `ZED_OPEN_AI_COMPATIBLE_EDIT_PREDICTION_API_KEY="local-router"`.

---

## 6. CPU Voice & Realtime Audio (`:20090` / `:20095`)

- **`local-stt` (`:20090`, `sherpa-onnx` Parakeet-TDT-0.6B-v3-int8):** Auto-detects 25 European languages (DE/EN) at 17–21× real-time on CPU; 3-stage decode (`wave` → `soundfile` → `ffmpeg`) + valley-RMS auto-chunking over `30 s`.
- **`local-tts` (`:20095`, `kokoro-onnx` 82M):** Kept after head-to-head German A/B evaluation vs. Piper/Thorsten High (Kokoro `df_victoria` achieved ~2× better round-trip intelligibility: WER `0.109` vs `0.215`, CER `0.042` vs `0.087`, single bilingual EN/DE server with `<250 ms` streaming TTFA, voice blending, and `[voice:...]` / `[pause:...]` tags).
- **Dictation (`POST /v1/audio/dictations`):** `sherpa-onnx` → `tiny` cleanup (`clean | verbatim | notes`, `15 s` timeout, fails safe to raw STT with `cleanup_fallback: true`).
- **Realtime Voice (`WS /ui/voice/realtime` ↔ `WS /v1/realtime`):** Both endpoints enforce CSWSH `Origin` checks before `websocket.accept()`.

```mermaid
sequenceDiagram
    participant User as WebUI Voice Mode
    participant Gateway as Gateway WS /ui/voice/realtime
    participant Router as Router WS /v1/realtime
    participant STT as sherpa-stt (:20090)
    participant LLM as Strata (:20080)
    participant TTS as kokoro-tts (:20095)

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
curl -sf "http://127.0.0.1:21080/usage?range=today&format=text"
python3 -m mypai.pricing check --json           # validate SSOT config/pricing.yml bounds
```
