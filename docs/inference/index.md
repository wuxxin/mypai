# Local Inference Coordinator Guide

> **System `llama-cpp` / `ggml` (Arch 1.x):** See [`llama-usage.md`](./llama-usage.md) for the transition from custom `libggml-git-hip` to official Arch `ggml` / `llama-cpp` / `whisper-cpp`, HIP/Vulkan/CPU usage on `gfx1100`, future `gfx1030` re-enablement steps, and restoration notes for retired packages (`stable-diffusion.cpp`, `acestep.cpp`, `qwen3-tts.cpp`, `parakeet.cpp`, `python-llama-cpp`).

`local-inference.sh` is a wrapper and coordinator script designed to manage multiple local inference services collectively.  it simplifies lifecycle management (install, uninstall, start, stop, restart, logs, status) for all 7 underlying local services.

Input:

| Service | Default Port(s) | Description / Protocol |
|---------------|-----------------|------------------------|
| **Local-Chat** | [20080](http://localhost:20080) | Llama-server serving OpenAI Chat/Vision LLM, FIM Code Completions (qwen-coder-fim), and optional text embeddings |
| **Local-Chat-Strata** | [20080](http://localhost:20080) | Strata serving OpenAI Chat/Vision LLM (Qwen3.8-Flash-Next on RX 7900 XTX, alternative to local-chat) |
| **Local-Tiny** | [20081](http://localhost:20081) | `llama-server` serving `Nanbeige4.3-3B-Q4_K_M` (`Vulkan0`, dictation cleanup, summaries, judge, privacy classifier) |
| **Local-Embedding** | [20082](http://localhost:20082) | `llama-server` serving OpenAI Text Embeddings (`Qwen3-Embedding-0.6B-Q8_0`, iGPU `Vulkan0`) |
| **Local-FIM** | [20083](http://localhost:20083) | `llama-server` serving fast iGPU FIM code completions (`qwen2.5-coder-1.5b-instruct-q4_k_m.gguf`, `Vulkan0`, `/v1/completions` & `/infill`) |
| **Local-Rerank** | [20086](http://localhost:20086) | `llama-server` serving Document Reranking (disabled by default) |
| **Local-Speech-To-Text** | [20090](http://localhost:20090) | `sherpa-stt-ctl` (`sherpa-onnx` `parakeet-tdt-0.6b-v3` INT8, CPU-only, `OMP_WAIT_POLICY=PASSIVE`) OpenAI audio transcription |
| **Local-Text-to-Speech** | [20095](http://localhost:20095) | `kokoro-ctl` (`kokoro-onnx` CPU-only, `OMP_NUM_THREADS=8`, `OMP_WAIT_POLICY=PASSIVE`) OpenAI audio synthesis & DE/EN briefings |
| **Local-Image** | [20100](http://localhost:20100) | sd-server OpenAI and Automatic1111 compatible image generation |
| **Local-Router** | [21080](http://localhost:21080) | Combined service router / OpenAI proxy (`/v1/audio/dictations`, loopback `WS /v1/realtime`, FIM `/infill`, `/v1/events` SSE) |


## Usage

```bash
# Install all managed services and re-create the default configuration for each service
./local-inference.sh install [--new-config]

# Start/Stop/Restart all services based on their activation states
./local-inference.sh start
./local-inference.sh stop
./local-inference.sh restart

# Check the consolidated runtime status of all services
./local-inference.sh status

# View the combined systemd user logs of all managed services
./local-inference.sh logs [journalctl-args...]

# Edit the coordinator configuration and automatically apply changes / restart services
./local-inference.sh edit

# Run validation tests / benchmarks for all enabled services
./local-inference.sh test [test-args...]

# Uninstall all managed services
./local-inference.sh uninstall
```

---

## Configuration & Environment Overrides

The coordinator stores its settings in:

- **Environment File**: `~/.config/systemd/user/local-inference.env`

### Service Activation

You can toggle which services are enabled or disabled by editing `local-inference.env`:

```env
LCHAT_ENABLED=1
LCHAT_STRATA_ENABLED=0
LMBD_ENABLED=1
LRR_ENABLED=1
LSTT_ENABLED=1
LTTS_ENABLED=1
LIMG_ENABLED=1
LROUT_ENABLED=1
```

- **`start`** enables and starts all services set to `1`.
- **`stop`** stops all enabled services, and stops/disables all services set to `0`.
- **`restart`** stops/disables all services set to `0`, and enables/restarts all services set to `1`.

`local-router` reads the same file directly (the generated `local-router.service` unit loads `local-inference.env` as an `EnvironmentFile`). Per service it resolves, first key set wins: `LROUT_<SVC>_ENABLED`, then the coordinator key below, then enabled. `0`, `false`, `no`, and `off` disable; anything else enables.

| Service | Router-local override | Coordinator key |
|---|---|---|
| chat | `LROUT_CHAT_ENABLED` | `LCHAT_ENABLED` |
| embedding | `LROUT_EMBEDDING_ENABLED` | `LMBD_ENABLED` |
| rerank | `LROUT_RERANK_ENABLED` | `LRR_ENABLED` |
| stt | `LROUT_STT_ENABLED` | `LSTT_ENABLED` |
| tts | `LROUT_TTS_ENABLED` | `LTTS_ENABLED` |
| image | `LROUT_IMAGE_ENABLED` | `LIMG_ENABLED` |

The `LROUT_*` keys exist for a temporary router-side kill switch without touching coordinator activation. A disabled service is neither expected nor polled at startup; an enabled-but-missing one no longer aborts the router — it warns and keeps serving in degraded mode, retrying every 60 seconds.

`systemd`'s environment-file parser cannot read the `L*_OVERRIDE=( … )` bash arrays; those stay wrapper-side and are applied to each sub-service's own env file on install/start/restart/edit. Only plain `KEY=VALUE` lines reach the router process.

#### Combined Embeddings Mode
By default, the embedding service runs as a standalone server on port 20082 (`LMBD_ENABLED=1`).
To run in **Combined Mode** (serving both Chat and Embeddings in a single `llama-server` instance on port 20080):

1. Set `LMBD_ENABLED=0` in `local-inference.env` to disable the separate service.
2. Add `'LCHAT_EMBEDDING_ENABLED=true'` inside the `LCHAT_OVERRIDE` array in `local-inference.env`:
   ```env
   LCHAT_OVERRIDE=(
       'LCHAT_EMBEDDING_ENABLED=true'
   )
   ```

#### Code Completions (FIM)
The code completions model (`qwen-coder-fim`) is run inside the `local-chat` server instance. You can customize completions settings by adding overrides within the `LCHAT_OVERRIDE` array in `local-inference.env`:
```env
LCHAT_OVERRIDE=(
    'LCOMP_ENABLED=true'
    'LCOMP_PARALLEL=2'
    'LCOMP_CACHE_TYPE_K="q4_0"'
    'LCOMP_CACHE_TYPE_V="q4_0"'
)
```
#### Strata Chat Mode (Alternative Engine)
`local-chat-strata.sh` is available as a dedicated alternative to `local-chat.sh` on port `20080`, serving Qwen3.8-Flash-Next optimized for AMD RDNA3 (Navi 31 / RX 7900 XTX).

To switch from `local-chat` to `local-chat-strata`:

1. Set `LCHAT_STRATA_ENABLED=1` in `local-inference.env`.
2. Set `LCHAT_ENABLED=0` in `local-inference.env`.
3. Ensure `LMBD_ENABLED=1` (Strata provides Chat + Vision without text embeddings, so text embeddings are handled by `local-embedding`).

Overrides can be passed via `LCHAT_STRATA_OVERRIDE=()` in `local-inference.env`:
```env
LCHAT_STRATA_OVERRIDE=(
    'LCHAT_STRATA_SPEED="faster"'
)
```

Both services share port 20080 ("either or"). If both `LCHAT_ENABLED=1` and `LCHAT_STRATA_ENABLED=1` are active simultaneously, `local-inference.sh` aborts with a port conflict error.


### Propagating Service Overrides

You can define overrides inside `local-inference.env` using Bash array syntax:

```env
LCHAT_OVERRIDE=(
    'LCHAT_DEVICE="ROCm0"'
    'GGML_VK_DISABLE_MMVQ=1'
)
LRR_OVERRIDE=(
    'CUDA_VISIBLE_DEVICES=""'
    'HIP_VISIBLE_DEVICES=""'
    'LRR_DEVICE="Vulkan1"'
)
LIMG_OVERRIDE=(
    'LIMG_BACKEND="vulkan,te=cpu"'
)
```

The coordinator automatically extracts these key-value pairs and writes/modifies them in the respective target service env files (e.g. `~/.config/systemd/user/local-rerank.env`) on `install`, `start`, `restart`, `edit`, and `test`.

For example, to run the image diffusion and VAE modules on a specific Vulkan GPU (`vulkan1`) while offloading the text encoder parameters to CPU RAM (highly recommended to bypass Vulkan's 1GB parameter buffer limit), configure the following in `local-inference.env`:

```env
LIMG_OVERRIDE=(
    'LIMG_BACKEND="vulkan1,te=cpu"'
    'LIMG_LLM="/data/public/machine-learning/models/image/Qwen3-4B-Q4_K_M.gguf"'
)
```

Any key matching `^KEY=.*$` or comment `^# KEY=.*$` is replaced with the override value, or appended to the service's env file if not found.

### Backend Environment Variable Propagation (`GGML_*` & GPUs)

For the underlying C++ backend engines (built on `ggml`/`llama.cpp`), environment variables control hardware dispatching and optimizations:

- **`GGML_*` Backend Controls**: Variables like `GGML_VK_DISABLE_MMVQ=1` (to disable Vulkan MMVQ activation quantization) or `GGML_VULKAN_DEVICE` are automatically propagated.
- **GPU Visibility Controls**: Variables like `CUDA_VISIBLE_DEVICES` or `HIP_VISIBLE_DEVICES` control which GPU devices are visible to the backends.

To support this seamlessly across different runtimes, the service control scripts automatically detect and **export** all `GGML_*`, `CUDA_VISIBLE_DEVICES`, and `HIP_VISIBLE_DEVICES` variables loaded from their configuration files. This ensures they are correctly set in the environment for:

1. **Systemd Services**: Read via systemd's `EnvironmentFile=` directive.
2. **Foreground/Transient Executions**: Sourced and exported during direct/CLI runs (e.g., `./local-chat.sh exec` when systemd is not active).
