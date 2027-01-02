# Local Inference, Personal Signal Ingestion, Work Board & the 23-Milestone Arc

## Self-Contained Local Inference Behind `local-router`

MyPAI eliminates GPU contention on a single workstation through strict **hardware-lane partitioning** behind one OpenAI-compatible router (`local-router` on `127.0.0.1:21080`), while pairing cleanly with isolated cloud frontier agents when heavy non-private coding helps.

Callers request **logical aliases** (`chat`, `tiny`, `embedding`, `stt`, `tts`, `image`) — never hardcoded model filenames. `local-router` handles slot admission, automatic `local-tiny` `16k`-context overflow escalation to `chat` (`X-MyPAI-Fallback-From: tiny`), separate tracking for benign client aborts (`499`) versus real backend errors (`5xx`/`504`), and live SSE telemetry.

### Three Zero-Contention Local Hardware Lanes

1. **Dedicated dGPU Lane (24 GiB RX 7900 XTX, `concurrency=1`):**
   Runs **`local-chat-strata`** (`Strata v0.2.48` + `python-llguidance 1.11.0`) serving a hybrid GPU/RAM Mixture-of-Experts chat and Elastic Vision model with constrained JSON schema token masks, NVMe conversation spill surviving restarts, and a systemd S3 deep-sleep hook reclaiming GPU memory via `SIGUSR1`.

2. **Isolated iGPU Lane (8 GiB Radeon UMA, `Vulkan0`, `ggml 1.3.0` / `llama-cpp 1.2.0`):**
   Always-warm utility models with zero discrete GPU impact:

   - **`tiny` (`Nanbeige4.3-3B`):** Structured classification, chat summaries, Work Board privacy triage, dictation cleanup, and sub-2-second LifeOS hooks.
   - **`embedding` (`Qwen3-Embedding-0.6B`):** 1024-dimensional normalized vectors powering PostgreSQL `pgvector` + `pgroonga` hybrid recall.
   - **`local-fim` cleanly paused for iGPU headroom:** Fill-in-the-Middle completion is switched `enabled: false` (retaining its config plus an optional `"mode": "manual"` Zed example) to free iGPU VRAM/Vulkan headroom for Milestone 23's CPU-vs-iGPU audio benchmark (`benchmarks/bench_audio_igpu.py`).

3. **Passive CPU Speech Lane (`bin/local-stt`, `bin/local-tts`):**
   Engine-agnostic launchers named 1:1 with `local-stt.service` and `local-tts.service` keep desktop rendering fluid:

   - **`stt` (`sherpa-onnx` Parakeet-TDT-0.6B-v3):** Bilingual German/English auto-detection across 25 European languages at 17–21× real-time on CPU.
   - **`tts` (`kokoro-onnx` 82M):** Natural bilingual German/English streaming synthesis (`<250 ms` time-to-first-audio) inside one resident process.

### 2-Year ISO-Week Rollups & SSOT Pricing

Reference pricing (`config/pricing.yml`) is mounted read-only into both `local-router` and `mypai-gateway`, computing **`Estimated API Price`** alongside `$0.00` actual local spend. Both PostgreSQL (`mypai-gateway`) and SQLite (`local-router`) maintain **104-week (2-year) ISO-week rollups** surfaced in `#/sessions` for cache-hit, `tok/s`, error-rate, and local-vs-cloud volume comparisons.

---

## Settle/Batch Personal Signal Ingestion & Local Learning

Personal files arrive continuously from phones, cameras, downloads, and screenshots. **`src/mypai/ingest/`** prevents duplicate watchers, partial-file errors, and notification storms through four hard invariants:

- **Instant vs. batch split:** Lightweight live `watchfiles` runs **strictly on instant drop roots** (`~/device/*/audionotes` and `~/device/inbox`). All bulk/archive roots (`~/document`, `~/download`, `~/device/*/camera`, `~/device/*/documents`, screenshots) run via scheduled Dagu `mypai ingest scan` jobs sharing one `0600` WAL ledger (`signal-ingest-ledger.db`) and declarative `USER/CONFIG/storage.yml`.
- **Settle-down debounce:** Ignores temporary transfer files (`.syncthing.*.tmp`, `*.part`, `*.tmp`) and waits for unchanged `(mtime, size)` before enqueueing.
- **Anti-spam bounded batches:** Coalesces bursts into manageable blocks emitting at most one concise batch digest — never per-file alerts or LLM storms.
- **Safe `baseline_only` default:** New watched roots baseline safely with zero destructive sweeps on legacy archives.

