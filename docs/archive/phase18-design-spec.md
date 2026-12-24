# Phase 18 Design Spec — WebUI Redesign, Unified Telemetry, Live Views, Native GNOME/Wayland UX & MCP-First Skills

> **Status:** Locked via `/grill-me` (2026-12-24, baseline HEAD `31b92e0`) · **Execution Profile:** High-Throughput Swarm (`Wave 0` FigCraft Visual Design Gate + `M0` Clean Baseline, Bespoke Mood/StatusPad Purge & Migration `016` → `Wave 1` five strictly disjoint parallel `workspace: "share"` tracks `T1`–`T5` → Coordinator integration (`mypai.yml`, `pyproject.toml`, `make web-build`) → `Wave 2` `T6` Docs & Naming SSOT sync → **Tier 2** read-only `security-arch-auditor` gate → Principal-approved live upgrade via `gateway_system_upgrade` → Cumulative `Phases 0 → 18` live regression gate).

---

## 1. Objective & Scope

Phase 18 delivers **Track 3 (`P2`)** in full plus the **MCP-first MyPAI skills slice from Track 4 (`P2`)**, while proactively purging the bespoke Phase 16 Mood stack and resident PNG Status Pad right at `M0` so Phase 18 builds on a clean slate and Phase 19's generalized `(Bio)-Feedback` (Mind/Body A2UI) cutover drops in with zero throwaway UI/API churn:

- **Design-First UI Workflow (`storytold/figcraft` Wave 0 Gate + Dev-Only MCP):** Adopt the already-installed `/usr/bin/figcraft-cli` to generate `.figcraft` wireframes and headless PNG renders of every redesigned surface (HeaderBar, Unified Inbox, Full-Width Sessions Page, Chat Split/Merged Live Trace, `local-router` Hierarchical Models Table, and Native GTK4 `mypai-attention`) for Principal visual approval before Wave 1 UI implementation starts. Register a strictly repo-confined `figcraft` MCP server in `gemini/config/mcp_config.json` (Antigravity dev/cloud harness only — never loaded in `omp` or ephemeral workers).
- **Clean-Slate Pre-Purge (`M0`):** Immediately retire and delete the bespoke Phase 16 Mood implementation (`mood.py`, `mood_db.py`, `mood_schemas.py`, `mood_signal.py`, `routes/mood.py`, `bin/principal-mood`, `morning-review.yaml`, `evening-review.yaml`, `MoodView.svelte`, GTK4 Mood tab, `DROP TABLE IF EXISTS mood_reviews CASCADE` in migration `016`) and the resident PNG `status_pad.py` / `render_status_pad_png` notification. Underlying LifeOS `State.ts` / `skills/StateLog/` overlay files remain untouched so Phase 19 can layer generalized `(Bio)-Feedback` A2UI check-ins cleanly via `principal-ask` + read-only snapshot history.
- **WebUI Redesign & Component Hygiene (`web/`):** Consolidate the HeaderBar, merge `Attention` + `Activity` into a single unified Principal Inbox (`#/attention`, deleting `ActivityView.svelte`), promote `Sessions & Telemetry` to a full-width page (`#/sessions`), narrow the right-side slide-over to `HostDrawer` (`Inference`, `Processes`, `Devices`, `System Ops`) behind a single green-dot / red-count `Host` pill, extract a shared `Modal.svelte` + reactive `clock.svelte.ts` store with uniform calm in-flight banners across all modals (refining `2ceda8f` `BoardCardDetailModal`), and ship an integrated dockable Chat `Tools & Thinking` trace with `Split | Merged` toggle.
- **Unified Telemetry & Strictly Read-Only Live Agent Views:** Consolidate Gateway Postgres `principal_turn_telemetry` as the single durable turn store (persisting both RPC session turns and one-offs with `title`, `harness_call`, `session_size_bytes`, `cost_usd`, `resolved_model`), add `X-MyPAI-Call-Id` / `X-MyPAI-Parent-Call-Id` correlation columns to `local-router` SQLite `request_events` for drill-down linkage, show aligned flat/tree columns + the **last 5 finished agents** on `#/sessions`, and expose cookie-only strictly read-only live viewers for running Dagu jobs and active `lifeos-ops` RPC calls.
- **`local-router` DB Audit, Idle Polling Fix & Hierarchical Models Breakdown:** Audit unknown clients and recorded errors in the router SQLite DB, eliminate unnecessary idle polling/CPU churn in `:21080/ui` and router background loops, replace the flat Models table with a grouped, column-aligned `model` → `|_ agent` hierarchy (sorted by parent column total first, then child within parent; redundant filter input removed), and mirror a compact summary in `:22085/ui` `Host → Inference`.
- **Desktop/Mobile Presence, Native GNOME UX & `handy.computer` Replacement:** Fix GSConnect's false `"IN CALL"` indicator (`"connected"` / `"active"` removed from `_TALKING_STATES`), ship an explicit 4-mode routing switcher (`auto | desktop | mobile | dnd`), strip the inference model label from all GNOME notifications, ship a native Freedesktop **StatusNotifierItem (SNI) symbolic tray icon** inside `mypai-desktop-bridge`, polish single-purpose GTK4/Adwaita `mypai-attention`, and retire `handy.computer` via XDG `GlobalShortcuts` portal + left-hand German QWERTZ surface shortcuts (`Left Super + Left Shift + A/S/W/D/X`) + `Ctrl + Alt + Space` media-muting dictation toggle (`/v1/audio/dictations` → `wl-copy` + XDG `RemoteDesktop` portal auto-paste with clipboard fallback).
- **MCP-First MyPAI Skills (`Track 4` Slice):** Refactor `skills/mypai/SKILL.md` so the 4-server MCP spine (`principal`, `peers`, `workflow`, `local-tools`) leads with concrete recipes, moving extended raw `/v1/*` HTTP docs into `skills/mypai/references/http-api.md`.

**Explicitly Deferred to Phase 19+:** Generalized `(Bio)-Feedback` Mind/Body A2UI check-ins & conversational Morning/Evening rituals (`Track 5`), Contextual Voice-Note Inbound Queue & mobile flash-sync audio ingestion, LifeOS skill-discovery catalog, LifeOS `USER`/`MEMORY` hygiene, `agy` sandbox/hook parity (`Track 4`), and idle `journald` sweep (`Track 6`).

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

