# Full Interactive E2E Testing (Antigravity GUI + Principal)

Repeatable live test that proves the whole stack from the principal's point of view (**Cumulative Phases 0–10 Live E2E & Regression Gate**). Antigravity-GUI (`agy`, cloud) drives the MCP spine, while the human principal answers on **Signal**, **GNOME Desktop**, and **`:22085/ui`**. Run it before signing off any change that touches the gateway, MCP servers, sandbox manifests, local inference, Work Board, or Dagu.

Offline gates run first (`make all`, `make docs`); this page covers what only a live system can verify.

> [!IMPORTANT]
> **Cumulative regression gate:** always run the whole battery (Parts 0 → 10), not just the area you changed. Ask the principal to start a `lifeos` terminal if none is running (Part 3 needs one), and to be at the phone and desktop for Parts 4–10.

## Test Flow

```mermaid
sequenceDiagram
    autonumber
    actor P as Principal (Desktop + Signal + /ui)
    participant AG as Antigravity GUI (agy)
    participant MCP as MCP spine
    participant GW as Gateway :22085
    participant LO as lifeos terminal
    participant DA as Dagu v2.29.2 :22080

    AG->>MCP: Part 1 - local-tools (list_media_models, extract_document), gateway_health
    AG->>MCP: Part 2 - peers:list_peers + mount isolation + omp-call/agy-call checks
    AG->>LO: Part 3 - send_peer (sync, async, 5 s delayed)
    LO-->>AG: reply packets (outcome woken)
    AG->>GW: Part 4 - principal_inform (+ voice_text) / request_approval / ask_question / callback.token 403
    GW-->>P: GNOME 2-state banner + GTK4 dialog + Signal message / poll / audio
    P-->>GW: tap, reply, swipe-reply, 👍/👎
    GW-->>AG: decision (wait or callback)
    P->>GW: Part 5 - Signal chat, voice note, image, /status, /system upgrade, /close
    GW->>LO: principal-chat (omp --rpc-ui)
    AG->>DA: Part 6 & 9 - Dagu 2.29.2 (7 queues, 18 DAGs) + llm-call / local-media / codex-shim
    P->>GW: Part 9 - Work Items E2E (LOCAL + CLOUD cards: Ideas -> Done + harvest)
    GW->>DA: JIT Dispatcher -> plan/build/verify/ship-serial
    P-->>GW: /board promote|ok|ship + Diff2HtmlUI iframe review
    AG->>GW: Part 10 - Confined local-inference.target + Nanbeige4.3-3B + llm-judge + SSE telemetry
```

## Prerequisites

1. Stack up: `systemctl --user is-active mypai.target mypai-io.target mypai-core.target mypai-workflows.target local-inference.target` all `active`, including `mypai-dagu-local.service`, `mypai-dagu-cron.service`, `local-router.service`, `local-chat-strata.service`, `local-tiny.service`, `local-embedding.service`, `local-stt.service`, and `local-tts.service`; `:22085/ui` shows all inline daemon pills green (`Dagu ↗`, `Inference :21080 ↗`, `Pulse :31337 ↗`, `Syncthing :8384 ↗`).
2. KeePassXC unlocked; `signal-ctl test` green.
3. Antigravity started via the `antigravity` wrapper (`mypai` sandbox), `mcp_config.json` servers connected (`local-tools`, `peers`, `principal`, `workflow`).
4. A terminal `lifeos` (or `omp`) session open; phone with Signal; desktop unlocked.

## Part 0: Offline and Config Baseline

| Check | Command | Expect |
| :--- | :--- | :--- |
| Unit + bridge + typecheck | `make all` | green |
| Docs | `make docs` | strict build, 0 warnings |
| Sandbox & confinement tests | `pytest tests/unit/test_sandbox_ctl.py tests/unit/test_sandbox_confinement.py tests/unit/test_local_router.py` | green |
| Dagu DAGs | `dagu validate workflows/dagu/dags/*.yaml` | all 18 valid |
| LifeOS overlay | `bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check` and `lifeos-overlay.ts --privacy-scan` | `issues=0`, `0 hits` |
| Shell | `shellcheck bin/*` | clean |

