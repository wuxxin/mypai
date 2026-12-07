# MyPAI Implementation Plan (Phases 0–5)

Step-by-step execution plan for [docs/phase-plan-architecture.md](phase-plan-architecture.md). Every phase leaves the system runnable, reversible, and backed by a **comprehensive automated test battery** (unit + hermetic integration + live smoke).

> [!IMPORTANT]
> **Pre-Implementation Gate for Every Python App:** Before writing code for any Python component (`sandbox-ctl`, `mypai-host-helper`, MCP servers, `mypai-principal-gateway`), present the proposed architecture and library choices to the principal and verify whether each dependency is available in **Arch official repos / AUR** vs. requiring a `uv` venv.
>
> **Cumulative Regression Gate for Every Phase:** Before signing off any phase $N$, re-run **all earlier phase checks (Phases $0 \to N$)** — unit tests, lint/typecheck, live MCP health, sandbox/secret checks, and service probes — to guarantee zero regressions before committing and writing the handoff document.

---

## Phase 0 — `sandbox-ctl` Python Rewrite, YAML Config (`mypai.yml`) & Unified Harness *(Done)*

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
   - Author canonical `mypai.yml` in repo root, migrate `~/.local/sandbox/omp` + `~/.local/sandbox/antigravity` into `~/.local/sandbox/mypai` with a safe backup/rollback procedure, and update `docs/host-topology.md` and `submodules/agents-shared/docs/tools/sandbox-ctl.md`.

### Phase 0 Test Battery
- **Unit (`pytest`):** YAML deep-merge, positive capabilities → `systemd` & `bwrap` flag generation, extendable `mounts`/`env`/`secrets`, `--mount` / `--secret` CLI parsing, multi-binary `argv[0]` dispatch, multi-GUI `.desktop` generation, `isolated_helper` unit generation & systemd dependency wiring (`Wants`/`After`/`PartOf`), `cmd_sudo` fail-closed checks.
- **Integration (Host / Relaxed Sandbox):** `sandbox-ctl selftest mypai` on both `systemd` and `bwrap` engines; in-memory `kpxc-secret` injection test (verifying secrets appear in child env and never in unit files); `isolated_helper` auto-start + socket visibility inside sandbox.
- **Cutover Smoke:** `omp --version`, `agy --version`, `antigravity` GUI launch, `Antigravity HotShell` launch, `lifeos`, `make bridge-test`, `make bridge-smoke`.

---

## Phase 1 — Shared Capability Spine & `peers-mcp` *(Done & Verified on `omp 19.4.3`; Paseo & `lifeos-mcp` Dropped)*

**Goal:** Give `omp` and `agy` shared local media (`local-tools`, `src/mypai/mcp/local_tools.py`, `bin/local-tools`) and unified native cross-harness visibility, live steering, and worker spawning (`peers-mcp`, `src/mypai/mcp/peers.py`, `bin/peers-mcp`) without Paseo's ~350–525 MiB Node overhead or redundant file-wrapper MCPs.

