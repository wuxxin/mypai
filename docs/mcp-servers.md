# MyPAI MCP Servers

MyPAI exposes four Arch-Python stdio MCP servers (the **MCP spine**). Every entrypoint in `bin/` ends in `-mcp`; the `mcpServers` key drops the suffix. All four are configured identically in [`omp/agent/mcp.json`](../omp/agent/mcp.json) (`omp` / `lifeos`) and [`gemini/config/mcp_config.json`](../gemini/config/mcp_config.json) (Antigravity / `agy`), resolved via `PATH` (`~/.local/bin`, importing `mypai` from `~/.local/share/mypai/src`).

| Key | Binary | Source | Backend | Tools |
| :--- | :--- | :--- | :--- | :--- |
| `local-tools` | `local-tools-mcp` | `src/mypai/mcp/local_tools.py` | `local-router` `:21080` | 5 |
| `peers` | `peers-mcp` | `src/mypai/mcp/peers.py` | `daemon.sock`, Dagu, `omp --mode rpc`, `agy acp`, gateway `/v1/sessions` | 9 |
| `principal` | `principal-mcp` | `src/mypai/mcp/principal.py` | `mypai-principal-gateway` `:22085` (Bearer) | 7 |
| `workflow` | `workflow-mcp` | `src/mypai/mcp/workflow.py` | Dagu `:22080/mcp` (Basic Auth) | 3 (Dagu native, enriched with examples) |

Each server is a system-Python stdio process (no `uv` venv, no listening port). They are started lazily by the harness (`omp` hosts them in its per-user daemon with `mcp.shared: true`, `mcp.idleStopMinutes: 5`).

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
    WF --> Dagu["Dagu :22080/mcp"]
```

## `local-tools` (`local-tools-mcp`)

Thin wrappers over the unified OpenAI-compatible `local-router` (`http://127.0.0.1:21080/v1`). Always local, so it is the only server allowed for workers.

| Tool | Purpose | Model |
| :--- | :--- | :--- |
| `list_media_models` | List models served by the router (15 at last check) | — |
| `transcribe_audio` | Speech to text | `whisper-1` (`whisper-server` `:20090`) |
| `speak_text` | Text to speech | `kokoro` (`:20095`; `af_heart`, `df_victoria`) |
| `embed_text` | Embeddings | `qwen3-embedding` (`:20082`, 1024-dim) |
| `generate_image` | Image generation | `z-image-turbo` (`:20100`, on demand) |

## `peers` (`peers-mcp`)

Cross-session visibility, steering, and delegation. Eager-connects to `~/.omp/run/daemon/daemon.sock` on startup (title `antigravity-bridge` for Antigravity).

| Tool | Purpose |
| :--- | :--- |
| `peers_policy` | Show the effective role, scope, and per-tool permissions |
| `list_peers` | Flat `ps`-style `agents[]` + `caller` + role-computed `actions[]` (mesh terminals, `session:<name>` gateway sessions, `omp-rpc`/`agy-acp` workers, running Dagu steps as `dagu:<dag>/<run>` with `actable: false`) |
| `send_peer` | Message a peer (mesh packet, RPC steer/follow-up, ACP prompt) |
| `read_inbox` | Read replies from managed workers |
| `spawn_peer` | Start a persistent worker (`omp-rpc` or `agy-acp`) |
| `start_peer` | Start a gateway session (`session:<name>`) via `POST :22085/v1/sessions/{name}/start` |
| `abort_peer` | Abort the current turn of a managed peer |
| `stop_peer` | Gracefully stop a managed peer or session |
| `run_once` | One-shot JSON task via `omp-call --local --ephemeral` (or `--lifeos`) or `agy-call --ephemeral` |

### Trust roles (`--role` / `PEERS_ROLE`)

| Role | Default for | Capabilities |
| :--- | :--- | :--- |
| `limited` | `--scope=sanitized` | Respects scope; `~/agent-shared` allowed, `~/agent-private` gated by `--allow-lifeos-delegate` |
| `normal` | `--scope=local` | List, send, spawn, `run_once`; full `~/agent-private` visibility |
| `coordinator` | `principal-chat` (`peers_role` in `config/gateway.yml`) | `normal` + graceful `start`/`stop`/`abort` of sessions, workers, and Dagu runs |
| `admin` | Antigravity GUI (`--role=admin`) | `coordinator` + `SIGINT`/`SIGTERM` on external PIDs |

`abort_peer` and `stop_peer` are ownership-gated for managed workers; external terminals are protected unless `admin`. The `limited` role may touch `~/agent-private` only with `--allow-lifeos-delegate` or `PEERS_ALLOW_LIFEOS_DELEGATE=1` (no config file). Dagu run listing uses the numeric filter `status=1`.

## `principal` (`principal-mcp`)

Reaches the principal through `mypai-principal-gateway`, which routes across GNOME Desktop and Signal. `MYPAI_PRINCIPAL_SOURCE` (alongside auto-exported `MYPAI_CALLER_{SOURCE,TYPE,LLM}` from `omp-call`, `agy-call`, and `workflow-{approval,notify}`) tags each call.

| Tool | Purpose |
| :--- | :--- |
| `principal_notify` | One-way notification (`text`, `markdown`, or `structured` card; `spoiler`, `attachments`) |
| `principal_ask_approval` | Blocking (`mode=wait`) or async (`callback_url`) approval, `risk=normal\|high` |
| `principal_list_approvals` | Query approvals by status |
| `principal_ask_question` | Structured (poll/dialog) or free-text question |
| `principal_start_conversation` | Proactive conversation seed (`0 MiB` `omp` RAM until reply) |
| `principal_react` | Emoji reaction on a principal message (use sparingly) |
| `principal_gateway_health` | Gateway, Postgres, SSE, and chat state |

Full parameters: [Principal Gateway](principal-gateway.md#mcp-server-principal-mcp). CLI equivalents: `principal-notify`, `principal-approval`, `principal-ask`.

## `workflow` (`workflow-mcp`)

Proxy for Dagu's built-in MCP (`dagu_read`, `dagu_change`, `dagu_execute`), with Basic Auth injected from `DAGU_AUTH_BASIC_PASSWORD` and usage examples added to `tools/list`.

| Tool | Example |
| :--- | :--- |
| `dagu_read` | `{"target": "dags"}` / `{"target": "runs", "name": "morning-brief"}` |
| `dagu_change` | `{"type": "upsert_dag", "mode": "preview", "name": "...", "spec": "..."}` (preview before apply) |
| `dagu_execute` | `{"action": "start", "name": "morning-brief", "wait": false}` |

## Recursion Guard and Per-Harness Exposure

- Interactive `omp`/`lifeos` and Antigravity load all four servers.
- Workers (`omp-call --local --ephemeral`, `omp-call --local --lifeos --ephemeral`, `claude-shim`) pin `--only-mcp=local-tools`. An **empty** `--only-mcp=` loads *all* servers, so use `--no-tools` to disable MCP entirely.
- `agy-call --ephemeral` (and `--workflow`) exports `AGY_EPHEMERAL=1`; `peers-mcp`, `workflow-mcp`, and `principal-mcp` then exit `1` immediately, avoiding 90 s connect hangs and cross-harness recursion. `local-tools` stays usable.
- Gateway named sessions get their role from `peers_role` in [`config/gateway.yml`](../config/gateway.yml): `principal-chat` is `coordinator`, `peer-controller` is `normal` (and runs with `--no-tools`).

See [Execution Tiers](execution-tiers.md) for the full caller matrix.
