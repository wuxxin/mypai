# Phase 20 Design Spec — Execution Friction Elimination, Live PIM Activation & Repair, Hook Call-Tree Attribution & SSOT Pricing, Unified Chat/Slash/TTY UX, Work Board Dogfooding & Clean-Slate Docs Consolidation

> **Status:** Locked via `/grill-me` (2026-12-24, clean post-Phase-19 baseline `e43cb1f`) · **Execution Profile:** High-Throughput Swarm (`Wave 0` FigCraft Visual Design Gate for `#/chat` fullscreen + `#/board` toolbar + `#/sessions` steer/pricing → `M0` Clean Baseline, `local-pim doctor`/templates, `config/pricing.yml` & shared slash-command interfaces + **Live PIM Activation & Observation Gate** → `Wave 1` five strictly disjoint parallel `workspace: "share"` tracks `T1`–`T4` [with `T3` split into `T3a` Backend/TTY + `T3b` WebUI] → Coordinator Wave 1 merge & `make all` → `Wave 2` Aggressive Clean-Slate Docs Consolidation (`~10` crisp pages) & Automated `<= 9`-Block Mermaid Gate → **Tier 2** read-only `security-arch-auditor` gate → Principal-approved live upgrade via `gateway_system_upgrade` → Live Work Board Dogfooding Gate (`1–2` real small `non_private` cards end-to-end) + gated `antigravity-gui` sandbox trial + Cumulative `Phases 0 → 20` regression gate).

---

## 1. Step 0 Live Evidence Baseline (`e43cb1f`)

Phase 20 scope is anchored directly in live system evidence gathered before design across `principal_turn_telemetry` (7d, latest 500 rows), Dagu runs (7d, `2,165` runs), local `session:lifeos-ops` metadata (`$LIFEOS_DIR/MEMORY/OBSERVABILITY/*.jsonl`, `local-pim status`), `src/mypai/mcp/`, and `docs/`:

- **Telemetry & Hook Attribution Leaks (500-row 7d window):**

    - `93 / 500` turns (`18.6%`) ended non-`done` (`50` error, `43` cancelled).
    - `186` `claude-shim` + `1` `llm-call` rows leaked into `caller_type: "interactive-gui"` because `claude_shim.py` / `llm_call.py` inherit `$MYPAI_CALLER_TYPE` without resetting/explicitly setting `caller_type`.
    - Only `27 / 500` rows carry `parent_call_id` (`omp-rpc`: `0/12`, `omp-call`: `0/84`, `llm-call`: `0/14`) because `BaseRpcSession._begin_durable_turn_telemetry()` never exports `MYPAI_PARENT_CALL_ID` to `OmpRpcProcess` and `OmpHooksBridge.runHook()` never forwards it to child hooks.
    - Stale physical model ID `llama.cpp/qwen3.8-moe` still fires (`4` errors; residual entry in `config/inference/strata.json:84`), model buckets split across `llama.cpp/<model>` vs `<model>`, and `local-router` `:21080` requests from `omp` carry `call_id: null`.
    - `list_peers` shows a duplicate child `pid:<N>` (`type: "interactive-terminal"`, `title: "omp-peers"`) alongside gateway-managed `session:lifeos-ops`.

- **Local Execution Friction (`session:lifeos-ops` metadata audit, 2026-12-10 → 12-24):**

    - **Hot-path hook LLM stall:** `PromptProcessing.hook.ts` runs on dGPU `chat` (`concurrency=1`), averaging **`18.6 s` (max `28.6 s`)** per prompt with a **`14%` failure rate** (`17` name-recalibration-failed, `9` inference-failed, `3` current-task-failed).
    - **Observability loss:** `56 / 78` (`72%`) rows in `tool-failures.jsonl` record `error: "unknown error"` because `OmpHooksBridge.ts` drops the underlying tool error message on `PostToolUseFailure`.
    - **Tool-policy & interceptor self-blocks (`45%` of all `94` tool errors):** `Tool "bash" is blocked by tool policy` (`29x`) and `Refused: a recursive grep or a find that walks a tree` (`13x`), plus `Unknown skill: StateLog` (`3x`) and `mcp__workflow_dagu_read` `invalid_tool_input` (`5x`, verified live on `dagu_read(target="runs", query="perPage=40")`).

- **Dagu Pipeline & MCP Schema Friction (7d, `2,165` runs, `17` errors, `15` retries):**

    - `workflows/dagu/dags/verify-local.yaml:126` calls `bun run Review.ts prove` — exits `2` on every run (`Review.ts` has no `prove` subcommand).
    - `build-cloud` failed `8x` (`4x` `5m` `agy` print timeouts, `2x` `SIGTERM`, `1x` `git worktree add` collision on retry).
    - `lifeos-security-hygiene` failed `3x` (`secret_canary` exit `1` after `~490–504 s`).
    - All 4 MCP servers (`principal`, `peers`, `workflow`, `local-tools`) exhibit missing `Literal`/numeric schema constraints, dropped `metadata`/`action_hash` parameters, `ValueError` instead of `ToolError`, or conflicting defaults/examples.

- **PIM Readiness (`GET /v1/pim/summary` + `session:lifeos-ops`):**

    - All host binaries (`himalaya`, `pimsync`, `khal`, `khard`), 30m Dagu `pim-sync-local` (`121` clean no-op runs/7d), `config/gateway.yml` (`enabled: true`, `in_meeting_quiet_presence: true`, 15m reminders), and `PimSnapshotReader` are already wired.
    - **Single blocking gap:** `$LIFEOS_CWD/PIM/` (`config/{himalaya.toml,pimsync.conf,khal.conf,khard.conf}`) does not exist yet — confirming the **Activate First (`M0`) → Observe → Repair (`T4`)** sequence.

- **Docs & Mermaid Debt:**

    - `README.md` + `20` top-level `docs/*.md` + `6` `docs/inference/*.md` files carry Phase 17–19 drift (including obsolete `docs/inference/validity-gate-evals.md` for retired `validity_gate.py`).
    - **`17 / 22` Mermaid diagrams exceed 9 logic blocks** (up to `25` blocks in `docs/diagrams.md` and `24` in `docs/architecture.md`).

---

## 2. Objective, Locked Scope & Phase 21 Boundary

Phase 20 ships as a disciplined **2-Wave sprint** (`Wave 0` FigCraft → `M0` + Live PIM Activation → `Wave 1` 5 disjoint tracks → `Wave 2` Aggressive Docs Consolidation):

