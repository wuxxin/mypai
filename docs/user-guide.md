# MyPAI User Guide

Everything you need to run MyPAI day to day across **WebUI**, **Signal**, **streaming TTY (`principal-chat`)**, and **GNOME Desktop** — with zero LLM calls on routine controls and strict privacy isolation for personal LifeOS and PIM data.

```mermaid
flowchart LR
    SIG["Signal (Phone / Desktop)"]
    WEB["WebUI (:22085/ui)"]
    TTY["TTY (principal-chat)"]
    DSK["GNOME Tray & Hotkeys"]
    GW["Principal Gateway (:22085)"]
    CHT["session:principal-chat"]
    BRD["Work Board & Dagu"]

    SIG & WEB & TTY & DSK <--> GW
    GW <--> CHT
    GW <--> BRD
```

---

## 1. The Four Daily Surfaces

| Surface | Best For | Access |
| :--- | :--- | :--- |
| **Control Plane WebUI** | Triage, Work Board, fullscreen chat, PIM, live session inspection, pricing/usage | `http://127.0.0.1:22085/ui` (UI password cookie) |
| **Signal** | Mobile approvals, quick commands, voice notes, photo attachments, polls | Allowlisted `SIGNAL_OWNER_UUID` only |
| **TTY `principal-chat`** | Fast keyboard-first terminal chat with live streaming & `/` tab-completion | Run `principal-chat` in any host/sandbox shell |
| **GNOME Desktop** | At-a-glance tray status, 4-mode routing switch, Quick-Attention Queue, instant dictation | SNI symbolic tray icon + QWERTZ shortcuts |

---

## 2. WebUI Views (`http://127.0.0.1:22085/ui`)

Sign in with your KeePassXC entry (`mypai@gateway-ui.localhost`). All views update live over SSE (`GET /ui/events`) with zero polling.

- **Unified Inbox (`#/attention`):** Displays open approvals, asks, Work Board gates, and unread informs grouped by urgency. Urgent (`HIGH-RISK`) items stay pinned at the top; correlated informs collapse cleanly; audit and decision history sits inside a collapsed drawer.
- **Work Board (`#/board`):** Kanban lifecycle (`ideas` → `backlog` → `planning` → `needs_plan_approval` → `building` → `verifying` → `review` → `approved_to_ship` → `shipping` → `done`).

  - **Search, sort & scope toolbar:** Instant text or `WK-` ID search, sort selector (priority/rank, newest, updated), and privacy-scope filter (`non_private` / `private_required`).
  - **Whole-header collapse:** Click any queue column header area without an interactive control to collapse or expand it.
  - **Inline quick actions:** 1-click **`Promote`** (`ideas`), **`Approve Plan`** (`needs_plan_approval`), **`Ship`** (`review`), and **`Park`** right on cards (with inline confirmation on shipping and park-reason selector).
  - **Backlog reorder (`↑` / `↓`):** Move backlog cards up or down directly via `POST /ui/board/reorder` (clear filters and sort by priority/rank to enable reordering).

- **Principal Chat (`#/chat`):** Shared durable conversation timeline with Signal and TTY.

  - **Fullscreen Focus Mode:** Click the **`100dvh Focus Mode`** toggle to hide outer header chrome and padding for a dedicated chat layout. Press `Esc` or click the exit pill to return.
  - **`/` Command Autocomplete:** Type a leading `/` to open a keyboard-navigable popover (`Up`/`Down`/`Tab`/`Enter`/`Esc`) backed by `GET /ui/chat/commands`. Slash-command responses render inline as styled cards without waking the LLM.
  - **Capture & Voice:** Attach screenshots via 1-click portal capture (`POST /ui/capture`) or switch to **Voice Mode** (`WS /ui/voice/realtime`) for full-duplex local speech with instant barge-in.

