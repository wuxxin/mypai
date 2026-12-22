# Phase 16 Design Spec — Hybrid Zero-LLM Mood Review, Interactive `agy` Telemetry, Docs Overhaul & `v0.5.0` Release

> **Status:** Locked via `/grill-me` (2026-12-22, baseline HEAD `84946c5`, `v0.4.0`) · **Execution Profile:** High-Throughput Swarm (`M0` clean baseline + shared foundations → Wave 1 five strictly disjoint parallel `workspace: "share"` tracks `T1`–`T5` → Coordinator integration & Wave 2 `T6` site-wide docs overhaul + built-in browser visual audit + focused Tier 2 read-only `security-arch-auditor` gate → Principal-approved live upgrade, combined `Phases 0 → 16` interactive gate including local-model 0-churn chat check → annotated `v0.5.0` tag on `main` & `mypai-git` rebuild).

---

## 1. Objective & Architectural Principles

Phase 16 delivers a zero-LLM, cross-surface **Hybrid Mood Review** system owned by `mypai-principal-gateway` (`:22085`), adds lightweight native `Stop`-hook telemetry for interactive Antigravity (`agy`) sessions, completes a site-wide browser-inspected MkDocs overhaul, verifies the entire system via a combined `Phases 0 → 16` live gate, and cuts `v0.5.0`:

- **Single Source of Truth (`State.ts` + `MoodProtocol.md`):** Questions and `−`/`+` anchors are parsed dynamically at runtime from private `$LIFEOS_CWD/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md` (configurable via `config/gateway.yml`), falling back cleanly to `State.ts`'s built-in 13-dimension signed `±3` roster when absent. Zero private protocol wording or personal notes ever enter the public repository.
- **Zero-LLM Execution & Atomic `State.ts` Commits:** Starting, answering, editing, syncing, and completing a Morning or Evening review executes with **zero LLM calls**. Active drafts persist in PostgreSQL (`mood_reviews`, `MR-<uuidv7>`, 12h TTL) allowing **concurrent active Morning and Evening reviews** (at most one active review per `kind`) and cross-surface edits before committing atomically to `bun ~/.claude/LIFEOS/TOOLS/State.ts` on completion only.
- **Fail-Closed Auth & Privacy Isolation:** Private mood payloads (questions, anchors, ratings, verbatim notes, `mood-md` history) are strictly confined to UI-cookie + CSRF (`/ui/mood/*`) and host-only `0600` desktop-bridge `callback.token` (`/v1/mood/*`). Sandboxed agents holding `PRINCIPAL_GATEWAY_TOKEN` (including cloud `agy`) can **never** read or edit mood data; Dagu's 22:00 `evening-review.yaml` uses a dedicated trigger-only endpoint (`POST /v1/mood/reviews/trigger`) that returns a strictly non-PII receipt.
- **Self-Cleaning Signal Wizard + Seamless 3-Surface Live Sync:** Signal runs a clutter-free single-poll wizard (`remoteDelete` with `sendPollTerminate` fallback) that never hijacks normal unquoted `principal-chat`, while WebUI (`#/mood`) and native GTK4/Libadwaita `mypai-attention` render the full grouped form at once and synchronize instantaneously across all surfaces via SSE + automatic Signal poll advancement/cleanup.
- **Native `agy` Interactive Telemetry (`Stop` Hook):** A fail-silent stdlib-only Antigravity `hooks.json` `Stop` hook sums numeric `PLANNER_RESPONSE` token counters from local `transcript.jsonl` (zero prompt/text reads, skipping `AGY_EPHEMERAL=1`) and idempotently upserts `CL-<conversation_id>` to `POST /v1/telemetry/turns`.
- **Site-Wide Browser-Inspected Docs Overhaul, Tier 2 Security Gate & `v0.5.0`:** Consolidate integration-centric documentation with sanitized non-PII screenshots and built-in browser visual inspection (`mkdocs build --strict`, `0` warnings), pass a focused Tier 2 read-only `security-arch-auditor` audit before live cutover, verify the combined `Phases 0 → 16` live gate (including local-model 0-churn conversational efficiency), tag `v0.5.0`, and rebuild `submodules/aur-packages/mypai-git`.

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

Phase 16 introduces **zero** new network listeners, systemd services, or sandbox capabilities (`mypai-gateway` already mounts `private: [lifeos]` and executes `/usr/bin/bun` inside its existing confinement). It adds one new PostgreSQL table (`014_phase16_mood_reviews.sql`), one new private data surface (`/ui/mood/*` + bridge-only `/v1/mood/*`), and one local Antigravity `Stop` hook (`agy-telemetry-hook`). A focused **Tier 2 read-only `security-arch-auditor` gate** runs after Wave 2 merge and **before** live cutover:

