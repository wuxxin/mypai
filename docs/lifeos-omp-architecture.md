# LifeOS on Oh-My-Pi (`omp`) on Linux — Architecture, Hooks Bridge & `claude-shim`

Authoritative reference on how **LifeOS** runs on **Oh-My-Pi (`omp`)** instead of Claude Code.

What `OmpHooksBridge.ts` shims, how `bin/claude-shim.py` keeps headless inference local, guard enforcement, web verification and the harness-delta record.

---

## 1. Conceptual Model & Hook Registry Merge

- **Claude Code** natively reads `${CLAUDE_CONFIG_DIR}/settings.json`, executes hook commands (JSON stdin → JSON stdout), enforces permission rules, and writes a JSONL transcript.
- **`omp`** has no Claude Code code path. `~/.claude → ~/.omp` is a symlink so stock paths resolve and `DetectEnv` stays on the Claude Code registry path. [`omp/agent/extensions/OmpHooksBridge.ts`](../omp/agent/extensions/OmpHooksBridge.ts) subscribes to the `omp` extension event bus and invokes each registered hook command (`sh -c <command>`) concurrently with Claude-shaped JSON payloads and per-hook `timeout` caps (30 s fallback).
- **Layered merge (`MergeSettings.ts`):** Live `~/.claude/settings.json` is `settings.system.json` (v8-managed, rewritten by `InstallAll`) ⊕ `LIFEOS/USER/CONFIG/settings.user.json`. `hooks`, `statusLine`, `spinnerVerbs`, and `spinnerTipsOverride` are **installer-owned keys**: a plain array under `.hooks` replaces sibling arrays wholesale. Always add personal hooks at the user layer as `{ "__merge": "append", "values": [...] }`.

---

## 2. `OmpHooksBridge.ts` Event Map & Mechanics

| Claude Code Event | `omp` Source Event | Fidelity & Behavior |
| :--- | :--- | :--- |
| `SessionStart` | `session_start` | Full; arms the 120 s in-sandbox `SessionTree.ts` reaper loop. |
| `UserPromptSubmit` | `message_start` (`role=user`) | Full; real submitted prompt text, identical-text re-emissions deduped, `session_clear` resets dedup + mirror state, live `transcript_path`. |
| `PreToolUse` | `tool_call` | Full; concurrent dispatch, `deny` wins over `ask`, `ask` → UI confirm (fail-closed headless), live `transcript_path`. |
| `PostToolUse` / `PostToolUseFailure` | `tool_result` (`isError`) | Full; live `transcript_path`. |
| `Stop` | `session_stop` | Full; live `transcript_path`, real `stop_hook_active` forwarding, and blocking continuation support (`{ decision: "block", reason }` / `{ continue: true, additionalContext }` in `omp >= 19.4.x`). Fires once when a main-agent turn settles (replacing the earlier `agent_end` mapping which could not block turns). `OMP_VOICE=0` drops `VoiceCompletion.hook.ts`. |
| `SessionEnd` | `session_shutdown` | Full; final `transcript_path`. |
| `PermissionRequest` | `tool_approval_requested` | Tab stamp (`TabState`). `tool_input` has no field in `ToolApprovalRequestedEvent` (falls back to tool name). |
| `Notification(permission_prompt)` | **Suppressed (Fix A)** | `omp >= 18.20` natively reports dialogs as `blocked`; suppressing avoids double-stamping. |
| `StopFailure` | Synthesized on non-zero `Stop` exit | Extra vs. upstream; drives `EventLogger` and `TabState` ❌ stamp. |
| `ConfigChange` | **None (accepted gap)** | `omp` has no settings-change extension event (`mode_changed` is harness mode only). |

### Key Bridge Features & `PrincipalIoExtension.ts` Split

