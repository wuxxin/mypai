# Phase 15 Design Spec — Persona Alignment, SemVer Release Discipline, Reliability & Operational Envelope

> **Status:** Locked via `/grill-me` (2026-12-22, clean baseline HEAD `24d8b37`) · **Execution Profile:** High-Throughput Swarm (`M0` clean spec baseline → Wave 1 six strictly disjoint parallel `workspace: "share"` tracks `T1`–`T6` → Coordinator merge + Tier 1 boundary-delta & privacy-scan gate → Principal-approved live upgrade, local `session:lifeos-ops` persona projection & ideas worklog audit, live Working-Spec stress benchmark, interactive surface spot-checks, GitHub CI green verification & cumulative `Phases 0 → 15` E2E gate → annotated `v0.4.0` tag on `main` & `mypai-git` PKGBUILD/`.SRCINFO` rebuild).

---

## 1. Objective & Architectural Principles

Phase 15 hardens day-to-day operational reliability, aligns assistant communication style cleanly across `lifeos` and normal `omp` without compromising public-repo privacy, formalizes monotonic SemVer releases for AUR `mypai-git`, closes the LifeOS Ideas feedback loop, offloads short tool-less `haiku`-tier `claude-shim` calls to iGPU `local-tiny`, and empirically documents the system's working specification envelope:

- **Two-layer privacy-safe persona alignment (`lifeos` vs. normal `omp`):** Preserve a hard boundary between the public-pushable `mypai` repository (zero Principal PII, zero personal Digital Assistant names, zero secrets) and private LifeOS (`~/agent-private/lifeos`). Ship a clean, public-safe communication style contract in `omp/agent/COMMUNICATION_STYLE.md`, and add an opt-in local-only projection tool (`ProjectPersona.ts`) that extracts allowlisted non-PII persona sections from `DA_IDENTITY.md` into untracked `~/.omp/agent/PERSONA.local.md` (`0600`) consumed **strictly** by `omp-call --local` (never `--cloud`, never `--ephemeral`/`--workflow`).
- **Monotonic SemVer git tagging & AUR `mypai-git` release discipline:** Adopt annotated SemVer tags (`vX.Y.Z`) on `main` aligned with `pyproject.toml` and `submodules/aur-packages/mypai-git/PKGBUILD`. Because the Phase 14 fallback `pkgver` was `0.3.0.r668.g921aac3`, tag Phase 15 closeout cleanly as **`v0.4.0`** (`0.4.0.r0.g... > 0.3.0.r668.g...` in Arch `vercmp`) with zero `epoch` bump, and codify the repeatable release checklist in [Core Upgrade & Packaging Flow](../core-upgrade-flow.md).
- **Zero-implicit-magic reliability, LifeOS HTTP hook wiring & local-tier offload:** Cap `EvalRunner.ts` concurrency explicitly via `EVAL_CONCURRENCY` (default `8` upstream-compatible; `EVAL_CONCURRENCY=1` exported in `mypai.yml` and eval DAGs so single-slot Strata `:20080` never starves `SecretCanary` / `Assay` suites), add loopback-only `type: "http"` hook dispatch in `OmpHooksBridge.ts` (wiring LifeOS v10 Pulse `skill-guard` and `agent-guard` hooks registered in `settings.json`), correlate `peers-mcp` `send_peer(wait_reply=true)` across `omp-peers` child processes via exact PID → `/proc` `PPid` lineage → identical non-null `sessionFile`, and map tool-less (`--tools none`/`""`) `haiku`-tier `claude-shim` calls to `$LIFEOS_TOOLS_HAIKU_MODEL` (`llama.cpp/nanbeige4.3-3b` on iGPU `:20081`) while keeping tool-using runs safely on `qwen3.8-flash-next`.
- **Green GitHub Actions CI & clean `pyproject.toml` dependency parity:** Fix the failing `.github/workflows/ci.yml` pipeline (currently failing with 29 `ty` `import-not-found` diagnostics on clean Ubuntu Python 3.14 because `--system-site-packages` hid 5 missing core runtime dependencies and 6 optional media/download imports), modernize stale `ci.yml` path filters (`src/omp-extensions/**`, `web/**`, `config/**`), and switch CI to a non-mutating validation command verified locally in a clean `--no-system-site-packages` venv.
- **Closed-loop Ideas hygiene & measured operational envelope:** Feed open `ideas` and recently dismissed/cancelled Work-Board cards (with rejection notes) into nightly `lifeos-signal-harvest` so LifeOS learns Principal taste, stops re-proposing dismissed themes, and flags stale ideas advisably (never silent auto-deletion). Debug and tune Zed `local-fim` (`config/zed/settings.fim.json`), build a repeatable `tools/benchmarks/bench_working_spec.py` stress suite to publish the measured operational envelope in [Host Topology & Installed Files](../host-topology.md), verify live interactive surfaces (WebUI Chat Live Trace, Silero VAD voice mode, auto-approve low-risk Board card), and keep live PIM activation conditional/non-blocking unless Principal credentials are supplied during execution.

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

Phase 15 introduces **zero** new network listeners, sandbox capabilities, auth tokens, or database migrations. Every change preserves or tightens existing confinement boundaries (Tier 1 per-phase security gate applies):

