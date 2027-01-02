---
name: local-pim
description: Local-only access to the principal's mail, calendar, and contacts via Principal Gateway sole PIM vault (`/v1/pim/*`, `mypai pim` CLI, and unified `mypai` MCP `pim_*` tools).
---

# Local-Only PIM Skill (`local-pim`)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Local-only confinement:** Use ONLY from local harnesses (`local-lifeos`, `session:lifeos-ops`, `session:principal-chat`, `mypai-dagu-local`, `mypai-dagu-cron`). NEVER copy this skill to shared `skills/` or leak bulk PIM contents to cloud peers.
- **Gateway sole PIM vault:** `mypai-gateway` (`PimService`) is the **sole** holder of IMAP/CalDAV/CardDAV credentials (`?kpxc://` `PIM_{IMAP,CALDAV,CARDDAV}_PASSWORD` in `mypai.yml` `services.mypai-gateway.secrets`). NEVER invoke raw mail/calendar CLIs or read external `~/.config/{himalaya,pimsync,khal,khard}` files.
- **Zero destructive operations:** Gateway PIM API has zero SMTP send, zero IMAP `EXPUNGE`, and zero CalDAV/CardDAV delete endpoints. Mutations are limited to reversible actions (IMAP flag/move, calendar event create/update, contact create/update).
- **Zero LLM polling:** NEVER schedule an LLM to poll PIM; `pim-sync-local.yaml` refreshes Gateway PIM cache deterministically on `cron-local`.
</critical>

## Zero-LLM Ingestion & Gateway Architecture

- **Deterministic background sync:** `pim-sync-local.yaml` runs on `mypai-dagu-cron` (`cron-local` queue, zero LLM calls) invoking `mypai pim sync --json` against `POST /v1/pim/sync` so Principal Gateway refreshes its Postgres/in-memory cache cleanly.
- **Gateway `PimService`, ritual briefings & quiet presence:** Principal Gateway serves full Agenda/Inbox strictly on UI-cookie `GET /ui/pim` (`#/pim`) and local-only Bearer `/v1/pim/*` (all cloud tokens `token:admin-cloud`, `token:peer-cloud`, `token:limited` receive HTTP `403`). `GET /v1/pim/summary` exposes non-PII counts/status (`configured`, `stale`, `today_event_count`, `unread_count`, `in_meeting`, `next_event_in_minutes`), cancelled/free events are filtered out of `in_meeting_quiet_presence`, and `build_ritual_pim_context()` renders zero-LLM today/tomorrow busy agendas + unread mail envelopes (zero raw bodies) for `morning-brief` / `evening-review` (`POST /v1/chat/starters`).
- **On-demand lookup & diagnostics:** Prefer unified `mypai` MCP `pim_*` tools (`pim_status`, `pim_mail_list`, `pim_mail_read`, `pim_mail_search`, `pim_calendar_list`, `pim_calendar_search`, `pim_contacts_search`, `pim_sync`) or `mypai pim` CLI. Run `mypai pim doctor` to diagnose degraded/unconfigured PIM domains.
- **Cloud-peer boundary:** Cloud harnesses (`antigravity-gui`, `headless-agy`) have `~/agent-private/lifeos` kernel-unmounted and receive `403` on `/v1/pim/*`; they delegate scoped PIM queries to `session:lifeos-ops` via `mypai` MCP `send_peer`.

## Privacy & Confinement Rules

- **Declarative config SSOT:** PIM endpoints/accounts live under `pim:` in `config/gateway.yml` (`~/.config/mypai/gateway.yml`). Never fabricate fallback defaults when `configured: false`.
- **Secrets confinement:** `PIM_IMAP_PASSWORD`, `PIM_CALDAV_PASSWORD`, and `PIM_CARDDAV_PASSWORD` exist **exclusively** in `mypai-gateway` memory via `?kpxc://`. NEVER log, echo, write to disk, or return secret values.
- **Cloud-peer minimization:** When answering a `[peer:<caller>]` request from a cloud harness, return ONLY the minimal task-scoped summary (e.g. today's meeting times or a specific confirmation) — NEVER dump full mailboxes, raw headers, contact directories, or bulk PIM JSON.
- **Unread preservation:** Mail listing and reading preserve IMAP `\Seen` / unread state unless explicitly flagged via `mypai pim mail flag`.

## Explicit Unconfigured Check

```bash
mypai pim status --json
mypai pim doctor --json
```

`configured: false` (or a specific domain under `domains.{mail,calendar,contacts}.configured` is `false`)? State clearly that the PIM domain is not configured in `config/gateway.yml` — NEVER guess or fabricate events/messages.

## CLI Reference (`mypai pim`)

```bash
# Status, summary, recap & sync (0 LLM)
mypai pim status --json
mypai pim summary --json
mypai pim recap --json
mypai pim sync --json

# Calendar (Gateway CalDAV backend)
mypai pim cal today --json
mypai pim cal week --json
mypai pim cal list --days 14 --json
mypai pim cal search "Dentist" --json

# Mail (Gateway IMAP backend, unread flags preserved)
mypai pim mail list --limit 10 --json
mypai pim mail list --account work --folder INBOX --limit 10 --json
mypai pim mail search "invoice" --limit 10 --json
mypai pim mail read <MESSAGE_ID> --json

# Contacts (Gateway CardDAV backend)
mypai pim contacts search "Alice" --json
```
