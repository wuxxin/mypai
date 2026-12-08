# MyPAI Architecture Diagrams

Visual reference for the **MyPAI** stack as of Phase 5. See [host-topology.md](host-topology.md), [principal-gateway.md](principal-gateway.md), [phase5-handoff.md](phase5-handoff.md), [phase-plan-architecture.md](phase-plan-architecture.md), and [lifeos-omp-architecture.md](lifeos-omp-architecture.md) for full schemas, port maps, and implementation details.

---

## 1. End-to-End Host, Sandbox & Service Topology

Complete separation across principal surfaces, host-side secrets/inference (`agents-shared`), the unified `mypai` sandbox (`sandbox-ctl`), the 3-layer systemd `--user` stack (`mypai-io`, `mypai-core`, `mypai-workflows`), and storage/messaging planes.

```mermaid
flowchart TD
    subgraph PrincipalPlane["Principal Surfaces"]
        Term["Terminal (omp / lifeos / ephemeral-*)"]
        IDE["Desktop (Antigravity GUI / Control Plane /ui / Dagu UI / Pulse UI)"]
        Phone["Signal Phone (Text / Voice / Files / Polls)"]
    end

    subgraph HostControl["Host Secrets, Helpers & Local Inference"]
        KPXC["KeePassXC + *-secrets.service\n(0600 RAM-only %t/sandbox-ctl/*.env)"]
        DesktopBridge["mypai-desktop-bridge\n(desktop-bridge/desktop-bridge.sock · AFK & Libadwaita)"]
        SecretsProxy["mypai-dbus-secrets-proxy\n(dbus-secrets/dbus-secrets.sock · org.freedesktop.Secret.*)"]
        Router["local-router (:21080)\n(Unified OpenAI-compatible router)"]
        Strata["Strata (:20080 dGPU conc=1)\n+ Embed (:20082) + STT (:20090) + TTS (:20095)"]
    end

    subgraph SandboxHarnesses["Unified mypai Sandbox (sandbox-ctl / mypai.yml)"]
        Harnesses["Harnesses (omp / lifeos / agy / antigravity)\n+ Tier B (ephemeral-omp / ephemeral-lifeos / ephemeral-agy)"]
        DaemonSock["omp daemon.sock\n(~/.omp/run/daemon/daemon.sock · agents/room v3)"]
        MCP["4-Server Arch-Python Stdio MCP Spine\n(local-tools · peers · principal · workflow)"]
    end

    subgraph PersistentService["3-Layer Systemd --user Stack (mypai.yml / signal.yml / syncthing.yml)"]
        Pulse["LifeOS Pulse (:31337)\n(Hooks & Observability HTTP)"]
        Gateway["mypai-principal-gateway (:22085)\n(--config ~/.config/mypai/gateway.yml)"]
        Dagu["Dagu v2.28.1 (:22080)\n(local conc=1 / cloud conc=2 · env_passthrough)"]
    end

    subgraph StateAndChannels["Host Data, Channels & Filesystem Firewall"]
        PG["PostgreSQL 18 (:5432, mypai_gateway)\n(pgvector HNSW · pgroonga · LISTEN/NOTIFY)"]
        Sig["signal-cli v0.102\n(:20888 SSE/JSON-RPC · :20889 Go REST)"]
        Sync["Syncthing (:8384 / :22000)\n(~/device/inbox · watchfiles)"]
        SharedFS["~/agent-shared\n(Code · inbox/signal · shared skills)"]
        PrivFS["~/agent-private/lifeos\n(USER/ · MEMORY/ · local-only)"]
    end

    Term & IDE --> Harnesses
    IDE --> Pulse & Dagu & Gateway
    Phone <--> Sig
    Phone <--> Sync

    KPXC -. "RAM-only EnvironmentFile" .-> SandboxHarnesses
    KPXC -. "tokens & Basic Auth" .-> PersistentService
    DesktopBridge -. "expose_sockets: desktop-bridge dir" .-> Gateway
    SecretsProxy -. "expose_sockets + env_passthrough" .-> Dagu
    SecretsProxy -. "headless-agy DBUS_SESSION_BUS_ADDRESS" .-> Harnesses

    Harnesses <--> DaemonSock
    Harnesses <--> MCP
    MCP -- "HTTP :21080" --> Router
    MCP -- "Bearer :22085" --> Gateway
    MCP -- "Basic Auth :22080/mcp" --> Dagu
    Router --> Strata

    Sig <--> Gateway
    Sync -- "watchfiles" --> Gateway
    Gateway <--> PG
    Gateway -- "Whisper :21080" --> Router
    Gateway <--> Dagu
    Gateway -- "bin/lifeos --rpc-ui (principal-chat)" --> DaemonSock
    Dagu -- "local / cloud steps" --> Harnesses
    Dagu -- "LLM / media HTTP" --> Router

    Harnesses <--> SharedFS
    Harnesses -- "local/resident only" --> PrivFS
    Gateway -- "stage attachments" --> SharedFS
    Pulse <--> PrivFS
```

