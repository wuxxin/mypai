# Phase 1 Handoff — Shared Capability Spine & Paseo Web Cockpit

**Status of Phase 0:** **COMPLETE & VERIFIED** inside the live `mypai` sandbox (`SANDBOX=mypai`, `ENGINE=systemd`, `CAPS=run,xdg_runtime,wayland,x11,audio,dbus,hardware,ipc_share,pid_share`, `GH_TOKEN=yes`, `HF_TOKEN=yes`, `make bridge-test` 23/23 passing, `test_sandbox_ctl.py` 8/8 passing).

---

## 1. Authoritative References (Read First)

1. [AGENTS.md](../AGENTS.md) — **Mandatory Governance Rule:** escalate architectural & dependency decisions (Arch/AUR system packages vs. `uv` venvs, component boundaries, library selection, where to store/source data) to the principal **before** implementing. Prefer clean implementations over workarounds.
2. [docs/mypai-architecture.md](mypai-architecture.md) — Full Combo 2 architecture (`Paseo` Web-only + `Dagu` + `mypai-principal-gateway` + PostgreSQL `:5432`).
3. [docs/mypai-implementation-plan.md](mypai-implementation-plan.md) — Phases 0–4 deliverables and test batteries.
4. [docs/HOST_TOPOLOGY.md](HOST_TOPOLOGY.md) — Canonical ports (`:21080` `local-router`, `:20080` Strata `concurrency=1`, `:20082` embeddings, `:20090` Whisper, `:20095` Kokoro, `:20100` imagegen, `:5432` Postgres `pgvector`+`pgroonga`, `:20887–20889` `signal-cli`, `:31337` Pulse).
5. [omp/agent/skills/sandbox-ctl/SKILL.md](../omp/agent/skills/sandbox-ctl/SKILL.md) — `SANDBOX_CAPS` rules inside the unified `mypai` sandbox.

---

## 2. Current Environment State (Post-Phase 0)

- **Unified Sandbox (`mypai.yml` → `~/.config/systemd/user/mypai.yml`):**
  - `omp`, `agy`, `antigravity`, `lifeos`, `ephemeral-omp`, and `ephemeral-lifeos` all run inside `~/.local/sandbox/mypai` via generated `~/.local/bin/<name>` wrappers.
  - `omp.env` is superseded by [`mypai.yml`](../mypai.yml) (keep `mypai.yml` as canonical source; host sync is `sandbox-ctl install mypai --new-config-from .`).
  - `src/mypai_runtime/` has been retired; `Makefile` runs `make bridge-test`, `make test`, `make lint`, `make format`.
- **KeePassXC Secrets:** Dedicated config at `~/.config/sandbox-ctl/git-credential-keepassxc` (`sandbox-ctl secret status`).
- **Active Hosts & Protocols:**
  - `omp 19.4.1` (`/usr/bin/omp`): joins `agent://peers` mesh (`~/.omp/run/daemon`) in interactive and `--mode rpc` modes.
  - `agy 1.5.13` (`/usr/bin/agy`): speaks `agy acp` and `agy -p --output-format stream-json` (ToS-clean; never extract/repurpose `agy` OAuth tokens as a raw LLM proxy).

---

## 3. Phase 1 Objectives & First Actions

### Step 1 — Architectural & Package Sign-Off (Ask Principal First)
Before writing any code for **`local-media-mcp`** and **`lifeos-mcp`**, check Arch/AUR vs. `uv` venv availability and get principal approval on:
1. Implementation language & libraries (e.g. Python MCP SDK vs. TypeScript/Bun MCP SDK).
2. Exact placement in `mypai` (`src/mcp/...`), systemd/daemon hosting (`omp` shared MCP daemon `mcp.shared: true` vs. standalone localhost HTTP/stdio).
3. Exact `--scope=sanitized` allowlist rules for `lifeos-mcp` when called by cloud `agy`.

### Step 2 — Build & Register the Shared Capability Spine
1. **`local-media-mcp`:** Wraps `local-router` (`http://127.0.0.1:21080/v1`) exposing `transcribe_audio` (`:20090`), `speak_text` (`:20095`), `embed_text` (`:20082`), and `generate_image` (`:20100`).
2. **`lifeos-mcp` (Privacy Firewall):**
   - `--scope=local` (registered in `omp/agent/mcp.json`): full read/search over `~/agent-private/lifeos/USER/MEMORY`, `TELOS.md`, Pulse `:31337`, and Postgres `:5432`.
   - `--scope=sanitized` (registered in `~/.gemini/antigravity` MCP config): read-only access to explicitly shared project specs/tasks and workflow status; hard-blocks `USER/` personal journals and secrets.

### Step 3 — Stand Up Paseo (Web-Only, No Electron)
1. Install `@getpaseo/cli` + `paseo-agy-acp` (confirm Arch/AUR `paseo` vs. npm/pnpm global install with principal first).
2. Configure `paseo.service` (headless Web UI only, RSS target ≤ 150 MiB).
3. Wire Pi/`omp` provider to `omp --mode rpc` / `lifeos` inside `mypai` sandbox (so Paseo sessions join `agent://peers` and are visible to terminal `lifeos`) and Antigravity provider to `/usr/bin/agy` (`paseo-agy-acp`).
4. Register Paseo's MCP server in `omp/agent/mcp.json` for cross-harness visibility (`omp` ↔ `agy`).

### Step 4 — Phase 1 Verification Gate
- Unit/contract tests for `local-media-mcp` and `lifeos-mcp` (including path-traversal / `--scope=sanitized` ACL rejection tests).
- Integration check: `agy` calls `local-media-mcp`; terminal `lifeos` sees Paseo-spawned `omp --mode rpc` via `agent://peers?all`.
- Confirm Paseo Web-only RSS ≤ 150 MiB.
