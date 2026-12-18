# Oh-My-Pi (`omp` 19.6.1+) Runtime Configuration, Roster, `eval` & `omp_rpc`

Reference for `omp`'s runtime configuration layering, prompt assembly, specialist agent roster, shared skills and slash commands, `eval` persistent kernel / loopback bridge, the `omp_rpc` Python SDK, and long-term memory. Grounded against the local `submodules/aur-packages/oh-my-pi-git/src/oh-my-pi/` checkout (`19.6.1.r137.g53f784a`).

> For the full cross-harness calling contract across Interactive TUI/GUI, Tier A (`bin/claude-shim.py`), Tier B (`bin/omp-call` / `bin/agy-call` with `--ephemeral` / `--workflow`), Tier C (`omp --mode rpc` / `agy acp`), and verified CLI/MCP invariants, see [Execution Tiers](execution-tiers.md).

---

## 1. Configuration Layering & Prompt Assembly

### Config Files (`~/.omp/agent/` ⊕ `<repo>/.omp/`)

Project `<repo>/.omp/config.yml` deep-merges over `~/.omp/agent/config.yml` (array rules like `bashInterceptor.patterns` prepend). Key host settings in [`omp/agent/config.yml`](../omp/agent/config.yml):

- **`tools.commands` / `tools.commandDocs: inline`** (`19.1.0+`, replaced `tools.xdev*`): mounts discoverable tools as bash commands (`<tool> --help`, `<tool> <args>`, docs via `help://<tool>/<topic>`).
- **`computer.takeover: fallback`** (`19.1.1+`, replaced `computer.backgroundFallback`).
- **`mcp.shared: true` / `mcp.idleStopMinutes: 15`** (`19.1.0+` defaults): per-user `omp` daemon hosts MCP servers with lazy startup and cached discovery; `/mcp list`, `o2ctl mcp` (`19.4.0+` runtime mount/reconnect/unmount), and `omp ps` inspect and manage live state.
- **`toolInterceptor.enabled: true`** (`19.4.1+`): pre-approval regex + `judge`-model tool steering (runs after extension `tool_call` hooks and before `tool_approval_requested`); uses `modelRoles.judge` (`llama.cpp/nanbeige4.3-3b` on iGPU `Vulkan0` `:20081`), alongside `tiny`, `commit`, and `widget` (offloading routine titles, commits, widgets, and structured checkups via [`bin/llm-judge`](../bin/llm-judge) while keeping `smol` on `llama.cpp/qwen3.8-flash-next:low`).
- **`task.crossInstance: true`** (`19.4.1+` includes `--mode rpc`): same-folder `omp` instances list via `agent://peers` and message each other via `agent://<pid>`.
- **`task.maxRecursionDepth: 2`**: explicitly pinned in `omp/agent/config.yml` (upstream default changed to `1` in `19.4.0`).
- **`eval.tools.enabled: true`**: explicitly enabled for the `omp_rpc` loopback bridge (upstream default flipped to `false` in `19.2.0`).
- **`/schedule`** (`19.4.0+`): interactive session-scoped deferred prompts (`duration`, clock time, or `reset`), stored in the session JSONL and fired via in-process `setTimeout` only while the TUI is open or on resume (no daemon / no RPC firing).
- **`statusLine`**: `preset: custom` with `leftSegments: [pi, mode, model, path, git]` and `rightSegments: [subagents, status, context_pct, session_name]`.
- **`compaction`**: `methodOrder: [snapcompact, remote, soft]`, `thresholdPercent: 85` (`70` in `lifeos-config.yml`), `idleEnabled: true` (`19.5.0+` idle compaction), `handoffSaveToDisk: true`.
- **`mnemopi.denseMinCosine: 0.5`** (`19.5.1+`): lowered from `0.65` to match Qwen3-Embedding (`qwen3-embedding`) cosine range.
- **`ask.timeout: 90`** (`omp/agent/config.yml`): unanswered TTY `ask` prompts time out after `90 s` so `PrincipalIoExtension.ts` can escalate them asynchronously to Principal Gateway (`0` disables).
- **`19.6.1+` (`19.6.1.r137.g53f784a`) compatibility & runtime shifts:**

  - **Background jobs (`19.4.10+`):** `bash.autoBackground`, `eval.autoBackground`, `bash.reapBackground`, `async.enabled`, and `bash`'s `async: true` parameter were removed (`bash` and `eval` share a 60 s foreground window; use `cmd &` to background or `setsid -f` for detached jobs). `omp/agent/lifeos-config.yml` retains `async.widgets: false`.
  - **Mid-turn `out://` removed (`19.6.1`):** `out://` and `out.enabled` were removed; agents reply in their final message (and `out://` references were removed from `toolInterceptor` `evalWrite` and prompts).
  - **Internal URIs & mentions (`19.5.0`–`19.6.0`):** `git://show/<rev>:<path>` replaces `read.rev`; `@int:` replaces `@mcp:` for integration resource/prompt mentions.
  - **Edit mode & shared subagent trees (`19.5.0`–`19.6.1`):** Default edit mode is `sloppy`; `v19.6.1` subagents share a working tree by default (avoid parallel overlapping edits to the same file and run validation once per wave).
  - **Config layering & presets (`19.4.11`–`19.6.1`):** `modelPreset` is decoupled from `modelRoles`, `disabledExtensions` is additive across `--config` layers (`[]` clears), and `omp -p --output-schema <json|path>` (`19.5.1+`) enforces strict JSON output (used by `peer-controller` in [`config/gateway.yml`](../config/gateway.yml)).

