# MCP Spine & Execution Tiers

Authoritative contract for MyPAI's **4 service-aligned stdio MCP servers**, the monotonic **4-tier `PEERS_ROLE` ladder**, and the **3-tier execution separation** governing every agent, shim, and workflow call.

---

## 1. The 4-Server MCP Spine

Every entrypoint in `bin/` ends in `-mcp`; `mcpServers` keys drop the suffix. Configured identically in `omp/agent/mcp.json` (`omp` / `lifeos`) and `gemini/config/mcp_config.json` (Antigravity / `agy`).

```mermaid
flowchart LR
    OMP["omp / lifeos"]
    AGY["Antigravity / agy"]
    WRK["Workers (--only-mcp=local-tools)"]
    LT["local-tools (6)"]
    PE["peers (7)"]
    PR["principal (15)"]
    WF["workflow (4)"]
    SVC["Daemons (:21080 · daemon.sock · :22085 · :22080)"]

    OMP & AGY --> LT & PE & PR & WF
    WRK --> LT
    LT & PE & PR & WF --> SVC
```

| Key | Binary | Source | Backend Plane | Tools |
| :--- | :--- | :--- | :--- | :---: |
| `principal` | `principal-mcp` | `src/mypai/mcp/principal.py` | `mypai-gateway` (`:22085`, Bearer) | 15 |
| `peers` | `peers-mcp` | `src/mypai/mcp/peers/` + `src/mypai/omp_mesh.py` | Live mesh (`daemon.sock` + `/v1/sessions`) | 7 |
| `workflow` | `workflow-mcp` | `src/mypai/mcp/workflow.py` | `mypai-dagu` (`:22080/dagu/mcp`, Basic Auth) | 4 |
| `local-tools` | `local-tools-mcp` | `src/mypai/mcp/local_tools.py` | `local-router` (`:21080`) + local `xberg` CLI | 6 |

*(Outside the runtime spine, `gemini/config/mcp_config.json` optionally registers repo-confined dev-only **`figcraft`** for UI wireframing. Never registered in `omp` or ephemeral workers.)*

### Server Summaries & Phase 20 Hardened Schemas

- **`local-tools` (6 tools):** `list_media_models`, `transcribe_audio` (`stt`), `speak_text` (`tts`), `embed_text` (`embedding`), `generate_image` (`image`, disabled by default), `extract_document` (`/usr/bin/xberg` CLI). Enforces `Literal[...]` and numeric `Field(ge=..., le=...)` bounds with a clean non-HTTP error formatter for `xberg`.
- **`peers` (7 tools):** `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer`.

  - `send_peer` exposes explicit `mode: Literal["prompt", "steer", "follow_up"] = "prompt"` with concrete examples.
  - `read_inbox` documents all three modes (mesh inbox drain/peek, session turn list, single `TN-` turn fetch).
  - **Session-child deduplication:** `discovery.py` inspects `MYPAI_SESSION_NAME` so gateway-managed `session:*` child `omp` processes never emit duplicate phantom `interactive-terminal` `pid:<N>` rows alongside `session:lifeos-ops` or `session:principal-chat`.

- **`principal` (15 tools):**

  - **Human I/O (6):** `principal_inform`, `principal_request_approval`, `principal_list_approvals`, `principal_ask_question`, `principal_react`, `principal_gateway_health`. Raises `ToolError` (never raw `ValueError`), exposes `metadata` and `action_hash` on asks/approvals, and enforces `Literal[...]` enums across `tier`, `urgency`, `interaction_mode`, `risk`, `mode`, and `target_channel`.
  - **Work Board (7):** `board_list`, `board_get`, `board_create`, `board_update`, `board_action` (`BoardActionName` literal), `board_merge`, `board_plan`.
  - **Admin Host Ops (2):** `gateway_system_upgrade` (`SystemUpgradeTarget` literal: `mypai | signal | syncthing | local-inference | all`) and `gateway_system_restart` (`SystemRestartTarget` literal). Always triggers host preflight + `HIGH-RISK` Principal approval.

