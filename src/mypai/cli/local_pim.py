"""Thin Gateway HTTP client behind ``mypai pim``.

All IMAP, CalDAV, and CardDAV credentials and operations live exclusively inside
``mypai-gateway`` (``/v1/pim/*``). This CLI holds zero PIM secrets and executes
zero external PIM binaries (no ``himalaya`` / ``khal`` / ``khard`` / ``pimsync``).

Supported commands (strictly read-only & reversible in Milestone 23):
- ``mypai pim summary [--json]``
- ``mypai pim status [--json]``
- ``mypai pim sync [--days N] [--mail-limit N] [--json]``
- ``mypai pim doctor [--json]``
- ``mypai pim mail list|search|read|draft|move|flag ...``
- ``mypai pim cal list|today|week|search|upsert ...``
- ``mypai pim contacts list|search|upsert ...``
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from mypai.defaults import DEFAULT_HTTP_TIMEOUT_SECONDS, resolve_gateway_token, resolve_gateway_url
from mypai.http_clients import GatewayClient

DEFAULT_MAIL_LIMIT = 20
DEFAULT_CAL_LIST_DAYS = 7

# Forbidden non-reversible tokens rejected client-side (enforced server-side as well)
_FORBIDDEN_CLI_ACTIONS: frozenset[str] = frozenset(
    {
        "send",
        "send-mail",
        "smtp",
        "delete",
        "expunge",
        "purge",
        "remove",
        "rm",
    }
)


class PimError(RuntimeError):
    """Raised when a Gateway PIM HTTP call fails."""


class PimPolicyError(PimError):
    """Raised when a CLI invocation attempts a forbidden destructive/SMTP action."""


def _validate_no_forbidden_cli_tokens(argv: Sequence[str]) -> None:
    for tok in argv:
        if tok.startswith("-"):
            continue
        if tok.strip().lower() in _FORBIDDEN_CLI_ACTIONS:
            raise PimPolicyError(
                f"Forbidden PIM action {tok!r}: Milestone 23 PIM supports strictly read-only "
                "and reversible operations (zero SMTP send, zero permanent deletion)."
            )
        break
    # Also check subcommand position (e.g. `mail send`, `mail delete`, `cal delete`, `contacts delete`)
    positional = [t.strip().lower() for t in argv if not t.startswith("-")]
    if len(positional) >= 2 and positional[0] in ("mail", "cal", "calendar", "contacts"):
        if positional[1] in _FORBIDDEN_CLI_ACTIONS:
            raise PimPolicyError(
                f"Forbidden PIM subcommand '{positional[0]} {positional[1]}': "
                "Milestone 23 PIM forbids SMTP send and permanent deletion."
            )


def _format_human_summary(data: dict[str, Any]) -> str:
    if not data.get("configured"):
        return "PIM unconfigured."
    flags: list[str] = []
    if data.get("in_meeting"):
        flags.append("IN MEETING")
    if data.get("stale"):
        flags.append("stale")
    if data.get("degraded"):
        errs = ",".join(data.get("error_sources") or [])
        flags.append(f"degraded({errs})" if errs else "degraded")
    suffix = f" [{' | '.join(flags)}]" if flags else ""
    next_min = data.get("next_event_in_minutes")
    next_str = f", next event in {next_min}m" if isinstance(next_min, int) else ""
    return (
        f"PIM summary{suffix}: today={data.get('today_event_count', 0)}, "
        f"upcoming={data.get('upcoming_event_count', 0)}, "
        f"unread_mail={data.get('unread_count', 0)}, "
        f"contacts={data.get('contacts_count', 0)}{next_str}"
    )


def _format_human_status(data: dict[str, Any]) -> str:
    lines = [
        f"Gateway PIM configured: {'yes' if data.get('configured') else 'no'} "
        f"(root: {data.get('root_dir', '')})"
    ]
    domains = data.get("domains") or {}
    for name in ("mail", "calendar", "contacts"):
        info = domains.get(name) if isinstance(domains, dict) else {}
        cfg_state = (
            "configured" if isinstance(info, dict) and info.get("configured") else "unconfigured"
        )
        lines.append(f"- {name}: {cfg_state}")
    summary = data.get("summary")
    if isinstance(summary, dict) and summary.get("configured"):
        lines.append(f"- snapshot: {_format_human_summary(summary)}")
    return "\n".join(lines)


def _format_human_doctor(data: dict[str, Any]) -> str:
    badge = "PASS" if data.get("ok") else "FAIL"
    lines = [
        f"mypai pim doctor [{badge}] gateway={data.get('gateway_url', '')} "
        f"(configured={'yes' if data.get('configured') else 'no'}, "
        f"fails={data.get('fail_count', 0)}, warns={data.get('warn_count', 0)})"
    ]
    for chk in data.get("checks") or []:
        tag = str(chk.get("status") or "").upper().ljust(4)
        lines.append(f"  [{tag}] {chk.get('name', '')}: {chk.get('detail', '')}")
    return "\n".join(lines)


def _format_human_envelopes(data: dict[str, Any]) -> str:
    envs = data.get("envelopes") or []
    if not envs:
        return "No messages."
    lines: list[str] = []
    for env_item in envs:
        mid = env_item.get("id") or env_item.get("uid") or "?"
        subj = env_item.get("subject") or "(no subject)"
        date_s = env_item.get("date") or ""
        raw_from = env_item.get("from")
        if isinstance(raw_from, dict):
            sender = str(raw_from.get("name") or raw_from.get("email") or "")
        else:
            sender = str(raw_from or "")
        unread_mark = "*" if env_item.get("unread") else " "
        lines.append(f"{unread_mark}[{mid}] {date_s} | {sender} | {subj}")
    return "\n".join(lines)


def _format_human_message(data: dict[str, Any]) -> str:
    raw_from = data.get("from")
    sender = (
        str(raw_from.get("name") or raw_from.get("email") or "")
        if isinstance(raw_from, dict)
        else str(raw_from or "")
    )
    header_lines = [
        f"UID:     {data.get('uid') or data.get('id') or ''}",
        f"Folder:  {data.get('folder') or ''}",
        f"From:    {sender}",
        f"To:      {data.get('to') or ''}",
        f"Date:    {data.get('date') or ''}",
        f"Subject: {data.get('subject') or '(no subject)'}",
        f"Flags:   {', '.join(data.get('flags') or [])}",
    ]
    body = str(data.get("text_body") or "").strip()
    if body:
        header_lines.extend(["", body])
    return "\n".join(header_lines)


def _format_human_events(data: dict[str, Any]) -> str:
    events = data.get("events") or []
    if not events:
        return "No events."
    lines: list[str] = []
    for ev in events:
        start = ev.get("start") or ev.get("start-long") or ""
        end = ev.get("end") or ev.get("end-long") or ""
        title = ev.get("title") or "(untitled)"
        cal = ev.get("calendar") or ""
        loc = ev.get("location") or ""
        cal_prefix = f"[{cal}] " if cal else ""
        loc_suffix = f" @ {loc}" if loc else ""
        lines.append(f"{cal_prefix}{start} - {end}: {title}{loc_suffix}")
    return "\n".join(lines)


def _format_human_contacts(data: dict[str, Any]) -> str:
    contacts = data.get("contacts") or []
    if not contacts:
        return "No contacts."
    lines: list[str] = []
    for item in contacts:
        name = item.get("name") or "(unnamed)"
        emails = ", ".join(item.get("emails") or [])
        phones = ", ".join(item.get("phone_numbers") or [])
        parts = [name]
        if emails:
            parts.append(emails)
        if phones:
            parts.append(phones)
        lines.append(" | ".join(parts))
    return "\n".join(lines)


async def _gateway_call(
    method: str,
    path: str,
    *,
    env: Mapping[str, str],
    gateway_url: str | None = None,
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    timeout: float = DEFAULT_HTTP_TIMEOUT_SECONDS,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    token = resolve_gateway_token(env=env)
    if not token:
        raise PimError("MYPAI_GATEWAY_TOKEN is not set")
    async with GatewayClient(
        base_url=gateway_url,
        bearer_token=token,
        timeout=timeout,
        transport=transport,
        env=env,
    ) as gw:
        try:
            return await gw.request(
                method,
                path,
                params=params,
                json_body=json_body,
                timeout=timeout,
            )
        except httpx.HTTPStatusError as exc:
            detail = ""
            try:
                err_obj = exc.response.json()
                if isinstance(err_obj, dict) and err_obj.get("error"):
                    detail = str(err_obj["error"])
            except ValueError:
                detail = exc.response.text.strip()[:300]
            if exc.response.status_code == 403 and "policy_violation" in (exc.response.text or ""):
                raise PimPolicyError(detail or f"Gateway HTTP 403 on {path}") from exc
            raise PimError(f"Gateway HTTP {exc.response.status_code}: {detail or path}") from exc
        except httpx.HTTPError as exc:
            raise PimError(
                f"Gateway unreachable ({resolve_gateway_url(gateway_url, env=env)}): {exc}"
            ) from exc


async def _run_doctor(
    *,
    env: Mapping[str, str],
    gateway_url: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    resolved_url = resolve_gateway_url(gateway_url, env=env)
    checks: list[dict[str, str]] = []
    status_data: dict[str, Any] = {}
    summary_data: dict[str, Any] = {}

    token = resolve_gateway_token(env=env)
    if not token:
        checks.append(
            {
                "name": "gateway:token",
                "status": "fail",
                "detail": "MYPAI_GATEWAY_TOKEN is unset",
            }
        )
    else:
        checks.append({"name": "gateway:token", "status": "ok", "detail": "present"})
        try:
            status_data = await _gateway_call(
                "GET", "/v1/pim/status", env=env, gateway_url=gateway_url, transport=transport
            )
            checks.append(
                {
                    "name": "gateway:pim_status",
                    "status": "ok",
                    "detail": f"configured={bool(status_data.get('configured'))}",
                }
            )
            domains = status_data.get("domains") or {}
            for dom in ("mail", "calendar", "contacts"):
                info = domains.get(dom) if isinstance(domains, dict) else {}
                dom_ok = isinstance(info, dict) and bool(info.get("configured"))
                checks.append(
                    {
                        "name": f"domain:{dom}",
                        "status": "ok" if dom_ok else "warn",
                        "detail": "configured in Gateway" if dom_ok else "unconfigured",
                    }
                )
        except PimError as exc:
            checks.append({"name": "gateway:pim_status", "status": "fail", "detail": str(exc)})

        try:
            summary_data = await _gateway_call(
                "GET", "/v1/pim/summary", env=env, gateway_url=gateway_url, transport=transport
            )
            degraded = bool(summary_data.get("degraded"))
            stale = bool(summary_data.get("stale"))
            detail = (
                f"configured={bool(summary_data.get('configured'))}, "
                f"stale={stale}, degraded={degraded}"
            )
            checks.append(
                {
                    "name": "gateway:pim_summary",
                    "status": "warn" if (degraded or stale) else "ok",
                    "detail": detail,
                }
            )
        except PimError as exc:
            checks.append({"name": "gateway:pim_summary", "status": "fail", "detail": str(exc)})

    fail_count = sum(1 for c in checks if c["status"] == "fail")
    warn_count = sum(1 for c in checks if c["status"] == "warn")
    return {
        "ok": fail_count == 0,
        "gateway_url": resolved_url,
        "configured": bool(status_data.get("configured") or summary_data.get("configured")),
        "fail_count": fail_count,
        "warn_count": warn_count,
        "status": status_data,
        "summary": summary_data,
        "checks": checks,
    }


def _add_common_flags(p: argparse.ArgumentParser) -> None:
    p.add_argument("--gateway-url", default=None, help="Override PRINCIPAL_GATEWAY_URL")
    p.add_argument("--timeout", type=float, default=DEFAULT_HTTP_TIMEOUT_SECONDS)
    p.add_argument("--json", action="store_true", help="Emit JSON output")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mypai pim",
        description="Thin Gateway HTTP client for MyPAI's sole PIM vault (/v1/pim/*).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_summary = sub.add_parser("summary", help="Fetch non-PII PIM summary (GET /v1/pim/summary)")
    _add_common_flags(p_summary)

    p_status = sub.add_parser(
        "status", help="Inspect Gateway PIM backend status (GET /v1/pim/status)"
    )
    _add_common_flags(p_status)

    p_sync = sub.add_parser("sync", help="Trigger Gateway PIM sync & snapshot (POST /v1/pim/sync)")
    p_sync.add_argument("--days", type=int, default=None, help="Upcoming calendar days to sync")
    p_sync.add_argument("--mail-limit", type=int, default=None, help="Recent mail envelope limit")
    _add_common_flags(p_sync)

    p_doctor = sub.add_parser("doctor", help="Check Gateway PIM reachability and backend health")
    _add_common_flags(p_doctor)

    # Mail subcommands
    p_mail = sub.add_parser("mail", help="Reversible mail operations via Gateway IMAP vault")
    mail_sub = p_mail.add_subparsers(dest="mail_command", required=True)

    p_mlist = mail_sub.add_parser("list", help="List recent mail envelopes")
    p_mlist.add_argument("--folder", default=None, help="Mailbox/folder (default: INBOX)")
    p_mlist.add_argument("--limit", type=int, default=DEFAULT_MAIL_LIMIT, help="Max envelopes")
    p_mlist.add_argument("--unread", action="store_true", help="Only unread envelopes")
    _add_common_flags(p_mlist)

    p_msearch = mail_sub.add_parser("search", help="Search mail envelopes")
    p_msearch.add_argument("query", nargs="+", help="Search query")
    p_msearch.add_argument("--folder", default=None, help="Mailbox/folder (default: INBOX)")
    p_msearch.add_argument("--limit", type=int, default=DEFAULT_MAIL_LIMIT, help="Max envelopes")
    _add_common_flags(p_msearch)

    p_mread = mail_sub.add_parser("read", help="Read a message without mutating \\Seen flag")
    p_mread.add_argument("id", help="IMAP message UID")
    p_mread.add_argument("--folder", default=None, help="Mailbox/folder (default: INBOX)")
    _add_common_flags(p_mread)

    p_mdraft = mail_sub.add_parser("draft", help="Create a reversible IMAP draft (never sends)")
    p_mdraft.add_argument("--to", required=True, help="Recipient email address(es)")
    p_mdraft.add_argument("--subject", required=True, help="Message subject")
    p_mdraft.add_argument("--body", default="", help="Draft body text (use '-' for stdin)")
    p_mdraft.add_argument("--body-file", default=None, help="Read draft body from file")
    p_mdraft.add_argument("--cc", default=None, help="Optional CC address(es)")
    p_mdraft.add_argument("--reply-to", default=None, help="Optional In-Reply-To Message-ID")
    p_mdraft.add_argument("--folder", default=None, help="Optional Drafts folder override")
    _add_common_flags(p_mdraft)

    p_mmove = mail_sub.add_parser("move", help="Move a message to another IMAP folder")
    p_mmove.add_argument("id", help="IMAP message UID")
    p_mmove.add_argument("--to", required=True, dest="dest_folder", help="Destination IMAP folder")
    p_mmove.add_argument("--folder", default=None, help="Source folder (default: INBOX)")
    _add_common_flags(p_mmove)

    p_mflag = mail_sub.add_parser(
        "flag", help="Add/remove reversible IMAP flags (Seen/Flagged/Answered/Draft)"
    )
    p_mflag.add_argument("id", help="IMAP message UID")
    p_mflag.add_argument("--add", action="append", default=[], dest="add_flags", help="Flag to add")
    p_mflag.add_argument(
        "--remove", action="append", default=[], dest="remove_flags", help="Flag to remove"
    )
    p_mflag.add_argument("--folder", default=None, help="Mailbox/folder (default: INBOX)")
    _add_common_flags(p_mflag)

    # Calendar subcommands
    p_cal = sub.add_parser("cal", help="Calendar queries and upserts via Gateway CalDAV vault")
    cal_sub = p_cal.add_subparsers(dest="cal_command", required=True)

    p_ctoday = cal_sub.add_parser("today", help="List today's calendar events")
    _add_common_flags(p_ctoday)

    p_cweek = cal_sub.add_parser("week", help="List next 7 days of calendar events")
    _add_common_flags(p_cweek)

    p_clist = cal_sub.add_parser("list", help="List upcoming calendar events")
    p_clist.add_argument("--days", type=int, default=DEFAULT_CAL_LIST_DAYS)
    p_clist.add_argument("--start", default=None, help="ISO-8601 start timestamp")
    p_clist.add_argument("--end", default=None, help="ISO-8601 end timestamp")
    _add_common_flags(p_clist)

    p_csearch = cal_sub.add_parser("search", help="Search calendar events")
    p_csearch.add_argument("query", help="Search text")
    p_csearch.add_argument("--days", type=int, default=30)
    _add_common_flags(p_csearch)

    p_cupsert = cal_sub.add_parser("upsert", help="Create or update a CalDAV calendar event")
    p_cupsert.add_argument("--title", required=True, help="Event title/summary")
    p_cupsert.add_argument("--start", required=True, help="ISO-8601 start timestamp or YYYY-MM-DD")
    p_cupsert.add_argument("--end", default=None, help="ISO-8601 end timestamp or YYYY-MM-DD")
    p_cupsert.add_argument("--uid", default=None, help="Existing event UID to update")
    p_cupsert.add_argument("--all-day", action="store_true", help="Mark as all-day event")
    p_cupsert.add_argument("--location", default="", help="Event location")
    p_cupsert.add_argument("--description", default="", help="Event description")
    p_cupsert.add_argument("--calendar", default=None, help="Optional calendar label")
    p_cupsert.add_argument("--etag", default=None, help="Optional If-Match ETag")
    _add_common_flags(p_cupsert)

    # Contacts subcommands
    p_contacts = sub.add_parser(
        "contacts", help="Contacts queries and upserts via Gateway CardDAV vault"
    )
    contacts_sub = p_contacts.add_subparsers(dest="contacts_command", required=True)

    p_klist = contacts_sub.add_parser("list", help="List contacts")
    p_klist.add_argument("--limit", type=int, default=200)
    _add_common_flags(p_klist)

    p_ksearch = contacts_sub.add_parser("search", help="Search contacts")
    p_ksearch.add_argument("query", help="Search query")
    p_ksearch.add_argument("--limit", type=int, default=200)
    _add_common_flags(p_ksearch)

    p_kupsert = contacts_sub.add_parser("upsert", help="Create or update a CardDAV contact")
    p_kupsert.add_argument("--name", required=True, help="Full display name")
    p_kupsert.add_argument(
        "--email", action="append", default=[], dest="emails", help="Email address (repeatable)"
    )
    p_kupsert.add_argument(
        "--phone",
        action="append",
        default=[],
        dest="phone_numbers",
        help="Phone number (repeatable)",
    )
    p_kupsert.add_argument("--org", default="", help="Organization")
    p_kupsert.add_argument("--note", default="", help="Contact note")
    p_kupsert.add_argument("--uid", default=None, help="Existing contact UID to update")
    p_kupsert.add_argument("--etag", default=None, help="Optional If-Match ETag")
    _add_common_flags(p_kupsert)

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    effective_env = os.environ if env is None else env
    want_json = "--json" in raw_argv

    try:
        _validate_no_forbidden_cli_tokens(raw_argv)
    except PimPolicyError as exc:
        if want_json:
            print(json.dumps({"error": str(exc), "policy_violation": True}, ensure_ascii=False))
        else:
            print(f"mypai pim policy error: {exc}", file=sys.stderr)
        return 2

    parser = build_parser()
    try:
        args = parser.parse_args(raw_argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    use_json = bool(getattr(args, "json", False))
    gw_url: str | None = getattr(args, "gateway_url", None)
    timeout = float(getattr(args, "timeout", DEFAULT_HTTP_TIMEOUT_SECONDS))

    try:
        if args.command == "summary":
            res = asyncio.run(
                _gateway_call(
                    "GET",
                    "/v1/pim/summary",
                    env=effective_env,
                    gateway_url=gw_url,
                    timeout=timeout,
                    transport=transport,
                )
            )
            print(json.dumps(res, ensure_ascii=False) if use_json else _format_human_summary(res))
            return 0

        if args.command == "status":
            res = asyncio.run(
                _gateway_call(
                    "GET",
                    "/v1/pim/status",
                    env=effective_env,
                    gateway_url=gw_url,
                    timeout=timeout,
                    transport=transport,
                )
            )
            print(json.dumps(res, ensure_ascii=False) if use_json else _format_human_status(res))
            return 0

        if args.command == "sync":
            payload: dict[str, Any] = {}
            if args.days is not None:
                payload["days"] = args.days
            if args.mail_limit is not None:
                payload["mail_limit"] = args.mail_limit
            res = asyncio.run(
                _gateway_call(
                    "POST",
                    "/v1/pim/sync",
                    env=effective_env,
                    gateway_url=gw_url,
                    json_body=payload,
                    timeout=max(timeout, 60.0),
                    transport=transport,
                )
            )
            if use_json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                summary = res.get("summary")
                msg = (
                    _format_human_summary(summary)
                    if isinstance(summary, dict)
                    else f"PIM sync complete (configured={res.get('configured')})."
                )
                print(msg)
            return 0

        if args.command == "doctor":
            res = asyncio.run(
                _run_doctor(env=effective_env, gateway_url=gw_url, transport=transport)
            )
            print(json.dumps(res, ensure_ascii=False) if use_json else _format_human_doctor(res))
            return 0 if res["ok"] else 1

        if args.command == "mail":
            if args.mail_command in ("list", "search"):
                params: dict[str, Any] = {"limit": args.limit}
                if args.folder:
                    params["folder"] = args.folder
                if args.mail_command == "list" and args.unread:
                    params["unread"] = "1"
                if args.mail_command == "search":
                    params["q"] = " ".join(args.query).strip()
                res = asyncio.run(
                    _gateway_call(
                        "GET",
                        "/v1/pim/mail",
                        env=effective_env,
                        gateway_url=gw_url,
                        params=params,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                print(
                    json.dumps(res, ensure_ascii=False)
                    if use_json
                    else _format_human_envelopes(res)
                )
                return 0

            if args.mail_command == "read":
                params = {"folder": args.folder} if args.folder else None
                enc_id = quote(str(args.id).strip(), safe="")
                res = asyncio.run(
                    _gateway_call(
                        "GET",
                        f"/v1/pim/mail/{enc_id}",
                        env=effective_env,
                        gateway_url=gw_url,
                        params=params,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                print(
                    json.dumps(res, ensure_ascii=False) if use_json else _format_human_message(res)
                )
                return 0

            if args.mail_command == "draft":
                body_text = args.body or ""
                if args.body_file:
                    body_text = (
                        sys.stdin.read()
                        if args.body_file == "-"
                        else Path(args.body_file).expanduser().read_text(encoding="utf-8")
                    )
                elif body_text == "-":
                    body_text = sys.stdin.read()
                payload = {
                    "to": args.to,
                    "subject": args.subject,
                    "body": body_text,
                }
                if args.cc:
                    payload["cc"] = args.cc
                if args.reply_to:
                    payload["reply_to_message_id"] = args.reply_to
                if args.folder:
                    payload["folder"] = args.folder
                res = asyncio.run(
                    _gateway_call(
                        "POST",
                        "/v1/pim/mail/drafts",
                        env=effective_env,
                        gateway_url=gw_url,
                        json_body=payload,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                if use_json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    print(
                        f"Draft saved in {res.get('folder', 'Drafts')} "
                        f"(uid={res.get('uid') or 'pending'}, subject={res.get('subject')})"
                    )
                return 0

            if args.mail_command == "move":
                enc_id = quote(str(args.id).strip(), safe="")
                payload = {"dest_folder": args.dest_folder}
                if args.folder:
                    payload["folder"] = args.folder
                res = asyncio.run(
                    _gateway_call(
                        "POST",
                        f"/v1/pim/mail/{enc_id}/move",
                        env=effective_env,
                        gateway_url=gw_url,
                        json_body=payload,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                if use_json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    print(
                        f"Moved message {res.get('uid')} "
                        f"({res.get('src_folder')} -> {res.get('dest_folder')})."
                    )
                return 0

            if args.mail_command == "flag":
                enc_id = quote(str(args.id).strip(), safe="")
                payload = {
                    "add_flags": list(args.add_flags or []),
                    "remove_flags": list(args.remove_flags or []),
                }
                if args.folder:
                    payload["folder"] = args.folder
                res = asyncio.run(
                    _gateway_call(
                        "POST",
                        f"/v1/pim/mail/{enc_id}/flag",
                        env=effective_env,
                        gateway_url=gw_url,
                        json_body=payload,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                if use_json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    print(f"Updated flags on {res.get('uid')}: {', '.join(res.get('flags') or [])}")
                return 0

        if args.command == "cal":
            if args.cal_command in ("today", "week", "list", "search"):
                params = {}
                if args.cal_command == "today":
                    params["days"] = 1
                elif args.cal_command == "week":
                    params["days"] = 7
                elif args.cal_command == "list":
                    params["days"] = args.days
                    if args.start:
                        params["start"] = args.start
                    if args.end:
                        params["end"] = args.end
                elif args.cal_command == "search":
                    params["days"] = args.days
                    params["q"] = args.query
                res = asyncio.run(
                    _gateway_call(
                        "GET",
                        "/v1/pim/calendar",
                        env=effective_env,
                        gateway_url=gw_url,
                        params=params,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                print(
                    json.dumps(res, ensure_ascii=False) if use_json else _format_human_events(res)
                )
                return 0

            if args.cal_command == "upsert":
                payload = {
                    "title": args.title,
                    "start": args.start,
                    "all_day": bool(args.all_day),
                    "location": args.location,
                    "description": args.description,
                }
                if args.end:
                    payload["end"] = args.end
                if args.uid:
                    payload["uid"] = args.uid
                if args.calendar:
                    payload["calendar"] = args.calendar
                if args.etag:
                    payload["etag"] = args.etag
                res = asyncio.run(
                    _gateway_call(
                        "POST",
                        "/v1/pim/calendar/events",
                        env=effective_env,
                        gateway_url=gw_url,
                        json_body=payload,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                if use_json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    print(f"Upserted calendar event uid={res.get('uid')}.")
                return 0

        if args.command == "contacts":
            if args.contacts_command in ("list", "search"):
                params = {"limit": args.limit}
                if args.contacts_command == "search":
                    params["q"] = args.query
                res = asyncio.run(
                    _gateway_call(
                        "GET",
                        "/v1/pim/contacts",
                        env=effective_env,
                        gateway_url=gw_url,
                        params=params,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                print(
                    json.dumps(res, ensure_ascii=False) if use_json else _format_human_contacts(res)
                )
                return 0

            if args.contacts_command == "upsert":
                payload = {
                    "name": args.name,
                    "emails": list(args.emails or []),
                    "phone_numbers": list(args.phone_numbers or []),
                    "org": args.org,
                    "note": args.note,
                }
                if args.uid:
                    payload["uid"] = args.uid
                if args.etag:
                    payload["etag"] = args.etag
                res = asyncio.run(
                    _gateway_call(
                        "POST",
                        "/v1/pim/contacts",
                        env=effective_env,
                        gateway_url=gw_url,
                        json_body=payload,
                        timeout=timeout,
                        transport=transport,
                    )
                )
                if use_json:
                    print(json.dumps(res, ensure_ascii=False))
                else:
                    print(f"Upserted contact uid={res.get('uid')}.")
                return 0

        raise PimPolicyError(f"Unsupported command '{args.command}'.")
    except PimPolicyError as exc:
        if use_json:
            print(json.dumps({"error": str(exc), "policy_violation": True}, ensure_ascii=False))
        else:
            print(f"mypai pim policy error: {exc}", file=sys.stderr)
        return 2
    except PimError as exc:
        if use_json:
            print(json.dumps({"error": str(exc)}, ensure_ascii=False))
        else:
            print(f"mypai pim error: {exc}", file=sys.stderr)
        return 1


__all__ = [
    "DEFAULT_CAL_LIST_DAYS",
    "DEFAULT_MAIL_LIMIT",
    "PimError",
    "PimPolicyError",
    "build_parser",
    "main",
]


if __name__ == "__main__":
    raise SystemExit(main())
