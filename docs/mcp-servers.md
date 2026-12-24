# MyPAI MCP Servers

MyPAI exposes four service-aligned Arch-Python stdio MCP servers (the **MCP spine**), mapping 1-to-1 to control-plane daemons with zero overlap. Every entrypoint in `bin/` ends in `-mcp`; the `mcpServers` key drops the suffix. All four are configured in `omp/agent/mcp.json` (`omp` / `lifeos`) and `gemini/config/mcp_config.json` (Antigravity / `agy`), resolved via `PATH` (`~/.local/bin` or `/usr/bin`, importing `mypai` from `~/.local/share/mypai/src` or system site-packages). See [Naming & Contracts SSOT](naming-and-contracts.md#2-mcp-server-roster-4-service-aligned-servers) for the canonical contract table.

| Key | Binary | Source | Backend Plane | Tools |
| :--- | :--- | :--- | :--- | :---: |
| `principal` | `principal-mcp` | `src/mypai/mcp/principal.py` | `mypai-gateway` (`:22085`, Bearer) | 15 |
| `peers` | `peers-mcp` | `src/mypai/mcp/peers/` + `src/mypai/omp_mesh.py` | Live agent mesh (`daemon.sock` + Gateway `/v1/sessions`) | 7 |
| `workflow` | `workflow-mcp` | `src/mypai/mcp/workflow.py` | `mypai-dagu` (`:22080/dagu/mcp`, Basic Auth) | 4 |
| `local-tools` | `local-tools-mcp` | `src/mypai/mcp/local_tools.py` | `local-router` (`:21080`) + local `xberg` CLI | 6 |

Each server is a system-Python stdio process (no `uv` venv, no listening port). They are started lazily by the harness (`omp` hosts them in its per-user daemon with `mcp.shared: true`, `mcp.idleStopMinutes: 15`). `omp/agent/mcp.json` explicitly passes `PEERS_ROLE` (defaulting to `limited`) and caller/session env vars (`MYPAI_CALLER_*`, `MYPAI_SESSION_*`) to `peers` and `principal`, and `PEERS_ROLE` to `workflow`, so concurrent `omp` and `lifeos` sessions in the same `cwd` never share trust roles or attribution, while stateless `local-tools` remains shared. `gemini/config/mcp_config.json` passes `--role=admin` explicitly to `peers`, `principal`, and `workflow` (and `--title=antigravity-bridge` to `peers`).

```mermaid
flowchart LR
    subgraph Callers
        OMP["omp / lifeos"]
        AGY["Antigravity / agy"]
        W["Workers (omp-call --ephemeral, agy-call --ephemeral, claude-shim)"]
    end
    OMP & AGY --> LT["local-tools (6)"] & PE["peers (7)"] & PR["principal (15)"] & WF["workflow (4)"]
    W -- "--only-mcp=local-tools" --> LT
    LT --> Router["local-router :21080"]
    PE --> Mesh["daemon.sock · gateway /v1/sessions"]
    PR --> GW["mypai-gateway :22085"]
    WF --> Dagu["mypai-dagu :22080/dagu/mcp"]
```

## `local-tools` (`local-tools-mcp`, 6 Tools)

Thin wrappers over the unified OpenAI-compatible `local-router` (`LOCAL_ROUTER_BASE_URL` / `OPENAI_BASE_URL`, default `http://127.0.0.1:21080/v1`, via `RouterClient`) and the local `xberg` document-extraction CLI (`submodules/aur-packages/xberg`). Always local, so it is the only server allowed for ephemeral workers. Requests use canonical logical model aliases (see [Local Inference Stack](inference/index.md)).

| Tool | Purpose | Logical Alias / Backend |
| :--- | :--- | :--- |
| `list_media_models` | List models currently served by `local-router` (`/v1/models`) | — |
| `transcribe_audio` | Speech to text | `stt` (`local-stt` `:20090`, CPU `sherpa-onnx`) |
| `speak_text` | Text to speech | `tts` (`local-tts` `:20095`; `af_heart`, `df_victoria`) |
| `embed_text` | Embeddings | `embedding` (`local-embedding` `:20082`, 1024-dim) |
| `generate_image` | Image generation | `image` (`local-image` `:20100`, on-demand, disabled by default) |
| `extract_document` | Extract clean text/tables/metadata from PDF, Office, HTML, email, archives, or scanned docs (auto-spills large outputs to `~/.cache/mypai-media/`) | Local `/usr/bin/xberg` CLI (pure-Rust formats + system Tesseract OCR) |

## `peers` (`peers-mcp`, 7 Tools)

Strictly live conversational peer discovery, messaging, and session lifecycle over `~/.omp/run/daemon/daemon.sock` (`pid:*`) and Gateway `/v1/sessions` (`session:*`). Eager-connects to `daemon.sock` on startup (title `antigravity-bridge` for Antigravity, `omp-peers` for `omp`).

> **Phase 17 boundary reduction (retired & deleted):** Unqueued subprocess spawning (`spawn_peer`, `run_once`, `src/mypai/mcp/peers/workers.py`), Dagu run controls (`dagu:*`), and `meta.legacy_type` have been deleted from `peers-mcp`. Durable background one-shots now route exclusively through `workflow-mcp` (`dagu_execute` with `inline_spec` or named DAGs) so local VRAM serializes cleanly on Dagu queues.

| Tool | Purpose |
| :--- | :--- |
| `peers_policy` | Show the effective monotonic role, capabilities, `allowed_cwds`, and mesh status |
| `list_peers` | Flat `ps`-style `agents[]` + `caller` + role-computed `actions[]` (live `pid:*` mesh terminals and `session:<name>` gateway sessions) |
| `send_peer` | Message a live peer (`pid:*` mesh packet or `session:*` turn) |
| `read_inbox` | Read replies from managed peers |
| `start_peer` | Start a gateway session (`session:<name>`) via `POST :22085/v1/sessions/{name}/start` |
| `abort_peer` | Abort the current turn of a managed peer |
| `stop_peer` | Gracefully stop a managed peer or session |

### Trust Roles (`--role` / `PEERS_ROLE`)

`peers-mcp`, `workflow-mcp`, and `principal-mcp` admin ops share the single monotonic 4-tier role ladder (`limited < peer < coordinator < admin`, defaulting to `limited` when neither `--role` nor `PEERS_ROLE` is set):

| Tier | `peers-mcp` (live mesh & sessions) | `workflow-mcp` (Dagu proxy) | `principal-mcp` (`gateway_system_*`) |
| :--- | :--- | :--- | :--- |
| `limited` | Inspect & message `~/agent-shared` `pid:*` peers only | `dagu_read`, `dagu_watch` only | Blocked |
| `peer` | + message `session:*` and mounted `lifeos` peers | + `dagu_execute` on non-admin named DAGs | Blocked |
| `coordinator` | + `start_peer` / `abort_peer` / `stop_peer` on `session:*` | + `inline_spec` & `dagu_change` *(subject to cloud privacy guard)* | Blocked |
| `admin` | + raw OS `SIGINT`/`SIGTERM` on external `pid:*` terminals | + admin DAGs (`admin-*`, `system-*`) & admin ops (`add_worker`, `upgrade`) | Allowed *(still triggers Gateway host preflight + `HIGH-RISK` Principal approval)* |

- **Config wiring:**

    - `gemini/config/mcp_config.json` (interactive Antigravity GUI): passes `--role=admin` to `peers`, `principal`, and `workflow` (and `--title=antigravity-bridge` to `peers`).
    - `omp/agent/mcp.json` (`omp` / `lifeos`): forwards `${PEERS_ROLE:-limited}` to `peers`, `principal`, and `workflow` (`omp-call` exports `PEERS_ROLE=admin` for interactive terminals; Gateway sets `peers_role: coordinator` for `principal-chat` and `peers_role: peer` for `lifeos-ops` in `config/gateway.yml`).

- **Fail-closed `limited` & `peers` guards:**

    - `send_peer` to `session:<name>` requires `peer` or higher (`limited` is rejected).
    - `send_peer` to live mesh PIDs (`pid:<N>`) fails closed under `limited` whenever peer metadata is missing (`peer_info is None`), lacks a `cwd`, points outside `~/agent-shared` (including `~/agent-private/*`), or carries a `lifeos` title.
    - `abort_peer` / `stop_peer` on gateway sessions (`session:<name>`) require `coordinator` or `admin`; external OS PIDs (`pid:<N>`) require `admin`.

- **Real vs. Convention on cloud ↔ local `lifeos` collaboration:** Kernel mount isolation (**Real** boundary) removes `~/agent-private/lifeos` from `antigravity`, `agy-call`, `omp-call --cloud`, and plain `omp` — cloud agents cannot read private LifeOS files directly. Cloud ↔ local `lifeos` collaboration via `peers-mcp` is a **Convention** boundary: `antigravity` runs with `--role=admin` so it can message the local `session:lifeos-ops` privacy airlock (or interactive `lifeos` terminals), which runs locally and returns sanitized answers without exposing raw private files.

## `principal` (`principal-mcp`, 15 Tools)

Reaches the principal, Work Board, and Gateway host ops through `mypai-gateway` (`:22085`), which routes across GNOME Desktop and Signal (`messenger`). `MYPAI_CALLER_{SOURCE,TYPE,LLM}` (auto-exported by `omp-call`, `agy-call`, and `principal-* --from-dagu`) tags each call.

### Human I/O (6 Tools)

| Tool | Purpose |
| :--- | :--- |
| `principal_inform` | Unified one-way or interactive inform (`tier`, `urgency`, `interaction_mode`, `reaction_actions`, `follow_up`, `conversation_seed`, `attachments`, `ui_surface`, `link_preview`, `voice_text`, `target_channel`) |
| `principal_request_approval` | Blocking (`mode=wait`) or async (`callback_url`) approval (`risk=normal\|high`, `urgency`, `ttl_seconds`, `tool_call_id`, `parent_tool_call_id`, `plan_file_path`, `target_channel`, `ui_surface`) |
| `principal_list_approvals` | Query approvals by status |
| `principal_ask_question` | Structured (poll/dialog/`UiSurface`) or free-text question (`urgency`, `ttl_seconds`, `default_option`, `target_channel`) |
| `principal_react` | Emoji reaction on a principal message (use sparingly) |
| `principal_gateway_health` | Gateway, Postgres, SSE, and chat state |

### Work Board (7 Tools)

| Tool | Purpose |
| :--- | :--- |
| `board_list` | List Work Board cards (optional status/lane filter) |
| `board_get` | Fetch a single card with metadata, failure badge, and recent events |
| `board_create` | Create a new Work Board card |
| `board_update` | Update card fields (`PATCH /v1/board/cards/{card_id}`) |
| `board_action` | Execute lifecycle action (`promote` \| `approve_plan` \| `request_changes` \| `replan` \| `ship` \| `park` \| `resume` \| `privacy_scope`) |
| `board_merge` | Atomic same-lane merge (`source_id` → `target_id`; `409` on `private_required → non_private` or active/cross-lane) |
| `board_plan` | Read-only structured `PL-*` plan artifact (`GET /v1/board/cards/{card_id}/plan`) |

### Admin Host Ops (2 Tools)

| Tool | Purpose |
| :--- | :--- |
| `gateway_system_upgrade` | Request `POST /v1/system/upgrade` (`target`: `mypai` \| `signal` \| `syncthing` \| `local-inference` \| `all`). Requires `PEERS_ROLE=admin`; always triggers host preflight + `HIGH-RISK` Principal approval. |
| `gateway_system_restart` | Request `POST /v1/system/restart`. Requires `PEERS_ROLE=admin`; always triggers host preflight + `HIGH-RISK` Principal approval. |

Full parameters: [Gateway Reference](gateway-reference.md). CLI equivalents: `principal-inform`, `principal-approval`, `principal-ask`, `principal-chat` (with `--from-dagu --step NAME` for Dagu workflow callbacks). *(Phase 18 retired `bin/principal-mood`.)*

## `workflow` (`workflow-mcp`, 4 Tools)

Stdio proxy for Dagu's built-in Streamable HTTP MCP (`:22080/dagu/mcp`, Dagu `>=2.31.1`), with Basic Auth injected from `DAGU_AUTH_BASIC_PASSWORD`, read timeout sized (`330 s`) for long-polling `dagu_watch` waits (up to `waitTimeoutSeconds: 300`), and usage examples added to `tools/list`.

| Tool | Example |
| :--- | :--- |
| `dagu_read` | `{"target": "dags"}` / `{"target": "runs", "name": "daily-digest"}` |
| `dagu_change` | `{"type": "upsert_dag", "mode": "preview", "name": "...", "spec": "..."}` (preview before apply) |
| `dagu_execute` | `{"action": "start", "name": "hitl-smoke", "wait": false}` or `{"action": "enqueue", "targetType": "inline_spec", "spec": "...", "queue": "..."}` |
| `dagu_watch` | `{"target": "run", "name": "daily-digest", "dagRunId": "<run_id>", "waitTimeoutSeconds": 60}` (wait for run/DAG/spec state changes instead of polling; pass returned `version` as `since`) |

### `workflow-mcp` Role & Cloud Privacy Guards

- **Monotonic `PEERS_ROLE` enforcement:**

    - `limited`: `dagu_read` and `dagu_watch` only (`dagu_execute` and `dagu_change` rejected).
    - `peer`: adds `dagu_execute` on non-admin named DAGs (`inline_spec`, `dagu_change`, admin DAGs, and admin ops rejected).
    - `coordinator`: adds `inline_spec` execution and `dagu_change` *(subject to cloud privacy guard)*.
    - `admin`: adds admin DAGs (`admin-*`, `system-*`, `admin_*`, `system_*`) and admin operations (`add_worker`, `upgrade`).

- **Cloud privacy-boundary guard:** On cloud harnesses (where `~/agent-private/lifeos` is unmounted), `workflow-mcp` blocks `inline_spec` and `dagu_change` payloads targeting `lifeos=true` workers or referencing private paths (`agent-private`, `LIFEOS_CWD`, `USER/`, `MEMORY/`, `PIM/`). Private LifeOS/PIM work from cloud harnesses must delegate to `session:lifeos-ops` via `peers-mcp` (`send_peer`).
- **Ephemeral lock:** Hard-disabled when `AGY_EPHEMERAL=1` (exits immediately).

## Optional Dev-Only Design MCP (`figcraft`)

Outside the 4 core runtime MyPAI MCP servers, `gemini/config/mcp_config.json` registers an optional dev-only **`figcraft`** MCP server for interactive Antigravity UI wireframing and headless PNG rendering:

```json
"figcraft": {
  "command": "figcraft-cli",
  "args": [
    "mcp",
    "--headless",
    "--when-closed", "headless",
    "--automation-read-root", "/home/wuxxin/agent-shared/code/mypai",
    "--automation-write-root", "/home/wuxxin/agent-shared/code/mypai"
  ]
}
```

- **Confinement:** Strictly repo-confined via `--automation-read-root` and `--automation-write-root` to `/home/wuxxin/agent-shared/code/mypai`; `~/agent-private/lifeos` stays kernel-unmounted in `antigravity-gui`.
- **Harness scope:** Antigravity dev/cloud harness only — never registered in `omp/agent/mcp.json` and never exposed to ephemeral workers.

## MCP-First Skills (`skills/mypai/`)

`skills/mypai/SKILL.md` leads immediately with the 4-server MCP spine (`principal`, `peers`, `workflow`, `local-tools`) and concrete tool-first recipes (Work Board ops via `board_*`, host upgrades/restarts via `gateway_system_*`, Dagu workflows via `dagu_*`, local media/docs via `local-tools`, private LifeOS delegation via `peers` → `session:lifeos-ops`). Extended raw `/v1/*` HTTP `curl` payloads and endpoint inventories live on demand in `skills/mypai/references/http-api.md` so always-loaded skill prompts stay compact.

## Recursion Guard and Per-Harness Exposure

- Interactive `omp` / `lifeos` and Antigravity load all four servers (with interactive `agy` also firing `gemini/config/hooks.json` → `bin/agy-telemetry-hook` on `Stop` for numeric `CL-<conversation_id>` telemetry, and loading shared `skills/mypai/SKILL.md` + `skills/sandbox-ctl/SKILL.md`).
- Workers (`omp-call --local --ephemeral`, `omp-call --local --lifeos --ephemeral`, `claude-shim`) pin `--only-mcp=local-tools`. An **empty** `--only-mcp=` loads *all* servers, so use `--no-tools` to disable MCP entirely.
- `agy-call --ephemeral` (and `--workflow`) exports `AGY_EPHEMERAL=1`; `peers-mcp`, `workflow-mcp`, and `principal-mcp` then exit `1` immediately, avoiding connect hangs and cross-harness recursion. `local-tools` stays usable.
- Gateway named sessions get their role from `peers_role` in `config/gateway.yml` (`principal-chat` is `coordinator`, `lifeos-ops` is `peer`). Unified `DecisionEngine` policy review (`policy-judge`, `tool_agent` runner) runs as a stateless one-shot `omp-call --local --lifeos --ephemeral` subprocess with `--tools read,grep,glob` (`0 MiB` retained RAM) rather than a persistent session.

See [Execution Tiers](execution-tiers.md) for the full caller matrix.
