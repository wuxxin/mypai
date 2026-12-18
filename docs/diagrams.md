# MyPAI Diagrams

Focused schematics. The single end-to-end flow lives in [Architecture](architecture.md#1-the-whole-system-in-one-flow); this page zooms into individual mechanisms. Ports and units: [Host Topology](host-topology.md), [Services](services.md).

---

## 1. Layering: Host, Sandboxes & systemd Slices

```mermaid
flowchart TD
    subgraph Host["Host (unsandboxed)"]
        KPXC["KeePassXC<br/>RAM-only %t/sandbox-ctl/*.env"]
        DBH["mypai-desktop-bridge<br/>(mypai-io.slice host helper)"]
        SPH["mypai-dbus-secrets-proxy<br/>(mypai-core.slice host helper)"]
        PGH[("PostgreSQL 18 :5432")]
    end

    subgraph LocalInfSB["local-inference sandbox (local-inference.yml · ~/.local/sandbox/local-inference · local-inference.slice)"]
        Inference["local-router :21080 (/v1/events SSE)<br/>Strata :20080 (+ S3 hook) · tiny :20081 (iGPU)<br/>embed :20082 · STT :20090 (iGPU) · TTS :20095 (CPU)"]
    end

    subgraph MypaiSB["mypai sandbox (mypai.yml · ~/.local/sandbox/mypai)"]
        subgraph IO["mypai-io.slice (CPU 200)"]
            GW["mypai-gateway :22085<br/>(private: [lifeos], ~/device)"]
        end
        subgraph CORE["mypai-core.slice (CPU 100)"]
            PUL["mypai-pulse :31337<br/>(private: [lifeos])"]
        end
        subgraph WFS["mypai-workflows.slice (CPU 50, MemoryMax 8G)"]
            DAG["mypai-dagu :22080 / :50055<br/>(NO lifeos mount, LIFEOS_* nulled)"]
            DAL["mypai-dagu-local<br/>(lane=local, lifeos=true, conc=1)"]
        end
        LocProf["profiles.local-lifeos<br/>lifeos · omp-call --local --lifeos"]
        SharedProf["Shared-only profiles (NO lifeos)<br/>omp · agy · antigravity-gui · headless-agy (agy-call)"]
    end

    subgraph SignalSB["signal sandbox (signal.yml · mypai-io.slice · xdg_runtime/dbus: false · extra: [])"]
        SIG["mypai-signal-cli :20888 (JSON-RPC + SSE)"]
    end

    subgraph SyncSB["syncthing sandbox (syncthing.yml · mypai-io.slice · persistent_home · xdg_runtime/dbus: false)"]
        SYN["syncthing :8384 (~/device · ~/agent-shared · ~/public)"]
    end

    KPXC -. "RAM-only env" .-> MypaiSB & SignalSB
    DBH -. "desktop-bridge.sock + 0600 callback.token" .-> GW
    SPH -. "dbus-secrets.sock" .-> DAG & SharedProf
    SIG <--> GW
    SYN --> GW
    DAG -- "gRPC :50055" --> DAL
    GW <--> PGH
    GW --> Inference
    DAG --> SharedProf
    DAL --> LocProf
    LocProf & SharedProf --> Inference
```

## 2. Execution Tiers: What Calls What

```mermaid
flowchart LR
    Hooks["LifeOS hooks · Pulse judges"] --> A["Tier A: claude-shim<br/>(stateless, local-only)"]
    DaguCloud["mypai-dagu (cloud, NO lifeos)"] --> EA["Tier B: agy-call --ephemeral / --workflow<br/>(profiles.headless-agy, AGY_EPHEMERAL=1)"]
    DaguCloud --> EO["Tier B: omp-call --local / --cloud --workflow<br/>(shared-only, memory:off, local-tools only)"]
    DaguLocal["mypai-dagu-local (lane=local, lifeos=true)"] --> EL["Tier B: omp-call --local --lifeos --workflow<br/>(profiles.local-lifeos, memory:off)"]
    DaguLocal --> EO
    RunOnce["peers-mcp: run_once"] --> EO & EA
    Ctrl["Gateway routing.controller (peer-controller)"] --> EL
    Spawn["peers-mcp: spawn_peer"] --> C["Tier C: omp --mode rpc / agy acp<br/>(steerable sessions)"]
    GWs["Gateway named sessions (principal-chat)"] --> C
    User["User Terminal / GUI"] --> TLoc["profiles.local-lifeos: lifeos"]
    User --> TSh["Shared-only: omp · agy · antigravity-gui"]
    A -- "local-tools" --> LT["local-tools (:21080)"]
    EO & EL & EA -- "local-tools only" --> LT
    C & TLoc & TSh --> All["all 4 MCP servers"]
```

---

## 3. Principal Gateway Inbound Routing & `NamedSessionManager` Dispatch

Zero-LLM 7-level inbound routing in `mypai-principal-gateway` (`:22085`) paired with `PrincipalIoExtension.ts`, declarative `sessions[]` (`~/.config/mypai/gateway.yml`), stateless `routing.controller:` (`peer-controller`, 30 s SLA), `PARKED` unpark, and the `callback.token` boundary.

```mermaid
flowchart LR
    SSE["signal-cli (:20888 SSE)\nSIGNAL_OWNER_UUID allowlist + dedup"] --> Ladder
    Agents["PrincipalIoExtension.ts & MCP/CLI\n/v1/approvals · /v1/asks · /v1/informs"] --> Engine["Track 2 Routing Engine\n(routing.controller 30 s SLA · Presence)"]
    Bridge["mypai-desktop-bridge\n(0600 callback.token auth)"] -- "/v1/approvals/{id}/resolve\n/v1/asks/{id}/answer\n/v1/presence/desktop" --> Engine

    subgraph Ladder["InboundRouter 7-Level Priority Ladder (src/mypai/gateway/inbound.py)"]
        L1["1 / 1b. Reactions & Polls (0 ms)\n👍/👎/✅/❌ on sent_ts · pollVote auto-close"]
        L2["2. Swipe-Reply on Approval (0 ms)\ny/n resolves · question forwards with context"]
        L3["3. Slash Commands (0 ms)\n/approve /deny /status /workflow /system\n/abort /close /new /queue /dnd /park /unpark"]
        L4["4. Bare Single-Approval (0 ms)\nrisk=normal & age <= 300 s only"]
        L5["5. Voice Note audio/*\n🎵 -> Whisper :21080 -> re-enter router"]
        L6["6. Attachment-Only (5 s grace)\nStage ~/agent-shared/inbox/signal/ (50 MiB)"]
        L7["7. Chat & Seed Quote\n2.5 s sliding / 8 s hard-cap coalescer"]
        L1 --> L2 --> L3 --> L4 --> L5 --> L6 --> L7
    end

    PG[("PostgreSQL 18 (:5432)\napprovals · asks · LISTEN/NOTIFY\ngateway events · deferred")]
    Dagu["Dagu (:22080)\nPOST /api/v1/dags/{name}/enqueue"]

    subgraph Sessions["NamedSessionManager & OmpRpcProcess"]
        Cfg["~/.config/mypai/gateway.yml\n(sessions[] + routing.controller)"]
        NSM["NamedSessionManager\n(30 s supervisor · /v1/sessions* API)"]
        Chat["PrincipalChatController (principal-chat)\nOmpRpcProcess (--rpc-ui · MYPAI_RPC_FORM_BRIDGE=1)"]
        Ctrl["peer-controller (one-shot)\nomp-call --local --lifeos --ephemeral (30 s SLA)"]
        Typing["10 s Typing Loop\nsendTyping JSON-RPC (:20888)"]
    end

    Outbound["Outbound Channels\nGNOME Desktop (bridge) + Signal JSON-RPC (:20888)\n(250 ms pace · 3,500-char · ||spoiler|| · 127.0.0.1)"]

    L1 & L2 & L4 <--> PG
    L3 -- "/approve /deny /status /park /unpark" --> PG
    L3 -- "/workflow /status" --> Dagu
    L3 -- "/system" --> Engine
    L3 -- "non-blocking /abort /close /new" --> Chat
    L3 -- "/queue -> follow_up" --> Chat
    L6 & L7 -- "IDLE wake or 👀 steer" --> Chat

    Engine <--> PG
    Engine -- "non-high-risk approver" --> Ctrl
    Engine -- "unpark async_follow_up" --> Chat
    Engine --> Outbound

    Cfg --> NSM --> Chat
    Chat <--> Typing
    Chat -- "Direct final reply or principal_inform" --> Outbound
    L1 & L2 & L3 & L4 --> Outbound
```

---

## 4. `OmpRpcProcess` & `principal-chat` Lifecycle State Machine

`PrincipalChatController` keeps `omp` at `0 MiB` RAM while `IDLE`, shares the `OmpRpcProcess` subprocess engine (`16 MiB` `RPC_STREAM_LIMIT_BYTES` NDJSON buffer) with `ManagedAgentSession`, and persists warm summaries cleanly on teardown.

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
    participant GW as mypai-gateway (:22085)
    participant PG as PostgreSQL (:5432)
    participant Emb as Embeddings (:21080 -> :20082)
    participant Strata as local-router (:21080)
    participant RPC as principal-chat (OmpRpcProcess)
    participant Hooks as OmpHooksBridge (SessionEnd)

    Note over GW,PG: Continuous role='system' ledger while principal-chat is IDLE or busy
    P->>GW: /approve, /status, /workflow, pollVote, POST /v1/{informs,approvals,asks}
    GW->>PG: INSERT principal_chat_turns (role='system', content=...)

    Note over P,RPC: Wake transition (IDLE -> WAKING)
    P->>GW: Signal message (2.5 s / 8 s coalesced)
    GW->>Emb: Embed query text (vector 1024, skip if offline)
    GW->>PG: hybrid_rrf_recall() single-query CTE (pgvector HNSW + pgroonga_query_escape FTS)
    PG-->>GW: Top summaries + turns (or pgroonga-only fallback)
    GW->>PG: fetch_recent_chat_turns() + fetch_system_events_since(last_seen_turn_id)
    PG-->>GW: Unseen [Gateway activity since last message] + updated watermark
    GW->>RPC: Spawn bin/lifeos --rpc-ui --name principal-chat (MYPAI_RPC_FORM_BRIDGE=1)
    GW->>RPC: Send prompt with recalled context + system activity + seed/approval context
    GW->>PG: INSERT principal turn + async _embed_turn_bg()
    RPC-->>P: Direct final reply (or principal_inform / principal_ask_question)
    GW->>PG: INSERT assistant turn + async _embed_turn_bg()

    Note over GW,Hooks: Idle teardown (60m sliding timer, /close, or /new)
    GW->>RPC: session-summary.md (5-8 bullet JSON + topics)
    RPC-->>GW: Summary JSON
    GW->>Emb: Embed summary_text
    GW->>PG: UPSERT principal_chat_summaries
    GW->>RPC: Close stdin (EOF)
    RPC->>Hooks: Fire SessionEnd -> native LifeOS USER/MEMORY

    Note over GW,Strata: Gateway boot crash recovery
    GW->>PG: reconcile_orphaned_sessions() finds turns without summary
    GW->>Strata: POST :21080/v1/chat/completions (summarize transcript)
    Strata-->>GW: Summary JSON
    GW->>Emb: Embed summary_text
    GW->>PG: UPSERT principal_chat_summaries
```

---

## 6. Cross-Harness MCP Spine, Trust Roles and Visibility

```mermaid
flowchart LR
    subgraph Callers
        Local["lifeos (local-lifeos) & omp (shared-only)<br/>peers PEERS_ROLE=admin"]
        Cloud["Antigravity GUI (shared-only)<br/>peers --role=admin"]
        Chat["principal-chat (coordinator, in mypai-gateway)"]
        Workers["omp-call / agy-call --ephemeral · claude-shim · routing.controller<br/>--only-mcp=local-tools · AGY_EPHEMERAL=1"]
    end

    subgraph Spine["MCP spine"]
        LT["local-tools (6)"]
        PE["peers (9 · src/mypai/mcp/peers/ + omp_mesh)"]
        PR["principal (7)"]
        WF["workflow (3)"]
    end

    subgraph Targets
        Mesh["daemon.sock · Dagu status=1 · gateway /v1/sessions"]
        Shared["~/agent-shared"]
        Private["~/agent-private/lifeos<br/>(kernel-mounted only in local-lifeos, gateway, pulse, dagu-local;<br/>peers limited role blocks private peers)"]
        GWT["mypai-gateway :22085"]
        DaguT["mypai-dagu :22080/dagu/mcp"]
        Router["local-router :21080 (confined local-inference.yml)"]
    end

    Local & Cloud & Chat --> LT & PE & PR & WF
    Workers --> LT
    LT --> Router
    PE --> Mesh & Shared & Private
    PR --> GWT
    WF --> DaguT
```

## 7. Approval & Ask State Machine (Controller, `PARKED`, and `callback.token`)

```mermaid
stateDiagram-v2
    [*] --> controller_check : "PrincipalIoExtension / MCP / Dagu\n(/v1/approvals or /v1/asks)"
    controller_check --> approved : "stateless peer-controller approve (non-high-risk, 30 s SLA)\n[asks require cited_rule + answer]"
    controller_check --> denied : "controller deny_adjust / deny_violation"
    controller_check --> pending : "high-risk · approver=null · escalate / timeout -> Presence"
    controller_check --> parked : "mobile silent & desktop unavailable (TTL paused)"

    pending --> approved : "Desktop (callback.token) · 👍 · y swipe · /approve n"
    pending --> denied : "Desktop Deny (callback.token) · 👎 · /deny"
    pending --> parked : "Later · /park · DND"
    parked --> pending : "desktop active · burst expiry · /unpark\n(asks deliver async_follow_up on answer)"
    pending --> expired : "TTL (300 s default)"
    pending --> cancelled : "caller cancel"
    approved --> [*] : "wait: return · async: dagu:// callback"
    denied --> [*]
    expired --> [*]
    cancelled --> [*]

    note right of pending
        First decision wins (Postgres row lock).
        Desktop callbacks require 0600 callback.token
        (agent PRINCIPAL_GATEWAY_TOKEN rejected 403).
        risk=high: cc_both Desktop + Signal, no bare y,
        routing.controller bypassed.
    end note
```

## 8. Hybrid Dagu Workflow with Local/Cloud Worker Split

```mermaid
sequenceDiagram
    autonumber
    participant Dagu as "mypai-dagu (queue=cloud, no lifeos, dbus-secrets.sock)"
    participant LocalW as "mypai-dagu-local (gRPC :50055, lane=local)"
    participant GW as "Gateway (:22085)"
    actor P as Principal
    participant Cloud as "agy-call --workflow (headless-agy)"
    participant Strata as "Strata (:20080)"

    Dagu->>LocalW: "dag.run scout_spec_local (worker_selector: lane=local)"
    LocalW->>Strata: "omp-call --local --workflow (read-only spec)"
    Strata-->>Dagu: "SPEC output"
    Dagu->>GW: "workflow-approval (async, dagu:// callback) + Dagu approval gate"
    GW-->>P: "Desktop dialog + Signal AP-n"
    P-->>GW: "approve (callback.token / 👍 / /approve)"
    GW->>Dagu: "dagu:// callback resumes run"
    Dagu->>Cloud: "agy-call --workflow (AGY_EPHEMERAL=1, dbus-secrets.sock)"
    Cloud-->>Dagu: "AGY_RESULT"
    Dagu->>LocalW: "dag.run review_and_verify_local (worker_selector: lane=local)"
    LocalW->>Strata: "omp-call --local --workflow (review + make all)"
    Strata-->>Dagu: "REVIEW_SUMMARY"
    Dagu->>GW: "workflow-inform (completion card)"
```

## 9. Kernel Mount & Secret Isolation Boundary Map

```mermaid
flowchart LR
    subgraph Host["Host (unsandboxed)"]
        KPXC["KeePassXC BrowserServer"]
        EnvFiles["%t/sandbox-ctl/*.env (0600 RAM-only)"]
        DB["mypai-desktop-bridge (mypai-io.slice)<br/>no keyring access · --enable-system-ops"]
        SP["mypai-dbus-secrets-proxy (mypai-core.slice)<br/>org.freedesktop.Secret.* only"]
        PrivFS[("~/agent-private/lifeos")]
        SharedFS[("~/agent-shared · /data/download · ~/public")]
    end

    subgraph LifeOSZone["mypai.yml — LifeOS-Mounted Containers (private: [lifeos])"]
        LocProf["profiles.local-lifeos<br/>(lifeos · omp-call --local --lifeos)"]
        GW["mypai-gateway<br/>(+ ~/device)"]
        Pulse["mypai-pulse"]
        DaguLoc["mypai-dagu-local<br/>(NO dbus-secrets-proxy)"]
    end

    subgraph CloudZone["mypai.yml — Shared-Only Containers (NO lifeos mount)"]
        AgyGUI["profiles.antigravity-gui (wayland/x11/dbus)<br/>& plain omp / agy (dbus: false)"]
        HeadAgy["profiles.headless-agy (agy-call)"]
        DaguCloud["mypai-dagu (LIFEOS_* nulled)"]
    end

    subgraph MinimalZone["Separate Hardened Sandboxes (deny-by-default · xdg_runtime: false · dbus: false)"]
        Sig["signal.yml (~/.local/sandbox/signal-cli · extra: [] · /run/user masked)"]
        Syn["syncthing.yml (~/.local/sandbox/syncthing · persistent_home · ~/device, ~/agent-shared, ~/public)"]
        LI["local-inference.yml (~/.local/sandbox/local-inference · local-inference.slice)<br/>:21080 router · Strata :20080 (+ S3 marker) · tiny :20081 · embed :20082 · STT :20090 · TTS :20095"]
    end

    KPXC -. "in-memory secret-export" .-> EnvFiles
    EnvFiles -. "EnvironmentFile=" .-> LifeOSZone & CloudZone & Sig
    PrivFS --> LifeOSZone
    SharedFS --> LifeOSZone & CloudZone & Syn
    DB -. "desktop-bridge.sock + 0600 callback.token" .-> GW
    SP -. "dbus-secrets.sock" .-> HeadAgy & DaguCloud
    LifeOSZone & CloudZone -- "127.0.0.1:21080" --> LI
```

## 10. Track 2 Unified Routing & Presence Decision Tree

```mermaid
flowchart TD
    In["Inbound inform / approval / ask"] --> HighCheck{"risk == high or\npriority == high?"}
    HighCheck -- "No (and approver set\nfor approval/ask)" --> Ctrl["Stateless routing.controller\n(peer-controller, 30 s SLA)"]
    Ctrl -- "approve / deny_adjust /\ndeny_violation" --> AutoRes["Auto-resolved + logged\n(asks require cited_rule + answer)"]
    Ctrl -- "escalate_high_risk" --> HighYes["effective_risk = high"]
    Ctrl -- "escalate_principal /\ntimeout / error" --> PresCheck
    HighCheck -- "No (no approver)" --> PresCheck["Evaluate PrincipalPresenceState"]
    HighCheck -- "Yes" --> HighYes --> HighPres{"desktop_available and\n(!mobile_silent or bypass)?"}

    HighPres -- "Yes" --> CCBoth["cc_both (GNOME CRITICAL + Signal)"]
    HighPres -- "No" --> HighMob{"!mobile_silent or\nhigh_risk_bypass?"}
    HighMob -- "Yes" --> SigOnly["signal"]
    HighMob -- "No" --> HighDesk{"desktop_available?"}
    HighDesk -- "Yes" --> DeskOnly["desktop"]
    HighDesk -- "No" --> ParkOrDef["inform: deferred\napproval/ask: PARKED (TTL paused)"]

    PresCheck --> NormDesk{"desktop_available and\n(preferred==desktop or mobile_silent)?"}
    NormDesk -- "Yes" --> DeskOnly
    NormDesk -- "No" --> NormMob{"!mobile_silent?"}
    NormMob -- "Yes" --> SigOnly
    NormMob -- "No" --> ParkOrDef
    ParkOrDef -- "desktop_active · burst expiry · /unpark" --> Unpark["unpark_all() -> re-deliver\n(unparked ask -> async_follow_up)"]
```

## 11. Gateway-Triggered `/system upgrade` & `/system restart` Flow

```mermaid
sequenceDiagram
    autonumber
    actor Caller as "Admin Agent (X-MyPAI-Peers-Role: admin)\nor Signal /system"
    participant GW as "mypai-gateway (:22085)"
    participant DB as "mypai-desktop-bridge\n(--enable-system-ops, --upgrade-source)"
    participant Val as "Host sandbox-ctl (python3 -I)"
    actor P as Principal
    participant Unit as "Detached systemd-run --user\n(mypai-sysop-*)"

    Caller->>GW: "POST /v1/system/{upgrade,restart} or /system ..."
    GW->>DB: "POST /v1/system/preflight (over desktop-bridge.sock)"
    DB->>Val: "Validate manifests with ~/.local/bin/sandbox-ctl (python3 -I)"
    Val-->>DB: "Validation PASS/FAIL"
    DB-->>GW: "Summary + SHA-256 preflight_digest"
    GW->>P: "Mandatory HIGH-RISK approval (cc_both Desktop + Signal)"
    P-->>GW: "Approve (callback.token / 👍 / /approve)"
    GW->>DB: "POST /v1/system/{upgrade,restart} (with expected_digest)"
    DB->>DB: "Recompute digest -> reject on TOCTOU mismatch"
    DB->>Unit: "systemd-run --user --no-block (--setenv=PRINCIPAL_GATEWAY_TOKEN)"
    Unit->>Unit: "scriptcopy -> sandbox-ctl install -> systemctl --user restart"
    Unit->>GW: "principal-inform (✅ ok or ❌ failed)"
```

