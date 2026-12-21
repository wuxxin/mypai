# Phase 12 Design Spec — Principal Attention Contract, Hybrid Work-Board & Local PIM Signals

> **Status:** Complete & Archived (2026-12-21, Tier 2 `security-arch-auditor` `PASS` + cumulative `Phases 0 → 12` live gate green) · **Execution Profile:** High-Throughput Swarm (`M0` single-threaded foundation + 6 disjoint parallel `workspace: "share"` tracks + Tier 2 `security-arch-auditor` gate before live cutover) · **API Freeze Target:** Pre-Phase 13 Svelte 5 WebUI.

---

## 1. Objective & Architectural Principles

Phase 12 locks MyPAI's principal-facing APIs, local-only PIM grounding, and hybrid Work-Board orchestration before Phase 13 builds the clean-slate Svelte 5 WebUI on top of them:

- **Decoupled attention, zero state churn:** Presence governs *where/whether to interrupt*, never mutating item lifecycle state. Open asks, approvals, and board gates stay in one unified **Attention Queue** (`status = 'pending'`) until resolved or expired — completely purging `parked`/`unparked` churn and presence-driven auto-flush noise.
- **Privacy-by-confinement across hybrid workflows:** `~/agent-private/lifeos` remains kernel-unmounted in all cloud harnesses (`antigravity-gui`, `headless-agy`, `mypai-dagu`). Hybrid Work-Board cards store non-private specs/artifacts in `~/.local/state/mypai/work/<id>` (shared by Cloud builders and Local Validity Gate) and private cards strictly inside `$LIFEOS_CWD/WORK/<id>`. Local PIM data and credentials live exclusively inside `$LIFEOS_CWD/PIM/` and local-only sandbox secret scopes.
- **Swift cutover & immediate legacy deletion:** Purge all `parked`/`unparked` routes, columns, flags, auto-flush hooks, and static card-level `lane` constraints inside the replacing tracks — zero backward-compatibility shims or silent fallbacks.
- **Single Source of Truth (SSOT) & explicit configuration:** Urgency × Channel policy, Validity Gate flags, `chat.summary_model`, and `session:lifeos-ops` live canonically in `config/gateway.yml`. Unconfigured PIM accounts report `configured: false` cleanly rather than synthesizing implicit defaults.
- **Right model for each task:** Keep zero-tool fast utility work (`chat.summary_model`, fail-closed `intake-local` pre-classification, `omp` `tiny`/`commit`/`widget`/`judge`) on iGPU `local-tiny` (`Nanbeige4.3-3B` `:20081`), while keeping policy/validity judgment (`peer-controller` and Work-Board Validity Gate) on dGPU Strata `qwen3.8-flash-next` (`medium` reasoning — explicitly avoiding `low`).

---

## 2. Upfront Architecture & Trust-Boundary Review (Step 1 Gate)

| Boundary / Surface | Phase 12 Delta | Confinement & Security Invariant |
| :--- | :--- | :--- |
| **Attention API (`/v1/attention`, `/v1/approvals/{id}/plan`)** | New unified Attention Queue endpoint; first-class `tool_call_id`, `parent_tool_call_id`, `plan_file_path`; read-only plan preview endpoint. | Auth-required (Bearer or authenticated UI cookie). `/plan` NEVER accepts a client-supplied path — reads solely the `plan_file_path` registered on that approval row after `realpath()` verification inside allowed roots (`$HOME/agent-shared`, `$LIFEOS_CWD/WORK`, `~/.local/state/mypai/work`, `/tmp/omp-*`). |
| **GSConnect Presence & Pulse `phone_call_hold`** | `mypai-desktop-bridge` monitors GSConnect over host session D-Bus (`NO_AUTOSTART`, zero `org.freedesktop.secrets`) and pushes mobile state to Gateway; Gateway writes/clears native LifeOS v10 `phoneCallFlagPath`. | Host bridge never writes into `~/agent-private/lifeos`. Gateway already mounts `private: [lifeos]` alongside `mypai-pulse` and reuses Pulse v10's native 45-minute staleness-guarded `phoneCallActive()` file contract (zero Pulse code patch). |
| **GNOME Quick-Attention GUI & Interactive Capture** | Host GTK4/Libadwaita `bin/mypai-attention` + opt-in `bin/mypai-capture` via `org.freedesktop.portal.Screenshot` (`interactive=true`). | `mypai-capture` runs strictly on host with `interactive=true`, requiring explicit Principal window/area selection and confirmation every time (zero silent screen-capture capability inside any sandbox). |
| **Hybrid Work-Board Storage (`privacy_scope`)** | Replaces static `lane` with `privacy_scope` (`non_private` \| `private_required`) + per-stage `stage_routes` JSONB. | DB + service invariant forces all stages `LOCAL`/`lifeos-local` when `privacy_scope = 'private_required'`; downgrading `private_required` → `non_private` requires `confirm_downgrade = true`. `intake-local` strips any private LifeOS paths/contents when writing sanitized specs into `~/.local/state/mypai/work/<id>`. |
| **Validity Gate (`review`)** | Synchronous bounded evaluator inside `mypai-gateway` on `verify` `stage-complete`, reading `board_evidence_packs` + LifeOS preferences via Strata `qwen3.8-flash-next` (`medium`). | Fail-closed: timeout/error/malformed JSON records `verdict = 'needs_principal'` and leaves card in `review`. `board.validity_gate.auto_approve_low_risk` defaults `false` (shadow/advisory). When `true`, requires ALL of: `risk_level='low'`, `goal_status='pass'`, `test_status IN ('pass','none')`, `verdict='approve'`, `confidence='high'`. |
| **Local-Only PIM (`$LIFEOS_CWD/PIM/`)** | `bin/local-pim` (`himalaya`, `pimsync`, `khal`, optional `khard`) + `omp`-only skill `omp/agent/skills/local-pim/SKILL.md`. | Zero new sandbox mounts (inherits `private: [lifeos]`). PIM KeePassXC secrets declared ONLY in `profiles.local-lifeos`, `mypai-gateway`, `mypai-dagu-local`, `mypai-dagu-cron` — NEVER in `general.secrets`, `antigravity-gui`, `headless-agy`, or `mypai-dagu`. `pimsync` remote storage enforces `read_only`; `himalaya` uses `--preview` and read-only subcommand allowlist. |
| **Peer Dispatch & `session:lifeos-ops`** | Async `turn_id` (`202 Accepted`) + server-side `[peer:<caller>]` envelope + dedicated `session:lifeos-ops` (`approver: peer-controller`). | Existing `peers-mcp` role ladder (`limited\|peer\|coordinator\|admin`) preserved; `[peer:<caller>]` injected server-side (cannot be forged/stripped by untrusted message body); destructive ops in `lifeos-ops` escalate through `peer-controller` → Principal Attention Queue. |

