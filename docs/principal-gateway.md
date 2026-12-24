# Principal Gateway (`mypai-gateway`, `:22085`)

Deterministic, fail-closed, channel-agnostic I/O hub between the principal (human) and MyPAI (`omp`, `agy`, `lifeos`, Pulse, and Dagu), plus the **Turn Telemetry** collector and **Principal Work Board** orchestrator.

> For full CLI examples, `principal-mcp` tool schemas, HTTP API endpoints, Signal slash commands, PostgreSQL DDL/resets, and verified GNOME Shell 51.1 / Signal formatting tables, see [Gateway Reference](gateway-reference.md).

---

## 1. Architecture & Core Pillars

`mypai-gateway` (`127.0.0.1:22085`, `bin/mypai-gateway` — replaces retired `bin/mypai-principal-gateway`) isolates external messaging transports behind a single authenticated local Starlette ASGI service (`src/mypai/gateway/app.py`, `api.py`) running in `mypai-io.slice` (`mypai-gateway.service`). Agents and workflows never speak to Signal directly or load an LLM just to route commands:

- **Fail-closed security & authentication:** Binds strictly to `127.0.0.1:22085`. `GET /health` is public; `/ui*` and `/dagu*` enforce gateway-only UI session authentication (`PRINCIPAL_GATEWAY_UI_PASSWORD`, failing closed with `503` if unset and returning `401` to sandboxed agents with `PRINCIPAL_GATEWAY_TOKEN`). All `/v1/*` and `/internal/board/*` routes enforce Bearer authentication (`PRINCIPAL_GATEWAY_TOKEN` via `hmac.compare_digest`, failing closed with `503` if unset), while bridge-only callback routes (including `POST /v1/ui/tickets` and all data-bearing `/v1/mood*` routes) isolate `mypai-desktop-bridge` / `mypai-attention` behind a separate `0600` `callback.token` (`403` to `PRINCIPAL_GATEWAY_TOKEN` callers, `401` when unauthenticated; `POST /v1/mood/reviews/trigger` is dual-token and strictly non-PII). Inbound Signal events are restricted to a single allowlisted `SIGNAL_OWNER_UUID` (dropping unknown senders, group chats, typing/receipt/story envelopes, and self-echoes).
- **Canonical runtime configuration (`config/gateway.yml`):** Deployed to `~/.config/mypai/gateway.yml` and passed via `--config`. `resolve_config_file()` resolves `--config` / `MYPAI_GATEWAY_CONFIG_FILE` → `~/.config/mypai/gateway.yml` with zero repo-path lookups and fails closed if missing or invalid. Secrets (`PRINCIPAL_GATEWAY_TOKEN`, `PRINCIPAL_GATEWAY_UI_PASSWORD`, `SIGNAL_OWNER_UUID`, `DAGU_AUTH_BASIC_PASSWORD`) live in RAM-only `%t/sandbox-ctl/mypai.env` (`GH_TOKEN` and `HF_TOKEN` are stripped from the gateway environment; `PRINCIPAL_GATEWAY_UI_PASSWORD` is injected strictly into `services.mypai-gateway.secrets` in `mypai.yml`, never into `general.secrets` or agent sandboxes).
- **Channel-agnostic transport abstraction:** Unified informs, asks, approvals, cross-sandbox attachments, Hybrid Mood Review polls, and multi-surface chat turns run against the `ChannelAdapter` protocol (`src/mypai/gateway/channels/base.py`), implemented by pure `signal-cli` JSON-RPC + SSE `SignalChannel` (`:20888`) alongside `SyncthingInboxWatcher` (`~/device/inbox`).
- **Deterministic zero-LLM fast paths:** Emoji reactions (disambiguated via `principal_message_refs`), swipe-replies, slash commands (`inbound_commands.py` incl. `/mood`), bare single-approval shortcuts, pure mood shorthand (`E+2 MT-1`), native poll votes, inbound read receipts, non-image attachment staging, and Hybrid Mood Review (`mood.py`, `mood_signal.py`) resolve directly in Python + PostgreSQL without waking any LLM.
- **PostgreSQL durability (`:5432`, `mypai_gateway`):** Unified `principal_informs`, `principal_attachments`, `principal_message_refs`, `principal_gateway_state`, `principal_approvals`, `principal_asks`, `principal_ui_sessions`, `principal_gateway_events`, `principal_chat_turns`/`principal_chat_summaries` (`008_phase8_unified_io.sql`), `principal_turn_telemetry` (`009_phase9_turn_telemetry.sql`), `board_cards` / `board_evidence_packs` / `board_events` (`010_phase9_work_board.sql`), `urgency` / `privacy_scope` / `stage_routes` / `validity_json` (`011_phase12_attention_and_hybrid_board.sql`), `validity_calibration` (`013_phase13_validity_calibration.sql`), and `mood_reviews` (`014_phase16_mood_reviews.sql`) persist in PostgreSQL with RFC 9562 prefixed UUIDv7 IDs (`IN-`, `AK-`, `AP-`, `AT-`, `CL-`, `WK-`, `EP-`, `PL-`, `TN-`, `MR-` with trailing-4-hex fail-closed handles) and unified `LISTEN request_resolved` wakeups (`LifecycleEngine`).

