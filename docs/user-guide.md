# MyPAI User Guide (2D Spatial Console, Unified `mypai@mypai` & Zero-Wait Signal)

Everything you need to run MyPAI day to day across the **2D Spatial Console & Half/Full Svelte 5 WebUI (`:22085/ui`)**, the **`<30 ms` unified `mypai@mypai` GNOME Shell 51 extension & Quake Console (`Super+Shift+<`)**, and the **Zero-Wait Signal Companion** — unified onto one continuous conversation timeline with zero LLM calls on routine controls, decoupled `0`-LLM BioFeedback + Bodyscale, and kernel-enforced privacy isolation for personal LifeOS and PIM data.

```mermaid
flowchart LR
    WEB["2D Spatial Console (Half / Full :22085/ui)"]
    QKE["GNOME 51 mypai@mypai (Super+Shift+<)"]
    SIG["Zero-Wait Signal Companion"]
    GW["Principal Gateway (:22085)"]
    CHT["session:principal-chat"]
    BRD["Work Board & Dagu (25 DAGs)"]

    WEB & QKE & SIG <--> GW
    GW <--> CHT
    GW <--> BRD
```

---

## 1. The Three Daily Surfaces

All Principal interaction shares **one chronological conversation stream** (`webui`, `gnome-webview`, `signal`) and identical zero-LLM state transitions:

| Surface | Best For | Access |
| :--- | :--- | :--- |
| **GNOME 51 `mypai@mypai` Quake Console** | Instant `<30 ms` keyboard-first Half-GUI (`Left \| Middle \| Right` 50% dock) / `100%` Full-GUI console, live top-bar `myinfo` + agent cluster & `Super+Shift+<` toggle from any workspace | `Super+Shift+<` (or click right-side MyPAI icon cluster) |
| **2D Spatial Console (`:22085/ui`)** | Fullscreen/half-screen 5-row grid (`Sessions ↑ Chat ↓ Board ↓ PIM+Bio ↓ Host`), zero-flat-input Work Board modals, searchable `/hotkeys` (`?`), Call-Tree & ROI telemetry, and `0`-LLM BioFeedback + Bodyscale | `http://127.0.0.1:22085/ui` (UI password cookie) |
| **Zero-Wait Signal Companion** | Instant `0ms` `✓✓`+typing → `3s` `⏳` → edit-in-place `(edited)` replies, `/update`, `/approve`, `/askme`, `0`-LLM `/bio` polls & shorthand, 1-tap emoji reactions, `1,2,4` swipe-replies & Priority-0 `xxx` stop | Allowlisted `SIGNAL_OWNER_UUID` only |

---

## 2. Unified `mypai@mypai` GNOME Shell 51 Extension & Quake Console

`desktop/gnome-extension/mypai@mypai/` unifies the Quake Console and top-bar telemetry into **one** native GNOME Shell 51 extension (replacing legacy SNI `tray.py` and `mypai-dropdown@mypai`):

- **Left-aligned `myinfo` hardware telemetry strip (`show-myinfo: true`, `myinfo-position: 'left'`):** Displays CPU/GPU temps, **reclaimable-free RAM** (`MemAvailable + ZFS ARC reclaimable`), iGPU/dGPU remaining GiB colored by **inverse remaining-%** (`>30%` calm teal/neutral, `15–30%` amber, `<=10%` rose), optional monochrome Net/Disk rates (`show-net-disk: true`), and configurable hideable GNOME Overview/Activities button (`hide-activities-button: true`). Kernel sysfs/proc polling auto-pauses cleanly on screen lock.
- **Right-side MyPAI agent status cluster (`mypai-position: 'right'`):** Renders the canonical monochrome MyPAI emblem (`mypai-symbolic.svg`) + **LED · live tok/s · active agents · AP/AK** badges driven event-driven over `org.mypai.DesktopBridge` (`POST /v1/indicator`) — strictly zero-PII (zero message text or titles enter GNOME Shell JS):

  - **LED priority:** **Indigo** (Voice / Recording) > **Rose** (Urgent / High-Risk / Stalled) > **Amber** (Pending Action / DND) > **Emerald** (Working / Streaming) > **Dim Neutral** (Idle).
  - **Left-click** (or **`Super+Shift+<`**) toggles the Quake Console on the active monitor; **`Super+Shift+Y`** toggles Half (`50%`) ↔ Full (`100%`) geometry; the right-click menu & `prefs.js` switch the **3-way Half-GUI dock** (`Left 0–50%` | `Middle 25–75%` | `Right 50–100%`).
  - **Native `Main.messageTray` call detector:** Checks only `gsconnect` app/source ID + `muteCall` boolean action to suppress alerts during incoming calls (`ReportPhoneCallState`).
  - **Wayland hot-reload & silent upgrades:** `extension.js` + cache-busted `runtime.js` reloads cleanly on `gateway_system_upgrade` without logout, never steals focus or flashes a hidden Console, and posts replacing GNOME banners (`Upgrading…` → `Reload Complete` / `Failed`) once Gateway `/health` is back.
