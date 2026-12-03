# MyPAI Implementation Plan (Phases 0–4)

Step-by-step execution plan for [docs/mypai-architecture.md](mypai-architecture.md). Every phase leaves the system runnable, reversible, and backed by a **comprehensive automated test battery** (unit + hermetic integration + live smoke).

> [!IMPORTANT]
> **Pre-Implementation Gate for Every Python App:** Before writing code for any Python component (`sandbox-ctl`, `mypai-host-helper`, MCP servers, `mypai-principal-gateway`), present the proposed architecture and library choices to the principal and verify whether each dependency is available in **Arch official repos / AUR** vs. requiring a `uv` venv.

---

## Phase 0 — `sandbox-ctl` Python Rewrite, YAML Config (`mypai.yml`) & Unified Harness

**Goal:** Replace Bash `sandbox-ctl` + legacy `antigravity-launcher.sh` with a typed Python `sandbox-ctl` supporting positive-capability YAML config, uniform extendable `capabilities`/`mounts`/`env`/`secrets`, multi-binary stubs, multi-GUI entries (incl. `antigravity-gui` HotShell), KeePassXC secret injection, auto-started `isolated_helper`, and fixed `--sudo` security — migrating `omp`, `agy`, and `antigravity` GUI into the single `mypai` sandbox.

### Pre-Migration Sandbox Testing Note
- The currently running **`antigravity-gui`** (legacy `antigravity-launcher.sh` `bwrap` sandbox) may block testing `systemd --user` transient units or nested `bwrap`.
- **Plan:** First run the `sandbox-ctl` unit/mock suite anywhere; for live `systemd`/`bwrap` engine integration tests, either run from a host shell / `hotshell` or temporarily relax the legacy `antigravity-launcher.sh` sandbox just enough to validate both engines **before** executing the big cutover migration into the unified `mypai` sandbox.

### Deliverables
1. **Architecture & Library Sign-off (Python `sandbox-ctl`):**
   - Check Arch packages (`python-yaml`, `python-pytest`, `ruff`, `ty`) vs. venv before coding.
2. **Python `sandbox-ctl` (`submodules/agents-shared/scripts/sandbox-ctl`):**
   - Positive `capabilities:` schema (drop all inverted `disable_*` flags).
   - Uniform extendable keys (`capabilities`, `mounts`, `env`, `secrets`) across `general`, `service`, `isolated_helper`, and `binaries[*]`, with clean deep-merge (`defaults → general → (service | binary) → CLI flags`).
   - **CLI extensions** on `exec`, `run`, `shell`, `hotshell`, `guishell`:
     - `--mount <host>:<sandbox>[:ro|rw]` (repeatable)
     - `--secret "VAR=<kpxc-spec>"` (repeatable, resolved in-memory via `kpxc-secret`)
   - **KeePassXC Secret Injection:** Supports `GH_TOKEN=github.com/KPH: ReadOnlyToken` and `kpxc://...` across `general`, `service`, `isolated_helper`, `binaries[*]`, and CLI `--secret` — strictly in-memory, never written to `.service` files on disk.
   - **Multi-Binary Stubs (`binaries:` list):** Creates `~/.local/bin/{omp,agy,antigravity}` symlinks dispatching by `argv[0]` with per-binary `real_binary`, `default_args`, `capabilities`, `mounts`, `env`, `secrets`.
   - **Multi-GUI Entries (`gui_entries:` list):** Generates `~/.local/share/applications/` entries for `Antigravity (mypai)`, **`Antigravity HotShell (mypai 🟣🎨)`**, and `Antigravity URL Handler (mypai)`.
   - **`isolated_helper` (`<name>-helper.service`):** Optional host-side companion unit outside the sandbox that **starts automatically with the main service** (`Wants=<name>-helper.service`, `After=<name>-helper.service`, `PartOf=<name>.service`), exposing narrow Unix sockets (`expose_sockets`) into the sandbox (e.g., host AFK/idle state).
   - **Sudo / Polkit Security Fix:** Remove the pre-armed 5-minute cache bug in `40-sandbox-sudo.rules` (`sandbox-ctl:1965`); default `hotshell --sudo` to clean `AUTH_ADMIN` (or verified caching via `isolated_helper`).