```mermaid
flowchart LR
    subgraph Callers["Local Callers (:22085 + Bearer Token)"]
        MCP["principal-mcp\n(omp / agy)"]
        CLI["principal-{inform,approval,ask,chat,mood}\n(--from-dagu)"]
        Wrappers["llm-call · local-media · omp-call\nagy-call · shims · board-stage"]
        Hooks["OmpHooksBridge / PrincipalIoExtension\n& Dagu (:22080)"]
    end

    subgraph GW["mypai-gateway (127.0.0.1:22085)"]
        API["Starlette API + BearerAuthMiddleware\n(/ui · /dagu/* · /v1/* · /internal/board/* · callback.token)"]
        Router["InboundRouter\n(7-level ladder · 5s grace · 2.5s/8s coalescer)"]
        Engine["PrincipalRoutingEngine + DecisionEngine\n(Urgency x Channel · decisions.py · delivery.py · Call-Hold)"]
        Mood["MoodReviewEngine + MoodSignalWizard\n(0-LLM · MR-uuidv7 · State.ts · /ui/mood* · /v1/mood*)"]
        Board["BoardService + BoardDispatcher\n(6-class error router · WIP · DecisionEngine)"]
        Sessions["NamedSessionManager\n(principal-chat · lifeos-ops · TN- turns · form_bridge)"]
        InfBridge["InferenceEventBridge\n(:21080/v1/events -> UiEventBus 'inference')"]
    end

    subgraph Transports["State, Desktop & Transports"]
        PG["PostgreSQL (:5432, mypai_gateway)\npgvector · pgroonga · mood_reviews · LISTEN/NOTIFY"]
        Bridge["mypai-desktop-bridge\n(desktop-bridge.sock · GNOME 51.1 · mypai-attention --mood · mypai-capture · GSConnect · /system)"]
        Sig["signal-cli (:20888 JSON-RPC + SSE)"]
        Sync["SyncthingInboxWatcher\n(~/device/inbox)"]
        Media["local-router (:21080)\nSherpa STT · Kokoro TTS · Embeddings · /v1/events SSE"]
        Dagu["Dagu v2.31.1 (:22080)\n7 queues · 23 DAGs · hitl-smoke · dagu:// callbacks"]
    end

    MCP & CLI & Wrappers & Hooks --> API
    API --> Engine & Board & Mood
    Sig -- "SSE (Last-Event-ID)" --> Router
    Sync -- "watchfiles" --> Router
    Router --> Engine & Board & Mood & Sessions & Media
    Router -- "/workflow & /status" --> Dagu
    Board -- "REST enqueue / reconcile" --> Dagu
    Engine & Mood <--> Bridge
    Engine & Board & Mood & Sessions --> PG
    Engine -- "dagu:// callback" --> Dagu
    Engine & Mood & Sessions --> Sig
    Media -- "SSE /v1/events" --> InfBridge
```

---

## 2. Inbound Priority Ladder (`InboundRouter`)

Every allowlisted, deduplicated inbound Signal event passes through `InboundRouter.handle_event()` (`src/mypai/gateway/inbound.py`) in strict priority order (steps 1–5 execute in `0 ms` with zero LLM cost):