### System Prompt Assembly

```mermaid
flowchart TD
    B0["Block 0: Core Harness Template\n(system-prompt.md or custom-system-prompt.md)"]
    B0Core["1. System conventions (RFC 2119, XML tags)\n2. Core engineering principles\n3. Internal URI schemes · 4. Tool inventory & bash commands"]
    B0Env["5. Discovered skills (~/.omp/agent/skills · repo/.omp/skills)\n6. Sticky rules (RULES.md, alwaysApply: true)\n7. Personality block"]
    B1["Block 1: Project Prompt Footer\n(project-prompt.md)"]
    B1Ctx["workstation · repo-rules (AGENTS.md / CLAUDE.md)\ndir-context · workspace-tree"]
    B1App["appendPrompt: Mnemopi · Auto-learn (learn / manage_skill)\nMCP & tool-command routing · APPEND_SYSTEM.md (plain text)"]

    B0 --> B0Core --> B0Env --> B1
    B1 --> B1Ctx --> B1App
```

| Block | Component | Contents |
| :--- | :--- | :--- |
| **Block 0** | Core Harness Template (`system-prompt.md`, or `custom-system-prompt.md` if `SYSTEM.md` is set) | 1. System conventions (RFC 2119, XML tags)<br>2. Core engineering principles<br>3. Internal URI schemes (`skill://`, `rule://`, `memory://root`, `agent://`, `help://`, `local://`, `proc://`, `pr://`, `issue://`, `mcp://`)<br>4. Tool inventory & bash tool commands (`<tool> --help`, `help://<tool>/<topic>`)<br>5. Discovered skills (`~/.omp/agent/skills/` and `<repo>/.omp/skills/`)<br>6. Sticky rules (`RULES.md`, `alwaysApply: true`)<br>7. Personality block |
| **Block 1** | Project Prompt Footer (`project-prompt.md`) | `<workstation>`, `<repo-rules>` (`AGENTS.md` / `CLAUDE.md`), `<dir-context>`, `<workspace-tree>` |
| **Block 1** | `appendPrompt` (inside `project-prompt.md`) | Memory backend instructions (Mnemopi), auto-learn instructions (`learn` / `manage_skill`), connected MCP server & tool-command routing guidance, and `APPEND_SYSTEM.md` (plain text — YAML frontmatter is **not** parsed here) |

