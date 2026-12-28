# Phase 21 (Part 1) — Unified Chat Design Specification

> **Status:** Locked via Part 1 `/grill-me` (baseline `1376e60` on `main`). Covers **Pillar 1 (Unified Chat)**, directly coupled cross-pillar interfaces (Pillar 2 Signal parity, Pillar 3 dropdown WebView auth boundary, Pillar 6 `FB-01a2aad5`, Pillar 7 Live Audio/Coaching entry point), desktop Quake WebView + GNOME Shell 51 companion extension, left-hand German QWERTZ keyboard map, and approved Dark & Light FigCraft wireframes.
>
> **Part 2 Scope:** Remaining 8 unlocked possibilities and Pillars 2–7 (Signal read receipts/reactions/mobile companion, full Role-Bound Gateway Token split & Privileged Ephemeral Workers & Gateway-Fronted Dagu debate, Harness Parity/`agy-ops`/Swarms/Cost Profiling, `session:lifeos-ops` Pulse/LifeOS audit, GSConnect `IN CALL` fix & Work Board triage, and full Pillar 7 real-time audio pipeline) will be locked in Part 2 `/grill-me` and synthesized into `docs/phase21-design-spec.md`.

---

## 1. Architectural Decisions (Locked)

### 1.1 Single-Surface Consolidation & Immediate Legacy Deletion

Consolidate all Principal interaction into **one keyboard-first Unified Chat WebUI** (`:22085/ui#/chat`), rendered identically in the full browser and in a preloaded borderless GNOME Quake dropdown WebView:

