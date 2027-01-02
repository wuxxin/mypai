# MyPAI Documentation

**MyPAI** is a private, local-first Personal AI Assistant built for **developers and power-user enthusiasts** on bare-metal Arch Linux / Manjaro / CachyOS who want to **develop on the same machine as the same user while keeping host files, private personal state, and agent harnesses mutually isolated** via native user-owned `systemd --user` sandboxes (`sandbox-ctl` v2, zero Docker/VM friction). It unifies **LifeOS**, **Oh-My-Pi (`omp` `v19.9.1`)**, **Antigravity (`agy` / GUI)**, confined local GPU/iGPU/CPU inference (`:21080` + `Strata v0.2.48` + `python-llguidance 1.11.0`), the zero-polling **Principal Gateway (`:22085`, sole PIM secret vault)**, **one role-gated `mypai` MCP (`bin/mypai-mcp`, 47 tools max)** over **8 role-bound tokens**, the single **`bin/mypai`** CLI, and **Dagu `v2.32.1`** (`7` queues, `27` DAGs).

### Core Architectural Focus

- **Natural yet structured Principal ↔ Agent communication everywhere:** Deeply integrated into GNOME Shell 51 (`mypai@mypai` `<30 ms` Console, 3-way Half-GUI dock, click-through `Bauchbinde` banners, MPRIS+), the OKLCH 2D Spatial Console (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`), Zero-Wait Signal Companion, 6-channel `AudioIntentRouter`, 20 slash commands, and CLI/IDE harnesses on one shared timeline.
- **Local-first sovereignty by design:** Local inference, voice, vision, sole Gateway PIM vault (reversible IMAP/CalDAV/CardDAV), `0`-LLM BioFeedback (`body.jsonl`), and settle/batch personal signal ingestion (`src/mypai/ingest/`) under path-symmetric `sandbox-ctl` confinement (`~/agent-private/{lifeos,pim,workboard}`), cryptographically enforced via **8 role-bound tokens** (`cloud_restricted` `admin-cloud`/`peer-cloud`/`limited`).
- **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`review-judge`, read-only `--no-tools` `policy-judge`, `workflow_human_gate`), `Verify Still Applicable` → `Verify-Before-Merge`, unified RAM-only live visibility (`mypai-gateway` Roster entity + `GatewayLlmRunner` + Dagu live parity), and risk-tiered delegation preserving a hard Python floor on `high`-risk actions.

![MyPAI — OKLCH 2D Spatial Console Full-GUI (Chat View, Dark)](images/chat-full-dark.png)

```mermaid
flowchart LR
    S["WebUI · Console · Signal · Voice"]
    GW["mypai-gateway (:22085 · PIM Vault)"]
    PG[("PostgreSQL 18 (001–019)")]
    INF["local-router (:21080)"]
    DAG["Dagu v2.32.1 (:22080 · 27 DAGs)"]
    SB["sandbox-ctl v2 (8 Tokens · 4 Manifests)"]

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

- **AUR System Package (`mypai-git`):** Installs binaries to `/usr/bin/*`, the Python package to `/usr/lib/python*/site-packages/mypai/`, and canonical assets to `/usr/share/mypai/` (no `tests/` trees).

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

- **Dev-Repo Checkout (`LAUNCHER_INSTALL_SOURCE`):** Installs editable overrides into `~/.local/bin/*`, `~/.local/share/mypai/`, and `~/.config/{mypai,dagu,systemd/user}` via `./bin/sandbox-ctl scriptcopy` and `./bin/sandbox-ctl install <manifest> --new-config-from .` (taking explicit precedence over `/usr/share/mypai`). Deploy ongoing updates via Principal Gateway `/system upgrade [target]` (`POST /v1/system/upgrade` with `token:admin` or `token:admin-cloud`).

---

## Documentation Map

### Start Here

- **[User Guide (WebUI, Console & Signal)](user-guide.md)** — Daily walkthrough for the OKLCH 2D Spatial Console (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`, 4-tab Card Detail, `Host | Presence & Config`), unified `mypai@mypai` GNOME Shell 51 top bar (`Super+Shift+<`, `Bauchbinde`, MPRIS+), 7 locked QWERTZ hotkeys + `/hotkeys`, Zero-Wait Signal Companion, 6-channel audio, 20 unified `/` commands, and PIM + `0`-LLM BioFeedback + Bodyscale.
- **[System Architecture](architecture.md)** — Three core USPs, 8-token cryptographic split, sole Gateway PIM vault, path-symmetric storage tiers, `mypai-gateway` Roster & RAM-only live visibility, settle/batch personal signal ingestion, 6-channel `AudioIntentRouter`, security boundary matrix, and compact Mermaid schematics (`<= 9` blocks each).

### Core Subsystems

- **[Gateway & Work Board](gateway-and-board.md)** — `mypai-gateway` (`:22085`), `RoleBearerAuthMiddleware` (`ROUTE_POLICIES`), sole PIM vault (`ImapBackend`/`CalDavBackend`/`CardDavBackend`), `LiveCallRegistry` + `GatewayLlmRunner`, `/ui/preferences`, `/pulse/*` & `/dagu/*` proxies, Auto-Decision Work Board, recursive Call-Tree & ROI telemetry, 20 slash commands, `0`-LLM BioFeedback (`body.jsonl`), and Postgres `001`–`019` schema.
- **[Unified MCP & Execution Tiers](mcp-and-tiers.md)** — Single role-gated `mypai` MCP (`bin/mypai-mcp`, 47 max tools incl. 11 local-only `pim_*` & `desktop_banner`), 8 role-bound tokens, single `bin/mypai` CLI, Tier A/B/C calling contract, and `X-Client-Id` / `CL-` call-tree attribution.
- **[Local Inference Stack](inference.md)** — `local-router` (`:21080`, zero-polling D-Bus/ASGI watcher, `16k` `tiny`→`chat` overflow escalation, SQLite retention, 2-year weekly rollups), Strata `v0.2.48` + `python-llguidance 1.11.0`, iGPU `local-tiny`/`local-embedding`, paused `local-fim`, engine-agnostic `local-stt`/`local-tts`, `bench_audio_igpu.py`, and SSOT `config/pricing.yml`.
- **[Runtime & LifeOS](runtime-and-lifeos.md)** — `omp v19.9.1` config layering & hooks, `OmpHooksBridge.ts`, `SkillCatalogExtension.ts`, `PrincipalIoExtension.ts`, host-local `LOCAL_ADDITIONS.local.md`, `TranscriptSource.ts` (incl. `MemoryReviewer.ts`) + zero-polling LifeOS overlay, `codex-shim`, and LifeOS upgrade runbook.
- **[Sandbox & Host Topology](sandbox-and-topology.md)** — `sandbox-ctl` v2 (`run --secret`, `hotrun-omp-real-home`), 4 deny-by-default manifests, symmetric Private/Cloud/Host mount tiers, systemd 3-layer split, `mypai@mypai` `host_install`, Dagu `v2.32.1` 7-queue / 27-DAG workflows, host ports, upgrade flow, and [Installed-Files SSOT Map](sandbox-and-topology.md#installed-files-single-source-of-truth-map).

### Operations, Contracts & Extras

- **[Operations & E2E Testing](operations.md)** — Cumulative live regression battery (`Milestones 0 → 23`), 4-layer `make e2e`, Gateway PIM vault & ingest checks, and troubleshooting runbook.
- **[Core Technologies & Pins](core-technologies.md)** — Master index of pinned core technology versions, ABI/major-version holds, and current/next unlocked capabilities.
- **[Naming & Contracts SSOT](naming-and-contracts.md)** — Authoritative contract table with Plain-English Glossary, Entry Points & Harness Architecture diagrams, units, 26 binaries, Polling Exception Register, 8 tokens, 47 MCP tools, HTTP parity, 20 slash commands, QWERTZ + `F1–F5` keymap, 27 DAGs, and env vars.
- **[Milestone Playbook](milestone-playbook.md)** — `/grill-me` → `M0` → `/swarm` lifecycle and Tier 1/2 security gates.
- **[History](history.md)** · **[Backlog & TODO](todo.md)** — Condensed build record (`Milestones 0–23`) and Milestone 24 roadmap.
- **[NotebookLM Video Pack](notebooklm/README.md)** — Zero-secret source pack and Video Overview prompt refreshed for Milestone 23.
- **Archived Design Specs:** [`M8`](archive/phase8-design-spec.md) · [`M9`](archive/phase9-design-spec.md) · [`M10`](archive/phase10-design-spec.md) · [`M11`](archive/phase11-design-spec.md) · [`M12`](archive/phase12-design-spec.md) · [`M13`](archive/phase13-design-spec.md) · [`M14`](archive/phase14-design-spec.md) · [`M15`](archive/phase15-design-spec.md) · [`M16`](archive/phase16-design-spec.md) · [`M17`](archive/phase17-design-spec.md) · [`M18`](archive/phase18-design-spec.md) · [`M19`](archive/phase19-design-spec.md) · [`M20`](archive/phase20-design-spec.md) · [`M21 Target Arch`](archive/milestone21-target-architecture.md) · [`M21 Chat & Signal`](archive/milestone21-unified-chat-spec.md) · [`M21 Whole-WebUI`](archive/milestone21-webui-spec.md) · [`M22–24 Target Arch`](archive/milestone22-target-architecture.md) · [`M23 Design Spec`](archive/milestone23-design-spec.md).
