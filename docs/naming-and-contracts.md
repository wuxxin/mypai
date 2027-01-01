# Naming & Contracts SSOT

> **Status:** Authoritative post-Milestone-22 contract table matching merged implementation (`main`). Every subsystem doc links back here as the single source of truth.

This document defines the canonical MyPAI systemd units, binaries, **Polling Exception Register**, single role-gated `mypai` MCP surface, 6 role-bound tokens, HTTP `/v1` ↔ `/ui` routes, **20 unified slash commands**, **German ISO QWERTZ keymap (7 global + conflict-free in-app)**, Dagu `v2.32.1` HITL endpoints & 25 DAGs, entity ID prefixes, logical model-class aliases, environment variables, prompt SSOT paths, pricing SSOT, and unified `DecisionEngine` schemas.

---

## 1. Systemd Units & 1:1 Binary Entrypoints

| Service Unit | Binary (`bin/*`) | Purpose |
| :--- | :--- | :--- |
| `mypai-gateway.service` | `bin/mypai-gateway` | Unified Principal Gateway, `RoleBearerAuthMiddleware`, `GatewayMeshHub`, `/pulse/*` & `/dagu/*` proxies, zero-polling wake routes & min-heap lifecycle, Auto-Decision Work Board, `DecisionEngine`, `HitlBridge`, `SessionStallWatchdog`, recursive Call-Tree & ROI telemetry, `slash_commands.py` (20 commands), `0`-LLM BioFeedback (`body.jsonl`), WebUI host |
| `mypai-agy-ops.service` | `bin/mypai-agy-ops` | Isolated non-private cloud `session:agy-ops` daemon under `mypai-core.{slice,target}` (zero `mounts.private`, `dbus-secrets.sock`, `token:peer`, pre-bound `0600` UDS `agy-ops.sock`) |
| `mypai-desktop-bridge.service` | `bin/mypai-desktop-bridge` | Host GNOME desktop notification, pre-bound `0600` UDS (`/v1/indicator`, `/v1/host-metrics`), `org.mypai.DesktopBridge` paired with unified `mypai@mypai` GNOME Shell 51 extension (replacing SNI `tray.py` & `mypai-console@mypai`), XDG `GlobalShortcuts` (`shortcuts.py`, 7 locked hotkeys), local dictation (`dictation.py`), voice notes (`voice_note.py`), event-driven Tauon-priority MPRIS/audio, privileged ephemeral worker broker (`system_ops.py`) & presence bridge |
| `mypai-console.service` | `bin/mypai-console` | Persistent host GTK4 + ephemeral `WebKitGTK 6.0` GNOME 51 Half/Full Console (`org.mypai.Console`: `ToggleHalfFull`, `SetGeometryMode`, `FocusConsole`, `GeometryMode`, `--toggle-mode`, `--mode {half,full}`, `token:desktop-bridge` → `/v1/ui/tickets`, `0600` `~/.config/mypai/console-prefs.json` `DOCUMENT_START` prefs, `WebKit::create`/`decide-policy` ticket-minting external links + auto-hide, loopback-only nav & mic) |
| `mypai-dbus-secrets-proxy.service` | `bin/mypai-dbus-secrets-proxy` | Filtered D-Bus secrets proxy (`org.freedesktop.Secret.*`) |
| `mypai-dagu.service` | `dagu` | Durable workflow server (`v2.32.1`, held before `v3.0`) and `/dagu/mcp` backend |
| `mypai-dagu-local.service` | `dagu` | Local-queue worker (`intake-local`, `exec-local`, `lifeos=true`) |
| `mypai-dagu-cron.service` | `dagu` | Cron & serial-ship worker (`cron-local`, `ship-serial`, `lifeos=true`) |
| `mypai-pulse.service` | `pulse` | LifeOS HTTP guard hooks (`/hooks/*`) and observability server (`:31337`, proxied at `:22085/pulse/*`) |
| `mypai-signal-cli.service` | `signal-cli` | Signal JSON-RPC + SSE daemon (`:20888`, `libsignal-client 0.109.2`) |
| `local-router.service` | `bin/local-router` | Loopback OpenAI-compatible router, ASGI `http.disconnect`, systemd D-Bus watcher, dirty-flag debounced save (`30s`), SQLite retention (`request_events` 30d / `daily_aggregates` 90d), SSOT `pricing.yml` consumer, 2-year weekly rollups & logical model resolver |

