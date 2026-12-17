"""Unified AskService: AK-<uuidv7> asks, Signal polls, form_answers, parking & lifecycle."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any, Literal

from mypai.defaults import DEFAULT_PARKED_FLOOR_SECONDS
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import new_ask_id, short_handle
from mypai.gateway.schemas import OnTimeoutPolicy, TargetChannel
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "resolved_at", "parked_at", "parked_expires_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


def _is_native_poll(ask: dict[str, Any]) -> bool:
    """Return True if the ask was sent as a native Signal poll (>=2 options, non-free-text)."""
    opts = ask.get("options") or []
    raw_meta = ask.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    return len(opts) >= 2 and not bool(meta.get("free_text"))


def _format_ask_via(resolved_by: str | None) -> str:
    raw = str(resolved_by or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower == "ui" or lower.startswith("ui:"):
        return "via UI"
    if lower == "desktop" or lower.startswith("desktop:"):
        return "via Desktop"
    if lower.startswith("controller:"):
        ctrl_name = raw.split(":", 1)[1].strip() or "controller"
        return f"via {ctrl_name}"
    if lower == "terminal" or lower.startswith("terminal:"):
        return "via Terminal"
    if lower == "api" or lower.startswith("api:"):
        return "via API"
    return ""


def format_ask_edit_text(ask: dict[str, Any]) -> str:
    """Format in-place Signal edit text when a text ask is answered, cancelled, or expired."""
    status = str(ask.get("status") or "").strip().lower()
    via = _format_ask_via(ask.get("resolved_by"))
    via_suffix = f" {via}" if via else ""
    badge = short_handle(str(ask["id"]))

    if status == "answered":
        banner = f"✅ Answered{via_suffix}"
    elif status == "expired":
        banner = "⏱ Expired"
    else:
        banner = f"❌ Cancelled{via_suffix}"

    parts = [f"{banner} · **{badge}**", str(ask.get("question") or "")]
    if status == "answered":
        ans = ask.get("answer")
        sel = ask.get("selected_options") or []
        ans_str = str(ans).strip() if ans else ", ".join(str(x) for x in sel)
        if ans_str:
            parts.append(f"→ {ans_str}")
    return "\n\n".join(p for p in parts if p)


class AskService:
    """Manages principal asks (choice polls, forms, free-text) backed by PostgreSQL."""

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

    def set_on_resolved(self, callback: Any) -> None:
        """Register an optional async callback(ask_dict) invoked when an ask is answered or closed."""
        self._on_resolved = callback

    async def _cleanup_ask_message(self, sent_ts: int) -> None:
        """Clean up a resolved Signal poll bubble via remote_delete (default) or terminate."""
        mode = self._cfg.signal.ask_cleanup
        if mode == "none":
            return
        if mode == "remote_delete":
            fn = getattr(self._channel, "remote_delete", None)
            if callable(fn):
                ok = await fn(sent_ts)
                if ok:
                    return
                log.warning(
                    "remote_delete failed for ask ts=%s; falling back to terminate_poll",
                    sent_ts,
                )
        await self._channel.terminate_poll(sent_ts)

    async def _sync_signal_resolution(self, ask: dict[str, Any]) -> None:
        """Clean up native Signal polls or edit text asks in place via editTimestamp."""
        raw_ts = ask.get("sent_ts")
        sent_ts: int | None = int(raw_ts) if raw_ts is not None else None
        if sent_ts is None and hasattr(self._db, "list_message_refs"):
            ask_id = str(ask.get("id") or "")
            if ask_id:
                for chan in ("messenger", "signal"):
                    refs = await self._db.list_message_refs("ask", ask_id, channel=chan)
                    if refs:
                        ext = str(refs[0].get("external_id") or "")
                        if ext.isdigit():
                            sent_ts = int(ext)
                            break
        if sent_ts is None:
            return
        if _is_native_poll(ask):
            await self._cleanup_ask_message(sent_ts)
            return
        try:
            await self._channel.send_message(
                format_ask_edit_text(ask),
                edit_timestamp=sent_ts,
                text_mode="styled",
            )
        except Exception:
            log.warning(
                "Failed to edit Signal ask %s (ts=%s) in place",
                ask.get("id"),
                sent_ts,
                exc_info=True,
            )

    async def _save_ref(self, channel: str, external_id: str, ask_id: str) -> None:
        if hasattr(self._db, "save_message_ref"):
            try:
                await self._db.save_message_ref(
                    channel=channel,
                    external_id=str(external_id),
                    target_kind="ask",
                    target_id=ask_id,
                    is_primary=True,
                )
            except Exception:
                log.debug("Could not record ask message ref for %s", ask_id, exc_info=True)

    async def create_ask(
        self,
        *,
        source: str,
        question: str,
        options: list[str] | None = None,
        allow_multiple: bool = False,
        free_text: bool = False,
        default_option: str | None = None,
        ttl_seconds: int | None = None,
        target_channel: TargetChannel = "auto",
        routing_target: str | None = None,
        routing_reason: str | None = None,
        on_timeout: OnTimeoutPolicy = "park",
        max_parked_seconds: int | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        deliver: bool = True,
        parked: bool = False,
        delegated_to: str | None = None,
        delegation_verdict: dict[str, Any] | None = None,
        desktop_notification_id: int | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
        ask_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a pending or parked ask and optionally deliver it to messenger."""
        clean_options = [opt.strip() for opt in (options or []) if opt.strip()]
        if not free_text and clean_options and len(clean_options) < 2:
            raise ValueError("At least 2 non-empty ask options are required when options are given")
        if default_option is not None and clean_options and default_option not in clean_options:
            raise ValueError(f"default_option {default_option!r} must be one of {clean_options}")

        if idempotency_key:
            existing = await self._db.pool.fetchrow(
                "SELECT * FROM principal_asks WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is not None:
                return _row_to_dict(existing)

        ttl = (
            ttl_seconds
            if ttl_seconds is not None
            else self._cfg.routing.default_approval_ttl_seconds
        )
        eff_id = ask_id or new_ask_id()
        meta = dict(metadata or {})
        if free_text:
            meta["free_text"] = True

        if parked:
            meta["was_parked"] = True
            row = await self._db.pool.fetchrow(
                """
                INSERT INTO principal_asks (
                    id, kind, source, question, options, allow_multiple, default_option,
                    status, channel, idempotency_key, metadata, ui_surface,
                    ttl_remaining_seconds, parked_at, parked_expires_at,
                    delegated_to, delegation_verdict,
                    target_channel, routing_target, routing_reason,
                    on_timeout, max_parked_seconds,
                    session_id, session_title, expires_at
                )
                VALUES (
                    $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                    'parked', 'parked', $7, $8::jsonb, $9::jsonb,
                    $10, now(),
                    CASE WHEN $16::int IS NULL THEN NULL
                         ELSE now() + make_interval(secs => $16::double precision) END,
                    $11, $12::jsonb,
                    $13, 'parked', $14,
                    $15, $16,
                    $17, $18, NULL
                )
                RETURNING *
                """,
                eff_id,
                source,
                question,
                clean_options,
                allow_multiple,
                default_option,
                idempotency_key,
                meta,
                ui_surface,
                float(ttl),
                delegated_to,
                delegation_verdict,
                target_channel,
                routing_reason,
                on_timeout,
                max_parked_seconds,
                session_id,
                session_title,
            )
            assert row is not None
            return _row_to_dict(row)

        sent_ts: int | None = None
        eff_channel = "messenger" if deliver else (routing_target or "desktop")
        if deliver:
            if len(clean_options) >= 2 and not free_text:
                sent = await self._channel.send_poll(
                    question,
                    clean_options,
                    allow_multiple=allow_multiple,
                )
            else:
                sent = await self._channel.send_message(
                    f"❓ **{short_handle(eff_id)}** ({source})\n\n{question}",
                    text_mode="styled",
                )
            sent_ts = sent.sent_ts
            eff_channel = "messenger"

        row = await self._db.pool.fetchrow(
            """
            INSERT INTO principal_asks (
                id, kind, source, question, options, allow_multiple, default_option,
                status, sent_ts, channel, idempotency_key, metadata, ui_surface,
                delegated_to, delegation_verdict,
                target_channel, routing_target, routing_reason,
                on_timeout, max_parked_seconds, desktop_notification_id,
                session_id, session_title, expires_at
            )
            VALUES (
                $1, 'ask', $2, $3, $4::jsonb, $5, $6,
                'pending', $7, $8, $9, $10::jsonb, $11::jsonb,
                $12, $13::jsonb,
                $14, $15, $16,
                $17, $18, $19,
                $20, $21, now() + make_interval(secs => $22)
            )
            RETURNING *
            """,
            eff_id,
            source,
            question,
            clean_options,
            allow_multiple,
            default_option,
            sent_ts,
            eff_channel,
            idempotency_key,
            meta,
            ui_surface,
            delegated_to,
            delegation_verdict,
            target_channel,
            routing_target or eff_channel,
            routing_reason,
            on_timeout,
            max_parked_seconds,
            desktop_notification_id,
            session_id,
            session_title,
            float(ttl),
        )
        assert row is not None
        if sent_ts is not None:
            await self._save_ref("messenger", str(sent_ts), eff_id)
        if desktop_notification_id is not None:
            await self._save_ref("desktop", str(desktop_notification_id), eff_id)
        return _row_to_dict(row)

    async def set_desktop_notification_id(self, ask_id: str, notification_id: int) -> None:
        await self._db.pool.execute(
            "UPDATE principal_asks SET desktop_notification_id = $2 WHERE id = $1",
            ask_id,
            int(notification_id),
        )
        await self._save_ref("desktop", str(int(notification_id)), ask_id)

    async def record_messenger_sent_ts(
        self,
        ask_id: str,
        sent_ts: int,
        *,
        routing_target: str | None = None,
    ) -> None:
        if routing_target is not None:
            await self._db.pool.execute(
                "UPDATE principal_asks SET sent_ts = $2, routing_target = $3 WHERE id = $1",
                ask_id,
                int(sent_ts),
                routing_target,
            )
        else:
            await self._db.pool.execute(
                "UPDATE principal_asks SET sent_ts = $2 WHERE id = $1",
                ask_id,
                int(sent_ts),
            )
        await self._save_ref("messenger", str(int(sent_ts)), ask_id)

    async def get_ask(self, ask_id: str) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            "SELECT * FROM principal_asks WHERE id = $1",
            ask_id,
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
        if row is not None:
            return _row_to_dict(row)
        if hasattr(self._db, "lookup_message_ref"):
            ref = await self._db.lookup_message_ref("messenger", str(sent_ts))
            if ref is not None and ref.get("target_kind") == "ask":
                item = await self.get_ask(str(ref["target_id"]))
                if item is not None and item.get("status") == "pending":
                    return item
        return None

    async def list_asks(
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

    async def list_open_asks(self) -> list[dict[str, Any]]:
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
                        COALESCE(EXTRACT(EPOCH FROM (expires_at - now())), $2)
                    ),
                    parked_at = now(),
                    parked_expires_at = CASE
                        WHEN max_parked_seconds IS NULL THEN NULL
                        ELSE now() + make_interval(secs => max_parked_seconds::double precision)
                    END,
                    expires_at = NULL,
                    routing_target = 'parked',
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE id = $1 AND status = 'pending'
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
                        COALESCE(EXTRACT(EPOCH FROM (expires_at - now())), $1)
                    ),
                    parked_at = now(),
                    parked_expires_at = CASE
                        WHEN max_parked_seconds IS NULL THEN NULL
                        ELSE now() + make_interval(secs => max_parked_seconds::double precision)
                    END,
                    expires_at = NULL,
                    routing_target = 'parked',
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE status = 'pending' AND (expires_at IS NULL OR expires_at > now())
                RETURNING *
                """,
                float(DEFAULT_PARKED_FLOOR_SECONDS),
            )
        parked = [_row_to_dict(r) for r in rows]
        for item in parked:
            await self._notify_waiters(str(item["id"]))
        return parked

    async def unpark_all(self, *, routing_target: str | None = None) -> list[dict[str, Any]]:
        default_ttl = float(self._cfg.routing.default_approval_ttl_seconds)
        target = routing_target or "messenger"
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_asks
            SET status = 'pending',
                expires_at = now() + make_interval(
                    secs => GREATEST($3, COALESCE(ttl_remaining_seconds, $1))
                ),
                parked_at = NULL,
                parked_expires_at = NULL,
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
        resolved_by: str = "messenger:poll_vote",
    ) -> dict[str, Any] | None:
        pending = await self.get_pending_by_sent_ts(poll_target_ts)
        if pending is None:
            return None

        options: list[str] = list(pending.get("options") or [])
        selected = [options[i] for i in option_indexes if 0 <= i < len(options)]
        if not selected:
            return None

        ask_id = str(pending["id"])
        allow_multiple = bool(pending.get("allow_multiple"))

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
            ask_id,
            allow_multiple,
            selected,
            resolved_by,
        )
        if updated is None:
            return None

        result = _row_to_dict(updated)
        if not allow_multiple:
            await self._cleanup_ask_message(poll_target_ts)
            await self._notify_waiters(ask_id)
            if self._on_resolved is not None:
                await self._on_resolved(result)
        return result

    async def finalize_ask_by_sent_ts(
        self,
        poll_target_ts: int,
        *,
        action: Literal["finalize", "cancel"] = "finalize",
        resolved_by: str = "messenger:reaction",
    ) -> dict[str, Any] | None:
        """Finalize (👍) or cancel (👎) a pending Signal poll (especially multi-select) by sent_ts."""
        pending = await self.get_pending_by_sent_ts(poll_target_ts)
        if pending is None:
            return None
        ask_id = str(pending["id"])
        if action == "cancel":
            return await self.close_ask(
                ask_id,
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
            ask_id,
            resolved_by,
        )
        if updated is None:
            return None
        result = _row_to_dict(updated)
        await self._cleanup_ask_message(poll_target_ts)
        await self._notify_waiters(ask_id)
        if self._on_resolved is not None:
            await self._on_resolved(result)
        return result

    async def answer_ask(
        self,
        ask_id: str,
        *,
        selected_options: list[str] | None = None,
        answer: str | None = None,
        form_answers: dict[str, Any] | None = None,
        resolved_by: str = "desktop",
    ) -> dict[str, Any] | None:
        """Resolve a pending or parked ask from desktop bridge, UI, or API."""
        clean_sel = [str(o) for o in (selected_options or []) if str(o).strip()]
        ans_text = answer if answer is not None else (", ".join(clean_sel) if clean_sel else None)
        eff_form = form_answers if form_answers else None
        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_asks
            SET status = 'answered',
                selected_options = COALESCE($2::jsonb, selected_options),
                answer = COALESCE($3, answer),
                form_answers = COALESCE($4::jsonb, form_answers),
                resolved_by = $5,
                resolved_at = now(),
                parked_at = NULL,
                parked_expires_at = NULL
            WHERE id = $1 AND status IN ('pending', 'parked')
            RETURNING *
            """,
            ask_id,
            clean_sel if clean_sel else None,
            ans_text,
            eff_form,
            resolved_by,
        )
        if row is None:
            return None
        result = _row_to_dict(row)
        await self._sync_signal_resolution(result)
        await self._notify_waiters(ask_id)
        if self._on_resolved is not None:
            await self._on_resolved(result)
        return result

    async def close_ask(
        self,
        ask_id: str,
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
                resolved_at = now(),
                parked_at = NULL,
                parked_expires_at = NULL
            WHERE id = $1 AND status IN ('pending', 'parked')
            RETURNING *
            """,
            ask_id,
            status,
            selected_options,
            resolved_by,
        )
        if row is None:
            return None
        result = _row_to_dict(row)
        await self._sync_signal_resolution(result)
        await self._notify_waiters(ask_id)
        if self._on_resolved is not None:
            await self._on_resolved(result)
        return result

    async def _handle_soft_timeout(self, ask_id: str) -> dict[str, Any]:
        current = await self.get_ask(ask_id)
        if current is None:
            raise KeyError(f"Unknown ask {ask_id}")
        if current["status"] != "pending":
            return current

        # Multi-select ask with existing selections finalizes as answered
        if current.get("allow_multiple") and current.get("selected_options"):
            closed = await self.close_ask(
                ask_id,
                status="answered",
                resolved_by=str(current.get("resolved_by") or "ttl:finalized"),
            )
            return closed or current

        if str(current.get("on_timeout") or "park") == "park":
            parked = await self.park_pending(request_id=ask_id)
            if parked:
                return parked[0]
            latest = await self.get_ask(ask_id)
            assert latest is not None
            return latest

        default_opt = current.get("default_option")
        sel = [str(default_opt)] if default_opt else None
        expired = await self.close_ask(
            ask_id,
            status="expired",
            selected_options=sel,
            resolved_by="reaper",
        )
        return expired or current

    async def wait_for_resolution(
        self,
        ask_id: str,
        *,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """Block until ask leaves 'pending' (via Postgres LISTEN) or hits soft timeout."""
        event = self._db.register_request_waiter("ask", ask_id)
        deadline = asyncio.get_running_loop().time() + max(0.1, float(timeout_seconds))
        try:
            while True:
                current = await self.get_ask(ask_id)
                if current is None:
                    raise KeyError(f"Unknown ask {ask_id}")
                if current["status"] != "pending":
                    return current
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    return await self._handle_soft_timeout(ask_id)
                event.clear()
                try:
                    await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
                except TimeoutError:
                    continue
        finally:
            self._db.unregister_request_waiter("ask", ask_id, event)

    async def reap_overdue(self) -> dict[str, list[dict[str, Any]]]:
        """Process overdue pending asks (auto-park / finalize / expire) and parked ceilings."""
        answered: list[dict[str, Any]] = []
        parked: list[dict[str, Any]] = []
        expired: list[dict[str, Any]] = []

        # 1. Multi-select pending asks with partial votes finalize as answered
        ans_rows = await self._db.pool.fetch(
            """
            UPDATE principal_asks
            SET status = 'answered',
                resolved_by = COALESCE(resolved_by, 'reaper:multi_select'),
                resolved_at = now()
            WHERE status = 'pending'
              AND expires_at IS NOT NULL
              AND expires_at <= now()
              AND allow_multiple = TRUE
              AND jsonb_array_length(selected_options) > 0
            RETURNING *
            """
        )
        for row in ans_rows:
            item = _row_to_dict(row)
            answered.append(item)
            await self._sync_signal_resolution(item)
            await self._notify_waiters(str(item["id"]))
            if self._on_resolved is not None:
                await self._on_resolved(item)

        # 2. Overdue pending asks with on_timeout='park' -> auto-park
        park_rows = await self._db.pool.fetch(
            """
            UPDATE principal_asks
            SET status = 'parked',
                ttl_remaining_seconds = GREATEST($1, COALESCE(ttl_remaining_seconds, $2)),
                parked_at = now(),
                parked_expires_at = CASE
                    WHEN max_parked_seconds IS NULL THEN NULL
                    ELSE now() + make_interval(secs => max_parked_seconds::double precision)
                END,
                expires_at = NULL,
                routing_target = 'parked',
                metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
            WHERE status = 'pending'
              AND expires_at IS NOT NULL
              AND expires_at <= now()
              AND on_timeout = 'park'
            RETURNING *
            """,
            float(DEFAULT_PARKED_FLOOR_SECONDS),
            float(self._cfg.routing.default_approval_ttl_seconds),
        )
        for row in park_rows:
            item = _row_to_dict(row)
            parked.append(item)
            await self._notify_waiters(str(item["id"]))

        # 3. Overdue pending asks with on_timeout='expire' -> expire
        exp_rows = await self._db.pool.fetch(
            """
            UPDATE principal_asks
            SET status = 'expired',
                selected_options = CASE
                    WHEN jsonb_array_length(selected_options) > 0 THEN selected_options
                    WHEN default_option IS NOT NULL THEN jsonb_build_array(default_option)
                    ELSE '[]'::jsonb
                END,
                resolved_by = COALESCE(resolved_by, 'reaper'),
                resolved_at = now()
            WHERE status = 'pending'
              AND expires_at IS NOT NULL
              AND expires_at <= now()
              AND on_timeout = 'expire'
            RETURNING *
            """
        )
        for row in exp_rows:
            item = _row_to_dict(row)
            expired.append(item)
            await self._sync_signal_resolution(item)
            await self._notify_waiters(str(item["id"]))
            if self._on_resolved is not None:
                await self._on_resolved(item)

        # 4. Parked ceiling expiry (only when max_parked_seconds / parked_expires_at is set)
        ceil_rows = await self._db.pool.fetch(
            """
            UPDATE principal_asks
            SET status = 'expired',
                resolved_by = 'reaper:parked_ceiling',
                resolved_at = now(),
                parked_at = NULL,
                parked_expires_at = NULL
            WHERE status = 'parked'
              AND parked_expires_at IS NOT NULL
              AND parked_expires_at <= now()
            RETURNING *
            """
        )
        for row in ceil_rows:
            item = _row_to_dict(row)
            expired.append(item)
            await self._sync_signal_resolution(item)
            await self._notify_waiters(str(item["id"]))
            if self._on_resolved is not None:
                await self._on_resolved(item)

        return {"answered": answered, "parked": parked, "expired": expired}

    async def _notify_waiters(self, ask_id: str) -> None:
        try:
            await self._db.notify_request_resolved("ask", ask_id)
        except Exception:
            log.debug("Failed to pg_notify for ask %s", ask_id, exc_info=True)
