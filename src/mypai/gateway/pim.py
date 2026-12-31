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


__all__ = [
    "ParsedPimEvent",
    "PimReminderCandidate",
    "PimSnapshotReader",
    "build_ritual_pim_context",
    "event_fingerprint",
]
