# Milestone 21 Delta 1 — Architecture & Security Changes

This document summarizes **strictly what changed** in Milestone 21 across core technology pins, authentication, MCP consolidation, reverse proxies, privileged execution, session lifecycle management, and long-horizon telemetry.

---

## 1. Core Technology Upgrade Sweep & Explicit Holds (`Wave 0 / M0`)

Before building Milestone 21 features, every core dependency was upgraded together and verified cleanly:

- **`oh-my-pi` (`omp`):** Upgraded `v19.8.6` → **`v19.8.15`** (6 snapshot-chain AUR patches regenerated cleanly). Explicitly pinned `steeringTarget: steer` in `omp/agent/config.yml` so upstream's new `aside` default cannot trigger concurrent side-turns against single-slot Strata.
- **Dagu:** Upgraded `v2.31.1` → **`v2.32.1`** and **strictly held before `v3.0`** (upstream `main` carries a breaking `v3.0` namespace rewrite). Unlocks MCP step hold/release, per-caller MCP session isolation, live child-run decisions, and `human.task` artifact previews.
- **Strata (`strata-engine-git-hip`):** Upgraded `v0.2.36.1` → **`v0.2.44`** (regenerated 2 snapshot-chain patches including `CLEAR_CACHE` for S3 `SIGUSR1` VRAM reclaim; `gfx1030;gfx1100` + vision binaries). Adds RDNA3 TTM host KV cap awareness, non-fatal elastic KV OOM, persistent SSD spill across restarts, and watchdog beats during slow spill I/O.
- **`libsignal-client` + `signal-cli`:** Upgraded to **`libsignal-client 0.109.2`** + **`signal-cli master`** (`0.14.11.r25`). **ABI hold documented:** `signal-cli master` pins `libsignal-client 0.109.2` (`0.110.0` moves `ProvisioningPublicKey` to `provisioning.v1`/`v2` and breaks compilation until upstream `signal-service` bumps). Always install `libsignal-client` before `signal-cli`.
- **WebUI (`web/`):** Upgraded bundler **`vite 6.4.6` → `8.4.6`** (Rust Rolldown) + `@sveltejs/vite-plugin-svelte 7.4.0`, staying cleanly on Svelte `5.63.0` + Tailwind `4.3.5` + native inline SVG (zero heavy charting dependencies).
- **LifeOS / Pulse (`v10.0.311.1`):** Confirmed zero overlay drift (`overlay_drift=0`, `untracked_add=0`, `stale_overlay=0`) and removed a stray duplicate `BioFeedback/SKILL.md` outside the canonical overlay.

---

## 2. Six Cryptographically Role-Bound Gateway Tokens

**Before:** Agents shared one `PRINCIPAL_GATEWAY_TOKEN`, host helpers relied on an ad-hoc `callback.token` file, and Gateway accepted an `X-MyPAI-Peers-Role` HTTP header to distinguish caller roles.

**After (Milestone 21):**

- Permanently deleted shared `PRINCIPAL_GATEWAY_TOKEN`, host `callback.token`, and **all Gateway trust in `X-MyPAI-Peers-Role`**.
- Introduced PostgreSQL migration `017_phase21_m0.sql` (`principal_role_tokens`) and `RoleBearerAuthMiddleware` + `RoleTokenRegistry` (`src/mypai/gateway/role_auth.py`), enforcing DB-level invariants (`token_id = 'token:' || role` and `principal_verified = (token_id = 'token:desktop-bridge')`).
- Six role-bound tokens (`admin`, `coordinator`, `peer`, `limited`, `dagu-internal`, `desktop-bridge`) are stored solely in host KeePassXC and injected per sandbox/service as a single scoped `MYPAI_GATEWAY_TOKEN`.
- Added `sanitize_child_gateway_env()` to strip `MYPAI_TOKEN_*` variables from spawned child processes.
- `token:desktop-bridge` is the **sole Bearer identity** with `principal_verified=True` — exclusively authorized to mint single-use `/v1/ui/tickets` for `mypai-dropdown`, resolve approvals/asks, post presence, and execute approved host ops.

---

## 3. Single Role-Gated `mypai` MCP (`bin/mypai-mcp`)

**Before:** Every harness mounted four separate MCP servers (`principal`, `peers`, `workflow`, `local-tools`), each implementing its own transport and policy checks.

**After (Milestone 21):**