- **PIM (`#/pim`):** Strictly read-only Agenda and Mail Inbox hydrated from `$LIFEOS_CWD/PIM/state/latest.json` (never accessible via Bearer tokens). When a source is missing credentials or fails to sync, the view surfaces a clear degraded state (`degraded`, `error_sources`) instead of silently showing stale empty lists.
- **Sessions & Telemetry (`#/sessions`):** Active sessions, recent finished agents, aligned Flat/Call-Tree usage, and router drill-down.

  - **Estimated API Price:** Top KPI card shows equivalent API pricing (`$X.XX` with `$0.00 actual spend` subline) computed from SSOT `config/pricing.yml`, plus an amber warning pill if rates are stale (`>90d`) or models are unmapped. Historical turns without a reported model appear cleanly as **`(unreported)`**.
  - **Nested hook call-tree:** Expand any `session:*` turn in Call Tree mode to inspect linked `hook:<HookName>` child turns and underlying `local-router` HTTP sub-requests.
  - **Explicit `"Steer…"` popover:** Live steerable `session:*` and `omp` `pid:*` rows provide a **`Steer…`** button wired to CSRF-gated `POST /ui/sessions/steer` (`steer` or `follow_up`). Live trace modals (`SessionLiveModal`) stay **strictly read-only** (`401` on Bearer, zero mutate controls).
- **Host Drawer (`Host` pill):** 4 tabs (`Inference` compact `Model → Agent` mirror, `Processes`, `Devices` GSConnect quick actions, and `System Ops` proxying `/dagu/`).

---

## 3. Unified `/` Commands (Signal, WebUI `#/chat` & TTY `principal-chat`)

All three chat surfaces share the exact same deterministic registry (`GET /{v1,ui}/chat/commands`, zero LLM calls):

| Command | Aliases | Purpose |
| :--- | :--- | :--- |
| `/help [cmd]` | — | Categorized command overview or single-command usage |
| `/status` | — | Live Gateway, inference, routing, and session status ribbon |
| `/mode [auto\|desktop\|mobile\|dnd [duration]]` | `/dnd` | View or switch 4-mode presence routing (e.g. `/dnd 30m`) |
| `/new` | — | Close active session cleanly and prepare a fresh `principal-chat` session |
| `/close` | — | Summarize and close active `principal-chat` session back to idle (`0 MiB`) |
| `/abort` | `/stop` | Abort the currently running `principal-chat` turn |
| `/queue <msg>` | — | Queue a follow-up message after the active `principal-chat` turn |
| `/approvals` | — | List open Principal approval requests |
| `/ok <id> [note]` | `/approve` | Approve a pending request by short handle or `AP-` ID |
| `/no <id> [note]` | `/deny` | Deny a pending request by short handle or `AP-` ID |
| `/board [list\|add\|promote\|ok\|ship\|changes\|merge\|park\|resume ...]` | — | Inspect or manage Work Board cards |
| `/ps` | — | List live gateway sessions, `omp` mesh peers, and running workflows |
| `/steer <target> <msg>` | — | Send live steer/follow-up into `session:<name>`, `pid:<N>`, or `self` (audit-logged) |
| `/run [dag] [args]` | `/workflow`, `/workflows` | List Dagu workflows or trigger a run |
| `/system [upgrade [target]\|restart <unit>]` | — | Request a `HIGH-RISK` approval-gated host upgrade or service restart |

---

## 4. Streaming TTY Chat (`bin/principal-chat`)

`principal-chat` attaches directly to durable `session:principal-chat` over HTTP + SSE with live streaming deltas, channel provenance badges, and `/` tab-completion loaded from `GET /v1/chat/commands`:

```bash
principal-chat                                  # interactive streaming REPL
principal-chat --once "Check open approvals"    # single turn and exit
principal-chat --history 20                     # print last 20 turns
principal-chat --attach scratch/note.pdf        # attach local file or AT-... ID
principal-chat --no-stream --once "Status?"     # wait for synchronous JSON reply
```

- **`Ctrl+C` behavior:** Aborts an in-flight streaming turn (or clears the current input line) without closing history.
- **Local client commands (TTY only):** `/exit`, `/quit`, `/history [N]`, `/attach <path|AT-ID>`, `/clear` (legacy `/follow <msg>` maps cleanly to `/queue <msg>`). Every Gateway `/` command is dispatched directly via `POST /v1/chat/turns`.

---

## 5. 4-Mode Presence Routing, Desktop Hotkeys & Dictation

