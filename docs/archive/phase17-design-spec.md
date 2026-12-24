# Phase 17 Design Spec — Architecture, Naming & Execution Consolidation + Unified Decision Engine + Work Board Reliability & Ticket Ops

> **Status:** Locked via `/grill-me` (2026-12-24, baseline HEAD `26e6001`, `v0.5.0`) · **Execution Profile:** High-Throughput Swarm (`M0` clean baseline + shared contracts/migrations/clients/prompts → Wave 1 seven strictly disjoint parallel `workspace: "share"` tracks `T1`, `T2`, `T3`, `T4A`, `T4B`, `T5`, `T6` → Coordinator integration (`mypai.yml`, `src/omp-extensions/`, `make web-build`) → Wave 2 `T7` Central Naming & subsystem docs sync → Tier 2 read-only `security-arch-auditor` gate → Principal-approved live upgrade via `gateway_system_upgrade` → Real-ticket Work Board E2E [unattended + interactive] + cumulative `Phases 0 → 17` live regression gate).

> [!IMPORTANT]
> **Path A Architecture Decision (2026-12-24 · Tier 2 Audit Resolution):** Following the pre-cutover `security-arch-auditor` review (`P1-3`), the Principal locked **Path A** to eliminate split-brain Work Board orchestration:
>
> - **`BoardDispatcher` + `BoardService` is the single Work Board orchestrator** (WIP caps, 6-class error router, null-`runId`/staleness reconciler, `DecisionEngine` `plan_review` & `ship_review` gates via `kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`, atomic same-lane merge, read-only plan/artifact/run viewer, and per-stage dispatch across the 8 Work Board stage DAGs).
> - **`HitlBridge` + `hitl-smoke.yaml` bridges general Dagu `v2.31.1` `action: human.task` & `approval` steps** (`complete`/`push-back` with optimistic `expectedIteration`) through `DecisionEngine` and Principal Gateway.
> - **Deleted as incompatible/redundant:** `work-board-pipeline.yaml` (DAG count `24 → 23`), `wb-` root pipeline run ID contract, `BoardDispatcher.dispatch_pipeline()`, and `board-stage stage-hitl`. References below in the original design plan are updated to reflect Path A.

---

## 1. Objective & Architectural Principles

Phase 17 delivers both P1 tracks from [Backlog & TODO](../todo.md) plus a full architectural consolidation sweep in one cohesive cutover so every subsystem obeys **one clear entrypoint per feature**, **strict separation of concerns**, and **zero legacy shims or split-brain implementations**:

- **Central Naming & Architecture SSOT (`docs/naming-and-contracts.md`):** Establish one authoritative contract table covering systemd units, binaries, MCP servers/tools, HTTP routes, entity ID prefixes, logical model-class aliases, environment variables, and config keys — paired with immediate legacy deletion (`bin/mypai-principal-gateway` → `bin/mypai-gateway`, `bin/workflow-{inform,approval}` collapsed into `bin/principal-{inform,approval,ask} --from-dagu`, `bin/llm-judge` deleted, duplicate `/routing` route alias deleted, compat shims purged, and informal port literals swept out of source comments/docstrings/strings).
- **Capability-Aligned Logical Model Aliases:** Replace concrete physical local model names (`qwen3.8-flash-next`, `nanbeige4.3-3b`, `qwen3-embedding`, `kokoro`, `whisper-1`) across `router.yml`, `omp/agent/{models,config,lifeos-config}.yml`, `gateway.yml`, CLIs, and DAGs with stable capability IDs (`chat`, `tiny`, `embedding`, `fim`, `stt`, `tts`, `image`, `rerank`). Physical model names live strictly in `config/inference/router.yml`, `config/inference/strata.json`, `local-inference.yml`, and router telemetry metadata (`X-MyPAI-Resolved-Model`), making future model swaps a single-file change.
- **4 Strictly Bounded Service-Aligned MCPs (100% MCP-First):** Every control-plane daemon maps 1-to-1 to one MCP server with zero overlap: `principal` (`mypai-gateway`: human I/O + Work Board `board_*` + admin `gateway_system_*`), `peers` (live conversational peers only: `pid:*` + `session:*`; strip `dagu:*`, `run_once`, and `spawn_peer`), `workflow` (`mypai-dagu`: durable DAGs, `inline_spec` one-shots, and HITL with `PEERS_ROLE` + privacy-boundary gating), and `local-tools` (`local-router` + `xberg`).
- **One Unified Human-Escalation & Decision Engine (`src/mypai/gateway/decisions.py`):** Retire the fragmented split between `delegation.py` (`peer-controller`), `validity_gate.py`, unconfigurable `omp` terminal timeout escalations, and ad-hoc Dagu gates. Route **all** human decisions (`approval`, `ask`, `omp` 90s AFK terminal escalations, and Dagu `human.task` / Work Board `plan_review` & `ship_review`) through one configurable, fail-closed `DecisionEngine` with 1 policy table in `config/gateway.yml`, 1 verdict schema, 3 explicit modes (`human_only` | `advisory` | `delegate`), 2 runner profiles (`direct_llm` + `tool_agent`), and externalized prompt SSOT (`omp/agent/prompts/judges/*.md`).
- **Deep Architectural Fragmentation Sweep:** Eliminate all remaining codebase split-brains in the same cutover — externalize all 7 inline Python LLM prompts into `omp/agent/prompts/` (fixing the `voice_realtime.py` vs. `routes/voice.py` voice-prompt divergence), unify router/gateway/XDG env resolution in `src/mypai/defaults.py`, unify internal HTTP clients & JSON/code-fence/NDJSON helpers, fix `agy_telemetry.py` `"caller_type": "interactive-gui"` + strict `CallerType` validation, merge `PrincipalChatController` & `ManagedAgentSession` RPC supervision boilerplate, unify `informs.py` vs. `routing.py` delivery & callback retry state machines, and eliminate duplicated `base.yaml` `handler_on: failure:` / `LIFEOS_*` / inline `python3 -c` mood & PIM blocks across all 22 Dagu DAGs.
- **Dagu `v2.31.1` HITL Bridge & Work Board Reliability (Path A):** Keep `BoardDispatcher` + `BoardService` as the **single** Work Board orchestrator dispatching the 8 stage DAGs across the 7 existing queues, with `DecisionEngine` gates (`kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`). Keep `HitlBridge` + `hitl-smoke.yaml` strictly for general Dagu **processless `action: human.task`** & `approval` workflows (`complete`/`push-back` with optimistic `expectedIteration`). Fix `WK-d350` via fast pre-dispatch `agy-call --probe` + Doctor check + aligned `--print-timeout` + null-runId/staleness reconciler; capture real stderr and `lifeos-review-prove.txt` into a 6-class `error_class` deterministic error router (`verify_error` → rewind to `building`, `infra_unavailable` → backoff); silence routine stage-failure spam; ship full Board UI/API parity (`plan`/`artifacts`/`run` strictly read-only viewer, inline card editing, plan-stage `request_changes`, badges, compact timelines); and add atomic same-lane ticket merge (`y → x`).

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

