# Milestone 22–24 Unified Target Architecture & Milestone 22 Design Spec

> **Status:** Locked via `/grill-me` (Interactive Parts 1–3 + FigCraft Visual Approval, `2026-12-31`). Establishes **one cohesive M22–M24 target architecture** upfront so Milestone 22 lands every core contract, schema, and trust boundary cleanly once — allowing Milestone 23 (Universal Personal Signal Harvesting & Unified Learning) and Milestone 24 (Realtime Voice, Passive Coaching, Read-Only Mobile Signal & Native Swarms) to plug straight in with zero rework.

---

## 1. Unified 6-Seam Vision (M22 → M24 as One Goal)

```mermaid
flowchart LR
    S1["1. Zero-Polling + Inline Cleanup<br/>+ llguidance Auto-Decision"]
    S2["2. Call-Tree & 2-Interface Telemetry<br/>+ Isolated session:agy-ops"]
    S3["3. Auto-Decision Work Board<br/>Verify -> Merge -> Rewind"]
    S4["4. Universal Signal Ingest<br/>+ Non-PII / Private Learning"]
    S5["5. 2D Spatial Console & WebUI<br/>+ Unified mypai@mypai GNOME 51"]
    S6["6. Zero-Wait Signal + 0-LLM Bio<br/>+ M24 Voice / Coach / Mobile"]

    S1 --> S2 & S3 & S4
    S2 & S3 & S4 --> S5 & S6
```

### Milestone Sequencing

- **Milestone 22 (Active Implementation):** Core Reconsolidation (Zero-Polling, Inline Cleanup, Call-Tree & 2-Interface Telemetry, Isolated `session:agy-ops`, `omp v19.9.1` & `Strata v0.2.48` unlocks), Auto-Decision-First Work Board (`Verify Still Applicable` → `Verify-Before-Merge` + Rewind from `review`/`approved_to_ship`), **2D Spatial Console & Keyboard-First WebUI**, **Unified `mypai@mypai` GNOME 51 Extension** (deleting SNI `tray.py` & swallowing `myinfo`), **Zero-Wait Signal Choreography & Decoupled `0`-LLM BioFeedback**, plus locking the M23/M24 schemas below.
- **Milestone 23 (Plugs into Seams 1–4):** Universal Personal Signal Harvesting (LibreWolf bookmarks, GitHub stars, bodyscale weight/fat/muscle + lossless WellTrack import, multi-track YouTube transcripts, GNOME Wayland screenshots via Strata Elastic Vision, Documents/papers via `xberg`, mobile/watch flash voice notes), Unified Learning/Memory & Non-PII vs. Private Overlay Synthesis, Hook/Guard ROI Optimization Loop (`bench_pipeline_cost.py` + `hillclimb-local`), General Dagu `human.task` Personal Workflows, Custom Starters, and `mypai-web-task`.
- **Milestone 24 (Plugs into Seams 2, 4, 5, 6):** Multi-Zone Realtime Audio (`STT -> [tiny] -> lifeos.talk / agy.talk -> [tiny] -> TTS`), 100% Local Passive Listening & Coaching (`Listen & Coach`, Indigo LED), optional `signal-call-tunnel` WebRTC PCM spike, Strictly Read-Only Principal-Mobile Signal Companion (`signal-cli` `#2206`), and Native Swarms (`agy-swarm` / `omp-swarm`).

---

## 2. Core-Technology Pins, Unlocks & Holds (`2026-12-31` Wave 0)

Curated status summaries refreshed in `submodules/aur-packages/research/*-status-summary.md`:

| Stack Component | Milestone 22 Wave 0 Target | Holds & Key Capabilities Adopted |
| :--- | :--- | :--- |
| **`oh-my-pi` (`omp`)** | **`v19.9.1`** (`19.9.1.r0.ga1f4b25-1`, built & verified) | Drops `libopus` (`etude` pure-Rust); migrates `generate_image`/`speechgen` → `media.enabled`. Unlocks: **`tool_approval_requested` `tool_input` & trigger**, **`ctx.resolveToolApproval(..., { reason })`**, **`tool_call_final` veto**, real `edit` `path`/`paths` (`#25012`), **`compat.supportsArgumentGrammars`**, RPC **`get_context_breakdown` & `compactionBoundaries`**, faster headless/RPC startup, `-p` no wasted summary, safe nested Bash `omp`. Keep `steeringTarget: steer`. |
| **Strata (`strata-engine-git-hip`)** | **`v0.2.48`** (`0.2.48.r0.g0ad1f3d-1`, built & verified) | Snapshot-chain patches verified (`CLEAR_CACHE` `SIGUSR1` intact, `flash_next`, `gfx1030;gfx1100`). Unlocks: **`llguidance` constrained JSON/tool-call token masks** (opt-in Python package decision), **Universal Dynamic Elastic Vision** (desktop-safe tail borrow), **ARCH-15 3-tier session offload** + chunked SSD spill, default-ON `Q4_0` DFlash2/attention/QSA on `gfx1100`, **multi-agent parked-conversation isolation (`#12649`)**, optional `TP=2`/`--layer-split`. |
| **Dagu** | **`v2.32.1`** (**HARD HOLD** before `v3.0`) | `main` forces `/v3` namespaces & drops plaintext `h2c`. Use already-installed `RFC 046` step actions, `handler_on` callbacks, and `human.task` artifact previews. |
| **`ggml` / `llama-cpp`** | **`ggml 1.3.0-1` + `llama-cpp 1.2.0-1`** (Arch `extra` synced) | Watch upstream `ggml v1.4.0` + `llama-cpp v1.3.0` (tagged `2026-12-31`, awaiting Arch `extra`) for `--kv-unified` shared-prefix slots & `VK_ERROR_DEVICE_LOST` recovery on iGPU (`local-tiny`, `local-embedding`, `local-fim`). |
| **`signal-cli` + `libsignal-client`** | **`0.14.11.r25` + `0.109.2-1`** (**HARD HOLD** before `0.110.0`) | `signal-service_159` still pins `0.109.2`. Already live: shared `libsignal` network (`#2206`) & duration-less `sendPinMessage` (`#2203`). |

