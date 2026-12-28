# MyPAI User Guide (WebUI 50/50, Quake Dropdown & Signal Companion)

Everything you need to run MyPAI day to day across **Whole-WebUI 50/50 (`:22085/ui`)**, the **`<30 ms` GNOME 51 Quake Dropdown (`Super+Shift+Y`)**, and the **Signal Companion** — unified onto one continuous conversation timeline with zero LLM calls on routine controls and kernel-enforced privacy isolation for personal LifeOS and PIM data.

```mermaid
flowchart LR
    WEB["Whole-WebUI 50/50 (:22085/ui)"]
    QKE["GNOME 51 Quake Dropdown (Super+Shift+Y)"]
    SIG["Signal Companion (Phone / Desktop)"]
    GW["Principal Gateway (:22085)"]
    CHT["session:principal-chat"]
    BRD["Work Board & Dagu (25 DAGs)"]

    WEB & QKE & SIG <--> GW
    GW <--> CHT
    GW <--> BRD
```

---

## 1. The Three Daily Surfaces

Milestone 21 consolidated all Principal interaction into three zero-clutter surfaces sharing **one chronological conversation stream** (`webui`, `gnome-webview`, `signal`) and identical zero-LLM state transitions:

| Surface | Best For | Access |
| :--- | :--- | :--- |
| **GNOME 51 Quake Dropdown** | Instant `<30 ms` keyboard-first chat, triage, screen capture, voice notes & top-bar LED awareness from any workspace | `Super+Shift+Y` (or left-click top-bar `MP` indicator) |
| **Whole-WebUI 50/50** | Fullscreen/half-screen Unified Chat, Work Board Pipeline & Diff Inspector, PIM + Bio-Feedback, Sessions Live/Steer & 2-Year Weekly Rollups, Host & Presence | `http://127.0.0.1:22085/ui` (UI password cookie) |
| **Signal Companion** | Mobile & away-from-desk triage (`/update`, `/approve`, `/askme`), 1-tap emoji reactions, deterministic `1,2,4` multi-select swipe-replies, Priority-0 `xxx` emergency stop & voice notes | Allowlisted `SIGNAL_OWNER_UUID` only |

---

## 2. GNOME 51 Quake Dropdown & Top-Bar Indicator

`bin/mypai-dropdown` (`mypai-dropdown.service`) keeps a single borderless, square-corner GTK4 + ephemeral `WebKitGTK 6.0` window permanently preloaded on `http://127.0.0.1:22085/ui#/chat?surface=dropdown` across the full monitor width flush beneath the GNOME top bar:

- **Zero disk cookie leakage:** Authenticates via host-only `token:desktop-bridge` → one-time `/v1/ui/tickets` → in-memory ephemeral `HttpOnly` cookie (`WebKit.NetworkSession.new_ephemeral()`). External links open via `xdg-open`; microphone capture is granted strictly for loopback `http://127.0.0.1:22085`.
- **GNOME Shell 51 Companion Extension (`mypai-dropdown@mypai`):** Renders the native top-bar **`MP`** indicator with a colored live **LED dot** and non-PII numeric badge(s) driven over `org.mypai.DesktopBridge` (zero message text or titles cross into GNOME Shell JS):

  - **LED priority:** **Indigo** (Voice / Recording) > **Rose** (Urgent / High-Risk / Stalled) > **Amber** (Pending Action / DND) > **Emerald** (Working / Streaming) > **Dim Neutral** (Idle).
  - **Left-click** (or **`Super+Shift+Y`**) toggles the Quake dropdown on the active monitor.
  - **Right-click** opens a compact menu for 4-mode routing (`Auto | Desktop | Mobile | DND`), Dictate / Voice Note, Screen Capture, Capture UI Wish (`FB-`), and Open Full Browser.

![GNOME 51 Quake Dropdown — Dark](images/phase21/05-gnome-quake-dropdown-dark.png)

![GNOME 51 Quake Dropdown — Light](images/phase21/06-gnome-quake-dropdown-light.png)

---

## 3. Whole-WebUI 50/50 (`http://127.0.0.1:22085/ui`)

Sign in with your KeePassXC entry (`mypai@gateway-ui.localhost`). Every screen shares one uniform **zero-top-chrome `100dvh` 50/50 shell** anchored by a single `~28–30 px` **Fused Bottom Dock** (`MP · Chat | Board | PIM | Sess` · center live status pill · right `AP/AK/IN`, `Auto·Desk ▾`, `Host ●`).

