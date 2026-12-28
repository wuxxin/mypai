# Phase 21 — Running Phase-Change Log (Experimental)

Temporary, high-signal change log maintained across **Step 2 (`Wave 0 / M0`)** and **Step 3 (`Waves 1–3`)** of Phase 21 per [Phase Playbook](phase-playbook.md#docs-discipline-during-rapid-churn).

Record **only** system-facing deltas needed later to update canonical documentation (`README.md`, `AGENTS.md`, `docs/`, `mkdocs.yml`): binaries, systemd units, ports, MCP tools, HTTP routes, slash commands, DB schemas, config keys, env vars, sandbox capabilities, core-tech pins, legacy deletions, and user-visible UI/workflow changes.

> **Lifecycle:** Consumed as the authoritative input checklist during **Step 4.6 (Deep Documentation Update & Restructure Run)**, then deleted once every item is reflected in canonical docs and condensed into [History & Decisions](history.md).

---

## Wave 0 (`M0` + Core Tech Upgrade Sweep)

- **Core Technology Pins & Built Packages** (tracked in [Core Technologies](core-technologies.md)):

    - `oh-my-pi` (`omp`): `v19.8.15` (`104132a`, 6 snapshot-chain AUR patches regenerated cleanly); explicitly pinned `steeringTarget: steer` in `omp/agent/config.yml` to protect single-slot Strata from concurrent `/btw` side calls.
    - `Dagu`: `v2.32.1` (strictly **held before `v3.0`** namespace rewrite on upstream `main`).
    - `Strata` (`strata-engine-git-hip`): `v0.2.44` (`464a7bd`, 2 snapshot-chain patches regenerated cleanly incl. `CLEAR_CACHE` for S3 `SIGUSR1` reclaim; `gfx1030;gfx1100` + CPU/HIP vision binaries).
    - `libsignal-client` + `signal-cli`: `libsignal-client 0.109.2-1` + `signal-cli master` (`41123fcce`, `0.14.11.r25.g41123fcc-1`); **JNI ABI finding:** `signal-cli master` (`signal-service 2.15.3_unofficial_159`) POM pins `libsignal-client 0.109.2` (`0.110.0` moves `ProvisioningPublicKey` to `provisioning.{v1,v2}` and fails Java compile until `signal-service 160`); install `libsignal-client` strictly before `signal-cli`.
    - WebUI (`web/`): stayed on Svelte `5.63.0` + Tailwind `4.3.5` + native inline SVG; upgraded `vite` `6.4.6` → `8.4.6` (Rolldown) + `@sveltejs/vite-plugin-svelte 7.4.0` and aligned `web/package.json` semver floors with `web/bun.lock`.
    - LifeOS / Pulse (`v10.0.311.1`): removed stray duplicate `~/.omp/LIFEOS/skills/BioFeedback/SKILL.md` (`src/omp-lifeos-overlay/skills/BioFeedback/SKILL.md` was already canonical; `overlay_drift=0`, `untracked_add=0`, `stale_overlay=0`).

- **Gateway Postgres Migration `017_phase21_m0.sql`:**

    - `principal_chat_turns`: canonicalized `source_channel` to `('webui', 'gnome-webview', 'signal')` (migrating legacy `'ui'`/`'terminal'` → `'webui'`, `'messenger'` → `'signal'`), and added `kind` (`chat|slash_command|starter|action_resolution|inform_ack|media_inbound`) plus `ref_entity_id` with index.
    - `principal_role_tokens`: 6 role-bound Gateway token registry (`token:{admin,coordinator,peer,limited,dagu-internal,desktop-bridge}`) with DB-level `CHECK (token_id = 'token:' || role)` and `CHECK (principal_verified = (token_id = 'token:desktop-bridge'))`.
    - `principal_weekly_telemetry_rollups` & `principal_weekly_activity_rollups`: 2-year (`104`-week) ISO-week (`Mo–So`, `Europe/Berlin`, `week_end = week_start + 6`) weekly rollup tables with pruning helpers in `src/mypai/gateway/db.py` and shared helper `src/mypai/iso_week.py`.

- **`local-router` SQLite Migration (`src/mypai/inference/router.py`):**

    - Added 2-year (`104`-week) ISO-week (`Mo–So`, `Europe/Berlin`) `weekly_aggregates` table matching real `request_events` / `daily_aggregates` metrics (`service`, `model`, `agent`, calls, tokens, cache, median/p95 `tok/s` & duration, HTTP error status counts), with incremental upsert, periodic rollup refresh, and query API.

- **Docs & Governance Foundations Added in `M0`:**

    - Added [Core Technologies](core-technologies.md) master index (zero-duplication pointers to status subfiles).
    - Updated `AGENTS.md` and [Phase Playbook](phase-playbook.md) with: Core-Technology tracking/upgrade/integration loop (§2.1), clean file placement & stray-file sweep in Tier 1/2 security-architecture gates, Deep Documentation Update & Restructure Run in Step 4.6, and this experimental `docs/phaseN-changes.md` pattern.

---

## Wave 1 (Core Control Plane, Role-Bound Auth, Sessions & Weekly Rollups)

- **Six Role-Bound Gateway Tokens & Auth Cutover (`src/mypai/gateway/role_auth.py`, `mypai.yml`):**

    - Permanently deleted shared `PRINCIPAL_GATEWAY_TOKEN`, host `callback.token`, and Gateway trust in the spoofable `X-MyPAI-Peers-Role` header.
    - Replaced `BearerAuthMiddleware` with `RoleBearerAuthMiddleware` + `RoleTokenRegistry` seeded from `MYPAI_TOKEN_{ADMIN,COORDINATOR,PEER,LIMITED,DAGU_INTERNAL,DESKTOP_BRIDGE}` on `mypai-gateway` (SHA-256 digests synced to `principal_role_tokens`; sole `principal_verified=True` Bearer identity is `token:desktop-bridge`).
    - Every sandbox, service, CLI, extension, and DAG now carries only its single role-scoped `MYPAI_GATEWAY_TOKEN`; `sanitize_child_gateway_env()` strips `MYPAI_TOKEN_*` from spawned child processes.

- **Single Role-Gated `mypai` MCP (`bin/mypai-mcp`) & Gateway-Owned Control Plane:**

    - Collapsed the 4-server MCP spine (`principal`, `peers`, `workflow`, `local-tools`) into one role-gated `mypai` MCP server (`bin/mypai-mcp` / `src/mypai/mcp/unified.py`) across `omp/agent/mcp.json` and `gemini/config/mcp_config.json`, deleting `bin/{principal,peers,workflow,local-tools}-mcp` and superseded server modules.
    - Gateway serves `GET /v1/mcp/capabilities` (single SSOT `compute_mcp_tool_surface(role, ephemeral)` in `role_auth.py`: 35 tools `admin`, 33 `coordinator`, 27 `peer`, 9 `limited`/ephemeral), owns the persistent `daemon.sock` peer mesh (`GatewayMeshHub` + `/v1/peers/*`), and exposes `/v1/media/{models,stt,tts,embedding,image,extract-document,desktop-sound,mpris}` (keeping `mypai-gateway` `audio: false` and `dbus: false` via `desktop-bridge.sock`).
    - Added 3 new MCP tools: `desktop_play_sound`, `desktop_mpris`, and `privileged_run`.

- **Single-Origin Proxies (`/pulse/*`, `/dagu/*`) & Gateway-Fronted Workflows:**

    - Added UI-cookie-only `/pulse/*` HTTP + WS + SSE reverse proxy (`src/mypai/gateway/pulse_proxy.py`, `401` on Bearer, server-side `X-Pulse-Token`, forced `Host: 127.0.0.1:31337`, stripped forwarding headers, `120s` idle timeout, Next.js `basePath: "/pulse"` rewriting).
    - Hardened `/dagu/*` as UI-cookie-only Principal backhatch, removed `DAGU_AUTH_BASIC_*` from all agent sandboxes, and added `POST /v1/workflows/{read,change,execute,watch}` enforcing token role and fail-closed cloud privacy-boundary checks server-side.

- **Host-Brokered Privileged Ephemeral Workers (`bin/sandbox-ctl`, `src/mypai/desktop/{bridge,system_ops}.py`):**

    - Added `sandbox-ctl run --secret KEY=kpxc://...` launching transient `mypai-priv-<uuid>.service` units via valueless `systemd-run --user --setenv=KEY` (`ProtectProc=invisible`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, output secret scrubbing).
    - Added pre-declared capability profiles (`git-push`, `gh-pr-merge`, `web-task`), canonical SHA-256 TOCTOU digests, `POST /{v1,internal}/privileged/run` (`HIGH-RISK` `cc_both` approval), and `desktop-bridge.sock` endpoints (`/v1/privileged/run`, `/v1/media/{control,status,sound}`, `/v1/led-state`).

- **Formal Session Lifecycle, Two-Stage Stall Watchdog, `session:agy-ops` & Enriched Presence:**

    - Added `SessionLifecycleState` (`standby|idle|waiting|running|stalled|aborted|finished`) and `SessionStallWatchdog` (`src/mypai/gateway/watchdog.py`) with zero-LLM Stage 1 probes, Stage 2 `[Live View] [Steer] [Abort]` `IN-` escalation alerts, unified per-session turn/hard timeouts, and fast graceful shutdown under `TimeoutStopSec`.
    - Added `session:agy-ops` (`headless-agy`, cloud non-private cwd) in `config/gateway.yml`, serialized caller isolation + auto-reset (`>32k` ctx or caller switch) on ops sessions, server-computed `steerable`/`steer_target` on live session payloads, `POST /ui/sessions/abort`, and `POST /ui/host/media`.
    - Extended `PresenceSnapshot` with canonical `last_interaction_surface` (`webui|gnome-webview|signal`), `messenger_silent_hours.{active,next_change_at}`, `desktop_music`, and `mic_recording`.

- **2-Year ISO-Week (`Mo–So`) Weekly Rollups & `local-router` Timeout/FIM Fixes:**

    - Added cookie-only `GET /ui/telemetry/weekly?weeks=1..104` on `mypai-gateway` (hourly rollup refresh, combining Gateway rollups with fail-soft `local-router` proxy) and `GET /v1/usage/weekly?weeks=1..104` on `local-router`.
    - Fixed Live Bug #2 in `src/mypai/inference/router.py` & `config/zed/settings.fim.json`: `httpx.TimeoutException` → `504`, client disconnect → `499` with immediate slot release, saturated `fim` queue fast-shed (`429`), `service`/`exclude_service` filters + `1000` limit cap on `/v1/usage/{requests,audit}`, and Zed FIM `"subtle"` mode.

---

## Wave 2 (Unified Chat, GNOME 51 Quake Dropdown, Whole-WebUI 50/50 & Core Signal)

- **Unified Chat Backend, Conversation Starters, Friction Loop & Parity Slash Commands:**

    - `principal_chat_turns` timeline fold-in (`append_timeline_fold`) persists `0`-LLM `action_resolution`, `inform_ack`, and `starter` rows (`kind`, `ref_entity_id`, canonical `source_channel` `webui | gnome-webview | signal`) with live SSE `chat` deltas; passive `<gateway-context>` injects recent outcomes and unread `IN-` handles/titles and auto-marks explicitly referenced `IN-` notices read.
    - Added `POST /v1/chat/starters` (`ConversationStarter` with `2h` inactivity continuity, `preferred_if_unsure`, DND/silent-hours respect, desktop toast-only notification) and migrated `morning-brief.yaml` & `evening-review.yaml` to call it.
    - Added cookie+CSRF `GET/POST /ui/chat/settings` (`friction_capture_enabled`, default `false`) + `chat_memory.py` Friction & Issue distillation filing deduplicated `ideas` onto Work Board.
    - Added 6 unified slash commands across Signal and `GET /{v1,ui}/chat/commands`: `/update` (alias `/status`), `/approve` (0-arg interactive stepper + direct ID), `/askme`, `/wish <note>`, `/bio`, and `/friction [on|off]`.
    - Retired & deleted `bin/principal-chat`, `src/mypai/cli/principal_chat.py`, and its tests/manifest entries.

- **Core Signal Companion Upgrades (`src/mypai/gateway/channels/signal.py`, `inbound.py`, `chat.py`):**

    - `✓✓` read receipts silently set `read_at`, auto-cancel unread-timeout escalations, and publish SSE `chat_read_receipt`.
    - All-message actionable reactions (`👍` approve/ship + `✅` reaction-ack, `👎` 1-line note prompt, `🔍` attach plan/`diff.png`+`diff.html`, `⏸️` park, `⏭️` skip, `❓` elaborate, `📌` save to `ideas`, `👀` silent mark-read, `1️⃣`–`4️⃣` single-select, `↩️` 2m edit), deterministic `0`-LLM `1,2,4 <note>` & `adjust:` swipe-reply parsers, Priority-0 `xxx` / `/stop` instant queue-purge stop, and native typing indicator + single editable `⏳ Working…` long-turn banner.

- **GNOME 51 Quake Dropdown, Shell Extension & Left-Hand German QWERTZ Shortcuts:**

    - Added persistent host daemon `bin/mypai-dropdown` (`mypai-dropdown.service`, `src/mypai/desktop/dropdown.py`, `org.mypai.Dropdown`, GTK4 + ephemeral `WebKitGTK 6.0`, `token:desktop-bridge` -> `/v1/ui/tickets`, strict loopback navigation + loopback-only mic grant) and GNOME Shell 51 companion extension `desktop/gnome-extension/mypai-dropdown@mypai` installed via `mypai.yml` `host_install`.
    - Exported strictly non-PII LED/badge indicator state over `org.mypai.DesktopBridge`; extracted `src/mypai/desktop/voice_note.py` (`DesktopVoiceNoteController`, auto-popping Quake dropdown on `chat` route).
    - Locked all 9 left-hand German QWERTZ global shortcuts (`Super+Shift+{Y,A,D,W,S,X,E,C}`, `Ctrl+Alt+Space`) and retired/deleted `bin/mypai-attention`, `src/mypai/desktop/attention_gui.py`, and `mypai-attention.desktop`.

- **Whole-WebUI 50/50 Consolidation (`web/`):**

    - Eliminated global top chrome (`HeaderBar.svelte` deleted -> `BottomDock.svelte`), retired `HostDrawer.svelte` -> Right-50% `HostPanel.svelte` (`1 Presence` with all 7 live signals + inline MPRIS controls via `POST /ui/host/media`, `2 Inference`, `3 Procs`, `4 Devices`, `5 System`, 3-state theme switcher, `/dagu/` & `/pulse/` links).
    - Default landing route is `#/chat` (`#/attention` & `#/activity` redirect to `#/chat`), featuring asymmetric bubbles, folded `action_resolution`/`inform_ack` pills, auto-collapsing `Tools (4) | Thinking`, fused Command Deck fixing `FB-01a2aad5` slash autocomplete, inline `ChatAudioDock` (`Alt+E`), Right-50% `ChatRightPane` (`Inbox|Media|Decisions`), and zero-nav `ChatOverlays`.
    - Migrated Work Board (`#/board` + 5-tab `BoardInspectorPane`), unified PIM & Bio-Feedback (`#/pim`, `#/bio` Upper passive / Lower interactive + §2.4 zero-value/zero-filename hygiene), and Sessions (`#/sessions` + formal lifecycle/Watchdog + docked `SessionLivePane` with server-gated inline Steer/Abort + `WeeklyRollupsPanel` 2-year ISO-week SVG charts) to 50/50 + `⤢ Fullscreen` (`Alt+F`) + Half-Screen (`Alt+S`).
    - Deleted all 9 retired Svelte components (`AttentionView`, `HeaderBar`, `BoardCardDetailModal`, `BoardRunLogModal`, `PlanPreviewModal`, `SessionLiveModal`, `HostDrawer`, `ChatLiveTraceOverlay`, `VoiceModePanel`).

---

## Wave 3 (Live Bug Sweep, LifeOS Reconciliation, Harness Parity & Closing Media)

- **Live Bugs #1, #4, #5, GSConnect `IN CALL` & Unlocked #1 / #3 / #6:**

    - `config/gateway.yml` & `src/mypai/gateway/decisions.py`: bumped `review-judge.max_tokens` `2048` → `8192` (config cap `<= 32768`), dropped `additionalProperties: False` on `REVIEW_JUDGE_JSON_SCHEMA` with automatic schema-relax retry on HTTP `502`/`structured_output_failed` or empty `finish_reason=length`, tightened `POLICY_JUDGE_JSON_SCHEMA`, and enabled opt-in AFK/DND `policy-judge` delegation for non-high-risk `dagu_hitl` workflows (preserving the `high`-risk human-only floor).
    - Bug #4 & #5 audit: enabled `compat.alwaysSendMaxTokens: true` on `chat` & `tiny` in `omp/agent/models.yml`, explicit role-aware default `max_tokens` in `llm-call --local` and `dictation.py` (with `/v1` normalization), and confirmed zero remaining repo callers POSTing to bare `/v1` (root cause traced to legacy pre-cutover Zed FIM `api_url`).
    - `src/mypai/desktop/gsconnect.py`: fixed stale `IN CALL` detection/clearing across `isCancel`, call-end tokens, disconnects, invalidated properties, `muteCall` removals, and authoritative idle refreshes.
    - Added scheduled Dagu DAG `workflows/dagu/dags/board-dedup-triage.yaml` (`cron-local`, daily `07:15`) emitting non-destructive `AK-` merge proposals via `board-stage dedup-ideas`.
    - Enhanced `src/mypai/gateway/pim.py` & `lifecycle.py` with `build_ritual_pim_context()` (today/tomorrow agenda + unread mail summary), cancelled/free event filtering for `in_meeting_quiet_presence` & 15m reminders, and stale meeting-state clearing.

- **LifeOS & Pulse Reconciliation, `hillclimb-local` & `bin/claude-shim` Retirement:**

    - Added `src/mypai/gateway/open_loops.py` (fail-soft LifeOS OpenLoops briefing reader) and `src/mypai/gateway/work_redact.py` (Work Board write-boundary PII/secret/private-path redactor integrated into `board.py` & `board_schemas.py` for non-private/hybrid cards).
    - Added bounded local HillClimbing DAG `workflows/dagu/dags/hillclimb-local.yaml` (`exec-local`, `lifeos=true`, submitting winning held diffs as Gateway `AP-` approvals) and adopted measured-keep + `VERIFY_STOP_REASONS` (`plateau|target|budget|abort|reviewed`) across `board-stage verify-audit` and `verify-{local,cloud}.yaml`.
    - LifeOS overlay (`src/omp-lifeos-overlay/`): added `LIFEOS/TOOLS/lib/TranscriptSource.ts` (3-format `omp > claude > agy` adapter) and replaced `LIFEOS/TOOLS/Inference.ts` with a direct `local-router` `:21080/v1/chat/completions` overlay (zero `claude` CLI spawning); retired & deleted `bin/claude-shim`, `src/mypai/cli/claude_shim.py`, and `tests/unit/test_claude_shim.py`, removing `claude-shim` from `mypai.yml`.

- **Harness Parity, `omp v19.8.15` Hook Hygiene & Cost Profiler:**

    - Aligned `omp-call` and `agy-call` wrapper flags (`--ephemeral`, `--workflow`, `--probe`/`--probe-timeout`, `-m`/`--model`, `--json-schema`, `--quiet`, `--max-tokens`), unified `CL-` `MYPAI_CALL_ID`/`MYPAI_PARENT_CALL_ID` telemetry propagation, and enforced explicit `maxTokens` budgets.
    - Pinned `steeringTarget: steer` and `compaction.summaryMaxTokens: 4096` in `omp/agent/{lifeos-config,principal-chat}.yml`; defaulted `LIFEOS_FOLLOWUP_MODEL=off` and `ctx.getApprovalMode()` support in `OmpHooksBridge.ts` & `PrincipalIoExtension.ts`.
    - Added repeatable pipeline profiler `tools/benchmarks/bench_pipeline_cost.py` (`--dry-run`, `--mock-fixture`, `--json-out`, `--markdown-out`).

- **Closing Media & Visual Assets:**

    - Refreshed **NotebookLM Intro Pack (Round 2)** (`docs/notebooklm/`) and added **NotebookLM Milestone 21 Catch-Up / Delta Pack** (`docs/notebooklm/milestone21-catchup/`).
    - Rendered **Signal Board 4 FigCraft Mockups** (`docs/images/phase21/15-signal-receipts-stop-commands-{dark,light}.png`) and 30-second **Milestone 21 Tour Video** (`docs/media/mypai-milestone21-tour.mp4` + poster PNG).