---

## 3. Locked Subsystem Contracts

### 3.1 Decoupled Principal Attention Contract (Pillar 1)

#### Urgency × Channel Policy Matrix (`config/gateway.yml`)

All three primitives (`inform`, `ask`, `approval`) accept `urgency: low | normal | urgent`. Defaults map cleanly while remaining explicitly overridable (except `approval.risk == "high"`, which always enforces `urgency = "urgent"`):

- **`inform`:** `work_complete` → `low`, `info` → `low` (or `normal` when interactive/explicit), `alert` → `urgent`.
- **`ask`:** default `normal` (caller may set `low` or `urgent`).
- **`approval`:** `risk = "normal"` → default `normal`; `risk = "high"` → enforced `urgent`.

| Urgency | Desktop Available & `!DND` & `!in_call` | Desktop Unavailable / DND / In Call, Signal `!silent` | Both Unavailable / DND / Silent Hours |
| :--- | :--- | :--- | :--- |
| **`low`** | Quiet Attention Queue / News + Status Pad badge only (zero banner) | Quiet Attention Queue / News + Status Pad badge only (zero Signal ping) | Quiet Attention Queue / News + Status Pad badge only |
| **`normal`** | Single active channel (`desktop` banner unless `sticky_messenger`, then `messenger`) | `messenger` (Signal) if `!silent` | **Quiet Attention Queue only — NO later presence auto-flush** |
| **`urgent`** | `cc_both` (Desktop visual banner + Signal; muted audio if `phone_call_active`) | Signal (bypasses silent hours when `high_risk_bypass_silent_hours: true`; Desktop visual-only if unlocked) | Bypass silent hours per `high_risk_bypass_silent_hours`; otherwise Attention Queue |

#### Unified Attention Queue & Single-TTL Lifecycle

- **Zero `parked`/`unparked`:** `principal_approvals.status` and `principal_asks.status` keep open items strictly in `status = 'pending'` until resolved (`approved`/`denied`/`cancelled`/`answered`) or expired (`expired`).
- **Single TTL:** Interactive tool callers (`OmpHooksBridge`, `PrincipalIoExtension`, `chat_forms`) use explicit `ttl_seconds` (default `300s`). Async board/workflow gates may specify longer TTLs (up to `86400s`). On expiry, approvals fail-closed (`expired` → deny) and asks resolve to `default_option` (if configured) or `expired`.
- **Unified API:** `GET /v1/attention` returns the prioritized open Attention Queue combining open `approvals`, open `asks`, Work-Board gates (`needs_plan_approval` and `review`), and optionally unread `normal`/`urgent` informs, sorted by `(urgency_rank DESC, created_at ASC)`.
- **Richer Approval Fields & Plan Preview:**
  - Promote `tool_call_id`, `parent_tool_call_id`, and `plan_file_path` to first-class top-level fields on `/v1/approvals` and `/v1/attention` items (populated from `chat_forms.py`, `OmpHooksBridge.ts`, and `BoardService`).
  - Add `GET /v1/approvals/{id}/plan` (cookie or Bearer auth) returning `{id, plan_file_path, content, truncated, content_type}` strictly from the registered `plan_file_path` on that row after allowed-root containment verification.

