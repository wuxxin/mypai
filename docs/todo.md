# TODO & Research Backlog

Completed Phases 0–7 are archived in [History](history.md).

## Standing Contracts & Decisions from Completed Phases

- **Slim control plane:** every daemon must fit beside Strata's resident MoE; no Docker, JVM, or duplicate databases.
- **Gateway-centric I/O:** agents never speak to Signal directly; channel-neutral `/v1/{informs,approvals,asks}` routes unified principal I/O through `mypai-principal-gateway` (`:22085`).
- **Dagu owns schedules and cron:** `lifeos-workflows-tick`, per-minute `statusline-refresh`, and Linux pagers were retired from Pulse.
- **Live-upgrade rule:** all host upgrades and service restarts go through Principal Gateway (`POST http://127.0.0.1:22085/v1/system/{upgrade,restart}`, `X-MyPAI-Peers-Role: admin`, `Bearer $PRINCIPAL_GATEWAY_TOKEN`).
- **Phase Kickoff Protocol (Phases 8–10):** every phase begins with **(1) `/grill-me`** to lock in exact contracts, schemas, naming, and edge cases with the Principal, followed by **(2) `/swarm` + Coordinator execution** (fresh swarm session per phase, shared interfaces/migrations landed first, parallel `workspace: "share"` workers on disjoint modules, Coordinator-only merges, cumulative regression gates, and live upgrades).

### Model & Session Cadence (Remind Principal on Transitions)

When working through Phases 8–10 in Antigravity, **proactively remind the Principal before each transition** to switch models or open a fresh session:

