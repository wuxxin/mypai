# mypai — a private, local-first **Personal AI Assistant**

- **LifeOS** — Intent engineering platform and DA (Digital Assistant) system that articulates done, hill-climbs from current state to ideal state, and verifies claims via tool evidence.
- **Oh-My-Pi (`omp`)** — High-performance agent execution harness with native tool orchestration, subagents, and extensibility.
- **Local inference service wrappers** `submodules/agents-shared` (local-router, chat, embeddings, reranking, STT, TTS, image generation) and `sandbox-ctl` environment isolation.
- **Arch Linux PKGBUILDs** for customized local inference and agents `submodules/aur-packages` binaries.

---

## Core System Components

- **Local Inference (`submodules/agents-shared/`)**:
    - `local-router` on port `:21080` (OpenAI-compatible unified router for chat, embedding, rerank, vision, STT, TTS, imagegen).
- **Sandboxing (`submodules/agents-shared/`)**:
    - Python `sandbox-ctl` (`submodules/agents-shared/scripts/sandbox-ctl`) with declarative [`mypai.yml`](mypai.yml) (`profiles`, `wrapper`, `desktop`, `isolated_helper`, `SANDBOX_CAPS`, and in-memory **KeePassXC secret injection**) unifying **`omp`**, **`agy`**, **`antigravity`**, **`lifeos`**, and **`ephemeral-*`** in one `mypai` sandbox.
- **Agent Harnesses (`omp/agent/`, `gemini/`, `skills/`, `plugins/`)**:
    - Base `omp` configuration (`config.yml`, `models.yml`, `lsp.json`, `mcp.json`) and Antigravity/Gemini configuration (`gemini/config/`).
    - Specialist agent roster (`agents/orchestrator.md`, `scout.md`, `debugger.md`, `reviewer.md`, `security-reviewer.md`, `task.md`, `writer.md`, `patcher.md`, `librarian.md`, `designer.md`).
    - Shared engineering skills (`skills/`) and plugin bundles (`plugins/`) rolled out to both `omp` and `gemini`, with per-harness overrides in `omp/agent/{skills,plugins}` and `gemini/config/{skills,plugins}`.
    - Claude Code hooks bridge extension (`extensions/OmpHooksBridge.ts`).
- **Shared MCP Spine (`src/mypai/mcp/`, `bin/{local-tools,peers-mcp,principal-mcp,workflow-mcp}`)**:
    - Four Arch-Python stdio MCP servers (zero new `uv` venvs, zero Node daemons):
      - **`local-tools`** (`:21080`, `src/mypai/mcp/local_tools.py`): `list_media_models`, `transcribe_audio` (`whisper-1`), `speak_text` (`kokoro`), `embed_text` (`qwen3-embedding`), `generate_image` (`z-image-turbo`).
      - **`peers-mcp`** (unified cross-harness visibility, live steering & workers): `peers_policy`, `list_peers` (live `daemon.sock` `agents/room` roster + managed workers + `antigravity-gui` + Pulse `/healthz` + running Dagu LLM steps as `<run_id>/workflow:<dag>:<step>` with `actable: false`), `send_peer` (steers live `omp`/`lifeos` over `daemon.sock` or managed `omp-rpc`/`agy-acp` workers, `wait_reply=True`), `read_inbox`, `spawn_peer` (`omp-rpc` / `agy-acp`), `abort_peer` / `stop_peer`, `run_once` (delegating to canonical Tier B `ephemeral-omp` / `ephemeral-agy` wrappers). Explicit `--role=peer|resident|admin` policy (`gemini` = `peer`, `omp`/`lifeos` = `resident`, `admin` = unrestricted opt-in): `peer` respects `--scope=sanitized` (gating `~/agent-private` behind `--allow-lifeos-delegate` / `PEERS_ALLOW_LIFEOS_DELEGATE=1`) and only aborts/stops its own managed workers; `resident` accesses `~/agent-private` without controlling external peers; `admin` permits full control. Excluded from headless/ephemeral runners (`ephemeral-omp`, `ephemeral-agy`, `ephemeral-lifeos`, `claude-shim.py`, and spawned `omp` children which receive `--only-mcp=local-tools`).
      - **`principal-mcp`** (`:22085`, `src/mypai/mcp/principal.py`): `principal_gateway_health`, `principal_notify` (text, `--markdown`, `--spoiler`, structured cards), `principal_ask_approval`, `principal_ask_poll` (native Signal polls with auto-close on vote & TTL default), `principal_list_approvals`, `principal_start_conversation` (backed by `mypai-principal-gateway` + PostgreSQL `:5432` + Signal `:20888`/`:20889`, alongside CLI helpers `bin/principal-notify`, `bin/principal-approval`, and `bin/principal-poll`).
      - **`workflow-mcp`** (`:22080/mcp`, `src/mypai/mcp/workflow.py`): stdio-to-Streamable-HTTP bridge to Dagu's built-in MCP server (`dagu_read`, `dagu_change`, `dagu_execute`) authenticated via KeePassXC (`kpxc://mypai/mypai@dagu.localhost`).
