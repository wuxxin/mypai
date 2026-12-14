# MyPAI Architecture

Authoritative overview of **MyPAI** on bare-metal Linux (Arch/Manjaro x86_64, AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU, 117 GiB RAM). Deep dives are linked per section; the roadmap is in [Backlog](todo.md) and the build history in [History](history.md).

## 1. The Whole System in One Flow

The principal talks to MyPAI through three surfaces. Everything routed by the gateway is deterministic (0 LLM) until it explicitly reaches a chat session. Agents reach every capability through four MCP servers; scheduled and multi-step work runs in Dagu; everything private stays on local inference.

```mermaid
flowchart TD
    subgraph Principal["Principal Surfaces"]
        Phone["Signal phone<br/>text · voice · image · polls · reactions"]
        Desk["GNOME desktop<br/>dialogs · notifications"]
        Term["Terminal<br/>omp · lifeos"]
        GUI["Antigravity GUI / agy"]
        WebUI["Web UIs<br/>Control Plane :22085/ui · Dagu :22080 · Pulse :31337"]
    end

    subgraph Host["Host (outside sandbox)"]
        KPXC["KeePassXC + sandbox-ctl secrets<br/>RAM-only env files"]
        DB["mypai-desktop-bridge<br/>presence · dialogs · unit inspector"]
        SP["mypai-dbus-secrets-proxy<br/>Secret.* only"]
        Sig["signal-cli :20888 · REST :20889"]
        Sync["Syncthing ~/device/inbox"]
        Inf["Local inference<br/>router :21080 → Strata :20080 · embed :20082<br/>STT :20090 · TTS :20095 · image :20100"]
        PG[("PostgreSQL :5432<br/>pgvector · pgroonga")]
    end

    subgraph SB["mypai sandbox (sandbox-ctl, mypai.yml)"]
        GW["mypai-principal-gateway :22085<br/>7-level router · approvals · routing · sessions"]
        Chat["principal-chat / peer-controller<br/>omp --mode rpc, on demand"]
        Dagu["Dagu :22080<br/>local conc=1 · cloud conc=2"]
        Pulse["LifeOS Pulse :31337<br/>hooks · observability"]
        Mesh["omp daemon.sock<br/>agents room v3"]
        MCP["MCP spine<br/>local-tools · peers · principal · workflow"]
        Tiers["Workers<br/>claude-shim · ephemeral-omp/lifeos/agy"]
    end

    subgraph FS["Filesystem boundary"]
        Shared["~/agent-shared<br/>code · inbox/signal"]
        Priv["~/agent-private/lifeos<br/>USER · MEMORY (local-only)"]
    end

    Phone <--> Sig <--> GW
    Phone <--> Sync --> GW
    Desk <--> DB <--> GW
    Term & GUI --> MCP
    Term --> Mesh
    WebUI --> GW & Dagu & Pulse

    GW <--> PG
    GW -- "Whisper / embeddings" --> Inf
    GW -- "spawn, steer" --> Chat
    Chat <--> Mesh
    Chat --> MCP
    GW <--> Dagu
    Dagu --> Tiers
    Tiers -- "local-tools only" --> Inf
    MCP -- "local-tools" --> Inf
    MCP -- "principal" --> GW
    MCP -- "workflow" --> Dagu
    MCP -- "peers" --> Mesh
    Pulse -.-> Priv
    Chat -- "local only" --> Priv
    Term & GUI & Tiers --> Shared
    GW -- "stage attachments" --> Shared

    KPXC -. "secrets" .-> SB
    SP -. "dbus-secrets.sock" .-> Dagu
    DB -. "desktop-bridge.sock" .-> GW
```

## 2. Design Pillars

