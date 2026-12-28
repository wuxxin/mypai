# MyPAI Documentation

**MyPAI** is a private, local-first Personal AI Assistant running on bare-metal Arch Linux / Manjaro / CachyOS. It integrates **LifeOS** (Digital Assistant & intent system), **Oh-My-Pi (`omp` `v19.8.15`)** (local agent harness), **Antigravity (`agy` / GUI)** (kernel-isolated cloud coding harness), confined **local GPU/iGPU/CPU inference** (`:21080` + `Strata v0.2.44`), declarative **`systemd --user` sandboxing (`sandbox-ctl` v2)**, the deterministic **Principal Gateway** (`:22085` + PostgreSQL 18 `:5432` + zero-top-chrome 50/50 Svelte 5 SPA + GNOME 51 Quake Dropdown + Signal Companion + GSConnect), a **single role-gated `mypai` MCP (`bin/mypai-mcp`)** backed by **6 cryptographically role-bound tokens**, and **Dagu `v2.32.1`** workflows (`:22080`, 7 queues, 25 DAGs).

![MyPAI Milestone 21 — Unified Chat 50/50 Fullscreen](images/phase21/01-unified-chat-fullscreen-dark.png)

```mermaid
flowchart LR
    S["WebUI 50/50 · Quake · Signal"]
    GW["mypai-gateway (:22085)"]
    PG[("PostgreSQL 18 (:5432)")]
    INF["local-router (:21080)"]
    DAG["Dagu v2.32.1 (:22080)"]
    SB["sandbox-ctl v2 (4 manifests)"]

    S <--> GW
    GW <--> PG
    GW --> INF
    GW <--> DAG
    SB -. "kernel isolation" .-> GW
    SB -. "kernel isolation" .-> INF
    SB -. "kernel isolation" .-> DAG
```

---

## Quickstart

MyPAI supports two explicit install modes with zero implicit fallback:

- **AUR System Package (`mypai-git`):** Installs binaries to `/usr/bin/*`, the Python package to `/usr/lib/python*/site-packages/mypai/`, and canonical assets to `/usr/share/mypai/`.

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

- **Dev-Repo Checkout (`LAUNCHER_INSTALL_SOURCE`):** Installs editable overrides into `~/.local/bin/*`, `~/.local/share/mypai/`, and `~/.config/{mypai,dagu,systemd/user}` via `./bin/sandbox-ctl scriptcopy` and `./bin/sandbox-ctl install <manifest> --new-config-from .` (taking explicit precedence over `/usr/share/mypai`). Deploy ongoing updates via Principal Gateway `/system upgrade [target]` (`POST /v1/system/upgrade` with `token:admin`).

---

## Documentation Map

### Start Here

- **[User Guide (WebUI, Quake & Signal)](user-guide.md)** — Daily walkthrough for Whole-WebUI 50/50 (`#/chat`, `#/board`, `#/pim`, `#/sessions`, `Host & Presence`), GNOME 51 Quake Dropdown (`Super+Shift+Y`), 9-key German QWERTZ shortcuts, Signal Companion guide (all 4 FigCraft mockup boards), unified `/` commands, voice & dictation, and PIM + Bio-Feedback.
- **[System Architecture](architecture.md)** — Design pillars, 6 cryptographically role-bound tokens, secret birth-to-erasure lifecycle & ephemeral privileged workers, security boundary matrix (Real / Convention / Irrelevant), local-vs-cloud firewall, and compact Mermaid schematics (`<= 9` blocks each).

### Core Subsystems

- **[Gateway & Work Board](gateway-and-board.md)** — `mypai-gateway` (`:22085`), `RoleBearerAuthMiddleware`, single-origin `/pulse/*` & `/dagu/*` proxies, formal Session Lifecycle & Two-Stage Stall Watchdog, `DecisionEngine`, `HitlBridge`, 4-mode routing, unified slash commands, 2-year ISO-week rollups & SSOT `config/pricing.yml`, Work Board (`OpenLoops` + `WorkRedact`), HTTP/SSE/WS API, Postgres `001`–`017` schema, and GNOME/Signal formatting.
- **[Unified MCP & Execution Tiers](mcp-and-tiers.md)** — Single role-gated `mypai` MCP (`bin/mypai-mcp`, 35/33/27/9 tools via `/v1/mcp/capabilities`), 6 role-bound tokens, Tier A/B/C calling contract, and `X-Client-Id` / `CL-` call-tree attribution.
- **[Local Inference Stack](inference.md)** — `local-router` (`:21080`, 2-year weekly rollups, `504`/`499`/FIM fast-shed), Strata `v0.2.44` (`:20080`), iGPU `Vulkan0` backends (`:20081–:20083`), CPU voice (`:20090/:20095`), hardware VRAM budget, and SSOT `config/pricing.yml`.
- **[Runtime & LifeOS](runtime-and-lifeos.md)** — `omp v19.8.15` config layering (`steeringTarget: steer`), `OmpHooksBridge.ts`, `SkillCatalogExtension.ts`, `PrincipalIoExtension.ts`, `TranscriptSource.ts` + direct `local-router` `Inference.ts` overlay, `codex-shim`, and LifeOS upgrade runbook.
- **[Sandbox & Host Topology](sandbox-and-topology.md)** — `sandbox-ctl` v2 engine (incl. `run --secret` ephemeral privileged workers), 4 deny-by-default manifests, systemd 3-layer split, Dagu `v2.32.1` 7-queue / 25-DAG workflows, host ports, upgrade flow, and [Installed-Files SSOT Map](sandbox-and-topology.md#installed-files-single-source-of-truth-map).

### Operations, Contracts & Extras

- **[Operations & E2E Testing](operations.md)** — Cumulative live regression battery (`Milestones 0 → 21`), PIM activation & `local-pim doctor` guide, and troubleshooting runbook.
- **[Core Technologies & Pins](core-technologies.md)** — Master index of pinned core technology versions, ABI/major-version holds, and current/next unlocked capabilities.
- **[Naming & Contracts SSOT](naming-and-contracts.md)** — Authoritative contract table for units, binaries, unified MCP surface, HTTP parity, logical model aliases, and env vars.
- **[Milestone Playbook](milestone-playbook.md)** — `/grill-me` → `M0` → `/swarm` lifecycle and Tier 1/2 security gates.
- **[History](history.md)** · **[Backlog & TODO](todo.md)** — Condensed build record (`Milestones 0–21`) and Milestone 22+ backlog.
- **[NotebookLM Intro Pack (Round 2)](notebooklm/README.md)** · **[Milestone 21 Catch-Up Pack](notebooklm/milestone21-catchup/README.md)** — Zero-secret source packs and Video Overview prompts for Google NotebookLM.
- **Archived Design Specs:** [`M8`](archive/phase8-design-spec.md) · [`M9`](archive/phase9-design-spec.md) · [`M10`](archive/phase10-design-spec.md) · [`M11`](archive/phase11-design-spec.md) · [`M12`](archive/phase12-design-spec.md) · [`M13`](archive/phase13-design-spec.md) · [`M14`](archive/phase14-design-spec.md) · [`M15`](archive/phase15-design-spec.md) · [`M16`](archive/phase16-design-spec.md) · [`M17`](archive/phase17-design-spec.md) · [`M18`](archive/phase18-design-spec.md) · [`M19`](archive/phase19-design-spec.md) · [`M20`](archive/phase20-design-spec.md) · [`M21 Target Arch`](archive/milestone21-target-architecture.md) · [`M21 Chat & Signal`](archive/milestone21-unified-chat-spec.md) · [`M21 Whole-WebUI`](archive/milestone21-webui-spec.md).
