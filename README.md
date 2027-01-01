# mypai — Private, Local-First Personal AI Assistant

**MyPAI** is a self-hosted, bare-metal Personal AI Assistant built for **developers and power-user enthusiasts** on Arch Linux / Manjaro / CachyOS who want to **develop and co-edit directly on the same machine as the same Linux user — with both the agent harnesses and the host/private data strictly isolated from each other** (no Docker UID-remapping friction or VM overhead). It unifies **LifeOS** (intent engineering & Digital Assistant), **Oh-My-Pi (`omp` `v19.9.1`)** (local harness), **Antigravity (`agy` / GUI)** (kernel-isolated cloud harness + `mypai-agy-ops`), local GPU/iGPU/CPU inference (`local-router` `:21080` + `Strata v0.2.48` + `python-llguidance 1.11.0`), declarative `systemd --user` sandboxing (`sandbox-ctl` v2), the **Principal Gateway (`:22085`)**, and **Dagu `v2.32.1`** workflows (`25` DAGs).

### Why MyPAI — Three Architectural USPs

- **Natural yet structured Principal ↔ Agent communication, anywhere & natively integrated:** One continuous timeline across the `<30 ms` native GNOME Shell 51 Quake Console (`mypai@mypai`, `Super+Shift+<`, 3-way Half-GUI dock), the keyboard-first 2D Spatial Console (`:22085/ui`), the **Zero-Wait Signal Companion** (`0 ms` `✓✓` → `3 s` `⏳` → edit-in-place, 1-tap reactions, swipe grammars), voice/dictation, and CLI/IDE harnesses — with zero LLM calls on routine triage, 20 slash commands, and `0`-LLM BioFeedback.
- **Local-first sovereignty by design:** Local dGPU/iGPU/CPU inference, local read-only PIM & `0`-LLM BioFeedback (`body.jsonl`), zero-polling event-driven runtime, and kernel-enforced `sandbox-ctl` isolation keeping `~/agent-private/lifeos` unmounted and `:ro` tmpfs-masked in non-private/cloud sandboxes, while allowing selective, redacted cloud leverage via **6 role-bound tokens** and **one role-gated `mypai` MCP (`bin/mypai-mcp`)**.
- **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`review-judge` + strictly read-only `--no-tools` `policy-judge`), Auto-Decision Work Board (`Verify Still Applicable` → `Verify-Before-Merge`, `Replan Fresh`/`Extend`), and risk-tiered policy delegation remove routine babysitting while preserving a hard Python safety floor on `high`-risk actions (`HIGH-RISK` Principal approval + TOCTOU ephemeral privileged workers).

---

## 30-Second Milestone 21 Tour

<video src="docs/media/mypai-milestone21-tour.mp4" poster="docs/media/mypai-milestone21-tour-poster.png" controls preload="metadata" width="100%"></video>

[![Watch the 30-second MyPAI Milestone 21 Tour (WebUI 50/50, GNOME 51 Quake Dropdown & Signal Companion)](docs/media/mypai-milestone21-tour-poster.png)](docs/media/mypai-milestone21-tour.mp4)

> Click the poster above (or open [docs/media/mypai-milestone21-tour.mp4](docs/media/mypai-milestone21-tour.mp4) directly) to watch the 30-second tour covering Unified Chat 50/50, GNOME 51 Quake Dropdown, Work Board, PIM + Bio-Feedback, Sessions Live/Weekly Rollups, Host & Presence, and Signal Companion flows.

```mermaid
flowchart LR
    U["Principal (WebUI 50/50 · Quake · Signal)"]
    GW["Principal Gateway (:22085)"]
    MCP["Unified mypai MCP (Role-Gated)"]
    INF["Local Inference (:21080)"]
    DAG["Dagu v2.32.1 (:22080 · 25 DAGs)"]
    LIFE["LifeOS + omp (Local Private)"]
    CLD["Antigravity / agy (Cloud Isolated)"]

    U <--> GW
    MCP <--> GW
    GW <--> LIFE
    GW <--> DAG
    GW --> INF
    LIFE --> INF
    DAG --> LIFE
    DAG --> CLD
    CLD -. "token-scoped mypai MCP" .-> MCP
```

---

## Quickstart

### Prerequisites

- **OS & Packages:** Arch Linux / Manjaro / CachyOS (`git`, `python3`, `uv`, `bun`, `curl`, `jq`, `httpie`, GNU `make`, PostgreSQL 18 with `pgvector` + `pgroonga`, `libsignal-client 0.109.2`, `signal-cli`, `xberg`, `llama-cpp`, `ggml-vulkan`, `python-onnxruntime`, `ffmpeg`, `gtk4`, `libadwaita`, `webkitgtk-6.0`, `himalaya` v2.2.1, `pimsync`, `khal`, `khard`).
- **Hardware:** AMD RX 7900 XTX 24 GiB dGPU (`gfx1100`) + Radeon iGPU (`Vulkan0`) + host RAM (or compatible ROCm/Vulkan/CPU host).

