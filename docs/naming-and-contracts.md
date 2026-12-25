# Naming & Contracts SSOT

> **Status:** Authoritative post-Phase-20 contract table matching merged implementation. Every subsystem doc links back here as the single source of truth.

This document defines the canonical MyPAI systemd units, binaries, MCP servers and tools, HTTP routes, unified slash commands, Dagu HITL endpoints, entity ID prefixes, logical model-class aliases, environment variables, prompt SSOT paths, pricing SSOT, and unified `DecisionEngine` schemas.

---

## 1. Systemd Units & 1:1 Binary Entrypoints

| Service Unit | Binary (`bin/*`) | Purpose |
| :--- | :--- | :--- |
| `mypai-gateway.service` | `bin/mypai-gateway` | Unified Principal Gateway, Work Board engine, `DecisionEngine`, `HitlBridge`, `slash_commands.py`, WebUI host |
| `mypai-desktop-bridge.service` | `bin/mypai-desktop-bridge` | Host GNOME desktop notification, SNI symbolic tray (`tray.py`), XDG `GlobalShortcuts` (`shortcuts.py`), local dictation (`dictation.py`) & presence bridge |
| `mypai-dbus-secrets-proxy.service` | `bin/mypai-dbus-secrets-proxy` | Filtered D-Bus secrets proxy |
| `mypai-dagu.service` | `dagu` | Durable workflow server (`v2.31.1`) and `/dagu/mcp` endpoint |
| `mypai-dagu-local.service` | `dagu` | Local-queue worker (`intake-local`, `exec-local`) |
| `mypai-dagu-cron.service` | `dagu` | Cron & serial-ship worker (`cron-local`, `ship-serial`) |
| `mypai-pulse.service` | `pulse` | LifeOS HTTP guard hooks and observability server (`:31337`) |
| `mypai-signal-cli.service` | `signal-cli` | Signal JSON-RPC daemon (`:20888`) |
| `local-router.service` | `bin/local-router` | Loopback OpenAI-compatible router, SSOT `pricing.yml` consumer & logical model resolver |

