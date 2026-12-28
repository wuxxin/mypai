# mypai — Private, Local-First Personal AI Assistant

**MyPAI** unifies **LifeOS** (intent engineering & Digital Assistant), **Oh-My-Pi (`omp`)** (local agent harness), **Antigravity (`agy` / GUI)** (optional cloud coding harness, kernel-isolated from private LifeOS data), confined **local GPU/iGPU/CPU inference** (`local-router` `:21080`), declarative **sandboxing (`sandbox-ctl` v2)**, the deterministic **Principal Gateway (`:22085`)**, and **Dagu `v2.31.1`** workflows (`:22080`, 7 queues, 23 DAGs).

```mermaid
flowchart LR
    U["Principal Surfaces (Signal, WebUI, TTY, GNOME)"]
    GW["Principal Gateway (:22085)"]
    INF["Local Inference (:21080)"]
    DAG["Dagu Workflows (:22080)"]
    LIFE["LifeOS + omp (Local Private)"]
    CLD["Antigravity / agy (Cloud Isolated)"]

    U <--> GW
    GW <--> LIFE
    GW <--> DAG
    GW --> INF
    LIFE --> INF
    DAG --> LIFE
    DAG --> CLD
    CLD -. "peers-mcp only" .-> LIFE
```

---

## Quickstart

### Prerequisites

- **OS & Packages:** Arch Linux / Manjaro / CachyOS (`git`, `python3`, `uv`, `bun`, `curl`, `jq`, `httpie`, GNU `make`, PostgreSQL 18 with `pgvector` + `pgroonga`, `signal-cli`, `xberg`, `llama-cpp`, `ggml-vulkan`, `python-onnxruntime`, `ffmpeg`, `himalaya` v2.2.1, `pimsync`, `khal`, `khard`).
- **Hardware:** AMD RX 7900 XTX 24 GiB dGPU (`gfx1100`) + Radeon iGPU (`Vulkan0`) + host RAM (or compatible ROCm/Vulkan/CPU host).

### Option A — AUR Package (`mypai-git`)

`submodules/aur-packages/mypai-git/` installs binaries to `/usr/bin/*` (keeping user-scoped `omp`/`agy`/`claude`/`codex` wrappers in `~/.local/bin/`), the Python package to `/usr/lib/python*/site-packages/mypai/`, and assets to `/usr/share/mypai/`:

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

# 3. Optional GNOME GSConnect check & fallback QWERTZ hotkeys
python3 -m mypai.desktop.gsconnect --check
./bin/mypai-hotkey-setup --install
```

After initial install, initialize read-only PIM templates with `local-pim init-templates` and verify with `local-pim doctor`. For LifeOS installation and overlay verification, see [Runtime & LifeOS](docs/runtime-and-lifeos.md).

For ongoing upgrades after repo edits, trigger `/system upgrade [target]` (or `gateway_system_upgrade` via `principal-mcp`) so host preflight + `HIGH-RISK` Principal approval runs `sandbox-ctl scriptcopy` → `sandbox-ctl install` → restart automatically.

---

## Daily CLI & Health Cheatsheet

| Command | Purpose |
| :--- | :--- |
| `omp` / `lifeos` / `agy` | Thin interactive wrappers (`omp-call --local`, `omp-call --local --lifeos`, `agy-call`) |
| `principal-chat` | Streaming SSE TTY client attached to durable `session:principal-chat` (`/` tab-completion, `--once`, `--history N`, `--attach`, `--no-stream`) |
| `principal-inform` / `principal-approval` / `principal-ask` | Unified Gateway I/O CLIs (`--from-dagu --step NAME` for Dagu provenance) |
| `local-pim [doctor\|init-templates\|status\|sync\|snapshot\|cal\|mail\|contacts\|recap]` | Strictly read-only local PIM CLI inside `$LIFEOS_CWD/PIM/` |
| `omp-call --local\|--cloud [--lifeos] [--ephemeral] [--workflow]` | Unified `omp` runner (rejects `--cloud --lifeos`; `--ephemeral` limits MCP to `local-tools`) |
| `agy-call [--probe] [--ephemeral] [--workflow]` | Unified headless `agy` runner inside `profiles.headless-agy` (`AGY_EPHEMERAL=1`) |
| `llm-call --local\|--cloud [--json-schema]` / `local-media` | Stateless single-turn LLM wrapper and local STT/TTS/embed/image/`xberg` CLI |
| `board-stage` / `render-diff-html` / `lifeos-signal-harvest` | Work Board stage CLI, offline `Diff2HtmlUI` renderer, nightly signal harvester |
| `mypai-attention` / `mypai-capture` / `mypai-hotkey-setup` | GTK4 Quick-Attention Queue, portal screen capture, fallback QWERTZ shortcuts |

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
make all           # format + lint + typecheck + ts-typecheck + web-check + web-test + pytest + bridge-test
make test-pg       # isolated Postgres live_db tests against mypai_gateway_test
make web-build     # build Svelte 5 SPA into ~/.local/share/mypai/web-dist/
make bridge-test   # hermetic OmpHooksBridge, PrincipalIoExtension & LoopGuard bun tests
make bridge-smoke  # live headless hook audit probe
make docs          # Mermaid <= 9-block CI gate + strict MkDocs build (--strict, 0 warnings)
```