| File | Scope | Effect |
| :--- | :--- | :--- |
| `APPEND_SYSTEM.md` | `~/.omp/agent/` or `<cwd>/.omp/` | Appended as plain text; **preserves full harness**. Main session only (subagents do not inherit it). |
| `SYSTEM.md` | `~/.omp/agent/` or `<cwd>/.omp/` | Replaces default template — omits built-in tool instructions unless restated. |
| `AGENTS.md` | `<cwd>/`, ancestors, `.omp/` | Injected into `<repo-rules>` / `<dir-context>`. |
| `RULES.md` | `~/.omp/agent/` or `<cwd>/.omp/` | Sticky `alwaysApply: true` rules re-injected near the current turn. |

---

## 2. Specialist Roster, Skills, Plugins & Commands

### Specialist Subagents (`omp/agent/agents/`)

| Agent | Model Role | Role & Primary Scope |
| :--- | :--- | :--- |
| **`@orchestrator`** | `@orchestrator` | Primary coordinator: epic planning (`propose`), specialist delegation, diff verification (symlinked to `APPEND_SYSTEM.md`) |
| **`@scout`** | `@smol` | Rapid codebase explorer, read-only symbol mapper, `ast_grep` / dependency survey (`mcp: []`) |
| **`@debugger`** | `@slow` | Forensic root-cause investigator, 4-phase debugging, DAP (`debug`), crash/log forensics |
| **`@reviewer`** | `@slow` | Multi-perspective code quality & cross-boundary reviewer (`pr://` / `github`), P0–P3 findings (`mcp: []`) |
| **`@security-reviewer`** | `@slow` | Security auditor, tainted data-flow tracer, auth invariants, `security_scan` (`mcp: []`) |
| **`@task`** | `@task` | General-purpose implementation worker: multi-file edits, `lsp` refactors, `ast_edit`, tests |
| **`@writer`** | `@smol` | Technical docs, OpenAPI schemas, changelogs, memorybank distillation |
| **`@librarian`** | `@smol` | External API/library researcher and upstream source verifier (`github`, `web_search`, `mcp: []`) |
| **`@designer`** | `@designer` | UI/UX specialist: token-first CSS/HTML, accessibility, `browser` verification, `generate_image` |
| **`@patcher`** | `@smol` | Ultra-fast mechanical patcher for tiny single-file fixes, typos, and narrow `ast_edit` codemods |

Read-only specialists (`scout`, `reviewer`, `security-reviewer`, `librarian`) explicitly set `mcp: []` in their agent frontmatter (`19.4.9+`) so subagents do not mount external MCP servers unless needed.

### Shared Skills & Plugins (`skills/`, `plugins/`)

Deployed to both `~/.omp/agent/` and `~/.gemini/config/` (with per-harness overrides in `omp/agent/{skills,plugins}/` and `gemini/config/{skills,plugins}/`):

- **Research & analysis skills:** `academic-deep-research` (rigorous multi-cycle literature/deep-dive methodology), `last30days` (last-30-day engagement-ranked community & GitHub synthesis), `arbor` (AST/dependency graph intelligence).
- **Security & review skills:** `mantis-threat-model`, `mantis-architecture`, `mantis-review`, `mantis-critic`, `mantis-advise` (knowledge-base threat modeling, review, production viability, and architectural remediation), `review-work` (P0–P3 diff audit), `systematic-debugging` (4-phase forensic debugging).
- **Platform, packaging & authoring skills:** `sandbox-ctl` (`SANDBOX_CAPS` self-check & container rules), `archlinux-pkgbuild`, `lilac`, `openadapt` (headless browser inspection), `system-prompts`, `german`.
- **Plugins (`plugins/`):** `android-cli-plugin`, `diagram-design-plugin`, `modern-web-guidance-plugin`.

### Slash Commands (`omp/agent/commands/` & Built-ins)

