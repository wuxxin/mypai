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

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any, Literal

from mypai.gateway.config import PimConfig
from mypai.gateway.open_loops import (
    OpenLoopsSnapshot,
    read_open_loops,
    resolve_open_loops_path,
    snapshot_to_context,
)
from mypai.gateway.pim_backend import (
    CalDavBackend,
    CalDavSettings,
    CardDavBackend,
    CardDavSettings,
    ImapBackend,
    ImapSettings,
    PimBackendError,
    PimNotConfiguredError,
    PimPolicyError,
)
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
_INACTIVE_EVENT_STATUSES: frozenset[str] = frozenset({"cancelled", "canceled", "declined"})


def _parse_date_only(raw: str) -> date | None:
    text = raw.strip()
    if _DATE_ONLY_ISO_RE.fullmatch(text):
        try:
            return date.fromisoformat(text)
        except ValueError:
            return None
    if _DATE_ONLY_EU_RE.fullmatch(text):
        try:
            return datetime.strptime(text, "%d.%m.%Y").date()
        except ValueError:
            return None
    return None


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
    busy: bool = True

    @property
    def fingerprint(self) -> str:
        return event_fingerprint(self.calendar, self.start, self.title)

    @property
    def canonical_key(self) -> str:
        """Timestamp-normalized key deduplicating identical events formatted as Z vs +00:00."""
        start_key = self.start_dt.isoformat() if self.start_dt is not None else self.start
        return event_fingerprint(self.calendar, start_key, self.title)

    def local_start_date(self, tz: tzinfo) -> date | None:
        if self.start_dt is not None:
            return self.start_dt.astimezone(tz).date()
        return _parse_date_only(self.start)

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

    status_raw = str(raw.get("status") or raw.get("partstat") or "").strip().lower()
    transp_raw = str(raw.get("transparency") or raw.get("transp") or "").strip().lower()
    is_free = _parse_bool_flag(raw.get("free")) or transp_raw in ("transparent", "free")
    busy = (status_raw not in _INACTIVE_EVENT_STATUSES) and (not is_free)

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
        busy=busy,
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
        lifeos_cwd: Path | str | None = None,
        open_loops_path: Path | str | None = None,
    ) -> None:
        self._cfg = config or PimConfig()
        self._path = self._cfg.snapshot_path
        self._tz = tz
        self._lifeos_cwd: Path | None = (
            Path(lifeos_cwd).expanduser() if lifeos_cwd is not None else None
        )
        self._open_loops_path: Path | None = (
            Path(open_loops_path).expanduser() if open_loops_path is not None else None
        )
        self._cache_sig: tuple[int, int] | None = None
        self._cache_data: dict[str, Any] | None = None
        self._load_count: int = 0
        self._open_loops_cache_sig: tuple[str, int, int] | None = None
        self._open_loops_cache_snap: OpenLoopsSnapshot | None = None
        self._open_loops_load_count: int = 0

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

    @property
    def open_loops_load_count(self) -> int:
        """Number of actual open-loops disk reads performed (verifies mtime caching)."""
        return self._open_loops_load_count

    def _effective_lifeos_cwd(self) -> Path | None:
        if self._lifeos_cwd is not None:
            return self._lifeos_cwd
        if self._path.parent.name == "state" and self._path.parent.parent.name == "PIM":
            return self._path.parent.parent.parent
        return None

    def open_loops(self, *, max_items: int = 20) -> OpenLoopsSnapshot:
        """Return mtime-cached, fail-soft LifeOS OpenLoops snapshot (zero steady-state polling)."""
        if not self._cfg.enabled:
            return OpenLoopsSnapshot()
        bounded_max = max(1, min(int(max_items), 500))
        resolved = resolve_open_loops_path(
            self._open_loops_path,
            lifeos_cwd=self._effective_lifeos_cwd(),
        )
        if resolved is None:
            self._open_loops_cache_sig = None
            self._open_loops_cache_snap = None
            return OpenLoopsSnapshot()
        try:
            st = resolved.stat()
        except OSError:
            self._open_loops_cache_sig = None
            self._open_loops_cache_snap = None
            return OpenLoopsSnapshot()

        sig = (str(resolved), st.st_mtime_ns, st.st_size)
        if sig == self._open_loops_cache_sig and self._open_loops_cache_snap is not None:
            snap = self._open_loops_cache_snap
        else:
            snap = read_open_loops(path=resolved, max_items=500)
            self._open_loops_cache_sig = sig
            self._open_loops_cache_snap = snap
            self._open_loops_load_count += 1
        if len(snap.loops) > bounded_max:
            return snap.model_copy(update={"loops": snap.loops[:bounded_max]})
        return snap

    def open_loops_context(self, *, max_items: int = 20) -> dict[str, Any]:
        """Return JSON-serializable OpenLoops summary payload (mtime-cached, fail-soft)."""
        return snapshot_to_context(self.open_loops(max_items=max_items))

    def state_with_open_loops(
        self,
        *,
        now: datetime | None = None,
        max_open_loops: int = 20,
    ) -> dict[str, Any]:
        """Return UI PIM projection combined with mtime-cached OpenLoops state (UI-cookie only)."""
        payload = self.ui_snapshot(now=now).model_dump(mode="json")
        payload["open_loops"] = self.open_loops_context(max_items=max_open_loops)
        return payload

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

        # Active meeting: busy non-all-day events satisfying start <= now < end (dedup across today + upcoming)
        active_by_key: dict[str, ParsedPimEvent] = {}
        for ev in (*today_events, *upcoming_events):
            if (
                ev.busy
                and not ev.all_day
                and ev.start_dt is not None
                and ev.end_dt is not None
                and ev.start_dt <= cur < ev.end_dt
                and ev.canonical_key not in active_by_key
            ):
                active_by_key[ev.canonical_key] = ev
        active_candidates = sorted(active_by_key.values(), key=lambda e: e.start_dt or cur)
        active_event = active_candidates[0] if active_candidates else None
        in_meeting = active_event is not None

        # Next upcoming busy non-all-day event (preferring today, falling back to upcoming)
        future_by_key: dict[str, ParsedPimEvent] = {}
        for ev in (*today_events, *upcoming_events):
            if not ev.busy or ev.all_day or ev.start_dt is None:
                continue
            if ev.start_dt > cur and ev.canonical_key not in future_by_key:
                future_by_key[ev.canonical_key] = ev
        future_events = sorted(future_by_key.values(), key=lambda e: e.start_dt or cur)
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
        lead = max(
            1, int(lead_minutes if lead_minutes is not None else self._cfg.reminder_lead_minutes)
        )
        earliest = cur - timedelta(minutes=2)
        latest = cur + timedelta(minutes=lead)

        candidates: list[PimReminderCandidate] = []
        seen_keys: set[str] = set()
        for ev in (*st.today, *st.upcoming):
            if not ev.busy or ev.all_day or ev.start_dt is None:
                continue
            if ev.end_dt is not None and ev.end_dt > ev.start_dt and cur >= ev.end_dt:
                continue
            if not (earliest <= ev.start_dt <= latest):
                continue
            canon = ev.canonical_key
            if canon in seen_keys:
                continue
            seen_keys.add(canon)
            fp = ev.fingerprint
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

    def ritual_context(
        self,
        *,
        ritual: Literal["morning", "evening"] = "morning",
        now: datetime | None = None,
        max_events: int = 10,
        max_unread_mail: int = 8,
        max_open_loops: int = 10,
    ) -> dict[str, Any]:
        """Build structured PIM agenda + unread mail + open loops context for ConversationStarter rituals."""
        return build_ritual_pim_context(
            self,
            ritual=ritual,
            now=now,
            max_events=max_events,
            max_unread_mail=max_unread_mail,
            max_open_loops=max_open_loops,
        )


