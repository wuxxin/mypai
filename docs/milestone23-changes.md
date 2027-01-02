# Milestone 23 Running Change Log

Authoritative grounding manifest for Milestone 23 Step 4 Deep Documentation Sync (per [Milestone Design Playbook](milestone-playbook.md)). Deleted once absorbed into canonical docs at Wave 3 closeout.

---

## Wave 0 (`M0`) — Clean Baseline, Repo Reconsolidation, Atomic Renames & Shared Foundations

### Architectural Changes & Invariants

- **Repository layout reconsolidation:** Unified shipped runtime code under `src/{mypai,webui,gnome-extension,diff-renderer,omp-extensions,omp-lifeos-overlay}`, declarative runtime configs under `config/{gateway.yml,pricing.yml,inference/,workflows/,shell/zshrc,zed/}`, offline benchmarks under top-level `benchmarks/`, and centralized test suites under `tests/{unit,contracts,pg,e2e,ts}/` + `tests/test-pg.sh` (keeping `src/webui/tests/` colocated with its `package.json`). Deleted legacy top-level `web/`, `workflows/`, `desktop/`, `tools/`, `types/`, and root `.zshrc`.
- **Symmetric host ↔ sandbox mount tiers (`mypai.yml`):** Aligned all private-tier services and profiles (`mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos`) onto the verified path-identical Private Tier (`~/agent-private/{lifeos,pim,workboard}`, `~/private`, `~/public`, `~/picture`, `~/document`, `~/download`, `~/device`). Cloud/shared services and profiles (`mypai-agy-ops`, `mypai-dagu`, `antigravity-gui`, `headless-agy`) mount zero private roots and read-only `~/public:public:ro`, `~/agent-shared`, and `/data/public/machine-learning:ro`.
- **Structural deduplication:**

    - Extracted shared Principal I/O CLI logic into `src/mypai/cli/principal_io.py` and replaced standalone 9–13 KB `bin/principal-{inform,ask,approval}` scripts with uniform thin wrappers.
    - Deleted the monolithic 107 KB `src/mypai/gateway/routes/ui.py` and split it into 4 focused, cookie-only UI route modules: `routes/ui_{chat,board,sessions,host}.py` (with shared `require_ui_cookie_same_origin()` in `routes/common.py`).
- **iGPU headroom rebalance:** Disabled `local-fim` (`enabled: false` in `local-inference.yml` and `config/inference/router.yml`) to free iGPU VRAM/Vulkan headroom for Milestone 23 audio benchmarks while retaining its configuration for future opt-in.

### User-Facing & Operational Changes

- **Atomic Console naming & Quake purge:** Renamed `mypai-dropdown` → `mypai-console` (`org.mypai.Console`, `mypai-console.service`, `org.mypai.Console.desktop`, `source_channel="console"`, `?surface=console`, `mypaiConsole` WebKit handler) and purged all "Quake" labels across code, GNOME extension, manifests, WebUI, skills, prompts, and active docs.
- **Plain-English human-gate naming:** Renamed `DecisionEngine` kind `dagu_hitl` → `workflow_human_gate` across code, `config/gateway.yml`, SQL migration, and docs.
- **Unified Zed example config:** Replaced `config/zed/settings.fim.json` with `config/zed/settings.example.json` covering Local Chat (`local-inference` → `chat`/`tiny`, `X-Client-Id: zed`), Agent defaults, and optional `"mode": "manual"` FIM settings.
- **Arch packaging parity (`submodules/aur-packages/mypai-git/PKGBUILD`):** Updated `PKGBUILD` and `.SRCINFO` for the reconsolidated paths, added `src/gnome-extension/` and `assets/` installation, and stripped `tests/` directories from packaged `/usr/share/mypai/` runtime trees.

### Contracts & Surface Deltas