---

## 3. Upfront Architecture & Trust-Boundary Review (Tier 1 Gate)

1. **Isolated Non-Private `session:agy-ops` Sandbox (M21 Tier 2 P0-2 Resolution):**
   - Runs as a dedicated non-private systemd unit/sandbox (`mypai-agy-ops` profile in `mypai.yml`) with **zero `mounts.private`** (`~/agent-private/lifeos` kernel-unmounted), mounting strictly `dbus-secrets.sock` + `token:peer` (`MYPAI_GATEWAY_TOKEN`).
   - Gateway routes `session:agy-ops` RPC calls over a `0600` runtime socket rather than spawning `agy` inside `lifeos`-mounted `mypai-gateway`, safely unlocking both M22 cloud ops and M24 `session:agy.talk` / `agy-swarm`.
2. **Zero-PII `mypai@mypai` GNOME Shell 51 Extension:**
   - Strictly non-PII over `org.mypai.DesktopBridge` (`led_color`, numeric `ap_count`/`ak_count`/`in_count`/`urgent_count`, `tok_per_sec`, `active_agents`, numeric host RAM/iGPU/dGPU free GiB & %). Zero message text, titles, or tokens ever enter GNOME Shell JS.
   - Native GNOME notification inspection (`Main.messageTray`) checks **only** app/source ID (`gsconnect`) + presence of call notification action (`muteCall`) to report a boolean `phone_call_active` / `call_state` — never reading caller names, numbers, or message text.
3. **Fail-Closed Auto-Decision Floor:**
   - `DecisionEngine` retains its hard Python floor (`risk_level == "high"` can **never** delegate).
   - Work Board `Verify Still Applicable` auto-archives **only** when `status == "obsolete"` AND `confidence == "high"` AND `risk_level != "high"`, logging full evidence and preserving 1-click restore.
4. **Non-PII vs. Private Learning Split:**
   - `mypai` repository & cloud Work Board receive **strictly non-PII abstracted rules/skills** (passing `work_redact.py`).
   - Non-abstractable personal preferences live strictly in `$LIFEOS_CWD/USER/MEMORY/` and a local-only `0600` projected file (`~/.omp/agent/LOCAL_ADDITIONS.local.md`), never loaded in `--cloud`, `--ephemeral`, or `--workflow` runs.
5. **M24 Read-Only Mobile Signal Invariant (Pre-Locked):**
   - Second linked `signal-cli` account is hard send-blocked in `SignalChannel` code; cadence metrics contain zero message text (`$LIFEOS_CWD/USER/STATE/social-signals.jsonl`).

---

## 4. Locked Contracts Across All 6 Seams

### Seam 1 — Zero-Polling Contract, Exception Register & Inline Lifecycle Cleanup

