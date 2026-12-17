# TODO & Research Backlog

Completed Phases 0–9 are archived in [History](history.md).

## Standing Contracts & Decisions from Completed Phases

- **Slim control plane:** every daemon must fit beside Strata's resident MoE; no Docker, JVM, or duplicate databases.
- **Gateway-centric I/O:** agents never speak to Signal directly; channel-neutral `/v1/{informs,approvals,asks}` routes unified principal I/O through `mypai-principal-gateway` (`:22085`).
- **Dagu owns schedules and cron:** `lifeos-workflows-tick`, per-minute `statusline-refresh`, and Linux pagers were retired from Pulse.
- **Live-upgrade rule:** all host upgrades and service restarts go through Principal Gateway (`POST http://127.0.0.1:22085/v1/system/{upgrade,restart}`, `X-MyPAI-Peers-Role: admin`, `Bearer $PRINCIPAL_GATEWAY_TOKEN`).
- **Phase Kickoff Protocol (Phases 8–10):** every phase begins with **(1) `/grill-me`** to lock in exact contracts, schemas, naming, and edge cases with the Principal, followed by **(2) `/swarm` + Coordinator execution** (fresh swarm session per phase, shared interfaces/migrations landed first, parallel `workspace: "share"` workers on disjoint modules, Coordinator-only merges, cumulative regression gates, and live upgrades).

### Model & Session Cadence (Remind Principal on Transitions)

When working through Phases 8–10 in Antigravity, **proactively remind the Principal before each transition** to switch models or open a fresh session:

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

## Phase 10 — Self-Contained `mypai` (`sandbox-ctl` + Confined Local Inference), Sandbox Tightening, Latest Strata, Model Lineup & Streamlined Voice

**Phase Kickoff:** Start fresh on **Neon High** → run **`/grill-me`** (including a research subagent check on the latest upstream Strata commit & `submodules/agents-shared` inventory) → switch to **Orchestrator** for single-track confinement/Strata work or **Neon High** Coordinator for **`/swarm`** slices (keeping live systemd/Strata upgrades Coordinator-only).

### Roadmap Overview

| Milestone | Scope | Size | Est. Budget | Depends On |
| :--- | :--- | :---: | :---: | :--- |
| **`M0`** | Latest Strata Upgrade (`submodules/aur-packages`) via Subagent Audit + Build/Verify | **S** | ~0.25 window | Phase 9 Gate |
| **`M1`** | Migrate `sandbox-ctl` + Local Inference into `mypai` (Retiring `submodules/agents-shared`), Resource Limits, Confined `local-inference.yml`, Non-Polling `:21080/ui` & `:22085/ui` Telemetry + UX Polish | **L** | ~0.75 window | Phase 10 `M0` |
| **`M2`** | Full 4-Manifest Sandbox Tightening Audit (`mypai`, `signal`, `syncthing`, `local-inference`) & Confinement Regression Suite | **M** | ~0.40 window | Phase 10 `M1` |
| **`M3`** | Model Lineup (`Nanbeige4.3-3B` Tiny/Judge, iGPU FIM, `Swift-Qwen4-35B-A3B` Eval) & Streamlined Voice (`Parakeet V3` / `PocketTTS`) | **M** | ~0.55 window | Phase 10 `M1`–`M2` |
| **Gate** | Phase 10 Cumulative Regression Gate (`Phases 0 → 10`) | **S** | ~0.25 window | Phase 10 `M0`–`M3` |

---

### Phase 10 `M0` — Latest Strata Upgrade First (`S`, ~0.25 window, depends on Phase 9 Gate)

- [ ] **Latest upstream Strata discovery (subagent-first):** Delegate a research/prep subagent to run/check `submodules/aur-packages/scripts/update-strata-status.py`, inspect the latest upstream Strata release/commit (superseding the earlier `0.2.31.r99.ga88dd18` target), audit patch drift (`strata-version-commit.patch`, `strata-clear-cache.patch`), and verify build flags (`-DSTRATA_HIP_WAVE32_KERNELS=ON`, standalone `strata-q4-lite` with `-DQ4LITE_HIP=ON` for `gfx1030;gfx1100`; skip `strata-ling32` unless needed).
- [ ] **Build, verify, install & commit:** Regenerate patches via the snapshot-chain workflow, build and verify (`strata --version`, zero `libggml`/`libllama` linkage, `CLEAR_CACHE` strings, `namcap`), install on host, verify serving + S3 sleep reclaim cleanly, and commit updated PKGBUILD/patches + `research/strata-status*` + `scripts/update-strata-status.py` in `submodules/aur-packages`.