- **Retire & delete immediately on cutover:**
  - GTK4 Quick-Attention GUI: `bin/mypai-attention`, `src/mypai/desktop/attention_gui.py`, `mypai-attention.desktop`, and its manifest entries in `mypai.yml`.
  - Interactive TTY client: `bin/principal-chat` and its tests/references.
  - Separate Attention/Inbox view: `web/src/components/AttentionView.svelte` (all actionable queues fold into Unified Chat; deep Decision/Gateway audit views live inside Unified Chat's `Decisions` tab (`Alt+4`) and `#/sessions`).
- **Preserve non-GUI host helpers cleanly:** Extract `DesktopVoiceNoteController` out of `attention_gui.py` into `src/mypai/desktop/voice_note.py` (or `dictation.py`) before deleting `attention_gui.py`, keeping host PipeWire + MPRIS mute voice-note capture intact for `mypai-desktop-bridge`.
- **Capture UI Wish migration:** Move Capture UI Wish (`FB-<uuidv7>`) into WebUI (via `/wish` slash command, `⚙` composer menu, and top-bar menu action that drops open the Quake console directly to a compact Wish modal).
- **WebUI Navigation Simplification:** Replace `Attention · News | Work Board | Chat | PIM` with **3 primary views** (`Chat` as default landing `#/chat`, `Work Board` `#/board`, `PIM` `#/pim`), plus `Sessions` (`#/sessions`) and `Host` drawer — housed inside the **ultra-slim fused bottom dock** on `#/chat` so Unified Chat has **zero top header chrome**.

### 1.2 GNOME 51 Quake-Style Dropdown WebView & Top-Bar Indicator

Because GNOME Shell 51 (Wayland/Mutter) does not implement `zwlr_layer_shell_v1`, while `webkitgtk-6.0` (`2.54.5`), `gtk4` (`4.24.2`), and `libadwaita` (`1.10.0`) are already installed natively on the host:

- **Preloaded WebView Daemon (`bin/mypai-dropdown` / `src/mypai/desktop/dropdown.py`):**
  - Runs as a persistent host user service/helper alongside `mypai-desktop-bridge`, keeping a single `GTK4` + `WebKitGTK 6.0` window permanently preloaded on `http://127.0.0.1:22085/ui#/chat?surface=dropdown` for `<30ms` instant show/hide toggling.
  - **Window geometry:** **100% full monitor width**, anchored **flush beneath the GNOME top bar** (`y = panel_height`), **borderless**, **square `0px` corners**, with a subtle `1px` bottom hairline separating it from the desktop workspace underneath (`~72–78%` monitor height, configurable).
  - **Navigation & Media policy:** Strict loopback-only WebKit navigation policy (`http://127.0.0.1:22085/*` only; any external link delegates to `xdg-open`); WebKit `permission-request` auto-grants microphone capture **strictly** for `http://127.0.0.1:22085` so Live Voice/Coaching works inside the dropdown.
- **Minimal GNOME Shell 51 Companion Extension (`mypai-dropdown@mypai`):**
  - Handles Mutter-native top-edge positioning, full-width sizing on the active monitor, always-on-top, skip-taskbar/pager, and instant toggle via D-Bus.
  - Renders a native **GNOME Top-Bar Indicator** (`MP` symbolic icon + **colored live LED dot** + **compact numeric count badge(s)**, e.g. `MP ● 4 · 1⚡`) driven by strictly non-PII D-Bus state exported from `mypai-desktop-bridge`:
    - **LED Priority:** Indigo (Voice / Listening / Recording) > Rose (Urgent / High-Risk) > Amber (Pending Action / DND) > Emerald (Working / Streaming) > Dim Neutral (Idle).
    - **Left-click** (and **`Super+Shift+Y`**) toggles the exact same Quake dropdown at any point from any workspace.
    - **Right-click** opens a compact menu (Routing mode `Auto/Desktop/Mobile/DND`, Dictate / Voice Note, Capture Screen, Capture UI Wish, Open Full Browser).

### 1.3 Auth Boundary for the Preloaded Dropdown WebView (Pillar 3 Aligned)

```mermaid
flowchart LR
    Bridge["mypai-desktop-bridge<br/>(host desktop-bridge token)"] -- "POST /v1/ui/tickets" --> GW["mypai-gateway :22085"]
    GW -- "One-time ticket" --> Drop["mypai-dropdown<br/>(Ephemeral WebKitGTK 6.0)"]
    Drop -- "GET /ui/auth?ticket=..." --> GW
    GW -- "HttpOnly cookie + CSRF" --> Drop
    Drop -- "SSE + /ui/* + WS voice" --> GW
    Sig["Signal :20888"] -- "Inbound / Parity cmds" --> GW
```

- **Aligned with Pillar 3's role-bound token split:** `mypai-dropdown` never receives `PRINCIPAL_GATEWAY_TOKEN` or any agent token. It uses strictly the host-only `desktop-bridge` role-bound token (evolving cleanly from today's `0600` `callback.token`) solely to request a single-use launch ticket from `POST /v1/ui/tickets` (`next="/ui#/chat?surface=dropdown"`).
- **Ephemeral `WebKit.NetworkSession`:** `mypai-dropdown` exchanges the one-time ticket at `/ui/auth?ticket=...` into an **in-memory ephemeral cookie jar** (`WebKit.NetworkSession.new_ephemeral()`): zero Bearer tokens ever enter WebView JS/DOM, zero session cookies touch disk, and HTTP `401` expiry triggers a silent single-use ticket re-mint.
- **Preserves strict cookie-only `/ui/*` isolation:** All read-only live session routes, `/ui/pim`, `/ui/biofeedback`, `/ui/chat/*`, `/ui/sessions/steer`, and `WS /ui/voice/realtime` enforce the exact same `HttpOnly; SameSite=Strict` cookie + `X-CSRF-Token` + Same-Origin policy in both browser and dropdown.

### 1.4 One Continuous Conversation Model & Standalone Information (`IN-`) Flow

All Principal I/O unifies into **one chronological conversation stream** persisted in Gateway DB (`chat_turns`):

- **Turn `kind` taxonomy:** `chat` | `slash_command` | `starter` | `action_resolution` | `inform_ack` | `media_inbound`.
- **Resolving `AP-`, `AK-`, and Work Board Gates (`board_plan`, `board_review`):**
  - Acting on any item in the compact Actionable Boxes removes it immediately from its box and persists a compact, first-class **`action_resolution` turn** inline in the conversation stream (`0` LLM tokens — never auto-triggers an LLM turn).
  - Work Board `plan_review` and `ship_review` gates appear inside the **Approvals & Board Reviews** box with explicit `PLAN REVIEW` / `VERIFY REVIEW` badges and 1-click `[Plan Overlay ↗]` / `[Diff & Proofs ↗]` modal overlays (zero navigation away from chat).
  - Recent resolved outcomes are injected passively into `<gateway-context>` on the next `session:principal-chat` turn; every inline folded card also provides a 1-click **`Discuss`** (`d`) action to explicitly invoke the LLM on that item.