def _format_event_brief_line(ev: ParsedPimEvent, *, tz: tzinfo) -> str:
    if ev.all_day:
        time_label = "all-day"
    elif ev.start_dt is not None:
        start_local = ev.start_dt.astimezone(tz).strftime("%H:%M")
        if ev.end_dt is not None and ev.end_dt > ev.start_dt:
            end_local = ev.end_dt.astimezone(tz).strftime("%H:%M")
            time_label = f"{start_local}–{end_local}"
        else:
            time_label = start_local
    else:
        time_label = ev.start or "TBD"
    parts = [f"- **{time_label}** {ev.title}"]
    meta: list[str] = []
    if ev.calendar:
        meta.append(ev.calendar)
    if ev.location:
        meta.append(ev.location)
    if meta:
        parts.append(f"({', '.join(meta)})")
    return " ".join(parts)


def build_ritual_pim_context(
    reader: PimSnapshotReader,
    *,
    ritual: Literal["morning", "evening"] = "morning",
    now: datetime | None = None,
    max_events: int = 10,
    max_unread_mail: int = 8,
    max_open_loops: int = 10,
) -> dict[str, Any]:
    """Build structured zero-LLM PIM briefing context for morning/evening ConversationStarter rituals.

    Includes today's agenda, tomorrow's agenda, unread mail envelopes, and LifeOS open loops
    (titles, times, calendars, locations, and mail subject/sender/date only — never raw
    descriptions or bodies).
    """
    st = reader._compute_state(now=now)
    cur = _normalize_now(now)
    eff_tz = reader._effective_tz()
    today_date = cur.astimezone(eff_tz).date()
    tomorrow_date = today_date + timedelta(days=1)

    ev_cap = max(1, int(max_events))
    mail_cap = max(1, int(max_unread_mail))

    def _sort_key(ev: ParsedPimEvent) -> tuple[int, datetime, str]:
        return (0 if ev.all_day else 1, ev.start_dt or cur, ev.title.lower())

    today_by_key: dict[str, ParsedPimEvent] = {}
    for ev in st.today:
        if ev.busy and ev.canonical_key not in today_by_key:
            today_by_key[ev.canonical_key] = ev
    for ev in st.upcoming:
        if ev.busy and ev.local_start_date(eff_tz) == today_date:
            today_by_key.setdefault(ev.canonical_key, ev)
    today_sorted = sorted(today_by_key.values(), key=_sort_key)[:ev_cap]

    tomorrow_by_key: dict[str, ParsedPimEvent] = {}
    for ev in st.upcoming:
        if ev.busy and ev.local_start_date(eff_tz) == tomorrow_date:
            tomorrow_by_key.setdefault(ev.canonical_key, ev)
    tomorrow_sorted = sorted(tomorrow_by_key.values(), key=_sort_key)[:ev_cap]

    unread_items: list[dict[str, Any]] = [
        {
            "id": str(env.get("id") or ""),
            "subject": str(env.get("subject") or "(no subject)"),
            "from": str(env.get("from") or ""),
            "date": str(env.get("date") or ""),
        }
        for env in st.envelopes
        if env.get("unread")
    ][:mail_cap]

    md_lines: list[str] = []
    if not st.configured:
        md_lines.append("_PIM snapshot not configured._")
    else:
        status_flags: list[str] = []
        if st.stale:
            status_flags.append("stale snapshot")
        if st.degraded:
            status_flags.append(f"degraded: {', '.join(st.error_sources) or 'error'}")
        if status_flags:
            md_lines.append(f"_Notice: {'; '.join(status_flags)}._")

        def _append_agenda_section(heading: str, events: list[ParsedPimEvent]) -> None:
            md_lines.append(f"#### {heading}")
            if events:
                md_lines.extend(_format_event_brief_line(ev, tz=eff_tz) for ev in events)
            else:
                md_lines.append("- None scheduled.")

        if ritual == "evening":
            _append_agenda_section("Tomorrow's Agenda", tomorrow_sorted)
            if today_sorted:
                _append_agenda_section("Today's Events", today_sorted)
        else:
            _append_agenda_section("Today's Agenda", today_sorted)
            if tomorrow_sorted:
                _append_agenda_section("Tomorrow Preview", tomorrow_sorted)

        md_lines.append(f"#### Unread Mail ({st.unread_count})")
        if not st.mail_configured:
            md_lines.append("- Mail not configured.")
        elif unread_items:
            for item in unread_items:
                sender = f" — {item['from']}" if item["from"] else ""
                md_lines.append(f"- {item['subject']}{sender}")
            if st.unread_count > len(unread_items):
                md_lines.append(f"- _(+{st.unread_count - len(unread_items)} more unread)_")
        elif st.unread_count > 0:
            md_lines.append(f"- {st.unread_count} unread message(s).")
        else:
            md_lines.append("- Inbox clear.")

    open_loops_ctx = reader.open_loops_context(max_items=max_open_loops)
    if open_loops_ctx.get("available") and int(open_loops_ctx.get("count") or 0) > 0:
        ol_count = int(open_loops_ctx["count"])
        ol_oldest = int(open_loops_ctx.get("oldest_age_days") or 0)
        md_lines.append(f"#### Open Loops ({ol_count}, oldest {ol_oldest}d)")
        summary_lines = open_loops_ctx.get("summary_lines") or []
        if summary_lines:
            md_lines.extend(str(line) for line in summary_lines[:5])
        else:
            for item in (open_loops_ctx.get("top_loops") or [])[:5]:
                title = str(item.get("title") or item.get("id") or "")
                age = int(item.get("age_days") or 0)
                md_lines.append(f"- {title} ({age}d)")

    return {
        "ritual": ritual,
        "configured": st.configured,
        "stale": st.stale,
        "degraded": st.degraded,
        "generated_at": st.generated_at,
        "in_meeting": st.in_meeting,
        "active_event": st.active_event.to_ui_dict() if st.active_event is not None else None,
        "next_event": st.next_event.to_ui_dict() if st.next_event is not None else None,
        "next_event_in_minutes": st.next_event_in_minutes,
        "today_events": [ev.to_ui_dict() for ev in today_sorted],
        "tomorrow_events": [ev.to_ui_dict() for ev in tomorrow_sorted],
        "upcoming_count": len(st.upcoming),
        "mail": {
            "configured": st.mail_configured,
            "unread_count": st.unread_count,
            "unread_items": unread_items,
        },
        "open_loops": open_loops_ctx,
        "errors": dict(st.errors),
        "markdown": "\n".join(md_lines),
    }


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(path.parent, 0o700)
    except OSError:
        pass
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


