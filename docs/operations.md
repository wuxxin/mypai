# Operations, Live E2E Battery & Troubleshooting

Operational runbook and cumulative live E2E regression gate (**Phases 0 → 20**) proving MyPAI end-to-end from the Principal's perspective across **Signal**, **GNOME Desktop**, **`:22085/ui`**, **TTY `principal-chat`**, **`omp` / `lifeos`**, and **Antigravity (`agy`)**. Includes the **PIM Activation & `local-pim doctor` Guide** and common troubleshooting recipes.

Offline gates run first (`make all && make docs`); this page covers live verification and day-to-day operations.

> **Cumulative regression gate:** Always run the full battery (Parts 0 → 20), not just the area you changed. Ask the Principal to keep a `lifeos` terminal open (Part 3) and be available on Desktop + Signal for Parts 4–20.

---

## Live E2E Test Flow

```mermaid
sequenceDiagram
    autonumber
    actor P as Principal (Desktop + Signal + /ui + TTY)
    participant AG as Antigravity GUI (agy)
    participant MCP as MCP Spine (4 servers)
    participant GW as Gateway :22085
    participant LO as lifeos / principal-chat
    participant DA as Dagu v2.31.1 :22080

    AG->>MCP: Parts 1-2 - MCP schemas, dedup, mount isolation
    AG->>LO: Part 3 - send_peer sync, async, delayed
    AG->>GW: Part 4 - Inform/Ask/Approval + callback.token 403
    GW-->>P: Desktop banner, SNI tray, Signal, Voice
    P->>GW: Parts 5-20 - Unified / commands, /steer, PIM, Board
    GW->>DA: 7 queues, 23 DAGs (incl. pricing-check, Stage DAGs)
    DA-->>GW: DecisionEngine, HitlBridge, telemetry + pricing
```

---

## Prerequisites

1. **Stack up:** `systemctl --user is-active mypai.target mypai-io.target mypai-core.target mypai-workflows.target local-inference.target` all `active`, including `mypai-dagu-local.service`, `mypai-dagu-cron.service`, `local-router.service`, `local-chat-strata.service`, `local-tiny.service`, `local-embedding.service`, `local-fim.service`, `local-stt.service`, and `local-tts.service`; `:22085/ui` shows all daemon pills green.
2. **KeePassXC unlocked:** `signal-ctl test` green.
3. **Antigravity connected:** Started via `antigravity` wrapper (`mypai` sandbox), `mcp_config.json` servers connected (`local-tools`, `peers`, `principal`, `workflow`).
4. **Live peer & desktop:** A terminal `lifeos` (or `omp`) session open; phone with Signal; desktop unlocked.

---

## Part 0: Offline & Config Baseline

| Check | Command | Expect |
| :--- | :--- | :--- |
| Full CI suite | `make all` | green (`format`, `lint`, `typecheck`, `ts-typecheck`, `web-check`, `web-test`, `test`, `bridge-test`) |
| Docs + Mermaid gate | `make docs` | `mkdocs build --strict` 0 warnings + `tests/test_docs_mermaid.py` green (all active Mermaid blocks `<= 9`) |
| Sandbox & confinement | `pytest tests/unit/test_sandbox_ctl.py tests/unit/test_sandbox_confinement.py tests/unit/test_local_router.py` | green |
| Dagu DAGs | `dagu validate workflows/dagu/dags/*.yaml` | all **23** valid |
| LifeOS overlay | `bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check` and `lifeos-overlay.ts --privacy-scan` | `issues=0`, `0 hits` |
| Shell | `shellcheck bin/*` | clean |

---

## Cumulative Live E2E Battery (Parts 1 → 20)

### Part 1: MCP Spine & `xberg` Extraction

