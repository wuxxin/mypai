# Milestone 22 — Running Architectural, User-Facing & Contract Changes

Authoritative grounding manifest for the next Deep Documentation Update & Restructure Run per [Milestone Design Playbook](milestone-playbook.md). Captures core Waves 0–3 deltas (summarizing any items still under-specified in `docs/architecture.md` / `docs/history.md`) plus **all post-Wave-3 live polish changes** landed across the Milestone 22 conversations (`d9999108`, `76eb159d`, `b40ec347`, `fe348981`, `e84379d6`, `31195402`) after Wave 3 Deep Docs Sync (`9a9ea5b`).

---

## Wave 0–3 Core Architecture Deltas (Supplementing Wave 3 Docs Sync)

### Architectural Changes & Invariants

- **Zero-Polling Runtime, Inline Cleanup & Polling Exception Register:** Replaced 14 steady-state polling loops with Dagu `handler_on` callbacks (`board-stage wake` / `board-stage verify-all`), Postgres `LISTEN`, `watchfiles`, systemd D-Bus signals, ASGI `http.disconnect`, `IdleCacheClearTimer`, and min-heap `loop.call_at`. Terminal transitions synchronously run `_cleanup_card_resources()` and purge `principal_message_refs`; `018_phase22_m0.sql` enforces DB TTL retention.
- **Event-Driven Desktop MPRIS Watcher & Player Priority:** `mypai-desktop-bridge` (`src/mypai/desktop/bridge.py`) replaced its 15s MPRIS polling loop with D-Bus `NameOwnerChanged` + `PropertiesChanged` on `org.mpris.MediaPlayer2.*`, prioritizing dedicated players (`tauon`, `mpd`, `vlc`) over paused browsers (`librewolf`, `firefox`), and removed broken GSConnect `muteCall`-enabled `"ringing"` inference (`gsconnect.py`).
- **Recursive Call-Tree Telemetry & `TranscriptSource.ts` Unification:** `018_phase22_m0.sql` `WITH RECURSIVE` `get_turn_telemetry_tree()`, `GET /{v1,ui}/telemetry/{tree/{call_id},roi}`, `root_session_class`, per-turn `CL-<cid>-t<N>` spans, deletion of `OmpRpcProcess.recent_turns` and `±5s` merge fuzz, and `MemoryReviewer.ts` unified onto `TranscriptSource.ts`.
- **Auto-Decision-First Work Board & `llguidance` Constrained Decoding:** Strata `v0.2.48` + Arch-native `python-llguidance 1.11.0-1` powers `Verify Still Applicable` (`omp/agent/prompts/board-verify-applicable.md`, `018` `applicability_json` / `plan_base_commit_sha`) → `Verify-Before-Merge` (`board:dedup` + Target↔Source `swap`), `Replan Fresh` vs. `Extend on Branch` from `planned`/`review`/`approved_to_ship`, and inline `_cleanup_card_resources()`.
- **Isolated Non-Private `mypai-agy-ops.service`:** Dedicated unit in `mypai.yml` (`mounts.private` excluded, `LIFEOS_*` nulled, `token:peer`, `0600` UDS `agy-ops.sock`, `RemoteSocketSession`).
- **Unified `mypai@mypai` GNOME Shell 51 Extension:** Retired SNI `tray.py`, `mypai-dropdown@mypai`, and legacy `gnome-myinfo.service`; merged left `myinfo` strip, zero-PII right indicator cluster, `Main.messageTray` boolean call detector, and 7 global German ISO QWERTZ hotkeys (`Super+Shift+<`).
- **`omp v19.9.1` Hook & Media Config Migration:** Retired `generate_image`/`speechgen` → `media.enabled` across `omp/agent/`; closed `OmpHooksBridge.ts` `tool_approval_requested` `tool_input` gap; added `resolveToolApproval` denial reasons, `tool_call_final` veto, and `get_context_breakdown`.

### Contracts & Surface Deltas

- **Core-tech pins:** `omp v19.9.1`, `Strata v0.2.48` + `python-llguidance 1.11.0-1`, `ggml 1.3.0-1` / `llama-cpp 1.2.0-1`.
- **Gate speed:** `pytest -n auto` (`112s → ~10s`), `make docs` (`<5s`, skipping redundant `buildenv`, `$(VENV_BIN)/pytest`).