- **Standalone Information (`IN-`) Flow (Non-Starter Notices):**
  - **While unread:** Appears in **Unread Notices & Incoming Media** (or auto-groups onto a correlated `AP-`/`AK-` by `card_id`/`run_id`/`tool_call_id`/`source`). Its handle and title are **already passively included in `<gateway-context>`** so if the Principal immediately asks *"what's in that PIM notice?"*, `principal-chat` answers directly and auto-marks the referenced `IN-` read.
  - **`Mark Read` (`c`):** Removes it from Unread Notices and folds a compact 1-line `inform_ack` pill inline into the stream (`0` LLM tokens, `[Expand] [Discuss]`) so later follow-up questions retain full timeline context.
  - **`Discuss` (`d`):** Marks read, folds inline, attaches the inform chip to the fused composer, and focuses input immediately.
  - **`Silent Dismiss` (`x`) / `Mark All Read`:** Clears without flooding the stream (optional single compact batch pill `"Marked N notices read"`).
- **Inbound Media, Voice Notes & Attachments:**
  - All inbound feeds — Signal photos/audio/docs (`AT-*`), Syncthing/desktop voice notes (`VoiceNoteRouter`), Screen Capture (`Super+Shift+S`), clipboard paste (`Ctrl+V` images), and local `xberg` document extracts — render as compact inline chips inside bubbles **and** appear in the **Incoming Media & Notices** box / `Media` tab (`Insert into Composer`, `Play ▶`, `Transcribe / Extract`, `Discuss in Chat`).

### 1.5 Channel Continuity & First-Class Conversation Starters

- **Exact Surface Continuity (`surface_channel`):**
  - Extend Gateway presence & `chat_turns` channel tracking from `messenger|ui|terminal` to **`webui` | `gnome-webview` | `signal`** (retiring `terminal`).
  - Every Principal turn stamps its active `surface_channel`; Gateway naturally continues replies on the last active surface (while `webui` and `gnome-webview` share the live SSE stream in real time).
- **First-Class `ConversationStarter` Primitive (`POST /v1/chat/starters`):**
  - Canonical request payload:
    - `topic: str` (e.g. `"morning-brief"`, `"evening-review"`)
    - `precomputed_context: dict[str, Any] | str | None`
    - `opening_message: str | None` (pre-rendered or synthesized via `session:principal-chat`)
    - `preferred_if_unsure: Literal["webui", "gnome-webview", "signal"] | None = None`
    - `inactivity_threshold_seconds: int = 7200` (default `2h`)
    - `urgency: AttentionUrgency = "normal"`
  - **Routing rule:** Always persists a `kind: "starter"` turn into the unified conversation stream. If Principal activity was `<= inactivity_threshold_seconds` ago, continues on that last active surface; if `> inactivity_threshold_seconds` ago (or presence is uncertain) and `preferred_if_unsure` is non-null, routes there (respecting DND/silent hours unless `urgent`). On desktop, notifies via GNOME toast + top-bar LED/badge — **never** unsolicited auto-pop of the Quake dropdown.

### 1.6 Cross-Pillar Touchpoints Locked for Unified Chat

- **3-Mode Voice & Audio Architecture (Pillar 7 Ready):**
  1. **Dictate, Clean & Paste (`Ctrl+Alt+Space`):** Host `sherpa-onnx` STT → `local-tiny` cleanup → pastes into active desktop app.
  2. **Dictate Inbound / Voice Note (`Super+Shift+E`):** Host PipeWire capture → `VoiceNoteRouter` (`board | wish | note | chat`) feeding directly into Unified Chat / Media tray.
  3. **Live Voice Chat & Coaching (`Super+Shift+C` / `Alt+E` / composer `🎙` button):** Expands a slim inline **Audio Dock** directly above the composer supporting `Talk` (`WS /ui/voice/realtime`) now and an extensible `Listen & Coach` passive mode tab for Pillar 7.
