# Phase 8 Design Specification — Unified Principal I/O, A2UI, Signal JSON-RPC & Multi-Surface Chat

Locked via `/grill-me` against [todo.md](todo.md), [a2ui-design-plan-notes.md](a2ui-design-plan-notes.md), and the live Phase 7 codebase.

---

## 1. Locked Architectural Decisions & Naming Normalization

### Core Primitives & Channel Taxonomy

All agent-to-principal I/O consolidates onto three channel-neutral primitives (`inform`, `ask`, `approval`) and three orthogonal channel fields:

- **`target_channel`** (caller intent): `"auto" | "messenger" | "desktop"` (default `"auto"`).
- **`routing_target`** (actual delivery sink): `"desktop" | "messenger" | "cc_both" | "deferred" | "parked" | "suppressed" | "controller:<name>"`.
- **`source_channel`** (inbound turn/read origin): `"messenger" | "ui" | "terminal" | "api" | "syncthing"`.

| Primitive | HTTP API | MCP Tool (`principal-mcp`) | CLI Binaries | ID Format (Full / Short) |
| :--- | :--- | :--- | :--- | :--- |
| **Inform** | `POST/GET /v1/informs`, `DELETE /v1/informs/{id}`, `POST /v1/informs/{id}/read`, `POST /v1/informs/{id}/react` | `principal_inform` | `bin/principal-inform`, `bin/workflow-inform` | `IN-<uuidv7>` / `IN-<last4>` (e.g. `IN-affe`) |
| **Ask** | `POST/GET /v1/asks`, `GET/DELETE /v1/asks/{id}`, `POST /v1/asks/{id}/answer` | `principal_ask_question` | `bin/principal-ask` | `AK-<uuidv7>` / `AK-<last4>` (e.g. `AK-9c2d`) |
| **Approval** | `POST/GET /v1/approvals`, `GET/DELETE /v1/approvals/{id}`, `POST /v1/approvals/{id}/resolve` | `principal_request_approval` *(renamed from `principal_ask_approval`)*, `principal_list_approvals` | `bin/principal-approval`, `bin/workflow-approval` | `AP-<uuidv7>` / `AP-<last4>` (e.g. `AP-3b7e`) |
| **Attachment** | `GET /v1/attachments/{id}`, `GET /ui/attachments/{id}`, `POST /ui/chat/attachments` | — | — | `AT-<uuidv7>` / `AT-<last4>` |
| **Chat** | `GET/POST /v1/chat/turns`, `GET /v1/chat/stream` | — | `bin/principal-chat` *(terminal REPL + `--once`)* | `BIGSERIAL` (`principal_chat_turns.id`, monotonic cursor) |

**ID Scheme (`src/mypai/gateway/ids.py`):**

- **Addressable entities (`IN-`, `AK-`, `AP-`, `AT-`):** Prefixed RFC 9562 sortable **UUIDv7** (`uuid.uuid7()` on Python 3.14 with a stdlib-only 3.10+ fallback). Because UUIDv7's leading 48 bits are the millisecond timestamp, short display badges and slash-command handles (`/approve affe` or `/approve AP-affe`) use the **trailing 4 random hex chars** (`id[-4:]`), failing closed and asking for 6 chars if two open items ever collide.
- **Append-only internal logs (`principal_chat_turns`, `principal_chat_summaries`, `principal_gateway_events`):** Keep `BIGSERIAL PRIMARY KEY` for compact storage, strict intra-millisecond ordering, and monotonic cursor pagination (`?before_id=<int>`).

Retired cleanly in `M1` (no dual-source aliases): `/v1/notifications`, `/v1/deferred`, `/v1/conversations`, `/v1/conversations/start`, `principal_notify`, `principal_start_conversation`, `bin/principal-notify`, `bin/workflow-notify`, `a2ui` request alias (standardize on `ui_surface`).

### Full Phase 8 Naming Cleanup

- **`M0` (zero behavior change):**
  - `src/mypai/gateway/ui.py` → `overview.py` (avoids collision with `routes/ui.py`).
  - `src/mypai/gateway/router.py` → `inbound.py` (avoids homonym collision with `routing.py`; `M3` extracts `inbound_commands.py`).
  - `src/mypai/gateway/formatting.py`: `format_for_gnome` / `resolve_gnome_icon` / `GNOME_*` → `format_for_desktop` / `resolve_desktop_icon` / `DESKTOP_*`.
  - Event serialization: expose `caller_type` uniformly across DB, `/v1/overview`, and `ui_assets/` JS.
  - **`src/` layout consolidation (pulled forward from Phase 9 `M1`):** move `omp/agent/extensions/` → `src/omp-extensions/` (updating `mypai.yml` with clean `rm -rf` before copy, `tsconfig.json`, `Makefile`, `AGENTS.md`, `docs/host-topology.md`) and `bin/claude-shim.py` → `src/mypai/cli/claude_shim.py` (with thin `bin/claude-shim` launcher installed to `~/.local/bin/claude`).