- **`workflow` (4 tools):** `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` (`330 s` read timeout for long-polling up to `300 s`).

  - `_enrich_tools_list_message()` documents exact allowed `query` keys per target — explicitly warning that `target="runs"` forbids top-level `name` and rejects `perPage` (use `query="name=<dag>&limit=<N>"`).
  - Canonical YAML field is `spec` (`type="upsert_dag"` on `dagu_change`; `targetType="inline_spec"` on `dagu_execute`).

### Monotonic 4-Tier Role Ladder (`--role` / `PEERS_ROLE`)

Defaults fail-closed to `limited` (`limited < peer < coordinator < admin`):

| Tier | `peers-mcp` | `workflow-mcp` | `principal-mcp` (`gateway_system_*`) |
| :--- | :--- | :--- | :--- |
| `limited` | Inspect & message `~/agent-shared` `pid:*` peers only | `dagu_read`, `dagu_watch` only | Blocked |
| `peer` | + message `session:*` and mounted `lifeos` peers | + `dagu_execute` on non-admin named DAGs | Blocked |
| `coordinator` | + `start_peer` / `abort_peer` / `stop_peer` on `session:*` | + `inline_spec` & `dagu_change` *(cloud privacy guard)* | Blocked |
| `admin` | + OS `SIGINT`/`SIGTERM` on external `pid:*` terminals | + admin DAGs & ops (`add_worker`, `upgrade`) | Allowed *(preflight + `HIGH-RISK` approval)* |

- **Config wiring:** Interactive Antigravity GUI passes `--role=admin`; `omp-call` exports `PEERS_ROLE=admin` for interactive terminals; Gateway sets `principal-chat = coordinator` and `lifeos-ops = peer`.
- **Cloud privacy-boundary guard:** On cloud harnesses (`~/agent-private/lifeos` unmounted), `workflow-mcp` blocks `inline_spec` and `dagu_change` targeting `lifeos=true` workers or private paths (`agent-private`, `LIFEOS_CWD`, `USER/`, `MEMORY/`, `PIM/`). Delegate private work to `session:lifeos-ops` via `peers-mcp`.

---

## 2. Three-Tier Execution Separation (What Calls What)

```mermaid
flowchart LR
    CLR["Callers (User · Hooks · Dagu · Gateway)"]
    TA["Tier A (claude-shim · codex-shim · llm-call · local-media)"]
    TBL["Tier B Local (omp-call --local --ephemeral / --workflow)"]
    TBC["Tier B Cloud (agy-call --ephemeral / --workflow)"]
    TC["Tier C Sessions (principal-chat · lifeos-ops · TUI/GUI)"]
    INF["local-router (:21080)"]
    DAG["Dagu (:22080)"]

    CLR --> TA
    CLR --> DAG
    CLR --> TC
    DAG --> TBL & TBC & TA
    TA & TBL --> INF
    TC --> INF
```