### Deliverables
1. **Architecture & Library Sign-off** for `local-tools` and `peers-mcp` (Arch system Python 3.14 packages: `python-mcp`, `python-httpx`, `python-pydantic`, `python-starlette`, `python-asyncpg` — zero new venvs). *(Done)*
2. **`local-tools` (`src/mypai/mcp/local_tools.py`, `bin/local-tools`):** Wraps `local-router` (`:21080`) for `list_media_models`, `transcribe_audio` (`:20090`), `speak_text` (`:20095`), `embed_text` (`:20082`), `generate_image` (`:20100`); registered in both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`. *(Done & verified live from `agy`)*
3. **`peers-mcp` (Unified Cross-Harness Mesh, Steering & Workers — Replaces Paseo):** *(Done & verified live)*
   - Native `~/.omp/run/daemon/daemon.sock` v3 `agents/room` client (live `roster` + `peer` pushes, mid-turn steering addressing remote main agent as `"Main"`, delivery receipts, `wait_reply` + `read_inbox`), plus live running Dagu LLM step visibility in `list_peers` (`<run_id>/workflow:<dag>:<step>`, `actable: false`, querying `/api/v1/dag-runs?status=1`).
   - Persistent steerable workers (`spawn_peer`: `omp --mode rpc` & `agy acp`) + ownership-gated `abort_peer` / `stop_peer` (external terminals protected unless `--role=admin`) + clean uniform JSON `run_once` (`ephemeral-omp` / `ephemeral-agy` via `omp -p --mode=json` & `agy -p --output-format stream-json`).
   - Explicit `--role=peer|resident|admin` policy (`gemini`=`peer`, `omp`/`lifeos`=`resident`, `admin`=unrestricted opt-in) with `--allow-lifeos-delegate` / `PEERS_ALLOW_LIFEOS_DELEGATE=1` (`~/agent-shared` allowed / `~/agent-private` blocked in `--scope=sanitized`). Excluded from headless/ephemeral runners (`ephemeral-omp`, `ephemeral-lifeos`, `ephemeral-agy`, `claude-shim.py`, and spawned `omp` children).
   - Paseo and redundant `lifeos-mcp` cleanly removed from `mypai.yml`, MCP configs, and repo.

### Phase 1 Test Battery *(Passing)*
- **Unit / Contract:** `make all` (`29/29` baseline Phase 1 Python unit tests incl. multi-perspective `test_peers_mcp.py` over real mock Unix socket `daemon.sock` + `omp-rpc` + `agy-acp` + `run_once` + role/ownership gate, `test_local_media_mcp.py`, `test_claude_shim.py`; `24/24` baseline `OmpHooksBridge` tests incl. parallel tool-call regression for `omp >= 19.4.2`).
- **Live Integration:** Verified `local-tools` (`list_media_models`, 15 models), `peers-mcp` (`list_peers` live mesh discovery + 3-part live `antigravity-gui` ↔ terminal `lifeos` protocol: if no `lifeos` terminal is running, ask the user to start one, then verify (1) sync `send_peer(wait_reply=true)` reply, (2) async `send_peer(wait_reply=false)` reply via `read_inbox`, and (3) async instruction for the `lifeos` agent to sleep 5 s and initiate a fresh peer send back to `antigravity-bridge` on its own behalf), and `make bridge-smoke`.

---

## Phase 2 — `mypai-principal-gateway` (`:22085`), Postgres `:5432` & Signal/Syncthing Alignment *(Done & Verified Live)*

**Goal:** Build the deterministic, 0-LLM **Principal Gateway** backed by PostgreSQL (`:5432`, `pgvector` + `pgroonga`) covering notifications, atomic approvals, proactive LifeOS conversation seeds, shared attachment staging, and Whisper voice transcription — and evaluate migrating `signal-ctl` and `syncthing` into standard `sandbox-ctl` YAML configs (or `isolated_helper`).

### Deliverables
1. **Architecture & Library Sign-off** for `mypai-principal-gateway`: **Python 3.14** using Arch system packages (`python-starlette`, `python-asyncpg`, `python-httpx`, `python-pydantic`, + `uvicorn` from Arch repos; zero new `uv` venvs). *(Approved 2026-12-04)*
2. **Signal & Syncthing Sandbox Alignment:**
   - Ensure `signal-cli` / `signal-cli-rest-api` and `mypai-principal-gateway` share a dedicated attachment mount path (e.g. `~/agent-shared/inbox/signal`).
   - Evaluate migrating `signal-ctl` and `syncthing` systemd setups to declarative `sandbox-ctl` YAML configs (or `isolated_helper`) for uniform management and shared mounts.
3. **PostgreSQL Provisioning (`mypai_gateway` on `:5432`):**
   - Enable `vector` + `pgroonga`, apply migrations (`001_initial.sql`: `principal_inbound_dedup`, `principal_approvals`, `principal_conversation_seeds`, `principal_pending_attachments`, `principal_chat_turns`, `principal_chat_summaries`; `002_polls.sql`: `principal_polls`).
4. **`mypai-principal-gateway` Daemon (`:22085`, `mypai-principal-gateway.service`):**
   - Full implementation of [docs/phase-plan-architecture.md §5](phase-plan-architecture.md#5-phase-2-airtight-mypai-principal-gateway-specification-12700122085): SSE `:20888` reconnect + dedup, serialized REST `:20889` outbound + 3,500-char chunking + `Idempotency-Key`, strict `SIGNAL_OWNER_UUID` allowlist, deterministic priority ladder (Reactions → Quotes → Slash commands incl. `/workflow` [alias `/run`] → Optional Bare Single-Approval → Voice `🎙️` + Whisper `:20090` + dictated header → Attachment-Only 5 s grace + staging → 2.5 s/8 s Coalescer), atomic SQL approvals, `async` 3× retry + `wait` Postgres `LISTEN`, 10 s TTL reaper.
   - Signal UX & Polls (`002_polls.sql`, `/v1/polls`): native Signal polls via `signal-cli 0.14.10` JSON-RPC (`sendPollCreate` / `sendPollTerminate` on `:20888/api/v1/rpc` with `no-multi` / `poll-timestamp`, single-choice vote auto-close + TTL default auto-close with immediate `reap_expired()` on `wait_for_resolution` timeout); Signal `||spoiler||` (`--spoiler` + `<details>` → `||...||`) keeping executive abstracts above Signal's observed ≈750–800-char (~18-line) "Weiterlesen" fold; `POST /v1/conversations/start` defaulting to `--markdown` (`text_mode="styled"`).
5. **LifeOS Principal Tools (Replacing Stock macOS iMessage / Tex):**
   - `principal-mcp` (`src/mypai/mcp/principal.py`, `bin/principal-mcp`: `principal_notify`, `principal_ask_approval`, `principal_ask_poll`, `principal_list_approvals`, `principal_start_conversation`, `principal_react`, `principal_gateway_health`) + `bin/principal-{notify,approval,poll}` CLIs for Pulse/Vigil (`VIGIL_SEND=principal`) and Dagu steps.
   - Optional `OmpHooksBridge.ts` approval escalation to `POST :22085/v1/approvals` (`mode: "wait"`): covers both headless `PreToolUse` `ask` and interactive `tool_approval_requested` via `omp >= 19.4.3`'s programmatic approval-answering API (`#21356`, first answer — terminal or Signal — wins and closes the terminal dialog).

