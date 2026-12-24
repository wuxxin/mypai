# Principal Gateway (`mypai-gateway`, `:22085`)

Deterministic, fail-closed, channel-agnostic I/O hub between the principal (human) and MyPAI (`omp`, `agy`, `lifeos`, Pulse, and Dagu), plus the **Turn Telemetry** collector and **Principal Work Board** orchestrator.

> For full CLI examples, `principal-mcp` tool schemas, HTTP API endpoints, Signal slash commands, PostgreSQL DDL/resets, and verified GNOME Shell 51.1 / Signal formatting tables, see [Gateway Reference](gateway-reference.md).

---

## 1. Architecture & Core Pillars

`mypai-gateway` (`127.0.0.1:22085`, `bin/mypai-gateway` — replaces retired `bin/mypai-principal-gateway`) isolates external messaging transports behind a single authenticated local Starlette ASGI service (`src/mypai/gateway/app.py`, `api.py`) running in `mypai-io.slice` (`mypai-gateway.service`). Agents and workflows never speak to Signal directly or load an LLM just to route commands:

- **Fail-closed security & authentication:** Binds strictly to `127.0.0.1:22085`. `GET /health` is public; `/ui*` and `/dagu*` enforce gateway-only UI session authentication (`PRINCIPAL_GATEWAY_UI_PASSWORD`, failing closed with `503` if unset and returning `401` to sandboxed agents with `PRINCIPAL_GATEWAY_TOKEN`). All `/v1/*` and `/internal/board/*` routes enforce Bearer authentication (`PRINCIPAL_GATEWAY_TOKEN` via `hmac.compare_digest`, failing closed with `503` if unset), while bridge-only callback routes (including `POST /v1/ui/tickets`) isolate `mypai-desktop-bridge` / `mypai-attention` behind a separate `0600` `callback.token` (`403` to `PRINCIPAL_GATEWAY_TOKEN` callers, `401` when unauthenticated). Cookie-only strictly read-only live session routes (`/ui/sessions/live/*`, `/ui/telemetry/turns/{call_id}/requests`) additionally enforce same-origin checks (`401` on Bearer, `403` cross-origin). Inbound Signal events are restricted to a single allowlisted `SIGNAL_OWNER_UUID` (dropping unknown senders, group chats, typing/receipt/story envelopes, and self-echoes).
- **Canonical runtime configuration (`config/gateway.yml`):** Deployed to `~/.config/mypai/gateway.yml` and passed via `--config`. `resolve_config_file()` resolves `--config` / `MYPAI_GATEWAY_CONFIG_FILE` → `~/.config/mypai/gateway.yml` with zero repo-path lookups and fails closed if missing or invalid. Secrets (`PRINCIPAL_GATEWAY_TOKEN`, `PRINCIPAL_GATEWAY_UI_PASSWORD`, `SIGNAL_OWNER_UUID`, `DAGU_AUTH_BASIC_PASSWORD`) live in RAM-only `%t/sandbox-ctl/mypai.env` (`GH_TOKEN` and `HF_TOKEN` are stripped from the gateway environment; `PRINCIPAL_GATEWAY_UI_PASSWORD` is injected strictly into `services.mypai-gateway.secrets` in `mypai.yml`, never into `general.secrets` or agent sandboxes).
- **Channel-agnostic transport abstraction:** Unified informs, asks, approvals, cross-sandbox attachments, and multi-surface chat turns run against the `ChannelAdapter` protocol (`src/mypai/gateway/channels/base.py`), implemented by pure `signal-cli` JSON-RPC + SSE `SignalChannel` (`:20888`) alongside `SyncthingInboxWatcher` (`~/device/inbox`).
- **Deterministic zero-LLM fast paths:** Emoji reactions (disambiguated via `principal_message_refs`), swipe-replies, slash commands (`inbound_commands.py`), bare single-approval shortcuts, native poll votes, inbound read receipts, and non-image attachment staging resolve directly in Python + PostgreSQL without waking any LLM.
- **PostgreSQL durability (`:5432`, `mypai_gateway`):** Unified `principal_informs`, `principal_attachments`, `principal_message_refs`, `principal_gateway_state`, `principal_approvals`, `principal_asks`, `principal_ui_sessions`, `principal_gateway_events`, `principal_chat_turns`/`principal_chat_summaries` (`008_phase8_unified_io.sql`), `principal_turn_telemetry` (`009_phase9_turn_telemetry.sql`, extended in `016_phase18_telemetry_and_mood_purge.sql` with `title`, `harness_call`, `session_size_bytes`, `cost_usd`, `resolved_model` and retiring `mood_reviews`), `board_cards` / `board_evidence_packs` / `board_events` (`010_phase9_work_board.sql`), `urgency` / `privacy_scope` / `stage_routes` / `validity_json` (`011_phase12_attention_and_hybrid_board.sql`), `validity_calibration` (`013_phase13_validity_calibration.sql`), and reliability/HITL/merge columns + `decision_audit` (`015_phase17_board_reliability_and_hitl.sql`) persist in PostgreSQL with RFC 9562 prefixed UUIDv7 IDs (`IN-`, `AK-`, `AP-`, `AT-`, `CL-`, `WK-`, `EP-`, `PL-`, `TN-` with trailing-4-hex fail-closed handles) and unified `LISTEN request_resolved` wakeups (`LifecycleEngine`). *(Phase 18 purged the bespoke Phase 16 Mood stack and `MR-` prefix.)*

```mermaid
flowchart LR
    subgraph Callers["Local Callers (:22085 + Bearer Token)"]
        MCP["principal-mcp\n(omp / agy)"]
        CLI["principal-{inform,approval,ask,chat}\n(--from-dagu)"]
        Wrappers["llm-call · local-media · omp-call\nagy-call · shims · board-stage"]
        Hooks["OmpHooksBridge / PrincipalIoExtension\n& Dagu (:22080)"]
    end

    subgraph GW["mypai-gateway (127.0.0.1:22085)"]
        API["Starlette API + BearerAuthMiddleware\n(/ui · /dagu/* · /v1/* · /internal/board/* · callback.token)"]
        Router["InboundRouter\n(7-level ladder · 5s grace · 2.5s/8s coalescer)"]
        Engine["PrincipalRoutingEngine + DecisionEngine\n(4-mode routing · decisions.py · delivery.py · Call-Hold)"]
        Board["BoardService + BoardDispatcher\n(6-class error router · WIP · DecisionEngine)"]
        Sessions["NamedSessionManager\n(principal-chat · lifeos-ops · TN- turns · session_live · form_bridge)"]
        InfBridge["InferenceEventBridge\n(:21080/v1/events -> UiEventBus 'inference')"]
    end

    subgraph Transports["State, Desktop & Transports"]
        PG["PostgreSQL (:5432, mypai_gateway)\npgvector · pgroonga · turn_telemetry · LISTEN/NOTIFY"]
        Bridge["mypai-desktop-bridge\n(desktop-bridge.sock · GNOME 51.1 · SNI tray · GlobalShortcuts · Dictation · mypai-attention · GSConnect · /system)"]
        Sig["signal-cli (:20888 JSON-RPC + SSE)"]
        Sync["SyncthingInboxWatcher\n(~/device/inbox)"]
        Media["local-router (:21080)\nSherpa STT · Kokoro TTS · Embeddings · call_id SQLite · /v1/events SSE"]
        Dagu["Dagu v2.31.1 (:22080)\n7 queues · 21 DAGs · hitl-smoke · dagu:// callbacks"]
    end

    MCP & CLI & Wrappers & Hooks --> API
    API --> Engine & Board
    Sig -- "SSE (Last-Event-ID)" --> Router
    Sync -- "watchfiles" --> Router
    Router --> Engine & Board & Sessions & Media
    Router -- "/workflow & /status" --> Dagu
    Board -- "REST enqueue / reconcile" --> Dagu
    Engine <--> Bridge
    Engine & Board & Sessions --> PG
    Engine -- "dagu:// callback" --> Dagu
    Engine & Sessions --> Sig
    Media -- "SSE /v1/events" --> InfBridge
```

