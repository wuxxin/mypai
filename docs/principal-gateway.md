# Principal Gateway (`mypai-principal-gateway`, `:22085`)

Deterministic, fail-closed, channel-agnostic I/O hub between the principal (human) and MyPAI (`omp`, `agy`, `lifeos`, Pulse, and Dagu).

---

## 1. Purpose & Design Goals

`mypai-principal-gateway` (`127.0.0.1:22085`) isolates external messaging transports behind a single authenticated local service so agents and workflows never talk to Signal directly or load LLMs just to route commands:

- **Fail-closed security:** Binds strictly to `127.0.0.1:22085`, enforces Bearer authentication (`PRINCIPAL_GATEWAY_TOKEN`) on every route except `/health`, and restricts inbound Signal events to a single allowlisted `SIGNAL_OWNER_UUID` (dropping unknown senders, group chats, typing/receipt/story envelopes, and self-echoes).
- **Channel-agnostic transport abstraction:** All routing, approvals, polls, media staging, and chat turns operate against the `ChannelAdapter` protocol (`src/mypai/gateway/channels/base.py`), currently implemented by `SignalChannel` (`src/mypai/gateway/channels/signal.py`) and extensible to a Phase 4 Syncthing folder channel.
- **Deterministic zero-LLM fast paths:** Emoji reactions, swipe-replies, slash commands (`/approve`, `/deny`, `/status`, `/workflow`, `/abort`, `/close`, `/new`, `/queue`), native poll votes, and non-image attachment staging resolve directly in Python + PostgreSQL without waking any LLM.
- **Single-winner concurrency & durability:** Pending approvals, native polls, inbound/outbound deduplication, conversation seeds, and staged attachments persist in PostgreSQL (`:5432`) with atomic SQL transitions and `LISTEN/NOTIFY` wakeups.
- **Headless lifecycle & host-presence roadmap:** Bridges Phase 2/3 deterministic I/O (`StubChatController` + live `DaguWorkflowTrigger`) into Phase 4 on-demand LifeOS RPC chat (`IDLE → WAKING → ACTIVE → RETAINING → IDLE`) and Phase 5 `isolated_helper` host presence/AFK routing with opt-in GNOME desktop notifications.

---

## 2. Runtime & Storage Architecture

`bin/mypai-principal-gateway` launches `mypai.gateway.app:main`, running a Starlette ASGI app (`src/mypai/gateway/api.py`) under `uvicorn` on `127.0.0.1:22085` as a supervised sidecar inside `mypai.service` (`mypai.yml`, with `GH_TOKEN` and `HF_TOKEN` stripped from its environment).

```mermaid
flowchart LR
    subgraph Callers["Local Callers (:22085 + Bearer Token)"]
        MCP["principal-mcp\n(omp / agy)"]
        CLI["bin/principal-{notify,approval,poll}"]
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
- **Sender allowlist & auto-discovery:** `parse_signal_envelope()` accepts envelopes only from `SIGNAL_OWNER_UUID` (plus Note-to-Self `syncMessage.sentMessage` addressed to `SIGNAL_OWNER_UUID`). If `SIGNAL_ACCOUNT` is unset, `SignalChannel.start()` auto-discovers the linked account via `GET http://127.0.0.1:20889/v1/accounts`.
- **No direct KeePassXC inside the sandbox:** `PRINCIPAL_GATEWAY_TOKEN` and `SIGNAL_OWNER_UUID` are injected on the host into RAM-only `%t/sandbox-ctl/mypai.env` by `mypai-secrets.service`.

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
| `principal_chat_turns` | Table | Phase 4 turn log with `vector(1024)` HNSW cosine index + conditional `pgroonga` full-text index |
| `principal_chat_summaries` | Table | Phase 4 session summaries with `vector(1024)` HNSW cosine index + conditional `pgroonga` index |
| `002_polls.sql` → `principal_polls` | Table | Native Signal polls (`PL-<8 hex>`), `options` JSONB, `allow_multiple`, `default_option`, `selected_options`, `sent_ts`, `expires_at` |

