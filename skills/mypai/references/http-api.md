# MyPAI Raw HTTP API Reference

On-demand reference for raw `curl` calls and endpoint inventories behind the 4-server MCP spine in [../SKILL.md](../SKILL.md). Prefer native MCP tools (`principal`, `peers`, `workflow`, `local-tools`) whenever available.

All local services bind loopback `127.0.0.1`. For Signal/Desktop links, ALWAYS use `http://127.0.0.1:<port>/...`.

## Auth Matrix (Fail-Closed)

| Surface | Auth Requirement | Notes |
| :--- | :--- | :--- |
| `GET /health` | Public | DB + Signal SSE + chat state liveness. |
| `/v1/*`, `/internal/board/*` | `Authorization: Bearer $PRINCIPAL_GATEWAY_TOKEN` | Standard agent/CLI routes. |
| `/v1/system/{upgrade,restart}` | Bearer + `X-MyPAI-Peers-Role: admin` | Triggers host preflight + SHA-256 `preflight_digest` + `HIGH-RISK` principal approval. |
| `/ui/*`, `/dagu/*` | UI session cookie + `X-CSRF-Token` (mutations) + Same-Origin | Bearer receives `401`. |
| `/ui/sessions/live/*`, `/ui/telemetry/turns/{call_id}/requests` | UI session cookie + Same-Origin (strictly read-only) | Bearer receives `401`/`403`; `session:lifeos-ops` traces never cross `/v1/*`. |
| Bridge callbacks (`/v1/approvals/{id}/resolve`, `/v1/asks/{id}/answer`, `/v1/presence/{desktop,mobile}`, `/v1/desktop/dismissed`, `/v1/ui/tickets`) | Host-only `0600` `callback.token` | `PRINCIPAL_GATEWAY_TOKEN` rejected (`403`). |

## Principal Gateway (`http://127.0.0.1:22085`)

### System Upgrade & Restart

```bash
# Deploy manifest/code changes and restart affected units
curl -sf -X POST http://127.0.0.1:22085/v1/system/upgrade \
  -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  -H "X-MyPAI-Peers-Role: admin" \
  -H "Content-Type: application/json" \
  -d '{"target":"mypai"}'
# Valid targets: mypai | signal | syncthing | local-inference | all

# Restart an allowlisted unit or target
curl -sf -X POST http://127.0.0.1:22085/v1/system/restart \
  -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  -H "X-MyPAI-Peers-Role: admin" \
  -H "Content-Type: application/json" \
  -d '{"unit":"mypai-gateway.service"}'
```

Allowlisted restart units: `mypai.target`, `mypai-{io,core,workflows}.target`, `mypai-{gateway,pulse,dagu,dagu-local,dagu-cron,desktop-bridge,dbus-secrets-proxy,signal-cli}.service`, `syncthing.service`, `local-inference.target`, `local-{router,chat-strata,tiny,embedding,fim,stt,tts,rerank,image}.service`.

### Inspection, Host & Devices

- `GET /health` — gateway DB, Signal SSE, chat state, headless `agy` probe.
- `GET /v1/overview` — control-plane snapshot (daemons, presence, non-PII `pim` summary, `active_runs`, unified `turns` + `finished_agents`, `board`, `host.mobile_devices`).
- `GET /v1/mypai[?target=local-inference|all]` — host systemd units.
- `GET /v1/proc[?slice=local-inference|all]` — slice cgroup process trees.
- `GET /v1/inference-host` — pure-`sysfs` GPU VRAM/temp/S3 status.
- `GET /v1/devices` — GSConnect mobile telemetry (telephony state uses explicit active-call tokens only).
- `POST /v1/devices/{device_id}/action` (`admin|coordinator`) — `{"action": "ping"|"ring"|"share_url"|"share_text"|"share_file"|"media_pause", ...}`.
- `GET /v1/workflows/dags` — read-only Dagu DAG listing (21 DAGs).

### Presence & 4-Mode Routing

- `GET /v1/presence` — current presence snapshot including `routing_mode` (`auto | desktop | mobile | dnd`).
- `POST /v1/presence/routing` (Bearer or `callback.token`) — set explicit routing mode:

```bash
curl -sf -X POST http://127.0.0.1:22085/v1/presence/routing \
  -H "Authorization: Bearer ${PRINCIPAL_GATEWAY_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"mode":"mobile"}'
# Valid modes: auto | desktop | mobile | dnd
```

- `POST /ui/presence/routing` (UI cookie + `X-CSRF-Token`) — WebUI header popover switcher with identical `{"mode": "auto"|"desktop"|"mobile"|"dnd"}` contract.
- `POST /v1/presence/dnd` — delegates cleanly to `routing_mode = "dnd" | "auto"`.
- `POST /v1/presence/desktop`, `POST /v1/presence/mobile` — bridge-only `callback.token` presence heartbeats.

### Principal I/O & PIM Summary

