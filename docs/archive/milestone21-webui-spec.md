# Phase 21 — Whole-WebUI 50/50 GUI & Clutter Audit Specification

> **Status:** Locked via Dedicated Whole-WebUI 50/50 GUI Design & Clutter Audit `/grill-me` (baseline `fbc7944` on `main`, 2026-12-28). Extends the locked [Phase 21 (Part 1): Unified Chat & Signal Spec](milestone21-unified-chat-spec.md) (`docs/images/phase21/01..14*.png`) and [Target Architecture & Phase 21/22 Roadmap](milestone21-target-architecture.md) (§4.1, §4.3, §10.2) across every remaining WebUI screen: **`Work Board` (`#/board`)**, **`PIM` (`#/pim`, `#/bio`)**, **`Sessions & Telemetry` (`#/sessions`)**, and **`Host & Presence`**.

---

## 1. Whole-WebUI Clutter Audit (Before → After)

Direct audit of `web/src/App.svelte`, `HeaderBar.svelte`, `BoardView.svelte`, `BoardCardDetailModal.svelte`, `PimView.svelte`, `BioFeedbackPanel.svelte`, `SessionsView.svelte`, `SessionsUsageStrip.svelte`, `SessionLiveModal.svelte`, and `HostDrawer.svelte` exposed six systemic clutter patterns eliminated by unifying 100% of the WebUI onto the Unified Chat 50/50 design grammar:

| Area / Component | Audited Clutter & Defects | Locked Phase 21 Replacement |
| :--- | :--- | :--- |
| **Global Shell (`App.svelte`, `HeaderBar.svelte`)** | `HeaderBar` (`~48px`) + `<main py-5>` (`40px`) + per-view `H1`/subtitle banners (`~60–80px`) burn **~140–170px** vertically on every non-Chat screen; `HeaderBar` still carries retired `Attention · News` counters and bulky top pills. | **Delete `HeaderBar.svelte` globally.** Every view (`#/chat`, `#/board`, `#/pim`, `#/sessions`) uses the single **`~28–30px` fused bottom dock** (`MP · Chat | Board | PIM | Sess` · center live status pill · right `AP/AK/IN`, `Auto·Desk ▾`, `Host ●`) and zero top page banners. |
| **Work Board (`BoardView.svelte`, `BoardCardDetailModal.svelte`)** | 11 horizontal scrolling Kanban columns (`w-72` each) break half-screen viewports (`<1180px`); clicking any card opens a **1,658-line full-overlay modal** hiding the board; WIP badges disappear below `xl`. | **50/50 Pipeline Queue + Live Card Inspector:** Left 50% vertical grouped queue (`Needs You → In Flight → Backlog → Ideas → collapsed Shipped/Parked`, zero horizontal scroll); Right 50% live tabbed Inspector (`Overview`, `Plan`, `Diff & Proofs`, `Run Log`, `Routing`) with sticky decision bar — **retiring `BoardCardDetailModal.svelte`**. |
| **PIM & Bio (`PimView.svelte`, `BioFeedbackPanel.svelte`)** | Redundant `H1`, `"Read-Only · Cookie-Only"` / `"#/bio"` badges, internal filenames (`State.ts`, `body-current.json`, `log.jsonl`, `body.jsonl`) exposed in subtitles, duplicated Now/Today cards, stale `+ Start Check-In (Super+Shift+Y)` shortcut text, and forced mode-switching between PIM and Bio. | **Single Unified `#/pim` 50/50 View (no sub-tab switch; `#/bio` deep-links/focuses Bio half):** Left 50% = **PIM** (Upper: Read-Only `Mail Inbox`; Lower: `Today & Upcoming Agenda` + refresh/discuss bar); Right 50% = **Bio-Feedback** (Upper: `14-Day History`; Lower: `Current Mind & Body State` + `[+ Start Check-In (/bio)]`). Strictly matches the global **Upper = Read/History, Lower = Interactive** rhythm. |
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

### 2.3 Consistent Vertical Interaction Grammar (`Upper = Passive/History`, `Lower = Active/Interactive`)

