"""PostgreSQL persistence mixin and protocol for Gateway-owned Mood Reviews (migration 014)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

_MOOD_REVIEW_COLS = (
    "id, kind, status, journal_day, answers_json, notes_json, session_note, habits_json, "
    "signal_poll_ts, signal_header_ts, signal_step, recap_markdown, mood_md_row, source, "
    "created_at, updated_at, completed_at, expires_at"
)


@runtime_checkable
class MoodDbProtocol(Protocol):
    """Typed Postgres interface required by MoodReviewEngine."""

    async def create_mood_review(
        self,
        *,
        review_id: str,
        kind: str,
        journal_day: str,
        expires_at: datetime,
        source: str = "manual",
        recap_markdown: str = "",
        answers: Mapping[str, Any] | None = None,
        notes: Mapping[str, str] | None = None,
        session_note: str = "",
        habits: Sequence[str] | None = None,
    ) -> dict[str, Any]: ...

    async def get_mood_review(self, review_id: str) -> dict[str, Any] | None: ...

    async def get_active_mood_review_by_kind(self, kind: str) -> dict[str, Any] | None: ...

    async def list_active_mood_reviews(self) -> list[dict[str, Any]]: ...

    async def get_mood_review_by_signal_poll_ts(self, poll_ts: int) -> dict[str, Any] | None: ...

    async def list_recent_mood_reviews(
        self,
        *,
        limit: int = 20,
        status: str | None = None,
    ) -> list[dict[str, Any]]: ...

    async def update_mood_review_draft(
        self,
        review_id: str,
        *,
        answers: Mapping[str, Any] | None = None,
        notes: Mapping[str, str] | None = None,
        session_note: str | None = None,
        habits: Sequence[str] | None = None,
        recap_markdown: str | None = None,
    ) -> dict[str, Any] | None: ...

    async def update_mood_review_signal_state(
        self,
        review_id: str,
        *,
        poll_ts: int | None,
        step: str | None,
        header_ts: int | None = None,
        clear_header: bool = False,
    ) -> dict[str, Any] | None: ...

    async def complete_mood_review(
        self,
        review_id: str,
        *,
        mood_md_row: str = "",
    ) -> dict[str, Any] | None: ...

    async def cancel_mood_review(self, review_id: str) -> dict[str, Any] | None: ...

    async def expire_stale_mood_reviews(
        self,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]: ...


class MoodDatabaseMixin:
    """Asyncpg Mood Review queries mixed into GatewayDatabase."""

    @property
    def pool(self) -> Any:
        raise NotImplementedError

    async def create_mood_review(
        self,
        *,
        review_id: str,
        kind: str,
        journal_day: str,
        expires_at: datetime,
        source: str = "manual",
        recap_markdown: str = "",
        answers: Mapping[str, Any] | None = None,
        notes: Mapping[str, str] | None = None,
        session_note: str = "",
        habits: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Insert a new active mood review row."""
        row = await self.pool.fetchrow(
            f"""
            INSERT INTO mood_reviews (
                id, kind, status, journal_day, answers_json, notes_json, session_note,
                habits_json, recap_markdown, source, expires_at
            )
            VALUES ($1, $2, 'active', $3, $4::jsonb, $5::jsonb, $6, $7::jsonb, $8, $9, $10)
            RETURNING {_MOOD_REVIEW_COLS}
            """,
            review_id,
            kind,
            journal_day,
            dict(answers or {}),
            dict(notes or {}),
            session_note,
            list(habits or []),
            recap_markdown,
            source,
            expires_at,
        )
        assert row is not None
        return dict(row)

    async def get_mood_review(self, review_id: str) -> dict[str, Any] | None:
        """Fetch a mood review row by primary key."""
        row = await self.pool.fetchrow(
            f"SELECT {_MOOD_REVIEW_COLS} FROM mood_reviews WHERE id = $1",
            review_id,
        )
        return dict(row) if row is not None else None

    async def get_active_mood_review_by_kind(self, kind: str) -> dict[str, Any] | None:
        """Return the active mood review for *kind* ('evening' or 'morning'), if any."""
        row = await self.pool.fetchrow(
            f"""
            SELECT {_MOOD_REVIEW_COLS}
            FROM mood_reviews
            WHERE kind = $1 AND status = 'active'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            kind,
        )
        return dict(row) if row is not None else None

    async def list_active_mood_reviews(self) -> list[dict[str, Any]]:
        """List all currently active mood reviews (supports concurrent evening and morning)."""
        rows = await self.pool.fetch(
            f"""
            SELECT {_MOOD_REVIEW_COLS}
            FROM mood_reviews
            WHERE status = 'active'
            ORDER BY created_at ASC
            """
        )
        return [dict(r) for r in rows]

    async def get_mood_review_by_signal_poll_ts(self, poll_ts: int) -> dict[str, Any] | None:
        """Look up an active mood review by its current Signal poll timestamp."""
        row = await self.pool.fetchrow(
            f"""
            SELECT {_MOOD_REVIEW_COLS}
            FROM mood_reviews
            WHERE status = 'active' AND signal_poll_ts = $1
            ORDER BY created_at DESC
            LIMIT 1
            """,
            int(poll_ts),
        )
        return dict(row) if row is not None else None

    async def list_recent_mood_reviews(
        self,
        *,
        limit: int = 20,
        status: str | None = None,
    ) -> list[dict[str, Any]]:
        """Return recent mood reviews ordered newest-first."""
        clamped = max(1, min(int(limit), 200))
        if status is not None:
            rows = await self.pool.fetch(
                f"""
                SELECT {_MOOD_REVIEW_COLS}
                FROM mood_reviews
                WHERE status = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                status,
                clamped,
            )
        else:
            rows = await self.pool.fetch(
                f"""
                SELECT {_MOOD_REVIEW_COLS}
                FROM mood_reviews
                ORDER BY created_at DESC
                LIMIT $1
                """,
                clamped,
            )
        return [dict(r) for r in rows]

    async def update_mood_review_draft(
        self,
        review_id: str,
        *,
        answers: Mapping[str, Any] | None = None,
        notes: Mapping[str, str] | None = None,
        session_note: str | None = None,
        habits: Sequence[str] | None = None,
        recap_markdown: str | None = None,
    ) -> dict[str, Any] | None:
        """Update mutable draft fields of an active mood review."""
        sets: list[str] = ["updated_at = now()"]
        params: list[Any] = [review_id]

        if answers is not None:
            params.append(dict(answers))
            sets.append(f"answers_json = ${len(params)}::jsonb")
        if notes is not None:
            params.append(dict(notes))
            sets.append(f"notes_json = ${len(params)}::jsonb")
        if session_note is not None:
            params.append(session_note)
            sets.append(f"session_note = ${len(params)}")
        if habits is not None:
            params.append(list(habits))
            sets.append(f"habits_json = ${len(params)}::jsonb")
        if recap_markdown is not None:
            params.append(recap_markdown)
            sets.append(f"recap_markdown = ${len(params)}")

        row = await self.pool.fetchrow(
            f"""
            UPDATE mood_reviews
            SET {", ".join(sets)}
            WHERE id = $1 AND status = 'active'
            RETURNING {_MOOD_REVIEW_COLS}
            """,
            *params,
        )
        return dict(row) if row is not None else None

    async def update_mood_review_signal_state(
        self,
        review_id: str,
        *,
        poll_ts: int | None,
        step: str | None,
        header_ts: int | None = None,
        clear_header: bool = False,
    ) -> dict[str, Any] | None:
        """Persist Signal wizard poll timestamp, active step, and optional header timestamp."""
        if clear_header:
            row = await self.pool.fetchrow(
                f"""
                UPDATE mood_reviews
                SET signal_poll_ts = $2,
                    signal_step = $3,
                    signal_header_ts = NULL,
                    updated_at = now()
                WHERE id = $1
                RETURNING {_MOOD_REVIEW_COLS}
                """,
                review_id,
                poll_ts,
                step,
            )
        elif header_ts is not None:
            row = await self.pool.fetchrow(
                f"""
                UPDATE mood_reviews
                SET signal_poll_ts = $2,
                    signal_step = $3,
                    signal_header_ts = $4,
                    updated_at = now()
                WHERE id = $1
                RETURNING {_MOOD_REVIEW_COLS}
                """,
                review_id,
                poll_ts,
                step,
                header_ts,
            )
        else:
            row = await self.pool.fetchrow(
                f"""
                UPDATE mood_reviews
                SET signal_poll_ts = $2,
                    signal_step = $3,
                    updated_at = now()
                WHERE id = $1
                RETURNING {_MOOD_REVIEW_COLS}
                """,
                review_id,
                poll_ts,
                step,
            )
        return dict(row) if row is not None else None

    async def complete_mood_review(
        self,
        review_id: str,
        *,
        mood_md_row: str = "",
    ) -> dict[str, Any] | None:
        """Mark an active mood review as completed and clear open Signal poll pointers."""
        row = await self.pool.fetchrow(
            f"""
            UPDATE mood_reviews
            SET status = 'completed',
                mood_md_row = $2,
                signal_poll_ts = NULL,
                signal_header_ts = NULL,
                signal_step = NULL,
                completed_at = now(),
                updated_at = now()
            WHERE id = $1 AND status = 'active'
            RETURNING {_MOOD_REVIEW_COLS}
            """,
            review_id,
            mood_md_row,
        )
        return dict(row) if row is not None else None

    async def cancel_mood_review(self, review_id: str) -> dict[str, Any] | None:
        """Mark an active mood review as cancelled and clear open Signal poll pointers."""
        row = await self.pool.fetchrow(
            f"""
            UPDATE mood_reviews
            SET status = 'cancelled',
                signal_poll_ts = NULL,
                signal_header_ts = NULL,
                signal_step = NULL,
                updated_at = now()
            WHERE id = $1 AND status = 'active'
            RETURNING {_MOOD_REVIEW_COLS}
            """,
            review_id,
        )
        return dict(row) if row is not None else None

    async def expire_stale_mood_reviews(
        self,
        *,
        now: datetime | None = None,
    ) -> list[dict[str, Any]]:
        """Mark active rows with expires_at <= now as expired, returning pre-clear Signal state."""
        cutoff = now if now is not None else datetime.now(timezone.utc)
        if cutoff.tzinfo is None:
            cutoff = cutoff.replace(tzinfo=timezone.utc)
        rows = await self.pool.fetch(
            """
            WITH expired AS (
                SELECT id, signal_poll_ts, signal_header_ts, signal_step
                FROM mood_reviews
                WHERE status = 'active' AND expires_at <= $1
                FOR UPDATE
            ),
            updated AS (
                UPDATE mood_reviews m
                SET status = 'expired',
                    signal_poll_ts = NULL,
                    signal_header_ts = NULL,
                    signal_step = NULL,
                    updated_at = now()
                FROM expired e
                WHERE m.id = e.id
                RETURNING m.id, m.kind, m.status, m.journal_day, m.answers_json, m.notes_json,
                          m.session_note, m.habits_json,
                          e.signal_poll_ts, e.signal_header_ts, e.signal_step,
                          m.recap_markdown, m.mood_md_row, m.source,
                          m.created_at, m.updated_at, m.completed_at, m.expires_at
            )
            SELECT * FROM updated
            """,
            cutoff,
        )
        return [dict(r) for r in rows]