| Stage | Model / Mode | When to Switch & Guardrails |
| :--- | :--- | :--- |
| **1. Phase Planning (`/grill-me`)** | **Neon High** (fresh session) | Keep full frontier reasoning on every turn until schemas, APIs, naming, and edge cases are locked into a plan artifact. |
| **2. Single-Threaded Refactors / Prep** (e.g. `Phase 8 M0`) | **Orchestrator** (switch right after `/grill-me`) | Uses heavy Planner + fast Executor submodels inside one thread. Commit when `make all && make docs` is green, then start a **fresh session** before parallel feature waves. |
| **3. Parallel Feature Waves (`/swarm`)** | **Neon High** (Coordinator) + explicit worker models | **Never start `/swarm` while on `Orchestrator`** (workers inherit the coordinator's model by default). Explicitly pin core backend workers to **Neon High** and UI/docs/mechanical slices to **Hydrogen High** / **Flash**. |
| **4. Merge, Live Upgrade & Closing Gate** | **Neon High** (Coordinator only) | Only the Coordinator merges worktrees, runs `make all && make docs`, calls `POST /v1/system/upgrade`, verifies `Phases 0 → N`, archives to [History](history.md), and commits. |

---

## Phase 8 — Unified Principal I/O, A2UI, Signal Rich Features & Multi-Surface Chat

**Locked Design Spec:** [Phase 8 Design Spec](phase8-design-spec.md) (`M0` completed & live).

**Phase Kickoff:** Start fresh on **Neon High** → run **`/grill-me`** → **remind Principal to switch to `Orchestrator`** for sequential `M0` (`api.py`/`routing.py`/`ui_templates.py` split) → **remind Principal to open a fresh `Neon High` session** for parallel **`/swarm` + Coordinator** waves across `M1`–`M4`.

### Unified Principal I/O Contract

All agent-to-principal communication consolidates onto three orthogonal, channel-neutral resources (retiring `v1/notifications` and absorbing `v1/conversations/start` into `v1/informs`):

| Primitive | Endpoint / MCP / CLI | Purpose | Lifecycle & Interaction |
| :--- | :--- | :--- | :--- |
| **Inform** | `POST /v1/informs` / `principal_inform` / `bin/principal-inform` | One-way or interactive notices, digest/review seeds, idea triage cards, media/attachments | Tiers (`work_complete` \| `alert` \| `info`), modes (`none` \| `confirm` 👍/👎 \| `reactions` emoji→action), optional `follow_up`/`seed`, cross-channel `read_at` sync, optional `unread_timeout_seconds` callback |
| **Ask** | `POST /v1/asks` / `principal_ask_question` / `bin/principal-ask` | Structured single/multi-question prompts & interactive A2UI forms (`<form>`, `<booldeck>`) | Default `on_timeout="park"`, `max_parked_seconds=null`; resumes caller via `daemon.sock` push / watch |
| **Approval** | `POST /v1/approvals` / `principal_ask_approval` / `bin/principal-approval` | Single-item security gates (never pooled) | Soft-wait → auto-park (`on_timeout="park"`, parked never approves, fail-closed `max_parked_seconds` default `86400`), or `on_timeout="expire"` for strict/`HIGH-RISK` gates (`preflight_digest` TOCTOU re-check) |

Routing channels are strictly **`auto | messenger | desktop`**. `:22085/ui` is the always-synced SSE control plane (not a delivery sink that drops alerts when tabs are closed).

### Roadmap Overview

| Milestone | Scope | Size | Est. Budget | Depends On |
| :--- | :--- | :---: | :---: | :--- |
| **`M0`** | Pre-Swarm Gateway Modularization (`api.py` → `routes/`, `routing.py` split, `ui_templates.py` → `ui_assets/`) | **M** | ~0.40 window | Phase 7 `Gate` |
| **`M1`** | Unified `v1/informs`, Channel Routing, Unified Lifecycle Engine & Event-Driven Desktop Bridge (`bridge.py` split) | **L** | ~0.70 window | Phase 8 `M0` |
| **`M2`** | Unified `UiSurface` A2UI Renderer, Shared Pillow PNG Renderer & Native GNOME Status Pad | **M–L** | ~0.65 window | Phase 8 `M1` |
| **`M3`** | Signal Rich Features (`edit_timestamp`, Read Sync, Reactions/Quotes, `link_preview`, Native Media; `router.py` split) | **M** | ~0.50 window | Phase 8 `M1`–`M2` |
| **`M4`** | Multi-Surface `principal-chat` (Signal + WebUI + Terminal) & Unpolluted Restart Continuity (`chat.py` split) | **M** | ~0.55 window | Phase 8 `M1` |
| **Gate** | Phase 8 Cumulative Regression Gate (`Phases 0 → 8`) | **S** | ~0.25 window | Phase 8 `M0`–`M4` |

---

### Phase 8 `M0` — Pre-Swarm Gateway Modularization (`M`, ~0.40 window, depends on Phase 7 `Gate`)

Zero-behavior-change structural split of the 3 swarm-blocking Gateway monoliths so parallel `/swarm` workers across Phases 8 & 9 own disjoint modules with minimal merge conflicts (all existing unit/TS tests stay green as the safety net):

- [x] **Split `src/mypai/gateway/api.py` (1,917 L) into `routes/` + `schemas.py`:**
  - Extract Pydantic request/response models into `src/mypai/gateway/schemas.py` and replace the 1,506-line nested `create_http_app()` closures with a typed `GatewayContext` dataclass passed to focused route builders under `src/mypai/gateway/routes/{auth,ui,principal_io,sessions,system}.py`, leaving `api.py` as a ~216-line app assembler.
- [x] **Split `src/mypai/gateway/routing.py` (1,820 L) by responsibility:**
  - Extract `DesktopBridgeClient` → `src/mypai/gateway/desktop_client.py`, stateless `peer-controller` delegation & verdict parsing → `src/mypai/gateway/delegation.py`, and atomic `system_ops` approval dispatch → `src/mypai/gateway/system_dispatch.py`, leaving `routing.py` as clean routing orchestration ready for `informs.py` and `lifecycle.py` in `M1`.
- [x] **Extract `src/mypai/gateway/ui_templates.py` (1,605 L raw string) into static `ui_assets/`:**
  - Move inline HTML, CSS, and JS out of Python triple-quoted strings into packaged files under `src/mypai/gateway/ui_assets/{login.html,index.html,styles.css,js/{app,sse,requests,sessions,activity,host}.js}` (ready for `a2ui.js`, `chat.js`, and `board.js` in Phase 8/9), served cleanly with cache-busting asset hashes (`ui_assets.py`).
  - Also completed in `M0` (pulled forward from Phase 9 `M1`): moved `omp/agent/extensions/` → `src/omp-extensions/`, moved `bin/claude-shim.py` → `src/mypai/cli/claude_shim.py` + thin `bin/claude-shim` launcher, renamed `ui.py` → `overview.py` / `router.py` → `inbound.py` / `formatting.py` (`format_for_desktop`), and purged dead `M0` shims (`rpc_process.py`, `on_approval_resolved()`, `MYPAI_SESSION_APPROVER`, `OMP_PRINCIPAL_APPROVALS`, `a2ui` alias, `StubChatController` prod fallback).
- **Upgrade & verify:** Run `make all` & `make docs` (100% green, zero behavior change); optionally deploy via `POST /v1/system/upgrade` (`target="mypai"`) and confirm `:22085/ui`, `/dagu/`, and SSE behave identically.

---

### Phase 8 `M1` — Unified `v1/informs`, Channel Routing, Unified Lifecycle Engine & Event-Driven Desktop Bridge (`L`, ~0.70 window, depends on Phase 8 `M0`)

- [ ] **Clean-break API & tool unification (`POST /v1/informs`):**
  - Replace `POST /v1/notifications` and `POST /v1/conversations/start` with `POST /v1/informs` (`GET /v1/informs`, `DELETE /v1/informs/{id}`, `POST /v1/informs/{id}/read`), `principal_inform` in `principal-mcp`, and `bin/principal-inform` / `bin/workflow-inform` in one clean sweep (no dual-source legacy aliases).
  - Replace `principal_deferred_notifications` with a first-class **`principal_informs`** Postgres table storing: `tier` (`work_complete` globally switchable via config/UI | `alert` | `info`), `interaction_mode` (`none` | `confirm` 👍/👎 | `reactions` custom emoji→action map), optional `follow_up` / `conversation_seed`, `attachments`, `target_channel`, `delivery_status`, `read_at`, `read_channel`, `unread_timeout_seconds`, and `on_unread_timeout` (`callback` | `escalate_messenger` | `noop`).
- [ ] **Unified Smart Request Lifecycle (`approvals`, `asks`, `informs`):**
  - Build one shared timeout/reaper engine across all three primitives with explicit `on_timeout: "park" | "expire"` and `max_parked_seconds: int | null` on approvals & asks, plus `unread_timeout_seconds` callback/escalation on informs (single migration, zero double rework).
- [ ] **Channel taxonomy (`auto | messenger | desktop`), sticky `auto` & DND/silent-hours auto-flush:**
  - Separate passive desktop presence (mouse/idle) from `last_interaction_channel` (last real approval, ask, chat turn, or inform reaction/read) so `auto` stays sticky on `messenger` after messenger activity instead of flipping on mouse movement.
  - Add optional `target_channel: "auto" | "messenger" | "desktop"` (defaults to `auto`); explicit `target_channel` still respects DND and mobile silent hours unless `tier == "alert"` or `risk == "high"`. Return explicit `routing_target` + `reason` (`desktop_present | sticky_messenger | channel_requested | dnd_deferred | alert_bypass`).
  - Auto-flush queued items when DND / silent hours lift: Desktop DND off → deliver waiting Desktop notifications; mobile silent hours disabled/ended → send unread informs to Messenger plus a clickable open approvals/asks summary card.
  - Cross-channel read clearing: marking an inform read on Desktop, WebUI, or Messenger sets `read_at` and immediately closes any open GNOME notification via `CloseNotification`.
- [ ] **Eliminate 5 s polling in `mypai-desktop-bridge`, modularize D-Bus backend & add Desktop/WebUI attachments:**
  - Extract `DesktopDbusBackend` from `src/mypai/desktop/bridge.py` into `src/mypai/desktop/dbus_backend.py` while replacing `_presence_loop()` (`5s` `gsettings` subprocess spawn + D-Bus poll) with pure event-driven D-Bus (`ScreenSaver.ActiveChanged`, `Gio.Settings` `changed::show-banners`, Mutter `IdleMonitor.AddIdleWatch` / `AddUserActiveWatch`); fix `is_desktop_available()` to honor the `active` flag.
  - Add attachment parity across Desktop and `:22085/ui` (files, images, audio, video): Desktop notifications render a thumbnail preview (`image-path`) when 1 image is attached and open attachments with the default viewer on click (clicking marks the inform read).
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); unit-test sticky `messenger` routing, explicit `target_channel` under DND vs. alert bypass, unified lifecycle timeouts/ceilings, cross-channel read clearing, zero-polling D-Bus presence transitions, and Desktop/WebUI attachment rendering; run `make all` & `make docs`.