- **`M1` (clean-break primitive & presence alignment):**
  - `polls.py` / `PollService` / `PL-` / `parked_polls` / `resumed_polls` / `signal.poll_cleanup` → `asks.py` / `AskService` / `AK-<uuidv7>` / `parked_asks` / `resumed_asks` / `signal.ask_cleanup`; unify `approvals` onto `AP-<uuidv7>` (dropping `principal_approval_seq`).
  - `PresenceConfig` & `presence.py`: `mobile_silent_hours` → `messenger_silent_hours`, `mobile_burst_dnd` (`MobileBurstDndConfig`) → `messenger_burst_dnd` (`MessengerBurstDndConfig`), `last_mobile_input_at` → `last_messenger_input_at`, `is_mobile_silent()` → `is_messenger_silent()`, `force_signal` → `force_messenger`, preferred channel `"desktop" | "messenger"`.
  - `desktop_answers` → `form_answers`; desktop bridge `defer:` → `park:`; `SessionSendRequest.timeout_s` → `timeout_seconds`.
  - Env vars: consolidate on `MYPAI_CALLER_SOURCE` and `MYPAI_PRINCIPAL_ROUTING`.
  - CLI flags uniform across `bin/principal-{inform,ask,approval}`: `-f/--file`, `--target-channel`, `--ttl-seconds` (keep `--ttl` alias), `--on-timeout`, `--max-parked-seconds`, `--voice-text` + `--voice`.
  - Top-level body `session_id`, `session_title`, `session_name` (headers as fallback only; stop duplicating into `metadata.session_*`).
- **`M4` (chat alignment):**
  - `LifeOSChatController` → `PrincipalChatController`; wake-context labels `"Signal session"` → `"chat session"`.
  - Terminal chat CLI named `bin/principal-chat`.
- **Deferred intentionally to Phase 9 / 10:** `dagu:` provenance strings in `workflow-*` (Phase 9 `M1`); `whisper_*` → `stt_*`, `/v1/mypai` & `/v1/proc` → `/v1/host/{units,procs}`, `router_base_url` → `inference_base_url` (Phase 10 `M1`/`M3`).

---

## 2. Database Migration (`008_phase8_unified_io.sql`)

Landed once at the start of `M1` before parallel `/swarm` waves. Idempotent in-place migration preserving existing `principal_chat_turns`, `principal_chat_summaries`, and `principal_ui_sessions` (Principal also approved a clean DB reset fallback if ever needed during upgrade).

### New Tables

1. **`principal_informs`** *(replaces and drops `principal_deferred_notifications` and `principal_conversation_seeds`, migrating open rows)*:
   - `id TEXT PRIMARY KEY` (`IN-<uuidv7>`)
   - `idempotency_key TEXT UNIQUE`
   - `source TEXT NOT NULL`, `caller_type TEXT`, `llm TEXT`, `session_id TEXT`, `session_title TEXT`
   - `tier TEXT NOT NULL DEFAULT 'info' CHECK (tier IN ('work_complete', 'alert', 'info'))`
   - `title TEXT`, `body TEXT NOT NULL`, `fields JSONB NOT NULL DEFAULT '[]'::jsonb`
   - `ui_surface JSONB`
   - `interaction_mode TEXT NOT NULL DEFAULT 'none' CHECK (interaction_mode IN ('none', 'confirm', 'reactions'))`
   - `reaction_actions JSONB NOT NULL DEFAULT '{}'::jsonb` (emoji → typed action object)
   - `follow_up JSONB` (default action for 👍 in `confirm` mode)
   - `conversation_seed JSONB` (passive reply context: `{topic, context_ref, system_hint}`)
   - `attachments JSONB NOT NULL DEFAULT '[]'::jsonb` (ordered list of `principal_attachments.id`)
   - `link_preview JSONB` (`{url, title, description, thumbnail_attachment_id?}`)
   - `render_preview_card BOOLEAN NOT NULL DEFAULT FALSE`, `voice_note BOOLEAN NOT NULL DEFAULT FALSE`, `view_once BOOLEAN NOT NULL DEFAULT FALSE`, `no_urgent BOOLEAN NOT NULL DEFAULT FALSE`
   - `target_channel TEXT NOT NULL DEFAULT 'auto' CHECK (target_channel IN ('auto', 'messenger', 'desktop'))`
   - `routing_target TEXT NOT NULL`, `routing_reason TEXT NOT NULL`
   - `delivery_status TEXT NOT NULL DEFAULT 'delivered' CHECK (delivery_status IN ('delivered', 'queued_desktop', 'queued_messenger', 'suppressed', 'failed'))`
   - `read_at TIMESTAMPTZ`, `read_channel TEXT CHECK (read_channel IN ('desktop', 'messenger', 'ui', 'terminal'))`
   - `reacted_emoji TEXT`, `reacted_at TIMESTAMPTZ`, `reacted_channel TEXT`
   - `unread_timeout_seconds INT`, `unread_expires_at TIMESTAMPTZ`
   - `on_unread_timeout TEXT NOT NULL DEFAULT 'noop' CHECK (on_unread_timeout IN ('callback', 'escalate_messenger', 'noop'))`
   - `unread_timeout_action JSONB` (for `callback` / `session` dispatch), `unread_timeout_fired_at TIMESTAMPTZ`
   - `metadata JSONB NOT NULL DEFAULT '{}'::jsonb`
   - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `expires_at TIMESTAMPTZ`
   - Indexes: `idx_informs_unread_timeout ON (unread_expires_at) WHERE read_at IS NULL AND unread_timeout_fired_at IS NULL AND unread_expires_at IS NOT NULL`; `idx_informs_queued ON (delivery_status, created_at) WHERE delivery_status IN ('queued_desktop', 'queued_messenger')`; `idx_informs_created ON (created_at DESC)`.

