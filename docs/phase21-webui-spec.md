# Phase 21 — Whole-WebUI 50/50 GUI & Clutter Audit Specification

> **Status:** Locked via Dedicated Whole-WebUI 50/50 GUI Design & Clutter Audit `/grill-me` (baseline `fbc7944` on `main`, 2026-12-28). Extends the locked [Phase 21 (Part 1): Unified Chat & Signal Spec](phase21-unified-chat-spec.md) (`docs/images/phase21/01..14*.png`) and [Target Architecture & Phase 21/22 Roadmap](target-architecture.md) (§4.1, §4.3, §10.2) across every remaining WebUI screen: **`Work Board` (`#/board`)**, **`PIM` (`#/pim`, `#/bio`)**, **`Sessions & Telemetry` (`#/sessions`)**, and **`Host & Presence`**.

---

## 1. Whole-WebUI Clutter Audit (Before → After)

Direct audit of `web/src/App.svelte`, `HeaderBar.svelte`, `BoardView.svelte`, `BoardCardDetailModal.svelte`, `PimView.svelte`, `BioFeedbackPanel.svelte`, `SessionsView.svelte`, `SessionsUsageStrip.svelte`, `SessionLiveModal.svelte`, and `HostDrawer.svelte` exposed six systemic clutter patterns eliminated by unifying 100% of the WebUI onto the Unified Chat 50/50 design grammar:

| Area / Component | Audited Clutter & Defects | Locked Phase 21 Replacement |
| :--- | :--- | :--- |
| **Global Shell (`App.svelte`, `HeaderBar.svelte`)** | `HeaderBar` (`~48px`) + `<main py-5>` (`40px`) + per-view `H1`/subtitle banners (`~60–80px`) burn **~140–170px** vertically on every non-Chat screen; `HeaderBar` still carries retired `Attention · News` counters and bulky top pills. | **Delete `HeaderBar.svelte` globally.** Every view (`#/chat`, `#/board`, `#/pim`, `#/sessions`) uses the single **`~28–30px` fused bottom dock** (`MP · Chat | Board | PIM | Sess` · center live status pill · right `AP/AK/IN`, `Auto·Desk ▾`, `Host ●`) and zero top page banners. |
| **Work Board (`BoardView.svelte`, `BoardCardDetailModal.svelte`)** | 11 horizontal scrolling Kanban columns (`w-72` each) break half-screen viewports (`<1180px`); clicking any card opens a **1,658-line full-overlay modal** hiding the board; WIP badges disappear below `xl`. | **50/50 Pipeline Queue + Live Card Inspector:** Left 50% vertical grouped queue (`Needs You → In Flight → Backlog → Ideas → collapsed Shipped/Parked`, zero horizontal scroll); Right 50% live tabbed Inspector (`Overview`, `Plan`, `Diff & Proofs`, `Run Log`, `Routing`) with sticky decision bar — **retiring `BoardCardDetailModal.svelte`**. |
| **PIM & Bio (`PimView.svelte`, `BioFeedbackPanel.svelte`)** | Redundant `H1`, `"Read-Only · Cookie-Only"` / `"#/bio"` badges, internal filenames (`State.ts`, `body-current.json`, `log.jsonl`, `body.jsonl`) exposed in subtitles, duplicated Now/Today cards, stale `+ Start Check-In (Super+Shift+Y)` shortcut text, and vertical scroll overflow in Bio history. | **Dual-Mode Strict 50/50:** Slim `Agenda & Mail | Bio-Feedback` switch. `#/pim` = `Agenda` (Left 50%) + read-only `Mail Inbox` (Right 50%). `#/bio` = `Mind & Mood (-3..+3)` + `Body & Pain (0–5)` (Left 50%) + `14-Day History` (Right 50%). Zero filename noise; updated `+ Check-In (/bio)`. |
| **Sessions & Usage (`SessionsView.svelte`, `SessionsUsageStrip.svelte`)** | Tall 4-card KPI strip + internal endpoint labels (`GET /ui/telemetry/summary · 30d PG retention`, `SSOT pricing.yml`, `Durable PG principal_turn_telemetry`, `Hook Parentage Linked (MYPAI_PARENT_CALL_ID)`) push active sessions below the fold; 10-column `min-w-[960px]` table overflows horizontally; row-expanding Steer popovers clutter the roster. | **Left 50% Roster + Right 50% Contextual Slot:** Ultra-compact 1-line KPI usage bar (`24h|7d|30d` + `Tokens`, `Cache %`, `Turns`, `Est. API`, expandable `Breakdown ▸`) + formal-state Active/Named Sessions (with Watchdog alerts) + Recent Finished on Left 50%; tabbed `Telemetry | Weekly (2y) | Live View` on Right 50%. |
| **Live View (`SessionLiveModal.svelte`)** | Modal covers the session list and hardcodes `"Zero submit/abort controls"`, forcing separate row-expanding popovers to steer live sessions. | **Retire `SessionLiveModal.svelte`.** Live View opens natively in the Right 50% slot (or **`⤢ Fullscreen` (`Alt+F`)** splitting `Tools/Steps` Left 50% and `Thinking/Stream` Right 50%), strictly read-only on non-steerable targets and surfacing a slim **inline Steer + Abort bar** only when steering is permitted. |
| **Host (`HostDrawer.svelte`)** | Internal code title `"HostDrawer (:22085/ui)"`; lacks any unified Presence & Routing debug view (no live visibility into mobile call state, desktop DND, desktop music MPRIS, mic recording, last chat interaction surface/age, routing resolution, or silent hours). | **Rename & redesign as `Host & Presence` (`HostPanel.svelte`)** opening in the exact **Right 50% slot** over any active view (full-width sheet on Half-Screen), defaulting to **Tab 1: `Presence`** with all 7 required live signals + daemon LEDs + Theme (`Auto | Light | Dark`) + single-origin `/dagu/` & `/pulse/` links. |

