# Phase 11 Design Spec — Foundation, Core Tech Consolidation & LifeOS Upgrade

> **Status:** Completed & Live-Verified (2026-12-21) · **Execution Profile:** High-Throughput Swarm (6 disjoint parallel tracks after `M0`) · **Closing Gate (`Phases 0 → 11`):** PASS (`mypai.target` 15/15, `local-inference.target` 6/6, LifeOS `v10.0.311.1`, `448/448` pytest, `89/89` bridge-test).

## 1. Objective & Architectural Principles

Phase 11 consolidates MyPAI's entire runtime foundation before Phase 12 (Principal Attention Contract + Hybrid Work-Board + PIM skills) and Phase 13 (Clean-Slate Svelte 5 WebUI):

- **Clean cutover, zero legacy baggage:** Migrate live systems cleanly and delete superseded code, manifests, or docs immediately (no dual runners, no silent fallbacks).
- **Single source of truth (SSOT):** Keep `bin/omp-call` / `bin/llm-call` as the sole agent invocation wrappers; derive active model downloads from canonical config; keep all live configs derived from repo sources via Principal Gateway `POST /v1/system/upgrade`.
- **Privacy & sandbox boundaries intact:** Cloud `agy` never touches `~/agent-private/lifeos`; live LifeOS cutover steps execute via a local `lifeos` peer (`peers-mcp`) gated by explicit Principal Approval and full dereferenced backup (`tar -hzcf`).
- **iGPU VRAM reclamation:** Free ~2.5–3 GiB on iGPU `Vulkan0` (currently `6.2 / 8.0 GiB`) by benchmarking and cutting over `local-stt` (`:20090`) and `local-embedding` (`:20082`) to CPU (dropping `hardware: true` on both units), clearing headroom for desktop, `local-tiny`, and future Phase 14 `local-fim` (`:20083`).

---

## 2. Milestone & `/swarm` Topology

Phase 11 executes in **three clean stages** under the **High-Throughput Swarm Profile** (Neon High Coordinator; parallel `workspace: "share"` workers on strictly disjoint file sets):

| Stage | Owner / Model | Scope & Disjoint File Ownership |
| :--- | :--- | :--- |
| **`M0` — Clean Baseline Checkpoint** | Coordinator (Neon High) | Review & commit the already live-verified pre-reboot binary-upgrade working tree in `submodules/aur-packages` and `mypai` so every `/swarm` worker branches from a spotless commit. |
| **Wave 1 — 6 Parallel Tracks** | 6 disjoint `workspace: "share"` workers | **T1** Core Upgrades Adoption (Neon High) · **T2** Phase Playbook (Hydrogen High / Flash) · **T3** Telemetry & `local-download` (Neon High) · **T4** LifeOS Upstream Audit & Modular Overlay (Neon High) · **T5** CPU `sherpa-onnx` STT & CPU Embedding (Neon High) · **T6** GSConnect Bridge (Hydrogen High / Neon High). |
| **Closing Gate & Live Cutover** | Coordinator (Neon High) | Merge all 6 worktrees, run `make all && make docs`, trigger live upgrades via `POST /v1/system/upgrade`, execute `strata-hipblaslt.txt` recalibration against ROCm `100500`, run Principal-approved live LifeOS cutover via local `lifeos` peer (`peers-mcp`), run cumulative Phases 0 → 11 regression gate, archive to [History](../history.md), and commit. |

---

## 3. Track Specifications & Contracts

### Track 1 — Core Upgrades Adoption & Status Finalization

Follows [Core Upgrade & Integration Flow](../core-upgrade-flow.md) Stage 6 on top of the live-verified pre-reboot binary baseline (`Strata 0.2.36.1`, `oh-my-pi 19.8.6`, `Dagu 2.31.1`, Arch `ggml 1.2.0` / `llama-cpp 1.1.1` / `whisper-cpp 1.9.5`, `signal-cli 0.14.11` / `libsignal-client 0.108.8`, `groonga 16.1.4` / `pgroonga 4.0.4`):