- **Switchable Session Friction & Issue Capture:**
  - Controlled via the composer `⚙` popover and canonical `/friction on|off` slash command (default **OFF** to control compute cost, persisted in Gateway config/state).
  - When enabled, runs a structured distillation pass during `chat_memory.py` context saves to extract **Friction** (redundant tool calls, retries, bad parameters, missing schema/doc examples) and **Issues** (unrelated errors spotted mid-task), deduplicating and filing them strictly into Work Board `ideas` (never auto-promoting to `backlog`).
- **Signal Parity Triage Commands (Canonical `src/mypai/gateway/slash_commands.py`):**
  - `/askme` — interactive step-through of all waiting `AK-` questions one-by-one.
  - `/approve` (with **no arguments**) — interactive step-through of all waiting `AP-` approvals and Work Board gates (keeping `/approve <id> [note]` for direct resolution).
  - `/update` — concise digest of all waiting approvals, questions, board gates, and unread informs.
  - `/wish [note]` — file a `FB-<uuidv7>` UI wish (also reachable from tray/composer).
  - `/bio` — trigger an on-demand `(Bio)-Feedback` check-in (`AK-` A2UI form).
  - `/friction [on|off]` — inspect or toggle session Friction & Issue distillation.

---

## 2. Source Review Findings (Current WebUI & `FB-01a2aad5`)

Direct inspection of `web/src/App.svelte`, `HeaderBar.svelte`, `ChatView.svelte`, `ChatLiveTraceOverlay.svelte`, `AttentionView.svelte`, `store.svelte.ts`, `src/mypai/desktop/{tray,shortcuts,bridge,attention_gui}.py`, and the live screenshot for `FB-01a2aad5-e061-767e-a5d7-ee75c22d07c5` identified five defects fixed natively by the redesign:

1. **~140px wasted top chrome:** Stacked `HeaderBar` (`~48px`) + `<main py-5>` (`40px`) + redundant `"Principal Chat"` sub-header (`~52px`) — **eliminated completely** by removing the top header on `#/chat` and fusing navigation/status into the `26px` bottom footer of the Command Deck.
2. **Idle Live Trace holds `min-h-[168px]` empty space:** `ChatLiveTraceOverlay.svelte` kept an empty box open when `0 tools` were running — **fixed** by auto-collapsing `Tools | Thinking` to `0px` when idle while expanding to **4 visible tool rows + equal-size Thinking** during active turns.
3. **Slash popover keyboard bug (`FB-01a2aad5`):** `Tab` jumped focus to the Attach button and `Enter` failed to select highlighted commands reliably in live use — **fixed natively** in the new Fused Command Deck with capture-phase key handling on the composer, explicit `aria-activedescendant`, `preventDefault()` + `stopPropagation()` on `Tab`/`Enter`/`ArrowUp`/`ArrowDown`/`Escape`, trailing/leading whitespace tolerance, and dedicated Vitest + live browser regression tests.
4. **Principal slash turn misclassification:** `detectSlashTurn()` in `ChatView.svelte` styled the Principal's own `/board` prompt as a `SLASH · /command` deterministic response card — **fixed** by strictly scoping slash-card styling to `role === "system"` / `kind === "slash_command"` responses.
5. **Non-floating slash popover & bulky composer:** Replacing the two-row composer + separate toolbar with a **single-row auto-growing fused Command Deck** (`42px` idle, grows upward cleanly on multi-line input, shrinks back on send, `steer` as default interactive dispatch mode) where the fused `/` shelf smoothly pushes `Tools | Thinking` upward without stealing focus.

---

## 3. Unified Chat Component, Layout & Viewport Architecture

### 3.1 Core Design Grammar

- **Zero Top Header Chrome:** On `#/chat` (both full browser and Quake dropdown), the conversation stream starts immediately at the top edge (`padding-top: 8–12px`).
- **Messenger-Style Asymmetric Bubbles:**
  - **Principal messages (right-aligned, `max-w-[78%]`):** Vivid accent bubble stopping clearly before the left edge; inline bottom-right metadata (`Signal · 08:36 ✓✓`) and inline attachment/voice chips (no redundant multi-line header above bubbles).
  - **Assistant messages (left-aligned, `max-w-[78%]`):** Crisp neutral bubble stopping clearly before the right edge; inline bottom-right timestamp, streaming emerald border/dot, optional compact `STARTER · <topic>` tag, and corner reaction pill (`👍`).
  - **Folded Resolutions / Acknowledged Notices:** Compact 1-line horizontal pill rows (`✓ APPROVED AP-4f12 · 0 LLM · 08:34 · [Discuss]`).
