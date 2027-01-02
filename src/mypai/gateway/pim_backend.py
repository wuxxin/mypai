"""Pure-Python, async-safe IMAP / CalDAV / CardDAV backend for Principal Gateway.

Zero external PIM binaries (no ``himalaya`` / ``khal`` / ``khard`` / ``pimsync``).
Credentials are read strictly from Gateway process environment variables:

- IMAP: ``PIM_IMAP_HOST``, ``PIM_IMAP_PORT`` (default ``993``),
  ``PIM_IMAP_USERNAME`` (or ``PIM_IMAP_USER``), ``PIM_IMAP_PASSWORD``,
  ``PIM_IMAP_SSL`` (default ``true``), ``PIM_IMAP_FOLDER`` (default ``INBOX``),
  ``PIM_IMAP_DRAFTS_FOLDER`` (default ``Drafts``), ``PIM_IMAP_ACCOUNT`` (default ``default``).
- CalDAV: ``PIM_CALDAV_URL``, ``PIM_CALDAV_USERNAME`` (or ``PIM_CALDAV_USER``),
  ``PIM_CALDAV_PASSWORD`` or ``PIM_CALDAV_BEARER_TOKEN``, ``PIM_CALDAV_CALENDAR``.
- CardDAV: ``PIM_CARDDAV_URL``, ``PIM_CARDDAV_USERNAME`` (or ``PIM_CARDDAV_USER``),
  ``PIM_CARDDAV_PASSWORD`` or ``PIM_CARDDAV_BEARER_TOKEN``.

HARD SECURITY INVARIANT (Milestone 23):
- Strictly read-only & reversible operations ONLY.
- ZERO SMTP ``send_mail`` wiring.
- ZERO permanent mail deletion / ``EXPUNGE`` and ZERO CalDAV/CardDAV ``DELETE``.
"""

from __future__ import annotations

import asyncio
import email
import email.policy
import email.utils
import imaplib
import logging
import os
import re
import ssl
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

from mypai.gateway.config import PimConfig

log = logging.getLogger(__name__)

# Strictly reversible IMAP flags (Deleted / \Deleted is explicitly forbidden).
ALLOWED_IMAP_FLAGS: frozenset[str] = frozenset({"Seen", "Flagged", "Answered", "Draft"})
_FLAG_CANONICAL: dict[str, str] = {
    "seen": "Seen",
    "\\seen": "Seen",
    "flagged": "Flagged",
    "\\flagged": "Flagged",
    "answered": "Answered",
    "\\answered": "Answered",
    "draft": "Draft",
    "\\draft": "Draft",
}
_FORBIDDEN_IMAP_FLAGS: frozenset[str] = frozenset({"deleted", "\\deleted", "expunge"})

_SAFE_UID_RE = re.compile(r"^[0-9]+$")
_SAFE_DAV_UID_RE = re.compile(r"^[A-Za-z0-9._@-]{1,128}$")
_FLAGS_RE = re.compile(rb"FLAGS\s*\(([^)]*)\)", re.IGNORECASE)
_UID_RE = re.compile(rb"UID\s+(\d+)", re.IGNORECASE)
_CRLF_CONTROL_RE = re.compile(r"[\r\n\x00]")
_XML_UNSAFE_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)\b", re.IGNORECASE)
_AUTH_HEADER_SECRET_RE = re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}")
_PIM_SECRET_ENV_NAMES: tuple[str, ...] = (
    "PIM_IMAP_PASSWORD",
    "PIM_CALDAV_PASSWORD",
    "PIM_CALDAV_BEARER_TOKEN",
    "PIM_CARDDAV_PASSWORD",
    "PIM_CARDDAV_BEARER_TOKEN",
)


def scrub_pim_error_text(exc: Exception | str, secrets: Sequence[str] = ()) -> str:
    """Scrub PIM credentials and auth headers from backend exception messages."""
    text = str(exc).strip()
    candidates: list[str] = []
    for raw in secrets:
        if isinstance(raw, str) and raw.strip():
            candidates.append(raw)
            if raw.strip() != raw:
                candidates.append(raw.strip())
    for env_key in _PIM_SECRET_ENV_NAMES:
        val = (os.environ.get(env_key) or "").strip()
        if val:
            candidates.append(val)
    for secret in sorted(set(candidates), key=len, reverse=True):
        if secret in text:
            text = text.replace(secret, "[REDACTED]")
    text = _AUTH_HEADER_SECRET_RE.sub(r"\1 [REDACTED]", text)
    return text[:240]


_DAV_NS = "DAV:"
_CALDAV_NS = "urn:ietf:params:xml:ns:caldav"
_CARDDAV_NS = "urn:ietf:params:xml:ns:carddav"


class PimBackendError(RuntimeError):
    """Base error raised by the pure-Python Gateway PIM backend."""


class PimNotConfiguredError(PimBackendError):
    """Raised when a requested PIM domain has no configured endpoint/credentials."""


class PimPolicyError(PimBackendError):
    """Raised when an operation violates Milestone 23 reversible-only PIM invariants."""


def _env_str(env: Mapping[str, str], *keys: str, default: str = "") -> str:
    for key in keys:
        val = (env.get(key) or "").strip()
        if val:
            return val
    return default


