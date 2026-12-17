# Phase 10 Design Specification — Self-Contained `mypai`, Latest Strata, 4-Manifest Tightening, `peers` Split, Model Lineup & Streamlined Voice

Locked via `/grill-me` against [todo.md](todo.md), [AGENTS.md](../AGENTS.md), [phase9-design-spec.md](phase9-design-spec.md), [strata-status-summary.md](../submodules/aur-packages/research/strata-status-summary.md), and the live Phase 9 codebase (`dc2f8bc`).

---

## 1. Locked Architectural Decisions & Canonical Layout

### Self-Contained `mypai` Layout (Retiring `submodules/agents-shared`)

All required `sandbox-ctl` and local-inference components move into canonical `mypai` locations so `mypai` has **zero runtime or CI dependency** on `submodules/agents-shared`:

| Component | Canonical `mypai` Path | Notes |
| :--- | :--- | :--- |
| **`sandbox-ctl` Engine** | [`bin/sandbox-ctl`](../bin/sandbox-ctl) | Remains a **standalone single-file Python 3 + PyYAML script** (zero internal `mypai` imports) so `sandbox-ctl scriptcopy` installs it to `~/.local/bin/sandbox-ctl` and host `system_ops.py` executes it cleanly under `python3 -I`. |
| **Inference Python Package** | `src/mypai/inference/` | `router.py`, `router_ui.html`, `strata_launcher.py`, `kokoro_ctl.py` *(until M3 winner retirement if PocketTTS wins)*, `download_helper.py`. |
| **Inference Thin Launchers** | `bin/` | `bin/local-router`, `bin/strata-launcher`, `bin/kokoro-ctl`, `bin/local-download`, `bin/strata-sleep-hook` (all `set -euo pipefail`, 4-space indent, `shellcheck`/`shfmt` clean). |
| **Declarative Inference Configs** | `config/inference/` | `router.yml`, `strata.json`, `strata-hipblaslt.txt` — synced to `~/.config/mypai/inference/` (single source of truth; zero `.env` or bash-heredoc config generation). |
| **Confined Inference Manifest** | `local-inference.yml` | Repo root, sibling to `mypai.yml`, `signal.yml`, `syncthing.yml`. |
| **Benchmark Runners** | `tools/benchmarks/` | Migrated Strata/local benchmark scripts (`run-local-benchmark.py`, `benchmark-helper.py`, `strata-*`) plus Phase 10 `M3` LLM & DE/EN Voice A/B harnesses. |
| **Tests** | `tests/unit/` | `test_sandbox_ctl.py`, `test_local_router.py`, `test_sandbox_confinement.py` — wired directly into `make all`. |
| **Docs** | `docs/` | `docs/sandbox-ctl.md` + `docs/inference/` — built and verified by `make docs`. |

### Scope Adjustments Locked During `/grill-me`

- **Clean-break submodule retirement (`M1`):** Run `git rm submodules/agents-shared` and remove its `.gitmodules` entry right after `M1` absorption & cutover (zero dual-SoT retention). Drop external `*-ctl` wrappers (`hermes`/`ironclaw`/`librefang`/`nanobot`/`nanoclaw`/`picoclaw`/`zeroclaw`), legacy `assistants/local-*.sh` installers, Hindsight `local-memory.sh` + dead `HINDSIGHT_API_URL`, and unused `deep-research-profiles` mounts.
- **iGPU FIM (`:20083`) deferred to Phase 11+:** Move fast iGPU FIM (`Qwen2.5-Coder` `:20083`) into the `Deferred Backlog` in [todo.md](todo.md).
- **`peers.py` modularization pulled into Phase 10 Wave 2:** Split the 2,234-line `src/mypai/mcp/peers.py` monolith into `src/mypai/mcp/peers/` and deduplicate all 4 `daemon.sock` clients into a shared `src/mypai/omp_mesh.py` module as a completely disjoint parallel slice.

---

## 2. `M0` — Latest Strata Upgrade First (`submodules/aur-packages`, Coordinator-Only)

Host baseline: `strata-engine-git-hip 0.2.23.r0.g4560d03-1` (`4560d0379`). Live upstream `Niko1221/Strata` `main` is cleanly tagged at **`v0.2.33`** (`4f07a6b18` — two releases past `v0.2.31.r99.ga88dd18`).