- **Zero disk cookie leakage, Overview icon & autosaved preferences (`mypai-dropdown.service`):** Authenticates via host-only `token:desktop-bridge` → single-use `/v1/ui/tickets` → ephemeral `HttpOnly` cookie (`WebKit.NetworkSession.new_ephemeral()`). `org.mypai.Dropdown.desktop` (`StartupWMClass=org.mypai.Dropdown`) renders the `mypai.svg` icon cleanly in GNOME Overview and Dash. UI preferences (`half`/`full`, `light`/`dark`, text zoom `80%–140%`, Focus Halo) autosave to `0600` `~/.config/mypai/console-prefs.json` and seed at `DOCUMENT_START` with zero theme flash. External links (`↗`, `target="_blank"`, `↗ Full`, `/dagu`, `/pulse`) mint tickets for Gateway routes, open in the default browser via `xdg-open`, and auto-hide the Console; Sign Out is hidden inside the integrated Console (shown once in Host Panel Tab 3 in regular browser sessions).

![Milestone 22 — 2D Spatial Console Full-GUI & Unified mypai@mypai Top Bar (Dark)](images/phase22/01-m22-console-2d-full-gnome-dark.png)

![Milestone 22 — 2D Spatial Console Full-GUI & Unified mypai@mypai Top Bar (Light)](images/phase22/01-m22-console-2d-full-gnome-light.png)

![Milestone 22 — Half-GUI Console, Zero-Flat-Input Modals & Searchable /hotkeys (Dark)](images/phase22/02-m22-console-half-modals-hotkeys-dark.png)

![Milestone 22 — Half-GUI Console, Zero-Flat-Input Modals & Searchable /hotkeys (Light)](images/phase22/02-m22-console-half-modals-hotkeys-light.png)

---

## 3. 2D Spatial Console & Keyboard-First WebUI (`http://127.0.0.1:22085/ui`)

Sign in with your KeePassXC entry (`mypai@gateway-ui.localhost`). Every screen sits on **5 vertically stacked 2D spatial rows** with GPU-composited `translate3d` slides and **zero top chrome** (anchored by the compact `BottomDock`):

- **Row order:** **`1 · Sessions`** ↑ **`2 · Chat` (home)** ↓ **`3 · Board`** ↓ **`4 · PIM+Bio`** ↓ **`5 · Host`** *(inline row, no floating drawer)*.
- **Half (`50%`) ↔ Full (`100%`) mode toggle (`Alt+Shift+F` or `f`):** Half-GUI (`Left | Middle | Right` dock) shows 1 half-page (drilling deeper flips right; `Esc` steps left); `100%` Full-GUI shows 2 adjacent half-pages side-by-side. Off-screen rows stay `inert` inside `overflow-clip` so `Tab` never scrolls or splits two rows.
- **Focus Halo (`Alt+Shift+H`):** Configurable unclipped inset ring following keyboard selection (`↑`/`↓`, `w`/`s`, `j`/`k`) across all 5 views (with toast feedback); pressing `Return` in Board or Decisions search unfocuses the input and restores pre-search selection.
- **Searchable `/hotkeys` modal (`?` or `/hotkeys`):** Always available from any slide/view, auto-focused to filter all 7 global desktop hotkeys and all in-app chords/descriptions (`Esc` closes cleanly).
- **Zero stray flat inputs & body-portaled modals:** Search focuses only on `/` (or click). All Work Board note-bearing and confirmation actions pop `BoardActionModal.svelte` portaled directly to `document.body` (`Enter` confirms, `Esc` cancels; background SSE refreshes never reset typed text or steal focus): `Verify Still Applicable` (`v`/`Shift+V`), `Replan Fresh` vs. `Extend on Branch` (`r`), `Merge Target ↔ Source` swap (`m`), `Park` (`p`), `Edit` (`e`), and permanent **`Delete` (`Del`)** (available on all cards including `parked`/`shipped`, disabled only while a Dagu run is active). Board card detail sub-tabs (`1..5`) stay remembered across cards.
- **Live Workflows, Recursive Call-Tree & Hook ROI (`#/sessions`):** Active Dagu workflows (`WK-xxxx · <dag>`) and live `Verify (v)` (`WK-xxxx · verify-applicable`) runs appear in **Active & Named Sessions** with streaming token/tool updates; **`Recent Finished (5)`** collapses duplicate `/new` resets, displays clean titles, and provides a **`Live`** button on completed Dagu & RPC runs. Drill down any turn via `GET /ui/telemetry/tree/{call_id}` (Turn Details hides empty local-router placeholders), inspect the Hook & Guard ROI strip (`GET /ui/telemetry/roi`), filter by `root_session_class` chips, and scan weekly anomaly pills alongside 2-year ISO-week rollups.
- **Decoupled `0`-LLM BioFeedback & Bodyscale (`#/bio`):** Native 14-day inline SVG trend strip (`All | Mind | Body | Scale`), 1-keystroke `±3` Mind ramp (zero excluded), `0–5` Body/Pain selector + region chips, and Bodyscale quick-log (`kg`, `fat%`, `muscle%`) writing directly to `$LIFEOS_CWD/USER/STATE/body.jsonl`.