---

### Phase 8 `M2` — Unified `UiSurface` A2UI Renderer, Shared Pillow PNG Renderer & Native GNOME Status Pad (`M–L`, ~0.65 window, depends on Phase 8 `M1`)

- [ ] **Canonical `UiSurface` schema & zero-XSS `:22085/ui` renderer ([A2UI Design Notes](a2ui-design-plan-notes.md)):**
  - Define one canonical `UiSurface` JSON schema (`src/mypai/gateway/ui_surface.py`) with a strict allowlist DOM renderer in `:22085/ui` (`card`, `section`, `text`, `badge`, `kv_table`, `list`, `choice_group`, `text_input`, `toggle`, `action_bar`, `divider`; zero `innerHTML` on untrusted strings; unknown types fail closed to compact read-only plain text).
  - Render interactive `UiSurface` forms in `Approvals & Questions` (`POST /ui/actions` validation + `409 Conflict` on already-resolved/expired records), non-interactive read-only `UiSurface` cards in `Activity` (stripping interactive controls), and reusable Evidence Pack header cards for Phase 9 Work Board.
- [ ] **`omp` `<form>` & `<booldeck>` → `UiSurface` bridge:**
  - Extend `src/mypai/gateway/form_bridge.py` and `PrincipalIoExtension.ts` so multi-question `omp` `<form>` and `<booldeck>` asks translate to standard `toggle` / `choice_group` `UiSurface` primitives (zero custom swipe-widget bloat) while preserving GNOME Libadwaita and Signal fallbacks.
- [ ] **Shared pure-Python Pillow PNG card renderer (`src/mypai/gateway/card_renderer.py`):**
  - Build one lightweight Pillow PNG renderer (zero headless browser) rendering any `UiSurface` or status summary to a crisp PNG, reused across Signal preview cards (`M3`), Desktop single-image previews, and the GNOME status pad.
- [ ] **Native GNOME resident status-pad notification (zero GNOME Shell extension):**
  - Maintain one resident notification (`resident: true`, `expire_timeout: 0`, updated in place via `replaces_id`) on the GNOME notification pad displaying a Pillow-rendered badge card (waiting `informs`, `approvals`, `asks`, active sessions, inference state) and up to 3 buttons (`Open UI`, `Unpark / Review`, `DND Toggle`).
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); unit-test XSS rejection, `409` idempotency, `<form>`/`<booldeck>` → `UiSurface` round-trip, Pillow PNG output, and GNOME resident status-pad in-place updates; run `make all` & `make docs`.

---

### Phase 8 `M3` — Signal Rich Features & Cross-Channel Sync (`M`, ~0.50 window, depends on Phase 8 `M1`–`M2`)

- [ ] **In-place edits (`edit_timestamp`) & non-destructive read sync:**
  - Wire `/v2/send` `edit_timestamp` in `SignalChannel` so Approvals and Asks resolved via `:22085/ui`, Desktop, or `peer-controller` update the original Signal message in place (`✅ Approved via UI`, `❌ Denied`).
  - Parse inbound Signal `receiptMessage` events to mark `principal_informs.read_at` and close corresponding GNOME notifications.
  - Reflect Desktop/WebUI reads on Signal via configurable `signal.inform_read_action: edit | react | none` (default `edit`, appending `✓ Read` in place rather than leaving `remoteDelete` tombstone bubbles).
- [ ] **Reactions, disambiguation, reply-to-original subquests & `router.py` split:**
  - Extract Signal slash-command dispatch from `src/mypai/gateway/router.py` into `src/mypai/gateway/router_commands.py` as part of adding inbound reaction, quote, and read-receipt handling.
  - Track Signal message timestamps for all `inform`, `ask`, and `approval` deliveries.
  - Parse inbound `reactionMessage`: 👍 / 👎 (on `confirm` informs) or configured emoji keys (on `reactions` informs) act as a one-tap acknowledge/trigger and disambiguate when multiple informs are pending.
  - When a 👍-triggered follow-up subquest completes and offers a next step, send it quoting (`dataMessage.quote`) the original message for clean async thread continuity.
