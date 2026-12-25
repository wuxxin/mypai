# Principal Gateway & Work Board (`mypai-gateway`, `:22085`)

`mypai-gateway` (`127.0.0.1:22085`, `bin/mypai-gateway`) is the deterministic, fail-closed, channel-agnostic I/O hub between the principal and MyPAI (`omp`, `agy`, `lifeos`, Pulse, Dagu). It also owns **Turn Telemetry**, **SSOT Pricing valuation**, **Principal Steering**, **`DecisionEngine`**, **`HitlBridge`**, **PIM & `(Bio)-Feedback` read projections**, and the **Work Board** orchestrator.

---

## 1. Architecture & Request Flow

Every inbound event passes through deterministic zero-LLM fast paths first. Only explicit plain chat or policy-delegated judge decisions wake a model.

```mermaid
flowchart LR
    IN["Inbound (Signal · WebUI · TTY · /v1)"]
    CMD["Slash Commands & Fast Paths (0 LLM)"]
    PR["Presence & 4-Mode Router"]
    DEC["DecisionEngine (review · policy)"]
    Q["Attention Queue & Desktop/Signal"]
    CHAT["Named Sessions (principal-chat · lifeos-ops)"]
    BRD["Work Board Dispatcher (8 stage DAGs)"]
    PG[("PostgreSQL 18 (001–016)")]

    IN --> CMD
    CMD --> PR
    CMD --> CHAT
    CMD --> BRD
    PR <--> DEC
    PR --> Q
    DEC --> PG
    CHAT --> PG
    BRD --> PG
```

- **Canonical runtime config (`config/gateway.yml`):** Deployed to `~/.config/mypai/gateway.yml` and passed via `--config`. Fails closed if missing or invalid (zero repo-path lookups).
- **Secrets (`%t/sandbox-ctl/mypai.env`):** `PRINCIPAL_GATEWAY_TOKEN`, `PRINCIPAL_GATEWAY_UI_PASSWORD` (strictly in `services.mypai-gateway.secrets`, never agent sandboxes), `SIGNAL_OWNER_UUID`, and `DAGU_AUTH_BASIC_PASSWORD`. `GH_TOKEN` and `HF_TOKEN` are stripped from the gateway environment.
- **PostgreSQL durability (`:5432`, `mypai_gateway`):** Prefixed RFC 9562 UUIDv7 IDs (`IN-`, `AK-`, `AP-`, `AT-`, `CL-`, `WK-`, `EP-`, `PL-`, `TN-`) with trailing-4-hex fail-closed short handles and `LISTEN request_resolved` wakeups.

---

## 2. Authentication Boundaries & Input Hardening

`BearerAuthMiddleware` (`src/mypai/gateway/api.py`) and `UiAuthManager` (`src/mypai/gateway/ui_auth.py`) enforce four strict boundaries (failing closed with `503` if server-side credentials are unset, `401` on missing auth, `403` on token/CSRF/Origin mismatch):

