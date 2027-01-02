# Milestone 23 Design Spec & M23–M24 Unified Target Architecture

> **Status:** Locked via `/grill-me` (`2027-01-01`) + Pre-Swarm Architecture & Entry-Point Audit (`2027-01-02`). Incorporates the Start-of-Milestone Live Telemetry Health Check, full repository layout & naming reconsolidation, single `bin/mypai` control-plane CLI (zero raw HTTP in Dagu workflows), engine-agnostic `bin/local-stt` & `bin/local-tts`, cryptographic 8-token local-vs-cloud boundary (central middleware policy table), 4-layer automated Console/WebUI/GNOME E2E harness + open-source OKLCH design-system styling pass, unified `/ui/preferences` facade, real-`$HOME` path-symmetric storage & `agent-private/{lifeos,pim,workboard}` split, Gateway-only PIM vault (pure Python IMAP/CalDAV/CardDAV + thin `mypai pim` client), settle-down/batched Universal Personal Signal Ingestion (absorbing `syncthing.py` + cleaning accidental whole-`~/device` Syncthing share), GNOME `mypai@mypai` smooth `Bauchbinde` lower-third banner, `local-fim` pause + iGPU STT/TTS benchmark, and the 6-channel `AudioIntentRouter` seam into Milestone 24. *(LibreWolf/Chrome browser bookmark & interaction control is cleanly deferred to Milestone 24 pending a unified LibreWolf + Chrome extension design.)*

---

## 1. Unified Target Architecture (M23 → M24)

```mermaid
flowchart LR
    S1["1. Repo Layout & Naming<br/>src/{webui,gnome-extension,diff-renderer},<br/>mypai-console, workflow_human_gate"]
    S2["2. 8-Token Security & PIM Vault<br/>admin-cloud/peer-cloud, sole GW PIM,<br/>Read/Draft/Move/CardDAV"]
    S3["3. 4-Layer E2E & OKLCH UI<br/>Playwright/axe + GTK4 + GNOME,<br/>Host | Presence+Config, 4-Tab Card"]
    S4["4. Path-Symmetric Storage & Ingest<br/>agent-private/{lifeos,pim,workboard},<br/>Settle/Batch Media, Learning & ROI"]
    S5["5. Host Desktop Control Plane<br/>Bauchbinde Banner, MPRIS+,<br/>Desktop Deduplication"]
    S6["6. 6-Channel Audio Seam & iGPU<br/>local-fim off, iGPU STT/TTS bench,<br/>AudioIntentRouter -> M24 Realtime"]

    S1 --> S2 & S3
    S2 --> S4 & S5
    S3 & S4 & S5 --> S6
```

### Milestone Sequencing

- **Milestone 23 (Active Implementation):**
  - **Wave 0 (`M0` + `M0.5` Pre-Swarm):** Steerable local real-`$HOME` `omp` storage/ZFS inventory, clean repo directory reconsolidation, atomic `mypai-dropdown` → `mypai-console` & `dagu_hitl` → `workflow_human_gate` renames + "Quake" purge, extracting shared `src/mypai/cli/principal_io.py`, splitting the 107 KB `routes/ui.py` monolith into `routes/ui_{shell,board,sessions,host}.py`, landing `019_phase23_m0.sql`, disabling `local-fim` + Zed Chat/manual-FIM example config, **single `bin/mypai` Control-Plane CLI** (`mypai {inform,ask,approval,chat,board,workflow,pim,presence,system,pricing,lifeos}`, retiring 7 fragmented wrappers and eliminating ALL raw HTTP calls in Dagu workflows), engine-agnostic `bin/local-stt` & `bin/local-tts` renames, canonical `src/mypai/privacy.py`, and fixing 3 live audit bugs (`biofeedback.ts` swapped WellTrack IDs, `Inference.ts` `X-MyPAI-Parent-Call-Id`, `LocalTranscribe.ts` `"stt"`).
  - **Wave 1 (Foundations, E2E Harness, Storage/PIM Vault & Unified Live Visibility):** 4-layer GUI/Console/GNOME E2E test harness (Layers 1–3 in local `make e2e` + GitHub Actions CI; Layer 4 local Arch host `make gnome-e2e`; in-process ASGI mock Gateway fixture for CI), central middleware `cloud_restricted` 8-token route policy + shared `/v1`↔`/ui` Board/Host handlers, Gateway sole PIM secret vault (pure Python IMAP/CalDAV/CardDAV read/detail/draft/move + `POST /v1/pim/sync`, shrinking `mypai pim` to a thin Gateway client and removing `PIM_*` secrets from Dagu/agent sandboxes), `~/agent-private/{lifeos,pim,workboard}` + symmetric mount bundles, **Unified Live Visibility (`mypai-gateway` first-class Roster entity + `GatewayLlmRunner` wrapping `RouterClient` + RAM-only `LiveCallRegistry` keeping Postgres strictly numeric + full Dagu `omp-call`/`agy-call`/`llm-call` live streaming parity)**, and Telemetry/ROI/Dagu-`tiny` fixes.
  - **Wave 2 (UI Overhaul, Host Desktop Control Plane, Personal Ingestion & Audio Seam):** Test-guarded Console/WebUI UX + open-source `ui-design-system` OKLCH styling overhaul (`<logo> Chat Board PIM Sessions Host`, `F1–F5`/`Alt+1..5`, composer `PgUp`/`PgDn`, separate collapsed `Shipped` vs. `Parked`, 4-subtab Work Card Detail with Current/Next/Duration header, `Host | Presence & Config` split backed by one unified `GET/PATCH /ui/preferences` Gateway facade), `mypai-desktop-bridge` Host Control Plane (smooth click-through `Bauchbinde` lower-third banner over `org.mypai.DesktopBridge` D-Bus, enhanced multi-player/auto-launch MPRIS, desktop deduplication), Settle-Down + Anti-Spam Batched Personal Signal Ingestion (**absorbing `gateway/channels/syncthing.py`**: live `watchfiles` strictly on instant drop roots `~/device/*/audionotes` + `~/device/inbox`, scheduled Dagu `mypai ingest scan` for bulk/archive roots) + Unified Learning/ROI (`LOCAL_ADDITIONS.local.md`, `human.task` templates & custom `mypai chat starter` rituals), 6-channel `AudioIntentRouter` (shared `desktop/audio_capture.py` + 0-LLM fast-path + `GatewayLlmRunner` + declarative `CHANNEL_POLICY` for Channels 1, 2, 4, 5), and iGPU STT/TTS speedup benchmark.
  - **Wave 3 (Closing Gate):** Tier 2 `security-arch-auditor`, full `make all && make docs && make e2e`, live upgrade via `POST /v1/system/upgrade`, host Syncthing running-config cleanup (removing accidental parent `~/device` whole-dir share overlapping its 5 child shares), cumulative `Milestones 0 → 23` regression gate, **live Work Board consolidation & end-to-end card ship dogfooding**, Deep Docs Sync (incl. `naming-and-contracts.md` Glossary & Entry Points diagrams), and remote CI check.
