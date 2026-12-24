---
name: mypai
description: Authoritative operational guide to manage and use MyPAI across local omp, LifeOS, and cloud Antigravity harnesses — architecture and ports, Principal Gateway ops (/v1/system/upgrade, /v1/attention, /v1/board, zero-LLM Mood Review), MCP spine (principal, peers, workflow, local-tools), daily CLIs, privacy boundaries, and Single-Source-of-Truth deployment. Use when administering MyPAI services, calling gateway or MCP APIs, running MyPAI CLIs, or verifying privacy and deployment rules.
---

# MyPAI Operational Guide (`mypai`)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Single Source of Truth (SSOT):** Edit canonical files in the `mypai` repo (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`, `config/`, `omp/agent/`, `gemini/`, `skills/`, `workflows/dagu/`, `src/`, `bin/`, `web/`). Live `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/bin`, and `~/.local/share/mypai` are derived copies — NEVER hand-edit them as the primary change.
- **Host upgrades & restarts via Gateway:** Request manifest installs and unit restarts through `POST http://127.0.0.1:22085/v1/system/{upgrade,restart}` (`X-MyPAI-Peers-Role: admin`) instead of asking the principal to run manual host commands.
- **Privacy isolation:** NEVER leak `~/agent-private/lifeos`, `PIM/` data, `MoodProtocol.md` text, mood ratings/notes, or KeePassXC secrets into cloud harnesses, prompts, or tracked repo files.
- **Native MCP before shell:** Invoke MCP tools directly by tool name; NEVER shell out to CLI wrappers when a native MCP tool exists.
</critical>

## Architecture & Port Map

All local services bind loopback `127.0.0.1`. For Signal/Desktop links, ALWAYS use `http://127.0.0.1:<port>/...` (Signal Desktop skips `localhost`).

