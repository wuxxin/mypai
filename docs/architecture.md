# MyPAI Architecture

Authoritative overview of **MyPAI** on bare-metal Linux (Arch/Manjaro x86_64, AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU, 117 GiB RAM). Deep dives are linked per section; the roadmap is in [Backlog](todo.md) and the build history in [History](history.md).

## 1. The Whole System in One Flow

The principal talks to MyPAI through three surfaces. Everything routed by the gateway is deterministic (0 LLM) until it explicitly reaches a chat session. Agents reach every capability through four MCP servers; scheduled and multi-step work runs in Dagu; everything private stays on local inference.

```mermaid
flowchart TD
    subgraph Principal["Principal Surfaces"]
        Phone["Signal phone + GSConnect<br/>text · voice · image · polls (/mood) · reactions · quick actions"]
        Desk["GNOME desktop<br/>notifications · mypai-attention (--mood) · mypai-capture"]
        WebUI["Web UIs<br/>6-view Svelte 5 SPA :22085/ui · Dagu :22080 · Pulse :31337"]
    end

    subgraph Host["Host (unsandboxed)"]
        KPXC["KeePassXC + sandbox-ctl<br/>RAM-only %t/sandbox-ctl/*.env"]
        DB["mypai-desktop-bridge (mypai-io.slice)<br/>presence · GSConnect · dialogs · /system ops · /v1/inference-host"]
        SP["mypai-dbus-secrets-proxy (mypai-core.slice)<br/>org.freedesktop.Secret.* only"]
        PG[("PostgreSQL 18 :5432<br/>pgvector · pgroonga")]
    end

    subgraph InfSB["local-inference sandbox (local-inference.yml · ~/.local/sandbox/local-inference · local-inference.slice)"]
        Inf["local-router :21080 (/v1/events SSE · /v1/audio/dictations · WS /v1/realtime)<br/>Strata :20080 (+ S3 hook) · tiny :20081 · embed :20082 · fim :20083 (iGPU)<br/>sherpa STT :20090 · kokoro TTS :20095 (CPU)"]
    end

    subgraph SigSB["signal sandbox (signal.yml · mypai-io.slice · xdg_runtime/dbus: false · extra: [])"]
        Sig["mypai-signal-cli :20888 (JSON-RPC + SSE)"]
    end

    subgraph SyncSB["syncthing sandbox (syncthing.yml · mypai-io.slice · persistent_home · xdg_runtime/dbus: false)"]
        Sync["syncthing :8384<br/>~/device · ~/agent-shared · ~/public"]
    end

    subgraph SB["mypai sandbox (mypai.yml · ~/.local/sandbox/mypai)"]
        subgraph LifeOSBox["LifeOS-Mounted (private: [lifeos])"]
            GW["mypai-gateway :22085 (mypai-io.slice)<br/>7-level router · approvals · MoodReview (0-LLM) · sessions · + ~/device"]
            Chat["principal-chat<br/>omp --mode rpc (on demand)"]
            Pulse["mypai-pulse :31337 (mypai-core.slice)<br/>hooks · observability"]
            DaguLocal["mypai-dagu-local (mypai-workflows.slice)<br/>worker lane=local,lifeos=true (conc=1)"]
            LocCLI["profiles.local-lifeos<br/>lifeos · omp-call --local --lifeos"]
        end

        subgraph SharedBox["Shared-Only (NO lifeos mount)"]
            Dagu["mypai-dagu :22080 / :50055 (mypai-workflows.slice)<br/>coordinator · cloud lane · LIFEOS_* nulled"]
            CloudCLI["profiles.antigravity-gui & plain omp / agy<br/>antigravity (Stop telemetry hook) · omp-call"]
            HeadAgy["profiles.headless-agy<br/>agy-call --ephemeral / --workflow"]
        end

        Mesh["omp daemon.sock<br/>agents room v3"]
        MCP["MCP spine<br/>local-tools · peers · principal · workflow"]
    end

    subgraph FS["Host Filesystem Mounts (kernel-enforced)"]
        Shared["~/agent-shared · /data/download · ~/public"]
        Priv["~/agent-private/lifeos<br/>USER · MEMORY"]
    end

    Phone <--> Sig <--> GW
    Phone <--> Sync --> GW
    Desk <--> DB <--> GW
    WebUI --> GW & Dagu & Pulse

    GW <--> PG
    GW -- "Whisper / embeddings" --> Inf
    GW -- "spawn, steer" --> Chat
    Chat & LocCLI & CloudCLI --> MCP
    Chat & LocCLI & CloudCLI <--> Mesh
    GW <--> Dagu
    Dagu -- "gRPC :50055" --> DaguLocal
    Dagu --> HeadAgy
    DaguLocal --> LocCLI
    CloudCLI -- "Stop hook CL- telemetry" --> GW
    HeadAgy -- "local-tools only" --> Inf
    MCP -- "local-tools" --> Inf
    MCP -- "principal" --> GW
    MCP -- "workflow" --> Dagu
    MCP -- "peers" --> Mesh

    Priv -. "private: [lifeos]" .-> LifeOSBox
    Shared --> SB
    Shared --> SyncSB

    KPXC -. "RAM-only env" .-> SB & SigSB
    SP -. "dbus-secrets.sock" .-> Dagu & HeadAgy
    DB -. "desktop-bridge.sock + 0600 callback.token" .-> GW
```

