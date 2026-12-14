# Execution Tiers: What Calls What

Canonical contract for every agent invocation in MyPAI, plus verified invariants and lessons learned while building the Dagu, `omp-call`, and `agy-call` paths.

## 1. Unified 3-Tier Execution Separation (What Calls What)

All agent invocations across MyPAI follow a strict **3-tier calling separation** (plus the interactive TUI/GUI baseline) so flags, memory isolation, Strata slot hygiene, MCP recursion prevention, and visibility/steering rules have a single canonical owner per tier (zero duplicated switches across callers):

```mermaid
flowchart LR
    subgraph Callers["Callers"]
        U["User Terminal"]
        H["LifeOS Hooks / Pulse Judges"]
        P["Pulse / lifeos-workflows-tick"]
        D["Dagu (:22080)"]
        PM["peers-mcp"]
        GW["Gateway (:22085)"]
    end

    subgraph TierA["Tier A: Stateless Micro-Call"]
        CS["bin/claude-shim.py\n(omp -p --no-extensions --profile=isolated, local-only)"]
    end

    subgraph TierB["Tier B: Canonical Ephemeral / Workflow Runners (One-Shot)"]
        EO["bin/omp-call --local --ephemeral\n(memory:off, --no-judge/--no-spotlight, local-tools)"]
        EL["bin/omp-call --local --lifeos --ephemeral\n(LifeOS prompt, memory:off, OMP_EPHEMERAL=1 silent)"]
        EA["bin/agy-call --ephemeral\n(agy --disable-slash-commands, AGY_EPHEMERAL=1)"]
    end

    subgraph TierC["Tier C: Steerable Multi-Turn Sessions"]
        OR["omp --mode rpc (joins daemon.sock)"]
        AA["agy acp (mcpServers: [])"]
        TUI["omp / lifeos / agy (Interactive TUI/GUI)"]
    end

    H --> CS
    P --> EL
    D --> EO & EL & EA
    PM -- "run_once" --> EO & EL & EA
    PM -- "spawn_peer" --> OR & AA
    GW -- "principal-chat" --> OR
    U --> TUI
```

### Caller-Perspective Matrix

