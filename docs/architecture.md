# MyPAI Architecture

Authoritative overview of **MyPAI** on bare-metal Arch Linux / Manjaro / CachyOS (x86_64, AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU, 117 GiB host RAM). Focused subsystem contracts live in [Gateway & Work Board](gateway-and-board.md), [MCP Spine & Execution Tiers](mcp-and-tiers.md), [Local Inference](inference.md), [Runtime & LifeOS](runtime-and-lifeos.md), and [Sandbox & Topology](sandbox-and-topology.md).

---

## 1. Whole-System Integration Flow

The principal interacts through Signal, WebUI (`:22085/ui`), TTY (`principal-chat`), and GNOME Desktop. Every control path in `mypai-gateway` is deterministic (`0` LLM) until explicitly routed to a chat session or judge. Scheduled and multi-step work runs on Dagu; all private personal data stays on local inference.

```mermaid
flowchart TD
    P["Principal (Signal · WebUI · TTY · GNOME)"]
    HB["Host Bridges (desktop-bridge · dbus-secrets-proxy)"]
    GW["mypai-gateway (:22085)"]
    PG[("PostgreSQL 18 (:5432)")]
    INF["local-router (:21080) + GPU/iGPU/CPU Backends"]
    LIFE["LifeOS + omp (Local Private Mount)"]
    DAG["Dagu v2.31.1 (:22080, 7 queues, 23 DAGs)"]
    CLD["Cloud Lane (agy / Antigravity, No Private Mount)"]

    P <--> GW
    P <--> HB
    HB <--> GW
    GW <--> PG
    GW --> INF
    GW <--> LIFE
    GW <--> DAG
    DAG --> LIFE
    DAG --> CLD
    LIFE --> INF
```

---

## 2. Design Pillars

1. **Lean control-plane RAM (`~170–220 MiB`).** Strata keeps the `qwen3.8-flash-next` MoE in RAM and page cache. No Docker, no JVM, no duplicate databases. Named chat sessions wake on demand (`0 MiB` `omp` RAM when idle).
2. **Strict single-slot dGPU + iGPU/CPU offload.** `local-router` (`:21080`) fronts dGPU Strata (`:20080`, `concurrency=1`), while iGPU `Vulkan0` (`ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`) hosts `local-tiny` (`:20081`), `local-embedding` (`:20082`), and `local-fim` (`:20083`, `f16` KV), and CPU (`OMP_WAIT_POLICY=PASSIVE`) runs `sherpa-onnx` STT (`:20090`) and `kokoro-onnx` TTS (`:20095`). Lightweight LifeOS hooks (`PromptProcessing.hook.ts`, lightweight `MicroIntegrity.hook.ts`) route to `tiny` so they never stall dGPU chat turns.
3. **Four deny-by-default sandboxes + two host helpers (`sandbox-ctl` v2).** `mypai.yml`, `signal.yml`, `syncthing.yml`, and `local-inference.yml` enforce `network: true` only, `xdg_runtime: false` on daemons, and `protect_proc: invisible`. Only `mypai-desktop-bridge` and `mypai-dbus-secrets-proxy` run unsandboxed on the host.
4. **Deterministic gateway first.** Reactions, swipe-replies, unified slash commands (`src/mypai/gateway/slash_commands.py`), polls, attachments, and read-only PIM projections execute in Python + PostgreSQL without waking an LLM.
5. **Four-server MCP spine, zero recursion.** `principal`, `peers`, `workflow`, and `local-tools` map 1:1 to control-plane services. Ephemeral workers expose only `local-tools`.
6. **Dagu owns time and splits local vs. cloud.** All cron and multi-step workflows run across 7 queues and 23 DAGs on Dagu (`mypai-dagu` coordinator/cloud + `mypai-dagu-local` `tier=exec` + `mypai-dagu-cron` `tier=cron`). Least-privilege PIM credentials stay scoped strictly to `pim-sync-local.yaml`, never globally in `base.yaml`.
7. **Kernel-enforced privacy firewall.** `~/agent-private/lifeos` (`USER`, `MEMORY`, `PIM`, `WORK`) is excluded from `general.mounts` and unmounted in cloud harnesses (`antigravity-gui`, `headless-agy`, `mypai-dagu`) and plain `omp`.
8. **Single source of truth & dual-mode packaging.** Every config, prompt, pricing table (`config/pricing.yml`), manifest, and DAG has one canonical home in the repo. Dev-repo mode (`LAUNCHER_INSTALL_SOURCE`) installs derived copies under `~/.local/` and `~/.config/`; AUR `mypai-git` consumes `/usr/bin/*`, `/usr/lib/python*/site-packages/mypai/`, and `/usr/share/mypai/*` cleanly.

