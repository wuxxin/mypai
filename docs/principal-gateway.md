# Principal Gateway (`mypai-principal-gateway`, `:22085`)

Deterministic, fail-closed, channel-agnostic I/O hub between the principal (human) and MyPAI (`omp`, `agy`, `lifeos`, Pulse, and Dagu).

---

## 1. Purpose & Design Goals

`mypai-principal-gateway` (`127.0.0.1:22085`) isolates external messaging transports behind a single authenticated local service so agents and workflows never talk to Signal directly or load LLMs just to route commands:

- **Fail-closed security:** Binds strictly to `127.0.0.1:22085`, enforces Bearer authentication (`PRINCIPAL_GATEWAY_TOKEN`) on every route except `/health`, and restricts inbound Signal events to a single allowlisted `SIGNAL_OWNER_UUID` (dropping unknown senders, group chats, typing/receipt/story envelopes, and self-echoes).
- **Channel-agnostic transport abstraction:** All routing, approvals, polls, media staging, and chat turns operate against the `ChannelAdapter` protocol (`src/mypai/gateway/channels/base.py`), implemented by `SignalChannel` (`src/mypai/gateway/channels/signal.py`) alongside the `SyncthingInboxWatcher` drop-folder watcher (`src/mypai/gateway/channels/syncthing.py`).
- **Deterministic zero-LLM fast paths:** Emoji reactions, swipe-replies, slash commands (`/approve`, `/deny`, `/status`, `/workflow`, `/system`, `/abort`, `/close`, `/new`, `/queue`, `/dnd`, `/park`, `/unpark`, `/approvals`), native poll votes, and non-image attachment staging resolve directly in Python + PostgreSQL without waking any LLM.
- **Single-winner concurrency & durability:** Pending/parked approvals, structured asks / native Signal polls, deferred notifications, inbound/outbound deduplication, conversation seeds, staged attachments, and chat turns/summaries persist in PostgreSQL (`:5432`) with atomic SQL transitions and `LISTEN/NOTIFY` wakeups.
- **Track 2 unified routing, generic sessions, `formDialog` & Control Plane UI:** Bridges deterministic I/O (`DaguWorkflowTrigger`, `PrincipalPresenceState`, `PrincipalRoutingEngine`, and `NamedSessionManager` managing generic sessions such as `principal-chat` at `0 MiB` `omp` RAM when `idle`, alongside stateless one-shot `routing.controller:` `peer-controller`) with `HIGH-RISK` CC routing, 30s fail-safe `approver:` controller delegation, `PARKED` paused-TTL queueing (`async_follow_up`), deferred notification digests, `omp` `formDialog` (`extension_ui_request` `method="form"`) bridging, a minimal read-only Control Plane Web UI (`:22085/ui`), `mypai-desktop-bridge` (`$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock`), and Syncthing drop-folder routing.

---

## 2. Runtime & Storage Architecture

`~/.local/bin/mypai-principal-gateway` (deployed from `bin/mypai-principal-gateway` with Python modules in `~/.local/share/mypai/src/mypai`) launches `mypai.gateway.app:main`, running a Starlette ASGI app (`src/mypai/gateway/api.py`) under `uvicorn` on `127.0.0.1:22085` as `mypai-gateway.service` in `mypai-io.slice` (`mypai.yml`, with `GH_TOKEN`, `HF_TOKEN`, and `DAGU_AUTH_BASIC_PASSWORD` stripped from its environment and `$XDG_RUNTIME_DIR/mypai/desktop-bridge` mounted exclusively from `mypai-desktop-bridge`).

```mermaid
flowchart LR
    subgraph Callers["Local Callers (:22085 + Bearer Token)"]
        MCP["principal-mcp\n(omp / agy)"]
        CLI["bin/principal-{notify,approval,ask}"]
        Hooks["OmpHooksBridge.ts\n& Dagu (:22080)"]
    end

    subgraph GW["mypai-principal-gateway (127.0.0.1:22085)"]
        API["Starlette API + BearerAuthMiddleware"]
        Router["InboundRouter\n(7-level ladder · 5s grace · 2.5s/8s coalescer)"]
        Appr["ApprovalService & PollService\n(10s TTL reaper · dagu:// callbacks)"]
        Media["MediaPipeline\n(~/agent-shared/inbox/signal · 50 MiB)"]
    end

    subgraph Data["State & Transports"]
        PG["PostgreSQL (:5432, mypai_gateway)\npgvector · pgroonga · LISTEN/NOTIFY"]
        SigSSE["signal-cli (:20888)\nSSE events & JSON-RPC polls"]
        SigREST["signal-cli Go REST (:20889)\nserialized queue · 250ms pace · 3x retry"]
        Whisper["local-router (:21080)\nWhisper STT"]
        Dagu["Dagu (:22080)\nREST v1 enqueue & step approve/reject"]
    end

    MCP & CLI & Hooks --> API
    API --> Appr
    SigSSE -- "Inbound SSE" --> Router
    Router --> Appr & Media
    Router -- "/workflow & /status" --> Dagu
    Media -- "audio/*" --> Whisper
    Appr & API -- "SQL + LISTEN/NOTIFY" --> PG
    Appr -- "dagu:// callback" --> Dagu
    Appr & Router -- "Queued outbound" --> SigREST
    Appr -- "sendPollCreate / Terminate" --> SigSSE
```

### Runtime Configuration & Authentication

Configuration lives in `GatewayConfig` (`src/mypai/gateway/config.py`, `MYPAI_GATEWAY_*` env prefix with unprefixed canonical env fallbacks):

