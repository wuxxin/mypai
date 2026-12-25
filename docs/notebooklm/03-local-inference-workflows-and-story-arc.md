# Local Inference, Workflows, and the 20-Phase Story Arc

## One Workstation, Zero VRAM Contention

Running multiple AI services on a single workstation usually falls apart the moment a background summary or autocomplete request stalls your main chat model for twenty seconds. MyPAI solves this through strict **hardware-lane partitioning** behind a single OpenAI-compatible router (`local-router` on `:21080`).

Every caller addresses capabilities strictly by **logical alias** (`chat`, `tiny`, `embedding`, `fim`, `stt`, `tts`, `image`, `rerank`) — never brittle physical filenames — while the router tags every response with the exact resolved model, tracks per-client and per-call-ID usage in SQLite, and pushes live metadata over SSE without idle disk writes.

### The Three Hardware Lanes

1. **Dedicated dGPU Lane (24 GiB RX 7900 XTX, `concurrency=1`):**
   Hosts **`local-chat-strata`** running a hybrid GPU/RAM Mixture-of-Experts chat and vision model (`qwen3.8-flash-next` with BF16 vision, bilingual speculative MTP drafting, and elastic KV cache). Nothing else is allowed to touch the discrete GPU. Inactive conversation contexts spill seamlessly into a persistent 24 GiB NVMe LRU tier (surviving reboots), and a systemd sleep hook cleanly flushes and unloads GPU memory via `SIGUSR1` before host S3 deep suspend so suspend/resume never deadlocks.

2. **Isolated iGPU Lane (8 GiB Radeon UMA, ROCm/HIP hidden):**
   By hiding ROCm and pinning `Vulkan0`, three fast utility models run continuously with **zero discrete GPU impact**:

   - **`tiny` (`Nanbeige4.3-3B`):** Structured JSON classification, chat idle summaries, Work Board privacy triage, dictation cleanup, and **lightweight LifeOS hooks** — moving prompt-processing hooks off the busy dGPU cut typical hook latency from ~18.6 seconds down to under 2 seconds.
   - **`embedding` (`Qwen3-Embedding-0.6B`):** 1024-dimensional normalized vectors powering hybrid PostgreSQL `pgvector` + full-text recall and local agent memory.
   - **`fim` (`Qwen2.5-Coder-1.5B`, `f16` KV cache):** Real-time IDE Fill-in-the-Middle autocomplete (integrated directly into Zed) with zero interference on active agent turns. Keeping `f16` KV cache preserves attention fidelity on small GQA heads.

3. **Passive CPU Lane (0 MiB GPU VRAM):**
   Runs both voice engines with passive OpenMP threading so desktop rendering and GPU inference stay responsive:

   - **`stt` (`sherpa-onnx` Parakeet-TDT-0.6B-v3):** Auto-detects 25 European languages (including German and English) at 17–21× real-time on CPU with automatic valley-RMS chunking for long clips.
   - **`tts` (`kokoro-onnx` 82M):** Delivers natural bilingual German/English speech with `<250 ms` streaming time-to-first-audio, voice blending, and multi-speaker dialogue tags. Selected after a live head-to-head German A/B benchmark against Piper/Thorsten High where Kokoro achieved roughly 2× better round-trip intelligibility in a single resident server.

### Full-Duplex Local Realtime Voice

WebUI Voice Mode bridges directly into the router's WebSocket realtime pipeline: Silero VAD detects speech endpoints locally, `sherpa-onnx` transcribes committed utterances, Strata streams clause-level responses, and `kokoro-onnx` streams 24 kHz audio back — supporting instant barge-in cancellation the moment the user starts speaking again. Both WebSocket hops enforce strict origin checks before accepting connections.

---

## Single-Source-of-Truth Pricing (`config/pricing.yml`)

Even though local inference and subscription-based cloud plans carry **`$0.00` direct per-token bills**, operators still want honest intuition about workload scale and efficiency.

