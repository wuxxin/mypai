# Phase 4 Wrap-Up & Phase 5 Handoff — On-Demand LifeOS RPC Chat, Declarative Named Sessions & Hybrid RRF Memory

- **Status of Phase 0:** **COMPLETE & VERIFIED** (`sandbox-ctl` Python + `mypai.yml`, native `sandbox-ctl secret` replacing retired `kpxc-secret`, `mypai-secrets.service` host oneshot KeePassXC loader; `10/10` tests passing).
- **Status of Phase 1:** **COMPLETE & VERIFIED** (`local-tools` 15 models on `:21080` + `peers-mcp` `daemon.sock` live mesh & Pulse health).
- **Status of Phase 2:** **COMPLETE & VERIFIED** (`mypai-principal-gateway` `:22085`, PostgreSQL 18 `:5432` `pgvector`+`pgroonga`, Signal SSE/REST, `principal-mcp`, bidirectional `OmpHooksBridge` approvals).
- **Status of Phase 3:** **COMPLETE & VERIFIED** (`dagu` v2.28.1 `:22080`, `workflow-mcp`, global `local`/`cloud` queues, bidirectional `dagu://` Signal ↔ Web UI `approval:` gates, `principal_ask_poll` native Signal polls, unified Tier B `ephemeral-*` wrappers).
- **Status of Phase 4:** **COMPLETE & VERIFIED LIVE** (declarative `gateway.sessions` in `mypai.yml`, shared `OmpRpcProcess` with `60m` sliding idle timer → `0 MiB` RAM when `IDLE`, `LifeOSChatController` + `NamedSessionManager`, hybrid RRF recall + `role='system'` ledger, `principal_notify`-first Signal UX + voice/vision/steer/`/close`, 0 headless LLM calls per answer; live smoke test + guided 5-turn battery passed; CI: `69/69` Python tests + `26/26` `OmpHooksBridge` tests + `10/10` `sandbox-ctl` tests + `shellcheck` + `dagu validate` 3/3 + `make docs` passing).

---

## 1. Authoritative References (Read First in New Session)

1. [AGENTS.md](../AGENTS.md) — Repo layout, discipline, and cumulative phase regression gate.
2. [docs/phase-plan-architecture.md](phase-plan-architecture.md) — Full Phases 0–5 architecture.
3. [docs/phase-plan-implementation.md](phase-plan-implementation.md) — Phases 0–5 deliverables, test batteries & cumulative regression rule.
4. [docs/principal-gateway.md](principal-gateway.md) — Principal Gateway API, Signal UX, `NamedSessionManager`, and Phase 4 vs. Phase 5 ownership boundaries.
5. [docs/host-topology.md](host-topology.md) — Complete unified port map (MyPAI Plane + Host Inference/Integration Plane).
6. [docs/diagrams.md](diagrams.md) — Mermaid architecture diagrams (5 focused views covering gateway routing, `OmpRpcProcess` lifecycle, RRF memory, and cross-harness MCP spine).

---

## 2. Scope Delivered (Phase 4 — On-Demand LifeOS RPC Chat & Declarative Named Sessions)

- **Declarative `gateway.sessions` ([mypai.yml](../mypai.yml)):**

  Single explicit source of truth (no silent defaults); synced to `~/.config/mypai/mypai.yml` by `hooks.install` and passed via `--config` to `mypai-principal-gateway`.

- **Shared `OmpRpcProcess` ([src/mypai/gateway/rpc_process.py](../src/mypai/gateway/rpc_process.py)):**

  - `16 MiB` `StreamReader` frame limit and async `stderr` drain.
  - `LIFEOS_CWD`, `MYPAI_PRINCIPAL_SOURCE`, and `PEERS_ROLE` env exports.
  - Sliding idle timer (`unload_on_idle: 60m` → `0 MiB` `omp` RAM when `IDLE`) and clean stdin-EOF → `SessionEnd` shutdown.

- **Controllers, CLI Flags & Role Enforcement:**

  - `LifeOSChatController` ([src/mypai/gateway/chat.py](../src/mypai/gateway/chat.py), `kind: chat`) and `NamedSessionManager` / `ManagedAgentSession` ([src/mypai/gateway/sessions.py](../src/mypai/gateway/sessions.py), `kind: agent`).
  - `bin/lifeos --rpc` flags (`--name`, `--session-id`, `--quiet`, `--peers-role`, `--append-prompt-file` / `--append-prompt-text`) in [bin/lifeos](../bin/lifeos).
  - [omp/agent/mcp.json](../omp/agent/mcp.json) honoring `PEERS_ROLE`.