| Perspective / Tier | Entrypoints & Callers | Context & Prompting | Exact Flags, Env & Isolation | MCP Spine, Voice & Steering |
| :--- | :--- | :--- | :--- | :--- |
| **Interactive TUI / GUI** | Thin outer wrappers `omp` (`omp-call --local`), `lifeos` (`omp-call --local --lifeos`), `agy` (`agy-call`), and `antigravity` (user terminal & IDE) | Persistent session, repo/LifeOS `cwd`, Mnemopi active on `omp` (disabled on `lifeos` via `lifeos-config.yml` / LifeOS `USER/MEMORY`) | Normal config (`~/.omp/agent` or `~/.gemini`); `omp-call --local --lifeos` selects `--profile local-lifeos` on host, validates `~/agent-private/lifeos` inside sandbox, hard-rejects `--cloud --lifeos`, and appends `LIFEOS_SYSTEM_PROMPT.md` + `LIFEOS_OMP_APPEND_SYSTEM.md`; auto-exports `MYPAI_CALLER_{SOURCE,TYPE,LLM}` | Full MCP spine (`local-tools`, `peers-mcp` with `PEERS_ROLE=admin` / `--role=admin`, `principal-mcp`, `workflow-mcp`); `OmpHooksBridge.ts` & voice active on `lifeos` (`OMP_VOICE=0` or `--quiet` opts out); `omp`/`lifeos` join `daemon.sock` |
| **Tier A — Single-Shot Shim** | `bin/claude-shim.py` (`claude`), called by LifeOS Pulse / judges / hooks (`Inference.ts`) | Minimal (`Follow the user prompt.` or caller `--system-prompt` / `--append-system-prompt`), `--input-format` / `--output-format` (`json\|text\|stream-json`, inline base64 images) | `omp -p --no-session --no-skills --no-rules --no-title --no-judge --no-spotlight --only-mcp=local-tools --no-extensions --no-context-files --profile=isolated --mode=json`; `OMP_EPHEMERAL=1`; fresh `OMP_SESSION_ID` UUID; **local-only** (`CLOUD_PROVIDERS` blocked); default `--no-tools` unless requested; opt-in non-inheriting `-e OmpHooksBridge.ts` via `LIFEOS_BRIDGE=1` (stripped from child env) | `local-tools` only when tools enabled (`--no-tools` disables all MCPs; when `LIFEOS_BRIDGE=1` with no tools, shim swaps `--no-tools` for `--tools=`); silenced automatically via `OMP_EPHEMERAL=1`; stateless (no `daemon.sock`) |
| **Tier B — Ephemeral Full-Agent (`omp-call --ephemeral` / `--workflow`)** | `bin/omp-call --local\|--cloud --ephemeral` (or `--workflow` in Dagu steps), called by **Dagu** steps & **`peers-mcp:run_once`** | Coding: `~/.omp/agent` + caller `--cwd` | Copies `config.yml` into temp `PI_CODING_AGENT_DIR` with `memory.backend: off`; `HISTFILE=/dev/null`; `OMP_EPHEMERAL=1`; `MYPAI_PRINCIPAL_ROUTING=0`; auto-exports `MYPAI_CALLER_{SOURCE,TYPE,LLM}`; runs `omp --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools` (`--workflow` implies `--ephemeral --silent`, runs `-p --mode=json`, extracts final text) | `local-tools` only (zero MCP recursion); voice silenced by `OMP_EPHEMERAL=1` / `--silent`; orchestrator-owned visibility (`peers-mcp:list_peers` `<run_id>/workflow:<dag>:<step>`, `actable: false`, Dagu Web UI, no `daemon.sock` steering) |
| **Tier B — Ephemeral LifeOS (`omp-call --local --lifeos --ephemeral` / `--workflow`)** | `bin/omp-call --local --lifeos --ephemeral` (or `--workflow`), called by **Dagu** steps & Pulse jobs | LifeOS: `LIFEOS_SYSTEM_PROMPT.md` + `LIFEOS_OMP_APPEND_SYSTEM.md` + `--cwd "$LIFEOS_CWD"` (`~/agent-private/lifeos`) | Selects `--profile local-lifeos` on host (`--cloud --lifeos` rejected); copies `config.yml` into temp `PI_CODING_AGENT_DIR` with `memory.backend: off`; `HISTFILE=/dev/null`; `OMP_EPHEMERAL=1`; `MYPAI_PRINCIPAL_ROUTING=0`; `MYPAI_CALLER_LLM=local`; runs `omp --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools --cwd "$LIFEOS_CWD" --append-system-prompt ...` | Same as `omp-call --local --ephemeral` (`local-tools` only, `OmpHooksBridge.ts` voice silenced automatically by `OMP_EPHEMERAL=1`) |
| **Tier B — Ephemeral Cloud Agent (`agy-call --ephemeral` / `--workflow`)** | `bin/agy-call --ephemeral` (or `--workflow`), called by **Dagu** cloud steps & **`peers-mcp:run_once`** | Cloud coding / review in target `working_dir` | Selects `--profile headless-agy` on host; exports `AGY_EPHEMERAL=1`, `HISTFILE=/dev/null`, `MYPAI_PRINCIPAL_ROUTING=0`, `MYPAI_CALLER_{SOURCE,TYPE,LLM}` (`<pid>/agy`, `headless-harness\|workflow`, `cloud`), passes `agy --disable-slash-commands`. `--workflow` implies `--ephemeral --silent` and passes `--output-format stream-json --print-timeout <val>` (plus `--dangerously-skip-permissions` only after an explicit `approval:` gate, since `--mode auto` is unavailable on this account) `-p "${prompt}"`; `peers-mcp:run_once` passes `--ephemeral --output-format stream-json [-m <model>] -p <prompt>` | `local-tools` stays available while `AGY_EPHEMERAL=1` makes `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast (`exit 1`); orchestrator-owned visibility (Dagu Web UI / `peers-mcp:list_peers`) |
| **Tier C — Persistent Steerable Workers** | `peers-mcp:spawn_peer` (`omp-rpc`, `lifeos-rpc`, `agy-acp`) and Signal `principal-chat` (`lifeos --rpc-ui` / `omp-call --local --lifeos --rpc-ui`) | `omp-rpc`: `~/.omp/agent` + `cwd`; `principal-chat` loads LifeOS prompt + Postgres RRF recall + gateway `role='system'` ledger (`SessionEnd` on close); `agy-acp`: ACP `session/new` in `cwd` | `omp-rpc`: `omp --mode rpc --no-session --no-title --no-judge --no-spotlight --only-mcp=local-tools --session-id=<uuid> --cwd <cwd>`; `principal-chat`: `lifeos --rpc-ui --name principal-chat --session-id=<uuid> --quiet --peers-role coordinator` (auto-exporting `MYPAI_CALLER_{SOURCE,TYPE,LLM}`); `agy-acp`: `agy acp` with ACP `session/new` `{"cwd": ..., "mcpServers": []}` | Governed by caller's `peers-mcp --role=limited\|peer\|coordinator\|admin` (`PEERS_ROLE`; `principal-chat` = `coordinator`, `peer-controller` / `lifeos-rpc` = `peer`); `omp-rpc` & `principal-chat` join `daemon.sock` (`list_peers`, `send_peer`, `steer`, `follow_up`, `abort`); `agy-acp` steered via JSON-RPC 2.0 `session/prompt` / `session/cancel` |

### Hard-Won Invariants & Gotchas (Verified Live)

- **No MCP recursion (and the `--only-mcp=` trap):**

  `omp` workers pin `--only-mcp=local-tools` so they keep local media/embed tools without spawning recursive `peers-mcp`/`workflow-mcp`/`principal-mcp` delegations. Note that passing an empty `--only-mcp=` resolves to `[]`, which **disables the allow-list and loads all MCP servers** (`cfgMcpAllowedServers`); to disable all MCPs completely on `omp`, pass `--no-tools`. On `agy`, `--settings` rejects `mcpServers`, so `bin/agy-call --ephemeral` (and `--workflow`) exports `AGY_EPHEMERAL=1`, causing `bin/workflow-mcp`, `bin/peers-mcp`, and `bin/principal-mcp` to exit `1` immediately — preventing 90 s MCP connect hangs and cross-harness recursion while keeping `local-tools` usable.
- **Slash commands, voice silence, and non-inheriting bridges:**

  `bin/agy-call --ephemeral` (and `--workflow`) passes `--disable-slash-commands` so prompts with `/...` tokens do not trigger slash/skill expansion in headless runs. On `omp`, `OMP_EPHEMERAL=1` makes `OmpHooksBridge.ts` automatically silence `VoiceCompletion.hook.ts` even when `OMP_VOICE` is unset. In `bin/claude-shim.py`, `LIFEOS_BRIDGE=1` injects `-e OmpHooksBridge.ts` (and swaps `--no-tools` for `--tools=`, because `omp` ignores `-e` under `--no-tools`), then **strips `LIFEOS_BRIDGE*` from the child environment** so nested `Inference.ts` calls never self-amplify into recursive hook storms.
- **Flag ordering (`agy -p`) & `--mode auto` unavailability:**

  `agy -p` consumes the immediately following token as the prompt string. Callers (Dagu, `peers-mcp:run_once`) **must** place all options (`--output-format stream-json`, `--dangerously-skip-permissions`, `--print-timeout 5m`, `--model`) *before* `-p "${prompt}"`. Because `--mode auto` is unavailable on this account, post-approval headless coding steps use `--dangerously-skip-permissions`.
- **Dagu REST `status` filter is numeric (`status=1` for running):**

  Passing `status=running` to `/api/v1/dag-runs` returns HTTP `400`. Both `peers-mcp` (`list_peers`) and `src/mypai/gateway/workflow.py` query `/api/v1/dag-runs?status=1`.
- **Signal "Weiterlesen" (≈750–800 chars), URLs, & `||spoiler||` folding:**

  Keep outbound 3,500-char chunking while placing a short executive abstract above the ≈750–800-char (~18-line) "Weiterlesen" fold and verbose details in `||spoiler||` (`--spoiler` or `<details>` → `||...||`). Prefer `http://127.0.0.1:<port>/...` over `localhost` so links are clickable on both Signal Desktop and Signal Mobile (Mobile linkifies both; Desktop skips `localhost`; Signal intentionally disallows hidden hyperlink labels). Gateway badges use `AP-75<emoji>` (`💎` LifeOS, `🏠` `omp`, `☁️` `agy`, `⚡` workflow) with `/approve <number>` shorthand.