2. **`principal_attachments`** *(replaces and drops `principal_pending_attachments`)*:
   - `id TEXT PRIMARY KEY` (`AT-<uuidv7>`)
   - `owner_kind TEXT NOT NULL CHECK (owner_kind IN ('inform', 'chat_turn', 'inbound', 'surface_card', 'upload'))`
   - `owner_id TEXT`
   - `source_channel TEXT NOT NULL`
   - `filename TEXT NOT NULL`, `mime_type TEXT NOT NULL`, `size_bytes BIGINT NOT NULL`, `sha256 TEXT NOT NULL`
   - `storage_path TEXT NOT NULL` (relative path under `$XDG_STATE_HOME/mypai/attachments/`)
   - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `expires_at TIMESTAMPTZ`, `consumed_at TIMESTAMPTZ`
   - Indexes: `idx_attachments_owner ON (owner_kind, owner_id)`; `idx_attachments_expires ON (expires_at) WHERE expires_at IS NOT NULL`.

3. **`principal_message_refs`**:
   - `channel TEXT NOT NULL`, `external_id TEXT NOT NULL` (Signal `sent_ts` string or GNOME `notification_id` string)
   - `target_kind TEXT NOT NULL CHECK (target_kind IN ('inform', 'ask', 'approval', 'chat_turn'))`
   - `target_id TEXT NOT NULL`
   - `is_primary BOOLEAN NOT NULL DEFAULT TRUE`
   - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
   - `PRIMARY KEY (channel, external_id)`
   - Index: `idx_message_refs_target ON (target_kind, target_id)`.