Every WebUI view obeys one uniform vertical ergonomics rule so the principal's eyes and keyboard stay anchored near the bottom dock:

- **Upper half of each pane:** Passive streams, logs, read-only lists, and historical context (`Chat` stream, `Board` diff/proofs/timeline, `PIM` read-only Mail Inbox, `Bio-Feedback` 14-day history, `Sessions` live tool/thinking output).
- **Lower half of each pane:** Current actionable state and interactive controls (`Chat` Tools/Thinking + Fused Composer, `Board` sticky Decision Bar, `PIM` Today/Up-Next Agenda + Refresh/Discuss, `Bio-Feedback` Current Mind/Body + `[+ Start Check-In (/bio)]`, `Sessions` optional Inline Steer + Abort Bar) anchored directly above the global bottom dock.

### 2.4 "Every Pixel Earns Its Place" Display Justification Contract

Every element rendered in production must justify its pixels by either **(a) changing a human decision right now**, **(b) showing abnormal/actionable state**, or **(c) triggering a primary workflow action**. Wireframe annotations (`Upper: passive read-only`, `Half-Screen: Alt+S swaps`, `On call → IN CALL`, `When active → Indigo LED`) are documentation-only and **never** render in live UI:

| Rule | Stripped / Conditional in Production | Kept Only Because It Earns Its Pixels |
| :--- | :--- | :--- |
| **Zero-value suppression** | Hide `rev 0`, `shadow=off`, `0 stale`, `0 unread`, `0 errors`, `0 active`, and healthy `142 contacts` counts. | Render badges **strictly when non-zero or abnormal** (`rev 2`, `SHADOW`, `2 stale`, `4 unread`, `1 stalled`, `Contacts error`). |
| **No permanent shortcut walls** | Strip permanent hotkey cheat-sheets (`Alt+Shift+1..4 · Alt+S · Alt+F · Alt+R`) from the global bottom dock center pill. | Keep the dock center pill strictly for live status (`● Thinking · 1 tool`, `● 1 stalled`); surface shortcuts via `?` overlay or tooltip. |
| **No internal plumbing text** | Strip raw URLs/tables/flags (`GET /ui/...`, `POST /ui/sessions/steer · CSRF`, `State.ts`, `body-current.json`, `SSOT pricing.yml`, `Formal lifecycle · Watchdog v2`). | Show human outcomes (`Steer` bar presence implies steerability; `READ-ONLY` pill only when non-steerable). |
| **Zero cross-tab duplication** | Keep GPU VRAM/temperature strictly in `Host → 2 Inference` (not repeated in `1 Presence`); keep Board Stage Timeline in `5 Routing & History` (giving `3 Diff & Proofs` maximum code height). | Keep `Host → 1 Presence` strictly focused on Routing, Last Interaction, Silent Hours, Desktop/Mobile Presence, MPRIS Music, Mic Recording, and 5 Daemon LEDs. |
| **Conditional legends** | Hide the 0–5 WellTrack pain legend when `Today = 0 · Pain-Free` (reveal on hover or whenever any region has level `> 0`). | Keep every visible card scannable in `< 2 seconds` without explanatory prose. |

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

### 3.2 Unified PIM & Bio-Feedback (`#/pim`, `#/bio` Deep-Link)

No mode switching required on fullscreen — PIM and Bio-Feedback live side-by-side in one 50/50 view (`#/bio` deep-links/focuses the Right 50% Bio half, and swaps directly to Bio on Half-Screen):

- **Left 50% — PIM (Upper Passive Mail → Lower Active Agenda & Actions):**
  - **Upper (`Read-Only Mail Inbox`):** `N unread` pill, contact count, and clean scrollable envelope list (unread dot, subject, sender, timestamp, folder badge — **zero mutating buttons**).
  - **Lower (`Today & Upcoming Agenda`):** Active / Up-Next highlighted card (folded directly into `Today`, zero duplicate cards) + `Today` events + compact `Next 7 Days` rows + slim bottom action bar (`Updated Xm ago` · `[Discuss in Chat]` · `[↻ Refresh PIM]`, plus conditional degraded/stale badges only when degraded/stale).