![Milestone 22 — Decoupled 0-LLM BioFeedback & Bodyscale (Signal & WebUI Dark)](images/phase22/04-m22-biofeedback-signal-webui-dark.png)

![Milestone 22 — Decoupled 0-LLM BioFeedback & Bodyscale (Signal & WebUI Light)](images/phase22/04-m22-biofeedback-signal-webui-light.png)

### 3.1 Unified Chat (`#/chat` — Default Landing Route)

Legacy `#/attention` and `#/activity` hashes redirect cleanly to `#/chat`. All approvals (`AP-`), questions (`AK-`), Work Board gates (`plan_review`, `ship_review`), and unread informs (`IN-`) converge alongside your conversation stream:

- **Asymmetric bubbles & `0`-LLM timeline fold-in:** Resolving an `AP-`/`AK-`/Board gate or marking an `IN-` read persists a compact 1-line `action_resolution` or `inform_ack` pill directly into the stream without waking the LLM (`[Discuss]` explicitly brings it into the composer). Unread `IN-` handles/titles are injected passively into `<gateway-context>` and auto-marked read if you mention them in chat.
- **Auto-collapsing `Tools (4) | Thinking`:** Expands during active turns to show 4 tool rows side-by-side with the thinking stream, then collapses cleanly to `0 px` when idle.
- **Fused Command Deck:** Auto-growing single-row composer (`steer` default; `Tab`/`Enter`/`↑`/`↓` `/` slash command shelf), inline `[📎]` `[📷]` `[🎙]` (`Alt+E` Audio Dock), and `⚙` menu (including the **Friction & Issue Capture** toggle).
- **Right 50% Pane (`Inbox | Media | Decisions`, `Alt+W`):** Surfaces Approvals & Board Reviews (`Alt+1`), Structured Questions (`Alt+2`), Unread Notices & Incoming Media (`Alt+3`), and Decision & Audit History (`Alt+4`). Clicking **`Plan Overlay ↗`**, **`Diff & Proofs ↗`**, or **`Open Form Overlay ↗`** (`e`) opens centered overlays with zero page navigation.

![Unified Chat Fullscreen 50/50 — Dark](images/phase21/01-unified-chat-fullscreen-dark.png)

![Unified Chat Fullscreen 50/50 — Light](images/phase21/02-unified-chat-fullscreen-light.png)

![Unified Chat Half-Screen Dual States — Dark](images/phase21/03-unified-chat-halfscreen-dark.png)

![Unified Chat Half-Screen Dual States — Light](images/phase21/04-unified-chat-halfscreen-light.png)

![Review Overlays, Decision History & Media Tray — Dark](images/phase21/07-overlays-and-history-dark.png)

![Review Overlays, Decision History & Media Tray — Light](images/phase21/08-overlays-and-history-light.png)

### 3.2 Work Board 50/50 (`#/board`)

Replaces horizontal scrolling Kanban columns and full-overlay modals with a **Left 50% Vertical Grouped Pipeline Queue** (`NEEDS YOU → IN FLIGHT → BACKLOG → IDEAS → collapsed SHIPPED/PARKED`) and a **Right 50% Live 5-Tab Card Inspector** (`1 Overview | 2 Plan | 3 Diff & Proofs | 4 Run Log | 5 Routing`):

