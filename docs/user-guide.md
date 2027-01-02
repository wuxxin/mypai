# MyPAI User Guide (OKLCH Console, `mypai@mypai`, Zero-Wait Signal & 6-Channel Audio)

Everything you need to run MyPAI day to day across the **OKLCH 2D Spatial Console & Half/Full Svelte 5 WebUI (`:22085/ui`)**, the **`<30 ms` unified `mypai@mypai` GNOME Shell 51 extension & Console (`Super+Shift+<`, `Bauchbinde`, MPRIS+)**, the **Zero-Wait Signal Companion (`:20888`)**, and **6-channel local voice/audio** — unified onto one continuous conversation timeline with local-first privacy isolation, sole Gateway PIM vault, and automated decision delegation.

```mermaid
flowchart LR
    WEB["OKLCH WebUI (:22085/ui)"]
    CON["GNOME 51 mypai@mypai (Super+Shift+<)"]
    SIG["Zero-Wait Signal Companion"]
    VOX["6-Channel AudioIntentRouter"]
    GW["Principal Gateway (:22085 · PIM Vault)"]
    CHT["session:principal-chat"]
    BRD["Work Board & Dagu (27 DAGs)"]

    WEB & CON & SIG & VOX <--> GW
    GW <--> CHT
    GW <--> BRD
```

---

## 1. The Daily Surfaces

All Principal interaction shares **one chronological conversation stream** (`source_channel`: `webui | console | signal`) and identical zero-LLM state transitions:

| Surface | Best For | Access |
| :--- | :--- | :--- |
| **GNOME 51 `mypai@mypai` Console** | Instant `<30 ms` Half-GUI (`Left \| Middle \| Right` 50% dock) / `100%` Full-GUI console, live top-bar `myinfo` + agent cluster, smooth click-through `Bauchbinde` lower-third banners & 7 locked QWERTZ hotkeys | `Super+Shift+<` (or click right-side MyPAI icon cluster) |
| **OKLCH 2D Spatial Console (`:22085/ui`)** | 5 views (`<logo> Chat · Board · PIM · Sessions · Host`), `F1–F5` instant jumps, 4-tab Card Detail with Lifecycle Header, `Host \| Presence & Config`, `mypai-gateway` Roster & Dagu live parity, `0`-LLM BioFeedback + Bodyscale | `http://127.0.0.1:22085/ui` (UI password cookie) |
| **Zero-Wait Signal Companion** | `0ms` `✓✓`+typing → `3s` `⏳` → edit-in-place `(edited)` replies, `/update`, `/approve`, `/askme`, `0`-LLM `/bio`, 1-tap reactions, `1,2,4` swipe-replies, Signal voice notes & Priority-0 `xxx` stop | Allowlisted `SIGNAL_OWNER_UUID` only |
| **Single CLI (`bin/mypai`)** | Terminal scripting & quick ops (`mypai {inform,ask,approval,chat,board,workflow,pim,ingest,presence,pricing,lifeos,system}`) | Any local shell |

---

## 2. Unified `mypai@mypai` GNOME Shell 51 Extension, `Bauchbinde` & Console

`src/gnome-extension/` is the sole desktop integration layer (replacing legacy SNI `tray.py`, `mypai-console@mypai`, `shortcuts.py`, `hotkey_setup.py`, `dialog.py`, `bin/mypai-hotkey-setup`, `bin/mypai-ui-open`, and GSConnect telephony inference):

- **Left-aligned `myinfo` hardware telemetry strip (`show-myinfo: true`, `myinfo-position: 'left'`):** Displays CPU/GPU temps, **reclaimable-free RAM** (`MemAvailable + ZFS ARC reclaimable`), GPU remaining GiB colored by **inverse remaining-%** (`>30%` calm teal/neutral, `15–30%` amber, `<=10%` rose), optional Net/Disk rates, and configurable hideable Overview/Activities button. Kernel sysfs/proc polling auto-pauses cleanly on screen lock.
- **Right-side MyPAI agent status cluster (`mypai-position: 'right'`):** Renders the monochrome MyPAI emblem (`mypai-symbolic.svg`) + **LED · live tok/s · active agents · AP/AK** badges pushed event-driven over `org.mypai.DesktopBridge` (`POST /v1/indicator`) — strictly zero-PII:

  - **LED priority:** **Indigo** (Voice / Recording) > **Rose** (Urgent / High-Risk / Stalled) > **Amber** (Pending Action / DND) > **Emerald** (Working / Streaming) > **Dim Neutral** (Idle).
  - **Left-click** (or **`Super+Shift+<`**) toggles the Console on the active monitor; **`Super+Shift+Y`** toggles Half (`50%`) ↔ Full (`100%`) geometry; right-click & `Presence & Config` switch the **3-way Half-GUI dock** (`Left` | `Middle` | `Right`).
  - **Sole `phone_call_active` call detector:** Native `Main.messageTray` checks only `gsconnect` app/source ID + `muteCall` boolean action to suppress alerts during calls (GSConnect itself handles strictly devices and battery).
  - **Sole 7-hotkey SSOT:** `Main.wm.addKeybinding` owns all 7 locked German ISO QWERTZ global shortcuts cleanly without portal dialogs or double-fires.