| Tier | Entrypoints | Isolation & Telemetry Contract |
| :--- | :--- | :--- |
| **Interactive TUI / GUI** | `omp`, `lifeos`, `agy`, `antigravity` | Full MCP spine (`PEERS_ROLE=admin`). `omp-call --local --lifeos` rejects `--cloud --lifeos`. Interactive `agy` fires `bin/agy-telemetry-hook` on `Stop` (numeric `PLANNER_RESPONSE` counters only). |
| **Tier A — Shims & Stateless CLIs** | `claude-shim`, `codex-shim`, `llm-call`, `local-media` | Local-only shims (`omp -p --profile=isolated`, `MYPAI_ROUTER_CLIENT_ID=lifeos`). `claude-shim` scrubs leaked `MYPAI_CALLER_TYPE=interactive-gui` and maps `--model haiku` (no tools) to `tiny`. `llm-call` enforces `--local \| --cloud` with canonical `--json-schema` (`local-media` wraps `local-tools`). |
| **Tier B — Ephemeral / Workflow Runners** | `omp-call --ephemeral/--workflow`, `agy-call --ephemeral/--workflow`, `board-stage`, `lifeos-signal-harvest` | `memory: off`, `HISTFILE=/dev/null`, `OMP_EPHEMERAL=1` (voice silenced) / `AGY_EPHEMERAL=1` (`peers`/`workflow`/`principal` exit `1`), `--only-mcp=local-tools`. `agy-call` supports `--probe` fast-fail, transcript backfill for `workflow:*cloud` model attribution, and idempotent `git worktree` setup in `board_stage.py`. |
| **Tier C — Steerable Sessions** | `session:principal-chat`, `session:lifeos-ops` | Managed via `rpc_session_base.py` over `OmpRpcProcess` (`daemon.sock`), tracked `TN-` turns, and `MYPAI_PARENT_CALL_ID` propagation into child hooks. |

---

## 3. Provenance, Hook Parentage & `X-Client-Id` Attribution

- **Uniform flags & `CL-<uuidv7>`:** All wrappers accept `--source` and `--parent-call-id`, emit non-blocking `POST /v1/telemetry/turns` (`start`/`finish`, `<= 1 s` timeout, fail-open), and export `MYPAI_PARENT_CALL_ID` to children.
- **Explicit `caller_type` resolution:** Never leaks `MYPAI_CALLER_TYPE=interactive-gui` into headless `claude-shim` or `llm-call` runs. Resolves deterministically to `hook` (`LIFEOS_HOOK_NAME` set), `workflow` (`DAG_RUN_ID` set), `interactive-terminal` (TTY and not hook/workflow), else `headless-harness`.
- **`workflow:*cloud` model attribution:** `agy-call.py` extracts resolved model and token counts from `agy --output-format stream-json` payloads and falls back cleanly to local `transcript.jsonl` `PLANNER_RESPONSE` counters when `stream-json` omits them.
- **Full `:21080` `X-Client-Id` + `X-MyPAI-Call-Id` attribution:**

| Client ID | Callers |
| :--- | :--- |
| `omp` | Default in `mypai.yml` `general.env`; `omp/agent/models.yml` forwards `x-client-id` |
| `lifeos` | `omp-call --local --lifeos`, `claude-shim`, `codex-shim` |
| `dagu` | `mypai-dagu*`, `workflows/dagu/base.yaml`, `llm-call --local`, `local-media` |
| `mypai` | `mypai-gateway` (`media.py`, `chat_memory.py`, `sessions.py`, `decisions.py`) |
| `pulse` | `VoiceServer/voice.ts` |

---

## 4. Critical Invariants & Gotchas

- **The `omp --only-mcp=` trap:** Passing an empty `--only-mcp=` disables the allowlist and loads **all** MCP servers. Workers pin `--only-mcp=local-tools`; pass `--no-tools` to disable MCP completely.
- **`agy -p` flag order:** Place all flags (`--output-format stream-json`, `--print-timeout`, `--model`, `--dangerously-skip-permissions`) **before** `-p "${prompt}"`.
- **Dagu REST numeric status:** Filter running runs with `status=1` (passing `status=running` returns HTTP `400`).
- **OAuth keyring boundary:** Headless `agy` (`profiles.headless-agy`, `mypai-dagu`) reaches `org.freedesktop.Secret.*` strictly through `mypai-dbus-secrets-proxy` (`dbus-secrets.sock`), keeping `dbus: false` everywhere else.
- **Read-only agent tool discipline:** Read-only judge/review agents (`policy-judge`, `scout`, `security-reviewer`, etc.) explicitly avoid `bash` when outside their allowlist and use native grep/glob tools instead of recursive shell `grep`/`find`.