### Option A — AUR Package (`mypai-git`)

`submodules/aur-packages/mypai-git/` installs binaries to `/usr/bin/*` (keeping user-scoped `omp`/`agy`/`codex` wrappers in `~/.local/bin/`), the Python package to `/usr/lib/python*/site-packages/mypai/`, and assets to `/usr/share/mypai/`:

```bash
# 1. Build & install package (from submodules/aur-packages/mypai-git/)
makepkg -si

# 2. Active local models (incl. silero_vad.onnx & local-fim) + Strata S3 sleep hook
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

Deploy editable overrides into `~/.local/{bin,share/mypai}` and `~/.config/{mypai,dagu,systemd/user}` (which take explicit precedence over `/usr/share/mypai`):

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

# 3. Optional unified GNOME Shell 51 extension (mypai@mypai), GSConnect check & 7 QWERTZ hotkeys
gnome-extensions enable mypai@mypai
python3 -m mypai.desktop.gsconnect --check
./bin/mypai-hotkey-setup --install
```

After initial install, initialize read-only PIM templates with `local-pim init-templates` and verify with `local-pim doctor`. For LifeOS installation and overlay verification, see [Runtime & LifeOS](docs/runtime-and-lifeos.md).

For ongoing upgrades after repo edits, trigger `/system upgrade [target]` (or `gateway_system_upgrade` via the unified `mypai` MCP with `token:admin`) so host preflight + `HIGH-RISK` Principal approval runs `sandbox-ctl scriptcopy` → `sandbox-ctl install` → restart automatically.

---

## Daily CLI & Health Cheatsheet

| Command | Purpose |
| :--- | :--- |
| `omp` / `lifeos` / `agy` | Thin interactive wrappers (`omp-call --local`, `omp-call --local --lifeos`, `agy-call`) |
| `mypai-mcp` | Single role-gated stdio MCP server (`GET /v1/mcp/capabilities`: 35/33/27/9 tools by token role) |
| `mypai-dropdown` | Persistent GTK4 + ephemeral `WebKitGTK 6.0` GNOME 51 Half/Full Quake Console (`Super+Shift+<`, `mypai@mypai`) |
| `mypai-agy-ops` | Isolated non-private cloud `session:agy-ops` daemon (`mypai-agy-ops.service`, zero `mounts.private`, `0600` UDS) |
| `principal-inform` / `principal-approval` / `principal-ask` | Unified Gateway I/O CLIs (`--from-dagu --step NAME` for Dagu provenance) |
| `local-pim [doctor\|init-templates\|status\|sync\|snapshot\|cal\|mail\|contacts\|recap]` | Strictly read-only local PIM CLI inside `$LIFEOS_CWD/PIM/` |
| `omp-call --local\|--cloud [--lifeos] [--ephemeral] [--workflow]` | Unified `omp` runner (rejects `--cloud --lifeos`; `--ephemeral` caps MCP to `token:limited`) |
| `agy-call [--probe] [--ephemeral] [--workflow]` | Unified headless `agy` runner inside `profiles.headless-agy` (`AGY_EPHEMERAL=1`) |
| `llm-call --local\|--cloud [--json-schema]` / `local-media` | Stateless single-turn LLM wrapper and local STT/TTS/embed/image/`xberg` CLI |
| `board-stage` / `render-diff-html` / `lifeos-signal-harvest` | Work Board stage CLI (incl. `wake`, `verify-all`), offline `Diff2HtmlUI` renderer, nightly signal harvester |
| `mypai-capture` / `mypai-feedback` / `mypai-hotkey-setup` / `mypai-ui-open` | Portal screen capture, `FB-` visual wish queue, 7 locked QWERTZ hotkeys, browser launcher |

```bash
systemctl --user status mypai.target mypai-io.target mypai-core.target mypai-workflows.target local-inference.target
systemctl --user start mypai.target           # bypass 60s login timer
strata-sleep-hook status                      # verify S3 sleep VRAM reclaim hook
signal-ctl test                               # verify Signal JSON-RPC (:20888) + SSE
local-pim doctor                              # zero-secret read-only PIM health check
curl -sf http://127.0.0.1:22085/health | jq
curl -sf http://127.0.0.1:21080/health | jq
```

---

## Testing & CI

```bash
make all           # format + lint + typecheck + ts-typecheck + web-check + web-test + pytest (-n auto, ~10s) + bridge-test
make test-pg       # isolated Postgres live_db tests (tools/test-pg.sh -> mypai_gateway_test)
make web-build     # build Svelte 5 SPA via Vite 8 Rolldown into ~/.local/share/mypai/web-dist/
make bridge-test   # hermetic OmpHooksBridge, PrincipalIoExtension & LoopGuard bun tests
make bridge-smoke  # live headless hook audit probe
make docs          # Mermaid <= 9-block + link CI gate + strict MkDocs build (--strict, 0 warnings, <5s)
```