1. **Execution Friction, Broken-DAG & MCP Schema Hardening (`T1`):** Fix `verify-local.yaml` (`Review.ts` invocation), `build-cloud.yaml` / `board_stage.py` (`git worktree` idempotency + configurable `agy-call` timeout/heartbeat), `secret_canary` failure / stale `qwen3.8-moe` ref, all 4 MCP server schemas/examples/error hygiene, `list_peers` duplicate session-child dedup, read-only agent `bash` prompts, recursive-grep interceptor guidance, and stale `StateLog` skill refs.
2. **Telemetry Attribution, Hook Call-Tree Parentage & SSOT Pricing (`T2`):** Keep `bin/claude-shim` for LifeOS tool-using jobs (`SecretCanary`, `AgentJob`, `HarvestExecutor`, `MemoryReviewer`) while fixing it cleanly: propagate `MYPAI_PARENT_CALL_ID`, `MYPAI_CALL_TITLE`, and `LIFEOS_HOOK_NAME` from `BaseRpcSession` → `OmpRpcProcess` → `OmpHooksBridge.ts` → `claude-shim` / `llm-call`; route lightweight hooks (`PromptProcessing.hook.ts`, lightweight `MicroIntegrity.hook.ts`) onto logical `tiny` (iGPU `Vulkan0`); fix `PostToolUseFailure` error capture in `OmpHooksBridge.ts`; eliminate the `interactive-gui` `caller_type` leak; normalize model/hook buckets; unify hardcoded `router.py` `PRICING_REGISTRY` + Gateway telemetry onto a single SSOT `config/pricing.yml` with read-time `api_equiv_usd`, staleness/unmapped-model warnings, and monthly `pricing-check.yaml` DAG.
3. **Unified Slash Commands, Fullscreen `#/chat`, Interactive TTY `principal-chat` & Principal Steering (`T3a` + `T3b`):** Extract one Gateway slash-command registry (`src/mypai/gateway/slash_commands.py` + `GET /{v1,ui}/chat/commands`) powering Signal, WebUI `#/chat` (with `/` autocomplete + fullscreen focus mode), and interactive streaming TTY `bin/principal-chat`; add unified `/steer <target> <msg>` across all 3 chat surfaces PLUS an explicit CSRF-gated `"Steer…"` popover (`POST /ui/sessions/steer`) on steerable `session:*` / `omp` rows in `#/sessions` while keeping `/ui/sessions/live/*` trace modals strictly read-only.
4. **Work Board Dogfooding Ergonomics & Live Dogfooding Gate (`T1` + `T3b` + Step 4):** Add `#/board` text/ID search & sort, inline quick-action buttons (`Promote`, `Approve Plan`, `Ship`, `Park`), and backlog reorder UI wired to existing `POST /ui/board/reorder`; execute `1–2` real small `non_private` ideas cards end-to-end (`intake → plan → build → verify → ship`) plus the gated `antigravity-gui` sandbox trial during Step 4.
5. **Live PIM Activation (`M0`) → Observation → Repair (`T4`):** Ship `local-pim doctor` + read-only config template emitter inside `bin/local-pim` in `M0`, activate live `$LIFEOS_CWD/PIM/config/*` + KeePassXC secrets with the Principal pre-Wave-1, observe real `#/pim`, `pim-sync-local`, `in_meeting_quiet_presence`, and `morning-brief`/`evening-review` behavior, and repair every real-data parsing/sync/presence/UI issue in `T4`.
6. **Aggressive Clean-Slate Docs Consolidation & Automated `<= 9`-Block Mermaid Gate (`Wave 2`):** Consolidate `26` overlapping active doc files down to **`~10` crisp, present-tense operator/user pages** (deleting `docs/diagrams.md`, `docs/inference/validity-gate-evals.md`, and redundant overlapping pages while keeping `docs/archive/*` untouched), rewrite every active Mermaid diagram to `<= 9` logic blocks embedded in its guide, and enforce the `<= 9`-block budget automatically in CI (`tests/test_docs_mermaid.py` + `make docs`).

**Explicitly Deferred to Phase 21 / Parked:**

- Multi-worker parallel `/swarm` fan-out inside Dagu `build-cloud` (revisit once single-card pipeline is proven rock-solid in Phase 20).
- Retiring `bin/claude-shim` via full LifeOS upstream job rewrites (`SecretCanary`/`AgentJob`/`HarvestExecutor`/`MemoryReviewer`).
- `storytold/craft-anything`, A2A protocol, MkDocs → Zensical migration (EOL May 2027), `Cloudflare/clef-2`, optional AUR builds.

---

## 3. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

Phase 20 adds **zero** new systemd units, **zero** new network listeners, **zero** new standalone binaries, and **zero** new sandbox capabilities. Because it touches five trust-sensitive surfaces, every invariant below is locked upfront and audited by a **mandatory Tier 2 read-only `security-arch-auditor` worker** after Wave 2 merge and **before** Step 4 live cutover:

| Boundary / Surface | Phase 20 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **`POST /ui/sessions/steer` & `/steer` (`T3a`, `T3b`)** | Adds explicit one-shot Principal steering into live `session:*` and `omp` `pid:*` peers from Signal, `#/chat`, TTY `principal-chat`, and a `#/sessions` row popover. | **Strict Read-Only Trace Preservation:** `/ui/sessions/live/rpc/*` and `/ui/sessions/live/dagu/*` remain 100% read-only (`read_only: true`, zero mutate/abort controls inside trace modals). `POST /ui/sessions/steer` requires UI session cookie + `X-CSRF-Token` + Same-Origin (`401` on Bearer, `403` cross-origin), validates target against live steerable peers only (`session:*` or `pid:*` `omp` — rejects `agy:*` / `pulse` / unknown targets with `400`/`404`), bounds message length, and writes an audit record to `principal_events`. |
| **Unified Slash-Command Dispatch (`T3a`)** | `slash_commands.py` executes deterministic commands across Signal, `POST /ui/chat/turns`, and `POST /v1/chat/turns`. | **Auth Parity & Least Privilege:** `/system upgrade|restart` stays strictly `HIGH-RISK` approval-gated regardless of surface; `/steer` and `/board` honor the caller's existing channel authentication (Signal Principal, UI cookie + CSRF, or Gateway Bearer token). No slash command may invoke shell interpolation (`subprocess` with `shell=True` forbidden) or leak private LifeOS/PIM content across Bearer `/v1/*` routes. |
| **Live PIM Activation & Repair (`M0`, `T4`)** | Populates host-private `$LIFEOS_CWD/PIM/config/{himalaya.toml,pimsync.conf,khal.conf,khard.conf}` and KeePassXC credentials; adds `local-pim doctor` / `init-templates`. | **Read-Only & Kernel-Mount Isolation:** `local-pim` continues refusing any `pimsync.conf` remote missing `read_only` (except inherently read-only `webcal`) and never passes `--seen` or write verbs to `himalaya`. Private PIM configs and snapshots stay strictly under `$LIFEOS_CWD/PIM/` (`0700`/`0600`, kernel-unmounted in cloud `antigravity-gui` / `headless-agy` / `mypai-dagu`). `GET /v1/pim/summary` remains strictly non-PII counts/booleans; full data stays strictly cookie-only at `GET /ui/pim`. `local-pim doctor` never prints raw secret values. |
| **Hook Parentage & Env Propagation (`T2`)** | Propagates `MYPAI_PARENT_CALL_ID`, `MYPAI_CALL_TITLE`, `LIFEOS_HOOK_NAME`, and `MYPAI_CALLER_TYPE` across `BaseRpcSession` → `OmpRpcProcess` → `OmpHooksBridge.ts` → `claude-shim` / `llm-call`. | **Header Sanitization & Zero Secret Leakage:** All telemetry IDs/titles are strictly ASCII-sanitized (`<= 128` chars, `^[A-Za-z0-9._:-]+$` for call IDs; truncated non-secret labels for hook names/titles). `claude_shim.py` scrubs leaked `MYPAI_CALLER_TYPE=interactive-gui` from child environments so headless hooks cannot impersonate GUI sessions. `OmpHooksBridge.ts` `PostToolUseFailure` error capture truncates and redacts secrets before logging to `tool-failures.jsonl`. |
| **SSOT `config/pricing.yml` & Monthly `pricing-check.yaml` (`T2`)** | Single YAML pricing file loaded by `local-router` and `mypai-gateway`, plus monthly `pricing-check.yaml` DAG (`cron-local`). | **Fail-Safe Read-Only Pricing:** `pricing-check.yaml` only fetches public vendor pricing URLs declared in `config/pricing.yml`, validates parsed numeric bounds (`0 <= rate <= 1000`), and **never** auto-overwrites `config/pricing.yml` — on material drift it creates a `non_private` Work Board `ideas` card or `principal-inform` diff for Principal approval. `pricing.py` parses YAML safely (`yaml.safe_load`) and degrades gracefully with `unmapped_models[]` warnings rather than crashing inference or telemetry. |

---

## 4. Locked Subsystem Contracts

### 4.1 Wave 0 FigCraft Visual Design Gate (`scratch/phase20-wireframes/`)

Before launching `M0` / Wave 1 UI work, generate `.figcraft` wireframes and 2× PNG renders (Dark + Light, pure-English UI copy) via `/usr/bin/figcraft-cli` for Principal sign-off:

1. **`#/chat` Fullscreen Focus Mode & `/` Autocomplete Popover (Dark + Light):** Full-viewport (`100dvh`) toggle hiding outer chrome, live trace drawer tucked away until toggled, floating `/` command picker showing command, args, and one-line summary from `GET /ui/chat/commands`, and styled inline command-response cards.
2. **`#/board` Search, Quick Actions & Backlog Reorder Toolbar (Dark + Light):** Compact filter/search bar (text/ID search, sort selector, scope filter), whole-header click-to-collapse/uncollapse on every queue header area without another action, inline card-level quick buttons (`Promote`, `Approve`, `Ship`, `Park`), and subtle backlog move-up/down reorder controls wired to `POST /ui/board/reorder`.
3. **`#/sessions` Estimated API Price Strip & `"Steer…"` Row Popover (Dark + Light):** Updated `Total MyPAI Usage` KPI card titled **`Estimated API Price`** (showing `$X.XX` with `$0.00 actual spend` subline, plus staleness/unmapped-model warning pill when triggered), nested `hook:<Name>` Call-Tree children, and an explicit `"Steer…"` popover on steerable `session:*` / `omp` rows (live trace modal clearly badged `Read-Only`).

---

### 4.2 `M0` Clean Baseline, Shared Foundations & Live PIM Activation Gate

Landed single-threaded on `e43cb1f` before launching Wave 1 `/swarm`:

1. **`local-pim doctor` & `local-pim init-templates` (`src/mypai/cli/local_pim.py`):**

    - `local-pim init-templates [--force]`: writes strictly read-only commented starter templates to `$LIFEOS_CWD/PIM/config/{himalaya.toml,pimsync.conf,khal.conf,khard.conf}` (`0700` dir, `0600` files) without overwriting existing files unless `--force`.
    - `local-pim doctor [--json]`: deterministic, zero-secret health check validating host binaries (`himalaya`, `pimsync`, `khal`, `khard`), `$LIFEOS_CWD/PIM/config/*` presence and read-only policy compliance, KeePassXC env-var availability (boolean presence only — never echoes values), last snapshot age/counts, and Gateway `/v1/pim/summary` reachability.

2. **SSOT Pricing Skeleton (`config/pricing.yml`, `src/mypai/pricing.py`, `mypai.yml`, `local-inference.yml`):**

    - Canonical file `config/pricing.yml` deployed to `~/.config/mypai/pricing.yml` (mounted read-only in both `mypai-gateway` and `local-router`).
    - Schema:

