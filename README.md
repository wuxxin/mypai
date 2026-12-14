# mypai — Private, Local-First Personal AI Assistant

**MyPAI** unifies **LifeOS** (intent engineering & Digital Assistant), **Oh-My-Pi (`omp`)** (local-first agent harness), **Antigravity (`agy` / GUI)** (cloud coding harness), local GPU/iGPU inference (`local-router` `:21080`), declarative sandboxing (`sandbox-ctl`), a deterministic **Principal Gateway** (`:22085` + PostgreSQL `:5432` + Signal), and the **Dagu** workflow engine (`:22080`) on bare-metal Arch/Manjaro Linux.

---

## Architecture Overview

- **Local Inference (`submodules/agents-shared`, `:21080`):** OpenAI-compatible `local-router` frontending Strata chat/vision (`:20080`, `qwen3.8-flash-next`, strict `concurrency=1`), `Qwen3-Embedding-0.6B` (`:20082`), `whisper-server` STT (`:20090`), `kokoro-onnx` TTS (`:20095`), and on-demand `sd-server` imagegen (`:20100`).
- **3-Layer Sandbox, Systemd Split & Helpers (`mypai.yml`, `signal.yml`, `syncthing.yml` + `sandbox-ctl` v2):** Declarative `schema_version: 2` configs coordinate `mypai.target` (with `mypai.timer` `OnActiveSec=60s` for KeePassXC unlock delay on login, while manual `systemctl --user start mypai.target` starts immediately) across `mypai-io.target` (`mypai-gateway`, `mypai-desktop-bridge`, `mypai-signal-cli`, `mypai-signal-rest-api` v0.102, `syncthing.service`), `mypai-core.target` (`mypai-pulse`, `mypai-dbus-secrets-proxy`), and `mypai-workflows.target` (`mypai-dagu`), plus unified sandbox-aware CLIs (`omp-call`, `agy-call`), thin outer wrappers (`omp`, `agy`, `lifeos`), `antigravity`, and profiles (`antigravity-gui`, `headless-agy`, `local-lifeos`). `hooks.host_install` / `hooks.host_uninstall` and `hooks.install` / `hooks.uninstall` deploy a self-contained runtime (`~/.local/share/mypai/src` + host binaries/helpers in `~/.local/bin/`). `desktop-bridge.sock` mounts only into `mypai-gateway`, and filtered `dbus-secrets.sock` (`org.freedesktop.Secret.*` only) mounts only into `mypai-dagu` and `profiles.headless-agy`.
- **4-Server Arch-Python Stdio MCP Spine (`src/mypai/mcp/`, `bin/`, `mcpServers` keys `local-tools`, `peers`, `principal`, `workflow`):**

  - **`local-tools` (`bin/local-tools-mcp`, `:21080`):** `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`.
  - **`peers` (`bin/peers-mcp`, `daemon.sock` + `:22085` + `:22080`):** `peers_policy`, `list_peers` (async probes returning a flat `ps`-like `agents[]` list with `caller` metadata, lowercase `status`, and per-agent role-computed `actions[]` across `omp-terminal`, `lifeos-terminal`, `omp-rpc`, `lifeos-rpc`, `agy-acp`, `gateway-session`, `workflow-llm`, `pulse`, and `antigravity-gui`), `send_peer`, `read_inbox`, `spawn_peer` (`omp-rpc` / `lifeos-rpc` / `agy-acp`), `start_peer` (`session:<name>`), `abort_peer`, `stop_peer`, and `run_once`, with eager `antigravity-bridge` mesh connect on startup. Enforces `--role=limited|normal|coordinator|admin` / `PEERS_ROLE` and `--scope=sanitized|local` (`~/agent-shared` open; `~/agent-private/lifeos` gated).
  - **`principal` (`bin/principal-mcp`, `:22085`, 7 tools):** `principal_gateway_health`, `principal_notify`, `principal_ask_approval`, `principal_ask_question`, `principal_list_approvals`, `principal_start_conversation`, and `principal_react` (defaulting `source` from `MYPAI_PRINCIPAL_SOURCE`), routing across GNOME Desktop and Signal via `mypai-principal-gateway`.
  - **`workflow` (`bin/workflow-mcp`, `:22080/mcp`):** stdio-to-Streamable-HTTP bridge to Dagu's built-in MCP server (`dagu_read`, `dagu_change`, `dagu_execute`).

