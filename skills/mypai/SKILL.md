---
name: mypai
description: Authoritative MCP-first operational guide to manage and use MyPAI across local omp, LifeOS, and cloud Antigravity harnesses — 4-server MCP spine (principal, peers, workflow, local-tools), tool-first recipes, architecture and ports, unified slash commands, #/sessions pricing & steering, #/board quick-actions, 4-mode routing, SNI tray, Ctrl+Alt+Space dictation, daily CLIs, PIM doctor/degraded UX, privacy boundaries, and SSOT deployment. Use when administering MyPAI services, invoking MyPAI MCP tools or CLIs, or verifying privacy and deployment rules.
---

# MyPAI Operational Guide (`mypai`)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Native MCP before shell:** Invoke MCP tools directly by tool name; NEVER shell out to CLI wrappers or raw `curl` when a native MCP tool exists.
- **Single Source of Truth (SSOT):** Edit canonical files in the `mypai` repo (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`, `config/`, `omp/agent/`, `gemini/`, `skills/`, `workflows/dagu/`, `src/`, `bin/`, `web/`). Live `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/bin`, and `~/.local/share/mypai` are derived copies — NEVER hand-edit them as the primary change.
- **Host upgrades & restarts via Gateway MCP:** Use `gateway_system_upgrade` / `gateway_system_restart` (`PEERS_ROLE=admin`) instead of asking the principal to run manual host commands.
- **Privacy isolation:** NEVER leak `~/agent-private/lifeos`, `USER/`, `MEMORY/`, `PIM/` data, `MoodProtocol.md` text, or KeePassXC secrets into cloud harnesses, prompts, or tracked repo files.
</critical>

## 1. 4-Server MCP Spine (Start Here)

MyPAI exposes **4 core runtime stdio MCP servers**. Prefer these tools for every operational action; fall back to raw HTTP only when no MCP tool covers the call (see [references/http-api.md](references/http-api.md)).

| Key | Binary | Count | Tools | Key Rules |
| :--- | :--- | ---: | :--- | :--- |
| `principal` | `principal-mcp` | 15 | `principal_inform`, `principal_request_approval`, `principal_list_approvals`, `principal_ask_question`, `principal_react`, `principal_gateway_health`, `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan`, `gateway_system_upgrade`, `gateway_system_restart` | `metadata` & `action_hash` supported on ask/approval; `Literal` enums on `board_list.status`, `board_action.action`, and `gateway_system_*.target`; `ToolError` on invalid `principal_inform`. Use `principal_react` SPARSELY (Signal sound). `gateway_system_*` requires `PEERS_ROLE=admin`. |
| `peers` | `peers-mcp` | 7 | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | Live peers (`pid:*` + `session:*`) only; `list_peers` deduplicates gateway-managed `session:*` child `omp` rows; `send_peer` defaults to `mode="prompt"`. Delegate private LifeOS/PIM work to `session:lifeos-ops` (keeps `session:principal-chat` clean). |
| `workflow` | `workflow-mcp` | 4 | `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` | `PEERS_ROLE` gated. `dagu_read(target="runs")` forbids top-level `name` and rejects `perPage`. Canonical spec field: `spec` / `inline_spec`. Cloud privacy guard blocks `lifeos=true`, local workers/queues, and private paths. Disabled when `AGY_EPHEMERAL=1`. ALWAYS preview `dagu_change` first (`mode: "preview"`). |
| `local-tools` | `local-tools-mcp` | 6 | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | `:21080` media aliases (`stt`, `tts`, `embedding`, `image`) + local `xberg` extraction (clean non-HTTP error formatting). Numeric/Literal schema constraints on `speak_text`, `generate_image`, `extract_document`. ONLY MCP server allowed for ephemeral/workflow workers (`--only-mcp=local-tools`). |

### Tool-First Recipes

- **Work Board (`principal` -> `board_*`):**
  - Inspect & triage: `board_list(status=...)`, `board_get(card_id="WK-...")`, `board_plan(card_id="WK-...")`.
  - Create & refine: `board_create(title=..., summary=...)`, `board_update(card_id=..., ...)`, `board_merge(source_id=..., target_id=...)`.
  - Lifecycle transitions: `board_action(card_id="WK-...", action="promote"|"approve_plan"|"request_changes"|"replan"|"ship"|"park"|"resume"|"privacy_scope", ...)`.
- **Host Upgrades & Restarts (`principal` -> `gateway_system_*`, `PEERS_ROLE=admin`):**
  - Deploy repo/manifest changes: `gateway_system_upgrade(target="mypai")` (`mypai | signal | syncthing | local-inference | all`). Triggers host preflight + SHA-256 `preflight_digest` + `HIGH-RISK` principal approval -> detached `scriptcopy` -> `sandbox-ctl install` -> restart.
  - Restart an allowlisted unit: `gateway_system_restart(target="mypai-gateway.service")`.
- **Human I/O (`principal` -> `principal_*`):**
  - Health probe: `principal_gateway_health()`.
  - Inform / Ask / Approve: `principal_inform(...)`, `principal_ask_question(..., mode="async")`, `principal_request_approval(...)`, `principal_list_approvals(status="pending")`.
- **Dagu Workflows (`workflow` -> `dagu_*`):**
  - Inspect DAGs or runs: `dagu_read(target="dags")` or `dagu_read(target="runs")` (do NOT pass `name` or `perPage` on `target="runs"`).
  - Modify safely: `dagu_change(type="upsert_dag", mode="preview", name="...", spec="...")` -> inspect diff -> re-run with `mode: "apply"`.
  - Run & await: `dagu_execute(action="start", name="<dag>", wait=false)` -> `dagu_watch(target="run", name="<dag>", dagRunId="<id>", waitTimeoutSeconds=60)`.
- **Local Media & Documents (`local-tools`):**
  - Discover models: `list_media_models()`.
  - Audio / embeddings / image / docs: `transcribe_audio(...)`, `speak_text(...)`, `embed_text(...)`, `generate_image(...)`, `extract_document(...)`.
- **Private LifeOS/PIM Delegation (`peers` -> `session:lifeos-ops`):**
  - Discover live peers: `list_peers()`.
  - Send scoped request: `send_peer(target="session:lifeos-ops", message="...", mode="prompt")` -> if `202` timeout returns `TN-...`, fetch result later via `read_inbox(...)`. Keep `session:principal-chat` reserved for human conversation.

---

## 2. Architecture, Ports, UX & Daily CLIs

### Port & Service Map

All local services bind loopback `127.0.0.1`. For Signal/Desktop links, ALWAYS use `http://127.0.0.1:<port>/...` (Signal Desktop skips `localhost`).

| Port | Service / Unit | Role |
| ---: | :--- | :--- |
| `22085` | `mypai-gateway.service` (`mypai-io.slice`) | Principal Gateway: GNOME/Signal/WebUI I/O, `/ui` SPA (`#/attention`, `#/sessions` with `Estimated API Price` + `"Steer…"`, `#/board` search/quick-actions/reorder, fullscreen `#/chat` + `/` autocomplete, `#/pim` degraded banners), unified `slash_commands.py` (`GET /{v1,ui}/chat/commands`), `/dagu/` proxy, `HostDrawer`, Work Board, Turn Telemetry + `config/pricing.yml` |
| `21080` | `local-router.service` (`local-inference.slice`) | OpenAI-compatible router: chat/vision, embeddings, FIM, STT/TTS, `/v1/audio/dictations`, `X-MyPAI-Call-Id` / `X-MyPAI-Parent-Call-Id`, SSOT `config/pricing.yml`, `/v1/usage/{requests,audit}`, `/v1/events` SSE, `WS /v1/realtime` |
| `20080` | `local-chat-strata.service` | Resident dGPU MoE (`chat`, Strata `v0.2.36.1`, `concurrency=1`, S3 sleep `SIGUSR1`) |
| `20081` | `local-tiny.service` | iGPU `Vulkan0` `tiny` (`reasoning_budget=0`, lightweight hooks `PromptProcessing`/`MicroIntegrity`, `chat.summary_model`, `intake-local`) |
| `20082` | `local-embedding.service` | iGPU `Vulkan0` `embedding` (1024-dim) |
| `20083` | `local-fim.service` | iGPU `Vulkan0` `fim` (Zed FIM) |
| `20090` | `local-stt.service` | CPU `sherpa-onnx` `stt` (`parakeet-tdt-0.6b-v3-int8`) |
| `20095` | `local-tts.service` | CPU `kokoro-onnx` `tts` (DE `df_victoria`, EN `af_heart`) |
| `22080` | `mypai-dagu.service` + `-local` / `-cron` | Dagu `v2.31.1` (`/dagu`, `/dagu/mcp`, gRPC `:50055`), 7 queues (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`), **23 canonical DAGs** (incl. `pricing-check`, `morning-brief`, `evening-review`, `pim-sync-local`, `hitl-smoke`, 8 Work Board stage DAGs) |
| `31337` | `mypai-pulse.service` (`mypai-core.slice`) | LifeOS HTTP guard hooks (`/hooks/*`) & observability server only |
| `20888` | `mypai-signal-cli.service` (`signal.yml`) | Signal JSON-RPC + SSE daemon |
| `8384` / `22000` | `syncthing.service` (`syncthing.yml`) | P2P sync (`~/device/inbox`) |
| `5432` | PostgreSQL 18 (`mypai_gateway`) | Durable Gateway DB (`pgvector` + `pgroonga`; `principal_turn_telemetry`) |

Host helpers (unsandboxed, zero keyring access): `mypai-desktop-bridge` (`desktop-bridge.sock` + `0600` `callback.token` -> `mypai-gateway` only; SNI tray, XDG `GlobalShortcuts`, `Ctrl+Alt+Space` dictation) and `mypai-dbus-secrets-proxy` (`dbus-secrets.sock` -> `mypai-dagu` & `headless-agy` only).

### Auth & Privacy Boundaries (Fail-Closed)

- **Public:** `GET /health`.
- **Bearer (`Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN`):** Standard `/v1/*` routes (`GET /v1/chat/commands`, `GET /v1/pim/summary` non-PII incl. `degraded`/`error_sources`, `GET /v1/biofeedback/summary`).
- **UI Session Cookie + `X-CSRF-Token` + Same-Origin:** `/ui/*` (`POST /ui/sessions/steer`, `POST /ui/board/reorder`, `GET /ui/chat/commands`) and `/dagu/*`. Bearer receives `401`; missing/invalid CSRF or cross-origin receives `403`.
- **Cookie-only strictly read-only live views:** `GET /ui/sessions/live/dagu/{dag_name}/{run_id}`, `GET /ui/sessions/live/rpc/{session_name}` (`read_only: true`, zero mutate controls), `GET /ui/telemetry/turns/{call_id}/requests`, and `GET /ui/telemetry/summary` (returns `cost_usd`, `api_equiv_usd`, `pricing_meta`).
- **Bridge-only (`callback.token`):** Host bridge callbacks (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`); `PRINCIPAL_GATEWAY_TOKEN` rejected (`403`).
- **Kernel mount boundary:** `~/agent-private/lifeos` (`USER/`, `MEMORY/`, `PIM/`, `private_required` `WORK/<id>/`) is mounted ONLY in `local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron` — NEVER in `antigravity-gui`, `headless-agy`, or `mypai-dagu`.

### Unified Slash Commands, WebUI, 4-Mode Routing & Shortcuts

- **Unified Slash Commands (`GET /{v1,ui}/chat/commands`, shared across Signal, `#/chat`, and streaming TTY `bin/principal-chat`):** `/help`, `/status`, `/mode` (`/dnd`), `/new`, `/close`, `/abort` (`/stop`), `/queue`, `/approvals`, `/ok` (`/approve`), `/no` (`/deny`), `/board`, `/ps`, `/steer`, `/run` (`/workflow`, `/workflows`), `/system` (`HIGH-RISK` approval-gated).
- **WebUI (`http://127.0.0.1:22085/ui`):** `#/attention`, `#/sessions` (`Estimated API Price` KPI + `hook:*` Call Tree + `"Steer…"` popover), `#/board` (search/sort/collapse/inline quick actions/`↑`/`↓` reorder), `#/chat` (fullscreen focus mode + `/` autocomplete + dockable live trace), `#/pim` (degraded banners & read-only agenda/mail), `#/bio`, and `HostDrawer`.
- **4-Mode Routing (`auto | desktop | mobile | dnd`):** Persisted via `POST /v1/presence/routing` / `POST /ui/presence/routing` and synced live with the native Freedesktop `StatusNotifierItem` (SNI) symbolic tray icon.
- **Left-Hand German QWERTZ Shortcuts:** `Super+Shift+{A,S,W,D,X,Y}` -> `mypai-attention`, `mypai-capture`, `#/board`, `#/chat`, `#/sessions`, `(Bio)-Feedback`; `Ctrl + Alt + Space` -> toggle dictation (`/v1/audio/dictations`).

### Raw HTTP API Reference (On-Demand)

For full `/v1/*` and `/ui/*` curl recipes, endpoint inventories, allowlisted restart units, and `local-router` usage/dictation payloads, read [references/http-api.md](references/http-api.md).

### Daily & Workflow CLIs

- **LLM & agent runners:** `llm-call --local|--cloud [--role chat|tiny] [--json-schema ...]`, `omp-call --local|--cloud [--lifeos] [--ephemeral|--workflow|--rpc|--rpc-ui]` (`--cloud --lifeos` hard-rejected), `agy-call [--probe] [--ephemeral|--workflow]` (`stream-json` + `transcript.jsonl` model/token backfill).
- **Media, models, pricing & local PIM:** `local-media {transcribe,dictate,briefing,speak,embed,image,extract,models}`, `python3 -m mypai.pricing check [--fetch] [--report-gateway]`, `local-pim {init-templates,doctor,status,sync [--skip-missing-secrets],snapshot [--sync-error],recap [--no-refresh],cal,mail,contacts}`, `local-download active-models [--dry-run]`.
- **Principal & workflow I/O:** `mypai-gateway`, `principal-{inform,approval,ask} [--from-dagu --step NAME]`, `principal-chat` (streaming SSE TTY client with `readline` `/` completion), `board-stage {authorize,complete,intake,plan,build,verify-deterministic,verify-audit,ship,list-ideas,dedup-ideas}`.
- **Host desktop & ops:** `mypai-attention`, `mypai-capture`, `mypai-feedback`, `mypai-hotkey-setup`, `mypai-ui-open`, `signal-ctl {test,status,logs,accounts,link}`.
- **Interactive `agy` telemetry (`agy-hook`):** `SessionStart` / `PreInvocation` / `Stop` numeric-only `PLANNER_RESPONSE` token counters to `:22085/v1/telemetry/turns` (skips `AGY_EPHEMERAL=1`).

### Consolidated Documentation Map

- `docs/user-guide.md` — Daily user-first guide
- `docs/architecture.md` — System pillars & trust boundaries
- `docs/gateway-and-board.md` — Principal Gateway, Work Board, slash commands & HTTP API
- `docs/mcp-and-tiers.md` — 4-server MCP spine & execution tiers
- `docs/inference.md` — Local inference stack & SSOT `config/pricing.yml`
- `docs/runtime-and-lifeos.md` — `omp` runtime, extensions (`OmpHooksBridge`, `SkillCatalogExtension`, `PrincipalIoExtension`) & LifeOS runbook
- `docs/sandbox-and-topology.md` — `sandbox-ctl` v2, 4 manifests, Dagu 23 DAGs, ports, upgrade flow & Installed-Files SSOT map
- `docs/operations.md` — Cumulative Phases 0–20 E2E battery, PIM activation/`doctor` guide & troubleshooting
- `docs/naming-and-contracts.md` — Authoritative SSOT contract tables

### Skill Placement & Related Skills

- **Skill placement:** Shared harness-neutral skills live in `skills/` (deployed to both `~/.omp/agent/skills/` and `~/.gemini/config/skills/`). Private/local-only skills (`local-pim`, `chat-history-recall`) MUST stay strictly in `omp/agent/skills/`.
- **Related skills:** Load `skill://sandbox-ctl` for `SANDBOX_CAPS`, v2 manifest structure, resource limits, and KeePassXC `kpxc://` secrets.

<critical>
- Prefer the 4 core runtime MCP servers (`principal`, `peers`, `workflow`, `local-tools`) before shell/HTTP.
- Edit repo files as SSOT; deploy via `gateway_system_upgrade` (`PEERS_ROLE=admin`), NEVER manual host commands when Gateway is reachable.
- NEVER pull raw secrets, `MoodProtocol.md`, or bulk `~/agent-private/lifeos` / `PIM/` contents into cloud harnesses or tracked files; delegate local-only work to `session:lifeos-ops` via `peers-mcp`.
</critical>