## Part 1: MCP Spine & `xberg` Extraction from Antigravity

Ask the Antigravity agent to run, and report raw results:

1. `local-tools:list_media_models` returns the router models including `qwen3.8-flash-next`, `nanbeige4.3-3b`, `qwen3-embedding`, `whisper-1`, and `kokoro` (6 tools total in `local-tools-mcp`).
2. `local-tools:extract_document` extracts clean text/metadata from a local PDF, Office, or HTML sample under `~/agent-shared/` without cloud calls.
3. `principal:principal_gateway_health` returns `ok: true`, `db: true`, `sse_connected: true`.
4. `workflow:dagu_read {"target": "dags"}` lists all 18 canonical DAGs (10 scheduled/on-demand including `daily-digest`, `multimodal-ingest`, and the five `lifeos-*`, plus the 8 Work Board stage DAGs); scheduled runs show `succeeded`.
5. `peers:peers_policy` shows `role="admin"` (`can_talk_to_lifeos: true`, `can_manage_gateway_sessions: true`, `can_signal_external: true`).

## Part 2: Mesh Visibility, Unified CLIs & Mount Isolation

1. `peers:list_peers` shows the `antigravity-bridge` caller, the terminal `lifeos`, `session:principal-chat` (state `idle`), and any running Dagu step with `actable: false`. (`peer-controller` is stateless one-shot and does **not** appear as a persistent `session:peer-controller` entry.)
2. **`omp-call` / `agy-call` & `--cloud --lifeos` rejection:**

   - `omp-call --cloud --lifeos -p "test"` fails closed immediately with a clear error (never mounts `lifeos` on a cloud backend).
   - `omp-call --local --ephemeral`, `omp-call --local --lifeos --ephemeral`, and `agy-call --ephemeral` run cleanly with `MYPAI_PRINCIPAL_ROUTING=0`, `MYPAI_CALLER_{SOURCE,TYPE,LLM}` exported, and zero MCP recursion.

3. **`~/agent-private/lifeos` mount isolation:**

   - `antigravity` (`antigravity-gui`), `agy-call` (`headless-agy`), and `mypai-dagu` (`plan-cloud` / `build-cloud` / `verify-cloud`) **cannot** see `~/agent-private/lifeos` (absent / unmounted).
   - `lifeos` (`local-lifeos`), `mypai-dagu-local`, and `mypai-dagu-cron` **can** see `~/agent-private/lifeos` (present and readable).

## Part 3: Antigravity ↔ Terminal `lifeos` Messaging

Three sub-tests, each must report `outcome: "woken"` or an equivalent delivered state:

1. **Sync:** Antigravity `send_peer` asks `lifeos` to answer `OK <id>`; reply arrives in `read_inbox`.
2. **Async:** same, but Antigravity continues other work and polls `read_inbox` later.
3. **5 s delayed, peer-initiated:** `lifeos` is asked to message Antigravity after 5 s; the packet appears in the Antigravity turn.

## Part 4: Principal Informs, Approvals, Questions, TTS & `callback.token` Boundary