3. **Migration (`omp.env` + `antigravity-launcher.sh` → `mypai.yml`):**
   - Author canonical `mypai.yml` in repo root, migrate `~/.local/sandbox/omp` + `~/.local/sandbox/antigravity` into `~/.local/sandbox/mypai` with a safe backup/rollback procedure, and update `docs/HOST_TOPOLOGY.md`, `docs/USAGE.md`, and `submodules/agents-shared/docs/tools/sandbox-ctl.md`.

### Phase 0 Test Battery
- **Unit (`pytest`):** YAML deep-merge, positive capabilities → `systemd` & `bwrap` flag generation, extendable `mounts`/`env`/`secrets`, `--mount` / `--secret` CLI parsing, multi-binary `argv[0]` dispatch, multi-GUI `.desktop` generation, `isolated_helper` unit generation & systemd dependency wiring (`Wants`/`After`/`PartOf`), `cmd_sudo` fail-closed checks.
- **Integration (Host / Relaxed Sandbox):** `sandbox-ctl selftest mypai` on both `systemd` and `bwrap` engines; in-memory `kpxc-secret` injection test (verifying secrets appear in child env and never in unit files); `isolated_helper` auto-start + socket visibility inside sandbox.
- **Cutover Smoke:** `omp --version`, `agy --version`, `antigravity` GUI launch, `Antigravity HotShell` launch, `lifeos`, `make bridge-test`, `make bridge-smoke`.

---

## Phase 1 — Shared Capability Spine & Paseo Web Cockpit

**Goal:** Give `omp` and `agy` shared local media + privacy-gated LifeOS tools, and stand up **Paseo** (Web-only) so both harnesses are visible and steerable in one browser cockpit with intact `omp` `agent://peers` mesh visibility.

### Deliverables
1. **Architecture & Library Sign-off** for `local-media-mcp` and `lifeos-mcp` (Arch/AUR vs. `uv` venv).
2. **`local-media-mcp`:** Wraps `local-router` (`:21080`) for `transcribe_audio` (`:20090`), `speak_text` (`:20095`), `embed_text` (`:20082`), `generate_image` (`:20100`); registered in both `omp/agent/mcp.json` and `~/.gemini/antigravity` MCP config.
3. **`lifeos-mcp` (Privacy Firewall):**
   - `--scope=local` (for `omp`): full read/search over `~/agent-private/lifeos/USER/MEMORY`, `TELOS.md`, Pulse `:31337`, and Postgres `:5432`.
   - `--scope=sanitized` (for `agy`): read-only access to explicitly allowed project specs/tasks and workflow status; hard-blocks `USER/` secrets and personal journals.
4. **Paseo Daemon (Web-only, no Electron):**
   - Install `@getpaseo/cli` + `paseo-agy-acp`; configure systemd user service (`paseo.service`).
   - Register Pi/omp provider using `bin/lifeos` / `omp --mode rpc` (inside `mypai` sandbox) and Antigravity provider using `/usr/bin/agy` (`paseo-agy-acp`).
   - Register Paseo's MCP server in `omp/agent/mcp.json`.

### Phase 1 Test Battery
- **Unit / Contract:** MCP tool schema tests + strict ACL regression suite verifying `--scope=sanitized` rejects path traversal and any `USER/` / `MEMORY/` read attempts.
- **Integration:** From `agy`, call `local-media-mcp` (`embed_text`, `speak_text`); from terminal `lifeos`, query `agent://peers?all` and verify a Paseo-spawned `omp --mode rpc` session appears and accepts a peer message.
- **Resource Check:** Confirm Paseo Web-only RSS ≤ 150 MiB.

---

## Phase 2 — `mypai-principal-gateway` (`:22085`), Postgres `:5432` & Signal/Syncthing Alignment