- **Sandbox auth boundary (`agy` inside `mypai.service`):**

  `agy` stores its JSON OAuth token in GNOME Keyring over D-Bus (`org.freedesktop.secrets`), with a `composite_token_storage.go` file-based fallback when logged in without D-Bus. `mypai.service` intentionally remains `dbus: false`; clean headless `agy` credential/keyring handling will be finalized in Phase 5 alongside the service-split and `isolated_helper` design (see [`docs/todo.md`](todo.md)).

---


## 2. Lessons Learned (Dagu, `agy`, `omp`)

1. **Dagu REST `status` filter is numeric (`status=1` for running):**

   Querying `/api/v1/dag-runs?status=running` returns HTTP `400`. `peers-mcp` (`list_peers`) and `gateway/workflow.py` must filter running runs with `status=1`.

2. **`agy` MCP recursion & 90 s hang (`AGY_EPHEMERAL=1`):**

   `agy --settings` rejects `mcpServers`. Instead, `bin/agy-call --ephemeral` (and `--workflow`) exports `AGY_EPHEMERAL=1` and `bin/{workflow-mcp,peers-mcp,principal-mcp}` fail fast (`exit 1`) on startup so headless `agy` workers never hang ~90 s connecting back to Dagu/peers/gateway while still keeping `local-tools`.