```yaml
schema_version: 1
updated_at: "2026-12-24"
stale_after_days: 90
source_urls:
  gemini_api: "https://ai.google.dev/gemini-api/docs/pricing"
  deepseek_api: "https://api-docs.deepseek.com/quick_start/pricing"
# Rates in USD per 1,000,000 tokens
local_services:
  chat:      { reference: "deepseek-flash", input: 0.30, cache_read: 0.006, cache_write: 0.0, output: 1.20 }
  tiny:      { reference: "igpu-tiny",      input: 0.05, cache_read: 0.001, cache_write: 0.0, output: 0.15 }
  fim:       { reference: "igpu-fim",       input: 0.03, cache_read: 0.001, cache_write: 0.0, output: 0.10 }
  embedding: { reference: "gemini-embed",   input: 0.15, cache_read: 0.0,   cache_write: 0.0, output: 0.00 }
  rerank:    { reference: "rerank-ref",     input: 0.15, cache_read: 0.0,   cache_write: 0.0, output: 0.00 }
  image:     { reference: "gemini-image",   input: 0.50, cache_read: 0.0,   cache_write: 0.0, output: 60.00 }
  tts:       { reference: "gemini-tts",     input: 1.00, cache_read: 0.0,   cache_write: 0.0, output: 20.00 }
  stt:       { reference: "whisper-ref",    input: 0.00, cache_read: 0.0,   cache_write: 0.0, output: 30.00 }
cloud_models:
  - match: "gemini-4-neon*"
    reference: "gemini-pro-api"
    input: 1.25
    cache_read: 0.3125
    cache_write: 0.0
    output: 10.00
  - match: "gemini-pro*"
    reference: "gemini-pro-api"
    input: 1.25
    cache_read: 0.3125
    cache_write: 0.0
    output: 10.00
  - match: "gemini-4-hydrogen*"
    reference: "gemini-flash-api"
    input: 0.30
    cache_read: 0.075
    cache_write: 0.0
    output: 2.50
  - match: "gemini-helium*"
    reference: "gemini-flash-api"
    input: 0.30
    cache_read: 0.075
    cache_write: 0.0
    output: 2.50
  - match: "gemini-flash-lite*"
    reference: "gemini-flash-lite-api"
    input: 0.10
    cache_read: 0.025
    cache_write: 0.0
    output: 0.40
  - match: "gemini-flash*"
    reference: "gemini-flash-api"
    input: 0.30
    cache_read: 0.075
    cache_write: 0.0
    output: 2.50
```

    - `src/mypai/pricing.py` exposes `load_pricing()`, `price_tokens(lane, model, service, input_tokens, cached_input_tokens, output_tokens) -> PricingValuation`, `router_pricing_dict(service)` (1:1 drop-in replacement for deleted `router.py` `PRICING_REGISTRY`), and `python -m mypai.pricing check [--fetch]`.

3. **Shared Slash-Command & Steer Schemas (`src/mypai/gateway/schemas.py`):**

    - `SlashCommandSpec` (`name`, `aliases`, `usage`, `summary`, `category`, `surfaces`) and `SessionSteerRequest` (`target`, `message`, `mode: Literal["steer", "follow_up"] = "steer"`).

4. **Pre-Wave-1 Live PIM Activation & Observation Gate:**

    - Run `local-pim init-templates` locally, guide the Principal through populating private provider settings in `$LIFEOS_CWD/PIM/config/*` + KeePassXC secrets (`PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD`), verify `local-pim doctor`, run live `pim-sync-local`, inspect real data in `#/pim` + `morning-brief`/`evening-review` + `in_meeting_quiet_presence`, and record every observed parsing/sync/presence/UI issue into `T4`'s worker brief.

---

### 4.3 Wave 1 — Five Strictly Disjoint Parallel `/swarm` Tracks

#### `T1` — Execution Friction, Broken DAGs & MCP Schema Hardening (`Neon High`)

- **Broken / Failing Dagu DAGs:**

    - `workflows/dagu/dags/verify-local.yaml`: inspect installed `$LIFEOS_DIR/REVIEW/Review.ts` CLI interface and fix the `lifeos_review_prove` step (using the valid subcommand/flags or removing the broken `prove` invocation so `verify-local` passes cleanly).
    - `workflows/dagu/dags/build-cloud.yaml` + `src/mypai/cli/board_stage.py`: make worktree setup idempotent (`git worktree prune` + stale branch/worktree reuse/cleanup on retry to prevent `git worktree add` collisions), raise/parameterize `agy-call` build timeout with clean heartbeat/error classification so valid builds stop dying at the hardcoded `5m` print wall.
    - `workflows/dagu/dags/lifeos-security-hygiene.yaml` + `config/inference/strata.json`: remove stale `"qwen3.8-moe"` from `strata.json` and diagnose/fix the recurring `secret_canary` exit-1 / `~500 s` timeout.

- **4-Server MCP Schema & Error Hygiene (`src/mypai/mcp/`):**

    - `principal.py`: expose `metadata` & `action_hash` on `principal_ask_question` and `principal_request_approval`; add `Literal[...]` enums for `board_list.status`, `board_action.action`, `gateway_system_upgrade.target`, and `gateway_system_restart.target`; raise `ToolError` (not raw `ValueError`) in `principal_inform`; add concrete parameter examples for `principal_inform` and `board_action`.
    - `peers/server.py` + `peers/discovery.py`: reconcile `send_peer` default vs docstring example (`mode: Literal["prompt", "steer", "follow_up"] = "prompt"` for explicit predictability, or align both clearly with concrete examples); clarify `read_inbox` modes and `stop_peer` `"pulse"` target in schema descriptions; deduplicate gateway-managed `session:*` child `omp` processes so `list_peers` never emits a phantom `interactive-terminal` `pid:<N>` duplicate alongside `session:lifeos-ops` / `session:principal-chat`.
    - `workflow.py`: enrich `dagu_read`, `dagu_change`, and `dagu_execute` tool descriptions with exact allowed `query` keys per `target` (explicitly warning `target="runs"` rejects `name` / `perPage` when upstream Dagu forbids them) and document the single canonical spec field (`spec` / `inline_spec`).
    - `local_tools.py`: add `Literal[...]` / numeric `Field(ge=..., le=...)` schema constraints on `speak_text`, `generate_image`, and `extract_document`; use a clean non-HTTP error formatter for `xberg` `extract_document`.

- **Local Tool-Policy & Prompt Friction (`omp/agent/`):**

    - Update read-only agent prompts (`omp/agent/prompts/judges/policy-judge.md`, read-only agents under `omp/agent/agents/`) to explicitly forbid calling `bash` when `bash` is outside their tool allowlist (`29` self-blocks eliminated).
    - Fix any stale `StateLog` skill references (`3x` `Unknown skill: StateLog`) in `omp/agent/` prompts/rules/skills and sharpen recursive-`grep`/`find` interceptor refusal messages with the exact native tool call replacement (`13` self-blocks eliminated).

#### `T2` — Telemetry Attribution, Hook Call-Tree Parentage & SSOT Pricing (`Neon High`)