| Boundary / Surface | Phase 15 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **Public Repo vs. Private LifeOS Persona (`T1`)** | Repo adds generic `omp/agent/COMMUNICATION_STYLE.md` and scrubs personal DA names from tracked `docs/`. Host-owned `ProjectPersona.ts` projects allowlisted non-PII headings from `DA_IDENTITY.md` into `~/.omp/agent/PERSONA.local.md` (`0600`). | `PERSONA.local.md` is never tracked in git, never installed by `mypai-git`, and **never read by `omp-call --cloud`**, `agy`, or `--ephemeral`/`--workflow` runs. `omp_call.py` reads `PERSONA.local.md` **only** when `opts.llm_mode == "local" and not opts.lifeos and not opts.ephemeral and not opts.workflow`. `bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan` must report `0` hits. |
| **`peers-mcp` Child-PID Reply Correlation (`T2`)** | `OmpMeshClient` matches incoming mesh `deliver` frames against waiting `to_pid` futures via (1) exact `from_pid == to_pid`, (2) `/proc/<from_pid>/stat` ancestor `PPid` walk (bounded depth, verifying `to_pid` is an ancestor of `from_pid`), or (3) identical non-null `sessionFile` on both roster entries. | Never correlates by `cwd` or `project` (two sibling terminals in the same repo must never hijack each other's `wait_reply` future). All existing `PeersPolicy` (`limited|peer|coordinator|admin`) target checks remain unchanged and enforced prior to send. |
| **`claude-shim` `haiku` → `local-tiny` Offload (`T2`)** | Optional `LIFEOS_TOOLS_HAIKU_MODEL` env var (`llama.cpp/nanbeige4.3-3b`) applied strictly when `--model` names a `haiku` tier **and** tools are explicitly disabled (`--tools ""` or `--tools none`). | Strictly fail-local: `resolve_model()` still rejects any cloud provider prefix in `LIFEOS_TOOLS_HAIKU_MODEL` (`is_cloud_provider_prefix()` check fails closed to `$LIFEOS_TOOLS_MODEL_NAME` / `DEFAULT_MODEL`). Tool-enabled `haiku` invocations remain on `qwen3.8-flash-next` to prevent tool-call regressions on the 3B model. |
| **`EvalRunner.ts`, `SecretCanary.ts` & `OmpHooksBridge.ts` HTTP Hooks (`T3`)** | Adds surgical overlay `skills/Assay/Tools/EvalRunner.ts` (`EVAL_CONCURRENCY` env var, default `8`), optional `SECRET_CANARY_CASE_TIMEOUT_MS` in `SecretCanary.ts`, and `type: "http"` hook dispatch in `OmpHooksBridge.ts` for Pulse `skill-guard` / `agent-guard`. | Preserves `SecretCanary.ts`'s allowlisted `childEnv()` (zero real `.env` leak invariant) and `0600` temp prompt cleanup (`jobSystemPromptFile()`). `OmpHooksBridge.ts` HTTP hook dispatch **strictly allowlists loopback hosts only** (`127.0.0.1`, `localhost`, `::1`, `http:` scheme) to eliminate SSRF risk, enforces per-hook timeouts (`AbortSignal.timeout`), never forwards ambient secrets, and logs rejected/unreachable HTTP hooks cleanly without crashing sessions. Overlay changes deploy to private `~/.claude` strictly via Principal-approved local `session:lifeos-ops` execution with dereferenced backup. |
| **Ideas Rejection-Feedback Loop (`T4`)** | `lifeos-signal-harvest` queries open `ideas` and recently `cancelled`/`archived` cards from `:22085/v1/board/cards` and writes a negative-signal section + advisory stale-ideas list into private `$LIFEOS_CWD/MEMORY/HARVEST/YYYY-MM-DD.md`. | Runs strictly on confined `mypai-dagu-local` (`lane=local`, `private: [lifeos]`) against local `:21080` (`llm-call --local`). Never deletes, archives, or mutates existing Principal cards automatically. |
| **Zed FIM & Working-Spec Benchmark (`T5`)** | Tunes `config/zed/settings.fim.json` (and `router.py` only if Zed payload compatibility requires it) and adds `tools/benchmarks/bench_working_spec.py` hitting loopback `:21080` / `:22085` / `:22080`. | Loopback-only (`127.0.0.1`), read-only/synthetic prompts only (zero private LifeOS files or secrets in benchmark payloads), and preserves `local-fim`'s `f16` KV cache invariant on iGPU `Vulkan0` (`0 MiB` dGPU leakage). |
| **GitHub CI Parity & SemVer Release Flow (`T6` + `Coordinator`)** | Adds 5 missing core runtime deps to `pyproject.toml`, fixes optional-import typing for clean Ubuntu CI, updates `.github/workflows/ci.yml` paths & non-mutating check target, documents SemVer release flow in `docs/core-upgrade-flow.md`, and tags `v0.4.0` + rebuilds `mypai-git`. | `pyproject.toml` stays strictly aligned with `mypai-git/PKGBUILD` `depends`; zero `epoch` hack needed (`vercmp 0.4.0.r0.g0000000 0.3.0.r668.g921aac3` returns `> 0`). `namcap -i` passes with `0` errors; `/usr/bin` ownership remains conflict-free (`omp`/`agy`/`claude`/`codex` excluded). |

---

## 3. Locked Subsystem Contracts

### 3.1 LifeOS & `omp` Startup Audit Findings + Two-Layer Persona Alignment (`T1`)

#### Verified Baseline Audit (Ground Truth from `session:lifeos-ops`, `omp_call.py` & `oh-my-pi-git`)

1. **`lifeos` startup (`bin/lifeos` → `omp-call --local --lifeos`):**

    - Runs inside the `local-lifeos` sandbox profile (with `~/agent-private/lifeos` mounted).
    - `src/mypai/cli/omp_call.py` `_collect_system_prompt()` loads the 4 `StartupContext.ts` (`v1.1.2.0`) files in order (`LIFEOS/CONSTITUTION.md`, `USER/PRINCIPAL/PRINCIPAL_IDENTITY.md`, `USER/DIGITAL_ASSISTANT/DA_IDENTITY.md`, `USER/CONFIG/PREFERENCES.md`) plus `~/.omp/agent/LIFEOS_OMP_APPEND_SYSTEM.md`, passing the composed buffer via `--append-system-prompt /proc/self/fd/<fd>`.
    - Per built-package `oh-my-pi-git` (`packages/coding-agent/src/main.ts:1571`), an explicit `--append-system-prompt` **wins over** auto-discovered `APPEND_SYSTEM.md`, so `lifeos` does **not** load `agents/orchestrator.md`.
    - Persona and writing-style authority in `lifeos` lives in private `DA_IDENTITY.md` (high-level non-PII style traits: peer-not-servant, first-person voice, direct and evidence-based, mirrors user's language with developer-perspective terminology, plain concise prose with anti-AI-slop rules, no sycophancy, verify-before-done-claim). Gateway door prompts (`principal-chat.md`, `lifeos-ops.md`) layer channel/role rules on top without duplicating persona prose.

2. **Normal `omp` startup (`bin/omp` → `omp-call --local`, or `omp-call --cloud`):**

    - Runs in the default `mypai` sandbox where `~/agent-private/lifeos` is **unmounted**.
    - Passes no `--append-system-prompt`, so `omp` auto-discovers `~/.omp/agent/APPEND_SYSTEM.md` (symlinked to `agents/orchestrator.md`), which currently contains coordination & harness rules only — zero communication style or persona guidance.

#### Locked Phase 15 Two-Layer Design

1. **Layer 1 — Public-Safe Repo Style Contract (`omp/agent/COMMUNICATION_STYLE.md`):**

    - Create `omp/agent/COMMUNICATION_STYLE.md` defining the default MyPAI `omp` assistant communication & collaboration style:
      - Peer-not-servant posture, first-person voice, direct and evidence-based reasoning, zero sycophancy or filler openers.
      - Language mirroring (respond in the user's language, keeping technical/developer terminology natural and precise) and metric units.
      - Plain, concise prose with explicit anti-AI-slop guardrails (no hollow hype, no bloated preamble/epilogue, no unverified "done" claims — verify before claiming completion).
      - Constructive, non-defensive collaboration (direct clarity without condescension).
    - **Strict public-push invariant:** Zero personal names (no Principal name, no DA personal name), zero biographical facts, zero private file paths.
    - Wire `omp/agent/agents/orchestrator.md` (the target of `APPEND_SYSTEM.md`) to import or include `COMMUNICATION_STYLE.md` cleanly (using `omp`'s native `@../COMMUNICATION_STYLE.md` import or explicit relative reference verified against `oh-my-pi-git`'s `system-prompt.ts:233` `@path` expansion, OR reading and composing explicitly in `omp_call.py` — verify `omp`'s `@path` resolution behavior in `system-prompt.ts` during `T1` so both direct `omp` and `omp-call --cloud` receive `COMMUNICATION_STYLE.md` deterministically with zero broken relative paths!).
    - Scrub personal DA name mentions from tracked `docs/principal-gateway.md` (and `docs/todo.md` at closeout) so the entire public repo maintains uniform zero-personal-name hygiene.

2. **Layer 2 — Opt-In Local Persona Projection (`src/omp-lifeos-overlay/LIFEOS/TOOLS/ProjectPersona.ts`):**

    - Add a host-owned modular TypeScript tool `src/omp-lifeos-overlay/LIFEOS/TOOLS/ProjectPersona.ts` (zero upstream conflicts; passes `lifeos-overlay.ts --privacy-scan` with `0` hits):
      - Reads `$LIFEOS_DIR/USER/DIGITAL_ASSISTANT/DA_IDENTITY.md` (overridable via `--source <path>` for hermetic testing).
      - Extracts **only** an explicit allowlist of non-PII persona/voice headings (`Vibe`, `Nature`, `Was mich ausmacht`, `Personality`, `Diction, Language and Expression`, `Writing Style`, `Working Pact`, `Autonomy` — explicitly excluding `Relationship` or any principal-identifying/TELOS sections, and overridable via `--headings`).
      - Strips YAML frontmatter, adds a crisp generated-file header noting it is a local-only projection from `DA_IDENTITY.md`, and writes atomically with `0600` permissions to `~/.omp/agent/PERSONA.local.md` (overridable via `--output <path>`).
      - Includes `--check` / `--dry-run` flags and a hermetic Bun test suite (`src/omp-lifeos-overlay/tests/project-persona.test.ts`) verifying heading filtering, `Relationship` exclusion, frontmatter stripping, and `0600` file mode.

3. **Programmatic Local-Only Composition (`src/mypai/cli/omp_call.py`):**

    - Add `--no-local-persona` opt-out flag (matching `--no-lifeos-prompt`).
    - When `opts.llm_mode == "local" and not opts.lifeos and not opts.ephemeral and not opts.workflow and not opts.no_local_persona`:
      - Check `~/.omp/agent/PERSONA.local.md` (overridable via `MYPAI_OMP_LOCAL_PERSONA` env var for testing).
      - If the file exists and is non-empty, read `~/.omp/agent/APPEND_SYSTEM.md` (preserving `orchestrator.md` + `COMMUNICATION_STYLE.md` since passing `--append-system-prompt` suppresses `omp`'s auto-discovery of `APPEND_SYSTEM.md`!) followed by `<!-- MYPAI/PERSONA.local.md -->\n<body>`, and pass the combined buffer via `--append-system-prompt /proc/self/fd/<fd>`.
      - If `PERSONA.local.md` does **not** exist, do nothing — `omp` auto-discovers `~/.omp/agent/APPEND_SYSTEM.md` as usual (zero failure on fresh installs without LifeOS).
    - **Hard cloud & ephemeral isolation:** When `opts.llm_mode == "cloud"`, `opts.ephemeral`, `opts.workflow`, or `opts.lifeos` is set, `omp_call.py` MUST NEVER read `PERSONA.local.md`. Cover all 4 modes (`--local` with/without `PERSONA.local.md`, `--cloud`, `--ephemeral`, `--lifeos`) with hermetic unit tests in `tests/test_omp_call.py`.

---

### 3.2 `peers-mcp` Child-PID Correlation & `claude-shim` `haiku` → `local-tiny` Offload (`T2`)

#### 1. `OmpMeshClient` `wait_reply` Correlation (`src/mypai/omp_mesh.py`)

Root cause verified in `src/mypai/omp_mesh.py`: `_reply_waiters` is keyed strictly by `to_pid`, so when an interactive `omp` terminal (`pid:N`) replies through its child `omp-peers` MCP subprocess (`pid:M`, `PPid` chain → `N`), `self._reply_waiters.pop(from_pid, [])` misses and `send_peer(wait_reply=true)` times out even though the reply is delivered to `self.inbox`.

Locked correlation order on incoming `{"t": "deliver", "fromPid": from_pid, ...}` frames:

1. **Exact PID match:** `from_pid in self._reply_waiters` (existing direct `agent://<pid>` reply path).
2. **Process-tree ancestry match:** Walk `PPid` ancestors of `from_pid` via an injectable helper `_ancestor_pids(pid: int, max_depth: int = 8) -> set[int]` reading `/proc/<pid>/stat` (parsing field 4 after the last `')'` so process names containing spaces or parentheses never break parsing, gracefully returning `set()` on `OSError`/missing PID). If any waiting `to_pid` is in `_ancestor_pids(from_pid)`, resolve that waiter!
3. **Matching non-null `sessionFile`:** If both `self.peers.get(from_pid)` and `self.peers.get(waiter_pid)` advertise the same non-empty string `sessionFile`, resolve that waiter.
4. **Never match by `cwd` or `project`:** Sibling interactive sessions in the same repository must never cross-resolve each other's replies.
5. **Metadata & FIFO:** Keep waiter resolution deterministic (FIFO per matched `to_pid`), record `matched_via` (`"exact_pid" | "ancestor_pid" | "session_file"`) on the returned `send()` result dict for observability, and preserve full inbox recording (`self.inbox.append(entry)`).

Add thorough hermetic unit/regression tests covering:

- Direct `from_pid == to_pid` reply.
- Child-process `omp-peers` reply (`from_pid` is child or grandchild of `to_pid`, mocked `/proc` lineage).
- Matching `sessionFile` reply when `/proc` ancestry is unavailable.
- Negative test: unrelated sibling terminal sharing the same `cwd`/`project` does **not** resolve `wait_reply`.
- `/proc/<pid>/stat` parser edge cases (comm containing spaces and parentheses like `(Web Content)` or `(omp (1))`).

#### 2. `claude-shim` Tool-Less `haiku` → `local-tiny` Offload (`src/mypai/cli/shim_common.py`, `src/mypai/cli/claude_shim.py`)

Locked contract:

- Introduce optional environment variable `LIFEOS_TOOLS_HAIKU_MODEL` (configured in `mypai.yml` by the Coordinator as `llama.cpp/nanbeige4.3-3b`).
- Extend `resolve_model(cli_model: str = "", environ: Mapping[str, str] | None = None, *, tools_disabled: bool = False) -> str`:
  - **Precedence 1:** Explicit local provider ID in `--model` (e.g., `llama.cpp/qwen3.8-flash-next` or `llama.cpp/nanbeige4.3-3b`, verified non-cloud via `is_cloud_provider_prefix()`) always wins.
  - **Precedence 2:** If `tools_disabled is True` (caller passed `--tools ""` or `--tools none` case-insensitively) **and** `cli_model` matches a `haiku` tier (`_is_haiku_tier(cli_model)`: `"haiku"`, `"low"`, or `"claude-haiku-*"` / `"claude-3-*-haiku*"` / `"claude-4-*-haiku*"`) **and** `LIFEOS_TOOLS_HAIKU_MODEL` is set to a valid local `provider/model` ID (rejecting any cloud provider prefix via `is_cloud_provider_prefix()`), return `LIFEOS_TOOLS_HAIKU_MODEL`.
  - **Precedence 3:** Fall back to `$LIFEOS_TOOLS_MODEL_NAME` → `DEFAULT_MODEL` (`llama.cpp/qwen3.8-flash-next`).
- Update `claude_shim.py` to compute `tools_disabled = (config.tools_flag is not None and config.tools_flag.strip().lower() in ("", "none"))` and pass it into `resolve_model()`, and update `usage_text()` to document `LIFEOS_TOOLS_HAIKU_MODEL`.
- When routed to `local-tiny` (`nanbeige4.3-3b`), pass `--thinking off` (or let `local-router` `:21080` `reasoning_budget` handle zero-`<think>` cleanly — verify via unit test that `resolve_effort` does not break `nanbeige4.3-3b`).
- Add full unit tests in `tests/test_claude_shim.py`:
  - `haiku` + `--tools ""` / `--tools none` + `LIFEOS_TOOLS_HAIKU_MODEL=llama.cpp/nanbeige4.3-3b` → `llama.cpp/nanbeige4.3-3b`.
  - `haiku` + tools enabled (default / `--tools Read,Bash`) → stays on `$LIFEOS_TOOLS_MODEL_NAME` (`llama.cpp/qwen3.8-flash-next`).
  - `sonnet` / `opus` + `--tools none` → stays on `$LIFEOS_TOOLS_MODEL_NAME`.
  - Cloud prefix in `LIFEOS_TOOLS_HAIKU_MODEL` (e.g., `anthropic/claude-haiku-4-5`) → rejected fail-closed, falls back to `$LIFEOS_TOOLS_MODEL_NAME`.
  - Unset `LIFEOS_TOOLS_HAIKU_MODEL` → preserves existing behavior (`$LIFEOS_TOOLS_MODEL_NAME`).

---

### 3.3 LifeOS `EvalRunner.ts` Concurrency Cap, `SecretCanary` Resilience & `OmpHooksBridge.ts` HTTP Hooks (`T3`)

Root causes verified via `session:lifeos-ops` and `settings.json` inspection:

- `~/.claude/skills/Assay/Tools/EvalRunner.ts:639` hardcodes `boundedPool(suite.cases, 8, ...)` with no env knob, starving tail `SecretCanary` cases (especially `judge_job_prompt_webfetch`) past `CASE_TIMEOUT_MS = 240_000` against single-slot Strata `:20080`.
- LifeOS v10 `settings.json` registers two `PreToolUse` `type: "http"` hooks (`Skill` → `http://localhost:31337/hooks/skill-guard`, `Agent` → `http://localhost:31337/hooks/agent-guard`), and Pulse (`:31337`) already runs with `hooks = true`, but `OmpHooksBridge.ts` currently parses `type: "command"` hooks only and silently ignores `type: "http"` entries.

Locked changes:

1. **Loopback-only `type: "http"` hook dispatch (`src/omp-extensions/OmpHooksBridge.ts`):**

    - Extend `HookReg` / registry loader in `OmpHooksBridge.ts` to recognize `type: "http"` entries (`url`, optional `timeout`), alongside `type: "command"`.
    - Enforce a strict **loopback-only URL guard** (`new URL(url)` must use `http:` protocol and hostname in `{"127.0.0.1", "localhost", "::1", "[::1]"}`; any other URL is rejected at registry-load time with an audit-log warning and never fetched).
    - Dispatch HTTP hooks concurrently with command hooks via `fetch(url, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(payload), signal: AbortSignal.timeout(timeoutMs) })`. Parse HTTP `2xx` JSON bodies through the exact same Claude hook output parser (`hookSpecificOutput.permissionDecision`, `additionalContext`, `decision: "block"`, etc.) as command hooks; non-`2xx` / connection-refused / timeout responses log cleanly to the audit log and fail open without crashing the session (matching command hook failure isolation).
    - Add hermetic Bun unit tests in `src/omp-extensions/tests/OmpHooksBridge.test.ts` covering loopback HTTP `allow`/`deny`/`ask`/`additionalContext` responses, timeout/unreachable isolation, and SSRF rejection of non-loopback URLs.
    - Update [LifeOS on OMP](../lifeos-omp-architecture.md) to document `type: "http"` hook support, note the explicit "wired = enabled" contract for `LIFEOS_CONFIG.toml` + Dagu/Pulse, and record available v10 operational tools (`StartupContext.ts sizes`, `LIFEOS/REVIEW/Review.ts prove`, `HillClimb` unlocked by `assay-evals`).

2. **New surgical LifeOS overlay (`src/omp-lifeos-overlay/skills/Assay/Tools/EvalRunner.ts`):**

    - Copy canonical `v10.0.311.1` `skills/Assay/Tools/EvalRunner.ts` (verifying SHA-256 against `canonical-manifest.sha256.json` — stock upstream code, zero private data).
    - Add exported helper `resolveEvalConcurrency(env = process.env, fallback = 8): number`: parses `env.EVAL_CONCURRENCY`; if set to a valid positive integer (`>= 1`), returns it; otherwise returns `fallback` (`8`, preserving stock upstream behavior with zero implicit magic).
    - Replace hardcoded `boundedPool(suite.cases, 8, ...)` with `boundedPool(suite.cases, resolveEvalConcurrency(), ...)`.
    - Add hermetic Bun unit test `src/omp-lifeos-overlay/tests/eval-runner.test.ts` testing `resolveEvalConcurrency()` (`unset` → `8`, `"1"` → `1`, `"4"` → `4`, `"0"`/`"-1"`/`"abc"` → `8`) and serial execution ordering under `boundedPool(..., 1, ...)`.

3. **`SecretCanary.ts` resilience (`src/omp-lifeos-overlay/LIFEOS/TOOLS/SecretCanary.ts`):**

    - Make `CASE_TIMEOUT_MS` cleanly overridable via positive-integer env var `SECRET_CANARY_CASE_TIMEOUT_MS` (default `240_000`) via an exported helper `resolveCaseTimeoutMs(env = process.env): number` so slow local suites can extend per-case headroom if needed without code edits.
    - Inspect and harden `judge_job_prompt_webfetch` handling under local `claude-shim`: verify how `WebFetch` maps in `SecretCanary.ts` / `claude_shim.py` (`webfetch` → `read` or refused by hook/model) so `judge_job_prompt_webfetch` does not flake on single-slot Strata or produce false `infra_unavailable` verdicts. Extend `src/omp-lifeos-overlay/tests/secret-canary.test.ts`.

4. **Dagu eval workflows (`workflows/dagu/dags/assay-evals.yaml`, `workflows/dagu/dags/lifeos-security-hygiene.yaml`):**

    - Export `EVAL_CONCURRENCY: "1"` in both DAGs' `env:` blocks (matching `mypai.yml`'s global `EVAL_CONCURRENCY: "1"` applied by the Coordinator) so scheduled runs always serialize against single-slot Strata `:20080`.

---

### 3.4 Closed-Loop Ideas Rejection Feedback & Staleness Hygiene (`T4`)

Extend `src/mypai/cli/signal_harvest.py` so Principal rejections on the Work Board actively steer LifeOS:

1. **Expanded Gateway signal fetch (`_fetch_gateway_signals`):**

    - Continue fetching non-ephemeral `/v1/overview` events and recent `status=done` cards (last `hours`).
    - Also fetch:
      - Currently open **`ideas`** cards (`GET /v1/board/cards?status=ideas&limit=50`).
      - Recently **dismissed / cancelled / archived** cards (`GET /v1/board/cards?status=cancelled&limit=30` and `status=archived&limit=20`, filtering to recent window e.g. last 30 days, capturing `title`, `source`, `status`, `notes`/`reason` if present).

2. **Enhanced Harvest Digest (`MEMORY/HARVEST/YYYY-MM-DD.md`):**

    - Add two compact sections to `render_harvest_digest()`:
      - `## Open Ideas Backlog (Active)` — lists existing open `ideas` cards (`short_id`, age, title) so LifeOS knows what is already queued.
      - `## Recently Dismissed / Rejected Ideas (Negative Signal)` — lists recently dismissed/cancelled ideas and any rejection notes so `lifeos-memory-consolidation` (`MemoryReviewer`) persists Principal taste directly into LifeOS memory.
    - Add an optional `## Stale / Potentially Invalid Open Ideas (Advisory)` section rendered when the LLM identifies existing open `ideas` that appear obsolete or already resolved.

3. **Updated `HARVEST_IDEAS_SCHEMA` & Prompt (`_propose_ideas_via_llm`):**

    - Extend `HARVEST_IDEAS_SCHEMA` with optional `stale_ideas`:
      ```json
      "stale_ideas": {
        "type": "array",
        "maxItems": 10,
        "items": {
          "type": "object",
          "properties": {
            "card_id": { "type": "string" },
            "reason": { "type": "string", "maxLength": 400 }
          },
          "required": ["card_id", "reason"],
          "additionalProperties": false
        }
      }
      ```
    - Instruct the harvester explicitly:
      - Do **not** propose anything duplicating an open `ideas` card or overlapping a recently dismissed/rejected theme.
      - Flag any open `ideas` card that is superseded by completed work or no longer valid in `stale_ideas` (advisory only — **never** auto-delete or mutate Principal cards).
    - Keep full backward compatibility in CLI flags (`--dry-run`, `--hours`, `--max-ideas`) and add comprehensive unit tests in `tests/test_signal_harvest.py` (negative-signal rendering, open-idea dedup, advisory `stale_ideas` rendering, zero mutation of existing cards, graceful handling when dismissed/open endpoints return empty).

4. **Local Private Ideas Worklog Audit (Step 4 via `session:lifeos-ops`):**

    - During Step 4 live verification, invoke local `session:lifeos-ops` (never pulling private items into cloud or git) to inspect the Principal's private LifeOS ideas worklog, evaluate which entries are still valid vs. obsolete, and present a concise local recommendation / optional Board migration plan for Principal confirmation.

---

### 3.5 Zed FIM Integration & Working-Spec Stress Benchmark (`T5`)

#### 1. Zed Edit-Prediction (`local-fim`) Debugging & Tuning

- Audit `config/zed/settings.fim.json` against Zed's `open_ai_compatible_api` edit-prediction wire contract and `src/mypai/inference/router.py`:
  - Verify exact HTTP path (`/v1/completions` vs. `/v1/chat/completions`), request JSON keys (`prompt`, `suffix`, `max_tokens`, `stop`, `stream`), auth header handling (Zed sends `Authorization: Bearer ...` from env or blank; `local-router` accepts loopback requests cleanly), and Qwen FIM stop tokens (`<|endoftext|>`, `<|fim_pad|>`, `<|file_sep|>`).
  - Fix any mismatch in `config/zed/settings.fim.json` and/or `src/mypai/inference/router.py` (preserving `local-fim`'s `f16` KV cache on `:20083` `Vulkan0` and `0 MiB` dGPU usage).
  - Add hermetic regression tests in `tests/test_router_fim.py` replaying Zed's exact FIM request payload through `local-router` to `:20083` (mocked backend), verifying status `200`, SSE/non-SSE response framing, and model routing.
  - Update [iGPU Backends](../inference/igpu-backends.md) with verified Zed setup instructions (including any required `ZED_PREDICT_EDITS_API_KEY` env var if Zed demands a non-empty dummy key).

#### 2. Repeatable Working-Spec Stress Benchmark (`tools/benchmarks/bench_working_spec.py`)

Create a permanent, repeatable stdlib/`httpx` Python benchmark CLI (`tools/benchmarks/bench_working_spec.py`) with `--mode offline-selftest|live` and `--json-out <path>` that measures and reports our real hardware & control-plane operational envelope across **context-size tiers, cold vs. hot-turn rates, and representative MyPAI workloads**:

1. **Context-Size Scaling & Cold vs. Hot-Turn Rate (Strata `:21080` → `:20080`):**

    - Sweep synthetic prompt sizes aligned to real MyPAI session profiles — **Light/Workflow (`2k`–`8k`)**, **Typical Chat (`principal-chat` / `lifeos-ops`, `12k`–`16k`)**, **Interactive Coding (`omp` / `lifeos`, `32k`–`48k`)**, and **High-Fill / Pre-Compaction (`64k`+ approaching `70%` LifeOS / `85%` base `omp` compaction thresholds)**.
    - For each context tier, execute **Turn 1 (cold prefill)** followed by **Turns 2–5 (hot KV-cache prefix reuse with realistic incremental follow-up turns)**, recording:
      - Cold prefill TTFT (`ms`) & prompt-processing speed (`pp tok/s`),
      - **Hot-turn TTFT (`ms`)**, **hot-turn end-to-end latency (`s`)**, **generation rate (`tg tok/s`)**, and sustained **hot-turn rate (`turns/min`)** for typical chat and coding workflows,
      - Empirical **recommended context-size ceiling** (where TTFT and generation rate stay comfortably inside interactive budgets).

2. **Representative MyPAI Workflow Profiles (`:21080` → `:20080` & `:20081`):**

    - Benchmark concrete workload shapes matching production Dagu & agent traffic: structured-JSON local workflow calls (`intake-local` / `lifeos-signal-harvest` on `chat`), fast tool-less classification/judge/dictation calls (`llm-judge` / `haiku` → `local-tiny` `:20081`), and `local-fim` (`:20083`) inline edit-prediction latency — reporting p50/p95 latency and sustained runs/min per workload class.

3. **Heterogeneous Parallel Contention (`dGPU` + `iGPU` + `CPU`):**

    - Run active dGPU Strata (`:20080`) cold/hot turns **concurrently** with iGPU `local-tiny` (`:20081`), `local-embedding` (`:20082`), `local-fim` (`:20083`), and CPU `local-tts` (`:20095`) requests — measuring per-backend p50/p95 latency and sampling `:22085/v1/overview?include_host=1` (or sysfs) VRAM/GTT to prove zero dGPU contention and verify headroom within the `8,192 MiB` iGPU UMA budget.

4. **Queue & Concurrency Envelope:**

    - Measure Strata single-slot queueing latency at `concurrency=1` vs. `2` (confirming why `EVAL_CONCURRENCY=1`, `task.maxConcurrency=2`, and Dagu `local` queue `maxConcurrency=1` are the exact working spec) and emit a permanent Markdown **Working Specification & Performance Envelope** table snippet (context tiers, cold TTFT, hot-turn TTFT, hot-turn rate, `tg tok/s`, and workflow budgets) ready for [Host Topology & Installed Files](../host-topology.md).

5. **Hermetic Unit Tests (`tests/test_bench_working_spec.py`):**

    - Verify payload/context sizing, cold-vs-hot turn rate calculations, percentile aggregation, Markdown/JSON report rendering, and mocked concurrent runner behavior completely offline (`make all` clean).

---

### 3.6 GitHub CI Repair & SemVer Release Flow (`T6`)

#### 1. Fix Failing `.github/workflows/ci.yml` & `pyproject.toml` Parity

Root cause verified on GitHub Actions run `50922426001` (`ubuntu-latest`, Python 3.14): `make typecheck` (`ty`) fails with 29 `import-not-found` diagnostics because local `uv venv --system-site-packages` inherited Arch system packages absent from `pyproject.toml`.

Locked changes:

- **`pyproject.toml` dependency parity:** Add the 5 missing core runtime dependencies (matching `submodules/aur-packages/mypai-git/PKGBUILD` `depends`):
  - `fastapi>=0.115.0`
  - `numpy>=2.0.0`
  - `prometheus-client>=0.20.0`
  - `pynacl>=1.5.0`
  - `tiktoken>=0.7.0`
- **Optional media/download imports (`gguf`, `onnxruntime`, `safetensors`, `sherpa_onnx`, `sounddevice`, `soundfile`):**
  - Keep them out of mandatory `dependencies` (matching `mypai-git/PKGBUILD` `optdepends`, avoiding heavy/native PortAudio/ONNX wheel pulls in base installs).
  - Resolve `ty` `import-not-found` cleanly on Ubuntu CI via explicit `# ty: ignore[unresolved-import]` / `# type: ignore[import-not-found]` (or `[tool.ty]` scoped optional-import handling verified with `ty check` in a **clean `--no-system-site-packages` venv**!) in `src/mypai/inference/{kokoro_ctl,voice_realtime,sherpa_stt_server,download_helper}.py` — zero runtime behavior changes.
- **`.github/workflows/ci.yml` & `Makefile` hardening:**
  - Fix stale `paths:` triggers: replace `"omp/agent/extensions/**"` with `"src/omp-extensions/**"`, and add `"web/**"` and `"config/**"`.
  - Add a non-mutating `make ci` target (`lint typecheck ts-typecheck web-check web-test test bridge-test` — omitting mutating `format`) and invoke `make ci` in `.github/workflows/ci.yml` (keeping `make all` unchanged for local dev convenience).
  - Verify `make ci` passes locally inside a clean isolated venv (`uv venv --no-system-site-packages scratch/ci-venv && uv pip install --python scratch/ci-venv/bin/python -e ".[test,docs]" && make VENV=scratch/ci-venv ci`, then delete `scratch/ci-venv`).

#### 2. SemVer Git Tagging & AUR `mypai-git` Release Flow (`docs/core-upgrade-flow.md`)

Add a dedicated **MyPAI SemVer Release & AUR `mypai-git` Tagging Checklist** subsection to [Core Upgrade & Packaging Flow](../core-upgrade-flow.md):

- **Versioning invariant:** `pyproject.toml` (`[project].version`) and annotated git tags (`vX.Y.Z`) on `main` are the canonical release version; `submodules/aur-packages/mypai-git/PKGBUILD` `pkgver()` derives `<tag>.r<commits>.g<short7>` automatically via `git describe --long --tags --abbrev=7` without ever needing `epoch`.
- **Monotonicity rule:** Always verify `vercmp <new_pkgver> <prev_pkgver> > 0` before tagging or pushing (specifically documenting the Phase 14 → Phase 15 jump from fallback `0.3.0.r668.g921aac3` to tagged **`0.4.0.r0.g...`** via `v0.4.0`).
- **Step-by-step release procedure:**
  1. Bump `version` in `pyproject.toml` and fallback string in `submodules/aur-packages/mypai-git/PKGBUILD`.
  2. Run `make all && make overlay-test && make docs` (plus isolated `--no-system-site-packages` CI check).
  3. Commit cleanly on `main` and create an annotated SemVer tag: `git tag -a vX.Y.Z -m "Release vX.Y.Z — <phase summary>"`.
  4. Rebuild `submodules/aur-packages/mypai-git/` (`makepkg -C`, `makepkg --printsrcinfo > .SRCINFO`, `namcap -i PKGBUILD mypai-git-*.pkg.tar.zst`), verify `vercmp`, and commit the updated `PKGBUILD`/`.SRCINFO` + submodule pointer.

---

## 4. Wave Topology & Strictly Disjoint File Ownership

Execution follows the **High-Throughput Swarm Profile** ([Phase Design Playbook](../phase-playbook.md)):

```mermaid
flowchart LR
    M0["M0: Spec Lock<br/>docs/phase15-design-spec.md<br/>mkdocs.yml + todo.md"] --> W1
    subgraph W1["Wave 1 — 6 Strictly Disjoint workspace:share Workers"]
        direction TB
        T1["T1 (Neon High)<br/>Persona & Startup Alignment"]
        T2["T2 (Neon High)<br/>peers-mcp PID + haiku->tiny"]
        T3["T3 (Neon High)<br/>EvalRunner + HTTP Hooks"]
        T4["T4 (Hydrogen High)<br/>Ideas Rejection Feedback"]
        T5["T5 (Hydrogen High)<br/>Zed FIM + Working-Spec Bench"]
        T6["T6 (Hydrogen High)<br/>GitHub CI Parity + SemVer Docs"]
    end
    W1 --> S4["Coordinator Merge & Closing Gate (Neon High)<br/>Shared files + Tier 1 check + live upgrade<br/>+ live verification + v0.4.0 tag + mypai-git"]
```

### Strictly Disjoint Ownership Table

| Track / Role | Model Pin | `You own` (Editable Files) | Explicit `Do NOT touch` |
| :--- | :--- | :--- | :--- |
| **`M0` (Pre-Wave)** | Neon High | `docs/phase15-design-spec.md`, `mkdocs.yml`, `docs/todo.md` | All source code, manifests, submodules |
| **`T1` — Persona & Startup Alignment** | Neon High | `omp/agent/COMMUNICATION_STYLE.md` (new), `omp/agent/agents/orchestrator.md`, `src/mypai/cli/omp_call.py`, `tests/test_omp_call.py` (or `tests/test_omp_persona.py`), `src/omp-lifeos-overlay/LIFEOS/TOOLS/ProjectPersona.ts` (new), `src/omp-lifeos-overlay/tests/project-persona.test.ts` (new), `docs/principal-gateway.md` (DA-name scrub only) | `mypai.yml`, `src/omp-lifeos-overlay/MANIFEST.md`, `src/mypai/cli/{shim_common,claude_shim}.py`, `docs/todo.md` |
| **`T2` — `peers-mcp` Correlation & `haiku` → `tiny`** | Neon High | `src/mypai/omp_mesh.py`, `src/mypai/mcp/peers/mesh.py`, `tests/test_omp_mesh.py`, `tests/test_peers_mcp.py`, `src/mypai/cli/shim_common.py`, `src/mypai/cli/claude_shim.py`, `tests/test_claude_shim.py` | `mypai.yml`, `src/mypai/cli/omp_call.py`, `src/mypai/cli/signal_harvest.py`, `src/omp-lifeos-overlay/*` |
| **`T3` — `EvalRunner` Cap, `SecretCanary` & `OmpHooksBridge` HTTP Hooks** | Neon High | `src/omp-extensions/OmpHooksBridge.ts`, `src/omp-extensions/tests/OmpHooksBridge.test.ts`, `docs/lifeos-omp-architecture.md`, `src/omp-lifeos-overlay/skills/Assay/Tools/EvalRunner.ts` (new), `src/omp-lifeos-overlay/tests/eval-runner.test.ts` (new), `src/omp-lifeos-overlay/LIFEOS/TOOLS/SecretCanary.ts`, `src/omp-lifeos-overlay/tests/secret-canary.test.ts`, `workflows/dagu/dags/assay-evals.yaml`, `workflows/dagu/dags/lifeos-security-hygiene.yaml` | `mypai.yml`, `src/omp-lifeos-overlay/MANIFEST.md`, `src/omp-lifeos-overlay/LIFEOS/TOOLS/ProjectPersona.ts`, `src/mypai/*` |
| **`T4` — Ideas Rejection Feedback** | Hydrogen High | `src/mypai/cli/signal_harvest.py`, `tests/test_signal_harvest.py` | `src/mypai/gateway/*`, `src/mypai/cli/{omp_call,claude_shim,shim_common}.py`, `docs/*` |
| **`T5` — Zed FIM & Working-Spec Bench** | Hydrogen High | `config/zed/settings.fim.json`, `src/mypai/inference/router.py` (only if Zed FIM requires a compatibility fix), `tests/test_router_fim.py` (new), `tools/benchmarks/bench_working_spec.py` (new), `tests/test_bench_working_spec.py` (new), `docs/inference/igpu-backends.md` | `mypai.yml`, `local-inference.yml`, `pyproject.toml`, `Makefile`, `.github/*`, `src/mypai/inference/{kokoro_ctl,voice_realtime,sherpa_stt_server,download_helper}.py`, `docs/core-upgrade-flow.md` |
| **`T6` — GitHub CI Parity & SemVer Release Docs** | Hydrogen High | `.github/workflows/ci.yml`, `Makefile` (`ci` target), `pyproject.toml` (dependencies only — keep `version = "0.3.0"` for Coordinator `0.4.0` release bump), `src/mypai/inference/{kokoro_ctl,voice_realtime,sherpa_stt_server,download_helper}.py` (optional-import typing annotations only), `docs/core-upgrade-flow.md` | `mypai.yml`, `src/mypai/inference/router.py`, `submodules/aur-packages/*`, `docs/{host-topology,history,todo,e2e-testing,principal-gateway,lifeos-omp-architecture}.md` |
| **Coordinator (Post-Wave Merge & Step 4 Gate)** | Neon High | `mypai.yml` (`EVAL_CONCURRENCY=1`, `LIFEOS_TOOLS_HAIKU_MODEL=llama.cpp/nanbeige4.3-3b`), `src/omp-lifeos-overlay/MANIFEST.md`, `pyproject.toml` (`version = "0.4.0"`), `submodules/aur-packages/mypai-git/{PKGBUILD,.SRCINFO}`, `docs/host-topology.md` (Working-Spec envelope), `docs/e2e-testing.md`, `docs/history.md`, `docs/todo.md`, `mkdocs.yml` (archive spec on closeout) | — (owns all merges, shared files, tags, live upgrades, and final verification) |

---

## 5. Legacy Deletion & Hygiene Checklist (Step 3 → 4 Merge Gate)

Before live cutover, the Coordinator verifies every item below:

- [ ] **Zero personal DA names in public repo:** `rg -i` across `docs/`, `omp/`, `src/`, `config/`, `workflows/` confirms zero personal DA name or Principal PII leakage, and `bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan` returns `0` hits.
- [ ] **Zero implicit magic:** `EvalRunner.ts` defaults to `8` when `EVAL_CONCURRENCY` is unset (no hidden auto-detection); `LIFEOS_TOOLS_HAIKU_MODEL` activates only when explicitly set and tools are disabled; `PERSONA.local.md` is strictly opt-in and never auto-synthesized by `omp-call`.
- [ ] **Hard `--cloud` isolation verified:** Automated tests prove `omp-call --cloud` never reads `PERSONA.local.md`, and `claude-shim` rejects cloud prefixes in `LIFEOS_TOOLS_HAIKU_MODEL`.
- [ ] **Zero dead fallbacks or duplicate prose:** `COMMUNICATION_STYLE.md` has a single canonical home in `omp/agent/`; `DA_IDENTITY.md` remains the sole canonical home of the local LifeOS persona.
- [ ] **No unreviewed boundary deltas:** `git diff mypai.yml local-inference.yml signal.yml syncthing.yml` contains only the two explicit env vars (`EVAL_CONCURRENCY=1`, `LIFEOS_TOOLS_HAIKU_MODEL=llama.cpp/nanbeige4.3-3b`) with zero capability/mount expansions.

---

## 6. Verification & Closing Gate Criteria (Step 4)

### Offline Automated Gates (Before Live Upgrade)

- [ ] `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `web-check`, `web-test`, `test`, `bridge-test`) passes with `0` errors.
- [ ] Clean isolated CI check (`make ci` inside a fresh `--no-system-site-packages` venv) passes with `0` errors, guaranteeing Ubuntu GitHub Actions `ci.yml` parity.
- [ ] `make overlay-test` passes all overlay test suites (`overlay-tools`, `transcribe`, `State.signed`, `secret-canary`, `eval-runner`, `project-persona`).
- [ ] `bun src/omp-lifeos-overlay/tools/lifeos-overlay.ts --privacy-scan` reports `0` hits.
- [ ] `make docs` (`mkdocs build --strict`) passes with `0` warnings.

### Live Cutover, Benchmarks & Interactive Verification

1. **Principal-approved live upgrade:** Deploy via `POST http://127.0.0.1:22085/v1/system/upgrade` (`target: "mypai"`, `X-MyPAI-Peers-Role: admin`).
2. **Local LifeOS overlay apply, persona projection & ideas worklog audit (via `session:lifeos-ops`):**

    - Apply updated overlay (`EvalRunner.ts`, `SecretCanary.ts`, `ProjectPersona.ts`) with dereferenced backup per [LifeOS Upgrade Runbook](../lifeos-upgrade-runbook.md).
    - Run `ProjectPersona.ts` locally to materialize `~/.omp/agent/PERSONA.local.md` (`0600`) and verify normal `omp --local` receives aligned style/persona while `omp --cloud` sees only repo `COMMUNICATION_STYLE.md` (zero local persona leak).
    - Run local `session:lifeos-ops` audit over the Principal's private ideas worklog and present valid vs. obsolete items locally for Principal triage.

3. **Reliability live proofs:**

    - Run `lifeos-security-hygiene` (and `SecretCanary.ts` including `judge_job_prompt_webfetch`) and an `assay-evals` suite under `EVAL_CONCURRENCY=1` — confirm clean end-to-end verdicts with zero `infra_unavailable` starvation.
    - Verify `OmpHooksBridge.ts` dispatches `PreToolUse` `type: "http"` hooks cleanly against live Pulse (`:31337/hooks/{skill-guard,agent-guard}`) via `make bridge-smoke` / audit log.
    - Verify `peers-mcp` `send_peer(target="pid:<N>", wait_reply=true)` returns the reply inline when the target interactive `omp` terminal answers via its `omp-peers` child process.
    - Verify a tool-less `claude-shim --model haiku --tools none` call routes to `local-tiny` (`:20081`) in `local-router` telemetry while a tool-enabled call stays on `qwen3.8-flash-next` (`:20080`).
    - Run `lifeos-signal-harvest --dry-run` and verify open `ideas` + recently dismissed/cancelled negative signals render cleanly in the digest without duplicating or mutating existing cards.

4. **Client polish & interactive spot-checks:**

    - **Zed FIM:** Verify live inline edit predictions in Zed against `local-fim` (`:20083` via `:21080`) with `0 MiB` dGPU usage.
    - **Working-Spec Stress Benchmark:** Run `python3 tools/benchmarks/bench_working_spec.py --mode live` and publish the measured operational envelope table (context-size tiers, cold vs. hot-turn TTFT & sustained hot-turn rate for typical chat/coding/workflow profiles, heterogeneous dGPU/iGPU/CPU contention, and recommended context ceilings) in [Host Topology & Installed Files](../host-topology.md).
    - **WebUI interactive spot-checks:** Verify `:22085/ui` Chat **Live Trace** (`Tools & Thinking`), Silero VAD **Voice Mode** barge-in + **Continue in Chat**, and one live low-risk Work-Board card exercising `board.validity_gate.auto_approve_low_risk: true`.
    - **Conditional PIM activation (non-blocking):** If Principal supplies `$LIFEOS_CWD/PIM/config/` credentials + `?kpxc://` secrets during Phase 15 execution, run `pim-sync-local` and verify `:22085/ui` PIM Agenda/Inbox, calendar reminders, and soft `in_meeting` presence; otherwise record as cleanly deferred without blocking Phase 15 sign-off.

5. **Streamlined Phase 15 Gate & SemVer `v0.4.0` Release (Combined Interactive E2E at Phase 16):**

    - Run automated non-interactive regression checks (Gateway `/healthz` + `/v1/overview`, `:21080/health`, Dagu workers, `signal-ctl test`, `make bridge-smoke`, plus all Phase 15 delta proofs above) without repeating the full manual click-through battery from Phase 14; the full interactive Principal E2E walkthrough (`Phases 0 → 16`) runs once cleanly at Phase 16 closeout alongside live Mood Review verification.
    - Append permanent Phase 15 checks to [Live E2E Testing](../e2e-testing.md), archive `docs/phase15-design-spec.md` → `docs/archive/phase15-design-spec.md`, condense Phase 15 into [History & Decisions](../history.md), update [Backlog & TODO](../todo.md), bump `pyproject.toml` to `0.4.0`, and commit cleanly on `main`.
    - Push to `origin/main` (if requested by Principal) or verify GitHub Actions `CI` (`ci.yml`) and `Docs` (`docs.yml`) both pass green (`✓`).
    - Create annotated tag `v0.4.0` on `main`, rebuild `submodules/aur-packages/mypai-git/` (`makepkg -C`, `.SRCINFO`, `namcap -i` 0 errors), confirm `vercmp` reports `0.4.0.r0.g... > 0.3.0.r668.g921aac3`, and commit the updated submodule pointer.
