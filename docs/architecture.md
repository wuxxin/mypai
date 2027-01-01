# MyPAI Architecture

Authoritative overview of **MyPAI** — built for **developers and power-user enthusiasts** on bare-metal Arch Linux / Manjaro / CachyOS (x86_64, AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU, 117 GiB host RAM) who want to **co-develop directly on the same machine as the same Linux user while keeping the host, private personal data, and local/cloud agent harnesses cleanly isolated from each other**. Focused subsystem contracts live in [Gateway & Work Board](gateway-and-board.md), [Unified MCP & Execution Tiers](mcp-and-tiers.md), [Local Inference](inference.md), [Runtime & LifeOS](runtime-and-lifeos.md), and [Sandbox & Topology](sandbox-and-topology.md).

---

## 1. Evolving Architectural Vision & Integration Flow

MyPAI is designed around **three mutually reinforcing architectural pillars** rather than a loose collection of scripts:

1. **Natural yet structured Principal ↔ Agent communication anywhere:** One continuous timeline and zero-LLM triage contract spanning the **`<30 ms` unified `mypai@mypai` GNOME Shell 51 extension & Quake Console (`Super+Shift+<`)**, the **2D Spatial Console & Half/Full Svelte 5 WebUI (`:22085/ui`)**, the **Zero-Wait Signal Companion (`:20888`)**, 3-mode voice/dictation, and CLI/IDE harnesses.
2. **Local-first sovereignty with kernel-enforced boundaries:** Local dGPU/iGPU/CPU inference (`local-router` `:21080`), local read-only PIM & `0`-LLM BioFeedback (`body.jsonl`), zero-polling event-driven orchestration, and deny-by-default `sandbox-ctl` namespaces that keep `~/agent-private/lifeos` unmounted (and `:ro` tmpfs-masked against sibling stubs) in non-private and cloud sandboxes.
3. **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`review-judge` + strictly read-only `--no-tools` `policy-judge`), Auto-Decision Work Board (`Verify Still Applicable` → `Verify-Before-Merge`, `Replan Fresh`/`Extend`), and risk-tiered policy delegation that remove routine babysitting while enforcing a hard Python safety floor on `high`-risk actions (`HIGH-RISK` Principal approval + TOCTOU ephemeral privileged workers).

All agent control-plane traffic routes through **one role-gated `mypai` MCP (`bin/mypai-mcp`)** into **`mypai-gateway` (`:22085`)**, which owns the persistent `daemon.sock` peer mesh, single-origin UI-cookie proxies (`/pulse/*`, `/dagu/*`), zero-polling wake callbacks, Auto-Decision Work Board, `DecisionEngine`, Call-Tree/ROI telemetry, and 2-year weekly rollups.

This architecture aligns Milestones 22–24 across **6 cohesive seams** (Zero-Polling & Inline Cleanup, Call-Tree & Isolated `session:agy-ops`, Auto-Decision Work Board, Universal Personal Signal Ingest & Non-PII Split, 2D Spatial Console & `mypai@mypai`, and Zero-Wait Signal + `0`-LLM BioFeedback); see [Archived M22–24 Target Architecture](archive/milestone22-target-architecture.md).

```mermaid
flowchart LR
    Agents["Harnesses & Workers<br/>(Role-Bound Token)"] --> MCP["bin/mypai-mcp<br/>(Single Role-Gated MCP)"]
    P["Principal Surfaces<br/>(WebUI · Quake · Signal)"] <--> GW["mypai-gateway :22085"]
    MCP --> GW
    GW --> Dagu["Dagu v2.32.1 :22080<br/>(/dagu/* & 25 DAGs)"]
    GW --> Pulse["Pulse :31337<br/>(/pulse/* cookie-only)"]
    GW --> Router["local-router :21080<br/>(GPU/iGPU/CPU + xberg)"]
    GW --> Mesh["omp daemon.sock<br/>(Gateway-Owned Mesh)"]
    GW --> Bridge["mypai-desktop-bridge<br/>(MPRIS, Audio, Priv Exec)"]
```

---

## 2. Design Pillars