- **Discovery & status refresh:** Run `python scripts/update-strata-status.py --days 7 --write` in `submodules/aur-packages/` to update the bare mirror (`strata-engine-git-hip/Strata/`) to live upstream `main` (`v0.2.33` or newer HEAD) and regenerate `research/strata-status.md`.
- **Snapshot-chain patch regeneration (zero hand-fixed offsets):** Create a clean scratch worktree at `main` (`git -C Strata worktree add ../../scratch/strata-head-wt main`), apply `strata-version-commit.patch` and `strata-clear-cache.patch` in `PKGBUILD` `prepare()` order, capture each snapshot SHA, regenerate both patch files with `git diff <prev> <new>`, and verify `git write-tree` matches the chain tip identically.
- **Locked CMake build matrix (`strata-engine-git-hip/PKGBUILD`, `gfx1030;gfx1100`):**
  - Keep default `flash_next` geometry for `strata` so existing GGUF models continue working identically.
  - Enable **`-DSTRATA_HIP_WAVE32_KERNELS=ON`** (opt-in RDNA2 `gfx1030` wave32 IQ2/IQ3 expert decode kernels).
  - Add standalone **`strata-q4-lite`** (`engine/src/q4lite`, `-DQ4LITE_HIP=ON -DQ4LITE_HIP_ARCH="${_STRATA_HIP_ARCHS}"`) for `.strata` v1.1 / Looped-Core Qwen4-35B-A3B.
  - Add standalone **`strata-ling32`** (`-DSTRATA_BUILD_LING32=ON -DLING32_HIP=ON -DLING32_HIP_ARCH="${_STRATA_HIP_ARCHS}"`) for Ling-3.2-Air.
  - Strip rpaths via `patchelf --remove-rpath` and install all shipped binaries into `/usr/lib/strata/engine/` (and link via `/usr/bin/strata` wrapper).
- **Hygiene, verification & host install:**
  - Run `updpkgsums`, `makepkg --printsrcinfo > .SRCINFO`, and clean `makepkg -C --nocheck`.
  - Verify `strata --version` prints `0.2.33 (<sha>)` (or current `main` tag+sha), `ldd` across every shipped binary confirms **zero `libggml`/`libllama` linkage** and zero missing libs, `strings` confirms spill-then-clear `CLEAR_CACHE` (`CLEARED %zu`, `CLEAR_CACHE: flushed`), `BUILD.json` records `gfx1030;gfx1100`, and `namcap PKGBUILD` / `namcap *.pkg.tar.zst` pass baseline checks.
  - Audit `strata-launcher.py` env defaults against upstream breaking changes (notably `v0.2.29` dropping `STRATA_PREFILL_ROUTED_STREAM` default on RDNA3).
  - Install package on host, verify serving + S3 sleep VRAM reclaim cleanly, finalize the top dated entry in `research/strata-status-summary.md`, and commit in `submodules/aur-packages`.

---

## 3. `M1` — Self-Contained `mypai`, `sandbox-ctl` Resource Limits, Confined `local-inference.yml`, Zero-Polling SSE & Telemetry

### A. `sandbox-ctl` v2 Resource-Limit Directives (`bin/sandbox-ctl`)

Extend `SystemdKnobsConfig` and `render_service_unit()` in `bin/sandbox-ctl` with optional typed systemd resource-limit directives (validated strictly against systemd size/limit syntax, e.g. `infinity`, bytes, `K`/`M`/`G`/`T`, or integer counts):

- **`limit_memlock`** → `LimitMEMLOCK=`
- **`limit_as`** → `LimitAS=`
- **`limit_data`** → `LimitDATA=`
- **`limit_rss`** → `LimitRSS=`
- **`limit_stack`** → `LimitSTACK=`
- **`memory_max`** → `MemoryMax=`
- **`memory_high`** → `MemoryHigh=`
- **`memory_swap_max`** → `MemorySwapMax=`
- **`tasks_max`** → `TasksMax=`

Cover every directive (valid values, rejection of malformed/injected values, rendered unit output) in `tests/unit/test_sandbox_ctl.py` and document them in `docs/sandbox-ctl.md`.

### B. Declarative `local-inference.yml`, `config/inference/` & S3 Sleep Hook

- **Canonical configs (`config/inference/` → `~/.config/mypai/inference/`):**
  - `config/inference/router.yml`: Single declarative backend & role registry (`chat` `:20080`, `embedding` `:20082`, `rerank` `:20086`, `stt` `:20090`, `tts` `:20095`, `image` `:20100`, plus `M3` `tiny`/`fast` `:20081`), enabled flags, timeouts, and model aliases.
  - `config/inference/strata.json`: Checked-in Strata serve config (model paths under `/data/public/machine-learning/models/...`, pack, mmproj, mtp, esp, context/prefill/kv/spill flags) read directly by `bin/strata-launcher` (`src/mypai/inference/strata_launcher.py`).
  - `config/inference/strata-hipblaslt.txt`: Checked-in 48-row `gfx1100` hipBLASLt tuning table.