| Boundary / Surface | Phase 16 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **Private Mood Data Read/Write (`T1`, `T3`, `T4`)** | Adds `/ui/mood/*` (UI session cookie + CSRF/Same-Origin) and `/v1/mood` + `/v1/mood/reviews/{id}*` (`GET`/`POST`/`PATCH` strictly bridge-only via host `0600` `callback.token`). | `BearerAuthMiddleware` rejects `PRINCIPAL_GATEWAY_TOKEN` with HTTP `403` on all data-bearing `/v1/mood/*` routes (both reads and writes). Unauthenticated requests return `401`. Cloud harnesses (`agy`, `antigravity-gui`, `omp-call --cloud`) never receive `callback.token` and cannot read `MoodProtocol.md`, ratings, notes, or `mood-md`. |
| **Scheduled Workflow Trigger (`T1`, `T2`)** | Adds trigger-only `POST /v1/mood/reviews/trigger` (dual-token: `PRINCIPAL_GATEWAY_TOKEN` or `callback.token`) for 22:00 `evening-review.yaml` on `mypai-dagu-local`. | Returns **strictly non-PII** `{ok, id, kind, status, journal_day, signal_sent}` — zero questions, anchors, answers, notes, or `mood-md` rows. `/v1/overview` exposes only non-PII `mood: {enabled, active_count, active_kinds}`. |
| **Gateway → `State.ts` Execution (`T1`)** | `MoodReviewEngine` executes `bun <state_tool_path> log|reset|mood-md` via `asyncio.create_subprocess_exec` with argv list (never `shell=True`). | Dimension codes validated against strict allowlist (`^[A-Z]{1,2}$`), signed ratings validated against `{-3, -2, -1, 1, 2, 3}` (zero strictly rejected), habit codes validated against `{"K", "W", "A"}`, notes passed as argv string (sanitized of NUL/newlines) with explicit `timeout=15.0`. No arbitrary shell or path traversal. |
| **Signal Inbound Interception (`T2`)** | `InboundRouter` intercepts mood `poll_vote`, quote-replies targeting an active mood `signal_poll_ts`, pure shorthand lines, and `/mood ...` commands. | Still gated behind Signal owner UUID allowlist (`SIGNAL_OWNER_UUID`). Unquoted free-form prose never gets hijacked by an open mood review and continues routing normally to `principal-chat`. |
| **Antigravity `Stop`-Hook Telemetry (`T5`)** | Installs `gemini/config/hooks.json` (`~/.gemini/config/hooks.json`) invoking `bin/agy-telemetry-hook` (`timeout: 5`). | Strictly reads **numeric** `PLANNER_RESPONSE` fields (`model`, `input_tokens`, `cache_read_tokens`, `output_tokens`, `created_at`) from local `$ANTIGRAVITY_APP_DATA_DIR/brain/<id>/.system_generated/logs/transcript.jsonl`. Never reads or transmits `content`, `thinking`, `tool_calls`, or file paths. Skips `AGY_EPHEMERAL=1` runs, never blocks or fails non-zero on gateway outage, and targets loopback `127.0.0.1:22085` only. |
| **Docs Overhaul & Screenshots (`T6`)** | Updates site-wide MkDocs pages and adds sanitized screenshots in `docs/assets/`. | Zero real Principal PII, zero real mood notes, zero private `MoodProtocol.md` text, zero personal DA names, and zero secrets in tracked docs or images. Verified by `lifeos-overlay.ts --privacy-scan` + Tier 2 `security-arch-auditor`. |

---

## 3. Locked Subsystem Contracts

### 3.1 Canonical Protocol Roster, `MoodProtocol.md` Parser & `State.ts` Contract (`M0` + `T1`)

1. **Canonical Review Kinds & Dimensions:**

    - **Evening Review (`kind = "evening"`):** 12 signed dimensions in **3 blocks of 4** matching `EveningReview.md`, plus 3 freshness habits (`K`, `W`, `A`) and optional verbatim notes:
      - Block 1 (`Energy & Drive`): `E` (Energy), `MT` (Motivation), `FK` (Focus), `PR` (Productivity)
      - Block 2 (`Mood & Calm`): `M` (Mood / Happiness), `UR` (Inner Calm), `TP` (Temperament), `AN` (Fearlessness)
      - Block 3 (`Outlook & Social`): `AU` (Outlook), `SE` (Self-Worth), `ST` (Stability), `SZ` (Social Drive)
      - Habits (freshness resets): `K` (Walk), `W` (Workout), `A` (Affirmation)
    - **Morning Review (`kind = "morning"`):** 2 signed dimensions (`SC` Sleep Quality, `E` Energy) + 1 habit (`A` Affirmation) + optional verbatim notes.
    - **Signed Rating Scale:** Strictly `{-3, -2, -1, 1, 2, 3}` — **`0` is ALWAYS rejected** (HTTP `422` / validation error; never coerced or clamped). Explicit `"skip"` (or omitting a rating) leaves the dimension unlogged (`State.ts` is not called for skipped dimensions).

2. **Dynamic Runtime `MoodProtocol.md` Parsing:**

    - Read at runtime (mtime-cached, strictly read-only) from `config.mood.protocol_path` (default `$LIFEOS_CWD/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md`).
    - Extract per-dimension title/question wording and negative (`−`) / positive (`+`) anchor labels dynamically by matching canonical dimension codes (`E`, `MT`, `FK`, `PR`, `M`, `UR`, `TP`, `AN`, `AU`, `SE`, `ST`, `SZ`, `SC`) in tables, headings, or bullet definitions.
    - **Clean fallback when `MoodProtocol.md` is absent or missing a code:** fall back to generic public-safe English metadata derived from `State.ts`'s built-in `DIMENSIONS` (`name`, `label`, generic `−3 .. +3` anchor labels). Never embed private `MoodProtocol.md` prose in the repo.