- **Dagu `2.31.1`:**
  - Keep `bin/omp-call` / `bin/llm-call` as the **single canonical runner** (do not introduce a competing Dagu `harness.run` path).
  - Adopt `fail_on` (`#5285`) where appropriate in DAGs, wire `DAG_FAILED_STEPS` (`#5192`) into `workflows/dagu/base.yaml` failure notification handlers, adopt `dagu_watch` (`#5153`) in `workflow-mcp` docs/usage, and audit DAGs/configs for the upcoming `projects` → `namespaces` rename before `v2.32.0`.
- **`oh-my-pi 19.8.6`:**
  - Audit shared stdio `peers-mcp` / `principal-mcp` behavior across concurrent `omp` and `lifeos` sessions.
  - Audit `src/mypai/gateway/chat_forms.py` (and related RPC handlers) for `toolCallId` / `parentToolCallId` on approval dialogs.
  - Evaluate `modelRoleStorage: session` and `model-instructions/`; adopt only if strictly cleaner than current `omp/agent/` config.
- **Signal (`signal-cli 0.14.11` / `libsignal-client 0.108.8`):**
  - Audit `mypai-principal-gateway` Signal formatter UTF-16 text-style offsets (`#2167`) and poll validation (`#2174`), with unit/regression tests covering multibyte/emoji UTF-16 edge cases.
  - Evaluate `--quote-group-id`, `isUnidentifiedSender` (`#2172`), and SSE pre-connect buffering (`#2166`).
  - Remove unused legacy `submodules/aur-packages/signal-cli-rest-api-git/` (retiring dead legacy packaging cleanly).
- **Strata `0.2.36.1`:**
  - Finalize `submodules/aur-packages/research/strata-status-summary.md` (along with `oh-my-pi`, `dagu`, `llama`, and `signal` summaries, converting `Upcoming (preview)` headers into dated finalized entries).
  - Re-calibrate `config/inference/strata-hipblaslt.txt` live against ROCm runtime `100500` (`file=100202` mismatch fix) during the Coordinator Closing Gate.

### Track 2 — Reusable Phase Design Playbook (`docs/phase-playbook.md`)

Create `docs/phase-playbook.md` (linked from `AGENTS.md`, `mkdocs.yml`, and `docs/todo.md`) codifying MyPAI's proven engineering and execution doctrine from Phases 0–10:

- **Core design philosophies:**
  - Swift live cutovers with immediate legacy deletion (zero backward-compatibility shims or dead fallback paths left behind in code, manifests, or docs).
  - Single Source of Truth (SSOT) across configs, manifests, prompts, skills, and CLIs; derived live copies strictly updated via Principal Gateway `POST /v1/system/upgrade`.
  - Clean architectural uniformity across sibling components (naming confirmation before building; no silent fallbacks or implicit magic).
  - Offline test coverage (`make all`, `make docs`) plus cumulative Phases `0 → N` live regression gates before closing any phase.
  - **Docs discipline during rapid churn:** During heavy architectural phases (e.g., Phases 11–15), keep only operational SSOT files current (`AGENTS.md`, `docs/todo.md`, `docs/phaseN-design-spec.md`, `docs/history.md`, and directly touched runbooks); defer full narrative restructures to a dedicated stabilization cap once interfaces settle.
- **Reusable Phase Lifecycle:**
  - Step 1: `/grill-me` (lock contracts, schemas, naming, and boundaries into `docs/phaseN-design-spec.md`).
  - Step 2: `M0` clean baseline / shared migrations.
  - Step 3: Parallel `/swarm` waves (`workspace: "share"`, disjoint file ownership, Coordinator-only merges).
  - Step 4: Live upgrade, cumulative verification, archive to `docs/history.md`.
- **General Execution-Budget Profiles (plan-agnostic):**
  - **Standard Quota Profile:** 5h-aware throttling, Orchestrator for single-threaded prep, lean swarm concurrency, routine work on `flash` / `flash_lite`.
  - **High-Throughput Swarm Profile:** Unconstrained ~1-week sprint headroom, 4–6 parallel `workspace: "share"` workers (frontier model on architecture/backend, Hydrogen High / Flash on docs/mechanical slices).

### Track 3 — Observability & `local-download active-models`

