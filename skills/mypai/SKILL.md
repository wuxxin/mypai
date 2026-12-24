---
name: mypai
description: Authoritative MCP-first operational guide to manage and use MyPAI across local omp, LifeOS, and cloud Antigravity harnesses — 4-server MCP spine (principal, peers, workflow, local-tools), tool-first recipes, architecture and ports, #/sessions live views, 4-mode routing, SNI tray, Ctrl+Alt+Space dictation, daily CLIs, privacy boundaries, and Single-Source-of-Truth deployment. Use when administering MyPAI services, invoking MyPAI MCP tools or CLIs, or verifying privacy and deployment rules.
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
| `principal` | `principal-mcp` | 15 | `principal_inform`, `principal_request_approval`, `principal_list_approvals`, `principal_ask_question`, `principal_react`, `principal_gateway_health`, `board_list`, `board_get`, `board_create`, `board_update`, `board_action`, `board_merge`, `board_plan`, `gateway_system_upgrade`, `gateway_system_restart` | Use `principal_react` SPARSELY (triggers Signal sound). Prefer `mode: "async"` on non-blocking questions. `gateway_system_*` requires `PEERS_ROLE=admin`. |
| `peers` | `peers-mcp` | 7 | `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` | Live peers (`pid:*` + `session:*`) only; monotonic `PEERS_ROLE` ladder: `limited < peer < coordinator < admin`. Delegate private LifeOS/PIM work to `session:lifeos-ops` (keeps `session:principal-chat` clean). `send_peer` returns `TN-` `turn_id` (`202` on active timeout → poll `read_inbox`). |
| `workflow` | `workflow-mcp` | 4 | `dagu_read`, `dagu_change`, `dagu_execute`, `dagu_watch` | `PEERS_ROLE` gated (`limited`: read/watch; `peer`: + non-admin named DAGs; `coordinator`/`admin`: + `inline_spec`/`dagu_change`; `add_worker`/`upgrade`: `admin`). Cloud privacy guard blocks `lifeos=true`, local workers/queues, and private paths. Disabled when `AGY_EPHEMERAL=1`. ALWAYS preview `dagu_change` first (`mode: "preview"`). Use `dagu_watch` instead of polling `dagu_read`. |
| `local-tools` | `local-tools-mcp` | 6 | `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document` | `:21080` media aliases (`stt`, `tts`, `embedding`, `image`) + local `xberg` PDF/Office/archive/OCR extraction. ONLY MCP server allowed for ephemeral/workflow workers (`--only-mcp=local-tools`). |

> **Optional dev-only MCP (`figcraft`):** Registered strictly in `gemini/config/mcp_config.json` (Antigravity dev/cloud harness ONLY — NEVER in `omp/agent/mcp.json` or ephemeral workers). Runs `figcraft-cli mcp --headless --when-closed headless` confined via `--automation-read-root` and `--automation-write-root` to `/home/wuxxin/agent-shared/code/mypai`. It is outside the 4 core runtime MyPAI MCP servers.

### Tool-First Recipes

- **Work Board (`principal` → `board_*`):**
  - Inspect & triage: `board_list(column=...)`, `board_get(card_id="WK-...")`, `board_plan(card_id="WK-...")`.
  - Create & refine: `board_create(title=..., summary=...)`, `board_update(card_id=..., ...)`, `board_merge(source_id=..., target_id=...)`.
  - Lifecycle transitions: `board_action(card_id="WK-...", action="promote"|"approve_plan"|"request_changes"|"replan"|"ship"|"park"|"resume"|"privacy_scope", ...)`.
- **Host Upgrades & Restarts (`principal` → `gateway_system_*`, `PEERS_ROLE=admin`):**
  - Deploy repo/manifest changes: `gateway_system_upgrade(target="mypai")` (`mypai | signal | syncthing | local-inference | all`). Triggers host preflight + SHA-256 `preflight_digest` + `HIGH-RISK` principal approval → detached `scriptcopy` → `sandbox-ctl install` → restart.
  - Restart an allowlisted unit: `gateway_system_restart(target="mypai-gateway.service")`.
- **Human I/O (`principal` → `principal_*`):**
  - Health probe: `principal_gateway_health()`.
  - Inform / Ask / Approve: `principal_inform(...)`, `principal_ask_question(..., mode="async")`, `principal_request_approval(...)`, `principal_list_approvals(status="pending")`.
