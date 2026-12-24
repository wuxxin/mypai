# Full Interactive E2E Testing (Antigravity GUI + Principal)

Repeatable live test that proves the whole stack from the principal's point of view (**Cumulative Phases 0–18 Live E2E & Regression Gate**). Antigravity-GUI (`agy`, cloud) drives the MCP spine, while the human principal answers on **Signal**, **GNOME Desktop**, and **`:22085/ui`**. Run it before signing off any change that touches the gateway, MCP servers, sandbox manifests, local inference, Work Board, or Dagu.

Offline gates run first (`make all`, `make docs`); this page covers what only a live system can verify.

> **Important — Cumulative regression gate:** always run the whole battery (Parts 0 → 18), not just the area you changed. Ask the principal to start a `lifeos` terminal if none is running (Part 3 needs one), and to be at the phone and desktop for Parts 4–18.

## Test Flow

```mermaid
sequenceDiagram
    autonumber
    actor P as Principal (Desktop + Signal + /ui)
    participant AG as Antigravity GUI (agy)
    participant MCP as MCP spine
    participant GW as Gateway :22085
    participant LO as lifeos terminal
    participant DA as Dagu v2.31.1 :22080

    AG->>MCP: Part 1 - local-tools (list_media_models, extract_document), gateway_health
    AG->>MCP: Part 2 - peers:list_peers + mount isolation + omp-call/agy-call checks
    AG->>LO: Part 3 - send_peer (sync, async, 5 s delayed)
    LO-->>AG: reply packets (outcome woken)
    AG->>GW: Part 4 - principal_inform (+ voice_text) / request_approval / ask_question / callback.token 403
    GW-->>P: GNOME 2-state banner + mypai-attention + Signal message / poll / audio
    P-->>GW: tap, reply, swipe-reply, 👍/👎
    GW-->>AG: decision (wait or callback)
    P->>GW: Part 5 - Signal chat, voice note, image, /status, /system upgrade, /close
    GW->>LO: principal-chat (omp --rpc-ui)
    AG->>DA: Part 6 & 9 - Dagu 2.31.1 (7 queues, 21 DAGs) + llm-call / local-media / codex-shim
    P->>GW: Part 9 - Work Items E2E (private_required + non_private cards + harvest)
    GW->>DA: JIT Dispatcher -> plan/build/verify/ship-serial
    P-->>GW: /board promote|ok|ship + Diff2HtmlUI iframe review
    AG->>GW: Part 10–14 - Confined inference, Attention, Validity Gate, PIM, Voice WS, Live Trace & AUR mypai-git
    P->>GW: Part 15–18 - Persona isolation, HTTP hooks, agy Stop telemetry, DecisionEngine, redesigned UI, SNI tray & dictation
```

## Prerequisites

1. Stack up: `systemctl --user is-active mypai.target mypai-io.target mypai-core.target mypai-workflows.target local-inference.target` all `active`, including `mypai-dagu-local.service`, `mypai-dagu-cron.service`, `local-router.service`, `local-chat-strata.service`, `local-tiny.service`, `local-embedding.service`, `local-fim.service`, `local-stt.service`, and `local-tts.service`; `:22085/ui` shows all inline daemon pills green (`Dagu ↗`, `Inference :21080 ↗`, `Pulse :31337 ↗`, `Syncthing :8384 ↗`).
2. KeePassXC unlocked; `signal-ctl test` green.
3. Antigravity started via the `antigravity` wrapper (`mypai` sandbox), `mcp_config.json` servers connected (`local-tools`, `peers`, `principal`, `workflow`).
4. A terminal `lifeos` (or `omp`) session open; phone with Signal; desktop unlocked.

## Part 0: Offline and Config Baseline

| Check | Command | Expect |
| :--- | :--- | :--- |
| Unit + bridge + typecheck | `make all` | green |
| Docs | `make docs` | strict build, 0 warnings |
| Sandbox & confinement tests | `pytest tests/unit/test_sandbox_ctl.py tests/unit/test_sandbox_confinement.py tests/unit/test_local_router.py` | green |
| Dagu DAGs | `dagu validate workflows/dagu/dags/*.yaml` | all 21 valid |
| LifeOS overlay | `bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check` and `lifeos-overlay.ts --privacy-scan` | `issues=0`, `0 hits` |
| Shell | `shellcheck bin/*` | clean |

## Part 1: MCP Spine & `xberg` Extraction from Antigravity

Ask the Antigravity agent to run, and report raw results:

1. `local-tools:list_media_models` returns the router models including `qwen3.8-flash-next`, `nanbeige4.3-3b`, `qwen3-embedding`, `whisper-1`, and `kokoro` (6 tools total in `local-tools-mcp`).
2. `local-tools:extract_document` extracts clean text/metadata from a local PDF, Office, or HTML sample under `~/agent-shared/` without cloud calls.
3. `principal:principal_gateway_health` returns `ok: true`, `db: true`, `sse_connected: true`.
4. `workflow:dagu_read {"target": "dags"}` lists all 21 canonical DAGs (13 scheduled/on-demand/HITL including `daily-digest`, `multimodal-ingest`, `pim-sync-local`, `hitl-smoke`, and the six `lifeos-*`, plus the 8 Work Board stage DAGs); scheduled runs show `succeeded`.
5. `peers:peers_policy` shows `role="admin"` (`can_talk_to_lifeos: true`, `can_manage_gateway_sessions: true`, `can_signal_external: true`).

## Part 2: Mesh Visibility, Unified CLIs & Mount Isolation

1. `peers:list_peers` shows the `antigravity-bridge` caller, the terminal `lifeos`, and `session:principal-chat` / `session:lifeos-ops` (state `idle`). *(Phase 17 deleted `dagu:*`, `spawn_peer`, and `run_once` from `peers-mcp`; inspect Dagu runs via `workflow:dagu_read`.)*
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