4. **`principal_gateway_state`**:
   - `key TEXT PRIMARY KEY`, `value JSONB NOT NULL`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`
   - Durable runtime keys: `work_complete_enabled`, `last_interaction_channel` (`{channel, at}`), `manual_dnd`, `status_pad_enabled`, `status_pad_nid`.

### Altered Tables

- **`principal_approvals`**: drop unused `principal_approval_seq` (new approvals use `AP-<uuidv7>`), add `target_channel TEXT NOT NULL DEFAULT 'auto'`, `routing_reason TEXT`, `on_timeout TEXT NOT NULL DEFAULT 'park' CHECK (on_timeout IN ('park', 'expire'))`, `max_parked_seconds INT`, `parked_expires_at TIMESTAMPTZ`; migrate `channel`/`routing_target` `'signal'` → `'messenger'`; add partial index `idx_approvals_parked_expires ON (parked_expires_at) WHERE status = 'parked' AND parked_expires_at IS NOT NULL`.
- **`principal_asks`**: add `target_channel TEXT NOT NULL DEFAULT 'auto'`, `routing_reason TEXT`, `on_timeout TEXT NOT NULL DEFAULT 'park' CHECK (on_timeout IN ('park', 'expire'))`, `max_parked_seconds INT`, `parked_expires_at TIMESTAMPTZ`, `form_answers JSONB`; migrate `'signal'` → `'messenger'`, backfill `form_answers` from `metadata->'desktop_answers'`; add partial index `idx_asks_parked_expires`.
- **`principal_chat_turns`**: rename `channel` → `source_channel`, migrate `'signal'` → `'messenger'`, enforce `CHECK (source_channel IN ('messenger', 'ui', 'terminal'))`, drop `'signal'` default.
- **`principal_gateway_events`**: migrate `channel = 'signal'` → `'messenger'` (keeping `'signal'` inside `payload` only where transport-specific).

---

## 3. Unified API Schemas & Behavioral Contracts

### A. `POST /v1/informs` & Typed Action Model (`M1`)

- **Request (`InformCreateRequest`):**
  - `body: str`, `title: str | None = None`, `fields: list[tuple[str, str]] = []`
  - `tier: Literal["work_complete", "alert", "info"] = "info"`
  - `interaction_mode: Literal["none", "confirm", "reactions"] = "none"`
  - `reaction_actions: dict[str, InformAction] = {}` (required keys when `reactions`; in `confirm` mode defaults to `{"👍": follow_up or ack, "👎": ack}`)
  - `follow_up: InformAction | None = None`
  - `conversation_seed: ConversationSeed | None = None` (`{topic, context_ref, system_hint}`)
  - `attachments: list[str] = []` (sandbox-readable local paths or existing `attachment_ids`)
  - `ui_surface: UiSurface | None = None`
  - `link_preview: LinkPreviewSpec | None = None` (`{url, title, description?, thumbnail_path?}`), `render_preview_card: bool = False`, `voice_note: bool = False`, `view_once: bool = False`, `no_urgent: bool = False`
  - `voice_text: str | None = None`, `voice: str | None = None` (server-side TTS via `:21080`, sent as `voice_note=True` on Signal)
  - `target_channel: Literal["auto", "messenger", "desktop"] = "auto"`
  - `unread_timeout_seconds: int | None = None`, `on_unread_timeout: Literal["callback", "escalate_messenger", "noop"] = "noop"`, `unread_timeout_action: InformAction | None = None`
  - `source`, `caller_type`, `llm`, `session_id`, `session_title`, `session_name`, `idempotency_key`, `metadata`
- **4 Orthogonal, Engine-Neutral Action Types (`InformAction` discriminated union on `type`):**
  1. `{"type": "ack"}` — mark read/dismissed only.
  2. `{"type": "session", "session": "principal-chat", "prompt": "...", "session_id": null, "quote_original": true}` — send turn/follow-up to a gateway named session (default `principal-chat`, waking on demand) or active `daemon.sock` peer (`session_id`).
  3. `{"type": "workflow", "workflow": "<name>", "params": {}}` — start a new workflow run via `DaguWorkflowRunner`.
  4. `{"type": "callback", "callback_url": "dagu://...|http://127.0.0.1:...", "payload": {}}` — SSRF-guarded callback identical to `approvals`.
- **`tier="work_complete"` switch:** Defaults to `routing.work_complete_enabled: true` in [gateway.yml](../config/gateway.yml), toggleable live in `:22085/ui` (persisted in `principal_gateway_state`). When OFF, `tier="work_complete"` informs still persist into `principal_informs` with `delivery_status="suppressed"` (visible in WebUI feed & restart context) without pushing to Desktop or Signal.
- **Response:** `{ok, inform_id, routing_target, routing_reason, delivery_status, attachment_ids, deduplicated}`.
- **Read / React endpoints:**
  - `POST /v1/informs/{id}/read` (and UI action `mark_inform_read`): sets `read_at`, `read_channel`, closes any GNOME notification via `principal_message_refs`, and triggers Signal read sync (`signal.inform_read_action: edit | react | none`, default `edit`).
  - `POST /v1/informs/{id}/react` (and inbound Signal `reaction` / Desktop button / UI button): dispatches matched `InformAction`, marks read, records `reacted_emoji`/`reacted_at`/`reacted_channel`.
  - `DELETE /v1/informs/{id}`: deletes inform and cleans up owned attachments + open desktop notification.

### B. Unified Lifecycle Engine (`src/mypai/gateway/lifecycle.py`, `M1`)

One shared reaper & Postgres `LISTEN/NOTIFY` engine (`request_resolved` channel with `approval:<id>`, `ask:<id>`, `inform:<id>`):

| Primitive | Default `on_timeout` | Default `max_parked_seconds` | Ceiling / Expiry Behavior |
| :--- | :--- | :--- | :--- |
| **Approval (`risk="normal"`)** | `"park"` | `86400` (24 h) | Soft-wait expires → auto-park (returns `{status: "parked"}` to `mode="wait"` callers); parked ceiling → `expired` (fail-closed) + unified callback/session push + cross-channel cleanup |
| **Approval (`risk="high"`)** | `"expire"` | `3600` (if caller explicitly requests `park`) | `system_ops` approvals **hard-forbid** `on_timeout="park"` (always `"expire"` + mandatory `preflight_digest` TOCTOU check) |
| **Ask** | `"park"` | `null` (indefinite until answered/cancelled) | Soft-wait expires → auto-park; resolution pushed via `daemon.sock` / named session `follow_up` |
| **Inform** | `unread_timeout_seconds` optional | — | If still unread at `unread_expires_at`: run `on_unread_timeout` (`callback` → dispatch `unread_timeout_action`, `escalate_messenger` → send to Signal bypassing sticky/desktop unless silent, `noop`) |

### C. Channel Routing, Sticky `auto`, Auto-Flush & Event-Driven Presence (`M1`)

- **Sticky `auto`:** `last_interaction_channel` (`"desktop" | "messenger"`, persisted in `principal_gateway_state`) updates only on real interactions (approval resolve, ask answer, chat turn, inform reaction/read, UI action, status-pad click). Passive mouse/idle never overrides `sticky_messenger`.
- **Return from `sticky_messenger` → `desktop`:** Triggered on any real desktop/UI/terminal interaction **OR** after configurable `presence.messenger_sticky_ttl_seconds` (default `1800`, nullable to disable timer-based return) of messenger silence while desktop is active.
- **Explicit `target_channel`:** Respects DND and `messenger_silent_hours` unless `tier == "alert"` or `risk == "high"` (with `high_risk_bypass_silent_hours: true`). Returns explicit `(routing_target, routing_reason)` where `routing_reason ∈ {desktop_present, sticky_messenger, channel_requested, dnd_deferred, silent_hours_deferred, alert_bypass, work_complete_suppressed}`.
- **DND / Silent-Hours Auto-Flush:**
  - Desktop DND OFF → flush `queued_desktop` informs (individual banners up to `routing.flush_individual_cap: 5`; above cap, 1 summary banner opening `:22085/ui`).
  - Messenger silent hours / manual DND / burst DND OFF → flush `queued_messenger` unread informs (individually up to `5`, batched digest above `5`) + clickable open approvals/asks summary card.
- **Event-Driven `mypai-desktop-bridge` (`src/mypai/desktop/dbus_backend.py`):**
  - Replace 5 s `_presence_loop()` (`gsettings` subprocess + poll) with pure event-driven D-Bus: `org.gnome.ScreenSaver.ActiveChanged`, `Gio.Settings("org.gnome.desktop.notifications")` `changed::show-banners` (via GLib/D-Bus signal or `dconf` monitor), and `org.gnome.Mutter.IdleMonitor` `AddIdleWatch(afk_ms)` + `AddUserActiveWatch()`.
  - Fix `PrincipalPresenceState.is_desktop_available()` to honor the bridge `active` flag directly.

### D. Cross-Sandbox Attachments (`M1` / `M4`)

- Gateway stores all attachments under `$XDG_STATE_HOME/mypai/attachments/<id>` (50 MiB cap, 14-day default retention for inform/chat, 15-min TTL for unconsumed inbound/uploads) tracked in `principal_attachments`.
- **WebUI (`:22085/ui`):** `GET /ui/attachments/{id}` (cookie-authenticated, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox`, inline allowlist for `image/*`, `audio/*`, `video/*`, `Content-Disposition: attachment` for other files); `POST /ui/chat/attachments` (CSRF-guarded multipart upload in `M4`).
- **Host Desktop Bridge:** `GET /v1/attachments/{id}` accepts `callback.token` (and bearer token). Gateway sends `attachment_ids` + `preview_attachment_id` (when 1 image) in `POST /v1/notifications`; host bridge downloads into `$XDG_RUNTIME_DIR/mypai/desktop-bridge/attachments/<id>-<safe_name>` (pruned on close/TTL), passes local path to GNOME `image-path`, and opens with `xdg-open` on click (marking the inform read). Zero new sandbox mounts in [mypai.yml](../mypai.yml).

