# Principal Gateway (`mypai-principal-gateway`, `:22085`)

Deterministic, fail-closed, channel-agnostic I/O hub between the principal (human) and MyPAI (`omp`, `agy`, `lifeos`, Pulse, and Dagu).

> For full CLI examples, `principal-mcp` tool schemas, HTTP API endpoints, Signal slash commands, PostgreSQL DDL/resets, and verified GNOME Shell 51.1 / Signal formatting tables, see [Gateway Reference](gateway-reference.md).

---

## 1. Architecture & Core Pillars

`mypai-principal-gateway` (`127.0.0.1:22085`) isolates external messaging transports behind a single authenticated local Starlette ASGI service (`src/mypai/gateway/app.py`, `api.py`) running in `mypai-io.slice` (`mypai-gateway.service`). Agents and workflows never speak to Signal directly or load an LLM just to route commands:

- **Fail-closed security & authentication:** Binds strictly to `127.0.0.1:22085`. `GET /health` is public; `/ui*` and `/dagu*` enforce gateway-only UI session authentication (`PRINCIPAL_GATEWAY_UI_PASSWORD`, failing closed with `503` if unset and returning `401` to sandboxed agents with `PRINCIPAL_GATEWAY_TOKEN`). All `/v1/*` routes enforce Bearer authentication (`PRINCIPAL_GATEWAY_TOKEN` via `hmac.compare_digest`, failing closed with `503` if unset), while bridge-only callback routes (including `POST /v1/ui/tickets`) isolate `mypai-desktop-bridge` behind a separate `0600` `callback.token` (`403` to `PRINCIPAL_GATEWAY_TOKEN` callers). Inbound Signal events are restricted to a single allowlisted `SIGNAL_OWNER_UUID` (dropping unknown senders, group chats, typing/receipt/story envelopes, and self-echoes).
- **Canonical runtime configuration (`config/gateway.yml`):** Deployed to `~/.config/mypai/gateway.yml` and passed via `--config`. `resolve_config_file()` resolves `--config` / `MYPAI_GATEWAY_CONFIG_FILE` → `~/.config/mypai/gateway.yml` with zero repo-path lookups and fails closed if missing or invalid. Secrets (`PRINCIPAL_GATEWAY_TOKEN`, `PRINCIPAL_GATEWAY_UI_PASSWORD`, `SIGNAL_OWNER_UUID`, `SIGNAL_REST_TOKEN`, `DAGU_AUTH_BASIC_PASSWORD`) live in RAM-only `%t/sandbox-ctl/mypai.env` (`GH_TOKEN` and `HF_TOKEN` are stripped from the gateway environment; `PRINCIPAL_GATEWAY_UI_PASSWORD` is injected strictly into `services.mypai-gateway.secrets` in `mypai.yml`, never into `general.secrets` or agent sandboxes).
- **Channel-agnostic transport abstraction:** Approvals, asks, notifications, media staging, and chat turns run against the `ChannelAdapter` protocol (`src/mypai/gateway/channels/base.py`), implemented by `SignalChannel` (`:20888` SSE / `:20889` REST) alongside `SyncthingInboxWatcher` (`~/device/inbox`).
- **Deterministic zero-LLM fast paths:** Emoji reactions, swipe-replies, slash commands, bare single-approval shortcuts, native poll votes, and non-image attachment staging resolve directly in Python + PostgreSQL without waking any LLM.
- **PostgreSQL durability (`:5432`, `mypai_gateway`):** Pending/parked approvals, structured asks/polls, deferred notifications, inbound/outbound deduplication, conversation seeds, staged attachments, gateway events (with first-class `session_id` and `session_title` attribution via [`006_session_attribution.sql`](../src/mypai/gateway/migrations/006_session_attribution.sql)), persistent UI sessions (`principal_ui_sessions` via [`007_ui_sessions.sql`](../src/mypai/gateway/migrations/007_ui_sessions.sql)), and chat turns/summaries persist in PostgreSQL with atomic SQL transitions and `LISTEN principal_approval_resolved` wakeups.