---

## 2. Inbound Priority Ladder (`InboundRouter`)

Every allowlisted, deduplicated inbound Signal event passes through `InboundRouter.handle_event()` (`src/mypai/gateway/inbound.py`) in strict priority order (steps 1–5 execute in `0 ms` with zero LLM cost):

| Priority | Trigger | Timing | Behavior |
| :---: | :--- | :---: | :--- |
| **1** | Emoji reaction (`👍`/`✅` or `👎`/`❌`) on pending approval or interactive board inform `sent_ts` | `0 ms` | Atomically resolves approval (`signal:reaction`) or board triage (`plan_approval`, `review_ship`, `idea_promote`) and sends 1-line outcome; never wakes LLM |
| **1b** | Native Signal poll vote (`pollVote`) | `0 ms` | Records vote in `principal_asks` |
| **2** | Swipe-reply (quote) on pending approval `sent_ts` | `0 ms` | Leading `y/yes/ja/ok/approve` or `n/no/nein/deny` resolves (`signal:reply`) with trailing text as `note`; other text forwards with `approval_context` |
| **3** | Slash command (`/...`) | `0 ms` | Deterministic handler (`/board`, `/approve`, `/deny`, `/status`, `/ps`, `/workflow`, `/system`, `/abort`, `/close`, `/new`, `/queue`, `/dnd`, `/approvals`) |
| **4** | Bare single-approval shortcut | `0 ms` | `y/yes/ja` / `n/no/nein` resolves single `normal`-risk approval (`<= 300 s`) |
| **5** | Voice note (`audio/*`) | `0 ms` | Reacts `🎵`, stages audio, calls Whisper `:21080/v1/audio/transcriptions` (`60 s` timeout), prepends `[Dictated via Signal voice note (MM:SS, Whisper transcript)]`, and re-enters router |
| **6** | Non-voice attachment-only (no text) | `5 s` grace | Stages to `~/agent-shared/inbox/signal/<ts>_<name>` (`50 MiB` cap, `15m` TTL). If text/voice arrives within `5 s`, bundles together; else `image/*` dispatches directly to `principal-chat` inline vision (`👀` added/removed), while non-images reply `📎 Saved <name>. Reply with instructions.` |
| **7** | Normal chat / quote of conversation seed | `2.5 s` / `8 s` | If `active` + `is_busy`, reacts `👀` and sends RPC `steer` immediately (`/queue` sends `follow_up`); otherwise coalesces multi-bubble texts over a `2.5 s` sliding window (`8.0 s` hard cap), absorbs pending attachments, and dispatches one `ChatTurnInput` |

---

## 3. Decoupled Principal Attention Contract (`PrincipalPresenceState` & `PrincipalRoutingEngine`)

`PrincipalPresenceState` (`src/mypai/gateway/presence.py`), `PrincipalRoutingEngine` (`src/mypai/gateway/routing.py`), unified `Delivery` (`src/mypai/gateway/delivery.py` — desktop → quiet-check → messenger fallback → attention-queue delivery, `deliver_callback_with_retry()`, `format_resolved_via()`), and unified **`DecisionEngine`** (`src/mypai/gateway/decisions.py`, backed by `desktop_client.py`, `call_hold.py`, and `system_dispatch.py`) separate **interruption routing** and **decision policy** from **item lifecycle state**: presence decides *where and whether to interrupt*, never mutating item status.

### Urgency × Channel Policy Matrix (`config/gateway.yml`)

All three primitives (`inform`, `ask`, `approval`) accept `urgency: low | normal | urgent` (governed by `attention:` in `config/gateway.yml`):

- **`inform`:** `work_complete` → `low`, `info` → `low` (or `normal` when interactive/explicit), `alert` → `urgent`.
- **`ask`:** default `normal` (caller may override to `low` or `urgent`).
- **`approval`:** `risk="normal"` → default `normal`; `risk="high"` → enforced `urgent`.

| Urgency | Desktop Available & `!DND` & `!in_call` | Desktop Unavailable / DND / In Call, Signal `!silent` | Both Unavailable / DND / Silent Hours |
| :--- | :--- | :--- | :--- |
| **`low`** | Quiet Attention Queue / News + SNI tray badge only (zero banner) | Quiet Attention Queue / News + SNI tray badge only (zero Signal ping) | Quiet Attention Queue / News + SNI tray badge only |
| **`normal`** | Single active channel (`desktop` banner unless `sticky_messenger` or `routing_mode="mobile"`, then `messenger`) | `messenger` (Signal) if `!silent` | **Quiet Attention Queue only — NO later presence auto-flush** |
| **`urgent`** | `cc_both` (Desktop visual banner + Signal; muted audio if `phone_call_active`) | Signal (bypasses silent hours when `high_risk_bypass_silent_hours: true`; Desktop visual-only if unlocked) | Bypass silent hours per `high_risk_bypass_silent_hours`; otherwise Attention Queue |

### Explicit 4-Mode Presence Routing (`auto | desktop | mobile | dnd`)

`PrincipalPresenceState` (`src/mypai/gateway/presence.py`) persists `routing_mode` in `principal_gateway_state` under `STATE_KEY_ROUTING_MODE = "routing_mode"`, synchronized live across the WebUI header popover, GNOME SNI symbolic tray radio menu, and GTK4 `mypai-attention` header pill via `POST /ui/presence/routing` (UI cookie + CSRF) and `POST /v1/presence/routing` (Bearer or `callback.token`):

- **`auto`:** Existing sticky desktop/messenger presence logic (respects desktop AFK/lock, sticky Signal TTL, and silent hours).
- **`desktop`:** Forces `preferred_channel = "desktop"` (falling back on urgent alerts if the desktop bridge is offline).
- **`mobile`:** Forces `preferred_channel = "messenger"` (routes normal alerts directly to Signal even when active at the desktop).
- **`dnd`:** Sets `manual_dnd = True` (suppresses normal chimes/alerts across both channels while preserving urgent-only rules). `POST /{v1,ui}/presence/dnd` delegates cleanly to `routing_mode = "dnd" | "auto"`.

### Unified Attention Queue, Single-TTL Lifecycle & Plan Preview

- **Single-TTL `pending` lifecycle:** Open approvals and asks remain strictly in `status = 'pending'` until resolved (`approved`/`denied`/`cancelled`/`answered`) or expired (`expired`). Interactive tool callers (`OmpHooksBridge`, `PrincipalIoExtension`, `chat_forms`) use an explicit `ttl_seconds` (default `300 s`), while async board/workflow gates may specify up to `86400 s`. On expiry, approvals fail closed (`expired` → deny) and asks resolve to `default_option` (if configured) or `expired`. Turning off DND or returning from AFK never triggers presence auto-flush spam.
- **Unified Attention Queue (`GET /v1/attention`):** Returns all open items across `approvals`, `asks`, Work-Board gates (`needs_plan_approval` and `review`), and optionally unread `normal`/`urgent` informs, sorted by `(urgency_rank DESC, created_at ASC)` for both `:22085/ui` `Triage` and host `bin/mypai-attention`.
- **First-class approval context & read-only plan preview:** `/v1/approvals` and `/v1/attention` promote `tool_call_id`, `parent_tool_call_id`, and `plan_file_path` to top-level fields. `GET /v1/approvals/{id}/plan` (cookie or Bearer auth) returns `{id, short_id, plan_file_path, content, truncated, content_type}` strictly from the registered `plan_file_path` on that approval row after `realpath()` verification inside allowed roots (`$HOME/agent-shared`, `$LIFEOS_CWD/WORK`, `~/.local/state/mypai/work`, `/tmp/omp-*`) — never accepting a client-supplied path.

### GSConnect Mobile Presence, Pulse v10 `phone_call_hold`, Burst Auto-DND & Unified `DecisionEngine`

