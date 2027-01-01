# Principal Gateway & Work Board (`mypai-gateway`, `:22085`)

`mypai-gateway` (`127.0.0.1:22085`, `bin/mypai-gateway`) is the deterministic, fail-closed, channel-agnostic control plane and I/O hub between the Principal and MyPAI (`omp`, `agy`, `lifeos`, Pulse, Dagu). It owns **Role-Bound Token Auth (`RoleBearerAuthMiddleware`)**, the **Unified `mypai` MCP Control Plane** (`GatewayMeshHub`, `/v1/workflows/*`, `/v1/media/*`, `/v1/privileged/run`), **Single-Origin Cookie Proxies (`/pulse/*`, `/dagu/*`)**, **Zero-Polling Wake Routes & Min-Heap Lifecycle**, **Formal Session Lifecycle & Two-Stage Stall Watchdog**, **Recursive Call-Tree, ROI & 2-Year ISO-Week Rollups**, **SSOT Pricing valuation**, **`DecisionEngine` (`llguidance`)**, **`HitlBridge`**, **PIM / `0`-LLM BioFeedback (`body.jsonl`) / `OpenLoops` projections**, and the **Auto-Decision-First Work Board** orchestrator (`WorkRedact`).

---

## 1. Architecture & Request Flow

Every inbound event passes through deterministic zero-LLM fast paths first. Only explicit plain chat or policy-delegated judge decisions wake a model.

```mermaid
flowchart LR
    IN["Inbound (WebUI · Quake · Signal · mypai MCP)"]
    AUTH["RoleBearerAuth / UI Cookie + CSRF"]
    CMD["Slash Commands & Fast Paths (0 LLM)"]
    PR["Presence, 4-Mode Router & Watchdog"]
    DEC["DecisionEngine (review · policy)"]
    CHAT["Named Sessions (principal-chat · lifeos-ops)"]
    BRD["Work Board Dispatcher (8 stage DAGs)"]
    PG[("PostgreSQL 18 (001–018)")]

    IN --> AUTH --> CMD
    CMD --> PR
    CMD --> CHAT
    CMD --> BRD
    PR <--> DEC
    DEC & CHAT & BRD --> PG
```

- **Canonical runtime config (`config/gateway.yml`):** Deployed to `~/.config/mypai/gateway.yml` and passed via `--config`. Fails closed if missing or invalid (zero repo-path lookups).
- **Secrets (`%t/sandbox-ctl/mypai-gateway.env`):** `MYPAI_TOKEN_{ADMIN,COORDINATOR,PEER,LIMITED,DAGU_INTERNAL,DESKTOP_BRIDGE}`, `PRINCIPAL_GATEWAY_UI_PASSWORD` (strictly on `mypai-gateway`, never agent sandboxes), `SIGNAL_OWNER_UUID`, `DAGU_AUTH_BASIC_PASSWORD`, and `PULSE_AUTH_TOKEN`. `sanitize_child_gateway_env()` strips `MYPAI_TOKEN_*` from all spawned child processes; `GH_TOKEN` and `HF_TOKEN` are stripped from the gateway environment.
- **PostgreSQL durability (`:5432`, `mypai_gateway`):** Prefixed RFC 9562 UUIDv7 IDs (`src/mypai/ids.py`: `IN-`, `AK-`, `AP-`, `AT-`, `CL-`, `WK-`, `EP-`, `PL-`, `TN-`, `FB-`) with trailing-4-hex fail-closed short handles and `LISTEN request_resolved` wakeups.

---

## 2. Six Role-Bound Tokens & Authentication Boundaries

`RoleBearerAuthMiddleware` (`src/mypai/gateway/role_auth.py`) and `UiAuthManager` (`src/mypai/gateway/ui_auth.py`) enforce strict cryptographic identity boundaries (failing closed with `503` if server-side credentials are unset, `401` on missing auth, `403` on token/role/CSRF/Origin mismatch):