```mermaid
flowchart LR
    subgraph Callers["Local Callers (:22085 + Bearer Token)"]
        MCP["principal-mcp\n(omp / agy)"]
        CLI["principal-{notify,approval,ask}\nworkflow-{notify,approval}"]
        Hooks["OmpHooksBridge / PrincipalIoExtension\n& Dagu (:22080)"]
    end

    subgraph GW["mypai-principal-gateway (127.0.0.1:22085)"]
        API["Starlette API + BearerAuthMiddleware\n(/ui · /dagu/* · /v1/* · callback.token isolation)"]
        Router["InboundRouter\n(7-level ladder · 5s grace · 2.5s/8s coalescer)"]
        Engine["PrincipalRoutingEngine\n(Presence · Delegation · CC · PARKED · Digest)"]
        Sessions["NamedSessionManager\n(principal-chat · OmpRpcProcess · form_bridge)"]
    end

    subgraph Transports["State, Desktop & Transports"]
        PG["PostgreSQL (:5432, mypai_gateway)\npgvector · pgroonga · LISTEN/NOTIFY"]
        Bridge["mypai-desktop-bridge\n(desktop-bridge.sock · GNOME 51.1 · GTK4 · /system)"]
        Sig["signal-cli (:20888 SSE / :20889 REST)"]
        Sync["SyncthingInboxWatcher\n(~/device/inbox)"]
        Media["local-router (:21080)\nWhisper STT · Kokoro TTS · Embeddings"]
        Dagu["Dagu (:22080)\nREST enqueue & dagu:// callbacks"]
    end

    MCP & CLI & Hooks --> API
    API --> Engine
    Sig -- "SSE (Last-Event-ID)" --> Router
    Sync -- "watchfiles" --> Router
    Router --> Engine & Sessions & Media
    Router -- "/workflow & /status" --> Dagu
    Engine <--> Bridge
    Engine & Sessions --> PG
    Engine -- "dagu:// callback" --> Dagu
    Engine & Sessions --> Sig
```

---

## 2. Inbound Priority Ladder (`InboundRouter`)

Every allowlisted, deduplicated inbound Signal event passes through `InboundRouter.handle_event()` (`src/mypai/gateway/inbound.py`) in strict priority order (steps 1–5 execute in `0 ms` with zero LLM cost):

| Priority | Trigger | Timing | Behavior |
| :---: | :--- | :---: | :--- |
| **1** | Emoji reaction (`👍`/`✅` or `👎`/`❌`) on pending approval `sent_ts` | `0 ms` | Atomically resolves approval (`signal:reaction`) and sends 1-line outcome; never wakes LLM |
| **1b** | Native Signal poll vote (`pollVote`) | `0 ms` | Records vote in `principal_asks`; single-choice auto-closes via `remote_delete` (or `sendPollTerminate`) and wakes waiters |
| **2** | Swipe-reply (quote) on pending approval `sent_ts` | `0 ms` | Leading `y/yes/ja/ok/approve` or `n/no/nein/deny` resolves (`signal:reply`) with trailing text saved as `note`; other text keeps approval pending and forwards to chat with `approval_context` |
| **3** | Slash command (`/...`) | `0 ms` | Deterministic handler (`/approve`, `/deny`, `/status`, `/workflow`, `/system`, `/abort`, `/close`, `/new`, `/queue`, `/dnd`, `/park`, `/unpark`, `/approvals`) |
| **4** | Bare single-approval shortcut (`y|yes|ja` or `n|no|nein`, no attachments) | `0 ms` | Resolves only when `count(pending) == 1`, `risk == "normal"`, and age `<= 300 s`; refuses to guess on `high` risk, `>1` pending, or `>5m` age |
| **5** | Voice note (`audio/*`) | `0 ms` | Reacts `🎵`, stages audio, calls Whisper `:21080/v1/audio/transcriptions` (`60 s` timeout), prepends `[Dictated via Signal voice note (MM:SS, Whisper transcript)]`, and re-enters router |
| **6** | Non-voice attachment-only (no text) | `5 s` grace | Stages to `~/agent-shared/inbox/signal/<ts>_<name>` (`50 MiB` cap, `15m` TTL). If text/voice arrives within `5 s`, bundles together; else `image/*` dispatches directly to `principal-chat` inline vision (`👀` added/removed), while non-images reply `📎 Saved <name>. Reply with instructions.` |
| **7** | Normal chat / quote of conversation seed | `2.5 s` / `8 s` | If `active` + `is_busy`, reacts `👀` and sends RPC `steer` immediately (`/queue` sends `follow_up`); otherwise coalesces multi-bubble texts over a `2.5 s` sliding window (`8.0 s` hard cap), absorbs pending attachments, and dispatches one `ChatTurnInput` |