def _env_bool(env: Mapping[str, str], key: str, *, default: bool = True) -> bool:
    raw = (env.get(key) or "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def _env_int(env: Mapping[str, str], key: str, *, default: int) -> int:
    raw = (env.get(key) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _clean_single_line(value: str, label: str, *, max_len: int = 256) -> str:
    cleaned = value.strip()
    if not cleaned or _CRLF_CONTROL_RE.search(cleaned):
        raise ValueError(f"Invalid {label}: must be a non-empty single-line value")
    if len(cleaned) > max_len:
        raise ValueError(f"Invalid {label}: exceeds {max_len} characters")
    return cleaned


def _validate_imap_uid(uid: str) -> str:
    cleaned = str(uid).strip()
    if not _SAFE_UID_RE.fullmatch(cleaned):
        raise ValueError(f"Invalid IMAP message UID: {uid!r}")
    return cleaned


def _validate_dav_uid(uid: str) -> str:
    cleaned = uid.strip()
    if not _SAFE_DAV_UID_RE.fullmatch(cleaned) or ".." in cleaned:
        raise ValueError(f"Invalid DAV resource UID: {uid!r}")
    return cleaned


def _quote_imap_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _normalize_imap_flags(flags: Sequence[str]) -> list[str]:
    out: list[str] = []
    for raw in flags:
        key = str(raw).strip().lower()
        if not key:
            continue
        if key in _FORBIDDEN_IMAP_FLAGS:
            raise PimPolicyError(
                f"Flag {raw!r} is forbidden: Milestone 23 PIM forbids permanent deletion flags."
            )
        canon = _FLAG_CANONICAL.get(key)
        if canon is None:
            allowed = ", ".join(sorted(ALLOWED_IMAP_FLAGS))
            raise ValueError(f"Unsupported IMAP flag {raw!r}; allowed: {allowed}")
        if canon not in out:
            out.append(canon)
    return out


def _parse_imap_flags(meta: bytes) -> list[str]:
    match = _FLAGS_RE.search(meta)
    if not match:
        return []
    raw_tokens = match.group(1).decode("ascii", errors="ignore").split()
    flags: list[str] = []
    for tok in raw_tokens:
        clean = tok.lstrip("\\").strip()
        if clean and clean not in flags:
            flags.append(clean)
    return flags


def _parse_imap_uid(meta: bytes, fallback: str = "") -> str:
    match = _UID_RE.search(meta)
    if match:
        return match.group(1).decode("ascii", errors="ignore")
    return fallback


def _safe_xml_fromstring(text: str) -> ET.Element:
    if _XML_UNSAFE_RE.search(text):
        raise PimBackendError("Rejected XML response containing unsafe DOCTYPE/ENTITY declaration")
    try:
        return ET.fromstring(text)
    except ET.ParseError as exc:
        raise PimBackendError(f"Invalid XML response from DAV server: {exc}") from exc


def _unfold_rfc_lines(text: str) -> list[str]:
    """Unfold RFC 5545 / RFC 6350 folded lines (CRLF/LF followed by space or tab)."""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw_line in normalized.split("\n"):
        if raw_line.startswith((" ", "\t")) and lines:
            lines[-1] += raw_line[1:]
        else:
            lines.append(raw_line)
    return lines


def _unescape_rfc_text(value: str) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        ch = value[i]
        if ch == "\\" and i + 1 < n:
            nxt = value[i + 1]
            if nxt in ("n", "N"):
                out.append("\n")
            elif nxt in (",", ";", "\\"):
                out.append(nxt)
            else:
                out.append(nxt)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _escape_rfc_text(value: str) -> str:
    return (
        value.replace("\\", "\\\\")
        .replace("\r\n", "\n")
        .replace("\r", "\n")
        .replace("\n", "\\n")
        .replace(";", "\\;")
        .replace(",", "\\,")
    )


def _parse_ical_prop(line: str) -> tuple[str, dict[str, str], str] | None:
    if ":" not in line:
        return None
    head, val = line.split(":", 1)
    parts = head.split(";")
    name = parts[0].strip().upper()
    if not name:
        return None
    params: dict[str, str] = {}
    for seg in parts[1:]:
        if "=" in seg:
            k, v = seg.split("=", 1)
            params[k.strip().upper()] = v.strip().strip('"')
    return name, params, val


def _parse_ical_datetime(
    raw_val: str,
    params: Mapping[str, str],
) -> tuple[str, bool, datetime | None]:
    """Parse an iCalendar DTSTART/DTEND into ``(iso_or_date_str, all_day, utc_dt)``."""
    text = raw_val.strip()
    is_date = params.get("VALUE", "").upper() == "DATE" or (len(text) == 8 and text.isdigit())
    if is_date and len(text) >= 8 and text[:8].isdigit():
        d = date(int(text[0:4]), int(text[4:6]), int(text[6:8]))
        return d.isoformat(), True, None

    if text.endswith(("Z", "z")) and len(text) >= 16:
        try:
            dt = datetime.strptime(text[:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
            return dt.isoformat(), False, dt
        except ValueError:
            pass

    if len(text) >= 15 and "T" in text:
        try:
            naive = datetime.strptime(text[:15], "%Y%m%dT%H%M%S")
            tzid = params.get("TZID", "").strip()
            if tzid:
                try:
                    dt = naive.replace(tzinfo=ZoneInfo(tzid))
                except ZoneInfoNotFoundError:
                    dt = naive.replace(tzinfo=timezone.utc)
            else:
                local_tz = datetime.now().astimezone().tzinfo or timezone.utc
                dt = naive.replace(tzinfo=local_tz)
            return dt.isoformat(), False, dt.astimezone(timezone.utc)
        except ValueError:
            pass

    return text, False, None


def parse_icalendar_events(
    ics_text: str,
    *,
    calendar_name: str = "",
    etag: str = "",
    href: str = "",
) -> list[dict[str, Any]]:
    """Parse VEVENT blocks from an iCalendar payload into normalized event dicts."""
    events: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    in_valarm = False

    for line in _unfold_rfc_lines(ics_text):
        stripped = line.strip()
        upper = stripped.upper()
        if upper == "BEGIN:VALARM":
            in_valarm = True
            continue
        if upper == "END:VALARM":
            in_valarm = False
            continue
        if in_valarm:
            continue
        if upper == "BEGIN:VEVENT":
            current = {
                "uid": "",
                "title": "",
                "start": "",
                "end": "",
                "all_day": False,
                "location": "",
                "description": "",
                "status": "",
                "transparency": "",
                "_start_dt": None,
                "_end_dt": None,
            }
            continue
        if upper == "END:VEVENT" and current is not None:
            title = str(current["title"] or "").strip() or "(untitled)"
            start_s = str(current["start"] or "").strip()
            end_s = str(current["end"] or start_s).strip()
            all_day = bool(current["all_day"])
            events.append(
                {
                    "uid": str(current["uid"] or "").strip(),
                    "title": title,
                    "start": start_s,
                    "end": end_s,
                    "start-long": start_s,
                    "end-long": end_s,
                    "all_day": all_day,
                    "all-day": all_day,
                    "calendar": calendar_name,
                    "location": str(current["location"] or "").strip(),
                    "description": str(current["description"] or "").strip(),
                    "status": str(current["status"] or "").strip().lower(),
                    "transparency": str(current["transparency"] or "").strip().lower(),
                    "etag": etag,
                    "href": href,
                }
            )
            current = None
            continue
        if current is None:
            continue

        parsed = _parse_ical_prop(line)
        if parsed is None:
            continue
        prop, params, raw_val = parsed
        if prop == "UID":
            current["uid"] = raw_val.strip()
        elif prop == "SUMMARY":
            current["title"] = _unescape_rfc_text(raw_val).strip()
        elif prop == "LOCATION":
            current["location"] = _unescape_rfc_text(raw_val).strip()
        elif prop == "DESCRIPTION":
            current["description"] = _unescape_rfc_text(raw_val).strip()
        elif prop == "STATUS":
            current["status"] = raw_val.strip().lower()
        elif prop == "TRANSP":
            current["transparency"] = raw_val.strip().lower()
        elif prop == "DTSTART":
            iso_s, is_all_day, utc_dt = _parse_ical_datetime(raw_val, params)
            current["start"] = iso_s
            current["all_day"] = is_all_day
            current["_start_dt"] = utc_dt
        elif prop == "DTEND":
            iso_s, _is_all_day, utc_dt = _parse_ical_datetime(raw_val, params)
            current["end"] = iso_s
            current["_end_dt"] = utc_dt

    return events


def _format_ical_timestamp(raw: str, *, all_day: bool) -> tuple[str, str]:
    """Return ``(prop_suffix, formatted_value)`` for DTSTART/DTEND serialization."""
    cleaned = raw.strip()
    if all_day:
        if len(cleaned) >= 10 and cleaned[4] == "-" and cleaned[7] == "-":
            d = date.fromisoformat(cleaned[:10])
        elif len(cleaned) == 8 and cleaned.isdigit():
            d = date(int(cleaned[0:4]), int(cleaned[4:6]), int(cleaned[6:8]))
        else:
            raise ValueError(f"Invalid all-day date {raw!r}; expected YYYY-MM-DD")
        return ";VALUE=DATE", d.strftime("%Y%m%d")

    iso_cand = cleaned[:-1] + "+00:00" if cleaned.endswith(("Z", "z")) else cleaned
    try:
        dt = datetime.fromisoformat(iso_cand)
    except ValueError as exc:
        raise ValueError(f"Invalid ISO-8601 event timestamp {raw!r}") from exc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    dt_utc = dt.astimezone(timezone.utc)
    return "", dt_utc.strftime("%Y%m%dT%H%M%SZ")


def build_icalendar_event(
    *,
    uid: str,
    title: str,
    start: str,
    end: str | None = None,
    all_day: bool = False,
    location: str = "",
    description: str = "",
    now: datetime | None = None,
) -> str:
    """Serialize one RFC 5545 VCALENDAR/VEVENT document."""
    safe_uid = _validate_dav_uid(uid)
    clean_title = _clean_single_line(title, "event title", max_len=256)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    start_param, start_val = _format_ical_timestamp(start, all_day=all_day)
    if end and end.strip():
        end_param, end_val = _format_ical_timestamp(end, all_day=all_day)
    elif all_day:
        d = date(int(start_val[0:4]), int(start_val[4:6]), int(start_val[6:8])) + timedelta(days=1)
        end_param, end_val = ";VALUE=DATE", d.strftime("%Y%m%d")
    else:
        dt_start = datetime.strptime(start_val, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        end_param = ""
        end_val = (dt_start + timedelta(hours=1)).strftime("%Y%m%dT%H%M%SZ")

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//MyPAI//Gateway PIM//EN",
        "BEGIN:VEVENT",
        f"UID:{safe_uid}",
        f"DTSTAMP:{stamp}",
        f"DTSTART{start_param}:{start_val}",
        f"DTEND{end_param}:{end_val}",
        f"SUMMARY:{_escape_rfc_text(clean_title)}",
    ]
    if location.strip():
        lines.append(f"LOCATION:{_escape_rfc_text(location.strip())}")
    if description.strip():
        lines.append(f"DESCRIPTION:{_escape_rfc_text(description.strip())}")
    lines.extend(["END:VEVENT", "END:VCALENDAR", ""])
    return "\r\n".join(lines)


def parse_vcard_contacts(
    vcf_text: str,
    *,
    etag: str = "",
    href: str = "",
) -> list[dict[str, Any]]:
    """Parse VCARD 3.0/4.0 blocks into normalized contact dicts."""
    contacts: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None

    for line in _unfold_rfc_lines(vcf_text):
        upper = line.strip().upper()
        if upper == "BEGIN:VCARD":
            current = {
                "uid": "",
                "fn": "",
                "n": "",
                "emails": [],
                "phone_numbers": [],
                "org": "",
                "note": "",
            }
            continue
        if upper == "END:VCARD" and current is not None:
            fn = str(current["fn"] or "").strip()
            if not fn and current["n"]:
                parts = [p.strip() for p in str(current["n"]).split(";") if p.strip()]
                fn = " ".join(reversed(parts[:2])) if len(parts) >= 2 else " ".join(parts)
            contacts.append(
                {
                    "uid": str(current["uid"] or "").strip(),
                    "name": fn or "(unnamed)",
                    "emails": list(current["emails"]),
                    "phone_numbers": list(current["phone_numbers"]),
                    "org": str(current["org"] or "").strip(),
                    "note": str(current["note"] or "").strip(),
                    "etag": etag,
                    "href": href,
                }
            )
            current = None
            continue
        if current is None:
            continue

        parsed = _parse_ical_prop(line)
        if parsed is None:
            continue
        prop, _params, raw_val = parsed
        # Strip vCard property group prefixes like "item1.EMAIL"
        if "." in prop:
            prop = prop.rsplit(".", 1)[-1]
        val = _unescape_rfc_text(raw_val).strip()
        if not val:
            continue
        if prop == "UID":
            current["uid"] = raw_val.strip()
        elif prop == "FN":
            current["fn"] = val
        elif prop == "N":
            current["n"] = raw_val.strip()
        elif prop == "EMAIL":
            if val not in current["emails"]:
                current["emails"].append(val)
        elif prop == "TEL":
            if val not in current["phone_numbers"]:
                current["phone_numbers"].append(val)
        elif prop == "ORG":
            current["org"] = val.replace(";", " ").strip()
        elif prop == "NOTE":
            current["note"] = val

    return contacts


def build_vcard_contact(
    *,
    uid: str,
    name: str,
    emails: Sequence[str] = (),
    phone_numbers: Sequence[str] = (),
    org: str = "",
    note: str = "",
) -> str:
    """Serialize one RFC 2426 / 6350 vCard 3.0 document."""
    safe_uid = _validate_dav_uid(uid)
    clean_name = _clean_single_line(name, "contact name", max_len=256)
    parts = clean_name.split()
    if len(parts) >= 2:
        n_val = f"{_escape_rfc_text(parts[-1])};{_escape_rfc_text(' '.join(parts[:-1]))};;;"
    else:
        n_val = f"{_escape_rfc_text(clean_name)};;;;"

    lines = [
        "BEGIN:VCARD",
        "VERSION:3.0",
        f"UID:{safe_uid}",
        f"FN:{_escape_rfc_text(clean_name)}",
        f"N:{n_val}",
    ]
    for addr in emails:
        cleaned = addr.strip()
        if cleaned and not _CRLF_CONTROL_RE.search(cleaned):
            lines.append(f"EMAIL;TYPE=INTERNET:{cleaned}")
    for phone in phone_numbers:
        cleaned = phone.strip()
        if cleaned and not _CRLF_CONTROL_RE.search(cleaned):
            lines.append(f"TEL;TYPE=CELL:{cleaned}")
    if org.strip():
        lines.append(f"ORG:{_escape_rfc_text(org.strip())}")
    if note.strip():
        lines.append(f"NOTE:{_escape_rfc_text(note.strip())}")
    lines.extend(["END:VCARD", ""])
    return "\r\n".join(lines)


@dataclass(frozen=True, slots=True)
class ImapSettings:
    """Gateway-env-sourced IMAP settings (password strictly env-only, never persisted)."""

    host: str = ""
    port: int = 993
    username: str = ""
    password: str = ""
    use_ssl: bool = True
    default_folder: str = "INBOX"
    drafts_folder: str = "Drafts"
    account: str = "default"
    timeout_seconds: float = 20.0

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        config: PimConfig | None = None,
    ) -> ImapSettings:
        src = os.environ if env is None else env
        cfg_host = (config.imap_host or "").strip() if config is not None else ""
        cfg_user = (config.imap_username or "").strip() if config is not None else ""
        cfg_port = int(config.imap_port) if config is not None else 993
        cfg_ssl = bool(config.imap_use_ssl) if config is not None else True
        cfg_folder = (config.imap_default_folder or "INBOX") if config is not None else "INBOX"
        cfg_drafts = (config.imap_drafts_folder or "Drafts") if config is not None else "Drafts"
        cfg_timeout = float(config.timeout_seconds) if config is not None else 20.0
        return cls(
            host=_env_str(src, "PIM_IMAP_HOST", default=cfg_host),
            port=_env_int(src, "PIM_IMAP_PORT", default=cfg_port),
            username=_env_str(src, "PIM_IMAP_USERNAME", "PIM_IMAP_USER", default=cfg_user),
            password=src.get("PIM_IMAP_PASSWORD") or "",
            use_ssl=_env_bool(src, "PIM_IMAP_SSL", default=cfg_ssl),
            default_folder=_env_str(src, "PIM_IMAP_FOLDER", default=cfg_folder),
            drafts_folder=_env_str(src, "PIM_IMAP_DRAFTS_FOLDER", default=cfg_drafts),
            account=_env_str(src, "PIM_IMAP_ACCOUNT", default="default"),
            timeout_seconds=cfg_timeout,
        )

    @property
    def configured(self) -> bool:
        return bool(self.host and self.username and self.password)

    def non_secret_status(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "host_set": bool(self.host),
            "username_set": bool(self.username),
            "password_set": bool(self.password),
            "port": self.port,
            "use_ssl": self.use_ssl,
            "default_folder": self.default_folder,
            "drafts_folder": self.drafts_folder,
            "account": self.account,
        }


@dataclass(frozen=True, slots=True)
class CalDavSettings:
    """Gateway-env-sourced CalDAV settings (Basic or Bearer auth)."""

    url: str = ""
    username: str = ""
    password: str = ""
    bearer_token: str = ""
    calendar_name: str = "default"
    timeout_seconds: float = 20.0

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        config: PimConfig | None = None,
    ) -> CalDavSettings:
        src = os.environ if env is None else env
        cfg_url = (config.caldav_url or "").strip() if config is not None else ""
        cfg_user = (config.caldav_username or "").strip() if config is not None else ""
        cfg_timeout = float(config.timeout_seconds) if config is not None else 20.0
        return cls(
            url=_env_str(src, "PIM_CALDAV_URL", default=cfg_url).rstrip("/"),
            username=_env_str(src, "PIM_CALDAV_USERNAME", "PIM_CALDAV_USER", default=cfg_user),
            password=src.get("PIM_CALDAV_PASSWORD") or "",
            bearer_token=(src.get("PIM_CALDAV_BEARER_TOKEN") or "").strip(),
            calendar_name=_env_str(src, "PIM_CALDAV_CALENDAR", default="default"),
            timeout_seconds=cfg_timeout,
        )

    @property
    def configured(self) -> bool:
        has_basic = bool(self.username and self.password)
        has_bearer = bool(self.bearer_token)
        return bool(self.url and (has_basic or has_bearer))

    def non_secret_status(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "url_set": bool(self.url),
            "auth_mode": (
                "bearer"
                if self.bearer_token
                else ("basic" if (self.username and self.password) else "none")
            ),
            "calendar_name": self.calendar_name,
        }


@dataclass(frozen=True, slots=True)
class CardDavSettings:
    """Gateway-env-sourced CardDAV settings (Basic or Bearer auth)."""

    url: str = ""
    username: str = ""
    password: str = ""
    bearer_token: str = ""
    timeout_seconds: float = 20.0

    @classmethod
    def from_env(
        cls,
        env: Mapping[str, str] | None = None,
        config: PimConfig | None = None,
    ) -> CardDavSettings:
        src = os.environ if env is None else env
        cfg_url = (config.carddav_url or "").strip() if config is not None else ""
        cfg_user = (config.carddav_username or "").strip() if config is not None else ""
        cfg_timeout = float(config.timeout_seconds) if config is not None else 20.0
        return cls(
            url=_env_str(src, "PIM_CARDDAV_URL", default=cfg_url).rstrip("/"),
            username=_env_str(src, "PIM_CARDDAV_USERNAME", "PIM_CARDDAV_USER", default=cfg_user),
            password=src.get("PIM_CARDDAV_PASSWORD") or "",
            bearer_token=(src.get("PIM_CARDDAV_BEARER_TOKEN") or "").strip(),
            timeout_seconds=cfg_timeout,
        )

    @property
    def configured(self) -> bool:
        has_basic = bool(self.username and self.password)
        has_bearer = bool(self.bearer_token)
        return bool(self.url and (has_basic or has_bearer))

    def non_secret_status(self) -> dict[str, Any]:
        return {
            "configured": self.configured,
            "url_set": bool(self.url),
            "auth_mode": (
                "bearer"
                if self.bearer_token
                else ("basic" if (self.username and self.password) else "none")
            ),
        }


ImapClientFactory = Callable[[ImapSettings], Any]


def _default_imap_factory(settings: ImapSettings) -> imaplib.IMAP4:
    if settings.use_ssl:
        ctx = ssl.create_default_context()
        return imaplib.IMAP4_SSL(
            settings.host,
            settings.port,
            ssl_context=ctx,
            timeout=settings.timeout_seconds,
        )
    client = imaplib.IMAP4(settings.host, settings.port, timeout=settings.timeout_seconds)
    client.starttls(ssl_context=ssl.create_default_context())
    return client


def _format_address_header(raw_header: str) -> dict[str, str]:
    name, addr = email.utils.parseaddr(raw_header or "")
    return {"name": name.strip(), "email": addr.strip()}


def _extract_email_bodies(
    msg: email.message.Message,
    *,
    max_body_chars: int = 32768,
) -> tuple[str, str, list[dict[str, Any]]]:
    text_parts: list[str] = []
    html_parts: list[str] = []
    attachments: list[dict[str, Any]] = []

    if msg.is_multipart():
        for part in msg.walk():
            if part.is_multipart():
                continue
            ctype = (part.get_content_type() or "application/octet-stream").lower()
            disp = (part.get_content_disposition() or "").lower()
            filename = part.get_filename()
            payload = part.get_payload(decode=True)
            size_bytes = len(payload) if isinstance(payload, (bytes, bytearray)) else 0
            if disp == "attachment" or filename:
                attachments.append(
                    {
                        "filename": str(filename or "attachment"),
                        "content_type": ctype,
                        "size_bytes": size_bytes,
                    }
                )
                continue
            charset = part.get_content_charset() or "utf-8"
            decoded = (
                payload.decode(charset, errors="replace")
                if isinstance(payload, (bytes, bytearray))
                else ""
            )
            if ctype == "text/plain":
                text_parts.append(decoded)
            elif ctype == "text/html":
                html_parts.append(decoded)
    else:
        ctype = (msg.get_content_type() or "text/plain").lower()
        payload = msg.get_payload(decode=True)
        charset = msg.get_content_charset() or "utf-8"
        decoded = (
            payload.decode(charset, errors="replace")
            if isinstance(payload, (bytes, bytearray))
            else ""
        )
        if ctype == "text/html":
            html_parts.append(decoded)
        else:
            text_parts.append(decoded)

    cap = max(256, int(max_body_chars))
    text_body = "\n\n".join(p.strip() for p in text_parts if p.strip())[:cap]
    html_body = "\n\n".join(p.strip() for p in html_parts if p.strip())[:cap]
    return text_body, html_body, attachments


class ImapBackend:
    """Async-safe pure-Python IMAP backend (strictly read/draft/move/flag; zero SMTP/delete)."""

    def __init__(
        self,
        settings: ImapSettings,
        *,
        imap_factory: ImapClientFactory | None = None,
    ) -> None:
        self._settings = settings
        self._factory = imap_factory or _default_imap_factory

    @property
    def settings(self) -> ImapSettings:
        return self._settings

    @property
    def configured(self) -> bool:
        return self._settings.configured

    def _connect(self) -> Any:
        if not self._settings.configured:
            raise PimNotConfiguredError(
                "IMAP backend is not configured (set PIM_IMAP_HOST, PIM_IMAP_USERNAME, PIM_IMAP_PASSWORD)"
            )
        secrets = (self._settings.password,)
        try:
            conn = self._factory(self._settings)
        except PimBackendError:
            raise
        except Exception as exc:
            msg = scrub_pim_error_text(exc, secrets)
            raise PimBackendError(f"IMAP connection failed: {msg}") from None
        try:
            typ, _ = conn.login(self._settings.username, self._settings.password)
            if typ != "OK":
                raise PimBackendError("IMAP authentication failed")
            return conn
        except PimBackendError:
            try:
                conn.logout()
            except Exception:
                pass
            raise
        except Exception as exc:
            try:
                conn.logout()
            except Exception:
                pass
            msg = scrub_pim_error_text(exc, secrets)
            raise PimBackendError(f"IMAP authentication failed: {msg}") from None

    @staticmethod
    def _close(conn: Any) -> None:
        try:
            conn.logout()
        except Exception:
            pass

    def _list_messages_sync(
        self,
        *,
        folder: str | None = None,
        limit: int = 20,
        query: str | None = None,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        eff_folder = _clean_single_line(
            folder or self._settings.default_folder,
            "folder",
            max_len=128,
        )
        eff_limit = max(1, min(int(limit), 200))
        conn = self._connect()
        try:
            typ, _ = conn.select(eff_folder, readonly=True)
            if typ != "OK":
                raise PimBackendError(f"IMAP could not select folder {eff_folder!r}")

            # Count unread messages independently of query/limit
            u_typ, u_data = conn.uid("search", None, "UNSEEN")
            unseen_uids: list[str] = []
            if u_typ == "OK" and u_data and isinstance(u_data[0], (bytes, bytearray)):
                unseen_uids = [tok.decode("ascii", errors="ignore") for tok in u_data[0].split()]
            unread_count = len(unseen_uids)

            criteria: list[str] = []
            if unread_only:
                criteria.append("UNSEEN")
            if query and query.strip():
                safe_q = _clean_single_line(query, "mail search query", max_len=160)
                criteria.extend(["TEXT", _quote_imap_str(safe_q)])
            if not criteria:
                criteria.append("ALL")

            s_typ, s_data = conn.uid("search", None, *criteria)
            if s_typ != "OK":
                raise PimBackendError("IMAP UID SEARCH failed")
            raw_ids = s_data[0] if (s_data and isinstance(s_data[0], (bytes, bytearray))) else b""
            all_uids = [tok.decode("ascii", errors="ignore") for tok in raw_ids.split() if tok]
            selected_uids = list(reversed(all_uids[-eff_limit:]))

            envelopes: list[dict[str, Any]] = []
            if selected_uids:
                uid_set = ",".join(selected_uids)
                f_typ, f_data = conn.uid(
                    "fetch",
                    uid_set,
                    "(UID FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT FROM TO DATE MESSAGE-ID)])",
                )
                if f_typ != "OK":
                    raise PimBackendError("IMAP UID FETCH headers failed")
                fetched_by_uid: dict[str, dict[str, Any]] = {}
                for item in f_data or ():
                    if not isinstance(item, tuple) or len(item) < 2:
                        continue
                    meta_bytes, hdr_bytes = item[0], item[1]
                    if not isinstance(meta_bytes, (bytes, bytearray)) or not isinstance(
                        hdr_bytes, (bytes, bytearray)
                    ):
                        continue
                    uid = _parse_imap_uid(bytes(meta_bytes))
                    flags = _parse_imap_flags(bytes(meta_bytes))
                    msg = email.message_from_bytes(bytes(hdr_bytes), policy=email.policy.default)
                    sender = _format_address_header(str(msg.get("From") or ""))
                    subject = str(msg.get("Subject") or "(no subject)").strip() or "(no subject)"
                    date_str = str(msg.get("Date") or "").strip()
                    message_id = str(msg.get("Message-ID") or "").strip()
                    env_dict = {
                        "id": uid,
                        "uid": uid,
                        "message_id": message_id,
                        "subject": subject,
                        "from": sender,
                        "to": str(msg.get("To") or "").strip(),
                        "date": date_str,
                        "flags": flags,
                        "unread": "Seen" not in flags,
                        "folder": eff_folder,
                    }
                    if uid:
                        fetched_by_uid[uid] = env_dict
                    else:
                        envelopes.append(env_dict)
                for uid in selected_uids:
                    if uid in fetched_by_uid:
                        envelopes.append(fetched_by_uid[uid])

            return {
                "configured": True,
                "account": self._settings.account,
                "folder": eff_folder,
                "unread_count": unread_count,
                "total_matched": len(all_uids),
                "envelopes": envelopes,
            }
        finally:
            self._close(conn)

    async def list_messages(
        self,
        *,
        folder: str | None = None,
        limit: int = 20,
        query: str | None = None,
        unread_only: bool = False,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                self._list_messages_sync,
                folder=folder,
                limit=limit,
                query=query,
                unread_only=unread_only,
            )
        except (PimBackendError, ValueError):
            raise
        except Exception as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password,))
            raise PimBackendError(f"IMAP list_messages failed: {msg}") from None

    def _read_message_sync(
        self,
        uid: str,
        *,
        folder: str | None = None,
        max_body_chars: int = 32768,
    ) -> dict[str, Any]:
        safe_uid = _validate_imap_uid(uid)
        eff_folder = _clean_single_line(
            folder or self._settings.default_folder,
            "folder",
            max_len=128,
        )
        conn = self._connect()
        try:
            # Strict read-only select + BODY.PEEK[] guarantees \Seen is never mutated.
            typ, _ = conn.select(eff_folder, readonly=True)
            if typ != "OK":
                raise PimBackendError(f"IMAP could not select folder {eff_folder!r}")
            f_typ, f_data = conn.uid("fetch", safe_uid, "(UID FLAGS BODY.PEEK[])")
            if f_typ != "OK" or not f_data:
                raise PimBackendError(f"IMAP message {safe_uid} not found in {eff_folder!r}")
            raw_meta = b""
            raw_msg: bytes | None = None
            for item in f_data:
                if isinstance(item, tuple) and len(item) >= 2:
                    raw_meta = bytes(item[0]) if isinstance(item[0], (bytes, bytearray)) else b""
                    raw_msg = bytes(item[1]) if isinstance(item[1], (bytes, bytearray)) else None
                    break
            if raw_msg is None:
                raise PimBackendError(f"IMAP message {safe_uid} not found in {eff_folder!r}")
            flags = _parse_imap_flags(raw_meta)
            parsed = email.message_from_bytes(raw_msg, policy=email.policy.default)
            text_body, html_body, attachments = _extract_email_bodies(
                parsed, max_body_chars=max_body_chars
            )
            return {
                "configured": True,
                "account": self._settings.account,
                "folder": eff_folder,
                "id": safe_uid,
                "uid": safe_uid,
                "message_id": str(parsed.get("Message-ID") or "").strip(),
                "subject": str(parsed.get("Subject") or "(no subject)").strip() or "(no subject)",
                "from": _format_address_header(str(parsed.get("From") or "")),
                "to": str(parsed.get("To") or "").strip(),
                "cc": str(parsed.get("Cc") or "").strip(),
                "date": str(parsed.get("Date") or "").strip(),
                "flags": flags,
                "unread": "Seen" not in flags,
                "text_body": text_body,
                "html_body": html_body,
                "attachments": attachments,
            }
        finally:
            self._close(conn)

    async def read_message(
        self,
        uid: str,
        *,
        folder: str | None = None,
        max_body_chars: int = 32768,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                self._read_message_sync,
                uid,
                folder=folder,
                max_body_chars=max_body_chars,
            )
        except (PimBackendError, ValueError):
            raise
        except Exception as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password,))
            raise PimBackendError(f"IMAP read_message failed: {msg}") from None

    def _create_draft_sync(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
        drafts_folder: str | None = None,
    ) -> dict[str, Any]:
        clean_to = _clean_single_line(to, "recipient 'to'", max_len=512)
        clean_subject = _clean_single_line(subject, "subject", max_len=256)
        eff_folder = _clean_single_line(
            drafts_folder or self._settings.drafts_folder,
            "drafts_folder",
            max_len=128,
        )
        msg = EmailMessage()
        msg["From"] = self._settings.username
        msg["To"] = clean_to
        if cc and cc.strip():
            msg["Cc"] = _clean_single_line(cc, "cc", max_len=512)
        msg["Subject"] = clean_subject
        msg["Date"] = email.utils.format_datetime(datetime.now(timezone.utc))
        msg["Message-ID"] = email.utils.make_msgid(domain="mypai.local")
        if reply_to_message_id and reply_to_message_id.strip():
            ref = _clean_single_line(reply_to_message_id, "reply_to_message_id", max_len=256)
            msg["In-Reply-To"] = ref
            msg["References"] = ref
        msg.set_content(body or "")

        raw_bytes = msg.as_bytes()
        conn = self._connect()
        try:
            typ, resp = conn.append(
                eff_folder,
                "(\\Draft \\Seen)",
                imaplib.Time2Internaldate(datetime.now(timezone.utc).timestamp()),
                raw_bytes,
            )
            if typ != "OK":
                raise PimBackendError(f"IMAP APPEND to {eff_folder!r} failed")
            appended_uid = ""
            if resp and isinstance(resp[0], (bytes, bytearray)):
                m = re.search(rb"APPENDUID\s+\d+\s+(\d+)", bytes(resp[0]), re.IGNORECASE)
                if m:
                    appended_uid = m.group(1).decode("ascii", errors="ignore")
            return {
                "ok": True,
                "draft": True,
                "sent": False,
                "account": self._settings.account,
                "folder": eff_folder,
                "uid": appended_uid or None,
                "message_id": str(msg["Message-ID"]),
                "to": clean_to,
                "subject": clean_subject,
            }
        finally:
            self._close(conn)

    async def create_draft(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
        drafts_folder: str | None = None,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                self._create_draft_sync,
                to=to,
                subject=subject,
                body=body,
                cc=cc,
                reply_to_message_id=reply_to_message_id,
                drafts_folder=drafts_folder,
            )
        except (PimBackendError, ValueError):
            raise
        except Exception as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password,))
            raise PimBackendError(f"IMAP create_draft failed: {msg}") from None

    def _move_message_sync(
        self,
        uid: str,
        *,
        dest_folder: str,
        src_folder: str | None = None,
    ) -> dict[str, Any]:
        safe_uid = _validate_imap_uid(uid)
        clean_dest = _clean_single_line(dest_folder, "dest_folder", max_len=128)
        eff_src = _clean_single_line(
            src_folder or self._settings.default_folder,
            "src_folder",
            max_len=128,
        )
        if clean_dest == eff_src:
            return {
                "ok": True,
                "account": self._settings.account,
                "uid": safe_uid,
                "src_folder": eff_src,
                "dest_folder": clean_dest,
                "method": "noop",
            }
        conn = self._connect()
        try:
            typ, _ = conn.select(eff_src, readonly=False)
            if typ != "OK":
                raise PimBackendError(f"IMAP could not select source folder {eff_src!r}")
            caps = {str(c).upper() for c in (getattr(conn, "capabilities", ()) or ())}
            method = "uid_move"
            if "MOVE" in caps:
                m_typ, _ = conn.uid("move", safe_uid, clean_dest)
                if m_typ != "OK":
                    raise PimBackendError(f"IMAP UID MOVE {safe_uid} -> {clean_dest!r} failed")
            else:
                # Reversible fallback without permanent EXPUNGE: copy to dest and mark source \Deleted
                c_typ, _ = conn.uid("copy", safe_uid, clean_dest)
                if c_typ != "OK":
                    raise PimBackendError(f"IMAP UID COPY {safe_uid} -> {clean_dest!r} failed")
                s_typ, _ = conn.uid("store", safe_uid, "+FLAGS.SILENT", "(\\Deleted)")
                if s_typ != "OK":
                    raise PimBackendError(f"IMAP UID STORE after copy failed for {safe_uid}")
                method = "uid_copy_mark"
            return {
                "ok": True,
                "account": self._settings.account,
                "uid": safe_uid,
                "src_folder": eff_src,
                "dest_folder": clean_dest,
                "method": method,
            }
        finally:
            self._close(conn)

    async def move_message(
        self,
        uid: str,
        *,
        dest_folder: str,
        src_folder: str | None = None,
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                self._move_message_sync,
                uid,
                dest_folder=dest_folder,
                src_folder=src_folder,
            )
        except (PimBackendError, ValueError):
            raise
        except Exception as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password,))
            raise PimBackendError(f"IMAP move_message failed: {msg}") from None

    def _flag_message_sync(
        self,
        uid: str,
        *,
        folder: str | None = None,
        add_flags: Sequence[str] = (),
        remove_flags: Sequence[str] = (),
    ) -> dict[str, Any]:
        safe_uid = _validate_imap_uid(uid)
        eff_folder = _clean_single_line(
            folder or self._settings.default_folder,
            "folder",
            max_len=128,
        )
        norm_add = _normalize_imap_flags(add_flags)
        norm_remove = _normalize_imap_flags(remove_flags)
        if not norm_add and not norm_remove:
            raise ValueError("Provide at least one flag in add_flags or remove_flags")

        conn = self._connect()
        try:
            typ, _ = conn.select(eff_folder, readonly=False)
            if typ != "OK":
                raise PimBackendError(f"IMAP could not select folder {eff_folder!r}")
            if norm_add:
                arg = "(" + " ".join(f"\\{f}" for f in norm_add) + ")"
                s_typ, _ = conn.uid("store", safe_uid, "+FLAGS.SILENT", arg)
                if s_typ != "OK":
                    raise PimBackendError(f"IMAP failed adding flags {norm_add} to {safe_uid}")
            if norm_remove:
                arg = "(" + " ".join(f"\\{f}" for f in norm_remove) + ")"
                s_typ, _ = conn.uid("store", safe_uid, "-FLAGS.SILENT", arg)
                if s_typ != "OK":
                    raise PimBackendError(
                        f"IMAP failed removing flags {norm_remove} from {safe_uid}"
                    )
            f_typ, f_data = conn.uid("fetch", safe_uid, "(FLAGS)")
            updated_flags: list[str] = []
            if f_typ == "OK" and f_data:
                for item in f_data:
                    raw = item[0] if isinstance(item, tuple) else item
                    if isinstance(raw, (bytes, bytearray)):
                        updated_flags = _parse_imap_flags(bytes(raw))
                        break
            return {
                "ok": True,
                "account": self._settings.account,
                "folder": eff_folder,
                "uid": safe_uid,
                "added_flags": norm_add,
                "removed_flags": norm_remove,
                "flags": updated_flags,
            }
        finally:
            self._close(conn)

    async def flag_message(
        self,
        uid: str,
        *,
        folder: str | None = None,
        add_flags: Sequence[str] = (),
        remove_flags: Sequence[str] = (),
    ) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(
                self._flag_message_sync,
                uid,
                folder=folder,
                add_flags=add_flags,
                remove_flags=remove_flags,
            )
        except (PimBackendError, ValueError):
            raise
        except Exception as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password,))
            raise PimBackendError(f"IMAP flag_message failed: {msg}") from None


