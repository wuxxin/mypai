# Full Interactive E2E Testing (Antigravity GUI + Principal)

Repeatable live test that proves the whole stack from the principal's point of view. Antigravity-GUI (`agy`, cloud) drives the MCP spine, while the human principal answers on **Signal** and **GNOME Desktop**. Run it before signing off any change that touches the gateway, MCP servers, sandbox manifests, or Dagu.

Offline gates run first (`make all`, `make docs`); this page covers what only a live system can verify.

> [!IMPORTANT]
> **Cumulative regression gate:** always run the whole battery (Parts 0 → 7), not just the area you changed. Ask the principal to start a `lifeos` terminal if none is running (Part 3 needs one), and to be at the phone and desktop for Parts 4–6.

## Test Flow

```mermaid
sequenceDiagram
    autonumber
    actor P as Principal (Desktop + Signal)
    participant AG as Antigravity GUI (agy)
    participant MCP as MCP spine
    participant GW as Gateway :22085
    participant LO as lifeos terminal
    participant DA as Dagu :22080

    AG->>MCP: Part 1 - local-tools:list_media_models, principal_gateway_health
    AG->>MCP: Part 2 - peers:list_peers
    AG->>LO: Part 3 - send_peer (sync, async, 5 s delayed)
    LO-->>AG: reply packets (outcome woken)
    AG->>GW: Part 4 - principal_notify / ask_approval / ask_question
    GW-->>P: Desktop dialog + Signal message / poll
    P-->>GW: tap, reply, swipe-reply, 👍/👎
    GW-->>AG: decision (wait or callback)
    P->>GW: Part 5 - Signal chat, voice note, image, /status, /close
    GW->>LO: principal-chat (omp --rpc-ui)
    AG->>DA: Part 6 - dagu_execute hybrid DAG
    DA->>GW: approval gate (dagu:// callback)
    P-->>GW: approve
    DA-->>AG: run succeeded
```

## Prerequisites

1. Stack up: `systemctl --user is-active mypai.target mypai-io.target mypai-core.target mypai-workflows.target` all `active`; `:22085/ui` shows all 5 daemons green (Gateway, Router, Dagu, Pulse, Syncthing).
2. KeePassXC unlocked; `signal-ctl test` green.
3. Antigravity started via the `antigravity` wrapper (`mypai` sandbox), `mcp_config.json` servers connected (`local-tools`, `peers`, `principal`, `workflow`).
4. A terminal `lifeos` (or `omp`) session open; phone with Signal; desktop unlocked.

## Part 0: Offline and Config Baseline

| Check | Command | Expect |
| :--- | :--- | :--- |
| Unit + bridge + typecheck | `make all` | green |
| Docs | `make docs` | strict build, 0 warnings |
| Sandbox tests | `pytest submodules/agents-shared/tests/test_sandbox_ctl.py` | green |
| Dagu DAGs | `dagu validate workflows/dagu/dags/*.yaml` | all valid |
| LifeOS overlay | `bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check` and `lifeos-overlay.ts --privacy-scan` | `issues=0`, `0 hits` |
| Shell | `shellcheck bin/*` | clean |

## Part 1: MCP Spine from Antigravity

Ask the Antigravity agent to run, and report raw results:

1. `local-tools:list_media_models` returns the router models (15 at last check).
2. `principal:principal_gateway_health` returns `ok: true`, `db: true`, `sse_connected: true`.
3. `workflow:dagu_read {"target": "dags"}` lists all 8 DAGs (`daily-digest`, `hybrid-coding`, `multimodal-ingest`, and the five `lifeos-*`); the scheduled ones `succeeded`.
4. `peers:peers_policy` shows `role="admin"` (`can_talk_to_lifeos: true`, `can_manage_gateway_sessions: true`, `can_signal_external: true`).

## Part 2: Mesh Visibility

`peers:list_peers` must show the `antigravity-bridge` caller, the terminal `lifeos`, gateway sessions (`session:principal-chat`, `session:peer-controller`, state `idle`), and any running Dagu step with `actable: false`.

## Part 3: Antigravity ↔ Terminal `lifeos` Messaging

Three sub-tests, each must report `outcome: "woken"` or an equivalent delivered state:

1. **Sync:** Antigravity `send_peer` asks `lifeos` to answer `OK <id>`; reply arrives in `read_inbox`.
2. **Async:** same, but Antigravity continues other work and polls `read_inbox` later.
3. **5 s delayed, peer-initiated:** `lifeos` is asked to message Antigravity after 5 s; the packet appears in the Antigravity turn.

## Part 4: Principal Approvals and Questions (Desktop and Signal)