- **Zero Unmarked Polling Rule:** No new steady-state `while True` / `asyncio.sleep` / `setInterval` polling loop may be introduced without an entry in the canonical **Polling Exception Register** in [Naming & Contracts SSOT](../naming-and-contracts.md).
- **14 Eliminated Polling Loops (Event-Driven Replacements in M22):**
  - `desktop/bridge.py`: D-Bus `NameOwnerChanged` (`org.mpris.MediaPlayer2`) + `PropertiesChanged` (`org.mpris.MediaPlayer2.Player`) replacing the `15s` MPRIS poll *(already landed in Wave 0 quick-fix)*; pre-bind UDS socket (`chmod 0o600` before `uvicorn`) eliminating the `0.1s` chmod loop.
  - `gateway/hitl_bridge.py` (`10s`) & `gateway/board_dispatcher.py` (`10s`): Dagu `handler_on.{success,failure,exit}` & pre-gate callbacks (`POST /internal/workflows/hitl/wake`, `POST /internal/board/wake`) + per-run `loop.call_at` stage-timeout `TimerHandle`s.
  - `gateway/sessions.py` (`<=1s` busy-wake + `30s` supervisor): resettable `loop.call_later` inactivity/ceiling timers + `RpcProcessManager` EOF/exit restart callbacks.
  - `gateway/approvals.py` & `asks.py` (`1s` PG slice): single post-register race check + pure `LISTEN request_resolved` `event.wait(timeout=remaining)`.
  - `gateway/mesh_client.py` (`15s`): push frames directly from `OmpMeshClient._reader_loop()` callback; reconnect on EOF / `watchfiles` `daemon.sock`.
  - `gateway/lifecycle.py` (`10s` unconditional tick): **min-heap next-deadline `loop.call_at`** over exact `expires_at` / unread-timeout / silent-hours / DND / meeting timestamps + `watchfiles.awatch` on `PIM/state/latest.json`.
  - `inference/router.py` (`50ms` disconnect poll, `60s` backend probes, `10m` save) & `strata_launcher.py` (`30s` idle clear): ASGI `http.disconnect` race; systemd D-Bus `PropertiesChanged`/`JobRemoved` + passive offline on `ECONNREFUSED`; dirty-flag debounced save; resettable `threading.Timer` for Strata idle clear.
  - LifeOS overlay: disable `observability.ts` `100ms` `statSync` whenever `fs.watch` is active; replace `voice.ts` `40ms` mic poll with PipeWire / `desktop-bridge` event; delete `pulse.ts` `30s` legacy macOS tick; move `OmpHooksBridge.ts` `120s` `SessionTree` sweep to `session_start`/`turn_end`/`session_shutdown`; move `lifeos-cost-aggregation.yaml` (`*/15`) to incremental on `SessionEnd` / nightly.
- **Explicit Polling Exception Register (Documented & Bounded):**
  1. Wall-clock rituals & retention crons (`morning-brief`, `evening-review`, `weekly-review`, `monthly-review`, nightly consolidation/pruning/hygiene, `assay-evals`, `pricing-check`, hourly/nightly DB TTL retention).
  2. External protocols lacking push (`pim-sync-local` `30m`, Signal typing keepalive `10s` strictly while busy, `SSE : keepalive` `25s`, WebUI `ClockStore` `30s` auto-paused when hidden, transient KeePassXC boot unlock wait).
  3. Startup-only crash-safety nets (zero steady-state loop: boot sweep of dead-PID `mypai-rpc-turns/*`, `.tts-tmp`, `*.tmp`, orphaned attachment files, `agy-hook/*.json >24h`, orphaned chat summaries).
  4. Active-only kernel sysfs/proc metrics (`/proc/meminfo`, `/proc/spl/kstat/zfs/arcstats`, `/sys/class/drm/...` polled strictly while `myinfo` top-bar strip is enabled or `HostPanel` is open, auto-paused on screen lock).
- **Inline Lifecycle Cleanup (Zero Orphan Worktrees, Files, or Unbounded Tables):**
  - Unified `BoardService._cleanup_card_resources()` called synchronously on `delete_card`, `merge_cards(source)`, `update_privacy_scope(old_root)`, `replan_fresh`, and `cmd_ship` — removing git worktrees (`--force`), `board/<id>` branches (`-D`), `<local|cloud_work_root>/<card_id>/`, and `principal_message_refs`.
  - Fix dead inline UI session revoke (`db.get_ui_session` + `ui_auth.py`), unlink `_turn_context_file` on turn end/`close_session`, unlink `inbound.py` staged temp files in `finally:`, unlink `OmpHooksBridge.ts` transcript mirrors on `session_shutdown`/`session_clear`/`session_switch`, unlink `bridge.py` tracked attachments on notification close (`force_opened=True`), purge `principal_message_refs` on terminal `approval`/`ask`/`board` states.
  - Add missing retention TTL pruning to `principal_outbound_dedup`, `principal_inbound_dedup`, `principal_informs`, and `local-router` SQLite `request_events` + `daily_aggregates`.

### Seam 2 — Unified Telemetry Call-Tree, 2-Interface Rule & ROI Metrics

