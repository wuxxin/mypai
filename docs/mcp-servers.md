# MyPAI MCP Servers

MyPAI exposes four Arch-Python stdio MCP servers (the **MCP spine**). Every entrypoint in `bin/` ends in `-mcp`; the `mcpServers` key drops the suffix. All four are configured identically in `omp/agent/mcp.json` (`omp` / `lifeos`) and `gemini/config/mcp_config.json` (Antigravity / `agy`), resolved via `PATH` (`~/.local/bin` or `/usr/bin`, importing `mypai` from `~/.local/share/mypai/src` or system site-packages).

| Key | Binary | Source | Backend | Tools |
| :--- | :--- | :--- | :--- | :--- |
| `local-tools` | `local-tools-mcp` | `src/mypai/mcp/local_tools.py` | `local-router` `:21080` + local `xberg` CLI | 6 |
| `peers` | `peers-mcp` | `src/mypai/mcp/peers/` + `src/mypai/omp_mesh.py` | `daemon.sock`, Dagu, `omp --mode rpc`, `agy acp`, gateway `/v1/sessions` | 9 |
| `principal` | `principal-mcp` | `src/mypai/mcp/principal.py` | `mypai-principal-gateway` `:22085` (Bearer) | 6 |
| `workflow` | `workflow-mcp` | `src/mypai/mcp/workflow.py` | Dagu `:22080/dagu/mcp` (Basic Auth) | 4 (Dagu native, enriched with examples) |

Each server is a system-Python stdio process (no `uv` venv, no listening port). They are started lazily by the harness (`omp` hosts them in its per-user daemon with `mcp.shared: true`, `mcp.idleStopMinutes: 15`; `omp/agent/mcp.json` explicitly keys `peers` and `principal` on `PEERS_ROLE` / `MYPAI_CALLER_*` / `MYPAI_SESSION_*` so concurrent `omp` and `lifeos` sessions in the same `cwd` never share trust roles or attribution, while stateless `local-tools` and `workflow` remain shared).

```mermaid
flowchart LR
    subgraph Callers
        OMP["omp / lifeos"]
        AGY["Antigravity / agy"]
        W["Workers (omp-call --ephemeral, agy-call --ephemeral, claude-shim)"]
    end
    OMP & AGY --> LT["local-tools"] & PE["peers"] & PR["principal"] & WF["workflow"]
    W -- "--only-mcp=local-tools" --> LT
    LT --> Router["local-router :21080"]
    PE --> Mesh["daemon.sock · Dagu runs · gateway sessions"]
    PR --> GW["gateway :22085"]
    WF --> Dagu["Dagu :22080/dagu/mcp"]
```

## `local-tools` (`local-tools-mcp`)

Thin wrappers over the unified OpenAI-compatible `local-router` (`http://127.0.0.1:21080/v1`) and the local `xberg` document-extraction CLI (`submodules/aur-packages/xberg`). Always local, so it is the only server allowed for workers.

| Tool | Purpose | Backend / Model |
| :--- | :--- | :--- |
| `list_media_models` | List models currently served by `local-router` (`/v1/models`) | — |
| `transcribe_audio` | Speech to text | `whisper-1` (`local-stt` `:20090`, CPU `sherpa-onnx`) |
| `speak_text` | Text to speech | `kokoro` (`:20095`; `af_heart`, `df_victoria`) |
| `embed_text` | Embeddings | `qwen3-embedding` (`:20082`, 1024-dim) |
| `generate_image` | Image generation | `z-image-turbo` (`:20100`, on-demand, disabled by default) |
| `extract_document` | Extract clean text/tables/metadata from PDF, Office, HTML, email, archives, or scanned docs (auto-spills large outputs to `~/.cache/mypai-media/`) | Local `/usr/bin/xberg` CLI (pure-Rust formats + system Tesseract OCR) |

## `peers` (`peers-mcp`)

Cross-session visibility, steering, and delegation. Eager-connects to `~/.omp/run/daemon/daemon.sock` on startup (title `antigravity-bridge` for Antigravity).

