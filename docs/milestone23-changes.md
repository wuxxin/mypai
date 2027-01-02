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