- **Principal Gateway (`:22085`) & Workflow Engine (`Dagu` `:22080`)**:
    - Supervised as sidecars inside `mypai.service` alongside Pulse (`:31337`).
    - `mypai-principal-gateway` handles deterministic Signal I/O (including Markdown styling, structured cards, spoilers, and native polls), atomic approvals, voice STT, attachment staging, `/workflow` / `/status`, and bidirectional `dagu://` approval callbacks (`src/mypai/gateway/workflow.py`).
    - `Dagu` v2.28.1 runs canonical DAGs from `workflows/dagu/dags/` (`multimodal-ingest`, `hybrid-coding`, `daily-digest`) inheriting `workflows/dagu/base.yaml` consts (`${consts.PRINCIPAL_GATEWAY}`, `${consts.LOCAL_ROUTER}`, `${consts.DAGU_URL}`) with global `local` (`max_concurrency: 1`) and `cloud` (`max_concurrency: 2`) queues and native `approval:` gates.
- **LifeOS Integration (`~/.omp/LIFEOS` via `~/.claude` symlink)**:
    - Primary immediate engineering effort: layering LifeOS into OMP (basically working, actively undergoing adjustments).
    - Private data repo of record in `~/agent-private/lifeos` (v8 layout: `USER/` with `MEMORY/` under it, single-file `TELOS.md`; `LIFEOS_CONFIG_DIR` exported by the launcher).
    - Pulse dashboard on port `:31337`, supervised as the primary service of the systemd user unit `~/.config/systemd/user/mypai.service` (`service.cmd` in [`mypai.yml`](mypai.yml); periodic jobs run as `[[job]]` entries in `USER/CONFIG/PULSE.user.toml` or via `bin/lifeos-workflows-tick.ts`).
    - `OmpHooksBridge.ts` translating Claude Code hook events (`SessionStart`, `UserPromptSubmit`, `PreToolUse`, `PostToolUse`/`PostToolUseFailure`, `Stop`, `SessionEnd`, `PermissionRequest`) for OMP, with incremental transcript mirroring under `~/.claude/lifeos-bridge-transcripts/` and live per-session `session_id` isolation.
    - Utility inference compatibility via [`bin/claude-shim.py`](bin/claude-shim.py) (documented in [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md)).

---

## Setup & Installation

### Prerequisites

- **OS**: Arch Linux (or Arch-based distribution like Manjaro / CachyOS).
- **Hardware**: AMD GPU with ROCm/HIP support (or CUDA / CPU fallback).
- **Tooling**: `git`, `python3`, `uv` package manager, `bun`, `curl`, GNU `make`.

### Clone Repository & Initialize Submodules

```bash
git clone --recursive https://github.com/wuxxin/mypai.git
cd mypai
```

+ install arch and aur packages, build local packages

### Download Local AI Models

```bash
./submodules/agents-shared/scripts/local-download.sh /data/public/machine-learning/models --all
```

