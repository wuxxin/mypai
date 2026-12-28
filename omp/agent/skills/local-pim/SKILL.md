---
name: local-pim
description: Local-only read-only access to the principal's mail, calendar, and contacts via pre-ingested $LIFEOS_CWD/PIM/state/latest.json and on-demand local-pim CLI confined strictly inside $LIFEOS_CWD/PIM/.
---

# Local-Only PIM Read Skill (`local-pim`)

<system-conventions>
RFC 2119 applies to MUST, REQUIRED, SHOULD, RECOMMENDED, MAY, OPTIONAL. `NEVER` and `AVOID` MUST be interpreted as aliases for `MUST NOT` and `SHOULD NOT` respectively.
</system-conventions>

<critical>
- **Local-only confinement:** Use ONLY from local harnesses with `~/agent-private/lifeos` mounted (`local-lifeos`, `session:lifeos-ops`, `session:principal-chat`, `mypai-dagu-local`, `mypai-dagu-cron`). NEVER copy this skill to shared `skills/` or leak bulk PIM contents to cloud peers.
- **Strict read-only:** NEVER bypass `local-pim` to invoke mutating `himalaya`, `pimsync`, `khal`, or `khard` verbs.
- **Snapshot first, zero LLM polling:** Read `$LIFEOS_CWD/PIM/state/latest.json` before invoking `local-pim` on demand. NEVER schedule an LLM to poll PIM.
</critical>

## Zero-LLM Ingestion & Gateway Split

- **Deterministic background sync:** `pim-sync-local.yaml` runs every 30 minutes on `mypai-dagu-cron` (`cron-local` queue, zero LLM calls): `local-pim sync --json` → `local-pim snapshot --json` atomically writing `$LIFEOS_CWD/PIM/state/latest.json` (`0600`).
- **Gateway `PimSnapshotReader`, ritual briefings & quiet presence:** Principal Gateway reads `latest.json` read-only with `(mtime_ns, size)` caching, serving full Agenda/Inbox strictly on UI-cookie `GET /ui/pim` (`#/pim`) while Bearer routes (`GET /v1/pim/summary`, `/v1/overview`) expose ONLY non-PII counts/status (`configured`, `stale`, `today_event_count`, `unread_count`, `in_meeting`, `next_event_in_minutes`). Cancelled/free events are filtered out of `in_meeting_quiet_presence` and 15m reminders (stale meeting state auto-clears), and `build_ritual_pim_context()` renders zero-LLM today/tomorrow busy agendas + unread mail envelopes (zero raw bodies) for `morning-brief` / `evening-review` (`POST /v1/chat/starters`).
- **On-demand lookup & diagnostics:** Read `$LIFEOS_CWD/PIM/state/latest.json` first; call `local-pim` on demand ONLY for deeper search, custom date ranges, or a specific message body (`mail read <id>`). Run `local-pim doctor` to diagnose degraded/unconfigured PIM domains.
- **Cloud-peer boundary:** Cloud harnesses (`antigravity-gui`, `headless-agy`) have `~/agent-private/lifeos` kernel-unmounted and delegate scoped PIM queries to `session:lifeos-ops` via `mypai-mcp` (`send_peer`); `session:lifeos-ops` live traces on `/ui/sessions/live/rpc/lifeos-ops` remain cookie-only and strictly read-only.

## Privacy & Confinement Rules

- **Storage root:** All configs, snapshots, and vdir mirrors live strictly under `$LIFEOS_CWD/PIM/` (`config/{himalaya.toml,pimsync.conf,khal.conf,khard.conf}`, `status/`, `state/latest.json`, `calendars/`, `contacts/`). NEVER read `~/.config/{himalaya,pimsync,khal,khard}` or fabricate fallback defaults.
- **Secrets confinement:** Optional `?kpxc://` env vars (`PIM_IMAP_PASSWORD`, `PIM_CALDAV_PASSWORD`, `PIM_CARDDAV_PASSWORD`) are injected in-memory ONLY into `local-lifeos`, `mypai-gateway`, `mypai-dagu-local`, and `mypai-dagu-cron`. NEVER log, echo, write to disk, or return secret values.
- **Cloud-peer minimization:** When answering a `[peer:<caller>]` request from a cloud harness, return ONLY the minimal task-scoped summary (e.g. today's meeting times or a specific confirmation) — NEVER dump full mailboxes, raw headers, contact directories, or bulk PIM JSON.
- **Read-only enforcement:** `local-pim` blocks all write/send/delete/move/flag/compose verbs, refuses `pimsync sync` unless every remote storage in `pimsync.conf` declares `read_only` (or `webcal`), and blocks `--seen` and `--preview` on `himalaya` so IMAP `\Seen`/unread flags stay untouched.

## Explicit Unconfigured Check

Inspect `$LIFEOS_CWD/PIM/state/latest.json` or check directly:

```bash
local-pim status --json
```

`configured: false` (or a specific domain under `domains.{mail,sync,calendar,contacts}.configured` is `false`)? State clearly that the PIM domain is not configured in `$LIFEOS_CWD/PIM/config/` — NEVER guess or fabricate events/messages.

## Read-Only Commands

```bash
# Deterministic snapshot (0 LLM)
local-pim snapshot --json
local-pim snapshot --days 7 --mail-limit 20 --out "$LIFEOS_CWD/PIM/state/latest.json" --json

# Calendar (khal)
local-pim cal today --json
local-pim cal week --json
local-pim cal list --days 14 --json
local-pim cal search "Dentist" --json

# Mail (himalaya, unread flags preserved)
local-pim mail list --limit 10 --json
local-pim mail list --account work --folder INBOX --limit 10 --json
local-pim mail search "subject invoice" --limit 10 --json
local-pim mail read <MESSAGE_ID> --json

# Contacts (khard, optional)
local-pim contacts search "Alice" --json

# Pull sync (pimsync, remote read_only enforced)
local-pim sync --dry-run --json
local-pim sync --json
```

## Config Layout Reference (`$LIFEOS_CWD/PIM/config/`)

- `himalaya.toml`: `[accounts.<name>.imap]` using `auth.cmd = "printf '%s' \"$PIM_IMAP_PASSWORD\""` (zero plaintext passwords on disk).
- `pimsync.conf`: `status_path "$LIFEOS_CWD/PIM/status"`, local `vdir/icalendar` & `vdir/vcard` storages under `$LIFEOS_CWD/PIM/{calendars,contacts}`, and remote `caldav`/`carddav` storages declaring `read_only` and `password { cmd sh -c 'printf "%s" "$PIM_CALDAV_PASSWORD"' }`.
- `khal.conf`: `[calendars]` pointing at `$LIFEOS_CWD/PIM/calendars/*`.
- `khard.conf`: optional `[addressbooks]` pointing at `$LIFEOS_CWD/PIM/contacts/*`.