- **Public:** `GET /health` only.
- **UI Session Cookie (`/ui*`, `/pulse/*`, `/dagu/*`):** Authenticates the human Principal against `PRINCIPAL_GATEWAY_UI_PASSWORD` (or single-use `/v1/ui/tickets` minted by `token:desktop-bridge` for `mypai-dropdown`) via PostgreSQL `principal_ui_sessions` (`mypai_ui_session`, `HttpOnly; SameSite=Strict; Path=/`). Mutating UI routes (including `POST /ui/sessions/steer`, `POST /ui/sessions/abort`, `POST /ui/host/media`, `POST /ui/chat/settings`, and `POST /ui/biofeedback/checkin`) require cookie + constant-time `X-CSRF-Token` + Same-Origin checks (`403` on failure) and audit-log to `principal_gateway_events`. Cookie-only read routes (`/pulse/*`, `/dagu/*`, `/ui/sessions/live/*`, `/ui/telemetry/*`, `/ui/pim`, `/ui/biofeedback`) reject Bearer tokens (`401`) and cross-origin requests (`403`).
- **Six Cryptographically Role-Bound Bearer Tokens (`RoleTokenRegistry`):** Seeded from `MYPAI_TOKEN_*` with SHA-256 digests synced into `principal_role_tokens` (`CHECK (token_id = 'token:' || role)` and `CHECK (principal_verified = (token_id = 'token:desktop-bridge'))`). Every caller carries only its single `MYPAI_GATEWAY_TOKEN`; Gateway derives `(caller_role, principal_verified)` strictly via constant-time digest lookup (zero spoofable role headers):

  - `token:admin` (`antigravity-gui`, interactive `local-lifeos`/`omp`) — full 35-tool MCP + `POST /v1/system/{upgrade,restart}` (`HIGH-RISK` Principal-approved).
  - `token:coordinator` (`session:principal-chat`) — 33-tool MCP (peers, workflows, board, media/MPRIS, privileged-run requests; no `/v1/system/*`).
  - **`token:peer` (`session:lifeos-ops`, `session:agy-ops`, standard workers)** — 27-tool MCP (human I/O, board, media, read/send peers, non-admin DAG execute).
  - `token:limited` (`AGY_EPHEMERAL=1`, `omp-call --ephemeral`) — 9-tool minimal inform/ask/health/media surface.
  - `token:dagu-internal` (`mypai-dagu*`) — `/internal/board/*` Proof-of-Dispatch callbacks and `POST /internal/privileged/run`.
  - `token:desktop-bridge` (`mypai-desktop-bridge` & `mypai-dropdown` ticket mint) — sole Bearer identity with `principal_verified=True` (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`).

- **Single-Origin Proxies:**

  - **`/pulse/*` (`src/mypai/gateway/pulse_proxy.py`):** Cookie-only HTTP + WS + SSE reverse proxy to `127.0.0.1:31337` injecting `X-Pulse-Token`, forcing `Host: 127.0.0.1:31337`, stripping forwarding headers, disabling SSE/WS buffering (`120 s` idle), and rewriting Next.js `basePath: "/pulse"`.
  - **`/dagu/*` (`src/mypai/gateway/dagu_proxy.py`):** Cookie-only Principal debug backhatch to `127.0.0.1:22080/dagu/*` injecting Basic Auth server-side (`DAGU_AUTH_BASIC_*` removed from all agent sandboxes).

- **Containment invariants:** Reserved metadata stripping (`system_op`, `delegation_verdict`, `form_answers`, `desktop_answers`, `approver`); `callback_url` allowlist (`dagu://` or loopback `http://`); plan preview (`GET /v1/approvals/{id}/plan`) reads only registered `plan_file_path` after `realpath()` verification inside allowed roots; attachment and `artifact_dir` / `diff.html` symlink escapes fail with `400`/`403`.

---

## 3. Unified Chat, Starters, Friction Loop & 20 Slash Commands

### Unified Timeline Fold-In, `ConversationStarter` & Friction Capture

- **Canonical `source_channel` & `kind` (`017_phase21_m0.sql`):** `principal_chat_turns` records `source_channel` in `('webui', 'gnome-webview', 'signal')` and `kind` in `('chat', 'slash_command', 'starter', 'action_resolution', 'inform_ack', 'media_inbound')` with indexed `ref_entity_id`.
- **`0`-LLM Timeline Fold-In (`append_timeline_fold`):** Resolving `AP-`, `AK-`, Work Board gates, or marking `IN-` read persists a compact inline turn and broadcasts an SSE `chat` delta without waking the LLM. Passive `<gateway-context>` injects recent outcomes and unread `IN-` handles/titles and auto-marks explicitly referenced `IN-` notices read.
- **`POST /v1/chat/starters` (`ConversationStarter`):** Persists a `kind: "starter"` turn and routes using `2h` (`7200 s`) surface continuity (`last_interaction_surface`), falling back to `preferred_if_unsure` while respecting DND/silent hours and notifying desktop via toast/LED only (never unsolicited Quake auto-pop). Used by `morning-brief.yaml` and `evening-review.yaml`.
- **Friction & Issue Capture (`GET/POST /ui/chat/settings` + `/friction [on|off]`):** Default `false` (`chat.friction_capture_enabled`). When enabled, `chat_memory.py` distills tool/workflow friction and spotted issues during context saves and files deduplicated cards into Work Board `ideas`.

- **Single Slash Command Registry (`src/mypai/gateway/slash_commands.py`):** One canonical registry (`SLASH_COMMANDS`, exposed at `GET /{v1,ui}/chat/commands`) powers Signal (`inbound.py`) and WebUI/Quake `#/chat` (`POST /{v1,ui}/chat/send` / `turns` with capture-phase `/` autocomplete). `/` slash commands execute even when `delivery_mode` is `steer` or `follow_up`. Zero commands use `shell=True`; `/system` stays strictly `HIGH-RISK` approval-gated:

| Command | Aliases | Category | Behavior |
| :--- | :--- | :--- | :--- |
| `/help [cmd]` | — | `general` | Categorized overview or single-command usage |
| `/status` | `/update` | `general` | Live digest of open approvals, board gates, questions, unread notices & status |
| `/wish <note>` | — | `general` | File a `FB-<uuidv7>` visual UI wish |
| `/hotkeys [filter]` | `/keys` | `general` | Open searchable Hotkeys modal or filter shortcut reference |
| `/bio [+2 b1 neck note \| weight 78.4 fat 14.2 muscle 61.5]` | — | `general` | `0`-LLM BioFeedback & Bodyscale logging (`body.jsonl`) or 1-tap Signal poll |
| `/mode [auto\|desktop\|mobile\|dnd [dur]]` | `/dnd` | `routing` | View or switch 4-mode routing (e.g. `/dnd 30m`) |
| `/new` | — | `session` | Close active session cleanly and prepare a fresh `session:principal-chat` |
| `/close` | — | `session` | Summarize (`tiny`) and return `session:principal-chat` to `standby` (`0 MiB`) |
| `/abort` | `/stop` | `session` | Abort active turn & purge queued steers/outbound buffers |
| `/queue <msg>` | — | `session` | Queue `follow_up` after active `session:principal-chat` turn |
| `/friction [on\|off]` | — | `session` | Inspect or toggle Friction & Issue distillation into Work Board `ideas` |
| `/approvals` | — | `decisions` | List open Principal approval requests |
| `/ok [id] [note]` | `/approve` | `decisions` | 0-arg interactive stepper, or direct approval by handle/`AP-` ID |
| `/no <id> [note]` | `/deny` | `decisions` | Deny pending request by short handle or `AP-` ID |
| `/askme` | — | `decisions` | Interactive step-through of all waiting `AK-` questions |
| `/board [list\|add\|promote\|ok\|ship\|changes\|merge\|verify\|park\|resume ...]` | — | `board` | Inspect, verify applicability, or transition Work Board cards |
| `/ps` | — | `agents` | List live gateway sessions, `omp` mesh peers, and running workflows |
| `/steer <target> <msg>` | — | `agents` | Live steer/follow-up into `session:<name>`, `pid:<N>`, or `self` (audit-logged) |
| `/run [dag] [args]` | `/workflow`, `/workflows` | `workflows` | List Dagu workflows or trigger a run |
| `/system [upgrade [target]\|restart <unit>]` | — | `system` | Request `HIGH-RISK` approval-gated host upgrade or restart |

---

## 4. Zero-Wait Signal Ladder, Durable UX State & Presence Routing

Allowlisted, deduplicated inbound Signal events flow through `InboundRouter.handle_event()` in strict priority order (with the legacy `2.5s`/`8s` plain-text coalescer deleted — plain text executes at **`0ms`**, keeping a `1.5s` grace strictly for bare attachment-only drops):

1. **Priority-0 emergency stop (`xxx` / `/stop`)** — `0 ms`, atomically aborts active turn, cancels grace timers, purges `SignalChannel._queue`, and confirms stop.
2. **`✓✓` read receipts (`receiptMessage`), `editMessage` & `remoteDelete`** — `0 ms`, sets `read_at`, auto-cancels pending unread-timeout escalations, closes redundant GNOME banners, parses inbound edits/deletes, and emits SSE `chat_read_receipt`.
3. **All-message actionable reactions (`👍`, `👎`, `🔍`, `⏸️`, `⏭️`, `❓`, `📌`, `👀`, `1️⃣`–`4️⃣`, `↩️`)** — `0 ms`, resolves approvals/board gates (`✅` ack), triggers `👎` 1-line note prompt, attaches plans/`diff.png`+`diff.html` (`🔍`), parks (`⏸️`), marks `IN-` silently read (`👀`), files to `ideas` (`📌`), or requests elaboration (`❓`).
4. **Native poll vote (`pollVote`)** — `0 ms`, records answer in `principal_asks` (or `0`-LLM BioFeedback poll).
5. **Deterministic swipe-replies (`1,2,4 <note>`, `adjust:|extend:|replan: <note>`, `y`/`n`)** — `0 ms`, resolves multi-select `AK-` answers (`✅` + `↩️` 2m edit window) or Board revisions in 1 step.
6. **Slash command (`/...`)** — `0 ms`, dispatched through unified `slash_commands.py` (incl. `0`-LLM `/bio` shorthand & polls, `/board verify`, `/hotkeys`).
7. **Voice note (`audio/*`)** — `0 ms`, transcribes via CPU `sherpa-onnx` (`:21080/v1/audio/transcriptions`), auto-logging bodyscale transcripts via `parse_bodyscale_transcript` directly to `body.jsonl` (`finally:` temp-file cleanup).
8. **Zero-Wait Progress Choreography (`SignalChannel.promote_progress_bubble`, `SIGNAL_EDIT_MAX_CHARS = 3500`):** `0ms` `✓✓` + typing → `3.0s` minimal `⏳` → `8.0s` `⏳ Thinking…` → tool edit (`>= 2.0s` throttle) → steer `👀` on the same bubble → in-place `(edited)` final reply (`0 DELETED`), followed by a quiet `noUrgent` pending-decisions micro-notice (count-change or `15m` throttle).

**Durable Signal UX State (`principal_signal_ux_state`):** Persists `kind IN ('stepper', 'deny_note', 'edit_window', 'pending_notice')` across restarts with expiry indexing and bounded TTL pruning.

**Decoupled `0`-LLM BioFeedback & Bodyscale:** Logs directly to `$LIFEOS_CWD/USER/STATE/body.jsonl` via `POST /ui/biofeedback/log` (cookie+CSRF, returns full `snapshot`) and `POST /v1/biofeedback/log` (Bearer, strictly non-PII `summary` only), extending `GET /ui/biofeedback` with `trend_14d` and `latest_scale`.

### Urgency × Channel Matrix & Enriched `PresenceSnapshot`

| Urgency | Desktop Active & `!DND` & `!in_meeting` | Desktop Away / DND / Meeting, Signal `!silent` | Both Unavailable / DND / Silent |
| :--- | :--- | :--- | :--- |
| **`low`** | Quiet Unified Chat Inbox + top-bar LED | Quiet Unified Chat Inbox + top-bar LED | Quiet Unified Chat Inbox + top-bar LED |
| **`normal`** | Single active channel (`desktop`, or `messenger` if `mobile`/sticky) | Signal (or `in_meeting_deferred` if active non-cancelled/non-free meeting) | Quiet Inbox (no later auto-flush) |
| **`urgent`** | `cc_both` (Desktop banner + Signal; muted if in GSConnect phone call) | Signal (bypasses silent hours when configured) | Bypass silent hours if `high_risk_bypass_silent_hours: true` |

`PresenceSnapshot` tracks canonical `last_interaction_surface` (`webui | gnome-webview | signal`), `messenger_silent_hours.{enabled,start,end,timezone,active,next_change_at}`, `desktop_music` (MPRIS state + inline `POST /ui/host/media` control), `mic_recording`, and `in_meeting` (with cancelled/free event filtering and stale meeting-state clearing in `pim.py` & `lifecycle.py`).

---

## 5. Formal Session Lifecycle, Stall Watchdog, `DecisionEngine` & `HitlBridge`

### Formal Session Lifecycle & Two-Stage Stall Watchdog (`src/mypai/gateway/watchdog.py`)

- **States (`SessionLifecycleState`):** `standby` (0 MiB process off) ↔ `idle` (warm with auto-standby timer) ↔ `waiting` (approval/ask) ↔ `running` (active turn) → `stalled` / `aborted` / `finished`.
- **Two-Stage `SessionStallWatchdog`:** Stage 1 executes zero-LLM deterministic probes (PID liveness, orphaned `AP-`/`AK-` waits, recent stream activity); Stage 2 emits a Principal `IN-` alert with `[Live View] [Steer] [Abort]` actions, enforcing unified turn timeouts (`default_turn_timeout_seconds: 300`, `hard_abort_ceiling_seconds: 900`, `workflow_idle_stall_seconds: 120`) and fast graceful RPC shutdown under `TimeoutStopSec`.
- **Server-computed steering (`steerable`, `steer_target`):** `GET /ui/sessions/live/*` returns server-computed steerability alongside `lifecycle_state` and `stall_reason`; `POST /ui/sessions/steer` and `POST /ui/sessions/abort` enforce UI cookie + `X-CSRF-Token` + Same-Origin and audit-log to `principal_gateway_events`.

### Named RPC Sessions (`config/gateway.yml`)

- **`session:principal-chat`:** `kind: chat`, `start: on_demand`, `unload_on_idle: 3600`, `token:coordinator`, `bin: lifeos`, overlay `principal-chat.yml`, preamble `prompts/principal-chat.md`, `300 s` turn / `900 s` hard ceiling, warm idle summary via `tiny`, hybrid `pgvector` + `pgroonga` RRF recall, `0 MiB` RAM in `standby`.
- **`session:lifeos-ops`:** `kind: agent`, `start: on_demand`, `unload_on_idle: 1800`, `token:peer`, `bin: lifeos`, `cwd: $LIFEOS_CWD`, preamble `prompts/lifeos-ops.md`, serialized single-active-caller isolation with **auto-reset between unrelated callers or `>32k` ctx**.
- **`session:agy-ops`:** Enabled via **`RemoteSocketSession`** (`sessions[].socket_path: $XDG_RUNTIME_DIR/mypai/agy-ops/agy-ops.sock`) connecting to the isolated non-private `mypai-agy-ops.service` unit (zero `mounts.private`, `mypai-dbus-secrets-proxy`, `token:peer`, pre-bound `0600` UDS).

### Zero-Polling Internal Wake Routes, Min-Heap Lifecycle & Inline Cleanup (Milestone 22)

- **Internal wake routes (`/internal/*`, `token:dagu-internal` / `token:desktop-bridge`):** `POST /internal/workflows/hitl/wake` wakes `HitlBridge` on Dagu `handler_on` and pre-gate `hitl-smoke` events; `POST /internal/board/wake` wakes `BoardDispatcher` on all 8 Work Board stage DAG `handler_on.{success,exit}` callbacks (via `board-stage wake`, zero raw `curl`).
- **Event-driven runtime loops:** Replaced steady-state polling across `hitl_bridge.py`, `board_dispatcher.py` (with a bounded 2-retry `2.5 s → 5.0 s` post-exit drain check strictly for dispatchable local work, excluding unapproved `planned` cards), `sessions.py`, `approvals.py`/`asks.py` (PG `LISTEN request_resolved`), `mesh_client.py` (reader push callbacks + `watchfiles` `daemon.sock`), and `lifecycle.py` (min-heap next-deadline `loop.call_at` + `watchfiles.awatch` on `PIM/state/latest.json`). `mypai-gateway` also pushes debounced (`120 ms`) non-PII top-bar counters to `mypai-desktop-bridge` `POST /v1/indicator` on `UiEventBus` changes. See the [Polling Exception Register](naming-and-contracts.md#polling-exception-register-zero-polling-policy).
- **Inline cleanup & bounded TTL retention:** Fixed inline UI session expiry revoke (`ui_auth.py`), unlinked RPC `_turn_context_file` on turn end/`close_session`, purged `principal_message_refs` on terminal approval/ask/board states, assigned boot orphan-summary reconciliation strictly to `PrincipalChatController.start()` (`LifecycleEngine` `reconcile_orphans=False`; `chat_memory.py` `tiny` summary capped at `384` tokens / `90 s` to prevent iGPU retry loops), added startup-only crash-safety sweep (`mypai-rpc-turns/*`, `.tts-tmp`/`*.tmp`, `agy-hook/*.json > 24h`), and pruned `principal_inbound_dedup`, `principal_outbound_dedup`, `principal_informs`, and `principal_signal_ux_state` via indexed TTL pruners.

### Unified `DecisionEngine` (`src/mypai/gateway/decisions.py`) & `HitlBridge`

- **Hard Python floor:** `risk_level == "high"` (including `/v1/system/{upgrade,restart}`, `/v1/privileged/run`, secret ops, destructive mutations, privacy downgrades) can **never** run in `delegate` mode.
- **Two hardened judge profiles (`llguidance` enabled on local Strata):**

  - `review-judge` (`direct_llm`, logical model `chat`, `reasoning_effort: medium`, **`max_tokens: 8192`** up to `32768` cap, `90 s` timeout, `0` tools): dropped `additionalProperties: False` on `REVIEW_JUDGE_JSON_SCHEMA` with automatic schema-relax retry on HTTP `502`/`structured_output_failed` or empty `finish_reason=length`.
  - `policy-judge` (`tool_agent`, `omp-call --local --lifeos --workflow --no-lifeos-prompt --tools read,grep,glob` + `--no-tools`, `60 s` timeout): fail-closed `_assert_read_only_tool_agent_command()` enforces both `--no-tools` (zero MCP, extensions, or hooks) and read-only `--tools`; spawns in a dedicated process group (`start_new_session=True` + `os.killpg` on timeout) with explicit `MYPAI_CALL_ID`, `MYPAI_CALLER_TYPE=workflow`, `MYPAI_CALL_SOURCE`, and `MYPAI_SESSION_TITLE`, streaming live tokens/tools into Active & Named Sessions (`WK-xxxx · verify-applicable`) and marking timed-out turns `status="error"` cleanly.
- **Policy modes:** `session:lifeos-ops` `low`/`normal` → `delegate` (`policy-judge`); Work Board `plan_review`/`ship_review` `low` → `delegate` (`review-judge`), `normal`/`high` → `advisory`; `terminal_escalate` `low`/`normal` → `delegate` while `afk`/`dnd`, else `human_only`; general `dagu_hitl` `low`/`normal` → **opt-in `delegate` while `afk`/`dnd`** (high-confidence only; `high` risk strictly human-only), else `advisory`.
- **General Dagu `HitlBridge` (`hitl_bridge.py`):** Event-driven via `POST /internal/workflows/hitl/wake` callbacks + per-step `loop.call_at` timeouts (no `10s` polling loop) for `waiting` `action: human.task` and `approval` steps (`hitl-smoke.yaml`), evaluating via `DecisionEngine` first before surfacing to Unified Chat & Signal.

---

## 6. Recursive Call-Tree Telemetry, Hook ROI, 2-Year Weekly Rollups & SSOT Pricing

`principal_turn_telemetry` (`009` + `016` + `018`) stores fine-grained 30-day turns (`telemetry.retention_days: 30`) with `root_session_class` (`interactive-terminal | workflow | chat | realtime-audio`), complemented by **2-year (`104`-week) ISO-week (`Monday–Sunday`, `Europe/Berlin`) weekly rollups** (`principal_weekly_telemetry_rollups`, `principal_weekly_activity_rollups`, `src/mypai/iso_week.py`):

- **Single canonical `CL-*` Call-Tree & Live Workflow Streaming (`GET /{v1,ui}/telemetry/tree/{call_id}`):** Deleted duplicate `OmpRpcProcess.recent_turns` and `overview.py` `±5s` merge fuzz. `BaseRpcSession`, `omp/agent/models.yml` (`x-mypai-call-id` / `x-mypai-parent-call-id`), and `omp-call --workflow` (line-by-line NDJSON streaming via `TurnTelemetry.update()`) link every turn and `local-router` sub-request. `TurnTelemetry` auto-synthesizes `session_id="dagu:<dag>:<run_id>"` from Dagu env vars; `DaguWorkflowTrigger.active_runs()` queries active status codes (`1/7/5`) directly; `build_overview()` surfaces running `workflow`, `board:*`, and `decision:*` turns into **Active & Named Sessions**, collapses duplicate `/new` resets in `finished_agents` (preserving `session_id` for **`Live`** inspection), and `GatewayDatabase.get_turn_telemetry_tree()` runs a cycle-guarded PostgreSQL `WITH RECURSIVE` query joined fail-soft with `local-router` `/v1/usage/requests`.
- **Hook & Guard ROI (`GET /{v1,ui}/telemetry/roi`):** Surfaces Cost-vs-Catch breakdowns plus `omp v19.9.1` `get_context_breakdown` telemetry alongside `bench_pipeline_cost.py` (`hook_roi`).
- **Root-class filter & weekly rollups (`GET /ui/telemetry/weekly?weeks=1..104`):** `?root_session_class=` filters `/v1/telemetry/turns`; weekly rollups expose `anomalies` and `by_root_session_class` alongside fail-soft `local-router` `GET :21080/v1/usage/weekly`.
- **SSOT pricing (`config/pricing.yml` + `src/mypai/pricing.py`):** Mounted read-only in both `mypai-gateway` and `local-router`. `GET /ui/telemetry/summary?range=24h|7d|30d` computes read-time `api_equiv_usd` alongside metered `cost_usd` (`$0.00` for local inference & `agy` plan) and `pricing_meta`. Monthly `pricing-check.yaml` files an idempotent `non_private` Work Board `ideas` card on drift/staleness (`>90d`) without auto-overwriting `pricing.yml`.

---

## 7. Auto-Decision-First Work Board (`Verify → Merge → Rewind`), `OpenLoops` & `WorkRedact`

Postgres + Gateway (`BoardDispatcher` + `BoardService`) orchestrates 8 stage DAGs (`intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial`, all emitting `board-stage wake`) plus daily `board-dedup-triage.yaml` (`07:15`, Verify-Before-Merge ordering) and bounded local `hillclimb-local.yaml` (submitting winning held diffs as Gateway `AP-` approvals):

```mermaid
stateDiagram-v2
    ideas --> backlog : promote
    backlog --> planning : dispatch
    planning --> needs_plan_approval : plan ready
    needs_plan_approval --> building : approve_plan
    building --> verifying : build ok
    verifying --> review : verify ok
    verifying --> building : verify_error rewind
    review --> done : approve + ship-serial
```

- **Auto-Decision Applicability, Verify-Before-Merge, Rewind & Inline Cleanup (Milestone 22):**

  - **`Verify Still Applicable` (`POST /{v1,ui}/board/cards/{id}/verify-applicable`, `POST /{v1,ui}/board/verify-all`, `/board verify`):** Deterministic pre-check (`base_commit_sha`, referenced paths, recently `done` cards) → read-only `policy-judge` (`board-verify-applicable.md`, `llguidance` `json_schema`). `obsolete` + `high` (and non-`high` risk) auto-archives (`park_reason='obsolete'`, 1-click restore); `partially_valid` + `high` auto-rewrites in lane; `medium`/`low` annotates & parks (`paused-in-review`).
  - **Verify-Before-Merge & Real Merge Callback:** `board-dedup-triage.yaml` runs applicability verification first, then dedups survivors; `board:dedup` asks execute `merge_cards()` with `swap: bool` Target↔Source toggle and rationale payload.
  - **Rewind from `review`/`approved_to_ship`:** `POST /{v1,ui}/board/cards/{id}/replan` (`{mode: "fresh"|"extend", note?}`) and `request-changes` accept `approved_to_ship` (cancelling pending `ship-serial` dispatch).
  - **Synchronous `_cleanup_card_resources()`:** Invoked inline on delete, merge (`source`), scope change, `replan` (`fresh`), and `ship` — removing git worktrees (`--force`), `board/<id>` branches (`-D`), `<work_root>/<card_id>/`, and `principal_message_refs`.
- **Hybrid `privacy_scope`, `WorkRedact` & `OpenLoops`:**

  - `private_required`: DB constraint `chk_private_local_only` locks all 5 stages to `LOCAL / lifeos-local` (`$LIFEOS_CWD/WORK/<card_id>/`).
  - `non_private`: Default `intake=LOCAL`, `plan/build/verify=CLOUD/agy`, `ship=LOCAL` (`~/.local/state/mypai/work/<card_id>/`). **`src/mypai/gateway/work_redact.py`** automatically scrubs PII, secrets, and private paths at the Work Board write boundary (`board.py` & `board_schemas.py`). Downgrading `private_required → non_private` requires `actor="principal"` + `confirm_downgrade=true`.
  - **`src/mypai/gateway/open_loops.py`** provides mtime-cached fail-soft LifeOS OpenLoops briefing signals for rituals (`PimSnapshotReader` / `ritual_context()` in `pim.py`).
- **Measured-keep verify discipline:** `board-stage verify-audit` and `verify-{local,cloud}.yaml` emit explicit `VERIFY_STOP_REASONS` (`plateau | target | budget | abort | reviewed`).
- **6-class failure router (`error_class`):** `verify_error` (rewind to `building`, `max_attempts: 3`), `infra_unavailable` (backoff `60s → 180s → 600s`, `agy-call --probe` fast-fail), `build_error`/`timeout` (retry up to `3`), `policy_violation` (immediate `blocked`), `unknown` (bounded triage/park).

---

## 8. HTTP, SSE & WebSocket API Reference (`http://127.0.0.1:22085`)

### Auth, Proxies, UI, Telemetry, Live View, PIM & Bio-Feedback

| Method & Path | Auth | Behavior |
| :--- | :---: | :--- |
| `GET /health` | None | `{ok, db, channel, sse_connected, chat_state}` (`200` / `503`) |
| `GET /ui` · `/ui/app/*` · `/ui/assets/*` | UI Cookie | Svelte 5 50/50 SPA under strict CSP (`script-src 'self'`) |
| `GET/POST /ui/login` · `GET /ui/auth` · `POST /ui/logout` · `GET /ui/session` | Mixed | Password/ticket login (`principal_ui_sessions`), CSRF token & logout |
| `GET /ui/overview` · `GET /ui/events` | UI Cookie | Snapshot + zero-polling SSE (`approvals`, `asks`, `informs`, `chat`, `chat_read_receipt`, `session_live`, `sessions`, `telemetry`, `board`, `presence`, `inference`, `events`) |
| `ANY /pulse/{path:path}` · `ANY /dagu/{path:path}` | UI Cookie (+Origin on writes) | Single-origin cookie-only proxies (`401` on Bearer; server-side `X-Pulse-Token` / Basic Auth) |
| `GET /ui/pim` · `GET /ui/biofeedback` | UI Cookie | Read-only PIM & BioFeedback snapshots (incl. `trend_14d`, `latest_scale`; `401` on Bearer) |
| `POST /ui/biofeedback/log` · `POST /v1/biofeedback/log` | Cookie+CSRF / Bearer | `0`-LLM log to `body.jsonl` (`ui` returns full `snapshot`; Bearer returns strictly non-PII `summary`) |
| `POST /ui/biofeedback/checkin` · `POST /v1/biofeedback/checkin` | Cookie+CSRF / Bearer | Trigger async `BioFeedback.ts checkin` (`202`) |
| `GET /ui/telemetry/summary` · `.../turns/{call_id}/requests` · **`GET /ui/telemetry/weekly`** | UI Cookie + Origin | 24h/7d/30d summary (`api_equiv_usd`, `pricing_meta`), router drill-down & 104-week ISO-week rollups (incl. `anomalies`, `by_root_session_class`; `401` on Bearer) |
| `GET /{v1,ui}/telemetry/tree/{call_id}` · `GET /{v1,ui}/telemetry/roi` | Bearer / UI Cookie | Recursive Call-Tree (`WITH RECURSIVE` + router join) & Hook/Guard ROI + `get_context_breakdown` (`ui` `401` on Bearer) |
| `GET /ui/sessions/live/{rpc,dagu}/*` | UI Cookie + Origin | Scrubbed live trace + server-computed `steerable`, `steer_target`, `lifecycle_state`, `stall_reason` (`401` on Bearer) |
| `POST /ui/sessions/{steer,abort}` · `POST /ui/host/media` | UI Cookie + CSRF + Origin | Live steering/abort (validated steerable targets only) & inline MPRIS controls |
| `GET/POST /ui/chat/settings` · `POST /ui/capture` · `POST /ui/devices/{id}/action` | UI Cookie + CSRF + Origin | Friction capture toggle, portal capture (`AT-`) & GSConnect quick actions |
| `WS /ui/voice/realtime` | UI Cookie + Origin | Authenticated proxy to `ws://127.0.0.1:21080/v1/realtime` |

### Control Plane, Chat, Principal I/O, Presence, Sessions, Board, Privileged & System Ops

| Method & Path | Auth | Behavior |
| :--- | :---: | :--- |
| `GET /v1/mcp/capabilities` | Role Bearer | Server-computed tool surface (`admin` 35, `coordinator` 33, `peer` 27, `limited`/ephemeral 9) |
| `GET/POST /v1/peers/*` | Role Bearer | Gateway-owned `daemon.sock` mesh (`GatewayMeshHub`) |
| `POST /v1/workflows/{read,change,execute,watch}` | Role Bearer | Gateway-fronted Dagu API with server-side role & fail-closed cloud privacy guard |
| `GET /v1/media/models` · `POST /v1/media/{stt,tts,embedding,image,extract-document,desktop-sound,mpris}` | Role Bearer | Local inference media, `xberg`, and desktop-bridge audio/MPRIS |
| `GET /{v1,ui}/chat/commands` · `GET/POST /{v1,ui}/chat/turns` · `GET /v1/chat/stream` | Role Bearer / Cookie (+CSRF) | 20 slash commands (`/` works during `steer`/`follow_up`), canonical `webui\|gnome-webview\|signal` turns, SSE deltas |
| `POST /v1/chat/starters` | Role Bearer | `ConversationStarter` (`2h` surface continuity, `preferred_if_unsure`) |
| `GET /v1/attention` · `POST /ui/actions` · `GET/POST /v1/{informs,approvals,asks}` | Role Bearer / Cookie (+CSRF) | Unified attention queue, informs (`IN-`), approvals (`AP-`), asks (`AK-`) |
| `POST /v1/approvals/{id}/resolve` · `/v1/asks/{id}/answer` · `/v1/presence/{desktop,mobile}` · `/v1/desktop/dismissed` · `/v1/ui/tickets` | **`token:desktop-bridge`** | Sole `principal_verified=True` Bearer endpoints (`403` to all other tokens) |
| `GET /v1/presence` · `POST /{v1,ui}/presence/{routing,dnd}` · `GET /v1/{pim,biofeedback}/summary` | Role Bearer / Cookie | Enriched presence, 4-mode routing & strictly non-PII PIM/Bio summaries |
| `GET /v1/sessions` · `POST /v1/sessions/{name}/{start,stop,send,abort}` · `GET/POST /v1/telemetry/turns` | Role Bearer | Named RPC sessions (`TN-` turns, `202` active timeout) & monotonic `CL-` telemetry (`?root_session_class=`) |
| `GET/POST/PATCH/DELETE /v1/board/cards*` · `POST /{v1,ui}/board/verify-all` · `.../verify-applicable` · `.../replan` · `.../merge` | Role Bearer / UI Cookie | Work Board CRUD, `Verify Still Applicable`, `Replan Fresh`/`Extend`, `Merge` (`swap`), `diff.html`, `WorkRedact` & `_cleanup_card_resources()` |
| `POST /internal/board/cards/{id}/{authorize-stage,stage-complete}` · `POST /internal/{workflows/hitl,board}/wake` | `token:dagu-internal` / `token:desktop-bridge` | Proof-of-Dispatch callbacks & zero-polling Dagu wake signals |
| `POST /{v1,internal}/privileged/run` | Role Bearer / `token:dagu-internal` | Pre-declared capability profile (`src/mypai/privileged_profiles.py`) + TOCTOU digest + `HIGH-RISK` approval |
| `POST /v1/system/{restart,upgrade}` | **`token:admin`** | Isolated preflight + SHA-256 digest + `HIGH-RISK` `cc_both` approval (`202`) |

---

## 9. PostgreSQL Schema (`001`–`018`)

`GatewayDatabase` applies migrations `001`–`018` idempotently (`schema_migrations`):

- **`001`–`007`:** Core dedup, `principal_approvals`, `principal_chat_turns`, `principal_chat_summaries` (`vector(1024)` HNSW + `pgroonga`), `principal_gateway_events`, `principal_asks` (`ui_surface` JSONB), `session_id`/`session_title`, `principal_ui_sessions`.
- **`008`–`010`:** `principal_informs`, `principal_attachments`, `principal_message_refs`, `principal_gateway_state`, `principal_turn_telemetry` (`CL-` PK, `parent_call_id`), `board_cards`, `board_evidence_packs`, `board_events`.
- **`011`–`016`:** `urgency`, `privacy_scope`, `stage_routes` (`chk_private_local_only`), `validity_json`/`validity_calibration`, `workflow_failure_cooldowns`, `decision_audit`, telemetry `title`/`harness_call`/`session_size_bytes`/`cost_usd`/`resolved_model` (with retired `mood_reviews` cleanly dropped in `016`).
- **`017_phase21_m0.sql`:** Canonicalizes `principal_chat_turns.source_channel` to `('webui', 'gnome-webview', 'signal')`, adds `kind` + indexed `ref_entity_id`, adds `principal_role_tokens` (6 role-bound tokens with DB `CHECK` invariants), and adds `principal_weekly_telemetry_rollups` & `principal_weekly_activity_rollups` (104-week ISO-week retention).
- **`018_phase22_m0.sql`:** Adds `principal_turn_telemetry.root_session_class` + recursive Call-Tree indexes (`idx_turn_telemetry_parent_started`, `idx_turn_telemetry_roots`, `idx_turn_telemetry_root_class`), durable `principal_signal_ux_state` (`stepper | deny_note | edit_window | pending_notice`), `principal_message_refs` `'board_card'` target + created index, `board_cards.{applicability_json,applicability_checked_at,plan_base_commit_sha}` + `park_reason='obsolete'` + `resume_status='approved_to_ship'`, and TTL pruning indexes on `principal_inbound_dedup`, `principal_outbound_dedup`, and `principal_informs`.

---

## 10. Verified GNOME Shell 51 & Signal Formatting

- **GNOME Shell 51 (`format_for_desktop()`):** `MAX_TITLE_LENGTH = 150`, `MAX_BODY_LENGTH = 850`, `MAX_NOTIFICATION_BUTTONS = 3`. Line 1 carries a `<= 60`-char standalone punchline; details use `• ` bullets (`<= 360` chars, XML-escaped body). Strips Markdown, color-circle emojis, and `Inference: <model>` lines; maps symbolic Freedesktop icons (`dialog-error-symbolic`, `dialog-warning-symbolic`, `dialog-question-symbolic`, `mail-unread-symbolic`).
- **Signal (`signal-cli master` + `libsignal-client 0.109.2` JSON-RPC + SSE):** Executive summary above the ~`750–800`-char fold; `3,500`-char chunking; UTF-16 `textStyle` (`**bold**`, `*italic*`, `~strike~`, `` `mono` ``, `||spoiler||`); always use `http://127.0.0.1:<port>/...` (Signal Desktop skips `localhost` links); sanitizes leading `◆` → `💎`. Badges: `💎` LifeOS, `🏠` `omp`, `☁️` `agy`, `⚡` workflow; `🟡` normal, `🔴` high-risk, `🟢` approved, `⛔` denied, `⏱️` expired.