- **End-to-End Hook Parentage & Tagging:**

    - `src/mypai/gateway/rpc_session_base.py`: propagate the active durable turn's `CL-*` ID (`MYPAI_PARENT_CALL_ID`) and turn title (`MYPAI_CALL_TITLE`) into `OmpRpcProcess` per-turn env/metadata so child hooks inherit their parent turn cleanly (`omp-rpc` `0/12` → `100%` linked).
    - `src/omp-extensions/OmpHooksBridge.ts`:
        - Forward `MYPAI_PARENT_CALL_ID`, `MYPAI_CALL_TITLE`, `LIFEOS_HOOK_NAME=<hook>`, `MYPAI_CALLER_TYPE="hook"`, and `MYPAI_CALL_SOURCE="hook:<hook>"` into every spawned hook subprocess and loopback HTTP hook header.
        - Route lightweight classification/naming hooks (`PromptProcessing.hook.ts`, lightweight `MicroIntegrity.hook.ts`) onto logical alias `tiny` (`LIFEOS_HOOK_MODEL="tiny"` / `LIFEOS_TOOLS_MODEL_EFFORT="off"`), reserving `chat` for synthesis hooks — slashing `PromptProcessing.hook.ts` from `~18.6 s` dGPU contention to `<2 s` on iGPU `Vulkan0`.
        - Fix `PostToolUseFailure` error extraction so the real tool error message/code (truncated & secret-redacted) is passed instead of falling back to `"unknown error"` (`72%` loss eliminated).
    - `src/mypai/cli/claude_shim.py`, `src/mypai/cli/llm_call.py`, `src/mypai/cli/telemetry.py`, `src/mypai/cli/agy_call.py`, `src/mypai/cli/common.py`:
        - Fix `caller_type` detection: never inherit `MYPAI_CALLER_TYPE=interactive-gui` into headless `claude-shim` or `llm-call` runs; resolve explicit `hook` (when `LIFEOS_HOOK_NAME` is set), `workflow` (when `DAG_RUN_ID` is set), `interactive-terminal` (when `sys.stdin.isatty()` and not hook/workflow), else `headless-harness`. Scrub stale `MYPAI_CALLER_TYPE` in `child_environment()`.
        - Always attach `X-MyPAI-Call-Id` and `X-MyPAI-Parent-Call-Id` headers on `local-router` HTTP calls and normalize `source` to `hook:<HookName>` when invoked by a hook.
        - **Fix missing model attribution on `workflow:*cloud` (`agy-call --workflow`):** inspect real `agy --output-format stream-json` payloads (and `conversation_id` / `transcript.jsonl` `PLANNER_RESPONSE` fallback when `stream-json` omits `model`/`usage`) inside `extract_agy_stream_json_meta()` and `agy_call.py` so `workflow:plan-cloud`, `workflow:build-cloud`, and `workflow:verify-cloud` record the real resolved model name and token counts instead of `null` / `unknown`.

- **SSOT Pricing, Bucket Normalization & Monthly Check:**

    - `src/mypai/inference/router.py`: **delete** hardcoded `PRICING_REGISTRY` (L440–495) and read per-service rates exclusively from `mypai.pricing.load_pricing()`.
    - `src/mypai/gateway/telemetry.py`:
        - Normalize `llama.cpp/<model>` → `<model>` (`llama.cpp/chat` → `chat`, `llama.cpp/nanbeige4.3-3b` → `nanbeige4.3-3b`, etc.) and collapse ephemeral `<pid>/omp` / `<pid>/claude-shim` hook leaves into stable `hook:<HookName>` / role buckets in `GET /ui/telemetry/summary`.
        - Never treat `"unknown"` as a real model name: represent historical rows with missing `model`/`resolved_model` cleanly as `(unreported)` (not `"unknown"`) and exclude unreported placeholders from `unmapped_models[]`.
        - Compute read-time `api_equiv_usd` alongside actual metered `cost_usd` (`$0.00` for local inference & `agy` Abo plan) per harness/model/agent bucket and grand total, plus return `pricing_meta: { updated_at, stale, stale_after_days, unmapped_models[] }`.
    - `workflows/dagu/dags/pricing-check.yaml`: monthly `cron-local` DAG running `python -m mypai.pricing check --fetch` — if source rates drift or `pricing.yml` is stale (`>90d`), files a `non_private` Work Board `ideas` card (idempotently) with the proposed YAML diff for Principal review.

#### `T3a` — Unified Slash Commands, `/steer` API & Interactive Streaming TTY `principal-chat` (`Neon High`)

- **Unified Gateway Slash-Command Engine (`src/mypai/gateway/slash_commands.py`):**

    - Single canonical registry (`SLASH_COMMANDS`) shared by Signal (`inbound.py`), WebUI `#/chat` (`routes/chat.py` `POST /ui/chat/turns`), and TTY/API (`routes/chat.py` `POST /v1/chat/turns`).
    - **Delete** duplicate command dispatch in `src/mypai/gateway/inbound_commands.py` (retaining only thin Signal delivery formatting if needed, or deleting `inbound_commands.py` entirely once `inbound.py` calls `slash_commands.py`).
    - **Canonical Streamlined Command Set:**
        - `/help [cmd]` — concise categorized overview or single-command usage
        - `/status` — live Gateway/inference/routing/session status ribbon
        - `/mode [auto|desktop|mobile|dnd]` (alias: `/dnd [on|off|30m]`) — view/switch 4-mode routing
        - `/new`, `/close`, `/abort` (alias: `/stop`), `/queue <msg>` — `principal-chat` session lifecycle & follow-up queue
        - `/approvals`, `/ok <id> [note]` (alias: `/approve`), `/no <id> [note]` (alias: `/deny`) — Principal decision queue
        - `/board [list|add|promote|ok|ship|changes|merge|park ...]` — Work Board controls
        - `/ps` — live peers & active sessions
        - `/steer <target> <msg>` — send live steer/follow-up into `session:<name>` or `pid:<N>` (with `self` / `principal-chat` targeting the active chat turn); audit-logged to `principal_events`
        - `/run [dag] [args]` (aliases: `/workflow`, `/workflows`) — list or trigger Dagu workflows
        - `/system [upgrade|restart ...]` — `HIGH-RISK` approval-gated host ops
    - **Metadata Endpoint:** `GET /v1/chat/commands` (Bearer) and `GET /ui/chat/commands` (cookie) returning `SLASH_COMMANDS` JSON for WebUI `/` autocomplete and TTY tab-completion.

- **Explicit CSRF-Gated Session Steer Route (`src/mypai/gateway/routes/ui.py`):**

    - `POST /ui/sessions/steer` (cookie + `X-CSRF-Token` + Same-Origin; `401` on Bearer): validates live steerable target (`session:*` or `omp` `pid:*`), dispatches steer/follow-up via mesh/session controller, logs audit event in `principal_events`, returns structured confirmation. `/ui/sessions/live/*` stays untouched and strictly read-only.

