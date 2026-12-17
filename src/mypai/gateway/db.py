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

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
REQUEST_NOTIFY_CHANNEL = "request_resolved"

_BOARD_CARD_COLS = (
    "id, idempotency_key, title, description, source, lane, runner, status, "
    "park_reason, resume_status, priority, risk_level, repo_path, plan_id, "
    "plan_approved, worktree_path, branch_name, base_commit_sha, build_commit_sha, "
    "latest_evidence_id, approval_id, active_dagu_run_id, active_dagu_dag, "
    "attempt_count, last_error, metadata, created_at, updated_at"
)

_BOARD_CARD_UPDATABLE_COLS: frozenset[str] = frozenset(
    {
        "title",
        "description",
        "lane",
        "runner",
        "status",
        "park_reason",
        "resume_status",
        "priority",
        "risk_level",
        "repo_path",
        "plan_id",
        "plan_approved",
        "worktree_path",
        "branch_name",
        "base_commit_sha",
        "build_commit_sha",
        "latest_evidence_id",
        "approval_id",
        "active_dagu_run_id",
        "active_dagu_dag",
        "attempt_count",
        "last_error",
        "metadata",
    }
)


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


class GatewayDatabase:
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
    ) -> int:
        row_id = await self.pool.fetchval(
            """
            INSERT INTO principal_chat_turns
                (session_id, source_channel, role, content, attachments, embedding)
            VALUES ($1, $2, $3, $4, $5::jsonb, $6)
            RETURNING id
            """,
            session_id,
            source_channel,
            role,
            content,
            attachments or [],
            embedding,
        )
        return int(row_id)

    async def update_chat_turn_embedding(self, turn_id: int, embedding: list[float]) -> None:
        await self.pool.execute(
            "UPDATE principal_chat_turns SET embedding = $2 WHERE id = $1",
            turn_id,
            embedding,
        )

    async def list_chat_turns(
        self,
        *,
        limit: int = 50,
        before_id: int | None = None,
        session_id: str | None = None,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """Cursor-paginated interleaved chat timeline across messenger/ui/terminal."""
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
            SELECT id, session_id, source_channel, role, content, attachments, created_at
            FROM (
                SELECT id, session_id, source_channel, role, content, attachments, created_at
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
            SELECT id, session_id, source_channel, role, content, attachments, created_at
            FROM (
                SELECT id, session_id, source_channel, role, content, attachments, created_at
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
                SELECT t.id, t.session_id, t.source_channel, t.role, t.content, t.created_at, fused.rrf_score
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
                SELECT id, session_id, source_channel, role, content, created_at,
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
                SELECT id, session_id, source_channel, role, content, created_at,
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
            SELECT id, session_id, source_channel, role, content, attachments, created_at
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

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            """
            SELECT session_hash, csrf_token, pw_fingerprint, auth_method,
                   created_at, last_seen_at, expires_at
            FROM principal_ui_sessions
            WHERE session_hash = $1 AND expires_at > now()
            """,
            session_hash,
        )
        return dict(row) if row is not None else None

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
        caller_type: str | None = None,
        client_id: str | None = None,
        lane: str | None = None,
        runner: str | None = None,
        model: str | None = None,
        session_id: str | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        duration_ms: int | None = None,
        error_summary: str | None = None,
        metadata: dict[str, Any] | None = None,
        started_at: Any | None = None,
        finished_at: Any | None = None,
        ttl_days: int = 7,
    ) -> dict[str, Any]:
        """Insert or merge a turn telemetry record monotonically (never regress terminal status)."""
        row = await self.pool.fetchrow(
            """
            INSERT INTO principal_turn_telemetry (
                call_id, parent_call_id, source, caller_type, client_id, lane, runner,
                model, session_id, status, input_tokens, cached_input_tokens, output_tokens,
                duration_ms, error_summary, metadata, started_at, finished_at, expires_at
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7,
                $8, $9, $10, $11, $12, $13,
                $14, $15, $16::jsonb,
                COALESCE($17::timestamptz, now()),
                CASE
                    WHEN $18::timestamptz IS NOT NULL THEN $18::timestamptz
                    WHEN $10 IN ('done', 'error', 'cancelled') THEN now()
                    ELSE NULL
                END,
                now() + make_interval(days => $19)
            )
            ON CONFLICT (call_id) DO UPDATE SET
                parent_call_id = COALESCE(EXCLUDED.parent_call_id, principal_turn_telemetry.parent_call_id),
                source = CASE
                    WHEN EXCLUDED.source <> '' THEN EXCLUDED.source
                    ELSE principal_turn_telemetry.source
                END,
                caller_type = COALESCE(EXCLUDED.caller_type, principal_turn_telemetry.caller_type),
                client_id = COALESCE(EXCLUDED.client_id, principal_turn_telemetry.client_id),
                lane = COALESCE(EXCLUDED.lane, principal_turn_telemetry.lane),
                runner = COALESCE(EXCLUDED.runner, principal_turn_telemetry.runner),
                model = COALESCE(EXCLUDED.model, principal_turn_telemetry.model),
                session_id = COALESCE(EXCLUDED.session_id, principal_turn_telemetry.session_id),
                status = CASE
                    WHEN principal_turn_telemetry.status IN ('done', 'error', 'cancelled')
                         AND EXCLUDED.status = 'running'
                    THEN principal_turn_telemetry.status
                    ELSE EXCLUDED.status
                END,
                input_tokens = COALESCE(EXCLUDED.input_tokens, principal_turn_telemetry.input_tokens),
                cached_input_tokens = COALESCE(
                    EXCLUDED.cached_input_tokens, principal_turn_telemetry.cached_input_tokens
                ),
                output_tokens = COALESCE(EXCLUDED.output_tokens, principal_turn_telemetry.output_tokens),
                duration_ms = COALESCE(EXCLUDED.duration_ms, principal_turn_telemetry.duration_ms),
                error_summary = COALESCE(EXCLUDED.error_summary, principal_turn_telemetry.error_summary),
                metadata = principal_turn_telemetry.metadata || EXCLUDED.metadata,
                started_at = LEAST(principal_turn_telemetry.started_at, EXCLUDED.started_at),
                finished_at = COALESCE(principal_turn_telemetry.finished_at, EXCLUDED.finished_at),
                expires_at = GREATEST(principal_turn_telemetry.expires_at, EXCLUDED.expires_at)
            RETURNING call_id, parent_call_id, source, caller_type, client_id, lane, runner,
                      model, session_id, status, input_tokens, cached_input_tokens, output_tokens,
                      duration_ms, error_summary, metadata, started_at, finished_at, expires_at
            """,
            call_id,
            parent_call_id,
            source,
            caller_type,
            client_id,
            lane,
            runner,
            model,
            session_id,
            status,
            input_tokens,
            cached_input_tokens,
            output_tokens,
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
            SELECT call_id, parent_call_id, source, caller_type, client_id, lane, runner,
                   model, session_id, status, input_tokens, cached_input_tokens, output_tokens,
                   duration_ms, error_summary, metadata, started_at, finished_at, expires_at
            FROM principal_turn_telemetry
            WHERE call_id = $1 AND expires_at > now()
            """,
            call_id,
        )
        return dict(row) if row is not None else None

    async def list_turn_telemetry(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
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
        if since is not None:
            params.append(since)
            clauses.append(f"started_at >= ${len(params)}::timestamptz")
        params.append(max(1, min(int(limit), 500)))
        limit_param = f"${len(params)}"
        where = " AND ".join(clauses)
        rows = await self.pool.fetch(
            f"""
            SELECT call_id, parent_call_id, source, caller_type, client_id, lane, runner,
                   model, session_id, status, input_tokens, cached_input_tokens, output_tokens,
                   duration_ms, error_summary, metadata, started_at, finished_at, expires_at
            FROM principal_turn_telemetry
            WHERE {where}
            ORDER BY started_at DESC
            LIMIT {limit_param}
            """,
            *params,
        )
        return [dict(r) for r in rows]

    async def prune_expired_turn_telemetry(self) -> int:
        res = await self.pool.execute(
            "DELETE FROM principal_turn_telemetry WHERE expires_at <= now()"
        )
        try:
            return int(res.split()[-1])
        except Exception:
            return 0

    async def create_board_card(
        self,
        *,
        card_id: str,
        title: str,
        description: str,
        source: str,
        lane: str,
        runner: str,
        status: str = "ideas",
        priority: int = 100,
        risk_level: str = "low",
        repo_path: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert a Work Board card (returning existing card if idempotency_key matches)."""
        if idempotency_key:
            existing = await self.get_board_card_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing
        row = await self.pool.fetchrow(
            f"""
            INSERT INTO board_cards (
                id, idempotency_key, title, description, source, lane, runner,
                status, priority, risk_level, repo_path, metadata
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::jsonb)
            RETURNING {_BOARD_CARD_COLS}
            """,
            card_id,
            idempotency_key,
            title,
            description,
            source,
            lane,
            runner,
            status,
            int(priority),
            risk_level,
            repo_path,
            metadata or {},
        )
        assert row is not None
        return dict(row)

    async def get_board_card(self, card_id: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            f"SELECT {_BOARD_CARD_COLS} FROM board_cards WHERE id = $1",
            card_id,
        )
        return dict(row) if row is not None else None

    async def get_board_card_by_idempotency_key(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            f"SELECT {_BOARD_CARD_COLS} FROM board_cards WHERE idempotency_key = $1",
            idempotency_key,
        )
        return dict(row) if row is not None else None

    async def list_board_card_ids(self) -> list[str]:
        rows = await self.pool.fetch("SELECT id FROM board_cards ORDER BY created_at DESC")
        return [str(r["id"]) for r in rows]

    async def list_board_cards(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        since: Any | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            params.append(status)
            clauses.append(f"status = ${len(params)}")
        if lane:
            params.append(lane)
            clauses.append(f"lane = ${len(params)}")
        if since is not None:
            params.append(since)
            clauses.append(f"updated_at >= ${len(params)}::timestamptz")
        params.append(max(1, min(int(limit), 500)))
        limit_param = f"${len(params)}"
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self.pool.fetch(
            f"""
            SELECT {_BOARD_CARD_COLS}
            FROM board_cards
            {where}
            ORDER BY priority DESC, created_at ASC
            LIMIT {limit_param}
            """,
            *params,
        )
        return [dict(r) for r in rows]

    async def update_board_card(
        self,
        card_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Update whitelisted columns on a board_cards row and bump updated_at."""
        if not fields:
            return await self.get_board_card(card_id)
        sets: list[str] = []
        params: list[Any] = [card_id]
        for key, value in fields.items():
            if key not in _BOARD_CARD_UPDATABLE_COLS:
                raise ValueError(f"Column {key!r} is not updatable on board_cards")
            params.append(value)
            cast = "::jsonb" if key == "metadata" else ""
            sets.append(f"{key} = ${len(params)}{cast}")
        sets.append("updated_at = now()")
        row = await self.pool.fetchrow(
            f"""
            UPDATE board_cards
            SET {", ".join(sets)}
            WHERE id = $1
            RETURNING {_BOARD_CARD_COLS}
            """,
            *params,
        )
        return dict(row) if row is not None else None

    async def delete_board_card(self, card_id: str) -> bool:
        res = await self.pool.execute("DELETE FROM board_cards WHERE id = $1", card_id)
        try:
            return int(res.split()[-1]) > 0
        except Exception:
            return False

    async def reorder_board_cards(self, ordered_ids: list[str]) -> list[dict[str, Any]]:
        """Assign descending priorities to backlog cards in one transaction."""
        updated: list[dict[str, Any]] = []
        base_priority = max(1000, len(ordered_ids) * 10 + 100)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for idx, card_id in enumerate(ordered_ids):
                    prio = base_priority - idx * 10
                    row = await conn.fetchrow(
                        f"""
                        UPDATE board_cards
                        SET priority = $2, updated_at = now()
                        WHERE id = $1
                        RETURNING {_BOARD_CARD_COLS}
                        """,
                        card_id,
                        prio,
                    )
                    if row is not None:
                        updated.append(dict(row))
        return updated

    async def claim_next_dispatchable_card(
        self,
        *,
        from_status: str,
        to_status: str,
        lane: str | None,
        dagu_dag: str,
        dagu_run_id: str,
        require_plan_approved: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically claim the highest-priority idle card via FOR UPDATE SKIP LOCKED."""
        clauses = ["status = $1", "active_dagu_run_id IS NULL"]
        params: list[Any] = [from_status]
        if lane is not None:
            params.append(lane)
            clauses.append(f"lane = ${len(params)}")
        if require_plan_approved:
            clauses.append("plan_approved = TRUE")
        where = " AND ".join(clauses)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                candidate = await conn.fetchrow(
                    f"""
                    SELECT id
                    FROM board_cards
                    WHERE {where}
                    ORDER BY priority DESC, created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """,
                    *params,
                )
                if candidate is None:
                    return None
                row = await conn.fetchrow(
                    f"""
                    UPDATE board_cards
                    SET status = $2,
                        active_dagu_dag = $3,
                        active_dagu_run_id = $4,
                        last_error = NULL,
                        updated_at = now()
                    WHERE id = $1
                    RETURNING {_BOARD_CARD_COLS}
                    """,
                    candidate["id"],
                    to_status,
                    dagu_dag,
                    dagu_run_id,
                )
                return dict(row) if row is not None else None

    async def list_active_board_cards(self) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            f"""
            SELECT {_BOARD_CARD_COLS}
            FROM board_cards
            WHERE active_dagu_run_id IS NOT NULL
            ORDER BY updated_at ASC
            """
        )
        return [dict(r) for r in rows]

    async def count_board_cards_by_status_lane(self) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT status, lane, plan_approved, COUNT(*)::int AS cnt
            FROM board_cards
            GROUP BY status, lane, plan_approved
            """
        )
        return [dict(r) for r in rows]

    async def create_board_evidence_pack(
        self,
        *,
        pack_id: str,
        card_id: str,
        attempt_no: int,
        dagu_run_id: str,
        plan_id: str,
        build_commit_sha: str | None,
        goal_status: str,
        test_status: str,
        artifact_dir: str,
        summary_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = await self.pool.fetchrow(
            """
            INSERT INTO board_evidence_packs (
                id, card_id, attempt_no, dagu_run_id, plan_id, build_commit_sha,
                goal_status, test_status, artifact_dir, summary_json, ui_surface
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb)
            RETURNING id, card_id, attempt_no, dagu_run_id, plan_id, build_commit_sha,
                      goal_status, test_status, artifact_dir, summary_json, ui_surface, created_at
            """,
            pack_id,
            card_id,
            int(attempt_no),
            dagu_run_id,
            plan_id,
            build_commit_sha,
            goal_status,
            test_status,
            artifact_dir,
            summary_json,
            ui_surface,
        )
        assert row is not None
        return dict(row)

    async def get_board_evidence_pack(self, pack_id: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            """
            SELECT id, card_id, attempt_no, dagu_run_id, plan_id, build_commit_sha,
                   goal_status, test_status, artifact_dir, summary_json, ui_surface, created_at
            FROM board_evidence_packs
            WHERE id = $1
            """,
            pack_id,
        )
        return dict(row) if row is not None else None

    async def list_board_evidence_packs(self, card_id: str) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, card_id, attempt_no, dagu_run_id, plan_id, build_commit_sha,
                   goal_status, test_status, artifact_dir, summary_json, ui_surface, created_at
            FROM board_evidence_packs
            WHERE card_id = $1
            ORDER BY attempt_no DESC, created_at DESC
            """,
            card_id,
        )
        return [dict(r) for r in rows]

    async def insert_board_event(
        self,
        *,
        card_id: str,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = await self.pool.fetchrow(
            """
            INSERT INTO board_events (card_id, actor, event_type, payload)
            VALUES ($1, $2, $3, $4::jsonb)
            RETURNING id, card_id, actor, event_type, payload, created_at
            """,
            card_id,
            actor,
            event_type,
            payload or {},
        )
        assert row is not None
        return dict(row)

    async def list_board_events(self, card_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, card_id, actor, event_type, payload, created_at
            FROM board_events
            WHERE card_id = $1
            ORDER BY id DESC
            LIMIT $2
            """,
            card_id,
            max(1, min(int(limit), 500)),
        )
        return [dict(r) for r in rows]