- [ ] **Rich previews & native `signal-cli` capabilities:**
  - Expose `link_preview` (`url`, `title`, `description`, `thumbnail_path` / Pillow `base64_thumbnail`) and standalone `render_preview_card` PNG `base64_attachments` on `POST /v1/informs` and `SignalChannel.send_message()`.
  - Wire JSON-RPC `--voice-note` (native waveform player), `view_once` (one-time sensitive images), `--no-urgent` (quiet delivery), and inbound `dataMessage.previews` / `mentions` in `parse_signal_envelope()`.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); verify live Signal delivery of clickable `link_preview` with Pillow thumbnail, standalone `UiSurface` PNG card, `edit_timestamp` resolution update, inbound read-receipt → GNOME close, 👍 reaction subquest + quoted follow-up, and `--voice-note`; run `make all` & `make docs`.

---

### Phase 8 `M4` — Multi-Surface `principal-chat` & Unpolluted Session Restart Continuity (`M`, ~0.55 window, depends on Phase 8 `M1`)

- [ ] **Single shared `principal-chat` across Signal, `:22085/ui` & terminal:**
  - Expose the single `principal-chat` RPC session identically across Signal, a new `:22085/ui` `Chat` tab (SSE-streamed responses + attachment upload/preview), and a thin `bin/mypai-chat` terminal CLI.
  - Tag every turn in `principal_chat_turns` with `source_channel: signal | ui | terminal` so all surfaces share one time-sorted interleaved timeline with zero split-brain or duplicate VRAM.
- [ ] **Unpolluted session restart context, `chat.py` split & `omp` history-recall skill:**
  - Split `src/mypai/gateway/chat.py` (1,218 L) by extracting RRF recall, turn persistence, summary/orphan reconciliation, and `<gateway-context>` building into `src/mypai/gateway/chat_memory.py` and RPC form-bridge handling into `src/mypai/gateway/chat_forms.py`.
  - Strictly separate injected ephemeral `<gateway-context>` preambles from persisted `principal_chat_turns` and `_summary_prompt()` / summary embeddings so auto-gathered gateway data never pollutes long-term memory or embeddings.
  - On idle restart, inject: (1) compact summary/RRF recall of prior decisions, facts, tasks, and open threads, (2) easily consumable timestamped gateway `inform`/event feed for the last `X` hours, (3) last principal input + assistant output, and (4) `previous_session_id` pointer.
  - Ship a dedicated `omp` history-lookup skill teaching `principal-chat` how to inspect the replaced previous session transcript efficiently when context is missing.
- [ ] **`inform`-to-chat handoff:**
  - When the principal replies to an `inform` (e.g. morning review from a Dagu cron), inject its full content into the next `principal-chat` turn and mark it read across all channels and feeds.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); test interleaved turns across Signal + `:22085/ui` + `bin/mypai-chat`, verify idle restart injects `<gateway-context>` without polluting `principal_chat_summaries` embeddings, and verify `inform` reply handoff; run `make all` & `make docs`.

---

### Phase 8 Closing Gate — Cumulative Regression Gate (`S`, ~0.25 window)

- [ ] Re-run full `Phases 0 → 8` checks (`sandbox-ctl`, `local-tools-mcp`, `peers-mcp`, unified `/v1/{informs,approvals,asks}`, event-driven Desktop bridge + GNOME status pad, `UiSurface` A2UI + Pillow PNG cards, Signal rich sync/reactions/quotes, multi-surface `principal-chat`, `Dagu` + `workflow-mcp`, `make all`, `make docs`).
- [ ] Archive completed Phase 8 summary into [History](history.md).

---

## Phase 9 — Dagu Modernization, `llm-call` Telemetry & Unified Principal Work Board

**Phase Kickoff:** Start fresh on **Neon High** → run **`/grill-me`** → stay on **Neon High** (Coordinator, pinning worker models explicitly) for **`/swarm`** (Wave 1: `M1` wrappers / `codex-shim` / telemetry / DAGs; Wave 2: `M2`+`M3` Work Board + `peers-mcp` delegation to local `lifeos`).

Detailed Work Board architecture, Postgres DDL, 3-layer guardrails, and Evidence Pack specifications live in [Principal Work Board Plan Notes](principal-work-board-plan-notes.md).

### Roadmap Overview

| Milestone | Scope | Size | Est. Budget | Depends On |
| :--- | :--- | :---: | :---: | :--- |
| **`M1`** | Dagu v2.x Upgrade, Clean Wrappers (`llm-call`, `codex-shim`, `local-media`), `src/` Layout Cleanup & One-Off Telemetry | **M–L** | ~0.65 window | Phase 8 `M1` |
| **`M2`** | Principal Work Board Foundation, 7-Queue Dagu Topology, Stage DAGs & JIT Dispatcher | **M–L** | ~0.65 window | Phase 9 `M1` |
| **`M3`** | Evidence Packs (`diff2html`), `:22085/ui` Work Board Tab, LifeOS Ideas & Signal Harvesting | **M–L** | ~0.65 window | Phase 9 `M2`, Phase 8 `M2`–`M3` |
| **Gate** | Phase 9 Cumulative Regression Gate (`Phases 0 → 9`) | **S** | ~0.25 window | Phase 9 `M1`–`M3` |