### Phase 2 Test Battery
- **Unit & Hermetic Integration (Mock `signal-cli` SSE/REST + Test Postgres DB):**
  - SSE reconnect replay dedup; unknown-sender / group-message / self-echo drop.
  - Concurrent double-tap approval race (callback fires strictly once); TTL expiry fail-closed; `risk='high'` rejecting bare `y`; question swipe-reply keeping approval `pending`.
  - Voice note Whisper transcription + `[Dictated via Signal voice note]` header + Whisper timeout fallback.
  - Attachment-only 5 s grace (caption arrives at 3 s → bundled; no caption → staged + deterministic ack); multi-bubble 2.5 s sliding / 8 s hard-cap coalescing.
  - Outbound > 3,500-char chunking + `Idempotency-Key` dedup.
- **Live Phone Smoke Test:** Receive `[AP-1]` on Signal, approve via 👍 reaction, send voice note + PDF attachment, verify Postgres audit rows and shared attachment path visibility inside `mypai`.

---

## Phase 3 — `Dagu` Workflow Engine (`:22080`) *(Done & Verified Live)*

**Goal:** Deploy `Dagu` v2.28.1 as the slim Kestra replacement wired into `local-router` (`:21080`), `mypai-principal-gateway` (`:22085`), and unified Tier B `ephemeral-{omp,lifeos,agy}` runs.

### Deliverables
1. **Install & Supervise `dagu` (`mypai.service` sidecar, port `22080`):**
   - Source-built `dagu` v2.28.1 Arch PKGBUILD in `submodules/aur-packages/dagu/` (with `/usr/share/doc/dagu/` docs & skills).
   - Canonical config & DAGs in `workflows/dagu/` (`config.yaml`, `base.yaml` defining `consts`: `PRINCIPAL_GATEWAY`, `LOCAL_ROUTER`, `DAGU_URL` + shared `PRINCIPAL_GATEWAY_TOKEN` secret) synced to `~/.config/dagu/` (`local` `max_concurrency: 1` and `cloud` `max_concurrency: 2` queues; KeePassXC Basic Auth via `kpxc://mypai/mypai@dagu.localhost`).
   - Registered Dagu's built-in MCP server (`dagu_read`, `dagu_change`, `dagu_execute`) via uniform `workflow-mcp` (`src/mypai/mcp/workflow.py`, `bin/workflow-mcp`) stdio bridge in both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`.
   - Verified all 4 renamed MCP servers (`local-tools`, `peers-mcp`, `principal-mcp`, `workflow-mcp`) and modules (`mcp/local_tools.py`, `mcp/workflow.py`, `gateway/workflow.py`) live with zero remaining old aliases.
