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
- **Derived live copies only:** `~/.omp`, `~/.gemini`, `~/.config/{mypai,dagu,systemd/user}`, `~/.local/share/mypai/src`, and `~/.local/bin` are strictly derived copies (see [Host Topology & Installed Files](host-topology.md#installed-files-single-source-of-truth-map)). Never hand-edit live copies as a fix.
- **Principal-approved host deployment:** Always edit repository files first, then deploy live updates via Principal Gateway `POST /v1/system/upgrade` (or `/v1/system/restart` with `X-MyPAI-Peers-Role: admin` and Bearer `$PRINCIPAL_GATEWAY_TOKEN`) so host preflight and `HIGH-RISK` Principal approval execute `sandbox-ctl scriptcopy` → `sandbox-ctl install` → unit restart atomically.

### Clean Architectural Uniformity & Zero Implicit Magic

Prefer clean, explicit, uniform architectural solutions over quick workarounds or hidden behavior.

- **Confirm naming before building:** Align binaries, MCP keys, systemd units, API routes, entity IDs, and config keys with the Principal upfront (for example, uniform `IN-`/`AK-`/`AP-`/`AT-`/`CL-`/`WK-`/`EP-`/`PL-` prefixed UUIDv7 IDs and uniform CLI flags across `bin/principal-{inform,ask,approval}`).
- **Check sibling consistency:** After modifying any manifest, KeePassXC entry, route, or service unit, verify sibling entries match (for example, deny-by-default `general.capabilities` across all four manifests in [Sandbox Manifests](sandbox-manifests.md)).
- **No silent fallbacks or implicit magic:** Never synthesize hidden default sessions from environment variables when a config file is missing, or silently fall back between competing config mechanisms. Fail clearly or stay explicitly unconfigured instead.
- **Preserve sandbox and privacy boundaries:** Keep `~/agent-private/lifeos` kernel-unmounted in cloud harnesses; coordinate private cutovers through a local `lifeos` peer (`peers-mcp`) gated by explicit Principal approval and dereferenced backups ([LifeOS Upgrade Runbook](lifeos-upgrade-runbook.md)).

### Offline Test Coverage & Cumulative `0 → N` Live Regression Gates

Every feature, edge case, and bug fix requires strong automated tests before merge and cumulative live verification before phase closeout.

- **Offline first:** Write hermetic unit and regression tests (mocking `sysfs`, D-Bus, cgroups, RPC, or sandbox configs where live daemons or GPUs are absent) so `make all` (`format`, `lint`, `typecheck`, `ts-typecheck`, `test`, `bridge-test`) and `make docs` pass locally with zero warnings or errors.
- **Cumulative live regression gate:** Before signing off any phase, never test only the newly changed slice — re-run the entire cumulative battery (`Phases 0 → N`) per [Live E2E Testing](e2e-testing.md), extending the battery with permanent checks for the new phase.

### Docs Discipline During Rapid Churn

Keep documentation accurate without bogging down active multi-phase architecture sprints in premature prose rewrites.

- **During active churn (e.g., Phases 11–13):** Keep operational SSOT files strictly current — `AGENTS.md`, [Backlog & TODO](todo.md), the active `docs/phaseN-design-spec.md`, [History & Decisions](history.md), and any directly touched runbook or subsystem reference.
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

### Step 2 — `M0` (Clean Baseline & Shared Foundations)

Prepare a spotless branching point single-threaded before fanning out parallel workers.

- Review and commit any pre-existing live-verified dirty tree (including submodule pointers such as `submodules/aur-packages`) so `git status` is clean.
- Land shared prerequisites that multiple parallel tracks depend on — for example, DB migrations, core package splits/moves, shared schema skeletons, or `Makefile`/`pyproject.toml` wiring.
- Run `make all && make docs` and commit cleanly so every parallel `/swarm` worker branches from one green `HEAD`.

### Step 3 — Parallel `/swarm` Waves (`workspace: "share"`)

Open a **fresh Coordinator session** and fan out independent tracks across `workspace: "share"` workers.

- **Strict disjoint ownership:** Every editable file belongs to at most one worker in a wave. State both `You own` and explicit `Do NOT touch` boundaries in each worker brief.
- **No overlapping edits:** Shared files (`mkdocs.yml`, `AGENTS.md`, `docs/todo.md`, `local-inference.yml`, `mypai.yml`) are either owned by one designated track in that wave or updated solely by the Coordinator between waves.
- **Submodule discipline:** If a track modifies a submodule (such as `submodules/aur-packages`), the worker commits inside the submodule first, updates the submodule pointer in its `mypai` commit, and reports both SHAs and worktree path.
- **Local worker verification:** Workers run relevant unit tests, linters, typechecks, and `make docs` (for doc tracks), execute all required legacy deletions inside their replacing track, commit cleanly in their `workspace: "share"` worktree without pushing, and report `@coordinator [done]` with commit SHA, worktree path, summary, and observed verification output.
- **Coordinator-only merges:** Only the Coordinator merges worker branches into the integration tree, resolves any submodule pointer updates, kills completed helpers, enforces the Step 3 → 4 legacy-deletion & boundary-delta check (rejecting orphaned shims, dead flags/routes, or stale docs), and runs `make all && make docs` at every wave boundary.

### Step 4 — Live Upgrade, Cumulative Verification & Archive

Close the phase with full live verification and SSOT cleanup before starting the next phase.

1. Run `make all && make docs` across the fully merged tree.
2. **Milestone phases only — Deep Security, Architecture & Legacy-Sweep Gate:** Before live cutover on designated milestone phases (see [Section 4](#4-two-tier-security-architecture-legacy-sweep-cadence)), spawn a dedicated read-only `security-arch-auditor` worker over the merged tree and resolve any blocking findings before proceeding.
3. Deploy config/manifest/script changes through Principal Gateway `POST /v1/system/upgrade` (and execute any Principal-approved host steps such as local `lifeos` peer cutovers via `peers-mcp` or live hardware recalibrations).
4. Run live checks for every new Phase `N` capability, plus any required A/B quality or latency gates requiring Principal sign-off.
5. Execute the **cumulative `Phases 0 → N` regression gate** ([Live E2E Testing](e2e-testing.md)) and add permanent Phase `N` live checks to `docs/e2e-testing.md` where applicable.
6. **Capture Phase Unlocks in [Backlog & TODO](todo.md):** Record newly unlocked possibilities, architectural seams, and follow-on capabilities enabled by Phase `N` into `docs/todo.md` so the Principal can evaluate and integrate them in Phase `N+1`.
7. Update [History & Decisions](history.md) (condensing delivered milestones and linking `docs/phaseN-design-spec.md`), update [Backlog & TODO](todo.md), verify `make all && make docs` one final time, and commit cleanly.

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

- **Verified programmatic milestone handoff:** When transitioning between milestones (`/grill-me` → `M0` → fresh `/swarm` Coordinator), the current agent can launch the next fresh session directly on the Principal's behalf (via the harness's conversation API — e.g., Antigravity's `conversations` skill `ConversationService/CreateConversation` with `"projectId": "$ANTIGRAVITY_PROJECT_ID"`, `"model": "pro"`, and the scoped handoff prompt) and return a clickable `conversation://<id>` link, avoiding manual copy-paste and keeping context lean without `/compact` bloat.

---

## 4. Two-Tier Security, Architecture & Legacy-Sweep Cadence

Balance fast phase velocity with rigorous security and architectural hygiene using two complementary tiers.

### Tier 1 — Per-Phase Lightweight Checks (Every Phase)

Embedded directly into every phase's normal workflow with minimal overhead:

- **Upfront Architecture & Trust-Boundary Review (Step 1):** Inspect data flows, sandbox capabilities, secret access, and cross-harness boundaries during `/grill-me` before parallel tracks begin writing code.
- **Mandatory Legacy Deletion + Step 3 → 4 Merge Gate:** Each replacing track must delete its superseded code, shims, flags, routes, and stale docs as part of the track itself; the Coordinator rejects any merged wave that leaves orphaned shims, dead routes/flags, or stale doc references behind.
- **Boundary-Delta Check:** Review every diff introducing or modifying sandbox capabilities (`mypai.yml`, `local-inference.yml`, `signal.yml`, `syncthing.yml`), D-Bus endpoints, network listeners, or KeePassXC/secret touchpoints against deny-by-default confinement.

### Tier 2 — Deep Security, Architecture & Legacy-Sweep Gates (Milestone Phases Only)

Scheduled exclusively at major architectural inflection points — **after Step 3 merge and *before* Step 4 live cutover** — so newly introduced trust boundaries and surfaces are audited before the next layer cements on top.

- **Dedicated `security-arch-auditor` worker:** Inspects the merged tree read-only across trust boundaries, privilege separation, auth/CSP/XSS/iframe/WS surfaces, architectural uniformity, and full legacy/dead-code residue.

---

## 5. Wave Launch & Closing Checklists

### Wave Launch Checklist

- [ ] `docs/phaseN-design-spec.md` locked via `/grill-me` (including upfront Architecture & Trust-Boundary Review) with explicit disjoint file ownership per track.
- [ ] `M0` baseline committed with spotless `git status` (including any submodule pointers).
- [ ] Fresh Coordinator session opened on a frontier model (not `Orchestrator`).
- [ ] Every worker brief specifies exact `You own` files, `Do NOT touch` boundaries, legacy deletion scope, verification commands, and commit-without-push rules.

### Phase Closing Gate Checklist

- [ ] All wave worktrees merged cleanly by Coordinator and finished helpers killed.
- [ ] Step 3 → 4 merge gate verified: zero orphaned shims, dead flags/routes, unreviewed boundary deltas, or stale doc references.
- [ ] `make all && make docs` passes with zero errors or MkDocs warnings.
- [ ] *(Milestone phases only)* Deep `security-arch-auditor` Tier 2 gate passed prior to live cutover.
- [ ] Live cutover applied via Principal Gateway `POST /v1/system/upgrade` (and any Principal-approved host/LifeOS steps completed).
- [ ] Cumulative `Phases 0 → N` live regression gate passed ([Live E2E Testing](e2e-testing.md)).
- [ ] Phase `N` newly unlocked possibilities recorded in [Backlog & TODO](todo.md) for Phase `N+1` consideration.
- [ ] [History & Decisions](history.md) and [Backlog & TODO](todo.md) updated and committed cleanly.
