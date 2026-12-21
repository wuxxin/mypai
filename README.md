# mypai — Private, Local-First Personal AI Assistant

**MyPAI** unifies 

- **LifeOS** (intent engineering & Digital Assistant)
- **Oh-My-Pi (`omp`)** (agent harness)
- confined **local GPU/iGPU inference**
- declarative sandboxing (`sandbox-ctl`)
- a deterministic **Principal Gateway**
- optional **Oh-My-Pi** Cloud Models or **Antigravity (`agy` / GUI)** (cloud coding harness)

**Status:** see [`docs/history.md`](docs/history.md) and [`docs/todo.md`](docs/todo.md).

---

## Prerequisites & Install

- **OS & Packages:** Arch Linux / Manjaro / CachyOS (`git`, `python3`, `uv`, `bun`, `curl`, `jq`, `httpie`, GNU `make`, PostgreSQL 18 with `pgvector` + `pgroonga`, `signal-cli`, `xberg`).
- **Hardware:** AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU (or supported ROCm/Vulkan/CPU inference host).

Clone and deploy local models + all four declarative `sandbox-ctl` v2 sandboxes:

```bash
git clone --recursive https://github.com/wuxxin/mypai.git
cd mypai

# 1. Active local models (qwen3.8-flash-next, Nanbeige4.3-3B, Qwen3-Embedding-0.6B, sherpa-onnx parakeet-tdt-0.6b-v3-int8, kokoro-onnx) & Strata S3 sleep hook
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

# 3. Optional GNOME GSConnect check (after enabling gnome-shell-extension-gsconnect)
python3 -m mypai.desktop.gsconnect --check
```