- **Principal Gateway (`mypai-gateway.service`, `:22085`) & Desktop Bridge (`mypai-desktop-bridge`):** `mypai-principal-gateway` runs in `mypai-io.slice` alongside `mypai-signal-cli` (`:20888`), `mypai-signal-rest-api` (`:20889`, managed via `bin/signal-ctl` + `signal.yml`), `syncthing.service`, and `mypai-desktop-bridge` (`$XDG_RUNTIME_DIR/mypai/desktop-bridge.sock`, also serving `GET /v1/mypai` and `GET /v1/proc`). Configured via [`config/gateway.yml`](config/gateway.yml) (`~/.config/mypai/gateway.yml`), it handles Signal SSE (`Last-Event-ID` resume + clean-EOF backoff) & REST (`remote_delete` poll cleanup, multi-select `👍`/`👎`, `/v1/accounts` auto-discovery), strict `SIGNAL_OWNER_UUID` allowlist, Track 2 presence/silent-hours (incl. opt-in `mobile_burst_dnd`) & `HIGH-RISK` CC routing, GNOME Mutter/ScreenSaver/DND sensing + persistent `python-dbus-fast` notifications + opt-in GTK4/Libadwaita dialogs (`mypai.desktop.dialog`), 30s fail-safe `approver:` delegation (`peer-controller`), `PARKED` paused-TTL queue + `async_follow_up`, deferred notification digest (`004_routing_parked_deferred.sql`), Whisper STT, Syncthing `watchfiles` drop-folder ingestion (`~/device/inbox`, 4s debounce, >5-file storm cap), `omp` `formDialog` (`extension_ui_request`) bridging (`form_bridge.py`), shared attachment staging (`~/agent-shared/inbox/signal/`), generic `sessions[]` (`NamedSessionManager` + `omp/agent/{principal-chat,peer-controller}.yml` + externalized `omp/agent/prompts/{principal-chat,session-summary}.md`), on-demand `principal-chat` (`0 MiB` when `idle`, `pgvector` + `pgroonga` hybrid RRF recall, direct-final-reply contract), and the `🏠 MyPAI Control Plane (:22085)` read-only Web UI (`/ui`, `/v1/overview`, `/v1/mypai`, `/v1/proc`).
- **Workflow Engine (`Dagu` v2.28.1, `mypai-dagu.service`, `:22080`):** Source-built Arch package running in `mypai-workflows.slice` (`CPUWeight=50`, `MemoryHigh=4G`, `MemoryMax=8G`). Runs user and scheduled LifeOS DAGs from `workflows/dagu/dags/` (`multimodal-ingest`, `hybrid-coding`, `daily-digest`, `lifeos-vigil-tick`, `lifeos-cost-aggregation`, `lifeos-memory-consolidation`, `lifeos-state-log-pruning` via `bin/lifeos-state-prune`, `lifeos-proposal-gc`) with shared `workflows/dagu/base.yaml` consts, `local` (`max_concurrency: 1`) and `cloud` (`max_concurrency: 2`) queues, bidirectional Signal/Desktop/Web UI `approval:` gates, Tier B `omp-call --workflow` / `agy-call --workflow` step runners, and reusable `bin/workflow-{approval,notify}` helpers.
- **LifeOS Integration (`~/.omp/LIFEOS` via `~/.claude` symlink):** Private data repo in `~/agent-private/lifeos` (`USER/`, `MEMORY/`, `TELOS.md`), `OmpHooksBridge.ts` + `PrincipalIoExtension.ts` (split principal I/O routing: TTY = notifications only; non-interactive/RPC = notifications + approvals + `ask`; disabled via `MYPAI_PRINCIPAL_ROUTING=0` under `--silent` / `--ephemeral` / `--workflow`), and `bin/claude-shim.py` keeping headless LifeOS micro-calls strictly local.
- **Phase 5 Status:** All five milestones (`M1`–`M5`) are complete and verified live — see [`docs/history.md`](docs/history.md). Post-Phase-5 cleanup (legacy migration shim removal after soak and interactive `~/agent-private/lifeos` git cleanup) is tracked in [`docs/todo.md`](docs/todo.md).

