# Principal Gateway Reference (`:22085`)

Pure reference tables and formatting contracts for `mypai-principal-gateway` (`127.0.0.1:22085`). For architecture, Track 2 routing, `NamedSessionManager`, Desktop Bridge, and Control Plane UI design, see [Principal Gateway](principal-gateway.md).

---

## 1. CLI Helpers (`bin/principal-*` & `bin/workflow-*`)

All gateway CLIs read `PRINCIPAL_GATEWAY_URL` (default `http://127.0.0.1:22085`) and `PRINCIPAL_GATEWAY_TOKEN` from the environment, default `--source` to `$MYPAI_CALLER_SOURCE`, and forward first-class session attribution (`--session-id` / `--session-title` / `--session-name` or `MYPAI_SESSION_ID` / `MYPAI_SESSION_TITLE`) via top-level JSON fields and headers:

| Binary | Role | Key Flags & Behavior |
| :--- | :--- | :--- |
| [`bin/principal-inform`](../bin/principal-inform) | Unified inform (`POST /v1/informs`) | Positional body / `--body` / `-f`/`--file` / stdin, `--title`, `--tier work_complete\|alert\|info`, `--field K=V`, `--target-channel auto\|messenger\|desktop`, `--ttl-seconds`/`--ttl`, `--on-timeout`, `--attachment`, `--voice-text` + `--voice`, `--session-id`/`--session-title`/`--session-name`, `-k`/`--idempotency-key` |
| [`bin/principal-approval`](../bin/principal-approval) | Approval request (`POST /v1/approvals`) | `--title` (required), `--summary` / `-f`/`--file`, `--risk normal\|high`, `--mode wait\|async`, `--target-channel`, `--ttl-seconds`/`--ttl`, `--on-timeout park\|expire`, `--max-parked-seconds`, `--callback-url`, `--session-id`/`--session-title`/`--session-name`, `-k`/`--idempotency-key`; exits `0` on `approved`, `3` on non-approved `wait` |
| [`bin/principal-ask`](../bin/principal-ask) | Structured or free-text ask (`POST /v1/asks`) | `-q`/`--question` / `-f`/`--file`, repeatable `-o`/`--option`, `--multi`, `--free-text`, `--default`, `--mode wait\|async`, `--target-channel`, `--ttl-seconds`/`--ttl`, `--on-timeout park\|expire`, `--max-parked-seconds`, `--session-id`/`--session-title`/`--session-name`, `-k`/`--idempotency-key` |
| [`bin/principal-chat`](../bin/principal-chat) | Multi-surface terminal `principal-chat` REPL (`GET/POST /v1/chat/turns`, `GET /v1/chat/stream`) | Interactive REPL or `--once "msg"`, `--inform-id`, `--attach`, `--mode prompt\|steer\|follow_up`, `--history N` |
| [`bin/workflow-inform`](../bin/workflow-inform) | Dagu wrapper over `principal-inform` | Sets `MYPAI_CALLER_TYPE=workflow`, `MYPAI_SESSION_ID=dagu:${DAG_NAME}:${DAG_RUN_ID}`, `MYPAI_SESSION_TITLE=${DAG_NAME} (${step})`, `--source dagu:${DAG_NAME}`, `--idempotency-key dagu:${DAG_NAME}:${DAG_RUN_ID}:${step}`, and `--field Run=${DAG_RUN_ID}` when `--title` is set (`--step`, `--dag`, `--run-id`) |
| [`bin/workflow-approval`](../bin/workflow-approval) | Dagu wrapper over `principal-approval` | Sets `MYPAI_CALLER_TYPE=workflow`, `MYPAI_SESSION_ID=dagu:${DAG_NAME}:${DAG_RUN_ID}`, `MYPAI_SESSION_TITLE=${DAG_NAME} (${step_name})`, `--mode async`, `--ttl 3600`, `--source dagu:${DAG_NAME}`, `--idempotency-key dagu:${DAG_NAME}:${DAG_RUN_ID}:${step}`, and `--callback-url dagu://${DAG_NAME}/${DAG_RUN_ID}/${step}` (`--step`, `--risk`, `--ttl`) |