- **PostgreSQL Hybrid RRF Recall, Event Ledger & Signal UX:**

  - Hybrid RRF recall (`pgvector` HNSW + `pgroonga` with `pgroonga_query_escape()`).
  - `role='system'` gateway event ledger (watermark only advances on `role='system'` reads so mid-turn poll votes/events are never skipped) and orphaned session recovery.
  - `principal_notify`-first Signal UX: typing keepalive cancelled on outbound reply, `principal_react`, `👀` mid-turn `steer`, `/queue`, `/abort`, `/close` & `/new` with immediate `⏳` reaction + background execution, 0-LLM `/status`, and poll vote `✅` reaction.

- **Gateway HTTP API, `peers-mcp` & `principal-*` CLI Polish:**

  - Minimal unauthenticated `GET /health` + authenticated `GET /v1/sessions`, `POST /v1/sessions/{name}/{start,stop}`, and `POST /v1/reactions`.
  - `peers-mcp:list_peers` authenticated against `/v1/sessions`.
  - Uniform `-` stdin sentinel, `--file` / `--summary-file`, and `$MYPAI_PRINCIPAL_SOURCE` across [bin/principal-notify](../bin/principal-notify), [bin/principal-approval](../bin/principal-approval), and [bin/principal-poll](../bin/principal-poll).

