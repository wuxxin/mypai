# mypai — Private, Local-First Personal AI Assistant

**MyPAI** unifies **LifeOS** (intent engineering & Digital Assistant), **Oh-My-Pi (`omp`)** (local-first agent harness), **Antigravity (`agy` / GUI)** (cloud coding harness), local GPU/iGPU inference (`local-router` `:21080`), declarative sandboxing (`sandbox-ctl` v2), a deterministic **Principal Gateway** (`:22085` + PostgreSQL `:5432` + GNOME Desktop + Signal), and the **Dagu** workflow engine (`:22080`) on bare-metal Arch/Manjaro Linux.

**Status:** **Phase 6 complete** (`M1`–`M4`, `M6`, `M7`; `M5` local-inference migration deferred to Phase 7) — see [`docs/history.md`](docs/history.md) and [`docs/todo.md`](docs/todo.md).

![MyPAI Control Plane](docs/assets/screenshots/control-plane.png)

---

## Architecture Overview

- **Local Inference (`submodules/agents-shared`, `:21080`):** OpenAI-compatible `local-router` frontending Strata chat/vision (`:20080`, `qwen3.8-flash-next`, strict `concurrency=1`), `Qwen3-Embedding-0.6B` (`:20082`), `whisper-server` STT (`:20090`), `kokoro-onnx` TTS (`:20095`), and on-demand `sd-server` imagegen (`:20100`).
- **3-Layer Sandbox, Mount Isolation & Systemd Split (`mypai.yml`, `signal.yml`, `syncthing.yml` + `sandbox-ctl` v2):** Declarative `schema_version: 2` manifests coordinate `mypai.target` (`mypai.timer` `OnActiveSec=60s` for KeePassXC unlock delay on login; manual `systemctl --user start mypai.target` is immediate) across `mypai-io.target` (`mypai-gateway`, `mypai-desktop-bridge`, `mypai-signal-cli`, `mypai-signal-rest-api` v0.102, `syncthing.service`), `mypai-core.target` (`mypai-pulse`, `mypai-dbus-secrets-proxy`), and `mypai-workflows.target` (`mypai-dagu` coordinator + `mypai-dagu-local` worker). `~/agent-private/lifeos` is kernel-excluded from `general.mounts` and mounted only into `profiles.local-lifeos`, `mypai-gateway`, `mypai-pulse`, and `mypai-dagu-local`. `desktop-bridge.sock` mounts only into `mypai-gateway`, and filtered `dbus-secrets.sock` (`org.freedesktop.Secret.*` only) mounts only into `mypai-dagu` and `profiles.headless-agy`.
- **4-Server Arch-Python Stdio MCP Spine (`src/mypai/mcp/`, `bin/`):**

  - **`local-tools` (`bin/local-tools-mcp`, `:21080` + `xberg`):** `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document`.
  - **`peers` (`bin/peers-mcp`, `daemon.sock` + `:22085` + `:22080`):** `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `spawn_peer` (`omp-rpc` / `lifeos-rpc` / `agy-acp`), `start_peer` (`session:<name>`), `abort_peer`, `stop_peer`, and `run_once`, enforcing the 4-tier monotonic `--role=limited|peer|coordinator|admin` (`PEERS_ROLE`) ladder.
  - **`principal` (`bin/principal-mcp`, `:22085`):** `principal_gateway_health`, `principal_notify`, `principal_ask_approval`, `principal_ask_question`, `principal_list_approvals`, `principal_start_conversation`, and `principal_react`, routing across GNOME Desktop and Signal.
  - **`workflow` (`bin/workflow-mcp`, `:22080/mcp`):** stdio-to-Streamable-HTTP bridge to Dagu's MCP server (`dagu_read`, `dagu_change`, `dagu_execute`).

- **Principal Gateway (`mypai-gateway.service`, `:22085`) & Desktop Bridge (`mypai-desktop-bridge`):** Configured via [`config/gateway.yml`](config/gateway.yml) (`~/.config/mypai/gateway.yml`), exposes channel-neutral `/v1/{notifications,approvals,asks,conversations}` routes, Track 2 presence/silent-hours routing, GNOME Shell 51.1 two-state notifications (`format_for_gnome()`), opt-in GTK4/Libadwaita dialogs, stateless one-shot `peer-controller` delegation (`0 MiB` idle RAM), gateway-native TTS (`voice_text`), inline vision with removable `👀` reactions, Syncthing `watchfiles` drop-folder ingestion (`~/device/inbox`), on-demand `principal-chat` (`pgvector` + `pgroonga` hybrid RRF recall), Signal SSE/REST (`bin/signal-ctl`), mandatory `HIGH-RISK` (`cc_both`) `/system {restart,upgrade}` workflows, and the read-only `:22085/ui` Control Plane dashboard.
- **Workflow Engine (`Dagu` v2.28.1, `:22080`) & LifeOS (`~/.omp/LIFEOS`):** `mypai-dagu` (`dagu start-all` + gRPC coordinator `127.0.0.1:50055`) and `mypai-dagu-local` (`lane=local,lifeos=true` worker) execute user and scheduled LifeOS DAGs (`workflows/dagu/dags/`) with `local`/`cloud` queues and `bin/workflow-{approval,notify}` helpers. `OmpHooksBridge.ts` and `PrincipalIoExtension.ts` wire LifeOS hooks and fail-closed principal I/O (`MYPAI_PRINCIPAL_ROUTING=0` disables routing under `--silent`, `--ephemeral`, and `--workflow`).

---

## Prerequisites & Install

- **OS & Packages:** Arch Linux / Manjaro / CachyOS (`git`, `python3`, `uv`, `bun`, `curl`, `jq`, `httpie`, GNU `make`, PostgreSQL 18 with `pgvector` + `pgroonga`, `signal-cli`, `xberg`).
- **Hardware:** AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU (or supported ROCm/Vulkan/CPU inference host).

Clone and deploy local inference + all three declarative `sandbox-ctl` v2 sandboxes:

```bash
git clone --recursive https://github.com/wuxxin/mypai.git
cd mypai

