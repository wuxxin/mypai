# Naming & Contracts SSOT

> **Status:** Authoritative post-Phase-18 contract table matching merged implementation ([Phase 18 Design Spec](archive/phase18-design-spec.md)). Every subsystem doc links back here as the single source of truth.

This document defines the canonical MyPAI systemd units, binaries, MCP servers and tools, HTTP routes, Dagu HITL endpoints, entity ID prefixes, logical model-class aliases, environment variables, prompt SSOT paths, and unified `DecisionEngine` schemas.

---

## 1. Systemd Units & 1:1 Binary Entrypoints

| Service Unit | Binary (`bin/*`) | Purpose |
| :--- | :--- | :--- |
| `mypai-gateway.service` | `bin/mypai-gateway` | Unified Principal Gateway, Work Board engine, `DecisionEngine`, Dagu `HitlBridge`, WebUI host *(replaces retired `bin/mypai-principal-gateway`)* |
| `mypai-desktop-bridge.service` | `bin/mypai-desktop-bridge` | Host GNOME desktop notification, SNI symbolic tray (`tray.py`), XDG `GlobalShortcuts` (`shortcuts.py`), local dictation (`dictation.py`) & presence bridge |
| `mypai-dbus-secrets-proxy.service` | `bin/mypai-dbus-secrets-proxy` | Filtered D-Bus secrets proxy |
| `mypai-dagu.service` | `dagu` | Durable workflow server (`v2.31.1`) and `/dagu/mcp` endpoint |
| `mypai-dagu-local.service` | `dagu` | Local-queue worker (`cron-local`, `intake-local`, `exec-local`, `ship-serial`) |
| `mypai-dagu-cron.service` | `dagu` | Cron scheduler |
| `mypai-pulse.service` | `pulse` | Read-only observability dashboard |
| `mypai-signal-cli.service` | `signal-cli` | Signal JSON-RPC daemon |
| `local-router.service` | `bin/local-router` | Loopback OpenAI-compatible router & logical model resolver |

See [Services & Workflows](services.md) and [Host Topology](host-topology.md) for layering, ports, and the Installed-Files SSOT map.

### Consolidated Daily & Adapter CLIs

- **Principal I/O (incl. Dagu callbacks via `--from-dagu --step NAME`):** `bin/principal-inform`, `bin/principal-approval`, `bin/principal-ask`, `bin/principal-chat`
- **LLM, Media, PIM & Board:** `bin/llm-call` (`--json-schema` is canonical), `bin/omp-call`, `bin/agy-call` (`--probe` / `--probe-timeout SEC` fast liveness check), `bin/agy-telemetry-hook`, `bin/local-media`, `bin/local-pim` (`recap`), `bin/board-stage`, `bin/render-diff-html`, `bin/lifeos-signal-harvest`
- **Desktop Helpers:** `bin/mypai-attention` (single-purpose GTK4/Libadwaita Quick-Attention Queue), `bin/mypai-capture`, `bin/mypai-hotkey-setup` (left-hand QWERTZ `gsettings` fallback), `bin/mypai-ui-open`
- **External-CLI Adapters (active):** `bin/claude-shim`, `bin/codex-shim`
- **Retired & Deleted:** `bin/mypai-principal-gateway`, `bin/workflow-inform`, `bin/workflow-approval`, `bin/llm-judge` (Phase 17); `bin/principal-mood` (Phase 18)

---

## 2. MCP Server Roster (4 Service-Aligned Servers)

| MCP Server | Binary | Backend Plane | Count | Exposed Tools | Role / Privacy Policy |
| :--- | :--- | :--- | :---: | :--- | :--- |
| `principal` | `bin/principal-mcp` | `mypai-gateway` | 15 | `principal_inform`, `principal_ask_question`, `principal_request_approval`, `principal_list_approvals`, `principal_react`, `principal_gateway_health`, `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan`, `gateway_system_upgrade`, `gateway_system_restart` | `gateway_system_*` requires `PEERS_ROLE=admin` (`X-MyPAI-Peers-Role`) and triggers Gateway host preflight + `HIGH-RISK` Principal approval. |
| `peers` | `bin/peers-mcp` | Live agent mesh (`daemon.sock` + Gateway `/v1/sessions`) | 7 | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | Strictly live `pid:*` and `session:*` peers *(retired & deleted: `spawn_peer`, `run_once`, `dagu:*`, `src/mypai/mcp/peers/workers.py`, `meta.legacy_type`)*. |
| `workflow` | `bin/workflow-mcp` | `mypai-dagu` (`/dagu/mcp` proxy) | 4 | `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` | Enforces `PEERS_ROLE` (`limited` \| `peer` \| `coordinator` \| `admin`) and fail-closed cloud privacy guard (parses YAML; blocks non-empty `worker_selector`, local queues, private named DAGs, and `lifeos=true` / private paths). Disabled when `AGY_EPHEMERAL=1`. |
| `local-tools` | `bin/local-tools-mcp` | `local-router` + `xberg` | 6 | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | Uses `RouterClient` and canonical logical model aliases (`stt`, `tts`, `embedding`, `image`). |