- **Database migration (`019_phase23_m0.sql`):**

    - Migrated `principal_chat_turns.source_channel` (`'gnome-webview'` → `'console'`) and renamed `principal_weekly_activity_rollups.chat_turns_gnome_webview` → `chat_turns_console`.
    - Migrated `decision_audit.kind` (`'dagu_hitl'` → `'workflow_human_gate'`).
    - Extended `principal_role_tokens` to 8 tokens (`token:admin-cloud`, `token:peer-cloud`) with `cloud_restricted BOOLEAN` CHECK invariant (`cloud_restricted = (token_id IN ('token:admin-cloud', 'token:peer-cloud', 'token:limited'))`).
    - Added `root_session_class = 'gateway'` to `principal_turn_telemetry` (`ROOT_SESSION_CLASSES` updated).
    - Added Gateway sole PIM vault metadata tables `pim_audit_log` and `pim_cache_state`.
- **Binaries & units:** `bin/mypai-console` & `mypai-console.service` replace `bin/mypai-dropdown` & `mypai-dropdown.service` (retired `mypai-dropdown` & `org.mypai.Dropdown.desktop` purged by `mypai.yml` `host_uninstall` / `uninstall` hooks).
- **Test & CI entry points:** `tests/test-pg.sh` replaces `tools/test-pg.sh`; `tests/contracts/test_docs_mermaid.py` gates `make docs`; non-WebUI TS tests centralized in `tests/ts/{omp-extensions,omp-lifeos-overlay}/`.

---

## Wave 0.5 (`M0.5` Pre-Swarm) — Single `bin/mypai` CLI, Engine-Agnostic Inference Binaries, Shared Privacy SSOT & Live Audit Bug Fixes

### Architectural Changes & Invariants

- **Single `bin/mypai` Control-Plane CLI (`src/mypai/cli/mypai_cli.py`):** Consolidated `bin/principal-{inform,ask,approval}`, `bin/board-stage`, `bin/lifeos-{signal-harvest,state-prune}`, `bin/local-pim`, `python3 -m mypai.pricing`, and missing Gateway operations (`chat starter`, `chat turns`, `board summary`, `workflow wake`, `presence routing`, `system {health,upgrade,restart}`) into one typed `bin/mypai` launcher (shrinking `bin/` from 35 → 29 executables).
- **Zero raw HTTP in Dagu workflows:** Exported `PRINCIPAL_GATEWAY_URL` once in `config/workflows/base.yaml` `env:` and replaced every inline Python `urllib` (`morning-brief.yaml`, `evening-review.yaml`) and `bun -e fetch` (`lifeos-security-hygiene.yaml`) call with `mypai chat starter`, `mypai board summary`, `mypai workflow wake`, `mypai pricing check`, and `local-media models --quiet`.
- **Single private-path guard SSOT (`src/mypai/privacy.py`):** Unified `PRIVATE_PATH_PATTERNS`, `CLOUD_WORKFLOW_PRIVACY_PATTERNS` (now also blocking `mypai pim`/`mypai lifeos` in cloud specs), `contains_private_path_cue()`, and `is_private_path()`.
- **Route & constant hygiene:** Renamed misnamed `src/mypai/gateway/routes/ui_chat.py` → `routes/ui_shell.py`, centralized shared route helpers (`caller_role`, `is_ephemeral_request`, `parse_limit_param`, `parse_since_param`, `require_ui_cookie_same_origin`) in `routes/common.py`, imported logical media aliases from `defaults.py` in `media_client.py`/`local_media.py`, and deleted dead `_RichTurnTelemetry` subclass in `cli/llm_call.py`.
- **3 live bugs fixed:** Aligned `src/webui/src/lib/biofeedback.ts` `BODY_PART_ENGLISH_LABELS` to the exact 43 canonical WellTrack IDs in `biofeedback.py` (fixing swapped word order), fixed `X-Parent-Call-Id` → `X-MyPAI-Parent-Call-Id` in `src/omp-lifeos-overlay/LIFEOS/TOOLS/Inference.ts`, and fixed `"whisper-1"` → `"stt"` in `src/omp-lifeos-overlay/LIFEOS/TOOLS/lib/LocalTranscribe.ts`.

### User-Facing & Operational Changes

- **Engine-agnostic inference binaries:** Renamed `bin/sherpa-stt-ctl` → `bin/local-stt` and `bin/kokoro-ctl` → `bin/local-tts` (1:1 parity with `local-stt.service`, `local-tts.service`, and `bin/local-router`), with `local-inference.yml` and `mypai.yml` hooks purging all retired binaries cleanly on upgrade.
- **Browser control deferred to M24:** Deferred LibreWolf `places.sqlite` / browser interaction out of M23 pending a unified LibreWolf + Chrome extension design; tracked host Syncthing accidental parent `~/device` whole-dir share cleanup for Wave 3 cutover.

