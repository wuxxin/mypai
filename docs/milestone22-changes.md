# Milestone 22 Running System-Facing Change Log

> Temporary operational checklist maintained per [Milestone Design Playbook §1 & §2](milestone-playbook.md) across Milestone 22 (`M0` → Waves 1–2). Records **only** doc-relevant system deltas (binaries, units, ports, MCP tools, HTTP routes, slash commands, DB schemas, config keys, core-tech pins, and user-visible UX/workflow changes). Consumed and deleted during Step 4's Deep Documentation Update & Restructure Run once absorbed into canonical docs and [History & Decisions](history.md).

---

## Wave 0 (`M0`)

- **Core-Technology Upgrades & Pins (live-verified, recorded in [Core Technologies](core-technologies.md)):**

    - **`oh-my-pi` (`omp`):** Upgraded live to `v19.9.1` (`a1f4b25`, `oh-my-pi-git 19.9.1.r0.ga1f4b25-1`, 6 snapshot-chain patches, pure-Rust `etude` dropping `libopus`). Migrated `omp/agent/config.yml` and agent prompts from legacy `generate_image`/`speechgen` to `omp v19.9.0+` `media.enabled`.
    - **Strata + `llguidance`:** Upgraded live to `strata-engine-git-hip v0.2.48` (`0ad1f3d`, `0.2.48.r0.g0ad1f3d-1`, `CLEAR_CACHE` `SIGUSR1` patch intact) alongside Arch-installed `python-llguidance 1.11.0-1` (verified live JSON schema constrained decoding).
    - **iGPU / Auxiliary Inference:** Synced Arch `extra` `ggml 1.3.0-1` + `llama-cpp 1.2.0-1` (watching upstream `ggml v1.4.0` + `llama-cpp v1.3.0`).
    - **Holds Preserved:** Dagu held at `v2.32.1` (before breaking `/v3` namespace rewrite); `libsignal-client 0.109.2` + `signal-cli master` (`0.14.11.r25`) held before `0.110.0` `ProvisioningPublicKey` move.

- **Wave 0 Live Quick-Fixes (landed & verified live):**

    - **Slash commands while busy:** `POST /v1/chat/send` / `POST /ui/chat/send` now routes `/` slash commands even when `delivery_mode` is `steer` or `follow_up`.
    - **GSConnect false `ringing` fix:** Fixed stale/false-positive incoming-call state in `src/mypai/desktop/gsconnect.py`.
    - **Event-driven Tauon MPRIS + Desktop media/mic presence:** Replaced the `15s` MPRIS poll in `src/mypai/desktop/bridge.py` with D-Bus `NameOwnerChanged` + `PropertiesChanged` signals prioritizing Tauon, and forwarded `desktop_music` / `mic_recording` through Gateway presence into WebUI `HostPanel`.
    - **Console dropdown focus & retract:** Wired Quake dropdown focus/retract UX in `web/src/components/ChatView.svelte` and `web/src/lib/store.svelte.ts`.

- **Shared PostgreSQL Migration (`src/mypai/gateway/migrations/018_phase22_m0.sql`):**

    - **`principal_turn_telemetry` (Recursive Call-Tree):** Added `root_session_class` (`'interactive-terminal' | 'workflow' | 'chat' | 'realtime-audio'`) plus composite/partial Call-Tree indexes (`idx_turn_telemetry_parent_started`, `idx_turn_telemetry_roots`, `idx_turn_telemetry_root_class`) and `GatewayDatabase.get_turn_telemetry_tree()` (`WITH RECURSIVE` + cycle guard).
    - **`principal_signal_ux_state` & `principal_message_refs`:** Added durable Signal UX state table (`kind IN ('stepper', 'deny_note', 'edit_window', 'pending_notice')`) with expiry index + CRUD/prune methods in `db.py`; extended `principal_message_refs.target_kind` CHECK to include `'board_card'` plus `idx_message_refs_created`.
    - **`board_cards` (Auto-Decision Applicability & Rewind):** Added `applicability_json`, `applicability_checked_at`, and `plan_base_commit_sha` (indexed on `applicability_checked_at`), extended `park_reason` CHECK to allow `'obsolete'`, and extended `resume_status` CHECK to allow `'approved_to_ship'`.
    - **Bounded Retention TTL Indexes & Pruners:** Added `idx_inbound_dedup_received_at`, `idx_outbound_dedup_expires`, and `idx_informs_expires` plus `GatewayDatabase.prune_{inbound_dedup,outbound_dedup,expired_informs}()`.

- **Approved Visual Reference Mockups (`docs/images/phase22/`):**

    - Archived all 4 dark & light Milestone 22 FigCraft boards (`01-m22-console-2d-full-gnome`, `02-m22-console-half-modals-hotkeys`, `03-m22-signal-choreography-steer`, `04-m22-biofeedback-signal-webui`) updated to the locked German ISO QWERTZ keymap (`Super+Shift+<` central Console key, `Alt+Shift+F`/`Alt+Shift+H`, unified `a` Approve/Promote/Ship).

---

## Wave 1 (Core Reconsolidation)

