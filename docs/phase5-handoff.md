# Phase 5 Sign-Off Handoff — LifeOS Recanonicalization, Track 2 Unified Routing, Layered Sandboxing & Syncthing / Form Channels

- **Status of Phase 0:** **COMPLETE & VERIFIED** (`sandbox-ctl` + `mypai.yml`, native `sandbox-ctl secret` replacing retired `kpxc-secret`).
- **Status of Phase 1:** **COMPLETE & VERIFIED** (`local-tools-mcp` 15 models on `:21080` + `peers-mcp` `daemon.sock` live mesh & Pulse health).
- **Status of Phase 2:** **COMPLETE & VERIFIED** (`mypai-principal-gateway` `:22085`, PostgreSQL 18 `:5432` `pgvector`+`pgroonga`, Signal SSE/REST, `principal-mcp`, bidirectional `OmpHooksBridge` approvals).
- **Status of Phase 3:** **COMPLETE & VERIFIED** (`dagu` v2.28.1 `:22080`, `workflow-mcp`, global `local`/`cloud` queues, bidirectional `dagu://` Signal/Desktop/Web UI `approval:` gates, `principal_ask_question`, unified Tier B `ephemeral-*` wrappers).
- **Status of Phase 4:** **COMPLETE & VERIFIED** (`LifeOSChatController` + `NamedSessionManager` with `60m` idle close → `0 MiB` RAM when `idle`, hybrid RRF recall, `principal_notify`-first Signal UX).
- **Status of Phase 5:** **COMPLETE & VERIFIED LIVE** (Milestones 1–5 delivered: unified MCP naming + 4-tier `PEERS_ROLE`, LifeOS `v8.761.0` SHA-256 recanonicalization, `config/gateway.yml` + Track 2 unified routing + Control Plane `/ui` + Dagu scheduling, `sandbox-ctl` v2 3-layer systemd `--user` split + host desktop/secrets helpers + `signal-cli-rest-api` v0.102, Syncthing `watchfiles` drop-folder watcher, `Last-Event-ID` SSE resume + `remote_delete` + multi-select `👍`/`👎`, `omp` `formDialog` RPC bridge, opt-in Signal burst auto-DND, and `bin/signal-ctl`).

---

## 1. Authoritative References

1. [AGENTS.md](../AGENTS.md) — Repo layout, discipline, and cumulative phase regression gate.
2. [docs/phase-plan-architecture.md](phase-plan-architecture.md) — Full Phases 0–5 architecture.
3. [docs/phase-plan-implementation.md](phase-plan-implementation.md) — Phases 0–5 deliverables, test batteries, and cumulative regression rule.
4. [docs/principal-gateway.md](principal-gateway.md) — Principal Gateway API, Signal UX, Syncthing drop-folder watcher, `formDialog` bridge, Track 2 routing, `mypai-desktop-bridge`, and `bin/signal-ctl`.
5. [docs/host-topology.md](host-topology.md) — Complete unified port map, 3-layer systemd `--user` split, VRAM map, and Dagu scheduling.
6. [docs/lifeos-upgrade-runbook.md](lifeos-upgrade-runbook.md) — LifeOS vendor upgrade procedure and SHA-256 overlay manifest workflow.
7. [docs/diagrams.md](diagrams.md) — Mermaid architecture diagrams.

---

## 2. Scope Delivered (Phase 5 — Milestones 1–5)

### Milestone 1 — MCP Naming, 4-Tier `PEERS_ROLE`, Arbitrary-CWD `bin/lifeos` & Shared RPC Engine

- **Unified MCP Binary & Config Keys:**

  Renamed `bin/local-tools` → [`bin/local-tools-mcp`](../bin/local-tools-mcp) so every MCP entrypoint ends in `-mcp` (`local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`), while normalizing `mcpServers` keys across [`omp/agent/mcp.json`](../omp/agent/mcp.json) and [`gemini/config/mcp_config.json`](../gemini/config/mcp_config.json) to `local-tools`, `peers`, `principal`, and `workflow` resolved via `PATH`.

- **4-Tier `PEERS_ROLE`, Flat `list_peers` & Eager Mesh Connect:**

  - Implemented `limited | normal | coordinator | admin` authorization tiers via `PEERS_ROLE` / `--role` in `peers-mcp` (`src/mypai/mcp/peers.py`).
  - Replaced legacy nested structures with a flat `ps`-style `list_peers` response (`agents[]` + `caller` metadata + per-agent role-computed `actions[]`), added `start_peer` (`session:<name>`), and enabled eager `antigravity-bridge` `daemon.sock` connection on startup.