| Tool | Purpose |
| :--- | :--- |
| `peers_policy` | Show the effective monotonic role, capabilities, `allowed_cwds`, and mesh status |
| `list_peers` | Flat `ps`-style `agents[]` + `caller` + role-computed `actions[]` (mesh terminals, `session:<name>` gateway sessions, `omp-rpc`/`lifeos-rpc`/`agy-acp` workers, running Dagu steps as `dagu:<dag>/<run>` with `actable: false`) |
| `send_peer` | Message a peer (mesh packet, RPC steer/follow-up, ACP prompt) |
| `read_inbox` | Read replies from managed workers |
| `spawn_peer` | Start a persistent worker (`omp-rpc`, `lifeos-rpc`, or `agy-acp`) |
| `start_peer` | Start a gateway session (`session:<name>`) via `POST :22085/v1/sessions/{name}/start` |
| `abort_peer` | Abort the current turn of a managed peer |
| `stop_peer` | Gracefully stop a managed peer or session |
| `run_once` | One-shot JSON task via `omp-call --local --ephemeral` or `agy-call --ephemeral` |

### Trust Roles (`--role` / `PEERS_ROLE`)

`peers-mcp` uses a single monotonic 4-tier role ladder (`limited < peer < coordinator < admin`, defaulting to `limited` when neither `--role` nor `PEERS_ROLE` is set; legacy `--scope`, `--allow-lifeos-delegate`, and `normal` are removed):

| Tier | Inspect & `~/agent-shared` | Talk to `lifeos` / `session:*` & spawn in mounted `cwd` | Graceful lifecycle of managed peers (gateway `session:*`, running Dagu workflows) | Raw OS `SIGINT`/`SIGTERM` on external terminals / Pulse / GUI |
| :--- | :---: | :---: | :---: | :---: |
| `limited` | Yes | No | No | No |
| `peer` | Yes | Yes | No | No |
| `coordinator` | Yes | Yes | Yes | No |
| `admin` | Yes | Yes | Yes | Yes |

- **Role assignments:** Interactive `antigravity` GUI (`--role=admin` in `gemini/config/mcp_config.json`) and interactive `omp` / `lifeos` terminals (`PEERS_ROLE=admin` exported by `omp-call`) = `admin`; `principal-chat` = `coordinator` (`peers_role: coordinator` in `config/gateway.yml`); `session:lifeos-ops` and spawned `lifeos-rpc` workers = `peer` (while gateway policy delegation `routing.controller:` `peer-controller` runs stateless one-shot via `omp-call --local --lifeos --ephemeral`).
- **Fail-closed `limited` & role guards:**

  - `spawn_peer("lifeos-rpc")` and `send_peer` to `session:<name>` require `peer` or higher (`limited` is rejected).
  - `send_peer` to live mesh PIDs (`pid:<N>`) fails closed under `limited` whenever peer metadata is missing (`peer_info is None`), lacks a `cwd`, points outside `~/agent-shared` (including `~/agent-private/*`), or carries a `lifeos` title.
  - `abort_peer` / `stop_peer` are always allowed for workers spawned by the caller itself; gateway sessions (`session:<name>`) and running Dagu workflows (`dagu:<dag>/<run>`) require `coordinator` or `admin`; `stop_peer("pulse")` and external OS PIDs (`pid:<N>`) require `admin`. Dagu run listing uses the numeric filter `status=1`.
