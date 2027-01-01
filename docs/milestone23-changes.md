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