---

## Post-Wave-3 Live Polish Deltas (`08c09b3..a7b7551` — Not Yet in Canonical Docs)

### Architectural Changes & Invariants

- **GNOME Shell 51 Wayland Hot-Reload Split (`extension.js` + `runtime.js`):** Because `libshell-51.so` caches `extension.js` ESM URLs per session, `desktop/gnome-extension/mypai@mypai/extension.js` is now a ~75-line bootstrap loader registering one `MyPaiPanelButton` GType once per Shell lifetime (zero timers, zero `Gio.FileMonitor`, zero polling → `0%` steady-state CPU churn). All logic lives in `runtime.js`, loaded via cache-busted `import('runtime.js?rev=' + ++this._rev)` using plain JS composition (zero GType leaks). `mypai.yml` `host_install` toggles `gnome-extensions disable/enable mypai@mypai` so Shell natively reloads JS, `stylesheet.css`, and `gschemas.compiled` in ~50ms without logout or `Eval`.
- **Event-Driven Top-Bar Indicator Push & Bidirectional Console Geometry Sync:** `mypai-gateway` pushes strictly non-PII counters (`ap_count`, `ak_count`, `in_count`, `urgent_count`, `active_agents`, `tok_per_sec`, `routing_mode`, `working`) via a 120ms debounced, change-deduplicated `UiEventBus` listener (`desktop_client.py` `push_indicator()` → `mypai-desktop-bridge` `POST /v1/indicator`). Half/Full geometry syncs bidirectionally across `runtime.js` (async Wayland `unmaximize()` + `user_op = true` + 45ms deferred `move_resize_frame()`), `dropdown.py`, and `store.svelte.ts` (`mypai:geometry-mode` ↔ `webkit.messageHandlers.mypaiDropdown`).
- **Non-Private Sandbox Sibling-Stub Masking (`bin/sandbox-ctl`):** Non-private sandboxes sharing `~/.local/sandbox/mypai` as `$HOME` (such as `mypai-agy-ops.service`) now mask `~/agent-private` via `TemporaryFileSystem=~/agent-private` (systemd) / `--tmpfs ~/agent-private` (bwrap), preventing unmounted `~/agent-private/lifeos` stubs created by sibling private services from leaking into non-private sandboxes or failing startup checks.
- **SSOT Exception — Seed-Only Host-Mutable Preferences (`gemini/config/config.json`):** `mypai.yml` `host_install` copies `gemini/config/config.json` only when missing (`seed-only`) so live host upgrades do not overwrite Antigravity Local Turbo, plugin toggles, grants, or sidecar settings; `hooks.json`, `mcp_config.json`, `GEMINI.md`, `skills/`, and `plugins/` remain strictly repo-synced.
- **CLI `agy` (`~/.gemini/antigravity-cli/brain`) Parity & Silent `agy-hook` Default:** `resolve_agy_app_data_dirs()` (`cli/common.py`), `agy_call.py`, `agy_hook.py`, and `TranscriptSource.ts` discover both `~/.gemini/antigravity` and `~/.gemini/antigravity-cli` unless `ANTIGRAVITY_APP_DATA_DIR` is pinned. `agy-hook` `DEFAULT_LONG_TURN_SECONDS` is `0.0` (matching `omp`'s silent default): `Stop` upserts `/v1/telemetry/turns` machine counters silently without noisy turn-complete informs unless `MYPAI_AGY_LONG_TURN_SECONDS` is set.
- **Gateway Boot Orphan-Summary Ownership & iGPU `tiny` Timeout Hardening:** `LifecycleEngine.start()` passes `reconcile_orphans=False` so `PrincipalChatController.start()` is the sole non-blocking owner of `reconcile_orphaned_sessions()` (eliminating duplicate boot `tiny` calls). `chat_memory.py` lowered `DEFAULT_SESSION_SUMMARY_MAX_TOKENS` (`1024 → 384`) and raised `DEFAULT_SESSION_SUMMARY_TIMEOUT_SECONDS` (`30.0 → 90.0`) to eliminate infinite `30s` `HTTP 499` retry loops on iGPU `tiny`.
- **2D Spatial Viewport Containment & Modal Portal Invariants (`App.svelte`, `Modal.svelte`, `BoardActionModal.svelte`):**

    - Off-screen `.mypai-spatial-row` containers are marked `inert` and `<main>` uses `overflow-clip` (never a scroll container), guaranteeing `Tab` never leaks to hidden rows or splits two views.
    - `Modal.svelte` uses Svelte 5 `{@attach portalToBody}` to mount fixed overlays directly onto `document.body`, escaping `.mypai-spatial-track`'s `translate3d` containing block so modals are never trapped or clipped.
    - Modal reset `$effect`s (`BoardActionModal.svelte`, `ChatOverlays.svelte`) key strictly on primitive IDs (`modalSessionKey`, `reviewItemKey`, `formItemKey`) + `untrack(...)` so background SSE `overview` refreshes never clear form inputs or steal focus.
- **Turn-1 MCP Readiness & Cold-Start Budget (`omp`, `mypai-mcp`, `rpc/process.py`):** Shared enums (`BoardStatus`, `MprisAction`) moved into zero-dependency `src/mypai/defaults.py` (cutting `mypai-mcp` cold import `1.11s → 0.87s`); `omp/agent/{principal-chat,config}.yml` raised `mcp.startupTimeoutMs` (`250ms → 5000ms`) and disabled auto-namespacing (`namespaceThreshold: 0`); `wait_mcp_settle()` waits past `omp`'s initial pre-MCP `available_commands_update`.
- **Board Dispatcher Post-`handler_on.exit` Delayed Wake (`board_dispatcher.py`, `routes/workflows.py`):** Because Dagu still counts a finishing run in `exec-local`/`ship-serial` while `handler_on.exit` invokes `board-stage wake`, the dispatcher schedules a single coalesced `wake(delay_seconds=2.0–2.5)` via a dedicated `_delayed_wake_handle` (zero idle polling) so queued backlog cards drain automatically.
- **Live Streaming Workflow Telemetry, Status-Filtered Dagu Roster & Call-ID Forwarding:**

    - `omp/agent/models.yml` forwards `x-mypai-call-id` / `x-mypai-parent-call-id` to `local-router` (with unset literal env-var placeholder guards in `sanitize_call_id()`).
    - `omp-call --workflow` streams NDJSON line-by-line via `subprocess.Popen`, pushing live `TurnTelemetry.update()` progress on `message_end` and throttled `tool_execution_end`.
    - `TurnTelemetry` auto-synthesizes `session_id="dagu:{DAG_NAME}:{DAG_RUN_ID}"` and falls back `title` to `MYPAI_SESSION_TITLE` for all CLI runners inside Dagu DAGs.
    - `DaguWorkflowTrigger.active_runs()` queries active status codes (`RUNNING=1`, `WAITING=7`, `QUEUED=5`) in parallel (`limit=50` each) instead of unfiltered `limit=20`, preventing long-running DAGs from being evicted by 5-minute cron ticks, and preserves `startedAt`/`workerId`/`labels`.
    - `build_overview()` derives `WK-xxxx · <dag>` titles from Dagu labels, enriches active Dagu roster rows with live turn model/title, and surfaces running `workflow`, `board:*`, and `decision:*` turns from `db_turns` into `agents[]` even when Dagu probes time out.
    - `DecisionEngine` `policy-judge` (`Verify (v)` / `board:verify-applicable` and delegated decisions) runs `omp-call --workflow` (`timeout_seconds: 60.0`) with explicit `MYPAI_CALL_ID`, `MYPAI_CALLER_TYPE=workflow`, `MYPAI_CALL_SOURCE`, and `MYPAI_SESSION_TITLE`, streaming live tokens/tools into Active & Named Sessions and marking timed-out turns `status="error"` instead of leaving 15-minute zombie `running` rows.

### User-Facing & Operational Changes

- **GNOME Console Branding, 3-Way Half-GUI Dock & Preferences Persistence:**

    - `org.mypai.Dropdown.desktop` (`StartupWMClass=org.mypai.Dropdown`) + `mypai.svg` gives the Console its proper icon in GNOME Overview and Dash; `assets/icons/mypai-symbolic.svg` replaced the `MP` text pill in the top bar; transparent `assets/icons/mypai-gdm.{svg,png}` added for GDM.
    - 3-way Half-GUI dock (`half-console-position`: `Left 0–50%` | `Middle 25–75%` | `Right 50–100%`) wired across top-bar menu, `prefs.js`, and GSettings.
    - Console preferences (`half`/`full`, `light`/`dark`, text zoom `80%–140%`, Focus Halo) autosave in `~/.config/mypai/console-prefs.json` and inject at `DOCUMENT_START` with zero theme flash across ephemeral WebView restarts.
    - Silent upgrades & reload banner: `gateway_system_upgrade` / `restart` never focuses or flashes a hidden Console on extension re-enable and posts replacing GNOME banners (`Upgrading…` → `Reload Complete` / `Failed`) once `/health` returns.
    - External links (`↗`, `target="_blank"`, `↗ Full`, `/dagu`, `/pulse`) intercept via `WebKit::create` / `decide-policy`, mint single-use `/v1/ui/tickets` URLs for cookie-gated routes, open in the default browser, and auto-hide the Console.
    - Sign Out is hidden inside the integrated Console and consolidated to a single button in regular browser WebUI (Host Panel Tab 1).
- **Keyboard Navigation, Focus Halo, Host Panel Fusion & Chat Hardening:**

    - Full Half + Full keyboard navigation across all 5 spatial views (Chat, Board, Sessions, PIM+Bio, Host Panel 4 tabs) with unclipped inset `.mypai-focus-halo` (`Alt+Shift+H` + toast) and search `Return` restoring pre-search selection.
    - Host Panel fused `5 → 4` tabs (`Procs` folded into `3 System`) with `80%–140%` font scaling (`A− | 100% | A+` / `Ctrl++`/`-`/`0`).
    - Chat `/new` → follow-up SSE race fixed (eliminating Svelte `each_key_duplicate` crashes and stuck streaming state); WebKitGTK `Return` (`beforeinput` + `keyCode=13`), post-map focus retry, and container-shrink scroll-pinning hardened.
- **Work Board & Sessions UX:**

    - Restored permanent Work Board **`Delete (Del)`** button + confirmation modal (`BoardActionModal kind="delete"`, active-run guard, available on all cards including `parked`/`shipped`).
    - `SessionsView` Turn Details drawer hides empty `"No linked local-router requests"` placeholders and skips `/requests` for cloud turns; `Recent Finished (5)` collapses duplicate `/new` `principal-chat` resets, shows clean `WK-* · stage` titles, and adds a **`Live`** button to inspect completed Dagu step logs (`SessionLivePane` also auto-refreshes active Dagu logs on SSE overview ticks).

### Contracts & Surface Deltas

- **New / updated config & desktop files:** `~/.config/mypai/console-prefs.json`, `~/.local/share/applications/org.mypai.Dropdown.desktop` (declaratively generated by `mypai.yml`), `desktop/gnome-extension/mypai@mypai/runtime.js`, `assets/icons/{mypai-symbolic.svg,mypai-gdm.svg,mypai-gdm.png}`, `half-console-position` GSettings key, `omp/agent/{principal-chat,config}.yml` (`mcp.startupTimeoutMs: 5000`, `namespaceThreshold: 0`).
- **Retired host service:** `gnome-myinfo.service` disabled and replaced by unified `mypai@mypai`.
- **Gateway / Telemetry payloads:** `finished_agents[]` now includes `session_id`; `TurnTelemetry.update()` posts in-flight `status="running"` updates to `/v1/telemetry/turns`; `POST /v1/indicator` on `mypai-desktop-bridge` receives debounced non-PII top-bar state pushes.
- **Known drift tracked for M23:** `list_peers` `session:agy-ops` `llm` field (`docs/todo.md#known-issues`) and automated 3-tier GUI/Console E2E harness (`docs/todo.md` M23 #4, 26-item checklist).