1. **Inform & GNOME two-state banner:** `principal_inform` (with `fields` / `<details>` spoiler) appears on Desktop and Signal; Signal keeps the abstract above the "Weiterlesen" fold and detail inside `||spoiler||`; GNOME Shell 51.1 renders a clean `<= 40`-char plain title (Freedesktop symbolic icon, no color-circle emojis), a `<= 60`-char 1-line collapsed punchline, and `• `-delimited expanded details (`<= 360` chars).
2. **Gateway-native TTS (`voice_text`):** `principal_inform` (or `principal-inform --voice-text "..."`) synthesizes DE/EN audio (`opus`/`mp3` via `:21080/v1/audio/speech`, `X-Client-Id: mypai`, `kokoro-onnx`) and sends a playable audio note on Signal.
3. **Normal approval (`wait`):** `principal_request_approval` → approve on Desktop; Signal shows `🟢` outcome; the tool returns `approved`.
4. **Signal approval paths:** approve once via `👍`, once via swipe-reply `y`, once via `/approve <n>`; deny once via `👎` and via `/deny`. Each resolves exactly once (single winner) and closes the other channel.
5. **HIGH-RISK:** `risk=high` → enforces `urgency="urgent"`, shows `🔴 High risk` on Signal and `[HIGH]` with `dialog-error-symbolic` on GNOME, CC'd to both channels (`cc_both`); bare `y` is **not** accepted.
6. **Unified Attention Queue & single-TTL lifecycle:** Open requests remain strictly in `status="pending"` (no `POST /v1/unpark` → `404`) and appear in `GET /v1/attention` sorted by `(urgency_rank DESC, created_at ASC)` until resolved or TTL-expired (fail-closed on approvals).
7. **Question:** `principal_ask_question` with 2+ options (single and `allow_multiple`) and one free-text; verify Desktop dialog/inline and Signal poll, `👍`/`👎` finalization, and the returned answer.
8. **Async + callback:** `mode=async` approval returns immediately; the later decision is delivered via `callback_url`.
9. **DND:** `/dnd` → `normal` informs queue quietly in Attention Queue / `News` without interrupting or auto-flushing on DND exit.
10. **`callback.token` 403 boundary check:** Sending `POST /v1/approvals/<id>/resolve`, `POST /v1/asks/<id>/answer`, `POST /v1/presence/desktop`, `POST /v1/presence/mobile`, or `POST /v1/desktop/dismissed` using the general `PRINCIPAL_GATEWAY_TOKEN` returns **HTTP `403`** (`Bridge callback route requires desktop-bridge token`), while `$XDG_RUNTIME_DIR/mypai/desktop-bridge/callback.token` succeeds on callback routes and is rejected (`403`) on normal `/v1/*` routes.

## Part 5: Principal Chat, Multimodal & `/system upgrade`

1. Send a short text from Signal; expect a silent read receipt and native typing indicator after the 5 s delay, then a direct final reply, with the cold-wake from `idle` visible in `/v1/sessions`. Verify standard single-turn local chat completes cleanly with **no tool churn, no unneeded retries, and no redundant LLM calls** (single model request delta on `:21080/v1/usage` and clean turn telemetry).
2. While generating, send another message (reacts `👀` and steers via RPC `steer`); send `/queue <text>` (follow-up) and `/abort`.
3. Send a **voice note**: `🎵` reaction, Whisper `:21080/v1/audio/transcriptions` transcript, then a normal reply.
4. Send an **image + caption**: inline `ImageContent`, gateway adds `👀` and silently removes it on completion, reply reads the image content.
5. Drop a file into `~/device/inbox` (Syncthing); a gateway notice appears (4 s debounce).
6. `/status` replies deterministically (0 LLM, ~1–2 s) incl. 4-bucket ribbon, mesh peers, and chat state; `/workflow list` shows the 7-queue-grouped DAGs.
7. `/system upgrade mypai` (from Signal or via `POST /v1/system/upgrade` with `X-MyPAI-Peers-Role: admin`): runs host preflight + SHA-256 `preflight_digest`, triggers `HIGH-RISK` (`cc_both`) approval, and on approval runs detached `systemd-run --user` upgrade + completion notify.
8. `/close`: immediate `⏳`, then `💤 Closed LifeOS session.`, a stored summary row (`has_vec=true`), and the session returns to `idle` (`0 MiB`).
9. Trigger an `ask`/`formDialog` from the chat (multi-question); the Desktop GTK4/Libadwaita dialog round-trips via `form_bridge.py`.

## Part 6: Scheduled & On-Demand Dagu Workflows

1. Run `multimodal-ingest` via `workflow:dagu_execute` (`start`) against a sample document/audio under `~/agent-shared/` (`local-media extract|transcribe` → `llm-call --local` → `principal-inform --from-dagu`) and confirm `succeeded` with clickable `http://127.0.0.1:22080/dagu/...` link and live visibility via `workflow:dagu_watch`.
2. Verify `daily-digest` and `lifeos-*` crons execute on their assigned queues (`cron-local` on `mypai-dagu-cron` vs `exec-local` on `mypai-dagu-local`) without cron starvation behind heavy local LLM runs.

## Part 7: Peer Controller and Routing

1. `DecisionEngine` `policy-judge` (stateless one-shot `omp-call --local --lifeos --ephemeral`, `timeout_seconds: 30`) returns strict JSON verdicts: `approve`, rule-backed `ask` (`cited_rule` + `answer`), `escalate_human`, `escalate_high_risk`.
2. `HIGH-RISK` bypasses the controller and goes straight to the principal.
3. Controller unavailable → 30 s fail-safe escalates to the principal.

## Part 8: Services and Resume Resilience