# 1. Local models & inference services (:21080)
./submodules/agents-shared/scripts/local-download.sh /data/public/machine-learning/models --all
./submodules/agents-shared/assistants/local-inference.sh install --new-config

# 2. Sandbox engine, sudoers, KeePassXC secrets & layered services
./submodules/agents-shared/scripts/sandbox-ctl scriptcopy
./submodules/agents-shared/scripts/sandbox-ctl system sandbox-sudo.rules install
./submodules/agents-shared/scripts/sandbox-ctl secret install
./submodules/agents-shared/scripts/sandbox-ctl install mypai --new-config-from .
./submodules/agents-shared/scripts/sandbox-ctl install signal --new-config-from .
./submodules/agents-shared/scripts/sandbox-ctl install syncthing --new-config-from .
```

For ongoing upgrades after repo edits, use the gateway-triggered `/system upgrade [target]` workflow (host preflight + `HIGH-RISK` approval) or re-run `sandbox-ctl install <name> --new-config-from .`.

---

## Installed Files Summary

`sandbox-ctl install` deploys a self-contained runtime with zero runtime repo-path lookups — see the full table in [`docs/host-topology.md#installed-files-single-source-of-truth-map`](docs/host-topology.md#installed-files-single-source-of-truth-map):

| Target Path | Canonical Source | Purpose |
| :--- | :--- | :--- |
| `~/.local/bin/` | `bin/` | Launchers (`omp-call`, `agy-call`, `omp`, `agy`, `lifeos`), `claude` shim, MCP servers (`*-mcp`), `principal-*`, `workflow-*`, `signal-ctl`, `mypai-{principal-gateway,desktop-bridge,dbus-secrets-proxy}`, `antigravity` wrapper |
| `~/.local/share/mypai/src/mypai/` | `src/mypai/` | Self-contained Python package (`cli`, `desktop`, `gateway`, `mcp`, `rpc`) |
| `~/.omp/agent/` & `~/.omp/LIFEOS` | `omp/agent/`, `skills/`, `plugins/` | `omp` config, agents, commands, extensions, prompts, LifeOS overlay, `~/.claude -> .omp` symlink |
| `~/.gemini/config/` & `~/.gemini/antigravity/` | `gemini/`, `skills/`, `plugins/` | Antigravity/Gemini config, `GEMINI.md`, `mcp_config.json` symlink |
| `~/.config/mypai/gateway.yml` | [`config/gateway.yml`](config/gateway.yml) | Principal Gateway presence, routing, Signal, Syncthing, UI & `sessions[]` config |
| `~/.config/dagu/` | `workflows/dagu/` | Dagu server config (`config.yaml`, `base.yaml`, `dags/*.yaml`) |
| `~/.config/systemd/user/` & `~/.local/share/applications/` | `mypai.yml`, `signal.yml`, `syncthing.yml` | Layered `mypai.{slice,target,timer}`, services, helpers & Antigravity `.desktop` entries |

---

## Daily CLI & Systemd Cheatsheet

### Interactive, Ephemeral & Workflow CLIs

