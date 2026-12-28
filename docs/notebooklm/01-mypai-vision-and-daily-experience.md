# MyPAI Vision and Daily Experience

## Why MyPAI Exists

Most personal AI setups force an uncomfortable trade-off: hand a cloud assistant unrestricted access to private emails, calendars, and personal notes, or fight fragile local scripts and heavy container stacks that stall your GPU on every minor interaction.

**MyPAI** resolves that trade-off around three clear engineering pillars:

1. **Unified Chat & Attention:** One calm, keyboard-first conversation and triage experience spanning a zero-top-chrome 50/50 WebUI, a `<30ms` GNOME 51 Quake Dropdown, and a zero-clutter Signal Companion.
2. **Local-First Modern Hybrid Stack:** Dedicated dGPU, iGPU, and CPU local inference running smoothly without VRAM contention, seamlessly paired with isolated cloud frontier coding agents when extra engineering horsepower helps.
3. **Lightweight `systemd --user` Architecture:** Every workspace and data file stays a normal user-owned file so humans and agents co-edit effortlessly with zero Docker or UID-mapping friction — while real `$HOME` files, KeePassXC secrets, and private personal state remain strictly protected through Linux mount namespaces, cryptographically role-bound credentials, and ephemeral privileged workers.

The guiding operational rule throughout MyPAI is **deterministic first, LLM second**. Checking status, routing a notification, tapping a reaction, resolving an approval, selecting poll options, or hitting an emergency stop runs in deterministic Python + PostgreSQL with **zero LLM calls**.

---

## One Continuous Experience Across Three Daily Surfaces

By Milestone 21, MyPAI consolidated fragmented desktop windows, TTY clients, and modal-heavy pages into **three cohesive daily surfaces** backed by one durable timeline inside the **Principal Gateway** (`mypai-gateway`):

### 1. Whole-WebUI 50/50 Control Plane

A fast Svelte 5 + Tailwind v4 + Vite 8 (Rolldown) single-page application served directly from localhost under strict Content Security Policy, updating live over Server-Sent Events with zero polling.

Every screen shares a uniform **zero-top-chrome `100dvh` 50/50 grammar** anchored by a single `~28–30px` **fused bottom dock** (`MP · Chat | Board | PIM | Sess` · center live status pill · right `AP/AK/IN` counters, `Auto·Desk` routing, and `Host ●`). Every view also follows one vertical rhythm (**Upper = passive/history**, **Lower = active/interactive**) and adapts cleanly to half-screen viewports (`Alt+S` swap) or `⤢ Fullscreen` inspector expand (`Alt+F`):

- **Unified Chat (`#/chat`, default landing):** Messenger-style asymmetric bubbles, `0`-LLM folded resolution and notice pills (`✓ APPROVED`, `✓ READ`), an auto-collapsing `Tools (4) | Thinking` dual pane (`0px` when idle), a single-row upward-growing **fused Command Deck** (`steer` default dispatch + inline `/` autocomplete shelf + `ChatAudioDock`), and a Right-50% `Inbox | Media | Decisions` pane with centered Plan/Diff/A2UI/Wish overlays requiring zero navigation away from chat.
- **Work Board (`#/board`):** Replaces horizontal scrolling Kanban columns and full-screen modals with a **Left-50% urgency-ordered vertical pipeline queue** (`Needs You → In Flight → Backlog → Ideas → collapsed Shipped/Parked`) paired with a **Right-50% live 5-tab Card Inspector** (`Overview`, `Plan`, `Diff & Proofs`, `Run Log`, `Routing`) and a sticky bottom decision bar.
- **Unified PIM & Bio-Feedback (`#/pim`, `#/bio`):** Side-by-side 50/50 without mode switching. Left 50% shows read-only local Mail Inbox (upper) above Today & Upcoming Agenda (lower); Right 50% shows 14-Day Chronological Bio-Feedback History (upper) above Current Mind & Body State and `[+ Start Check-In (/bio)]` (lower).
- **Sessions & Telemetry (`#/sessions`):** Left 50% packs a 1-line usage KPI bar, formal-lifecycle Active & Named Sessions (`RUNNING`, `IDLE`, `WAITING`, `STANDBY`, `STALLED`, `ABORTED`, `FINISHED`) with Stall Watchdog alerts, and recent runs; Right 50% hosts tabbed `Telemetry` (`Flat | Call Tree`), **`Weekly (2y)`** 104-week ISO-week SVG trend comparisons across both Gateway and local inference, and docked **`Live View`** with an inline CSRF-gated Steer + Abort bar shown strictly on steerable targets.
- **Host & Presence Panel (`Alt+R` / `Host ●`):** Opens directly in the Right-50% slot over any active view, surfacing **7 live presence signals** (routing mode, last interaction surface & age, silent hours, desktop DND/session, mobile GSConnect & call state, MPRIS music with inline play/pause/next controls, microphone recording), 5 daemon LEDs, a 3-state theme switcher, and single-origin `/dagu/` and `/pulse/` links.