- **Consistent vertical ergonomics:** **Upper half = passive streams & history**, **Lower half = active controls** anchored directly above the bottom dock.
- **Responsive adaptation:** Wide viewports (`>= 1180 px` and `aspect >= 1.15`) display side-by-side 50/50 panes; half-screen windows swap cleanly with **`Alt+S`**; deep right-pane inspectors expand to **`⤢ Fullscreen`** with **`Alt+F`** (`Esc` steps back).
- **Zero-value & zero-plumbing hygiene:** Zero counts (`0 unread`, `0 errors`, `rev 0`), healthy contact totals, and internal filenames/endpoints stay hidden until actionable.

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

- **Header controls:** Live daemon health pill, 3-state **Theme switcher** (`Auto | Light | Dark`), force refresh, and `Esc` close.
- **5 Tabs (`Alt+1..5`):**

  1. **`1 Presence` (All 7 Live Signals):** 4-mode routing selector (`Auto | Desktop | Mobile | DND`), **Last Chat Interaction** (`<surface> · X min ago` + `2h` starter continuity timer), **Silent Hours** (`Europe/Berlin` active/inactive + countdown), **Desktop DND & Lock/Meeting State**, **Mobile & Call (GSConnect)** (`IN CALL` badge), **Desktop Music (MPRIS)** with inline `[⏸ Pause / ▶ Play]` `[⏭ Next]` controls (`POST /ui/host/media`), and **Microphone Recording** status, plus 5 daemon LEDs and single-origin `/dagu/` & `/pulse/` links.
  2. **`2 Inference`:** GPU/iGPU VRAM & temperature, Strata slot usage, S3 sleep hook status, and 24h `Model → |_ Agent` breakdown.
  3. **`3 Procs`:** Systemd unit states and slice process trees (`All | MyPAI | Inference`).
  4. **`4 Devices`:** Paired GSConnect actions (`Ping`, `Ring Phone`, `Pause Media`, `Share URL/Text`).
  5. **`5 System`:** Detailed daemon diagnostics, single-origin proxy status, and `Sign Out`.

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

### 4.4 `✓✓` Read Receipts, Priority-0 `xxx` Stop, Working State & Starters

- **`✓✓` Read Receipts & Unread-Timeout Auto-Cancel:** Reading a message in Signal silently records `read_at`, auto-cancels pending unread-timeout escalations, closes redundant GNOME desktop banners, and publishes SSE `chat_read_receipt` to open WebUI / Quake tabs.
- **Priority-0 `xxx` (or `/stop`) Instant Queue-Purge Stop:** Immediately aborts the active `session:principal-chat` turn, cancels coalescer/grace timers, purges queued steers and outbound `SignalChannel._queue` messages, and replies `"ok, stopped, cleared pending sends too, waiting for you."`
- **Calm Working Indicator:** Uses Signal's native typing indicator for turns `< 5 s` and at most **one editable `⏳ Working…`** progress bubble for longer tool runs (zero message spam). Any new message mid-turn steers live (`👀`).
- **Proactive `ConversationStarter` (`2h` Continuity):** Rituals like `morning-brief` and `evening-review` call `POST /v1/chat/starters`, persisting a `STARTER` bubble in the shared stream and routing to whichever surface you used within the last `2 hours` (or `preferred_if_unsure` when away, respecting DND and silent hours).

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
| `/bio` | — | Trigger an on-demand `(Bio)-Feedback` check-in (`POST /v1/biofeedback/checkin`) |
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
| `/board [list\|add\|promote\|ok\|ship\|changes\|merge\|park\|resume ...]` | — | Inspect or transition Work Board cards |
| `/ps` | — | List live gateway sessions, `omp` mesh peers, and running Dagu workflows |
| `/steer <target> <msg>` | — | Send live steer/follow-up into `session:<name>`, `pid:<N>`, or `self` (audit-logged) |
| `/run [dag] [args]` | `/workflow`, `/workflows` | List Dagu workflows or trigger a run |
| `/system [upgrade [target]\|restart <unit>]` | — | Request a `HIGH-RISK` approval-gated host upgrade or service restart |

---

## 6. Left-Hand German QWERTZ Keyboard Map & 3-Mode Voice

Engineered around the left-hand German QWERTZ cluster (`a y s w x e d c` + `1 2 3 4` + `Ctrl+Alt+Space`) — zero right-hand `0`, zero `Q`, and zero browser conflicts.

### 6.1 Global Desktop Shortcuts (`mypai-desktop-bridge` + `mypai-hotkey-setup --install`)

