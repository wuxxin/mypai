# Naming & Contracts SSOT

> **Status:** Authoritative post-Milestone-23 contract table matching merged implementation (`main`). Every subsystem doc links back here as the single source of truth.

This document defines MyPAI's **Plain-English Glossary & Acronym Key**, **Entry Points & Harness Architecture**, canonical systemd units, **26 binaries**, **Polling Exception Register**, single role-gated **`mypai` MCP (47 tools max)**, **8 role-bound tokens**, HTTP `/v1` ↔ `/ui` routes, **20 unified slash commands**, **German ISO QWERTZ + `F1–F5` keymap**, Dagu `v2.32.1` HITL endpoints & **27 DAGs**, entity ID prefixes, logical model-class aliases, environment variables, prompt SSOT paths, pricing SSOT, and unified `DecisionEngine` schemas.

---

## 0. Plain-English Glossary & Acronym Key

| Term / Acronym | Plain-English Meaning in MyPAI |
| :--- | :--- |
| **`HITL` / `workflow_human_gate`** | Human-in-the-loop pause step inside a workflow (`action: human.task` or `approval`), routed through Gateway `HitlBridge` and `DecisionEngine` (`workflow_human_gate` replaced the legacy `dagu_hitl` identifier). |
| **`TOCTOU`** | Time-of-check to time-of-use protection: Gateway hashes `{profile, args, secret_keys}` or preflight manifests into a SHA-256 digest before Principal approval, and host `mypai-desktop-bridge` refuses execution if the digest drifts afterwards. |
| **`SNI`** | StatusNotifierItem (legacy Freedesktop tray protocol); retired in favor of the native zero-PII `mypai@mypai` GNOME Shell 51 top-bar extension. |
| **`SSOT`** | Single Source of Truth — one canonical file/module in the repo per config, prompt, contract, icon, or security guard; live `~/.omp`, `~/.gemini`, `~/.config/`, and `~/.local/` paths are strictly derived copies. |
| **`MPRIS`** | Linux D-Bus media player control interface (`org.mpris.MediaPlayer2.*`), managed by `src/mypai/desktop/mpris_ctl.py` with multi-player selection and allowlisted default player auto-launch. |
| **`UDS`** | Unix Domain Socket (e.g. `0600` `desktop-bridge.sock`, `agy-ops.sock`, `dbus-secrets.sock`, `daemon.sock`) used for local IPC between confined sandboxes without exposing network ports. |
| **`ROI`** | Return on Investment telemetry comparing hook/guard latency and token cost against actual catches/blocks (`GET /{v1,ui}/telemetry/roi`). |
| **`FIM`** | Fill-in-the-Middle inline code completion (Zed editor completions on `local-fim` `:20083`; paused in Milestone 23 to free iGPU VRAM/Vulkan headroom for audio testing). |
| **`DAG`** | Directed Acyclic Graph — a Dagu `v2.32.1` workflow definition under `config/workflows/dags/` (**27 canonical DAGs** across 7 queues). |
| **`VERIFY_STOP_REASONS`** | Bounded exit reasons emitted by measured-keep Work Board verification runs: `plateau \| target \| budget \| abort \| reviewed`. |
| **`principal_verified`** | Cryptographic flag set strictly `true` **only** on `token:desktop-bridge` (enforced by PostgreSQL `CHECK`), proving an approval/ask resolution or ticket mint originated from a verified human Principal host surface. |
| **`Bauchbinde`** | Click-through (`reactive: false`), zero-focus-steal lower-third overlay rendered natively by GNOME Shell 51 `mypai@mypai` for subtle confirmations and periodic local inserts. |
| **`cloud_restricted`** | Cryptographic token flag set `true` on `token:admin-cloud`, `token:peer-cloud`, and `token:limited` (enforced by PostgreSQL `CHECK`), causing `RoleBearerAuthMiddleware` to deny private/PIM/local-only endpoints with HTTP `403`. |

---

## 1. Entry Points & Harness Architecture

MyPAI separates **Principal entry points** (how the human talks to the system from any device or window) from **LLM & harness entry points** (how interactive agents, named sessions, Gateway judges, and Dagu workers invoke models and control-plane tools).

### Principal Entry Points

```mermaid
flowchart LR
    CON["mypai-console (Super+Shift+<)"]
    WEB["Browser WebUI (:22085/ui)"]
    SIG["Signal Companion (:20888)"]
    VOX["Voice & Dictate (6-Channel Audio)"]
    CLI["Terminal CLI (bin/mypai · omp · agy)"]
    GW["mypai-gateway (:22085)"]
    BRG["mypai-desktop-bridge (Bauchbinde · MPRIS+)"]

    CON & WEB & SIG & CLI --> GW
    VOX --> BRG --> GW
    GW <--> BRG
```