---

### Phase 10 `M1` — Migrate `sandbox-ctl` + Local Inference into `mypai` (Deprecate `submodules/agents-shared`), Resource Limits, Confined `local-inference.yml`, Non-Polling `:21080/ui` & `:22085/ui` Telemetry (`L`, ~0.75 window, depends on Phase 10 `M0`)

- [ ] **Absorb all required `submodules/agents-shared` components into `mypai` & deprecate the submodule:**
  - Migrate `sandbox-ctl` (code, templates, tests, docs) plus `local-router.py`, `local-router-ui.html`, `strata-launcher.py`, `kokoro-ctl.py`, and active engine configs out of `submodules/agents-shared` into canonical locations inside `mypai`.
  - Update all references, wrappers, manifests (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`), `Makefile`, CI/tests, `system_ops.py`, and docs (`AGENTS.md`, `README.md`, `docs/`) to use `mypai`-owned `sandbox-ctl` and inference tooling, then deprecate/remove `submodules/agents-shared` submodule usage cleanly.
- [ ] **`sandbox-ctl` resource-limit knobs:** Add optional `limit_memlock`, `limit_as`, `limit_data`, and `limit_rss` directives to `sandbox-ctl` v2 `services:` so GPU/HIP inference engines run cleanly inside confined sandboxes.
- [ ] **Confined `local-inference.yml`:**
  - Create declarative `local-inference.yml` (`local-inference.{slice,target}`, **confined `services:`** with zero real-`$HOME` visibility, `hardware: true`, `ipc_share: true`, RO `/opt/rocm` + `/data/public/machine-learning`, RW NVMe spill dir, and exposed `$XDG_RUNTIME_DIR` marker dir for `strata-reclaimed`) covering router `:21080`, Strata `:20080`, embed `:20082`, rerank `:20086`, STT `:20090`, TTS `:20095`, and image `:20100`.
  - Wire `target="local-inference"` into Principal Gateway `/v1/system/{upgrade,restart}`.
  - Preserve and re-verify S3 sleep hook (`/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `SIGUSR1` spill-then-clear + `/run/user/<uid>/strata-reclaimed`).
- [ ] **Non-polling `local-router.py` GUI (`:21080/ui`):**
  - Default `refreshInterval` to **Off (Manual)** (never destroying/rebuilding charts when idle), add lightweight SSE `/v1/events` push on request completion or backend health flip, and keep 10 s / 30 s as opt-in.
- [ ] **Complete `:22085/ui` `Processes` & `Inference` tabs + zero-refresh SSE push audit:**
  - Parameterize `mypai-desktop-bridge` inspector (`src/mypai/desktop/inspector.py`) to report `local-inference.target` units, `local-inference.slice` process tree, live GPU VRAM & junction temperature, S3 sleep hook state, and `:21080` backend/model/slot telemetry.
  - Audit end-to-end SSE push delivery across every `:22085/ui` tab (`News`, `Work Items`, `Triage`, `Chat`, `Sessions`, `Processes`, `Inference`) to verify new Information items, Work Item transitions, Triage approvals/questions/reviews, and telemetry update automatically without manual browser refresh — including SSE reconnect/resync after gateway restarts or tab sleep, and any mutation paths missing `UiEventBus.publish()`.
  - Fix `:22085/ui` + GNOME Status Pad UX follow-ups from Phase 9 live review:
    - **`Work Items` tab badge (`#badge-board`):** Include active in-flight working items (`planning`/`building`/`verifying`/`shipping`) alongside items awaiting decision so active work never displays as `Work Items 0`.
    - **GNOME Status Pad `Unpark / Review` deep link:** Route `Unpark / Review` directly to `/ui#triage` (fixing fallback to the `News` landing tab after the `Approvals & Questions` → `Triage` rename).
    - **Board-gate Information cards (`Review Ready` / `Needs Plan OK`):** Add a direct **`Review`** action button on Information items carrying `metadata.board_card_id` that opens the Work Item Evidence/Diff review drawer immediately.
- **Upgrade & verify:** Stop legacy `local-inference.sh` units; run `POST /v1/system/upgrade` (`target="local-inference"` and `target="mypai"`); verify all `:21080` endpoints, S3 suspend/resume VRAM reclaim, non-polling `:21080/ui`, and `:22085/ui` `Processes` + `Inference` tabs; run `make all` & `make docs`.

---

