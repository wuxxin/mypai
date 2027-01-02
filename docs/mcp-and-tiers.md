# Unified MCP & Execution Tiers

Authoritative contract for MyPAI's **single role-gated `mypai` MCP server (`bin/mypai-mcp`, 47 tools max)**, the **8 cryptographically role-bound Gateway tokens**, the **single `bin/mypai` control-plane CLI**, and the **3-tier execution separation** governing every agent, wrapper, and workflow call.

---

## 1. Single Role-Gated `mypai` MCP (`bin/mypai-mcp`)

Both `omp/agent/mcp.json` and `gemini/config/mcp_config.json` register exactly **one** runtime MCP server: **`mypai`** (`bin/mypai-mcp` → `src/mypai/mcp/unified.py`).

```mermaid
flowchart LR
    LOC["Local (token:admin / peer)"]
    CLD["Cloud (admin-cloud / peer-cloud)"]
    EPH["Ephemeral (token:limited)"]
    MCP["bin/mypai-mcp (47 Tools Max)"]
    GW["mypai-gateway :22085 (ROUTE_POLICIES)"]
    PIM["Sole PIM Vault (Local-Only)"]
    DAG["Dagu :22080 (27 DAGs)"]
    BRG["desktop-bridge (Bauchbinde · MPRIS+)"]

    LOC & CLD & EPH --> MCP --> GW
    GW --> PIM & DAG & BRG
```

- **Gateway-computed capability SSOT:** On startup (and dispatch), `bin/mypai-mcp` authenticates with its single `MYPAI_GATEWAY_TOKEN` and queries `GET /v1/mcp/capabilities`. Gateway computes the exact allowed tool list via `compute_mcp_tool_surface(role, ephemeral)` (`src/mypai/gateway/role_auth.py`).
- **Gateway-owned control plane:** `mypai-gateway` owns the `daemon.sock` peer mesh (`GatewayMeshHub`), fronts Dagu (`/v1/workflows/*`), hosts the **sole PIM secret vault** (11 local-only `pim_*` tools), mediates local media + `xberg` (`src/mypai/media_client.py`), proxies desktop audio, **MPRIS+ (`players | select_player | launch_default`)**, and **`desktop_banner` (`Bauchbinde`)** over `desktop-bridge.sock`, and brokers privileged profiles (`/v1/privileged/run`).

### Role-Gated Tool Surface Across All 8 Tokens (`GET /v1/mcp/capabilities`)

| Token Identity | `cloud_restricted` | Total | Human I/O & Board (13) | Local PIM (11) | Peers (7) | Workflows (4) | Media & Desktop (9) | Privileged & System (3) |
| :--- | :---: | :---: | :--- | :--- | :--- | :--- | :--- | :--- |
| **`token:admin`** | `false` | **47** | All 6 + 7 | All 11 `pim_*` | All 7 | All 4 | All 6 + `desktop_{play_sound,mpris,banner}` | `privileged_run`, `gateway_system_{upgrade,restart}` |
| **`token:coordinator`** | `false` | **45** | All 6 + 7 | All 11 `pim_*` | All 7 | All 4 | All 6 + `desktop_{play_sound,mpris,banner}` | `privileged_run` only |
| **`token:peer`** | `false` | **38** | All 6 + 7 | All 11 `pim_*` | 4 read/msg | 3 (no `change`) | All 6 local media | `privileged_run` only |
| **`token:admin-cloud`** | **`true`** | **36** | All 6 + 7 *(no priv cards)* | **0** | All 7 *(no bulk inbox)* | All 4 *(cloud guard)* | All 6 + `desktop_{play_sound,mpris,banner}` | `privileged_run` *(no `hotrun-omp-real-home`)*, `gateway_system_*` |
| **`token:dagu-internal`** | `false` | **31** | Internal workflow & PoD callbacks (`POST /internal/privileged/run`, wake routes) | — | — | — | — | — |
| **`token:peer-cloud`** | **`true`** | **27** | All 6 + 7 *(no priv cards)* | **0** | 4 read/msg | 3 *(cloud guard)* | All 6 local media | `privileged_run` *(no `hotrun-omp-real-home`)* |
| **`token:desktop-bridge`** | `false` | **9** | Sole `principal_verified=True` Bearer token (tickets, resolve/answer, presence, host ops) | — | — | — | — | — |
| **`token:limited`** / **`ephemeral`** | **`true`** | **9** | `inform`, `ask_question`, `gateway_health` | **0** | **0** | **0** | All 6 local media | **0** |

- **11 local-only PIM tools (`pim_*`):** `pim_summary`, `pim_sync`, `pim_mail_list`, `pim_mail_read`, `pim_mail_draft`, `pim_mail_move`, `pim_mail_flag`, `pim_cal_list`, `pim_cal_upsert`, `pim_contacts_list`, `pim_contacts_upsert` (reversible/read-only only; zero SMTP send, zero permanent delete).
- **Cloud privacy-boundary guard (`src/mypai/privacy.py`):** Blocks `lifeos=true` workers, private paths (`agent-private`, `LIFEOS_CWD`, `USER/`, `MEMORY/`, `PIM/`, `MoodProtocol.md`), **`mypai pim`**, **`mypai lifeos`**, and **`personal-*` DAGs** on cloud specs and API calls. Delegate local-only private work to `session:lifeos-ops` via `send_peer`.
- **Unified `bin/mypai` CLI (`src/mypai/cli/mypai_cli.py`):** Replaces retired `bin/principal-{inform,ask,approval}`, `bin/board-stage`, `bin/lifeos-{signal-harvest,state-prune}`, and `bin/local-pim` with one typed launcher (`inform`, `ask`, `approval`, `chat {starter,turns}`, `board`, `workflow wake`, `pim`, `ingest {scan,status,baseline,youtube,github-stars,consolidate-learning}`, `presence routing`, `pricing check`, `lifeos {harvest,prune}`, `system {health,upgrade,restart}`). Zero raw HTTP calls remain in Dagu workflows.

