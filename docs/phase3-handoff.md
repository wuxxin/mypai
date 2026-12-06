# Phase 3 Wrap-Up & Phase 4 Handoff — `Dagu` Workflow Engine (`:22080`), `workflow-mcp`, Unified Tier B Wrappers & Cumulative Regression Suite

- **Status of Phase 0:** **COMPLETE & VERIFIED** (`sandbox-ctl` Python + `mypai.yml`, native `sandbox-ctl secret` replacing retired `kpxc-secret`, `mypai-secrets.service` host oneshot KeePassXC loader; `9/9` tests + `make docs` passing).
- **Status of Phase 1:** **COMPLETE & VERIFIED** (`local-tools` 15 models on `:21080` + `peers-mcp` `daemon.sock` live mesh & Pulse health; 3-part live `antigravity-gui` ↔ terminal `lifeos` sync/async/5 s-delayed peer-initiated send verified).
- **Status of Phase 2:** **COMPLETE & VERIFIED** (`mypai-principal-gateway` `:22085`, PostgreSQL 18 `:5432` `pgvector`+`pgroonga`, Signal SSE/REST, `principal-mcp`, bidirectional `OmpHooksBridge` approvals).
- **Status of Phase 3:** **COMPLETE & VERIFIED LIVE** (`dagu` v2.28.1 source-built Arch PKGBUILD, `mypai.service` sidecar on `:22080`, KeePassXC fail-closed Basic Auth, all 4 renamed MCP servers [`local-tools`, `peers-mcp`, `principal-mcp`, `workflow-mcp`] verified live, global `local`/`cloud` queues verified strictly serialized, bidirectional `dagu://` Signal ↔ Web UI `approval:` gates verified live, `hybrid-coding` 5/5 live end-to-end `035A0kaNf6xiA9oYnCIcTg`, `daily-digest` verified on 08:00 cron, `principal_ask_poll` / `/v1/polls` live vote auto-close `PL-19E8614B` & TTL default auto-close `PL-12FBC46B`; final CI: `52/52` Python unit/Postgres tests + `26/26` `OmpHooksBridge` tests + `ruff` + `ty` + `dagu validate` (3/3) + `shellcheck` + `make docs` passing).

---

## 1. Authoritative References (Read First in New Session)

1. [AGENTS.md](../AGENTS.md) — Repo layout, discipline, and cumulative phase regression gate.
2. [docs/phase-plan-architecture.md](phase-plan-architecture.md) — Full Phases 0–5 architecture.
3. [docs/phase-plan-implementation.md](phase-plan-implementation.md) — Phases 0–5 deliverables, test batteries & cumulative regression rule.
4. [docs/host-topology.md](host-topology.md) — Complete unified port map (MyPAI Plane + Host Inference/Integration Plane from `submodules/agents-shared/README.md`).
5. [docs/diagrams.md](diagrams.md) — Mermaid architecture diagrams (system overview & 5 focused detail views).

---

## 2. Current Environment State (Post-Phase 3)

- **`Dagu` v2.28.1 (`127.0.0.1:22080`, `mypai.service` sidecar):**
  - Packaged from source in `submodules/aur-packages/dagu/` (`PKGBUILD`, `.SRCINFO`, `/usr/share/doc/dagu/{README.md,README_SCHEMA.md,CONTRIBUTING.md,llms.txt,skills/dagu/}`, `namcap` clean, committed as `9bb0677`).
  - Canonical config [workflows/dagu/config.yaml](../workflows/dagu/config.yaml) and shared [workflows/dagu/base.yaml](../workflows/dagu/base.yaml) (`consts`: `PRINCIPAL_GATEWAY`, `LOCAL_ROUTER`, `DAGU_URL` + shared `PRINCIPAL_GATEWAY_TOKEN` secret) synced to `~/.config/dagu/`:
    - Fail-closed HTTP Basic Auth (`auth.mode: basic`, user `mypai`, password from `kpxc://mypai/mypai@dagu.localhost` via `mypai-secrets.service`).
    - Global queues: `local` (`max_concurrency: 1`, protecting Strata `:20080`) and `cloud` (`max_concurrency: 2`, for `agy`).
  - Modernized starter production DAGs in [workflows/dagu/dags/](../workflows/dagu/dags/) using HTTPie (`http`) + `jq` + `bin/principal-{notify,approval}` (all validated with `dagu validate`, 3/3, 0 warnings/errors; gateway Dagu client in [src/mypai/gateway/workflow.py](../src/mypai/gateway/workflow.py)):
    - `multimodal-ingest.yaml` (`queue: local`): Whisper `:20090` → Strata `:20080` → optional Kokoro `:20095` TTS + `bin/principal-notify` (`--markdown`, `--spoiler` / `<details>` → `||...||`, structured cards).
    - `hybrid-coding.yaml` (`queue: local`, **verified 5/5 live end-to-end `035A0kaNf6xiA9oYnCIcTg`**): `ephemeral-omp` scout/spec → `bin/principal-approval` + bidirectional native Dagu `approval:` gate (`dagu://` callback ↔ `:22085/v1/approvals`) → `ephemeral-agy` cloud implementation (`--output-format stream-json --dangerously-skip-permissions --print-timeout 5m`) → `ephemeral-omp` review + `make all` → `bin/principal-notify`.
    - `daily-digest.yaml` (`queue: local`, `schedule: "0 8 * * *"`, **verified live on 08:00 cron**): Silent `ephemeral-lifeos` synthesis → `POST :22085/v1/conversations/start` (defaulting to `--markdown` / `text_mode="styled"`, decoupled from `PULSE` / `lifeos-workflows-tick.ts`).