---

## Repository Layout

| Path | Role |
| :--- | :--- |
| [`mypai.yml`](mypai.yml) | Declarative `sandbox-ctl` v2 config (`slices`, `targets`, `helpers`, `services`, `profiles.antigravity-gui` / `headless-agy`, `hooks`, `wrapper`, `desktop`). |
| [`signal.yml`](signal.yml) | Declarative `sandbox-ctl` v2 config for Signal units (`mypai-signal-cli` `:20888` + `mypai-signal-rest-api` v0.102 `:20889`, `SC_ACCOUNT` & `AUTH_TOKEN` from KeePassXC), paired with thin host wrapper `bin/signal-ctl`. |
| [`syncthing.yml`](syncthing.yml) | Declarative `sandbox-ctl` v2 config replacing `syncthing-ctl` (`syncthing.service` in `mypai-io.slice`). |
| [`config/gateway.yml`](config/gateway.yml) | Canonical gateway runtime config (`presence`, `routing`, `signal`, `syncthing`, `ui`, generic `sessions[]`), deployed to `~/.config/mypai/gateway.yml`. |
| `omp/agent/` | Canonical `omp` profile (`config.yml`, `lifeos-config.yml`, `principal-chat.yml`, `peer-controller.yml`, `WATCHDOG.{yml,md}`, `models.yml`, `lsp.json`, `mcp.json`, `agents/`, `commands/`, `extensions/` incl. `OmpHooksBridge.ts` & `PrincipalIoExtension.ts`, `memorybanks/`, `prompts/`, per-harness `skills/` & `plugins/`). |
| `gemini/` | Canonical Antigravity/Gemini profile (`config/config.json`, `config/mcp_config.json`, `GEMINI.md`, per-harness `skills/` & `plugins/`). |
| `skills/`, `plugins/` | Shared skills and plugin bundles deployed to both `~/.omp/agent/` and `~/.gemini/config/`. |
| `bin/`, `src/mypai/` | Entrypoints (`omp-call`, `agy-call`, thin outer wrappers `omp` / `agy` / `lifeos`, `claude-shim.py`, `lifeos-state-prune`, `signal-ctl`, `local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`, `principal-{notify,approval,ask}`, `workflow-{approval,notify}`, `mypai-principal-gateway`, `mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`, `membank-ctl`) and Python CLI/gateway/desktop/MCP/maintenance/RPC (`src/mypai/{cli,gateway,desktop,mcp,rpc}/`) packages deployed to `~/.local/share/mypai/src/mypai`. |
| `workflows/dagu/` | Canonical Dagu server config (`config.yaml`, `base.yaml`, `local`/`cloud` queues) and starter DAGs (`dags/*.yaml`) synced to `~/.config/dagu/`. |
| `src/omp-lifeos-overlay/` | Shadow copies + `MANIFEST.md` of host-owned LifeOS source edits. |
| `submodules/agents-shared` | Local inference stack (`local-router` `:21080`) and Python `sandbox-ctl`. |
| `submodules/aur-packages` | Custom Arch PKGBUILDs (`oh-my-pi-git`, `dagu`, etc.). |
| `docs/` | Architecture, MCP servers, services, topology, gateway spec, runtime docs, E2E testing, history, and Mermaid schematics. |

---

## Setup & Profile Sync

### Prerequisites

- **OS:** Arch Linux / Manjaro / CachyOS (`git`, `python3`, `uv`, `bun`, `curl`, `jq`, `httpie`, GNU `make`, PostgreSQL 18 with `pgvector` + `pgroonga`, `signal-cli`).
- **Hardware:** AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU (or supported ROCm/Vulkan/CPU inference host).

### Clone, Provision Inference & Install Sandbox