1. `local-tools:list_media_models` returns active logical/physical router models (6 tools total in `local-tools-mcp`).
2. `local-tools:extract_document` extracts clean text/metadata from a local PDF/Office/HTML sample under `~/agent-shared/` with zero cloud calls; bad paths return clean non-HTTP `xberg` errors.
3. `principal:principal_gateway_health` returns `ok: true`, `db: true`, `sse_connected: true` (`15` tools total, `Literal` enums on `board_list.status`, `board_action.action`, and `gateway_system_*.target`, `metadata`/`action_hash` exposed on `principal_ask_question` and `principal_request_approval`, `ToolError` on invalid `principal_inform`).
4. `workflow:dagu_read {"target": "dags"}` lists all **23 canonical DAGs** (15 scheduled/on-demand/HITL incl. `morning-brief`, `evening-review`, `pricing-check`, `pim-sync-local`, `hitl-smoke`, and 8 Work Board stage DAGs). Confirm `dagu_read(target="runs")` rejects `name`/`perPage` cleanly per schema hint.
5. `peers:peers_policy` shows `role="admin"` (`can_talk_to_lifeos: true`, `can_manage_gateway_sessions: true`, `can_signal_external: true`).

### Part 2: Mesh Visibility, Unified CLIs & Mount Isolation

1. `peers:list_peers` shows `antigravity-bridge`, terminal `lifeos`, and `session:principal-chat` / `session:lifeos-ops` (`idle`) with **zero duplicate `interactive-terminal` `pid:<N>` child row** for gateway-managed sessions.
2. `omp-call --cloud --lifeos -p "test"` fails closed immediately; `omp-call --local --ephemeral`, `omp-call --local --lifeos --ephemeral`, and `agy-call --ephemeral` run cleanly with `MYPAI_PRINCIPAL_ROUTING=0`.
3. `~/agent-private/lifeos` is **unmounted/absent** in `antigravity-gui`, `headless-agy`, and `mypai-dagu`, and **mounted/readable** in `local-lifeos`, `mypai-dagu-local`, and `mypai-dagu-cron`.

### Part 3: Antigravity ↔ Terminal `lifeos` Messaging

Verify sync (`send_peer` with default `mode="prompt"`), async (`read_inbox`), and 5 s delayed peer-initiated packet delivery — each reports `outcome: "woken"` or equivalent delivered state.

### Part 4: Principal Informs, Approvals, Questions, TTS & `callback.token` Boundary

1. `principal_inform` renders Signal abstract above fold + `||spoiler||`, and clean GNOME two-state banner (Freedesktop symbolic icon, zero color-circle emojis, zero `Inference: <model>` labels).
2. `principal_inform` with `voice_text` synthesizes DE/EN audio (`:21080/v1/audio/speech`, `kokoro-onnx`) and delivers a playable Signal audio note.
3. Normal approval resolves once across Desktop, Signal `👍`/`👎`, swipe-reply `y`, `/ok <n>`, and `/no <n>`.
4. `risk=high` enforces `urgency="urgent"`, `cc_both`, rejects bare `y`, and is never auto-approved by `DecisionEngine`.
5. `principal_ask_question` (single, `allow_multiple`, free-text) round-trips cleanly.
6. `mode=async` delivers via `callback_url`; `/dnd` queues normal informs quietly without auto-flush on exit.
7. **Auth boundary:** `PRINCIPAL_GATEWAY_TOKEN` returns **HTTP `403`** on bridge callback routes (`/v1/approvals/<id>/resolve`, `/v1/asks/<id>/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`), while `callback.token` succeeds there and returns `403` on normal `/v1/*` routes.

### Part 5: Principal Chat, Multimodal & `/system upgrade`

1. Signal text turn shows silent read receipt, typing indicator, direct single-turn reply (no unneeded tool churn on `:21080/v1/usage`).
2. Mid-turn message steers (`👀`); `/queue <msg>` queues follow-up; `/abort` cancels cleanly.
3. Voice note (`🎵` + `:21080/v1/audio/transcriptions`), image + caption, and Syncthing `~/device/inbox` drop (4 s debounce) all succeed.
4. `/status` responds deterministically (`0` LLM, ~1–2 s); `/run` lists the 7-queue DAGs.
5. `/system upgrade mypai` (or `POST /v1/system/upgrade` with `X-MyPAI-Peers-Role: admin`) runs preflight, SHA-256 `preflight_digest`, `HIGH-RISK` approval, detached `mypai-sysop-*` upgrade, and completion inform.
6. `/close` stores summary (`has_vec=true`) and returns session to `idle` (`0 MiB`); GTK4 `form_bridge.py` dialogs round-trip.

### Part 6: Scheduled & On-Demand Dagu Workflows

1. Run `multimodal-ingest` via `workflow:dagu_execute` (`start`) and watch with `workflow:dagu_watch`; verify clickable `http://127.0.0.1:22080/dagu/...` link.
2. Verify `cron-local` (`mypai-dagu-cron`) and `exec-local` (`mypai-dagu-local`) never starve behind GPU runs.