- **Fast filtering & reorder:** Inline search (`WK-` ID or text), scope switch (`All | Priv | Hyb`), sort selector, compact WIP counter, `Calib` agreement matrix toggle, inline `Promote` / `Approve Plan` / `Ship` / `Park`, and Backlog `↑`/`↓` reorder (`POST /ui/board/reorder`).
- **Sticky decision bar & `⤢ Fullscreen` (`Alt+F`):** Expand `Diff & Proofs` (`diff.html` inside sandboxed opaque-origin `<iframe>`) or `Plan` fullscreen while keeping `adjust | extend | replan` revision controls anchored at the bottom.

![Work Board 50/50 Pipeline & Card Inspector — Dark](images/phase21-webui/01-board-5050-dark.png)

![Work Board 50/50 Pipeline & Card Inspector — Light](images/phase21-webui/02-board-5050-light.png)

### 3.3 Unified PIM & Bio-Feedback 50/50 (`#/pim`, `#/bio`)

PIM and Bio-Feedback sit side-by-side without sub-tab switching (`#/bio` focuses the right half on wide screens and opens directly to Bio-Feedback on half-screen):

- **Left 50% — Read-Only PIM:** Upper `Read-Only Mail Inbox` + Lower `Today & Upcoming Agenda` (active/up-next card folded directly into `Today`, plus `[Discuss in Chat]` and `[↻ Refresh PIM]`). Surfaces explicit `Degraded` banners if IMAP/CalDAV credentials are missing or stale instead of hiding errors as empty lists.
- **Right 50% — Bio-Feedback:** Upper `14-Day Chronological History` (`All | Mind | Body | Pain-Free`) + Lower `Current Mind & Body State` (`±3` Mind ramp + `0–5` WellTrack Body state + `[+ Start Check-In (/bio)]`).

![Unified PIM & Bio-Feedback 50/50 — Dark](images/phase21-webui/03-pim-bio-5050-dark.png)

![Unified PIM & Bio-Feedback 50/50 — Light](images/phase21-webui/04-pim-bio-5050-light.png)

### 3.4 Sessions, Live View / Steer & 2-Year Weekly Rollups (`#/sessions`)

- **Left 50% — Compact KPI Bar & Formal Session Roster:** Single-line usage summary (`24h | 7d | 30d`, Tokens, Cache %, Turns, `Est. API` from SSOT `config/pricing.yml`, expandable `Breakdown ▸`), formal session lifecycle states (`STANDBY`, `IDLE`, `WAITING`, `RUNNING`, `STALLED`, `ABORTED`, `FINISHED`), Two-Stage Stall Watchdog alerts (`[Live]` `[Abort]`), and recent finished agents.
- **Right 50% — Tabbed Contextual Slot (`1 Telemetry | 2 Weekly (2y) | 3 Live`):**

  - **`1 Telemetry`:** Unified `Flat | Call Tree` table with nested `hook:*` child rows and on-demand `local-router` HTTP request drill-down.
  - **`3 Live` (50/50 & `⤢ Fullscreen` `Alt+F`):** Docked live inspector (`Tools/Steps` left, `Thinking/Log Tail` right when fullscreen). Displays a strict **`READ-ONLY`** badge for non-steerable targets (`dagu:*`, `agy:*`, `pulse`) and surfaces a CSRF-gated inline **`Steer | Follow-up` + `Abort`** bar only when `steerable: true` is granted server-side (`session:principal-chat`, `session:lifeos-ops`, live `omp` `pid:*`).
  - **`2 Weekly (2y)`:** Interactive 104-week (`Monday–Sunday`, `Europe/Berlin`) ISO-week bar charts and Week-A vs. Week-B / `YoY (W-52)` diff tables for both **`mypai-gateway`** (`GET /ui/telemetry/weekly`) and **`local-router`** (`GET /v1/usage/weekly`), shown side-by-side in `⤢ Fullscreen`.

![Sessions 50/50 Roster, Watchdog & Live View — Dark](images/phase21-webui/05-sessions-live-steer-dark.png)

![Sessions 50/50 Roster, Watchdog & Live View — Light](images/phase21-webui/06-sessions-live-steer-light.png)

![Sessions 2-Year ISO-Week Weekly Rollups — Dark](images/phase21-webui/07-sessions-weekly-rollups-dark.png)

![Sessions 2-Year ISO-Week Weekly Rollups — Light](images/phase21-webui/08-sessions-weekly-rollups-light.png)

### 3.5 Host & Presence Panel (`Alt+R` / `Host ●`)

Opens over the Right 50% slot on any view (full-width sheet on half-screen) without obstructing your active Chat, Board, PIM, or Sessions workspace:

- **Header controls:** Live daemon health pill, **Console Font Size stepper** (`A− | 100% | A+`, `80%–140%` in `5%` steps, persisted across tabs; also `Ctrl++` / `Ctrl+-` / `Ctrl+0`), 3-state **Theme switcher** (`Auto | Light | Dark`), force refresh, and `Esc` close.
- **4 Tabs (`1..4` when Host row is focused):**

  1. **`1 Presence` (All 7 Live Signals):** 4-mode routing selector (`Auto | Desktop | Mobile | DND`), **Last Chat Interaction** (`<surface> · X min ago` + `2h` starter continuity timer), **Silent Hours** (`Europe/Berlin` active/inactive + countdown), **Desktop DND & Lock/Meeting State**, **Mobile & Call (GSConnect)** (`IN CALL` badge), **Desktop Music (MPRIS)** with inline `[⏸ Pause / ▶ Play]` `[⏭ Next]` controls (`POST /ui/host/media`), and **Microphone Recording** status, plus 5 daemon LEDs and single-origin `/dagu/` & `/pulse/` links.
  2. **`2 Inference`:** GPU/iGPU VRAM & temperature, Strata slot usage, S3 sleep hook status, and 24h `Model → |_ Agent` breakdown.
  3. **`3 System`:** Control Plane daemon quick links, fused **Systemd Units & Processes** tables and slice trees (`All | MyPAI | Inference`), and browser-only **`Sign Out`** (hidden inside the integrated GNOME Console).
  4. **`4 Devices`:** Paired GSConnect actions (`Ping`, `Ring Phone`, `Pause Media`, `Share URL/Text`).

![Host Debug & Presence Overview Panel — Dark](images/phase21-webui/09-host-presence-debug-dark.png)

![Host Debug & Presence Overview Panel — Light](images/phase21-webui/10-host-presence-debug-light.png)

---

## 4. Dedicated Signal Companion Feature Guide

Signal (`signal-cli` JSON-RPC + SSE on `:20888`) is designed specifically for **zero-clutter mobile & away-from-desk operation** using native Signal mechanics (styled text, single emoji reactions, swipe-quote replies, read receipts, typing indicators, single editable progress bubbles, and voice notes).

### 4.1 Zero-Typing Parity Triage Commands (`0` LLM)

All 6 Signal parity commands work identically in WebUI `#/chat` and Signal without waking an LLM:

- **`/update`** *(alias of `/status`)*: Sends one compact digest card summarizing open Approvals (`AP-`), Work Board gates (`plan_review`, `ship_review`), Questions (`AK-`), and Unread Notices (`IN-`).
- **`/approve` (0 args)**: Launches an interactive one-card-at-a-time stepper through every waiting `AP-` approval and Work Board gate (or use `/approve <id> [note]` / `/ok <id>` directly).
- **`/askme`**: Steps through waiting `AK-` questions one at a time, automatically splitting multi-field A2UI forms into single focused prompts.
- **`/wish <note>`**: Files a `FB-<uuidv7>` UI wish directly into the shared wish queue.
- **`/bio`**: Triggers an on-demand `(Bio)-Feedback` check-in (`POST /v1/biofeedback/checkin`).
- **`/friction [on|off]`**: Toggles automatic Session Friction & Issue distillation into Work Board `ideas` (default `off`).

### 4.2 All-Message Actionable Reactions & Zero-Spam `✅` Acks

Gateway indexes message references across all `principal_chat_turns` so reactions work intentionally on approvals, board gates, questions, notices, and regular assistant turns:

| Reaction | Where Used | Deterministic Behavior |
| :---: | :--- | :--- |
| **`👍`** | `AP-` approvals, Work Board gates, assistant draft previews | Approves / ships / executes attached preview; Gateway reacts **`✅`** onto the resolved card (zero extra `"✓ Approved"` bubble spam) and advances `/approve` to the next item |
| **`👎`** | `AP-` approvals, Work Board gates | Sends a 1-line prompt: `"✏️ Note for Deny/Revision? Reply with text or voice, or react ⏭️ to skip"` |
| **`🔍`** | `AP-` approvals with plan, Work Board `plan_review` / `ship_review` | Attaches the full structured plan or zoomable `diff.png` + `diff.html` directly in Signal |
| **`⏸️`** | Work Board cards | Parks the card cleanly without opening WebUI |
| **`⏭️`** | `/approve` stepper, `👎` note prompt | Skips to the next pending item or skips adding a deny note |
| **`1️⃣`–`4️⃣`** | Single-select `AK-` questions | 1-tap answer with **`✅`** reaction-ack (`0` LLM) |
| **`↩️`** | Parsed multi-select confirmation | Reopens the answer within `2 minutes` to edit |
| **`👀`** | Standalone `IN-` notices | Silently marks read (`0` LLM, zero reply clutter) |
| **`❓`** | Assistant chat turns | Asks `session:principal-chat` to elaborate on that message |
| **`📌`** | Any message | Saves the item as a new Work Board `ideas` card |

