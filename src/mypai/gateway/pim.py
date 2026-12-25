"""Zero-LLM, strictly read-only mtime-cached PIM snapshot reader for Principal Gateway.

Reads ``$LIFEOS_CWD/PIM/state/latest.json`` (written by ``local-pim snapshot``)
directly via ``(st_mtime_ns, st_size)`` caching with zero subprocesses, zero LLM
calls, and zero write/mutate capabilities.

Enforces a strict privacy split:
- ``summary()`` returns ``PimSummaryResponse`` (non-PII counts and status only —
  safe for Bearer ``/v1/pim/summary`` and ``/v1/overview``).
- ``ui_snapshot()`` returns ``PimUiSnapshotResponse`` (full read-only Agenda &
  Inbox projection — strictly for UI-cookie-authenticated ``GET /ui/pim``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any

from mypai.gateway.config import PimConfig
from mypai.gateway.schemas import PimSummaryResponse, PimUiSnapshotResponse

log = logging.getLogger(__name__)

_DATE_ONLY_ISO_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_ONLY_EU_RE = re.compile(r"^\d{2}\.\d{2}\.\d{4}$")
_EU_DATETIME_FORMATS: tuple[str, ...] = (
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%Y-%m-%d %H:%M:%S",
    "%Y-%m-%d %H:%M",
)
KNOWN_PIM_ERROR_SOURCES: frozenset[str] = frozenset(
    {"calendar", "contacts", "mail", "snapshot", "sync"}
)


def _sanitize_error_sources(errors: dict[str, str]) -> list[str]:
    """Return strictly non-PII canonical source tokens for Bearer ``/v1/pim/summary``."""
    tokens: set[str] = set()
    for raw_key, raw_val in errors.items():
        if not str(raw_val).strip():
            continue
        norm = str(raw_key).strip().lower()
        tokens.add(norm if norm in KNOWN_PIM_ERROR_SOURCES else "other")
    return sorted(tokens)


def event_fingerprint(calendar: str, start: str, title: str) -> str:
    """Deterministic 24-hex-char fingerprint for calendar reminder deduplication."""
    raw = f"{calendar}|{start}|{title}".encode()
    return hashlib.sha256(raw).hexdigest()[:24]


def _default_local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _normalize_now(now: datetime | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_bool_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "y", "on")
    return False


def _is_date_only(raw: str) -> bool:
    text = raw.strip()
    return bool(_DATE_ONLY_ISO_RE.fullmatch(text) or _DATE_ONLY_EU_RE.fullmatch(text))


def _parse_datetime(raw: Any, *, default_tz: tzinfo) -> datetime | None:
    """Parse an ISO-8601 or khal datetime string into a UTC-aware datetime."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text or _is_date_only(text):
        return None
    iso_candidate = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(iso_candidate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=default_tz)
        return dt.astimezone(timezone.utc)
    except ValueError:
        pass
    for fmt in _EU_DATETIME_FORMATS:
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=default_tz)
            return dt.astimezone(timezone.utc)
        except ValueError:
            continue
    return None


@dataclass(frozen=True, slots=True)
class ParsedPimEvent:
    """Normalized read-only calendar event extracted from latest.json."""

    title: str
    start: str
    end: str
    calendar: str
    location: str
    all_day: bool
    start_dt: datetime | None
    end_dt: datetime | None

    @property
    def fingerprint(self) -> str:
        return event_fingerprint(self.calendar, self.start, self.title)

    def to_ui_dict(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "start": self.start,
            "end": self.end,
            "start_iso": self.start_dt.isoformat() if self.start_dt is not None else None,
            "end_iso": self.end_dt.isoformat() if self.end_dt is not None else None,
            "calendar": self.calendar,
            "location": self.location,
            "all_day": self.all_day,
        }


@dataclass(frozen=True, slots=True)
class PimReminderCandidate:
    """Concise, non-sensitive calendar reminder payload for LifecycleEngine."""

    fingerprint: str
    title: str
    start: str
    end: str
    calendar: str
    location: str
    minutes_until: int