- **Right 50% — Bio-Feedback (Upper 14-Day History → Lower Current State & Check-In):**
  - **Upper (`14-Day Chronological History`):** Filter pills (`All | Mind | Body | Pain-Free`) + scrollable compact cards showing timestamp, kind pill, color-coded rating/region chips, and note (zero horizontal scroll).
  - **Lower (`Current Mind & Body State`):** Compact `Mind & Mood (-3..+3)` horizontal ramp rows (excluding zero, stale `>24h` badge only when stale) stacked above `Body & Pain (0–5)` (`Today` card + `14-Day Positive State` card + active regions + slim 1-line `0..5` scale legend) + fused bottom interactive bar (`Day boundary 05:00` · `[↻ Refresh]` · `[+ Start Check-In (/bio)]`, fixing the stale `Super+Shift+Y` label). Zero internal filename noise.
- **Half-Screen (`<1180px`):** Swaps cleanly between **`PIM`** (Left) ↔ **`Bio-Feedback`** (Right) via top toggle or `Alt+S` (`#/bio` opens directly on the Bio half).

### 3.3 Sessions & Telemetry (`#/sessions`) — Live View, Optional Steer & 2-Year Weekly Rollups

- **Left 50% — Compact Usage Bar, Formal Session Roster & Recent Finished:**
  - **Ultra-compact 1-line Usage KPI bar:** `24h | 7d | 30d` segmented switch + `Tokens` · `Cache %` · `Turns` · `Est. API ($ actual)` + `[Breakdown ▸]` (toggles collapsible `Harness → Model → Agent` drawer directly underneath, zero endpoint/filename noise).
  - **Active & Named Sessions Roster:** Displays formal lifecycle state badges from [Target Architecture §4.1](milestone21-target-architecture.md#41-formal-session-state-machine-two-stage-stall-watchdog) (`RUNNING`, `IDLE`, `WAITING`, `STANDBY`, `STALLED`, `ABORTED`, `FINISHED`), named-session metadata (`ctx Xk/32k`, idle standby countdown), and **Two-Stage Stall Watchdog** highlights (`rose` border + elapsed stall duration + 1-click `[Live]` `[Abort]`).
  - **Recent Finished (5):** Compact monospace rows; clicking any row filters `Turn Telemetry` to that session/call.
- **Right 50% — Tabbed Contextual Slot (`1 Telemetry | 2 Weekly (2y) | 3 Live: <target>`):**
  - **Tab 1 — `Telemetry`:** Unified Turn Telemetry (`Flat | Call Tree`, filter `All | Sessions | Hooks | One-Offs`) with responsive columns (zero 960px horizontal overflow); expanding any turn fetches linked `local-router` HTTP sub-requests.
  - **Tab 3 — `Live: <target>` (50/50 & `⤢ Fullscreen` Read-Only Live View + Optional Inline Steer):**
    - Opens for any live-view-capable session (`session:*` RPC, `dagu:*` workflow run, streamable `omp` peers) right inside the Right 50% pane (retiring `SessionLiveModal.svelte`).
    - **`⤢ Fullscreen` (`Alt+F`):** Expands the Live View to 100% width with an internal 50/50 split (`Live Tools / Dagu Steps` on Left 50%, `Live Thinking / Log Tail` on Right 50%).
    - **Strict Read-Only vs. Optional Inline Steer Boundary:**
      - Non-steerable targets (`dagu:*`, `agy:*`, `pulse`, `stopped`/`finished`) display a crisp `READ-ONLY` badge and **zero steer/input bar**.
      - Steerable live targets (`session:principal-chat`, `session:lifeos-ops`, `session:agy-ops`, live `omp` `pid:*` peers) render a fused bottom **Inline Steer Bar** (`Steer | Follow-up` mode toggle + single-line auto-grow input + `[■ Abort]` + `[Send ↵]`), strictly **HttpOnly cookie + `X-CSRF-Token` + Same-Origin** gated (`POST /ui/sessions/steer`) and audit-logged to `principal_events`.
  - **Tab 2 — `Weekly (2y)` (2-Year ISO-Week `Mo–So` Rollup Comparison — [Target Architecture §4.3](milestone21-target-architecture.md#43-long-horizon-weekly-rollup-statistics-mypai-gateway-local-router)):**
    - Supports both **`mypai-gateway`** and **`local-router (:21080)`** 104-week (`Monday–Sunday`, `Europe/Berlin`) weekly rollups — toggled via a slim switch in 50/50 mode and displayed **side-by-side** in **`⤢ Fullscreen` (`Alt+F`)**.
    - **Controls:** Horizon pills (`12W` default | `26W` | `52W` | `104W (2y)`), clickable ISO-week bar chart (`Click` sets **Week A**, `Shift+Click` or dropdown sets **Week B**, default `W` vs `W-1`, plus 1-click **`YoY (W-52)`** button).
    - **Gateway metrics (`principal_turn_telemetry` + `pricing.yml`):** `Tokens & Lane (Local vs Cloud)` | `Est. API / Actual ($)` | `Turns & Errors/Timeouts` | `Board & Signal Activity`. Breakdown diff table uses strictly real Gateway columns: **`Harness / Model` | `Turns` | `Tokens` | `Cache %` | `Est. API $` | `WoW Δ`** (keeping Work Board / Ask counts in dedicated KPI cards rather than mixing units inside the token table).
    - **Local Router metrics (`request_events` / `daily_aggregates`):** Single-unit stacked bar charts (`Calls & HTTP 5xx/504/499 Errors` | `Tokens & Cache` | `Speed tok/s`). Breakdown diff table uses strictly real Router columns: **`Service / Model` | `Calls` | `Tokens` | `Cache %` | `Med/p95` | `5xx / 499` | `WoW Δ`**.
- **Half-Screen (`<1180px`):** Top segmented switcher `Sessions | Telemetry | Weekly | Live` (or `Alt+S` swap); clicking `Live` enters full-width Live View (`Esc` returns to Sessions).

### 3.4 Host Debug & Presence Overview Panel (`HostPanel.svelte`, Retiring `HostDrawer.svelte`)

- **Presentation:** Clicking **`Host ●`** in the bottom dock (or pressing **`Alt+R`** from any view) opens **`Host & Presence`** occupying the exact **Right 50% slot** on wide screens — keeping Chat, Board, PIM, or Sessions live and unobstructed on the Left 50% — and as a **full-width sheet** on Half-Screen (`Esc` closes immediately).
- **Header Controls:** Live daemon health pill (`5/5 Daemons OK` or failing count in rose), compact 3-state **Theme switcher** (`A` Auto | `☀` Light | `☾` Dark), `↻` force refresh, and `Esc ×`.
- **5 Tabs (`Alt+1..5`):**
  1. **`1 Presence` (Default Landing Tab — 4 Contextually Ordered Domains):**
     - **Domain 1 — `Routing & Quiet Policy`:** Interactive 4-way selector (`Auto | Desktop | Mobile | DND`) + live effective delivery badge (`Normal → Desktop · Urgent → Both`), paired directly with **Last Chat Interaction** (`<surface> · X min ago` + `2h` starter continuity countdown) and **Silent Hours (`Europe/Berlin`)** (`from–to`, `Active` amber / `Inactive` neutral + countdown + `High-risk bypass: ON/OFF`).
     - **Domain 2 — `Live Presence Sensors (Desktop & Mobile)`:** **Desktop DND & Session** (GNOME DND, Manual DND, Burst DND, `Active (Unlocked) | Locked`, `In Meeting`, D-Bus bridge health) side-by-side with **Mobile & Call (GSConnect)** (device name, `Connected | Reachable | Offline`, battery % + charging, `Call: Idle` vs pulsing rose `IN CALL · talking` / `Ringing`).
     - **Domain 3 — `Audio & Media Devices (MPRIS & PipeWire)`:** **Desktop Music (MPRIS)** (`▶ Playing | ⏸ Paused | ⏹ Stopped`, player & track, auto-mute hint, inline `[⏸ Pause / ▶ Play]` `[⏭ Next]` over `desktop-bridge.sock`) side-by-side with **Microphone Recording** (`● Idle` vs pulsing **Indigo** `● Recording: Dictation | Voice Note | Live Voice / Coach`, PipeWire readiness, shortcuts).
     - **Domain 4 — `Infrastructure & Control Plane`:** Compact GPU/Strata/Voice summary (`RX 7900 XTX VRAM · °C · Strata slots · STT/TTS`) + 5 compact Daemon LED chips (`Gateway :22085`, `Router :21080 ↗`, `Dagu /dagu/ ↗`, `Pulse /pulse/ ↗`, `Syncthing ↗`) + session footer (`HttpOnly` cookie expiry + `[Sign Out]`).
  2. **`2 Inference`:** GPU VRAM/temperature bars, Strata slot usage, S3 sleep-hook status, 24h `Model → |_ Agent` hierarchy, and backend health table.
  3. **`3 Procs`:** Filterable (`All | MyPAI | Inference`) systemd unit states and slice process trees (`mypai.slice`, `local-inference.slice`).
  4. **`4 Devices`:** Paired GSConnect devices with `Ping`, `Ring Phone`, `Pause Media`, `Share URL`, and `Share Text`.
  5. **`5 System`:** Detailed daemon diagnostics, single-origin proxy status, and auth/session details.

---

## 4. Unified Left-Hand German QWERTZ Keyboard Map Extensions

Extends the locked Unified Chat keymap ([Phase 21 Part 1 §4](milestone21-unified-chat-spec.md#4-locked-left-hand-german-qwertz-keyboard-map)) across the entire WebUI with **zero key collisions**, keeping every primary chord on the left-hand German QWERTZ cluster:

| Scope | Shortcut | Behavior |
| :--- | :--- | :--- |
| **Global Views** | `Alt+Shift+1` / `2` / `3` / `4` | Switch primary view: **`Chat`** / **`Work Board`** / **`PIM`** / **`Sessions`** |
| **Host Panel** | `Alt+R` | Toggle **`Host & Presence`** Right-50% panel over any view |
| **Inspector Expand** | `Alt+F` | Toggle **`⤢ Fullscreen` ↔ `50/50 Split`** on Board Inspector, Sessions Live View, or Weekly Trends |
| **Half-Screen Swap** | `Alt+S` | Swap Left ↔ Right pane on Half-Screen (`<1180px`) on **every** view (rotates lower dual-slot on Chat) |
| **Context Tabs** | `Alt+1`–`Alt+5` | Switch active view's right-pane tabs/filters (`Board`: Overview/Plan/Diff/Log/Routing · `PIM/Bio`: History All/Mind/Body/Pain-Free · `Sessions`: Telemetry/Weekly/Live · `Host`: Presence/Inference/Procs/Devices/System) |
| **List & Action** | `w` / `s` (or `↑` / `↓`), `Enter` / `e`, `a`, `Esc` | Navigate cards/sessions, inspect/open, approve focused review card, step back / exit `⤢ Fullscreen` / close `Host & Presence` |

---

## 5. Approved FigCraft Wireframes (Dark & Light)

Editable `.json` and `.figcraft` sources live in `scratch/phase21-webui-wireframes/` (generated via `/usr/bin/figcraft-cli` by `scratch/phase21-webui-wireframes/generate_webui_wireframes.py`). Approved 2x PNG renders are persisted under `docs/images/phase21-webui/`:

### 5.1 Work Board (`#/board`) 50/50 Split — Pipeline Queue & Live Card Inspector (Dark & Light)

![Work Board 50/50 Pipeline & Card Inspector — Dark](../images/phase21-webui/01-board-5050-dark.png)

![Work Board 50/50 Pipeline & Card Inspector — Light](../images/phase21-webui/02-board-5050-light.png)

### 5.2 Unified PIM (`#/pim` Left 50%) & Bio-Feedback (`#/bio` Right 50%) — Dark & Light

![Unified PIM & Bio-Feedback 50/50 — Dark](../images/phase21-webui/03-pim-bio-5050-dark.png)

![Unified PIM & Bio-Feedback 50/50 — Light](../images/phase21-webui/04-pim-bio-5050-light.png)

### 5.3 Sessions (`#/sessions`) 50/50 Roster, Watchdog & Live View with Optional Inline Steer (Dark & Light)

![Sessions 50/50 Roster & Live View with Optional Inline Steer — Dark](../images/phase21-webui/05-sessions-live-steer-dark.png)

![Sessions 50/50 Roster & Live View with Optional Inline Steer — Light](../images/phase21-webui/06-sessions-live-steer-light.png)

### 5.4 Sessions (`#/sessions`) 2-Year ISO-Week (`Mo–So`) Weekly Rollups — Gateway & Local Router (Dark & Light)

![Sessions 2-Year ISO-Week Weekly Rollups — Dark](../images/phase21-webui/07-sessions-weekly-rollups-dark.png)

![Sessions 2-Year ISO-Week Weekly Rollups — Light](../images/phase21-webui/08-sessions-weekly-rollups-light.png)

### 5.5 Host Debug & Presence Overview Panel — Right 50% over Unified Chat (Dark & Light)

![Host Debug & Presence Overview Panel — Dark](../images/phase21-webui/09-host-presence-debug-dark.png)

![Host Debug & Presence Overview Panel — Light](../images/phase21-webui/10-host-presence-debug-light.png)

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

## 7. Complete WebUI Inventory & Mandatory Legacy Deletion Checklist

Every UI surface across the entire `mypai` ecosystem is now accounted for and specified with zero orphaned views:

### 7.1 Complete Ecosystem UI Completeness Matrix

| UI Surface | Spec / Owner | Phase 21 Disposition |
| :--- | :--- | :--- |
| **Unified Chat (`#/chat`, Browser & `mypai-dropdown` Quake WebView)** | [Phase 21 Part 1](milestone21-unified-chat-spec.md) (`01..08*.png`) | **Locked** — primary landing view + centered Plan/Diff/A2UI/Wish overlays + inline Audio Dock |
| **Work Board (`#/board` + `Calibration`)** | This spec (§3.1, `01..02*.png`) | **Locked** — 50/50 Pipeline Queue + Live Card Inspector (`⤢ Fullscreen` expand) |
| **Unified PIM & Bio-Feedback (`#/pim`, `#/bio`)** | This spec (§3.2, `03..04*.png`) | **Locked** — single 50/50 view (PIM Left, Bio-Feedback Right, Upper passive / Lower interactive) |
| **Sessions, Telemetry, Live View/Steer & 2y Rollups (`#/sessions`)** | This spec (§3.3, `05..08*.png`) | **Locked** — 50/50 Roster + tabbed Telemetry / Weekly (2y) / Live View + optional CSRF Steer |
| **Host & Presence Panel (`Alt+R` / `Host ●`)** | This spec (§3.4, `09..10*.png`) | **Locked** — Right 50% overlay panel over any view (4-domain `Presence` + `Inference`/`Procs`/`Devices`/`System`) |
| **Auth Login (`/ui/login`) & Diff Renderer (`diff.html`)** | Existing Gateway server templates | **Keep minimal** — cookie sign-in gate and embedded syntax-highlighted diff viewer |
| **Subsystem Debug Backhatches (`:21080/ui`, `/dagu/`, `/pulse/`, Syncthing)** | Upstream / low-level debug only | **Keep as debug backhatches** — linked from `Host`; Pulse overlapping board/sessions/telemetry UI deduplicated in Wave 3 |

### 7.2 Mandatory Legacy Deletions (9 Svelte Components + 2 Desktop/TTY Clients)

Executed immediately on Phase 21 Wave 2 cutover (zero parallel shims or dead fallbacks — removing ~242 KB of legacy cluttered modal/header/view code):

- **Delete `web/src/components/AttentionView.svelte`** (folded into Unified Chat Right 50% Inbox + Decisions `Alt+4`).
- **Delete `web/src/components/HeaderBar.svelte`** (replaced globally by `BottomDock.svelte` + `HostPanel.svelte`).
- **Delete `web/src/components/BoardCardDetailModal.svelte`** (replaced by docked 50/50 `BoardInspectorPane.svelte`).
- **Delete `web/src/components/BoardRunLogModal.svelte`** (folded into `BoardInspectorPane` Tab 4 `Run Log` + `SessionLivePane`).
- **Delete `web/src/components/PlanPreviewModal.svelte`** (folded into `BoardInspectorPane` Tab 2 `Plan` + Unified Chat `Plan Overlay`).
- **Delete `web/src/components/SessionLiveModal.svelte`** and row-level Steer popovers inside `SessionsView.svelte` (replaced by `SessionLivePane.svelte`).
- **Delete `web/src/components/HostDrawer.svelte`** (replaced by `HostPanel.svelte`).
- **Delete `web/src/components/ChatLiveTraceOverlay.svelte`** (replaced by auto-collapsing inline `Tools (4) | Thinking` dual-pane).
- **Delete `web/src/components/VoiceModePanel.svelte`** (replaced by slim inline `Audio Dock` above Unified Chat composer).
- **Desktop/TTY legacy:** `bin/mypai-attention`, `src/mypai/desktop/attention_gui.py` (after extracting `DesktopVoiceNoteController`), `mypai-attention.desktop`, and `bin/principal-chat`.
- **Reusable primitives retained cleanly:** `Modal.svelte` (Chat review/form/wish overlays & `+ New Card`), `UiSurfaceRenderer.svelte`, `UiSurfaceNode.svelte`, `BoardDedupCard.svelte`, `AttachmentGallery.svelte`, `CallTreeBranch.svelte`, `ProcTreeBranch.svelte`, `ValidityCalibrationPanel.svelte`, and `ToastContainer.svelte`.

---

## 8. Frontend Stack Evaluation — Why Svelte 5 Remains Optimal

Before committing to the Wave 2 whole-WebUI refactor, we audited whether **Svelte 5 + Tailwind v4 + Vite 8 (Rolldown)** is still the best technology for MyPAI against real alternatives:

| Option | Fit for MyPAI (`WebKitGTK 6.0` `<30ms` Quake + Browser + 60 tok/s SSE + Strict CSP) | Verdict |
| :--- | :--- | :--- |
| **Svelte 5 (Runes) + Tailwind v4 + Vite 8 (Rolldown) + Native SVG** | Compiles away framework runtime (smallest RAM/CPU footprint inside permanently preloaded `mypai-dropdown` WebKitGTK alongside Strata's 24 GiB MoE); zero VDOM diffing during fast LLM token/tool streaming; static `web-dist/` under strict CSP (`0` extra daemons); preserves ~160 KB of tested pure-TS logic in `web/src/lib/` (`store`, `reconcile`, `sse`, `voice`, `board`, `telemetry`). | **Keep (Optimal)** |
| **SolidJS** | Similar compiled fine-grained reactivity and small footprint, but offers no meaningful technical win over Svelte 5 to justify rewriting `web/src/` and Vitest suites mid-Phase 21. | Skip (unnecessary rewrite tax) |
| **React 19 (+ Vite)** | Larger runtime + VDOM reconciliation overhead during high-frequency SSE streaming in WebKitGTK; third-party component library ecosystem is counterproductive for our bespoke zero-bloat 50/50 layout. | Skip (heavier runtime) |
| **HTMX / Alpine / Vanilla TS** | Minimal for static CRUD, but poorly suited to live SSE token/tool stream reconciliation, optimistic board state, multi-pane keyboard focus, and WebSocket `AudioWorklet` voice streaming (forces re-inventing a reactive store). | Skip (underpowered for live streaming state) |
| **Native GTK4 / Libadwaita** | Forces maintaining two separate UIs (desktop GTK4 + browser WebUI), contradicting single-surface consolidation. | Skip (violates single-surface rule) |

**Decision:** Stay on **Svelte 5 (Runes) + Tailwind v4 + Vite 8 (Rolldown)**, use **lightweight native inline SVG** for the 2-year ISO-week bar charts (zero heavy charting library dependencies), keep `web/src/lib/*` intact, and delete ~242 KB of legacy modal/header components in Wave 2.
