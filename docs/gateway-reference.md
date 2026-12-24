# Principal Gateway Reference (`:22085`)

Pure reference tables and formatting contracts for `mypai-gateway` (`127.0.0.1:22085`, `bin/mypai-gateway` — replaces retired `bin/mypai-principal-gateway`). For architecture, `DecisionEngine`, `HitlBridge`, `NamedSessionManager`, Turn Telemetry, Work Board orchestration, Desktop Bridge, and Control Plane UI design, see [Principal Gateway](principal-gateway.md) and [Naming & Contracts SSOT](naming-and-contracts.md).

---

## 1. CLI Helpers (`bin/principal-*`, `bin/local-pim`, `bin/board-stage`, `bin/lifeos-signal-harvest`)

All gateway CLIs read `PRINCIPAL_GATEWAY_URL` (default `http://127.0.0.1:22085`) and `PRINCIPAL_GATEWAY_TOKEN` from the environment, default `--source` to `$MYPAI_CALLER_SOURCE`, and forward first-class session attribution (`--session-id` / `--session-title` / `--session-name` or `MYPAI_SESSION_ID` / `MYPAI_SESSION_TITLE`) via top-level JSON fields and headers. *(Retired & deleted in Phase 17: `bin/workflow-inform`, `bin/workflow-approval`, `bin/llm-judge`.)*

| Binary | Role | Key Flags & Behavior |
| :--- | :--- | :--- |
| `bin/principal-inform` | Unified inform (`POST /v1/informs`) | Positional body / `--body` / `-f`/`--file` / stdin, `--title`, `--tier work_complete/alert/info`, `--urgency low/normal/urgent`, `--field K=V`, `--target-channel auto/messenger/desktop`, `--unread-timeout-seconds`, `--attachment`, `--voice-text` + `--voice`, `--from-dagu --step NAME [--dag DAG] [--run-id ID]`, `--session-id`/`--session-title`/`--session-name`, `-k`/`--idempotency-key` |
| `bin/principal-approval` | Approval request (`POST /v1/approvals`) | `--title` (required), `--summary` / `-f`/`--file`, `--risk normal/high`, `--urgency low/normal/urgent`, `--mode wait/async` (defaults to `async` with `--from-dagu`), `--target-channel`, `--ttl-seconds`/`--ttl`, `--callback-url`, `--from-dagu --step NAME [--dag DAG] [--run-id ID]`, `--tool-call-id`, `--parent-tool-call-id`, `--plan-file-path`, `--session-id`/`--session-title`/`--session-name`, `-k`/`--idempotency-key`; exits `0` on `approved`, `3` on non-approved `wait` |
| `bin/principal-ask` | Structured or free-text ask (`POST /v1/asks`) | `-q`/`--question` / `-f`/`--file`, repeatable `-o`/`--option`, `--multi`, `--free-text`, `--default`, `--urgency low/normal/urgent`, `--mode wait/async`, `--target-channel`, `--ttl-seconds`/`--ttl`, `--from-dagu --step NAME [--dag DAG] [--run-id ID]`, `--session-id`/`--session-title`/`--session-name`, `-k`/`--idempotency-key` |
| `bin/principal-chat` | Multi-surface terminal `principal-chat` REPL (`GET/POST /v1/chat/turns`, `GET /v1/chat/stream`) | Interactive REPL or `--once "msg"`, `--inform-id`, `--attach`, `--mode prompt/steer/follow_up`, `--history N` |
| `bin/principal-mood` | Zero-LLM Mood Review trigger (`POST /v1/mood/reviews/trigger`) | `trigger` subcommand used by `morning-review.yaml` and `evening-review.yaml` (reads optional recap markdown from stdin) |
| `bin/local-pim` | Strictly read-only local PIM CLI | `status`, `snapshot`, `cal`, `mail`, `contacts`, `sync`, and `recap --style compact\|detailed --mail-limit N` (0 LLM) |
| `bin/board-stage` | Typed CLI for Work Board root & stage DAGs + `daily-digest` | Subcommands: `authorize`, `complete` (`--error-class`, `--error-file`), `stage-hitl`, `intake`, `plan`, `build`, `verify-deterministic`, `verify-audit`, `ship`, `list-ideas` |
| `bin/render-diff-html` | Offline `Diff2HtmlUI` renderer (`tools/diff-renderer/`) | Renders unified `changes.patch` into self-contained `diff.html` (`--title`, `--output`) |
| `bin/lifeos-signal-harvest` | Nightly Gateway signal harvester | Queries bounded 24h non-ephemeral events/done cards, writes `$LIFEOS_CWD/MEMORY/HARVEST/YYYY-MM-DD.md`, proposes `<= 3` `LOCAL` `Ideas` cards (`--dry-run` supported) |

```bash
# Unified informs (tiers, structured fields, attachments, TTS voice notes, Dagu provenance)
principal-inform "Index job finished cleanly."
principal-inform --title "Nightly Backup" --tier work_complete --body "Completed in 14s" \
  --field "Host=workstation" --field "Snapshot=2026-12-17"
principal-inform --from-dagu --step summary --voice-text "Nightly pipeline completed."

# Blocking or async principal approval
principal-approval --title "Deploy config" --summary "Apply updated nginx rules" --risk high --ttl-seconds 300
principal-approval --from-dagu --step approve-impl --title "Implement plan" --summary "Review spec before cloud run"

# Structured choice or free-text question
principal-ask -q "Target branch?" -o "main" -o "staging" --default "staging" --ttl-seconds 180
principal-ask -q "Any rollout notes before tagging?" --free-text

# Terminal principal-chat REPL or single-turn query
principal-chat --once "Summarize unread informs from this morning"
```

---

## 2. `principal-mcp` (15 Stdio Tools)