- **Smooth Click-Through `Bauchbinde` (Lower-Third Insert Banner):** Non-interactive (`reactive: false`, zero focus steal) lower-third overlay rendered natively by `mypai@mypai` with smooth ease-out slide/fade, auto-paused in DND, phone calls, screen lock, and fullscreen apps. Configured in GNOME Prefs or `Host | Presence & Config` (`bauchbinde-{enabled,source-file,interval-sec,duration-ms}`; periodic source files are restricted to regular files under `$HOME`, `256 KiB` cap). Short-lived programmatic inserts fire via `mypai-gateway` `POST /v1/media/desktop-banner`, host `POST /v1/banner`, D-Bus `org.mypai.Shell.{ShowBanner,HideBanner}`, or MCP `desktop_banner`.
- **Single Console & Browser Launcher (`mypai-console.service`):** Authenticates via host-only `token:desktop-bridge` → single-use `/v1/ui/tickets` → ephemeral `HttpOnly` cookie (`WebKit.NetworkSession.new_ephemeral()`). Notification `[Details…]`/`[Answer]` actions open `mypai-console` directly on the target `AP-`/`AK-` item (including `"pim"` deep-links). Run `mypai-console --open-browser [NEXT_PATH]` to open the Gateway UI in your default browser with a single-use launch ticket (replacing retired `bin/mypai-ui-open`). UI preferences autosave to `0600` `~/.config/mypai/console-prefs.json` and sync with `GET/PATCH /ui/preferences` (`max font scale: 140%`).
- **Wayland hot-reload & silent upgrades:** `extension.js` + cache-busted `runtime.js` reloads cleanly on `gateway_system_upgrade` without logout or focus steal.

![MyPAI OKLCH Console — Full-GUI Chat View (Dark)](images/chat-full-dark.png)

![MyPAI OKLCH Console — Full-GUI Chat View (Light)](images/chat-full-light.png)

![MyPAI OKLCH Console — Half-GUI Chat View (Dark)](images/chat-half-dark.png)

![MyPAI OKLCH Console — Half-GUI Chat View (Light)](images/chat-half-light.png)

---

## 3. OKLCH 2D Spatial Console & Keyboard-First WebUI (`http://127.0.0.1:22085/ui`)

Sign in with your KeePassXC entry (`mypai@gateway-ui.localhost`). Styled via `skills/ui-design-system/SKILL.md` with **4 calm OKLCH surface elevation tiers**, low-chroma `color-mix(in oklab, ...)` hairline borders, tabular numerals, and **zero top chrome**, anchored by the compact `BottomDock`:

- **Row & Dock Order:** **`<logo> 1 · Chat` (home, `F1`)** · **`2 · Board` (`F2`)** · **`3 · PIM` (`F3`)** · **`4 · Sessions` (`F4`)** · **`5 · Host` (`F5`)**.
- **Zero-Conflict View-Switch Shortcuts:** **`F1–F5`** works everywhere (even while typing inside an input!), **`Alt+1..5`** works inside standalone `mypai-console`, and **`Alt+Shift+1..5`** / **`Alt+Shift+W/S`** work everywhere (`1–4` stays free for Card Detail sub-tabs and Ask options).
- **Half (`50%`) ↔ Full (`100%`) mode (`Alt+Shift+F` / `f`) & Focus Halo (`Alt+Shift+H`):** Off-screen rows stay `inert` inside `overflow-clip`. `Return` in search restores pre-search selection.
- **Searchable `/hotkeys` modal (`?` or `/hotkeys`):** Filters all 7 global desktop hotkeys and all in-app chords/descriptions (`Esc` closes cleanly).

### 3.1 Unified Chat (`#/chat` — `F1`)

