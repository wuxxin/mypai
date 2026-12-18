# Principal Gateway (`mypai-principal-gateway`, `:22085`)

Deterministic, fail-closed, channel-agnostic I/O hub between the principal (human) and MyPAI (`omp`, `agy`, `lifeos`, Pulse, and Dagu), plus the **Turn Telemetry** collector and **Principal Work Board** orchestrator.

> For full CLI examples, `principal-mcp` tool schemas, HTTP API endpoints, Signal slash commands, PostgreSQL DDL/resets, and verified GNOME Shell 51.1 / Signal formatting tables, see [Gateway Reference](gateway-reference.md).

---

## 1. Architecture & Core Pillars

`mypai-principal-gateway` (`127.0.0.1:22085`) isolates external messaging transports behind a single authenticated local Starlette ASGI service (`src/mypai/gateway/app.py`, `api.py`) running in `mypai-io.slice` (`mypai-gateway.service`). Agents and workflows never speak to Signal directly or load an LLM just to route commands:

- **Fail-closed security & authentication:** Binds strictly to `127.0.0.1:22085`. `GET /health` is public; `/ui*` and `/dagu*` enforce gateway-only UI session authentication (`PRINCIPAL_GATEWAY_UI_PASSWORD`, failing closed with `503` if unset and returning `401` to sandboxed agents with `PRINCIPAL_GATEWAY_TOKEN`). All `/v1/*` and `/internal/board/*` routes enforce Bearer authentication (`PRINCIPAL_GATEWAY_TOKEN` via `hmac.compare_digest`, failing closed with `503` if unset), while bridge-only callback routes (including `POST /v1/ui/tickets`) isolate `mypai-desktop-bridge` behind a separate `0600` `callback.token` (`403` to `PRINCIPAL_GATEWAY_TOKEN` callers). Inbound Signal events are restricted to a single allowlisted `SIGNAL_OWNER_UUID` (dropping unknown senders, group chats, typing/receipt/story envelopes, and self-echoes).
- **Canonical runtime configuration (`config/gateway.yml`):** Deployed to `~/.config/mypai/gateway.yml` and passed via `--config`. `resolve_config_file()` resolves `--config` / `MYPAI_GATEWAY_CONFIG_FILE` → `~/.config/mypai/gateway.yml` with zero repo-path lookups and fails closed if missing or invalid. Secrets (`PRINCIPAL_GATEWAY_TOKEN`, `PRINCIPAL_GATEWAY_UI_PASSWORD`, `SIGNAL_OWNER_UUID`, `DAGU_AUTH_BASIC_PASSWORD`) live in RAM-only `%t/sandbox-ctl/mypai.env` (`GH_TOKEN` and `HF_TOKEN` are stripped from the gateway environment; `PRINCIPAL_GATEWAY_UI_PASSWORD` is injected strictly into `services.mypai-gateway.secrets` in `mypai.yml`, never into `general.secrets` or agent sandboxes).
- **Channel-agnostic transport abstraction:** Unified informs, asks, approvals, cross-sandbox attachments, and multi-surface chat turns run against the `ChannelAdapter` protocol (`src/mypai/gateway/channels/base.py`), implemented by pure `signal-cli` JSON-RPC + SSE `SignalChannel` (`:20888`; `:20889` REST retired in Phase 8 M3) alongside `SyncthingInboxWatcher` (`~/device/inbox`).
- **Deterministic zero-LLM fast paths:** Emoji reactions (disambiguated via `principal_message_refs`), swipe-replies, slash commands (`inbound_commands.py`), bare single-approval shortcuts, native poll votes, inbound read receipts, and non-image attachment staging resolve directly in Python + PostgreSQL without waking any LLM.
- **PostgreSQL durability (`:5432`, `mypai_gateway`):** Unified `principal_informs`, `principal_attachments`, `principal_message_refs`, `principal_gateway_state`, `principal_approvals`, `principal_asks`, `principal_ui_sessions`, `principal_gateway_events`, `principal_chat_turns`/`principal_chat_summaries` (`008_phase8_unified_io.sql`), `principal_turn_telemetry` (`009_phase9_turn_telemetry.sql`), and `board_cards` / `board_evidence_packs` / `board_events` (`010_phase9_work_board.sql`) persist in PostgreSQL with RFC 9562 prefixed UUIDv7 IDs (`IN-`, `AK-`, `AP-`, `AT-`, `CL-`, `WK-`, `EP-`, `PL-` with trailing-4-hex fail-closed handles) and unified `LISTEN request_resolved` wakeups (`LifecycleEngine`).