#### GNOME Quick-Attention GUI, Desktop Indicators & Interactive Visual Capture

- **Native GTK4/Libadwaita Quick-Attention Window (`bin/mypai-attention` / `src/mypai/desktop/attention_gui.py`):**
  - Launched in `<200ms` via `mypai-desktop-bridge` (triggered by the resident Status Pad **`Attention`** button, replacing `Unpark / Review`), CLI `mypai-attention`, or a `.desktop` shortcut (`mypai-attention.desktop`).
  - Fetches `GET /v1/attention` and renders all open approvals, asks, and Work-Board review/plan gates with 1-click inline **Approve / Deny / Answer / Preview Plan / Open WebUI** actions — zero browser tab required.
- **Desktop Notification Indicators:** Strip color-circle emojis (`🔴`, `🟡`, `🟢`, `🅿️`) from GNOME Desktop notification titles/bodies in `format_for_desktop()`, replacing them with crisp Freedesktop symbolic icons (`dialog-error-symbolic`, `dialog-warning-symbolic`, `dialog-question-symbolic`) and clean non-magnified text tags (`[HIGH]`, `[ACTION]`). Retain Signal's clean emoji styling in Signal formatters.
- **Opt-In Principal-Assisted Capture (`bin/mypai-capture` / `src/mypai/desktop/capture.py`):**
  - Invokes GNOME's native `org.freedesktop.portal.Screenshot.Screenshot` over host session D-Bus with `interactive = true`, so GNOME always presents its interactive capture dialog to the Principal (e.g., to capture Signal Desktop or GNOME notification trays for visual aid).
  - Stages the confirmed PNG either to a requested output path (`--out scratch/...`) or uploads it to Principal Gateway `AttachmentStore` (`--upload` → returns `AT-<uuidv7>` ID).

#### GSConnect Presence & Pulse v10 `phone_call_hold`

- Extend `src/mypai/desktop/gsconnect.py` and `DesktopBridgeService` with event-driven GSConnect D-Bus monitoring (`PropertiesChanged` / `ObjectManager` / telephony state) reporting mobile state (`lan_reachable`, `battery_level`, `battery_charging`, `phone_call_active`, `call_state: idle|ringing|talking`, `device_name`) to Gateway (`POST /v1/presence/mobile`).
- `PrincipalPresenceState` exposes these mobile fields in `snapshot()` and `routing_signature()`:
  - **Call-Hold TTS Mute:** When `phone_call_active` flips `true`, Gateway writes Pulse v10's native `phoneCallFlagPath` (`LIFEOS/RELAY/bridge/call-active` JSON format with active call ID + timestamp) and suppresses Gateway `voice_text` TTS; when `false`, Gateway removes the flag file. Pulse v10's built-in 45-minute staleness guard ensures crashes never leave TTS stuck muted.
  - **Call Visual Behavior:** During an active call, `normal` desktop banners are held quietly in the Attention Queue; `urgent` alerts remain visual-only (zero spoken TTS).
  - **LAN Presence Signal:** `lan_reachable` + battery/charging inform presence heuristics and `/v1/overview` telemetry.

---

### 3.2 Hybrid Idea-to-Delivery Work-Board Lifecycle (Pillar 2)

#### Schema Replacement (`011_phase12_attention_and_hybrid_board.sql`)

Purge legacy static card-level `lane`, `runner`, `chk_lane`, and `chk_runner_lane` from `board_cards`. Replace with:

- `privacy_scope TEXT NOT NULL DEFAULT 'private_required' CHECK (privacy_scope IN ('non_private', 'private_required'))`
- `stage_routes JSONB NOT NULL` — explicit per-stage map `{intake, plan, build, verify, ship}`, each entry `{lane: 'LOCAL'|'CLOUD', runner: 'lifeos-local'|'agy'|'omp-cloud'}`:
  - Default for `non_private`: `intake=LOCAL/lifeos-local`, `plan=CLOUD/agy`, `build=CLOUD/agy`, `verify=CLOUD/agy` *(followed synchronously by Gateway Local LifeOS Validity Gate)*, `ship=LOCAL/lifeos-local`.
  - Enforced for `private_required`: ALL stages `LOCAL/lifeos-local` (DB `CHECK` + service validation).
- `revision_count INT NOT NULL DEFAULT 0` and `revisions_json JSONB NOT NULL DEFAULT '[]'::jsonb` (structured revision/extension history, separate from failure `attempt_count`).
- `board_evidence_packs.validity_json JSONB` — structured Validity Gate result stored on every evidence pack.

#### Kernel-Isolated Dual Storage Roots

Derived strictly from `privacy_scope` (never per-stage guesswork):

- `privacy_scope == 'private_required'` → `$LIFEOS_CWD/WORK/<card_id>/` (strictly local-only; invisible to cloud workers).
- `privacy_scope == 'non_private'` → `~/.local/state/mypai/work/<card_id>/` (`intake-local` classifies privacy using `local-tiny` with fail-closed default `private_required`, writes a sanitized non-private spec into `work/<id>` when `non_private`, Cloud executes `plan`/`build`/`verify` there, and Gateway reads evidence/diff locally alongside LifeOS context for the Validity Gate).

