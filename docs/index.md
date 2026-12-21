# MyPAI Infrastructure Documentation

**MyPAI** is a private, local-first Personal AI Assistant running on bare-metal Arch/Manjaro Linux. It integrates **LifeOS** (intent engineering & Digital Assistant), **Oh-My-Pi (`omp`)** (local agent harness), **Antigravity (`agy` / GUI)** (cloud coding harness), local GPU/iGPU inference (`:21080`), declarative sandboxing (`sandbox-ctl` v2), a deterministic **Principal Gateway** (`:22085` + PostgreSQL `:5432` + GNOME Desktop + Signal), and **Dagu** workflows (`:22080`).

![MyPAI Control Plane](assets/screenshots/control-plane.png)

---

## Documentation Map

### Architecture & Host Layout

- **[System Architecture](architecture.md)** — Whole-system flow, design pillars, security boundaries (Real / Convention / Irrelevant matrix), and component map.
- **[Diagrams](diagrams.md)** — Mermaid schematics for sandbox layering, execution tiers, gateway routing, `OmpRpcProcess` lifecycle, hybrid RRF, MCP roles, approvals, and Dagu workflows.
- **[Security & Sandbox Manifests](sandbox-manifests.md)** — `sandbox-ctl` v2 schema (`mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml`), 4-manifest deny-by-default matrix, and profile isolation.
- **[Sandbox Engine (`sandbox-ctl`)](sandbox-ctl.md)** — `sandbox-ctl` v2 CLI, capabilities, systemd resource limits, and helper sockets.
- **[Host Topology, Ports & Installed Files](host-topology.md)** — Data-home contract, unified port map, VRAM allocation, Dagu scheduling, and the Installed-Files Single Source of Truth map.
- **[Local Inference Stack](inference/index.md)** — `local-router` (`:21080`), Strata `v0.2.33` (`:20080`), `local-tiny` (`:20081`), embeddings, STT, TTS, and image generation.

### Core Subsystems

- **[Services & Dagu Workflows](services.md)** — Layered `mypai-{io,core,workflows}.target` systemd units, host helpers (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`), secrets, and Dagu `local`/`cloud` workers.
- **[MCP Spine](mcp-servers.md)** — `local-tools`, `peers`, `principal`, and `workflow` stdio MCP servers and the 4-tier monotonic `PEERS_ROLE` ladder.
- **[Execution Tiers & CLIs](execution-tiers.md)** — Tier A/B/C calling contract (`omp-call`, `agy-call`, `workflow-approval`, `workflow-inform`) and fail-closed invariants.
- **[Principal Gateway](principal-gateway.md)** — `mypai-principal-gateway` (`:22085`), Track 2 routing, stateless `peer-controller`, desktop & Signal UX, `principal-chat`, and `/system` ops.
- **[Gateway API & Formatting Reference](gateway-reference.md)** — Channel-neutral HTTP API (`/v1/{informs,approvals,asks,board,chat,telemetry,system}`), event/status schema, and GNOME/Signal formatting limits.

### Harnesses & LifeOS

- **[OMP Runtime, Agents & Memory](omp-runtime.md)** — `omp` runtime layering, specialist subagents, shared skills/plugins/commands, `omp_rpc` SDK, and Mnemopi memory.
- **[LifeOS on OMP](lifeos-omp-architecture.md)** — `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `claude_shim.py`, and loop/routing guards.
- **[LifeOS Fresh Install & Upgrade Runbook](lifeos-upgrade-runbook.md)** — Canonical `v10.0.311.1` + Phase 11 fresh install workflow, distribution upgrades, and SHA-256 overlay verification.

### Operations & Roadmap

- **[Live E2E Testing](e2e-testing.md)** — Interactive E2E verification battery and cumulative regression gate (`Parts 0 → 10`).
- **[A2UI Design Note (Phase 7)](a2ui-design-note.md)** — Reserved interactive surface spec for `:22085/ui`.
- **[Phase 8 Design Spec](phase8-design-spec.md)** · **[Phase 9 Design Spec](phase9-design-spec.md)** · **[Phase 10 Design Spec](phase10-design-spec.md)** — Locked phase specifications.
- **[History & Decisions](history.md)** — Condensed Phases 0–10 history, architectural decisions, and security hardening record.
- **[Backlog & TODO](todo.md)** — Phase 11+ polish follow-ups, deferred backlog, and MkDocs/Zensical migration notes.