```bash
git clone --recursive https://github.com/wuxxin/mypai.git
cd mypai

# Download local models and install local-inference services (:21080)
./submodules/agents-shared/scripts/local-download.sh /data/public/machine-learning/models --all
./submodules/agents-shared/assistants/local-inference.sh install --new-config
curl http://127.0.0.1:21080/v1/models

# Install sandbox-ctl, KeePassXC secrets, and the 3 declarative v2 sandboxes
./submodules/agents-shared/scripts/sandbox-ctl scriptcopy
./submodules/agents-shared/scripts/sandbox-ctl system sandbox-sudo.rules install
./submodules/agents-shared/scripts/sandbox-ctl secret install
./submodules/agents-shared/scripts/sandbox-ctl install mypai --new-config-from .
./submodules/agents-shared/scripts/sandbox-ctl install signal --new-config-from .
./submodules/agents-shared/scripts/sandbox-ctl install syncthing --new-config-from .
```

`sandbox-ctl install <name> --new-config-from .` installs the layered `mypai-{io,core,workflows}.target` units and runs `mypai.yml`'s `hooks.host_install` (on the host) and `hooks.install` (inside the sandbox) for self-contained deployment with zero runtime repo-path lookups (while `hooks.host_uninstall` / `hooks.uninstall` clean up `~/.local/bin/` and `~/.local/share/mypai/src`):

