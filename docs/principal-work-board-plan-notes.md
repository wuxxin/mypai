# Principal Work Board & Dagu Queue Architecture Plan (`mypai` / LifeOS)

> [!NOTE]
> **Implemented Specification:** This document records the original architecture plan. For the locked Phase 9 implementation details (prefixed UUIDv7 IDs `WK-`/`EP-`/`PL-`, kernel-isolated dual roots `$LIFEOS_CWD/WORK/<card_id>/` and `$XDG_STATE_HOME/mypai/work/<card_id>/`, `cron-local` queue, `bin/board-stage`, `bin/render-diff-html`, Signal `/board` triage, and nightly `lifeos-signal-harvest`), see [Phase 9 Design Spec](phase9-design-spec.md) and [Principal Gateway](principal-gateway.md#8-principal-work-board-jit-dispatcher-evidence-packs).

## 1. Architectural Overview & Separation of Concerns

This plan defines a **single unified Principal Work Board** supporting both **private local-only LifeOS tasks** and **cloud-backed tasks (`omp` cloud / `agy`)**, built on a strict separation between **state management** and **workflow execution**:

* **PostgreSQL + Principal Gateway (`:22085` + Control Plane `/ui` + Signal)** is the **single source of truth**:

  * Owns all Kanban columns, card ordering/priority, privacy lanes (`LOCAL` vs `CLOUD`), WIP limits, review history, and versioned Evidence Packs.
  * Runs a **Just-In-Time (JIT) Controller / Dispatcher** that promotes cards across stages and calls Dagu’s REST API (`/api/v1`).

* **Dagu (`:22080`)** is the **stateless, durable execution & concurrency engine**:

  * Executes discrete stage DAGs (`intake`, `plan`, `build`, `verify`, `ship`) with retry/logging/artifact durability.
  * **Not** used as a passive backlog store (Dagu queues cannot be configured with `max_concurrency: 0` and `dequeue` aborts runs).
  * **Not** used to hold long-lived paused runs for board-level `Review` (avoiding split-brain with Postgres, stale YAML snapshots, and hard-to-park runs). Dagu `human.task` / `workflow-approval` is reserved strictly for **in-flight micro-guardrails** (e.g., approving a sensitive tool call mid-step).

---

## 2. Unified Board Layout ("Boxes") & Trust Lanes

### 2.1 Trust / Execution Lanes (Mandatory Card Metadata)
Every card has an explicit **Lane** (trust boundary) and **Runner**:

| Lane Badge | Runner(s) | Scope & Hard Privacy Rule |
| :--- | :--- | :--- |
| **`LOCAL`** | `lifeos-local` | **Strictly local models only** across intake, planning, building, and verification. No cloud API keys in runtime environment; data never leaves the local host. |
| **`CLOUD`** | `omp-cloud`, `agy` | Non-sensitive / cloud-eligible coding and automation tasks. Higher parallel WIP. |

**Privacy Invariants:**
1. **All intake runs on `intake-local`** so raw ideas never reach a cloud provider before classification.
2. An agent may escalate a card **`CLOUD -> LOCAL`** (safer).
3. **Only the Principal** may downgrade a card **`LOCAL -> CLOUD`** (explicit confirmation required).
4. The Controller and stage DAG guards physically refuse to dispatch a `LOCAL` card to any `*-cloud` queue or cloud runner.

### 2.2 Board Columns & WIP Caps

```text
┌─────────┬──────────┬──────────────────────┬──────────────────────┬──────────┬──────────┐
│  Ideas  │ Backlog  │       Planning       │       Building       │  Review  │   Done   │
│ (Local) │ (Sorted) │ CLOUD ≤3 │ LOCAL ≤1  │ CLOUD ≤3 │ LOCAL ≤1  │ (Human)  │ (Shipped)│
├─────────┴──────────┴──────────────────────┴──────────────────────┴──────────┴──────────┤
│  Parked  (Always-visible shelf — deferred ideas, paused work, blocked/waiting items)   │
└────────────────────────────────────────────────────────────────────────────────────────┘
```

* **`Ideas`** *(Unbounded)*: Created by LifeOS local intake or Principal capture. Waiting for Principal triage (**Promote to Backlog** + confirm `LOCAL`/`CLOUD` lane, **Park**, or **Dismiss**).
* **`Backlog`** *(Unbounded, prioritized)*: Approved by Principal. Freely reorderable in Postgres/UI. Zero Dagu runs yet.
* **`Planning`** *(WIP cap: `CLOUD ≤ 3`, `LOCAL ≤ 1`)*: Agent inspects context/repo/LifeOS and outputs a structured plan (`goal`, `acceptance_criteria`, `test_plan`, `risk_level`).
  * Low-risk plans auto-mark `plan_approved = true` and advance to `planned`.
  * High-risk / ambiguous plans pause at `planned` (`plan_approved = false`) with a **`Needs Plan OK`** badge for quick Principal sign-off.
* **`Building`** *(WIP cap: `CLOUD ≤ 3`, `LOCAL ≤ 1`)*: Agent executes in an isolated git worktree/sandbox (or LifeOS workspace), runs tests, iterates on failures, commits changes, and hands off to verification.
* **`Review`** *(Zero compute — Human Gate)*: Displays the read-only **Evidence Pack** (Goal Evidence, Testing Evidence, optional collapsed Source Diff). Principal actions:

  * **Ship** -> enqueues `ship` on `ship-serial`
  * **Request Changes** -> appends feedback, returns card to `Building` reusing the same branch/worktree
  * **Re-plan** -> returns card to `Planning`
  * **Park** -> moves card to `Parked`
* **`Done`**: Merged/applied, worktree cleaned up, LifeOS memory/goals updated.
* **`Parked`** *(Always visible bottom shelf or dedicated column)*: Holds deferred ideas, blocked tasks (`reason`: `someday` | `blocked` | `paused-in-review`), or paused reviews. Moving any active card to `Parked` immediately frees its WIP slot.

---

## 3. Dagu Queue Configuration (`~/.config/dagu/config.yaml`)

Queues model **hardware & lock bottlenecks**, not Kanban columns:

```yaml
queues:
  enabled: true
  config:
    # Always local — small/fast model classifies & formats ideas before any cloud exposure
    - name: intake-local
      max_concurrency: 1

    # Single GPU mutex for all heavy local stages (plan-local, build-local, verify-local)
    # Prevents VRAM/KV-cache contention on a single local GPU.
    # Postgres JIT dispatcher ensures depth <= 1 so FIFO never clogs.
    - name: exec-local
      max_concurrency: 1

    # Cloud lane (omp-cloud / agy)
    - name: plan-cloud
      max_concurrency: 3
    - name: build-cloud
      max_concurrency: 3
    - name: verify-cloud
      max_concurrency: 3

    # Serialized finalization — eliminates git merge races and concurrent LifeOS state writes
    - name: ship-serial
      max_concurrency: 1
```

### Why Single `exec-local` Queue (`max_concurrency: 1`) Works Without Trade-Offs
* **No FIFO clogging:** Postgres holds all waiting cards. The Controller only enqueues **1 job into `exec-local` when `running == 0 && queued == 0`**, picking the highest-priority ready local stage in strict order:

  1. `verify-local` (finish already-built work first)
  2. `build-local` (finish already-planned work next)
  3. `plan-local` (start new local planning only if idle and `Planning [LOCAL] < 1`)
* **Full observability preserved:** Each stage remains its own DAG file (`plan-local.yaml`, `build-local.yaml`, `verify-local.yaml`) with labels (`stage`, `card_id`, `lane`), keeping Dagu logs and duration metrics cleanly separated.
* **Single-GPU safety:** Even a manual trigger in Dagu UI cannot launch two heavy local LLM sessions simultaneously. *(Only split `exec-local` into separate local queues later if a second physical GPU/compute device is added.)*

---

## 4. Postgres Data Model & State Machine

### 4.1 Explicit Card Lifecycle States
`ideas` -> `backlog` -> `planning` -> `planned` -> `building` -> `verifying` -> `review` -> `approved_to_ship` -> `shipping` -> `done`
*(Any non-terminal state may transition to `parked` and later resume to `backlog`, `planned`, or `review`.)*

### 4.2 Core Tables (Minimal Schema Blueprint)

```sql
CREATE TABLE board_cards (
    id                  BIGSERIAL PRIMARY KEY,
    title               TEXT NOT NULL,
    description         TEXT NOT NULL,
    source              TEXT NOT NULL,              -- 'lifeos' | 'principal'
    lane                TEXT NOT NULL DEFAULT 'LOCAL', -- 'LOCAL' | 'CLOUD'
    runner              TEXT NOT NULL DEFAULT 'lifeos-local', -- 'lifeos-local' | 'omp-cloud' | 'agy'
    status              TEXT NOT NULL DEFAULT 'ideas',
    park_reason         TEXT,                       -- 'someday' | 'blocked' | 'paused-in-review'
    priority            INT NOT NULL DEFAULT 100,
    risk_level          TEXT NOT NULL DEFAULT 'low', -- 'low' | 'high'

    -- Stage handoff tokens (structural ordering guarantees)
    plan_id             TEXT,
    plan_approved       BOOLEAN NOT NULL DEFAULT FALSE,
    worktree_path       TEXT,
    branch_name         TEXT,
    base_commit_sha     TEXT,
    build_commit_sha    TEXT,
    latest_evidence_id  BIGINT,
    approval_id         TEXT,

    -- Active execution tracking
    active_dagu_run_id  TEXT,
    active_dagu_dag     TEXT,
    attempt_count       INT NOT NULL DEFAULT 0,

    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),

    CONSTRAINT chk_lane CHECK (lane IN ('LOCAL', 'CLOUD')),
    CONSTRAINT chk_runner_lane CHECK (
        (lane = 'LOCAL' AND runner = 'lifeos-local') OR
        (lane = 'CLOUD' AND runner IN ('omp-cloud', 'agy'))
    )
);

CREATE TABLE board_evidence_packs (
    id                  BIGSERIAL PRIMARY KEY,
    card_id             BIGINT NOT NULL REFERENCES board_cards(id) ON DELETE CASCADE,
    attempt_no          INT NOT NULL,
    dagu_run_id         TEXT NOT NULL,
    plan_id             TEXT NOT NULL,
    build_commit_sha    TEXT,
    goal_status         TEXT NOT NULL,              -- 'pass' | 'partial' | 'fail'
    test_status         TEXT NOT NULL,              -- 'pass' | 'fail' | 'none'
    artifact_dir        TEXT NOT NULL,              -- e.g. $LIFEOS_CWD/WORK/<card_id>/evidence/<attempt_no> (LOCAL) or $XDG_STATE_HOME/mypai/work/<card_id>/evidence/<attempt_no> (CLOUD)
    summary_json        JSONB NOT NULL,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE board_events (
    id                  BIGSERIAL PRIMARY KEY,
    card_id             BIGINT NOT NULL REFERENCES board_cards(id) ON DELETE CASCADE,
    actor               TEXT NOT NULL,              -- 'principal' | 'controller' | 'dagu:<dag>'
    event_type          TEXT NOT NULL,              -- 'created' | 'promoted' | 'lane_changed' | 'review_feedback' | 'approved' | 'parked' | 'failed'
    payload             JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

---

## 5. Three-Layer Safety Guardrails (Preventing Out-of-Order Execution & Lane Leaks)

To guarantee `build` can **never** run before `plan`, `ship` can **never** run before Principal approval, and `LOCAL` work can **never** run on `CLOUD`:

### Layer 1: Transactional Controller Dispatch (`FOR UPDATE SKIP LOCKED`)
Example build dispatcher query (runs inside a single Postgres transaction that sets `status = 'building'` and `active_dagu_run_id` before committing):

```sql
SELECT id, lane, runner, plan_id
FROM board_cards
WHERE status = 'planned'
  AND lane = $1
  AND plan_id IS NOT NULL
  AND plan_approved = TRUE
  AND active_dagu_run_id IS NULL
ORDER BY priority DESC, created_at ASC
FOR UPDATE SKIP LOCKED
LIMIT 1;
```

### Layer 2: Mandatory Stage Tokens as DAG Parameters
Every stage DAG requires the immutable token emitted by the preceding stage:

* `plan-*`: requires `CARD_ID`
* `build-*`: requires `CARD_ID` + `PLAN_ID`
* `verify-*`: requires `CARD_ID` + `PLAN_ID` + `BUILD_COMMIT_SHA`
* `ship-serial`: requires `CARD_ID` + `BUILD_COMMIT_SHA` + `APPROVAL_ID`

### Layer 3: Fail-Fast Step 1 Guard Inside Every Stage DAG
Protects even against accidental manual runs in Dagu’s Web UI or CLI. Step 1 fails fast (<100ms) with a clear error before any LLM, sandbox, or git worktree starts:

```yaml
name: build-local
queue: exec-local
params:
  - CARD_ID: ""
  - PLAN_ID: ""

steps:
  - id: guard_ready
    command: |
      set -euo pipefail
      test -n "${CARD_ID}" && test -n "${PLAN_ID}"
      WORK_ROOT=$(board-stage authorize --card-id "${CARD_ID}" --stage build --lane LOCAL --run-id "${DAG_RUN_ID}" --token "${PLAN_ID}")
      test -s "${WORK_ROOT}/plans/${PLAN_ID}.json"

  - id: execute_build
    depends: [guard_ready]
    # ... local-only agent execution in isolated worktree/workspace ...
```

---

## 6. Controller Loop & Dagu REST Integration

The Principal Gateway (`:22085`) runs a lightweight reconciliation tick (e.g., every 5–10 seconds, plus instant wake-up on DAG completion callbacks):

1. **Reconcile active runs:** Poll/callback Dagu `GET /api/v1/dag-runs/{name}/{dagRunId}` for any card with `active_dagu_run_id IS NOT NULL` to handle crashes/timeouts cleanly (`active_dagu_run_id = NULL`, record failure event, mark blocked/retryable).
2. **Dispatch `ship-serial`:** If `GET /api/v1/queues/ship-serial` has `running + queued == 0`, dispatch next `approved_to_ship` card.
3. **Dispatch `LOCAL` lane (JIT via `exec-local`):**
   * Query `GET /api/v1/queues/exec-local`.
   * Only if `running == 0 && queued == 0`, dispatch **1** card in strict priority order:

     1. `status = 'verifying'` (ready for `verify-local`)
     2. `status = 'planned' AND plan_approved = TRUE` (if `Building [LOCAL] < 1` -> `build-local`)
     3. `status = 'backlog'` (if `Planning [LOCAL] < 1` -> `plan-local`)
4. **Dispatch `CLOUD` lane:**
   * Check `verify-cloud` (`running + queued < 3`) -> dispatch ready `verifying` cloud cards.
   * Check `build-cloud` (`running + queued < 3` and `Building [CLOUD] < 3`) -> dispatch ready `planned` (`plan_approved = TRUE`) cloud cards.
   * Check `plan-cloud` (`running + queued < 3` and `Planning [CLOUD] < 3`) -> dispatch top `backlog` cloud cards.
5. **Enqueue call:** `POST /api/v1/dags/{dagFileName}/enqueue` with explicit `queue`, `params`, and `labels` (`card_id=...`, `lane=...`, `stage=...`).

---

## 7. Evidence-First Read-Only `Review` & Local Verification

### 7.1 Artifact Layout per Attempt
Every `verify-*` run writes a read-only bundle under `$LIFEOS_CWD/WORK/<card_id>/evidence/<attempt_no>/` (`LOCAL`) or `$XDG_STATE_HOME/mypai/work/<card_id>/evidence/<attempt_no>/` (`CLOUD`):

1. **`goal-evidence.json` & `goal-evidence.md`**:

   * Original Principal goal + acceptance criteria from `plans/<plan_id>.json`.
   * Per-criterion verdict: `PASS | FAIL | UNVERIFIED` + 1-sentence concrete proof quote or gap.
   * Short risk/change summary.

2. **`test-evidence.json` & `test-evidence.md`**:

   * Exact test/lint/validation commands run, exit codes, passed/failed/skipped counts, runtime, and raw output logs.

3. **Source Diff (Optional / Collapsed Tab — Zero Custom Diff UI Code)**:

   * Generated directly from `omp`’s internal git:
     ```bash
     git diff "${BASE_COMMIT_SHA}..${BUILD_COMMIT_SHA}" > changes.patch
     ```
   * Rendered as a self-contained read-only HTML file using **`diff2html`** (`diff2html-cli -i stdin -F diff.html --style side < changes.patch`, MIT license), embeddable via read-only `<iframe>` in `mypai` `/ui` (or viewable in Dagu artifacts).
   * *(Optional future enhancement: on-demand `difit <head> <base>` button if interactive inline code commenting is ever desired.)*

### 7.2 Making `verify-local` Reliable on Local Models
Split `verify-local` into two steps so local model limitations do not compromise review quality:

1. **Deterministic Verification (No LLM):** Run tests, linters, schema checks, file/LifeOS diff generation, and `diff2html` generation. Capture exact exit codes and outputs.
2. **Fresh-Context Local LLM Audit:** Invoke a fresh local model session containing **only**: (a) the acceptance criteria checklist, (b) deterministic test results, and (c) the compact diff. Require strict JSON output per criterion (`PASS | FAIL | UNVERIFIED` + evidence quote). Anything marked `UNVERIFIED` is highlighted prominently in the read-only `Review` UI for quick Principal inspection.

---

## 8. Suggested Phased Implementation Order

1. **Phase 1 — Foundation (DB + Config + Guard API):**
   * Add Postgres migration for `board_cards`, `board_evidence_packs`, `board_events`.
   * Configure `~/.config/dagu/config.yaml` with the 6 queues (`intake-local`, `exec-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`).
   * Implement Gateway internal endpoints: `/internal/board/cards/{id}/authorize-stage` and `/internal/board/cards/{id}/stage-complete`.
2. **Phase 2 — Stage DAG Skeletons & Guardrails:**
   * Create stub DAGs (`intake-local`, `plan-local`, `build-local`, `verify-local`, `plan-cloud`, `build-cloud`, `verify-cloud`, `ship-serial`) with Step 1 `guard_ready` checks and artifact directory conventions.
   * Verify that manual out-of-order runs and `LOCAL -> CLOUD` cross-lane triggers fail fast at Step 1.
3. **Phase 3 — Controller JIT Dispatcher:**
   * Implement the reconciliation & dispatch loop in Principal Gateway with `FOR UPDATE SKIP LOCKED`, `exec-local` depth ≤ 1 priority (`verify > build > plan`), and cloud concurrency caps (`≤ 3`).
4. **Phase 4 — Evidence Pack & `diff2html`:**
   * Wire deterministic test capture, fresh-context verifier JSON output, and `git diff | diff2html` artifact generation into `verify-local` and `verify-cloud`.
5. **Phase 5 — Control Plane UI & Signal Actions:**
   * Add the unified Board tab in `mypai` `/ui` (6 active columns + always-visible `Parked` shelf, `LOCAL`/`CLOUD` badges, read-only Evidence drawer with Goal / Tests / collapsed Diff tabs).
   * Wire Signal / UI Principal actions (`Promote`, `OK Plan`, `Ship`, `Request Changes`, `Park`).
   * 