### Part 7: `DecisionEngine`, Routing & Safety Floor

1. `policy-judge` (`tool_agent`, `read,grep,glob` only) returns strict JSON verdicts (`approve`, rule-backed `ask`, `escalate_human`, `escalate_high_risk`), persisting in `decision_audit`.
2. `risk_level="high"` always bypasses `delegate` mode; `when_presence: [afk, dnd]` fails closed; judge timeout (`30 s`) escalates to Principal.

### Part 8: Services & Suspend/Resume Resilience

1. `systemctl --user restart mypai.target` brings all units `active` and reconnects Signal SSE (`Last-Event-ID`).
2. After S3 suspend/resume, `*-secrets.service` (`RemainAfterExit=yes`) preserves RAM-only `%t/sandbox-ctl/*.env` and v2 backoff prevents start-limit failures; Strata VRAM reclaims cleanly via `strata-sleep-hook`.

### Parts 9–15: Dagu `2.31.1`, Confinement, Attention, Voice, SPA & Persona

- **Wrappers & `codex-shim`:** `llm-call --local|--cloud --json-schema`, `local-media`, `agy-call --probe` (`<15 s`), `principal-inform --from-dagu`, and `bun ~/.claude/LIFEOS/REVIEW/Review.ts weekly --dry-run` all succeed; retired binaries (`mypai-principal-gateway`, `workflow-{inform,approval}`, `llm-judge`, `principal-mood`, `agy-telemetry-hook`) are absent.
- **4-manifest confinement & `local-inference`:** `sandbox-ctl render` confirms zero real-`$HOME` config/state mounts; `local-tiny`/`-embedding`/`-fim` keep `0 MiB` dGPU VRAM (`Vulkan0`); `local-stt` (`sherpa-stt-ctl`) and `local-tts` (`kokoro-onnx` DE `df_victoria` / EN `af_heart`, `OMP_WAIT_POLICY=PASSIVE`) run on CPU; `silero_vad.onnx` is active; `WS /ui/voice/realtime` rejects unauthenticated/cross-origin WS upgrades before accept; `bench_fim.py` and `bench_working_spec.py --mode live` stay within [Working Specification](sandbox-and-topology.md#working-specification-performance-envelope).
- **Attention, GSConnect & capture:** `GET /v1/attention` sorts `(urgency_rank DESC, created_at ASC)`; `POST /v1/unpark` returns `404`; `mypai-attention` opens `<200 ms`; `mypai-capture` invokes portal picker; GSConnect active phone call writes `LIFEOS/RELAY/bridge/call-active` and suppresses `voice_text` TTS (connected-idle shows no false `IN CALL` pill).
- **Persona & HTTP hooks:** `lifeos-overlay.ts --privacy-scan` returns `0 hits`; `PERSONA.local.md` is `0600` and excluded on `--cloud`/`--ephemeral`/`--workflow`/`--lifeos`; loopback Pulse HTTP hooks (`/hooks/{skill-guard,agent-guard}`) return `200`, reject non-loopback URLs, and increment `:31337/healthz` counters.
- **AUR `mypai-git`:** `makepkg` + `namcap -i` clean, zero `/usr/bin/{omp,agy,claude,codex}` conflicts, monotonic `vercmp > 0`, isolated venv `make ci` green.

### Parts 16–19: `agy-hook`, Path A HITL, Redesign, Wish-Queue, `VoiceNoteRouter`, `(Bio)-Feedback` & `SkillCatalogExtension`

- **Auth & retired routes:** `GET /ui/sessions/live/rpc/lifeos-ops`, `GET /ui/telemetry/summary`, `GET /ui/telemetry/turns/{call_id}/requests`, `GET /ui/pim`, and `GET /ui/biofeedback` all return **`401`** on Bearer tokens and **`200`** on UI cookie (same-origin); `/v1/mood*` returns **`404`**.
- **Path A Work Board & `HitlBridge`:** `hitl-smoke.yaml` push-back rewinds with `expectedIteration` and `DAG_PUSHBACK`; `board_merge` blocks `private_required -> non_private` (`409`); `diff.html` returns `403` on out-of-root/escaping paths; `artifact` listing/reads stay symlink-contained.
- **WebUI surfaces & shortcuts:** `HeaderBar`, `#/attention` (grouped informs + collapsed Audit drawer), `#/sessions` (active + last 5 finished, `Flat | Call Tree`), `HostDrawer` (4 tabs), `System | Light | Dark` (no FOUC), SNI tray 4-mode radio sync, QWERTZ `Super+Shift+{A,S,W,D,X,Y}`, and `Ctrl+Alt+Space` dictation (MPRIS pause + PipeWire mute + restore).
- **Phase 19 surfaces:** `FB-` wish-queue (`mypai-attention` Wish / `mypai-ui-reviewer`, zero private paths, `X-Frame-Options: DENY` intact); `POST /v1/voice-notes` rejects `audio_path` (`400`) and oversized multipart (`413`), routes high-confidence transcripts cleanly; `Super+Shift+Y` `(Bio)-Feedback` check-in (`#/bio`, `GET /v1/biofeedback/summary` non-PII); `morning-brief` (`08:30`) / `evening-review` (`21:30`) open in `session:principal-chat` (`daily-digest.yaml` absent); `agy-hook` flips `running` -> `done` (`CL-<conversation_id>`, zero prompt reads); `SkillCatalogExtension.ts` hides cold skills and `find_skills` runs `<2 ms`.

### Part 20: Phase 20 Permanent Acceptance Checks

1. **Execution Friction & Hook Routing:**

    - Verify `PromptProcessing.hook.ts` and `MicroIntegrity.hook.ts` run on logical `tiny` (`LIFEOS_HOOK_MODEL="tiny"`, `LIFEOS_TOOLS_MODEL_EFFORT="off"`, `<3 s` latency) instead of contending with dGPU Strata (`:20080`).
    - Trigger a failing tool call and confirm `OmpHooksBridge.ts` logs the **real redacted/truncated error message** in `tool-failures.jsonl` (not `"unknown error"`).
    - Trigger a recursive `grep -r` / `find` denial and confirm the refusal message includes the native `grep(...)` / `glob(...)` replacement hint; confirm read-only agents (`policy-judge`, `scout`, `security-reviewer`, `writer`) do not attempt `bash`.
    - Confirm `peers:list_peers` emits **zero duplicate `interactive-terminal` `pid:<N>`** entry alongside gateway-managed `session:lifeos-ops` / `session:principal-chat`.

2. **Repaired DAGs & `build-cloud` Resilience:**

    - Run `verify-local` and confirm `bun run "${REVIEW_TS}" proofs` exits `0` (zero `prove` exit-2 errors).
    - Trigger `lifeos-security-hygiene` and confirm `local-router` `/v1/models` preflight passes and `SecretCanary.ts` finishes cleanly under `EVAL_CONCURRENCY=1` + `SECRET_CANARY_CASE_TIMEOUT_MS=180000`.
    - Verify `build-cloud` retry reuses/cleans worktrees idempotently via `_ensure_build_worktree()` and logs heartbeats (`BUILD_HEARTBEAT_SECONDS=60`) without hitting the old 5-minute wall.

3. **Call-Tree Attribution, `caller_type` Hygiene & SSOT Pricing:**

    - Run `claude -p --model haiku --tools none "Reply OK"` and `llm-call --local --role tiny "OK"`: verify **zero new leaks into `caller_type: "interactive-gui"`**; verify `hook:*` children appear nested under their parent `omp-rpc` `CL-*` turn in `#/sessions` Call Tree.
    - Trigger a `workflow:{plan,build,verify}-cloud` stage via `agy-call --workflow` and confirm real resolved model name and token counts are recorded (via `stream-json` + `transcript.jsonl` `PLANNER_RESPONSE` backfill).
    - Call `GET /ui/telemetry/summary?range=7d` (cookie-only, `401` on Bearer): verify `cost_usd` is `$0.00` for `local` lane and `agy` Abo plan, `api_equiv_usd` is populated globally and on every bucket, missing models render as `(unreported)` (excluded from `unmapped_models[]`), and `pricing_meta` (`updated_at`, `stale`, `stale_after_days`, `unmapped_models`) renders cleanly on the `#/sessions` **`Estimated API Price`** KPI card.
    - Verify `local-router` `:21080/v1/models` reads rates exclusively from `~/.config/mypai/pricing.yml`, and run `pricing-check.yaml` (confirm read-only check never overwrites `pricing.yml`).

4. **Unified `/` Commands, Streaming TTY `principal-chat` & Steering:**

    - Verify `/help`, `/status`, `/mode`, `/ps`, `/board`, `/steer`, `/run`, and `/system` return identical deterministic results across **Signal**, **WebUI `#/chat`**, and **TTY `bin/principal-chat`**.
    - In `#/chat`: confirm leading `/` opens the keyboard-navigable autocomplete popover (`GET /ui/chat/commands`), responses render inline (`0` LLM), and the **Fullscreen Focus Mode** toggle (`Ctrl+Shift+F` / `Esc`) hides outer chrome (`100dvh`).
    - In TTY `bin/principal-chat`: confirm live SSE streaming deltas, channel provenance badges, `readline` `/` tab-completion (`GET /v1/chat/commands`), and graceful `Ctrl+C` (aborts turn without killing history).
    - In `#/sessions`: send a live steer via the explicit **`"Steer…"`** popover (`POST /ui/sessions/steer`), verify `401` on Bearer, `403` on missing CSRF / cross-origin, `400`/`404` on non-steerable targets (`agy:*`, `pulse`), and `session_steer` audit row in `principal_events`. Confirm live trace modals remain strictly `read_only: true`.

5. **Live PIM Activation, Degraded UX & Presence:**

    - Verify `local-pim doctor --json` passes green (zero secret echo) and `pim-sync-local` writes live `$LIFEOS_CWD/PIM/state/latest.json` using DAG-scoped secrets (`--skip-missing-secrets`).
    - Confirm `GET /v1/pim/summary` exposes strictly non-PII `degraded` + `error_sources` flags; simulate a missing/error source and confirm `#/pim` shows **`Degraded`** badge + alert banner (never disguising broken IMAP/CalDAV as `0 unread` or empty agenda).
    - Confirm `in_meeting_quiet_presence` activates on real events, clears automatically on calendar-degraded/stale snapshots (while surviving mail-only errors), formats `0m` reminders as `Starting now:`, and deduplicates midnight-rollover events.
    - Trigger `morning-brief` and `evening-review` and confirm both run least-privilege `local-pim recap --no-refresh` with zero PIM secrets.

6. **Work Board Ergonomics & Live Dogfooding Gate:**

    - In `#/board`: verify text/`WK-` search, sort selector, scope filter, whole-header click-to-collapse, inline `Promote` / `Approve Plan` / `Ship` / `Park` / `Resume` quick actions, and backlog `↑`/`↓` reorder (`POST /ui/board/reorder`).
    - Execute `1–2` real small `non_private` `ideas` cards end-to-end (`intake -> plan -> build -> verify -> ship`), verifying clean merge and zero alert spam on retries.

---

## PIM Activation & `local-pim doctor` Guide

`$LIFEOS_CWD/PIM/` is strictly local-only (`0700` dir, `0600` files, kernel-unmounted in cloud sandboxes).

1. **Generate read-only starter templates** (inside `local-lifeos` or host):

    ```bash
    local-pim init-templates
    ```

    Writes commented starter files under `$LIFEOS_CWD/PIM/config/` (`himalaya.toml` using Himalaya v2.2.1 `[accounts.primary.imap]` + `password = { cmd = "printenv PIM_IMAP_PASSWORD" }`, `pimsync.conf` enforcing `read_only`, `khal.conf`, `khard.conf`). Never overwrites existing files unless `--force` is passed.

2. **Populate provider settings & KeePassXC secrets:**

    - Edit the 4 files in `$LIFEOS_CWD/PIM/config/` with your IMAP/CalDAV/CardDAV endpoints.
    - Store credentials in KeePassXC matching `mypai.yml` (`PIM_IMAP_PASSWORD`, `PIM_CALDAV_PASSWORD`, `PIM_CARDDAV_PASSWORD`). Note: in Dagu, PIM credentials are scoped **only** inside `workflows/dagu/dags/pim-sync-local.yaml` (`secrets:`), never in `base.yaml`.

3. **Run `local-pim doctor` (zero secret echo):**

    ```bash
    local-pim doctor
    local-pim doctor --json
    ```

    Checks host binaries (`himalaya`, `pimsync`, `khal`, `khard`), config presence and read-only policy compliance, KeePassXC env-var boolean availability (never prints values), last snapshot age/degraded warnings, and Gateway `/v1/pim/summary` reachability.

4. **Run live sync & inspect:**

    ```bash
    local-pim sync --skip-missing-secrets --json
    local-pim snapshot --json
    local-pim recap --style detailed --no-refresh --mail-limit 10
    ```

    Then open `http://127.0.0.1:22085/ui#/pim` to confirm real Agenda, Mail, Contacts, and (if degraded) clear per-source error banners.

---

## Troubleshooting Runbook

| Symptom | Check / Cause | Fix |
| :--- | :--- | :--- |
| **`#/pim` shows `Degraded` or `Calendar Error` / `Mail Error`** | Partial sync failure, expired KeePassXC secret, or invalid Himalaya/pimsync config. | Run `local-pim doctor --json` inside `local-lifeos` (or via `session:lifeos-ops`); check `pim-sync-local` logs in Dagu (`:22080/dagu`). |
| **`PromptProcessing.hook.ts` slow (`>10 s`)** | Hook hitting dGPU `chat` (`concurrency=1`) instead of iGPU `tiny`. | Confirm `OmpHooksBridge.ts` sets `LIFEOS_HOOK_MODEL="tiny"` / `LIFEOS_TOOLS_MODEL_EFFORT="off"` and `local-tiny.service` (`:20081`) is active. |
| **`tool-failures.jsonl` shows `"unknown error"`** | Stale deployed `OmpHooksBridge.ts` or missing error payload. | Redeploy via `gateway_system_upgrade(target="mypai")` and run `make bridge-test`. |
| **`lifeos-security-hygiene` fails in `secret_canary`** | Single-slot Strata unreachable or tail-case timeout. | Verify `:21080/v1/models` health; confirm `EVAL_CONCURRENCY=1`, `SECRET_CANARY_CASE_TIMEOUT_MS=180000`, `timeout_sec: 1800`. |
| **`build-cloud` fails with `git worktree add` collision** | Stale partial worktree on retry. | Ensure updated `board_stage.py` (`_ensure_build_worktree()`) is deployed; inspect `git worktree list` and run `git worktree prune` if needed. |
| **`POST /ui/sessions/steer` returns `401` or `403`** | Bearer token sent instead of UI cookie (`401`), or missing `X-CSRF-Token` / cross-origin (`403`). | Call from authenticated same-origin WebUI session with CSRF token (or use `/steer` on Signal / TTY / `POST /v1/chat/turns`). |
| **`local-router` `:21080/v1/models` or `#/sessions` shows stale/unmapped pricing warning** | `config/pricing.yml` `updated_at` older than `stale_after_days` (`90d`), or new cloud model missing a rule. | Run `python3 -m mypai.pricing check --fetch --json`, review proposed diff, update `config/pricing.yml`, and upgrade via Gateway. |
| **`*-secrets.service` fails after reboot** | KeePassXC locked past `secrets_wait_unlock` (`120s`). | Unlock KeePassXC, then run `sandbox-ctl secret-export mypai --all --refresh` (or restart failed unit). |
| **Signal silent or disconnected** | `mypai-signal-cli` SSE drop or expired account link. | Run `signal-ctl status`, `signal-ctl test`, and `journalctl --user -u mypai-signal-cli -n 50`. |
| **Pulse `:31337/healthz` returns `503`** | Observability static export missing after LifeOS upgrade. | Run `cd ~/.claude/LIFEOS/PULSE/Observability && bun install && bun run export`, then restart `mypai-pulse.service`. |
| **`MergeSettings` refuses to overwrite `~/.claude/settings.json`** | Manual edit to derived `settings.json`. | Move edits into `USER/CONFIG/settings.user.json` using `{ "__merge": "append", "values": [...] }` and restore `settings.json` from backup / `InstallAll.ts`. |

---

## Recording Results

Capture timings and anomalies in the commit/PR message, not in ad-hoc handoff files. Baseline reference timings: cold wake `~12.7 s` Turn 1, warm text turns `~3–5 s`, image turn `~17 s`, `/status` `~1.2 s`, lightweight `tiny` hooks `<3 s`. Flag regressions greater than `2x` and add a check to this page whenever a live bug is discovered.
