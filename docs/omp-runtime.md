# Oh-My-Pi (`omp`) Runtime Integration & Extensions

Integration reference for how MyPAI configures, extends, and drives **Oh-My-Pi (`omp`)** (`submodules/aur-packages/oh-my-pi-git/src/oh-my-pi/`, `19.8.6+`). Upstream `omp` CLI basics are omitted; this page documents **MyPAI's canonical overlays, custom extensions, MCP isolation, `omp_rpc` embedding, Mnemopi wiring, Linux `seccomp` sandbox contract, and `daemon.sock` mesh telemetry**.

> For cross-harness invocation contracts across Interactive, Tier A (`claude-shim`/`codex-shim`), Tier B (`omp-call`/`agy-call`), and Tier C (`omp --mode rpc`/`agy acp`), see [Execution Tiers](execution-tiers.md).

---

## 1. MyPAI Configuration Layering (`omp/agent/`)

`mypai.yml` deploys canonical configs from `omp/agent/`, `src/omp-extensions/`, `skills/`, and `plugins/` into `~/.omp/agent/` (or consumes `/usr/share/mypai/` in AUR `mypai-git` mode):

- **Base coding config (`omp/agent/config.yml`):**

  - **Logical model role split:** Requests capability-aligned logical aliases (`chat`, `tiny`, `embedding`, `stt`, `tts`, `image`) resolved by `local-router` (`:21080`, telemetry header `X-MyPAI-Resolved-Model`). Routes `tiny`, `commit`, `widget`, and `judge` to `llama.cpp/tiny` (`:20081` iGPU `Vulkan0`), keeping `smol` (`scout`, `patcher`, `librarian`) on `llama.cpp/chat:low` and primary reasoning on `llama.cpp/chat` (`:20080` Strata).
  - **Shared MCP isolation (`omp/agent/mcp.json`):** `mcp.shared: true`, `mcp.idleStopMinutes: 15`; explicitly forwards `PEERS_ROLE` (default `limited`) and `MYPAI_CALLER_*` / `MYPAI_SESSION_*` to `peers` and `principal`, and `PEERS_ROLE` to `workflow`, so concurrent `omp` and `lifeos` sessions in the same `cwd` never share trust roles or attribution, while stateless `local-tools` stays shared.
  - **Guards & timeouts:** `toolInterceptor.enabled: true` (0 ms regex prefilter → `modelRoles.judge`), `bashInterceptor.patterns` (8 regex rules), `task.crossInstance: true`, `task.maxRecursionDepth: 2`, `eval.tools.enabled: true` (for `omp_rpc` loopback), `ask.timeout: 90` (for `PrincipalIoExtension.ts` `terminal_escalate` AFK routing through Gateway `DecisionEngine`), and `advisor.enabled: false`.
  - **Mnemopi memory:** `memory.backend: mnemopi`, `scoping: per-project-tagged`, `autoRetain: true`, `autoRecall: true`, `denseMinCosine: 0.5`, using local logical alias `embedding` (`:21080/v1` → `:20082` iGPU `Vulkan0`, zero local ONNX daemon).
