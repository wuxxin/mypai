# Phase 1 Status & Phase 2 Handoff — Shared Capability Spine & `harness-mcp`

**Status of Phase 0:** **COMPLETE & VERIFIED** inside the live `mypai` sandbox (`SANDBOX=mypai`, `ENGINE=systemd`, `CAPS=run,xdg_runtime,wayland,x11,audio,dbus,hardware,ipc_share,pid_share`, `GH_TOKEN=yes`, `HF_TOKEN=yes`).
**Status of Phase 1:** **COMPLETE & VERIFIED** on **`omp 19.4.3`** (`oh-my-pi-git 19.4.3.r0.g95ebe3e-1`, `make all` passing).
**Architecture Decision (2026-12-04):** **Paseo dropped** (~350–525 MiB 4-process Node tree, blind to terminal `lifeos` / Antigravity GUI / Pulse) and replaced by slim native **`harness-mcp`** (Arch system Python 3.14, ~20 MiB, zero new venvs).

---

## 1. Authoritative References (Read First)

1. [AGENTS.md](../AGENTS.md) — **Mandatory Governance Rule:** escalate architectural & dependency decisions (Arch/AUR system packages vs. `uv` venvs, component boundaries, library selection, where to store/source data) to the principal **before** implementing. Prefer clean implementations over workarounds.
2. [docs/mypai-architecture.md](mypai-architecture.md) — Full post-Paseo architecture (`harness-mcp` + `mypai-principal-gateway` + `Dagu` + PostgreSQL `:5432`).
3. [docs/mypai-implementation-plan.md](mypai-implementation-plan.md) — Phases 0–4 deliverables and test batteries.
4. [docs/HOST_TOPOLOGY.md](HOST_TOPOLOGY.md) — Canonical ports (`:21080` `local-router`, `:20080` Strata `concurrency=1`, `:20082` embeddings, `:20090` Whisper, `:20095` Kokoro, `:20100` imagegen, `:5432` Postgres `pgvector`+`pgroonga`, `:20887–20889` `signal-cli`, `:31337` Pulse).
5. [skills/sandbox-ctl/SKILL.md](../skills/sandbox-ctl/SKILL.md) — `SANDBOX_CAPS` rules inside the unified `mypai` sandbox.

---

## 2. Current Environment State (Post-Phase 1)

- **Unified Sandbox (`mypai.yml` → `~/.config/systemd/user/mypai.yml`):**
  - `omp`, `agy`, `antigravity`, `lifeos`, `ephemeral-omp`, and `ephemeral-lifeos` all run inside `~/.local/sandbox/mypai` via generated `~/.local/bin/<name>` wrappers.
  - Shared `skills/` (9 skills) and `plugins/` deploy to both `~/.omp/agent/` and `~/.gemini/config/`.
  - `mypai.service` runs LifeOS Pulse (`:31337`) cleanly with zero Node sidecars (`sidecars: []`).
- **Active Hosts & Protocols:**
  - `omp 19.4.3` (`/usr/bin/omp`): joins `agent://peers` mesh (`~/.omp/run/daemon`) in interactive and `--mode rpc` modes; exposes `agent://peers?json`, caller-chosen `--session-id` / RPC `open_session`, `--agent-name`, `--only-mcp`, RPC backpressure delta-merging (`#16139`), and programmatic extension approval answering (`#21356`).
  - `agy 1.5.13` (`/usr/bin/agy`): speaks `agy -p --output-format stream-json` and `agy acp` (ToS-clean); Antigravity GUI exposes local `ConversationService` HTTP+JSON API.