### E. `UiSurface`, Pillow Card Renderer & GNOME Resident Status Pad (`M2`)

- **Canonical `UiSurface` (`src/mypai/gateway/ui_surface.py`):** Pydantic v2 schema (`version: "a2ui/0.8"`, `surface_id`, `title`, `components` strict allowlist: `card`, `section`, `text`, `badge`, `kv_table`, `list`, `choice_group`, `text_input`, `toggle`, `action_bar`, `divider`; `actions`).
- **Zero-XSS `:22085/ui` Renderer (`ui_assets/js/a2ui.js`):** Pure DOM (`createElement`/`textContent`, zero `innerHTML` on untrusted strings; unknown types fail closed to compact read-only text). Read-only mode in `Activity` strips interactive inputs/actions.
- **Submission Endpoint (`POST /ui/actions`):**
  - `{"action": "submit_surface", "target_kind": "ask" | "approval" | "inform", "target_id": "...", "action_id": "...", "values": {...}}`
  - Validates against stored `UiSurface` schema, returns `409 Conflict` if already resolved/expired, writes `principal_gateway_events` audit row (`source="ui"`, `channel="ui"`).
- **`<form>` / `<booldeck>` Bridge:** `form_bridge.py` exports `to_ui_surface()` mapping `<booldeck>` → `toggle` list and `<form>` controls → `choice_group`/`text_input`/`toggle`; `PrincipalIoExtension.ts` passes `ui_surface` on structured asks while preserving Libadwaita and Signal fallbacks.
- **Pillow PNG Renderer (`src/mypai/gateway/card_renderer.py`):** Add `"pillow>=11.0.0"` to [pyproject.toml](../pyproject.toml) (Arch `python-pillow 13.0.0` already installed). Discovers system sans/mono TTF fonts with `ImageFont.load_default(size=...)` fallback. Renders `UiSurface` cards (`720px` wide) and compact status-pad / link-preview cards (`540px` wide) in the `:22085/ui` dark palette.
- **Native GNOME Resident Status Pad:** Enabled via `presence.status_pad_enabled: true` (persisted toggle in `principal_gateway_state`). Uses `urgency=0` (low), `resident=true`, `expire_timeout=0`, `replaces_id` (stored in `principal_gateway_state`), Pillow badge card via `image-path`, and 3 buttons (`Open UI`, `Unpark / Review`, `DND Toggle`). Debounced `1.5s` on state-tuple changes only; if user dismisses (`reason == 2`), stays dismissed until next meaningful state change or UI toggle.