- **GSConnect presence & `phone_call_hold`:** `mypai-desktop-bridge` monitors GSConnect over host session D-Bus (`NO_AUTOSTART`, zero `org.freedesktop.secrets`) and pushes mobile state (`lan_reachable`, `battery_level`, `battery_charging`, `phone_call_active`, `call_state: idle|ringing|talking`, `device_id`, `device_name`) to `POST /v1/presence/mobile`. When `phone_call_active` flips `true`, `call_hold.py` writes Pulse v10's native `phoneCallFlagPath` (`LIFEOS/RELAY/bridge/call-active`, guarded by Pulse v10's 45-minute staleness timeout) and Gateway suppresses `voice_text` TTS; when `false`, Gateway removes the flag file. During an active call, `normal` desktop banners stay quietly in the Attention Queue while `urgent` alerts remain visual-only.
- **Opt-in Signal burst auto-DND (`presence.messenger_burst_dnd`):** `PrincipalPresenceState.record_signal_outbound()` tracks outbound Signal sends over `window_minutes` and engages Signal DND for `dnd_minutes` if sends exceed `max_messages`. Strictly inactive (`active == False`) unless all three fields in `config/gateway.yml` are positive numbers.
- **Unified `DecisionEngine` (`src/mypai/gateway/decisions.py`, `decisions:` in `config/gateway.yml`):** Replaces retired `delegation.py`, `validity_gate.py`, and `omp/agent/prompts/peer-controller.md`. Routes **all** human decisions (`approval`, `ask`, `dagu_hitl`, `board_triage`) across every origin (`session`, `terminal_escalate`, `mcp`, `workflow`, `board`) through one policy table, one verdict schema (`approve` | `revise` | `deny` | `escalate_human` | `escalate_high_risk`), and full persistence in `decision_audit`:

    - **Hard non-overridable Python floor:** `risk_level == "high"` (including `/v1/system/{upgrade,restart}`, secret-touching ops, destructive mutations, privacy downgrades) can **NEVER** run in `delegate` mode — downgraded to `advisory` (on Work Board reviews) or `human_only`.
    - **Fail-closed guarantees:** Every LLM error, timeout, malformed JSON, low/medium confidence (when `require_high_confidence: true`), or `ask` lacking both `cited_rule` and concrete `answer` fails closed to `escalate_human`.
    - **2 runner profiles:** `review-judge` (`runner: direct_llm`, logical model `chat`, `reasoning_effort: medium`, `max_tokens: 2048`, `timeout_seconds: 90.0`, 0 tools, prompt `omp/agent/prompts/judges/review-judge.md`) and `policy-judge` (`runner: tool_agent`, `omp-call --local --lifeos --ephemeral --silent --no-lifeos-prompt --tools read,grep,glob`, `timeout_seconds: 30.0`, prompt `omp/agent/prompts/judges/policy-judge.md`).
    - **3 policy modes (first-match wins, fallback `human_only`):** `human_only`, `advisory` (attaches checks/verdict to human review), and `delegate` (auto-resolves `low`/`normal` when all guards pass). Defaults delegate `session:lifeos-ops` `low`/`normal` requests to `policy-judge`, delegate `low`-risk Work Board `plan_review`/`ship_review` (`kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`) to `review-judge` (with `advisory` on `normal`/`high`), and default `terminal_escalate` (`omp` 90s AFK) and general `dagu_hitl` DAGs to `human_only`.
- **Quiet workflow failure cooldowns (`notifications.workflows`):** General Dagu DAG failures inherit `base.yaml`'s `principal-inform --from-dagu` (`default_failure_urgency: normal`, `urgent_dags: ["lifeos-security-hygiene"]`, `failure_cooldown_seconds: 3600` backed by `workflow_failure_cooldowns`). Work Board stage DAGs emit **zero** alerts on retries, `verify_error` rewinds, or transient `infra_unavailable` backoffs, emitting a single `normal` inform only on terminal `blocked` or `human.task` escalation.

---

## 4. `NamedSessionManager`, `principal-chat` & `session:lifeos-ops`

`NamedSessionManager` (`src/mypai/gateway/sessions.py`) and `PrincipalChatController` (`src/mypai/gateway/chat.py`) share `src/mypai/gateway/rpc_session_base.py` over `OmpRpcProcess` (`src/mypai/rpc/process.py`):

- **Default `principal-chat` session:** Configured as `kind: chat`, `start: on_demand`, `unload_on_idle: 3600`, `peers_role: coordinator`, `bin: lifeos` (`omp-call --local --lifeos`), `--config-overlay ~/.omp/agent/principal-chat.yml`, and `--append-prompt-file ~/.omp/agent/prompts/principal-chat.md`. Targets **`120s`** responsiveness, enforces a **`300s` hard turn timeout** (with an explicit actionable delegation message on timeout), and caps displayed thinking at **`16_384` chars**. Stays at `0 MiB` `omp` RAM while `idle` (`idle → waking → active → retaining → idle`), joins `daemon.sock`, exports `MYPAI_ROUTER_CLIENT_ID=mypai`, and appears in `peers-mcp:list_peers` via authenticated `GET /v1/sessions`.
- **Dedicated local ops peer (`session:lifeos-ops`):** Configured in `config/gateway.yml` as `kind: agent`, `start: on_demand`, `unload_on_idle: 1800` (30 min), `bin: lifeos`, `cwd: $LIFEOS_CWD`, `peers_role: peer`, `approver: null` (governed by `DecisionEngine` `policy-judge`), `tools: read,grep,glob,edit,write,bash`, `extra_args: ["--no-lsp"]`, and `preamble_file: ~/.omp/agent/prompts/lifeos-ops.md`. Cloud harnesses (`agy`) delegate local PIM lookups, LifeOS config/file maintenance, and private checks (`<120s`) to `session:lifeos-ops` via `peers-mcp` instead of polluting human `session:principal-chat`.
- **Async non-wedging `turn_id` (`TN-`) & server-side `[peer:<caller>]` envelope:** Every `POST /v1/sessions/{name}/send` allocates a tracked `turn_id` (`TN-<uuidv7>`) exposed at `GET /v1/sessions/{name}/turns` and `GET /v1/sessions/{name}/turns/{turn_id}`. When `wait_reply=true` reaches `timeout_seconds` while the RPC session is still actively generating, Gateway returns **HTTP `202 Accepted`** with `{"name", "turn_id", "status": "running", "partial_text"}` without aborting or wedging RPC state (`abort_peer("session:<name>")` remains available for explicit cancellation, and `peers-mcp:read_inbox` retrieves running/completed turns cleanly). `peers-mcp` forwards `X-MyPAI-Peer-Sender: <pid>/<title>` and `sender`, and Gateway prepends `[peer:<caller>]` server-side before dispatching to the session so `principal-chat` and `lifeos-ops` treat peer requests as concise agent-to-agent dispatches rather than direct human chat.
- **Supervisor, session titles & bounded shutdown:** A `30 s` supervisor loop auto-starts `start: always` sessions and restarts crash-enabled sessions with exponential backoff (`1 s → 60 s`). `POST /v1/sessions/{name}/stop` pauses auto-restart until `/start`. `OmpRpcProcess.ensure_awake()` exports `MYPAI_SESSION_ID` and `PI_RPC_EMIT_TITLE=1` (capturing `extension_ui_request` `method="setTitle"` frames into `session_title`, with `read_omp_session_titles()` fallback to `history.db`), and `OmpRpcTransport.shutdown_eof()` enforces `RPC_SHUTDOWN_DEADLINE_S = 25.0`.
- **`MYPAI_PRINCIPAL_SOURCE` & direct-final-reply contract:** `OmpRpcProcess` exports `MYPAI_PRINCIPAL_SOURCE=<session_name>`. Under `omp/agent/prompts/principal-chat.md`, `principal-chat` writes conversational replies directly as its final assistant text — placed **last** after any LifeOS assistant (`🔵`) status line — while reserving `principal_inform` for structured cards, `spoiler` blocks, attachments, or TTS voice notes. When `principal_inform` or `principal_ask_question` fires with `source == chat.name`, `note_outbound_reply()` suppresses trailing assistant text to prevent duplicates; any final assistant text ending with `SILENT: ANSWERED INLINE` is also suppressed.
- **Hybrid RRF recall & ephemeral `<gateway-context>`:** On `idle → waking`, `GatewayDatabase.hybrid_rrf_recall()` fuses `pgvector` HNSW cosine similarity (`:20082`) and `pgroonga` full-text search across `principal_chat_summaries` and `principal_chat_turns`. Recent operational events (`principal_gateway_events`) are injected ephemerally as `<gateway-context>` (never persisted, embedded, or summarized).
- **Warm-session summary (`chat.summary_model`) & crash recovery:** On 60-minute idle timeout or `/close` (`/new`), `PrincipalChatController` loads `omp/agent/prompts/session-summary.md`, requests a 5–8 bullet JSON summary via `chat.summary_model: tiny` (`config/gateway.yml`, iGPU `local-tiny` `:20081` with `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0` and zero `<think>` leak), embeds/persists it to `principal_chat_summaries`, and closes `stdin` cleanly (`SessionEnd` → LifeOS `USER/MEMORY`). On startup, `reconcile_orphaned_sessions()` summarizes orphaned sessions via `LOCAL_ROUTER_BASE_URL` / `:21080/v1/chat/completions`.
- **Chat Live Trace SSE (`chat_thinking_delta`, enriched `chat_tool_status` & `session_live`):** `PrincipalChatController._handle_rpc_frame()` streams bounded thinking deltas (`chat_thinking_delta`, `<= 1024` chars per chunk, `16_384` turn cap) and structured tool lifecycle frames (`chat_tool_status` with `tool_call_id`, `duration_ms`, and length-capped `args_preview <= 240` / `partial_output <= 400` / `result_preview <= 400` scrubbed via `redact_trace_preview()`) over `/ui/events` and `/v1/chat/stream`. Both `principal-chat` and `lifeos-ops` also maintain an in-memory bounded ring buffer (`MAX_LIVE_TRACE_EVENTS = 120`, `MAX_LIVE_TRACE_TOOLS = 50`, never persisted to disk) published on SSE topic `"session_live"` and readable strictly read-only via cookie-only `GET /ui/sessions/live/rpc/{session_name}` (`401` on Bearer, `403` cross-origin).
- **`omp` `formDialog` & RPC UI bridge (`src/mypai/gateway/form_bridge.py`, `chat_forms.py`):** When `lifeos --rpc-ui` exports `MYPAI_RPC_FORM_BRIDGE=1`, `PrincipalIoExtension.ts` skips intercepting `ask` so `omp`'s native `AskTool` emits `extension_ui_request` (`method="form"`). `PrincipalChatController` routes single-field prompts and desktop-capable multi-field dialogs through `PrincipalRoutingEngine.route_ask()` (walking multi-field forms sequentially as Signal polls when mobile), returning `extension_ui_response`.