> **Optional dev-only MCP (outside the 4 core runtime servers):** `gemini/config/mcp_config.json` registers `figcraft` (`figcraft-cli mcp --headless --when-closed headless`) strictly confined via `--automation-read-root` and `--automation-write-root` to `/home/wuxxin/agent-shared/code/mypai`. It is never added to `omp/agent/mcp.json` or ephemeral workers.

See [MCP Servers](mcp-servers.md) for `mcp_config.json` / `mcp.json` role wiring and execution boundaries.

---

## 3. Canonical HTTP Routes & `/v1` ↔ `/ui` Parity

- **Principal I/O & Presence Routing:** `/v1/{informs,approvals,asks}`, `/v1/attention`, `/ui/*` cookie-gated equivalents, and `POST /{v1,ui}/presence/routing` (`mode`: `auto | desktop | mobile | dnd`; `POST /{v1,ui}/presence/dnd` delegates to `routing_mode = "dnd" | "auto"`)
- **Unified Telemetry & Drill-Down:** `/ui/overview` returns one unified `turns` array (durable `principal_turn_telemetry` for both RPC sessions and one-offs) plus `finished_agents` (5 most recent distinct completed/errored agents); `GET /ui/telemetry/turns/{call_id}/requests` (cookie-only) proxies `local-router` sub-requests
- **Cookie-Only Strictly Read-Only Live Session Views (`401` on Bearer, `403` cross-origin):**

    - `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` — live Dagu run status and step stdout/stderr tail (`read_only: true`)
    - `GET /ui/sessions/live/rpc/{session_name}` — bounded `redact_trace_preview()`-scrubbed in-memory live RPC trace paired with SSE topic `"session_live"` (`read_only: true`; zero send/abort/mutate controls)

- **Local Inference Router (`:21080`):** `GET /v1/usage/requests` (`?call_id=&parent_call_id=&include_children=&limit=`) and `GET /v1/usage/audit` (`?day=&range=&limit=`), correlated via ASCII-sanitized headers `X-MyPAI-Call-Id` and `X-MyPAI-Parent-Call-Id` (`<= 128` chars, `^[A-Za-z0-9._:-]+$`)
- **System Ops (`admin` + `HIGH-RISK` approval):** `POST /v1/system/{upgrade,restart}`
- **Work Board (Phase 17 additions with `/v1` ↔ `/ui` parity):**

    - `GET /{v1,ui}/board/cards/{card_id}/plan` — read-only structured `PL-*` plan content
    - `GET /{v1,ui}/board/cards/{card_id}/artifacts` & `/{name:path}` — symlink-contained artifact listing/reads
    - `GET /v1/board/cards/{card_id}/evidence/{pack_id}/diff.html` — `/v1` parity with `/ui`
    - `GET /{v1,ui}/board/cards/{card_id}/run` — strictly read-only live run viewer (zero mutate actions)
    - `POST /{v1,ui}/board/cards/{card_id}/merge` — atomic same-lane merge (`source_id` → target `card_id`; `409` on `private_required → non_private` or active/cross-lane)
    - `POST /{v1,ui}/board/cards/{card_id}/request-changes` — enabled on `needs_plan_approval`, `planned`, and `review`
    - **Retired & Deleted:** `POST /{v1,ui}/board/cards/{card_id}/routing` (canonical: `/privacy-scope`), all `/v1/mood*` & `/ui/mood*` bespoke Mood routes (Phase 18), standalone `#/activity` WebUI tab (merged into unified `#/attention`), and resident PNG status pad (`status_pad.py`)

See [Principal Gateway](principal-gateway.md) and [Gateway Reference](gateway-reference.md) for complete schemas and Signal command parity (`/board merge <source_id> <target_id>`, `/board changes <id> <feedback...>`).

---

## 4. Verified Dagu `v2.31.1` HITL Endpoints & Orchestration Split (Path A)

Loopback Basic-Auth REST calls in `DaguClient` (`src/mypai/http_clients.py`):

| Method & Path | Purpose |
| :--- | :--- |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/complete` | Complete a waiting `action: human.task` step with typed form `inputs` (optimistic `expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/push-back` | Rewind a `human.task` step to its configured `rewind_to` step with feedback (optimistic `expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/resume` | Resume a paused DAG run after human task resolution |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/approve` | Approve a legacy `approval` step |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/reject` | Reject a legacy `approval` step |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/push-back` | Push back a legacy `approval` step |
| `GET /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/log` | Fetch step stdout/stderr log for the strictly read-only run viewer |

**Path A Orchestration Split (21 DAGs total under `workflows/dagu/dags/`):**

- **Work Board (`BoardDispatcher` + `BoardService`):** Single Work Board orchestrator managing WIP caps, 6-class error router, null-`runId`/staleness reconciler, `DecisionEngine` `plan_review` & `ship_review` gates (`kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review`), atomic same-lane merge, read-only plan/artifact/run viewer, and per-stage dispatch across the 8 Work Board stage DAGs (`intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial`).
- **General Dagu HITL (`HitlBridge` + `hitl-smoke.yaml`):** Bridges general Dagu `v2.31.1` `action: human.task` & `approval` steps (`complete`/`push-back` with optimistic `expectedIteration`) through `DecisionEngine` and Principal Gateway. *(Path A deleted the split-brain `work-board-pipeline.yaml`, `wb-` root run ID, `dispatch_pipeline()`, and `board-stage stage-hitl`. Phase 18 retired `morning-review.yaml` and `evening-review.yaml`.)*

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