- **Bearer auth (`BearerAuthMiddleware`):** Every endpoint except `GET /health` requires `Authorization: Bearer <PRINCIPAL_GATEWAY_TOKEN>`, validated via `hmac.compare_digest`. If `PRINCIPAL_GATEWAY_TOKEN` is empty or unset, all protected routes fail closed with HTTP `503` (missing header → `401`, wrong token → `403`).
- **Sender allowlist & auto-discovery:** `parse_signal_envelope()` accepts envelopes only from `SIGNAL_OWNER_UUID` (plus Note-to-Self `syncMessage.sentMessage` addressed to `SIGNAL_OWNER_UUID`). If `SIGNAL_ACCOUNT` is unset, `SignalChannel.start()` auto-discovers the linked account via `GET http://127.0.0.1:20889/v1/accounts`, supporting both legacy string entries and `signal-cli-rest-api` v0.102 `{"number": "..."}` objects.
- **No direct KeePassXC inside the sandbox:** `PRINCIPAL_GATEWAY_TOKEN` and `SIGNAL_OWNER_UUID` are injected on the host into RAM-only `%t/sandbox-ctl/mypai.env` by `mypai-secrets.service`.
- **Canonical `config/gateway.yml` (`~/.config/mypai/gateway.yml`):** Gateway runtime configuration lives in [`config/gateway.yml`](../config/gateway.yml) (synced to `~/.config/mypai/gateway.yml` by `mypai.yml`'s `hooks.install` and passed via `mypai-principal-gateway --config $HOME/.config/mypai/gateway.yml`). On startup, `resolve_config_file()` resolves the active file in priority order: `--config` / `MYPAI_GATEWAY_CONFIG_FILE` → `~/.config/mypai/gateway.yml` (self-contained, with zero repo-path lookups and never falling back to `mypai.yml`). `load_gateway_file()` validates `GatewayFileConfig` (`presence`, `routing`, `signal`, `syncthing`, `ui`, and top-level `sessions[]`) and fails closed with `FileNotFoundError` / `ValueError` if the config file is missing, empty, invalid YAML/schema, or passes a legacy embedded `gateway:` block.

### PostgreSQL (`:5432`, `mypai_gateway`)

`GatewayDatabase` (`src/mypai/gateway/db.py`) manages an `asyncpg` pool (`min_size=2`, `max_size=10`) with JSONB and `pgvector` codecs, applies numbered SQL migrations idempotently (`schema_migrations`), and maintains a dedicated `LISTEN principal_approval_resolved` connection to wake long-polling approval and poll callers immediately:

| Migration / Object | Type | Purpose |
| :--- | :--- | :--- |
| `001_initial.sql` → `principal_approval_seq` | Sequence | Monotonic IDs formatted as `AP-01`, `AP-02`, ... |
| `principal_inbound_dedup` | Table | PK `(channel, sender_id, envelope_ts, event_kind)` prevents duplicate handling across SSE reconnects |
| `principal_outbound_dedup` | Table | Stores `idempotency_key` for `10m` (`600 s`) to suppress duplicate outbound sends |
| `principal_approvals` | Table | Approval state machine (`pending`, `approved`, `denied`, `expired`, `cancelled`), `risk` (`normal` / `high`), `mode` (`wait` / `async`), `sent_ts`, `callback_url` |
| `principal_conversation_seeds` | Table | Proactive openers (`sent_ts`, `topic`, `context_ref` JSONB, `24h` default TTL, `consumed_at`) |
| `principal_pending_attachments` | Table | Staged attachment metadata (`file_path`, `mime_type`, `size_bytes`, `15m` default TTL, `consumed_at`) |
| `principal_chat_turns` | Table | Chat turn ledger with `vector(1024)` HNSW cosine index + conditional `pgroonga` full-text index (`pgroonga_query_escape()`) |
| `principal_chat_summaries` | Table | Session summaries with `vector(1024)` HNSW cosine index + conditional `pgroonga` index (`pgroonga_query_escape()`) |
| `002_polls.sql` → `principal_polls` | Table | Initial Signal poll & ask table (renamed to `principal_asks` in `005_neutral_asks.sql`) |
| `003_gateway_events.sql` → `principal_gateway_events` | Table | Operational gateway events (`event_kind`, `source`, `channel`, `summary`, `payload` JSONB, `caller_type`, `llm`, `created_at`, `expires_at` with 14-day default TTL pruning) |
| `004_routing_parked_deferred.sql` | Migration | Extends `principal_approvals` & `principal_asks` with `parked` status (`expires_at` nullable), `ttl_remaining_seconds`, `parked_at`, `delegated_to`, `delegation_verdict` JSONB, `desktop_notification_id`, `routing_target`, `kind`, and `answer`; adds `principal_deferred_notifications` (`source`, `title`, `body`, `priority`, `payload`, `created_at`, `delivered_at`) |
| `005_neutral_asks.sql` → `principal_asks` | Migration | Renames `principal_polls` → `principal_asks` (and indexes `idx_principal_asks_{status_expires,sent_ts,parked}`), sets `kind` default to `'ask'`, reserves `ui_surface JSONB` for Phase 7 A2UI ([A2UI Design Note](a2ui-design-note.md)), and adds `caller_type` & `llm` (`cloud\|local`) columns to `principal_gateway_events` |

### Signal Transport (`:20888` Inbound SSE / JSON-RPC + `:20889` Outbound REST)

- **Inbound SSE (`:20888`):** Single persistent connection to `GET http://127.0.0.1:20888/api/v1/events` sending `Last-Event-ID` on reconnect for stream resume, with jittered exponential reconnect backoff (`1.0 s` to `30.0 s`) applied on both exceptions and unexpected clean EOFs. Self-echo timestamps (`_own_sent_timestamps`, bounded at 1,000 recent sends) and `principal_inbound_dedup` hits are dropped before routing.
- **JSON-RPC Polls, `remote_delete` Cleanup & Multi-Select UX (`:20888` / `:20889`):** `POST http://127.0.0.1:20888/api/v1/rpc` invokes `signal-cli` `sendPollCreate` (setting `no-multi: not allow_multiple`) and `sendPollTerminate` (`poll-timestamp`). When `signal.poll_cleanup: remote_delete` (default in `config/gateway.yml`), resolved Signal polls are cleaned up via `DELETE http://127.0.0.1:20889/v1/remote-delete/{account}` (falling back to `sendPollTerminate` if deletion fails). On multi-select polls (`allow_multiple=True`), reacting `👍` finalizes the poll with current selections (or `default_option`) via `finalize_poll_by_sent_ts()` and reacting `👎` cancels it. `_handle_poll_resolved_ux()` applies split outcome UX: `principal-chat` poll answers remain quiet (or inject `[Poll vote ...]` as a `follow_up`/chat turn when `mode="async"`), whereas external/Dagu polls emit a compact `🟢 **Poll answered**` or `⚪ **Poll cancelled**` confirmation bubble.
- **Serialized Outbound REST (`:20889`):** A single-worker `asyncio.Queue` delivers `POST http://127.0.0.1:20889/v2/send` sequentially with `0.25 s` (`250 ms`) minimum pacing between chunks, `3,500`-character chunking on paragraph/newline/space boundaries (closing and reopening fenced ```` ``` ```` code blocks with `[i/n]` prefixes), `base64_attachments` encoded as `data:<MIME>;filename=<NAME>;base64,<DATA>` URIs, `10m` (`600 s`) outbound idempotency caching, and `3×` retry (`1 s`, `3 s`, `9 s` backoff) on transport/HTTP errors (never retrying once a `2xx` response is received). Reactions use `POST :20889/v1/reactions/{account}` to add and `DELETE :20889/v1/reactions/{account}` (`SignalChannel.remove_reaction()`) to silently remove; live typing indicators use `PUT`/`DELETE :20889/v1/typing-indicator/{account}` (refreshed every `10 s` while `principal-chat` is generating and cleared immediately on turn completion or shutdown).

---

## 3. Signal UX & Formatting Contract (Verified Live)

Outbound formatting (`src/mypai/gateway/formatting.py`, `src/mypai/gateway/approvals.py`, and `src/mypai/gateway/channels/signal.py`) is tuned to Signal Desktop and Signal Mobile rendering constraints verified live.

### Outbound Notification Modes & Spoilers

`POST /v1/notifications` (and `bin/principal-notify` / `principal_notify`) supports three outbound modes (plus optional `ui_surface` / `a2ui` payload reserved for Phase 7; see [A2UI Design Note](a2ui-design-note.md)):

1. **`text` (default):** Sends plain text (`text_mode="normal"`). Supplying `spoiler` switches the message to `text_mode="styled"` and appends `||...||`.
2. **`markdown` (`--markdown`):** Converts common Markdown into Signal's native `text_mode="styled"` syntax (`format_markdown_for_signal`), preserving inline `` `code` `` spans verbatim while mapping `#..######` headings to `**bold**`, `-`/`*`/`+` lists to `•` bullets, horizontal rules to `───`, fenced code blocks line-by-line to `` `code` ``, `~~strike~~` to `~strike~`, `__bold__` to `**bold**`, `[label](url)` to `label (url)`, and `<details><summary>Title</summary>Body</details>` to `**Title**\n||Body||`.
3. **`structured` card (`--title` or `mode="structured"`):** Renders an icon + `**title**` header, optional description (optionally Markdown-formatted when `markdown=True`), `• **Key:** Value` metadata lines, optional `||spoiler||`, and an `*italic footer*`.

Any `spoiler` text or `<details>` body passes through `format_spoiler_block()`, which wraps content in Signal's native `||...||` spoiler syntax and escapes embedded `||` sequences as `¦¦` so Signal does not split the block prematurely.

### Signal Rendering Rules & Constraints

- **Observed "Weiterlesen" fold (≈750–800 chars / ~18 lines):** Both Signal Desktop and Signal Mobile collapse messages behind a "Weiterlesen" fold past roughly 750–800 characters (~18 lines). Always place a short, lockscreen-friendly executive abstract at the top and push long logs, diffs, or tracebacks into `||spoiler||` (`--spoiler` or `<details>`).
- **URL clickability (`127.0.0.1` vs `localhost`):** Signal Mobile linkifies all tested URLs (including `localhost`), whereas Signal Desktop linkifies `https://...`, bare domains, and `http://127.0.0.1:<port>/...` **but skips `http://localhost:<port>/...`**. Signal also intentionally disallows hidden hyperlink labels (`[label](url)` renders as `label (url)`). Always emit `http://127.0.0.1:<port>/...` URLs (for example `http://127.0.0.1:22080/dag-runs/...`).
- **Leading `◆` (`U+25C6`) auto-sanitization:** `sanitize_signal_text()` replaces any leading LifeOS Black Diamond `◆` (`U+25C6`, which renders as tofu on several Signal fonts) with `💎` across outbound messages and native poll questions/options.

### Gateway-Native TTS (`voice_text`)

`POST /v1/notifications`, `principal_notify` (`principal-mcp`), `bin/principal-notify --voice` (`--voice-name`, `--voice-model`), and `bin/workflow-notify --voice` support gateway-native spoken audio notes via `voice_text`, `voice`, and `voice_model`:

- **Audio-only or atomic audio+text:** Pass `voice_text` alone to send a standalone voice note, or alongside `text` / `title` to deliver an atomic audio+text message.
- **Synthesis & cleanup:** `MediaPipeline.synthesize_tts()` (`src/mypai/gateway/media.py`) calls `local-router` (`:21080/v1/audio/speech`) to synthesize `mp3` (`audio/mpeg`) into `.tts-tmp/voice-note-*.mp3`, attaches it first in `attachments`, routes the notification directly to Signal (`force_signal=True`), and unlinks the temporary `.mp3` file immediately after send completes.

### Semantic Badge & Status-Dot Palette

Approval prompts, outcomes, and `/status` listings attach compact source badges directly to the approval ID (`AP-75<emoji>`) so the ID stays unbroken for quick copy/typing alongside `/approve <number>`:

| Token | Meaning | Source / Condition |
| :--- | :--- | :--- |
| `💎` | LifeOS | `source` starts with `lifeos` (and auto-sanitized leading `◆`) |
| `🏠` | Local `omp` | `source` starts with `omp`, `claude-shim`, or `pulse` |
| `☁️` | Cloud `agy` | `source` starts with `agy` or `antigravity` |
| `⚡` | Workflow (`Dagu`) | `source` starts with `dagu` or `workflow` |
| `🟡` | Normal pending approval | `risk == "normal"` |
| `🔴` | High-risk pending approval | `risk == "high"` (prefixed with `High risk:`) |
| `🟢` | Approved outcome | `decision == "approved"` |
| `⛔` | Denied / cancelled / not found | `decision` in `denied`, `cancelled`, or unknown `/workflow` |
| `⏱️` | Expired outcome | Approval TTL reaped (`status == "expired"`) |
| `⚠️` | Warning / error | Validation usage hint, Dagu unreachable, or attachment/STT failure |

---

## 4. Verified Channel Formatting & Capabilities Reference

Channel adapters and formatters (`src/mypai/gateway/formatting.py`, `src/mypai/gateway/channels/signal.py`, `src/mypai/desktop/bridge.py`) target exact upstream client constraints verified against GNOME Shell 51.1 and `signal-cli-rest-api` v0.102.

### GNOME Shell 51.1 (`org.freedesktop.Notifications`)

Verified against GNOME Shell 51.1 (`messageList.js`, `notificationDaemon.js`, `util.js`):

- **Hard string caps (`Intl.Segmenter`):** `MAX_TITLE_LENGTH = 150` graphemes, `MAX_BODY_LENGTH = 850` graphemes, and `MAX_NOTIFICATION_BUTTONS = 3` action buttons.
- **Banner width & wrapping:** `.notification-banner { width: 34em; }` using `Pango.WrapMode.WORD_CHAR` (~55–60 characters per line after the 48px icon and padding).
- **Collapsed vs. expanded states (`LabelExpanderLayout`):** Collapsed banners show **1 single line** ellipsized at the end (`...`); expanding reveals up to `DEFAULT_EXPAND_LINES = 6` wrapped lines (~330–360 characters).
- **Newline flattening:** `Message.set title` and `Message.set body` replace **every** `\n` with `' '` (`text.replace(/\n/g, ' ')`).
- **Markup asymmetry (`Util.fixMarkup`):** `title` runs `Util.fixMarkup(text, false)` (plain text only — do **not** XML-escape titles or `&amp;` renders literally); `body` runs with `useBodyMarkup = true` (`Util.fixMarkup(text, true)`), allowing only `<b>`, `<i>`, `<u>`, and standard XML entities (`&amp;`, `&lt;`, `&gt;`, `&quot;`, `&apos;`) while auto-highlighting URLs via `URLHighlighter`.
- **`format_for_gnome()` design (`src/mypai/gateway/formatting.py`):**

  - Strips Markdown/Signal syntax via `strip_markdown_for_plain()` and strips leading color emoji glyphs from the plain `<= 40`-character title (un-escaped) — live-verified on GNOME Shell 51.1 where `Noto Color Emoji` in `.message-title` scales to a ~96px bitmap strike; semantic iconography is instead mapped via `resolve_gnome_icon()` to native Freedesktop/Adwaita `app_icon` names (`emblem-ok-symbolic`, `dialog-warning`, `dialog-error`, `dialog-question`, `mail-unread`, `dialog-information`).
  - Places a `<= 60`-character standalone punchline on line 1 so the collapsed 1-line banner never cuts mid-thought.
  - Formats structured `• ` details on lines 2+ so items remain cleanly delimited even after GNOME flattens `\n` → `' '`.
  - Caps the unescaped body at `360` characters (`GNOME_BODY_MAX_CHARS`, matching the 6-line expanded view) and XML-escapes `&`, `<`, `>` via `html.escape(..., quote=False)`.

### Signal (`signal-cli-rest-api` v0.102)

- **Line wrapping & chunking:** Native `\n` newlines are preserved; the gateway chunks outbound messages at `3,500` characters on paragraph/newline/space boundaries; Signal Desktop & Mobile fold long messages past ~`750` characters ("Weiterlesen").
- **Styled text (`text_mode: "styled"`, `textstyleparser.go`, UTF-16 ranges):** Supports `**bold**`, `*italic*`, `~strikethrough~`, `` `monospace` ``, and `||spoiler||` (literal syntax characters escape with `\`, and embedded `||` inside spoilers escape as `¦¦`).
- **Native polls, reactions, typing & receipts:** Polls use `POST /v1/polls/{account}` (or `sendPollCreate` / `sendPollTerminate` JSON-RPC) with `signal.poll_cleanup: remote_delete`; reactions use `POST /v1/reactions/{account}` to add and `DELETE /v1/reactions/{account}` to silently remove; typing indicators use `PUT`/`DELETE /v1/typing-indicator/{account}` and read receipts use `POST /v1/receipts/{account}`.
- **Attachments & audio/voice notes:** `base64_attachments` use `data:<MIME>;filename=<NAME>;base64,<DATA>` URIs; gateway-native TTS synthesizes `mp3` (`audio/mpeg`) for universal inline playback on both Signal Mobile and Signal Desktop.

---

## 5. Interfaces (CLI, MCP, HTTP API, Signal Commands)

### CLI Helpers (`bin/principal-*`)

All three CLIs read `PRINCIPAL_GATEWAY_URL` (default `http://127.0.0.1:22085`) and `PRINCIPAL_GATEWAY_TOKEN` from the environment and route through `mypai-principal-gateway` across GNOME Desktop, Signal, or delegated policy controllers:

```bash
# 1. Plain, Markdown (+ <details> -> ||spoiler||), structured, and TTS voice notifications
principal-notify "Index job finished cleanly."
principal-notify --markdown "## Build OK\n- **Tests:** 52/52\n\n<details><summary>Logs</summary>full output</details>"
principal-notify --title "Nightly Backup" --icon "🟢" --description "Completed in 14s" \
  --field "Host=workstation" --field "Snapshot=2026-12-06" --footer "Dagu · local" \
  --spoiler "SHA256: abcdef..."
principal-notify --voice "Build finished cleanly with all 52 tests passing."
workflow-notify --step summary --voice "Nightly pipeline completed."

# 2. Blocking or async principal approval (exit 0 if approved, 3 if wait non-approved)
principal-approval --title "Deploy config" --summary "Apply updated nginx rules" --risk high --ttl 300
principal-approval --mode async --callback-url "dagu://hybrid-coding/$DAG_RUN_ID/approve-impl" \
  --source dagu --title "Implement plan" --summary "Review spec before cloud run"

# 3. Structured or free-text question via gateway (Desktop inline/dialog or Signal poll/prompt)
principal-ask -q "Target branch?" -o "main" -o "staging" --default "staging" --ttl 180
principal-ask -q "Any rollout notes before tagging?" --free-text
```

### MCP Server (`principal-mcp`)

`bin/principal-mcp` (`src/mypai/mcp/principal.py`) exposes 7 stdio MCP tools to `omp` and `agy` backed by `mypai-principal-gateway` (`:22085`, routing across GNOME Desktop, Signal, or both based on presence, DND, and risk), and fails fast with `exit 1` when `AGY_EPHEMERAL=1` to prevent MCP recursion in headless `agy-call --ephemeral` (and `--workflow`) workers:

| Tool | Role | Key Parameters |
| :--- | :--- | :--- |
| `principal_notify` | One-way gateway notification (Desktop / Signal / deferred) | `text`, `mode` (`text\|markdown\|structured`), `title`, `description`, `icon`, `fields`, `footer`, `spoiler`, `markdown`, `attachments`, `voice_text`, `voice`, `voice_model`, `idempotency_key`, `source`, `ui_surface` (reserved Phase 7 A2UI) |
| `principal_ask_approval` | Blocking or async approval | `title`, `summary`, `risk` (`normal\|high`), `mode` (`wait\|async`), `ttl_seconds` (300), `callback_url`, `idempotency_key`, `source` |
| `principal_list_approvals` | Query approval rows | `status` (`pending\|parked\|approved\|denied\|expired\|cancelled`, optional) |
| `principal_ask_question` | Structured or free-text question (Desktop inline/dialog or Signal poll/prompt) | `question`, `options` (2+ strings or omit for free-text), `allow_multiple`, `free_text`, `default_option`, `mode` (`wait\|async`), `ttl_seconds` (300), `idempotency_key`, `source`, `ui_surface` (reserved Phase 7 A2UI) |
| `principal_start_conversation` | Proactive conversation seed (`0 omp RAM` until reply) | `topic`, `message`, `context_ref`, `ttl_seconds`, `idempotency_key`, `source` |
| `principal_react` | Add or silently remove emoji reaction on principal message (use sparsely when adding — Signal Mobile buzzes) | `emoji`, `target_ts` (optional; defaults to latest inbound message), `remove` (`false` adds, `true` silently removes) |
| `principal_gateway_health` | Check gateway, Postgres, SSE, and chat state | *(none)* |

### HTTP API (`http://127.0.0.1:22085`)

| Method & Path | Auth | Behavior / Status Codes |
| :--- | :---: | :--- |
| `GET /health` | No | Minimal unauthenticated probe returning `{ok, db, channel, sse_connected, chat_state}` (`200` when Postgres reachable, else `503`; no PIDs, session UUIDs, or roles) |
| `GET /ui` | No (UI token) | Serves the zero-build-step read-only Control Plane HTML dashboard (`404` if `ui.enabled: false`), embedding an ephemeral per-process `X-UI-Token` for `GET /ui/overview` |
| `GET /ui/overview` | `X-UI-Token` | Read-only JSON overview consumed by `/ui` (`403` on missing/invalid `X-UI-Token`, `404` if `ui.enabled: false`) |
| `GET /v1/overview` | Bearer | Authenticated read-only control-plane snapshot (daemons, presence, unified agents/sessions, open/parked requests, `mypai_units`, `mypai_procs`, deferred digest, recent events, RPC turn telemetry; `200`) |
| `GET /v1/mypai` | Bearer | Proxies `GET /v1/mypai` on `mypai-desktop-bridge` returning `mypai.target` slices, sub-targets, timers (`mypai.timer`), and service states (`200`, or `503` if bridge unavailable) |
| `GET /v1/proc` | Bearer | Proxies `GET /v1/proc` on `mypai-desktop-bridge` returning the `mypai.slice` cgroup process tree grouped by unit (`200`, or `503` if bridge unavailable) |
| `POST /v1/notifications` | Bearer | Renders `text`, `markdown`, or `structured` card + `spoiler` + `attachments` + optional TTS (`voice_text`, `voice`, `voice_model`); accepts optional `ui_surface`/`a2ui` (reserved for Phase 7, [A2UI Design Note](a2ui-design-note.md)) and caller metadata (`caller_type`, `llm`); routes via Track 2 presence/silent-hours (`desktop`, `signal`, `cc_both`, or `deferred`, forcing `signal` when `voice_text` is set); logs non-attributed notifications in `principal_gateway_events`; `200` |
| `GET /v1/notifications` | Bearer | Lists queued deferred notifications (optional `?all=true` to include delivered rows); `200` |
| `POST /v1/reactions` | Bearer | Adds (`remove=false`) or silently removes (`remove=true`) an emoji reaction via Signal (`target_ts` optional, defaults to latest inbound message timestamp; `200`, `400` if no recent inbound timestamp, `422` on invalid payload) |
| `POST /v1/system/restart` | Bearer | Opt-in `admin`-agent request to restart an allowlisted unit via `mypai-desktop-bridge` host preflight + mandatory `HIGH-RISK` (`cc_both`) approval (`202`; fails closed with `403` unless `system_ops.allow_agent_requests: true` in `config/gateway.yml` and `role="admin"` / `X-MyPAI-Peers-Role: admin`) |
| `POST /v1/system/upgrade` | Bearer | Opt-in `admin`-agent request to run an allowlisted `sandbox-ctl` upgrade (`mypai\|signal\|syncthing\|all`) via host preflight + mandatory `HIGH-RISK` (`cc_both`) approval (`202`; gated identically by `system_ops.allow_agent_requests: true` + `admin` role) |
| `POST /v1/approvals` | Bearer | Routes through `HIGH-RISK` CC, optional `approver:` controller delegation, and presence (`PARKED` if silent); `mode="wait"` blocks on Postgres `LISTEN` (`200`), `mode="async"` returns `202` |
| `GET /v1/approvals` | Bearer | Lists approvals (optional `?status=...`, limit 50); `200` |
| `GET /v1/approvals/{approval_id}` | Bearer | Fetches single approval (`200` or `404`) |
| `POST /v1/approvals/{approval_id}/resolve` | Bearer | Atomically resolves pending approval (`approved\|denied\|cancelled`; `200`, `404`, or `409` if finalized) |
| `DELETE /v1/approvals/{approval_id}` | Bearer | Cancels pending approval (`resolved_by="api:cancel"`; `200`, `404`, or `409`) |
| `POST /v1/asks` | Bearer | Routes structured or free-text `ask` (`AK-<8 hex>`) through optional `approver:` delegation (strict rule/TELOS bar), `PARKED` queue (`202` + `async_follow_up: true`), GNOME Desktop, or native Signal poll/prompt; accepts optional `ui_surface`/`a2ui` (`200` / `202`) |
| `GET /v1/asks` | Bearer | Lists asks (optional `?status=...`, limit 50); `200` |
| `GET /v1/asks/{ask_id}` | Bearer | Fetches single ask (`200` or `404`) |
| `POST /v1/asks/{ask_id}/answer` | Bearer | Records a desktop quick-pick or GTK4 dialog answer (`selected_options`, `answer`, `answers`, `resolved_by`) and wakes waiters (`200`, `409`, `422`, `503`) |
| `DELETE /v1/asks/{ask_id}` | Bearer | Cancels pending ask and calls `sendPollTerminate` if a Signal poll is active (`200`, `404`, or `409`) |
| `GET /v1/conversations` | Bearer | Lists open conversation seeds (`principal_conversation_seeds`); `200` |
| `POST /v1/conversations/start` | Bearer | Sends proactive opener (defaults `markdown=True`) and inserts `principal_conversation_seeds` (`201`) |
| `GET /v1/presence` | Bearer | Returns current `PrincipalPresenceState.snapshot()` (`preferred_channel`, `desktop_*`, `manual_dnd`, `in_silent_hours`, `notification_target`, `interactive_target`; `200`) |
| `POST /v1/presence/desktop` | Bearer | Updates desktop availability (`active`, `idle_ms`, `locked`, `dnd`, `connected`) and triggers debounced unpark on AFK→active flip (`200`, `422`, `503`) |
| `POST /v1/desktop/dismissed` | Bearer | Handles explicit user dismissal (`reason == 2`) of a GNOME notification from `mypai-desktop-bridge` by triggering an immediate Signal fallback (`200`, `422`, `503`) |
| `POST /v1/presence/dnd` | Bearer | Toggles manual DND (`enabled`, optional `duration_seconds`; `200`, `422`, `503`) |
| `POST /v1/park` | Bearer | Parks all active pending approvals & asks/polls — or a single request via optional JSON `{"request_id", "reason", "note"}` — with paused remaining TTL (`200`, `422`, `503`) |
| `POST /v1/unpark` | Bearer | Resumes all `PARKED` approvals & asks/polls and delivers a consolidated return banner (`200`, `503`) |
| `GET /v1/deferred` | Bearer | Lists queued deferred notifications (optional `?all=true` to include delivered rows; `200`) |
| `GET /v1/sessions` | Bearer | Lists status snapshots for all configured `config/gateway.yml` `sessions[]` entries (`200`) |
| `GET /v1/sessions/{name}` | Bearer | Fetches single named session status (`200`, or `404` if unknown) |
| `POST /v1/sessions/{name}/start` | Bearer | Clears manual-stop/backoff state and starts the named session (`200`, `404` if unknown, `409` if disabled, `502` on startup failure) |
| `POST /v1/sessions/{name}/stop` | Bearer | Gracefully closes the named session (`reason="api"`) and pauses `start: always` auto-restart until `/start` (`200`, or `404` if unknown) |
| `POST /v1/sessions/{name}/send` | Bearer | Dispatches `message` (`mode`: `prompt|steer|follow_up`, `wait_reply`, `timeout_s`) to the named session (`200`, `404` if unknown, `409` if disabled, `422` invalid payload, `502` on timeout/RPC error) |
| `POST /v1/sessions/{name}/abort` | Bearer | Cancels an in-flight generation turn on the named session (`200`, or `404` if unknown) |

### Signal Inbound Priority Ladder & Slash Commands

Every allowlisted, deduplicated inbound event passes through `InboundRouter.handle_event()` (`src/mypai/gateway/router.py`) in strict priority order:

| Priority | Trigger | Timing | Action |
| :---: | :--- | :---: | :--- |
| **1** | Emoji reaction (`👍`/`👍🏻`..`👍🏿`/`✅` or `👎`/`👎🏻`..`👎🏿`/`❌`) on pending approval `sent_ts` | `0 ms` | Atomically resolves approval (`signal:reaction`) and replies with 1-line outcome; never wakes LLM |
| **1b** | Native Signal poll vote (`pollVote`) | `0 ms` | Records vote in `principal_asks`; single-choice auto-closes via `sendPollTerminate` (or `remote_delete`) and wakes waiters |
| **2** | Swipe-reply (quote) on pending approval `sent_ts` | `0 ms` | Starting with `y/yes/ja/ok/approve` or `n/no/nein/deny` resolves (`signal:reply`) with trailing text saved as `note`; any other text keeps the approval pending and forwards to chat with `approval_context` |
| **3** | Slash command (`/...`) | `0 ms` | Deterministic handler (see command table below) |
| **4** | Bare single-approval shortcut (`y|yes|ja` or `n|no|nein`, no attachments) | `0 ms` | If `allow_bare_single_approval=True`, resolves only when `count(pending) == 1`, `risk == "normal"`, and age `<= 300 s`; refuses to guess on `high` risk, `>1` pending, or `>5m` age |
| **5** | Voice note (`audio/*`) | `0 ms` | Reacts `🎵`, stages audio, calls Whisper `:21080/v1/audio/transcriptions` (`whisper-1`, `60 s` timeout), prepends `[Dictated via Signal voice note (MM:SS, Whisper transcript)]`, and re-enters router |
| **6** | Non-voice attachment-only (no text) | `5 s` grace | Stages to `~/agent-shared/inbox/signal/<ts>_<name>` (`50 MiB` cap, `15m` pending TTL). If text/voice arrives within `5 s`, merges together; else if image-only, dispatches directly to `principal-chat` inline vision (`👀` added at start and silently removed in `finally` on completion/error); non-images reply `📎 Saved <name>. Reply with instructions.` |
| **7** | Normal chat / quote of conversation seed | `2.5 s` / `8 s` | If `active` + `is_busy`, reacts `👀` and sends `steer` immediately; otherwise coalesces multi-bubble texts over a `2.5 s` sliding window (`8.0 s` hard cap), absorbs pending attachments, and dispatches one `ChatTurnInput` (adding/removing `👀` around image turns) |

#### Supported Signal Slash Commands

- `/approve <number|AP-ID> [note]` / `/deny <number|AP-ID> [note]` — Accepts shorthand numbers (`/approve 75`) or full IDs (`/approve AP-75`) with an optional trailing note; returns the current state and Dagu run URL if already finalized.
- `/status` — Deterministic 0-LLM status report headed by the canonical 4-bucket compact status ribbon (`🤖 <running>(<running_workflows>)/<idle> | 🔔 <unread_notifications> · 🟡 <pending/parked_approvals> · ❓ <pending/parked_asks> · 💬 <pending/parked_conversations>`), plus chat controller state, pending/parked approvals and asks (up to 5 each), active Dagu runs (`running`/`waiting`/`queued`, up to 5), live `daemon.sock` mesh peers (`_read_live_mesh_peers()`, up to 5), and `http://127.0.0.1:22080/`.
- `/workflow [list|<name> [params]]` (alias `/run`) — Lists available Dagu DAGs grouped by queue (`local`, `cloud`, ...) or enqueues `<name>` via `POST /api/v1/dags/{name}/enqueue`, passing any accompanying or grace-absorbed attachments as `INPUT_FILE=` and `INPUT_FILES=`.
- `/system restart <unit>` / `/system upgrade [mypai|signal|syncthing|all]` — Runs host preflight on `mypai-desktop-bridge` and opens a mandatory `HIGH-RISK` (`cc_both` Desktop + Signal) approval before dispatching a detached `systemd-run --user` restart or `sandbox-ctl` upgrade.
- `/abort` (alias `/stop`) — Cancels an in-flight chat generation turn immediately.
- `/close` — Closes the active chat session cleanly.
- `/new` — Resets the chat session for a fresh start.
- `/queue <message>` — Sends `follow_up` when chat is active (instead of default in-flight `steer`), or routes normally when idle.
- `/dnd [on|off|30m|2h|status]` — Inspects or toggles manual Do-Not-Disturb (`PrincipalPresenceState`); turning DND off automatically unparks waiting requests.
- `/park` / `/unpark` — Manually parks active pending approvals/asks (pausing TTLs) or unparks them with a consolidated return banner.
- `/approvals` — Lists open pending and parked approvals.

---

## 6. Named RPC Sessions, Track 2 Unified Routing & Control Plane UI

### Generic Named Sessions (`config/gateway.yml`) & `NamedSessionManager`

`NamedSessionManager` (`src/mypai/gateway/sessions.py`) manages 100% generic RPC sessions declared under the top-level `sessions:` list in [`config/gateway.yml`](../config/gateway.yml) (synced by `hooks.install` to `~/.config/mypai/gateway.yml` and located via `--config` / `MYPAI_GATEWAY_CONFIG_FILE` → `~/.config/mypai/gateway.yml`). `config/gateway.yml` ships one enabled `on_demand` session by default: `principal-chat` (`kind: chat`, `peers_role: coordinator`, `config_overlay: ~/.omp/agent/principal-chat.yml`, `preamble_file: ~/.omp/agent/prompts/principal-chat.md`, `unload_on_idle: 3600`). [`omp/agent/principal-chat.yml`](../omp/agent/principal-chat.yml) layers on `omp/agent/lifeos-config.yml`, disables `advisor`, `tools.commands`, and skill-command serialization (`skills.enableSkillCommands: false`), and enables curated on-demand skills (`skills.enabled: true` + `includeSkills: [German, Explain, ExtractWisdom, FirstPrinciples, systematic-debugging, sandbox-ctl]`, loading `SKILL.md` bodies strictly on demand). Policy delegation (`peer-controller`) runs outside `sessions[]` as a stateless one-shot subprocess configured under `routing.controller:` (`omp/agent/peer-controller.yml` was retired in Phase 6 M3).

Each entry in `sessions:` accepts the following fields:

- `name`: Unique session identifier (for example `principal-chat`; passed as `--name` to join `daemon.sock`).
- `kind`: `chat` (`LifeOSChatController`, handling inbound Signal chat) or `agent` (`ManagedAgentSession`, headless named RPC worker). Defaults to `agent`. At most one enabled `kind: chat` session is allowed.
- `enabled`: Boolean (`true` / `false`, default `true`). Disabled entries (`DisabledSessionEntry`) stay visible in `GET /v1/sessions` with `state: "disabled"` and return HTTP `409` on `POST /v1/sessions/{name}/start` and `/send`.
- `start`: `on_demand` (stays `idle` at `0 MiB` RAM until needed, default) or `always` (auto-started on gateway boot).
- `unload_on_idle`: `never` (or `null` / `0` to stay loaded) or an idle timeout in seconds or duration string (`60m`, `1h`; default `3600`).
- `bin`: Executable name or path (default `lifeos`, the thin outer wrapper for `omp-call --local --lifeos`; honors `MYPAI_LIFEOS_BIN` when set to `lifeos`).
- `config_overlay`: Optional `--config-overlay` path layered onto `lifeos-config.yml` (e.g. `~/.omp/agent/principal-chat.yml`).
- `cwd`: Working directory (defaults to `$LIFEOS_CWD` / `~/agent-private/lifeos`).
- `peers_role`: `limited`, `peer`, `coordinator`, or `admin` (passed via `--peers-role` and `PEERS_ROLE`; default `peer`).
- `approver`: Optional `routing.controller.name` (`peer-controller`) or name of another enabled session whose own `approver` is `null` (validator forbids self-approvers and multi-hop delegation chains).
- `quiet`: Boolean (adds `--quiet` and sets `OMP_VOICE=0`; default `true`).
- `skip_default_lifeos_prompt`: Boolean (passes `--no-lifeos-prompt` when `true` so dedicated sessions load only their `preamble_file`).
- `tools`: Optional `--tools` filter passed to the session binary.
- `extra_args`: Optional list of extra CLI arguments appended to the RPC launch command.
- `preamble` / `preamble_file`: Optional inline prompt text or file path passed via `--append-prompt-text` / `--append-prompt-file` (`kind: chat` defaults to `~/.omp/agent/prompts/principal-chat.md` via fail-closed `_load_prompt_asset("principal-chat.md")`).
- `restart_on_crash`: Optional boolean; defaults to `true` when `start: always` and `false` when `start: on_demand`.
- `turn_timeout_seconds`: Optional per-turn RPC timeout in seconds (`float | null`; defaults to `chat_turn_timeout_seconds`, `300.0 s`).

Shared RPC Engine (`OmpRpcProcess`) & Supervisor Behavior:

- **Shared `OmpRpcTransport` / `OmpRpcProcess` engine (`src/mypai/rpc/process.py`):** Both `mypai-principal-gateway` (`LifeOSChatController` and `ManagedAgentSession`) and `peers-mcp` (`ManagedPeerManager`) compose the shared RPC transport rather than duplicating subprocess plumbing. `OmpRpcProcess` owns spawning (`--rpc` or `--rpc-ui` when `kind == "chat"` or `"ask"` is enabled in `tools`, alongside `--cwd <cwd> --name <name> --session-id <uuid>`), exporting `MYPAI_RPC_FORM_BRIDGE=1` for `rpc-ui` sessions so `lifeos --rpc-ui` (`omp-call --local --lifeos --rpc-ui`) passes `--mode=rpc-ui --no-ui` and native `omp` `AskTool` `formDialog` flows through `form_bridge.py` without `PrincipalIoExtension.ts` shadowing `ask`, and exporting `MYPAI_CALLER_{SOURCE,TYPE,LLM}` (`<pid>/omp`, `headless-harness`, `local`). It also manages NDJSON `stdout` parsing with a `16 MiB` (`RPC_STREAM_LIMIT_BYTES`) asyncio stream buffer (`ready` handshake and frame callbacks), continuous async `stderr` draining (preventing OS pipe deadlocks), `LIFEOS_NOTIFICATION_CHANNEL=headless` injection, lowercase session states (`idle`, `waking`, `active`, `retaining`, `disabled`) with ISO-8601 UTC `Z` timestamps (`iso_utc()`), sliding idle-timer management (`unload_on_idle`), unexpected-exit detection, and graceful `stdin` EOF shutdown (`15 s` wait before `SIGTERM` / `SIGKILL` fallback).
- **`MYPAI_PRINCIPAL_SOURCE` attribution:** `OmpRpcProcess.ensure_awake()` exports `MYPAI_PRINCIPAL_SOURCE=<session_name>` into the child environment. `principal-mcp` reads `MYPAI_PRINCIPAL_SOURCE` as its default `source` parameter, and `LifeOSChatController.note_outbound_reply()` only attributes outbound `principal_notify` / `principal_ask_question` calls where `source == chat.name` (preventing unrelated Dagu or CLI notifications from hijacking an active chat turn's reply tracking).
- **Startup & 30 s supervisor loop:** `NamedSessionManager.start()` initializes all sessions, immediately boots enabled `start: always` sessions, and runs a supervisor loop every `session_supervisor_interval_seconds` (`30.0 s`). If an always-on session with `restart_on_crash` enabled exits unexpectedly, the supervisor restarts it with exponential crash backoff (`1 s` → `2 s` → ... up to `60 s`, incrementing `restart_count`).
- **Manual `/stop` pause:** Calling `POST /v1/sessions/{name}/stop` closes the session cleanly and marks it manually stopped, pausing supervisor auto-restart until `POST /v1/sessions/{name}/start` clears the manual-stop flag and backoff state.
- **Authenticated peer roster & control exposure:** `GET /health` remains minimal and unauthenticated (`{ok, db, channel, sse_connected, chat_state}`, exposing no PIDs, session UUIDs, or roles). `peers-mcp:list_peers` queries `GET /v1/sessions` asynchronously using `PRINCIPAL_GATEWAY_TOKEN` so `gateway-session` entries (`session:<name>`) appear in the flat `agents[]` list, and `coordinator`/`admin` callers can start, stop, abort, and steer them gracefully via `/v1/sessions/{name}/{start,stop,abort,send}`.

### On-Demand LifeOS Chat (`LifeOSChatController`)

`LifeOSChatController` (`src/mypai/gateway/chat.py`) implements the `ChatController` protocol (`src/mypai/gateway/backends.py`) on top of `OmpRpcProcess` with `0 MiB` `omp` RAM when `idle` and full session continuity across wakes:

- **Lifecycle & single entrypoint (`principal-chat`):** Transitions `idle → waking → active → retaining → idle`, launching `lifeos --rpc-ui --cwd <cwd> --name principal-chat --session-id <uuid> --quiet --peers-role coordinator --config-overlay ~/.omp/agent/principal-chat.yml --append-prompt-file ~/.omp/agent/prompts/principal-chat.md` (`omp-call --local --lifeos --rpc-ui` → `--mode=rpc-ui --no-ui` + `MYPAI_RPC_FORM_BRIDGE=1`, granting graceful `:22085` `/v1/sessions` and Dagu run stop control without raw `os.kill` on external terminals). Because it joins `daemon.sock` and is exposed via authenticated `GET /v1/sessions`, `principal-chat` is always visible in `peers-mcp:list_peers`.
- **Direct-final-reply contract, `principal_notify` reservation & `SILENT: ANSWERED INLINE`:** [`omp/agent/prompts/principal-chat.md`](../omp/agent/prompts/principal-chat.md) instructs `principal-chat` to write its normal conversational answer directly as its final assistant text — placed **last** after any LifeOS assistant/Noben (`🔵`) status line if present — which `LifeOSChatController` formats (`format_markdown_for_signal`) and delivers cleanly with no extra tool round-trip. `principal_notify` is reserved for structured cards (`mode="structured"`), spoiler-wrapped logs/tables (`spoiler`), file attachments, TTS voice notes (`voice_text`), or out-of-band notices; when `principal-chat` calls `principal_notify` or `principal_ask_question` (`source == chat.name`), `note_outbound_reply()` suppresses the trailing assistant text so the principal does not receive duplicates. As an explicit safety-net footer, if `principal-chat`'s final assistant output ends with `SILENT: ANSWERED INLINE` (case-insensitive), `LifeOSChatController` suppresses the trailing text even if attribution was missed. `principal_react` remains sparse when adding (e.g. `💭` only on turns taking >15s, since Signal Mobile buzzes on added reactions; pass `remove=True` to silently remove temporary reactions, and the gateway automatically adds/removes `👀` around image analysis turns and reacts `⏳` on `/close` and `/new`).
- **Inline vision attachments (`_encode_rpc_images`):** `LifeOSChatController` encodes staged `image/*` attachments (up to `MAX_INLINE_IMAGE_BYTES = 10 MiB` each) into `omp` RPC `ImageContent` frames (`images` array on `prompt` and `steer` commands) for both Signal and Syncthing image drops.
- **Read receipts & delayed typing indicators:** Inbound Signal messages immediately send a silent read receipt (`POST :20889/v1/receipts/{account}`, `receipt_type: "read"` — double filled checkmarks when Read Receipts are enabled in Signal). When `turn.channel == "signal"`, `LifeOSChatController` waits `chat_typing_delay_seconds` (`5 s`) before starting `PUT :20889/v1/typing-indicator/{account}` every `chat_typing_interval_seconds` (`10 s`), clearing it with `DELETE` only if typing was actually started (keeping fast replies calm and avoiding stray Signal typing indicators on Desktop or peer-invoked turns).
- **Gateway operational event ledger (`principal_gateway_events`):** Slash commands (`/approve`, `/deny`, `/status`, `/workflow`, `/abort`, `/close`, `/new`), Signal approval resolutions (reactions, swipe-replies, bare single-approval replies), poll votes, `POST /v1/notifications` (when not attributed to an active chat turn), `POST /v1/approvals`, `POST /v1/asks` (when not attributed), and `POST /v1/conversations/start` record structured rows in `principal_gateway_events` (`003_gateway_events.sql` + `caller_type`/`llm` columns from `005_neutral_asks.sql`, pruned on a `14 d` default `expires_at` TTL via `MYPAI_GATEWAY_GATEWAY_EVENT_TTL_SECONDS`). Tracked via a `_last_seen_event_id` watermark, unseen activity is prepended as `[Gateway activity since last message]` on subsequent turns so `principal-chat` never runs blind to gateway-handled events while keeping `principal_chat_turns` clean.
- **Hybrid RRF recall:** On `idle → waking`, `GatewayDatabase.hybrid_rrf_recall()` fuses `pgvector` HNSW cosine similarity (embedded via `:20082`) and `pgroonga` full-text search (escaping natural-language queries with `pgroonga_query_escape()`) across `principal_chat_summaries` and `principal_chat_turns` (alongside recent turns, optional quoted `principal_conversation_seeds.context_ref`, and pending approval context), automatically falling back to `pgroonga`-only scoring when embeddings are unavailable.
- **In-flight steering, warm-session summary & crash recovery:** Extra messages or late attachments while busy react `👀` and send RPC `steer` immediately (`/queue` sends `follow_up`, `/abort` sends `abort`). On a 60-minute sliding idle timeout or `/close` (`/new`), `LifeOSChatController` loads the externalized canonical prompt [`omp/agent/prompts/session-summary.md`](../omp/agent/prompts/session-summary.md) (`_load_prompt_asset("session-summary.md")`, failing closed if missing), requests a 5–8 bullet JSON summary, embeds and persists it to `principal_chat_summaries`, and closes `stdin` cleanly (`SessionEnd` → native LifeOS `USER/MEMORY`). On gateway startup, `reconcile_orphaned_sessions()` recovers any unsummarized orphaned sessions directly via `:21080/v1/chat/completions` (`router_base_url`).
- **`omp` `formDialog` RPC bridge (`src/mypai/gateway/form_bridge.py`):** When `lifeos --rpc-ui` (`omp-call --local --lifeos --rpc-ui`, passing `--mode=rpc-ui --no-ui` + `MYPAI_RPC_FORM_BRIDGE=1`) is active, `PrincipalIoExtension.ts` skips intercepting `ask` so `omp`'s native `AskTool` emits `extension_ui_request` (`method="form"`) HTML `<form>` / `<booldeck>` payloads. `LifeOSChatController._dispatch_extension_ui_request()` cancels the typing keepalive and parses the HTML into `ParsedOmpForm` (`FormFieldSpec` items). Single-field prompts, desktop-capable multi-field dialogs (`mypai-desktop-bridge`), and `PARKED` requests route through `PrincipalRoutingEngine.route_ask()`, whereas multi-field forms over Signal walk fields sequentially as native Signal polls; responses return to `omp` as `extension_ui_response` (`data` or `cancel` / `timed_out`, also honoring `method="cancel"`).

### Track 2 Unified Routing (`PrincipalPresenceState` & `PrincipalRoutingEngine`, Phase 5 M3–M5)

`PrincipalPresenceState` (`src/mypai/gateway/presence.py`) and `PrincipalRoutingEngine` (`src/mypai/gateway/routing.py`) unify presence-aware notifications, delegated policy review, `HIGH-RISK` CC, `PARKED` paused-TTL queuing, and deferred digests across `POST /v1/notifications`, `POST /v1/approvals`, and `POST /v1/asks`:

- **Presence & channel resolution (`PrincipalPresenceState`):** Compares `last_desktop_active_at` vs. `last_mobile_input_at`, desktop availability (`desktop_bridge_connected`, not locked/DND, `desktop_idle_ms < desktop_idle_afk_seconds * 1000`, default `300 s`), `presence.mobile_silent_hours`, and manual `/dnd` to select `desktop`, `signal`, `cc_both`, `deferred` (for normal notifications), or `parked` (for interactive approvals/asks).
- **Opt-in Signal burst auto-DND (`presence.mobile_burst_dnd`):** `PrincipalPresenceState.record_signal_outbound()` counts outbound Signal deliveries over a sliding `window_minutes` window and automatically engages Signal DND for `dnd_minutes` if deliveries exceed `max_messages`. This flood guard is **strictly opt-in** and stays completely inactive (`mobile_burst_dnd.active == False`) unless all three fields (`max_messages`, `window_minutes`, `dnd_minutes`) are set to non-null positive values in [`config/gateway.yml`](../config/gateway.yml).
- **`HIGH-RISK` CC routing:** High-risk approvals (`risk="high"`) and `priority="high"` notifications bypass silent hours when `presence.high_risk_bypass_silent_hours: true` and carbon-copy both desktop and Signal (`cc_both`) when the desktop bridge is active (`on_approval_resolved()` closes pinned desktop notifications when resolved elsewhere).
- **Stateless one-shot `routing.controller:` (`peer-controller`) with 30s fail-safe SLA:** Non-high-risk approvals and `ask` requests from a session with `approver:` configured (or explicit `metadata.approver`) are reviewed by `routing.controller:` (`peer-controller` in [`config/gateway.yml`](../config/gateway.yml), `0 MiB` retained RAM) under `routing.controller.timeout_seconds` / `routing.controller_sla_seconds` (`30.0 s`). Instead of holding an idle RPC session, the gateway invokes a stateless one-shot `omp-call --local --lifeos --ephemeral --silent --no-lifeos-prompt --tools read,grep,glob` subprocess with `--append-prompt-file ~/.omp/agent/prompts/peer-controller.md` and `--no-lsp --no-skills --no-context-files --no-rules` so it checks `USER/TELOS/` rules dynamically without retaining memory (`omp/agent/peer-controller.yml` was retired in Phase 6 M3). `parse_controller_verdict()` accepts strict JSON (`approve | deny_adjust | deny_violation | escalate_principal | escalate_high_risk`) and fails safe to `escalate_principal` on timeout, malformed output, or missing fields. For `ask` requests, `approve` enforces a stricter rule/TELOS bar: both an explicit `cited_rule` and a concrete `answer` must be present, otherwise the request escalates to the principal.
- **`PARKED` paused-TTL queue & `async_follow_up`:** When the principal is unreachable (silent hours or manual DND on non-high-risk requests, or `/park`), approvals and asks enter `status='parked'` with `expires_at = NULL` and `ttl_remaining_seconds` frozen (`004_routing_parked_deferred.sql`). `POST /v1/asks` returns `async_follow_up: true` (`202`) so headless callers (`PrincipalIoExtension.ts`) pause the branch cleanly instead of spin-waiting. Returning from AFK (`desktop_return_debounce_seconds: 5.0`), `/dnd off`, `/unpark`, or `POST /v1/unpark` resumes paused TTLs and sends a consolidated `Welcome back` return banner.
- **Deferred notification digest:** Normal-priority notifications generated while the principal is silent/DND are persisted in `principal_deferred_notifications`, inspectable via `GET /v1/deferred`, and surfaced alongside unparked requests on return.

### Read-Only Control Plane Web UI (`GET /ui` + `GET /v1/overview`)

`src/mypai/gateway/ui.py` serves the zero-build-step, read-only **`🏠 MyPAI Control Plane (:22085)`** dashboard at `http://127.0.0.1:22085/ui` (configured under `ui:` in `config/gateway.yml`: `enabled`, `pulse_url`, `syncthing_url`):

- **Access & theming:** `GET /ui` renders self-contained HTML/JS embedding a fresh per-process `X-UI-Token` for `GET /ui/overview` polling (5s auto-refresh with pause/resume), while programmatic callers read the identical JSON snapshot via Bearer-authenticated `GET /v1/overview`. A header theme toggle cycles **System** (default, honoring `prefers-color-scheme`), **Light**, and **Dark** (`localStorage` `mypai-theme`).
- **Surfaces & 4-bucket compact status ribbon:** Friendly status pills (`Local Inference :21080`, `Principal Gateway :22085`, `Files Sync :8384`, `Workflows :22080`, `LifeOS-Pulse :31337`, live `Presence: Active on Desktop | Active on Mobile | Silent Hours | DND (Paused)`), plus the canonical **4-bucket compact status ribbon** (`compute_status_summary()` / `format_status_ribbon()`, identical across `/v1/overview`, `:22085/ui`, and Signal `/status`): `🤖 <running>(<running_workflows>)/<idle> | 🔔 <unread_notifications> · 🟡 <pending/parked_approvals> · ❓ <pending/parked_asks> · 💬 <pending/parked_conversations>`. Below the ribbon: unified `ps`-style agents & sessions table (gateway sessions + `daemon.sock` mesh peers + active Dagu runs), pending & parked approvals/questions, `mypai.target` services/timers & `mypai.slice` cgroup process tree (from `/v1/mypai` and `/v1/proc`), deferred notification digest & recent `principal_gateway_events` (tagged with `caller_type` and `llm`), and recent RPC turn telemetry (`ttft_ms`, duration, uncached/cached tokens, native MCP vs. bash calls, `advisor_yielded`). Phase 7 will extend `:22085/ui` with interactive A2UI (`ui_surface`) rendering — see [A2UI Design Note](a2ui-design-note.md).

### GNOME Desktop Bridge (`mypai-desktop-bridge`)

`~/.local/bin/mypai-desktop-bridge` (deployed from `bin/mypai-desktop-bridge` via `mypai.yml` `hooks.host_install`, importing `src/mypai/desktop/bridge.py` from `~/.local/share/mypai/src`) runs as an unsandboxed host companion unit in `mypai-io.slice` (`mypai.yml` `helpers.mypai-desktop-bridge`) with **zero keyring or `org.freedesktop.secrets` access**, exposing a `0600` Unix domain socket at `$XDG_RUNTIME_DIR/mypai/desktop-bridge/desktop-bridge.sock` inside `RuntimeDirectory=mypai/desktop-bridge` (`expose_sockets` mounts `$XDG_RUNTIME_DIR/mypai/desktop-bridge` exclusively into `mypai-gateway` to avoid file-level `BindPaths` startup/restart races):

- **Live GNOME presence sensing:** Polls GNOME Mutter `IdleMonitor` (`/org/gnome/Mutter/IdleMonitor/Core`), `org.gnome.ScreenSaver` (`/org/gnome/ScreenSaver`), and GNOME Do-Not-Disturb (`gsettings org.gnome.desktop.notifications show-banners`), pushing updates to `POST /v1/presence/desktop` so `PrincipalPresenceState` tracks live desktop availability and AFK return automatically.
- **Systemd & cgroup process inspection (`GET /v1/mypai`, `GET /v1/proc`):** `src/mypai/desktop/inspector.py` serves `GET /v1/mypai` (`collect_mypai_units()` via `systemctl --user list-dependencies mypai.target --all` and `systemctl --user show` for slices, sub-targets, timers including `mypai.timer`, and services) and `GET /v1/proc` (`collect_mypai_procs()` walking `/sys/fs/cgroup/.../mypai.slice/**/cgroup.procs` and `/proc/<pid>/{stat,status,cmdline,cgroup}` to build a unit-grouped parent/child process tree with RSS and thread/CPU metrics), proxied at `:22085/v1/mypai` and `:22085/v1/proc` and rendered in the Control Plane Web UI.
- **Persistent `python-dbus-fast` notifications & `Urgency.CRITICAL` actions:** Maintains a single persistent `dbus_fast.aio.MessageBus` session connection to `org.freedesktop.Notifications` so GNOME Shell unicasts `ActionInvoked` and `NotificationClosed` reliably. Interactive requests use `Urgency.CRITICAL` (`urgency=2`, `resident=True`, `expire_timeout=0`): approvals expose `Approve`, `Deny`, and `Details…` buttons, while polls and asks expose 2–3 quick-pick choice buttons (`pick:<id>:<idx>`) plus `Answer on Desktop`.
- **Opt-in native GTK4 / Libadwaita dialogs (`mypai.desktop.dialog`) & `Later` action:** Clicking `Details…` or `Answer on Desktop` launches `python3 -m mypai.desktop.dialog` (`src/mypai/desktop/dialog.py`) via stdin/stdout JSON — dialogs never pop up unsolicited or steal focus. Both approval and ask dialogs include a `Later` button that submits `POST /v1/park` with optional `{"request_id", "reason", "note"}` (`reason="desktop_defer"`), pausing the TTL on that single approval or ask without rejecting it or triggering Signal fallback. When unparked later (`POST /v1/unpark`, `/unpark`, or desktop-active auto-unpark), approvals restore full `[Approve, Deny, Details…]` Desktop notification actions.
- **Gateway callbacks & bidirectional sync:** Quick-pick actions and GTK4 dialog submissions resolve approvals via `POST /v1/approvals/{id}/resolve` or record ask answers via `POST /v1/asks/{ask_id}/answer`. Explicitly closing a GNOME notification without clicking an action (`NotificationClosed` `reason == 2`) calls `POST /v1/desktop/dismissed`, triggering an immediate Signal fallback. Resolving or parking a request closes the GNOME notification and any open GTK4 dialog via `POST /v1/requests/{request_id}/close` over `desktop-bridge.sock`.

### Syncthing Drop-Folder Watcher (`SyncthingInboxWatcher`)

`SyncthingInboxWatcher` (`src/mypai/gateway/channels/syncthing.py`) monitors a phone-synced drop folder (default `~/device/inbox`) for incoming attachments without polling:

- **Startup watermark & temp filtering:** `snapshot_watermark()` records `mtime_ns` of existing files at startup so gateway restarts never replay historical drops. `is_ignored_syncthing_path()` skips hidden dotfiles (`.stfolder`, `.stignore`), `~syncthing~` partial transfers, `.tmp` staging files, and paths escaping `inbox_dir`.
- **Debounce & resync-storm cap:** `watchfiles.awatch` (`python-watchfiles`) feeds `enqueue_paths()`, waiting `debounce_seconds` (`4.0 s`) before `flush_pending()`. If more than `storm_threshold_files` (`5`) fresh files land in one batch, `SyncthingInboxWatcher` suppresses individual staging (`_on_storm` emits a single `syncthing_storm` summary with a `30 s` cooldown) to prevent resync floods.
- **Dedup & routing (incl. inline vision):** Accepted files deduplicate in `principal_inbound_dedup` (`channel="syncthing"`), stage via `MediaPipeline` (or Whisper STT for audio drops), and steer an active busy `principal-chat` turn. Image-only drops (`all_images`) bypass pending staging (`persist_pending=False`), emit a compact `🖼️ **Syncthing image** · <names>` anchor message, and dispatch inline vision immediately to `principal-chat` with automatic `👀` reaction add/remove around the analysis turn; non-image drops notify via Track 2 routing.

### Gateway-Triggered System Ops (`/system restart` & `/system upgrade`)

`SystemOpsManager` (`src/mypai/desktop/system_ops.py`) and `PrincipalRoutingEngine.request_system_op()` (`src/mypai/gateway/routing.py`) let the principal (and optionally `admin`-role agents) trigger allowlisted service restarts and `sandbox-ctl` upgrades safely across `mypai-desktop-bridge` without giving the gateway sandbox direct host `systemctl` or repo write access:

- **Opt-in bridge flags (default OFF):** `mypai-desktop-bridge` rejects all `/v1/system/*` routes fail-closed (`403`) unless started with `--enable-system-ops`. Upgrades additionally require `--upgrade-source <repo>` fixed at bridge startup (never accepted from HTTP callers).
- **Allowlisted `POST /v1/system/{preflight,restart,upgrade}`:** `ALLOWED_RESTART_UNITS` restricts restarts to `mypai.target`, `mypai-{io,core,workflows}.target`, and explicit MyPAI/Signal/Syncthing services (`mypai-{gateway,pulse,dagu,dagu-local,desktop-bridge,dbus-secrets-proxy,signal-cli,signal-rest-api}.service`, `syncthing.service`); `ALLOWED_UPGRADE_TARGETS` restricts upgrades to `mypai`, `signal`, `syncthing`, and `all`.
- **Mandatory host preflight + `HIGH-RISK` (`cc_both`) approval:** Both Signal `/system restart <unit>` / `/system upgrade [target]` and API requests first call `POST /v1/system/preflight` on `mypai-desktop-bridge` — checking `systemctl --user show` for restarts, or `sandbox-ctl` manifest validation + `git -C <repo> status --short` (highlighting edits touching `*.yml`, `*.yaml`, or `sandbox-ctl` paths) for upgrades — and attach the preflight summary to a mandatory `HIGH-RISK` approval routed to both Desktop and Signal (`cc_both`).
- **Detached `systemd-run --user` execution & completion notice:** On approval (`on_approval_resolved()`), `mypai-desktop-bridge` launches a detached transient unit (`mypai-sysop-*` via `systemd-run --user`) so restarting `mypai-desktop-bridge.service`, `mypai-gateway.service`, or `mypai.target` never kills the command mid-flight, then reports success or failure back through `principal-notify`.
- **Opt-in `admin`-agent API (`config/gateway.yml`):** `POST /v1/system/restart` and `POST /v1/system/upgrade` on `:22085` remain fail-closed (`403`) unless `system_ops.allow_agent_requests: true` is configured in `config/gateway.yml` **and** the caller holds `role="admin"` (`X-MyPAI-Peers-Role: admin`); approved requests still go through host preflight and `HIGH-RISK` (`cc_both`) principal approval.

Configuration in [`config/gateway.yml`](../config/gateway.yml):

```yaml
presence:
  mobile_burst_dnd:
    max_messages: null   # set all three to engage opt-in Signal burst auto-DND
    window_minutes: null
    dnd_minutes: null

signal:
  poll_cleanup: remote_delete   # remote_delete | terminate | none

syncthing:
  enabled: true
  inbox_dir: ~/device/inbox
  debounce_seconds: 4.0
  storm_threshold_files: 5

system_ops:
  allow_agent_requests: false
```

### Thin Host `bin/signal-ctl` Wrapper & Systemd Control

[`bin/signal-ctl`](../bin/signal-ctl) provides a thin host convenience CLI around the [`signal.yml`](../signal.yml) systemd units (`mypai-signal-cli.service`, `mypai-signal-rest-api.service`) and `sandbox-ctl run signal`:

```bash
signal-ctl test                  # check REST 204, 401 auth enforcement, socket, JSON-RPC, /v1/accounts, gateway SSE
signal-ctl status                # systemctl --user status for both Signal units
signal-ctl start | stop | restart
signal-ctl logs                  # follow journalctl --user logs for both Signal units
signal-ctl accounts              # list registered/linked Signal accounts
signal-ctl link [device-name]    # stop daemon to release SQLite lock, link QR inside sandbox, restart
signal-ctl exec <args...>        # run `signal-cli <args...>` inside `signal` sandbox
```

Standard `systemd --user` restarts for the gateway and layered MyPAI stack:

```bash
systemctl --user restart mypai-gateway.service
systemctl --user restart mypai-io.target          # IO layer (gateway, desktop-bridge, signal, syncthing)
systemctl --user restart mypai.target             # full 3-layer MyPAI stack (io, core, workflows)
```

### Ownership Boundaries

The gateway establishes shared RPC plumbing (`src/mypai/rpc/`), decoupled `config/gateway.yml` with generic named sessions (`principal-chat`) and stateless one-shot `routing.controller:` (`peer-controller`), Track 2 presence/delegation/`PARKED` routing, read-only `/ui`, Dagu scheduling, `mypai-desktop-bridge`, `SyncthingInboxWatcher`, and `form_bridge.py`, while keeping clear ownership boundaries:

- **`principal-chat` stays in `mypai-principal-gateway`:** Interactive Signal chat is tightly coupled to Signal inbound routing, typing indicators, `principal_notify` turn attribution, `formDialog` bridging, and PostgreSQL hybrid RRF recall, so `LifeOSChatController` remains owned by the gateway.
- **`config/gateway.yml` decoupled from `mypai.yml`:** Gateway runtime settings (`presence`, `routing`, `signal`, `syncthing`, `ui`, `sessions[]`) live in [`config/gateway.yml`](../config/gateway.yml) rather than embedded in `mypai.yml`.

---

## 7. Design Contract: Airtight `mypai-principal-gateway` Specification (`127.0.0.1:22085`)

The **Principal Gateway** is the single deterministic I/O router between the principal (human) and the `mypai` system — serving **notifications, approvals, file/attachment inbound & outbound, and LifeOS chat** across Signal and **Syncthing** (`~/device/inbox`).

### 7.1 Transport, Shared Attachment Path, Auth & Delivery Guarantees
- **Bind & Auth:** `127.0.0.1:22085` only; `Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN` (injected via `sandbox-ctl secret` / `mypai-secrets.service`).
- **Hard Sender Allowlist:** Accept only `SIGNAL_OWNER_UUID`. Silently drop unknown senders, all group messages, typing/receipt/story envelopes, and gateway self-echoes.
- **Shared Attachment Mount (`signal-cli` ↔ `mypai-principal-gateway` ↔ `mypai`):**
  - Because `signal-cli` / `signal-cli-rest-api` run in their own sandbox (`~/.local/sandbox/signal-cli`), configure an explicit shared bind mount (e.g., `~/agent-shared/inbox/signal`) readable by `mypai-principal-gateway` and `mypai` (`omp`/`agy`), and consider migrating `signal-ctl` and `syncthing` into standard `sandbox-ctl` YAML configs (or `isolated_helper`) so shared mounts are declared uniformly.
- **Inbound (`:20888` SSE):** Single persistent connection to `GET http://127.0.0.1:20888/api/v1/events`, jittered exponential reconnect (`1s → 30s`), deduplicated in Postgres on `(channel, sender_id, envelope_ts, event_kind)`.
- **Outbound (`:20889` Go REST):** Serialized queue (`concurrency = 1`, 250 ms pacing), auto-chunking > 3,500 chars on paragraph/code-fence boundaries (`[1/2]`), `Idempotency-Key` dedup (10 min), 3× retry (`1s, 3s, 9s`). Signal collapses long messages behind a "Weiterlesen" fold at ≈750–800 chars (~18 lines on Desktop/Mobile), does not support hidden hyperlink labels (`[label](url)` renders as `label (url)`), and only linkifies `http://127.0.0.1:<port>/...` (not `http://localhost:<port>/...`) on Signal Desktop (all 8 tested URL forms are clickable on Signal Mobile). Notifications therefore prefer `127.0.0.1:<port>`, put compact lockscreen-friendly badges first (`🟡 **AP-75⚡**`, `🔴 **AP-76🏠**`, `🟢 **AP-78☁️**`, `💎` LifeOS `◆ → 💎`, `/approve <number>` shorthand), and tuck verbose details into `||spoiler||` (`--spoiler` / `<details>` → `||...||`).

### 7.2 Inbound Event Priority Ladder (Deterministic, 0 LLM in Steps 1–5)

| Priority | Event | Delay | Behavior |
| :---: | :--- | :---: | :--- |
| **1** | **Emoji Reaction** (`👍`/`👎`/`✅`/`❌`) on pending approval `sent_ts` | **0 ms** | Atomically resolve approval in Postgres. Never wakes LifeOS. |
| **2** | **Swipe-Reply (Quote)** on pending approval `sent_ts` starting with `y/yes/ja/ok/approve` or `n/no/nein/deny` | **0 ms** | Atomically resolve approval; trailing text saved as `note`. |
| **3** | **Slash Command** (`/approve`, `/deny`, `/status`, `/workflow` [alias `/run`], `/system`, `/abort`, `/stop`, `/close`, `/new`, `/queue`) | **0 ms** | Deterministic handler (0 LLM). `/abort` cancels active `omp` RPC turn immediately; `/workflow <name>` triggers `Dagu`; `/system` runs host preflight + `HIGH-RISK` approval; `/queue <msg>` explicitly queues a `follow_up` instead of steering. |
| **4** | **Bare Single-Approval Shortcut** *(optional, `risk='normal'` only)*: bare `y|yes|ja|n|no|nein` when `count(pending)==1` and `age < 5m` | **0 ms** | Resolve + send confirmation. If `>1` pending or `risk='high'`, refuse to guess and prompt for reaction/swipe-reply/ID. |
| **5** | **Voice Note (`audio/*`)** | **0 ms** | React `🎵` → download → `POST :21080/v1/audio/transcriptions` (60 s timeout) → prefix `[Dictated via Signal voice note (MM:SS, Whisper transcript)]\n` → re-enter router. On Whisper error, save file and reply with error. |
| **6** | **Non-Voice Attachment-Only** (no caption) | **5 s grace** | Stage to `~/agent-shared/inbox/signal/<ts>_<name>` (max 50 MiB, 15 min TTL). If text/voice arrives within 5 s, bundle together. Else: if `image/*`, dispatch inline to `principal-chat` vision (adding/removing `👀`); if non-image (PDF/CSV/doc), reply `📎 Saved <name>. Reply with instructions.` (0 LLM). |
| **7** | **Normal Chat / Quote of LifeOS Seed** | **2.5 s coalesce** | Sliding 2.5 s buffer (**8 s hard cap**) merges multi-bubble mobile messages + any staged `principal_pending_attachments` into one Strata turn (adding/removing `👀` around image turns). |

### 7.3 Late Attachments & In-Flight Messages (While LifeOS Is Generating)
- Approvals / reactions / `/status` / `/workflow` execute immediately in parallel (never wait on Strata).
- `/abort` / `/stop` sends RPC `abort` to `omp --mode rpc` immediately.
- **Default (`steer`):** Any new chat bubble, voice note, or late-arriving attachment (> 5 s after text) reacts `👀`, stages any file to `~/agent-shared/inbox/signal/`, and sends RPC **`steer`** immediately so LifeOS redirects mid-turn without making the principal wait for a long Strata generation to finish (never spawns a second `omp` or double-hits Strata `:20080`).
- **Opt-in (`/queue <msg>`):** Explicitly sends RPC `follow_up` if the principal wants the current turn to finish first.

### 7.4 Approval State Machine
- **Atomic SQL guard:** `UPDATE principal_approvals SET status=$2, note=$3, resolved_by=$4, resolved_at=now() WHERE id=$1 AND status='pending' AND expires_at > now() RETURNING *;` — prevents double-callbacks.
- **Modes:** `async` (`POST callback_url` with 3× backoff) and `wait` (long-poll unblocked via Postgres `LISTEN principal_approval_resolved`, fail-closed on TTL).
- **TTL Reaper (every 10 s):** Expires overdue `pending` rows, unblocks waiters, notifies principal `"⏱️ Expired [AP-XX]"`.
- **Questions on a pending approval:** Swipe-replying with a question (not `y/n/approve/deny`) keeps `[AP-XX]` pending and forwards the question to LifeOS Chat with `[AP-XX]`'s summary injected.
- **Bidirectional Terminal ↔ Signal Approvals (`omp >= 19.4.3`, `#21356`):** Extensions can answer tool approvals programmatically on the user's behalf (first answer wins and closes the terminal dialog with a notice), enabling `OmpHooksBridge.ts` to mirror interactive `tool_approval_requested` prompts to `:22085/v1/approvals` without blocking keyboard resolution.

### 7.5 PostgreSQL (`:5432`) Schema (`mypai_gateway`)
- `principal_inbound_dedup (channel, sender_id, envelope_ts, event_kind)` — PK dedup for SSE reconnects & future Syncthing file events.
- `principal_approvals` — `id`, `idempotency_key`, `channel`, `source`, `risk`, `title`, `summary`, `action_hash`, `sent_ts`, `mode`, `callback_url`, `status`, `note`, `resolved_by`, `expires_at`, `resolved_at`.
- `principal_asks` (`002_polls.sql`, renamed from `principal_polls` in `005_neutral_asks.sql`) — `id`, `kind`, `source`, `question`, `options`, `allow_multiple`, `default_option`, `selected_options`, `answer`, `sent_ts`, `channel`, `routing_target`, `idempotency_key`, `metadata`, `ui_surface` (JSONB reserved for Phase 7 A2UI), `status`, `resolved_by`, `ttl_remaining_seconds`, `parked_at`, `delegated_to`, `delegation_verdict`, `desktop_notification_id`, `created_at`, `expires_at`, `resolved_at`.
- `principal_gateway_events` (`003_gateway_events.sql` + `005_neutral_asks.sql`) — `id`, `event_kind`, `source`, `channel`, `summary`, `payload`, `caller_type`, `llm`, `created_at`, `expires_at`.
- `principal_conversation_seeds` — `sent_ts`, `channel`, `source`, `topic`, `message`, `context_ref (jsonb)`, `expires_at`, `consumed_at`.
- `principal_pending_attachments` — `channel`, `envelope_ts`, `file_path`, `mime_type`, `size_bytes`, `expires_at`, `consumed_at`.
- `principal_chat_turns` & `principal_chat_summaries` — indexed with **`pgroonga`** (German + English compound-word full-text, escaping natural-language queries via `pgroonga_query_escape()`) and **`pgvector` HNSW** (`vector(1024)` from `:20082`) for single-query hybrid RRF recall.

#### Database Reset & Embedding Model Re-init

`GatewayDatabase.run_migrations()` automatically applies `001_initial.sql` through `005_neutral_asks.sql` on gateway startup, so clearing test data or rebuilding after an embedding model change is straightforward:

- **Quick wipe (keep schema & extensions, clear test rows and reset `AP-1` sequence):**

  ```bash
  systemctl --user stop mypai-gateway.service
  psql -h 127.0.0.1 -p 5432 -U postgres -d mypai_gateway -c \
    "TRUNCATE principal_approvals, principal_asks, principal_chat_turns, principal_chat_summaries, principal_conversation_seeds, principal_deferred_notifications, principal_gateway_events, principal_inbound_dedup, principal_outbound_dedup, principal_pending_attachments RESTART IDENTITY; ALTER SEQUENCE principal_approval_seq RESTART WITH 1;"
  systemctl --user start mypai-gateway.service
  ```

- **Full drop & recreate (required when changing the embedding model's vector dimension; update `vector(1024)` in `src/mypai/gateway/migrations/001_initial.sql` first if dimensions change):**

  ```bash
  systemctl --user stop mypai-gateway.service
  psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "DROP DATABASE IF EXISTS mypai_gateway;"
  psql -h 127.0.0.1 -p 5432 -U postgres -d postgres -c "CREATE DATABASE mypai_gateway;"
  psql -h 127.0.0.1 -p 5432 -U postgres -d mypai_gateway -c "CREATE EXTENSION IF NOT EXISTS vector; CREATE EXTENSION IF NOT EXISTS pgroonga;"
  systemctl --user start mypai-gateway.service   # auto-applies 001..005 migrations
  ```

### 7.6 HTTP API (`http://127.0.0.1:22085`), `principal-mcp` & CLI Helpers

- `GET /health` — minimal unauthenticated liveness/readiness probe (`{ok, db, channel, sse_connected, chat_state}`, exposing no PIDs, session UUIDs, or roles).
- `POST /v1/notifications` | `GET /v1/notifications` — one-way push (Vigil, Pulse, Dagu, `omp`; plain text, `--markdown` Signal styling, `--spoiler` blocks, structured cards with title/icon/fields/footer, optional file attachments, gateway-native TTS `voice_text`/`voice`/`voice_model`, and reserved `ui_surface`/`a2ui` field; CLI `bin/principal-notify` and `bin/workflow-notify`) plus deferred-notification listing.
- `POST /v1/reactions` — add (`remove=false`) or silently remove (`remove=true`) an emoji reaction on a principal message (optional `target_ts` defaulting to latest inbound message; exposed via `principal_react` in `principal-mcp`).
- `POST /v1/system/restart` | `POST /v1/system/upgrade` — opt-in `admin`-agent request API (`system_ops.allow_agent_requests: true` + `role="admin"`) dispatching host preflight + mandatory `HIGH-RISK` (`cc_both`) approval via `mypai-desktop-bridge`.
- `POST /v1/approvals` | `GET /v1/approvals` | `GET /v1/approvals/{id}` | `POST /v1/approvals/{id}/resolve` | `DELETE /v1/approvals/{id}` (CLI `bin/principal-approval`).
- `POST /v1/asks` | `GET /v1/asks` | `GET /v1/asks/{id}` | `POST /v1/asks/{id}/answer` | `DELETE /v1/asks/{id}` — channel-neutral structured or free-text asks (GNOME Desktop quick-picks/GTK4 dialog, or native Signal polls via `signal-cli` JSON-RPC `sendPollCreate` / `sendPollTerminate` / `remote_delete` inside `channels/signal.py`), exposed via `principal_ask_question` (`principal-mcp`) or CLI `bin/principal-ask`, with optional `ui_surface`/`a2ui`, auto-close on first vote (single-choice), and TTL default fallback.
- `GET /v1/conversations` | `POST /v1/conversations/start` — list open conversation seeds or send a proactive LifeOS opener (0 `omp` RAM until principal replies; defaults to `--markdown` / `text_mode="styled"`).
- `GET /v1/sessions` | `GET /v1/sessions/{name}` | `POST /v1/sessions/{name}/start` | `POST /v1/sessions/{name}/stop` | `POST /v1/sessions/{name}/send` | `POST /v1/sessions/{name}/abort` — Bearer-authenticated lifecycle and peer-roster API for gateway-managed `gateway.sessions` (`NamedSessionManager`), queried by `peers-mcp:list_peers` via `PRINCIPAL_GATEWAY_TOKEN`.
- Exposed to `omp` and `agy` via **`principal-mcp`** (`src/mypai/mcp/principal.py`, `bin/principal-mcp`, 7 tools defaulting `source` to `MYPAI_PRINCIPAL_SOURCE`).

---