---

### Phase 9 `M1` — Dagu v2.x Upgrade, Clean Wrappers, `src/` Layout Cleanup & One-Off Turn Telemetry (`M–L`, ~0.65 window, depends on Phase 8 `M1`)

- [x] **Consolidate all source under `src/` (`src/omp-extensions/` & `claude_shim.py` completed in Phase 8 `M0`; remaining `codex_shim.py` & `llm_call.py` below):**
  - Done in Phase 8 `M0`: `omp/agent/extensions/` → `src/omp-extensions/` and `bin/claude-shim.py` → `src/mypai/cli/claude_shim.py` + thin `bin/claude-shim` launcher. Remaining here: move/place `codex_shim.py` & `llm_call.py` under `src/mypai/cli/` with thin `bin/` launchers.
- [ ] **Dagu v2.x upgrade & native structural adoption:**
  - Review Dagu changelog (<https://docs.dagu.sh/overview/changelog>) and schema (<https://github.com/dagucloud/dagu/blob/main/README_SCHEMA.md>); upgrade `dagu` (`2.28.1` → latest v2.x) and adopt native structural features (`defaults`, `preconditions`, `handler_on`, `approval:` gates, sub-DAGs) while keeping LLM/service calls cleanly behind wrappers.
- [ ] **Clean CLI wrapper layer (zero raw LLM/service HTTP calls in DAGs):**
  - Ship `bin/llm-call` (stateless single-turn LLM wrapper: `--local|--cloud`, `--model`/`--role`, `--source`, `--parent-call-id`, `--json-schema`, `--image`) and `bin/local-media` (`transcribe`, `speak`, `embed`, `image`).
  - Ship **`bin/codex-shim.py`** (installed to `~/.local/bin/codex` across host, `mypai-dagu-local`, and `local-lifeos` sandboxes) in the exact **`bin/claude-shim.py` architectural pattern**: backs the LifeOS `runCodexOnSubscription` `codex exec` surface (`--model`, `-c model_reasoning_effort`, `--sandbox read-only`, `--skip-git-repo-check`, `--ephemeral`, `--cd`, `-o <finalFile>`, `-i <img>`, stdin prompt) through isolated fail-local `omp -p` (`--no-session --no-skills --no-rules --no-title --no-judge --no-spotlight --only-mcp=local-tools --no-extensions --no-context-files --profile=isolated --mode=json`, mapping `CROSS_VENDOR.openai*` onto `$LIFEOS_TOOLS_MODEL_NAME` and emitting turn telemetry — never making raw ad-hoc `:21080` HTTP calls), alongside synthetic `$HOME/.codex/auth.json` (`{"auth_mode":"chatgpt","tokens":{"access_token":"local-router"}}`) so `REVIEW/Review.ts:125` (`weekly-review`) runs 100% on-host.
  - Standardize `--source` and `--parent-call-id` across `llm-call`, `omp-call`, `agy-call`, `claude-shim.py`, and `codex-shim.py`.
  - Refactor all 11 existing DAGs (`multimodal-ingest`, `daily-digest`, `evening-review`, `weekly-review`, `monthly-review`, etc.) to replace raw `http`/`jq` calls to `:21080` and `:22085` with `llm-call`, `local-media`, and `principal-inform`.
- [ ] **Ephemeral / one-shot turn telemetry & call-tree view:**
  - Add best-effort fire-and-forget `POST /v1/telemetry/turns` (`<=1s` timeout, never blocks or fails callers) backed by a TTL `principal_turn_telemetry` Postgres table, plus optional `X-MyPAI-Call-Id` catch-all emission on `:21080` for any unwrapped local stragglers.
  - Surface `oneoffs` and an optional switchable originating call-tree view (`parent_call_id`) in the `:22085/ui` `Sessions` tab without hampering LifeOS, `OmpHooksBridge`, or host latency.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); verify upgraded Dagu server/worker + `/dagu/` proxy + MCP, verify `bun ~/.claude/LIFEOS/REVIEW/Review.ts weekly --dry-run` (zero `error:` field) + manual Dagu `weekly-review` run + `Review.ts list`, run refactored DAGs (`multimodal-ingest`, `daily-digest`), confirm one-off turns & call trees appear in `:22085/ui`, and run `make all` & `make docs`.

---

### Phase 9 `M2` — Principal Work Board Foundation, 7-Queue Dagu Topology, Stage DAGs & JIT Dispatcher (`M–L`, ~0.65 window, depends on Phase 9 `M1`)

- [ ] **Postgres SoT schema & Gateway Board API:**
  - Add migration for `board_cards`, `board_evidence_packs`, and `board_events` with `LOCAL`/`CLOUD` lane `CHECK` constraints (`chk_lane`, `chk_runner_lane`; only the Principal may downgrade `LOCAL -> CLOUD`).
  - Expose internal guard routes (`/internal/board/cards/{id}/authorize-stage`, `/internal/board/cards/{id}/stage-complete`) and public `/v1/board/*` CRUD, reorder, promote, lane-change, and park endpoints.
- [ ] **7-queue Dagu topology (zero cron starvation):**
  - Update `workflows/dagu/config.yaml` with 7 queues: `cron-local` (0-LLM housekeeping crons: `lifeos-vigil-tick`, `lifeos-cost-aggregation`, `lifeos-proposal-gc`, `lifeos-state-log-pruning`), `intake-local` (`1`), `exec-local` (`1`, single-GPU mutex for `plan/build/verify-local`, `daily-digest`, `multimodal-ingest`), `plan-cloud` (`3`), `build-cloud` (`3`), `verify-cloud` (`3`), and `ship-serial` (`1`).
