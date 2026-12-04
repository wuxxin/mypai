"""PostgreSQL connection pool, migration runner, and LISTEN/NOTIFY hub."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
APPROVAL_NOTIFY_CHANNEL = "principal_approval_resolved"


def format_vector(values: list[float] | None) -> str | None:
    """Serialize a float list into pgvector text syntax."""
    if values is None:
        return None
    return "[" + ",".join(f"{v:.8g}" for v in values) + "]"


def parse_vector(raw: str | None) -> list[float] | None:
    """Parse pgvector text syntax into a list of floats."""
    if raw is None:
        return None
    stripped = raw.strip().lstrip("[").rstrip("]")
    if not stripped:
        return []
    return [float(part) for part in stripped.split(",")]


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.set_type_codec(
        "jsonb",
        encoder=json.dumps,
        decoder=json.loads,
        schema="pg_catalog",
    )
    try:
        await conn.set_type_codec(
            "vector",
            encoder=format_vector,
            decoder=parse_vector,
            schema="public",
        )
    except ValueError:
        # Extension not installed yet during initial bootstrap
        pass


class GatewayDatabase:
    """Manages asyncpg pool, idempotent SQL migrations, and LISTEN/NOTIFY."""

    def __init__(self, dsn: str, *, min_size: int = 2, max_size: int = 10) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None
        self._listen_conn: asyncpg.Connection | None = None
        self._waiters: dict[str, list[asyncio.Event]] = {}

    @property
    def pool(self) -> asyncpg.Pool:
        if self._pool is None:
            raise RuntimeError("GatewayDatabase is not connected")
        return self._pool

    async def connect(self) -> None:
        self._pool = await asyncpg.create_pool(
            dsn=self._dsn,
            min_size=self._min_size,
            max_size=self._max_size,
            init=_init_connection,
        )
        await self.run_migrations()
        await self._start_listener()

    async def close(self) -> None:
        if self._listen_conn is not None:
            try:
                await self._listen_conn.close()
            except Exception:
                log.debug("Ignoring listener close error", exc_info=True)
            self._listen_conn = None
        if self._pool is not None:
            await self._pool.close()
            self._pool = None

    async def run_migrations(self) -> list[str]:
        """Apply any unapplied numbered .sql files in migrations/."""
        applied: list[str] = []
        async with self.pool.acquire() as conn:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version     TEXT PRIMARY KEY,
                    applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
                )
                """
            )
            existing = {
                row["version"] for row in await conn.fetch("SELECT version FROM schema_migrations")
            }
            for sql_file in sorted(MIGRATIONS_DIR.glob("*.sql")):
                version = sql_file.name
                if version in existing:
                    continue
                sql = sql_file.read_text(encoding="utf-8")
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO schema_migrations (version) VALUES ($1)",
                        version,
                    )
                applied.append(version)
                log.info("Applied migration %s", version)
        return applied

    async def _start_listener(self) -> None:
        self._listen_conn = await asyncpg.connect(dsn=self._dsn)
        callback: Callable[[Any, int, str, str], None] = self._on_notify
        await self._listen_conn.add_listener(APPROVAL_NOTIFY_CHANNEL, callback)

    def _on_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        approval_id = payload.strip()
        for event in self._waiters.get(approval_id, ()):
            event.set()

    def register_approval_waiter(self, approval_id: str) -> asyncio.Event:
        event = asyncio.Event()
        self._waiters.setdefault(approval_id, []).append(event)
        return event

    def unregister_approval_waiter(self, approval_id: str, event: asyncio.Event) -> None:
        events = self._waiters.get(approval_id)
        if not events:
            return
        try:
            events.remove(event)
        except ValueError:
            pass
        if not events:
            self._waiters.pop(approval_id, None)

    async def notify_approval_resolved(self, approval_id: str) -> None:
        await self.pool.execute(
            "SELECT pg_notify($1, $2)",
            APPROVAL_NOTIFY_CHANNEL,
            approval_id,
        )
        # Also wake local waiters immediately in case listener lags
        for event in self._waiters.get(approval_id, ()):
            event.set()

    async def record_inbound_dedup(
        self,
        channel: str,
        sender_id: str,
        envelope_ts: int,
        event_kind: str,
    ) -> bool:
        """Insert dedup key; returns True if new, False if duplicate."""
        result = await self.pool.fetchval(
            """
            INSERT INTO principal_inbound_dedup (channel, sender_id, envelope_ts, event_kind)
            VALUES ($1, $2, $3, $4)
            ON CONFLICT DO NOTHING
            RETURNING 1
            """,
            channel,
            sender_id,
            envelope_ts,
            event_kind,
        )
        return result == 1

    async def check_outbound_idempotency(self, idempotency_key: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            """
            SELECT idempotency_key, channel, sent_ts
            FROM principal_outbound_dedup
            WHERE idempotency_key = $1 AND expires_at > now()
            """,
            idempotency_key,
        )
        return dict(row) if row is not None else None

    async def save_outbound_idempotency(
        self,
        idempotency_key: str,
        channel: str,
        sent_ts: int | None,
        ttl_seconds: int,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO principal_outbound_dedup (idempotency_key, channel, sent_ts, expires_at)
            VALUES ($1, $2, $3, now() + make_interval(secs => $4))
            ON CONFLICT (idempotency_key) DO UPDATE
                SET sent_ts = EXCLUDED.sent_ts,
                    expires_at = EXCLUDED.expires_at
            """,
            idempotency_key,
            channel,
            sent_ts,
            float(ttl_seconds),
        )

    async def ping(self) -> bool:
        try:
            val = await self.pool.fetchval("SELECT 1")
            return val == 1
        except Exception:
            return False