- **LifeOS overlay (`omp/agent/lifeos-config.yml`):** Passed via `--config ~/.omp/agent/lifeos-config.yml` by `bin/lifeos` / `omp-call --local --lifeos` from any caller CWD. Enables `advisor.enabled: true` (`WATCHDOG.{md,yml}`), sets `memory.backend: off` (LifeOS owns `USER/MEMORY` + Harvest/Pulse), enables `skills.customDirectories: ["~/.omp/skills"]`, prepends 3 LifeOS `toolInterceptor` rules (`SubagentGitSandbox`, `ISAGate`, `KnowledgeWriteGuard`), and pins **all** `modelRoles` and `task.agentModelOverrides` to local `llama.cpp/chat` and `llama.cpp/tiny`.
- **Principal Chat RPC overlay (`omp/agent/principal-chat.yml`):** Layers over `lifeos-config.yml` via `--config-overlay` for `principal-chat`, disabling `advisor`, `tools.commands`, and `skills.enableSkillCommands: false` while enabling curated `includeSkills` (`mypai`, `sandbox-ctl`, `chat-history-recall`, `ExtractWisdom`, `FirstPrinciples`, `systematic-debugging`) for fast RPC turns (`120s` target, `300s` hard turn timeout, `16_384` thinking-char display cap).
- **Prompt SSOT (`omp/agent/prompts/`):** All Python LLM/judge/session system prompts live canonically under `omp/agent/prompts/` and are loaded fail-closed via `src/mypai/prompts.py` (`load_prompt_asset()` / `render_prompt_asset()`), including `judges/policy-judge.md` *(replaces retired `peer-controller.md`)*, `judges/review-judge.md`, `voice-assistant.md`, `dictation-cleanup.md`, `board-{privacy-classifier,planner,verifier}.md`, `signal-harvester.md`, `media-briefing.md`, `session-summary.md`, `principal-chat.md`, and `lifeos-ops.md`. See [Naming & Contracts SSOT](naming-and-contracts.md#8-prompt-ssot-ompagentprompts).
- **Two-layer persona composition (`COMMUNICATION_STYLE.md` + `PERSONA.local.md`):** Shared public communication style lives in `omp/agent/COMMUNICATION_STYLE.md`; `omp-call --local` composes `APPEND_SYSTEM.md` with local-only `0600` `~/.omp/agent/PERSONA.local.md` (projected by `ProjectPersona.ts`), while `--cloud`, `--ephemeral`, `--workflow`, `--lifeos`, and `--no-local-persona` never read `PERSONA.local.md`.

---

## 2. Custom Extensions, Agents, Skills & Commands

### Canonical TypeScript Extensions (`src/omp-extensions/`)

Deployed cleanly to `~/.omp/agent/extensions/` and verified offline via `make bridge-test` (`bun test`):

| Extension | Responsibility |
| :--- | :--- |
| `OmpHooksBridge.ts` | Translates `omp` lifecycle events into Claude-shaped LifeOS hooks (`~/.claude/settings.json`), maintains `~/.claude/lifeos-bridge-transcripts/<sid>.jsonl`, injects hook `additionalContext`, runs the 120 s `SessionTree.ts` reaper, and silences voice when `OMP_EPHEMERAL=1` |
| `PrincipalIoExtension.ts` | Routes headless approvals/asks to Gateway `:22085` immediately; escalates idle TTY approvals (`90 s`, first-answer-wins) and timed-out `ask` dialogs asynchronously with `origin_type: "terminal_escalate"` so Gateway `DecisionEngine` routes them per `config/gateway.yml` (default `human_only`, opt-in `policy-judge`); clears timers/abort controllers on `session_switch` / `session_shutdown` |
| `LoopGuard.ts` | Stateful mid-turn oscillation (`a-b-a-b`), failure hammering (`>= 5/8` with `>= 3` failed), and non-consecutive repeat detection |
| `EphemeralStatus.ts` | Displays `priv ⚡ no-hist` status indicator when `OMP_EPHEMERAL=1` (re-applied on `session_switch`) |

### Specialist Subagents, Shared Skills & Slash Commands

- **Specialist subagents (`omp/agent/agents/`):** `@orchestrator`, `@scout` (`@smol`, `mcp: []`), `@debugger` (`@slow`), `@reviewer` (`@slow`, `mcp: []`), `@security-reviewer` (`@slow`, `mcp: []`), `@task`, `@writer` (`@smol`), `@librarian` (`@smol`, `mcp: []`), `@designer`, `@patcher` (`@smol`).
- **Shared skills & plugins (`skills/`, `plugins/`):** Deployed to both `~/.omp/agent/` and `~/.gemini/config/` (`mypai`, `sandbox-ctl`, `academic-deep-research`, `last30days`, `arbor`, `geosphere`, `mantis-{threat-model,architecture,review,critic,advise}`, `review-work`, `systematic-debugging`, `archlinux-pkgbuild`, `lilac`, `openadapt`, `system-prompts`, `german`; plugins `android-cli-plugin`, `diagram-design-plugin`, `modern-web-guidance-plugin`). Local-only `omp/agent/skills/{local-pim,chat-history-recall}/SKILL.md` are **strictly `omp`-only** (never deployed to `~/.gemini/`).
- **Slash commands (`omp/agent/commands/`):** `/debug`, `/patch`, `/scout`, `/security-review`, `/source-review`, `/writer`, plus `/bridge-stats on|off`.

---

## 3. `omp_rpc` Python Integration (`src/mypai/rpc/process.py`)

Both Gateway's `NamedSessionManager` (`principal-chat`, `lifeos-ops`) and `PrincipalChatController` share `src/mypai/gateway/rpc_session_base.py` over `OmpRpcProcess` and `OmpRpcTransport` wrapping `omp_rpc` (`/usr/share/oh-my-pi/python/omp-rpc`):

- **Session title tracking (`PI_RPC_EMIT_TITLE=1`):** Captures `extension_ui_request` (`method="setTitle"`) frames into `session_title`, with read-only fallback to `$OMP_AGENT_DIR/history.db` `session_titles` (`read_omp_session_titles()`).
- **RPC approvals, forms & `searchSelect`:** `is_rpc_approval_select()` routes `approval: true` select prompts through `PrincipalRoutingEngine` and `DecisionEngine`, `form_bridge.py` handles `method="form"` dialogs via `MYPAI_RPC_FORM_BRIDGE=1`, and `RPC_UNHANDLED_DIALOG_METHODS` cancels unsupported interactive prompts (including `searchSelect`) cleanly so RPC turns never hang.
- **Bounded shutdown:** `OmpRpcTransport.shutdown_eof()` drains stdout to EOF and enforces `RPC_SHUTDOWN_DEADLINE_S = 25.0` (strictly under `omp`'s `30 s` shutdown deadline).
- **One-shot structured JSON (`policy-judge`):** `DecisionEngine`'s `tool_agent` runner invokes `omp-call --local --lifeos --ephemeral --silent --no-lifeos-prompt --tools read,grep,glob` configured under `decisions.judges.policy-judge` in `config/gateway.yml`, using `omp/agent/prompts/judges/policy-judge.md`.

---

## 4. Linux `seccomp` File-Change Tracking & Sandbox Requirements

`omp` tracks files modified by arbitrary external programs inside `bash` / `eval` via a Linux `SECCOMP_RET_USER_NOTIF` listener (`crates/shell/src/sys/spawn/unix/seccomp.rs`). Both `sandbox-ctl` engines (`systemd` and `bwrap`) satisfy all requirements out of the box:

- Keep `prctl(PR_SET_NO_NEW_PRIVS, 1)`, `seccomp`, `ioctl`, and `process_vm_readv(2)` unblocked (no `SystemCallFilter=` blocking them).
- Do **not** set `ProtectProc=noaccess` or `ProcSubset=pid` (manifests use `ProtectProc=invisible` so `/proc/<child_pid>/{cwd,fd}` stays readable).
- Keep host `kernel.yama.ptrace_scope <= 1` and avoid nesting an outer `SECCOMP_RET_USER_NOTIF` supervisor.

---

## 5. Agent Mesh (`daemon.sock`) Performance & Attribution

Shared mesh client `src/mypai/omp_mesh.py` connects to `~/.omp/run/daemon/daemon.sock` (v3 `agents/room`), used by `peers-mcp` and `mypai-gateway`:

- **Measured throughput (Strata `:20080`, `concurrency=1`):** Sync sequential `wait_reply=true` averaged **~5.9 s/msg**; async `wait_reply=false` bursts dispatched in **`< 1.0 s`** and returned replies within **146 ms** of each other (`~70 ms/msg` socket overhead; virtually 100% of latency is Strata generation).
- **Anti-spoofing & wake budgets:** `daemon.sock` stamps `fromPid` from the peer socket (`<fromPid>/<senderId>`), `irc-bridge.ts` escapes `<irc>` tags inside payloads, and `mesh-link.ts` enforces per-`fromPid` wake budgets.