3. **Atomic Batch Commit via `State.ts` (`--source interview --review evening|morning`):**

    - While a review is `active`, all ratings, per-dimension notes, session note, and habit selections live solely in PostgreSQL `mood_reviews` (zero partial writes to `log.jsonl`).
    - On `submit`:
      - Compute/use the review's locked `journal_day` (for `evening` started between `00:00` and `05:59` local time, `State.ts`'s `< 06:00` previous-day attribution applies automatically via `--review evening`).
      - For each rated dimension in review order (skipping `"skip"` or unset values): invoke `bun <state_tool_path> log "<CODE><±N>[ <note>]" --source interview --review <kind>` (if a shared `session_note` exists and no per-dimension notes were given, attach it cleanly or record it on the first rated dimension per `EveningReview.md` verbatim rule without fabricating ratings).
      - For each checked habit in `["K", "W", "A"]` (Evening) or `["A"]` (Morning): invoke `bun <state_tool_path> reset <HABIT> --source interview`.
      - Run `bun <state_tool_path> mood-md` and capture the header + today's (`journal_day`) generated Markdown row into `mood_reviews.mood_md_row` (plus recent tail rows for `GET /ui/mood` / `GET /v1/mood`).
      - Mark the review `status = 'completed'`, `completed_at = now()`, clean up any open Signal poll via `remoteDelete` (fallback `sendPollTerminate`), and publish SSE topic `"mood"`.
    - **Empty submit guard:** If zero dimensions are rated and zero habits are checked, `submit` returns HTTP `422` (`"At least one rating or habit is required to save; use cancel to discard."`).

---

### 3.2 Entity IDs, Config & PostgreSQL Schema (`M0`)

1. **Entity ID Prefix (`src/mypai/gateway/ids.py`):**

    - Add `PREFIX_MOOD_REVIEW: EntityPrefix = "MR"` and `new_mood_review_id() -> str` (`MR-<uuidv7>`).

2. **Gateway Config (`config/gateway.yml` & `src/mypai/gateway/config.py`):**

    ```yaml
    mood:
      enabled: true
      protocol_path: $LIFEOS_CWD/USER/CUSTOMIZATIONS/SKILLS/Interview/MoodProtocol.md
      state_tool_path: $LIFEOS_DIR/TOOLS/State.ts
      review_ttl_hours: 12
      signal_notify_on_trigger: true
    ```

3. **PostgreSQL Migration (`src/mypai/gateway/migrations/014_phase16_mood_reviews.sql`):**

    ```sql
    CREATE TABLE IF NOT EXISTS mood_reviews (
        id               TEXT PRIMARY KEY,
        kind             TEXT NOT NULL CHECK (kind IN ('evening', 'morning')),
        status           TEXT NOT NULL DEFAULT 'active'
                             CHECK (status IN ('active', 'completed', 'cancelled', 'expired')),
        journal_day      TEXT NOT NULL,
        answers_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
        notes_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
        session_note     TEXT NOT NULL DEFAULT '',
        habits_json      JSONB NOT NULL DEFAULT '[]'::jsonb,
        signal_poll_ts   BIGINT,
        signal_header_ts BIGINT,
        signal_step      TEXT,
        recap_markdown   TEXT NOT NULL DEFAULT '',
        mood_md_row      TEXT NOT NULL DEFAULT '',
        source           TEXT NOT NULL DEFAULT 'manual',
        created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
        completed_at     TIMESTAMPTZ,
        expires_at       TIMESTAMPTZ NOT NULL
    );

    -- Allow concurrent active Morning and Evening reviews (at most one active per kind).
    CREATE UNIQUE INDEX IF NOT EXISTS uq_mood_reviews_active_kind
        ON mood_reviews (kind)
        WHERE status = 'active';

    CREATE INDEX IF NOT EXISTS idx_mood_reviews_signal_poll_ts
        ON mood_reviews (signal_poll_ts)
        WHERE status = 'active' AND signal_poll_ts IS NOT NULL;

    CREATE INDEX IF NOT EXISTS idx_mood_reviews_recent
        ON mood_reviews (created_at DESC);
    ```

    - **Expiry:** Background lifecycle tick (and read-time guard on `get_active_reviews`) marks any `active` row with `expires_at <= now()` as `status = 'expired'` and cleans up its open Signal poll if any.

---

### 3.3 HTTP API Surface, Auth Matrix & Shared Schemas (`M0` + `T1`)

All wire request/response Pydantic models live in `src/mypai/gateway/mood_schemas.py` (landed in `M0`).

