# Operations, Live E2E Battery & Troubleshooting

Operational runbook and cumulative live E2E regression gate (**Milestones 0 → 23**) proving MyPAI end-to-end from the Principal's perspective across the **OKLCH 2D Spatial Console (`:22085/ui`)**, the **unified `mypai@mypai` GNOME Shell 51 extension & Console (`Super+Shift+<`, `Bauchbinde`, MPRIS+)**, the **Zero-Wait Signal Companion**, **6-channel local audio**, **`omp` `v19.9.1` / `lifeos`**, and **Antigravity (`agy` / `mypai-agy-ops`)**. Includes the **Gateway Sole PIM Vault Guide** and common troubleshooting recipes.

Offline gates run first (`make all && make docs && make e2e`); this page covers live verification and day-to-day operations.

> **Cumulative regression gate:** Always run the full battery (Parts 0 → 23), not just the area you changed. Ask the Principal to keep a `lifeos` terminal open (Part 3) and be available on Desktop + Signal for Parts 4–23.

---

## Live E2E Test Flow

```mermaid
sequenceDiagram
    autonumber
    actor P as Principal (WebUI 50/50 · Console · Signal)
    participant AG as Antigravity GUI (token:admin)
    participant MCP as Single mypai MCP (bin/mypai-mcp)
    participant GW as Gateway :22085
    participant LO as lifeos / principal-chat
    participant DA as Dagu v2.32.1 :22080

    AG->>MCP: Parts 1-2 - /v1/mcp/capabilities, role tokens, mount isolation
    AG->>LO: Part 3 - GatewayMeshHub send_peer sync, async, delayed
    AG->>GW: Part 4 - Inform/Ask/Approval + token:desktop-bridge 403
    GW-->>P: Console LED, Desktop banner, Signal receipts & reactions
    P->>GW: Parts 5-21 - 50/50 UI, 19 / commands, Watchdog, Weekly Rollups
    GW->>DA: 7 queues, 27 DAGs (incl. personal-signal-ingest, personal-checklist-hitl)
    DA-->>GW: DecisionEngine, HitlBridge, telemetry + 2y weekly rollups
```

---

## Prerequisites

1. **Stack up:** `systemctl --user is-active mypai.target mypai-io.target mypai-core.target mypai-workflows.target local-inference.target mypai-agy-ops.service mypai-desktop-bridge.service mypai-console.service` all `active`, including `mypai-dagu-local.service`, `mypai-dagu-cron.service`, `local-router.service`, `local-chat-strata.service`, `local-tiny.service`, `local-embedding.service`, `local-fim.service`, `local-stt.service`, and `local-tts.service`; Row 5 (`Host`) shows all 5 daemon LEDs green.
2. **GNOME 51 extension & KeePassXC:** `gnome-extensions info mypai@mypai` is `ACTIVE`; KeePassXC unlocked and `signal-ctl test` green.
3. **Antigravity connected:** Started via `antigravity` wrapper (`mypai` sandbox), single `mypai` MCP (`bin/mypai-mcp`) connected with `token:admin` (`35` tools).
4. **Live peer & desktop:** A terminal `lifeos` (or `omp`) session open; phone with Signal; desktop unlocked.

---

## Part 0: Offline & Config Baseline

| Check | Command | Expect |
| :--- | :--- | :--- |
| Full CI suite | `make all` | green (`format`, `lint`, `typecheck`, `ts-typecheck`, `web-check`, `web-test`, `test` via `pytest -n auto` ~10s, `bridge-test`) |
| Isolated Postgres tests | `make test-pg` (`tests/test-pg.sh`) | green against `mypai_gateway_test` (`001`–`019`) |
| 4-Layer GUI E2E | `make e2e` (`make web-e2e`, `make console-e2e`, `make gnome-e2e`) | green (Layers 1–3 mirrored in GitHub Actions CI; `0` `axe-core` critical violations) |
| Docs + Mermaid gate | `make docs` | `mkdocs build --strict` 0 warnings + `tests/contracts/test_docs_mermaid.py` green (`<5s`, all active Mermaid blocks `<= 9`) |
| Sandbox & confinement | `pytest tests/unit/test_sandbox_ctl.py tests/unit/test_sandbox_confinement.py tests/unit/test_sandbox_manifests.py tests/unit/test_local_router.py` | green |
| Dagu DAGs | `dagu validate config/workflows/dags/*.yaml` | all **27** valid |
| LifeOS overlay | `bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check` and `lifeos-overlay.ts --privacy-scan` | `issues=0`, `0 hits` |
| Shell | `shellcheck bin/*` | clean |

---

## Cumulative Live E2E Battery (Parts 1 → 22)