- **Arbitrary-CWD `bin/lifeos` & Shared `src/mypai/rpc/` Engine:**

  - Relocated LifeOS config pins to [`omp/agent/lifeos-config.yml`](../omp/agent/lifeos-config.yml) and `omp/agent/WATCHDOG.{yml,md}` (retiring `lifeos/omp/`) so [`bin/lifeos`](../bin/lifeos) launches cleanly from any caller `--cwd` or `$PWD`.
  - Extracted shared `OmpRpcTransport` / `OmpRpcProcess` into [`src/mypai/rpc/`](../src/mypai/rpc/) for reuse by both `mypai-principal-gateway` and `peers-mcp`.

- **Gateway `/v1/sessions`, Event Ledger & Root TS Workspace:**

  - Tightened `GET /health` to an unauthenticated minimal probe (`{ok, db, channel, sse_connected, chat_state}`) while moving session inspection/control behind Bearer-authenticated `/v1/sessions*`.
  - Added `principal_gateway_events` (`003_gateway_events.sql`) for operational event continuity and introduced root [`package.json`](../package.json) / [`tsconfig.json`](../tsconfig.json) (`make ts-typecheck`).

### Milestone 2 — LifeOS Recanonicalization (`v8.761.0`) & Native `:21080` STT

- **SHA-256 Canonical Manifest & Zero-Clone Drift Checks:**

  - Recanonicalized the live LifeOS payload to `v8.761.0` (`fb9aef4`) with [`src/omp-lifeos-overlay/canonical-manifest.sha256.json`](../src/omp-lifeos-overlay/canonical-manifest.sha256.json), eliminating the 554 MB git clone on disk.
  - Added `src/omp-lifeos-overlay/tools/lifeos-diff.ts` (~120 ms integrity/drift verification) and `src/omp-lifeos-overlay/tools/lifeos-overlay.ts` (overlay sync and `--privacy-scan`), documented in [`docs/lifeos-upgrade-runbook.md`](lifeos-upgrade-runbook.md).

- **Overlay Restoration, Gitignore & Local Inference Plumbing:**

  - Restored `LIFEOS/RINGS/*`, implemented `USER_DATA_GITIGNORE` + `renderDataHomeGitignore()` in `InstallEngine.ts`, switched `ExtractTranscript.ts` and `SplitAndTranscribe.ts` to native `fetch` + `FormData` against `:21080`, and added `PULSE/package.json` (`zod ^4.4.3`) + `SessionTree/Sweep.ts`.

### Milestone 3 — `config/gateway.yml`, Track 2 Routing, Control Plane UI & Dagu Scheduling

- **Decoupled `config/gateway.yml` & Generic Named Sessions:**

  - Split gateway runtime config out of `mypai.yml` into [`config/gateway.yml`](../config/gateway.yml) (deployed to `$HOME/.config/mypai/gateway.yml`).
  - Configured 100% generic named RPC sessions (`principal-chat` and `peer-controller`) backed by zero-fork `--config-overlay` profiles ([`omp/agent/principal-chat.yml`](../omp/agent/principal-chat.yml), [`omp/agent/peer-controller.yml`](../omp/agent/peer-controller.yml)).

- **Track 2 Unified Routing (`PrincipalPresenceState` & `PrincipalRoutingEngine`):**

  - Added `PrincipalPresenceState` (`src/mypai/gateway/presence.py`) and `PrincipalRoutingEngine` (`src/mypai/gateway/routing.py`) backed by `004_routing_parked_deferred.sql` (`principal_deferred_notifications` and `parked` / delegation columns on approvals and polls/asks).
  - Delivered `HIGH-RISK` CC routing (`cc_both`), 30s fail-safe `approver:` controller delegation (`peer-controller`, enforcing a stricter rule/TELOS bar with `cited_rule` + `answer` on `ask`), `PARKED` paused-TTL queuing (`async_follow_up`), deferred notification digests, `/v1/{presence*,asks,park,unpark,deferred}`, and Signal `/dnd`, `/park`, `/unpark`, and `/approvals`.