- **Confined `local-inference.yml` (`schema_version: 2`, `persistent_home: ~/.local/sandbox/local-inference`):**
  - `slices:`: `local-inference` (`Local Inference Resource Envelope`).
  - `targets:`: `local-inference` (`Local Inference Stack`).
  - `general.capabilities:`: Deny-by-default (`network: true`, **all others `false`** — including `xdg_runtime: false`, `audio: false`, `hardware: false`, `ipc_share: false`, `pid_share: false`, `dbus: false`).
  - **Per-service least-privilege capabilities & mounts:**
    - `local-router` (`:21080`, enabled): CPU-only (`hardware: false`, `ipc_share: false`), RO `~/.config/mypai/inference`, RW `$HOME/.local/state/local-router` (inside `persistent_home`).
    - `local-chat-strata` (`:20080`, enabled): `hardware: true`, `ipc_share: true`, RO `/opt/rocm` + `/data/public/machine-learning`, RW NVMe spill dir (`~/.local/state/strata/spill` inside `persistent_home` or dedicated spill mount), dedicated bind-mount `$XDG_RUNTIME_DIR/local-inference` (marker dir ONLY — **never** full `$XDG_RUNTIME_DIR`), `systemd:` resource limits (`limit_memlock: infinity`, `limit_as: infinity`, `limit_data: infinity`, `limit_rss: infinity`, `limit_stack: infinity`, `memory_max: infinity`, `memory_high: infinity`, `memory_swap_max: infinity`, `tasks_max: infinity`).
    - `local-embedding` (`:20082`, enabled): `hardware: true` (iGPU `vulkan0`), RO `/data/public/machine-learning`.
    - `local-stt` (`:20090`, enabled): `hardware: true` (iGPU `vulkan0`), RO `/data/public/machine-learning`.
    - `local-tts` (`:20095`, enabled): CPU-only (`hardware: false`, `ipc_share: false`, 0 MiB VRAM), RO `/data/public/machine-learning`.
    - `local-rerank` (`:20086`, `enabled: false`): `hardware: true`, RO `/data/public/machine-learning`.
    - `local-image` (`:20100`, `enabled: false`): `hardware: true`, RO `/data/public/machine-learning`.
  - **S3 Sleep Hook (`bin/strata-sleep-hook {status|install|uninstall}`):**
    - Installs `/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `/etc/systemd/system/systemd-{suspend,hibernate,hybrid-sleep,suspend-then-hibernate}.service.d/override.conf` (`SYSTEMD_SLEEP_FREEZE_USER_SESSIONS=false`).
    - Signals `strata-launcher` (`SIGUSR1` on `pre/*`, `SIGUSR2` no-op on `post/*`) and waits up to 30 s on the isolated marker `/run/user/${uid}/local-inference/strata-reclaimed`.
- **Principal Gateway System Ops (`src/mypai/desktop/system_ops.py`):**
  - Replace hardcoded `submodules/agents-shared/scripts/sandbox-ctl` paths with `bin/sandbox-ctl`.
  - Add `"local-inference"` to `UPGRADE_TARGET_PLAN` (and include it in `"all"`) and allowlist `local-inference.target` + all `local-*.service` units in `ALLOWED_RESTART_UNITS`.

### C. Non-Polling `:21080/ui` SSE + Passive Gateway Bridge + Pure-Sysfs GPU/S3 Telemetry

- **`:21080` SSE (`src/mypai/inference/router.py` & `router_ui.html`):**
  - Add localhost-only `GET /v1/events` SSE stream emitting metadata-only events (zero prompts/responses/secrets): `request_done` (coalesced at max 1 event / 500 ms during bursts), `health_change` (on backend up/down transition), and 25 s `: keepalive` comments.
  - Default `refreshInterval` in `router_ui.html` to **Off (Manual)** (keeping 10 s / 30 s opt-in). Subscribe to `/v1/events` and update KPI cards, tables, and Chart.js datasets **in-place** (`chart.update("none")`) — never destroying/rebuilding charts when idle.
- **Host Inspector (`src/mypai/desktop/inspector.py` & `bridge.py`):**
  - Parameterize `GET /v1/mypai` (supporting `target` / returning both `mypai` and `local_inference` unit trees) and `GET /v1/proc` (returning both `mypai.slice` and `local-inference.slice` cgroup process trees).
  - Add `collect_gpu_telemetry()` and `collect_s3_hook_status()` exposed via `GET /v1/inference-host`:
    - Pure Linux **`sysfs`** reads from `/sys/class/drm/card*/device/{vendor,device,mem_info_vram_used,mem_info_vram_total,gpu_busy_percent,hwmon/hwmon*/temp*_input,temp*_label}` (< 1 ms, zero subprocess forks, zero ROCm/KFD ioctl interference during Strata load or S3 sleep).
    - S3 sleep hook status: `/usr/lib/systemd/system-sleep/local-chat-strata.sh` presence/executable check, `SYSTEMD_SLEEP_FREEZE_USER_SESSIONS=false` drop-in check, and `/run/user/<uid>/local-inference/` marker status.
- **Passive Gateway SSE Bridge (`src/mypai/gateway/inference_bridge.py`):**
  - Single sleeping asyncio subscriber connected to `http://127.0.0.1:21080/v1/events` (exponential backoff reconnect, zero timers/polling when idle).
  - Forwards lightweight `"inference"` topic events onto `UiEventBus` (`events.py`).
  - **Active-tab-only refresh guard:** `:22085/ui` refreshes host/inference snapshots (`include_host=1`) **only** when the user is actively viewing `Processes` or `Inference` (or explicitly opens those tabs) — never hammering `inspector.py` from background tabs or unrelated events.