### Part 1: Single Role-Gated `mypai` MCP & `xberg` Extraction

1. `mypai:list_media_models` returns active logical/physical router models; `mypai:extract_document` extracts clean text/metadata from a local sample under `~/agent-shared/` with zero cloud calls.
2. `mypai:principal_gateway_health` returns `ok: true`, `db: true`, `sse_connected: true`.
3. `mypai:dagu_read {"target": "dags"}` lists all **27 canonical DAGs** (19 scheduled/on-demand/optimization/ingest/HITL incl. `personal-signal-ingest`, `personal-checklist-hitl`, `board-dedup-triage`, `hillclimb-local`, `morning-brief`, `evening-review`, `pricing-check`, `pim-sync-local`, `hitl-smoke`, plus 8 Work Board stage DAGs). Confirm `dagu_read(target="runs")` rejects `name`/`perPage` cleanly.
4. `mypai:peers_policy` reports `role="admin"` (`35` tools via `GET /v1/mcp/capabilities`).

### Part 2: Gateway-Owned Mesh Visibility, Aligned CLIs & Mount Isolation

1. `mypai:list_peers` shows Gateway-owned `daemon.sock` peers (`antigravity-bridge`, terminal `lifeos`, `session:principal-chat`, `session:lifeos-ops`) with **zero duplicate `interactive-terminal` `pid:<N>` child rows** for gateway-managed sessions.
2. `omp-call --cloud --lifeos -p "test"` fails closed immediately; `omp-call --local --ephemeral`, `omp-call --local --lifeos --ephemeral`, and `agy-call --ephemeral` run cleanly capped to `token:limited` (`9` tools) with `MYPAI_PRINCIPAL_ROUTING=0`.
3. `~/agent-private/lifeos` is **unmounted/absent** in `antigravity-gui`, `headless-agy`, and `mypai-dagu`, and **mounted/readable** in `local-lifeos`, `mypai-dagu-local`, and `mypai-dagu-cron`. Confirm `session:agy-ops` stays `enabled: false` inside `lifeos`-mounted `mypai-gateway`.

### Part 3: Antigravity ↔ Terminal `lifeos` Messaging

Verify sync (`send_peer` with default `mode="prompt"`), async (`read_inbox`), and 5 s delayed peer-initiated packet delivery — each reports `outcome: "woken"` or equivalent delivered state. Confirm `session:lifeos-ops` resets cleanly between unrelated callers or `>32k` ctx.

### Part 4: Principal Informs, Approvals, Questions, TTS & `token:desktop-bridge` Boundary

1. `principal_inform` renders Signal abstract above fold + `||spoiler||`, and clean GNOME two-state banner (Freedesktop symbolic icon, zero color-circle emojis, zero `Inference: <model>` labels).
2. `principal_inform` with `voice_text` synthesizes DE/EN audio (`:21080/v1/audio/speech`, `kokoro-onnx`) and delivers a playable Signal audio note.
3. Normal approval resolves once across WebUI/Console, Desktop banner, Signal `👍`/`👎`, swipe-reply `y`, `/ok <n>`, and `/no <n>`.
4. `risk=high` enforces `urgency="urgent"`, `cc_both`, rejects bare `y`, and is never auto-approved by `DecisionEngine`.
5. `principal_ask_question` (single, `allow_multiple`, free-text) round-trips cleanly.
6. `mode=async` delivers via `callback_url`; `/dnd` queues normal informs quietly without auto-flush on exit.
7. **Token-role boundary:** `token:admin` / `token:coordinator` / `token:peer` return **HTTP `403`** on `token:desktop-bridge` callback routes (`/v1/approvals/<id>/resolve`, `/v1/asks/<id>/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`), while `token:desktop-bridge` succeeds there (`principal_verified=True`).

### Part 5: Unified Chat, Multimodal & `/system upgrade`

1. Signal text turn shows `✓✓` read receipt, typing indicator (or single editable `⏳ Working…` on long turns), and direct single-turn reply.
2. Mid-turn message steers (`👀`); `/queue <msg>` queues follow-up; Priority-0 `xxx` / `/stop` aborts immediately and purges pending queues.
3. Voice note (`:21080/v1/audio/transcriptions`), image + caption, and Syncthing `~/device/inbox` drop (4 s debounce) all succeed.
4. `/update` (and `/status`) responds deterministically (`0` LLM); `/run` lists the 7-queue DAGs.
5. `/system upgrade mypai` (or `POST /v1/system/upgrade` with `token:admin`) runs preflight, SHA-256 `preflight_digest`, `HIGH-RISK` approval, detached `mypai-sysop-*` upgrade, and completion inform.
6. `/close` stores summary (`has_vec=true`) and returns `session:principal-chat` to `standby` (`0 MiB`).

