# Milestone Design & Execution Playbook

Repeatable engineering, migration, `/swarm` execution, and verification doctrine for MyPAI milestones.

---

## 1. Core Design Philosophies

### Swift Live Cutovers & Immediate Legacy Deletion

Migrate live systems cleanly and delete superseded code, manifests, wrappers, endpoints, submodules, DB schemas, and stale doc references in the **same** milestone.

- **Zero backward-compatibility shims:** Never keep legacy dual-write bridges, deprecated route aliases, or competing runners alive "just in case" after cutover.
- **Proven pattern:** Retiring `submodules/agents-shared` immediately after Milestone 10 `M1` absorption, deleting `mypai-signal-rest-api` (`:20889`) upon switching to `signal-cli` JSON-RPC (`:20888`), purging `/v1/notifications` and `/v1/deferred` on Milestone 8 `M1`, and replacing the 4 legacy MCP entrypoints, shared gateway token, and spoofable role header in one atomic Milestone 21 cutover.
- **Losing A/B candidates:** When a benchmark or Principal sign-off selects a winning backend, deploy the winner and immediately remove the losing service configuration and wrapper scripts.

### Single Source of Truth (SSOT) & Principal-Approved Live Upgrades

Every config, sandbox manifest, prompt, skill, Dagu DAG, and CLI must have **one** canonical home in the repository.

