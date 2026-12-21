---
name: local-pim
description: Read-only access to the principal's local mail, calendar, and contacts via pre-ingested $LIFEOS_CWD/PIM/state/latest.json and on-demand local-pim CLI confined strictly inside $LIFEOS_CWD/PIM/.
---

# Local-Only PIM Read Skill (`local-pim`)

Use pre-ingested PIM state and `local-pim` to inspect the principal's calendar, mail, and contacts strictly in **read-only** mode from local-only harnesses (`local-lifeos`, `session:lifeos-ops`, `session:principal-chat`, and local Dagu workers).

## Zero-LLM Ingestion Pipeline (Read Snapshot First)

- **NEVER schedule or run an LLM to poll PIM.** Background sync (`local-pim sync`) and snapshot capture (`local-pim snapshot`) run deterministically every 30 minutes via `pim-sync-local.yaml` with zero LLM calls, atomically writing `$LIFEOS_CWD/PIM/state/latest.json` (`0600`).
- **Read `$LIFEOS_CWD/PIM/state/latest.json` first** whenever you need PIM status, today's/upcoming week's calendar events, recent mail envelope headers/unread count, or contacts count.
- **Call `local-pim` on demand** only when you need deeper lookup, custom date ranges, keyword search, or a specific message body (`mail read <id>`).

## Privacy & Confinement Rules

- **Storage root:** All configs, pre-ingested state, and local vdir mirrors live strictly under `$LIFEOS_CWD/PIM/` (`config/{himalaya.toml,pimsync.conf,khal.conf,khard.conf}`, `status/`, `state/latest.json`, `calendars/`, `contacts/`). This inherits `mounts.private: [lifeos]` kernel isolation automatically — never read `~/.config/{himalaya,pimsync,khal,khard}` or fabricate fallback defaults.
- **Secrets confinement:** Optional KeePassXC env vars (`PIM_IMAP_PASSWORD`, `PIM_CALDAV_PASSWORD`, `PIM_CARDDAV_PASSWORD`) are injected in-memory ONLY into `local-lifeos`, `mypai-gateway`, `mypai-dagu-local`, and `mypai-dagu-cron`. Never log, echo, write to disk, or return secret values.
- **Cloud-peer minimization:** When answering a `[peer:<caller>]` request from a cloud harness, return ONLY the minimal, task-scoped summary needed (e.g., today's meeting times or a specific confirmation) — never dump full mailboxes, raw headers, contact directories, or bulk private PIM data across the local/cloud boundary.
- **Strict read-only invariant:** `local-pim` physically blocks all write/send/delete/move/flag/compose verbs, refuses `pimsync sync` unless every remote storage in `pimsync.conf` declares `read_only`, and never passes `--seen` to `himalaya v2.2.1` so IMAP `\Seen`/unread flags remain untouched. Never bypass `local-pim` to run mutating `himalaya`, `pimsync`, `khal`, or `khard` commands.

## Explicit Unconfigured Check

Inspect `$LIFEOS_CWD/PIM/state/latest.json` or check status directly:

```bash
local-pim status --json
```

If `configured` is `false` (or a specific domain under `domains.{mail,sync,calendar,contacts}.configured` is `false`), state clearly that the PIM account is not configured yet in `$LIFEOS_CWD/PIM/config/` — never guess or fabricate events/messages.

## Deterministic Ingestion & Read-Only Commands

### Deterministic Snapshot (0 LLM)

```bash
local-pim snapshot --json
local-pim snapshot --days 7 --mail-limit 20 --out "$LIFEOS_CWD/PIM/state/latest.json" --json
```

### Calendar (`khal`)

```bash
local-pim cal today --json
local-pim cal week --json
local-pim cal list --days 14 --json
local-pim cal search "Dentist" --json
```

### Mail (`himalaya v2.2.1`, flags preserved)

```bash
local-pim mail list --limit 10 --json
local-pim mail list --account work --folder INBOX --limit 10 --json
local-pim mail search "subject invoice" --limit 10 --json
local-pim mail read <MESSAGE_ID> --json
```

### Contacts (`khard`, optional)

```bash
local-pim contacts search "Alice" --json
```

### Pull Sync (`pimsync`, remote `read_only` enforced)

```bash
local-pim sync --dry-run --json
local-pim sync --json
```

## Config Layout Reference (`$LIFEOS_CWD/PIM/config/`)

- `himalaya.toml`: `himalaya v2.2.1` TOML account config (e.g., `[accounts.<name>.imap]`) using `auth.cmd = "printf '%s' \"$PIM_IMAP_PASSWORD\""` (zero plaintext passwords on disk).
- `pimsync.conf`: `status_path "$LIFEOS_CWD/PIM/status"`, local `vdir/icalendar` & `vdir/vcard` storages under `$LIFEOS_CWD/PIM/{calendars,contacts}`, and remote `caldav`/`carddav` storages that MUST include `read_only` and dynamic `password { cmd sh -c 'printf "%s" "$PIM_CALDAV_PASSWORD"' }`.
- `khal.conf`: points `[calendars]` at `$LIFEOS_CWD/PIM/calendars/*`.
- `khard.conf`: optional `[addressbooks]` pointing at `$LIFEOS_CWD/PIM/contacts/*`.