Phase 18 adds **zero** new systemd services, **zero** new network listeners, and **zero** new sandbox capabilities for confined services. It introduces four security-sensitive surfaces that require explicit confinement invariants upfront **and** a mandatory **Tier 2 read-only `security-arch-auditor` gate** after Wave 2 merge and **before** Step 4 live cutover:

| Boundary / Surface | Phase 18 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **Host `mypai-desktop-bridge` Dictation & `RemoteDesktop` Auto-Paste (`T4`)** | Adds PipeWire mic capture (`pw-record`), MPRIS/PipeWire mute-restore, `wl-copy`, XDG `GlobalShortcuts`, and XDG `RemoteDesktop` (`Ctrl+V`) inside unsandboxed host `mypai-desktop-bridge`. | **Strictly local keyboard-initiated:** Dictation capture, clipboard write, and `RemoteDesktop` keystroke injection MUST NEVER be exposed as HTTP endpoints on `mypai-gateway` (`/v1/*` or `/ui/*`) or callable over `desktop-bridge.sock` by sandboxed agents. Audio temp files are written strictly in `0700` `$XDG_RUNTIME_DIR/mypai/dictation/` and unlinked in a `finally:` block immediately after `/v1/audio/dictations` returns (success or error). `RemoteDesktop` sends strictly a single `Ctrl+V` paste chord after `wl-copy` (never arbitrary keystroke typing of untrusted model output) and persists only an opaque portal `restore_token` in `0600` `$XDG_STATE_HOME/mypai/remote-desktop-token`. PipeWire mute & MPRIS pause state MUST be restored in `finally:` on stop, timeout, or bridge shutdown. |
| **Cookie-Only Read-Only Live Session Views (`T1`, `T3`)** | Adds `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` and `GET /ui/sessions/live/rpc/{session_name}` (plus SSE topic `"session_live"`). | **Fail-closed cookie-only (`401` on Bearer `/v1/*`):** Because `session:lifeos-ops` accesses `~/agent-private/lifeos`, live RPC trace streams and Dagu step logs on `/ui/sessions/live/*` MUST require an authenticated UI session cookie + same-origin check (never exposed under `/v1/*` where cloud `PRINCIPAL_GATEWAY_TOKEN` holders could read them). **Strictly read-only:** zero prompt submission, abort, cancel, or mutate controls on the live viewer. All streamed `lifeos-ops` thinking/tool previews MUST pass through `redact_trace_preview()` before broadcast, with bounded ring-buffer retention (no disk persistence of live traces). |
| **Dev-Only `figcraft` MCP (`T5`)** | Adds `"figcraft"` entry to `gemini/config/mcp_config.json` (`figcraft-cli mcp --headless --when-closed headless --automation-read-root ... --automation-write-root ...`). | **Dev/cloud Antigravity only — never in `omp/agent/mcp.json` or ephemeral workers:** Explicitly confined via `--automation-read-root` and `--automation-write-root` to `~/agent-shared/code/mypai` only. `~/agent-private/lifeos` remains kernel-unmounted in `antigravity-gui`. Never added to the 4 core runtime MyPAI MCP servers. |
| **Unified Telemetry Linkage (`T1`, `T2`)** | Adds `X-MyPAI-Call-Id` / `X-MyPAI-Parent-Call-Id` ingestion to `local-router` SQLite `request_events` and read endpoint `GET /v1/usage/requests`; extends Gateway PG `principal_turn_telemetry`. | Header values are strictly ASCII-sanitized, length-capped (`<= 128` chars, `^[A-Za-z0-9._:-]+$`), and bound exclusively via parameterized SQL queries. Telemetry stores strictly numeric counters, timings, statuses, models, and short non-secret metadata — never raw prompts, responses, or private `USER`/`MEMORY`/`PIM` text. |
| **Native SNI Tray Icon (`T4`)** | Exposes `org.kde.StatusNotifierItem` + `com.canonical.dbusmenu` on session D-Bus from `mypai-desktop-bridge`. | Outbound actions (open Attention, open WebUI, cycle routing) authenticate to `mypai-gateway` exclusively via the host-only `0600` `callback.token` / desktop socket. Non-PII counts only in tray tooltip/menu labels. |
| **Legacy Purge & Manifest Hygiene (`M0`, `Coordinator`)** | Deletes `bin/principal-mood`, `routes/mood.py`, `mood*.py`, `status_pad.py`, `morning-review.yaml`, `evening-review.yaml`, `ActivityView.svelte`, `MoodView.svelte`. | Removes the largest custom gateway surface (`~200 KB`), shrinking attack surface and retiring `MR-` / `/v1/mood*` / `/ui/mood*` routes cleanly. Zero new mounts or capabilities in `mypai.yml` or `local-inference.yml`. |

---

## 3. Locked Subsystem Contracts

### 3.1 Clean-Slate Pre-Purge, Playbook Update & Migration `016` (`M0`)

1. **Immediate Legacy Deletion in `M0` (before parallel Wave 1 branches):**

    - **Bespoke Phase 16 Mood Stack (all deleted cleanly in `M0`):**
        - `src/mypai/gateway/mood.py`, `mood_db.py`, `mood_schemas.py`, `mood_signal.py`, `routes/mood.py`
        - `bin/principal-mood` (and roster references in `mypai.yml`, `pyproject.toml`, `submodules/aur-packages/mypai-git/PKGBUILD`)
        - `workflows/dagu/dags/morning-review.yaml`, `workflows/dagu/dags/evening-review.yaml` (DAG count `23 → 21`; `workflow.py` private-DAG list updated)
        - `web/src/components/MoodView.svelte`, `web/tests/mood.test.ts`, `#/mood` route & mood API client/store slices
        - Bespoke Mood `Adw.ViewStack` page and `--mood` CLI flag inside `src/mypai/desktop/attention_gui.py`
        - `Signal` `/mood` command dispatch in `inbound.py` / `inbound_commands.py`, `mood` summary in `overview.py` / `schemas.py`, `mood` config in `config/gateway.yml` & `config.py`, `MR-` ID helper in `ids.py`, `DEFAULT_MOOD_*` slot in `hotkey_setup.py`
        - `tests/test_mood_{engine,routes,schemas,signal}.py` and mood-specific assertions in `tests/test_phase16_unlocks.py` & `tests/unit/test_attention_gui.py`
        - **Preserved intact:** `src/omp-lifeos-overlay/LIFEOS/TOOLS/State.ts`, `skills/StateLog/*`, and Pulse TrendBoard (LifeOS owns underlying state logs; Phase 19 builds generalized `(Bio)-Feedback` on top).
    - **Resident PNG Status Pad (replaced by SNI Tray in `T4`):**
        - Delete `src/mypai/gateway/status_pad.py`, `render_status_pad_png` in `src/mypai/gateway/card_renderer.py` (keeping `render_preview_card` and Signal link-preview renderers!), `status_pad` wiring in `app.py`, `context.py`, `api.py`, `routing.py`, `desktop/bridge.py`, and `status_pad_enabled` in `config/gateway.yml` / `config.py`.
    - **Legacy Activity Tab (merged into Unified Inbox in `T3`):**
        - Delete `web/src/components/ActivityView.svelte` and `#/activity` route (redirect `#/activity` hash alias cleanly to `#/attention` only inside client hash parser if bookmarked, with zero legacy component).