class PimService(PimSnapshotReader):
    """Gateway-owned sole PIM vault service (pure-Python IMAP/CalDAV/CardDAV + snapshot).

    Extends ``PimSnapshotReader`` so existing zero-LLM snapshot readers, lifecycle
    reminders, and ritual briefings continue seamlessly while Gateway executes all
    IMAP/CalDAV/CardDAV operations directly using Gateway-only ``PIM_*`` credentials.

    HARD SECURITY INVARIANT: strictly read-only & reversible operations ONLY
    (zero SMTP send, zero permanent mail deletion/expunge, zero DAV DELETE).
    """

    def __init__(
        self,
        config: PimConfig | None = None,
        *,
        db: Any = None,
        event_bus: Any = None,
        tz: tzinfo | None = None,
        lifeos_cwd: Path | str | None = None,
        open_loops_path: Path | str | None = None,
        env: Mapping[str, str] | None = None,
        imap_backend: ImapBackend | None = None,
        caldav_backend: CalDavBackend | None = None,
        carddav_backend: CardDavBackend | None = None,
    ) -> None:
        super().__init__(
            config=config,
            tz=tz,
            lifeos_cwd=lifeos_cwd,
            open_loops_path=open_loops_path,
        )
        self._db = db
        self._event_bus = event_bus
        self._env = env
        self._imap_override = imap_backend
        self._caldav_override = caldav_backend
        self._carddav_override = carddav_backend

    @property
    def root_dir(self) -> Path:
        return self._cfg.root_dir

    def _effective_env(self) -> Mapping[str, str]:
        return os.environ if self._env is None else self._env

    def _imap(self) -> ImapBackend:
        if self._imap_override is not None:
            return self._imap_override
        return ImapBackend(ImapSettings.from_env(self._effective_env(), self._cfg))

    def _caldav(self) -> CalDavBackend:
        if self._caldav_override is not None:
            return self._caldav_override
        return CalDavBackend(CalDavSettings.from_env(self._effective_env(), self._cfg))

    def _carddav(self) -> CardDavBackend:
        if self._carddav_override is not None:
            return self._carddav_override
        return CardDavBackend(CardDavSettings.from_env(self._effective_env(), self._cfg))

    def _scrub_secret_error(self, exc: Exception | str) -> str:
        text = str(exc).strip()[:240]
        env = self._effective_env()
        for key in (
            "PIM_IMAP_PASSWORD",
            "PIM_CALDAV_PASSWORD",
            "PIM_CALDAV_BEARER_TOKEN",
            "PIM_CARDDAV_PASSWORD",
            "PIM_CARDDAV_BEARER_TOKEN",
        ):
            secret = (env.get(key) or "").strip()
            if secret and secret in text:
                text = text.replace(secret, "[REDACTED]")
        return text

    async def _record_audit(
        self,
        action: str,
        *,
        status: Literal["ok", "error", "denied"],
        account: str = "",
        target_ref: str | None = None,
        error_summary: str | None = None,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> None:
        if self._db is None:
            return
        audit_id = f"PA-{uuid.uuid4().hex[:16]}"
        clean_err = self._scrub_secret_error(error_summary) if error_summary else None
        clean_target = (str(target_ref).strip()[:160]) if target_ref else None
        record_fn = getattr(self._db, "record_pim_audit", None)
        if callable(record_fn):
            try:
                await record_fn(
                    id=audit_id,
                    token_id=caller_token_id or f"role:{caller_role or 'unknown'}",
                    role=caller_role or "unknown",
                    caller_source=caller_source or "",
                    action=action,
                    account=account or "",
                    target_ref=clean_target,
                    status=status,
                    error_summary=clean_err,
                )
            except Exception:
                log.debug("Failed to record PIM audit via DB hook", exc_info=True)
            return
        if getattr(self._db, "_pool", None) is None:
            return
        try:
            await self._db.pool.execute(
                """
                INSERT INTO pim_audit_log (
                    id, token_id, role, caller_source, action, account,
                    target_ref, status, error_summary
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                audit_id,
                caller_token_id or f"role:{caller_role or 'unknown'}",
                caller_role or "unknown",
                caller_source or "",
                action,
                account or "",
                clean_target,
                status,
                clean_err,
            )
        except Exception:
            log.debug("Failed to insert pim_audit_log row", exc_info=True)

    async def _upsert_cache_state(
        self,
        cache_key: str,
        *,
        kind: Literal["mail", "calendar", "contacts", "snapshot"],
        account: str = "",
        etag: str | None = None,
        item_count: int = 0,
        status: Literal["ok", "stale", "degraded", "error"] = "ok",
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        synced_at: datetime | None = None,
        expires_at: datetime | None = None,
    ) -> None:
        if self._db is None:
            return
        clean_err = self._scrub_secret_error(error_summary) if error_summary else None
        count = max(0, int(item_count))
        meta = dict(metadata or {})
        upsert_fn = getattr(self._db, "upsert_pim_cache_state", None)
        if callable(upsert_fn):
            try:
                await upsert_fn(
                    cache_key=cache_key,
                    kind=kind,
                    account=account or "",
                    etag=etag,
                    item_count=count,
                    status=status,
                    error_summary=clean_err,
                    metadata_json=meta,
                    last_synced_at=synced_at,
                    expires_at=expires_at,
                )
            except Exception:
                log.debug("Failed to upsert pim_cache_state via DB hook", exc_info=True)
            return
        if getattr(self._db, "_pool", None) is None:
            return
        try:
            await self._db.pool.execute(
                """
                INSERT INTO pim_cache_state (
                    cache_key, kind, account, etag, item_count, status,
                    error_summary, metadata_json, last_synced_at, expires_at, updated_at
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, now())
                ON CONFLICT (cache_key) DO UPDATE
                    SET kind = EXCLUDED.kind,
                        account = EXCLUDED.account,
                        etag = EXCLUDED.etag,
                        item_count = EXCLUDED.item_count,
                        status = EXCLUDED.status,
                        error_summary = EXCLUDED.error_summary,
                        metadata_json = EXCLUDED.metadata_json,
                        last_synced_at = EXCLUDED.last_synced_at,
                        expires_at = EXCLUDED.expires_at,
                        updated_at = now()
                """,
                cache_key,
                kind,
                account or "",
                etag,
                count,
                status,
                clean_err,
                meta,
                synced_at,
                expires_at,
            )
        except Exception:
            log.debug("Failed to upsert pim_cache_state row", exc_info=True)

    def _publish_event(self, action: str, data: dict[str, Any] | None = None) -> None:
        if self._event_bus is not None and hasattr(self._event_bus, "publish"):
            try:
                self._event_bus.publish("pim", {"action": action, **(data or {})})
            except Exception:
                log.debug("Could not publish pim bus event", exc_info=True)

    def status(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Return strictly non-secret configuration and snapshot health status."""
        imap = self._imap()
        caldav = self._caldav()
        carddav = self._carddav()
        snap_summary = self.summary(now=now)
        any_backend = imap.configured or caldav.configured or carddav.configured
        return {
            "enabled": bool(self._cfg.enabled),
            "configured": any_backend or snap_summary.configured,
            "backends_configured": any_backend,
            "root_dir": str(self._cfg.root_dir),
            "snapshot_path": str(self.snapshot_path),
            "snapshot_exists": self.snapshot_path.is_file(),
            "domains": {
                "mail": imap.settings.non_secret_status(),
                "calendar": caldav.settings.non_secret_status(),
                "contacts": carddav.settings.non_secret_status(),
            },
            "summary": snap_summary.model_dump(mode="json"),
        }

    async def sync(
        self,
        *,
        days: int | None = None,
        mail_limit: int | None = None,
        now: datetime | None = None,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        """Pull fresh IMAP/CalDAV/CardDAV state, write ``latest.json``, and record DB metadata."""
        if not self._cfg.enabled:
            raise PimBackendError("PIM service is disabled in gateway config")

        cur = _normalize_now(now)
        eff_tz = self._effective_tz()
        today_local = cur.astimezone(eff_tz).date()
        eff_days = max(1, min(int(days if days is not None else self._cfg.sync_days), 90))
        eff_mail_limit = max(
            1, min(int(mail_limit if mail_limit is not None else self._cfg.mail_limit), 200)
        )
        expires_at = cur + timedelta(minutes=int(self._cfg.stale_after_minutes))

        imap = self._imap()
        caldav = self._caldav()
        carddav = self._carddav()

        errors: dict[str, str] = {}

        # 1. Calendar (CalDAV)
        cal_section: dict[str, Any] = {
            "configured": caldav.configured,
            "days": eff_days,
            "today": [],
            "upcoming": [],
        }
        if caldav.configured:
            try:
                day_start_local = datetime(
                    today_local.year, today_local.month, today_local.day, tzinfo=eff_tz
                )
                cal_res = await caldav.list_events(
                    start=day_start_local.astimezone(timezone.utc),
                    end=(day_start_local + timedelta(days=eff_days)).astimezone(timezone.utc),
                    days=eff_days,
                )
                all_events = cal_res.get("events") or []
                today_list: list[dict[str, Any]] = []
                upcoming_list: list[dict[str, Any]] = []
                for raw_ev in all_events:
                    # Strip description before persisting into UI snapshot to avoid leaking notes
                    sanitized_ev = {
                        "uid": str(raw_ev.get("uid") or ""),
                        "title": str(raw_ev.get("title") or "(untitled)"),
                        "start": str(raw_ev.get("start") or ""),
                        "end": str(raw_ev.get("end") or ""),
                        "start-long": str(raw_ev.get("start-long") or raw_ev.get("start") or ""),
                        "end-long": str(raw_ev.get("end-long") or raw_ev.get("end") or ""),
                        "calendar": str(raw_ev.get("calendar") or ""),
                        "location": str(raw_ev.get("location") or ""),
                        "all-day": bool(raw_ev.get("all_day", False)),
                        "status": str(raw_ev.get("status") or ""),
                        "transparency": str(raw_ev.get("transparency") or ""),
                    }
                    parsed_ev = _parse_event(sanitized_ev, default_tz=eff_tz)
                    if parsed_ev is not None and parsed_ev.local_start_date(eff_tz) == today_local:
                        today_list.append(sanitized_ev)
                    upcoming_list.append(sanitized_ev)
                cal_section["today"] = today_list
                cal_section["upcoming"] = upcoming_list
                await self._upsert_cache_state(
                    f"calendar:{caldav.settings.calendar_name}",
                    kind="calendar",
                    account=caldav.settings.calendar_name,
                    item_count=len(upcoming_list),
                    status="ok",
                    metadata={"today_count": len(today_list), "days": eff_days},
                    synced_at=cur,
                    expires_at=expires_at,
                )
            except Exception as exc:
                err_msg = self._scrub_secret_error(exc)
                errors["calendar"] = err_msg
                await self._upsert_cache_state(
                    f"calendar:{caldav.settings.calendar_name}",
                    kind="calendar",
                    account=caldav.settings.calendar_name,
                    item_count=0,
                    status="error",
                    error_summary=err_msg,
                    synced_at=cur,
                )

        # 2. Mail (IMAP)
        mail_section: dict[str, Any] = {
            "configured": imap.configured,
            "unread_count": 0,
            "envelopes": [],
        }
        if imap.configured:
            try:
                mail_res = await imap.list_messages(limit=eff_mail_limit)
                envelopes = [
                    {
                        "id": str(env.get("id") or ""),
                        "subject": str(env.get("subject") or "(no subject)"),
                        "from": env.get("from") or "",
                        "date": str(env.get("date") or ""),
                        "flags": list(env.get("flags") or []),
                    }
                    for env in (mail_res.get("envelopes") or [])
                ]
                unread_count = int(mail_res.get("unread_count") or 0)
                mail_section["unread_count"] = unread_count
                mail_section["envelopes"] = envelopes
                await self._upsert_cache_state(
                    f"mail:{imap.settings.account}:{imap.settings.default_folder}",
                    kind="mail",
                    account=imap.settings.account,
                    item_count=len(envelopes),
                    status="ok",
                    metadata={
                        "folder": imap.settings.default_folder,
                        "unread_count": unread_count,
                    },
                    synced_at=cur,
                    expires_at=expires_at,
                )
            except Exception as exc:
                err_msg = self._scrub_secret_error(exc)
                errors["mail"] = err_msg
                await self._upsert_cache_state(
                    f"mail:{imap.settings.account}:{imap.settings.default_folder}",
                    kind="mail",
                    account=imap.settings.account,
                    item_count=0,
                    status="error",
                    error_summary=err_msg,
                    synced_at=cur,
                )

        # 3. Contacts (CardDAV)
        contacts_section: dict[str, Any] = {
            "configured": carddav.configured,
            "count": 0,
        }
        if carddav.configured:
            try:
                contacts_res = await carddav.list_contacts(limit=1000)
                c_count = int(contacts_res.get("count") or 0)
                contacts_section["count"] = c_count
                await self._upsert_cache_state(
                    "contacts:default",
                    kind="contacts",
                    account="default",
                    item_count=c_count,
                    status="ok",
                    synced_at=cur,
                    expires_at=expires_at,
                )
            except Exception as exc:
                err_msg = self._scrub_secret_error(exc)
                errors["contacts"] = err_msg
                await self._upsert_cache_state(
                    "contacts:default",
                    kind="contacts",
                    account="default",
                    item_count=0,
                    status="error",
                    error_summary=err_msg,
                    synced_at=cur,
                )

        any_configured = imap.configured or caldav.configured or carddav.configured
        snapshot_payload: dict[str, Any] = {
            "schema_version": 1,
            "generated_at": cur.isoformat(),
            "configured": any_configured,
            "calendar": cal_section,
            "mail": mail_section,
            "contacts": contacts_section,
            "errors": errors,
        }

        if any_configured:
            await asyncio.to_thread(_write_json_atomic, self.snapshot_path, snapshot_payload)
            self._clear_cache()

        snap_status: Literal["ok", "degraded"] = "degraded" if errors else "ok"
        await self._upsert_cache_state(
            "snapshot:latest",
            kind="snapshot",
            account="gateway",
            item_count=len(cal_section["upcoming"]) + len(mail_section["envelopes"]),
            status=snap_status,
            error_summary="; ".join(f"{k}: {v}" for k, v in sorted(errors.items())) or None,
            metadata={"configured": any_configured, "error_sources": sorted(errors.keys())},
            synced_at=cur,
            expires_at=expires_at,
        )
        await self._record_audit(
            "snapshot_refresh",
            status="error"
            if (
                any_configured
                and len(errors)
                == sum(1 for b in (imap.configured, caldav.configured, carddav.configured) if b)
            )
            else "ok",
            account="gateway",
            target_ref=str(self.snapshot_path.name),
            error_summary="; ".join(f"{k}: {v}" for k, v in sorted(errors.items())) or None,
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )

        summary_obj = self.summary(now=cur)
        self._publish_event(
            "synced",
            {
                "configured": summary_obj.configured,
                "degraded": summary_obj.degraded,
                "unread_count": summary_obj.unread_count,
                "today_event_count": summary_obj.today_event_count,
            },
        )
        return {
            "ok": True,
            "configured": any_configured,
            "degraded": bool(errors),
            "generated_at": cur.isoformat(),
            "snapshot_path": str(self.snapshot_path),
            "summary": summary_obj.model_dump(mode="json"),
            "errors": errors,
        }

    async def mail_list(
        self,
        *,
        folder: str | None = None,
        limit: int = 20,
        query: str | None = None,
        unread_only: bool = False,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        imap = self._imap()
        try:
            res = await imap.list_messages(
                folder=folder, limit=limit, query=query, unread_only=unread_only
            )
        except Exception as exc:
            await self._record_audit(
                "mail_list",
                status="error",
                account=imap.settings.account,
                target_ref=folder or imap.settings.default_folder,
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "mail_list",
            status="ok",
            account=imap.settings.account,
            target_ref=res.get("folder"),
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        return res

    async def mail_read(
        self,
        message_id: str,
        *,
        folder: str | None = None,
        max_body_chars: int = 32768,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        imap = self._imap()
        try:
            res = await imap.read_message(message_id, folder=folder, max_body_chars=max_body_chars)
        except Exception as exc:
            await self._record_audit(
                "mail_read",
                status="error",
                account=imap.settings.account,
                target_ref=f"{folder or imap.settings.default_folder}:{message_id}",
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "mail_read",
            status="ok",
            account=imap.settings.account,
            target_ref=f"{res.get('folder')}:{res.get('uid')}",
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        return res

    async def mail_draft(
        self,
        *,
        to: str,
        subject: str,
        body: str,
        cc: str | None = None,
        reply_to_message_id: str | None = None,
        drafts_folder: str | None = None,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        imap = self._imap()
        try:
            res = await imap.create_draft(
                to=to,
                subject=subject,
                body=body,
                cc=cc,
                reply_to_message_id=reply_to_message_id,
                drafts_folder=drafts_folder,
            )
        except Exception as exc:
            await self._record_audit(
                "mail_draft",
                status="error",
                account=imap.settings.account,
                target_ref=drafts_folder or imap.settings.drafts_folder,
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "mail_draft",
            status="ok",
            account=imap.settings.account,
            target_ref=f"{res.get('folder')}:{res.get('uid') or 'draft'}",
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        self._publish_event("mail_draft", {"folder": res.get("folder")})
        return res

    async def mail_move(
        self,
        message_id: str,
        *,
        dest_folder: str,
        src_folder: str | None = None,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        imap = self._imap()
        try:
            res = await imap.move_message(
                message_id, dest_folder=dest_folder, src_folder=src_folder
            )
        except Exception as exc:
            await self._record_audit(
                "mail_move",
                status="error",
                account=imap.settings.account,
                target_ref=f"{src_folder or imap.settings.default_folder}:{message_id}->{dest_folder}",
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "mail_move",
            status="ok",
            account=imap.settings.account,
            target_ref=f"{res.get('src_folder')}:{res.get('uid')}->{res.get('dest_folder')}",
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        self._publish_event("mail_move", {"dest_folder": res.get("dest_folder")})
        return res

    async def mail_flag(
        self,
        message_id: str,
        *,
        folder: str | None = None,
        add_flags: Sequence[str] = (),
        remove_flags: Sequence[str] = (),
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        imap = self._imap()
        try:
            res = await imap.flag_message(
                message_id,
                folder=folder,
                add_flags=add_flags,
                remove_flags=remove_flags,
            )
        except Exception as exc:
            await self._record_audit(
                "mail_flag",
                status="denied" if isinstance(exc, PimPolicyError) else "error",
                account=imap.settings.account,
                target_ref=f"{folder or imap.settings.default_folder}:{message_id}",
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "mail_flag",
            status="ok",
            account=imap.settings.account,
            target_ref=f"{res.get('folder')}:{res.get('uid')}",
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        self._publish_event("mail_flag", {"folder": res.get("folder")})
        return res

    async def calendar_list(
        self,
        *,
        days: int = 7,
        start: datetime | None = None,
        end: datetime | None = None,
        query: str | None = None,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        caldav = self._caldav()
        try:
            res = await caldav.list_events(start=start, end=end, days=days, query=query)
        except Exception as exc:
            await self._record_audit(
                "calendar_list",
                status="error",
                account=caldav.settings.calendar_name,
                target_ref=f"days={days}",
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "calendar_list",
            status="ok",
            account=caldav.settings.calendar_name,
            target_ref=f"days={days}",
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        return res

    async def calendar_upsert(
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
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        caldav = self._caldav()
        try:
            res = await caldav.upsert_event(
                title=title,
                start=start,
                end=end,
                uid=uid,
                all_day=all_day,
                location=location,
                description=description,
                calendar=calendar,
                etag=etag,
            )
        except Exception as exc:
            await self._record_audit(
                "calendar_upsert",
                status="error",
                account=calendar or caldav.settings.calendar_name,
                target_ref=uid or "new",
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "calendar_upsert",
            status="ok",
            account=calendar or caldav.settings.calendar_name,
            target_ref=str(res.get("uid") or ""),
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        self._publish_event("calendar_upsert", {"uid": res.get("uid")})
        return res

    async def contacts_list(
        self,
        *,
        query: str | None = None,
        limit: int = 200,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        carddav = self._carddav()
        try:
            res = await carddav.list_contacts(query=query, limit=limit)
        except Exception as exc:
            await self._record_audit(
                "contacts_list",
                status="error",
                account="default",
                target_ref="contacts",
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "contacts_list",
            status="ok",
            account="default",
            target_ref="contacts",
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        return res

    async def contacts_upsert(
        self,
        *,
        name: str,
        emails: Sequence[str] = (),
        phone_numbers: Sequence[str] = (),
        org: str = "",
        note: str = "",
        uid: str | None = None,
        etag: str | None = None,
        caller_token_id: str = "",
        caller_role: str = "",
        caller_source: str = "",
    ) -> dict[str, Any]:
        carddav = self._carddav()
        try:
            res = await carddav.upsert_contact(
                name=name,
                emails=emails,
                phone_numbers=phone_numbers,
                org=org,
                note=note,
                uid=uid,
                etag=etag,
            )
        except Exception as exc:
            await self._record_audit(
                "contacts_upsert",
                status="error",
                account="default",
                target_ref=uid or "new",
                error_summary=str(exc),
                caller_token_id=caller_token_id,
                caller_role=caller_role,
                caller_source=caller_source,
            )
            raise
        await self._record_audit(
            "contacts_upsert",
            status="ok",
            account="default",
            target_ref=str(res.get("uid") or ""),
            caller_token_id=caller_token_id,
            caller_role=caller_role,
            caller_source=caller_source,
        )
        self._publish_event("contacts_upsert", {"uid": res.get("uid")})
        return res


__all__ = [
    "KNOWN_PIM_ERROR_SOURCES",
    "ParsedPimEvent",
    "PimBackendError",
    "PimNotConfiguredError",
    "PimPolicyError",
    "PimReminderCandidate",
    "PimService",
    "PimSnapshotReader",
    "build_ritual_pim_context",
    "event_fingerprint",
]
