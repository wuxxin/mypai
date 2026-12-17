# Phase 9 Design Specification — Dagu v2.29.2, Unified Wrappers, Turn Telemetry & Principal Work Board

Locked via `/grill-me` against [todo.md](todo.md), [principal-work-board-plan-notes.md](principal-work-board-plan-notes.md), [phase8-design-spec.md](phase8-design-spec.md), and the live Phase 8 codebase (`540f7bc`).

---

## 1. Locked Architectural Decisions & Naming Normalization

### Entity IDs (`src/mypai/gateway/ids.py`)

Extend the Phase 8 RFC 9562 prefixed UUIDv7 scheme (trailing 4-hex random short handles, fail-closed 6-hex disambiguation on collision) uniformly across Phase 9 addressable entities, keeping `BIGSERIAL` strictly for append-only logs:

| Entity | Prefix | Full / Short Example | Table |
| :--- | :--- | :--- | :--- |
| **Turn Telemetry Call** | `CL-` | `CL-<uuidv7>` / `CL-4f9a` | `principal_turn_telemetry.call_id` |
| **Work Board Card** | `WK-` | `WK-<uuidv7>` / `WK-7c1e` | `board_cards.id` |
| **Evidence Pack** | `EP-` | `EP-<uuidv7>` / `EP-2b8d` | `board_evidence_packs.id` |
| **Plan Token** | `PL-` | `PL-<uuidv7>` / `PL-9a03` | `board_cards.plan_id` *(reuses retired `PL-` prefix)* |
| **Board Audit Event** | — | `BIGSERIAL` | `board_events.id` *(append-only log)* |

### Kernel-Isolated Dual Storage Root (Work Board Artifacts)

`/var/lib/mypai/work` (from early draft notes) is replaced with a **kernel-isolated dual root** aligned with our `sandbox-ctl` mount namespaces in [mypai.yml](../mypai.yml):

| Card Lane | Artifact & Worktree Root | Mounted Sandboxes | Isolation Guarantee |
| :--- | :--- | :--- | :--- |
| **`LOCAL`** | `$LIFEOS_CWD/WORK/<card_id>/` (`~/agent-private/lifeos/WORK/WK-.../`) | `mypai-gateway`, `mypai-dagu-local`, `mypai-dagu-cron`, `local-lifeos` | **Kernel-unmounted** in `mypai-dagu` (cloud), `headless-agy`, and `antigravity-gui` — cloud containers physically cannot read `LOCAL` plans, worktrees, or diffs. |
| **`CLOUD`** | `$XDG_STATE_HOME/mypai/work/<card_id>/` (`~/.local/state/mypai/work/WK-.../`) | All `mypai` sandboxes (`mypai-gateway`, `mypai-dagu*`, `headless-agy`, `local-lifeos`) | Mirrors Phase 8's `$XDG_STATE_HOME/mypai/attachments/` convention; zero host-root `/var/lib` permissions required. |

Per-card directory layout (identical under both roots):

```text
<work_root>/<card_id>/
  plans/<plan_id>.json
  worktree/                     # isolated git worktree (cleaned up on ship/done)
  evidence/<attempt_no>/
    goal-evidence.json
    goal-evidence.md
    test-evidence.json
    test-evidence.md
    changes.patch               # archived raw unified diff (also compatible with `difit -`)
    diff.html                   # offline self-contained Diff2HtmlUI bundle
```

- **Explicit `LOCAL -> CLOUD` downgrade (Principal-only confirmation):** Copies only the approved card spec/plan metadata cleanly to the cloud root (never symlinking into `~/agent-private/lifeos`).
- **`CLOUD -> LOCAL` escalation (allowed by Principal or agent):** Moves/promotes the card onto the local root and flips `runner` to `lifeos-local`.

### Engine-Neutral Provenance & Full `:21080` `X-Client-Id` Attribution (`M1`)

- **Workflow provenance normalization:** Update [bin/workflow-inform](../bin/workflow-inform) and [bin/workflow-approval](../bin/workflow-approval) from `dagu:*` to engine-neutral labels:
  - `MYPAI_CALLER_SOURCE="$$/workflow"`
  - `--source "workflow:${dag_name}"`
  - `MYPAI_SESSION_ID="workflow:${dag_name}:${dag_run_id}"`
  - `--idempotency-key "workflow:${dag_name}:${dag_run_id}:${step_name}"`
  - *(Keep `--callback-url "dagu://${dag_name}/${dag_run_id}/${step_name}"` unchanged because it dispatches to `DaguWorkflowTrigger.resolve_step`.)*
- **Uniform wrapper provenance flags:** Standardize `--source` and `--parent-call-id` (with env fallbacks `MYPAI_CALLER_SOURCE` and `MYPAI_PARENT_CALL_ID`) across `llm-call`, `local-media`, `omp-call`, `agy-call`, `claude-shim`, and `codex-shim`.
- **Eliminating `"unknown"` on `:21080` (`X-Client-Id` attribution):** `local-router.py` reads `X-Client-Id` (defaulting to `"unknown"` when omitted), and `omp`'s `resolveConfigValue()` natively resolves exact env-var names in `models.yml` headers (`$envExact`). Wire uniform client identity across all callers (zero `local-router.py` edits needed in Phase 9):