1. **Lean RAM budget (~170–220 MiB for the whole control plane).** Strata holds the `qwen3.8-flash-next` MoE in RAM and page cache. New daemons must be slim: no Docker, no JVM, no duplicate databases. Gateway chat sessions are on demand (`0 MiB` when idle).
2. **Strict single-slot local inference.** `local-router` (`:21080`) fronts Strata (`concurrency=1`), so cloud work is separated in Dagu (`cloud` queue) and VRAM co-running follows [Host Topology](host-topology.md#4-vram-ram-co-running-allocation-map).
3. **One unified sandbox (`mypai`).** `omp`, `lifeos`, `agy`, `antigravity`, and `ephemeral-*` share one `sandbox-ctl` sandbox with positive capabilities and in-memory secrets ([Sandbox Manifests](sandbox-manifests.md)).
4. **Deterministic gateway first.** Reactions, swipe-replies, slash commands, polls, and attachments never wake an LLM; only plain chat does ([Principal Gateway](principal-gateway.md)).
5. **Four-server MCP spine, no recursion.** Workers get only `local-tools` ([MCP Servers](mcp-servers.md), [Execution Tiers](execution-tiers.md)).
6. **Dagu owns time.** All cron and multi-step workflows run in Dagu; Pulse is only the hooks/observability HTTP server ([Services](services.md)).
7. **Privacy firewall.** `~/agent-private/lifeos` (`USER`, `MEMORY`) is local-inference only. The `peers` server supports `limited` + `--scope=sanitized` for cloud agents, but the Antigravity GUI is currently configured `--role=admin --scope=local` (a temporary relaxation for steering local sessions); LifeOS sessions pin every model role to local `llama.cpp`. See [Security Boundaries](#4-security-boundaries).
8. **One source of truth.** Every config, prompt, and manifest has one canonical home in the repo; live `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}` and `~/.local/bin` are derived copies deployed by `sandbox-ctl install mypai --new-config-from .`.
9. **Python governance.** Prefer Arch/AUR packages over `uv` venvs for any Python component; escalate dependency choices before implementing.

## 3. Component Map

| Area | Component | Page |
| :--- | :--- | :--- |
| Sandbox | `sandbox-ctl`, `mypai.yml`, `signal.yml`, `syncthing.yml` | [Sandbox Manifests](sandbox-manifests.md) |
| Runtime | `omp` config, `eval`, `omp_rpc`, Mnemopi, mesh | [OMP Runtime](omp-runtime.md) |
| LifeOS | `OmpHooksBridge.ts`, `claude-shim`, guards, overlay | [LifeOS on OMP](lifeos-omp-architecture.md), [Upgrade Runbook](lifeos-upgrade-runbook.md) |
| Invocation | Tier A/B/C callers, invariants | [Execution Tiers](execution-tiers.md) |
| MCP | `local-tools`, `peers`, `principal`, `workflow` | [MCP Servers](mcp-servers.md) |
| I/O | Gateway, Signal UX, routing, desktop bridge, Syncthing | [Principal Gateway](principal-gateway.md) |
| Services | systemd layers, helpers, secrets, DAGs | [Services](services.md) |
| Host | ports, filesystem, VRAM, scheduling | [Host Topology](host-topology.md) |
| Diagrams | focused schematics | [Diagrams](diagrams.md) |
| Verification | live E2E battery | [E2E Testing](e2e-testing.md) |

## 4. Security Boundaries

The goals are: do not accidentally delete host files, do not exfiltrate secrets, and keep LifeOS data on local inference. Which mechanism enforces what:

| Boundary | Kind | Mechanism |
| :--- | :--- | :--- |
| Host files vs agents | Real | `sandbox-ctl` (systemd / bwrap) mounts: only `~/agent-shared`, `~/agent-private` (via `private_basepath`), `~/device` where declared |
| Secrets | Real | KeePassXC → RAM-only env files; unit files never hold secrets; `org.freedesktop.Secret.*` only through the filtered proxy, mounted into `mypai-dagu` and `headless-agy` only |
| Gateway API | Real | `127.0.0.1` bind, Bearer token on all routes except `/health`, single `SIGNAL_OWNER_UUID` allowlist |
| Desktop actions | Real | `desktop-bridge.sock` mounted only into the gateway; the bridge has no keyring access |
| Tool approvals | Real | `OmpHooksBridge` `PreToolUse` → gateway approvals, `HIGH-RISK` double-channel |
| LifeOS private data stays local | Convention + config | LifeOS `modelRoles` all `llama.cpp`; `claude-shim` blocks `CLOUD_PROVIDERS`; `peers` `limited` role gates `~/agent-private` (not applied to the current admin Antigravity config) |
| Cloud agents reading private data | Convention | Same filesystem mount within the sandbox, so not enforced by the kernel; agents talk through `peers`/`principal` instead of reading private files |
| MCP recursion | Real | `--only-mcp=local-tools`, `AGY_EPHEMERAL=1` fail-fast |

> [!NOTE]
> Filesystem privacy inside the shared `mypai` sandbox is a convention backed by roles, not a hard boundary. A re-evaluation (real, convention, or irrelevant) is tracked in [Phase 6 Roadmap](todo.md#phase-6-roadmap-hardening-unification-local-inference-migration).

## 5. Where to Read Next

- Daily operations and setup: [`README.md`](https://github.com/wuxxin/mypai/blob/main/README.md) (rendered as the [Overview](index.md)).
- Verifying a change: [E2E Testing](e2e-testing.md).
- Decisions and history: [History](history.md).