Phase 17 adds **zero** new network listeners, systemd units, or sandbox capabilities (`mypai.yml` only updates the binary roster for `mypai-gateway`, `principal-mood`, and deleted scripts). It adds one PostgreSQL migration (`015_phase17_board_reliability_and_hitl.sql`), role/privacy enforcement on `workflow-mcp`, new gateway-backed MCP tools on `principal-mcp`, the unified `DecisionEngine` + Dagu HITL bridge inside `mypai-gateway`, and read-only board endpoints. Because Phase 17 restructures cross-harness execution, MCP boundaries, human-escalation delegation, and Work Board orchestration, a **Tier 2 read-only `security-arch-auditor` gate** runs after Wave 2 merge and **before** Step 4 live cutover:

| Boundary / Surface | Phase 17 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **Unified `DecisionEngine` Safety Floor (`T4A`)** | Consolidates `delegation.py` + `validity_gate.py` + terminal escalations + Dagu `human.task` behind `decisions.py`. | **Hard non-overridable Python invariant:** `risk == "high"` (including `/v1/system/{upgrade,restart}`, secret-touching ops, destructive mutations, privacy downgrades) can **NEVER** resolve via `delegate` — enforced deterministically as `human_only` (optional `advisory` note only). Every LLM error, timeout, malformed JSON, low/medium confidence (when `require_high_confidence: true`), or `ask` lacking `cited_rule` + concrete `answer` **fails closed to `escalate_human`**. Prompt-injection blast radius is bounded by read-only execution (`direct_llm` = 0 tools; `tool_agent` = strictly `read,grep,glob`) and full audit/calibration logging. |
| **Cloud `agy` → `workflow-mcp` (`T3`)** | Adds `PEERS_ROLE` policy enforcement + cloud privacy-boundary guard on `dagu_execute` (`inline_spec`) and `dagu_change`. | Cloud harnesses (where `~/agent-private/lifeos` is unmounted) are **blocked** from submitting `inline_spec` or `dagu_change` specs targeting `lifeos=true` workers or referencing private paths (`agent-private`, `LIFEOS_CWD`, `USER/`, `MEMORY/`, `PIM/`). Private LifeOS/PIM tasks from cloud MUST traverse the policy-prompted, `DecisionEngine`-governed `session:lifeos-ops` airlock. `AGY_EPHEMERAL=1` continues to hard-disable `workflow-mcp`. |
| **MCP Role Gating (`T3`)** | Uniform `PEERS_ROLE` (`limited < peer < coordinator < admin`) enforced across `peers-mcp`, `workflow-mcp`, and `principal-mcp` admin ops. | `workflow-mcp`: `limited` → `dagu_read`/`dagu_watch` only; `peer` → + `dagu_execute` on non-admin named DAGs; `coordinator`/`admin` → + `inline_spec`/`dagu_change` (subject to cloud privacy guard); `add_worker`/`upgrade` remain `admin`-only. `principal-mcp`: `gateway_system_upgrade` and `gateway_system_restart` require `PEERS_ROLE=admin` AND pass through Gateway host preflight + `HIGH-RISK` Principal approval. |
| **Peers MCP Attack Surface Reduction (`T3`)** | Deletes `peers:run_once`, `peers:spawn_peer`, `src/mypai/mcp/peers/workers.py`, and `dagu:*` peer controls. | Eliminates unqueued, unlogged subprocess spawning (`omp-rpc`, `lifeos-rpc`, `agy-acp`) from `peers-mcp`, removing an unprompted alternate entry into `lifeos` and preventing VRAM contention outside Dagu queues. |
| **Same-Lane Ticket Merge (`T4B`, `T6`)** | Adds `POST /{v1,ui}/board/cards/{target_id}/merge`, `board_merge`, `/board merge <y> <x>`. | Enforces `source.status == target.status`, both in non-active lanes (`ideas`, `blocked`, `someday`), both `active_dagu_run_id IS NULL`, and **hard-refuses `private_required → non_private` with HTTP `409 Conflict`**. |
| **Read-Only Live Run & Artifact Viewer (`T4B`, `T6`)** | Adds `GET /{v1,ui}/board/cards/{id}/{plan,artifacts,artifacts/{name},run}` and `GET /v1/board/cards/{id}/evidence/{pack_id}/diff.html`. | Artifact reads validate symlink-free containment strictly within the card's `work_root` / `plans/` / `evidence/` directory. `GET /{v1,ui}/board/cards/{id}/run` is strictly read-only (`GET` only, zero Dagu mutate controls). `/ui/*` stays gated by UI cookie; `/v1/*` by Bearer token. |
| **Dagu HITL Bridge (`T4B`, `T5`, Path A)** | `mypai-gateway` polls Dagu `waiting` steps (`human.task`/`approval`) on general DAGs (verified with `hitl-smoke.yaml`) and resolves them via Dagu REST API upon decision. | Loopback Basic-Auth only (`DAGU_AUTH_BASIC_*`), optimistic concurrency via `expectedIteration`, routed through `DecisionEngine` + Principal Attention Queue / Board UI / Signal owner allowlist (`SIGNAL_OWNER_UUID`). |
| **Manifest & Binary Roster (`Coordinator`)** | Renames `bin/mypai-principal-gateway` → `bin/mypai-gateway`; adds thin `bin/principal-mood`; deletes `bin/llm-judge`, `bin/workflow-{inform,approval}`. | Zero new sandbox capabilities, mounts, sockets, or network listeners in `mypai.yml`, `local-inference.yml`, `signal.yml`, or `syncthing.yml`. |

---

## 3. Locked Subsystem Contracts

### 3.1 Central Naming Contract, Logical Model Aliases & Shared Foundations (`M0`, `T1`, `T2`, `T7`)

1. **SSOT Document (`docs/naming-and-contracts.md`):**

    - Canonical single reference linked from `AGENTS.md` and `mkdocs.yml`, defining systemd units & 1:1 binary names (`mypai-gateway.service` ↔ `bin/mypai-gateway`), all 4 MCP servers & exact tool rosters, canonical HTTP routes & `/v1` ↔ `/ui` parity, entity ID prefixes (`IN-`, `AK-`, `AP-`, `AT-`, `CL-`, `WK-`, `EP-`, `PL-`, `TN-`, `MR-`), logical model-class IDs, canonical environment variables, and active external-CLI adapters (`bin/claude-shim`, `bin/codex-shim`).