2. **Unified 3-Tier Execution, Tier B Ephemeral Wrappers & `OMP_VOICE` Hygiene:**
   - Added `bin/ephemeral-agy` (`AGY_EPHEMERAL=1` so `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast while keeping `local-tools`); aligned `bin/ephemeral-lifeos` (`memory.backend: off`); hardened Tier A `bin/claude-shim.py` (`--no-judge --no-spotlight --only-mcp=local-tools`, `OMP_EPHEMERAL=1`); routed `peers-mcp:run_once` through canonical `ephemeral-omp`/`ephemeral-agy`; silenced `VoiceCompletion.hook.ts` automatically on `OMP_EPHEMERAL=1`.
3. **Modernized Starter Production DAGs (`workflows/dagu/dags/`, HTTPie `http` + `jq` + `principal-{notify,approval}`):**
   - **`multimodal-ingest.yaml`** (`queue: local`): Audio/document ingest → Whisper `:20090` → Strata `:20080` (`max_concurrency: 1`) → optional Kokoro TTS `:20095` / `bin/principal-notify` (`--markdown`, `--spoiler`, structured cards).
   - **`hybrid-coding.yaml`** (`queue: local`): `ephemeral-omp` scout/spec → **bidirectional native Dagu `approval:` gate** (`dagu://` async callback ↔ `:22085/v1/approvals`) → `ephemeral-agy` implementation (`--output-format stream-json --dangerously-skip-permissions --print-timeout 5m`) → `ephemeral-omp` review + `make all` → `bin/principal-notify`.
   - **`daily-digest.yaml`** (`queue: local`, daily `0 8 * * *` cron): Silent `ephemeral-lifeos` synthesis → `POST :22085/v1/conversations/start` (defaulting to `--markdown` / `text_mode="styled"`).
4. **Wired `/workflow` (alias `/run`), `/workflow list`, `/status` active runs, and bidirectional `dagu://` approval callbacks** in `mypai-principal-gateway` (`src/mypai/gateway/workflow.py`), plus `peers-mcp` `list_peers` visibility into running Dagu LLM steps (`<run_id>/workflow:<dag>:<step>`, `actable: false`, via `/api/v1/dag-runs?status=1`).

### Phase 3 Test Battery *(Passing)*
- **YAML Schema & CI Gate:** `dagu validate` (3/3 DAGs clean), `52/52` Python unit/Postgres tests + `26/26` `OmpHooksBridge` tests + `ruff` + `ty` + `shellcheck` + `make docs` passing.
- **Concurrency Test:** Triggered overlapping Strata DAG runs and verified strict `queue` serialization (zero concurrent `:20080` calls).
- **Live End-to-End Smoke:** Verified `hybrid-coding` 5/5 live end-to-end (`035A0kaNf6xiA9oYnCIcTg`) from Signal `/workflow` through bidirectional 👍 approval, `ephemeral-agy` implementation, `ephemeral-omp` review, and `principal-notify`; verified `daily-digest` on 08:00 cron; verified `principal_ask_poll` / `/v1/polls` live vote auto-close (`PL-19E8614B`) and TTL default auto-close (`PL-12FBC46B` + immediate `reap_expired()` on `wait_for_resolution` timeout); verified `workflow-mcp` (`dagu_read`) and `peers-mcp` (`list_peers`) live visibility.

### Phase 3 Lessons Learned
- **Dagu REST `status` filter is numeric (`status=1` for running):** passing `status=running` returns HTTP `400`.
- **`agy` MCP recursion & 90 s hang:** `agy --settings` rejects `mcpServers`; `ephemeral-agy` exports `AGY_EPHEMERAL=1` so `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast while keeping `local-tools`.
- **`agy` CLI flags & `--mode auto`:** all flags (`--output-format stream-json`, `--dangerously-skip-permissions`, `--print-timeout 5m`) must precede `-p "<prompt>"`; `--mode auto` is unavailable on this account, so post-approval headless coding uses `--dangerously-skip-permissions`.
- **`agy` OAuth & `dbus: false` boundary:** `agy` stores its JSON OAuth token in GNOME Keyring over D-Bus (`org.freedesktop.secrets`), with `composite_token_storage.go` file fallback when logged in without D-Bus; `mypai.service` stays `dbus: false`, and clean headless `agy` credential/keyring handling is deferred to Phase 5 (`service-split` / `isolated_helper`).
- **`omp --only-mcp=` trap:** empty `--only-mcp=` disables the allow-list (loads all MCPs); always pass `--only-mcp=local-tools` (or `--no-tools`).
- **Signal "Weiterlesen" (≈750–800 chars / ~18 lines) & spoilers:** keep 3,500-char chunking while placing a short executive abstract up top and verbose details in `||spoiler||` (`--spoiler` / `<details>` → `||...||`).

---

## Phase 4 — Continuous LifeOS Principal Chat *(Done)*

**Goal:** Enable seamless, continuous Signal chat with LifeOS (Scenario 4) backed by declarative `gateway.sessions` in `mypai.yml`, `NamedSessionManager`, shared `OmpRpcProcess` (`16 MiB` stream buffer), 60-minute idle teardown (`0 MiB` `omp` RAM when idle), Postgres `pgvector` + `pgroonga` hybrid RRF recall on wake, `role='system'` gateway event continuity, and in-flight `steer`-by-default (`/queue` `follow_up` / `/abort`) handling. *(Syncthing principal folder watching is deferred to Phase 5.)*

### Deliverables
1. **Declarative `gateway.sessions`, `NamedSessionManager` & Shared `OmpRpcProcess`:**
   - `mypai.yml` (`hooks.install` → `~/.config/mypai/mypai.yml`) declares `gateway.sessions` (including `unload_on_idle`, `turn_timeout_seconds`, `peers_role`, `start: on_demand|always`, `restart_on_crash`) as the single explicit source of truth (no silent fallback to hidden defaults).
   - `NamedSessionManager` (`src/mypai/gateway/sessions.py`) manages `kind: chat` (`LifeOSChatController`) and `kind: agent` (`ManagedAgentSession`) entries, runs the 30 s supervisor crash-backoff loop, exposes Bearer-authenticated `/v1/sessions` / `/v1/sessions/{name}` / `/v1/sessions/{name}/start` / `/v1/sessions/{name}/stop` routes (contrasting with minimal unauthenticated `GET /health`), and populates `peers-mcp:list_peers` via `PRINCIPAL_GATEWAY_TOKEN`.
   - `OmpRpcProcess` (`src/mypai/gateway/rpc_process.py`) provides shared `--rpc` subprocess lifecycle, `16 MiB` (`RPC_STREAM_LIMIT_BYTES`) stream buffering, continuous async `stderr` draining, sliding idle timers, `MYPAI_PRINCIPAL_SOURCE` child env attribution, and graceful `stdin` EOF shutdown.
   - `omp/agent/mcp.json` passes `["--scope=local"]` without hardcoded `--role=resident`, letting `PEERS_ROLE` (e.g., `bin/lifeos --peers-role admin`) take effect cleanly.
2. **`LifeOSChatController` & Single Entrypoint (`bin/lifeos`):**
   - Lifecycle state machine (`IDLE → WAKING → ACTIVE → RETAINING → IDLE`) in `src/mypai/gateway/chat.py`, launching `bin/lifeos --rpc --name principal-chat --session-id <uuid> --quiet --peers-role admin --append-prompt-text <SIGNAL_CHAT_PREAMBLE> --no-title --no-judge --no-spotlight` (`PEERS_ROLE=admin`; finer coordinator/role split deferred to Phase 5).
   - Named session `principal-chat` joins `daemon.sock` so it is always visible in `peers-mcp:list_peers` and 0-LLM `/status` live mesh probes (`_read_live_mesh_peers()`).
   - **Startup crash recovery (`reconcile_orphaned_sessions()`):** Automatically summarizes any unsummarized past sessions via `:21080/v1/chat/completions` (`router_base_url`).
3. **Wake, Hybrid RRF Recall & Gateway Event Ledger:**
   - Single-query Postgres CTE (`GatewayDatabase.hybrid_rrf_recall()`) fusing `pgvector` HNSW + `pgroonga` (using `pgroonga_query_escape()`) over `principal_chat_summaries` + `principal_chat_turns` (with automatic `pgroonga`-only fallback when `:20082` embeddings are unavailable), plus recent turns and optional `principal_conversation_seeds.context_ref` / pending approval context.
   - **Gateway `role='system'` ledger:** Slash commands, Signal approval/poll resolutions, `POST /v1/notify`, `POST /v1/approvals`, `POST /v1/polls`, and `POST /v1/conversations/start` record `role='system'` rows in `principal_chat_turns` tracked via `last_seen_turn_id` watermark and injected as `[Gateway activity since last message]` so `principal-chat` never runs blind to gateway-handled actions.
4. **Output Contract, Reactions, Typing & Idle Teardown:**
   - **`principal_notify`-first output contract:** `principal-chat` replies via `principal_notify` (or `principal_ask_poll`, attributed strictly when `source == chat.name` via `MYPAI_PRINCIPAL_SOURCE`) and uses `principal_react` (`POST /v1/reactions`, 7th `principal-mcp` tool) sparsely (`⏳`/`🔍` for slow turns, since Signal Mobile buzzes on reactions). Regular assistant text stays internal unless `principal_notify` was skipped, in which case the controller delivers `format_markdown_for_signal(raw_text)` as a fallback safety net.
   - **Live typing indicators:** Pulses `PUT :20889/v1/typing-indicator/{account}` every `10 s` while generating and clears with `DELETE` on completion/shutdown.
   - **In-flight handling:** `👀` reaction + RPC **`steer`** by default for extra messages or late-arriving attachments while busy; `/queue <msg>` → RPC `follow_up`; `/abort` → RPC `abort`.
   - **60m Sliding Idle Timer (or `/close` / `/new`):** Requests 5–8 bullet JSON `SUMMARY_PROMPT` → embeds (`:20082`) → saves to `principal_chat_summaries` → closes `stdin` cleanly so `OmpHooksBridge.ts` fires `SessionEnd` into native LifeOS `USER/MEMORY`.

### Phase 4 Test Battery *(Passing)*
- **Unit & Integration:** `NamedSessionManager` & `/v1/sessions*` lifecycle (`start: always` supervisor, `/stop` manual pause, disabled `409`, minimal `/health` vs authenticated `/v1/sessions`), `OmpRpcProcess`, `MYPAI_PRINCIPAL_SOURCE` turn attribution, `PEERS_ROLE` precedence in `peers-mcp`, `IDLE → WAKING → ACTIVE → RETAINING → IDLE` transitions, startup crash recovery via `:21080/v1/chat/completions`, Postgres hybrid RRF recall (with `pgroonga_query_escape()` and `pgroonga`-only fallback), `role='system'` event ledger watermark, `principal_notify`-first + fallback delivery, `POST /v1/reactions` / `principal_react`, typing indicator `PUT`/`DELETE`, 0-LLM `/status` `daemon.sock` probe, and in-flight `steer` / `follow_up` / `abort`.
- **Live End-to-End Smoke:** Voice note + mid-turn redirect + late image attachment → single `principal-chat` session (`list_peers`) & immediate `steer` → `/close` / 60m idle teardown → `0 MiB` `omp` RAM + Postgres summary + `SessionEnd` hook → follow-up wake recalling prior context.

---

## Phase 5 — LifeOS Recanonicalization, User-Repo Cleanup, TS/Node Migration, Syncthing Watcher, Reintegration & Service/Secrets Hardening

**Goal:** Run an early repo-wide naming consistency audit and MCP/launcher cleanup, rebuild a clean hash-verified canonical LifeOS installation and overlay system, declutter the private user git repository, establish a clean TypeScript + `node_modules` dependency structure, make `bin/lifeos` CWD-flexible, reintegrate LifeOS & Pulse onto all Phase 1–4 capabilities (`Dagu`, `:22085`, `:21080`, `peers-mcp`) with low-overhead signal gathering and a finer `PEERS_ROLE` split, close Phase 4 → Phase 5 gateway/RPC ownership and cold-wake optimization gaps, add the Syncthing drop-folder watcher, harden service splits (evaluating cohesive principal-I/O unit pairing, a split-out `org.freedesktop.secrets` D-Bus proxy for headless `agy` OAuth, and presence-aware desktop notifications/`ask`/`approve` routing) with login-delayed KeePassXC secret startup, and resolve Signal cookie handling plus `omp ask` / anti-clutter poll UX.

### Deliverables

1. **Architectural Possibility-Space Research & Early Naming Consistency Audit (Do First):**

    - **Research before deciding:** Start Phase 5 by researching the architectural possibility space across the key design choices — checking what actually works cleanly and how it works on Arch/GNOME/`sandbox-ctl` before locking in any topology. In particular, evaluate whether a **combined `mypai-desktop-bridge`** (handling AFK presence, GNOME notifications, interactive desktop `ask`/`approve`, and scoped `org.freedesktop.secrets` proxying under one host bridge) is simpler and cleaner than splitting out a separate `mypai-dbus-secrets-proxy` unit, alongside the principal-I/O service-split boundaries and `omp --mode=rpc` native MCP / cold-wake options.
    - Spawn a cheap naming-research agent (`flash` / `flash_lite`) early in Phase 5 to audit the whole repository (`bin/`, `src/`, `omp/`, `gemini/`, `workflows/`, `mypai.yml`, `docs/`) for naming inconsistencies, alongside the known wishes below.
    - Rename `bin/local-tools` → `bin/local-tools-mcp` so every MCP server binary in `bin/` uniformly ends with `-mcp` (`local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`).
    - Drop the redundant `-mcp` suffix from `mcpServers` keys (`local-tools`, `peers`, `principal`, `workflow`) in both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`, replace hardcoded `/home/wuxxin/.local/bin/...` `command` paths in `gemini/config/mcp_config.json` with bare `PATH`-resolved binary names (matching `omp/agent/mcp.json`), and update all references across `bin/`, `src/`, `omp/`, `gemini/`, `workflows/`, `mypai.yml`, and `docs/`.

2. **Fresh Canonical LifeOS Install & Hash-Based Overlay Detection:**

    - Generate and maintain a canonical SHA-256 hash manifest of the upstream LifeOS repository (`tools/` script) so drift/overlay checks run in milliseconds against the manifest instead of full tree diffs.
    - Perform a clean canonical LifeOS install and interactively decide with the principal how to reintegrate each detected non-canonical file (`src/omp-lifeos-overlay/` vs. upstream vs. retire).

3. **Interactive User Files & Private Git Repo Cleanup (`~/agent-private/lifeos`):**

    - Interactively audit `~/agent-private/lifeos` with the principal to separate durable files (TELOS, curated memory, user config, active projects) from noisy history/logs/caches/ephemeral state.
    - Tighten `.gitignore` and clean tracked noise so `~/agent-private/lifeos` git history stays signal-rich and low-noise.

4. **Runtime Dependency Audit & Clean TS / `node_modules` Structure:**

    - Build automated detection mapping which LifeOS modules, hooks, and scripts require which `node_modules`, Bun APIs, or external runtimes.
    - Migrate `mypai` to a clean, reproducible TypeScript + `node_modules` layout (clear package/workspace boundaries, pinned lockfile, deterministic install hook).

5. **Full Reintegration Across Phases 1–4, `bin/lifeos` CWD Flexibility & Low-Overhead Signal Gathering:**

    - Rewire LifeOS & Pulse channels (Vigil, notifications, approvals, scheduled workflows, voice/media) onto `mypai-principal-gateway` (`:22085`), `Dagu` (`:22080`), `local-router` (`:21080`), and `peers-mcp` (`daemon.sock`), removing legacy/redundant glue.
    - Make `bin/lifeos` work cleanly from arbitrary caller working directories instead of hardcoding `--cwd "$LIFEOS_CWD"` / changing into the LifeOS user directory, while keeping LifeOS context, hooks, skills, and `LIFEOS_DIR` / `LIFEOS_CONFIG_DIR` resolution working properly.
    - **Low-overhead overlay signal gathering (Signal & Pulse):** Ensure all signals gathered by Signal and Pulse use a clean, simple overlay implementation that avoids hampering performance or burning CPU with ineffective polling (disable per-minute `statusline-refresh` and macOS-only pagers such as `SchedulerWatch.ts` and `CloudPager.ts`, replacing poll loops with event-driven hooks or lightweight caches).
    - Replace `principal-chat`'s temporary `PEERS_ROLE=admin` with a finer coordinator/role split.

6. **Phase 4 → Phase 5 Gateway/RPC Ownership Cleanup & Performance Optimization:**

    - **Gateway vs. sidecar ownership boundaries:** Keep interactive `principal-chat` (`LifeOSChatController`) in `mypai-principal-gateway`; move always-on non-chat daemons (such as `principal-controller`) out of gateway-hosted `NamedSessionManager` supervision into dedicated `systemd` / `sandbox-ctl` sidecar units for native `journald` logging, cgroups, and restart backoff; route `peers-mcp` named-session wake/stop through authenticated `POST /v1/sessions/{name}/start` and `/stop` (instead of raw `SIGTERM`); unify `peers.py`'s `ManagedPeerManager` onto the shared `OmpRpcProcess` helper with async `peers-mcp:list_peers` gateway queries; evaluate moving `gateway.sessions` into a dedicated `gateway.yml` vs. `mypai.yml`; and evaluate separating gateway operational events from `principal_chat_turns` if the shared ledger becomes noisy.
    - **Cold-wake prompt & RPC tool-call optimization:** Audit LifeOS `SessionStart` hooks, system prompt, and skill catalog for `principal-chat` to trim cold-wake prompt bloat (~18.9k tokens / `12.7 s` prefill on Turn 1); evaluate direct native MCP tool invocation vs. `bash` CLI rounds in `omp --mode=rpc`; and implement eager `antigravity-bridge` mesh connect on `peers-mcp` startup (or graceful empty-bridge handling when `antigravity-bridge` is absent).

7. **Syncthing Principal Drop-Folder Watcher (Option A, Deferred from Phase 4):**

    - Watch synced principal drop folders via Linux `inotify` inside `mypai-principal-gateway`, reusing `ChannelAdapter`, `MediaPipeline`, and `principal_inbound_dedup`.
    - Guard explicitly against **resync storms** (startup watermark, event coalescing/batching, and rate-limited summary notifications instead of 1-notify-per-file when a phone reconnects or Syncthing re-indexes).

8. **Service Split Rethink, Principal-I/O Pairing, Dedicated `agy` Secrets Proxy & Login-Delayed Secrets:**

    - Re-evaluate `mypai.service` vs. dedicated systemd user units (who owns Pulse, `mypai-principal-gateway`, `Dagu`, and helpers; least-privilege secret & mount scopes per unit), specifically evaluating pairing `signal-cli`, `signal-cli-rest-api`, and `syncthing` together with `mypai-principal-gateway` as one cohesive **principal-I/O component/unit boundary** for clean separation.
    - **Dedicated `org.freedesktop.secrets` D-Bus proxy for headless `agy` (working name `mypai-dbus-secrets-proxy`):** Treat headless `agy` access to `org.freedesktop.secrets` as an important Phase 5 requirement (replacing or complementing the earlier open question around `composite_token_storage.go`), implemented as its own minimal-privilege split-out component (e.g., `xdg-dbus-proxy` or a scoped proxy socket exposing *only* `org.freedesktop.secrets` for headless `agy` OAuth) rather than bundling secret-service access into the desktop UI/presence bridge, while keeping `mypai.service` `dbus: false`.
    - Extend `sandbox-ctl`'s host secret service (`*-secrets.service`) and boot startup so `mypai` and related services start with a **~1-minute post-login delay** (e.g., systemd user timer / delayed startup target + graceful KeePassXC unlock wait/backoff) instead of aborting or failing when KeePassXC is not yet unlocked at login.

9. **Desktop Presence, Notifications & Interactive `ask`/`approve` Bridge (`isolated_helper` / working name `mypai-desktop-helper`, final name TBD):**

    - Implement the host desktop bridge (`isolated_helper` / working name `mypai-desktop-helper` via `bin/mypai-host-helper.py` / `mypai-helper.service`; final name such as `mypai-desktop-bridge` vs. `mypai-desktop-helper` / `mypai-desktop-channel` to be confirmed with the principal during Phase 5 kickoff) exposing a narrow Unix socket (`$XDG_RUNTIME_DIR/mypai-helper/helper.sock` or final component socket path) into the sandbox with zero full host D-Bus or `org.freedesktop.secrets` exposure.
    - Provide **principal active/away/AFK presence** queries and opt-in **GNOME desktop notifications** (`org.freedesktop.Notifications`) over the Unix socket, plus investigate/implement an optional **desktop `ask`/`approve` API** matching `mypai-principal-gateway`'s approval/poll semantics (e.g., GNOME notification action buttons or a lightweight interactive desktop prompt) so `:22085` routes notifications and `ask`/approve prompts to the desktop when the principal is **not AFK** and falls back to Signal when AFK (or when unanswered).

10. **Signal Investigation (`signal-cli` Cookie Handling) & Poll UX (`harness.structured_ask` Bridge + Anti-Clutter):**

    - **Signal cookie handling investigation:** Investigate missing cookie handling in the current Signal (`signal-cli` / `signal-cli-rest-api`) implementation and document/fix session cookie persistence or auth state handling if needed.
    - **Feature-level `harness.structured_ask` → `principal_ask_poll` bridge:** Intercept/bridge `omp`'s multiple-choice `ask` (`harness.structured_ask`) in headless/RPC `principal-chat` mode into native Signal polls (`principal_ask_poll`) returning structured selections, keeping interactive TUI `ask` untouched.
    - **Multi-select 👍 finalization in `router.py` / `polls.py`:** Keep single-select polls auto-finalizing immediately on tap, and extend `router.py` and `polls.py` so multi-select polls accumulate taps freely and finalize immediately when the principal reacts **👍** to the poll message (with TTL expiry as fallback).
    - **Anti-clutter `remote-delete` & split outcome UX in `SignalChannel`:** Add `DELETE /v1/remote-delete/{number}` (`{"recipient": "<uuid>", "timestamp": <sent_ts>}`) support in `SignalChannel` as an opt-in/configurable alternative to `terminate_poll` (avoiding the `"Umfrage beendet"` system banner), paired with a compact `🟢` gateway outcome bubble for `wait`/Dagu workflow polls and direct auto-continue (`follow_up` if busy, new turn if idle) into `principal-chat` for chat polls.

### Phase 5 Test Battery

- **Naming, MCP Config & `bin/lifeos` CWD Check:** Verify `bin/local-tools-mcp`, renamed `mcpServers` keys (`local-tools`, `peers`, `principal`, `workflow`) in `omp/agent/mcp.json` and `gemini/config/mcp_config.json`, bare `PATH` resolution in `gemini/config/mcp_config.json`, and launching `bin/lifeos` from arbitrary caller CWDs while retaining LifeOS context, hooks, and skills.
- **Canonical Hash & Overlay Verification:** Verify SHA-256 manifest generation and low-cost drift detection catch modified/added/deleted files accurately; verify `make overlay-test`, `make bridge-test`, and `make bridge-smoke` after recanonicalization.
- **TS / Dependency Audit:** Verify dependency scanner reports exact `node_modules` / runtime usage per LifeOS module and clean-room `bun install` / typecheck succeeds with zero missing packages.
- **User Repo Hygiene & Low-Overhead Signal/Pulse:** Verify `git status` in `~/agent-private/lifeos` stays clean across normal LifeOS/Pulse runs (no ephemeral history/log churn) and confirm zero per-minute `statusline-refresh` / macOS pager spam or polling CPU burn across Signal and Pulse overlays.
- **Gateway Ownership, RPC & Cold-Wake Optimization Tests:** Verify `principal-controller` sidecar supervision, authenticated `peers-mcp` `/v1/sessions/{name}/{start,stop}`, unified `OmpRpcProcess` in `peers.py` + async `list_peers`, eager `antigravity-bridge` connect (and graceful empty-bridge handling), and measured reductions in `principal-chat` cold-wake token count / prefill latency and native MCP tool invocation rounds.
- **Syncthing Drop-Folder Watcher Test:** Verify `inotify` drop-folder ingestion via `ChannelAdapter` + `MediaPipeline` + `principal_inbound_dedup`, and confirm startup watermark, coalescing, and rate-limited summaries prevent resync storms.
- **Delayed Login, Secret Startup & Scoped `agy` Secrets Proxy Test:** Simulate locked KeePassXC at login + 1-minute delayed startup timer; verify `*-secrets.service` waits/delays cleanly, brings up all split services (including cohesive principal-I/O units) once KeePassXC is unlocked, and verifies the split-out `mypai-dbus-secrets-proxy` grants headless `agy` OAuth access to `org.freedesktop.secrets` while `mypai.service` keeps `dbus: false` (and the desktop bridge has zero secret-service exposure).
- **Desktop Presence, Notifications & `ask`/`approve` Bridge Test:** Verify the desktop bridge Unix socket reports `active`/`away` presence cleanly inside the sandbox, delivers an opt-in GNOME desktop notification (and interactive desktop `ask`/`approve` prompt if enabled) when the principal is not AFK, and falls back to Signal when AFK or unanswered.
- **Signal Cookie, `harness.structured_ask` & Anti-Clutter Poll UX Test:** Verify Signal (`signal-cli` / `signal-cli-rest-api`) cookie-handling findings/fix, plus unit and integration tests covering `harness.structured_ask` → `principal_ask_poll` round-trip in RPC mode (TUI `ask` unaffected), single-select immediate tap vs. multi-select multi-tap + **👍** reaction finalization (and TTL fallback) in `router.py`/`polls.py`, `SignalChannel` `DELETE /v1/remote-delete/{number}` cleanup vs. `terminate_poll`, and split outcome routing (`🟢` summary bubble for `wait`/Dagu polls vs. `principal-chat` `follow_up`/new turn auto-continue).