```bash
# Unified informs (tiers, structured fields, attachments, TTS voice notes)
principal-inform "Index job finished cleanly."
principal-inform --title "Nightly Backup" --tier work_complete --body "Completed in 14s" \
  --field "Host=workstation" --field "Snapshot=2026-12-17"
principal-inform --voice-text "Build finished cleanly with all tests passing."
workflow-inform --step summary --voice-text "Nightly pipeline completed."

# Blocking or async principal approval
principal-approval --title "Deploy config" --summary "Apply updated nginx rules" --risk high --ttl-seconds 300
workflow-approval --step approve-impl --title "Implement plan" --summary "Review spec before cloud run"

# Structured choice or free-text question
principal-ask -q "Target branch?" -o "main" -o "staging" --default "staging" --ttl-seconds 180
principal-ask -q "Any rollout notes before tagging?" --free-text

# Terminal principal-chat REPL or single-turn query
principal-chat --once "Summarize unread informs from this morning"
```

---

## 2. `principal-mcp` (6 Stdio Tools)

[`bin/principal-mcp`](../bin/principal-mcp) (`src/mypai/mcp/principal.py`) exposes 6 tools to `omp` and `agy`, defaulting `source` to `MYPAI_CALLER_SOURCE`, resolving top-level `session_id` / `session_title` / `session_name`, and failing fast (`exit 1`) when `AGY_EPHEMERAL=1` to prevent recursion in ephemeral/workflow workers:

| Tool | Role | Key Parameters |
| :--- | :--- | :--- |
| `principal_inform` | Unified one-way or interactive inform (`POST /v1/informs`) | `body`, `title`, `fields`, `tier` (`work_complete\|alert\|info`), `interaction_mode` (`none\|confirm\|reactions`), `reaction_actions`, `follow_up`, `conversation_seed`, `attachments`, `ui_surface` (`a2ui/0.8`), `link_preview`, `render_preview_card`, `voice_note`, `view_once`, `no_urgent`, `voice_text`, `voice`, `target_channel` (`auto\|messenger\|desktop`), `unread_timeout_seconds`, `on_unread_timeout`, `unread_timeout_action`, `source`, `idempotency_key`, `session_id`, `session_title`, `session_name` |
| `principal_request_approval` | Blocking or async approval (`POST /v1/approvals`) | `title`, `summary`, `risk` (`normal\|high`), `mode` (`wait\|async`), `ttl_seconds` (`300`), `target_channel`, `on_timeout` (`park\|expire`), `max_parked_seconds`, `callback_url`, `ui_surface`, `idempotency_key`, `source`, `session_id`, `session_title`, `session_name` |
| `principal_list_approvals` | Query approval rows | `status` (`pending\|parked\|approved\|denied\|expired\|cancelled`, optional) |
| `principal_ask_question` | Structured or free-text question (`POST /v1/asks`) | `question`, `options`, `allow_multiple`, `free_text`, `default_option`, `mode` (`wait\|async`), `ttl_seconds` (`300`), `target_channel`, `on_timeout` (`park\|expire`), `max_parked_seconds`, `ui_surface`, `idempotency_key`, `source`, `session_id`, `session_title`, `session_name` |
| `principal_react` | Add or silently remove emoji reaction on principal message | `emoji`, `target_ts` (defaults to latest inbound timestamp), `remove` (`false` adds, `true` silently removes) |
| `principal_gateway_health` | Check gateway, Postgres, SSE, and chat state | *(none)* |

---

## 3. HTTP API (`http://127.0.0.1:22085`)

### Auth Tiers & Input Hardening

`BearerAuthMiddleware` (`src/mypai/gateway/api.py`) and `UiAuthManager` (`src/mypai/gateway/ui_auth.py`) enforce four distinct access boundaries (all failing closed with `503` when the required server-side token/password is unconfigured, `401` on missing credentials, and `403` on token/CSRF/Origin mismatch):