- **Public:** `GET /health` only.
- **UI Session Cookie (`/ui*`, `/dagu*`):** Authenticates the human principal against `PRINCIPAL_GATEWAY_UI_PASSWORD` via PostgreSQL `principal_ui_sessions` (`mypai_ui_session`, `HttpOnly; SameSite=Strict; Path=/`). Mutating UI routes (including `POST /ui/sessions/steer` and `POST /ui/biofeedback/checkin`) require cookie + constant-time `X-CSRF-Token` + Same-Origin checks (`403` on failure) and log to `principal_gateway_events`. Cookie-only read-only routes (`/ui/sessions/live/*`, `/ui/telemetry/summary`, `/ui/telemetry/turns/{call_id}/requests`, `/ui/pim`, `/ui/biofeedback`) reject Bearer tokens (`401`) and cross-origin requests (`403`).
- **Gateway Bearer (`PRINCIPAL_GATEWAY_TOKEN`):** Protects `/v1/*` and `/internal/board/*`. Internal board routes additionally verify transactional Postgres Proof-of-Dispatch (`stage_routes[stage].lane`, `active_dagu_run_id`, stage status, stage token).
- **Desktop-Bridge `callback.token` ONLY:** Atomic `0600` file next to `desktop-bridge.sock`. Restricts 6 callback routes (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/desktop`, `/v1/presence/mobile`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) strictly to `mypai-desktop-bridge` (`403` to `PRINCIPAL_GATEWAY_TOKEN`, `401` if unauthenticated).
- **Containment invariants:** Reserved metadata stripping (`system_op`, `delegation_verdict`, `form_answers`, `desktop_answers`, `approver`); `callback_url` allowlist (`dagu://` or loopback `http://`); plan preview (`GET /v1/approvals/{id}/plan`) reads only the registered `plan_file_path` after `realpath()` verification inside allowed roots; attachment and `artifact_dir` / `diff.html` symlink escapes fail with `400`/`403`.

---

## 3. Unified Slash Commands & Session Steering

### Single Registry (`src/mypai/gateway/slash_commands.py`)

One canonical registry (`SLASH_COMMANDS`, exposed at `GET /v1/chat/commands` and `GET /ui/chat/commands`) powers Signal (`inbound.py`), WebUI `#/chat` (`POST /ui/chat/turns` with `/` autocomplete popover and inline command cards), and streaming TTY `bin/principal-chat` (`POST /v1/chat/turns` with `/` tab-completion). No command uses `shell=True`; `/system upgrade|restart` stays strictly `HIGH-RISK` approval-gated across every surface.

| Command | Aliases | Category | Behavior |
| :--- | :--- | :--- | :--- |
| `/help [cmd]` | — | `general` | Categorized overview or single-command usage |
| `/status` | — | `general` | Live Gateway, inference, routing, and session status ribbon |
| `/mode [auto\|desktop\|mobile\|dnd [dur]]` | `/dnd` | `routing` | View or switch 4-mode routing (e.g. `/dnd 30m`) |
| `/new` | — | `session` | Close active session cleanly and prepare a fresh `principal-chat` |
| `/close` | — | `session` | Summarize (`tiny`) and close `principal-chat` back to idle (`0 MiB`) |
| `/abort` | `/stop` | `session` | Abort currently running `principal-chat` turn |
| `/queue <msg>` | — | `session` | Queue `follow_up` after active `principal-chat` turn |
| `/approvals` | — | `decisions` | List open Principal approval requests |
| `/ok <id> [note]` | `/approve` | `decisions` | Approve pending request by short handle or `AP-` ID |
| `/no <id> [note]` | `/deny` | `decisions` | Deny pending request by short handle or `AP-` ID |
| `/board [list\|add\|promote\|ok\|ship\|changes\|merge\|park\|resume ...]` | — | `board` | Inspect or transition Work Board cards |
| `/ps` | — | `agents` | List live gateway sessions, `omp` mesh peers, and running workflows |
| `/steer <target> <msg>` | — | `agents` | Live steer/follow-up into `session:<name>`, `pid:<N>`, or `self` (audit-logged) |
| `/run [dag] [args]` | `/workflow`, `/workflows` | `workflows` | List Dagu workflows or trigger a run |
| `/system [upgrade [target]\|restart <unit>]` | — | `system` | Request `HIGH-RISK` approval-gated host upgrade or restart |

### Explicit Session Steering (`POST /ui/sessions/steer` vs. Read-Only Live Traces)

- **Strict read-only live traces:** `GET /ui/sessions/live/rpc/{session_name}` and `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` stay 100% read-only (`read_only: true`, zero send/abort/retry controls, `401` on Bearer, `403` cross-origin).
- **Explicit row-level steering:** `POST /ui/sessions/steer` (UI cookie + `X-CSRF-Token` + Same-Origin; `401` on Bearer) shares `dispatch_session_steer()` with `/steer`. It accepts `{"target": "session:<name>|pid:<N>", "message": "...", "mode": "steer"|"follow_up"}` (`<= 4000` chars), rejects `self` alias on the UI route (`allow_self_alias=False`), rejects `agy:*` / `pulse` / unknown targets (`400`/`404`), and records an audit event in `principal_gateway_events`.

---

## 4. Inbound Signal Ladder & Attention Routing

Allowlisted, deduplicated inbound Signal events flow through `InboundRouter.handle_event()` in strict priority order:

1. **Emoji reaction (`👍`/`✅` or `👎`/`❌`)** — `0 ms`, resolves pending approval or board inform.
2. **Native poll vote (`pollVote`)** — `0 ms`, records answer in `principal_asks`.
3. **Swipe-reply on pending approval** — `0 ms`, leading `y/yes/ja/ok/approve` or `n/no/nein/deny` resolves with trailing note.
4. **Slash command (`/...`)** — `0 ms`, dispatched through unified `slash_commands.py`.
5. **Bare single-approval shortcut** — `0 ms`, `y/yes/ja` or `n/no/nein` for single `normal`-risk approval (`<= 300 s`).
6. **Voice note (`audio/*`)** — `0 ms`, transcribes via `local-router` `:21080/v1/audio/transcriptions` and re-enters router.
7. **Attachment-only (`5 s` grace)** — bundles with follow-up text; standalone `image/*` routes inline vision (`👀`); non-images reply saved.
8. **Normal chat (`2.5 s` / `8 s` coalescer)** — `steer` if busy (`/queue` sends `follow_up`), else dispatches one `ChatTurnInput`.

### Urgency × Channel Matrix & 4-Mode Presence Routing

| Urgency | Desktop Active & `!DND` & `!in_meeting` | Desktop Away / DND / Meeting, Signal `!silent` | Both Unavailable / DND / Silent |
| :--- | :--- | :--- | :--- |
| **`low`** | Quiet Attention Queue + tray badge | Quiet Attention Queue + tray badge | Quiet Attention Queue + tray badge |
| **`normal`** | Single active channel (`desktop`, or `messenger` if `mobile`/sticky) | Signal (or `in_meeting_deferred` if active meeting) | Quiet Attention Queue (no later auto-flush) |
| **`urgent`** | `cc_both` (Desktop banner + Signal; muted if in phone call) | Signal (bypasses silent hours when configured) | Bypass silent hours if `high_risk_bypass_silent_hours: true` |

Explicit `routing_mode` (`auto | desktop | mobile | dnd`) persists in `principal_gateway_state` and syncs across WebUI header, GNOME SNI tray radio menu, GTK4 `mypai-attention`, and `/mode` via `POST /{v1,ui}/presence/routing`. When `pim.in_meeting_quiet_presence: true` and an active calendar event is present, `normal` alerts defer quietly (`in_meeting_deferred`); upcoming events emit a reminder `15` minutes before start (`pim.reminder_lead_minutes`).

---

## 5. `DecisionEngine`, `HitlBridge` & Named Sessions

### Unified `DecisionEngine` (`src/mypai/gateway/decisions.py`)

Configured under `decisions:` in `config/gateway.yml`. Routes `approval`, `ask`, `dagu_hitl`, and `board_triage` through one verdict schema (`approve | revise | deny | escalate_human | escalate_high_risk`) logged to `decision_audit`:

- **Hard Python floor:** `risk_level == "high"` (including `/v1/system/{upgrade,restart}`, secret ops, destructive mutations, privacy downgrades) can **never** run in `delegate` mode.
- **Fail-closed defaults:** Any LLM error, timeout, invalid JSON, non-high confidence (`require_high_confidence: true`), or `ask` without a cited rule escalates to `escalate_human`.
- **Two judge profiles:** `review-judge` (`direct_llm`, logical model `chat`, `reasoning_effort: medium`, `90 s` timeout, `0` tools) and `policy-judge` (`tool_agent`, `omp-call --local --lifeos --ephemeral --tools read,grep,glob`, `30 s` timeout).
- **Default policy modes:** `session:lifeos-ops` `low`/`normal` → `delegate` (`policy-judge`); Work Board `plan_review`/`ship_review` `low` → `delegate` (`review-judge`), `normal`/`high` → `advisory`; `terminal_escalate` `low`/`normal` → `delegate` only while `afk`/`dnd`, else `human_only`; general `dagu_hitl` → `advisory`.

### General Dagu `HitlBridge` (`src/mypai/gateway/hitl_bridge.py`)

Polls Dagu every `10 s` (`board.hitl_poll_seconds`) for `waiting` `action: human.task` and `approval` steps (e.g. `hitl-smoke.yaml`). Evaluates via `DecisionEngine` first; passing `delegate` verdicts resolve directly via Dagu REST with optimistic `expectedIteration` checks; otherwise surfaces in the Attention Queue and Signal.

### Named RPC Sessions (`principal-chat` & `lifeos-ops`)

- **`session:principal-chat`:** `kind: chat`, `start: on_demand`, `unload_on_idle: 3600`, `peers_role: coordinator`, `bin: lifeos`, overlay `principal-chat.yml`, preamble `prompts/principal-chat.md`. `120 s` target / `300 s` hard turn timeout, `16_384` thinking-char display cap, warm idle summary via `chat.summary_model: tiny`, hybrid `pgvector` + `pgroonga` RRF recall, and `0 MiB` RAM when idle.
- **`session:lifeos-ops`:** `kind: agent`, `start: on_demand`, `unload_on_idle: 1800`, `peers_role: peer`, `bin: lifeos`, `cwd: $LIFEOS_CWD`, preamble `prompts/lifeos-ops.md`. Warm local privacy airlock for cloud-delegated PIM/LifeOS tasks (`<120 s`).
- **Async `TN-` turns & `[peer:<caller>]`:** `POST /v1/sessions/{name}/send` allocates `TN-<uuidv7>`. If `wait_reply=true` times out while generating, Gateway returns HTTP `202` (`status: "running"`, `partial_text`) without wedging RPC state. Peer callers are prepended with `[peer:<caller>]` server-side.
- **Parentage propagation:** `BaseRpcSession` exports `MYPAI_PARENT_CALL_ID` (`CL-*`) and `MYPAI_CALL_TITLE` into `OmpRpcProcess` so child LifeOS hooks appear nested under their parent session turn in `#/sessions`.

---

## 6. Turn Telemetry, Bucket Normalization & SSOT Pricing

`principal_turn_telemetry` (`009` + `016`) is the single durable turn store across managed RPC sessions and stateless CLIs (`llm-call`, `local-media`, `omp-call`, `agy-call`, `agy-telemetry-hook`, `claude-shim`, `codex-shim`).

- **SSOT pricing (`config/pricing.yml` + `src/mypai/pricing.py`):** Mounted read-only in both `mypai-gateway` and `local-router` (no hardcoded `PRICING_REGISTRY`). `GET /ui/telemetry/summary?range=24h|7d|30d` (cookie + same-origin, `401` on Bearer) computes read-time `api_equiv_usd` alongside actual metered `cost_usd` (`$0.00` for local inference & `agy` plan) and returns `pricing_meta: { updated_at, stale, stale_after_days, unmapped_models[] }`.
- **Bucket normalization & `(unreported)`:** Strips `llama.cpp/` prefixes (`llama.cpp/chat` → `chat`), collapses ephemeral `<pid>/omp` / `<pid>/claude-shim` hook leaves into stable `hook:<HookName>` buckets, and labels historical rows lacking a model as **`(unreported)`** (excluded from `unmapped_models[]`).
- **Monthly drift check (`pricing-check.yaml`):** Runs `python3 -m mypai.pricing check --fetch --report-gateway` monthly on `cron-local`. Never auto-overwrites `config/pricing.yml` — files an idempotent `non_private` Work Board `ideas` card with the proposed diff on drift or `>90d` staleness.
- **Retention & reaping:** Stale `running` rows older than `15m` (`900 s`) are reaped to `cancelled`; expired rows (`telemetry.retention_days: 30` default in `config/gateway.yml`) prune hourly.

---

## 7. Principal Work Board & 6-Class Failure Router

Postgres + Gateway (`BoardDispatcher` + `BoardService`) is the single Work Board orchestrator across 8 stage DAGs (`intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial`).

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

*(Intermediate statuses `approved_to_ship`, `shipping`, and `parked` [`someday | blocked | paused-in-review`] sit cleanly around `review → done` and WIP slots.)*

- **Hybrid `privacy_scope` & dual storage roots:**

  - `private_required`: DB constraint `chk_private_local_only` locks all 5 stages to `LOCAL / lifeos-local`. Artifacts live in `$LIFEOS_CWD/WORK/<card_id>/` (kernel-unmounted in cloud containers).
  - `non_private`: Default `intake=LOCAL`, `plan/build/verify=CLOUD/agy`, `ship=LOCAL`. Artifacts live in `~/.local/state/mypai/work/<card_id>/`. Downgrading `private_required → non_private` requires `actor="principal"` + `confirm_downgrade=true`.
- **Revisions (`request-changes`):** Supported on `needs_plan_approval`, `planned`, and `review` with `kind: adjust | extend | replan`.
- **Same-lane merge (`merge`):** Atomic merge on matching non-active lane (`ideas`, `blocked`, `someday`) with `active_dagu_run_id IS NULL`. Returns `409` on `private_required → non_private`.
- **6-class deterministic failure router (`error_class`):**

| `error_class` | Action | Budget & Alert |
| :--- | :--- | :--- |
| `verify_error` | Rewind to `building` with `lifeos-review-prove.txt` excerpt | `max_attempts: 3`; quiet until terminal `blocked` |
| `infra_unavailable` | Exponential backoff (`60s → 180s → 600s`) and requeue (`agy-call --probe` fast-fail) | `infra_retry_max: 3`; quiet until terminal `blocked` |
| `build_error` / `timeout` | Retry stage up to `max_attempts` (`3`) with captured stderr | Quiet until terminal `blocked` |
| `policy_violation` | Park `blocked` immediately (`0` retries) | Single `normal` inform |
| `unknown` | Bounded `board_triage` or retry/park `blocked` | Single `normal` inform on terminal `blocked` |

- **Dogfooding UI (`#/board`):** Search/ID filter, sort selector, privacy-scope filter, whole-header click-to-collapse, inline quick actions (`Promote`, `Approve Plan`, `Ship`, `Park`), and backlog `↑`/`↓` reorder (`POST /ui/board/reorder`).

---

## 8. HTTP, SSE & WebSocket API Reference (`http://127.0.0.1:22085`)

### Auth, UI, Telemetry, Live Trace, PIM & `(Bio)-Feedback`

| Method & Path | Auth | Behavior |
| :--- | :---: | :--- |
| `GET /health` | None | `{ok, db, channel, sse_connected, chat_state}` (`200` / `503`) |
| `GET /ui` · `/ui/app/*` · `/ui/assets/*` | UI Cookie | Svelte 5 SPA under strict CSP (`script-src 'self'`) |
| `GET /ui/login` · `POST /ui/login` · `GET /ui/auth` · `POST /ui/logout` | Mixed | Password/ticket login (`principal_ui_sessions`), CSRF-gated logout |
| `GET /ui/session` | UI Cookie | `{ok, username, csrf_token, auth_method, expires_at}` |
| `GET /ui/overview` | UI Cookie | Snapshot incl. unified `turns`, `finished_agents`, `active_runs` |
| `GET /ui/events` | UI Cookie | Zero-polling SSE (`approvals`, `asks`, `informs`, `chat`, `session_live`, `sessions`, `telemetry`, `board`, `presence`, `inference`, `events`) |
| `GET /ui/pim` | UI Cookie | Read-only Agenda & Inbox (`degraded`, `error_sources`, `in_meeting`; `401` on Bearer) |
| `GET /ui/biofeedback` · `POST /ui/biofeedback/checkin` | UI Cookie (+CSRF on POST) | Read-only Mind + Body snapshot (`401` on Bearer) & async `BioFeedback.ts checkin` (`202`) |
| `GET /ui/telemetry/summary` | UI Cookie + Origin | `range=24h\|7d\|30d`; `api_equiv_usd`, `cost_usd`, `pricing_meta`, `(unreported)` (`401` on Bearer) |
| `GET /ui/telemetry/turns/{call_id}/requests` | UI Cookie + Origin | Read-only proxy to `local-router` `/v1/usage/requests` (`401` on Bearer) |
| `GET /ui/sessions/live/rpc/{session_name}` | UI Cookie + Origin | Strictly read-only bounded RPC trace (`read_only: true`, `401` on Bearer) |
| `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` | UI Cookie + Origin | Strictly read-only Dagu run status/log tail (`read_only: true`, `401` on Bearer) |
| `POST /ui/sessions/steer` | UI Cookie + CSRF + Origin | Explicit steering into live `session:*` / `omp` `pid:*` (`401` on Bearer) |
| `POST /ui/capture` · `POST /ui/devices/{id}/action` | UI Cookie + CSRF + Origin | Portal screenshot capture (`AT-`) & GSConnect quick actions |
| `ANY /dagu/{path:path}` | UI Cookie (+ Origin on writes) | Reverse proxy to `127.0.0.1:22080/dagu/*` with server-side Basic Auth |
| `WS /ui/voice/realtime` | UI Cookie + Origin | Authenticated proxy to `ws://127.0.0.1:21080/v1/realtime` |

### Chat, Commands, Principal I/O, Presence, Sessions, Board & System Ops

| Method & Path | Auth | Behavior |
| :--- | :---: | :--- |
| `GET /v1/chat/commands` · `GET /ui/chat/commands` | Bearer / UI Cookie | Canonical `SLASH_COMMANDS` JSON for autocomplete & TTY tab-completion |
| `GET/POST /v1/chat/turns` · `GET/POST /ui/chat/turns` | Bearer / UI Cookie (+CSRF) | Durable timeline & turn/slash dispatch |
| `GET /v1/chat/stream` | Bearer | SSE `"chat"` stream for `principal-chat` (`chat_delta`, `chat_thinking_delta`, `chat_tool_status`, `chat_turn_done`) |
| `POST /ui/chat/attachments` · `GET /ui/attachments/{id}` | UI Cookie (+CSRF) | Upload/serve sandboxed attachments (`AT-<uuidv7>`) |
| `GET /v1/attention` · `POST /ui/actions` | Bearer / Cookie (+CSRF) | Unified Attention Queue & UI mutation dispatch |
| `GET/POST /v1/informs` · `/v1/informs/{id}/{read,react}` | Bearer (`callback.token` on read/react) | Unified informs (`IN-`), tiers, urgency, TTS `voice_text`, attachments |
| `GET/POST /v1/approvals` · `/v1/approvals/{id}/plan` | Bearer (Cookie ok on `/plan`) | Single-TTL approvals (`AP-`), registered `plan_file_path` preview |
| `POST /v1/approvals/{id}/resolve` | **Bridge `callback.token`** | Resolve pending approval (`403` to Bearer) |
| `GET/POST /v1/asks` · `DELETE /v1/asks/{id}` | Bearer | Structured/free-text asks (`AK-`) |
| `POST /v1/asks/{id}/answer` | **Bridge `callback.token`** | Answer pending ask (`403` to Bearer) |
| `GET /v1/presence` · `POST /{v1,ui}/presence/{routing,dnd}` | Bearer / Cookie (+CSRF) | 4-mode routing override (`auto\|desktop\|mobile\|dnd`) |
| `POST /v1/presence/{desktop,mobile}` · `/v1/desktop/dismissed` · `/v1/ui/tickets` | **Bridge `callback.token`** | Event-driven presence, banner dismissal, 30 s launch tickets (`403` to Bearer) |
| `GET /v1/pim/summary` | Bearer | Strictly non-PII counts/booleans (`degraded`, `in_meeting`, `unread_count`) |
| `GET /v1/sessions` · `POST /v1/sessions/{name}/{start,stop,send,abort}` · `GET .../turns` | Bearer | Named RPC session lifecycle & tracked `TN-` turns (`202` on active timeout) |
| `GET/POST /v1/telemetry/turns` | Bearer | Monotonic `CL-` upsert & query |
| `GET/POST /v1/board/cards` · `GET/PATCH/DELETE .../cards/{id}` · `POST /v1/board/reorder` | Bearer (parity at `/ui/board/*`) | Work Board CRUD & backlog reorder |
| `POST /v1/board/cards/{id}/{promote,approve-plan,ship,request-changes,replan,park,resume,privacy-scope,merge}` | Bearer (parity at `/ui/board/*`) | Work Board transitions |
| `GET /v1/board/cards/{id}/{plan,artifacts,run,evidence,events}` · `.../diff.html` | Bearer (parity at `/ui/board/*`) | Read-only plan, artifact, run log, Evidence Pack & `Diff2HtmlUI` views |
| `POST /internal/board/cards/{id}/{authorize-stage,stage-complete}` | Bearer + Proof-of-Dispatch | Stage DAG authorization & 6-class completion router |
| `GET /v1/{mypai,proc,inference-host,devices}` | Bearer | Read-only `mypai-desktop-bridge` host inspection proxies |
| `POST /v1/system/{restart,upgrade}` | Bearer + `admin` | Isolated preflight + SHA-256 digest + `HIGH-RISK` approval (`202`) |

---

## 9. PostgreSQL Schema (`001`–`016`)

`GatewayDatabase` applies migrations `001`–`016` idempotently (`schema_migrations`):

- **`001`–`004`:** Core dedup, `principal_approvals`, `principal_chat_turns`, `principal_chat_summaries` (`vector(1024)` HNSW + `pgroonga`), `principal_gateway_events`.
- **`005`–`007`:** `principal_asks` (with `ui_surface` JSONB), `session_id`/`session_title`, `principal_ui_sessions`.
- **`008_phase8_unified_io.sql`:** `principal_informs`, `principal_attachments`, `principal_message_refs`, `principal_gateway_state`, `source_channel`.
- **`009_phase9_turn_telemetry.sql`:** `principal_turn_telemetry` (`CL-` PK, `parent_call_id`, tokens, `duration_ms`, TTL).
- **`010`–`013`:** `board_cards`, `board_evidence_packs`, `board_events`, `urgency`, `privacy_scope`, `stage_routes` (`chk_private_local_only`), `validity_json`, `validity_calibration` outcomes.
- **`014`–`016`:** `mood_reviews` created (`014`) and dropped cleanly (`016`); `015` adds board reliability/HITL/merge columns, `workflow_failure_cooldowns`, and `decision_audit`; `016` adds `title`, `harness_call`, `session_size_bytes`, `cost_usd`, and `resolved_model` to `principal_turn_telemetry`.

---

## 10. Verified GNOME Shell 51.1 & Signal Formatting

- **GNOME Shell 51.1 (`format_for_desktop()`):** `MAX_TITLE_LENGTH = 150`, `MAX_BODY_LENGTH = 850`, `MAX_NOTIFICATION_BUTTONS = 3`. Line 1 carries a `<= 60`-char standalone punchline (for the collapsed 1-line banner); details use `• ` bullets (`<= 360` chars, XML-escaped body only). Strips Markdown, color-circle emojis, and `Inference: <model>` lines; maps symbolic Freedesktop icons (`dialog-error-symbolic`, `dialog-warning-symbolic`, `dialog-question-symbolic`, `mail-unread-symbolic`).
- **Signal (`signal-cli` `0.14.10+` JSON-RPC + SSE):** Executive summary above the ~`750–800`-char "Weiterlesen" fold; `3,500`-char chunking; UTF-16 `textStyle` (`**bold**`, `*italic*`, `~strike~`, `` `mono` ``, `||spoiler||`); always use `http://127.0.0.1:<port>/...` (Signal Desktop skips `localhost` links); sanitizes leading `◆` → `💎`. Badges: `💎` LifeOS, `🏠` `omp`, `☁️` `agy`, `⚡` workflow; `🟡` normal, `🔴` high-risk, `🟢` approved, `⛔` denied, `⏱️` expired.