#### Structured Principal Revision / Extension Loops (`review`)

Upgrade `POST /v1/board/cards/{id}/request-changes` (`BoardRequestChangesRequest`):

- `kind: Literal["adjust", "extend", "replan"] = "adjust"`
- `feedback: str` (non-empty)
- `skip_replan: bool = False` (optional for `extend` when Principal wants direct build extension)

Routing behavior:

- **`adjust`:** Preserves `plan_id`, `plan_approved`, `branch_name`, `worktree_path`, `build_commit_sha`; increments `revision_count`, appends entry to `revisions_json`, resets `attempt_count = 0`, transitions `review → planned` (ready for immediate `build` dispatch with incremental revision prompt).
- **`extend`:** Preserves existing branch/worktree/commits as the new baseline; increments `revision_count`, appends entry to `revisions_json`, resets `attempt_count = 0`, routes to `backlog` (`plan` stage with existing branch context) unless `skip_replan = true` (routes to `planned` → `build`).
- **`replan`:** Resets `plan_approved = false`, `attempt_count = 0`, appends feedback to `revisions_json`, transitions `review → backlog` for fresh planning.

#### Synchronous Gateway LifeOS Validity Gate (`review`)

- Executed inside `BoardService` on `verify` `stage-complete` (`outcome == "ok"`), **after** persisting `board_evidence_packs`, with bounded timeout (`25s`).
- Configured via `config/gateway.yml`:

```yaml
board:
  validity_gate:
    enabled: true
    auto_approve_low_risk: false   # Shadow/advisory mode in Phase 12; single flag to enable live auto-approval
    model: qwen3.8-flash-next      # Strata medium reasoning (NOT low)
    reasoning_effort: medium
    max_tokens: 2048               # Required >= 1536 for medium reasoning + JSON payload
    timeout_seconds: 30.0
```

- Evaluates: acceptance criteria, `goal_status`, `test_status`, diff stats/patch excerpt, and Local LifeOS `USER/CONFIG/PREFERENCES.md` + active goals.
- Stores `validity_json = {verdict: "approve"|"needs_principal"|"revise", confidence: "high"|"medium"|"low", reasoning: str, checks: list, model: str, duration_ms: int, shadow_mode: bool}` on `board_evidence_packs` and renders it on the `UiSurface` Evidence Pack header, Attention Queue, and Signal `/board` cards.
- **Fail-closed:** Any timeout, HTTP error, or invalid JSON stores `verdict = "needs_principal"` and leaves the card safely in `review`.
- **Auto-approve gate (only when `auto_approve_low_risk: true`):** Requires `risk_level == "low"`, `goal_status == "pass"`, `test_status in ("pass", "none")`, `verdict == "approve"`, and `confidence == "high"`; transitions `review → approved_to_ship`, logs `validity_gate_auto_approved` audit event, and emits a `low`-urgency inform.

#### Dagu `2.31.1` Adoption in Work-Board Orchestration

- Add `fail_on.output` patterns on verification/test steps in `verify-{local,cloud}.yaml` (catching silent exit-0 skips/empty suites).
- Surface `DAG_FAILED_STEPS` cleanly in `board-stage complete --outcome fail` errors, `board_cards.last_error`, and failure informs across all 8 Work-Board DAGs.
- Wire `LIFEOS/REVIEW/Review.ts prove` into `verify-local.yaml` for local LifeOS evidence proofs when applicable, and adopt `dagu_watch` in `workflow-mcp` / helper flows for short verification waits.

---

### 3.3 Local-Only PIM Read Skills (Pillar 3)

- **Installed host toolchain:** `himalaya 2.2.1` (IMAP/JMAP on-demand, `--output json`, `--preview`), `pimsync 0.5.7` (Rust CalDAV/CardDAV/WebCal syncer with native remote `read_only` & SQLite `status_path`), `khal 0.14.1` (local calendar reader), optional `khard 0.22.0` (local contacts reader).
- **Kernel-isolated storage (`$LIFEOS_CWD/PIM/`):**
  - `$LIFEOS_CWD/PIM/config/{himalaya.toml,pimsync.conf,khal.conf,khard.conf}`
  - `$LIFEOS_CWD/PIM/status/` (`pimsync` SQLite ETag DB)
  - `$LIFEOS_CWD/PIM/{calendars,contacts}/` (local `vdir` `.ics` / `.vcf` mirrors)
  - Inherits `private: [lifeos]` kernel isolation automatically — **zero new sandbox mounts**.