1. **Inform & GNOME two-state banner:** `principal_inform` (with `fields` / `<details>` spoiler) appears on Desktop and Signal; Signal keeps the abstract above the "Weiterlesen" fold and detail inside `||spoiler||`; GNOME Shell 51.1 renders a clean `<= 40`-char plain title (Adwaita icon, no giant color emoji), a `<= 60`-char 1-line collapsed punchline, and `• `-delimited expanded details (`<= 360` chars).
2. **Gateway-native TTS (`voice_text`):** `principal_inform` (or `principal-inform --voice-text "..."`) synthesizes DE/EN audio (`opus`/`mp3` via `:21080/v1/audio/speech`, `X-Client-Id: mypai`, `kokoro-onnx`) and sends a playable audio note on Signal.
3. **Normal approval (`wait`):** `principal_request_approval` → approve on Desktop; Signal shows `🟢` outcome; the tool returns `approved`.
4. **Signal approval paths:** approve once via `👍`, once via swipe-reply `y`, once via `/approve <n>`; deny once via `👎` and via `/deny`. Each resolves exactly once (single winner) and closes the other channel.
5. **HIGH-RISK:** `risk=high` → shows `🔴 High risk`, CC'd to both channels; bare `y` is **not** accepted.
6. **Park/Later:** tap `Later` (Desktop) or send `/park`; the approval moves to `parked` and returns when the desktop is active or on `/unpark`.
7. **Question:** `principal_ask_question` with 2+ options (single and `allow_multiple`) and one free-text; verify Desktop dialog/inline and Signal poll, `👍`/`👎` finalization, and the returned answer.
8. **Async + callback:** `mode=async` approval returns immediately; the later decision is delivered via `callback_url`.
9. **DND:** `/dnd` → informs are queued; leaving DND flushes them cleanly.
10. **`callback.token` 403 boundary check:** Sending `POST /v1/approvals/<id>/resolve`, `POST /v1/asks/<id>/answer`, `POST /v1/presence/desktop`, or `POST /v1/desktop/dismissed` using the general `PRINCIPAL_GATEWAY_TOKEN` returns **HTTP `403`** (`Bridge callback route requires desktop-bridge token`), while `$XDG_RUNTIME_DIR/mypai/desktop-bridge/callback.token` succeeds on callback routes and is rejected (`403`) on normal `/v1/*` routes (except `POST /v1/park`).

## Part 5: Principal Chat, Multimodal & `/system upgrade`

1. Send a short text from Signal; expect a silent read receipt and native typing indicator after the 5 s delay, then a direct final reply, with the cold-wake from `idle` visible in `/v1/sessions`.
2. While generating, send another message (reacts `👀` and steers via RPC `steer`); send `/queue <text>` (follow-up) and `/abort`.
3. Send a **voice note**: `🎵` reaction, Whisper `:21080/v1/audio/transcriptions` transcript, then a normal reply.
4. Send an **image + caption**: inline `ImageContent`, gateway adds `👀` and silently removes it on completion, reply reads the image content.
5. Drop a file into `~/device/inbox` (Syncthing); a gateway notice appears (4 s debounce).
6. `/status` replies deterministically (0 LLM, ~1–2 s) incl. 4-bucket ribbon, mesh peers, and chat state; `/workflow list` shows the 7-queue-grouped DAGs.
7. `/system upgrade mypai` (from Signal or via `POST /v1/system/upgrade` with `X-MyPAI-Peers-Role: admin`): runs host preflight + SHA-256 `preflight_digest`, triggers `HIGH-RISK` (`cc_both`) approval, and on approval runs detached `systemd-run --user` upgrade + completion notify.
8. `/close`: immediate `⏳`, then `💤 Closed LifeOS session.`, a stored summary row (`has_vec=true`), and the session returns to `idle` (`0 MiB`).
9. Trigger an `ask`/`formDialog` from the chat (multi-question); the Desktop GTK4/Libadwaita dialog round-trips via `form_bridge.py`.

## Part 6: Scheduled & On-Demand Dagu Workflows

1. Run `multimodal-ingest` via `workflow:dagu_execute` (`start`) against a sample document/audio under `~/agent-shared/` (`local-media extract|transcribe` → `llm-call --local` → `workflow-inform`) and confirm `succeeded` with clickable `http://127.0.0.1:22080/dagu/...` link and `peers:list_peers` showing the active step as `actable: false` while running.
2. Verify `daily-digest` and `lifeos-*` crons execute on their assigned queues (`cron-local` on `mypai-dagu-cron` vs `exec-local` on `mypai-dagu-local`) without cron starvation behind heavy local LLM runs.

## Part 7: Peer Controller and Routing

1. `peer-controller` (stateless one-shot `omp-call --local --lifeos --ephemeral`, `timeout_seconds: 30`) returns strict JSON verdicts: auto-approve, rule-backed `ask` (`cited_rule` + `answer`), `escalate_high_risk`.
2. `HIGH-RISK` bypasses the controller and goes straight to the principal.
3. Controller unavailable → 30 s fail-safe escalates to the principal.

## Part 8: Services and Resume Resilience