---

## 3. Track 2 Unified Routing (`PrincipalPresenceState` & `PrincipalRoutingEngine`)

`PrincipalPresenceState` (`src/mypai/gateway/presence.py`) and `PrincipalRoutingEngine` (`src/mypai/gateway/routing.py`, backed by `desktop_client.py`, `delegation.py`, and `system_dispatch.py`) coordinate presence-aware delivery, `HIGH-RISK` CC, policy delegation, `PARKED` paused-TTL queues, and deferred notification digests across `/v1/notifications`, `/v1/approvals`, and `/v1/asks`:

- **Presence & channel resolution:** Compares `last_desktop_active_at` vs. `last_mobile_input_at`, live GNOME availability (`desktop_bridge_connected`, unlocked, DND off, `desktop_idle_ms < desktop_idle_afk_seconds * 1000`, default `300 s`), `presence.mobile_silent_hours`, and manual `/dnd` to select `desktop`, `signal`, `cc_both`, `deferred` (for normal notifications), or `parked` (for interactive approvals and asks).
- **Opt-in Signal burst auto-DND (`presence.mobile_burst_dnd`):** `PrincipalPresenceState.record_signal_outbound()` tracks outbound Signal sends over `window_minutes` and engages Signal DND for `dnd_minutes` if sends exceed `max_messages`. Strictly inactive (`active == False`) unless all three fields in `config/gateway.yml` are positive integers.
- **`HIGH-RISK` CC routing:** High-risk approvals (`risk="high"`) and `priority="high"` notifications bypass silent hours when `presence.high_risk_bypass_silent_hours: true` and carbon-copy both GNOME Desktop and Signal (`cc_both`) whenever the desktop bridge is active; resolving on either channel closes the pinned GNOME notification.
- **Stateless one-shot `routing.controller:` (`peer-controller`) with 30 s fail-safe SLA & `--output-schema`:** Non-high-risk approvals and `ask` requests from a session with a server-side `approver:` configured in `config/gateway.yml` are reviewed by `routing.controller:` (`peer-controller`, `0 MiB` retained RAM) under `routing.controller.timeout_seconds` (`30.0 s`). Instead of holding an idle RPC process, the gateway runs a stateless one-shot `omp-call --local --lifeos --ephemeral --silent --no-lifeos-prompt --tools read,grep,glob` subprocess with `--append-prompt-file ~/.omp/agent/prompts/peer-controller.md`, `--no-lsp --no-skills --no-context-files --no-rules`, and `--output-schema` serialized from `routing.controller.output_schema` in [`config/gateway.yml`](../config/gateway.yml) (`required: [decision, reason]`, `additionalProperties: false`, optional `cited_rule` and `answer` nullable strings; callers cannot inject `approver` or `system_op` via HTTP `metadata`, as reserved keys are stripped server-side). `parse_controller_verdict()` requires strict JSON (`approve | deny_adjust | deny_violation | escalate_principal | escalate_high_risk`) and fails safe to `escalate_principal` on timeout or malformed output; for `ask` requests, `approve` requires both an explicit `cited_rule` and a concrete `answer`, escalating to the principal otherwise.
- **`PARKED` paused-TTL queue & `async_follow_up`:** When the principal is unreachable (silent hours, DND, or explicit `/park` / Desktop `Later`), approvals and asks transition to `status='parked'` with `expires_at = NULL` and `ttl_remaining_seconds` frozen (`004_routing_parked_deferred.sql`). `POST /v1/asks` returns HTTP `202` with `async_follow_up: true` so `PrincipalIoExtension.ts` suspends the headless branch cleanly instead of spin-waiting. Returning from AFK (`desktop_return_debounce_seconds: 5.0`), `/dnd off`, or `/unpark` resumes remaining TTLs and sends a consolidated `Welcome back` banner.
- **Deferred notification digest:** Normal-priority notifications generated during silent hours or DND are stored in `principal_deferred_notifications`, inspectable via `GET /v1/deferred`, and delivered as a digest alongside unparked requests on return.