- [ ] **8 stage DAGs & 3-layer safety guardrails:**
  - Implement `intake-local`, `plan-local`, `build-local`, `verify-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, and `ship-serial` with mandatory stage tokens (`CARD_ID`, `PLAN_ID`, `BUILD_COMMIT_SHA`, `APPROVAL_ID`) and fail-fast `<100ms` Step 1 `guard_ready` checks.
  - Implement the Gateway JIT Dispatcher loop (`FOR UPDATE SKIP LOCKED`, event-driven wake-up on `stage-complete` + 10 s reconciliation fallback, strict `exec-local` priority `verify > build > plan`, hard refusal to dispatch `LOCAL` cards to `*-cloud`).
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); run fail-fast unit/integration tests proving cross-lane refusal, out-of-order rejection, `exec-local` depth `<= 1`, non-starvation of `cron-local`, and clean crash reconciliation; run `make all` & `make docs`.

---

### Phase 9 `M3` — Evidence Packs (`diff2html`), `:22085/ui` Work Board Tab, LifeOS Ideas & Signal Harvesting (`M–L`, ~0.65 window, depends on Phase 9 `M2` & Phase 8 `M2`–`M3`)

- [ ] **Evidence-first verification & `diff2html` artifacts:**
  - Implement two-step `verify-local` / `verify-cloud`: (1) deterministic verification (tests, linters, schema checks, `git diff` → `diff2html-cli` side-by-side `diff.html`), and (2) fresh-context verifier LLM outputting per-criterion `PASS | FAIL | UNVERIFIED` JSON under `/var/lib/mypai/work/<card_id>/evidence/<attempt_no>/`.
- [ ] **Unified `Work Board` tab in `:22085/ui` & Signal triage:**
  - Add `Work Board` tab to `:22085/ui` (`Ideas | Backlog | Planning | Building | Review | Done` + persistent `Parked` shelf, `LOCAL`/`CLOUD` badges, WIP caps, `UiSurface` Evidence Pack summary card + collapsed read-only `diff.html` `<iframe>`, actions `Promote`, `OK Plan`, `Ship`, `Request Changes`, `Park`).
  - Wire Signal interactive `inform` notifications for high-priority `Needs Plan OK` and `Review` gates.
- [ ] **LifeOS idea-bubbling & cross-harness signal harvesting:**
  - Wire LifeOS bubbled-up ideas into Work Board `Ideas` (`source="lifeos"`, `lane="LOCAL"`) surfaced via batched interactive `inform` (👍 Promote / 👎 Dismiss or daily/weekly digest — no mid-day spam).
  - Extend nightly `lifeos-memory-consolidation` on `local-lifeos` to harvest bounded non-ephemeral Gateway events, completed board cards, and `OmpHooksBridge` transcripts into LifeOS learning patterns and candidate `Ideas` cards (zero extra live daemon; preserves cloud privacy boundary).
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="mypai"`); walk one `LOCAL` card and one `CLOUD` card end-to-end (`Ideas → Backlog → Plan → Build → Verify Evidence Pack → Review → Ship → Done`), verify batched LifeOS idea triage + nightly signal harvesting, and run `make all` & `make docs`.

---

### Phase 9 Closing Gate — Cumulative Regression Gate (`S`, ~0.25 window)

- [ ] Re-run full `Phases 0 → 9` checks (`sandbox-ctl`, `local-tools-mcp`, `peers-mcp`, Principal Gateway + `:22085/ui` + Work Board + `oneoffs` telemetry, Dagu v2.x + 7 queues + `llm-call` wrappers + `workflow-mcp`, LifeOS idea intake & consolidation, `make all`, `make docs`).
- [ ] Archive completed Phase 9 summary into [History](history.md).

---

## Phase 10 — Confined Local Inference, Sandbox Tightening, Strata `0.2.31`, Model Lineup & Streamlined Voice

**Phase Kickoff:** Start fresh on **Neon High** → run **`/grill-me`** → switch to **Orchestrator** for single-track confinement/Strata work or **Neon High** Coordinator for **`/swarm`** slices (keeping live systemd/Strata upgrades Coordinator-only).

### Roadmap Overview

| Milestone | Scope | Size | Est. Budget | Depends On |
| :--- | :--- | :---: | :---: | :--- |
| **`M1`** | `sandbox-ctl` Resource Limits, Confined `local-inference.yml`, Non-Polling `:21080/ui` & `:22085/ui` Telemetry | **L** | ~0.70 window | Phase 7 `M2` |
| **`M2`** | Full 4-Manifest Sandbox Tightening Audit (`mypai`, `signal`, `syncthing`, `local-inference`) & Strata `0.2.31` Upgrade | **M** | ~0.50 window | Phase 10 `M1` |
| **`M3`** | Model Lineup (`Nanbeige4.3-3B` Tiny/Judge, iGPU FIM, `Swift-Qwen4-35B-A3B` Eval) & Streamlined Voice (`Parakeet V3` / `PocketTTS`) | **M** | ~0.55 window | Phase 10 `M1`–`M2` |
| **Gate** | Phase 10 Cumulative Regression Gate (`Phases 0 → 10`) | **S** | ~0.25 window | Phase 10 `M1`–`M3` |

---

### Phase 10 `M1` — `sandbox-ctl` Resource Limits, Confined `local-inference.yml`, Non-Polling `:21080/ui` & `:22085/ui` Telemetry (`L`, ~0.70 window, depends on Phase 7 `M2`)

