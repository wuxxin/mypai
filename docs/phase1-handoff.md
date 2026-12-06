# Phase 1 Wrap-Up & Phase 2 Handoff — `local-media-mcp` & `peers-mcp` Spine

**Status of Phase 0:** **COMPLETE & VERIFIED** inside the live `mypai` sandbox (`SANDBOX=mypai`, `ENGINE=systemd`, `CAPS=run,xdg_runtime,wayland,x11,audio,dbus,hardware,ipc_share,pid_share`, `GH_TOKEN=yes`, `HF_TOKEN=yes`).
**Status of Phase 1:** **COMPLETE & VERIFIED** on **`omp 19.4.3`** (`oh-my-pi-git 19.4.3.r0.g95ebe3e-1`, `make all`: `29/29` Python unit tests + `24/24` `OmpHooksBridge` tests passing, live two-way `daemon.sock` messaging proven between Antigravity GUI and terminal `lifeos` with `outcome: "woken"`).

**Key Architectural Simplifications (2026-12-04):**

- **Paseo dropped** (~350–525 MiB 4-process Node tree, blind to terminal `lifeos` / Antigravity GUI / Pulse).
- **`lifeos-mcp` dropped** (generic file-reading wrappers were redundant with native tools and could not enforce FS privacy inside a shared sandbox mount; real LifeOS Phase 2 MCP will be `lifeos-principal-mcp` for Signal notify/approvals/conversations).
- **Replaced with `peers-mcp`** (~20 MiB Arch system Python 3.14, zero new `uv` venvs, zero extra ports/daemons).

---

## 1. Authoritative References (Read First in New Session)

1. [AGENTS.md](../AGENTS.md) — **Mandatory Governance Rule:** escalate architectural & dependency decisions (Arch/AUR system packages vs. `uv` venvs, component boundaries, library selection) to the principal **before** implementing. Prefer clean implementations over workarounds.
2. [docs/phase-plan-architecture.md](phase-plan-architecture.md) — Full post-Paseo architecture (`local-media-mcp` + `peers-mcp` + `mypai-principal-gateway` + `Dagu` + PostgreSQL `:5432`).
3. [docs/phase-plan-implementation.md](phase-plan-implementation.md) — Phases 0–4 deliverables and test batteries.
4. [docs/host-topology.md](host-topology.md) — Canonical ports (`:21080` `local-router`, `:20080` Strata `concurrency=1`, `:20082` embeddings, `:20090` Whisper, `:20095` Kokoro, `:20100` imagegen, `:5432` Postgres `pgvector`+`pgroonga`, `:20887–20889` `signal-cli`, `:31337` Pulse).
5. [skills/sandbox-ctl/SKILL.md](../skills/sandbox-ctl/SKILL.md) — `SANDBOX_CAPS` rules inside the unified `mypai` sandbox.

---

## 2. Current Environment State (Post-Phase 1)

- **Unified Sandbox (`mypai.yml` → `~/.config/systemd/user/mypai.yml`):**
  - `omp`, `agy`, `antigravity`, `lifeos`, `ephemeral-omp`, and `ephemeral-lifeos` run inside `~/.local/sandbox/mypai` via generated `~/.local/bin/<name>` wrappers.
  - Shared `skills/` (9 skills) and `plugins/` deploy to both `~/.omp/agent/` and `~/.gemini/config/`.
  - `mypai.service` runs LifeOS Pulse (`:31337`) cleanly with zero Node sidecars (`sidecars: []`).
- **Active Hosts & Protocols:**
  - `omp 19.4.3` (`/usr/bin/omp`): `~/.omp/run/daemon/daemon.sock` runs global `agents/room` v3 switchboard; supports `--mode rpc`, caller-chosen `--session-id` / RPC `open_session`, `--agent-name`, `--only-mcp`, RPC delta-merging (`#16139`), and programmatic extension approval answering (`#21356`).
  - `agy 1.5.13` (`/usr/bin/agy`): speaks `agy acp` (JSON-RPC 2.0) and `agy -p --output-format stream-json` (ToS-clean).