See [Sandbox & Host Topology](sandbox-and-topology.md) for layering, ports, and the [Installed-Files Single Source of Truth Map](sandbox-and-topology.md#installed-files-single-source-of-truth-map).

### Consolidated Daily & Adapter CLIs

- **Principal I/O (incl. Dagu callbacks via `--from-dagu --step NAME`):** `bin/principal-inform`, `bin/principal-approval`, `bin/principal-ask`, `bin/principal-chat` (interactive streaming TTY client with SSE deltas, `readline` `/` tab-completion, `Ctrl+C` turn abort)
- **LLM, Media, PIM, Pricing & Board:** `bin/llm-call` (`--json-schema` is canonical), `bin/omp-call`, `bin/agy-call` (`--probe` / `--probe-timeout SEC`; `stream-json` + `transcript.jsonl` `PLANNER_RESPONSE` backfill), `bin/agy-hook` (`SessionStart` / `PreInvocation` / `Stop`), `bin/local-media`, `bin/local-pim` (`init-templates`, `doctor`, `status`, `sync [--skip-missing-secrets]`, `snapshot [--sync-error]`, `recap [--no-refresh]`, `mail`, `cal`, `contacts`), `python3 -m mypai.pricing check [--fetch] [--report-gateway]`, `bin/board-stage` (incl. idempotent `_ensure_build_worktree()`, `--heartbeat-seconds`, `list-ideas`, advisory `dedup-ideas`), `bin/render-diff-html`, `bin/lifeos-signal-harvest`, `bin/lifeos-state-prune`
- **Desktop & Feedback Helpers:** `bin/mypai-attention` (GTK4/Libadwaita Quick-Attention Queue + Wish & Voice-Note capture), `bin/mypai-capture`, `bin/mypai-feedback` (shared `FB-<uuidv7>` visual wish-queue CLI), `bin/mypai-hotkey-setup` (left-hand QWERTZ `gsettings` fallback incl. `Super+Shift+Y` Bio-Feedback), `bin/mypai-ui-open`
- **External-CLI Adapters (active):** `bin/claude-shim`, `bin/codex-shim`
- **Retired & Deleted:** `bin/mypai-principal-gateway`, `bin/workflow-inform`, `bin/workflow-approval`, `bin/llm-judge` (Phase 17); `bin/principal-mood` (Phase 18); `bin/agy-telemetry-hook` (Phase 19, replaced by `bin/agy-hook`); `src/mypai/gateway/inbound_commands.py` (Phase 20, replaced by `src/mypai/gateway/slash_commands.py`)

---

## 2. MCP Server Roster (4 Service-Aligned Servers)

| MCP Server | Binary | Backend Plane | Count | Exposed Tools | Role / Privacy & Schema Contract |
| :--- | :--- | :--- | :---: | :--- | :--- |
| `principal` | `bin/principal-mcp` | `mypai-gateway` | 15 | `principal_inform`, `principal_ask_question`, `principal_request_approval`, `principal_list_approvals`, `principal_react`, `principal_gateway_health`, `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan`, `gateway_system_upgrade`, `gateway_system_restart` | `gateway_system_*` requires `PEERS_ROLE=admin` (`X-MyPAI-Peers-Role`) + `HIGH-RISK` Principal approval. Phase 20: `metadata` & `action_hash` on `principal_ask_question`/`principal_request_approval`; `Literal` enums (`BoardStatus`, `board_action.action`, `gateway_system_*.target`); `ToolError` in `principal_inform`. |
| `peers` | `bin/peers-mcp` | Live agent mesh (`daemon.sock` + Gateway `/v1/sessions`) | 7 | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | Live `pid:*` and `session:*` peers only. Phase 20: `send_peer` defaults to `mode="prompt"`; `list_peers` deduplicates gateway-managed `session:*` child `omp`/`omp-peers` processes (no phantom `interactive-terminal` duplicates). |
| `workflow` | `bin/workflow-mcp` | `mypai-dagu` (`/dagu/mcp` proxy) | 4 | `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` | Enforces `PEERS_ROLE` (`limited` \| `peer` \| `coordinator` \| `admin`) and fail-closed cloud privacy guard. Disabled when `AGY_EPHEMERAL=1`. Phase 20: explicit allowed `query` keys per `target` (`target="runs"` rejects `name` / `perPage`) and canonical `spec` / `inline_spec`. |
| `local-tools` | `bin/local-tools-mcp` | `local-router` + `xberg` | 6 | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | Uses `RouterClient` and logical aliases (`stt`, `tts`, `embedding`, `image`). Phase 20: `Literal` / numeric `Field(ge=..., le=..., pattern=...)` constraints on `speak_text`, `generate_image`, `extract_document`; non-HTTP `_format_xberg_error`. |

> **Optional dev-only plugin (outside the 4 core runtime MCP servers):** `gemini/config/plugins/mypai-ui-reviewer/` provides the dev-only `aux_pane` visual feedback reviewer. It is never added to `omp/agent/mcp.json` or ephemeral workers. `figcraft-cli` is invoked directly as a CLI/skill rather than registered as an MCP server.

See [MCP & Execution Tiers](mcp-and-tiers.md) for role wiring and execution boundaries.

---

## 3. Canonical HTTP Routes & `/v1` ↔ `/ui` Parity

- **Principal I/O & Presence Routing:** `/v1/{informs,approvals,asks}`, `/v1/attention`, `/ui/*` cookie-gated equivalents, and `POST /{v1,ui}/presence/routing` (`mode`: `auto | desktop | mobile | dnd`; `POST /{v1,ui}/presence/dnd` delegates to `routing_mode = "dnd" | "auto"`)
- **Unified Slash Commands (`src/mypai/gateway/slash_commands.py`):**

    - `GET /v1/chat/commands` (Bearer) and `GET /ui/chat/commands` (UI cookie) return `{"commands": [SlashCommandSpec...]}` for `#/chat` autocomplete and TTY `principal-chat` tab-completion.
    - Leading `/` commands execute deterministically (`0` LLM) across Signal (`inbound.py`), `POST /ui/chat/turns`, and `POST /v1/chat/turns` (`kind: "slash_command"`, zero `subprocess`/`shell=True`; `/system` stays `HIGH-RISK` approval-gated).
    - **Canonical command set:** `/help`, `/status`, `/mode` (alias `/dnd`), `/new`, `/close`, `/abort` (alias `/stop`), `/queue`, `/approvals`, `/ok` (alias `/approve`), `/no` (alias `/deny`), `/board`, `/ps`, `/steer`, `/run` (aliases `/workflow`, `/workflows`), `/system`. *(Phase 20 deleted `src/mypai/gateway/inbound_commands.py`.)*

- **Explicit CSRF-Gated Session Steering (Cookie-Only):**

    - `POST /ui/sessions/steer` (UI cookie + `X-CSRF-Token` + Same-Origin; `401` on Bearer, `403` cross-origin) accepts `SessionSteerRequest` (`target`, `message`, `mode: "steer" | "follow_up"`), validates live `session:*` / `omp` `pid:*` targets only (`400`/`404` on `agy:*`, `pulse`, unknown targets), and writes `session_steer` audit records to `principal_gateway_events`.

- **Cookie-Only Strictly Read-Only Live Session Views (`401` on Bearer, `403` cross-origin):**

    - `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` — live Dagu run status and step stdout/stderr tail (`read_only: true`)
    - `GET /ui/sessions/live/rpc/{session_name}` — bounded `redact_trace_preview()`-scrubbed in-memory live RPC trace paired with SSE topic `"session_live"` (`read_only: true`; zero send/abort/mutate controls)

- **Unified Telemetry & SSOT Pricing (`config/pricing.yml`):**

    - `/ui/overview` returns unified `turns` (durable `principal_turn_telemetry`, 30-day retention via `telemetry.retention_days`) plus `finished_agents`.
    - `GET /ui/telemetry/turns/{call_id}/requests` and `GET /ui/telemetry/summary?range=24h|7d|30d` (cookie-only, `401` on Bearer).
    - Summary JSON includes `cost_usd` (`$0.00` for `local` lane & `agy` Abo plan), read-time `api_equiv_usd` (top-level + every bucket in `buckets` and `by_*`), `totals`, `by_lane`, `by_harness`, `by_model`, `by_agent`, and `pricing_meta: { updated_at, stale, stale_after_days, unmapped_models }`. Missing/`"unknown"` models normalize to `"(unreported)"` (excluded from `unmapped_models[]`).

- **PIM Split & Degraded Surfacing:**

    - `GET /v1/pim/summary` (Bearer-safe) returns `PimSummaryResponse` — strictly non-PII counts/booleans plus `degraded: bool = False` and allowlisted `error_sources: list[str]`.
    - `GET /ui/pim` (cookie-only, `401` on Bearer) returns `PimUiSnapshotResponse` (including `degraded: bool = False`).

- **Contextual Voice Notes & Cookie-Only `(Bio)-Feedback`:**

    - `POST /v1/voice-notes` (rejects `audio_path` with `400`) and `POST /ui/voice-notes` (cookie + CSRF) route via `VoiceNoteRouter` (`board | wish | note | chat`).
    - `GET /ui/biofeedback` and `POST /ui/biofeedback/checkin` (cookie + CSRF, `401` on Bearer); `GET /v1/biofeedback/summary` (Bearer-safe non-PII counts only).

- **Local Inference Router (`:21080`):** `GET /v1/usage/requests` (`?call_id=&parent_call_id=&include_children=&limit=`) and `GET /v1/usage/audit` (`?day=&range=&limit=`), correlated via ASCII-sanitized headers `X-MyPAI-Call-Id` and `X-MyPAI-Parent-Call-Id` (`<= 128` chars, `^[A-Za-z0-9._:-]+$`). Hardcoded `PRICING_REGISTRY` deleted from `router.py`; rates load strictly from `mypai.pricing` (`~/.config/mypai/pricing.yml`).
- **System Ops (`admin` + `HIGH-RISK` approval):** `POST /v1/system/{upgrade,restart}`
- **Work Board (`/v1` ↔ `/ui` parity):**

    - `GET /{v1,ui}/board/cards/{card_id}/plan`, `GET /{v1,ui}/board/cards/{card_id}/artifacts` & `/{name:path}`, `GET /{v1,ui}/board/cards/{card_id}/evidence/{pack_id}/diff.html`, `GET /{v1,ui}/board/cards/{card_id}/run` (strictly read-only), `POST /{v1,ui}/board/cards/{card_id}/merge` (`409` on `private_required -> non_private`), `POST /{v1,ui}/board/cards/{card_id}/request-changes`, and `POST /ui/board/reorder`.
    - **Retired & Deleted:** `POST /{v1,ui}/board/cards/{card_id}/routing`, `/v1/mood*` & `/ui/mood*`, standalone `#/activity` tab, `status_pad.py`.

See [Gateway & Work Board](gateway-and-board.md) for complete schemas and UI details.

---

## 4. Verified Dagu `v2.31.1` HITL Endpoints & Orchestration Split (Path A)

Loopback Basic-Auth REST calls in `DaguClient` (`src/mypai/http_clients.py`):

| Method & Path | Purpose |
| :--- | :--- |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/complete` | Complete a waiting `action: human.task` step with typed form `inputs` (optimistic `expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/push-back` | Rewind a `human.task` step to its configured `rewind_to` step with feedback (`expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/resume` | Resume a paused DAG run after human task resolution |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/{approve,reject,push-back}` | Resolve a legacy `approval` step |
| `GET /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/log` | Fetch step stdout/stderr log for the strictly read-only run viewer |

**Path A Orchestration Split (23 DAGs total under `workflows/dagu/dags/`):**

- **Work Board (`BoardDispatcher` + `BoardService` — 8 stage DAGs):** `intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial`. (`verify-local.yaml` runs read-only `bun run "${REVIEW_TS}" proofs`; `build-cloud.yaml` uses idempotent `_ensure_build_worktree()` and `--heartbeat-seconds`.)
- **Scheduled, On-Demand & HITL (15 DAGs):** `lifeos-{vigil-tick,cost-aggregation,memory-consolidation,state-log-pruning,proposal-gc,security-hygiene}`, `pim-sync-local` (DAG-scoped PIM `secrets:` + `--skip-missing-secrets`), `pricing-check` (monthly read-only `config/pricing.yml` drift check on `cron-local`), `morning-brief` (`08:30`, `--no-refresh`), `evening-review` (`21:30`, `--no-refresh`), `weekly-review`, `monthly-review`, `assay-evals`, `multimodal-ingest`, `hitl-smoke`.

---

## 5. Entity ID Prefixes (RFC 9562 UUIDv7)

| Prefix | Entity |
| :--- | :--- |
| `IN-` | Principal inform |
| `AK-` | Principal ask / clarification |
| `AP-` | Principal approval |
| `AT-` | Attachment |
| `CL-` | LLM call / telemetry turn |
| `WK-` | Work Board card |
| `EP-` | Work Board evidence pack |
| `PL-` | Work Board plan artifact |
| `TN-` | Managed session turn |
| `FB-` | Shared UI visual feedback / wish-queue item (`~/agent-shared/ui-feedback/`) |

---

## 6. Logical Model-Class Aliases

Physical model identifiers live **only** in `config/inference/router.yml`, `config/inference/strata.json`, `local-inference.yml`, and telemetry header `X-MyPAI-Resolved-Model`.

| Logical ID | Router Backend | Notes |
| :--- | :--- | :--- |
| `chat` | `backends.chat` | Primary reasoning/coding chat model (`efforts: [low, medium, xhigh]`) |
| `tiny` | `backends.tiny` | Fast classification, dictation cleanup, summaries, lightweight hooks (`PromptProcessing.hook.ts`, `MicroIntegrity.hook.ts`) |
| `embedding` | `backends.embedding` | Vector embeddings |
| `fim` | `backends.fim` | Fill-in-the-middle editor completion |
| `stt` | `backends.stt` | Speech-to-text transcription |
| `tts` | `backends.tts` | Text-to-speech synthesis |
| `image` | `backends.image` | Image generation (optional / disabled by default) |
| `rerank` | `backends.rerank` | Document reranking (reserved / disabled by default) |

See [Local Inference Stack](inference.md) for backend details and SSOT `config/pricing.yml`.

---

## 7. Canonical Environment Variables & Shared Helpers

Resolved centrally in `src/mypai/defaults.py` and `src/mypai/cli/telemetry.py`:

| Variable | Purpose |
| :--- | :--- |
| `LOCAL_ROUTER_BASE_URL` | Primary local-router URL override (normalized to end in `/v1`; falls back to `OPENAI_BASE_URL`) |
| `OPENAI_BASE_URL` | Secondary OpenAI-compatible router URL override |
| `PRINCIPAL_GATEWAY_URL` | Principal Gateway base URL override |
| `PRINCIPAL_GATEWAY_TOKEN` | Bearer token for `/v1/*` routes |
| `DAGU_BASE_URL` | Dagu HTTP API base URL override |
| `DAGU_AUTH_BASIC_USERNAME` / `DAGU_AUTH_BASIC_PASSWORD` | Dagu loopback Basic Auth credentials |
| `MYPAI_PROMPTS_DIR` | Override directory for `src/mypai/prompts.py` (default `~/.omp/agent/prompts`) |
| `MYPAI_PARENT_CALL_ID` | ASCII-sanitized (`^[A-Za-z0-9._:-]{1,128}$`) parent turn `CL-*` ID propagated across `BaseRpcSession` -> `OmpRpcProcess` -> `OmpHooksBridge.ts` -> child hooks / `claude-shim` / `llm-call` / Dagu |
| `MYPAI_CALL_TITLE` | Sanitized (`<= 128` chars) active turn title propagated into child hooks |
| `LIFEOS_HOOK_NAME` | Active LifeOS hook label (selects `caller_type="hook"` and `hook:<HookName>` source normalization) |
| `LIFEOS_HOOK_MODEL` | Optional fail-local model alias override for lightweight hooks (e.g. `tiny`) |
| `MYPAI_SESSION_NAME` | Gateway-managed session name exported by `OmpRpcProcess` for `peers-mcp` correlation and deduplication |
| `MYPAI_CALLER_SOURCE` / `MYPAI_CALL_SOURCE` / `MYPAI_CALLER_TYPE` | Provenance labels; `claude-shim` / `llm-call` scrub inherited `interactive-gui` via `resolve_caller_type()` |
| `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` | Standard XDG roots |
| `LIFEOS_DIR`, `LIFEOS_CWD` | LifeOS runtime and private workspace roots |
| `PEERS_ROLE` | 4-tier role (`limited` \| `peer` \| `coordinator` \| `admin`) |

- **Retired environment variables (deleted):** `LOCAL_ROUTER_URL`, `LLAMA_CPP_BASE_URL`

---

## 8. Prompt SSOT (`omp/agent/prompts/`)

Loaded fail-closed via `mypai.prompts.load_prompt_asset()` / `render_prompt_asset()`:

- `judges/policy-judge.md` — `tool_agent` policy reviewer (explicitly forbids `bash`)
- `judges/review-judge.md` — `direct_llm` Work Board plan & ship reviewer
- `voice-assistant.md` — unified voice assistant instructions
- `dictation-cleanup.md` — STT dictation cleanup template
- `board-privacy-classifier.md` — fail-closed Work Board intake privacy classifier
- `board-planner.md` — Work Board planner prompt
- `board-verifier.md` — independent Evidence Pack verifier prompt
- `signal-harvester.md` — nightly signal harvester prompt
- `media-briefing.md` — spoken audio briefing script template
- `voice-note-router.md` — strict JSON `VoiceNoteRouter` classifier (`board | wish | note | chat`)
- `board-dedup.md` — structured JSON duplicate-idea verifier for `board-stage dedup-ideas`
- `morning-brief.md`, `evening-review.md` — conversational morning & evening ritual prompts
- `session-summary.md`, `principal-chat.md`, `lifeos-ops.md`

---

## 9. Unified `DecisionEngine` & Failure Taxonomy

Configured under `decisions:` in `config/gateway.yml` (implemented in `src/mypai/gateway/decisions.py`, audited in `decision_audit`):

- **Kinds:** `approval` | `ask` | `dagu_hitl` | `board_triage` *(Work Board `plan_review` & `ship_review` use `kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`)*
- **Origin types:** `session` | `terminal_escalate` | `mcp` | `workflow` | `board`
- **Risk levels:** `low` | `normal` | `high` *(hard Python floor: `high` can never run in `delegate` mode)*
- **Policy modes:** `human_only` | `advisory` | `delegate`
- **Verdict actions:** `approve` | `revise` | `deny` | `escalate_human` | `escalate_high_risk`
- **Confidence levels:** `high` | `medium` | `low`
- **Runner profiles:** `direct_llm` (`review-judge`, 0 tools) | `tool_agent` (`policy-judge`, `read,grep,glob` only)
- **Failure taxonomy (`error_class`):** `infra_unavailable` | `timeout` | `build_error` | `verify_error` | `policy_violation` | `unknown`
