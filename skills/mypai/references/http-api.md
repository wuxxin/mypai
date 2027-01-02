# MyPAI Raw HTTP API Reference (Milestone 22)

On-demand reference for raw `curl` calls and endpoint inventories behind the unified role-gated `mypai` MCP server (`bin/mypai-mcp`, 35 tools) in [../SKILL.md](../SKILL.md). Prefer native `mypai` MCP tools whenever available.

All local services bind loopback `127.0.0.1`. For Signal/Desktop links, ALWAYS use `http://127.0.0.1:<port>/...`.

## Auth Matrix (Fail-Closed, 6 Role-Bound Tokens)

| Surface | Auth Requirement | Notes |
| :--- | :--- | :--- |
| `GET /health` | Public | DB + Signal SSE + chat state liveness. |
| `/v1/*`, `/internal/*` | `Authorization: Bearer $MYPAI_GATEWAY_TOKEN` | 6 role-bound Gateway tokens (`token:admin`, `token:coordinator`, `token:peer`, `token:limited`, `token:dagu-internal`, `token:desktop-bridge`). Server derives role strictly from constant-time SHA-256 verification against `principal_role_tokens`; zero client role headers trusted. `/internal/*` requires `token:dagu-internal` or `token:desktop-bridge`. |
| `GET /v1/mcp/capabilities` | `Authorization: Bearer $MYPAI_GATEWAY_TOKEN` | Returns the caller's verified role and dynamic tool allowlist (`?ephemeral=1` strips non-ephemeral tools for `AGY_EPHEMERAL=1`; `admin`: 35, `coordinator`: 33, `peer`: 27, `dagu-internal`: 20, `limited`: 9). |
| `/v1/system/{upgrade,restart}` | `Authorization: Bearer $MYPAI_GATEWAY_TOKEN` (`token:admin`) | Triggers host preflight + SHA-256 `preflight_digest` + `HIGH-RISK` principal approval. Non-admin tokens rejected (`403`). |
| `/v1/privileged/run`, `/internal/privileged/run` | `token:peer`+ / `token:dagu-internal` | Pre-declared profiles (`git-push`, `gh-pr-merge`, `web-task`) -> TOCTOU SHA-256 digest -> `HIGH-RISK` `cc_both` approval -> `sandbox-ctl run --secret`. |
| `/ui/*`, `/dagu/*`, `/pulse/*` | UI session cookie + `X-CSRF-Token` (mutations) + Same-Origin | Bearer receives `401`. `/pulse/*` proxies HTTP, WS, and SSE with server-side `X-Pulse-Token`; `/dagu/*` is the Principal-only Dagu backhatch. |
| `/ui/sessions/live/*`, `/ui/telemetry/turns/{call_id}/requests`, `/ui/telemetry/weekly` | UI session cookie + Same-Origin (strictly read-only) | Bearer receives `401`/`403`; `session:lifeos-ops` traces never cross `/v1/*`. |
| Host bridge & Console callbacks (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) | `Authorization: Bearer $MYPAI_GATEWAY_TOKEN` (`token:desktop-bridge`, `principal_verified=True`) | All other role tokens (`admin`, `coordinator`, `peer`, `limited`, `dagu-internal`) rejected (`403`). |

## Principal Gateway (`http://127.0.0.1:22085`)

### System Upgrade, Restart & Privileged Runs

```bash
# Deploy manifest/code changes and restart affected units (requires token:admin)
curl -sf -X POST http://127.0.0.1:22085/v1/system/upgrade \
  -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"target":"mypai"}'
# Valid targets: mypai | signal | syncthing | local-inference | all

# Restart an allowlisted unit or target (requires token:admin)
curl -sf -X POST http://127.0.0.1:22085/v1/system/restart \
  -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"unit":"mypai-gateway.service"}'

# Request a HIGH-RISK approved privileged ephemeral worker (pre-declared profile only)
curl -sf -X POST http://127.0.0.1:22085/v1/privileged/run \
  -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"profile":"git-push","args":["origin","main"],"reason":"Push verified release"}'
```