- **Console (`mypai-console.service`, `Super+Shift+<`):** Ephemeral `WebKitGTK 6.0` window authenticating via host `token:desktop-bridge` → single-use `/v1/ui/tickets`, sharing the exact OKLCH SPA as the browser (`Chat · Board · PIM · Sessions · Host`, `F1–F5`, `Alt+1..5`). External links open via `mypai-console --open-browser [NEXT_PATH]`.
- **WebUI (`http://127.0.0.1:22085/ui`):** Fullscreen or half-screen browser view authenticated by UI password cookie + `X-CSRF-Token` + Same-Origin checks (sole host for Sign Out and cookie-only `/pulse/*` + `/dagu/*` proxies).
- **Signal Companion (`mypai-signal-cli.service`, `:20888`):** Mobile and away-from-desk zero-wait messaging (`0ms` `✓✓` → `3s` `⏳` → edit-in-place), 1-tap reactions, swipe grammars, 20 `/` commands, and Signal voice notes (Ch. 5).
- **Desktop Voice, Hotkeys & `Bauchbinde` (`mypai@mypai` + `mypai-desktop-bridge`):** Sole owner of the 7 locked German ISO QWERTZ globals (`Ctrl+Alt+Space` dictation Ch. 1, `Super+Shift+E` multi-intent voice note Ch. 2, `Super+Shift+C` live voice dock Ch. 3 seam), screen capture (`Super+Shift+S`), and click-through `Bauchbinde` confirmations.
- **Terminal & Unified CLI (`bin/mypai`):** Single typed control-plane CLI (`mypai {inform,ask,approval,chat,board,workflow,pim,ingest,presence,pricing,lifeos,system}`) plus thin interactive launchers (`omp`, `lifeos`, `agy`).

### LLM & Harness Entry Points

```mermaid
flowchart LR
    INT["Interactive (omp · lifeos · agy · GUI)"]
    DAG["Dagu Workers (27 DAGs · 7 Queues)"]
    SES["Named Sessions (principal-chat · lifeos-ops · agy-ops)"]
    GLR["GatewayLlmRunner (Judges · Audio · Memory)"]
    MCP["bin/mypai-mcp (8 Tokens · 47 Tools)"]
    GW["mypai-gateway (:22085)"]
    RTR["local-router (:21080)"]

    INT & SES --> MCP --> GW
    DAG --> MCP
    GW --> SES & GLR
    INT & SES & DAG & GLR --> RTR
```

- **Interactive harnesses (`omp`, `lifeos`, `agy`, `antigravity-gui`):** `lifeos` runs local `omp` inside `profiles.local-lifeos` (`token:admin`, Private Tier mounted); `antigravity-gui` runs kernel-isolated cloud with `token:admin-cloud` (zero private mounts, 36 MCP tools).
- **Named sessions (`config/gateway.yml`):** `session:principal-chat` (`token:coordinator`, local `omp --mode rpc`, 45 MCP tools), `session:lifeos-ops` (`token:peer`, local LifeOS airlock, 38 MCP tools), and `session:agy-ops` (`token:peer-cloud`, isolated non-private `mypai-agy-ops.service`, 27 MCP tools).
- **Gateway internal runner (`GatewayLlmRunner`):** Routes every Gateway-originated LLM call (`review-judge`, `policy-judge`, `board:verify-applicable`, `AudioIntentRouter`, `chat_memory`, ingest classifiers) through one wrapper over `RouterClient`, appearing as the first-class **`mypai-gateway`** entity in `#/sessions` Roster with RAM-only scrubbed traces in `LiveCallRegistry`.
- **Dagu workflow runners (`omp-call`, `agy-call`, `llm-call`):** Local workers (`mypai-dagu-local`, `mypai-dagu-cron`) execute `lifeos=true` DAGs with zero `PIM_*` secrets; cloud workers (`mypai-dagu`) execute non-private steps with `token:dagu-internal` / `token:peer-cloud` and push throttled live traces to `POST /v1/telemetry/turns/{call_id}/live`.

---

## 2. Systemd Units & 1:1 Binary Entrypoints