| Method & Path | Auth Enforcement | Purpose & Response Contract |
| :--- | :--- | :--- |
| `GET /ui/mood` | UI Session Cookie | Full `MoodStateResponse`: `enabled`, `state_tool_available`, `protocol_loaded`, `protocol` (blocks/dims/anchors/habits for `evening` & `morning`), `active_reviews` (`evening` / `morning` drafts), `recent_history` (tail of `State.ts mood-md` rows + recent completed reviews). |
| `POST /ui/mood/reviews` | UI Session Cookie + CSRF | Start or resume (`kind: "evening" \| "morning"`, optional `notify_signal: bool = false`, `recap_markdown`). Returns full `MoodReviewResponse`. |
| `PATCH /ui/mood/reviews/{id}` | UI Session Cookie + CSRF | Merge partial `answers` (`{code: -3..-1\|1..3\|"skip"\|null}`), `notes` (`{code: str}`), `session_note`, `habits` (`list["K"\|"W"\|"A"]`). Updates DB, advances/cleans up Signal poll if `signal_step` was just answered, broadcasts SSE `"mood"`. |
| `POST /ui/mood/reviews/{id}/submit` | UI Session Cookie + CSRF | Atomic batch commit via `State.ts`, Signal poll cleanup, SSE `"mood"`, returns `MoodSubmitResponse` (`review`, `mood_md_header`, `mood_md_row`, `logged_dims`, `skipped_dims`, `reset_habits`). |
| `POST /ui/mood/reviews/{id}/cancel` | UI Session Cookie + CSRF | Marks review `cancelled`, cleans up open Signal poll, broadcasts SSE `"mood"`. |
| `GET /v1/mood` | **Bridge-only** (`callback.token`) | Identical payload to `GET /ui/mood` for native host `mypai-attention`. `PRINCIPAL_GATEWAY_TOKEN` → HTTP `403`. |
| `POST /v1/mood/reviews` | **Bridge-only** (`callback.token`) | Identical to `POST /ui/mood/reviews`. `PRINCIPAL_GATEWAY_TOKEN` → HTTP `403`. |
| `PATCH /v1/mood/reviews/{id}` | **Bridge-only** (`callback.token`) | Identical to `PATCH /ui/mood/reviews/{id}`. `PRINCIPAL_GATEWAY_TOKEN` → HTTP `403`. |
| `POST /v1/mood/reviews/{id}/submit` | **Bridge-only** (`callback.token`) | Identical to `POST /ui/mood/reviews/{id}/submit`. `PRINCIPAL_GATEWAY_TOKEN` → HTTP `403`. |
| `POST /v1/mood/reviews/{id}/cancel` | **Bridge-only** (`callback.token`) | Identical to `POST /ui/mood/reviews/{id}/cancel`. `PRINCIPAL_GATEWAY_TOKEN` → HTTP `403`. |
| `POST /v1/mood/reviews/trigger` | **Dual-token** (`PRINCIPAL_GATEWAY_TOKEN` or `callback.token`) | Trigger-only endpoint for 22:00 Dagu `evening-review.yaml` (body: `{kind, source, recap_markdown?, notify_signal?}`). Returns **strictly non-PII** `MoodTriggerResponse` (`ok`, `id`, `kind`, `status`, `journal_day`, `created`, `signal_sent`). |
| `GET /v1/overview` | Bearer (`PRINCIPAL_GATEWAY_TOKEN` or UI cookie via `/ui/overview`) | Adds non-PII `mood: {enabled, active_count, active_kinds}` only (zero ratings/notes/protocol text). |

**`BearerAuthMiddleware` update (`T1`):** Extend `_BRIDGE_CALLBACK_PATTERNS` to method-scoped tuples `tuple[tuple[str, re.Pattern[str]], ...]` (or add `_BRIDGE_ONLY_RULES`) so `GET /v1/mood`, `POST /v1/mood/reviews`, `PATCH /v1/mood/reviews/[^/]+`, `POST /v1/mood/reviews/[^/]+/(?:submit|cancel)` strictly require `callback.token`, while `POST /v1/mood/reviews/trigger` is in `_DUAL_TOKEN_RULES`.

---

### 3.4 Signal Self-Cleaning Single-Poll Wizard & `evening-review.yaml` Cutover (`T2`)

1. **Slash Commands (`/mood` in `src/mypai/gateway/inbound_commands.py`):**

    - `/mood` — resumes the active review (or starts `evening` at/after `16:00` local time, `morning` before `16:00`) and posts the next unanswered Signal poll.
    - `/mood evening` / `/mood morning` — starts or resumes that specific review kind and posts its next unanswered Signal poll.
    - `/mood status` — shows concise progress (`Evening: 4/12 answered · Morning: none`) without LLM calls.
    - `/mood note <text>` — attaches verbatim note to the most recently answered dimension (or current `signal_step` if none answered yet; falls back to `session_note`).
    - `/mood done` — commits the active review immediately (equivalent to tapping `✅ Save & Finish`).
    - `/mood cancel [evening|morning]` — cancels the target active review and `remoteDelete`s (fallback `sendPollTerminate`) its open Signal poll.
    - `/mood <shorthand>` (e.g., `/mood E+2 MT-1 FK+2` or `/mood MT-2 schiebe auf`) — parses signed shorthand ratings (+ trailing verbatim note), merges into the active review (starting `evening` if none active), advances/cleans up Signal poll, and replies cleanly.

2. **Self-Cleaning Single-Poll Progression (`src/mypai/gateway/mood_signal.py`):**

    - **Dimension poll (`allow_multiple=False`):**
      - Question format: `<N>/<Total> · <Title> (<CODE>)\n− <neg_anchor> | + <pos_anchor>` (respecting `prepare_signal_poll` UTF-16 limits).
      - Options: `["+3", "+2", "+1", "-1", "-2", "-3", "Skip"]` (zero excluded!).
      - On inbound `poll_vote` matching `review.signal_poll_ts`:
        1. Immediately `remoteDelete(poll_ts)` (fallback `terminate_poll(poll_ts)`).
        2. Record selected value (`+3..-3` or `"skip"`) in `answers_json` and publish SSE `"mood"`.
        3. Advance to the next unanswered dimension (skipping any dimensions already filled via WebUI/`mypai-attention`!) and post its poll — or proceed to the Habits poll once all dimensions have a rating or `"skip"`.
    - **Habits poll:**
      - **Evening (`allow_multiple=True`):** Question: `Habits · Tap done habits, then Save & Finish`, Options: `["Walk (K)", "Workout (W)", "Affirmation (A)", "✅ Save & Finish"]`.
        - Tapping `Walk` / `Workout` / `Affirmation` updates `habits_json` in Postgres and broadcasts SSE `"mood"` **without** deleting the poll (so multiple habits can be tapped!).
        - Once `✅ Save & Finish` (index `3`) is included in `option_indexes`, immediately `remoteDelete`s the poll, commits atomically via `State.ts`, and replies with **only** the generated `mood-md` header + today's row + one-line summary of skipped dims/reset habits (matching `EveningReview.md` anti-criteria: zero commentary/advice/charts).
      - **Morning (`allow_multiple=False`):** Question: `Morning Habit · Affirmation done?`, Options: `["Affirmation (A)", "Skip"]`. First tap immediately deletes the poll, commits via `State.ts`, and replies with one concise line showing logged values (`SC`, `E`, `A` / skipped).
    - **Inbound Text Interception Rules (Zero Chat Hijacking):**
      - **Swipe-reply (quote)** targeting `review.signal_poll_ts`: if text parses as valid signed shorthand (`E+2 MT-1 ...`), apply shorthand; otherwise attach verbatim as note on `review.signal_step` (with `📝` reaction confirmation). Never routes to `principal-chat`.
      - **Pure shorthand message** (e.g. `E+2 MT-1 FK+2 PR+1` — every leading token matches a valid dimension code + signed non-zero digit while an active review exists, or single `CODE±N [note]`): merge into the active review, advance/clean up Signal poll if `signal_step` was answered, react `✅`. Never routes to `principal-chat`.
      - **Unquoted normal prose:** ALWAYS continues routing normally to `principal-chat` — never hijacked by an open mood review!