2. **Capability-Aligned Logical Model-Class IDs (`T1`):**

    | Logical Model ID (Canonical) | Router Backend (`router.yml`) | Physical Model (Current SSOT in `router.yml` / `strata.json` / `local-inference.yml`) | `omp` Role Assignments (`omp/agent/config.yml`) |
    | :--- | :--- | :--- | :--- |
    | `chat` | `backends.chat` | `qwen3.8-flash-next` (`efforts: [low, medium, xhigh]`) | `default` (`:medium`), `smol` (`:low`), `slow` (`:xhigh`), `plan` (`:xhigh`), `review` (`:xhigh`), `task` (`:medium`), `scout` (`:low`), `patcher` (`:low`), `debugger` (`:xhigh`), `security-reviewer` (`:xhigh`), `orchestrator` (`:xhigh`), `advisor` (`:medium`), `vision`, `memory` (`:low`) |
    | `tiny` | `backends.tiny` | `nanbeige4.3-3b` | `tiny`, `judge`, `commit`, `widget`; also `gateway.yml` `chat.summary_model: tiny` & `router.yml` `dictation_cleanup.model: tiny` |
    | `embedding` | `backends.embedding` | `qwen3-embedding` (`Qwen3-Embedding-0.6B`) | `mnemopi.embeddingModel: embedding` |
    | `fim` | `backends.fim` | `sweep-next-edit-1.5B` | `config/zed/settings.fim.json` |
    | `stt` | `backends.stt` | `parakeet-tdt-0.6b-v3` | `dictation: llama.cpp/stt` |
    | `tts` | `backends.tts` | `kokoro` | `speech: llama.cpp/tts` |
    | `image` | `backends.image` (disabled) | `z-image-turbo` | `image: llama.cpp/image` |
    | `rerank` | `backends.rerank` (disabled) | `qwen3-reranker` | *(reserved)* |

    - `local-router` accepts each canonical logical ID as `alias:` and stores `physical_model:` solely for backend dispatch, telemetry DB logging, `/status`, and response header `X-MyPAI-Resolved-Model`.
    - All stale model entries/aliases (`qwen3.6-35B-A3B`, `qwen3`, `qwen3.6-moe`, `qwen3.6`, `qwen2.5-coder-fim`, `qwen2.5-coder-1.5b`, `nanbeige`, `kokoro-tts`) are deleted.

3. **Prompt SSOT, Env/Client Unification & Entrypoint Consolidation (`M0`, `T1`, `T2`, `T4A`, `T5`):**

    - **Externalized Prompt SSOT (`src/mypai/prompts.py` + `omp/agent/prompts/`):** Move `load_prompt_asset()` from `chat_memory.py` into shared `src/mypai/prompts.py` (fail-closed) and externalize all 7 remaining inline Python prompts plus unified judge prompts:
      - `omp/agent/prompts/judges/policy-judge.md` (replaces `peer-controller.md`)
      - `omp/agent/prompts/judges/review-judge.md` (replaces `VALIDITY_GATE_SYSTEM_PROMPT` + plan review)
      - `omp/agent/prompts/voice-assistant.md` (resolves `voice_realtime.py` vs. `routes/voice.py` split-brain!)
      - `omp/agent/prompts/dictation-cleanup.md` (from `dictation.py`)
      - `omp/agent/prompts/board-privacy-classifier.md`, `board-planner.md`, `board-verifier.md` (from `board_stage.py`)
      - `omp/agent/prompts/signal-harvester.md` (from `signal_harvest.py`)
      - `omp/agent/prompts/media-briefing.md` (from `local_media.py`)
    - **Canonical Env & Shared HTTP/Utility Layer (`src/mypai/defaults.py`, `src/mypai/http_clients.py`):**
      - Standardize router URL resolution on `normalize_router_base_url()` (`LOCAL_ROUTER_BASE_URL` → `OPENAI_BASE_URL` → `DEFAULT_ROUTER_BASE_URL`), retiring `LOCAL_ROUTER_URL` and `LLAMA_CPP_BASE_URL`.
      - Centralize `resolve_gateway_url()`, `resolve_gateway_token()`, and XDG/`$LIFEOS_CWD` path expansion in `src/mypai/defaults.py`.
      - Extract shared `RouterClient`, `GatewayClient`, `DaguClient`, `strip_code_fence()`, `extract_openai_choice_text()`, and `extract_openai_usage()` into `src/mypai/http_clients.py` (keeping `agy_telemetry.py` stdlib-only for fast Stop-hook startup).
      - Unify `omp`/`agy` NDJSON stdout parsers into `src/mypai/cli/common.py` (deleting duplicate in `shim_common.py`), deduplicate `find_omp_binary` → `find_real_binary`, fix `agy_telemetry.py` `"caller_type": "interactive-gui"`, and enforce `CallerType | None` in `TurnTelemetryUpsertRequest`.
    - **Entrypoint Consolidation:**
      - Rename `bin/mypai-principal-gateway` → `bin/mypai-gateway`.
      - Delete `bin/workflow-inform` and `bin/workflow-approval`; add `--from-dagu` (`--step NAME`) uniformly to `bin/principal-{inform,approval,ask}`.
      - Delete `bin/llm-judge` and `src/mypai/cli/llm_judge.py` (`bin/llm-call --json-schema` is canonical).
      - Add `local-pim recap` (inside `bin/local-pim`) and thin `bin/principal-mood` (`trigger` subcommand using `GatewayClient`) to delete the duplicated 35–50 line inline `python3 -c` blocks from `morning-review.yaml`, `evening-review.yaml`, and `daily-digest.yaml`.
      - Sweep informal port literals out of docstrings/comments/prompts and duplicate hardcoded URLs outside `src/mypai/defaults.py`.

---

### 3.2 Unified Human-Escalation & Decision Engine (`M0`, `T4A`, `T4B`)