- [ ] **`sandbox-ctl` resource-limit knobs:** Add optional `limit_memlock`, `limit_as`, `limit_data`, and `limit_rss` directives to `sandbox-ctl` v2 `services:` so GPU/HIP inference engines run cleanly inside confined sandboxes.
- [ ] **Code migration & confined `local-inference.yml`:**
  - Move `local-router.py`, `local-router-ui.html`, `strata-launcher.py`, `kokoro-ctl.py`, and active engine configs out of `submodules/agents-shared` into `mypai`.
  - Create declarative `local-inference.yml` (`local-inference.{slice,target}`, **confined `services:`** with zero real-`$HOME` visibility, `hardware: true`, `ipc_share: true`, RO `/opt/rocm` + `/data/public/machine-learning`, RW NVMe spill dir, and exposed `$XDG_RUNTIME_DIR` marker dir for `strata-reclaimed`) covering router `:21080`, Strata `:20080`, embed `:20082`, rerank `:20086`, STT `:20090`, TTS `:20095`, and image `:20100`.
  - Wire `target="local-inference"` into Principal Gateway `/v1/system/{upgrade,restart}`.
  - Preserve and re-verify S3 sleep hook (`/usr/lib/systemd/system-sleep/local-chat-strata.sh` + `SIGUSR1` spill-then-clear + `/run/user/<uid>/strata-reclaimed`).
- [ ] **Non-polling `local-router.py` GUI (`:21080/ui`):**
  - Default `refreshInterval` to **Off (Manual)** (never destroying/rebuilding charts when idle), add lightweight SSE `/v1/events` push on request completion or backend health flip, and keep 10 s / 30 s as opt-in.
- [ ] **Complete `:22085/ui` `Processes` & `Inference` tabs:**
  - Parameterize `mypai-desktop-bridge` inspector (`src/mypai/desktop/inspector.py`) to report `local-inference.target` units, `local-inference.slice` process tree, live GPU VRAM & junction temperature, S3 sleep hook state, and `:21080` backend/model/slot telemetry.
- **Upgrade & verify:** Stop legacy `local-inference.sh` units; run `POST /v1/system/upgrade` (`target="local-inference"` and `target="mypai"`); verify all `:21080` endpoints, S3 suspend/resume VRAM reclaim, non-polling `:21080/ui`, and `:22085/ui` `Processes` + `Inference` tabs; run `make all` & `make docs`.

---

### Phase 10 `M2` — Full 4-Manifest Sandbox Tightening Audit & Strata `0.2.31` Upgrade (`M`, ~0.50 window, depends on Phase 10 `M1`)

- [ ] **Full sandbox tightening audit (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`):**
  - Audit every sandboxed service and profile to guarantee **zero real-`$HOME` visibility** and minimal mounts/capabilities.
  - Drop unused inherited capabilities on `mypai.yml` services (e.g. remove `audio`, `hardware`, and `pid_share` from services like `mypai-dagu` that do not need them); audit whether `syncthing.yml` config/state mounts can tighten further into `persistent_home`.
  - Add automated sandbox-confinement regression tests.
- [ ] **`submodules/aur-packages` Strata `0.2.31.r99.ga88dd18` upgrade:**
  - Regenerate `strata-version-commit.patch` and `strata-clear-cache.patch` via the snapshot-chain workflow at `0.2.31.r99.ga88dd18`.
  - Enable `-DSTRATA_HIP_WAVE32_KERNELS=ON` and add standalone `strata-q4-lite` (`-DQ4LITE_HIP=ON`, `gfx1030;gfx1100`); skip `strata-ling32` unless needed later.
  - Build, verify (`strata --version`, zero `libggml`/`libllama` linkage, `CLEAR_CACHE` strings, `namcap`), install, and commit `research/strata-status*` + `scripts/update-strata-status.py` in `submodules/aur-packages`.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="all"`); verify every sandbox passes confinement checks and Strata `0.2.31` serves + survives S3 sleep cleanly; run `make all` & `make docs`.

---

### Phase 10 `M3` — Model Lineup & Streamlined Voice (`M`, ~0.55 window, depends on Phase 10 `M1`–`M2`)

- [ ] **iGPU tiny utility & fast judge (`Nanbeige/Nanbeige4.3-3B` GGUF, `:20081`):**
  - Deploy `Nanbeige4.3-3B` GGUF on iGPU (`vulkan0`, `enable_thinking: false`) under `local-inference.yml` and wire a `tiny`/`fast` role in `local-router.py`.
  - Re-point `omp` background utility roles (`tiny`, `smol`, `commit`, `widget`, session titles) off the `concurrency=1` dGPU Strata instance so routine calls never stall active turns.
  - Expose a lightweight structured-JSON judging helper/extension backed by `Nanbeige4.3-3B` for fast checkups.
- [ ] **Fast iGPU FIM (`:20083`):**
  - Deploy a compact code-FIM GGUF (e.g., `Qwen2.5-Coder-1.5B` or `3B` FIM) on iGPU under `local-inference.yml` and document integration for Zed and the MyPAI stack.
- [ ] **`ukisai/Swift-Qwen4-35B-A3B` dGPU benchmark (gated promotion):**
  - Verify Strata `0.2.31` compatibility + dynamic steering / uncensor support and benchmark coding & LifeOS tasks head-to-head against `qwen3.8-flash-next`; promote in `omp/agent/models.yml` only if equal or better.