- **Interactive Streaming TTY `bin/principal-chat` (`src/mypai/cli/principal_chat.py`):**

    - Upgrade interactive REPL into a clean streaming TTY chat client attached to durable `session:principal-chat` over Gateway HTTP + SSE:
        - Live streaming assistant deltas with clean turn headers, channel provenance badges, and graceful `Ctrl+C` (aborts current turn / cancels input without killing history).
        - Fetches `GET /v1/chat/commands` on connect for live `/` tab-completion (`readline` / built-in completer — zero heavy TUI framework bloat).
        - Routes all Gateway `/` commands cleanly via `POST /v1/chat/turns`; keeps client-local commands strictly for terminal control (`/exit`, `/quit`, `/history [N]`, `/attach <path|AT-ID>`, `/clear`; maps legacy `/follow <msg>` → `/queue <msg>`).

#### `T3b` — WebUI Polish: Fullscreen `#/chat` + `/` Autocomplete, `#/sessions` Pricing & `"Steer…"`, `#/board` Dogfooding (`Helium High`)

- **`#/chat` (`web/src/components/ChatView.svelte`, `web/src/lib/store.svelte.ts`):**

    - **`/` Command Discovery & Autocomplete:** Typing leading `/` opens a keyboard-navigable (`Up`/`Down`/`Tab`/`Enter`/`Esc`) command popover backed by `GET /ui/chat/commands`; slash-command responses render cleanly inline without invoking the LLM.
    - **Fullscreen Focus Mode Toggle:** One-click button (and keyboard shortcut) toggles clean `100dvh` dedicated chat-app layout (hides outer `HeaderBar`/padding, tucks live trace away until explicitly toggled, clean exit pill + `Esc`).

- **`#/sessions` (`web/src/components/SessionsView.svelte`, `SessionsUsageStrip.svelte`, `CallTreeBranch.svelte`):**

    - Render **`Estimated API Price`** (`$X.XX` with `$0.00 actual spend` subline; Gemini API for cloud plan, DeepSeek Flash/media refs for local) on the top usage KPI card and per harness/model/agent bucket, plus subtle amber warning badge when `pricing_meta.stale` or `pricing_meta.unmapped_models` is non-empty.
    - Render nested `hook:<HookName>` child turns cleanly under parent `session:*` turns in Call Tree mode.
    - Add explicit `"Steer…"` button/popover on steerable live `session:*` and `omp` `pid:*` rows wired to `POST /ui/sessions/steer` (with CSRF header and inline feedback). Keep live trace modals (`SessionLiveModal`) strictly read-only.

- **`#/board` (`web/src/components/BoardView.svelte`, `BoardCardDetailModal.svelte`):**

    - Add top filter/search bar: instant text/ID search (`WK-` or title/summary), sort selector (priority/rank, newest, updated), alongside existing privacy-scope filter.
    - Make every queue column header toggle collapse/uncollapse wherever the header has no other interactive action.
    - Add inline quick-action buttons on cards (`Promote` in `ideas`, `Approve Plan` in `needs_plan_approval`, `Ship` in `review`, `Park`) with confirmation where appropriate so common transitions take 1 click instead of opening modals.
    - Wire backlog/column move-up & move-down reorder controls directly to existing `POST /ui/board/reorder`.

#### `T4` — Live PIM Repair, Meeting-Presence & Ritual Polish (`Neon High`)

- Executes against **real live PIM observation notes captured in `M0`** (after activating `$LIFEOS_CWD/PIM/config/*` + KeePassXC secrets):

    - Fix any real-world CalDAV/CardDAV/IMAP parsing, timezone/all-day event handling, unread-mail formatting, UTF-8/MIME decoding, or `pimsync`/`himalaya`/`khal`/`khard` quirks in `src/mypai/cli/local_pim.py` and `src/mypai/gateway/pim.py`.
    - Verify & repair `LifecycleEngine._run_pim_tick()` (`src/mypai/gateway/lifecycle.py`) meeting-aware quiet presence (`in_meeting_quiet_presence`) and 15m calendar reminders against live events.
    - Polish `web/src/components/PimView.svelte` (Agenda & Mail rendering with real calendars/mailboxes, stale/sync-error visibility) and `workflows/dagu/dags/{pim-sync-local,morning-brief,evening-review}.yaml` so morning/evening rituals cleanly incorporate real PIM recaps.

---

### 4.4 Wave 2 — Aggressive Clean-Slate Docs Consolidation & Automated `<= 9`-Block Mermaid Gate

Run **after Wave 1 merges cleanly** so every page documents the settled post-Phase-20 contracts with zero drift.

#### Consolidated Target Site Architecture (`~10` Core Pages + Standing Governance & Untouched Archive)

| Target File | Consolidated Scope | Replaces / Deletes |
| :--- | :--- | :--- |
| `README.md` & `docs/index.md` | Crisp landing, quickstart, architecture-at-a-glance (`<= 9` blocks), doc map | Rewritten clean-slate |
| `docs/user-guide.md` *(new)* | **User-first daily guide:** WebUI, Signal & TTY chat, unified `/` commands, voice notes & dictation, PIM & rituals, `(Bio)-Feedback`, Work Board | New user-first entry |
| `docs/architecture.md` | System pillars, trust & privacy boundaries, data-flow diagrams (each `<= 9` blocks) | Absorbs & **deletes** `docs/diagrams.md` |
| `docs/gateway-and-board.md` | Principal Gateway (`:22085`), I/O routing, `DecisionEngine`, `HitlBridge`, Work Board, slash commands, telemetry/pricing, HTTP API & formatting reference | Merges & **deletes** `docs/principal-gateway.md`, `docs/gateway-reference.md` |
| `docs/mcp-and-tiers.md` | 4-server MCP spine (`principal`, `peers`, `workflow`, `local-tools`), execution tiers, role ladder & daily CLIs | Merges & **deletes** `docs/mcp-servers.md`, `docs/execution-tiers.md` |
| `docs/inference.md` | Local Inference Stack (`local-router` `:21080`, Strata `:20080`, iGPU `:20081–:20083`, Voice `:20090/:20095`, VRAM budget, SSOT `config/pricing.yml`) | Merges & **deletes** `docs/inference/{index,router,chat-strata,igpu-backends,voice-audio,validity-gate-evals}.md` |
| `docs/runtime-and-lifeos.md` | `omp` runtime, extensions (`OmpHooksBridge`, `SkillCatalogExtension`, `PrincipalIoExtension`), LifeOS overlay & upgrade runbook | Merges & **deletes** `docs/omp-runtime.md`, `docs/lifeos-omp-architecture.md`, `docs/lifeos-upgrade-runbook.md` |
| `docs/sandbox-and-topology.md` | `sandbox-ctl` v2 engine, 4 sandbox manifests, systemd 3-layer split, Dagu 7-queue workflows, host ports, upgrade flow & Installed-Files SSOT map | Merges & **deletes** `docs/sandbox-ctl.md`, `docs/sandbox-manifests.md`, `docs/services.md`, `docs/host-topology.md`, `docs/core-upgrade-flow.md` |
| `docs/operations.md` | Live E2E cumulative regression battery (`Phases 0 → 20`), PIM activation/doctor guide & troubleshooting runbook | Replaces & **deletes** `docs/e2e-testing.md` |
| `docs/notebooklm/*` *(new)* | **NotebookLM Intro Video Pack:** Upload guide (`README.md`), ready-to-paste **Video Overview prompt** (`VIDEO_PROMPT.md`), and 3 curated, zero-secret narrative source files (`01-mypai-vision-and-daily-experience.md`, `02-architecture-local-vs-cloud-and-security.md`, `03-local-inference-workflows-and-story-arc.md`) synthesized from post-Phase-20 docs & repo so Google NotebookLM generates a crisp step-by-step MyPAI intro video | New NotebookLM video pack (excluded from nav or linked cleanly with 0 `mkdocs --strict` warnings) |
| **Standing Governance (kept distinct)** | `docs/naming-and-contracts.md` (updated for Phase 20), `docs/phase-playbook.md`, `docs/history.md`, `docs/todo.md`, `docs/archive/phase*.md` (untouched) | Kept intact; all cross-links updated in `AGENTS.md`, `mkdocs.yml`, `skills/mypai/SKILL.md` |