- **KeePassXC credential isolation:** PIM secret env vars (e.g., `PIM_IMAP_PASSWORD`, `PIM_CALDAV_PASSWORD`, optional `PIM_CARDDAV_PASSWORD` — optional/non-blocking if not yet created in KeePassXC) injected ONLY into `profiles.local-lifeos`, `mypai-gateway`, `mypai-dagu-local`, and `mypai-dagu-cron` via `mypai.yml` (NEVER `general.secrets` or any cloud profile/service). `himalaya` (`passwd.cmd`) and `pimsync` (`password { cmd ... }`) read from those env vars — zero plaintext secrets on disk.
- **Unified Read-Only CLI (`bin/local-pim` → `src/mypai/cli/local_pim.py`):**
  - Strict read-only subcommands: `local-pim status [--json]`, `local-pim sync [--dry-run]`, `local-pim mail list|search|read [--account ...] [--limit N] [--json]`, `local-pim cal today|week|list|search [--json]`, `local-pim contacts search <query> [--json]`.
  - Physically blocks write/send/delete/move verbs and passes `--preview` to `himalaya message read` so unread flags are never mutated.
  - Explicit unconfigured state: if `$LIFEOS_CWD/PIM/config/` has no account config yet, `status` returns `{configured: false, ...}` cleanly without silent fallbacks.
- **`omp`-Only Skill (`omp/agent/skills/local-pim/SKILL.md`):** Placed strictly in `omp/agent/skills/` (never shared `skills/`), so cloud `agy` never sees or loads it.
- **Dagu Grounding:** Add `workflows/dagu/dags/pim-sync-local.yaml` (periodic `cron-local` every 30 min, gracefully no-op when unconfigured) and wire `local-pim cal today` + `local-pim mail list --limit 10` (best-effort when configured) into `daily-digest.yaml` and `evening-review.yaml`.

---

### 3.4 `local-tiny` Wiring, `peers-mcp` Async `send_peer` & `session:lifeos-ops` (Pillar 4)

#### `peers-mcp` Async `send_peer` & `[peer:<caller>]` Envelope

- **Root causes fixed:**
  1. Fix `src/mypai/mcp/peers/server.py` sending `"timeout_s"` instead of `"timeout_seconds"` (which caused `SessionSendRequest` to silently default to `120s`).
  2. Fix `ManagedAgentSession.send_message` / `PrincipalChatController.send_message` clearing `_rpc.busy` on timeout without draining `abort` (which wedged subsequent `omp` RPC turns).
- **Non-wedging async turn contract:**
  - Every `POST /v1/sessions/{name}/send` allocates a tracked `turn_id` (`TN-<uuidv7>`), recorded in a bounded per-session turn registry exposed at `GET /v1/sessions/{name}/turns/{turn_id}` (and `GET /v1/sessions/{name}/turns`).
  - If a `wait_reply = true` call reaches `timeout_seconds` while the RPC session is still actively running, the gateway **does NOT blindly abort or corrupt RPC state** — it returns **HTTP `202 Accepted`** with `{"name": ..., "turn_id": ..., "status": "running", "partial_text": ...}` (never HTTP `502`). Explicit cancellation remains available via `abort_peer("session:<name>")`.
  - `peers-mcp` `read_inbox(peer_id="session:<name>")` (plus optional `turn_id` lookup) fetches completed/running turn results cleanly from `/v1/sessions/{name}/turns`.
- **Server-side `[peer:<caller>]` envelope:**
  - `peers-mcp` passes caller identity (`X-MyPAI-Peer-Sender: <pid>/<title>` and `sender` field) to `POST /v1/sessions/{name}/send`.
  - Gateway prepends `[peer:<caller>]` server-side before dispatching into the RPC session so `principal-chat` and `lifeos-ops` unambiguously distinguish peer-agent dispatches from direct Principal chat.

#### Dedicated Headless Local Ops Peer (`session:lifeos-ops`)

Added to `config/gateway.yml` `sessions:`:

- `name: lifeos-ops`, `kind: agent`, `enabled: true`, `start: on_demand`, `unload_on_idle: 1800` (30 min), `bin: lifeos`, `cwd: $LIFEOS_CWD`, `peers_role: peer`, `approver: peer-controller`, `tools: read,grep,glob,edit,write,bash`, `extra_args: ["--no-lsp"]`, `preamble_file: ~/.omp/agent/prompts/lifeos-ops.md`.
- Cloud harnesses (`agy`) delegate local PIM lookups, LifeOS config/file maintenance, and private checks to `session:lifeos-ops` via `peers-mcp` instead of polluting human `session:principal-chat`.

#### `principal-chat.md` Latency & Peer Envelope Guidance

Update `omp/agent/prompts/principal-chat.md`:

- Teach `[peer:<caller>]` handling: treat peer-prefixed messages as agent-to-agent requests (reply concisely to the calling peer; do NOT treat them as direct Principal chat or emit unsolicited Signal/Desktop notifications unless explicitly asked).
- Teach interactive turn latency awareness (~120 s budget): keep direct synchronous answers fast; delegate multi-step research, maintenance, or long-running jobs to `task` subagents, `session:lifeos-ops`, or Dagu workflows / Work Board cards instead of blocking the chat turn.

#### `local-tiny` (`Nanbeige4.3-3B` `:20081`) Audit, `--jinja` Thinking Fix & Wiring

