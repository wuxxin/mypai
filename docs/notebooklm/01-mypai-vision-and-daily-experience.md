# MyPAI Vision and Daily Experience

## Why MyPAI Exists

Most personal AI setups force an uncomfortable trade-off: either give a cloud assistant full access to private emails, calendars, and personal notes, or wrestle with fragile local scripts that feel clunky and burn GPU time on trivial tasks.

**MyPAI** resolves that trade-off with a single principle: **treat personal agency and privacy as kernel-enforced architecture, not polite prompts.** Built on bare-metal Linux, MyPAI integrates five cohesive layers into one calm, local-first assistant:

- **LifeOS** — an intent-engineering Digital Assistant that tracks personal context, daily rituals, and memory strictly on local hardware.
- **Oh-My-Pi (`omp`)** — a local coding and operations agent harness with tight tool policies, hooks, and peer collaboration.
- **Antigravity (`agy`)** — an optional cloud coding harness harnessed for heavy software engineering while physically blocked from mounting private personal files.
- **A confined local inference plane** — dedicated dGPU, iGPU, and CPU backends fronted by one OpenAI-compatible router so every local workload stays fast and uncontended.
- **The Principal Gateway & Dagu** — a deterministic zero-LLM control plane, PostgreSQL event/memory store, four daily user surfaces, and scheduled multi-step automation.

The guiding rule throughout the system is **deterministic first, LLM second**. Checking status, routing a notification, reacting with a thumbs-up, promoting a task card, or reading a calendar snapshot never wakes a language model.

---

## One Assistant Across Four Daily Surfaces

Whether the user is sitting at a Linux workstation, typing in a terminal, or walking away with a phone, every surface connects to the exact same durable state inside the **Principal Gateway** (`mypai-gateway`).

### 1. Control Plane WebUI

A fast, authenticated Svelte 5 single-page application served directly from localhost under strict Content Security Policy with zero polling (every panel updates live over Server-Sent Events):

- **Unified Inbox (`#/attention`):** Gathers open approvals, questions, Work Board gates, and unread informs sorted by urgency. High-risk requests pin cleanly at the top; correlated updates collapse into compact threads; past decisions tuck away into an audit drawer.
- **Work Board (`#/board`):** A Kanban workflow turning rough ideas into tested, shipped code or notes. Includes an instant search/ID bar, sort selector, privacy-scope filter, whole-header click-to-collapse columns, 1-click inline actions (`Promote`, `Approve Plan`, `Ship`, `Park`), and backlog reorder arrows (`↑`/`↓`).
- **Principal Chat (`#/chat`):** Shared durable timeline synchronized with Signal and the terminal. Features a **`100dvh` Fullscreen Focus Mode** that hides outer chrome for distraction-free conversation, a floating **`/` command autocomplete popover**, inline command-response cards that run without waking an LLM, 1-click screen capture attachments, and full-duplex **Voice Mode**.
- **Read-Only PIM (`#/pim`):** Displays today's agenda and mail inbox from a local pre-ingested snapshot. If a mail or calendar source is missing credentials or fails to sync, the view explicitly flags a degraded state rather than silently pretending the inbox is empty.
- **Sessions & Telemetry (`#/sessions`):** Live view of running agents, recent finished runs, aligned Flat and Call-Tree token breakdowns, and an **`Estimated API Price`** card comparing equivalent cloud API cost against **`$0.00` actual local spend**. Child hook executions nest cleanly under their parent session turn, historical entries missing model data display clearly as `(unreported)`, and live steerable rows include an explicit **`Steer…`** popover while trace modals stay strictly read-only.
- **Host Drawer:** Four quick tabs exposing compact `Model → Agent` inference metrics, cgroup process trees, mobile device quick actions via GSConnect, and an authenticated reverse proxy into the Dagu workflow dashboard.

### 2. Signal (Mobile & Remote Control)

On the go, Signal serves as a private, encrypted remote control restricted to a single allowlisted owner account:

- **Zero-LLM interactions:** Tap a thumbs-up or thumbs-down reaction on an approval bubble, swipe-reply with a note, vote in a native poll, or send a slash command.
- **Voice notes & attachments:** Drop an audio clip in Signal and the local speech-to-text engine transcribes it automatically before routing it to chat. Send screenshots or documents to stage them safely for inspection or workflows.
- **Mobile-first formatting:** Concise summaries sit above Signal's fold, long logs tuck cleanly inside `||spoiler||` tags, and status badges distinguish LifeOS, local agents, cloud agents, and workflows at a glance.

### 3. Streaming TTY Chat (`principal-chat`)

For keyboard-first work in a terminal, `principal-chat` attaches directly to the same durable chat session over HTTP and SSE:

- Streams assistant deltas live with channel provenance badges.
- Pulls the live command list from the Gateway on connect for instant `/` tab-completion.
- Pressing `Ctrl+C` cleanly cancels an in-flight turn or clears the current input without losing history.
- Also works as a scriptable `--once` CLI with file attachments and `--history` inspection.

### 4. GNOME Desktop Integration

A lightweight native host companion bridge keeps MyPAI unobtrusive on the desktop:

- **Symbolic tray icon:** Reflects idle, pending attention, urgent, DND, and recording states with a live menu to switch routing modes.
- **Global QWERTZ shortcuts:** Left-hand `Super+Shift` chords open the Quick-Attention Queue, interactive screen capture, Work Board, Principal Chat, and Sessions & Telemetry.
- **Media-muting voice dictation (`Ctrl+Alt+Space`):** Press once to pause playing media, mute audio output, and record locally. Press again to transcribe and clean up filler words on local hardware, unconditionally restore media/mute state, and paste the clean text straight into the active window via Wayland portals.

---

## Unified Slash Commands Everywhere

A single canonical Gateway registry powers **15 deterministic commands** identically across Signal, WebUI `#/chat`, and TTY `principal-chat`:

- **Status & routing:** `/help`, `/status`, `/mode [auto|desktop|mobile|dnd]` (alias `/dnd`).
- **Session lifecycle:** `/new`, `/close`, `/abort` (`/stop`), `/queue <msg>`.
- **Approvals:** `/approvals`, `/ok <id> [note]` (`/approve`), `/no <id> [note]` (`/deny`).
- **Work & agents:** `/board`, `/ps`, `/steer <target> <msg>`.
- **Automation & ops:** `/run` (`/workflow`), `/system [upgrade|restart]` (always `HIGH-RISK` approval-gated).

---

## Quiet Presence, Daily Rituals & `(Bio)-Feedback`

MyPAI separates *where* to reach you from *what* needs attention. Four presence modes (**Auto**, **Desktop**, **Mobile**, **DND**) synchronize across the WebUI header, tray icon, Quick-Attention window, and `/mode` command.

- **Meeting-aware quiet presence:** When your synced calendar shows an active meeting, routine notifications defer silently to the Attention Queue instead of interrupting you. Upcoming events trigger a deterministic reminder 15 minutes before start.
- **Phone-call hold:** During active phone calls detected via GSConnect, normal desktop banners wait quietly and spoken voice output pauses automatically.
- **Morning Brief & Evening Review:** Automated daily workflows gather read-only PIM recaps, Mind/Body state, and open Work Board ideas — with zero mail/calendar passwords exposed to the ritual workflow itself — and open a focused check-in inside Principal Chat.
- **`(Bio)-Feedback`:** A cookie-only WebUI snapshot surfaces local Mind and Body check-in state and allows triggering a local check-in on demand without sending private wellness data to external services.
