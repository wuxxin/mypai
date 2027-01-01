"""PostgreSQL connection pool, migration runner, LISTEN/NOTIFY hub, durable state & message refs."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import asyncpg

from mypai.defaults import (
    DEFAULT_CHAT_RECALL_SUMMARY_LIMIT,
    DEFAULT_CHAT_RECALL_TURN_LIMIT,
    DEFAULT_CHAT_RECENT_TURN_LIMIT,
    DEFAULT_GATEWAY_EVENT_TTL_SECONDS,
)
from mypai.gateway.board_db import BoardDatabaseMixin
from mypai.gateway.telemetry import DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
REQUEST_NOTIFY_CHANNEL = "request_resolved"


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


def _waiter_key(kind: str, item_id: str) -> str:
    return f"{kind}:{item_id}"


class GatewayDatabase(BoardDatabaseMixin):
    """Manages asyncpg pool, idempotent SQL migrations, LISTEN/NOTIFY, state, and message refs."""

    def __init__(self, dsn: str, *, min_size: int = 2, max_size: int = 10) -> None:
        self._dsn = dsn
        self._min_size = min_size
        self._max_size = max_size
        self._pool: asyncpg.Pool | None = None
        self._listen_conn: asyncpg.Connection | None = None
        self._waiters: dict[str, list[asyncio.Event]] = {}
        self._on_gateway_event: Callable[[str, dict[str, Any]], Any] | None = None

    def set_on_gateway_event(self, callback: Callable[[str, dict[str, Any]], Any] | None) -> None:
        """Register an in-process hook fired whenever a gateway event is persisted."""
        self._on_gateway_event = callback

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
        await self._listen_conn.add_listener(REQUEST_NOTIFY_CHANNEL, callback)

    def _on_notify(self, _conn: Any, _pid: int, _channel: str, payload: str) -> None:
        key = payload.strip()
        for event in self._waiters.get(key, ()):
            event.set()

    def register_request_waiter(self, kind: str, item_id: str) -> asyncio.Event:
        """Register an in-process asyncio.Event woken by ``request_resolved`` for ``kind:item_id``."""
        event = asyncio.Event()
        key = _waiter_key(kind, item_id)
        self._waiters.setdefault(key, []).append(event)
        return event

    def unregister_request_waiter(self, kind: str, item_id: str, event: asyncio.Event) -> None:
        key = _waiter_key(kind, item_id)
        events = self._waiters.get(key)
        if not events:
            return
        try:
            events.remove(event)
        except ValueError:
            pass
        if not events:
            self._waiters.pop(key, None)

    async def notify_request_resolved(self, kind: str, item_id: str) -> None:
        """Broadcast ``kind:item_id`` over Postgres ``request_resolved`` and wake local waiters."""
        key = _waiter_key(kind, item_id)
        await self.pool.execute(
            "SELECT pg_notify($1, $2)",
            REQUEST_NOTIFY_CHANNEL,
            key,
        )
        for event in self._waiters.get(key, ()):
            event.set()

    async def get_state(self, key: str, default: Any = None) -> Any:
        """Read a JSONB value from ``principal_gateway_state``."""
        row = await self.pool.fetchrow(
            "SELECT value FROM principal_gateway_state WHERE key = $1",
            key,
        )
        if row is None:
            return default
        return row["value"]

    async def set_state(self, key: str, value: Any) -> None:
        """Persist a JSON-serializable value in ``principal_gateway_state``."""
        await self.pool.execute(
            """
            INSERT INTO principal_gateway_state (key, value, updated_at)
            VALUES ($1, $2::jsonb, now())
            ON CONFLICT (key) DO UPDATE
                SET value = EXCLUDED.value,
                    updated_at = now()
            """,
            key,
            value,
        )

    async def delete_state(self, key: str) -> None:
        await self.pool.execute(
            "DELETE FROM principal_gateway_state WHERE key = $1",
            key,
        )

    async def get_all_state(self) -> dict[str, Any]:
        rows = await self.pool.fetch("SELECT key, value FROM principal_gateway_state")
        return {str(row["key"]): row["value"] for row in rows}

    async def save_message_ref(
        self,
        *,
        channel: str,
        external_id: str,
        target_kind: str,
        target_id: str,
        is_primary: bool = True,
    ) -> None:
        """Record a channel external message ID (Signal sent_ts or GNOME notification_id) -> entity."""
        await self.pool.execute(
            """
            INSERT INTO principal_message_refs
                (channel, external_id, target_kind, target_id, is_primary)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (channel, external_id) DO UPDATE
                SET target_kind = EXCLUDED.target_kind,
                    target_id = EXCLUDED.target_id,
                    is_primary = EXCLUDED.is_primary
            """,
            channel,
            str(external_id),
            target_kind,
            target_id,
            is_primary,
        )

    async def lookup_message_ref(self, channel: str, external_id: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            """
            SELECT channel, external_id, target_kind, target_id, is_primary, created_at
            FROM principal_message_refs
            WHERE channel = $1 AND external_id = $2
            """,
            channel,
            str(external_id),
        )
        return dict(row) if row is not None else None

    async def list_message_refs(
        self,
        target_kind: str,
        target_id: str,
        *,
        channel: str | None = None,
    ) -> list[dict[str, Any]]:
        if channel is not None:
            rows = await self.pool.fetch(
                """
                SELECT channel, external_id, target_kind, target_id, is_primary, created_at
                FROM principal_message_refs
                WHERE target_kind = $1 AND target_id = $2 AND channel = $3
                ORDER BY is_primary DESC, created_at DESC
                """,
                target_kind,
                target_id,
                channel,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT channel, external_id, target_kind, target_id, is_primary, created_at
                FROM principal_message_refs
                WHERE target_kind = $1 AND target_id = $2
                ORDER BY is_primary DESC, created_at DESC
                """,
                target_kind,
                target_id,
            )
        return [dict(r) for r in rows]

    async def delete_message_refs(
        self,
        target_kind: str,
        target_id: str,
        *,
        channel: str | None = None,
    ) -> int:
        if channel is not None:
            res = await self.pool.execute(
                """
                DELETE FROM principal_message_refs
                WHERE target_kind = $1 AND target_id = $2 AND channel = $3
                """,
                target_kind,
                target_id,
                channel,
            )
        else:
            res = await self.pool.execute(
                """
                DELETE FROM principal_message_refs
                WHERE target_kind = $1 AND target_id = $2
                """,
                target_kind,
                target_id,
            )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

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

    async def prune_inbound_dedup(self, *, max_age_seconds: int = 7 * 86400) -> int:
        """Delete ``principal_inbound_dedup`` rows older than ``max_age_seconds``."""
        bounded = max(60, int(max_age_seconds))
        res = await self.pool.execute(
            """
            DELETE FROM principal_inbound_dedup
            WHERE received_at <= now() - make_interval(secs => $1::double precision)
            """,
            float(bounded),
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def prune_outbound_dedup(self) -> int:
        """Delete expired rows from ``principal_outbound_dedup``."""
        res = await self.pool.execute(
            "DELETE FROM principal_outbound_dedup WHERE expires_at <= now()"
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def prune_expired_informs(self, *, max_age_days: int = 30) -> int:
        """Delete expired informs or read/suppressed informs older than ``max_age_days``."""
        bounded_days = max(1, int(max_age_days))
        res = await self.pool.execute(
            """
            DELETE FROM principal_informs
            WHERE (expires_at IS NOT NULL AND expires_at <= now())
               OR (
                   created_at <= now() - make_interval(days => $1)
                   AND (read_at IS NOT NULL OR delivery_status IN ('delivered', 'suppressed', 'failed'))
               )
            """,
            bounded_days,
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def upsert_signal_ux_state(
        self,
        state_key: str,
        *,
        kind: str,
        payload: dict[str, Any],
        expires_at: Any | None = None,
    ) -> dict[str, Any]:
        """Persist or refresh durable Signal UX state (stepper, deny_note, edit_window, pending_notice)."""
        row = await self.pool.fetchrow(
            """
            INSERT INTO principal_signal_ux_state (state_key, kind, payload, updated_at, expires_at)
            VALUES ($1, $2, $3::jsonb, now(), $4::timestamptz)
            ON CONFLICT (state_key) DO UPDATE
                SET kind = EXCLUDED.kind,
                    payload = EXCLUDED.payload,
                    updated_at = now(),
                    expires_at = EXCLUDED.expires_at
            RETURNING state_key, kind, payload, created_at, updated_at, expires_at
            """,
            state_key,
            kind,
            payload,
            expires_at,
        )
        assert row is not None
        return dict(row)

    async def get_signal_ux_state(
        self,
        state_key: str,
        *,
        include_expired: bool = False,
    ) -> dict[str, Any] | None:
        """Fetch one durable Signal UX state row by key (skipping expired rows by default)."""
        expiry_clause = "" if include_expired else "AND (expires_at IS NULL OR expires_at > now())"
        row = await self.pool.fetchrow(
            f"""
            SELECT state_key, kind, payload, created_at, updated_at, expires_at
            FROM principal_signal_ux_state
            WHERE state_key = $1 {expiry_clause}
            """,
            state_key,
        )
        return dict(row) if row is not None else None

    async def list_signal_ux_state(
        self,
        *,
        kind: str | None = None,
        include_expired: bool = False,
    ) -> list[dict[str, Any]]:
        """List durable Signal UX state rows optionally filtered by ``kind``."""
        clauses: list[str] = []
        params: list[Any] = []
        if kind is not None:
            params.append(kind)
            clauses.append(f"kind = ${len(params)}")
        if not include_expired:
            clauses.append("(expires_at IS NULL OR expires_at > now())")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self.pool.fetch(
            f"""
            SELECT state_key, kind, payload, created_at, updated_at, expires_at
            FROM principal_signal_ux_state
            {where}
            ORDER BY updated_at DESC
            """,
            *params,
        )
        return [dict(r) for r in rows]

    async def delete_signal_ux_state(self, state_key: str) -> bool:
        """Delete one Signal UX state row by key; returns True if a row was removed."""
        res = await self.pool.execute(
            "DELETE FROM principal_signal_ux_state WHERE state_key = $1",
            state_key,
        )
        try:
            return int(res.split()[-1]) > 0
        except Exception:
            return False

    async def prune_expired_signal_ux_state(self) -> int:
        """Delete expired rows from ``principal_signal_ux_state``."""
        res = await self.pool.execute(
            "DELETE FROM principal_signal_ux_state WHERE expires_at IS NOT NULL AND expires_at <= now()"
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def prune_signal_ux_state(self) -> int:
        """Delete expired rows from ``principal_signal_ux_state``."""
        return await self.prune_expired_signal_ux_state()

    async def get_next_lifecycle_deadlines(self) -> dict[str, Any]:
        """Fetch earliest upcoming expiry/unread-timeout timestamps in a single query."""
        row = await self.pool.fetchrow(
            """
            SELECT
                (
                    SELECT MIN(expires_at)
                    FROM principal_approvals
                    WHERE status = 'pending' AND expires_at IS NOT NULL
                ) AS next_approval_expiry,
                (
                    SELECT MIN(expires_at)
                    FROM principal_asks
                    WHERE status = 'pending' AND expires_at IS NOT NULL
                ) AS next_ask_expiry,
                (
                    SELECT MIN(unread_expires_at)
                    FROM principal_informs
                    WHERE unread_expires_at IS NOT NULL
                      AND read_at IS NULL
                      AND unread_timeout_fired_at IS NULL
                      AND on_unread_timeout <> 'noop'
                ) AS next_inform_timeout
            """
        )
        return dict(row) if row is not None else {}

    async def ping(self) -> bool:
        try:
            val = await self.pool.fetchval("SELECT 1")
            return val == 1
        except Exception:
            return False

    async def has_pgroonga(self) -> bool:
        try:
            val = await self.pool.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pgroonga')"
            )
            return bool(val)
        except Exception:
            return False

    async def insert_chat_turn(
        self,
        *,
        session_id: str,
        source_channel: str,
        role: str,
        content: str,
        attachments: list[dict[str, Any]] | None = None,
        embedding: list[float] | None = None,
        kind: str = "chat",
        ref_entity_id: str | None = None,
    ) -> int:
        row_id = await self.pool.fetchval(
            """
            INSERT INTO principal_chat_turns
                (session_id, source_channel, role, content, attachments, embedding, kind, ref_entity_id)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8)
            RETURNING id
            """,
            session_id,
            source_channel,
            role,
            content,
            attachments or [],
            embedding,
            kind,
            ref_entity_id,
        )
        return int(row_id)

    async def update_chat_turn_embedding(self, turn_id: int, embedding: list[float]) -> None:
        await self.pool.execute(
            "UPDATE principal_chat_turns SET embedding = $2 WHERE id = $1",
            turn_id,
            embedding,
        )

    async def get_chat_turn(self, turn_id: int) -> dict[str, Any] | None:
        """Fetch a single persisted chat turn by primary key."""
        row = await self.pool.fetchrow(
            """
            SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
            FROM principal_chat_turns
            WHERE id = $1
            """,
            int(turn_id),
        )
        return dict(row) if row is not None else None

    async def fetch_recent_timeline_resolutions(
        self,
        *,
        after_id: int = 0,
        limit: int = 12,
    ) -> list[dict[str, Any]]:
        """Fetch recent 0-LLM action_resolution / inform_ack turns in ascending order."""
        rows = await self.pool.fetch(
            """
            SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
            FROM (
                SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
                FROM principal_chat_turns
                WHERE id > $1
                  AND kind IN ('action_resolution', 'inform_ack')
                ORDER BY id DESC
                LIMIT $2
            ) sub
            ORDER BY id ASC
            """,
            int(after_id),
            max(1, min(int(limit), 50)),
        )
        return [dict(r) for r in rows]

    async def list_chat_turns(
        self,
        *,
        limit: int = 50,
        before_id: int | None = None,
        session_id: str | None = None,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """Cursor-paginated interleaved chat timeline across webui/console/signal."""
        clauses: list[str] = ["role <> 'system'"]
        params: list[Any] = []
        if before_id is not None:
            params.append(before_id)
            clauses.append(f"id < ${len(params)}")
        if session_id:
            params.append(session_id)
            clauses.append(f"session_id = ${len(params)}")
        clean_q = (query or "").strip()
        if clean_q:
            params.append(f"%{clean_q}%")
            clauses.append(f"content ILIKE ${len(params)}")
        params.append(max(1, min(limit, 200)))
        limit_param = f"${len(params)}"
        where = " AND ".join(clauses)
        rows = await self.pool.fetch(
            f"""
            SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
            FROM (
                SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
                FROM principal_chat_turns
                WHERE {where}
                ORDER BY id DESC
                LIMIT {limit_param}
            ) sub
            ORDER BY id ASC
            """,
            *params,
        )
        return [dict(r) for r in rows]

    async def insert_gateway_event(
        self,
        *,
        event_kind: str,
        summary: str,
        source: str = "gateway",
        channel: str = "messenger",
        payload: dict[str, Any] | None = None,
        caller_type: str | None = None,
        llm: str | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        ttl_seconds: int = DEFAULT_GATEWAY_EVENT_TTL_SECONDS,
    ) -> int:
        row_id = await self.pool.fetchval(
            """
            INSERT INTO principal_gateway_events
                (event_kind, source, channel, summary, payload, caller_type, llm,
                 session_id, session_title, expires_at)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6, $7, $8, $9, now() + make_interval(secs => $10))
            RETURNING id
            """,
            event_kind,
            source,
            channel,
            summary,
            payload or {},
            caller_type,
            llm,
            session_id,
            session_title,
            float(max(60, ttl_seconds)),
        )
        if self._on_gateway_event is not None:
            try:
                self._on_gateway_event(
                    "events",
                    {
                        "id": int(row_id),
                        "event_kind": event_kind,
                        "source": source,
                        "channel": channel,
                    },
                )
            except Exception:
                pass
        return int(row_id)

    async def latest_gateway_event_id(self) -> int:
        val = await self.pool.fetchval("SELECT COALESCE(MAX(id), 0) FROM principal_gateway_events")
        return int(val or 0)

    async def fetch_gateway_events_since(
        self, after_id: int, *, limit: int = 30
    ) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, event_kind, source, channel, summary, payload, caller_type, llm,
                   session_id, session_title, created_at, expires_at
            FROM principal_gateway_events
            WHERE id > $1 AND expires_at > now()
            ORDER BY id ASC
            LIMIT $2
            """,
            after_id,
            limit,
        )
        return [dict(r) for r in rows]

    async def fetch_gateway_events_window(
        self, *, hours: int, limit: int = 50
    ) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, event_kind, source, channel, summary, payload, caller_type, llm,
                   session_id, session_title, created_at, expires_at
            FROM principal_gateway_events
            WHERE created_at >= now() - make_interval(hours => $1)
              AND expires_at > now()
            ORDER BY id ASC
            LIMIT $2
            """,
            max(1, int(hours)),
            limit,
        )
        return [dict(r) for r in rows]

    async def fetch_recent_gateway_events(self, *, limit: int = 30) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, event_kind, source, channel, summary, payload, caller_type, llm,
                   session_id, session_title, created_at, expires_at
            FROM principal_gateway_events
            WHERE expires_at > now()
            ORDER BY id DESC
            LIMIT $1
            """,
            limit,
        )
        return [dict(r) for r in rows]

    async def prune_expired_gateway_events(self) -> int:
        rows = await self.pool.fetch(
            """
            DELETE FROM principal_gateway_events
            WHERE expires_at <= now()
            RETURNING id
            """
        )
        return len(rows)

    async def fetch_recent_chat_turns(
        self, *, limit: int = DEFAULT_CHAT_RECENT_TURN_LIMIT
    ) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
            FROM (
                SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
                FROM principal_chat_turns
                WHERE role <> 'system'
                ORDER BY id DESC
                LIMIT $1
            ) recent
            ORDER BY id ASC
            """,
            limit,
        )
        return [dict(r) for r in rows]

    async def hybrid_rrf_recall(
        self,
        query_text: str,
        query_embedding: list[float] | None,
        *,
        summary_limit: int = DEFAULT_CHAT_RECALL_SUMMARY_LIMIT,
        turn_limit: int = DEFAULT_CHAT_RECALL_TURN_LIMIT,
        exclude_session_id: str | None = None,
        rrf_k: int = 60,
    ) -> dict[str, list[dict[str, Any]]]:
        """Single-query Postgres hybrid RRF recall (pgvector HNSW + pgroonga FTS)."""
        use_pgroonga = await self.has_pgroonga()
        clean_query = query_text.strip()

        summaries = await self._rrf_query_summaries(
            clean_query,
            query_embedding,
            limit=summary_limit,
            use_pgroonga=use_pgroonga,
            rrf_k=rrf_k,
        )
        turns = await self._rrf_query_turns(
            clean_query,
            query_embedding,
            limit=turn_limit,
            exclude_session_id=exclude_session_id,
            use_pgroonga=use_pgroonga,
            rrf_k=rrf_k,
        )
        return {"summaries": summaries, "turns": turns}

    async def _rrf_query_summaries(
        self,
        query_text: str,
        query_embedding: list[float] | None,
        *,
        limit: int,
        use_pgroonga: bool,
        rrf_k: int,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        if query_embedding is not None and use_pgroonga and query_text:
            rows = await self.pool.fetch(
                """
                WITH vec AS (
                    SELECT id, ROW_NUMBER() OVER (ORDER BY embedding <=> $1) AS r
                    FROM principal_chat_summaries
                    WHERE embedding IS NOT NULL
                    ORDER BY embedding <=> $1
                    LIMIT 20
                ),
                fts AS (
                    SELECT id, ROW_NUMBER() OVER (ORDER BY pgroonga_score(tableoid, ctid) DESC) AS r
                    FROM principal_chat_summaries
                    WHERE summary_text &@~ pgroonga_query_escape($2)
                    ORDER BY pgroonga_score(tableoid, ctid) DESC
                    LIMIT 20
                ),
                fused AS (
                    SELECT
                        COALESCE(vec.id, fts.id) AS id,
                        COALESCE(1.0 / ($3 + vec.r), 0.0) + COALESCE(1.0 / ($3 + fts.r), 0.0) AS rrf_score
                    FROM vec
                    FULL OUTER JOIN fts ON vec.id = fts.id
                )
                SELECT s.id, s.session_id, s.summary_text, s.topics, s.turn_count,
                       s.started_at, s.ended_at, fused.rrf_score
                FROM fused
                JOIN principal_chat_summaries s ON s.id = fused.id
                ORDER BY fused.rrf_score DESC, s.ended_at DESC
                LIMIT $4
                """,
                query_embedding,
                query_text,
                float(rrf_k),
                limit,
            )
            return [dict(r) for r in rows]

        if query_embedding is not None:
            rows = await self.pool.fetch(
                """
                SELECT id, session_id, summary_text, topics, turn_count, started_at, ended_at,
                       1.0 - (embedding <=> $1) AS rrf_score
                FROM principal_chat_summaries
                WHERE embedding IS NOT NULL
                ORDER BY embedding <=> $1
                LIMIT $2
                """,
                query_embedding,
                limit,
            )
            return [dict(r) for r in rows]

        if use_pgroonga and query_text:
            rows = await self.pool.fetch(
                """
                SELECT id, session_id, summary_text, topics, turn_count, started_at, ended_at,
                       pgroonga_score(tableoid, ctid) AS rrf_score
                FROM principal_chat_summaries
                WHERE summary_text &@~ pgroonga_query_escape($1)
                ORDER BY pgroonga_score(tableoid, ctid) DESC, ended_at DESC
                LIMIT $2
                """,
                query_text,
                limit,
            )
            if rows:
                return [dict(r) for r in rows]

        # Graceful recency fallback when neither embedding nor FTS matched
        rows = await self.pool.fetch(
            """
            SELECT id, session_id, summary_text, topics, turn_count, started_at, ended_at,
                   0.0 AS rrf_score
            FROM principal_chat_summaries
            ORDER BY ended_at DESC
            LIMIT $1
            """,
            limit,
        )
        return [dict(r) for r in rows]

    async def _rrf_query_turns(
        self,
        query_text: str,
        query_embedding: list[float] | None,
        *,
        limit: int,
        exclude_session_id: str | None,
        use_pgroonga: bool,
        rrf_k: int,
    ) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        excl = exclude_session_id or ""
        if query_embedding is not None and use_pgroonga and query_text:
            rows = await self.pool.fetch(
                """
                WITH vec AS (
                    SELECT id, ROW_NUMBER() OVER (ORDER BY embedding <=> $1) AS r
                    FROM principal_chat_turns
                    WHERE embedding IS NOT NULL AND role <> 'system' AND session_id <> $5
                    ORDER BY embedding <=> $1
                    LIMIT 20
                ),
                fts AS (
                    SELECT id, ROW_NUMBER() OVER (ORDER BY pgroonga_score(tableoid, ctid) DESC) AS r
                    FROM principal_chat_turns
                    WHERE content &@~ pgroonga_query_escape($2) AND role <> 'system' AND session_id <> $5
                    ORDER BY pgroonga_score(tableoid, ctid) DESC
                    LIMIT 20
                ),
                fused AS (
                    SELECT
                        COALESCE(vec.id, fts.id) AS id,
                        COALESCE(1.0 / ($3 + vec.r), 0.0) + COALESCE(1.0 / ($3 + fts.r), 0.0) AS rrf_score
                    FROM vec
                    FULL OUTER JOIN fts ON vec.id = fts.id
                )
                SELECT t.id, t.session_id, t.source_channel, t.role, t.content, t.kind, t.ref_entity_id, t.created_at, fused.rrf_score
                FROM fused
                JOIN principal_chat_turns t ON t.id = fused.id
                ORDER BY fused.rrf_score DESC, t.created_at DESC
                LIMIT $4
                """,
                query_embedding,
                query_text,
                float(rrf_k),
                limit,
                excl,
            )
            return [dict(r) for r in rows]

        if query_embedding is not None:
            rows = await self.pool.fetch(
                """
                SELECT id, session_id, source_channel, role, content, kind, ref_entity_id, created_at,
                       1.0 - (embedding <=> $1) AS rrf_score
                FROM principal_chat_turns
                WHERE embedding IS NOT NULL AND role <> 'system' AND session_id <> $3
                ORDER BY embedding <=> $1
                LIMIT $2
                """,
                query_embedding,
                limit,
                excl,
            )
            return [dict(r) for r in rows]

        if use_pgroonga and query_text:
            rows = await self.pool.fetch(
                """
                SELECT id, session_id, source_channel, role, content, kind, ref_entity_id, created_at,
                       pgroonga_score(tableoid, ctid) AS rrf_score
                FROM principal_chat_turns
                WHERE content &@~ pgroonga_query_escape($1) AND role <> 'system' AND session_id <> $3
                ORDER BY pgroonga_score(tableoid, ctid) DESC, created_at DESC
                LIMIT $2
                """,
                query_text,
                limit,
                excl,
            )
            return [dict(r) for r in rows]

        return []

    async def upsert_chat_summary(
        self,
        *,
        session_id: str,
        summary_text: str,
        topics: list[str],
        turn_count: int,
        started_at: Any,
        ended_at: Any,
        embedding: list[float] | None = None,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO principal_chat_summaries
                (session_id, summary_text, topics, turn_count, started_at, ended_at, embedding)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (session_id) DO UPDATE
                SET summary_text = EXCLUDED.summary_text,
                    topics = EXCLUDED.topics,
                    turn_count = EXCLUDED.turn_count,
                    ended_at = EXCLUDED.ended_at,
                    embedding = COALESCE(EXCLUDED.embedding, principal_chat_summaries.embedding)
            """,
            session_id,
            summary_text,
            topics,
            turn_count,
            started_at,
            ended_at,
            embedding,
        )

    async def fetch_orphaned_sessions(self) -> list[dict[str, Any]]:
        """Find sessions with principal/assistant turns that lack a persisted summary."""
        rows = await self.pool.fetch(
            """
            SELECT
                t.session_id,
                COUNT(*) AS turn_count,
                MIN(t.created_at) AS started_at,
                MAX(t.created_at) AS ended_at
            FROM principal_chat_turns t
            WHERE t.session_id <> 'gateway'
              AND t.role IN ('principal', 'assistant')
              AND NOT EXISTS (
                  SELECT 1 FROM principal_chat_summaries s
                  WHERE s.session_id = t.session_id
              )
            GROUP BY t.session_id
            ORDER BY MAX(t.created_at) ASC
            """
        )
        return [dict(r) for r in rows]

    async def fetch_session_turns(self, session_id: str) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, session_id, source_channel, role, content, attachments, kind, ref_entity_id, created_at
            FROM principal_chat_turns
            WHERE session_id = $1
            ORDER BY id ASC
            """,
            session_id,
        )
        return [dict(r) for r in rows]

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        await self.pool.execute(
            """
            INSERT INTO principal_ui_sessions
                (session_hash, csrf_token, pw_fingerprint, auth_method, expires_at)
            VALUES ($1, $2, $3, $4, $5)
            ON CONFLICT (session_hash) DO UPDATE
                SET csrf_token = EXCLUDED.csrf_token,
                    pw_fingerprint = EXCLUDED.pw_fingerprint,
                    auth_method = EXCLUDED.auth_method,
                    last_seen_at = now(),
                    expires_at = EXCLUDED.expires_at
            """,
            session_hash,
            csrf_token,
            pw_fingerprint,
            auth_method,
            expires_at,
        )

    async def get_ui_session(
        self,
        session_hash: str,
        *,
        include_expired: bool = False,
    ) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            """
            SELECT session_hash, csrf_token, pw_fingerprint, auth_method,
                   created_at, last_seen_at, expires_at,
                   (expires_at <= now()) AS is_expired
            FROM principal_ui_sessions
            WHERE session_hash = $1
            """,
            session_hash,
        )
        if row is None:
            return None
        is_expired = bool(row["is_expired"])
        if is_expired and not include_expired:
            await self.delete_ui_session(session_hash)
            return None
        out = dict(row)
        out.pop("is_expired", None)
        return out

    async def delete_ui_session(self, session_hash: str) -> None:
        await self.pool.execute(
            "DELETE FROM principal_ui_sessions WHERE session_hash = $1",
            session_hash,
        )

    async def prune_expired_ui_sessions(self) -> int:
        res = await self.pool.execute("DELETE FROM principal_ui_sessions WHERE expires_at <= now()")
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def upsert_turn_telemetry(
        self,
        *,
        call_id: str,
        source: str,
        status: str = "running",
        parent_call_id: str | None = None,
        root_session_class: str | None = None,
        caller_type: str | None = None,
        client_id: str | None = None,
        lane: str | None = None,
        runner: str | None = None,
        model: str | None = None,
        resolved_model: str | None = None,
        session_id: str | None = None,
        title: str | None = None,
        harness_call: str | None = None,
        session_size_bytes: int | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        cost_usd: float | None = None,
        duration_ms: int | None = None,
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        started_at: Any | None = None,
        finished_at: Any | None = None,
        ttl_days: int = 30,
    ) -> dict[str, Any]:
        """Insert or merge a turn telemetry record monotonically (never regress terminal status)."""
        row = await self.pool.fetchrow(
            """
            INSERT INTO principal_turn_telemetry (
                call_id, parent_call_id, root_session_class, source, caller_type, client_id, lane,
                runner, model, resolved_model, session_id, title, harness_call, session_size_bytes,
                status, input_tokens, cached_input_tokens, output_tokens, cost_usd,
                duration_ms, error_summary, metadata, started_at, finished_at, expires_at
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7,
                $8, $9, $10, $11, $12, $13, $14,
                $15, $16, $17, $18, $19,
                $20, $21, $22::jsonb,
                COALESCE($23::timestamptz, now()),
                CASE
                    WHEN $24::timestamptz IS NOT NULL THEN $24::timestamptz
                    WHEN $15 IN ('done', 'error', 'cancelled') THEN now()
                    ELSE NULL
                END,
                now() + make_interval(days => $25)
            )
            ON CONFLICT (call_id) DO UPDATE SET
                parent_call_id = COALESCE(EXCLUDED.parent_call_id, principal_turn_telemetry.parent_call_id),
                root_session_class = COALESCE(
                    EXCLUDED.root_session_class, principal_turn_telemetry.root_session_class
                ),
                source = CASE
                    WHEN EXCLUDED.source <> '' THEN EXCLUDED.source
                    ELSE principal_turn_telemetry.source
                END,
                caller_type = COALESCE(EXCLUDED.caller_type, principal_turn_telemetry.caller_type),
                client_id = COALESCE(EXCLUDED.client_id, principal_turn_telemetry.client_id),
                lane = COALESCE(EXCLUDED.lane, principal_turn_telemetry.lane),
                runner = COALESCE(EXCLUDED.runner, principal_turn_telemetry.runner),
                model = COALESCE(EXCLUDED.model, principal_turn_telemetry.model),
                resolved_model = COALESCE(EXCLUDED.resolved_model, principal_turn_telemetry.resolved_model),
                session_id = COALESCE(EXCLUDED.session_id, principal_turn_telemetry.session_id),
                title = COALESCE(EXCLUDED.title, principal_turn_telemetry.title),
                harness_call = COALESCE(EXCLUDED.harness_call, principal_turn_telemetry.harness_call),
                session_size_bytes = COALESCE(
                    EXCLUDED.session_size_bytes, principal_turn_telemetry.session_size_bytes
                ),
                status = CASE
                    WHEN principal_turn_telemetry.status IN ('done', 'error', 'cancelled')
                         AND EXCLUDED.status = 'running'
                         AND COALESCE(EXCLUDED.caller_type, principal_turn_telemetry.caller_type, '')
                             <> 'interactive-gui'
                    THEN principal_turn_telemetry.status
                    ELSE EXCLUDED.status
                END,
                input_tokens = COALESCE(EXCLUDED.input_tokens, principal_turn_telemetry.input_tokens),
                cached_input_tokens = COALESCE(
                    EXCLUDED.cached_input_tokens, principal_turn_telemetry.cached_input_tokens
                ),
                output_tokens = COALESCE(EXCLUDED.output_tokens, principal_turn_telemetry.output_tokens),
                cost_usd = COALESCE(EXCLUDED.cost_usd, principal_turn_telemetry.cost_usd),
                duration_ms = COALESCE(EXCLUDED.duration_ms, principal_turn_telemetry.duration_ms),
                error_summary = COALESCE(EXCLUDED.error_summary, principal_turn_telemetry.error_summary),
                metadata = principal_turn_telemetry.metadata
                    || EXCLUDED.metadata
                    || CASE
                        WHEN EXCLUDED.status = 'running'
                             AND COALESCE(EXCLUDED.caller_type, principal_turn_telemetry.caller_type, '')
                                 = 'interactive-gui'
                        THEN jsonb_build_object(
                            'last_heartbeat_at',
                            to_char(now() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"')
                        )
                        ELSE '{}'::jsonb
                    END,
                started_at = LEAST(principal_turn_telemetry.started_at, EXCLUDED.started_at),
                finished_at = CASE
                    WHEN EXCLUDED.status = 'running'
                         AND COALESCE(EXCLUDED.caller_type, principal_turn_telemetry.caller_type, '')
                             = 'interactive-gui'
                    THEN NULL
                    WHEN COALESCE(EXCLUDED.caller_type, principal_turn_telemetry.caller_type, '')
                         = 'interactive-gui'
                         AND EXCLUDED.status IN ('done', 'error', 'cancelled')
                    THEN COALESCE(EXCLUDED.finished_at, now())
                    ELSE COALESCE(principal_turn_telemetry.finished_at, EXCLUDED.finished_at)
                END,
                expires_at = GREATEST(principal_turn_telemetry.expires_at, EXCLUDED.expires_at)
            RETURNING call_id, parent_call_id, root_session_class, source, caller_type, client_id,
                      lane, runner, model, resolved_model, session_id, title, harness_call,
                      session_size_bytes, status, input_tokens, cached_input_tokens, output_tokens,
                      cost_usd, duration_ms, error_summary, metadata, started_at, finished_at,
                      expires_at
            """,
            call_id,
            parent_call_id,
            root_session_class,
            source,
            caller_type,
            client_id,
            lane,
            runner,
            model,
            resolved_model,
            session_id,
            title,
            harness_call,
            session_size_bytes,
            status,
            input_tokens,
            cached_input_tokens,
            output_tokens,
            cost_usd,
            duration_ms,
            error_summary,
            metadata or {},
            started_at,
            finished_at,
            max(1, int(ttl_days)),
        )
        assert row is not None
        return dict(row)

    async def get_turn_telemetry(self, call_id: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            """
            SELECT call_id, parent_call_id, root_session_class, source, caller_type, client_id,
                   lane, runner, model, resolved_model, session_id, title, harness_call,
                   session_size_bytes, status, input_tokens, cached_input_tokens, output_tokens,
                   cost_usd, duration_ms, error_summary, metadata, started_at, finished_at,
                   expires_at
            FROM principal_turn_telemetry
            WHERE call_id = $1 AND expires_at > now()
            """,
            call_id,
        )
        return dict(row) if row is not None else None

    async def get_turn_telemetry_tree(
        self,
        root_call_id: str,
        *,
        max_depth: int = 16,
    ) -> list[dict[str, Any]]:
        """Fetch a turn and all recursive descendant spans using PostgreSQL ``WITH RECURSIVE``."""
        bounded_depth = max(1, min(int(max_depth), 64))
        rows = await self.pool.fetch(
            """
            WITH RECURSIVE call_tree AS (
                SELECT call_id, parent_call_id, root_session_class, source, caller_type, client_id,
                       lane, runner, model, resolved_model, session_id, title, harness_call,
                       session_size_bytes, status, input_tokens, cached_input_tokens, output_tokens,
                       cost_usd, duration_ms, error_summary, metadata, started_at, finished_at,
                       expires_at,
                       0 AS depth,
                       ARRAY[call_id]::text[] AS path
                FROM principal_turn_telemetry
                WHERE call_id = $1 AND expires_at > now()
                UNION ALL
                SELECT t.call_id, t.parent_call_id, t.root_session_class, t.source, t.caller_type,
                       t.client_id, t.lane, t.runner, t.model, t.resolved_model, t.session_id,
                       t.title, t.harness_call, t.session_size_bytes, t.status, t.input_tokens,
                       t.cached_input_tokens, t.output_tokens, t.cost_usd, t.duration_ms,
                       t.error_summary, t.metadata, t.started_at, t.finished_at, t.expires_at,
                       ct.depth + 1 AS depth,
                       ct.path || t.call_id AS path
                FROM principal_turn_telemetry t
                JOIN call_tree ct ON t.parent_call_id = ct.call_id
                WHERE t.expires_at > now()
                  AND ct.depth < $2
                  AND NOT (t.call_id = ANY(ct.path))
            )
            SELECT call_id, parent_call_id, root_session_class, source, caller_type, client_id,
                   lane, runner, model, resolved_model, session_id, title, harness_call,
                   session_size_bytes, status, input_tokens, cached_input_tokens, output_tokens,
                   cost_usd, duration_ms, error_summary, metadata, started_at, finished_at,
                   expires_at, depth
            FROM call_tree
            ORDER BY depth ASC, started_at ASC, call_id ASC
            """,
            root_call_id,
            bounded_depth,
        )
        return [dict(r) for r in rows]

    async def list_turn_telemetry(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        root_session_class: str | None = None,
        since: Any | None = None,
    ) -> list[dict[str, Any]]:
        """List non-expired turn telemetry rows ordered newest-first."""
        clauses: list[str] = ["expires_at > now()"]
        params: list[Any] = []
        if source:
            params.append(source)
            clauses.append(f"source = ${len(params)}")
        if parent_call_id:
            params.append(parent_call_id)
            clauses.append(f"parent_call_id = ${len(params)}")
        if root_session_class:
            params.append(root_session_class)
            clauses.append(f"root_session_class = ${len(params)}")
        if since is not None:
            params.append(since)
            clauses.append(f"started_at >= ${len(params)}::timestamptz")
        params.append(max(1, min(int(limit), 500)))
        limit_param = f"${len(params)}"
        where = " AND ".join(clauses)
        rows = await self.pool.fetch(
            f"""
            SELECT call_id, parent_call_id, root_session_class, source, caller_type, client_id,
                   lane, runner, model, resolved_model, session_id, title, harness_call,
                   session_size_bytes, status, input_tokens, cached_input_tokens, output_tokens,
                   cost_usd, duration_ms, error_summary, metadata, started_at, finished_at,
                   expires_at
            FROM principal_turn_telemetry
            WHERE {where}
            ORDER BY (status = 'running') DESC, COALESCE(finished_at, started_at) DESC, started_at DESC
            LIMIT {limit_param}
            """,
            *params,
        )
        return [dict(r) for r in rows]

    async def reap_stale_running_turn_telemetry(
        self,
        *,
        max_age_seconds: int = DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    ) -> int:
        """Mark orphaned running turn telemetry rows older than ``max_age_seconds`` as cancelled."""
        bounded_age = max(0, int(max_age_seconds))
        res = await self.pool.execute(
            """
            UPDATE principal_turn_telemetry
            SET status = 'cancelled',
                finished_at = now(),
                duration_ms = GREATEST(0, (EXTRACT(EPOCH FROM (now() - started_at)) * 1000)::bigint),
                error_summary = COALESCE(
                    error_summary,
                    'Reaped stale running turn (process exited without finishing)'
                )
            WHERE status = 'running'
              AND CASE
                  WHEN (metadata->>'last_heartbeat_at') ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}T'
                  THEN GREATEST(started_at, (metadata->>'last_heartbeat_at')::timestamptz)
                  ELSE started_at
              END <= now() - ($1 * interval '1 second')
            """,
            bounded_age,
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def prune_expired_turn_telemetry(self) -> int:
        res = await self.pool.execute(
            "DELETE FROM principal_turn_telemetry WHERE expires_at <= now()"
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def insert_decision_audit(
        self,
        *,
        audit_id: str,
        kind: str,
        origin_type: str,
        source: str,
        risk_level: str,
        policy_mode: str,
        judge_name: str | None,
        decision: str,
        confidence: str | None,
        reason: str,
        cited_rule: str | None = None,
        checks: list[str] | None = None,
        auto_resolved: bool = False,
        target_entity_id: str | None = None,
        duration_ms: int | None = None,
    ) -> str:
        """Persist a DecisionEngine evaluation row in ``decision_audit``."""
        await self.pool.execute(
            """
            INSERT INTO decision_audit (
                id, kind, origin_type, source, risk_level, policy_mode, judge_name,
                decision, confidence, reason, cited_rule, checks_json,
                auto_resolved, target_entity_id, duration_ms
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7,
                $8, $9, $10, $11, $12::jsonb,
                $13, $14, $15
            )
            """,
            audit_id,
            kind,
            origin_type,
            source,
            risk_level,
            policy_mode,
            judge_name,
            decision,
            confidence,
            reason[:2000],
            cited_rule,
            list(checks or []),
            bool(auto_resolved),
            target_entity_id,
            int(duration_ms) if duration_ms is not None else None,
        )
        return audit_id

    async def list_decision_audit(
        self,
        *,
        limit: int = 50,
        target_entity_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """List recent ``decision_audit`` rows newest-first."""
        capped = max(1, min(int(limit), 500))
        if target_entity_id:
            rows = await self.pool.fetch(
                """
                SELECT id, kind, origin_type, source, risk_level, policy_mode, judge_name,
                       decision, confidence, reason, cited_rule, checks_json,
                       auto_resolved, target_entity_id, duration_ms, created_at
                FROM decision_audit
                WHERE target_entity_id = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                target_entity_id,
                capped,
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT id, kind, origin_type, source, risk_level, policy_mode, judge_name,
                       decision, confidence, reason, cited_rule, checks_json,
                       auto_resolved, target_entity_id, duration_ms, created_at
                FROM decision_audit
                ORDER BY created_at DESC
                LIMIT $1
                """,
                capped,
            )
        return [dict(r) for r in rows]

    async def check_and_record_workflow_failure_cooldown(
        self,
        *,
        dag_name: str,
        error_hash: str,
        cooldown_seconds: int,
    ) -> tuple[bool, int]:
        """Deduplicate identical workflow failure alerts within ``cooldown_seconds``.

        Returns ``(suppressed, suppressed_count)``:
        - ``(True, count)`` when the same ``(dag_name, error_hash)`` was notified within cooldown.
        - ``(False, 0)`` when allowed (and records/refreshes the notification timestamp).
        """
        if cooldown_seconds <= 0:
            await self.pool.execute(
                """
                INSERT INTO workflow_failure_cooldowns
                    (dag_name, last_error_hash, last_notified_at, suppressed_count)
                VALUES ($1, $2, now(), 0)
                ON CONFLICT (dag_name) DO UPDATE
                    SET last_error_hash = EXCLUDED.last_error_hash,
                        last_notified_at = now(),
                        suppressed_count = 0
                """,
                dag_name,
                error_hash,
            )
            return False, 0

        suppressed_row = await self.pool.fetchrow(
            """
            UPDATE workflow_failure_cooldowns
            SET suppressed_count = suppressed_count + 1
            WHERE dag_name = $1
              AND last_error_hash = $2
              AND last_notified_at > now() - make_interval(secs => $3::double precision)
            RETURNING suppressed_count
            """,
            dag_name,
            error_hash,
            float(cooldown_seconds),
        )
        if suppressed_row is not None:
            return True, int(suppressed_row["suppressed_count"])

        await self.pool.execute(
            """
            INSERT INTO workflow_failure_cooldowns
                (dag_name, last_error_hash, last_notified_at, suppressed_count)
            VALUES ($1, $2, now(), 0)
            ON CONFLICT (dag_name) DO UPDATE
                SET last_error_hash = EXCLUDED.last_error_hash,
                    last_notified_at = now(),
                    suppressed_count = 0
            """,
            dag_name,
            error_hash,
        )
        return False, 0

    async def upsert_role_token(
        self,
        *,
        token_id: str,
        role: str,
        token_sha256: str,
        principal_verified: bool,
        cloud_restricted: bool | None = None,
        capabilities: list[str] | None = None,
        assigned_to: str = "",
    ) -> dict[str, Any]:
        """Register or rotate one of the 8 role-bound Gateway tokens (stores SHA-256 hash only)."""
        is_cloud_restricted = (
            token_id in ("token:admin-cloud", "token:peer-cloud", "token:limited")
            if cloud_restricted is None
            else bool(cloud_restricted)
        )
        row = await self.pool.fetchrow(
            """
            INSERT INTO principal_role_tokens
                (token_id, role, token_sha256, principal_verified, cloud_restricted, capabilities, assigned_to, rotated_at, revoked_at)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, now(), NULL)
            ON CONFLICT (token_id) DO UPDATE
                SET role = EXCLUDED.role,
                    token_sha256 = EXCLUDED.token_sha256,
                    principal_verified = EXCLUDED.principal_verified,
                    cloud_restricted = EXCLUDED.cloud_restricted,
                    capabilities = EXCLUDED.capabilities,
                    assigned_to = EXCLUDED.assigned_to,
                    rotated_at = now(),
                    revoked_at = NULL
            RETURNING token_id, role, token_sha256, principal_verified, cloud_restricted, capabilities, assigned_to,
                      created_at, rotated_at, last_used_at, revoked_at
            """,
            token_id,
            role,
            token_sha256,
            principal_verified,
            is_cloud_restricted,
            capabilities or [],
            assigned_to,
        )
        assert row is not None
        return dict(row)

    async def lookup_role_token_by_hash(self, token_sha256: str) -> dict[str, Any] | None:
        """Look up an active (non-revoked) role-bound token record by its SHA-256 hex digest."""
        row = await self.pool.fetchrow(
            """
            SELECT token_id, role, token_sha256, principal_verified, cloud_restricted, capabilities, assigned_to,
                   created_at, rotated_at, last_used_at, revoked_at
            FROM principal_role_tokens
            WHERE token_sha256 = $1 AND revoked_at IS NULL
            """,
            token_sha256,
        )
        return dict(row) if row is not None else None

    async def touch_role_token_used(self, token_id: str) -> None:
        await self.pool.execute(
            "UPDATE principal_role_tokens SET last_used_at = now() WHERE token_id = $1",
            token_id,
        )

    async def revoke_role_token(self, token_id: str) -> bool:
        row = await self.pool.fetchrow(
            """
            UPDATE principal_role_tokens
            SET revoked_at = now()
            WHERE token_id = $1 AND revoked_at IS NULL
            RETURNING token_id
            """,
            token_id,
        )
        return row is not None

    async def list_role_tokens(self, *, include_revoked: bool = False) -> list[dict[str, Any]]:
        where = "" if include_revoked else "WHERE revoked_at IS NULL"
        rows = await self.pool.fetch(
            f"""
            SELECT token_id, role, principal_verified, capabilities, assigned_to,
                   created_at, rotated_at, last_used_at, revoked_at
            FROM principal_role_tokens
            {where}
            ORDER BY token_id ASC
            """
        )
        return [dict(r) for r in rows]

    async def upsert_weekly_telemetry_rollup(
        self,
        *,
        iso_week: str,
        week_start: Any,
        week_end: Any,
        lane: str = "unknown",
        harness: str = "unknown",
        model: str = "(unreported)",
        agent: str = "unknown",
        turns: int = 0,
        done_turns: int = 0,
        error_turns: int = 0,
        timeout_turns: int = 0,
        cancelled_turns: int = 0,
        input_tokens: int = 0,
        cached_input_tokens: int = 0,
        output_tokens: int = 0,
        cost_usd: float = 0.0,
        api_equiv_usd: float = 0.0,
        total_duration_ms: int = 0,
        timezone_name: str = "Europe/Berlin",
    ) -> None:
        """Upsert one ISO-week (Mo-So, Europe/Berlin) telemetry rollup bucket."""
        await self.pool.execute(
            """
            INSERT INTO principal_weekly_telemetry_rollups (
                iso_week, week_start, week_end, timezone,
                lane, harness, model, agent,
                turns, done_turns, error_turns, timeout_turns, cancelled_turns,
                input_tokens, cached_input_tokens, output_tokens,
                cost_usd, api_equiv_usd, total_duration_ms, updated_at
            ) VALUES (
                $1, $2, $3, $4,
                $5, $6, $7, $8,
                $9, $10, $11, $12, $13,
                $14, $15, $16,
                $17, $18, $19, now()
            )
            ON CONFLICT (iso_week, lane, harness, model, agent) DO UPDATE
                SET week_start = EXCLUDED.week_start,
                    week_end = EXCLUDED.week_end,
                    timezone = EXCLUDED.timezone,
                    turns = EXCLUDED.turns,
                    done_turns = EXCLUDED.done_turns,
                    error_turns = EXCLUDED.error_turns,
                    timeout_turns = EXCLUDED.timeout_turns,
                    cancelled_turns = EXCLUDED.cancelled_turns,
                    input_tokens = EXCLUDED.input_tokens,
                    cached_input_tokens = EXCLUDED.cached_input_tokens,
                    output_tokens = EXCLUDED.output_tokens,
                    cost_usd = EXCLUDED.cost_usd,
                    api_equiv_usd = EXCLUDED.api_equiv_usd,
                    total_duration_ms = EXCLUDED.total_duration_ms,
                    updated_at = now()
            """,
            iso_week,
            week_start,
            week_end,
            timezone_name,
            lane,
            harness,
            model,
            agent,
            turns,
            done_turns,
            error_turns,
            timeout_turns,
            cancelled_turns,
            input_tokens,
            cached_input_tokens,
            output_tokens,
            cost_usd,
            api_equiv_usd,
            total_duration_ms,
        )

    async def list_weekly_telemetry_rollups(self, *, weeks: int = 104) -> list[dict[str, Any]]:
        clamped = max(1, min(int(weeks), 104))
        rows = await self.pool.fetch(
            """
            WITH recent_weeks AS (
                SELECT DISTINCT iso_week, week_start
                FROM principal_weekly_telemetry_rollups
                ORDER BY week_start DESC
                LIMIT $1
            )
            SELECT r.iso_week, r.week_start, r.week_end, r.timezone,
                   r.lane, r.harness, r.model, r.agent,
                   r.turns, r.done_turns, r.error_turns, r.timeout_turns, r.cancelled_turns,
                   r.input_tokens, r.cached_input_tokens, r.output_tokens,
                   r.cost_usd, r.api_equiv_usd, r.total_duration_ms, r.updated_at
            FROM principal_weekly_telemetry_rollups r
            JOIN recent_weeks w ON w.iso_week = r.iso_week
            ORDER BY r.week_start ASC, r.lane ASC, r.harness ASC, r.model ASC, r.agent ASC
            """,
            clamped,
        )
        return [dict(r) for r in rows]

    async def prune_weekly_telemetry_rollups(self, *, cutoff_week_start: Any) -> int:
        rows = await self.pool.fetch(
            """
            DELETE FROM principal_weekly_telemetry_rollups
            WHERE week_start < $1
            RETURNING iso_week
            """,
            cutoff_week_start,
        )
        return len(rows)

    async def upsert_weekly_activity_rollup(
        self,
        *,
        iso_week: str,
        week_start: Any,
        week_end: Any,
        approvals_created: int = 0,
        approvals_resolved: int = 0,
        asks_created: int = 0,
        asks_resolved: int = 0,
        informs_created: int = 0,
        board_cards_created: int = 0,
        board_cards_shipped: int = 0,
        chat_turns_webui: int = 0,
        chat_turns_console: int = 0,
        chat_turns_signal: int = 0,
        signal_messages_in: int = 0,
        signal_messages_out: int = 0,
        timezone_name: str = "Europe/Berlin",
    ) -> None:
        """Upsert one ISO-week (Mo-So, Europe/Berlin) operational activity rollup row."""
        await self.pool.execute(
            """
            INSERT INTO principal_weekly_activity_rollups (
                iso_week, week_start, week_end, timezone,
                approvals_created, approvals_resolved,
                asks_created, asks_resolved, informs_created,
                board_cards_created, board_cards_shipped,
                chat_turns_webui, chat_turns_console, chat_turns_signal,
                signal_messages_in, signal_messages_out, updated_at
            ) VALUES (
                $1, $2, $3, $4,
                $5, $6,
                $7, $8, $9,
                $10, $11,
                $12, $13, $14,
                $15, $16, now()
            )
            ON CONFLICT (iso_week) DO UPDATE
                SET week_start = EXCLUDED.week_start,
                    week_end = EXCLUDED.week_end,
                    timezone = EXCLUDED.timezone,
                    approvals_created = EXCLUDED.approvals_created,
                    approvals_resolved = EXCLUDED.approvals_resolved,
                    asks_created = EXCLUDED.asks_created,
                    asks_resolved = EXCLUDED.asks_resolved,
                    informs_created = EXCLUDED.informs_created,
                    board_cards_created = EXCLUDED.board_cards_created,
                    board_cards_shipped = EXCLUDED.board_cards_shipped,
                    chat_turns_webui = EXCLUDED.chat_turns_webui,
                    chat_turns_console = EXCLUDED.chat_turns_console,
                    chat_turns_signal = EXCLUDED.chat_turns_signal,
                    signal_messages_in = EXCLUDED.signal_messages_in,
                    signal_messages_out = EXCLUDED.signal_messages_out,
                    updated_at = now()
            """,
            iso_week,
            week_start,
            week_end,
            timezone_name,
            approvals_created,
            approvals_resolved,
            asks_created,
            asks_resolved,
            informs_created,
            board_cards_created,
            board_cards_shipped,
            chat_turns_webui,
            chat_turns_console,
            chat_turns_signal,
            signal_messages_in,
            signal_messages_out,
        )

    async def list_weekly_activity_rollups(self, *, weeks: int = 104) -> list[dict[str, Any]]:
        clamped = max(1, min(int(weeks), 104))
        rows = await self.pool.fetch(
            """
            SELECT iso_week, week_start, week_end, timezone,
                   approvals_created, approvals_resolved,
                   asks_created, asks_resolved, informs_created,
                   board_cards_created, board_cards_shipped,
                   chat_turns_webui, chat_turns_console, chat_turns_signal,
                   signal_messages_in, signal_messages_out, updated_at
            FROM (
                SELECT iso_week, week_start, week_end, timezone,
                       approvals_created, approvals_resolved,
                       asks_created, asks_resolved, informs_created,
                       board_cards_created, board_cards_shipped,
                       chat_turns_webui, chat_turns_console, chat_turns_signal,
                       signal_messages_in, signal_messages_out, updated_at
                FROM principal_weekly_activity_rollups
                ORDER BY week_start DESC
                LIMIT $1
            ) sub
            ORDER BY week_start ASC
            """,
            clamped,
        )
        return [dict(r) for r in rows]

    async def prune_weekly_activity_rollups(self, *, cutoff_week_start: Any) -> int:
        rows = await self.pool.fetch(
            """
            DELETE FROM principal_weekly_activity_rollups
            WHERE week_start < $1
            RETURNING iso_week
            """,
            cutoff_week_start,
        )
        return len(rows)