- **Desktop Bridge Telemetry (`src/mypai/desktop/inspector.py`, exposed via `/v1/overview`, `/v1/inference-host`, `/v1/proc`):**
  - Fix `_find_mypai_slice_cgroup_dir()` to resolve nested systemd slices (`local.slice/local-inference.slice`) so `/v1/proc?slice=local-inference` and `overview.host.local_inference_procs` return `ok: true` with per-unit / per-process CPU time, CPU%, threads, and RSS.
  - Extend `collect_gpu_telemetry()` with card-level GTT (`mem_info_gtt_used`, `mem_info_gtt_total` → `gtt_used_bytes`, `gtt_total_bytes`, `gtt_used_mib`, `gtt_total_mib`) for both `dgpu` (`card1`) and `igpu` (`card2`).
  - Add `collect_drm_process_memory()` parsing host `/proc/<pid>/fdinfo/*` (`drm-memory-vram`, `drm-memory-gtt`, `drm-client-id` deduplication) attributed by GPU (`dgpu` vs. `igpu`) and grouped by `local-inference` services vs. `desktop` apps, exposed as `drm_processes` on `/v1/inference-host`.
  - Full offline unit tests using mock sysfs/proc/cgroup fixtures.
- **Active-Models Downloader (`bin/local-download` → `src/mypai/inference/download_helper.py`):**
  - Add `local-download active-models [--dry-run] [--models-dir <dir>] [--only <role>]` alongside `merge-mtp`, `benchmark-context`, and `hindsight-context`.
  - Read active production model paths/specs from a single canonical source (no duplicated hard-coded list drifting from `local-inference.yml` / `config/inference/router.yml`), supporting `qwen3.8-flash-next`, `Nanbeige4.3-3B`, `Qwen3-Embedding-0.6B`, the active STT model, and `kokoro-onnx`, with resumable downloads and SHA/size checks.

### Track 4 — LifeOS Upstream Upgrade & Modular Overlay

