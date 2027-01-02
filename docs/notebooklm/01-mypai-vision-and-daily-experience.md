# MyPAI Vision and Daily Experience

## Why MyPAI Exists

Most personal AI setups force an uncomfortable trade-off: hand a cloud assistant unrestricted access to private emails, calendars, and personal notes, or wrestle with fragile local scripts and heavy Docker containers that stall your GPU on every minor interaction.

**MyPAI** solves that trade-off around three core USPs:

1. **Natural yet structured Principal ↔ Agent communication anywhere:** One calm, keyboard-first OKLCH control plane across the full browser, a GNOME Shell 51 Console, smooth click-through `Bauchbinde` lower-third banners, a Zero-Wait Signal Companion, a 6-channel `AudioIntentRouter`, 20 unified slash commands, and a single `bin/mypai` CLI.
2. **Local-first sovereignty by design:** Effortless user-owned files under lightweight `systemd --user` mount namespaces, a cryptographic 8-token local-vs-cloud split, the Gateway as sole PIM secret vault, path-symmetric Private Tier storage, settle/batch personal signal ingestion, and self-contained local inference.
3. **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`workflow_human_gate`), an Auto-Decision Work Board, Unified Live Visibility (`mypai-gateway` Roster entity, RAM-only live traces, Dagu live-view parity), and a 4-layer automated GUI/Console/GNOME E2E suite.

The guiding operational rule throughout MyPAI is **deterministic first, LLM second**. Checking status, routing a notification, tapping a reaction, resolving an approval, selecting poll options, parsing bio-feedback check-ins, or triggering an emergency stop all execute in deterministic Python + PostgreSQL with **zero LLM calls**.

```mermaid
flowchart LR
    UI["OKLCH Half/Full WebUI<br/>& GNOME 51 Console"] --> GW["mypai-gateway (:22085)<br/>Single Timeline & Policy"]
    Sig["Zero-Wait Signal<br/>Companion"] --> GW
    Audio["6-Channel<br/>AudioIntentRouter"] --> GW
    CLI["Single bin/mypai CLI<br/>& 20 Slash Commands"] --> GW
    GW --> BB["Bauchbinde Overlay<br/>& MPRIS+ Host Bridge"]
```

---

## One Cohesive Surface Across Desktop and Mobile

Every interaction lands in **one durable timeline** inside the Principal Gateway (`mypai-gateway`), rendered cleanly across five daily touchpoints:

### 1. Zero-Top-Chrome OKLCH Half/Full WebUI

A fast Svelte `5.63.0` + Tailwind `4.3.5` + Vite `8.4.6` (Rolldown) single-page application served directly by `mypai-gateway` under strict Content Security Policy, updated live over Server-Sent Events with zero polling.

An open-source OKLCH design system pairs 4 calm surface-elevation tiers with subtle low-chroma hairline borders, tabular numerals, and compact Half-Console rhythm — verified in Light and Dark themes across Half and Full viewports via automated Playwright + `axe-core` contrast and keyboard checks.

Every screen shares a single slim bottom dock ordered **`<logo> Chat (1) · Board (2) · PIM (3) · Sessions (4) · Host (5)`**:

- **Zero-conflict view switching:** **`F1–F5`** switches views from anywhere (even inside text inputs), **`Alt+1..5`** works inside the standalone Console, and **`Alt+Shift+1..5`** / **`Alt+Shift+W/S`** navigate smoothly across both desktop and browser — leaving bare `1..5` free for subtabs and Ask choices.
- **Chat (`#/chat`, `F1`):** Asymmetric messenger bubbles, `0`-LLM folded resolution pills (`✓ APPROVED`, `✓ READ`), an auto-collapsing `Tools | Thinking` pane (`0px` when idle), a focused composer supporting **`PgUp`/`PgDn`** timeline scrolling without leaving the textarea, inline `/` autocomplete, and `ChatAudioDock`.
- **Work Board (`#/board`, `F2`):** Vertical urgency-ordered pipeline queue pairing needs-attention and in-flight work against a separate collapsed **`Shipped`** queue (distinct from **`Parked`**). Selecting any card opens a pinned **Lifecycle Header** (`[Current Step] → Next: [Expected Next Step] · In status: <duration>`) above exactly **4 remembered subtabs (`1–4`)**: **`1 Overview` · `2 Plan` · `3 Evidence & Diff` · `4 Activity`**. Deleting a card cancels in-flight inspector requests cleanly and advances selection without stray error toasts.
- **Unified PIM & Bio-Feedback (`#/pim`, `F3`):** Side-by-side read-only/reversible Mail, Calendar, and CardDAV snapshot (served strictly from Gateway's local PIM vault to local roles) paired with chronological Bio-Feedback history, canonical 43 WellTrack body-part labels served straight from Gateway SSOT, and 1-click `[+ Start Check-In (/bio)]`.
- **Sessions & Telemetry (`#/sessions`, `F4`):** Unified live roster showing named agent sessions (`principal-chat`, `lifeos-ops`, `agy-ops`), Dagu workflow runs, and **`mypai-gateway` itself as a first-class live Roster entity**. Click any item to inspect live tools, thinking, token counts, linked Call-Trees, inline Steer/Abort controls, or **2-year (`104`-week) ISO-week rollups**.
- **Host | Presence & Config (`#/host`, `F5`):** Split cleanly into two panes. Left (`Host`) surfaces daemon health, hardware metrics, multi-player **MPRIS+** selector with auto-launch default player, and host actions. Right (`Presence & Config`) consolidates **every** user preference (theme, zoom, Focus Halo, Half/Full default, 3-way dock side, `show-myinfo`, Friction Capture, and `Bauchbinde` settings) behind **one unified `GET/PATCH /ui/preferences` Gateway facade** synced across Console, browser, and GNOME GSettings.

### 2. GNOME Shell 51 Console & Unified `mypai@mypai` Extension

A persistent host daemon (`mypai-console`) keeps an ephemeral, in-memory `WebKitGTK 6.0` window preloaded on the exact same WebUI — launching instantaneously flush against the GNOME top bar with zero top chrome.

The unified host GNOME Shell 51 extension (`mypai@mypai`) serves as the **sole global hotkey SSOT**, **sole phone-call-state SSOT**, and **sole desktop indicator**:

- **7 locked German ISO QWERTZ global chords:** Every primary shortcut sits comfortably under the left hand: `Super+Shift+<` (Console toggle), `Super+Shift+A` (Attention Inbox), `Super+Shift+Y` (Half/Full geometry toggle), `Super+Shift+S` (interactive screen capture), `Ctrl+Alt+Space` (host dictation), `Super+Shift+E` (quick voice note), and `Super+Shift+C` (Live Voice / Audio Dock seam).
- **Zero-PII top bar & 3-way Half-GUI dock:** Shows only compact counts and a semantic priority LED (Indigo = Voice, Rose = Urgent/Stalled, Amber = Pending/DND, Emerald = Streaming, Dim = Idle) plus reclaimable-free RAM and GPU GiB telemetry — never message text or secrets.
- **Smooth click-through `Bauchbinde` lower-third banners:** Non-interactive (`reactive: false`, zero focus steal) Clutter overlay with smooth ease-out slide/fade animations, auto-paused during DND, phone calls, screen lock, or fullscreen windows. Feeds both quiet local line sources and short-lived programmatic confirmation inserts via Gateway (`desktop_banner` MCP tool), strictly restricted to regular files under `$HOME` (`256 KiB` cap).
- **Single-purpose desktop notifications:** Notification `[Details…]` and `[Answer]` buttons open `mypai-console` directly on the target approval or question item — zero parallel modal dialogs.

### 3. Zero-Wait Signal Companion

Away from the workstation, Signal (`signal-cli master` + `libsignal-client 0.109.2`) acts as an encrypted, single-owner remote control built around native Signal ergonomics:

- **Silent `✓✓` read receipts:** Reading a message updates `read_at`, syncs live to the WebUI, and cancels unread-timeout escalations silently.
- **Zero-typing steppers & `✅` reaction-acks:** `/approvals` and `/askme` step cleanly through waiting items one card at a time (`👍` approve with `✅` reaction-ack instead of noisy reply bubbles, `👎` note prompt, `🔍` plan/diff attachments, `⏸️` park, `⏭️` skip, `1️⃣`–`4️⃣` single-select).
- **Deterministic `0`-LLM multi-select & reactions:** Swipe-replying `1,2,4 keep loopback-only` parses options and notes deterministically. Reacting `📌` on any bubble files it straight into Work Board `ideas`, `❓` elaborates, `👀` marks read, and `👍` confirms drafts.
- **Priority-0 `xxx` emergency stop:** Sending `xxx` (or `/abort`) instantly aborts the active turn, clears coalescing timers and queued sends, and waits cleanly for your next instruction.

---

## Six-Channel `AudioIntentRouter`

A single shared desktop audio-capture controller (`desktop/audio_capture.py`) and one 3-stage `AudioIntentRouter` (**0-LLM fast-path → `GatewayLlmRunner` + `llguidance` multi-intent JSON → declarative `CHANNEL_POLICY`**) unify every microphone and audio-drop path:

| Channel | Trigger | Behavior & Hard Policy Guarantee |
| :--- | :--- | :--- |
| **1. Desktop Dictate** | `Ctrl+Alt+Space` | Deterministic text paste directly into the active app via `local-router /v1/audio/dictations`; zero side-effects |
| **2. Desktop Voice Note** | `Super+Shift+E` | Multi-intent capture (e.g., log a headache to `body.jsonl` **and** file a second Work Board idea) with sleek `Bauchbinde` confirm; pops Console only if routed to chat |
| **3. Desktop Live Voice** | `Super+Shift+C` | Reserved Milestone 24 realtime conversational `ChatAudioDock` seam with tool side-effects |
| **4. Async Device Drops** | `~/device/*/audionotes` | Settle-debounced, batch-coalesced intake where `CHANNEL_POLICY` enforces `quiet_ledger_only=True` — **structurally impossible** to spam `Bauchbinde` or Signal |
| **5. Signal Voice Note** | Encrypted Signal audio | Fast-path pure bio-feedback/scale logging (`✅` confirm) or explicit-cue mixed routing + concise Signal reply |
| **6. Passive Coaching** | Opt-in toggle (M24) | 100% local in-memory `tiny` gate emitting subtle `Bauchbinde` cues only; zero silent writes |

---

## 20 Unified Slash Commands & Single `bin/mypai` CLI

One canonical Gateway command registry serves identical deterministic commands across WebUI, Console, and Signal:

- **Navigation & Status:** `/help`, `/status` (alias `/update`), `/hotkeys` (alias `/keys`), `/ps`, `/queue`, `/mode` (alias `/dnd`).
- **Triage & Capture:** `/approvals`, `/ok`, `/no`, `/askme`, `/wish <note>` (files directly into Work Board `ideas`), `/bio` (0-LLM check-in & bodyscale parser), `/friction [on|off]`.
- **Execution & Control:** `/board`, `/steer`, `/run`, `/new`, `/close`, `/abort`, `/system`.

In the terminal and inside Dagu workflows, **one single typed control-plane CLI (`bin/mypai`)** replaces fragmented wrappers and eliminates raw HTTP calls across every automation script:

- `mypai {inform,ask,approval,chat,board,workflow,pim,presence,system,pricing,lifeos,ingest}` covers every Principal, Board, Workflow, PIM, Preference, Host, and Signal-Ingestion command uniformly.
- Surface-aware **`POST /v1/chat/starters`** (`2h` inactivity continuity window, respecting DND and silent hours) routes daily rituals (`morning-brief`, `evening-review`) straight to whichever surface you were just using.