- **Read-Only Control Plane Web UI, `PrincipalIoExtension.ts` Split & Dagu Migration:**

  - Added zero-build-step read-only Control Plane UI at `:22085/ui` (`GET /ui/overview` via ephemeral `X-UI-Token`, `GET /v1/overview` via Bearer token).
  - Split `PrincipalIoExtension.ts` by session mode (TTY = notifications only; non-interactive/RPC = notifications + approvals + `ask`; disabled via `MYPAI_PRINCIPAL_ROUTING=0` in `ephemeral-*`).
  - Migrated scheduled LifeOS jobs to 5 Dagu DAGs (`lifeos-vigil-tick`, `lifeos-cost-aggregation`, `lifeos-memory-consolidation`, `lifeos-proposal-gc`, and nightly `lifeos-state-log-pruning` via [`bin/lifeos-state-prune`](../bin/lifeos-state-prune)), retiring `workflows-dispatcher`, `lifeos-workflows-tick`, per-minute `statusline-refresh`, and Linux `SchedulerWatch`/`CloudPager` so Pulse runs strictly as `:31337` hooks/observability HTTP server.

### Milestone 4 — `sandbox-ctl` v2, 3-Layer Systemd Split, Host Helpers & Signal v0.102

- **`sandbox-ctl` v2 Schema & Hardening:**

  Implemented `schema_version: 2` (`slices`, `targets` + `startup_delay: 60s` `.timer`, scoped `helpers`, `services`, `unit`, `systemd` knobs, `env_files`, `capabilities.network`, optional mounts, `--pipe`/auto-TTY, `--wait-unlock` + `DatabaseNotOpened` locale fix, and non-cmdline secret injection).

- **3-Layer Systemd `--user` Split & Scoped Host Helpers:**

  - Split persistent units across [`mypai.yml`](../mypai.yml), [`signal.yml`](../signal.yml), and [`syncthing.yml`](../syncthing.yml) (preserving `syncthing.service` for GNOME applet compatibility) under `mypai.slice`/`mypai.target` (`mypai-io`, `mypai-core`, `mypai-workflows`) with a `60s` boot delay timer (`mypai.timer`) for KeePassXC unlock.
  - Added [`bin/mypai-desktop-bridge`](../bin/mypai-desktop-bridge) (zero keyring access; GNOME Mutter/ScreenSaver/DND presence + persistent `python-dbus-fast` `Urgency.CRITICAL` notifications + opt-in GTK4/Libadwaita dialogs via `mypai.desktop.dialog` with a `Defer` button calling `POST /v1/park` on single requests and restoring `[Approve, Deny, Details…]` on unpark), exposing `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` (`RuntimeDirectory=mypai/desktop-bridge`, directory-level `expose_sockets` mount **only** into `mypai-gateway`).
  - Added [`bin/mypai-dbus-secrets-proxy`](../bin/mypai-dbus-secrets-proxy) (`xdg-dbus-proxy` strictly filtered to `org.freedesktop.Secret.*`), exposing `$XDG_RUNTIME_DIR/mypai/dbus-secrets/dbus-secrets.sock` (`RuntimeDirectory=mypai/dbus-secrets`, directory-level `expose_sockets` mount **only** into `mypai-dagu` and `profiles.headless-agy`), with `DBUS_SESSION_BUS_ADDRESS` and `XDG_RUNTIME_DIR` passed through `workflows/dagu/config.yaml` `env_passthrough` so Dagu `ephemeral-agy` steps inherit the proxy.
  - Upgraded `signal-cli-rest-api-git` to `v0.102` with `crypto/subtle.ConstantTimeCompare` `AUTH_TOKEN` enforcement.

### Milestone 5 — Syncthing Watcher, Signal Transport/UX Polish, `formDialog` Bridge & `signal-ctl`

- **Syncthing Drop-Folder Watcher (`src/mypai/gateway/channels/syncthing.py`):**

  - `SyncthingInboxWatcher` watches `$HOME/device/inbox` (`syncthing.inbox_dir`) recursively via `python-watchfiles` (`watchfiles.awatch`).
  - Captures a startup `mtime_ns` watermark (`snapshot_watermark()`) so restarts never replay pre-existing files, ignores dotfiles and `~syncthing~` / `.tmp` staging files (`is_ignored_syncthing_path()`), debounces bursts over `4.0 s` (`syncthing.debounce_seconds`), and enforces a `> 5`-file resync-storm cap (`syncthing.storm_threshold_files`, with a 30s notice cooldown) before deduplicating and staging into `MediaPipeline` (or transcribing audio drops via Whisper).

