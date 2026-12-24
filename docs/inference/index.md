# Local Inference Stack Overview (`local-inference.yml`)

MyPAI's local inference plane runs inside a dedicated, deny-by-default `sandbox-ctl` v2 container (`local-inference.yml`, unit slice `local-inference.slice`, target `local-inference.target`) with `xdg_runtime: false` and `dbus: false`. Every service binds strictly to `127.0.0.1` on ports `20080`–`21080`, fronted by the single OpenAI-compatible router [`local-router`](router.md) on `:21080`.

---

## 1. Service Lineup & Ports

| Service | Port | State | Engine & Model | Device / Isolation | Role in MyPAI |
| :--- | :---: | :---: | :--- | :--- | :--- |
| **`local-router`** | `21080` | Active | FastAPI / `uvicorn` (`src/mypai/inference/router.py`) | CPU only (`hardware: false`, RO `/data/public/machine-learning`) | Unified OpenAI API (logical aliases `chat`, `tiny`, `embedding`, `fim`, `stt`, `tts`, `image`, `rerank`), `X-MyPAI-Resolved-Model` header, `X-Client-Id` SQLite telemetry, `/v1/events` SSE, `/ui`, `/v1/audio/dictations`, `WS /v1/realtime` |
| **`local-chat-strata`** | `20080` | Active | `strata` `v0.2.36.1` (`bin/strata-launcher`) | dGPU `gfx1100` (`hip0`, `concurrency=1`, S3 `SIGUSR1` marker) | Logical alias `chat` (primary chat & vision MoE, 240K ctx), `DecisionEngine` `review-judge` & `policy-judge` |
| **`local-tiny`** | `20081` | Active | `llama-server` | iGPU `Vulkan0` (ROCm/KFD hidden, `0 MiB` dGPU) | Logical alias `tiny` (`omp` `tiny`/`commit`/`widget`/`judge`, `llm-call --role tiny`, `chat.summary_model: tiny`, `intake-local`, dictation cleanup) |
| **`local-embedding`** | `20082` | Active | `llama-server` | iGPU `Vulkan0` (ROCm/KFD hidden, `0 MiB` dGPU) | Logical alias `embedding` (1024-dim normalized vectors for PostgreSQL `pgvector` RRF recall, Mnemopi, `local-tools-mcp`) |
| **`local-fim`** | `20083` | Active | `llama-server` | iGPU `Vulkan0` (ROCm/KFD hidden, `0 MiB` dGPU, `f16` KV) | Logical alias `fim` (low-latency Fill-in-the-Middle autocomplete `/v1/completions`, `/infill` for Zed `config/zed/settings.fim.json`) |
| **`local-stt`** | `20090` | Active | `bin/sherpa-stt-ctl` | CPU only (`OMP_NUM_THREADS=6`, `OMP_WAIT_POLICY=PASSIVE`) | Logical alias `stt` (25-language DE/EN speech-to-text for `local-tools-mcp`, Signal voice notes, dictations, Realtime Voice) |
| **`local-tts`** | `20095` | Active | `bin/kokoro-ctl` | CPU only (`OMP_NUM_THREADS=8`, `OMP_WAIT_POLICY=PASSIVE`) | Logical alias `tts` (DE `df_victoria`/`dm_martin` & EN `af_heart` synthesis, Gateway voice notes, briefings, Realtime Voice) |
| **`local-rerank`** | `20086` | Disabled | `llama-server` | iGPU `Vulkan0` (on-demand) | Logical alias `rerank` (`POST /v1/rerank`; disabled by default) |
| **`local-image`** | `20100` | Disabled | `sd-server` | `vulkan0,te=cpu` (on-demand) | Logical alias `image` (`POST /v1/images/generations`; disabled by default) |

Deep dives per subsystem:

- [Router (`:21080`)](router.md) — `config/inference/router.yml`, SSE `/v1/events`, `X-Client-Id` attribution, usage SQLite WAL, `/v1/audio/dictations`, `WS /v1/realtime`
- [Chat & Strata (`:20080`)](chat-strata.md) — dGPU/RAM hybrid MoE, `config/inference/strata.json`, NVMe conversation spill, S3 suspend reclaim (`bin/strata-sleep-hook`)
- [iGPU Backends (`:20081`–`:20083`)](igpu-backends.md) — `local-tiny`, `local-embedding`, `local-fim` + Zed integration
- [Voice & Audio (`:20090` / `:20095`)](voice-audio.md) — CPU `sherpa-onnx` STT, CPU `kokoro-onnx` TTS, dictations, briefings, Silero VAD Realtime Voice
- [Validity Gate & Controller Evals](validity-gate-evals.md) — 10-case adversarial benchmark (`tools/benchmarks/bench_validity_traps.py`)

---

## 2. Hardware & VRAM / iGPU Budget

Target host: AMD Radeon RX 7900 XTX (**24,560 MiB** dGPU VRAM, `gfx1100` / `hip0`), integrated AMD Radeon Graphics (**8,192 MiB** UMA iGPU VRAM, `CEZANNE` / `Vulkan0`), and **117.76 GiB** DDR4-2666 ECC RAM.

Because `local-chat-strata` (`:20080`) fills ~24.0 GiB of the dGPU with `concurrency=1`, all auxiliary neural backends are strictly isolated onto the **iGPU (`Vulkan0`)** or **CPU (`OMP_WAIT_POLICY=PASSIVE`)**:

- **dGPU (`hip0`, `~23,978–24,116 MiB` used):** Resident `local-chat-strata` (`qwen3.8-flash-next` + `strata-vision-hip`, `--vram-reserve-mib 576`). Zero other services touch `hip0`.
- **iGPU (`Vulkan0`, `ROCR_VISIBLE_DEVICES=""` & `HIP_VISIBLE_DEVICES=""`):** Hosts `local-tiny` (`:20081`), `local-embedding` (`:20082`, `~2,010 MiB`), and `local-fim` (`:20083`, `~1,475 MiB` total with `f16` KV cache) alongside the GNOME Wayland compositor (`~1,120 MiB`), staying inside the `8,192 MiB` UMA budget with `0 MiB` dGPU leakage.
- **CPU (`0 MiB` GPU VRAM):** `local-stt` (`~350 MiB` RSS steady, `~1.8 GiB` peak), `local-tts` (`~84 MiB` RSS steady), and `local-router` (`~39 MiB` RSS) run on CPU with `OMP_WAIT_POLICY=PASSIVE` so background inference never starves the desktop compositor or Strata.

---

## 3. SSOT Model Acquisition (`bin/local-download`)

`bin/local-download` (`src/mypai/inference/download_helper.py`) derives every active model artifact dynamically from `local-inference.yml`, `config/inference/router.yml`, and `config/inference/strata.json` (zero duplicated manifest lists):

```bash
# Inspect planned active artifacts and local disk/SHA-256 status without downloading
local-download active-models --dry-run

# Download all missing active artifacts (chat, vision, tiny, embedding, fim, stt, silero-vad, tts)
local-download active-models

# Filter by role or override target directory
local-download active-models --only fim,stt --models-dir /data/public/machine-learning/models
local-download active-models --verify-sha256 --json
```

All models live under `/data/public/machine-learning/models/`, which is bind-mounted read-only (`ro: true`) into every inference service container.

---

## 4. System `ggml` / `llama-cpp` Backend Notes

MyPAI uses official Arch Linux `extra` dynamic-backend packages (`ggml`, `ggml-hip`, `ggml-vulkan`, `ggml-blas`, `llama-cpp`, `whisper-cpp`) loading backend plugins from `/usr/lib/ggml/`.