| Service Unit | Binary (`bin/*`) | Purpose |
| :--- | :--- | :--- |
| `mypai-gateway.service` | `bin/mypai-gateway` | Unified Principal Gateway, `RoleBearerAuthMiddleware` (8 tokens + `ROUTE_POLICIES`), **sole PIM secret vault** (`ImapBackend`/`CalDavBackend`/`CardDavBackend`), `LiveCallRegistry` + `GatewayLlmRunner`, `InstantDropWatcher`, `AudioIntentRouter`, `GatewayMeshHub`, `/ui/preferences`, `/pulse/*` & `/dagu/*` proxies, Work Board, `DecisionEngine`, `HitlBridge`, `SessionStallWatchdog`, WebUI host |
| `mypai-agy-ops.service` | `bin/mypai-agy-ops` | Isolated non-private cloud `session:agy-ops` daemon under `mypai-core.{slice,target}` (zero `mounts.private`, `dbus-secrets.sock`, `token:peer-cloud`, pre-bound `0600` UDS `agy-ops.sock`) |
| `mypai-desktop-bridge.service` | `bin/mypai-desktop-bridge` | Host GNOME control plane, pre-bound `0600` UDS (`/v1/indicator`, `/v1/host-metrics`, `/v1/preferences`, `/v1/banner`, `/v1/media/players`), `org.mypai.DesktopBridge` paired with `mypai@mypai` (click-through `Bauchbinde`, sole 7-hotkey SSOT, sole `phone_call_active` SSOT), shared `audio_capture.py` for dictation (`dictation.py`) & voice notes (`voice_note.py`), MPRIS+ (`mpris_ctl.py`), privileged ephemeral worker broker (`system_ops.py`) |
| `mypai-console.service` | `bin/mypai-console` | Persistent host GTK4 + ephemeral `WebKitGTK 6.0` GNOME 51 Half/Full Console (`org.mypai.Console`, `--open-browser [NEXT_PATH]`, `token:desktop-bridge` → `/v1/ui/tickets`, `0600` `console-prefs.json` `DOCUMENT_START` prefs, ticket-minting external links + auto-hide) |
| `mypai-dbus-secrets-proxy.service` | `bin/mypai-dbus-secrets-proxy` | Filtered D-Bus secrets proxy (`org.freedesktop.Secret.*`) |
| `mypai-dagu.service` | `dagu` | Durable workflow server (`v2.32.1`, held before `v3.0`) and `/dagu/mcp` backend |
| `mypai-dagu-local.service` | `dagu` | Local-queue worker (`intake-local`, `exec-local`, `lifeos=true`, **zero `PIM_*` secrets**) |
| `mypai-dagu-cron.service` | `dagu` | Cron & serial-ship worker (`cron-local`, `ship-serial`, `lifeos=true`, **zero `PIM_*` secrets**) |
| `mypai-pulse.service` | `pulse` | LifeOS HTTP guard hooks (`/hooks/*`) and observability server (`:31337`, proxied at `:22085/pulse/*`) |
| `mypai-signal-cli.service` | `signal-cli` | Signal JSON-RPC + SSE daemon (`:20888`, `libsignal-client 0.109.2`) |
| `local-router.service` | `bin/local-router` | Loopback OpenAI-compatible router, ASGI `http.disconnect`, systemd D-Bus watcher, `local-tiny` `16k` overflow escalation to `chat` (`X-MyPAI-Fallback-From: tiny`), benign `499` separation, dirty-flag debounced save (`30s`), SQLite retention (`30d`/`90d`), SSOT `pricing.yml`, 2-year weekly rollups |