Allowlisted restart units: `mypai.target`, `mypai-{io,core,workflows}.target`, `mypai-{gateway,pulse,dagu,dagu-local,dagu-cron,desktop-bridge,console,dbus-secrets-proxy,signal-cli}.service`, `syncthing.service`, `local-inference.target`, `local-{router,chat-strata,tiny,embedding,fim,stt,tts,rerank,image}.service`.

### MCP Control-Plane Bridge (`/v1/mcp/*`, `/v1/peers/*`, `/v1/media/*`, `/v1/workflows/*`)

- `GET /v1/mcp/capabilities[?ephemeral=1]` — server-computed role-gated tool allowlist for `bin/mypai-mcp`.
- **Peers (`GatewayMeshHub`):** `GET /v1/peers/policy`, `GET /v1/peers`, `POST /v1/peers/send`, `GET /v1/peers/inbox`, `POST /v1/peers/{start,abort,stop}` (lifecycle mutations require `token:admin` or `token:coordinator`).
- **Media, Documents & Host Audio:** `GET /v1/media/models`, `POST /v1/media/{stt,tts,embedding,image,extract-document}`, `POST /v1/media/desktop-sound` (`coordinator`/`admin`), `POST /v1/media/desktop-banner` (`coordinator`/`admin`; GNOME `Bauchbinde` lower-third insert), `POST /v1/media/mpris` (`coordinator`/`admin`; actions `play_pause|play|pause|next|previous|status|rescan|players|select_player|launch_default`).
- **Gateway-Fronted Workflows (Dagu):** `GET /v1/workflows/dags` (25 canonical DAGs), `POST /v1/workflows/{read,change,execute,watch}` (enforces token role and fail-closed cloud privacy guard; `change` requires `coordinator`/`admin`).

### Inspection, Host & Devices

- `GET /health` — gateway DB, Signal SSE, chat state, headless `agy` probe.
- `GET /v1/overview` — control-plane snapshot (daemons, presence, non-PII `pim` summary, `active_runs`, unified `turns` + `finished_agents`, `board`, `host.mobile_devices`).
- `GET /v1/mypai[?target=local-inference|all]` — host systemd units.
- `GET /v1/proc[?slice=local-inference|all]` — slice cgroup process trees.
- `GET /v1/inference-host` — pure-`sysfs` GPU VRAM/temp/S3 status.
- `GET /v1/devices` — GSConnect mobile telemetry (telephony state uses explicit active-call tokens only; stale `IN CALL` auto-cleared).
- `POST /v1/devices/{device_id}/action` (`token:admin` | `token:coordinator` | `token:desktop-bridge`; `403` otherwise) — `DeviceActionRequest`:
  - `action` (required): `ping | ring | share_url | share_text | share_file | media_pause`.
  - Conditional fields (`422` if omitted/invalid): `share_url` requires valid `http://` or `https://` `url` (`<= 2048` chars); `share_text` requires non-empty `text` (`<= 4096` chars); `share_file` requires `file_path` (`<= 1024` chars) or `attachment_id` (`<= 128` chars).

### Presence & 4-Mode Routing

- `GET /v1/presence` — current `PresenceSnapshot` (`routing_mode`, `last_interaction_surface` `webui|console|signal`, `messenger_silent_hours.{active,next_change_at}`, `desktop_music`, `mic_recording`).
- `POST /v1/presence/routing` (`token:admin` | `token:coordinator` | `token:desktop-bridge`) — set explicit routing mode:

```bash
curl -sf -X POST http://127.0.0.1:22085/v1/presence/routing \
  -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"mode":"mobile"}'
# Valid modes: auto | desktop | mobile | dnd
```

- `POST /ui/presence/routing` (UI cookie + `X-CSRF-Token`) — WebUI `HostPanel` routing switcher with identical `{"mode": "auto"|"desktop"|"mobile"|"dnd"}` contract.
- `POST /v1/presence/dnd` — delegates cleanly to `routing_mode = "dnd" | "auto"`.
- `POST /v1/presence/desktop`, `POST /v1/presence/mobile` — `token:desktop-bridge` presence heartbeats.