- [ ] **Streamlined Voice A/B benchmark & rollout (`Parakeet V3` / `PocketTTS`):**
  - **STT (`:20090`):** Benchmark **Parakeet V3** (the streamlined engine behind AUR `handy`, without pulling a Tauri GUI into the server) vs. `whisper-large-v3-turbo-q5_0` on DE/EN accuracy & latency; deploy the winner behind `/v1/audio/transcriptions`.
  - **TTS (`:20095`, 0 MiB VRAM):** Benchmark **PocketTTS** (`thorsten` DE / `kathleen` EN, as used in F-Droid `marmeladetts`) vs. `kokoro-onnx` on DE/EN quality, latency, and simplicity; deploy the winner with automatic DE/EN language handling and `opus` + `mp3` output for Signal `--voice-note`.
- **Upgrade & verify:** Run `POST /v1/system/upgrade` (`target="local-inference"` and `target="mypai"`); verify iGPU `Nanbeige4.3-3B` titles/judge + FIM latency with zero dGPU Strata stalls, confirm winning STT/TTS DE+EN round-trips via Signal & `local-tools-mcp`, and run `make all` & `make docs`.

---

### Phase 10 Closing Gate — Cumulative Regression Gate (`S`, ~0.25 window)

- [ ] Re-run full `Phases 0 → 10` checks (`sandbox-ctl` + 4-manifest confinement audit, `local-tools-mcp`, `peers-mcp`, Principal Gateway + `:22085/ui` + Work Board + `Processes`/`Inference`, Dagu v2.x + `workflow-mcp`, confined `local-inference.target` + Strata `0.2.31` + S3 sleep + iGPU `Nanbeige4.3-3B`/FIM + streamlined DE/EN Voice, `make all`, `make docs`).
- [ ] Archive completed Phase 10 summary into [History](history.md).

---

## Deferred Backlog (Phase 11+ / On-Demand)

- **Optional `peers.py` package split (`src/mypai/mcp/peers/` + shared `omp_mesh.py`):** Split `src/mypai/mcp/peers.py` (2,234 L) into `src/mypai/mcp/peers/{policy,mesh,workers,discovery,server}.py` and unify the `daemon.sock` wire client across `peers`, `gateway/mesh_client.py`, and `gateway/ui.py` into a shared `src/mypai/omp_mesh.py` module whenever `peers` next receives feature work.
- **Live Bidirectional Audio Voice Streaming (`local-router.py`):** WebSocket / OpenAI-Realtime-compatible endpoint combining streaming STT (`:20090`), VAD + barge-in cancellation, streaming LLM (`:20080`), and chunked low-latency TTS (`:20095`, `<250 ms` TTFA) — revisit once a concrete live voice client (desktop/mobile voice mode) exists.
- **`Cloudflare/clef-2` RAM-Offloaded Decision-Model Spike:** 57B MoE (~3B active) with a custom joint schema classification head (~32–35 GiB RAM/VRAM quantized, unsuitable as a lightweight resident iGPU service); revisit only as an optional host-RAM experiment if `Nanbeige4.3-3B` structured JSON judging proves insufficient and `llama.cpp` supports its classification head cleanly.
- **Calendar & Email Access for the Assistant Stack:** Give agents read access to calendar (CalDAV) and inbox (IMAP, lean skill over raw MCP): morning briefs and DAGs ground on the real day's schedule; appointment confirmations, invoices, and lab reminders arrive without manual copy-paste. Write scopes (event creation, reply drafts via approval flow) as a later step.
- **A2A (Agent-to-Agent protocol):** Evaluate & add Agent Card (`/.well-known/agent.json`) and A2A task bridge once a concrete external A2A peer use case exists.
- **AUR `mypai` PKGBUILD:** Package `mypai` (`pamac build mypai`) on top of the stabilized Phase 10 self-contained deployment layout.
- **Deferred tool / skill evaluations (prefer lean skills built from MCP source unless live MCP state is genuinely required):**
  - `storytold/figcraft` (`figcraft-cli` / MCP) — only if native vector/UI prototyping beyond `diagram-design-plugin` is needed.
  - `souzatharsis/podcastfy` / `podcastfy-generator-skill` — revisit after Phase 10 `M3` streamlined DE/EN TTS rollout (`:20095`) or extend `multimodal-ingest.yaml` locally.
  - `storytold/craft-anything` — opt-in/on-demand reverse-engineering tooling (avoid global 320+ MCP tool bloat).
  - `slettmayer/geosphere-mcp-server` (Vienna / Austria AROME & INCA weather/storm/AQI) — build a lean shared skill using GeoSphere's public API / MCP source unless live MCP state is needed.
  - `Arize-ai/phoenix` — local OTel/OpenInference trace waterfalls & prompt/model regression evals (`:6006`) if needed beyond Pulse (`:31337`).
- **MkDocs → Zensical Migration:**
  - **Material for MkDocs EOL:** May 5, 2027. Maintained successor: **Zensical** (<https://zensical.org/docs/compatibility/mkdocs/migration/>).
  - **Status (tested `zensical 0.1.3`):** Builds `mkdocs.yml` cleanly in strict mode (`0.21s`, 0 warnings); Mermaid, search, and `docs/stylesheets/extra.css` (hidden right TOC + `90rem` `.md-grid`) all work out of the box.
  - **Current state:** `docs/index.md` is decoupled from `README.md`, eliminating the `include-markdown` relative-URL rewriting blocker. Keeping MkDocs Material intentionally for now; switch to Zensical (or another MkDocs theme) closer to EOL and drop `include-markdown` from `mkdocs.yml` when doing so.