- **4 Canonical Root Session Classes:** `interactive-terminal` (incl. `agy-gui`), `workflow`, `chat`, and `realtime-audio`.
- **Single Canonical Turn Identity (`CL-*`):** Retire duplicate `OmpRpcProcess.recent_turns` and fragile `±5s` `overview.py` merge fuzz. `SessionManager.send_session(..., parent_call_id=...)` propagates `parent_call_id` into `.ops` peer calls (`chat → lifeos-ops / agy-ops`), steerable RPCs, hooks, and M24 swarm workers. `agy-hook` keeps `CL-<conversation_id>` as session root and emits per-turn child spans (`CL-<conversation_id>-t<N>`).
- **Recursive Call-Tree API (`GET /ui/telemetry/tree/{call_id}`):** PostgreSQL `WITH RECURSIVE` query over `principal_turn_telemetry` joined fail-soft with `local-router` SQLite `/v1/usage/requests` (keeping `local-inference.slice` 100% PG-independent).
- **Strictly 2 Telemetry Interfaces:** Python Gateway (`principal_turn_telemetry` + recursive Call-Tree + 2-year weekly anomaly alerts) and TypeScript LifeOS (`TranscriptSource.ts`, updating `MemoryReviewer.ts` to use `TranscriptSource.ts` too). Deduplicate shared secret-redaction regexes.
- **ROI / Performance Impact Metrics:** Capture `omp v19.9.1` `get_context_breakdown` + Call-Tree hook/guard/subcall latencies and tokens, surfacing a **Hook & Guard Cost-vs-Catch** breakdown in `#/sessions` and `bench_pipeline_cost.py`.

### Seam 3 — Auto-Decision-First Work Board (`Verify → Merge → Rewind`)

- **Core Principle ("Automated Decision as Default"):** Every routine classification, applicability check, low-risk plan/ship review, and dedup triage runs autonomously via `DecisionEngine` backed by local Strata (`llguidance` when installed) + `omp v19.9.1`, surfacing only uncertain or `high`-risk decisions to the Principal.
- **Verify Still Applicable Gate (`POST /v1/board/cards/{id}/verify-applicable`, `POST /v1/board/verify-all`, `/board verify`):**
  1. *Deterministic pre-check (`0` LLM):* Compare card creation/plan `base_commit_sha`, referenced file paths, and recently `done` cards against repo `HEAD`.
  2. *Read-only verifier (`policy-judge`, `read,grep,glob` only):* Emits strict JSON `{status: "valid" | "partially_valid" | "obsolete", confidence: "high" | "medium" | "low", still_valid_summary, evidence_refs}`.
  3. *Locked auto-decision outcomes:*
     - `obsolete` + `high` confidence → **auto-archive/close** cleanly with full evidence note & 1-click restore (zero inbox spam).
     - `partially_valid` + `high` confidence → **auto-rewrite** card description with still-valid scope + append verification note, keeping the card in its current lane (`backlog` or `ideas`).
     - `medium` / `low` confidence → **annotate arguments found & park** (`paused-in-review`) for a 1-tap Principal decision.
- **Verify-Before-Merge Pipeline & Real Merge Callback:**
  - `board-dedup-triage.yaml` (and UI `Verify All` → `Dedup/Merge`) runs applicability verification **first**, then embeds/dedups only surviving cards.
  - `board:dedup` asks carry a real execution callback so approving merges atomically via `merge_cards()`, with a side-by-side **Target vs. Source** rationale view and 1-key `Swap Target ↔ Source` toggle in UI/Signal.
- **Rewind from Implemented / Ship-Ready (`review` or `approved_to_ship`) → `planning`:**
  - Extends `request_changes` / `replan` to accept both `review` AND `approved_to_ship` (cancelling pending `ship-serial` dispatch cleanly).
  - Modal presents **two explicit locked modes** (`1 · Replan Fresh` = immediately deletes old worktree & `board/<id>` branch via `_cleanup_card_resources()` and starts clean from `main` vs. `2 · Extend on Branch` = preserves existing diff/worktree as base and plans additions on top) + auto-focused optional note (`Enter` = confirm, `Esc` = cancel).

### Seam 4 — Universal Personal Signal Ingestion & Unified Learning/Memory (Schemas Locked Now, Implemented M23)

- **Hybrid Pluggable Ingestion Architecture:**
  - Non-PII ingestion engine, source adapters, and Dagu DAGs live in `mypai`; all personal/private state and dedup ledger live strictly locally in `$LIFEOS_CWD/USER/STATE/signal-ingest-ledger.db` (keyed by `(source_type, canonical_uri_or_hash)`, zero duplicates/churn) and `$LIFEOS_CWD/USER/{STATE,MEMORY/KNOWLEDGE}/`.
  - **Zero-Polling Trigger Split:** `inotify`/`watchfiles` for local filesystem sources (GNOME Wayland screenshots folder → Strata Elastic Vision, Documents/papers folder → `xberg`, bodyscale log → `body.jsonl`, `~/device/inbox/` flash voice notes → `VoiceNoteRouter`); nightly off-peak Dagu batch for external/DB sources (LibreWolf `places.sqlite` read-only snapshot, GitHub stars, multi-track YouTube transcripts configured in `$LIFEOS_CWD/USER/CONFIG/youtube-tracks.yml`: `medical-evidence` with literature re-check, `mental-health-habits`, `body-training`, `bio-science-frontier`).
  - **Unified Body State (`$LIFEOS_CWD/USER/STATE/body.jsonl`):** Single JSONL schema shared across M22 BioFeedback (`0–5` body/pain), M23 bodyscale (`weight_kg`, `body_fat_pct`, `muscle_mass_kg`), and lossless WellTrack import.