3. **22:00 `workflows/dagu/dags/evening-review.yaml` Cutover (Legacy Deletion):**

    - Keep deterministic 0-LLM `fetch_pim_snapshot` step.
    - Replace legacy `seed_evening_review` (`workflow-inform --conversation-seed`) completely with `trigger_mood_review`: calls `POST ${consts.PRINCIPAL_GATEWAY}/v1/mood/reviews/trigger` with `Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}`, JSON body `{"kind": "evening", "source": "dagu:evening-review", "recap_markdown": "<PIM_SNAPSHOT>", "notify_signal": true}`.
    - Inside `MoodReviewEngine.trigger_review()`: always creates/resumes the active `evening` review (immediately visible in WebUI `#/mood`, `AttentionView` banner, and `mypai-attention`), and sends the optional PIM recap + first Signal poll **unless** messenger DND or silent hours are currently active (`signal_sent: false` when suppressed by DND/silent hours, still ready in WebUI/`mypai-attention` or via `/mood`).
    - Cross-surface cleanup: submitting or cancelling from WebUI or `mypai-attention` immediately `remoteDelete`s (fallback `terminate_poll`) both `signal_poll_ts` and any `signal_header_ts` if desired (definitely `signal_poll_ts`!).
    - Align `src/omp-lifeos-overlay/skills/StateLog/Intents/MorningReview.md` to reference `SC` (Sleep Quality) alongside `State.ts` `MOOD_COLUMNS`.

---

### 3.5 WebUI (`:22085/ui`) `#/mood` View & Cross-Surface Live Sync (`T3`)

- **Navigation (`HeaderBar.svelte`, `router.ts`, `App.svelte`):**
  - Add 6th top-level route `'mood'` (`#/mood`) with label `Mood` and an active badge showing `appStore.moodActiveCount` (sourced from `/ui/overview` `mood.active_count` and `/ui/mood`).
  - Add a compact active-review callout banner at the top of `AttentionView.svelte` whenever an Evening or Morning review is active (`Evening Review active · 4/12 answered` → 1-click `Open Mood Form`).
- **`MoodView.svelte` Layout & Interaction:**
  - Header switcher: `Evening Review` (12 dims, 3×4 blocks) and `Morning Review` (2 dims: `SC`, `E`) with status pill (`Active`, `Completed today`, `Start Review`), plus collapsible PIM recap block when `recap_markdown` is present.
  - All grouped dimensions displayed at once:
    - Evening renders 3 clearly labeled cards of 4 dimensions (`Block 1: E · MT · FK · PR`, `Block 2: M · UR · TP · AN`, `Block 3: AU · SE · ST · SZ`); Morning renders 1 compact card (`SC`, `E`).
    - Each row shows dimension label, runtime-parsed question text, `−` and `+` anchor labels, and **6 tactile toggle pills** (`-3`, `-2`, `-1`, `+1`, `+2`, `+3` — never `0`, no preselection; clicking an active pill clears/unselects it).
    - Inline collapsible per-dimension verbatim note input + shared session note textarea.
    - Habit toggle buttons (`Walk (K)`, `Workout (W)`, `Affirmation (A)` for Evening; `Affirmation (A)` for Morning).
  - **Live sync:** Every pill click, habit toggle, or debounced note edit calls `PATCH /ui/mood/reviews/{id}` (auto-starting the draft on first tap if not yet started); inbound SSE `"mood"` events reconcile state cleanly so Signal taps appear live in the browser without clobbering an actively focused text input.
  - **Submit & History:** `Save Review` calls `POST /ui/mood/reviews/{id}/submit`, renders the returned `mood-md` row in a clean copyable block + skipped summary (no scores/charts/lectures), and refreshes the compact read-only recent `mood-md` table below. `Cancel` calls `POST /ui/mood/reviews/{id}/cancel`.
  - Respects Light/Dark/Auto theme tokens and strict CSP (`script-src 'self'`).

---

### 3.6 Native GNOME GTK4/Libadwaita `mypai-attention` Mood Form (`T4`)

- **Headless Controller (`AttentionController` in `src/mypai/desktop/attention_gui.py`):**
  - Uses existing host-only `callback.token` (`resolve_attention_token()`) to call:
    - `fetch_mood_state() -> MoodStateResponse` (`GET /v1/mood`)
    - `start_mood_review(kind, notify_signal=False) -> MoodReviewResponse` (`POST /v1/mood/reviews`)
    - `patch_mood_review(review_id, ...) -> MoodReviewResponse` (`PATCH /v1/mood/reviews/{id}`)
    - `submit_mood_review(review_id) -> MoodSubmitResponse` (`POST /v1/mood/reviews/{id}/submit`)
    - `cancel_mood_review(review_id) -> dict[str, Any]` (`POST /v1/mood/reviews/{id}/cancel`)
  - CLI support: add `--mood [evening|morning]` flag (`nargs="?"`, `const="auto"`) to launch directly onto the Mood page (selecting Evening/Morning automatically by local hour or explicitly).