---

## 2. Principal Gateway Inbound Routing & `NamedSessionManager` Dispatch

Zero-LLM 7-level inbound routing in `mypai-principal-gateway` (`:22085`) paired with declarative `sessions[]` (`~/.config/mypai/gateway.yml`), `NamedSessionManager`, and non-blocking `OmpRpcProcess` session control.

```mermaid
flowchart LR
    SSE["signal-cli (:20888 SSE)\nSIGNAL_OWNER_UUID allowlist + dedup"] --> Ladder

    subgraph Ladder["InboundRouter 7-Level Priority Ladder (src/mypai/gateway/router.py)"]
        L1["1 / 1b. Reactions & Polls (0 ms)\n👍/👎/✅/❌ on sent_ts · pollVote auto-close"]
        L2["2. Swipe-Reply on Approval (0 ms)\ny/n resolves · question forwards with context"]
        L3["3. Slash Commands (0 ms)\n/approve /deny /status /workflow /abort /close /new /queue /dnd /park /unpark"]
        L4["4. Bare Single-Approval (0 ms)\nrisk=normal & age <= 300 s only"]
        L5["5. Voice Note audio/*\n🎙️ -> Whisper :20090 -> re-enter router"]
        L6["6. Attachment-Only (5 s grace)\nStage ~/agent-shared/inbox/signal/ (50 MiB)"]
        L7["7. Chat & Seed Quote\n2.5 s sliding / 8 s hard-cap coalescer"]
        L1 --> L2 --> L3 --> L4 --> L5 --> L6 --> L7
    end

    PG[("PostgreSQL 18 (:5432)\napprovals · polls · LISTEN/NOTIFY\ngateway events · deferred")]
    Dagu["Dagu (:22080)\nPOST /api/v1/dags/{name}/enqueue"]

    subgraph Sessions["NamedSessionManager & OmpRpcProcess"]
        Cfg["~/.config/mypai/gateway.yml\n(sessions[] single source of truth)"]
        NSM["NamedSessionManager\n(30 s supervisor · /v1/sessions* API)"]
        Chat["LifeOSChatController (principal-chat)\nOmpRpcProcess (--rpc-ui · MYPAI_RPC_FORM_BRIDGE=1)"]
        Typing["10 s Typing Loop\nPUT/DELETE :20889/v1/typing-indicator"]
    end

    Outbound["Serialized Outbound REST (:20889)\n250 ms pace · 3,500-char chunks · 3x retry\n||spoiler|| · 127.0.0.1 links"]

    L1 & L2 & L4 <--> PG
    L3 -- "/approve /deny /status /park" --> PG
    L3 -- "/workflow /status" --> Dagu
    L3 -- "non-blocking /abort /close /new" --> Chat
    L3 -- "/queue -> follow_up" --> Chat
    L6 & L7 -- "IDLE wake or 👀 steer" --> Chat

    Cfg --> NSM --> Chat
    Chat <--> Typing
    Chat -- "Direct final reply (formatted)\nor principal_notify (source==chat.name)" --> Outbound
    L1 & L2 & L3 & L4 --> Outbound
```