1. `systemctl --user restart mypai.target` → all MyPAI units `active` (`systemctl --user list-units "mypai*" syncthing.service`) in the expected order; Signal SSE reconnects (`Last-Event-ID` resume).
2. After host suspend/resume: `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`, gateway, and Strata recover; verify `*-secrets.service` (`RemainAfterExit=yes`) and v2 restart backoff prevent post-resume dependency/start-limit failures (see [Services](services.md#suspend-resume-resilience)).

## Part 9: Phase 9 E2E Battery (Dagu `2.31.1`, Wrappers, Telemetry & Work Items)

### 9A. Dagu `2.31.1`, Two Local Workers & 21 DAGs

1. Verify `dagu version` reports **`2.31.1`**, `experimental_connections: false` is active in `~/.config/dagu/config.yaml`, and both `mypai-dagu-local` (`tier=exec`, `max-active-runs=1`) and `mypai-dagu-cron` (`tier=cron`, `max-active-runs=2`) are connected over `127.0.0.1:50055`.
2. Call `workflow:dagu_read {"target": "dags"}` and confirm all **21 canonical DAGs** are registered across the **7 queues** (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`) with zero legacy `local` or `cloud` single-lane queue entries.

### 9B. Unified Wrappers, `X-Client-Id` Attribution & Turn Telemetry Call-Tree

1. Run `llm-call --local --role chat --json "Reply OK"`, `llm-call --cloud --json "Reply OK"`, and `local-media extract <sample>` (plus `local-media transcribe`/`speak` on a short clip), verifying structured JSON output and non-blocking `CL-<uuidv7>` turn emission.
2. Verify `codex-shim`: run `bun ~/.claude/LIFEOS/REVIEW/Review.ts weekly --dry-run` (zero `error:` field) and trigger `weekly-review` via Dagu (`codex exec` routed to isolated fail-local `omp -p` with `~/.codex/auth.json`).
3. Trigger `multimodal-ingest` and inspect `GET http://127.0.0.1:21080/v1/usage`: confirm explicit `X-Client-Id` attribution across `omp`, `lifeos`, `mypai`, `dagu`, and `pulse` (zero unexpected `"unknown"` callers).
4. Query `GET /v1/telemetry/turns` and open `:22085/ui` → **`Sessions`**: verify the `One-Offs` filter pill and `Call Tree` view group nested `CL-<uuidv7>` turns by `parent_call_id`.

### 9C. Principal Work Items E2E Walkthrough (`LOCAL` + `CLOUD`)

Use two disposable git repositories under `scratch/` (e.g., `scratch/e2e-board-local` inside a `mypai-dagu-local`-accessible path or `$LIFEOS_CWD` test target, and `scratch/e2e-board-cloud` under `~/agent-shared/code/mypai/scratch/`):

1. **Dirty-repo guardrail:** Leave an uncommitted file in a disposable target repo and verify `board-stage ship` fails closed without corrupting the working tree; clean the repo before proceeding.
2. **Batched LifeOS `Ideas` non-spam policy:** Create a normal-priority (`priority=100`) `source="lifeos"`, `privacy_scope="private_required"` card in `ideas` and confirm **no** immediate Signal ping fires (while `board-stage list-ideas` includes it for `daily-digest`); create a `priority=200` `source="lifeos"` card and confirm a single interactive 👍/👎 `inform` fires.
3. **`private_required` card full lifecycle (`Ideas → Backlog → Plan → Build → Verify → Review → Ship → Done`):**

   - Create a `private_required` card targeting the disposable local repo (`POST /v1/board/cards` or `+ New Card` in `:22085/ui`).
   - Promote (`POST .../promote` or `/board promote WK-xxxx`), let `plan-local` → `build-local` → `verify-local` execute via JIT `BoardDispatcher` on `exec-local` (`plan_approved=TRUE` for `risk_level="low"`, or `/board ok WK-xxxx` for `high`).
   - Verify artifacts exist strictly under `$LIFEOS_CWD/WORK/<card_id>/` (and **not** under `~/.local/state/mypai/work/`), including `plans/<plan_id>.json` and `evidence/1/{goal-evidence.{json,md},test-evidence.{json,md},changes.patch,diff.html}`.
   - Open the card in `:22085/ui` **`Work Items`**, inspect **Goal Evidence** and **Test Evidence**, expand **Source Diff**, and confirm `diff.html` loads cleanly inside the sandboxed `<iframe sandbox="allow-scripts">` (opaque origin).
   - Approve ship via Signal `/board ship WK-xxxx` (or 👍 on the `Review` interactive `inform`), confirm `ship-serial` runs on `mypai-dagu-cron`, merges the commit cleanly, removes `worktree/`, and marks the card `done`.

4. **`non_private` hybrid card full lifecycle:** Repeat with a `non_private` card targeting `scratch/e2e-board-cloud`, verifying artifacts live under `$XDG_STATE_HOME/mypai/work/<card_id>/`, stages dispatch across `plan-cloud` → `build-cloud` → `verify-cloud` → `ship-serial`, and `done` merges cleanly.
5. **Nightly signal harvesting:** Trigger `lifeos-memory-consolidation` (or run `lifeos-signal-harvest --dry-run` on `mypai-dagu-local`) and verify `$LIFEOS_CWD/USER/MEMORY/HARVEST/YYYY-MM-DD.md` is written from non-ephemeral 24h Gateway events/`done` cards (excluding `principal_turn_telemetry` noise) and proposes at most 3 deduplicated `private_required` `Ideas`.

## Part 10: Phase 10 E2E Battery (4-Manifest Confinement, Confined Inference, `Nanbeige4.3-3B` & 7-Tab Telemetry)

1. **4-manifest confinement & `syncthing` `persistent_home`:** Run `sandbox-ctl render <manifest>` for all 4 manifests (`mypai`, `signal`, `syncthing`, `local-inference`), verify zero real-`$HOME` config/state bind mounts (`syncthing` uses `~/.local/sandbox/syncthing/.config/syncthing` and `.local/state/syncthing`), verify `ROCR_VISIBLE_DEVICES=""` / `HIP_VISIBLE_DEVICES=""` keep `local-tiny` at `0 MiB` dGPU VRAM (`local-stt` runs on CPU via `sherpa-stt-ctl`), and confirm zero `submodules/agents-shared` references remain.
2. **Strata `v0.2.36.1` + S3 sleep hook:** Verify `strata --version` (`0.2.36.1`), `strata-sleep-hook status` green, `GET /v1/inference-host` returns pure-`sysfs` dGPU + iGPU VRAM/temps and S3 hook metadata, and host suspend/resume reclaims Strata VRAM cleanly via `/run/user/<uid>/local-inference/strata-reclaimed`.
3. **iGPU logical `tiny` (`:20081`) & `llm-call --json-schema`:** Run `llm-call --local --role tiny --json-schema '{"type":"object","properties":{"ok":{"type":"boolean"}},"required":["ok"]}' -p '{"ok":true}'`, verify deterministic JSON output via logical alias `tiny` (`X-MyPAI-Resolved-Model` header populated) without touching dGPU Strata `:20080`. *(Phase 17 retired `bin/llm-judge`.)*
4. **DE/EN Voice routing (`sherpa-stt-ctl` + `kokoro-onnx`):** Transcribe short DE and EN clips via `:21080/v1/audio/transcriptions` (`CPU` `sherpa-stt-ctl`) and synthesize DE (`df_victoria`) and EN (`af_heart`) `wav`/`mp3`/`opus` via `:21080/v1/audio/speech`.
5. **Zero-polling SSE & UI polish:** Open `:21080/ui` (verify SSE push with periodic timers paused while connected/hidden), open `:22085/ui` (`HostDrawer` → `Processes` `All | MyPAI | Inference` and `Inference` tab with `include_host=1` active-tab guard, `#badge-board` active+awaiting count, `Review` button on board-gate Information cards, `/ui#/attention` deep link from SNI tray `Attention Queue`, and automatic SSE reconnect / `visibilitychange` resync).
6. **`/system upgrade local-inference` & `all`:** Trigger `/system upgrade local-inference` (or `all`) via Gateway (`X-MyPAI-Peers-Role: admin`), approve `HIGH-RISK`, and verify detached `sandbox-ctl scriptcopy` → `install` → restart completes cleanly.

## Part 12: Phase 12 E2E Battery (Attention Contract, Hybrid Work-Board, Local PIM, `session:lifeos-ops` & LifeOS Hygiene)

1. **Unified Attention Queue & legacy route purge:**

   - Verify `GET /v1/attention` returns the unified open queue across `approvals`, `asks`, Work-Board gates (`needs_plan_approval`, `review`), and unread `normal`/`urgent` informs sorted by `(urgency_rank DESC, created_at ASC)`.
   - Confirm `POST /v1/unpark` returns **`404`**.
   - Emit `low`, `normal`, and `urgent` informs/requests: verify `low` stays quiet in Attention Queue / `News` with zero desktop banner or Signal ping; `normal` routes to a single active channel without presence auto-flush on AFK return or `/dnd off`; `urgent` (`risk=high` / `alert`) triggers `cc_both`.
   - Confirm `GET /v1/approvals/{id}/plan` returns registered `plan_file_path` content only for paths inside allowed roots (`$HOME/agent-shared`, `$LIFEOS_CWD/WORK`, `~/.local/state/mypai/work`, `/tmp/omp-*`) and rejects arbitrary path overrides.

2. **GNOME `mypai-attention`, symbolic indicators & `mypai-capture`:**

   - Open `mypai-attention` (from GNOME SNI tray **`Attention Queue`** item, `Super+Shift+A`, or CLI) and verify `<200 ms` launch with 1-click inline **Approve / Deny / Answer / Preview Plan / Open WebUI** actions.
   - Trigger Desktop notifications (`normal` ask + `high` approval) and verify GNOME renders Freedesktop symbolic icons and clean text tags (`[HIGH]`, `[ACTION]`) with zero auto-magnified `🔴` / `🟡` / `🅿️` emojis in titles or bodies.
   - Run `mypai-capture --out scratch/capture-test.png` (and `--upload`) and confirm GNOME presents the interactive `org.freedesktop.portal.Screenshot` (`interactive=true`) picker requiring explicit Principal confirmation.

3. **GSConnect mobile presence & Pulse v10 `phone_call_hold`:**

   - Verify `POST /v1/presence/mobile` populates `/v1/overview` `host.mobile_devices` (`lan_reachable`, battery, call state).
   - Trigger a simulated/live active phone call (`phone_call_active: true`) and verify Gateway writes Pulse v10 `phoneCallFlagPath` (`LIFEOS/RELAY/bridge/call-active`), suppresses `voice_text` TTS, and holds `normal` desktop banners in the Attention Queue; end the call and verify the flag file is removed cleanly.

4. **Hybrid Work-Board, synchronous Validity Gate & structured `adjust` loop:**

   - Create a `non_private` card, confirm `intake-local` writes a sanitized spec into `~/.local/state/mypai/work/<card_id>/` (zero private LifeOS paths), and run `plan-cloud` → `build-cloud` → `verify-cloud`.
   - Confirm Gateway executes the synchronous Local LifeOS Validity Gate on `verify` completion (`qwen3.8-flash-next` medium reasoning, `auto_approve_low_risk: false` shadow mode) and renders `validity_json` (`verdict`, `confidence`, `reasoning`) on the `review` Evidence Pack.
   - Submit `POST /v1/board/cards/{id}/request-changes` with `kind="adjust"` and verify `branch_name` and `worktree_path` are preserved, `revision_count` increments, `revisions_json` records the feedback, and the card transitions `review → planned` for incremental rebuild.
   - Verify `private_required` cards reject `CLOUD` `stage_routes` and downgrading `private_required → non_private` fails without `confirm_downgrade=true`.

5. **Local-only PIM confinement (`bin/local-pim`):**

   - Run `local-pim status --json` inside `local-lifeos` (and via `session:lifeos-ops`) and verify clean `{configured: false, ...}` (when unconfigured) or account status (when configured); confirm write verbs (`send`/`delete`/`move`) are rejected fail-closed.
   - Verify `omp/agent/skills/local-pim/SKILL.md` is absent from `~/.gemini/config/skills/` and that `PIM_*_PASSWORD` env vars and `$LIFEOS_CWD/PIM/` are absent/unmounted in `antigravity-gui`, `headless-agy`, and `mypai-dagu`.

6. **`peers-mcp` `session:lifeos-ops`, `[peer:<caller>]`, async `202` `turn_id` & `local-tiny` `--jinja` fix:**

   - Call `peers:send_peer` to `session:lifeos-ops` (e.g., querying `LIFEOS_CONFIG.toml` or `local-pim status`) and verify Gateway prepends `[peer:<caller>]` server-side; on a turn exceeding `timeout_seconds`, verify `POST /v1/sessions/{name}/send` returns HTTP **`202 Accepted`** + `turn_id` (`TN-<uuidv7>`) without HTTP `502` or wedging RPC, and `read_inbox` / `GET /v1/sessions/lifeos-ops/turns/{turn_id}` retrieves the completed reply.
   - Query `local-tiny` (`:20081`, `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0`) directly and via `chat.summary_model: tiny`: confirm zero `<think>` leakage in plain-text summaries (`<5–10 s` latency) and optional per-request bounded `reasoning_budget` via `local-router`.

7. **LifeOS v10 hygiene, security & PIM DAG runs:**

   - Trigger `lifeos-memory-consolidation` on `mypai-dagu-local` and verify `memory_verify` (`bun run "$LIFEOS_DIR/TOOLS/MemoryVerify.ts" run`) passes green.
   - Smoke-test `lifeos-security-hygiene` (`SecretCanary.ts`) and `pim-sync-local` (`local-pim sync`) on `mypai-dagu-cron` and verify `bun run "$LIFEOS_DIR/REVIEW/Review.ts" prove` executes cleanly inside `verify-local`.

## Part 13: Phase 13 E2E Battery (Svelte 5 SPA, PIM Split, Realtime Voice, FIM, `geosphere` & QoL)

1. **Svelte 5 SPA, strict CSP & Validity Gate Calibration (`:22085/ui`):**

   - Verify `GET /ui` redirects unauthenticated browsers (`303` → `/ui/login`), serves static `ui_login.py` with `script-src 'none'`, and after login serves the Svelte 5 SPA with strict `Content-Security-Policy` (`script-src 'self'`, zero inline scripts/meta CSRF) and `GET /ui/session` returning `csrf_token` (`Cache-Control: no-store`).
   - Confirm all core surfaces (`#/attention` unified Inbox, `#/board` + Validity Gate Calibration, `#/chat` + 1-click **Capture Screen** + **Voice Mode**, read-only `#/pim`, and full-width `#/sessions`) plus the 4-tab **`HostDrawer`** (`Inference`, `Processes`, `Devices` Quick Actions, `System Ops`) update live over `/ui/events` SSE.
   - Verify `GET /v1/board/validity-calibration` and `GET /ui/board/validity-calibration` return structured calibration totals, confusion matrix, and low-risk `approve` precision.

2. **Zero-LLM PIM privacy split, reminders & `in_meeting` presence:**

   - Confirm `GET /v1/pim/summary` (Bearer) and `/v1/overview` `pim` expose non-PII counts/status only (zero calendar titles, locations, descriptions, email subjects, or senders), while `GET /ui/pim` requires a UI cookie (`401` with Bearer).
   - Verify `LifecycleEngine` calendar reminders dedup via `principal_gateway_state` (`pim_reminded_events`) and `in_meeting` soft quiet mode suppresses normal desktop banners without writing Pulse's `phoneCallFlagPath`.

3. **Unified Voice Stack (`:21080` + `WS /ui/voice/realtime`):**

   - Test `POST /v1/audio/dictations` (and `local-media dictate`) for DE/EN dictation cleanup via `sherpa-onnx` → `local-tiny` (`<think>`-free) with fail-safe fallback.
   - Run `local-media briefing --lang de --style solo -o scratch/briefing.mp3` and verify clean audio output with passive CPU (`OMP_WAIT_POLICY=PASSIVE` on `local-tts`).
   - Connect WebUI **Voice Mode** (`WS /ui/voice/realtime`), confirm unauthenticated/cross-origin WS rejections before accept, verify Silero VAD → STT → Strata → Kokoro streaming + barge-in cancellation + optional GSConnect `media_pause` + 1-click **Continue in Chat**.

4. **Fast iGPU FIM (`local-fim` `:20083`), `geosphere`, GSConnect Quick Actions, `SecretCanary.ts` & QoL:**

   - Verify `local-fim.service` runs on iGPU `Vulkan0` (`0 MiB` dGPU VRAM), responds via `:21080/v1/completions` and `/infill`, and passes `tools/benchmarks/bench_fim.py` alongside `config/zed/settings.fim.json`.
   - Run `python3 skills/geosphere/geosphere.py summary --city vienna` and confirm live weather/warnings/AQI with zero API keys.
   - Trigger allowlisted GSConnect Quick Actions (`ping`, `media_pause`) via WebUI System Drawer / `POST /ui/devices/{id}/action`.
   - Verify `SecretCanary.ts` overlay (`tools/lifeos-overlay.ts --apply`) passes `lifeos-security-hygiene.yaml` with zero `E2BIG` and zero false alarms.
   - Verify `mypai-attention` Capture Screen button, `bin/mypai-hotkey-setup --check`, and isolated `make test-pg` (`mypai_gateway_test`).

## Part 14: Phase 14 E2E Battery (WebUI Theme/Telemetry/Live Trace, Silero VAD, Validity Gate Flip, Hotkey, FIM/Zed, PIM & AUR `mypai-git`)

1. **WebUI `System | Light | Dark` Theme, HeaderBar Telemetry & Chat `Live Trace` (`:22085/ui`):**

   - Verify `localStorage['mypai-color-scheme']` defaults to `'system'`, switching `System | Light | Dark` in `HeaderBar` updates both themes cleanly with crisp Light/Dark contrast, reloading produces zero FOUC, and `Content-Security-Policy` keeps `script-src 'self'` unchanged.
   - Click the HeaderBar `Sessions · N active` (`active_runs`) pill and confirm navigation opens full-width `#/sessions` (`Call Tree` / `One-Offs`), while actively running turns/cards/services render vivid emerald/green running indicators across all views.
   - Toggle **Live Trace** (`Tools & Thinking`) inside `ChatView`, send a multi-tool `principal-chat` prompt, and confirm live `chat_thinking_delta` streaming and secret-scrubbed `chat_tool_status` (`args_preview`, `partial_output`, `result_preview`, `duration_ms`) appear in real time across both `Split` and `Merged` modes (and clicking **Open Call Tree ↗** navigates to `#/sessions`).

2. **`artifact_dir` Root Containment & Dictation Cleanup Purge:**

   - Verify `GET /ui/board/cards/{id}/evidence/{pack_id}/diff.html` returns HTTP `403` for any out-of-root or symlink-escaping `artifact_dir`.
   - Confirm `POST /v1/audio/dictations` (and `SyncthingInboxWatcher` audio drops) succeeds cleanly via `:21080/v1/audio/dictations` with zero legacy `/v1/audio/transcriptions` fallback code path.

3. **Silero VAD (`silero_vad.onnx`) & Live Voice Mode Calibration:**

   - Download `silero_vad.onnx` via `local-download active-models`, restart `local-router`, and confirm Silero ONNX VAD is active (not RMS energy fallback).
   - Exercise desktop + mobile WebUI Voice Mode (`WS /ui/voice/realtime`) verifying `<250 ms` TTFA, barge-in speech cancellation, GSConnect `media_pause`, and 1-click **Continue in Chat**.

4. **Work-Board Validity Gate Live Calibration & Opt-In Flip:**

   - Inspect `GET /{v1,ui}/board/validity-calibration` (executing real disposable low-risk cards if needed); once low-risk `approve` precision meets `>= 90%` with zero false approves, flip `board.validity_gate.auto_approve_low_risk: true` in `config/gateway.yml`, upgrade `mypai` via `POST /v1/system/upgrade`, and verify a clean low-risk `verify` stage auto-approves while `high`-risk cards remain Principal-gated.

5. **Opt-In GNOME Hotkey (`Super+Shift+A`), Live FIM/Zed & Live PIM Activation:**

   - Install `bin/mypai-hotkey-setup --install` and press `Super+Shift+A` on GNOME to confirm `mypai-attention` opens immediately.
   - Run `tools/benchmarks/bench_fim.py` and verify live Zed edit predictions via `config/zed/settings.fim.json` against `local-fim` (`:20083`).
   - Populate `$LIFEOS_CWD/PIM/config/` accounts (via Principal + `session:lifeos-ops`), run `pim-sync-local`, and verify `:22085/ui` `PIM` Agenda/Inbox, calendar reminders, and soft `in_meeting` quiet presence; verify `lifeos-security-hygiene` (`SecretCanary.ts`) passes uninterrupted and stale pins in `$LIFEOS_CWD/AGENTS.md` are trimmed via `session:lifeos-ops`.

6. **AUR `mypai-git` Packaging & Dual-Mode Verification:**

   - Build `submodules/aur-packages/mypai-git/` (`makepkg`), verify `namcap -i PKGBUILD` and `namcap -i mypai-git-*.pkg.tar.zst` pass cleanly with zero `/usr/bin/{omp,agy,claude,codex}` conflicts and zero native `.node`/`.so` runtime blobs inside `web-dist`/`diff-renderer`.
   - Smoke-test `/usr/bin/*`, `/usr/lib/python*/site-packages/mypai`, and `/usr/share/mypai/*` (`sandbox-ctl render`, `default_web_dist_dir`, `render-diff-html`) inside an isolated temp `$HOME` without disturbing the host dev-repo install.

## Part 15: Phase 15 E2E Battery (Persona Alignment, SemVer, Reliability & Operational Envelope)

1. **Two-Layer Privacy-Safe Persona Alignment (`COMMUNICATION_STYLE.md` + `PERSONA.local.md`):**

   - Verify `bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan` reports `0 hits` and zero personal DA names appear in tracked `docs/`, `omp/`, `src/`, `config/`, or `workflows/`.
   - Run `bun ~/.claude/LIFEOS/TOOLS/ProjectPersona.ts --check` (via local `lifeos` / `session:lifeos-ops`) and confirm `~/.omp/agent/PERSONA.local.md` has mode `0600`.
   - Confirm `omp-call --local` composes `APPEND_SYSTEM.md` + `PERSONA.local.md`, while `--cloud`, `--ephemeral`, `--workflow`, `--lifeos`, and `--no-local-persona` never read `PERSONA.local.md`.

2. **Standard Local Chat Efficiency (Zero Churn / Zero Unneeded Retries):**

   - Run a standard local chat turn on `qwen3.8-flash-next` (`omp-call --local --ephemeral` / `principal-chat`) and confirm it completes cleanly without tool churn, unneeded retries, or redundant backend calls (verify request count delta on `:21080/v1/usage` and turn telemetry).

3. **`peers-mcp` Child-PID / Worker-Daemon Correlation & `haiku` → `local-tiny` Offload:**

   - Confirm `OmpMeshClient` correlates replies from `omp-peers` (including under `omp __omp_worker_daemon` via `PI_TERMINAL_OWNER_PID` / `state.ownerPid`) back to the owning `pid:<N>` terminal without matching sibling terminals by `cwd`.
   - Confirm `~/.omp/profiles/isolated/agent/models.yml` symlinks to `~/.omp/agent/models.yml`.
   - Run `claude -p --model haiku --tools none "Reply OK"` and verify it routes cleanly to `llama.cpp/nanbeige4.3-3b` (`:20081`), while `claude -p --model haiku --tools Read "..."` stays on `llama.cpp/qwen3.8-flash-next` (`:20080`).

4. **Loopback-Only `OmpHooksBridge.ts` HTTP Hooks & `EVAL_CONCURRENCY=1`:**

   - Probe live Pulse `:31337/hooks/{skill-guard,agent-guard}` and `make bridge-smoke`, confirming `0` hook failures, rejection of non-loopback `type: "http"` URLs (`http_hook_rejected`), and incremented `subsystems.hooks.stats` on `:31337/healthz`.
   - Run `SecretCanary.ts` / `lifeos-security-hygiene` and `assay-evals` with `EVAL_CONCURRENCY=1` exported and confirm zero single-slot Strata `infra_unavailable` starvation.

5. **Closed-Loop Ideas Rejection Feedback, Zed FIM & Working-Spec Envelope:**

   - Run `lifeos-signal-harvest --dry-run` (local) and verify `## Open Ideas Backlog (Active)`, `## Recently Dismissed / Rejected Ideas (Negative Signal)`, and advisory stale ideas render cleanly with zero mutations to existing Board cards.
   - Replay Zed's FIM payload (`POST http://127.0.0.1:21080/v1/completions`, `model: fim`) and verify `HTTP 200` on `:20083` (`0 MiB` dGPU) with `X-MyPAI-Resolved-Model`.
   - Run `python3 tools/benchmarks/bench_working_spec.py --mode live` and confirm context tiers, parallel contention (`0.0 MiB` dGPU delta, iGPU UMA within `8,192 MiB`), and queue envelope stay within the baseline in [Host Topology](host-topology.md#working-specification-performance-envelope).

6. **Clean Isolated CI Parity & Monotonic SemVer `mypai-git` Release:**

   - Verify `make ci` passes inside a clean isolated venv (`uv venv scratch/ci-venv`, `include-system-site-packages = false`, `ty check` `0` diagnostics).
   - Verify annotated SemVer tag `vX.Y.Z` on `main`, `vercmp <new_pkgver> <prev_pkgver> > 0`, and `namcap -i` clean on `submodules/aur-packages/mypai-git/`.

## Part 16: Phase 16 E2E Battery (`agy` Stop Telemetry & 0-Churn Chat)

*(Obsolete Phase 16 bespoke Mood checks retired in Phase 18 — see Part 18 for `/v1/mood*` `404` verification.)*

1. **Interactive `agy` Lifecycle & Telemetry (`bin/agy-hook`, expanded in Phase 19):**

   - Complete an interactive `agy` turn (non-ephemeral) and confirm `gemini/config/hooks.json` fires `agy-hook` across `SessionStart`, `PreInvocation` (`running`), and `Stop` (`done`, numeric `PLANNER_RESPONSE` token sums only), upserting `CL-<conversation_id>` (`harness_call="agy:interactive"`, `caller_type="interactive-gui"`) in `GET /v1/telemetry/turns` and `:22085/ui#/sessions`, while `AGY_EPHEMERAL=1` skips cleanly.

2. **Local-Model 0-Churn Standard Conversational Efficiency Check:**

   - Send a standard conversational prompt on `principal-chat` (`principal-chat --once "..."` or Signal) and `omp-call --local --ephemeral -p "..."` and confirm a clean single-turn completion with **zero unnecessary tool calls, zero retries, and zero redundant `:21080` backend requests** (verified via `:21080/v1/usage` and `/v1/telemetry/turns`).

## Part 17: Phase 17 E2E Battery (Logical Aliases, `DecisionEngine`, MCP Guards, Root HITL Pipeline & Work Board Reliability)

1. **Logical Model-Class Aliases & `X-MyPAI-Resolved-Model`:**

    - Call `local-router` (`:21080/v1/models` and `/v1/chat/completions`, `/v1/embeddings`, `/v1/completions`, `/v1/audio/transcriptions`, `/v1/audio/speech`) with logical aliases (`chat`, `tiny`, `embedding`, `fim`, `stt`, `tts`).
    - Confirm every response sets `X-MyPAI-Resolved-Model` to the configured `physical_model` from `config/inference/router.yml` and stale physical aliases are rejected.

2. **Consolidated CLIs (`agy-call --probe`, `local-pim recap`, `principal-* --from-dagu`):**

    - Run `agy-call --probe` and confirm fast `<15 s` liveness check (`exit 0` healthy; simulates `infra_unavailable` when unreachable).
    - Run `local-pim recap --style compact --mail-limit 10` (0 LLM).
    - Run `principal-inform --from-dagu --step smoke` and confirm `workflow:*` provenance; verify retired binaries (`mypai-principal-gateway`, `workflow-inform`, `workflow-approval`, `llm-judge`, `principal-mood`) are absent from `~/.local/bin/`.

3. **Unified `DecisionEngine` Safety Floor & Policy Modes (`decisions:` + `decision_audit`):**

    - Submit a `risk_level="high"` request (e.g., `gateway_system_restart` / `gateway_system_upgrade`) and confirm the hard Python floor **never** auto-approves it (`human_only` or `advisory` only).
    - Verify `session:lifeos-ops` `low`/`normal` requests route to `policy-judge` (`tool_agent`, read-only tools), Work Board `plan_review`/`ship_review` (`kind: approval`, `origin_type: board`) route to `review-judge` (`direct_llm`), and all verdicts persist in `decision_audit`.

4. **`workflow-mcp` Role Gating & Cloud Privacy Guard:**

    - Under `PEERS_ROLE=limited`, confirm `dagu_read`/`dagu_watch` succeed while `dagu_execute`/`dagu_change` are blocked; under `peer`, confirm `inline_spec` and `dagu_change` are blocked.
    - From a cloud harness, confirm `inline_spec` / `dagu_change` payloads referencing `lifeos=true` or private paths (`agent-private`, `LIFEOS_CWD`, `USER/`, `MEMORY/`, `PIM/`) are rejected fail-closed.
    - Confirm `AGY_EPHEMERAL=1` hard-disables `workflow-mcp`, `peers-mcp`, and `principal-mcp`.

5. **Work Board `BoardDispatcher` Orchestration, General `hitl-smoke` & Bidirectional `HitlBridge` (Path A):**

    - Trigger `hitl-smoke.yaml`, verify Gateway `HitlBridge` surfaces `review_gate`, push back with feedback (confirming rewind to `prepare_draft` with optimistic `expectedIteration` and `DAG_PUSHBACK`), then approve to complete.
    - Promote a real Work Board card via `BoardDispatcher` + `BoardService` (dispatches individual stage DAGs across the 7 queues), inspect `GET /{v1,ui}/board/cards/{id}/plan`, `GET /{v1,ui}/board/cards/{id}/artifacts`, and strictly read-only `GET /{v1,ui}/board/cards/{id}/run`, exercise plan-stage `request-changes` (via UI & Signal `/board changes <id> <feedback>`), and approve `ship_review` (with `advisory` notes) through `ship-serial`.

6. **Same-Lane Merge (`y → x`), `409` Privacy Guard & Quiet Failure Notifications:**

    - Merge two `ideas` cards via `POST /{v1,ui}/board/cards/{target_id}/merge` (`board_merge` / `/board merge <source> <target>`), confirming source hard-delete and `merged_from_ids` update; attempt `private_required → non_private` merge and confirm HTTP `409 Conflict`.
    - Confirm simulated `verify_error` rewinds to `building` with `lifeos-review-prove.txt` + stderr excerpt and emits **zero** alert informs; confirm terminal `blocked` emits a single `normal` inform and repeated general DAG failures honor `notifications.workflows.failure_cooldown_seconds`.

## Part 18: Phase 18 E2E Battery (WebUI Redesign, Unified Telemetry, Cookie-Only Live Views, Native GNOME/Wayland UX & `figcraft` Confinement)

1. **WebUI Visual & Interactive Surfaces (`:22085/ui`):**

    - Confirm consolidated `HeaderBar` (`Sessions` pill, `Attention [N]` · `News [M]`, `Work Board`, `Chat`, `PIM`, conditional `In Call` / `In Meeting`, 4-mode `Auto | Desktop | Mobile | DND` popover, `Auto | Light | Dark`, and single `Host` green-dot / red-count pill replacing separate `GW / LLM / Sig / Mob` pills).
    - Confirm Unified Inbox (`#/attention`) pins Urgent decisions above Normal, groups correlated informs inside `Related context (N)` strips, renders standalone `New Information` below, and houses Audit & Decision Log inside the bottom collapsible drawer (with `#/activity` standalone component gone).
    - Confirm full-width `#/sessions` renders Active Agents + **Last 5 Finished Agents**, aligned `Flat | Call Tree` turn columns (`All | Sessions | One-Offs`), on-demand `local-router` sub-request drill-down (`GET /ui/telemetry/turns/{call_id}/requests`), and strictly read-only live modals for running Dagu jobs and active `lifeos-ops` RPC traces.
    - Confirm `HostDrawer` renders 4 tabs (`Inference` with compact `Model → Agent` mirror, `Processes`, `Devices`, `System Ops`), `ChatView` renders dockable `Split | Merged` live trace, and all modals use `Modal.svelte` with uniform dismiss/status banners.

2. **Fail-Closed Auth, Purge & `figcraft` Root Confinement:**

    - Call `GET /ui/sessions/live/rpc/lifeos-ops` with `Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN` and confirm **HTTP `401`**; repeat with an authenticated UI session cookie (same-origin) and confirm **HTTP `200`** with `read_only: true` and redacted previews.
    - Confirm retired `/v1/mood*` routes return **HTTP `404`** (and `mood_reviews` table is absent after migration `016`).
    - Probe dev-only `figcraft` MCP (`gemini/config/mcp_config.json`) against a path outside `/home/wuxxin/agent-shared/code/mypai` and confirm it refuses access cleanly (and is absent from `omp/agent/mcp.json`).

3. **`local-router` Live Audit, `X-MyPAI-Call-Id` & Hierarchical UI (`:21080`):**

    - Confirm `local-router /healthz` reports 6/6 backends ok and `GET /v1/usage/audit` reports clean attribution/error breakdowns.
    - Issue a tagged request with `X-MyPAI-Call-Id` and confirm the row populates in SQLite and returns from `GET /v1/usage/requests?call_id=<id>`.
    - Open `:21080/ui`: verify hierarchical `model → |_ agent` grouping, parent-then-child column sorting, absence of `#searchInput`, and near-zero idle CPU usage when no requests are active.

4. **Native GNOME UX, 4-Mode Routing Sync, QWERTZ Shortcuts & `Ctrl+Alt+Space` Dictation:**

    - Verify GSConnect shows a connected-idle phone without any false `IN CALL` pill/flag, while real `ringing` / `talking` events still activate `In Call`.
    - Switch `Auto | Desktop | Mobile | DND` in WebUI and confirm live radio-item sync in the GNOME Freedesktop SNI symbolic tray icon (and vice versa, plus `mypai-attention` HeaderBar pill).
    - Trigger a GNOME notification and confirm **zero** `Inference: <model>` model label appears in title, body, or footer.
    - Press left-hand German QWERTZ shortcuts (`Super+Shift+{A,S,W,D,X,Y}`) to open `mypai-attention`, `mypai-capture`, `#/board`, `#/chat`, `#/sessions`, and on-demand `(Bio)-Feedback` check-in (`Super+Shift+Y` promoted in Phase 19).
    - Press `Ctrl+Alt+Space` while desktop media is playing: confirm MPRIS pauses and PipeWire sink mutes during recording (tray icon `recording`), press again to stop, verify media/mute restore cleanly, `/v1/audio/dictations` transcribes & cleans up, and text auto-pastes (or falls back to clipboard notification).

## Part 19: Phase 19 E2E Battery (Wish-Queue & `mypai-ui-reviewer`, `VoiceNoteRouter`, `(Bio)-Feedback` & Conversational Rituals, `agy-hook` & Total Usage, `SkillCatalogExtension`, Presence-Gated Decisions & Quiet Logs)

1. **Shared Visual Feedback / Wish-Queue (`FB-`) & `mypai-ui-reviewer`:**

    - Capture a UI wish via GTK4 `mypai-attention` **"Wish"** or SNI tray **"Capture UI Wish"** (`mypai-capture` portal → `~/agent-shared/ui-feedback/`), confirm atomic `FB-<uuidv7>` + `0600` PNG write and refusal of private LifeOS path cues (`USER/`, `MEMORY/`, `PIM/`, `MoodProtocol.md`).
    - Open dev-only `MyPAI UI Reviewer` `aux_pane` in Antigravity, annotate a screenshot (Rect/Arrow), launch `:22085/ui` via native `browserView` (confirming `X-Frame-Options: DENY` and `frame-ancestors 'none'` stay intact), and flush a batch via `updateModelContext` / `sendMessage` or promote to a `non_private` Work Board idea.

2. **Contextual `VoiceNoteRouter` (`POST /{v1,ui}/voice-notes`, Syncthing, Signal & Desktop):**

    - Verify HTTP `POST /v1/voice-notes` rejects `audio_path` unconditionally with **HTTP `400`** and bounded multipart uploads enforce `max_attachment_bytes` (`413`).
    - Send a high-confidence wish/board transcript to `POST /v1/voice-notes` and confirm `tiny` JSON auto-filing + quiet `low`-urgency inform receipt (with `board` cards defaulting to `private_required`, `note` routing locally to `session:lifeos-ops`, and low-confidence falling back to `principal-chat`).
    - Drop multiple audio clips into `~/device/inbox/` (incl. subfolders) and confirm all clips are processed (no `voice_atts[0]` limit); verify Signal voice notes route directly to `principal-chat` unless an explicit routing cue matches with `confidence == "high"`.

3. **Generalized `(Bio)-Feedback` (`#/bio`, `Super+Shift+Y`) & Conversational Rituals:**

    - Confirm `GET /ui/biofeedback` and `POST /ui/biofeedback/checkin` reject Bearer tokens with **HTTP `401`** while `GET /v1/biofeedback/summary` returns strictly non-PII availability/timestamps/stale counts (`200`).
    - Press `Left Super + Left Shift + Y` (or click **Start Check-In** in `#/bio`) to launch the English-labelled A2UI `(Bio)-Feedback` check-in (`0 Pain-Free`..`5 Excruciating`, canonical 43 WellTrack `body_part` IDs, Mind delegated to `State.ts`), log an entry, and confirm live rendering under `PIM → Bio-Feedback` (`#/bio`) with `HeaderBar` kept at 4 center items.
    - Verify `daily-digest.yaml` is absent and trigger `morning-brief.yaml` (`08:30`) / `evening-review.yaml` (`21:30`), confirming natural conversational openers in `session:principal-chat` and fail-closed cloud blocking in `workflow-mcp`.

4. **`bin/agy-hook`, Total MyPAI Usage (`#/sessions`), `SkillCatalogExtension`, Presence-Gated Decisions, Dedup & Quiet Logs:**

    - Verify `GET /ui/telemetry/summary?range=24h|7d|30d` rejects Bearer tokens (`401`) and renders the `#/sessions` Total MyPAI Usage strip (`Harness -> Model -> Agent`) backed by 30-day retention.
    - Confirm interactive `agy` turns flip `running` (`SessionStart` / `PreInvocation`) → `done` (`Stop`) with zero prompt reads, and `peers-mcp` `list_peers` contains zero `ps`-scraped `antigravity-gui` entries.
    - Verify `omp` / `lifeos` hides non-`hotSkills` at `session_start` via `SkillCatalogExtension.ts` and `find_skills` locates cold skills in-process in `<2 ms`.
    - Verify `#/board` columns collapse/expand independently with `localStorage` persistence, `board-stage dedup-ideas` surfaces advisory `board:dedup` merge proposals in `#/attention` (never auto-merging), `DecisionEngine` `when_presence: [afk, dnd]` fails closed while preserving the hard `risk == high` floor, and idle `journald` output across MyPAI + `local-router` stays quiet at `INFO`.

## Recording Results

Capture timings and anomalies in the PR/commit message, not in a new handoff document. Reference timings (cold wake ~12.7 s Turn 1, warm text turns ~3–5 s, image turn ~17 s, `/status` ~1.2 s) are baselines; flag regressions greater than 2x. Add a new check here whenever a live bug is found.
