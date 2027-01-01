# MyPAI Documentation

**MyPAI** is a private, local-first Personal AI Assistant built for **developers and power-user enthusiasts** on bare-metal Arch Linux / Manjaro / CachyOS who want to **develop on the same machine as the same user while keeping host files, private personal state, and agent harnesses mutually isolated** via native user-owned `systemd --user` sandboxes (`sandbox-ctl` v2, zero Docker/VM friction). It unifies **LifeOS**, **Oh-My-Pi (`omp` `v19.9.1`)**, **Antigravity (`agy` / GUI)**, confined local GPU/iGPU/CPU inference (`:21080` + `Strata v0.2.48` + `python-llguidance 1.11.0`), the zero-polling **Principal Gateway (`:22085`)**, **one role-gated `mypai` MCP (`bin/mypai-mcp`)** over **6 role-bound tokens**, and **Dagu `v2.32.1`** (`7` queues, `25` DAGs).

### Core Architectural Focus

- **Natural + structured Principal ↔ Agent communication everywhere:** Deeply integrated into GNOME Shell 51 (`mypai@mypai` `<30 ms` Quake Console & 3-way Half-GUI dock), the 2D Spatial Console (`:22085/ui`), Zero-Wait Signal Companion, 3-mode voice/dictation, and CLI/IDE harnesses on one shared timeline.
- **Local-first sovereignty:** Local inference, voice, vision, read-only PIM, and `0`-LLM BioFeedback under kernel-enforced `sandbox-ctl` confinement (`~/agent-private/lifeos` unmounted and `:ro` tmpfs-masked in non-private/cloud sandboxes) with selective redacted cloud delegation.
- **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`review-judge` + strictly read-only `--no-tools` `policy-judge`), `Verify Still Applicable` → `Verify-Before-Merge`, and risk-tiered delegation with a hard Python safety floor on `high`-risk actions.

![MyPAI Milestone 22 — 2D Spatial Console Full-GUI & Unified mypai@mypai GNOME 51 Top Bar](images/phase22/01-m22-console-2d-full-gnome-dark.png)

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

- **[User Guide (WebUI, Quake & Signal)](user-guide.md)** — Daily walkthrough for the 2D Spatial Console & Half/Full Svelte 5 WebUI (`Sessions ↑ Chat ↓ Board ↓ PIM+Bio ↓ Host`), unified `mypai@mypai` GNOME Shell 51 top bar (`Super+Shift+<`), 7 locked German ISO QWERTZ hotkeys + searchable `/hotkeys` modal, Zero-Wait Signal Companion, 20 unified `/` commands, voice & dictation, and PIM + `0`-LLM BioFeedback + Bodyscale.
- **[System Architecture](architecture.md)** — Design pillars, isolated non-private `mypai-agy-ops` sandbox, zero-PII `mypai@mypai` extension, zero-polling architecture, 6 cryptographically role-bound tokens, secret birth-to-erasure lifecycle & ephemeral privileged workers, security boundary matrix, local-vs-cloud firewall, and compact Mermaid schematics (`<= 9` blocks each).

### Core Subsystems

- **[Gateway & Work Board](gateway-and-board.md)** — `mypai-gateway` (`:22085`), `RoleBearerAuthMiddleware`, single-origin `/pulse/*` & `/dagu/*` proxies, zero-polling internal wake routes & min-heap lifecycle, Auto-Decision Work Board (`Verify Still Applicable`, `Replan Fresh`/`Extend`, `Merge` swap, `_cleanup_card_resources()`), recursive Call-Tree & ROI telemetry, 20 slash commands, durable Signal UX state, `0`-LLM BioFeedback (`body.jsonl`), and Postgres `001`–`018` schema.
- **[Unified MCP & Execution Tiers](mcp-and-tiers.md)** — Single role-gated `mypai` MCP (`bin/mypai-mcp`, 35/33/27/9 tools via `/v1/mcp/capabilities`), 6 role-bound tokens, Tier A/B/C calling contract, and `X-Client-Id` / `CL-` call-tree attribution.
- **[Local Inference Stack](inference.md)** — `local-router` (`:21080`, zero-polling D-Bus/ASGI watcher, SQLite retention, 2-year weekly rollups), Strata `v0.2.48` + `python-llguidance 1.11.0` (`:20080`), iGPU `Vulkan0` backends (`:20081–:20083`), CPU voice (`:20090/:20095`), hardware VRAM budget, and SSOT `config/pricing.yml`.
- **[Runtime & LifeOS](runtime-and-lifeos.md)** — `omp v19.9.1` config layering & hooks (`tool_call_final` veto, `get_context_breakdown`), `OmpHooksBridge.ts`, `SkillCatalogExtension.ts`, `PrincipalIoExtension.ts`, `TranscriptSource.ts` (incl. `MemoryReviewer.ts`) + zero-polling LifeOS overlay, `codex-shim`, and LifeOS upgrade runbook.
- **[Sandbox & Host Topology](sandbox-and-topology.md)** — `sandbox-ctl` v2 engine (incl. `run --secret` ephemeral privileged workers), 4 deny-by-default manifests, systemd 3-layer split (incl. `mypai-agy-ops.service`), `mypai@mypai` `host_install`, Dagu `v2.32.1` 7-queue / 25-DAG workflows (`board-stage wake`/`verify-all`), host ports, upgrade flow, and [Installed-Files SSOT Map](sandbox-and-topology.md#installed-files-single-source-of-truth-map).

### Operations, Contracts & Extras

- **[Operations & E2E Testing](operations.md)** — Cumulative live regression battery (`Milestones 0 → 22`), PIM activation & `local-pim doctor` guide, and troubleshooting runbook.
- **[Core Technologies & Pins](core-technologies.md)** — Master index of pinned core technology versions, ABI/major-version holds, and current/next unlocked capabilities.
- **[Naming & Contracts SSOT](naming-and-contracts.md)** — Authoritative contract table for units, binaries, Polling Exception Register, unified MCP surface, HTTP parity, 20 slash commands, QWERTZ keymap, logical model aliases, and env vars.
- **[Milestone Playbook](milestone-playbook.md)** — `/grill-me` → `M0` → `/swarm` lifecycle and Tier 1/2 security gates.
- **[History](history.md)** · **[Backlog & TODO](todo.md)** — Condensed build record (`Milestones 0–22`) and Milestone 23–24 roadmap.
- **[NotebookLM Intro Pack (Round 2)](notebooklm/README.md)** · **[Milestone 21 Catch-Up Pack](notebooklm/milestone21-catchup/README.md)** — Zero-secret source packs and Video Overview prompts for Google NotebookLM.
- **Archived Design Specs:** [`M8`](archive/phase8-design-spec.md) · [`M9`](archive/phase9-design-spec.md) · [`M10`](archive/phase10-design-spec.md) · [`M11`](archive/phase11-design-spec.md) · [`M12`](archive/phase12-design-spec.md) · [`M13`](archive/phase13-design-spec.md) · [`M14`](archive/phase14-design-spec.md) · [`M15`](archive/phase15-design-spec.md) · [`M16`](archive/phase16-design-spec.md) · [`M17`](archive/phase17-design-spec.md) · [`M18`](archive/phase18-design-spec.md) · [`M19`](archive/phase19-design-spec.md) · [`M20`](archive/phase20-design-spec.md) · [`M21 Target Arch`](archive/milestone21-target-architecture.md) · [`M21 Chat & Signal`](archive/milestone21-unified-chat-spec.md) · [`M21 Whole-WebUI`](archive/milestone21-webui-spec.md) · [`M22–24 Target Arch`](archive/milestone22-target-architecture.md).