### F. Pure `signal-cli` JSON-RPC (`:20888`) & Rich Sync (`M3`)

- **Retire `mypai-signal-rest-api` (`:20889`) & `SIGNAL_REST_TOKEN`:**
  - `SignalChannel` (`src/mypai/gateway/channels/signal.py`) switches completely to `signal-cli 0.14.10` JSON-RPC (`:20888/api/v1/rpc`) + SSE (`:20888/api/v1/events`): `listAccounts`, `send` (native RFC 2397 `data:<mime>;filename=...;base64,...` attachments, `editTimestamp`, `previewUrl`/`previewTitle`/`previewDescription`/`previewImage`, `voiceNote`, `viewOnce`, `noUrgent`, `quoteTimestamp`/`quoteAuthor`/`quoteMessage`, `textStyle`, `attachmentDimensions`), `sendReaction`, `sendTyping`, `sendReceipt`, `remoteDelete`, `getAttachment`, `sendPollCreate`, `sendPollTerminate`.
  - Add a unit-tested Python UTF-16 Markdown → `textStyle` (`start:length:STYLE`) parser replacing `signal-cli-rest-api`'s `text_mode: "styled"`.
  - Remove `mypai-signal-rest-api` from [signal.yml](../signal.yml), update [signal-ctl](../bin/signal-ctl), and drop `SIGNAL_REST_TOKEN` from [mypai.yml](../mypai.yml) & `GatewayConfig`.
- **Cross-Channel Sync & Disambiguation:**
  - Every outbound Signal `inform`, `ask`, `approval`, and `chat_turn` writes its `sent_ts` into `principal_message_refs`.
  - **In-place edits (`editTimestamp`):** Resolving an approval or ask via UI, Desktop, or `peer-controller` updates the original Signal message in place (`✅ Approved via UI`, `❌ Denied`, `⏱ Expired`).
  - **Read sync:** Parse inbound `receiptMessage` (`isRead: true`, `timestamps[]`) → mark matching `principal_informs.read_at` (`read_channel='messenger'`) and close GNOME notifications. Desktop/UI reads reflect on Signal via `signal.inform_read_action: edit | react | none` (default `edit`, appending `✓ Read` in place).
  - **Reactions & quoted subquests:** Inbound `reaction` looks up `principal_message_refs` by `targetSentTimestamp` for exact disambiguation across multiple pending informs, dispatches `InformAction`, and when a `session` follow-up replies on Signal, sets `quoteTimestamp = original_inform_ts`.
  - Parse inbound `dataMessage.previews` and `dataMessage.mentions` in `parse_signal_envelope()`.

### G. Multi-Surface `principal-chat` & Unpolluted Restart Continuity (`M4`)

- **Endpoints & Streaming:**
  - `GET /v1/chat/turns` (`?limit=50&before_id=...&session_id=...&q=...`) & `GET /ui/chat/turns`: time-sorted interleaved turns across `messenger | ui | terminal`.
  - `POST /v1/chat/turns` & `POST /ui/chat/turns`: `{text, attachment_ids, source_channel, inform_id?, mode: "prompt"|"steer"|"follow_up"}`.
  - `GET /v1/chat/stream`: Bearer-authenticated SSE streaming `UiEventBus` `"chat"` events (`chat_turn_start`, `chat_delta`, `chat_tool_status`, `chat_turn_done`, `chat_error`) for `bin/principal-chat`; `:22085/ui` `Chat` tab consumes the same `"chat"` topic over its existing `GET /ui/events` SSE connection.
  - **Cross-surface reply routing:** Assistant replies go to the originating surface and always live-sync to `:22085/ui` + `bin/principal-chat` (UI/terminal turns never buzz Signal; Signal turns reply on Signal + live-sync to UI/terminal).
- **Unpolluted Restart Context (`<gateway-context>`):**
  - Strictly ephemeral: never persisted in `principal_chat_turns`, never embedded, and never fed to `_summary_prompt()` / `principal_chat_summaries`.
  - On idle restart, `chat_memory.py` builds `<gateway-context>` with: (1) compact summary/RRF recall, (2) timestamped gateway `inform`/event feed for the last `chat.restart_context_hours` (default `24`, configurable in `gateway.yml`), (3) last principal + assistant turn, and (4) `previous_session_id` (plus optional `previous_session_file`).
- **History-Recall Skill:** Ship `omp/agent/skills/chat-history-recall/SKILL.md` (enabled in [principal-chat.yml](../omp/agent/principal-chat.yml)): primary lookup via `GET /v1/chat/turns?session_id=<prev>&q=...`, optional secondary fallback to `previous_session_file` JSONL only when raw prior tool outputs are required.
- **`inform`-to-Chat Handoff:** Replying to an `inform` (via Signal quote, UI "Reply in Chat", or `POST /v1/chat/turns` with `inform_id`) injects the inform's full body + `conversation_seed` into the turn and marks the inform read across all channels.

