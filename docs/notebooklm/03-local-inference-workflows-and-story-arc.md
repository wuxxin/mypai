# Local-First Hybrid Stack, Workflows & the 21-Milestone Story Arc

## One Bare-Metal Workstation + Isolated Cloud Muscle

Running local AI smoothly on a single workstation fails the moment an IDE autocomplete burst or background hook stalls your primary chat model. MyPAI eliminates contention through strict **hardware-lane partitioning** behind one OpenAI-compatible router (`local-router` on `127.0.0.1:21080`), while pairing cleanly with **isolated cloud frontier coding agents** for heavy non-private engineering.

Every caller requests capabilities by **logical alias** (`chat`, `tiny`, `embedding`, `fim`, `stt`, `tts`, `image`) — never hardcoded model filenames. `local-router` resolves the active backend, enforces queue admission, catches backend timeouts (`504`) and client disconnects (`499`) with instant slot release, fast-sheds saturated IDE autocomplete queues (`429`) so interactive work never stalls, and streams live usage telemetry to the WebUI over SSE.

### The Three Zero-Contention Local Hardware Lanes

1. **Dedicated dGPU Lane (24 GiB RX 7900 XTX, `concurrency=1`):**
   Runs **`local-chat-strata`** (`Strata v0.2.44`) serving a hybrid GPU/RAM Mixture-of-Experts chat and vision model with bilingual speculative drafting, RDNA3 TTM-aware elastic KV caching, and persistent NVMe conversation spill surviving restarts. Nothing else touches the discrete GPU. Before host S3 deep suspend, a systemd sleep hook cleanly drains and reclaims GPU memory via `SIGUSR1` so suspend/resume stays rock-solid.

2. **Isolated iGPU Lane (8 GiB Radeon UMA, `Vulkan0`, ROCm/HIP hidden):**
   Three always-warm utility models run continuously with **zero discrete GPU impact**:

   - **`tiny` (`Nanbeige4.3-3B`):** Structured JSON classification, chat idle summaries, Work Board privacy triage, voice dictation cleanup, and **lightweight LifeOS hooks** — moving prompt-processing hooks off the busy dGPU slashed hook latency from ~18.6 seconds down to under 2 seconds.
   - **`embedding` (`Qwen3-Embedding-0.6B`):** 1024-dimensional normalized vectors powering hybrid PostgreSQL `pgvector` + full-text recall and local agent memory.
   - **`fim` (`Qwen2.5-Coder-1.5B`, `f16` KV cache):** Real-time Fill-in-the-Middle code completion integrated cleanly into Zed (`"subtle"` mode) with zero interference on active agent turns.

3. **Passive CPU Lane (0 MiB GPU VRAM):**
   Runs bilingual speech engines with passive OpenMP threading so desktop rendering and GPU inference stay fluid:

   - **`stt` (`sherpa-onnx` Parakeet-TDT-0.6B-v3):** Auto-detects 25 European languages (including German and English) at 17–21× real-time on CPU with automatic valley-RMS chunking.
   - **`tts` (`kokoro-onnx` 82M):** Natural bilingual German/English streaming speech with `<250 ms` time-to-first-audio, chosen after a live German A/B benchmark showing roughly 2× stronger round-trip intelligibility in a single resident process.

### Seamless Hybrid Pairing with Isolated Cloud Frontier Agents

When a non-private coding task benefits from frontier cloud reasoning, MyPAI dispatches it either to interactive cloud coding harnesses, warm **`session:agy-ops`** (eliminating cold startup overhead), or Dagu's cloud coding queues (`plan-cloud`, `build-cloud`, `verify-cloud`). Cloud workers run inside isolated git worktrees with **zero private LifeOS mount**, while local private sessions run 100% locally on Strata and iGPU/CPU backends — giving the Principal frontier software engineering speed alongside uncompromised local privacy.

---

## 2-Year ISO-Week Rollups & SSOT Pricing (`config/pricing.yml`)

Even when local inference and flat-rate subscriptions incur **`$0.00` marginal per-token cost**, operators need honest long-horizon visibility into volume, cache efficiency, speed, and reliability:

- **SSOT Reference Pricing (`config/pricing.yml`):** Mounted read-only into both `local-router` and `mypai-gateway`. Telemetry computes **`Estimated API Price`** (`api_equiv_usd`) alongside `$0.00` actual local spend, flags stale pricing tables (`>90 days`), and runs a monthly read-only drift check (`pricing-check.yaml`) that proposes diffs as Work Board ideas without auto-overwriting config.
- **2-Year (`104`-Week) ISO-Week (`Mo–So`) Rollups:** Both `mypai-gateway` (PostgreSQL) and `local-router` (SQLite) persist compact weekly rollup snapshots alongside 30-day granular logs. In `#/sessions → Weekly (2y)`, native inline SVG charts compare any two weeks (`W` vs `W-1` or `YoY W-52`) across local vs. cloud tokens, estimated API value, cache-hit percentages, median/p95 `tok/s`, and HTTP error counts (`5xx`/`504`/`499`).

---

## Dagu Workflows: 7 Queues, Strictly 2 Persistent Worker Classes

Scheduled rituals, multi-step pipelines, and durable background tasks run on **Dagu `v2.32.1`** (intentionally held before upstream's breaking `v3.0` namespace rewrite) across 7 purpose-built queues:

- **Local private queues (`cron-local`, `intake-local`, `exec-local`):** Run on local private workers with `max-active-runs=1` GPU serialization on `exec-local`.
- **Cloud coding queues (`plan-cloud`, `build-cloud`, `verify-cloud`):** Run on isolated non-private cloud workers inside dedicated git worktrees.
- **Serial shipping queue (`ship-serial`):** Executes final human-approved merges cleanly one at a time.

Because high-privilege operations delegate dynamically to zero-daemon ephemeral workers (`mypai-priv-<uuid>.service`), MyPAI needs **strictly 2 persistent worker classes** (`local` private vs. `cloud` isolated) — neither class ever holds KeePassXC access or write credentials.

Signature workflows include:

- **Daily Life & PIM:** 30-minute read-only PIM sync (with read-only credentials scoped exclusively to `pim-sync-local.yaml`), Morning Brief & Evening Review driven via surface-aware `ConversationStarter`, nightly memory consolidation, and monthly pricing checks.
- **8-DAG Work Board Pipeline:** `intake-local` classifies privacy scope (fail-closed `private_required` default) → `plan-{local,cloud}` proposes a structured plan for review → `build-{local,cloud}` implements in an isolated worktree → `verify-{local,cloud}` produces deterministic test + diff + audit evidence packs (with measured-keep discipline and explicit stop reasons) → `ship-serial` lands approved changes cleanly.
- **Bounded Local Optimization (`hillclimb-local`):** Integrates LifeOS's HillClimbing loop strictly on local storage (`survey → start --budget N → exp/measure → plateau → close`), surfacing winning diffs as standard Gateway approvals.

---

## The 21-Milestone Story Arc

MyPAI matured deliberately across twenty-one disciplined Milestones rather than a brittle monolithic rewrite:

- **Foundation (Milestones 0–7):** Established declarative `systemd --user` + `sandbox-ctl` v2 confinement, partitioned dGPU/iGPU/CPU inference behind `local-router`, wired LifeOS onto `omp`, and stood up the deterministic Principal Gateway over Signal, GNOME Desktop, and PostgreSQL.
- **Unified Control Plane & Hybrid Execution (Milestones 8–15):** Unified informs, asks, approvals, and chat timelines; added Work Board dual private/non-private workspaces, `DecisionEngine` + Evidence Packs, read-only local PIM pipelines, and local voice/dictation.
- **Hardening, Ergonomics & Dogfooding (Milestones 16–20):** Delivered the Svelte 5 Control Plane, 4-mode presence routing, Bio-Feedback, head-to-head German TTS evaluation, hot-path `tiny` hook offloading, call-tree telemetry parentage, and SSOT pricing.
- **Milestone 21 — Unified Experience, Role-Bound Security & Zero-Bloat Consolidation:** Completed a full core-technology sweep (`omp v19.8.15`, `Dagu v2.32.1`, `Strata v0.2.44`, `signal-cli` + `libsignal 0.109.2`, `Vite 8.4.6` Rolldown); replaced shared tokens and spoofable headers with 6 cryptographically role-bound tokens, one role-gated `mypai` MCP, single-origin `/pulse/*` and `/dagu/*` proxies, and host-brokered ephemeral privileged workers; unified the entire WebUI into zero-top-chrome 50/50 views alongside a `<30ms` GNOME 51 Quake Dropdown and upgraded Signal companion (`✓✓` receipts, all-message reactions, `1,2,4` multi-select, Priority-0 `xxx` purge-stop); added formal Session Lifecycles, Two-Stage Stall Watchdog, `session:agy-ops`, and 2-year ISO-week rollups; retired legacy shims and 9 redundant UI components cleanly.

The result is a fast, quiet, user-owned personal AI: **local by default, hybrid when useful, deterministic whenever possible, and strictly under human control.**