- **Cloud `/swarm` Preparation (public upstream + repo only):**
  - Fetch the latest public `danielmiessler/LifeOS` release tarball into `scratch/` (comparing against current `v8.761.0` `fb9aef4`).
  - Audit all 41 shadowed files in `src/omp-lifeos-overlay/`:
    - Retire files whose fixes have landed upstream or are now obsolete.
    - Refactor remaining divergences for modularity (isolating host-specific extensions/helpers from stock files wherever feasible so future upgrades touch minimal surface area).
    - Audit all MyPAI ↔ LifeOS wirings (`src/omp-extensions/OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `bin/claude-shim`, `omp/agent/lifeos-config.yml`, Dagu DAGs) against upstream changes.
    - Produce a concise adoption report of new upstream LifeOS capabilities worth adopting or adapting.
  - Regenerate `src/omp-lifeos-overlay/canonical-manifest.sha256.json`, update `MANIFEST.md` and `tests/`, and pass `lifeos-overlay.ts --privacy-scan` + `make bridge-test`.
- **Live Host Cutover (Closing Gate, via local `lifeos` peer + Principal Approval):**
  - Submit an explicit `HIGH-RISK` Principal Approval summarizing the upstream version delta, retired/modularized overlay files, and exact runbook steps.
  - Upon approval, coordinate via `peers-mcp` with a local `lifeos` peer to execute [LifeOS Upgrade Runbook](../lifeos-upgrade-runbook.md) (dereferenced `tar -hzcf` backup of `~/.claude` first → `install.sh` → `InstallAll.ts` → `LinkUser`/`ScaffoldUser`/`Migrate` against `~/agent-private/lifeos` → `mypai` upgrade → `lifeos-overlay.ts --apply`), then verify `make overlay-test` and `make bridge-smoke`.

### Track 5 — Lighter CPU `local-stt` (`sherpa-onnx`) & CPU `local-embedding`

Leverages already-installed host packages (`sherpa-onnx`, `python-sherpa-onnx`, `python-onnxruntime-cpu`, `handy` reference):

- **CPU `sherpa-onnx` STT (`:20090`):**
  - Implement `bin/sherpa-stt-ctl` → `src/mypai/inference/sherpa_stt_server.py` (mirroring `bin/kokoro-ctl` on `:20095`): thin OpenAI-compatible HTTP server exposing `POST /v1/audio/transcriptions` and `GET /health` using `sherpa-onnx` on CPU (`hardware: false` in `local-inference.yml`).
  - Benchmark DE and EN audio samples head-to-head against current iGPU `whisper-server` (`ggml-large-v3-turbo-q5_0.bin`), targeting `parakeet-tdt-0.6b-v3` INT8 (or best DE/EN `sherpa-onnx` candidate matching `handy`).
  - **Cutover gate:** Cut over `local-stt` in `local-inference.yml` only if DE/EN transcription quality and latency match or beat `whisper-server` while reclaiming iGPU VRAM. Update `docs/inference/speech-to-text.md` and `local-download active-models` accordingly.
- **CPU `local-embedding` (`:20082`):**
  - Benchmark running the existing `Qwen3-Embedding-0.6B-Q8_0.gguf` on CPU (`--n-gpu-layers 0`, `--device none`, `hardware: false` in `local-inference.yml`) — **zero vector re-indexing and zero quality change**.
  - **Cutover gate:** Cut over `local-embedding` to CPU if batch/single-query latency fits interactive and Mnemopi/Dagu budgets, reclaiming ~1+ GiB iGPU VRAM and tightening confinement.

### Track 6 — GSConnect Integration (`mypai-desktop-bridge` D-Bus + Declarative Setup)

Host runs `gnome-shell-extension-gsconnect` inside GNOME Shell (no standalone `kdeconnectd`):

- **Bridge Module (`src/mypai/desktop/gsconnect.py`):**
  - Query `org.gnome.Shell.Extensions.GSConnect` over host session D-Bus (fail-safe/graceful when GSConnect is unavailable or no devices are paired) to collect read-only mobile device metadata: `id`, `name`, `type`, `connected`, `reachable`, `paired`, `battery_level`, `battery_charging`.
  - Wire into `mypai-desktop-bridge` and expose read-only via Principal Gateway: `host.mobile_devices` on `/v1/overview` and dedicated `GET /v1/devices` (ready for Phase 12 Attention Contract presence signals).
- **Declarative Config & Migration Check:**
  - Document GSConnect package/extension enablement and verification in `docs/host-topology.md` / `docs/services.md` (with a quick check script/hook verifying `gsconnect@andyholmes.github.io` is enabled and reachable, zero re-pairing required).
  - Full offline unit tests mocking D-Bus responses (`connected`, `disconnected`, `service_absent`).

---

## 4. Verification & Closing Gate (Cumulative `Phases 0 → 11`)

Before Phase 11 is signed off and archived to [History](../history.md):

1. **Offline CI:** `make all && make docs` passes with zero lint/type/test/MkDocs errors.
2. **Live Rollout:** Apply repo updates via Principal Gateway `POST /v1/system/upgrade` (`target="mypai"` and `target="local-inference"`), recalibrate `config/inference/strata-hipblaslt.txt` against ROCm `100500`, and run Principal-approved LifeOS live cutover via local `lifeos` peer.
3. **Phase 11 Live Checks:**
   - `/v1/proc?slice=local-inference` returns `ok: true` with per-unit CPU/RSS.
   - `/v1/inference-host` returns card GTT (`dgpu` + `igpu`) and `drm_processes` breakdown; iGPU VRAM significantly below pre-Phase-11 `6.2 GiB` baseline (assuming Track 5 cutover gates pass).
   - `local-chat-strata` boots with zero `hipBLASLt version mismatch` warning (`runtime=100500`).
   - `/v1/devices` and `/v1/overview` report paired GSConnect phone status cleanly.
   - `local-download active-models --dry-run` lists exact active production models.
   - `make overlay-test` and `make bridge-smoke` PASS against upgraded LifeOS tree.
   - `signal-ctl test`, Dagu `2.31.1` smoke run (`DAG_FAILED_STEPS` / `fail_on`), and `peers-mcp` `list_peers` PASS.
4. **Cumulative Regression Gate:** Re-verify Phases `0 → 10` checks per [Live E2E Testing](../e2e-testing.md), update [History](../history.md) and [Backlog & TODO](../todo.md), and commit cleanly.