2. **Database Migration `src/mypai/gateway/migrations/016_phase18_telemetry_and_mood_purge.sql`:**

    - `DROP TABLE IF EXISTS mood_reviews CASCADE;` *(idempotent; `014_phase16_mood_reviews.sql` remains in sequence for clean replay on fresh DBs)*.
    - Extend `principal_turn_telemetry`:
        - `ADD COLUMN IF NOT EXISTS title TEXT;`
        - `ADD COLUMN IF NOT EXISTS harness_call TEXT;`
        - `ADD COLUMN IF NOT EXISTS session_size_bytes BIGINT;`
        - `ADD COLUMN IF NOT EXISTS cost_usd DOUBLE PRECISION;`
        - `ADD COLUMN IF NOT EXISTS resolved_model TEXT;`
        - `CREATE INDEX IF NOT EXISTS idx_turn_telemetry_finished ON principal_turn_telemetry (status, finished_at DESC) WHERE finished_at IS NOT NULL;`
        - `CREATE INDEX IF NOT EXISTS idx_turn_telemetry_session ON principal_turn_telemetry (session_id, started_at DESC) WHERE session_id IS NOT NULL;`

3. **Playbook & Phase-Unlocks Update (landed in `M0` / Spec Lock):**

    - Update `docs/phase-playbook.md` Step 4 to mandate recording newly unlocked possibilities/capabilities from every completed phase into `docs/todo.md` for next-phase reconsideration.
    - Populate `docs/todo.md` with Phase 17's unlocked possibilities and the newly surfaced Phase 18+ **Contextual Voice-Note Inbound Queue & Mobile Flash-Sync Audio Ingestion** candidate.

---

### 3.2 Design-First UI Workflow (`storytold/figcraft` Wave 0 Gate & Dev MCP)

1. **Wave 0 Visual Wireframe Gate (executed before Wave 1 `T2`/`T3`/`T4` UI coding):**

    - Using `/usr/bin/figcraft-cli run` + `figcraft-cli render`, generate canonical `.figcraft` wireframes and PNG renders under `scratch/phase18-wireframes/` covering all 6 redesigned views:
        1. **HeaderBar & Navigation** (Light + Dark, showing `<Logo> MyPAI <Dot> <N active> Sessions | Attention needed [N] · New Information [M] | Workflow Board | Chat | PIM | <INCALL?> <Auto|Desktop|Mobile|DND> | <Auto|Light|Dark> | Host <badge>`).
        2. **Unified Inbox (`#/attention`)** (pinned Urgent/Actionable decisions with grouped correlated informs, `New Information` feed below, collapsed bottom Audit/Decision Log drawer).
        3. **Full-Width Sessions & Telemetry (`#/sessions`)** (Active agents + Last 5 Finished Agents cards, aligned Flat & Call-Tree columns with fixed-width right-aligned token/cost block, and Strictly Read-Only Live View modal/pane).
        4. **Chat View + Dockable Live Trace (`#/chat`)** (`Split` side-by-side scrollable Tools & Thinking + `Merged` chronological toggle, preserving clean A2UI widget space).
        5. **`local-router` Hierarchical Models Breakdown (`:21080/ui` & compact `Host → Inference` mirror)** (`model` parent row + `|_ agent` child subrows, aligned numeric columns, no redundant filter input).
        6. **Native GTK4/Libadwaita `mypai-attention` & GNOME SNI Tray Menu** (compact single-purpose Attention Queue cards + symbolic tray menu).
    - Present the rendered PNGs to the Principal for visual sign-off before launching Wave 1 UI implementation workers.

2. **Dev-Only `figcraft` MCP Registration (`T5`):**

    - Add to `gemini/config/mcp_config.json` (Antigravity dev/cloud harness only; never `omp/agent/mcp.json`):

      ```json
      "figcraft": {
        "command": "figcraft-cli",
        "args": [
          "mcp",
          "--headless",
          "--when-closed", "headless",
          "--automation-read-root", "/home/wuxxin/agent-shared/code/mypai",
          "--automation-write-root", "/home/wuxxin/agent-shared/code/mypai"
        ]
      }
      ```

    - Document `figcraft` explicitly as an optional dev-only design MCP outside the 4 core runtime MyPAI MCP servers.

---

### 3.3 WebUI Redesign, Unified Inbox, Shared Modals & Chat Live Trace (`T3`)

