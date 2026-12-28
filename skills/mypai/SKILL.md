---
name: mypai
description: Authoritative MCP-first operational guide to manage and use MyPAI across local omp, LifeOS, and cloud Antigravity harnesses — unified role-gated mypai MCP server (bin/mypai-mcp), 6 role-bound Gateway tokens (MYPAI_GATEWAY_TOKEN), tool-first recipes, architecture and ports, Unified Chat & mypai-dropdown Quake console, slash commands, #/sessions pricing & steering, #/board quick-actions, 4-mode routing, SNI tray, Ctrl+Alt+Space dictation, daily CLIs, PIM doctor/degraded UX, privacy boundaries, and SSOT deployment. Use when administering MyPAI services, invoking MyPAI MCP tools or CLIs, or verifying privacy and deployment rules.
---

# MyPAI Operational Guide (`mypai`)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Native MCP before shell:** Invoke MCP tools directly by tool name via the single unified `mypai` MCP server (`bin/mypai-mcp`); NEVER shell out to CLI wrappers or raw `curl` when a native MCP tool exists.
- **Single Source of Truth (SSOT):** Edit canonical files in the `mypai` repo (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`, `config/`, `omp/agent/`, `gemini/`, `skills/`, `workflows/dagu/`, `src/`, `bin/`, `web/`). Live `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/bin`, and `~/.local/share/mypai` are derived copies — NEVER hand-edit them as the primary change.
- **Host upgrades & restarts via Gateway MCP:** Use `gateway_system_upgrade` / `gateway_system_restart` (requires `token:admin` via `MYPAI_GATEWAY_TOKEN`) instead of asking the principal to run manual host commands.
- **Privacy isolation:** NEVER leak `~/agent-private/lifeos`, `USER/`, `MEMORY/`, `PIM/` data, `MoodProtocol.md` text, or KeePassXC secrets into cloud harnesses, prompts, or tracked repo files.
</critical>

## 1. Unified Role-Gated MCP Server (`mypai` / `bin/mypai-mcp`)

MyPAI exposes **one unified stdio MCP server** (`mypai`, binary `bin/mypai-mcp`), configured identically in `omp/agent/mcp.json` and `gemini/config/mcp_config.json`. On startup it queries `GET /v1/mcp/capabilities` with the caller's role-bound `MYPAI_GATEWAY_TOKEN` and registers only the tool families authorized for that verified token (zero client-supplied role headers trusted). Prefer these tools for every operational action; fall back to raw HTTP only when no MCP tool covers the call (see [references/http-api.md](references/http-api.md)).

| Tool Family | Tools | Key Rules & Role Gating |
| :--- | :--- | :--- |
| Human I/O, Work Board & Admin Host Ops | `principal_inform`, `principal_request_approval`, `principal_list_approvals`, `principal_ask_question`, `principal_react`, `principal_gateway_health`, `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan`, `gateway_system_upgrade`, `gateway_system_restart` | `metadata` & `action_hash` supported on ask/approval; `Literal` enums on `board_list.status`, `board_action.action`, and `gateway_system_*.target`; `ToolError` on invalid `principal_inform`. Use `principal_react` SPARSELY (Signal sound). `gateway_system_*` requires `token:admin`. |
| Live Peers Mesh | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | Live peers (`pid:*` + `session:*`) only; `list_peers` deduplicates gateway-managed `session:*` child `omp` rows; `send_peer` defaults to `mode="prompt"`. Delegate private LifeOS/PIM work to `session:lifeos-ops` (keeps `session:principal-chat` clean). Lifecycle mutations (`start_peer`, `abort_peer`, `stop_peer`) require `token:admin` or `token:coordinator`. |
| Dagu Workflows | `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` | Server-side role & cloud privacy guard blocks `lifeos=true`, local workers/queues, and private paths from cloud callers. `dagu_read(target="runs")` forbids top-level `name` and rejects `perPage`. Canonical spec field: `spec` / `inline_spec`. Stripped automatically when `AGY_EPHEMERAL=1`. ALWAYS preview `dagu_change` first (`mode: "preview"`). |
| Local Media & Documents | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | `:21080` media aliases (`stt`, `tts`, `embedding`, `image`) + local `xberg` extraction (strictly allowlisted shared/cache paths). Numeric/Literal schema constraints on `speak_text`, `generate_image`, `extract_document`. Ephemeral/workflow workers run `--only-mcp=mypai` with `AGY_EPHEMERAL=1`, retaining strictly the minimal ephemeral tool surface. |

### Tool-First Recipes

- **Work Board (`board_*`):**
  - Inspect & triage: `board_list(status=...)`, `board_get(card_id="WK-...")`, `board_plan(card_id="WK-...")`.
  - Create & refine: `board_create(title=..., summary=...)`, `board_update(card_id=..., ...)`, `board_merge(source_id=..., target_id=...)`.
  - Lifecycle transitions: `board_action(card_id="WK-...", action="promote"|"approve_plan"|"request_changes"|"replan"|"ship"|"park"|"resume"|"privacy_scope", ...)`.
- **Host Upgrades & Restarts (`gateway_system_*`, `token:admin`):**
  - Deploy repo/manifest changes: `gateway_system_upgrade(target="mypai")` (`mypai | signal | syncthing | local-inference | all`). Triggers host preflight + SHA-256 `preflight_digest` + `HIGH-RISK` principal approval -> detached `scriptcopy` -> `sandbox-ctl install` -> restart.
  - Restart an allowlisted unit: `gateway_system_restart(target="mypai-gateway.service")`.
- **Human I/O (`principal_*`):**
  - Health probe: `principal_gateway_health()`.
  - Inform / Ask / Approve: `principal_inform(...)`, `principal_ask_question(..., mode="async")`, `principal_request_approval(...)`, `principal_list_approvals(status="pending")`.
- **Dagu Workflows (`dagu_*`):**
  - Inspect DAGs or runs: `dagu_read(target="dags")` or `dagu_read(target="runs")` (do NOT pass `name` or `perPage` on `target="runs"`).
  - Modify safely: `dagu_change(type="upsert_dag", mode="preview", name="...", spec="...")` -> inspect diff -> re-run with `mode: "apply"`.
  - Run & await: `dagu_execute(action="start", name="<dag>", wait=false)` -> `dagu_watch(target="run", name="<dag>", dagRunId="<id>", waitTimeoutSeconds=60)`.
- **Local Media & Documents:**
  - Discover models: `list_media_models()`.
  - Audio / embeddings / image / docs: `transcribe_audio(...)`, `speak_text(...)`, `embed_text(...)`, `generate_image(...)`, `extract_document(...)`.
- **Private LifeOS/PIM Delegation (`session:lifeos-ops`):**
  - Discover live peers: `list_peers()`.
  - Send scoped request: `send_peer(target="session:lifeos-ops", message="...", mode="prompt")` -> if `202` timeout returns `TN-...`, fetch result later via `read_inbox(...)`. Keep `session:principal-chat` reserved for human conversation.

---

## 2. Architecture, Ports, UX & Daily CLIs

### Port & Service Map

All local services bind loopback `127.0.0.1`. For Signal/Desktop links, ALWAYS use `http://127.0.0.1:<port>/...` (Signal Desktop skips `localhost`).

| Port | Service / Unit | Role |
| ---: | :--- | :--- |
| `22085` | `mypai-gateway.service` (`mypai-io.slice`) | Principal Gateway: GNOME/Signal/WebUI I/O, `/ui` SPA (Unified `#/chat` + Inbox + `?surface=dropdown`, `#/board` search/quick-actions/reorder, `#/pim` degraded banners & `#/bio` tab, `#/sessions` with `Estimated API Price`, weekly rollups & `"Steer…"`), unified `slash_commands.py` (`GET /{v1,ui}/chat/commands`), `/dagu/` & `/pulse/` cookie-only reverse proxies, `HostPanel`, Work Board, Turn Telemetry + `config/pricing.yml` |
| `21080` | `local-router.service` (`local-inference.slice`) | OpenAI-compatible router: chat/vision, embeddings, FIM, STT/TTS, `/v1/audio/dictations`, `X-MyPAI-Call-Id` / `X-MyPAI-Parent-Call-Id`, SSOT `config/pricing.yml`, `/v1/usage/{requests,audit}`, `/v1/events` SSE, `WS /v1/realtime` |
| `20080` | `local-chat-strata.service` | Resident dGPU MoE (`chat`, Strata `v0.2.36.1`, `concurrency=1`, S3 sleep `SIGUSR1`) |
| `20081` | `local-tiny.service` | iGPU `Vulkan0` `tiny` (`reasoning_budget=0`, lightweight hooks `PromptProcessing`/`MicroIntegrity`, `chat.summary_model`, `intake-local`) |
| `20082` | `local-embedding.service` | iGPU `Vulkan0` `embedding` (1024-dim) |
| `20083` | `local-fim.service` | iGPU `Vulkan0` `fim` (Zed FIM) |
| `20090` | `local-stt.service` | CPU `sherpa-onnx` `stt` (`parakeet-tdt-0.6b-v3-int8`) |
| `20095` | `local-tts.service` | CPU `kokoro-onnx` `tts` (DE `df_victoria`, EN `af_heart`) |
| `22080` | `mypai-dagu.service` + `-local` / `-cron` | Dagu `v2.31.1` (`/dagu`, `/dagu/mcp`, gRPC `:50055`), 7 queues (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`), **23 canonical DAGs** (incl. `pricing-check`, `morning-brief`, `evening-review`, `pim-sync-local`, `hitl-smoke`, `hillclimb-local`, 8 Work Board stage DAGs) |
| `31337` | `mypai-pulse.service` (`mypai-core.slice`) | LifeOS HTTP guard hooks (`/hooks/*`) & observability server (fronted behind Gateway `/pulse/*`) |
| `20888` | `mypai-signal-cli.service` (`signal.yml`) | Signal JSON-RPC + SSE daemon |
| `8384` / `22000` | `syncthing.service` (`syncthing.yml`) | P2P sync (`~/device/inbox`) |
| `5432` | PostgreSQL 18 (`mypai_gateway`) | Durable Gateway DB (`pgvector` + `pgroonga`; `principal_turn_telemetry`) |

Host helpers (unsandboxed, scoped KeePassXC tokens only): `mypai-desktop-bridge` (`desktop-bridge.sock` -> `mypai-gateway`, `token:desktop-bridge` via `MYPAI_GATEWAY_TOKEN`; SNI tray, XDG `GlobalShortcuts`, `Ctrl+Alt+Space` dictation, privileged ephemeral runner via `sandbox-ctl run --secret`), `mypai-dropdown` (preloaded GNOME Quake Dropdown WebView for Unified Chat using `token:desktop-bridge` + `mypai-dropdown@mypai` GNOME Shell extension), and `mypai-dbus-secrets-proxy` (`dbus-secrets.sock` -> `mypai-dagu` & `headless-agy` only).

### Auth & Privacy Boundaries (Fail-Closed, 6 Role-Bound Tokens)

- **Public:** `GET /health`.
- **6 Role-Bound Gateway Tokens (`Authorization: Bearer $MYPAI_GATEWAY_TOKEN`):** `mypai-gateway` verifies constant-time SHA-256 hashes against its 6 distinct KeePassXC tokens (`MYPAI_TOKEN_ADMIN`, `MYPAI_TOKEN_COORDINATOR`, `MYPAI_TOKEN_PEER`, `MYPAI_TOKEN_LIMITED`, `MYPAI_TOKEN_DAGU_INTERNAL`, `MYPAI_TOKEN_DESKTOP_BRIDGE`). Caller role is derived strictly from the verified token — zero client-supplied role headers are trusted.
- **Host bridge & Quake dropdown (`token:desktop-bridge`, `principal_verified=True`):** Host-only mutation callbacks (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`); all other role tokens are rejected (`403`).
- **UI Session Cookie + `X-CSRF-Token` + Same-Origin:** `/ui/*` (`POST /ui/sessions/{steer,abort}`, `POST /ui/board/reorder`, `POST /ui/host/media`, `POST /ui/chat/settings`, `GET /ui/chat/commands`), `/dagu/*`, and `/pulse/*`. Bearer receives `401`; missing/invalid CSRF or cross-origin receives `403`.
- **Cookie-only strictly read-only live views:** `GET /ui/sessions/live/dagu/{dag_name}/{run_id}`, `GET /ui/sessions/live/rpc/{session_name}` (`read_only: true`, zero mutate controls), `GET /ui/telemetry/turns/{call_id}/requests`, `GET /ui/telemetry/weekly`, and `GET /ui/telemetry/summary` (returns `cost_usd`, `api_equiv_usd`, `pricing_meta`).
- **Kernel mount boundary:** `~/agent-private/lifeos` (`USER/`, `MEMORY/`, `PIM/`, `private_required` `WORK/<id>/`) is mounted ONLY in `local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron` — NEVER in `antigravity-gui`, `headless-agy`, or `mypai-dagu`.

### Unified Slash Commands, WebUI, Quake Console, 4-Mode Routing & Shortcuts

- **Unified Slash Commands (`GET /{v1,ui}/chat/commands`, shared across Signal and WebUI `#/chat` / `mypai-dropdown`):** `/help`, `/status`, `/mode` (`/dnd`), `/new`, `/close`, `/abort` (`/stop`), `/queue`, `/approvals`, `/ok` (`/approve`), `/no` (`/deny`), `/board`, `/ps`, `/steer`, `/run` (`/workflow`, `/workflows`), `/wish`, `/friction`, `/system` (`HIGH-RISK` approval-gated).
- **WebUI (`http://127.0.0.1:22085/ui`) & `mypai-dropdown` Quake Console:** Unified `#/chat` (default view + Inbox pane + Audio Dock + `/` autocomplete; legacy `#/attention` redirects to `#/chat?pane=inbox`), `#/board` (search/sort/collapse/inline quick actions/`↑`/`↓` reorder + opaque `sandbox="allow-scripts"` `diff.html`), `#/pim` (degraded banners, read-only agenda/mail, and `#/bio` → `#/pim?tab=bio`), `#/sessions` (`Estimated API Price` KPI + 52-week rollups + `hook:*` Call Tree + `"Steer…"` popover), and `HostPanel`.
- **4-Mode Routing (`auto | desktop | mobile | dnd`):** Persisted via `POST /v1/presence/routing` / `POST /ui/presence/routing` and synced live with the native Freedesktop `StatusNotifierItem` (SNI) symbolic tray icon.
- **Left-Hand German QWERTZ Shortcuts:** `Super+Shift+{A,S,W,D,X,Y}` -> `mypai-dropdown --toggle` (Quake console), `mypai-capture`, `#/board`, `#/chat`, `#/sessions`, `(Bio)-Feedback`; `Ctrl + Alt + Space` -> toggle dictation (`/v1/audio/dictations`).

### Raw HTTP API Reference (On-Demand)

For full `/v1/*` and `/ui/*` curl recipes, endpoint inventories, allowlisted restart units, and `local-router` usage/dictation payloads, read [references/http-api.md](references/http-api.md).

### Daily & Workflow CLIs

- **LLM & agent runners:** `llm-call --local|--cloud [--role chat|tiny] [--json-schema ...]`, `omp-call --local|--cloud [--lifeos] [--ephemeral|--workflow|--rpc|--rpc-ui]` (`--cloud --lifeos` hard-rejected; `--ephemeral` passes `--only-mcp=mypai` + `AGY_EPHEMERAL=1`), `agy-call [--probe] [--ephemeral|--workflow]` (`stream-json` + `transcript.jsonl` model/token backfill).
- **Media, models, pricing & local PIM:** `local-media {transcribe,dictate,briefing,speak,embed,image,extract,models}`, `python3 -m mypai.pricing check [--fetch] [--report-gateway]`, `local-pim {init-templates,doctor,status,sync [--skip-missing-secrets],snapshot [--sync-error],recap [--no-refresh],cal,mail,contacts}`, `local-download active-models [--dry-run]`.
- **Principal, MCP & workflow I/O:** `mypai-gateway`, `mypai-mcp`, `principal-{inform,approval,ask} [--from-dagu --step NAME]`, `board-stage {authorize,complete,intake,plan,build,verify-deterministic,verify-audit,ship,list-ideas,dedup-ideas}`.
- **Host desktop & ops:** `mypai-dropdown [--toggle|--show|--hide|--open-route <hash>]`, `mypai-capture`, `mypai-feedback`, `mypai-hotkey-setup`, `mypai-ui-open`, `signal-ctl {test,status,logs,accounts,link}`.
- **Interactive `agy` telemetry (`agy-hook`):** `SessionStart` / `PreInvocation` / `Stop` numeric-only `PLANNER_RESPONSE` token counters to `:22085/v1/telemetry/turns` (skips `AGY_EPHEMERAL=1`).

### Consolidated Documentation Map

- `docs/user-guide.md` — Daily user-first guide
- `docs/architecture.md` — System pillars & trust boundaries
- `docs/gateway-and-board.md` — Principal Gateway, Work Board, slash commands & HTTP API
- `docs/mcp-and-tiers.md` — Unified `mypai` MCP server & execution tiers
- `docs/inference.md` — Local inference stack & SSOT `config/pricing.yml`
- `docs/runtime-and-lifeos.md` — `omp` runtime, extensions (`OmpHooksBridge`, `SkillCatalogExtension`, `PrincipalIoExtension`) & LifeOS runbook
- `docs/sandbox-and-topology.md` — `sandbox-ctl` v2, 4 manifests, Dagu 23 DAGs, ports, upgrade flow & Installed-Files SSOT map
- `docs/operations.md` — Cumulative E2E battery, PIM activation/`doctor` guide & troubleshooting
- `docs/naming-and-contracts.md` — Authoritative SSOT contract tables

### Skill Placement & Related Skills

- **Skill placement:** Shared harness-neutral skills live in `skills/` (deployed to both `~/.omp/agent/skills/` and `~/.gemini/config/skills/`). Private/local-only skills (`local-pim`, `chat-history-recall`) MUST stay strictly in `omp/agent/skills/`.
- **Related skills:** Load `skill://sandbox-ctl` for `SANDBOX_CAPS`, v2 manifest structure, `sandbox-ctl run --secret` privileged ephemeral runner, resource limits, and KeePassXC `kpxc://` secrets.

<critical>
- Prefer the single unified role-gated `mypai` MCP server (`bin/mypai-mcp`) before shell/HTTP.
- Edit repo files as SSOT; deploy via `gateway_system_upgrade` (`token:admin`), NEVER manual host commands when Gateway is reachable.
- NEVER pull raw secrets, `MoodProtocol.md`, or bulk `~/agent-private/lifeos` / `PIM/` contents into cloud harnesses or tracked files; delegate local-only work to `session:lifeos-ops` via `send_peer`.
</critical>
