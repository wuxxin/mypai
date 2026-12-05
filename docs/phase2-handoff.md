# Phase 2 Wrap-Up & Phase 3 Handoff — `mypai-principal-gateway` (`:22085`), PostgreSQL `:5432`, Signal & `lifeos-principal-mcp`

**Status of Phase 0:** **COMPLETE & VERIFIED** (`sandbox-ctl` Python + `mypai.yml`, `mypai-secrets.service` host oneshot KeePassXC loader).
**Status of Phase 1:** **COMPLETE & VERIFIED** (`local-media-mcp` + `peers-mcp` with readable `<pid>/antigravity-bridge` mesh identity + `gemini/GEMINI.md` & `omp` append prompt alignment).
**Status of Phase 2:** **COMPLETE & VERIFIED LIVE** (`make all`: `41/41` Python unit & live Postgres integration tests + `25/25` `OmpHooksBridge` tests; `8/8` `sandbox-ctl` tests; live Signal notification + `[AP-31]` 👍 reaction approval verified end-to-end in PostgreSQL `mypai_gateway`).

---

## 1. Authoritative References (Read First in New Session)

1. [AGENTS.md](../AGENTS.md) — Repo layout, discipline, and governance rules.
2. [docs/mypai-architecture.md](mypai-architecture.md) — Full Phases 0–5 architecture.
3. [docs/mypai-implementation-plan.md](mypai-implementation-plan.md) — Phases 0–5 deliverables & test batteries.
4. [docs/diagrams/01-mypai-overview.svg](diagrams/01-mypai-overview.svg) · [02-mypai-sandbox-mesh.svg](diagrams/02-mypai-sandbox-mesh.svg) · [03-mypai-gateway-flow.svg](diagrams/03-mypai-gateway-flow.svg) — Visual overview & detail schematics (paired with standalone `.html` views).

---

## 2. Current Environment State (Post-Phase 2)

- **PostgreSQL 18.7 (`127.0.0.1:5432`):**
  - Role `mypai`, database `mypai_gateway`, extensions **`vector 0.8.7`**, **`pgroonga 4.0.4`**, `pgcrypto 1.4`, `pg_trgm 1.6` all active.
  - Idempotent migration [001_initial.sql](../src/mypai/gateway/migrations/001_initial.sql) applied (`principal_inbound_dedup`, `principal_outbound_dedup`, `principal_approvals`, `principal_conversation_seeds`, `principal_pending_attachments`, `principal_chat_turns`, `principal_chat_summaries`, `principal_approval_seq`, `HNSW` + `pgroonga` indexes).
- **`mypai-principal-gateway` (`127.0.0.1:22085`, ~65 MiB RSS, zero new venvs):**
  - Runs as a sandboxed sidecar inside `mypai.service` alongside Pulse (`:31337`).
  - Secrets injected cleanly via host-side `mypai-secrets.service` (`Type=oneshot` → `0600` RAM-only `%t/sandbox-ctl/mypai.env` → `EnvironmentFile=`, never touching disk and never exposing KeePassXC inside the sandbox). Gateway strips `-u GH_TOKEN -u HF_TOKEN`.
  - KeePassXC entries (uniform all-`password` scheme under group `mypai`, user `mypai`; zero raw secrets in git):
    - `general.secrets.GH_TOKEN`: `kpxc://mypai/mypai@github.com`
    - `general.secrets.HF_TOKEN`: `kpxc://mypai/mypai@huggingface.co`
    - `general.secrets.PRINCIPAL_GATEWAY_TOKEN`: `kpxc://mypai/mypai@principal-gateway.localhost`
    - `service.secrets.SIGNAL_OWNER_UUID`: `kpxc://mypai/mypai@principal-signal-owner.localhost`
  - Signal account (`+436701950714`) auto-discovered from `GET :20889/v1/accounts` (multi-account `signal-cli.service`, no hardcoded phone number).
  - Full 7-level deterministic inbound router (Reactions → Quotes/Questions → Slash commands → Optional bare single-approval with `risk='high'` guard → Whisper `:20090` voice STT → 5 s attachment grace + `~/agent-shared/inbox/signal/` staging → 2.5 s/8 s coalescer + in-flight `👀` `steer`), atomic SQL single-winner approvals (`LISTEN principal_approval_resolved` + 3× async webhook + 10 s TTL reaper), fail-closed Bearer auth.
- **MCP Spine (3 Arch-Python Stdio Servers, 18 Tools Total — Verified Live):**
  1. `local-media-mcp` (5 tools): verified live `list_media_models`, `embed_text`, and `speak_text` (Kokoro) → `transcribe_audio` (Whisper) roundtrip.
  2. `peers-mcp` (8 tools): readable `<pid>/antigravity-bridge` mesh identity; verified symmetric two-way `daemon.sock` messaging with live `lifeos` terminal.
  3. `lifeos-principal-mcp` (5 tools): `principal_gateway_health`, `principal_notify`, `principal_ask_approval`, `principal_list_approvals`, `principal_start_conversation` + `bin/principal-notify` CLI; verified live Signal notification + 👍 reaction resolving `[AP-31]` (`resolved_by: "signal:reaction"`).
- **Bidirectional Terminal ↔ Signal Approvals:**
  - [OmpHooksBridge.ts](../omp/agent/extensions/OmpHooksBridge.ts) escalates headless `PreToolUse` `ask` and mirrors interactive `tool_approval_requested` non-blockingly via `ctx.resolveToolApproval(approvalId, "once" | "deny")` (`omp >= 19.4.3`, `#21356`).
- **Host Tooling Hardening (`submodules/agents-shared`):**
  - `sandbox-ctl`: host `*-secrets.service` oneshot loader + `secret-export`.
  - `kpxc-secret` (`v2.0.0`): rewritten in stdlib Python 3, aligned with `~/.config/sandbox-ctl/git-credential-keepassxc`, added `add`/`set` with `--generate`.
  - `signal-ctl`: fixed `relink` QR overlap (`systemd-run --pipe`).

---

## 3. Starting Phase 3 (`Dagu` Workflow Engine `:22080`) in a Fresh Session

See [docs/mypai-implementation-plan.md](mypai-implementation-plan.md#phase-3--dagu-workflow-engine-22080) and [docs/mypai-architecture.md §6](mypai-architecture.md#6-phase-3--dagu-workflow-engine-22080):

1. **Install & supervise `dagu`** (~30 MiB Go single binary, `dagu.service` on `127.0.0.1:22080`, canonical DAGs in `workflows/dagu/` synced to `~/.config/dagu/dags/`).
2. **Register Dagu's built-in MCP server** (`dagu_read`, `dagu_change`, `dagu_execute`) in both `omp/agent/mcp.json` and `gemini/config/mcp_config.json`.
3. **Wire `WorkflowTrigger` in [src/mypai/gateway/backends.py](../src/mypai/gateway/backends.py)** to Dagu's HTTP API so `/workflow <name>` (alias `/run <name>`) works live from Signal.
4. **Ship starter production DAGs:**
   - Multimodal `:21080` pipeline (Whisper → Strata `concurrency=1` queue → Kokoro / `principal-notify`).
   - Hybrid `omp` + `agy` coding pipeline with a **Dagu Human Approval Gate** calling `POST :22085/v1/approvals` (`mode: "async"`).
   - Scheduled digest calling `POST :22085/v1/conversations/start`.