---

## 3. Local-vs-Cloud Privacy Firewall

```mermaid
flowchart LR
    PRIV["~/agent-private/lifeos (USER · MEMORY · PIM · WORK)"]
    LBOX["Local Private (gateway · pulse · dagu-local · dagu-cron · lifeos)"]
    SHRD["~/agent-shared · /data/download · ~/public"]
    CBOX["Cloud / Plain (antigravity · agy-call · dagu cloud · omp)"]
    GW["mypai-gateway (:22085)"]
    PEER["peers-mcp (session:lifeos-ops privacy airlock)"]
    RTR["local-router (:21080)"]

    PRIV -. "kernel mount" .-> LBOX
    SHRD --> LBOX
    SHRD --> CBOX
    LBOX --> RTR
    LBOX <--> GW
    CBOX -. "delegated query only" .-> PEER
    PEER --> LBOX
```

- **Kernel mount isolation (Real boundary):** `private: [lifeos]` mounts **only** in `profiles.local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron`. `omp-call --cloud --lifeos` fails immediately at argument parsing.
- **Dagu coordinator vs. local workers (Real boundary):** `mypai-dagu` (`dagu start-all` + gRPC coordinator `127.0.0.1:50055`) has zero `lifeos` mount and nulls `LIFEOS_*` env vars while mounting `dbus-secrets.sock` for cloud `agy-call --workflow` steps. Local DAGs declare `worker_selector` (`lane: local, lifeos: "true"`) and dispatch over gRPC to `mypai-dagu-local` (`max-active-runs=1` GPU mutex) or `mypai-dagu-cron` (`max-active-runs=2`, `0`-LLM cron & `ship-serial`).
- **Cloud ↔ local collaboration (Convention boundary):** Cloud agents collaborate with private LifeOS/PIM workflows strictly by messaging `session:lifeos-ops` via `peers-mcp`, which runs locally and returns sanitized answers without exposing raw private files.

---

## 4. Sandbox & Control-Plane Layering

```mermaid
flowchart TD
    HOST["Host Layer (KeePassXC · desktop-bridge · dbus-secrets-proxy)"]
    INFSB["local-inference.yml (local-inference.slice)"]
    SIGSB["signal.yml (signal-cli :20888)"]
    SYNSB["syncthing.yml (syncthing :8384)"]
    MYPSB["mypai.yml (mypai-{io,core,workflows}.slice)"]
    LMOUNT["LifeOS-Mounted Units & local-lifeos"]
    CMOUNT["Shared-Only Units & Cloud Profiles"]

    HOST -. "RAM env + sockets" .-> MYPSB
    HOST -. "RAM env" .-> SIGSB
    MYPSB --> LMOUNT
    MYPSB --> CMOUNT
    LMOUNT --> INFSB
    LMOUNT <--> SIGSB
    LMOUNT <--> SYNSB
```

For full manifest schemas, systemd unit splits, Dagu queue topology, and the Installed-Files SSOT map, see [Sandbox & Host Topology](sandbox-and-topology.md).

---

## 5. Security Boundary Matrix

Every boundary is classified as **Real** (kernel- or auth-enforced), **Convention** (policy/prompt), or **Irrelevant** (accepted low risk on `127.0.0.1`):