def _dav_client_kwargs(
    *,
    username: str,
    password: str,
    bearer_token: str,
    timeout: float,
    transport: httpx.AsyncBaseTransport | None,
) -> dict[str, Any]:
    headers: dict[str, str] = {"User-Agent": "mypai-gateway-pim/1.0"}
    kwargs: dict[str, Any] = {"timeout": timeout, "headers": headers}
    if bearer_token:
        headers["Authorization"] = f"Bearer {bearer_token}"
    elif username or password:
        kwargs["auth"] = httpx.BasicAuth(username, password)
    if transport is not None:
        kwargs["transport"] = transport
    return kwargs


class CalDavBackend:
    """Slim pure-Python CalDAV read/upsert backend over ``httpx.AsyncClient`` (zero DELETE)."""

    def __init__(
        self,
        settings: CalDavSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport

    @property
    def settings(self) -> CalDavSettings:
        return self._settings

    @property
    def configured(self) -> bool:
        return self._settings.configured

    async def list_events(
        self,
        *,
        start: datetime | None = None,
        end: datetime | None = None,
        days: int = 7,
        query: str | None = None,
    ) -> dict[str, Any]:
        if not self._settings.configured:
            raise PimNotConfiguredError(
                "CalDAV backend is not configured (set PIM_CALDAV_URL and credentials)"
            )
        eff_days = max(1, min(int(days), 365))
        start_utc = (start or datetime.now(timezone.utc)).astimezone(timezone.utc)
        end_utc = (end or (start_utc + timedelta(days=eff_days))).astimezone(timezone.utc)
        start_cal = start_utc.strftime("%Y%m%dT%H%M%SZ")
        end_cal = end_utc.strftime("%Y%m%dT%H%M%SZ")

        report_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<c:calendar-query xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">'
            "<d:prop><d:getetag/><c:calendar-data/></d:prop>"
            '<c:filter><c:comp-filter name="VCALENDAR">'
            f'<c:comp-filter name="VEVENT"><c:time-range start="{start_cal}" end="{end_cal}"/></c:comp-filter>'
            "</c:comp-filter></c:filter>"
            "</c:calendar-query>"
        )
        kwargs = _dav_client_kwargs(
            username=self._settings.username,
            password=self._settings.password,
            bearer_token=self._settings.bearer_token,
            timeout=self._settings.timeout_seconds,
            transport=self._transport,
        )
        kwargs["headers"]["Depth"] = "1"
        kwargs["headers"]["Content-Type"] = "application/xml; charset=utf-8"

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.request("REPORT", f"{self._settings.url}/", content=report_xml)
        except httpx.HTTPError as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password, self._settings.bearer_token))
            raise PimBackendError(f"CalDAV REPORT request failed: {msg}") from None
        if resp.status_code >= 400:
            raise PimBackendError(f"CalDAV REPORT returned HTTP {resp.status_code}")

        root = _safe_xml_fromstring(resp.text)
        events: list[dict[str, Any]] = []
        for response_el in root.findall(f".//{{{_DAV_NS}}}response"):
            href = (response_el.findtext(f"{{{_DAV_NS}}}href") or "").strip()
            etag = (response_el.findtext(f".//{{{_DAV_NS}}}getetag") or "").strip().strip('"')
            cal_data = response_el.findtext(f".//{{{_CALDAV_NS}}}calendar-data") or ""
            if not cal_data.strip():
                continue
            events.extend(
                parse_icalendar_events(
                    cal_data,
                    calendar_name=self._settings.calendar_name,
                    etag=etag,
                    href=href,
                )
            )

        if query and query.strip():
            needle = query.strip().lower()
            events = [
                ev
                for ev in events
                if needle in str(ev.get("title") or "").lower()
                or needle in str(ev.get("location") or "").lower()
                or needle in str(ev.get("description") or "").lower()
            ]
        events.sort(key=lambda ev: (str(ev.get("start") or ""), str(ev.get("title") or "").lower()))
        return {
            "configured": True,
            "calendar": self._settings.calendar_name,
            "days": eff_days,
            "events": events,
        }

    async def upsert_event(
        self,
        *,
        title: str,
        start: str,
        end: str | None = None,
        uid: str | None = None,
        all_day: bool = False,
        location: str = "",
        description: str = "",
        calendar: str | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        if not self._settings.configured:
            raise PimNotConfiguredError(
                "CalDAV backend is not configured (set PIM_CALDAV_URL and credentials)"
            )
        eff_uid = _validate_dav_uid(uid) if (uid and uid.strip()) else f"mypai-{uuid.uuid4().hex}"
        ics_payload = build_icalendar_event(
            uid=eff_uid,
            title=title,
            start=start,
            end=end,
            all_day=all_day,
            location=location,
            description=description,
        )
        target_url = f"{self._settings.url}/{quote(eff_uid, safe='')}.ics"
        kwargs = _dav_client_kwargs(
            username=self._settings.username,
            password=self._settings.password,
            bearer_token=self._settings.bearer_token,
            timeout=self._settings.timeout_seconds,
            transport=self._transport,
        )
        kwargs["headers"]["Content-Type"] = "text/calendar; charset=utf-8"
        if etag and etag.strip():
            kwargs["headers"]["If-Match"] = f'"{etag.strip().strip(chr(34))}"'

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.put(target_url, content=ics_payload.encode("utf-8"))
        except httpx.HTTPError as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password, self._settings.bearer_token))
            raise PimBackendError(f"CalDAV PUT request failed: {msg}") from None
        if resp.status_code >= 400:
            raise PimBackendError(f"CalDAV PUT returned HTTP {resp.status_code}")

        new_etag = (resp.headers.get("etag") or "").strip().strip('"')
        parsed = parse_icalendar_events(
            ics_payload,
            calendar_name=(calendar or self._settings.calendar_name),
            etag=new_etag,
            href=target_url,
        )
        return {
            "ok": True,
            "uid": eff_uid,
            "etag": new_etag,
            "event": parsed[0] if parsed else {"uid": eff_uid, "title": title, "start": start},
        }