- **GTK4 / Libadwaita UI (`run_attention_gui`):**
  - Replace single-page content box with an `Adw.ViewStack` (`Queue` | `Mood`) driven by an `Adw.ViewSwitcher` (or compact `Gtk.ToggleButton` switcher) in `Adw.HeaderBar`, keeping existing `Refresh`, `Capture Screen`, and `Open WebUI` buttons intact.
  - When an active Mood Review exists, display a clean pinned card at the top of the `Queue` page (`Evening Review · 4/12 answered` → `Open Mood Form` button switching stack to `Mood`).
  - Native `Mood` page renders:
    - Kind switcher (`Evening` / `Morning`), Start/Resume & Refresh controls.
    - All grouped blocks at once (3×4 Evening or 2-dim Morning) with localized question & `−`/`+` anchors.
    - 6 tactile `Gtk.ToggleButton` pills (`-3`, `-2`, `-1`, `+1`, `+2`, `+3` — never `0`, mutually exclusive, clicking active pill unselects), per-dimension optional `Gtk.Entry` note field, shared session note `Gtk.Entry`, and `Gtk.CheckButton` habit toggles (`Walk (K)`, `Workout (W)`, `Affirmation (A)`).
    - `Save Review` (commits atomically via `POST /v1/mood/reviews/{id}/submit`, displays generated `mood-md` row in a crisp result banner) and `Cancel`.
  - Keep all GTK imports strictly lazy so `tests/test_attention_gui.py` tests every controller method, CLI flag, and state transition completely offline without X11/Wayland.

---

### 3.7 Interactive Antigravity `Stop`-Hook `TurnTelemetry` (`T5`)

- **Files:** `src/mypai/cli/agy_telemetry.py`, `bin/agy-telemetry-hook`, `gemini/config/hooks.json`, `tests/test_agy_telemetry.py` (+ Coordinator wiring in `mypai.yml` and `submodules/aur-packages/mypai-git/PKGBUILD`).
- **Trigger (`gemini/config/hooks.json` → deployed to `~/.gemini/config/hooks.json`):**

    ```json
    {
      "mypai-telemetry": {
        "Stop": [
          {
            "type": "command",
            "command": "agy-telemetry-hook",
            "timeout": 5
          }
        ]
      }
    }
    ```

- **Behavior (`src/mypai/cli/agy_telemetry.py`):**
  1. Immediately exit `0` if `AGY_EPHEMERAL=1` (avoids double-counting `agy-call --workflow`, which already posts `TurnTelemetry`), if `MYPAI_AGY_TELEMETRY=0`, or if `PRINCIPAL_GATEWAY_TOKEN` is unset.
  2. Resolve `conversation_id` and `app_data_dir` from hook stdin JSON (when provided) falling back to `ANTIGRAVITY_CONVERSATION_ID` and `ANTIGRAVITY_APP_DATA_DIR` (`~/.gemini/antigravity`). If `conversation_id` is missing or not a valid UUID, exit `0` silently.
  3. Locate `<app_data_dir>/brain/<conversation_id>/.system_generated/logs/transcript.jsonl`. Stream line-by-line reading **only** `type == "PLANNER_RESPONSE"` rows and extracting exclusively numeric/metadata keys (`model`, `input_tokens`, `cache_read_tokens`, `output_tokens`, `created_at`). **Never** inspect or forward `content`, `thinking`, `tool_calls`, or prompt text.
  4. Aggregate:
     - `input_tokens = sum(row.input_tokens)`
     - `cached_input_tokens = sum(row.cache_read_tokens)`
     - `output_tokens = sum(row.output_tokens)`
     - `model = last non-empty row.model`
     - `started_at = first created_at`, `finished_at = last created_at`, `duration_ms = max(0, int((finished_at - started_at) * 1000))`
     - `planner_turns = count of PLANNER_RESPONSE rows`
  5. Idempotently upsert via `POST http://127.0.0.1:22085/v1/telemetry/turns` (short `2.0s` timeout, stdlib `urllib.request`, zero external deps) with:
     - `call_id = f"CL-{conversation_id.lower()}"` (valid `CL-` UUID ID guaranteeing idempotent upsert across repeated `Stop` events in the same conversation!)
     - `source = "agy:interactive"`, `caller_type = "interactive"`, `client_id = "agy"`, `lane = "cloud"`, `runner = "agy"`, `session_id = conversation_id`, `status = "done"`, `metadata = {"hook": "Stop", "planner_turns": planner_turns}`.
  6. Always fail silent (exit `0`, swallow network/IO exceptions) so Antigravity turns are never slowed or disrupted if Gateway is down.

---

### 3.8 Site-Wide Docs Overhaul, Built-In Browser Audit, Combined `Phases 0 → 16` Gate & `v0.5.0` Release (`T6` + Coordinator)

