# AGENTS.md — mypai

Private, local-first **Personal AI Assistant**: **LifeOS** (intent/DA system) + **Oh-My-Pi (`omp`)** + **Antigravity (`agy`)** + local inference & `sandbox-ctl` (`submodules/agents-shared`) + custom Arch PKGBUILDs (`submodules/aur-packages`).

## Repository Layout

| Path | Role |
| :--- | :--- |
| `mypai.yml`, `signal.yml`, `syncthing.yml` | Declarative `sandbox-ctl` v2 manifests: 3-layer systemd `--user` split (`mypai.{slice,target}` + `mypai.timer` `60s` → `mypai-{io,core,workflows}`), host helpers (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`), services (`mypai-{gateway,pulse,dagu,signal-cli,signal-rest-api}`, `syncthing`), profiles (`antigravity-gui`, `headless-agy`), wrappers, desktop entries, hooks. |
| `config/gateway.yml` | Canonical runtime config for `mypai-principal-gateway` (`:22085`, presence, routing, signal, syncthing, UI, generic `sessions[]`), deployed to `~/.config/mypai/gateway.yml`. |
| `omp/agent/` | Canonical `omp` profile (`config.yml`, `lifeos-config.yml`, `principal-chat.yml`, `peer-controller.yml`, `WATCHDOG.{yml,md}`, `models.yml`, `lsp.json`, `mcp.json`, `agents/`, `commands/`, `extensions/` incl. `OmpHooksBridge.ts` & `PrincipalIoExtension.ts`, `memorybanks/`, `prompts/`, per-harness `skills/` & `plugins/`). Live `~/.omp` is a derived copy. |
| `gemini/` | Canonical Antigravity/Gemini config (`config/config.json`, `config/mcp_config.json`, per-harness `skills/` & `plugins/`). Live `~/.gemini` is a derived copy. |
| `skills/`, `plugins/` | Shared skills & plugin bundles deployed to both `~/.omp/agent/` and `~/.gemini/config/` (overlaid by per-harness dirs). |
| `bin/`, `src/mypai/` | Launchers (`lifeos`, `ephemeral-{omp,agy,lifeos}`, `claude-shim.py`, `lifeos-state-prune`, `local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`, `principal-{notify,approval,poll}`, `mypai-principal-gateway`, `mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`, `membank-ctl`) and Python MCP/gateway/desktop/maintenance/RPC (`src/mypai/rpc/`) packages. |
| `workflows/dagu/` | Canonical Dagu v2.28.1 server config (`config.yaml`, `base.yaml`, `local`/`cloud` queues) and production DAGs (`dags/*.yaml`) synced to `~/.config/dagu/`. |
| `src/omp-lifeos-overlay/` | Shadow copies + `MANIFEST.md` of host-owned LifeOS source edits (regenerated via `tools/`). |
| `submodules/agents-shared` | Local inference (`local-router` `:21080`, chat/embed/rerank/STT/TTS/imagegen) + `sandbox-ctl`. |
| `submodules/aur-packages` | Custom Arch PKGBUILDs (`oh-my-pi-git/src/oh-my-pi/` = installed `omp` source ground truth). |
| `docs/` | Architecture, topology, runtime, runbooks. |

## Discipline & Hard Rules

- **Workspace:** `mypai` + `submodules/*` = one workspace. Temp files → `scratch/`.
- **Source of truth & sync:** Edit repo files, never only `~/.omp`/`~/.gemini`. Sanctioned sync (host, outside sandbox): `sandbox-ctl install mypai --new-config-from .`. In-session, mirror edits to live trees interactively with the principal and diff after.
- **Harness-specific rules:** Keep repo `AGENTS.md` files harness-neutral. Put harness-only rules in their dedicated global config: `gemini/GEMINI.md` (`~/.gemini/GEMINI.md`) for cloud Antigravity/`agy` (e.g., Abo quota delegation, `peers-mcp --role=limited --scope=sanitized`), and `omp/agent/rules/` or `omp/agent/APPEND_SYSTEM.md` for local `omp`.
- **Sandbox check:** If `SANDBOX_NAME` or `SANDBOX` is set, read `submodules/agents-shared/docs/tools/sandbox-ctl.md`.
- **Submodules:** Before working in a submodule, read its `AGENTS.md` and mandated skills (e.g. `skill://archlinux-pkgbuild`).
- **Built-package ground truth:** Answer installed-package source questions from `submodules/aur-packages/<pkg>/src/` (e.g. `oh-my-pi-git/src/oh-my-pi/`), never upstream GitHub fetches. Chain: `can1357/oh-my-pi` → `aur-packages/oh-my-pi-git` → `mypai`.
- **Clean architecture & consistency first:** Strongly prefer clean, explicit, uniform architectural solutions over quick workarounds, hacks, or implicit magic. **No implicit magic that causes drift and confusion:** never add silent fallbacks or parallel/dual sources of truth (e.g., synthesizing hidden default sessions from env vars when a config file is missing, or silently falling back between competing config mechanisms) unless there is a compelling, explicitly approved reason — fail clearly or stay explicitly unconfigured instead. Avoid one-offs that mix feature sets or create subtle behavioral differences across peer items (e.g. mixing a `KPH:` custom attribute into an all-`password` KeePassXC scheme); always check sibling entries/configs for consistency after any modification, allowing exceptions only for genuinely different responsibilities or security intentions. Escalate architectural/dependency choices (component boundaries, Arch/AUR vs. `uv` venvs, library selection, secret/service design) before implementing.
- **Clear & consistent naming:** The principal values clear, self-explanatory, and uniform names across binaries, MCP server keys, services, config files, and modules. Quickly ask/confirm naming with the principal before building new components so naming stays consistent from the start.
- **Test coverage & docs sync:** Maintain strong unit and regression test coverage for all new features, edge cases, and bug fixes (testing everything that can be verified offline without needing a live system). Always update relevant docs (`docs/`, `README.md`) afterwards and run `make docs` to verify clean builds.
- **Cumulative phase regression gate:** Before signing off any roadmap phase, re-run all earlier phase checks (Phases 0 → N: `sandbox-ctl`, `local-tools-mcp`, `peers-mcp`, `mypai-principal-gateway` + `principal-mcp`, `Dagu` + `workflow-mcp`, and `make all`) to guarantee zero regressions.

## Roadmap (Phases 0–5)

- **Phase 0 (done):** Unified `sandbox-ctl` (incl. native `sandbox-ctl secret`) + `mypai.yml` (`omp`, `agy`, `antigravity`, `lifeos`, `ephemeral-*`).
- **Phase 1 (done):** Arch-Python stdio MCP spine — `local-tools-mcp` (`:21080`) and `peers-mcp` (native `daemon.sock` mesh visibility/steering + running Dagu LLM steps + `omp --mode rpc` + `agy acp` + JSON `run_once`, `--role=limited|normal|coordinator|admin` + `--allow-lifeos-delegate`; Paseo & `lifeos-mcp` dropped).
- **Phase 2 (done):** `mypai-principal-gateway` (`:22085`) + PostgreSQL (`:5432`, `pgvector`+`pgroonga`) + `signal-cli` (`:20888`/`:20889`) + `principal-mcp` (`principal_notify`, `principal_ask_approval`, `principal_ask_poll`, `principal_list_approvals`, `principal_start_conversation`, `principal_react`, `principal_gateway_health`) + `principal-{notify,approval,poll}` CLIs + bidirectional `OmpHooksBridge` approvals (`docs/phase2-handoff.md`).
- **Phase 3 (done):** `Dagu` v2.28.1 (`:22080`, source-built PKGBUILD, `local`/`cloud` queues, Web UI, `workflow-mcp`, `workflows/dagu/base.yaml` consts), bidirectional Signal/Web UI `approval:` gates, `/workflow` + `/status` + native Signal polls (`principal-poll` / `principal_ask_poll`), unified Tier B `ephemeral-{omp,lifeos,agy}` wrappers, and 3 starter DAGs (`docs/phase3-handoff.md`).
- **Phase 4 (done):** On-demand `lifeos` RPC chat (`principal-chat` via `NamedSessionManager` / `OmpRpcProcess` & declarative `gateway.sessions` in `mypai.yml`) with hybrid RRF recall, `steer`/queue/abort, `principal_react`, and 60m idle close (Syncthing watch deferred to Phase 5).
- **Phase 5 (in progress — M1–M4 done):**

  - **M1 (done):** Unified MCP binary/key naming (`local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp` under `mcpServers` keys `local-tools`, `peers`, `principal`, `workflow`), 4-tier `PEERS_ROLE` (`limited|normal|coordinator|admin`), unified flat `list_peers` (`agents[]` + `caller` + role-computed `actions[]`) + `start_peer` + eager `antigravity-bridge` mesh connect, arbitrary-CWD `bin/lifeos` (`omp/agent/{lifeos-config.yml,WATCHDOG.{yml,md}}`, removing `lifeos/omp/`), shared `src/mypai/rpc/` engine, `:22085` `/v1/sessions` cleanup + `principal_gateway_events` (`003_gateway_events.sql`), and root TypeScript workspace (`package.json`, `tsconfig.json`, `make ts-typecheck`).
  - **M2 (done):** LifeOS recanonicalization at `v8.761.0` (`fb9aef4`) with SHA-256 canonical manifest (`canonical-manifest.sha256.json`, ~120ms drift check via `tools/lifeos-{diff,overlay}.ts`, zero 554 MB git clone kept on disk), `LIFEOS/RINGS/*` restored, `USER_DATA_GITIGNORE` + `renderDataHomeGitignore()` (`InstallEngine.ts`), native `fetch`+`FormData` local `:21080` STT (`ExtractTranscript.ts`, `SplitAndTranscribe.ts`), `PULSE/package.json` (`zod ^4.4.3`) + `SessionTree/Sweep.ts`, and `docs/lifeos-upgrade-runbook.md`.
  - **M3 (done):** Gateway config split to `config/gateway.yml` (`~/.config/mypai/gateway.yml`), 100% generic named sessions (`principal-chat`, `peer-controller`) with zero-fork `--config-overlay` profiles (`omp/agent/{principal-chat,peer-controller}.yml`), Track 2 unified routing (`PrincipalPresenceState`, `HIGH-RISK` CC, `approver:` controller delegation with 30s fail-safe SLA + stricter rule/TELOS bar for `ask`, `PARKED` paused-TTL queue + `async_follow_up`, deferred notification digest, `004_routing_parked_deferred.sql`, `/v1/{presence*,asks,park,unpark,deferred}`, Signal `/dnd`/`/park`/`/unpark`/`/approvals`), minimal read-only Control Plane Web UI (`:22085/ui` + `/v1/overview`), `PrincipalIoExtension.ts` split (TTY = notifications only; non-interactive/RPC = notifications + approvals + `ask`; disabled via `MYPAI_PRINCIPAL_ROUTING=0` in `ephemeral-*`), and Dagu migration of scheduled LifeOS jobs (`lifeos-vigil-tick`, `lifeos-cost-aggregation`, `lifeos-memory-consolidation`, `lifeos-proposal-gc`, nightly `lifeos-state-log-pruning` via `bin/lifeos-state-prune`), retiring `workflows-dispatcher`, `lifeos-workflows-tick`, per-minute `statusline-refresh`, and Linux `SchedulerWatch`/`CloudPager` pagers so Pulse serves strictly as `:31337` hooks/observability HTTP server.
  - **M4 (done):** `sandbox-ctl` v2 clean schema (`slices`, `targets` + `startup_delay: 60s` `.timer`, scoped `helpers`, `services`, `unit`, `systemd` knobs, `env_files`, `capabilities.network`, optional mounts, `--pipe`/auto-TTY, `--wait-unlock` + `DatabaseNotOpened` locale fix, non-cmdline secret injection), 3-layer systemd `--user` split (`mypai.yml`, `signal.yml`, `syncthing.yml` preserving GNOME `syncthing.service`), host helpers (`mypai-desktop-bridge` GNOME presence + CRITICAL D-Bus actions + opt-in GTK4/Libadwaita dialogs; `mypai-dbus-secrets-proxy` strictly filtered `org.freedesktop.Secret.*` mounted only into `mypai-dagu` & `profiles.headless-agy`), and `signal-cli-rest-api-git` upgraded to `v0.102` (`crypto/subtle.ConstantTimeCompare` `AUTH_TOKEN` enforced).
  - **Remaining (`M5`):** Syncthing `python-watchfiles` drop-folder watcher on `~/device/inbox`, Signal `Last-Event-ID` SSE resume + `omp` `formDialog` RPC bridge + multi-select 👍 + `remote-delete` cleanup, Live Trace Gate #2, Cumulative Phases 0–5 Regression Gate, `docs/phase5-handoff.md`, and post-cutover removal of legacy migration shims.

## Docs

- [`README.md`](README.md) — Setup, daily ops, Pulse, ephemeral mode, agent roster, skills/plugins/commands.
- [`docs/phase-plan-architecture.md`](docs/phase-plan-architecture.md) / [`docs/phase-plan-implementation.md`](docs/phase-plan-implementation.md) / [`docs/diagrams.md`](docs/diagrams.md) — Phases 0–5 blueprint, test plan & Mermaid schematics.
- [`docs/host-topology.md`](docs/host-topology.md) — Ports, data-home, VRAM map, Pulse & Dagu scheduling.
- [`docs/principal-gateway.md`](docs/principal-gateway.md) — `mypai-principal-gateway` (`:22085`), Signal UX, `principal-mcp`, CLI & HTTP API.
- [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md) — `OmpHooksBridge.ts`, `claude-shim.py`, guards.
- [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md) — LifeOS payload upgrade procedure & canonical SHA-256 overlay workflow.
- [`docs/omp-runtime.md`](docs/omp-runtime.md) — `omp` runtime, `eval` bridge, `omp_rpc`, Mnemopi memory.
- [`docs/todo.md`](docs/todo.md) — Backlog.

## Code Style & CI

- **Comments:** No long visual separator lines (`----`, `====`).
- **Markdown (MkDocs):** Always place a blank line between a sentence ending with `:` and a following bulleted or numbered list (Python-Markdown/MkDocs merges them into a single paragraph without a blank line).
- **Shell (`bin/*`):** `set -euo pipefail`, 4-space indent, quoted vars; `shellcheck bin/* && shfmt -i 4 -w bin/*`.
- **Python (`src/`, `tests/`):** 4-space indent, type hints, `snake_case`/`PascalCase`; `ruff` + `ty` only.
- **CI:** `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `test`, `bridge-test`) | `make buildenv` | `make bridge-smoke` | `make docs` | `make clean`.