### 4.3 Deterministic `0`-LLM Swipe-Reply Grammars & Voice Notes

- **Multi-select & option + note (`0` LLM):** Swipe-reply on any `AK-` question with comma- or space-separated option numbers plus an optional note — e.g. **`1,2,4 keep backhatch strictly loopback-only`**. Gateway parses deterministically, reacts **`✅`**, and replies with a 2-line confirmation (`React ↩️ within 2m to edit`).
- **1-step Board revision (`0` LLM):** Swipe-reply directly on a Work Board review card with **`adjust: <note>`**, **`extend: <note>`**, or **`replan: <note>`** to skip the `👎` prompt and trigger `request-changes` immediately.
- **Voice notes:** Send any Signal audio clip for free-text chat, swipe-reply discussion, or deny/revision feedback notes — Gateway transcribes locally with CPU `sherpa-onnx` (`:20090`) and never guesses structured multi-select option numbers from audio.

### 4.4 Zero-Wait Signal Choreography, `✓✓` Receipts, Priority-0 `xxx` Stop & Starters

- **Zero-Wait Response Timeline (`0ms` plain text; `1.5s` grace strictly for bare attachment-only drops):**

  - **`0ms`:** Send `✓✓` read receipt + native typing indicator + start turn immediately (legacy `2.5s`/`8s` coalescer deleted).
  - **`3.0s`:** Send **one minimal editable `⏳` bubble** (no `"Working…"` text).
  - **`8.0s`** (extended reasoning without tool call): Edit in-place → **`⏳ Thinking…`**.
  - **Tool execution:** Edit in-place → **`⏳ <tool>: <concise target>`** (throttled `>= 2.0s`).
  - **Mid-turn steer:** Instant **`👀`** reaction on your steer message; keeps editing the **same** `⏳` bubble.
  - **Completion:** Edit the final reply **in-place (`(edited)`)** directly onto the `⏳` bubble (`0 DELETED`; chunks only past `SIGNAL_EDIT_MAX_CHARS = 3500`).
  - **Quiet Pending-Decisions Micro-Notice:** When unread `AP-`/`AK-`/Board gates exist after a reply finishes, sends ONE `noUrgent` 1-line notice (`📋 Waiting: ... — /update or /approve`), throttled on count-change or `15m`.
- **`✓✓` Read Receipts, `editMessage`/`remoteDelete` & Unread-Timeout Auto-Cancel:** Reading a message in Signal silently records `read_at`, auto-cancels pending unread-timeout escalations, closes redundant GNOME desktop banners, and publishes SSE `chat_read_receipt`.
- **Priority-0 `xxx` (or `/stop`) Instant Queue-Purge Stop:** Immediately aborts the active `session:principal-chat` turn, cancels grace timers, purges queued steers and outbound `SignalChannel._queue` messages, and replies `"ok, stopped, cleared pending sends too, waiting for you."`
- **Decoupled `0`-LLM `/bio` & Bodyscale Voice Auto-Log:** Send `/bio` for 1-tap polls or shorthand (`/bio +2 b1 neck slept well`), or a voice note (`"weight 78.4 fat 14.2"`) logged directly to `USER/STATE/body.jsonl`.
- **Proactive `ConversationStarter` (`2h` Continuity):** Rituals like `morning-brief` and `evening-review` call `POST /v1/chat/starters`, persisting a `STARTER` bubble in the shared stream and routing to whichever surface you used within the last `2 hours` (or `preferred_if_unsure` when away, respecting DND and silent hours).

![Milestone 22 — Zero-Wait Signal Choreography, Steer & Edit-In-Place (Dark)](images/phase22/03-m22-signal-choreography-steer-dark.png)

![Milestone 22 — Zero-Wait Signal Choreography, Steer & Edit-In-Place (Light)](images/phase22/03-m22-signal-choreography-steer-light.png)

### 4.5 Signal FigCraft Mockup Boards (All 4 Boards — Dark & Light)

#### Board 1 — `/update` Digest, `/approve` Stepper, `/askme` & Standalone `IN-` Notices

![Signal Board 1 Triage & Inbound Media — Dark](images/phase21/09-signal-triage-and-reviews-dark.png)