| Priority | Trigger | Timing | Behavior |
| :---: | :--- | :---: | :--- |
| **1** | Emoji reaction (`👍`/`✅` or `👎`/`❌`) on pending approval or interactive board inform `sent_ts` | `0 ms` | Atomically resolves approval (`signal:reaction`) or board triage (`plan_approval`, `review_ship`, `idea_promote`) and sends 1-line outcome; never wakes LLM |
| **1b** | Native Signal poll vote (`pollVote`) | `0 ms` | Records vote in `principal_asks` or advances the `/mood` self-cleaning wizard (`remoteDelete` with `terminate_poll` fallback; Evening multi-select habits + `✅ Save & Finish`, Morning single-select) |
| **2** | Swipe-reply (quote) on pending approval `sent_ts` or active mood `signal_poll_ts` | `0 ms` | For approvals: leading `y/yes/ja/ok/approve` or `n/no/nein/deny` resolves (`signal:reply`) with trailing text as `note`; other text forwards with `approval_context`. For active mood polls: applies signed shorthand or attaches verbatim note on `signal_step` (`📝` reaction) without routing to chat |
| **3** | Slash command (`/...`) | `0 ms` | Deterministic handler (`/mood`, `/board`, `/approve`, `/deny`, `/status`, `/ps`, `/workflow`, `/system`, `/abort`, `/close`, `/new`, `/queue`, `/dnd`, `/approvals`) |
| **4** | Bare single-approval shortcut or pure mood shorthand | `0 ms` | `y/yes/ja` / `n/no/nein` resolves single `normal`-risk approval (`<= 300 s`); pure mood shorthand (e.g. `E+2 MT-1` while a mood review is active) merges ratings (`✅`) without hijacking normal unquoted prose |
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
| **`low`** | Quiet Attention Queue / News + Status Pad badge only (zero banner) | Quiet Attention Queue / News + Status Pad badge only (zero Signal ping) | Quiet Attention Queue / News + Status Pad badge only |
| **`normal`** | Single active channel (`desktop` banner unless `sticky_messenger`, then `messenger`) | `messenger` (Signal) if `!silent` | **Quiet Attention Queue only — NO later presence auto-flush** |
| **`urgent`** | `cc_both` (Desktop visual banner + Signal; muted audio if `phone_call_active`) | Signal (bypasses silent hours when `high_risk_bypass_silent_hours: true`; Desktop visual-only if unlocked) | Bypass silent hours per `high_risk_bypass_silent_hours`; otherwise Attention Queue |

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
- **Chat Live Trace SSE (`chat_thinking_delta` & enriched `chat_tool_status`):** `PrincipalChatController._handle_rpc_frame()` streams bounded thinking deltas (`chat_thinking_delta`, `<= 1024` chars per chunk, `16_384` turn cap) and structured tool lifecycle frames (`chat_tool_status` with `tool_call_id`, `duration_ms`, and length-capped `args_preview <= 240` / `partial_output <= 400` / `result_preview <= 400` scrubbed via `redact_trace_preview()`) over `/ui/events` and `/v1/chat/stream`.
- **`omp` `formDialog` & RPC UI bridge (`src/mypai/gateway/form_bridge.py`, `chat_forms.py`):** When `lifeos --rpc-ui` exports `MYPAI_RPC_FORM_BRIDGE=1`, `PrincipalIoExtension.ts` skips intercepting `ask` so `omp`'s native `AskTool` emits `extension_ui_request` (`method="form"`). `PrincipalChatController` routes single-field prompts and desktop-capable multi-field dialogs through `PrincipalRoutingEngine.route_ask()` (walking multi-field forms sequentially as Signal polls when mobile), returning `extension_ui_response`.

---

## 5. Multimodal Delivery & Signal UX

### Signal Transport (Pure `:20888` JSON-RPC + SSE)

- **Inbound SSE (`:20888/api/v1/events`):** Persistent connection sending `Last-Event-ID` on reconnect, with jittered exponential backoff (`1 s → 30 s`), parsing messages, reactions, quotes, poll votes, `receiptMessage` (`isRead: true` → marks `principal_informs.read_at` and closes GNOME banners), `previews`, and `mentions`.
- **Serialized outbound JSON-RPC (`:20888/api/v1/rpc`):** Single-worker `asyncio.Queue` invokes native `signal-cli 0.14.10+` JSON-RPC (`listAccounts`, `send` with RFC 2397 `data:` attachments, `editTimestamp`, `previewUrl`/`previewTitle`/`previewDescription`/`previewImage`, `voiceNote`, `viewOnce`, `noUrgent`, `quoteTimestamp`, `textStyle` from UTF-16 Markdown parser, `sendReaction`, `sendTyping`, `sendReceipt`, `remoteDelete`, `getAttachment`, `sendPollCreate`, `sendPollTerminate`).
- **In-place edits & cross-channel sync:** Resolving an approval or text ask via UI, Desktop, or `DecisionEngine` edits the original Signal bubble in place (`editTimestamp`). Desktop/UI inform reads reflect on Signal via `signal.inform_read_action: edit | react | none` (default `edit`). Native Signal polls honor `signal.ask_cleanup: remote_delete | terminate | none`.

