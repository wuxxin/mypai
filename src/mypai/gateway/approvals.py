"""Atomic SQL approval state machine, LISTEN/NOTIFY waiters, async callbacks, and TTL reaper."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Any
from urllib.parse import quote

import httpx

from mypai.defaults import (
    DEFAULT_DAGU_BASE_URL,
    DEFAULT_PARKED_FLOOR_SECONDS,
    DEFAULT_RETRY_BACKOFFS,
)
from mypai.gateway.backends import WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.formatting import format_markdown_for_signal
from mypai.gateway.workflow import parse_dagu_callback_url
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "resolved_at", "parked_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


def source_badge_emoji(source: str) -> str:
    """Map an approval source tag to its compact Signal type emoji."""
    lower = source.strip().lower()
    if lower.startswith(("dagu", "workflow")):
        return "⚡"
    if lower.startswith("lifeos"):
        return "💎"
    if lower.startswith(("agy", "antigravity")):
        return "☁️"
    if lower.startswith(("omp", "claude-shim", "pulse")):
        return "🏠"
    return ""


def format_approval_badge(approval: dict[str, Any]) -> str:
    """Format an approval ID badge as ``AP-75⚡`` (keeping AP-75 unbroken)."""
    emoji = source_badge_emoji(str(approval.get("source") or ""))
    return f"{approval['id']}{emoji}"


def dagu_run_url(
    callback_url: str | None, dagu_base_url: str = DEFAULT_DAGU_BASE_URL
) -> str | None:
    """Build a clickable Dagu Web UI run URL when callback_url is a dagu:// target."""
    if not callback_url:
        return None
    parsed = parse_dagu_callback_url(callback_url)
    if parsed is None:
        return None
    dag_name, run_id, _step = parsed
    return (
        f"{dagu_base_url.rstrip('/')}/dag-runs/{quote(dag_name, safe='')}/{quote(run_id, safe='')}"
    )


def format_approval_message(
    approval: dict[str, Any],
    *,
    dagu_base_url: str = DEFAULT_DAGU_BASE_URL,
) -> str:
    """Format a compact, Signal-styled prompt for a pending approval."""
    is_high = approval["risk"] == "high"
    dot = "🔴" if is_high else "🟡"
    badge = format_approval_badge(approval)
    title_prefix = "High risk: " if is_high else ""
    header = f"{dot} **{badge}** {title_prefix}{approval['title']}"

    body = format_markdown_for_signal(str(approval["summary"]))
    meta_lines = [f"• **Source:** `{approval['source']}`"]
    run_url = dagu_run_url(approval.get("callback_url"), dagu_base_url)
    if run_url:
        meta_lines.append(f"• **Run:** {run_url}")

    num_hint = str(approval["id"]).removeprefix("AP-")
    if is_high:
        footer = f"*React 👍/👎, swipe-reply yes/no, or `/approve {num_hint}`*"
    else:
        footer = f"*React 👍/👎, swipe-reply, or `/approve {num_hint}`*"

    return "\n\n".join([header, body, "\n".join(meta_lines), footer])


def format_approval_outcome(
    approval: dict[str, Any],
    decision: str,
    *,
    dagu_base_url: str = DEFAULT_DAGU_BASE_URL,
) -> str:
    """Format a compact 1-line outcome notice (approved/denied/expired/cancelled)."""
    icon_map = {
        "approved": "🟢",
        "denied": "⛔",
        "expired": "⏱️",
        "cancelled": "⛔",
    }
    icon = icon_map.get(decision, "ℹ️")
    badge = format_approval_badge(approval)
    line = f"{icon} **{badge}** {decision} · {approval['title']}"
    run_url = dagu_run_url(approval.get("callback_url"), dagu_base_url)
    if run_url:
        return f"{line}\n{run_url}"
    return line