---

## 2. Three-Tier Execution Separation

```mermaid
flowchart LR
    CLR["Callers (User · Hooks · Dagu · Gateway)"]
    TA["Tier A (bin/mypai · llm-call · local-media · codex-shim)"]
    TBL["Tier B Local (omp-call --local --ephemeral / --workflow)"]
    TBC["Tier B Cloud (agy-call --ephemeral / --workflow)"]
    TC["Tier C Sessions (principal-chat · lifeos-ops · agy-ops)"]
    INF["local-router (:21080)"]
    DAG["Dagu v2.32.1 (27 DAGs)"]

    CLR --> TA & DAG & TC
    DAG --> TBL & TBC & TA
    TA & TBL & TC --> INF
```

| Tier | Entrypoints | Isolation & Telemetry Contract |
| :--- | :--- | :--- |
| **Interactive TUI / GUI** | `omp`, `lifeos`, `agy`, `antigravity` | Local `lifeos` uses `token:admin` (47 tools + `LOCAL_ADDITIONS.local.md`); cloud `antigravity-gui` uses `token:admin-cloud` (36 tools, zero private mounts). `agy-hook` tracks strictly numeric `PLANNER_RESPONSE` counters (`CL-<cid>` / `CL-<cid>-t<N>`). |
| **Tier A — Stateless CLIs** | `mypai`, `llm-call`, `local-media`, `codex-shim` | `local-media models --quiet` checks active models; `LocalMediaClient.dictate_audio()` is the single dictation client. `LIFEOS/TOOLS/Inference.ts` calls `:21080` directly with `X-MyPAI-Parent-Call-Id`. |
| **Tier B — Ephemeral / Workflow Runners** | `omp-call`, `agy-call` | `--ephemeral` caps to `token:limited` (9 tools). `--workflow` pushes throttled (`~500ms` / tool-boundary) live trace snapshots into RAM `LiveCallRegistry` via `POST /v1/telemetry/turns/{call_id}/live` for full Dagu live-view parity in `#/sessions`. |
| **Tier C — Steerable Named Sessions** | `session:principal-chat` (`coordinator`), `session:lifeos-ops` (`peer`), `session:agy-ops` (`peer-cloud`) | `principal-chat` & `lifeos-ops` run over `OmpRpcProcess` (`daemon.sock`); `agy-ops` runs inside isolated non-private `mypai-agy-ops.service` (`0600` UDS `agy-ops.sock`). |

---

## 3. Provenance, Call-Tree Parentage & `X-Client-Id`

- **Uniform flags & `CL-<uuidv7>`:** All wrappers accept `--source` and `--parent-call-id`, emit non-blocking telemetry (`<= 1 s` timeout, fail-open), and export `MYPAI_CALL_ID` / `MYPAI_PARENT_CALL_ID` (matching `X-MyPAI-Parent-Call-Id` fixed in `Inference.ts`).
- **Repeatable cost & ROI profiler:** `benchmarks/bench_pipeline_cost.py` profiles wall-clock latency, tokens, cache-hit %, and `hook_roi` overhead.
- **Full `:21080` `X-Client-Id` attribution:** `omp` (default in `mypai.yml`), `lifeos` (`omp-call --local --lifeos`, `Inference.ts`, `codex-shim`), `dagu` (`mypai-dagu*`, `base.yaml`, `llm-call --local`, `local-media`), `mypai` (`mypai-gateway` `GatewayLlmRunner`), `pulse` (`VoiceServer/voice.ts`).

---

## 4. Critical Invariants & Gotchas

- **The `omp --only-mcp=` trap:** Passing an empty `--only-mcp=` disables the allowlist and loads all MCP servers. Ephemeral workers pin `--only-mcp=mypai` with `token:limited` (9 tools); pass `--no-tools` to disable MCP completely.
- **`agy -p` flag order:** Place all flags (`--output-format stream-json`, `--print-timeout`, `--model`, `--dangerously-skip-permissions`) **before** `-p "${prompt}"`.
- **Dagu REST numeric status:** Filter running runs with `status=1` (passing `status=running` returns HTTP `400`).
- **OAuth keyring boundary:** Headless `agy` (`profiles.headless-agy`, `mypai-dagu`, `mypai-agy-ops`) reaches `org.freedesktop.Secret.*` strictly through `mypai-dbus-secrets-proxy` (`dbus-secrets.sock`).
- **Read-only agent tool discipline:** Read-only judge/review agents (`policy-judge`, `scout`, `security-reviewer`, `writer`) explicitly forbid `bash` outside their allowlist and use native `grep(...)`/`glob(...)` tools.
