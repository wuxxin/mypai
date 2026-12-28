# Core Technologies — Pins, Unlocks & Upgrade Index

Single-source-of-truth index of MyPAI's pinned core technologies, ABI/major-version holds, and newly unlocked capabilities (adopted vs. next). Detailed upstream commit logs, build scripts, and patch histories live in their canonical subfiles — **do not duplicate them here**.

> **Process & Commands:** Follow [Phase Playbook §2.1](phase-playbook.md#21-core-technology-tracking-upgrade-capability-integration) for tracking/adoption cadence and [Sandbox & Topology §7](sandbox-and-topology.md#7-core-technology-update-feature-integration-flow) for exact status-tracker and `makepkg` commands.

---

## 1. Current Pins & Holds (Phase 21 `Wave 0 / M0`, 2026-12-28)

| Technology | Pinned Target | Hold / ABI Constraint | Canonical Source & Status Subfile |
| :--- | :--- | :--- | :--- |
| **`oh-my-pi` (`omp`)** | `v19.8.15` (`104132a`) | 6 snapshot-chain AUR patches (`git write-tree` verified); explicit `steeringTarget: steer` in `omp/agent/config.yml` | `submodules/aur-packages/oh-my-pi-git/PKGBUILD` · `research/oh-my-pi-status-summary.md` |
| **Dagu** | `v2.32.1` | **HOLD before `v3.0`** — upstream `main` carries the breaking `v3.0` namespace rewrite; stay on `v2.32.x` until a planned v3 migration wave | `submodules/aur-packages/dagu/PKGBUILD` · `research/dagu-status-summary.md` |
| **Strata (`strata-engine-git-hip`)** | `v0.2.44` (`464a7bd`) | 2 snapshot-chain patches (`strata-version-commit.patch`, `strata-clear-cache.patch` for S3 `SIGUSR1` reclaim); `AMDGPU_TARGETS="gfx1030;gfx1100"` | `submodules/aur-packages/strata-engine-git-hip/PKGBUILD` · `research/strata-status-summary.md` |
| **`libsignal-client` + `signal-cli`** | `0.109.2` + `master` (`41123fcce`, `0.14.11.r25`) | **Strict JNI ABI order & hold before `0.110.0`:** `signal-cli master` (`signal-service 2.15.3_unofficial_159`) POM pins `libsignal-client 0.109.2` (`0.110.0` moves `ProvisioningPublicKey` into `provisioning.v1`/`v2`, breaking Java compile until `signal-service 160`); always install `libsignal-client` before `signal-cli` | `submodules/aur-packages/research/signal-status-summary.md` · `scripts/update-signal-status.py` |
| **WebUI (`web/`)** | Svelte `5.63.0` · Tailwind `4.3.5` · Vite `8.4.6` (Rolldown) · `vite-plugin-svelte 7.4.0` | Stay on Svelte 5 + Tailwind v4 + native inline SVG (no charting libs); `web/package.json` floors aligned with `web/bun.lock` | `web/package.json` · [Phase 21 WebUI Spec §8](phase21-webui-spec.md#8-frontend-stack-evaluation-why-svelte-5-remains-optimal) |
| **LifeOS / Pulse** | `v10.0.311.1` (`0a2eed36`) | Zero overlay drift (`overlay_drift=0`, `untracked_add=0`, `stale_overlay=0`); canonical overlay skills live under `src/omp-lifeos-overlay/skills/` | `src/omp-lifeos-overlay/MANIFEST.md` · [Runtime & LifeOS §7](runtime-and-lifeos.md#7-lifeos-fresh-install-upgrade-runbook) |
| **iGPU / Auxiliary Inference** | Arch official `llama-cpp` / `ggml-vulkan` · `sherpa-onnx` · `kokoro-onnx` · `xberg` | Managed via Arch `pacman -Syu` + `local-inference.yml` confinement (`Vulkan0` iGPU, CPU voice) | [Local Inference Stack](inference.md) · `submodules/aur-packages/research/llama-status-summary.md` |
| **Desktop / PIM / Storage** | GNOME Shell 51 (`webkitgtk-6.0`, `gtk4`, `libadwaita`, `gsconnect`) · PostgreSQL 18 (`pgvector`, `pgroonga`) · `himalaya` · `pimsync` · `khal` · `khard` · `syncthing` | System packages; DB schema versioned in `src/mypai/gateway/migrations/` and SQLite migrations in `src/mypai/inference/router.py` | [Sandbox & Topology](sandbox-and-topology.md) · [Operations](operations.md) |

---

## 2. Current Unlocked Capabilities (Phase 21 Integration Queue)

Capabilities unlocked by the `Wave 0` pins and queued for selective, tested integration across Phase 21 `Waves 1–3` (full design details live in [Target Architecture](target-architecture.md) and [Backlog & TODO](todo.md)):

- **`oh-my-pi v19.8.15`:** Cache-preserving `/reload keep` & live MCP tool updates; `sideTurnCache` & `handoff-session: live`; subagent `wait` deadlock detection + 10m idle timeout; `ctx.getApprovalMode()` for extension parity; Agent Hub scaling (Foundation for `omp-swarm`).
- **Dagu `v2.32.1`:** MCP step hold/release & status override; per-caller MCP session isolation; live child-run decisions while parent runs; `human.task` artifact previews; named sandboxes; `dagu_sync`.
- **Strata `v0.2.44`:** RDNA3 TTM host KV cap deduction; Linux HIP VMM remap/fault fix; non-fatal elastic KV OOM; persistent SSD conversation spill across restarts; solo `STOP` session restore; serve watchdog beats during slow spill I/O.
- **`signal-cli master` + `libsignal-client 0.109.2`:** Duration-less `sendPinMessage`, shared libsignal network across linked accounts (unblocks Phase 22 dual-account companion), clean `jsonRpc` stdin shutdown, plus `sendReceipt` (`✓✓` unread timers), `sendReaction`, `edit`, `remoteDelete`, and WebRTC call RPCs.
- **Vite `8.4.6` (Rolldown):** Sub-2s Rust-bundled Svelte 5 SPA builds matching `oh-my-pi`'s Rolldown toolchain.
- **LifeOS `v10.0.311.1`:** `StartupContext.ts` budget checks, `[prompt_processing] followup_model = "off"`, `OpenLoops.ts` + `WorkRedact.ts` helpers, and `Tools/HillClimb.ts` + `ASSAY/` bounded local optimization.

---

## 3. Next Horizon (Phase 22+ & Blocked Upstream Watches)

Tracked upstream milestones that remain **intentionally deferred or held** until upstream stabilizes or Phase 22 begins (see [Target Architecture §10](target-architecture.md#10-unlocked-possibilities-triage-sequencing-legacy-deletions) and [Backlog & TODO](todo.md)):

- **Dagu `v3.0` (Held):** Upstream `main` replaces `project`/workspace layouts with `namespaces` and Go module `/v3`. Re-evaluate only after `v3.0.x` stabilizes and all 23 DAGs + Gateway proxy are audited against the v3 API.
- **`libsignal-client >= 0.110.0` PQ Device Provisioning (Held):** Blocked until `AsamK/signal-cli` & `Turasa/libsignal-service-java` bump past `2.15.3_unofficial_159` to migrate `ProvisioningPublicKey` to `org.signal.libsignal.provisioning.{v1,v2}`.
- **Phase 22 Stack Unlocks:** Composable realtime voice pipeline (`STT -> [tiny] -> lifeos.talk / agy.talk -> [tiny] -> TTS`), 100% local passive coaching mode, strictly read-only Principal-Mobile `signal-cli` companion, native `agy-swarm` / `omp-swarm`, and isolated `signal-call-tunnel` WebRTC R&D spike.