---

## Documentation Map

- **[docs/index.md](docs/index.md)** — Platform overview, install quickstart, and site map.
- **[docs/user-guide.md](docs/user-guide.md)** — Daily user guide: 2D Spatial Console & Half/Full Svelte 5 WebUI, unified `mypai@mypai` GNOME Shell 51 top bar + Quake Console (`Super+Shift+<`), 7 locked German ISO QWERTZ hotkeys + searchable `/hotkeys` modal, **Zero-Wait Signal Companion guide**, 20 unified `/` commands, voice/dictation, and PIM + `0`-LLM BioFeedback + Bodyscale.
- **[docs/architecture.md](docs/architecture.md)** — Whole-system design pillars, isolated non-private `mypai-agy-ops` sandbox, zero-PII `mypai@mypai` extension, zero-polling architecture, 6 role-bound tokens & secret lifecycle, security boundary matrix, and compact Mermaid schematics (`<= 9` blocks each).
- **[docs/gateway-and-board.md](docs/gateway-and-board.md)** — Principal Gateway (`:22085`), `RoleBearerAuthMiddleware`, `/pulse/*` & `/dagu/*` cookie-only proxies, Zero-Polling internal wake routes & min-heap lifecycle, Auto-Decision Work Board (`Verify Still Applicable`, `Replan Fresh`/`Extend`, `Merge` swap, `_cleanup_card_resources()`), recursive Call-Tree & ROI telemetry, 20 slash commands, durable Signal UX state, `0`-LLM BioFeedback (`body.jsonl`), and Postgres `001`–`018` schema.
- **[docs/mcp-and-tiers.md](docs/mcp-and-tiers.md)** — Single role-gated `mypai` MCP (`bin/mypai-mcp`, 35/33/27/9 tools), 6 role-bound tokens, Tier A/B/C execution contract, and `X-Client-Id` / `CL-` call-tree telemetry.
- **[docs/inference.md](docs/inference.md)** — Local Inference Stack (`local-router` `:21080`, Strata `v0.2.48` + `python-llguidance 1.11.0` `:20080`, iGPU `:20081–:20083`, CPU voice `:20090/:20095`, zero-polling D-Bus/ASGI watcher, SQLite retention, VRAM budget, SSOT `config/pricing.yml`).
- **[docs/runtime-and-lifeos.md](docs/runtime-and-lifeos.md)** — `omp v19.9.1` runtime & hooks, extensions (`OmpHooksBridge.ts`, `SkillCatalogExtension.ts`, `PrincipalIoExtension.ts`), `TranscriptSource.ts` (incl. `MemoryReviewer.ts`) + zero-polling LifeOS overlay, `codex-shim`, guards, and LifeOS upgrade runbook.
- **[docs/sandbox-and-topology.md](docs/sandbox-and-topology.md)** — `sandbox-ctl` v2 engine (incl. `run --secret` privileged workers), 4 manifests, systemd 3-layer split (incl. `mypai-agy-ops.service`), `mypai@mypai` `host_install`, Dagu `v2.32.1` 7-queue / 25-DAG workflows (`board-stage wake`/`verify-all`), host ports, upgrade flow & [Installed-Files SSOT Map](docs/sandbox-and-topology.md#installed-files-single-source-of-truth-map).
- **[docs/operations.md](docs/operations.md)** — Cumulative live E2E regression battery (`Milestones 0 → 22`), PIM activation/doctor guide, and troubleshooting runbook.
- **[docs/core-technologies.md](docs/core-technologies.md)** — Master index of pinned core technology versions, ABI/major-version holds, and current/next unlocked capabilities.
- **[docs/naming-and-contracts.md](docs/naming-and-contracts.md)** — Authoritative SSOT contract table (units, binaries, Polling Exception Register, unified MCP surface, HTTP parity, 20 slash commands, QWERTZ keymap, logical model aliases, env vars).
- **[docs/milestone-playbook.md](docs/milestone-playbook.md)** — Reusable `/grill-me` → `M0` → `/swarm` milestone lifecycle and Tier 1/2 gates.
- **[docs/history.md](docs/history.md)** / **[docs/todo.md](docs/todo.md)** — Condensed milestone history (`Milestones 0–22`) & Milestone 23–24 roadmap.
- **NotebookLM Video Packs (Zero-Secret, Public-Safe):**

  - **[docs/notebooklm/README.md](docs/notebooklm/README.md)** — **Intro Video Pack (Round 2):** upload guide, Video Overview prompt, and 3 curated narrative sources introducing MyPAI as of Milestone 21.
  - **[docs/notebooklm/milestone21-catchup/README.md](docs/notebooklm/milestone21-catchup/README.md)** — **Milestone 21 Catch-Up / Delta Pack:** concise Principal review pack covering strictly what changed across Milestone 21.
