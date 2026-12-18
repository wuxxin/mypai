# TODO & Research Backlog

Completed Phases 0–10 are archived in [History](history.md).

## Standing Contracts & Decisions from Completed Phases

- **Slim control plane:** every daemon must fit beside Strata's resident MoE; no Docker, JVM, or duplicate databases.
- **Gateway-centric I/O:** agents never speak to Signal directly; channel-neutral `/v1/{informs,approvals,asks}` routes unified principal I/O through `mypai-principal-gateway` (`:22085`).
- **Dagu owns schedules and cron:** `lifeos-workflows-tick`, per-minute `statusline-refresh`, and Linux pagers were retired from Pulse.
- **Live-upgrade rule:** all host upgrades and service restarts go through Principal Gateway (`POST http://127.0.0.1:22085/v1/system/{upgrade,restart}`, `X-MyPAI-Peers-Role: admin`, `Bearer $PRINCIPAL_GATEWAY_TOKEN`).
- **Phase Kickoff Protocol (Phases 8+):** every phase begins with **(1) `/grill-me`** to lock in exact contracts, schemas, naming, and edge cases with the Principal, followed by **(2) `/swarm` + Coordinator execution** (fresh swarm session per phase, shared interfaces/migrations landed first, parallel `workspace: "share"` workers on disjoint modules, Coordinator-only merges, cumulative regression gates, and live upgrades).

### Model & Session Cadence (Remind Principal on Transitions)

When working through Phases 8+ in Antigravity, **proactively remind the Principal before each transition** to switch models or open a fresh session:

| Stage | Model / Mode | When to Switch & Guardrails |
| :--- | :--- | :--- |
| **1. Phase Planning (`/grill-me`)** | **Neon High** (fresh session) | Keep full frontier reasoning on every turn until schemas, APIs, naming, and edge cases are locked into a plan artifact. |
| **2. Single-Threaded Refactors / Prep** (e.g. `Phase 8 M0`) | **Orchestrator** (switch right after `/grill-me`) | Uses heavy Planner + fast Executor submodels inside one thread. Commit when `make all && make docs` is green, then start a **fresh session** before parallel feature waves. |
| **3. Parallel Feature Waves (`/swarm`)** | **Neon High** (Coordinator) + explicit worker models | **Never start `/swarm` while on `Orchestrator`** (workers inherit the coordinator's model by default). Explicitly pin core backend workers to **Neon High** and UI/docs/mechanical slices to **Hydrogen High** / **Flash**. |
| **4. Merge, Live Upgrade & Closing Gate** | **Neon High** (Coordinator only) | Only the Coordinator merges worktrees, runs `make all && make docs`, calls `POST /v1/system/upgrade`, verifies `Phases 0 → N`, archives to [History](history.md), and commits. |

---

## Phase 8 — Completed & Archived

Phase 8 (`M0`–`M4` + Closing Gate: pre-swarm modularization, unified `/v1/{informs,asks,approvals}` + UUIDv7 IDs + `LifecycleEngine` + event-driven desktop bridge, `UiSurface` A2UI + Pillow PNG cards + GNOME resident status pad, pure `signal-cli` JSON-RPC `:20888` retiring `:20889`, and multi-surface `principal-chat` with ephemeral `<gateway-context>`) is complete and archived in [History — Phase 8 Highlights](history.md#phase-8-highlights-m0m4). Locked design reference: [Phase 8 Design Spec](phase8-design-spec.md).

---

## Phase 9 — Completed & Archived

Phase 9 (`M1`–`M3` + Closing Gate: Dagu `v2.29.2` + `mypai-dagu-cron` + 7-queue topology retiring `hybrid-coding`, unified `llm-call`/`local-media`/`codex-shim` wrappers + `:21080` `X-Client-Id` attribution + `oh-my-pi-git` STT patch, `009` turn telemetry + `:22085/ui` `News`/`Sessions` Call-Tree polish, Principal Work Board `010` + kernel-isolated dual storage roots + 8 stage DAGs + JIT `BoardDispatcher`, `Diff2HtmlUI` sandboxed iframe, `Work Items` tab, Signal `/board` triage, batched LifeOS `Ideas`, and nightly `lifeos-signal-harvest`) is complete and archived in [History — Phase 9 Highlights](history.md#phase-9-highlights-m1m3). Locked design reference: [Phase 9 Design Spec](phase9-design-spec.md).

---

## Phase 10 — Completed & Archived

Phase 10 (`M0`–`M3` + Closing Gate: Strata `v0.2.33` + `wave32` + `strata-q4-lite` + `strata-ling32`, self-contained `mypai` retiring `submodules/agents-shared`, `sandbox-ctl` resource limits & `audio: true` + `xdg_runtime: false` scoped PipeWire/PulseAudio, confined `local-inference.yml`, `:21080/v1/events` SSE + non-polling `:21080/ui`, pure-`sysfs` `/v1/inference-host`, `InferenceEventBridge`, `:22085/ui` `Processes` + `Inference` tabs & 7-tab SSE/UX polish, 4-manifest deny-by-default tightening + `syncthing` `persistent_home` + `test_sandbox_confinement.py`, `omp_mesh.py` + `src/mypai/mcp/peers/` package split, confined iGPU `local-tiny` `Nanbeige4.3-3B` `:20081` + `bin/llm-judge`, `/v1/audio/speech` DE/EN routing & `wav`/`mp3`/`opus`, and live A/B-verified `qwen3.8-flash-next` / `kokoro-onnx` / `Vulkan0` `whisper-server`) is complete and archived in [History — Phase 10 Highlights](history.md#phase-10-highlights-m0m3). Locked design reference: [Phase 10 Design Spec](phase10-design-spec.md).

---

## Phase 11 / Polish Follow-ups

- **Work Board `park` Dagu abort:** `board.py` `park` should cleanly abort active Dagu `building`/`verifying` runs so crash-reconciliation does not fight manual Dagu aborts.
- **Work Board `lane=cloud` default model selection:** When `lane=cloud` dispatches via `omp`, automatically select a cloud default model (e.g., DeepSeek / Flash) rather than falling back to local defaults.
- **Optional AUR fixes if revisiting voice or model candidates:**
  - `parakeet.cpp`: wire `ggml_backend_load_all()` against `libggml-git-hip` dynamic backend loading.
  - `pocket-tts.cpp-git`: rebuild against `onnxruntime-opt-rocm 1.29.0`.
  - `Swift-Qwen4-35B-A3B`: re-run head-to-head comparison against `qwen3.8-flash-next` once dynamic steering and download complete.
- **`bin/local-download` active-models subcommand:** Add a slimmed-down active-models-only downloader mode so fresh deployments pull only enabled production models (`qwen3.8-flash-next`, `Nanbeige4.3-3B`, `Qwen3-Embedding-0.6B`, `whisper-large-v3-turbo-q5_0`, `kokoro-onnx`).

---

## Deferred Backlog (Phase 11+ / On-Demand)

- **Fast iGPU FIM (`:20083`):** Deploy a compact code-FIM GGUF (e.g., `Qwen2.5-Coder-1.5B` or `3B` FIM) on iGPU (`Vulkan0`, `ROCR_VISIBLE_DEVICES=""` / `HIP_VISIBLE_DEVICES=""`) under `local-inference.yml` and integrate with Zed and the MyPAI stack.
- **Live Bidirectional Audio Voice Streaming (`local-router.py`):** WebSocket / OpenAI-Realtime-compatible endpoint combining streaming STT (`:20090`), VAD + barge-in cancellation, streaming LLM (`:20080`), and chunked low-latency TTS (`:20095`, `<250 ms` TTFA) — revisit once a concrete live voice client (desktop/mobile voice mode) exists.
- **`Cloudflare/clef-2` RAM-Offloaded Decision-Model Spike:** 57B MoE (~3B active) with a custom joint schema classification head (~32–35 GiB RAM/VRAM quantized, unsuitable as a lightweight resident iGPU service); revisit only as an optional host-RAM experiment if `Nanbeige4.3-3B` structured JSON judging proves insufficient and `llama.cpp` supports its classification head cleanly.
- **Calendar & Email Access for the Assistant Stack:** Give agents read access to calendar (CalDAV) and inbox (IMAP, lean skill over raw MCP): morning briefs and DAGs ground on the real day's schedule; appointment confirmations, invoices, and lab reminders arrive without manual copy-paste. Write scopes (event creation, reply drafts via approval flow) as a later step.
- **A2A (Agent-to-Agent protocol):** Evaluate & add Agent Card (`/.well-known/agent.json`) and A2A task bridge once a concrete external A2A peer use case exists.
- **AUR `mypai` PKGBUILD:** Package `mypai` (`pamac build mypai`) on top of the stabilized Phase 10 self-contained deployment layout.
- **Deferred tool / skill evaluations (prefer lean skills built from MCP source unless live MCP state is genuinely required):**
  - `storytold/figcraft` (`figcraft-cli` / MCP) — only if native vector/UI prototyping beyond `diagram-design-plugin` is needed.
  - `souzatharsis/podcastfy` / `podcastfy-generator-skill` — revisit after Phase 10 `M3` streamlined DE/EN TTS rollout (`:20095`) or extend `multimodal-ingest.yaml` locally.
  - `storytold/craft-anything` — opt-in/on-demand reverse-engineering tooling (avoid global 320+ MCP tool bloat).
  - `slettmayer/geosphere-mcp-server` (Vienna / Austria AROME & INCA weather/storm/AQI) — build a lean shared skill using GeoSphere's public API / MCP source unless live MCP state is needed.
  - `Arize-ai/phoenix` — local OTel/OpenInference trace waterfalls & prompt/model regression evals (`:6006`) if needed beyond Pulse (`:31337`).
- **MkDocs → Zensical Migration:**
  - **Material for MkDocs EOL:** May 5, 2027. Maintained successor: **Zensical** (<https://zensical.org/docs/compatibility/mkdocs/migration/>).
  - **Status (tested `zensical 0.1.3`):** Builds `mkdocs.yml` cleanly in strict mode (`0.21s`, 0 warnings); Mermaid, search, and `docs/stylesheets/extra.css` (hidden right TOC + `90rem` `.md-grid`) all work out of the box.
  - **Current state:** `docs/index.md` is decoupled from `README.md`, eliminating the `include-markdown` relative-URL rewriting blocker. Keeping MkDocs Material intentionally for now; switch to Zensical (or another MkDocs theme) closer to EOL and drop `include-markdown` from `mkdocs.yml` when doing so.
