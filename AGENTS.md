# AGENTS.md — mypai

Private, local-first **Personal AI Assistant**: **LifeOS** (intent/DA system) + **Oh-My-Pi (`omp`)** + **Antigravity (`agy`)** + self-contained local inference (`local-inference.yml`, `src/mypai/inference/`) & `sandbox-ctl` (`bin/sandbox-ctl`) + custom Arch PKGBUILDs (`submodules/aur-packages`).

## Repository Layout

| Path | Role |
| :--- | :--- |
| `mypai.yml`, `signal.yml`, `syncthing.yml`, `local-inference.yml` | Declarative `sandbox-ctl` v2 manifests: 3-layer systemd `--user` split (`mypai.{slice,target}` + `mypai.timer` `60s` → `mypai-{io,core,workflows}`), confined `local-inference.{slice,target}` (`local-router` `:21080`, `local-chat-strata` `:20080`, `local-tiny` `:20081`, `local-embedding` `:20082`, `local-fim` `:20083`, `local-stt` `:20090`, `local-tts` `:20095`), host helpers (`mypai-desktop-bridge`, `mypai-dbus-secrets-proxy`), services (`mypai-{gateway,pulse,dagu,dagu-local,dagu-cron,signal-cli}`, `syncthing`), profiles (`antigravity-gui`, `headless-agy`, `local-lifeos`), wrappers, desktop entries, hooks. |
| `config/` | Canonical runtime configs: `config/gateway.yml` (deployed to `~/.config/mypai/gateway.yml`), `config/inference/{router.yml,strata.json,strata-hipblaslt.txt}` (deployed to `~/.config/mypai/inference/`), and `config/zed/settings.fim.json`. |
| `web/` | Clean-slate Svelte 5 + Tailwind v4 TypeScript SPA (`web/src/`, `web/tests/`), compiled via `bun` + Vite into `~/.local/share/mypai/web-dist/` and served directly by `mypai-gateway` (`:22085/ui`) under strict CSP. |
| `omp/agent/` | Canonical `omp` profile (`config.yml`, `lifeos-config.yml`, `principal-chat.yml`, `WATCHDOG.{yml,md}`, `models.yml`, `lsp.json`, `mcp.json`, `agents/`, `commands/`, `prompts/`, per-harness `skills/` & `plugins/`). Live `~/.omp` is a derived copy. |
| `src/omp-extensions/` | Canonical `omp` TypeScript extensions (`OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `EphemeralStatus.ts`, `LoopGuard.ts`, `lib/`, `tests/`), deployed cleanly to `~/.omp/agent/extensions/`. |
| `gemini/` | Canonical Antigravity/Gemini config (`config/config.json`, `config/mcp_config.json`, `GEMINI.md`, per-harness `skills/` & `plugins/`). Live `~/.gemini` is a derived copy. |
| `skills/`, `plugins/` | Shared skills & plugin bundles deployed to both `~/.omp/agent/` and `~/.gemini/config/` (overlaid by per-harness dirs). |
| `bin/`, `src/mypai/` | Launchers (`sandbox-ctl`, `local-router`, `strata-launcher`, `strata-sleep-hook`, `kokoro-ctl`, `sherpa-stt-ctl`, `local-download`, `omp-call`, `agy-call`, `agy-telemetry-hook`, `llm-call`, `local-media`, `local-pim`, `claude-shim`, `codex-shim`, `board-stage`, `render-diff-html`, `lifeos-signal-harvest`, thin wrappers `omp` / `agy` / `lifeos`, `lifeos-state-prune`, `signal-ctl`, `local-tools-mcp`, `peers-mcp`, `principal-mcp`, `workflow-mcp`, `principal-{inform,approval,ask,chat}`, `mypai-{gateway,desktop-bridge,dbus-secrets-proxy,ui-open,attention,capture,hotkey-setup}`) and Python `src/mypai/{cli,desktop,gateway,inference,mcp,rpc}/` packages (`defaults.py`, `prompts.py`, `http_clients.py`, `omp_mesh.py`, `mcp/peers/`, `desktop/{tray,shortcuts,dictation}.py`, `gateway/{decisions,delivery,hitl_bridge,rpc_session_base}.py`, `gateway/routes/`, `gateway/pim.py`, `inference/voice_realtime.py`). |
| `workflows/dagu/` | Canonical Dagu `v2.31.1` server config (`config.yaml`, `base.yaml`, 7 queues) and 21 production DAGs (`dags/*.yaml`, incl. `hitl-smoke.yaml` and 8 Work Board stage DAGs) synced to `~/.config/dagu/`. |
| `src/omp-lifeos-overlay/` | Shadow copies + `MANIFEST.md` + SHA-256 canonical manifest of host-owned LifeOS source edits (verified via `tools/`). |
| `submodules/aur-packages` | Custom Arch PKGBUILDs (`oh-my-pi-git/src/oh-my-pi/` = installed `omp` source ground truth, `strata-engine-git-hip` `v0.2.36.1`). |
| `docs/` | Architecture, topology & installed-files map, gateway & API reference, runtime docs, runbooks. |

## Discipline & Hard Rules

- **Workspace:** `mypai` + `submodules/*` = one workspace. Temp files → `scratch/`.
- **Single source of truth & sync:** Every config, manifest, prompt, skill, and script must have **one** canonical home in the repo — never duplicate prose, prompts, or config defaults across Python/TS source and external files (e.g. keep prompts in `omp/agent/prompts/`, gateway runtime config in `config/gateway.yml`, inference configs in `config/inference/`, manifests in `mypai.yml`/`signal.yml`/`syncthing.yml`/`local-inference.yml`, Dagu config/DAGs in `workflows/dagu/`). Live `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/share/mypai/src`, and `~/.local/bin` are strictly derived copies (see [`docs/host-topology.md#installed-files-single-source-of-truth-map`](docs/host-topology.md#installed-files-single-source-of-truth-map)): edit repo files first, then **request host upgrades/restarts through Principal Gateway** (`POST http://127.0.0.1:22085/v1/system/upgrade` with `target="mypai"|"signal"|"syncthing"|"local-inference"|"all"` or `/v1/system/restart`, `X-MyPAI-Peers-Role: admin`, Bearer `$PRINCIPAL_GATEWAY_TOKEN`) so host preflight + `HIGH-RISK` principal approval runs `sandbox-ctl scriptcopy` → `sandbox-ctl install` → restart automatically (instead of asking the principal to run manual host commands).
- **Harness-specific rules:** Keep repo `AGENTS.md` files harness-neutral. Put harness-only rules in their dedicated global config: `gemini/GEMINI.md` (`~/.gemini/GEMINI.md`) for cloud Antigravity/`agy` (e.g., Abo quota delegation, `peers-mcp --role=admin` from the 4-tier `limited|peer|coordinator|admin` ladder), and `omp/agent/rules/` or `omp/agent/APPEND_SYSTEM.md` for local `omp`.
- **Sandbox check:** If `SANDBOX_NAME` or `SANDBOX` is set, read `docs/sandbox-ctl.md`.
- **Submodules:** Before working in a submodule, read its `AGENTS.md` and mandated skills (e.g. `skill://archlinux-pkgbuild`).
- **Built-package ground truth:** Answer installed-package source questions from `submodules/aur-packages/<pkg>/src/` (e.g. `oh-my-pi-git/src/oh-my-pi/`), never upstream GitHub fetches. Chain: `can1357/oh-my-pi` → `aur-packages/oh-my-pi-git` → `mypai`.
- **Clean architecture & consistency first:** Strongly prefer clean, explicit, uniform architectural solutions over quick workarounds, hacks, or implicit magic. **No implicit magic that causes drift and confusion:** never add silent fallbacks or parallel/dual sources of truth (e.g., synthesizing hidden default sessions from env vars when a config file is missing, or silently falling back between competing config mechanisms) unless there is a compelling, explicitly approved reason — fail clearly or stay explicitly unconfigured instead. Avoid one-offs that mix feature sets or create subtle behavioral differences across peer items (e.g. mixing a `KPH:` custom attribute into an all-`password` KeePassXC scheme); always check sibling entries/configs for consistency after any modification, allowing exceptions only for genuinely different responsibilities or security intentions. Escalate architectural/dependency choices (component boundaries, Arch/AUR vs. `uv` venvs, library selection, secret/service design) before implementing.
- **Clear & consistent naming:** The principal values clear, self-explanatory, and uniform names across binaries, MCP server keys, services, config files, and modules. Quickly ask/confirm naming with the principal before building new components so naming stays consistent from the start.
- **Test coverage & docs sync:** Maintain strong unit and regression test coverage for all new features, edge cases, and bug fixes (testing everything that can be verified offline without needing a live system). Always update relevant docs (`docs/`, `README.md`) afterwards and run `make docs` to verify clean builds.
- **Cumulative phase regression gate:** Before signing off any roadmap phase, re-run all earlier phase checks (Phases 0 → N: `sandbox-ctl`, `local-tools-mcp`, `peers-mcp`, `mypai-gateway` + `principal-mcp`, `Dagu` + `workflow-mcp`, and `make all`) to guarantee zero regressions.
- **Phase execution & docs discipline:** Follow [`docs/phase-playbook.md`](docs/phase-playbook.md) — swift live cutovers with immediate legacy deletion (zero backward-compatibility shims or dead fallbacks), `/grill-me` → `M0` → disjoint parallel `/swarm` waves → cumulative `0 → N` gate, and keeping only operational SSOT docs current during rapid-churn phases.

## Roadmap Status

Phases 0–17 are complete and archived in [`docs/history.md`](docs/history.md). Post-Phase 17 backlog items are tracked in [`docs/todo.md`](docs/todo.md).

## Docs

- [`docs/naming-and-contracts.md`](docs/naming-and-contracts.md) — **Authoritative SSOT contract table** (systemd units & 1:1 binaries, 4-server MCP roster, HTTP `/v1` ↔ `/ui` parity, Dagu HITL endpoints, entity ID prefixes, logical model-class aliases, env vars, prompt SSOT & `DecisionEngine`).
- [`README.md`](README.md) — Setup, daily CLIs, systemd cheatsheet, and doc map.
- [`docs/architecture.md`](docs/architecture.md) / [`docs/diagrams.md`](docs/diagrams.md) — Whole-system flow, pillars, security boundary matrix & Mermaid schematics.
- [`docs/mcp-servers.md`](docs/mcp-servers.md) / [`docs/services.md`](docs/services.md) / [`docs/execution-tiers.md`](docs/execution-tiers.md) / [`docs/sandbox-manifests.md`](docs/sandbox-manifests.md) / [`docs/sandbox-ctl.md`](docs/sandbox-ctl.md) — MCP spine, systemd services, tier contract, manifest schema & `sandbox-ctl` engine.
- [`docs/host-topology.md`](docs/host-topology.md) / [`docs/inference/index.md`](docs/inference/index.md) — Ports, data-home, VRAM map, local inference stack, Pulse/Dagu scheduling & Installed-Files Single Source of Truth map.
- [`docs/principal-gateway.md`](docs/principal-gateway.md) / [`docs/gateway-reference.md`](docs/gateway-reference.md) — `mypai-gateway` (`:22085`), `DecisionEngine`, `HitlBridge`, routing, `/system` ops, HTTP API, event schema & GNOME/Signal formatting reference.
- [`docs/omp-runtime.md`](docs/omp-runtime.md) — `omp` runtime, specialist subagents, skills/commands, `omp_rpc`, Mnemopi memory.
- [`docs/lifeos-omp-architecture.md`](docs/lifeos-omp-architecture.md) / [`docs/lifeos-upgrade-runbook.md`](docs/lifeos-upgrade-runbook.md) — `OmpHooksBridge.ts`, `PrincipalIoExtension.ts`, `claude_shim.py`, guards & LifeOS overlay upgrade runbook.
- [`docs/e2e-testing.md`](docs/e2e-testing.md) — Full interactive E2E battery; basis of the cumulative regression gate.
- [`docs/phase-playbook.md`](docs/phase-playbook.md) — Reusable phase design doctrine, `/grill-me` → `M0` → `/swarm` lifecycle, and execution-budget profiles.
- [`docs/history.md`](docs/history.md) / [`docs/todo.md`](docs/todo.md) — Condensed Phases 0–14 history & post-Phase 14 backlog.

## Code Style & CI

- **Comments:** No long visual separator lines (`----`, `====`).
- **Markdown (MkDocs):** Always place a blank line between a sentence ending with `:` and a following bulleted or numbered list (Python-Markdown/MkDocs merges them into a single paragraph without a blank line).
- **Shell (`bin/*`):** `set -euo pipefail`, 4-space indent, quoted vars; `shellcheck bin/* && shfmt -i 4 -w bin/*`.
- **Python (`src/`, `tests/`):** 4-space indent, type hints, `snake_case`/`PascalCase`; `ruff` + `ty` only.
- **CI:** `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `web-check`, `web-test`, `test`, `bridge-test`) | `make test-pg` | `make web-build` | `make buildenv` | `make bridge-smoke` | `make docs` | `make clean`.