- **MCP Spine (4 Renamed Arch-Python Stdio Servers — All Verified Live, Zero Legacy Aliases Remaining):**

  All legacy names (`local-media-mcp`, `lifeos-principal-mcp`, `dagu-mcp`, `local_media.py`, `dagu_proxy.py`, `gateway/dagu.py`, `~/.config/mypai/peers-mcp.yml`) are gone:

  1. `local-tools` (`src/mypai/mcp/local_tools.py` + `bin/local-tools`: 5 tools, `:21080`)
  2. `peers-mcp` (`src/mypai/mcp/peers.py` + `bin/peers-mcp`: 8 tools, explicit `--role=peer|resident|admin` with `gemini`=`peer`, `omp`/`lifeos`=`resident`, `admin`=unrestricted opt-in; `daemon.sock` + `omp-rpc`/`agy-acp` + Tier B `run_once` + `list_peers` running Dagu LLM step visibility `<run_id>/workflow:<dag>:<step>`, `actable: false`, querying `/api/v1/dag-runs?status=1`)
  3. `principal-mcp` (`src/mypai/mcp/principal.py` + `bin/principal-mcp`: 6 tools incl. `principal_ask_poll` native Signal polls via `002_polls.sql` + `/v1/polls` + `signal-cli 0.14.10` JSON-RPC `sendPollCreate`/`sendPollTerminate` on `:20888/api/v1/rpc` with `no-multi`/`poll-timestamp` — verified live for vote auto-close `PL-19E8614B` and TTL default auto-close `PL-12FBC46B` + immediate `reap_expired()` on `wait_for_resolution` timeout; alongside CLI helpers `bin/principal-notify` with `--markdown` + `--spoiler` / `<details>` → `||...||`, `bin/principal-approval`, and `bin/principal-poll`; `POST /v1/conversations/start` defaults to `--markdown` / `text_mode="styled"`)
  4. `workflow-mcp` (`src/mypai/mcp/workflow.py` + `bin/workflow-mcp` → `:22080/mcp`: `dagu_read`, `dagu_change`, `dagu_execute`, uniform stdio in both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`)
- **Unified 3-Tier Headless Execution** (full call graph & invariants in [docs/phase-plan-architecture.md §6.1](phase-plan-architecture.md#61-unified-3-tier-execution-separation-what-calls-what)):
  - **Tier A (`bin/claude-shim.py`):** Stateless local micro-calls (LifeOS hooks / Pulse judges), hardened with `--no-judge --no-spotlight --only-mcp=local-tools` and `OMP_EPHEMERAL=1`.
  - **Tier B (`bin/ephemeral-omp`, `bin/ephemeral-lifeos`, `bin/ephemeral-agy`):** Canonical one-shot batch wrappers (`memory.backend: off`, `--no-judge --no-spotlight`, `--only-mcp=local-tools` on `omp`; `AGY_EPHEMERAL=1` on `agy` so `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast while keeping `local-tools`). Both Dagu steps and `peers-mcp:run_once` call these directly with zero duplicated flags.
  - **Tier C (`omp --mode rpc`, `agy acp`):** Long-lived steerable sessions (`peers-mcp:spawn_peer` with `--no-judge --no-spotlight`, and Phase 4 Signal LifeOS Chat).
  - `OMP_VOICE` cleaned up: redundant `OMP_VOICE=1` exports removed from `bin/lifeos` and `bin/ephemeral-lifeos`; `OmpHooksBridge.ts` automatically silences `VoiceCompletion.hook.ts` whenever `OMP_EPHEMERAL=1`.