- **Equal-Size `Tools (4)` & `Thinking` Dual Pane (`~166px` height):**
  - Left 50%: **4 comfortably visible tool call rows** (independent autoscroll, pause on manual scroll-up).
  - Right 50%: **Equal-height & equal-width `Thinking` stream** (monospace, independent autoscroll).
  - Auto-collapses cleanly to `0px` when idle (activity remains visible in the fused bottom footer).
- **Naturally Fused Bottom Command Deck (One Rounded Surface):**
  - **Top Shelf (conditional):** Seamless `/` Slash Command selector (`↑`/`↓`, `Tab`/`Enter` select, `Esc` dismiss) divided by a `1px` accent hairline — opening it smoothly pushes `Tools | Thinking` upward.
  - **Middle Row (Smart Auto-Growing Input, `steer` Default):** Inline icon buttons `[📎]` `[📷]` `[🎙]` left + upward-growing `<textarea rows="1">` (grows up to `30vh` and shrinks back to 1 row on clear/send) + `[⚙]` `[↵]` right (`■` Abort while streaming). Dispatch defaults to **`steer`** (starts a turn when idle, steers immediately when active; `follow_up`/`prompt` override tucked in `⚙`).
  - **Fused Footer (`26px`, hairline-separated inside the same card):** Left = `MP` + `Chat | Board [N] | PIM [M]` · Center = **Live Activity Pill** (`● Thinking · 1 tool` / `● Streaming` / `● Waiting on you (N)` / `○ Idle`) · Right = quick counts (`AP N` `AK M` `IN K`), `Sess`, `Auto·Desk ▾`, `Host ●` (and `↗ Full` in Quake dropdown).
- **50/50 Modular Aspect-Ratio Adaptation:**
  - **Wide / Fullscreen (`aspect >= 1.15` & `width >= 1180px`) and Full-Width Quake Dropdown:**
    - **Left 50%:** Conversation Stream + `Tools (4) | Thinking` + Fused Command Deck.
    - **Right 50%** (toggleable via `Alt+W`): Sub-tabs **`Inbox` | `Media` | `Decisions`**. Default `Inbox` displays **3–4 visible Approvals & Board Reviews**, **Structured Questions**, and **Unread Notices & Incoming Media**.
  - **Half-Screen (`width < 1180px` or portrait `aspect < 1.15`):**
    - Full-width Conversation Stream + **Swappable Lower 50/50 Dual-Slot** (`Alt+S` rotates `Tools (4) | Thinking` ↔ `Approvals & Board | Questions, Forms & Media` ↔ collapsed `0px` zen mode) + Fused Command Deck.
- **Zero-Nav Detail & Review Overlays:**
  - Clicking **`Plan Overlay ↗`**, **`Diff & Proofs ↗`**, **`Details ↗`**, or **`Open Form Overlay ↗`** (or pressing `e` / `Enter` on a focused card) opens a centered modal overlay directly over Unified Chat:
    - **Plan / Verify Review Overlay:** Tabs for `Summary & Advisory`, `Diff (diff.html)`, `Proofs`, and `Plan`, with inline revision note (`adjust | extend | replan`) and `[Approve & Ship (a)]` / `[Request Changes]`.
    - **Long Question / A2UI Form Overlay:** Full multi-field `UiSurfaceRenderer` (choices, toggles, multi-line inputs, Bio-Feedback check-ins, Dagu `human.task` forms) with `Ctrl+Enter` submit and `Esc` close.

---

## 4. Locked Left-Hand German QWERTZ Keyboard Map

Engineered strictly around the left-hand German QWERTZ cluster (`a y s w x e d c` + `1 2 3 4` + `Ctrl+Alt+Space`) — **zero right-hand `0`**, **zero `Q`**, and zero browser shortcut conflicts.

### 4.1 Global Desktop Shortcuts (XDG `GlobalShortcuts` + `gsettings` Fallback)

