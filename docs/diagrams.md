# MyPAI Architecture Diagrams

Visual overview and focused detail schematics of the MyPAI stack (Phases 0–4). Each diagram is kept strictly to ≤ 9 boxes for clarity.

See [host-topology.md](host-topology.md), [mypai-architecture.md](mypai-architecture.md), and [phase3-handoff.md](phase3-handoff.md) for full port maps, queue configuration, and implementation details.

---

## 1. System Overview

High-level view of the MyPAI control, workflow, gateway, and local inference stack.

```mermaid
flowchart TD
    Principal["Principal\n(Terminal · Desktop · Signal Phone)"]
    Harnesses["Harnesses & Pulse\n(omp · lifeos · agy · antigravity · :31337)"]
    MCP["4-Server MCP Spine\n(local-tools · peers · principal · workflow)"]
    Gateway["mypai-principal-gateway (:22085)\n(0-LLM router · approvals · voice STT)"]
    Dagu["Dagu Workflow Engine (:22080)\n(YAML DAGs · local/cloud queues · Web UI)"]
    Channels["Signal & Syncthing\n(:20888 SSE / :20889 REST · :8384)"]
    PG["PostgreSQL 18 (:5432)\n(pgvector + pgroonga + LISTEN/NOTIFY)"]
    Router["local-router (:21080)\n(Strata :20080 · Embed :20082 · STT/TTS)"]
    Secrets["KeePassXC & sandbox-ctl\n(mypai-secrets.service → RAM-only env)"]

    Principal --> Harnesses
    Principal --> Dagu
    Principal <--> Channels
    Harnesses <--> MCP
    MCP --> Router
    MCP --> Gateway
    MCP --> Dagu
    Channels <--> Gateway
    Gateway <--> PG
    Gateway --> Router
    Gateway <--> Dagu
    Dagu --> Router
    Dagu -- "Tier B ephemeral-*" --> Harnesses
    Secrets -. "0600 RAM env" .-> Harnesses
    Secrets -. "tokens & Basic Auth" .-> Gateway
    Secrets -. "Basic Auth" .-> Dagu
```

---

## 2. Detail 1: Sandbox, Secrets & Harnesses

`sandbox-ctl` isolation, host-side KeePassXC secret injection (`mypai-secrets.service`), persistent `mypai.service`, interactive harnesses, and data-home separation.

```mermaid
flowchart LR
    KPXC["KeePassXC & mypai-secrets.service\n(Host oneshot → 0600 RAM env)"]
    SandboxCtl["sandbox-ctl (mypai.yml)\n(Transient & persistent sandboxes)"]
    OMP["omp / lifeos (TUI & RPC)\n(Local Strata · OmpHooksBridge)"]
    AGY["agy / Antigravity GUI\n(Cloud Abo · sanitized sandbox)"]
    Service["mypai.service Sidecars\n(Gateway :22085 · Dagu :22080)"]
    Pulse["LifeOS Pulse (:31337)\n(Dashboard · job runner)"]
    Shared["~/agent-shared\n(Code · inbox · shared skills)"]
    Private["~/agent-private/lifeos\n(USER/ · MEMORY/ · local-only)"]

    KPXC -. "RAM-only EnvironmentFile" .-> SandboxCtl
    SandboxCtl -- "interactive unit" --> OMP
    SandboxCtl -- "interactive unit" --> AGY
    SandboxCtl -- "persistent unit" --> Service
    SandboxCtl -- "persistent unit" --> Pulse
    OMP <--> Shared
    AGY <--> Shared
    Service --> Shared
    OMP -- "LIFEOS_CONFIG_DIR" --> Private
    Pulse <--> Private
```

---

## 3. Detail 2: MCP Spine & `daemon.sock` Mesh

Cross-session visibility via `omp` `daemon.sock` (`agents/room` v3), privacy scoping (`--scope=local` vs. `--scope=sanitized`), and the 4 Arch-Python stdio MCP servers.

```mermaid
flowchart LR
    OMP["omp / lifeos\n(TUI · --mode rpc)"]
    AGY["agy / Antigravity\n(CLI · GUI · acp)"]
    DaemonSock["omp daemon.sock\n(agents/room v3 · agent://peers)"]
    PeersMCP["peers-mcp\n(--role=peer/resident/admin · --scope=local/sanitized)"]
    MediaMCP["local-tools\n(5 tools: STT · TTS · Embed · Img)"]
    PrincipalMCP["principal-mcp\n(:22085 · Notify · Approvals · Polls · Chat)"]
    DaguMCP["workflow-mcp\n(:22080/mcp · read · change · execute)"]
    Router["local-router (:21080)\n(Media & Strata inference)"]

    OMP -- "joins room" --> DaemonSock
    OMP -- "--role=resident --scope=local" --> PeersMCP
    AGY -- "--role=peer --scope=sanitized" --> PeersMCP
    PeersMCP -- "steer / rpc" --> DaemonSock
    PeersMCP -- "agy acp / Tier B" --> AGY
    OMP --> MediaMCP
    AGY --> MediaMCP
    MediaMCP -- "HTTP :21080" --> Router
    OMP --> PrincipalMCP
    AGY --> PrincipalMCP
    OMP --> DaguMCP
    AGY --> DaguMCP
```

