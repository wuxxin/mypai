# mypai — Private, Local-First Personal AI Assistant

**MyPAI** unifies:

- **LifeOS** (intent engineering & Digital Assistant)
- **Oh-My-Pi (`omp`)** (local agent harness)
- **Antigravity (`agy` / GUI)** (optional cloud coding harness, kernel-isolated from private LifeOS data)
- confined **local GPU/iGPU/CPU inference** (`:21080` router, Strata `:20080`, `Vulkan0` tiny/embed/FIM `:20081–:20083`, CPU `sherpa-onnx` STT `:20090` & `kokoro-onnx` TTS `:20095`)
- declarative sandboxing (`sandbox-ctl` v2 across 4 deny-by-default manifests)
- a deterministic **Principal Gateway** (`:22085`, PostgreSQL `:5432`, Svelte 5 Control Plane `:22085/ui`, GNOME Desktop + GSConnect, Signal JSON-RPC `:20888`)
- **Dagu `v2.31.1`** workflows (`:22080`, 7 queues, 20 DAGs)

**Status:** see [`docs/history.md`](docs/history.md), [`docs/todo.md`](docs/todo.md), and [`docs/phase14-design-spec.md`](docs/phase14-design-spec.md).

---

## Prerequisites & Install

- **OS & Packages:** Arch Linux / Manjaro / CachyOS (`git`, `python3`, `uv`, `bun`, `curl`, `jq`, `httpie`, GNU `make`, PostgreSQL 18 with `pgvector` + `pgroonga`, `signal-cli`, `xberg`, `llama-cpp`, `ggml-vulkan`, `python-onnxruntime`, `ffmpeg`).
- **Hardware:** AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU (or supported ROCm/Vulkan/CPU inference host).

### Option A — AUR Package (`mypai-git`)

`submodules/aur-packages/mypai-git/` installs `/usr/bin/*` (keeping user-scoped `omp`/`agy`/`claude`/`codex` wrappers in `~/.local/bin/`), `/usr/lib/python*/site-packages/mypai/`, and `/usr/share/mypai/*` (`manifests`, `config`, `skills`, `plugins`, `workflows`, `omp`, `gemini`, `omp-extensions`, prebuilt `web-dist`, `diff-renderer`, `wrappers`):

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

Clone and deploy local models + editable `~/.local/{bin,share/mypai}` overrides (which take deterministic precedence over `/usr/share/mypai`):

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

# 3. Optional GNOME GSConnect & opt-in Super+Shift+A hotkey
python3 -m mypai.desktop.gsconnect --check
./bin/mypai-hotkey-setup --install
```

For the complete **Fresh Install Workflow** — including LifeOS `v10.0.311.1` installation into `~/.claude` (`-> ~/.omp`) + `~/agent-private/lifeos`, mandatory v10 user-config invariants, modular overlay application, and Pulse Observability static export — see [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md#2-fresh-install-workflow-v1003111-phase-11).

For ongoing upgrades after repo edits, use the gateway-triggered `/system upgrade [target]` workflow (host preflight + `HIGH-RISK` approval) or re-run `sandbox-ctl install <name> --new-config-from .`.

---

## Installed Files Summary

`sandbox-ctl install` deploys a self-contained runtime with zero runtime repo-path lookups — see the full dual-mode (Dev-Repo vs. AUR `/usr/share/mypai`) table in [`docs/host-topology.md#installed-files-single-source-of-truth-map`](docs/host-topology.md#installed-files-single-source-of-truth-map):