- **No duplicated defaults:** Never duplicate prose prompts, model lists, capability profiles, or runtime config defaults inside Python or TypeScript code alongside external YAML/JSON files.
- **Derived live copies only (with explicit seed-only exceptions):** `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/share/mypai/src`, and `~/.local/bin` are derived copies (see [Sandbox, Topology & Installed Files](sandbox-and-topology.md#installed-files-single-source-of-truth-map)). Never hand-edit live copies as a fix. The only intentional exceptions are host-mutable user-preference files marked **seed-only** in manifests (for example, `gemini/config/config.json` in `mypai.yml`, copied only when missing so live upgrades never wipe Antigravity user toggles/grants while `hooks.json`, `mcp_config.json`, `GEMINI.md`, `skills/`, and `plugins/` remain strictly repo-synced).
- **Principal-approved host deployment:** Always edit repository files first, then deploy live updates via Principal Gateway `POST /v1/system/upgrade` (or `/v1/system/restart`, authenticated via an admin-scoped `MYPAI_GATEWAY_TOKEN` or unified `mypai` MCP `gateway_system_upgrade`) so host preflight and `HIGH-RISK` Principal approval execute `sandbox-ctl scriptcopy` → `sandbox-ctl install` → unit restart atomically.

### Clean Architectural Uniformity & Zero Implicit Magic

Prefer clean, explicit, uniform architectural solutions over quick workarounds or hidden behavior.

- **Confirm naming before building:** Align binaries, MCP keys, systemd units, API routes, entity IDs, and config keys with the Principal upfront (for example, uniform `IN-`/`AK-`/`AP-`/`AT-`/`CL-`/`WK-`/`EP-`/`PL-`/`TN-` prefixed UUIDv7 IDs and consistent subcommands under the single `bin/mypai` control-plane CLI).
- **Check sibling consistency:** After modifying any manifest, KeePassXC entry, route, or service unit, verify sibling entries match (for example, deny-by-default `general.capabilities` across all four manifests in [Sandbox & Topology](sandbox-and-topology.md)).
- **No silent fallbacks or implicit magic:** Never synthesize hidden default sessions from environment variables when a config file is missing, or silently fall back between competing config mechanisms. Fail clearly or stay explicitly unconfigured instead.
- **Zero-polling, inline cleanup & zero steady-state churn:** New features must be event-driven (D-Bus signals, `LISTEN`, `watchfiles`, `handler_on` callbacks, SSE, or coalesced one-shot `loop.call_at`); any unavoidable poll must be explicitly justified and registered in the Polling Exception Register ([Naming & Contracts](naming-and-contracts.md)). Clean up worktrees, branches, message refs, and temp artifacts synchronously inline on terminal transitions rather than adding background GC loops, and verify zero steady-state CPU or wake churn on lifecycle/reload hooks.
- **Preserve sandbox and privacy boundaries:** Keep the Private Tier (`~/agent-private/{lifeos,pim,workboard}` and private host roots) kernel-unmounted in cloud harnesses and enforced server-side via cryptographic local-vs-cloud Gateway tokens (`cloud_restricted=True`); coordinate private cutovers through a local `lifeos` peer (unified `mypai` MCP `send_peer` to `session:lifeos-ops`) gated by explicit Principal approval and dereferenced backups ([Runtime & LifeOS](runtime-and-lifeos.md)).

### Offline Test Coverage, Test-First GUI Guards & Cumulative `0 → N` Live Regression Gates

Every feature, edge case, and bug fix requires strong automated tests before merge and cumulative live verification before milestone closeout.

- **Offline first:** Write hermetic unit and regression tests (mocking `sysfs`, D-Bus, cgroups, RPC, or sandbox configs where live daemons or GPUs are absent) so `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `web-check`, `web-test`, `test`, `bridge-test`) and `make docs` pass locally with zero warnings or errors.
- **Test-first UI & desktop guards:** Before visual, layout, or desktop UX overhauls, establish or update hermetic multi-layer E2E and accessibility (`axe-core`) checks (`make e2e` backed by an in-process mock Gateway) so regressions and contrast/runtime errors are caught automatically alongside visual screenshots.
- **Cumulative live regression gate:** Before signing off any milestone, never test only the newly changed slice — re-run the entire cumulative battery (`Milestones 0 → N`) per [Operations & E2E Testing](operations.md), extending the battery with permanent checks for the new milestone.

### Docs Discipline During Rapid Churn

Keep documentation accurate without bogging down active multi-milestone architecture sprints in premature prose rewrites.

- **During active churn:** Keep operational SSOT files strictly current — `AGENTS.md`, [Backlog & TODO](todo.md), the active `docs/milestoneN-design-spec.md`, [History & Decisions](history.md), and any directly touched runbook or subsystem reference.
- **Running Milestone-Change Doc (`docs/milestoneN-changes.md`):** During Step 2 (`M0`) and Step 3 (parallel `/swarm` waves), record a concise running change log in `docs/milestoneN-changes.md` structured around **three explicit buckets** that become the authoritative grounding for Step 4's docs update:

    - **Architectural changes & invariants:** new, changed, or retired component boundaries, trust/sandbox/auth boundaries, data and control flows, execution/lifecycle models, and key architectural shifts or trade-offs (grounding `docs/architecture.md` and top-level narratives).
    - **User-facing & operational changes:** new or changed UI, Console, Signal, desktop, slash-command, hotkey, CLI, and operator-runbook behaviors (grounding `docs/user-guide.md`, `README.md`, and `docs/operations.md`).
    - **Contracts & surface deltas:** new, changed, or deleted binaries, systemd units, ports, MCP tools, HTTP routes, DB schemas/migrations, config keys, env vars, sandbox capabilities, and core-tech pins (grounding `docs/naming-and-contracts.md` and `docs/sandbox-and-topology.md`).

    Skip commit-level minutiae or trivial internal refactors. Step 4's Deep Documentation Update & Restructure Run consumes `docs/milestoneN-changes.md` as its authoritative input checklist, then deletes it (folding the permanent summary into [History & Decisions](history.md)) once all canonical docs are synced.
- **Defer site-wide polish:** Save cross-cutting narrative restructures, overlapping-page merges, link sweeps, and static-site engine migrations (such as MkDocs → Zensical) for a dedicated stabilization cap once interfaces settle — centering that overhaul on **MyPAI's unique integration layer** (how LifeOS, `omp`, `agy`, local inference, Principal Gateway, Dagu workflows, and `sandbox-ctl` unify into one cohesive local-first platform, cutting redundant upstream tool prose in favor of integration flows, contracts, and operator runbooks).
- **Harness-neutral repository docs:** Keep `AGENTS.md` and `docs/` harness-neutral; harness-specific rules live in `gemini/GEMINI.md` or `omp/agent/`.

---

## 2. Reusable Milestone Lifecycle

Every roadmap milestone follows four structured steps from design lock to archived closeout.

```mermaid
flowchart LR
    S1["1. /grill-me<br/>Lock contracts & boundaries<br/>into milestoneN-design-spec.md"] --> S2["2. M0 Baseline<br/>Commit clean HEAD, shared<br/>migrations & skeleton configs"]
    S2 --> S3["3. Parallel /swarm Waves<br/>workspace: share, disjoint files,<br/>Coordinator-only merges"]
    S3 --> S4["4. Live Upgrade & Gate<br/>make all/docs, /v1/system/upgrade,<br/>Milestones 0->N gate & history.md"]
```

### Step 1 — `/grill-me` (Contract & Spec Lock)

Run a focused `/grill-me` design session in a **fresh frontier session** before writing implementation code.

- Interrogate every schema, API route, CLI flag, entity prefix, sandbox capability, trust boundary, and backward-compatibility question with the Principal until zero ambiguities remain.
- **Early cross-milestone architecture & unlocks alignment:** Research and interactively align major architectural decisions and newly unlocked upstream capabilities across Milestones `N`, `N+1`, and `N+2` together as one unified target architecture upfront so Milestone `N` seams cleanly support later milestones without rework.
- **Start-of-Milestone Live Telemetry Health Check:** Inspect current live telemetry (`/v1/telemetry/summary`, `/v1/telemetry/weekly` anomalies, `/v1/telemetry/roi`, `local-router` errors/cache-hit, and recent `principal_turn_telemetry` spans) for anything that looks foul (error spikes, missing `call_id`/`parent_call_id` linkage, runaway tokens/latencies, low cache hits, dead/stalled workers, or noisy hooks). If an anomaly is not already described, add it to [`docs/todo.md#known-issues`](todo.md#known-issues) so it can be triaged into the milestone or tracked explicitly.
- Perform the **upfront Architecture & Trust-Boundary Review** (Step 1 lightweight gate) before any parallel workers begin coding.
- Record the locked contract in `docs/milestoneN-design-spec.md` (following the pattern of archived [Milestone 20](archive/phase20-design-spec.md) and [Milestone 21](archive/milestone21-target-architecture.md) specs), including:

    - Locked architectural decisions, schemas, and naming tables.
    - Wave / sub-milestone topology and a **strictly disjoint file-ownership table**.
    - An explicit legacy/dead-code purge checklist.
    - Measurable verification and closing-gate criteria.
- Link `docs/milestoneN-design-spec.md` from `mkdocs.yml` and [Backlog & TODO](todo.md).

### Step 2 — `M0` (Clean Baseline, Core-Tech Upgrade Sweep & Shared Foundations)

Prepare a spotless branching point single-threaded before fanning out parallel workers.

- Review and commit any pre-existing live-verified dirty tree (including submodule pointers such as `submodules/aur-packages`) so `git status` is clean.
- **Core-Technology Tracking & Upgrade Sweep (when scheduled for the milestone):** Run the upstream tracking/upgrade loop (see [Section 2.1](#21-core-technology-tracking-upgrade-capability-integration)) during `M0` so every parallel wave builds on verified, pinned core dependencies (`omp`, `Dagu`, `Strata`, `signal-cli`/`libsignal-client`, `src/webui/` Vite/Svelte, LifeOS overlay) before adding new features on top.
- Land shared prerequisites that multiple parallel tracks depend on — for example, DB migrations, core package splits/moves, shared schema skeletons, or `Makefile`/`pyproject.toml` wiring.
- **Start the running milestone-change doc:** Create `docs/milestoneN-changes.md` (and link it under `Operations & Governance` in `mkdocs.yml` while active) with a crisp `## Wave 0 (M0)` section covering architectural shifts, user-facing changes, and surface/contract deltas landed in `M0` (component/trust boundaries, schema/API contracts, core-tech pins, config/env changes, deletions).
- Run `make all && make docs` and commit cleanly so every parallel `/swarm` worker branches from one green `HEAD`.

### 2.1 Core-Technology Tracking, Upgrade & Capability Integration

Keep upstream dependencies (`oh-my-pi`, `Dagu`, `Strata`, `signal-cli`/`libsignal-client`, `ggml`/`llama-cpp`, `src/webui/` toolchain, LifeOS overlay) continuously tracked while strictly separating **binary/dependency upgrades** from **feature adoption** (detailed script commands live in [Core-Technology Update Flow](sandbox-and-topology.md#7-core-technology-update-feature-integration-flow)):

1. **Track & Curate:** Refresh upstream status dumps (`submodules/aur-packages/scripts/update-*-status.py`) and update the curated system-facing summaries (`submodules/aur-packages/research/*-status-summary.md`), explicitly separating breaking changes, ABI constraints, and newly unlocked capabilities.
2. **Pin, Build & Verify (`Wave 0 / M0`):** Pin exact vetted tags/commits (verifying ABI couplings such as `signal-cli`'s exact `libsignal-client` POM pin and holding before breaking major rewrites such as Dagu `v3.0`), regenerate local PKGBUILD patches strictly via `git write-tree`-verified snapshot chains, validate every package with `namcap`, `.SRCINFO`, and binary/linkage probes, and install/verify live before building new features on top.
3. **Document Unlocked Possibilities:** Update [Core Technologies](core-technologies.md) with current pins/holds and record every worthwhile newly unlocked upstream capability (along with VRAM, sandbox, and SSOT impact) in [Backlog & TODO](todo.md) so the Principal can triage what to adopt, defer, or skip.
4. **Integrate Selectively:** Adopt approved capabilities in scoped, tested feature tracks (`Waves 1–N`) — never bundling unverified feature rewrites blindly into the raw upgrade step.

### Step 3 — Parallel `/swarm` Waves (`workspace: "share"`)

Open a **fresh Coordinator session** and fan out independent tracks across `workspace: "share"` workers.

- **Pre-launch ground-truth & seam locking:** Before launching any wave, verify actual repository file paths and cross-module imports against the design spec so no two workers collide on hidden shared callers. When two parallel tracks meet across an interface (e.g., new MCP tool names, method signatures, or channel hints), lock the exact contract upfront in both briefs or have sibling workers confirm 1:1 on the board before coding.
- **Strict disjoint ownership:** Every editable file belongs to at most one worker in a wave. State both `You own` and explicit `Do NOT touch` boundaries in each worker brief.
- **No overlapping edits:** Shared files (`mkdocs.yml`, `AGENTS.md`, `docs/todo.md`, `local-inference.yml`, `mypai.yml`) are either owned by one designated track in that wave or updated solely by the Coordinator between waves.
- **Active swarm health monitoring:** Keep a stall `monitor` active, and inspect `swarm status` whenever a worker completes so any silently idle worker (e.g., one that paused after writing files before running tests/committing) is recovered immediately rather than waiting for a stall timeout.
- **Submodule discipline:** If a track modifies a submodule (such as `submodules/aur-packages`), the worker commits inside the submodule first, updates the submodule pointer in its `mypai` commit, and reports both SHAs and worktree path.
- **Local worker verification:** Workers run relevant unit tests, linters, typechecks, and `make docs` (for doc tracks) — plus visual `Screenshot:` captures for UI tracks — execute all required legacy deletions inside their replacing track, commit cleanly in their `workspace: "share"` worktree without pushing, and report `@coordinator [done]` with commit SHA, worktree path, summary, observed verification output, and a concise **`Doc-Relevant Changes`** section split into **Architectural Changes**, **User-Facing Changes**, and **Contracts/Surface Deltas** (explicitly noting any added, changed, or retired system/Python dependencies, binaries, or shipped files for `PKGBUILD` sync alongside other high-signal deltas needed for Step 4's docs update).
- **Coordinator-only merges & cross-track integration verification:** Only the Coordinator merges worker branches into the integration tree, resolves any submodule pointer updates, kills completed helpers, keeps `submodules/aur-packages/mypai-git/PKGBUILD` and `.SRCINFO` strictly in sync (`namcap`-validated via `skill://archlinux-pkgbuild`) whenever system or Python `depends`/`optdepends`/`checkdepends`, binaries, or shipped paths change, appends each merged wave's concise `Doc-Relevant Changes` into `docs/milestoneN-changes.md` (avoiding parallel merge conflicts on one shared doc), enforces the Step 3 → 4 legacy-deletion & boundary-delta check (rejecting orphaned shims, dead flags/routes, or stale docs), and runs `make all && make docs` (plus `make web-e2e` / `make e2e` at UI/final wave boundaries) to catch cross-track seam bugs early.

### Step 4 — Live Upgrade, Cumulative Verification & Archive

Close the milestone with full live verification and SSOT cleanup before starting the next milestone.

1. Run `make all && make docs && make e2e` across the fully merged tree (`make e2e` runs Layers 1–4 locally, with Layers 1–3 mirrored in GitHub Actions CI).
2. **Major architectural milestones — Deep Security, Architecture Simplification & Legacy-Sweep Gate:** Before live cutover on designated milestones (see [Section 4](#4-two-tier-security-architecture-legacy-sweep-cadence)), spawn two parallel read-only audit workers over the merged tree:

    - **`security-arch-auditor`:** Trust boundaries, privilege separation, auth/CSP/XSS/iframe/WS surfaces, clean file placement, and legacy/dead-code residue.
    - **`arch-dedup-auditor`:** Naming clarity, single architectural entry points, feature/code/route/constant duplication, accidental recreations or near-parallel implementations, and architectural friction points — targeting maximal minimization and clarity.

    Resolve blocking security findings, **present the architectural simplification & friction findings and converse with the Principal**, and reintegrate approved consolidations — delegating disjoint remediation tracks to parallel `workspace: "share"` workers when multiple independent areas need fixes, then re-running `make all && make docs && make e2e` — before proceeding to live cutover. Record deferred larger refactors (e.g., monolith splits or cross-cutting renames) explicitly in [Backlog & TODO](todo.md) for the next milestone's `M0`.
3. Deploy config/manifest/script changes through Principal Gateway `POST /v1/system/upgrade` (and execute any Principal-approved host steps such as local `lifeos` peer cutovers via unified `mypai` MCP or live hardware recalibrations). Whenever a milestone introduces new KeePassXC secrets (`sandbox-ctl secret add kpxc://... --generate 32`), always pair creation with an interactive `sandbox-ctl secret get kpxc://... >/dev/null` first-access check so the Principal can tick **Remember** in KeePassXC before systemd `*-secrets.service` units resolve them headlessly.
4. Run live checks for every new Milestone `N` capability, plus any required A/B quality or latency gates requiring Principal sign-off.
5. Execute the **cumulative `Milestones 0 → N` regression gate** ([Operations & E2E Testing](operations.md)) and add permanent Milestone `N` live checks to `docs/operations.md` where applicable.
6. **End-of-Milestone Live Work Board Dogfooding:** Consolidate the current live Work Board (`Verify All` + `Dedup/Merge`), pick or create one real high-value issue, and run it end-to-end through the complete live Work Board chain (`intake → plan → build → verify → review → ship`) until shipped.
7. **End-of-Milestone Live Telemetry, Hardware-Load & Test-Hygiene Check:** Re-inspect live telemetry after cutover (`/v1/telemetry/summary`, `/v1/telemetry/weekly` anomalies, `/v1/telemetry/roi`, `local-router` errors/cache-hit, and post-upgrade `principal_turn_telemetry` Call-Trees) **and** verify post-upgrade idle GPU/iGPU/CPU behavior (catching unexpected retry loops or boot load spikes such as duplicate `tiny` orphan summaries). Also confirm test-suite hygiene (no obsolete wall-clock sleeps or stale tests, keeping `make all` and `make docs` fast). Fix regressions immediately or, if an anomaly is out of scope and not already described, document it in [`docs/todo.md#known-issues`](todo.md#known-issues).
8. **Deep Documentation Update & Restructure Run:** Consume `docs/milestoneN-changes.md` (architectural changes, user-facing changes, and contract/surface deltas) as the authoritative grounding manifest to perform a thorough documentation refresh and structural audit across `README.md`, `AGENTS.md`, `docs/`, `mkdocs.yml`, and runbooks:

    - **Refocus on the evolving holistic architectural vision & core USPs:** Don't merely append milestone deltas — step back and realign top-level docs (`README.md`, `docs/architecture.md`, `docs/user-guide.md`) around the overarching system we are building toward and what makes MyPAI distinct: **(a) natural yet structured Principal ↔ Agent communication anywhere**, deeply integrated into target technologies (GNOME Shell 51 Console, zero-wait Signal companion, WebUI, voice/dictation, CLI/IDE harnesses); **(b) local-first sovereignty by design** (local inference, voice, vision, PIM, and workflows under strict sandbox/privacy boundaries with selective, non-private cloud leverage); and **(c) automated Judge & Principal Decision Automation** (constrained-decoding `DecisionEngine`, automated verification/triage, and risk-tiered decision delegation that remove routine babysitting while preserving a hard Principal floor on high-risk actions).
    - **Aggressively prune, replace & verify:** Remove stale or superseded pages, consolidate overlapping prose, and actively audit milestone-era static assets and companion packs (such as old `docs/images/phase*` screenshot sets, NotebookLM packs under `docs/notebooklm/`, and outdated walkthroughs) — **never leave stale milestone media lingering**; either recreate/refresh them against the live system or ask the Principal whether to drop them. Keep every diagram `<= 9` blocks and every contract aligned with the live system, verify clean file placement across `docs/`, delete `docs/milestoneN-changes.md` (and its temporary `mkdocs.yml` entry) once every delta is absorbed into canonical docs, and ensure `make docs` passes strictly with zero warnings.
9. **Capture Milestone Unlocks in [Backlog & TODO](todo.md):** Record newly unlocked possibilities, architectural seams, and follow-on capabilities enabled by Milestone `N` into `docs/todo.md` so the Principal can evaluate and integrate them in Milestone `N+1`.
10. Update [History & Decisions](history.md) (condensing delivered waves and linking archived specs), update [Backlog & TODO](todo.md), verify `make all && make docs` one final time, and commit cleanly.
11. **GitHub Push & Remote CI Verification:** Remind the Principal to push the verified commits (including any updated submodule pointers such as `submodules/aur-packages`) to GitHub, and verify that remote GitHub Actions CI passes green before final milestone sign-off.

---

## 3. General Execution-Budget Profiles (Plan-Agnostic)

Choose an execution-budget profile at milestone kickoff based on current quota headroom and concurrency needs.

### Standard Quota Profile

Optimized for 5-hour rolling quota conservation and disciplined token spend across smaller sessions.

- **Planning (`/grill-me`):** Frontier model in a fresh session until the milestone spec is locked.
- **`M0` single-threaded prep:** **Orchestrator** (or lightweight planner) for mechanical migrations, file moves, and baseline commits.
- **Parallel `/swarm` waves:** Keep concurrency lean (2–3 workers, or smaller sequential waves). Reserve the frontier model for architecture/backend tracks and route docs, UI, or mechanical edits to `flash` / `flash_lite` (or Helium High).
- **Context hygiene:** Watch active context growth during heavy reads/tool loops and open a fresh session between waves (`M0` → Wave 1 → Closing Gate).

### High-Throughput Swarm Profile

Optimized for multi-day sprint headroom without 5-hour throttling, maximizing wall-clock throughput.

- **Planning & Coordinator:** Frontier model (`pro` / Neon High) throughout `/grill-me`, wave coordination, merges, and closing gates.
- **Parallel `/swarm` waves:** Fan out **4–9 disjoint `workspace: "share"` workers** simultaneously after `M0`.
- **Worker model pinning:** Pin core architecture, security, inference, and backend tracks to the frontier model; pin documentation, UI, and cleanly bounded mechanical slices to Helium High or `flash` / `flash_lite`.
- **Empirical weekly budget calibration:** Full end-to-end milestones (from `/grill-me` preplanning through `M0`, parallel `/swarm` implementation, Tier 2 audit, live cutover, and next-milestone prep) consume roughly **~10% of weekly budget per milestone** (~18% for two milestones, ~30% for three — sustaining **~10 full milestones/week** under the High-Throughput Swarm profile).

### Stage-by-Stage Cadence Guardrails

| Stage | Standard Quota Profile | High-Throughput Swarm Profile | Mandatory Guardrails |
| :--- | :--- | :--- | :--- |
| **1. Milestone Planning (`/grill-me`)** | Frontier model (fresh session) | Frontier model (fresh session) | Keep full reasoning until schemas, APIs, naming, and disjoint track boundaries are locked in `docs/milestoneN-design-spec.md`. |
| **2. Single-Threaded Prep (`M0`)** | **Orchestrator** | Frontier model (`pro` / Neon High) | Verify `make all && make docs` green and commit cleanly before starting any `/swarm` workers. |
| **3. Parallel Waves (`/swarm`)** | Frontier Coordinator + lean 2–3 workers (`flash` / Helium High on mechanical slices) | Frontier Coordinator + 4–9 parallel `workspace: "share"` workers (frontier on core, Helium High / `flash` on docs/UI) | **Never launch `/swarm` while on `Orchestrator`** (workers inherit the coordinator's model by default). Open a fresh Coordinator session after `M0`. |
| **4. Audit, Remediation, Live Upgrade & Gate** | Frontier Coordinator (+ read-only audit / scoped remediation workers as needed) | Frontier Coordinator (+ parallel audit & disjoint remediation workers) | Coordinator owns merges, Principal alignment on audit findings, `make all && make docs && make e2e`, `POST /v1/system/upgrade`, cumulative `Milestones 0 → N` gate, and final `history.md` / `todo.md` sync. |

- **Slim copy-paste milestone handoff:** When transitioning between stages (`/grill-me` → `M0` → fresh `/swarm` Coordinator), keep all general execution doctrine in this playbook and all milestone-specific wave scope/state in [Backlog & TODO](todo.md) / `docs/milestoneN-changes.md`. End the stage with an **ultra-slim copy-paste handoff prompt** (~5–8 lines: clean baseline commit SHA, target milestone/wave, pointers to this playbook, `docs/todo.md`, active spec(s), and any brand-new live notes not yet written to docs) — never duplicate playbook rules or spec prose inside the prompt, and let the Principal choose the fresh session's model and `/swarm` mode directly.

---

## 4. Two-Tier Security, Architecture & Legacy-Sweep Cadence

Balance fast milestone velocity with rigorous security and architectural hygiene using two complementary tiers.

### Tier 1 — Per-Milestone Lightweight Checks (Every Milestone)

Embedded directly into every milestone's normal workflow with minimal overhead:

- **Upfront Architecture & Trust-Boundary Review (Step 1):** Inspect data flows, sandbox capabilities, secret access, and cross-harness boundaries during `/grill-me` before parallel tracks begin writing code.
- **Mandatory Legacy Deletion, Naming & Clean File Placement Gate (Step 3 → 4):** Each replacing track must delete its superseded code, shims, flags, routes, and stale docs as part of the track itself; the Coordinator rejects any merged wave that leaves orphaned shims, dead routes/flags, stale doc references, or stray/misplaced files in unclear locations.
- **Boundary-Delta Check:** Review every diff introducing or modifying sandbox capabilities (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`), D-Bus endpoints, network listeners, or KeePassXC/secret touchpoints against deny-by-default confinement.

### Tier 2 — Deep Security, Architecture & Legacy-Sweep Gates (Major Milestones)

Scheduled exclusively at major architectural inflection points — **after Step 3 merge and *before* Step 4 live cutover** — so newly introduced trust boundaries and surfaces are audited before the next layer cements on top.

- **Dedicated `security-arch-auditor` worker:** Inspects the merged tree read-only across trust boundaries, privilege separation, auth/CSP/XSS/iframe/WS surfaces, architectural uniformity, clean naming, **clean file placement** (finding files in strange, stray, or unclear locations across the repo, overlays, docs, and `scratch/` and recommending moves to better canonical homes — enforced with the same strictness as clean naming), and full legacy/dead-code residue.
- **Parallel `arch-dedup-auditor` worker (Simplification, Single Entry Points & Friction Review):** Runs alongside `security-arch-auditor` read-only across the merged tree specifically hunting for naming drift, competing or fragmented entry points, duplicated or near-parallel features/code/routes/constants/helpers, and architectural friction points — with the explicit target to minimize and clarify the system. Present its prioritized findings to the Principal, align interactively on what to collapse or refactor now versus defer, and reintegrate the approved simplifications before live cutover.

---

## 5. Wave Launch & Closing Checklists

### Wave Launch Checklist

- [ ] Start-of-milestone live telemetry checked (`/v1/telemetry/{summary,weekly,roi}`, `local-router` usage/errors); any new anomalies added to [`docs/todo.md#known-issues`](todo.md#known-issues).
- [ ] `docs/milestoneN-design-spec.md` locked via `/grill-me` (including upfront Architecture & Trust-Boundary Review) with explicit disjoint file ownership per track.
- [ ] `M0` baseline committed with spotless `git status` (including any submodule pointers, scheduled Core-Technology Upgrade Sweep artifacts, and initial `docs/milestoneN-changes.md` `Wave 0 (M0)` entry).
- [ ] Newly unlocked upstream capabilities from the Core-Tech tracking sweep documented in [Backlog & TODO](todo.md) for selective integration.
- [ ] Fresh Coordinator session opened on a frontier model (not `Orchestrator`).
- [ ] Every worker brief specifies exact `You own` files, `Do NOT touch` boundaries, legacy deletion scope, verification commands, `Doc-Relevant Changes` report section (architectural changes, user-facing changes, and contract/surface deltas), and commit-without-push rules.

### Milestone Closing Gate Checklist

- [ ] All wave worktrees merged cleanly by Coordinator, wave `Doc-Relevant Changes` appended to `docs/milestoneN-changes.md`, and finished helpers killed.
- [ ] `submodules/aur-packages/mypai-git/PKGBUILD` and `.SRCINFO` updated (via `skill://archlinux-pkgbuild`) for any added, changed, or retired system/Python `depends`, `optdepends`, `checkdepends`, binaries, or shipped paths so `mypai-git` remains cleanly buildable as a standard AUR package.
- [ ] Step 3 → 4 merge gate verified: zero orphaned shims, dead flags/routes, unreviewed boundary deltas, or stale doc references.
- [ ] `make all && make docs && make e2e` passes with zero errors or MkDocs warnings.
- [ ] *(Major milestones)* Parallel Tier 2 read-only `security-arch-auditor` + `arch-dedup-auditor` (naming, single entry points, feature/code/route/constant duplication or near-parallel implementations, and architectural friction) completed prior to live cutover, findings discussed with the Principal, and approved security fixes, stray-file relocations, and simplifications reintegrated cleanly.
- [ ] Live cutover applied via Principal Gateway `POST /v1/system/upgrade` (and any Principal-approved host/LifeOS steps completed).
- [ ] Cumulative `Milestones 0 → N` live regression gate passed ([Operations & E2E Testing](operations.md)).
- [ ] Live Work Board consolidated (`Verify All` + `Dedup/Merge`) and one real high-value card run end-to-end until shipped.
- [ ] End-of-milestone live telemetry checked post-cutover (`/v1/telemetry/{summary,weekly,roi}`, `local-router` usage/errors); any undocumented foul patterns fixed or logged in [`docs/todo.md#known-issues`](todo.md#known-issues).
- [ ] Deep Documentation Update & Restructure Run completed from `docs/milestoneN-changes.md` (top-level narrative refocused on MyPAI's evolving holistic architecture & USPs — natural+structured Principal ↔ Agent communication anywhere, deep target-tech integration, local-first sovereignty, and automated Judge / Principal Decision Automation — aggressively pruning, refreshing, or asking the Principal to drop stale milestone images/media/NotebookLM packs, aligning `README.md`, `AGENTS.md`, `docs/`, and `mkdocs.yml` with live contracts, removing `docs/milestoneN-changes.md` after absorption, and passing `make docs` strictly).
- [ ] Milestone `N` newly unlocked possibilities recorded in [Backlog & TODO](todo.md) for Milestone `N+1` consideration.
- [ ] [History & Decisions](history.md) and [Backlog & TODO](todo.md) updated and committed cleanly.
- [ ] Principal reminded to push commits (and any updated submodules) to GitHub, and GitHub Actions CI verified green.