---

## 3. `OmpRpcProcess` & `principal-chat` Lifecycle State Machine

`LifeOSChatController` keeps `omp` at `0 MiB` RAM while `IDLE`, shares the `OmpRpcProcess` subprocess engine (`16 MiB` `RPC_STREAM_LIMIT_BYTES` NDJSON buffer) with `ManagedAgentSession`, and persists warm summaries cleanly on teardown.

```mermaid
stateDiagram-v2
    [*] --> IDLE : "Startup (start=on_demand, 0 MiB omp RAM)"
    [*] --> WAKING : "start=always via NamedSessionManager"

    IDLE --> WAKING : "Inbound turn / POST /v1/sessions/{name}/start"
    WAKING --> ACTIVE : "Hybrid RRF + system ledger injected · ready frame received"
    WAKING --> IDLE : "Spawn or handshake failure (crash notice if unexpected)"

    ACTIVE --> ACTIVE : "👀 + RPC steer / /queue follow_up / /abort · 10 s typing loop"
    ACTIVE --> RETAINING : "60m sliding idle / /close / /new / POST /v1/sessions/{name}/stop"
    ACTIVE --> IDLE : "Unexpected process exit (restarted by 30 s supervisor if start=always)"

    RETAINING --> IDLE : "5-8 bullet JSON summary saved -> stdin EOF (SessionEnd)"

    note right of WAKING
        Exports MYPAI_PRINCIPAL_SOURCE=principal-chat,
        MYPAI_RPC_FORM_BRIDGE=1 (--rpc-ui), and PEERS_ROLE=coordinator.
        Attaches to daemon.sock and appears in GET /v1/sessions.
    end note
```

---

## 4. Hybrid RRF Memory, Gateway Event Ledger & Crash Recovery

How `principal-chat` retains continuity across `IDLE` unloads and unexpected crashes without leaving blind spots for gateway-handled actions.

```mermaid
sequenceDiagram
    autonumber
    participant P as Principal / Callers
    participant GW as Gateway (Router & API)
    participant PG as PostgreSQL (:5432)
    participant Emb as Embeddings (:20082)
    participant Strata as local-router (:21080)
    participant RPC as principal-chat (OmpRpcProcess)
    participant Hooks as OmpHooksBridge (SessionEnd)

    Note over GW,PG: Continuous role='system' ledger while principal-chat is IDLE or busy
    P->>GW: "/approve / /status / /workflow / pollVote / POST /v1/{notify,approvals,polls,conversations/start}"
    GW->>PG: "INSERT principal_chat_turns (role='system', content=...)"

    Note over P,RPC: Wake transition (IDLE -> WAKING)
    P->>GW: "Signal message (2.5 s / 8 s coalesced)"
    GW->>Emb: "Embed query text (vector 1024; skip if offline)"
    GW->>PG: "hybrid_rrf_recall(): single-query CTE (pgvector HNSW + pgroonga_query_escape FTS)"
    PG-->>GW: "Top summaries + turns (or pgroonga-only fallback)"
    GW->>PG: "fetch_recent_chat_turns() + fetch_system_events_since(last_seen_turn_id)"
    PG-->>GW: "Unseen [Gateway activity since last message] + updated watermark"
    GW->>RPC: "Spawn bin/lifeos --rpc-ui --name principal-chat (MYPAI_RPC_FORM_BRIDGE=1)"
    GW->>RPC: "Send prompt with recalled context + system activity + seed/approval context"
    GW->>PG: "INSERT principal turn + async _embed_turn_bg()"
    RPC-->>P: "Direct final reply (or principal_notify / principal_ask_question)"
    GW->>PG: "INSERT assistant turn + async _embed_turn_bg()"

    Note over GW,Hooks: Idle teardown (60m sliding timer, /close, or /new)
    GW->>RPC: "session-summary.md (5-8 bullet JSON + topics)"
    RPC-->>GW: "Summary JSON"
    GW->>Emb: "Embed summary_text"
    GW->>PG: "UPSERT principal_chat_summaries"
    GW->>RPC: "Close stdin (EOF)"
    RPC->>Hooks: "Fire SessionEnd -> native LifeOS USER/MEMORY"

    Note over GW,Strata: Gateway boot crash recovery
    GW->>PG: "reconcile_orphaned_sessions() finds turns without summary"
    GW->>Strata: "POST :21080/v1/chat/completions (summarize transcript)"
    Strata-->>GW: "Summary JSON"
    GW->>Emb: "Embed summary_text"
    GW->>PG: "UPSERT principal_chat_summaries"
```