Integrated pipelines cover public library `xberg` indexing, hash-verified phone-camera filing (safe 6-month cleanup only when archive-verified), phone documents, Strata Elastic Vision screenshot triage, `0`-LLM bodyscale + lossless WellTrack import (`body.jsonl`), GitHub stars, and multi-track YouTube subtitles. Nightly local learning routes non-PII fixes to Work Board `ideas` via `WorkRedact` and personal preferences to host-local `0600` **`~/.omp/agent/LOCAL_ADDITIONS.local.md`** (excluded from cloud, ephemeral, and workflow runs).

---

## Automated Judge, Auto-Decision Work Board & Unified Live Visibility

MyPAI turns routine triage into calm, auditable automation while keeping humans firmly in charge of consequential choices:

- **Constrained-Decoding `DecisionEngine` (`workflow_human_gate`):** Uses `Strata` + `llguidance` token masks across approvals, asks, Work Board reviews, and Dagu human gates. A **hard non-overridable floor** requires human approval for high-risk actions (upgrades, restarts, privileged profiles, destructive actions, privacy downgrades); malformed JSON, low confidence, or timeouts always fail closed to the Principal.
- **Auto-Decision Work Board:** Automatically verifies whether cards are still applicable (`Verify Still Applicable`) before burning build compute and runs `Verify-Before-Merge` ahead of shipping. Separates collapsed **`Shipped`** from **`Parked`**, pins a live **Lifecycle Header** above 4 remembered subtabs (`1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity`), and strips private paths/details via `WorkRedact` before any cloud lane touches a card.
- **Unified Live Visibility (`mypai-gateway` Roster Entity + RAM-Only Traces):** Every Gateway-internal LLM call (judges, verifiers, `AudioIntentRouter`, memory summaries) flows through **`GatewayLlmRunner`** into a RAM-only **`LiveCallRegistry`** (ring buffer with TTL eviction, SSE fan-out). PostgreSQL `principal_turn_telemetry` (`001`–`019` migrations) stays **strictly numeric and metadata-only**, while `#/sessions` renders **`mypai-gateway`** alongside named sessions and gives Dagu `omp-call`/`agy-call`/`llm-call` runs full live `tools[]`, thinking, token, and Call-Tree parity.

```mermaid
flowchart LR
    GWCalls["GatewayLlmRunner<br/>(Judges, Verify, Audio, Memory)"] --> Reg["RAM-Only LiveCallRegistry<br/>(TTL Ring Buffer + SSE)"]
    DaguRuns["Dagu Runs (27 DAGs)<br/>omp-call / agy-call / llm-call"] --> Reg
    Named["Named RPC Sessions<br/>(principal-chat, lifeos-ops, agy-ops)"] --> Reg
    Reg --> UI["#/sessions Unified Live View<br/>Roster: mypai-gateway + Abort"]
```

---

## Dagu `v2.32.1`: 27 Canonical DAGs, 7 Queues & Zero Raw HTTP