### Contracts & Surface Deltas

- **Retired binaries (9):** `bin/principal-{inform,ask,approval}`, `bin/board-stage`, `bin/lifeos-{signal-harvest,state-prune}`, `bin/local-pim` → replaced by `bin/mypai`; `bin/sherpa-stt-ctl` → `bin/local-stt`; `bin/kokoro-ctl` → `bin/local-tts`.
- **New CLI commands:** `mypai chat starter`, `mypai chat turns`, `mypai board summary`, `mypai workflow wake`, `mypai presence routing`, `mypai pricing check`, `mypai lifeos {harvest,prune}`, `mypai system {health,upgrade,restart}`, and `local-media models --quiet`.

---

## Wave 1 — 8-Token Security Split, 4-Layer GUI E2E Harness, Gateway Sole PIM Vault & Unified Live Visibility

### Architectural Changes & Invariants

- **8-Token local-vs-cloud cryptographic split:** Extended `principal_role_tokens` and `RoleBearerAuthMiddleware` with `token:admin-cloud` (`MYPAI_TOKEN_ADMIN_CLOUD`) and `token:peer-cloud` (`MYPAI_TOKEN_PEER_CLOUD`) carrying `cloud_restricted=True` (alongside `token:limited`), enforced centrally via declarative `ROUTE_POLICIES` (`403` on `/v1/pim/*` and `/v1/biofeedback/{checkin,log}` for cloud-restricted tokens, `403` on `/v1/overview` for `token:limited`, `403` on `private_required` Board cards, and redacted `/v1/overview` + filtered `/v1/board/{cards,summary}`). Updated `mypai.yml` so `antigravity-gui` binds `token:admin-cloud` and `mypai-agy-ops` / `headless-agy` bind `token:peer-cloud`.
- **Gateway as sole PIM runtime & secret vault:** Implemented pure-Python `ImapBackend`, `CalDavBackend`, and `CardDavBackend` + `PimService` in `src/mypai/gateway/{pim_backend,pim}.py` owning `~/agent-private/pim/state/latest.json` and `pim_audit_log`/`pim_cache_state` with strictly reversible/read-only operations (zero SMTP send, zero `EXPUNGE`/delete). Removed `PIM_*_PASSWORD` secrets from `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos` (`mypai.yml`), and `pim-sync-local.yaml`; reduced `src/mypai/cli/local_pim.py` to a thin Gateway client behind `mypai pim`.
- **Unified Live Visibility & RAM-only trace invariant:** Introduced RAM-only `LiveCallRegistry` (`src/mypai/gateway/live_calls.py`, TTL eviction, ring buffer, `UiEventBus` SSE fan-out) and unified `GatewayLlmRunner` (`src/mypai/gateway/gateway_llm.py`, wrapping `RouterClient`, wired into `decisions.py` and `chat_memory.py`). Enforced strictly numeric/metadata Postgres writes in `principal_turn_telemetry` while streaming scrubbed ephemeral traces in RAM for Gateway calls and Dagu `omp-call`/`agy-call`/`llm-call` runs.
- **4-Layer GUI/Desktop E2E pyramid:** Added `tests/e2e/{webui,console,gnome}/` backed by an in-process ASGI mock Gateway (`tests/e2e/webui/mock_gateway.py`) shared by Layer 2 Playwright+`axe-core` and Layer 3 real GTK4+WebKitGTK 6.0 headless `weston`, plus Layer 4 headless GNOME Shell 51 verification.
- **Structural deduplication & security audit fixes:** Shared `/v1`↔`/ui` domain handlers for Board (`routes/board.py` ↔ `ui_board.py`), PIM/BioFeedback/Presence (`routes/{pim,principal_io}.py` ↔ `ui_host.py`), single `src/mypai/media_client.py` with `os.killpg` `xberg` cleanup (and `os.killpg` in `desktop/system_ops.py`), `DaguReverseProxy` `Location` header confinement, `POST /ui/login` brute-force backoff (`5` failures → `30s` `429`), `OmpMeshClient` disconnect recovery, `local-router` `local-tiny` `16k` overflow escalation to `chat` (`X-MyPAI-Fallback-From: tiny`) and benign `499` separation, Gateway `biofeedback.py` schema SSOT (43 WellTrack labels) with thin `BioFeedback.ts`, shared `src/omp-extensions/lib/approval-mode.ts`, and retired `pulse.ts` `1h` memory/`5m` CloudPager polling.