1. **Single Funnel (`src/mypai/gateway/decisions.py`, deleting `delegation.py` & `validity_gate.py`):**

    - **Normalized Input (`DecisionRequest`):** Covers all escalation & gate kinds uniformly: `kind ∈ {"approval", "ask", "dagu_hitl", "board_triage"}`, `source`, `origin_type` (`session` | `terminal_escalate` | `mcp` | `workflow` | `board`), `dag_name?`, `step_name?`, `risk_level` (`low` | `normal` | `high`), `presence_state` (`active` | `afk` | `dnd`), `title`, `summary`, `options?`, `form_schema?`, `context_artifacts?`, `deterministic_checks?` (`test_status`, `goal_status`).
    - **Single Verdict Schema (`DecisionVerdict`):**
      - `decision`: `"approve" | "revise" | "deny" | "escalate_human" | "escalate_high_risk"`
      - `confidence`: `"high" | "medium" | "low"`
      - `reason`: non-empty string
      - `cited_rule`: `str | None` (mandatory when approving an `ask`)
      - `answer`: `str | None` (mandatory when approving an `ask`)
      - `inputs`: `dict[str, Any] | None` (typed values for Dagu `human.task` `complete` or `push_back` feedback)
      - `checks`: `list[str]` (structured review findings)
    - **2 Explicit Runner Profiles (Configurable under `decisions.judges` in `config/gateway.yml`):**
      - `review-judge` (`runner: direct_llm`, model `chat`, `reasoning_effort: medium`, `max_tokens: 2048`, `timeout_seconds: 90.0`, prompt `omp/agent/prompts/judges/review-judge.md`): single-turn HTTP via `RouterClient` with pre-packed bounded `PREFERENCES.md`, `GOALS.md`, plan/diff/evidence.
      - `policy-judge` (`runner: tool_agent`, `omp-call --local --lifeos --ephemeral --silent --no-lifeos-prompt --tools read,grep,glob`, `timeout_seconds: 30.0`, prompt `omp/agent/prompts/judges/policy-judge.md`): read-only local LifeOS agent when dynamic file lookup is needed.
    - **3 Policy Modes & Default Rule Matrix (`config/gateway.yml` → `decisions.policies`):**
      - **Hard Safety Floor (non-configurable override in Python):** `risk_level == "high"` NEVER runs in `delegate` mode (downgraded to `advisory` if configured, else `human_only`).
      - **Default Rules (matched top-to-bottom, explicit first-match wins; fallback = `human_only`):**

        | Rule Target (`kind` / `origin` / `step`) | Risk | Default Mode | Judge Profile | Additional Guard |
        | :--- | :--- | :--- | :--- | :--- |
        | Any request (`*`) | `high` | `human_only` *(or `advisory` on Work Board)* | *(none / `review-judge` advisory)* | **Hard floor:** never auto-approved |
        | `approval` / `ask` · `source: session:lifeos-ops` | `low`, `normal` | `delegate` | `policy-judge` (`tool_agent`) | `ask` requires `cited_rule` + `answer` |
        | `approval` · `origin_type: board` · `step_name: plan_review` | `low` | `delegate` | `review-judge` (`direct_llm`) | Replaces blind `risk_level == "low"` auto-approve; `require_high_confidence: true` |
        | `approval` · `origin_type: board` · `step_name: plan_review` | `normal`, `high` | `advisory` | `review-judge` (`direct_llm`) | Attaches verdict/checks to human review |
        | `approval` · `origin_type: board` · `step_name: ship_review` | `low` | `delegate` | `review-judge` (`direct_llm`) | 6-condition invariant (`test_status in (pass, none)`, `goal_status == pass`, `confidence == high`) |
        | `approval` · `origin_type: board` · `step_name: ship_review` | `normal`, `high` | `advisory` | `review-judge` (`direct_llm`) | Attaches verdict/checks to human review |
        | `approval` / `ask` · `origin: terminal_escalate` (`omp` 90s AFK) | `low`, `normal` | `human_only` | *(opt-in `policy-judge`)* | Configurable in `gateway.yml` (supports `presence: [afk, dnd]`) |
        | `dagu_hitl` · any other DAG (`*`) | `low`, `normal` | `human_only` | *(opt-in `policy-judge` / `review-judge`)* | Configurable per DAG/step in `gateway.yml` |

    - **Unified Delivery, Callback & RPC Supervision (`T4A`):**
      - Extract `src/mypai/gateway/delivery.py` unifying desktop → quiet-check → messenger-fallback → attention-queue delivery (used by `informs.py` and `routing.py`), `deliver_callback_with_retry()` (used by `approvals.py` and `informs.py`), and `format_resolved_via()` (deleting duplicate `_format_ask_via`), plus service-owned desktop-close + SSE-publish side effects (eliminating route-handler duplication).
      - Extract `src/mypai/gateway/rpc_session_base.py` consolidating shared `OmpRpcProcess` frame parsing, turn tracking, crash handling, and `ensure_running`/`send_message` supervision between `PrincipalChatController` (`chat.py`) and `ManagedAgentSession` (`sessions.py`).

---

### 3.3 4-Server Service-Aligned MCP Surface & Execution Boundaries (`T3`, `T4A`)

1. **MCP Server Roster (4 Servers, Zero Overlap):**

    | MCP Server | Backend Plane | Exposed Tools | Role / Privacy Policy |
    | :--- | :--- | :--- | :--- |
    | `principal` (`bin/principal-mcp`) | `mypai-gateway` | **Human I/O:** `principal_inform`, `principal_ask_question`, `principal_request_approval`, `principal_list_approvals`, `principal_react`, `principal_gateway_health`<br>**Work Board:** `board_list`, `board_get`, `board_create`, `board_update`, `board_action` (`promote`\|`approve_plan`\|`request_changes`\|`replan`\|`ship`\|`park`\|`resume`\|`privacy_scope`), `board_merge`, `board_plan`<br>**Host Ops:** `gateway_system_upgrade`, `gateway_system_restart` | `gateway_system_*` requires `PEERS_ROLE=admin` (`X-MyPAI-Peers-Role`) and triggers Gateway host preflight + `HIGH-RISK` Principal approval. |
    | `peers` (`bin/peers-mcp`) | Live conversational agent mesh (`daemon.sock` + Gateway `/v1/sessions`) | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | Strictly live `pid:*` terminals and named `session:*` peers (`principal-chat`, `lifeos-ops`). **`spawn_peer`, `run_once`, `workers.py`, `dagu:*` discovery/cancel, and `meta.legacy_type` are DELETED.** |
    | `workflow` (`bin/workflow-mcp`) | `mypai-dagu` (`/dagu/mcp` stdio proxy) | `dagu_read`, `dagu_change`, `dagu_execute` (named DAGs, `inline_spec` one-shots, HITL `approve`/`reject`/`push_back`), `dagu_watch` | Enforces `PEERS_ROLE` (`limited`: read/watch; `peer`: + execute non-admin named DAGs; `coordinator`/`admin`: + `inline_spec`/`dagu_change`; `add_worker`/`upgrade`: `admin` only) + **cloud privacy guard** blocking `lifeos=true` / private paths in `inline_spec`/`dagu_change` from cloud harnesses. Hard-disabled when `AGY_EPHEMERAL=1`. |
    | `local-tools` (`bin/local-tools-mcp`) | `local-router` + `xberg` | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | Uses `RouterClient` and canonical logical model IDs (`stt`, `tts`, `embedding`, `image`). |

2. **Execution-Path & Limit Contract:**

    - **`session:principal-chat`:** Fast interactive human conversation (`120s` target, `300s` hard turn timeout, `16_384` thinking-char display cap). `omp/agent/prompts/principal-chat.md` states these limits explicitly and delegates long/multi-step work to `workflow-mcp` (`dagu_execute` named DAG or `inline_spec`) or `principal-mcp` (`board_create`), and quick local private LifeOS/PIM tasks to `session:lifeos-ops`. When `chat.py` hits the `300s` turn cap, it surfaces an explicit, actionable timeout + delegation message instead of an opaque abort.
    - **`session:lifeos-ops`:** Warm persistent local-only privacy airlock (`unload_on_idle: 1800s`, `<120s` quick private LifeOS/PIM tasks, governed by `DecisionEngine` `policy-judge`). Never bypassed by cloud `inline_spec` runs.
    - **Durable/Long Background One-Shots:** Executed via `workflow-mcp` `dagu_execute(action="enqueue", targetType="inline_spec", spec=..., queue=..., wait=...)` so runs serialize cleanly on Dagu queues and never contend unqueued for local VRAM.
    - **Intra-Harness Multi-Turn Subtasks:** Handled by each harness's native subagent mechanism (`omp` `task`, `agy` `invoke_subagent`/`/swarm`).