MyPAI keeps one canonical pricing table (`config/pricing.yml`), mounted read-only into both the inference router and the Principal Gateway. Every telemetry summary calculates **`Estimated API Price`** (`api_equiv_usd`) at read time using current public vendor reference rates alongside actual `$0.00` spend, flags stale pricing (`>90 days`) or genuinely unmapped models, and displays historical turns missing model metadata cleanly as `(unreported)`.

A monthly scheduled workflow (`pricing-check.yaml`) validates numeric bounds and checks public vendor URLs in read-only mode — **never overwriting config automatically**, instead filing a Work Board idea with the proposed diff whenever vendor rates drift.

---

## Dagu Workflows: 7 Queues, 23 DAGs

All scheduled jobs, long-running multi-step pipelines, and durable background one-shots run on **Dagu `v2.31.1`** split across 7 purpose-built queues:

- **Local private queues (`cron-local`, `intake-local`, `exec-local`):** Run on local workers that mount private LifeOS storage and serialize heavy GPU work (`max-active-runs=1` mutex on `exec-local`).
- **Cloud coding queues (`plan-cloud`, `build-cloud`, `verify-cloud`):** Run on the cloud coordinator with zero private LifeOS mount, leveraging isolated git worktrees and configurable timeouts/heartbeats.
- **Serial shipping queue (`ship-serial`):** Executes final approved ship transitions safely one at a time on local storage.

Key production workflows include:

- **Daily life & memory:** 30-minute read-only PIM sync (with least-privilege secrets scoped solely to `pim-sync-local.yaml` and clean degraded skipping when unset), Morning Brief (`08:30`), Evening/Weekly/Monthly reviews, nightly Signal harvest & memory consolidation, and security hygiene.
- **Observability & maintenance:** Monthly pricing drift check (`pricing-check.yaml`), multimodal document/audio ingest, and human-in-the-loop smoke testing (`hitl-smoke.yaml`).
- **The 8-DAG Work Board Pipeline:** `intake-local` classifies privacy scope (fail-closed default: `private_required`), `plan-{local,cloud}` generates a structured plan awaiting approval, `build-{local,cloud}` implements inside an isolated git worktree, `verify-{local,cloud}` gathers deterministic and audit evidence packs (with a 6-class failure router automatically rewinding verify errors or backing off transient cloud outages), and `ship-serial` merges cleanly after final approval.

---

## The 20-Phase Story Arc

MyPAI did not arrive as a monolithic rewrite; it matured deliberately across twenty disciplined phases:

- **Foundation (Phases 0–7):** Built bare-metal declarative sandboxing (`sandbox-ctl` v2), deployed local GPU/iGPU/CPU inference behind one router, wired LifeOS onto `omp` with hooks and shims, and stood up the deterministic Principal Gateway over Signal, GNOME Desktop, and PostgreSQL.
- **Unified Control Plane & Hybrid Execution (Phases 8–15):** Unified informs, asks, approvals, and chat timelines; introduced the 4-server MCP spine, Work Board with dual private/non-private storage roots, `DecisionEngine` + Evidence Packs, read-only local PIM pipelines, and real-time voice/dictation.
- **Hardening, Redesign & Dogfooding (Phases 16–20):** Delivered the clean-slate Svelte 5 Control Plane redesign, 4-mode presence routing, cookie-only live session inspection, `(Bio)-Feedback`, head-to-head German TTS evaluation, and finally **Phase 20** — eliminating real execution friction measured from live logs, offloading hot-path hooks to `tiny`, fixing hook call-tree parentage and SSOT pricing, unifying slash commands across Signal/WebUI/TTY with explicit steering, activating and repairing live read-only PIM, adding Work Board dogfooding ergonomics, and consolidating documentation into crisp, navigable guides with strict `<= 9`-block diagrams.

The result is a quiet, inspectable, self-hosted assistant: **local by default, cloud when useful, deterministic whenever possible, and always under human control.**
