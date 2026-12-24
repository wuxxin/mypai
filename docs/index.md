# MyPAI Infrastructure Documentation

**MyPAI** is a private, local-first Personal AI Assistant running on bare-metal Arch Linux / Manjaro / CachyOS. Its unique value is the **integration layer** unifying **LifeOS** (intent engineering & Digital Assistant), **Oh-My-Pi (`omp`)** (local agent harness), **Antigravity (`agy` / GUI)** (cloud coding harness), confined **local GPU/iGPU/CPU inference** (`:21080`), declarative sandboxing (**`sandbox-ctl` v2**), a deterministic **Principal Gateway** (`:22085` + PostgreSQL `:5432` + Svelte 5 SPA + GNOME Desktop + Signal + GSConnect), and **Dagu** workflows (`:22080`).

![MyPAI Control Plane — Unified Inbox](assets/screenshots/webui-attention-dark.png)

---

## Integration Quickstart (AUR `mypai-git` & Dev-Repo Modes)

MyPAI supports two explicit, deterministic install modes with zero implicit magic:

- **AUR System Package (`mypai-git`):** Installs binaries to `/usr/bin/*`, the Python package to `/usr/lib/python*/site-packages/mypai/`, and canonical assets (`manifests/`, `config/`, `skills/`, `plugins/`, `workflows/`, `omp/`, `gemini/`, `omp-extensions/`, `web-dist/`, `diff-renderer/`, `wrappers/`) to `/usr/share/mypai/`. Initialize user services with:

  ```bash
  local-download active-models
  sudo strata-sleep-hook install
  sandbox-ctl system sandbox-sudo.rules install
  sandbox-ctl secret install
  sandbox-ctl install local-inference --new-config-from /usr/share/mypai/manifests
  sandbox-ctl install mypai --new-config-from /usr/share/mypai/manifests
  sandbox-ctl install signal --new-config-from /usr/share/mypai/manifests
  sandbox-ctl install syncthing --new-config-from /usr/share/mypai/manifests
  ```

- **Dev-Repo Checkout (`LAUNCHER_INSTALL_SOURCE`):** Installs editable overrides into `~/.local/bin/*`, `~/.local/share/mypai/{src,web-dist,diff-renderer}`, and `~/.config/{mypai,dagu,systemd/user}` via `./bin/sandbox-ctl scriptcopy` and `./bin/sandbox-ctl install <manifest> --new-config-from .` (taking explicit precedence over `/usr/share/mypai`). Subsequent repo updates deploy via Principal Gateway `POST /v1/system/upgrade`.

---

## Documentation Map

### 1. Integration Architecture