1. **Notify:** `principal_notify` (`mode=structured`, with a `spoiler`) appears on Desktop and Signal; the Signal text keeps the abstract above the "Weiterlesen" fold and the detail inside `||spoiler||`.
2. **Normal approval (`wait`):** `principal_ask_approval` → approve on Desktop; Signal shows `🟢` outcome; the tool returns `approved`.
3. **Signal approval paths:** approve once via `👍`, once via swipe-reply `y`, once via `/approve <n>`; deny once via `👎` and via `/deny`. Each resolves exactly once (single winner) and closes the other channel.
4. **HIGH-RISK:** `risk=high` → shows `🔴 High risk`, CC'd to both channels; bare `y` is **not** accepted.
5. **Park/Later:** tap `Later` (Desktop) or send `/park`; the approval moves to `parked` and returns when the desktop is active or on `/unpark`.
6. **Question:** `principal_ask_question` with 2+ options (single and `allow_multiple`) and one free-text; verify Desktop dialog/inline and Signal poll, `👍`/`👎` finalization, and the returned answer.
7. **Async + callback:** `mode=async` approval returns immediately; the later decision is delivered via `callback_url`.
8. **DND:** `/dnd` → notifications are deferred; leaving DND sends the digest.

## Part 5: Principal Chat (Signal → `principal-chat`)

1. Send a short text from Signal; expect a silent read receipt and native typing indicator after the 5 s delay, then a direct final reply, with the cold-wake from `idle` visible in `/v1/sessions`.
2. While generating, send another message (reacts `👀` and steers via RPC `steer`); send `/queue <text>` (follow-up) and `/abort`.
3. Send a **voice note**: `🎵` reaction, Whisper `:21080/v1/audio/transcriptions` transcript, then a normal reply.
4. Send an **image + caption**: inline `ImageContent`, reply reads the image content.
5. Drop a file into `~/device/inbox` (Syncthing); a gateway notice appears (4 s debounce).
6. `/status` replies deterministically (0 LLM, ~1–2 s) incl. mesh peers and chat state; `/workflow list` shows the queue-grouped DAGs.
7. `/close`: immediate `⏳`, then `💤 Closed LifeOS session.`, a stored summary row (`has_vec=true`), and the session returns to `idle` (`0 MiB`).
8. Trigger an `ask`/`formDialog` from the chat (multi-question); the Desktop GTK4/Libadwaita dialog round-trips via `form_bridge.py`.

## Part 6: Hybrid Dagu Workflow

Run `hybrid-coding` via `workflow:dagu_execute` (`start`, `wait:false`):

1. `scout_spec` → `scout_spec_local` (`mypai-dagu-local`, `omp-call --local --workflow`, local Strata) → 2. `request_approval` (`workflow-approval` + native `approval:` gate on Desktop and Signal, `dagu://` callback) → 3. `implement_agy` (`mypai-dagu`, `agy-call --workflow`, inherits `DBUS_SESSION_BUS_ADDRESS` from `env_passthrough`, no `lifeos` mount, no `peers`/`workflow`/`principal` MCP connect hang) → 4. `review_and_verify` → `review_and_verify_local` (`mypai-dagu-local`, `omp-call --local --workflow`, local).

Expect the run `succeeded`, Dagu link in Signal clickable (`http://127.0.0.1:22080/...`), and `peers:list_peers` showing the running step as `actable: false` while it ran.

## Part 7: Peer Controller and Routing

1. `peer-controller` (`turn_timeout_seconds: 30`, `peer` role) returns strict JSON verdicts: auto-approve, rule-backed `ask` (`cited_rule` + `answer`), `escalate_high_risk`.
2. `HIGH-RISK` bypasses the controller and goes straight to the principal.
3. Controller unavailable → 30 s fail-safe escalates to the principal.

## Part 8: Services and Resume Resilience

1. `systemctl --user restart mypai.target` → all MyPAI units `active` (`systemctl --user list-units "mypai*" syncthing.service`) in the expected order; Signal SSE reconnects (`Last-Event-ID` resume).
2. After host suspend/resume: `mypai-dagu`, gateway, and Strata recover; verify `*-secrets.service` (`RemainAfterExit=yes`) and v2 restart backoff prevent post-resume dependency/start-limit failures (see [Services](services.md#suspend-resume-resilience)).

## Recording Results

Capture timings and anomalies in the PR/commit message, not in a new handoff document. Reference timings (cold wake ~12.7 s Turn 1, warm text turns ~3–5 s, image turn ~17 s, `/status` ~1.2 s) are baselines; flag regressions greater than 2x. Add a new check here whenever a live bug is found.
