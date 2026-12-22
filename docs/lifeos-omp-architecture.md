# LifeOS on Oh-My-Pi (`omp`) on Linux — Architecture, Hooks Bridge & `claude-shim`

Authoritative reference on how **LifeOS** runs on **Oh-My-Pi (`omp`)** instead of Claude Code.

What `OmpHooksBridge.ts` and `PrincipalIoExtension.ts` shim, how `src/mypai/cli/claude_shim.py` (`bin/claude-shim`) keeps headless inference local, guard enforcement, and web verification.

---

## 1. Conceptual Model & Hook Registry Merge

- **Claude Code** natively reads `${CLAUDE_CONFIG_DIR}/settings.json`, executes hook commands (JSON stdin → JSON stdout), enforces permission rules, and writes a JSONL transcript.
- **`omp`** has no Claude Code code path. `~/.claude → ~/.omp` is a symlink so stock paths resolve and `DetectEnv` stays on the Claude Code registry path. `src/omp-extensions/OmpHooksBridge.ts` subscribes to the `omp` extension event bus and invokes registered `type: "command"` (`sh -c <command>`) and loopback-only `type: "http"` (`POST` JSON) hooks concurrently with Claude-shaped JSON payloads and per-hook `timeout` caps (30 s fallback).
- **Layered merge (`MergeSettings.ts`):** Live `~/.claude/settings.json` is `settings.system.json` (v10-managed, rewritten by `InstallAll`) ⊕ `LIFEOS/USER/CONFIG/settings.user.json`. `hooks`, `statusLine`, `spinnerVerbs`, and `spinnerTipsOverride` are **installer-owned keys**: a plain array replaces sibling arrays wholesale. Always use `{ "__merge": "append", "values": [...] }` for array keys in `USER/CONFIG/settings.user.json` (including `hooks`, `permissions.deny`, and `permissions.ask`), and never hand-edit `~/.claude/settings.json` directly or `MergeSettings` on `SessionStart` will refuse to overwrite it with a backport verification error.

---

## 2. `OmpHooksBridge.ts` Event Map & `PrincipalIoExtension.ts` Split

| Claude Code Event | `omp` Source Event | Fidelity & Behavior |
| :--- | :--- | :--- |
| `SessionStart` | `session_start` | Full; arms the 120 s in-sandbox `SessionTree.ts` reaper loop. |
| `UserPromptSubmit` | `message_start` (`role=user`) | Full; real submitted prompt text, identical-text re-emissions deduped, `session_clear` resets dedup + mirror state, live `transcript_path`. |
| `PreToolUse` | `tool_call` | Full; concurrent dispatch, `deny` wins over `ask`; `ask` routes via `isInteractiveSession(ctx)` (UI `confirm` in TTY, `requestPrincipalApproval()` when headless + principal routing enabled, else fail-closed deny). |
| `PostToolUse` / `PostToolUseFailure` | `tool_result` (`isError`) | Full; live `transcript_path`. `PostToolUseFailure` populates `error` (alongside `tool_response_error`) and `failure_kind` (`"policy_refusal"` with `[policy-refusal]` prefix vs `"tool_error"`), preventing `"unknown error"` masking in `EventLogger.hook.ts`. |
| `Stop` | `session_stop` | Full; live `transcript_path`, real `stop_hook_active` forwarding, and blocking continuation support (`{ decision: "block", reason }` / `{ continue: true, additionalContext }` in `omp >= 19.4.x`). Fires once when a main-agent turn settles. `OMP_VOICE=0` drops `VoiceCompletion.hook.ts`. |
| `SessionEnd` | `session_shutdown` | Full; final `transcript_path`. |
| `PermissionRequest` | `tool_approval_requested` | Tab stamp (`TabState`). `tool_input` has no field in `ToolApprovalRequestedEvent` (falls back to tool name). |
| `Notification(permission_prompt)` | **Suppressed (Fix A)** | `omp >= 18.20` natively reports dialogs as `blocked`; suppressing avoids double-stamping. |
| `StopFailure` | Synthesized on non-zero `Stop` exit | Extra vs. upstream; drives `EventLogger` and `TabState` ❌ stamp. |
| `ConfigChange` | **None (accepted gap)** | `omp` has no settings-change extension event (`mode_changed` is harness mode only). |

### Key Bridge Features & `PrincipalIoExtension.ts` Behavior