### User-Facing & Operational Changes

- **Unified `/wish` → Work Board `ideas` (`WK-*`):** Retired parallel `FB-*` queue (`bin/mypai-feedback`, `src/mypai/feedback_queue.py`); `/wish` and voice wishes now file `non_private` Work Board `ideas` cards with screenshot attachments.
- **New `hotrun-omp-real-home` privileged profile:** SHA-256 TOCTOU + `HIGH-RISK` approved detached 100% local Strata `omp` session (`sandbox-ctl hotrun --all-access`) steerable via `#/sessions` / `daemon.sock` with `$HOME` path scrubbing.
- **Unified preferences & design system:** Added `GET/PATCH /ui/preferences` Gateway facade aggregating Gateway DB prefs + host `DesktopBridgeClient` prefs, and canonical `skills/ui-design-system/SKILL.md` (OKLCH elevation, low-chroma hairlines, WCAG AA, screenshot gate).
- **First-class `mypai-gateway` Roster entity & Dagu live traces:** `#/sessions` backend exposes `mypai-gateway` live state/abort and structured `active_calls[]`/Call-Trees/router requests on Dagu runs; `benchmarks/bench_audio_igpu.py` benchmarks CPU vs iGPU ORT EPs for STT/TTS.

### Contracts & Surface Deltas

- **MCP Tools (46 total, +11 local-only PIM):** Added `pim_summary`, `pim_sync`, `pim_mail_list`, `pim_mail_read`, `pim_mail_draft`, `pim_mail_move`, `pim_mail_flag`, `pim_cal_list`, `pim_cal_upsert`, `pim_contacts_list`, `pim_contacts_upsert` (excluded for `admin-cloud`, `peer-cloud`, `limited`, `ephemeral=True`).
- **New HTTP routes:** `/v1/pim/{summary,status,sync,mail,mail/{id},mail/drafts,mail/{id}/move,mail/{id}/flag,calendar,calendar/events,contacts}`, `POST /v1/telemetry/turns/{call_id}/live`, UI-cookie `GET /ui/pim/summary`, `GET/PATCH /ui/preferences`, `GET /ui/sessions/live/{gateway,call/{call_id}}`, `POST /ui/sessions/gateway/abort/{call_id}`.
- **Build/CI & Packaging:** Added `make web-e2e`, `make console-e2e`, `make gnome-e2e`, `make e2e` (`make test`/`make all` ignore `tests/e2e` for fast offline runs); `.github/workflows/ci.yml` runs Layers 1–3; deleted `bin/mypai-feedback` and `src/mypai/feedback_queue.py`; added `webkitgtk-6.0` to `submodules/aur-packages/mypai-git/PKGBUILD`.

---

## Wave 2 — Console/WebUI OKLCH Overhaul, Host Control Plane (`Bauchbinde`/MPRIS+/Dedup), Personal Signal Ingestion & 6-Channel `AudioIntentRouter`

### Architectural Changes & Invariants