---

## 5. Cross-Harness MCP Spine, Trust Roles & Bidirectional Approvals

Role-enforced visibility and privacy firewall across `omp`/`lifeos` and `agy`/`Antigravity`, uniform 3-tier execution isolation, and single-winner approvals across Terminal, Signal, and Dagu.

```mermaid
flowchart LR
    subgraph Harnesses["Interactive & Headless Callers"]
        LocalOMP["omp / lifeos Interactive\n(mcp.json: --scope=local · honors PEERS_ROLE)"]
        CloudAGY["agy / Antigravity GUI\n(mcp_config.json: --role=peer --scope=sanitized)"]
        TierAB["Tier A & Tier B Workers\n(claude-shim.py · ephemeral-{omp,lifeos,agy})"]
    end

    subgraph Spine["4 Arch-Python Stdio MCP Servers"]
        LocalTools["local-tools\n(5 media tools -> :21080)"]
        PeersMCP["peers-mcp\n(role=peer / resident / admin\n+ --allow-lifeos-delegate)"]
        PrincipalMCP["principal-mcp (7 tools)\n(notify · approval · question · seed · react · health)"]
        WorkflowMCP["workflow-mcp\n(dagu_read · dagu_change · dagu_execute)"]
    end

    subgraph Targets["Visibility, Privacy & Approval Targets"]
        Mesh["daemon.sock + Dagu status=1\n+ GET :22085/v1/sessions (Bearer)"]
        Shared["~/agent-shared\n(open to peer & resident)"]
        Private["~/agent-private/lifeos\n(gated behind resident/admin or allow-delegate)"]
        Hooks["OmpHooksBridge.ts\n(PreToolUse ask & tool_approval_requested)"]
        DaguGate["Dagu (:22080)\n(approval: step + dagu:// callback)"]
        Gateway["mypai-principal-gateway (:22085)\n(/health minimal · /v1/* Bearer · Signal 👍/👎)"]
    end

    LocalOMP --> LocalTools & PeersMCP & PrincipalMCP & WorkflowMCP
    CloudAGY --> LocalTools & PeersMCP & PrincipalMCP & WorkflowMCP
    TierAB -- "--only-mcp=local-tools\n(AGY_EPHEMERAL=1 blocks others)" --> LocalTools

    PeersMCP -- "list_peers / send_peer" --> Mesh
    PeersMCP -- "sanitized scope OK" --> Shared
    PeersMCP -- "resident/admin or delegate flag" --> Private

    PrincipalMCP -- "MYPAI_PRINCIPAL_SOURCE" --> Gateway
    WorkflowMCP -- "Basic Auth :22080/mcp" --> DaguGate

    Hooks <-- "mode=wait + resolveToolApproval" --> Gateway
    DaguGate <-- "mode=async + dagu:// callback" --> Gateway
```