- **CLI equivalents for headless & workflow callers:** Direct single-shot and workflow runs use `bin/omp-call` (`--local|--cloud [--lifeos] --ephemeral|--workflow`), `bin/agy-call` (`--ephemeral|--workflow`), `bin/llm-call`, and `bin/local-media` instead of `peers-mcp:run_once`; see [Execution Tiers](execution-tiers.md) and [Services](services.md#workflow-helpers).
- **Real vs. Convention on cloud ↔ local `lifeos` collaboration:** Kernel mount isolation (**Real** boundary) removes `~/agent-private/lifeos` from `antigravity`, `agy-call`, `omp-call --cloud`, and plain `omp` — cloud agents cannot read private LifeOS files directly. Cloud ↔ local `lifeos` collaboration via `peers-mcp` is a **Convention** boundary: `antigravity` runs with `--role=admin` so it can message live local `lifeos` peers (`session:principal-chat` or interactive `lifeos` terminals), and those local peers (pinned to local `llama.cpp`) return sanitized answers without exposing raw private files.

## `principal` (`principal-mcp`)

Reaches the principal through `mypai-principal-gateway`, which routes across GNOME Desktop and Signal (`messenger`). `MYPAI_CALLER_{SOURCE,TYPE,LLM}` (auto-exported by `omp-call`, `agy-call`, and `workflow-{approval,inform}`) tags each call.

| Tool | Purpose |
| :--- | :--- |
| `principal_inform` | Unified one-way or interactive inform (`tier`, `urgency`, `interaction_mode`, `reaction_actions`, `follow_up`, `conversation_seed`, `attachments`, `ui_surface`, `link_preview`, `voice_text`, `target_channel`) |
| `principal_request_approval` | Blocking (`mode=wait`) or async (`callback_url`) approval (`risk=normal\|high`, `urgency`, `ttl_seconds`, `tool_call_id`, `parent_tool_call_id`, `plan_file_path`, `target_channel`, `ui_surface`) |
| `principal_list_approvals` | Query approvals by status |
| `principal_ask_question` | Structured (poll/dialog/`UiSurface`) or free-text question (`urgency`, `ttl_seconds`, `default_option`, `target_channel`) |
| `principal_react` | Emoji reaction on a principal message (use sparingly) |
| `principal_gateway_health` | Gateway, Postgres, SSE, and chat state |

Full parameters: [Gateway Reference](gateway-reference.md#2-principal-mcp-6-stdio-tools). CLI equivalents: `principal-inform`, `principal-approval`, `principal-ask`, `principal-chat` (plus Dagu wrappers `workflow-approval`, `workflow-inform`).

## `workflow` (`workflow-mcp`)

Proxy for Dagu's built-in MCP (`dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` in Dagu `>=2.31.0`), with Basic Auth injected from `DAGU_AUTH_BASIC_PASSWORD`, read timeout sized (`330 s`) for long-polling `dagu_watch` waits (up to `waitTimeoutSeconds: 300`), and usage examples added to `tools/list`.

| Tool | Example |
| :--- | :--- |
| `dagu_read` | `{"target": "dags"}` / `{"target": "runs", "name": "morning-brief"}` |
| `dagu_change` | `{"type": "upsert_dag", "mode": "preview", "name": "...", "spec": "..."}` (preview before apply) |
| `dagu_execute` | `{"action": "start", "name": "morning-brief", "wait": false}` |
| `dagu_watch` | `{"target": "run", "name": "daily-digest", "dagRunId": "<run_id>", "waitTimeoutSeconds": 60}` (wait for run/DAG/spec state changes instead of polling `dagu_read`; pass returned `version` as `since`) |

## Recursion Guard and Per-Harness Exposure

- Interactive `omp`/`lifeos` and Antigravity load all four servers (with interactive `agy` also firing `gemini/config/hooks.json` → `bin/agy-telemetry-hook` on `Stop` for numeric `CL-<conversation_id>` telemetry, and loading shared `skills/mypai/SKILL.md` + `skills/sandbox-ctl/SKILL.md`).
- Workers (`omp-call --local --ephemeral`, `omp-call --local --lifeos --ephemeral`, `claude-shim`) pin `--only-mcp=local-tools`. An **empty** `--only-mcp=` loads *all* servers, so use `--no-tools` to disable MCP entirely.
- `agy-call --ephemeral` (and `--workflow`) exports `AGY_EPHEMERAL=1`; `peers-mcp`, `workflow-mcp`, and `principal-mcp` then exit `1` immediately, avoiding 90 s connect hangs and cross-harness recursion. `local-tools` stays usable.
- Gateway named sessions get their role from `peers_role` in `config/gateway.yml` (`principal-chat` is `coordinator`, `lifeos-ops` is `peer`). Gateway policy delegation (`routing.controller:` `peer-controller`) runs as a stateless one-shot `omp-call --local --lifeos --ephemeral` subprocess with `--tools read,grep,glob` (`0 MiB` retained RAM) rather than a persistent session.

See [Execution Tiers](execution-tiers.md) for the full caller matrix.