---

## Documentation Map

- **[docs/index.md](docs/index.md)** — Platform overview, install quickstart, and site map.
- **[docs/user-guide.md](docs/user-guide.md)** — Daily user guide: WebUI (`#/attention`, `#/board`, `#/chat` fullscreen, `#/pim`, `#/sessions`), Signal & TTY chat, unified `/` commands, steering, voice & dictation, `(Bio)-Feedback`.
- **[docs/architecture.md](docs/architecture.md)** — Whole-system design pillars, security boundary matrix, local-vs-cloud firewall, and compact Mermaid schematics (`<= 9` blocks each).
- **[docs/gateway-and-board.md](docs/gateway-and-board.md)** — Principal Gateway (`:22085`), `DecisionEngine`, `HitlBridge`, unified slash commands, `POST /ui/sessions/steer`, telemetry & SSOT `config/pricing.yml`, Work Board, HTTP/SSE/WS API, Postgres `001`–`016` schema, and GNOME/Signal formatting.
- **[docs/mcp-and-tiers.md](docs/mcp-and-tiers.md)** — 4-server MCP spine (`principal`, `peers`, `workflow`, `local-tools`), 4-tier `PEERS_ROLE` ladder, hardened schemas, Tier A/B/C execution contract, and `X-Client-Id` telemetry.
- **[docs/inference.md](docs/inference.md)** — Local Inference Stack (`local-router` `:21080`, Strata `:20080`, iGPU `:20081–:20083`, CPU voice `:20090/:20095`, VRAM budget, SSOT `config/pricing.yml`).
- **[docs/runtime-and-lifeos.md](docs/runtime-and-lifeos.md)** — `omp` runtime, extensions (`OmpHooksBridge.ts`, `PrincipalIoExtension.ts`), hook call-tree parentage, LifeOS overlay & upgrade runbook.
- **[docs/sandbox-and-topology.md](docs/sandbox-and-topology.md)** — `sandbox-ctl` v2 engine, 4 manifests, systemd 3-layer split, Dagu 7-queue / 23-DAG workflows, host ports, upgrade flow & [Installed-Files SSOT Map](docs/sandbox-and-topology.md#installed-files-single-source-of-truth-map).
- **[docs/operations.md](docs/operations.md)** — Live E2E cumulative regression battery (`Phases 0 → 20`), PIM activation/doctor guide, and troubleshooting runbook.
- **[docs/core-technologies.md](docs/core-technologies.md)** — Master index of pinned core technology versions, ABI/major-version holds, and current/next unlocked capabilities (linking to canonical status subfiles).
- **[docs/naming-and-contracts.md](docs/naming-and-contracts.md)** — Authoritative SSOT contract table (units, binaries, MCP roster, HTTP parity, logical model aliases, env vars).
- **[docs/phase-playbook.md](docs/phase-playbook.md)** — Reusable `/grill-me` → `M0` → `/swarm` phase lifecycle.
- **[docs/history.md](docs/history.md)** / **[docs/todo.md](docs/todo.md)** — Build record & post-Phase 20 backlog.
- **[docs/notebooklm/README.md](docs/notebooklm/README.md)** — Ready-to-use Google NotebookLM intro video pack (upload guide, Video Overview prompt, 3 curated zero-secret source docs).