### Principal I/O, PIM Summary & Bio-Feedback

- `GET /v1/attention` — unified Principal Inbox payload (`approvals`, `asks`, Work Board gates, unread `normal`/`urgent` informs).
- `GET/POST /v1/informs`, `GET/DELETE /v1/informs/{inform_id}`, `POST /v1/informs/{inform_id}/{read,react}` — `InformCreateRequest` (`422` gotchas):
  - **Non-empty content invariant:** MUST supply at least one of non-blank `body`, non-blank `voice_text`, non-empty `attachments`, or `ui_surface` (`title` alone is rejected with `422`).
  - `tier`: `work_complete | alert | info` (default `info`); `urgency`: optional `low | normal | urgent` (defaults to `low` for `info`/`work_complete`, `urgent` for `alert`).
  - `interaction_mode`: `none | confirm | reactions` (default `none`) — when `interaction_mode="reactions"`, non-empty `reaction_actions` is **required** (`422` otherwise; action `type`: `ack | session | workflow | callback`).
  - `target_channel`: `auto | messenger | desktop` (default `auto`); `on_unread_timeout`: `callback | escalate_messenger | noop` (default `noop`; `callback` requires `unread_timeout_seconds` `5..604800` + `unread_timeout_action`; `escalate_messenger` requires `unread_timeout_seconds`); `idempotency_key` (or `Idempotency-Key` header).
- `GET/POST /v1/approvals`, `GET/DELETE /v1/approvals/{approval_id}`, `GET /v1/approvals/{approval_id}/plan`, `POST /v1/approvals/{approval_id}/resolve` (`token:desktop-bridge`) — `ApprovalCreateRequest` (`422` gotchas):
  - **Required:** non-empty `title` and `summary`.
  - `risk`: `normal | high` (default `normal`) — **no `low` or `medium`** (contrast with Work Board `risk_level: low | high`); `risk="high"` always enforces effective `urgency="urgent"`.
  - `urgency`: optional `low | normal | urgent` (defaults to `normal` for `risk="normal"`); `mode`: `wait | async` (default `wait`; `200` on resolution/wait, `202` when pending in `async`); `ttl_seconds`: optional `5..86400`; `target_channel`: `auto | messenger | desktop` (default `auto`); `callback_url`: optional `dagu://<dag>/<run>/<step>` or loopback `http://` (`127.0.0.1`, `localhost`, `::1`); `idempotency_key` (or `Idempotency-Key` header).
- `GET/POST /v1/asks`, `GET/DELETE /v1/asks/{ask_id}`, `POST /v1/asks/{ask_id}/answer` (`token:desktop-bridge`).
- `POST /v1/reactions`, `POST /v1/attachments`, `GET /v1/attachments/{attachment_id}`, `POST /v1/voice-notes`.
- `GET /v1/pim/summary` — non-PII counts/status only (`configured`, `stale`, `today_event_count`, `unread_count`, `in_meeting`, `next_event_in_minutes`). Full Agenda/Inbox is cookie-only `GET /ui/pim`.
- `GET /v1/biofeedback/summary` — non-PII `(Bio)-Feedback` status; `POST /v1/biofeedback/checkin` — trigger an on-demand `(Bio)-Feedback` `AK-` A2UI check-in card; `POST /v1/biofeedback/log` — `0`-LLM log to `body.jsonl` returning **strictly non-PII `summary`** (full `snapshot` is cookie-only on `POST /ui/biofeedback/log`).
- `POST /v1/desktop/dismissed`, `POST /v1/ui/tickets` — `token:desktop-bridge` host endpoints (used by `mypai-desktop-bridge` and `mypai-console`).

### Work Board (`/v1/board/*` & `/internal/board/*`)

