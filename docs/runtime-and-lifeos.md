# Runtime & LifeOS Integration (`omp`)

Integration reference for how MyPAI configures, extends, and drives **Oh-My-Pi (`omp` `v19.9.1`)** (`submodules/aur-packages/oh-my-pi-git/src/oh-my-pi/`) and **LifeOS** (`v10.0.311.1+`) on Linux — covering configuration layering, custom TypeScript extensions, hook call-tree attribution, `TranscriptSource.ts` (incl. `MemoryReviewer.ts`) & zero-polling direct `local-router` `Inference.ts` overlays, `codex-shim`, guard enforcement, and the fresh install & upgrade runbook.

> For the authoritative SSOT contract tables, see [Naming & Contracts SSOT](naming-and-contracts.md). For cross-harness execution tiers and the single role-gated `mypai` MCP, see [Unified MCP & Execution Tiers](mcp-and-tiers.md).

---

## 1. Configuration Layering (`omp/agent/`)

`mypai.yml` deploys canonical configs from `omp/agent/`, `src/omp-extensions/`, `skills/`, and `plugins/` into `~/.omp/agent/` (or consumes `/usr/share/mypai/` in AUR `mypai-git` mode):

- **Base coding config (`omp/agent/config.yml`):**

  - **Logical model role split & explicit budgets:** Requests capability-aligned logical aliases (`chat`, `tiny`, `embedding`, `stt`, `tts`, `image`) resolved by `local-router` (`:21080`, response header `X-MyPAI-Resolved-Model`). `omp/agent/models.yml` enables `compat.alwaysSendMaxTokens: true` on `chat` and `tiny` (so callers never hit silent `16384` fallbacks) and **`compat.supportsArgumentGrammars: true`** on local Strata `llama.cpp/chat` (`llguidance` constrained tool-call decoding). Routes `tiny`, `commit`, `widget`, and `judge` to `llama.cpp/tiny` (`:20081` iGPU `Vulkan0`), keeping `smol` (`scout`, `patcher`, `librarian`) on `llama.cpp/chat:low` and primary reasoning on `llama.cpp/chat` (`:20080` Strata).
  - **`omp v19.9.1` single-slot Strata hygiene & `media.enabled`:** Explicitly pins `steeringTarget: steer` across `omp/agent/{config,lifeos-config,principal-chat}.yml` (preventing concurrent `/btw` side calls against `concurrency=1` Strata), pins `compaction.summaryMaxTokens: 4096`, and migrates legacy `generate_image`/`speechgen` config & prompts to `omp v19.9.0+` `media.enabled` (pure-Rust `etude` drops `libopus`).
  - **Single role-gated MCP (`omp/agent/mcp.json`):** Registers only `"mypai"` (`bin/mypai-mcp`), forwarding `MYPAI_GATEWAY_TOKEN` and `MYPAI_CALLER_*` / `MYPAI_SESSION_*` so concurrent sessions never leak trust roles or attribution.
  - **Guards & timeouts:** `toolInterceptor.enabled: true` (0 ms regex prefilter → `modelRoles.judge`), `bashInterceptor.patterns` (including native `grep(...)` and `glob(...)` steering rules for recursive `grep -r` and `find`), `task.crossInstance: true`, `task.maxRecursionDepth: 2`, `eval.tools.enabled: true` (for `omp_rpc` loopback), `ask.timeout: 90` (for `PrincipalIoExtension.ts` `terminal_escalate` AFK routing through Gateway `DecisionEngine`), and `advisor.enabled: false`.
  - **Mnemopi memory:** `memory.backend: mnemopi`, `scoping: per-project-tagged`, `autoRetain: true`, `autoRecall: true`, `denseMinCosine: 0.5`, using local logical alias `embedding` (`:21080/v1` → `:20082` iGPU `Vulkan0`).

