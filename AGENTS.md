# AGENTS.md

## mypai — a private, local-first **Personal AI Assistant**

- **LifeOS** — Intent engineering platform and DA (Digital Assistant) system that articulates done, hill-climbs from current state to ideal state, and verifies claims via tool evidence.
- **Oh-My-Pi (`omp`)** — High-performance agent execution harness with native tool orchestration, subagents, and extensibility.
- **Local inference service wrappers** `submodules/agents-shared` (local-router, chat, embeddings, reranking, STT, TTS, image generation) and `sandbox-ctl` environment isolation.
- **Arch Linux PKGBUILDs** for customized local inference and agent/harness `submodules/aur-packages` binaries

### Repository Areas, Submodules and Sandboxing Discipline

- **Workspace:** `mypai` and `submodules/*` form a single workspace. Temporary files go in `scratch/`. 
- **Source of truth:** this repo's `omp/agent/*` profile, `bin/` launchers and `mypai.yml` are canonical for omp + LifeOS host config; the live files under `~/.omp` are derived copies. Make config changes here, then apply/sync — never hand-edit only in `~/.omp`. **The sanctioned sync is `sandbox-ctl install mypai --new-config-from .` run from this repo root executed by the user outside the sandbox** (this picks up `./mypai.yml`, sets `install_source`, runs the sandboxed install hooks that deploy the profile); in-session, apply changes to repo + live trees together interactively with the principal and diff them after.
- **Sandbox (`sandbox-ctl`) Check:** if env `SANDBOX_NAME` or `SANDBOX` is set read `submodules/agents-shared/docs/tools/sandbox-ctl.md` how to behave and use.
- **Submodule Boundaries:**
  - any agent or subagent assigned work in a submodule or subdirectory (`submodules/aur-packages`, `submodules/agents-shared`, etc.) **MUST read that subdirectory's `AGENTS.md`** (e.g. `read submodules/aur-packages/AGENTS.md` or `read submodules/agents-shared/AGENTS.md`) and any domain skills it mandates (e.g. `skill://archlinux-pkgbuild`) before running commands.
- **Layout map**: **`docs/USAGE.md`**. 
- **Source-of-truth for built packages:** Questions about the sources of packages we build on this system (many in `submodules/aur-packages/*`) MUST be answered from the makepkg source checkouts under `submodules/aur-packages/<pkg>/src/` — they match exactly what is installed (e.g. `oh-my-pi-git/src/oh-my-pi/`). Never fetch upstream GitHub trees, raw files, or release pages for these questions when the local src checkout covers them.
- **setup chain for oh-my-pi**: upstream project `github.com/can1357/oh-my-pi`. We build it ourselves via the AUR package dir `submodules/aur-packages/oh-my-pi-git` (its PKGBUILD + local patches define what runs here); its `src/oh-my-pi/` checkout **is** the installed binary's source — pin every harness-behavior claim to that checkout's commit, never to a GitHub fetch. Layer map: `can1357/oh-my-pi` (upstream) → `aur-packages/oh-my-pi-git` (our build+patches) → `mypai omp/ + mypai.yml` (host profile; `~/.omp` is the derived copy). 

### Current Architectural Focus: LifeOS Integration

Layering and stabilizing **LifeOS** (https://github.com/danielmiessler/LifeOS) into the OMP sandbox: basically working, under active adjustment. This file is an index — the consolidated documentation lives in `docs/` (built with `make docs`):

- Topology, mounts, data-home contract, port map, VRAM map, OS translation, scheduling & `lifeos-workflows-tick`, model & voice plumbing: `docs/HOST_TOPOLOGY.md`
- Claude Code vs. omp harness deltas, `OmpHooksBridge.ts` (incremental transcript mirror under `~/.claude/lifeos-bridge-transcripts/`, live `session_id`, 120 s `SessionTree` reaper), `claude-shim.py`, guard enforcement, web verification, accepted gaps: `docs/LIFEOS_OMP_ARCHITECTURE.md`
- `src/omp-lifeos-overlay/` — shadow copies + `MANIFEST.md` of the host-owned (non-stock) LifeOS source modifications; regenerate via its `tools/`
- LifeOS distro upgrade procedure & version semantics: `docs/LIFEOS_UPGRADE_RUNBOOK.md`
- Operational guide, repo layout, agent roster, skills & commands: `docs/USAGE.md`
- `omp` 19.1.1+ runtime config, `eval` loopback bridge, `omp_rpc` SDK, Mnemopi memory: `docs/OMP_RUNTIME.md`
- Launch command: `lifeos`. Headless bridge checks: `make bridge-test` / `make bridge-smoke`.


- **Architectural & Dependency Decisions (Ask First):** Escalate architectural choices — including component boundaries, where to source/store data or dependencies (Arch/AUR system packages vs. `uv` venvs), and library selection — to the principal **before** implementing. Prefer clean implementations over quick workarounds.

## Code Style & Verification Commands

- **Comments:** Do not use long visual separator lines (e.g. avoid `-----------` or "==========").
- **Shell (`bin/*`):** `set -euo pipefail`, 4-space indent, quoted variables. Lint: `shellcheck bin/* && shfmt -i 4 -w bin/*`.
- **Python (`src/`, `tests/`):** 4-space indent, type hints, `snake_case` functions/vars, `PascalCase` classes.
- **CI Commands:**
  - `make help` (target overview) | `make buildenv` (provision venv) | `make all` (full CI gate)
  - `make test` / `make test-unit` / `make test-e2e` | `make coverage` (97%+ line coverage)
  - `make lint` / `make format` (ruff) | `make typecheck` (ty) | `make clean`