### D. `:22085/ui` `Processes` & `Inference` Tabs, Full 7-Tab SSE Push Audit & Phase 9 UX Fixes

- **`Processes` tab (`ui_assets/js/host.js`):** Grouped systemd unit & cgroup process tree views covering both `mypai.target`/`mypai.slice` and `local-inference.target`/`local-inference.slice` with filter pills (`All | MyPAI | Inference`).
- **`Inference` tab (`ui_assets/js/host.js`):** Live GPU cards (dGPU `gfx1100` + iGPU `gfx1030`/`raphael`: VRAM used/total bar, junction & edge temps, GPU busy %), S3 sleep hook badge, `:21080` backend health/slots/roles table, loaded models table, 24 h usage summary, and link to `:21080/ui`.
- **Full 7-tab zero-refresh SSE push & reconnect audit (`News`, `Work Items`, `Triage`, `Chat`, `Sessions`, `Processes`, `Inference`):**
  - Audit every state-mutating Gateway route (`informs`, `approvals`, `asks`, `board`, `chat`, `sessions`, `telemetry`, `presence`) to guarantee every mutation calls `UiEventBus.publish(...)`.
  - Harden `sse.js` + `app.js`: trigger an immediate state resync whenever `EventSource` reconnects after a drop/gateway restart or when the browser tab wakes via `document.visibilitychange` (`visible`).
- **3 Phase 9 live UX follow-ups:**
  1. **`Work Items` tab badge (`#badge-board` in `app.js` / `overview.py`):** Count active in-flight items (`planning`, `building`, `verifying`, `shipping`) alongside items awaiting decision (`planned` with `plan_approved=FALSE`, `review`) so active work never displays as `Work Items 0`.
  2. **GNOME Status Pad `Unpark / Review` deep link (`src/mypai/desktop/bridge.py:646` + `app.js`):** Route `status_pad:unpark` directly to `/ui#triage` and ensure `app.js` hash routing activates the `Triage` tab cleanly on `#triage` (fixing fallback to `News`).
  3. **Board-gate Information cards (`ui_assets/js/activity.js` + `app.js` + `board.js`):** Render a direct **`Review`** action button on Information items carrying `metadata.board_card_id` that switches to `Work Items` and opens that card's Evidence/Diff review drawer immediately.

---

## 4. `M2` — Full 4-Manifest Sandbox Tightening Audit, Legacy Cleanup & `peers.py` Modularization

### A. Deny-by-Default 4-Manifest Capability Matrix

