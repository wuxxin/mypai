# MyPAI Architecture

Authoritative overview of **MyPAI** — built for **developers and power-user enthusiasts** on bare-metal Arch Linux / Manjaro / CachyOS (x86_64, AMD RX 7900 XTX 24 GiB dGPU + Radeon iGPU, 117 GiB host RAM) who want to **co-develop directly on the same machine as the same Linux user while keeping the host, private personal data, and local/cloud agent harnesses cleanly isolated from each other**. Focused subsystem contracts live in [Gateway & Work Board](gateway-and-board.md), [Unified MCP & Execution Tiers](mcp-and-tiers.md), [Local Inference](inference.md), [Runtime & LifeOS](runtime-and-lifeos.md), [Sandbox & Topology](sandbox-and-topology.md), and [Naming & Contracts SSOT](naming-and-contracts.md).

---

## 1. Holistic Architectural Vision & Three Core USPs

MyPAI is architected as one cohesive platform around **three mutually reinforcing pillars** rather than a loose collection of scripts:

1. **Natural yet structured Principal ↔ Agent communication anywhere:** One continuous timeline and zero-LLM triage contract spanning the **`<30 ms` unified `mypai@mypai` GNOME Shell 51 extension & Console (`Super+Shift+<`, click-through `Bauchbinde` banners, MPRIS+)**, the **OKLCH 2D Spatial Console (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`, `Host | Presence & Config`)**, the **Zero-Wait Signal Companion (`:20888`)**, the **6-channel `AudioIntentRouter`**, 20 slash commands, and the single **`bin/mypai`** CLI.
2. **Local-first sovereignty by design:** Local dGPU/iGPU/CPU inference (`local-router` `:21080`), **sole Gateway PIM secret vault** (pure-Python IMAP/CalDAV/CardDAV with zero `PIM_*` secrets in Dagu or agent sandboxes), `0`-LLM BioFeedback (`body.jsonl`), settle-debounced/batched personal signal ingestion (`src/mypai/ingest/` + host-local `LOCAL_ADDITIONS.local.md`), and path-symmetric `sandbox-ctl` namespaces enforced cryptographically via **8 role-bound tokens** (`cloud_restricted` `admin-cloud`/`peer-cloud`/`limited`).
3. **Automated Judge & Principal Decision Automation:** Constrained-decoding `DecisionEngine` (`review-judge`, read-only `--no-tools` `policy-judge`, `workflow_human_gate`), Auto-Decision Work Board (`Verify Still Applicable` → `Verify-Before-Merge`, `Replan Fresh`/`Extend`, `WorkRedact`), unified RAM-only live visibility (`mypai-gateway` Roster entity + `GatewayLlmRunner` + Dagu live parity), and risk-tiered delegation preserving a hard Python floor on `high`-risk actions (`HIGH-RISK` TOCTOU approvals + transient privileged workers incl. `hotrun-omp-real-home`).

All agent control-plane traffic routes through **one role-gated `mypai` MCP (`bin/mypai-mcp`, 47 tools max)** into **`mypai-gateway` (`:22085`)**, which owns the persistent `daemon.sock` peer mesh, single-origin UI-cookie proxies (`/pulse/*`, `/dagu/*`), unified `/ui/preferences`, sole PIM vault, RAM-only `LiveCallRegistry`, Auto-Decision Work Board, and 2-year weekly rollups.

```mermaid
flowchart LR
    Agents["Harnesses & Workers<br/>(8 Role-Bound Tokens)"] --> MCP["bin/mypai-mcp<br/>(47 Tools Max)"]
    P["Principal Surfaces<br/>(WebUI · Console · Signal · Voice)"] <--> GW["mypai-gateway :22085<br/>(Sole PIM Vault · LiveCallRegistry)"]
    MCP --> GW
    GW --> Dagu["Dagu v2.32.1 :22080<br/>(27 DAGs · 0 PIM Secrets)"]
    GW --> Pulse["Pulse :31337<br/>(/pulse/* cookie-only)"]
    GW --> Router["local-router :21080<br/>(GPU/iGPU/CPU + xberg)"]
    GW --> Mesh["omp daemon.sock<br/>(Gateway-Owned Mesh)"]
    GW --> Bridge["mypai-desktop-bridge<br/>(Bauchbinde · MPRIS+ · Prefs)"]
```

---

## 2. Design Pillars

1. **Lean, user-owned `systemd --user` stack.** No Docker, no JVM, no UID remapping friction — all project files stay normal user-owned files for effortless human + agent co-editing while mount namespaces strictly hide real `$HOME`, tokens, and KeePassXC secrets. Named chat sessions wake on demand (`0 MiB` `omp` RAM in `standby`).
2. **Strict single-slot dGPU + rebalanced iGPU/CPU offload.** `local-router` (`:21080`) fronts dGPU `Strata v0.2.48` (`:20080`, `concurrency=1`, `python-llguidance 1.11.0-1`), while iGPU `Vulkan0` hosts `local-tiny` (`:20081`, `16k` overflow escalates to `chat` with `X-MyPAI-Fallback-From: tiny`) and `local-embedding` (`:20082`). `local-fim` (`:20083`) is disabled in Milestone 23 (`enabled: false`) to free iGPU headroom for audio benchmarks (`benchmarks/bench_audio_igpu.py`). CPU (`OMP_WAIT_POLICY=PASSIVE`) runs engine-agnostic `local-stt` (`:20090`) and `local-tts` (`:20095`).
3. **Four deny-by-default sandboxes + three host helpers + Wayland hot-reloadable `mypai@mypai` (`sandbox-ctl` v2).** `mypai.yml`, `signal.yml`, `syncthing.yml`, and `local-inference.yml` enforce `network: true` only, `xdg_runtime: false`, and `protect_proc: invisible`. Host `mypai-desktop-bridge` owns `GET/PATCH /v1/preferences`, `POST /v1/banner`, `GET /v1/media/players` (allowlisted `.desktop` launch), and `desktop/audio_capture.py`. `mypai@mypai` (`extension.js` + cache-busted `runtime.js`) is the sole SSOT for the 7 locked global hotkeys, click-through `BauchbindeOverlay` (paused in DND/calls/lock/fullscreen; regular files under `$HOME`, `256 KiB` cap), and `Main.messageTray` `phone_call_active` detector — retiring `shortcuts.py`, `hotkey_setup.py`, `dialog.py`, `bin/mypai-hotkey-setup`, `bin/mypai-ui-open`, and GSConnect telephony inference.
4. **Zero-polling event-driven gateway, RAM-only live visibility & OKLCH containment.** Steady-state polling loops are replaced by Dagu `handler_on` `mypai workflow wake` callbacks, PG `LISTEN`, `watchfiles` (strictly on instant drop roots), D-Bus signals, ASGI `http.disconnect`, and min-heap `loop.call_at` (see [Polling Exception Register](naming-and-contracts.md#polling-exception-register-zero-polling-policy)). **`GatewayLlmRunner`** routes every Gateway LLM call through one `RouterClient` wrapper, storing strictly numeric/metadata rows in Postgres while streaming scrubbed ephemeral traces in RAM (`LiveCallRegistry`) alongside throttled Dagu `omp-call`/`agy-call`/`llm-call` pushes (`POST /v1/telemetry/turns/{call_id}/live`) — surfaced under first-class **`mypai-gateway`** in `#/sessions`.
5. **Single role-gated `mypai` MCP + 8 cryptographically role-bound tokens.** `bin/mypai-mcp` calls `GET /v1/mcp/capabilities` using its single `MYPAI_GATEWAY_TOKEN`; Gateway enforces declarative `ROUTE_POLICIES` in `RoleBearerAuthMiddleware` (`cloud_restricted=True` on `admin-cloud`, `peer-cloud`, `limited`).
6. **Sole Gateway PIM vault & zero secrets in Dagu workers.** `mypai-gateway` embeds pure-Python `ImapBackend`, `CalDavBackend`, and `CardDavBackend` (`src/mypai/gateway/pim_backend.py`) owning `~/agent-private/pim/state/latest.json` and `pim_audit_log`/`pim_cache_state` with strictly reversible/read-only operations (zero SMTP send, zero `EXPUNGE`/delete). `PIM_*_PASSWORD` live **exclusively** on `mypai-gateway`; `mypai pim` is a thin Gateway client.
7. **Settle-debounced, anti-spam batched personal signal ingestion (`src/mypai/ingest/`).** Replaced `gateway/channels/syncthing.py` (`SyncthingInboxWatcher`) with a two-tier pipeline sharing `$LIFEOS_CWD/USER/STATE/signal-ingest-ledger.db` (`0600` WAL) and declarative `$LIFEOS_CWD/USER/CONFIG/storage.yml`: lightweight `InstantDropWatcher` (`watchfiles`) **strictly** on `~/device/*/audionotes` + `~/device/inbox`, and scheduled Dagu `personal-signal-ingest.yaml` (`mypai ingest scan`) for bulk/archive roots (`bibliothek_dirs`, `device_camera_globs`, `device_documents_globs`, `screenshots_dir`).
8. **Single source of truth & reconsolidated layout.** Shipped code lives under `src/{mypai,webui,gnome-extension,diff-renderer,omp-extensions,omp-lifeos-overlay}`, declarative configs under `config/`, benchmarks under `benchmarks/`, tests under `tests/{unit,contracts,pg,e2e,ts}/`, private-path guards in `src/mypai/privacy.py`, and CLI operations in **`bin/mypai`** (26 total binaries in `bin/`).

---

## 3. Eight Role-Bound Tokens & Secret Birth-to-Erasure Lifecycle

Every caller carries only its single role-scoped `MYPAI_GATEWAY_TOKEN` loaded from `role_auth.ROLE_TOKEN_ENV_VARS` SSOT; Gateway validates constant-time SHA-256 digests in `principal_role_tokens` (`019_phase23_m0.sql`) and enforces `ROUTE_POLICIES` centrally before handlers execute:

| Token Identity | `cloud_restricted` | `principal_verified` | Assigned To & Capabilities |
| :--- | :---: | :---: | :--- |
| `token:admin` | `false` | `false` | Local `local-lifeos` / host CLI — **47 tools** (incl. 11 local `pim_*`, `desktop_banner`, `gateway_system_*`) |
| `token:admin-cloud` | **`true`** | `false` | `antigravity-gui` — **36 tools** (0 `pim_*`; `403` on `/v1/pim/*`, `/v1/chat/*`, `/v1/voice-notes`, `/v1/biofeedback/{checkin,log}`, presence mutations, private sessions/attachments/plans/cards, `personal-*` DAGs, `hotrun-omp-real-home`) |
| `token:coordinator` | `false` | `false` | `session:principal-chat` — **45 tools** (all local tools except `/v1/system/*`) |
| `token:peer` | `false` | `false` | `session:lifeos-ops`, local workers — **38 tools** (incl. 11 local `pim_*`) |
| `token:peer-cloud` | **`true`** | `false` | `session:agy-ops` (`mypai-agy-ops.service`), `headless-agy`, cloud Dagu workers — **27 tools** (0 `pim_*`, same `cloud_restricted` middleware blocks) |
| `token:limited` | **`true`** | `false` | `AGY_EPHEMERAL=1`, `omp-call --ephemeral` — **9 tools** (`403` on `/v1/overview`, `/v1/workflows/*`) |
| `token:dagu-internal` | `false` | `false` | `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron` — **31 tools**, `/internal/board/*` Proof-of-Dispatch, wake routes, `POST /internal/privileged/run` |
| `token:desktop-bridge` | `false` | **`true`** | Host `mypai-desktop-bridge` & `mypai-console` ticket mint — **9 tools**, sole `principal_verified=True` Bearer identity |

### Two Secret Classes & Host-Brokered Privileged Ephemeral Workers

- **Class 1 — Routine Service Secrets:** Role-bound tokens, Gateway UI password, Dagu Basic Auth, and Gateway-only `PIM_*_PASSWORD` resolve on boot into `0600` RAM-only `%t/sandbox-ctl/<unit>.env`.
- **Class 2 — High-Privilege / Ad-Hoc Secrets (`sandbox-ctl run --secret`):** Pre-declared capability profiles in `src/mypai/privileged_profiles.py` (`git-push`, `gh-pr-merge`, `web-task`, **`hotrun-omp-real-home`**) require SHA-256 TOCTOU digest + **`HIGH-RISK` (`cc_both`) Principal approval**. `hotrun-omp-real-home` spawns a detached 100% local Strata `omp` session (`sandbox-ctl hotrun --all-access`) steerable via `daemon.sock` / `#/sessions` with `$HOME` path scrubbing (blocked for `cloud_restricted` tokens).

---

## 4. Path-Symmetric Privacy Firewall & Unified Storage/Ingest Flow

```mermaid
flowchart LR
    subgraph Host["Host: mypai-desktop-bridge"]
        B1["Bauchbinde + MPRIS+ + Prefs"]
    end
    Host <-->|"token:desktop-bridge"| GW["mypai-gateway (Sole PIM Vault)<br/>8-Token Auth · Ledger DB"]
    Local["Private Tier Sandboxes<br/>~/agent-private/{lifeos,pim,workboard}<br/>~/private · ~/public · ~/device"] -->|"mypai MCP"| GW
    GW -->|"Batched heavy jobs"| Dagu["Dagu cron/exec-local (0 PIM secrets)"]
    Cloud["Cloud Tier (admin-cloud / peer-cloud)<br/>~/agent-shared · ~/public:ro"] -.->|"403 Private / PIM"| GW
```

- **Path-symmetric Private Tier (`mypai.yml`):** `mypai-gateway`, `mypai-pulse`, `mypai-dagu-local`, `mypai-dagu-cron`, and `local-lifeos` share identical host ↔ sandbox paths: `~/agent-private/{lifeos,pim,workboard}`, `~/private`, `~/public`, `~/picture`, `~/document`, `~/download`, and `~/device`.
- **Zero-private Cloud/Shared Tier:** `mypai-agy-ops`, `mypai-dagu`, `antigravity-gui`, and `headless-agy` mount zero private roots (`~/agent-private` masked with `TemporaryFileSystem=...:ro` / `--tmpfs`) and receive read-only `~/public:public:ro`, `~/agent-shared`, and `/data/public/machine-learning:ro`.
- **Universal ingestion safety invariants (`src/mypai/ingest/`):**

  1. **Instant vs. batch split:** `InstantDropWatcher` watches only `~/device/*/audionotes` + `~/device/inbox`; bulk/archive roots run exclusively via scheduled Dagu `mypai ingest scan` (`personal-signal-ingest.yaml`).
  2. **Settle-down debounce:** Ignores `.syncthing.*.tmp`/`*.part`/`*.tmp` and requires stable `(st_mtime_ns, st_size)` for `>= settle_seconds` (`3–5s`).
  3. **Bounded anti-spam batching:** Coalesces burst arrivals into capped batches and emits concise digests instead of per-file notifications.
  4. **Safe initial baseline:** Defaults to `baseline_only` so legacy backlogs never trigger destructive deletes or notification storms.
- **Host-local learning split:** Nightly synthesis routes non-PII system fixes → `mypai` Work Board `ideas` (`work_redact.py`) and personal preferences → host-local `0600` `~/.omp/agent/LOCAL_ADDITIONS.local.md` (loaded only by interactive local `omp_call.py`, never in cloud/ephemeral/workflow runs).

---

## 5. Unified Live Visibility (`mypai-gateway` Roster & Dagu Live Parity)

```mermaid
flowchart LR
    GWCalls["Gateway Internal Calls<br/>(Judges · Audio · Memory · Ingest)"] --> Reg["LiveCallRegistry (RAM-Only)<br/>Ring Buffer + TTL + SSE"]
    DaguCLI["Dagu omp-call / agy-call / llm-call<br/>(throttled ~500ms ticks)"] -->|"POST /v1/telemetry/turns/{id}/live"| Reg
    Named["Named RPC Sessions<br/>(principal-chat · lifeos-ops · agy-ops)"] --> Reg
    Reg --> UI["#/sessions Unified Live View<br/>(mypai-gateway Roster + Dagu Parity)"]
```

- **Strictly numeric Postgres invariant:** `principal_turn_telemetry` (`root_session_class = 'gateway'` added in `019_phase23_m0.sql`) persists only numeric/metadata fields on start/finish/coarse heartbeat. Scrubbed ephemeral traces (`tools[]`, `thinking`, `text_preview`, `tokens`) live **exclusively in RAM** inside `LiveCallRegistry` (`_strip_ephemeral_trace_metadata()` applied recursively) and stream via SSE (`GET /ui/sessions/live/{gateway,call/{call_id}}`, abortable via `POST /ui/sessions/gateway/abort/{call_id}`).
- **Full Dagu parity:** `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` combines structured `active_calls[]`, linked `CL-*` Call-Trees, and `local-router` requests alongside scrubbed step stdout/stderr logs in one unified `SessionLivePane`.

---

## 6. Six-Channel `AudioIntentRouter` & Test-Guarded OKLCH Pyramid

All audio flows through one shared `DesktopAudioCaptureController` (`src/mypai/desktop/audio_capture.py`) and one 3-stage `VoiceNoteRouter` (`src/mypai/gateway/voice_notes.py`: 0-LLM fast-path → `GatewayLlmRunner` + `llguidance` multi-intent JSON → declarative `CHANNEL_POLICY`):

| Ch. | Channel Key & Trigger | Behavior & Side-Effect Policy | Status |
| :---: | :--- | :--- | :---: |
| **1** | `desktop_dictate` (`Ctrl+Alt+Space`) | Paste-only via `LocalMediaClient.dictate_audio()` (bypasses Gateway, zero side-effects) | Live |
| **2** | `desktop_voice_note` (`Super+Shift+E`) | Multi-intent (`biofeedback \| board \| wish \| note \| chat`) + `Bauchbinde` confirm + Console pop on `chat` | Live |
| **3** | `desktop_live_voice` (`Super+Shift+C`) | `ChatAudioDock` realtime voice (`WS /ui/voice/realtime`) | M24 Seam |
| **4** | `device_audionotes` (`~/device/*/audionotes`) | `quiet_ledger_only=True`: **structurally impossible** to emit per-item `Bauchbinde` or Signal spam | Live |
| **5** | `signal_voice_note` (Signal clip) | Pure biofeedback/scale → `body.jsonl` + `✅`; mixed prompt → side-effect + chat reply | Live |
| **6** | `passive_coach` (`Listen & Coach`) | 100% local in-memory `tiny` gate → subtle `Bauchbinde` cues only | M24 Seam |

The Console/WebUI OKLCH design system (`skills/ui-design-system/SKILL.md`: 4-tier OKLCH elevation + low-chroma `color-mix(in oklab, ...)` hairlines) is guarded by a **4-layer E2E pyramid (`make e2e`)**: Layer 1 `bun` + `happy-dom` (`make all` + CI), Layer 2 Playwright WebKit + `axe-core` (`make web-e2e` + CI), Layer 3 real GTK4+WebKitGTK 6.0 headless `weston` (`make console-e2e` + CI), and Layer 4 headless GNOME Shell 51 (`make gnome-e2e`, Arch host) sharing one in-process ASGI mock Gateway (`tests/e2e/webui/mock_gateway.py`).

---

## 7. Security Boundary Matrix

| Boundary | Kind | Enforcement Mechanism |
| :--- | :---: | :--- |
| Host files outside symmetric mount tiers | **Real** | `sandbox-ctl` bwrap/systemd mount namespaces |
| Private Tier (`~/agent-private/{lifeos,pim,workboard}`) vs. cloud harnesses | **Real** | Excluded from cloud manifests (`TemporaryFileSystem=...:ro` stub masking); `mypai-agy-ops` uses `token:peer-cloud` with zero private mounts |
| 8-Token cryptographic local-vs-cloud isolation | **Real** | `RoleBearerAuthMiddleware` `ROUTE_POLICIES` denies `cloud_restricted` tokens (`403`) on `/v1/pim/*`, `/v1/chat/*`, `/v1/voice-notes`, `/v1/biofeedback/{checkin,log}`, presence mutations, private sessions/attachments/plans/cards, `personal-*` DAGs, `hotrun-omp-real-home`, bulk peer inbox history, and private media roots; denies `token:limited` on `/v1/overview` & `/v1/workflows/*` |
| Gateway sole PIM vault | **Real** | `PIM_*_PASSWORD` stripped from `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos`, and `pim-sync-local.yaml`; strictly reversible/read-only IMAP/CalDAV/CardDAV (zero SMTP send, zero delete/EXPUNGE); backend errors scrubbed |
| Cookie-only proxies, brute-force backoff & CSRF | **Real** | `/pulse/*`, `/dagu/*` (with `Location` confinement), `/ui/sessions/live/*`, `/ui/telemetry/*`, `/ui/pim*`, `/ui/biofeedback` reject Bearer (`401`); `POST /ui/login` enforces `5` failures → `30s` `429` backoff; mutations require `X-CSRF-Token` + Same-Origin |
| Host hardening (`mpris_ctl`, `Bauchbinde`, `killpg`) | **Real** | `mpris_ctl.py` restricts auto-launch to explicit allowlisted `.desktop` IDs; `Bauchbinde` restricts source files to regular files under `$HOME` (`256 KiB` cap); `system_ops.py` & `media_client.py` clean up child groups via `os.killpg` |
| RAM-only live traces & telemetry | **Real** | `LiveCallRegistry` never writes traces to Postgres; recursive `_strip_ephemeral_trace_metadata()`; `agy-hook` reads strictly numeric counters |
| Shared private-path guard SSOT | **Real** | `src/mypai/privacy.py` blocks private paths and `mypai pim`/`mypai lifeos` in cloud workflow specs; `work_redact.py` redacts non-private Board cards |
| Privileged ephemeral workers (`run --secret`) | **Real** | `PRIVILEGED_PROFILES` + SHA-256 TOCTOU + `HIGH-RISK` approval → transient `mypai-priv-<uuid>.service` (`ProtectProc=invisible`, `PrivateTmp=yes`, valueless `--setenv=KEY`) |
| `LOCAL_ADDITIONS.local.md` isolation | **Real** | `0600` host-local file loaded exclusively in interactive local `omp_call.py` (never cloud/ephemeral/workflow) |

---

## 8. Component Map

| Area | Component | Canonical Guide |
| :--- | :--- | :--- |
| Daily Use | OKLCH 2D Spatial Console (`<logo> Chat · Board · PIM · Sessions · Host`, `F1–F5`), `mypai@mypai` (`Bauchbinde`, MPRIS+), Signal, 6-channel audio | [User Guide](user-guide.md) |
| Control Plane | `mypai-gateway` (`:22085`), `ROUTE_POLICIES`, sole PIM vault, `LiveCallRegistry`, `GatewayLlmRunner`, `/ui/preferences`, Work Board, `001`–`019` SQL | [Gateway & Work Board](gateway-and-board.md) |
| Agent Interfaces | Single `mypai` MCP (47 tools max), 8 role-bound tokens, single `bin/mypai` CLI, Tier A/B/C | [Unified MCP & Execution Tiers](mcp-and-tiers.md) |
| Local AI | `local-router` (`:21080`), `Strata v0.2.48` + `llguidance`, iGPU `tiny`/`embedding`, paused `local-fim`, `local-stt`/`local-tts`, `bench_audio_igpu.py` | [Local Inference](inference.md) |
| Runtime | `omp v19.9.1`, extensions, `LOCAL_ADDITIONS.local.md`, `TranscriptSource.ts` (incl. `MemoryReviewer.ts`), zero-polling LifeOS overlay | [Runtime & LifeOS](runtime-and-lifeos.md) |
| Isolation & Host | `sandbox-ctl` v2 (`hotrun-omp-real-home`), 4 manifests, symmetric mount tiers, 27 Dagu DAGs, ports, SSOT map | [Sandbox & Host Topology](sandbox-and-topology.md) |
| Verification | Cumulative live E2E (`Milestones 0 → 23`), 4-layer `make e2e`, PIM vault & ingest checks | [Operations](operations.md) |