1. `systemctl --user restart mypai.target` → all MyPAI units `active` (`systemctl --user list-units "mypai*" syncthing.service`) in the expected order; Signal SSE reconnects (`Last-Event-ID` resume).
2. After host suspend/resume: `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`, gateway, and Strata recover; verify `*-secrets.service` (`RemainAfterExit=yes`) and v2 restart backoff prevent post-resume dependency/start-limit failures (see [Services](services.md#suspend-resume-resilience)).

## Part 9: Phase 9 E2E Battery (Dagu 2.29.2, Wrappers, Telemetry & Work Items)

### 9A. Dagu `2.29.2`, Two Local Workers & 18 DAGs

1. Verify `dagu version` reports **`2.29.2`**, `experimental_connections: false` is active in `~/.config/dagu/config.yaml`, and both `mypai-dagu-local` (`tier=exec`, `max-active-runs=1`) and `mypai-dagu-cron` (`tier=cron`, `max-active-runs=2`) are connected over `127.0.0.1:50055`.
2. Call `workflow:dagu_read {"target": "dags"}` and confirm all **18 canonical DAGs** are registered across the **7 queues** (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`) with zero legacy `local`, `cloud`, or `hybrid-coding` entries.

### 9B. Unified Wrappers, `X-Client-Id` Attribution & Turn Telemetry Call-Tree

1. Run `llm-call --local --role chat --json "Reply OK"`, `llm-call --cloud --json "Reply OK"`, and `local-media extract <sample>` (plus `local-media transcribe`/`speak` on a short clip), verifying structured JSON output and non-blocking `CL-<uuidv7>` turn emission.
2. Verify `codex-shim`: run `bun ~/.claude/LIFEOS/REVIEW/Review.ts weekly --dry-run` (zero `error:` field) and trigger `weekly-review` via Dagu (`codex exec` routed to isolated fail-local `omp -p` with `~/.codex/auth.json`).
3. Trigger `multimodal-ingest` and inspect `GET http://127.0.0.1:21080/v1/usage`: confirm explicit `X-Client-Id` attribution across `omp`, `lifeos`, `mypai`, `dagu`, and `pulse` (zero unexpected `"unknown"` callers).
4. Query `GET /v1/telemetry/turns` and open `:22085/ui` → **`Sessions`**: verify the `One-Offs` filter pill and `Call Tree` view group nested `CL-<uuidv7>` turns by `parent_call_id`.

### 9C. Principal Work Items E2E Walkthrough (`LOCAL` + `CLOUD`)

Use two disposable git repositories under `scratch/` (e.g., `scratch/e2e-board-local` inside a `mypai-dagu-local`-accessible path or `$LIFEOS_CWD` test target, and `scratch/e2e-board-cloud` under `~/agent-shared/code/mypai/scratch/`):

1. **Dirty-repo guardrail:** Leave an uncommitted file in a disposable target repo and verify `board-stage ship` fails closed without corrupting the working tree; clean the repo before proceeding.
2. **Batched LifeOS `Ideas` non-spam policy:** Create a normal-priority (`priority=100`) `source="lifeos"`, `lane="LOCAL"` card in `ideas` and confirm **no** immediate Signal ping fires (while `board-stage list-ideas --lane LOCAL` includes it for `daily-digest`); create a `priority=200` `source="lifeos"` card and confirm a single interactive 👍/👎 `inform` fires.
3. **`LOCAL` card full lifecycle (`Ideas → Backlog → Plan → Build → Verify → Review → Ship → Done`):**

   - Create a `LOCAL` card targeting the disposable local repo (`POST /v1/board/cards` or `+ New Card` in `:22085/ui`).
   - Promote (`POST .../promote` or `/board promote WK-xxxx`), let `plan-local` → `build-local` → `verify-local` execute via JIT `BoardDispatcher` on `exec-local` (`plan_approved=TRUE` for `risk_level="low"`, or `/board ok WK-xxxx` for `high`).
   - Verify artifacts exist strictly under `$LIFEOS_CWD/WORK/<card_id>/` (and **not** under `~/.local/state/mypai/work/`), including `plans/<plan_id>.json` and `evidence/1/{goal-evidence.{json,md},test-evidence.{json,md},changes.patch,diff.html}`.
   - Open the card in `:22085/ui` **`Work Items`**, inspect **Goal Evidence** and **Test Evidence**, expand **Source Diff**, and confirm `diff.html` loads cleanly inside the sandboxed `<iframe sandbox="allow-scripts">` (opaque origin).
   - Approve ship via Signal `/board ship WK-xxxx` (or 👍 on the `Review` interactive `inform`), confirm `ship-serial` runs on `mypai-dagu-cron`, merges the commit cleanly, removes `worktree/`, and marks the card `done`.

4. **`CLOUD` card full lifecycle:** Repeat with a `CLOUD` card targeting `scratch/e2e-board-cloud`, verifying artifacts live under `$XDG_STATE_HOME/mypai/work/<card_id>/`, stages dispatch across `plan-cloud` → `build-cloud` → `verify-cloud` → `ship-serial`, and `done` merges cleanly.
5. **Nightly signal harvesting:** Trigger `lifeos-memory-consolidation` (or run `lifeos-signal-harvest --dry-run` on `mypai-dagu-local`) and verify `$LIFEOS_CWD/MEMORY/HARVEST/YYYY-MM-DD.md` is written from non-ephemeral 24h Gateway events/`done` cards (excluding `principal_turn_telemetry` noise) and proposes at most 3 deduplicated `LOCAL` `Ideas`.

## Part 10: Phase 10 E2E Battery (4-Manifest Confinement, Confined Inference, `Nanbeige4.3-3B` & 7-Tab Telemetry)

1. **4-manifest confinement & `syncthing` `persistent_home`:** Run `sandbox-ctl render <manifest>` for all 4 manifests (`mypai`, `signal`, `syncthing`, `local-inference`), verify zero real-`$HOME` config/state bind mounts (`syncthing` uses `~/.local/sandbox/syncthing/.config/syncthing` and `.local/state/syncthing`), verify `ROCR_VISIBLE_DEVICES=""` / `HIP_VISIBLE_DEVICES=""` keep `local-tiny` and `local-stt` at `0 MiB` dGPU VRAM, and confirm zero `submodules/agents-shared` references remain.
2. **Strata `v0.2.33` + S3 sleep hook:** Verify `strata --version` (`0.2.33`, `4f07a6b18`), `strata-sleep-hook status` green, `GET /v1/inference-host` returns pure-`sysfs` dGPU + iGPU VRAM/temps and S3 hook metadata, and host suspend/resume reclaims Strata VRAM cleanly via `/run/user/<uid>/local-inference/strata-reclaimed`.
3. **iGPU `Nanbeige4.3-3B` (`:20081`) & `bin/llm-judge`:** Run `llm-judge --criterion "Reply is valid JSON" --input '{"ok":true}'`, verify deterministic `{verdict, confidence, reason, details}` output via `nanbeige4.3-3b` without touching dGPU Strata `:20080`.
4. **DE/EN Voice routing (`whisper-server` + `kokoro-onnx`):** Transcribe short DE and EN clips via `:21080/v1/audio/transcriptions` (`Vulkan0` `whisper-server`) and synthesize DE (`df_victoria`) and EN (`af_heart`) `wav`/`mp3`/`opus` via `:21080/v1/audio/speech`.
5. **Zero-polling SSE & Phase 9/10 UI polish:** Open `:21080/ui` (verify default `Off (Manual)` and live in-place Chart.js update on `/v1/events`), open `:22085/ui` (`Processes` `All | MyPAI | Inference` and `Inference` tab with `include_host=1` active-tab guard, `#badge-board` active+awaiting count, `Review` button on board-gate Information cards, `/ui#triage` deep link from GNOME Status Pad `Unpark / Review`, and automatic SSE reconnect / `visibilitychange` resync).
6. **`/system upgrade local-inference` & `all`:** Trigger `/system upgrade local-inference` (or `all`) via Gateway (`X-MyPAI-Peers-Role: admin`), approve `HIGH-RISK`, and verify detached `sandbox-ctl scriptcopy` → `install` → restart completes cleanly.

## Recording Results

Capture timings and anomalies in the PR/commit message, not in a new handoff document. Reference timings (cold wake ~12.7 s Turn 1, warm text turns ~3–5 s, image turn ~17 s, `/status` ~1.2 s) are baselines; flag regressions greater than 2x. Add a new check here whenever a live bug is found.
