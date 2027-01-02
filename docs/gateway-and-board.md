# Principal Gateway & Work Board (`mypai-gateway`, `:22085`)

`mypai-gateway` (`127.0.0.1:22085`, `bin/mypai-gateway`) is the deterministic, fail-closed control plane, **sole PIM secret vault**, and I/O hub between the Principal and MyPAI (`omp`, `agy`, `lifeos`, Pulse, Dagu). It owns **8-Token Role-Bound Auth (`RoleBearerAuthMiddleware` + `ROUTE_POLICIES`)**, the **Unified `mypai` MCP Control Plane (47 tools max)**, **Pure-Python PIM Backends (`ImapBackend`/`CalDavBackend`/`CardDavBackend`)**, **RAM-only `LiveCallRegistry` + `GatewayLlmRunner`**, **Unified `/ui/preferences` Facade**, **Single-Origin Cookie Proxies (`/pulse/*`, `/dagu/*`)**, **Instant Personal Signal Drop Watcher (`src/mypai/ingest/`)**, **6-Channel `AudioIntentRouter`**, **Auto-Decision Work Board**, **Recursive Call-Tree & ROI Telemetry**, **`0`-LLM BioFeedback (`body.jsonl`)**, and **2-Year ISO-Week Rollups**.

---

## 1. Architecture & Request Flow

Every inbound event passes through deterministic zero-LLM fast paths first. Only explicit plain chat, multi-intent audio classification, or policy-delegated judge decisions wake a model — and every Gateway-originated model call routes through one **`GatewayLlmRunner`** over `RouterClient`.

```mermaid
flowchart LR
    IN["Inbound (WebUI · Console · Signal · mypai MCP)"]
    AUTH["RoleBearerAuth (8 Tokens) / UI Cookie + CSRF"]
    CMD["Slash Commands & Fast Paths (0 LLM)"]
    PIM["Sole PIM Vault (IMAP/CalDAV/CardDAV)"]
    GLR["GatewayLlmRunner + RAM LiveCallRegistry"]
    CHAT["Named Sessions (principal-chat · lifeos-ops)"]
    BRD["Work Board Dispatcher (8 stage DAGs)"]
    PG[("PostgreSQL 18 (001–019)")]

    IN --> AUTH --> CMD
    CMD --> PIM & GLR & CHAT & BRD
    PIM & CHAT & BRD --> PG
    GLR -. "numeric only" .-> PG
```

- **Canonical runtime config (`config/gateway.yml`):** Deployed to `~/.config/mypai/gateway.yml` and passed via `--config`. Fails closed if missing or invalid.
- **Secrets (`%t/sandbox-ctl/mypai-gateway.env`):** All 8 `MYPAI_TOKEN_*` values loaded from `role_auth.ROLE_TOKEN_ENV_VARS` SSOT, `PRINCIPAL_GATEWAY_UI_PASSWORD`, `SIGNAL_OWNER_UUID`, `DAGU_AUTH_BASIC_PASSWORD`, `PULSE_AUTH_TOKEN`, and **exclusively here** `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD`. `sanitize_child_gateway_env()` strips `MYPAI_TOKEN_*` from spawned children.
- **PostgreSQL durability (`:5432`, `mypai_gateway`):** Prefixed RFC 9562 UUIDv7 IDs (`src/mypai/ids.py`: `IN-`, `AK-`, `AP-`, `AT-`, `CL-`, `WK-`, `EP-`, `PL-`, `TN-`) with `LISTEN request_resolved` wakeups.

---

## 2. Eight Role-Bound Tokens, `ROUTE_POLICIES` & Auth Boundaries

`RoleBearerAuthMiddleware` (`src/mypai/gateway/role_auth.py`) and `UiAuthManager` (`src/mypai/gateway/ui_auth.py`) enforce strict cryptographic identity boundaries before route handlers run:

- **Public:** `GET /health` only.
- **UI Session Cookie (`/ui*`, `/pulse/*`, `/dagu/*`):** PostgreSQL `principal_ui_sessions` (`HttpOnly; SameSite=Strict; Path=/`). **`POST /ui/login`** enforces in-memory brute-force backoff (`5` failures → `30s` HTTP `429`). Mutating UI routes require cookie + constant-time `X-CSRF-Token` + Same-Origin (`403` on mismatch). Cookie-only reads (`/pulse/*`, `/dagu/*`, `/ui/sessions/live/*`, `/ui/telemetry/*`, `/ui/pim*`, `/ui/biofeedback`) reject Bearer tokens (`401`).
- **8 Role-Bound Bearer Tokens (`principal_role_tokens`, `019_phase23_m0.sql`):** Enforces DB `CHECK` invariants `cloud_restricted = (token_id IN ('token:admin-cloud', 'token:peer-cloud', 'token:limited'))` and `principal_verified = (token_id = 'token:desktop-bridge')`:

  - **`token:admin`** (`47` tools, local-only) — full surface incl. 11 `pim_*` and `/v1/system/{upgrade,restart}`.
  - **`token:admin-cloud`** (`36` tools, `cloud_restricted=True`) — `antigravity-gui`; zero `pim_*`.
  - **`token:coordinator`** (`45` tools, local-only) — `session:principal-chat`; no `/v1/system/*`.
  - **`token:peer`** (`38` tools, local-only) — `session:lifeos-ops`, local workers; incl. 11 `pim_*`.
  - **`token:peer-cloud`** (`27` tools, `cloud_restricted=True`) — `session:agy-ops`, `headless-agy`, cloud Dagu workers; zero `pim_*`.
  - **`token:limited`** (`9` tools, `cloud_restricted=True`) — `AGY_EPHEMERAL=1`, `omp-call --ephemeral`; denied on `/v1/overview` and `/v1/workflows/*`.
  - **`token:dagu-internal`** (`31` tools) — `/internal/board/*`, wake routes, `POST /internal/privileged/run`.
  - **`token:desktop-bridge`** (`9` tools) — sole **`principal_verified=True`** Bearer identity.

- **Central Declarative `ROUTE_POLICIES` (`deny_cloud_restricted=True`):** Fails closed with HTTP `403` for `admin-cloud`, `peer-cloud`, and `limited` on `/v1/pim/*`, `/v1/chat/{turns,stream,starters}`, `/v1/voice-notes`, `/v1/biofeedback/{checkin,log}`, `/v1/presence/{dnd,routing}`, and `/v1/sessions/{name}/{start,stop,abort}` — plus row/handler-level blocking on `private_required` Board cards/plans, private session turns, bulk peer inbox history, private attachments (`GET /v1/attachments/{id}`), private media input roots (`inbox_dir`/`syncthing.inbox_dir`/`attachments_dir`), private attention/overview/validity-calibration records, `personal-*` DAG metadata, and `hotrun-omp-real-home`.
- **Single-Origin Proxies:**

  - **`/pulse/*` (`pulse_proxy.py`):** Cookie-only HTTP + WS + SSE reverse proxy to `127.0.0.1:31337` injecting `X-Pulse-Token`, rewriting `basePath: "/pulse"`.
  - **`/dagu/*` (`dagu_proxy.py`):** Cookie-only Principal debug backhatch to `127.0.0.1:22080/dagu/*` injecting Basic Auth server-side with strict **`Location` header confinement**.

---

## 3. Sole Gateway PIM Vault (`src/mypai/gateway/{pim_backend,pim}.py`)

`mypai-gateway` is the **single PIM runtime and secret vault** (removing `PIM_*_PASSWORD` completely from `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos`, and `pim-sync-local.yaml`):