| Command | Purpose |
| :--- | :--- |
| `omp` / `lifeos` / `agy` | Thin interactive wrappers (`omp-call --local`, `omp-call --local --lifeos`, `agy-call`) |
| `omp-call --local\|--cloud [--lifeos] [--ephemeral] [--silent] [--workflow]` | Unified `omp` runner (rejects `--cloud --lifeos`; `--ephemeral` disables history/transcripts/routing and restricts MCPs to `local-tools`) |
| `agy-call [--ephemeral] [--silent] [--workflow]` | Unified headless `agy` runner inside `profiles.headless-agy` |
| `principal-notify` / `principal-approval` / `principal-ask` | CLI clients for gateway notifications (incl. `--voice`), approvals, and interactive questions |
| `workflow-approval` / `workflow-notify` | Reusable Dagu step wrappers for `dagu://` callback approvals and notifications (incl. `--voice`) |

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
systemctl --user status mypai.target mypai-io.target mypai-core.target mypai-workflows.target
systemctl --user start mypai.target           # immediate start (bypasses 60s login timer)
systemctl --user restart mypai.target         # restart full 3-layer stack
systemctl --user restart mypai-gateway.service
signal-ctl test                               # verify Signal REST/auth, socket, RPC, gateway SSE
curl http://127.0.0.1:22085/health
curl http://127.0.0.1:21080/v1/models
```

> **Pulse caveat:** `pulse.ts` (`mypai-pulse.service`) ignores `SIGTERM`/`SIGINT` (manual restart requires confirming the old PID on `:31337` is gone).

### Signal 0-LLM Commands & Control Plane UI

- **Control Plane UI:** `http://127.0.0.1:22085/ui` (`🏠 MyPAI Control Plane (:22085)`) — read-only dashboard with Light/Dark/System theme toggle, presence ribbon, 4-bucket status (`🤖`, `🔔`, `🟡`, `❓`, `💬`), open/parked queues, `mypai.target` units, `mypai.slice` cgroup tree, and RPC telemetry.
- **Signal slash commands:** `/approve <n|AP-ID> [note]`, `/deny <n|AP-ID> [note]`, `/status`, `/workflow [list|<name> [params]]` (`/run`), `/abort` (`/stop`), `/close`, `/new`, `/queue <msg>`, `/dnd [on|off|30m|2h|status]`, `/park`, `/unpark`, `/approvals`, `/system restart <unit>`, `/system upgrade [target]`.

---

## Testing & CI

```bash
make all           # ruff format + ruff check + ty check + tsc --noEmit + pytest + OmpHooksBridge bun tests
make ts-typecheck  # TypeScript compiler type checks (tsc --noEmit)
make bridge-test   # hermetic OmpHooksBridge, PrincipalIoExtension & LoopGuard bun tests
make bridge-smoke  # live headless hook audit probe
make overlay-test  # LifeOS overlay suite against live tree
make docs          # build MkDocs Material site (build/docs/)
```

---

## Documentation

Build locally with `make docs` (MkDocs Material, [`mkdocs.yml`](mkdocs.yml)) or read directly under `docs/`:

- [`docs/index.md`](docs/index.md) — Documentation hub and quick navigation.
- [`docs/architecture.md`](docs/architecture.md) — Whole-system flow, design pillars, security boundary matrix, and component map.
- [`docs/diagrams.md`](docs/diagrams.md) — Focused Mermaid schematics across sandbox layers, gateway routing, RPC lifecycle, and workflows.
- [`docs/sandbox-manifests.md`](docs/sandbox-manifests.md) — `sandbox-ctl` v2 manifest schema (`mypai.yml`, `signal.yml`, `syncthing.yml`).
- [`docs/host-topology.md`](docs/host-topology.md) — Data-home contract, unified port map, VRAM allocation, scheduling, and Installed-Files Single Source of Truth map.
- [`docs/services.md`](docs/services.md) — Layered systemd units, host helpers, secrets, profiles, and Dagu workflows.
- [`docs/mcp-servers.md`](docs/mcp-servers.md) — `local-tools`, `peers`, `principal`, and `workflow` MCP servers and trust roles.
- [`docs/execution-tiers.md`](docs/execution-tiers.md) — Tier A/B/C calling contract (`omp-call`, `agy-call`, `workflow-*`) and invariants.
- [`docs/principal-gateway.md`](docs/principal-gateway.md) — `mypai-principal-gateway` (`:22085`), Track 2 routing, desktop/Signal UX, and `/system` ops.
- [`docs/gateway-reference.md`](docs/gateway-reference.md) — Gateway HTTP API, event schema, and GNOME/Signal formatting reference.
- [`docs/omp-runtime.md`](docs/omp-runtime.md) — `omp` runtime layering, specialist subagents, skills/commands, `omp_rpc` SDK, and Mnemopi memory.
- [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md) — `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `claude-shim.py`, and guards.
- [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md) — LifeOS payload upgrade procedure and SHA-256 overlay workflow.
- [`docs/e2e-testing.md`](docs/e2e-testing.md) — Full interactive E2E battery and cumulative regression gate.
- [`docs/a2ui-design-note.md`](docs/a2ui-design-note.md) — Reserved Phase 7 A2UI interactive surface specification.
- [`docs/history.md`](docs/history.md) — Condensed Phases 0–6 history and key decisions.
- [`docs/todo.md`](docs/todo.md) — Phase 7 backlog and MkDocs/Zensical notes.