- **Test-guarded OKLCH design system & preference consolidation:** Introduced 4-tier OKLCH surface elevation + `color-mix(in oklab, ...)` low-chroma hairlines in `src/webui/src/app.css`; consolidated UI/GNOME/Console preferences into `Host | Presence & Config` backed by `GET/PATCH /ui/preferences` + `preferences`/`live_calls` SSE topics; fixed the Board card-delete 3-toast race via `AbortController` + monotonic sequence guard + `deletedCardIds` and fixed the Svelte 5 `$state` proxy crash in `BoardInspectorPane.svelte`.
- **Unified Host Control Plane & Desktop Deduplication:** Extended GNOME Shell 51 `mypai@mypai` with click-through `BauchbindeOverlay` (auto-paused in DND/calls/lock/fullscreen), extracted `src/mypai/desktop/mpris_ctl.py` (`MprisController` multi-player + auto-launch), added host `GET/PATCH /v1/preferences` + `POST /v1/banner` on `mypai-desktop-bridge`, and retired competing desktop stacks: deleted `src/mypai/desktop/{shortcuts,hotkey_setup,dialog}.py`, `bin/{mypai-hotkey-setup,mypai-ui-open}`, `mypai-control-plane.desktop`, and GSConnect telephony inference.
- **Settle-down & anti-spam personal signal ingestion (`src/mypai/ingest/`):** Deleted `src/mypai/gateway/channels/syncthing.py` (`SyncthingInboxWatcher`) and replaced it with `InstantDropWatcher` strictly on instant drop roots (`~/device/*/audionotes` + `~/device/inbox`), while bulk/archive roots (`bibliothek_dirs`, `device_camera_globs`, `device_documents_globs`, `screenshots_dir`) run exclusively via scheduled Dagu `mypai ingest scan` sharing `$LIFEOS_CWD/USER/STATE/signal-ingest-ledger.db` (`0600` WAL), declarative `$LIFEOS_CWD/USER/CONFIG/storage.yml`, settle-down debounce, bounded anti-spam batches, and `baseline_only` default. Added host-local `0600` `~/.omp/agent/LOCAL_ADDITIONS.local.md` learning store excluded from cloud/ephemeral/workflow runs.
- **Shared Desktop Audio Capture & 6-Channel `AudioIntentRouter`:** Extracted `src/mypai/desktop/audio_capture.py` (`DesktopAudioCaptureController`, `pw-record` + `parec` fallback) shared by `dictation.py` (Ch. 1) and `voice_note.py` (Ch. 2); upgraded `src/mypai/gateway/voice_notes.py` to a 3-stage pipeline (0-LLM fast-path → `GatewayLlmRunner` + `llguidance` multi-intent JSON → declarative `CHANNEL_POLICY`) wired to singleton `gateway_llm`, `desktop_bridge`, `biofeedback`, and `channel` in `app.py` (Ch. 4 `device_audionotes` structurally blocks per-item `Bauchbinde`/Signal spam; Ch. 5 wired in `inbound.py`; Ch. 3 & Ch. 6 M24 seams registered).

### User-Facing & Operational Changes

- **Console & WebUI UX:** Reordered dock & 2D spatial rows to `<logo> Chat (1) · Board (2) · PIM (3) · Sessions (4) · Host (5)`; added `F1–F5` everywhere, `Alt+1..5` in standalone Console, and focused composer `PgUp`/`PgDn` scrolling; split collapsed `Shipped` from `Parked` on Work Board; added pinned Lifecycle Header (`Current -> Next · In status`) above 4 remembered subtabs (`1 Overview · 2 Plan · 3 Evidence & Diff · 4 Activity`); split Row 5 into `Host | Presence & Config`; surfaced `mypai-gateway` in `#/sessions` Roster with abort + Dagu live tools/thinking/tokens/Call-Tree parity.
- **GNOME `Bauchbinde`, MPRIS+ & Console launcher:** Smooth click-through lower-third banners configurable via GNOME Prefs / `Presence & Config`; multi-player MPRIS selection & default player auto-launch; `mypai-console --open-browser [NEXT_PATH]` replaces `bin/mypai-ui-open`; notification `[Details...]`/`[Answer]` open `mypai-console` directly on the target `AP-`/`AK-` item.
- **Personal ingestion & multi-intent voice:** New `mypai ingest {scan,status,baseline,youtube,github-stars,consolidate-learning}` CLI, `personal-signal-ingest.yaml` & `personal-checklist-hitl.yaml` DAGs; desktop & Signal voice notes support multi-intent utterances (e.g., logging biofeedback + filing Board/chat intent) with sleek `Bauchbinde` / `✅` confirmations.

### Contracts & Surface Deltas

