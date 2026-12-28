# Phase Design & Execution Playbook

Repeatable engineering, migration, `/swarm` execution, and verification doctrine proven across Phases 0–10 and standardized for Phase 11+.

---

## 1. Core Design Philosophies

### Swift Live Cutovers & Immediate Legacy Deletion

Migrate live systems cleanly and delete superseded code, manifests, wrappers, endpoints, submodules, DB schemas, and stale doc references in the **same** milestone or phase.

- **Zero backward-compatibility shims:** Never keep legacy dual-write bridges, deprecated route aliases, or competing runners alive "just in case" after cutover.
- **Proven pattern:** Retiring `submodules/agents-shared` immediately after Phase 10 `M1` absorption, deleting `mypai-signal-rest-api` (`:20889`) upon switching to `signal-cli` JSON-RPC (`:20888`), purging `/v1/notifications` and `/v1/deferred` on Phase 8 `M1`, and deleting monolithic `peers.py` as soon as `src/mypai/mcp/peers/` landed.
- **Losing A/B candidates:** When a benchmark or Principal sign-off selects a winning backend, deploy the winner and immediately remove the losing service configuration and wrapper scripts.

### Single Source of Truth (SSOT) & Principal-Approved Live Upgrades

Every config, sandbox manifest, prompt, skill, Dagu DAG, and CLI must have **one** canonical home in the repository.