- `~/.local/share/mypai/src/mypai` (`src/mypai/` Python package) and `~/.local/bin/` wrappers, CLIs (`omp-call`, `agy-call`, `omp`, `agy`, `lifeos`, `workflow-{approval,notify}`), host helpers (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`, `signal-ctl`), and MCP servers,
- `~/.omp/agent/` and `~/.gemini/config/` (plus shared `skills/` and `plugins/`),
- `~/.config/dagu/` (`workflows/dagu/`) and `~/.config/mypai/gateway.yml` (`config/gateway.yml`).

*(Note: LifeOS vendor payloads under `~/.omp/LIFEOS` are verified against `src/omp-lifeos-overlay/canonical-manifest.sha256.json` at `v8.761.0` via `tools/lifeos-{diff,overlay}.ts` — see [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md).)*

---

## Daily Operations

### Interactive Harnesses & Persistent Services

- **`omp-call`, `agy-call` & thin outer wrappers (`omp`, `agy`, `lifeos`):** `bin/omp-call --local|--cloud [--lifeos] [--ephemeral] [--silent] [--workflow] [--rpc|--rpc-ui]` and `bin/agy-call [--ephemeral] [--silent] [--workflow]` dispatch into the `mypai` sandbox (`--profile local-lifeos` for `--lifeos`, rejecting `--cloud --lifeos`; `--profile headless-agy` for `agy-call`), fail closed on missing mounts/configs, and auto-export `MYPAI_CALLER_{SOURCE,TYPE,LLM}` (`<pid>/<harness>`, `workflow|interactive-terminal|headless-harness`, `local|cloud`). Thin outer wrappers `bin/omp` (`omp-call --local`), `bin/lifeos` (`omp-call --local --lifeos`), and `bin/agy` (`agy-call`) provide normal interactive entrypoints (`OMP_VOICE=0` or `--quiet` disables voice; supports `--cwd`, `--rpc`, `--rpc-ui`, `--name`, `--session-id`, `--peers-role`, `--config-overlay`).
- **`antigravity`:** Launched inside the `mypai` sandbox via `~/.local/bin/antigravity` (`--profile antigravity-gui`). Use `agy-call` (or `sandbox-ctl run --profile headless-agy mypai ...`) when headless `agy` needs filtered `org.freedesktop.Secret.*` access via `mypai-dbus-secrets-proxy`.
- **`mypai.target` & layered targets (`mypai-io`, `mypai-core`, `mypai-workflows`):** On login, `mypai.timer` (`OnActiveSec=60s`) delays startup so KeePassXC unlocks first; manual `systemctl --user start mypai.target` starts immediately:

```bash
systemctl --user status mypai.target mypai-io.target mypai-core.target mypai-workflows.target
systemctl --user start mypai.target
systemctl --user restart mypai.target          # restart full 3-layer stack
systemctl --user restart mypai-gateway.service # restart gateway only
signal-ctl test                                # verify Signal REST/auth, socket, RPC, gateway SSE
curl http://127.0.0.1:22085/health
```

> **Pulse caveat:** `pulse.ts` (`mypai-pulse.service`) ignores `SIGTERM`/`SIGINT` (manual restart requires confirming the old PID on `:31337` is gone).

### Principal Gateway, Desktop Bridge, Control Plane UI & Signal Chat (`:22085`)

- **Gateway config (`config/gateway.yml` → `~/.config/mypai/gateway.yml`):** Single explicit source of truth for `presence`, `routing`, `signal`, `syncthing`, `ui`, and generic `sessions[]` (`principal-chat` with `omp/agent/principal-chat.yml` curated on-demand skills overlay `skills.enabled: true`, `enableSkillCommands: false`, `includeSkills: [...]` + `omp/agent/prompts/principal-chat.md` direct-final-reply contract placing the final answer last after any LifeOS assistant/Noben `🔵` line while reserving `principal_notify` for structured cards/spoilers/out-of-band notices; `omp/agent/prompts/session-summary.md` for idle/close summaries; and `peer-controller` with `omp/agent/peer-controller.yml` skills-off overlay and 30s fail-safe SLA).
- **GNOME Desktop Bridge (`mypai-desktop-bridge`) & Secrets Proxy (`mypai-dbus-secrets-proxy`):** `mypai-desktop-bridge` (`$XDG_RUNTIME_DIR/mypai/desktop-bridge.sock`, zero keyring access) provides live GNOME Mutter/ScreenSaver/DND presence, persistent `python-dbus-fast` `Urgency.CRITICAL` notifications with `Approve`/`Deny`/`Details…` and quick-pick actions, opt-in GTK4/Libadwaita dialogs (`mypai.desktop.dialog`), `GET /v1/mypai` (`mypai.target` units/timers/slices) and `GET /v1/proc` (`mypai.slice` cgroup process tree), and bidirectional Signal fallback/auto-close (`POST /v1/polls/{poll_id}/answer`, `POST /v1/desktop/dismissed`). `mypai-dbus-secrets-proxy` exposes filtered `org.freedesktop.Secret.*` D-Bus access strictly to `mypai-dagu` and `profiles.headless-agy`.
- **Control Plane Web UI (`http://127.0.0.1:22085/ui` — `🏠 MyPAI Control Plane (:22085)`):** Zero-build-step read-only dashboard (backed by `GET /ui/overview` and Bearer-authenticated `GET /v1/overview`, `/v1/mypai`, and `/v1/proc`) with a Light/Dark/System theme toggle (defaulting to System `prefers-color-scheme`), daemon health & presence ribbon, unified agents/sessions, open/parked approvals & questions, `mypai.target` services/timers & `mypai.slice` cgroup process tree, deferred digest, routing activity, and RPC turn telemetry.
- **Authenticated vs. minimal probes:** `GET /health` is unauthenticated and minimal (`{ok, db, channel, sse_connected, chat_state}`); `/v1/notify`, `/v1/reactions`, `/v1/approvals*`, `/v1/polls*`, `/v1/asks`, `/v1/presence*`, `/v1/park`, `/v1/unpark`, `/v1/deferred`, `/v1/overview`, `/v1/mypai`, `/v1/proc`, `/v1/conversations/start`, and `/v1/sessions*` require `Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN`.
- **Signal commands (0-LLM fast paths):** `/approve <n|AP-ID> [note]`, `/deny <n|AP-ID> [note]`, `/status`, `/workflow [list|<name> [params]]` (alias `/run`), `/abort` (`/stop`), `/close`, `/new`, `/queue <msg>`, `/dnd [on|off|30m|2h|status]`, `/park`, `/unpark`, `/approvals`.
- **Signal UX conventions:** Keep executive summaries above Signal's ≈750–800-char (~18-line) "Weiterlesen" fold, wrap verbose logs in `||spoiler||` (`--spoiler` or `<details>`), and use `http://127.0.0.1:<port>/...` links (Signal Desktop skips `localhost` linkification).

### Dagu Workflows (`:22080`) & MCP Spine

- **Canonical DAGs (`workflows/dagu/dags/`) & helpers (`bin/workflow-*`):** `multimodal-ingest` (`queue: local`), `hybrid-coding` (`queue: local` + bidirectional `approval:` gate + `agy-call --workflow` + `omp-call --local --workflow`), `daily-digest` (`0 8 * * *` via `omp-call --local --lifeos --workflow`), and scheduled LifeOS jobs (`lifeos-vigil-tick`, `lifeos-cost-aggregation`, `lifeos-memory-consolidation`, `lifeos-state-log-pruning` via `bin/lifeos-state-prune`, `lifeos-proposal-gc`). Reusable wrappers (`bin/workflow-approval`, `bin/workflow-notify`) plus `--workflow` on `omp-call` / `agy-call` eliminate `jq` and `dagu://` callback boilerplate across DAG steps and export `MYPAI_CALLER_{SOURCE,TYPE}`.
- **Cross-harness MCPs:** Both `omp/agent/mcp.json` and `gemini/config/mcp_config.json` register `mcpServers` keys `local-tools`, `peers`, `principal`, and `workflow` using bare `PATH` binaries (`local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`). `omp/agent/mcp.json` passes `["--scope=local"]` to `peers-mcp` (so `PEERS_ROLE` takes effect cleanly); `gemini/config/mcp_config.json` passes `["--role=admin", "--scope=local", "--title=antigravity-bridge"]` during Phase 5 recanonicalization.

### Ephemeral & Workflow Execution (Tier B via `omp-call` / `agy-call`)

Use `omp-call --local --ephemeral` (or `--lifeos --ephemeral`) and `agy-call --ephemeral` for one-shot tasks (or `--workflow` in Dagu steps) without shell history, prompt history, session transcripts, principal routing (`MYPAI_PRINCIPAL_ROUTING=0`), or recursive MCP calls:

```bash
# Ephemeral coding / research query (memory off, --only-mcp=local-tools)
 omp-call --local --ephemeral -p "Analyze kernel seccomp filters for bwrap nesting"

# Ephemeral LifeOS query (voice automatically silenced via OMP_EPHEMERAL=1)
 omp-call --local --lifeos --ephemeral -p "Summarize today's open commitments"

# Ephemeral cloud agy run (AGY_EPHEMERAL=1 blocks workflow/peers/principal MCPs)
 agy-call --ephemeral --output-format stream-json -p "Review this diff"
```

*(Leading space avoids recording the command in shell history when `HISTCONTROL=ignorespace` is active; wrappers also export `HISTFILE=/dev/null`.)*

### Long-Term Memory

- **Coding `omp` sessions:** Built-in **Mnemopi** (`memory.backend: mnemopi` in `omp/agent/config.yml`, backed by `qwen3-embedding` via `:21080`). Hindsight (`:28888`, `bin/membank-ctl`) is retired as an inactive fallback.
- **LifeOS sessions:** Uses `~/agent-private/lifeos/USER/MEMORY` (`omp/agent/lifeos-config.yml` disables Mnemopi auto-recall/retain and sets `memory.backend: off`, while enabling `advisor.enabled: true` for `~/.omp/agent/WATCHDOG.{yml,md}` and `skills.customDirectories: ["~/.omp/skills"]`), while Signal `principal-chat` layers PostgreSQL `pgvector` + `pgroonga` hybrid RRF recall and warm-session summaries on top.

---

## Specialist Roster, Skills, Plugins & Commands

### Specialist Subagents (`omp/agent/agents/`)

| Agent | Role | Primary Scope |
| :--- | :--- | :--- |
| **`@orchestrator`** | Main Coordinator | Epic planning (`propose`), subagent delegation, diff verification (symlinked to `APPEND_SYSTEM.md`). |
| **`@scout`** | Codebase Mapper | Fast read-only symbol discovery, AST queries (`ast_grep`), dependency mapping. |
| **`@debugger`** | Root-Cause Forensic | 4-phase systematic debugging, DAP (`debug`), crash/log forensics. |
| **`@reviewer`** | Code & Safety Reviewer | Multi-perspective review, `pr://` / `github` diff inspection, P0–P3 findings. |
| **`@security-reviewer`** | Security Auditor | Tainted data-flow checks, authorization invariants, `security_scan`. |
| **`@task`** | Implementation Worker | Multi-file implementation, `lsp` refactors, `ast_edit` (`resolve`/`reject`), tests. |
| **`@writer`** | Docs & Memory | Technical docs, OpenAPI schemas, changelogs, Mnemopi `recall`/`retain`/`reflect`. |
| **`@librarian`** | External Source Researcher | Upstream API/source verification via `github` and `issue://`/`pr://`. |
| **`@designer`** | UI/UX Specialist | Token-first styling, accessibility, real-surface `browser` verification, `generate_image`. |
| **`@patcher`** | Mechanical Patcher | Fast single-file edits, typos, narrow `ast_edit` codemods. |

### Shared Skills & Plugins (`skills/`, `plugins/`)

Deployed to both `~/.omp/agent/` and `~/.gemini/config/` (with per-harness overrides in `omp/agent/{skills,plugins}` and `gemini/config/{skills,plugins}`):

- **Skills:** `arbor`, `archlinux-pkgbuild`, `german`, `lilac`, `openadapt`, `review-work`, `sandbox-ctl`, `system-prompts`, `systematic-debugging`.
- **Plugins:** `android-cli-plugin`, `diagram-design-plugin`, `modern-web-guidance-plugin`.
- **Slash commands (`omp/agent/commands/` & built-ins):** `/debug`, `/patch`, `/scout`, `/security-review`, `/source-review`, `/writer`, `/plan`, `/learn`, `/bridge-stats on|off`.

---

## Testing & CI

```bash
make all           # ruff format + ruff check + ty check + tsc --noEmit + pytest + OmpHooksBridge bun tests
make ts-typecheck  # TypeScript compiler type checks (tsc --noEmit via root package.json / tsconfig.json)
make bridge-test   # hermetic OmpHooksBridge behavior suite
make bridge-smoke  # live headless hook audit probe
make overlay-test  # LifeOS overlay suite against live tree
make docs          # build MkDocs Material site (build/docs/)
```

---

## Documentation

Build locally with `make docs` (MkDocs Material, [`mkdocs.yml`](mkdocs.yml)) or read directly under `docs/`:

- [`docs/host-topology.md`](docs/host-topology.md) — Filesystem data-home contract, unified port map, VRAM allocation, and Pulse/Dagu scheduling.
- [`docs/principal-gateway.md`](docs/principal-gateway.md) — `mypai-principal-gateway` (`:22085`), Signal UX contract, 7-level router, `NamedSessionManager`, `principal-mcp`, CLI & HTTP API.
- [`docs/diagrams.md`](docs/diagrams.md) — Focused Mermaid schematics (layering, tiers, gateway routing, `OmpRpcProcess` lifecycle, hybrid RRF, MCP roles, approvals, hybrid Dagu).
- [`docs/architecture.md`](docs/architecture.md) — Whole-system flow, design pillars, component map, and security boundaries.
- [`docs/mcp-servers.md`](docs/mcp-servers.md) — `local-tools`, `peers`, `principal`, and `workflow` MCP servers, tools, and trust roles.
- [`docs/services.md`](docs/services.md) — systemd layers, helpers, secrets, profiles, and operations.
- [`docs/execution-tiers.md`](docs/execution-tiers.md) — Tier A/B/C calling contract, invariants, and lessons learned.
- [`docs/sandbox-manifests.md`](docs/sandbox-manifests.md) — `sandbox-ctl` manifest schema.
- [`docs/e2e-testing.md`](docs/e2e-testing.md) — Full interactive E2E battery (Antigravity GUI + Principal).
- [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md) — `OmpHooksBridge.ts`, `claude-shim.py`, guards, and harness upgrade record.
- [`docs/omp-runtime.md`](docs/omp-runtime.md) — `omp` runtime layering, `eval` loopback bridge, `omp_rpc` SDK, Mnemopi, `seccomp`, and `daemon.sock` throughput.
- [`docs/history.md`](docs/history.md) — Condensed Phases 0–5 history and key decisions.
- [`docs/todo.md`](docs/todo.md) — Research & Phase 5 backlog.