- **Shared Capability Spine (3 Arch-Python Stdio MCP Servers, Zero New Venvs):**
  - **`local-media-mcp`** (`src/mypai/mcp/local_media.py`, `bin/local-media-mcp`): wraps `local-router` (`:21080`) for `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, and `generate_image`; registered in both `omp` and `agy`.
  - **`lifeos-mcp`** (`src/mypai/mcp/lifeos.py`, `bin/lifeos-mcp`):
    - `--scope=local` (in `omp/agent/mcp.json` and `bin/ephemeral-lifeos --only-mcp lifeos-mcp`): full read/search over `~/agent-private/lifeos`, Pulse `:31337`, and read-only Postgres `:5432`.
    - `--scope=sanitized` (in `gemini/config/mcp_config.json`): fail-closed allowlist (`~/agent-shared` + sandbox shadow dotfiles `~/.omp`/`~/.gemini`/`~/.ssh`/`~/.gnupg`), hard-blocks `agent-private`, `~/.config/sandbox-ctl`, `USER/`, `MEMORY/`, `TELOS.md`, secret/key files, and Postgres (`postgres_access: false`). Optional `--restrict-self-modify` (or `LIFEOS_RESTRICT_SELF_MODIFY=1` / `restrict_self_modify: true`) also denies `~/.omp`, `~/.claude`, and `~/.gemini`.
  - **`harness-mcp`** (`src/mypai/mcp/harness.py`, `bin/harness-mcp`):
    - Real-time cross-harness visibility (`list_active_harnesses`: live `lifeos-omp`, `omp-session`, `omp-rpc`, `omp-daemon` mesh leases, `antigravity-gui`, `agy-cli`, `lifeos-pulse`, plus Antigravity `ConversationService`).
    - Cross-harness delegation (`run_omp`, `run_agy`, `antigravity_conversations`).
    - **Switchable privacy boundary:** `--scope=sanitized` (for `agy`) shows metadata for `lifeos`, allows `run_omp` under `~/agent-shared`, and blocks `~/agent-private` by default; toggleable via `--allow-lifeos-delegate`, `HARNESS_ALLOW_LIFEOS_DELEGATE=1`, or `~/.config/mypai/harness-mcp.yml` (`allow_lifeos_delegate: true`). Excluded from headless/ephemeral runners (`ephemeral-omp`, `ephemeral-lifeos`, `claude-shim.py`, and delegated `run_omp` children).
- **`omp 19.4.3` Profile & Bridge Hardening:**
  - `omp/agent/models.yml`: explicit `type: llama.cpp`.
  - `omp/agent/config.yml`: `tools.approvalKeys: strict`, `input.confirmExit: double`, `input.confirmInterrupt: true`, `lsp.projectConfig: false`, `lsp.localBinaries: false`, `dev.autoqaConsent: denied`.
  - `lifeos/omp/config.yml`: `tui.titlePrefix: "[LifeOS] "`.
  - `bin/claude-shim.py`: forwards `--session-id` (unified with `OMP_SESSION_ID`) and `--agent-name` (`--agent`).
  - `OmpHooksBridge.ts` + `LoopGuard.ts`: parallel tool-call regression test added (`24/24` passing); `LoopGuard` exact-repeat input summary fixed.

---

## 3. Ready for Phase 2 — Principal Decisions Locked In

See [docs/mypai-implementation-plan.md](mypai-implementation-plan.md#phase-2--mypai-principal-gateway-22085-postgres-5432--signalsyncthing-alignment) and [docs/mypai-architecture.md §5](mypai-architecture.md#5-phase-2--airtight-mypai-principal-gateway-specification-12700122085):

1. **Approved Stack (`mypai-principal-gateway` `:22085`):** **Python 3.14** using Arch system packages (`python-starlette`, `python-asyncpg`, `python-httpx`, `python-pydantic`, `python-mcp`, + `uvicorn` from Arch repos — zero new `uv` venvs, ~15–25 MiB RSS).
2. **Signal & Syncthing Sandbox Alignment:** Shared attachment mount (`~/agent-shared/inbox/signal`) between `signal-cli` and `mypai`.
3. **PostgreSQL (`:5432`) `mypai_gateway` Schema:** Enable `vector` + `pgroonga` and apply migrations.
4. **Bidirectional Approvals (`omp >= 19.4.3`, `#21356`):** Leverage `omp`'s programmatic approval-answering extension API so `OmpHooksBridge.ts` can forward *both* headless `PreToolUse` `ask` and interactive `tool_approval_requested` prompts to `POST :22085/v1/approvals` (first answer — terminal or Signal — wins and closes the other cleanly).