| Boundary | Kind | Enforcement Mechanism |
| :--- | :---: | :--- |
| Host files outside `~/agent-shared`, `/data/download`, `~/public` | **Real** | `sandbox-ctl` bwrap/systemd mounts |
| `~/agent-private/lifeos` vs. cloud harnesses & plain `omp` | **Real** | Excluded from `general.mounts`; mounted only in `local-lifeos`, `gateway`, `pulse`, `dagu-local`, `dagu-cron` |
| `~/agent-private/lifeos` vs. Dagu cloud steps | **Real** | `mypai-dagu` has no `lifeos` mount and nulls `LIFEOS_*`; local workers have no `dbus-secrets-proxy` |
| KeePassXC & write-secret exfiltration | **Real** | RAM-only `%t/sandbox-ctl/*.env`; `GH_TOKEN`/`HF_TOKEN` read-only; `org.freedesktop.Secret.*` filtered via `mypai-dbus-secrets-proxy`; PIM secrets scoped strictly to `pim-sync-local.yaml` |
| Gateway auth tiers & cookie-only live views | **Real** | `127.0.0.1` bind; Bearer `PRINCIPAL_GATEWAY_TOKEN` on `/v1/*`; `0600` `callback.token` on 6 bridge callbacks (`403` to Bearer); UI cookie + `X-CSRF-Token` + Same-Origin on mutations (incl. `POST /ui/sessions/steer`); cookie-only `401`-on-Bearer on `/ui/sessions/live/*`, `/ui/telemetry/*`, `/ui/pim`, `/ui/biofeedback` |
| Unified slash-command dispatch | **Real** | Zero `shell=True`; `/system upgrade|restart` stays `HIGH-RISK` approval-gated across every surface; `/steer` validates live steerable peers (`session:*` / `omp` `pid:*`) and audit-logs to `principal_gateway_events` |
| Hook parentage & error redaction | **Real** | ASCII-sanitized `MYPAI_PARENT_CALL_ID` / `LIFEOS_HOOK_NAME` (`<= 128` chars); `claude-shim` scrubs leaked `MYPAI_CALLER_TYPE=interactive-gui`; `PostToolUseFailure` truncates & redacts secrets |
| SSOT `config/pricing.yml` & `pricing-check.yaml` | **Real** | `yaml.safe_load`, bounded rates (`0 <= rate <= 1000`); monthly check never auto-overwrites `pricing.yml` — files a `non_private` Work Board `ideas` card on drift |
| Interactive `agy` `Stop`-hook telemetry | **Real** | `bin/agy-telemetry-hook` reads strictly numeric `PLANNER_RESPONSE` counters from local `transcript.jsonl` (zero prompt/content text); skips `AGY_EPHEMERAL=1` |
| Host `/system` preflight & upgrade | **Real** | `desktop-bridge.sock` mounted only in `mypai-gateway`; isolated `python3 -I` preflight; SHA-256 `preflight_digest` blocks TOCTOU; mandatory `HIGH-RISK` `cc_both` approval; `X-MyPAI-Peers-Role: admin` |
| `xdg_runtime: false`, `dbus: false`, `protect_proc: invisible` | **Real** | Enforced across all 4 manifests and verified in CI by `tests/unit/test_sandbox_confinement.py` |
| MCP recursion prevention | **Real** | `--only-mcp=local-tools` on `omp` workers; `AGY_EPHEMERAL=1` exits `1` in `peers`/`workflow`/`principal` MCPs |
| Loopback service tokens in interactive agent env | **Irrelevant** | `127.0.0.1`-only tokens required by local MCP subprocesses |
| Cloud agents editing DAG YAML (`dagu_change`) | **Convention** | Full `workflow-mcp` kept for supervised interactive Antigravity GUI; unattended cloud workers use `AGY_EPHEMERAL=1` |
| Cloud ↔ local `lifeos` collaboration via `peers-mcp` | **Convention** | Cloud cannot mount private files; delegates sanitized queries to `session:lifeos-ops` |

---

## 6. Component Map

| Area | Component | Canonical Guide |
| :--- | :--- | :--- |
| Daily Use | WebUI, Signal, TTY `principal-chat`, hotkeys, dictation, PIM, `(Bio)-Feedback` | [User Guide](user-guide.md) |
| Control Plane | `mypai-gateway` (`:22085`), `DecisionEngine`, `HitlBridge`, slash commands, steering, pricing, Work Board, API & SQL | [Gateway & Work Board](gateway-and-board.md) |
| Agent Interfaces | `local-tools`, `peers`, `principal`, `workflow` MCPs, `PEERS_ROLE` ladder, Tier A/B/C CLIs | [MCP Spine & Execution Tiers](mcp-and-tiers.md) |
| Local AI | `local-router` (`:21080`), Strata (`:20080`), iGPU (`:20081–:20083`), CPU voice (`:20090/:20095`) | [Local Inference](inference.md) |
| Runtime | `omp`, `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, LifeOS overlay | [Runtime & LifeOS](runtime-and-lifeos.md) |
| Isolation & Host | `sandbox-ctl` v2, 4 manifests, systemd layers, Dagu 7-queue / 23-DAG, ports, SSOT map | [Sandbox & Host Topology](sandbox-and-topology.md) |
| Verification | Live E2E battery (`Phases 0 → 20`), `local-pim doctor`, runbooks | [Operations](operations.md) |