| Shortcut | ID | Action |
| :--- | :--- | :--- |
| **`Super+Shift+Y`** | `mypai-chat-dropdown` | **Toggle GNOME Quake Unified Chat Dropdown** (same as top-bar `MP` click) |
| **`Super+Shift+A`** | `mypai-inbox-dropdown` | Open Quake Dropdown focused directly on **Approvals & Actionable Inbox** |
| **`Super+Shift+D`** | `mypai-chat-browser` | Open/focus full-browser **Unified Chat** (`:22085/ui#/chat`) |
| **`Super+Shift+W`** | `mypai-board` | Open **Work Board** (`:22085/ui#/board`) |
| **`Super+Shift+S`** | `mypai-capture` | Interactive **Screen Capture** (`mypai-capture` → attaches `AT-*`) |
| **`Super+Shift+X`** | `mypai-sessions` | Open **Sessions & Telemetry** (`:22085/ui#/sessions`) |
| **`Ctrl+Alt+Space`** | `mypai-dictation` | **Voice Mode 1 — Dictate, Clean & Paste** into focused desktop app |
| **`Super+Shift+E`** | `mypai-voice-note` | **Voice Mode 2 — Dictate Inbound / Voice Note** (`VoiceNoteRouter` → Chat/Board/Wish/Note) |
| **`Super+Shift+C`** | `mypai-voice-live` | **Voice Mode 3 — Live Voice Chat / Coaching** (opens Quake Dropdown with Audio Dock active) |

### 4.2 In-App Unified Chat Shortcuts (Browser & Quake WebView)

| Context | Shortcut | Behavior |
| :--- | :--- | :--- |
| **Global Focus** | `Alt+Y` | Focus Composer immediately |
| **Pane Focus** | `Alt+1` / `Alt+2` / `Alt+3` | Focus **Approvals & Board** / **Questions** / **Unread & Incoming Media** |
| **History Tab** | `Alt+4` | Switch right/lower pane to **Decision & Audit History** |
| **Slot Rotate** | `Alt+S` | Rotate lower dual-slot (`Tools\|Thinking` ↔ `Actionable` ↔ collapsed `0px`) |
| **Split Toggle** | `Alt+W` | Toggle right 50% pane on Fullscreen / Quake Dropdown |
| **Trace Toggle** | `Alt+A` | Toggle `Tools \| Thinking` pane visibility directly |
| **Audio Dock** | `Alt+E` | Toggle inline **Voice / Live Talk & Coach Dock** |
| **Quick Actions** | `Alt+C` / `Alt+D` / `Alt+X` | Screen Capture / Discuss selected item / **Abort** active streaming turn |
| **Composer** | `Enter` / `Shift+Enter` / `Tab` | Send (`steer` default; selects `/` cmd) / Newline (grows up) / Complete `/` cmd (`FB-01a2aad5`) |
| **Layered `Esc`** | `Esc` | Close Overlay → Dismiss `/` popover → Focus Composer → Retract Quake Dropdown (when input empty) |
| **Focused Box** | `w`/`s` (or `↑`/`↓`), `1`–`4` | Navigate cards; select numbered options on `AK-` questions |
| **Focused Box** | `a` / `x` / `e` (`Enter`) / `d` / `c` | **Approve** (2-step guard on `HIGH RISK`) / **Deny or Dismiss** / **Open Overlay** (`Ctrl+Enter` submits) / **Discuss** / **Mark Read** |

---

## 5. Approved FigCraft Wireframes (Dark & Light)

Editable `.figcraft` and `.json` sources live in `scratch/phase21-wireframes/` (generated via `figcraft-cli` by `scratch/phase21-wireframes/generate_wireframes.py`). Approved 2x PNG renders are persisted under `docs/images/phase21/`:

### 5.1 Fullscreen 50/50 Split (Dark & Light)

![Unified Chat Fullscreen 50/50 — Dark](../images/phase21/01-unified-chat-fullscreen-dark.png)

![Unified Chat Fullscreen 50/50 — Light](../images/phase21/02-unified-chat-fullscreen-light.png)

### 5.2 Half-Screen Dual States (Tools/Thinking + Fused `/` Shelf vs `Alt+S` Actionable Rotation — Dark & Light)

![Unified Chat Half-Screen Dual States — Dark](../images/phase21/03-unified-chat-halfscreen-dark.png)