- **Zero-Polling Event-Driven Runtime & Internal Wake Routes (`W1-A`):**

    - Added `POST /internal/workflows/hitl/wake` and `POST /internal/board/wake` (authenticated via `/internal/*` `token:dagu-internal` / `token:desktop-bridge`), plus fail-soft `handler_on.{success,failure,exit}` callbacks in `workflows/dagu/base.yaml`, pre-gate wake in `hitl-smoke.yaml`, and `handler_on.{success,exit}` Board wake callbacks across all 8 Work Board stage DAGs.
    - Eliminated steady-state polling loops across `hitl_bridge.py`, `board_dispatcher.py`, `sessions.py`, `approvals.py`, `asks.py`, `mesh_client.py`, `lifecycle.py`, `inference/router.py`, and `inference/strata_launcher.py` (replaced with Dagu callbacks, PG `LISTEN`, `watchfiles`, systemd D-Bus unit signals, ASGI `http.disconnect`, min-heap `loop.call_at`, and resettable timers).
    - Landed inline lifecycle cleanup: fixed inline UI session expiry revoke, unlinked RPC `_turn_context_file` on turn end/`close_session`, purged `principal_message_refs` on terminal approval/ask states, added startup-only crash-safety sweep (`mypai-rpc-turns/*`, `.tts-tmp`/`*.tmp`, `agy-hook/*.json >24h`, orphaned chat summaries), and bounded retention TTL pruning for Gateway dedup/informs/Signal UX state plus `local-router` SQLite (`request_events` 30d, `daily_aggregates` 90d, `LROUT_SAVE_DEBOUNCE_SECONDS` 30s).

- **Unified Call-Tree Telemetry, `omp v19.9.1` Hooks & LifeOS Overlay Zero-Polling (`W1-B`):**

    - Added cookie-only `GET /ui/telemetry/tree/{call_id}` + Bearer parity `GET /v1/telemetry/tree/{call_id}` (recursive PG `WITH RECURSIVE` Call-Tree joined fail-soft with `local-router` `/v1/usage/requests`), `GET /ui/telemetry/roi` + `GET /v1/telemetry/roi` (Hook & Guard Cost-vs-Catch ROI + `omp v19.9.1` `get_context_breakdown`), `?root_session_class=` filter on `/v1/telemetry/turns`, and weekly `anomalies` / `by_root_session_class` summaries.
    - Deleted duplicate `OmpRpcProcess.recent_turns` and `overview.py` `±5s` merge fuzz; propagated `parent_call_id` (`X-MyPAI-Parent-Call-Id` / body `parent_call_id`) into `BaseRpcSession`; updated `agy-hook` to emit session root `CL-<cid>` + per-turn child spans `CL-<cid>-t<N>` (`root_session_class="interactive-terminal"`).
    - Adopted `omp v19.9.1` hooks (`tool_approval_requested` `input`/`source`/`masked`, `ctx.resolveToolApproval(..., { reason })`, `tool_call_final` veto, real `edit` `path`/`paths`, event-driven `SessionTree` sweep, transcript-mirror unlinking); unified `MemoryReviewer.ts` onto `TranscriptSource.ts`; eliminated `observability.ts` `100ms` poll when `fs.watch` is active, `voice.ts` `40ms` mic poll, and `pulse.ts` `30s` legacy macOS tick; added `hook_roi` reporting to `tools/benchmarks/bench_pipeline_cost.py`.

- **Auto-Decision-First Work Board & Inline Cleanup (`W1-C`):**

    - Added `POST /v1/board/cards/{card_id}/verify-applicable`, `POST /ui/board/cards/{card_id}/verify-applicable`, `POST /v1/board/verify-all`, `POST /ui/board/verify-all`, plus canonical prompt `omp/agent/prompts/board-verify-applicable.md` and `llguidance` `json_schema` `response_format` support for local Strata in `DecisionEngine` (preserving hard `risk_level == "high"` non-delegation floor).
    - Extended `POST /{v1,ui}/board/cards/{card_id}/replan` (`{mode: "fresh"|"extend", note?}`) and `request-changes` to accept `approved_to_ship` (cancelling pending `ship-serial` dispatch); added `swap: bool` to `POST /v1/board/cards/{card_id}/merge`, real `board:dedup` ask merge callback with Target↔Source swap & rationale payload, Verify-Before-Merge ordering in `board-dedup-triage.yaml`, and synchronous `_cleanup_card_resources()` on delete/merge/scope-change/replan-fresh/ship.

- **Isolated Non-Private `session:agy-ops` Sandbox, `llguidance` & `open_loops` (`W1-D`):**

    - Added `mypai-agy-ops.service` (under `mypai-core.slice` / `mypai-core.target`, 1:1 with `bin/mypai-agy-ops`) with zero `mounts.private`, `mypai-dbus-secrets-proxy`, `token:peer`, and pre-bound `0600` UDS socket `$XDG_RUNTIME_DIR/mypai/agy-ops/agy-ops.sock`; added `sessions[].socket_path` in `config/gateway.yml` / `NamedSessionConfig` and enabled `session:agy-ops` via `RemoteSocketSession`.
    - Enabled `compat.supportsArgumentGrammars: true` on local Strata `llama.cpp/chat` in `omp/agent/models.yml`, wired mtime-cached `open_loops` into `PimSnapshotReader` & `ritual_context()`, and moved `workflows/dagu/dags/lifeos-cost-aggregation.yaml` from `*/15` to nightly `15 3 * * *` (callable on-demand / `SessionEnd`).