class CardDavBackend:
    """Slim pure-Python CardDAV read/upsert backend over ``httpx.AsyncClient`` (zero DELETE)."""

    def __init__(
        self,
        settings: CardDavSettings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._transport = transport

    @property
    def settings(self) -> CardDavSettings:
        return self._settings

    @property
    def configured(self) -> bool:
        return self._settings.configured

    async def list_contacts(
        self,
        *,
        query: str | None = None,
        limit: int = 200,
    ) -> dict[str, Any]:
        if not self._settings.configured:
            raise PimNotConfiguredError(
                "CardDAV backend is not configured (set PIM_CARDDAV_URL and credentials)"
            )
        eff_limit = max(1, min(int(limit), 1000))
        report_xml = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<card:addressbook-query xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">'
            "<d:prop><d:getetag/><card:address-data/></d:prop>"
            "</card:addressbook-query>"
        )
        kwargs = _dav_client_kwargs(
            username=self._settings.username,
            password=self._settings.password,
            bearer_token=self._settings.bearer_token,
            timeout=self._settings.timeout_seconds,
            transport=self._transport,
        )
        kwargs["headers"]["Depth"] = "1"
        kwargs["headers"]["Content-Type"] = "application/xml; charset=utf-8"

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.request("REPORT", f"{self._settings.url}/", content=report_xml)
        except httpx.HTTPError as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password, self._settings.bearer_token))
            raise PimBackendError(f"CardDAV REPORT request failed: {msg}") from None
        if resp.status_code >= 400:
            raise PimBackendError(f"CardDAV REPORT returned HTTP {resp.status_code}")

        root = _safe_xml_fromstring(resp.text)
        contacts: list[dict[str, Any]] = []
        for response_el in root.findall(f".//{{{_DAV_NS}}}response"):
            href = (response_el.findtext(f"{{{_DAV_NS}}}href") or "").strip()
            etag = (response_el.findtext(f".//{{{_DAV_NS}}}getetag") or "").strip().strip('"')
            addr_data = response_el.findtext(f".//{{{_CARDDAV_NS}}}address-data") or ""
            if not addr_data.strip():
                continue
            contacts.extend(parse_vcard_contacts(addr_data, etag=etag, href=href))

        total_count = len(contacts)
        if query and query.strip():
            needle = query.strip().lower()
            contacts = [
                c
                for c in contacts
                if needle in str(c.get("name") or "").lower()
                or needle in str(c.get("org") or "").lower()
                or any(needle in str(e).lower() for e in (c.get("emails") or ()))
                or any(needle in str(p).lower() for p in (c.get("phone_numbers") or ()))
            ]
        contacts.sort(key=lambda c: str(c.get("name") or "").lower())
        return {
            "configured": True,
            "count": total_count,
            "matched_count": len(contacts),
            "contacts": contacts[:eff_limit],
        }

    async def upsert_contact(
        self,
        *,
        name: str,
        emails: Sequence[str] = (),
        phone_numbers: Sequence[str] = (),
        org: str = "",
        note: str = "",
        uid: str | None = None,
        etag: str | None = None,
    ) -> dict[str, Any]:
        if not self._settings.configured:
            raise PimNotConfiguredError(
                "CardDAV backend is not configured (set PIM_CARDDAV_URL and credentials)"
            )
        eff_uid = _validate_dav_uid(uid) if (uid and uid.strip()) else f"mypai-{uuid.uuid4().hex}"
        vcf_payload = build_vcard_contact(
            uid=eff_uid,
            name=name,
            emails=emails,
            phone_numbers=phone_numbers,
            org=org,
            note=note,
        )
        target_url = f"{self._settings.url}/{quote(eff_uid, safe='')}.vcf"
        kwargs = _dav_client_kwargs(
            username=self._settings.username,
            password=self._settings.password,
            bearer_token=self._settings.bearer_token,
            timeout=self._settings.timeout_seconds,
            transport=self._transport,
        )
        kwargs["headers"]["Content-Type"] = "text/vcard; charset=utf-8"
        if etag and etag.strip():
            kwargs["headers"]["If-Match"] = f'"{etag.strip().strip(chr(34))}"'

        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.put(target_url, content=vcf_payload.encode("utf-8"))
        except httpx.HTTPError as exc:
            msg = scrub_pim_error_text(exc, (self._settings.password, self._settings.bearer_token))
            raise PimBackendError(f"CardDAV PUT request failed: {msg}") from None
        if resp.status_code >= 400:
            raise PimBackendError(f"CardDAV PUT returned HTTP {resp.status_code}")

        new_etag = (resp.headers.get("etag") or "").strip().strip('"')
        parsed = parse_vcard_contacts(vcf_payload, etag=new_etag, href=target_url)
        return {
            "ok": True,
            "uid": eff_uid,
            "etag": new_etag,
            "contact": parsed[0] if parsed else {"uid": eff_uid, "name": name},
        }


__all__ = [
    "ALLOWED_IMAP_FLAGS",
    "CalDavBackend",
    "CalDavSettings",
    "CardDavBackend",
    "CardDavSettings",
    "ImapBackend",
    "ImapSettings",
    "PimBackendError",
    "PimNotConfiguredError",
    "PimPolicyError",
    "build_icalendar_event",
    "build_vcard_contact",
    "parse_icalendar_events",
    "parse_vcard_contacts",
    "scrub_pim_error_text",
]