- **Signal Transport & Poll UX Polish (`src/mypai/gateway/channels/signal.py`, `polls.py`, `router.py`):**

  - **SSE `Last-Event-ID` resume & clean-EOF backoff:** Sends `Last-Event-ID` on reconnect and applies exponential reconnect backoff on unexpected clean EOFs as well as socket exceptions.
  - **`remote-delete` poll cleanup:** Default `signal.poll_cleanup: remote_delete` cleans up resolved Signal polls via `DELETE /v1/remote-delete/{account}` (falling back to `sendPollTerminate` if needed).
  - **Multi-select `👍`/`👎` finalization & split outcome UX:** `👍` / `👎` reactions on pending Signal polls invoke `finalize_poll_by_sent_ts()` (finalizing selected options or default on `👍`, cancelling on `👎`); `_handle_poll_resolved_ux()` keeps `principal-chat` poll answers quiet or routes async follow-ups directly to chat while emitting a compact `🟢` / `⚪` confirmation bubble for external/Dagu polls.
  - **v0.102 `/v1/accounts` object auto-discovery:** `_resolve_account_if_unset()` handles both legacy string items and v0.102 `{"number": "..."}` objects.

- **`omp` `formDialog` RPC Bridge (`src/mypai/gateway/form_bridge.py` + `LifeOSChatController`):**

  - `OmpRpcProcess` launches gateway sessions with `ask` enabled (and `kind: chat`) via `bin/lifeos --rpc-ui` (`--mode=rpc-ui --no-ui` + `MYPAI_RPC_FORM_BRIDGE=1`) so `PrincipalIoExtension.ts` does not shadow `ask` and native `omp` `AskTool` emits `extension_ui_request` (`method="form"`) HTML `<form>` and `<booldeck>` payloads.
  - `form_bridge.py` parses payloads into normalized `FormFieldSpec` / `ParsedOmpForm` descriptors, routes single-field prompts, desktop-capable multi-field dialogs, and `PARKED` prompts through `PrincipalRoutingEngine.route_ask()` (walking multi-field forms sequentially as native polls on Signal), and submits `extension_ui_response` (`data` or `cancel`/`timed_out`) back over RPC.

- **Opt-In Signal Burst Auto-DND (`presence.mobile_burst_dnd`):**

  Tracks outbound Signal timestamps in `PrincipalPresenceState.record_signal_outbound()` and engages temporary Signal DND (`dnd_minutes`) when outbound volume exceeds `max_messages` within `window_minutes` — strictly inactive unless all three values are configured in [`config/gateway.yml`](../config/gateway.yml).

- **Thin Host `bin/signal-ctl` Wrapper:**

  Added [`bin/signal-ctl`](../bin/signal-ctl) delegating lifecycle to `systemctl --user` and sandboxed `signal-cli` commands to `sandbox-ctl run signal` (`test`, `status`, `start|stop|restart`, `logs`, `accounts`, `link`, `exec`).

---

## 3. Live Trace Gate #2 & Cumulative Phases 0–5 Regression Gate

All static checks, hermetic test suites, LifeOS overlay checks, and live host verification gates passed on Phase 5 sign-off:

- **Repository CI (`make all`):**

  - `pytest tests`: **97/97** Python unit and integration tests passed.
  - `bun test`: **33/33** TypeScript extension & overlay-tool tests passed.
  - `ruff check` / `ruff format --check`, `ty check`, and `tsc --noEmit` (`make ts-typecheck`): all green.

- **Submodule `sandbox-ctl` Suite (`submodules/agents-shared`):**

  **15/15** `sandbox-ctl` pytest tests passed.

- **LifeOS Canonical Overlay & Privacy Audit:**

  - `lifeos-diff.ts --check`: `stock=3472 overlay=41 rendered=73 runtime_ignored=24 | issues=0`.
  - `lifeos-overlay.ts --privacy-scan`: **0 hits**.

- **Live Host & End-to-End Trace Gate #2:**

  - **Systemd `--user` 3-layer stack:** All **16** systemd `--user` units active; `mypai.timer` enabled (`60s` startup delay).
  - **`signal-ctl test`:** All checks green (REST health `204`, unauthenticated `/v1/accounts` `401` enforced, UNIX socket present, JSON-RPC `listAccounts` OK, authenticated `/v1/accounts` OK, gateway health `sse_connected: true`).
  - **Control Plane Overview (`:22085/ui/overview`):** All **5** daemons green (`Gateway :22085`, `Router :21080`, `Dagu :22080`, `Pulse :31337`, `Syncthing :8384`).
  - **Dagu Workflows (`:22080`):** All **8** Dagu DAGs active; `lifeos-vigil-tick` and `lifeos-cost-aggregation` succeeded on schedule.
  - **MCP Spine:** `peers-mcp` (`antigravity-bridge` mesh connected on `daemon.sock`) and `local-tools-mcp` (**15** models on `:21080`) verified live.
  - **Live Signal `/status`:** Deterministic 0-LLM reply returned in **~1.2s**.
  - **Live `session:peer-controller` Cold Wake:** Returned strict JSON verdict with `cacheRead: 4771`, `0` retries, and `0` `advisor_yielded`.