```mermaid
flowchart LR
    subgraph Callers["Local Callers (:22085 + Bearer Token)"]
        MCP["principal-mcp\n(omp / agy)"]
        CLI["principal-{inform,approval,ask,chat}\nworkflow-{inform,approval}"]
        Wrappers["llm-call · local-media · omp-call\nagy-call · shims · board-stage"]
        Hooks["OmpHooksBridge / PrincipalIoExtension\n& Dagu (:22080)"]
    end

    subgraph GW["mypai-principal-gateway (127.0.0.1:22085)"]
        API["Starlette API + BearerAuthMiddleware\n(/ui · /dagu/* · /v1/* · /internal/board/* · callback.token)"]
        Router["InboundRouter\n(7-level ladder · 5s grace · 2.5s/8s coalescer)"]
        Engine["PrincipalRoutingEngine\n(Presence · Delegation · CC · PARKED · Digest)"]
        Board["BoardService + BoardDispatcher\n(FOR UPDATE SKIP LOCKED · WIP · Crash Reconcile)"]
        Sessions["NamedSessionManager\n(principal-chat · OmpRpcProcess · form_bridge)"]
        InfBridge["InferenceEventBridge\n(:21080/v1/events -> UiEventBus 'inference')"]
    end

    subgraph Transports["State, Desktop & Transports"]
        PG["PostgreSQL (:5432, mypai_gateway)\npgvector · pgroonga · LISTEN/NOTIFY"]
        Bridge["mypai-desktop-bridge\n(desktop-bridge.sock · GNOME 51.1 · GTK4 · /system · /v1/inference-host)"]
        Sig["signal-cli (:20888 JSON-RPC + SSE)"]
        Sync["SyncthingInboxWatcher\n(~/device/inbox)"]
        Media["local-router (:21080)\nWhisper STT · Kokoro TTS · Embeddings · /v1/events SSE"]
        Dagu["Dagu v2.29.2 (:22080)\n7 queues · 18 DAGs · dagu:// callbacks"]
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
| **1b** | Native Signal poll vote (`pollVote`) | `0 ms` | Records vote in `principal_asks`; single-choice auto-closes via `remote_delete` (or `sendPollTerminate`) and wakes waiters |
| **2** | Swipe-reply (quote) on pending approval `sent_ts` | `0 ms` | Leading `y/yes/ja/ok/approve` or `n/no/nein/deny` resolves (`signal:reply`) with trailing text saved as `note`; other text keeps approval pending and forwards to chat with `approval_context` |
| **3** | Slash command (`/...`) | `0 ms` | Deterministic handler (`/board`, `/approve`, `/deny`, `/status`, `/workflow`, `/system`, `/abort`, `/close`, `/new`, `/queue`, `/dnd`, `/park`, `/unpark`, `/approvals`) |
| **4** | Bare single-approval shortcut (`y|yes|ja` or `n|no|nein`, no attachments) | `0 ms` | Resolves only when `count(pending) == 1`, `risk == "normal"`, and age `<= 300 s`; refuses to guess on `high` risk, `>1` pending, or `>5m` age |
| **5** | Voice note (`audio/*`) | `0 ms` | Reacts `🎵`, stages audio, calls Whisper `:21080/v1/audio/transcriptions` (`60 s` timeout), prepends `[Dictated via Signal voice note (MM:SS, Whisper transcript)]`, and re-enters router |
| **6** | Non-voice attachment-only (no text) | `5 s` grace | Stages to `~/agent-shared/inbox/signal/<ts>_<name>` (`50 MiB` cap, `15m` TTL). If text/voice arrives within `5 s`, bundles together; else `image/*` dispatches directly to `principal-chat` inline vision (`👀` added/removed), while non-images reply `📎 Saved <name>. Reply with instructions.` |
| **7** | Normal chat / quote of conversation seed | `2.5 s` / `8 s` | If `active` + `is_busy`, reacts `👀` and sends RPC `steer` immediately (`/queue` sends `follow_up`); otherwise coalesces multi-bubble texts over a `2.5 s` sliding window (`8.0 s` hard cap), absorbs pending attachments, and dispatches one `ChatTurnInput` |

---

## 3. Track 2 Unified Routing (`PrincipalPresenceState` & `PrincipalRoutingEngine`)

`PrincipalPresenceState` (`src/mypai/gateway/presence.py`) and `PrincipalRoutingEngine` (`src/mypai/gateway/routing.py`, backed by `desktop_client.py`, `delegation.py`, and `system_dispatch.py`) coordinate presence-aware delivery, `HIGH-RISK` CC, policy delegation, `PARKED` paused-TTL queues, and deferred notification digests across `/v1/informs`, `/v1/approvals`, and `/v1/asks`:

- **Presence & channel resolution:** Compares `last_desktop_active_at` vs. `last_mobile_input_at`, live GNOME availability (`desktop_bridge_connected`, unlocked, DND off, `desktop_idle_ms < desktop_idle_afk_seconds * 1000`, default `300 s`), `presence.messenger_silent_hours`, and manual `/dnd` to select `desktop`, `signal`, `cc_both`, `deferred` (for normal informs), or `parked` (for interactive approvals and asks).
- **Opt-in Signal burst auto-DND (`presence.messenger_burst_dnd`):** `PrincipalPresenceState.record_signal_outbound()` tracks outbound Signal sends over `window_minutes` and engages Signal DND for `dnd_minutes` if sends exceed `max_messages`. Strictly inactive (`active == False`) unless all three fields in `config/gateway.yml` are positive integers.
- **`HIGH-RISK` CC routing:** High-risk approvals (`risk="high"`) and `tier="alert"` informs bypass silent hours when `presence.high_risk_bypass_silent_hours: true` and carbon-copy both GNOME Desktop and Signal (`cc_both`) whenever the desktop bridge is active; resolving on either channel closes the pinned GNOME notification.
- **Stateless one-shot `routing.controller:` (`peer-controller`) with 30 s fail-safe SLA & `--output-schema`:** Non-high-risk approvals and `ask` requests from a session with a server-side `approver:` configured in `config/gateway.yml` are reviewed by `routing.controller:` (`peer-controller`, `0 MiB` retained RAM) under `routing.controller.timeout_seconds` (`30.0 s`). The gateway runs a stateless one-shot `omp-call --local --lifeos --ephemeral --silent --no-lifeos-prompt --tools read,grep,glob` subprocess with `MYPAI_ROUTER_CLIENT_ID=mypai`, `--append-prompt-file ~/.omp/agent/prompts/peer-controller.md`, `--no-lsp --no-skills --no-context-files --no-rules`, and `--output-schema` serialized from `routing.controller.output_schema` in [`config/gateway.yml`](../config/gateway.yml) (`required: [decision, reason]`, `additionalProperties: false`, optional `cited_rule` and `answer` nullable strings; callers cannot inject `approver` or `system_op` via HTTP `metadata`). `parse_controller_verdict()` requires strict JSON (`approve | deny_adjust | deny_violation | escalate_principal | escalate_high_risk`) and fails safe to `escalate_principal` on timeout or malformed output; for `ask` requests, `approve` requires both an explicit `cited_rule` and a concrete `answer`, escalating to the principal otherwise.
- **`PARKED` paused-TTL queue & `async_follow_up`:** When the principal is unreachable (silent hours, DND, or explicit `/park` / Desktop `Later`), approvals and asks transition to `status='parked'` with `expires_at = NULL` and `ttl_remaining_seconds` frozen. `POST /v1/asks` returns HTTP `202` with `async_follow_up: true` so `PrincipalIoExtension.ts` suspends the headless branch cleanly instead of spin-waiting. Returning from AFK (`desktop_return_debounce_seconds: 5.0`), `/dnd off`, or `/unpark` resumes remaining TTLs and sends a consolidated `Welcome back` banner.
- **Queued/deferred inform delivery:** Normal-priority informs generated during silent hours or DND persist in `principal_informs` (`delivery_status='queued_desktop' | 'queued_messenger'`) and flush cleanly on return or via the `News` tab.

---

## 4. `NamedSessionManager` & On-Demand `principal-chat`

`NamedSessionManager` (`src/mypai/gateway/sessions.py`) manages generic RPC sessions configured under `sessions:` in `config/gateway.yml` using the shared `OmpRpcProcess` engine (`src/mypai/rpc/process.py`, shared with `peers-mcp`):

- **Default `principal-chat` session:** Configured as `kind: chat`, `start: on_demand`, `unload_on_idle: 3600`, `peers_role: coordinator`, `bin: lifeos` (`omp-call --local --lifeos`), `--config-overlay ~/.omp/agent/principal-chat.yml`, and `--append-prompt-file ~/.omp/agent/prompts/principal-chat.md`. Stays at `0 MiB` `omp` RAM while `idle` (`idle → waking → active → retaining → idle`), joins `daemon.sock`, exports `MYPAI_ROUTER_CLIENT_ID=mypai`, and appears in `peers-mcp:list_peers` via authenticated `GET /v1/sessions`.
- **Supervisor, session titles & bounded shutdown:** A `30 s` supervisor loop auto-starts `start: always` sessions and restarts crash-enabled sessions with exponential backoff (`1 s → 60 s`). `POST /v1/sessions/{name}/stop` pauses auto-restart until `/start`. `OmpRpcProcess.ensure_awake()` exports `MYPAI_SESSION_ID` and `PI_RPC_EMIT_TITLE=1` (capturing `extension_ui_request` `method="setTitle"` frames into `session_title`, with `read_omp_session_titles()` fallback to `history.db`), and `OmpRpcTransport.shutdown_eof()` enforces `RPC_SHUTDOWN_DEADLINE_S = 25.0`.
- **`MYPAI_PRINCIPAL_SOURCE` & direct-final-reply contract:** `OmpRpcProcess` exports `MYPAI_PRINCIPAL_SOURCE=<session_name>`. Under [`omp/agent/prompts/principal-chat.md`](../omp/agent/prompts/principal-chat.md), `principal-chat` writes conversational replies directly as its final assistant text — placed **last** after any LifeOS assistant/Noben (`🔵`) line — while reserving `principal_inform` for structured cards, `spoiler` blocks, attachments, or TTS voice notes. When `principal_inform` or `principal_ask_question` fires with `source == chat.name`, `note_outbound_reply()` suppresses trailing assistant text to prevent duplicates; any final assistant text ending with `SILENT: ANSWERED INLINE` is also suppressed.
- **Hybrid RRF recall & ephemeral `<gateway-context>`:** On `idle → waking`, `GatewayDatabase.hybrid_rrf_recall()` fuses `pgvector` HNSW cosine similarity (`:20082`) and `pgroonga` full-text search across `principal_chat_summaries` and `principal_chat_turns`. Recent operational events (`principal_gateway_events`) are injected ephemerally as `<gateway-context>` (never persisted, embedded, or summarized).
- **Warm-session summary & crash recovery:** On 60-minute idle timeout or `/close` (`/new`), `PrincipalChatController` loads [`omp/agent/prompts/session-summary.md`](../omp/agent/prompts/session-summary.md), requests a 5–8 bullet JSON summary, embeds/persists it to `principal_chat_summaries`, and closes `stdin` cleanly (`SessionEnd` → LifeOS `USER/MEMORY`). On startup, `reconcile_orphaned_sessions()` summarizes orphaned sessions via `:21080/v1/chat/completions`.
- **`omp` `formDialog` & RPC UI bridge (`src/mypai/gateway/form_bridge.py`, `chat_forms.py`):** When `lifeos --rpc-ui` exports `MYPAI_RPC_FORM_BRIDGE=1`, `PrincipalIoExtension.ts` skips intercepting `ask` so `omp`'s native `AskTool` emits `extension_ui_request` (`method="form"`). `PrincipalChatController` routes single-field prompts, desktop-capable multi-field dialogs, or `PARKED` requests through `PrincipalRoutingEngine.route_ask()` (walking multi-field forms sequentially as Signal polls when mobile), returning `extension_ui_response`.

---

## 5. Multimodal Delivery & Signal UX

### Signal Transport (Pure `:20888` JSON-RPC + SSE)

- **Inbound SSE (`:20888/api/v1/events`):** Persistent connection sending `Last-Event-ID` on reconnect, with jittered exponential backoff (`1 s → 30 s`), parsing messages, reactions, quotes, poll votes, `receiptMessage` (`isRead: true` → marks `principal_informs.read_at` and closes GNOME banners), `previews`, and `mentions`.
- **Serialized outbound JSON-RPC (`:20888/api/v1/rpc`):** Single-worker `asyncio.Queue` invokes native `signal-cli 0.14.10+` JSON-RPC (`listAccounts`, `send` with RFC 2397 `data:` attachments, `editTimestamp`, `previewUrl`/`previewTitle`/`previewDescription`/`previewImage`, `voiceNote`, `viewOnce`, `noUrgent`, `quoteTimestamp`, `textStyle` from UTF-16 Markdown parser, `sendReaction`, `sendTyping`, `sendReceipt`, `remoteDelete`, `getAttachment`, `sendPollCreate`, `sendPollTerminate`).
- **In-place edits & cross-channel sync:** Resolving an approval or text ask via UI, Desktop, or `peer-controller` edits the original Signal bubble in place (`editTimestamp`). Desktop/UI inform reads reflect on Signal via `signal.inform_read_action: edit | react | none` (default `edit`). Native Signal polls honor `signal.ask_cleanup: remote_delete | terminate | none`.

### Gateway-Native TTS (`voice_text`), Pillow Preview Cards & Inline Vision (`👀`)

- **Gateway-native TTS (`voice_text`):** `POST /v1/informs`, `principal_inform`, `principal-inform --voice-text`, and `workflow-inform --voice-text` synthesize audio via `local-router` (`:21080/v1/audio/speech`, `X-Client-Id: mypai`, pipe-only `wav`/`mp3`/`opus` transcoding & automatic DE/EN voice routing) and deliver as native Signal `--voice-note` (`voiceNote: true`).
- **Pillow PNG cards (`card_renderer.py`):** Renders `UiSurface` (`render_preview_card: true`), `link_preview` thumbnails, Work Board Evidence Pack headers, and the resident GNOME status pad card in pure Python (`pillow`) without any headless browser.
- **Inline vision & removable `👀`:** `PrincipalChatController` encodes staged `image/*` attachments (up to `MAX_INLINE_IMAGE_BYTES = 10 MiB` each) into `omp` RPC `ImageContent` frames and adds/removes `👀` via JSON-RPC `sendReaction`.

### Signal Formatting Highlights

- **Executive abstract above the fold:** Keep summaries concise at the top (before Signal's ≈750–800-char / ~18-line "Weiterlesen" fold) and place long logs, tables, or diffs inside `||spoiler||` (`--spoiler` or `<details><summary>...</summary>...</details>`).
- **Clickable loopback URLs:** Always use `http://127.0.0.1:<port>/...` (Signal Desktop skips `http://localhost:<port>/...` linkification; `[label](url)` renders as `label (url)`).
- **LifeOS `◆` sanitization & badges:** `sanitize_signal_text()` replaces leading `◆` (`U+25C6`) with `💎`; approval IDs attach source/risk badges directly (`🟡 **AP-75⚡**`, `🔴 **AP-76🏠**`, `🟢 **AP-78☁️**`).

---

## 6. GNOME Desktop Bridge (`mypai-desktop-bridge`) & `/system` Ops

`~/.local/bin/mypai-desktop-bridge` (`src/mypai/desktop/bridge.py`) runs as an unsandboxed host companion unit in `mypai-io.slice` with **zero keyring or `org.freedesktop.secrets` access**:

- **Socket & `0600` `callback.token` isolation:** Exposes a `0600` Unix socket at `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` inside `RuntimeDirectory=mypai/desktop-bridge` (`expose_sockets` mounts that directory exclusively into `mypai-gateway`). On startup, `write_callback_token()` atomically writes a per-launch `0600` `callback.token` next to the socket. `BearerAuthMiddleware` restricts the 5 bridge callback routes (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/desktop`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) exclusively to `callback.token` (and accepts either gateway or callback token on `POST /v1/park`), returning `403` to callers using the general `PRINCIPAL_GATEWAY_TOKEN`.
- **Event-driven D-Bus presence & systemd/cgroup/sysfs inspection:** `DesktopDbusBackend` subscribes to `org.gnome.ScreenSaver.ActiveChanged`, Mutter `IdleMonitor` watches, and `dconf`/Gio DND notifications (zero 5 s polling) to push `POST /v1/presence/desktop`. `src/mypai/desktop/inspector.py` serves `GET /v1/mypai` (`mypai.target` and `local-inference.target` units, slices, timers with target-prefix filtering), `GET /v1/proc` (`mypai.slice` and `local-inference.slice` cgroup process trees), and `GET /v1/inference-host` (pure-`sysfs` `/sys/class/drm` GPU VRAM/temp/busy + S3 sleep hook status, zero ROCm/KFD ioctl interference), all proxied at `:22085/v1/{mypai,proc,inference-host}`.
- **Two-state GNOME Shell 51.1 notifications, resident status pad & opt-in GTK4 dialogs:** Maintains a persistent `dbus_fast.aio.MessageBus` connection so GNOME Shell unicasts `ActionInvoked` and `NotificationClosed`. Interactive requests use `Urgency.CRITICAL`, `StatusPadController` maintains a debounced low-urgency resident status pad (`Open UI`, `Unpark / Review` → `/ui#triage`, `DND Toggle` + Pillow card), and `open_ui:<path>` actions call `POST /v1/ui/tickets` and `xdg-open http://127.0.0.1:22085/ui/auth?ticket=...`. `format_for_desktop()` formats a `<= 40`-char plain title (no color emojis, Adwaita `app_icon`) and a `<= 60`-char line-1 punchline followed by `• ` details (`<= 360` chars).
- **Hardened `/system` ops (`SystemOpsManager`, `src/mypai/desktop/system_ops.py`):** Opt-in via `--enable-system-ops` and fixed `--upgrade-source <repo>` (default OFF → `403`). Restricts operations to `ALLOWED_RESTART_UNITS` (`mypai*`, `signal`, `syncthing`, `local-inference.target`, and `local-*.service`) and `ALLOWED_UPGRADE_TARGETS` (`mypai`, `signal`, `syncthing`, `local-inference`, `all`). Runs host preflight via isolated `python -I` host `sandbox-ctl`, computes a SHA-256 `preflight_digest`, opens a mandatory `HIGH-RISK` (`cc_both`) approval, verifies the digest to block TOCTOU edits, and executes inside a detached `systemd-run --user` transient unit (`mypai-sysop-*`). Agent API requests require `system_ops.allow_agent_requests: true` and `X-MyPAI-Peers-Role: admin`.

---

## 7. Turn Telemetry (`009_phase9_turn_telemetry.sql`)

Stateless wrappers (`llm-call`, `local-media`, `omp-call`, `agy-call`, `claude-shim`, `codex-shim`) record ephemeral one-off turns without touching `local-router.py` or blocking callers:

- **Schema & TTL:** [`009_phase9_turn_telemetry.sql`](../src/mypai/gateway/migrations/009_phase9_turn_telemetry.sql) creates `principal_turn_telemetry` keyed by `call_id TEXT PRIMARY KEY` (`CL-<uuidv7>` / `CL-xxxx` short handle) with `parent_call_id` (indexed for call-tree assembly), `source`, `caller_type`, `client_id`, `lane` (`local|cloud`), `runner`, `model`, `session_id`, `status` (`running|done|error|cancelled`), token counts (`input_tokens`, `cached_input_tokens`, `output_tokens`), `duration_ms`, `error_summary`, `metadata` JSONB, and `expires_at` (`7 days` default TTL). `LifecycleEngine` runs an hourly TTL prune deleting expired rows (`expires_at <= now()`).
- **Endpoints (`src/mypai/gateway/routes/telemetry.py`):**
  - `POST /v1/telemetry/turns`: Bearer-authenticated monotonic UPSERT on `call_id` (merges `running` → `done`/`error` without regressing terminal status) and publishes a lightweight `"telemetry"` SSE event on `UiEventBus`.
  - `GET /v1/telemetry/turns`: Supports `?limit=50&source=&parent_call_id=&since=`.
  - `GET /v1/overview` / `GET /ui/overview`: Includes `oneoffs` (last 50 turns, plus `counts.oneoffs`) and `counts.chat_turns` (non-system chat turns).

---

## 8. Principal Work Board, JIT Dispatcher & Evidence Packs

Postgres + Principal Gateway (`010_phase9_work_board.sql`) is the **single source of truth** for Work Board state (`WK-<uuidv7>` / `WK-xxxx` cards, `EP-<uuidv7>` / `EP-xxxx` Evidence Packs, `PL-<uuidv7>` / `PL-xxxx` plan tokens, `AP-<uuidv7>` approval tokens, and `BIGSERIAL` `board_events` log), while Dagu (`:22080`) acts as the stateless, durable stage execution engine.

### Kernel-Isolated Dual Storage Roots

All card artifacts and git worktrees isolate `LOCAL` LifeOS work from `CLOUD` sandboxes using `sandbox-ctl` mount boundaries:

| Card Lane | Artifact & Worktree Root | Mounted Sandboxes | Isolation Guarantee |
| :--- | :--- | :--- | :--- |
| **`LOCAL`** | `$LIFEOS_CWD/WORK/<card_id>/` (`~/agent-private/lifeos/WORK/WK-.../`) | `mypai-gateway`, `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos` | **Kernel-unmounted** in `mypai-dagu` (cloud), `headless-agy`, and `antigravity-gui` — cloud containers physically cannot read `LOCAL` plans, worktrees, or diffs. |
| **`CLOUD`** | `$XDG_STATE_HOME/mypai/work/<card_id>/` (`~/.local/state/mypai/work/WK-.../`) | All `mypai` sandboxes (`mypai-gateway`, `mypai-dagu*`, `headless-agy`, `local-lifeos`) | Mirrors `$XDG_STATE_HOME/mypai/attachments/`; zero host-root permissions required. |

Each card directory contains `plans/<plan_id>.json`, `worktree/` (isolated git worktree cleaned up on `ship`/`done`), and `evidence/<attempt_no>/{goal-evidence.json,goal-evidence.md,test-evidence.json,test-evidence.md,changes.patch,diff.html}`.

- **Lane escalation vs. downgrade:** Agents or the principal may escalate `CLOUD -> LOCAL` (moves card artifacts to the local root and sets `runner="lifeos-local"`). Downgrading `LOCAL -> CLOUD` requires explicit `actor="principal"` via `:22085/ui` or Signal with `confirm_downgrade=true` and copies only approved card spec/plan metadata to the cloud root (never symlinking into `~/agent-private/lifeos`).

### Lifecycle, Proof-of-Dispatch & JIT Dispatcher (`board_dispatcher.py`)

```text
ideas ─▶ backlog ─▶ planning ─▶ planned (Needs Plan OK if risk=high) ─▶ building ─▶ verifying ─▶ review ─▶ approved_to_ship ─▶ shipping ─▶ done
  ▲                                                                                                │
  └─────────────── (any non-terminal state ⇄ parked: someday | blocked | paused-in-review) ────────┘
```

- **Internal Proof-of-Dispatch Guard Routes (`routes/board.py`):**
  - `POST /internal/board/cards/{card_id}/authorize-stage`: Bearer-authenticated (`$PRINCIPAL_GATEWAY_TOKEN`). Verifies inside Postgres that the card exists, `card.lane == lane` (hard `403` on cross-lane), `active_dagu_run_id == dagu_run_id`, `card.status` matches the expected active stage, and mandatory stage tokens (`plan_id`, `build_commit_sha`, `approval_id`) match the row (`<50 ms` fail-closed `403`/`409`).
  - `POST /internal/board/cards/{card_id}/stage-complete`: Verifies `active_dagu_run_id` and `lane`, atomically advances card status (`planning -> planned`, `building -> verifying`, `verifying -> review`, `shipping -> done`), clears `active_dagu_run_id`, stores `board_evidence_packs` on `verify`, appends `board_events`, publishes `"board"` SSE event, fires interactive Signal/Desktop `inform` (`interaction_mode="confirm"`) on `Needs Plan OK` and `Review`, and immediately wakes `BoardDispatcher`.
- **JIT Dispatcher (`src/mypai/gateway/board_dispatcher.py`):** Runs as an asyncio background task in Gateway `lifespan`, woken immediately by `asyncio.Event` on card mutations or `stage-complete` plus a `10 s` (`board.dispatcher_poll_seconds`) reconciliation tick:

  1. **Crash reconciliation:** Inspects Dagu `GET /api/v1/dag-runs/{name}/{run_id}` for every card with `active_dagu_run_id IS NOT NULL`; if terminal-failed, aborted, or missing, clears `active_dagu_run_id`, increments `attempt_count`, records a `failed` event, and leaves the card cleanly retryable (or parks `blocked` once `attempt_count >= max_attempts`).
  2. **`ship-serial` (`running + queued == 0`):** Dispatches the next `approved_to_ship` card to `ship-serial` (`mypai-dagu-cron`).
  3. **`LOCAL` lane (`exec-local`: `running == 0 && queued == 0`):** Picks **1** candidate via `FOR UPDATE SKIP LOCKED` in strict priority order **`verify-local` > `build-local` (`Building LOCAL < 1`) > `plan-local` (`Planning LOCAL < 1`)**, refusing any non-`LOCAL` row.
  4. **`CLOUD` lane:** Dispatches independently up to WIP caps (`verify-cloud < 3`, `build-cloud < 3`, `plan-cloud < 3`), refusing any non-`CLOUD` row.
- **Public & UI Routes:** Full `/v1/board/*` Bearer API (`cards`, `summary`, `reorder`, `promote`, `approve-plan`, `ship`, `request-changes`, `replan`, `park`, `resume`, `lane`, `evidence`, `events`) and mirrored `/ui/board/*` UI cookie+CSRF routes — see [Gateway Reference](gateway-reference.md#route-reference).

### Evidence Packs, Sandboxed `Diff2HtmlUI`, Signal Triage & Nightly Harvest

- **Interactive `Diff2HtmlUI` (`tools/diff-renderer/` + `bin/render-diff-html`):** Pinned offline Bun package (`diff2html` + `highlight.js`) installed at `~/.local/share/mypai/diff-renderer`. `render-diff-html` turns `changes.patch` into a self-contained offline `diff.html` with file tree, word-level diffs, Viewed checkboxes, and Side-by-Side ↔ Unified toggle. Served at `GET /ui/board/cards/{id}/evidence/{pack_id}/diff.html` (cookie-authenticated, path-traversal-guarded against `artifact_dir`) with `X-Frame-Options: SAMEORIGIN` and `Content-Security-Policy: sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:; frame-ancestors 'self';`, and embedded in `:22085/ui` inside a collapsed `<iframe sandbox="allow-scripts">` (omitting `allow-same-origin` so scripts run in an opaque `null` origin).
- **Signal triage & batched LifeOS `Ideas`:** `Needs Plan OK` and `Review` gates send an immediate interactive `inform` (`interaction_mode="confirm"` + Evidence Pack header `UiSurface`/Pillow preview PNG): 👍 approves plan / ships (`👎` parks). LifeOS-sourced `LOCAL` `Ideas` (`source="lifeos"`) stay batched into the morning `daily-digest` inform (`board-stage list-ideas --lane LOCAL`) unless `priority >= 200` (`board.high_priority_threshold`), preventing mid-day notification spam. Signal `/board` slash commands (`/board`, `/board promote|ok|ship|changes|park|resume`) provide deterministic 0-LLM triage.
- **Nightly signal harvesting (`lifeos-memory-consolidation`):** Step `harvest_gateway_signals` runs `bin/lifeos-signal-harvest` strictly locally on `mypai-dagu-local`, reads bounded 24h non-ephemeral Gateway events and completed cards (excluding `principal_turn_telemetry` noise), writes `$LIFEOS_CWD/MEMORY/HARVEST/YYYY-MM-DD.md`, and proposes at most **3** deduplicated `LOCAL` `Ideas` cards (`idempotency_key="harvest:<YYYY-MM-DD>:<slug>"`).

---

## 9. Syncthing Drop-Folder Watcher & 7-Tab Control Plane UI (`:22085/ui`)

### Syncthing Drop-Folder Watcher (`SyncthingInboxWatcher`)

`SyncthingInboxWatcher` (`src/mypai/gateway/channels/syncthing.py`) watches `syncthing.inbox_dir` (`~/device/inbox`) via `python-watchfiles`:

- **Startup watermark & ignore rules:** `snapshot_watermark()` records existing `mtime_ns` values on startup so restarts never replay historical drops; `is_ignored_syncthing_path()` skips hidden dotfiles, `~syncthing~`, `.tmp`, and paths escaping `inbox_dir`.
- **Debounce & storm protection:** Waits `debounce_seconds` (`4.0 s`) before `flush_pending()`; batches exceeding `storm_threshold_files` (`5`) suppress individual staging and emit a single `syncthing_storm` summary (`30 s` cooldown).
- **Dedup & inline vision:** Deduplicates in `principal_inbound_dedup` (`channel="syncthing"`), stages files via `MediaPipeline` (or Whisper STT for audio), steers busy `principal-chat` turns, and dispatches image-only drops (`all_images`) directly to `principal-chat` inline vision with automatic `👀` add/remove.

### Authenticated 7-Tab Control Plane UI (`:22085/ui`), `/dagu/` Proxy & SSE Push

`src/mypai/gateway/overview.py`, `src/mypai/gateway/ui_assets/`, and `src/mypai/gateway/routes/{auth,ui}.py` serve the zero-build-step **`🏠 MyPAI Control Plane (:22085)`** dashboard at `http://127.0.0.1:22085/ui` with `Cache-Control: no-store`, `X-Frame-Options: DENY` (for the main shell), `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, cache-busted static `/ui/assets/*` CSS/ES modules, and a **System / Light / Dark** theme toggle (`localStorage` `mypai-color-scheme`):

- **Gateway-only UI credential & Postgres-backed sessions ([`007_ui_sessions.sql`](../src/mypai/gateway/migrations/007_ui_sessions.sql)):** `PRINCIPAL_GATEWAY_UI_PASSWORD: "kpxc://mypai/mypai@gateway-ui.localhost"` is injected strictly into `services.mypai-gateway.secrets` in [`mypai.yml`](../mypai.yml) (never into `general.secrets` or agent sandboxes) and fails closed with `503` if unset. `UiAuthManager` (`src/mypai/gateway/ui_auth.py`) persists sessions in `principal_ui_sessions`, storing SHA-256 hashed opaque session tokens, per-session `csrf_token`, `pw_fingerprint`, `auth_method` (`password` | `ticket`), and `expires_at` (`24h` TTL) behind `mypai_ui_session` (`HttpOnly; SameSite=Strict; Path=/`).
- **Two login flows:**
  1. `GET/POST /ui/login` (KeePassXC autofill for `mypai@gateway-ui.localhost`).
  2. `30 s` single-use launch tickets via `mypai-ui-open` / GNOME `open_ui:` (`mypai-desktop-bridge` → `POST /v1/ui/tickets` guarded strictly by `callback.token` → `/ui/auth?ticket=...`).
- **CSRF & Origin hardening:** All mutating `/ui/*` and `/ui/board/*` routes require a valid session cookie + constant-time `X-UI-CSRF` + strict `Origin` / `Sec-Fetch-Site: same-origin` checks (`403` on failure) and log mutations to `principal_gateway_events` (`event_kind="ui_action"`).
- **Seamless authenticated Dagu proxy (`/dagu/*`, `src/mypai/gateway/dagu_proxy.py`):** Reverse-proxies `/dagu/` and `/dagu/{path:path}` to `127.0.0.1:22080/dagu/*` injecting `Authorization: Basic` server-side, stripping the gateway `Cookie` and upstream `WWW-Authenticate`, enforcing same-origin on mutating methods, and streaming SSE cleanly.
- **Zero-polling SSE push & compact header:** `UiEventBus` (`GET /ui/events`) pushes live updates across all 7 tabs on `approvals`, `asks`, `informs`, `chat`, `telemetry`, `board`, `presence`, `inference` (via passive `InferenceEventBridge` subscribed to `:21080/v1/events`), and `events` with `25 s` keepalives, active-tab-only `include_host=1` refresh guarding (`Processes`/`Inference` only), and automatic `EventSource` reconnect / `document.visibilitychange` resync (zero auto-poll dropdown and zero manual Refresh button; `Ctrl+R` handles hard reloads). The compact header displays `SSE Live`, the canonical 4-bucket status ribbon, inline daemon pills (**`[Dagu ↗]`**, **`[Inference :21080 ↗]`**, **`[Pulse :31337 ↗]`**, **`[Syncthing :8384 ↗]`** — omitting any redundant `Gateway :22085` pill), clickable **Presence / DND** toggle, **`Last seen`** timestamp, theme icon + selector (`System | Light | Dark`), and **`Sign Out`**.
- **Canonical 7-Tab Layout:**

  1. **`News`** *(default landing tab)* — `Informs` card with **`Unread | All`** filter pills, **`✓ Mark All Read`** button, **`Review`** action button on board-gate cards (`metadata.board_card_id`) opening the Work Item Evidence/Diff drawer directly, and `Work Complete` toggle; raw `Routing & Audit Events` live inside a collapsed-by-default `<details>` drawer (with search filter) so informs never visibly appear twice.
  2. **`Work Items`** — 6 active Kanban columns (`Ideas | Backlog | Planning | Building | Review | Done`) with live WIP caps (`LOCAL n/1`, `CLOUD n/3`), `#badge-board` combining active in-flight + awaiting-decision counts, lane filter (`All Lanes | LOCAL | CLOUD`), persistent bottom **`Parked`** shelf (`someday | blocked | paused-in-review`), `+ New Card` modal, and Evidence Drawer (`UiSurface` summary header, **Goal Evidence** highlighting `UNVERIFIED`, **Test Evidence**, and lazy-loaded collapsed sandboxed **Source Diff** `<iframe>`).
  3. **`Triage`** — unified Principal decision queue (deep-linked via `/ui#triage` from GNOME Status Pad `Unpark / Review`) listing all three actionable item types together: **Work Items Awaiting Decision** (`Needs Plan OK` & `Open Reviews` with inline `OK Plan`, `Ship`, `Request Changes`, `Park`, and `Inspect Evidence & Diff`, also tracked in `Work Items`), **Pending & Parked Approvals & Questions** (`Approve Once` / `Deny` / `Answer` / `Park` / `Cancel`), plus filterable **Recent History**.
  4. **`Chat [N]`** — live turn-count badge (`counts.chat_turns` from `/v1/overview`) + multi-surface `principal-chat` SSE timeline with attachment upload and `inform`-to-chat handoff.
  5. **`Sessions`** — unified sessions/agents table + turn telemetry table with **`All | RPC | One-Offs`** filter pills and **`Flat | Call Tree`** view toggle grouping `CL-<uuidv7>` turns by `parent_call_id`.
  6. **`Processes`** — grouped systemd unit & cgroup process tree views for both `mypai.target`/`mypai.slice` and `local-inference.target`/`local-inference.slice` with **`All | MyPAI | Inference`** filter pills.
  7. **`Inference`** — pure-`sysfs` GPU cards (dGPU `gfx1100` + iGPU VRAM/temp/busy), S3 sleep hook status badge, `:21080` backend/model/role telemetry, 24 h usage summary, and link to non-polling `:21080/ui`.

![MyPAI Control Plane](assets/screenshots/control-plane.png)
