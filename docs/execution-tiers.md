# Execution Tiers: What Calls What

Canonical contract for every agent and utility invocation in MyPAI, plus verified invariants for `omp-call`, `agy-call`, `llm-call`, `local-media`, `claude-shim`, `codex-shim`, `board-stage`, `lifeos-signal-harvest`, turn telemetry, `:21080` `X-Client-Id` attribution, and Dagu. See [Diagrams](diagrams.md#2-execution-tiers-what-calls-what) for the compact schematic.

## 1. Unified 3-Tier Execution Separation (What Calls What)

All agent and model invocations across MyPAI follow a strict **3-tier calling separation** (plus the interactive TUI/GUI baseline) so flags, memory isolation, Strata slot hygiene, MCP recursion prevention, turn telemetry, and visibility/steering rules have a single canonical owner per tier (zero duplicated switches across callers):

```mermaid
flowchart LR
    subgraph Callers["Callers"]
        U["User Terminal / IDE"]
        H["LifeOS Hooks / Pulse Judges / Review.ts"]
        D["Dagu :22080 (mypai-dagu & local/cron workers)"]
        PM["peers-mcp"]
        GW["Gateway :22085 (sessions & routing.controller)"]
    end

    subgraph TierA["Tier A: Stateless Micro-Call & Shims"]
        CS["bin/claude-shim & bin/codex-shim\n(omp -p --no-extensions --profile=isolated, local-only)"]
        LC["bin/llm-call & bin/local-media\n(stateless single-turn LLM & media/xberg)"]
    end

    subgraph TierB["Tier B: Canonical Ephemeral / Workflow Runners (One-Shot)"]
        EO["bin/omp-call --local --ephemeral / --workflow\n(memory:off, --no-judge/--no-spotlight, local-tools)"]
        EL["bin/omp-call --local --lifeos --ephemeral / --workflow\n(profile local-lifeos, memory:off, OMP_EPHEMERAL=1)"]
        EA["bin/agy-call --ephemeral / --workflow\n(profile headless-agy, --disable-slash-commands, AGY_EPHEMERAL=1)"]
        BS["bin/board-stage & bin/lifeos-signal-harvest\n(Work Board stage CLI & nightly signal harvest)"]
    end

    subgraph TierC["Tier C: Steerable Multi-Turn Sessions"]
        OR["omp --mode rpc / --mode=rpc-ui (joins daemon.sock)"]
        AA["agy acp (mcpServers: [])"]
        TUI["omp / lifeos / agy / antigravity (Interactive)"]
    end

    H --> CS
    D --> LC & EO & EL & EA & BS
    PM -- "run_once" --> EO & EL & EA
    GW -- "peer-controller" --> EL
    PM -- "spawn_peer" --> OR & AA
    GW -- "principal-chat" --> OR
    U --> TUI
```

### Caller-Perspective Matrix

| Perspective / Tier | Entrypoints & Callers | Context & Prompting | Exact Flags, Env & Isolation | MCP Spine, Voice & Steering |
| :--- | :--- | :--- | :--- | :--- |
| **Interactive TUI / GUI** | Thin outer wrappers `omp` (`omp-call --local`), `lifeos` (`omp-call --local --lifeos`), `agy` (`agy-call`), and `antigravity` (user terminal & IDE) | Persistent session, repo/LifeOS `cwd`, Mnemopi active on `omp` (disabled on `lifeos` via `lifeos-config.yml` / LifeOS `USER/MEMORY`); `omp-call --local` composes `APPEND_SYSTEM.md` + local-only `0600` `PERSONA.local.md` (skipped on `--cloud`, `--ephemeral`, `--workflow`, `--lifeos`, and `--no-local-persona`) | Normal config (`~/.omp/agent` or `~/.gemini`); `omp-call --local --lifeos` selects `--profile local-lifeos` on host, validates `~/agent-private/lifeos` inside sandbox, hard-rejects `--cloud --lifeos`, and appends LifeOS `v10.0.311.1` startup files (`LIFEOS/CONSTITUTION.md` + `StartupContext.ts` identity/preferences) + `LIFEOS_OMP_APPEND_SYSTEM.md`; exports `MYPAI_CALLER_{SOURCE,TYPE,LLM}` | Full MCP spine (`local-tools`, `peers-mcp` with `PEERS_ROLE=admin` / `--role=admin`, `principal-mcp`, `workflow-mcp`); `OmpHooksBridge.ts` & voice active on `lifeos` (`OMP_VOICE=0` or `--quiet` opts out); `omp`/`lifeos` join `daemon.sock`; interactive `agy` fires `agy-telemetry-hook` on `Stop` |
| **Tier A — Single-Shot Shims (`claude` / `codex`)** | `bin/claude-shim` (`src/mypai/cli/claude_shim.py` → `claude`) and `bin/codex-shim` (`src/mypai/cli/codex_shim.py` → `codex`, sharing `shim_common.py`), called by LifeOS Pulse / judges / `Review.ts` (`Inference.ts`) | `claude-shim`: `--system-prompt`/`--append-system-prompt`, `--input-format`/`--output-format` (`json\|text\|stream-json`), images; `codex-shim`: exact `Inference.ts:796-850` `codex exec` surface (`--model`, `-c model_reasoning_effort`, `--sandbox read-only`, `--skip-git-repo-check`, `--ephemeral`, `--cd`, `-o <finalFile>`, `-i <img>...`, stdin `-`) paired with synthetic `~/.codex/auth.json` (`0600`) | `omp -p --no-session --no-skills --no-rules --no-title --no-judge --no-spotlight --only-mcp=local-tools --no-extensions --no-context-files --profile=isolated --mode=json`; `OMP_EPHEMERAL=1`; fresh `OMP_SESSION_ID` UUID; **local-only** (`CLOUD_PROVIDERS` / `CROSS_VENDOR.openai*` mapped onto `$LIFEOS_TOOLS_MODEL_NAME`, and `claude-shim --model haiku` with `--tools none` routes onto `llama.cpp/nanbeige4.3-3b` `:20081`); exports `MYPAI_ROUTER_CLIENT_ID=lifeos`; `claude-shim` supports `LIFEOS_BRIDGE=1` (stripped from child env); emits `CL-<uuidv7>` turn telemetry | `local-tools` only when tools enabled (`--no-tools` disables all MCPs; when `LIFEOS_BRIDGE=1` with no tools, `claude-shim` swaps `--no-tools` for `--tools=`); silenced automatically via `OMP_EPHEMERAL=1`; stateless (no `daemon.sock`) |
| **Tier A — Stateless Single-Turn LLM & Media (`llm-call`, `local-media`)** | `bin/llm-call` (`src/mypai/cli/llm_call.py`) and `bin/local-media` (`src/mypai/cli/local_media.py`), called by Dagu DAGs, `board-stage`, and `lifeos-signal-harvest` | `llm-call`: `--system` / `--system-file`, `--prompt-file` / stdin `-`, `--json-schema`, repeatable `--image`, `--role chat\|fast\|tiny`, `--fallback`, `--json` envelope; `local-media`: `transcribe`, `speak`, `embed`, `image`, `extract`, `models` | `llm-call` enforces mutually exclusive `--local \| --cloud`: `--local` hits `:21080/v1/chat/completions` directly (zero `omp` startup latency) with `X-Client-Id`, `X-MyPAI-Call-Id`, native `response_format` JSON schema, and base64 `image_url`; `--cloud` delegates to `agy-call --workflow` (or `omp-call --cloud --workflow` with `--runner omp`), holding zero raw cloud keys. `local-media` directly imports `LocalMediaClient` + `extract_document` (`xberg`) from `mypai.mcp.local_tools`. Both accept `--source` and `--parent-call-id` and emit turn telemetry | Zero MCP recursion; zero `omp` startup on `--local` / media calls |
| **Tier B — Ephemeral Full-Agent (`omp-call --ephemeral` / `--workflow`)** | `bin/omp-call --local\|--cloud --ephemeral` (or `--workflow` in Dagu steps), called by **Dagu** steps, `board-stage`, & **`peers-mcp:run_once`** | Coding: `~/.omp/agent` + caller `--cwd` | Copies `config.yml` into temp `PI_CODING_AGENT_DIR` with `memory.backend: off`; `HISTFILE=/dev/null`; `OMP_EPHEMERAL=1`; `MYPAI_PRINCIPAL_ROUTING=0`; exports `MYPAI_CALLER_{SOURCE,TYPE,LLM}` and `MYPAI_PARENT_CALL_ID`; emits `CL-<uuidv7>` turn telemetry; runs `omp --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools` (`--workflow` implies `--ephemeral --silent`, runs `-p --mode=json`) | `local-tools` only (zero MCP recursion); voice silenced by `OMP_EPHEMERAL=1` / `--silent`; orchestrator-owned visibility (`peers-mcp:list_peers` `<run_id>/workflow:<dag>:<step>`, `actable: false`, Dagu Web UI, no `daemon.sock` steering) |
| **Tier B — Ephemeral LifeOS (`omp-call --local --lifeos --ephemeral` / `--workflow`)** | `bin/omp-call --local --lifeos --ephemeral` (or `--workflow`), called by **Dagu** (`mypai-dagu-local`) & Gateway `routing.controller:` (`peer-controller`) | LifeOS: `v10.0.311.1` startup files (`LIFEOS/CONSTITUTION.md` + `StartupContext.ts` identity/preferences) + `LIFEOS_OMP_APPEND_SYSTEM.md` (or `--no-lifeos-prompt --append-prompt-file` for `peer-controller`) + `--cwd "$LIFEOS_CWD"` (`~/agent-private/lifeos`) | Selects `--profile local-lifeos` on host (`--cloud --lifeos` rejected); copies `config.yml` into temp `PI_CODING_AGENT_DIR` with `memory.backend: off`; `HISTFILE=/dev/null`; `OMP_EPHEMERAL=1`; `MYPAI_PRINCIPAL_ROUTING=0`; `MYPAI_CALLER_LLM=local`; exports `MYPAI_ROUTER_CLIENT_ID=lifeos`; emits `CL-<uuidv7>` turn telemetry | Same as `omp-call --local --ephemeral` (`local-tools` only, `OmpHooksBridge.ts` voice silenced automatically by `OMP_EPHEMERAL=1`) |
| **Tier B — Ephemeral Cloud Agent (`agy-call --ephemeral` / `--workflow`)** | `bin/agy-call --ephemeral` (or `--workflow`), called by **Dagu** cloud steps, `llm-call --cloud`, `board-stage`, & **`peers-mcp:run_once`** | Cloud coding / review in target `working_dir` | Selects `--profile headless-agy` on host; exports `AGY_EPHEMERAL=1`, `HISTFILE=/dev/null`, `MYPAI_PRINCIPAL_ROUTING=0`, `MYPAI_CALLER_{SOURCE,TYPE,LLM}` (`<pid>/agy`, `headless-harness\|workflow`, `cloud`), `MYPAI_PARENT_CALL_ID`, emits `CL-<uuidv7>` turn telemetry, passes `agy --disable-slash-commands`. `--workflow` implies `--ephemeral --silent` and passes `--output-format stream-json --print-timeout <val>` (plus `--dangerously-skip-permissions` only after an explicit `approval:` gate) `-p "${prompt}"` | `local-tools` stays available while `AGY_EPHEMERAL=1` makes `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast (`exit 1`); orchestrator-owned visibility |
| **Tier B — Work Board & Harvest CLIs (`board-stage`, `lifeos-signal-harvest`)** | `bin/board-stage` (`src/mypai/cli/board_stage.py`, called by all 8 stage DAGs + `daily-digest`) and `bin/lifeos-signal-harvest` (`src/mypai/cli/signal_harvest.py`, called by `lifeos-memory-consolidation`) | Stage-scoped typed subcommands (`authorize`, `complete`, `intake`, `plan`, `build`, `verify-deterministic`, `verify-audit`, `ship`, `list-ideas`) and 24h non-ephemeral Gateway digest harvesting | `board-stage authorize` verifies Postgres proof-of-dispatch (`<100 ms`) and prints resolved kernel-isolated `work_root`; `board-stage` propagates `MYPAI_PARENT_CALL_ID` to `llm-call` / `omp-call` / `agy-call` and invokes `render-diff-html`. `lifeos-signal-harvest` runs strictly on `mypai-dagu-local`, writes `$LIFEOS_CWD/MEMORY/HARVEST/YYYY-MM-DD.md`, and proposes `<= 3` `LOCAL` `Ideas` | Zero raw `curl`/`jq` glue in YAML; strict `LOCAL`/`CLOUD` lane enforcement |
| **Tier C — Persistent Steerable Workers** | `peers-mcp:spawn_peer` (`omp-rpc`, `lifeos-rpc`, `agy-acp`) and Signal `principal-chat` (`lifeos --rpc-ui` / `omp-call --local --lifeos --rpc-ui`) | `omp-rpc`: `~/.omp/agent` + `cwd`; `principal-chat` loads LifeOS prompt + Postgres RRF recall + gateway `role='system'` ledger (`SessionEnd` on close); `agy-acp`: ACP `session/new` in `cwd` | `omp-rpc`: `omp --mode rpc --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools --session-id=<uuid> --cwd <cwd>`; `principal-chat`: `lifeos --rpc-ui --name principal-chat --session-id=<uuid> --quiet --peers-role coordinator`; `agy-acp`: `agy acp` with ACP `session/new` `{"cwd": ..., "mcpServers": []}` | Governed by caller's `peers-mcp --role=limited\|peer\|coordinator\|admin` (`PEERS_ROLE`; `principal-chat` = `coordinator`, `peer-controller` / `lifeos-rpc` = `peer`); `omp-rpc` & `principal-chat` join `daemon.sock` (`list_peers`, `send_peer`, `steer`, `follow_up`, `abort`); `agy-acp` steered via JSON-RPC 2.0 `session/prompt` / `session/cancel` |

---

## 2. Uniform Provenance, Turn Telemetry & `:21080` `X-Client-Id` Attribution

### Provenance Flags & Fail-Open Turn Telemetry (`CL-<uuidv7>`)

All wrapper CLIs (`llm-call`, `local-media`, `omp-call`, `agy-call`, `claude-shim`, `codex-shim`) standardize:

- **`--source <str>`** (fallback `$MYPAI_CALLER_SOURCE`): identifies the calling workflow, extension, or interactive command (for example `workflow:daily-digest` or `workflow:verify-local`).
- **`--parent-call-id <id>`** (fallback `$MYPAI_PARENT_CALL_ID`): links nested sub-calls into a parent → child call tree.

`src/mypai/cli/telemetry.py` (`TurnTelemetry`) mints a prefixed UUIDv7 `call_id` (`CL-<uuidv7>`), exports `MYPAI_PARENT_CALL_ID=<call_id>` to child subprocesses so nested invocations link automatically, and dispatches **async non-blocking** `start` (`status="running"`) and `finish` (`status="done" | "error"`) UPSERTs to `POST /v1/telemetry/turns` on a daemon thread (`<= 1 s` timeout). Network, timeout, or auth failures are swallowed so telemetry never delays or breaks a caller.

Interactive Antigravity (`agy`) sessions emit telemetry via `gemini/config/hooks.json` (`Stop` hook → `bin/agy-telemetry-hook` → stdlib-only `src/mypai/cli/agy_telemetry.py`). It skips `AGY_EPHEMERAL=1` (already covered by `agy-call --workflow`) and `MYPAI_AGY_TELEMETRY=0`, reads exclusively numeric `PLANNER_RESPONSE` counters (`model`, `input_tokens`, `cache_read_tokens`, `output_tokens`, `created_at`) from local `transcript.jsonl` (zero prompt/content/thinking/tool text), and idempotently upserts `CL-<conversation_id>` (`source: "agy:interactive"`, `caller_type: "interactive"`, `client_id: "agy"`, `lane: "cloud"`) to loopback `127.0.0.1:22085/v1/telemetry/turns` (fail-silent `2.0 s` timeout).

### Full `:21080` `X-Client-Id` Attribution

Every MyPAI component calling `local-router` (`:21080`) sets an explicit `X-Client-Id` header (via `--client-id`, `$MYPAI_ROUTER_CLIENT_ID`, or direct client code) so `:21080/v1/usage` no longer falls back to `"unknown"`:

| Client ID | Callers & Mechanism |
| :--- | :--- |
| **`omp`** | Default `MYPAI_ROUTER_CLIENT_ID: omp` in `mypai.yml` `general.env`; `omp/agent/models.yml` sets `headers: { x-client-id: MYPAI_ROUTER_CLIENT_ID }`, and `submodules/aur-packages/oh-my-pi-git` preserves `model.headers` in built-in STT (`packages/ai/src/transcription/openai-transcriptions.ts`). |
| **`lifeos`** | `omp-call --local --lifeos`, `claude-shim`, and `codex-shim` export `MYPAI_ROUTER_CLIENT_ID=lifeos`. |
| **`dagu`** | `mypai-dagu`, `mypai-dagu-local`, `mypai-dagu-cron`, and `workflows/dagu/base.yaml` export `MYPAI_ROUTER_CLIENT_ID=dagu`; `llm-call --local` and `local-media` send `X-Client-Id` from `--client-id` or `$MYPAI_ROUTER_CLIENT_ID`. |
| **`mypai`** | `src/mypai/gateway/media.py` (STT/TTS) and `src/mypai/gateway/chat_memory.py` (embeddings) send `X-Client-Id: mypai`; `src/mypai/gateway/sessions.py` (`principal-chat`) and `src/mypai/gateway/delegation.py` (`peer-controller`) export `MYPAI_ROUTER_CLIENT_ID=mypai` to child processes. |
| **`pulse`** | `src/omp-lifeos-overlay/LIFEOS/PULSE/VoiceServer/voice.ts` sends `X-Client-Id: pulse` on `/v1/audio/speech`. |
| **Inherited (`local-tools-mcp`)** | `src/mypai/mcp/local_tools.py` (`LocalMediaClient`) reads `MYPAI_ROUTER_CLIENT_ID` (default `omp`) and sends `X-Client-Id` on all 4 endpoints (`transcriptions`, `speech`, `embeddings`, `images`). |

---

## 3. Verified Invariants & Gotchas

1. **No MCP recursion (and the `omp --only-mcp=` trap):**

   `omp` workers pin `--only-mcp=local-tools` so they keep local media and document tools without spawning recursive `peers-mcp`/`workflow-mcp`/`principal-mcp` delegations. Passing an empty `--only-mcp=` resolves to `[]`, which **disables the allow-list and loads all MCP servers** (`cfgMcpAllowedServers`); to disable all MCPs completely on `omp`, pass `--no-tools`. On `agy`, `--settings` rejects `mcpServers`, so `bin/agy-call --ephemeral` (and `--workflow`) exports `AGY_EPHEMERAL=1`, causing `bin/{workflow-mcp,peers-mcp,principal-mcp}` to fail fast (`exit 1`) — preventing ~90 s MCP connect hangs and cross-harness recursion while keeping `local-tools` usable.

2. **Slash commands, voice silence, and non-inheriting bridges:**

   `bin/agy-call --ephemeral` (and `--workflow`) passes `--disable-slash-commands` so prompts containing `/...` tokens do not trigger slash/skill expansion in headless runs. On `omp`, `OMP_EPHEMERAL=1` makes `OmpHooksBridge.ts` silence `VoiceCompletion.hook.ts` automatically even when `OMP_VOICE` is unset. In `src/mypai/cli/claude_shim.py` (`bin/claude-shim`), `LIFEOS_BRIDGE=1` injects `-e OmpHooksBridge.ts` (and swaps `--no-tools` for `--tools=`, because `omp` ignores `-e` under `--no-tools`), then **strips `LIFEOS_BRIDGE*` from the child environment** so nested `Inference.ts` calls never self-amplify into recursive hook storms.

3. **Flag ordering (`agy -p`) & `--mode auto` unavailability:**

   `agy -p` consumes the immediately following token as the prompt string. Callers (Dagu, `agy-call --workflow`, `peers-mcp:run_once`) **must** place all options (`--output-format stream-json`, `--dangerously-skip-permissions`, `--print-timeout 5m`, `--model`) *before* `-p "${prompt}"` (or `-p -- "${prompt}"`). Because `--mode auto` is unavailable on this account, post-approval headless coding steps use `--dangerously-skip-permissions`.

4. **`agy` OAuth & `dbus: false` keyring boundary:**

   `agy` stores its JSON OAuth token in GNOME Keyring over D-Bus (`org.freedesktop.secrets`), with a `composite_token_storage.go` file-based fallback when logged in without D-Bus. General sandboxed profiles stay `dbus: false`; headless `agy` (`agy-call` via `profiles.headless-agy` and `mypai-dagu` via `workflows/dagu/config.yaml` `env_passthrough`) reaches `org.freedesktop.Secret.*` strictly through `mypai-dbus-secrets-proxy` (`dbus-secrets.sock`), with zero `org.gnome.keyring.*` or session-bus exposure — see [Services](services.md#helper-sockets-mounts).

5. **Dagu REST `status` filter is numeric (`status=1` for running):**

   Passing `status=running` to `/api/v1/dag-runs` returns HTTP `400`. Both `peers-mcp` (`list_peers`) and `src/mypai/gateway/workflow.py` query `/api/v1/dag-runs?status=1`.

6. **Signal "Weiterlesen" (≈750–800 chars), URLs, badges & `||spoiler||` folding:**

   Outbound Signal sends use 3,500-char chunking while placing a short executive abstract above the ≈750–800-char (~18-line) "Weiterlesen" fold and wrapping verbose logs/diffs in `||spoiler||` (`--spoiler` or `<details>` → `||...||`). Prefer `http://127.0.0.1:<port>/...` over `localhost` so links are clickable on both Signal Desktop and Signal Mobile (Desktop skips `localhost`; Signal intentionally disallows hidden hyperlink labels). Gateway badges use `AP-75<emoji>` (`💎` LifeOS, `🏠` `omp`, `☁️` `agy`, `⚡` workflow) with `/approve <number>` shorthand.