#### Automated Mermaid `<= 9`-Block CI Gate (`tests/test_docs_mermaid.py`)

- Scans `README.md` and every active `docs/*.md` (excluding `docs/archive/`).
- Counts logical nodes/participants/states per Mermaid fenced block and fails `pytest` (and `make docs`) if **any** active diagram exceeds **9 logic blocks**.
- Also verifies zero broken internal markdown links across active docs (`mkdocs build --strict` = `0` warnings).

---

## 5. Strictly Disjoint File-Ownership Matrix

Every editable file belongs to at most **one** worker per wave. Shared integration files (`mypai.yml`, `local-inference.yml`, `pyproject.toml`, `AGENTS.md`, `mkdocs.yml`, `docs/todo.md`, `docs/history.md`, `docs/naming-and-contracts.md`) are updated strictly in `M0`, designated Wave 2 tracks, or by the Coordinator between waves.

### Wave 1 Ownership (`workspace: "share"`, 5 Parallel Workers)

| Track | Model | You Own (Exclusive Write Scope) | Do NOT Touch |
| :--- | :--- | :--- | :--- |
| **`T1` (`friction-dags-mcp`)** | **Neon High** | `workflows/dagu/dags/{verify-local,build-cloud,lifeos-security-hygiene}.yaml`, `src/mypai/cli/board_stage.py`, `config/inference/strata.json`, `src/mypai/mcp/{principal,local_tools,workflow}.py`, `src/mypai/mcp/peers/{server,discovery}.py`, `omp/agent/prompts/judges/policy-judge.md`, `omp/agent/agents/*`, `tests/test_{mcp_*,board_stage*,peers_*}.py` | `src/mypai/gateway/*`, `src/mypai/inference/router.py`, `src/omp-extensions/*`, `web/*`, `docs/*`, `mypai.yml` |
| **`T2` (`telemetry-hooks-pricing`)** | **Neon High** | `config/pricing.yml`, `src/mypai/pricing.py`, `src/mypai/inference/router.py`, `src/mypai/gateway/{telemetry,rpc_session_base}.py`, `src/omp-extensions/OmpHooksBridge.ts`, `src/mypai/cli/{claude_shim,llm_call,telemetry,agy_call,common}.py`, `workflows/dagu/dags/pricing-check.yaml`, `tests/test_{pricing,telemetry,claude_shim,llm_call,agy_call,router*}.py`, `src/omp-extensions/tests/*` | `src/mypai/gateway/{inbound*,slash_commands,routes/*,pim,lifecycle}.py`, `src/mypai/mcp/*`, `web/*`, `docs/*`, `mypai.yml` |
| **`T3a` (`slash-steer-tty-backend`)** | **Neon High** | `src/mypai/gateway/slash_commands.py`, `src/mypai/gateway/inbound.py`, `src/mypai/gateway/inbound_commands.py` (delete/slim), `src/mypai/gateway/routes/{chat,ui}.py`, `src/mypai/cli/principal_chat.py`, `tests/test_{slash_commands,inbound*,chat*,principal_chat*,ui_sessions_steer}.py` | `src/mypai/gateway/{telemetry,rpc_session_base,pim,lifecycle}.py`, `src/mypai/mcp/*`, `src/omp-extensions/*`, `web/*`, `docs/*` |
| **`T3b` (`webui-chat-sessions-board`)** | **Helium High** | `web/src/components/{ChatView,SessionsView,SessionsUsageStrip,CallTreeBranch,BoardView,BoardCardDetailModal}.svelte`, `web/src/lib/store.svelte.ts`, `web/tests/*` (excluding `PimView` tests) | `web/src/components/PimView.svelte`, `src/*`, `workflows/*`, `config/*`, `docs/*` |
| **`T4` (`pim-repair-presence`)** | **Neon High** | `src/mypai/cli/local_pim.py`, `src/mypai/gateway/{pim,lifecycle}.py`, `web/src/components/PimView.svelte`, `workflows/dagu/dags/{pim-sync-local,morning-brief,evening-review}.yaml`, `tests/test_{local_pim,pim*,lifecycle*}.py` | `web/src/components/{ChatView,Sessions*,Board*}.svelte`, `src/mypai/gateway/{telemetry,slash_commands,routes/*}.py`, `src/mypai/mcp/*`, `docs/*` |

### Wave 2 Ownership (`workspace: "share"`, 2 Parallel Workers after Wave 1 Merge)