- Collapsed all four MCP servers into **one unified role-gated `mypai` MCP (`bin/mypai-mcp` / `src/mypai/mcp/unified.py`)** across both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`.
- Permanently deleted `bin/principal-mcp`, `bin/peers-mcp`, `bin/workflow-mcp`, `bin/local-tools-mcp`, and superseded server modules.
- Gateway serves `GET /v1/mcp/capabilities` backed by one SSOT function `compute_mcp_tool_surface(role, ephemeral)`:
  - `admin`: 35 tools
  - `coordinator`: 33 tools
  - `peer`: 27 tools
  - `limited` / ephemeral: 9 tools
- Gateway now fronts all media/document tools at `/v1/media/{models,stt,tts,embedding,image,extract-document,desktop-sound,mpris}` and adds 3 new MCP tools: **`desktop_play_sound`**, **`desktop_mpris`**, and **`privileged_run`** (routing audio/MPRIS via `desktop-bridge.sock` so `mypai-gateway` keeps strict `audio: false` and `dbus: false`).

---

## 4. Single-Origin Proxies (`/pulse/*`, `/dagu/*`) & Gateway-Fronted Workflows

- **New `/pulse/*` reverse proxy (`src/mypai/gateway/pulse_proxy.py`):** Proxies Pulse (`:31337`) under `:22085/pulse/*` strictly behind UI cookie auth (`401` on Bearer / cloud sandboxes), injecting `X-Pulse-Token` server-side, forcing `Host: 127.0.0.1:31337`, stripping forwarding headers, disabling SSE/WS buffering (`120s` idle timeout), and rewriting Next.js `basePath: "/pulse"`.
- **Hardened `/dagu/*` & Gateway `/v1/workflows/*`:** Removed `DAGU_AUTH_BASIC_*` and direct `:22080` access from all agent sandboxes. Agents now invoke Dagu strictly through `mypai` MCP → Gateway `POST /v1/workflows/{read,change,execute,watch}`, which enforces token role and fail-closed cloud privacy-boundary checks server-side. Principal keeps `:22085/dagu/` as a cookie-only debug backhatch.

---

## 5. Host-Brokered Ephemeral Privileged Workers (`sandbox-ctl run --secret`)

**Before:** Running a high-privilege command (such as `git push`, PR merge, or authenticated web task) risked exposing write credentials to persistent daemons or agent environments.

**After (Milestone 21):**

- Added **`sandbox-ctl run --secret KEY=kpxc://...`** launching a transient `mypai-priv-<uuid>.service` unit via valueless `systemd-run --user --setenv=KEY` (`ProtectProc=invisible`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`, output secret scrubbing). Secrets never touch argv, disk, or `%t/*.env`.
- Pre-declared capability profiles (`git-push`, `gh-pr-merge`, `web-task`) prevent callers from naming arbitrary secret URIs.
- Reuses `/v1/system/upgrade`'s canonical SHA-256 TOCTOU digest + **`HIGH-RISK` (`cc_both`) Principal approval** over `POST /{v1,internal}/privileged/run` → `desktop-bridge.sock`.
- Keeps Dagu strictly at **2 persistent worker classes** (`local` private vs. `cloud` isolated) — zero persistent privileged workers needed.

---

## 6. Formal Session Lifecycle, Stall Watchdog, `session:agy-ops` & 2-Year Weekly Rollups

- **Formal `SessionLifecycleState` & Two-Stage Stall Watchdog (`src/mypai/gateway/watchdog.py`):**
  - Explicit states: `standby | idle | waiting | running | stalled | aborted | finished`.
  - Stage 1 runs zero-LLM deterministic probes (PID liveness, orphaned `AP-`/`AK-` waits, recent stream/tool progress).
  - Stage 2 escalates genuinely stalled sessions as Principal `IN-` alerts with 1-click `[Live View] [Steer] [Abort]` actions (auto-aborting only at a configurable upper hard ceiling).
- **New `session:agy-ops` & Caller Isolation:** Added warm cloud non-private `session:agy-ops` (`headless-agy`, zero private LifeOS mount) in `config/gateway.yml`. Both `session:lifeos-ops` and `session:agy-ops` now serialize callers and auto-reset context between unrelated callers or above `32k` tokens.
- **Server-Computed Steerability & Enriched Presence:** Live session payloads now compute `steerable` and `steer_target` server-side; added `POST /ui/sessions/abort` and `POST /ui/host/media`. Extended `PresenceSnapshot` with `last_interaction_surface`, `messenger_silent_hours.{active,next_change_at}`, `desktop_music`, and `mic_recording`.
- **2-Year (`104`-Week) ISO-Week (`Mo–So`, `Europe/Berlin`) Rollups:** Added `principal_weekly_telemetry_rollups` & `principal_weekly_activity_rollups` in PostgreSQL (`GET /ui/telemetry/weekly?weeks=1..104`), `weekly_aggregates` in `local-router` SQLite (`GET /v1/usage/weekly?weeks=1..104`), and shared helper `src/mypai/iso_week.py` alongside existing 30-day granular retention.