1. **Consolidated Top HeaderBar (`web/src/components/HeaderBar.svelte`):**

    - **Left Cluster:** `<Logo> MyPAI` + live SSE dot + 1-click `<Dot> <N active> Sessions` pill navigating directly to `#/sessions` (glows emerald when `active_runs.total_running > 0`).
    - **Center Navigation (4 Core Views + Split Inbox Counters):**
        - **Unified Inbox (`#/attention`):** Displays split compact counters matching the Principal's sketch: `Attention [N]` (urgent rose badge when `urgentAttentionCount > 0`, scrolls/focuses Actionable section) and `News [M]` (unread inform counter, scrolls/focuses `New Information` section).
        - **Work Board (`#/board`)** with awaiting-decision badge.
        - **Chat (`#/chat`)** with unread badge.
        - **PIM (`#/pim`)** with unread count.
        - *(Phase 19 will add `(Bio)-Feedback` as a clean 5th nav item once generalized Bio-Feedback ships.)*
    - **Right Cluster:**
        - Conditional `In Call` (rose, accurate GSConnect telephony only) and `In Meeting` (amber) pills.
        - **4-Mode Routing Switcher (`Auto | Desktop | Mobile | DND`):** Compact pill showing effective mode (`Auto · Desktop`, `Auto · Mobile`, `Desktop`, `Mobile`, `DND`) opening an instant 4-option popover calling `POST /ui/presence/routing`.
        - Compact 3-state `Auto | Light | Dark` theme icons (`SLD`).
        - **Single `Host` Button:** Opens the narrowed slide-over `HostDrawer` (`Inference`, `Processes`, `Devices`, `System Ops`), displaying a green healthy dot when all daemons/units/router/Signal are ok, or a crisp **red failing count** badge (`Host [N]`) when any unit/daemon is degraded or failed (retiring the 4 separate `GW / LLM / Sig / Mob` header pills while showing full breakdown in tooltip + drawer).

2. **Unified Principal Inbox (`web/src/components/AttentionView.svelte`, retiring `ActivityView.svelte`):**

    - **Pinned Urgent & Actionable Section (Top):** Renders Urgent items pinned above Normal items (Approvals, Asks, Work Board `plan_review`/`ship_review` gates, Dagu HITL tasks).
    - **Correlated Inform Grouping:** Unread/recent informs sharing a `board_card_id`, `session_id`, `call_id`, or `workflow`/`source` key with an open actionable item are grouped cleanly inside a collapsible `Related context (N)` strip directly on that decision card (eliminating tab-switching while keeping standalone informs uncluttered).
    - **New Information Section (Middle):** Standalone informs with `Unread | All` filter, mark-read, mark-all-read, reply-in-chat, and board-card deep links.
    - **Collapsible Audit & Decision Log Drawer (Bottom):** Houses both `Gateway Audit Events` and `Decision Engine Audit` (with `kind` / `verdict` / `card` filters preserved from `2ceda8f`).

3. **Shared `Modal.svelte`, Shared Clock Store & Uniform Modal Feedback (`T3`):**

    - Extract `web/src/components/Modal.svelte`: uniform backdrop, `Esc` + click-outside dismiss, keyboard focus containment, sticky header/body/footer slots, and a built-in dismissible calm inline status banner slot (`info | running | success | error`).
    - Extract `web/src/lib/clock.svelte.ts`: single shared reactive `nowMs` store (30 s interval automatically paused via `document.visibilitychange` when tab is hidden), replacing ad-hoc `setInterval` timers in `SystemDrawer`, `AttentionView`, `BoardView`, and `CallTreeBranch`.
    - Migrate `BoardCardDetailModal.svelte`, `BoardRunLogModal.svelte`, `PlanPreviewModal.svelte`, and the new `SessionLiveModal.svelte` onto `Modal.svelte`, standardizing `2ceda8f`'s calm in-flight status banner + collapsible `Park / Pause` controls and click-to-dismiss action feedback across every modal.

4. **Chat Streaming `Tools & Thinking` Layout (`web/src/components/ChatView.svelte` + `ChatLiveTraceOverlay.svelte`):**

    - Integrated dockable trace panel inside `ChatView` with independent auto-scroll-on-bottom behavior (pauses auto-scroll when user scrolls up) and a persistent `Split | Merged` view toggle:
        - **`Split` (default on desktop):** Two side-by-side independently scrollable panels (`Tools` list with durations/status/redacted previews on the left; streaming `Thinking` log on the right; stacks cleanly on narrow viewports).
        - **`Merged`:** Single chronological interleaved feed combining thinking blocks and tool call cards in execution order.
    - Collapses smoothly to a slim live-status bar when idle; preserves generous vertical and horizontal space in the main message stream for A2UI `UiSurface` widgets (ready for Phase 19 conversational Morning/Evening rituals).

---

### 3.4 Unified Telemetry Consolidation & Strictly Read-Only Live Views (`T1`, `T2`, `T3`)

1. **Single Durable Turn Store in Gateway Postgres (`T1`):**

    - Persist every managed RPC session turn (`principal-chat`, `lifeos-ops` via `SessionTurnTracker` / `rpc_session_base.py`) directly into `principal_turn_telemetry` (`CL-<uuidv7>`, `caller_type='session'`, `session_id`, `title`, `harness_call`, `session_size_bytes`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `duration_ms`, `resolved_model`, `cost_usd`), retiring the split-brain `rpc_turns` vs. `oneoffs` separation in `/ui/overview` (returning one unified `turns` array + `finished_agents` summary!).
    - Extend `TurnTelemetryUpsertRequest` (`POST /v1/telemetry/turns`) with optional `title`, `harness_call`, `session_size_bytes`, `cost_usd`, and `resolved_model` so `omp-call`, `agy-call`, `agy-telemetry-hook`, `llm-call`, and future Phase 19 `agy` hooks populate rich metadata cleanly.
    - Expose **Last 5 Finished Agents** (`finished_agents`: most recent 5 completed/errored distinct sessions/agents from `principal_turn_telemetry` excluding currently running ones, carrying `agent_id`, `source`, `harness_call`, `title`, `session_size_bytes`, `model`, `status`, `duration_ms`, `finished_at`, `total_tokens`, `cost_usd`).

2. **`local-router` SQLite `call_id` Linkage (`T2`):**

    - Add idempotent `ALTER TABLE request_events ADD COLUMN call_id TEXT` and `parent_call_id TEXT` (with partial index `idx_requests_call_id`) in `src/mypai/inference/router.py`.
    - Extract sanitized `X-MyPAI-Call-Id` and `X-MyPAI-Parent-Call-Id` headers on every proxied inference request and store them in `request_events`.
    - Add `GET /v1/usage/requests?call_id=<id>&limit=<n>` on `local-router` (`:21080`) so Gateway's `GET /ui/telemetry/turns/{call_id}/requests` (cookie-only) can drill down from any Gateway turn directly into its underlying local-router HTTP inference sub-calls (latency, tok/s, HTTP status, resolved physical model).