| Port | Service / Unit | Role |
| ---: | :--- | :--- |
| `22085` | `mypai-gateway.service` (`mypai-io.slice`) | Principal Gateway: GNOME/Signal/WebUI I/O, `/ui` SPA (`#/attention`, `#/mood`, `#/chat`, `#/board`, `#/pim`), `/dagu/` proxy, Work Board, Turn Telemetry, named sessions (`principal-chat`, `lifeos-ops`), zero-LLM Mood Review |
| `21080` | `local-router.service` (`local-inference.slice`) | Unified OpenAI-compatible router: chat/vision, embeddings, FIM, STT/TTS, `/v1/audio/dictations`, `/v1/events` SSE, `WS /v1/realtime`, `/ui` |
| `20080` | `local-chat-strata.service` | Resident dGPU MoE (`qwen3.8-flash-next`, `concurrency=1`, S3 sleep `SIGUSR1`) |
| `20081` | `local-tiny.service` | iGPU `Vulkan0` utility/judge (`nanbeige4.3-3b`, `reasoning_budget=0` default, `chat.summary_model`, `intake-local`) |
| `20082` | `local-embedding.service` | iGPU `Vulkan0` `qwen3-embedding` (1024-dim) |
| `20083` | `local-fim.service` | iGPU `Vulkan0` `qwen2.5-coder-fim` (Zed FIM) |
| `20090` | `local-stt.service` | CPU `sherpa-onnx` `parakeet-tdt-0.6b-v3-int8` (`whisper-1`) |
| `20095` | `local-tts.service` | CPU `kokoro-onnx` (`kokoro`: DE `df_victoria`, EN `af_heart`) |
| `22080` | `mypai-dagu.service` + `-local` / `-cron` | Dagu `v2.31.1` (`/dagu`, `/dagu/mcp`, gRPC `:50055`), 7 queues (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`), 23 DAGs (incl. `hitl-smoke` + 8 Work Board stage DAGs) |
| `31337` | `mypai-pulse.service` (`mypai-core.slice`) | LifeOS hooks & observability HTTP server only (all cron clocks run in Dagu) |
| `20888` | `mypai-signal-cli.service` (`signal.yml`) | Pure Signal JSON-RPC + SSE daemon |
| `8384` / `22000` | `syncthing.service` (`syncthing.yml`) | P2P sync (`~/device/inbox` watched by Gateway) |
| `5432` | PostgreSQL 18 (`mypai_gateway`) | Durable Gateway DB (`pgvector` + `pgroonga`) |

Host helpers (unsandboxed, zero keyring access): `mypai-desktop-bridge` (`desktop-bridge.sock` + `0600` `callback.token` → `mypai-gateway` only) and `mypai-dbus-secrets-proxy` (`dbus-secrets.sock` → `mypai-dagu` & `headless-agy` only).

## Principal Gateway Operations (`http://127.0.0.1:22085`)

### Auth Boundaries (Fail-Closed)

- **Public:** `GET /health`.
- **Bearer (`Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN`):** Standard `/v1/*` and `/internal/board/*` routes.
- **UI Session Cookie + `X-CSRF-Token` + Same-Origin:** `/ui/*` and `/dagu/*` (Bearer receives `401`).
- **Bridge-only (`callback.token`):** Host bridge callbacks (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) and ALL data-bearing `/v1/mood*` routes (`PRINCIPAL_GATEWAY_TOKEN` receives `403`).

### System Upgrade & Restart (Preferred Deployment Path)

When repo changes require host install or unit restart, call Gateway directly (requires `X-MyPAI-Peers-Role: admin`; triggers host preflight + SHA-256 `preflight_digest` + mandatory `HIGH-RISK` principal approval → detached `scriptcopy` → `sandbox-ctl install` → restart):

```bash
# Deploy manifest/code changes and restart affected units
curl -sf -X POST http://127.0.0.1:22085/v1/system/upgrade \
  -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  -H "X-MyPAI-Peers-Role: admin" \
  -H "Content-Type: application/json" \
  -d '{"target":"mypai"}'
# Valid targets: mypai | signal | syncthing | local-inference | all

# Restart an allowlisted unit or target
curl -sf -X POST http://127.0.0.1:22085/v1/system/restart \
  -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  -H "X-MyPAI-Peers-Role: admin" \
  -H "Content-Type: application/json" \
  -d '{"unit":"mypai-gateway.service"}'
```

Allowlisted restart units: `mypai.target`, `mypai-{io,core,workflows}.target`, `mypai-{gateway,pulse,dagu,dagu-local,dagu-cron,desktop-bridge,dbus-secrets-proxy,signal-cli}.service`, `syncthing.service`, `local-inference.target`, `local-{router,chat-strata,tiny,embedding,fim,stt,tts,rerank,image}.service`.

### Key Inspection, Board & Telemetry Endpoints

- `GET /v1/overview`: Control-plane snapshot (daemons, presence, non-PII `pim` & `mood: {enabled, active_count, active_kinds}`, `active_runs`, `oneoffs`, `board`, `host.mobile_devices`).
- `GET /v1/attention`: Unified Attention Queue (`approvals`, `asks`, Work-Board gates, unread `normal`/`urgent` informs).
- `GET /v1/devices` & `POST /v1/devices/{id}/action` (`admin|coordinator`: `ping|ring|share_url|share_text|share_file|media_pause`): GSConnect mobile telemetry and Quick Actions.
- `GET /v1/mypai`, `GET /v1/proc`, `GET /v1/inference-host`: Host systemd units, slice cgroup trees, and pure-`sysfs` GPU VRAM/temp/S3 status.
- `GET/POST /v1/board/*`: Work Board lifecycle orchestrated by `BoardDispatcher` + `BoardService` (`cards`, `summary`, `reorder`, `promote`, `approve-plan`, `ship`, `request-changes`, `replan`, `park`, `resume`, `merge`, `plan`, `artifacts`, `run`, `evidence`, `events`, `validity-calibration`).
- `GET/POST /v1/telemetry/turns`: Turn telemetry (`CL-<uuidv7>`).
- `GET/POST /v1/sessions/{name}/{start,stop,send,abort,turns}`: Gateway named sessions (`principal-chat`, `lifeos-ops`) with async non-wedging `TN-<uuidv7>` turns (`202 Accepted` on timeout without aborting).

### Zero-LLM Hybrid Mood Review

- **Surfaces:** Signal `/mood [evening|morning|status|note|done|cancel|<shorthand>]` (self-cleaning single-poll wizard; never hijacks normal unquoted chat), WebUI `http://127.0.0.1:22085/ui#/mood`, native host GTK4 `mypai-attention --mood [evening|morning]`.
- **Scale & commit:** Signed ratings strictly in `{-3, -2, -1, 1, 2, 3}` (`0` rejected `422`); drafts live in Postgres (`MR-<uuidv7>`, 12h TTL, concurrent Morning & Evening allowed) and commit atomically via `State.ts` on submit only.
- **Trigger endpoint (non-PII):** `POST /v1/mood/reviews/trigger` (Bearer or `callback.token`, used by 07:30 `morning-review.yaml` and 22:00 `evening-review.yaml`) returns strictly non-PII `{ok, id, kind, status, journal_day, created, signal_sent}`.
- **Strict privacy boundary:** Data-bearing `/v1/mood` and `/v1/mood/reviews*` require host `callback.token` (`403` to `PRINCIPAL_GATEWAY_TOKEN`); `/ui/mood*` requires UI cookie. Cloud agents NEVER read `MoodProtocol.md`, ratings, notes, or `mood-md`.

## MCP Spine (4 Stdio Servers)

| Key | Binary | Tools | Key Rules |
| :--- | :--- | :--- | :--- |
| `principal` | `principal-mcp` | `principal_inform`, `principal_request_approval`, `principal_list_approvals`, `principal_ask_question`, `principal_react`, `principal_gateway_health`, `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan`, `gateway_system_upgrade`, `gateway_system_restart` | 15 tools. Use `principal_react` SPARSELY (triggers Signal notification sound). Prefer `mode: "async"` on questions when non-blocking. `gateway_system_*` requires `PEERS_ROLE=admin`. |
| `peers` | `peers-mcp` | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | 7 live-peer tools (`pid:*` + `session:*` only; monotonic `PEERS_ROLE` ladder: `limited < peer < coordinator < admin`). Delegate private local LifeOS/PIM tasks to `session:lifeos-ops` (keeps `session:principal-chat` clean). `send_peer` returns `TN-` `turn_id` (`202` on active timeout; retrieve via `read_inbox`). |
| `workflow` | `workflow-mcp` | `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` | 4 tools. Enforces `PEERS_ROLE` (`limited`: read/watch; `peer`: + non-admin named DAGs; `coordinator`/`admin`: + `inline_spec`/`dagu_change`; `add_worker`/`upgrade`: `admin`) and cloud privacy guard (blocks `lifeos=true`, local workers/queues, and private paths from cloud harnesses; disabled when `AGY_EPHEMERAL=1`). ALWAYS pass `mode: "preview"` before applying `dagu_change`. Use `dagu_watch` instead of polling `dagu_read`. Dagu REST uses numeric `status=1` for running. |
| `local-tools` | `local-tools-mcp` | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | 6 tools. `:21080` media + local `xberg` PDF/Office/archive/OCR extraction. ONLY MCP server allowed for ephemeral/workflow workers (`--only-mcp=local-tools`; `AGY_EPHEMERAL=1` fails fast on the other three). |

## Daily & Workflow CLIs

- **LLM & agent runners:**
  - `llm-call --local|--cloud [--role chat|fast|tiny] [--json-schema ...] [--image ...]` — stateless single-turn (`--local` calls `:21080` directly, zero `omp` startup; `--json-schema` is canonical for structured-JSON verdicts).
  - `omp-call --local|--cloud [--lifeos] [--ephemeral|--workflow|--rpc|--rpc-ui]` — `--cloud --lifeos` is hard-rejected; `--only-mcp=` (empty) loads ALL MCPs, so use `--only-mcp=local-tools` or `--no-tools`.
  - `agy-call [--probe] [--probe-timeout SEC] [--ephemeral|--workflow]` — `--probe` runs a fast liveness check without invoking an agent turn; sets `AGY_EPHEMERAL=1` and `--disable-slash-commands`; ALWAYS place options BEFORE `-p "<prompt>"`.
- **Media, models & local PIM:**
  - `local-media {transcribe,dictate,briefing,speak,embed,image,extract,models}` — CLI counterpart to `local-tools-mcp`.
  - `local-pim {status,snapshot,cal,mail,contacts,sync,recap}` — strictly read-only local PIM CLI (`recap` emits deterministic 0-LLM recaps).
  - `local-download active-models [--dry-run]` — SSOT fetcher for active models from `local-inference.yml`.
- **Principal & workflow I/O:**
  - `mypai-gateway --config ~/.config/mypai/gateway.yml` — unified Principal Gateway service binary.
  - `principal-{inform,approval,ask} [--from-dagu --step NAME]` — unified I/O CLIs (`--from-dagu` attaches Dagu provenance, idempotency keys, and `dagu://` callbacks).
  - `principal-chat [--once "..." | --history N]` — terminal REPL.
  - `principal-mood trigger` — zero-LLM Mood Review trigger (`morning-review` / `evening-review`).
  - `board-stage {authorize,complete,intake,plan,build,verify-deterministic,verify-audit,ship,list-ideas}` (Work Board stage CLI).
- **Host desktop & ops utilities:**
  - `mypai-attention [--mood [evening|morning]]` — native GTK4 Quick-Attention Queue & Mood form.
  - `mypai-capture [--out <path> | --upload]` — host-only interactive GNOME Portal screenshot (exits `3` inside sandboxes).
  - `mypai-ui-open` — opens `:22085/ui` via 30s single-use desktop ticket.
  - `signal-ctl {test,status,logs,accounts,link}` — Signal daemon helper.
- **Interactive `agy` telemetry:** `agy-telemetry-hook` (`gemini/config/hooks.json` `Stop` hook) sums numeric `PLANNER_RESPONSE` token counters from local `transcript.jsonl` and upserts `CL-<conversation_id>` to `:22085/v1/telemetry/turns` (zero prompt/text reads; skips `AGY_EPHEMERAL=1`; fail-silent).

## Privacy Boundaries & Related Skills

- **Kernel mount boundary:** `~/agent-private/lifeos` (`USER/`, `MEMORY/`, `PIM/`, `private_required` `WORK/<id>/`) is mounted ONLY in `local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron` — NEVER in `antigravity-gui`, `headless-agy`, or `mypai-dagu`.
- **Skill placement:** Shared harness-neutral skills live in `skills/` (deployed to both `~/.omp/agent/skills/` and `~/.gemini/config/skills/`). Private/local-only skills (`local-pim`, `chat-history-recall`) MUST stay strictly in `omp/agent/skills/`.
- **Related skills:** Load `skill://sandbox-ctl` for `SANDBOX_CAPS`, v2 manifest structure, resource limits, and KeePassXC `kpxc://` / `?kpxc://` secrets.

<critical>
- Edit repo files as SSOT; deploy via `POST /v1/system/upgrade` (`X-MyPAI-Peers-Role: admin`), NEVER manual host commands when Gateway is reachable.
- NEVER pull raw secrets, `MoodProtocol.md`, mood ratings/notes, or bulk `~/agent-private/lifeos` / `PIM/` contents into cloud harnesses or tracked files.
- Delegate private local LifeOS/PIM tasks from cloud to `session:lifeos-ops` via `peers-mcp`; keep human `session:principal-chat` clean.
</critical>