- **Asymmetric bubbles & `0`-LLM timeline fold-in:** Approvals (`AP-`), questions (`AK-`), Work Board gates (`plan_review`, `ship_review`), and unread informs (`IN-`) converge directly into the conversation stream without waking the LLM (`[Discuss]` pulls any item into the composer).
- **Focused composer scrolling:** Press **`PgUp` / `PgDn`** (or `Shift+PgUp` / `Shift+PgDn`) to scroll the chat timeline smoothly even while the composer textarea has focus.
- **Unified `/wish`:** `/wish <note>` and voice wishes now file `non_private` Work Board **`ideas` (`WK-*`)** cards directly (with optional screenshot attachments) — the parallel `FB-*` queue is retired.
- **Auto-collapsing `Tools (4) | Thinking`** and **Fused Command Deck** (`steer` default; `/` autocomplete shelf; inline `[📎]` `[📷]` `[🎙]` Audio Dock; `Friction Capture` lives cleanly under `Host | Presence & Config`).
- **Right 50% Pane (`Inbox | Media | Decisions`, `Alt+W`):** Approvals & Board Reviews, Structured Questions, Unread Notices & Media, and Decision/Audit History with centered overlay previews.

### 3.2 Work Board 50/50 (`#/board` — `F2`)

- **Vertical Grouped Pipeline Queue:** `NEEDS YOU → IN FLIGHT → BACKLOG → IDEAS` plus **separate collapsed `SHIPPED` and `PARKED`** sections (`blocked`, `paused-in-review`, `someday`, `obsolete`) with clear active-selection highlight cues.
- **Race-free card deletion:** Deleting a card (`Del`) cancels in-flight inspector fetches cleanly via `AbortController` + monotonic sequence guard + `deletedCardIds` and moves selection straight to the neighbor card (fixing the legacy 3-toast race).
- **Pinned Lifecycle Header & 4 Remembered Sub-Tabs (`1–4`):** Every card opens with **`Current -> Next · In status: <duration>`** plus lane/privacy pills pinned above:

  1. **`1 Overview`** — summary, scope/lane, actions (`Verify`, `Park`, `Merge`, `Replan`, `Delete`)
  2. **`2 Plan`** — structured plan viewer & approvals
  3. **`3 Evidence & Diff`** — opaque-origin sandboxed `diff.html` + proofs (`⤢ Fullscreen` `Alt+F`)
  4. **`4 Activity`** — timeline events, audit trail & run logs

![MyPAI OKLCH Console — Full-GUI Work Board View (Dark)](images/board-full-dark.png)

![MyPAI OKLCH Console — Full-GUI Work Board View (Light)](images/board-full-light.png)

![MyPAI OKLCH Console — Half-GUI Work Board View (Dark)](images/board-half-dark.png)

### 3.3 Unified PIM & Bio-Feedback 50/50 (`#/pim`, `#/bio` — `F3`)

- **Left 50% — Gateway Sole PIM Vault:** Pure-Python IMAP/CalDAV/CardDAV read inbox, mail detail, draft creation, folder move/flag, calendar & contacts — strictly reversible/read-only (zero SMTP send, zero permanent delete). Surfaces explicit `Degraded` banners when sync fails or credentials are missing.
- **Right 50% — Decoupled `0`-LLM BioFeedback & Bodyscale (`body.jsonl`):** 14-day inline SVG trend strip (`All | Mind | Body | Scale`), `±3` Mind ramp (zero excluded), `0–5` Body/Pain selector using the canonical **43 WellTrack body-part labels** served from Gateway SSOT (`biofeedback.py`), and Bodyscale quick-log (`kg`, `fat%`, `muscle%`).

### 3.4 Sessions, `mypai-gateway` Roster & Dagu Live Parity (`#/sessions` — `F4`)

- **First-class `mypai-gateway` Roster entity:** Internal Gateway LLM/harness calls (`review-judge`, `policy-judge`, `board:verify-applicable`, `AudioIntentRouter`, `chat_memory`, ingest classifiers) appear right alongside `principal-chat`, `lifeos-ops`, and `agy-ops` in the Roster with active count, model/tokens, live RAM-only trace inspection, and **`Abort`**.
- **Full Dagu Live-View Parity:** Selecting any active or recent Dagu run displays structured **`active_calls[]`**, tools/thinking/tokens, linked `CL-*` Call-Trees, and `local-router` requests alongside scrubbed step stdout/stderr logs in one unified `SessionLivePane`.
- **Recursive Call-Tree, Hook ROI & 2-Year Weekly Rollups:** Drill into any turn (`GET /ui/telemetry/tree/{call_id}`), check Hook & Guard ROI (`GET /ui/telemetry/roi`), and compare 104-week ISO-week rollups (`Gateway` + `local-router` side-by-side in `⤢ Fullscreen`).

![MyPAI OKLCH Console — Full-GUI Sessions View (Dark)](images/sessions-full-dark.png)