1. **Lean, user-owned `systemd --user` stack (`~170–220 MiB` control plane).** No Docker, no JVM, no UID remapping friction — all project files stay normal user-owned files for effortless human + agent co-editing while mount namespaces strictly hide real `$HOME`, tokens, and KeePassXC secrets. Named chat sessions wake on demand (`0 MiB` `omp` RAM in `standby`).
2. **Strict single-slot dGPU + iGPU/CPU offload.** `local-router` (`:21080`) fronts dGPU `Strata v0.2.48` (`:20080`, `concurrency=1`, `python-llguidance 1.11.0-1` constrained JSON decoding), while iGPU `Vulkan0` (`ROCR_VISIBLE_DEVICES=""`, `HIP_VISIBLE_DEVICES=""`, `ggml 1.3.0-1` / `llama-cpp 1.2.0-1`) hosts `local-tiny` (`:20081`), `local-embedding` (`:20082`), and `local-fim` (`:20083`, `f16` KV), and CPU (`OMP_WAIT_POLICY=PASSIVE`) runs `sherpa-onnx` STT (`:20090`) and `kokoro-onnx` TTS (`:20095`). Lightweight LifeOS hooks (`PromptProcessing.hook.ts`, `MicroIntegrity.hook.ts`) route to `tiny` so they never stall dGPU chat turns.
3. **Four deny-by-default sandboxes + three host helpers + Wayland hot-reloadable `mypai@mypai` (`sandbox-ctl` v2).** `mypai.yml`, `signal.yml`, `syncthing.yml`, and `local-inference.yml` enforce `network: true` only, `xdg_runtime: false` on daemons, and `protect_proc: invisible`. Only `mypai-desktop-bridge`, `mypai-dropdown`, and `mypai-dbus-secrets-proxy` run unsandboxed on the host. `mypai@mypai` splits a static `extension.js` bootstrap loader (one GType per Shell lifetime, `0%` steady-state CPU churn) from cache-busted `runtime.js` (`gnome-extensions disable/enable` reloads JS/CSS/schemas in `~50 ms` without logout or `Eval`), receives debounced event-driven non-PII `POST /v1/indicator` pushes, syncs 3-way Half/Full geometry (`Left | Middle | Right`), and replaces legacy SNI `tray.py`, `mypai-dropdown@mypai`, and `gnome-myinfo.service`.
4. **Zero-polling event-driven gateway, inline cleanup & spatial UI containment.** Steady-state polling loops are replaced by Dagu `handler_on` wake callbacks (`board-stage wake` + bounded 2-retry post-exit drain in `BoardDispatcher`), PG `LISTEN`, `watchfiles`, systemd & MPRIS D-Bus signals (dedicated-player priority over paused browsers), ASGI `http.disconnect`, and min-heap `loop.call_at` (see [Polling Exception Register](naming-and-contracts.md#polling-exception-register-zero-polling-policy)). Terminal transitions clean up worktrees/refs synchronously inline; boot orphan-summary reconciliation is single-owner (`PrincipalChatController.start()` with `tiny` `384`-token/`90 s` cap). In the WebUI, off-screen spatial rows stay `inert` inside `overflow-clip`, `Modal.svelte` portals fixed dialogs onto `document.body` (`{@attach portalToBody}`), and modal reset effects key on primitive IDs (`untrack`) so background SSE refreshes never steal focus or clear inputs.
5. **Single role-gated `mypai` MCP + 6 cryptographically role-bound tokens.** `bin/mypai-mcp` calls `GET /v1/mcp/capabilities` using the sandbox's single `MYPAI_GATEWAY_TOKEN`; Gateway derives caller role strictly via constant-time SHA-256 lookup (zero spoofable role headers) and caps ephemeral workers (`AGY_EPHEMERAL=1` / `omp-call --ephemeral`) to 9 minimal tools. `omp/agent/{principal-chat,config}.yml` configures `mcp.startupTimeoutMs: 5000` and `namespaceThreshold: 0` so Turn-1 MCP calls settle deterministically.
6. **Dagu `v2.32.1` owns time, strictly 2 persistent worker classes & live streaming workflow telemetry.** All cron and multi-step workflows run across 7 queues and 25 DAGs (`mypai-dagu` cloud coordinator vs. `mypai-dagu-local` / `mypai-dagu-cron` local private workers). Neither persistent worker class ever holds KeePassXC access or high-privilege secrets; privileged actions delegate dynamically to transient `mypai-priv-<uuid>.service` units. `DaguWorkflowTrigger.active_runs()` queries active status codes (`1/7/5`) directly, `TurnTelemetry` auto-synthesizes `dagu:<dag>:<run_id>` `session_id`s, `omp-call --workflow` streams live NDJSON token/tool progress (forwarding `x-mypai-call-id` to `local-router`), and `DecisionEngine` `policy-judge` (`--workflow --no-tools --tools read,grep,glob`, `60 s` SLA) + `board-stage` use process-group (`start_new_session=True` + `os.killpg`) timeout cleanup so GPU slots are never orphaned.
7. **Kernel-enforced privacy firewall & isolated `mypai-agy-ops` sandbox.** `~/agent-private/lifeos` (`USER`, `MEMORY`, `PIM`, `WORK`) is excluded from `general.mounts` and kernel-unmounted in cloud harnesses (`antigravity-gui`, `headless-agy`, `mypai-dagu`, `mypai-agy-ops`) and plain `omp`. Non-private sandboxes sharing `~/.local/sandbox/mypai` mask `~/agent-private` via `TemporaryFileSystem=...:ro` / `--tmpfs` so sibling private mountpoint stubs can never leak. `session:agy-ops` runs inside its dedicated non-private `mypai-agy-ops.service` unit (`token:peer`, pre-bound `0600` UDS `agy-ops.sock`) reached by Gateway via `RemoteSocketSession`.
8. **Single source of truth, seed-only host preferences & dual-mode packaging.** Every config, prompt, pricing table (`config/pricing.yml`), capability profile (`src/mypai/privileged_profiles.py`), manifest, icon (`assets/icons/`), and DAG has one canonical home in the repo. Live `~/.omp`, `~/.gemini`, `~/.local/`, and `~/.config/` files are derived copies — with explicit **seed-only** exceptions for host-mutable preferences (`gemini/config/config.json`, copied only when missing so upgrades preserve live Antigravity toggles/grants, and `~/.config/mypai/console-prefs.json` for autosaved Console prefs). Dev-repo mode (`LAUNCHER_INSTALL_SOURCE`) overrides AUR `/usr/share/mypai/*` cleanly.

---

## 3. Six Role-Bound Tokens & Secret Birth-to-Erasure Lifecycle

Shared bearer tokens and spoofable role headers are permanently eliminated. Every caller carries only its single role-scoped `MYPAI_GATEWAY_TOKEN`; Gateway validates it via constant-time lookup against SHA-256 digests in `principal_role_tokens` (`src/mypai/gateway/role_auth.py`), and `sanitize_child_gateway_env()` strips `MYPAI_TOKEN_*` from spawned child processes:

| Token Identity | Assigned To | `principal_verified` | Capabilities |
| :--- | :--- | :---: | :--- |
| `token:admin` | `antigravity-gui`, interactive `local-lifeos` / `omp` | `false` | Full 35-tool `mypai` MCP + `POST /v1/system/{upgrade,restart}` (always `HIGH-RISK` Principal-approved) |
| `token:coordinator` | `session:principal-chat` | `false` | 33 tools: manage peers, workflows, board, devices, media/MPRIS, privileged-run requests; zero `/v1/system/*` |
| `token:peer` | `session:lifeos-ops`, `session:agy-ops` (`mypai-agy-ops.service`), standard workers | `false` | 27 tools: inform/ask/approval, board, media, read-peers, non-admin DAG execute; cannot start/stop peers or request system ops |
| `token:limited` | `AGY_EPHEMERAL=1`, `omp-call --ephemeral` | `false` | 9 tools: minimal inform/ask/health/media only; zero workflow or peer mutations |
| `token:dagu-internal` | `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron` | `false` | `/internal/board/*` Proof-of-Dispatch callbacks and `POST /internal/privileged/run` |
| `token:desktop-bridge` | Host `mypai-desktop-bridge` & `mypai-dropdown` ticket mint | **`true`** | Sole Bearer identity with `principal_verified=true`: mints single-use `/v1/ui/tickets`, resolves approvals/asks, posts desktop/mobile presence, executes approved host ops |

### Two Secret Classes & Host-Brokered Privileged Ephemeral Workers

- **At rest (sole disk copy):** Encrypted inside host KeePassXC (`.kdbx`). Zero secrets live in git, Dagu YAML, Postgres, or `~/.local/sandbox/*`.
- **Class 1 — Routine Service Secrets:** Role-bound tokens, Gateway UI password, Dagu Basic Auth, and local-only `PIM_*_PASSWORD` resolve on boot into `0600` RAM-only `tmpfs` (`%t/sandbox-ctl/<unit>.env`), bind-mounted read-only into only the owning unit and erased on shutdown.
- **Class 2 — High-Privilege / Ad-Hoc Secrets (`sandbox-ctl run --secret`):** Write-scoped `GH_TOKEN`, SSH signing/push keys, or external write credentials **never** live in `%t/sandbox-ctl/*.env`, Gateway RAM, or persistent Dagu workers:

  1. Agent (`mypai` MCP `privileged_run`) or Dagu step (`token:dagu-internal`) calls `POST /{v1,internal}/privileged/run` naming a pre-declared capability profile from `src/mypai/privileged_profiles.py` (`git-push`, `gh-pr-merge`, `web-task`) plus arguments (never arbitrary `kpxc://` URIs).
  2. Gateway validates policy, runs preflight, computes a canonical SHA-256 TOCTOU digest of `{profile, args, secret_keys}`, and raises a **`HIGH-RISK` (`cc_both` Desktop + Signal) Principal approval**.
  3. On approval, Gateway sends proof + digest over `desktop-bridge.sock` to host `mypai-desktop-bridge`.
  4. `mypai-desktop-bridge` verifies the digest and runs `sandbox-ctl run --secret KEY=kpxc://...`, passing secrets strictly in memory via valueless `systemd-run --user --setenv=KEY` (`ProtectProc=invisible`, `PrivateTmp=yes`, `NoNewPrivileges=yes`, `ProtectSystem=strict`).
  5. Transient unit `mypai-priv-<uuid>.service` executes the single command and returns secret-scrubbed output.
  6. Upon exit, Linux destroys the transient cgroup, private `/tmp`, and environment memory pages immediately.

---

## 4. Local-vs-Cloud Privacy Firewall

```mermaid
flowchart LR
    PRIV["~/agent-private/lifeos (USER · MEMORY · PIM · WORK)"]
    LBOX["Local Private (gateway · pulse · dagu-local · dagu-cron · lifeos)"]
    SHRD["~/agent-shared · /data/download · ~/public"]
    CBOX["Cloud / Plain (antigravity · agy-call · dagu cloud · omp)"]
    GW["mypai-gateway (:22085)"]
    MCP["mypai MCP (session:lifeos-ops airlock)"]
    RTR["local-router (:21080)"]

    PRIV -. "kernel mount" .-> LBOX
    SHRD --> LBOX
    SHRD --> CBOX
    LBOX --> RTR
    LBOX <--> GW
    CBOX -. "delegated query only" .-> MCP
    MCP --> GW
```

- **Kernel mount isolation (Real boundary):** `private: [lifeos]` mounts **only** in `profiles.local-lifeos`, `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, and `mypai-dagu-cron`. `omp-call --cloud --lifeos` fails immediately at argument parsing.
- **Dagu coordinator vs. local workers (Real boundary):** `mypai-dagu` (`dagu start-all` + gRPC coordinator `127.0.0.1:50055`) has zero `lifeos` mount and nulls `LIFEOS_*` env vars while mounting `dbus-secrets.sock` for cloud `agy-call --workflow` steps. Local DAGs declare `worker_selector` (`lane: local, lifeos: "true"`) and dispatch over gRPC to `mypai-dagu-local` (`max-active-runs=1` GPU mutex) or `mypai-dagu-cron` (`max-active-runs=2`, `0`-LLM cron & `ship-serial`).
- **Cloud ↔ local collaboration (Convention + Real boundary):** Cloud agents collaborate with private LifeOS/PIM workflows strictly by messaging `session:lifeos-ops` via unified `mypai` MCP (`send_peer`), which runs locally with serialized single-caller isolation and auto-reset (`>32k` ctx or caller switch). Gateway enforces server-side fail-closed cloud privacy checks on `/v1/workflows/*` and runs `work_redact.py` on non-private Work Board writes.

---

## 5. Sandbox & Control-Plane Layering

```mermaid
flowchart TD
    HOST["Host Helpers (KeePassXC · desktop-bridge · dropdown · dbus-secrets)"]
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

### Multi-Trust-Zone Audio Matrix

| Zone & Mode | Trigger / Input | Processing & Routing | Status |
| :--- | :--- | :--- | :---: |
| **1. Mobile Async (Signal)** | Signal voice note | CPU `sherpa-onnx` STT (`:20090`) → free-text chat, swipe-reply discussion & deny/revision notes | Live |
| **2. Desktop Async (Paste)** | `Ctrl+Alt+Space` | PipeWire + MPRIS mute → `sherpa-onnx` STT → iGPU `tiny` cleanup → Wayland `Ctrl+V` paste | Live |
| **3. Desktop Async (Voice Note)** | `Super+Shift+E` | PipeWire + MPRIS mute → `VoiceNoteRouter` (`board \| wish \| note \| chat`, auto-pops Quake on `chat`) | Live |
| **4. Desktop Realtime Sync** | `Super+Shift+C` / `Alt+E` | Inline `ChatAudioDock` (`WS /ui/voice/realtime` ↔ `:21080/v1/realtime`, Silero VAD + barge-in) | Live (Full talk profiles in M24) |
| **5. Mobile Flash / Passive Coach** | Watch/phone → Syncthing; `Listen & Coach` | 100% local `VoiceNoteRouter` & Indigo-LED passive coaching | Planned (Milestones 23–24) |

For full manifest schemas, systemd unit splits, Dagu queue topology, and the Installed-Files SSOT map, see [Sandbox & Host Topology](sandbox-and-topology.md).

---

## 6. Security Boundary Matrix

Every boundary is classified as **Real** (kernel- or auth-enforced), **Convention** (policy/prompt), or **Irrelevant** (accepted low risk on `127.0.0.1`):

| Boundary | Kind | Enforcement Mechanism |
| :--- | :---: | :--- |
| Host files outside `~/agent-shared`, `/data/download`, `~/public` | **Real** | `sandbox-ctl` bwrap/systemd mount namespaces |
| `~/agent-private/lifeos` vs. cloud harnesses & plain `omp` | **Real** | Excluded from `general.mounts`; mounted only in `local-lifeos`, `gateway`, `pulse`, `dagu-local`, `dagu-cron`; non-private sandboxes sharing `~/.local/sandbox/mypai` mask `~/agent-private` via `TemporaryFileSystem=...:ro` / `--tmpfs`; `session:agy-ops` isolated inside non-private `mypai-agy-ops.service` (`0600` UDS `agy-ops.sock`, `token:peer`) |
| `~/agent-private/lifeos` vs. Dagu cloud steps | **Real** | `mypai-dagu` has no `lifeos` mount and nulls `LIFEOS_*`; local workers have no `dbus-secrets-proxy`; `DAGU_AUTH_BASIC_*` stripped from agent sandboxes; server-side cloud privacy guard blocks all 21 `lifeos=true`/local-queue DAGs for cloud callers (CI-gated across all 25 DAGs) |
| Read-only `DecisionEngine` `policy-judge` | **Real** | Fail-closed `_assert_read_only_tool_agent_command()` requires both `--no-tools` (disabling MCP, extensions, and hooks in `omp`) and `--tools read,grep,glob`; process-group `start_new_session=True` + `os.killpg` guarantees zero orphaned GPU children on timeout |
| KeePassXC & Class 2 high-privilege secrets | **Real** | Class 1 in RAM-only `%t/sandbox-ctl/*.env`; Class 2 never on disk or persistent workers — injected via `sandbox-ctl run --secret` valueless `--setenv=KEY` into transient `mypai-priv-<uuid>.service` behind SHA-256 TOCTOU + `HIGH-RISK` approval |
| 6 Role-Bound Gateway Tokens & cookie-only UI/proxies | **Real** | `127.0.0.1` bind; `RoleBearerAuthMiddleware` SHA-256 lookup (`token:{admin,coordinator,peer,limited,dagu-internal,desktop-bridge}`); `principal_verified=true` solely on `token:desktop-bridge`; UI cookie + `X-CSRF-Token` + Same-Origin on mutations; cookie-only `401`-on-Bearer on `/pulse/*`, `/dagu/*`, `/ui/sessions/live/*`, `/ui/telemetry/*`, `/ui/pim`, `/ui/biofeedback`; `POST /v1/biofeedback/log` returns strictly non-PII `summary` (full `snapshot` is cookie-only on `POST /ui/biofeedback/log`) |
| Quake Console WebView & unified `mypai@mypai` GNOME Shell 51 extension | **Real** | `mypai-dropdown` uses ephemeral `WebKit.NetworkSession` + single-use `/v1/ui/tickets` (zero Bearer in DOM, loopback-only nav & mic grant, external links intercepted via `WebKit::create`/`decide-policy` with ticket mint + Console auto-hide, `0600` `console-prefs.json` `DOCUMENT_START` injection of 4 non-PII UI keys only); `mypai@mypai` (`extension.js` + cache-busted `runtime.js`) receives strictly non-PII LED/tok/s/count/RAM/GPU numeric D-Bus state, and its `Main.messageTray` GSConnect call detector checks only app ID + `muteCall` boolean (zero caller names, numbers, or message text) |
| Unified slash commands & session steering | **Real** | Zero `shell=True`; `/system upgrade\|restart` stays `HIGH-RISK` approval-gated; `POST /ui/sessions/steer` & `/abort` enforce server-computed `steerable` targets and audit-log to `principal_gateway_events` |
| Work Board write redaction & hook parentage | **Real** | `work_redact.py` strips PII/secrets/private paths on non-private/hybrid cards; ASCII-sanitized `MYPAI_PARENT_CALL_ID` (`<= 128` chars); `PostToolUseFailure` truncates & redacts secrets |
| SSOT `config/pricing.yml` & `pricing-check.yaml` | **Real** | `yaml.safe_load`, bounded rates (`0 <= rate <= 1000`), SSRF-guarded HTTPS fetches; monthly check never auto-overwrites `pricing.yml` |
| Interactive `agy` `agy-hook` telemetry | **Real** | `bin/agy-hook` reads strictly numeric `PLANNER_RESPONSE` counters from local `transcript.jsonl` across both `~/.gemini/antigravity` (GUI) and `~/.gemini/antigravity-cli` (CLI) with zero prompt text; skips `AGY_EPHEMERAL=1`; turn-complete informs silent by default (`DEFAULT_LONG_TURN_SECONDS = 0.0`) |
| `xdg_runtime: false`, `dbus: false`, `protect_proc: invisible` | **Real** | Enforced across all 4 manifests and verified in CI by `tests/unit/test_sandbox_confinement.py` (`mypai-gateway` keeps `audio: false` & `dbus: false` via `desktop-bridge.sock`) |
| MCP role gating & recursion prevention | **Real** | Single `bin/mypai-mcp` derives surface strictly from Gateway `GET /v1/mcp/capabilities`; `--only-mcp=mypai` + `token:limited` / `AGY_EPHEMERAL=1` restricts ephemeral workers to 9 safe tools |
| Loopback service tokens in interactive agent env | **Irrelevant** | Single role-scoped `MYPAI_GATEWAY_TOKEN` on `127.0.0.1` required by `bin/mypai-mcp` |
| Cloud agents editing DAG YAML (`dagu_change`) | **Convention** | Server-side fail-closed cloud privacy guard blocks `lifeos=true` / private paths; unattended cloud workers run `token:limited` / `AGY_EPHEMERAL=1` |
| Cloud ↔ local `lifeos` collaboration via `session:lifeos-ops` | **Convention** | Cloud cannot mount private files; delegates sanitized queries to `session:lifeos-ops` with caller-switch auto-reset |

---

## 7. Component Map

| Area | Component | Canonical Guide |
| :--- | :--- | :--- |
| Daily Use | 2D Spatial Console & Half/Full WebUI, unified `mypai@mypai` GNOME 51 extension (`Super+Shift+<`), Zero-Wait Signal Companion, 7-key QWERTZ map, voice, PIM & `0`-LLM BioFeedback | [User Guide](user-guide.md) |
| Control Plane | `mypai-gateway` (`:22085`), `RoleBearerAuthMiddleware`, `/pulse/*` & `/dagu/*` proxies, zero-polling wake routes, Auto-Decision Work Board, recursive Call-Tree & ROI telemetry, `0`-LLM BioFeedback (`body.jsonl`), `001`–`018` SQL | [Gateway & Work Board](gateway-and-board.md) |
| Agent Interfaces | Single role-gated `mypai` MCP (`bin/mypai-mcp`), 6 role-bound tokens, Tier A/B/C CLIs | [Unified MCP & Execution Tiers](mcp-and-tiers.md) |
| Local AI | `local-router` (`:21080`), `Strata v0.2.48` + `python-llguidance 1.11.0` (`:20080`), iGPU (`:20081–:20083`), CPU voice (`:20090/:20095`), zero-polling D-Bus/ASGI watcher, SQLite retention | [Local Inference](inference.md) |
| Runtime | `omp v19.9.1`, `OmpHooksBridge.ts`, `SkillCatalogExtension.ts`, `PrincipalIoExtension.ts`, `TranscriptSource.ts` (incl. `MemoryReviewer.ts`), zero-polling LifeOS overlay | [Runtime & LifeOS](runtime-and-lifeos.md) |
| Isolation & Host | `sandbox-ctl` v2 (`run --secret`), 4 manifests, systemd layers (incl. `mypai-agy-ops.service`), `mypai@mypai`, Dagu `v2.32.1` 7-queue / 25-DAG, ports, SSOT map | [Sandbox & Host Topology](sandbox-and-topology.md) |
| Verification | Live E2E battery (`Milestones 0 → 22`), `local-pim doctor`, runbooks | [Operations](operations.md) |
