# Milestone 21 Delta 3 — User & UX Changes

This document summarizes **strictly what changed** in Milestone 21 for daily human interaction across the WebUI, GNOME desktop, keyboard ergonomics, Signal companion, and proactive workflows.

---

## 1. Zero-Top-Chrome Whole-WebUI 50/50 Consolidation

**Before:** Every non-Chat screen burned ~140–170 px of vertical chrome (`HeaderBar` + padding + page titles), Work Board used 11 horizontally scrolling Kanban columns with a 1,658-line detail modal, PIM and Bio-Feedback forced mode switching with internal filenames in subtitles, Live Session traces lived in a blocking read-only modal separate from row-expanding Steer popovers, and `HostDrawer` lacked a unified presence overview.

**After (Milestone 21):**

- **Global Zero-Top-Chrome Shell (`BottomDock.svelte`):** Deleted `HeaderBar.svelte` globally. Every route (`#/chat`, `#/board`, `#/pim`, `#/sessions`) fills `100dvh` with a single `~28–30px` fused bottom dock (`MP · Chat | Board | PIM | Sess` · center live status pill · right `AP/AK/IN`, `Auto·Desk`, `Host ●`) and follows one uniform vertical ergonomics rule (**Upper = passive/history**, **Lower = active/interactive**), plus `Alt+S` Half-Screen swap (`<1180px`) and `Alt+F` `⤢ Fullscreen` inspector expand.
- **"Every Pixel Earns Its Place" Hygiene:** Suppressed zero-value badges (`0 unread`, `0 stale`, `rev 0`), stripped internal plumbing URLs and filenames (`State.ts`, `body-current.json`, raw `GET /ui/...` labels), and eliminated cross-tab metric duplication.
- **Unified Chat (`#/chat`, new default landing; `#/attention` & `#/activity` redirect here):**
  - Messenger-style asymmetric bubbles with inline metadata and folded `0`-LLM `action_resolution` / `inform_ack` pills.
  - Equal-size `Tools (4) | Thinking` dual pane that **auto-collapses to `0px` when idle**.
  - Single-row upward-growing **fused Command Deck** (`steer` default dispatch, fixed `/` autocomplete shelf, inline `ChatAudioDock` via `Alt+E`).
  - Right-50% `ChatRightPane` (`Inbox | Media | Decisions`) plus zero-navigation `ChatOverlays` (Plan Review, Diff & Proofs, A2UI forms, Capture Wish).
- **Work Board (`#/board`):** Left-50% urgency-ordered vertical pipeline queue (`Needs You → In Flight → Backlog → Ideas → collapsed Shipped/Parked`, zero horizontal scroll) + Right-50% live 5-tab `BoardInspectorPane` (`Overview`, `Plan`, `Diff & Proofs`, `Run Log`, `Routing`) with sticky bottom decision bar.
- **Unified PIM & Bio-Feedback (`#/pim`, `#/bio`):** Side-by-side 50/50 with zero mode switching — Left 50% read-only Mail Inbox (upper) + Today & Upcoming Agenda (lower); Right 50% 14-Day History (upper) + Current Mind & Body State + `[+ Start Check-In (/bio)]` (lower).
- **Sessions & Telemetry (`#/sessions`):** Ultra-compact 1-line KPI strip + formal-lifecycle Roster with Stall Watchdog alerts on Left 50%; tabbed `Telemetry | Weekly (2y) | Live View` on Right 50%. `SessionLivePane` docks natively (`Alt+F` splits Tools Left / Thinking Right) and surfaces a slim inline CSRF-gated Steer + Abort bar **only** on server-verified steerable targets (`READ-ONLY` badge otherwise). `WeeklyRollupsPanel` renders 104-week ISO-week SVG charts across Gateway and `local-router`.
- **Host & Presence Panel (`HostPanel.svelte`, `Alt+R` / `Host ●`):** Opens in the exact Right-50% slot over any view without hiding your active work. Defaults to **Tab 1: `Presence`** displaying all **7 live signals** (routing mode + effective delivery, last chat interaction surface & age, silent hours status, desktop DND/session/meeting, mobile GSConnect & call state, MPRIS music with inline `[Play/Pause]` `[Next]` buttons, mic recording LED), 5 daemon LEDs, 3-state Theme switcher (`Auto | Light | Dark`), and single-origin `/dagu/` & `/pulse/` links.

---

## 2. GNOME 51 Quake Dropdown, Top-Bar Extension & Left-Hand German QWERTZ Map