![Unified Chat Half-Screen Dual States — Light](../images/phase21/04-unified-chat-halfscreen-light.png)

### 5.3 GNOME 51 Full-Width Square-Corner Quake Dropdown & Top-Bar LED/Badge (Dark & Light)

![GNOME 51 Quake Dropdown — Dark](../images/phase21/05-gnome-quake-dropdown-dark.png)

![GNOME 51 Quake Dropdown — Light](../images/phase21/06-gnome-quake-dropdown-light.png)

### 5.4 Plan/Verify Diff & Proofs Overlay, Long Question Form, Decision History & Media Tray (Dark & Light)

![Review Overlays, Decision History & Media Tray — Dark](../images/phase21/07-overlays-and-history-dark.png)

![Review Overlays, Decision History & Media Tray — Light](../images/phase21/08-overlays-and-history-light.png)

---

## 6. Backend, API, Desktop & Migration Contracts

| Layer | Contract / Schema Change |
| :--- | :--- |
| **Gateway DB Migration** | Extend `chat_turns` `source_channel` CHECK constraint to `('webui', 'gnome-webview', 'signal')` (migrating legacy `'ui'` → `'webui'`, `'messenger'` → `'signal'`, `'terminal'` → `'webui'`); add `kind` (`chat \| slash_command \| starter \| action_resolution \| inform_ack \| media_inbound`) and optional `ref_entity_id` (`AP-`/`AK-`/`IN-`/`WK-`/`AT-`). |
| **Unified Timeline Fold-In** | Resolving `AP-`, `AK-`, `board_plan`, `board_review`, or marking `IN-` read (non-silent) atomically appends a `0`-LLM `action_resolution` / `inform_ack` row to `chat_turns` and publishes an SSE `chat` delta so all open surfaces update immediately. |
| **Passive `<gateway-context>`** | Injects recent resolved outcomes + currently unread `IN-` handles/titles into `session:principal-chat`'s ephemeral context header (auto-marking any explicitly referenced `IN-` read). |
| **Conversation Starters** | New `POST /v1/chat/starters` (`topic`, `precomputed_context`, `opening_message`, `preferred_if_unsure: webui\|gnome-webview\|signal\|null`, `inactivity_threshold_seconds: 7200`, `urgency`); migrate `morning-brief` and `evening-review` DAGs to call it. |
| **Slash Commands (`slash_commands.py`)** | Add `/askme`, `/approve` (0-arg step-through), `/update`, `/wish`, `/bio`, and `/friction [on\|off]`, exposed identically to Signal and `GET /ui/chat/commands`. |
| **Friction & Issues Loop** | Config flag `chat.friction_capture_enabled: false` in `config/gateway.yml` + runtime toggle (`POST /ui/chat/settings` & `/friction on\|off`); hooks into `chat_memory.py` save path to file deduplicated Work Board `ideas`. |
| **Desktop Dropdown & Extension** | New `bin/mypai-dropdown` (`src/mypai/desktop/dropdown.py`) + GNOME Shell 51 extension `mypai-dropdown@mypai` (installed by `mypai.yml` `host_install`), driven by `mypai-desktop-bridge` D-Bus toggle & non-PII LED/badge state. |

---

## 7. Tier 1 Upfront Trust-Boundary & Legacy-Deletion Checklist

- **Legacy deletions required in the Unified Chat track:**
  - Delete `bin/mypai-attention`, `src/mypai/desktop/attention_gui.py`, `mypai-attention.desktop`, and its `mypai.yml` / test references (after extracting `DesktopVoiceNoteController`).
  - Delete `bin/principal-chat` and its `mypai.yml` / test references.
  - Delete `web/src/components/AttentionView.svelte` and remove `#/attention` from primary nav (redirecting legacy `#/attention` hashes cleanly to `#/chat`).
- **Trust-boundary invariants:**
  - `mypai-dropdown` runs on the host (same trust plane as `mypai-desktop-bridge`), uses **ephemeral** WebKitGTK storage, authenticates strictly via host-only `desktop-bridge` token → one-time `/v1/ui/tickets` → `HttpOnly` cookie, blocks non-loopback navigations, and auto-grants microphone permission strictly for `http://127.0.0.1:22085`.
  - GNOME Shell extension `mypai-dropdown@mypai` receives **strictly non-PII counts and LED enum states** over session D-Bus — zero message text, titles, or tokens ever cross into GNOME Shell JS.
  - Zero changes to cloud sandbox confinement (`~/agent-private/lifeos` remains kernel-unmounted in `antigravity-gui` and `headless-agy`).