### Provision Local Inference Services

```bash
./submodules/agents-shared/assistants/local-inference.sh install --new-config

# Verify unified local router (:21080)
curl http://localhost:21080/v1/models
```

### Provision Unified `mypai` Sandbox, Configure Secrets & Sudo Access

```bash
./submodules/agents-shared/scripts/sandbox-ctl scriptcopy
./submodules/agents-shared/scripts/sandbox-ctl system sandbox-sudo.rules install
./submodules/agents-shared/scripts/sandbox-ctl secret install
./submodules/agents-shared/scripts/sandbox-ctl install mypai --new-config-from . --no-start
```

### Install & Layer LifeOS into OMP

Currently not available, must be reconstructed and redescribed (Phase 5 LifeOS recanonicalization will establish the clean install and overlay manifest workflow).

---

## Operating LifeOS & `omp`

### Interactive Launch

```bash
lifeos
```

`bin/lifeos` exports `LIFEOS_DIR`, `LIFEOS_CWD`, and `LIFEOS_CONFIG_DIR`, then execs `omp --cwd "$LIFEOS_CWD"` with the concatenated LifeOS system prompt + `~/.omp/agent/LIFEOS_OMP_APPEND_SYSTEM.md` (interactive voice is active by default via `OmpHooksBridge.ts`; pass `OMP_VOICE=0` to mute, while `OMP_EPHEMERAL=1` automatically silences `ephemeral-lifeos` runs). Standard `omp` flags pass through (`--offline`, `--no-judge`, `--resume`, etc.).

### Managing Pulse (`:31337`)

Pulse runs supervised as the primary service of `~/.config/systemd/user/mypai.service` (`Restart=always`, configured via `service.cmd` in [`mypai.yml`](mypai.yml)). Periodic jobs run as `[[job]]` entries in `USER/CONFIG/PULSE.user.toml` (or via the `workflows-clock` job calling `lifeos-workflows-tick`):

```bash
systemctl --user status mypai.service
# Dashboard: http://localhost:31337
```

> **Caveat:** `pulse.ts` ignores `SIGTERM`/`SIGINT` (manual stop requires `SIGKILL`) and refuses a second instance on `:31337` — confirm the old PID is gone before restarting.

### Syncing Profile & Verifying Hooks

From the `mypai` repository root (outside the sandbox):

```bash
./submodules/agents-shared/scripts/sandbox-ctl install mypai --new-config-from .
make bridge-test    # hermetic Bun behavior suite
make bridge-smoke   # end-to-end headless hook audit probe
```

### Long-Term Memory

Primary long-term memory is `omp`'s internal **Mnemopi** store (`qwen3-embedding` via `:21080`). Hindsight (`:28888`, `bin/membank-ctl`) is retired and kept only as an inactive fallback — see [`docs/omp-runtime.md`](docs/omp-runtime.md#4-active-long-term-memory-mnemopi).

---

## Ephemeral Execution

To perform research or execute tasks without recording shell command history, interactive prompt history, or session transcripts:

| Layer | Persistent Location | Countermeasure |
| :--- | :--- | :--- |
| **Shell Command History** | `~/.bash_history` / `~/.zsh_history` | Leading space + `HISTFILE=/dev/null` |
| **Interactive Prompt History** | `~/.omp/agent/history.db` & `cache/composer.db` | Point `PI_CODING_AGENT_DIR` to ramdisk / temp directory |
| **Session Transcripts** | `~/.omp/agent/sessions/` (`session.jsonl`) | `--no-session` CLI flag |

### Dedicated Wrappers (`bin/ephemeral-omp` & `bin/ephemeral-lifeos`)

`bin/ephemeral-omp` and `bin/ephemeral-lifeos` (installed to `~/.local/bin/` by [`mypai.yml`](mypai.yml)) automate ephemeral containment:

- Sets `HISTFILE=/dev/null`
- Allocates an isolated scratch directory in `/tmp` for `PI_CODING_AGENT_DIR`
- Symlinks static configs (`config.yml`, `models.yml`, `lsp.json`, `mcp.json`, `extensions/`, `skills/`, `tools/`, `commands/`, `prompts/`, `APPEND_SYSTEM.md`, `RULES.md`) so existing models, tools, and append instructions remain fully active
- Passes `--no-session`, `--no-title`, `--no-judge` (judge calls would steal router slots from the main loop), and `--no-spotlight` (remote output-shaping aux service; nothing consumes shaped results in a one-shot run)
- Displays the `⚡ EPHEMERAL` statusline badge and `ephemeral` session tag via `OMP_EPHEMERAL=1`
- Unlinks and removes all traces from `/tmp` on exit (even in hotshell or real host `/tmp`)

```bash
# General ephemeral research session:
 ephemeral-omp

# One-shot non-interactive research query:
 ephemeral-omp -p "Analyze kernel seccomp filters for bwrap nesting"

# Ephemeral LifeOS session:
 ephemeral-lifeos
```
*(Note: The leading space prevents the invocation command from being recorded in shell history).*

---

## Specialist Agent Roster

Delegate isolated subtasks via `task(agent: "...")` or `@<role>`:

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

---

## Skills, Plugins & Slash Commands

### Shared Skills (`skills/`, deployed to both `omp` & `gemini`)
- `arbor` — Graph-native code intelligence (`arbor --help` / `mcp__arbor__*`).
- `archlinux-pkgbuild`, `lilac` — Arch Linux packaging and Lilac build automation.
- `german` — Natural German prose style.
- `openadapt` — Headless browser DOM inspection & automation (`openadapt --help` / `mcp__openadapt__*`).
- `review-work` — Multi-pass review rubric (P0–P3).
- `sandbox-ctl` — Sandbox isolation conventions and operations.
- `systematic-debugging` — Reproduce → Isolate → Hypothesize → Fix & Verify.
- `system-prompts` — Prompt and agent-spec authoring.

### Shared Plugin Bundles (`plugins/`, deployed to both `omp` & `gemini`)
- `android-cli-plugin`
- `diagram-design-plugin`
- `modern-web-guidance-plugin`

Per-harness overrides/additions live in `omp/agent/{skills,plugins}` and `gemini/config/{skills,plugins}` and are layered on top during install.

### Slash Commands (`omp/agent/commands/` & Built-ins)
- `/debug`, `/patch`, `/scout`, `/security-review`, `/source-review`, `/writer` — Custom specialist workflow commands.
- `/plan` — Native plan mode (submits via `propose`).
- `/learn` — Distill turn insights into Mnemopi long-term memory.
- `/bridge-stats on|off` — Toggle `OmpHooksBridge` per-turn stats rows (hidden by default; set `OMP_BRIDGE_STATS=1` to start visible).

---

## Documentation

Build locally with `make docs` (MkDocs Material, `mkdocs.yml`) or browse `docs/`:

- [`docs/mypai-architecture.md`](docs/mypai-architecture.md) — Target architecture (Phases 0–5).
- [`docs/mypai-implementation-plan.md`](docs/mypai-implementation-plan.md) — Phased implementation & test-battery plan.
- [`docs/diagrams.md`](docs/diagrams.md) — Mermaid architecture diagrams (system overview & 5 focused detail views).
- [`docs/host-topology.md`](docs/host-topology.md) — Host topology, data-home contract, ports, VRAM map, Pulse jobs.
- [`docs/principal-gateway.md`](docs/principal-gateway.md) — `mypai-principal-gateway` (`:22085`), Signal UX contract, `principal-mcp`, CLI & HTTP API.
- [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md) — LifeOS-on-OMP architecture, `OmpHooksBridge.ts`, `claude-shim.py`, guards.
- [`docs/omp-runtime.md`](docs/omp-runtime.md) — `omp` runtime config, `eval` bridge, `omp_rpc` SDK, Mnemopi memory.
- [`docs/todo.md`](docs/todo.md) — Research backlog.