### Part 6: Scheduled & On-Demand Dagu `v2.32.1` Workflows

1. Run `multimodal-ingest` via `mypai:dagu_execute` (`start`) and watch with `mypai:dagu_watch`; verify clickable `http://127.0.0.1:22085/dagu/...` link.
2. Verify `cron-local` (`mypai-dagu-cron`) and `exec-local` (`mypai-dagu-local`) never starve behind GPU runs.

### Part 7: `DecisionEngine`, Routing & Safety Floor

1. `policy-judge` (`tool_agent`, `read,grep,glob` only, tightened schema) and `review-judge` (`max_tokens: 8192`, relaxed schema + retry) return strict JSON verdicts (`approve`, rule-backed `ask`, `escalate_human`, `escalate_high_risk`), persisting in `decision_audit`.
2. `risk_level="high"` always bypasses `delegate` mode; `when_presence: [afk, dnd]` fails closed on `terminal_escalate` and non-high-risk `workflow_human_gate`; judge timeout escalates to Principal.

### Part 8: Services & Suspend/Resume Resilience

1. `systemctl --user restart mypai.target` brings all units `active` (zero `stop-sigterm` shutdown kills) and reconnects Signal SSE (`Last-Event-ID`).
2. After S3 suspend/resume, `*-secrets.service` (`RemainAfterExit=yes`) preserves RAM-only `%t/sandbox-ctl/*.env` and Strata `v0.2.44` reclaims cleanly via `strata-sleep-hook` (`SIGUSR1` `CLEAR_CACHE`).

### Parts 9–20: Cumulative Infrastructure, Inference, LifeOS, Telemetry, Pricing & PIM