*(Phase 18 retired and deleted `MR-` Mood review IDs along with `mood_reviews`.)*

---

## 6. Logical Model-Class Aliases

Physical model identifiers live **only** in `config/inference/router.yml`, `config/inference/strata.json`, `local-inference.yml`, and telemetry header `X-MyPAI-Resolved-Model`.

| Logical ID | Router Backend | Notes |
| :--- | :--- | :--- |
| `chat` | `backends.chat` | Primary reasoning/coding chat model (`efforts: [low, medium, xhigh]`) |
| `tiny` | `backends.tiny` | Fast classification, dictation cleanup, summaries |
| `embedding` | `backends.embedding` | Vector embeddings |
| `fim` | `backends.fim` | Fill-in-the-middle editor completion |
| `stt` | `backends.stt` | Speech-to-text transcription |
| `tts` | `backends.tts` | Text-to-speech synthesis |
| `image` | `backends.image` | Image generation (optional / disabled by default) |
| `rerank` | `backends.rerank` | Document reranking (reserved / disabled by default) |

See [Local Inference Stack](inference/index.md) and [Router](inference/router.md) for backend details and stale-alias removal.

---

## 7. Canonical Environment Variables & Shared Helpers

Resolved centrally in `src/mypai/defaults.py`:

| Variable | Purpose |
| :--- | :--- |
| `LOCAL_ROUTER_BASE_URL` | Primary local-router URL override (normalized to end in `/v1`; falls back to `OPENAI_BASE_URL`) |
| `OPENAI_BASE_URL` | Secondary OpenAI-compatible router URL override |
| `PRINCIPAL_GATEWAY_URL` | Principal Gateway base URL override |
| `PRINCIPAL_GATEWAY_TOKEN` | Bearer token for `/v1/*` routes |
| `DAGU_BASE_URL` | Dagu HTTP API base URL override |
| `DAGU_AUTH_BASIC_USERNAME` / `DAGU_AUTH_BASIC_PASSWORD` | Dagu loopback Basic Auth credentials |
| `MYPAI_PROMPTS_DIR` | Override directory for `src/mypai/prompts.py` (default `~/.omp/agent/prompts`) |
| `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` | Standard XDG roots |
| `LIFEOS_DIR`, `LIFEOS_CWD` | LifeOS runtime and private workspace roots |
| `PEERS_ROLE` | 4-tier role (`limited` \| `peer` \| `coordinator` \| `admin`) |

- **Retired environment variables (deleted):** `LOCAL_ROUTER_URL`, `LLAMA_CPP_BASE_URL`

---

## 8. Prompt SSOT (`omp/agent/prompts/`)

Loaded fail-closed via `mypai.prompts.load_prompt_asset()` / `render_prompt_asset()`:

- `judges/policy-judge.md` — `tool_agent` policy reviewer *(replaces retired `peer-controller.md`)*
- `judges/review-judge.md` — `direct_llm` Work Board plan & ship reviewer
- `voice-assistant.md` — unified voice assistant instructions
- `dictation-cleanup.md` — STT dictation cleanup template
- `board-privacy-classifier.md` — fail-closed Work Board intake privacy classifier
- `board-planner.md` — Work Board planner prompt
- `board-verifier.md` — independent Evidence Pack verifier prompt
- `signal-harvester.md` — nightly signal harvester prompt
- `media-briefing.md` — spoken audio briefing script template
- `session-summary.md`, `principal-chat.md`, `lifeos-ops.md`

---

## 9. Unified `DecisionEngine` & Failure Taxonomy

Configured under `decisions:` in `config/gateway.yml` (implemented in `src/mypai/gateway/decisions.py`, audited in `decision_audit`; replaces retired `delegation.py` and `validity_gate.py`):

- **Kinds:** `approval` | `ask` | `dagu_hitl` | `board_triage` *(Work Board `plan_review` & `ship_review` use `kind: approval`, `origin_type: board`, `step_name: plan_review|ship_review` under Path A)*
- **Origin types:** `session` | `terminal_escalate` | `mcp` | `workflow` | `board`
- **Risk levels:** `low` | `normal` | `high` *(hard Python floor: `high` can never run in `delegate` mode)*
- **Policy modes:** `human_only` | `advisory` | `delegate`
- **Verdict actions:** `approve` | `revise` | `deny` | `escalate_human` | `escalate_high_risk`
- **Confidence levels:** `high` | `medium` | `low`
- **Runner profiles:** `direct_llm` (`review-judge`, 0 tools) | `tool_agent` (`policy-judge`, `read,grep,glob` only)
- **Failure taxonomy (`error_class`):** `infra_unavailable` | `timeout` | `build_error` | `verify_error` | `policy_violation` | `unknown`