| Client ID | Callers & Mechanism |
| :--- | :--- |
| **`omp`** | Default `MYPAI_ROUTER_CLIENT_ID: omp` in [mypai.yml](../mypai.yml) `general.env`; [omp/agent/models.yml](../omp/agent/models.yml) sets `headers: { x-client-id: MYPAI_ROUTER_CLIENT_ID }` (replacing hardcoded `oh-my-pi`). |
| **`lifeos`** | `omp-call --local --lifeos`, `claude-shim`, and `codex-shim` export `MYPAI_ROUTER_CLIENT_ID=lifeos`. |
| **`dagu`** | `mypai-dagu*` / [workflows/dagu/base.yaml](../workflows/dagu/base.yaml) export `MYPAI_ROUTER_CLIENT_ID=dagu`; `llm-call --local` and `local-media` send `X-Client-Id` from `--client-id` or `$MYPAI_ROUTER_CLIENT_ID`. |
| **`mypai`** | [src/mypai/gateway/media.py](../src/mypai/gateway/media.py) (STT/TTS) and [src/mypai/gateway/chat_memory.py](../src/mypai/gateway/chat_memory.py) (embeddings) send `X-Client-Id: mypai`; [sessions.py](../src/mypai/gateway/sessions.py) (`principal-chat`) and [delegation.py](../src/mypai/gateway/delegation.py) (`peer-controller`) export `MYPAI_ROUTER_CLIENT_ID=mypai` to child processes. |
| **`pulse`** | [src/omp-lifeos-overlay/LIFEOS/PULSE/VoiceServer/voice.ts](../src/omp-lifeos-overlay/LIFEOS/PULSE/VoiceServer/voice.ts) sends `X-Client-Id: pulse` on `/v1/audio/speech`. |
| **Inherited (`local-tools-mcp`)** | [src/mypai/mcp/local_tools.py](../src/mypai/mcp/local_tools.py) (`LocalMediaClient`) reads `MYPAI_ROUTER_CLIENT_ID` (default `omp`) and sends `X-Client-Id` on all 4 endpoints (`transcriptions`, `speech`, `embeddings`, `images`). |
| **`omp` built-in STT fix** | Patch `packages/ai/src/transcription/openai-transcriptions.ts` in `submodules/aur-packages/oh-my-pi-git` (`headers: { ...model.headers, Authorization: ..., Accept: "application/json" }`) and rebuild/install so `omp` built-in STT forwards `x-client-id` instead of dropping `model.headers`. |
| **`zed`** | External editor config (`settings.json` provider header `x-client-id: zed`; optional User-Agent fallback when `local-router.py` moves into `mypai` in Phase 10 `M1`). |

---

## 2. `M1` — Dagu v2.29.2 Upgrade, Dedicated Cron Worker, Wrappers & Turn Telemetry

### A. Dagu `2.28.1` → `2.29.2` & 7-Queue Worker Split

- **Package upgrade (Coordinator-only):** Bump `submodules/aur-packages/dagu/PKGBUILD` from `2.28.1` to **`2.29.2`** (Go 1.27.5 security fixes), build, verify `dagu version`, and install.
- **Disable server-side Connections store:** Explicitly set `experimental_connections: false` in [workflows/dagu/config.yaml](../workflows/dagu/config.yaml) so secrets remain strictly in KeePassXC (`kpxc://` via `sandbox-ctl`) and all LLM/service calls route through our sandboxed wrappers.
- **Two-worker local split in [mypai.yml](../mypai.yml) (zero cron starvation + physical single-GPU mutex):**
  - **`mypai-dagu-local`** (`--worker.id local-lifeos`, `--worker.labels lane=local,lifeos=true,tier=exec`, `--worker.max-active-runs 1`, `mounts.private: [lifeos]`): Dedicated single-GPU mutex for `exec-local` and `intake-local`.
  - **`mypai-dagu-cron`** *(new service in `mypai-workflows.slice` & `mypai-workflows.target`)* (`--worker.id local-cron`, `--worker.labels lane=local,lifeos=true,tier=cron`, `--worker.max-active-runs 2`, `mounts.private: [lifeos]`): Handles 0-LLM housekeeping crons (`cron-local`) and deterministic 0-LLM `ship-serial` merges/LifeOS memory writes (has both `~/agent-shared` and `~/agent-private/lifeos` without ever blocking `exec-local` GPU runs).
  - Add `mypai-dagu-cron.service` to [src/mypai/desktop/system_ops.py](../src/mypai/desktop/system_ops.py) service allowlist and `UPGRADE_TARGET_PLAN["mypai"]`.
- **7-Queue Topology ([workflows/dagu/config.yaml](../workflows/dagu/config.yaml)):** Retire legacy `local` and `cloud` queues cleanly:

| Queue | `max_concurrency` | Worker / Coordinator | Assigned DAGs |
| :--- | :---: | :--- | :--- |
| `cron-local` | `2` | `mypai-dagu-cron` (`tier=cron`) | `lifeos-vigil-tick`, `lifeos-cost-aggregation`, `lifeos-proposal-gc`, `lifeos-state-log-pruning` |
| `intake-local` | `1` | `mypai-dagu-local` (`tier=exec`) | `intake-local` |
| `exec-local` | `1` | `mypai-dagu-local` (`tier=exec`) | `plan-local`, `build-local`, `verify-local`, `daily-digest`, `evening-review`, `weekly-review`, `monthly-review`, `lifeos-memory-consolidation`, `multimodal-ingest` |
| `plan-cloud` | `3` | `mypai-dagu` (coordinator) | `plan-cloud` |
| `build-cloud` | `3` | `mypai-dagu` (coordinator) | `build-cloud` |
| `verify-cloud` | `3` | `mypai-dagu` (coordinator) | `verify-cloud` |
| `ship-serial` | `1` | `mypai-dagu-cron` (`tier=cron`) | `ship-serial` |

- **Native structural adoption across existing DAGs:**
  - Retire and delete `workflows/dagu/dags/hybrid-coding.yaml` (superseded by Work Board stage DAGs; update tests/docs).
  - Add shared `defaults:` (retry/timeout hygiene) and `env:` (`MYPAI_ROUTER_CLIENT_ID: "dagu"`) in [workflows/dagu/base.yaml](../workflows/dagu/base.yaml).
  - Add `preconditions:` for input validation (`multimodal-ingest.yaml` and stage DAGs).
  - Add `handler_on.failure:` firing `workflow-inform --tier alert` on scheduled DAGs.
  - Replace **all** raw `http`/`jq` calls to `:21080` and `:22085` across all 10 remaining DAGs (`daily-digest`, `evening-review`, `weekly-review`, `monthly-review`, `multimodal-ingest`, etc.) with `llm-call`, `local-media`, and `workflow-inform --conversation-seed ...`.

### B. Unified CLI Wrapper Layer (`src/mypai/cli/` + Thin `bin/` Launchers)

All implementation logic lives under `src/mypai/cli/` with thin executable launchers in `bin/` (synced to `~/.local/bin` via `mypai.yml`):