## 2. Design Pillars

1. **Lean RAM budget (~170–220 MiB for the whole control plane).** Strata holds the `qwen3.8-flash-next` MoE in RAM and page cache. New daemons must be slim: no Docker, no JVM, no duplicate databases. Gateway chat sessions are on demand (`0 MiB` when idle).
2. **Strict single-slot dGPU inference + iGPU/CPU offload.** `local-router` (`:21080`) fronts dGPU Strata (`:20080`, `v0.2.36.1`, `concurrency=1`), while iGPU `Vulkan0` (`ROCR_VISIBLE_DEVICES=""` / `HIP_VISIBLE_DEVICES=""`) hosts `local-tiny` (`:20081`, `Nanbeige4.3-3B`), `local-embedding` (`:20082`, `Qwen3-Embedding-0.6B`), and `local-fim` (`:20083`, `Qwen2.5-Coder-1.5B` `f16` KV), and CPU (`OMP_WAIT_POLICY=PASSIVE`) runs `sherpa-onnx` STT (`:20090`) and `kokoro-onnx` TTS (`:20095`). Cloud work is separated in Dagu (`plan-cloud`/`build-cloud`/`verify-cloud`), and VRAM co-running follows [Host Topology](host-topology.md#4-vram-ram-co-running-allocation-map).
3. **Four dedicated sandboxes + host helpers (`sandbox-ctl` v2).** Interactive harnesses and core services (`omp`, `lifeos`, `agy`, `antigravity`, `omp-call`, `agy-call`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`) run in the `mypai` sandbox (`mypai.yml`), where `private: [lifeos]` is excluded from `general.mounts` and mounted explicitly only on `profiles.local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron`. Signal (`signal.yml`), Syncthing (`syncthing.yml`, config/state inside `persistent_home`), and Local Inference (`local-inference.yml`, `local-inference.{slice,target}`) run in their own deny-by-default minimal sandboxes (`general.capabilities` sets `network: true` only; `xdg_runtime: false` on all daemons; `protect_proc: invisible`). Only the two desktop/keyring bridges (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`) stay unsandboxed on the host ([Sandbox Manifests](sandbox-manifests.md)).
4. **Deterministic gateway first.** Reactions, swipe-replies, slash commands (`/mood`, `/board`, `/status`, ...), polls, attachments, read-only PIM projections (`src/mypai/gateway/pim.py`), and Hybrid Zero-LLM Mood Review (`src/mypai/gateway/mood.py`, `mood_signal.py`) never wake an LLM; only plain chat or explicit realtime voice does ([Principal Gateway](principal-gateway.md)).
5. **Four-server MCP spine, no recursion.** Workers get only `local-tools` ([MCP Servers](mcp-servers.md), [Execution Tiers](execution-tiers.md)).
6. **Dagu owns time and splits local vs. cloud.** All cron and multi-step workflows run in Dagu (`mypai-dagu` coordinator/cloud engine without a `lifeos` mount + `mypai-dagu-local` `tier=exec` and `mypai-dagu-cron` `tier=cron` workers with `private: [lifeos]` and no keyring proxy); Pulse is only the hooks/observability HTTP server ([Services](services.md)).
7. **Privacy firewall.** `~/agent-private/lifeos` (`USER`, `MEMORY`, `PIM`) is kernel-isolated (`sandbox-ctl` mounts) from cloud harnesses (`antigravity`, `agy-call`, `omp-call --cloud`, `mypai-dagu` cloud steps) and plain `omp`. `peers-mcp` uses a single monotonic 4-tier role ladder (`limited|peer|coordinator|admin`): interactive `antigravity` GUI and interactive `omp`/`lifeos` terminals run as `admin` (`principal-chat` = `coordinator`, `lifeos-ops` = `peer`), allowing cloud agents to collaborate with live local `lifeos` peers without reading private files directly; gateway policy decisions route through the unified `DecisionEngine` (`src/mypai/gateway/decisions.py`, `decisions:` in `config/gateway.yml`) using `review-judge` (`direct_llm`) and read-only `policy-judge` (`tool_agent` via `omp-call --local --lifeos --ephemeral`). LifeOS sessions pin every model role to local inference. See [Security Boundaries & Local-vs-Cloud Matrix](#4-security-boundaries-local-vs-cloud-matrix).
8. **One source of truth & explicit dual-mode packaging.** Every config, prompt, and manifest has one canonical home in the repo; in dev-repo mode (`LAUNCHER_INSTALL_SOURCE`), `sandbox-ctl scriptcopy` and `sandbox-ctl install` deploy derived copies into `~/.local/{bin,share/mypai}` and `~/.config/{mypai,dagu,systemd/user}` (taking precedence over `/usr/share/mypai`), while AUR `mypai-git` system-package mode consumes `/usr/bin/*`, `/usr/lib/python*/site-packages/mypai`, and `/usr/share/mypai/*` cleanly via `${LAUNCHER_BIN_DIR}` ([Host Topology](host-topology.md#installed-files-single-source-of-truth-map)).
9. **Python governance.** Prefer Arch/AUR packages over `uv` venvs for any Python component; escalate dependency choices before implementing.

## 3. Component Map

| Area | Component | Page |
| :--- | :--- | :--- |
| Sandbox | `sandbox-ctl`, `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml` | [Sandbox Manifests](sandbox-manifests.md), [Sandbox Engine](sandbox-ctl.md) |
| Inference | `local-router` (`:21080`), Strata (`:20080`), `local-tiny` (`:20081`), embed/FIM/STT/TTS | [Local Inference](inference/index.md), [Host Topology](host-topology.md) |
| Runtime | `omp` config, `eval`, `omp_rpc`, Mnemopi, mesh | [OMP Runtime](omp-runtime.md) |
| LifeOS | `OmpHooksBridge.ts`, `claude-shim`, guards, overlay | [LifeOS on OMP](lifeos-omp-architecture.md), [Upgrade Runbook](lifeos-upgrade-runbook.md) |
| Invocation | Tier A/B/C callers, invariants | [Execution Tiers](execution-tiers.md) |
| MCP | `local-tools`, `peers`, `principal`, `workflow` | [MCP Servers](mcp-servers.md) |
| I/O | Gateway, Svelte 5 SPA, `UiSurface` (`a2ui/0.8`), Signal UX, PIM, Voice, desktop bridge | [Principal Gateway](principal-gateway.md), [Gateway Reference](gateway-reference.md) |
| Services | systemd layers, helpers, secrets, DAGs | [Services](services.md) |
| Host | ports, filesystem, VRAM, scheduling | [Host Topology](host-topology.md) |
| Diagrams | focused schematics | [Diagrams](diagrams.md) |
| Verification | live E2E battery | [E2E Testing](e2e-testing.md) |

## 4. Security Boundaries & Local-vs-Cloud Matrix

Every boundary in MyPAI is explicitly classified as **Real** (kernel- or auth-enforced), **Convention** (policy, config, or prompt), or **Irrelevant** (accepted low risk on `127.0.0.1`):

| Boundary | Kind | Enforcement Mechanism |
| :--- | :---: | :--- |
| Host files outside `~/agent-shared`, `/data/download`, `~/public` | **Real** | `sandbox-ctl` bwrap/systemd mounts |
| Private LifeOS files (`~/agent-private/lifeos`) vs. interactive cloud (`antigravity`, `agy-call`, `omp-call --cloud`) & plain `omp` | **Real** | Removed from `general.mounts`; mounted **only** in `profiles.local-lifeos` (`omp-call --local --lifeos` / `lifeos`), `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron` |
| Private LifeOS files vs. Dagu cloud steps | **Real** | `mypai-dagu` (`dagu start-all` + gRPC coordinator `127.0.0.1:50055`, `--peer.insecure`) has **no** `lifeos` mount and nulls `LIFEOS_*` env vars; `mypai-dagu-local` (`tier=exec`) and `mypai-dagu-cron` (`tier=cron`) mount `private: [lifeos]` and have **no** `dbus-secrets-proxy` |
| Write-secret & KeePassXC exfiltration | **Real** | KeePassXC never mounted in sandbox (secrets injected via RAM-only `%t/sandbox-ctl/*.env`); Signal secrets gateway-only; `GH_TOKEN`/`HF_TOKEN` in `general.secrets` are strictly **read-only** tokens (write tokens stay outside `mypai.yml`); `org.freedesktop.Secret.*` only via filtered `mypai-dbus-secrets-proxy` into `mypai-dagu` and `profiles.headless-agy` |
| Gateway API, desktop actions & tool approvals | **Real** | `127.0.0.1` bind, Bearer token on all routes except `/health` and `/ui`, single `SIGNAL_OWNER_UUID` allowlist; `desktop-bridge.sock` mounted only in `mypai-gateway` (bridge has no keyring access); `OmpHooksBridge` `PreToolUse` → gateway approvals with `HIGH-RISK` CC (`cc_both` Desktop + Signal) |
| Desktop-bridge callback & Mood data auth | **Real** | `0600` `$XDG_RUNTIME_DIR/mypai/desktop-bridge/callback.token` generated atomically next to `desktop-bridge.sock` and mounted only in `mypai-gateway`; rejects agent `PRINCIPAL_GATEWAY_TOKEN` (`403`, unauthenticated `401`) on `POST /v1/approvals/{id}/resolve`, `POST /v1/asks/{id}/answer`, `POST /v1/presence/{desktop,mobile}`, `POST /v1/desktop/dismissed`, `POST /v1/ui/tickets`, and ALL data-bearing `/v1/mood*` routes (`/ui/mood*` requires UI session cookie + CSRF; `POST /v1/mood/reviews/trigger` and `/v1/overview` `mood` expose strictly non-PII receipts/counts) |
| Interactive `agy` `Stop`-hook telemetry | **Real** | `gemini/config/hooks.json` invokes stdlib-only `bin/agy-telemetry-hook`, reading strictly numeric `PLANNER_RESPONSE` token counters from local `transcript.jsonl` (zero prompt/content/thinking/tool text), skipping `AGY_EPHEMERAL=1`, and upserting `CL-<conversation_id>` to loopback `:22085/v1/telemetry/turns` |
| Host `/system` preflight & upgrade | **Real** | `desktop-bridge.sock` mounted only in `mypai-gateway`; `--enable-system-ops` + fixed `--upgrade-source` opt-in; preflight validates manifests via host `~/.local/bin/sandbox-ctl` inside isolated `python3 -I`; preflight SHA-256 digest (`HEAD` + status + manifests + `sandbox-ctl`) blocks TOCTOU mutation; mandatory `HIGH-RISK` (`cc_both` Desktop + Signal) approval + detached `systemd-run --user`; agent requests require `X-MyPAI-Peers-Role: admin` |
| `xdg_runtime: false`, `dbus: false` & 4-manifest deny-by-default | **Real** | `general.capabilities` sets `network: true` only across all 4 manifests; `/run/user/<uid>` masked (`UnsetEnvironment=XDG_RUNTIME_DIR` + `InaccessiblePaths`/`tmpfs`) on every daemon (`audio: true` exposes only PipeWire/PulseAudio sockets; `local-chat-strata` exposes only `$XDG_RUNTIME_DIR/local-inference`); `syncthing` keeps config/state inside `persistent_home`; `local-tiny`/`local-embedding`/`local-stt` pin iGPU `Vulkan0` with `ROCR_VISIBLE_DEVICES=""` & `HIP_VISIBLE_DEVICES=""`; uniform `ProtectProc=invisible`, `RestrictNamespaces=yes`, `RestrictSUIDSGID=yes`, `SystemCallArchitectures=native`; `tests/unit/test_sandbox_confinement.py` enforces on CI |
| MCP recursion | **Real** | `--only-mcp=local-tools` on `omp` workers; `AGY_EPHEMERAL=1` fail-fast on `agy-call --ephemeral`/`--workflow` |
| Loopback service tokens (`PRINCIPAL_GATEWAY_TOKEN`, `DAGU_AUTH_BASIC_PASSWORD`) in interactive agent env | **Irrelevant** | `127.0.0.1`-only tokens; useless off-host, required by MCP subprocesses (`principal-mcp`, `workflow-mcp`, `peers-mcp`) |
| Cloud agents editing DAG YAML (`workflow-mcp:dagu_change`) | **Convention** | Full `workflow-mcp` kept for supervised interactive `antigravity` GUI; unattended cloud workers use `AGY_EPHEMERAL=1` / `--only-mcp=local-tools` (no `workflow-mcp`) |
| Cloud ↔ local `lifeos` collaboration via `peers-mcp` | **Convention** | Cloud cannot read `~/agent-private/lifeos` directly (kernel mount isolation); collaborates via `peers-mcp` by messaging live local `lifeos` peers (`session:principal-chat` or terminal `lifeos`), which run locally (`llama.cpp`) and return sanitized answers |

### Kernel Mount Isolation, Dagu Split & `peers-mcp` Role Ladder

- **Kernel mount isolation of `~/agent-private/lifeos`:** `private: [lifeos]` is excluded from `general.mounts` in `mypai.yml`. Only `profiles.local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron` mount `~/agent-private/lifeos`. Inside the sandbox, `omp-call --local --lifeos` checks that `$LIFEOS_CONFIG_DIR` is mounted and fails closed otherwise, while `omp-call --cloud --lifeos` is hard-rejected at argument parsing.
- **Dagu coordinator (`mypai-dagu`) vs. local workers (`mypai-dagu-local`, `mypai-dagu-cron`):** `mypai-dagu` runs `dagu start-all` plus the gRPC coordinator (`127.0.0.1:50055 --peer.insecure`), mounts `dbus-secrets.sock` for headless cloud `agy-call --workflow` steps, and has neither a `lifeos` mount nor global `LIFEOS_*` passthrough. LifeOS and local-only DAGs/sub-DAGs declare `worker_selector` (`tier: exec` or `tier: cron`, `lane: local, lifeos: "true"`) and dispatch over gRPC to `mypai-dagu-local` (`max-active-runs=1` GPU mutex) or `mypai-dagu-cron` (`max-active-runs=2` for 0-LLM cron & `ship-serial`), both of which mount `private: [lifeos]` and have zero `dbus-secrets-proxy` access.
- **`peers-mcp` 4-tier monotonic role ladder (`--role` / `PEERS_ROLE`):** Replaces legacy `--scope` and `--allow-lifeos-delegate` with a single monotonic ladder: `limited` < `peer` < `coordinator` < `admin` (see [MCP Servers](mcp-servers.md#trust-roles-role-peers_role)). Interactive `antigravity` GUI and interactive `omp`/`lifeos` terminals run as `admin`, `principal-chat` runs as `coordinator`, and `session:lifeos-ops` runs as `peer` (`peers-mcp` handles live `session:*` / `pid:*` peers only; background execution runs on Dagu queues). Gateway policy decisions execute via the unified `DecisionEngine` (`review-judge` `direct_llm` and read-only `policy-judge` `tool_agent`).

## 5. Where to Read Next

- Daily operations and setup: [`README.md`](https://github.com/wuxxin/mypai/blob/main/README.md) (rendered as the [Overview](index.md)).
- Verifying a change: [E2E Testing](e2e-testing.md).
- Decisions and history: [History](history.md).