### 3.5 `Host | Presence & Config` Split (`#/host` — `F5`)

Row 5 splits cleanly into two side-by-side panes:

- **Left pane (`Host`):** Services/daemons health, hardware metrics, GPU/iGPU VRAM & Strata slot status, **MPRIS+ multi-player selector & default player auto-launch**, GSConnect device actions (`Ping`, `Ring Phone`, `Pause Media`, `Share URL/Text`), and browser-only `Sign Out` (hidden inside `mypai-console`).
- **Right pane (`Presence & Config`):** 4-mode routing (`Auto | Desktop | Mobile | DND`), live presence signals (last interaction, silent hours, lock/meeting, phone call, MPRIS, mic), **AND all consolidated user preferences** (Dark/Light/System theme, font zoom `80%–140%`, Focus Halo, Half/Full default, 3-way dock position, `show-myinfo`, Friction Capture, and `Bauchbinde` settings) — all backed by **one unified `GET/PATCH /ui/preferences` Gateway facade** kept in sync across Console and Browser tabs via SSE.

![MyPAI OKLCH Console — Full-GUI Host | Presence & Config View (Dark)](images/host-full-dark.png)

---

## 4. Dedicated Signal Companion Guide (`:20888`)

Signal uses native mechanics (styled text, single emoji reactions, swipe-quote replies, read receipts, typing indicators, single editable progress bubbles, and voice notes) for zero-clutter mobile control:

### 4.1 Zero-Typing Parity Triage Commands (`0` LLM)

- **`/update`** *(alias `/status`)*: Compact digest of open Approvals (`AP-`), Board gates, Questions (`AK-`), and Unread Notices (`IN-`).
- **`/approve` (0 args)**: Interactive stepper through waiting `AP-` and Board gates (or `/approve <id> [note]` / `/ok <id>`).
- **`/askme`**: Steps through waiting `AK-` questions one at a time.
- **`/wish <note>`**: Files a `non_private` Work Board `ideas` (`WK-*`) card directly.
- **`/bio`**: Triggers `0`-LLM BioFeedback poll or shorthand (`/bio +2 b1 neck slept well`).
- **`/friction [on|off]`**: Toggles automatic Session Friction & Issue distillation into Work Board `ideas` (default `off`).

### 4.2 Actionable Reactions & Deterministic Swipe-Replies

| Reaction | Where Used | Deterministic Behavior |
| :---: | :--- | :--- |
| **`👍`** | `AP-` approvals, Work Board gates, draft previews | Approves/ships; reacts **`✅`** onto resolved card (zero spam bubble) |
| **`👎`** | `AP-` approvals, Work Board gates | Prompts 1-line note (`Reply with text/voice or ⏭️ to skip`) |
| **`🔍`** | `AP-` with plan, Board reviews | Attaches full plan or `diff.png` + `diff.html` |
| **`⏸️`** / **`⏭️`** | Board cards / steppers | Park card / skip item |
| **`1️⃣`–`4️⃣`** / **`↩️`** | `AK-` questions / multi-select ack | 1-tap answer (`✅`) / reopen within `2m` |
| **`👀`** / **`❓`** / **`📌`** | Notices / assistant turns / any message | Mark read (`0` LLM) / elaborate / save to Board `ideas` |

- **Swipe-replies (`0` LLM):** Reply on any `AK-` with e.g. `1,2,4 keep loopback-only`, or on a Board card with `adjust: <note>`, `extend: <note>`, or `replan: <note>`.
- **Zero-Wait Choreography:** `0ms` `✓✓` read receipt + typing → `3.0s` minimal `⏳` → `8.0s` `⏳ Thinking…` → tool edits (`>=2.0s` throttle) → steer `👀` → in-place `(edited)` final reply + quiet `noUrgent` pending-decisions micro-notice. Priority-0 `xxx` / `/stop` aborts immediately and purges queued sends.

---

## 5. Unified `/` Slash Commands (WebUI, Console & Signal)

All chat surfaces share one deterministic registry (`src/mypai/gateway/slash_commands.py`, `GET /{v1,ui}/chat/commands`, zero LLM calls):

| Command | Aliases | Purpose |
| :--- | :--- | :--- |
| `/help [cmd]` | — | Categorized command overview or single-command usage |
| `/status` | `/update` | Live digest of open approvals, board gates, questions, unread notices & status |
| `/wish <note>` | — | File a `non_private` Work Board `ideas` (`WK-*`) card |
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

## 6. Conflict-Free German ISO QWERTZ Map & 6-Channel Audio

### 6.1 7 Locked Global Desktop Hotkeys (`mypai@mypai` Sole SSOT)

