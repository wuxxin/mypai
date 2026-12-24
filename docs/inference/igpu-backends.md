# Confined iGPU Backends (`local-tiny`, `local-embedding`, `local-fim`)

All three auxiliary GGUF services run official Arch `extra/llama-cpp` (`/usr/bin/llama-server`) pinned strictly to the integrated AMD Radeon Graphics GPU (**`Vulkan0`**) inside `local-inference.yml` (`local-inference.slice`).

Every unit sets `ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, and `GGML_VK_VISIBLE_DEVICES="0"` so `ggml-hip` never initializes or allocates VRAM on the dGPU (`0 MiB` RX 7900 XTX impact), keeping `local-chat-strata` (`:20080`, `concurrency=1`) completely uncontended.

---

## 1. `local-tiny` (`:20081`, `Nanbeige4.3-3B-Q4_K_M`)

Utility, classification, summarization, and structured-JSON evaluation model for low-latency non-coding tasks.

| Setting | Value |
| :--- | :--- |
| **Model & Alias** | `/data/public/machine-learning/models/text/Nanbeige4.3-3B-Q4_K_M.gguf` (`physical_model` in `router.yml`) |
| **Context & Slots** | `--ctx-size 16384 --parallel 2 --kv-unified --flash-attn on --cache-type-k q4_0 --cache-type-v q4_0` |
| **Reasoning Control** | `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0` |
| **Router Logical Alias** | `tiny` (`config/inference/router.yml`, returns `X-MyPAI-Resolved-Model`) |

### MyPAI Integrations & Why `--jinja` Is Mandatory

- **`omp` utility roles:** `omp/agent/config.yml` assigns `tiny`, `commit`, `widget`, and `judge` to `llama.cpp/tiny`, offloading session titles, commit drafts, widgets, and `toolInterceptor` checks off Strata.
- **Gateway & Work Board:** Powers `chat.summary_model: tiny` (`config/gateway.yml` warm idle summaries via `omp/agent/prompts/session-summary.md`), `intake-local` privacy classification (`private_required` vs `non_private` — 4/4 on edge cases), and `POST /v1/audio/dictations` transcript cleanup (`omp/agent/prompts/dictation-cleanup.md`).
- **CLI structured JSON helper:** `bin/llm-call --local --role tiny --json-schema` runs structured JSON evaluations against `:21080` → `:20081` *(retired & deleted in Phase 17: `bin/llm-judge`)*.
- **Zero-`<think>` fix (`--jinja` vs `--no-jinja`):** `--no-jinja` in `llama-server` forces `reasoning_format: "none"`, silently ignoring `--reasoning-budget 0` and leaking raw `<think>` blocks into `message.content`. Using `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0` yields clean zero-thinking completions by default while preserving `local-router` per-request `reasoning_budget` overrides.
- **Security boundary:** On the 10-trap adversarial battery (`tools/benchmarks/bench_validity_traps.py`), the 3B tiny model scores `3/10`, so `DecisionEngine` (`review-judge` and `policy-judge`) remains pinned strictly to logical alias `chat` (`medium` reasoning). See [DecisionEngine & Review Judge Evals](validity-gate-evals.md).

---

## 2. `local-embedding` (`:20082`, `Qwen3-Embedding-0.6B-Q8_0`)

Dedicated dense vector server producing L2-normalized **1024-dimensional** embeddings (`~2,010 MiB` iGPU UMA, `~37 MiB` RAM).

| Setting | Value |
| :--- | :--- |
| **Model & Alias** | `/data/public/machine-learning/models/embedding/Qwen3-Embedding-0.6B-Q8_0.gguf` (`qwen3-embedding`) |
| **Pooling & Norm** | `--embeddings --pooling last --embd-normalize 2` |
| **Context & Batch** | `--ctx-size 8192 --batch-size 8192 --ubatch-size 1024 --parallel 1 --threads 4 --kv-unified --flash-attn on --cache-type-k q4_0 --cache-type-v q4_0` |
| **Provenance** | `iyanello/Qwen3-Embedding-0.6B-GGUF` (includes required `add_eos_token` metadata so `<|endoftext|>` is appended; official unpatched GGUFs degrade recall) |

### MyPAI Integrations

- **PostgreSQL `pgvector` Hybrid RRF (`src/mypai/gateway/chat_memory.py`):** Embeds `principal_chat_turns` and `principal_chat_summaries` (`vector(1024)` HNSW index, `X-Client-Id: mypai`) for cold-wake recall alongside `pgroonga` full-text search.
- **`omp` Mnemopi memory (`omp/agent/config.yml`):** Uses `http://127.0.0.1:21080/v1` with `denseMinCosine: 0.5` and Qwen3-Embedding asymmetric `embeddingQueryPrefix` (no duplicate in-process ONNX daemon).
- **MCP & CLI:** Exposed via `local-tools-mcp:embed_text` and `local-media embed` (`X-Client-Id` propagated).
- **Why iGPU over CPU:** Phase 11 benchmarking confirmed CPU `local-embedding` is 6–9× slower than `Vulkan0`; keeping embeddings on `Vulkan0` preserves low-latency parallel throughput while freeing CPU for `sherpa-onnx` STT and `kokoro-onnx` TTS.