- **No duplicated defaults:** Never duplicate prose prompts, model lists, or runtime config defaults inside Python or TypeScript code alongside external YAML/JSON files.
- **Derived live copies only:** `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/share/mypai/src`, and `~/.local/bin` are strictly derived copies (see [Sandbox, Topology & Installed Files](sandbox-and-topology.md#installed-files-single-source-of-truth-map)). Never hand-edit live copies as a fix.
- **Principal-approved host deployment:** Always edit repository files first, then deploy live updates via Principal Gateway `POST /v1/system/upgrade` (or `/v1/system/restart` with `X-MyPAI-Peers-Role: admin` and Bearer `$PRINCIPAL_GATEWAY_TOKEN`) so host preflight and `HIGH-RISK` Principal approval execute `sandbox-ctl scriptcopy` → `sandbox-ctl install` → unit restart atomically.

### Clean Architectural Uniformity & Zero Implicit Magic

Prefer clean, explicit, uniform architectural solutions over quick workarounds or hidden behavior.

- **Confirm naming before building:** Align binaries, MCP keys, systemd units, API routes, entity IDs, and config keys with the Principal upfront (for example, uniform `IN-`/`AK-`/`AP-`/`AT-`/`CL-`/`WK-`/`EP-`/`PL-` prefixed UUIDv7 IDs and uniform CLI flags across `bin/principal-{inform,ask,approval}`).
- **Check sibling consistency:** After modifying any manifest, KeePassXC entry, route, or service unit, verify sibling entries match (for example, deny-by-default `general.capabilities` across all four manifests in [Sandbox & Topology](sandbox-and-topology.md)).
- **No silent fallbacks or implicit magic:** Never synthesize hidden default sessions from environment variables when a config file is missing, or silently fall back between competing config mechanisms. Fail clearly or stay explicitly unconfigured instead.
- **Preserve sandbox and privacy boundaries:** Keep `~/agent-private/lifeos` kernel-unmounted in cloud harnesses; coordinate private cutovers through a local `lifeos` peer (`peers-mcp`) gated by explicit Principal approval and dereferenced backups ([Runtime & LifeOS](runtime-and-lifeos.md)).

### Offline Test Coverage & Cumulative `0 → N` Live Regression Gates

Every feature, edge case, and bug fix requires strong automated tests before merge and cumulative live verification before phase closeout.

- **Offline first:** Write hermetic unit and regression tests (mocking `sysfs`, D-Bus, cgroups, RPC, or sandbox configs where live daemons or GPUs are absent) so `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `test`, `bridge-test`) and `make docs` pass locally with zero warnings or errors.
- **Cumulative live regression gate:** Before signing off any phase, never test only the newly changed slice — re-run the entire cumulative battery (`Phases 0 → N`) per [Operations & E2E Testing](operations.md), extending the battery with permanent checks for the new phase.

### Docs Discipline During Rapid Churn

Keep documentation accurate without bogging down active multi-phase architecture sprints in premature prose rewrites.

- **During active churn (e.g., Phases 11–13):** Keep operational SSOT files strictly current — `AGENTS.md`, [Backlog & TODO](todo.md), the active `docs/phaseN-design-spec.md`, [History & Decisions](history.md), and any directly touched runbook or subsystem reference.
- **Experimental — Running Phase-Change Doc (`docs/phaseN-changes.md`):** During Step 2 (`M0`) and Step 3 (parallel `/swarm` waves), record a concise running change log in `docs/phaseN-changes.md` capturing **only** the most important system-facing deltas relevant later for describing the live system in updated docs (new/changed/deleted binaries, systemd units, ports, MCP tools, HTTP routes, slash commands, DB schemas/migrations, config keys, env vars, sandbox capabilities, core-tech pins, and user-visible UI/workflow changes). Skip commit-level minutiae or internal refactors. Step 4's Deep Documentation Update & Restructure Run consumes `docs/phaseN-changes.md` as its authoritative input checklist, then deletes it (folding the permanent summary into [History & Decisions](history.md)) once all canonical docs are synced.
- **Defer site-wide polish:** Save cross-cutting narrative restructures, overlapping-page merges, link sweeps, and static-site engine migrations (such as MkDocs → Zensical) for a dedicated stabilization cap once interfaces settle — centering that overhaul on **MyPAI's unique integration layer** (how LifeOS, `omp`, `agy`, local inference, Principal Gateway, Dagu workflows, and `sandbox-ctl` unify into one cohesive local-first platform, cutting redundant upstream tool prose in favor of integration flows, contracts, and operator runbooks).
- **Harness-neutral repository docs:** Keep `AGENTS.md` and `docs/` harness-neutral; harness-specific rules live in `gemini/GEMINI.md` or `omp/agent/`.

---

## 2. Reusable Phase Lifecycle

Every roadmap phase follows four structured steps from design lock to archived closeout.

```mermaid
flowchart LR
    S1["1. /grill-me<br/>Lock contracts & boundaries<br/>into phaseN-design-spec.md"] --> S2["2. M0 Baseline<br/>Commit clean HEAD, shared<br/>migrations & skeleton configs"]
    S2 --> S3["3. Parallel /swarm Waves<br/>workspace: share, disjoint files,<br/>Coordinator-only merges"]
    S3 --> S4["4. Live Upgrade & Gate<br/>make all/docs, /v1/system/upgrade,<br/>Phases 0->N gate & history.md"]
```

### Step 1 — `/grill-me` (Contract & Spec Lock)

Run a focused `/grill-me` design session in a **fresh frontier session** before writing implementation code.

- Interrogate every schema, API route, CLI flag, entity prefix, sandbox capability, trust boundary, and backward-compatibility question with the Principal until zero ambiguities remain.
- Perform the **upfront Architecture & Trust-Boundary Review** (Step 1 lightweight gate) before any parallel workers begin coding.
- Record the locked contract in `docs/phaseN-design-spec.md` (following the pattern of [Phase 8](archive/phase8-design-spec.md), [Phase 9](archive/phase9-design-spec.md), [Phase 10](archive/phase10-design-spec.md), and [Phase 11](archive/phase11-design-spec.md)), including:

    - Locked architectural decisions, schemas, and naming tables.
    - Wave / milestone topology and a **strictly disjoint file-ownership table**.
    - An explicit legacy/dead-code purge checklist.
    - Measurable verification and closing-gate criteria.
- Link `docs/phaseN-design-spec.md` from `mkdocs.yml` and [Backlog & TODO](todo.md).

### Step 2 — `M0` (Clean Baseline, Core-Tech Upgrade Sweep & Shared Foundations)

Prepare a spotless branching point single-threaded before fanning out parallel workers.

- Review and commit any pre-existing live-verified dirty tree (including submodule pointers such as `submodules/aur-packages`) so `git status` is clean.
- **Core-Technology Tracking & Upgrade Sweep (when scheduled for the phase):** Run the upstream tracking/upgrade loop (see [Section 2.1](#21-core-technology-tracking-upgrade-capability-integration)) during `M0` so every parallel wave builds on verified, pinned core dependencies (`omp`, `Dagu`, `Strata`, `signal-cli`/`libsignal-client`, `web/` Vite/Svelte, LifeOS overlay) before adding new features on top.
- Land shared prerequisites that multiple parallel tracks depend on — for example, DB migrations, core package splits/moves, shared schema skeletons, or `Makefile`/`pyproject.toml` wiring.
- **Start the running phase-change doc (experimental):** Create `docs/phaseN-changes.md` (and link it under `Operations & Governance` in `mkdocs.yml` while active) with a crisp `## Wave 0 (M0)` section listing only the doc-relevant system deltas landed in `M0` (schema/API contracts, core-tech pins, config/env changes, deletions).
- Run `make all && make docs` and commit cleanly so every parallel `/swarm` worker branches from one green `HEAD`.

### 2.1 Core-Technology Tracking, Upgrade & Capability Integration

Keep upstream dependencies (`oh-my-pi`, `Dagu`, `Strata`, `signal-cli`/`libsignal-client`, `ggml`/`llama-cpp`, `web/` toolchain, LifeOS overlay) continuously tracked while strictly separating **binary/dependency upgrades** from **feature adoption** (detailed script commands live in [Core-Technology Update Flow](sandbox-and-topology.md#7-core-technology-update-feature-integration-flow)):

1. **Track & Curate:** Refresh upstream status dumps (`submodules/aur-packages/scripts/update-*-status.py`) and update the curated system-facing summaries (`submodules/aur-packages/research/*-status-summary.md`), explicitly separating breaking changes, ABI constraints, and newly unlocked capabilities.
2. **Pin, Build & Verify (`Wave 0 / M0`):** Pin exact vetted tags/commits (verifying ABI couplings such as `signal-cli`'s exact `libsignal-client` POM pin and holding before breaking major rewrites such as Dagu `v3.0`), regenerate local PKGBUILD patches strictly via `git write-tree`-verified snapshot chains, validate every package with `namcap`, `.SRCINFO`, and binary/linkage probes, and install/verify live before building new features on top.
3. **Document Unlocked Possibilities:** Update [Core Technologies](core-technologies.md) with current pins/holds and record every worthwhile newly unlocked upstream capability (along with VRAM, sandbox, and SSOT impact) in [Backlog & TODO](todo.md) so the Principal can triage what to adopt, defer, or skip.
4. **Integrate Selectively:** Adopt approved capabilities in scoped, tested feature tracks (`Waves 1–N`) — never bundling unverified feature rewrites blindly into the raw upgrade step.

### Step 3 — Parallel `/swarm` Waves (`workspace: "share"`)

Open a **fresh Coordinator session** and fan out independent tracks across `workspace: "share"` workers.

- **Strict disjoint ownership:** Every editable file belongs to at most one worker in a wave. State both `You own` and explicit `Do NOT touch` boundaries in each worker brief.
- **No overlapping edits:** Shared files (`mkdocs.yml`, `AGENTS.md`, `docs/todo.md`, `local-inference.yml`, `mypai.yml`) are either owned by one designated track in that wave or updated solely by the Coordinator between waves.
- **Submodule discipline:** If a track modifies a submodule (such as `submodules/aur-packages`), the worker commits inside the submodule first, updates the submodule pointer in its `mypai` commit, and reports both SHAs and worktree path.
- **Local worker verification:** Workers run relevant unit tests, linters, typechecks, and `make docs` (for doc tracks), execute all required legacy deletions inside their replacing track, commit cleanly in their `workspace: "share"` worktree without pushing, and report `@coordinator [done]` with commit SHA, worktree path, summary, observed verification output, and a concise **`Doc-Relevant Changes`** bullet list (capturing only system-facing deltas needed later for updated docs).
- **Coordinator-only merges:** Only the Coordinator merges worker branches into the integration tree, resolves any submodule pointer updates, kills completed helpers, appends each merged wave's concise `Doc-Relevant Changes` into `docs/phaseN-changes.md` (avoiding parallel merge conflicts on one shared doc), enforces the Step 3 → 4 legacy-deletion & boundary-delta check (rejecting orphaned shims, dead flags/routes, or stale docs), and runs `make all && make docs` at every wave boundary.

### Step 4 — Live Upgrade, Cumulative Verification & Archive

Close the phase with full live verification and SSOT cleanup before starting the next phase.

1. Run `make all && make docs` across the fully merged tree.
2. **Milestone phases only — Deep Security, Architecture & Legacy-Sweep Gate:** Before live cutover on designated milestone phases (see [Section 4](#4-two-tier-security-architecture-legacy-sweep-cadence)), spawn a dedicated read-only `security-arch-auditor` worker over the merged tree and resolve any blocking findings before proceeding.
3. Deploy config/manifest/script changes through Principal Gateway `POST /v1/system/upgrade` (and execute any Principal-approved host steps such as local `lifeos` peer cutovers via `peers-mcp` or live hardware recalibrations).
4. Run live checks for every new Phase `N` capability, plus any required A/B quality or latency gates requiring Principal sign-off.
5. Execute the **cumulative `Phases 0 → N` regression gate** ([Operations & E2E Testing](operations.md)) and add permanent Phase `N` live checks to `docs/operations.md` where applicable.
6. **Deep Documentation Update & Restructure Run:** Consume `docs/phaseN-changes.md` as the authoritative change manifest to perform a thorough documentation refresh and structural audit across `README.md`, `AGENTS.md`, `docs/`, `mkdocs.yml`, and runbooks — pruning stale/superseded pages, consolidating overlapping prose, keeping every diagram `<= 9` blocks and every contract aligned with the live system, verifying clean file placement across `docs/`, deleting `docs/phaseN-changes.md` (and its temporary `mkdocs.yml` entry) once every delta is absorbed into canonical docs, and ensuring `make docs` passes strictly with zero warnings.
7. **Capture Phase Unlocks in [Backlog & TODO](todo.md):** Record newly unlocked possibilities, architectural seams, and follow-on capabilities enabled by Phase `N` into `docs/todo.md` so the Principal can evaluate and integrate them in Phase `N+1`.
8. Update [History & Decisions](history.md) (condensing delivered milestones and linking `docs/phaseN-design-spec.md`), update [Backlog & TODO](todo.md), verify `make all && make docs` one final time, and commit cleanly.
9. **GitHub Push & Remote CI Verification:** Remind the Principal to push the verified commits (including any updated submodule pointers such as `submodules/aur-packages`) to GitHub, and verify that remote GitHub Actions CI passes green before final phase sign-off.

---

## 3. General Execution-Budget Profiles (Plan-Agnostic)

Choose an execution-budget profile at phase kickoff based on current quota headroom and concurrency needs.

### Standard Quota Profile

Optimized for 5-hour rolling quota conservation and disciplined token spend across smaller sessions.

- **Planning (`/grill-me`):** Frontier model in a fresh session until the phase spec is locked.
- **`M0` single-threaded prep:** **Orchestrator** (or lightweight planner) for mechanical migrations, file moves, and baseline commits.
- **Parallel `/swarm` waves:** Keep concurrency lean (2–3 workers, or smaller sequential waves). Reserve the frontier model for architecture/backend tracks and route docs, UI, or mechanical edits to `flash` / `flash_lite` (or Helium High).
- **Context hygiene:** Watch active context growth during heavy reads/tool loops and open a fresh session between milestones (`M0` → Wave 1 → Closing Gate).

### High-Throughput Swarm Profile

Optimized for multi-day sprint headroom without 5-hour throttling, maximizing wall-clock throughput.

- **Planning & Coordinator:** Frontier model (`pro` / Neon High) throughout `/grill-me`, wave coordination, merges, and closing gates.
- **Parallel `/swarm` waves:** Fan out **4–9 disjoint `workspace: "share"` workers** simultaneously after `M0`.
- **Worker model pinning:** Pin core architecture, security, inference, and backend tracks to the frontier model; pin documentation, UI, and cleanly bounded mechanical slices to Helium High or `flash` / `flash_lite`.
- **Empirical weekly budget calibration:** Full end-to-end phases (from `/grill-me` preplanning through `M0`, parallel `/swarm` implementation, Tier 2 audit, live cutover, and next-phase prep) consume roughly **~10% of weekly budget per phase** (~18% for two phases, ~30% for three — sustaining **~10 full phases/week** under the High-Throughput Swarm profile).

### Stage-by-Stage Cadence Guardrails

| Stage | Standard Quota Profile | High-Throughput Swarm Profile | Mandatory Guardrails |
| :--- | :--- | :--- | :--- |
| **1. Phase Planning (`/grill-me`)** | Frontier model (fresh session) | Frontier model (fresh session) | Keep full reasoning until schemas, APIs, naming, and disjoint track boundaries are locked in `docs/phaseN-design-spec.md`. |
| **2. Single-Threaded Prep (`M0`)** | **Orchestrator** | Frontier model (`pro` / Neon High) | Verify `make all && make docs` green and commit cleanly before starting any `/swarm` workers. |
| **3. Parallel Waves (`/swarm`)** | Frontier Coordinator + lean 2–3 workers (`flash` / Helium High on mechanical slices) | Frontier Coordinator + 4–9 parallel `workspace: "share"` workers (frontier on core, Helium High / `flash` on docs/UI) | **Never launch `/swarm` while on `Orchestrator`** (workers inherit the coordinator's model by default). Open a fresh Coordinator session after `M0`. |
| **4. Merge, Live Upgrade & Gate** | Frontier Coordinator only | Frontier Coordinator only | Only the Coordinator merges worktrees, runs `make all && make docs`, triggers `POST /v1/system/upgrade`, verifies `Phases 0 → N`, and updates `history.md` / `todo.md`. |

- **Slim copy-paste milestone handoff:** When transitioning between milestones (`/grill-me` → `M0` → fresh `/swarm` Coordinator), keep all general execution doctrine in this playbook and all phase-specific wave scope/state in [Backlog & TODO](todo.md) / `docs/phaseN-changes.md`. End the milestone with an **ultra-slim copy-paste handoff prompt** (~5–8 lines: clean baseline commit SHA, target phase/wave, pointers to this playbook, `docs/todo.md`, active spec(s), and any brand-new live notes not yet written to docs) — never duplicate playbook rules or spec prose inside the prompt, and let the Principal choose the fresh session's model and `/swarm` mode directly.

---

## 4. Two-Tier Security, Architecture & Legacy-Sweep Cadence

Balance fast phase velocity with rigorous security and architectural hygiene using two complementary tiers.

### Tier 1 — Per-Phase Lightweight Checks (Every Phase)

Embedded directly into every phase's normal workflow with minimal overhead:

- **Upfront Architecture & Trust-Boundary Review (Step 1):** Inspect data flows, sandbox capabilities, secret access, and cross-harness boundaries during `/grill-me` before parallel tracks begin writing code.
- **Mandatory Legacy Deletion, Naming & Clean File Placement Gate (Step 3 → 4):** Each replacing track must delete its superseded code, shims, flags, routes, and stale docs as part of the track itself; the Coordinator rejects any merged wave that leaves orphaned shims, dead routes/flags, stale doc references, or stray/misplaced files in unclear locations.
- **Boundary-Delta Check:** Review every diff introducing or modifying sandbox capabilities (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`), D-Bus endpoints, network listeners, or KeePassXC/secret touchpoints against deny-by-default confinement.

### Tier 2 — Deep Security, Architecture & Legacy-Sweep Gates (Milestone Phases Only)

Scheduled exclusively at major architectural inflection points — **after Step 3 merge and *before* Step 4 live cutover** — so newly introduced trust boundaries and surfaces are audited before the next layer cements on top.

- **Dedicated `security-arch-auditor` worker:** Inspects the merged tree read-only across trust boundaries, privilege separation, auth/CSP/XSS/iframe/WS surfaces, architectural uniformity, clean naming, **clean file placement** (finding files in strange, stray, or unclear locations across the repo, overlays, docs, and `scratch/` and recommending moves to better canonical homes — enforced with the same strictness as clean naming), and full legacy/dead-code residue.

---

## 5. Wave Launch & Closing Checklists

### Wave Launch Checklist

- [ ] `docs/phaseN-design-spec.md` locked via `/grill-me` (including upfront Architecture & Trust-Boundary Review) with explicit disjoint file ownership per track.
- [ ] `M0` baseline committed with spotless `git status` (including any submodule pointers, scheduled Core-Technology Upgrade Sweep artifacts, and initial `docs/phaseN-changes.md` `Wave 0 (M0)` entry).
- [ ] Newly unlocked upstream capabilities from the Core-Tech tracking sweep documented in [Backlog & TODO](todo.md) for selective integration.
- [ ] Fresh Coordinator session opened on a frontier model (not `Orchestrator`).
- [ ] Every worker brief specifies exact `You own` files, `Do NOT touch` boundaries, legacy deletion scope, verification commands, `Doc-Relevant Changes` report section, and commit-without-push rules.

### Phase Closing Gate Checklist

- [ ] All wave worktrees merged cleanly by Coordinator, wave `Doc-Relevant Changes` appended to `docs/phaseN-changes.md`, and finished helpers killed.
- [ ] Step 3 → 4 merge gate verified: zero orphaned shims, dead flags/routes, unreviewed boundary deltas, or stale doc references.
- [ ] `make all && make docs` passes with zero errors or MkDocs warnings.
- [ ] *(Milestone phases only)* Deep `security-arch-auditor` Tier 2 gate passed prior to live cutover (including stray/misplaced file sweep and relocations to canonical homes).
- [ ] Live cutover applied via Principal Gateway `POST /v1/system/upgrade` (and any Principal-approved host/LifeOS steps completed).
- [ ] Cumulative `Phases 0 → N` live regression gate passed ([Operations & E2E Testing](operations.md)).
- [ ] Deep Documentation Update & Restructure Run completed from `docs/phaseN-changes.md` (`README.md`, `AGENTS.md`, `docs/`, `mkdocs.yml` pruned, consolidated, aligned with live contracts, `docs/phaseN-changes.md` removed after absorption, and `make docs` passing strictly).
- [ ] Phase `N` newly unlocked possibilities recorded in [Backlog & TODO](todo.md) for Phase `N+1` consideration.
- [ ] [History & Decisions](history.md) and [Backlog & TODO](todo.md) updated and committed cleanly.
- [ ] Principal reminded to push commits (and any updated submodules) to GitHub, and GitHub Actions CI verified green.
