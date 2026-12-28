# Target Architecture & Phase 21/22 Roadmap

> **Status:** Locked via Target Architecture Reorientation `/grill-me` (baseline `7c6e194` on `main`, 2026-12-27). Complements the locked [Phase 21 (Part 1): Unified Chat & Signal Spec](milestone21-unified-chat-spec.md) (`docs/images/phase21/01..14*.png`) and [Phase 21 (Part 2): Whole-WebUI 50/50 Spec](milestone21-webui-spec.md) (`docs/images/phase21-webui/01..10*.png`).

---

## 1. Core Technology Upgrade Sweep (Phase 21 `Wave 0 / M0`)

All core dependencies upgrade together in a dedicated `Wave 0` sweep before Phase 21 features build on top (following [Core-Technology Update Flow](../sandbox-and-topology.md#7-core-technology-update-feature-integration-flow)):

| Technology | Baseline (`7c6e194`) | Target Pin | Key Unlocks | Breaking Changes & Mandatory Gates |
| :--- | :--- | :--- | :--- | :--- |
| **`oh-my-pi` (`omp`)** | `19.8.6` (`aa4def4`) | **`v19.8.15`** | Cache-preserving `/reload keep` & MCP tool updates; `sideTurnCache` & `handoff-session: live`; subagent `wait` deadlock detection + 10m idle timeout; Agent Hub scaling; `ctx.getApprovalMode()` | `set_host_tools` rejects `mcp__` prefix; default `steeringTarget` flipped to `aside` (audit `omp/agent/config.yml`); eval `hasError` -> `isError`; regenerate 6 AUR `PKGBUILD` patches |
| **Dagu** | `2.31.1` (`e9611b9`) | **`v2.32.1`** *(strictly hold before `v3.0`)* | MCP step hold/release & status override; per-caller MCP session isolation; live child-run decisions while parent runs; `human.task` artifact previews; named sandboxes; `dagu_sync` | **`main` carries breaking `v3.0` namespace rewrite** — pin strictly to `v2.32.1`; update stale `submodules/aur-packages/dagu/PKGBUILD` (`2.29.2` -> `2.32.1`); stricter `fail_on.output` & symlink validation |
| **Strata** | `0.2.36.1` (`69332f6`) | **`v0.2.44`** | RDNA3 TTM host KV cap deduction; Linux HIP VMM remap/fault fix; non-fatal elastic KV OOM; persistent SSD spill across restarts; solo `STOP` session restore; serve watchdog beat during slow spill I/O | `engine/src/program/generate.cpp` diverged heavily — cleanly regenerate `strata-clear-cache.patch` (`CLEAR_CACHE` for `bin/strata-sleep-hook` S3 `SIGUSR1` reclaim) & `strata-version-commit.patch` |
| **`signal-cli` / `libsignal`** | `0.14.11` / `0.108.8` | **`master` / `0.109.2`** *(hold before `0.110.0` PQ break)* | Duration-less `sendPinMessage`, shared libsignal network across linked accounts, clean `jsonRpc` stdin close, plus existing `sendReceipt`/`sendReaction`/`edit`/`remoteDelete`/WebRTC call RPCs | Strict JNI ABI coupling: `signal-cli master` (`signal-service 2.15.3_unofficial_159`) pins `libsignal-client 0.109.2` (`0.110.0` moves `ProvisioningPublicKey` to `provisioning.v1`/`v2`, breaking Java compile until `signal-service 160`); always build & install `libsignal-client 0.109.2` before `signal-cli` |
| **WebUI (`web/`)** | `svelte 5.63.0`, `tw 4.3.5`, `vite 6.4.6` | **`vite 8.4.6`** *(Rolldown)* + `vite-plugin-svelte 7` | Rust Rolldown bundler matching `oh-my-pi`; bump `web/package.json` semver floors to match `web/bun.lock` (`svelte@5.63.0`, `tailwindcss@4.3.5`) | Two-major Vite/plugin upgrade: verify `vite.config.ts` and `make web-check && make web-test && make web-build` |
| **LifeOS / Pulse** | `v10.0.311.1` | **`v10.0.311.1`** *(latest)* | Zero drift (`overlay_drift=0`, `stale_overlay=0`); adopt `StartupContext.ts` budget checks & `[prompt_processing] followup_model = "off"` | Register host-owned `LIFEOS/skills/BioFeedback/SKILL.md` in `src/omp-lifeos-overlay/` manifest before next upstream rebase |

---

## 2. Gateway-Unified Control Plane & Single Role-Gated `mypai` MCP

Consolidate all agent control-plane traffic through **`mypai-gateway` (`:22085`)** and collapse the 4-server MCP spine (`principal`, `peers`, `workflow`, `local-tools`) into **one unified role-gated `mypai` MCP (`bin/mypai-mcp`)**:

```mermaid
flowchart LR
    Agents["Harnesses & Workers<br/>(Role-Bound Token)"] --> MCP["bin/mypai-mcp<br/>(Single Role-Gated MCP)"]
    UI["WebUI & Quake<br/>(UI Cookie + CSRF)"] --> GW["mypai-gateway :22085"]
    MCP --> GW
    GW --> Dagu["Dagu :22080<br/>(/dagu/ & MCP)"]
    GW --> Pulse["Pulse :31337<br/>(/pulse/* cookie-only)"]
    GW --> Router["local-router :21080<br/>(/v1/media/* + xberg)"]
    GW --> Mesh["omp daemon.sock<br/>(Gateway-Owned Mesh)"]
    GW --> Bridge["mypai-desktop-bridge<br/>(MPRIS, Audio, Priv Exec)"]
```

### Locked Control-Plane Contracts

- **Single Role-Gated `mypai` MCP (`bin/mypai-mcp`):**
  - Replaces `bin/principal-mcp`, `bin/peers-mcp`, `bin/workflow-mcp`, and `bin/local-tools-mcp` across both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`.
  - Authenticates strictly to `mypai-gateway` using the sandbox's Role-Bound Gateway Token (Section 3); Gateway computes and filters the caller's advertised MCP tool surface server-side by token role and harness flags (`AGY_EPHEMERAL=1` strips workflow tools; non-`admin` strips `gateway_system_*`; `limited` exposes minimal inform/ask/media only).
- **Gateway-Owned `daemon.sock` Mesh:**
  - `mypai-gateway` owns the single persistent `OmpMeshClient` connection to `daemon.sock`, eliminating per-agent bridge connections and giving `#/sessions` and MCP `list_peers` / `send_peer` one unified SSOT.
- **Single-Origin Pulse Proxy (`/pulse/*`):**
  - `mypai-gateway` reverse-proxies Pulse (`:31337`) under `:22085/pulse/*` strictly behind UI cookie auth (`401` on Bearer / cloud sandboxes), injecting `X-Pulse-Token` server-side, forcing `Host: 127.0.0.1:31337`, stripping `X-Forwarded-For`, disabling SSE/WS buffering (`idleTimeout: 120s`), and patching/rewriting Next.js `basePath: "/pulse"` asset paths so browsers never require a second origin or auth cookie.
- **Gateway-Fronted Dagu (`/dagu/` + `/v1/workflows/*`):**
  - Remove `DAGU_AUTH_BASIC_*` and direct `:22080` access from all agent sandboxes (`antigravity-gui`, `headless-agy`, `local-lifeos`). Agents reach Dagu strictly through `mypai` MCP -> Gateway (enforcing token role + fail-closed cloud privacy guard in one place).
  - Principal retains a loopback debug backhatch via UI cookie at `:22085/dagu/` and host CLI.
- **Gateway-Mediated `local-tools`, Desktop Sound & MPRIS Control:**
  - Move `local-tools` (`stt`, `tts`, `embedding`, `image`, `xberg` extraction) behind Gateway `/v1/media/*`.
  - Add desktop sound playback and MPRIS player control (play/pause/next/status + music library rescan) to `mypai` MCP, routed from `mypai-gateway` over `desktop-bridge.sock` to host `mypai-desktop-bridge` so `mypai-gateway` preserves strict `audio: false` and `dbus: false` confinement.

---

## 3. Pillar 3 Security Architecture: Role-Bound Tokens & Privileged Ephemeral Workers

### 3.1 Six Cryptographically Role-Bound Gateway Tokens

Delete shared `PRINCIPAL_GATEWAY_TOKEN`, delete ad-hoc `callback.token`, and **permanently delete Gateway trust in the spoofable `X-MyPAI-Peers-Role` header**. Every caller authenticates with a KeePassXC-backed role-bound token; Gateway derives `(caller_role, principal_verified)` strictly from constant-time token lookup:

| Token Identity | Assigned To | `principal_verified` | Capabilities |
| :--- | :--- | :---: | :--- |
| `token:admin` | `antigravity-gui`, admin `local-lifeos` | `false` | Full role-allowed `mypai` MCP + `POST /v1/system/{upgrade,restart}` (always `HIGH-RISK` Principal-approved) |
| `token:coordinator` | `session:principal-chat` | `false` | Manage peers, workflows, board, devices, media/MPRIS; no `/v1/system/*` |
| `token:peer` | `session:lifeos-ops`, `session:agy-ops`, standard workers | `false` | Inform/ask/approval, board, media, read-peers; cannot start/stop peers or request system ops |
| `token:limited` | `AGY_EPHEMERAL=1`, `omp-call --ephemeral` | `false` | Minimal inform/ask/media only; zero workflow or peer mutations |
| `token:dagu-internal` | `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron` | `false` | `/internal/*` Work Board/HITL callbacks and structured `POST /internal/privileged/run` requests |
| `token:desktop-bridge` | Host `mypai-desktop-bridge` only | **`true`** | Sole Bearer identity with `principal_verified=true`: mints single-use `/v1/ui/tickets` for `mypai-dropdown`, resolves approvals/asks, posts desktop/mobile presence, executes approved host ops |

### 3.2 Secret Birth-to-Erasure Lifecycle & Strictly 2 Persistent Dagu Worker Classes

- **At rest (sole disk copy):** Encrypted inside host KeePassXC (`.kdbx`). Zero secrets live in git, Dagu YAML, Postgres, or `~/.local/sandbox/*`.
- **Class 1 — Routine Service Secrets** (role-bound tokens, Gateway/Dagu Basic Auth, local-only `PIM_*_PASSWORD`): resolved on boot into `0600` RAM-only `tmpfs` (`%t/sandbox-ctl/<unit>.env`), bind-mounted read-only into only the owning unit, and erased automatically on host shutdown/reboot.
- **Class 2 — High-Privilege / Ad-Hoc Secrets** (write-scoped `GH_TOKEN`, SSH agent for `git push`, external write API keys, authenticated web-automation creds): **never** placed in `%t/sandbox-ctl/*.env`, `mypai-gateway` RAM, persistent Dagu workers, or any persistent agent sandbox.

**6-Step Privileged Ephemeral Execution Lifecycle (reusing `/v1/system/upgrade`'s TOCTOU pattern):**

1. Agent (`mypai` MCP) or Dagu step (`token:dagu-internal`) calls `POST /{v1,internal}/privileged/run` naming a **pre-declared capability profile** (e.g., `git-push`, `gh-pr-merge`, `web-task`) plus target arguments (callers never specify arbitrary `kpxc://` URIs).
2. Gateway validates policy, runs preflight, computes a SHA-256 TOCTOU digest of `{profile, args, secret_keys}`, and raises a **`HIGH-RISK` (`cc_both` Desktop + Signal) Principal approval**.
3. Upon approval, Gateway sends the approval proof + digest over `desktop-bridge.sock` to host `mypai-desktop-bridge` (the sole host KeePassXC broker).
4. `mypai-desktop-bridge` verifies the digest and invokes `sandbox-ctl run --secret KEY=kpxc://...`, resolving secrets **strictly in memory** via valueless `systemd-run --setenv=KEY` (never on argv, never on disk, hidden via `ProtectProc=invisible`).
5. A brand-new transient systemd unit (`mypai-priv-<uuid>.service`, isolated tmpfs, `NoNewPrivileges=yes`, minimal task-only mounts) executes the single command and returns secret-scrubbed stdout/stderr.
6. **Instant erasure:** Upon exit, Linux destroys the transient process, cgroup, private `/tmp`, and environment memory pages with zero residue.

**Why strictly 2 persistent Dagu worker classes (never 4):** Neither persistent class (`local` `lifeos`-mounted vs. `cloud` non-`lifeos`) ever holds KeePassXC access or high-privilege secrets. Both remain equally clean normal workers; privileged steps from either class delegate dynamically to the 0-daemon ephemeral runner (`mypai-priv-<uuid>.service`).

---

## 4. Formal Session Lifecycle, Stall Watchdog, Named-Session Roster & Weekly Rollups

### 4.1 Formal Session State Machine & Two-Stage Stall Watchdog

- **Named persistent sessions** (`principal-chat`, `lifeos-ops`, `agy-ops`, `lifeos.talk`, `agy.talk`): `standby` (process off) <-> `idle` (warm, with auto-standby timer) <-> `waiting` (approval/ask) <-> `running` (active turn).
- **Terminal / RPC / Workflow sessions:** `running`, `waiting`, `idle`, `aborted`, `finished`.
- **Stall distinction:** Named sessions auto-standby from `idle`, and interactive user terminals may sit `idle` unattended — whereas **`idle` on an RPC or workflow session (or a turn stuck without progress past its configurable turn timeout)** is an abnormal unfinished state.
- **Two-Stage Stall Watchdog:**
  1. **Stage 1 (Zero-LLM deterministic probe):** Checks PID liveness, orphaned `AP-`/`AK-` waits, and recent tool/stream activity.
  2. **Stage 2 (Principal Escalation):** If genuinely stalled, emits a Principal `IN-` attention alert with 1-click `[Live View] [Steer] [Abort]` actions (auto-aborting only at a configurable upper hard safety ceiling, unifying turn timeouts cleanly across both `PrincipalChatController` and `ManagedAgentSession`).
- **Session List 50/50 & Fullscreen Live View (`#/sessions`):** Every live-view-capable session (`session:*` RPC, Dagu run, future streamable peers) supports entering a **50/50 half-screen live inspector or fullscreen read-only view**, with an **optional Steer bar** surfaced inline whenever steering is permitted for that target (strictly cookie + `X-CSRF-Token` + Same-Origin gated).

### 4.2 Named-Session Roster & Role Boundaries

| Session | Profile / Lane | Role Token | Lifecycle & Context Hygiene | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `session:principal-chat` | Local `lifeos` | `coordinator` | `on_demand`, `unload_on_idle: 3600s` | Strictly human Unified Chat & Signal conversation stream |
| `session:lifeos-ops` | Local `lifeos` | `peer` | `on_demand`, `unload_on_idle: 1800s`, serialized single-active-caller, **auto-reset between unrelated callers or `>32k` ctx** | Turn-time accelerator for delegated private LifeOS/PIM audits, maintenance, and `VoiceNoteRouter` background notes |
| `session:agy-ops` | Cloud `headless-agy` *(zero `lifeos` mount)* | `peer` | `on_demand`, `unload_on_idle: 1800s`, serialized single-active-caller, **auto-reset between unrelated callers** | Fast warm cloud runner eliminating cold `agy-call` startup; also backs optional `agy.talk` |
| `session:lifeos.talk` *(Phase 22)* | Local `lifeos` | `coordinator` | `on_demand`, slim voice prompt, `reasoning: off/low`, tight ctx | Primary 100% local tool-capable realtime talk session persisting into Unified Chat |
| `session:agy.talk` *(Phase 22)* | Cloud `headless-agy` *(non-private)* | `peer` | `on_demand`, backed by `agy-ops` | Optional switchable cloud non-private realtime talk profile |

### 4.3 Long-Horizon Weekly Rollup Statistics (`mypai-gateway` & `local-router`)

- Preserve existing fine-grained daily retention (`30d` in `principal_turn_telemetry` and `local-router` request tables).
- Persist compact **ISO-week (`Monday–Sunday`, `Europe/Berlin`) weekly rollup snapshots** retained up to **2 years (104 weeks)** inside both:
  - **`mypai-gateway`:** Weekly totals & breakdowns by lane, harness, model, and agent (turns, tokens, `cost_usd`, `api_equiv_usd`, timeouts/errors, attention/board/signal counts).
  - **`local-router`:** Weekly totals & breakdowns by service/backend/model/client (calls, prompt/cached/completion tokens, cache-hit %, median/p95 `tok/s` & duration, error counts by HTTP status).
- Surfaced via cookie-only `#/sessions` week-over-week comparison charts (designed in the Dedicated GUI session).

---

## 5. Pulse & LifeOS Reconciliation (Pillar 5, Audited via `session:lifeos-ops`)

- **Pulse (`:31337`) behind Gateway (`/pulse/*`):** Keep Pulse's ~60 unique `/api/*` judgment/state modules (`telos`, `assay`, `hillclimb`, `errata`, `upgrades`, `socrates`, `vera`, `replay`, `ledger`, `hypotheses`, `gauntlet`, `vigil`, `ask`) and `/hooks/{skill,agent}-guard`. Deduplicate Pulse's overlapping board/sessions/telemetry UI views, `/notify*`, `/voice/*`, and `/auth/login`; drop retired `/api/siri/*`, `/api/voicellm/live/*`, and macOS `VoiceReceiver`.
- **Work Board Reconciliation (`keep_mypai_only` + 2 narrow adoptions):**
  - LifeOS's built-in Work Board is GitHub-Issues-based (`gh` polling, unconfigured here). **MyPAI Work Board (`WK-*`) remains sole SSOT.**
  - Adopt two narrow LifeOS helpers into MyPAI: **`OpenLoops.ts`** (Gateway attention/briefing signal) and **`WorkRedact.ts`** (board write-boundary PII filter). Retire LifeOS's GitHub-Issues board/dispatcher and Pulse `/api/work`.
- **LifeOS HillClimbing Integration (`Tools/HillClimb.ts` + `ASSAY/`):**
  - Keep HillClimbing strictly local; expose one bounded Dagu DAG **`hillclimb-local`** (`exec-local`, `lifeos=true`) executing `survey -> start --budget N -> exp/measure -> plateau -> close` and submitting winning held diffs as Gateway `AP-` approvals.
  - Keep standard `WK-*` stages free of Assay coupling, while adopting HillClimbing's **measured-keep + explicit `STOP_REASONS` (`plateau|target|budget|abort|reviewed`)** discipline into `verify-*` stages.
- **Unified 3-Format Session Readers & `bin/claude-shim` Retirement:**
  - Host baseline is `492` `omp` sessions vs. `1` Claude session (with `460` Claude-shaped mirrors). Introduce one **`TranscriptSource` adapter** (`omp` native first, `claude`/`agy` fallback) across LifeOS/Pulse (`SessionHarvester`, `LearningPatternSynthesis`, `VelocityAgents`), keeping mirrors strictly as hook fallback.
  - Replace `TOOLS/Inference.ts`'s `claude` CLI spawning (19 importers + 4 surviving callers) with a slim `Inference.ts` overlay calling `local-router :21080/v1/chat/completions` directly (preserving single-slot admission, role aliasing, and `haiku -> local-tiny` offload), decoupling LifeOS cleanly so `bin/claude-shim` can be retired (or isolated strictly for external compatibility).
  - Register host-owned `LIFEOS/skills/BioFeedback/SKILL.md` in `src/omp-lifeos-overlay/` manifest.

---

## 6. Harness Parity, Cost Profiling & Native Swarms (Pillar 4)

- **Unified Harness & Hook Parity (`omp` <-> `agy` <-> `antigravity-gui`):** Align wrapper flags (`--ephemeral`, `--workflow`, `--probe`, `--model`, `--json-schema`, `--quiet`), unify `CL-` / `MYPAI_PARENT_CALL_ID` telemetry, trim noisy LifeOS hooks (`followup_model = "off"`, `StartupContext.ts` budget check), and verify `omp v19.8.15` `steeringTarget` / `ctx.getApprovalMode()` across `OmpHooksBridge.ts` and `PrincipalIoExtension.ts`.
- **Empirical Full-Pipeline Cost & Latency Profiler:** Add repeatable `tools/benchmarks/bench_pipeline_cost.py` measuring wall-clock latency, tokens, cache-hit %, and hook/subcall overhead across `omp`, `lifeos`, `agy-call`, named sessions (`principal-chat`, `lifeos-ops`, `agy-ops`), and Dagu stages.
- **Native Swarms & Multi-Card Dogfooding:** Codify reusable **`agy-swarm`** (Antigravity `/swarm` coordinator + disjoint `workspace: "share"` workers) and **`omp-swarm`** (`omp v19.8.15` Agent Hub + `wait` deadlock detection, respecting Strata `concurrency=1`); tighten `policy-judge` strict JSON schema compliance; dogfood real `mypai` Work Board cards (`WK-5081`, `WK-fa8c`, `WK-98da`, `WK-4640`) and archive resolved cards (`WK-d3aa`, `WK-f8ec`).

---

## 7. Channel-Unified Use-Case Logic & Signal Architecture (Pillars 1 & 2)

All core user flows execute through **one Gateway state machine**; Quake/WebUI and Signal are thin channel adapters sharing identical state transitions and `0`-LLM timeline persistence:

| Use Case | Canonical Gateway Contract | Quake Dropdown / WebUI Adapter | Signal Companion Adapter |
| :--- | :--- | :--- | :--- |
| **Approvals (`AP-`) & Board Gates (`plan_review`, `ship_review`)** | Single resolution API + `0`-LLM `action_resolution` fold-in + optional revision (`adjust\|extend\|replan`) + 2-step `HIGH-RISK` guard | Actionable Box (`Alt+1`), `Plan`/`Diff & Proofs` overlay (`e`), `a`/`x`/`d` keys | `/approve` 0-arg stepper; `👍`/`👎`/`🔍`/`⏸️`/`⏭️`; `✅` reaction-ack; `👎` 1-line note prompt (or direct swipe-reply) |
| **Structured Single/Multi-Select Asks (`AK-`, A2UI, Dagu `human.task`)** | Typed `AnswerAsk` (`selected_options[]` + `note`) + `0`-LLM fold-in | Inline option buttons (`1`–`4`) or centered Form Overlay (`Ctrl+Enter`) | `/askme` stepper; single-select `1️⃣`–`4️⃣`; deterministic `0`-LLM `1,2,4 <note>` swipe-reply + `✅` ack (`↩️` 2m edit) |
| **Standalone Notices (`IN-`)** | Unread -> `mark_read` (`inform_ack` fold-in) \| `discuss` \| `silent_dismiss`; passive `<gateway-context>` | Notices Box (`Alt+3`), `c` / `d` / `x` keys | `/update` digest; `👀` silent mark-read; swipe-reply to discuss |
| **Proactive Starters** | `POST /v1/chat/starters` (`2h` inactivity continuity across `webui\|gnome-webview\|signal` + `preferred_if_unsure`) | `STARTER` bubble + GNOME toast & top-bar LED/badge (never unsolicited auto-pop) | Direct Signal starter message when last active or `>2h` fallback |
| **Inbound Audio & Media (`AT-*`)** | `VoiceNoteRouter` (`board\|wish\|note\|chat`) + `media_inbound` timeline entries | Inline chips + Media tab + `Super+Shift+E` auto-pops Quake when routed to `chat` | Voice notes strictly for free-text chat, swipe-reply discussion & deny/feedback notes |
| **Instant Emergency Stop** | Atomic `chat.abort()` + cancel coalescer/grace timers + purge queued steers & outbound buffers | `Alt+X` / `■` Abort / `/stop` / `xxx` | Priority-0 `xxx` / `/stop` purges `SignalChannel._queue` and replies `"ok, stopped, cleared pending sends too, waiting for you."` |

### Pillar 2 Signal Phasing & Companion Privacy Boundary

- **Phase 21 (Core MyPAI-Bot Signal):** `✓✓` read-receipt `read_at` tracking + auto-cancelling unread-timeout escalations; all-message actionable reactions (indexed across all `chat_turns`: `👍` approve-and-execute attached draft preview, `❓` elaborate, `📌` file to Work Board `ideas`, `👀` silent mark-read, `👎` note prompt); Priority-0 `xxx` instant purge-stop; parity commands (`/askme`, `/approve`, `/update` aliased with `/status`, `/wish`, `/bio`, `/friction`).
- **Phase 22 (Strictly Read-Only Principal-Mobile Companion):** Separate linked account in `signal.yml` **hard send-blocked in code** so MyPAI can never message third parties as the Principal:
  - **Quantitative social-signal metrics (zero content):** Daily/weekly cadence & counts written strictly locally to `$LIFEOS_CWD/USER/STATE/social-signals.jsonl` (zero message bodies, zero raw contact PII, zero cloud access).
  - **Opt-in `with-guide` coaching:** Watches strictly an explicit contact allowlist in memory only (zero DB text retention, 100% local `lifeos` lane) and drops private coaching cues exclusively into the 1:1 MyPAI chat.

---

## 8. First-Class Multi-Zone Audio & Coaching Mode (Pillar 7)

### 5-Path Multi-Trust-Zone Audio Matrix

| Zone & Mode | Trigger / Input | Processing & Routing | Target Phase |
| :--- | :--- | :--- | :---: |
| **1. Mobile Async (Signal)** | Signal voice note | `sherpa-onnx` STT -> free-text chat, swipe-reply discussion & feedback notes | Phase 21 |
| **2. Mobile Async (Flash Recorder)** | Phone/watch shortcut -> Syncthing `~/device/inbox/` | `VoiceNoteRouter` (`board\|wish\|note\|chat`) | Phase 22 |
| **3. Desktop Async (Paste)** | `Ctrl+Alt+Space` | PipeWire + MPRIS mute -> `sherpa-onnx` STT -> `local-tiny` cleanup -> paste into active app | Active / Phase 21 |
| **4. Desktop Async (Inbound Note)** | `Super+Shift+E` | PipeWire + MPRIS mute -> `VoiceNoteRouter` (`surface: gnome-webview`); **auto-pops Quake console** if routed to `chat` and closed | Phase 21 |
| **5. Desktop Realtime Sync** | `Super+Shift+C` / `Alt+E` | Quake Audio Dock (`WS /ui/voice/realtime`) -> composable `STT -> [tiny] -> lifeos.talk (or agy.talk) -> [tiny] -> TTS` with Silero-VAD barge-in | Shell Ph21 / Full Ph22 |

- **Passive Listening & Coaching Mode (`Listen & Coach` tab, Phase 22):** Opt-in **100% local** continuous passive STT (explicit Indigo top-bar LED while active, zero cloud transmission, zero raw audio disk persistence) gated by `local-tiny` deciding silence vs. brief TTS cue vs. discreet Unified Chat note.
- **Signal WebRTC Calls (`signal-call-tunnel`, Phase 22+ R&D Spike):** `signal-cli 0.14.11+` supports WebRTC call RPCs via external `signal-call-tunnel`. If explored later, package `signal-call-tunnel` and bridge strictly over an isolated virtual PCM pipe to `:21080/v1/realtime` — **never** grant host PipeWire/microphone access to `signal.yml`.

---

## 9. Live Bugs Discovered & Added to Phase 21

Empirical audit of `local-router`, `local-chat-strata`, `mypai-gateway` journals, and code identified five concrete bugs added directly to Phase 21 alongside existing Pillar 6 items (`FB-01a2aad5` slash Tab/Enter, GSConnect `IN CALL`, `morning-brief`/`evening-review` repair):

1. **`DecisionEngine` `review-judge` `max_tokens: 2048` & `additionalProperties: False`:** Strata reserves 75% (`1536`) for thinking, leaving only `512` tokens for JSON (hit 15+ times + empty `finish_reason=length`), and rejected extra `checks_note` key with `HTTP 502 structured_output_failed`. **Fix:** Bump `review-judge` `max_tokens` to `>= 8192` (config cap `<= 32768`) and drop `additionalProperties: False` / add schema-relax retry.
2. **7,448 `HTTP 500 (proxy_error)` on `zed` / `qwen2.5-coder-fim` (`30003ms`):** Zed `"mode": "eager"` saturates `local-fim --parallel 2`, hitting uncaught `httpx.ReadTimeout` in `proxy_request()` (`router.py:3640-3708`), and `/v1/usage/audit`'s 200-row cap hides non-FIM errors. **Fix:** Catch `httpx.TimeoutException` as `504`, detect client disconnects (`499`) to release slots, switch Zed to `"subtle"` + fast-shed `fim` queue, and add `service`/`exclude_service` filters + higher limits to `/v1/usage/{requests,audit}`.
3. **Hard `300s` turn timeout asymmetry & `stop-sigterm` shutdown timeouts:** `principal-chat` aborts Strata mid-stream at `300s` (`BrokenPipeError`), `ManagedAgentSession` has no turn timeout, and `mypai-gateway` hit systemd `stop-sigterm` kills 17 times. **Fix:** Unify configurable per-session turn timeouts via the Section 4.1 Watchdog and tighten graceful RPC shutdown under `TimeoutStopSec`.
4. **Silent `16384` fallback in `omp` `custom-models.ts:173`:** Four live Strata requests hit `max_tokens: 16384` (`thinking limited to 12288`) when callers omitted `maxTokens`. **Fix:** Audit callers omitting `maxTokens` and enforce explicit output budgets.
5. **9,811 `POST /v1` `404 Not Found` probes** logged in `local-router` (Dec 22–24): identify and fix the misconfigured caller hitting bare `/v1`.

---

## 10. Unlocked Possibilities Triage, Sequencing & Legacy Deletions

### 10.1 Triage of the 8 Still-Open Unlocked Possibilities

| # | Unlocked Possibility | Assigned Phase |
| :---: | :--- | :---: |
| **8** | Single-origin Pulse reverse-proxy (`/pulse/*`) behind `:22085` | **Phase 21** (`Wave 1`) |
| **1** | Opt-in `DecisionEngine` delegation for `terminal_escalate` & non-high-risk Dagu `human.task` | **Phase 21** (`Wave 3`) |
| **3** | Scheduled Work Board `board_merge` dedup triage & zero-touch logical-alias swaps | **Phase 21** (`Wave 3`) |
| **6** | Live PIM calendar/mail automation, 15m reminders & richer `ConversationStarter` rituals | **Phase 21** (`Wave 2–3`) |
| **2** | General interactive Dagu `human.task` personal workflows (travel/errands/structured reviews) | **Phase 22** |
| **4** | Lossless WellTrack body/pain history import & Mind/Mood/social-signal correlation | **Phase 22** |
| **5** | Mobile shortcut / watch flash voice-note capture into Syncthing `~/device/inbox/` | **Phase 22** |
| **7** | NotebookLM Intro Video **Round 2** ([NotebookLM Intro Pack](../notebooklm/README.md) refresh) | **Phase 21** (`Wave 3 Closing`) |

### 10.2 Execution Sequencing (Dedicated GUI Session -> Phase 21 -> Phase 22)

1. **Dedicated Whole-WebUI 50/50 GUI Design Session *(Completed — Locked in [Phase 21 Whole-WebUI 50/50 Spec](milestone21-webui-spec.md))*:**
   - Extended the locked [Unified Chat](milestone21-unified-chat-spec.md) grammar (zero bulky top chrome, fused bottom dock, 50/50 fullscreen / half-screen adaptation) across **`Work Board` (`#/board`)**, **`PIM` (`#/pim`, `#/bio`)**, **`Sessions` (`#/sessions` — incl. 50/50 & fullscreen readonly Live View + optional Steer + 2-year weekly rollup charts)**, and the **Host Debug & Presence Overview Panel** (mobile connected & in-call, desktop DND, desktop music playing/paused, mic recording, last chat interaction `<surface>, X min ago`, active routing mode `Auto|Desktop|Mobile|DND`, silent hours `from–to` active/inactive).
   - Completed before/after clutter audit and persisted 10 approved Dark & Light FigCraft wireframes under `docs/images/phase21-webui/`.
2. **Phase 21 — Core Upgrades, Security & Unified Control Plane, Unified Chat + Whole-WebUI 50/50, Core Signal, LifeOS Cleanup & Live Bug Sweep:**
   - **`Wave 0 (M0)`:** Full Core Tech Upgrade Sweep (`omp v19.8.15`, `Dagu v2.32.1`, `Strata v0.2.44`, `Vite 6->8`, `signal-cli master` + `libsignal-client 0.110.0`) + shared Postgres migrations (role-bound token schema, `chat_turns` `surface_channel`/`kind`, weekly rollup tables).
   - **`Wave 1 (Control Plane, Security & Sessions)`:** 6 Role-Bound Tokens (drop `X-MyPAI-Peers-Role`), Gateway-fronted Dagu (`/dagu/`), single-origin `/pulse/*` proxy, host-brokered Privileged Ephemeral Workers (`sandbox-ctl run --secret`), single role-gated `bin/mypai-mcp` (+ Gateway-owned `daemon.sock` mesh, `local-tools`, desktop audio/MPRIS), formal Session Lifecycle + Two-Stage Stall Watchdog + `session:lifeos-ops` reset + `session:agy-ops`, and 2-year ISO-week (`Mo–So`) rollups in `mypai-gateway` & `local-router`.
   - **`Wave 2 (Unified Chat, Quake Dropdown, Whole-WebUI 50/50 & Core Signal)`:** Locked Unified Chat + `mypai-dropdown` + `mypai-dropdown@mypai`, Whole-WebUI 50/50 views (`Board`, `PIM`, `Sessions` + Live View/Steer, `Host Debug`), 5-zone Audio Dock shell + `Super+Shift+E` auto-pop, Core Signal upgrades (`✓✓` unread timeouts, all-message reactions, `xxx` purge-stop, `/askme`/`/approve`/`/update`/`/wish`/`/bio`/`/friction`), `ConversationStarter` + repaired `morning-brief`/`evening-review`.
   - **`Wave 3 (Bug Sweep, LifeOS Reconciliation, Dogfooding, Deep Docs Restructure, README Video & NotebookLM Round 2)`:** Fix all 5 inference/router/judge/timeout bugs + GSConnect `IN CALL`, `OpenLoops`/`WorkRedact` adoption, `hillclimb-local` DAG + `verify-*` stop reasons, `TranscriptSource` + `Inference.ts` overlay (`claude-shim` retirement) + `BioFeedback/SKILL.md` manifest fix, harness parity + `bench_pipeline_cost.py`, Unlocked #1/#3/#6, live Work Board dogfooding (`WK-5081`, `WK-fa8c`, `WK-98da`, `WK-4640`, archive `WK-d3aa`/`WK-f8ec`), run a **Deep Documentation Update & Restructure** across `README.md`, `AGENTS.md`, `docs/`, and `mkdocs.yml`, record & embed a short Console / Quake Dropdown + Whole-WebUI usage video in `README.md`, and refresh the public-safe [NotebookLM Intro Pack](../notebooklm/README.md) (**Round 2**) focused on MyPAI's core value pillars: Unified Chat & Attention, local-first modern hybrid stack, lightweight `systemd --user` architecture where all files stay user-owned for simple human+agent co-editing, and strict token/KeePassXC/real-`$HOME` protection.
   - **Mandatory Tier 2 Gate:** Spawn read-only `security-arch-auditor` over the merged Phase 21 tree before `POST /v1/system/upgrade` live cutover and cumulative `Phases 0 -> 21` verification — covering security/trust-boundary invariants, clean naming, **and clean file placement** (finding files in strange, stray, or unclear locations across the repo/overlay/docs and moving misplaced files to their proper canonical homes).
3. **Phase 22 — Multi-Zone Realtime Audio, Passive Coaching, Principal-Mobile Companion, Swarms & Personal Workflows:**
   - Composable `STT -> [tiny] -> lifeos.talk / agy.talk -> [tiny] -> TTS` realtime pipeline + 100% local Passive Coaching/Listening mode + optional isolated `signal-call-tunnel` WebRTC spike.
   - Strictly read-only Principal-Mobile `signal-cli` companion (hard send-blocked, local-only zero-content social metrics + opt-in `with-guide` in-memory coaching).
   - Native Swarms (`agy-swarm` & `omp-swarm`) + Unlocked #2 (general Dagu `human.task` workflows), #4 (WellTrack lossless import & correlation), #5 (mobile/watch flash recorder -> Syncthing).

### 10.3 Mandatory Legacy Deletion Checklist (Phase 21)

- Delete `bin/mypai-attention`, `src/mypai/desktop/attention_gui.py` (after extracting `DesktopVoiceNoteController`), `mypai-attention.desktop`, and its `mypai.yml` entries.
- Delete `bin/principal-chat` and its tests/references.
- Delete `web/src/components/AttentionView.svelte` and remove `#/attention` from primary nav (redirecting `#/attention` -> `#/chat`).
- Delete superseded 4-server MCP entrypoints (`bin/principal-mcp`, `bin/peers-mcp`, `bin/workflow-mcp`, `bin/local-tools-mcp`) upon `bin/mypai-mcp` cutover.
- Delete shared `PRINCIPAL_GATEWAY_TOKEN`, ad-hoc `callback.token`, `X-MyPAI-Peers-Role` header trust, and agent-sandbox `DAGU_AUTH_BASIC_*` env vars upon Pillar 3 token cutover.
- Delete/retire `bin/claude-shim` once `Inference.ts` overlay + remaining 4 callers cut over cleanly to `:21080/v1/chat/completions`.
- Retire LifeOS GitHub-Issues Work Board store/dispatcher and Pulse `/api/work` + dead `/api/siri/*`, `/api/voicellm/live/*`, and macOS `VoiceReceiver`.