`bin/principal-mcp` (`src/mypai/mcp/principal.py`) exposes 15 tools to `omp` and `agy` (6 Human I/O + 7 Work Board + 2 `admin`-only System Ops), defaulting `source` to `MYPAI_CALLER_SOURCE`, resolving top-level `session_id` / `session_title` / `session_name`, and failing fast (`exit 1`) when `AGY_EPHEMERAL=1`. See [MCP Servers](mcp-servers.md#principal-principal-mcp-15-tools) for the complete Work Board & System Ops tool table.

| Tool | Role | Key Parameters |
| :--- | :--- | :--- |
| `principal_inform` | Unified one-way or interactive inform (`POST /v1/informs`) | `body`, `title`, `fields`, `tier` (`work_complete/alert/info`), `urgency` (`low/normal/urgent`), `interaction_mode` (`none/confirm/reactions`), `reaction_actions`, `follow_up`, `conversation_seed`, `attachments`, `ui_surface` (`a2ui/0.8`), `link_preview`, `render_preview_card`, `voice_note`, `view_once`, `no_urgent`, `voice_text`, `voice`, `target_channel` (`auto/messenger/desktop`), `unread_timeout_seconds`, `on_unread_timeout`, `unread_timeout_action`, `source`, `idempotency_key`, `session_id`, `session_title`, `session_name` |
| `principal_request_approval` | Blocking or async approval (`POST /v1/approvals`) | `title`, `summary`, `risk` (`normal/high`), `urgency` (`low/normal/urgent`), `mode` (`wait/async`), `ttl_seconds` (`300`), `target_channel`, `callback_url`, `tool_call_id`, `parent_tool_call_id`, `plan_file_path`, `ui_surface`, `idempotency_key`, `source`, `session_id`, `session_title`, `session_name` |
| `principal_list_approvals` | Query approval rows | `status` (`pending/approved/denied/expired/cancelled`, optional) |
| `principal_ask_question` | Structured or free-text question (`POST /v1/asks`) | `question`, `options`, `allow_multiple`, `free_text`, `default_option`, `urgency` (`low/normal/urgent`), `mode` (`wait/async`), `ttl_seconds` (`300`), `target_channel`, `ui_surface`, `idempotency_key`, `source`, `session_id`, `session_title`, `session_name` |
| `principal_react` | Add or silently remove emoji reaction on principal message | `emoji`, `target_ts` (defaults to latest inbound timestamp), `remove` (`false` adds, `true` silently removes) |
| `principal_gateway_health` | Check gateway, Postgres, SSE, and chat state | *(none)* |

---

## 3. HTTP API (`http://127.0.0.1:22085`)

### Auth Tiers & Input Hardening

`BearerAuthMiddleware` (`src/mypai/gateway/api.py`) and `UiAuthManager` (`src/mypai/gateway/ui_auth.py`) enforce four distinct access boundaries (all failing closed with `503` when the required server-side token/password is unconfigured, `401` on missing credentials, and `403` on token/CSRF/Origin mismatch):

- **Public health probe:** `GET /health` is unauthenticated.
- **Gateway-only UI sessions (`/ui*` and `/dagu*`):** Authenticate the human principal via `PRINCIPAL_GATEWAY_UI_PASSWORD` (`kpxc://mypai/mypai@gateway-ui.localhost`, injected strictly into `services.mypai-gateway.secrets` in `mypai.yml`, never into agent sandboxes). Sessions persist in PostgreSQL (`principal_ui_sessions`) behind the `mypai_ui_session` cookie (`HttpOnly; SameSite=Strict; Path=/`) and per-session `csrf_token` fetched via authenticated `GET /ui/session`. Mutating UI routes (`/ui/actions`, `/ui/presence`, `/ui/capture`, `/ui/devices/*/action`, `/ui/board/*`, `/ui/chat/*`, `/ui/mood/*`, `/ui/logout`) require valid session cookie + constant-time `X-CSRF-Token` + strict `Origin` / `Sec-Fetch-Site: same-origin` checks (`403` on failure) and log every mutation to `principal_gateway_events` (`event_kind="ui_action"`, `source="ui"`, `channel="ui"`). Sandboxed agents carrying `PRINCIPAL_GATEWAY_TOKEN` receive `401` on `/ui*` and `/dagu*`.
- **Gateway Bearer token (`PRINCIPAL_GATEWAY_TOKEN`):** Standard `/v1/*` and `/internal/board/*` routes used by agents, CLIs, Dagu, and `peers-mcp`. Internal board routes (`/internal/board/cards/{id}/authorize-stage`, `/internal/board/cards/{id}/stage-complete`) additionally enforce transactional Postgres Proof-of-Dispatch checks (`stage_routes[stage].lane == lane`, `active_dagu_run_id == dagu_run_id`, stage status, and stage token). `POST /v1/mood/reviews/trigger` accepts dual-token auth (`PRINCIPAL_GATEWAY_TOKEN` or `callback.token`) and returns a strictly non-PII `MoodTriggerResponse`.
- **Desktop-bridge `callback.token` ONLY (callback & data-bearing Mood routes):** `mypai-desktop-bridge` generates an atomic `0600` `callback.token` next to `desktop-bridge.sock`. The 6 callback routes (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/desktop`, `/v1/presence/mobile`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) and all data-bearing Mood Review routes (`GET /v1/mood`, `POST /v1/mood/reviews`, `PATCH /v1/mood/reviews/{review_id}`, `POST /v1/mood/reviews/{review_id}/{submit,cancel}`) reject `PRINCIPAL_GATEWAY_TOKEN` callers with HTTP `403` (and unauthenticated callers with `401`) so sandboxed agents cannot forge presence, resolve approvals/asks, mint UI tickets, or read/edit private mood data.
- **Input hardening (`src/mypai/gateway/schemas.py`, `board_schemas.py` & `routes/`):**

  - **Reserved metadata stripping (`strip_reserved_metadata`):** Strips `system_op`, `delegation_verdict`, `form_answers`, `desktop_answers`, and `approver` from inbound `metadata` on `POST /v1/approvals` and `POST /v1/asks`.
  - **`callback_url` allowlist (`validate_callback_url`):** Accepts only `dagu://<dag>/<run>/<step>` (≥3 segments, no `.`/`..`) or loopback `http://` (`127.0.0.1`, `localhost`, `::1`).
  - **Plan preview containment (`GET /v1/approvals/{id}/plan`):** Never accepts a client-supplied path; reads solely the `plan_file_path` registered on that approval row after `realpath()` verification inside allowed roots (`$HOME/agent-shared`, `$LIFEOS_CWD/WORK`, `~/.local/state/mypai/work`, `/tmp/omp-*`).
  - **`attachments[]` root allowlist (`validate_local_attachment_path` in `attachments.py`):** Resolves symlinks strictly and requires every local path in `POST /v1/informs` to be a regular file `<= max_attachment_bytes` inside `~/agent-shared`, gateway `inbox_dir`, `syncthing.inbox_dir`, or `attachments_dir`, ingesting it into `AttachmentStore` (`AT-<uuidv7>`).
  - **First-class session attribution (`resolve_session_meta`):** `POST /v1/{informs,approvals,asks,system/restart,system/upgrade}` accept top-level `session_id`, `session_title`, and `session_name` (headers `X-MyPAI-Session-{Id,Title,Name}` as fallback only).
  - **Overview enrichment (`build_overview()` in `src/mypai/gateway/overview.py`):** Populates `session_id` and `session_title` across `agents[]` and `open_requests[]` using `PI_RPC_EMIT_TITLE=1` `setTitle` frames for active managed sessions, read-only `history.db` `session_titles` lookups, and workflow metadata; includes `oneoffs` (recent 50 `principal_turn_telemetry` rows), `counts.oneoffs`, `counts.chat_turns`, `active_runs` (`{active_sessions, busy_sessions, running_turns, active_board_cards, total_running}`), `host.mobile_devices`, non-PII `pim` summary, non-PII `mood: {enabled, active_count, active_kinds}`, and `board` summary counts/caps.
  - **`artifact_dir` root containment (`validate_board_artifact_dir` in `board.py` & `routes/ui.py`):** Rejects empty/relative paths, NUL bytes, symlinks escaping `local_work_root` (`private_required`) or `cloud_work_root` (`non_private`), and out-of-root `diff.html` targets (`BoardError(400)` on write, HTTP `403` on read).

### Route Reference

| Method & Path | Auth | Behavior / Status Codes |
| :--- | :---: | :--- |
| `GET /health` | None | Minimal probe returning `{ok, db, channel, sse_connected, chat_state}` (`200` if DB reachable, else `503`) |
| `GET /ui` / `GET /ui/app/{path:path}` | UI Cookie | Serves compiled Svelte 5 + Tailwind v4 SPA (`web-dist/index.html`, 6 views + Slide-Over System Drawer) under strict CSP (`script-src 'self'`, zero inline scripts/meta CSRF) (`303` → `/ui/login`, `401` API, `404` disabled, `503` unbuilt/unset) |
| `GET /ui/assets/{path:path}` | UI Cookie | Serves immutable hashed Vite bundles (`Cache-Control: public, max-age=31536000, immutable`, `X-Content-Type-Options: nosniff`; `401` / `404`) |
| `GET /ui/session` | UI Cookie | Authenticated session bootstrap returning `{ok, username, csrf_token, auth_method, expires_at}` with `Cache-Control: no-store` (`200` / `401`) |
| `GET /ui/login` | None | Serves minimal static HTML login form (`src/mypai/gateway/ui_login.py`, `script-src 'none'`, KeePassXC autofill for `mypai@gateway-ui.localhost`; `303` if already signed in, `404` / `503`) |
| `POST /ui/login` | UI Password | Verifies username/password, inserts `principal_ui_sessions` row (`auth_method="password"`), sets `mypai_ui_session` cookie, logs `ui_action` (`200` JSON / `303` HTML, `401` invalid) |
| `GET /ui/auth` | Launch Ticket | Consumes 30 s single-use `?ticket=...`, inserts `principal_ui_sessions` row (`auth_method="ticket"`), sets `mypai_ui_session` cookie, `303` redirect to `next` (`401` / `303` `?error=ticket_expired`) |
| `POST /ui/logout` | UI Cookie + CSRF + Origin | Permanently deletes session row in PostgreSQL, clears `mypai_ui_session` cookie, logs `ui_action` (`200` / `401` / `403`) |
| `GET /ui/pim` | UI Cookie | Strictly read-only Agenda & Inbox projection from mtime-cached `$LIFEOS_CWD/PIM/state/latest.json` (zero LLM, never accessible via Bearer; `200` / `401`) |
| `POST /ui/capture` | UI Cookie + CSRF + Origin | Invokes host `mypai-desktop-bridge` → `mypai-capture --upload` (`org.freedesktop.portal.Screenshot`, `interactive=true`) and returns `AT-<uuidv7>` (`200` / `401` / `403` / `409` / `503`) |
| `POST /ui/devices/{device_id}/action` | UI Cookie + CSRF + Origin | Allowlisted GSConnect Quick Actions (`ping`, `ring`, `share_url`, `share_text`, `share_file`, `media_pause`) via `mypai-desktop-bridge` (`200` / `401` / `403` / `422` / `503`) |
| `GET /ui/board/validity-calibration` | UI Cookie | Work-Board Validity Gate shadow calibration matrix, low-risk `approve` precision, and recent verdicts (`200` / `401`) |
| `WS /ui/voice/realtime` | UI Cookie + Same-Origin | Authenticated WebSocket proxy to loopback `ws://127.0.0.1:21080/v1/realtime` with optional GSConnect `media_pause` and initial read-only PIM/Attention `session.update` |
| `GET /ui/overview` | UI Cookie | Authenticated overview JSON for `/ui` including `active_runs` summary (`?include_host=0/1` skips heavy host probes unless System Drawer needs them; `200` / `401` / `404` / `503`) |
| `GET /ui/events` | UI Cookie | Zero-polling SSE stream (`UiEventBus`: `approvals`, `asks`, `informs`, `mood`, `chat` incl. `chat_thinking_delta` + enriched `chat_tool_status`, `sessions`, `telemetry`, `board`, `presence`, `inference`, `events`; `25 s` keepalives; `200` / `401`) |
| `GET /ui/mood` | UI Cookie | Returns full `MoodStateResponse` (runtime `MoodProtocolSpec`, active `evening`/`morning` drafts `MR-<uuidv7>`, recent `State.ts mood-md` rows; `Cache-Control: no-store`; `200` / `401` / `503`) |
| `POST /ui/mood/reviews` | UI Cookie + CSRF + Origin | Starts or resumes active `evening / morning` mood review (`201` created / `200` resumed / `401` / `403` / `422` / `503`) |
| `PATCH /ui/mood/reviews/{review_id}` | UI Cookie + CSRF + Origin | Partially merges `answers` (`{-3..-1, 1..3, "skip", null}`; `0` rejected `422`), `notes`, `session_note`, `habits` (`K/W/A`); advances/cleans up Signal poll and broadcasts SSE `"mood"` (`200` / `401` / `403` / `404` / `409` / `422`) |
| `POST /ui/mood/reviews/{review_id}/submit` | UI Cookie + CSRF + Origin | Atomic `State.ts` batch commit (`log` + `reset` + `mood-md`), Signal poll cleanup, SSE `"mood"` (`200` / `401` / `403` / `404` / `409` / `422` empty-submit) |
| `POST /ui/mood/reviews/{review_id}/cancel` | UI Cookie + CSRF + Origin | Cancels active mood review, cleans up Signal poll, broadcasts SSE `"mood"` (`200` / `401` / `403` / `404` / `409`) |
| `GET /ui/attachments/{id}` | UI Cookie | Serves cross-sandbox attachments with `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`, inline allowlist for raster images/audio/video, `attachment` otherwise (`200` / `401` / `404`) |
| `GET/POST /ui/chat/turns` | UI Cookie (+ CSRF/Origin on POST) | Interleaved `principal-chat` history (`?limit=50&before_id=...&session_id=...&q=...`) and UI turn submission (`source_channel="ui"`; `200` / `401` / `403` / `422`) |
| `POST /ui/chat/attachments` | UI Cookie + CSRF + Origin | Multipart attachment upload stored in `AttachmentStore` (`owner_kind="upload"`; `201` / `401` / `403` / `422`) |
| `POST /ui/actions` | UI Cookie + CSRF + Origin | Executes UI actions (`approve`, `deny`, `cancel_approval`, `answer_ask`, `cancel_ask`, `submit_surface`, `mark_inform_read`, `mark_all_informs_read`, `react_inform`, `toggle_work_complete`, `toggle_status_pad`, `set_dnd`) and logs `ui_action` (`200` / `400` / `401` / `403` / `409` / `422`) |
| `POST /ui/presence` | UI Cookie + CSRF + Origin | Toggles manual DND from UI header and logs `ui_action` (`200` / `400` / `401` / `403` / `422`) |
| `GET/POST /ui/board/cards` | UI Cookie (+ CSRF/Origin on POST) | Lists board cards (`?status=&privacy_scope=&limit=`) or creates new Work Board card (`200` / `201` / `401` / `403` / `422`) |
| `GET/PATCH/DELETE /ui/board/cards/{card_id}` | UI Cookie (+ CSRF/Origin on write) | Reads, edits, or deletes a Work Board card (`WK-<uuidv7>` or `WK-xxxx` handle) |
| `POST /ui/board/reorder` | UI Cookie + CSRF + Origin | Re-assigns backlog priority (`{ordered_ids: [...]}`) |
| `POST /ui/board/cards/{card_id}/{action}` | UI Cookie + CSRF + Origin | Dispatches principal board transitions: `promote`, `approve-plan`, `ship`, `request-changes` (`needs_plan_approval`, `planned`, `review`; `adjust/extend/replan`), `replan`, `park`, `resume`, `privacy-scope` *(retired `/routing` deleted)* |
| `POST /ui/board/cards/{card_id}/merge` | UI Cookie + CSRF + Origin | Atomic same-lane merge (`{"source_id": "WK-..."}` → target `card_id`; `409` on `private_required → non_private` or active/cross-lane) |
| `GET /ui/board/cards/{card_id}/plan` | UI Cookie | Read-only structured `PL-*` plan artifact JSON & summary (`200` / `401` / `404`) |
| `GET /ui/board/cards/{card_id}/artifacts` & `/{name:path}` | UI Cookie | Symlink-contained stage artifact listing and read (`plan`, `evidence`, `lifeos-review-prove.txt`, `diff.html`; `403` on escape) |
| `GET /ui/board/cards/{card_id}/run` | UI Cookie | Strictly read-only live Dagu run status, step list, and step log tail (zero mutate controls) |
| `GET /ui/board/cards/{card_id}/evidence/{pack_id}/diff.html` | UI Cookie | `validate_board_artifact_dir()` root-containment-guarded (`403` on traversal/out-of-root/symlink escape) offline `Diff2HtmlUI` bundle served with `X-Frame-Options: SAMEORIGIN` and opaque-origin CSP (`200` / `401` / `403` / `404`) |
| `GET /dagu` | UI Cookie | `307` redirect to `/dagu/` (`303` → `/ui/login?next=/dagu/` for browser HTML, `401` otherwise) |
| `ANY /dagu/{path:path}` | UI Cookie (+ Origin on writes) | Authenticated pass-through reverse proxy to `127.0.0.1:22080/dagu/*` injecting `Authorization: Basic` server-side, stripping gateway `Cookie` and upstream `WWW-Authenticate`, and streaming SSE cleanly |
| `POST /v1/ui/tickets` | **Bridge `callback.token`** | Mints 30 s single-use launch URL (`http://127.0.0.1:22085/ui/auth?ticket=...`); rejects `PRINCIPAL_GATEWAY_TOKEN` with `403` (`200` / `400` / `403` / `404` / `503`) |
| `GET /v1/mood` | **Bridge `callback.token`** | Identical payload to `GET /ui/mood` for native host `mypai-attention --mood`; `PRINCIPAL_GATEWAY_TOKEN` → `403`, unauthenticated → `401` (`Cache-Control: no-store`; `200` / `401` / `403` / `503`) |
| `POST /v1/mood/reviews` | **Bridge `callback.token`** | Starts or resumes active `evening / morning` mood review for host `mypai-attention`; `PRINCIPAL_GATEWAY_TOKEN` → `403` (`201` / `200` / `401` / `403` / `422` / `503`) |
| `PATCH /v1/mood/reviews/{review_id}` | **Bridge `callback.token`** | Partial draft update (`answers`, `notes`, `session_note`, `habits`) + Signal sync + SSE `"mood"`; `PRINCIPAL_GATEWAY_TOKEN` → `403` (`200` / `401` / `403` / `404` / `409` / `422`) |
| `POST /v1/mood/reviews/{review_id}/submit` | **Bridge `callback.token`** | Atomic `State.ts` batch commit + Signal poll cleanup + SSE `"mood"`; `PRINCIPAL_GATEWAY_TOKEN` → `403` (`200` / `401` / `403` / `404` / `409` / `422`) |
| `POST /v1/mood/reviews/{review_id}/cancel` | **Bridge `callback.token`** | Cancels review + cleans up Signal poll + SSE `"mood"`; `PRINCIPAL_GATEWAY_TOKEN` → `403` (`200` / `401` / `403` / `404` / `409`) |
| `POST /v1/mood/reviews/trigger` | **Dual-token** (`Bearer` or `callback.token`) | Trigger-only endpoint for 22:00 Dagu `evening-review.yaml` (`{kind, source, recap_markdown?, notify_signal?}`); returns strictly non-PII `MoodTriggerResponse` (`ok`, `id`, `kind`, `status`, `journal_day`, `created`, `signal_sent`; `200` / `401` / `422` / `503`) |
| `GET /v1/pim/summary` | Bearer | Strictly non-PII PIM counts and status (`configured`, `stale`, `generated_at`, `today_event_count`, `upcoming_event_count`, `unread_count`, `contacts_count`, `in_meeting`, `next_event_in_minutes`; zero titles/subjects/senders; `200`) |
| `GET /v1/board/validity-calibration` | Bearer | Work-Board Validity Gate shadow calibration totals, verdict × outcome confusion matrix, low-risk `approve` precision, and recent 25 evaluated packs (`200`) |
| `POST /v1/devices/{device_id}/action` | Bearer + `admin/coordinator` | Allowlisted GSConnect Quick Actions (`ping`, `ring`, `share_url`, `share_text`, `share_file`, `media_pause`) requiring `X-MyPAI-Peers-Role: admin/coordinator` (`200` / `403` / `422` / `503`) |
| `GET /v1/overview` | Bearer | Authenticated control-plane snapshot (daemons, presence incl. `in_meeting`, non-PII `pim` summary, non-PII `mood: {enabled, active_count, active_kinds}`, agents/sessions, approvals/asks, `mypai_units`, `mypai_procs`, events, `oneoffs`, `chat_turns`, `board`, RPC telemetry; `200`) |
| `POST /v1/telemetry/turns` | Bearer | Monotonic UPSERT on `call_id` (`CL-<uuidv7>`) for one-off wrapper turns; publishes `"telemetry"` SSE event (`200` / `422` / `503`) |
| `GET /v1/telemetry/turns` | Bearer | Queries non-expired turn telemetry (`?limit=50&source=&parent_call_id=&since=`; `200` / `422`) |
| `GET /v1/board/cards` | Bearer | Lists Work Board cards (`?status=&privacy_scope=&limit=`; `200`) |
| `POST /v1/board/cards` | Bearer | Creates Work Board card (`privacy_scope: non_private/private_required`, `stage_routes`) in `ideas` or `backlog` (supports `idempotency_key`; `201` / `200` idempotent / `422`) |
| `GET /v1/board/summary` | Bearer | Returns Work Board column/`privacy_scope` counts, WIP caps, and `attention_count` (`200`) |
| `POST /v1/board/reorder` | Bearer | Re-assigns backlog card priorities (`{ordered_ids: [...]}`; `200` / `422`) |
| `GET/PATCH/DELETE /v1/board/cards/{card_id}` | Bearer | Reads, updates (`privacy_scope` downgrade requires `confirm_downgrade=true`), or deletes a Work Board card (`WK-<uuidv7>` or `WK-xxxx` handle; `200` / `404` / `409`) |
| `POST /v1/board/cards/{card_id}/promote` | Bearer | Promotes `ideas -> backlog` with optional `privacy_scope`/priority (`private_required -> non_private` requires `actor="principal"` + `confirm_downgrade=true`; `200` / `403` / `409`) |
| `POST /v1/board/cards/{card_id}/approve-plan` | Bearer | Sets `plan_approved=TRUE` on `planned` card and wakes dispatcher (`200` / `404` / `409`) |
| `POST /v1/board/cards/{card_id}/ship` | Bearer | Mints `AP-<uuidv7>` `approval_id`, transitions `review -> approved_to_ship`, wakes `ship-serial` (`200` / `404` / `409`) |
| `POST /v1/board/cards/{card_id}/request-changes` | Bearer | Enabled on `needs_plan_approval`, `planned`, and `review`; records revision feedback (`adjust/extend/replan`) and drives Dagu `human.task` `push_back` when waiting (`200` / `409`) |
| `POST /v1/board/cards/{card_id}/privacy-scope` | Bearer | Canonical privacy-scope update route *(retired alias `/routing` deleted)* (`200` / `403` / `409`) |
| `POST /v1/board/cards/{card_id}/merge` | Bearer | Atomic same-lane merge (`{"source_id": "WK-..."}` → target `card_id`; `409` on `private_required → non_private` or active/cross-lane; `200` / `404` / `409`) |
| `GET /v1/board/cards/{card_id}/plan` | Bearer | Read-only structured `PL-*` plan artifact JSON & summary (`200` / `404`) |
| `GET /v1/board/cards/{card_id}/artifacts` & `/{name:path}` | Bearer | Symlink-contained stage artifact listing and read (`403` on traversal/symlink escape; `200` / `403` / `404`) |
| `GET /v1/board/cards/{card_id}/run` | Bearer | Strictly read-only live Dagu run status, step list, and step log tail (zero mutate controls; `200` / `404`) |
| `GET /v1/board/cards/{card_id}/evidence/{pack_id}/diff.html` | Bearer | `/v1` parity with `/ui` root-containment-guarded offline `Diff2HtmlUI` bundle (`200` / `403` / `404`) |
| `POST /v1/board/cards/{card_id}/replan` | Bearer | Clears `plan_approved` and returns `review/planned -> backlog` (`200` / `409`) |
| `POST /v1/board/cards/{card_id}/park` | Bearer | Sets Work-Board card `parked` status (`reason: someday/blocked/paused-in-review`), stores `resume_status`, frees WIP slot (`200` / `409`) |
| `POST /v1/board/cards/{card_id}/resume` | Bearer | Restores Work-Board card from `parked` status to `resume_status` (or `backlog`) and wakes dispatcher (`200` / `409`) |
| `GET /v1/board/cards/{card_id}/evidence` | Bearer | Lists Evidence Packs (`EP-<uuidv7>`, including `validity_json`) for card (`200` / `404`) |
| `GET /v1/board/cards/{card_id}/evidence/{pack_id}` | Bearer | Fetches single Evidence Pack (`200` / `404`) |
| `GET /v1/board/cards/{card_id}/events` | Bearer | Lists append-only `board_events` audit entries (`error_class`, `stage`, `actor`) for card (`200` / `404`) |
| `POST /internal/board/cards/{card_id}/authorize-stage` | Bearer + Proof-of-Dispatch | Verifies `stage_routes[stage].lane`, `active_dagu_run_id`, stage status, and stage token inside Postgres; returns `{ok: true, card, work_root}` (`200` / `403` / `409` / `422`) |
| `POST /internal/board/cards/{card_id}/stage-complete` | Bearer + Proof-of-Dispatch | Atomically advances stage state, runs the 6-class error router on failures, clears `active_dagu_run_id`, records `board_evidence_packs`/`board_events`, wakes dispatcher (`200` / `403` / `409` / `422`) |
| `GET /v1/mypai` | Bearer | Proxies `mypai-desktop-bridge` `GET /v1/mypai` (`?target=mypai/local-inference/all`; units, slices, timers; `200` / `503`) |
| `GET /v1/proc` | Bearer | Proxies `mypai-desktop-bridge` `GET /v1/proc` (`?slice=mypai/local-inference/all`; cgroup process trees; `200` / `503`) |
| `GET /v1/inference-host` | Bearer | Proxies `mypai-desktop-bridge` `GET /v1/inference-host` (pure-`sysfs` GPU VRAM/temp/busy + S3 sleep hook status; `200` / `503`) |
| `GET /v1/devices` | Bearer | Proxies `mypai-desktop-bridge` `GET /v1/devices` (read-only GSConnect mobile reachability & battery; `200` / `503`) |
| `POST /v1/system/restart` | Bearer + `admin` | Opt-in (`system_ops.allow_agent_requests: true` + `X-MyPAI-Peers-Role: admin`) host preflight + `HIGH-RISK` approval (`mypai*`, `signal`, `syncthing`, `local-inference.target`, `local-*.service`; `202` / `403` / `422` / `503`) |
| `POST /v1/system/upgrade` | Bearer + `admin` | Opt-in (`system_ops.allow_agent_requests: true` + `X-MyPAI-Peers-Role: admin`) host preflight + `preflight_digest` + `HIGH-RISK` approval (`target`: `mypai/signal/syncthing/local-inference/all`; `202` / `403` / `422` / `503`) |
| `GET /v1/attention` | Bearer or UI Cookie | Unified Attention Queue combining open `approvals`, `asks`, Work-Board gates (`needs_plan_approval`, `review`), and optional unread `normal`/`urgent` informs (`urgency_rank DESC, created_at ASC`; `200`) |
| `POST /v1/informs` | Bearer | Creates unified `IN-<uuidv7>` inform (tiers, `urgency`, `confirm`/`reactions`, `follow_up`, `conversation_seed`, attachments, `ui_surface`, `link_preview`, `render_preview_card`, TTS `voice_text`, `target_channel`, `unread_timeout_seconds`; `200` / `422` / `502` / `503`) |
| `GET /v1/informs` | Bearer | Lists `principal_informs` (`?unread_only=true`, `?tier=...`, limit 50; `200`) |
| `GET /v1/informs/{id}` | Bearer | Fetches a single inform (`200` / `404`) |
| `POST /v1/informs/{id}/read` | Bearer or `callback.token` | Marks inform read, closes GNOME notification, and applies Signal read sync (`edit/react/none`; `200` / `404`) |
| `POST /v1/informs/{id}/react` | Bearer or `callback.token` | Dispatches matched `InformAction` (`ack/session/workflow/callback`) and marks inform read (`200` / `404` / `422`) |
| `DELETE /v1/informs/{id}` | Bearer | Deletes inform, cleans up owned attachments, and closes GNOME notification (`200` / `404`) |
| `GET /v1/attachments/{id}` | Bearer or `callback.token` | Streams gateway-owned attachment bytes (`AT-<uuidv7>`) for host bridge and authorized callers (`200` / `404`) |
| `GET/POST /v1/chat/turns` | Bearer | Cursor-paginated multi-surface chat timeline (`?limit=50&before_id=...&session_id=...&q=...`) and turn submission (`source_channel`, `inform_id`, `attachment_ids`, `mode`; `200` / `422`) |
| `GET /v1/chat/stream` | Bearer | SSE stream of `UiEventBus` `"chat"` events (`chat_turn_start`, `chat_delta`, `chat_thinking_delta`, enriched `chat_tool_status`, `chat_turn_done`, `chat_error`) for `bin/principal-chat` |
| `POST /v1/reactions` | Bearer | Adds (`remove=false`) or silently removes (`remove=true`) a Signal reaction (`200` / `400` / `422`) |
| `POST /v1/approvals` | Bearer | Creates single-TTL `pending` approval (`urgency`, `tool_call_id`, `parent_tool_call_id`, `plan_file_path`, `HIGH-RISK` `cc_both`, server-side `approver:`); `mode="wait"` blocks on Postgres `LISTEN` (`200` / `422`) |
| `GET /v1/approvals` | Bearer | Lists approvals (optional `?status=...`, limit 50; `200`) |
| `GET /v1/approvals/{approval_id}` | Bearer | Fetches single approval including `tool_call_id`, `parent_tool_call_id`, `plan_file_path` (`200` / `404`) |
| `GET /v1/approvals/{approval_id}/plan` | Bearer or UI Cookie | Read-only plan preview strictly from registered `plan_file_path` after allowed-root `realpath()` check (`200` / `403` / `404`) |
| `POST /v1/approvals/{approval_id}/resolve` | **Bridge `callback.token`** | Atomically resolves pending approval (`approved/denied/cancelled`; `200` / `403` / `404` / `409` / `422`) |
| `DELETE /v1/approvals/{approval_id}` | Bearer | Cancels pending approval (`resolved_by="api:cancel"`; `200` / `404` / `409`) |
| `POST /v1/asks` | Bearer | Routes single-TTL `pending` ask (`AK-<uuidv7>`, `urgency`) via controller, Attention Queue, GNOME Desktop, or Signal poll (`200` / `422` / `503`) |
| `GET /v1/asks` | Bearer | Lists asks (optional `?status=...`, limit 50; `200`) |
| `GET /v1/asks/{ask_id}` | Bearer | Fetches single ask (`200` / `404`) |
| `POST /v1/asks/{ask_id}/answer` | **Bridge `callback.token`** | Records desktop quick-pick or GTK4 dialog answer and wakes waiters (`200` / `403` / `409` / `422` / `503`) |
| `DELETE /v1/asks/{ask_id}` | Bearer | Cancels pending ask and terminates active Signal poll (`200` / `404` / `409`) |
| `GET /v1/presence` | Bearer or `callback.token` | Returns `PrincipalPresenceState.snapshot()` incl. mobile call/battery fields (`200` / `503`) |
| `POST /v1/presence/desktop` | **Bridge `callback.token`** | Updates event-driven GNOME desktop state (`active`, `idle_ms`, `locked`, `dnd`, `connected`) (`200` / `403` / `422` / `503`) |
| `POST /v1/presence/mobile` | **Bridge `callback.token`** | Updates event-driven GSConnect mobile state (`lan_reachable`, `battery_level`, `battery_charging`, `phone_call_active`, `call_state`, `device_id`, `device_name`) and syncs Pulse v10 `phoneCallFlagPath` (`200` / `403` / `422` / `503`) |
| `POST /v1/desktop/dismissed` | **Bridge `callback.token`** | Handles GNOME banner dismissal (`reason == 2`: Signal fallback for approvals/asks, dismissal memory for `status_pad`; `200` / `403` / `422` / `503`) |
| `POST /v1/presence/dnd` | Bearer or `callback.token` | Toggles manual DND (`enabled`, optional `duration_seconds`; `200` / `422` / `503`) |
| `GET /v1/sessions` | Bearer | Lists status snapshots for `config/gateway.yml` `sessions[]` (`principal-chat`, `lifeos-ops`; `200`) |
| `GET /v1/sessions/{name}` | Bearer | Fetches single named session status (`200` / `404`) |
| `POST /v1/sessions/{name}/start` | Bearer | Clears manual-stop/backoff and starts named session (`200` / `404` / `409` / `502` / `503`) |
| `POST /v1/sessions/{name}/stop` | Bearer | Gracefully closes named session and pauses `start: always` auto-restart (`200` / `404` / `503`) |
| `POST /v1/sessions/{name}/send` | Bearer | Dispatches `message` (`prompt/steer/follow_up`, `wait_reply`, `timeout_seconds`, `sender` / `X-MyPAI-Peer-Sender` → `[peer:<caller>]`) with tracked `TN-<uuidv7>` `turn_id` (`200` reply, **`202`** `running` + `partial_text` on active timeout, `404` / `409` / `422` / `503`) |
| `GET /v1/sessions/{name}/turns` | Bearer | Lists tracked `TN-<uuidv7>` turns for a named session (`200` / `404`) |
| `GET /v1/sessions/{name}/turns/{turn_id}` | Bearer | Fetches status and output for a tracked `TN-<uuidv7>` turn (`200` / `404`) |
| `POST /v1/sessions/{name}/abort` | Bearer | Aborts an in-flight generation turn on named session (`200` / `404` / `503`) |

### Chat Live Trace SSE Events (`chat.py`)

`PrincipalChatController._handle_rpc_frame()` (non-maintenance turns) publishes two trace-grade events on the `"chat"` SSE channel (delivered via `/ui/events` and `/v1/chat/stream`), with previews scrubbed by `redact_trace_preview()` (Bearer/JWT tokens, `sk-`/`ghp_`/`hf_` keys, `kpxc://` values, password/secret assignments):

| Event `type` | Trigger | Payload Fields |
| :--- | :--- | :--- |
| `chat_thinking_delta` | `message_update` (`thinking_delta`) | `{type, session_id, source_channel, delta}` (`<= 1024` chars/chunk, `16_384` chars/turn cap) |
| `chat_tool_status` | `tool_execution_{start,update,end}` | `{type, session_id, source_channel, tool_call_id, tool, status: "running"/"done"/"error", args_preview?, partial_output?, result_preview?, duration_ms?}` (`args_preview <= 240`, `partial_output` / `result_preview <= 400`) |

---

## 4. Signal Slash Commands & Semantic Badges

### Slash Commands (Zero-LLM Fast Paths)

| Command | Behavior |
| :--- | :--- |
| `/mood` \| `/mood evening/morning` | Starts or resumes active mood review (`evening` at/after `16:00`, `morning` before `16:00`) and posts the next unanswered self-cleaning Signal poll (`remoteDelete` + `terminate_poll` fallback) |
| `/mood status` | Shows concise active mood review progress (`Evening: 4/12 answered · Morning: none`) with zero LLM calls |
| `/mood note <text>` | Attaches verbatim note to the most recently answered dimension (or current `signal_step` / `session_note`) |
| `/mood done` \| `/mood cancel [evening/morning]` | Immediately commits (`State.ts`) or cancels the target active review and cleans up its open Signal poll |
| `/mood <shorthand>` | Merges signed shorthand (`E+2 MT-1` or `MT-2 <note>`, `0` rejected), advances/cleans up the open Signal poll, and replies cleanly (bare shorthand `E+2 MT-1` also works while a review is active without hijacking unquoted normal chat) |
| `/board` | Compact Work Board summary grouped by `Ideas`, `Needs Plan OK`, `Review`, and `Active` WIP |
| `/board promote <id> [private_required/non_private]` | Promotes `ideas -> backlog` (passing `non_private` confirms `private_required -> non_private` downgrade as principal) |
| `/board ok <id>` | Approves a high-risk plan (`plan_approved=TRUE`) and wakes the dispatcher |
| `/board ship <id>` | Approves `review -> approved_to_ship` (`AP-<uuidv7>`) and wakes `ship-serial` |
| `/board changes <id> <feedback...>` | Records revision feedback and drives `human.task` `push_back` (on `needs_plan_approval`, `planned`, or `review`) |
| `/board merge <source_id> <target_id>` | Atomically merges `source_id` (`WK-y`) into `target_id` (`WK-x`) in the same non-active lane (`409` on `private_required → non_private`) |
| `/board park <id> [someday/blocked/paused-in-review]` | Moves Work-Board card to `parked` status and immediately frees its WIP slot |
| `/board resume <id>` | Resumes Work-Board card from `parked` status to `resume_status` (or `backlog`) |
| `/approve <handle/AP-ID> [note]` | Resolves pending approval (shorthand `/approve 75` or `/approve AP-75`) with optional trailing `note`; prints status + Dagu URL if already finalized |
| `/deny <handle/AP-ID> [note]` | Denies pending approval with optional trailing `note` |
| `/status` | Deterministic status report headed by the 4-bucket ribbon (`🤖 running(workflows)/idle / 🔔 notifications · 🟡 approvals · ❓ asks · 💬 conversations`), chat state, open approvals/asks, active Dagu runs, `daemon.sock` peers, and `http://127.0.0.1:22080/dagu/` |
| `/ps` | Compact process and active unit/session summary |
| `/dnd [on/off/30m/2h/status]` | Inspects or toggles manual DND (`PrincipalPresenceState`) |
| `/approvals` | Lists open pending approvals |
| `/workflow [list/<name> [params]]` | Alias `/run` / `/workflows`. Lists Dagu DAGs grouped by queue or enqueues `<name>` (passing accompanying/grace-absorbed attachments as `INPUT_FILE=` and `INPUT_FILES=`) |
| `/system restart <unit>` \| `/system upgrade [target]` | Runs host preflight on `mypai-desktop-bridge` and opens mandatory `HIGH-RISK` (`cc_both`) approval before detached execution |
| `/new` | Closes and resets the active `principal-chat` session for a fresh start |
| `/stop` | Alias for `/abort` — immediately cancels an in-flight `principal-chat` RPC turn |
| `/close` | Summarizes and closes the active `principal-chat` session back to `idle` (`0 MiB`) |
| `/queue <message>` | Sends `follow_up` when chat is busy (instead of default in-flight `steer`), or routes normally when idle |

### Semantic Badge & Status-Dot Palette

| Token | Meaning | Source / Condition |
| :---: | :--- | :--- |
| `💎` | LifeOS | `source` starts with `lifeos` (and auto-sanitized leading `◆`) |
| `🏠` | Local `omp` | `source` starts with `omp`, `claude-shim`, `codex-shim`, or `pulse` |
| `☁️` | Cloud `agy` | `source` starts with `agy` or `antigravity` |
| `⚡` | Workflow (`Dagu`) | `source` starts with `dagu` or `workflow` |
| `🟡` | Normal pending approval | `risk == "normal"` |
| `🔴` | High-risk pending approval | `risk == "high"` (prefixed with `High risk:`) |
| `🟢` | Approved / answered outcome | `decision == "approved"` or poll answered |
| `⛔` | Denied / cancelled / not found | `denied`, `cancelled`, or unknown `/workflow` |
| `⏱️` | Expired outcome | Approval TTL reaped (`status == "expired"`) |
| `⚠️` | Warning / error | Usage hint, Dagu unreachable, or attachment/STT failure |

---

## 5. PostgreSQL Schema (`:5432`, `mypai_gateway`) & `config/gateway.yml` `mood:` Block

`GatewayDatabase` (`src/mypai/gateway/db.py`) manages an `asyncpg` pool (`min_size=2`, `max_size=10`), applies migrations `001`–`015` idempotently (`schema_migrations`), and listens on `LISTEN request_resolved`:

| Migration / Table | Role & Key Columns |
| :--- | :--- |
| `001_initial.sql` → `principal_approval_seq` | Initial tables + sequence (`principal_inbound_dedup`, `principal_outbound_dedup`, `principal_approvals`, `principal_chat_turns`, `principal_chat_summaries` with `vector(1024)` HNSW + `pgroonga`) |
| `002_polls.sql` | Initial `principal_polls` (renamed to `principal_asks` in `005`) |
| `003_gateway_events.sql` → `principal_gateway_events` | Operational event ledger (`event_kind`, `source`, `channel`, `summary`, `payload` JSONB, `created_at`, `expires_at` with `14 d` default TTL) |
| `004_routing_parked_deferred.sql` | Adds `delegated_to` policy-delegation column (legacy paused-TTL columns retired in `011`) |
| `005_neutral_asks.sql` → `principal_asks` | Renames `principal_polls` → `principal_asks`, adds `ui_surface JSONB` and `caller_type`/`llm` columns |
| `006_session_attribution.sql` | Adds `session_id` and `session_title` across approvals, asks, and events |
| `007_ui_sessions.sql` → `principal_ui_sessions` | Persistent `:22085/ui` sessions (`session_hash` PK, `csrf_token`, `pw_fingerprint`, `auth_method`, `expires_at`) |
| `008_phase8_unified_io.sql` | Creates `principal_informs` (`IN-`), `principal_attachments` (`AT-`), `principal_message_refs`, and `principal_gateway_state` (migrating & dropping legacy `principal_deferred_notifications` & `principal_conversation_seeds`); adds `source_channel` on `principal_chat_turns` |
| `009_phase9_turn_telemetry.sql` → `principal_turn_telemetry` | Ephemeral wrapper turn telemetry (`call_id` `CL-<uuidv7>`, `parent_call_id`, `source`, `caller_type`, `client_id`, `lane`, `runner`, `model`, `session_id`, `status`, token counts, `duration_ms`, `expires_at` `7 days` TTL pruned hourly) |
| `010_phase9_work_board.sql` | Creates `board_cards` (`WK-<uuidv7>`, stage handoff tokens `plan_id` `PL-`, `latest_evidence_id` `EP-`, `approval_id` `AP-`, `active_dagu_run_id`), `board_evidence_packs` (`EP-<uuidv7>`), and `board_events` (`BIGSERIAL` append-only audit log) |
| `011_phase12_attention_and_hybrid_board.sql` | Adds `urgency` across informs/approvals/asks, promotes `tool_call_id`/`parent_tool_call_id`/`plan_file_path` on `principal_approvals`, replaces static card-level lane/runner constraints with `privacy_scope` + `stage_routes` JSONB + `chk_private_local_only`, adds `revision_count`/`revisions_json` on `board_cards` and `validity_json` on `board_evidence_packs`, and drops legacy approval/ask paused-TTL columns |
| `012_phase12_legacy_drops.sql` | Idempotently drops remaining Phase 7–11 legacy columns and constraints |
| `013_phase13_validity_calibration.sql` | Adds `principal_outcome` (`shipped/adjusted/extended/replanned/parked`) and `principal_decided_at` on `board_evidence_packs` with partial calibration index for Validity Gate shadow precision tracking |
| `014_phase16_mood_reviews.sql` → `mood_reviews` | Zero-LLM Mood Review drafts (`MR-<uuidv7>`, `kind`: `evening/morning`, `status`: `active/completed/cancelled/expired`, `journal_day`, `answers_json`, `notes_json`, `session_note`, `habits_json`, `signal_poll_ts`, `signal_header_ts`, `signal_step`, `recap_markdown`, `mood_md_row`, `source`, `expires_at` 12h TTL); partial unique index `uq_mood_reviews_active_kind` allows concurrent active `evening` + `morning` reviews |
| `015_phase17_board_reliability_and_hitl.sql` | Adds `board_cards` reliability/HITL/merge columns (`error_class`, `error_detail`, `infra_retry_count`, `backoff_until`, `stage_started_at`, `dagu_pipeline_run_id`, `dagu_hitl_step`, `dagu_hitl_attempt_id`, `merged_from_ids`), `board_events` (`error_class`, `stage`, `actor`), `workflow_failure_cooldowns`, and `decision_audit` |

`config/gateway.yml` configures Mood Review under `mood:`:

```yaml
mood:
  enabled: true
  protocol_path: $LIFEOS_CWD/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md
  state_tool_path: $LIFEOS_DIR/TOOLS/State.ts
  review_ttl_hours: 12
  signal_notify_on_trigger: true
```

### Database Reset & Embedding Re-init

```bash
# Quick wipe: keep schema & extensions, clear test rows
systemctl --user stop mypai-gateway.service
psql -h 127.0.0.1 -p 5432 -U postgres -d mypai_gateway -c \
  "TRUNCATE mood_reviews, board_events, board_evidence_packs, board_cards, principal_turn_telemetry, principal_informs, principal_attachments, principal_message_refs, principal_approvals, principal_asks, principal_chat_turns, principal_chat_summaries, principal_gateway_events, principal_inbound_dedup, principal_outbound_dedup, principal_pending_attachments, principal_ui_sessions RESTART IDENTITY; ALTER SEQUENCE principal_approval_seq RESTART WITH 1;"
systemctl --user start mypai-gateway.service

# Full drop & recreate (required when changing vector(1024) dimension in 001_initial.sql)
systemctl --user stop mypai-gateway.service
psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "DROP DATABASE IF EXISTS mypai_gateway;"
psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "CREATE DATABASE mypai_gateway;"
psql -h 127.0.0.1 -p 5432 -U postgres -d mypai_gateway -c "CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pgroonga;"
systemctl --user start mypai-gateway.service   # auto-applies 001..014 migrations
```

---

## 6. Verified GNOME Shell 51.1 & Signal Formatting Limits

### GNOME Shell 51.1 (`org.freedesktop.Notifications`) & `format_for_desktop()`

Verified against GNOME Shell 51.1 (`messageList.js`, `notificationDaemon.js`, `util.js`):

| Constraint / Rule | Upstream / `format_for_desktop()` Behavior |
| :--- | :--- |
| **Hard grapheme & button caps** | `MAX_TITLE_LENGTH = 150` graphemes, `MAX_BODY_LENGTH = 850` graphemes, `MAX_NOTIFICATION_BUTTONS = 3` action buttons |
| **Banner width & expansion** | `.notification-banner { width: 34em; }` (`Pango.WrapMode.WORD_CHAR`, ~55–60 chars/line); collapsed shows **1 line** (`...`), expanded reveals up to `DEFAULT_EXPAND_LINES = 6` (~330–360 chars) |
| **Newline flattening** | `Message.set title` and `Message.set body` replace every `\n` with `' '` |
| **Markup asymmetry (`Util.fixMarkup`)** | `title` uses `fixMarkup(text, false)` (plain text only — never XML-escape `&`); `body` uses `fixMarkup(text, true)` (allows `<b>`, `<i>`, `<u>`, XML entities, and `URLHighlighter`) |
| **Title & emoji safety** | `format_for_desktop()` (`src/mypai/gateway/formatting.py`) strips Markdown and color-circle emojis (`🔴`, `🟡`, `🟢`, `🅿️`) from GNOME Desktop titles and bodies (`Noto Color Emoji` scales to ~96px in `.message-title`), using clean text tags (`[HIGH]`, `[ACTION]`) and mapping icons via `resolve_gnome_icon()` to native Freedesktop symbolic icons (`emblem-ok-symbolic`, `dialog-warning-symbolic`, `dialog-error-symbolic`, `dialog-question-symbolic`, `mail-unread-symbolic`, `dialog-information-symbolic`) |
| **Two-state body layout** | Line 1 holds a `<= 60`-char standalone punchline for the 1-line collapsed banner; lines 2+ use `• ` items so details stay delimited after `\n` → `' '` flattening; capped at `GNOME_BODY_MAX_CHARS = 360` and XML-escaped via `html.escape(..., quote=False)` |

### Signal (`signal-cli` `0.14.10+` JSON-RPC + SSE)

| Constraint / Feature | Gateway & Client Contract |
| :--- | :--- |
| **Fold & chunking** | Signal Desktop/Mobile fold messages behind "Weiterlesen" past ~`750–800` chars (~18 lines); gateway chunks outbound payloads at `3,500` chars on paragraph/newline/space boundaries (reopening ```` ``` ```` fences with `[i/n]`) |
| **Styled text (`textStyle`)** | UTF-16 Markdown parser (`format_markdown_for_signal()`) supports `**bold**`, `*italic*`, `~strikethrough~`, `` `monospace` ``, and `||spoiler||`; maps `#` headings → `**bold**`, lists → `•`, rules → `───`, `[label](url)` → `label (url)`, and `<details>` → `**Title**\n||Body||` (escaping embedded `||` as `¦¦`) |
| **URL linkification** | Signal Desktop linkifies `https://...`, bare domains, and `http://127.0.0.1:<port>/...` **but skips `http://localhost:<port>/...`** (Signal Mobile linkifies all) |
| **Character sanitization** | `sanitize_signal_text()` replaces leading LifeOS Black Diamond `◆` (`U+25C6`) with `💎` |
| **Polls, reactions & media** | JSON-RPC `sendPollCreate`/`sendPollTerminate`/`remoteDelete`; `sendReaction`/`sendTyping`/`sendReceipt`; RFC 2397 `data:<MIME>;filename=<NAME>;base64,<DATA>` attachments; `mp3` (`audio/mpeg`) for universal TTS playback |