---

## 4. `NamedSessionManager` & On-Demand `principal-chat`

`NamedSessionManager` (`src/mypai/gateway/sessions.py`) manages generic RPC sessions configured under `sessions:` in `config/gateway.yml` using the shared `OmpRpcProcess` engine (`src/mypai/rpc/process.py`, shared with `peers-mcp`):

- **Default `principal-chat` session:** Configured as `kind: chat`, `start: on_demand`, `unload_on_idle: 3600`, `peers_role: coordinator`, `bin: lifeos` (`omp-call --local --lifeos`), `--config-overlay ~/.omp/agent/principal-chat.yml`, and `--append-prompt-file ~/.omp/agent/prompts/principal-chat.md`. Stays at `0 MiB` `omp` RAM while `idle` (`idle → waking → active → retaining → idle`), joins `daemon.sock`, and appears in `peers-mcp:list_peers` via authenticated `GET /v1/sessions`.
- **Supervisor, session titles & bounded shutdown:** A `30 s` supervisor loop auto-starts `start: always` sessions and restarts crash-enabled sessions with exponential backoff (`1 s → 60 s`). `POST /v1/sessions/{name}/stop` pauses auto-restart until `/start`. `OmpRpcProcess.ensure_awake()` exports `MYPAI_SESSION_ID` and `PI_RPC_EMIT_TITLE=1` (capturing `extension_ui_request` `method="setTitle"` frames into `session_title`, with `read_omp_session_titles()` fallback to `history.db`), and `OmpRpcTransport.shutdown_eof()` enforces `RPC_SHUTDOWN_DEADLINE_S = 25.0` (strictly below `omp`'s 30 s shutdown deadline).
- **`MYPAI_PRINCIPAL_SOURCE` & direct-final-reply contract:** `OmpRpcProcess` exports `MYPAI_PRINCIPAL_SOURCE=<session_name>`. Under [`omp/agent/prompts/principal-chat.md`](../omp/agent/prompts/principal-chat.md), `principal-chat` writes conversational replies directly as its final assistant text — placed **last** after any LifeOS assistant/Noben (`🔵`) line — while reserving `principal_notify` for structured cards, `spoiler` blocks, attachments, or TTS voice notes. When `principal_notify` or `principal_ask_question` fires with `source == chat.name`, `note_outbound_reply()` suppresses trailing assistant text to prevent duplicates; as a fallback safety net, any final assistant text ending with `SILENT: ANSWERED INLINE` (case-insensitive) is also suppressed.
- **Hybrid RRF recall & event ledger:** On `idle → waking`, `GatewayDatabase.hybrid_rrf_recall()` fuses `pgvector` HNSW cosine similarity (`:20082`) and `pgroonga` full-text search (`pgroonga_query_escape()`) across `principal_chat_summaries` and `principal_chat_turns` (falling back to `pgroonga`-only when embeddings are unavailable). Operational events (`principal_gateway_events`, tracked via `_last_seen_event_id`) are prepended as `[Gateway activity since last message]` so chat never runs blind to gateway-handled approvals, slashes, or notifications.
- **Warm-session summary & crash recovery:** On 60-minute idle timeout or `/close` (`/new`), `LifeOSChatController` loads [`omp/agent/prompts/session-summary.md`](../omp/agent/prompts/session-summary.md), requests a 5–8 bullet JSON summary, embeds/persists it to `principal_chat_summaries`, and closes `stdin` cleanly (`SessionEnd` → LifeOS `USER/MEMORY`). On startup, `reconcile_orphaned_sessions()` summarizes orphaned sessions via `:21080/v1/chat/completions`.
- **`omp` `formDialog` & RPC UI bridge (`src/mypai/gateway/form_bridge.py`, `chat.py`):** When `lifeos --rpc-ui` (`omp-call --local --lifeos --rpc-ui`) exports `MYPAI_RPC_FORM_BRIDGE=1`, `PrincipalIoExtension.ts` skips intercepting `ask` so `omp`'s native `AskTool` emits `extension_ui_request` (`method="form"`) HTML payloads. `LifeOSChatController` cancels the typing keepalive, parses `ParsedOmpForm`, and routes single-field prompts, desktop-capable multi-field dialogs, or `PARKED` requests through `PrincipalRoutingEngine.route_ask()` (walking multi-field forms sequentially as Signal polls when mobile), returning `extension_ui_response` (`data`, `cancel`, or `timed_out`). Tool-approval `select` prompts marked `approval: true` (`omp >=19.5.1`) route through `PrincipalRoutingEngine.route_approval()` (`pick_approval_select_option()`), while unsupported interactive prompts (including `19.6.1` `searchSelect`) cancel cleanly so RPC sessions never hang.

---

## 5. Multimodal Delivery & Signal UX

### Signal Transport (`:20888` SSE + `:20889` REST)

- **Inbound SSE (`:20888`):** Persistent connection to `GET /api/v1/events` sending `Last-Event-ID` on reconnect, with jittered exponential backoff (`1 s → 30 s`) on both errors and unexpected clean EOFs. Self-echo timestamps and `principal_inbound_dedup` hits drop before routing.
- **Native polls, `remote_delete` & multi-select UX:** `POST :20888/api/v1/rpc` invokes `sendPollCreate` (`no-multi: not allow_multiple`). Under `signal.poll_cleanup: remote_delete`, resolved Signal polls delete cleanly via `DELETE :20889/v1/remote-delete/{account}` (falling back to `sendPollTerminate`). On multi-select polls (`allow_multiple=True`), reacting `👍` finalizes with current selections (or `default_option`) and `👎` cancels. `principal-chat` poll answers stay quiet (or inject `[Poll vote ...]` when `mode="async"`), while external/Dagu polls emit a compact `🟢 **Poll answered**` or `⚪ **Poll cancelled**` bubble.
- **Serialized outbound REST (`:20889`) & `/v1/accounts`:** Single-worker `asyncio.Queue` sends `POST :20889/v2/send` with `250 ms` minimum pacing, `3,500`-char chunking (preserving fenced code blocks with `[i/n]`), `10m` outbound idempotency cache, and `3×` retry (`1 s, 3 s, 9 s`). `SignalChannel.start()` auto-discovers `SIGNAL_ACCOUNT` via `GET :20889/v1/accounts` (supporting v0.102 `{"number": "..."}` objects).
- **Read receipts & delayed typing:** Inbound Signal messages immediately send a silent `read` receipt (`POST :20889/v1/receipts/{account}`). On `turn.channel == "signal"`, typing indicators (`PUT :20889/v1/typing-indicator/{account}`) start only after `5 s` (`chat_typing_delay_seconds`), refresh every `10 s`, and clear with `DELETE` on completion.

### Gateway-Native TTS (`voice_text`) & Inline Vision (`👀`)

- **Gateway-native TTS (`voice_text`):** `POST /v1/notifications`, `principal_notify`, `principal-notify --voice`, and `workflow-notify --voice` accept `voice_text`, `voice`, and `voice_model`. `MediaPipeline.synthesize_tts()` (`src/mypai/gateway/media.py`) synthesizes `mp3` (`audio/mpeg`) via `local-router` (`:21080/v1/audio/speech`) into `.tts-tmp/voice-note-*.mp3`, attaches it first, forces Signal delivery (`force_signal=True`), and unlinks the temporary `.mp3` immediately in `finally`.
- **Inline vision & removable `👀`:** `LifeOSChatController._encode_rpc_images()` encodes staged `image/*` attachments (up to `MAX_INLINE_IMAGE_BYTES = 10 MiB` each) into `omp` RPC `ImageContent` frames (`images` array on `prompt` / `steer`) for both Signal and Syncthing image drops. During image turns, the gateway adds `👀` via `POST :20889/v1/reactions/{account}` and silently removes it in `finally` via `DELETE :20889/v1/reactions/{account}` (`SignalChannel.remove_reaction()`).

### Signal Formatting Highlights

- **Executive abstract above the fold:** Keep summaries concise at the top (before Signal's ≈750–800-char / ~18-line "Weiterlesen" fold) and place long logs, tables, or diffs inside `||spoiler||` (`--spoiler` or `<details><summary>...</summary>...</details>`).
- **Clickable loopback URLs:** Always use `http://127.0.0.1:<port>/...` (Signal Desktop skips `http://localhost:<port>/...` linkification; `[label](url)` renders as `label (url)`).
- **LifeOS `◆` sanitization & badges:** `sanitize_signal_text()` replaces leading `◆` (`U+25C6`) with `💎`; approval IDs attach source/risk badges directly (`🟡 **AP-75⚡**`, `🔴 **AP-76🏠**`, `🟢 **AP-78☁️**`).

---

## 6. GNOME Desktop Bridge (`mypai-desktop-bridge`) & `/system` Ops

`~/.local/bin/mypai-desktop-bridge` (`src/mypai/desktop/bridge.py`) runs as an unsandboxed host companion unit in `mypai-io.slice` with **zero keyring or `org.freedesktop.secrets` access**:

- **Socket & `0600` `callback.token` isolation:** Exposes a `0600` Unix socket at `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` inside `RuntimeDirectory=mypai/desktop-bridge` (`expose_sockets` mounts that directory exclusively into `mypai-gateway`). On startup, `write_callback_token()` atomically writes a per-launch `0600` `callback.token` next to the socket. `BearerAuthMiddleware` restricts the 5 bridge callback routes (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/desktop`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) exclusively to `callback.token` (and accepts either gateway or callback token on `POST /v1/park`), returning `403` to callers using the general `PRINCIPAL_GATEWAY_TOKEN` so agents cannot forge desktop presence, resolve their own approvals, or mint UI launch tickets.
- **Presence & systemd/cgroup inspection:** Polls GNOME Mutter `IdleMonitor`, `org.gnome.ScreenSaver`, and `gsettings org.gnome.desktop.notifications show-banners` to push `POST /v1/presence/desktop`. `src/mypai/desktop/inspector.py` serves `GET /v1/mypai` (`mypai.target` units, slices, timers) and `GET /v1/proc` (`mypai.slice` cgroup process tree), proxied at `:22085/v1/{mypai,proc}`.
- **Two-state GNOME Shell 51.1 notifications & opt-in GTK4 dialogs:** Maintains a persistent `dbus_fast.aio.MessageBus` connection so GNOME Shell unicasts `ActionInvoked` and `NotificationClosed`. Interactive requests use `Urgency.CRITICAL` (`Approve`, `Deny`, `Details…` or quick-pick `pick:<id>:<idx>` + `Answer on Desktop`), and `open_ui:<path>` actions (as well as `POST /v1/ui/open` on the bridge UDS) call `POST /v1/ui/tickets` and `xdg-open http://127.0.0.1:22085/ui/auth?ticket=...`. `format_for_desktop()` formats a `<= 40`-char plain title (no color emojis, using Adwaita `app_icon` names instead) and a `<= 60`-char line-1 punchline followed by `• ` details (`<= 360` chars) for clean 1-line collapsed / 6-line expanded banners. Clicking `Details…` or `Answer on Desktop` launches `mypai.desktop.dialog` (GTK4/Libadwaita), including a `Later` button that parks that single `request_id` (`POST /v1/park`); explicit banner dismissal (`reason == 2`) triggers immediate Signal fallback (`POST /v1/desktop/dismissed`).
- **Hardened `/system` ops (`SystemOpsManager`, `src/mypai/desktop/system_ops.py`):** Opt-in via `--enable-system-ops` and fixed `--upgrade-source <repo>` (default OFF → `403`). Restricts operations to `ALLOWED_RESTART_UNITS` and `ALLOWED_UPGRADE_TARGETS` (`mypai`, `signal`, `syncthing`, `all`). Every `/system restart` or `/system upgrade` runs host `POST /v1/system/preflight` (checking `systemctl --user show` or validating manifests via isolated `python -I` host `sandbox-ctl` + hardened `git status`), computes a SHA-256 `preflight_digest` (`HEAD` + porcelain status + manifest and `sandbox-ctl` hashes), and opens a mandatory `HIGH-RISK` (`cc_both`) approval. Before executing inside a detached `systemd-run --user` transient unit (`mypai-sysop-*`), `SystemOpsManager` recomputes the digest and aborts if the source repo changed after preflight (preventing TOCTOU tampering). Agent API requests (`/v1/system/{restart,upgrade}`) additionally require `system_ops.allow_agent_requests: true` and `X-MyPAI-Peers-Role: admin`.

---

## 7. Syncthing Drop-Folder Watcher & Control Plane UI

### Syncthing Drop-Folder Watcher (`SyncthingInboxWatcher`)

`SyncthingInboxWatcher` (`src/mypai/gateway/channels/syncthing.py`) watches `syncthing.inbox_dir` (`~/device/inbox`) via `python-watchfiles`:

- **Startup watermark & ignore rules:** `snapshot_watermark()` records existing `mtime_ns` values on startup so restarts never replay historical drops; `is_ignored_syncthing_path()` skips hidden dotfiles, `~syncthing~`, `.tmp`, and paths escaping `inbox_dir`.
- **Debounce & storm protection:** Waits `debounce_seconds` (`4.0 s`) before `flush_pending()`; batches exceeding `storm_threshold_files` (`5`) suppress individual staging and emit a single `syncthing_storm` summary (`30 s` cooldown).
- **Dedup & inline vision:** Deduplicates in `principal_inbound_dedup` (`channel="syncthing"`), stages files via `MediaPipeline` (or Whisper STT for audio), steers busy `principal-chat` turns, and dispatches image-only drops (`all_images`) directly to `principal-chat` inline vision with automatic `👀` add/remove.

### Authenticated Interactive Control Plane UI (`:22085/ui`), `/dagu/` Proxy & SSE Push

`src/mypai/gateway/overview.py`, `src/mypai/gateway/ui_assets.py`, `src/mypai/gateway/ui_assets/`, and `src/mypai/gateway/routes/{auth,ui}.py` serve the zero-build-step **`🏠 MyPAI Control Plane (:22085)`** dashboard at `http://127.0.0.1:22085/ui` with `Cache-Control: no-store`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, cache-busted static `/ui/assets/*` CSS/ES modules, and a **System / Light / Dark** theme toggle (`localStorage` `mypai-color-scheme`):

- **Gateway-only UI credential & Postgres-backed sessions ([`007_ui_sessions.sql`](../src/mypai/gateway/migrations/007_ui_sessions.sql)):** `PRINCIPAL_GATEWAY_UI_PASSWORD: "kpxc://mypai/mypai@gateway-ui.localhost"` is injected strictly into `services.mypai-gateway.secrets` in [`mypai.yml`](../mypai.yml) (never into `general.secrets` or agent sandboxes) and fails closed with `503` if unset. `UiAuthManager` (`src/mypai/gateway/ui_auth.py`) persists sessions in `principal_ui_sessions`, storing SHA-256 hashed opaque session tokens, per-session `csrf_token`, `pw_fingerprint` (auto-invalidating all sessions if the UI password rotates), `auth_method` (`password` | `ticket`), and `expires_at` (`24h` default TTL). The `mypai_ui_session` cookie uses `HttpOnly; SameSite=Strict; Path=/`, and **Sign Out** (`POST /ui/logout`) permanently deletes the row in Postgres (surviving gateway restarts).
- **Two login flows:**

  1. `GET/POST /ui/login` (KeePassXC autofill for `mypai@gateway-ui.localhost`).
  2. `30 s` single-use launch tickets: [`bin/mypai-ui-open`](../bin/mypai-ui-open) / `mypai-control-plane.desktop` (and GNOME notification `open_ui:` actions) call `mypai-desktop-bridge` UDS `POST /v1/ui/open` → gateway `POST /v1/ui/tickets` (strictly guarded by `callback.token` ONLY, rejecting `PRINCIPAL_GATEWAY_TOKEN` with `403`) → `xdg-open http://127.0.0.1:22085/ui/auth?ticket=...` → burns the ticket, sets the cookie, and `303`-redirects.

- **CSRF & Origin hardening:** All mutating UI routes (`POST /ui/actions`, `/ui/presence`, `/ui/digest/deliver`, `/ui/digest/mark-read`, `/ui/logout`) require a valid session cookie + constant-time `X-UI-CSRF` + strict `Origin` / `Sec-Fetch-Site: same-origin` checks (`403` on failure) and log every mutation to `principal_gateway_events` (`event_kind="ui_action"`, `source="ui"`, `channel="ui"`). Sandboxed agents carrying `PRINCIPAL_GATEWAY_TOKEN` receive `401` on `/ui*` and `/dagu*`, and `403` on `/v1/ui/tickets`.
- **Seamless authenticated Dagu proxy (`/dagu/*`, `src/mypai/gateway/dagu_proxy.py`):** [`workflows/dagu/config.yaml`](../workflows/dagu/config.yaml) sets `base_path: "/dagu"` (`DEFAULT_DAGU_BASE_URL = "http://127.0.0.1:22080/dagu"`, `DEFAULT_DAGU_MCP_URL = "http://127.0.0.1:22080/dagu/mcp"`, [`workflows/dagu/base.yaml`](../workflows/dagu/base.yaml) `DAGU_URL = "http://127.0.0.1:22080/dagu"`). `mypai-gateway` exposes `/dagu` → `307 /dagu/` and `/dagu/{path:path}` as a pass-through reverse proxy injecting `Authorization: Basic` server-side, stripping the gateway `Cookie` and upstream `WWW-Authenticate` (zero Basic Auth prompt), enforcing same-origin on mutating methods, and streaming SSE cleanly.
- **Zero-polling SSE push (`GET /ui/events`, `src/mypai/gateway/events.py`):** In-process `UiEventBus` pushes live updates on state mutations (`approvals`, `asks`, `digest`, `presence`, `events`) with `25 s` keepalives. Heavy host snapshots (`Processes` / `Inference`) refresh on tab open + manual **Refresh**, with opt-in `Auto-poll: Off (SSE) | 10s | 30s` active only when `document.visibilityState === "visible"`.
- **5-Tab Control Plane UI (`src/mypai/gateway/overview.py` + `src/mypai/gateway/ui_assets/`):** The header shows `SSE Live` status + last event time, clickable **Presence / DND** toggle, `Auto-poll` selector (default `Off`), **Refresh**, **Theme**, **Sign Out**, and service health pills including authenticated **Workflows (Dagu) ↗** (`/dagu/`), alongside the canonical 4-bucket status ribbon (`🤖 running(workflows)/idle | 🔔 notifications · 🟡 approvals · ❓ asks · 💬 conversations`, shared with Signal `/status`) and `build_overview()` session attribution (`session_id` / `session_title` from `PI_RPC_EMIT_TITLE=1`, `history.db` `session_titles`, Dagu metadata, and Postgres):

  1. `Approvals & Questions` — interactive **Pending & Parked** cards (`Approve Once` / `Deny` / `Answer` / `Park` / `Cancel`, with session title/ID/LLM attribution) + filterable **Recent History** of the last 15 resolved items.
  2. `Sessions` — unified sessions/agents table + clickable row filtering for **Recent RPC Turn Telemetry**.
  3. `Activity` — **Deferred Digest Queue** (with **Deliver Digest Now** / **Mark Read**) + filterable **Routing & Notification Feed**.
  4. `Processes` — `mypai.target` services & timers + `mypai.slice` process tree (extensible for Phase 8 `M1`).
  5. `Inference` — live `:21080` backend/model status + link to `:21080/ui`.

> Phase 7 `M3` will extend `:22085/ui` with interactive A2UI (`ui_surface`) rendering — see [A2UI Design Note](a2ui-design-note.md).

![MyPAI Control Plane](assets/screenshots/control-plane.png)
