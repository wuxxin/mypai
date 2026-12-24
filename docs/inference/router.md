# Local Inference Router (`local-router`, `:21080`)

`local-router` (`bin/local-router` → `src/mypai/inference/router.py`) is the single OpenAI-compatible inference gateway on `127.0.0.1:21080`, running inside the confined `local-inference` sandbox (`local-inference.yml`, `capabilities.hardware: false`, read-only `/data/public/machine-learning`).

All MyPAI harnesses (`omp`, `lifeos`, `claude-shim`, `codex-shim`), Dagu workflows, `local-tools-mcp`, `local-media`, Zed (`config/zed/settings.fim.json`), and `mypai-gateway` route local model, embedding, FIM, and voice requests through `LOCAL_ROUTER_BASE_URL` (default `http://127.0.0.1:21080/v1`, falling back to `OPENAI_BASE_URL`; retired `LOCAL_ROUTER_URL` and `LLAMA_CPP_BASE_URL` are deleted).

---

## 1. Declarative Configuration (`config/inference/router.yml`)

`local-router` reads `~/.config/mypai/inference/router.yml` (deployed from `config/inference/router.yml` via `local-inference.yml` or `/usr/share/mypai/config/inference/router.yml` in system-package mode):

- **Logical model-class registry:** Every backend exposes strictly its capability-aligned logical alias (`chat` `:20080`, `tiny` `:20081`, `embedding` `:20082`, `fim` `:20083`, `rerank` `:20086` disabled, `stt` `:20090`, `tts` `:20095`, `image` `:20100` disabled) and keeps `physical_model:` solely for backend dispatch, telemetry DB logging, `/v1/status`, and response header **`X-MyPAI-Resolved-Model`**. *(Phase 17 deleted all stale physical aliases: `qwen3.6-35B-A3B`, `qwen3`, `qwen3.6-moe`, `qwen3.6`, `qwen2.5-coder-fim`, `qwen2.5-coder-1.5b`, `nanbeige`, `kokoro-tts`.)*
- **Voice defaults (`voice:`):** `default_language: en`, `auto_detect: true`, `de_voice: df_victoria`, `en_voice: af_heart`, `supported_formats: [wav, mp3, opus]`, `dictation_cleanup` (`model: tiny`, `15.0 s`, prompt SSOT `omp/agent/prompts/dictation-cleanup.md`), and `realtime` (`silero_vad.onnx`, `vad_threshold: 0.5`, `silence_ms: 600`, `16 kHz` in / `24 kHz` out, prompt SSOT `omp/agent/prompts/voice-assistant.md`).
- **Degraded resilience:** Missing expected backends never abort startup — `/health` reports `"status": "degraded"` with `expected`, `online`, and `missing` lists while a background poller probes every `60 s` and merges models automatically once available.

---

## 2. Route Map (`127.0.0.1:21080`)

| Route | Target / Behavior | Notes |
| :--- | :--- | :--- |
| `GET /` · `GET /ui` · `GET /routing/ui` | Non-polling dashboard (`router_ui.html`) | Root redirects `302` to `/ui`; defaults to `Off (Manual)` refresh and updates charts in place via `/v1/events` SSE |
| `GET /v1/events` | Localhost-only SSE stream | Emits `request_done` (coalesced `<= 1 / 500 ms`), immediate `health_change`, and `25 s` keepalives; rejects non-loopback hosts (`403`); bridged into Gateway `"inference"` SSE |
| `GET /health` · `GET /healthz` | Health aggregator | Probes backends and returns `{status: "ok"\|"degraded", backends, services: {expected, online, missing, degraded}}` |
| `GET /v1/models` · `GET /v1/status` | Model & alias inventory | Returns active models with pricing metadata (`prompt`, `completion`, `input_cache_read`, `input_cache_write`) |
| `GET /v1/usage` · `GET /usage` | SQLite WAL usage API | `?range=today\|all\|7d\|30d\|90d`, `?day=YYYY-MM-DD`, `?format=json\|text`; backed by `${XDG_STATE_HOME:-$HOME/.local/state}/local-router/local-router-usage.db` |
| `GET /v1/metrics` · `GET /metrics` | Prometheus metrics | `local_router_{calls_total,calls_active,client_cancel_total,tokens_total,cost_total,errors_total,service_online,degraded}` |
| `GET /v1/props` · `POST /v1/{tokenize,detokenize}` | Engine inspection & tokenization | Excluded from usage billing metrics on `/props`; routes tokenize/detokenize by `model` |
| `POST /v1/chat/completions` | `chat` (`:20080`) or `tiny` (`:20081`) | Supports `*-thinking` alias forcing `chat_template_kwargs.enable_thinking: true`, plus `tiny` per-request `reasoning_budget` passthrough |
| `POST /v1/completions` · `POST /completion` | `fim` (`:20083`), `tiny` (`:20081`), or `chat` (`:20080`) | Resolves target backend by logical alias (`fim` → `:20083`) and returns `X-MyPAI-Resolved-Model` |
| `POST /infill` | `fim` (`:20083`) | Proxies native `llama.cpp` `/infill` payload directly to `local-fim` |
| `POST /v1/embeddings` · `POST /embedding` | `embedding` (`:20082`) | Proxies OpenAI `/v1/embeddings` and native `llama.cpp` `/embedding` |
| `POST /v1/audio/transcriptions` | `stt` (`:20090`) | Proxies multipart audio to `sherpa-stt-ctl`; supports optional form field `cleanup=true` to run dictation cleanup |
| `POST /v1/audio/dictations` | `stt` (`:20090`) → `tiny` (`:20081`) | Unified dictation & cleanup (`clean`\|`verbatim`\|`notes`, `en`\|`de`\|`auto`); fails safe to raw STT with `cleanup_fallback: true` |
| `WS /v1/realtime` | Loopback OpenAI-Realtime Voice WS | Silero VAD (`silero_vad.onnx` / RMS fallback) → `sherpa-onnx` → Strata → clause chunker → Kokoro 24 kHz PCM16; CSWSH origin guard + barge-in |
| `POST /v1/audio/speech` | `tts` (`:20095`) | Auto-detects DE/EN language (`df_victoria` / `af_heart`) when voice omitted; supports pipe-only `wav`, `mp3`, `opus` transcoding |
| `GET /v1/audio/voices` · `POST /v1/audio/voices/combine` | `tts` (`:20095`) | Lists available Kokoro voices and computes blended voice embeddings |
| `POST /v1/rerank` · `POST /v1/images/generations` | `rerank` (`:20086`) · `image` (`:20100`) | Returns `503` while backend is disabled in `router.yml` |

