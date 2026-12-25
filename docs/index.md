# MyPAI Documentation

**MyPAI** is a private, local-first Personal AI Assistant running on bare-metal Arch Linux / Manjaro / CachyOS. It integrates **LifeOS** (Digital Assistant & intent system), **Oh-My-Pi (`omp`)** (local agent harness), **Antigravity (`agy` / GUI)** (kernel-isolated cloud coding harness), confined **local GPU/iGPU/CPU inference** (`:21080`), declarative **sandboxing (`sandbox-ctl` v2)**, the deterministic **Principal Gateway** (`:22085` + PostgreSQL `:5432` + Svelte 5 SPA + GNOME Desktop + Signal + GSConnect), and **Dagu `v2.31.1`** workflows (`:22080`).

![MyPAI Control Plane — Unified Inbox](assets/screenshots/webui-attention-dark.png)

```mermaid
flowchart LR
    S["Signal · WebUI · TTY · GNOME"]
    GW["mypai-gateway (:22085)"]
    PG[("PostgreSQL 18 (:5432)")]
    INF["local-router (:21080)"]
    DAG["Dagu v2.31.1 (:22080)"]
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

- **Dev-Repo Checkout (`LAUNCHER_INSTALL_SOURCE`):** Installs editable overrides into `~/.local/bin/*`, `~/.local/share/mypai/`, and `~/.config/{mypai,dagu,systemd/user}` via `./bin/sandbox-ctl scriptcopy` and `./bin/sandbox-ctl install <manifest> --new-config-from .` (taking explicit precedence over `/usr/share/mypai`). Deploy ongoing updates via Principal Gateway `/system upgrade [target]` (`POST /v1/system/upgrade`).

---

## Documentation Map

### Start Here

- **[User Guide](user-guide.md)** — Daily walkthrough for Signal, WebUI (`#/attention`, `#/board`, `#/chat`, `#/pim`, `#/sessions`), streaming TTY `principal-chat`, unified `/` commands, voice & dictation, and `(Bio)-Feedback`.
- **[System Architecture](architecture.md)** — Design pillars, security boundary matrix (Real / Convention / Irrelevant), local-vs-cloud firewall, and compact Mermaid schematics (`<= 9` blocks each).

### Core Subsystems

- **[Gateway & Work Board](gateway-and-board.md)** — `mypai-gateway` (`:22085`), `DecisionEngine`, `HitlBridge`, 4-mode routing, unified slash commands, `POST /ui/sessions/steer`, telemetry & SSOT `config/pricing.yml`, Work Board, HTTP/SSE/WS API, Postgres `001`–`016` schema, and GNOME/Signal formatting.
- **[MCP Spine & Execution Tiers](mcp-and-tiers.md)** — `principal` (15), `peers` (7), `workflow` (4), and `local-tools` (6) MCP servers, 4-tier `PEERS_ROLE` ladder, Tier A/B/C calling contract, and `X-Client-Id` attribution.
- **[Local Inference Stack](inference.md)** — `local-router` (`:21080`), Strata (`:20080`), iGPU `Vulkan0` backends (`:20081–:20083`), CPU voice (`:20090/:20095`), hardware VRAM budget, and SSOT `config/pricing.yml`.
- **[Runtime & LifeOS](runtime-and-lifeos.md)** — `omp` config layering, `OmpHooksBridge.ts` (hook parentage, `tiny` routing, `PostToolUseFailure` redaction), `PrincipalIoExtension.ts`, LifeOS overlay, and upgrade runbook.
- **[Sandbox & Host Topology](sandbox-and-topology.md)** — `sandbox-ctl` v2 engine, 4 deny-by-default manifests, systemd 3-layer split, Dagu 7-queue / 23-DAG workflows, host ports, upgrade flow, and [Installed-Files SSOT Map](sandbox-and-topology.md#installed-files-single-source-of-truth-map).

### Operations, Contracts & Extras

- **[Operations & E2E Testing](operations.md)** — Cumulative live regression battery (`Phases 0 → 20`), PIM activation & `local-pim doctor` guide, and troubleshooting runbook.
- **[Naming & Contracts SSOT](naming-and-contracts.md)** — Authoritative contract table for units, binaries, MCP roster, HTTP parity, logical model aliases, and env vars.
- **[Phase Playbook](phase-playbook.md)** — `/grill-me` → `M0` → `/swarm` lifecycle and Tier 1/2 security gates.
- **[History](history.md)** · **[Backlog & TODO](todo.md)** — Build record and post-Phase 20 backlog.
- **[NotebookLM Intro Video Pack](notebooklm/README.md)** — Ready-to-upload source pack and Video Overview prompt for generating a MyPAI intro video in Google NotebookLM.
- **Archived Design Specs:** [`Phase 8`](archive/phase8-design-spec.md) · [`Phase 9`](archive/phase9-design-spec.md) · [`Phase 10`](archive/phase10-design-spec.md) · [`Phase 11`](archive/phase11-design-spec.md) · [`Phase 12`](archive/phase12-design-spec.md) · [`Phase 13`](archive/phase13-design-spec.md) · [`Phase 14`](archive/phase14-design-spec.md) · [`Phase 15`](archive/phase15-design-spec.md) · [`Phase 16`](archive/phase16-design-spec.md) · [`Phase 17`](archive/phase17-design-spec.md) · [`Phase 18`](archive/phase18-design-spec.md) · [`Phase 19`](archive/phase19-design-spec.md).