| Command | Target / Source | Purpose |
| :--- | :--- | :--- |
| `/debug` | `omp/agent/commands/debug.md` | 4-phase systematic root-cause debugging with `@debugger` |
| `/patch` | `omp/agent/commands/patch.md` | Rapid mechanical single-file fixes with `@patcher` |
| `/scout` | `omp/agent/commands/scout.md` | Rapid codebase discovery and symbol mapping with `@scout` |
| `/security-review` | `omp/agent/commands/security-review.md` | Security audit and vulnerability scan with `@security-reviewer` |
| `/source-review` | `omp/agent/commands/source-review.md` | Multi-perspective code review with `@reviewer` |
| `/writer` | `omp/agent/commands/writer.md` | Technical documentation, API specs, or memorybank updates with `@writer` |
| `/plan`, `/learn`, `/bridge-stats on\|off` | `omp` built-ins & `OmpHooksBridge.ts` | Planning mode, skill capture, and transcript stats row visibility toggle |

---

## 3. The `eval` Tool & Loopback Bridge

`omp`'s `eval` tool runs persistent, session-scoped **Python** and **JavaScript (Bun)** kernels (`python.kernelMode: session`, sharing `bash`'s 60 s foreground deadline after `eval.autoBackground` removal in `19.4.10`) wired back into `omp`'s native tools via a **loopback IPC bridge**:

- **Persistent state:** Imports (`pandas`, `numpy`, `torch`), variables, and dataframes survive across turns. Supports IPython magics (`%pip`, `%time`, `%timeit`, `%%bash`, `!cmd`).
- **Programmatic tool calling:** Prelude exposes `tool.*` / `read()`, `write()`, `browser.*`, `dsm.*`, `commit.*`, `judge.*`, `wait()` (`agent://id` supported in `19.1.1+`) inside code cells so multi-step search/parse/verify loops run in one turn without round-tripping raw data through the LLM.
- **Inspecting failed `completion()` frames (`19.1.0+`):** Raw provider frames are recorded for `/debug` and saved on failure in the session's `local://` directory.

---

## 4. `omp_rpc` Python SDK

Installed system-wide by `oh-my-pi-git` (and mirrored offline to `/usr/share/oh-my-pi/python/omp-rpc` for plugin venvs). Drives headless `omp --mode rpc` over JSONL stdio:

```python
from omp_rpc import RpcClient

async with RpcClient(cwd="/path/to/repo") as client:
    client.on_session_event(lambda ev: print(ev))
    await client.prompt("Summarize recent commits")
```

- **Key capabilities (`19.1.0+`):** Remote model picker, thinking-level/role selection, `auto` thinking, `steer`/`follow_up`/`abort`/resume controls, and `config_warnings_changed`/`advisor_cost_changed`/`advisor_yielded` events (`#20254`).
- **Breaking in `19.1.0`:** RPC hosts must handle the `ask` tool as one complete HTML-form `form` request and return submitted data or cancellation (field-by-field prompts were removed).
- **Title emission & `history.db` (`19.5.0+`):** `OmpRpcProcess` exports `PI_RPC_EMIT_TITLE=1` so `omp` emits `extension_ui_request` (`method="setTitle"`) frames, and `read_omp_session_titles()` (`src/mypai/rpc/process.py`) queries `$OMP_AGENT_DIR/history.db` (`~/.omp/agent/history.db`) `session_titles` read-only for active sessions and `daemon.sock` peers.
- **RPC approvals & `searchSelect` fallback (`19.5.1+`–`19.6.1`):** `is_rpc_approval_select()` handles `select` prompts marked `approval: true` through `PrincipalRoutingEngine` (`pick_approval_select_option()`), while `RPC_UNHANDLED_DIALOG_METHODS` cancels unsupported interactive prompts (including `19.6.1` `searchSelect`) cleanly so `omp` never hangs.
- **Bounded shutdown (`19.4.4+`):** `OmpRpcTransport.shutdown_eof()` drains stdout to EOF and caps the combined EOF + `SIGTERM` wait to `RPC_SHUTDOWN_DEADLINE_S = 25.0` — strictly under `omp`'s 30 s hard shutdown deadline (and 128 MiB stdout spool limit).
- **Strict JSON one-shot mode (`19.5.1+`):** `omp -p --output-schema <json|path>` enforces schema-constrained JSON output for stateless subprocesses (used by `peer-controller` in [`config/gateway.yml`](../config/gateway.yml)).
- Full upstream protocol spec is installed at `/usr/share/doc/oh-my-pi/rpc.md`.