- `GET /v1/board/cards`, `POST /v1/board/cards`, `GET /v1/board/summary`, `GET /v1/board/validity-calibration`, `POST /v1/board/reorder`.
- `GET/PATCH/DELETE /v1/board/cards/{card_id}`.
- Lifecycle actions (`POST`): `promote`, `approve-plan`, `ship`, `request-changes`, `replan`, `park`, `resume`, `privacy-scope`, `merge`.
- Read artifacts & telemetry (`GET`): `plan`, `artifacts`, `artifacts/{name:path}`, `run`, `evidence`, `evidence/{pack_id}`, `evidence/{pack_id}/diff.html`, `events`.
- Stage callbacks & zero-polling wakes (internal): `POST /internal/board/cards/{card_id}/authorize-stage`, `POST /internal/board/cards/{card_id}/stage-complete`, `POST /internal/board/wake`, `POST /internal/workflows/hitl/wake`.

#### Work Board Quick Reference

`mypai board` (`src/mypai/cli/board_stage.py`) handles stage transitions, summaries, and listing (`summary`, `authorize`, `complete`, `intake`, `plan`, `build`, `verify-deterministic`, `verify-audit`, `ship`, `list-ideas`, `dedup-ideas`, `verify-all`) — it does **not** create cards. Prefer MCP `board_create` first, or use this 1-shot `curl` against `POST /v1/board/cards`:

```bash
curl -sf -X POST http://127.0.0.1:22085/v1/board/cards \
  -H "Authorization: Bearer ${MYPAI_GATEWAY_TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: card-example-001" \
  -d '{
    "title": "Add health badge to top bar",
    "description": "Display Gateway probe status in the desktop panel.",
    "privacy_scope": "non_private",
    "status": "ideas",
    "risk_level": "low",
    "priority": 100,
    "source": "principal",
    "repo_path": "~/mypai",
    "metadata": {"area": "ui"}
  }'
```

`BoardCardCreateRequest` (`POST /v1/board/cards`) field contract:

| Field | Type | Required / Default | Allowed Values & Constraints |
| :--- | :--- | :--- | :--- |
| `title` | `string` | **required** | `1..240` chars, non-blank (trimmed). |
| `description` | `string` | **required** | `1..20000` chars, non-blank (trimmed). NEVER pass `summary`. |
| `privacy_scope` | `enum` | default `private_required` | `private_required \| non_private` — explicitly pass `non_private` for cloud lanes (`WorkRedact` scrubs PII/secrets/private paths). |
| `risk_level` | `enum` | default `low` | `low \| high` ONLY — no `medium` or `normal` (contrast with `POST /v1/approvals` `risk`: `normal \| high`). |
| `status` | `enum` | default `ideas` | `ideas \| backlog`. |
| `source` | `enum` | default `principal` | `principal \| lifeos`. |
| `priority` | `int` | default `100` | `0..10000`. |
| `stage_routes` | `object \| null` | default `null` | Optional `{intake,plan,build,verify,ship}: {lane: LOCAL\|CLOUD, runner: lifeos-local\|omp-cloud\|agy}`; `intake`/`ship` always `LOCAL/lifeos-local`; `private_required` forbids `CLOUD`. |
| `repo_path` | `string \| null` | default `null` | `<= 1024` chars (blank normalized to `null`). |
| `idempotency_key` | `string \| null` | default `null` | `<= 256` chars; also read from the `Idempotency-Key` HTTP header when omitted from JSON body. |
| `metadata` | `object` | default `{}` | Arbitrary JSON object. |

#### Work Board Mutations (422-Prone Contracts)