- **Host Tooling (`submodules/agents-shared`):**
  - Standalone `kpxc-secret` retired cleanly; `sandbox-ctl secret` now natively provides `install|sync|uninstall|unsync|status|get|add|set|groups|ls|export|run` with fixed `kpxc://[group/][user@]host` parsing and automatic locked-DB unlock retry.

---

## 3. Hard-Won Lessons Learned (Phase 3)

1. **Dagu REST `status` filter is numeric (`status=1` for running):**

   Querying `/api/v1/dag-runs?status=running` returns HTTP `400`. `peers-mcp` (`list_peers`) and `gateway/workflow.py` must filter running runs with `status=1`.

2. **`agy` MCP recursion & 90 s hang (`AGY_EPHEMERAL=1`):**

   `agy --settings` rejects `mcpServers`. Instead, `bin/ephemeral-agy` exports `AGY_EPHEMERAL=1` and `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast (`exit 1`) on startup so headless `agy` workers never hang ~90 s connecting back to Dagu/peers/gateway while still keeping `local-tools`.

3. **`agy` CLI flag ordering & `--mode auto` unavailability:**

   `agy -p` consumes the immediately following token as the prompt string, so flags (`--output-format stream-json`, `--dangerously-skip-permissions`, `--print-timeout 5m`) **must** precede `-p "<prompt>"`. Additionally, `--mode auto` is unavailable on this account, so post-approval headless coding steps use `--dangerously-skip-permissions`.

4. **`agy` OAuth & `dbus: false` boundary (deferred to Phase 5):**

   `agy` stores its JSON OAuth token in GNOME Keyring over D-Bus (`org.freedesktop.secrets`), with a `composite_token_storage.go` file-based fallback when logged in without D-Bus. `mypai.service` intentionally stays `dbus: false`; clean headless `agy` credential/keyring handling will be integrated into **Phase 5**'s service-split and `isolated_helper` design.

5. **`omp --only-mcp=` empty-value trap:**

   Passing an empty `--only-mcp=` resolves to `[]`, which **disables the allow-list and loads all MCP servers**. Always pass `--only-mcp=local-tools` (or `--no-tools` to disable all MCPs).

6. **Signal "Weiterlesen" (≈750–800 chars), URL clickability, badges, & `||spoiler||` folding:**

   Keep outbound 3,500-char chunking intact, place a concise executive abstract at the top (above Signal's observed ≈750–800-char / ~18-line "Weiterlesen" fold), and wrap verbose logs/diffs/details in Signal `||spoiler||` blocks via `--spoiler` or `<details>` → `||...||`. Prefer `http://127.0.0.1:<port>/...` over `localhost` so links are clickable on both Signal Desktop and Signal Mobile (Mobile linkifies all tested URLs including `localhost`; Desktop skips `localhost`; Signal intentionally disallows hidden hyperlink labels). Internal gateway messages use styled Markdown, compact `AP-75<emoji>` badges (`💎` LifeOS / `◆ → 💎`, `🏠` `omp`, `☁️` `agy`, `⚡` workflow), queue-grouped `/workflow list`, clickable Dagu run links, and `/approve <number>` shorthand.

---

## 4. New Options & Possibilities Unlocked for Phases 4–5

Now that Dagu v2.28.1, `workflow-mcp`, bidirectional Signal/Web UI approvals, unified Tier B wrappers, and native `sandbox-ctl secret` are live, we have several high-leverage capabilities ready to tap in Phases 4 and 5:

1. **Dagu `wait.file` / `wait.http` / `wait.until` for Phase 4 Syncthing & Event Triggers:**
   - Instead of writing a custom inotify/polling daemon in `mypai-principal-gateway` for every Syncthing drop-folder workflow, Dagu v2.28.1 natively supports `wait.file`, `wait.http`, and `wait.until` steps — letting Syncthing-synced phone drops (e.g., scanned receipts, PDFs, voice memos) kick off `multimodal-ingest` or LifeOS indexing pipelines declaratively.