---

## 5. Active Long-Term Memory: Mnemopi

Primary long-term memory is `omp`'s built-in **Mnemopi** store (`memory.backend: mnemopi` in [`omp/agent/config.yml`](../omp/agent/config.yml)):

- **Scoping:** `per-project-tagged` (project-local writes + global recall visibility).
- **Automatic hooks:** `autoRetain: true`, `autoRecall: true` in [`omp/agent/config.yml`](../omp/agent/config.yml) for normal `omp` coding sessions (`omp >=19.4.1` adds a 10 s keyword-recall fallback if `local-embedding` is busy; `omp/agent/config.yml` sets `advisor.enabled: false`). **Disabled on LifeOS** via [`omp/agent/lifeos-config.yml`](../omp/agent/lifeos-config.yml) (deployed alongside `WATCHDOG.{yml,md}` and loaded by `bin/lifeos` / `omp-call --local --lifeos` from any caller CWD, enabling `advisor.enabled: true` + `skills.customDirectories: ["~/.omp/skills"]`; additionally forced `memory.backend: off` by `omp-call --local --lifeos --ephemeral`, since LifeOS owns its own `USER/MEMORY` + Harvest/Pulse pipeline).
- **Graph & linking:** `polyphonicRecall: true`, `proactiveLinking: true`.
- **Embeddings:** Local `qwen3-embedding` via `http://127.0.0.1:21080/v1` (no local ONNX daemon spawned), with `denseMinCosine: 0.5` (`omp >=19.5.1` Qwen3 default) and `embeddingQueryPrefix` configured for Qwen3-Embedding's asymmetric instruct format.
- **Extraction/consolidation LLM:** `llmMode: smol` (uses configured `smol` role).

> **Historical note — Retired Hindsight fallback (`:28888`):** Hindsight (`:28888`, worker `:28889`, `omp/agent/memorybanks/`, managed via [`bin/membank-ctl`](../bin/membank-ctl)) was retired on 2026-11-17 in favor of Mnemopi and remains inactive.

---

## 6. Linux `seccomp` File-Change Tracking & Sandbox Requirements

Since `omp` `19.4.1.r122` (`crates/shell/src/sys/spawn/unix/seccomp.rs`), `bash` and `eval` `sh()` track files modified by arbitrary external programs (`sed -i`, `rustfmt`, `cargo fix`, etc.) via a Linux `SECCOMP_RET_USER_NOTIF` listener, rendering each modified file as its own Edit/Write card and preselecting it in `/commit` / `commit.draft()`.

### Requirements

- **Kernel ≥ 5.8:** Required for `SECCOMP_RET_USER_NOTIF`, `SECCOMP_USER_NOTIF_FLAG_CONTINUE`, and listener hangup on process-tree exit.
- **Unblocked syscalls:** `prctl(PR_SET_NO_NEW_PRIVS, 1)`, `seccomp(SECCOMP_SET_MODE_FILTER, SECCOMP_FILTER_FLAG_NEW_LISTENER, ...)`, `ioctl` (`SECCOMP_IOCTL_NOTIF_RECV`/`SEND`), and `process_vm_readv(2)` (used by `omp` to read path pointers from child memory).
- **No nested `USER_NOTIF` listener:** Regular BPF seccomp filters (such as `LockPersonality=yes` or `RestrictRealtime=yes`) stack cleanly, but Linux allows only one `SECCOMP_RET_USER_NOTIF` listener per process tree (nested installs fail with `EBUSY`).
- **Child `/proc` visibility:** `omp` resolves relative paths and `dirfd`s via `/proc/<child_pid>/cwd` and `/proc/<child_pid>/fd/<n>` (works inside isolated PID namespaces as long as `/proc` is mounted for that namespace).
- **Yama `ptrace_scope <= 1`:** Standard `ptrace_scope=1` permits `process_vm_readv` on direct descendants without `CAP_SYS_PTRACE`.