**Goal:** Build the deterministic, 0-LLM **Principal Gateway** backed by PostgreSQL (`:5432`, `pgvector` + `pgroonga`) covering notifications, atomic approvals, proactive LifeOS conversation seeds, shared attachment staging, and Whisper voice transcription — and evaluate migrating `signal-ctl` and `syncthing` into standard `sandbox-ctl` YAML configs (or `isolated_helper`).

### Deliverables
1. **Architecture & Library Sign-off** for `mypai-principal-gateway` (language/libraries, Arch/AUR vs. `uv` venv).
2. **Signal & Syncthing Sandbox Alignment:**
   - Ensure `signal-cli` / `signal-cli-rest-api` and `mypai-principal-gateway` share a dedicated attachment mount path (e.g. `~/agent-shared/inbox/signal`).
   - Evaluate migrating `signal-ctl` and `syncthing` systemd setups to declarative `sandbox-ctl` YAML configs (or `isolated_helper`) for uniform management and shared mounts.
3. **PostgreSQL Provisioning (`mypai_gateway` on `:5432`):**
   - Enable `vector` + `pgroonga`, apply migrations (`principal_inbound_dedup`, `principal_approvals`, `principal_conversation_seeds`, `principal_pending_attachments`, `principal_chat_turns`, `principal_chat_summaries`).