---

## 4. Detail 3: Principal Gateway (`:22085`) & Bidirectional Approvals

Deterministic 7-level Signal inbound router, Whisper voice transcription, shared attachment staging, PostgreSQL `LISTEN/NOTIFY` single-winner approvals, and Phase 4 LifeOS Chat.

```mermaid
flowchart LR
    Phone["Principal Signal Phone\n(Text · Voice · Files · 👍/👎)"]
    SignalCLI["signal-cli\n(:20888 SSE · :20889 REST)"]
    Gateway["Gateway 7-Level Router (:22085)\n(Reactions · Quotes · Slash · Coalescer)"]
    Whisper["Whisper STT (:21080 → :20090)\n(Voice note transcription)"]
    Inbox["Shared Attachment Inbox\n(~/agent-shared/inbox/signal/)"]
    PG["PostgreSQL 18 (:5432)\n(Approvals · LISTEN/NOTIFY · RRF)"]
    Hooks["OmpHooksBridge & principal-mcp\n(Terminal ↔ Signal approvals & polls)"]
    DaguGate["Dagu (:22080)\n(dagu:// callback ↔ Web UI gate)"]
    Chat["LifeOS Chat (Phase 4)\n(omp --mode rpc · steer / abort)"]

    Phone <--> SignalCLI
    SignalCLI <--> Gateway
    Gateway -- "Level 5: audio/*" --> Whisper
    Whisper -- "transcript" --> Gateway
    Gateway -- "Level 6: stage files" --> Inbox
    Gateway <-- "Levels 1-4: atomic SQL + LISTEN" --> PG
    Hooks <-- "POST /v1/approvals (wait)" --> Gateway
    DaguGate <-- "POST /v1/approvals (dagu://)" --> Gateway
    Gateway -- "Level 7: RRF + steer / wake" --> Chat
    Inbox -. "5s grace / staged path" .-> Chat
```

---

## 5. Detail 4: Dagu (`:22080`) Workflows & 3-Tier Execution

Dagu queue serialization (`local` vs. `cloud`), native `approval:` gates, and strict 3-tier headless agent separation.

```mermaid
flowchart LR
    Dagu["Dagu (:22080)\n(Web UI · Scheduler · /mcp)"]
    LocalQ["local Queue\n(max_concurrency=1)"]
    CloudQ["cloud Queue\n(max_concurrency=2)"]
    Gate["Native approval: Gate\n(Web UI ↔ dagu:// callback)"]
    TierA["Tier A: claude-shim.py\n(Hooks & judges · local-only)"]
    TierB["Tier B: ephemeral-{omp,lifeos,agy}\n(One-shot · memory off · silent)"]
    TierC["Tier C: omp --mode rpc / agy acp\n(Long-lived steerable sessions)"]
    Router["local-router (:21080)\n(Strata :20080 · Whisper · Kokoro)"]
    Gateway["Principal Gateway (:22085)\n(/workflow · /v1/approvals · Signal)"]

    Gateway -- "/workflow" --> Dagu
    Dagu --> LocalQ
    Dagu --> CloudQ
    Dagu --> Gate
    Gate <-- "async /v1/approvals" --> Gateway
    LocalQ -- "local DAG steps" --> TierB
    CloudQ -- "cloud agy steps" --> TierB
    LocalQ -- "media / LLM steps" --> Router
    TierB -- "ephemeral-omp/lifeos" --> Router
    TierB -- "notify / conversation" --> Gateway
    TierA -- "local-only micro-calls" --> Router
    Gateway -- "Phase 4 chat (omp-rpc)" --> TierC
    TierC -- "local LLM" --> Router
```

---

## 6. Detail 5: Local Inference & Host Services (`agents-shared`)

Host inference plane behind `local-router` (`:21080`) across RX 7900 XTX dGPU (`vulkan1`), Radeon iGPU (`vulkan0`), and CPU, alongside Syncthing and PostgreSQL 18.

```mermaid
flowchart LR
    MyPAI["MyPAI Plane\n(Harnesses · Gateway :22085 · Dagu :22080)"]
    Router["local-router (:21080)\n(Unified OpenAI-compatible gateway)"]
    Strata["local-chat-strata (:20080)\n(qwen3.8-flash-next · dGPU · conc=1)"]
    Embed["local-embedding (:20082)\n(Qwen3-Embedding-0.6B · iGPU vulkan0)"]
    STT["local-speech-to-text (:20090)\n(whisper-server · iGPU vulkan0)"]
    TTS["local-text-to-speech (:20095)\n(kokoro-onnx · CPU · qwen3-tts opt)"]
    Image["local-image (:20100)\n(sd-server · iGPU vulkan0 · disabled)"]
    Syncthing["Syncthing (:8384 / :22000)\n(Phone ↔ host folder sync)"]
    PG["PostgreSQL 18 (:5432)\n(pgvector + pgroonga · mypai_gateway)"]

    MyPAI -- "OpenAI HTTP" --> Router
    MyPAI -- "SQL + LISTEN" --> PG
    MyPAI <-. "inbox / Phase 4 sync" .-> Syncthing
    Router --> Strata
    Router --> Embed
    Router --> STT
    Router --> TTS
    Router -. "when enabled" .-> Image
```