- **Documentation Overhaul:**

  - Renamed `docs/mypai-{architecture,implementation-plan}.md` → [docs/phase-plan-architecture.md](phase-plan-architecture.md) and [docs/phase-plan-implementation.md](phase-plan-implementation.md).
  - Expanded [docs/diagrams.md](diagrams.md) to 5 Mermaid diagrams, restructured [README.md](../README.md), and documented the Phase 4 vs. Phase 5 ownership verdict in [docs/principal-gateway.md](principal-gateway.md#ownership-boundaries-phase-4-vs-phase-5).

- **Deferred to Phase 5:**

  Syncthing drop-folder watcher, `principal-controller` (`kind: agent`, `start: always`) activation, and service-split rethink.

---

## 3. Live Verification & Recorded Timings (2026-12-06, CET)

- **Smoke Test (Session `5849dabf-...` → `f6992e3e-...`):**

  - `/status` (0-LLM): `19:52:44` — instant (`Chat: idle`, `Mesh peers: 1`).
  - Cold wake + Turn 1 (`BLUE-FALCON` + `/status` ledger recall): **56.2s** (`19:53:59` → `19:54:55`, `pid=3906523`, `peers_role=admin`).
  - Mid-turn `steer` (`👀` + 2-bullet `STEER-OK` + mesh check): **52.3s** (`19:56:43`, steer `+8.6s` → `19:57:35`).
  - `/close` (summarize + 1024-dim embed + `SessionEnd` EOF): **~5–10s** (row `#19` in `principal_chat_summaries`, `has_vec=true`, `pid=null`, `0 MiB`).
  - Fresh cold wake + Hybrid RRF recall (`BLUE-FALCON`): **34.7s** (`20:06:30` → `20:07:05`, new session `f6992e3e-...`, `pid=3915715`).

- **Guided 5-Turn Feature Battery (Session `385e811f-...`, `pid=3926094`):**

  - Turn 1 (`principal_react` `🔍` + `local-tools` 15 models + `workflow-mcp` 3 DAGs + approvals + structured card & spoiler): **58.4s** (4 steps; `12.7s` cold prefill of **18,877** input tokens + 4 tool rounds).
  - Turn 2 (`peers_policy` `role=admin` + `list_peers` + mesh ping check): **28.7s** (5 cached steps, ~2.5–3.5s/step).
  - Turn 3 (live `antigravity-bridge` mesh ping received in `peers-mcp:read_inbox` + native Signal poll `PL-2F0A99DF` voted `"Voice note"`): **32.4s** (6 cached steps).
  - Turn 4 (Signal voice note → `🎙️` + Whisper `:21080` → summary of Turns 1–3 + poll vote): **48.8s** (12 steps due to `_last_seen_turn_id` watermark bug, now fixed — expected ~3–5s post-fix).
  - Turn 4b (Signal image + caption → inline `ImageContent` → Strata local Qwen3.8 vision reading dense German infographic verbatim with zero misreadings): **16.7s** (`20:44:02` → `20:44:18`).
  - Turn 5 (`/close` → immediate `⏳` reaction, instant non-blocking `/status` showing `Chat: retaining` & 4 mesh peers, then `💤 Closed LifeOS session.` + summary row `#30`, `has_vec=true`).

- **Headless LLM Overhead Check:**

  Confirmed **0** headless LLM calls (`claude-shim` / `title` / `judge`) during answer generation (`OmpHooksBridge` `Stop` hooks `<300ms`).

- **Overnight & Morning Field Observations (2026-12-07):**

  - **Idle-close & retention in the wild:** Two overnight `principal-chat` sessions (`01:01` → `02:03` and `02:41` → `03:43`) cleanly hit the `60m` idle timeout and persisted embedded summaries (`01:02` also logged one `fallback formatted reply` warning after `POST /v1/notify`, worth verifying once `9a4bcee` is synced).
  - **Boot KeePassXC startup race (confirms Phase 5 secret-service delay):** After system boot at `09:53:15`, `mypai-secrets.service` failed at `09:56:48` (`Connection refused` on `/tmp/keepassxc-wuxxin.socket`) because KeePassXC was not yet unlocked; it succeeded at `10:02:28`, bringing up `mypai.service` at `10:02:29` (Dagu cleanly recovered the stale scheduler lock at `10:02:59`).
  - **Sandbox desktop notification failure (confirms Phase 5 `isolated_helper` socket):** Pulse logged `Voice: notification display error — notify-send exited 1` at `11:33:44` when trying to show a desktop notification from inside the sandbox.
  - **Background Pulse noise (confirms Phase 5 Pulse cleanup):** Per-minute `statusline-refresh` (~`0.8–1.7s` every minute) and periodic macOS-only pager errors (`SchedulerWatch.ts` missing `log`, `CloudPager.ts`) remain active until Phase 5.

---

## 4. Cumulative Phases 0–4 Regression Gate

- **Phase 0:** `pytest submodules/agents-shared/tests/test_sandbox_ctl.py` — `10/10` passed.
- **Phase 1:** `local-tools:list_media_models` (15 models on `:21080/v1`), `peers-mcp:list_peers` + live `principal-chat` → `antigravity-bridge` `daemon.sock` packet verified.
- **Phase 2:** `principal_gateway_health` (`ok: true`, `db: true`, `sse_connected: true`), `principal_list_approvals`.
- **Phase 3:** `workflow-mcp:dagu_read` (all 3 DAGs `succeeded`), `dagu validate` clean on all 3 YAMLs.
- **CI:** `shellcheck` clean on all bash scripts in `bin/`, `make all` (`69/69` Python + `26/26` `OmpHooksBridge` tests), `make docs` clean.

---

## 5. Known Gaps / Next Phase (Consolidated Into Phase 5 Plan)

All Phase 4 follow-up targets below (together with the gateway/RPC ownership boundaries in [docs/principal-gateway.md](principal-gateway.md#6-roadmap-goals-phase-5)) have been consolidated into Phase 5 of [docs/phase-plan-implementation.md](phase-plan-implementation.md#phase-5-lifeos-recanonicalization-user-repo-cleanup-tsnode-migration-syncthing-watcher-reintegration-servicesecrets-hardening) and [docs/phase-plan-architecture.md](phase-plan-architecture.md#8-phase-5-lifeos-recanonicalization-tsnode-structure-service-splits-syncthing-watcher-login-delayed-secrets):

1. **Cold-wake prompt bloat (~18.9k tokens):**

   Audit LifeOS `SessionStart` hooks, system prompt, and skill catalog for `principal-chat` to trim cold prefill latency (currently `12.7s` on Turn 1).

2. **Direct MCP tool invocation vs. `bash` CLI in `omp --mode=rpc`:**

   `principal-chat` currently invokes MCP servers via `bash` CLI rounds instead of direct native MCP tool schemas, adding multi-round latency and schema friction.

3. **Eager `antigravity-bridge` mesh connect (or graceful empty-bridge handling):**

   `peers-mcp` currently connects to `daemon.sock` lazily on its first tool call after an Antigravity GUI restart; evaluate eager connect on startup and clear guidance when `antigravity-bridge` is absent.

4. **Naming & MCP config cleanup wishes (Phase 5):**

   - Rename `bin/local-tools` → `bin/local-tools-mcp` so every MCP server binary in `bin/` uniformly ends with `-mcp` (`local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`) and states its function clearly.
   - Rename MCP server keys inside both [omp/agent/mcp.json](../omp/agent/mcp.json) and [gemini/config/mcp_config.json](../gemini/config/mcp_config.json) to drop the redundant `-mcp` suffix (`local-tools`, `peers`, `principal`, `workflow`) so configs and tool namespaces read cleanly (and update references in `bin/`, `src/`, `omp/`, `gemini/`, and `docs/`).
   - Replace hardcoded `/home/wuxxin/.local/bin/...` `command` paths in [gemini/config/mcp_config.json](../gemini/config/mcp_config.json) with bare binary names resolved via `PATH` (matching [omp/agent/mcp.json](../omp/agent/mcp.json), since `~/.local/bin` is on `PATH` inside Antigravity GUI sessions; literal `$HOME` is not shell-expanded in `command`).