- **Confinement & `local-inference`:** `sandbox-ctl render` confirms zero real-`$HOME` config/state mounts; `local-tiny`/`-embedding`/`-fim` keep `0 MiB` dGPU VRAM (`Vulkan0`); `local-stt` (`sherpa-onnx`) and `local-tts` (`kokoro-onnx` DE `df_victoria` / EN `af_heart`, `OMP_WAIT_POLICY=PASSIVE`) run on CPU; `silero_vad.onnx` active; `WS /ui/voice/realtime` enforces cookie + CSWSH `Origin` before accept; `bench_fim.py` and `bench_working_spec.py --mode live` stay within [Working Specification](sandbox-and-topology.md#working-specification-performance-envelope).
- **Hooks, Persona & Overlay:** `PromptProcessing.hook.ts` and `MicroIntegrity.hook.ts` run on iGPU `tiny` (`<3 s`); `OmpHooksBridge.ts` captures real redacted `PostToolUseFailure` errors, appends native `grep`/`glob` hints, defaults `LIFEOS_FOLLOWUP_MODEL=off`, and honors `ctx.getApprovalMode()`; `lifeos-overlay.ts --privacy-scan` returns `0 hits`; `PERSONA.local.md` is `0600` and `--local`-only; Pulse HTTP hooks (`/hooks/{skill-guard,agent-guard}`) return `200`; `SkillCatalogExtension.ts` hides cold skills (`find_skills <2 ms`); `agy-hook` tracks `CL-<conversation_id>` with zero prompt reads.
- **Work Board, `HitlBridge`, Telemetry & Pricing:** `hitl-smoke.yaml` push-back rewinds with `expectedIteration`; `board_merge` returns `409` on `private_required -> non_private`; `diff.html` returns `403` on escaping paths; `verify-local` runs `Review.ts proofs` cleanly; `build-cloud` uses idempotent `_ensure_build_worktree()` + heartbeats; `GET /ui/telemetry/summary?range=7d` returns `$0.00` local/`agy` `cost_usd`, read-time `api_equiv_usd`, `(unreported)` legacy models, and `pricing_meta` from SSOT `config/pricing.yml`; `pricing-check.yaml` runs read-only.
- **PIM & Bio-Feedback:** `local-pim doctor --json` passes green (zero secret echo); `pim-sync-local` writes live `$LIFEOS_CWD/PIM/state/latest.json` with DAG-scoped secrets (`--skip-missing-secrets`); `GET /v1/pim/summary` exposes non-PII `degraded`/`error_sources`; `in_meeting_quiet_presence` filters cancelled/free events and clears stale meeting state; `GET /ui/pim` & `GET /ui/biofeedback` return `401` on Bearer; `/v1/mood*` returns `404`.
- **AUR `mypai-git`:** `makepkg` + `namcap -i` clean, zero `/usr/bin/{omp,agy,codex}` conflicts, monotonic `vercmp > 0`, isolated venv `make ci` green.

---

### Part 21: Milestone 21 Permanent Acceptance Checks

1. **Six Role-Bound Tokens & Single `mypai-mcp`:**

    - Verify `GET /v1/mcp/capabilities` returns exact tool counts per token role (`admin`: `35`, `coordinator`: `33`, `peer`: `27`, `limited`/ephemeral: `9`).
    - Verify cross-role rejection: `token:peer` and `token:coordinator` receive `403` on `/v1/system/{upgrade,restart}`; `token:admin` receives `403` on `token:desktop-bridge` callbacks (`/v1/ui/tickets`, `/v1/approvals/{id}/resolve`); arbitrary role headers have zero effect; `sanitize_child_gateway_env()` strips `MYPAI_TOKEN_*` from spawned child processes.
    - Test new MCP tools `desktop_play_sound` and `desktop_mpris` (confirming `mypai-gateway` keeps `audio: false` and `dbus: false` via `desktop-bridge.sock`).

2. **Single-Origin Cookie-Only `/pulse/*` & `/dagu/*` Proxies:**

    - Confirm `GET /pulse/` and `GET /dagu/` return **`401`** on any Bearer token (`token:admin` included) and **`200`** with a valid Principal UI session cookie (`X-Pulse-Token` and Dagu Basic Auth injected server-side, Next.js `/pulse` assets & WS/SSE streaming cleanly).
    - Confirm `DAGU_AUTH_BASIC_*` is absent inside `antigravity-gui`, `headless-agy`, and `local-lifeos` sandboxes; verify `POST /v1/workflows/change` rejects cloud specs referencing `lifeos=true` or private paths.

3. **Host-Brokered Privileged Ephemeral Workers (`sandbox-ctl run --secret`):**

    - Request a pre-declared profile (`git-push`, `gh-pr-merge`, or `web-task` from `src/mypai/privileged_profiles.py`) via `POST /v1/privileged/run` or `mypai:privileged_run`.
    - Confirm unknown profiles or raw `kpxc://` URIs are rejected (`400`/`403`), valid requests require `HIGH-RISK` `cc_both` approval with SHA-256 TOCTOU digest verification, execution runs inside a transient `mypai-priv-<uuid>.service` unit (valueless `--setenv=KEY`, `ProtectProc=invisible`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`), output scrubs secret values, and zero transient files remain after exit.

4. **Legacy GNOME 51 Console Check (superseded by Part 22 `mypai@mypai` / `Super+Shift+<`):**

    - Verify `mypai-console.service` authenticates via ephemeral `WebKit.NetworkSession` + `/v1/ui/tickets` (zero Bearer in DOM), loopback-only navigation (`xdg-open` for external links), and loopback-only microphone permission grant.

5. **Whole-WebUI 50/50 Consolidation, Formal Watchdog & 2-Year Weekly Rollups:**

    - Open `:22085/ui`: confirm default route is `#/chat` (`#/attention` and `#/activity` redirect to `#/chat`), zero top header chrome (`BottomDock` only), and zero retired components (`HeaderBar`, `AttentionView`, `HostDrawer`, `SessionLiveModal`, `BoardCardDetailModal`).
    - In `#/chat`: verify `/` autocomplete `Tab`/`Enter` selection, `0`-LLM `action_resolution`/`inform_ack` timeline fold-ins, auto-collapsing `Tools (4) | Thinking`, `Plan`/`Diff & Proofs`/`Form` overlays, and Friction toggle (`GET/PATCH /ui/preferences`, replacing retired `GET/POST /ui/chat/settings`).
    - In `#/board`: verify 50/50 Pipeline Queue + 5-tab Inspector (`Alt+1..5`) + `⤢ Fullscreen` (`Alt+F`).
    - In `#/pim` & `#/bio`: verify side-by-side 50/50 layout, zero-value/zero-filename hygiene, and `POST /{v1,ui}/biofeedback/checkin`.
    - In `#/sessions`: verify formal lifecycle badges + Two-Stage Stall Watchdog, docked `SessionLivePane` with server-gated inline Steer & `POST /ui/sessions/abort`, and **`Weekly (2y)`** (`GET /ui/telemetry/weekly?weeks=104`, ISO `Mo–So`, Gateway + `local-router` side-by-side in `Alt+F`).
    - Press `Alt+R` (`Host & Presence`): verify all 7 live Presence signals, inline MPRIS controls (`POST /ui/host/media`), 3-state theme switcher, and `/dagu/` + `/pulse/` links.

6. **Core Signal Companion Upgrades & `ConversationStarter`:**

    - Read an unread Signal message and verify `✓✓` read receipt silently sets `read_at`, cancels unread-timeout escalation, and emits SSE `chat_read_receipt`.
    - Exercise `/update`, 0-arg `/approve` stepper, `/askme`, `/wish`, `/bio`, and `/friction [on|off]`; test actionable reactions (`👍` + `✅` ack, `👎` 1-line note prompt, `🔍` plan/`diff.png`+`diff.html`, `⏸️`, `⏭️`, `❓`, `📌`, `👀`, `1️⃣`–`4️⃣`, `↩️`), deterministic `1,2,4 <note>` & `adjust:` swipe-replies, and Priority-0 `xxx` instant queue-purge stop.
    - Trigger `morning-brief` or `evening-review` and verify `POST /v1/chat/starters` (`2h` surface continuity, desktop toast only without unsolicited Console pop).

7. **LifeOS Reconciliation, `local-router` Resilience & Bug Sweep:**

    - Verify `LIFEOS/TOOLS/lib/TranscriptSource.ts` reads native `omp` sessions first, `LIFEOS/TOOLS/Inference.ts` calls `:21080/v1/chat/completions` directly (zero `claude` CLI process), `SecretCanary.ts` & `AgentJob.ts` pass `make overlay-test`, and `work_redact.py` strips PII/secrets on non-private Work Board cards.
    - Validate `board-dedup-triage.yaml` (non-destructive `AK-` merge proposal) and `hillclimb-local.yaml` (`exec-local`, `AP-` winning diff submission), plus `VERIFY_STOP_REASONS` in `verify-{local,cloud}.yaml`.
    - Verify `local-router` `:21080`: `GET /v1/usage/weekly?weeks=12`, `GET /v1/usage/audit?exclude_service=fim&limit=200`, `httpx.TimeoutException` -> `504`, client disconnect -> `499`, saturated `fim` fast-shed -> `429`, Zed `"mode": "subtle"`, and `review-judge` `max_tokens: 8192`.
    - Verify GSConnect call end clears `IN CALL` reliably (`python3 -m mypai.desktop.gsconnect --check`), and run `python3 benchmarks/bench_pipeline_cost.py --dry-run`.

---

### Part 22: Milestone 22 Permanent Acceptance Checks

1. **Isolated Non-Private `mypai-agy-ops` Sandbox (`session:agy-ops`):**

    - Confirm `mypai-agy-ops.service` is `active` under `mypai-core.slice` with **zero `mounts.private`** (`~/agent-private/lifeos` absent inside sandbox), `dbus-secrets.sock` mounted, `token:peer` `MYPAI_GATEWAY_TOKEN`, and pre-bound `0600` `$XDG_RUNTIME_DIR/mypai/agy-ops/agy-ops.sock`.
    - Verify `mypai:list_peers` lists `session:agy-ops` reachable via `RemoteSocketSession` without spawning `agy` inside `lifeos`-mounted `mypai-gateway`.

2. **Unified `mypai@mypai` GNOME Shell 51 Top Bar & 7 Locked Global Hotkeys:**

    - Confirm `gnome-extensions info mypai@mypai` is `ACTIVE` (and legacy `mypai-console@mypai` & `tray.py` are absent).
    - Verify left-aligned `myinfo` displays reclaimable-free RAM (`MemAvailable + ZFS ARC reclaimable`), iGPU/dGPU remaining GiB with inverse remaining-% color ramp, hideable Activities button, and auto-pause on screen lock; verify right-side cluster shows zero-PII `MP LED · live tok/s · active agents · AP/AK` badges and native `Main.messageTray` boolean call detector.
    - Press **`Super+Shift+<`** (central Console toggle, `<30 ms`), **`Super+Shift+Y`** (Half↔Full mode), and verify all 7 locked German ISO QWERTZ globals (confirming `Super+Shift+{W,D,X}` are unbound).

3. **2D Spatial Console, Half/Full Mode, Focus Halo, Searchable `/hotkeys` & Zero-Flat-Input Modals:**

    - Verify 5 vertical rows (`Sessions ↑ Chat ↓ Board ↓ PIM+Bio ↓ Host`), `Alt+Shift+F`/`f` Half (`50%`) ↔ Full (`100%`) toggle, `Alt+Shift+H` Focus Halo toggle, and `?`/`/hotkeys` searchable modal filtering chords and descriptions.
    - In `#/board`: confirm zero flat `Decision note` text box, remembered sub-tab across cards, and keyboard-first `BoardActionModal` (`Enter` confirms, `Esc` cancels) for `Verify`, `Replan Fresh`/`Extend`, and `Merge` Target↔Source swap.

4. **Auto-Decision Work Board (`Verify Still Applicable`, `Verify-Before-Merge`, `Replan Fresh`, `_cleanup_card_resources()`):**

    - Run `POST /v1/board/cards/{id}/verify-applicable` (and `/board verify`): confirm `llguidance` `json_schema` strict output, `obsolete+high` auto-archive with restore, `partially_valid+high` in-lane rewrite, and `medium/low` annotate & park.
    - Confirm `board-dedup-triage.yaml` runs `verify-all` before dedup, `Replan Fresh` / `request-changes` work from `approved_to_ship`, and `delete`/`merge`/`replan-fresh`/`ship` leave **zero** orphaned worktrees, `board/<id>` branches, or `<work_root>/<card_id>/` dirs.

5. **Recursive Call-Tree Telemetry, Hook ROI, `omp v19.9.1` & `llguidance`:**

    - Query `GET /ui/telemetry/tree/{call_id}` (and `401` on Bearer) + `GET /ui/telemetry/roi` (showing `hook_roi` & `get_context_breakdown`), `GET /v1/telemetry/turns?root_session_class=interactive-terminal`, and weekly `anomalies`/`by_root_session_class`.
    - Confirm `agy-hook` emits session root `CL-<cid>` + per-turn child spans `CL-<cid>-t<N>`, `omp v19.9.1` carries `tool_approval_requested` `input`/`source`/`masked` + `tool_call_final` veto, and `local-chat-strata` runs `Strata v0.2.48` + `python-llguidance 1.11.0-1`.

6. **Zero-Wait Signal Choreography & Decoupled `0`-LLM BioFeedback (`body.jsonl`):**

    - Send a plain Signal message: confirm `0ms` `✓✓` + typing → `3.0s` minimal `⏳` → `8.0s` `⏳ Thinking…` → tool edit (`>= 2.0s` throttle) → steer `👀` → in-place `(edited)` reply (`0 DELETED`) + quiet `noUrgent` pending-decisions micro-notice.
    - Log via Signal `/bio +2 b1 neck test`, voice-note bodyscale parse, `#/bio`, and `POST /v1/biofeedback/log`: verify `$LIFEOS_CWD/USER/STATE/body.jsonl` appends with `0` LLM calls and Bearer `POST /v1/biofeedback/log` returns strictly non-PII `summary` (no 14-day snapshot).

7. **Zero-Polling Wakes & Bounded Retention:**

    - Verify `POST /internal/workflows/hitl/wake` and `POST /internal/board/wake` fire via `board-stage wake` in `base.yaml`, `hitl-smoke.yaml`, and all 8 Work Board stage DAGs (zero raw `curl`), `lifeos-cost-aggregation.yaml` is scheduled nightly (`15 3 * * *`), and `local-router` SQLite enforces `request_events` `30d` / `daily_aggregates` `90d` retention.

---

### Part 23: Milestone 23 Permanent Acceptance Checks

1. **Reconsolidated Layout, Single `bin/mypai` CLI & Engine-Agnostic Inference:**

    - Verify legacy directories (`web/`, `workflows/`, `desktop/`, `tools/`, `types/`, `.zshrc`) and all 12 retired binaries (`principal-{inform,ask,approval}`, `board-stage`, `lifeos-{signal-harvest,state-prune}`, `local-pim`, `sherpa-stt-ctl`, `kokoro-ctl`, `mypai-feedback`, `mypai-hotkey-setup`, `mypai-ui-open`) are absent.
    - Verify `bin/mypai` (`26` total binaries in `bin/`), `local-stt`, `local-tts`, and `local-media models --quiet` work cleanly; verify zero raw HTTP (`urllib`/`fetch`/`curl`) remains across all **27 DAGs**.

2. **8-Token Cryptographic Local-vs-Cloud Split & Sole Gateway PIM Vault:**

    - Verify `GET /v1/mcp/capabilities` returns exact counts: `admin` `47`, `coordinator` `45`, `peer` `38`, `admin-cloud` `36`, `dagu-internal` `31`, `peer-cloud` `27`, `desktop-bridge` `9`, `limited`/ephemeral `9`.
    - Verify `token:admin-cloud` and `token:peer-cloud` receive HTTP **`403`** on `/v1/pim/*`, `/v1/chat/{turns,stream,starters}`, `/v1/voice-notes`, `/v1/biofeedback/{checkin,log}`, presence mutations, private sessions/attachments/plans/cards, `personal-*` DAGs, and `hotrun-omp-real-home`; verify `token:limited` receives `403` on `/v1/overview` and `/v1/workflows/*`.
    - Verify `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` are absent from `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos`, and `pim-sync-local.yaml`, and confirm `mypai pim status` reads cleanly from Gateway's sole vault (`ImapBackend`/`CalDavBackend`/`CardDavBackend`, zero SMTP send/delete).

3. **4-Layer GUI E2E Pyramid & OKLCH Console/WebUI Overhaul:**

    - Run `make e2e` (Playwright WebKit + `axe-core`, GTK4+WebKitGTK 6.0 headless `weston`, headless GNOME Shell 51); verify `0` `axe-core` critical violations and fresh OKLCH screenshots in `docs/images/*.png`.
    - Verify `<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5` everywhere, `Alt+1..5` in `mypai-console`, focused composer `PgUp`/`PgDn`, collapsed `Shipped` separate from `Parked`, race-free card delete, pinned Lifecycle Header + 4 remembered Card Detail sub-tabs, and `Host | Presence & Config` backed by `GET/PATCH /ui/preferences` (confirm retired `/ui/chat/settings` returns `404`).

4. **Unified Live Visibility (`mypai-gateway` Roster & Dagu Parity):**

    - Verify `mypai-gateway` appears as a live Roster entity in `#/sessions` with active count, RAM-only trace inspection (`GET /ui/sessions/live/gateway`), and abort (`POST /ui/sessions/gateway/abort/{call_id}`).
    - Trigger a Dagu run and verify `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` renders structured `active_calls[]`, linked `CL-*` Call-Tree, and `local-router` requests alongside step stdout/stderr logs.

5. **Host Control Plane (`Bauchbinde`, MPRIS+, Desktop Dedup):**

    - Test `mypai:desktop_banner` / `POST /v1/media/desktop-banner`: confirm smooth click-through lower-third banner auto-pauses in DND/calls/lock/fullscreen and rejects files outside `$HOME` or `>256 KiB`.
    - Verify `desktop_mpris` multi-player selection & allowlisted default player auto-launch; verify `mypai-console --open-browser` opens the default browser cleanly with a single-use launch ticket.

6. **Settle/Batch Personal Signal Ingestion, 6-Channel Audio & `local-fim` Pause:**

    - Run `mypai ingest status` and `mypai ingest scan --dry-run`; confirm `syncthing.py` is deleted, `InstantDropWatcher` monitors only `~/device/*/audionotes` + `~/device/inbox`, and running Syncthing (`:8384`) has no overlapping parent `~/device` whole-dir share.
    - Verify Ch. 4 (`device_audionotes`) emits zero per-item `Bauchbinde`/Signal spam, Ch. 2 (`Super+Shift+E`) handles multi-intent utterances, and `LOCAL_ADDITIONS.local.md` stays `0600` local-only.
    - Verify `local-fim` is disabled (`enabled: false`), `local-tiny` `16k` overflow escalates to `chat` (`X-MyPAI-Fallback-From: tiny`), benign `499` aborts are excluded from error totals, and `python3 benchmarks/bench_audio_igpu.py --mock` exits cleanly.

---

## PIM Activation & `mypai pim` Vault Guide

`mypai-gateway` is the **sole PIM runtime and secret vault** (`ImapBackend`/`CalDavBackend`/`CardDavBackend` owning `~/agent-private/pim/state/latest.json` and `pim_audit_log`/`pim_cache_state`). `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` are mounted **exclusively** into `mypai-gateway` (zero `PIM_*` secrets in Dagu or agent sandboxes).

1. **Create KeePassXC secrets & grant first-access Remember:**

    Always pair `sandbox-ctl secret add` with an interactive `sandbox-ctl secret get ... >/dev/null` so KeePassXC prompts once and you can tick **Remember** before systemd `*-secrets.service` units resolve them non-interactively:

    ```bash
    sandbox-ctl secret add "kpxc://mypai/mypai@gateway-pim-imap.localhost" --generate 32
    sandbox-ctl secret get "kpxc://mypai/mypai@gateway-pim-imap.localhost" >/dev/null
    ```

    Repeat for any new `kpxc://` token/secret entry (for example `MYPAI_TOKEN_ADMIN_CLOUD`, `MYPAI_TOKEN_PEER_CLOUD`, or `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD`).

2. **Check Gateway PIM vault status & sync:**

    ```bash
    mypai pim status --json
    mypai pim sync --json
    mypai pim mail list --limit 10
    mypai pim cal list
    mypai pim contacts list
    ```

    Then open `http://127.0.0.1:22085/ui#/pim` (`F3`) to confirm Agenda, Mail (read/draft/move/flag — zero SMTP send, zero delete), Contacts, and explicit `Degraded` banners if any source fails.

---

## Troubleshooting Runbook

| Symptom | Check / Cause | Fix |
| :--- | :--- | :--- |
| **Console fails to open on `Super+Shift+<`** | `mypai-console.service` inactive or GNOME Shell 51 extension disabled. | Run `systemctl --user status mypai-console.service` and `gnome-extensions enable mypai@mypai`; verify `token:desktop-bridge` ticket mint in journal. |
| **`session:agy-ops` unreachable** | `mypai-agy-ops.service` inactive or socket permissions mismatched. | Run `systemctl --user status mypai-agy-ops.service` and verify `$XDG_RUNTIME_DIR/mypai/agy-ops/agy-ops.sock` is `0600`. |
| **`/pulse/*` or `/dagu/*` returns `401`** | Bearer token sent instead of Principal UI session cookie. | Open `:22085/ui` in browser (or Console) and sign in via UI cookie; agents reach Dagu strictly through `bin/mypai-mcp` → `/v1/workflows/*`. |
| **`mypai` MCP missing expected tools** | Sandbox carries a lower-role `MYPAI_GATEWAY_TOKEN` or `AGY_EPHEMERAL=1` is set. | Inspect `GET /v1/mcp/capabilities` with the active token; verify role token assignment in `mypai.yml`. |
| **`#/pim` shows `Degraded` or `Calendar Error` / `Mail Error`** | Partial sync failure, expired KeePassXC secret, or unreachable IMAP/CalDAV/CardDAV server. | Run `mypai pim status --json` and inspect `mypai-gateway` journal logs (backend errors are scrubbed; zero secrets printed). |
| **`PromptProcessing.hook.ts` slow (`>10 s`)** | Hook hitting dGPU `chat` (`concurrency=1`) instead of iGPU `tiny`. | Confirm `OmpHooksBridge.ts` sets `LIFEOS_HOOK_MODEL="tiny"` / `LIFEOS_TOOLS_MODEL_EFFORT="off"` and `local-tiny.service` (`:20081`) is active. |
| **Zed FIM returns `429`/`504` or unavailable** | `local-fim` is paused (`enabled: false`) in M23 to free iGPU headroom for audio benchmarks. | Keep `"mode": "manual"` in `config/zed/settings.example.json` if re-enabled later, and verify `:21080/v1/usage/audit?service=fim`. |
| **`lifeos-security-hygiene` fails in `secret_canary`** | Single-slot Strata unreachable or tail-case timeout. | Verify `:21080/v1/models` health; confirm `EVAL_CONCURRENCY=1`, `SECRET_CANARY_CASE_TIMEOUT_MS=180000`, `timeout_sec: 1800`. |
| **`POST /ui/sessions/steer` or `/abort` returns `401` or `403`** | Bearer token sent instead of UI cookie (`401`), or missing `X-CSRF-Token` / cross-origin (`403`). | Call from authenticated same-origin WebUI/Console session with CSRF token (or use `/steer` on Signal / `#/chat`). |
| **`local-router` or `#/sessions` shows stale/unmapped pricing warning** | `config/pricing.yml` `updated_at` older than `90d`, or new cloud model missing a rule. | Run `mypai pricing check --fetch --json`, review proposed diff, update `config/pricing.yml`, and upgrade via Gateway. |
| **`*-secrets.service` fails after reboot** | KeePassXC locked past `secrets_wait_unlock` (`120s`). | Unlock KeePassXC, then run `sandbox-ctl secret-export mypai --all --refresh` (or restart failed unit). |
| **Signal silent or disconnected** | `mypai-signal-cli` SSE drop or expired account link. | Run `signal-ctl status`, `signal-ctl test`, and `journalctl --user -u mypai-signal-cli -n 50`. |
| **Pulse `:31337/healthz` returns `503`** | Observability static export missing after LifeOS upgrade. | Run `cd ~/.claude/LIFEOS/PULSE/Observability && bun install && bun run export`, then restart `mypai-pulse.service`. |
| **`MergeSettings` refuses to overwrite `~/.claude/settings.json`** | Manual edit to derived `settings.json`. | Move edits into `USER/CONFIG/settings.user.json` using `{ "__merge": "append", "values": [...] }` and restore `settings.json` from backup / `InstallAll.ts`. |

---

## Recording Results

Capture timings and anomalies in the commit/PR message, not in ad-hoc handoff files. Baseline reference timings: cold wake `~12.7 s` Turn 1, warm text turns `~3–5 s`, image turn `~17 s`, `/update` `~1.2 s`, lightweight `tiny` hooks `<3 s`, Console toggle `<30 ms`. Flag regressions greater than `2x` and add a check to this page whenever a live bug is discovered.
