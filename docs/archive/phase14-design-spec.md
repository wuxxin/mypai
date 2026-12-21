# Phase 14 Design Spec — Stabilization, WebUI Polish, Integration-Centric Docs Overhaul & AUR `mypai-git` PKGBUILD

> **Status:** Locked via `/grill-me` (2026-12-21, clean baseline HEAD `7cdb128`) · **Execution Profile:** High-Throughput Swarm (`M0` single-threaded foundation → Wave 1 four strictly disjoint parallel `workspace: "share"` tracks `T1`–`T4` → Coordinator merge → mandatory Tier 2 `security-arch-auditor` Pre-Packaging Gate → Wave 2 AUR `mypai-git` packaging `T5` + `namcap`/FHS verification → Principal-approved live cutover, all 5 live unlocks & full interactive Principal E2E Gate `Phases 0 → 14`).

---

## 1. Objective & Architectural Principles

Phase 14 is the **stabilization, packaging, and documentation cap** that closes out the active MyPAI roadmap on top of the Phase 11–13 architecture:

- **FHS-clean, `namcap`-clean Arch packaging (`mypai-git`) without clobbering dev iteration:** Package the entire MyPAI control plane, CLI wrappers, `sandbox-ctl`, Python package, manifests, configs, skills, plugins, Dagu workflows, compiled Svelte 5 WebUI (`web-dist`), and offline `diff-renderer` as a single architecture-independent VCS package (`submodules/aur-packages/mypai-git/`, `arch=('any')`, `provides=('mypai')`, `license=('MIT')`) while preserving conflict-free `/usr/bin` ownership (keeping `omp`/`agy`/`claude`/`codex` user-scoped in `~/.local/bin/`) and clean dual-mode resolution between system-installed `/usr/share/mypai` and dev-repo `LAUNCHER_INSTALL_SOURCE`.
- **Integration-centric documentation with zero strict-mode warnings:** Stay on Material for MkDocs (`mkdocs.yml`, dropping unused `include-markdown`; Zensical deferred closer to the May 5, 2027 EOL), enforce `mkdocs build --strict` in `make docs` (`0` warnings, eliminating all 148 broken/outside-`docs/` warnings), restructure around **what MyPAI uniquely provides — the integration layer** (*Integration Architecture* / *Subsystem Contracts* / *Operator Runbooks* + collapsed `Archive`), delete obsolete plan notes, and consolidate `docs/inference/` around active backends.
- **Principal-grade WebUI polish & real-time observability:** Add a CSP-safe `System | Light | Dark` theme switcher (`localStorage['mypai-color-scheme']`, default `System`), 1-click HeaderBar access to active sessions & turn telemetry, brighter emerald/green active-running indicators across all surfaces, and a toggleable **Live Trace** (`Tools & Thinking`) sub-overlay inside `Principal Chat` fed by live SSE thinking and tool-execution events from `chat.py`.
- **Zero-compromise security, hygiene & live verification:** Enforce `artifact_dir` root containment (Phase 13 auditor `P2-3`), purge the temporary `/v1/audio/dictations` `404/405/501` fallback, fail fast when `bun` is missing during dev-repo `web-dist` builds, execute the dedicated read-only Tier 2 `security-arch-auditor` pre-packaging gate before `T5`, complete all 5 live host unlocks (`silero_vad.onnx` + Voice calibration, Validity Gate calibration review + conditional `auto_approve_low_risk: true` flip, opt-in `Super+Shift+A` GNOME hotkey, FIM A/B + live Zed check, live PIM activation via `session:lifeos-ops`), and sign off with the full interactive Principal E2E battery across **Phases `0 → 14`**.

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

