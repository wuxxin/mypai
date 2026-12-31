# Unified MCP & Execution Tiers

Authoritative contract for MyPAI's **single role-gated `mypai` MCP server (`bin/mypai-mcp`)**, the **6 cryptographically role-bound Gateway tokens**, and the **3-tier execution separation** governing every agent, wrapper, and workflow call.

---

## 1. Single Role-Gated `mypai` MCP (`bin/mypai-mcp`)

Milestone 21 collapsed the 4 legacy per-service MCP binaries into **one** role-gated stdio MCP server (`bin/mypai-mcp` → `src/mypai/mcp/unified.py`), registered identically as `"mypai"` in both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`.

```mermaid
flowchart LR
    OMP["omp / lifeos (token:admin)"]
    AGY["Antigravity / agy (token:admin)"]
    WRK["Ephemeral Workers (token:limited)"]
    MCP["bin/mypai-mcp (Single Role-Gated MCP)"]
    GW["mypai-gateway :22085 (/v1/mcp/capabilities)"]
    MESH["daemon.sock Mesh"]
    DAG["Dagu :22080 (/v1/workflows/*)"]
    MED["local-router + xberg + desktop-bridge"]

    OMP & AGY & WRK --> MCP --> GW
    GW --> MESH & DAG & MED
```

- **Gateway-computed capability SSOT:** On startup (and tool dispatch), `bin/mypai-mcp` authenticates to `mypai-gateway` (`:22085`) with the sandbox's single `MYPAI_GATEWAY_TOKEN` and queries `GET /v1/mcp/capabilities`. Gateway computes the exact allowed tool list server-side via `compute_mcp_tool_surface(role, ephemeral)` (`src/mypai/gateway/role_auth.py`).
- **Gateway-owned control plane:** `mypai-gateway` owns the single persistent `daemon.sock` peer mesh (`GatewayMeshHub` + `/v1/peers/*`), fronts Dagu (`/v1/workflows/{read,change,execute,watch}` with server-side role & fail-closed cloud privacy checks), mediates local media + `xberg` (`/v1/media/*`), proxies desktop sound & MPRIS over `desktop-bridge.sock` (preserving `audio: false` & `dbus: false` on `mypai-gateway`), and brokers privileged runs (`/v1/privileged/run`).
- **3 new Milestone 21 tools:** `desktop_play_sound`, `desktop_mpris` (play/pause/next/status over `desktop-bridge.sock`), and `privileged_run` (requests a pre-declared capability profile from `src/mypai/privileged_profiles.py` behind SHA-256 TOCTOU + `HIGH-RISK` Principal approval).

### Role-Gated Tool Surface (`GET /v1/mcp/capabilities`)

Defaults fail-closed to `limited` (`limited < peer < coordinator < admin`), derived strictly from constant-time SHA-256 token lookup on `MYPAI_GATEWAY_TOKEN`:

| Token Identity | Count | Human I/O & Board (13) | Peers (7) | Workflows (4) | Media & Desktop (8) | Privileged & System (3) |
| :--- | :---: | :--- | :--- | :--- | :--- | :--- |
| **`token:admin`** | **35** | All 6 I/O + 7 Board | All 7 (incl. `start`/`abort`/`stop`) | All 4 (cloud privacy guard on cloud) | All 6 local media + `desktop_play_sound`, `desktop_mpris` | `privileged_run`, `gateway_system_upgrade`, `gateway_system_restart` |
| **`token:coordinator`** | **33** | All 6 I/O + 7 Board | All 7 (`session:*` & peers) | All 4 | All 6 local media + `desktop_play_sound`, `desktop_mpris` | `privileged_run` only (no `/v1/system/*`) |
| **`token:peer`** | **27** | All 6 I/O + 7 Board | Read & message (`peers_policy`, `list_peers`, `send_peer`, `read_inbox`) | `dagu_read`, `dagu_execute` (non-admin), `dagu_watch` | All 6 local media (`list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document`) | `privileged_run` only |
| **`token:limited`** / **`AGY_EPHEMERAL=1`** | **9** | `principal_inform`, `principal_ask_question`, `principal_gateway_health` | None | None | All 6 local media | None |

- **Two non-MCP internal tokens:** `token:dagu-internal` (Work Board `/internal/board/*` Proof-of-Dispatch + `POST /internal/privileged/run`) and `token:desktop-bridge` (sole `principal_verified=True` Bearer identity for `/v1/ui/tickets`, approval/ask callbacks, presence, and host ops).
- **Cloud privacy-boundary guard (server-side):** On cloud callers (`~/agent-private/lifeos` unmounted), Gateway blocks `dagu_change` and `dagu_execute(inline_spec)` targeting `lifeos=true` workers or private paths (`agent-private`, `LIFEOS_CWD`, `USER/`, `MEMORY/`, `PIM/`, `MoodProtocol.md`). Delegate local-only private work to `session:lifeos-ops` via `send_peer`.
- **Schema & deduplication invariants:** `list_peers` deduplicates gateway-managed `session:*` child `omp`/`omp-peers` processes using `MYPAI_SESSION_NAME` (zero phantom `interactive-terminal` duplicates); `dagu_read(target="runs")` rejects `name`/`perPage` cleanly; `principal_inform` raises `ToolError`; all tools enforce `Literal` / `Field` bounds.

---

## 2. Three-Tier Execution Separation (What Calls What)

```mermaid
flowchart LR
    CLR["Callers (User · Hooks · Dagu · Gateway)"]
    TA["Tier A (codex-shim · llm-call · local-media)"]
    TBL["Tier B Local (omp-call --local --ephemeral / --workflow)"]
    TBC["Tier B Cloud (agy-call --ephemeral / --workflow)"]
    TC["Tier C Sessions (principal-chat · lifeos-ops · TUI/GUI)"]
    INF["local-router (:21080)"]
    DAG["Dagu v2.32.1 (:22080)"]

    CLR --> TA & DAG & TC
    DAG --> TBL & TBC & TA
    TA & TBL & TC --> INF
```

| Tier | Entrypoints | Isolation & Telemetry Contract |
| :--- | :--- | :--- |
| **Interactive TUI / GUI** | `omp`, `lifeos`, `agy`, `antigravity` | Full `mypai` MCP (`token:admin`). `omp-call --local --lifeos` rejects `--cloud --lifeos`. Interactive `agy` fires unified `bin/agy-hook` on `SessionStart` / `PreInvocation` / `Stop` (session root `CL-<cid>` + per-turn child spans `CL-<cid>-t<N>`, numeric `PLANNER_RESPONSE` counters only). |
| **Tier A — Stateless CLIs & Adapters** | `llm-call`, `local-media`, `codex-shim` | `llm-call` enforces `--local \| --cloud`, canonical `--json-schema`, and explicit role-aware `max_tokens`. `local-media` wraps local STT/TTS/embed/image/`xberg`. `codex-shim` routes `Review.ts` weekly/monthly runs onto isolated fail-local `omp -p`. *(LifeOS `Inference.ts` now calls `local-router :21080/v1/chat/completions` directly — no legacy CLI shim.)* |
| **Tier B — Ephemeral / Workflow Runners** | `omp-call --ephemeral/--workflow`, `agy-call --ephemeral/--workflow`, `board-stage`, `lifeos-signal-harvest` | Aligned flags across `omp-call` and `agy-call` (`--ephemeral`, `--workflow`, `--probe`/`--probe-timeout`, `-m`/`--model`, `--json-schema`, `--quiet`, `--max-tokens`), `memory: off`, `HISTFILE=/dev/null`, `OMP_EPHEMERAL=1` / `AGY_EPHEMERAL=1`, `--only-mcp=mypai` capped to `token:limited` (9 tools). `agy-call` backfills resolved model/tokens from `stream-json` + `transcript.jsonl`. |
| **Tier C — Steerable Named Sessions** | `session:principal-chat` (`coordinator`), `session:lifeos-ops` (`peer`, caller-switch & `>32k` auto-reset), `session:agy-ops` (`peer`, isolated non-private `mypai-agy-ops.service`, `0600` UDS) | `principal-chat` and `lifeos-ops` run via `rpc_session_base.py` over `OmpRpcProcess` (`daemon.sock`), tracked `TN-` turns, Two-Stage Stall Watchdog, and `MYPAI_PARENT_CALL_ID` propagation; `agy-ops` connects over `RemoteSocketSession` (`sessions[].socket_path`, zero `mounts.private`). |

---

## 3. Provenance, Call-Tree Parentage, `X-Client-Id` & Cost Profiler

- **Uniform flags & `CL-<uuidv7>`:** All wrappers accept `--source` and `--parent-call-id`, emit non-blocking `POST /v1/telemetry/turns` (`start`/`finish`, `<= 1 s` timeout, fail-open), and export `MYPAI_CALL_ID` / `MYPAI_PARENT_CALL_ID` to children.
- **Explicit `caller_type` resolution:** `resolve_caller_type()` resolves deterministically to `hook` (`LIFEOS_HOOK_NAME`), `workflow` (`DAG_RUN_ID`), `interactive-terminal` (TTY), else `headless-harness`, scrubbing stale inherited `MYPAI_CALLER_TYPE=interactive-gui`.
- **Repeatable cost, latency & ROI profiler:** `tools/benchmarks/bench_pipeline_cost.py` (`--dry-run`, `--mock-fixture`, `--json-out`, `--markdown-out`) profiles wall-clock latency, tokens, cache-hit %, and **`hook_roi`** (Hook & Guard Cost-vs-Catch) overhead across harnesses, named sessions, and Dagu stages.
- **Full `:21080` `X-Client-Id` + `X-MyPAI-Call-Id` attribution:**

| Client ID | Callers |
| :--- | :--- |
| `omp` | Default in `mypai.yml` `general.env`; `omp/agent/models.yml` forwards `x-client-id` |
| `lifeos` | `omp-call --local --lifeos`, direct `LIFEOS/TOOLS/Inference.ts`, `codex-shim` |
| `dagu` | `mypai-dagu*`, `workflows/dagu/base.yaml`, `llm-call --local`, `local-media` |
| `mypai` | `mypai-gateway` (`media.py`, `chat_memory.py`, `sessions.py`, `decisions.py`) |
| `pulse` | `VoiceServer/voice.ts` |

---

## 4. Critical Invariants & Gotchas

- **The `omp --only-mcp=` trap:** Passing an empty `--only-mcp=` disables the allowlist and loads all MCP servers. Ephemeral workers pin `--only-mcp=mypai` with `token:limited` (9 safe tools); pass `--no-tools` to disable MCP completely.
- **`agy -p` flag order:** Place all flags (`--output-format stream-json`, `--print-timeout`, `--model`, `--dangerously-skip-permissions`) **before** `-p "${prompt}"`.
- **Dagu REST numeric status:** Filter running runs with `status=1` (passing `status=running` returns HTTP `400`).
- **OAuth keyring boundary:** Headless `agy` (`profiles.headless-agy`, `mypai-dagu`) reaches `org.freedesktop.Secret.*` strictly through `mypai-dbus-secrets-proxy` (`dbus-secrets.sock`), keeping `dbus: false` everywhere else.
- **Read-only agent tool discipline:** Read-only judge/review agents (`policy-judge`, `scout`, `security-reviewer`, `writer`) explicitly forbid `bash` outside their allowlist and use native `grep(...)`/`glob(...)` tools.