1. **`bin/llm-call` (`src/mypai/cli/llm_call.py`):** Stateless single-turn LLM completion wrapper.
   - **Flags:** `--local | --cloud` (mutually exclusive, fail-closed), `--model <id>`, `--role <chat|fast|tiny>`, `--runner <agy|omp>` (for `--cloud`, default `agy`), `--system <text>`, `--system-file <path>`, `--prompt-file <path>` (or positional / stdin `-`), `--json-schema <path|json>`, `--image <path>` (repeatable), `--temperature <float>`, `--max-tokens <int>`, `--timeout <sec>`, `--source <str>`, `--parent-call-id <id>`, `--client-id <str>`, `--fallback <text>`, `--json` (structured envelope `{call_id, model, text, parsed?, usage, duration_ms}` instead of raw text).
   - **`--local` path:** Calls `:21080/v1/chat/completions` directly (fast, zero `omp` startup latency), passing `X-Client-Id` and `X-MyPAI-Call-Id`, native `response_format` JSON schema (`json_schema` / fallback validation), and base64 `image_url` blocks.
   - **`--cloud` path:** Delegates to `agy-call --workflow` (or `omp-call --cloud --workflow` when `--runner omp`), forwarding `--json-schema` and `--parent-call-id` so `llm-call` holds zero raw cloud API keys.
2. **`bin/local-media` (`src/mypai/cli/local_media.py`):** CLI counterpart to `local-tools-mcp`, directly importing and reusing `LocalMediaClient` + `extract_document` (`xberg`) from [src/mypai/mcp/local_tools.py](../src/mypai/mcp/local_tools.py) (zero duplicated HTTP/xberg logic).
   - **Subcommands:** `transcribe <audio> [--model] [--language] [--json]`, `speak <text|-f file|-> [-o <out>] [--voice] [--model] [--format mp3|opus|wav]`, `embed <text|-f file|-> [--model] [--json]`, `image <prompt> [-o <out>] [--model] [--size] [--json]`, `extract <file> [--format markdown|plain|html|djot] [--ocr-lang] [--max-chars] [--json]`, `models [--json]`.
   - Common flags: `--router-url`, `--client-id`, `--source`, `--parent-call-id`, `--timeout`.
   - Upgrades `multimodal-ingest.yaml` to use `local-media extract` for PDFs/Office/HTML/OCR (replacing `head -c 65536`), `local-media transcribe`, `llm-call --local`, `local-media speak`, and `workflow-inform`.
3. **`bin/codex-shim` (`src/mypai/cli/codex_shim.py` + `src/mypai/cli/shim_common.py`):**
   - Installed to `~/.local/bin/codex` in both sandbox `install` and `host_install` hooks of [mypai.yml](../mypai.yml).
   - Synthetic `~/.codex/auth.json` (`{"auth_mode":"chatgpt","tokens":{"access_token":"local-router"}}`, mode `0600`): always written inside the sandbox `install` hook (strictly fail-local); seeded in `host_install` only when absent.
   - Extracts shared `omp -p` invocation, effort mapping, image attachment staging, and JSONL parsing helpers into `src/mypai/cli/shim_common.py` shared with [claude_shim.py](../src/mypai/cli/claude_shim.py).
   - Implements the exact LifeOS `Inference.ts:796-850` `codex exec` CLI surface: `codex exec --model <m> [-c model_reasoning_effort=<e>] --sandbox read-only --skip-git-repo-check --ephemeral --cd <cwd> -o <finalFile> [-i <img>...] -` (stdin prompt), backed by isolated fail-local `omp -p` (`--no-session --no-skills --no-rules --no-title --no-judge --no-spotlight --only-mcp=local-tools --no-extensions --no-context-files --profile=isolated --mode=json`), forcing local `$LIFEOS_TOOLS_MODEL_NAME` (mapping `CROSS_VENDOR.openai*` / cloud prefixes onto local), exporting `MYPAI_ROUTER_CLIENT_ID=lifeos`, writing final assistant output to `-o <finalFile>`, and emitting turn telemetry.

### C. Ephemeral One-Off Turn Telemetry (`009_phase9_turn_telemetry.sql`)

- **Zero `local-router.py` modifications in Phase 9:** Wrappers push telemetry directly to Gateway; Gateway pulls aggregate router stats from existing `GET :21080/v1/usage` (Phase 10 `M1` adds passive SSE `/v1/events` when `local-router.py` migrates into `mypai`).
- **Shared fail-open emitter (`src/mypai/cli/telemetry.py`):**
  - Mints `call_id` (`CL-<uuidv7>`), reads `parent_call_id` from `--parent-call-id` or `$MYPAI_PARENT_CALL_ID`, and exports `MYPAI_PARENT_CALL_ID=<call_id>` to child subprocesses so nested calls link automatically into a call tree.
  - Uses **async non-blocking `start` (`status="running"`) + `finish` (`status="done"|"error"`) UPSERTs** on `call_id` via daemon background thread (`<=1s` timeout, all network/auth errors swallowed — never delays or fails the caller).