---

## 4. File Boundaries & Wave Execution Plan

```mermaid
flowchart LR
    M0["M0: Modularization<br/>(Orchestrator, single thread)"] --> M1Core["M1 Core: Migration 008 +<br/>schemas/db/config (Coordinator)"]
    M1Core --> W1["Wave 1 (M1):<br/>1A Engine | 1B Desktop | 1C Callers+DAGs"]
    W1 --> W2["Wave 2 (M2 + M4 parallel):<br/>2A A2UI+Pillow+Pad | 2B UI A2UI<br/>2C Chat+CLI+Skill | 2D UI Chat"]
    W2 --> W3["Wave 3 (M3):<br/>Signal JSON-RPC + inbound_commands<br/>+ retire :20889"]
    W3 --> Gate["Closing Gate:<br/>target=all upgrade + Phases 0->8"]
```

| Stage / Worker | Owned Disjoint Files | Model / Mode |
| :--- | :--- | :--- |
| **`M0` Prep** | `src/mypai/gateway/{api.py,schemas.py,overview.py,inbound.py,routing.py,desktop_client.py,delegation.py,system_dispatch.py,formatting.py}`, `src/mypai/gateway/routes/{auth,ui,principal_io,sessions,system}.py`, `src/mypai/gateway/ui_assets/**`, `omp/agent/extensions/` → `src/omp-extensions/`, `bin/claude-shim.py` → `src/mypai/cli/claude_shim.py` + `bin/claude-shim`, `pyproject.toml`, `tsconfig.json`, `Makefile`, `mypai.yml` | **Orchestrator** (single thread) |
| **`M1` Core (Coordinator)** | `src/mypai/gateway/migrations/008_phase8_unified_io.sql`, `ids.py`, `db.py`, `schemas.py`, `config.py`, `config/gateway.yml`, `defaults.py`, `attachments.py` | **Neon High** (Coordinator) |
| **Wave 1A (`M1` Engine)** | `informs.py`, `asks.py` *(from `polls.py`)*, `lifecycle.py`, `presence.py`, `routing.py`, `overview.py`, `routes/principal_io.py`, `routes/ui.py`, `tests/unit/test_gateway_*` | **Neon High** |
| **Wave 1B (`M1` Desktop)** | `src/mypai/desktop/{dbus_backend.py,bridge.py,system_ops.py}`, `src/mypai/gateway/desktop_client.py`, `tests/unit/test_desktop_bridge.py` | **Neon High** |
| **Wave 1C (`M1` Callers)** | `src/mypai/mcp/principal.py`, `bin/principal-{inform,ask,approval}`, `bin/workflow-inform`, `mypai.yml`, `src/omp-extensions/{PrincipalIoExtension.ts,OmpHooksBridge.ts,lib/principal-client.ts,tests/*}`, 6 Dagu DAGs (`daily-digest`, `evening-review`, `weekly-review`, `monthly-review`, `hybrid-coding`, `multimodal-ingest`), `gemini/GEMINI.md`, `omp/agent/prompts/*`, `tests/unit/test_principal_mcp.py`, `tests/unit/test_dagu_gateway.py` | **Hydrogen High** / **Flash** |
| **Wave 2A (`M2` Backend)** | `pyproject.toml` (`pillow>=11.0.0`), `ui_surface.py`, `card_renderer.py`, `form_bridge.py`, `routes/ui.py` (`submit_surface`), `desktop/{bridge.py,dbus_backend.py}` (status pad), `PrincipalIoExtension.ts` (`<form>`/`<booldeck>` → `UiSurface`), unit tests | **Neon High** |
| **Wave 2B (`M2` WebUI)** | `ui_assets/js/{a2ui.js,requests.js,activity.js}`, `ui_assets/styles.css` | **Hydrogen High** / **Flash** |
| **Wave 2C (`M4` Chat)** | `chat.py`, `chat_memory.py`, `chat_forms.py`, `routes/chat.py`, `bin/principal-chat`, `src/mypai/cli/principal_chat.py`, `mypai.yml`, `omp/agent/skills/chat-history-recall/SKILL.md`, `omp/agent/principal-chat.yml`, `tests/unit/test_gateway_chat.py` | **Neon High** |
| **Wave 2D (`M4` WebUI)** | `ui_assets/js/{chat.js,sse.js,app.js}`, `ui_assets/index.html` (`Chat` tab) | **Hydrogen High** / **Flash** |
| **Wave 3 (`M3` Signal)** | `channels/{base.py,signal.py}`, `inbound.py`, `inbound_commands.py`, `signal.yml`, `bin/signal-ctl`, `mypai.yml` (drop `SIGNAL_REST_TOKEN` & `mypai-signal-rest-api` deps), `src/mypai/desktop/system_ops.py` (drop `mypai-signal-rest-api.service` from allowlist & `UPGRADE_TARGET_PLAN`), unit tests | **Neon High** |
| **Closing Gate** | Coordinator-only merge, `make all && make docs`, `POST /v1/system/upgrade` (`target="all"`), full `Phases 0 → 8` verification, update [history.md](history.md) & [todo.md](todo.md) | **Neon High** (Coordinator) |