| Target Path (Dev-Repo / User) | AUR System Path | Canonical Source | Purpose |
| :--- | :--- | :--- | :--- |
| `~/.local/bin/` | `/usr/bin/` *(except `omp`, `agy`, `claude`, `codex`)* | `bin/` | Launchers (`sandbox-ctl`, `omp-call`, `agy-call`, `llm-call`, `llm-judge`, `local-media`, `local-pim`), `claude-shim` → `~/.local/bin/claude`, `codex-shim` → `~/.local/bin/codex`, `board-stage`, `render-diff-html`, `lifeos-signal-harvest`, inference helpers (`local-router`, `strata-launcher`, `kokoro-ctl`, `sherpa-stt-ctl`, `local-download`, `strata-sleep-hook`), MCP servers (`*-mcp`), `principal-*`, `workflow-*`, `signal-ctl`, `mypai-*` |
| `~/.local/share/mypai/src/mypai/` | `/usr/lib/python*/site-packages/mypai/` | `src/mypai/` | Self-contained Python package (`cli`, `desktop`, `gateway`, `inference`, `mcp/peers/`, `omp_mesh.py`, `rpc`) |
| `~/.local/share/mypai/web-dist/` | `/usr/share/mypai/web-dist/` | `web/` | Compiled Svelte 5 + Tailwind v4 SPA served by `mypai-principal-gateway` (`:22085/ui`) |
| `~/.local/share/mypai/diff-renderer/` | `/usr/share/mypai/diff-renderer/` | `tools/diff-renderer/` | Offline pinned `Diff2HtmlUI` renderer (`diff2html` + `highlight.js`) |
| `~/.omp/agent/` & `~/.omp/LIFEOS` | `/usr/share/mypai/{omp/agent,omp-extensions}` | `omp/agent/`, `src/omp-extensions/`, `skills/`, `plugins/` | `omp` config, agents, commands, extensions, prompts, LifeOS overlay, `~/.claude -> .omp` symlink |
| `~/.gemini/config/` & `~/.gemini/antigravity/` | `/usr/share/mypai/gemini/` | `gemini/`, `skills/`, `plugins/` | Antigravity/Gemini config, `GEMINI.md`, `mcp_config.json` symlink |
| `~/.config/mypai/` | `/usr/share/mypai/config/` | `config/` (`gateway.yml`, `inference/`, `zed/`) | Principal Gateway runtime config, local-inference configs (`router.yml`, `strata.json`, `strata-hipblaslt.txt`), and `zed/settings.fim.json` |
| `~/.config/dagu/` | `/usr/share/mypai/workflows/dagu/` | `workflows/dagu/` | Dagu server config (`config.yaml`, `base.yaml`, 20 `dags/*.yaml`) |
| `~/.config/systemd/user/` & `~/.local/share/applications/` | `/usr/share/mypai/manifests/` | `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml` | Layered `mypai.{slice,target,timer}`, confined `local-inference.{slice,target}`, services, helpers & `.desktop` entries |

---

## Daily CLI & Systemd Cheatsheet

### Interactive, Ephemeral & Workflow CLIs

| Command | Purpose |
| :--- | :--- |
| `omp` / `lifeos` / `agy` | Thin interactive wrappers (`omp-call --local`, `omp-call --local --lifeos`, `agy-call`) |
| `omp-call --local\|--cloud [--lifeos] [--ephemeral] [--silent] [--workflow]` | Unified `omp` runner (rejects `--cloud --lifeos`; `--ephemeral` disables history/transcripts/routing and restricts MCPs to `local-tools`) |
| `agy-call [--ephemeral] [--silent] [--workflow]` | Unified headless `agy` runner inside `profiles.headless-agy` |
| `llm-call --local\|--cloud` / `llm-judge` / `local-media` | Stateless single-turn LLM wrapper, structured-JSON verdict helper (`nanbeige4.3-3b` `:20081`), and CLI counterpart to `local-tools-mcp` (`transcribe`, `dictate`, `briefing`, `speak`, `embed`, `image`, `extract`), emitting `CL-<uuidv7>` turn telemetry |
| `local-pim` | Strictly read-only local PIM CLI (`status`, `snapshot`, `cal`, `mail`, `contacts`, `sync`) inside `$LIFEOS_CWD/PIM/` |
| `codex` (`codex-shim`) / `claude` (`claude-shim`) | Fail-local compatibility shims backed by isolated `omp -p` (`MYPAI_ROUTER_CLIENT_ID=lifeos`) |
| `board-stage` / `lifeos-signal-harvest` | Work Board stage CLI (all 8 stage DAGs + `daily-digest` `list-ideas`) and nightly Gateway signal harvester (`lifeos-memory-consolidation`) |
| `principal-inform` / `principal-approval` / `principal-ask` / `principal-chat` | CLI clients for unified gateway informs (incl. `--voice-text`), approvals, structured asks, and terminal `principal-chat` REPL |
| `workflow-approval` / `workflow-inform` | Engine-neutral Dagu step wrappers (`workflow:` provenance, `dagu://` callback approvals, and informs) |