- **Unified Learning, Memory & Non-PII Split:**
  - **`mnemopi`** stays strictly for **per-repo coding recall** (code facts/symbols, not Principal preferences).
  - Behavioral corrections & friction across **all** harnesses (`omp`, `lifeos`, `principal-chat`, `agy` via `TranscriptSource.ts`) feed **one local LifeOS nightly synthesis** (retiring fragmented chat-only friction & `MemoryReviewer` `~/.claude/projects` drift) that routes:
    - **Non-PII / Abstractable** → Work Board `ideas` card targeting `mypai` (`skills/`, `omp/agent/prompts/`, `AGENTS.md`).
    - **Personal / Non-Abstractable** → strictly host-local `0600` private overlay (`$LIFEOS_CWD/USER/MEMORY/` + projected `~/.omp/agent/LOCAL_ADDITIONS.local.md`), never entering `mypai` git or cloud harnesses.

### Seam 5 — 2D Spatial Console, Conflict-Free Keymap & Unified `mypai@mypai` GNOME 51 Extension (Approved Mockups: Boards 1–2)

- **2D Spatial Slide Matrix:**
  - 5 primary rows stacked vertically (`Sessions` ↑ **`Chat` (home)** ↓ `Board` ↓ `PIM+Bio` ↓ `Host`), sliding ↑/↓ with GPU-composited `translate3d` animations and pre-rendered primary views (`<16 ms` switch).
  - Horizontal depth per row (`Main → Detail → Deep Fullscreen`, sliding ←/→): `Sessions → Live / Weekly`, `Chat → Attention Inbox → Detail`, `Board → Card Detail (remembered sub-tab across cards!) → Fullscreen Diff/Plan`, `PIM+Bio → Detail`, `Host → Sub-Tab`.
  - **Half-GUI vs. Full-GUI (User-Configurable Default & Live Toggle):** Right-docked `50%` monitor width flush under GNOME top bar (1 half-page visible; drilling deeper flips right, stepping back flips left) ↔ Full-GUI `100%` (2 adjacent half-pages side-by-side; switching rows restores remembered right half unless following a detail link).
  - **Zero Stray Flat Inputs, Focus Halo & Searchable `/hotkeys` Modal:** Search focuses only on `/` (or click); zero flat decision-note text inputs on cards (all note-bearing actions pop a fast modal where `Enter` = confirm with no note, `Esc` = cancel); clustered action buttons (`Edit`, `Verify`, `Merge`, `Park`, `Replan`, `Ship`); configurable **Focus Halo** (`Alt+Shift+H`); **`?` / `/hotkeys`** opens an **always-available searchable Hotkeys & Usage Modal** from any slide/view with auto-focused instant search across every shortcut chord, action label, and usage description (`Esc` closes cleanly).
- **Reconsolidated Zero-Conflict German ISO QWERTZ Keymap:**
  - **7 Always-On Global Desktop Hotkeys (native `mypai@mypai` `Main.wm.addKeybinding`):**
    1. **`Super + Shift + <`** *(produces `>`, bound as `["<Super>greater", "<Super><Shift>less"]`)* — **Central MyPAI Key:** Toggle `<30 ms` Quake Console (last state)
    2. **`Super + Shift + A`** — Open Quake Console → Attention Inbox
    3. **`Super + Shift + Y`** — Toggle Half (`50%`) ↔ Full (`100%`) Console *(or Open Full Browser)*
    4. **`Super + Shift + S`** — Interactive Screen Capture (`mypai-capture`)
    5. **`Ctrl + Alt + Space`** — Voice 1: Dictate, Clean & Paste
    6. **`Super + Shift + E`** — Voice 2: Quick Voice Note
    7. **`Super + Shift + C`** — Voice 3: Live Voice / Audio Dock
    *(Retires old `Super+Shift+{W,D,X}` browser-opening globals; `Q` remains unbound.)*
  - **In-App Console & WebUI Hotkeys (Zero LibreWolf `Alt+1..8`/`Alt+D`, Browser `Alt+←/→`, or Readline `Alt+F` Conflicts):**
    - `Alt+Shift+W/S` *(or `Alt+Shift+↑/↓`)* vertical rows · `Alt+Shift+A/D` *(or `Alt+Shift+←/→`)* horizontal depth/focus · `Alt+Shift+1..5` direct row jump · `Alt+Shift+F` *(or `f`)* Half↔Full toggle · `Alt+Shift+H` Focus Halo toggle · `Tab` Left↔Right pane focus · `/` search · `?` `/hotkeys` · `i` focus composer · `↑`/`↓` + `w`/`s` + `j`/`k` move Focus Halo · `1`–`5` remembered sub-tabs / Ask options · **`a`** unified Approve/Promote/Ship · `x` Deny/Dismiss · `e` Detail/Edit · `d` Discuss · `v` Verify (`Shift+V` Verify All) · `m` Merge · `p` Park/Resume · `r` Replan · layered `Esc`.