- **Dagu Workflows (`workflow` → `dagu_*`):**
  - Inspect DAGs or runs: `dagu_read(target="dags")` or `dagu_read(target="runs", name="<dag>")`.
  - Modify safely: `dagu_change(type="upsert_dag", mode="preview", name="...", spec="...")` → inspect diff → re-run with `mode: "apply"`.
  - Run & await: `dagu_execute(action="start", name="<dag>", wait=false)` → `dagu_watch(target="run", name="<dag>", dagRunId="<id>", waitTimeoutSeconds=60)`.
- **Local Media & Documents (`local-tools`):**
  - Discover models: `list_media_models()`.
  - Audio / embeddings / image / docs: `transcribe_audio(...)`, `speak_text(...)`, `embed_text(...)`, `generate_image(...)`, `extract_document(...)`.
- **Private LifeOS/PIM Delegation (`peers` → `session:lifeos-ops`):**
  - Discover live peers: `list_peers()`.
  - Send scoped request: `send_peer(target="session:lifeos-ops", message="...")` → if `202` timeout returns `TN-...`, fetch result later via `read_inbox(...)`. Keep `session:principal-chat` reserved for human conversation.

---

## 2. Architecture, Ports, UX & Daily CLIs

### Port & Service Map

All local services bind loopback `127.0.0.1`. For Signal/Desktop links, ALWAYS use `http://127.0.0.1:<port>/...` (Signal Desktop skips `localhost`).

| Port | Service / Unit | Role |
| ---: | :--- | :--- |
| `22085` | `mypai-gateway.service` (`mypai-io.slice`) | Principal Gateway: GNOME/Signal/WebUI I/O, `/ui` SPA (`#/attention` unified inbox, `#/sessions` full-width Sessions & Telemetry, `#/board`, `#/chat`, `#/pim`), `/dagu/` proxy, `HostDrawer`, Work Board, unified Turn Telemetry, named sessions (`principal-chat`, `lifeos-ops`) |
| `21080` | `local-router.service` (`local-inference.slice`) | Unified OpenAI-compatible router: chat/vision, embeddings, FIM, STT/TTS, `/v1/audio/dictations`, `X-MyPAI-Call-Id` linkage, `/v1/usage/{requests,audit}`, `/v1/events` SSE, `WS /v1/realtime`, hierarchical `model → |_ agent` `/ui` |
| `20080` | `local-chat-strata.service` | Resident dGPU MoE (`qwen3.8-flash-next`, `concurrency=1`, S3 sleep `SIGUSR1`) |
| `20081` | `local-tiny.service` | iGPU `Vulkan0` utility/judge (`nanbeige4.3-3b`, `reasoning_budget=0` default, `chat.summary_model`, `intake-local`) |
| `20082` | `local-embedding.service` | iGPU `Vulkan0` `qwen3-embedding` (1024-dim) |
| `20083` | `local-fim.service` | iGPU `Vulkan0` `qwen2.5-coder-fim` (Zed FIM) |
| `20090` | `local-stt.service` | CPU `sherpa-onnx` `parakeet-tdt-0.6b-v3-int8` (`whisper-1`) |
| `20095` | `local-tts.service` | CPU `kokoro-onnx` (`kokoro`: DE `df_victoria`, EN `af_heart`) |
| `22080` | `mypai-dagu.service` + `-local` / `-cron` | Dagu `v2.31.1` (`/dagu`, `/dagu/mcp`, gRPC `:50055`), 7 queues (`cron-local`, `intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`), 21 DAGs (incl. `hitl-smoke` + 8 Work Board stage DAGs) |
| `31337` | `mypai-pulse.service` (`mypai-core.slice`) | LifeOS hooks & observability HTTP server only (all cron clocks run in Dagu) |
| `20888` | `mypai-signal-cli.service` (`signal.yml`) | Pure Signal JSON-RPC + SSE daemon |
| `8384` / `22000` | `syncthing.service` (`syncthing.yml`) | P2P sync (`~/device/inbox` watched by Gateway) |
| `5432` | PostgreSQL 18 (`mypai_gateway`) | Durable Gateway DB (`pgvector` + `pgroonga`; `principal_turn_telemetry` single turn store) |