### Signal Transport (`:20888` Inbound SSE / JSON-RPC + `:20889` Outbound REST)

- **Inbound SSE (`:20888`):** Single persistent connection to `GET http://127.0.0.1:20888/api/v1/events` with jittered exponential reconnect backoff (`1.0 s` to `30.0 s`). Self-echo timestamps (`_own_sent_timestamps`, bounded at 1,000 recent sends) and `principal_inbound_dedup` hits are dropped before routing.
- **JSON-RPC Polls (`:20888`):** `POST http://127.0.0.1:20888/api/v1/rpc` invokes `signal-cli` `sendPollCreate` (setting `no-multi: not allow_multiple`) and `sendPollTerminate` (`poll-timestamp`).
- **Serialized Outbound REST (`:20889`):** A single-worker `asyncio.Queue` delivers `POST http://127.0.0.1:20889/v2/send` sequentially with `0.25 s` (`250 ms`) minimum pacing between chunks, `3,500`-character chunking on paragraph/newline/space boundaries (closing and reopening fenced ```` ``` ```` code blocks with `[i/n]` prefixes), `10m` (`600 s`) outbound idempotency caching, and `3×` retry (`1 s`, `3 s`, `9 s` backoff) on transport/HTTP errors (never retrying once a `2xx` response is received).

---

## 3. Signal UX & Formatting Contract (Verified Live)

Outbound formatting (`src/mypai/gateway/formatting.py`, `src/mypai/gateway/approvals.py`, and `src/mypai/gateway/channels/signal.py`) is tuned to Signal Desktop and Signal Mobile rendering constraints verified live.

### Outbound Notification Modes & Spoilers

`POST /v1/notify` (and `bin/principal-notify` / `principal_notify`) supports three outbound modes:

1. **`text` (default):** Sends plain text (`text_mode="normal"`). Supplying `spoiler` switches the message to `text_mode="styled"` and appends `||...||`.
2. **`markdown` (`--markdown`):** Converts common Markdown into Signal's native `text_mode="styled"` syntax (`format_markdown_for_signal`), preserving inline `` `code` `` spans verbatim while mapping `#..######` headings to `**bold**`, `-`/`*`/`+` lists to `•` bullets, horizontal rules to `───`, fenced code blocks line-by-line to `` `code` ``, `~~strike~~` to `~strike~`, `__bold__` to `**bold**`, `[label](url)` to `label (url)`, and `<details><summary>Title</summary>Body</details>` to `**Title**\n||Body||`.
3. **`structured` card (`--title` or `mode="structured"`):** Renders an icon + `**title**` header, optional description (optionally Markdown-formatted when `markdown=True`), `• **Key:** Value` metadata lines, optional `||spoiler||`, and an `*italic footer*`.

Any `spoiler` text or `<details>` body passes through `format_spoiler_block()`, which wraps content in Signal's native `||...||` spoiler syntax and escapes embedded `||` sequences as `¦¦` so Signal does not split the block prematurely.

### Signal Rendering Rules & Constraints

- **Observed "Weiterlesen" fold (≈750–800 chars / ~18 lines):** Both Signal Desktop and Signal Mobile collapse messages behind a "Weiterlesen" fold past roughly 750–800 characters (~18 lines). Always place a short, lockscreen-friendly executive abstract at the top and push long logs, diffs, or tracebacks into `||spoiler||` (`--spoiler` or `<details>`).
- **URL clickability (`127.0.0.1` vs `localhost`):** Signal Mobile linkifies all tested URLs (including `localhost`), whereas Signal Desktop linkifies `https://...`, bare domains, and `http://127.0.0.1:<port>/...` **but skips `http://localhost:<port>/...`**. Signal also intentionally disallows hidden hyperlink labels (`[label](url)` renders as `label (url)`). Always emit `http://127.0.0.1:<port>/...` URLs (for example `http://127.0.0.1:22080/dag-runs/...`).
- **Leading `◆` (`U+25C6`) auto-sanitization:** `sanitize_signal_text()` replaces any leading LifeOS Black Diamond `◆` (`U+25C6`, which renders as tofu on several Signal fonts) with `💎` across outbound messages and native poll questions/options.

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

## 4. Interfaces (CLI, MCP, HTTP API, Signal Commands)

### CLI Helpers (`bin/principal-*`)

All three CLIs read `PRINCIPAL_GATEWAY_URL` (default `http://127.0.0.1:22085`) and `PRINCIPAL_GATEWAY_TOKEN` from the environment:

```bash
# 1. Plain, Markdown (+ <details> -> ||spoiler||), and structured notifications
principal-notify "Index job finished cleanly."
principal-notify --markdown "## Build OK\n- **Tests:** 52/52\n\n<details><summary>Logs</summary>full output</details>"
principal-notify --title "Nightly Backup" --icon "🟢" --description "Completed in 14s" \
  --field "Host=workstation" --field "Snapshot=2026-12-06" --footer "Dagu · local" \
  --spoiler "SHA256: abcdef..."

# 2. Blocking or async principal approval (exit 0 if approved, 3 if wait non-approved)
principal-approval --title "Deploy config" --summary "Apply updated nginx rules" --risk high --ttl 300
principal-approval --mode async --callback-url "dagu://hybrid-coding/$DAG_RUN_ID/approve-impl" \
  --source dagu --title "Implement plan" --summary "Review spec before cloud run"

# 3. Native Signal poll (single-choice auto-closes on first vote or TTL -> --default)
principal-poll -q "Target branch?" -o "main" -o "staging" --default "staging" --ttl 180
```

### MCP Server (`principal-mcp`)

`bin/principal-mcp` (`src/mypai/mcp/principal.py`) exposes 6 stdio MCP tools to `omp` and `agy` (and fails fast with `exit 1` when `AGY_EPHEMERAL=1` to prevent MCP recursion in headless `ephemeral-agy` workers):

| Tool | Role | Key Parameters |
| :--- | :--- | :--- |
| `principal_notify` | One-way Signal push | `text`, `mode` (`text|markdown|structured`), `title`, `description`, `icon`, `fields`, `footer`, `spoiler`, `markdown`, `attachments`, `idempotency_key`, `source` |
| `principal_ask_approval` | Blocking or async approval | `title`, `summary`, `risk` (`normal|high`), `mode` (`wait|async`), `ttl_seconds` (300), `callback_url`, `idempotency_key`, `source` |
| `principal_list_approvals` | Query approval rows | `status` (`pending|approved|denied|expired|cancelled`, optional) |
| `principal_ask_poll` | Native Signal poll | `question`, `options` (≥ 2), `allow_multiple`, `default_option`, `mode` (`wait|async`), `ttl_seconds` (300), `idempotency_key`, `source` |
| `principal_start_conversation` | Proactive conversation seed (`0 omp RAM` until reply) | `topic`, `message`, `context_ref`, `ttl_seconds`, `idempotency_key`, `source` |
| `principal_gateway_health` | Check gateway, Postgres, SSE, and chat state | *(none)* |

### HTTP API (`http://127.0.0.1:22085`)

| Method & Path | Auth | Behavior / Status Codes |
| :--- | :---: | :--- |
| `GET /health` | No | Returns `{ok, db, channel, sse_connected, chat}` (`200` when Postgres reachable, else `503`) |
| `POST /v1/notify` | Bearer | Renders `text`, `markdown`, or `structured` card + `spoiler` + `attachments`; `200` |
| `POST /v1/approvals` | Bearer | Creates `AP-XX`; `mode="wait"` blocks on Postgres `LISTEN` (`200`), `mode="async"` returns `202` |
| `GET /v1/approvals` | Bearer | Lists approvals (optional `?status=...`, limit 50); `200` |
| `GET /v1/approvals/{approval_id}` | Bearer | Fetches single approval (`200` or `404`) |
| `POST /v1/approvals/{approval_id}/resolve` | Bearer | Atomically resolves pending approval (`approved|denied|cancelled`; `200`, `404`, or `409` if finalized) |
| `DELETE /v1/approvals/{approval_id}` | Bearer | Cancels pending approval (`resolved_by="api:cancel"`; `200`, `404`, or `409`) |
| `POST /v1/polls` | Bearer | Sends native Signal poll (`PL-<8 hex>`); `mode="wait"` blocks (`200`), `mode="async"` returns `202` |
| `GET /v1/polls` | Bearer | Lists polls (optional `?status=...`, limit 50); `200` |
| `GET /v1/polls/{poll_id}` | Bearer | Fetches single poll (`200` or `404`) |
| `DELETE /v1/polls/{poll_id}` | Bearer | Cancels pending poll and calls `sendPollTerminate` (`200`, `404`, or `409`) |
| `POST /v1/conversations/start` | Bearer | Sends proactive opener (defaults `markdown=True`) and inserts `principal_conversation_seeds` (`201`) |
| `GET /v1/chat/status` | Bearer | Returns active `ChatController.status()` snapshot (`200`) |
| `POST /v1/chat/close` | Bearer | Closes active chat session (`reason="api"`; `200`) |

### Signal Inbound Priority Ladder & Slash Commands

Every allowlisted, deduplicated inbound event passes through `InboundRouter.handle_event()` (`src/mypai/gateway/router.py`) in strict priority order:

| Priority | Trigger | Timing | Action |
| :---: | :--- | :---: | :--- |
| **1** | Emoji reaction (`👍`/`👍🏻`..`👍🏿`/`✅` or `👎`/`👎🏻`..`👎🏿`/`❌`) on pending approval `sent_ts` | `0 ms` | Atomically resolves approval (`signal:reaction`) and replies with 1-line outcome; never wakes LLM |
| **1b** | Native Signal poll vote (`pollVote`) | `0 ms` | Records vote in `principal_polls`; single-choice auto-closes via `sendPollTerminate` and wakes waiters |
| **2** | Swipe-reply (quote) on pending approval `sent_ts` | `0 ms` | Starting with `y/yes/ja/ok/approve` or `n/no/nein/deny` resolves (`signal:reply`) with trailing text saved as `note`; any other text keeps the approval pending and forwards to chat with `approval_context` |
| **3** | Slash command (`/...`) | `0 ms` | Deterministic handler (see command table below) |
| **4** | Bare single-approval shortcut (`y|yes|ja` or `n|no|nein`, no attachments) | `0 ms` | If `allow_bare_single_approval=True`, resolves only when `count(pending) == 1`, `risk == "normal"`, and age `<= 300 s`; refuses to guess on `high` risk, `>1` pending, or `>5m` age |
| **5** | Voice note (`audio/*`) | `0 ms` | Reacts `🎙️`, stages audio, calls Whisper `:21080/v1/audio/transcriptions` (`whisper-1`, `60 s` timeout), prepends `[Dictated via Signal voice note (MM:SS, Whisper transcript)]`, and re-enters router |
| **6** | Non-voice attachment-only (no text) | `5 s` grace | Stages to `~/agent-shared/inbox/signal/<ts>_<name>` (`50 MiB` cap, `15m` pending TTL). If chat is `ACTIVE` + `is_busy`, reacts `👀` and steers immediately; if text arrives within `5 s`, merges together; else if `ACTIVE` with images only, forwards to vision, or replies `📎 Saved <name>. Reply with instructions.` |
| **7** | Normal chat / quote of conversation seed | `2.5 s` / `8 s` | If `ACTIVE` + `is_busy`, reacts `👀` and sends `steer` immediately; otherwise coalesces multi-bubble texts over a `2.5 s` sliding window (`8.0 s` hard cap), absorbs pending attachments, and dispatches one `ChatTurnInput` |

#### Supported Signal Slash Commands

- `/approve <number|AP-ID> [note]` / `/deny <number|AP-ID> [note]` — Accepts shorthand numbers (`/approve 75`) or full IDs (`/approve AP-75`) with an optional trailing note; returns the current state and Dagu run URL if already finalized.
- `/status` — Reports chat controller state, pending approvals (up to 5 with `AP-XX<emoji>` badges), active Dagu runs (`running`/`waiting`/`queued`, up to 5), and `http://127.0.0.1:22080/`.
- `/workflow [list|<name> [params]]` (alias `/run`) — Lists available Dagu DAGs grouped by queue (`local`, `cloud`, ...) or enqueues `<name>` via `POST /api/v1/dags/{name}/enqueue`, passing any accompanying or grace-absorbed attachments as `INPUT_FILE=` and `INPUT_FILES=`.
- `/abort` (alias `/stop`) — Cancels an in-flight chat generation turn immediately.
- `/close` — Closes the active chat session cleanly.
- `/new` — Resets the chat session for a fresh start.
- `/queue <message>` — Sends `follow_up` when chat is active (instead of default in-flight `steer`), or routes normally when idle.

---

## 5. Roadmap Goals (Phases 4 & 5)

The gateway already defines the `ChatController` protocol (`src/mypai/gateway/backends.py`), PostgreSQL vector/full-text schema (`001_initial.sql`), and `StubChatController` endpoints (`/v1/chat/status`, `/v1/chat/close`) for the next two phases:

- **Phase 4 — On-Demand LifeOS RPC Chat & Syncthing Adapter:**
  - Replace `StubChatController` with `LifeOSChatController` managing an explicit lifecycle (`IDLE → WAKING → ACTIVE → RETAINING → IDLE`) with startup crash-recovery reconciliation and `0 MiB` `omp` RAM when `IDLE`.
  - Wake `lifeos` (`omp --mode rpc` with `--session-id` / `open_session`, RPC delta-merging, and `--agent-name`) seeded by a single-query PostgreSQL hybrid RRF recall over `principal_chat_summaries` + the last 8–10 `principal_chat_turns` (`pgvector` HNSW + `pgroonga`) plus any quoted `principal_conversation_seeds.context_ref`.
  - Stream replies back to Signal, embed (`:20082`) and persist turns, keep default in-flight `👀` + `steer` (with `/queue` → `follow_up` and `/abort` → `abort`), and retain/summarize back to `IDLE` on a 60-minute sliding idle timer or `/close` (firing `OmpHooksBridge.ts` `SessionEnd` into native LifeOS `USER/MEMORY`).
  - Add a Syncthing principal folder adapter (and/or Dagu `wait.file` triggers) reusing `ChannelAdapter`, `MediaPipeline`, and `principal_inbound_dedup`.
- **Phase 5 — Host Presence/AFK Routing, GNOME Notifications & Service Split:**
  - Enable `isolated_helper` (`mypai-helper.service` in `mypai.yml`) over its narrow Unix socket (`$XDG_RUNTIME_DIR/mypai-helper/helper.sock`, zero full host D-Bus exposure inside the sandbox) to report principal active/AFK/locked state (`idle_seconds`) and deliver opt-in GNOME desktop notifications (`org.freedesktop.Notifications`) when the principal is active at the desk vs. Signal when AFK.
  - Extend `/status` with host presence and service-split health, re-evaluate `mypai.service` process boundaries alongside clean headless `agy` keyring handling, and pair with `sandbox-ctl`'s ~1-minute post-login secret-service delay so KeePassXC unlocks cleanly before sidecars start.