---

## 2. Global Whole-WebUI 50/50 Shell & Responsive Grammar

All four primary WebUI routes (`#/chat`, `#/board`, `#/pim` / `#/bio`, `#/sessions`) share one uniform layout container (`h-[100dvh] overflow-hidden`, `padding: 12px`, `gap: 10px`):

```mermaid
flowchart LR
    subgraph Viewport["100dvh Zero-Top-Chrome Shell (Wide >= 1180px)"]
        L["Left 50% Primary GUI<br/>Chat Stream / Board Pipeline /<br/>PIM Agenda or Bio State / Sessions Roster"]
        R["Right 50% Contextual Slot<br/>Inbox & Decisions / Card Inspector /<br/>Mail or Bio History / Telemetry, Weekly & Live View /<br/>Host & Presence Overlay (Alt+R)"]
    end
    Dock["Global Fused Bottom Dock (~28-30px)<br/>MP · Chat | Board | PIM | Sess  ·  Live Status Pill  ·  AP/AK/IN · Routing · Host ●"]
    L --> Dock
    R --> Dock
```

### 2.1 Global Fused Bottom Dock (`~28–30px`)

- **Left cluster:** `MP` mark + primary views **`Chat`**, **`Board [N]`**, **`PIM [M]`**, **`Sess [R]`** (active view highlighted in `sky_bg` + `sky_border`; badges appear only when `> 0`).
- **Center cluster:** Single live status pill colored by highest-priority active state (`Rose` = stalled watchdog / urgent high-risk, `Amber` = waiting on Principal, `Emerald` = running / streaming, `Sky` = informational, `Dim` = idle) + subtle contextual shortcut hint on wide viewports.
- **Right cluster:** Compact queue counters (`AP N`, `AK M`, `IN K`, clickable to jump directly into Unified Chat actionable boxes), `Auto·Desk ▾` 4-mode routing popover, **`Host ●`** toggle (`Alt+R`), and `↗ Full` when rendered inside `mypai-dropdown`.
- **Theme & Session controls:** The 3-state color-scheme switcher (`Auto | Light | Dark`) and `Sign Out` relocate cleanly into `Host & Presence` (header & footer / `System` tab) so the bottom dock stays uncluttered.

### 2.2 Aspect-Ratio & Fullscreen-Inspector Adaptation