- **`<30ms` Preloaded Quake Dropdown (`bin/mypai-dropdown`, `mypai-dropdown.service`):** Persistent host GTK4 + **ephemeral `WebKitGTK 6.0`** daemon rendering Unified Chat (`100%` monitor width, flush below the GNOME top bar, borderless square corners). Authenticates strictly via `token:desktop-bridge` → one-time `/v1/ui/tickets` → in-memory `HttpOnly` cookie, blocks non-loopback navigations, and grants mic access strictly to `http://127.0.0.1:22085`.
- **GNOME Shell 51 Companion Extension (`mypai-dropdown@mypai`):** Provides Mutter-native positioning/toggling and a native top-bar `MP` indicator with a priority-colored live LED dot (Indigo > Rose > Amber > Emerald > Dim) and compact numeric count badges driven by strictly **non-PII** D-Bus state.
- **Auto-Pop Inbound Voice Notes (`Super+Shift+E`):** Extracted `DesktopVoiceNoteController` into `src/mypai/desktop/voice_note.py`; voice notes routed to `chat` now automatically drop open the Quake console.
- **Locked Left-Hand German QWERTZ Shortcuts:**
  - Global desktop: `Super+Shift+Y` (Quake Chat), `Super+Shift+A` (Quake Inbox), `Super+Shift+D` (Browser Chat), `Super+Shift+W` (Board), `Super+Shift+S` (Screen Capture), `Super+Shift+X` (Sessions), `Ctrl+Alt+Space` (Dictate & Paste), `Super+Shift+E` (Inbound Voice Note), `Super+Shift+C` (Live Voice Dock).
  - In-app WebUI: `Alt+Shift+1..4` (Views), `Alt+R` (Host Panel), `Alt+F` (Fullscreen Expand), `Alt+S` (Half-Screen Swap / Slot Rotate), `Alt+1..5` (Context Tabs), `Alt+E` (Audio Dock), `Alt+X` (Abort).

---

## 3. Core Signal Companion Upgrades

All mobile workflows stay native to real Signal mechanics with zero noisy confirmation spam:

- **`✓✓` Read Receipts:** Silently record `read_at`, broadcast SSE `chat_read_receipt` to the WebUI, and automatically cancel unread-timeout escalation timers.
- **All-Message Actionable Reactions:** `👍` approve/ship (with `✅` reaction-ack), `👎` 1-line note prompt (or direct swipe-reply `adjust: ...`), `🔍` attach full plan or zoomable `diff.png` + `diff.html`, `⏸️` park, `⏭️` skip, `❓` elaborate on any message, `📌` file any message to Work Board `ideas`, `👀` silent mark-read on `IN-` notices, `1️⃣`–`4️⃣` single-select, and `↩️` 2-minute edit window.
- **Deterministic `0`-LLM Multi-Select + Notes:** Swipe-replying `1,2,4 <optional note>` parses structured options and notes cleanly without waking an LLM (voice notes stay strictly for free-text chat, discussion, and deny/revision notes).
- **Priority-0 `xxx` / `/stop` Instant Purge-Stop:** Immediately aborts the active turn, cancels timers, purges queued steers and pending outbound sends, and replies `"ok, stopped, cleared pending sends too, waiting for you."`
- **6 New Parity Slash Commands (Signal + WebUI):** `/update` (alias `/status`), `/approve` (0-arg interactive stepper + direct ID), `/askme`, `/wish <note>`, `/bio`, and `/friction [on|off]`, alongside native typing indicators and a single editable `⏳ Working…` long-turn banner.

---

## 4. Proactive `ConversationStarter`, Friction Capture & Retired Legacy UIs

- **Unified Timeline Fold-In & `ConversationStarter` (`POST /v1/chat/starters`):** Canonicalized `source_channel` to `webui | gnome-webview | signal` and added `kind` (`chat | slash_command | starter | action_resolution | inform_ack | media_inbound`). Starters respect a 2-hour inactivity continuity window, `preferred_if_unsure`, and DND/silent hours — using GNOME toast + top-bar LED on desktop (never unsolicited Quake auto-pop).
- **Switchable Friction & Issue Capture (`GET/POST /ui/chat/settings`, `/friction on|off`):** Default `false`; when toggled on, `chat_memory.py` distills tool friction and spotted issues into deduplicated Work Board `ideas`.
- **Retired Legacy Surfaces:** Immediately removed `mypai-attention` (GTK4 popup), `principal-chat` (TTY client), `AttentionView.svelte`, `HeaderBar.svelte`, and all 7 redundant modal/drawer Svelte components — leaving one clean, unified interaction model.