- **Database Migration (`src/mypai/gateway/migrations/009_phase9_turn_telemetry.sql`):**
  - Table `principal_turn_telemetry`:
    - `call_id TEXT PRIMARY KEY` (`CL-<uuidv7>`)
    - `parent_call_id TEXT` (nullable; indexed for call-tree assembly)
    - `source TEXT NOT NULL`, `caller_type TEXT`, `client_id TEXT`
    - `lane TEXT CHECK (lane IN ('local', 'cloud'))`, `runner TEXT` (`llm-call | omp-call | agy-call | claude-shim | codex-shim | local-media`)
    - `model TEXT`, `session_id TEXT`
    - `status TEXT NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'done', 'error', 'cancelled'))`
    - `input_tokens INT`, `cached_input_tokens INT`, `output_tokens INT`, `duration_ms INT`
    - `error_summary TEXT`, `metadata JSONB NOT NULL DEFAULT '{}'::jsonb`
    - `started_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `finished_at TIMESTAMPTZ`
    - `expires_at TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '7 days')`
  - Indexes: `idx_turn_telemetry_started ON (started_at DESC)`, `idx_turn_telemetry_parent ON (parent_call_id) WHERE parent_call_id IS NOT NULL`, `idx_turn_telemetry_expires ON (expires_at)`.
  - `LifecycleEngine` runs an hourly TTL prune deleting expired rows (`expires_at <= now()`).
- **Gateway Endpoints (`src/mypai/gateway/routes/telemetry.py`):**
  - `POST /v1/telemetry/turns`: Bearer-authenticated UPSERT on `call_id` (merges `running` → `done`/`error`), publishes lightweight `"telemetry"` SSE event on `UiEventBus`.
  - `GET /v1/telemetry/turns`: Query params `?limit=50&source=&parent_call_id=&since=`; also included as `oneoffs` (last 50) in `/v1/overview`.

### D. `:22085/ui` Shell Polish, Shortcomings Audit & `Sessions` Call-Tree View

Live Phase 8 UI shortcomings identified and fixed in `M1` (with `Work Board` tab slot added in `M3`):

1. **Duplicate-inform display bug in old `Activity` tab:** `panel-activity` stacked `Informs Feed` (`principal_informs`, rendering all 50 recent informs including already-read ones) directly above `Routing & Notification Feed` (`principal_gateway_events`, which logs every `inform_created` event a second time).
   - **Fix:** Rename `Activity` → **`News`** (default landing tab, ordered first). Add `Unread | All` filter pills + `Mark All Read` button to the `Informs` card, and move raw `Routing & Audit Events` into a collapsed-by-default `<details>` drawer (with search inside) so informs never visibly appear twice.
2. **Header chrome clutter (`Off (SSE)` + `↻ Refresh`):** Remove `#autopoll-select`, `#refresh-btn`, and dead `autoPollTimer` JS (SSE keeps the UI live; `Ctrl+R` handles hard reloads). Compact right-side controls to: `Last seen: 18m ago` · `<theme icon ☀/🌙/◐ + Light/Dark/System select>` · `Sign Out`.
3. **Tab order & `Chat` turn counter:**
   - Canonical tab order: **`News`** (default) → **`Work Board`** *(added in `M3`)* → **`Approvals & Questions`** → **`Sessions`** → **`Chat [N]`** (moved after `Sessions`, displaying current chat turn count/number in its tab badge from `/v1/overview`) → **`Processes`** → **`Inference`**.
4. **`Sessions` tab `oneoffs` + switchable Call-Tree view (`ui_assets/js/sessions.js`):**
   - Add filter pills **`All | RPC | One-Offs`** and view toggle **`Flat | Call Tree`** (`parent_call_id` parent→child grouping with expandable spans showing `call_id` handle, `runner`, `source`, `model`, tokens, elapsed/duration, and `status` badge).

---

## 3. `M2` — Principal Work Board SoT, 8 Stage DAGs & JIT Dispatcher

### A. Database Migration (`src/mypai/gateway/migrations/010_phase9_work_board.sql`)