3. **Full-Width `Sessions & Telemetry` Page (`#/sessions`, `web/src/components/SessionsView.svelte` + `CallTreeBranch.svelte`):**

    - **Top Strip:** Active Agents (`daemon.sock` live terminals + named RPC sessions + active Dagu runs) alongside a clearly separated **Last 5 Finished Agents** card list displaying harness call badge, short title, session size (`KB`/`MB` or tokens), model, duration, and relative age.
    - **Unified Turn Table (`Flat | Call Tree` + `All | Sessions | One-Offs`):** Strictly aligned CSS Grid / table columns across both Flat and Call-Tree rows (`Agent / Source`, `Title / Harness`, `Model`, `Status`, `When`, `Dur`, and a fixed-width right-aligned monospace token/cost block: `In | Cached | Out | Cost`). Clicking a row expands linked `local-router` sub-requests on demand.

4. **Strictly Read-Only Live Views for Running Dagu & `lifeos-ops` Sessions (`T1`, `T3`):**

    - **Dagu Live Step-Log Viewer (`GET /ui/sessions/live/dagu/{dag_name}/{run_id}` — cookie-only):** Fetches live Dagu run status + step stdout/stderr log via `DaguClient` (reusing `BoardRunLogModal` log-tailing UX for *any* running Dagu job, including `omp` workers). Zero stop/retry/approve controls.
    - **`lifeos-ops` Live RPC Trace Viewer (`GET /ui/sessions/live/rpc/{session_name}` + SSE `"session_live"` — cookie-only):** Streams bounded, `redact_trace_preview()`-scrubbed live thinking chunks, tool status badges, and turn timing from `NamedSessionManager` for `lifeos-ops` (and `principal-chat`). Strictly read-only — zero input box, abort button, or message-send trigger. Hard-returns `401`/`403` to Bearer tokens.

---

### 3.5 `local-router` DB Audit, Idle CPU/Polling Fix & Hierarchical Models Breakdown (`T2`, `T3`)

1. **Router SQLite DB Audit & Unknown-Client Cleanup (`T2`):**

    - Inspect the live router SQLite DB during implementation/verification (and add unit-tested attribution defaults in `router.py` + callers) to identify and fix any callers hitting `:21080` without `X-Client-Id` (appearing as `"unknown"`) and diagnose recurring recorded HTTP errors.
    - Add a clean `GET /v1/usage/audit` summary (or extend `/v1/usage`) surfacing `unknown_client_calls` and recent error breakdowns by status/model/agent.

2. **Idle Polling & CPU Audit (`T2`):**

    - Audit `src/mypai/inference/router.py` background loops and `src/mypai/inference/router_ui.html` timer logic (`fetchData` / `setInterval` / SSE reconnect) to ensure zero unnecessary idle polling or busy-wait CPU wakeups when no requests are active (defaulting `:21080/ui` strictly to SSE push with timer paused when hidden).

3. **Hierarchical `model → |_ agent` Breakdown (`T2` + `T3`):**

    - Redesign `modelsTable` in `src/mypai/inference/router_ui.html` into a grouped, column-aligned hierarchy:
        - **Parent row:** Canonical/resolved `model` showing aggregated totals across all agents.
        - **Child subrows:** `|_ <agent>` indented cleanly under its parent model, aligned strictly to the exact same numeric columns (`Calls`, `Stream`, `In`, `Cached`, `Out`, `Avg tok/s`, `Dur`, `Errors`).
        - **Sorting:** Clicking any sortable column sorts **parent model groups first** by the parent's total value for that column, and sorts **child agent rows within each parent** by that same column.
        - **Filter removal:** Remove the redundant `#searchInput` free-text filter box from `:21080/ui` (clean, uncluttered table header).
    - Mirror a compact read-only `Model → Agent` usage summary table inside `:22085/ui` `HostDrawer → Inference` (`T3`, consuming `/ui/overview` router usage payload).

---

### 3.6 Desktop/Mobile Presence, Native GNOME UX & `handy.computer` Replacement (`T1`, `T4`)

1. **GSConnect False `"IN CALL"` Fix (`T4`):**

    - Root cause verified in `src/mypai/desktop/gsconnect.py`: `_TALKING_STATES` currently includes `"connected"` and `"active"`, and bare-boolean/property checks treat generic enabled/connected telephony plugin state as `"talking"`.
    - **Fix:** Restrict `_TALKING_STATES` strictly to explicit active-call tokens (`{"talking", "answered", "in_call", "in-call", "incall", "offhook"}`), remove `"connected"` and `"active"`, require explicit call-event keys (`call_state`, `telephony_event`, `talking`, `ringing`, `in_call`, `phone_call_active`) rather than generic device `active`/`connected` booleans, and add regression tests covering connected-idle phone payloads alongside real `ringing` / `talking` events.

2. **Explicit 4-Mode Routing Switcher (`auto | desktop | mobile | dnd`) (`T1`, `T3`, `T4`):**

    - Add `routing_mode: Literal["auto", "desktop", "mobile", "dnd"] = "auto"` to `PrincipalPresenceState` (`src/mypai/gateway/presence.py`), persisted in `principal_gateway_state` (`STATE_KEY_ROUTING_MODE`).
    - Semantics:
        - `auto`: Existing sticky desktop/messenger presence logic (respects desktop AFK/lock, sticky Signal TTL, silent hours).
        - `desktop`: Forces `preferred_channel = "desktop"` (while still respecting explicit urgent fallback if desktop bridge is offline).
        - `mobile`: Forces `preferred_channel = "messenger"` (routes normal alerts directly to Signal even when seated at desktop).
        - `dnd`: Sets `manual_dnd = True` (suppresses normal chimes/alerts across both channels; urgent-only rules preserved).
    - Expose `POST /ui/presence/routing` (UI cookie + CSRF) and `POST /v1/presence/routing` (bridge `callback.token` or Bearer), retiring any need for separate DND-only UI hacks while keeping `POST /{v1,ui}/presence/dnd` cleanly delegating to `routing_mode = "dnd" | "auto"` (or replacing it cleanly across WebUI + bridge).