- **Milestone 24 (Plugs Directly Into Seams 2, 5, 6):**
  - Full Realtime Voice (`ChatAudioDock` Channel 3 using M23 iGPU STT/TTS findings) & 100% Local Passive Listening/Coaching (Channel 6, Indigo LED + `Bauchbinde` cues).
  - Strictly Read-Only Principal-Mobile Signal Companion (`signal-cli` `#2206`, `social-signals.jsonl`).
  - Unified Browser Interaction & Bookmark Control (LibreWolf + Chrome browser extension and/or headed CDP/Playwright + `mypai-web-task` — cleanly deferred from M23 until extension architecture is chosen) & Incoming Email Triage/Send Pipeline (local Sieve mechanical tagging → Gateway CardDAV/context augmentation → Judge/Approval → SMTP send).
  - Native Swarms (`agy-swarm` / `omp-swarm`) & deferred hygiene (`40-sandbox-sudo.rules`, upstream `ggml v1.4.0`/`llama-cpp v1.3.0`).

---

## 2. Upfront Architecture & Trust-Boundary Review (Tier 1 Gate)

1. **8-Token Cryptographic Local-vs-Cloud Split (`src/mypai/gateway/role_auth.py`):**

   - Adds two cloud-scoped tokens with `cloud_restricted: bool = True`: **`token:admin-cloud`** (`antigravity-gui`) and **`token:peer-cloud`** (`session:agy-ops` and cloud Dagu workers), alongside existing local `token:admin`, `token:coordinator`, `token:peer`, `token:limited` (`cloud_restricted=True`), `token:dagu-internal`, and `token:desktop-bridge`.
   - Server-side cryptographic enforcement (zero spoofable headers) via a **central declarative Route Policy Table in `RoleBearerAuthMiddleware`** (fail-closed before handlers run, plus row-level filtering on mixed routes):
     - Any `cloud_restricted` token is denied (`403`) at middleware on all `/v1/pim/*` routes, denied (`403`) on `private_required` Board card detail/mutation, filtered out of `GET /v1/board/cards`, and sees private chat previews/private cards redacted out of `GET /v1/overview`.
     - `token:limited` is denied (`403`) at middleware on `GET /v1/overview`.
