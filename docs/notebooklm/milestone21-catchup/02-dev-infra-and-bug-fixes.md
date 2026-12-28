# Milestone 21 Delta 2 — Dev-Infra, Reliability & Live Bug Fixes

This document summarizes **strictly what changed** in Milestone 21 across internal infrastructure, live production bug fixes uncovered by empirical log audits, LifeOS/Pulse reconciliation, harness parity, and legacy code deletions.

---

## 1. Gateway-Owned `daemon.sock` Mesh

**Before:** Each agent harness opened its own `peers-mcp` bridge connection into the `omp` `daemon.sock` mesh, causing duplicate bridge identities and fragmented visibility between MCP peer lists and `#/sessions`.

**After (Milestone 21):**

- `mypai-gateway` now owns the single persistent `OmpMeshClient` connection via **`GatewayMeshHub`** and exposes unified `/v1/peers/*` endpoints.
- Both `bin/mypai-mcp` peer tools and the `#/sessions` live roster read from one authoritative source of truth with zero per-agent bridge proliferation.

---

## 2. Live Production Bugs Audited & Fixed

Empirical analysis of `local-router`, `local-chat-strata`, and `mypai-gateway` journals exposed concrete runtime bugs — all fixed in Milestone 21:

1. **`local-router` FIM `HTTP 500` Storm (7,448 logged errors) & Audit Blindness:**
   - **Root cause:** Zed's `"mode": "eager"` saturated `local-fim --parallel 2`, hitting an uncaught `httpx.ReadTimeout` (`30003ms`) returned as `HTTP 500 (proxy_error)`, while `/v1/usage/audit`'s 200-row cap hid non-FIM errors underneath FIM noise.
   - **Fix (`src/mypai/inference/router.py`, `config/zed/settings.fim.json`):** Caught `httpx.TimeoutException` cleanly as **`504`**, detected client disconnects as **`499`** with immediate slot release, added fast-shed **`429`** on saturated `fim` queues, switched Zed FIM config to **`"subtle"`**, and added `service` / `exclude_service` filters plus a `1000`-row limit cap on `/v1/usage/{requests,audit}`.

2. **`DecisionEngine` `review-judge` Truncation & `HTTP 502` Schema Failures:**
   - **Root cause:** `review-judge` ran with `max_tokens: 2048` (Strata reserves 75% for thinking, leaving only `512` tokens for JSON output — hitting empty `finish_reason=length` 15+ times) and enforced `additionalProperties: False` (causing `HTTP 502 structured_output_failed` on extra advisory keys like `checks_note`).
   - **Fix:** Raised `review-judge` output budget to **`>= 8192`** tokens (config cap `<= 32768`) and relaxed strict `additionalProperties: False` with schema-relax retry handling.

3. **Turn Timeout Asymmetry & `stop-sigterm` Shutdown Kills (17 occurrences):**
   - **Root cause:** `principal-chat` aborted Strata mid-stream at a hard `300s` (`BrokenPipeError`), `ManagedAgentSession` lacked a turn timeout altogether, and `mypai-gateway` hit systemd `stop-sigterm` kills during shutdown.
   - **Fix:** Unified configurable per-session turn and hard-safety timeouts through the Two-Stage Stall Watchdog and tightened graceful RPC child shutdown well under `TimeoutStopSec`.

4. **Silent `16384` `max_tokens` Fallback & Unexplained `/v1` `404` Probes:**
   - Audited callers omitting explicit `maxTokens` (preventing silent `16384` fallback caps in `omp`) and tracked down misconfigured bare `POST /v1` probes.

5. **Desktop & Ritual Repairs:**
   - Fixed **GSConnect `IN CALL`** detection accuracy so phone-call quiet hold reflects real active calls reliably.
   - Fixed **`FB-01a2aad5`** (slash-command popover `Tab`/`Enter` keyboard selection bug) natively in the fused Command Deck with capture-phase key handling and regression tests.
   - Repaired `morning-brief.yaml` and `evening-review.yaml` by migrating them cleanly onto `POST /v1/chat/starters`.

---

## 3. LifeOS & Pulse Reconciliation

Following a dedicated local audit via `session:lifeos-ops`, overlapping responsibilities between MyPAI, LifeOS, and Pulse were reconciled cleanly:

- **Work Board stays MyPAI-only + 2 narrow helper adoptions:** MyPAI Work Board (`WK-*`) remains the sole source of truth. Adopted **`OpenLoops.ts`** (as a Gateway attention/briefing signal) and **`WorkRedact.ts`** (as a write-boundary PII filter); retired LifeOS's unused GitHub-Issues board/dispatcher and Pulse `/api/work`.
- **Bounded Local HillClimbing (`hillclimb-local`):** Added a local-only Dagu DAG (`exec-local`, `lifeos=true`) executing `survey → start --budget N → exp/measure → plateau → close` and surfacing winning diffs as standard Gateway `AP-` approvals. Adopted measured-keep discipline and explicit stop reasons (`plateau | target | budget | abort | reviewed`) into Work Board `verify-*` stages.
- **Unified `TranscriptSource` Adapter & Direct `Inference.ts` (`bin/claude-shim` Retirement):**
  - Replaced scattered Claude-only session readers with a single **`TranscriptSource` adapter** (`omp` native first, `claude`/`agy` fallback).
  - Replaced `TOOLS/Inference.ts`'s `claude` CLI subprocess spawning with a slim overlay calling `local-router :21080/v1/chat/completions` directly (preserving single-slot admission and `haiku → local-tiny` offload), enabling clean retirement of **`bin/claude-shim`**.
- **Pulse Deduplication:** Retained Pulse's ~60 unique judgment/state `/api/*` modules and `/hooks/{skill,agent}-guard` behind cookie-only `/pulse/*`, while retiring dead `/api/siri/*`, `/api/voicellm/live/*`, macOS `VoiceReceiver`, and overlapping board/sessions/telemetry UI clutter.
- **Unlocked Automation Upgrades:** Added opt-in `DecisionEngine` delegation for `terminal_escalate` and non-high-risk Dagu `human.task`, scheduled Work Board `board_merge` dedup triage, and richer live PIM calendar/mail reminders.

---

## 4. Harness Parity & Empirical Cost/Latency Profiler

- **Harness & Hook Parity (`omp` ↔ `agy` ↔ `antigravity-gui`):** Aligned wrapper flags (`--ephemeral`, `--workflow`, `--probe`, `--model`, `--json-schema`, `--quiet`), unified `CL-` / `MYPAI_PARENT_CALL_ID` call-tree telemetry, trimmed noisy LifeOS hooks (`followup_model = "off"`, `StartupContext.ts` budget checks), and verified `omp v19.8.15` `steeringTarget` / `ctx.getApprovalMode()` across `OmpHooksBridge.ts` and `PrincipalIoExtension.ts`.
- **Repeatable Pipeline Profiler (`tools/benchmarks/bench_pipeline_cost.py`):** Measures real wall-clock latency, tokens, cache-hit %, and hook/subcall overhead across `omp`, `lifeos`, `agy-call`, named sessions (`principal-chat`, `lifeos-ops`, `agy-ops`), and Dagu stages.

---

## 5. Mandatory Legacy Deletion Sweep (Zero Backward-Compat Shims)

Milestone 21 followed MyPAI's strict cutover doctrine — deleting superseded code immediately instead of keeping dead fallbacks:

- **Auth & MCP deletions:** `PRINCIPAL_GATEWAY_TOKEN`, host `callback.token`, `X-MyPAI-Peers-Role` header trust, agent-sandbox `DAGU_AUTH_BASIC_*`, and all 4 old MCP entrypoints (`bin/{principal,peers,workflow,local-tools}-mcp`).
- **Desktop & CLI deletions:** `bin/mypai-attention`, `src/mypai/desktop/attention_gui.py` (after cleanly extracting `DesktopVoiceNoteController` into `src/mypai/desktop/voice_note.py`), `mypai-attention.desktop`, `bin/principal-chat` + `src/mypai/cli/principal_chat.py`, and retired `bin/claude-shim`.
- **WebUI deletions (~242 KB removed across 9 Svelte components):** `HeaderBar.svelte`, `AttentionView.svelte`, `BoardCardDetailModal.svelte`, `BoardRunLogModal.svelte`, `PlanPreviewModal.svelte`, `SessionLiveModal.svelte`, `HostDrawer.svelte`, `ChatLiveTraceOverlay.svelte`, and `VoiceModePanel.svelte`.