- `GET /v1/attention` — unified Principal Inbox payload (`approvals`, `asks`, Work Board gates, unread `normal`/`urgent` informs).
- `GET/POST /v1/informs`, `GET/DELETE /v1/informs/{inform_id}`, `POST /v1/informs/{inform_id}/{read,react}`.
- `GET/POST /v1/approvals`, `GET/DELETE /v1/approvals/{approval_id}`, `GET /v1/approvals/{approval_id}/plan`, `POST /v1/approvals/{approval_id}/resolve` (`callback.token`).
- `GET/POST /v1/asks`, `GET/DELETE /v1/asks/{ask_id}`, `POST /v1/asks/{ask_id}/answer` (`callback.token`).
- `POST /v1/reactions`, `POST /v1/attachments`, `GET /v1/attachments/{attachment_id}`.
- `GET /v1/pim/summary` — non-PII counts/status only (`configured`, `stale`, `today_event_count`, `unread_count`, `in_meeting`, `next_event_in_minutes`). Full Agenda/Inbox is cookie-only `GET /ui/pim`.
- `POST /v1/desktop/dismissed`, `POST /v1/ui/tickets` — bridge-only `callback.token`.

### Work Board (`/v1/board/*` & `/internal/board/*`)

- `GET /v1/board/cards`, `POST /v1/board/cards`, `GET /v1/board/summary`, `GET /v1/board/validity-calibration`, `POST /v1/board/reorder`.
- `GET/PATCH/DELETE /v1/board/cards/{card_id}`.
- Lifecycle actions (`POST`): `promote`, `approve-plan`, `ship`, `request-changes`, `replan`, `park`, `resume`, `privacy-scope`, `merge`.
- Read artifacts & telemetry (`GET`): `plan`, `artifacts`, `artifacts/{name:path}`, `run`, `evidence`, `evidence/{pack_id}`, `evidence/{pack_id}/diff.html`, `events`.
- Stage callbacks (internal): `POST /internal/board/cards/{card_id}/authorize-stage`, `POST /internal/board/cards/{card_id}/stage-complete`.

### Turn Telemetry, Sessions, Chat & Cookie-Only Live Views

- `GET /v1/telemetry/turns[?limit=50&source=...&parent_call_id=...&since=ISO8601]` — query durable `principal_turn_telemetry` (`CL-<uuidv7>`).
- `POST /v1/telemetry/turns` — upsert numeric counters and non-secret metadata (`call_id`, `parent_call_id`, `caller_type`, `session_id`, `title`, `harness_call`, `session_size_bytes`, `input_tokens`, `cached_input_tokens`, `output_tokens`, `duration_ms`, `resolved_model`, `cost_usd`, `status`). NEVER send raw prompts or private text.
- `GET /v1/sessions`, `GET /v1/sessions/{name}`, `POST /v1/sessions/{name}/{start,stop,send,abort}`, `GET /v1/sessions/{name}/turns`, `GET /v1/sessions/{name}/turns/{turn_id}` — named sessions (`principal-chat`, `lifeos-ops`; `send` returns `202 Accepted` on timeout without aborting).
- `GET/POST /v1/chat/turns`, `GET /v1/chat/stream` — Principal Chat turns and stream.
- **Cookie-only strictly read-only WebUI routes** (Bearer returns `401`/`403`):
  - `GET /ui/telemetry/turns/{call_id}/requests` — drill-down into linked `local-router` HTTP sub-calls.
  - `GET /ui/sessions/live/dagu/{dag_name}/{run_id}` — live Dagu run status and step stdout/stderr tail (zero stop/retry/approve controls).
  - `GET /ui/sessions/live/rpc/{session_name}` — bounded `redact_trace_preview()`-scrubbed live RPC thinking/tool trace (paired with SSE topic `"session_live"`; zero input/abort/send controls).
  - `GET /ui/overview`, `GET /ui/attention`, `GET /ui/pim`, `GET /ui/events` (SSE), `WS /ui/voice/realtime`.

## Local Inference Router (`http://127.0.0.1:21080`)

Pass `X-MyPAI-Call-Id` and optional `X-MyPAI-Parent-Call-Id` (ASCII `^[A-Za-z0-9._:-]+$`, `<= 128` chars) on proxied inference requests to correlate sub-calls in router SQLite `request_events` with Gateway `principal_turn_telemetry`.

- `GET /health` — router and backend health probe.
- `GET /ui` (alias `/routing/ui`) — SSE-driven hierarchical `model → |_ agent` usage console (no redundant `#searchInput` filter box; pauses when tab is hidden).
- `GET /v1/usage` (alias `/usage`) — aggregated usage by model and agent.
- `GET /v1/usage/requests?call_id=<id>&limit=<n>` — correlated sub-request rows (`latency`, `tok/s`, HTTP status, resolved physical model).
- `GET /v1/usage/audit` — `unknown_client_calls` and recent error breakdowns by status/model/agent.
- `GET /v1/metrics` (alias `/metrics`), `GET /v1/props`, `GET /v1/status`, `GET /v1/events` (SSE).
- `POST /v1/chat/completions`, `POST /v1/completions`, `POST /infill`, `POST /v1/embeddings`, `POST /v1/rerank`.
- `POST /v1/audio/dictations` — `sherpa-onnx` `:20090` STT → `tiny` `:20081` cleanup (used by `Ctrl + Alt + Space` host dictation).
- `POST /v1/audio/transcriptions`, `POST /v1/audio/speech`, `GET /v1/audio/voices`, `POST /v1/audio/voices/combine`.
- `POST /v1/images/generations`.
