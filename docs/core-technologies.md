# Core Technologies — Pins, Unlocks & Upgrade Index

Single-source-of-truth index of MyPAI's pinned core technologies, ABI/major-version holds, and newly unlocked capabilities (delivered in Milestone 21 vs. next horizon). Detailed upstream commit logs, build scripts, and patch histories live in their canonical subfiles — **do not duplicate them here**.

> **Process & Commands:** Follow [Milestone Playbook §2.1](milestone-playbook.md#21-core-technology-tracking-upgrade-capability-integration) for tracking/adoption cadence and [Sandbox & Topology §7](sandbox-and-topology.md#7-core-technology-update-feature-integration-flow) for exact status-tracker and `makepkg` commands.

---

## 1. Current Pins & Holds (Milestone 21 Verified Baseline, 2026-12-28)

| Technology | Pinned Target | Hold / ABI Constraint | Canonical Source & Status Subfile |
| :--- | :--- | :--- | :--- |
| **`oh-my-pi` (`omp`)** | `v19.8.15` (`104132a`) | 6 snapshot-chain AUR patches (`git write-tree` verified); explicit `steeringTarget: steer` & `compaction.summaryMaxTokens: 4096` in `omp/agent/{config,lifeos-config,principal-chat}.yml` | `submodules/aur-packages/oh-my-pi-git/PKGBUILD` · `research/oh-my-pi-status-summary.md` |
| **Dagu** | `v2.32.1` | **HOLD before `v3.0`** — upstream `main` carries the breaking `v3.0` namespace rewrite; stay on `v2.32.x` until a planned v3 migration wave | `submodules/aur-packages/dagu/PKGBUILD` · `research/dagu-status-summary.md` |
| **Strata (`strata-engine-git-hip`)** | `v0.2.44` (`464a7bd`) | 2 snapshot-chain patches (`strata-version-commit.patch`, `strata-clear-cache.patch` for S3 `SIGUSR1` reclaim); `AMDGPU_TARGETS="gfx1030;gfx1100"` | `submodules/aur-packages/strata-engine-git-hip/PKGBUILD` · `research/strata-status-summary.md` |
| **`libsignal-client` + `signal-cli`** | `0.109.2` + `master` (`41123fcce`, `0.14.11.r25`) | **Strict JNI ABI order & hold before `0.110.0`:** `signal-cli master` (`signal-service 2.15.3_unofficial_159`) POM pins `libsignal-client 0.109.2` (`0.110.0` moves `ProvisioningPublicKey` into `provisioning.v1`/`v2`, breaking Java compile until `signal-service 160`); always install `libsignal-client` before `signal-cli` | `submodules/aur-packages/research/signal-status-summary.md` · `scripts/update-signal-status.py` |
| **WebUI (`web/`)** | Svelte `5.63.0` · Tailwind `4.3.5` · Vite `8.4.6` (Rolldown) · `vite-plugin-svelte 7.4.0` | Stay on Svelte 5 + Tailwind v4 + native inline SVG (no charting libs); `web/package.json` floors aligned with `web/bun.lock` | `web/package.json` · [Archived Milestone 21 WebUI Spec](archive/milestone21-webui-spec.md) |
| **LifeOS / Pulse** | `v10.0.311.1` (`0a2eed36`) | Zero overlay drift (`overlay_drift=0`, `untracked_add=0`, `stale_overlay=0`); canonical overlay includes `TranscriptSource.ts`, direct `local-router` `Inference.ts`, `AgentJob.ts`, `SecretCanary.ts`, and `skills/BioFeedback/SKILL.md` | `src/omp-lifeos-overlay/MANIFEST.md` · [Runtime & LifeOS §7](runtime-and-lifeos.md#7-lifeos-fresh-install-upgrade-runbook) |
| **iGPU / Auxiliary Inference** | Arch official `llama-cpp` / `ggml-vulkan` · `sherpa-onnx` · `kokoro-onnx` · `xberg` | Managed via Arch `pacman -Syu` + `local-inference.yml` confinement (`Vulkan0` iGPU, CPU voice) | [Local Inference Stack](inference.md) · `submodules/aur-packages/research/llama-status-summary.md` |
| **Desktop / PIM / Storage** | GNOME Shell 51 (`webkitgtk-6.0`, `gtk4`, `libadwaita`, `gsconnect`, `mypai-dropdown@mypai`) · PostgreSQL 18 (`pgvector`, `pgroonga`) · `himalaya` · `pimsync` · `khal` · `khard` · `syncthing` | System packages; DB schema versioned in `src/mypai/gateway/migrations/` (`001`–`017`) and SQLite migrations in `src/mypai/inference/router.py` | [Sandbox & Topology](sandbox-and-topology.md) · [Operations](operations.md) |

---

## 2. Capabilities Adopted in Milestone 21

- **`oh-my-pi v19.8.15`:** Explicit `steeringTarget: steer` protecting single-slot Strata from concurrent `/btw` calls, `compaction.summaryMaxTokens: 4096`, `compat.alwaysSendMaxTokens: true`, and `ctx.getApprovalMode()` extension parity in `OmpHooksBridge.ts` & `PrincipalIoExtension.ts`.
- **Dagu `v2.32.1`:** Gateway-fronted `/v1/workflows/*` & cookie-only `/dagu/*` backhatch across **25 DAGs** (adding `board-dedup-triage.yaml` and bounded local `hillclimb-local.yaml`), plus `VERIFY_STOP_REASONS` discipline in `verify-{local,cloud}.yaml`.
- **Strata `v0.2.44`:** RDNA3 TTM host KV cap deduction, Linux HIP VMM remap fix, non-fatal elastic KV OOM, persistent SSD conversation spill, solo `STOP` restore, and regenerated `CLEAR_CACHE` S3 `SIGUSR1` patch.
- **`signal-cli master` + `libsignal-client 0.109.2`:** Live `✓✓` read-receipt `read_at` tracking + unread-timeout auto-cancel, all-message actionable reactions (`👍`/`👎`/`🔍`/`⏸️`/`⏭️`/`❓`/`📌`/`👀`/`1️⃣`–`4️⃣`/`↩️`/`✅`), deterministic `1,2,4 <note>` & `adjust:` swipe-replies, Priority-0 `xxx` queue-purge stop, single editable `⏳ Working…`, and clean `jsonRpc` shutdown.
- **Vite `8.4.6` (Rolldown):** Sub-2 s Rust-bundled Svelte 5 SPA builds powering the zero-top-chrome Whole-WebUI 50/50 consolidation.
- **LifeOS `v10.0.311.1`:** `OpenLoops` + `WorkRedact` adopted into `mypai-gateway`, bounded local `hillclimb-local`, `TranscriptSource.ts` (`omp > claude > agy`), direct `local-router` `Inference.ts`, and `LIFEOS_FOLLOWUP_MODEL=off`.

---

## 3. Next Horizon (Milestone 22+ & Blocked Upstream Watches)

Tracked upstream capabilities intentionally deferred or held until upstream stabilizes or Milestone 22 begins (see [Archived Target Architecture](archive/milestone21-target-architecture.md) and [Backlog & TODO](todo.md)):

- **Dagu `v3.0` (Held):** Upstream `main` replaces `project`/workspace layouts with `namespaces` and Go module `/v3`. Re-evaluate only after `v3.0.x` stabilizes and all 25 DAGs + Gateway proxy are audited against the v3 API.
- **`libsignal-client >= 0.110.0` PQ Device Provisioning (Held):** Blocked until `AsamK/signal-cli` & `Turasa/libsignal-service-java` bump past `2.15.3_unofficial_159` to migrate `ProvisioningPublicKey` to `org.signal.libsignal.provisioning.{v1,v2}`.
- **Milestone 22 Stack Unlocks:** Composable realtime voice pipeline (`STT -> [tiny] -> lifeos.talk / agy.talk -> [tiny] -> TTS`), 100% local passive coaching mode (Indigo LED), strictly read-only Principal-Mobile `signal-cli` companion, isolated non-private sandbox host for `session:agy-ops`, native `agy-swarm` / `omp-swarm` (`omp v19.8.15` Agent Hub), and isolated `signal-call-tunnel` WebRTC R&D spike.