- **Pure-Python backends (`pim_backend.py`):** `ImapBackend`, `CalDavBackend`, and `CardDavBackend` manage `~/agent-private/pim/state/latest.json` and Postgres metadata tables **`pim_audit_log`** and **`pim_cache_state`** (zero raw bodies/secrets stored in Postgres).
- **Strictly reversible/read-only:** Exposes sync, mail list/read, IMAP draft creation, folder move/flag, and CalDAV/CardDAV read/upsert. External SMTP send and permanent `EXPUNGE`/delete are **not wired** (deferred to M24's Sieve → Augment → Judge/Approval pipeline). All backend/route error messages are scrubbed before returning.
- **Thin client:** `src/mypai/cli/local_pim.py` (invoked via `mypai pim`) is strictly a thin Gateway HTTP client.

---

## 4. Modular UI Route Split & Unified `/ui/preferences`

The legacy 107 KB `routes/ui.py` monolith is split into 4 focused, cookie-only modules sharing `require_ui_cookie_same_origin()` and helpers (`caller_role`, `is_ephemeral_request`, `parse_limit_param`, `parse_since_param`) in `routes/common.py`:

- **`routes/ui_shell.py`** *(renamed from `ui_chat.py`)* — overview, attention, SSE event stream, actions.
- **`routes/ui_board.py`** — shares domain handlers directly with `routes/board.py`.
- **`routes/ui_sessions.py`** — `mypai-gateway` live endpoints, Dagu live parity, steer/abort.
- **`routes/ui_host.py`** — shares PIM/BioFeedback/Presence handlers with `routes/{pim,principal_io}.py` and serves **`GET/PATCH /ui/preferences`**.

**Unified `GET/PATCH /ui/preferences` (replacing retired `GET/POST /ui/chat/settings` and `color_scheme` alias):** Aggregates Gateway DB preferences (`friction_capture_enabled`, etc.) and host `DesktopBridgeClient` preferences (`theme`, `font_scale` with shared **`MAX_FONT_SCALE = 140`**, `focus_halo`, `console_mode`, `half_console_position`, `show_myinfo`, `bauchbinde_*`). On read, the host bridge is authoritative for host-owned keys; updates fan out over the `preferences` SSE topic.

---

## 5. Unified Live Visibility (`LiveCallRegistry` + `GatewayLlmRunner`)

- **`src/mypai/gateway/gateway_llm.py` (`GatewayLlmRunner`):** Singleton wrapper over `RouterClient` threaded into `decisions.py`, `chat.py`, `chat_memory.py`, `voice_notes.py`, `biofeedback.py`, and ingestion classifiers. Mints `CL-*` IDs, propagates `X-MyPAI-Call-Id`, writes **strictly numeric/metadata rows** to `principal_turn_telemetry` (`root_session_class = 'gateway'`).
- **`src/mypai/gateway/live_calls.py` (`LiveCallRegistry`):** RAM-only ring buffer with TTL eviction and recursive `_strip_ephemeral_trace_metadata()`, streaming scrubbed live traces (`tools[]`, `thinking`, `text_preview`, `tokens`) onto SSE (`GET /ui/sessions/live/gateway`, `GET /ui/sessions/live/call/{call_id}`, abort via `POST /ui/sessions/gateway/abort/{call_id}`).
- **Dagu live parity:** `TelemetryReporter` pushes throttled (`~500ms` / tool-boundary) live snapshots to **`POST /v1/telemetry/turns/{call_id}/live`** (skipping Postgres writes on ticks). `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` returns structured `active_calls[]` + linked `CL-*` Call-Trees + `local-router` requests alongside scrubbed step stdout/stderr logs.

---

## 6. Unified Chat, 20 Slash Commands, Signal Choreography & 6-Channel Audio

- **20 canonical slash commands (`src/mypai/gateway/slash_commands.py`, `GET /{v1,ui}/chat/commands`):** `/help`, `/status` (`/update`), **`/wish`** (now creates `non_private` Work Board `ideas` **`WK-*`** cards; parallel `FB-*` queue retired), `/hotkeys` (`/keys`), `/bio`, `/mode` (`/dnd`), `/new`, `/close`, `/abort` (`/stop`), `/queue`, `/friction`, `/approvals`, `/ok` (`/approve`), `/no` (`/deny`), `/askme`, `/board`, `/ps`, `/steer`, `/run` (`/workflow`, `/workflows`), `/system`.
- **Zero-Wait Signal Ladder:** `0ms` `✓✓` + typing → `3.0s` minimal `⏳` → `8.0s` `⏳ Thinking…` → tool edits (`>=2.0s` throttle) → steer `👀` → in-place `(edited)` final reply (`SIGNAL_EDIT_MAX_CHARS = 3500`) + quiet `noUrgent` pending-decisions micro-notice. Priority-0 `xxx` / `/stop` aborts immediately. Durable `principal_signal_ux_state` persists `stepper | deny_note | edit_window | pending_notice`.
- **Instant Drop Watcher (`src/mypai/ingest/watcher.py`):** Absorbs and deletes legacy `gateway/channels/syncthing.py`. Watches **strictly** instant drop roots (`~/device/*/audionotes` + `~/device/inbox`) with settle-down debounce (`3–5s`, ignoring `.syncthing.*.tmp`/`*.part`/`*.tmp`), feeding `signal-ingest-ledger.db` (`0600` WAL). Bulk/archive roots run exclusively via scheduled Dagu `mypai ingest scan`.
- **6-Channel `AudioIntentRouter` (`src/mypai/gateway/voice_notes.py`):** 3-stage pipeline (0-LLM fast-path → `GatewayLlmRunner` + `llguidance` multi-intent JSON → declarative `CHANNEL_POLICY`) reading `storage.yml` audionote roots dynamically via `_effective_audio_roots()`. Ch. 4 (`device_audionotes`) sets `quiet_ledger_only=True` (structurally blocking per-item `Bauchbinde`/Signal spam); Ch. 5 wired in `inbound.py`; Ch. 2 fires `Bauchbinde` confirm via `desktop_bridge.show_banner(...)`.
- **`0`-LLM BioFeedback SSOT (`src/mypai/gateway/biofeedback.py`):** Sole schema & writer SSOT for `$LIFEOS_CWD/USER/STATE/body.jsonl` serving all 43 canonical WellTrack body-part labels directly to WebUI (`src/webui/src/lib/biofeedback.ts` aligned). `BioFeedback.ts:commitCheckinAnswers()` routes through `POST /v1/biofeedback/log`.

---

## 7. Formal Session Lifecycle, `DecisionEngine` & `HitlBridge`

- **Named RPC sessions (`config/gateway.yml`):** `session:principal-chat` (`token:coordinator`, `standby` `0 MiB`), `session:lifeos-ops` (`token:peer`, caller-switch / `>32k` auto-reset), and `session:agy-ops` (`RemoteSocketSession` → `mypai-agy-ops.service`, `token:peer-cloud`, zero `mounts.private`).
- **Two-Stage `SessionStallWatchdog`:** Zero-LLM probes followed by actionable alerts (`[Live View] [Steer] [Abort]`).
- **Zero-polling internal wake routes:** `POST /internal/workflows/hitl/wake` and `POST /internal/board/wake` triggered via `mypai workflow wake` (`base.yaml` exports `PRINCIPAL_GATEWAY_URL` once; zero raw HTTP calls in DAGs).
- **`DecisionEngine` (`src/mypai/gateway/decisions.py`):** Hard Python floor prevents `risk_level == "high"` from running in `delegate` mode. `kind: "dagu_hitl"` is renamed cleanly to **`workflow_human_gate`** (`019_phase23_m0.sql`). `review-judge` (`direct_llm`, `max_tokens: 8192`) uses `GatewayLlmRunner`; `policy-judge` (`tool_agent`, `--no-tools --tools read,grep,glob`, `60 s` SLA, `os.killpg` cleanup) remains strictly read-only.

---

## 8. Auto-Decision Work Board (`Verify → Merge → Rewind`) & `WorkRedact`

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

- **Shared `/v1` ↔ `/ui` handlers** across `routes/board.py` and `routes/ui_board.py`.
- **`Verify Still Applicable` (`verify-applicable`, `verify-all`), `Replan Fresh`/`Extend` (`replan`), `Merge` (`swap`), and synchronous `_cleanup_card_resources()`** remove worktrees, `board/<id>` branches, work dirs, and `principal_message_refs` inline.
- **`work_redact.py`** scrubs PII/secrets/private paths on non-private/hybrid cards; `private_required` cards are DB-locked to local lane and filtered/denied (`403`) for `cloud_restricted` callers.
- **Measured-keep verify discipline:** `VERIFY_STOP_REASONS` (`plateau | target | budget | abort | reviewed`).

---

## 9. HTTP, SSE & WebSocket API Reference (`http://127.0.0.1:22085`)

### Auth, Proxies, UI, Preferences, Live Visibility, Telemetry, PIM & BioFeedback

| Method & Path | Auth | Behavior |
| :--- | :---: | :--- |
| `GET /health` | None | `{ok, db, channel, sse_connected, chat_state}` |
| `GET/POST /ui/login` · `POST /ui/logout` · `GET /ui/session` | Mixed | Password/ticket login (`5` failures → `30s` `429`), CSRF & logout |
| `GET /ui/overview` · `GET /ui/events` | UI Cookie | Snapshot + SSE (incl. `preferences` & `live_calls` topics) |
| `GET/PATCH /ui/preferences` | UI Cookie (+CSRF) | Unified Gateway + host `DesktopBridgeClient` prefs facade (`MAX_FONT_SCALE = 140`; replaces retired `/ui/chat/settings`) |
| `ANY /pulse/{path:path}` · `ANY /dagu/{path:path}` | UI Cookie | Cookie-only proxies (`401` on Bearer; Dagu `Location` confinement) |
| `GET /v1/pim/{summary,status,mail,mail/{id},calendar,contacts}` · `POST /v1/pim/{sync,mail/drafts,mail/{id}/move,mail/{id}/flag,calendar/events,contacts}` | Local Bearer | Sole PIM vault (`403` for `cloud_restricted`; reversible/read-only) |
| `GET /ui/pim` · `GET /ui/pim/summary` · `GET /ui/biofeedback` | UI Cookie | Cookie-only snapshots (`401` on Bearer) |
| `POST /{v1,ui}/biofeedback/{log,checkin}` | Local Bearer / Cookie+CSRF | `0`-LLM `body.jsonl` log & check-in (`403` for `cloud_restricted`) |
| `POST /v1/telemetry/turns/{call_id}/live` | Role Bearer | Throttled RAM-only live trace push into `LiveCallRegistry` |
| `GET /ui/sessions/live/{rpc,dagu,gateway,call}/*` | UI Cookie | Live view incl. `mypai-gateway` & Dagu parity (`401` on Bearer) |
| `POST /ui/sessions/{steer,abort}` · `POST /ui/sessions/gateway/abort/{call_id}` · `POST /ui/host/media` | UI Cookie + CSRF + Origin | Steer/abort (`mypai-gateway` + sessions) & MPRIS+ control |
| `GET /{v1,ui}/telemetry/{tree/{call_id},roi}` · `GET /ui/telemetry/{summary,weekly}` | Bearer / UI Cookie | Call-Tree, Hook/Guard ROI, 24h/7d/30d & 104-week ISO-week rollups (`routes/telemetry.py`) |
| `WS /ui/voice/realtime` | UI Cookie + Origin | Proxy to `ws://127.0.0.1:21080/v1/realtime` |

### Control Plane, Chat, Principal I/O, Board, Privileged & System Ops

| Method & Path | Auth | Behavior |
| :--- | :---: | :--- |
| `GET /v1/mcp/capabilities` | Role Bearer | Server-computed 8-token tool surface (`47`/`45`/`38`/`36`/`31`/`27`/`9`) |
| `GET/POST /v1/peers/*` | Role Bearer | Gateway-owned `daemon.sock` mesh (bulk inbox redacted for cloud) |
| `POST /v1/workflows/{read,change,execute,watch}` | Role Bearer | Dagu proxy blocking `lifeos=true`, private paths, `mypai pim`/`lifeos`, & `personal-*` DAGs for cloud |
| `GET /v1/media/models` · `POST /v1/media/{stt,tts,embedding,image,extract-document,desktop-sound,desktop-banner,mpris}` | Role Bearer | Local media, `xberg`, audio, `Bauchbinde` & MPRIS+ |
| `GET /{v1,ui}/chat/commands` · `GET/POST /{v1,ui}/chat/turns` · `POST /v1/chat/starters` · `POST /v1/voice-notes` | Local Bearer / Cookie+CSRF | 20 slash commands, chat & multi-intent audio (`403` for `cloud_restricted`) |
| `POST /v1/approvals/{id}/resolve` · `/v1/asks/{id}/answer` · `/v1/presence/{desktop,mobile}` · `/v1/desktop/dismissed` · `/v1/ui/tickets` | `token:desktop-bridge` | Sole `principal_verified=True` Bearer endpoints |
| `POST /{v1,ui}/board/*` | Role Bearer / UI Cookie | Shared Work Board handlers (cloud filtered/denied on `private_required`) |
| `POST /internal/board/cards/{id}/{authorize-stage,stage-complete}` · `POST /internal/{workflows/hitl,board}/wake` | `token:dagu-internal` / `token:desktop-bridge` | Proof-of-Dispatch & zero-polling wakes |
| `POST /{v1,internal}/privileged/run` | Role Bearer / `token:dagu-internal` | `PRIVILEGED_PROFILES` (`hotrun-omp-real-home` blocked for cloud) + TOCTOU + `HIGH-RISK` |
| `POST /v1/system/{restart,upgrade}` | `token:admin` / `token:admin-cloud` | Preflight + SHA-256 digest + `HIGH-RISK` approval |

---

## 10. PostgreSQL Schema (`001`–`019`)

- **`001`–`018`:** Core dedup, `principal_approvals`, `principal_asks`, `principal_informs`, `principal_attachments`, `principal_message_refs`, `principal_chat_turns`, `principal_chat_summaries` (`pgvector` + `pgroonga`), `principal_gateway_events`, `principal_ui_sessions`, `principal_turn_telemetry` (`CL-` PK, recursive Call-Tree indexes, `root_session_class`), `board_{cards,evidence_packs,events}`, `validity_calibration`, `decision_audit`, `principal_role_tokens`, `principal_weekly_{telemetry,activity}_rollups`, and `principal_signal_ux_state`.
- **`019_phase23_m0.sql`:**

  - Migrates `principal_chat_turns.source_channel` (`'gnome-webview'` → `'console'`) and renames `principal_weekly_activity_rollups.chat_turns_gnome_webview` → `chat_turns_console`.
  - Migrates `decision_audit.kind` (`'dagu_hitl'` → `'workflow_human_gate'`).
  - Extends `principal_role_tokens` to **8 tokens** (`token:admin-cloud`, `token:peer-cloud`) with `cloud_restricted BOOLEAN` `CHECK` invariant (`cloud_restricted = (token_id IN ('token:admin-cloud', 'token:peer-cloud', 'token:limited'))`).
  - Adds `root_session_class = 'gateway'` to `principal_turn_telemetry`.
  - Adds sole Gateway PIM vault metadata tables **`pim_audit_log`** and **`pim_cache_state`** (zero raw bodies/secrets).