- **Wide / Fullscreen (`width >= 1180px` and `aspect >= 1.15`):** Permanent 50/50 side-by-side split (`Left 50%` = primary list/stream/state; `Right 50%` = deeper list, live inspector, charts, or `Host & Presence` overlay).
- **Half-Screen (`width < 1180px` or `aspect < 1.15`):** Renders a single full-width pane above the bottom dock. Pressing **`Alt+S`** (or clicking a card/session row / top pane toggle) swaps cleanly between Left and Right panes; **`Esc`** always steps back cleanly to the primary list or closes `Host & Presence`.
- **`⤢ Fullscreen` Inspector Expand (`Alt+F`):** Available on right-half deep views — **Work Board Card Inspector** (wide `diff.html` / `plan.json`), **Sessions Live View** (splits `Tools/Steps` Left 50% + `Thinking/Stream` Right 50%), and **Sessions Weekly Trends** (side-by-side `mypai-gateway` Left 50% + `local-router` Right 50%). Pressing `Alt+F` or `Esc` returns immediately to 50/50 split.

---

## 3. View Specifications

### 3.1 Work Board (`#/board`)

- **Left 50% — Vertical Grouped Pipeline Queue (Zero Horizontal Scroll):**
  - **Slim 1-row inline bar (`~34px`):** Search input (`WK-` ID, title, summary), compact `All | Priv | Hyb` scope switch, priority/newest/updated sort selector, always-visible compact WIP pill (`L 1/1 · C 2/2`), `Calib` toggle, and `+ New` button.
  - **Urgency-ordered collapsible groups:**
    1. **`NEEDS YOU`** (`review` + `needs_plan_approval`, amber/emerald accents, quick `Ship` / `Approve Plan` buttons).
    2. **`IN FLIGHT`** (`planning`, `building`, `verifying`, `approved_to_ship`/`shipping` with live emerald pulse, elapsed timer, and `Live Log ↗`).
    3. **`BACKLOG`** (priority-ranked with inline `#N` and `↑`/`↓` reorder controls).
    4. **`IDEAS`** (manual + `/friction` intake with `Promote` / `Park` quick actions).
    5. **`▸ SHIPPED (N) · PARKED (M)`** collapsed into a single compact footer bar by default (click to expand).
- **Right 50% — Live Tabbed Card Inspector (Retires `BoardCardDetailModal.svelte`):**
  - Header shows status badge, `WK-xxxx` title, `⤢ Full (Alt+F)`, and `Discuss` (opens Unified Chat with card attached).
  - **5 tabs (`Alt+1..5`):** `1 Overview` (description, inline edit, merge picker) | `2 Plan` (structured plan + raw JSON toggle) | `3 Diff & Proofs` (AI advisory verdict, proof-check chips, inline diff hunk preview + `Open Full diff.html ↗`, artifacts strip, stage timeline) | `4 Run Log` (live/completed Dagu step log tail) | `5 Routing` (privacy scope + per-stage `LOCAL/CLOUD` runner editor + audit events).
  - **Sticky bottom decision bar:** Revision mode (`adjust | extend | replan`) + optional note input + `[Park]` / `[Request Changes]` / `[Approve & Ship (a)]` (or `[Approve Plan (a)]` / `[Promote]` / `[Resume]` by card state).
- **`Calibration` sub-mode:** Left 50% shows validity calibration KPIs & agreement matrix; Right 50% shows per-card verdict audit rows.
- **Half-Screen (`<1180px`):** Full-width Pipeline Queue; selecting a card (`click` or `Enter`) swaps to Card Inspector (`← Back` / `Esc` / `Alt+S` returns).

### 3.2 PIM (`#/pim`) & Bio-Feedback (`#/bio`)

- **Slim 1-row inline bar (`~34px`):** `Agenda & Mail | Bio-Feedback` segmented switch, conditional status pills **only when active** (`In Meeting`, `Up Next in Xm`, `Degraded`, `Snapshot Stale`), `Updated Xm ago` + contact count, `↻ Refresh`, and `+ Check-In (/bio)` (Bio mode only — fixes stale `Super+Shift+Y` label).
- **Mode 1 — `Agenda & Mail` (`#/pim`):**
  - **Left 50% (`Agenda`):** Active / Up-Next highlighted card (folded seamlessly into `Today`, avoiding duplicate cards) + `Today` events + `Next 7 Days` compact single-line rows.
  - **Right 50% (`Mail Inbox`):** Strictly read-only envelope list (`N unread` pill, unread blue dot, subject, sender, timestamp, folder pill — **zero mutating buttons**).