---

## 8. Signal Companion UX Contract & Simulated Mobile Flows

Because Signal provides **neutral chat bubbles**, **at most one emoji reaction per user per message** (a second reaction replaces the first), **styled text (`**bold**`, `||spoiler||`)**, **swipe-quote replies**, **typing indicators**, **editable messages**, and **attachments/voice notes**, the Signal parity surface is explicitly designed around zero-clutter native Signal mechanics:

- **Zero-Typing Triage Steppers (`0` LLM):**
  - `/update` sends one compact digest card (`Approvals`, `Board Gates`, `Questions`, `Unread Notices`).
  - `/approve` (with `0` args) steps through pending `AP-` and Work Board gates one card at a time: `👍` Approve/Ship, `👎` Deny/Request Changes, `⏭️` Skip, `🔍` Attach full plan or zoomable `diff.png` + `diff.html`, `⏸️` Park (Board cards).
  - `/askme` steps through waiting `AK-` questions (and splits multi-field A2UI forms into 1 focused prompt per message).
  - **Reaction-Ack Confirmation:** Instead of spamming extra `"✓ Approved"` text bubbles on simple approvals/single-selects, Gateway reacts `✅` back onto the resolved card and advances immediately to the next card.
- **Deterministic Single-Select, Multi-Select & Optional Note Grammar (`0` LLM):**
  - **Single-select (no note):** 1-tap emoji reaction `1️⃣`–`4️⃣`.
  - **Single-select + note or Multi-select (`allow_multiple: true`) + optional note:** Text swipe-reply with leading comma/space option numbers followed by optional free-text note (e.g. `1,2,4 keep backhatch strictly loopback-only`). Gateway reacts `✅` and replies with a 2-line parsed confirmation (`React ↩️ within 2m to edit`).
  - **Voice notes stay strictly for free-text chat, swipe-reply discussion, and free-text/deny feedback notes** — never used to guess structured multi-select option numbers.
  - **`👎` Deny / Request Changes Note Prompt:** Reacting `👎` on an `AP-` or Board card sends a 1-line prompt (`"✏️ Note for Deny/Revision? Reply with text or voice, or react ⏭️ to skip"`). Direct swipe-reply (`"adjust: also assert local-inference health"`) skips the extra prompt and files `request-changes` in 1 step.
- **Live Working State & Actionable Chat Reactions:**
  - Native Signal typing indicator for turns `< 5s`, and at most **one editable `⏳ Working` progress message** for longer tool turns (zero progress spam), with live steering on any inbound text.
  - Normal chat reactions act intentionally (`❓` elaborate, `📌` save to Work Board `ideas`, `👀` silent mark-read on `IN-` notices, `👍` confirm).

### 8.1 Signal Board 1 — `/update` Digest, `/approve` Stepper, `/askme` & Standalone `IN-` (Dark & Light)

![Signal Board 1 Triage & Inbound Media — Dark](../images/phase21/09-signal-triage-and-reviews-dark.png)

![Signal Board 1 Triage & Inbound Media — Light](../images/phase21/10-signal-triage-and-reviews-light.png)

### 8.2 Signal Board 2 — Starters (`>2h` Fallback), Actionable Reactions, Live Steer & Private Guide (Dark & Light)

![Signal Board 2 Starters & Continuity — Dark](../images/phase21/11-signal-starters-and-continuity-dark.png)

![Signal Board 2 Starters & Continuity — Light](../images/phase21/12-signal-starters-and-continuity-light.png)

### 8.3 Signal Board 3 — Honest Signal Rendering: Work Board Plan/Verify, Multi-Select + Notes & Voice Feedback (Dark & Light)

![Signal Board 3 Board Approvals & Multi-Select — Dark](../images/phase21/13-signal-board-and-selections-dark.png)

![Signal Board 3 Board Approvals & Multi-Select — Light](../images/phase21/14-signal-board-and-selections-light.png)