MyPAI separates *where* to notify you from *what* needs attention:

- **Routing modes** (synced across WebUI header popover, GNOME SNI tray radio menu, GTK4 `mypai-attention`, and `/mode`):

  - **`auto`:** Sticky desktop/messenger presence respecting AFK, lock state, and silent hours.
  - **`desktop`:** Prefers GNOME banners (still falls back on urgent alerts if the desktop bridge is offline).
  - **`mobile`:** Routes normal alerts directly to Signal even while active at the desktop.
  - **`dnd`:** Suppresses normal chimes/banners while keeping `HIGH-RISK` urgent rules intact.

- **Meeting quiet presence:** When your synced calendar shows an active event and `pim.in_meeting_quiet_presence: true`, normal alerts defer quietly to the Attention Queue (`in_meeting_deferred`). Upcoming events emit a deterministic reminder `15` minutes before start (`pim.reminder_lead_minutes`).
- **Locked QWERTZ keyboard shortcuts** (registered via XDG `GlobalShortcuts`; fallback via `mypai-hotkey-setup --install`):

| Shortcut | Action |
| :--- | :--- |
| `Super + Shift + A` | Open/focus GTK4 `mypai-attention` Quick-Attention Queue |
| `Super + Shift + S` | Interactive GNOME portal screen capture (`mypai-capture`) |
| `Super + Shift + W` | Open WebUI Work Board (`#/board`) |
| `Super + Shift + D` | Open WebUI Principal Chat (`#/chat`) |
| `Super + Shift + X` | Open WebUI Sessions & Telemetry (`#/sessions`) |
| `Ctrl + Alt + Space` | Toggle local media-muting voice dictation (press 1 records, press 2 pastes) |

- **Media-muting dictation:** Press `Ctrl+Alt+Space` to pause MPRIS media, mute PipeWire output, record 16 kHz mono audio (max `180 s`), transcribe via CPU `sherpa-onnx` (`:20090`), clean up via iGPU `tiny` (`:20081`), restore media/mute unconditionally, and paste via Wayland `RemoteDesktop` `Ctrl+V` (with clipboard fallback).
- **Signal voice notes:** Send any audio clip in Signal — Gateway transcribes it locally with `sherpa-onnx`, prepends the transcript header, and routes it into `principal-chat`.

---

## 6. Daily Rituals, PIM & `(Bio)-Feedback`

- **Read-only PIM (`local-pim`):** Syncs calendar, contacts, and mail strictly read-only every 30 minutes (`pim-sync-local.yaml`, least-privilege DAG-scoped secrets). Check health any time with `local-pim doctor` (prints boolean secret availability only — never raw passwords). See [Operations — PIM Setup](operations.md) for activation steps.
- **Morning Brief (`08:30`) & Evening Review:** Deterministic Dagu DAGs (`morning-brief.yaml`, `evening-review.yaml`) assemble `local-pim recap` output, Mind/Body state, and pending Work Board ideas with zero PIM secrets needed inside the ritual DAGs, then open a conversation in `session:principal-chat`.
- **`(Bio)-Feedback` (`GET /ui/biofeedback`):** Cookie-only read-only Mind + Body snapshot backed by `$LIFEOS_CWD/USER/STATE` (`biofeedback.enabled: true` in `config/gateway.yml`). Trigger an on-demand local `BioFeedback.ts checkin` from the WebUI panel (`POST /ui/biofeedback/checkin`, cookie + CSRF gated).

---

## 7. Quick Troubleshooting

- **Missing PIM mail or calendar entries:** Run `local-pim doctor` to verify binaries, `$LIFEOS_CWD/PIM/config/*` read-only policy, secret presence, and snapshot freshness.
- **Backlog `↑`/`↓` arrows disabled:** Clear the search/scope filters and switch sort back to Priority/Rank.
- **Can't steer a peer from `#/sessions`:** Only live `session:*` and `omp` `pid:*` rows expose **`Steer…`**; `agy:*` and `pulse` targets are intentionally rejected.
- **Slash command shows error in `#/chat`:** Run `/help <cmd>` for exact syntax; `/system upgrade|restart` always requires `HIGH-RISK` Principal approval.