3. **`agy` CLI flag ordering & `--mode auto` unavailability:**

   `agy -p` consumes the immediately following token as the prompt string, so flags (`--output-format stream-json`, `--dangerously-skip-permissions`, `--print-timeout 5m`) **must** precede `-p "<prompt>"`. Additionally, `--mode auto` is unavailable on this account, so post-approval headless coding steps use `--dangerously-skip-permissions`.

4. **`agy` OAuth & `dbus: false` boundary (resolved):**

   `agy` stores its JSON OAuth token in GNOME Keyring over D-Bus (`org.freedesktop.secrets`), with a `composite_token_storage.go` file-based fallback when logged in without D-Bus. `mypai.service` intentionally stays `dbus: false`; headless `agy` now reaches the keyring only through the filtered `mypai-dbus-secrets-proxy` socket (`profiles.headless-agy`, Dagu `env_passthrough`) — see [Services](services.md).

5. **`omp --only-mcp=` empty-value trap:**

   Passing an empty `--only-mcp=` resolves to `[]`, which **disables the allow-list and loads all MCP servers**. Always pass `--only-mcp=local-tools` (or `--no-tools` to disable all MCPs).

6. **Signal "Weiterlesen" (≈750–800 chars), URL clickability, badges, & `||spoiler||` folding:**

   Keep outbound 3,500-char chunking intact, place a concise executive abstract at the top (above Signal's observed ≈750–800-char / ~18-line "Weiterlesen" fold), and wrap verbose logs/diffs/details in Signal `||spoiler||` blocks via `--spoiler` or `<details>` → `||...||`. Prefer `http://127.0.0.1:<port>/...` over `localhost` so links are clickable on both Signal Desktop and Signal Mobile (Mobile linkifies all tested URLs including `localhost`; Desktop skips `localhost`; Signal intentionally disallows hidden hyperlink labels). Internal gateway messages use styled Markdown, compact `AP-75<emoji>` badges (`💎` LifeOS / `◆ → 💎`, `🏠` `omp`, `☁️` `agy`, `⚡` workflow), queue-grouped `/workflow list`, clickable Dagu run links, and `/approve <number>` shorthand.

---