---

### 3.4 Work Board Orchestration (`BoardDispatcher` + `BoardService`) & Dagu `v2.31.1` HITL Bridge (`M0`, `T4B`, `T5` — Path A)

1. **Single Work Board Orchestrator (`BoardDispatcher` + `BoardService`, 8 stage DAGs) & General `HitlBridge` (`hitl-smoke.yaml`):**

    - **Work Board (Gateway-driven):** `BoardDispatcher` + `BoardService` is the single orchestrator across the 8 stage DAGs (`intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial`) on the existing 7 queues (`exec-local`, `intake-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`), enforcing WIP caps, 6-class error routing, null-`runId`/staleness reconciliation, `DecisionEngine` gates (`kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`), atomic same-lane merge, and read-only plan/artifact/run inspection.
    - **General Dagu HITL (`src/mypai/gateway/hitl_bridge.py`):**
      - Polls Dagu for `waiting` runs (`human.task` and `approval` steps) across general Dagu DAGs (verified with `hitl-smoke.yaml`; 23 canonical DAGs total after removing `work-board-pipeline.yaml`, `dispatch_pipeline()`, and `board-stage stage-hitl`).
      - Routes every newly detected waiting step through the unified **`DecisionEngine`** first:
        - If policy is `delegate` and verdict is `approve` / `revise` / `deny` (passing guards): resolves the Dagu step directly via `complete` / `push-back` / `reject` with optimistic `expectedIteration` and records audit trail.
        - If policy is `human_only`, `advisory`, or `escalate_human`: surfaces it in the unified Principal Attention Queue (with advisory notes attached if `advisory`), and Principal resolution forwards back to Dagu with optimistic `expectedIteration` checking.
    - **DAG Boilerplate Elimination (`T5`):**
      - `workflows/dagu/base.yaml` becomes the true SSOT for `handler_on: failure:` (calling `principal-inform --from-dagu`) and shared `LIFEOS_DIR` / `LIFEOS_CWD` env vars.
      - Strip redundant per-DAG `handler_on: failure:` and `LIFEOS_*` env copies across general DAGs; override `handler_on: failure:` ONLY where semantically different (Work Board stage DAGs → programmatic `board-stage complete --outcome fail`; `lifeos-security-hygiene` → urgent override).
      - Replace inline `python3 -c` blocks in `morning-review.yaml`, `evening-review.yaml`, and `daily-digest.yaml` with `principal-mood trigger` and `local-pim recap`.

---

### 3.5 Work Board Liveness (`WK-d350`), Failure Taxonomy, Programmatic Error Routing & Quiet Notifications (`M0`, `T2`, `T4A`, `T4B`, `T5`)