Pre-Phase-12 live intelligence & latency benchmark (2026-12-21) exposed a real bug in the current `--no-jinja --reasoning-budget 0` flags and verified `Nanbeige4.3-3B`'s quality:

- **Bug found live:** On `llama-server 1.1.1-dev` (build `12977`), `--no-jinja` forces `chat_format: "Content-only"` + `reasoning_format: "none"`, silently disabling `--reasoning-budget 0` on non-JSON calls — plain-text DE/EN chat summarization leaked raw `<think>` into `message.content` and burned 256 tokens in `31.18 s` (`~8.2 tok/s` on iGPU) without closing `</think>`.
- **Intelligence & trap evals verified (see [Validity Gate & Controller Evals](../inference/validity-gate-evals.md)):** On the 10-trap adversarial battery (`tools/benchmarks/bench_validity_traps.py`), `qwen3.8-flash-next:medium` scored **10/10** (`4.1–7.6 s` on `peer-controller`, `12.8–20.3 s` on Validity Gate), whereas `nanbeige4.3-3b` scored **3/10** (falling for `startswith` path traversal + `X-MyPAI-Debug-Bypass` CSRF backdoor, false-rejecting a clean test control, and miscalibrating `peer-controller` enums) while still scoring **4/4** on `intake-local` privacy classification (`5.9–10.7 s`). This confirms keeping both `peer-controller` and the Validity Gate strictly on Strata `qwen3.8-flash-next` (`medium`).
- **Phase 12 fix & selective tiny thinking:**
  - Switch `local-tiny` in `local-inference.yml` from `--no-jinja --reasoning-budget 0` to `--jinja --reasoning-format deepseek --reasoning auto --reasoning-budget 0` (live-tested against both plain-text summary and GBNF JSON-schema calls; add a minimal custom `--chat-template-file` only if the embedded GGUF template fails strict JSON/reasoning separation).
  - Support optional per-request bounded thinking (`--reasoning-budget N`, e.g., `128`–`256` tokens) in `bin/llm-judge` / `local-router` for invocations where light iGPU reasoning improves accuracy without dGPU contention, while default `tiny` calls (`chat.summary_model`, `omp` `tiny`/`commit`/`widget`) stay strictly zero-thinking (`<5 s`).
  - Wire `chat.summary_model: nanbeige4.3-3b` in `config/gateway.yml` (gated on the `--jinja` fix passing zero `<think>` leak live!) and use `local-tiny` for fail-closed `intake-local` privacy pre-classification; keep `peer-controller` and Work-Board Validity Gate on Strata `qwen3.8-flash-next` (`medium`, `max_tokens >= 1536`).

---

### 3.5 LifeOS v10 Hygiene & Contention Tuning (Pillar 5)

- **Contention tuning (live cutover via `session:lifeos-ops`):** Set `[prompt_processing] followup_model = false` (boolean required by LifeOS v10 `LifeosConfig` schema) in private `~/agent-private/lifeos/USER/CONFIG/LIFEOS_CONFIG.toml` so follow-up prompt processing stops contending on `:21080`.
- **Nightly memory integrity:** Add `memory_verify` step (`bun run "${LIFEOS_DIR}/TOOLS/MemoryVerify.ts" run`) to `workflows/dagu/dags/lifeos-memory-consolidation.yaml`.
- **Periodic secret-leak verification:** Add `workflows/dagu/dags/lifeos-security-hygiene.yaml` (`cron-local`, daily) running `bun run "${LIFEOS_DIR}/TOOLS/SecretCanary.ts"` and alerting via `workflow-inform --tier alert` on any failure.
- **Evidence-backed proofs:** Wire `bun run "${LIFEOS_DIR}/REVIEW/Review.ts" prove` into local Work-Board verification (`verify-local.yaml`) and the Phase 12 closing gate.

---

## 4. Milestone & `/swarm` Topology (Disjoint File Ownership)

Phase 12 runs under the **High-Throughput Swarm Profile** (Neon High Coordinator; `M0` single-threaded foundation → Wave 1 six disjoint `workspace: "share"` tracks → mandatory Tier 2 `security-arch-auditor` gate → live cutover & cumulative `Phases 0 → 12` gate).