2. **Dagu `action: human.task` Typed Forms (Complementing Signal Approvals):**
   - For multi-choice or structured operator decisions (e.g. Phase 5 interactive LifeOS overlay/drift review or choosing a deployment window/target), Dagu v2.28.1 supports `action: human.task` with JSON-Schema forms in the Web UI — which can be paired with a Signal notification link from `principal-notify` (or native Signal polls via `principal-poll` / `principal_ask_poll`).
3. **Dagu `dag.enqueue` Fan-Out & `local` vs. `cloud` Parallelism:**
   - Workflows can run local Strata steps on `queue: local` (`max_concurrency: 1`) while fanning out independent cloud `ephemeral-agy` research/implementation steps onto `queue: cloud` (`max_concurrency: 2`) without ever contending for local GPU VRAM.
4. **Clean Retirement of `lifeos-workflows-tick.ts` & Pulse Cron Clocks in Phase 5:**
   - Dagu's built-in scheduler (`start-all`) already handles cron schedules with persistent run history, retries, Web UI logs, and `dagu_read`/`dagu_execute` MCP inspection. In Phase 5, periodic Pulse `[[job]]`s (`conduit-capture`, `vigil-tick`, `conduit-insight`, `deriver-hypothesize`) can migrate directly to Dagu DAGs on `queue: local`, retiring `bin/lifeos-workflows-tick.ts` and eliminating Pulse's `SIGTERM`-ignoring cron runner debt.
5. **Phase 4 LifeOS Chat Launching & Tracking Dagu Workflows Naturally:**
   - Because `workflow-mcp` is already registered in `omp/agent/mcp.json`, the Phase 4 on-demand `lifeos` (`omp --mode rpc`) Signal chat session will be able to **inspect, create, modify, and trigger Dagu workflows directly during a Signal conversation** — while Signal `/workflow` and `/status` remain deterministic 0-LLM fast paths.
6. **Unified `sandbox-ctl secret` + Login-Delayed Secret Service in Phase 5:**
   - With `kpxc-secret` retired and all KeePassXC logic consolidated inside `sandbox-ctl`, Phase 5's ~1-minute post-login startup delay & graceful KeePassXC unlock wait/backoff only needs to be implemented in one place (`sandbox-ctl` `*-secrets.service` generator).

---

## 5. Starting Phase 4 (Continuous LifeOS Principal Chat & Syncthing Extension) in a Fresh Session

See [docs/phase-plan-implementation.md](phase-plan-implementation.md#phase-4-continuous-lifeos-principal-chat-done) and [docs/phase-plan-architecture.md §7](phase-plan-architecture.md#7-phase-4-continuous-lifeos-principal-chat-done):

1. **Implement `LifeOSChatController`** replacing `StubChatController` in [src/mypai/gateway/backends.py](../src/mypai/gateway/backends.py) & [app.py](../src/mypai/gateway/app.py):
   - State machine (`IDLE → WAKING → ACTIVE → RETAINING → IDLE`) with startup crash-recovery reconciliation.
   - Single-query PostgreSQL hybrid RRF recall (`pgvector` HNSW + `pgroonga` over `principal_chat_summaries` + last 8–10 `principal_chat_turns` + optional `principal_conversation_seeds.context_ref`).
   - Drive `lifeos` (`omp --mode rpc` with `--session-id` / `open_session`, RPC delta-merging `#16139`, `--agent-name` `#21415`), stream replies back to Signal, embed (`:20082`) and persist turns in Postgres.
   - In-flight `👀` + `steer` by default, `/queue` → `follow_up`, `/abort` → `abort`, and 60-min sliding idle timer (or `/close` / `/new`) summarizing + embedding + clean `SessionEnd` shutdown back to `IDLE` (0 MiB `omp` RAM).
2. **Optional Syncthing Principal Folder Channel:** Watch synced principal inbox/outbox folders (or wire via Dagu `wait.file`).
3. **Cumulative Regression Gate:** Before signing off Phase 4, re-run Phases 0 → 4 checks (`sandbox-ctl` tests, `local-tools`, `peers-mcp` incl. the 3-part live `antigravity-gui` ↔ terminal `lifeos` sync/async/5 s-delayed peer-initiated send test — asking the user to start a `lifeos` terminal if none is running, `principal-mcp`, `workflow-mcp` + `dagu validate`, `make all`, `make docs`).