- **Incremental append-only transcript mirror:** `syncTranscriptMirror()` converts `ctx.sessionManager.getBranch()` into Claude Code JSONL (`toolCall` → `tool_use` with `TOOL_UP` PascalCase mapping; `toolResult` → `user` `tool_result` paired by `tool_use_id`) under `~/.claude/lifeos-bridge-transcripts/<sid>.jsonl` (shared across sandboxes via `~/.claude → ~/.omp`, overridable with `OMP_BRIDGE_TRANSCRIPT_DIR`; never `/tmp`, which is sandbox-private). Growing branches append only new entries in O(delta); `/rewind`, `/clear`, or branch switches trigger a clean rewrite. Every event (`UserPromptSubmit`, `PreToolUse`, `PostToolUse`, `Stop`, `SessionEnd`) now receives a valid `transcript_path`.
- **Per-session `session_id` resolution:** Headless `claude-shim.py` runs export a fresh uuid4 via `OMP_SESSION_ID`. Interactive `omp` sessions resolve their live `ctx.sessionManager.getSessionId()` (isolating parallel interactive terminals while preserving state across `omp --resume`), falling back to `"omp"` only when neither is available.
- **Context injection:** Hook `additionalContext` is queued and injected as a system message via `pi.on("context")` before the next model call.
- **Zero-context session stats rows:** Emits a registry-load row and one per-prompt counter row (`tools/blocked/ctx/voice`), flushed at the `agent_end` boundary so the voice column reflects the real Stop dispatch, via `pi.sendMessage(..., { excludeFromContext: true })` (zero model context cost on `omp >= 19.0.0`). Hidden by default; toggle with `/bridge-stats on|off` or start visible via `OMP_BRIDGE_STATS=1`.
- **In-sandbox `SessionTree.ts` reaper:** Runs every 120 s via `ctx.setInterval`, feeding `ctx.getAsyncJobSnapshot()` to `LIFEOS/TOOLS/SessionTree.ts snapshot` so `PI_SESSION_ID`-tagged work processes are reaped inside the owning sandbox and `MEMORY/STATE/session-tree/<id>.json` stays fresh for Vigil.
- **`PrincipalIoExtension.ts` split (Phase 5 M3):** Principal I/O routing lives in [`omp/agent/extensions/PrincipalIoExtension.ts`](../omp/agent/extensions/PrincipalIoExtension.ts) (while `OmpHooksBridge.ts` strictly handles LifeOS `PermissionRequest` & `PostToolUseFailure` hooks):

  - **Interactive TTY sessions:** Notifications only (`principal_notify` / opt-in `MYPAI_PRINCIPAL_NOTIFY_ON_STOP=1`), leaving native TUI approvals and `ask` dialogs completely untouched.
  - **Non-interactive / RPC / background sessions:** Routes notifications, tool approvals (`/v1/approvals`), and `ask` tool prompts (`/v1/asks`, honoring `PARKED` `async_follow_up` suspension) through `:22085` (visible in the read-only Control Plane Web UI at `http://127.0.0.1:22085/ui`).
  - **Opt-out / ephemeral safety:** Disabled entirely when `MYPAI_PRINCIPAL_ROUTING=0` (exported by `bin/ephemeral-{omp,lifeos,agy}`) or `OMP_EPHEMERAL=1`.

- **Zero-fork RPC `--config-overlay` profile:** [`omp/agent/principal-chat.yml`](../omp/agent/principal-chat.yml) layers on top of [`omp/agent/lifeos-config.yml`](../omp/agent/lifeos-config.yml) via `bin/lifeos --config-overlay`, disabling `advisor`, `tools.commands`, and skill-command serialization (`skills.enableSkillCommands: false`) while enabling curated on-demand `includeSkills: [...]` for fast native-JSON-schema RPC turns with local-only model pinning (`omp/agent/peer-controller.yml` was retired in Phase 6 M3 when `peer-controller` moved to stateless one-shot `omp-call --local --lifeos --ephemeral` under `routing.controller:` in `config/gateway.yml`).
- **Config & logging env vars:**

  - `LIFEOS_CONFIG_ROOT` (default `~/.claude`), `LIFEOS_DIR` (payload `~/.claude/LIFEOS`), `OMP_BRIDGE_SETTINGS` (pass `/dev/null`, `none`, or `off` to disable completely).
  - Audit logs are silent by default (clean TUI): `OMP_BRIDGE_STDERR=1` for journald capture, `OMP_BRIDGE_LOG=<path>` for JSONL file logging.

- **Verification:** `make bridge-test` (hermetic Bun unit tests in `omp/agent/extensions/tests/OmpHooksBridge.test.ts` & `PrincipalIoExtension.test.ts`) and `make bridge-smoke`.

---

## 3. `claude-shim` (`bin/claude-shim.py`)

Installed to `~/.local/bin/claude` by [`mypai.yml`](../mypai.yml). Intercepts every headless `claude` subprocess spawned by LifeOS (`Inference.ts`, `PULSE/lib.ts`, `AgentJob.ts`, `HarvestExecutor.ts`, `MemoryReviewer.ts`, `RELAY/bridge/session.ts`) and routes it to `omp -p --mode=json --profile=isolated --no-session`:

- **Data-safety invariant:** Ignores `--model`/`-m` tier names (`haiku`, `sonnet`, `opus`, `fable`, `claude-*`) and forces `$LIFEOS_TOOLS_MODEL_NAME` (`llama.cpp/qwen3.8-flash-next` via `local-router` `:21080`). Compatible with LifeOS's Anthropic credential scrubbing — zero cloud billing or personal-context leakage.
- **Contracts supported:** `--output-format <json|text|stream-json>`, `--input-format <text|stream-json>` (including inline base64 image blocks), `--version` (`1.0.0 (claude-shim omp backend)`), `SIGTERM`/`SIGINT` forwarding with 2 s `SIGKILL` fallback.
- **Bridge opt-in (`LIFEOS_BRIDGE=1`):** Isolated shim calls run with the hooks bridge **off** by default (so judges and Pulse text jobs pay zero hook overhead). Durable-work callers (`AgentJob`, `HarvestExecutor`, `MemoryReviewer`) opt in with `LIFEOS_BRIDGE=1`, which appends `-e ~/.omp/agent/extensions/OmpHooksBridge.ts` and exports a per-child uuid4 `OMP_SESSION_ID`.
- **`omp 19.1.0` RPC `ask` change:** Unaffected because `claude-shim.py` uses `--mode=json`, not `--mode=rpc`.

---

## 4. Guard Enforcement & Web Verification

### Guard Enforcement Map (3-Layer Native `omp` Stack)
- **Layer 1 — Pre-Tool (blocking before mutation):**
  - `omp` built-in critical-command refusals (`CRITICAL_BASH_PATTERNS`), `bashInterceptor.patterns` (8 bash redirect regexes in `omp/agent/config.yml`), `edit.enforceSeenLines`, `secrets.enabled` SIMD redaction, and `PreToolUse` hooks via `OmpHooksBridge`.
  - **`toolInterceptor.enabled: true`** (`19.4.1+`, hybrid 0 ms regex prefilter → local `modelRoles.judge` LLM only on match): 6 explicit global `eval` steering rules in `omp/agent/config.yml`, plus 3 LifeOS-specific rules prepended in [`omp/agent/lifeos-config.yml`](../omp/agent/lifeos-config.yml) (`SubagentGitSandbox` Linux replacement covering `bash`/`write`/`edit`/`eval`/`github`, pre-write `ISAGate` for `phase: complete`, and pre-write `KnowledgeWriteGuard` for `MEMORY/KNOWLEDGE/<Type>/<slug>.md`).
- **Layer 2 — Mid-Turn (stateful loop detection):** [`omp/agent/extensions/LoopGuard.ts`](../omp/agent/extensions/LoopGuard.ts) (a-b-a-b oscillation, failure hammering ≥5/8 with ≥3 failed, non-consecutive exact repeats; `wait` exempt) + built-in `toolCallLoopGuard`.
- **Layer 3 — Post-Turn (whole-turn verification):** `advisor.enabled: true` in [`omp/agent/lifeos-config.yml`](../omp/agent/lifeos-config.yml) activates `~/.omp/agent/WATCHDOG.md` + `~/.omp/agent/WATCHDOG.yml` (`EvidenceClaims`) on local `modelRoles.advisor` (zero cloud calls; wakes the agent for a recovery turn on `concern`; base `omp/agent/config.yml` keeps `advisor.enabled: false`).
- **Intentionally absent:** Claude Code's 167 allow / 86 deny rules in `settings.json` are decorative; `bash.patterns` approval globs were deliberately removed (2026-11-16, too many false positives); `tools.restrictedFolders` stays unset by decision.
- **StopGates (`StopGates.hook.ts` v1.3.3):** `omp`'s `agent_end` cannot block completion, so `IsaCodeSyncGate` & `VerificationGate` (replaced by `WATCHDOG` advisor), `ISAGate` (replaced pre-write by `toolInterceptor`), and `DeployRegistrationGate` & `IsaDeployMarkerGate` (Cloudflare Workers-only) are retired from `GATES`; only `FormatGate` and `ISAFoldGate` remain for telemetry.

### Web Verification (Interceptor Replacement)
Stock LifeOS's macOS-only **Interceptor** is replaced by:

1. **`omp` internal `browser` tool** (`eval` `browser` namespace / `browser` tool command) — full DOM, interaction, console/network, `screenshot()`, `diffScreenshot()`, `pdf()`, and device emulation.
2. **Chrome Native Messaging Host (`omp 19.1.0+`)** — `omp browser-relay install` writes `~/.omp/browser-relay/extension/` + Chrome `NativeMessagingHosts` manifests and auto-syncs in place on upgrades, giving turnkey logged-in real-Chrome tab control on Linux. Our Arch package (`oh-my-pi-git`) externalizes the zstd extension bundle to `/usr/share/oh-my-pi/browser-relay-extension.json.zst` (out of the `omp` binary) via `external-relay-extension-for-aur.patch`.

---

## 5. Remaining Accepted Gaps & Future Opportunities