Host helpers (unsandboxed, zero keyring access): `mypai-desktop-bridge` (`desktop-bridge.sock` + `0600` `callback.token` → `mypai-gateway` only; hosts SNI symbolic tray, XDG `GlobalShortcuts`, and `Ctrl + Alt + Space` dictation) and `mypai-dbus-secrets-proxy` (`dbus-secrets.sock` → `mypai-dagu` & `headless-agy` only).

### Auth & Privacy Boundaries (Fail-Closed)

- **Public:** `GET /health`.
- **Bearer (`Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN`):** Standard `/v1/*` and `/internal/board/*` routes.
- **UI Session Cookie + `X-CSRF-Token` + Same-Origin:** `/ui/*` and `/dagu/*` (Bearer receives `401`).
- **Cookie-only strictly read-only live views:** `GET /ui/sessions/live/dagu/{dag_name}/{run_id}`, `GET /ui/sessions/live/rpc/{session_name}` (SSE `"session_live"`, `redact_trace_preview()` scrubbed, zero mutate/abort controls), and `GET /ui/telemetry/turns/{call_id}/requests`. Bearer tokens receive `401`/`403` — `session:lifeos-ops` live traces NEVER cross `/v1/*`.
- **Bridge-only (`callback.token`):** Host bridge callbacks (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`).
- **Kernel mount boundary:** `~/agent-private/lifeos` (`USER/`, `MEMORY/`, `PIM/`, `private_required` `WORK/<id>/`) is mounted ONLY in `local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron` — NEVER in `antigravity-gui`, `headless-agy`, or `mypai-dagu`.

### WebUI Surfaces, 4-Mode Routing, SNI Tray & Wayland Shortcuts

- **WebUI (`http://127.0.0.1:22085/ui`):**
  - `#/attention` — Unified Principal Inbox (pinned urgent/actionable decisions with grouped correlated informs, `New Information` feed, collapsed bottom Audit & Decision Log drawer).
  - `#/sessions` — Full-width Sessions & Telemetry (active agents, **last 5 finished agents**, aligned Flat/Call-Tree turn table backed by `principal_turn_telemetry`, `local-router` drill-down, cookie-only read-only live viewers).
  - `#/board`, `#/chat` (dockable `Split | Merged` live trace + A2UI widgets), `#/pim`, and slide-over `HostDrawer` (`Inference` compact `Model → Agent` mirror, `Processes`, `Devices`, `System Ops`).
- **4-Mode Routing (`auto | desktop | mobile | dnd`):** Persisted in Gateway state via `POST /v1/presence/routing` and `POST /ui/presence/routing` (`POST /{v1,ui}/presence/dnd` delegates cleanly).
  - `auto`: sticky desktop/messenger presence, AFK/lock & silent hours.
  - `desktop`: force desktop channel (urgent fallback if bridge offline).
  - `mobile`: force Signal even when seated at desktop.
  - `dnd`: suppress normal alerts across both channels (urgent-only rules preserved).
- **Native SNI Symbolic Tray (`mypai-desktop-bridge`):** Freedesktop `org.kde.StatusNotifierItem` + `com.canonical.dbusmenu` monochrome symbolic icon (`idle`, `attention_pending`, `urgent`, `dnd`, `recording`) with radio routing switcher and quick launchers. GNOME notifications omit inference model labels.
- **Left-Hand German QWERTZ Shortcuts (XDG `GlobalShortcuts` + `mypai-hotkey-setup` fallback):**
  - `Left Super + Left Shift + A` → `mypai-attention` (native GTK4 Quick-Attention Queue)
  - `Left Super + Left Shift + S` → `mypai-capture` (interactive portal screenshot)
  - `Left Super + Left Shift + W` → `#/board`
  - `Left Super + Left Shift + D` → `#/chat`
  - `Left Super + Left Shift + X` → `#/sessions`
  - `Ctrl + Alt + Space` → Toggle dictation: pauses playing MPRIS media & mutes PipeWire sink (restored in `finally:`), records `16kHz` WAV in `0700` `$XDG_RUNTIME_DIR/mypai/dictation/` (unlinked in `finally:`), posts to `/v1/audio/dictations`, runs `wl-copy` + XDG `RemoteDesktop` single `Ctrl+V` (clipboard fallback if ungranted).

### Raw HTTP API Reference (On-Demand)

For full `/v1/*` and `/ui/*` curl recipes, endpoint inventories, allowlisted restart units, and `local-router` usage/dictation payloads, read [references/http-api.md](references/http-api.md).

### Daily & Workflow CLIs

- **LLM & agent runners:**
  - `llm-call --local|--cloud [--role chat|fast|tiny] [--json-schema ...] [--image ...]` — stateless single-turn (`--local` calls `:21080` directly, zero `omp` startup).
  - `omp-call --local|--cloud [--lifeos] [--ephemeral|--workflow|--rpc|--rpc-ui]` — `--cloud --lifeos` is hard-rejected; `--only-mcp=` (empty) loads ALL MCPs, so pass `--only-mcp=local-tools` or `--no-tools`.
  - `agy-call [--probe] [--probe-timeout SEC] [--ephemeral|--workflow]` — sets `AGY_EPHEMERAL=1` and `--disable-slash-commands`; place options BEFORE `-p "<prompt>"`.
- **Media, models & local PIM:**
  - `local-media {transcribe,dictate,briefing,speak,embed,image,extract,models}` — CLI counterpart to `local-tools-mcp`.
  - `local-pim {status,snapshot,cal,mail,contacts,sync,recap}` — strictly read-only local PIM CLI (`recap` emits deterministic 0-LLM recaps).
  - `local-download active-models [--dry-run]` — SSOT fetcher for active models from `local-inference.yml`.
- **Principal & workflow I/O:**
  - `mypai-gateway --config ~/.config/mypai/gateway.yml` — Principal Gateway daemon.
  - `principal-{inform,approval,ask} [--from-dagu --step NAME]` — unified I/O CLIs (`--from-dagu` attaches Dagu provenance and `dagu://` callbacks).
  - `principal-chat [--once "..." | --history N]` — terminal REPL.
  - `board-stage {authorize,complete,intake,plan,build,verify-deterministic,verify-audit,ship,list-ideas}` — Work Board stage CLI.
- **Host desktop & ops utilities:**
  - `mypai-attention` — native GTK4/Libadwaita Quick-Attention Queue.
  - `mypai-capture [--out <path> | --upload]` — host-only GNOME Portal screenshot (exits `3` inside sandboxes).
  - `mypai-hotkey-setup` — `gsettings` fallback registrar for the left-hand QWERTZ shortcut map.
  - `mypai-ui-open` — opens `:22085/ui` via 30s single-use desktop ticket.
  - `signal-ctl {test,status,logs,accounts,link}` — Signal daemon helper.
- **Interactive `agy` lifecycle & telemetry:** `agy-hook` (`gemini/config/hooks.json` `SessionStart` / `PreInvocation` / `Stop` hooks) tracks active interactive runs and sums numeric `PLANNER_RESPONSE` token counters from local `transcript.jsonl`, upserting `CL-<conversation_id>` to `:22085/v1/telemetry/turns` (zero prompt/text reads; skips `AGY_EPHEMERAL=1`; fail-silent).

### Skill Placement & Related Skills

- **Skill placement:** Shared harness-neutral skills live in `skills/` (deployed to both `~/.omp/agent/skills/` and `~/.gemini/config/skills/`). Private/local-only skills (`local-pim`, `chat-history-recall`) MUST stay strictly in `omp/agent/skills/`.
- **Related skills:** Load `skill://sandbox-ctl` for `SANDBOX_CAPS`, v2 manifest structure, resource limits, and KeePassXC `kpxc://` / `?kpxc://` secrets.

<critical>
- Prefer the 4 core runtime MCP servers (`principal`, `peers`, `workflow`, `local-tools`) before shell/HTTP; `figcraft` is strictly Antigravity dev-only.
- Edit repo files as SSOT; deploy via `gateway_system_upgrade` (`PEERS_ROLE=admin`), NEVER manual host commands when Gateway is reachable.
- NEVER pull raw secrets, `MoodProtocol.md`, or bulk `~/agent-private/lifeos` / `PIM/` contents into cloud harnesses or tracked files; delegate local-only work to `session:lifeos-ops` via `peers-mcp`.
</critical>