```bash
# Ephemeral local query (no transcripts/history, local-tools MCP only)
omp-call --local --ephemeral -p "Analyze kernel seccomp filters for bwrap nesting"

# Ephemeral LifeOS query (voice silenced automatically)
omp-call --local --lifeos --ephemeral -p "Summarize today's open commitments"

# Ephemeral cloud agy review
agy-call --ephemeral --output-format stream-json -p "Review this diff"
```

### Systemd & Health Checks

```bash
systemctl --user status mypai.target mypai-io.target mypai-core.target mypai-workflows.target local-inference.target
systemctl --user start mypai.target           # immediate start (bypasses 60s login timer)
systemctl --user restart mypai.target         # restart full 3-layer stack
systemctl --user restart mypai-gateway.service
strata-sleep-hook status                      # verify S3 sleep VRAM reclaim hook + drop-ins
signal-ctl test                               # verify Signal JSON-RPC (:20888), socket, accounts, gateway SSE
curl http://127.0.0.1:22085/health
curl http://127.0.0.1:21080/v1/models
```

> **Pulse caveat:** `pulse.ts` (`mypai-pulse.service`) ignores `SIGTERM`/`SIGINT` (manual restart requires confirming the old PID on `:31337` is gone).

### Signal 0-LLM Commands & Control Plane UI

- **Control Plane UI:** `http://127.0.0.1:22085/ui` (`🏠 MyPAI Control Plane (:22085)`) — authenticated Svelte 5 + Tailwind v4 SPA (`script-src 'self'`, `System | Light | Dark` theme switcher, 1-click HeaderBar active sessions/telemetry pill, vivid emerald running indicators, zero-polling SSE):
  - **5 Content-First Views:** `Attention` (prioritized triage + inline forms + Plan Preview), `Board` (Hybrid Work-Board + Validity Gate Calibration + sandboxed `Diff2HtmlUI` iframe), `Chat` (multi-surface SSE + 1-click Capture Screen + toggleable **Live Trace** tools/thinking sub-overlay + **Voice Mode** `WS /ui/voice/realtime` with Silero VAD, barge-in & Continue in Chat), `PIM` (strictly read-only Agenda + Inbox), and `Activity` (`Unread|All` informs + Audit drawer).
  - **Slide-Over System Drawer:** `Sessions` (`All|RPC|One-Offs`, `Flat|Call Tree`), `Inference`, `Processes`, `Devices` (GSConnect Quick Actions), and `System Ops` (`/dagu/` reverse proxy).
- **Signal slash commands:** `/board [promote|ok|ship|changes|park|resume]`, `/approve <handle|AP-ID> [note]`, `/deny <handle|AP-ID> [note]`, `/status`, `/workflow [list|<name> [params]]` (`/run`), `/abort` (`/stop`), `/close`, `/new`, `/queue <msg>`, `/dnd [on|off|30m|2h|status]`, `/approvals`, `/system restart <unit>`, `/system upgrade [target]`.

---

## Testing & CI

```bash
make all           # format + lint + typecheck + ts-typecheck + web-check + web-test + pytest + bridge-test
make test-pg       # isolated Postgres live_db tests against mypai_gateway_test
make ts-typecheck  # TypeScript compiler type checks (tsc --noEmit)
make web-check     # Svelte 5 svelte-check + Vite build check
make web-test      # Svelte 5 SPA Bun unit tests
make bridge-test   # hermetic OmpHooksBridge, PrincipalIoExtension & LoopGuard bun tests
make bridge-smoke  # live headless hook audit probe
make overlay-test  # LifeOS overlay suite against live tree
make docs          # strict MkDocs Material build (--strict, 0 warnings)
```

---

## Documentation

Build strictly with `make docs` (`mkdocs build --strict`, [`mkdocs.yml`](mkdocs.yml)) or read directly under `docs/`:

### Integration Architecture