2. **Gateway as Sole PIM Secret Vault (Zero Secrets in Agent/Dagu Sandboxes):**

   - `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` live **exclusively** in `mypai-gateway` (deleted from `mypai-dagu-local`, `mypai-dagu-cron`, and `local-lifeos` in `mypai.yml`).
   - Gateway is the **single PIM runtime** (pure Python IMAP/CalDAV/CardDAV inside `gateway/pim*.py`, owning `~/agent-private/pim/` + `latest.json` + `POST /v1/pim/sync`); `mypai pim` (`cli/local_pim.py`) becomes a **thin Gateway client** (zero `himalaya`/`khal`/`khard` binaries or secrets needed in Dagu or agent sandboxes).
   - M23 exposes strictly **reversible & read-only** Gateway PIM operations to local roles (`admin`, `coordinator`, `peer`): sync trigger, read/list/detail-read mail, IMAP draft creation, folder move/flag, and slim CardDAV/CalDAV read/upsert. External SMTP `send_mail` and permanent deletes are **not** wired in M23 (deferred to M24's Sieve → Augment → Judge/Approval pipeline).
3. **Symmetric Path-Identical Mount Tiers (`mypai.yml`, verified via `pid:1725998` real-`$HOME` ZFS inventory):**

   - **Private Tier (mounted whenever `~/agent-private/lifeos` is mounted, at identical host ↔ sandbox paths):** `~/agent-private/{lifeos,pim,workboard}`, `~/private` (`rw`), `~/public` (`rw`, native ZFS `dpool/data/public`), `~/picture` (`rw`, incl. `Bildschirmfotos` & `fun`), `~/document` (`rw`), `~/download` (`rw`, native ZFS `dpool/data/download`), and `~/device` (`rw`, device-first Syncthing roots `dot/*`, `flash/*`, `inbox/`, `power/music -> ../../public/music`).
   - **Cloud / Shared Tier (zero private mounts):** `~/agent-shared`, `~/public:ro` (where needed), `/data/public/machine-learning:ro`.
   - **Host-Only Tier (`mypai-desktop-bridge` exclusively):** GNOME/Mutter, MPRIS, `Bauchbinde`, XDG portal screenshots, and privileged ephemeral workers (`~/.librewolf` access deferred to M24 pending LibreWolf+Chrome extension design).
4. **Additional Security Audit Fixes (`ed9a714`) & Elevated Local Runner Profile:**

   - `DaguReverseProxy` `Location` header confinement (`dagu_proxy.py`, mirroring `rewrite_pulse_location()`).
   - `POST /ui/login` in-memory brute-force backoff (`5` failures → `30s`).
   - `start_new_session=True` + `os.killpg` on timeout in `system_ops.py:_run_cmd` and `media_client.py` `xberg`.
   - Retire or register `pulse.ts` `5m` `CloudPager.ts` & `1h` memory timers in the Polling Exception Register.
   - Strip `tests/` from `mypai-git` `PKGBUILD` and `mypai.yml` runtime copies, and include `src/gnome-extension/` in `PKGBUILD`.
   - Add 4th pre-declared `PRIVILEGED_PROFILES` entry **`hotrun-omp-real-home`** (`src/mypai/privileged_profiles.py` + `system_ops.py` + `skills/sandbox-ctl/SKILL.md`): behind SHA-256 TOCTOU + `HIGH-RISK` Principal approval, spawns a one-time **100% local Strata `omp`** session via `sandbox-ctl hotrun --all-access` registered on `daemon.sock` / `#/sessions` (steerable locally; never streams raw private `$HOME` filenames to cloud callers).

---

## 3. Locked Contracts & Architectural Decisions

### 3.1 Repository Directory Layout & Naming Reconsolidation (`M0`)

| Old Path / Identifier | New Canonical Path / Identifier | Notes |
| :--- | :--- | :--- |
| `web/` | `src/webui/` | Keeps `src/webui/tests/` colocated with its `package.json`; updates `Makefile`, `mypai.yml`, `PKGBUILD`, `.gitignore` |
| `workflows/dagu/` | `config/workflows/` | Engine-agnostic config path; deploys to `~/.config/dagu/` at runtime; deletes `workflows/` |
| `desktop/gnome-extension/mypai@mypai/` | `src/gnome-extension/` | Flat in repo; `host_install` & `PKGBUILD` install as `.../mypai@mypai/`; deletes `desktop/` |
| `tools/diff-renderer/` | `src/diff-renderer/` | Shipped runtime code; updates `bin/render-diff-html` & `PKGBUILD` |
| `tools/benchmarks/` | `benchmarks/` | Offline eval/benchmark lab scripts at top level |
| `tools/test-pg.sh` | `tests/test-pg.sh` | Test harness runner; deletes `tools/` completely |
| `tests/*.py` + scattered TS tests | `tests/{unit,contracts,pg,e2e,ts}/` | Centralizes Python, PG, E2E (`webui/`, `console/`, `gnome/`), and non-WebUI TS tests (`omp-extensions`, `omp-lifeos-overlay`) |
| `.zshrc` & `types/` | `config/shell/zshrc` & `src/omp-extensions/types/` | Deletes stray root `.zshrc` and top-level `types/` |
| `mypai-dropdown` / `org.mypai.Dropdown` / `gnome-webview` | `mypai-console` / `org.mypai.Console` / `console` | Full atomic rename across `bin/`, `src/mypai/desktop/console.py`, `mypai.yml`, `org.mypai.Console.desktop`, `source_channel="console"`; purges all "Quake" labels everywhere (max 1 historical note in `docs/user-guide.md`) |
| `dagu_hitl` | `workflow_human_gate` | Plain-English `DecisionEngine` kind across code, `config/gateway.yml`, SQL migration, and docs |
| `config/zed/settings.fim.json` | `config/zed/settings.example.json` | Full Local Chat (`local-inference` → `chat`, `x-client-id: zed`) + `agent` config + optional `"mode": "manual"` FIM snippet |
| `bin/sherpa-stt-ctl`, `bin/kokoro-ctl` | `bin/local-stt`, `bin/local-tts` | Engine-agnostic 1:1 naming matching `local-stt.service`, `local-tts.service`, and `bin/local-router` |
| `bin/principal-{inform,ask,approval}`, `bin/board-stage`, `bin/lifeos-{signal-harvest,state-prune}`, `bin/local-pim` | Single **`bin/mypai`** Control-Plane CLI (`src/mypai/cli/mypai_cli.py`) | One typed CLI (`mypai {inform,ask,approval,chat,board,workflow,pim,presence,system,pricing,lifeos,ingest}`) — eliminates all raw HTTP calls in Dagu workflows & skills; `base.yaml` exports `PRINCIPAL_GATEWAY_URL` once |
| 6 drifting private-path regex copies | `src/mypai/privacy.py` | Single canonical private-path guard SSOT imported by workflows, board, media, RPC, and system ops |
| `routes/ui_chat.py` | `routes/ui_shell.py` | Accurate name (serves shell/overview/attention/SSE/actions while `/ui/chat/*` lives in `routes/chat.py`); `/v1`↔`/ui` Board & Host routes share domain handlers |

### 3.2 `docs/naming-and-contracts.md` Clarity & Entry Points Maps

- Add a top-level **Plain-English Glossary & Acronym Key** (`HITL` / `workflow_human_gate`, `TOCTOU`, `SNI`, `SSOT`, `MPRIS`, `UDS`, `ROI`, `FIM`, `DAG`, `VERIFY_STOP_REASONS`, `principal_verified`) and retire historical Milestone jargon (`Path A Orchestration Split`).
- Add an **Entry Points & Harness Architecture** section (prose + `<= 9`-block Mermaid diagrams) documenting every Principal entry point (`Console`, `WebUI`, `Signal`, CLI/Terminal, Desktop Hotkeys/Voice) and every LLM/harness entry point (`omp`, `agy`, `local-router`, `session:principal-chat`, `session:lifeos-ops`, `session:agy-ops`, Dagu workers).

### 3.3 4-Layer Automated GUI E2E Harness & Open-Source Styling Stack

```mermaid
flowchart LR
    L1["Layer 1: bun + happy-dom (~2s)<br/>Store & component logic (make all + CI)"] --> L2["Layer 2: Playwright WebKit (~20s)<br/>Full keyboard nav (5 views), axe-core,<br/>Half/Full x Light/Dark shots (make web-e2e + CI)"]
    L2 --> L3["Layer 3: Real mypai-console (~15s)<br/>GTK4 + WebKitGTK + headless weston:<br/>D-Bus, 401, links, prefs (make console-e2e + CI)"]
    L3 --> L4["Layer 4: Headless GNOME 51 (~25s)<br/>mypai@mypai 3-way dock, Bauchbinde,<br/>prefs.js, matrix (make gnome-e2e, Arch host)"]
```

- **Makefile Targets:** `make all` stays ultra-fast (`~15s` offline); new targets `make web-e2e` (Layer 2), `make console-e2e` (Layer 3), `make gnome-e2e` (Layer 4), and umbrella `make e2e` serve as a mandatory Step 4 Milestone Gate, with Layers 1–3 running in GitHub Actions CI.
- **Open-Source Styling Workflow (`Test-First → Then Design Polish`):**
  1. Land `skills/ui-design-system/SKILL.md` (repo SSOT deployed to both `omp` and `agy`, paired with installed `modern-web-guidance`): defines dense desktop-tool OKLCH surface elevation (`3–4` calm luminance tiers), subtle low-chroma hairline borders (`color-mix(in oklch, var(--text) 8–12%, transparent)` eliminating harsh saturated box outlines), tabular numerals, and compact `960px` Half-Console rhythm.
  2. Run the OKLCH styling overhaul in Wave 2 **only after** `make web-e2e` + `axe-core` contrast/keyboard checks are green, verifying Half/Full × Light/Dark screenshots before merge.

### 3.4 Console & WebUI Functional Overhaul

- **2D Row & Bottom-Bar Order:** `<mypai small logo> Chat (1) · Board (2) · PIM (3) · Sessions (4) · Host (5)`.
- **Zero-Conflict View-Switch Shortcuts:** **`F1–F5`** everywhere (Console + WebUI, even inside inputs), **`Alt+1..5`** inside standalone Console (no browser tabs), plus **`Alt+Shift+1..5`** and **`Alt+Shift+W/S`** everywhere (`1..5` stays free for sub-tabs & Ask options).
- **Focused Chat Composer Scrolling:** `PgUp` / `PgDn` (and `Shift+PgUp` / `Shift+PgDn`) scroll the chat timeline smoothly even while the composer textarea has focus.
- **Work Board Queue & Card Detail Overhaul:**
  - Dedicated **`Shipped`** last queue (collapsed by default), strictly separated from **`Parked`** (`blocked`, `paused-in-review`, `someday`, `obsolete`); both queues render clear active-selection highlight cues.
  - Fix the **card-delete 3-toast race** (`"Card deleted."` + 2× `"Work Board card not found"`) by cancelling in-flight inspector requests and immediately moving selection to the previous/neighbor card.
  - **Card Detail View:** Pin a crisp **Lifecycle Header** (`[Current Step]` → `Next: [Expected Next Step]` · `⏱ In status: <duration>` + privacy/lane pill) above **exactly 4 remembered subtabs (`1–4`)**: `1 Overview` · `2 Plan` · `3 Evidence & Diff` · `4 Activity`.
- **Host | Presence & Config Split (Row 5):**
  - **Left pane (`Host`):** Services/daemons health, hardware metrics, MPRIS multi-player selector + auto-launch default player, host ops.
  - **Right pane (`Presence & Config`):** Presence & routing (`Auto`/`Desktop`/`Mobile`/`DND`) + **all** consolidated UI user preferences (Dark/Light theme, font zoom, Focus Halo, Half/Full default, 3-way dock position, `show-myinfo`, Friction Capture, Bauchbinde settings) backed by **one unified `GET/PATCH /ui/preferences` Gateway facade** (aggregating Gateway DB state + host GSettings/Console prefs via `desktop-bridge`, keeping Console and Browser tabs synced).

### 3.5 Storage, Host Desktop Control Plane, Settle/Batch Personal Ingestion & PIM Vault

```mermaid
flowchart LR
    subgraph Host["Host: mypai-desktop-bridge"]
        B1["Bauchbinde Banner (mypai@mypai)<br/>+ MPRIS+ (multi-player, auto-launch)"]
        B2["Host Control: XDG Capture, Focus,<br/>Preferences Proxy (GSettings/Console)"]
    end
    Host <-->|"token:desktop-bridge"| GW["mypai-gateway (Sole PIM Vault)<br/>8-Token Auth, Signal Ledger DB,<br/>PIM Read/Draft/Move/CardDAV"]
    Local["Local Sandboxes (lifeos mounted)<br/>Same paths: ~/agent-private/{lifeos,pim,workboard}<br/>~/private · ~/public · ~/device · /data/public"] -->|"mypai MCP"| GW
    GW -->|"Batched heavy jobs"| Dagu["Dagu exec/cron-local (0 PIM secrets)<br/>xberg, Vision, Camera/Shot Sort, yt-dlp, Learning"]
    Cloud["Cloud (admin-cloud/peer-cloud)"] -.->|"403 Private/PIM"| GW
```

- **Real-`$HOME` & ZFS Inventory Completed (`pid:1725998`):** Host `$REAL_HOME/.config/user-dirs.dirs` (`de_AT`) maps lowercase `document/`, `picture/` (`Bildschirmfotos`), `download/` (`dpool/data/download`), and `public/` (`dpool/data/public`); Syncthing uses device-first shares (`device/dot/{audionotes,camera,documents}`, `device/flash/{camera,documents}`, `device/inbox/`, `device/power/music -> ../../public/music`). All ingestion paths are configured declaratively in **`$LIFEOS_CWD/USER/CONFIG/storage.yml`** (zero hardcoded paths in Python):

  - `screenshots_dir`: `~/picture/Bildschirmfotos`
  - `bibliothek_dirs`: `["~/document", "~/download"]`
  - `private_pics_archive`: `~/private/media/pics`
  - `public_fun_pics_dir`: `~/public/pics/fun` *(or `~/picture/fun`)*
  - `device_camera_globs`: `["~/device/*/camera"]` (`dot/camera`, `flash/camera`)
  - `device_documents_globs`: `["~/device/*/documents"]` (`dot/documents`, `flash/documents`)
  - `device_audionotes_globs`: `["~/device/*/audionotes", "~/device/inbox"]`
  - `bodyscale_globs`: `["~/device/inbox/bodyscale*", "~/device/*/bodyscale*"]`
  *(Host note: during Wave 3 live cutover, clean up the running Syncthing config (`~/.local/sandbox/syncthing/.config/syncthing/config.xml` / Web UI `:8384`) to remove the accidental whole-`~/device` parent share overlapping its 5 child shares so no conflict copies occur; create `~/agent-private/{pim,workboard}` using the same ZFS subdir mount pattern as `lifeos`.)*
- **Universal Ingestion Safety Invariants (Absorbing `gateway/channels/syncthing.py` — Instant vs. Batch Split):**
  1. **Zero Parallel Watchers:** Absorb `src/mypai/gateway/channels/syncthing.py` into `src/mypai/ingest/`. Keep lightweight live `watchfiles` inside `mypai-gateway` **strictly for instant drop roots** (`~/device/*/audionotes` + `~/device/inbox`) that settle & enqueue; run all bulk/archive roots (`~/document`, `~/download`, `~/device/*/camera`, `~/device/*/documents`, `~/picture/Bildschirmfotos`) via scheduled Dagu `mypai ingest scan` (`cron-local`/`exec-local`) using the same ledger (`signal-ingest-ledger.db`).
  2. **Directory Settle-Down Debounce:** Ignore `.syncthing.*.tmp` / `*.part` / `*.tmp` and require unchanged `(st_mtime_ns, st_size)` / age `>= settle_seconds` (`3–5s`) before enqueuing.
  3. **Smart Anti-Spam Batching (`Feasible Blocks`):** Coalesce burst arrivals into bounded batches (e.g., max `10–25` items/block) and emit at most one concise batch digest rather than per-file notifications or LLM storms.
  4. **Safe Initial-Spool Baseline:** New watched/scanned roots start with explicit `initial_scan: "baseline_only" | "gradual_backfill"` (defaulting to non-notifying baseline/throttled backfill with zero destructive deletes on legacy backlog).
- **4 Media/Document Pipelines + Nightly Adapters (`$LIFEOS_CWD/USER/STATE/signal-ingest-ledger.db`):**
  - **Public Bibliothek (`~/document` / `~/download` library):** SHA-256 dedup → `xberg` extract → Knowledge index (never auto-deleted).
  - **Phone Camera (`~/device/*/camera`):** Hash-check against canonical private/work photo archive → copy/file if missing + mark `processed` → **safe 6-month cleanup** deletes synced phone copy **only** when hash-verified in archive AND `age > 180d`.
  - **Phone Documents (`~/device/*/documents`):** `xberg` / Strata Vision → private Knowledge/Archive + mark `processed`.
  - **Screenshots (`~/picture/Bildschirmfotos`):** Strata Elastic Vision + `llguidance` disposition (`keep_archive` shadow-tagged sorted store, `public/pics/fun` for public fun images, `keep_active`, `retry`, `ephemeral_junk` auto-deleted after grace TTL).
  - **Bodyscale + Lossless WellTrack Import:** `0`-LLM parser → `$LIFEOS_CWD/USER/STATE/body.jsonl` (with Gateway `biofeedback.py` as sole schema & writer SSOT, serving canonical 43 WellTrack body-part labels to WebUI).
  - **Nightly `cron-local` Dagu Batch:** GitHub stars and multi-track YouTube subtitles (`$LIFEOS_CWD/USER/CONFIG/youtube-tracks.yml`). *(Browser bookmarks/interaction deferred to M24 pending LibreWolf+Chrome extension design.)*
- **Unified Learning, ROI & Personal Workflows:**
  - Nightly local LifeOS synthesis routes non-PII fixes → `mypai` Work Board `ideas` (`work_redact.py`) and personal preferences → host-local `0600` `~/.omp/agent/LOCAL_ADDITIONS.local.md` (never loaded in `--cloud`/`--ephemeral`/`--workflow`).
  - Wire `RpcSessionBase.fetch_context_breakdown()` + structured catch counters in `MemoryReviewFire` & `PromptProcessing`, fix `dagu:nanbeige4.3-3b:tiny` HTTP `400`, fix stale-running turn reaps, align router `range=24h`/`1d` & separate `499` aborts, and run `bench_pipeline_cost.py` + `hillclimb-local` ROI tuning.
  - Add reusable Dagu `workflow_human_gate` (`human.task`) personal templates & custom `POST /v1/chat/starters` rituals.
- **GNOME `mypai@mypai` Smooth "Bauchbinde" (Lower-Third Insert) & Enhanced MPRIS:**
  - Non-interactive (`reactive: false`, zero focus steal) lower-third Clutter overlay with smooth `250ms`/`350ms` ease-out slide/fade, auto-paused in DND/calls/fullscreen; configurable local line sources (e.g., `stichworte-sammlung.txt`) + programmatic short-lived inserts via Gateway & unified `mypai` MCP `desktop_banner`.
  - Enhanced `mpris_ctl`: enumerate/select active player (`Host` pane + `desktop_mpris` MCP) + launch configured default audio player when `play`/`play_pause` fires with no active player.

### 3.6 Unified Live Visibility (`mypai-gateway` Roster Entity + Dagu Live-View Parity)

```mermaid
flowchart LR
    GWCalls["mypai-gateway Internal Calls<br/>(Judges, Verify, AudioRouter, Memory)"] --> Reg["Unified LiveCallRegistry + SSE<br/>(tools, thinking, text, tokens, CL-*)"]
    DaguCLI["Dagu omp-call / agy-call / llm-call<br/>(throttled live trace updates)"] -->|"POST /v1/telemetry/turns"| Reg
    Named["Named RPC Sessions<br/>(principal-chat, lifeos-ops, agy-ops)"] --> Reg
    Reg --> UI["#/sessions Unified Live View<br/>Roster includes 'mypai-gateway'<br/>+ Full Live Parity for Dagu Runs"]
```

- **First-class `mypai-gateway` Control-Plane Runner in `#/sessions` Roster:** Adds `root_session_class = 'gateway'` (`019_phase23_m0.sql`) and surfaces **`mypai-gateway`** alongside `principal-chat`, `lifeos-ops`, and `agy-ops` in the Sessions Roster (showing idle/active state, in-flight call count, active model/tokens, and recent calls, with `Abort` support).
- **Single `GatewayLlmRunner` + RAM-Only `LiveCallRegistry`:** Routes **every** Gateway-originated LLM and harness call (`decisions.py` `review-judge`/`policy-judge`, `board:verify-applicable`, `AudioIntentRouter` / `voice_notes.py`, `biofeedback.py`, `chat_memory.py` embeddings & summaries, and ingestion classifiers) through one wrapper over `RouterClient` that mints a canonical `CL-*` `call_id`, propagates `X-MyPAI-Call-Id` to `local-router`, writes **strictly numeric/metadata rows** to Postgres `principal_turn_telemetry` (on start/finish/coarse heartbeat `>=15s`), and stores ephemeral scrubbed live trace snapshots (`tools[]`, `thinking`, `text_preview`, `tokens`) strictly in RAM (`LiveCallRegistry` ring buffer with TTL eviction — never persisted to Postgres) fanned out onto Gateway SSE `event_bus` (`GET /ui/sessions/live/gateway` & `GET /ui/sessions/live/call/{call_id}`).
- **Full Dagu Harness & LLM Live-View Parity:** Extends `TelemetryReporter` (`omp-call`, `agy-call`, `llm-call`) to push throttled (`~500ms` / tool-boundary) live trace snapshots into the same RAM `LiveCallRegistry` (via `POST /v1/telemetry/turns/{call_id}/live` or live-only payload branch on `/v1/telemetry/turns` that skips Postgres writes on ticks). `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` returns structured `active_calls[]` + linked `CL-*` Call-Tree & `local-router` requests **alongside** scrubbed step stdout/stderr logs — rendered by one unified `SessionLivePane` in `#/sessions`.

### 3.7 Inference Rebalance (`local-fim` Off → iGPU Audio Benchmark) & 6-Channel Audio Seam

- **Disable `local-fim`:** Set `enabled: false` in `local-inference.yml` & `config/inference/router.yml` (retaining config cleanly to revisit later), freeing iGPU VRAM/Vulkan immediately.
- **iGPU STT/TTS Benchmark (`benchmarks/bench_audio_igpu.py`):** Measure `sherpa-onnx` STT (`parakeet-tdt-0.6b-v3`) and `kokoro-onnx` TTS latency/RTF on iGPU (ONNXRuntime ROCm/MIGraphX/Vulkan EP vs. CPU) to inform M24 realtime audio deployment.
- **Unified 6-Channel `AudioIntentRouter` (3-Stage Pipeline: Shared `desktop/audio_capture.py` → 0-LLM Fast-Path → `GatewayLlmRunner` `llguidance` Multi-Intent JSON → Declarative `CHANNEL_POLICY[channel_hint]`):**
  - **Ch. 1 — Desktop Dictate (`Ctrl+Alt+Space`):** Deterministic text paste only (bypasses Gateway directly to `local-router /v1/audio/dictations`, zero side-effects).
  - **Ch. 2 — Desktop Voice Note (`Super+Shift+E`):** Shared `audio_capture.py` → 0-LLM fast-path (`bodyscale`, explicit `/bio` `/wish` `/board`) or multi-intent (`biofeedback` \| `board` \| `wish` \| `note` \| `chat`) → logs e.g. headache to `body.jsonl` + sleek `Bauchbinde` confirm AND files any second intent.
  - **Ch. 3 — Desktop Live Voice (`Super+Shift+C`, M24 realtime):** Conversational `ChatAudioDock` + side-effect `biofeedback_log` tool call.
  - **Ch. 4 — Async Device/Watch (`~/device/*/audionotes`):** Settle-debounced, batch-coalesced `AudioIntentRouter` → `CHANNEL_POLICY` enforces quiet ledger/digest updates (**structurally impossible** to emit per-item `Bauchbinde` or Signal spam!).
  - **Ch. 5 — Signal Voice Note:** Fast-path pure biofeedback/scale → `body.jsonl` + `✅` confirm; mixed prompt → log side-effect + Signal reply.
  - **Ch. 6 — Passive Coaching (`Listen & Coach`, M24):** 100% local in-memory `tiny` gate → subtle `Bauchbinde` hints only, never silent writes.

### 3.8 Architectural Deduplication & Entry-Point Consolidation (Full 10-Item Sweep)

- **1. Sole Global Hotkey SSOT (`mypai@mypai`):** Delete competing XDG `GlobalShortcuts` (`src/mypai/desktop/shortcuts.py`) and `gsettings` fallback (`src/mypai/desktop/hotkey_setup.py`, `bin/mypai-hotkey-setup`); `src/gnome-extension/` (`Main.wm.addKeybinding`) owns all 7 global hotkeys cleanly without portal dialogs or double-fires.
- **2. Single Desktop Approval/Ask UI (`mypai-console`):** Delete legacy GTK4 modal subprocess `src/mypai/desktop/dialog.py`; GNOME notification `[Details…]` / `[Answer]` actions open `mypai-console` directly on the target `AP-`/`AK-` item.
- **3. Retire Parallel `FB-*` Wish Queue → Work Board `WK-*`:** Delete `bin/mypai-feedback` and `src/mypai/feedback_queue.py`; route `/wish` and screen-capture wishes straight into Work Board `ideas` (`WK-*` with `source="ui_wish"` and screenshot attachments).
- **4. Single Media HTTP & `xberg` Client + Single `GatewayClient`/`RouterClient`:** Consolidate `src/mypai/gateway/media.py` onto shared `src/mypai/media_client.py` (single timeout, `X-MyPAI-Call-Id`, `os.killpg` `xberg`), extend `GatewayClient`/`RouterClient` in `http_clients.py` (replacing ad-hoc `httpx` wrappers), and keep one `resolve_gateway_token()` in `defaults.py`.
- **5. Single `bin/mypai` Control-Plane CLI & Engine-Agnostic `local-stt`/`local-tts` (`M0.5`):** Consolidate `bin/principal-{inform,ask,approval}`, `bin/board-stage`, `bin/lifeos-{signal-harvest,state-prune}`, `bin/local-pim`, `mypai.pricing`, and missing `chat starter`/`chat turns`/`board summary`/`workflow wake`/`presence routing`/`system` commands into **one `bin/mypai`** launcher (`src/mypai/cli/mypai_cli.py`), eliminating all raw HTTP calls from Dagu workflows & skills; rename `bin/sherpa-stt-ctl` → `bin/local-stt` and `bin/kokoro-ctl` → `bin/local-tts`.
- **6. Single Call-State SSOT & Single Browser Launcher:** Restrict `src/mypai/desktop/gsconnect.py` to devices + battery only (`mypai@mypai` `Main.messageTray` is sole SSOT for `phone_call_active`), and fold `bin/mypai-ui-open` into `mypai-console --open-browser` (retiring `bin/mypai-ui-open` + its extra `.desktop` file).
- **7. Split `routes/ui.py` & Unify `/v1`↔`/ui` Domain Handlers:** Replace 107 KB `routes/ui.py` with `routes/ui_{shell,board,sessions,host}.py`, share domain-to-HTTP handlers across `/v1/*` and `/ui/*` (Board, Presence, BioFeedback, Device Actions, MPRIS, Attachments) while preserving strict cookie-only auth isolation, and centralize route helpers in `routes/common.py`.
- **8. Single Private-Path Security SSOT (`src/mypai/privacy.py`):** Replace 6 drifting private-path regex/marker lists with one canonical module.
- **9. Single Desktop Audio Capture Controller (`src/mypai/desktop/audio_capture.py`):** Deduplicate ~150 lines of PipeWire/MediaMute/cap-timer state machine shared by `desktop/dictation.py` and `desktop/voice_note.py`.
- **10. Single BioFeedback Schema & Writer + Live-Bug Fixes:** Gateway `biofeedback.py` is sole schema/writer SSOT (thin `BioFeedback.ts` writes to Gateway; serve canonical 43 WellTrack labels to WebUI; fix `biofeedback.ts` swapped IDs, `Inference.ts` `X-MyPAI-Parent-Call-Id`, `LocalTranscribe.ts` `"stt"`, and retire unused `codex-shim` if confirmed dead).

---

## 4. Milestone 23 Wave Topology & Disjoint File Ownership

### Wave 0 (`M0` — Single-Threaded Clean Baseline)

1. **Host Mount Prep (Verified via `pid:1725998`):** Create `~/agent-private/{pim,workboard}` (matching `lifeos` ZFS subdir pattern) and align `mypai.yml` private mount tier to the verified symmetric roots (`~/agent-private/{lifeos,pim,workboard}`, `~/private`, `~/public`, `~/picture`, `~/document`, `~/download`, `~/device`).
2. **Repo Directory Reconsolidation:** Execute all moves in Section 3.1 (`src/{webui,gnome-extension,diff-renderer}`, `config/{workflows,shell/zshrc}`, `benchmarks/`, `tests/{unit,contracts,pg,e2e,ts}` + `tests/test-pg.sh`, `src/omp-extensions/types/`); delete `web/`, `workflows/`, `desktop/`, `tools/`, `types/`, `.zshrc`; update `Makefile`, `mypai.yml`, `tsconfig.json`, `package.json`, `.gitignore`, and `submodules/aur-packages/mypai-git/PKGBUILD` (stripping `tests/` and adding `src/gnome-extension/`).
3. **Atomic Core Renames, Structural Dedups & Shared Migration:** Rename `mypai-dropdown` → `mypai-console` (`bin/`, `src/mypai/desktop/console.py`, `org.mypai.Console`, `source_channel="console"`), `dagu_hitl` → `workflow_human_gate`, purge "Quake" identifiers, extract `src/mypai/cli/principal_io.py` (thin-wrapping `bin/principal-{inform,ask,approval}`), split `src/mypai/gateway/routes/ui.py` into `routes/ui_{chat,board,sessions,host}.py`, land `019_phase23_m0.sql` (8-token roles, `workflow_human_gate`, `root_session_class = 'gateway'`, PIM audit/cache metadata), disable `local-fim` in `local-inference.yml`/`router.yml`, add `config/zed/settings.example.json` (deleting `settings.fim.json`), and create `docs/milestone23-changes.md`.
4. Verify `make all && make docs` green and commit spotless `HEAD` before opening a fresh `/swarm` Coordinator session.

### Wave 1 — Parallel Security, E2E Harness, Sole PIM Vault & Telemetry/ROI Fixes (`workspace: "share"`, 4 Disjoint Workers)

| Track | Model | You Own (Strict Disjoint Scope) | Do NOT Touch |
| :--- | :--- | :--- | :--- |
| **`W1-A`: 8-Token Central Middleware Split, Audit Fixes, `hotrun-omp-real-home`, `omp_mesh` Fix, Shared `/v1`↔`/ui` Board Handlers, Single `media_client` & Retire `FB-*` Wish Queue** | Neon High | `src/mypai/gateway/{role_auth,schemas,dagu_proxy,overview,media}.py`, `src/mypai/gateway/routes/{auth,board,overview,peers,mcp_bridge,ui_board}.py` (central `cloud_restricted` middleware route policy table, shared `/v1`↔`/ui` Board handlers, `list_peers` `lane` fix, `omp_mesh` disconnect recovery & `/wish` → Work Board `ideas`), `src/mypai/omp_mesh.py`, `src/mypai/privileged_profiles.py` (`hotrun-omp-real-home`), `src/mypai/desktop/system_ops.py` (`killpg` + `hotrun-omp-real-home`), `src/mypai/media_client.py` (single shared media/`xberg` `killpg` client), `skills/sandbox-ctl/SKILL.md`, delete `bin/mypai-feedback` & `src/mypai/feedback_queue.py`, matching unit tests *(Coordinator updates `mypai.yml` token/mount wiring on merge)* | `src/webui/*`, `src/gnome-extension/*`, `src/mypai/gateway/pim*.py`, `src/mypai/ingest/*`, `mypai.yml`, `routes/ui_{sessions,host,shell}.py` |
| **`W1-B`: 4-Layer Automated GUI E2E Harness & CI Wiring** | Neon High | `tests/e2e/{webui,console,gnome}/**` (with in-process ASGI mock Gateway fixture for CI Layers 2–3), `Makefile` (`web-e2e`, `console-e2e`, `gnome-e2e`, `e2e`), `.github/workflows/*.yml`, `skills/ui-design-system/SKILL.md` *(new)* | `src/webui/src/*`, `src/mypai/gateway/*`, `mypai.yml` |
| **`W1-C`: Gateway Sole PIM Vault (Pure Python IMAP/CalDAV/CardDAV + Thin `mypai pim` Client)** | Neon High | `src/mypai/gateway/pim*.py` (pure Python IMAP read/detail/draft/move + slim CardDAV/CalDAV + `POST /v1/pim/sync` owning `~/agent-private/pim/`), `src/mypai/gateway/routes/{pim,ui_host}.py` (incl. shared `/v1`↔`/ui` Host/BioFeedback/Presence handlers & `GET/PATCH /ui/preferences` facade), `src/mypai/mcp/unified.py` (`pim_*` tools), `src/mypai/cli/local_pim.py` (shrink to thin Gateway client behind `mypai pim`), `config/gateway.yml` (`pim` & `workboard` roots), `config/workflows/dags/pim-sync-local.yaml`, matching tests *(Coordinator removes `PIM_*` from Dagu/`local-lifeos` in `mypai.yml`)* | `src/webui/*`, `src/gnome-extension/*`, `src/mypai/gateway/role_auth.py`, `src/mypai/ingest/*`, `mypai.yml`, `routes/ui_{sessions,board,shell}.py` |
| **`W1-D`: Unified Live Visibility (`GatewayLlmRunner`, RAM `LiveCallRegistry`, Dagu Live Parity) + Telemetry/ROI Hygiene** | Neon High | `src/mypai/gateway/{live_calls,gateway_llm,rpc_session_base,telemetry,decisions,chat_memory,biofeedback,voice_notes}.py` (RAM-only `LiveCallRegistry`, `GatewayLlmRunner` over `RouterClient`, BioFeedback schema SSOT serving 43 labels), `src/mypai/gateway/routes/{telemetry,ui_sessions}.py` (`live/gateway`, `live/call/{call_id}`, enriched `live/dagu`, `RouterClient` usage helpers), `src/mypai/http_clients.py` (extend `RouterClient` + `GatewayClient`), `src/mypai/cli/{telemetry,llm_call,omp_call,agy_call,agy_hook}.py`, `src/mypai/inference/router.py`, `src/omp-extensions/{OmpHooksBridge,PrincipalIoExtension}.ts` (share `resolveApprovalMode`), `src/omp-lifeos-overlay/LIFEOS/{hooks/*,PULSE/pulse.ts,TOOLS/BioFeedback.ts}`, `benchmarks/bench_audio_igpu.py` *(new)*, matching tests | `src/webui/*`, `src/gnome-extension/*`, `src/mypai/gateway/pim*.py`, `src/mypai/gateway/role_auth.py`, `routes/ui_{board,host,shell}.py` |

### Wave 2 — Parallel UI Overhaul, Host Desktop Control Plane, Personal Ingestion & Audio Seam (`workspace: "share"`, 4 Disjoint Workers)

| Track | Model | You Own (Strict Disjoint Scope) | Do NOT Touch |
| :--- | :--- | :--- | :--- |
| **`W2-A`: Test-Guarded Console & WebUI UX + OKLCH Styling Overhaul** | Helium High / Flash | `src/webui/src/**`, `src/webui/tests/**` (`<logo> Chat Board PIM Sessions Host`, `F1–F5`/`Alt+1..5`, composer `PgUp`/`PgDn`, separate collapsed `Shipped` + `Parked` selection cue, card-delete 3-toast fix, 4-subtab Work Card Detail with Current/Next/Duration header, `Host \| Presence & Config` split wired to `GET/PATCH /ui/preferences`, `#/sessions` `mypai-gateway` Roster entry + unified `SessionLivePane` with Dagu live tools/thinking/tokens parity, `ui-design-system` subtle OKLCH borders/elevation verified via `make web-e2e`) | `src/mypai/*`, `src/gnome-extension/*`, `docs/*` |
| **`W2-B`: Host Desktop Control Plane (`Bauchbinde`, MPRIS+, Preferences Proxy & Desktop Deduplication)** | Neon High | `src/gnome-extension/**` (`Bauchbinde` smooth click-through lower-third overlay over `org.mypai.DesktopBridge` D-Bus + GSettings + sole 7-hotkey SSOT + sole `phone_call_active` SSOT), `src/mypai/desktop/{bridge,mpris_ctl,console,gsconnect}.py` (MPRIS+ multi-player/auto-launch + GSettings/Console preferences proxy; LibreWolf/browser deferred to M24), delete `src/mypai/desktop/{shortcuts,hotkey_setup,dialog}.py` & `bin/{mypai-hotkey-setup,mypai-ui-open}`, `src/mypai/gateway/routes/mcp_bridge.py` (`desktop_banner`, multi-player MPRIS), `src/mypai/mcp/unified.py` (`desktop_banner`), matching tests | `src/webui/*`, `src/mypai/ingest/*`, `src/mypai/gateway/pim*.py` |
| **`W2-C`: Settle/Batch Personal Signal Ingestion (Absorbing `syncthing.py`), Unified Learning (`LOCAL_ADDITIONS.local.md`) & Workflows** | Neon High | `src/mypai/ingest/**` *(new: ledger DB, live `watchfiles` strictly on instant drop roots `~/device/*/audionotes` + `~/device/inbox`, scheduled `mypai ingest scan` for Bibliothek, Camera↔Archive + 6mo verified prune, Phone Docs, Screenshot Vision triage, Bodyscale/WellTrack, GitHub stars & YouTube subtitles — LibreWolf bookmarks deferred to M24)*, delete/absorb `src/mypai/gateway/channels/syncthing.py`, `src/mypai/cli/{signal_harvest,mypai_cli}.py` (`mypai ingest`), `config/workflows/dags/{personal-signal-ingest,lifeos-memory-consolidation,personal-checklist-hitl}.yaml`, custom `mypai chat starter` rituals, matching tests | `src/webui/*`, `src/gnome-extension/*`, `src/mypai/gateway/voice_notes.py` |
| **`W2-D`: 6-Channel `AudioIntentRouter` (Shared `audio_capture.py` + `CHANNEL_POLICY` for Channels 1, 2, 4, 5)** | Neon High | `src/mypai/desktop/{audio_capture,dictation,voice_note}.py`, `src/mypai/gateway/{voice_notes,inbound,biofeedback}.py`, `omp/agent/prompts/voice-note-router.md`, matching tests | `src/webui/*`, `src/gnome-extension/*`, `src/mypai/ingest/*`, `src/mypai/gateway/pim*.py` |

### Wave 3 — Closing Gate, Tier 2 Audit, Live Upgrade, Work Board Ship-Dogfood & Deep Docs Sync (Coordinator Only)

1. Coordinator merges Waves 1–2, appends `Doc-Relevant Changes` to `docs/milestone23-changes.md`, verifies the Legacy Deletion Checklist, and runs `make all && make docs && make e2e`.
2. **Tier 2 Read-Only `security-arch-auditor` Gate:** Audits the 8-token local-vs-cloud boundary, sole Gateway PIM vault, symmetric private/public mounts, `Bauchbinde` zero-PII/click-through safety, settle/batch/initial-spool invariants, clean naming & file placement, and zero legacy residue.
3. Live cutover via Principal Gateway `POST /v1/system/upgrade` (`target="all"`), live `bench_audio_igpu.py` run on freed iGPU, and cumulative **`Milestones 0 → 23`** regression gate (incl. `make e2e` Layers 1–4).
4. **End-of-Milestone Live Work Board Dogfooding:** Consolidate the Work Board (`Verify All` + `Dedup/Merge`), pick or create one real high-value issue, and run it end-to-end through the entire live chain until shipped.
5. **Deep Documentation Update & Restructure Run:** Consume and delete `docs/milestone23-changes.md`, overhaul `docs/naming-and-contracts.md` (Plain-English Glossary + Entry Points text & Mermaid diagrams), sync `README.md`/`AGENTS.md`/`docs/`, archive this spec to `docs/archive/`, update `docs/history.md` & `docs/todo.md`, verify `make all && make docs` strictly green, and verify remote GitHub Actions CI green (including Layers 1–3 E2E!).

---

## 5. Mandatory Legacy Deletion Checklist (Step 3 → 4 Gate)

- [ ] Legacy top-level directories `web/`, `workflows/`, `desktop/`, `tools/`, `types/`, and root `.zshrc` deleted cleanly.
- [ ] All `mypai-dropdown` binaries, `mypai-dropdown.service`, `org.mypai.Dropdown`, `source_channel="gnome-webview"`, and all "Quake" prose/code labels deleted (max 1 historical inspiration note in `docs/user-guide.md`).
- [ ] `dagu_hitl` identifier replaced cleanly with `workflow_human_gate`.
- [ ] Retired fragmented CLIs (`bin/principal-{inform,ask,approval}`, `bin/board-stage`, `bin/lifeos-{signal-harvest,state-prune}`, `bin/local-pim`) replaced by single **`bin/mypai`** (`0` raw HTTP calls in `config/workflows/`); engine-named `bin/{sherpa-stt-ctl,kokoro-ctl}` replaced by `bin/{local-stt,local-tts}`.
- [ ] Duplicate global hotkey systems (`src/mypai/desktop/shortcuts.py`, `src/mypai/desktop/hotkey_setup.py`, `bin/mypai-hotkey-setup`) deleted (`mypai@mypai` is sole SSOT).
- [ ] Legacy desktop dialog & redundant launcher (`src/mypai/desktop/dialog.py`, `bin/mypai-ui-open` + extra `.desktop` file) deleted; GSConnect phone-call detection removed from `gsconnect.py` (`mypai@mypai` is sole call SSOT).
- [ ] Parallel `FB-*` flat-file wish queue (`bin/mypai-feedback`, `src/mypai/feedback_queue.py`) deleted and unified into Work Board `ideas` (`WK-*`).
- [ ] Duplicate `gateway/media.py` HTTP/`xberg` client consolidated onto `src/mypai/media_client.py`; monolithic 107 KB `routes/ui.py` replaced by `routes/ui_{shell,board,sessions,host}.py` sharing domain handlers with `/v1/*`; 6 drifting private-path guards replaced by `src/mypai/privacy.py`; `gateway/channels/syncthing.py` absorbed into `src/mypai/ingest/`.
- [ ] `config/zed/settings.fim.json` replaced by `config/zed/settings.example.json`.
- [ ] `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` removed from `mypai-dagu-local`, `mypai-dagu-cron`, and `local-lifeos` in `mypai.yml`.
- [ ] Running Syncthing config cleaned up during Wave 3 host cutover (remove accidental parent `~/device` whole-dir share overlapping its 5 child shares).
- [ ] Scattered UI preference controls removed from toolbars once consolidated into `Presence & Config` (`GET/PATCH /ui/preferences`).
- [ ] Stale `scratch/` artifacts pruned and `tests/` excluded from runtime `PKGBUILD`/`mypai.yml` copies.

---

## 6. Closing Verification Criteria

- `make all && make docs` passes with `0` errors and `0` MkDocs warnings; `make e2e` (Layers 1–4 locally, Layers 1–3 in GitHub Actions CI) passes green with `0` `axe-core` critical violations.
- Tier 2 `security-arch-auditor` returns `PASS` with `0` open `P0`/`P1` findings.
- `token:admin-cloud` and `token:peer-cloud` receive `403` on `private_required` Board cards and all `/v1/pim/*` endpoints; `token:limited` receives `403` on `/v1/overview`.
- `mypai-gateway` holds sole `PIM_*` secrets and supports read/detail/draft/move + CardDAV/CalDAV for local roles with zero SMTP send wiring.
- Live telemetry verifies `mypai-gateway` appears as a live Roster entity in `#/sessions` (with all internal LLM/harness calls emitting `CL-*` spans & live traces), Dagu runs render live `tools[]`/thinking/tokens + linked Call-Tree alongside step logs, `context_breakdown.samples > 0`, `dagu:nanbeige4.3-3b:tiny` streaming `400` rate = `0`, benign `499` separated from router errors, and `local-fim` cleanly disabled with `bench_audio_igpu.py` results recorded.
- Work Board live dogfooding consolidates open cards and ships one real issue end-to-end.