3. **Native GNOME Notifications, SNI Symbolic Tray Icon & Polished GTK4 `mypai-attention` (`T4`):**

    - **GNOME Notifications:** Strip all inference model labels (`Inference: <model>`) from base GNOME notifications (alongside deleting `status_pad.py`). Keep clean Freedesktop `-symbolic` icons (`resolve_desktop_icon`) and concise two-state GNOME 51.1 formatting.
    - **Native Freedesktop StatusNotifierItem Tray (`src/mypai/desktop/tray.py`, hosted in `mypai-desktop-bridge`):**
        - Implements `org.kde.StatusNotifierItem` + `com.canonical.dbusmenu` over existing `dbus-fast` (zero new daemon or GTK3 dependency).
        - Displays a clean monochrome Freedesktop symbolic icon in the GNOME top bar, dynamically switching icon state for `idle` / `attention_pending` / `urgent` / `dnd` / `recording` (dictation active).
        - Native DBusMenu items: `Attention Queue (N)`, `Work Board`, `Principal Chat`, `Screen Capture`, separator, `Routing: Auto | Desktop | Mobile | DND` (radio items), `Open WebUI`, `Dictate (Ctrl+Alt+Space)`.
        - Fails gracefully (logs once, never crashes bridge) if the GNOME Shell AppIndicator extension is disabled.
    - **Polished GTK4/Libadwaita `bin/mypai-attention` (`src/mypai/desktop/attention_gui.py`):**
        - Single-purpose Quick-Attention Queue (bespoke Mood tab deleted in `M0`), redesigned per the approved Wave 0 FigCraft wireframe: compact native Libadwaita cards (`Adw.PreferencesGroup` / clean card rows), symbolic urgency icons, quick routing mode pill in the `Adw.HeaderBar`, and clean inline A2UI / ask rendering ready for Phase 19 Bio-Feedback check-ins.

4. **Wayland Global Shortcuts & `handy.computer` Replacement (`src/mypai/desktop/shortcuts.py`, `src/mypai/desktop/dictation.py`, `src/mypai/desktop/hotkey_setup.py`):**

    - **Shortcut Registration Architecture:**
        - Primary: Native XDG `org.freedesktop.portal.GlobalShortcuts` session inside `mypai-desktop-bridge` (persisted across logins via GNOME portal store, visible in GNOME Settings → Keyboard).
        - Fallback / CLI helper: `bin/mypai-hotkey-setup` (`gsettings` `custom-keybindings`) updated to the exact same left-hand QWERTZ key map for headless/scripted registration if portal binding is declined.
    - **Locked Left-Hand German QWERTZ Key Map (zero `Q` window-close risk!):**

        | Shortcut | Action ID | Behavior |
        | :--- | :--- | :--- |
        | `Left Super + Left Shift + A` | `mypai-attention` | Open/focus native GTK4 `mypai-attention` |
        | `Left Super + Left Shift + S` | `mypai-capture` | Interactive GNOME portal screen capture (`mypai-capture`) |
        | `Left Super + Left Shift + W` | `mypai-board` | Open WebUI Work Board (`mypai-ui-open #/board`) |
        | `Left Super + Left Shift + D` | `mypai-chat` | Open WebUI Principal Chat (`mypai-ui-open #/chat`) |
        | `Left Super + Left Shift + X` | `mypai-sessions` | Open WebUI Sessions & Telemetry (`mypai-ui-open #/sessions`) |
        | `Ctrl + Alt + Space` | `mypai-dictation` | Toggle voice dictation (start/stop, media mute, STT+cleanup, Wayland auto-paste) |
        | *(Reserved for Phase 19)* `Left Super + Left Shift + Y` | *(unregistered in Phase 18)* | Reserved for Phase 19 generalized `(Bio)-Feedback` trigger |

    - **`Ctrl + Alt + Space` Media-Muting Dictation Pipeline (`src/mypai/desktop/dictation.py`):**
        1. **Start (Press 1):** Creates `0700` temp WAV under `$XDG_RUNTIME_DIR/mypai/dictation/`, snapshots active MPRIS players (`org.mpris.MediaPlayer2.Player` with `PlaybackStatus == "Playing"`) and pauses them, snapshots PipeWire `@DEFAULT_AUDIO_SINK@` mute state via `wpctl get-volume` and mutes it (`wpctl set-mute @DEFAULT_AUDIO_SINK@ 1`), switches SNI tray icon to recording state, and starts `pw-record --rate 16000 --channels 1 --format s16`. Hard safety cap (`max_duration_seconds: 180`) prevents runaway recording.
        2. **Stop (Press 2, or safety cap):** Terminates `pw-record` cleanly, **immediately restores** PipeWire sink mute state and resumes only MPRIS players that were playing before start (guaranteed inside `finally:` even on error/timeout/bridge shutdown).
        3. **Transcribe & Clean:** Posts recorded WAV to Gateway/Router `POST /v1/audio/dictations` (`sherpa-onnx` `:20090` → `tiny` `:20081` cleanup) and unlinks the temp WAV immediately in `finally:`.
        4. **Wayland Text Insertion:** Copies cleaned text to Wayland clipboard via `wl-copy`, then triggers a single `Ctrl+V` paste chord via XDG `org.freedesktop.portal.RemoteDesktop` (using persisted `0600` `restore_token`). If `RemoteDesktop` permission is not granted or unavailable, falls back seamlessly to clipboard-only + subtle desktop notification (`"Dictation copied — press Ctrl+V"`).
        5. **Forward-Compat Seam for Phase 19:** Keeps audio capture, `/v1/audio/dictations` transcription, and Wayland paste cleanly separated so Phase 19's Contextual Voice-Note Inbound Queue & mobile Syncthing audio watcher can plug directly into the same transcription client.

---

### 3.7 MCP-First MyPAI Skills & Docs Refresh (`T5`)

- Refactor `skills/mypai/SKILL.md`:
    - **Section 1:** Lead immediately with the **4-Server MCP Spine** (`principal`, `peers`, `workflow`, `local-tools`) and concise tool-first recipes (Work Board ops via `board_*`, host upgrades/restarts via `gateway_system_*`, Dagu workflows via `dagu_*`, local media/docs via `local-tools`, private LifeOS delegation via `peers` → `session:lifeos-ops`), directly addressing Antigravity's Work Board `ideas` feedback.
    - **Section 2:** Architecture, ports, auth/privacy boundaries, and daily CLIs (purging all retired `principal-mood`, `/v1/mood*`, `status_pad`, and `#/activity` references; documenting `#/sessions`, 4-mode routing, SNI tray, and `Ctrl+Alt+Space` dictation).
    - **Appendix (`skills/mypai/references/http-api.md`):** Move raw `/v1/*` HTTP curl reference and detailed endpoint payloads out of always-loaded `SKILL.md` into an on-demand reference file.