### Gateway-Native TTS (`voice_text`), Pillow Preview Cards & Inline Vision (`👀`)

- **Gateway-native TTS (`voice_text`):** `POST /v1/informs`, `principal_inform`, and `principal-inform --voice-text` (incl. `--from-dagu`) synthesize audio via `local-router` (`:21080/v1/audio/speech`, logical alias `tts`, `X-Client-Id: mypai`, pipe-only `wav`/`mp3`/`opus` transcoding & automatic DE/EN voice routing) and deliver as native Signal `--voice-note` (`voiceNote: true`).
- **Pillow PNG cards (`card_renderer.py`):** Renders `UiSurface` (`render_preview_card: true`), `link_preview` thumbnails, Work Board Evidence Pack headers, and the resident GNOME status pad card in pure Python (`pillow`) without any headless browser.
- **Inline vision & removable `👀`:** `PrincipalChatController` encodes staged `image/*` attachments (up to `MAX_INLINE_IMAGE_BYTES = 10 MiB` each) into `omp` RPC `ImageContent` frames and adds/removes `👀` via JSON-RPC `sendReaction`.

### Signal Formatting Highlights

- **Executive abstract above the fold:** Keep summaries concise at the top (before Signal's ≈750–800-char / ~18-line "Weiterlesen" fold) and place long logs, tables, or diffs inside `||spoiler||` (`--spoiler` or `<details><summary>...</summary>...</details>`).
- **Clickable loopback URLs:** Always use `http://127.0.0.1:<port>/...` (Signal Desktop skips `http://localhost:<port>/...` linkification; `[label](url)` renders as `label (url)`).
- **LifeOS `◆` sanitization & badges:** `sanitize_signal_text()` replaces leading `◆` (`U+25C6`) with `💎`; approval IDs attach source/risk badges directly (`🟡 **AP-75⚡**`, `🔴 **AP-76🏠**`, `🟢 **AP-78☁️**`).

---

## 6. GNOME Desktop Bridge (`mypai-desktop-bridge`), `mypai-attention`, `mypai-capture` & `/system` Ops

`~/.local/bin/mypai-desktop-bridge` (`src/mypai/desktop/bridge.py`) runs as an unsandboxed host companion unit in `mypai-io.slice` with **zero keyring or `org.freedesktop.secrets` access**:

- **Socket & `0600` `callback.token` isolation:** Exposes a `0600` Unix socket at `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` inside `RuntimeDirectory=mypai/desktop-bridge` (`expose_sockets` mounts that directory exclusively into `mypai-gateway`). On startup, `write_callback_token()` atomically writes a per-launch `0600` `callback.token` next to the socket. `BearerAuthMiddleware` restricts the bridge callback routes (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/desktop`, `/v1/presence/mobile`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) and all data-bearing `/v1/mood*` routes (`GET /v1/mood`, `POST /v1/mood/reviews`, `PATCH /v1/mood/reviews/{id}`, `POST /v1/mood/reviews/{id}/{submit,cancel}`) exclusively to `callback.token`, returning `403` to callers using the general `PRINCIPAL_GATEWAY_TOKEN` (`401` when unauthenticated).
- **Event-driven D-Bus presence, GSConnect & systemd/cgroup/sysfs inspection:** `DesktopDbusBackend` subscribes to `org.gnome.ScreenSaver.ActiveChanged`, Mutter `IdleMonitor` watches, and `dconf`/Gio DND notifications (zero 5 s polling) to push `POST /v1/presence/desktop`, while `src/mypai/desktop/gsconnect.py` monitors GSConnect telephony/battery/reachability (`PropertiesChanged` / `ObjectManager`, `NO_AUTOSTART`, zero `org.freedesktop.secrets`) and pushes `POST /v1/presence/mobile`. `src/mypai/desktop/inspector.py` serves `GET /v1/mypai` (`mypai.target` and `local-inference.target` units, slices, timers with target-prefix filtering), `GET /v1/proc` (`mypai.slice` and `local-inference.slice` cgroup process trees), `GET /v1/inference-host` (pure-`sysfs` `/sys/class/drm` GPU VRAM/temp/busy + S3 sleep hook status, zero ROCm/KFD ioctl interference), and `GET /v1/devices`, all proxied at `:22085/v1/{mypai,proc,inference-host,devices}`. Additionally, Bearer-authenticated read-only `GET /v1/workflows/dags` (`?prefix=lifeos-`, backed by `DaguWorkflowTrigger.list_dags()`) lets `mypai-pulse` Vigil and Workflows v2 inspect live Dagu schedules/runs without holding `DAGU_AUTH_BASIC_PASSWORD`.
- **Two-state GNOME Shell 51.1 notifications, symbolic indicators & resident status pad:** Maintains a persistent `dbus_fast.aio.MessageBus` connection so GNOME Shell unicasts `ActionInvoked` and `NotificationClosed`. Interactive requests use `Urgency.CRITICAL`, `StatusPadController` maintains a debounced low-urgency resident status pad (`Open UI`, `Attention` → `mypai-attention` / `/ui#triage`, `DND Toggle` + Pillow card), and `open_ui:<path>` actions call `POST /v1/ui/tickets` and `xdg-open http://127.0.0.1:22085/ui/auth?ticket=...`. `format_for_desktop()` strips color-circle emojis from GNOME titles and bodies (avoiding GNOME Shell's ~96px title emoji scaling), replacing them with Freedesktop symbolic icons (`dialog-error-symbolic`, `dialog-warning-symbolic`, `dialog-question-symbolic`) and clean text tags (`[HIGH]`, `[ACTION]`), a `<= 40`-char plain title, and a `<= 60`-char line-1 punchline followed by `• ` details (`<= 360` chars).
- **Native GTK4/Libadwaita Quick-Attention & Mood GUI (`bin/mypai-attention` / `src/mypai/desktop/attention_gui.py`):** Launched in `<200 ms` from the Status Pad `Attention` button, CLI `mypai-attention [--mood [evening|morning]]`, or `mypai-attention.desktop`. Renders an `Adw.ViewStack` (`Queue` | `Mood`) driven by an `Adw.ViewSwitcher`: `Queue` shows open approvals, asks, Work-Board gates, and a pinned active Mood Review card with 1-click inline actions (**Approve / Deny / Answer / Preview Plan / Open Mood Form / Open WebUI**); `Mood` fetches bridge-only `/v1/mood*` via `callback.token` (`resolve_attention_token()`) and renders all grouped dimensions at once (3×4 Evening or 2-dim Morning) with 6 `Gtk.ToggleButton` pills (`-3..-1, +1..+3`, zero excluded), optional per-dimension & session `Gtk.Entry` notes, `Gtk.CheckButton` habits (`K`, `W`, `A`), atomic `Save Review` (`State.ts` commit + `mood-md` banner), and `Cancel`. All GTK imports remain strictly lazy for headless `--json` and unit tests (`tests/unit/test_attention_gui.py`).
- **Opt-in Principal-assisted visual capture (`bin/mypai-capture` / `src/mypai/desktop/capture.py`):** Invokes GNOME's native `org.freedesktop.portal.Screenshot.Screenshot` over host session D-Bus with `interactive = true`, so GNOME always presents its interactive window/area selection dialog to the Principal (zero silent screen-capture inside any sandbox). Stages the confirmed PNG to `--out scratch/...` or uploads it to Gateway `AttachmentStore` (`--upload` → `AT-<uuidv7>`).
- **Hardened `/system` ops (`SystemOpsManager`, `src/mypai/desktop/system_ops.py`):** Opt-in via `--enable-system-ops` and fixed `--upgrade-source` (`${LAUNCHER_INSTALL_SOURCE}`, dev-repo checkout or `/usr/share/mypai`; default OFF → `403`). Restricts operations to `ALLOWED_RESTART_UNITS` (`mypai*`, `signal`, `syncthing`, `local-inference.target`, and `local-*.service`) and `ALLOWED_UPGRADE_TARGETS` (`mypai`, `signal`, `syncthing`, `local-inference`, `all`). Runs host preflight via isolated `python -I` host `sandbox-ctl`, computes a SHA-256 `preflight_digest`, opens a mandatory `HIGH-RISK` (`cc_both`) approval, verifies the digest to block TOCTOU edits, and executes inside a detached `systemd-run --user` transient unit (`mypai-sysop-*`; in `/usr/share/mypai` AUR mode, performs manifest-reinstall-only without git preflight). Agent API requests require `system_ops.allow_agent_requests: true` and `X-MyPAI-Peers-Role: admin`.

---

## 7. Turn Telemetry (`009_phase9_turn_telemetry.sql`)

Stateless wrappers (`llm-call`, `local-media`, `omp-call`, `agy-call`, `claude-shim`, `codex-shim`) record ephemeral one-off turns without touching `local-router.py` or blocking callers:

- **Schema, TTL & stale-running reaper:** `src/mypai/gateway/migrations/009_phase9_turn_telemetry.sql` creates `principal_turn_telemetry` keyed by `call_id TEXT PRIMARY KEY` (`CL-<uuidv7>` / `CL-xxxx` short handle) with `parent_call_id` (indexed for call-tree assembly), `source`, `caller_type`, `client_id`, `lane` (`local|cloud`), `runner`, `model`, `session_id`, `status` (`running|done|error|cancelled`), token counts (`input_tokens`, `cached_input_tokens`, `output_tokens`), `duration_ms`, `error_summary`, `metadata` JSONB, and `expires_at` (`7 days` default TTL). Gateway startup (`app.py`) and periodic `LifecycleEngine` ticks reap orphaned `status='running'` rows older than 15 minutes (`DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS = 900`, e.g. from `SIGKILL`'d hooks) to `cancelled` and publish a `"telemetry"` SSE update when rows are reaped; an hourly TTL prune deletes expired rows (`expires_at <= now()`). Test suites suppress live posting via `MYPAI_TELEMETRY_DISABLE=1`.
- **Endpoints (`src/mypai/gateway/routes/telemetry.py`):**

  - `POST /v1/telemetry/turns`: Bearer-authenticated monotonic UPSERT on `call_id` (merges `running` → `done`/`error` without regressing terminal status) and publishes a lightweight `"telemetry"` SSE event on `UiEventBus`.
  - `GET /v1/telemetry/turns`: Supports `?limit=50&source=&parent_call_id=&since=`.
  - `GET /v1/overview` / `GET /ui/overview`: Includes `oneoffs` (last 50 turns, plus `counts.oneoffs`), `counts.chat_turns` (non-system chat turns), and `active_runs` (`active_sessions`, `busy_sessions`, `running_turns`, `active_board_cards`, `total_running`) powering the 1-click HeaderBar Sessions/Telemetry pill.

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
- **Nightly signal harvesting (`lifeos-memory-consolidation`):** Step `harvest_gateway_signals` runs `bin/lifeos-signal-harvest` strictly locally on `mypai-dagu-local`, reads bounded 24h non-ephemeral Gateway events and completed cards (excluding `principal_turn_telemetry` noise), writes `$LIFEOS_CWD/MEMORY/HARVEST/YYYY-MM-DD.md`, and proposes at most **3** deduplicated `private_required` `Ideas` cards (`idempotency_key="harvest:<YYYY-MM-DD>:<slug>"`).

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
- **CSP-safe `System | Light | Dark` theme switcher:** `HeaderBar` provides a 3-state segmented toggle (`localStorage['mypai-color-scheme']`, defaulting to `'system'`). `web/src/main.ts` invokes `initTheme()` synchronously before Svelte mounts (zero inline `<script>`, preserving `script-src 'self'`), avoiding FOUC across both Light and Dark themes.
- **1-click HeaderBar active telemetry & bright green running indicators:** `HeaderBar` surfaces a live `Sessions · N running` / `active_runs` pill opening `SystemDrawer` directly to `Sessions` (`All | RPC | One-Offs`, `Call Tree`). All actively running sessions, board stages, chat turns, and inference jobs share a vivid emerald/green indicator style across Light and Dark modes.
- **Gateway-only UI sessions (`007_ui_sessions.sql`) & `X-CSRF-Token`:** `PRINCIPAL_GATEWAY_UI_PASSWORD: "kpxc://mypai/mypai@gateway-ui.localhost"` is injected strictly into `services.mypai-gateway.secrets` in `mypai.yml` (failing closed with `503` if unset). On boot, the SPA calls `GET /ui/session` (`Cache-Control: no-store`) to obtain its in-memory `csrf_token` (zero `<meta name="csrf-token">` or inline JS) and sends `X-CSRF-Token` plus strict same-origin `Origin` / `Sec-Fetch-Site: same-origin` on every mutating request (`POST`/`PATCH`/`DELETE`), logging mutations to `principal_gateway_events` (`event_kind="ui_action"`).
- **Zero-LLM Read-Only PIM Split (`src/mypai/gateway/pim.py`):** `PimSnapshotReader` reads `$LIFEOS_CWD/PIM/state/latest.json` via `(mtime_ns, size)` caching with zero LLM or write verbs. `GET /ui/pim` (UI cookie only) serves the read-only Agenda + Inbox view; Bearer routes (`GET /v1/pim/summary`, `/v1/overview`) expose strictly non-PII counts and status (`configured`, `stale`, `today_event_count`, `unread_count`, `in_meeting`, `next_event_in_minutes`). `LifecycleEngine` emits deduplicated calendar reminders (`source="pim-calendar"`, `principal_gateway_state` key `pim_reminded_events`) and updates soft `in_meeting` quiet presence without writing Pulse's `phoneCallFlagPath`.
- **Authenticated Realtime Voice Proxy (`WS /ui/voice/realtime`) & Dagu Proxy (`/dagu/*`):** `src/mypai/gateway/routes/voice.py` validates the UI cookie and strict same-origin `Origin` before `websocket.accept()`, optionally invokes GSConnect `media_pause` when `voice.auto_pause_mobile_media: true`, sends concise read-only PIM/Attention context in an initial `session.update`, and proxies frames to loopback `ws://127.0.0.1:21080/v1/realtime`. `src/mypai/gateway/dagu_proxy.py` reverse-proxies `/dagu/*` to `127.0.0.1:22080/dagu/*` with server-side `Authorization: Basic`.
- **Content-First 6 Views + Slide-Over System Drawer:**

  1. **`Attention`** *(default)* — prioritized queue (`GET /ui/attention`, live SSE) with a compact active Mood Review banner (`Open Mood Form` → `#/mood`), human titles + short handles (`AP-`, `AK-`, `WK-`), inline Approve/Deny/Answer/`UiSurface` forms, Plan Preview modal (`GET /ui/approvals/{id}/plan`), and clickable Tool Call-Tree drawer links.
  2. **`Board`** — Hybrid Work-Board columns, `privacy_scope` badges, structured revision controls (`adjust`/`extend`/`replan`), sandboxed `diff.html` iframe (`sandbox="allow-scripts"`), and **Validity Gate Calibration** panel (`GET /ui/board/validity-calibration` backed by `013_phase13_validity_calibration.sql`).
  3. **`Chat`** — `principal-chat` SSE timeline, attachment previews, **1-click "Capture Screen"** (`POST /ui/capture` → host GNOME portal `mypai-capture --upload` → `AT-<uuidv7>`), toggleable **Live Trace** (`Tools & Thinking`) sub-overlay (`localStorage['mypai-chat-trace']`, displaying live `chat_thinking_delta` + secret-scrubbed `chat_tool_status` args/results + 1-click **Open Call Tree ↗**), and integrated **Voice Mode** (`WS /ui/voice/realtime`, live VAD meter, barge-in cancel, transcripts, and **Continue in Chat** handoff).
  4. **`PIM`** — strictly read-only Agenda (active/next meeting highlight, today + 7d, staleness badge) and Inbox (unread count + envelope headers, zero write/reply/delete actions).
  5. **`Activity`** — Unread/All filterable `principal_informs` feed with emoji reactions, attachment previews, `work_complete` toggle, and collapsible Gateway Audit log drawer.
  6. **`Mood` (`#/mood`, `MoodView.svelte`)** — Hybrid Zero-LLM Mood Review with `Evening Review` (12 dimensions in 3×4 blocks: `E·MT·FK·PR`, `M·UR·TP·AN`, `AU·SE·ST·SZ` + habits `K`, `W`, `A`) and `Morning Review` (2 dimensions: `SC`, `E` + habit `A`), collapsible PIM recap, 6 tactile toggle pills (`-3..-1, +1..+3`, never `0`, clicking active pill clears), per-dimension & session notes, live SSE `"mood"` sync (without clobbering focused inputs), copyable `mood-md` commit result, and read-only recent `mood-md` history.
  7. **Slide-Over System Drawer** — **Sessions** (`All | RPC | One-Offs` + `Flat | Call Tree`), **Inference** (GPU VRAM/thermals, backends, S3 hook, 24h KPIs), **Processes** (systemd units + cgroup trees), **Devices** (GSConnect paired devices + allowlisted Quick Actions: Ping, Ring, Pause Media, Share URL/Text via `POST /ui/devices/{id}/action`), and **System Ops** (`/dagu`, Router, Pulse, Syncthing links, Sign Out).

![MyPAI Control Plane — Attention Queue & Active Mood Review Banner](assets/screenshots/webui-attention-dark.png)

---

## 10. Hybrid Zero-LLM Mood Review (`MoodReviewEngine`, `MoodSignalWizard` & Privacy Boundary)

`MoodReviewEngine` (`src/mypai/gateway/mood.py`, `mood_db.py`, `mood_schemas.py`) and `MoodSignalWizard` (`src/mypai/gateway/mood_signal.py`) deliver Morning (`SC`, `E` + habit `A`) and Evening (12 dimensions in 3×4 blocks + habits `K`, `W`, `A`) reviews across Signal, WebUI (`#/mood`), and GTK4 `mypai-attention --mood` with **zero LLM calls**:

- **Runtime `MoodProtocol.md` parsing & `State.ts` fallback:** Configured under `mood:` in `config/gateway.yml` (`protocol_path`, `state_tool_path`, `review_ttl_hours: 12`, `signal_notify_on_trigger: true`). Parses questions and `−`/`+` anchor labels dynamically (mtime-cached, read-only) from private `MoodProtocol.md` without storing private wording in the repo, falling back cleanly to `State.ts`'s public-safe metadata when absent.
- **PostgreSQL draft lifecycle (`014_phase16_mood_reviews.sql`, `MR-<uuidv7>`):** Active drafts live in `mood_reviews` with a partial unique index allowing concurrent active `evening` and `morning` reviews (`12 h` TTL, `< 06:00` local previous-day `journal_day` attribution on evening reviews). Ratings strictly enforce `{-3, -2, -1, 1, 2, 3}` (`0` rejected with `422`), empty submits are rejected (`422`), and `submit` commits atomically via `asyncio.create_subprocess_exec` (`bun <state_tool_path> log|reset|mood-md`, `timeout=15.0`, strict code allowlists, NUL/newline-sanitized notes).
- **Self-cleaning Signal `/mood` wizard, scheduled triggers & GNOME Status Pad:** Signal posts one dimension poll (`["+3", "+2", "+1", "-1", "-2", "-3", "Skip"]`) at a time, immediately `remoteDelete`s (fallback `terminate_poll`) the answered poll before advancing, and uses a multi-select Habits poll with `✅ Save & Finish` for Evening (`allow_multiple=True`) and single-select for Morning. Quote-replies on the active poll attach notes/shorthand and pure shorthand lines (`E+2 MT-1`) merge directly without hijacking unquoted `principal-chat` prose. At 07:30 (`morning-review.yaml`, `cron-local`) and 22:00 (`evening-review.yaml`, `exec-local` with deterministic `fetch_pim_snapshot`), Dagu calls trigger-only `POST /v1/mood/reviews/trigger` (DND/silent-hours-aware; returns strictly non-PII `MoodTriggerResponse`). When any Mood Review is active, GNOME's resident Status Pad surfaces a non-PII active Mood badge (`Mood: N active`) plus a 1-click `Mood Check-In` action launching `mypai-attention --mood` (also bindable to `Super+Shift+M` via `bin/mypai-hotkey-setup --install`).
- **Fail-closed privacy isolation:** Data-bearing `/v1/mood*` routes require host `0600` `callback.token` (`PRINCIPAL_GATEWAY_TOKEN` receives `403`, unauthenticated receives `401`); `/ui/mood*` requires UI cookie (+ CSRF on writes); `/v1/overview` exposes only non-PII `mood: {enabled, active_count, active_kinds}`. Cross-surface edits broadcast SSE topic `"mood"` and automatically advance or clean up open Signal polls.

![MyPAI Hybrid Mood Review — Dark Theme](assets/screenshots/webui-mood-dark.png)

![MyPAI Hybrid Mood Review — Light Theme](assets/screenshots/webui-mood-light.png)