For the complete **Fresh Install Workflow** — including LifeOS `v10.0.311.1` installation into `~/.claude` (`-> ~/.omp`) + `~/agent-private/lifeos`, mandatory v10 user-config invariants (`PREFERENCES.md` `subagentDigest` headings and `settings.user.json` append-merge), modular overlay application, Pulse Observability static export, and post-install verification — see [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md#2-fresh-install-workflow-v1003111-phase-11).

For ongoing upgrades after repo edits, use the gateway-triggered `/system upgrade [target]` workflow (host preflight + `HIGH-RISK` approval) or re-run `sandbox-ctl install <name> --new-config-from .`.

---

## Installed Files Summary

`sandbox-ctl install` deploys a self-contained runtime with zero runtime repo-path lookups — see the full table in [`docs/host-topology.md#installed-files-single-source-of-truth-map`](docs/host-topology.md#installed-files-single-source-of-truth-map):

| Target Path | Canonical Source | Purpose |
| :--- | :--- | :--- |
| `~/.local/bin/` | `bin/` | Launchers (`sandbox-ctl`, `omp-call`, `agy-call`, `llm-call`, `llm-judge`, `local-media`, `omp`, `agy`, `lifeos`), `claude` / `codex` shims, `board-stage`, `render-diff-html`, `lifeos-signal-harvest`, inference helpers (`local-router`, `strata-launcher`, `kokoro-ctl`, `sherpa-stt-ctl`, `local-download`, `strata-sleep-hook`), MCP servers (`*-mcp`), `principal-*`, `workflow-*`, `signal-ctl`, `mypai-*`, `antigravity` wrapper |
| `~/.local/share/mypai/src/mypai/` | `src/mypai/` | Self-contained Python package (`cli`, `desktop`, `gateway`, `inference`, `mcp/peers/`, `omp_mesh.py`, `rpc`) |
| `~/.local/share/mypai/diff-renderer/` | `tools/diff-renderer/` | Offline pinned `Diff2HtmlUI` renderer (`diff2html` + `highlight.js`) |
| `~/.omp/agent/` & `~/.omp/LIFEOS` | `omp/agent/`, `skills/`, `plugins/` | `omp` config, agents, commands, extensions, prompts, LifeOS overlay, `~/.claude -> .omp` symlink |
| `~/.gemini/config/` & `~/.gemini/antigravity/` | `gemini/`, `skills/`, `plugins/` | Antigravity/Gemini config, `GEMINI.md`, `mcp_config.json` symlink |
| `~/.config/mypai/` | `config/` (`gateway.yml`, `inference/`) | Principal Gateway runtime config and canonical local-inference configs (`router.yml`, `strata.json`, `strata-hipblaslt.txt`) |
| `~/.config/dagu/` | `workflows/dagu/` | Dagu server config (`config.yaml`, `base.yaml`, `dags/*.yaml`) |
| `~/.config/systemd/user/` & `~/.local/share/applications/` | `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml` | Layered `mypai.{slice,target,timer}`, confined `local-inference.{slice,target}`, services, helpers & Antigravity `.desktop` entries |

---

## Daily CLI & Systemd Cheatsheet

### Interactive, Ephemeral & Workflow CLIs

| Command | Purpose |
| :--- | :--- |
| `omp` / `lifeos` / `agy` | Thin interactive wrappers (`omp-call --local`, `omp-call --local --lifeos`, `agy-call`) |
| `omp-call --local\|--cloud [--lifeos] [--ephemeral] [--silent] [--workflow]` | Unified `omp` runner (rejects `--cloud --lifeos`; `--ephemeral` disables history/transcripts/routing and restricts MCPs to `local-tools`) |
| `agy-call [--ephemeral] [--silent] [--workflow]` | Unified headless `agy` runner inside `profiles.headless-agy` |
| `llm-call --local\|--cloud` / `llm-judge` / `local-media` | Stateless single-turn LLM wrapper (direct `:21080` or `agy-call`/`omp-call`), structured-JSON verdict helper (`nanbeige4.3-3b` `:20081`), and CLI counterpart to `local-tools-mcp` (`transcribe`, `speak`, `embed`, `image`, `extract`), emitting `CL-<uuidv7>` turn telemetry |
| `codex` (`codex-shim`) / `claude` (`claude-shim`) | Fail-local compatibility shims backed by isolated `omp -p` (`MYPAI_ROUTER_CLIENT_ID=lifeos`; `codex-shim` pairs with synthetic `~/.codex/auth.json`) |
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

- **Control Plane UI:** `http://127.0.0.1:22085/ui` (`🏠 MyPAI Control Plane (:22085)`) — authenticated 7-tab interactive dashboard (`News` with `Unread|All` informs, collapsed audit drawer & direct `Review` buttons on board-gate cards, `Work Items` Kanban with `LOCAL`/`CLOUD` WIP caps, active+awaiting `#badge-board` & sandboxed `Diff2HtmlUI` Evidence Packs, `Triage` unifying pending Approvals, Questions, and Work Items awaiting Plan OK / Review, `Chat [N]` multi-surface SSE transcript, `Sessions` with `All|RPC|One-Offs` & `Flat|Call Tree`, `Processes` with `All|MyPAI|Inference`, `Inference` with pure-`sysfs` GPU/S3/router telemetry), `/dagu/` reverse proxy, Light/Dark/System theme toggle, presence/DND control, and zero-polling SSE push with reconnect/visibility resync.
- **Signal slash commands:** `/board [promote|ok|ship|changes|park|resume]`, `/approve <handle|AP-ID> [note]`, `/deny <handle|AP-ID> [note]`, `/status`, `/workflow [list|<name> [params]]` (`/run`), `/abort` (`/stop`), `/close`, `/new`, `/queue <msg>`, `/dnd [on|off|30m|2h|status]`, `/park`, `/unpark`, `/approvals`, `/system restart <unit>`, `/system upgrade [target]`.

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
- [`docs/sandbox-manifests.md`](docs/sandbox-manifests.md) — `sandbox-ctl` v2 manifest schema (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`) and 4-manifest confinement matrix.
- [`docs/sandbox-ctl.md`](docs/sandbox-ctl.md) — `sandbox-ctl` v2 engine reference, capabilities, resource limits, and CLI.
- [`docs/inference/index.md`](docs/inference/index.md) — Local inference router (`:21080`), Strata (`:20080`), `local-tiny` (`:20081`), embeddings, STT, TTS, and image generation.
- [`docs/inference/llama-usage.md`](docs/inference/llama-usage.md) — Official Arch `ggml` / `llama-cpp` / `whisper-cpp` 1.x usage, `gfx1100` & future `gfx1030` guide, and retired `libggml-git-hip` package restoration notes.
- [`docs/host-topology.md`](docs/host-topology.md) — Data-home contract, unified port map, VRAM allocation, scheduling, and Installed-Files Single Source of Truth map.
- [`docs/services.md`](docs/services.md) — Layered systemd units, host helpers, secrets, profiles, and Dagu workflows.
- [`docs/mcp-servers.md`](docs/mcp-servers.md) — `local-tools`, `peers`, `principal`, and `workflow` MCP servers and trust roles.
- [`docs/execution-tiers.md`](docs/execution-tiers.md) — Tier A/B/C calling contract (`omp-call`, `agy-call`, `workflow-*`) and invariants.
- [`docs/principal-gateway.md`](docs/principal-gateway.md) — `mypai-principal-gateway` (`:22085`), Track 2 routing, desktop/Signal UX, and `/system` ops.
- [`docs/gateway-reference.md`](docs/gateway-reference.md) — Gateway HTTP API, event schema, and GNOME/Signal formatting reference.
- [`docs/omp-runtime.md`](docs/omp-runtime.md) — `omp` runtime layering, specialist subagents, skills/commands, `omp_rpc` SDK, and Mnemopi memory.
- [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md) — `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `claude-shim.py`, and guards.
- [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md) — LifeOS fresh install (`v10.0.311.1` + Phase 11), distribution upgrade procedure, and SHA-256 overlay workflow.
- [`docs/core-upgrade-flow.md`](docs/core-upgrade-flow.md) — End-to-end core-technology update & feature integration flow (`oh-my-pi`, Strata, Dagu, Arch `ggml`/`llama-cpp`).
- [`docs/e2e-testing.md`](docs/e2e-testing.md) — Full interactive E2E battery and cumulative regression gate.
- [`docs/phase8-design-spec.md`](docs/phase8-design-spec.md) — Phase 8 locked design specification (unified I/O, A2UI, Signal JSON-RPC, multi-surface chat).
- [`docs/phase9-design-spec.md`](docs/phase9-design-spec.md) — Phase 9 locked design specification (Dagu `2.29.2`, unified wrappers, turn telemetry, Principal Work Board).
- [`docs/phase10-design-spec.md`](docs/phase10-design-spec.md) — Phase 10 locked design specification (self-contained `mypai`, Strata `v0.2.33`, 4-manifest tightening, `peers` split, `Nanbeige4.3-3B` & Voice A/B).
- [`docs/history.md`](docs/history.md) — Condensed Phases 0–10 history and key decisions.
- [`docs/todo.md`](docs/todo.md) — Phase 11+ polish follow-ups, deferred backlog, and MkDocs/Zensical notes.