| Stage / Track | Model | Strictly Disjoint Editable File Ownership (`You own`) | Explicit `Do NOT touch` |
| :--- | :--- | :--- | :--- |
| **`M0` — Migrations, Shared Schemas & Config Skeleton** | Neon High (Coordinator, single-threaded) | `src/mypai/gateway/migrations/011_phase12_attention_and_hybrid_board.sql`, `src/mypai/gateway/{config.py,schemas.py,board_schemas.py,ids.py}`, `config/gateway.yml`, `tests/unit/test_gateway_config.py` | Runtime engines, desktop bridge, Dagu DAGs, PIM CLI, docs (except spec). Commit spotless green `HEAD` before Wave 1. |
| **T1 — Decoupled Attention Contract & Legacy Purge** | Neon High | `src/mypai/gateway/{presence.py,routing.py,approvals.py,asks.py,informs.py,lifecycle.py,formatting.py,status_pad.py,card_renderer.py,chat_forms.py,inbound.py,inbound_commands.py,overview.py,db.py,routes/principal_io.py,routes/ui.py}`, `src/omp-extensions/{PrincipalIoExtension.ts,OmpHooksBridge.ts,tests/*.test.ts}`, `src/mypai/mcp/principal.py`, `bin/principal-{inform,ask,approval}`, `tests/unit/{test_gateway_presence.py,test_gateway_routing.py,test_gateway_phase8_*.py,test_gateway_formatting.py,test_gateway_status_pad.py,test_gateway_ui.py}` | `src/mypai/desktop/*`, `board*.py`, `sessions.py`, `chat.py`, `peers/*`, `mypai.yml`, `workflows/dagu/*`. |
| **T2 — GNOME Quick-Attention GUI, GSConnect Call-Hold & `mypai-capture`** | Neon High | `src/mypai/desktop/{gsconnect.py,dbus_backend.py,bridge.py,dialog.py,attention_gui.py,capture.py}`, `src/mypai/gateway/{desktop_client.py,call_hold.py}`, `bin/{mypai-attention,mypai-capture}`, `tests/unit/{test_desktop_bridge.py,test_gsconnect.py,test_attention_gui.py,test_capture.py}` | `presence.py`/`routing.py` (Coordinator wires thin `call_hold` + `/v1/presence/mobile` hook at merge if needed, or T1 exposes clean hook interface in `M0`!), `board*.py`, `peers/*`, `mypai.yml`. |
| **T3 — Hybrid Work-Board, Revision Loops, Validity Gate & Dagu `2.31.1`** | Neon High | `src/mypai/gateway/{board.py,board_dispatcher.py,validity_gate.py,ui_surface.py,routes/board.py}`, `src/mypai/cli/{board_stage.py,llm_judge.py}`, `workflows/dagu/dags/{intake-local,plan-local,plan-cloud,build-local,build-cloud,verify-local,verify-cloud,ship-serial}.yaml`, `tests/unit/{test_board*.py,test_validity_gate.py,test_llm_judge.py}` | `presence.py`, `routing.py`, `desktop/*`, `sessions.py`, `peers/*`, `mypai.yml`. |
| **T4 — Local-Only PIM Read Skills (`bin/local-pim`)** | Neon High | `src/mypai/cli/local_pim.py`, `bin/local-pim`, `omp/agent/skills/local-pim/SKILL.md`, `workflows/dagu/dags/{pim-sync-local,daily-digest,evening-review}.yaml`, `mypai.yml` *(local-only PIM secret placeholders, `local-pim`/`mypai-attention`/`mypai-capture` hooks, `mypai-attention` desktop entry)*, `tests/unit/{test_local_pim.py,test_sandbox_confinement.py}` | `src/mypai/gateway/*`, `src/mypai/desktop/*`, `src/mypai/mcp/peers/*`, `workflows/dagu/dags/lifeos-*.yaml`. |
| **T5 — `peers-mcp` Async `send_peer`, `[peer:<caller>]`, `session:lifeos-ops` & `local-tiny` Thinking Fix** | Neon High | `src/mypai/mcp/peers/{server.py,workers.py}`, `src/mypai/gateway/{sessions.py,chat.py,chat_memory.py,routes/sessions.py}`, `omp/agent/prompts/{principal-chat.md,lifeos-ops.md}`, `local-inference.yml` *(`local-tiny` `--jinja --reasoning-format deepseek --reasoning-budget 0`)*, `src/mypai/inference/router.py` *(per-request tiny `reasoning_budget` passthrough)*, `tests/unit/{test_peers_mcp.py,test_gateway_sessions.py,test_gateway_chat*.py,test_local_router.py}` | `presence.py`, `routing.py`, `board*.py`, `desktop/*`, `mypai.yml`. |
| **T6 — LifeOS v10 Hygiene/Security DAGs & Operational SSOT Docs** | Hydrogen High | `workflows/dagu/dags/{lifeos-memory-consolidation.yaml,lifeos-security-hygiene.yaml}`, `docs/{principal-gateway.md,gateway-reference.md,services.md,host-topology.md,e2e-testing.md}` | All `src/`, `bin/`, `config/`, `mypai.yml`, `omp/`, `tests/`. |
| **Tier 2 Gate — Deep Security, Architecture & Legacy-Sweep Audit** | Neon High (read-only `security-arch-auditor` worker) | Read-only audit across the entire merged tree **after Step 3 merge and BEFORE Step 4 live cutover**. | No edits; Coordinator resolves all blocking findings before live upgrade. |

> **Clean T1 ↔ T2 Interface Rule:** In `M0`, define the `MobilePresenceUpdateRequest` schema and `DesktopPresenceUpdateRequest` extension in `schemas.py` plus the `CallHoldWriter` protocol signature so T1 (`presence.py` + `routes/principal_io.py`) and T2 (`desktop/bridge.py` + `desktop/gsconnect.py` + `gateway/call_hold.py`) compile and test independently with zero overlapping edits, wired cleanly in `app.py` by the Coordinator at merge.