| Boundary / Surface | Phase 14 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **AUR `mypai-git` FHS & `/usr/bin` Ownership** | Single `arch=('any')` package installing `/usr/bin/*`, `/usr/lib/python*/site-packages/mypai`, and `/usr/share/mypai/{manifests,config,skills,plugins,workflows,omp,gemini,omp-extensions,web-dist,diff-renderer,wrappers}`. | Never installs `/usr/bin/omp` (owned by `oh-my-pi-git`), `/usr/bin/agy` (owned by Antigravity), `/usr/bin/claude`, or `/usr/bin/codex`. Those thin shadow wrappers ship in `/usr/share/mypai/wrappers/` and are installed strictly into user `$HOME/.local/bin/` by `mypai.yml` hooks. `mypai-git.install` never mutates user homes or restarts user systemd units from root `pacman` hooks. |
| **Dual-Mode Resolution (`dev-repo` vs `/usr/share/mypai`)** | Explicit deterministic precedence in `sandbox-ctl`, `defaults.py`, `mypai.yml`, `local-inference.yml`, `render-diff-html`, and `bin/*` Python launchers. | Dev-repo mode (`LAUNCHER_INSTALL_SOURCE` pointing to a git checkout) installs into `~/.local/{bin,share/mypai}` and takes precedence over `/usr/lib/python*/site-packages/mypai` and `/usr/share/mypai/*` (`_bootstrap_src()` checks `XDG_DATA_HOME/mypai/src` before site-packages). System-package mode (`LAUNCHER_INSTALL_SOURCE=/usr/share/mypai`) consumes system site-packages and prebuilt `/usr/share/mypai/{web-dist,diff-renderer}` with zero `bun` execution at `sandbox-ctl install` time and zero implicit magic. |
| **Work-Board `artifact_dir` Containment (Phase 13 `P2-3`)** | Validate `artifact_dir` on write (`board.py`) and read (`routes/ui.py` `diff.html` endpoint). | `artifact_dir.resolve()` MUST satisfy `is_relative_to(local_work_root)` (for `private_required` cards) or `is_relative_to(cloud_work_root)` (for `non_private` cards), rejecting symlinks, traversal, or arbitrary DB-injected paths with HTTP `403` / `ValueError`. |
| **WebUI Theme Toggle & Strict CSP** | `System | Light | Dark` switcher (`localStorage['mypai-color-scheme']`, default `System`) + `Live Trace` toggle. | Zero inline `<script>` tags (`script-src 'self'` unchanged). Theme bootstrapping uses CSS `:root { color-scheme: light dark; }` + external Vite-hashed script under `/ui/assets/` before Svelte mount so both `System` and explicit `Light`/`Dark` modes avoid FOUC without relaxing CSP. `ui_login.py` remains `script-src 'none'` using native CSS `light-dark()`. |
| **Chat Live Trace SSE (`chat_thinking_delta` & Tool Previews)** | Extend `chat.py` `_handle_rpc_frame` to publish bounded thinking deltas and tool args/result previews over `/ui/events`. | SSE `/ui/events` remains strictly UI-cookie authenticated (`401` without cookie). Tool `args_preview`, `partial_output`, and `result_preview` are length-capped (`<= 240` chars for args, `<= 400` chars for output/result) and scrubbed through a secret-redaction filter (Bearer tokens, API keys, `kpxc://` values, password/secret keys) before publishing. |
| **Live PIM Activation & `$LIFEOS_CWD/AGENTS.md` Trim** | Coordinate live `$LIFEOS_CWD/PIM/config/` setup and stale pin cleanup in `$LIFEOS_CWD/AGENTS.md`. | Cloud harnesses remain strictly unable to mount or read `~/agent-private/lifeos`. All edits inside `$LIFEOS_CWD` and PIM verification run through local `session:lifeos-ops` via `peers-mcp` (and Principal-managed KeePassXC entries). Gateway PIM privacy split (`GET /ui/pim` cookie-only vs non-PII `GET /v1/pim/summary`) remains untouched. |
| **Work-Board Validity Gate Live Flip** | Review real calibration metrics (`GET /{v1,ui}/board/validity-calibration`) and conditionally flip `board.validity_gate.auto_approve_low_risk: true`. | Flip ONLY after Principal review confirms calibration precision `>= 90%` with zero false `approve` verdicts on reviewed low-risk cards. High-risk cards, `private_required` downgrades, and `ship` approvals remain Principal-gated regardless of this flag. |
| **Pre-Packaging Tier 2 `security-arch-auditor` Gate** | Mandatory read-only audit after Wave 1 merge and **before** Wave 2 `mypai-git` packaging. | Audits full-stack confinement (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`), WebSocket/streaming audio CSWSH/auth, `artifact_dir` containment, chat Live Trace redaction, dead script/config residue, and FHS/packaging readiness. |

---

## 3. Locked Subsystem Contracts

### 3.1 Dual-Mode Install Plumbing & Security/Hygiene Fixes (`T1`)

#### 1. `artifact_dir` Root Containment (`P2-3`)

- Add a shared helper (e.g., `validate_board_artifact_dir(artifact_dir: str | Path, *, local_work_root: Path, cloud_work_root: Path, privacy_scope: str | None = None) -> Path`) used by both:

    - `src/mypai/gateway/board.py` (when persisting evidence packs from `board-stage verify` / stage completion), and
    - `src/mypai/gateway/routes/ui.py` (when serving `GET /ui/board/cards/{card_id}/evidence/{pack_id}/diff.html`).

- Rules:

    - Reject empty strings, NUL bytes, relative paths, and paths whose `.resolve()` is not strictly inside `local_work_root.resolve()` (when `privacy_scope == "private_required"`) or `cloud_work_root.resolve()` (when `privacy_scope == "non_private"`), or either configured root when `privacy_scope` is unspecified.
    - Verify `(resolved_artifact_dir / "diff.html").resolve()` stays directly inside `resolved_artifact_dir` (`parent == resolved_artifact_dir` and regular file).
    - Return HTTP `403` on containment violations in `routes/ui.py` and raise `BoardError(..., status_code=400)` on invalid write payloads in `board.py`.

#### 2. Post-Cutover Hygiene Cleanups

- **Purge temporary dictation fallback (`src/mypai/gateway/media.py`):** Remove the temporary `if resp.status_code in (404, 405, 501):` fallback to `/v1/audio/transcriptions` and `used_legacy_stt` flag. `/v1/audio/dictations` on `local-router` `:21080` is live and already handles internal `local-tiny` failure fail-safely (`cleanup_fallback: true`).
- **Fail fast on missing `bun` in dev-repo `web-dist` build (`mypai.yml`):** In both `host_install` and `install` hooks, when building from a dev repo (`[ -d "${SRC}/web" ]` and no prebuilt `${SRC}/web-dist`), require `command -v bun >/dev/null 2>&1 || { echo "Error: bun is required to build web-dist from source" >&2; exit 1; }` instead of silently skipping the build.

#### 3. Explicit Dual-Mode Resolution (`/usr/share/mypai` vs Dev-Repo `LAUNCHER_INSTALL_SOURCE`)

- **Canonical system data root:** `SYSTEM_MYPAI_SHARE_DIR = Path("/usr/share/mypai")` in `src/mypai/defaults.py`.
- **WebUI `web-dist` resolution (`defaults.py`, `config/gateway.yml`, `routes/ui.py`):**

    - Set `ui.dist_dir: null` (or omit hardcoded `~/.local/share/mypai/web-dist`) in `config/gateway.yml` so `default_web_dist_dir()` resolves deterministically:
      1. `MYPAI_UI_DIST_DIR` environment variable (if non-empty),
      2. `ctx.config.ui.dist_dir` (if explicitly configured in `gateway.yml`),
      3. `~/.local/share/mypai/web-dist` (if `index.html` exists — dev-repo mode),
      4. `/usr/share/mypai/web-dist` (if `index.html` exists — AUR system-package mode),
      5. Otherwise falls back to `~/.local/share/mypai/web-dist` (causing `/ui` to fail clearly with HTTP `503`).

- **`diff-renderer` resolution (`bin/render-diff-html`):** Resolve in strict order:
  1. `${XDG_DATA_HOME:-$HOME/.local/share}/mypai/diff-renderer` (if `render.ts` + `node_modules` exist — dev-repo override),
  2. `/usr/share/mypai/diff-renderer` (if `render.ts` + `node_modules` exist — AUR system-package mode),
  3. `${REPO_ROOT}/tools/diff-renderer` (in-repo execution).
- **Python launcher precedence (`bin/*` Python entrypoints + `bin/local-router`):**

    - Update `_bootstrap_src()` in Python launchers under `bin/` so if `${XDG_DATA_HOME:-$HOME/.local/share}/mypai/src/mypai` exists (dev-repo install), it is prepended to `sys.path` **before** importing `mypai`; otherwise `import mypai` resolves cleanly from system `/usr/lib/python*/site-packages/mypai`, falling back to `Path(__file__).resolve().parent.parent / "src"` for direct repo invocation.
    - Keep `bin/omp`, `bin/agy`, and `bin/lifeos` resolving `omp-call` / `agy-call` via sibling directory first, then `PATH` (`command -v omp-call`), so user `~/.local/bin/{omp,agy}` wrappers work seamlessly when `omp-call`/`agy-call` live in `/usr/bin/`.

- **`bin/sandbox-ctl` manifest & `install_source` handling:**

    - When `sandbox-ctl install <app> --new-config-from <path>` receives `/usr/share/mypai/manifests` (or `/usr/share/mypai/manifests/<app>.yml`), normalize `install_source` to `/usr/share/mypai` (the parent data root containing `config/`, `skills/`, `plugins/`, `workflows/`, `omp/`, `gemini/`, `omp-extensions/`, `web-dist/`, `diff-renderer/`, `wrappers/`).
    - When `sandbox-ctl install <app>` is run without `--new-config-from` and `~/.config/systemd/user/<app>.yml` does not exist yet, check `/usr/share/mypai/manifests/<app>.yml` before falling back to `default_yaml_template(app)` (setting `install_source: /usr/share/mypai`).
    - When `sandbox-ctl` itself is invoked from `/usr/bin/sandbox-ctl` (system-installed package), `cmd_install` does NOT blindly overwrite `~/.local/bin/sandbox-ctl` unless invoked from a non-`/usr` dev path (and generated wrapper stubs invoke `sandbox-ctl` from `~/.local/bin/sandbox-ctl` if present, else `/usr/bin/sandbox-ctl`).
    - **`${LAUNCHER_BIN_DIR}` expansion:** `sandbox-ctl` exports and expands `${LAUNCHER_BIN_DIR}` cleanly in manifest `cmd:`, `args:`, `desktop:` `exec:`/`try_exec:`, and hooks — resolving to `/usr/bin` when `install_source == "/usr/share/mypai"` (system-package mode) and `$HOME/.local/bin` in dev-repo mode. Service/helper `cmd:` entries in `mypai.yml` and `local-inference.yml` (`mypai-principal-gateway`, `mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`, `local-router`, `strata-launcher`, `sherpa-stt-ctl`, `kokoro-ctl`) and `desktop:` entries (`mypai-ui-open`, `mypai-attention`) use `${LAUNCHER_BIN_DIR}/<cmd>` so identical manifests generate valid absolute `ExecStart=` and `.desktop` paths in both modes!
    - **`--upgrade-source` in `mypai.yml` / `system_ops.py`:** Pass `${LAUNCHER_INSTALL_SOURCE}` (or omit git preflight when `--upgrade-source` points to `/usr/share/mypai`) so dev-repo hosts retain full git-preflight `scriptcopy -> install -> restart` while AUR system-package installs treat `/usr/share/mypai` cleanly as manifest-reinstall-only (system binaries/assets upgraded via `pacman`).
    - Update `mypai.yml` and `local-inference.yml` hooks to branch cleanly on system-package mode (`[ -d "${SRC}/web-dist" ] && [ -d "${SRC}/wrappers" ]`, i.e., `/usr/share/mypai`):
      - **System-package mode (`/usr/share/mypai`):** Does NOT copy `src/mypai`, `bin/*`, `web-dist`, or `diff-renderer` into `~/.local/`; installs user-scoped config (`gateway.yml`, `inference/*`, `dagu/*`), `~/.omp/agent/*`, `~/.gemini/*`, `skills/`, `plugins/`, `omp-extensions/`, and only the user PATH shadow wrappers `~/.local/bin/{omp,agy,claude,codex}` (from `${SRC}/wrappers/{omp,agy}` + symlinks to `/usr/bin/{claude-shim,codex-shim}`).
      - **Dev-repo mode (`~/agent-shared/code/mypai`):** Preserves the exact current behavior (copies `src/mypai/`, `bin/*`, installs `diff-renderer`, builds `web-dist` via `bun` failing fast if `bun` is missing, deploys all configs/skills/workflows).
      - Verify `src/mypai/desktop/system_ops.py` continues running `scriptcopy -> install -> restart` seamlessly in dev-repo mode on this host.

---

### 3.2 Backend Live Chat Trace SSE & Active-Session Telemetry (`T2`)

#### 1. Streaming Thinking & Tool Execution Events (`src/mypai/gateway/chat.py`)

Extend `PrincipalChatController._handle_rpc_frame()` (non-maintenance turns only) to publish structured live-trace events on the existing UI-cookie-authenticated SSE `chat` channel:

- **`chat_thinking_delta`:** On `message_update` frames containing thinking/reasoning deltas (`assistantMessageEvent.type == "thinking_delta"` or equivalent `extract_thinking_delta(frame)` helper), publish:

    ```json
    {
      "type": "chat_thinking_delta",
      "session_id": "...",
      "source_channel": "ui|messenger|terminal",
      "delta": "..."
    }
    ```

    Cap individual chunk size (e.g. `<= 1024` chars) and track per-turn thinking accumulator bounded to `16_384` chars.

- **`chat_tool_status` (enriched `running` / `update` / `done` / `error`):**
  - On `tool_execution_start`: capture `tool_call_id` (`frame.get("toolCallId")`), record monotonic start timestamp, build a concise secret-scrubbed `args_preview` (`<= 240` chars from `frame.get("args")`), and publish `{type: "chat_tool_status", session_id, source_channel, tool_call_id, tool, status: "running", args_preview}`.
  - On `tool_execution_update`: extract bounded secret-scrubbed `partial_output` (`<= 400` chars) and publish `{type: "chat_tool_status", session_id, source_channel, tool_call_id, tool, status: "running", partial_output}`.
  - On `tool_execution_end`: compute `duration_ms`, extract bounded secret-scrubbed `result_preview` (`<= 400` chars), and publish `{type: "chat_tool_status", session_id, source_channel, tool_call_id, tool, status: "error"|"done", duration_ms, result_preview}`.
- **Secret redaction helper (`redact_trace_preview(text: str) -> str`):** Scrubs Bearer/JWT tokens, `sk-...` / `ghp_...` / `hf_...` API keys, `kpxc://` resolved values, and `password`/`token`/`secret`/`authorization` assignments before any trace preview enters SSE.

#### 2. Active Sessions & Running Turn Telemetry Summary (`src/mypai/gateway/overview.py`)

- Ensure `GET /ui/overview` (and `GET /v1/overview`) exposes a lightweight deterministic `active_runs` summary object (computed from existing in-memory `SessionManager` + `BoardService` + `TurnRegistry` with zero extra DB queries or polling):

    ```json
    {
      "active_sessions": 1,
      "busy_sessions": 1,
      "running_turns": 1,
      "active_board_cards": 0,
      "total_running": 1
    }
    ```

- Emit a lightweight `sessions` SSE event on session busy/idle state transitions (if not already emitted) so `HeaderBar` and `SystemDrawer` stay live in real time.

---

### 3.3 Svelte 5 WebUI: System/Light/Dark Theme, Bright Running Indicators & Chat Live Trace (`T3`)

#### 1. `System | Light | Dark` Color-Scheme Switcher

- **Storage & default:** `localStorage.getItem('mypai-color-scheme')` accepting `'system' | 'light' | 'dark'`, defaulting to `'system'` on fresh browser profiles.
- **CSP-safe FOUC-free bootstrap:**
  - `web/index.html` drops hardcoded `class="dark"` and dark-only body utility classes; keeps `<meta name="color-scheme" content="dark light" />`.
  - `web/src/app.css` declares Tailwind v4 `@custom-variant dark (&:where(.dark, .dark *));` plus `:root { color-scheme: light dark; }`, `html.light { color-scheme: light; }`, `html.dark { color-scheme: dark; }`, and semantic base surface/prose/scrollbar tokens using `light-dark(...)`.
  - `web/src/lib/theme.svelte.ts` exports `themeStore` (`preference`: `'system' | 'light' | 'dark'`, `resolved`: `'light' | 'dark'`, `setPreference()`, `cycle()`) reacting to `window.matchMedia('(prefers-color-scheme: dark)')` changes and toggling `document.documentElement.classList` (`dark` / `light`).
  - `web/src/main.ts` calls `initTheme()` synchronously as its very first statement before mounting `App.svelte` (zero inline `<script>`, preserving strict `script-src 'self'` CSP).
- **UI control (`HeaderBar.svelte`):** Compact 3-state segmented control (`System | Light | Dark` with crisp Sun/Moon/Monitor icons and `aria-pressed` / `title` tooltips) in `HeaderBar` for 1-click switching.
- **Full component parity:** Audit and update all Svelte components (`App.svelte`, `HeaderBar.svelte`, `AttentionView.svelte`, `BoardView.svelte`, `BoardCardDetailModal.svelte`, `ValidityCalibrationPanel.svelte`, `ChatView.svelte`, `VoiceModePanel.svelte`, `PimView.svelte`, `ActivityView.svelte`, `SystemDrawer.svelte`, `PlanPreviewModal.svelte`, `ToastContainer.svelte`, `AttachmentGallery.svelte`, `UiSurfaceRenderer.svelte`, `UiSurfaceNode.svelte`, `CallTreeBranch.svelte`, `ProcTreeBranch.svelte`) so Light mode has crisp contrast (`bg-slate-50` / `bg-white` cards, `border-slate-200`, `text-slate-900` / `text-slate-600`) and Dark mode preserves the existing deep slate look (`dark:bg-slate-950`, `dark:bg-slate-900`, `dark:border-slate-800`, `dark:text-slate-100`).

#### 2. Easy-Access Active Sessions / Turn Telemetry & Brighter Green Running Indicators

- **HeaderBar 1-click Sessions / Telemetry pill:** Add a prominent pill button right in `HeaderBar` showing active/running count (e.g., `Sessions · N running` or `Turns · Live`). Clicking opens `SystemDrawer` directly on the `Sessions` tab (where live RPC sessions, `One-Offs`, and `Call Tree` turn telemetry live).
- **Bright green running visual language:** Across `HeaderBar`, `SystemDrawer` (`Sessions`, `Processes`, `Inference`), `BoardView` (`planning`/`building`/`verifying` cards), `ChatView` (generating/tool-running state), and `ActivityView`, standardize active/running items with vivid emerald/green styling (`bg-emerald-500/20 text-emerald-700 dark:text-emerald-300 border-emerald-500/60 ring-1 ring-emerald-400/40 shadow-[0_0_12px_rgba(16,185,129,0.28)]` + pulsing bright `bg-emerald-400` dot) so anything currently executing pops visually in both Light and Dark themes.

#### 3. Principal Chat Live Trace (`Tools & Thinking`) Sub-Overlay

- **Toggle control:** Add a compact toggle button (`Live Trace` / `Tools & Thinking`) in `ChatView` header next to `Voice Mode`, persisted in `localStorage['mypai-chat-trace']` (default `false` so chat stays calm unless toggled on; shows a bright green pulsing badge dot on the toggle button whenever tools or thinking are actively streaming even when collapsed!).
- **Sub-overlay UI (`web/src/components/ChatLiveTraceOverlay.svelte`):** When toggled ON, renders a docked, scrollable sub-overlay panel inside the `ChatView` viewport (above the composer, max height ~38% of chat pane, collapsible/clearable without blocking message reading) displaying:
  - Active turn status pill (bright green pulsing while generating, idle summary when finished) + 1-click **"Open Call Tree ↗"** button opening `SystemDrawer` → `Sessions` (`Call Tree`).
  - **Active & Recent Tools list:** Each `tool_call_id` card shows tool name, status badge (bright green pulsing `running`, emerald `done`, rose `error`), elapsed `duration_ms`, collapsible `args_preview`, and live `partial_output` / `result_preview`.
  - **Live Thinking stream:** Monospace collapsible/auto-scrolling block rendering `chat_thinking_delta` chunks for the active turn (cleared automatically when a new turn begins).
- **Store & unit tests (`web/src/lib/store.svelte.ts`, `web/tests/`):** Handle `chat_thinking_delta` and enriched `chat_tool_status` SSE frames cleanly in `appStore` + add unit tests for theme preference resolution/persistence, active-run badge derivation, and Live Trace state transitions.

---

### 3.4 Full Integration-Centric Docs Overhaul & `mkdocs --strict` Gate (`T4`)

#### 1. Engine & Build Gate

- Keep **Material for MkDocs** (`mkdocs.yml`), drop unused `include-markdown` from `mkdocs.yml` and `mkdocs-include-markdown-plugin` from `pyproject.toml`.
- Switch `Makefile` `docs` and `docs-online-build` targets to **`mkdocs build --strict`** so any broken link, missing nav page, or invalid anchor fails CI immediately.
- Convert all repo-outside-`docs/` relative links (`../mypai.yml`, `../config/gateway.yml`, `../workflows/dagu/dags/*.yaml`, `../bin/*`, `../omp/agent/*`) to inline code paths (`` `mypai.yml` ``, `` `config/gateway.yml` ``) so both `file://` offline builds and HTTP builds produce **0 warnings**.

#### 2. 3-Pillar Integration-Centric Navigation (`mkdocs.yml`)

Reorganize `mkdocs.yml` around MyPAI's unique integration layer:

1. **Overview:** `index.md` (crisp platform overview + integration map + quickstart for AUR & dev-repo modes).
2. **Integration Architecture:**
   - `architecture.md` (end-to-end integration of LifeOS, `omp`, `agy`, local inference, Principal Gateway, Dagu, and `sandbox-ctl`; trust boundaries & privacy isolation)
   - `diagrams.md` (Mermaid schematics updated through Phase 14: Svelte 5 SPA, PIM split, Realtime Voice WS, `local-fim`, dual-mode AUR/dev install)
   - `sandbox-manifests.md` (4-manifest deny-by-default confinement contract)
   - `host-topology.md` (ports, VRAM/iGPU map, storage layout, Installed-Files SSOT Map covering both dev-repo and AUR `/usr/share/mypai` FHS layout)
3. **Subsystem Contracts:**
   - `principal-gateway.md` (Attention Contract, Svelte 5 SPA + Light/Dark + Live Trace, Work Board + Validity Gate, PIM Privacy Split, Realtime Voice, GSConnect)
   - `gateway-reference.md` (HTTP/SSE/WS API reference, schemas, GNOME/Signal formatting)
   - `mcp-servers.md` (4-server MCP spine: `local-tools`, `peers`, `principal`, `workflow`)
   - `services.md` (3-layer systemd split, Pulse, Dagu v2.31.1 7-queue/20-DAG workflows)
   - `execution-tiers.md` (unified CLIs, runners, `llm-call`, `llm-judge`, `local-media`, `local-pim`)
   - `sandbox-ctl.md` (`sandbox-ctl` v2 engine, dual-mode `LAUNCHER_INSTALL_SOURCE` / `/usr/share/mypai`)
   - `lifeos-omp-architecture.md` (`OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `SecretCanary.ts` overlay, guards)
   - `omp-runtime.md` (trimmed to MyPAI-specific `omp` runtime config, extensions, memory & subagents — cutting redundant upstream `omp` manual prose)
   - **Local Inference Stack (`docs/inference/`):** Consolidate around active MyPAI integration contracts (retiring redundant upstream `llama.cpp` manual prose in `llama-usage.md` and consolidating inactive `rerank.md` / `image.md` into an "On-Demand / Parked Backends" section inside `inference/index.md`):
     - `inference/index.md` (Overview, VRAM/iGPU budget, `local-download active-models`, On-Demand/Parked backends)
     - `inference/router.md` (Router `:21080`, `X-Client-Id`, SSE `/v1/events`, `/v1/audio/dictations`, `WS /v1/realtime` Silero VAD)
     - `inference/chat-strata.md` (dGPU Strata `:20080` + S3 sleep hook)
     - `inference/igpu-backends.md` (Confined iGPU `Vulkan0` backends: `local-tiny` `:20081`, `local-embedding` `:20082`, `local-fim` `:20083` + Zed integration — superseding standalone `embedding.md` and `llama-usage.md`)
     - `inference/voice-audio.md` (CPU `sherpa-onnx` STT `:20090`, CPU passive `kokoro-onnx` TTS `:20095`, briefings & Realtime Voice — superseding separate `speech-to-text.md` & `text-to-speech.md`)
     - `inference/validity-gate-evals.md` (Work-Board Validity Gate & Controller Evals)
4. **Operator Runbooks & Lifecycle:**
   - `e2e-testing.md` (Cumulative Phases `0 → 14` interactive E2E battery, adding **Part 14**)
   - `core-upgrade-flow.md` (Gateway `/v1/system/{upgrade,restart}` & AUR `mypai-git` build/install flow)
   - `lifeos-upgrade-runbook.md` (LifeOS fresh install & overlay rebase runbook)
   - `phase-playbook.md` (Reusable phase design & `/swarm` playbook)
   - `history.md` (Condensed Phases 0–14 history linking `archive/phase8..14-design-spec.md`)
   - `todo.md` (Roadmap status & parked backlog)
5. **Archive:**
   - `archive/phase8-design-spec.md` through `archive/phase13-design-spec.md` moved into `docs/archive/` during `T4`; `docs/phase14-design-spec.md` remains linked directly while active and moves to `docs/archive/phase14-design-spec.md` at Phase 14 closeout.

#### 3. Deleted Legacy Docs

- Delete `docs/a2ui-design-plan-notes.md` (and fix broken `a2ui-design-note.md` nav entry).
- Delete `docs/principal-work-board-plan-notes.md`.
- Delete superseded `docs/inference/{llama-usage,embedding,rerank,speech-to-text,text-to-speech,image}.md` once their MyPAI-specific integration facts are folded into `inference/{index,igpu-backends,voice-audio}.md`.

---

### 3.5 AUR `mypai-git` PKGBUILD (`submodules/aur-packages/mypai-git/`, `T5`)

Follows `submodules/aur-packages/AGENTS.md` and the `archlinux-pkgbuild` skill strictly:

- **Package metadata:**
  - `pkgname=mypai-git`, `_pkgname=mypai`, `arch=('any')`, `license=('MIT')`
  - `url="https://github.com/wuxxin/mypai"`
  - `provides=('mypai' 'sandbox-ctl')`, `conflicts=('mypai' 'sandbox-ctl')`
  - `source=("${_pkgname}::git+https://github.com/wuxxin/mypai.git")`, `sha256sums=('SKIP')`
  - `pkgver()`: `git describe --long --tags --abbrev=7` if tags exist, else `printf "0.3.0.r%s.g%s" "$(git rev-list --count HEAD)" "$(git rev-parse --short=7 HEAD)"` (clean monotonic PEP/Arch VCS version).
  - `install=mypai-git.install`: prints concise post-install / post-upgrade operator hints (`sandbox-ctl install mypai --new-config-from /usr/share/mypai/manifests`, etc.) without mutating `$HOME` or systemd units.
- **Dependencies (direct only, verified via `pacman -Q`, zero `base`/`base-devel` padding):**
  - `depends`: `bubblewrap`, `gtk4`, `libadwaita`, `libnotify`, `python`, `python-asyncpg`, `python-dbus-fast`, `python-gobject`, `python-httpx`, `python-httpx-sse`, `python-mcp`, `python-pillow`, `python-pydantic`, `python-pydantic-settings`, `python-starlette`, `python-watchfiles`, `python-websockets`, `python-yaml`, `uvicorn`.
  - `makedepends`: `bun`, `git`, `python-build`, `python-installer`, `python-setuptools`, `python-wheel`.
  - `optdepends`: `bun` (LifeOS extensions & offline diff-renderer runtime), `dagu` (workflow scheduler), `keepassxc` (sandbox secret storage), `llama.cpp` (iGPU `local-tiny`/`local-embedding`/`local-fim`), `oh-my-pi-git` (local `omp` agent harness), `postgresql` (Principal Gateway database), `python-onnxruntime` (Silero VAD / sherpa-onnx / kokoro-onnx), `signal-cli` (Signal messenger daemon), `strata-engine-git-hip` (local MoE chat inference), `syncthing` (device inbox sync), `uv` (`omp` Python plugin venv), `xberg` (local document extraction), `ffmpeg` (audio transcoding).
- **`build()`:**
  1. `python -m build --wheel --no-isolation` (builds `mypai` wheel from `pyproject.toml`).
  2. Build Svelte 5 SPA: `(cd web && bun install --frozen-lockfile && bun run build)` → static HTML/CSS/JS in `web/dist/` (zero `.node`/`.so` runtime artifacts shipped).
  3. Install pure-JS `diff-renderer` deps: `(cd tools/diff-renderer && bun install --frozen-lockfile --production)` (verified pure JS: `diff2html` + `highlight.js`, zero native `.node`/`.so` blobs).
- **`package()` FHS layout:**
  - `python -m installer --destdir="$pkgdir" --prefix=/usr dist/*.whl` → `/usr/lib/python*/site-packages/mypai/` only (`[project.scripts]` removed from `pyproject.toml` in `M0` so `bin/*` is the single canonical source of truth for all CLI executables, preserving `AGY_EPHEMERAL=1` guards and `_bootstrap_src()` dev-repo precedence).
  - `/usr/bin/*`: all MyPAI launchers & `sandbox-ctl` **except** `omp` and `agy` (and keeping `claude-shim`/`codex-shim`, never `/usr/bin/{claude,codex}`).
  - `/usr/share/mypai/wrappers/{omp,agy}`: user-scoped shadow wrappers installed into `~/.local/bin/` by `mypai.yml`.
  - `/usr/share/mypai/manifests/{mypai,local-inference,signal,syncthing}.yml`
  - `/usr/share/mypai/config/` (`gateway.yml`, `inference/*`, `zed/settings.fim.json`)
  - `/usr/share/mypai/skills/`, `/usr/share/mypai/plugins/`, `/usr/share/mypai/workflows/dagu/`
  - `/usr/share/mypai/omp/agent/`, `/usr/share/mypai/gemini/`, `/usr/share/mypai/omp-extensions/`
  - `/usr/share/mypai/web-dist/` (compiled Svelte 5 SPA)
  - `/usr/share/mypai/diff-renderer/` (`package.json`, `bun.lock`, `render.ts`, `node_modules/`)
  - `/usr/share/licenses/mypai-git/LICENSE`
  - `/usr/share/doc/mypai-git/README.md`
- **Verification & AUR hygiene:**
  - Include `submodules/aur-packages/mypai-git/.gitignore` (`*.tar*`, `*.pkg.tar*`, `src/`, `pkg/`, `.BUILDINFO`, `.PKGINFO`, `.MTREE`).
  - Build locally against the merged Phase 14 commit (note non-chroot caveat if `devtools`/`pkgctl` is absent, per `archlinux-pkgbuild` skill).
  - Run `namcap -i PKGBUILD` and `namcap -i mypai-git-*.pkg.tar.zst` until **zero errors** and zero actionable warnings.
  - Smoke-test package contents in an isolated staging/temp `$HOME` (`bsdtar -xf` + `PYTHONPATH` + `sandbox-ctl render` + `default_web_dist_dir` + `render-diff-html` resolution) without disturbing this host's dev-repo setup.
  - Generate `.SRCINFO` (`makepkg --printsrcinfo > .SRCINFO`) and update `submodules/aur-packages/README.md`.

---

## 4. Milestone & `/swarm` Topology (Disjoint File Ownership)

Phase 14 executes under the **High-Throughput Swarm Profile** (Neon High Coordinator; `M0` single-threaded foundation → Wave 1 four strictly disjoint `workspace: "share"` tracks `T1`–`T4` → Coordinator merge → mandatory Tier 2 `security-arch-auditor` Pre-Packaging Gate → Wave 2 `T5` AUR `mypai-git` packaging → Step 4 live cutover, all 5 live unlocks & full interactive Principal E2E Gate).

| Stage / Track | Model | Strictly Disjoint Editable File Ownership (`You own`) | Explicit `Do NOT touch` |
| :--- | :--- | :--- | :--- |
| **`M0` — Spec Lock, Root `LICENSE` & Clean Baseline** | Neon High (Coordinator, single-threaded) | `docs/phase14-design-spec.md`, `LICENSE` (MIT), `pyproject.toml` (align `[project.scripts]` & drop `mkdocs-include-markdown-plugin`), `mkdocs.yml` (link `phase14-design-spec.md`, drop `include-markdown`) | Runtime feature code (`src/`, `bin/`, `web/`), `mypai.yml`, `local-inference.yml`, `submodules/aur-packages/`, bulk docs restructure. Commit clean green `HEAD` before Wave 1. |
| **T1 — Security/Hygiene Fixes & Dual-Mode `/usr/share/mypai` Install Plumbing** | Neon High | `src/mypai/defaults.py`, `src/mypai/desktop/system_ops.py`, `src/mypai/gateway/{board.py,media.py}`, `src/mypai/gateway/routes/ui.py`, `config/gateway.yml`, `bin/{sandbox-ctl,render-diff-html,omp,agy,lifeos,local-router,mypai-*,omp-call,agy-call,llm-call,llm-judge,local-media,local-pim,board-stage,claude-shim,codex-shim,lifeos-signal-harvest,lifeos-state-prune,local-tools-mcp,peers-mcp,principal-mcp,principal-chat,workflow-mcp}`, `mypai.yml`, `local-inference.yml`, `tests/unit/{test_gateway_ui.py,test_gateway_media.py,test_sandbox_ctl.py,test_sandbox_confinement.py,test_system_ops.py,test_dual_mode_install.py}` | `src/mypai/gateway/{chat.py,overview.py}`, `web/**`, `docs/**`, `Makefile`, `submodules/aur-packages/**`. |
| **T2 — Backend Chat Live Trace SSE & Active-Run Telemetry** | Neon High | `src/mypai/gateway/{chat.py,overview.py}`, `tests/unit/{test_gateway_chat.py,test_chat_live_trace.py,test_gateway_overview.py}` | `src/mypai/gateway/{board.py,media.py,routes/ui.py}`, `src/mypai/defaults.py`, `bin/**`, `web/**`, `docs/**`, `mypai.yml`, `submodules/aur-packages/**`. |
| **T3 — Svelte 5 WebUI: System/Light/Dark Theme, Bright Running Telemetry & Chat Live Trace** | Hydrogen High | `web/index.html`, `web/src/**`, `web/tests/**` | All Python files (`src/`, `bin/`, `tests/`), `config/`, `mypai.yml`, `docs/**`, `Makefile`, `submodules/aur-packages/**`, `web/package.json`. |
| **T4 — Full Integration-Centric Docs Overhaul & `mkdocs --strict` Gate** | Hydrogen High | `mkdocs.yml`, `Makefile` (`docs` / `docs-online-build` `--strict` targets only), `README.md`, `docs/**` (move `phase8..13-design-spec.md` → `docs/archive/`, delete `a2ui-design-plan-notes.md`, `principal-work-board-plan-notes.md`, and superseded `docs/inference/*.md`, add consolidated `docs/inference/{igpu-backends,voice-audio}.md`, add Part 14 to `docs/e2e-testing.md`) | `docs/phase14-design-spec.md` (stays in `docs/` until closeout), all code (`src/`, `bin/`, `web/`, `tests/`), manifests, `submodules/aur-packages/**`. |
| **Coordinator Merge + Tier 2 Pre-Packaging Gate** | Neon High (Coordinator + read-only `security-arch-auditor` worker) | Coordinator merges `T1`–`T4`, runs `make all && make docs && make test-pg`, spawns dedicated read-only `security-arch-auditor` worker over the merged tree, resolves all blocking findings + dead script/config residue, commits clean pre-packaging `HEAD`. | Only starts after `T1`–`T4` all report `[done]` cleanly. |
| **Wave 2 `T5` — AUR `mypai-git` PKGBUILD & Submodule Verification** | Neon High | `submodules/aur-packages/mypai-git/{PKGBUILD,.SRCINFO,.gitignore,mypai-git.install}`, `submodules/aur-packages/README.md` (commit inside `submodules/aur-packages` first, then update submodule pointer in `mypai`). | Only starts after Tier 2 `security-arch-auditor` gate passes cleanly; no edits outside `submodules/aur-packages/` and submodule pointer. |
| **Step 4 — Live Cutover, All 5 Live Unlocks & Interactive Principal E2E (`Phases 0 → 14`)** | Neon High (Coordinator + Principal) | Live upgrade via `POST /v1/system/upgrade`, all 5 live unlocks, full interactive E2E battery (`Parts 0 → 14`), archive `docs/phase14-design-spec.md` → `docs/archive/phase14-design-spec.md`, update `docs/history.md` + `docs/todo.md`, final `make all && make docs`. | Coordinator only. |

---

## 5. Mandatory Legacy & Dead-Code Purge Checklist

The Coordinator Step 3 → 4 merge gate and the Tier 2 `security-arch-auditor` must verify **zero remaining references** to:

- [ ] Temporary `404/405/501` `/v1/audio/dictations` → `/v1/audio/transcriptions` fallback in `src/mypai/gateway/media.py`.
- [ ] Silent skipping of `web-dist` build when `bun` is missing in dev-repo `mypai.yml` hooks.
- [ ] `docs/a2ui-design-plan-notes.md`, broken `a2ui-design-note.md` nav link, and `docs/principal-work-board-plan-notes.md`.
- [ ] Unused `include-markdown` plugin in `mkdocs.yml` and `mkdocs-include-markdown-plugin` in `pyproject.toml`.
- [ ] Superseded `docs/inference/{llama-usage,embedding,rerank,speech-to-text,text-to-speech,image}.md` files after consolidation.
- [ ] Any remaining broken links or outside-`docs/` relative links triggering `mkdocs build --strict` warnings (`0` warnings required).
- [ ] Any dead scripts, stale configs, or orphaned shims flagged by the Tier 2 pre-packaging repo sweep.
- [ ] Stale pins in `$LIFEOS_CWD/AGENTS.md` (cleaned via `session:lifeos-ops` during Step 4).
- [ ] Any losing FIM candidate config left behind in `local-inference.yml` / `router.yml` if the live FIM A/B selects a replacement model.

---

## 6. Verification, Live Unlocks & Closing Gate (Cumulative `Phases 0 → 14`)

Before Phase 14 is signed off and archived to [History](../history.md):

1. **Offline CI (`0` warnings):** `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `web-check`, `web-test`, `test`, `bridge-test`), `make test-pg` (`mypai_gateway_test`), `shellcheck bin/*`, and `make docs` (`mkdocs build --strict`, `0` warnings) all pass cleanly.
2. **Tier 2 `security-arch-auditor` Pre-Packaging Gate (Pre-`T5`):** Dedicated read-only audit passes with `0` blocking findings across:

   - Full-stack 4-manifest confinement (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`),
   - WebSocket & streaming audio (`:21080/v1/realtime`, `WS /ui/voice/realtime`) CSWSH/auth boundaries,
   - `artifact_dir` root containment (`P2-3`) and `ChatLiveTrace` secret redaction,
   - Dual-mode `/usr/share/mypai` vs dev-repo `LAUNCHER_INSTALL_SOURCE` safety,
   - Repo-wide dead script/config sweep and FHS/packaging hygiene.

3. **AUR `mypai-git` Verification (`T5`):**

   - `makepkg` builds `mypai-git-*.pkg.tar.zst` cleanly from the merged Phase 14 tree (`arch=('any')`, zero native `.node`/`.so` runtime blobs inside `web-dist` or `diff-renderer`, zero `/usr/bin/{omp,agy,claude,codex}` conflicts).
   - `namcap -i PKGBUILD` and `namcap -i mypai-git-*.pkg.tar.zst` pass cleanly; `.SRCINFO` regenerated and committed inside `submodules/aur-packages`.
   - Isolated staging smoke test verifies `/usr/bin/*`, `/usr/lib/python*/site-packages/mypai`, `/usr/share/mypai/{manifests,web-dist,diff-renderer,wrappers}`, and `sandbox-ctl render` without modifying this host's dev-repo setup.

4. **Live Cutover & All 5 Live Unlocks (Step 4):**

   - Apply repo changes via Principal Gateway `POST /v1/system/upgrade` (`target="mypai"` and `target="local-inference"`).
   - **Unlock 1 — Silero VAD & Voice Calibration:** Download `silero_vad.onnx` via `local-download active-models` (`/data/public/machine-learning/models/speech-to-text/silero-vad/silero_vad.onnx`), restart `local-router`, confirm Silero backend active (replacing RMS fallback), and calibrate live desktop + mobile WebUI Voice Mode (`WS /ui/voice/realtime`, `<250 ms` TTFA, barge-in, GSConnect `media_pause`, Continue in Chat).
   - **Unlock 2 — Work-Board Validity Gate Calibration & Live Flip:** Inspect `GET /{v1,ui}/board/validity-calibration` (running real disposable low-risk Board cards during E2E if calibration sample count is low), review precision with the Principal, and flip `board.validity_gate.auto_approve_low_risk: true` in `config/gateway.yml` (re-upgrading `mypai`) once precision meets target (`>= 90%`, zero false approves).
   - **Unlock 3 — Opt-In GNOME Hotkey:** Run `bin/mypai-hotkey-setup --install` and verify `Super+Shift+A` launches `mypai-attention` live on GNOME.
   - **Unlock 4 — Optional FIM A/B & Zed Verification:** Run `tools/benchmarks/bench_fim.py` comparing `Qwen2.5-Coder-1.5B-Q4_K_M` against `sweep-next-edit-1.5B` / `Mellum-4b` (checking fit inside iGPU headroom, latency, and quality), lock the winner cleanly (deleting any losing config), and verify live Zed edit predictions via `config/zed/settings.fim.json`.
   - **Unlock 5 — Live PIM Activation & LifeOS Hygiene:** Coordinate with the Principal + `session:lifeos-ops` to populate `$LIFEOS_CWD/PIM/config/` accounts (with KeePassXC `?kpxc://` entries), verify `pim-sync-local` writes `$LIFEOS_CWD/PIM/state/latest.json` and lights up WebUI PIM Agenda/Inbox, calendar reminders, and soft `in_meeting` presence; verify an uninterrupted `lifeos-security-hygiene` run (checking `judge_job_prompt_webfetch` resilience); and trim stale pins in `$LIFEOS_CWD/AGENTS.md` via `session:lifeos-ops`.

5. **Full Interactive Principal E2E Gate (`Phases 0 → 14`):**

   - Execute the complete live interactive battery together with the Principal per [Live E2E Testing](../e2e-testing.md) (**Parts 0 → 14**): GNOME notifications, `mypai-attention` (+ Capture Screen & `Super+Shift+A`), `mypai-capture`, Signal (reactions, swipe-replies, polls, voice notes, vision, `/board`, `/system`), Svelte 5 `:22085/ui` (`System | Light | Dark` toggle, 1-click HeaderBar Sessions pill & bright green running indicators, Chat `Live Trace` tools/thinking sub-overlay, Attention Plan Preview & Call-Tree, Work-Board + Validity Calibration + `diff.html` iframe, Chat + Capture + Voice Mode barge-in & Continue in Chat, live Read-Only PIM, Activity, System Drawer + GSConnect Quick Actions), live `lifeos` terminal peer messaging (`peers-mcp`), Dagu workflows, `local-fim` + Zed, and AUR `mypai-git` verification.

6. **Final Archive & Closeout:** Move `docs/phase14-design-spec.md` → `docs/archive/phase14-design-spec.md`, update [History](../history.md) and [Backlog & TODO](../todo.md), re-verify `make all && make docs` (`--strict`, `0` warnings), and commit cleanly.
