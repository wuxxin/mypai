---
name: mypai
description: Authoritative MCP-first operational guide to manage and use MyPAI across local omp, LifeOS, and cloud Antigravity harnesses — unified role-gated mypai MCP server (bin/mypai-mcp, 35 tools), 6 role-bound Gateway tokens (MYPAI_GATEWAY_TOKEN), tool-first recipes, architecture and ports, Unified Chat, Signal receipts/reactions/xxx stop, mypai-dropdown GNOME 51 Quake console, slash commands, 25 Dagu DAGs, 2-year weekly rollups, 4-mode routing, SNI tray, 9 German QWERTZ shortcuts, daily CLIs, cost profiler, privacy boundaries, and SSOT deployment. Use when administering MyPAI services, invoking MyPAI MCP tools or CLIs, or verifying privacy and deployment rules.
---

# MyPAI Operational Guide (`mypai` — Milestone 21)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Native MCP before shell:** Invoke MCP tools directly by tool name via the single unified `mypai` MCP server (`bin/mypai-mcp`); NEVER shell out to CLI wrappers or raw `curl` when a native MCP tool exists.
- **Single Source of Truth (SSOT):** Edit canonical files in the `mypai` repo (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`, `config/`, `omp/agent/`, `gemini/`, `skills/`, `workflows/dagu/`, `src/`, `bin/`, `web/`). Live `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/bin`, and `~/.local/share/mypai` are derived copies — NEVER hand-edit them as the primary change.
- **Host upgrades & restarts via Gateway MCP:** Use `gateway_system_upgrade` / `gateway_system_restart` (requires `token:admin` via `MYPAI_GATEWAY_TOKEN`) instead of asking the principal to run manual host commands.
- **Privacy isolation:** NEVER leak `~/agent-private/lifeos`, `USER/`, `MEMORY/`, `PIM/` data, `MoodProtocol.md` text, or KeePassXC secrets into cloud harnesses, prompts, or tracked repo files.
</critical>

## 1. Unified Role-Gated MCP Server (`mypai` / `bin/mypai-mcp` — 35 Tools)

MyPAI exposes **one unified stdio MCP server** (`mypai`, binary `bin/mypai-mcp`), configured identically in `omp/agent/mcp.json` and `gemini/config/mcp_config.json`. On startup it queries `GET /v1/mcp/capabilities` with the caller's role-bound `MYPAI_GATEWAY_TOKEN` (zero client-supplied role headers trusted) and registers only the tool families authorized for that verified token (`token:admin`: **35**, `token:coordinator`: **33**, `token:peer`: **27**, `token:dagu-internal`: **20**, `token:limited` / `AGY_EPHEMERAL=1` / `token:desktop-bridge`: **9**). Prefer these tools for every operational action; fall back to raw HTTP only when no MCP tool covers the call (see [references/http-api.md](references/http-api.md)).

| Tool Family | Count | Tools | Key Rules & Role Gating |
| :--- | :---: | :--- | :--- |
| Human I/O | 6 | `principal_inform`, `principal_ask_question`, `principal_gateway_health`, `principal_request_approval`, `principal_list_approvals`, `principal_react` | Minimal 3 (`inform`, `ask_question`, `gateway_health`) open to all tokens; extended 3 (`request_approval`, `list_approvals`, `react`) require `peer`+ / `dagu-internal`. Use `principal_react` SPARSELY (Signal sound). `metadata` & `action_hash` supported on ask/approval. |
| Work Board | 7 | `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan` | Requires `peer`+ / `dagu-internal`. `Literal` enums on `board_list.status` and `board_action.action`. Non-private/hybrid writes pass through `WorkRedact` (PII/secret/private-path redaction). |
| Live Peers Mesh | 7 | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | Live peers (`pid:*` + `session:{principal-chat,lifeos-ops,agy-ops}`) via Gateway-owned `daemon.sock` hub. Read/send (`peers_policy`, `list_peers`, `send_peer`, `read_inbox`) require `peer`+; lifecycle (`start_peer`, `abort_peer`, `stop_peer`) require `coordinator` / `admin`. Delegate private LifeOS/PIM work to `session:lifeos-ops`. |
| Dagu Workflows | 4 | `dagu_read`, `dagu_watch`, `dagu_execute`, `dagu_change` | Gateway-fronted `/v1/workflows/*`. Read/watch/execute require `peer`+; `dagu_change` requires `coordinator` / `admin`. Fail-closed cloud privacy guard blocks `lifeos=true`, local workers/queues, and private paths from cloud callers. `dagu_read(target="runs")` forbids top-level `name` and rejects `perPage`. Stripped when `AGY_EPHEMERAL=1`. ALWAYS preview `dagu_change` first (`mode: "preview"`). |
| Local Media & Documents | 6 | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | Available to all tokens (incl. `limited` / `--only-mcp=mypai` + `AGY_EPHEMERAL=1`). `:21080` logical aliases (`stt`, `tts`, `embedding`, `image`) + local `xberg` extraction (strictly allowlisted shared/cache paths). |
| Desktop Audio & MPRIS | 2 | `desktop_play_sound`, `desktop_mpris` | Requires `coordinator` / `admin`. Bridged over `desktop-bridge.sock` (keeps `mypai-gateway` `audio: false` and `dbus: false`). `desktop_mpris` supports `play_pause | play | pause | next | previous | status | rescan`. |
| Privileged Profiles | 1 | `privileged_run` | Requires `peer`+ / `dagu-internal`. Pre-declared capability profiles (`git-push`, `gh-pr-merge`, `web-task`) only — rejects `kpxc://` args; triggers host preflight, canonical SHA-256 TOCTOU digest, `HIGH-RISK` `cc_both` approval, and transient `sandbox-ctl run --secret` worker. |
| Host System Ops | 2 | `gateway_system_upgrade`, `gateway_system_restart` | Strictly `token:admin`. `Literal` target allowlists; triggers host preflight + SHA-256 `preflight_digest` + `HIGH-RISK` principal approval. |

### Tool-First Recipes

- **Work Board (`board_*`):**
  - Inspect & triage: `board_list(status=...)`, `board_get(card_id="WK-...")`, `board_plan(card_id="WK-...")`.
  - Create & refine: `board_create(title=..., description=...)`, `board_update(card_id=..., ...)`, `board_merge(source_id=..., target_id=...)`.
  - Exact `board_create` contract & gotchas:
    - Required: `title` (`1..240` chars) and `description` (`1..20000` chars) — NEVER pass `summary=` (invalid, rejected with `422`).
    - `privacy_scope`: `private_required | non_private`, **defaults to `private_required`** — explicitly pass `privacy_scope="non_private"` for cloud lanes (`WorkRedact` scrubs PII/secrets/private paths on non-private/hybrid writes).
    - `risk_level`: strictly `low | high` (default `low`) — **no `medium` or `normal`** (contrast with `principal_request_approval`, whose `risk` enum is `normal | high`).
    - `status`: `ideas | backlog` (default `ideas`); `source`: `principal | lifeos` (default `principal`); `priority`: `0..10000` (default `100`).
    - Optional: `stage_routes` (per-stage `{lane, runner}`), `repo_path` (`<= 1024`), `idempotency_key` (`<= 256`), `metadata` (`dict`).
  - Card creation vs. `board-stage`: `board-stage` is strictly for stage transitions and listing — it does **not** create cards. Use MCP `board_create` first, or raw `POST /v1/board/cards` (see [Work Board Quick Reference](references/http-api.md#work-board-quick-reference)).
  - Lifecycle transitions: `board_action(card_id="WK-...", action="promote"|"approve_plan"|"request_changes"|"replan"|"ship"|"park"|"resume"|"privacy_scope", ...)`.
- **Host Upgrades & Restarts (`gateway_system_*`, `token:admin`):**
  - Deploy repo/manifest changes: `gateway_system_upgrade(target="mypai")` (`mypai | signal | syncthing | local-inference | all`). Triggers host preflight + SHA-256 `preflight_digest` + `HIGH-RISK` principal approval -> detached `scriptcopy` -> `sandbox-ctl install` -> restart.
  - Restart an allowlisted unit: `gateway_system_restart(target="mypai-gateway.service")`.
- **Privileged Ephemeral Runs (`privileged_run`):**
  - Run a pre-declared host-secret profile: `privileged_run(profile="git-push"|"gh-pr-merge"|"web-task", args=[...], reason="...", mode="async"|"wait")`. Never pass `kpxc://` URIs in `args`.
- **Desktop Audio & MPRIS (`desktop_*`, `coordinator` / `admin`):**
  - Notification sound: `desktop_play_sound(sound="complete", volume=0.8)` (or allowlisted `file_path`).
  - Media playback control: `desktop_mpris(action="play_pause"|"play"|"pause"|"next"|"previous"|"status"|"rescan", player=...)`.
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
  - Send scoped request: `send_peer(target="session:lifeos-ops", message="...", mode="prompt")` -> if `202` timeout returns `TN-...`, fetch result later via `read_inbox(...)`. Keep `session:principal-chat` reserved for human conversation; cloud non-private ops run on `session:agy-ops`.

---

## 2. Architecture, Ports, UX & Daily CLIs

### Port & Service Map

All local services bind loopback `127.0.0.1`. For Signal/Desktop links, ALWAYS use `http://127.0.0.1:<port>/...` (Signal Desktop skips `localhost`).

| Port | Service / Unit | Role |
| ---: | :--- | :--- |
| `22085` | `mypai-gateway.service` (`mypai-io.slice`) | Principal Gateway: GNOME/Signal/WebUI I/O, 50/50 `/ui` SPA (`BottomDock`, `#/chat` + `ChatRightPane` + `ChatAudioDock` + `?surface=dropdown`, `#/board` + `BoardInspectorPane`, `#/pim` & `#/bio`, `#/sessions` + 2-year ISO-week rollups + `SessionLivePane`, `HostPanel`), unified `slash_commands.py` (`GET /{v1,ui}/chat/commands`), `POST /v1/chat/starters`, `POST /v1/biofeedback/checkin`, `/dagu/*` & `/pulse/*` cookie-only proxies, `GatewayMeshHub`, `SessionStallWatchdog`, Work Board + `WorkRedact`, `OpenLoops`, Turn Telemetry + `config/pricing.yml` |
| `21080` | `local-router.service` (`local-inference.slice`) | OpenAI-compatible router: chat/vision, embeddings, FIM (`429` fast-shed on saturated FIM queue, `504` timeout / `499` disconnect slot release), STT/TTS, `/v1/audio/dictations`, `X-MyPAI-Call-Id` / `X-MyPAI-Parent-Call-Id`, SSOT `config/pricing.yml`, `/v1/usage/{requests,audit,weekly}`, `/v1/events` SSE, `WS /v1/realtime` |
| `20080` | `local-chat-strata.service` | Resident dGPU MoE (`chat`, Strata `v0.2.44`, `concurrency=1`, S3 sleep `SIGUSR1` `CLEAR_CACHE`) |
| `20081` | `local-tiny.service` | iGPU `Vulkan0` `tiny` (`reasoning_budget=0`, lightweight hooks, `chat.summary_model`, `intake-local`, `board-dedup-triage`) |
| `20082` | `local-embedding.service` | iGPU `Vulkan0` `embedding` (1024-dim) |
| `20083` | `local-fim.service` | iGPU `Vulkan0` `fim` (Zed FIM `"subtle"` mode) |
| `20090` | `local-stt.service` | CPU `sherpa-onnx` `stt` (`parakeet-tdt-0.6b-v3-int8`) |
| `20095` | `local-tts.service` | CPU `kokoro-onnx` `tts` (DE `df_victoria`, EN `af_heart`) |
| `22080` | `mypai-dagu.service` + `-local` / `-cron` | Dagu `v2.32.1` (`/dagu`, `/dagu/mcp`, gRPC `:50055`), 7 queues (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`), **25 canonical DAGs** (incl. `pricing-check`, `morning-brief`, `evening-review`, `pim-sync-local`, `hitl-smoke`, `hillclimb-local`, `board-dedup-triage`, 8 Work Board stage DAGs) |
| `31337` | `mypai-pulse.service` (`mypai-core.slice`) | LifeOS HTTP guard hooks (`/hooks/*`) & observability server (fronted behind cookie-only Gateway `/pulse/*`) |
| `20888` | `mypai-signal-cli.service` (`signal.yml`) | Signal JSON-RPC + SSE daemon (`libsignal-client 0.109.2`) |
| `8384` / `22000` | `syncthing.service` (`syncthing.yml`) | P2P sync (`~/device/inbox`) |
| `5432` | PostgreSQL 18 (`mypai_gateway`) | Durable Gateway DB (`pgvector` + `pgroonga`; `principal_role_tokens`, `principal_chat_turns`, `principal_turn_telemetry`, `principal_weekly_{telemetry,activity}_rollups`) |

Host helpers (unsandboxed, scoped KeePassXC tokens only): `mypai-desktop-bridge` (`desktop-bridge.sock` -> `mypai-gateway`, `token:desktop-bridge` via `MYPAI_GATEWAY_TOKEN`; XDG `GlobalShortcuts`, `Ctrl + Alt + Space` dictation, `Super+Shift+E` voice note, MPRIS/sound bridge, LED/badge/tok/s & reclaimable host-metrics state on `org.mypai.DesktopBridge`, privileged ephemeral runner via `sandbox-ctl run --secret`), `mypai-dropdown` (`mypai-dropdown.service`, `org.mypai.Dropdown`, persistent GTK4 + ephemeral `WebKitGTK 6.0` GNOME 51 Half/Full Quake Console using `token:desktop-bridge` -> `/v1/ui/tickets` + unified GNOME Shell 51 extension `mypai@mypai` replacing SNI tray and `mypai-dropdown@mypai`), and `mypai-dbus-secrets-proxy` (`dbus-secrets.sock` -> `mypai-dagu`, `mypai-agy-ops` & `headless-agy` only).

### Auth & Privacy Boundaries (Fail-Closed, 6 Role-Bound Tokens)

- **Public:** `GET /health`.
- **6 Role-Bound Gateway Tokens (`Authorization: Bearer $MYPAI_GATEWAY_TOKEN`):** `mypai-gateway` verifies constant-time SHA-256 digests against `principal_role_tokens` seeded from 6 distinct KeePassXC tokens:
  - `token:admin` (`MYPAI_TOKEN_ADMIN`) — `antigravity-gui`, admin `local-lifeos` (35 MCP tools, `/v1/system/*`).
  - `token:coordinator` (`MYPAI_TOKEN_COORDINATOR`) — `session:principal-chat` (33 MCP tools, local-only, peer manage + workflow mutate + desktop audio/MPRIS).
  - `token:peer` (`MYPAI_TOKEN_PEER`) — `session:lifeos-ops`, `session:agy-ops`, standard workers (27 MCP tools).
  - `token:limited` (`MYPAI_TOKEN_LIMITED`) — `AGY_EPHEMERAL=1`, `omp-call --ephemeral` (9 MCP tools: minimal inform/ask/health + media).
  - `token:dagu-internal` (`MYPAI_TOKEN_DAGU_INTERNAL`) — `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron` (20 MCP tools + `/internal/*`).
  - `token:desktop-bridge` (`MYPAI_TOKEN_DESKTOP_BRIDGE`) — host `mypai-desktop-bridge` & `mypai-dropdown` (sole `principal_verified=True` Bearer token; host-only callbacks `/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`; all other role tokens receive `403`).
- **UI Session Cookie + `X-CSRF-Token` + Same-Origin:** `/ui/*` (`POST /ui/sessions/{steer,abort}`, `POST /ui/board/reorder`, `POST /ui/host/media`, `GET/POST /ui/chat/settings`, `POST /ui/biofeedback/checkin`, `GET /ui/chat/commands`), `/dagu/*` (Principal backhatch), and `/pulse/*` (HTTP/WS/SSE proxy with server-side `X-Pulse-Token`). Bearer receives `401`; missing/invalid CSRF or cross-origin receives `403`.
- **Cookie-only strictly read-only live & rollup views:** `GET /ui/sessions/live/dagu/{dag_name}/{run_id}`, `GET /ui/sessions/live/rpc/{session_name}` (`read_only: true`, zero mutate controls), `GET /ui/telemetry/turns/{call_id}/requests`, `GET /ui/telemetry/weekly?weeks=1..104` (2-year `Mo–So` ISO-week rollups), and `GET /ui/telemetry/summary` (`cost_usd`, `api_equiv_usd`, `pricing_meta`).
- **Kernel mount boundary:** `~/agent-private/lifeos` (`USER/`, `MEMORY/`, `PIM/`, `private_required` `WORK/<id>/`) is mounted ONLY in `local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron` — NEVER in `antigravity-gui`, `headless-agy`, or `mypai-dagu`. Zero `DAGU_AUTH_BASIC_*` in agent sandboxes.

### Unified Slash Commands, Signal Companion, WebUI 50/50, 4-Mode Routing & Shortcuts

- **Unified Slash Commands (`GET /{v1,ui}/chat/commands`, shared across Signal and WebUI `#/chat` / `mypai-dropdown`):**
  - Milestone 21 parity additions: `/update` (alias `/status`, concise digest of waiting approvals/gates/questions/unread notices), `/approve` (0-arg interactive stepper through waiting `AP-` & Board gates, or direct ID; alias `/ok`), `/askme` (step through waiting `AK-` questions one-by-one), `/wish <note>` (file `FB-` UI wish), `/bio` (trigger on-demand `(Bio)-Feedback` A2UI check-in), `/friction [on|off]` (toggle session Friction & Issue capture into Work Board `ideas`).
  - Core commands: `/help`, `/mode` (`/dnd`), `/new`, `/close`, `/abort` (`/stop`), `/queue`, `/approvals`, `/no` (`/deny`), `/board`, `/ps`, `/steer`, `/run` (`/workflow`, `/workflows`), `/system` (`HIGH-RISK` approval-gated).
- **Signal Companion (0-LLM deterministic UX):**
  - `✓✓` read receipts silently set `read_at`, auto-cancel unread-timeout escalations, and publish SSE `chat_read_receipt`.
  - Actionable reactions on any message: `👍` approve/ship (+ `✅` ack), `👎` 1-line note prompt, `🔍` attach plan/`diff.png`+`diff.html`, `⏸️` park, `⏭️` skip, `❓` elaborate, `📌` save to `ideas`, `👀` silent mark-read, `1️⃣`–`4️⃣` single-select, `↩️` 2m edit.
  - Swipe-reply parsers (`1,2,4 <note>` multi-select, `adjust:` revision), Priority-0 `xxx` / `/stop` instant queue-purge stop, and native typing indicator + single editable `⏳ Working…` long-turn banner.
- **Whole-WebUI 50/50 (`http://127.0.0.1:22085/ui`) & `mypai-dropdown` Quake Console:**
  - `BottomDock` replaces top chrome; `⤢ Fullscreen` (`Alt+F`) + Half-Screen (`Alt+S`) across every route; `HostPanel` (Right-50%: Presence with 7 live signals + inline MPRIS controls via `POST /ui/host/media`, Inference, Procs, Devices, System, theme switcher, `/dagu/` & `/pulse/` links).
  - `#/chat` (default landing route; `#/attention` redirects to `#/chat?pane=inbox`): folded `action_resolution`/`inform_ack`/`starter` timeline pills, Command Deck `/` autocomplete, inline `ChatAudioDock` (`Alt+E`), Right-50% `ChatRightPane` (`Inbox|Media|Decisions`).
  - `#/board` (`BoardInspectorPane` 5-tab inspector, search/sort/collapse/quick-actions/`↑`/`↓` reorder, opaque `sandbox="allow-scripts"` `diff.html`), `#/pim` & `#/bio` (Upper passive / Lower interactive + degraded banners), `#/sessions` (formal `SessionLifecycleState` + `SessionStallWatchdog`, `SessionLivePane` server-gated Steer/Abort, `Estimated API Price` KPI + 2-year 104-week `WeeklyRollupsPanel`).
- **4-Mode Routing (`auto | desktop | mobile | dnd`):** Persisted via `POST /v1/presence/routing` / `POST /ui/presence/routing` and synced live with the unified `mypai@mypai` GNOME Shell 51 top-bar cluster (`org.mypai.DesktopBridge`).
- **9 Left-Hand German QWERTZ Global Shortcuts (`mypai-hotkey-setup`):**
  - `Super+Shift+Y` -> Toggle GNOME Quake Unified Chat (`mypai-dropdown --toggle`)
  - `Super+Shift+A` -> Open Quake Dropdown on Approvals/Inbox (`mypai-dropdown --show inbox`)
  - `Super+Shift+D` -> Open/focus full-browser Unified Chat (`#/chat`)
  - `Super+Shift+W` -> Open Work Board (`#/board`)
  - `Super+Shift+S` -> Interactive Screen Capture (`mypai-capture`)
  - `Super+Shift+X` -> Open Sessions & Telemetry (`#/sessions`)
  - `Ctrl + Alt + Space` -> Voice Mode 1: Dictate, Clean & Paste (`/v1/audio/dictations`)
  - `Super+Shift+E` -> Voice Mode 2: Inbound Voice Note (auto-pops Quake on `chat`)
  - `Super+Shift+C` -> Voice Mode 3: Live Voice Chat / Coaching (Quake Audio Dock)

### Raw HTTP API Reference (On-Demand)

For full `/v1/*` and `/ui/*` curl recipes, endpoint inventories, allowlisted restart units, and `local-router` usage/dictation payloads, read [references/http-api.md](references/http-api.md).

### Daily & Workflow CLIs

- **LLM & agent runners (aligned flags `--ephemeral`, `--workflow`, `--probe`/`--probe-timeout`, `-m`/`--model`, `--json-schema`, `--quiet`, `--max-tokens`):** `llm-call --local|--cloud [--role chat|tiny] [--json-schema ...]`, `omp-call --local|--cloud [--lifeos] [--ephemeral|--workflow|--rpc|--rpc-ui]` (`--cloud --lifeos` hard-rejected; `--ephemeral` passes `--only-mcp=mypai` + `AGY_EPHEMERAL=1`), `agy-call [--probe] [--ephemeral|--workflow]` (`stream-json` + `transcript.jsonl` backfill + unified `CL-` `MYPAI_CALL_ID`/`MYPAI_PARENT_CALL_ID`).
- **Media, models, pricing, benchmarking & local PIM:** `local-media {transcribe,dictate,briefing,speak,embed,image,extract,models}`, `python3 -m mypai.pricing check [--fetch] [--report-gateway]`, `python3 tools/benchmarks/bench_pipeline_cost.py [--dry-run|--mock-fixture] [--json-out ...] [--markdown-out ...]`, `local-pim {init-templates,doctor,status,sync [--skip-missing-secrets],snapshot [--sync-error],recap [--no-refresh],cal,mail,contacts}`, `local-download active-models [--dry-run]`.
- **Principal, MCP & workflow I/O:** `mypai-gateway`, `mypai-mcp`, `principal-{inform,approval,ask} [--from-dagu --step NAME]`, `board-stage {authorize,complete,intake,plan,build,verify-deterministic,verify-audit,ship,list-ideas,dedup-ideas}` (stage transitions/listing only — does **not** create cards; use MCP `board_create` or `POST /v1/board/cards`; `verify-audit` enforces measured-keep + `STOP_REASONS`: `plateau|target|budget|abort|reviewed`).
- **Host desktop & ops:** `mypai-dropdown [--toggle|--show|--hide|--open-route <hash>]`, `mypai-capture`, `mypai-feedback`, `mypai-hotkey-setup`, `mypai-ui-open`, `signal-ctl {test,status,logs,accounts,link}`.
- **Interactive `agy` telemetry (`agy-hook`):** `SessionStart` / `PreInvocation` / `Stop` numeric-only `PLANNER_RESPONSE` token counters to `:22085/v1/telemetry/turns` (skips `AGY_EPHEMERAL=1`).

### Consolidated Documentation Map

- `docs/user-guide.md` — Daily user-first guide
- `docs/architecture.md` — System pillars & trust boundaries
- `docs/gateway-and-board.md` — Principal Gateway, Work Board, slash commands & HTTP API
- `docs/mcp-and-tiers.md` — Unified `mypai` MCP server (35 tools) & execution tiers
- `docs/inference.md` — Local inference stack & SSOT `config/pricing.yml`
- `docs/runtime-and-lifeos.md` — `omp` runtime, extensions (`OmpHooksBridge`, `SkillCatalogExtension`, `PrincipalIoExtension`), `TranscriptSource.ts`/`Inference.ts` & LifeOS runbook
- `docs/sandbox-and-topology.md` — `sandbox-ctl` v2, 4 manifests, Dagu 25 DAGs, ports, upgrade flow & Installed-Files SSOT map
- `docs/operations.md` — Cumulative E2E battery, PIM activation/`doctor` guide & troubleshooting
- `docs/naming-and-contracts.md` — Authoritative SSOT contract tables

### Skill Placement & Related Skills

- **Skill placement:** Shared harness-neutral skills live in `skills/` (deployed to both `~/.omp/agent/skills/` and `~/.gemini/config/skills/`). Private/local-only skills (`local-pim`, `chat-history-recall`) MUST stay strictly in `omp/agent/skills/`.
- **Related skills:** Load `skill://sandbox-ctl` for `SANDBOX_CAPS`, v2 manifest structure, `sandbox-ctl run --secret` privileged ephemeral runner, `sandbox-ctl secret add/get --generate`, resource limits, and KeePassXC `kpxc://` secrets.

<critical>
- Prefer the single unified role-gated `mypai` MCP server (`bin/mypai-mcp`, 35 tools) before shell/HTTP.
- Edit repo files as SSOT; deploy via `gateway_system_upgrade` (`token:admin`), NEVER manual host commands when Gateway is reachable.
- NEVER pull raw secrets, `MoodProtocol.md`, or bulk `~/agent-private/lifeos` / `PIM/` contents into cloud harnesses or tracked files; delegate local-only work to `session:lifeos-ops` via `send_peer`.
</critical>