- [`docs/index.md`](docs/index.md) — Platform overview, integration quickstart (AUR & dev-repo), and documentation map.
- [`docs/architecture.md`](docs/architecture.md) — Whole-system flow, design pillars, security boundary matrix, and kernel mount isolation.
- [`docs/diagrams.md`](docs/diagrams.md) — Mermaid schematics across sandbox layers, execution tiers, gateway routing, `OmpRpcProcess`, hybrid RRF, Svelte 5 SPA / PIM / Realtime Voice, and dual-mode packaging.
- [`docs/sandbox-manifests.md`](docs/sandbox-manifests.md) — `sandbox-ctl` v2 manifest schema (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`) and 4-manifest confinement matrix.
- [`docs/host-topology.md`](docs/host-topology.md) — Unified port map, VRAM/iGPU budget, GSConnect integration, and Installed-Files SSOT Map (dev-repo & AUR `/usr/share/mypai`).

### Subsystem Contracts

- [`docs/principal-gateway.md`](docs/principal-gateway.md) — `mypai-principal-gateway` (`:22085`), Attention Contract, Svelte 5 SPA, Hybrid Work-Board + Validity Gate, PIM split, Realtime Voice, and `/system` ops.
- [`docs/gateway-reference.md`](docs/gateway-reference.md) — Gateway HTTP/SSE/WS API reference (`chat_thinking_delta`, `chat_tool_status`, `active_runs`, `artifact_dir` containment), Postgres `001`–`013` schema, and GNOME/Signal formatting.
- [`docs/mcp-servers.md`](docs/mcp-servers.md) — `local-tools`, `peers`, `principal`, and `workflow` MCP servers and 4-tier `PEERS_ROLE` ladder.
- [`docs/services.md`](docs/services.md) — Layered systemd units, host bridges, KeePassXC secrets, and Dagu `v2.31.1` 7-queue / 20-DAG workflows.
- [`docs/execution-tiers.md`](docs/execution-tiers.md) — Tier A/B/C calling contract (`omp-call`, `agy-call`, `llm-call`, `local-media`, `board-stage`, `workflow-*`) and `X-Client-Id` telemetry.
- [`docs/sandbox-ctl.md`](docs/sandbox-ctl.md) — `sandbox-ctl` v2 engine reference, dual-mode `LAUNCHER_INSTALL_SOURCE` / `${LAUNCHER_BIN_DIR}` resolution, and KeePassXC BrowserServer secrets.
- [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md) — `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `claude-shim`, and 3-layer guards.
- [`docs/omp-runtime.md`](docs/omp-runtime.md) — MyPAI `omp` config layering, specialist subagents, shared skills/plugins, `omp_rpc` integration, Mnemopi memory, and `daemon.sock` mesh.
- [`docs/inference/index.md`](docs/inference/index.md) — Local Inference Stack ([`Router :21080`](docs/inference/router.md), [`Chat & Strata :20080`](docs/inference/chat-strata.md), [`iGPU Backends :20081–:20083`](docs/inference/igpu-backends.md), [`Voice & Audio :20090 / :20095`](docs/inference/voice-audio.md), [`Validity Gate Evals`](docs/inference/validity-gate-evals.md)).

### Operator Runbooks & Lifecycle

- [`docs/e2e-testing.md`](docs/e2e-testing.md) — Cumulative interactive Principal E2E battery (`Parts 0 → 14`).
- [`docs/core-upgrade-flow.md`](docs/core-upgrade-flow.md) — Core-technology update flow, `mypai-git` AUR PKGBUILD workflow, and Gateway `/v1/system/upgrade`.
- [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md) — LifeOS fresh install (`v10.0.311.1`), distribution upgrade, and SHA-256 overlay workflow.
- [`docs/phase-playbook.md`](docs/phase-playbook.md) — Reusable phase design doctrine, `/grill-me` → `M0` → `/swarm` lifecycle, and Tier 1/2 security gates.
- [`docs/history.md`](docs/history.md) — Condensed Phases 0–13 history and architectural decisions.
- [`docs/todo.md`](docs/todo.md) — Phase 14 closeout status and parked backlog.

### Archive

- [`docs/phase14-design-spec.md`](docs/phase14-design-spec.md) — Active Phase 14 locked specification.
- [`docs/archive/`](docs/archive/phase13-design-spec.md) — Archived Phase 8–13 specifications (`phase8-design-spec.md` through `phase13-design-spec.md`).