- **Incremental append-only transcript mirror:** `syncTranscriptMirror()` converts `ctx.sessionManager.getBranch()` into Claude Code JSONL (`toolCall` → `tool_use` with `TOOL_UP` PascalCase mapping; `toolResult` → `user` `tool_result` paired by `tool_use_id`) under `~/.claude/lifeos-bridge-transcripts/<sid>.jsonl` (shared across sandboxes via `~/.claude → ~/.omp`, overridable with `OMP_BRIDGE_TRANSCRIPT_DIR`; never `/tmp`, which is sandbox-private). Growing branches append only new entries in O(delta); `/rewind`, `/clear`, or branch switches trigger a clean rewrite. Every event (`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `SessionEnd`) receives a valid `transcript_path`.
- **Per-session `session_id` & `session_title` resolution:** Headless `claude-shim` (`claude_shim.py`) runs export a fresh uuid4 via `OMP_SESSION_ID`. Interactive `omp` sessions resolve `session_id` from `ctx.sessionManager.getSessionId()` (falling back to `ctx.sessionId` / `MYPAI_SESSION_ID`), isolating parallel interactive terminals while preserving state across `omp --resume`, and resolve `session_title` via `pi.getSessionName()` (falling back to `ctx.sessionManager.getSessionName()` / `MYPAI_SESSION_TITLE`). `PrincipalIoExtension.ts` forwards both `session_id` and `session_title` in request bodies and `X-MyPAI-Session-Id` / `X-MyPAI-Session-Title` headers across approvals, asks, and notifications (including `session_stop`).
- **Headless `PreToolUse` `"ask"` handling (`OmpHooksBridge.ts`, Phase 6 M7):** Uses `isInteractiveSession(ctx)` (checking `MYPAI_PRINCIPAL_MODE`, `ctx.hasUI`, `ctx.ui.confirm`, and `process.stdout.isTTY`) instead of relying solely on `ui?.ui?.confirm`. Interactive TTY sessions confirm via `ui.ui.confirm`; non-interactive / RPC / background sessions route `"ask"` decisions to `requestPrincipalApproval()` when `isPrincipalRoutingEnabled()` is true, and otherwise fail closed with `block: true` (`ask denied (headless)`).
- **Loopback-only `type: "http"` hook dispatch (`OmpHooksBridge.ts`, Phase 15):** Recognizes `type: "http"` entries (`url`, optional `timeout` in seconds) alongside `type: "command"` in `<configRoot>/settings.json`, wiring LifeOS v10 Pulse HTTP guards (`PreToolUse`: `Skill` → `http://localhost:31337/hooks/skill-guard`, `Agent` → `http://localhost:31337/hooks/agent-guard`):

  - **Strict loopback-only URL guard (SSRF protection) & Pulse Bearer auth:** `isAllowedLoopbackHookUrl()` accepts only `http:` URLs whose hostname is in `{"127.0.0.1", "localhost", "::1", "[::1]"}` with no embedded credentials, and dispatches with `redirect: "manual"`. Any non-loopback or invalid URL is rejected at registry-load time with an `http_hook_rejected` audit warning and is never fetched. For loopback URLs matching `PULSE_PORT` (default `31337`), `runHttpHook()` automatically attaches `Authorization: Bearer <token>` from `PULSE_AUTH_TOKEN` or `$LIFEOS_DIR/USER/MEMORY/STATE/pulse-auth.token` (readable only inside local LifeOS sandboxes where `~/agent-private/lifeos` is mounted).
  - **Shared parser & fail-open isolation:** Dispatches concurrently with command hooks via `POST` (`Content-Type: application/json`, `AbortSignal.timeout(timeoutMs)`), parses HTTP `2xx` JSON bodies through the exact same Claude hook output parser (`permissionDecision`, `additionalContext`, `decision: "block"`, `continue: true`), and logs non-`2xx`, redirect, timeout, or connection-refused responses cleanly to the audit log while failing open without crashing the session.

- **Context injection:** Hook `additionalContext` is queued and injected as a system message via `pi.on("context")` before the next model call.
- **Zero-context session stats rows:** Emits a registry-load row and one per-prompt counter row (`tools/blocked/ctx/voice`), flushed at the `agent_end` boundary via `pi.sendMessage(..., { excludeFromContext: true })` (zero model context cost on `omp >= 19.0.0`). Hidden by default; toggle with `/bridge-stats on|off` or start visible via `OMP_BRIDGE_STATS=1`.
- **In-sandbox `SessionTree.ts` reaper:** Runs every 120 s via `ctx.setInterval`, feeding `ctx.getAsyncJobSnapshot()` to `LIFEOS/TOOLS/SessionTree.ts snapshot` so `PI_SESSION_ID`-tagged work processes are reaped inside the owning sandbox and `MEMORY/STATE/session-tree/<id>.json` stays fresh for Vigil.
- **`PrincipalIoExtension.ts` split, interactive escalation & fail-closed guarantees (`src/omp-extensions/PrincipalIoExtension.ts`):** Routes Principal I/O cleanly outside `OmpHooksBridge.ts` (while `OmpHooksBridge.ts` handles LifeOS `PermissionRequest` & `PostToolUseFailure` hooks):

  - **Interactive TTY sessions & inactivity escalation (`MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS`):** Interactive TTY sessions keep native TUI approvals and `ask` dialogs responsive immediately, with configurable inactivity escalation (`MYPAI_TERMINAL_IDLE_ESCALATE_SECONDS`, default `90` s; `0` disables):

    - **Tool approvals (`tool_approval_requested`):** When `answerable === true` and `ctx.resolveToolApproval` is present, `PrincipalIoExtension.ts` starts a `90 s` timer; if unanswered, it escalates to `:22085/v1/approvals` (`mode: "interactive_escalate"`) and calls `ctx.resolveToolApproval(approvalId, "once" | "deny")` on completion. **`First answer wins`:** answering in the TTY first triggers `tool_approval_resolved` (or `AbortSignal`) and cancels the timer / aborts the HTTP wait; answering via Desktop/Signal first resolves the TUI dialog cleanly.
    - **`ask` prompts (`ask.timeout: 90` + `tool_result`):** `omp/agent/config.yml` sets `ask.timeout: 90` so unanswered TUI `ask` dialogs time out cleanly. `PrincipalIoExtension.ts` records `ask` / `AskUserQuestion` inputs on `tool_call` (`interactiveAskInputs`) and, when `tool_result` reports `details.timedOut === true`, launches `requestPrincipalAsk()` asynchronously in the background (returning immediately so `tool_result`'s 30 s handler deadline is never blocked) and injects the principal's reply via `pi.sendUserMessage(..., { deliverAs: "followUp" })`.

  - **Non-interactive / RPC / background sessions:** Routes notifications, tool approvals (`/v1/approvals`), and `ask` tool prompts (`/v1/asks`) through `:22085` immediately (`idleSeconds = 0`). On `ask` responses, `tool_call` fails closed (`block: true`) if the gateway is unreachable (`null`) or if the ask is `parked` / `async_follow_up: true` (instructing the headless branch to pause rather than spin-wait). On `session_switch`, `session_shutdown`, and `tool_approval_resolved`, all tracked `pendingApprovals` timers and `AbortController`s (`pendingApprovals`, `pendingAskEscalations`, `interactiveAskInputs`) are aborted and cleared cleanly.
  - **Opt-out / ephemeral safety:** Disabled entirely when `MYPAI_PRINCIPAL_ROUTING=0` (exported by `bin/omp-call --silent|--ephemeral|--workflow` and `bin/agy-call --silent|--ephemeral|--workflow`) or `OMP_EPHEMERAL=1`.
- **`session_switch` cleanup & re-registration (`omp >= 19.4.10`):** Because extension widgets and conversation-scoped state reset across `/new`, `/resume`, and `/fork`, all four extensions handle `session_switch` explicitly:

  - `EphemeralStatus.ts` (`src/omp-extensions/EphemeralStatus.ts`) re-applies the `priv ⚡ no-hist` status badge (`ctx.ui.setStatus("ephemeral", ...)`) when `OMP_EPHEMERAL=1`.
  - `LoopGuard.ts` (`src/omp-extensions/LoopGuard.ts`) clears its sliding `window`, `alerted`, counters, `pending`, and `queued` steer state on both `session_switch` and `session_clear`.
  - `OmpHooksBridge.ts` (`src/omp-extensions/OmpHooksBridge.ts`) resets `lastUserPrompt`, `pendingContext`, `mirrorState`, turn counters, and `liveSessionId`, and clears/re-arms the `SessionTree.ts` `sweepTimer` for the new `ctx`.
  - `PrincipalIoExtension.ts` (`src/omp-extensions/PrincipalIoExtension.ts`) runs `clearAllPending()` to cancel timers and abort in-flight approval/ask escalations.

- **Zero-fork RPC `--config-overlay` profile:** `omp/agent/principal-chat.yml` layers on top of `omp/agent/lifeos-config.yml` via `bin/lifeos --config-overlay`, disabling `advisor`, `tools.commands`, and skill-command serialization (`skills.enableSkillCommands: false`) while enabling curated on-demand `includeSkills: [...]` for fast native-JSON-schema RPC turns with local-only model pinning. (`peer-controller` runs outside `sessions[]` as a stateless one-shot `omp-call --local --lifeos --ephemeral` subprocess configured under `routing.controller:` in `config/gateway.yml`.)
- **Signed `State.ts` / `StateLog` mood & sleep-quality dimension (`SC`):** `src/omp-lifeos-overlay/LIFEOS/TOOLS/State.ts` implements the unified signed `±3` journal (`-3..-1, +1..+3`, zero refused) across the 13-dimension `StateLog` mood-tracking roster (`12` Evening dimensions in 3×4 blocks + `SC` `sleep quality` & `E` in `MorningReview.md`, aligned with `State.ts` `MOOD_COLUMNS` and `freshH: 18` / `staleH: 36`) and supports `--note <text>` for verbatim notes without `parseEntries()` re-tokenization. Principal Gateway's Hybrid Zero-LLM Mood Review (`MoodReviewEngine`) executes `bun <state_tool_path> log <code±N> [--note <text>] | reset | mood-md` atomically on review submit.
- **Pulse kernel-isolated auth, Vigil MyPAI adapters, Workflows v2 & `Doctor.ts` voice probe:** `src/omp-lifeos-overlay/LIFEOS/PULSE/lib/pulse-auth.ts` protects all non-`/healthz` routes on Pulse (`:31337`) behind a `0600` private token (`$LIFEOS_DIR/USER/MEMORY/STATE/pulse-auth.token`, kernel-unmounted in cloud sandboxes → HTTP `401`) plus HMAC `HttpOnly; SameSite=Strict` `/auth/login` browser cookie auth. Vigil adapters (`services`, `services_exit`, `workflows`) and Pulse Workflows v2 (`lifeos-*` read-only) query Principal Gateway (`GET /v1/mypai` and `GET /v1/workflows/dags?prefix=lifeos-`) using `PRINCIPAL_GATEWAY_TOKEN` without granting `mypai-pulse` Dagu write credentials, and `Doctor.ts` recognizes local `:21080/healthz` Kokoro TTS when `ELEVENLABS_API_KEY` is absent.
- **Config & logging env vars:**

  - `LIFEOS_CONFIG_ROOT` (default `~/.claude`), `LIFEOS_DIR` (payload `~/.claude/LIFEOS`), `OMP_BRIDGE_DISABLE=1` (`1|true|yes|on`) or `OMP_BRIDGE_SETTINGS` (`/dev/null`, `none`, or `off`) to disable completely (non-LifeOS `omp-call --ephemeral` runs export `OMP_BRIDGE_DISABLE=1` automatically).
  - `PromptProcessing.hook.ts` receives `LIFEOS_TOOLS_MODEL_EFFORT=off` from `runHook()` so per-prompt tab/session naming completes in ~2.3 s via `claude-shim`'s direct fast-path without burning Strata reasoning tokens.
  - Audit logs are silent by default (clean TUI): `OMP_BRIDGE_STDERR=1` for journald capture, `OMP_BRIDGE_LOG=<path>` for JSONL file logging.

- **Verification:** `make bridge-test` (hermetic Bun unit tests in `src/omp-extensions/tests/OmpHooksBridge.test.ts` & `PrincipalIoExtension.test.ts`), `make overlay-test`, and `make bridge-smoke`.

---

## 3. `claude-shim` (`bin/claude-shim`)

Installed to `~/.local/bin/claude` by `mypai.yml`. Intercepts every headless `claude` subprocess spawned by LifeOS (`Inference.ts`, `PULSE/lib.ts`, `AgentJob.ts`, `HarvestExecutor.ts`, `MemoryReviewer.ts`, `RELAY/bridge/session.ts`):

- **Direct loopback router fast-path (`LIFEOS_CLAUDE_SHIM_DIRECT=1`, default):** Tool-less (`--tools none`/`""` or omitted), bridge-less, image-less calls POST directly to loopback `local-router` (`http://127.0.0.1:21080/v1/chat/completions`, `ProxyHandler({})`, `X-Client-Id: lifeos`), skipping `omp -p` startup and its ~350-token workspace boilerplate (eliminating `<tool_call>` hallucinations on `local-tiny` `nanbeige4.3-3b`, cutting simple calls from ~15–19 s to ~0.7 s). When `target_effort == "off"`, both `reasoning_budget: 0` and `chat_template_kwargs: {"enable_thinking": false}` are sent so both `local-tiny` and Strata disable reasoning. Calls requiring tools, `LIFEOS_BRIDGE=1`, or image attachments route to `omp -p --mode=json --profile=isolated --no-session`.
- **Data-safety invariant:** Ignores `--model`/`-m` tier names (`haiku`, `sonnet`, `opus`, `fable`, `claude-*`) and forces `$LIFEOS_TOOLS_MODEL_NAME` (`llama.cpp/qwen3.8-flash-next`, or `$LIFEOS_TOOLS_HAIKU_MODEL` for tool-less `haiku`-tier calls via `local-tiny` `:20081`). Compatible with LifeOS's Anthropic credential scrubbing — zero cloud billing or personal-context leakage.
- **Contracts supported:** `--output-format <json|text|stream-json>`, `--input-format <text|stream-json>` (including inline base64 image blocks), `--max-tokens`, `--temperature`, `--timeout`, `--version` (`1.0.0 (claude-shim omp backend)`), `SIGTERM`/`SIGINT` handling with guaranteed `TurnTelemetry` `cancelled` finalization, and accurate HTTP error status classification (`400`/`404`/`5xx`).
- **Bridge opt-in (`LIFEOS_BRIDGE=1`):** Isolated shim calls run with the hooks bridge **off** by default (so judges and Pulse text jobs pay zero hook overhead). Durable-work callers (`AgentJob`, `HarvestExecutor`, `MemoryReviewer`) opt in with `LIFEOS_BRIDGE=1`, which appends `-e ~/.omp/agent/extensions/OmpHooksBridge.ts` and exports a per-child uuid4 `OMP_SESSION_ID`.
- **`omp 19.1.0` RPC `ask` change:** Unaffected because `claude-shim.py` uses `--mode=json`, not `--mode=rpc`.

---

## 4. Guard Enforcement & Web Verification

### Guard Enforcement Map (3-Layer Native `omp` Stack)

- **Layer 1 — Pre-Tool (blocking before mutation):**

  - `omp` built-in critical-command refusals (`CRITICAL_BASH_PATTERNS`), `bashInterceptor.patterns` (8 bash redirect regexes in `omp/agent/config.yml`), `edit.enforceSeenLines`, `secrets.enabled` SIMD redaction, and `PreToolUse` hooks via `OmpHooksBridge`.
  - **`toolInterceptor.enabled: true`** (`19.4.1+`, hybrid 0 ms regex prefilter → local `modelRoles.judge` LLM only on match): 6 explicit global `eval` steering rules in `omp/agent/config.yml`, plus 3 LifeOS-specific rules prepended in `omp/agent/lifeos-config.yml` (`SubagentGitSandbox` Linux replacement covering `bash`/`write`/`edit`/`eval`/`github`, pre-write `ISAGate` for `phase: complete`, and pre-write `KnowledgeWriteGuard` for `MEMORY/KNOWLEDGE/<Type>/<slug>.md`).

- **Layer 2 — Mid-Turn (stateful loop detection):** `src/omp-extensions/LoopGuard.ts` (a-b-a-b oscillation, failure hammering ≥5/8 with ≥3 failed, non-consecutive exact repeats; `wait` exempt) + built-in `toolCallLoopGuard`.
- **Layer 3 — Post-Turn (whole-turn verification):** `advisor.enabled: true` in `omp/agent/lifeos-config.yml` activates `~/.omp/agent/WATCHDOG.md` + `~/.omp/agent/WATCHDOG.yml` (`EvidenceClaims`) on local `modelRoles.advisor` (zero cloud calls; wakes the agent for a recovery turn on `concern`; base `omp/agent/config.yml` keeps `advisor.enabled: false`).
- **Intentionally absent:** Claude Code's 167 allow / 86 deny rules in `settings.json` are decorative; `bash.patterns` approval globs were deliberately removed (2026-11-16, too many false positives); `tools.restrictedFolders` stays unset by decision.
- **StopGates (`StopGates.hook.ts` v1.3.3):** `omp`'s `agent_end` cannot block completion, so `IsaCodeSyncGate` & `VerificationGate` (replaced by `WATCHDOG` advisor), `ISAGate` (replaced pre-write by `toolInterceptor`), and `DeployRegistrationGate` & `IsaDeployMarkerGate` (Cloudflare Workers-only) are retired from `GATES`; only `FormatGate` and `ISAFoldGate` remain for telemetry.

### Web Verification (Interceptor Replacement)

Stock LifeOS's macOS-only **Interceptor** is replaced by:

1. **`omp` internal `browser` tool** (`eval` `browser` namespace / `browser` tool command) — full DOM, interaction, console/network, `screenshot()`, `diffScreenshot()`, `pdf()`, and device emulation.
2. **Chrome Native Messaging Host (`omp 19.1.0+`)** — `omp browser-relay install` writes `~/.omp/browser-relay/extension/` + Chrome `NativeMessagingHosts` manifests and auto-syncs in place on upgrades, giving turnkey logged-in real-Chrome tab control on Linux. Our Arch package (`oh-my-pi-git`) externalizes the zstd extension bundle to `/usr/share/oh-my-pi/browser-relay-extension.json.zst` (out of the `omp` binary) via `external-relay-extension-for-aur.patch`.

---

## 5. LifeOS v10 Operational Contract & Tools

- **Explicit "wired = enabled" contract (`LIFEOS_CONFIG.toml` + Dagu / Pulse):** Every subsystem enabled in `LIFEOS_CONFIG.toml` must have an explicit, active execution path on this host (and unused macOS/cloud-only subsystems stay explicitly disabled rather than silently failing). Specifically:

  - **Pulse (`mypai-pulse`, `:31337`)** owns live local HTTP guard hooks (`hooks = true` → `/hooks/skill-guard` and `/hooks/agent-guard`, now wired end-to-end via `OmpHooksBridge.ts` `type: "http"` dispatch) and lightweight in-sandbox state monitors.
  - **Dagu (`mypai-dagu-local` / `mypai-dagu-cron`)** owns scheduled LifeOS hygiene, consolidation, mood-trigger (`evening-review.yaml` calling zero-LLM `POST /v1/mood/reviews/trigger`), and evaluation DAGs (`lifeos-memory-consolidation.yaml`, `lifeos-security-hygiene.yaml`, `assay-evals.yaml`), with `EVAL_CONCURRENCY=1` exported so `EvalRunner.ts` and `SecretCanary.ts` serialize cleanly against single-slot Strata (`:20080`) without starving tail cases past `SECRET_CANARY_CASE_TIMEOUT_MS` (default `240000` ms).
  - **Zero implicit magic:** `src/omp-lifeos-overlay/skills/Assay/Tools/EvalRunner.ts` keeps upstream's default concurrency of `8` when `EVAL_CONCURRENCY` is unset, and `SecretCanary.ts` keeps its `240000` ms default unless `SECRET_CANARY_CASE_TIMEOUT_MS` is explicitly set.

- **Available LifeOS v10 operational tools (run inside `local-lifeos` / `session:lifeos-ops`):**

  - `bun ~/.claude/LIFEOS/TOOLS/StartupContext.ts sizes` — Audits the exact byte/token footprint of the 4 startup prompt files (`CONSTITUTION.md`, `PRINCIPAL_IDENTITY.md`, `DA_IDENTITY.md`, `PREFERENCES.md`) to keep interactive context lean.
  - `bun ~/.claude/LIFEOS/REVIEW/Review.ts prove` — Runs LifeOS's proof-receipt verification checks against recorded Assay receipts and ISA/intent criteria.
  - **`HillClimb` (unlocked by `assay-evals`):** Uses the persisted per-suite baseline history under `LIFEOS/MEMORY/STATE/Evals-Results/` generated by weekly `assay-evals.yaml` runs to survey capability suites and guide evidence-backed prompt/config hill-climbing.

---

## 6. Remaining Accepted Gaps & History

- **Accepted gaps:** (1) `ConfigChange` has no `omp` event; (2) `PermissionRequest` lacks `tool_input` (`ToolApprovalRequestedEvent` omits it).
- **Closed gaps & harness history:** Mid-turn `transcript_path`, `session_id` isolation, blocking `session_stop`, `tool_approval_resolved` clearing, and the `omp` `18.20 → 19.4.x` upgrade history are summarized in [History and Decisions](history.md).