- Update `tests/test_mypai_skills.py` to assert MCP-first ordering, `references/http-api.md` linkage, zero retired Mood/StatusPad references, and valid `gemini/config/mcp_config.json` `figcraft` confinement flags.

---

## 4. Execution Wave Topology & Strictly Disjoint File Ownership

### Wave 0 — FigCraft Visual Design Gate (Coordinator / Design Pass)

- Generate `.figcraft` wireframes & headless PNG renders under `scratch/phase18-wireframes/` for all 6 redesigned surfaces and obtain Principal visual approval before launching Wave 1 UI workers (`T2`/`T3`/`T4`).

### `M0` — Clean Baseline, Bespoke Mood & StatusPad Purge, Migration `016` (Single-Threaded, Neon High)

- Commit clean spec lock + playbook/todo updates (`docs/phase18-design-spec.md`, `docs/phase-playbook.md`, `docs/todo.md`, `mkdocs.yml`).
- Execute the full bespoke Mood & `status_pad.py` legacy purge (Section 3.1) and land `src/mypai/gateway/migrations/016_phase18_telemetry_and_mood_purge.sql` + shared schema updates (`config/gateway.yml`, `src/mypai/gateway/config.py`, `src/mypai/gateway/schemas.py`, `src/mypai/gateway/ids.py`, `src/mypai/gateway/context.py`, `src/mypai/gateway/app.py`, `src/mypai/gateway/api.py`, `src/mypai/gateway/db.py`, `src/mypai/gateway/inbound.py`, `src/mypai/gateway/inbound_commands.py`, `src/mypai/gateway/card_renderer.py`, `src/mypai/mcp/workflow.py`, `mypai.yml`, `pyproject.toml`).
- Verify `make all && make docs` green and commit spotless `M0` `HEAD` before opening a fresh `/swarm` Coordinator session.

### Wave 1 — Five Strictly Disjoint Parallel `workspace: "share"` Tracks

| Track | Model Pin | Strictly Owned Files (`You own`) | Explicit `Do NOT touch` |
| :--- | :--- | :--- | :--- |
| **`T1` — Gateway Unified Telemetry, 4-Mode Routing & Cookie-Only Live Session Views** | **Neon High** | `src/mypai/gateway/telemetry.py`, `src/mypai/gateway/rpc_session_base.py`, `src/mypai/gateway/chat.py`, `src/mypai/gateway/sessions.py`, `src/mypai/gateway/presence.py`, `src/mypai/gateway/routing.py`, `src/mypai/gateway/overview.py`, `src/mypai/gateway/routes/telemetry.py`, `src/mypai/gateway/routes/ui.py`, `src/mypai/gateway/routes/principal_io.py`, `src/mypai/gateway/routes/sessions.py`, `tests/unit/test_phase18_telemetry_and_routing.py`, `tests/unit/test_telemetry_reaper.py`, `tests/unit/test_phase8_m1_core.py` | `web/*`, `src/mypai/inference/*`, `src/mypai/desktop/*`, `skills/*`, `gemini/*`, `mypai.yml`, `docs/*` |
| **`T2` — `local-router` SQLite `call_id` Linkage, DB/Idle Audit & Hierarchical Models UI** | **Neon High** | `src/mypai/inference/router.py`, `src/mypai/inference/router_ui.html`, `src/mypai/http_clients.py`, `src/mypai/cli/llm_call.py`, `src/mypai/cli/omp_call.py`, `src/mypai/cli/agy_call.py`, `src/mypai/cli/agy_telemetry.py`, `tests/unit/test_local_router.py`, `tests/unit/test_phase18_router_hierarchy.py` | `src/mypai/gateway/*`, `web/*`, `src/mypai/desktop/*`, `skills/*`, `gemini/*`, `docs/*` |
| **`T3` — WebUI Svelte 5 Redesign (HeaderBar, Unified Inbox, `#/sessions`, Shared Modal/Clock, Chat Trace & Inference Mirror)** | **Helium High** | `web/src/**`, `web/tests/**` | `src/mypai/**`, `skills/*`, `gemini/*`, `mypai.yml`, `docs/*` |
| **`T4` — Desktop Bridge (GSConnect Fix, SNI Symbolic Tray, GlobalShortcuts + `Ctrl+Alt+Space` Dictation) & Polished GTK4 `mypai-attention`** | **Neon High** | `src/mypai/desktop/gsconnect.py`, `src/mypai/desktop/tray.py` *(new)*, `src/mypai/desktop/shortcuts.py` *(new)*, `src/mypai/desktop/dictation.py` *(new)*, `src/mypai/desktop/bridge.py`, `src/mypai/desktop/attention_gui.py`, `src/mypai/desktop/hotkey_setup.py`, `src/mypai/gateway/formatting.py`, `tests/unit/test_gsconnect.py`, `tests/unit/test_desktop_bridge.py`, `tests/unit/test_attention_gui.py`, `tests/unit/test_phase18_desktop_ux.py` | `web/*`, `src/mypai/inference/*`, `src/mypai/gateway/{telemetry,presence,routing,overview,routes/*}.py`, `skills/*`, `gemini/*`, `docs/*` |
| **`T5` — MCP-First MyPAI Skills, `references/http-api.md` & Dev-Only `figcraft` MCP** | **Helium High / Flash** | `skills/mypai/SKILL.md`, `skills/mypai/references/http-api.md` *(new)*, `skills/sandbox-ctl/SKILL.md`, `omp/agent/skills/local-pim/SKILL.md`, `gemini/config/mcp_config.json`, `tests/test_mypai_skills.py` | `src/mypai/**`, `web/*`, `mypai.yml`, `docs/*` |

### Coordinator Integration & Wave 2 (`T6` Docs Sync)

- Coordinator merges `T1`–`T5`, updates any remaining manifest/packaging wiring (`mypai.yml`, `submodules/aur-packages/mypai-git/PKGBUILD` if binary roster changed), runs `make web-build && make all`, and enforces the Step 3 → 4 legacy-deletion & boundary-delta check.
- **Wave 2 (`T6`, Helium High / Flash):** Updates `docs/naming-and-contracts.md`, `docs/principal-gateway.md`, `docs/gateway-reference.md`, `docs/mcp-servers.md`, `docs/inference/router.md`, `docs/host-topology.md`, `docs/e2e-testing.md`, and `README.md` to reflect Phase 18 contracts cleanly (`make docs` with 0 warnings).