---

## 3. `X-Client-Id` Attribution & `tiny` `reasoning_budget` Passthrough

### Client Identification (`extract_request_agent`)

`local-router` resolves caller identity deterministically so `:21080/v1/usage` and `/v1/events` attribute every request cleanly:

1. **HTTP Headers:** `X-Client-Id`, `X-Agent-Id`, `X-Client`, `X-Agent` (case-insensitive, sanitized).
2. **Body Fields:** `client_id` / `agent_id` or `extra_body.client_id` for SDKs that omit custom headers.
3. **User-Agent Fallback:** Normalizes `zed/`, `omp/` / `oh-my-pi`, `hindsight`, `hermes`.

Standard MyPAI callers (`omp`, `lifeos`, `dagu`, `mypai`, `pulse`, `voice-realtime`) export `MYPAI_ROUTER_CLIENT_ID` or set `X-Client-Id` explicitly (see [Execution Tiers — `X-Client-Id` Attribution](../execution-tiers.md#full-21080-x-client-id-attribution)).

### Per-Request `tiny` `reasoning_budget` Passthrough

`local-tiny` (`:20081`) runs with `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0` so routine summaries and dictations pay zero thinking latency and leak zero `<think>` blocks. When callers request explicit bounded reasoning (`reasoning_budget` or `extra_body.reasoning_budget`), `local-router` forwards the bounded `chat_template_kwargs` / `reasoning_budget` parameters to `local-tiny` for that request alone. *(Phase 17 retired `bin/llm-judge`; use `bin/llm-call --local --role tiny --json-schema`.)*

---

## 4. `WS /v1/realtime` & `/v1/audio/dictations` Contracts

- **`POST /v1/audio/dictations`:** Accepts multipart `file` plus `language` (`en|de|auto`), `style` (`clean|verbatim|notes`), and optional `vocabulary` hints. Runs CPU `sherpa-onnx` (`stt`, `:20090`) followed by logical alias `tiny` (`:20081`, `reasoning_budget=0`, `15 s` timeout, prompt `omp/agent/prompts/dictation-cleanup.md`) and returns `{raw_text, text, language, duration_s, stt_ms, cleanup_ms, model_stt, model_cleanup}` (setting `cleanup_fallback: true` if `local-tiny` fails or is offline).
- **`WS /v1/realtime` (`src/mypai/inference/voice_realtime.py`):** Validates **both** loopback peer IP (`127.0.0.1`, `::1`, `localhost`) and loopback `Origin` header **before `websocket.accept()`** (CSWSH protection). Caps buffered turn audio (`MAX_INPUT_AUDIO_BYTES`, 60 s at 16 kHz PCM16) and conversation history (`MAX_HISTORY_MESSAGES = 20`), detects speech endpoints via Silero VAD (`silero_vad.onnx`, falling back cleanly to RMS energy VAD when the ONNX file is absent), streams clauses from Strata directly into Kokoro 24 kHz PCM16, and cancels active Strata/Kokoro tasks immediately on barge-in or `response.cancel`. See [Voice & Audio](voice-audio.md#3-integrated-voice-pipelines-dictations-briefings-realtime-voice) for the end-to-end Gateway proxy flow (`WS /ui/voice/realtime`).

---

## 5. Operations & Diagnostics

```bash
# Check router health, online backends, and usage table
curl -sf http://127.0.0.1:21080/health | jq
curl -sf "http://127.0.0.1:21080/usage?range=today&format=text"

# Inspect live metadata SSE stream (localhost only)
curl -N http://127.0.0.1:21080/v1/events

# Check router service logs and restart via Principal Gateway when needed
journalctl --user -u local-router.service -n 50 --no-pager
```