---

## 5. Legacy & Dead-Code Purge Checklist

Verified against the live codebase — purge cleanly in each milestone rather than carrying shims forward:

- **`M0` (pre-swarm safe purge):**
  - Delete dead `src/mypai/gateway/rpc_process.py` (0 callers) and `db.py:latest_chat_turn_id()` (0 callers).
  - Remove redundant `routing.py:on_approval_resolved()` and its 3 duplicate call sites in `inbound.py` (`_on_item_resolved` already handles notification + dialog close + `system_ops` dispatch).
  - Remove dead `approver` metadata plumbing (`MYPAI_SESSION_APPROVER` in `rpc/process.py`, `defaultApprover()` / `metadata.approver` in `principal-client.ts`) — gateway already ignores it in favor of server-side `gateway.yml`.
  - Remove legacy `OMP_PRINCIPAL_APPROVALS` fallback in `principal-client.ts`, dead `a2ui` alias + `_resolve_ui_surface()` in `schemas.py`, `metadata.session_*` duplication (keep top-level JSON fields), and unused `config.py:load_named_sessions()` + legacy embedded `gateway:` check.
  - Move Phase 2 `StubChatController` & unused `StubWorkflowTrigger` out of production `backends.py`/`sessions.py` into test helpers (fail/stay explicitly unconfigured when no `kind: chat` session is enabled).
  - Fix stale presence fields in `ui_assets/` (`p.dnd_active` / `p.desktop_active` / `p.effective_mode` / `p.mode` never existed in `PresenceState.snapshot()`, leaving the UI presence pill stuck) and prune unwired SSE topic subscriptions.
  - Prune retired Phase 1–6 wrapper names (`arbor`, `coordinator`, `executor`, `openadapt`, `review-research`, `run-research`, `ephemeral-*`, `dagu-*`) from `mypai.yml` uninstall hooks.
- **`M1` (purged with unified `informs` / `asks` / `lifecycle` / event-driven presence):**
  - Remove `/v1/notifications`, `/v1/deferred`, `/v1/conversations*`, `ui_digest_*`, `enqueue_deferred_notification`, `consume_deferred_digest`, `insert_conversation_seed`, `set_deferred_consumer`, `deferred_digest_max_items`, `parked_return_banner`, `bin/principal-notify`, `bin/workflow-notify`, `postPrincipalNotify`, `principal_notify`, `principal_start_conversation`.
  - Remove dual `MYPAI_PRINCIPAL_SOURCE` fallback (consolidate on `MYPAI_CALLER_SOURCE`), duplicate `GatewayConfig.approval_default_ttl_seconds`, split `ApprovalService`/`PollService` reaper loops, `defer:` desktop action keys, `"poll"` kind in `bridge.py`, and 5 s `_presence_loop()` + `gsettings` subprocess + `DEFAULT_DESKTOP_POLL_SECONDS`.
- **`M3` (purged with pure `signal-cli` JSON-RPC):**
  - Remove all `:20889` REST glue (`DEFAULT_SIGNAL_REST_URL`, `signal_rest_url`, `SIGNAL_REST_TOKEN`, `_rest_headers`, REST methods in `channels/signal.py`), `mypai-signal-rest-api` from `signal.yml`, `mypai.yml`, `bin/signal-ctl`, and `desktop/system_ops.py` allowlist/`UPGRADE_TARGET_PLAN["signal"]`. *(Keep JSON-RPC `remoteDelete`/`sendPollTerminate` behind `signal.ask_cleanup` for native Signal polls, while text informs/approvals/asks use non-destructive `editTimestamp`.)*
- **`M4` (purged with multi-surface `principal-chat`):**
  - Remove Signal-only labels/crash-send paths in `chat.py` & `inbound.py`, legacy `turn.seed` opener path, mixed prompt/summary context pollution, and stale `"phase": "phase5-rpc"` tags in `rpc/process.py` & `sessions.py`.

---

## 6. Next-Step Model & Session Cadence Reminder

1. **Right now (after approving this plan):** Switch model to **Orchestrator** in this session (or a clean thread) to run **`M0`** sequentially (`api.py`/`routing.py`/`ui_templates.py` split + `overview.py`/`inbound.py` renames), verify `make all && make docs`, and commit.
2. **After `M0` commits:** Open a **fresh session on Neon High** (never start `/swarm` on `Orchestrator`) and run **`/swarm`** with this spec as input for Waves 1–3 (`M1` → parallel `M2`+`M4` → `M3` → Closing Gate).
