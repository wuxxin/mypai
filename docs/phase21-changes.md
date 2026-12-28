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

## Wave 1 (Core Control Plane, Role-Bound Auth & Security)

*(Coordinator appends merged Wave 1 doc-relevant deltas here.)*

---

## Wave 2 (Unified Chat, Desktop Console & Backend Fixes)

*(Coordinator appends merged Wave 2 doc-relevant deltas here.)*

---

## Wave 3 (Whole-WebUI 50/50 Cutover, Legacy Deletions, README Video & Closing Media)

*(Coordinator appends merged Wave 3 doc-relevant deltas here.)*