See [Sandbox & Host Topology](sandbox-and-topology.md) for layering, ports, and the [Installed-Files Single Source of Truth Map](sandbox-and-topology.md#installed-files-single-source-of-truth-map).

### Consolidated Daily & Adapter CLIs (26 Binaries)

- **Single Control-Plane CLI & MCP:** `bin/mypai` (`inform`, `ask`, `approval`, `chat {starter,turns}`, `board {summary,authorize,complete,intake,plan,build,verify-deterministic,verify-audit,ship,list-ideas,dedup-ideas,verify-all}`, `workflow wake`, `pim {status,sync,mail,cal,contacts}`, `ingest {scan,status,baseline,youtube,github-stars,consolidate-learning}`, `presence routing`, `pricing check`, `lifeos {harvest,prune}`, `system {health,upgrade,restart}` — zero raw HTTP calls in Dagu workflows), `bin/mypai-mcp`
- **LLM, Media & Diff Helpers:** `bin/llm-call`, `bin/omp-call`, `bin/agy-call`, `bin/agy-hook` (`SessionStart` / `PreInvocation` / `Stop`), `bin/local-media` (`models --quiet`, STT/TTS/embed/image/`xberg`), `bin/render-diff-html`
- **Desktop, Sandbox & Inference Helpers:** `bin/sandbox-ctl` (`run --secret` transient privileged workers), `bin/mypai-agy-ops`, `bin/mypai-console` (`--open-browser`), `bin/mypai-capture`, `bin/signal-ctl`, `bin/local-router`, `bin/strata-launcher`, `bin/strata-sleep-hook`, `bin/local-stt`, `bin/local-tts`, `bin/local-download`
- **Thin Interactive Wrappers & External Adapters:** `bin/omp`, `bin/lifeos`, `bin/agy`, `bin/codex-shim`
- **Retired in Milestone 23 (12 binaries deleted):** `bin/principal-{inform,ask,approval}`, `bin/board-stage`, `bin/lifeos-{signal-harvest,state-prune}`, `bin/local-pim` → replaced by `bin/mypai`; `bin/sherpa-stt-ctl` → `bin/local-stt`; `bin/kokoro-ctl` → `bin/local-tts`; `bin/mypai-feedback` → Work Board `ideas` (`WK-*`); `bin/mypai-hotkey-setup` → `mypai@mypai` sole 7-hotkey SSOT; `bin/mypai-ui-open` → `mypai-console --open-browser`. Also deleted: `src/mypai/desktop/{shortcuts,hotkey_setup,dialog}.py`, `src/mypai/feedback_queue.py`, `src/mypai/gateway/channels/syncthing.py`, and `mypai-control-plane.desktop`.

### Polling Exception Register (Zero-Polling Policy)

No new steady-state `while True` / `asyncio.sleep` / `setInterval` polling loop may be introduced without matching one of these **4 documented, bounded exception classes**:

| Class | Scope & Examples | Bound / Auto-Pause Rule |
| :--- | :--- | :--- |
| **1. Wall-clock rituals & retention crons** | `morning-brief`, `evening-review`, `weekly-review`, `monthly-review`, `personal-signal-ingest` (`15 */2 * * *`), nightly `lifeos-{memory-consolidation,state-log-pruning,proposal-gc,security-hygiene,cost-aggregation}`, `assay-evals`, `pricing-check`, `board-dedup-triage`, hourly/nightly Gateway & `local-router` SQLite TTL retention | Scheduled strictly on calendar/cron boundaries via Dagu `cron-local`/`exec-local` or bounded DB TTL pruners |
| **2. External protocols lacking push** | `pim-sync-local` (`30m`), Signal typing keepalive (`10s` strictly while turn active), SSE `: keepalive` (`25s`), WebUI `ClockStore` (`30s`, auto-paused when tab hidden), transient KeePassXC boot unlock wait (`120s` cap), settle-down `InstantDropWatcher` debounce (`3–5s` burst timer strictly after `watchfiles` event) | Bounded timeout, active-only, or hidden-tab auto-paused |
| **3. Startup-only crash-safety nets** | Boot sweep of dead-PID `mypai-rpc-turns/*`, `.tts-tmp`/`*.tmp`, orphaned attachment files, `agy-hook/*.json > 24h`, orphaned chat summaries, `initial_scan: "baseline_only"` ledger pass | Executes once at startup only; zero steady-state loop |
| **4. Active-only kernel sysfs/proc metrics** | `myinfo` top-bar strip (`/proc/meminfo`, `/proc/spl/kstat/zfs/arcstats`, `/sys/class/drm/...`) and `Host` pane metrics (`myinfo-refresh-seconds`, default `2s`) | Runs strictly while `show-myinfo` is enabled or `Host` pane is open; auto-paused on screen lock |

*(Retired in Milestone 23: `pulse.ts` legacy `1h` memory and `5m` CloudPager polling timers.)*

---

## 3. Single Role-Gated `mypai` MCP (`bin/mypai-mcp`) & 8 Role-Bound Tokens

Both `omp/agent/mcp.json` and `gemini/config/mcp_config.json` register exactly **one** runtime MCP server: **`mypai`** (`bin/mypai-mcp` → `src/mypai/mcp/unified.py`). Gateway is the single SSOT for tool authorization via `GET /v1/mcp/capabilities` (`compute_mcp_tool_surface(role, ephemeral)` in `src/mypai/gateway/role_auth.py`), exposing up to **47 tools** across **8 cryptographically role-bound tokens**:

| Token Identity | `cloud_restricted` | Tool Count | Exposed Tool Categories & Scope |
| :--- | :---: | :---: | :--- |
| **`token:admin`** | `false` | **47** | **Human I/O (6):** `principal_inform`, `principal_ask_question`, `principal_request_approval`, `principal_list_approvals`, `principal_react`, `principal_gateway_health` · **Work Board (7):** `board_{list,get,create,update,action,merge,plan}` · **Local PIM (11):** `pim_{summary,sync,mail_list,mail_read,mail_draft,mail_move,mail_flag,cal_list,cal_upsert,contacts_list,contacts_upsert}` · **Peers (7):** `peers_policy`, `list_peers`, `send_peer`, `read_inbox`, `start_peer`, `abort_peer`, `stop_peer` · **Workflows (4):** `dagu_{read,watch,execute,change}` · **Media & Desktop (9):** `list_media_models`, `transcribe_audio`, `speak_text`, `embed_text`, `generate_image`, `extract_document`, `desktop_play_sound`, `desktop_mpris` (incl. `players \| select_player \| launch_default`), `desktop_banner` · **Privileged & System (3):** `privileged_run`, `gateway_system_upgrade`, `gateway_system_restart` |
| **`token:coordinator`** | `false` | **45** | All `admin` tools **except** `gateway_system_upgrade` and `gateway_system_restart` (`session:principal-chat`) |
| **`token:peer`** | `false` | **38** | Human I/O (6) + Board (7) + Local PIM (11) + Read/Message Peers (4) + Non-mutating Workflows (3) + Local Media (6) + `privileged_run` (`session:lifeos-ops`, local workers) |
| **`token:admin-cloud`** | **`true`** | **36** | All `admin` tools **except** the 11 local-only `pim_*` tools (`antigravity-gui`; server-side `ROUTE_POLICIES` also blocks `/v1/pim/*`, `/v1/chat/*`, `/v1/voice-notes`, `/v1/biofeedback/{checkin,log}`, presence mutations, private sessions/attachments/plans/cards, `personal-*` DAGs, and `hotrun-omp-real-home`) |
| **`token:dagu-internal`** | `false` | **31** | Internal `/internal/board/*`, `/internal/workflows/hitl/wake`, `/internal/board/wake`, `POST /internal/privileged/run` (`mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`) |
| **`token:peer-cloud`** | **`true`** | **27** | All `peer` tools **except** the 11 local-only `pim_*` tools (`session:agy-ops`, `headless-agy`, cloud Dagu workers) |
| **`token:desktop-bridge`** | `false` | **9** | Sole Bearer token with **`principal_verified=True`**: mints `/v1/ui/tickets`, resolves approvals/asks, posts desktop/mobile presence, executes approved host ops |
| **`token:limited`** / **`ephemeral`** | **`true`** | **9** | Minimal non-private surface: `principal_inform`, `principal_ask_question`, `principal_gateway_health`, plus 6 local media tools (`AGY_EPHEMERAL=1`, `omp-call --ephemeral`) |

> **PostgreSQL invariants (`019_phase23_m0.sql`):** `cloud_restricted = (token_id IN ('token:admin-cloud', 'token:peer-cloud', 'token:limited'))` and `principal_verified = (token_id = 'token:desktop-bridge')`.

See [Unified MCP & Execution Tiers](mcp-and-tiers.md) for full calling tiers and invariants.

---

## 4. Canonical HTTP Routes & `/v1` ↔ `/ui` Parity

- **Unified MCP Control Plane & `ROUTE_POLICIES` (`/v1/*` role-gated Bearer):**

  - `GET /v1/mcp/capabilities` — server-computed role/ephemeral tool surface SSOT
  - `GET /v1/peers`, `POST /v1/peers/{send,start,abort,stop}`, `GET /v1/peers/{policy,inbox}` — Gateway-owned `daemon.sock` mesh (`GatewayMeshHub`)
  - `POST /v1/workflows/{read,change,execute,watch}` — Gateway-fronted Dagu proxy with server-side role & fail-closed cloud privacy guard (also blocks `personal-*` DAGs and `mypai pim`/`mypai lifeos` for cloud callers)
  - `GET /v1/media/models`, `POST /v1/media/{stt,tts,embedding,image,extract-document,desktop-sound,desktop-banner,mpris}` — Gateway-mediated local media & desktop bridge audio/MPRIS+/`Bauchbinde`
  - `POST /v1/privileged/run` & `POST /internal/privileged/run` — Pre-declared capability profiles (`src/mypai/privileged_profiles.py`: `git-push`, `gh-pr-merge`, `web-task`, **`hotrun-omp-real-home`**), SHA-256 TOCTOU digest & `HIGH-RISK` approval (`hotrun-omp-real-home` blocked for cloud-restricted callers)
  - `POST /v1/system/{upgrade,restart}` — `token:admin` / `token:admin-cloud` + preflight + SHA-256 TOCTOU digest + `HIGH-RISK` approval

- **Gateway Sole PIM Vault (`/v1/pim/*` — local-only, `403` for `cloud_restricted`):**

  - `GET /v1/pim/{summary,status,mail,mail/{message_id},calendar,contacts}`
  - `POST /v1/pim/{sync,mail/drafts,mail/{message_id}/move,mail/{message_id}/flag,calendar/events,contacts}`
  - UI-cookie-only reads: `GET /ui/pim`, `GET /ui/pim/summary` (`401` on Bearer)

- **Single-Origin Cookie-Only Proxies (`401` on Bearer, `403` cross-origin):**

  - `ANY /pulse/{path:path}` — HTTP + WS + SSE reverse proxy to `127.0.0.1:31337` injecting `X-Pulse-Token`, forcing `Host: 127.0.0.1:31337`, stripping forwarding headers, rewriting Next.js `basePath: "/pulse"`
  - `ANY /dagu/{path:path}` — Principal-only Dagu debug backhatch to `127.0.0.1:22080/dagu/*` injecting Basic Auth server-side with `Location` header confinement

- **Unified Preferences Facade & Retired Route:**

  - **`GET/PATCH /ui/preferences`** — UI cookie + CSRF + Same-Origin; aggregates Gateway DB prefs (`friction_capture_enabled`, etc.) + host `DesktopBridgeClient` prefs (`theme`, `font_scale` max `140`, `focus_halo`, `console_mode`, `half_console_position`, `show_myinfo`, `bauchbinde_*`). Host bridge is authoritative on read for host-owned keys; emits `preferences` SSE updates. *(Retired in Milestone 23: `GET/POST /ui/chat/settings` and `color_scheme` alias.)*

- **Host Bridge (`mypai-desktop-bridge` UDS endpoints):**

  - Added in Milestone 23: `GET/PATCH /v1/preferences`, `POST /v1/banner`, `GET /v1/media/players` (alongside `/v1/indicator`, `/v1/host-metrics`, `/v1/media/{control,status,sound}`, `/v1/capture`, `/v1/devices`, `/v1/privileged/run`, `/v1/system/*`).
  - GNOME D-Bus: `org.mypai.Shell.{ShowBanner,HideBanner}` and `org.mypai.DesktopBridge.{ShowBanner,BannerTriggered}`.

- **Unified Chat, Starters & 20 Slash Commands (`src/mypai/gateway/slash_commands.py`):**

  - `GET /{v1,ui}/chat/commands`, `GET/POST /{v1,ui}/chat/turns` (`source_channel` in `webui | console | signal`; `kind` in `chat | slash_command | starter | action_resolution | inform_ack | media_inbound`), `POST /v1/chat/starters` (`2h` continuity; `/v1/chat/*` denied `403` to `cloud_restricted` callers).
  - **20 canonical slash commands:** `/help`, `/status` (`/update`), `/wish` (now files `WK-*` Work Board `ideas` cards), `/hotkeys [filter]` (`/keys`), `/bio`, `/mode` (`/dnd`), `/new`, `/close`, `/abort` (`/stop`), `/queue`, `/friction`, `/approvals`, `/ok` (`/approve`), `/no` (`/deny`), `/askme`, `/board`, `/ps`, `/steer`, `/run` (`/workflow`, `/workflows`), `/system`.

- **Zero-Polling Internal Wake Routes (`/internal/*`, `token:dagu-internal` / `token:desktop-bridge`):**

  - `POST /internal/workflows/hitl/wake` — wakes `HitlBridge` on Dagu `handler_on` & `hitl-smoke` events (`mypai workflow wake`).
  - `POST /internal/board/wake` — wakes `BoardDispatcher` on all 8 Work Board stage DAG callbacks (`mypai workflow wake`).

- **Unified Live Visibility, Sessions, Steer, Abort & Host Media (Cookie-Only, `401` on Bearer):**

  - `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` (structured `active_calls[]` + Call-Tree + router requests alongside scrubbed step stdout/stderr)
  - `GET /ui/sessions/live/rpc/{session_name}`
  - **`GET /ui/sessions/live/gateway`** & **`GET /ui/sessions/live/call/{call_id}`** (RAM-only `LiveCallRegistry` traces, never persisted to Postgres)
  - **`POST /ui/sessions/gateway/abort/{call_id}`**, `POST /ui/sessions/steer`, `POST /ui/sessions/abort`, `POST /ui/host/media` (UI cookie + `X-CSRF-Token` + Same-Origin)

- **Telemetry, Recursive Call-Tree, ROI, 2-Year ISO-Week Rollups & SSOT Pricing:**

  - **`POST /v1/telemetry/turns/{call_id}/live`** — throttled (`~500ms` / tool-boundary) RAM-only trace push into `LiveCallRegistry` (skips Postgres writes on ticks)
  - `GET /{v1,ui}/telemetry/tree/{call_id}`, `GET /{v1,ui}/telemetry/roi`, `GET /v1/telemetry/turns?root_session_class=...` (`interactive-terminal | workflow | chat | realtime-audio | gateway`)
  - `GET /ui/telemetry/summary?range=24h|7d|30d`, `GET /ui/telemetry/weekly?weeks=1..104` (cookie-only, `401` on Bearer)
  - `local-router` (`:21080`): `GET /v1/usage/requests`, `GET /v1/usage/audit`, `GET /v1/usage/weekly?weeks=1..104` (normalizes `range=24h`/`1d`, separates benign `499`, emits `X-MyPAI-Fallback-From: tiny` on `16k` overflow escalation)

- **Work Board (`/v1` ↔ `/ui` shared domain handlers):** `cards`, `reorder`, `verify-all`, `validity-calibration`, `promote`, `approve-plan`, `ship`, `request-changes`, `replan` (`fresh | extend`), `park`, `resume`, `privacy-scope`, `merge` (`swap`), `verify-applicable`, `plan`, `artifacts`, `run`, `evidence/{pack_id}/diff.html` (cloud callers filtered out of `private_required` cards and denied `403` on detail/mutation/plans).

### German ISO QWERTZ & View-Switch Keymap (7 Locked Globals + Conflict-Free In-App)

- **7 Global Desktop Hotkeys (sole SSOT in `mypai@mypai` `Main.wm.addKeybinding`):** `Super+Shift+<` (Console toggle), `Super+Shift+A` (Attention Inbox, GSettings `keybinding-inbox-console`), `Super+Shift+Y` (Half↔Full mode), `Super+Shift+S` (Screen Capture), `Ctrl+Alt+Space` (Ch. 1 Dictate), `Super+Shift+E` (Ch. 2 Quick Voice Note), `Super+Shift+C` (Ch. 3 Live Voice / Audio Dock).
- **In-App Console & WebUI Chords:** **`F1–F5`** everywhere (even inside inputs: `1 Chat · 2 Board · 3 PIM · 4 Sessions · 5 Host`), **`Alt+1..5`** inside standalone Console, **`Alt+Shift+1..5`** and **`Alt+Shift+W/S`** everywhere, **`PgUp`/`PgDn`** scrolls chat timeline while composer is focused, `Alt+Shift+A/D` (horizontal depth), `Alt+Shift+F`/`f` (Half↔Full), `Alt+Shift+H` (Focus Halo), `Tab` (Left↔Right pane), `/` (search), `?`/`/hotkeys` (searchable Hotkeys modal), `i` (composer), `1..4` (remembered Board Card Detail sub-tabs: `Overview | Plan | Evidence & Diff | Activity`), `a`/`x`/`e`/`d`/`v`/`Shift+V`/`m`/`p`/`r`/`Del`, layered `Esc`.

See [Gateway & Work Board](gateway-and-board.md) for complete route tables and schemas.

---

## 5. Verified Dagu `v2.32.1` HITL Endpoints & Orchestration Topology (27 DAGs)

Loopback Basic-Auth REST calls in `DaguClient` (`src/mypai/http_clients.py`; strictly internal to `mypai-gateway`, never exposed to agent sandboxes):

| Method & Path | Purpose |
| :--- | :--- |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/complete` | Complete a waiting `action: human.task` step with typed form `inputs` (`expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/{stepId}/push-back` | Rewind a `human.task` step to `rewind_to` with feedback (`expectedIteration`) |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/human-tasks/resume` | Resume a paused DAG run after human task resolution |
| `POST /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/{approve,reject,push-back}` | Resolve a legacy `approval` step |
| `GET /api/v1/dag-runs/{name}/{dagRunId}/steps/{stepName}/log` | Fetch step stdout/stderr log for the live viewer |

**27 Canonical DAGs under `config/workflows/dags/` (zero raw HTTP calls; `base.yaml` exports `PRINCIPAL_GATEWAY_URL` once):**

- **Work Board (`BoardDispatcher` + `BoardService` — 8 stage DAGs):** `intake-local`, `{plan,build,verify}-{local,cloud}`, `ship-serial` (all carry `handler_on.{success,exit}` `mypai workflow wake` callbacks; `verify-*` uses measured-keep + `VERIFY_STOP_REASONS`).
- **Scheduled, On-Demand, Optimization, Personal Ingest & HITL (19 DAGs):** `lifeos-{vigil-tick,memory-consolidation,state-log-pruning,proposal-gc,security-hygiene,cost-aggregation}`, `pim-sync-local` (calls `mypai pim sync`, **zero `PIM_*` secrets**), `pricing-check`, `board-dedup-triage`, `hillclimb-local`, `morning-brief`, `evening-review`, `weekly-review`, `monthly-review`, `assay-evals`, `multimodal-ingest`, `hitl-smoke`, **`personal-signal-ingest`** (`15 */2 * * *`, `cron-local`, `mypai ingest scan`), and **`personal-checklist-hitl`** (`exec-local`, reusable `workflow_human_gate` `human.task` + `mypai chat starter` template).

---

## 6. Entity ID Prefixes (RFC 9562 UUIDv7, `src/mypai/ids.py`)

| Prefix | Entity |
| :--- | :--- |
| `IN-` | Principal inform |
| `AK-` | Principal ask / clarification |
| `AP-` | Principal approval |
| `AT-` | Attachment |
| `CL-` | LLM call / telemetry turn |
| `WK-` | Work Board card (now also covers `/wish` → `ideas`) |
| `EP-` | Work Board evidence pack |
| `PL-` | Work Board plan artifact |
| `TN-` | Managed session turn |

*(Retired in Milestone 23: parallel `FB-*` flat-file wish queue — `/wish` and voice wishes now file `non_private` Work Board `ideas` cards `WK-*`.)*

---

## 7. Logical Model-Class Aliases

Physical model identifiers live **only** in `config/inference/router.yml`, `config/inference/strata.json`, `local-inference.yml`, and telemetry header `X-MyPAI-Resolved-Model`:

| Logical ID | Router Backend | Status & Notes |
| :--- | :--- | :--- |
| `chat` | `backends.chat` | Active — primary reasoning/coding model (`efforts: [low, medium, xhigh]`, `alwaysSendMaxTokens: true`) |
| `tiny` | `backends.tiny` | Active — fast classification, dictation cleanup, summaries, lightweight hooks (`16k` overflow escalates to `chat` with `X-MyPAI-Fallback-From: tiny`) |
| `embedding` | `backends.embedding` | Active — vector embeddings (`1024`-dim) |
| `fim` | `backends.fim` | **Disabled (`enabled: false`) in M23** to free iGPU VRAM/Vulkan headroom for audio benchmarks (manual Zed config kept in `config/zed/settings.example.json`) |
| `stt` | `backends.stt` | Active — speech-to-text (`bin/local-stt`, `sherpa-onnx` CPU) |
| `tts` | `backends.tts` | Active — text-to-speech (`bin/local-tts`, `kokoro-onnx` CPU) |
| `image` | `backends.image` | Optional / disabled by default |
| `rerank` | `backends.rerank` | Reserved / disabled by default |

See [Local Inference Stack](inference.md) for backend details and SSOT `config/pricing.yml`.

---

## 8. Canonical Environment Variables & Shared Helpers

Resolved centrally in `src/mypai/defaults.py`, `src/mypai/privacy.py`, `src/mypai/gateway/role_auth.py`, and `src/mypai/cli/telemetry.py`:

| Variable | Purpose |
| :--- | :--- |
| `LOCAL_ROUTER_BASE_URL` | Primary local-router URL override (normalized to end in `/v1`; falls back to `OPENAI_BASE_URL`) |
| `OPENAI_BASE_URL` | Secondary OpenAI-compatible router URL override |
| `PRINCIPAL_GATEWAY_URL` | Principal Gateway base URL override (`http://127.0.0.1:22085`, exported once in `config/workflows/base.yaml`) |
| `MYPAI_GATEWAY_TOKEN` | Single role-scoped Bearer token injected into each sandbox, service, CLI, or worker |
| `MYPAI_TOKEN_{ADMIN,ADMIN_CLOUD,COORDINATOR,PEER,PEER_CLOUD,LIMITED,DAGU_INTERNAL,DESKTOP_BRIDGE}` | Gateway-only secret inputs seeding `RoleTokenRegistry` from `role_auth.ROLE_TOKEN_ENV_VARS` SSOT (stripped from child processes via `sanitize_child_gateway_env()`) |
| `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` | **Gateway-only** secrets powering the sole PIM vault (removed from `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos`, and `pim-sync-local.yaml`) |
| `DAGU_BASE_URL` | Dagu HTTP API base URL override (Gateway-internal only) |
| `MYPAI_PROMPTS_DIR` | Override directory for `src/mypai/prompts.py` (default `~/.omp/agent/prompts`) |
| `MYPAI_CALL_ID` / `MYPAI_PARENT_CALL_ID` | ASCII-sanitized (`^[A-Za-z0-9._:-]{1,128}$`) turn & parent `CL-*` IDs propagated across RPC, `omp-call`, `agy-call`, `OmpHooksBridge.ts`, `Inference.ts`, `llm-call`, and Dagu |
| `MYPAI_CALL_TITLE` | Sanitized (`<= 128` chars) active turn title propagated into child hooks |
| `LIFEOS_HOOK_NAME` / `LIFEOS_HOOK_MODEL` / `LIFEOS_FOLLOWUP_MODEL` | Active LifeOS hook label, optional fail-local `tiny` override, and `followup_model=off` default |
| `MYPAI_SESSION_NAME` | Gateway-managed session name exported by `OmpRpcProcess` for mesh correlation & deduplication |
| `MYPAI_CALLER_SOURCE` / `MYPAI_CALL_SOURCE` / `MYPAI_CALLER_TYPE` | Provenance labels scrubbed via `resolve_caller_type()` |
| `AGY_EPHEMERAL` / `OMP_EPHEMERAL` | Caps ephemeral workers to `limited` MCP surface (9 tools) and suppresses interactive hooks/voice |
| `XDG_CONFIG_HOME`, `XDG_DATA_HOME`, `XDG_STATE_HOME`, `XDG_RUNTIME_DIR` | Standard XDG roots |
| `LIFEOS_DIR`, `LIFEOS_CWD` | LifeOS runtime and private workspace roots (Private Tier only) |

---

## 9. Prompt SSOT (`omp/agent/prompts/`)

Loaded fail-closed via `mypai.prompts.load_prompt_asset()` / `render_prompt_asset()`:

- `judges/policy-judge.md` — `tool_agent` policy reviewer (explicitly forbids `bash`, tightened JSON schema)
- `judges/review-judge.md` — `direct_llm` Work Board plan & ship reviewer (`max_tokens: 8192`, relaxed schema + retry)
- `voice-assistant.md` — unified voice assistant instructions
- `dictation-cleanup.md` — STT dictation cleanup template
- `voice-note-router.md` — strict JSON 6-channel `AudioIntentRouter` multi-intent classifier (`biofeedback \| board \| wish \| note \| chat`)
- `board-privacy-classifier.md` — fail-closed Work Board intake privacy classifier
- `board-verify-applicable.md` — read-only `policy-judge` applicability verifier (`valid \| partially_valid \| obsolete`, `llguidance` `json_schema` on local Strata)
- `board-planner.md`, `board-verifier.md`, `board-dedup.md`
- `signal-harvester.md`, `media-briefing.md`
- `morning-brief.md`, `evening-review.md` — conversational `ConversationStarter` ritual prompts
- `session-summary.md`, `principal-chat.md`, `lifeos-ops.md`

---

## 10. Unified `DecisionEngine` & Failure Taxonomy

Configured under `decisions:` in `config/gateway.yml` (implemented in `src/mypai/gateway/decisions.py`, audited in `decision_audit`):

- **Kinds:** `approval` | `ask` | **`workflow_human_gate`** *(renamed from `dagu_hitl` in `019_phase23_m0.sql`)* | `board_triage`
- **Origin types:** `session` | `terminal_escalate` | `mcp` | `workflow` | `board`
- **Risk levels:** `low` | `normal` | `high` *(hard Python floor: `high` can never run in `delegate` mode)*
- **Policy modes:** `human_only` | `advisory` | `delegate`
- **Verdict actions:** `approve` | `revise` | `deny` | `escalate_human` | `escalate_high_risk`
- **Confidence levels:** `high` | `medium` | `low`
- **Runner profiles:** `direct_llm` (`review-judge`, `max_tokens: 8192`, `GatewayLlmRunner`) | `tool_agent` (`policy-judge`, `omp-call --workflow --no-tools --tools read,grep,glob`, `60 s` SLA, `os.killpg` cleanup)
- **Failure taxonomy (`error_class`):** `infra_unavailable` | `timeout` | `build_error` | `verify_error` | `policy_violation` | `unknown`
- **Verify stop reasons (`VERIFY_STOP_REASONS`):** `plateau` | `target` | `budget` | `abort` | `reviewed`