![Signal Board 1 Triage & Inbound Media — Light](images/phase21/10-signal-triage-and-reviews-light.png)

#### Board 2 — Proactive Starters (`>2h` Continuity), Actionable Reactions & Live Steer

![Signal Board 2 Starters & Continuity — Dark](images/phase21/11-signal-starters-and-continuity-dark.png)

![Signal Board 2 Starters & Continuity — Light](images/phase21/12-signal-starters-and-continuity-light.png)

#### Board 3 — Work Board Plan/Verify Reviews, `1,2,4` Multi-Select + Notes & Voice Feedback

![Signal Board 3 Board Approvals & Multi-Select — Dark](images/phase21/13-signal-board-and-selections-dark.png)

![Signal Board 3 Board Approvals & Multi-Select — Light](images/phase21/14-signal-board-and-selections-light.png)

#### Board 4 — `✓✓` Read Receipts, Priority-0 `xxx` Queue-Purge Stop & Parity Commands

![Signal Board 4 Receipts, Priority-0 Stop & Parity Commands — Dark](images/phase21/15-signal-receipts-stop-commands-dark.png)

![Signal Board 4 Receipts, Priority-0 Stop & Parity Commands — Light](images/phase21/16-signal-receipts-stop-commands-light.png)

---

## 5. Unified `/` Slash Commands (WebUI, Quake & Signal)

All chat surfaces share one deterministic registry (`src/mypai/gateway/slash_commands.py`, exposed at `GET /{v1,ui}/chat/commands`, zero LLM calls):

| Command | Aliases | Purpose |
| :--- | :--- | :--- |
| `/help [cmd]` | — | Categorized command overview or single-command usage |
| `/status` | `/update` | Live digest of open approvals, board gates, questions, unread notices & status |
| `/wish <note>` | — | File a `FB-<uuidv7>` visual UI wish directly to the shared wish queue |
| `/hotkeys [filter]` | `/keys` | Open the searchable Hotkeys modal or filter shortcut reference |
| `/bio [+2 b1 neck note \| weight 78.4 fat 14.2 muscle 61.5]` | — | `0`-LLM BioFeedback & Bodyscale logging (`body.jsonl`) or 1-tap Signal poll |
| `/mode [auto\|desktop\|mobile\|dnd [dur]]` | `/dnd` | View or switch 4-mode presence routing (e.g. `/dnd 30m`) |
| `/new` | — | Close active session cleanly and prepare a fresh `session:principal-chat` |
| `/close` | — | Summarize (`tiny`) and return `session:principal-chat` to `standby` (`0 MiB`) |
| `/abort` | `/stop` | Abort active turn & purge pending queue (same Priority-0 path as `xxx`) |
| `/queue <msg>` | — | Queue a `follow_up` message after the active turn |
| `/friction [on\|off]` | — | Inspect or toggle automatic Friction & Issue distillation into Work Board `ideas` |
| `/approvals` | — | List open Principal approval requests |
| `/ok [id] [note]` | `/approve` | 0-arg interactive `/approve` stepper, or direct approval by handle/`AP-` ID |
| `/no <id> [note]` | `/deny` | Deny a pending request by short handle or `AP-` ID |
| `/askme` | — | Interactive step-through of all waiting `AK-` questions |
| `/board [list\|add\|promote\|ok\|ship\|changes\|merge\|verify\|park\|resume ...]` | — | Inspect, verify applicability, or transition Work Board cards |
| `/ps` | — | List live gateway sessions, `omp` mesh peers, and running Dagu workflows |
| `/steer <target> <msg>` | — | Send live steer/follow-up into `session:<name>`, `pid:<N>`, or `self` (audit-logged) |
| `/run [dag] [args]` | `/workflow`, `/workflows` | List Dagu workflows or trigger a run |
| `/system [upgrade [target]\|restart <unit>]` | — | Request a `HIGH-RISK` approval-gated host upgrade or service restart |

---

## 6. Conflict-Free German ISO QWERTZ Keyboard Map & 3-Mode Voice

Engineered around the left-hand German ISO QWERTZ cluster (`< a y s w x e d c` + `1–5` + `Ctrl+Alt+Space`) — zero right-hand `0`, zero `Q`, and zero LibreWolf/browser/readline conflicts (`Alt+1..8`, `Alt+D`, `Alt+←/→`, `Alt+F`).

### 6.1 7 Locked Global Desktop Hotkeys (native `mypai@mypai` & `shortcuts.py`)

Legacy browser-opening globals (`Super+Shift+{W,D,X}`) are retired cleanly:

| Shortcut | Action |
| :--- | :--- |
| **`Super + Shift + <`** | **Central MyPAI Key:** Toggle `<30 ms` Quake Console (last state; bound as `<Super>greater` / `<Super><Shift>less`) |
| **`Super + Shift + A`** | Open Quake Console focused on **Attention Inbox** |
| **`Super + Shift + Y`** | Toggle **Half (`50%`) ↔ Full (`100%`)** Quake Console geometry |
| **`Super + Shift + S`** | Interactive GNOME portal **Screen Capture** (`mypai-capture` → attaches `AT-*`) |
| **`Ctrl + Alt + Space`** | **Voice Mode 1 — Dictate, Clean & Paste** (MPRIS pause + PipeWire mute → `sherpa-onnx` STT → `tiny` cleanup → Wayland `Ctrl+V` paste + unconditional restore) |
| **`Super + Shift + E`** | **Voice Mode 2 — Quick Voice Note** (`VoiceNoteRouter` → `bodyscale \| board \| wish \| note \| chat`; auto-pops Quake on `chat`) |
| **`Super + Shift + C`** | **Voice Mode 3 — Live Voice / Audio Dock** (opens Quake Console with inline `ChatAudioDock` over `WS /ui/voice/realtime`) |

### 6.2 Conflict-Free In-App Console & WebUI Shortcuts

| Scope | Shortcut | Behavior |
| :--- | :--- | :--- |
| **2D Spatial Grid** | `Alt+Shift+W/S` *(or `Alt+Shift+↑/↓`)* | Slide vertically across `Sessions ↑ Chat (home) ↓ Board ↓ PIM+Bio ↓ Host` |
| **Horizontal Depth** | `Alt+Shift+A/D` *(or `Alt+Shift+←/→`)* | Slide horizontal depth (`Main → Detail → Fullscreen`) or focus |
| **Direct Row Jump** | `Alt+Shift+1..5` | `1` Sessions · `2` Chat · `3` Board · `4` PIM+Bio · `5` Host |
| **Viewport & Halo** | `Alt+Shift+F` *(or `f`)* / `Alt+Shift+H` | Toggle Half (`50%`) ↔ Full (`100%`) / Toggle **Focus Halo** ON/OFF |
| **Focus & Discovery** | `Tab` / `/` / `?` *(or `/hotkeys`)* / `i` | Left↔Right pane focus / Search / **Searchable Hotkeys modal** / Focus Chat composer |
| **Halo & Sub-Tabs** | `↑`/`↓`, `w`/`s`, `j`/`k`, `1..5` | Move Focus Halo; jump remembered Board sub-tabs or pick Ask option |
| **Card Actions** | **`a`** / `x` / `e` / `d` / `v` (`Shift+V`) / `m` / `p` / `r` / `Del` | Unified **Approve/Promote/Ship** / Deny / Edit / Discuss / **Verify (All)** / **Merge** / Park·Resume / **Replan** / **Delete** |
| **Layered `Esc`** | `Esc` | Close open modal → Clear search / close `/hotkeys` → Step horizontal depth back ← |

---

## 7. Daily Rituals, PIM & Troubleshooting

- **Read-only PIM (`local-pim`):** Syncs calendar, contacts, and mail strictly read-only every 30 minutes (`pim-sync-local.yaml`, DAG-scoped secrets). Verify health with `local-pim doctor` (zero secret echo). See [Operations — PIM Activation](operations.md#pim-activation-local-pim-doctor-guide).
- **Morning Brief (`08:30`) & Evening Review (`21:30`):** Deterministic DAGs assemble `local-pim recap --no-refresh`, Mind/Body state, OpenLoops, and Work Board summaries, then deliver via `POST /v1/chat/starters` (`2h` surface continuity).
- **Quick troubleshooting:**

  - **Quake Console does not toggle on `Super+Shift+<`:** Verify `systemctl --user is-active mypai-dropdown.service` and `gnome-extensions info mypai@mypai` (`STATE: ACTIVE`).
  - **Missing PIM entries:** Run `local-pim doctor --json` inside `local-lifeos` (or via `session:lifeos-ops`) to check credentials and snapshot freshness.
  - **No inline Steer bar in `#/sessions` Live View:** Only server-verified steerable targets (`session:principal-chat`, `session:lifeos-ops`, live `omp` `pid:*`) expose inline Steer; `dagu:*`, `agy:*`, and `pulse` intentionally display `READ-ONLY`.
  - **Backlog `↑`/`↓` arrows disabled in `#/board`:** Clear search/scope filters and return sort to Priority/Rank.