---

## 5. Multimodal Delivery & Signal UX

### Signal Transport (Pure `:20888` JSON-RPC + SSE)

- **Inbound SSE (`:20888/api/v1/events`):** Persistent connection sending `Last-Event-ID` on reconnect, with jittered exponential backoff (`1 s → 30 s`), parsing messages, reactions, quotes, poll votes, `receiptMessage` (`isRead: true` → marks `principal_informs.read_at` and closes GNOME banners), `previews`, and `mentions`.
- **Serialized outbound JSON-RPC (`:20888/api/v1/rpc`):** Single-worker `asyncio.Queue` invokes native `signal-cli 0.14.10+` JSON-RPC (`listAccounts`, `send` with RFC 2397 `data:` attachments, `editTimestamp`, `previewUrl`/`previewTitle`/`previewDescription`/`previewImage`, `voiceNote`, `viewOnce`, `noUrgent`, `quoteTimestamp`, `textStyle` from UTF-16 Markdown parser, `sendReaction`, `sendTyping`, `sendReceipt`, `remoteDelete`, `getAttachment`, `sendPollCreate`, `sendPollTerminate`).
- **In-place edits & cross-channel sync:** Resolving an approval or text ask via UI, Desktop, or `DecisionEngine` edits the original Signal bubble in place (`editTimestamp`). Desktop/UI inform reads reflect on Signal via `signal.inform_read_action: edit | react | none` (default `edit`). Native Signal polls honor `signal.ask_cleanup: remote_delete | terminate | none`.

### Gateway-Native TTS (`voice_text`), Pillow Preview Cards & Inline Vision (`👀`)

- **Gateway-native TTS (`voice_text`):** `POST /v1/informs`, `principal_inform`, and `principal-inform --voice-text` (incl. `--from-dagu`) synthesize audio via `local-router` (`:21080/v1/audio/speech`, logical alias `tts`, `X-Client-Id: mypai`, pipe-only `wav`/`mp3`/`opus` transcoding & automatic DE/EN voice routing) and deliver as native Signal `--voice-note` (`voiceNote: true`).
- **Pillow PNG cards (`card_renderer.py`):** Renders `UiSurface` (`render_preview_card: true`), `link_preview` thumbnails, and Work Board Evidence Pack headers in pure Python (`pillow`) without any headless browser. *(Phase 18 deleted `status_pad.py` and `render_status_pad_png` in favor of the native SNI symbolic tray icon.)*
- **Inline vision & removable `👀`:** `PrincipalChatController` encodes staged `image/*` attachments (up to `MAX_INLINE_IMAGE_BYTES = 10 MiB` each) into `omp` RPC `ImageContent` frames and adds/removes `👀` via JSON-RPC `sendReaction`.

### Signal Formatting Highlights