- **[System Architecture](architecture.md)** — End-to-end integration flow, design pillars, security boundary matrix (Real / Convention / Irrelevant), and kernel mount isolation.
- **[Diagrams](diagrams.md)** — Mermaid schematics for sandbox layering, execution tiers, Gateway routing, `OmpRpcProcess`, hybrid RRF, MCP roles, approvals, Dagu hybrid runs, redesigned Svelte 5 SPA / unified telemetry / cookie-only live views / PIM / Realtime Voice, and dual-mode AUR/dev resolution.
- **[Security & Sandbox Manifests](sandbox-manifests.md)** — 4-manifest deny-by-default confinement (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`), helper socket isolation, and CI confinement assertions.
- **[Host Topology, Ports & Installed Files](host-topology.md)** — Unified port map, dGPU/iGPU/CPU VRAM budget, GSConnect mobile integration, and the Installed-Files SSOT Map across both dev-repo (`~/.local`) and AUR (`/usr/share/mypai`) layouts.

### 2. Subsystem Contracts

- **[Principal Gateway](principal-gateway.md)** — Deterministic I/O hub (`:22085`), 4-mode routing, unified telemetry & cookie-only live views, redesigned Svelte 5 SPA (`#/attention`, `#/sessions`, `HostDrawer`, `Split | Merged` Chat trace), native SNI tray, QWERTZ shortcuts & `Ctrl+Alt+Space` dictation, Hybrid Work-Board + Validity Gate, zero-LLM PIM split, Realtime Voice WS, and `/system` ops.
- **[Gateway API & Formatting Reference](gateway-reference.md)** — HTTP/SSE/WS endpoints (`POST /{v1,ui}/presence/routing`, cookie-only `/ui/sessions/live/*` & router drill-down, `chat_thinking_delta` & `chat_tool_status` SSE events, `session_live`, `active_runs`, `artifact_dir` containment), Signal slash commands, Postgres `001`–`016` schema, and GNOME/Signal formatting rules.
- **[MCP Spine](mcp-servers.md)** — `local-tools` (incl. `extract_document`), `peers`, `principal`, and `workflow` (`dagu_watch`) stdio MCP servers, optional dev-only `figcraft` MCP, MCP-first `skills/mypai`, and the 4-tier monotonic `PEERS_ROLE` ladder.
- **[Services & Dagu Workflows](services.md)** — 3-layer `mypai-{io,core,workflows}` split, `local-inference.slice`, host bridges, KeePassXC RAM secrets, and Dagu `v2.31.1` 7-queue / 21-DAG workflows.
- **[Execution Tiers & CLIs](execution-tiers.md)** — Tier A/B/C calling contract (`omp-call`, `agy-call`, `agy-telemetry-hook`, `llm-call`, `local-media`, `local-pim`, `board-stage`, `principal-* --from-dagu`) and `X-Client-Id` / `X-MyPAI-Call-Id` telemetry.
- **[Sandbox Engine (`sandbox-ctl`)](sandbox-ctl.md)** — `sandbox-ctl` v2 engine, dual-mode `LAUNCHER_INSTALL_SOURCE` / `/usr/share/mypai` + `${LAUNCHER_BIN_DIR}` resolution, KeePassXC BrowserServer secrets, and systemd/bwrap execution.
- **[LifeOS on OMP](lifeos-omp-architecture.md)** — `OmpHooksBridge.ts` (incl. loopback HTTP hooks), `PrincipalIoExtension.ts`, `LoopGuard.ts`, `EphemeralStatus.ts`, `claude-shim`, and 3-layer guard enforcement.
- **[OMP Runtime & Extensions](omp-runtime.md)** — MyPAI `omp` config layering, specialist roster, consolidated shared & local-only skills, `omp_rpc` SDK, Mnemopi memory, `seccomp` tracking, and `daemon.sock` mesh.
- **[Local Inference Stack](inference/index.md)** — [`Router (:21080)`](inference/router.md) · [`Chat & Strata (:20080)`](inference/chat-strata.md) · [`iGPU Backends (:20081–:20083)`](inference/igpu-backends.md) · [`Voice & Audio (:20090 / :20095)`](inference/voice-audio.md) · [`Validity Gate Evals`](inference/validity-gate-evals.md).

### 3. Operator Runbooks & Lifecycle

- **[Live E2E Testing](e2e-testing.md)** — Cumulative interactive Principal E2E battery (`Parts 0 → 18`).
- **[Core Upgrade & Packaging Flow](core-upgrade-flow.md)** — Upstream tracking, `mypai-git` AUR PKGBUILD build/verification, and Gateway `/v1/system/{upgrade,restart}` flow.
- **[LifeOS Fresh Install & Upgrade Runbook](lifeos-upgrade-runbook.md)** — Fresh LifeOS v10 install, distribution upgrades, and SHA-256 overlay verification.
- **[Phase Design Playbook](phase-playbook.md)** — `/grill-me` → `M0` → `/swarm` lifecycle and Tier 1/2 security gates.
- **[History & Decisions](history.md)** — Condensed build record and architectural decisions.
- **[Backlog & TODO](todo.md)** — Roadmap follow-ups and parked backlog.

### 4. Archive

- **[Archived Design Specs (Phases 8–15)](archive/phase15-design-spec.md)** — [`Phase 8`](archive/phase8-design-spec.md) · [`Phase 9`](archive/phase9-design-spec.md) · [`Phase 10`](archive/phase10-design-spec.md) · [`Phase 11`](archive/phase11-design-spec.md) · [`Phase 12`](archive/phase12-design-spec.md) · [`Phase 13`](archive/phase13-design-spec.md) · [`Phase 14`](archive/phase14-design-spec.md) · [`Phase 15`](archive/phase15-design-spec.md).
