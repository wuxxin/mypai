"""Shared ISO-week (Monday-Sunday, Europe/Berlin) helpers for 2-year (104-week) rollups."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROLLUP_TIMEZONE_NAME = "Europe/Berlin"
ROLLUP_TIMEZONE = ZoneInfo(ROLLUP_TIMEZONE_NAME)
WEEKLY_ROLLUP_RETENTION_WEEKS = 104


@dataclass(frozen=True, slots=True)
class IsoWeekWindow:
    """ISO-8601 week (Monday-Sunday) in ``Europe/Berlin``."""

    iso_week: str
    week_start: date
    week_end: date
    timezone: str = ROLLUP_TIMEZONE_NAME


def iso_week_for_date(local_day: date) -> IsoWeekWindow:
    """Return the ISO-week window (Monday-Sunday) containing ``local_day``."""
    iso_year, iso_week, iso_weekday = local_day.isocalendar()
    week_start = local_day - timedelta(days=iso_weekday - 1)
    week_end = week_start + timedelta(days=6)
    return IsoWeekWindow(
        iso_week=f"{iso_year:04d}-W{iso_week:02d}",
        week_start=week_start,
        week_end=week_end,
    )


def iso_week_for_datetime(
    value: datetime | date | float | int | None = None,
) -> IsoWeekWindow:
    """Resolve an ISO-week (Mo-So, ``Europe/Berlin``) from a datetime, date, or Unix timestamp.

    Naive datetimes are treated as UTC before conversion to ``Europe/Berlin``.
    """
    if value is None:
        dt_berlin = datetime.now(ROLLUP_TIMEZONE)
        return iso_week_for_date(dt_berlin.date())
    if isinstance(value, datetime):
        aware = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return iso_week_for_date(aware.astimezone(ROLLUP_TIMEZONE).date())
    if isinstance(value, date):
        return iso_week_for_date(value)
    dt_utc = datetime.fromtimestamp(float(value), tz=timezone.utc)
    return iso_week_for_date(dt_utc.astimezone(ROLLUP_TIMEZONE).date())


def weekly_retention_cutoff_date(
    now: datetime | date | None = None,
    *,
    retention_weeks: int = WEEKLY_ROLLUP_RETENTION_WEEKS,
) -> date:
    """Return the oldest Monday ``week_start`` retained within ``retention_weeks`` (default 104)."""
    weeks = max(1, int(retention_weeks))
    current = iso_week_for_datetime(now)
    return current.week_start - timedelta(weeks=weeks - 1)


__all__ = [
    "IsoWeekWindow",
    "ROLLUP_TIMEZONE",
    "ROLLUP_TIMEZONE_NAME",
    "WEEKLY_ROLLUP_RETENTION_WEEKS",
    "iso_week_for_date",
    "iso_week_for_datetime",
    "weekly_retention_cutoff_date",
]