Flip `general.capabilities` across **all 4 manifests** (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`) to **deny-by-default** (`network: true`, every other capability `false`), granting elevated capabilities strictly per-service/per-profile only where proven required:

| Manifest / Unit or Profile | `audio` | `hardware` | `ipc_share` | `pid_share` | `xdg_runtime` | `dbus`/`wayland`/`x11` | Real-`$HOME` Mounts |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **`mypai.yml` `general` (default)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** |
| `mypai-gateway` | `false` | `false` | `false` | `false` | `false` *(bridge via `expose_sockets`)* | `false` | **0** (`~/agent-shared`, `~/device`, `~/public`, `private: [lifeos]`) |
| `mypai-pulse` | **`true`** *(PipeWire voice)* | `false` | `false` | `false` | `false` | `false` | **0** (`private: [lifeos]`) |
| `mypai-dagu` / `mypai-dagu-local` / `mypai-dagu-cron` | `false` | `false` | `false` | `false` | `false` *(secrets proxy via `expose_sockets` on `mypai-dagu`)* | `false` | **0** |
| `headless-agy` | `false` | `false` | `false` | `false` | `false` *(secrets proxy via `expose_sockets`)* | `false` | **0** |
| `local-lifeos` | **`true`** | `false` | `false` | **`true`** *(live `omp` mesh)* | `false` | `false` | **0** |
| `antigravity-gui` | **`true`** | **`true`** | **`true`** | **`true`** | **`true`** | **`true`** | **0** |
| **`signal.yml` (`mypai-signal-cli`)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** (`persistent_home: ~/.local/sandbox/signal-cli`) |
| **`syncthing.yml` (`syncthing`)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** *(config & state migrated into `persistent_home: ~/.local/sandbox/syncthing`; only sync roots `~/agent-shared`, `~/device`, `~/public` mounted)* |
| **`local-inference.yml` (`local-router`, `local-tts`)** | `false` | `false` | `false` | `false` | `false` | `false` | **0** |
| **`local-inference.yml` (`local-chat-strata`)** | `false` | **`true`** | **`true`** | `false` | `false` *(marker dir bind-mounted only)* | `false` | **0** (RO `/opt/rocm` + `/data/public/machine-learning`) |
| **`local-inference.yml` (`local-embedding`, `local-stt`, `local-tiny`, `local-rerank`, `local-image`)** | `false` | **`true`** | `false` | `false` | `false` | `false` | **0** (RO `/data/public/machine-learning`) |

- **Syncthing `persistent_home` cutover (Coordinator `M2` live step):** Stop `syncthing.service`, migrate existing `~/.config/syncthing` and `~/.local/state/syncthing` into `~/.local/sandbox/syncthing/.config/syncthing` and `~/.local/sandbox/syncthing/.local/state/syncthing`, remove the real-`$HOME` bind mounts from `syncthing.yml`, upgrade, and verify Syncthing + GNOME applet connectivity.
- **Additional legacy sandbox cleanup:**
  - Remove unused `private_basepath: ~/agent-private` and unused `secrets_wait_unlock: 120` from `signal.yml`, `syncthing.yml`, and `local-inference.yml`.
  - Remove `deep-research/.cache/deep-research-profiles`, `deep-research/.config/deep-research-profiles`, `HINDSIGHT_API_URL`, and retired binary ghosts (`membank-ctl` if retired / `principal-notify` / `workflow-notify`) from `mypai.yml`.
  - Enforce uniform systemd hardening (`protect_proc: invisible`, `restrict_namespaces: yes`, `restrict_suidsgid: yes`, `system_call_architectures: native`) on every non-nested daemon service where compatible.
- **Automated Confinement Regression Suite (`tests/unit/test_sandbox_confinement.py`):**
  - Parses all 4 manifests via `bin/sandbox-ctl` and asserts: zero real-`$HOME` bind mounts, deny-by-default `general.capabilities`, zero `audio`/`hardware`/`pid_share` on `mypai-gateway` & `mypai-dagu*`, zero `hardware`/`ipc_share` on `local-router` & `local-tts`, zero `xdg_runtime: true` on any daemon service, zero `private_basepath` on manifests with no `mounts.private`, and zero `submodules/agents-shared` references anywhere in repo manifests/code/tests.

### B. `peers.py` Package Split & Shared `src/mypai/omp_mesh.py`

- **Shared `src/mypai/omp_mesh.py`:** Extract one typed async Unix-socket client for `omp`'s `daemon.sock` v3 JSON-line protocol and replace the 4 duplicated implementations in `src/mypai/mcp/peers.py`, `src/mypai/gateway/mesh_client.py`, `src/mypai/gateway/overview.py`, and `src/mypai/gateway/inbound.py`.
- **Package split (`src/mypai/mcp/peers/`):** Replace monolithic `src/mypai/mcp/peers.py` (2,234 lines) with:
  - `src/mypai/mcp/peers/__init__.py` (re-export public entrypoints & keep `bin/peers-mcp` unchanged)
  - `src/mypai/mcp/peers/policy.py` (4-tier `limited|peer|coordinator|admin` rules & `actions[]`)
  - `src/mypai/mcp/peers/mesh.py` (thin adapter over `src/mypai/omp_mesh.py`)
  - `src/mypai/mcp/peers/workers.py` (`omp-rpc` / `lifeos-rpc` / `agy-acp` lifecycle)
  - `src/mypai/mcp/peers/discovery.py` (mesh + gateway sessions + Dagu + local worker merge)
  - `src/mypai/mcp/peers/server.py` (MCP tool handlers & CLI main)
- Zero API or behavioral changes; all existing `peers` & gateway unit tests remain green.

---

## 5. `M3` — Model Lineup & Streamlined DE/EN Voice

### A. iGPU `Nanbeige4.3-3B` Tiny Utility & Structured-JSON Judge (`:20081`)

- **Service (`local-tiny` on `:20081` in `local-inference.yml`):** Serves `Nanbeige/Nanbeige4.3-3B` GGUF (`LlamaForCausalLM` architecture) via installed `llama-server` (`build 12554`, `7fce5439fe`) on iGPU (`vulkan0`, `enable_thinking: false`, `n_parallel >= 2`) — **no `llama.cpp` package upgrade required** (preflight compatibility verified against installed `12554` before promotion).
- **Router role (`config/inference/router.yml`):** Wire `tiny` / `fast` role (`nanbeige4.3-3b`) pointing at `:20081` so `llm-call --local --role tiny` and `omp` route directly to iGPU without touching the `concurrency=1` dGPU Strata instance.
- **`omp` Role Split (`omp/agent/models.yml` & `omp/agent/config.yml`):**
  - Add `nanbeige4.3-3b` (`reasoning: false`, `input: ["text"]`) under `providers.llama.cpp.models`.
  - Re-point **`tiny`**, **`commit`**, **`widget`**, and **`judge`** to `llama.cpp/nanbeige4.3-3b` — which in `omp` (`title-generator.ts:178`, `speech-enhancer.ts:79`, `settings.ts:4305`) **automatically offloads session titles, commit messages, widget text, TTS prose rewrites, and judge checkups** onto iGPU.
  - **Keep `smol` on `llama.cpp/qwen3.8-flash-next:low`** so `scout`, `patcher`, and `librarian` (`agentModelOverrides`) retain full dGPU coding quality.
- **Structured-JSON Judge Helper:** Expose a lightweight `bin/llm-judge` (`src/mypai/cli/llm_judge.py`, reusing `llm-call --local --role tiny --json-schema`) returning deterministic `{verdict: "pass"|"fail"|"uncertain", confidence: 0..1, reason: str, details?: object}` for fast automated checkups & `omp` extension/workflow hooks.

### B. `ukisai/Swift-Qwen4-35B-A3B` dGPU Benchmark (Gated Promotion)

- **Head-to-head harness (`tools/benchmarks/bench_swift_qwen4.py`):** Evaluates `ukisai/Swift-Qwen4-35B-A3B` vs. current `qwen3.8-flash-next` on freshly upgraded Strata `v0.2.33`:
  - Strata load/serve compatibility & stability (context, MTP, KV growth, S3 reclaim).
  - Dynamic steering / uncensor support parity.
  - Coding, structured tool-calling, and LifeOS reasoning suite accuracy.
  - Prompt prefill (pp tok/s) and decode throughput (tg tok/s) & VRAM footprint.
- **Promotion bar (Principal confirmation required):** Promote in `config/inference/strata.json` and `omp/agent/models.yml` **only** if `Swift-Qwen4-35B-A3B` is **>= parity** across quality, tool-calling, dynamic steering/uncensor, and throughput, and confirmed by the Principal.

### C. Streamlined DE/EN Voice A/B Benchmark & Clean-Break Rollout

Both candidate native C++ binaries are already installed on the host (`/usr/bin/parakeet.cpp-server`, `/usr/bin/pocket-tts-cpp`), alongside current `whisper-server` and `kokoro-ctl.py`:

- **STT A/B (`:20090`):** Benchmark **`/usr/bin/parakeet.cpp-server`** (Parakeet TDT v3 multilingual on iGPU Vulkan) vs. **`whisper-server`** (`ggml-large-v3-turbo-q5_0.bin`) on a fixed DE + EN audio test corpus (WER/accuracy, punctuation/casing, cold/warm latency, RTF, VRAM).
- **TTS A/B (`:20095`, 0 MiB VRAM):** Benchmark **`/usr/bin/pocket-tts-cpp`** (ONNX Runtime CPU, `thorsten` DE / `kathleen` EN) vs. **`kokoro-ctl.py`** (`kokoro-onnx` CPU) on a fixed DE + EN sentence corpus (naturalness listening check by Principal, TTFA, RTF, CPU RSS, simplicity).
- **Unified Router Media Contract (`src/mypai/inference/router.py`):**
  - Guarantee OpenAI-compatible `/v1/audio/transcriptions` and `/v1/audio/speech` regardless of winning backend.
  - Support automatic DE/EN language routing (explicit `language` or lightweight text/voice routing mapping `de` → DE voice and `en` → EN voice) and `opus` + `mp3` + `wav` encoding (so Signal `--voice-note` and Pulse `pw-play`/`paplay` work seamlessly).
- **Clean-break winner deployment (Principal confirmation required):** Present A/B tables + DE/EN audio samples to the Principal; upon sign-off, deploy the winning STT and winning TTS under `local-inference.yml` and **immediately retire/delete the losing service config/script** (e.g., delete `kokoro_ctl.py` + `bin/kokoro-ctl` if `pocket-tts-cpp` wins cleanly).

### D. Deferred to Phase 11+ (`docs/todo.md`)

- **Fast iGPU FIM (`:20083`):** Deferred to Phase 11+ `Deferred Backlog` (alongside the custom-vs-system `llama.cpp` packaging decision).

---

## 6. File Boundaries & 2-Wave `/swarm` Execution Plan

```mermaid
flowchart LR
    M0["Stage 0 / M0 (Coordinator):<br/>Strata v0.2.33 + wave32 + q4-lite + ling32<br/>build, verify, install & S3 check"] --> P1["Wave 1 Prep (Coordinator):<br/>Seed bin/sandbox-ctl, src/mypai/inference/,<br/>config/inference/, Makefile/pyproject"]
    P1 --> W1["Wave 1 (M1 parallel):<br/>1A sandbox-ctl+local-inference.yml+sysops<br/>1B router SSE+inspector+Gateway bridge<br/>1C :22085/ui Processes/Inference+7-tab SSE+UX"]
    W1 --> C1["M1 Live Checkpoint (Coordinator):<br/>Merge + git rm submodules/agents-shared<br/>+ strata-sleep-hook + /v1/system/upgrade<br/>+ live :21080/:22085/S3 verify"]
    C1 --> W2["Wave 2 (M2+M3+Peers parallel):<br/>2A M2 4-Manifest Tightening+Confinement Tests<br/>2B peers.py Split + shared omp_mesh.py<br/>2C M3 Nanbeige+Judge+Voice/Model Harnesses"]
    W2 --> Gate["M2/M3 Live Benchmarks & Closing Gate (Coordinator):<br/>Merge + syncthing migrate + /v1/system/upgrade all<br/>+ Nanbeige/Swift-Qwen4/Voice A/B (Principal OK)<br/>+ Phases 0->10 + history/todo"]
```

| Stage / Worker | Owned Disjoint Files | Model / Mode |
| :--- | :--- | :--- |
| **Stage 0 — `M0` Strata Upgrade (Coordinator)** | `submodules/aur-packages/strata-engine-git-hip/{PKGBUILD,.SRCINFO,strata-version-commit.patch,strata-clear-cache.patch}`, `submodules/aur-packages/research/strata-status*`, `submodules/aur-packages/scripts/update-strata-status.py` | **Neon High** (Coordinator) |
| **Wave 1 Prep (Coordinator)** | Initial file copy from `submodules/agents-shared` → `bin/sandbox-ctl`, `src/mypai/inference/{__init__.py,router.py,router_ui.html,strata_launcher.py,kokoro_ctl.py,download_helper.py}`, `Makefile`, `pyproject.toml`, `mkdocs.yml` (skeleton nav) | **Neon High** (Coordinator) |
| **Wave 1A (`M1` `sandbox-ctl`, `local-inference.yml` & `system_ops`)** | `bin/{sandbox-ctl,strata-launcher,kokoro-ctl,local-download,strata-sleep-hook}`, `src/mypai/inference/{strata_launcher.py,kokoro_ctl.py,download_helper.py}`, `local-inference.yml`, `config/inference/{strata.json,strata-hipblaslt.txt}`, `src/mypai/desktop/system_ops.py`, `tools/benchmarks/*`, `docs/{sandbox-ctl.md,inference/*}`, `tests/unit/{test_sandbox_ctl.py,test_sandbox_manifests.py,test_m4_multimodal_and_system_ops.py,test_m7_security_and_hardening.py}` | **Neon High** |
| **Wave 1B (`M1` `router` SSE, `inspector.py` GPU/S3 & Gateway SSE Bridge)** | `src/mypai/inference/{router.py,router_ui.html}`, `bin/local-router`, `config/inference/router.yml`, `src/mypai/desktop/{inspector.py,bridge.py}` *(incl. `status_pad:unpark` → `/ui#triage`)*, `src/mypai/gateway/{inference_bridge.py,overview.py,app.py,context.py,api.py,routes/*.py}` *(missing `UiEventBus.publish()` audit)*, `tests/unit/{test_local_router.py,test_desktop_bridge.py,test_gateway_sse_audit.py}` | **Neon High** |
| **Wave 1C (`M1` `:22085/ui` `Processes`/`Inference`, 7-Tab SSE Resync & UX Fixes)** | `src/mypai/gateway/ui_assets/{index.html,styles.css,js/{app.js,sse.js,host.js,activity.js,board.js,requests.js,sessions.js,chat.js}}`, `tests/unit/{test_gateway_ui.py,test_board_ui.py}` | **Hydrogen High** |
| **M1 Live Checkpoint (Coordinator)** | Merge 1A–1C; `git rm submodules/agents-shared` + `.gitmodules` cleanup + repo-wide doc/README/AGENTS reference purge; `make all && make docs`; stop legacy `local-inference.sh` units; run `bin/strata-sleep-hook install`; run `POST /v1/system/upgrade` (`target="local-inference"` and `target="mypai"`); verify `:21080`, non-polling `:21080/ui`, S3 reclaim, and `:22085/ui` 7-tab SSE + UX fixes live | **Neon High** (Coordinator) |
| **Wave 2A (`M2` 4-Manifest Sandbox Tightening & Confinement Suite)** | `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml` *(deny-by-default capabilities, `syncthing` `persistent_home`, legacy cleanup, plus `local-tiny` service stub)*, `tests/unit/test_sandbox_confinement.py`, `docs/sandbox-manifests.md` | **Neon High** |
| **Wave 2B (`peers.py` Package Split & Shared `omp_mesh.py`)** | `src/mypai/omp_mesh.py`, `src/mypai/mcp/peers/{__init__.py,policy.py,mesh.py,workers.py,discovery.py,server.py}` *(delete old `src/mypai/mcp/peers.py`)*, `src/mypai/gateway/{mesh_client.py,overview.py,inbound.py}` *(repoint `daemon.sock` calls to `omp_mesh.py`)*, `tests/unit/{test_omp_mesh.py,test_peers_mcp.py}` | **Neon High** |
| **Wave 2C (`M3` `Nanbeige` Roles, Judge Helper, Router Audio & Benchmark Harnesses)** | `omp/agent/{models.yml,config.yml}`, `config/inference/router.yml` *(`tiny`/`fast` role + voice routing)*, `src/mypai/inference/router.py` *(DE/EN voice routing & `opus`/`mp3` transcode adapter)*, `src/mypai/cli/llm_judge.py`, `bin/llm-judge`, `tools/benchmarks/{bench_swift_qwen4.py,bench_voice_ab.py}`, `tests/unit/{test_llm_judge.py,test_router_voice.py}` | **Hydrogen High** |
| **M2/M3 Live Verification & Closing Gate (Coordinator)** | Merge 2A–2C; wire `bin/llm-judge` into `mypai.yml` hooks if needed; migrate `~/.config/syncthing` & `~/.local/state/syncthing` into `~/.local/sandbox/syncthing/`; run `POST /v1/system/upgrade` (`target="all"`); verify all 4 sandboxes pass live confinement; run live `Nanbeige4.3-3B` verification on `llama-server 12554`, `Swift-Qwen4-35B-A3B` vs `qwen3.8-flash-next` benchmark, and DE+EN Voice A/B (`parakeet.cpp-server` vs `whisper-server`, `pocket-tts-cpp` vs `kokoro-ctl.py`); **pause for Principal confirmation + listening check** before promoting `Swift-Qwen4` or STT/TTS winners & retiring losers; run full cumulative `Phases 0 -> 10` gate (`make all && make docs`, zero `submodules/agents-shared` refs); update `docs/{architecture,diagrams,services,host-topology,principal-gateway,gateway-reference,omp-runtime,e2e-testing,history,todo}.md` + `README.md` + `AGENTS.md` and commit | **Neon High** (Coordinator) |

---

## 7. Legacy & Dead-Code Purge Checklist (Clean-Break Policy)

**Principal directive — zero legacy retention:** Remove superseded submodules, installers, configs, capabilities, mounts, and losing A/B backends immediately as replacements land.

- **`M1` purge (immediately at M1 Live Checkpoint):**
  - Execute `git rm submodules/agents-shared` and remove `[submodule "submodules/agents-shared"]` from `.gitmodules`.
  - Stop and disable legacy `~/.config/systemd/user/local-*.service` units created by `assistants/local-*.sh`, and remove orphaned `~/.config/systemd/user/local-{router.py,router-ui.html,chat-strata-launcher.py,kokoro-ctl.py,*.env}` files once `local-inference.yml` is live.
  - Purge every stale `submodules/agents-shared` reference in `README.md`, `AGENTS.md`, `src/mypai/desktop/system_ops.py`, `tests/`, and `docs/`.
  - Remove default auto-polling interval / destructive Chart.js rebuild loops from `src/mypai/inference/router_ui.html`.
- **`M2` purge (immediately upon landing Wave 2A/2B):**
  - Delete monolithic `src/mypai/mcp/peers.py` once replaced by `src/mypai/mcp/peers/` + `src/mypai/omp_mesh.py`.
  - Remove `deep-research/.cache/deep-research-profiles`, `deep-research/.config/deep-research-profiles`, `HINDSIGHT_API_URL`, and retired `principal-notify` / `workflow-notify` uninstall entries from `mypai.yml`.
  - Remove unused `private_basepath` and `secrets_wait_unlock` from `signal.yml`, `syncthing.yml`, and `local-inference.yml`.
  - Remove `~/.config/syncthing` and `~/.local/state/syncthing` host bind-mounts from `syncthing.yml` once migrated into `persistent_home: ~/.local/sandbox/syncthing`.
- **`M3` purge (immediately after Principal winner confirmation):**
  - Remove losing STT engine config/units (`whisper-server` or `parakeet.cpp-server`) from `local-inference.yml` and `config/inference/router.yml`.
  - Remove losing TTS engine config/code (`kokoro_ctl.py` + `bin/kokoro-ctl` if `pocket-tts-cpp` wins, or PocketTTS config if `kokoro-onnx` wins).

---

## 8. Model & Session Cadence Reminder

1. **Right now (after locking this spec):** Open a **fresh session on Neon High** (never start `/swarm` on `Orchestrator`) and paste the Phase 10 `/swarm` Coordinator prompt.
2. **Stage 0 (`M0`) & Live Checkpoints:** Keep `submodules/aur-packages` builds (`strata-engine-git-hip v0.2.33`), `git rm submodules/agents-shared`, S3 sleep hook installation, Syncthing `persistent_home` migration, branch merges, `make all && make docs`, `POST /v1/system/upgrade`, and live hardware benchmarks strictly **Coordinator-only on Neon High**.
3. **During Waves 1 & 2:** Explicitly pin core backend/sandbox/inference/peers workers (`1A`, `1B`, `2A`, `2B`) to **Neon High** and UI/benchmark-harness workers (`1C`, `2C`) to **Hydrogen High**.
4. **Before promoting `Swift-Qwen4-35B-A3B` or STT/TTS winners in `M3`:** Pause and present the objective benchmark table + DE/EN audio listening samples to the Principal for explicit sign-off before updating production configs and purging losers.