1. **Site-Wide Docs Overhaul (`T6` in Wave 2):**

    - Audit and polish the repository root `README.md` (overview, quickstart, daily CLIs including `/mood` and `mypai-attention --mood`, systemd/service map, and doc index) and all active MkDocs pages for integration-centric clarity, common-usage discoverability, consistent naming, and zero stale Phase 14/15 references:
      - `README.md`, `docs/index.md`, `docs/architecture.md`, `docs/diagrams.md`
      - `docs/principal-gateway.md`, `docs/gateway-reference.md` (document `/ui/mood/*`, bridge-only `/v1/mood/*`, trigger-only `/v1/mood/reviews/trigger`, Signal `/mood` wizard, `MR-` prefix, `014` migration, `gateway.yml` `mood:` block)
      - `docs/host-topology.md`, `docs/services.md`, `docs/execution-tiers.md`, `docs/lifeos-omp-architecture.md`, `docs/sandbox-manifests.md` (document `agy-telemetry-hook`, `gemini/config/hooks.json`, `evening-review.yaml` 0-LLM cutover, `MorningReview.md` `SC` alignment)
      - `docs/e2e-testing.md` (add permanent Phase 15 + Phase 16 live checks + local-model 0-churn standard chat efficiency check)
    - Refresh Mermaid diagrams and capture clean, **strictly sanitized non-PII** WebUI screenshots (`docs/assets/`) showing the modern Svelte 5 SPA including `#/mood` and `#/attention`.
    - Run `make docs` (`mkdocs build --strict`, `0` warnings).
    - **Built-in Browser Visual & Usability Audit (Coordinator + `browser` subagent):** serve the built MkDocs site locally and visually inspect rendered pages (navigation hierarchy, common-usage quickstarts, Mermaid diagram legibility, tables, code blocks, dark/light contrast, screenshot rendering, and naming clarity), fixing every visual/usability rough edge before sign-off.

2. **Focused Tier 2 Security, Architecture & Legacy-Sweep Gate (Wave 2, Pre-Cutover):**

    - Spawn a dedicated read-only `security-arch-auditor` worker (`Neon High`) over the merged tree before live cutover to audit:
      - Fail-closed `BearerAuthMiddleware` isolation on all data-bearing `/v1/mood/*` routes (`PRINCIPAL_GATEWAY_TOKEN` → `403`, unauthenticated → `401`).
      - Zero PII leakage in `POST /v1/mood/reviews/trigger`, `GET /v1/overview`, `agy-telemetry-hook`, tracked docs, and `docs/assets/` screenshots.
      - Safe `State.ts` argv execution (zero shell injection, strict `±3` zero-exclusion validation).
      - Complete legacy deletion of the old LLM conversation-seed `evening-review.yaml` path and zero stale doc references.

3. **Combined `Phases 0 → 16` Closing Gate & `v0.5.0` Release (Coordinator):**

    - Execute Principal-approved live upgrade (`POST /v1/system/upgrade` with `target="mypai"`), plus local `session:lifeos-ops` deployment of the updated `MorningReview.md` overlay if needed.
    - Run one consolidated interactive Principal walkthrough covering **Phases 0 → 16**:
      - Core regression battery (`Phases 0 → 14`)
      - Phase 15 surfaces (`COMMUNICATION_STYLE.md`, local-only `PERSONA.local.md` isolation, `claude-shim` `haiku` → `local-tiny`, loopback HTTP hooks, `lifeos-signal-harvest` rejection feedback, Zed `local-fim`)
      - **Local-model standard chat efficiency check:** verify a standard conversational prompt on `principal-chat` / `omp-call --local` completes cleanly with **zero unnecessary tool churn, retries, or redundant calls**
      - Phase 16 live hybrid Mood Review across all 3 surfaces (Signal `/mood` single-poll wizard + self-cleaning `remoteDelete` → cross-surface sync in WebUI `#/mood` + native GTK4 `mypai-attention` → atomic `State.ts` commit + `mood-md` row + Signal poll cleanup) + `agy-telemetry-hook` live upsert verification in `Activity`
    - Archive Phase 16 into `docs/history.md`, move `docs/phase16-design-spec.md` → `docs/archive/phase16-design-spec.md`, update `docs/todo.md`, bump `pyproject.toml` to `0.5.0`, tag annotated `v0.5.0` on `main`, and rebuild `submodules/aur-packages/mypai-git` (`namcap -i` clean, monotonic `vercmp > 0.4.0`).

---

## 4. Legacy Deletion & Hygiene Checklist (Step 3 → 4 Merge Gate)

Every replacing track must delete its superseded code and stale docs in the same commit:

- [ ] `workflows/dagu/dags/evening-review.yaml`: remove legacy `seed_evening_review` (`workflow-inform --conversation-seed`) LLM seed path completely; replace cleanly with zero-LLM `POST /v1/mood/reviews/trigger`.
- [ ] `src/omp-lifeos-overlay/skills/StateLog/Intents/MorningReview.md`: remove conflicting `S` code in favor of canonical `SC` matching `State.ts` `MOOD_COLUMNS` (and re-sync overlay manifest hash if tracked).
- [ ] `docs/`: purge stale references to the old LLM conversation-seed `evening-review.yaml` and any outdated Phase 14/15 descriptions during `T6` docs overhaul.
- [ ] Zero backward-compatibility route aliases or dual-write `State.ts` shims.

---

## 5. High-Throughput `/swarm` Execution Plan & Strictly Disjoint File Ownership

### `M0` — Clean Baseline & Shared Foundations (Committed Before `/swarm`)

- `docs/phase16-design-spec.md`
- `docs/todo.md`, `mkdocs.yml`
- `src/mypai/gateway/ids.py` (`MR-` prefix) + `tests/test_ids.py` (or existing ID test file)
- `src/mypai/gateway/migrations/014_phase16_mood_reviews.sql`
- `config/gateway.yml` (`mood:` section) + `src/mypai/gateway/config.py` (`MoodConfig`)
- `src/mypai/gateway/mood_schemas.py` (canonical Pydantic wire models + `MoodSignalAdapter` Protocol so `T1` and `T2` compile independently with zero overlap) + `tests/test_mood_schemas.py`