---

## 5. Mandatory Legacy & Dead-Code Purge Checklist

The Coordinator Step 3 → 4 merge gate and the Tier 2 `security-arch-auditor` must verify **zero remaining references** to:

- [ ] `status = 'parked'` / `park_pending()` / `unpark` / `POST /v1/unpark` / `/unpark` Signal command / `status_pad:unpark` action / `was_parked` metadata / `parked_at` / `parked_expires_at` / `on_timeout = 'park'` / `max_parked_seconds`.
- [ ] Presence-driven auto-flush (`_handle_presence_return`, `_handle_auto_flush`, `flush_individual_cap`, `on_presence_return`, `on_auto_flush`, `desktop_return_debounce_seconds`).
- [ ] `PrincipalIoExtension.ts` / `OmpHooksBridge.ts` parked ask/approval watch-and-hold loops.
- [ ] GNOME Desktop `🔴` / `🟡` / `🅿️` color-circle emoji prefixes in `format_for_desktop()` / `approvals.py` desktop titles.
- [ ] Static card-level `board_cards.lane`, `board_cards.runner`, `chk_lane`, `chk_runner_lane`, `POST /v1/board/cards/{id}/lane`, and `--lane` single-lane assumptions in `board-stage` / `daily-digest.yaml`.
- [ ] Legacy `"timeout_s"` JSON key mismatch in `src/mypai/mcp/peers/server.py`.
- [ ] Any PIM secrets in `mypai.yml` `general.secrets` or any PIM skill in shared `skills/`.

---

## 6. Verification & Closing Gate (Cumulative `Phases 0 → 12`)

Before Phase 12 is signed off and archived to [History](../history.md):

1. **Offline CI:** `make all && make docs` passes with zero format, lint, typecheck, TS typecheck, pytest, bridge-test, or MkDocs warnings.
2. **Tier 2 `security-arch-auditor` Gate (Pre-Cutover):** Dedicated read-only audit passes across:
   - Local-only PIM kernel & secret confinement (`test_sandbox_confinement.py` + manifest/skill verification).
   - Hybrid Work-Board `privacy_scope` enforcement, downgrade confirmation, and sanitized `non_private` work root.
   - Validity Gate fail-closed invariants and `auto_approve_low_risk: false` default.
   - `/v1/approvals/{id}/plan` path containment and `mypai-capture` interactive-only portal check.
   - Complete Section 5 legacy purge verification (zero dead shims/routes/flags).
3. **Live Rollout:**
   - Apply repo changes via Principal Gateway `POST /v1/system/upgrade` (`target="mypai"` and `target="local-inference"` for the `local-tiny` `--jinja` thinking fix).
   - Delegate `[prompt_processing] followup_model = "off"` update on `~/agent-private/lifeos/LIFEOS_CONFIG.toml` through the newly deployed `session:lifeos-ops` via `peers-mcp` (simultaneously verifying `[peer:<caller>]` + `session:lifeos-ops` live!).
4. **Phase 12 Live Checks:**
   - `GET /v1/attention` returns unified open queue; `POST /v1/unpark` returns `404`; `low` informs stay quiet without banners/Signal; `normal` respects active channel without presence auto-flush; `urgent` triggers `cc_both`.
   - `mypai-attention` opens cleanly on GNOME Desktop with 1-click actions; GNOME notifications render without auto-magnified `🔴` emoji; `mypai-capture` triggers GNOME's interactive portal dialog cleanly.
   - GSConnect mobile presence populates `/v1/overview`; simulated/live active phone call creates Pulse v10 `phoneCallFlagPath` and mutes TTS cleanly, removing on call end.
   - Hybrid Work-Board card executes Local intake → Cloud plan/build/verify → Gateway synchronous Validity Gate (shadow verdict + reasoning visible on review card) and exercises a structured `adjust` revision loop preserving the branch/worktree.
   - `local-pim status --json` works cleanly inside `local-lifeos` / `session:lifeos-ops` and is strictly unreachable/invisible from cloud `antigravity-gui` / `headless-agy`.
   - `peers-mcp` `send_peer` to `session:lifeos-ops` / `session:principal-chat` injects `[peer:<caller>]` and returns `202` + `turn_id` on long turns without HTTP 502 or wedging RPC; `local-tiny` (`:20081`) verified live with zero `<think>` leakage on plain-text summaries, `<5–10 s` latency, and optional per-request bounded thinking (`reasoning_budget`).
   - Nightly `MemoryVerify.ts run` and `lifeos-security-hygiene.yaml` (`SecretCanary.ts`) smoke-tested green on `mypai-dagu-local` / `mypai-dagu-cron`.
5. **Cumulative Regression Gate:** Re-verify all Phases `0 → 11` checks per [Live E2E Testing](../e2e-testing.md), update [History](../history.md) and [Backlog & TODO](../todo.md), and commit cleanly.
