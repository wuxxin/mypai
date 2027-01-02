# Core Technologies — Pins, Unlocks & Upgrade Index

Single-source-of-truth index of MyPAI's pinned core technologies, ABI/major-version holds, and newly unlocked capabilities (delivered through Milestone 23 vs. Milestone 24 horizon). Detailed upstream commit logs, build scripts, and patch histories live in their canonical subfiles — **do not duplicate them here**.

> **Process & Commands:** Follow [Milestone Playbook §2.1](milestone-playbook.md#21-core-technology-tracking-upgrade-capability-integration) for tracking/adoption cadence and [Sandbox & Topology §7](sandbox-and-topology.md#7-core-technology-update-feature-integration-flow) for exact status-tracker and `makepkg` commands.

---

## 1. Current Pins & Holds (Milestone 23 Verified Baseline)

| Technology | Pinned Target | Hold / ABI Constraint | Canonical Source & Status Subfile |
| :--- | :--- | :--- | :--- |
| **`oh-my-pi` (`omp`)** | `v19.9.1` (`a1f4b25`, `19.9.1.r0.ga1f4b25-1`) | 6 snapshot-chain AUR patches (`git write-tree` verified; pure-Rust `etude`, `media.enabled`); explicit `steeringTarget: steer` & `compaction.summaryMaxTokens: 4096` | `submodules/aur-packages/oh-my-pi-git/PKGBUILD` · `research/oh-my-pi-status-summary.md` |
| **Dagu** | `v2.32.1` | **HOLD before `v3.0`** — upstream `main` carries the breaking `/v3` namespace rewrite and drops plaintext `h2c`; stay on `v2.32.x` (**27 canonical DAGs**, zero raw HTTP calls) | `submodules/aur-packages/dagu/PKGBUILD` · `research/dagu-status-summary.md` |
| **Strata (`strata-engine-git-hip`)** | `v0.2.48` (`0ad1f3d`, `0.2.48.r0.g0ad1f3d-1`) + `python-llguidance` `1.11.0-1` | 2 snapshot-chain patches (`strata-version-commit.patch`, `strata-clear-cache.patch` for S3 `SIGUSR1` reclaim); `AMDGPU_TARGETS="gfx1030;gfx1100"`; `python-llguidance 1.11.0` verified live | `submodules/aur-packages/strata-engine-git-hip/PKGBUILD` · `research/strata-status-summary.md` |
| **`libsignal-client` + `signal-cli`** | `0.109.2` + `master` (`41123fcce`, `0.14.11.r25`) | **Strict JNI ABI order & hold before `0.110.0`:** `signal-cli master` POM pins `libsignal-client 0.109.2`; install `libsignal-client` before `signal-cli` | `submodules/aur-packages/research/signal-status-summary.md` · `scripts/update-signal-status.py` |
| **WebUI (`src/webui/`)** | Svelte `5.63.0` · Tailwind `4.3.5` · Vite `8.4.6` (Rolldown) · `vite-plugin-svelte 7.4.0` | Reconsolidated under `src/webui/`; 4-tier OKLCH design system (`skills/ui-design-system/SKILL.md`); guarded by 4-layer `make e2e` (`bun` + `happy-dom`, Playwright+`axe-core`, GTK4+`weston`, GNOME 51) | `src/webui/package.json` · [M23 Design Spec](archive/milestone23-design-spec.md) |
| **LifeOS / Pulse** | `v10.0.311.1` (`0a2eed36`) | Zero overlay drift; includes `TranscriptSource.ts` (incl. `MemoryReviewer.ts`), direct `local-router` `Inference.ts` (`X-MyPAI-Parent-Call-Id`), `LocalTranscribe.ts` (`"stt"`), thin `BioFeedback.ts` (`POST /v1/biofeedback/log`), zero-polling `observability.ts`/`voice.ts`/`pulse.ts`, and `skills/BioFeedback/SKILL.md` | `src/omp-lifeos-overlay/MANIFEST.md` · [Runtime & LifeOS §7](runtime-and-lifeos.md#7-lifeos-fresh-install-upgrade-runbook) |
| **iGPU / Auxiliary Inference** | Arch official `ggml 1.3.0-1` + `llama-cpp 1.2.0-1` (`ggml-vulkan`) · `local-stt` (`sherpa-onnx`) · `local-tts` (`kokoro-onnx`) · `xberg` | `local-fim` paused (`enabled: false`) in M23 to free iGPU headroom for audio benchmarks (`benchmarks/bench_audio_igpu.py`); watch upstream `ggml v1.4.0` + `llama-cpp v1.3.0` | [Local Inference Stack](inference.md) · `submodules/aur-packages/research/llama-status-summary.md` |
| **Desktop / PIM / Storage** | GNOME Shell 51 (`webkitgtk-6.0`, `gtk4`, `libadwaita`, `pipewire`, `playerctl`, `yt-dlp` optional, `gsconnect`, unified `mypai@mypai`) · PostgreSQL 18 (`pgvector`, `pgroonga`) · `syncthing` | Pure-Python IMAP/CalDAV/CardDAV sole PIM vault in `mypai-gateway` (zero `PIM_*` secrets in Dagu/agents); DB schema `001`–`019` (`src/mypai/gateway/migrations/`); SQLite retention `30d`/`90d` | [Sandbox & Topology](sandbox-and-topology.md) · [Operations](operations.md) |

---

## 2. Capabilities Adopted (Milestones 21–23)

- **Milestone 23 (`M23`):** Reconsolidated `src/`/`config/`/`benchmarks/`/`tests/` layout; single **`bin/mypai`** CLI (26 total binaries, zero raw HTTP in DAGs) & engine-agnostic `local-stt`/`local-tts`; cryptographic **8-token local-vs-cloud split** (`admin-cloud`, `peer-cloud`, `ROUTE_POLICIES`); **sole Gateway PIM vault** (pure-Python IMAP/CalDAV/CardDAV, 11 local-only `pim_*` MCP tools out of **47 total**); **4-layer `make e2e`** + OKLCH UI overhaul (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`, 4-tab Card Detail, `Host | Presence & Config`, `GET/PATCH /ui/preferences`); **`mypai-gateway` Roster entity** + RAM-only `LiveCallRegistry` + `GatewayLlmRunner` + Dagu live parity; GNOME 51 **`Bauchbinde`** + **MPRIS+** + desktop dedup; settle/batch **personal signal ingestion** (`src/mypai/ingest/`, `storage.yml`, `LOCAL_ADDITIONS.local.md`, **27 DAGs**); **6-channel `AudioIntentRouter`** + shared `audio_capture.py`; `local-fim` paused + `bench_audio_igpu.py`; `hotrun-omp-real-home` privileged profile.
- **Milestones 21–22:** `oh-my-pi v19.9.1`, `Strata v0.2.48` + `python-llguidance 1.11.0-1`, `ggml 1.3.0-1`/`llama-cpp 1.2.0-1`, Dagu `v2.32.1`, `signal-cli master` + `libsignal-client 0.109.2`, Vite `8.4.6` Rolldown, LifeOS `v10.0.311.1`, zero-polling event-driven runtime, Auto-Decision Work Board (`Verify Still Applicable`), isolated `mypai-agy-ops`, and Zero-Wait Signal + `0`-LLM BioFeedback (`body.jsonl`).

---

## 3. Next Horizon (Milestone 24 & Blocked Upstream Watches)

Tracked upstream capabilities and roadmap adoption tracks are consolidated in [Backlog & TODO](todo.md):

- **Milestone 24 Unlocks:** Multi-zone realtime voice (Ch. 3 `ChatAudioDock` applying M23 `bench_audio_igpu.py` results), 100% local passive listening & coaching (Ch. 6 `Listen & Coach`, Indigo LED + `Bauchbinde` cues), strictly read-only Principal-Mobile `signal-cli` companion (`#2206`), unified LibreWolf + Chrome browser extension / headed CDP interaction, incoming-email Sieve → Augment → Judge/Approval → SMTP send pipeline, native `agy-swarm`/`omp-swarm`, and deferred M24 `M0` cleanups (`B1`, `B3`–`B6`).
- **`ggml v1.4.0` + `llama-cpp v1.3.0` (Awaiting Arch `extra`):** Adopt once packaged in Arch `extra` for `--kv-unified` shared-prefix slots & `VK_ERROR_DEVICE_LOST` recovery (and optionally revisit `local-fim`).
- **Dagu `v3.0` (Held):** Upstream `main` replaces `projects` with `namespaces` and Go module `/v3`. Re-evaluate only after `v3.0.x` stabilizes and all 27 DAGs + Gateway proxy are audited.
- **`libsignal-client >= 0.110.0` PQ Device Provisioning (Held):** Blocked until `AsamK/signal-cli` bumps past `2.15.3_unofficial_159`.