def _parse_event(raw: Any, *, default_tz: tzinfo) -> ParsedPimEvent | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip() or "(untitled)"
    start_raw = str(raw.get("start-long") or raw.get("start") or "").strip()
    end_raw = str(raw.get("end-long") or raw.get("end") or "").strip()
    calendar = str(raw.get("calendar") or "").strip()
    location = str(raw.get("location") or "").strip()

    raw_all_day = raw.get("all-day") if "all-day" in raw else raw.get("all_day")
    all_day = _parse_bool_flag(raw_all_day) or (bool(start_raw) and _is_date_only(start_raw))

    start_dt = None if all_day else _parse_datetime(start_raw, default_tz=default_tz)
    end_dt = None if all_day else _parse_datetime(end_raw, default_tz=default_tz)
    if start_dt is not None and end_dt is None:
        end_dt = start_dt

    return ParsedPimEvent(
        title=title,
        start=start_raw,
        end=end_raw,
        calendar=calendar,
        location=location,
        all_day=all_day,
        start_dt=start_dt,
        end_dt=end_dt,
    )


def _normalize_envelope(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    raw_from = raw.get("from")
    sender = ""
    if isinstance(raw_from, list) and raw_from:
        first = raw_from[0]
        if isinstance(first, dict):
            sender = str(first.get("name") or first.get("email") or "").strip()
        elif first:
            sender = str(first).strip()
    elif isinstance(raw_from, dict):
        sender = str(raw_from.get("name") or raw_from.get("email") or "").strip()
    elif raw_from:
        sender = str(raw_from).strip()

    flags = raw.get("flags")
    flags_list = [str(f) for f in flags] if isinstance(flags, list) else []
    unread = "Seen" not in flags_list
    return {
        "id": str(raw.get("id") or "").strip(),
        "subject": str(raw.get("subject") or "(no subject)").strip(),
        "from": sender,
        "date": str(raw.get("date") or "").strip(),
        "flags": flags_list,
        "unread": unread,
    }


@dataclass(slots=True)
class _ComputedPimState:
    configured: bool
    stale: bool
    degraded: bool
    error_sources: list[str]
    generated_at: str | None
    cal_configured: bool
    today: list[ParsedPimEvent]
    upcoming: list[ParsedPimEvent]
    in_meeting: bool
    active_event: ParsedPimEvent | None
    next_event: ParsedPimEvent | None
    next_event_in_minutes: int | None
    mail_configured: bool
    unread_count: int
    envelopes: list[dict[str, Any]]
    contacts_configured: bool
    contacts_count: int
    errors: dict[str, str]


class PimSnapshotReader:
    """Mtime-cached, strictly read-only reader for ``$LIFEOS_CWD/PIM/state/latest.json``."""

    def __init__(
        self,
        config: PimConfig | None = None,
        *,
        tz: tzinfo | None = None,
    ) -> None:
        self._cfg = config or PimConfig()
        self._path = self._cfg.snapshot_path
        self._tz = tz
        self._cache_sig: tuple[int, int] | None = None
        self._cache_data: dict[str, Any] | None = None
        self._load_count: int = 0

    @property
    def config(self) -> PimConfig:
        return self._cfg

    @property
    def snapshot_path(self) -> Path:
        return self._path

    @property
    def load_count(self) -> int:
        """Number of actual disk reads performed (useful for verifying mtime cache hits)."""
        return self._load_count

    def _effective_tz(self) -> tzinfo:
        return self._tz if self._tz is not None else _default_local_tz()

    def _clear_cache(self) -> None:
        self._cache_sig = None
        self._cache_data = None

    def _load_raw(self) -> tuple[dict[str, Any] | None, str | None]:
        if not self._cfg.enabled:
            return None, None
        try:
            st = self._path.stat()
        except FileNotFoundError:
            self._clear_cache()
            return None, None
        except OSError as exc:
            log.warning("Could not stat PIM snapshot %s: %s", self._path, exc)
            self._clear_cache()
            return None, "PIM snapshot is unreadable."

        sig = (st.st_mtime_ns, st.st_size)
        if sig == self._cache_sig and self._cache_data is not None:
            return self._cache_data, None

        try:
            text = self._path.read_text(encoding="utf-8")
            parsed = json.loads(text)
        except (OSError, ValueError) as exc:
            log.warning("Could not read PIM snapshot %s: %s", self._path, exc)
            self._clear_cache()
            return None, "Failed to parse PIM snapshot (invalid or unreadable JSON)."

        if not isinstance(parsed, dict):
            self._clear_cache()
            return None, "Malformed PIM snapshot (expected JSON object)."

        self._cache_sig = sig
        self._cache_data = parsed
        self._load_count += 1
        return parsed, None

    def _compute_state(self, *, now: datetime | None = None) -> _ComputedPimState:
        raw, load_error = self._load_raw()
        if load_error is not None:
            errors = {"snapshot": load_error}
            return _ComputedPimState(
                configured=True,
                stale=True,
                degraded=True,
                error_sources=_sanitize_error_sources(errors),
                generated_at=None,
                cal_configured=False,
                today=[],
                upcoming=[],
                in_meeting=False,
                active_event=None,
                next_event=None,
                next_event_in_minutes=None,
                mail_configured=False,
                unread_count=0,
                envelopes=[],
                contacts_configured=False,
                contacts_count=0,
                errors=errors,
            )

        if raw is None:
            return _ComputedPimState(
                configured=False,
                stale=False,
                degraded=False,
                error_sources=[],
                generated_at=None,
                cal_configured=False,
                today=[],
                upcoming=[],
                in_meeting=False,
                active_event=None,
                next_event=None,
                next_event_in_minutes=None,
                mail_configured=False,
                unread_count=0,
                envelopes=[],
                contacts_configured=False,
                contacts_count=0,
                errors={},
            )

        raw_errors_val = raw.get("errors")
        raw_errors: dict[str, Any] = raw_errors_val if isinstance(raw_errors_val, dict) else {}
        errors: dict[str, str] = {
            str(k).strip().lower(): str(v).strip()
            for k, v in raw_errors.items()
            if str(k).strip() and str(v).strip()
        }

        if not bool(raw.get("configured")):
            error_sources = _sanitize_error_sources(errors)
            return _ComputedPimState(
                configured=False,
                stale=False,
                degraded=bool(errors),
                error_sources=error_sources,
                generated_at=raw.get("generated_at")
                if isinstance(raw.get("generated_at"), str)
                else None,
                cal_configured=False,
                today=[],
                upcoming=[],
                in_meeting=False,
                active_event=None,
                next_event=None,
                next_event_in_minutes=None,
                mail_configured=False,
                unread_count=0,
                envelopes=[],
                contacts_configured=False,
                contacts_count=0,
                errors=errors,
            )

        cur = _normalize_now(now)
        eff_tz = self._effective_tz()

        gen_raw = raw.get("generated_at")
        generated_at = gen_raw.strip() if isinstance(gen_raw, str) and gen_raw.strip() else None
        gen_dt = _parse_datetime(generated_at, default_tz=timezone.utc) if generated_at else None
        if gen_dt is None:
            stale = True
        else:
            stale_limit = timedelta(minutes=int(self._cfg.stale_after_minutes))
            stale = (cur - gen_dt) > stale_limit

        raw_cal = raw.get("calendar")
        cal_obj: dict[str, Any] = raw_cal if isinstance(raw_cal, dict) else {}
        cal_configured = bool(cal_obj.get("configured", False))
        raw_today_val = cal_obj.get("today")
        if cal_configured and raw_today_val is not None and not isinstance(raw_today_val, list):
            errors.setdefault("calendar", "Malformed calendar.today payload in snapshot.")
        raw_today: list[Any] = raw_today_val if isinstance(raw_today_val, list) else []
        raw_upcoming_val = cal_obj.get("upcoming")
        if (
            cal_configured
            and raw_upcoming_val is not None
            and not isinstance(raw_upcoming_val, list)
        ):
            errors.setdefault("calendar", "Malformed calendar.upcoming payload in snapshot.")
        raw_upcoming: list[Any] = raw_upcoming_val if isinstance(raw_upcoming_val, list) else []

        today_events = [
            ev for item in raw_today if (ev := _parse_event(item, default_tz=eff_tz)) is not None
        ]
        upcoming_events = [
            ev for item in raw_upcoming if (ev := _parse_event(item, default_tz=eff_tz)) is not None
        ]

        # Active meeting: non-all-day events satisfying start <= now < end (dedup across today + upcoming)
        active_by_fp: dict[str, ParsedPimEvent] = {}
        for ev in (*today_events, *upcoming_events):
            if (
                not ev.all_day
                and ev.start_dt is not None
                and ev.end_dt is not None
                and ev.start_dt <= cur < ev.end_dt
                and ev.fingerprint not in active_by_fp
            ):
                active_by_fp[ev.fingerprint] = ev
        active_candidates = sorted(active_by_fp.values(), key=lambda e: e.start_dt or cur)
        active_event = active_candidates[0] if active_candidates else None
        in_meeting = active_event is not None

        # Next upcoming non-all-day event (preferring today, falling back to upcoming)
        future_by_fp: dict[str, ParsedPimEvent] = {}
        for ev in (*today_events, *upcoming_events):
            if ev.all_day or ev.start_dt is None:
                continue
            if ev.start_dt > cur and ev.fingerprint not in future_by_fp:
                future_by_fp[ev.fingerprint] = ev
        future_events = sorted(future_by_fp.values(), key=lambda e: e.start_dt or cur)
        next_event = future_events[0] if future_events else None
        next_event_in_minutes: int | None = None
        if next_event is not None and next_event.start_dt is not None:
            delta_s = (next_event.start_dt - cur).total_seconds()
            next_event_in_minutes = max(1, int(math.ceil(delta_s / 60.0)))

        raw_mail = raw.get("mail")
        mail_obj: dict[str, Any] = raw_mail if isinstance(raw_mail, dict) else {}
        mail_configured = bool(mail_obj.get("configured", False))
        raw_env_val = mail_obj.get("envelopes")
        if mail_configured and raw_env_val is not None and not isinstance(raw_env_val, list):
            errors.setdefault("mail", "Malformed mail.envelopes payload in snapshot.")
        raw_envelopes: list[Any] = raw_env_val if isinstance(raw_env_val, list) else []
        envelopes = [env for item in raw_envelopes if (env := _normalize_envelope(item))]
        raw_unread = mail_obj.get("unread_count")
        if isinstance(raw_unread, int) and not isinstance(raw_unread, bool):
            unread_count = max(0, raw_unread)
        else:
            unread_count = sum(1 for env in envelopes if env.get("unread"))

        raw_contacts = raw.get("contacts")
        contacts_obj: dict[str, Any] = raw_contacts if isinstance(raw_contacts, dict) else {}
        contacts_configured = bool(contacts_obj.get("configured", False))
        raw_contacts_count = contacts_obj.get("count")
        contacts_count = (
            max(0, int(raw_contacts_count))
            if isinstance(raw_contacts_count, int) and not isinstance(raw_contacts_count, bool)
            else 0
        )

        error_sources = _sanitize_error_sources(errors)
        degraded = bool(errors)

        return _ComputedPimState(
            configured=True,
            stale=stale,
            degraded=degraded,
            error_sources=error_sources,
            generated_at=generated_at,
            cal_configured=cal_configured,
            today=today_events,
            upcoming=upcoming_events,
            in_meeting=in_meeting,
            active_event=active_event,
            next_event=next_event,
            next_event_in_minutes=next_event_in_minutes,
            mail_configured=mail_configured,
            unread_count=unread_count,
            envelopes=envelopes,
            contacts_configured=contacts_configured,
            contacts_count=contacts_count,
            errors=errors,
        )

    def summary(self, *, now: datetime | None = None) -> PimSummaryResponse:
        """Return strictly non-PII counts and status (ZERO titles/locations/subjects/senders)."""
        st = self._compute_state(now=now)
        return PimSummaryResponse(
            configured=st.configured,
            stale=st.stale,
            degraded=st.degraded,
            error_sources=st.error_sources,
            generated_at=st.generated_at,
            today_event_count=len(st.today),
            upcoming_event_count=len(st.upcoming),
            unread_count=st.unread_count,
            contacts_count=st.contacts_count,
            in_meeting=st.in_meeting,
            next_event_in_minutes=st.next_event_in_minutes,
        )

    def ui_snapshot(self, *, now: datetime | None = None) -> PimUiSnapshotResponse:
        """Return full read-only Agenda & Inbox projection (strictly for UI-cookie GET /ui/pim)."""
        st = self._compute_state(now=now)
        return PimUiSnapshotResponse(
            configured=st.configured,
            stale=st.stale,
            degraded=st.degraded,
            generated_at=st.generated_at,
            in_meeting=st.in_meeting,
            active_event=st.active_event.to_ui_dict() if st.active_event is not None else None,
            next_event=st.next_event.to_ui_dict() if st.next_event is not None else None,
            next_event_in_minutes=st.next_event_in_minutes,
            calendar={
                "configured": st.cal_configured,
                "today": [ev.to_ui_dict() for ev in st.today],
                "upcoming": [ev.to_ui_dict() for ev in st.upcoming],
            },
            mail={
                "configured": st.mail_configured,
                "unread_count": st.unread_count,
                "envelopes": st.envelopes,
            },
            contacts={
                "configured": st.contacts_configured,
                "count": st.contacts_count,
            },
            errors=st.errors,
        )

    def due_reminders(
        self,
        *,
        now: datetime | None = None,
        lead_minutes: int | None = None,
    ) -> list[PimReminderCandidate]:
        """Return non-all-day events starting within (now - 2m, now + lead_minutes]."""
        if not self._cfg.enabled or not self._cfg.reminder_enabled:
            return []
        st = self._compute_state(now=now)
        if not st.configured or st.stale or "calendar" in st.errors or "snapshot" in st.errors:
            return []
        if not st.today and not st.upcoming:
            return []

        cur = _normalize_now(now)
        lead = int(lead_minutes if lead_minutes is not None else self._cfg.reminder_lead_minutes)
        earliest = cur - timedelta(minutes=2)
        latest = cur + timedelta(minutes=lead)

        candidates: list[PimReminderCandidate] = []
        seen_fps: set[str] = set()
        for ev in (*st.today, *st.upcoming):
            if ev.all_day or ev.start_dt is None:
                continue
            if ev.end_dt is not None and ev.end_dt > ev.start_dt and cur >= ev.end_dt:
                continue
            if not (earliest <= ev.start_dt <= latest):
                continue
            fp = ev.fingerprint
            if fp in seen_fps:
                continue
            seen_fps.add(fp)
            delta_s = (ev.start_dt - cur).total_seconds()
            mins = max(0, int(math.ceil(delta_s / 60.0))) if delta_s > 0 else 0
            candidates.append(
                PimReminderCandidate(
                    fingerprint=fp,
                    title=ev.title,
                    start=ev.start,
                    end=ev.end,
                    calendar=ev.calendar,
                    location=ev.location,
                    minutes_until=mins,
                )
            )
        candidates.sort(key=lambda c: (c.minutes_until, c.start, c.title))
        return candidates


__all__ = [
    "ParsedPimEvent",
    "PimReminderCandidate",
    "PimSnapshotReader",
    "event_fingerprint",
]