### Current `sandbox-ctl` Compatibility & Hardening Guardrails

Both `sandbox-ctl` engines (`systemd` and `bwrap`) **satisfy all requirements out of the box** (`NoNewPrivileges=yes`, `RestrictSUIDSGID=no`, no `SystemCallFilter=`, matching `--proc /proc`, no `ProtectProc=noaccess`/`ProcSubset=pid`).

Avoid introducing the following if tightening `sandbox-ctl` or host sysctls (any of these silently disables kernel tracking and falls back to `PI_TOUCH_SOCK`, which tracks only Python/Node/Bun):

- Adding a `SystemCallFilter=` that blocks `seccomp`, `process_vm_readv`, or `ioctl`.
- Wrapping `omp` inside an outer `SECCOMP_RET_USER_NOTIF` supervisor.
- Adding `ProtectProc=noaccess` or `ProcSubset=pid`.
- Raising host `kernel.yama.ptrace_scope` to `2` or `3` (without granting `CAP_SYS_PTRACE`).

*(Inherent Linux limits that no sandbox change removes: setuid/setgid binaries, 32-bit x86 compat-ABI calls, writes to FDs opened before `exec`, and orphaned/daemonized children reparented to PID 1 under `ptrace_scope=1`.)*

---

## 7. Agent Mesh (`daemon.sock`) Throughput, Injection & Sender Attribution

Verified live on `omp 19.4.3` (`~/.omp/run/daemon/daemon.sock` v3 `agents/room`) between `antigravity-gui` (`peers-mcp`, modularized under `src/mypai/mcp/peers/` sharing the unified `src/mypai/omp_mesh.py` client with `gateway/{mesh_client,overview,inbound}.py`) and a live `lifeos` terminal backed by local Strata (`qwen3.8-flash-next`, `concurrency=1`):

### Measured Throughput & Latency (Fixed `OK <ID>` Replies)

- **Sync (3 sequential `wait_reply=true` calls):** `4.3 s`, `4.5 s`, `8.8 s` → **~5.9 s/msg** (**0.17 msg/s**, 17.6 s total active time).
- **Async (3-message `wait_reply=false` burst):**

  - **Dispatch (all 3):** `< 1.0 s` total (`outcome: "injected"`).
  - **Replies arrived (`read_inbox`):** all 3 returned within **146 ms** of each other (`+72 ms`, `+74 ms` inter-message spacing), **~18.5 s** end-to-end (**~6.2 s/msg**, **0.16 msg/s**).

- **Takeaway:** `daemon.sock` transport overhead is **~70 ms/msg**; virtually 100% of latency is local Strata generation. Async calls return immediately and inject queued messages into the peer's active turn so bursts can be answered in one batched turn.

### Sender Attribution & Anti-Spoofing on Batched Injections

Even when multiple peers send messages while an agent is busy and all are injected together, the receiving agent can reliably identify who sent each message (verified in `omp` source: `mesh-link.ts`, `irc-bridge.ts`, `irc-incoming.md`):

- **Daemon-stamped PID:** `daemon.sock` stamps `fromPid` from the actual Unix socket connection; `mesh-link.ts` formats each sender as `<fromPid>` or `<fromPid>/<senderId>` (e.g. `2886230/antigravity-bridge`).
- **Separate per-message envelopes:** `irc-bridge.ts` wraps every incoming message in its own `CustomMessage` (`customType: "irc:incoming"`) rendered as `<irc>Incoming IRC message from agent \`{{from}}\`: ... reply via write (path: "agent://{{from}}")</irc>`.
- **Tag escaping:** `escapeHarnessTags` escapes any `<irc>` tags inside the payload body so a peer cannot spoof another sender's envelope.
- **Per-peer wake budget:** `mesh-link.ts` enforces a per-`fromPid` wake budget (`#wakes.spend(message.fromPid)`) so a single unattended peer cannot flood an idle instance indefinitely without user input.