- **Unified `mypai@mypai` GNOME Shell 51 Extension (Retiring `mypai-dropdown@mypai` & SNI `tray.py`):**
  - Single right-side top-bar cluster: `[optional myinfo: CPU% · RAM free GiB · iGPU free GiB · dGPU free GiB]` `|` `[MP LED · live tok/s · active agents · AP/AK badges]` (GSettings toggle `show-myinfo`, default `true`).
  - **Reclaimable-Free Memory & Inverse Color Scale:** Host RAM = `MemAvailable + reclaimable ZFS ARC (size - c_min)`; iGPU & dGPU = remaining GiB; colored strictly by **% remaining** (`>30%` calm neutral/teal, `15–30%` amber, `<=10%` rose alert).
  - **Native GNOME Shell Superpowers:** Mutter/Clutter right-docked `50%` & `100%` Quake geometry + animations, native `Main.wm.addKeybinding` for `Super+Shift+<`, and native `Main.messageTray` non-PII GSConnect incoming-call detector (solving real call detection cleanly without D-Bus hacks).

### Seam 6 — Zero-Wait Signal Choreography & Decoupled `0`-LLM BioFeedback (Approved Mockups: Boards 3–4)

- **Zero-Wait Signal Response Choreography:**
  - Drop the `2.5s`/`8s` text coalescer lag on plain inbound text (keep a tiny `1.5s` grace strictly on bare attachment-only drops).
  - **`0ms`:** Send `✓✓` read receipt + native typing indicator + start turn immediately.
  - **`t = 3.0s`:** Send **single minimal editable `⏳` bubble** only (no `"Working…"` text).
  - **`t = 8.0s`** (extended reasoning without tool call): Edit in-place → **`⏳ Thinking…`**.
  - **Tool execution:** Edit in-place → **`⏳ <tool>: <concise target>`** (throttled `>= 2s`).
  - **Mid-turn steer:** Instant **`👀`** reaction on Principal's steer message; keep editing the **same** `⏳` bubble.
  - **Completion:** Edit the final answer **in-place** directly onto the `⏳` bubble (`0 DELETED`; only fall back to chunked follow-up if exceeding Signal's 3,500-char edit limit).
  - **Quiet Post-Reply Pending-Decisions Micro-Notice:** When unread `AP-`/`AK-`/Board gates exist after a reply finishes, send ONE `noUrgent` 1-line second notice (`📋 Waiting: 3 approvals · 4 questions · 1 review — /update or /approve`), throttled so it repeats only when counts change or `15m` elapse.
  - **Signal Hygiene:** Persist stepper/deny-note/2m-edit UX state cleanly across restarts, parse inbound `editMessage`/`remoteDelete`, and consolidate progress-bubble promotion into one helper on `SignalChannel`.
- **Decoupled `0`-LLM BioFeedback & Bodyscale:**
  - Never interleaved as interactive chat agent Q&A.
  - **Signal:** Scheduled/on-demand `/bio` native 1-tap Poll/reaction card (`Mind ±3`, `Body 0–5`) + compact `0`-LLM shorthand (`/bio +2 b1 neck slept well`) + voice-note structured `tiny` parse (`"weight 78.4 fat 14.2"` → `✅` confirm).
  - **WebUI / Console (`#/bio`):** 14-day Mind/Body/Weight trend strip (`All | Mind | Body | Scale`), 1-keystroke `±3` Mind ramp (zero excluded, Focus Halo), `0–5` Body/Pain selector + region chips, and Bodyscale quick-log (`kg`, `fat%`, `muscle%`) writing directly to `$LIFEOS_CWD/USER/STATE/body.jsonl`.

---

## 5. Milestone 22 Wave Topology & Disjoint File Ownership

### Wave 0 (`M0` — Single-Threaded Baseline, Already Partially Landed)

- Install built **`oh-my-pi-git` `19.9.1`** & **`strata-engine-git-hip` `0.2.48`** packages + commit `submodules/aur-packages` pointer (updated 5 summaries + regenerated patches/PKGBUILDs).
- Commit verified **Wave 0 Quick-Fixes** (`/` commands in `steer`/`follow_up`, GSConnect false `ringing` fix, event-driven MPRIS + Tauon priority + Gateway `desktop_music`/`mic_recording` forwarding, dropdown focus/retract wiring, `omp v19.9.0` `media` config migration).
- Land shared DB migration `018_phase22_m0.sql` (recursive Call-Tree indexes, Signal durable UX state table, Work Board `applicability_json` / `plan_base_commit_sha` columns, dedup TTL indexes) + copy approved FigCraft boards into `docs/images/phase22/` + create `docs/milestone22-changes.md`.
- Run `make all && make docs` and commit spotless `HEAD` before opening a fresh `/swarm` Coordinator session.

### Wave 1 — Parallel Core Reconsolidation (`workspace: "share"`, 4 Disjoint Workers)

| Track | Model | You Own (Strict Disjoint Scope) | Do NOT Touch |
| :--- | :--- | :--- | :--- |
| **`W1-A`: Zero-Polling & Inline Cleanup (Gateway + Router + Strata)** | Neon High | `src/mypai/gateway/{hitl_bridge,board_dispatcher,lifecycle,sessions,approvals,asks,mesh_client,ui_auth,db}.py`, `src/mypai/inference/{router,strata_launcher}.py`, `workflows/dagu/base.yaml`, `workflows/dagu/dags/{plan,build,verify,intake,ship}*.yaml`, matching unit tests | `web/*`, `desktop/*`, `board.py`, `inbound.py`, `channels/signal.py`, `omp/*` |
| **`W1-B`: Call-Tree Telemetry, 2-Interface Cleanup & `omp v19.9.1` Hooks** | Neon High | `src/mypai/gateway/{telemetry,rpc_session_base,overview}.py`, `src/mypai/gateway/routes/{telemetry,sessions}.py`, `src/mypai/rpc/process.py`, `src/mypai/cli/agy_hook.py`, `src/omp-extensions/{OmpHooksBridge,PrincipalIoExtension}.ts`, `src/omp-lifeos-overlay/LIFEOS/TOOLS/{MemoryReviewer,lib/TranscriptSource}.ts`, `src/omp-lifeos-overlay/LIFEOS/PULSE/{pulse,Observability/observability,VoiceServer/voice}.ts`, matching tests | `web/*`, `desktop/*`, `board*.py`, `inbound.py`, `mypai.yml` |
| **`W1-C`: Auto-Decision Work Board (`Verify → Merge → Rewind` + Inline Cleanup)** | Neon High | `src/mypai/gateway/{board,board_db,board_schemas,decisions}.py`, `src/mypai/gateway/routes/board.py`, `src/mypai/cli/board_stage.py`, `omp/agent/prompts/board-verify-applicable.md` *(new)*, `workflows/dagu/dags/board-dedup-triage.yaml`, matching tests | `web/*`, `desktop/*`, `inbound.py`, `sessions.py`, `telemetry.py` |
| **`W1-D`: Isolated Non-Private `session:agy-ops` Sandbox + `llguidance`/`omp` Config** | Neon High | `mypai.yml`, `config/gateway.yml`, `omp/agent/models.yml`, `src/mypai/gateway/open_loops.py` wiring in `src/mypai/gateway/pim.py`, `workflows/dagu/dags/lifeos-cost-aggregation.yaml`, matching tests | `web/*`, `desktop/*`, `board.py`, `inbound.py`, `telemetry.py` |

### Wave 2 — Parallel Desktop, 2D Spatial Console & Signal/BioFeedback (`workspace: "share"`, 3 Disjoint Workers)

| Track | Model | You Own (Strict Disjoint Scope) | Do NOT Touch |
| :--- | :--- | :--- | :--- |
| **`W2-A`: Unified `mypai@mypai` GNOME 51 Extension + Host Reclaimable Metrics (Delete `tray.py` & `mypai-dropdown@mypai`)** | Neon High | `desktop/gnome-extension/mypai@mypai/*` *(new)*, delete `desktop/gnome-extension/mypai-dropdown@mypai/` & `src/mypai/desktop/tray.py`, `src/mypai/desktop/{bridge,inspector,shortcuts,hotkey_setup,dropdown}.py`, `mypai.yml` `host_install` update (Coordinator-merged if needed), matching tests | `web/*`, `src/mypai/gateway/*` |
| **`W2-B`: 2D Spatial Console, Keyboard-First WebUI, Zero-Flat-Input Modals, Searchable `/hotkeys` Modal & `#/bio` 1-Keystroke Ramp** | Helium High / Flash | `web/src/**`, `web/tests/**` (2D slide engine, right-docked Half/Full toggle, Focus Halo, remembered Board sub-tab, modal confirm-with-optional-note, Replan Fresh/Extend modal, Merge Target vs. Source modal, always-available searchable `/hotkeys` (`?`) modal filtering chords & usage text, `#/bio` 1-keystroke ramp + Bodyscale quick-log, `#/sessions` Call-Tree + ROI breakdown) | `src/mypai/*`, `desktop/*`, `docs/*` |
| **`W2-C`: Zero-Wait Signal Choreography, Steer Edit-In-Place, Quiet Pending Notice & `0`-LLM Signal BioFeedback** | Neon High | `src/mypai/gateway/{inbound,chat,biofeedback,delivery}.py`, `src/mypai/gateway/channels/{base,signal}.py`, `src/mypai/gateway/routes/{chat,principal_io}.py`, `src/mypai/gateway/slash_commands.py`, matching tests | `web/*`, `desktop/*`, `board.py`, `telemetry.py` |

### Wave 3 — Closing Gate, Test Quality & Gate-Speed Audit, Tier 2 Security-Arch Audit & Deep Docs Sync (Coordinator Only)

1. Coordinator merges Waves 1–2, updates `docs/milestone22-changes.md`, verifies **zero legacy residue** (below), runs `make all && make docs`.
2. **Test Quality & Gate-Speed Audit (`make all` & `make docs`):**
   - Audit `tests/` & `web/tests/` to prune obsolete/duplicate/mock-only tests that no longer test real behavior, and eliminate real-wall-clock sleeps/timeouts in unit tests (M0 `--durations=25` baseline culprits: `test_hotkey_setup_install_dry_run_status_idempotent_remove` `28.2s`, `test_local_pim.py` doctor tests `15.0s` + `5.0s`, `test_chat_turn_timeout_surfaces_actionable_delegation_message` `10.1s`, and `2.0s` timeout tests).
   - Speed up the CI/local gate in `Makefile`: enable parallel `pytest -n auto` (`115.6s` → `46.1s` out of the box, `<15s` target after fixing slow tests), disable unused system-site-packages pytest plugins on startup, and skip redundant `buildenv` reinstalls inside `make docs` when `.venv/bin/mkdocs` already exists (`~17s` → `~4.4s`).
3. **Tier 2 Read-Only `security-arch-auditor` Gate:** Audits isolated `session:agy-ops` sandbox (zero private mounts), zero-PII `mypai@mypai` GNOME extension & notification call check, Auto-Decision `high`-risk floor, Zero-Polling Exception Register compliance, clean naming & file placement, and full legacy deletion.
4. Live upgrade via Principal Gateway `POST /v1/system/upgrade` (`target="all"`), live field verification of `Super+Shift+<`, `myinfo` toggle, 2D Console, Signal `⏳` choreography, and cumulative **`Milestones 0 → 22`** regression gate.
5. Deep Documentation Update & Restructure Run consuming & deleting `docs/milestone22-changes.md`, archiving this spec to `docs/archive/`, updating [History](../history.md) & [Backlog & TODO](../todo.md), and verifying remote GitHub Actions CI green.

---

## 6. Mandatory Legacy Deletion Checklist (Step 3 → 4 Gate)

Every item below MUST be deleted cleanly inside its replacing track (zero backward-compatibility shims):

- [ ] `src/mypai/desktop/tray.py` (SNI notification applet — replaced by unified `mypai@mypai` GNOME 51 extension)
- [ ] `desktop/gnome-extension/mypai-dropdown@mypai/` (replaced by `desktop/gnome-extension/mypai@mypai/`)
- [ ] Legacy 3 separate desktop browser-launch globals (`Super+Shift+{W,D,X}` in `shortcuts.py` / `hotkey_setup.py`)
- [ ] Old `2.5s`/`8s` Signal plain-text coalescer timers in `inbound.py` + duplicate Signal progress-bubble promotion code in `inbound.py` vs. `chat.py`
- [ ] `OmpRpcProcess.recent_turns` duplicate turn store + `overview.py` `±5s` merge fuzz heuristics
- [ ] Flat `Decision note` text input box in `web/src/components/BoardInspectorPane.svelte` (replaced by modal confirm-with-optional-note)
- [ ] All 14 eliminated steady-state polling loops (replacing with event-driven hooks/signals/min-heap `call_at` per Seam 1)
- [ ] Legacy `pulse.ts` `30s` macOS menubar tick & `observability.ts` redundant `100ms` `statSync` when `fs.watch` is active
- [ ] Stale `MemoryReviewer.ts` `~/.claude/projects`-only scanner (unified onto `TranscriptSource.ts`)

---

## 7. Closing Verification Criteria

- `make all && make docs` passes with `0` errors and `0` MkDocs warnings.
- Tier 2 `security-arch-auditor` returns `PASS` with `0` open `P0`/`P1` findings.
- Zero unmarked polling loops remain; every remaining timer is listed in [Naming & Contracts SSOT](../naming-and-contracts.md).
- Work Board `DELETE`, `merge`, `ship`, `scope-change`, and `Replan Fresh` leave **zero** orphaned worktrees, branches, or `<work_root>/<card_id>/` directories.
- Live verification confirms `Super+Shift+<` toggles `<30 ms` right-docked Half-GUI Console, `Alt+Shift+F` toggles Full-GUI, `mypai@mypai` displays reclaimable-free RAM + inverse-colored iGPU/dGPU GiB + live tok/s, Signal replies execute at `0ms` with minimal `⏳` at `3s` → edit-in-place `(edited)` answer + quiet pending-decisions notice, and `/bio` logs to `body.jsonl` with `0` LLM calls.