| Shortcut | Action |
| :--- | :--- |
| **`Super + Shift + Y`** | Toggle **GNOME 51 Quake Unified Chat Dropdown** (same as top-bar `MP` click) |
| **`Super + Shift + A`** | Open Quake Dropdown focused on **Approvals & Actionable Inbox** |
| **`Super + Shift + D`** | Open/focus full-browser **Unified Chat** (`#/chat`) |
| **`Super + Shift + W`** | Open **Work Board** (`#/board`) |
| **`Super + Shift + S`** | Interactive GNOME portal **Screen Capture** (`mypai-capture` → attaches `AT-*`) |
| **`Super + Shift + X`** | Open **Sessions & Telemetry** (`#/sessions`) |
| **`Ctrl + Alt + Space`** | **Voice Mode 1 — Dictate, Clean & Paste** (MPRIS pause + PipeWire mute → `sherpa-onnx` STT → `tiny` cleanup → Wayland `Ctrl+V` paste + unconditional restore) |
| **`Super + Shift + E`** | **Voice Mode 2 — Inbound Voice Note** (`VoiceNoteRouter` → `board \| wish \| note \| chat`; auto-pops Quake Dropdown if routed to `chat`) |
| **`Super + Shift + C`** | **Voice Mode 3 — Live Voice Chat / Audio Dock** (opens Quake Dropdown with inline `ChatAudioDock` active over `WS /ui/voice/realtime`) |

### 6.2 In-App WebUI & Quake Shortcuts

| Scope | Shortcut | Behavior |
| :--- | :--- | :--- |
| **Primary Views** | `Alt+Shift+1` / `2` / `3` / `4` | Switch between **Chat** / **Work Board** / **PIM+Bio** / **Sessions** |
| **Global Shell** | `Alt+R` / `Alt+F` / `Alt+S` | Toggle **Host & Presence** / Toggle **`⤢ Fullscreen` Inspector** / Swap **Half-Screen** panes (rotates Chat lower dual-slot) |
| **Chat Focus** | `Alt+Y` / `Alt+W` / `Alt+A` / `Alt+E` | Focus Composer / Toggle Right 50% pane / Toggle `Tools\|Thinking` / Toggle inline **Audio Dock** |
| **Chat Quick Actions** | `Alt+C` / `Alt+D` / `Alt+X` | Screen Capture / Discuss selected item / **Abort** active turn |
| **Context Tabs** | `Alt+1`–`Alt+5` | Jump between active view tabs (Chat `Inbox/Questions/Notices/Decisions`, Board `1..5`, Sessions `Telemetry/Weekly/Live`, Host `1..5`) |
| **Card Actions** | `w`/`s` (or `↑`/`↓`), `1`–`4`, `a`/`x`/`e`/`d`/`c` | Navigate items; pick options; Approve (`2-step` on `HIGH-RISK`), Deny/Dismiss, Open Overlay, Discuss, Mark Read |
| **Layered `Esc`** | `Esc` | Close Overlay/Host → Dismiss `/` shelf → Exit `⤢ Fullscreen` → Focus Composer → Retract Quake Dropdown (when input empty) |

---

## 7. Daily Rituals, PIM & Troubleshooting

- **Read-only PIM (`local-pim`):** Syncs calendar, contacts, and mail strictly read-only every 30 minutes (`pim-sync-local.yaml`, DAG-scoped secrets). Verify health with `local-pim doctor` (zero secret echo). See [Operations — PIM Activation](operations.md#pim-activation-local-pim-doctor-guide).
- **Morning Brief (`08:30`) & Evening Review (`21:30`):** Deterministic DAGs assemble `local-pim recap --no-refresh`, Mind/Body state, OpenLoops, and Work Board summaries, then deliver via `POST /v1/chat/starters` (`2h` surface continuity).
- **Quick troubleshooting:**

  - **Quake Dropdown does not toggle on `Super+Shift+Y`:** Verify `systemctl --user is-active mypai-dropdown.service` and `gnome-extensions info mypai-dropdown@mypai` (`STATE: ACTIVE`).
  - **Missing PIM entries:** Run `local-pim doctor --json` inside `local-lifeos` (or via `session:lifeos-ops`) to check credentials and snapshot freshness.
  - **No inline Steer bar in `#/sessions` Live View:** Only server-verified steerable targets (`session:principal-chat`, `session:lifeos-ops`, live `omp` `pid:*`) expose inline Steer; `dagu:*`, `agy:*`, and `pulse` intentionally display `READ-ONLY`.
  - **Backlog `↑`/`↓` arrows disabled in `#/board`:** Clear search/scope filters and return sort to Priority/Rank.