- **Accepted gaps:** (1) `ConfigChange` has no `omp` event; (2) `PermissionRequest` lacks `tool_input` (`ToolApprovalRequestedEvent` omits it).
- **Closed on 2026-11-23:** Mid-turn `transcript_path` (now incremental append-only in `OmpHooksBridge.ts`) and interactive `"omp"` session-key collisions (now resolved from `ctx.sessionManager.getSessionId()`).
- **Closed on 2026-12-02:** (1) `OmpHooksBridge` now maps `Stop` to `session_stop` (honoring `{ decision: "block", reason }` / `{ continue: true, additionalContext }` and real `stop_hook_active`), closing the old non-blocking Stop gap; (2) `OmpHooksBridge` now subscribes to `tool_approval_resolved` — denied/cancelled (`Esc`) approvals immediately dispatch `PostToolUseFailure` + `BlockerText.hook.ts` `PostToolUse` clear.

---

## 6. Harness Upgrade History (`18.20 → 19.4.1`)

- **`18.20.2` (2026-11-16):** Added `session_clear` dedup reset; switched bridge `dispatch()` from serial to concurrent with per-hook timeouts (wall 16.6 s → 8.4 s, Stop 2.8 s → 0.5 s); suppressed duplicate `Notification(permission_prompt)` (Fix A); added `BlockerText` v1.1.0 clear-on-resolve (Fix C).
- **`18.20.3` (2026-11-16):** Added `mnemopi.embeddingQueryPrefix` for Qwen3-Embedding; approval dialogs close cleanly on turn abort (#19242).
- **`18.22.2` (2026-11-19):** Per-user `omp` daemon consolidated; `artifact://` → `local://N.log`; `--no-judge` added to `ephemeral-*`; `composer.predictions: true` and `providers.webKeyless: true` kept by decision; `OmpHooksBridge.test.ts` moved into `extensions/tests/`.
- **`19.0.0` (2026-11-19):** `excludeFromContext: true` landed for zero-context stats rows; `tts` tool and `say` v2 verified working with local `llama.cpp/kokoro`; 120 s `SessionTree.ts` reaper added to bridge (2026-11-20); package renamed from `oh-my-pi-git-tag` to `oh-my-pi-git`.
- **`19.1.1.r184` (2026-11-23):** `xd://` devices replaced by bash tool commands (`tools.commandDocs`, `help://`, `propose`/`resolve`/`reject`/`report_issue`); `computer.backgroundFallback` → `computer.takeover`; MCP servers moved into daemon (`mcp.shared: true`, `mcp.idleStopMinutes: 5`); browser relay moved to Chrome native messaging host (externalized in AUR pkg); fixed `read` hang with `speculativeExecution` + `beforeToolCall` hooks; 2 s LSP project-load cap (#20204); incremental transcript mirror + live `session_id` + `lifeos-workflows-tick` added (the `lifeos-workflows-tick` bridge was later retired in Phase 5 M3 in favor of native Dagu DAGs + [`bin/lifeos-state-prune`](../bin/lifeos-state-prune)).
- **Bridge fix (2026-11-30, host-side):** Stop mapping moved from `turn_end` to `agent_end` after the voice-repeat incident (`voice-events.jsonl` shows one closer sent 6–7× in a single run): `agent-loop.ts` emits a `turn_end` per tool round-trip, so every Stop consumer fired N+1 times per prompt and `VoiceCompletion.hook.ts` re-spoke the last closer from the mirror each time. Stats rows flush with the same boundary; defense-in-depth added in `hooks/handlers/VoiceNotification.ts`: identical `(session, message)` speaks dedup for 120 s via file-backed state (`MEMORY/STATE/voice-speak-dedup.json` — the hook is a fresh process per dispatch, so an in-memory map can't work). Proven by replay: two processes, same (session, message) → second logs `skipped`. Bridge suite extended to 22 tests incl. the once-per-run boundary regression.
- **`19.4.1.r122.gb90846d` (2026-12-02):** Upgraded from `19.2.1.r1112.g49dc75e` (single `x86-64-v2` native addon `pi_natives.linux-x64.node`, dropped obsolete `builtins-perl-charnames-compile-data.patch`). Wired `tool_approval_resolved` in `OmpHooksBridge.ts` (bridge suite: 23 tests), enabled `toolInterceptor.enabled: true` and `mnemopi` `autoRecall`/`autoRetain` in `omp/agent/config.yml`, and configured `lifeos/omp/config.yml` (later moved to [`omp/agent/lifeos-config.yml`](../omp/agent/lifeos-config.yml)) to keep Mnemopi auto-recall/retain off inside LifeOS sessions.