- **iGPU Vulkan confinement:** Every iGPU `llama-server` service sets `ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, and `GGML_VK_VISIBLE_DEVICES="0"` alongside `--device Vulkan0` so `ggml-hip` never initializes on or allocates dGPU VRAM.
- **`gfx1100` FlashAttention KV caveat:** Official Arch `ggml-hip` compiles with `GGML_CUDA_FA_ALL_QUANTS=OFF` (symmetric KV pairs `f16`, `bf16`, `q8_0`, `q4_0`, `f8_e4m3` run native FA kernels; asymmetric K/V pairs fall back to `f16` conversion). `Vulkan` supports arbitrary pairs, though small-KV-head models like `Qwen2.5-Coder-1.5B` require `f16` KV cache on `Vulkan0` (see [iGPU Backends](igpu-backends.md#3-local-fim-20083-qwen25-coder-15b-f16-kv-zed)).
- **Future `gfx1030` (RDNA2) note:** Official Arch `ggml 1.3.0+` dropped `gfx9*`/`gfx10*` from `ggml-hip` due to ±2 GiB relocation limits (while `strata-engine-git-hip` keeps `gfx1030;gfx1100`). If a `gfx1030` GPU is installed, target it via `ggml-vulkan` (`--device VulkanN` with ROCm hidden) or rebuild only `ggml-hip` locally from Arch's matching `ggml` PKGBUILD with `_amdgpu_targets="gfx1030;gfx1100"`.
- **Retired `libggml-git-hip` split packages:** Archived PKGBUILDs/patches remain in `submodules/aur-packages/libggml-git-hip/` for historical reference (`acestep.cpp`, `qwen3-tts.cpp`, `parakeet.cpp`, `python-llama-cpp` are unused/retired).

---

## 5. On-Demand / Parked Backends (`local-rerank` & `local-image`)

Both `local-rerank` (`:20086`) and `local-image` (`:20100`) remain wired through `local-inference.yml`, `config/inference/router.yml`, `bin/local-media`, and `local-tools-mcp`, with `enabled: false` by default to keep iGPU UMA memory clean.

### `local-rerank` (`:20086`)

- **Model & Binary:** `prithivMLmods/Qwen3-Reranker-0.6B-seq-cls-GGUF` (`Qwen3-Reranker-0.6B.Q4_K_M.gguf`, ~1.0–1.3 GiB VRAM, 12,288 ctx) served via `/usr/bin/llama-server --reranking --device Vulkan0`.
- **API:** `POST /v1/rerank` (proxied at `:21080/v1/rerank` or `/rerank` when enabled) scores `{query, documents}` pairs via binary `yes`/`no` classification logits (`P(yes)`).
- **To enable:** Set `enabled: true` in `local-inference.yml` (`services.local-rerank`) and `config/inference/router.yml` (`backends.rerank`), then deploy via Gateway `/v1/system/upgrade` (`target="local-inference"`).

### `local-image` (`:20100`)

- **Model & Binary:** `z_image_turbo-Q8_0.gguf` + `ae.safetensors` (`FLUX.1-schnell` VAE) + `Qwen3-4B-Q4_K_M.gguf` text encoder (`8` steps, `cfg_scale: 1.0`) served via `/usr/bin/sd-server --backend vulkan0,te=cpu -fa` (`te=cpu` avoids Vulkan's 1 GiB parameter buffer cap; consumes ~6.4 GiB iGPU UMA + ~3.8 GiB RAM when loaded).
- **API:** `POST /v1/images/generations` (proxied at `:21080/v1/images/generations`, consumed by `local-tools-mcp:generate_image` and `local-media image`).
- **To enable:** Install `stable-diffusion.cpp-vulkan-git` (or `stable-diffusion.cpp-vulkan-bin` from AUR providing `/usr/bin/sd-server`), download image models with `local-download active-models --only image` (or manual placement under `/data/public/machine-learning/models/image/`), and flip `enabled: true` in `local-inference.yml` and `config/inference/router.yml`.