class ApprovalService:
    """Manages approval creation, atomic resolution, wait/async delivery, and TTL reaping."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase,
        channel: ChannelAdapter,
        *,
        http_client: httpx.AsyncClient | None = None,
        workflows: WorkflowTrigger | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._channel = channel
        self._workflows = workflows
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=15.0)
        self._reaper_task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._on_resolved: Any = None

    def set_on_resolved(self, callback: Any) -> None:
        """Register an optional async callback(approval_dict) invoked on resolution."""
        self._on_resolved = callback

    async def start(self) -> None:
        self._stop_event.clear()
        self._reaper_task = asyncio.create_task(self._reaper_loop(), name="approval-reaper")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._reaper_task is not None:
            self._reaper_task.cancel()
            try:
                await self._reaper_task
            except asyncio.CancelledError:
                pass
        for task in list(self._bg_tasks):
            task.cancel()
        if self._owns_client:
            await self._client.aclose()

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def create_approval(
        self,
        *,
        source: str,
        title: str,
        summary: str,
        risk: str = "normal",
        mode: str = "wait",
        ttl_seconds: int | None = None,
        callback_url: str | None = None,
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        deliver: bool = True,
        parked: bool = False,
        routing_target: str | None = None,
        delegated_to: str | None = None,
        delegation_verdict: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Insert an approval (pending or parked) and optionally notify the active channel."""
        if idempotency_key:
            existing = await self._db.pool.fetchrow(
                "SELECT * FROM principal_approvals WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is not None:
                return _row_to_dict(existing)

        ttl = ttl_seconds if ttl_seconds is not None else self._cfg.approval_default_ttl_seconds
        seq_val = await self._db.pool.fetchval("SELECT nextval('principal_approval_seq')")
        approval_id = f"AP-{int(seq_val):02d}"

        if parked:
            row = await self._db.pool.fetchrow(
                """
                INSERT INTO principal_approvals (
                    id, idempotency_key, channel, source, risk, title, summary,
                    action_hash, mode, callback_url, metadata, status,
                    ttl_remaining_seconds, parked_at, expires_at,
                    routing_target, delegated_to, delegation_verdict,
                    session_id, session_title
                )
                VALUES (
                    $1, $2, $3, $4, $5, $6, $7,
                    $8, $9, $10, $11, 'parked',
                    $12, now(), NULL,
                    $13, $14, $15,
                    $16, $17
                )
                RETURNING *
                """,
                approval_id,
                idempotency_key,
                "parked",
                source,
                risk,
                title,
                summary,
                action_hash,
                mode,
                callback_url,
                metadata or {},
                float(ttl),
                routing_target or "parked",
                delegated_to,
                delegation_verdict,
                session_id,
                session_title,
            )
            return _row_to_dict(row)

        row = await self._db.pool.fetchrow(
            """
            INSERT INTO principal_approvals (
                id, idempotency_key, channel, source, risk, title, summary,
                action_hash, mode, callback_url, metadata, expires_at,
                routing_target, delegated_to, delegation_verdict,
                session_id, session_title
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7,
                $8, $9, $10, $11, now() + make_interval(secs => $12),
                $13, $14, $15,
                $16, $17
            )
            RETURNING *
            """,
            approval_id,
            idempotency_key,
            self._channel.name,
            source,
            risk,
            title,
            summary,
            action_hash,
            mode,
            callback_url,
            metadata or {},
            float(ttl),
            routing_target or self._channel.name,
            delegated_to,
            delegation_verdict,
            session_id,
            session_title,
        )
        approval = _row_to_dict(row)

        if deliver:
            await self.deliver_to_channel(approval)

        return approval

    async def deliver_to_channel(self, approval: dict[str, Any]) -> None:
        """Push an approval prompt to the configured Signal/channel adapter and record sent_ts."""
        approval_id = str(approval["id"])
        try:
            send_res = await self._channel.send_message(
                format_approval_message(approval, dagu_base_url=self._cfg.dagu_base_url),
                idempotency_key=f"approval:{approval_id}",
                text_mode="styled",
            )
            if send_res.sent_ts is not None:
                await self._db.pool.execute(
                    "UPDATE principal_approvals SET sent_ts = $2 WHERE id = $1",
                    approval_id,
                    send_res.sent_ts,
                )
                approval["sent_ts"] = send_res.sent_ts
        except Exception:
            log.warning("Failed to push approval %s to channel", approval_id, exc_info=True)

    async def set_desktop_notification_id(self, approval_id: str, notification_id: int) -> None:
        await self._db.pool.execute(
            "UPDATE principal_approvals SET desktop_notification_id = $2 WHERE id = $1",
            approval_id,
            int(notification_id),
        )

    async def park_pending(
        self,
        *,
        reason: str = "manual",
        request_id: str | None = None,
        note: str | None = None,
    ) -> list[dict[str, Any]]:
        """Transition active pending approval(s) into 'parked' with paused remaining TTL."""
        note_val = note.strip() if isinstance(note, str) and note.strip() else f"parked:{reason}"
        if request_id:
            rows = await self._db.pool.fetch(
                """
                UPDATE principal_approvals
                SET status = 'parked',
                    ttl_remaining_seconds = GREATEST(
                        $3,
                        EXTRACT(EPOCH FROM (expires_at - now()))
                    ),
                    parked_at = now(),
                    expires_at = NULL,
                    routing_target = 'parked',
                    note = COALESCE($2, note),
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE id = $1 AND status = 'pending' AND expires_at > now()
                RETURNING *
                """,
                request_id,
                note_val,
                float(DEFAULT_PARKED_FLOOR_SECONDS),
            )
        else:
            rows = await self._db.pool.fetch(
                """
                UPDATE principal_approvals
                SET status = 'parked',
                    ttl_remaining_seconds = GREATEST(
                        $2,
                        EXTRACT(EPOCH FROM (expires_at - now()))
                    ),
                    parked_at = now(),
                    expires_at = NULL,
                    routing_target = 'parked',
                    note = COALESCE(note, $1),
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE status = 'pending' AND expires_at > now()
                RETURNING *
                """,
                note_val,
                float(DEFAULT_PARKED_FLOOR_SECONDS),
            )
        parked = [_row_to_dict(r) for r in rows]
        for item in parked:
            await self._db.notify_approval_resolved(str(item["id"]))
        return parked

    async def unpark_all(self, *, routing_target: str | None = None) -> list[dict[str, Any]]:
        """Resume all parked approvals with fresh expires_at derived from ttl_remaining_seconds."""
        default_ttl = float(self._cfg.approval_default_ttl_seconds)
        target = routing_target or self._channel.name
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_approvals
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

    async def list_open_approvals(self) -> list[dict[str, Any]]:
        """Return both active pending and parked approvals for /v1/overview and /approvals."""
        rows = await self._db.pool.fetch(
            """
            SELECT * FROM principal_approvals
            WHERE (status = 'pending' AND expires_at > now())
               OR status = 'parked'
            ORDER BY created_at ASC
            """
        )
        return [_row_to_dict(r) for r in rows]

    async def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            "SELECT * FROM principal_approvals WHERE id = $1",
            approval_id,
        )
        return _row_to_dict(row) if row is not None else None

    async def get_pending_by_sent_ts(self, sent_ts: int) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            """
            SELECT * FROM principal_approvals
            WHERE sent_ts = $1 AND status = 'pending' AND expires_at > now()
            """,
            sent_ts,
        )
        return _row_to_dict(row) if row is not None else None

    async def list_approvals(
        self, *, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        if status:
            rows = await self._db.pool.fetch(
                """
                SELECT * FROM principal_approvals
                WHERE status = $1
                ORDER BY created_at DESC
                LIMIT $2
                """,
                status,
                limit,
            )
        else:
            rows = await self._db.pool.fetch(
                "SELECT * FROM principal_approvals ORDER BY created_at DESC LIMIT $1",
                limit,
            )
        return [_row_to_dict(r) for r in rows]

    async def list_active_pending(self) -> list[dict[str, Any]]:
        rows = await self._db.pool.fetch(
            """
            SELECT * FROM principal_approvals
            WHERE status = 'pending' AND expires_at > now()
            ORDER BY created_at ASC
            """
        )
        return [_row_to_dict(r) for r in rows]

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically transition pending -> approved|denied|cancelled. Returns None if already resolved/expired."""
        if decision not in ("approved", "denied", "cancelled"):
            raise ValueError(f"Unsupported approval decision: {decision}")

        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_approvals
            SET status = $2,
                note = $3,
                resolved_by = $4,
                resolved_at = now()
            WHERE id = $1
              AND (
                  (status = 'pending' AND expires_at > now())
                  OR status = 'parked'
              )
            RETURNING *
            """,
            approval_id,
            decision,
            note,
            resolved_by,
        )
        if row is None:
            return None

        resolved = _row_to_dict(row)
        await self._db.notify_approval_resolved(approval_id)

        if self._on_resolved is not None:
            self._spawn_bg(self._on_resolved(resolved))

        if resolved.get("mode") == "async" and resolved.get("callback_url"):
            self._spawn_bg(self._deliver_callback(resolved))

        return resolved

    async def wait_for_resolution(
        self,
        approval_id: str,
        *,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        """Block until approval leaves 'pending' (via Postgres LISTEN) or expires fail-closed."""
        event = self._db.register_approval_waiter(approval_id)
        try:
            deadline = asyncio.get_running_loop().time() + max(0.1, timeout_seconds)
            while True:
                current = await self.get_approval(approval_id)
                if current is None:
                    raise KeyError(f"Approval {approval_id} not found")
                if current["status"] != "pending":
                    return current

                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    # Force expire on timeout (fail-closed)
                    expired = await self._expire_single(approval_id)
                    return expired or current

                event.clear()
                try:
                    await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
                except TimeoutError:
                    continue
        finally:
            self._db.unregister_approval_waiter(approval_id, event)

    async def _expire_single(self, approval_id: str) -> dict[str, Any] | None:
        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_approvals
            SET status = 'expired',
                resolved_by = 'reaper',
                resolved_at = now()
            WHERE id = $1 AND status = 'pending'
            RETURNING *
            """,
            approval_id,
        )
        if row is None:
            return await self.get_approval(approval_id)
        resolved = _row_to_dict(row)
        await self._db.notify_approval_resolved(approval_id)
        if resolved.get("mode") == "async" and resolved.get("callback_url"):
            self._spawn_bg(self._deliver_callback(resolved))
        return resolved

    async def reap_expired(self) -> list[dict[str, Any]]:
        """Expire all overdue pending approvals, wake waiters, and notify principal."""
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_approvals
            SET status = 'expired',
                resolved_by = 'reaper',
                resolved_at = now()
            WHERE status = 'pending' AND expires_at <= now()
            RETURNING *
            """
        )
        expired = [_row_to_dict(r) for r in rows]
        for item in expired:
            await self._db.notify_approval_resolved(item["id"])
            if item.get("mode") == "async" and item.get("callback_url"):
                self._spawn_bg(self._deliver_callback(item))
            try:
                await self._channel.send_message(
                    format_approval_outcome(item, "expired", dagu_base_url=self._cfg.dagu_base_url),
                    idempotency_key=f"expired:{item['id']}",
                    text_mode="styled",
                )
            except Exception:
                log.warning("Failed to send expiry notice for %s", item["id"], exc_info=True)
        return expired

    async def _reaper_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.reap_expired()
            except Exception:
                log.warning("Approval reaper tick failed", exc_info=True)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self._cfg.approval_reaper_interval_seconds,
                )
            except TimeoutError:
                continue

    async def _deliver_callback(self, approval: dict[str, Any]) -> None:
        url = approval.get("callback_url")
        if not url:
            return
        payload = {
            "id": approval["id"],
            "status": approval["status"],
            "note": approval.get("note"),
            "resolved_by": approval.get("resolved_by"),
            "resolved_at": approval.get("resolved_at"),
            "action_hash": approval.get("action_hash"),
            "metadata": approval.get("metadata", {}),
        }
        dagu_target = parse_dagu_callback_url(url)
        delivered = False
        for attempt, delay in enumerate((0.0, *DEFAULT_RETRY_BACKOFFS)):
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                if dagu_target is not None:
                    if self._workflows is None:
                        raise RuntimeError(
                            "Dagu workflow backend not configured for dagu:// callback"
                        )
                    dag_name, dag_run_id, step_name = dagu_target
                    await self._workflows.resolve_step(
                        dag_name,
                        dag_run_id,
                        step_name,
                        decision=str(approval["status"]),
                        note=approval.get("note"),
                    )
                else:
                    resp = await self._client.post(url, json=payload)
                    resp.raise_for_status()
                delivered = True
                break
            except Exception as exc:
                log.warning(
                    "Approval callback %s attempt %d failed: %s",
                    approval["id"],
                    attempt + 1,
                    exc,
                )
        status = "delivered" if delivered else "failed"
        try:
            await self._db.pool.execute(
                "UPDATE principal_approvals SET callback_status = $2 WHERE id = $1",
                approval["id"],
                status,
            )
        except Exception:
            log.debug("Failed to record callback_status for %s", approval["id"], exc_info=True)