See [Sandbox & Host Topology](sandbox-and-topology.md) for layering, ports, and the [Installed-Files Single Source of Truth Map](sandbox-and-topology.md#installed-files-single-source-of-truth-map).

### Consolidated Daily & Adapter CLIs (35 Binaries / 14 Python Launchers)

- **Single MCP & Principal I/O (incl. Dagu callbacks via `--from-dagu --step NAME`):** `bin/mypai-mcp`, `bin/principal-inform`, `bin/principal-approval`, `bin/principal-ask`
- **LLM, Media, PIM, Pricing & Board:** `bin/llm-call` (`--json-schema`, explicit role-aware `max_tokens`), `bin/omp-call` & `bin/agy-call` (aligned `--ephemeral`, `--workflow`, `--probe`/`--probe-timeout`, `-m`/`--model`, `--json-schema`, `--quiet`, `--max-tokens`), `bin/agy-hook` (`SessionStart` / `PreInvocation` / `Stop`, session root `CL-<cid>` + per-turn child spans `CL-<cid>-t<N>`), `bin/local-media`, `bin/local-pim` (`init-templates`, `doctor`, `status`, `sync [--skip-missing-secrets]`, `snapshot [--sync-error]`, `recap [--no-refresh]`, `mail`, `cal`, `contacts`), `python3 -m mypai.pricing check [--fetch] [--report-gateway]`, `bin/board-stage` (`_ensure_build_worktree()`, `--heartbeat-seconds`, `list-ideas`, `dedup-ideas`, `verify-audit` with `VERIFY_STOP_REASONS`, `verify-all`, `wake`), `bin/render-diff-html`, `bin/lifeos-signal-harvest`, `bin/lifeos-state-prune`
- **Desktop, Sandbox & Inference Helpers:** `bin/sandbox-ctl` (`run --secret` transient privileged workers), `bin/mypai-agy-ops`, `bin/mypai-console`, `bin/mypai-capture`, `bin/mypai-feedback` (`FB-<uuidv7>` visual wish queue), `bin/mypai-hotkey-setup` (7 locked German ISO QWERTZ globals fallback), `bin/mypai-ui-open`, `bin/signal-ctl`, `bin/local-router`, `bin/strata-launcher`, `bin/strata-sleep-hook`, `bin/sherpa-stt-ctl`, `bin/kokoro-ctl`, `bin/local-download`
- **Thin Interactive Wrappers & External Adapters:** `bin/omp`, `bin/lifeos`, `bin/agy`, `bin/codex-shim`
- **Historical retirements:** Recorded in [History & Decisions](history.md) (all superseded Milestone 17–22 binaries/extensions deleted cleanly on cutover, incl. `src/mypai/desktop/tray.py` and `desktop/gnome-extension/mypai-console@mypai/`).

### Polling Exception Register (Zero-Polling Policy)

No new steady-state `while True` / `asyncio.sleep` / `setInterval` polling loop may be introduced without matching one of these **4 documented, bounded exception classes**:

| Class | Scope & Examples | Bound / Auto-Pause Rule |
| :--- | :--- | :--- |
| **1. Wall-clock rituals & retention crons** | `morning-brief`, `evening-review`, `weekly-review`, `monthly-review`, nightly `lifeos-{memory-consolidation,state-log-pruning,proposal-gc,security-hygiene,cost-aggregation}`, `assay-evals`, `pricing-check`, `board-dedup-triage`, hourly/nightly Gateway & `local-router` SQLite TTL retention | Scheduled strictly on calendar/cron boundaries via Dagu `cron-local`/`exec-local` or bounded DB TTL pruners |
| **2. External protocols lacking push** | `pim-sync-local` (`30m`), Signal typing keepalive (`10s` strictly while turn active), SSE `: keepalive` (`25s`), WebUI `ClockStore` (`30s`, auto-paused when tab hidden), transient KeePassXC boot unlock wait (`120s` cap) | Bounded timeout, active-only, or hidden-tab auto-paused |
| **3. Startup-only crash-safety nets** | Boot sweep of dead-PID `mypai-rpc-turns/*`, `.tts-tmp`/`*.tmp`, orphaned attachment files, `agy-hook/*.json > 24h`, orphaned chat summaries | Executes once at startup only; zero steady-state loop |
| **4. Active-only kernel sysfs/proc metrics** | `myinfo` top-bar strip (`/proc/meminfo`, `/proc/spl/kstat/zfs/arcstats`, `/sys/class/drm/...`) and `HostPanel` metrics (`myinfo-refresh-seconds`, default `2s`) | Runs strictly while `show-myinfo` is enabled or `HostPanel` is open; auto-paused on screen lock |

---

## 2. Single Role-Gated `mypai` MCP (`bin/mypai-mcp`) & 6 Role-Bound Tokens

Both `omp/agent/mcp.json` and `gemini/config/mcp_config.json` register exactly **one** runtime MCP server: **`mypai`** (`bin/mypai-mcp` → `src/mypai/mcp/unified.py`). Gateway is the single SSOT for tool authorization via `GET /v1/mcp/capabilities` (`compute_mcp_tool_surface(role, ephemeral)` in `src/mypai/gateway/role_auth.py`):

| Role / Token Identity | Tool Count | Exposed Tool Categories & Tools |
| :--- | :---: | :--- |
| **`admin`** (`token:admin`) | **35** | **Human I/O (6):** `principal_inform`, `principal_ask_question`, `principal_request_approval`, `principal_list_approvals`, `principal_react`, `principal_gateway_health` · **Work Board (7):** `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan` · **Peers (7):** `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` · **Workflows (4):** `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` · **Media & Desktop (8):** `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document`, `desktop_play_sound`, `desktop_mpris` · **Privileged & System Ops (3):** `privileged_run`, `gateway_system_upgrade`, `gateway_system_restart` |
| **`coordinator`** (`token:coordinator`) | **33** | All `admin` tools **except** `gateway_system_upgrade` and `gateway_system_restart` |
| **`peer`** (`token:peer`) | **27** | Human I/O (6) + Work Board (7) + Read/Message Peers (`peers_policy`, `list_peers`, `send_peer`, `read_inbox`) + Non-mutating Workflows (`dagu_read`, `dagu_execute`, `dagu_watch`) + Local Media (6) + `privileged_run` |
| **`limited`** (`token:limited`) or **`ephemeral`** (`AGY_EPHEMERAL=1`) | **9** | `principal_inform`, `principal_ask_question`, `principal_gateway_health`, `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` |

Two non-MCP internal tokens complete the 6-token roster:

- **`token:dagu-internal`:** Protects `/internal/board/*` Proof-of-Dispatch callbacks, `/internal/workflows/hitl/wake`, `/internal/board/wake`, and `POST /internal/privileged/run` (20 MCP tools when calling `GET /v1/mcp/capabilities`).
- **`token:desktop-bridge`:** Sole Bearer token with `principal_verified=True`; mints `/v1/ui/tickets`, resolves approvals/asks, posts desktop/mobile presence, and executes approved host ops (9 MCP tools).
- **Isolated `session:agy-ops`:** `mypai-agy-ops.service` carries strictly `token:peer` (zero `mounts.private`, pre-bound `0600` `agy-ops.sock`).

> **Optional dev-only plugin (outside the runtime `mypai` MCP):** `gemini/config/plugins/mypai-ui-reviewer/` provides the dev-only `aux_pane` visual feedback reviewer. Never registered in `omp/agent/mcp.json` or ephemeral workers.

See [Unified MCP & Execution Tiers](mcp-and-tiers.md) for full calling tiers and invariants.

---

## 3. Canonical HTTP Routes & `/v1` ↔ `/ui` Parity

- **Unified MCP Control Plane (`/v1/*` role-gated Bearer):**

  - `GET /v1/mcp/capabilities` — server-computed role/ephemeral tool surface SSOT
  - `GET /v1/peers`, `POST /v1/peers/{send,start,abort,stop}`, `GET /v1/peers/inbox` — Gateway-owned `daemon.sock` mesh (`GatewayMeshHub`)
  - `POST /v1/workflows/{read,change,execute,watch}` — Gateway-fronted Dagu proxy with server-side role & fail-closed cloud privacy guard
  - `GET /v1/media/models`, `POST /v1/media/{stt,tts,embedding,image,extract-document,desktop-sound,mpris}` — Gateway-mediated local media & desktop bridge audio/MPRIS (`mypai-gateway` keeps `audio: false`, `dbus: false`)
  - `POST /v1/privileged/run` & `POST /internal/privileged/run` — Pre-declared capability profiles (`src/mypai/privileged_profiles.py`: `git-push`, `gh-pr-merge`, `web-task`), SHA-256 TOCTOU digest & `HIGH-RISK` approval
  - `POST /v1/system/{upgrade,restart}` — `token:admin` + preflight + SHA-256 TOCTOU digest + `HIGH-RISK` approval

- **Single-Origin Cookie-Only Proxies (`401` on Bearer, `403` cross-origin):**

  - `ANY /pulse/{path:path}` — HTTP + WS + SSE reverse proxy to `127.0.0.1:31337` injecting `X-Pulse-Token`, forcing `Host: 127.0.0.1:31337`, stripping forwarding headers, rewriting Next.js `basePath: "/pulse"` (`120 s` idle timeout)
  - `ANY /dagu/{path:path}` — Principal-only Dagu debug backhatch to `127.0.0.1:22080/dagu/*` injecting Basic Auth server-side

- **Unified Chat, Starters, Settings & 20 Slash Commands (`src/mypai/gateway/slash_commands.py`):**

  - `GET /{v1,ui}/chat/commands` returns `{"commands": [SlashCommandSpec...]}`; `GET/POST /{v1,ui}/chat/turns` supports canonical `source_channel` (`webui | console | signal`) and `kind` (`chat | slash_command | starter | action_resolution | inform_ack | media_inbound`) with `ref_entity_id`; `/` slash commands route immediately even when `delivery_mode` is `steer` or `follow_up`.
  - `POST /v1/chat/starters` (`ConversationStarter` with `2h` inactivity continuity, `preferred_if_unsure`, DND/silent-hours respect, desktop toast only).
  - `GET/POST /ui/chat/settings` (cookie + CSRF; persists `friction_capture_enabled`, default `false`).
  - **20 canonical slash commands:** `/help`, `/status` (`/update`), `/wish`, `/hotkeys [filter]` (`/keys`), `/bio [+2 b1 neck note | weight 78.4 fat 14.2 muscle 61.5]`, `/mode` (`/dnd`), `/new`, `/close`, `/abort` (`/stop`), `/queue`, `/friction`, `/approvals`, `/ok` (`/approve`), `/no` (`/deny`), `/askme`, `/board [list|add|promote|ok|ship|changes|merge|verify|park|resume ...]`, `/ps`, `/steer`, `/run` (`/workflow`, `/workflows`), `/system`.

- **Zero-Polling Internal Wake Routes (`/internal/*`, `token:dagu-internal` / `token:desktop-bridge`):**

  - `POST /internal/workflows/hitl/wake` — wakes `HitlBridge` on Dagu `handler_on` & pre-gate `hitl-smoke` events (`board-stage wake`).
  - `POST /internal/board/wake` — wakes `BoardDispatcher` on all 8 Work Board stage DAG `handler_on.{success,exit}` callbacks (`board-stage wake`).

- **Sessions, Live Views, Steer, Abort & Host Media (Cookie-Only, `401` on Bearer):**

  - `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` & `GET /ui/sessions/live/rpc/{session_name}` — bounded `redact_trace_preview()`-scrubbed live trace including server-computed `steerable`, `steer_target`, formal `lifecycle_state`, and Watchdog `stall_reason`.
  - `POST /ui/sessions/steer` & `POST /ui/sessions/abort` — UI cookie + `X-CSRF-Token` + Same-Origin; strictly validates server-steerable live targets (`session:*`, `omp` `pid:*`) and audit-logs to `principal_gateway_events`.
  - `POST /ui/host/media` — UI cookie + CSRF proxy for inline MPRIS playback controls (`play_pause`, `next`, `previous`).

- **Telemetry, Recursive Call-Tree, ROI, 2-Year ISO-Week Rollups & SSOT Pricing (`config/pricing.yml`):**

  - `GET /{v1,ui}/telemetry/tree/{call_id}` — recursive PostgreSQL `WITH RECURSIVE` Call-Tree (cycle-guarded) joined fail-soft with `local-router` `/v1/usage/requests` (`ui` cookie-only, `401` on Bearer).
  - `GET /{v1,ui}/telemetry/roi` — Hook & Guard Cost-vs-Catch ROI breakdown plus `omp v19.9.1` `get_context_breakdown` telemetry (`ui` cookie-only, `401` on Bearer).
  - `GET /v1/telemetry/turns?root_session_class=...` — filters turns across the 4 root session classes (`interactive-terminal | workflow | chat | realtime-audio`).
  - `GET /ui/telemetry/summary?range=24h|7d|30d`, `GET /ui/telemetry/turns/{call_id}/requests`, and **`GET /ui/telemetry/weekly?weeks=1..104`** (cookie-only, `401` on Bearer; ISO weeks `Monday–Sunday`, `Europe/Berlin`, combining Gateway rollups with fail-soft `local-router` `/v1/usage/weekly`, weekly `anomalies`, and `by_root_session_class`).
  - `local-router` (`:21080`): `GET /v1/usage/requests`, `GET /v1/usage/audit` (with `service`/`exclude_service` filters + `1000` cap), and **`GET /v1/usage/weekly?weeks=1..104`**.

- **Principal I/O, Presence, PIM, Voice Notes & `0`-LLM BioFeedback:**

  - `GET/POST /v1/{informs,approvals,asks}`, `GET /v1/attention`, `POST /{v1,ui}/presence/{routing,dnd}` (`auto | desktop | mobile | dnd`), `GET /v1/pim/summary` (non-PII + `degraded`/`error_sources`), `GET /ui/pim` (cookie-only), `GET /ui/biofeedback` (cookie-only, incl. `trend_14d` & `latest_scale`), `GET /v1/biofeedback/summary` (non-PII), `POST /{v1,ui}/biofeedback/checkin`, **`POST /v1/biofeedback/log`** (Bearer returns non-PII `summary` only), **`POST /ui/biofeedback/log`** (cookie+CSRF returns full `snapshot`; writes `$LIFEOS_CWD/USER/STATE/body.jsonl`), `POST /{v1,ui}/voice-notes` (`400` on `audio_path`; auto-logs bodyscale transcripts).
  - `token:desktop-bridge` (`principal_verified=True`) callbacks: `/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`.

- **Work Board (`/v1` ↔ `/ui` parity):** `plan`, `artifacts`, `evidence/{pack_id}/diff.html`, `run`, **`POST /{v1,ui}/board/verify-all`**, **`POST /{v1,ui}/board/cards/{card_id}/verify-applicable`**, **`POST /{v1,ui}/board/cards/{card_id}/replan`** (`{mode: "fresh"|"extend", note?}` from `planned | review | approved_to_ship`), **`POST /{v1,ui}/board/cards/{card_id}/merge`** (`{source_id, swap}`, `409` on `private_required -> non_private`), `request-changes` (`adjust | extend | replan`, accepting `approved_to_ship`), `park` (`someday | blocked | paused-in-review | obsolete`), `reorder`, plus write-boundary `work_redact.py` on non-private/hybrid cards.

### German ISO QWERTZ Keymap (7 Locked Globals + Conflict-Free In-App)

- **7 Global Desktop Hotkeys (native `mypai@mypai` `Main.wm.addKeybinding` & `shortcuts.py` mirror; retiring `Super+Shift+{W,D,X}`):** `Super+Shift+<` (`<Super>greater` / `<Super><Shift>less`, central Console toggle), `Super+Shift+A` (Attention Inbox), `Super+Shift+Y` (Half↔Full mode), `Super+Shift+S` (Screen Capture), `Ctrl+Alt+Space` (Dictate), `Super+Shift+E` (Quick Voice Note), `Super+Shift+C` (Live Voice / Audio Dock).
- **Conflict-Free In-App Console & WebUI Chords:** `Alt+Shift+W/S` or `Alt+Shift+↑/↓` (vertical rows: `Sessions ↑ Chat ↓ Board ↓ PIM+Bio ↓ Host`), `Alt+Shift+A/D` or `Alt+Shift+←/→` (horizontal depth), `Alt+Shift+1..5` (direct row jump), `Alt+Shift+F`/`f` (Half↔Full), `Alt+Shift+H` (Focus Halo), `Tab` (Left↔Right pane), `/` (search), `?`/`/hotkeys` (searchable Hotkeys modal), `i` (composer), `1..5` (remembered sub-tabs / Ask options), `a` (unified Approve/Promote/Ship), `x` (Deny/Dismiss), `e` (Detail/Edit), `d` (Discuss), `v`/`Shift+V` (Verify / Verify All), `m` (Merge), `p` (Park/Resume), `r` (Replan), `Del` (Delete card confirmation modal), layered `Esc`.

See [Gateway & Work Board](gateway-and-board.md) for complete route tables and schemas.

---

## 4. Verified Dagu `v2.32.1` HITL Endpoints & Orchestration Split (25 DAGs)

Loopback Basic-Auth REST calls in `DaguClient` (`src/mypai/http_clients.py`; strictly internal to `mypai-gateway`, never exposed to agent sandboxes):

| Method & Path | Purpose |
| :--- | :--- |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/complete` | Complete a waiting `action: human.task` step with typed form `inputs` (`expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/push-back` | Rewind a `human.task` step to `rewind_to` with feedback (`expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/resume` | Resume a paused DAG run after human task resolution |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/{approve,reject,push-back}` | Resolve a legacy `approval` step |
| `GET /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/log` | Fetch step stdout/stderr log for the live viewer |

**Path A Orchestration Split (25 DAGs total under `config/workflows/dags/`):**

- **Work Board (`BoardDispatcher` + `BoardService` — 8 stage DAGs):** `intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial` (all carry `handler_on.{success,exit}` `board-stage wake` callbacks; `verify-*` uses measured-keep + `VERIFY_STOP_REASONS`: `plateau | target | budget | abort | reviewed`).
- **Scheduled, On-Demand, Optimization & HITL (17 DAGs):** `lifeos-{vigil-tick,memory-consolidation,state-log-pruning,proposal-gc,security-hygiene}`, `lifeos-cost-aggregation` (nightly `15 3 * * *` / on-demand), `pim-sync-local`, `pricing-check`, **`board-dedup-triage`** (daily `07:15` on `cron-local` running Verify-Before-Merge applicability check before emitting non-destructive `AK-` merge proposals), **`hillclimb-local`** (`exec-local`, `lifeos=true`, submitting winning held diffs as Gateway `AP-` approvals), `morning-brief` (`08:30`, `POST /v1/chat/starters`), `evening-review` (`21:30`, `POST /v1/chat/starters`), `weekly-review`, `monthly-review`, `assay-evals`, `multimodal-ingest`, `hitl-smoke` (pre-gate `board-stage wake`).

---

## 5. Entity ID Prefixes (RFC 9562 UUIDv7, `src/mypai/ids.py`)

| Prefix | Entity |
| :--- | :--- |
| `IN-` | Principal inform |
| `AK-` | Principal ask / clarification |
| `AP-` | Principal approval |
| `AT-` | Attachment |
| `CL-` | LLM call / telemetry turn |
| `WK-` | Work Board card |
| `EP-` | Work Board evidence pack |
| `PL-` | Work Board plan artifact |
| `TN-` | Managed session turn |
| `FB-` | Shared UI visual feedback / wish-queue item (`~/agent-shared/ui-feedback/`) |

---

## 6. Logical Model-Class Aliases

Physical model identifiers live **only** in `config/inference/router.yml`, `config/inference/strata.json`, `local-inference.yml`, and telemetry header `X-MyPAI-Resolved-Model`:

| Logical ID | Router Backend | Notes |
| :--- | :--- | :--- |
| `chat` | `backends.chat` | Primary reasoning/coding chat model (`efforts: [low, medium, xhigh]`, `alwaysSendMaxTokens: true`) |
| `tiny` | `backends.tiny` | Fast classification, dictation cleanup, summaries, lightweight hooks (`PromptProcessing.hook.ts`, `MicroIntegrity.hook.ts`, `alwaysSendMaxTokens: true`) |
| `embedding` | `backends.embedding` | Vector embeddings (`1024`-dim) |
| `fim` | `backends.fim` | Fill-in-the-middle editor completion (`f16` KV, Zed `"subtle"`, fast-shed `429`) |
| `stt` | `backends.stt` | Speech-to-text transcription (`sherpa-onnx` CPU) |
| `tts` | `backends.tts` | Text-to-speech synthesis (`kokoro-onnx` CPU) |
| `image` | `backends.image` | Image generation (optional / disabled by default) |
| `rerank` | `backends.rerank` | Document reranking (reserved / disabled by default) |

See [Local Inference Stack](inference.md) for backend details and SSOT `config/pricing.yml`.

---

## 7. Canonical Environment Variables & Shared Helpers

Resolved centrally in `src/mypai/defaults.py`, `src/mypai/gateway/role_auth.py`, and `src/mypai/cli/telemetry.py`:

| Variable | Purpose |
| :--- | :--- |
| `LOCAL_ROUTER_BASE_URL` | Primary local-router URL override (normalized to end in `/v1`; falls back to `OPENAI_BASE_URL`) |
| `OPENAI_BASE_URL` | Secondary OpenAI-compatible router URL override |
| `PRINCIPAL_GATEWAY_URL` | Principal Gateway base URL override (`http://127.0.0.1:22085`) |
| `MYPAI_GATEWAY_TOKEN` | Single role-scoped Bearer token injected into each sandbox, service, CLI, or worker (replaces retired shared tokens) |
| `MYPAI_TOKEN_{ADMIN,COORDINATOR,PEER,LIMITED,DAGU_INTERNAL,DESKTOP_BRIDGE}` | Gateway-only secret inputs seeding `RoleTokenRegistry` (stripped from all child processes via `sanitize_child_gateway_env()`) |
| `DAGU_BASE_URL` | Dagu HTTP API base URL override (Gateway-internal only) |
| `MYPAI_PROMPTS_DIR` | Override directory for `src/mypai/prompts.py` (default `~/.omp/agent/prompts`) |
| `MYPAI_CALL_ID` / `MYPAI_PARENT_CALL_ID` | ASCII-sanitized (`^[A-Za-z0-9._:-]{1,128}$`) turn & parent `CL-*` IDs propagated across RPC, `omp-call`, `agy-call`, `OmpHooksBridge.ts`, `llm-call`, and Dagu |
| `MYPAI_CALL_TITLE` | Sanitized (`<= 128` chars) active turn title propagated into child hooks |
| `LIFEOS_HOOK_NAME` / `LIFEOS_HOOK_MODEL` / `LIFEOS_FOLLOWUP_MODEL` | Active LifeOS hook label, optional fail-local `tiny` override, and `followup_model=off` default |
| `MYPAI_SESSION_NAME` | Gateway-managed session name exported by `OmpRpcProcess` for mesh correlation & deduplication |
| `MYPAI_CALLER_SOURCE` / `MYPAI_CALL_SOURCE` / `MYPAI_CALLER_TYPE` | Provenance labels scrubbed via `resolve_caller_type()` |
| `AGY_EPHEMERAL` / `OMP_EPHEMERAL` | Caps ephemeral workers to `limited` MCP surface (9 tools) and suppresses interactive hooks/voice |
| `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` | Standard XDG roots |
| `LIFEOS_DIR`, `LIFEOS_CWD` | LifeOS runtime and private workspace roots (local private units only) |

---

## 8. Prompt SSOT (`omp/agent/prompts/`)

Loaded fail-closed via `mypai.prompts.load_prompt_asset()` / `render_prompt_asset()`:

- `judges/policy-judge.md` — `tool_agent` policy reviewer (explicitly forbids `bash`, tightened JSON schema)
- `judges/review-judge.md` — `direct_llm` Work Board plan & ship reviewer (`max_tokens: 8192`, relaxed schema + retry)
- `voice-assistant.md` — unified voice assistant instructions
- `dictation-cleanup.md` — STT dictation cleanup template
- `board-privacy-classifier.md` — fail-closed Work Board intake privacy classifier
- `board-verify-applicable.md` — read-only `policy-judge` applicability verifier (`valid | partially_valid | obsolete`, `llguidance` `json_schema` on local Strata)
- `board-planner.md` — Work Board planner prompt
- `board-verifier.md` — independent Evidence Pack verifier prompt
- `signal-harvester.md` — nightly signal harvester prompt
- `media-briefing.md` — spoken audio briefing script template
- `voice-note-router.md` — strict JSON `VoiceNoteRouter` classifier (`board | wish | note | chat`)
- `board-dedup.md` — structured JSON duplicate-idea verifier for `board-stage dedup-ideas` & `board-dedup-triage.yaml`
- `morning-brief.md`, `evening-review.md` — conversational morning & evening `ConversationStarter` ritual prompts
- `session-summary.md`, `principal-chat.md`, `lifeos-ops.md`

---

## 9. Unified `DecisionEngine` & Failure Taxonomy

Configured under `decisions:` in `config/gateway.yml` (implemented in `src/mypai/gateway/decisions.py`, audited in `decision_audit`):

- **Kinds:** `approval` | `ask` | `workflow_human_gate` | `board_triage` *(Work Board `plan_review` & `ship_review` use `kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`; applicability uses `verify_applicable` with `llguidance` `json_schema` `response_format` on local Strata)*
- **Origin types:** `session` | `terminal_escalate` | `mcp` | `workflow` | `board`
- **Risk levels:** `low` | `normal` | `high` *(hard Python floor: `high` can never run in `delegate` mode)*
- **Policy modes:** `human_only` | `advisory` | `delegate` *(incl. AFK/DND `policy-judge` delegation on non-high-risk `terminal_escalate` & `workflow_human_gate`)*
- **Verdict actions:** `approve` | `revise` | `deny` | `escalate_human` | `escalate_high_risk`
- **Confidence levels:** `high` | `medium` | `low`
- **Runner profiles:** `direct_llm` (`review-judge`, `max_tokens: 8192`, 0 tools) | `tool_agent` (`policy-judge`, `omp-call --workflow --no-tools --tools read,grep,glob`, `60 s` SLA, process-group `os.killpg` cleanup)
- **Failure taxonomy (`error_class`):** `infra_unavailable` | `timeout` | `build_error` | `verify_error` | `policy_violation` | `unknown`
- **Verify stop reasons (`VERIFY_STOP_REASONS`):** `plateau` | `target` | `budget` | `abort` | `reviewed`