### Wave 1 — Five Strictly Disjoint Parallel `workspace: "share"` Tracks

| Track | Model | You Own (Exclusive Edit Scope) | Do NOT Touch | Verification |
| :--- | :--- | :--- | :--- | :--- |
| **`T1` — Gateway Mood Engine, DB & Routes** | `Neon High` | `src/mypai/gateway/mood.py`, `src/mypai/gateway/mood_db.py`, `src/mypai/gateway/routes/mood.py`, `src/mypai/gateway/api.py`, `src/mypai/gateway/app.py`, `src/mypai/gateway/context.py`, `src/mypai/gateway/db.py`, `src/mypai/gateway/overview.py`, `src/mypai/gateway/routes/__init__.py`, `tests/test_mood_engine.py`, `tests/test_mood_routes.py` | `inbound*.py`, `mood_signal.py`, `web/**`, `attention_gui.py`, `evening-review.yaml`, `mypai.yml`, `docs/**` | `ruff`, `ty`, `pytest tests/test_mood_*.py tests/test_gateway_*.py` |
| **`T2` — Signal `/mood` Wizard, DAG Cutover & `MorningReview.md`** | `Neon High` | `src/mypai/gateway/mood_signal.py`, `src/mypai/gateway/inbound.py`, `src/mypai/gateway/inbound_commands.py`, `workflows/dagu/dags/evening-review.yaml`, `src/omp-lifeos-overlay/skills/StateLog/Intents/MorningReview.md`, `tests/test_mood_signal.py` | `mood.py`, `mood_db.py`, `routes/mood.py`, `api.py`, `app.py`, `web/**`, `attention_gui.py`, `mypai.yml`, `docs/**` | `ruff`, `ty`, `pytest tests/test_mood_signal.py tests/test_gateway_inbound*.py` |
| **`T3` — WebUI `#/mood` View & Live Sync** | `Hydrogen High` | `web/src/App.svelte`, `web/src/components/HeaderBar.svelte`, `web/src/components/AttentionView.svelte`, `web/src/components/MoodView.svelte`, `web/src/lib/router.ts`, `web/src/lib/types.ts`, `web/src/lib/api.ts`, `web/src/lib/store.svelte.ts`, `web/tests/**` | `src/**`, `bin/**`, `config/**`, `workflows/**`, `mypai.yml`, `docs/**` | `make web-check && make web-test && make web-build` |
| **`T4` — Native GTK4 `mypai-attention` Mood Form** | `Hydrogen High` | `src/mypai/desktop/attention_gui.py`, `tests/test_attention_gui.py` | `src/mypai/gateway/**`, `web/**`, `bin/**`, `mypai.yml`, `docs/**` | `ruff`, `ty`, `pytest tests/test_attention_gui.py` |
| **`T5` — Antigravity `Stop`-Hook Telemetry** | `Hydrogen High` | `bin/agy-telemetry-hook`, `src/mypai/cli/agy_telemetry.py`, `gemini/config/hooks.json`, `tests/test_agy_telemetry.py` | `src/mypai/gateway/**`, `web/**`, `attention_gui.py`, `mypai.yml`, `docs/**` | `shellcheck bin/agy-telemetry-hook`, `ruff`, `ty`, `pytest tests/test_agy_telemetry.py` |

### Coordinator Wave 1 → Wave 2 Integration Glue

After merging `T1`–`T5` and killing finished Wave 1 helpers, the Coordinator:

1. Connects `MoodSignalWizard` (`T2`) to `MoodReviewEngine` (`T1`) and `InboundRouter` inside `src/mypai/gateway/app.py` (minimal wiring commit).
2. Wires `bin/agy-telemetry-hook` into `mypai.yml` install/uninstall hooks (note: `gemini/config/hooks.json` is already installed automatically by `mypai.yml` line 450).
3. Runs `make all && make docs` (and `make test-pg` if PostgreSQL test DB is available) to confirm a spotless integrated Wave 1 tree.

### Wave 2 — Docs Overhaul, Browser Visual Audit & Tier 2 Security Gate

| Track | Model | Scope | Verification |
| :--- | :--- | :--- | :--- |
| **`T6` — Site-Wide Docs & `README.md` Overhaul + Sanitized Screenshots** | `Hydrogen High` | Root `README.md`, `docs/*.md`, `docs/inference/*.md`, `docs/assets/**`, `mkdocs.yml` (excluding `docs/history.md` & `docs/todo.md` archive closeout owned by Coordinator) | `make docs` (`mkdocs build --strict`, `0` warnings) + `lifeos-overlay.ts --privacy-scan` (`0` hits) |
| **`security-arch-auditor` — Focused Tier 2 Gate (Read-Only)** | `Neon High` | Read-only audit across merged Wave 1 + `T6` tree (auth middleware, PII isolation, `State.ts` argv safety, `agy-telemetry-hook`, sanitized screenshots, legacy sweep) | Structured `PASS` / blocking-findings report before live cutover |
| **Coordinator — Browser Visual Audit, Live Cutover, `Phases 0 → 16` Gate & `v0.5.0`** | `Neon High` | Inspect rendered MkDocs site via built-in `browser` subagent, resolve any findings, deploy via `POST /v1/system/upgrade`, run combined `Phases 0 → 16` gate, archive to `docs/history.md` + `docs/archive/phase16-design-spec.md`, bump `pyproject.toml` to `0.5.0`, tag `v0.5.0`, rebuild `submodules/aur-packages/mypai-git`. | `make all && make docs`, `namcap -i`, `vercmp`, live `Phases 0 → 16` `PASS` |