- **Unified `mypai` MCP (47 tools, `+1`):** Added `desktop_banner` (`admin`: 47, `admin-cloud`: 36, `coordinator`: 45) and extended `desktop_mpris` with `players | select_player | launch_default`.
- **New HTTP / D-Bus / GSettings surfaces:** Gateway `POST /v1/media/desktop-banner`; host bridge `GET/PATCH /v1/preferences`, `POST /v1/banner`, `GET /v1/media/players`; D-Bus `org.mypai.Shell.{ShowBanner,HideBanner}` and `org.mypai.DesktopBridge.{ShowBanner,BannerTriggered}`; GSettings `bauchbinde-{enabled,source-file,interval-sec,duration-ms}`.
- **Workflows & privacy:** Canonical Dagu DAGs `25` → `27` (`personal-signal-ingest.yaml`, `personal-checklist-hitl.yaml`); `routes/workflows.py` blocks `personal-*` DAGs for cloud callers.
- **Retirements & Packaging (`PKGBUILD`):** Deleted `bin/{mypai-hotkey-setup,mypai-ui-open}`, `src/mypai/desktop/{shortcuts,hotkey_setup,dialog}.py`, `src/mypai/gateway/channels/syncthing.py`, and `mypai-control-plane.desktop`; added `yt-dlp` to `optdepends` in `submodules/aur-packages/mypai-git/PKGBUILD`.

---

## Wave 3 — Tier 2 Parallel Security & Arch-Dedup Remediation

### Architectural Changes & Invariants

- **Complete 8-token cloud isolation across all Gateway endpoints:** Derived `GatewayConfig` token loading directly from `role_auth.ROLE_TOKEN_ENV_VARS` SSOT; added central `deny_cloud_restricted=True` rules on `/v1/chat/{turns,stream,starters}`, `/v1/voice-notes`, presence mutations, and private session management; blocked cloud access to private session turns, bulk peer inbox history, private attachments (`GET /v1/attachments/{id}`), private media input roots (`inbox_dir`/`syncthing.inbox_dir`/`attachments_dir`), private approval plans, private attention/overview/validity-calibration records, private Dagu DAG metadata, and `hotrun-omp-real-home`.
- **Host hardening & RAM-only telemetry:** Restricted `mpris_ctl.py` player launch strictly to explicit allowlisted `.desktop` IDs; scrubbed PIM backend/route errors; made `_strip_ephemeral_trace_metadata()` recursive; restricted `bauchbinde_source` to regular files under `$HOME` with a `256 KiB` cap in GNOME `runtime.js`; removed dead `include_pim=True` escape hatch.
- **Cross-track seam & SSOT unification:** Wired `storage.yml` audionote roots into `VoiceNoteRouter._effective_audio_roots()`; collapsed triplicated `/v1/audio/dictations` clients onto `LocalMediaClient.dictate_audio()`; made host bridge authoritative on read for host-owned `/ui/preferences` keys, unified `MAX_FONT_SCALE = 140`, retired `/ui/chat/settings` & `color_scheme` alias; threaded singleton `gateway_llm` into `ChatService`/`chat_memory`; consolidated `/ui/telemetry/*` into `routes/telemetry.py`; wired `load_local_additions_text()` into interactive local `omp_call.py`; routed `BioFeedback.ts:commitCheckinAnswers()` through `POST /v1/biofeedback/log`.

### User-Facing & Operational Changes

- Updated `omp/agent/skills/local-pim/SKILL.md` and active `omp/agent/prompts/*` (`lifeos-ops`, `morning-brief`, `evening-review`, `board-verifier`, `board-dedup`, `orchestrator`, `BioFeedback`) from retired `local-pim`/`board-stage`/`principal-ask` to `mypai pim`/`mypai board`/`mypai ask`.
- Added `"pim"` Console deep-link (`FOCUS_TARGET_TO_NEXT`), renamed `keybinding-inbox-dropdown` → `keybinding-inbox-console`, cleaned leftover `Dropdown*` symbols, and read Gateway `body_part_labels` SSOT in WebUI.

### Contracts & Surface Deltas

- **Retired route:** `GET/POST /ui/chat/settings` retired into `GET/PATCH /ui/preferences` (`friction_capture_enabled`).
- **Packaging (`PKGBUILD`):** Added `pipewire` and `playerctl` to `optdepends` in `submodules/aur-packages/mypai-git/PKGBUILD`.