Dagu `v2.32.1` (held before upstream's breaking `v3.0` namespace rewrite) orchestrates **27 canonical DAGs** across **7 queues** and strictly **2 persistent worker classes** (`local` private vs. `cloud` isolated — never privileged daemons):

- **Local private queues:** `cron-local` (2), `intake-local` (1), `exec-local` (1, GPU-serialized).
- **Cloud coding queues:** `plan-cloud` (3), `build-cloud` (3), `verify-cloud` (3) inside isolated git worktrees.
- **Serial ship queue:** `ship-serial` (1) landing approved merges one at a time.

Every DAG talks to the Gateway cleanly via the single **`bin/mypai`** CLI (zero inline `curl`/`urllib`/`fetch` calls). Workflows span daily rituals (`morning-brief`, `evening-review`, `weekly-review`, `monthly-review`, `pim-sync-local`, `pricing-check`), personal automation (`personal-signal-ingest`, `personal-checklist-hitl`), LifeOS maintenance (`lifeos-memory-consolidation`, `lifeos-cost-aggregation`, `lifeos-security-hygiene`, `lifeos-state-log-pruning`, `lifeos-proposal-gc`, `lifeos-vigil-tick`), the full Work Board pipeline (`intake-local`, `board-dedup-triage`, `plan/build/verify-{local,cloud}`, `ship-serial`), bounded local optimization (`hillclimb-local`), and evaluation (`assay-evals`, `multimodal-ingest`, `hitl-smoke`).

---

## 4-Layer Automated E2E Pyramid & the 23-Milestone Story Arc

MyPAI protects its desktop and WebUI experience with a fast, layered automated test pyramid:

1. **Layer 1 — `bun` + `happy-dom` (`~2s`):** Store and component unit tests (`make all` + CI).
2. **Layer 2 — Playwright WebKit + `axe-core` (`~20s`):** Full keyboard navigation across all 5 views, accessibility contrast audit, and Half/Full × Light/Dark screenshots (`make web-e2e` + CI).
3. **Layer 3 — Real `mypai-console` under headless `weston` (`~15s`):** Real GTK4 + `WebKitGTK 6.0` D-Bus lifecycle, cookie-only `401` enforcement, deep links, and preference sync (`make console-e2e` + CI).
4. **Layer 4 — Headless GNOME Shell 51 (`~25s`):** Local Arch host verification of `mypai@mypai` 3-way docking, `Bauchbinde` overlay, and prefs (`make gnome-e2e`).

### Evolution Across 23 Disciplined Milestones

- **Foundations (Milestones 0–7):** Declarative `systemd --user` + `sandbox-ctl` v2 confinement, hardware-lane partitioning behind `local-router`, LifeOS on `omp`, and the deterministic Gateway over Signal, GNOME, and PostgreSQL.
- **Unified Control Plane & Hybrid Execution (Milestones 8–15):** Unified timelines, dual private/non-private Work Board workspaces, `DecisionEngine` + Evidence Packs, local PIM, and local desktop voice/dictation.
- **Ergonomics, Hardening & Telemetry (Milestones 16–22):** Svelte 5 Control Plane, 4-mode presence routing, Bio-Feedback, German TTS A/B benchmark, `tiny` hook offloading, zero-polling SSE architecture, unified `mypai@mypai` extension, `omp v19.9.1`, `Strata v0.2.48` + `llguidance`, and `LifeOS v10.0.311.1`.
- **Milestone 23 — Sovereignty, Unified UX & Automated Quality:** Reconsolidated repo layout (`src/{webui,gnome-extension,diff-renderer}`, `config/workflows/`, `benchmarks/`, `tests/{unit,contracts,pg,e2e,ts}`); unified **26 clean `bin/` executables** centered on **`bin/mypai`** and engine-agnostic **`bin/local-stt`/`bin/local-tts`**; rolled out the **8-token cryptographic local-vs-cloud split** and **Gateway sole PIM vault** (47 MCP tools incl. 11 local `pim_*` + `desktop_banner`); added path-symmetric Private Tier mounts and `hotrun-omp-real-home`; launched **`src/mypai/ingest/`** settle/batch ingestion + `LOCAL_ADDITIONS.local.md`; added the **6-channel `AudioIntentRouter`**, smooth click-through **`Bauchbinde`** banners, multi-player **MPRIS+**, and unified `GET/PATCH /ui/preferences`; shipped **OKLCH Half/Full 5-view WebUI** (`F1–F5`, 4-tab Work Card Detail, `Shipped` vs `Parked`), **Unified Live Visibility** (`mypai-gateway` Roster entity, RAM-only `LiveCallRegistry`, Dagu live parity across 27 DAGs & 7 queues), and the **4-layer E2E pyramid** (`make e2e`).

The result is a calm, fast, verifiable, user-owned personal AI: **natural anywhere, sovereign by design, automated safely, and strictly under human control.**