- `PATCH /v1/board/cards/{card_id}` (`BoardCardPatchRequest`): optional `title` (`1..240`), `description` (`1..20000`), `priority` (`0..10000`), `risk_level` (`low | high`), `repo_path` (`<= 1024`), `metadata` (`object`).
- `POST /v1/board/cards/{card_id}/promote` (`BoardPromoteRequest`, empty body allowed): optional `privacy_scope` (`non_private | private_required`), `stage_routes`, `priority` (`0..10000`), `confirm_downgrade` (`bool`, default `false`).
- `POST /v1/board/cards/{card_id}/request-changes` (`BoardRequestChangesRequest`): **required** non-blank `feedback` (`1..10000` chars), `kind` (`adjust | extend | replan`, default `adjust`), `skip_replan` (`bool`, default `false`), `mode` (`fresh | extend`, default `fresh`, used when `kind="replan"`).
- `POST /v1/board/cards/{card_id}/replan` (`BoardReplanRequest`, empty body allowed): `mode` (`fresh | extend`, default `fresh`), optional `note` (`<= 4000` chars); accepted from `planned`, `review`, and `approved_to_ship`.
- `POST /v1/board/cards/{card_id}/verify-applicable` (`BoardVerifyApplicableRequest`, empty body allowed) & `POST /v1/board/verify-all` (`BoardVerifyAllRequest`, empty body allowed): deterministic pre-check + read-only `policy-judge` applicability gate (`valid | partially_valid | obsolete`).
- `POST /v1/board/cards/{card_id}/park` (`BoardParkRequest`, empty body allowed): `reason` (`someday | blocked | paused-in-review | obsolete`, default `someday`), optional `note` (`<= 2000` chars).
- `POST /v1/board/cards/{card_id}/privacy-scope` (`BoardPrivacyScopeUpdateRequest`): **required** `privacy_scope` (`non_private | private_required`), optional `stage_routes`, `confirm_downgrade` (`bool`, default `false`).
- `POST /v1/board/cards/{card_id}/merge` (`BoardMergeRequest`): **required** non-blank `source_id` (`1..128` chars; merges `source_id` into path `{card_id}` in the same non-active lane; optional `swap` `bool`, default `false`, swaps target/source before merging; `409` on `private_required -> non_private`).
- `POST /v1/board/reorder` (`BoardReorderRequest`): **required** `ordered_ids` (`list[str]`, `1..200` items).

### Turn Telemetry, Sessions, Unified Chat & Cookie-Only WebUI / Proxies

- `GET /v1/telemetry/turns[?limit=50&source=...&parent_call_id=...&root_session_class=...&since=ISO8601]` — query durable `principal_turn_telemetry` (`CL-<uuidv7>`).
- `GET /v1/telemetry/tree/{call_id}` & `GET /v1/telemetry/roi` — recursive Call-Tree (`WITH RECURSIVE` + router join) and Hook & Guard ROI (`omp v19.9.1` `get_context_breakdown`).
- `POST /v1/telemetry/turns` — upsert numeric counters and non-secret metadata (`call_id`, `parent_call_id`, `caller_type`, `session_id`, `title`, `harness_call`, `session_size_bytes`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `duration_ms`, `resolved_model`, `cost_usd`, `status`). NEVER send raw prompts or private text.
- `GET /v1/sessions`, `GET /v1/sessions/{name}`, `POST /v1/sessions/{name}/{start,stop,send,abort}`, `GET /v1/sessions/{name}/turns`, `GET /v1/sessions/{name}/turns/{turn_id}` — named sessions (`principal-chat`, `lifeos-ops`, `agy-ops`; formal `SessionLifecycleState` + `SessionStallWatchdog`; `send` returns `202 Accepted` on timeout without aborting; `start`/`stop`/`abort` require `token:admin` or `token:coordinator`):
  - `POST /v1/sessions/{name}/send` (`SessionSendRequest`): **required** non-empty `message`, `mode` (`prompt | steer | follow_up`, default `prompt`), `wait_reply` (`bool`, default `true`), `timeout_seconds` (`int` `5..1800`, default `120`), optional `sender` (`<= 160` chars; also read from `X-MyPAI-Peer-Sender`).
  - **422 / 403 gotchas:** timeout field is `timeout_seconds` (`5..1800`) on `/v1/sessions/{name}/send` vs. `timeout_s` (default `60`) on `POST /v1/peers/send` (and MCP `send_peer`). Any `sender` (body or `X-MyPAI-Peer-Sender`) with reserved prefix `principal:` is rejected with HTTP `403` unless authenticated with `token:desktop-bridge` (`principal_verified=True`).