### 2. GNOME 51 Quake-Style Dropdown & Left-Hand QWERTZ Ergonomics

A persistent host daemon (`mypai-dropdown`) keeps an ephemeral `WebKitGTK 6.0` window preloaded on the exact same Unified Chat WebUI, paired with a lightweight GNOME Shell 51 extension (`mypai-dropdown@mypai`):

- **`<30ms` instant show/hide:** Full monitor width, flush under the GNOME top bar, borderless with crisp square corners, toggled from any workspace via **`Super+Shift+Y`** or a left-click on the top-bar `MP` indicator.
- **Non-PII top-bar LED & badge:** Displays only compact counts and a priority LED dot (Indigo = Voice/Recording, Rose = Urgent/Stalled, Amber = Pending/DND, Emerald = Streaming, Dim = Idle) over session D-Bus — zero message text or credentials ever enter GNOME Shell.
- **Left-hand German QWERTZ global chords:** Every primary shortcut sits comfortably under the left hand (`Super+Shift+{Y,A,D,W,S,X,E,C}` + `Ctrl+Alt+Space`) with zero right-hand reaches or browser conflicts.
- **Three-mode local desktop voice:** `Ctrl+Alt+Space` pauses music, records locally, transcribes + cleans filler words on local hardware, restores playback, and pastes into any active app; `Super+Shift+E` records an inbound voice note routed via `VoiceNoteRouter` (auto-popping the Quake dropdown if routed to `chat`); `Super+Shift+C` / `Alt+E` opens the inline Audio Dock for realtime voice.

### 3. Zero-Clutter Signal Companion

Away from the workstation, Signal acts as a private, encrypted remote control restricted to a single owner account, engineered natively around real Signal mechanics (neutral chat bubbles, single-reaction-per-message limits, swipe-replies, typing indicators, editable status messages, and `||spoiler||` blocks):

- **Silent `✓✓` read receipts:** Reading a message in Signal records `read_at`, publishes live state to the WebUI, and automatically cancels unread-timeout escalations without noisy replies.
- **Zero-typing steppers & `✅` reaction-acks:** `/update` prints one compact waiting digest; `/approve` (with zero arguments) steps through pending approvals and Work Board Plan/Verify gates one card at a time (`👍` approve/ship with `✅` reaction-ack instead of spammy confirmation bubbles, `👎` 1-line note prompt, `🔍` attach plan or zoomable `diff.png` + `diff.html`, `⏸️` park, `⏭️` skip); `/askme` steps through structured questions (`1️⃣`–`4️⃣` single-select).
- **Deterministic `0`-LLM multi-select & notes:** Swipe-replying `1,2,4 keep backhatch loopback-only` parses selected options and optional notes deterministically with zero LLM cost (with a 2-minute `↩️` edit window). Voice notes remain strictly for free-text chat, swipe-reply discussion, and deny/revision feedback.
- **All-message actionable reactions:** React `📌` on any chat bubble to file it straight into Work Board `ideas`, `❓` to ask for concise elaboration, `👀` to silently mark an `IN-` notice read, or `👍` to confirm a draft.
- **Priority-0 `xxx` emergency stop:** Sending `xxx` (or `/stop`) immediately aborts any in-flight turn, cancels coalescing timers, purges queued steers and pending outbound sends, and replies cleanly: `"ok, stopped, cleared pending sends too, waiting for you."`

---

## Unified Slash Commands, Starters & Friction Capture

One canonical Gateway command registry serves identical deterministic commands across WebUI `#/chat` and Signal — including `/update` (alias `/status`), `/approve`, `/askme`, `/wish <note>`, `/bio`, `/friction [on|off]`, `/mode`, `/board`, `/ps`, `/steer`, `/run`, `/stop`, and `/system`.

- **Surface-aware `ConversationStarter`:** Daily rituals (`morning-brief`, `evening-review`) invoke `POST /v1/chat/starters` with a 2-hour inactivity continuity window. Active conversations stay on your last surface (`webui`, `gnome-webview`, or `signal`), while idle starters fall back cleanly to your preferred channel (never unsolicitedly auto-popping the Quake dropdown on desktop).
- **Opt-in Friction & Issue Capture (`/friction on|off`):** Disabled by default to save compute; when enabled, session memory saves distill recurring tool friction or spotted bugs into deduplicated Work Board `ideas` for later human review.
- **Quiet Presence & Daily Rituals:** Four synchronized modes (`Auto`, `Desktop`, `Mobile`, `DND`), calendar-aware meeting quiet presence with 15-minute reminders, GSConnect phone-call hold, and read-only local PIM recaps keep interruptions calm and relevant.