1. **`board_cards`:**
   - `id TEXT PRIMARY KEY` (`WK-<uuidv7>`)
   - `idempotency_key TEXT UNIQUE`
   - `title TEXT NOT NULL`, `description TEXT NOT NULL`
   - `source TEXT NOT NULL CHECK (source IN ('lifeos', 'principal'))`
   - `lane TEXT NOT NULL DEFAULT 'LOCAL' CHECK (lane IN ('LOCAL', 'CLOUD'))`
   - `runner TEXT NOT NULL DEFAULT 'lifeos-local'`
   - `status TEXT NOT NULL DEFAULT 'ideas' CHECK (status IN ('ideas', 'backlog', 'planning', 'planned', 'building', 'verifying', 'review', 'approved_to_ship', 'shipping', 'done', 'parked'))`
   - `park_reason TEXT CHECK (park_reason IS NULL OR park_reason IN ('someday', 'blocked', 'paused-in-review'))`
   - `resume_status TEXT CHECK (resume_status IS NULL OR resume_status IN ('ideas', 'backlog', 'planned', 'review'))`
   - `priority INT NOT NULL DEFAULT 100`
   - `risk_level TEXT NOT NULL DEFAULT 'low' CHECK (risk_level IN ('low', 'high'))`
   - `repo_path TEXT` (optional target git repo for coding cards)
   - Stage handoff tokens: `plan_id TEXT` (`PL-<uuidv7>`), `plan_approved BOOLEAN NOT NULL DEFAULT FALSE`, `worktree_path TEXT`, `branch_name TEXT`, `base_commit_sha TEXT`, `build_commit_sha TEXT`, `latest_evidence_id TEXT` (`EP-<uuidv7>`), `approval_id TEXT` (`AP-<uuidv7>`)
   - Active execution tracking: `active_dagu_run_id TEXT`, `active_dagu_dag TEXT`, `attempt_count INT NOT NULL DEFAULT 0`, `last_error TEXT`
   - `metadata JSONB NOT NULL DEFAULT '{}'::jsonb`
   - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`, `updated_at TIMESTAMPTZ NOT NULL DEFAULT now()`
   - Constraints:
     - `CONSTRAINT chk_lane CHECK (lane IN ('LOCAL', 'CLOUD'))`
     - `CONSTRAINT chk_runner_lane CHECK ((lane = 'LOCAL' AND runner = 'lifeos-local') OR (lane = 'CLOUD' AND runner IN ('omp-cloud', 'agy')))`
   - Indexes: `idx_board_cards_dispatch ON (status, lane, priority DESC, created_at ASC) WHERE active_dagu_run_id IS NULL`, `idx_board_cards_active ON (active_dagu_run_id) WHERE active_dagu_run_id IS NOT NULL`.

2. **`board_evidence_packs`:**
   - `id TEXT PRIMARY KEY` (`EP-<uuidv7>`)
   - `card_id TEXT NOT NULL REFERENCES board_cards(id) ON DELETE CASCADE`
   - `attempt_no INT NOT NULL`, `dagu_run_id TEXT NOT NULL`, `plan_id TEXT NOT NULL`, `build_commit_sha TEXT`
   - `goal_status TEXT NOT NULL CHECK (goal_status IN ('pass', 'partial', 'fail'))`
   - `test_status TEXT NOT NULL CHECK (test_status IN ('pass', 'fail', 'none'))`
   - `artifact_dir TEXT NOT NULL`
   - `summary_json JSONB NOT NULL`, `ui_surface JSONB`
   - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
   - Index: `idx_board_evidence_card ON (card_id, attempt_no DESC)`.

3. **`board_events`:**
   - `id BIGSERIAL PRIMARY KEY`
   - `card_id TEXT NOT NULL REFERENCES board_cards(id) ON DELETE CASCADE`
   - `actor TEXT NOT NULL`, `event_type TEXT NOT NULL`, `payload JSONB NOT NULL DEFAULT '{}'::jsonb`
   - `created_at TIMESTAMPTZ NOT NULL DEFAULT now()`
   - Index: `idx_board_events_card ON (card_id, id DESC)`.

### B. Gateway Board API & Internal Guard Auth (`src/mypai/gateway/routes/board.py`)

- **Internal Guard Routes (Bearer `$PRINCIPAL_GATEWAY_TOKEN` + Transactional Postgres Proof-of-Dispatch):**
  - `POST /internal/board/cards/{id}/authorize-stage`: Payload `{stage, lane, dagu_run_id, token?}`. Verifies inside Postgres that the card exists, `card.lane == lane` (hard `403` on cross-lane), `card.active_dagu_run_id == dagu_run_id`, `card.status` matches expected active stage (`planning|building|verifying|shipping|ideas`), and mandatory stage token (`plan_id`, `build_commit_sha`, `approval_id`) matches the row. Returns `{ok: true, card, work_root}` in `<50ms` or fails closed (`403`/`409`).
  - `POST /internal/board/cards/{id}/stage-complete`: Payload `{stage, lane, dagu_run_id, outcome: "ok"|"fail", artifacts?, error?}`. Verifies `active_dagu_run_id` + `lane`, atomically advances card status (`planning -> planned`, `building -> verifying`, `verifying -> review`, `shipping -> done`), clears `active_dagu_run_id`, records `board_evidence_packs` (on `verify`) and `board_events`, publishes `"board"` SSE event, fires interactive Signal/Desktop `inform` when entering `Needs Plan OK` or `Review`, and immediately wakes `BoardDispatcher`.
- **Public Board Routes (`/v1/board/*` Bearer-auth; mirrored via `/ui/board/*` cookie + CSRF):**
  - `GET /v1/board/cards` (`?status=&lane=&limit=`), `POST /v1/board/cards` (creates `ideas` or `backlog`, supports `idempotency_key`), `GET/PATCH/DELETE /v1/board/cards/{id}` (accepts full `WK-<uuidv7>` or 4-hex short handle `WK-xxxx`).
  - `POST /v1/board/cards/{id}/promote` (`ideas -> backlog`, optional `lane` confirmation & `priority`).
  - `POST /v1/board/cards/{id}/approve-plan` (sets `plan_approved=TRUE`, wakes dispatcher).
  - `POST /v1/board/cards/{id}/ship` (mints `AP-<uuidv7>` `approval_id`, transitions `review -> approved_to_ship`, wakes `ship-serial`).
  - `POST /v1/board/cards/{id}/request-changes` (appends feedback event, transitions `review -> planned` with `plan_approved=TRUE` reusing existing worktree/branch).
  - `POST /v1/board/cards/{id}/replan` (clears `plan_approved`, transitions `review|planned -> backlog`).
  - `POST /v1/board/cards/{id}/park` (`reason: someday|blocked|paused-in-review`, stores `resume_status`, immediately frees WIP slot).
  - `POST /v1/board/cards/{id}/resume` (restores `resume_status` or `backlog`).
  - `POST /v1/board/cards/{id}/lane` (`{lane, runner?, confirm_downgrade: true}` — agents may only escalate `CLOUD -> LOCAL`; `LOCAL -> CLOUD` requires explicit `actor="principal"` via UI/Signal + `confirm_downgrade=true`).
  - `POST /v1/board/reorder` (`{ordered_ids: [...]}` re-assigning `priority` in `backlog`).
  - `GET /v1/board/cards/{id}/evidence` (list Evidence Packs for card).

### C. 8 Stage DAGs, `bin/board-stage` Helper & JIT Dispatcher

- **`bin/board-stage` (`src/mypai/cli/board_stage.py`):** Uniform typed CLI used by all 8 stage DAGs (zero raw `curl` glue in YAML):
  - `board-stage authorize --card-id "$CARD_ID" --stage <stage> --lane <LOCAL|CLOUD> --run-id "$DAG_RUN_ID" [--token "$TOKEN"]` (Step 1 `guard_ready`, fails `<100ms` on any mismatch + prints resolved kernel-isolated `work_root`).
  - `board-stage complete --card-id "$CARD_ID" --stage <stage> --lane <LOCAL|CLOUD> --run-id "$DAG_RUN_ID" --outcome <ok|fail> [--payload-file ...]`
  - `board-stage verify-deterministic ...` (Step 1 deterministic test/lint + `git diff` → `changes.patch` + `render-diff-html` → `diff.html`).
  - `board-stage verify-audit ...` (Step 2 fresh-context verifier via `llm-call --local|--cloud --json-schema` → `goal-evidence.{json,md}`).
- **8 Stage DAGs (`workflows/dagu/dags/`):**
  - `intake-local.yaml` (`queue: intake-local`, `worker_selector: {lane: local, lifeos: "true", tier: exec}`): Classifies raw idea with `llm-call --local --json-schema` into `{title, lane, priority, risk_level, summary}`.
  - `plan-local.yaml` / `plan-cloud.yaml` (`CARD_ID`): Emits `plans/<PL-uuidv7>.json` (`goal`, `acceptance_criteria[]`, `test_commands[]`, `risk_level`, `files_to_touch[]`). Low-risk auto-sets `plan_approved=TRUE`; high-risk pauses at `planned` (`plan_approved=FALSE`, `Needs Plan OK`).
  - `build-local.yaml` / `build-cloud.yaml` (`CARD_ID`, `PLAN_ID`): Runs `omp-call --local --lifeos --workflow` (`LOCAL`) or `agy-call --workflow` / `omp-call --cloud --workflow` (`CLOUD`) inside isolated git worktree (`worktree/`), commits changes, reports `BUILD_COMMIT_SHA`.
  - `verify-local.yaml` / `verify-cloud.yaml` (`CARD_ID`, `PLAN_ID`, `BUILD_COMMIT_SHA`): Two-step deterministic + fresh-context verifier writing `evidence/<attempt_no>/` and building `UiSurface` via `build_evidence_pack_surface()`.
  - `ship-serial.yaml` (`queue: ship-serial`, `worker_selector: {lane: local, lifeos: "true", tier: cron}`, `CARD_ID`, `BUILD_COMMIT_SHA`, `APPROVAL_ID`): 0-LLM deterministic merge/apply, worktree cleanup, and optional LifeOS memory note for `LOCAL` cards.
- **JIT Dispatcher (`src/mypai/gateway/board_dispatcher.py`):**
  - Background asyncio task started in Gateway `lifespan`, woken immediately by `asyncio.Event` on card mutations/`stage-complete` + `10s` fallback reconciliation tick.
  - **Crash reconciliation:** Checks Dagu `GET /api/v1/dag-runs/{name}/{run_id}` for every card with `active_dagu_run_id IS NOT NULL`; if terminal-failed/aborted/missing, clears `active_dagu_run_id`, records `failed` event, increments `attempt_count`, and marks card cleanly retryable/parked-blocked.
  - **WIP & Queue Dispatch (`FOR UPDATE SKIP LOCKED`):**
    1. `ship-serial` (`running + queued == 0`) → next `approved_to_ship` card.
    2. `LOCAL` lane (`exec-local`: `running == 0 && queued == 0`, strict priority `verify-local > build-local (Building LOCAL < 1) > plan-local (Planning LOCAL < 1)`). Hard refusal if any candidate has `lane != 'LOCAL'`.
    3. `CLOUD` lane (`verify-cloud < 3`, `build-cloud < 3` & `Building CLOUD < 3`, `plan-cloud < 3` & `Planning CLOUD < 3`). Hard refusal if any candidate has `lane != 'CLOUD'`.
  - Enqueues via `DaguWorkflowTrigger` (`POST /api/v1/dags/{name}/enqueue`) with explicit `queue`, `params`, and `labels` (`card_id=...`, `lane=...`, `stage=...`).

---

## 4. `M3` — Evidence Packs (`Diff2HtmlUI`), Work Board UI, Signal Triage & Nightly Harvesting

### A. Interactive `Diff2HtmlUI` Renderer (`tools/diff-renderer/` + `bin/render-diff-html`)

- **Pinned local Bun tool (`tools/diff-renderer/`):** `package.json` + `bun.lock` pinning `diff2html` and `highlight.js`, installed to `$HOME/.local/share/mypai/diff-renderer` by [mypai.yml](../mypai.yml) `install` hook (zero global npm pollution, 100% offline).
- **`bin/render-diff-html`:** Reads unified `changes.patch` (stdin or file) and writes a single self-contained `diff.html` with inlined `diff2html.min.css`, `diff2html-ui` bundle, `highlight.js` dark/light styles, file list, word-level inline diffs, collapsible **Viewed** checkboxes, and a live **Side-by-Side ↔ Unified** toggle.
- **Safe Serving (`GET /ui/board/cards/{id}/evidence/{pack_id}/diff.html`):**
  - Cookie-authenticated, path-traversal-guarded against `board_evidence_packs.artifact_dir`.
  - Response headers: `Content-Type: text/html; charset=utf-8`, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox allow-scripts; default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; img-src data:;`.
  - Embedded in `:22085/ui` via collapsed **`<iframe sandbox="allow-scripts">`** (**explicitly omitting `allow-same-origin`** so the iframe executes in an opaque `null` origin and cannot access Gateway cookies, CSRF tokens, or parent DOM).

### B. `:22085/ui` `Work Board` Tab (`ui_assets/js/board.js`)

- Positioned second in the tablist (`News` → **`Work Board`** → `Approvals & Questions` → `Sessions` → `Chat [N]` → `Processes` → `Inference`).
- **Layout:** 6 active columns (`Ideas | Backlog | Planning | Building | Review | Done`) with live WIP indicators (`CLOUD n/3`, `LOCAL n/1`) + persistent bottom **`Parked`** shelf (`someday | blocked | paused-in-review`), `LOCAL` / `CLOUD` trust badges, `WK-xxxx` short handles, and `+ New Card` modal.
- **Card Detail & Evidence Drawer:**
  - Header rendered with canonical `UiSurface` (`build_evidence_pack_surface()` via `a2ui.js`) showing Goal Verdict, Test Verdict, Attempt #, Commit SHA, and badges.
  - Sub-tabs: **Goal Evidence** (per-criterion `PASS | FAIL | UNVERIFIED` table, highlighting `UNVERIFIED` prominently), **Test Evidence** (exact commands, exit codes, counts, expandable raw output), and **Source Diff** (collapsed by default; lazy-loads the sandboxed `diff.html` `<iframe>` on click).
  - Principal actions: `Promote` (+ lane picker), `OK Plan`, `Ship`, `Request Changes` (feedback textarea), `Re-plan`, `Park` (+ reason), `Resume`, `Change Lane` (confirmation dialog on `LOCAL -> CLOUD`).

### C. Signal Interactive Triage & `/board` Commands

- **High-signal notifications only (zero mid-day spam):**
  - **`Needs Plan OK`** (`status="planned" AND plan_approved=FALSE`) and **`Review`** (`status="review"`): Fire an immediate interactive `inform` (`interaction_mode="confirm"` with `UiSurface` Evidence Pack header card + Pillow preview PNG on Signal):
    - `Needs Plan OK`: 👍 executes `approve-plan`; 👎 parks card (`paused-in-review`).
    - `Review`: 👍 executes `ship`; 👎 parks card for feedback (or reply with `/board changes WK-xxxx <note>`).
  - **LifeOS `Ideas` (`source="lifeos"`, `lane="LOCAL"`):** Batched into the morning `daily-digest` inform (no individual mid-day pings) unless explicitly flagged `priority >= 200` (`high`), in which case a single interactive 👍 Promote (`ideas -> backlog`, keeping `LOCAL`) / 👎 Dismiss `inform` is sent.
- **Signal Slash Commands (`src/mypai/gateway/inbound_commands.py`):**
  - `/board` — compact status summary grouped by column (`Needs Plan OK`, `Review`, active WIP, `Ideas` count).
  - `/board promote <id> [local|cloud]`
  - `/board ok <id>`
  - `/board ship <id>`
  - `/board changes <id> <feedback...>`
  - `/board park <id> [someday|blocked|paused-in-review]`

### D. Nightly `lifeos-memory-consolidation` Signal Harvesting

- Extend [workflows/dagu/dags/lifeos-memory-consolidation.yaml](../workflows/dagu/dags/lifeos-memory-consolidation.yaml) (running on `mypai-dagu-local`, `queue: exec-local`, which mounts `private: [lifeos]` and holds `PRINCIPAL_GATEWAY_TOKEN`) by inserting a step **`harvest_gateway_signals`** before `synthesize_learning_patterns`:
  - Invokes `bin/lifeos-signal-harvest` (`src/mypai/cli/signal_harvest.py`).
  - Queries bounded non-ephemeral Gateway history from `:22085` (last 24h `principal_gateway_events` + `board_cards?status=done&since=...`, explicitly excluding ephemeral `principal_turn_telemetry` noise).
  - Writes a compact local Markdown digest to `~/agent-private/lifeos/MEMORY/HARVEST/YYYY-MM-DD.md` so `LearningPatternSynthesis.ts` incorporates cross-harness lessons automatically.
  - Runs `llm-call --local --json-schema` over the digest to propose at most **3** deduplicated candidate `Ideas` cards (`source="lifeos"`, `lane="LOCAL"`, `idempotency_key="harvest:<YYYY-MM-DD>:<slug>"`) via `POST /v1/board/cards`.
  - Zero extra live daemon; preserves the strict cloud/LifeOS privacy boundary (runs 100% locally on `mypai-dagu-local`).

---

## 5. File Boundaries & 2-Wave `/swarm` Execution Plan

```mermaid
flowchart LR
    P1["Wave 1 Prep (Coordinator):<br/>009 SQL + ids(CL-) + dagu 2.29.2<br/>+ oh-my-pi STT patch"] --> W1["Wave 1 (M1 parallel):<br/>1A Wrappers+X-Client-Id | 1B Telemetry+DAGs<br/>1C WebUI Polish+Call-Tree"]
    W1 --> C1["M1 Live Checkpoint:<br/>Merge + make all/docs + /v1/system/upgrade<br/>+ Review.ts & DAG verify"]
    C1 --> P2["Wave 2 Prep (Coordinator):<br/>010 SQL + ids(WK/EP/PL) + board_schemas<br/>+ gateway.yml + tools/diff-renderer"]
    P2 --> W2["Wave 2 (M2+M3 parallel):<br/>2A Board Engine+Dispatcher<br/>2B 8 Stage DAGs+Evidence+Harvest<br/>2C Work Board UI+Signal Triage"]
    W2 --> Gate["Closing Gate (Coordinator):<br/>Merge + /v1/system/upgrade + LOCAL/CLOUD E2E<br/>+ Phases 0->9 + history/todo"]
```

| Stage / Worker | Owned Disjoint Files | Model / Mode |
| :--- | :--- | :--- |
| **Wave 1 Prep (Coordinator)** | `submodules/aur-packages/dagu/PKGBUILD` (`2.29.2` build & install), `submodules/aur-packages/oh-my-pi-git` (`openai-transcriptions.ts` `model.headers` patch, build & install), `src/mypai/gateway/migrations/009_phase9_turn_telemetry.sql`, `src/mypai/gateway/ids.py` (`CL-`), `src/mypai/gateway/db.py` (telemetry queries) | **Neon High** (Coordinator) |
| **Wave 1A (`M1` Wrappers & `X-Client-Id`)** | `src/mypai/cli/{telemetry.py,shim_common.py,llm_call.py,codex_shim.py,local_media.py,claude_shim.py,omp_call.py,agy_call.py,common.py}`, `bin/{llm-call,codex-shim,local-media,workflow-inform,workflow-approval}`, `omp/agent/models.yml`, `src/mypai/mcp/local_tools.py`, `src/mypai/gateway/{media.py,chat_memory.py,sessions.py,delegation.py}`, `src/omp-lifeos-overlay/LIFEOS/PULSE/VoiceServer/voice.ts`, unit tests (`tests/unit/test_llm_call.py`, `test_codex_shim.py`, `test_local_media.py`, `test_claude_shim.py`, `test_omp_agy_call.py`) | **Neon High** |
| **Wave 1B (`M1` Telemetry API + Dagu Config/DAGs)** | `src/mypai/gateway/{telemetry.py,routes/telemetry.py,overview.py,lifecycle.py,api.py,routes/__init__.py}`, `workflows/dagu/{config.yaml,base.yaml,dags/*.yaml}` (refactor 10 DAGs, delete `hybrid-coding.yaml`), `mypai.yml` (`mypai-dagu-cron`, `codex` + synthetic `~/.codex/auth.json`, `llm-call`, `local-media`, `MYPAI_ROUTER_CLIENT_ID`), `src/mypai/desktop/system_ops.py`, unit tests (`tests/unit/test_gateway_telemetry.py`, `test_dagu_gateway.py`, `test_desktop_bridge.py`) | **Hydrogen High** |
| **Wave 1C (`M1` WebUI Polish & Call-Tree)** | `src/mypai/gateway/ui_assets/{index.html,styles.css,js/{app.js,activity.js,sessions.js,chat.js}}`, UI tests (`tests/unit/test_gateway_ui.py`) | **Hydrogen High** |
| **M1 Checkpoint (Coordinator)** | Merge 1A–1C, `make all && make docs`, `POST /v1/system/upgrade` (`target="mypai"`), verify Dagu `2.29.2` + `mypai-dagu-cron` + `/dagu/` proxy + `workflow-mcp`, verify `bun ~/.claude/LIFEOS/REVIEW/Review.ts weekly --dry-run` + manual `weekly-review` + `multimodal-ingest` + `:22085/ui` `News`/`Sessions` one-offs & `:21080` `X-Client-Id` attribution | **Neon High** (Coordinator) |
| **Wave 2 Prep (Coordinator)** | `src/mypai/gateway/migrations/010_phase9_work_board.sql`, `src/mypai/gateway/ids.py` (`WK-`, `EP-`, `PL-`), `src/mypai/gateway/board_schemas.py`, `src/mypai/gateway/config.py`, `config/gateway.yml` (`board:` section), `tools/diff-renderer/{package.json,bun.lock,render.ts}`, `bin/render-diff-html`, `src/mypai/gateway/db.py` (board queries) | **Neon High** (Coordinator) |
| **Wave 2A (`M2` Board Engine & JIT Dispatcher)** | `src/mypai/gateway/{board.py,board_dispatcher.py,workflow.py,routes/board.py,inbound_commands.py,api.py,app.py,context.py,routes/__init__.py}`, unit & integration fail-fast tests (`tests/unit/test_board.py`, `test_board_dispatcher.py`, `test_board_guardrails.py`) | **Neon High** |
| **Wave 2B (`M2`+`M3` Stage DAGs, Evidence & Harvest)** | `workflows/dagu/dags/{intake-local,plan-local,build-local,verify-local,plan-cloud,build-cloud,verify-cloud,ship-serial,lifeos-memory-consolidation}.yaml`, `src/mypai/cli/{board_stage.py,signal_harvest.py}`, `bin/{board-stage,lifeos-signal-harvest}`, `mypai.yml` (install hooks for `diff-renderer`, `render-diff-html`, `board-stage`, `lifeos-signal-harvest`), unit tests (`tests/unit/test_board_stage.py`, `test_signal_harvest.py`) | **Neon High** |
| **Wave 2C (`M3` Work Board WebUI & Signal Triage)** | `src/mypai/gateway/ui_assets/{index.html,styles.css,js/{board.js,app.js}}`, `src/mypai/gateway/routes/ui.py` (`/ui/board/...` diff iframe CSP endpoint + board UI actions), `src/mypai/gateway/overview.py` (board summary counts), `src/mypai/gateway/ui_surface.py` (board Evidence Pack helpers), UI/route tests (`tests/unit/test_board_ui.py`) | **Hydrogen High** |
| **Closing Gate (Coordinator)** | Merge 2A–2C, `make all && make docs`, `POST /v1/system/upgrade` (`target="mypai"`), live E2E walkthrough of 1 `LOCAL` card + 1 `CLOUD` card (`Ideas -> Backlog -> Plan -> Build -> Verify Evidence Pack -> Review -> Ship -> Done`), verify batched LifeOS idea triage + nightly `lifeos-signal-harvest`, run full `Phases 0 -> 9` regression gate, update docs (`services.md`, `execution-tiers.md`, `principal-gateway.md`, `gateway-reference.md`, `host-topology.md`, `history.md`, `todo.md`), and commit | **Neon High** (Coordinator) |

---

## 6. Legacy & Dead-Code Purge Checklist (Clean-Break Policy)

**Principal directive — zero legacy retention:** Remove superseded code, queues, DAGs, wrappers, config keys, UI controls, and compatibility aliases immediately as soon as the replacement lands. Do not keep fallback shims, dual paths, or backwards-compat branches.

- **`M1` purge (remove immediately upon landing replacements):**
  - Delete `workflows/dagu/dags/hybrid-coding.yaml` and remove legacy `local` / `cloud` queue entries from [workflows/dagu/config.yaml](../workflows/dagu/config.yaml) (and any `hybrid-coding` references/tests/docs).
  - Remove all raw `http`/`jq` calls to `:21080` and `:22085` across all remaining DAGs (`daily-digest`, `evening-review`, `weekly-review`, `monthly-review`, `multimodal-ingest`).
  - Remove hardcoded `x-client-id: oh-my-pi` in [omp/agent/models.yml](../omp/agent/models.yml) in favor of `MYPAI_ROUTER_CLIENT_ID`.
  - Remove `dagu:` provenance literals in `bin/workflow-inform` and `bin/workflow-approval` (normalize cleanly to `workflow:` with no dual-accept aliases; keep `dagu://` callback URLs).
  - Remove `#autopoll-select`, `#refresh-btn`, old `#tab-activity` / `panel-activity` identifiers, and dead `autoPollTimer` polling logic from `src/mypai/gateway/ui_assets/{index.html,js/app.js}`.
- **`M2`/`M3` purge (remove immediately upon landing replacements):**
  - Remove any leftover `/var/lib/mypai/work` path references and stale draft schemas in docs/notes once dual kernel-isolated roots are live.
  - Ensure `mypai.yml` `uninstall` / `host_uninstall` hooks cleanly remove all new binaries (`codex`, `llm-call`, `local-media`, `render-diff-html`, `board-stage`, `lifeos-signal-harvest`) and `~/.local/share/mypai/diff-renderer` (and prune any retired entries from prior phases).

---

## 7. Model & Session Cadence Reminder

1. **Right now (after locking this spec):** Open a **fresh session on Neon High** (never start `/swarm` on `Orchestrator`) and paste the Phase 9 `/swarm` Coordinator prompt.
2. **During Waves 1 & 2:** Keep the Coordinator on **Neon High**, explicitly pin core backend/DAG/wrapper workers (`1A`, `2A`, `2B`) to **Neon High** and UI/telemetry-config workers (`1B`, `1C`, `2C`) to **Hydrogen High**.
3. **Host builds & live upgrades:** Keep `aur-packages` builds (`dagu 2.29.2`, `oh-my-pi-git`), branch merges, `make all && make docs`, and `POST /v1/system/upgrade` strictly **Coordinator-only**.
