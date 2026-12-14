# MyPAI Diagrams

Focused schematics. The single end-to-end flow lives in [Architecture](architecture.md#1-the-whole-system-in-one-flow); this page zooms into individual mechanisms. Ports and units: [Host Topology](host-topology.md), [Services](services.md).

---

## 1. Layering: Host, Sandbox, systemd Slices

```mermaid
flowchart TD
    subgraph Host["Host (unsandboxed)"]
        KPXC["KeePassXC"]
        Helpers["mypai-desktop-bridge · mypai-dbus-secrets-proxy"]
        Inference["local-router :21080 → Strata · embed · STT · TTS · image"]
        PGH[("PostgreSQL :5432")]
    end

    subgraph Sandbox["mypai sandbox (sandbox-ctl)"]
        subgraph IO["mypai-io.slice (CPU 200)"]
            GW["mypai-gateway :22085"]
            SIG["signal-cli :20888 · rest-api :20889"]
            SYN["syncthing"]
        end
        subgraph CORE["mypai-core.slice (CPU 100)"]
            PUL["mypai-pulse :31337"]
        end
        subgraph WFS["mypai-workflows.slice (CPU 50, MemoryMax 8G)"]
            DAG["mypai-dagu :22080 / :50055<br/>(no lifeos mount)"]
            DAL["mypai-dagu-local<br/>(lane=local, lifeos=true, conc=1)"]
        end
        CLI["Interactive: omp · lifeos · agy · antigravity"]
        EPH["Workers: omp-call · agy-call"]
    end

    KPXC -. "RAM-only env" .-> Sandbox
    Helpers -. "desktop-bridge.sock → gateway only" .-> GW
    Helpers -. "dbus-secrets.sock → dagu, headless-agy only" .-> DAG
    DAG -- "gRPC :50055" --> DAL
    GW <--> PGH
    GW --> Inference
    DAG & DAL --> EPH
    EPH --> Inference
    CLI --> Inference
```

## 2. Execution Tiers: What Calls What

```mermaid
flowchart LR
    Hooks["LifeOS hooks, Pulse judges"] --> A["Tier A: claude-shim<br/>stateless, local-only"]
    Dagu["Dagu steps"] --> B["Tier B: ephemeral-omp / lifeos / agy<br/>one-shot, memory off"]
    RunOnce["peers:run_once"] --> B
    Spawn["peers:spawn_peer"] --> C["Tier C: omp --mode rpc / agy acp<br/>steerable sessions"]
    GWs["Gateway named sessions"] --> C
    User["Terminal / GUI"] --> TUI["Interactive omp · lifeos · agy"]
    A -- "local-tools" --> LT["local-tools"]
    B -- "local-tools only" --> LT
    C & TUI --> All["all 4 MCP servers"]
```

---

## 3. Principal Gateway Inbound Routing & `NamedSessionManager` Dispatch

Zero-LLM 7-level inbound routing in `mypai-principal-gateway` (`:22085`) paired with declarative `sessions[]` (`~/.config/mypai/gateway.yml`), `NamedSessionManager`, and non-blocking `OmpRpcProcess` session control.

```mermaid
flowchart LR
    SSE["signal-cli (:20888 SSE)\nSIGNAL_OWNER_UUID allowlist + dedup"] --> Ladder

    subgraph Ladder["InboundRouter 7-Level Priority Ladder (src/mypai/gateway/router.py)"]
        L1["1 / 1b. Reactions & Polls (0 ms)\n👍/👎/✅/❌ on sent_ts · pollVote auto-close"]
        L2["2. Swipe-Reply on Approval (0 ms)\ny/n resolves · question forwards with context"]
        L3["3. Slash Commands (0 ms)\n/approve /deny /status /workflow /abort /close /new /queue /dnd /park /unpark"]
        L4["4. Bare Single-Approval (0 ms)\nrisk=normal & age <= 300 s only"]
        L5["5. Voice Note audio/*\n🎵 -> Whisper :21080 -> re-enter router"]
        L6["6. Attachment-Only (5 s grace)\nStage ~/agent-shared/inbox/signal/ (50 MiB)"]
        L7["7. Chat & Seed Quote\n2.5 s sliding / 8 s hard-cap coalescer"]
        L1 --> L2 --> L3 --> L4 --> L5 --> L6 --> L7
    end

    PG[("PostgreSQL 18 (:5432)\napprovals · asks · LISTEN/NOTIFY\ngateway events · deferred")]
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

## 4. `OmpRpcProcess` & `principal-chat` Lifecycle State Machine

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

## 5. Hybrid RRF Memory, Gateway Event Ledger & Crash Recovery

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
    P->>GW: "/approve / /status / /workflow / pollVote / POST /v1/{notifications,approvals,asks,conversations/start}"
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

---

## 6. Cross-Harness MCP Spine, Trust Roles and Visibility

```mermaid
flowchart LR
    subgraph Callers
        Local["omp / lifeos<br/>peers PEERS_ROLE=admin"]
        Cloud["Antigravity GUI<br/>peers --role=admin"]
        Chat["principal-chat (coordinator)"]
        Workers["omp-call / agy-call --ephemeral · claude-shim · routing.controller<br/>--only-mcp=local-tools · AGY_EPHEMERAL=1"]
    end

    subgraph Spine["MCP spine"]
        LT["local-tools (5)"]
        PE["peers (9)"]
        PR["principal (7)"]
        WF["workflow (3)"]
    end

    subgraph Targets
        Mesh["daemon.sock · Dagu status=1 · gateway /v1/sessions"]
        Shared["~/agent-shared"]
        Private["~/agent-private/lifeos<br/>(kernel-mounted only in local-lifeos, gateway, pulse, dagu-local;<br/>peers limited role blocks private peers)"]
        GWT["gateway :22085"]
        DaguT["Dagu :22080/mcp"]
        Router["router :21080"]
    end

    Local & Cloud & Chat --> LT & PE & PR & WF
    Workers --> LT
    LT --> Router
    PE --> Mesh & Shared & Private
    PR --> GWT
    WF --> DaguT
```

## 7. Approval State Machine and Single-Winner Resolution

```mermaid
stateDiagram-v2
    [*] --> pending : "principal_ask_approval / OmpHooksBridge / Dagu approval"
    pending --> approved : "Desktop button · 👍 · y swipe-reply · /approve n · controller approve"
    pending --> denied : "Desktop Deny · 👎 · /deny · controller deny"
    pending --> parked : "Later · /park · DND"
    parked --> pending : "desktop active · /unpark"
    pending --> expired : "TTL (300 s default)"
    pending --> cancelled : "caller cancel"
    approved --> [*] : "wait: return · async: dagu:// callback"
    denied --> [*]
    expired --> [*]
    cancelled --> [*]
    note right of pending
        First decision wins (Postgres row lock).
        Other channels are closed or updated.
        risk=high: CC to Desktop and Signal, no bare y,
        stateless routing.controller bypassed.
    end note
```

## 8. Hybrid Dagu Workflow with Approval Gate

```mermaid
sequenceDiagram
    autonumber
    participant Dagu as Dagu 
    participant GW as Gateway
    actor P as Principal
    participant Cloud as ephemeral-agy
    participant Strata as Strata (local-router)

    Dagu->>Strata: scout_spec (dagu-omp)
    Dagu->>GW: dagu-approval (async, dagu:// callback)
    GW-->>P: Desktop dialog + Signal AP-n
    P-->>GW: approve
    GW->>Dagu: callback resumes run
    Dagu->>Cloud: implement_agy (dagu-agy, AGY_EPHEMERAL=1, dbus proxy)
    Cloud-->>Dagu: final response text
    Dagu->>Strata: review_and_verify (dagu-omp)
```