| Track | Model | You Own (Exclusive Write Scope) | Do NOT Touch |
| :--- | :--- | :--- | :--- |
| **`W2a` (`docs-user-gateway-mcp-inference`)** | **Helium High** | `README.md`, `docs/index.md`, `docs/user-guide.md`, `docs/architecture.md`, `docs/gateway-and-board.md`, `docs/mcp-and-tiers.md`, `docs/inference.md`, `docs/notebooklm/{README.md,VIDEO_PROMPT.md,01-mypai-vision-and-daily-experience.md,02-architecture-local-vs-cloud-and-security.md,03-local-inference-workflows-and-story-arc.md}`, deletions of `docs/diagrams.md`, `docs/principal-gateway.md`, `docs/gateway-reference.md`, `docs/mcp-servers.md`, `docs/execution-tiers.md`, `docs/inference/*.md` | `docs/{runtime-and-lifeos,sandbox-and-topology,operations,naming-and-contracts,phase-playbook,history,todo}.md`, `mkdocs.yml`, `AGENTS.md`, `tests/*` |
| **`W2b` (`docs-runtime-sandbox-ops-lint`)** | **Helium High** | `docs/runtime-and-lifeos.md`, `docs/sandbox-and-topology.md`, `docs/operations.md`, `docs/naming-and-contracts.md`, `skills/mypai/SKILL.md`, `tests/test_docs_mermaid.py`, deletions of `docs/omp-runtime.md`, `docs/lifeos-omp-architecture.md`, `docs/lifeos-upgrade-runbook.md`, `docs/sandbox-ctl.md`, `docs/sandbox-manifests.md`, `docs/services.md`, `docs/host-topology.md`, `docs/core-upgrade-flow.md`, `docs/e2e-testing.md` | `README.md`, `docs/{index,user-guide,architecture,gateway-and-board,mcp-and-tiers,inference}.md`, `docs/archive/*` |

*(Coordinator updates `mkdocs.yml`, `AGENTS.md`, `Makefile` [wiring `test_docs_mermaid.py` into `make docs`], `docs/history.md`, and `docs/todo.md` atomically during Wave 2 merge.)*

---

## 6. Legacy & Dead-Code Purge Checklist (Step 3 → 4 Coordinator Gate)

Every replacing track MUST delete its superseded code/docs in the same commit; Coordinator rejects the wave merge if any item below remains:

- [ ] Hardcoded `PRICING_REGISTRY` dict deleted from `src/mypai/inference/router.py` (replaced by SSOT `config/pricing.yml` + `src/mypai/pricing.py`).
- [ ] Stale `"qwen3.8-moe"` model ID deleted from `config/inference/strata.json` (and verified `0` references repo-wide).
- [ ] Duplicate Signal-only slash-command dispatch deleted from `src/mypai/gateway/inbound_commands.py` (replaced by unified `src/mypai/gateway/slash_commands.py`).
- [ ] Broken `bun run Review.ts prove` invocation removed/fixed in `workflows/dagu/dags/verify-local.yaml`.
- [ ] Stale `StateLog` skill reference removed from `omp/agent/` prompts/rules.
- [ ] Obsolete `docs/inference/validity-gate-evals.md` and all consolidated legacy pages (`docs/diagrams.md`, `docs/principal-gateway.md`, `docs/gateway-reference.md`, `docs/mcp-servers.md`, `docs/execution-tiers.md`, `docs/inference/*.md`, `docs/omp-runtime.md`, `docs/lifeos-omp-architecture.md`, `docs/lifeos-upgrade-runbook.md`, `docs/sandbox-ctl.md`, `docs/sandbox-manifests.md`, `docs/services.md`, `docs/host-topology.md`, `docs/core-upgrade-flow.md`, `docs/e2e-testing.md`) deleted cleanly with zero dead links in `mkdocs.yml`, `AGENTS.md`, `README.md`, or `skills/mypai/SKILL.md`.

---

## 7. Verification & Phase 20 Closing-Gate Criteria

1. **Automated Offline CI (`make all && make docs`):**

    - `ruff`, `ty`, `pytest`, TypeScript checks, Svelte `web-check` / `web-test` / `web-build`, `bridge-test`, `tests/test_docs_mermaid.py` (`0` active Mermaid diagrams with `> 9` logic blocks), and `mkdocs build --strict` (`0` warnings, `0` broken links).

2. **Tier 2 Read-Only Security & Architecture Audit (`security-arch-auditor`):**

    - Audits merged Wave 1 + Wave 2 tree before live cutover across `POST /ui/sessions/steer`, unified slash commands, live PIM read-only isolation, `OmpHooksBridge` env/error redaction, `config/pricing.yml` / `pricing-check.yaml`, and legacy purge checklist. All `P0`/`P1`/`P2` findings resolved prior to upgrade.

3. **Principal-Approved Live Cutover (`gateway_system_upgrade`):**

    - Deploy `mypai` and `local-inference` cleanly via `POST /v1/system/upgrade` (`X-MyPAI-Peers-Role: admin`).

4. **Phase 20 Live Acceptance Checks:**

    - **Execution Friction & Hooks:** `PromptProcessing.hook.ts` executes on `tiny` (`< 3 s`), `OmpHooksBridge` `PostToolUseFailure` records real error strings, `verify-local` & `lifeos-security-hygiene` succeed cleanly, `list_peers` shows zero duplicate `session:lifeos-ops` `interactive-terminal` row.
    - **Telemetry & Pricing:** Zero new `claude-shim`/`llm-call` leaks into `interactive-gui`; `omp-rpc` turns show nested `hook:*` children under Call Tree in `#/sessions`; `GET /ui/telemetry/summary` returns accurate `cost_usd` (`$0` local/`agy` plan) + `api_equiv_usd` + clean `pricing_meta`; `local-router` `/v1/models` reads rates from `~/.config/mypai/pricing.yml`.
    - **Unified Chat, Slash & Steering:** `/help`, `/status`, `/mode`, `/ps`, `/board`, and `/steer` produce identical deterministic behavior across Signal, WebUI `#/chat` (with `/` autocomplete & fullscreen toggle), and interactive streaming TTY `bin/principal-chat`; `#/sessions` `"Steer…"` popover delivers a live steer while trace modals remain strictly read-only (`401` on Bearer).
    - **PIM Live:** `local-pim doctor` passes green; `pim-sync-local` writes live `$LIFEOS_CWD/PIM/state/latest.json`; `#/pim` displays real agenda/mail; `in_meeting_quiet_presence` and `morning-brief`/`evening-review` recaps verified.
    - **Work Board Dogfooding & Gated Sandbox Trial:** `1–2` real small `non_private` Work Board `ideas` cards executed end-to-end (`intake → plan → build → verify → ship`) using `#/board` search/quick-actions/reorder; gated `antigravity-gui` sandbox trial completed and recorded.

5. **Cumulative `Phases 0 → 20` Regression Gate & Archive:**

    - Run full cumulative battery in `docs/operations.md` (adding permanent Phase 20 checks).
    - Record Phase 20 unlocks in `docs/todo.md`, condense Phase 20 into `docs/history.md`, move `docs/phase20-design-spec.md` → `docs/archive/phase20-design-spec.md`, verify `make all && make docs` green, and commit cleanly.