- **Public health probe:** `GET /health` is unauthenticated.
- **Gateway-only UI sessions (`/ui*` and `/dagu*`):** Authenticate the human principal via `PRINCIPAL_GATEWAY_UI_PASSWORD` (`kpxc://mypai/mypai@gateway-ui.localhost`, injected strictly into `services.mypai-gateway.secrets` in `mypai.yml`, never into agent sandboxes). Sessions persist in PostgreSQL (`principal_ui_sessions`) behind the `mypai_ui_session` cookie (`HttpOnly; SameSite=Strict; Path=/`) and per-session `csrf_token`. Mutating UI routes (`/ui/actions`, `/ui/presence`, `/ui/digest/deliver`, `/ui/digest/mark-read`, `/ui/logout`) require valid session cookie + constant-time `X-UI-CSRF` + strict `Origin` / `Sec-Fetch-Site: same-origin` checks (`403` on failure) and log every mutation to `principal_gateway_events` (`event_kind="ui_action"`, `source="ui"`, `channel="ui"`). Sandboxed agents carrying `PRINCIPAL_GATEWAY_TOKEN` receive `401` on `/ui*` and `/dagu*`.
- **Gateway Bearer token (`PRINCIPAL_GATEWAY_TOKEN`):** Standard `/v1/*` routes used by agents, CLIs, Dagu, and `peers-mcp`.
- **Desktop-bridge `callback.token` ONLY (5 routes):** `mypai-desktop-bridge` generates an atomic `0600` `callback.token` next to `desktop-bridge.sock`. The 5 callback routes marked **`Bridge callback.token`** below (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/desktop`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) reject `PRINCIPAL_GATEWAY_TOKEN` callers with HTTP `403` so agents cannot forge desktop presence, resolve their own approvals/asks, or mint UI launch tickets. (`POST /v1/park` accepts either `PRINCIPAL_GATEWAY_TOKEN` or `callback.token` so the GTK4 `Later` button can park a single request.)
- **Input hardening (`src/mypai/gateway/schemas.py` & `routes/`):**

  - **Reserved metadata stripping (`strip_reserved_metadata`):** Strips `system_op`, `delegation_verdict`, `was_parked`, `desktop_answers`, and `approver` from inbound `metadata` on `POST /v1/approvals` and `POST /v1/asks` so callers cannot bypass policy or inject privileged routing state.
  - **`callback_url` allowlist (`validate_callback_url`):** Accepts only `dagu://<dag>/<run>/<step>` (≥3 segments, no `.`/`..`) or loopback `http://` (`127.0.0.1`, `localhost`, `::1`).
  - **`attachments[]` root allowlist (`validate_local_attachment_path` in `attachments.py`):** Resolves symlinks strictly and requires every local path in `POST /v1/informs` to be a regular file `<= max_attachment_bytes` inside `~/agent-shared`, gateway `inbox_dir`, `syncthing.inbox_dir`, or `attachments_dir`, ingesting it into `AttachmentStore` (`AT-<uuidv7>`).
  - **First-class session attribution (`resolve_session_meta`):** `POST /v1/{informs,approvals,asks,system/restart,system/upgrade}` accept top-level `session_id`, `session_title`, and `session_name` (headers `X-MyPAI-Session-{Id,Title,Name}` as fallback only).
  - **Overview enrichment (`build_overview()` in `src/mypai/gateway/overview.py`):** Populates `session_id` and `session_title` across `agents[]` and `open_requests[]` using `PI_RPC_EMIT_TITLE=1` `setTitle` frames for active managed sessions, read-only `history.db` `session_titles` lookups (`read_omp_session_titles()`) for active sessions and `daemon.sock` mesh peers, and Dagu run metadata (`dagu:<name>:<dagRunId>` / workflow name).

### Route Reference

| Method & Path | Auth | Behavior / Status Codes |
| :--- | :---: | :--- |
| `GET /health` | None | Minimal probe returning `{ok, db, channel, sse_connected, chat_state}` (`200` if DB reachable, else `503`) |
| `GET /ui` | UI Cookie | Serves 5-tab interactive Control Plane HTML with embedded per-session `csrf_token` (`303` → `/ui/login` for browser HTML, `401` API, `404` disabled, `503` unset) |
| `GET /ui/login` | None | Serves KeePassXC-autofill login form for `mypai@gateway-ui.localhost` (`303` if already signed in, `404` / `503`) |
| `POST /ui/login` | UI Password | Verifies username/password, inserts `principal_ui_sessions` row (`auth_method="password"`), sets `mypai_ui_session` cookie, logs `ui_action` (`200` JSON / `303` HTML, `401` invalid) |
| `GET /ui/auth` | Launch Ticket | Consumes 30 s single-use `?ticket=...`, inserts `principal_ui_sessions` row (`auth_method="ticket"`), sets `mypai_ui_session` cookie, `303` redirect to `next` (`401` / `303` `?error=ticket_expired`) |
| `POST /ui/logout` | UI Cookie + CSRF + Origin | Permanently deletes session row in PostgreSQL, clears `mypai_ui_session` cookie, logs `ui_action` (`200` / `401` / `403`) |
| `GET /ui/overview` | UI Cookie | Authenticated overview JSON for `/ui` (`?include_host=0` skips heavy host probes; `200` / `401` / `404` / `503`) |
| `GET /ui/events` | UI Cookie | Zero-polling SSE stream (`UiEventBus`: `approvals`, `asks`, `informs`, `chat`, `presence`, `events`; `25 s` keepalives; `200` / `401`) |
| `GET /ui/attachments/{id}` | UI Cookie | Serves cross-sandbox attachments with `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`, inline allowlist for raster images/audio/video, `attachment` otherwise (`200` / `401` / `404`) |
| `GET/POST /ui/chat/turns` | UI Cookie (+ CSRF/Origin on POST) | Interleaved `principal-chat` history (`?limit=50&before_id=...&session_id=...&q=...`) and UI turn submission (`source_channel="ui"`; `200` / `401` / `403` / `422`) |
| `POST /ui/chat/attachments` | UI Cookie + CSRF + Origin | Multipart attachment upload stored in `AttachmentStore` (`owner_kind="upload"`; `201` / `401` / `403` / `422`) |
| `POST /ui/actions` | UI Cookie + CSRF + Origin | Executes UI actions (`approve`, `deny`, `cancel_approval`, `answer_ask`, `cancel_ask`, `submit_surface`, `mark_inform_read`, `react_inform`, `toggle_work_complete`, `toggle_status_pad`, `park`, `unpark`, `set_dnd`) and logs `ui_action` (`200` / `400` / `401` / `403` / `409` / `422`) |
| `POST /ui/presence` | UI Cookie + CSRF + Origin | Toggles manual DND from UI header and logs `ui_action` (`200` / `400` / `401` / `403` / `422`) |
| `GET /dagu` | UI Cookie | `307` redirect to `/dagu/` (`303` → `/ui/login?next=/dagu/` for browser HTML, `401` otherwise) |
| `ANY /dagu/{path:path}` | UI Cookie (+ Origin on writes) | Authenticated pass-through reverse proxy to `127.0.0.1:22080/dagu/*` injecting `Authorization: Basic` server-side, stripping gateway `Cookie` and upstream `WWW-Authenticate`, and streaming SSE cleanly |
| `POST /v1/ui/tickets` | **Bridge `callback.token`** | Mints 30 s single-use launch URL (`http://127.0.0.1:22085/ui/auth?ticket=...`); rejects `PRINCIPAL_GATEWAY_TOKEN` with `403` (`200` / `400` / `403` / `404` / `503`) |
| `GET /v1/overview` | Bearer | Authenticated control-plane snapshot (daemons, presence, agents/sessions, approvals/asks, `mypai_units`, `mypai_procs`, deferred digest, events, RPC telemetry; `200`) |
| `GET /v1/mypai` | Bearer | Proxies `mypai-desktop-bridge` `GET /v1/mypai` (`mypai.target` slices, targets, timers, services; `200` / `503`) |
| `GET /v1/proc` | Bearer | Proxies `mypai-desktop-bridge` `GET /v1/proc` (`mypai.slice` cgroup process tree; `200` / `503`) |
| `POST /v1/system/restart` | Bearer + `admin` | Opt-in (`system_ops.allow_agent_requests: true` + `X-MyPAI-Peers-Role: admin`) host preflight + `HIGH-RISK` approval (`202` / `403` / `422` / `503`) |
| `POST /v1/system/upgrade` | Bearer + `admin` | Opt-in (`system_ops.allow_agent_requests: true` + `X-MyPAI-Peers-Role: admin`) host preflight + `preflight_digest` + `HIGH-RISK` approval (`202` / `403` / `422` / `503`) |
| `POST /v1/informs` | Bearer | Creates unified `IN-<uuidv7>` inform (tiers, `confirm`/`reactions`, `follow_up`, `conversation_seed`, attachments, `ui_surface`, `link_preview`, `render_preview_card`, TTS `voice_text`, `target_channel`, `unread_timeout_seconds`; `200` / `422` / `502` / `503`) |
| `GET /v1/informs` | Bearer | Lists `principal_informs` (`?unread_only=true`, `?tier=...`, limit 50; `200`) |
| `GET /v1/informs/{id}` | Bearer | Fetches a single inform (`200` / `404`) |
| `POST /v1/informs/{id}/read` | Bearer or `callback.token` | Marks inform read, closes GNOME notification, and applies Signal read sync (`edit\|react\|none`; `200` / `404`) |
| `POST /v1/informs/{id}/react` | Bearer or `callback.token` | Dispatches matched `InformAction` (`ack\|session\|workflow\|callback`) and marks inform read (`200` / `404` / `422`) |
| `DELETE /v1/informs/{id}` | Bearer | Deletes inform, cleans up owned attachments, and closes GNOME notification (`200` / `404`) |
| `GET /v1/attachments/{id}` | Bearer or `callback.token` | Streams gateway-owned attachment bytes (`AT-<uuidv7>`) for host bridge and authorized callers (`200` / `404`) |
| `GET/POST /v1/chat/turns` | Bearer | Cursor-paginated multi-surface chat timeline (`?limit=50&before_id=...&session_id=...&q=...`) and turn submission (`source_channel`, `inform_id`, `attachment_ids`, `mode`; `200` / `422`) |
| `GET /v1/chat/stream` | Bearer | SSE stream of `UiEventBus` `"chat"` events (`chat_turn_start`, `chat_delta`, `chat_tool_status`, `chat_turn_done`, `chat_error`) for `bin/principal-chat` |
| `POST /v1/reactions` | Bearer | Adds (`remove=false`) or silently removes (`remove=true`) a Signal reaction (`200` / `400` / `422`) |
| `POST /v1/approvals` | Bearer | Creates approval via Track 2 routing (`HIGH-RISK` CC, server-side `approver:`, `PARKED`); `mode="wait"` blocks on Postgres `LISTEN` (`200` / `202` / `422`) |
| `GET /v1/approvals` | Bearer | Lists approvals (optional `?status=...`, limit 50; `200`) |
| `GET /v1/approvals/{approval_id}` | Bearer | Fetches single approval (`200` / `404`) |
| `POST /v1/approvals/{approval_id}/resolve` | **Bridge `callback.token`** | Atomically resolves pending approval (`approved\|denied\|cancelled`; `200` / `403` / `404` / `409` / `422`) |
| `DELETE /v1/approvals/{approval_id}` | Bearer | Cancels pending approval (`resolved_by="api:cancel"`; `200` / `404` / `409`) |
| `POST /v1/asks` | Bearer | Routes structured or free-text ask (`AK-<8 hex>`) via controller, `PARKED` (`202` + `async_follow_up`), GNOME Desktop, or Signal poll (`200` / `202` / `422` / `503`) |
| `GET /v1/asks` | Bearer | Lists asks (optional `?status=...`, limit 50; `200`) |
| `GET /v1/asks/{ask_id}` | Bearer | Fetches single ask (`200` / `404`) |
| `POST /v1/asks/{ask_id}/answer` | **Bridge `callback.token`** | Records desktop quick-pick or GTK4 dialog answer and wakes waiters (`200` / `403` / `409` / `422` / `503`) |
| `DELETE /v1/asks/{ask_id}` | Bearer | Cancels pending ask and terminates active Signal poll (`200` / `404` / `409`) |
| `GET /v1/presence` | Bearer or `callback.token` | Returns `PrincipalPresenceState.snapshot()` (`200` / `503`) |
| `POST /v1/presence/desktop` | **Bridge `callback.token`** | Updates event-driven GNOME desktop state (`active`, `idle_ms`, `locked`, `dnd`, `connected`) and triggers AFK-return/DND auto-flush (`200` / `403` / `422` / `503`) |
| `POST /v1/desktop/dismissed` | **Bridge `callback.token`** | Handles GNOME banner dismissal (`reason == 2`: Signal fallback for approvals/asks, dismissal memory for `status_pad`; `200` / `403` / `422` / `503`) |
| `POST /v1/presence/dnd` | Bearer or `callback.token` | Toggles manual DND (`enabled`, optional `duration_seconds`; `200` / `422` / `503`) |
| `POST /v1/park` | Bearer or `callback.token` | Parks all open approvals/asks — or a single `{"request_id", "reason", "note"}` — with paused TTL (`200` / `422` / `503`) |
| `POST /v1/unpark` | Bearer or `callback.token` | Resumes all `PARKED` approvals/asks (`200` / `503`) |
| `GET /v1/sessions` | Bearer | Lists status snapshots for `config/gateway.yml` `sessions[]` (`200`) |
| `GET /v1/sessions/{name}` | Bearer | Fetches single named session status (`200` / `404`) |
| `POST /v1/sessions/{name}/start` | Bearer | Clears manual-stop/backoff and starts named session (`200` / `404` / `409` / `502` / `503`) |
| `POST /v1/sessions/{name}/stop` | Bearer | Gracefully closes named session and pauses `start: always` auto-restart (`200` / `404` / `503`) |
| `POST /v1/sessions/{name}/send` | Bearer | Dispatches `message` (`prompt\|steer\|follow_up`, `wait_reply`, `timeout_seconds`) to named session (`200` / `404` / `409` / `422` / `502` / `503`) |
| `POST /v1/sessions/{name}/abort` | Bearer | Aborts an in-flight generation turn on named session (`200` / `404` / `503`) |

---

## 4. Signal Slash Commands & Semantic Badges

### Slash Commands (Zero-LLM Fast Paths)

| Command | Behavior |
| :--- | :--- |
| `/approve <number\|AP-ID> [note]` | Resolves pending approval (shorthand `/approve 75` or `/approve AP-75`) with optional trailing `note`; prints status + Dagu URL if already finalized |
| `/deny <number\|AP-ID> [note]` | Denies pending approval with optional trailing `note` |
| `/status` | Deterministic status report headed by the 4-bucket ribbon (`🤖 running(workflows)/idle \| 🔔 notifications · 🟡 approvals · ❓ asks · 💬 conversations`), chat state, open approvals/asks, active Dagu runs, `daemon.sock` peers, and `http://127.0.0.1:22080/dagu/` |
| `/dnd [on\|off\|30m\|2h\|status]` | Inspects or toggles manual DND (`PrincipalPresenceState`); turning DND off unparks waiting requests |
| `/park` | Manually parks active pending approvals/asks with paused TTLs |
| `/unpark` | Resumes `PARKED` approvals/asks with a consolidated return banner |
| `/approvals` | Lists open pending and parked approvals |
| `/workflow [list\|<name> [params]]` | Alias `/run`. Lists Dagu DAGs grouped by queue or enqueues `<name>` (passing accompanying/grace-absorbed attachments as `INPUT_FILE=` and `INPUT_FILES=`) |
| `/system restart <unit>` \| `/system upgrade [target]` | Runs host preflight on `mypai-desktop-bridge` and opens mandatory `HIGH-RISK` (`cc_both`) approval before detached execution |
| `/new` | Closes and resets the active `principal-chat` session for a fresh start |
| `/stop` | Alias for `/abort` — immediately cancels an in-flight `principal-chat` RPC turn |
| `/close` | Summarizes and closes the active `principal-chat` session back to `idle` (`0 MiB`) |
| `/queue <message>` | Sends `follow_up` when chat is busy (instead of default in-flight `steer`), or routes normally when idle |

### Semantic Badge & Status-Dot Palette

| Token | Meaning | Source / Condition |
| :---: | :--- | :--- |
| `💎` | LifeOS | `source` starts with `lifeos` (and auto-sanitized leading `◆`) |
| `🏠` | Local `omp` | `source` starts with `omp`, `claude-shim`, or `pulse` |
| `☁️` | Cloud `agy` | `source` starts with `agy` or `antigravity` |
| `⚡` | Workflow (`Dagu`) | `source` starts with `dagu` or `workflow` |
| `🟡` | Normal pending approval | `risk == "normal"` |
| `🔴` | High-risk pending approval | `risk == "high"` (prefixed with `High risk:`) |
| `🟢` | Approved / answered outcome | `decision == "approved"` or poll answered |
| `⛔` | Denied / cancelled / not found | `denied`, `cancelled`, or unknown `/workflow` |
| `⏱️` | Expired outcome | Approval TTL reaped (`status == "expired"`) |
| `⚠️` | Warning / error | Usage hint, Dagu unreachable, or attachment/STT failure |

---

## 5. PostgreSQL Schema (`:5432`, `mypai_gateway`)

`GatewayDatabase` (`src/mypai/gateway/db.py`) manages an `asyncpg` pool (`min_size=2`, `max_size=10`), applies migrations `001`–`007` idempotently (`schema_migrations`), and listens on `LISTEN principal_approval_resolved`:

| Migration / Table | Role & Key Columns |
| :--- | :--- |
| [`001_initial.sql`](../src/mypai/gateway/migrations/001_initial.sql) → `principal_approval_seq` | Sequence generating `AP-01`, `AP-02`, ... |
| `principal_inbound_dedup` | PK `(channel, sender_id, envelope_ts, event_kind)` deduplicates SSE reconnects & Syncthing drops |
| `principal_outbound_dedup` | Caches `idempotency_key` for `10m` (`600 s`) to suppress duplicate outbound sends |
| `principal_approvals` | Approval state machine (`id`, `source`, `risk`, `title`, `summary`, `sent_ts`, `mode`, `callback_url`, `status`, `note`, `resolved_by`, `metadata`, `expires_at`, `resolved_at`) |
| `principal_conversation_seeds` | Proactive openers (`sent_ts`, `source`, `topic`, `message`, `context_ref` JSONB, `24h` TTL, `consumed_at`) |
| `principal_pending_attachments` | Staged attachments (`file_path`, `mime_type`, `size_bytes`, `15m` TTL, `consumed_at`) |
| `principal_chat_turns` | Chat turn ledger with `vector(1024)` HNSW cosine index + conditional `pgroonga` index |
| `principal_chat_summaries` | Session summaries with `vector(1024)` HNSW cosine index + conditional `pgroonga` index |
| [`002_polls.sql`](../src/mypai/gateway/migrations/002_polls.sql) → `principal_polls` | Initial poll table (renamed to `principal_asks` in `005`) |
| [`003_gateway_events.sql`](../src/mypai/gateway/migrations/003_gateway_events.sql) → `principal_gateway_events` | Operational event ledger (`event_kind`, `source`, `channel`, `summary`, `payload` JSONB, `created_at`, `expires_at` with `14 d` default TTL) |
| [`004_routing_parked_deferred.sql`](../src/mypai/gateway/migrations/004_routing_parked_deferred.sql) | Adds `parked` state + nullable `expires_at`, `ttl_remaining_seconds`, `parked_at`, `delegated_to`, `delegation_verdict` JSONB, `desktop_notification_id`, `routing_target`, `kind`, `answer`; creates `principal_deferred_notifications` (`source`, `title`, `body`, `priority`, `payload`, `created_at`, `delivered_at`) |
| [`005_neutral_asks.sql`](../src/mypai/gateway/migrations/005_neutral_asks.sql) → `principal_asks` | Renames `principal_polls` → `principal_asks` (`idx_principal_asks_{status_expires,sent_ts,parked}`), defaults `kind` to `'ask'`, reserves `ui_surface JSONB` for Phase 7 A2UI, and adds `caller_type` & `llm` (`cloud\|local`) to `principal_gateway_events` |
| [`006_session_attribution.sql`](../src/mypai/gateway/migrations/006_session_attribution.sql) | Adds `session_id TEXT` and `session_title TEXT` columns across `principal_approvals`, `principal_asks`, `principal_gateway_events`, and `principal_deferred_notifications`, plus partial `WHERE session_id IS NOT NULL` indexes on approvals, asks, and events |
| [`007_ui_sessions.sql`](../src/mypai/gateway/migrations/007_ui_sessions.sql) → `principal_ui_sessions` | Persistent `:22085/ui` sessions (`session_hash` PK, `csrf_token`, `pw_fingerprint` for automatic password-rotation invalidation, `auth_method` `password\|ticket`, `created_at`, `last_seen_at`, `expires_at` with `24h` default TTL and `idx_principal_ui_sessions_expires`) |

### Database Reset & Embedding Re-init

```bash
# Quick wipe: keep schema & extensions, clear test rows, reset AP-1 sequence
systemctl --user stop mypai-gateway.service
psql -h 127.0.0.1 -p 5432 -U postgres -d mypai_gateway -c \
  "TRUNCATE principal_approvals, principal_asks, principal_chat_turns, principal_chat_summaries, principal_conversation_seeds, principal_deferred_notifications, principal_gateway_events, principal_inbound_dedup, principal_outbound_dedup, principal_pending_attachments, principal_ui_sessions RESTART IDENTITY; ALTER SEQUENCE principal_approval_seq RESTART WITH 1;"
systemctl --user start mypai-gateway.service

# Full drop & recreate (required when changing vector(1024) dimension in 001_initial.sql)
systemctl --user stop mypai-gateway.service
psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "DROP DATABASE IF EXISTS mypai_gateway;"
psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "CREATE DATABASE mypai_gateway;"
psql -h 127.0.0.1 -p 5432 -U postgres -d mypai_gateway -c "CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pgroonga;"
systemctl --user start mypai-gateway.service   # auto-applies 001..007 migrations
```

---

## 6. Verified GNOME Shell 51.1 & Signal Formatting Limits

### GNOME Shell 51.1 (`org.freedesktop.Notifications`) & `format_for_gnome()`

Verified against GNOME Shell 51.1 (`messageList.js`, `notificationDaemon.js`, `util.js`):

| Constraint / Rule | Upstream / `format_for_gnome()` Behavior |
| :--- | :--- |
| **Hard grapheme & button caps** | `MAX_TITLE_LENGTH = 150` graphemes, `MAX_BODY_LENGTH = 850` graphemes, `MAX_NOTIFICATION_BUTTONS = 3` action buttons |
| **Banner width & expansion** | `.notification-banner { width: 34em; }` (`Pango.WrapMode.WORD_CHAR`, ~55–60 chars/line); collapsed shows **1 line** (`...`), expanded reveals up to `DEFAULT_EXPAND_LINES = 6` (~330–360 chars) |
| **Newline flattening** | `Message.set title` and `Message.set body` replace every `\n` with `' '` |
| **Markup asymmetry (`Util.fixMarkup`)** | `title` uses `fixMarkup(text, false)` (plain text only — never XML-escape `&`); `body` uses `fixMarkup(text, true)` (allows `<b>`, `<i>`, `<u>`, XML entities, and `URLHighlighter`) |
| **Title & emoji safety** | `format_for_gnome()` (`src/mypai/gateway/formatting.py`) strips Markdown and leading color emojis from the `<= 40`-char unescaped title (`Noto Color Emoji` scales to ~96px in `.message-title`), mapping icons via `resolve_gnome_icon()` to native Adwaita `app_icon` names (`emblem-ok-symbolic`, `dialog-warning`, `dialog-error`, `dialog-question`, `mail-unread`, `dialog-information`) |
| **Two-state body layout** | Line 1 holds a `<= 60`-char standalone punchline for the 1-line collapsed banner; lines 2+ use `• ` items so details stay delimited after `\n` → `' '` flattening; capped at `GNOME_BODY_MAX_CHARS = 360` and XML-escaped via `html.escape(..., quote=False)` |

### Signal (`signal-cli-rest-api` v0.102)

| Constraint / Feature | Gateway & Client Contract |
| :--- | :--- |
| **Fold & chunking** | Signal Desktop/Mobile fold messages behind "Weiterlesen" past ~`750–800` chars (~18 lines); gateway chunks outbound payloads at `3,500` chars on paragraph/newline/space boundaries (reopening ```` ``` ```` fences with `[i/n]`) |
| **Styled text (`text_mode: "styled"`)** | UTF-16 parser (`textstyleparser.go`) supports `**bold**`, `*italic*`, `~strikethrough~`, `` `monospace` ``, and `||spoiler||`; `format_markdown_for_signal()` maps `#` headings → `**bold**`, lists → `•`, rules → `───`, `[label](url)` → `label (url)`, and `<details>` → `**Title**\n||Body||` (escaping embedded `||` as `¦¦`) |
| **URL linkification** | Signal Desktop linkifies `https://...`, bare domains, and `http://127.0.0.1:<port>/...` **but skips `http://localhost:<port>/...`** (Signal Mobile linkifies all) |
| **Character sanitization** | `sanitize_signal_text()` replaces leading LifeOS Black Diamond `◆` (`U+25C6`) with `💎` |
| **Polls, reactions & media** | JSON-RPC `sendPollCreate`/`sendPollTerminate` + `DELETE /v1/remote-delete/{account}`; `POST`/`DELETE /v1/reactions/{account}`; `PUT`/`DELETE /v1/typing-indicator/{account}`; `POST /v1/receipts/{account}`; `base64_attachments` (`data:<MIME>;filename=<NAME>;base64,<DATA>`); `mp3` (`audio/mpeg`) for universal TTS playback |
