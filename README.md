# mypai — Private, Local-First Personal AI Assistant

**MyPAI** is a self-hosted, bare-metal Personal AI Assistant built for **developers and power-user enthusiasts** on Arch Linux / Manjaro / CachyOS who want to **co-edit and develop directly on the same machine as the same Linux user — with host files, private personal state, and local/cloud agent harnesses strictly isolated from each other** (no Docker UID-remapping friction or VM overhead). It unifies **LifeOS** (intent engineering & Digital Assistant), **Oh-My-Pi (`omp` `v19.9.1`)** (local harness), **Antigravity (`agy` / GUI)** (kernel-isolated cloud harness + `mypai-agy-ops`), local GPU/iGPU/CPU inference (`local-router` `:21080` + `Strata v0.2.48` + `python-llguidance 1.11.0`), declarative `systemd --user` sandboxing (`sandbox-ctl` v2), the **Principal Gateway (`:22085`)**, and **Dagu `v2.32.1`** workflows (`7` queues, `27` DAGs).

### Why MyPAI — Three Architectural USPs

- **Natural yet structured Principal ↔ Agent communication, anywhere & natively integrated:** One continuous timeline across the `<30 ms` native GNOME Shell 51 Console (`mypai@mypai`, `Super+Shift+<`, 3-way Half-GUI dock, click-through `Bauchbinde` lower-third banners, MPRIS+ multi-player control), the OKLCH 2D Spatial Console (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`), the **Zero-Wait Signal Companion** (`0 ms` `✓✓` → `3 s` `⏳` → edit-in-place, 1-tap reactions, swipe grammars), the **6-channel `AudioIntentRouter`** (dictation, multi-intent voice notes, quiet device drops, Signal voice), 20 slash commands, and the single **`bin/mypai`** CLI.
- **Local-first sovereignty by design:** Local dGPU/iGPU/CPU inference, **sole Gateway PIM secret vault** (pure-Python IMAP/CalDAV/CardDAV, reversible-only operations, zero `PIM_*` secrets in Dagu or agent sandboxes), `0`-LLM BioFeedback (`body.jsonl`), settle-debounced/batched personal signal ingestion (`src/mypai/ingest/`, `LOCAL_ADDITIONS.local.md`), and path-symmetric `sandbox-ctl` isolation (`~/agent-private/{lifeos,pim,workboard}`) enforced cryptographically across **8 role-bound tokens** (`cloud_restricted` `admin-cloud`/`peer-cloud`/`limited`) and **one role-gated `mypai` MCP (`bin/mypai-mcp`, 47 tools max)**.
- **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`review-judge`, read-only `--no-tools` `policy-judge`, `workflow_human_gate`), Auto-Decision Work Board (`Verify Still Applicable` → `Verify-Before-Merge`, 4-tab Lifecycle Header, `Replan Fresh`/`Extend`, `WorkRedact`), unified RAM-only live visibility (`mypai-gateway` Roster entity + `GatewayLlmRunner` + Dagu live parity), and risk-tiered delegation preserving a hard Python floor on `high`-risk actions (`HIGH-RISK` TOCTOU approvals + transient privileged workers incl. `hotrun-omp-real-home`).

---

![MyPAI — OKLCH 2D Spatial Console Full-GUI (Chat View, Dark)](docs/images/chat-full-dark.png)

```mermaid
flowchart LR
    U["Principal (WebUI · Console · Signal · Voice)"]
    GW["Principal Gateway (:22085 · Sole PIM Vault)"]
    MCP["Unified mypai MCP (8 Tokens · 47 Tools)"]
    INF["Local Inference (:21080)"]
    DAG["Dagu v2.32.1 (:22080 · 27 DAGs)"]
    LIFE["LifeOS + omp (Private Tier)"]
    CLD["Antigravity / agy (Cloud Restricted)"]

    U <--> GW
    MCP <--> GW
    GW <--> LIFE
    GW <--> DAG
    GW --> INF
    LIFE --> INF
    DAG --> LIFE
    DAG --> CLD
    CLD -. "cloud_restricted token" .-> MCP
```

---

## Quickstart

### Prerequisites

- **OS & Packages:** Arch Linux / Manjaro / CachyOS (`git`, `python3`, `uv`, `bun`, `curl`, `jq`, `httpie`, GNU `make`, PostgreSQL 18 with `pgvector` + `pgroonga`, `libsignal-client 0.109.2`, `signal-cli`, `xberg`, `llama-cpp`, `ggml-vulkan`, `python-onnxruntime`, `ffmpeg`, `pipewire`, `playerctl`, `yt-dlp` optional, `gtk4`, `libadwaita`, `webkitgtk-6.0`).
- **Hardware:** AMD RX 7900 XTX 24 GiB dGPU (`gfx1100`) + Radeon iGPU (`Vulkan0`) + host RAM (or compatible ROCm/Vulkan/CPU host).

### Option A — AUR Package (`mypai-git`)

`submodules/aur-packages/mypai-git/` installs binaries to `/usr/bin/*` (keeping user-scoped `omp`/`agy`/`codex` wrappers in `~/.local/bin/`), the Python package to `/usr/lib/python*/site-packages/mypai/`, and assets (`src/gnome-extension/`, `assets/`, `config/`, manifests; zero `tests/`) to `/usr/share/mypai/`:

```bash
# 1. Build & install package (from submodules/aur-packages/mypai-git/)
makepkg -si

# 2. Active local models (incl. silero_vad.onnx; local-fim optional) + Strata S3 sleep hook
local-download active-models
sudo strata-sleep-hook install

# 3. User sandboxes, sudoers, KeePassXC secrets & layered services
sandbox-ctl system sandbox-sudo.rules install
sandbox-ctl secret install
sandbox-ctl install local-inference --new-config-from /usr/share/mypai/manifests
sandbox-ctl install mypai --new-config-from /usr/share/mypai/manifests
sandbox-ctl install signal --new-config-from /usr/share/mypai/manifests
sandbox-ctl install syncthing --new-config-from /usr/share/mypai/manifests
```

### Option B — Dev-Repo Checkout (`LAUNCHER_INSTALL_SOURCE`)

Deploy editable overrides into `~/.local/{bin,share/mypai}` and `~/.config/{mypai,dagu,systemd/user}` (taking explicit precedence over `/usr/share/mypai`):

```bash
git clone --recursive https://github.com/wuxxin/mypai.git
cd mypai

# 1. Active local models & Strata S3 sleep hook
./bin/local-download active-models
sudo ./bin/strata-sleep-hook install

# 2. Sandbox engine, sudoers, KeePassXC secrets & layered services
./bin/sandbox-ctl scriptcopy
./bin/sandbox-ctl system sandbox-sudo.rules install
./bin/sandbox-ctl secret install
./bin/sandbox-ctl install local-inference --new-config-from .
./bin/sandbox-ctl install mypai --new-config-from .
./bin/sandbox-ctl install signal --new-config-from .
./bin/sandbox-ctl install syncthing --new-config-from .

# 3. Optional unified GNOME Shell 51 extension (mypai@mypai: owns 7 hotkeys, Bauchbinde, call detector)
gnome-extensions enable mypai@mypai
python3 -m mypai.desktop.gsconnect --check
```

After initial install, initialize PIM credentials inside KeePassXC (`PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD`, mounted exclusively into `mypai-gateway`), configure `$LIFEOS_CWD/USER/CONFIG/storage.yml`, and verify with `mypai pim status` and `mypai ingest status`. For LifeOS installation and overlay verification, see [Runtime & LifeOS](docs/runtime-and-lifeos.md).

For ongoing upgrades after repo edits, trigger `/system upgrade [target]` (or `gateway_system_upgrade` via the unified `mypai` MCP with `token:admin`) so host preflight + `HIGH-RISK` Principal approval runs `sandbox-ctl scriptcopy` → `sandbox-ctl install` → restart automatically.

---

## Daily CLI & Health Cheatsheet

| Command | Purpose |
| :--- | :--- |
| `mypai <cmd>` | Single control-plane CLI (`inform`, `ask`, `approval`, `chat`, `board`, `workflow`, `pim`, `ingest`, `presence`, `pricing`, `lifeos`, `system`) |
| `omp` / `lifeos` / `agy` | Thin interactive wrappers (`omp-call --local`, `omp-call --local --lifeos`, `agy-call`) |
| `mypai-mcp` | Single role-gated stdio MCP server (`GET /v1/mcp/capabilities`: 47/45/38/36/31/27/9 tools by 8-token role) |
| `mypai-console [--open-browser [PATH]]` | Persistent GTK4 + ephemeral `WebKitGTK 6.0` GNOME 51 Half/Full Console (`Super+Shift+<`, `mypai@mypai`) and single browser launcher |
| `mypai-agy-ops` | Isolated non-private cloud `session:agy-ops` daemon (`mypai-agy-ops.service`, `token:peer-cloud`, zero `mounts.private`, `0600` UDS) |
| `omp-call --local\|--cloud [--lifeos] [--ephemeral] [--workflow]` | Unified `omp` runner (rejects `--cloud --lifeos`; `--ephemeral` caps MCP to `token:limited`) |
| `agy-call [--probe] [--ephemeral] [--workflow]` | Unified headless `agy` runner inside `profiles.headless-agy` (`token:peer-cloud`, `AGY_EPHEMERAL=1`) |
| `llm-call --local\|--cloud [--json-schema]` / `local-media` | Stateless single-turn LLM wrapper and local STT/TTS/embed/image/`xberg` CLI (`local-media models --quiet`) |
| `local-router` / `local-stt` / `local-tts` / `local-download` | Engine-agnostic inference router (`:21080`), STT (`:20090`), TTS (`:20095`), and model downloader |
| `sandbox-ctl` / `mypai-capture` / `render-diff-html` / `signal-ctl` | Sandbox v2 engine (`run --secret`), portal screen capture, offline `Diff2HtmlUI` renderer, Signal JSON-RPC helper |

```bash
systemctl --user status mypai.target mypai-io.target mypai-core.target mypai-workflows.target local-inference.target
systemctl --user start mypai.target           # bypass 60s login timer
strata-sleep-hook status                      # verify S3 sleep VRAM reclaim hook
signal-ctl test                               # verify Signal JSON-RPC (:20888) + SSE
mypai pim status                              # zero-secret Gateway PIM vault check
mypai ingest status                           # personal signal ingestion ledger check
curl -sf http://127.0.0.1:22085/health | jq
curl -sf http://127.0.0.1:21080/health | jq
```

---

## Testing & CI

```bash
make all           # format + lint + typecheck + ts-typecheck + web-check + web-test + pytest (-n auto, ~10s) + bridge-test
make e2e           # 4-layer GUI E2E pyramid: web-e2e (Playwright+axe) + console-e2e (GTK4+weston) + gnome-e2e (GNOME 51)
make test-pg       # isolated Postgres live_db tests (tests/test-pg.sh -> mypai_gateway_test, migrations 001–019)
make web-build     # build Svelte 5 SPA via Vite 8 Rolldown into ~/.local/share/mypai/web-dist/
make bridge-test   # hermetic OmpHooksBridge, PrincipalIoExtension & LoopGuard bun tests
make bridge-smoke  # live headless hook audit probe
make docs          # Mermaid <= 9-block + link CI gate + strict MkDocs build (--strict, 0 warnings, <5s)
```

---

## Documentation Map

- **[docs/index.md](docs/index.md)** — Platform overview, install quickstart, and site map.
- **[docs/user-guide.md](docs/user-guide.md)** — Daily user guide: OKLCH 2D Spatial Console (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`, 4-tab Card Detail, `Host | Presence & Config`), unified `mypai@mypai` GNOME Shell 51 top bar (`Super+Shift+<`, `Bauchbinde`, MPRIS+), 7 locked QWERTZ hotkeys + `/hotkeys`, Zero-Wait Signal Companion, 6-channel audio, 20 `/` commands, PIM & `0`-LLM BioFeedback + Bodyscale.
- **[docs/architecture.md](docs/architecture.md)** — Whole-system design pillars, 8-token cryptographic local-vs-cloud split, sole Gateway PIM vault, path-symmetric storage tiers, `mypai-gateway` Roster & RAM-only live visibility, settle/batch personal signal ingestion, 6-channel `AudioIntentRouter`, security boundary matrix & `<= 9`-block Mermaid schematics.
- **[docs/gateway-and-board.md](docs/gateway-and-board.md)** — Principal Gateway (`:22085`), `RoleBearerAuthMiddleware` (`ROUTE_POLICIES`), sole PIM vault (`ImapBackend`/`CalDavBackend`/`CardDavBackend`), `LiveCallRegistry` + `GatewayLlmRunner`, `/ui/preferences`, `/pulse/*` & `/dagu/*` cookie-only proxies, Auto-Decision Work Board, recursive Call-Tree & ROI telemetry, 20 slash commands, `0`-LLM BioFeedback (`body.jsonl`), and Postgres `001`–`019` schema.
- **[docs/mcp-and-tiers.md](docs/mcp-and-tiers.md)** — Single role-gated `mypai` MCP (`bin/mypai-mcp`, 47 max tools across 8 role-bound tokens incl. 11 local-only `pim_*` and `desktop_banner`), Tier A/B/C execution contract, and `bin/mypai` CLI reference.
- **[docs/inference.md](docs/inference.md)** — Local Inference Stack (`local-router` `:21080`, Strata `v0.2.48` + `python-llguidance 1.11.0`, iGPU `local-tiny`/`local-embedding`, paused `local-fim`, engine-agnostic `local-stt`/`local-tts`, `bench_audio_igpu.py`, SQLite retention, SSOT `config/pricing.yml`).
- **[docs/runtime-and-lifeos.md](docs/runtime-and-lifeos.md)** — `omp v19.9.1` runtime & hooks, extensions (`OmpHooksBridge.ts`, `SkillCatalogExtension.ts`, `PrincipalIoExtension.ts`), `LOCAL_ADDITIONS.local.md`, `TranscriptSource.ts` + zero-polling LifeOS overlay, `codex-shim`, and LifeOS upgrade runbook.
- **[docs/sandbox-and-topology.md](docs/sandbox-and-topology.md)** — `sandbox-ctl` v2 (`run --secret`, `hotrun-omp-real-home`), 4 manifests, symmetric Private/Cloud/Host mount tiers, systemd 3-layer split, `mypai@mypai` `host_install`, Dagu `v2.32.1` 7-queue / 27-DAG workflows (`personal-signal-ingest`, `personal-checklist-hitl`), host ports, and [Installed-Files SSOT Map](docs/sandbox-and-topology.md#installed-files-single-source-of-truth-map).
- **[docs/operations.md](docs/operations.md)** — Cumulative live E2E regression battery (`Milestones 0 → 23`), 4-layer `make e2e`, PIM vault operations, Syncthing/ingest checks, and troubleshooting runbook.
- **[docs/core-technologies.md](docs/core-technologies.md)** — Master index of pinned core technology versions, ABI/major-version holds, and current/next unlocked capabilities.
- **[docs/naming-and-contracts.md](docs/naming-and-contracts.md)** — Authoritative SSOT contract table with Plain-English Glossary & Acronym Key, Entry Points & Harness Architecture diagrams, 8 tokens, 47 MCP tools, HTTP `/v1` ↔ `/ui` parity, 20 slash commands, QWERTZ + `F1–F5` keymap, 27 DAGs, and Polling Exception Register.
- **[docs/milestone-playbook.md](docs/milestone-playbook.md)** — Reusable `/grill-me` → `M0` → `/swarm` milestone lifecycle and Tier 1/2 gates.
- **[docs/history.md](docs/history.md)** / **[docs/todo.md](docs/todo.md)** — Condensed milestone history (`Milestones 0–23`) & Milestone 24 roadmap.
- **[docs/notebooklm/README.md](docs/notebooklm/README.md)** — Zero-secret **NotebookLM Video Pack** (refreshed for Milestone 23).