4. **`mypai-principal-gateway` Daemon (`:22085`, `mypai-principal-gateway.service`):**
   - Full implementation of [docs/mypai-architecture.md §5](mypai-architecture.md#5-phase-2--airtight-mypai-principal-gateway-specification-12700122085): SSE `:20888` reconnect + dedup, serialized REST `:20889` outbound + chunking + `Idempotency-Key`, strict `SIGNAL_OWNER_UUID` allowlist, deterministic priority ladder (Reactions → Quotes → Slash commands incl. `/workflow` [alias `/run`] → Optional Bare Single-Approval → Voice `🎙️` + Whisper `:20090` + dictated header → Attachment-Only 5 s grace + staging → 2.5 s/8 s Coalescer), atomic SQL approvals, `async` 3× retry + `wait` Postgres `LISTEN`, 10 s TTL reaper.
5. **LifeOS Principal Tools (Replacing Stock macOS iMessage / Tex):**
   - `lifeos-principal-mcp` (`principal_notify`, `principal_ask_approval`, `principal_start_conversation`) + `bin/principal-notify` CLI for Pulse/Vigil (`VIGIL_SEND=principal`).
   - Optional headless `OmpHooksBridge.ts` `PreToolUse` `ask` escalation to `POST :22085/v1/approvals` (`mode: "wait"`).

### Phase 2 Test Battery
- **Unit & Hermetic Integration (Mock `signal-cli` SSE/REST + Test Postgres DB):**
  - SSE reconnect replay dedup; unknown-sender / group-message / self-echo drop.
  - Concurrent double-tap approval race (callback fires strictly once); TTL expiry fail-closed; `risk='high'` rejecting bare `y`; question swipe-reply keeping approval `pending`.
  - Voice note Whisper transcription + `[Dictated via Signal voice note]` header + Whisper timeout fallback.
  - Attachment-only 5 s grace (caption arrives at 3 s → bundled; no caption → staged + deterministic ack); multi-bubble 2.5 s sliding / 8 s hard-cap coalescing.
  - Outbound > 3,500-char chunking + `Idempotency-Key` dedup.
- **Live Phone Smoke Test:** Receive `[AP-1]` on Signal, approve via 👍 reaction, send voice note + PDF attachment, verify Postgres audit rows and shared attachment path visibility inside `mypai`.

---

## Phase 3 — `Dagu` Workflow Engine (`:22080`)

**Goal:** Deploy `Dagu` as the slim Kestra replacement wired into Paseo, `local-router` (`:21080`), and `mypai-principal-gateway` (`:22085`).

### Deliverables
1. **Install & Supervise `dagu` (`dagu.service`, port `22080`):**
   - Canonical DAGs in `mypai/workflows/dagu/` synced to `~/.config/dagu/dags/`.
   - Enable Dagu's built-in MCP server (`dagu_read`, `dagu_change`, `dagu_execute`) in both `omp` and `agy`.
2. **Starter Production DAGs:**
   - **Multimodal `:21080` pipeline:** Audio/document ingest → Whisper `:20090` → Strata `:20080` (`queue` overlap policy, `concurrency = 1`) → TTS `:20095` / Principal notify.
   - **Hybrid `omp` + `agy` coding pipeline:** `paseo run` local `omp` scout/spec → **Dagu Human Approval Gate** (webhook → `:22085/v1/approvals`) → `paseo run` cloud `agy` implementation → local `omp` `@reviewer` + `make all` verification → Principal completion notice.
   - **Scheduled digest:** Feeds LifeOS `USER/MEMORY` and optionally triggers `POST :22085/v1/conversations/start`.
3. **Wire `/workflow <name>` (alias `/run <name>`)** in `mypai-principal-gateway` to Dagu's HTTP API.

### Phase 3 Test Battery
- **YAML Schema & Dry-Run Validation:** Lint/validate all DAGs in `mypai/workflows/dagu/`.
- **Concurrency Test:** Trigger 2 overlapping Strata DAG runs and verify strict `queue` serialization (zero concurrent `:20080` calls).
- **End-to-End Smoke:** Trigger hybrid DAG from Signal `/workflow`, approve human gate via Signal 👍, verify Paseo Web UI shows the spawned `omp`/`agy` runs live, and confirm Dagu RSS ≤ 50 MiB.

---

## Phase 4 (Last Milestone) — Continuous LifeOS Principal Chat & Syncthing Extension

**Goal:** Enable seamless, continuous Signal chat with LifeOS (Scenario 4) with 60-minute idle teardown (0 MiB `omp` RAM when idle), Postgres `pgvector` + `pgroonga` hybrid RRF recall on wake, in-flight `steer`-by-default (`/queue` `follow_up` / `/abort`) handling, and optional Syncthing principal folder watcher integration.

### Deliverables
1. **Chat Lifecycle Manager inside `mypai-principal-gateway`:**
   - State machine (`IDLE → WAKING → ACTIVE → RETAINING → IDLE`) with startup crash-recovery reconciliation.
   - **Wake + Recall:** Single-query Postgres CTE fusing `pgvector` HNSW + `pgroonga` over `principal_chat_summaries` + last 8–10 `principal_chat_turns` + optional `principal_conversation_seeds.context_ref`.
   - **Live Session:** Launches/drives `lifeos` (`omp --mode rpc` via Paseo) inside `mypai` sandbox, streams verbatim reply back to Signal, embeds (`:20082`) and persists turns in Postgres.
   - **In-Flight Handling:** `👀` reaction + RPC **`steer`** by default for extra messages or late-arriving attachments while Strata is busy (so the principal redirects immediately without waiting for a long turn); `/queue <msg>` → RPC `follow_up`; `/abort` → RPC `abort`.
   - **1h Sliding Idle Timer (or `/close` / `/new`):** Distills 5–8 bullet summary → embeds (`:20082`) → saves to `principal_chat_summaries` → cleanly shuts down `omp --mode rpc` so `OmpHooksBridge.ts` fires `SessionEnd` into native LifeOS `USER/MEMORY`.
2. **Optional Syncthing Principal Folder Channel:** Watch synced principal inbox/outbox folders in `mypai-principal-gateway` using the same dedup/staging pipeline.

### Phase 4 Test Battery
- **Unit & Integration:** State machine transitions (`IDLE → WAKING → ACTIVE → RETAINING → IDLE`), crash recovery on gateway restart, Postgres hybrid RRF recall accuracy (German compound words via `pgroonga` + semantic similarity via `pgvector`), in-flight `steer`-by-default / `/queue` `follow_up` / `/abort` without spawning a second `omp`.
- **Live End-to-End Smoke:** Send voice note + mid-turn redirect text + late image attachment → verify single `omp` session & immediate `steer` → trigger `/close` (and verify 1h idle timer) → confirm 0 MiB `omp` RAM + Postgres summary + `SessionEnd` hook → send follow-up referencing earlier topic and verify seamless continuity.