- **Live E2E Battery Verification (6/6 Checks Verified):**

  1. **Stack & Control Plane UI baseline:** All systemd `--user` layers (`mypai.{slice,target}`, helpers, Signal, Syncthing, Pulse, Dagu) and `:22085/ui` overview verified healthy.
  2. **Desktop + `HIGH-RISK` approvals:** Desktop `Urgency.CRITICAL` approval actions, Libadwaita `Details…` + `Defer` (`POST /v1/park`), unpark action restoration (`[Approve, Deny, Details…]`), and `HIGH-RISK` `cc_both` cross-channel close verified live.
  3. **Desktop multi-question `ask` + live `principal-chat` `formDialog`:** Native GTK4/Libadwaita multi-question `ask` and live `principal-chat` (`--rpc-ui` / `MYPAI_RPC_FORM_BRIDGE=1`) `AskTool` `formDialog` round-tripped end-to-end through `form_bridge.py`.
  4. **`peer-controller` delegation & policy bar:** Verified auto-approve, rule-backed `ask` (`cited_rule` + `answer`), `escalate_high_risk`, and `HIGH-RISK` controller bypass.
  5. **Signal polls, `/park`, `/dnd` & Syncthing drop:** Verified single/multi-select Signal polls (`👍`/`👎` finalization), overnight `/park` + desktop-active auto-unpark, `/dnd` deferral/digest, and live `~/device/inbox` Syncthing drop ingestion.
  6. **Dagu hybrid workflow (`local -> approval -> cloud headless-agy -> local`):** Verified end-to-end hybrid DAG execution with Signal/Desktop `approval:` gate and `ephemeral-agy` inheriting `mypai-dbus-secrets-proxy` via `workflows/dagu/config.yaml` `env_passthrough`.

---

## 4. Post-Phase-5 Polish & Remaining Follow-Ups

Implemented in Post-Phase-5 polish:

- **Gateway-centric naming (`principal-ask` / `principal_ask_question`):** Renamed `bin/principal-poll` → `bin/principal-ask` and `principal_ask_poll` → `principal_ask_question`, and aligned `principal-{notify,approval,ask}` and `principal-mcp` documentation/prompts to reflect `mypai-principal-gateway` (`:22085`) routing across GNOME Desktop and Signal.
- **Desktop Bridge & `🏠 MyPAI Control Plane (:22085)` UI upgrade:** Added `GET /v1/mypai` (`mypai.target` units/timers/slices) and `GET /v1/proc` (`mypai.slice` cgroup process tree) to `mypai-desktop-bridge` (`src/mypai/desktop/inspector.py`), proxied via `:22085/v1/{mypai,proc}` and rendered in the upgraded Control Plane Web UI alongside a Light/Dark/System theme toggle (defaulting to System).
- **Prompts, direct-final-reply contract & curated skills:** Externalized `omp/agent/prompts/session-summary.md` (removing hardcoded `SIGNAL_CHAT_PREAMBLE` and `SUMMARY_PROMPT`), inverted `principal-chat` to deliver its final assistant text directly (placed last after any LifeOS assistant/Noben `🔵` line; `principal_notify` reserved for structured cards, spoilers, attachments, or out-of-band notices), restricted typing indicators to `turn.channel == "signal"`, enabled curated on-demand skills (`skills.enabled: true`, `enableSkillCommands: false`, `includeSkills: [...]`) in `omp/agent/principal-chat.yml`, and retired unused `bin/sandboxed-omp`.
- **Dagu workflow helpers:** Added `bin/dagu-omp`, `bin/dagu-lifeos`, `bin/dagu-agy`, `bin/dagu-approval`, and `bin/dagu-notify` and adopted them across `workflows/dagu/dags/`.

Remaining follow-ups tracked in [`docs/todo.md`](todo.md):

1. Remove legacy migration code and v1 compatibility shims (old `.env` / v1 singular `service:` fallbacks and retired unit migration helpers) once the live Phase 5 soak period completes.
2. Evaluate a native Python KeePassXC Browser Protocol client to replace per-secret `git-credential-keepassxc` desktop popups.
3. Interactive `$HOME/agent-private/lifeos` git cleanup.
4. Submodule `strata-engine-git-hip` review/sync in `submodules/aur-packages` and Zensical MkDocs migration evaluation.