| Shortcut | Action |
| :--- | :--- |
| **`Super + Shift + <`** | Toggle `<30 ms` Console (last state) |
| **`Super + Shift + A`** | Open Console focused on **Attention Inbox** (`keybinding-inbox-console`) |
| **`Super + Shift + Y`** | Toggle **Half (`50%`) ↔ Full (`100%`)** Console geometry |
| **`Super + Shift + S`** | Interactive GNOME portal **Screen Capture** (`mypai-capture` → attaches `AT-*`) |
| **`Ctrl + Alt + Space`** | **Ch. 1 — Dictate, Clean & Paste** (MPRIS pause + PipeWire mute → `local-stt` → `tiny` cleanup → `Ctrl+V` paste; zero Gateway side-effects) |
| **`Super + Shift + E`** | **Ch. 2 — Quick Multi-Intent Voice Note** (`AudioIntentRouter` → `biofeedback \| board \| wish \| note \| chat` + sleek `Bauchbinde` confirm; auto-pops Console on `chat`) |
| **`Super + Shift + C`** | **Ch. 3 — Live Voice / Audio Dock** (M24 realtime seam inside `ChatAudioDock`) |

*(Audio Ch. 4 `~/device/*/audionotes` processes quietly in batched ledger digests with zero per-item `Bauchbinde`/Signal spam; Ch. 5 Signal voice notes support pure biofeedback `✅` logs and mixed chat replies; Ch. 6 passive coaching is registered as an M24 seam.)*

### 6.2 In-App Console & WebUI Shortcuts

| Scope | Shortcut | Behavior |
| :--- | :--- | :--- |
| **View Jump (Everywhere)** | **`F1–F5`** *(works inside inputs)* | `F1` Chat · `F2` Board · `F3` PIM · `F4` Sessions · `F5` Host |
| **Standalone Console Jump** | **`Alt+1..5`** | Direct view jump in `mypai-console` (no browser tab conflicts) |
| **Spatial Grid** | `Alt+Shift+1..5`, `Alt+Shift+W/S` (`↑/↓`), `Alt+Shift+A/D` (`←/→`) | Move across the 5 views and horizontal depth |
| **Composer Scroll** | **`PgUp` / `PgDn`** *(incl. `Shift+`)* | Scroll Chat timeline while composer textarea has focus |
| **Viewport & Halo** | `Alt+Shift+F` (`f`) / `Alt+Shift+H` | Half↔Full toggle / Focus Halo ON/OFF |
| **Discovery & Focus** | `Tab` / `/` / `?` (`/hotkeys`) / `i` | Left↔Right pane / Search / Searchable Hotkeys modal / Focus Chat composer |
| **Card Sub-Tabs & Actions** | `1..4` / `a` / `x` / `e` / `d` / `v` (`Shift+V`) / `m` / `p` / `r` / `Del` | `1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity` · Approve / Deny / Edit / Discuss / Verify / Merge / Park / Replan / Delete |
| **Layered `Esc`** | `Esc` | Close modal → Clear search / close `/hotkeys` → Step depth back |

---

## 7. Daily PIM, Personal Ingestion & Quick Troubleshooting

- **Gateway Sole PIM Vault (`mypai pim`):** Read inbox, draft replies, move/flag messages, and sync CalDAV/CardDAV via Gateway (`mypai pim status`, `mypai pim sync`, `mypai pim mail`, `mypai pim cal`, `mypai pim contacts`). Zero `PIM_*` secrets exist in Dagu or agent sandboxes.
- **Personal Signal Ingestion (`mypai ingest`):** Instant drop roots (`~/device/*/audionotes`, `~/device/inbox`) settle cleanly via `InstantDropWatcher`; bulk/archive roots (`~/document`, `~/download`, `~/device/*/camera`, `~/device/*/documents`, `~/picture/Bildschirmfotos`) run via scheduled Dagu `personal-signal-ingest.yaml` (`15 */2 * * *`). Check state anytime with `mypai ingest status` or run `mypai ingest scan --dry-run`.
- **Morning Brief (`08:30`) & Evening Review (`21:30`):** Deliver via `mypai chat starter` (`POST /v1/chat/starters`, `2h` continuity).
- **Quick troubleshooting:**

  - **Console does not toggle on `Super+Shift+<`:** Check `systemctl --user is-active mypai-console.service` and `gnome-extensions info mypai@mypai` (`STATE: ACTIVE`).
  - **Missing PIM items or degraded banner:** Run `mypai pim status` and check `mypai-gateway` journal logs (zero secret echo).
  - **Need to open the WebUI in a regular browser:** Run `mypai-console --open-browser` (or click `↗ Full` inside Console).
