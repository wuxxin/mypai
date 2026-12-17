"""Native Signal poll lifecycle: create, resolve on vote, auto-terminate, and TTL default fallback."""

from __future__ import annotations

import asyncio
import logging
import secrets
from datetime import datetime
from typing import Any, Literal

from mypai.defaults import DEFAULT_PARKED_FLOOR_SECONDS
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "resolved_at", "parked_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


class PollService:
    """Manages native Signal polls backed by PostgreSQL with auto-close and TTL defaults."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase,
        channel: ChannelAdapter,
    ) -> None:
        self._cfg = config
        self._db = db
        self._channel = channel
        self._on_resolved: Any = None
        self._reaper_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def set_on_resolved(self, callback: Any) -> None:
        """Register an optional async callback(poll_dict) invoked when a poll/ask is answered or closed."""
        self._on_resolved = callback

    async def _cleanup_poll_message(self, sent_ts: int) -> None:
        """Clean up a resolved Signal poll bubble via remote-delete (default) or terminate."""
        mode = self._cfg.signal.poll_cleanup
        if mode == "none":
            return
        if mode == "remote_delete":
            fn = getattr(self._channel, "remote_delete", None)
            if callable(fn):
                ok = await fn(sent_ts)
                if ok:
                    return
                log.warning(
                    "remote_delete failed for poll ts=%s; falling back to terminate_poll",
                    sent_ts,
                )
        await self._channel.terminate_poll(sent_ts)

    async def start(self) -> None:
        self._stop_event.clear()
        self._reaper_task = asyncio.create_task(self._reaper_loop(), name="poll-reaper")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
            self._reaper_task = None

    async def create_poll(
        self,
        *,
        source: str,
        question: str,
        options: list[str],
        allow_multiple: bool = False,
        default_option: str | None = None,
        ttl_seconds: int | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        clean_options = [opt.strip() for opt in options if opt.strip()]
        if len(clean_options) < 2:
            raise ValueError("At least 2 non-empty ask options are required")

        if default_option is not None and default_option not in clean_options:
            raise ValueError(f"default_option {default_option!r} must be one of {clean_options}")

        if idempotency_key:
            existing = await self._db.pool.fetchrow(
                "SELECT * FROM principal_asks WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is not None:
                return _row_to_dict(existing)

        ttl = ttl_seconds if ttl_seconds is not None else self._cfg.approval_default_ttl_seconds
        poll_id = f"PL-{secrets.token_hex(4).upper()}"

        sent = await self._channel.send_poll(
            question,
            clean_options,
            allow_multiple=allow_multiple,
        )

        row = await self._db.pool.fetchrow(
            """
            INSERT INTO principal_asks (
                id, source, question, options, allow_multiple, default_option,
                sent_ts, channel, idempotency_key, metadata, ui_surface,
                session_id, session_title, expires_at
            )
            VALUES (
                $1, $2, $3, $4::jsonb, $5, $6,
                $7, $8, $9, $10::jsonb, $11::jsonb,
                $12, $13, now() + make_interval(secs => $14)
            )
            RETURNING *
            """,
            poll_id,
            source,
            question,
            clean_options,
            allow_multiple,
            default_option,
            sent.sent_ts,
            sent.channel,
            idempotency_key,
            metadata or {},
            ui_surface,
            session_id,
            session_title,
            float(ttl),
        )
        assert row is not None
        return _row_to_dict(row)

    async def get_poll(self, poll_id: str) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            "SELECT * FROM principal_asks WHERE id = $1",
            poll_id,
        )
        return _row_to_dict(row) if row is not None else None

    async def get_pending_by_sent_ts(self, sent_ts: int) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            """
            SELECT * FROM principal_asks
            WHERE sent_ts = $1 AND status = 'pending'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            sent_ts,
        )
        return _row_to_dict(row) if row is not None else None

    async def list_polls(
        self, *, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if status:
            rows = await self._db.pool.fetch(
                "SELECT * FROM principal_asks WHERE status = $1 ORDER BY created_at DESC LIMIT $2",
                status,
                limit,
            )
        else:
            rows = await self._db.pool.fetch(
                "SELECT * FROM principal_asks ORDER BY created_at DESC LIMIT $1",
                limit,
            )
        return [_row_to_dict(r) for r in rows]

    async def list_open_polls(self) -> list[dict[str, Any]]:
        rows = await self._db.pool.fetch(
            """
            SELECT * FROM principal_asks
            WHERE (status = 'pending' AND (expires_at IS NULL OR expires_at > now()))
               OR status = 'parked'
            ORDER BY created_at ASC
            """
        )
        return [_row_to_dict(r) for r in rows]

    async def park_pending(self, *, request_id: str | None = None) -> list[dict[str, Any]]:
        if request_id:
            rows = await self._db.pool.fetch(
                """
                UPDATE principal_asks
                SET status = 'parked',
                    ttl_remaining_seconds = GREATEST(
                        $2,
                        EXTRACT(EPOCH FROM (expires_at - now()))
                    ),
                    parked_at = now(),
                    expires_at = NULL,
                    routing_target = 'parked',
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE id = $1 AND status = 'pending' AND expires_at > now()
                RETURNING *
                """,
                request_id,
                float(DEFAULT_PARKED_FLOOR_SECONDS),
            )
        else:
            rows = await self._db.pool.fetch(
                """
                UPDATE principal_asks
                SET status = 'parked',
                    ttl_remaining_seconds = GREATEST(
                        $1,
                        EXTRACT(EPOCH FROM (expires_at - now()))
                    ),
                    parked_at = now(),
                    expires_at = NULL,
                    routing_target = 'parked',
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE status = 'pending' AND expires_at > now()
                RETURNING *
                """,
                float(DEFAULT_PARKED_FLOOR_SECONDS),
            )
        parked = [_row_to_dict(r) for r in rows]
        for item in parked:
            await self._notify_waiters(str(item["id"]))
        return parked

    async def unpark_all(self, *, routing_target: str | None = None) -> list[dict[str, Any]]:
        default_ttl = float(self._cfg.approval_default_ttl_seconds)
        target = routing_target or self._channel.name
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_asks
            SET status = 'pending',
                expires_at = now() + make_interval(
                    secs => GREATEST($3, COALESCE(ttl_remaining_seconds, $1))
                ),
                parked_at = NULL,
                routing_target = $2
            WHERE status = 'parked'
            RETURNING *
            """,
            default_ttl,
            target,
            float(DEFAULT_PARKED_FLOOR_SECONDS),
        )
        return [_row_to_dict(r) for r in rows]

    async def handle_vote(
        self,
        *,
        poll_target_ts: int,
        option_indexes: list[int],
        resolved_by: str = "signal:poll_vote",
    ) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            """
            SELECT * FROM principal_asks
            WHERE sent_ts = $1 AND status = 'pending'
            ORDER BY created_at DESC
            LIMIT 1
            """,
            poll_target_ts,
        )
        if row is None:
            return None

        options: list[str] = list(row["options"] or [])
        selected = [options[i] for i in option_indexes if 0 <= i < len(options)]
        if not selected:
            return None

        poll_id = str(row["id"])
        allow_multiple = bool(row["allow_multiple"])

        updated = await self._db.pool.fetchrow(
            """
            UPDATE principal_asks
            SET status = CASE WHEN $2 THEN status ELSE 'answered' END,
                selected_options = $3::jsonb,
                resolved_by = $4,
                resolved_at = CASE WHEN $2 THEN resolved_at ELSE now() END
            WHERE id = $1 AND status = 'pending'
            RETURNING *
            """,
            poll_id,
            allow_multiple,
            selected,
            resolved_by,
        )
        if updated is None:
            return None

        result = _row_to_dict(updated)
        if not allow_multiple:
            await self._cleanup_poll_message(poll_target_ts)
            await self._notify_waiters(poll_id)
            if self._on_resolved is not None:
                await self._on_resolved(result)
        return result

    async def finalize_poll_by_sent_ts(
        self,
        poll_target_ts: int,
        *,
        action: Literal["finalize", "cancel"] = "finalize",
        resolved_by: str = "signal:reaction",
    ) -> dict[str, Any] | None:
        """Finalize (👍) or cancel (👎) a pending Signal poll (especially multi-select) by sent_ts."""
        pending = await self.get_pending_by_sent_ts(poll_target_ts)
        if pending is None:
            return None
        poll_id = str(pending["id"])
        if action == "cancel":
            return await self.close_poll(
                poll_id,
                status="cancelled",
                resolved_by=resolved_by,
            )

        updated = await self._db.pool.fetchrow(
            """
            UPDATE principal_asks
            SET status = 'answered',
                selected_options = CASE
                    WHEN jsonb_array_length(selected_options) > 0 THEN selected_options
                    WHEN default_option IS NOT NULL THEN jsonb_build_array(default_option)
                    ELSE '[]'::jsonb
                END,
                resolved_by = $2,
                resolved_at = now()
            WHERE id = $1 AND status = 'pending'
            RETURNING *
            """,
            poll_id,
            resolved_by,
        )
        if updated is None:
            return None
        result = _row_to_dict(updated)
        await self._cleanup_poll_message(poll_target_ts)
        await self._notify_waiters(poll_id)
        if self._on_resolved is not None:
            await self._on_resolved(result)
        return result

    async def answer_poll(
        self,
        poll_id: str,
        *,
        selected_options: list[str] | None = None,
        answer: str | None = None,
        answers: dict[str, Any] | None = None,
        resolved_by: str = "desktop",
    ) -> dict[str, Any] | None:
        """Resolve a pending or parked poll/ask from desktop bridge or API."""
        clean_sel = [str(o) for o in (selected_options or []) if str(o).strip()]
        ans_text = answer if answer is not None else (", ".join(clean_sel) if clean_sel else None)
        meta_patch = {"desktop_answers": answers} if answers else {}
        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_asks
            SET status = 'answered',
                selected_options = COALESCE($2::jsonb, selected_options),
                answer = COALESCE($3, answer),
                resolved_by = $4,
                resolved_at = now(),
                metadata = COALESCE(metadata, '{}'::jsonb) || $5::jsonb
            WHERE id = $1 AND status IN ('pending', 'parked')
            RETURNING *
            """,
            poll_id,
            clean_sel if clean_sel else None,
            ans_text,
            resolved_by,
            meta_patch,
        )
        if row is None:
            return None
        result = _row_to_dict(row)
        if result.get("sent_ts") is not None:
            await self._cleanup_poll_message(int(result["sent_ts"]))
        await self._notify_waiters(poll_id)
        if self._on_resolved is not None:
            await self._on_resolved(result)
        return result

    async def close_poll(
        self,
        poll_id: str,
        *,
        status: str = "cancelled",
        selected_options: list[str] | None = None,
        resolved_by: str = "api:close",
    ) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_asks
            SET status = $2,
                selected_options = COALESCE($3::jsonb, selected_options),
                resolved_by = $4,
                resolved_at = now()
            WHERE id = $1 AND status = 'pending'
            RETURNING *
            """,
            poll_id,
            status,
            selected_options,
            resolved_by,
        )
        if row is None:
            return None
        result = _row_to_dict(row)
        if result.get("sent_ts") is not None:
            await self._cleanup_poll_message(int(result["sent_ts"]))
        await self._notify_waiters(poll_id)
        if self._on_resolved is not None:
            await self._on_resolved(result)
        return result

    async def wait_for_resolution(
        self,
        poll_id: str,
        *,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        key = f"poll:{poll_id}"
        event = self._db.register_approval_waiter(key)
        deadline = asyncio.get_running_loop().time() + max(0.1, float(timeout_seconds))
        try:
            while True:
                current = await self.get_poll(poll_id)
                if current is None:
                    raise KeyError(f"Unknown poll {poll_id}")
                if current["status"] != "pending":
                    return current
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    await self.reap_expired()
                    latest = await self.get_poll(poll_id)
                    assert latest is not None
                    return latest
                event.clear()
                try:
                    await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
                except TimeoutError:
                    continue
        finally:
            self._db.unregister_approval_waiter(key, event)

    async def reap_expired(self) -> list[dict[str, Any]]:
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_asks
            SET status = CASE
                    WHEN allow_multiple AND jsonb_array_length(selected_options) > 0 THEN 'answered'
                    ELSE 'expired'
                END,
                selected_options = CASE
                    WHEN jsonb_array_length(selected_options) > 0 THEN selected_options
                    WHEN default_option IS NOT NULL THEN jsonb_build_array(default_option)
                    ELSE '[]'::jsonb
                END,
                resolved_by = COALESCE(resolved_by, 'ttl:expired'),
                resolved_at = now()
            WHERE status = 'pending' AND expires_at <= now()
            RETURNING *
            """
        )
        reaped: list[dict[str, Any]] = []
        for row in rows:
            item = _row_to_dict(row)
            reaped.append(item)
            if item.get("sent_ts") is not None:
                await self._cleanup_poll_message(int(item["sent_ts"]))
            await self._notify_waiters(str(item["id"]))
            if self._on_resolved is not None:
                await self._on_resolved(item)
        return reaped

    async def _notify_waiters(self, poll_id: str) -> None:
        try:
            await self._db.notify_approval_resolved(f"poll:{poll_id}")
        except Exception:
            log.debug("Failed to pg_notify for poll %s", poll_id, exc_info=True)

    async def _reaper_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.reap_expired()
            except Exception:
                log.warning("Poll reaper iteration failed", exc_info=True)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._cfg.approval_reaper_interval_seconds,
                )
            except TimeoutError:
                continue