- `GET/POST /v1/chat/turns`, `POST /v1/chat/starters` (`ConversationStarter` with `2h` inactivity continuity, `preferred_if_unsure`, DND/silent-hours respect), `GET /v1/chat/stream`, `GET /v1/chat/commands` — Principal Chat turns (canonical `source_channel`: `webui | console | signal`, `kind`: `chat|slash_command|starter|action_resolution|inform_ack|media_inbound`), proactive starters, stream, and slash command catalog.
- **Cookie-only WebUI routes & single-origin proxies** (Bearer returns `401`/`403`):
  - `GET /ui/telemetry/summary`, `GET /ui/telemetry/turns/{call_id}/requests`, `GET /ui/telemetry/tree/{call_id}`, `GET /ui/telemetry/roi` — KPI pricing, linked `local-router` HTTP sub-calls, recursive Call-Tree, and Hook/Guard ROI.
  - `GET /ui/telemetry/weekly?weeks=1..104` — 2-year ISO-week (`Mo–So`, `Europe/Berlin`) Gateway + fail-soft `local-router` rollup series for `#/sessions` (incl. `anomalies` & `by_root_session_class`).
  - `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` — live Dagu run status and step stdout/stderr tail (zero stop/retry/approve controls).
  - `GET /ui/sessions/live/rpc/{session_name}` — bounded `redact_trace_preview()`-scrubbed live RPC thinking/tool trace (paired with SSE topic `"session_live"`; zero input/abort/send controls).
  - `POST /ui/sessions/steer`, `POST /ui/sessions/abort`, `POST /ui/host/media`, `GET/PATCH /ui/preferences` (unified Gateway + host GSettings/Console preferences incl. `friction_capture_enabled`), `POST /ui/biofeedback/{checkin,log}` (`log` returns full `snapshot`), `POST /ui/voice-notes`, `POST /ui/board/{reorder,verify-all}`, `POST /ui/board/cards/{card_id}/{verify-applicable,replan,merge}` — CSRF-protected WebUI mutations.
  - `GET /ui/overview`, `GET /ui/attention`, `GET /ui/pim`, `GET /ui/biofeedback`, `GET /ui/events` (SSE), `WS /ui/voice/realtime`.
  - `/pulse/*` (HTTP + WS + SSE reverse proxy to `:31337` with server-side `X-Pulse-Token`, forced `Host: 127.0.0.1:31337`, stripped forwarding headers, `120s` idle timeout) and `/dagu/*` (Principal-only Dagu backhatch).

## Local Inference Router (`http://127.0.0.1:21080`)

Pass `X-MyPAI-Call-Id` and optional `X-MyPAI-Parent-Call-Id` (ASCII `^[A-Za-z0-9._:-]+$`, `<= 128` chars) on proxied inference requests to correlate sub-calls in router SQLite `request_events` with Gateway `principal_turn_telemetry`.

- `GET /health` — router and backend health probe.
- `GET /ui` (alias `/routing/ui`) — SSE-driven hierarchical `model → |_ agent` usage console (pauses when tab is hidden).
- `GET /v1/usage` (alias `/usage`) — aggregated usage by model and agent.
- `GET /v1/usage/weekly?weeks=1..104` — 2-year ISO-week (`Mo–So`, `Europe/Berlin`) `weekly_aggregates` series.
- `GET /v1/usage/requests?call_id=<id>&service=<svc>&exclude_service=<svc>&limit=<n>` — correlated sub-request rows (`limit` capped at `1000`; latency, `tok/s`, HTTP status, resolved physical model).
- `GET /v1/usage/audit[?service=...&exclude_service=...&limit=...]` — `unknown_client_calls` and recent error breakdowns by status/model/agent.
- `GET /v1/metrics` (alias `/metrics`), `GET /v1/props`, `GET /v1/status`, `GET /v1/events` (SSE).
- `POST /v1/chat/completions`, `POST /v1/completions`, `POST /infill` (`429` fast-shed when FIM queue saturated), `POST /v1/embeddings`, `POST /v1/rerank`.
- `POST /v1/audio/dictations` — `sherpa-onnx` `:20090` STT → `tiny` `:20081` cleanup (used by `Ctrl + Alt + Space` host dictation).
- `POST /v1/audio/transcriptions`, `POST /v1/audio/speech`, `GET /v1/audio/voices`, `POST /v1/audio/voices/combine`.
- `POST /v1/images/generations`.