- **Executive abstract above the fold:** Keep summaries concise at the top (before Signal's ≈750–800-char / ~18-line "Weiterlesen" fold) and place long logs, tables, or diffs inside `||spoiler||` (`--spoiler` or `<details><summary>...</summary>...</details>`).
- **Clickable loopback URLs:** Always use `http://127.0.0.1:<port>/...` (Signal Desktop skips `http://localhost:<port>/...` linkification; `[label](url)` renders as `label (url)`).
- **LifeOS `◆` sanitization & badges:** `sanitize_signal_text()` replaces leading `◆` (`U+25C6`) with `💎`; approval IDs attach source/risk badges directly (`🟡 **AP-75⚡**`, `🔴 **AP-76🏠**`, `🟢 **AP-78☁️**`).

---

## 6. GNOME Desktop Bridge (`mypai-desktop-bridge`), SNI Tray, Shortcuts, Dictation & `mypai-attention`

`~/.local/bin/mypai-desktop-bridge` (`src/mypai/desktop/bridge.py`) runs as an unsandboxed host companion unit in `mypai-io.slice` with **zero keyring or `org.freedesktop.secrets` access**:

- **Socket & `0600` `callback.token` isolation:** Exposes a `0600` Unix socket at `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` inside `RuntimeDirectory=mypai/desktop-bridge` (`expose_sockets` mounts that directory exclusively into `mypai-gateway`). On startup, `write_callback_token()` atomically writes a per-launch `0600` `callback.token` next to the socket. `BearerAuthMiddleware` restricts the bridge callback routes (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/desktop`, `/v1/presence/mobile`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) exclusively to `callback.token`, returning `403` to callers using the general `PRINCIPAL_GATEWAY_TOKEN` (`401` when unauthenticated).
- **Event-driven D-Bus presence, GSConnect active-call fix & systemd/cgroup/sysfs inspection:** `DesktopDbusBackend` subscribes to `org.gnome.ScreenSaver.ActiveChanged`, Mutter `IdleMonitor` watches, and `dconf`/Gio DND notifications (zero 5 s polling) to push `POST /v1/presence/desktop`. `src/mypai/desktop/gsconnect.py` monitors GSConnect telephony/battery/reachability (`PropertiesChanged` / `ObjectManager`, `NO_AUTOSTART`, zero `org.freedesktop.secrets`) and pushes `POST /v1/presence/mobile`. Phase 18 restricts `_TALKING_STATES` strictly to explicit active-call tokens (`{"talking", "answered", "in_call", "in-call", "incall", "offhook"}`, removing false-positive `"connected"` and `"active"` tokens and requiring explicit telephony keys rather than generic device booleans) so connected-idle phones never trigger false `IN CALL` badges. `src/mypai/desktop/inspector.py` serves `GET /v1/mypai`, `GET /v1/proc`, `GET /v1/inference-host` (pure-`sysfs` GPU VRAM/temp/busy + S3 sleep hook status), and `GET /v1/devices`, proxied at `:22085/v1/{mypai,proc,inference-host,devices}`.
- **Clean two-state GNOME Shell 51.1 notifications (no model labels):** Maintains a persistent `dbus_fast.aio.MessageBus` connection so GNOME Shell unicasts `ActionInvoked` and `NotificationClosed`. Interactive requests use `Urgency.CRITICAL`, and `open_ui:<path>` actions call `POST /v1/ui/tickets` and `xdg-open http://127.0.0.1:22085/ui/auth?ticket=...`. `format_for_desktop()` strips color-circle emojis **and** all `Inference: <model>` lines/segments/fields from GNOME notification text, replacing emoji badges with Freedesktop symbolic icons (`dialog-error-symbolic`, `dialog-warning-symbolic`, `dialog-question-symbolic`) and clean text tags (`[HIGH]`, `[ACTION]`), a `<= 40`-char plain title, and a `<= 60`-char line-1 punchline followed by `• ` details (`<= 360` chars).
- **Native Freedesktop StatusNotifierItem (SNI) symbolic tray (`src/mypai/desktop/tray.py`):** Exposes `org.kde.StatusNotifierItem` (`/StatusNotifierItem`) and `com.canonical.dbusmenu` (`/MenuBar`) directly inside `mypai-desktop-bridge` over existing `dbus-fast` (zero new daemon or GTK3 dependency). Switches monochrome Adwaita symbolic icons live for `idle` (`radio-symbolic`), `attention_pending` (`mail-unread-symbolic`), `urgent` (`dialog-warning-symbolic`), `dnd` (`notifications-disabled-symbolic`), and `recording` (`media-record-symbolic`). Menu entries expose `Attention Queue (N)`, `Work Board`, `Principal Chat`, `Screen Capture`, 4-mode radio items (`Routing: Auto | Desktop | Mobile | DND`), `Open WebUI`, and `Dictate (Ctrl+Alt+Space)`. Fails gracefully if GNOME Shell's AppIndicator extension is disabled.
- **Wayland `GlobalShortcuts` (`src/mypai/desktop/shortcuts.py`) & `hotkey_setup.py`:** Primary registration uses XDG `org.freedesktop.portal.GlobalShortcuts` inside `mypai-desktop-bridge` (persisted via GNOME's portal store); `bin/mypai-hotkey-setup` provides an idempotent `gsettings` fallback for the 5 surface shortcuts. Locked left-hand German QWERTZ key map (zero `Q` window-close risk):

    | Shortcut | Action ID | Behavior |
    | :--- | :--- | :--- |
    | `Left Super + Left Shift + A` | `mypai-attention` | Open/focus single-purpose GTK4 `mypai-attention` |
    | `Left Super + Left Shift + S` | `mypai-capture` | Interactive GNOME portal screen capture (`mypai-capture`) |
    | `Left Super + Left Shift + W` | `mypai-board` | Open WebUI Work Board (`mypai-ui-open /ui#/board`) |
    | `Left Super + Left Shift + D` | `mypai-chat` | Open WebUI Principal Chat (`mypai-ui-open /ui#/chat`) |
    | `Left Super + Left Shift + X` | `mypai-sessions` | Open WebUI Sessions & Telemetry (`mypai-ui-open /ui#/sessions`) |
    | `Ctrl + Alt + Space` | `mypai-dictation` | Toggle local media-muting voice dictation (portal-only, never exposed on HTTP or socket) |
    | *(Reserved for Phase 19)* `Left Super + Left Shift + Y` | *(unregistered)* | Reserved for Phase 19 generalized `(Bio)-Feedback` |

- **Media-muting dictation pipeline (`src/mypai/desktop/dictation.py`):** Keyboard-initiated replacement for `handy.computer`, strictly confined inside host `mypai-desktop-bridge` (never callable over HTTP or `desktop-bridge.sock`):

    1. **Start (Press 1):** Creates `0700` temp WAV in `$XDG_RUNTIME_DIR/mypai/dictation/`, snapshots and pauses playing MPRIS players, snapshots and mutes PipeWire `@DEFAULT_AUDIO_SINK@` via `wpctl`, switches the SNI tray icon to `recording`, and starts `pw-record --rate 16000 --channels 1 --format s16` (`max_duration_seconds: 180`).
    2. **Stop (Press 2 / cap):** Stops `pw-record`, restores PipeWire mute state and previously playing MPRIS players unconditionally inside `finally:`, posts WAV to `POST /v1/audio/dictations` (`sherpa-onnx` `:20090` → `tiny` `:20081` cleanup), and unlinks the temp WAV immediately in `finally:`.
    3. **Wayland insertion:** Copies cleaned text with `wl-copy`, then sends strictly a single `Ctrl+V` paste chord via XDG `org.freedesktop.portal.RemoteDesktop` (persisting only an opaque `0600` `restore_token` in `$XDG_STATE_HOME/mypai/remote-desktop-token`). If portal permission is unavailable, falls back cleanly to clipboard-only + notification.

- **Single-purpose GTK4/Libadwaita Quick-Attention Queue (`bin/mypai-attention` / `src/mypai/desktop/attention_gui.py`):** Launched in `<200 ms` from the SNI tray, `Super+Shift+A`, CLI `mypai-attention`, or `mypai-attention.desktop`. Bespoke Mood tab and `--mood` CLI flag were purged in Phase 18. Renders compact Libadwaita cards for open approvals, asks, and Work Board gates with 1-click inline actions (**Approve / Deny / Answer / Preview Plan / Open WebUI**) and a compact HeaderBar 4-mode routing pill synced with `POST /v1/presence/routing`. All GTK imports remain strictly lazy for headless `--json` and unit tests (`tests/unit/test_attention_gui.py`).
- **Opt-in Principal-assisted visual capture (`bin/mypai-capture` / `src/mypai/desktop/capture.py`):** Invokes GNOME's native `org.freedesktop.portal.Screenshot.Screenshot` over host session D-Bus with `interactive = true`, staging the confirmed PNG to `--out scratch/...` or uploading it to Gateway `AttachmentStore` (`--upload` → `AT-<uuidv7>`).
- **Hardened `/system` ops (`SystemOpsManager`, `src/mypai/desktop/system_ops.py`):** Opt-in via `--enable-system-ops` and fixed `--upgrade-source` (`${LAUNCHER_INSTALL_SOURCE}`, dev-repo checkout or `/usr/share/mypai`; default OFF → `403`). Restricts operations to `ALLOWED_RESTART_UNITS` and `ALLOWED_UPGRADE_TARGETS` (`mypai`, `signal`, `syncthing`, `local-inference`, `all`). Runs host preflight via isolated `python -I` host `sandbox-ctl`, computes a SHA-256 `preflight_digest`, opens a mandatory `HIGH-RISK` (`cc_both`) approval, verifies the digest to block TOCTOU edits, and executes inside a detached `systemd-run --user` transient unit (`mypai-sysop-*`). Agent API requests require `system_ops.allow_agent_requests: true` and `X-MyPAI-Peers-Role: admin`.

---

## 7. Unified Turn Telemetry (`009` + `016_phase18_telemetry_and_mood_purge.sql`)

Gateway Postgres `principal_turn_telemetry` is the **single durable turn store** for both managed RPC sessions (`principal-chat`, `lifeos-ops`) and stateless one-off wrappers (`llm-call`, `local-media`, `omp-call`, `agy-call`, `agy-telemetry-hook`, `claude-shim`, `codex-shim`):

- **Schema, Phase 18 metadata, TTL & stale-running reaper:** `009_phase9_turn_telemetry.sql` creates `principal_turn_telemetry` keyed by `call_id TEXT PRIMARY KEY` (`CL-<uuidv7>` / `CL-xxxx` short handle) with `parent_call_id`, `source`, `caller_type`, `client_id`, `lane` (`local|cloud`), `runner`, `model`, `session_id`, `status` (`running|done|error|cancelled`), token counts (`input_tokens`, `cached_input_tokens`, `output_tokens`), `duration_ms`, `error_summary`, `metadata` JSONB, and `expires_at` (`7 days` default TTL). Migration `016_phase18_telemetry_and_mood_purge.sql` drops `mood_reviews` idempotently and adds `title`, `harness_call`, `session_size_bytes`, `cost_usd`, and `resolved_model` plus partial indexes `idx_turn_telemetry_finished` and `idx_turn_telemetry_session`. Gateway startup (`app.py`) and periodic `LifecycleEngine` ticks reap orphaned `status='running'` rows older than 15 minutes (`DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS = 900`) to `cancelled` and prune expired rows hourly. Test suites suppress live posting via `MYPAI_TELEMETRY_DISABLE=1`.
- **Endpoints (`src/mypai/gateway/routes/telemetry.py`, `routes/ui.py`):**

  - `POST /v1/telemetry/turns`: Bearer-authenticated monotonic UPSERT on `call_id` (accepting optional `title`, `harness_call`, `session_size_bytes`, `cost_usd`, `resolved_model` alongside numeric counters) and publishing SSE `"telemetry"`.
  - `GET /v1/telemetry/turns`: Supports `?limit=50&source=&parent_call_id=&since=`.
  - `GET /ui/overview`: Returns unified `turns` (merging durable PG rows with any unpersisted in-memory RPC turns), `finished_agents` (5 most recent distinct completed/errored sessions/agents excluding currently running ones), `counts.chat_turns`, and `active_runs` powering the 1-click HeaderBar Sessions pill.
  - `GET /ui/telemetry/turns/{call_id}/requests` (cookie-only): Proxies `local-router` `GET /v1/usage/requests?call_id=<id>` fail-soft so `#/sessions` drills directly into underlying HTTP inference sub-calls (`latency`, `tok/s`, HTTP status, `resolved_model`).

---

## 8. Principal Work Board, JIT Dispatcher & Evidence Packs

Postgres + Principal Gateway (`010_phase9_work_board.sql`, `011_phase12_attention_and_hybrid_board.sql`, `013_phase13_validity_calibration.sql`, and `015_phase17_board_reliability_and_hitl.sql` under `src/mypai/gateway/migrations/`) is the **single source of truth** for Work Board state (`WK-<uuidv7>` cards, `EP-<uuidv7>` Evidence Packs, `PL-<uuidv7>` plan tokens, `AP-<uuidv7>` approval tokens, and `BIGSERIAL` `board_events` log). **`BoardDispatcher` + `BoardService` is the single Work Board orchestrator** (Path A), dispatching individual stage runs across the 8 Work Board stage DAGs on Dagu (`:22080`). *(General Dagu `action: human.task` / `approval` workflows such as `hitl-smoke.yaml` are bridged separately by `HitlBridge`.)*

### Hybrid `privacy_scope`, `stage_routes` & Kernel-Isolated Dual Storage Roots

Phase 12 replaces static card-level `lane`/`runner` constraints with `privacy_scope` (`non_private` | `private_required`) and explicit per-stage `stage_routes` JSONB (`{intake, plan, build, verify, ship}`, each `{lane: 'LOCAL'|'CLOUD', runner: 'lifeos-local'|'agy'|'omp-cloud'}`):

| `privacy_scope` | `stage_routes` Contract | Artifact & Worktree Root | Isolation Guarantee |
| :--- | :--- | :--- | :--- |
| **`private_required`** | DB `chk_private_local_only` + service validation enforce **all** 5 stages (`intake`, `plan`, `build`, `verify`, `ship`) on `LOCAL` / `lifeos-local`. | `$LIFEOS_CWD/WORK/<card_id>/` (`~/agent-private/lifeos/WORK/WK-.../`) | **Kernel-unmounted** in `mypai-dagu` (cloud), `headless-agy`, and `antigravity-gui` — cloud containers physically cannot read private plans, worktrees, or diffs. |
| **`non_private`** | Default `intake=LOCAL/lifeos-local`, `plan=CLOUD/agy`, `build=CLOUD/agy`, `verify=CLOUD/agy` *(reviewed via `DecisionEngine` `review-judge` at `ship_review`)*, `ship=LOCAL/lifeos-local`. | `$XDG_STATE_HOME/mypai/work/<card_id>/` (`~/.local/state/mypai/work/WK-.../`) | `intake-local` classifies privacy via logical alias `tiny` (fail-closed default `private_required`) and strips any private LifeOS paths/contents when writing sanitized specs into `work/<id>`. |

Each card directory contains `plans/<plan_id>.json`, `worktree/` (isolated git worktree cleaned up on `ship`/`done`), and `evidence/<attempt_no>/{goal-evidence.json,goal-evidence.md,test-evidence.json,test-evidence.md,lifeos-review-prove.txt,changes.patch,diff.html}`.

- **Privacy escalation vs. downgrade:** Escalating `non_private -> private_required` is always allowed (moves artifacts into `$LIFEOS_CWD/WORK/<card_id>/` and locks all `stage_routes` to `LOCAL/lifeos-local`). Downgrading `private_required -> non_private` requires explicit `actor="principal"` via `:22085/ui` or Signal with `confirm_downgrade=true` and copies only approved card spec/plan metadata to the non-private root (never symlinking into `~/agent-private/lifeos`).

### Lifecycle, `BoardDispatcher`, General `HitlBridge`, 6-Class Failure Router & Reconciler

```text
ideas ─▶ backlog ─▶ planning ─▶ planned / needs_plan_approval ─▶ building ─▶ verifying ─▶ review ─▶ approved_to_ship ─▶ shipping ─▶ done
  ▲                                      │                                                   │
  └──────────────── (parked: someday | blocked | paused-in-review; request-changes) ─────────┘
```

- **Single Work Board Orchestrator (`BoardDispatcher` + `BoardService`, Path A):** Owns WIP caps, 6-class error routing, null-`runId`/staleness reconciliation, atomic same-lane merge, read-only plan/artifact/run viewer, and `DecisionEngine` gates (`kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`). Per-stage dispatch invokes the 8 Work Board stage DAGs (`intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial`). *(Path A deleted `work-board-pipeline.yaml`, `dispatch_pipeline()`, and `board-stage stage-hitl`.)*
- **General Dagu `HitlBridge` (`src/mypai/gateway/hitl_bridge.py`):** Polls Dagu (`board.hitl_poll_seconds: 10.0`) for `waiting` `action: human.task` and `approval` steps on general Dagu workflows (verified with `hitl-smoke.yaml`). Routes every newly waiting step through **`DecisionEngine`** first: `delegate` decisions passing all guards resolve directly via Dagu REST (`complete`, `push-back`, `reject`) with optimistic `expectedIteration` checks and `decision_audit` logging; `human_only`, `advisory`, and `escalate_human` steps surface in the Attention Queue and Signal (with advisory notes attached).
- **Structured Principal revision / extension loops (`POST /{v1,ui}/board/cards/{id}/request-changes`):** Enabled on **`needs_plan_approval`**, **`planned`**, and **`review`**. Accepts `{kind: "adjust" | "extend" | "replan", feedback, skip_replan?}`, increments `revision_count`, appends to `revisions_json`, and resets `attempt_count = 0`:

    - **`adjust`:** Preserves `plan_id`, `plan_approved`, `branch_name`, `worktree_path`, and `build_commit_sha`; transitions `review -> planned` for incremental `build` dispatch.
    - **`extend`:** Preserves the existing branch/worktree/commits as the new baseline; routes `review -> backlog` unless `skip_replan = true` (routes directly to `planned` → `build`).
    - **`replan`:** Resets `plan_approved = false` and returns `needs_plan_approval` / `planned` / `review` → `backlog` for fresh planning.
- **6-Class Deterministic Failure Router (`error_class`):** Stage DAGs capture real stderr and `${EVIDENCE_DIR}/lifeos-review-prove.txt` and pass `--error-class` + `--error-file` to `board-stage complete --outcome fail`:

    | `error_class` | Action | Budget & Notification |
    | :--- | :--- | :--- |
    | `verify_error` | Rewind to `building` with `error_detail` + `lifeos-review-prove.txt` excerpt; parks `blocked` at `max_attempts` (`3`) | Increments `attempt_count`; quiet until terminal `blocked` |
    | `infra_unavailable` | Exponential backoff (`backoff_until`: `60s` → `180s` → `600s`) and requeue (`agy-call --probe` fast-fail lands here) | Increments `infra_retry_count` (cap `3`); quiet until terminal `blocked` |
    | `build_error` / `timeout` | Retries stage up to `max_attempts` (`3`) with captured `error_detail`, then parks `blocked` | Increments `attempt_count`; quiet until terminal `blocked` |
    | `policy_violation` | Parks `blocked` immediately (`0` retries) | Single `normal` inform |
    | `unknown` | Optional bounded `DecisionEngine` triage (`kind="board_triage"`) or retries/parks `blocked` | Increments `attempt_count`; single `normal` inform on terminal `blocked` |
- **Same-Lane Ticket Merge (`POST /{v1,ui}/board/cards/{target_id}/merge`):** Atomically merges `source_id` (`WK-y`) into `target_id` (`WK-x`) when both share the same non-active lane (`ideas`, `blocked`, `someday`) and both have `active_dagu_run_id IS NULL`. Hard-refuses `private_required → non_private` with **HTTP `409 Conflict`**. Appends source description, keeps max priority and higher risk, appends `source.id` to `merged_from_ids`, records `card_merged`, hard-deletes `source`, and publishes SSE `"board"`.
- **Null-`runId` & Staleness Reconciler (`src/mypai/gateway/board_dispatcher.py`):** Wakes on card mutations/`stage-complete` plus a `10 s` (`board.dispatcher_poll_seconds`) tick. Reconciles active cards (`planning`, `building`, `verifying`, `shipping`) **even when `active_dagu_run_id IS NULL`**, enforces wall-clock staleness (`now - stage_started_at > stage_timeouts[stage] + stage_grace_seconds`), and dispatches `LOCAL` (`exec-local`, strict priority `verify > build > plan`), `CLOUD` (`plan-cloud`/`build-cloud`/`verify-cloud` WIP caps), and `ship-serial`.
- **Internal Proof-of-Dispatch Guard Routes (`routes/board.py`):**

    - `POST /internal/board/cards/{card_id}/authorize-stage`: Bearer-authenticated (`$PRINCIPAL_GATEWAY_TOKEN`). Verifies inside Postgres that the card exists, `stage_routes[stage].lane == lane` (hard `403` on cross-lane), `active_dagu_run_id == dagu_run_id`, `card.status` matches the expected active stage, and mandatory stage tokens (`plan_id`, `build_commit_sha`, `approval_id`) match the row (`<50 ms` fail-closed `403`/`409`).
    - `POST /internal/board/cards/{card_id}/stage-complete`: Verifies `active_dagu_run_id` and `stage_routes[stage].lane`, atomically advances stage state, executes the 6-class error router on failures, records `board_evidence_packs`/`board_events`, publishes `"board"` SSE event, and wakes `BoardDispatcher`.
- **Public & UI Routes (`/v1` ↔ `/ui` parity):** Adds `GET /{v1,ui}/board/cards/{id}/plan`, `GET /{v1,ui}/board/cards/{id}/artifacts` & `/{name:path}`, `GET /v1/board/cards/{id}/evidence/{pack_id}/diff.html`, strictly read-only `GET /{v1,ui}/board/cards/{id}/run`, and `POST /{v1,ui}/board/cards/{target_id}/merge`. *(Retired alias `POST /{v1,ui}/board/cards/{id}/routing` deleted; canonical route is `/privacy-scope`.)* See [Gateway Reference](gateway-reference.md#route-reference).

### Evidence Packs, Sandboxed `Diff2HtmlUI`, Signal Triage & Nightly Harvest

- **Interactive `Diff2HtmlUI` & `artifact_dir` root containment (`tools/diff-renderer/` + `bin/render-diff-html`):** Pinned pure-JS Bun package (`diff2html` + `highlight.js`) installed at `~/.local/share/mypai/diff-renderer` (dev-repo) or `/usr/share/mypai/diff-renderer` (AUR package). `render-diff-html` turns `changes.patch` into a self-contained offline `diff.html` with file tree, word-level diffs, Viewed checkboxes, and Side-by-Side ↔ Unified toggle. Both write (`board.py`) and read (`GET /{v1,ui}/board/cards/{id}/evidence/{pack_id}/diff.html`, `artifacts/{name}`) enforce `validate_board_artifact_dir()`, rejecting symlinks, NUL bytes, or out-of-root paths with HTTP `403` / `BoardError(400)`. Served inside `:22085/ui` inside a collapsed `<iframe sandbox="allow-scripts">` with `X-Frame-Options: SAMEORIGIN` and opaque-origin CSP.
- **Signal triage & batched LifeOS `Ideas`:** `Needs Plan OK` and `Review` gates send an immediate interactive `inform` (`interaction_mode="confirm"` + Evidence Pack header `UiSurface`/Pillow preview PNG including `DecisionEngine` review notes/verdict). Signal `/board` slash commands (`/board`, `/board promote|ok|ship|changes <id> <feedback>|merge <source_id> <target_id>|park|resume`) provide deterministic 0-LLM triage.
- **Nightly signal harvesting (`lifeos-memory-consolidation`):** Step `harvest_gateway_signals` runs `bin/lifeos-signal-harvest` strictly locally on `mypai-dagu-local`, reads bounded 24h non-ephemeral Gateway events and completed cards (excluding `principal_turn_telemetry` noise), writes `$LIFEOS_CWD/USER/MEMORY/HARVEST/YYYY-MM-DD.md`, and proposes at most **3** deduplicated `private_required` `Ideas` cards (`idempotency_key="harvest:<YYYY-MM-DD>:<slug>"`).

---

## 9. Syncthing Drop-Folder Watcher & Clean-Slate Svelte 5 Control Plane UI (`:22085/ui`)

### Syncthing Drop-Folder Watcher (`SyncthingInboxWatcher`)

`SyncthingInboxWatcher` (`src/mypai/gateway/channels/syncthing.py`) watches `syncthing.inbox_dir` (`~/device/inbox`) via `python-watchfiles`:

- **Startup watermark & ignore rules:** `snapshot_watermark()` records existing `mtime_ns` values on startup so restarts never replay historical drops; `is_ignored_syncthing_path()` skips hidden dotfiles, `~syncthing~`, `.tmp`, and paths escaping `inbox_dir`.
- **Debounce & storm protection:** Waits `debounce_seconds` (`4.0 s`) before `flush_pending()`; batches exceeding `storm_threshold_files` (`5`) suppress individual staging and emit a single `syncthing_storm` summary (`30 s` cooldown).
- **Dedup, dictations & inline vision:** Deduplicates in `principal_inbound_dedup` (`channel="syncthing"`), stages files via `MediaPipeline` (calling `:21080/v1/audio/dictations` directly — legacy `404/405/501` fallback purged in Phase 14), steers busy `principal-chat` turns, and dispatches image-only drops (`all_images`) directly to `principal-chat` inline vision with automatic `👀` add/remove.

### Authenticated Svelte 5 + Tailwind v4 SPA (`web/` → `:22085/ui`), Theme Switcher, Live Trace, PIM Split & Voice Mode

The clean-slate **Svelte 5 + Tailwind v4** TypeScript SPA (`web/`, compiled via `bun` + Vite to `~/.local/share/mypai/web-dist/` in dev-repo mode — failing fast if `bun` is missing — or `/usr/share/mypai/web-dist/` in AUR `mypai-git` mode via `default_web_dist_dir()`) is served directly by `mypai-gateway` (`src/mypai/gateway/routes/{auth,ui,voice}.py` + `src/mypai/gateway/ui_login.py`, zero extra Node/Bun server process):

- **Server-gated login & strict CSP:** `/ui/login` and `/ui/auth` stay server-gated static HTML (`src/mypai/gateway/ui_login.py`, `script-src 'none'`, native CSS `light-dark()`, KeePassXC autofill for `mypai@gateway-ui.localhost`) so unauthenticated browsers never download the SPA bundle. Authenticated `/ui` and `/ui/app/*` responses set `Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; frame-src 'self'; frame-ancestors 'none'`, `Cache-Control: no-store`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, and `Referrer-Policy: no-referrer`. `/ui/assets/*` serves hashed immutable Vite bundles (`max-age=31536000, immutable`).
- **CSP-safe `Auto | Light | Dark` theme switcher:** `HeaderBar` provides a 3-state segmented toggle (`localStorage['mypai-color-scheme']`, defaulting to `'system'`). `web/src/main.ts` invokes `initTheme()` synchronously before Svelte mounts (zero inline `<script>`, preserving `script-src 'self'`), avoiding FOUC across both Light and Dark themes.
- **Consolidated HeaderBar, `Host` badge & bright green running indicators:** Replaces the 4 separate `GW / LLM / Sig / Mob` pills with a single `Host` pill opening the 4-tab `HostDrawer` (green dot when healthy, red failing count badge when any unit/daemon degrades), paired with a 1-click `<N active> · Sessions` pill navigating to full-width `#/sessions`, a conditional `In Call` / `In Meeting` indicator, and the 4-mode `Auto | Desktop | Mobile | DND` routing popover calling `POST /ui/presence/routing`.
- **Shared `Modal.svelte` & `clock.svelte.ts` hygiene:** All modals (`BoardCardDetailModal`, `BoardRunLogModal`, `PlanPreviewModal`, `SessionLiveModal`) share `web/src/components/Modal.svelte` (uniform backdrop, `Esc`/outside dismiss, focus containment, sticky slots, calm dismissible status banner `info | running | success | error`). Relative ages share a single `clock.svelte.ts` reactive `nowMs` store (30 s interval, auto-paused on `document.visibilitychange`).
- **Gateway-only UI sessions (`007_ui_sessions.sql`) & `X-CSRF-Token`:** `PRINCIPAL_GATEWAY_UI_PASSWORD: "kpxc://mypai/mypai@gateway-ui.localhost"` is injected strictly into `services.mypai-gateway.secrets` in `mypai.yml` (failing closed with `503` if unset). On boot, the SPA calls `GET /ui/session` (`Cache-Control: no-store`) to obtain its in-memory `csrf_token` (zero `<meta name="csrf-token">` or inline JS) and sends `X-CSRF-Token` plus strict same-origin `Origin` / `Sec-Fetch-Site: same-origin` on every mutating request (`POST`/`PATCH`/`DELETE`), logging mutations to `principal_gateway_events` (`event_kind="ui_action"`).
- **Zero-LLM Read-Only PIM Split (`src/mypai/gateway/pim.py`):** `PimSnapshotReader` reads `$LIFEOS_CWD/PIM/state/latest.json` via `(mtime_ns, size)` caching with zero LLM or write verbs. `GET /ui/pim` (UI cookie only) serves the read-only Agenda + Inbox view; Bearer routes (`GET /v1/pim/summary`, `/v1/overview`) expose strictly non-PII counts and status (`configured`, `stale`, `today_event_count`, `unread_count`, `in_meeting`, `next_event_in_minutes`). `LifecycleEngine` emits deduplicated calendar reminders (`source="pim-calendar"`, `principal_gateway_state` key `pim_reminded_events`) and updates soft `in_meeting` quiet presence without writing Pulse's `phoneCallFlagPath`.
- **Authenticated Realtime Voice Proxy (`WS /ui/voice/realtime`) & Dagu Proxy (`/dagu/*`):** `src/mypai/gateway/routes/voice.py` validates the UI cookie and strict same-origin `Origin` before `websocket.accept()`, optionally invokes GSConnect `media_pause` when `voice.auto_pause_mobile_media: true`, sends concise read-only PIM/Attention context in an initial `session.update`, and proxies frames to loopback `ws://127.0.0.1:21080/v1/realtime`. `src/mypai/gateway/dagu_proxy.py` reverse-proxies `/dagu/*` to `127.0.0.1:22080/dagu/*` with server-side `Authorization: Basic`.
- **Redesigned Views + 4-Tab `HostDrawer`:**

  1. **Unified Inbox (`#/attention`, `AttentionView.svelte`, retires `ActivityView.svelte` / `#/activity`)** — split HeaderBar counters (`Attention [N]` · `News [M]`). Pinned Urgent & Actionable decisions on top with collapsible `Related context (N)` strips grouping correlated informs by `board_card_id`, `session_id`, `call_id`, or `workflow`/`source`; standalone `New Information` feed below (`Unread | All`); collapsible Audit & Decision Log drawer at the bottom (`Gateway Audit Events` + `Decision Engine Audit`).
  2. **`Work Board` (`#/board`)** — Hybrid Work-Board columns, `privacy_scope` badges, structured revision controls (`adjust`/`extend`/`replan`), sandboxed `diff.html` iframe (`sandbox="allow-scripts"`), and **Validity Gate Calibration** panel (`GET /ui/board/validity-calibration`).
  3. **`Chat` (`#/chat`, `ChatView.svelte` + `ChatLiveTraceOverlay.svelte`)** — `principal-chat` SSE timeline, attachment previews, **1-click "Capture Screen"** (`POST /ui/capture` → `AT-<uuidv7>`), integrated dockable **`Tools & Thinking` live trace** with persistent **`Split | Merged`** toggle (`Split` puts Tools on the left & streaming Thinking on the right; `Merged` interleaves chronologically; independent auto-scroll pauses when scrolled up), and integrated **Voice Mode** (`WS /ui/voice/realtime`).
  4. **`PIM` (`#/pim`)** — strictly read-only Agenda (active/next meeting highlight, today + 7d, staleness badge) and Inbox (unread count + envelope headers, zero write/reply/delete actions).
  5. **Full-Width `Sessions & Telemetry` (`#/sessions`, `SessionsView.svelte` + `SessionLiveModal.svelte`)** — Active agents strip alongside the **Last 5 Finished Agents** cards (`finished_agents`), aligned CSS Grid `Flat | Call Tree` turn table (`All | Sessions | One-Offs`) with fixed-width monospace token/cost block and on-demand `local-router` sub-request drill-down (`GET /ui/telemetry/turns/{call_id}/requests`), plus strictly read-only cookie-only live viewers for running Dagu jobs (`GET /ui/sessions/live/dagu/{dag_name}/{run_id}`) and active `lifeos-ops` / `principal-chat` RPC traces (`GET /ui/sessions/live/rpc/{session_name}` + SSE `"session_live"`).
  6. **4-Tab `HostDrawer` (`HostDrawer.svelte`, replaces `SystemDrawer.svelte`)** — **Inference** (GPU VRAM/thermals, backends, S3 hook, 24h KPIs + compact `Model → Agent` usage mirror), **Processes** (systemd units + cgroup trees), **Devices** (GSConnect paired devices + allowlisted Quick Actions via `POST /ui/devices/{id}/action`), and **System Ops** (`/dagu`, Router, Pulse, Syncthing links, Sign Out).