- **Shared Capability Spine (2 Arch-Python Stdio MCP Servers, Zero New Venvs):**
  1. **`local-media-mcp`** (`src/mypai/mcp/local_media.py`, `bin/local-media-mcp`): wraps `local-router` (`:21080`) for `list_media_models`, `transcribe_audio` (`whisper-1`), `speak_text` (`kokoro`), `embed_text` (`qwen3-embedding`), and `generate_image` (`z-image-turbo`).
  2. **`peers-mcp`** (`src/mypai/mcp/peers.py`, `bin/peers-mcp`):
     - **Tools (8):** `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `spawn_peer` (`omp-rpc` | `agy-acp`), `abort_peer`, `stop_peer`, `run_once` (`omp` | `agy`).
     - **Transports:** native `~/.omp/run/daemon/daemon.sock` v3 mesh (addressing remote main agent as `"Main"` per `mesh-link.ts`, verified live with `outcome: "woken"`), `omp --mode rpc`, `agy acp`, and parsed JSON `run_once`.
     - **Safety & Privacy:** `abort_peer` / `stop_peer` are strictly ownership-gated to managed workers spawned by that `peers-mcp` instance (external terminals protected). In `--scope=sanitized` (Antigravity), `~/agent-shared` is allowed and `~/agent-private` is gated by hot-reloaded `allow_lifeos_delegate` in `~/.config/mypai/peers-mcp.yml` (or `--allow-lifeos-delegate` / `PEERS_ALLOW_LIFEOS_DELEGATE=1`). Excluded from headless/ephemeral runners (`ephemeral-omp`, `ephemeral-lifeos`, `claude-shim.py`, and spawned `omp` children).
- **`omp 19.4.3` Profile & Bridge Hardening:**
  - `omp/agent/models.yml`: explicit `type: llama.cpp`.
  - `omp/agent/config.yml`: `tools.approvalKeys: strict`, `input.confirmExit: double`, `input.confirmInterrupt: true`, `lsp.projectConfig: false`, `lsp.localBinaries: false`, `dev.autoqaConsent: denied`.
  - `lifeos/omp/config.yml`: `tui.titlePrefix: "[LifeOS] "`.
  - `bin/claude-shim.py`: forwards `--session-id` (unified with `OMP_SESSION_ID`) and `--agent-name` (`--agent`).
  - `OmpHooksBridge.ts` + `LoopGuard.ts`: `24/24` tests incl. parallel tool-call regression; `make bridge-smoke` passing.

---

## 3. Starting Phase 2 in a Fresh Session

See [docs/phase-plan-implementation.md](phase-plan-implementation.md#phase-2-mypai-principal-gateway-22085-postgres-5432-signalsyncthing-alignment-done-verified-live) and [docs/phase-plan-architecture.md §5](phase-plan-architecture.md#5-phase-2-airtight-mypai-principal-gateway-specification-12700122085):

1. **Approved Stack (`mypai-principal-gateway` `:22085`):** **Python 3.14** using Arch system packages (`python-starlette`, `python-asyncpg`, `python-httpx`, `python-pydantic`, `python-mcp` — already installed; check `uvicorn` in Arch repos; zero new `uv` venvs, ~15–25 MiB RSS).
2. **Signal & Syncthing Sandbox Alignment:** Configure shared attachment mount (`~/agent-shared/inbox/signal`) between `signal-cli` and `mypai`; evaluate declarative `sandbox-ctl` YAML configs for `signal-ctl` / `syncthing`.
3. **PostgreSQL (`:5432`) `mypai_gateway` Schema:** Verify `vector` + `pgroonga` extensions and apply idempotent migrations (`principal_inbound_dedup`, `principal_approvals`, `principal_conversation_seeds`, `principal_pending_attachments`, `principal_chat_turns`, `principal_chat_summaries`).
4. **Build `mypai-principal-gateway` (`:22085`) + `lifeos-principal-mcp` + `bin/principal-notify`:**
   - SSE `:20888` reconnect + dedup, serialized REST `:20889` outbound + chunking, `SIGNAL_OWNER_UUID` allowlist, 7-level deterministic priority ladder, atomic SQL approvals, Whisper `:20090` voice notes, 5 s attachment grace + 2.5 s/8 s coalescer, 10 s TTL reaper.
   - **Bidirectional Terminal ↔ Signal Approvals (`omp >= 19.4.3`, `#21356`):** Wire `OmpHooksBridge.ts` to forward both headless `PreToolUse` `ask` and interactive `tool_approval_requested` prompts to `POST :22085/v1/approvals` (first answer — terminal or Signal — wins and closes the other cleanly).