- **LifeOS overlay (`omp/agent/lifeos-config.yml`):** Passed via `--config ~/.omp/agent/lifeos-config.yml` by `bin/lifeos` and `omp-call --local --lifeos` from any caller CWD. Enables `advisor.enabled: true` (`WATCHDOG.{md,yml}`), sets `memory.backend: off` (LifeOS owns `USER/MEMORY` + Harvest/Pulse), enables `skills.customDirectories: ["~/.omp/skills"]`, prepends 3 LifeOS `toolInterceptor` rules (`SubagentGitSandbox`, `ISAGate`, `KnowledgeWriteGuard`), pins `steeringTarget: steer` and `compaction.summaryMaxTokens: 4096`, and pins **all** `modelRoles` and `task.agentModelOverrides` to local `llama.cpp/chat` and `llama.cpp/tiny`.
- **Principal Chat RPC overlay (`omp/agent/principal-chat.yml`):** Layers over `lifeos-config.yml` via `--config-overlay` for `session:principal-chat`, disabling `advisor`, `tools.commands`, and `skills.enableSkillCommands: false` while enabling curated `includeSkills` (`mypai`, `sandbox-ctl`, `chat-history-recall`, `ExtractWisdom`, `FirstPrinciples`, `systematic-debugging`) for fast RPC turns (`300 s` turn timeout / `900 s` hard ceiling via Watchdog, `16_384` thinking-char display cap).
- **Prompt SSOT (`omp/agent/prompts/`):** Loaded fail-closed via `src/mypai/prompts.py` (`load_prompt_asset()` / `render_prompt_asset()`). See [Naming & Contracts SSOT](naming-and-contracts.md#9-prompt-ssot-ompagentprompts).
- **Two-layer persona composition + host-local learning (`PERSONA.local.md` & `LOCAL_ADDITIONS.local.md`):** Shared public communication style lives in `omp/agent/COMMUNICATION_STYLE.md`; `omp-call --local` composes `APPEND_SYSTEM.md` with local-only `0600` `~/.omp/agent/PERSONA.local.md` (projected by `ProjectPersona.ts`) and loads host-local `0600` **`~/.omp/agent/LOCAL_ADDITIONS.local.md`** (`load_local_additions_text()`, populated by nightly personal preference consolidation). Neither file is ever loaded in `--cloud`, `--ephemeral`, or `--workflow` runs.

---

## 2. Custom TypeScript Extensions (`src/omp-extensions/`)

Deployed cleanly to `~/.omp/agent/extensions/` and verified offline via `make bridge-test` (`bun test`):

| Extension | Responsibility |
| :--- | :--- |
| `OmpHooksBridge.ts` | Translates `omp` lifecycle events into Claude-shaped LifeOS hooks (`~/.claude/settings.json`), shares `src/omp-extensions/lib/approval-mode.ts` (`resolveApprovalMode`) with `PrincipalIoExtension.ts`, propagates hook call-tree parentage (`MYPAI_PARENT_CALL_ID`, `MYPAI_CALL_TITLE`, `LIFEOS_HOOK_NAME`), defaults `LIFEOS_FOLLOWUP_MODEL=off`, adopts `omp v19.9.1` hooks (`tool_approval_requested` `input`/`source`/`masked`, `ctx.resolveToolApproval(..., { reason })`, `tool_call_final` veto, real `edit` `path`/`paths`, RPC `get_context_breakdown` ROI capture), routes lightweight hooks to `tiny`, captures real redacted `PostToolUseFailure` errors, appends native `grep`/`glob` hints on `fast-scan` denials, mirrors transcripts incrementally (unlinking mirrors on `session_shutdown`/`session_clear`/`session_switch`), runs event-driven `SessionTree.ts` sweeps on `session_start`/`turn_end`/`session_shutdown`, and silences voice when `OMP_EPHEMERAL=1`. |
| `SkillCatalogExtension.ts` | Reads declarative `skills.hotSkills` from layered `omp` config, hides cold skills at `session_start` via `ctx.hideSkill(name)`, and registers an in-process `<2 ms` read-only `find_skills(query, limit?, unhide_top?)` tool. |
| `PrincipalIoExtension.ts` | Authenticates via `MYPAI_GATEWAY_TOKEN`, supports `ctx.getApprovalMode()`, routes headless approvals/asks to Gateway `:22085` immediately, escalates idle TTY approvals (`90 s`, first-answer-wins) and timed-out `ask` dialogs asynchronously with `origin_type: "terminal_escalate"` (default `human_only`, AFK/DND `policy-judge`), and clears timers/abort controllers on `session_switch` / `session_shutdown`. |
| `LoopGuard.ts` | Stateful mid-turn oscillation (`a-b-a-b`), failure hammering (`>= 5/8` with `>= 3` failed), and non-consecutive exact repeat detection (`wait` exempt). Clears state on `session_switch` and `session_clear`. |
| `EphemeralStatus.ts` | Displays `priv ⚡ no-hist` status indicator when `OMP_EPHEMERAL=1` (re-applied on `session_switch`). |

### Hook Call-Tree Attribution & Lightweight `tiny` Routing

```mermaid
flowchart LR
    GW["Gateway BaseRpcSession"] --> RPC["OmpRpcProcess (env + 0600 turn ctx)"]
    RPC --> BR["OmpHooksBridge.ts"]
    BR -- "tiny (effort=off)" --> LH["PromptProcessing / MicroIntegrity"]
    BR -- "chat" --> SH["Synthesis Hooks"]
    BR -- "HTTP loopback" --> PU["Pulse :31337 Guards"]
    LH --> RT["local-router :21080"]
    SH --> RT
```

Every spawned hook subprocess and loopback HTTP hook receives sanitized attribution metadata:

- **Subprocess environment (`OmpHooksBridge.ts`):** Forwards `MYPAI_PARENT_CALL_ID` (`^[A-Za-z0-9._:-]{1,128}$`), `MYPAI_CALL_TITLE` (`<= 128` chars), `LIFEOS_HOOK_NAME=<hook>`, `LIFEOS_FOLLOWUP_MODEL=off` (default), `MYPAI_CALLER_TYPE="hook"`, `MYPAI_CALL_SOURCE="hook:<hook>"`, and `MYPAI_CALLER_SOURCE="hook:<hook>"` (explicitly deleting inherited `MYPAI_CALLER_TYPE` first).
- **Loopback HTTP headers:** Attaches `X-MyPAI-Hook-Name`, `X-MyPAI-Caller-Type: hook`, `X-MyPAI-Call-Source: hook:<hook>`, `X-MyPAI-Parent-Call-Id`, and `X-MyPAI-Call-Title` to `type: "http"` hook requests.
- **Lightweight `tiny` model routing:** `PromptProcessing.hook.ts` and `MicroIntegrity.hook.ts` receive `LIFEOS_HOOK_MODEL="tiny"`, `LIFEOS_TOOLS_MODEL_NAME="llama.cpp/tiny"`, and `LIFEOS_TOOLS_MODEL_EFFORT="off"` (iGPU `Vulkan0` `:20081`), removing hot-path dGPU contention against `concurrency=1` Strata (`:20080`). Synthesis hooks stay on `chat`.
- **Real `PostToolUseFailure` error capture & redaction:** `redactAndTruncateToolError()` extracts the real error string, stderr, or exit code (redacting secrets and truncating to 500 chars) and populates `error` (alongside `tool_response_error`) and `failure_kind` (`"policy_refusal"` vs `"tool_error"`).
- **`fast-scan` native tool hint:** When a recursive `grep`/`find` denial fires, `OmpHooksBridge.ts` appends an explicit hint pointing the agent to native `grep(...)` or `glob(...)`.

### `OmpHooksBridge.ts` Event Fidelity & Key Mechanics

| Claude Code Event | `omp` Source Event | Fidelity & Behavior |
| :--- | :--- | :--- |
| `SessionStart` | `session_start` | Full; runs event-driven in-sandbox `SessionTree.ts` sweep (also triggered on `turn_end`/`session_shutdown`, zero `120s` poll). |
| `UserPromptSubmit` | `message_start` (`role=user`) | Full; real prompt text, identical-text re-emissions deduped, `session_clear` resets mirror state, live `transcript_path`. |
| `PreToolUse` | `tool_call` | Full; concurrent dispatch, `deny` wins over `ask`; `ask` routes via `isInteractiveSession(ctx)` & `ctx.getApprovalMode()` (TTY `confirm`, headless `requestPrincipalApproval()`, else fail-closed deny). |
| `PostToolUse` / `PostToolUseFailure` | `tool_result` (`isError`) | Full; live `transcript_path`; real redacted/truncated error message + `failure_kind`. |
| `Stop` | `session_stop` | Full; live `transcript_path`, `stop_hook_active`, blocking continuation support (`{ decision: "block", reason }`). `OMP_VOICE=0` drops `VoiceCompletion.hook.ts`. |
| `SessionEnd` | `session_shutdown` | Full; final `transcript_path`. |
| `PermissionRequest` | `tool_approval_requested` | Full (`omp v19.9.1`); carries `input`, `source`, `masked`, and supports `ctx.resolveToolApproval(..., { reason })` plus `tool_call_final` veto. |
| `Notification(permission_prompt)` | Suppressed | `omp >= 18.20` natively reports dialogs as `blocked`; suppressing avoids double-stamping. |
| `StopFailure` | Synthesized on non-zero `Stop` exit | Drives `EventLogger` and `TabState` failure stamp. |
| `ConfigChange` | None (accepted gap) | `omp` has no settings-change extension event (`mode_changed` is harness mode only). |

Additional bridge contracts:

- **Incremental transcript mirror:** `syncTranscriptMirror()` converts `ctx.sessionManager.getBranch()` into JSONL under `~/.claude/lifeos-bridge-transcripts/<sid>.jsonl` (overridable via `OMP_BRIDGE_TRANSCRIPT_DIR`; shared across sandboxes via `~/.claude -> ~/.omp`). Growing branches append in O(delta); `/rewind`, `/clear`, or branch switches rewrite cleanly.
- **Loopback-only HTTP hooks (SSRF guard + Pulse Bearer auth):** `isAllowedLoopbackHookUrl()` accepts only `http:` URLs on `127.0.0.1`, `localhost`, `::1`, or `[::1]` with no embedded credentials (`redirect: "manual"`). For `PULSE_PORT` (`31337`), `runHttpHook()` attaches `Authorization: Bearer <token>` from `PULSE_AUTH_TOKEN` or `$LIFEOS_DIR/USER/MEMORY/STATE/pulse-auth.token`.
- **Verification:** `make bridge-test` (hermetic Bun tests in `src/omp-extensions/tests/`), `make overlay-test`, and `make bridge-smoke`.

---

## 3. Specialist Subagents, Shared Skills & Slash Commands

- **Specialist subagents (`omp/agent/agents/`):** `@orchestrator`, `@scout` (`@smol`, `mcp: []`), `@debugger` (`@slow`), `@reviewer` (`@slow`, `mcp: []`), `@security-reviewer` (`@slow`, `mcp: []`), `@task`, `@writer` (`@smol`), `@librarian` (`@smol`, `mcp: []`), `@designer`, `@patcher` (`@smol`).
- **Read-only `bash` allowlist discipline:** `omp/agent/prompts/judges/policy-judge.md` and read-only agents (`scout`, `security-reviewer`, `writer`) explicitly forbid calling `bash` outside their tool allowlist.
- **Recursive `grep`/`find` interceptor steering:** `omp/agent/config.yml` `bashInterceptor.patterns` steers recursive `grep -r` to native `grep(...)` and tree-walking `find` to native `glob(...)`.
- **Shared skills & plugins (`skills/`, `plugins/`):** Deployed to both `~/.omp/agent/` and `~/.gemini/config/` (incl. **`ui-design-system`**, `mypai`, `sandbox-ctl`, `academic-deep-research`, `last30days`, `arbor`, `geosphere`, `mantis-*`, `review-work`, `systematic-debugging`, `archlinux-pkgbuild`, `lilac`, `openadapt`, `system-prompts`, `german`; plugins `android-cli-plugin`, `diagram-design-plugin`, `modern-web-guidance-plugin`). Local-only `omp/agent/skills/{local-pim,chat-history-recall}/SKILL.md` are **strictly `omp`-only** (never deployed to `~/.gemini/`). Active `omp/agent/skills/local-pim/SKILL.md` and `omp/agent/prompts/*` reference the unified `mypai pim`, `mypai board`, and `mypai ask` commands.
- **`omp` TUI slash commands (`omp/agent/commands/`):** `/debug`, `/patch`, `/scout`, `/security-review`, `/source-review`, `/writer`, plus `/bridge-stats on|off`. *(Gateway chat slash commands shared across Signal and WebUI/Console `#/chat` live canonically in `src/mypai/gateway/slash_commands.py`; see [Gateway & Work Board](gateway-and-board.md).)*

---

## 4. Direct `Inference.ts`, `TranscriptSource.ts`, `codex-shim` & `caller_type` Hygiene

### Direct `local-router` `Inference.ts` & `TranscriptSource.ts` Overlay (`src/omp-lifeos-overlay/`)

Milestone 21 decoupled LifeOS completely from legacy external CLI shims:

- **Direct `LIFEOS/TOOLS/Inference.ts` & `LocalTranscribe.ts`:** Calls loopback `local-router` (`http://127.0.0.1:21080/v1/chat/completions`, `X-Client-Id: lifeos`, **`X-MyPAI-Parent-Call-Id`** fixed in M23) directly in TypeScript — zero subprocess spawning, preserving single-slot admission, logical alias mapping (`haiku` → `tiny` on `:20081`), `reasoning_budget: 0` when effort is off, and explicit `max_tokens`. `LocalTranscribe.ts` sends the logical `"stt"` alias (fixing legacy `"whisper-1"`).
- **Thin `LIFEOS/TOOLS/BioFeedback.ts`:** Gateway `biofeedback.py` is the sole schema & writer SSOT (43 canonical WellTrack body-part labels); `commitCheckinAnswers()` routes directly through **`POST /v1/biofeedback/log`**.
- **3-Format `LIFEOS/TOOLS/lib/TranscriptSource.ts` & Unified `MemoryReviewer.ts`:** Unified session reader (`omp` native first, falling back to `claude` and `agy` transcripts) across LifeOS harvesting and synthesis (`SessionHarvester`, `LearningPatternSynthesis`, `VelocityAgents`, and **`MemoryReviewer.ts`**, eliminating `~/.claude/projects`-only drift), keeping transcript mirrors strictly as hook fallback.
- **Zero-Polling LifeOS Overlay Cleanup (Milestones 22–23):** Disabled `Observability/observability.ts` redundant `100ms` `statSync` poll whenever `fs.watch` is active, eliminated `VoiceServer/voice.ts` `40ms` mic poll, deleted `pulse.ts` legacy `30s` macOS menubar tick, and retired `pulse.ts` **`1h` memory & `5m` CloudPager polling timers**.
- **Updated `AgentJob.ts` & `SecretCanary.ts`:** Call `omp-call` / direct `local-router` cleanly with `EVAL_CONCURRENCY=1` and bounded `SECRET_CANARY_CASE_TIMEOUT_MS=180000`.

### `codex-shim` (`bin/codex-shim`, installed as `~/.local/bin/codex`)

Maps LifeOS `codex exec` calls (`REVIEW/Review.ts` `weekly-review` / `monthly-review`) onto isolated fail-local `omp -p` (`$LIFEOS_TOOLS_MODEL_NAME`, `MYPAI_ROUTER_CLIENT_ID=lifeos`) paired with synthetic `0600` `~/.codex/auth.json`.

### Shared `caller_type`, Call-Tree Header Hygiene & Cost Profiler

- **Deterministic `resolve_caller_type()`:** Resolves `hook` (`LIFEOS_HOOK_NAME`), `workflow` (`DAG_RUN_ID`), `interactive-terminal` (TTY), else `headless-harness`. Never leaks `MYPAI_CALLER_TYPE=interactive-gui` into headless `llm-call` or `codex-shim` runs.
- **Source & router header propagation:** Normalizes hook sources to `hook:<HookName>`, honors fail-local `LIFEOS_HOOK_MODEL`, and always attaches `X-MyPAI-Call-Id` and `X-MyPAI-Parent-Call-Id` on `local-router` HTTP calls.
- **`agy-call --workflow` & `agy-hook` attribution:** `extract_agy_stream_json_meta()` parses `stats.models`, `modelName`, `cache_read_tokens`, `candidates`, and `conversation_id`, with numeric-only `transcript.jsonl` `PLANNER_RESPONSE` backfill so `workflow:{plan,build,verify}-cloud` record real model names and token counts. Interactive `bin/agy-hook` emits session root `CL-<conversation_id>` plus per-turn child spans `CL-<conversation_id>-t<N>` (`root_session_class="interactive-terminal"`).
- **Pipeline cost & ROI profiler:** `benchmarks/bench_pipeline_cost.py` profiles end-to-end latency, tokens, cache-hit %, and **`hook_roi`** (Hook & Guard Cost-vs-Catch) overhead across `omp`, `lifeos`, `agy-call`, named sessions, and Dagu stages.

---

## 5. `omp_rpc`, `seccomp` & Gateway-Owned Agent Mesh (`daemon.sock`)

### `omp_rpc` Python Integration (`src/mypai/rpc/process.py` + `src/mypai/gateway/rpc_session_base.py`)

Both Gateway's `NamedSessionManager` (`principal-chat`, `lifeos-ops`) and `PrincipalChatController` share `rpc_session_base.py` over `OmpRpcProcess` and `OmpRpcTransport`:

- **Turn parentage propagation:** Exports `MYPAI_SESSION_NAME`, ASCII-sanitized `MYPAI_PARENT_CALL_ID`, and `MYPAI_CALL_TITLE` into `OmpRpcProcess` per-turn env/metadata plus an atomic `0600` `MYPAI_TURN_CONTEXT_FILE` across multi-turn RPC sessions (cleared on turn end, removed on close).
- **Session title tracking (`PI_RPC_EMIT_TITLE=1`):** Captures `extension_ui_request` (`method="setTitle"`) frames into `session_title`, with read-only fallback to `$OMP_AGENT_DIR/history.db` `session_titles`.
- **RPC approvals, forms & `searchSelect`:** `is_rpc_approval_select()` routes `approval: true` select prompts through `PrincipalRoutingEngine` and `DecisionEngine`; `form_bridge.py` handles `method="form"` dialogs via `MYPAI_RPC_FORM_BRIDGE=1`; `RPC_UNHANDLED_DIALOG_METHODS` cancels unsupported interactive prompts cleanly.
- **Fast bounded shutdown:** `OmpRpcTransport.shutdown_eof()` drains stdout to EOF well inside systemd `TimeoutStopSec`, preventing `stop-sigterm` kills on `mypai-gateway`.

### Linux `seccomp` File-Change Tracking Requirements

`omp` tracks files modified by external programs inside `bash` / `eval` via `SECCOMP_RET_USER_NOTIF` (`crates/shell/src/sys/spawn/unix/seccomp.rs`). Both `sandbox-ctl` engines (`systemd` and `bwrap`) satisfy all requirements:

- Keep `prctl(PR_SET_NO_NEW_PRIVS, 1)`, `seccomp`, `ioctl`, and `process_vm_readv(2)` unblocked.
- Do **not** set `ProtectProc=noaccess` or `ProcSubset=pid` (manifests use `ProtectProc=invisible` so `/proc/<child_pid>/{cwd,fd}` stays readable).
- Keep host `kernel.yama.ptrace_scope <= 1` and avoid nesting an outer `SECCOMP_RET_USER_NOTIF` supervisor.

### Gateway-Owned Agent Mesh (`GatewayMeshHub` + `daemon.sock`)

`mypai-gateway` owns the single persistent `OmpMeshClient` (`src/mypai/omp_mesh.py`) connection to `~/.omp/run/daemon/daemon.sock` (v3 `agents/room`), giving `#/sessions` and unified `mypai` MCP (`list_peers`, `send_peer`, `read_inbox`) one consistent SSOT with zero per-agent duplicate bridge identities:

- **Measured throughput (Strata `:20080`, `concurrency=1`):** Sync sequential `wait_reply=true` averaged **~5.9 s/msg**; async `wait_reply=false` bursts dispatched in **`< 1.0 s`** (`~70 ms/msg` socket overhead).
- **Anti-spoofing & wake budgets:** `daemon.sock` stamps `fromPid` from the peer socket (`<fromPid>/<senderId>`), `irc-bridge.ts` escapes `<irc>` tags inside payloads, and `mesh-link.ts` enforces per-`fromPid` wake budgets.

---

## 6. LifeOS v10 Architecture, Guards & Operational Tools

### Hook Registry Merge (`MergeSettings.ts`)

- `~/.claude` is a symlink to `~/.omp` so stock LifeOS paths resolve cleanly.
- Live `~/.claude/settings.json` is `settings.system.json` (installer-managed) ⊕ `LIFEOS/USER/CONFIG/settings.user.json`.
- `hooks`, `statusLine`, `spinnerVerbs`, and `spinnerTipsOverride` are **installer-owned keys**: always use `{ "__merge": "append", "values": [...] }` for array keys in `USER/CONFIG/settings.user.json`, and **never** hand-edit `~/.claude/settings.json` directly.

### 3-Layer Guard Enforcement Stack & Web Verification

- **Layer 1 — Pre-Tool (blocking):** `omp` built-in `CRITICAL_BASH_PATTERNS`, `bashInterceptor.patterns`, `edit.enforceSeenLines`, `secrets.enabled` SIMD redaction, `PreToolUse` hooks via `OmpHooksBridge.ts`, and `toolInterceptor.enabled: true` (6 global `eval` steering rules in `omp/agent/config.yml`, plus 3 LifeOS rules prepended in `omp/agent/lifeos-config.yml`: `SubagentGitSandbox`, `ISAGate`, `KnowledgeWriteGuard`).
- **Layer 2 — Mid-Turn:** `src/omp-extensions/LoopGuard.ts` + built-in `toolCallLoopGuard`.
- **Layer 3 — Post-Turn:** `advisor.enabled: true` in `omp/agent/lifeos-config.yml` activates `WATCHDOG.md` + `WATCHDOG.yml` (`EvidenceClaims`) on local `modelRoles.advisor`.
- **StopGates (`StopGates.hook.ts`):** Only `FormatGate` and `ISAFoldGate` remain for telemetry.
- **Web verification:** `omp` internal `browser` tool (`eval` `browser` namespace) and Chrome Native Messaging Host (`omp browser-relay install`, externalized in `oh-my-pi-git` to `/usr/share/oh-my-pi/browser-relay-extension.json.zst`).

### LifeOS v10 Operational Contract, Pulse Proxy & Tools

- **"Wired = enabled" contract (`LIFEOS_CONFIG.toml`):** Pulse (`mypai-pulse`, `:31337`, proxied single-origin behind `mypai-gateway` at `/pulse/*` under UI cookie auth) owns live local HTTP guard hooks (`/hooks/skill-guard`, `/hooks/agent-guard`) and unique judgment/state APIs (`telos`, `assay`, `hillclimb`, `errata`, `upgrades`, `socrates`, `vera`, `replay`, `ledger`, `hypotheses`, `gauntlet`, `vigil`, `ask`). Dagu (`mypai-dagu-local` / `mypai-dagu-cron`) owns all scheduled hygiene, consolidation, evaluation, and **`hillclimb-local`** DAGs (`EVAL_CONCURRENCY=1`, `SECRET_CANARY_CASE_TIMEOUT_MS=180000`).
- **Vigil MyPAI adapters & Workflows v2:** Query Principal Gateway (`GET /v1/mypai`, `GET /v1/workflows/dags?prefix=lifeos-`) via `MYPAI_GATEWAY_TOKEN` without granting `mypai-pulse` Dagu write credentials. `Doctor.ts` recognizes local `:21080/healthz` Kokoro TTS when `ELEVENLABS_API_KEY` is absent.
- **Signed `State.ts` journal & `BioFeedback/SKILL.md`:** `src/omp-lifeos-overlay/LIFEOS/TOOLS/State.ts` implements the signed `±3` journal (`-3..-1, +1..+3`, zero refused) across the 13-dimension roster (`freshH: 18` / `staleH: 36`) and supports `--note <text>`, paired with canonical `src/omp-lifeos-overlay/skills/BioFeedback/SKILL.md`.
- **Operational tools (run inside `local-lifeos` / `session:lifeos-ops`):**

  - `bun ~/.claude/LIFEOS/TOOLS/StartupContext.ts sizes` — Audits byte/token footprint of the 4 startup prompt files (`CONSTITUTION.md`, `PRINCIPAL_IDENTITY.md`, `DA_IDENTITY.md`, `PREFERENCES.md`).
  - `bun ~/.claude/LIFEOS/REVIEW/Review.ts proofs` — Read-only proof-receipt verification (used by `config/workflows/dags/verify-local.yaml`).
  - **`hillclimb-local` (`config/workflows/dags/hillclimb-local.yaml`):** Runs bounded local `HillClimb.ts` experiments (`survey -> start --budget N -> exp/measure -> plateau -> close`) using baseline history from weekly `assay-evals.yaml` and submits winning held diffs as Gateway `AP-` approvals.

---

## 7. LifeOS Fresh Install & Upgrade Runbook

Canonical procedures for fresh provisioning and in-place upgrades of **MyPAI + LifeOS** (`~/.claude/LIFEOS`, proven on `v7.40.4 -> v8.761.0 -> v10.0.311.1`). For core-technology binary upgrades (`omp`, Strata, Dagu, `ggml`, Signal, `mypai-git`), see [Sandbox & Host Topology](sandbox-and-topology.md#7-core-technology-update-feature-integration-flow).

### Version Semantics

- **Distribution version:** GitHub release tag / `~/.claude/LIFEOS/VERSION` (4-part `Major.Minor.Feature.Patch` since v10).
- **Constitution / Algorithm:** `LIFEOS/CONSTITUTION.md` and `LIFEOS/ALGORITHM/LATEST`.
- **Skill frontmatter `version:`:** Individual component version.

### Mandatory v10 User-Config Invariants

- **`USER/CONFIG/PREFERENCES.md` (`subagentDigest` headings):** MUST contain `## Repo conventions`, `## Environment`, and `## Code invariants`, or `StartupContext.ts` fails with `DigestHeadingMissing`.
- **`USER/CONFIG/settings.user.json` (`MergeSettings` array rule):** MUST use `{ "__merge": "append", "values": [...] }` for all array keys; **never** hand-edit `~/.claude/settings.json` directly.
- **`USER_DATA_GITIGNORE`:** `src/omp-lifeos-overlay/skills/LifeOS/Tools/lib/DataHomeGitignore.ts` + `InstallEngine.ts` render `~/agent-private/lifeos/.gitignore` (`USER/`-prefixed stock v10 rules + `MYPAI_USER_DATA_EXTRA_RULES`, ignoring `.omp/`).
- **General invariants:** Setup before Interview; additive overlay only; `.toml` config for Pulse/LifeOS (never `.yaml`); migration ledger at `USER/CONFIG/migrations.json`.

### Fresh Install Procedure

1. **Models, sleep hook & 4 declarative sandboxes:**

    ```bash
    git clone --recursive https://github.com/wuxxin/mypai.git
    cd mypai
    ./bin/local-download active-models --dry-run
    ./bin/local-download active-models
    sudo ./bin/strata-sleep-hook install
    ./bin/sandbox-ctl scriptcopy
    ./bin/sandbox-ctl system sandbox-sudo.rules install
    ./bin/sandbox-ctl secret install
    ./bin/sandbox-ctl install local-inference --new-config-from .
    ./bin/sandbox-ctl install mypai --new-config-from .
    ./bin/sandbox-ctl install signal --new-config-from .
    ./bin/sandbox-ctl install syncthing --new-config-from .
    ```

    Optional GNOME mobile & unified top-bar integration: `gnome-extensions enable mypai@mypai && sudo pacman -S --needed gnome-shell-extension-gsconnect && gnome-extensions enable gsconnect@andyholmes.github.io && python3 -m mypai.desktop.gsconnect --check`.

2. **Verify `~/.claude -> ~/.omp` symlink & local private data home (no git remote):**

    ```bash
    mkdir -p "$HOME/.omp" "$HOME/agent-private/lifeos"
    [ -L "$HOME/.claude" ] || ln -sfn .omp "$HOME/.claude"
    ```

3. **Fetch, bootstrap & run `InstallAll.ts`:**

    ```bash
    VER="10.0.311.1"
    curl -L "https://api.github.com/repos/danielmiessler/LifeOS/tarball/v${VER}" -o "/tmp/lifeos-v${VER}.tar.gz"
    mkdir -p "/tmp/lifeos-v${VER}"
    tar -xzf "/tmp/lifeos-v${VER}.tar.gz" --strip-components=1 -C "/tmp/lifeos-v${VER}"
    cd "/tmp/lifeos-v${VER}/LifeOS"
    LIFEOS_NO_LAUNCH=1 LIFEOS_SKIP_ALIAS=1 bash install/install.sh
    cd "/tmp/lifeos-v${VER}/LifeOS/install/skills/LifeOS"
    LIFEOS_CONFIG_DIR="$HOME/agent-private/lifeos" \
      bun Tools/InstallAll.ts --yes --json --config-root ~/.claude \
      --decline-services com.lifeos.pulse,com.lifeos.pulse-menubar,com.lifeos.modelsync
    ```

4. **Wire & verify private data-home symlinks** (`skills/LifeOS/Tools/`, not `LIFEOS/TOOLS/`):

    ```bash
    bun ~/.claude/skills/LifeOS/Tools/LinkUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/ScaffoldUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/Migrate.ts --config-root ~/.claude --apply
    ls -ld ~/.claude/LIFEOS/USER ~/.claude/LIFEOS/MEMORY
    ```

    Confirm mandatory v10 invariants in `USER/CONFIG/{PREFERENCES.md,settings.user.json}` (optional secret hook: `bun ~/.claude/LIFEOS/TOOLS/Secrets.ts install-hook`).

5. **Apply MyPAI overlay, rebuild Pulse Observability export & verify:**

    ```bash
    ./bin/sandbox-ctl install mypai --new-config-from .
    cd "$HOME/.claude" && bun install
    bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --apply
    bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan
    cd ~/.claude/LIFEOS/PULSE/Observability && bun install && bun run export
    ```

    Remove `/tmp/lifeos-v${VER}*`, restart `mypai-pulse.service`, and run the verification suite below.

### In-Place Upgrade Procedure (Existing Host)

1. **Backup first (must pass `-h` to dereference `~/.claude -> ~/.omp`):**

    ```bash
    mkdir -p "$HOME/lifeos-update/backup"
    tar -hzcf "$HOME/lifeos-update/backup/claude-$(date +%F-%H%M).tar.gz" -C "$HOME" .claude
    ```

2. **Stage tarball, bootstrap & run `InstallAll.ts`:**

    ```bash
    curl -L "https://api.github.com/repos/danielmiessler/LifeOS/tarball/v<VER>" -o "/tmp/lifeos-v<VER>.tar.gz"
    mkdir -p "/tmp/lifeos-v<VER>"
    tar -xzf "/tmp/lifeos-v<VER>.tar.gz" --strip-components=1 -C "/tmp/lifeos-v<VER>"
    cd "/tmp/lifeos-v<VER>/LifeOS" && LIFEOS_NO_LAUNCH=1 LIFEOS_SKIP_ALIAS=1 bash install/install.sh
    cd "/tmp/lifeos-v<VER>/LifeOS/install/skills/LifeOS"
    LIFEOS_CONFIG_DIR="$HOME/agent-private/lifeos" \
      bun Tools/InstallAll.ts --yes --json --config-root ~/.claude \
      --decline-services com.lifeos.pulse,com.lifeos.pulse-menubar,com.lifeos.modelsync
    ```

    Inspect `USER/CONFIG/PREFERENCES.md` and `USER/CONFIG/settings.user.json` afterwards to confirm personal rules, the three `subagentDigest` headings, and `{ "__merge": "append", "values": [...] }` array rules survived intact.

3. **Restore data-home symlinks & re-apply `mypai` profile** (or upgrade via Gateway `POST /v1/system/upgrade` `target="mypai"`):

    ```bash
    bun ~/.claude/skills/LifeOS/Tools/LinkUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/ScaffoldUser.ts --config-root ~/.claude --config-dir "$HOME/agent-private/lifeos" --apply
    bun ~/.claude/skills/LifeOS/Tools/Migrate.ts --config-root ~/.claude --apply
    ./bin/sandbox-ctl install mypai --new-config-from .
    ```

4. **Regenerate canonical manifest, re-apply modular overlay & rebuild Pulse Observability:**

    ```bash
    bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --generate-manifest /tmp/lifeos-v<VER> --commit <sha>
    bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --apply
    bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan
    cd ~/.claude/LIFEOS/PULSE/Observability && bun install && bun run export
    bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check --stock /tmp/lifeos-v<VER>
    ```

    Use `lifeos-overlay.ts --capture <relpath...>` to pull intentional live edits back into `src/omp-lifeos-overlay/`. Update `src/omp-lifeos-overlay/MANIFEST.md` and delete `/tmp/lifeos-v<VER>*`.

5. **Restart `mypai-pulse.service` & run post-install verification:**

    ```bash
    curl -sf http://127.0.0.1:31337/healthz          # 200 only when Observability export is servable
    curl -sf http://127.0.0.1:31337/voice/health     # voice_system: "local-speech"
    bun ~/.claude/LIFEOS/TOOLS/Doctor.ts
    bun ~/.claude/LIFEOS/TOOLS/StartupContext.ts sizes
    bun src/omp-lifeos-overlay/tools/lifeos-diff.ts --check
    LIFEOS_OVERLAY_TEST_LIVE=1 make overlay-test
    make bridge-test && make bridge-smoke
    ```

---

## 8. Accepted Gaps & Related Docs

- **Accepted upstream gaps:** (1) `ConfigChange` has no `omp` event. *(Note: `omp v19.9.1` closed the prior `PermissionRequest` `tool_input` gap.)*
- **Related docs:** [Sandbox & Host Topology](sandbox-and-topology.md) · [Gateway & Work Board](gateway-and-board.md) · [Unified MCP & Execution Tiers](mcp-and-tiers.md) · [Operations & E2E](operations.md) · [History](history.md).