### Phase 10 `M2` — Full 4-Manifest Sandbox Tightening Audit (`M`, ~0.40 window, depends on Phase 10 `M1`)

- [ ] **Full sandbox tightening audit (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`):**
  - Audit every sandboxed service and profile to guarantee **zero real-`$HOME` visibility** and minimal mounts/capabilities.
  - Drop unused inherited capabilities on `mypai.yml` services (e.g. remove `audio`, `hardware`, and `pid_share` from services like `mypai-dagu` that do not need them); audit whether `syncthing.yml` config/state mounts can tighten further into `persistent_home`.
  - Add automated sandbox-confinement regression tests.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="all"`); verify every sandbox passes confinement checks; run `make all` & `make docs`.

---

### Phase 10 `M3` — Model Lineup & Streamlined Voice (`M`, ~0.55 window, depends on Phase 10 `M1`–`M2`)

- [ ] **iGPU tiny utility & fast judge (`Nanbeige/Nanbeige4.3-3B` GGUF, `:20081`):**
  - Deploy `Nanbeige4.3-3B` GGUF on iGPU (`vulkan0`, `enable_thinking: false`) under `local-inference.yml` and wire a `tiny`/`fast` role in `local-router.py`.
  - Re-point `omp` background utility roles (`tiny`, `smol`, `commit`, `widget`, session titles) off the `concurrency=1` dGPU Strata instance so routine calls never stall active turns.
  - Expose a lightweight structured-JSON judging helper/extension backed by `Nanbeige4.3-3B` for fast checkups.
- [ ] **Fast iGPU FIM (`:20083`):**
  - Deploy a compact code-FIM GGUF (e.g., `Qwen2.5-Coder-1.5B` or `3B` FIM) on iGPU under `local-inference.yml` and document integration for Zed and the MyPAI stack.
- [ ] **`ukisai/Swift-Qwen4-35B-A3B` dGPU benchmark (gated promotion):**
  - Verify latest Strata compatibility + dynamic steering / uncensor support and benchmark coding & LifeOS tasks head-to-head against `qwen3.8-flash-next`; promote in `omp/agent/models.yml` only if equal or better.
- [ ] **Streamlined Voice A/B benchmark & rollout (`Parakeet V3` / `PocketTTS`):**
  - **STT (`:20090`):** Benchmark **Parakeet V3** (the streamlined engine behind AUR `handy`, without pulling a Tauri GUI into the server) vs. `whisper-large-v3-turbo-q5_0` on DE/EN accuracy & latency; deploy the winner behind `/v1/audio/transcriptions`.
  - **TTS (`:20095`, 0 MiB VRAM):** Benchmark **PocketTTS** (`thorsten` DE / `kathleen` EN, as used in F-Droid `marmeladetts`) vs. `kokoro-onnx` on DE/EN quality, latency, and simplicity; deploy the winner with automatic DE/EN language handling and `opus` + `mp3` output for Signal `--voice-note`.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="local-inference"` and `target="mypai"`); verify iGPU `Nanbeige4.3-3B` titles/judge + FIM latency with zero dGPU Strata stalls, confirm winning STT/TTS DE+EN round-trips via Signal & `local-tools-mcp`, and run `make all` & `make docs`.

---

### Phase 10 Closing Gate — Cumulative Regression Gate (`S`, ~0.25 window)

- [ ] Re-run full `Phases 0 → 10` checks (`mypai`-owned `sandbox-ctl` + 4-manifest confinement audit, zero runtime dependency on `submodules/agents-shared`, `local-tools-mcp`, `peers-mcp`, Principal Gateway + `:22085/ui` + Work Board + `Processes`/`Inference`, Dagu v2.x + `workflow-mcp`, confined `local-inference.target` + latest Strata + S3 sleep + iGPU `Nanbeige4.3-3B`/FIM + streamlined DE/EN Voice, `make all`, `make docs`).
- [ ] Archive completed Phase 10 summary into [History](history.md).

---

## Deferred Backlog (Phase 11+ / On-Demand)

- **Optional `peers.py` package split (`src/mypai/mcp/peers/` + shared `omp_mesh.py`):** Split `src/mypai/mcp/peers.py` (2,234 L) into `src/mypai/mcp/peers/{policy,mesh,workers,discovery,server}.py` and unify the `daemon.sock` wire client across `peers`, `gateway/mesh_client.py`, and `gateway/ui.py` into a shared `src/mypai/omp_mesh.py` module whenever `peers` next receives feature work.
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