---

## 3. `local-fim` (`:20083`, `Qwen2.5-Coder-1.5B-f16-KV` & Zed)

Dedicated Fill-in-the-Middle (FIM) code-completion server (`~1,475 MiB` total iGPU UMA, `0 MiB` dGPU VRAM) for real-time IDE edit predictions without blocking Strata (`:20080`).

| Setting | Value |
| :--- | :--- |
| **Model & Alias** | `/data/public/machine-learning/models/completion/qwen2.5-coder-1.5b-instruct-q4_k_m.gguf` (`physical_model` in `router.yml`) |
| **Context & Slots** | `--ctx-size 8192 --parallel 2 --kv-unified --flash-attn on --cache-type-k f16 --cache-type-v f16` |
| **Router Endpoints** | `POST /v1/completions`, `POST /completion`, `POST /infill` on `:21080` (logical alias `fim`, returns `X-MyPAI-Resolved-Model`) |

### `f16` KV Cache Invariant (Why `q4_0` Is Disabled on `local-fim`)

Phase 13 `llama-bench` and `tools/benchmarks/bench_fim.py` testing on `Vulkan0` proved that `q4_0` Key quantization severely corrupts attention on `Qwen2.5-Coder-1.5B` (which has only **2 GQA KV heads**), dropping exact-match accuracy to **0%** and emitting garbled tokens, whereas `f16` KV cache restores clean completions (`492.8 tok/s` `pp512`, `38%` exact / `75%` substring on the deterministic FIM corpus, `1,475 MiB` total on `Vulkan0`). Do **not** switch `local-fim` to `q4_0` KV cache.

### Benchmark & Zed Editor Integration

```bash
# Run deterministic FIM corpus against :21080 (or :20083)
python3 tools/benchmarks/bench_fim.py --models qwen2.5-coder-1.5b-q4_k_m

# Smoke-check native /infill and OpenAI /v1/completions
curl -sf http://127.0.0.1:21080/v1/completions \
  -H "Content-Type: application/json" -H "X-Client-Id: zed" \
  -d '{"model":"fim","prompt":"<|fim_prefix|>def add(a, b):\n    return <|fim_suffix|>\n<|fim_middle|>","max_tokens":16}' | jq
```

Merge `config/zed/settings.fim.json` into your host Zed `settings.json` (`"provider": "open_ai_compatible_api"`, `"api_url": "http://127.0.0.1:21080/v1/completions"`, `"model": "fim"`, `"prompt_format": "qwen"`, `"max_output_tokens": 128`) to drive eager FIM edit predictions locally through `local-router`.

Zed `open_ai_compatible_api` notes:

- **Full completions URL required:** Zed sends `POST` requests verbatim to `api_url` (unlike `ollama`, which appends `/api/generate`). Using bare `http://127.0.0.1:21080/v1` hits `local-router`'s catch-all `404`; keep the full `/v1/completions` path.
- **Dummy API key (`ZED_OPEN_AI_COMPATIBLE_EDIT_PREDICTION_API_KEY`):** `local-router` accepts loopback FIM requests without enforcing a bearer token, but Zed requires a non-empty key for `open_ai_compatible_api` (via its credentials prompt or env var). Export a dummy value before launching Zed if not stored in Zed's keychain:

  ```bash
  export ZED_OPEN_AI_COMPATIBLE_EDIT_PREDICTION_API_KEY="local-router"
  ```

- **Qwen FIM stop tokens & KV cache:** With `"prompt_format": "qwen"`, Zed formats `<|fim_prefix|>...<|fim_suffix|>...<|fim_middle|>` prompts and sends Qwen stop tokens (`<|endoftext|>`, `<|fim_pad|>`, `<|file_sep|>`) directly to `:20083` (`Vulkan0`, `f16` KV cache, `0 MiB` dGPU usage).