1. **Runner Liveness & Fail-Fast (`WK-d350`):**

    - **`agy-call --probe` (fast 10–15s liveness check):** Lightweight pre-dispatch probe verifying `headless-agy` sandbox + binary + backend/auth reachability without running an agent turn. Invoked by `board-stage build --runner agy` before starting work and exposed in `GET /v1/health` / `GET /v1/overview` + `Doctor.ts`. Fails immediately with `error_class="infra_unavailable"` and `"runner unavailable: headless-agy probe failed (<detail>)"` instead of burning 5 minutes on `DEADLINE_EXCEEDED` (`rc=3`).
    - **Aligned Stage Timeouts:** `board-stage build` passes an explicit stage-appropriate `--print-timeout` (e.g. `20m`, aligned with `build-cloud.yaml`'s `1800s` cap and configurable via `config/gateway.yml`).
    - **Stuck-Card & Zombie-Run Reconciler (`board_dispatcher.py`):** Reconciles cards in active statuses (`planning`, `building`, `verifying`, `shipping`) **even when `active_dagu_run_id IS NULL`** and enforces wall-clock staleness (`now - stage_started_at > stage_timeout_seconds + grace_seconds`) against Dagu's `startedAt`.

2. **Root-Cause Capture, 6-Class Failure Taxonomy & Deterministic Routing (`board.py`):**

    - **`error_class` Enum:** `infra_unavailable | timeout | build_error | verify_error | policy_violation | unknown`.
    - **Real Error Capture:** Stage DAGs capture real step stderr/stdout tails + `BoardStageError` details into a stage error file and pass `--error-class` + `--error-file` to `board-stage complete --outcome fail`. `verify-local.yaml` captures stdout+stderr into `${EVIDENCE_DIR}/lifeos-review-prove.txt` (surfacing failures into `error_detail`), and `cmd_verify_audit` reads `lifeos-review-prove.txt` into the audit prompt & `summary_json`.
    - **Deterministic Routing Table:**

        | `error_class` | Deterministic Gateway Action | Attempt Budget Impact | Principal Notification |
        | :--- | :--- | :--- | :--- |
        | `verify_error` | Rewind stage back to **`building`** with structured `error_detail` + `lifeos-review-prove.txt` excerpt attached as fix context (never re-runs `verify` on an unchanged `build_commit_sha`). Parks `blocked` at `max_attempts`. | Increments `attempt_count` | None until terminal `blocked` |
        | `infra_unavailable` | Exponential backoff (`backoff_until`: `60s` → `180s` → `600s`) and requeue without burning code attempts (`infra_retry_count` capped at `3`, then parks `blocked`). | Increments `infra_retry_count` only | None until terminal `blocked` |
        | `build_error` / `timeout` | Retries stage up to `max_attempts` (`3`) with captured `error_detail` in `board_events`, then parks `blocked`. | Increments `attempt_count` | None until terminal `blocked` |
        | `policy_violation` | Parks `blocked` **immediately** (0 retries). | No retry | Single `urgency="normal"` inform |
        | `unknown` | Optional bounded `DecisionEngine` triage (`kind="board_triage"`) classifies root cause or parks `blocked` after `max_attempts` with concise triage summary. | Increments `attempt_count` | Single `urgency="normal"` inform on terminal `blocked` |

3. **Quiet-by-Default Notification Policy (`config/gateway.yml`, `informs.py`, `workflows/dagu/`):**

    - **Work Board DAGs:** Zero `principal-inform` calls in `handler_on.failure`. Gateway emits **zero** alerts on retries, `verify_error` rewinds, or transient `infra_unavailable` backoffs, and emits **one `tier="info"`, `urgency="normal"` inform** only on terminal `blocked` (or `human.task` escalation).
    - **General Dagu DAGs:** `config/gateway.yml` adds `notifications.workflows` (`default_failure_urgency: normal`, `urgent_dags: ["lifeos-security-hygiene"]`, `failure_cooldown_seconds: 3600` backed by `workflow_failure_cooldowns` table).

---

### 3.6 Board API Parity, UI Contracts & Same-Lane Ticket Merge (`M0`, `T4B`, `T6`)

1. **PostgreSQL Migration (`src/mypai/gateway/migrations/015_phase17_board_reliability_and_hitl.sql`):**

    - Alter `board_cards`: add `error_class TEXT`, `error_detail TEXT NOT NULL DEFAULT ''`, `infra_retry_count INTEGER NOT NULL DEFAULT 0`, `backoff_until TIMESTAMPTZ`, `stage_started_at TIMESTAMPTZ`, `dagu_pipeline_run_id TEXT`, `dagu_hitl_step TEXT`, `dagu_hitl_attempt_id TEXT`, `merged_from_ids JSONB NOT NULL DEFAULT '[]'::jsonb`.
    - Alter `board_events`: add `error_class TEXT`, `stage TEXT`, `actor TEXT`.
    - Add table `workflow_failure_cooldowns (dag_name TEXT PRIMARY KEY, last_error_hash TEXT NOT NULL, last_notified_at TIMESTAMPTZ NOT NULL, suppressed_count INTEGER NOT NULL DEFAULT 0)`.
    - Add table `decision_audit (id TEXT PRIMARY KEY, kind TEXT NOT NULL, origin_type TEXT NOT NULL, source TEXT NOT NULL, risk_level TEXT NOT NULL, policy_mode TEXT NOT NULL, judge_name TEXT, decision TEXT NOT NULL, confidence TEXT, reason TEXT NOT NULL, cited_rule TEXT, checks_json JSONB NOT NULL DEFAULT '[]'::jsonb, auto_resolved BOOLEAN NOT NULL DEFAULT FALSE, target_entity_id TEXT, duration_ms INTEGER, created_at TIMESTAMPTZ NOT NULL DEFAULT now())`.

2. **New & Unified Board HTTP Endpoints (`/v1/board/*` ↔ `/ui/board/*` Parity):**

    - **Delete:** `POST /{v1,ui}/board/cards/{id}/routing` (keep canonical `/privacy-scope`).
    - **Add (both `/v1` and `/ui`):**
      - `GET /{v1,ui}/board/cards/{id}/plan` — structured `PL-*.json` content, `plan_id`, `plan_path`, `plan_summary`.
      - `GET /{v1,ui}/board/cards/{id}/artifacts` & `/{name}` — lists and reads validated stage artifacts (plan JSON, evidence packs, `lifeos-review-prove.txt`, `diff.html`).
      - `GET /v1/board/cards/{id}/evidence/{pack_id}/diff.html` — `/v1` parity with `/ui`.
      - `GET /{v1,ui}/board/cards/{id}/run` — strictly read-only live run status + step list + step stdout/stderr tail proxied from Dagu (zero mutate actions) + secondary Dagu link.
      - `POST /{v1,ui}/board/cards/{target_id}/merge` — body `{"source_id": "WK-..."}`.
    - **Extend:** `POST /{v1,ui}/board/cards/{id}/request-changes` enabled on `needs_plan_approval` and `planned` (in addition to `review`), accepting required `feedback` note and driving Dagu `human.task` `push_back`.

3. **Same-Lane Ticket Merge (`y → x`) Contract:**

    - **Eligibility:** `source_id != target_id`; `source.status == target.status`; status in `{"ideas", "blocked", "someday"}`; both `active_dagu_run_id IS NULL`.
    - **Privacy Guard:** Merging `private_required → non_private` returns HTTP **`409 Conflict`**.
    - **Atomic Transaction:** Appends `## Merged from <WK-y>: <source.title>\n\n<source.description>` to `target.description`, updates `target.priority = max(target.priority, source.priority)`, upgrades `target.risk_level` to the higher risk, appends `source.id` to `target.merged_from_ids`, records a `card_merged` event on `target`, **hard-deletes `source`**, and publishes SSE `"board"`.
    - **Surfaces:** `POST /{v1,ui}/board/cards/{target_id}/merge`, `principal-mcp` `board_merge(source_id, target_id)`, Signal `/board merge <source> <target>`, and "Merge into…" picker in `BoardCardDetailModal.svelte`.

4. **WebUI (`BoardView.svelte`, `BoardCardDetailModal.svelte`, `BoardRunLogModal.svelte`):**

    - Read-only `PL-*` plan & stage artifact viewer (`plan`, `evidence`, `lifeos-review-prove.txt`, `diff.html`) in `BoardCardDetailModal`.
    - Inline card field editing form (`PATCH /ui/board/cards/{id}` for `title`, `description`, `repo_path`, `priority`, `risk_level`).
    - Plan-stage `request_changes` with feedback textarea on `needs_plan_approval` and `planned` cards.
    - Compact failure/retry badge (`error_class`, `attempt/max`, concise snippet), enriched single-line timeline rows, strictly read-only live run drawer (`GET /ui/board/cards/{id}/run`) + secondary Dagu link, and same-lane "Merge into…" picker.

---

## 4. Execution Plan & Strictly Disjoint File-Ownership Table

Executed under the **High-Throughput Swarm Profile** ([Phase Design Playbook](../phase-playbook.md)):

| Milestone / Track | Model Pin | `You own` (Strictly Disjoint Editable Files) | `Do NOT touch` |
| :--- | :--- | :--- | :--- |
| **`M0` Baseline & Shared Foundations** *(single-threaded)* | **Neon High** | `docs/phase17-design-spec.md`, `mkdocs.yml`, `docs/todo.md`, `docs/phase-playbook.md`, `docs/naming-and-contracts.md` *(initial contract skeleton)*, `src/mypai/defaults.py`, `src/mypai/prompts.py` *(new)*, `src/mypai/http_clients.py` *(new)*, `omp/agent/prompts/{voice-assistant,dictation-cleanup,board-privacy-classifier,board-planner,board-verifier,signal-harvester,media-briefing}.md`, `omp/agent/prompts/judges/{policy-judge,review-judge}.md` *(delete `peer-controller.md`)*, `src/mypai/gateway/migrations/015_phase17_board_reliability_and_hitl.sql`, `src/mypai/gateway/board_schemas.py`, `src/mypai/gateway/config.py`, `src/mypai/gateway/routes/common.py` *(new `read_json_dict`)*, `config/gateway.yml` | Wave 1/2 implementation files |
| **Wave 1 · `T1` Model Aliases & Inference Hygiene** | **Helium High** | `config/inference/router.yml`, `config/zed/settings.fim.json`, `src/mypai/inference/{router,voice_realtime,dictation,strata_launcher}.py`, `omp/agent/{models,config,lifeos-config,principal-chat}.yml`, `tests/test_router*.py`, `tests/test_voice*.py`, `tests/test_dictation*.py` | `src/mypai/{gateway,cli,mcp}/`, `bin/`, `workflows/`, `web/`, `mypai.yml`, `docs/` |
| **Wave 1 · `T2` CLI Consolidation, Binary Rename, Shared NDJSON & `board-stage`** | **Neon High** | `bin/mypai-gateway` *(rename/delete `bin/mypai-principal-gateway`)*, `bin/principal-{inform,approval,ask}` *(delete `bin/workflow-{inform,approval}`)*, `bin/principal-mood` *(new)*, `bin/local-pim`, `bin/mypai-ui-open`, delete `bin/llm-judge` & `src/mypai/cli/llm_judge.py`, `src/mypai/cli/{common,shim_common,agy_call,board_stage,llm_call,claude_shim,codex_shim,agy_telemetry,omp_call,local_media,local_pim,principal_chat,signal_harvest,telemetry}.py`, `tests/test_*cli*.py`, `tests/test_agy*.py`, `tests/test_board_stage*.py`, `tests/test_llm*.py`, `tests/test_principal_cli*.py`, `tests/test_claude_shim*.py`, `tests/test_local_pim*.py` | `src/mypai/{gateway,mcp,inference}/`, `workflows/`, `web/`, `mypai.yml`, `omp/`, `gemini/`, `docs/` |
| **Wave 1 · `T3` MCP Spine Consolidation & Agent Prompts** | **Neon High** | `src/mypai/mcp/peers/` *(delete `workers.py`)*, `src/mypai/mcp/{workflow,principal,local_tools}.py`, `omp/agent/prompts/{principal-chat,lifeos-ops}.md`, `omp/agent/LIFEOS_OMP_APPEND_SYSTEM.md`, `omp/agent/agents/orchestrator.md`, `gemini/GEMINI.md`, `tests/test_peers*.py`, `tests/test_workflow_mcp*.py`, `tests/test_principal_mcp*.py`, `tests/test_local_tools*.py` | `src/mypai/{gateway,cli,inference}/`, `bin/`, `workflows/`, `web/`, `mypai.yml`, `docs/` |
| **Wave 1 · `T4A` Gateway `DecisionEngine`, Delivery/RPC Unification & Core Routes** | **Neon High** | `src/mypai/gateway/decisions.py` *(new; delete `delegation.py`, `validity_gate.py`)*, `src/mypai/gateway/delivery.py` *(new)*, `src/mypai/gateway/rpc_session_base.py` *(new)*, `src/mypai/gateway/{routing,informs,approvals,asks,chat,chat_memory,sessions,ids,telemetry,overview,app,api}.py`, `src/mypai/gateway/routes/{principal_io,voice,system,auth,chat,mood,sessions,telemetry}.py`, `tests/test_decisions*.py`, `tests/test_gateway*.py`, `tests/test_informs*.py`, `tests/test_routing*.py`, `tests/test_chat*.py`, `tests/test_sessions*.py`, `tests/test_telemetry*.py`, `tests/test_ids*.py` *(delete superseded `test_delegation*.py`, `test_validity_gate*.py`)* | `src/mypai/gateway/{board*,workflow,hitl_bridge,inbound_commands}.py`, `src/mypai/gateway/routes/{board,ui}.py`, `M0`-frozen files, `cli/`, `mcp/`, `inference/`, `bin/`, `workflows/`, `web/`, `mypai.yml`, `docs/` |
| **Wave 1 · `T4B` Gateway Work Board Engine, Error Routing, Merge, HITL Bridge & Board/UI Routes** | **Neon High** | `src/mypai/gateway/{board,board_db,board_dispatcher,workflow,hitl_bridge,inbound_commands}.py`, `src/mypai/gateway/routes/{board,ui}.py`, `tests/test_board*.py`, `tests/test_hitl*.py`, `tests/test_workflow*.py`, `tests/test_inbound_commands*.py` | `T4A` files, `M0`-frozen files, `cli/`, `mcp/`, `inference/`, `bin/`, `workflows/`, `web/`, `mypai.yml`, `docs/` |
| **Wave 1 · `T5` Dagu Workflows (Quiet DAGs, `hitl-smoke` & Boilerplate Purge)** | **Neon High** | `workflows/dagu/config.yaml`, `workflows/dagu/base.yaml`, `workflows/dagu/dags/*.yaml` *(23 canonical DAGs incl. `hitl-smoke.yaml`; `work-board-pipeline.yaml` removed under Path A)*, `tests/test_dagu*.py`, `tests/test_workflows*.py` | `src/`, `bin/`, `config/`, `web/`, `mypai.yml`, `docs/` |
| **Wave 1 · `T6` Work Board WebUI** | **Helium High** | `web/src/components/{BoardView,BoardCardDetailModal,BoardRunLogModal,PlanPreviewModal}.svelte`, `web/src/lib/{board,api,types}.ts`, `web/tests/*board*` | `src/`, `bin/`, `workflows/`, `config/`, `mypai.yml`, `docs/` |
| **Coordinator Wave 1 → 2 Integration** | **Neon High** | Merges `T1`–`T6`; updates `mypai.yml` *(binary roster: `mypai-gateway`, `principal-mood`, remove deleted scripts)*, `src/omp-extensions/{OmpHooksBridge,PrincipalIoExtension}.ts` *(port hygiene)*, `src/omp-lifeos-overlay/` `Doctor.ts` `headless-agy` probe *(if needed)*; runs `make web-build && make all && make docs` | — |
| **Wave 2 · `T7` Central Naming & Subsystem Docs Sync** | **Flash** / **Helium High** | `docs/naming-and-contracts.md`, `docs/{mcp-servers,services,execution-tiers,principal-gateway,gateway-reference,host-topology,omp-runtime,e2e-testing}.md`, `docs/inference/*.md`, `README.md`, `AGENTS.md` | `src/`, `bin/`, `web/`, `workflows/`, `config/`, `mypai.yml` |
| **Pre-Cutover Tier 2 Gate (`security-arch-auditor`)** | **Neon High** | Read-only audit across full merged tree (trust boundaries, `DecisionEngine` safety floor, privacy guards, role gating, legacy deletion sweep, `mypai.yml` boundary delta) | Read-only (no edits) |

---

## 5. Mandatory Legacy & Dead-Code Deletion Checklist

Every replacing track MUST delete its superseded artifacts in the same track; the Coordinator rejects any merge leaving residue behind:

- [ ] `bin/mypai-principal-gateway` deleted (replaced 1:1 by `bin/mypai-gateway` in `mypai.yml` & `config/gateway.yml`).
- [ ] `bin/workflow-inform` and `bin/workflow-approval` deleted (replaced by `bin/principal-{inform,approval,ask} --from-dagu`).
- [ ] `bin/llm-judge` and `src/mypai/cli/llm_judge.py` deleted (`bin/llm-call --json-schema` is canonical).
- [ ] `src/mypai/gateway/delegation.py`, `src/mypai/gateway/validity_gate.py`, and `omp/agent/prompts/peer-controller.md` deleted (unified into `src/mypai/gateway/decisions.py` + `omp/agent/prompts/judges/{policy-judge,review-judge}.md`).
- [ ] `src/mypai/mcp/peers/workers.py`, `peers:spawn_peer`, `peers:run_once`, `dagu:*` peer discovery/cancel, and `meta.legacy_type` deleted.
- [ ] Duplicate route alias `POST /{v1,ui}/board/cards/{card_id}/routing` deleted (canonical `/privacy-scope` kept).
- [ ] `send_desktop_notification_compat` (`informs.py`), `_call_create_inform` (`board.py`), dual `meta["plan_file_path"]` (`board.py`), legacy non-UUID `short_handle` (`ids.py`), duplicate `_format_ask_via` (`asks.py`), duplicate `_read_json_dict`/`_read_json_obj` copies (`mood.py`, `board.py`, `ui.py`), duplicate `_strip_code_fence` copies, duplicate `find_omp_binary` (`shim_common.py`), and duplicate NDJSON parser (`shim_common.py`) deleted.
- [ ] All 7 inline LLM system prompts removed from `voice_realtime.py`, `routes/voice.py`, `dictation.py`, `board_stage.py`, `signal_harvest.py`, and `local_media.py` (loaded from `omp/agent/prompts/` via `mypai.prompts.load_prompt_asset()`).
- [ ] Obsolete env vars (`LOCAL_ROUTER_URL`, `LLAMA_CPP_BASE_URL`) and stale model entries/aliases (`qwen3.6-35B-A3B`, `qwen3`, `qwen3.6-moe`, `qwen3.6`, `qwen2.5-coder-fim`, `qwen2.5-coder-1.5b`, `nanbeige`, `kokoro-tts`) deleted.
- [ ] Redundant per-DAG `handler_on: failure:`, `LIFEOS_*` env copies, Work Board failure `--tier alert` informs, and inline `python3 -c` mood/PIM blocks deleted from `workflows/dagu/dags/*.yaml`.
- [ ] Duplicate hardcoded URL/port defaults outside `src/mypai/defaults.py` and informal port literals in docstrings/comments/prompts swept clean.

---

## 6. Measurable Verification & Phase Closing-Gate Criteria

1. **Offline CI & Build Gate:**

    - `make web-build && make all && make docs` passes with **zero errors and zero MkDocs warnings**.
    - Unit & regression tests verify:
      - Logical model-class resolution + `X-MyPAI-Resolved-Model` telemetry header (`router.yml` ↔ `omp/agent/{models,config}.yml`).
      - External prompt SSOT loading for all prompts (incl. single unified `voice-assistant.md`) and zero inline prompt regressions.
      - `agy_telemetry.py` emits `"caller_type": "interactive-gui"` and `TurnTelemetryUpsertRequest` rejects invalid `caller_type` values (`422`).
      - `principal-{inform,approval,ask} --from-dagu`, `principal-mood trigger`, and `local-pim recap`.
      - Unified `DecisionEngine`: `risk == high` hard floor never auto-approves even if misconfigured; fail-closed on timeout/malformed JSON/low confidence/missing `cited_rule`; `direct_llm` (`review-judge`) & `tool_agent` (`policy-judge`) modes; `human_only` / `advisory` / `delegate` policy matching across `approval`, `ask`, `terminal_escalate` (incl. `presence == afk`), and `dagu_hitl` (`plan_review`, `ship_review`, general DAGs); `decision_audit` persistence.
      - `workflow-mcp` `PEERS_ROLE` gating and cloud `lifeos=true` / private-path refusal; `principal-mcp` `board_*` + `admin`-only `gateway_system_*`; `peers-mcp` zero `spawn_peer`/`run_once`/`dagu:*`/`legacy_type`.
      - `board_dispatcher.py` null-`active_dagu_run_id` reconciliation, wall-clock staleness timeout, and `agy-call --probe` fast-fail (`infra_unavailable`).
      - Deterministic failure routing for all 6 `error_class` values (`verify_error` → `building` rewind with `lifeos-review-prove.txt` + stderr context; `infra_unavailable` backoff without burning `attempt_count`; `policy_violation` immediate `blocked`).
      - Quiet notifications (0 informs on retries/rewinds; 1 `normal` inform on terminal `blocked`; cooldown dedup on repeated general DAG failures).
      - Bidirectional Dagu `human.task` HITL bridge for general DAGs (`complete`, `push_back`, `DecisionEngine` pre-screening, optimistic `expectedIteration` conflict handling).
      - Same-lane ticket merge (`y → x` atomic append + hard-delete `y`; `409 Conflict` on `private_required → non_private` or active/cross-lane cards).
      - Board UI Vitest suite covering plan/artifact preview, inline `PATCH` edit, plan-stage `request_changes`, badges, compact timeline, read-only run viewer, and merge picker.

2. **Pre-Cutover Tier 2 `security-arch-auditor` Gate:**

    - Dedicated read-only `security-arch-auditor` worker (`Neon High`) audits the merged tree and returns `PASS` with zero unresolved blocking findings across trust boundaries, `DecisionEngine` safety floor, privacy guards, role gating, `mypai.yml` boundary delta, and legacy-deletion sweep.

3. **Principal-Approved Live Cutover:**

    - Deploy via `principal-mcp` `gateway_system_upgrade(target="all")` (dogfooding the new MCP tool, triggering host preflight + `HIGH-RISK` Principal approval → `sandbox-ctl scriptcopy` → `sandbox-ctl install` → unit restarts).
    - Verify `mypai-gateway.service` executes `~/.local/bin/mypai-gateway`, `local-router` resolves `chat`/`tiny`/`embedding`/`fim`/`stt`/`tts`, and `Doctor.ts` / `/v1/overview` report `headless-agy` liveness cleanly.

4. **Real-Ticket Work Board E2E & Cumulative `Phases 0 → 17` Live Regression Gate:**

    - **Unattended real-ticket E2E (Antigravity acting as principal):** Exercise idea creation, same-lane merge (`y → x` + `409` privacy guard check), promotion via `BoardDispatcher` + `BoardService`, `DecisionEngine` `plan_review` & `ship_review` evaluation (`kind: approval`, `origin_type: board`), plan preview (`GET /v1/board/cards/{id}/plan`), plan `request_changes`, simulated `headless-agy` unavailable fast-fail (`WK-d350`), simulated `verify_error` auto-rewind to `building` with zero alert spam, quiet notification check, general Dagu `hitl-smoke.yaml` HITL bridge test, and full `ship`.
    - **Interactive real-ticket E2E with the Principal:** Exercise Board UI plan/artifact preview, inline card editing, plan `request_changes` via UI & Signal `/board changes`, strictly read-only live run drawer during active build, Dagu `human.task` approval (with `advisory` notes) from Attention Queue/Board UI/Signal, and final ship.
    - **Cumulative `Phases 0 → 17` Battery:** Re-run every prior phase check in [Live E2E Testing](../e2e-testing.md), append permanent Phase 17 checks, update [History & Decisions](../history.md) and [Backlog & TODO](../todo.md), archive `docs/phase17-design-spec.md`, and verify `make all && make docs` green on clean `HEAD`.