### Pre-Cutover Tier 2 Audit Gate & Step 4 Live Cutover

- Spawn a dedicated read-only **`security-arch-auditor`** worker over the fully merged tree (auditing `RemoteDesktop` auto-paste & PipeWire mic confinement, cookie-only `lifeos-ops` live trace isolation, `figcraft` MCP read/write root confinement, SQLite `call_id` header sanitization, and 100% completion of the Mood/StatusPad/ActivityView purge).
- Resolve all blocking findings, run `make all && make docs` + `make test-pg`, deploy via `gateway_system_upgrade` (`target="all"` or `mypai` + `local-inference`), and execute the cumulative `Phases 0 → 18` live E2E battery.

---

## 5. Explicit Legacy & Dead-Code Purge Checklist

Every item below MUST be deleted before Phase 18 sign-off (enforced at the Step 3 → 4 Coordinator merge gate and Tier 2 audit):

- [ ] `src/mypai/gateway/mood.py`, `mood_db.py`, `mood_schemas.py`, `mood_signal.py`, `routes/mood.py`
- [ ] `bin/principal-mood` (+ references in `mypai.yml`, `pyproject.toml`, `docs/naming-and-contracts.md`, `skills/mypai/SKILL.md`)
- [ ] `workflows/dagu/dags/morning-review.yaml` and `workflows/dagu/dags/evening-review.yaml` (and private-DAG allowlist refs)
- [ ] `web/src/components/MoodView.svelte`, `web/tests/mood.test.ts`, `#/mood` SPA route & mood store/API methods
- [ ] Bespoke Mood `Adw.ViewStack` page and `--mood` CLI/hotkey slot in `src/mypai/desktop/attention_gui.py` & `hotkey_setup.py`
- [ ] `tests/test_mood_{engine,routes,schemas,signal}.py` and mood assertions in `tests/test_phase16_unlocks.py`
- [ ] `mood_reviews` table dropped idempotently via `016_phase18_telemetry_and_mood_purge.sql`
- [ ] `src/mypai/gateway/status_pad.py` and `render_status_pad_png` in `src/mypai/gateway/card_renderer.py` (plus `status_pad_enabled` config/tests)
- [ ] `web/src/components/ActivityView.svelte` and `#/activity` standalone tab (merged into unified `#/attention`)
- [ ] Separate `Sessions` tab inside `SystemDrawer.svelte` (promoted to full-width `#/sessions` `SessionsView.svelte`)
- [ ] Separate `GW / LLM / Sig / Mob` header pills in `HeaderBar.svelte` (consolidated into single `Host` badge)
- [ ] Redundant `#searchInput` filter box in `src/mypai/inference/router_ui.html`
- [ ] `"connected"` and `"active"` false-positive tokens in `_TALKING_STATES` (`src/mypai/desktop/gsconnect.py`)
- [ ] `Inference: <model>` line in base GNOME notifications
- [ ] Raw HTTP-first ordering in `skills/mypai/SKILL.md` (moved to `skills/mypai/references/http-api.md`)

---

## 6. Verification & Closing-Gate Criteria

1. **Offline CI Gate (`make all && make docs && make test-pg`):**
    - `ruff`, `ty`, `ts-typecheck`, `web-check`, `web-test`, `pytest`, `bridge-test`, `test-pg` (`001 → 016` clean migration replay), and `mkdocs build --strict` (`0` warnings) all green.
2. **Tier 2 Security & Architecture Audit Gate:**
    - Read-only `security-arch-auditor` returns `PASS` with zero unresolved `P0`/`P1` findings across `RemoteDesktop` auto-paste, PipeWire mic cleanup, cookie-only `lifeos-ops` live traces, `figcraft` MCP confinement, and legacy purge completeness.
3. **Live Phase 18 Verification (after Principal-approved `gateway_system_upgrade`):**
    - **WebUI Visual & Interactive Audit:** Verify consolidated HeaderBar, Unified Inbox (`#/attention` grouped informs + pinned urgent + collapsible audit), full-width `#/sessions` (aligned flat/tree + last 5 finished agents + `local-router` drill-down + read-only Dagu & `lifeos-ops` live viewers), `HostDrawer` green/red badge + compact `Model → Agent` mirror, Chat `Split | Merged` live trace, and uniform `Modal.svelte` dismiss/status banners.
    - **Auth & Privacy Spot Checks:** Confirm `/ui/sessions/live/rpc/lifeos-ops` returns `401` to Bearer `PRINCIPAL_GATEWAY_TOKEN` and `200` with UI cookie; confirm `/v1/mood*` returns `404`; confirm `figcraft` MCP refuses paths outside `~/agent-shared/code/mypai`.
    - **`local-router` Live Audit & UI:** Confirm `local-router /healthz` 6/6 ok, `X-MyPAI-Call-Id` rows populate in SQLite, `:21080/ui` hierarchical `model → |_ agent` sorting works cleanly, and idle CPU usage stays near zero.
    - **Native GNOME & `handy.computer` Replacement:** Confirm GSConnect shows connected phone without false `IN CALL`, 4-mode routing switcher (`Auto | Desktop | Mobile | DND`) syncs live between WebUI and GNOME SNI symbolic tray icon, GNOME notifications show zero inference model label, `mypai-attention` opens cleanly via `Super+Shift+A`, left-hand QWERTZ shortcuts (`A/S/W/D/X`) trigger their surfaces, and `Ctrl + Alt + Space` mutes/pauses desktop media, records, restores media, transcribes via `/v1/audio/dictations`, and pastes/copies cleaned text cleanly.
    - **Cumulative `Phases 0 → 18` Regression Gate:** Re-run full [Live E2E Testing](../e2e-testing.md) battery, append permanent Phase 18 checks, record Phase 18 unlocked possibilities in [Backlog & TODO](../todo.md), archive `docs/phase18-design-spec.md` → `docs/archive/phase18-design-spec.md`, update [History & Decisions](../history.md), and commit cleanly.