- **Mode 2 — `Bio-Feedback` (`#/bio`):**
  - **Left 50% (`Mind & Body Current State`):** Compact `Mind & Mood (-3..+3)` horizontal ramp rows (explicitly excluding zero, stale `>24h` amber badge only when stale) stacked cleanly above `Body & Pain (0–5)` (`Today` card + `14-Day Positive State` card + active regions list + slim 1-line `0..5` scale legend). Zero internal filename subtitles.
  - **Right 50% (`14-Day Chronological History`):** Filter pills (`All | Mind | Body | Pain-Free`) + scrollable compact cards showing timestamp, kind pill, color-coded rating/region chips, and note (zero horizontal scroll).
- **Half-Screen (`<1180px`):** Swaps `Agenda ↔ Mail` (PIM mode) or `Current State ↔ 14d History` (Bio mode) via top toggle or `Alt+S`.

### 3.3 Sessions & Telemetry (`#/sessions`) — Live View, Optional Steer & 2-Year Weekly Rollups

- **Left 50% — Compact Usage Bar, Formal Session Roster & Recent Finished:**
  - **Ultra-compact 1-line Usage KPI bar:** `24h | 7d | 30d` segmented switch + `Tokens` · `Cache %` · `Turns` · `Est. API ($ actual)` + `[Breakdown ▸]` (toggles collapsible `Harness → Model → Agent` drawer directly underneath, zero endpoint/filename noise).
  - **Active & Named Sessions Roster:** Displays formal lifecycle state badges from [Target Architecture §4.1](target-architecture.md#41-formal-session-state-machine-two-stage-stall-watchdog) (`RUNNING`, `IDLE`, `WAITING`, `STANDBY`, `STALLED`, `ABORTED`, `FINISHED`), named-session metadata (`ctx Xk/32k`, idle standby countdown), and **Two-Stage Stall Watchdog** highlights (`rose` border + elapsed stall duration + 1-click `[Live]` `[Abort]`).
  - **Recent Finished (5):** Compact monospace rows; clicking any row filters `Turn Telemetry` to that session/call.
- **Right 50% — Tabbed Contextual Slot (`1 Telemetry | 2 Weekly (2y) | 3 Live: <target>`):**
  - **Tab 1 — `Telemetry`:** Unified Turn Telemetry (`Flat | Call Tree`, filter `All | Sessions | Hooks | One-Offs`) with responsive columns (zero 960px horizontal overflow); expanding any turn fetches linked `local-router` HTTP sub-requests.
  - **Tab 3 — `Live: <target>` (50/50 & `⤢ Fullscreen` Read-Only Live View + Optional Inline Steer):**
    - Opens for any live-view-capable session (`session:*` RPC, `dagu:*` workflow run, streamable `omp` peers) right inside the Right 50% pane (retiring `SessionLiveModal.svelte`).
    - **`⤢ Fullscreen` (`Alt+F`):** Expands the Live View to 100% width with an internal 50/50 split (`Live Tools / Dagu Steps` on Left 50%, `Live Thinking / Log Tail` on Right 50%).
    - **Strict Read-Only vs. Optional Inline Steer Boundary:**
      - Non-steerable targets (`dagu:*`, `agy:*`, `pulse`, `stopped`/`finished`) display a crisp `READ-ONLY` badge and **zero steer/input bar**.
      - Steerable live targets (`session:principal-chat`, `session:lifeos-ops`, `session:agy-ops`, live `omp` `pid:*` peers) render a fused bottom **Inline Steer Bar** (`Steer | Follow-up` mode toggle + single-line auto-grow input + `[■ Abort]` + `[Send ↵]`), strictly **HttpOnly cookie + `X-CSRF-Token` + Same-Origin** gated (`POST /ui/sessions/steer`) and audit-logged to `principal_events`.
  - **Tab 2 — `Weekly (2y)` (2-Year ISO-Week `Mo–So` Rollup Comparison — [Target Architecture §4.3](target-architecture.md#43-long-horizon-weekly-rollup-statistics-mypai-gateway-local-router)):**
    - Supports both **`mypai-gateway`** and **`local-router (:21080)`** 104-week (`Monday–Sunday`, `Europe/Berlin`) weekly rollups — toggled via a slim switch in 50/50 mode and displayed **side-by-side** in **`⤢ Fullscreen` (`Alt+F`)**.
    - **Controls:** Horizon pills (`12W` default | `26W` | `52W` | `104W (2y)`), clickable ISO-week bar chart (`Click` sets **Week A**, `Shift+Click` or dropdown sets **Week B**, default `W` vs `W-1`, plus 1-click **`YoY (W-52)`** button).
    - **Gateway metrics:** `Tokens & Lane (Local vs Cloud)` | `Est. API / Actual ($)` | `Turns & Errors/Timeouts` | `Attention / Board / Signal Counts`, with WoW delta cards and `Harness / Model / Agent` diff table.
    - **Local Router metrics:** `Calls & Tokens` | `Cache Hit %` | `Speed (med/p95 tok/s) & HTTP 5xx/504/499 Errors`, with WoW delta cards and `Backend / Service` diff table.
- **Half-Screen (`<1180px`):** Top segmented switcher `Sessions | Telemetry | Weekly | Live` (or `Alt+S` swap); clicking `Live` enters full-width Live View (`Esc` returns to Sessions).

### 3.4 Host Debug & Presence Overview Panel (`HostPanel.svelte`, Retiring `HostDrawer.svelte`)

- **Presentation:** Clicking **`Host ●`** in the bottom dock (or pressing **`Alt+R`** from any view) opens **`Host & Presence`** occupying the exact **Right 50% slot** on wide screens — keeping Chat, Board, PIM, or Sessions live and unobstructed on the Left 50% — and as a **full-width sheet** on Half-Screen (`Esc` closes immediately).
- **Header Controls:** Live daemon health pill (`5/5 Daemons OK` or failing count in rose), compact 3-state **Theme switcher** (`A` Auto | `☀` Light | `☾` Dark), `↻` force refresh, and `Esc ×`.
- **5 Tabs (`Alt+1..5`):**
  1. **`1 Presence` (Default Landing Tab — All 7 Required Debug Signals):**
     - **Active Routing Mode:** Interactive 4-way selector (`Auto | Desktop | Mobile | DND`) + live effective delivery badge (`Normal → Desktop · Urgent → Desktop + Signal`).
     - **Last Chat Interaction:** Exact surface & relative age (`<surface> · X min ago`, e.g., `gnome-webview · 3 min ago` or `signal · 14 min ago`) + `2h` ConversationStarter continuity countdown.
     - **Mobile & Phone Call (GSConnect):** Device name, `Connected | Reachable | Offline`, battery % + charging bolt, and live call state (`Call: Idle` vs pulsing rose `IN CALL · talking` / `Ringing`).
     - **Desktop DND & Session:** GNOME DND (`ON/OFF`), Manual DND (`ON/OFF`), Burst DND (`ON/OFF`), Screen state (`Active (Unlocked) | Locked`), `In Meeting` (`Yes/No`), and desktop-bridge D-Bus connection status.
     - **Desktop Music (MPRIS):** Live playback state (`▶ Playing` | `⏸ Paused` | `⏹ Stopped`), player & track (`Spotify · Artist — Track`), auto-mute hint, and inline `[⏸ Pause / ▶ Play]` `[⏭ Next]` controls routed over `desktop-bridge.sock`.
     - **Microphone Recording:** Live state (`● Idle` vs pulsing **Indigo** `● Recording: Dictation | Voice Note | Live Voice / Coach`), PipeWire readiness, and shortcut reference.
     - **Silent Hours (`Europe/Berlin`):** Configured window (`from–to`, e.g., `22:00 – 07:00`), explicit **`Active`** (amber) / **`Inactive`** (neutral) badge + countdown to next transition, and `High-risk bypass: ON/OFF`.
     - **Control Plane Daemons & Single-Origin Links:** 5 compact LED chips (`Gateway :22085`, `Router :21080 ↗`, `Dagu /dagu/ ↗`, `Pulse /pulse/ ↗`, `Syncthing ↗`) + footer with signed-in identity (`HttpOnly` cookie expiry) and `[Sign Out]`.
  2. **`2 Inference`:** GPU VRAM/temperature bars, Strata slot usage, S3 sleep-hook status, 24h `Model → |_ Agent` hierarchy, and backend health table.
  3. **`3 Procs`:** Filterable (`All | MyPAI | Inference`) systemd unit states and slice process trees (`mypai.slice`, `local-inference.slice`).
  4. **`4 Devices`:** Paired GSConnect devices with `Ping`, `Ring Phone`, `Pause Media`, `Share URL`, and `Share Text`.
  5. **`5 System`:** Detailed daemon diagnostics, single-origin proxy status, and auth/session details.

---

## 4. Unified Left-Hand German QWERTZ Keyboard Map Extensions

Extends the locked Unified Chat keymap ([Phase 21 Part 1 §4](phase21-unified-chat-spec.md#4-locked-left-hand-german-qwertz-keyboard-map)) across the entire WebUI with **zero key collisions**, keeping every primary chord on the left-hand German QWERTZ cluster:

| Scope | Shortcut | Behavior |
| :--- | :--- | :--- |
| **Global Views** | `Alt+Shift+1` / `2` / `3` / `4` | Switch primary view: **`Chat`** / **`Work Board`** / **`PIM`** / **`Sessions`** |
| **Host Panel** | `Alt+R` | Toggle **`Host & Presence`** Right-50% panel over any view |
| **Inspector Expand** | `Alt+F` | Toggle **`⤢ Fullscreen` ↔ `50/50 Split`** on Board Inspector, Sessions Live View, or Weekly Trends |
| **Half-Screen Swap** | `Alt+S` | Swap Left ↔ Right pane on Half-Screen (`<1180px`) on **every** view (rotates lower dual-slot on Chat) |
| **Context Tabs** | `Alt+1`–`Alt+5` | Switch active view's right-pane tabs (`Board`: Overview/Plan/Diff/Log/Routing · `PIM`: Agenda/Mail/Bio/History · `Sessions`: Telemetry/Weekly/Live · `Host`: Presence/Inference/Procs/Devices/System) |
| **List & Action** | `w` / `s` (or `↑` / `↓`), `Enter` / `e`, `a`, `Esc` | Navigate cards/sessions, inspect/open, approve focused review card, step back / exit `⤢ Fullscreen` / close `Host & Presence` |

---

## 5. Approved FigCraft Wireframes (Dark & Light)

Editable `.json` and `.figcraft` sources live in `scratch/phase21-webui-wireframes/` (generated via `/usr/bin/figcraft-cli` by `scratch/phase21-webui-wireframes/generate_webui_wireframes.py`). Approved 2x PNG renders are persisted under `docs/images/phase21-webui/`:

### 5.1 Work Board (`#/board`) 50/50 Split — Pipeline Queue & Live Card Inspector (Dark & Light)

![Work Board 50/50 Pipeline & Card Inspector — Dark](images/phase21-webui/01-board-5050-dark.png)

![Work Board 50/50 Pipeline & Card Inspector — Light](images/phase21-webui/02-board-5050-light.png)

### 5.2 PIM (`#/pim`) & Bio-Feedback (`#/bio`) Dual-Mode 50/50 Split (Dark & Light)

![PIM Agenda/Mail & Bio-Feedback 50/50 — Dark](images/phase21-webui/03-pim-bio-5050-dark.png)

![PIM Agenda/Mail & Bio-Feedback 50/50 — Light](images/phase21-webui/04-pim-bio-5050-light.png)

### 5.3 Sessions (`#/sessions`) 50/50 Roster, Watchdog & Live View with Optional Inline Steer (Dark & Light)

![Sessions 50/50 Roster & Live View with Optional Inline Steer — Dark](images/phase21-webui/05-sessions-live-steer-dark.png)

![Sessions 50/50 Roster & Live View with Optional Inline Steer — Light](images/phase21-webui/06-sessions-live-steer-light.png)

### 5.4 Sessions (`#/sessions`) 2-Year ISO-Week (`Mo–So`) Weekly Rollups — Gateway & Local Router (Dark & Light)

![Sessions 2-Year ISO-Week Weekly Rollups — Dark](images/phase21-webui/07-sessions-weekly-rollups-dark.png)

![Sessions 2-Year ISO-Week Weekly Rollups — Light](images/phase21-webui/08-sessions-weekly-rollups-light.png)

### 5.5 Host Debug & Presence Overview Panel — Right 50% over Unified Chat (Dark & Light)

![Host Debug & Presence Overview Panel — Dark](images/phase21-webui/09-host-presence-debug-dark.png)

![Host Debug & Presence Overview Panel — Light](images/phase21-webui/10-host-presence-debug-light.png)

---

## 6. Backend, API & Component Migration Contracts (Phase 21 Wave 1–2)

| Layer | Contract / Schema Addition |
| :--- | :--- |
| **Presence & Bridge Payload (`GET /ui/overview`, `GET /v1/presence`)** | Extend `PresenceSnapshot` with: `last_interaction_at` (ISO-8601 UTC) & `last_interaction_surface` (`webui \| gnome-webview \| signal`), `messenger_silent_hours` (`{enabled, start, end, timezone, active, next_change_at}`), `desktop_music` (`{status: "playing"\|"paused"\|"stopped", player, title, artist}`), and `mic_recording` (`{active: bool, mode: "idle"\|"dictation"\|"voice_note"\|"live_voice"\|"passive_coach"}`). |
| **MPRIS Control Action (`POST /ui/host/media`)** | Cookie + `X-CSRF-Token` + Same-Origin gated UI endpoint proxying `play_pause` / `next` / `previous` to host `mypai-desktop-bridge` over `desktop-bridge.sock` (reusing the same bridge handler exposed to `mypai` MCP). |
| **2-Year Weekly Rollups (`GET /ui/telemetry/weekly` & `GET /v1/usage/weekly`)** | Cookie-only `mypai-gateway` endpoint returning up to `104` ISO-week (`YYYY-Www`, Monday–Sunday `Europe/Berlin`) snapshots for both Gateway (`by_lane`, `by_harness`, `by_model`, `by_agent`, tokens, `cost_usd`, `api_equiv_usd`, turns, errors/timeouts, attention/board/signal counts) and proxied `local-router` (`GET :21080/v1/usage/weekly`: `by_backend`, `by_model`, `by_service`, calls, tokens, cache-hit %, median/p95 `tok/s` & duration, HTTP error status buckets). |
| **Live View & Inline Steer (`GET /ui/sessions/live/*`, `POST /ui/sessions/steer`, `POST /ui/sessions/abort`)** | Live session payload includes `steerable: boolean` and `steer_target: string \| null` computed server-side (never guessed only in client heuristics) alongside formal `lifecycle_state` (`standby\|idle\|waiting\|running\|stalled\|aborted\|finished`) and `stall_reason` from the Two-Stage Watchdog. |
| **Frontend Component Refactor (`web/src/components/`)** | Add `BottomDock.svelte`, `BoardInspectorPane.svelte`, `SessionLivePane.svelte`, `WeeklyRollupsPanel.svelte`, and `HostPanel.svelte`; refactor `App.svelte`, `BoardView.svelte`, `PimView.svelte`, `BioFeedbackPanel.svelte`, `SessionsView.svelte`, and `SessionsUsageStrip.svelte`. |

---

## 7. Mandatory Legacy Deletion Checklist (WebUI Cutover)

Executed immediately on Phase 21 Wave 2 cutover (zero parallel shims or dead fallbacks):

- **Delete `web/src/components/HeaderBar.svelte`** and its tests/imports (replaced globally by `BottomDock.svelte` + `HostPanel.svelte`).
- **Delete `web/src/components/BoardCardDetailModal.svelte`** (replaced by docked 50/50 `BoardInspectorPane.svelte` with `⤢ Fullscreen` expand).
- **Delete `web/src/components/SessionLiveModal.svelte`** and row-level Steer popovers inside `SessionsView.svelte` (replaced by `SessionLivePane.svelte` with `⤢ Fullscreen` expand and server-gated optional inline Steer bar).
- **Delete `web/src/components/HostDrawer.svelte`** (replaced by `HostPanel.svelte` occupying the Right 50% slot with `Presence` as Tab 1).
- **Combined with Part 1 deletions:** `AttentionView.svelte`, `bin/mypai-attention`, `src/mypai/desktop/attention_gui.py` (after extracting `DesktopVoiceNoteController`), and `bin/principal-chat`.
