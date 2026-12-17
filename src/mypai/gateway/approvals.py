"""Atomic SQL approval state machine, AP-<uuidv7> IDs, LISTEN/NOTIFY waiters & callbacks."""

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
from mypai.gateway.ids import new_approval_id, short_handle, short_suffix
from mypai.gateway.schemas import OnTimeoutPolicy, TargetChannel
from mypai.gateway.workflow import parse_dagu_callback_url
from mypai.rpc.process import iso_utc

log = logging.getLogger(__name__)


def _row_to_dict(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key in ("created_at", "expires_at", "resolved_at", "parked_at", "parked_expires_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


def source_badge_emoji(source: str) -> str:
    """Map an approval source tag to its compact messenger type emoji."""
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
    """Format an approval ID badge as ``AP-3b7e⚡`` (trailing 4 hex chars)."""
    emoji = source_badge_emoji(str(approval.get("source") or ""))
    return f"{short_handle(str(approval['id']))}{emoji}"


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
    """Format a compact, messenger-styled prompt for a pending approval."""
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

    hint = short_suffix(str(approval["id"]))
    if is_high:
        footer = f"*React 👍/👎, swipe-reply yes/no, or `/approve {hint}`*"
    else:
        footer = f"*React 👍/👎, swipe-reply, or `/approve {hint}`*"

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


def _format_resolved_via(resolved_by: str | None) -> str:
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


def format_approval_edit_text(
    approval: dict[str, Any],
    *,
    dagu_base_url: str = DEFAULT_DAGU_BASE_URL,
) -> str:
    """Format in-place Signal edit text when an approval resolves via UI/Desktop/controller/expiry."""
    status = str(approval.get("status") or "").strip().lower()
    via = _format_resolved_via(approval.get("resolved_by"))
    via_suffix = f" {via}" if via else ""
    badge = format_approval_badge(approval)

    if status == "approved":
        banner = f"✅ Approved{via_suffix}"
    elif status == "denied":
        banner = f"❌ Denied{via_suffix}"
    elif status == "cancelled":
        banner = f"❌ Cancelled{via_suffix}"
    elif status == "expired":
        banner = "⏱ Expired"
    else:
        banner = f"ℹ️ {status}{via_suffix}"

    lines = [f"{banner} · **{badge}** {approval['title']}"]
    note = str(approval.get("note") or "").strip()
    if note:
        lines.append(f"• **Note:** {note}")
    run_url = dagu_run_url(approval.get("callback_url"), dagu_base_url)
    if run_url:
        lines.append(run_url)
    return "\n".join(lines)


def resolve_approval_timeout_policy(
    *,
    risk: str,
    on_timeout: OnTimeoutPolicy | None,
    max_parked_seconds: int | None,
    is_system_op: bool,
    config: GatewayConfig,
) -> tuple[OnTimeoutPolicy, int | None]:
    """Compute canonical (on_timeout, max_parked_seconds) honoring spec §3B."""
    if is_system_op:
        if on_timeout == "park":
            raise ValueError("system_ops approvals forbid on_timeout='park' (must expire)")
        return "expire", None

    if risk == "high":
        eff_policy: OnTimeoutPolicy = on_timeout if on_timeout is not None else "expire"
        if eff_policy == "park":
            eff_max = (
                max_parked_seconds
                if max_parked_seconds is not None
                else config.routing.default_high_risk_max_parked_seconds
            )
            return "park", eff_max
        return "expire", None

    eff_policy = on_timeout if on_timeout is not None else "park"
    if eff_policy == "park":
        eff_max = (
            max_parked_seconds
            if max_parked_seconds is not None
            else config.routing.default_approval_max_parked_seconds
        )
        return "park", eff_max
    return "expire", None


class ApprovalService:
    """Manages approval creation, atomic resolution, wait/async delivery, and lifecycle sweeps."""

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
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._on_resolved: Any = None

    def set_on_resolved(self, callback: Any) -> None:
        """Register an optional async callback(approval_dict) invoked on resolution or expiry."""
        self._on_resolved = callback

    async def stop(self) -> None:
        for task in list(self._bg_tasks):
            if not task.done():
                task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*list(self._bg_tasks), return_exceptions=True)
        self._bg_tasks.clear()
        if self._owns_client:
            await self._client.aclose()

    def _spawn_bg(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def _save_ref(self, channel: str, external_id: str, approval_id: str) -> None:
        if hasattr(self._db, "save_message_ref"):
            try:
                await self._db.save_message_ref(
                    channel=channel,
                    external_id=str(external_id),
                    target_kind="approval",
                    target_id=approval_id,
                    is_primary=True,
                )
            except Exception:
                log.debug("Could not save message ref for approval %s", approval_id, exc_info=True)

    async def create_approval(
        self,
        *,
        source: str,
        title: str,
        summary: str,
        risk: str = "normal",
        mode: str = "wait",
        ttl_seconds: int | None = None,
        target_channel: TargetChannel = "auto",
        routing_reason: str | None = None,
        on_timeout: OnTimeoutPolicy | None = None,
        max_parked_seconds: int | None = None,
        callback_url: str | None = None,
        action_hash: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
        ui_surface: dict[str, Any] | None = None,
        deliver: bool = True,
        parked: bool = False,
        routing_target: str | None = None,
        delegated_to: str | None = None,
        delegation_verdict: dict[str, Any] | None = None,
        session_id: str | None = None,
        session_title: str | None = None,
    ) -> dict[str, Any]:
        """Insert an approval (pending or parked) and optionally deliver to messenger."""
        if idempotency_key:
            existing = await self._db.pool.fetchrow(
                "SELECT * FROM principal_approvals WHERE idempotency_key = $1",
                idempotency_key,
            )
            if existing is not None:
                return _row_to_dict(existing)

        meta = dict(metadata or {})
        is_system_op = isinstance(meta.get("system_op"), dict)
        eff_on_timeout, eff_max_parked = resolve_approval_timeout_policy(
            risk=risk,
            on_timeout=on_timeout,
            max_parked_seconds=max_parked_seconds,
            is_system_op=is_system_op,
            config=self._cfg,
        )
        if parked and is_system_op:
            raise ValueError("system_ops approvals cannot be created in parked state")

        ttl = (
            ttl_seconds
            if ttl_seconds is not None
            else self._cfg.routing.default_approval_ttl_seconds
        )
        approval_id = new_approval_id()

        if parked:
            meta["was_parked"] = True
            parked_cap = (
                eff_max_parked
                if eff_max_parked is not None
                else (
                    self._cfg.routing.default_high_risk_max_parked_seconds
                    if risk == "high"
                    else self._cfg.routing.default_approval_max_parked_seconds
                )
            )
            row = await self._db.pool.fetchrow(
                """
                INSERT INTO principal_approvals (
                    id, idempotency_key, channel, source, risk, title, summary,
                    action_hash, mode, callback_url, metadata, ui_surface, status,
                    ttl_remaining_seconds, parked_at, parked_expires_at, expires_at,
                    target_channel, routing_target, routing_reason,
                    on_timeout, max_parked_seconds,
                    delegated_to, delegation_verdict,
                    session_id, session_title
                )
                VALUES (
                    $1, $2, 'parked', $3, $4, $5, $6,
                    $7, $8, $9, $10::jsonb, $11::jsonb, 'parked',
                    $12, now(),
                    CASE WHEN $16::int IS NULL THEN NULL
                         ELSE now() + make_interval(secs => $16::double precision) END,
                    NULL,
                    $13, $14, $15,
                    $17, $16,
                    $18, $19::jsonb,
                    $20, $21
                )
                RETURNING *
                """,
                approval_id,
                idempotency_key,
                source,
                risk,
                title,
                summary,
                action_hash,
                mode,
                callback_url,
                meta,
                ui_surface,
                float(ttl),
                target_channel,
                routing_target or "parked",
                routing_reason,
                parked_cap,
                eff_on_timeout,
                delegated_to,
                delegation_verdict,
                session_id,
                session_title,
            )
            assert row is not None
            return _row_to_dict(row)

        eff_channel = "messenger" if deliver else (routing_target or "messenger")
        row = await self._db.pool.fetchrow(
            """
            INSERT INTO principal_approvals (
                id, idempotency_key, channel, source, risk, title, summary,
                action_hash, mode, callback_url, metadata, ui_surface, expires_at,
                target_channel, routing_target, routing_reason,
                on_timeout, max_parked_seconds,
                delegated_to, delegation_verdict,
                session_id, session_title
            )
            VALUES (
                $1, $2, $3, $4, $5, $6, $7,
                $8, $9, $10, $11::jsonb, $12::jsonb, now() + make_interval(secs => $13),
                $14, $15, $16,
                $17, $18,
                $19, $20::jsonb,
                $21, $22
            )
            RETURNING *
            """,
            approval_id,
            idempotency_key,
            eff_channel,
            source,
            risk,
            title,
            summary,
            action_hash,
            mode,
            callback_url,
            meta,
            ui_surface,
            float(ttl),
            target_channel,
            routing_target or eff_channel,
            routing_reason,
            eff_on_timeout,
            eff_max_parked,
            delegated_to,
            delegation_verdict,
            session_id,
            session_title,
        )
        assert row is not None
        approval = _row_to_dict(row)

        if deliver:
            await self.deliver_to_channel(approval)

        return approval

    async def deliver_to_channel(self, approval: dict[str, Any]) -> None:
        """Push an approval prompt to the configured messenger adapter and record sent_ts + ref."""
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
                await self._save_ref("messenger", str(send_res.sent_ts), approval_id)
        except Exception:
            log.warning("Failed to push approval %s to channel", approval_id, exc_info=True)

    async def set_desktop_notification_id(self, approval_id: str, notification_id: int) -> None:
        await self._db.pool.execute(
            "UPDATE principal_approvals SET desktop_notification_id = $2 WHERE id = $1",
            approval_id,
            int(notification_id),
        )
        await self._save_ref("desktop", str(int(notification_id)), approval_id)

    async def park_pending(
        self,
        *,
        reason: str = "manual",
        request_id: str | None = None,
        note: str | None = None,
    ) -> list[dict[str, Any]]:
        """Transition active pending non-system_op approval(s) into 'parked' with ceiling."""
        note_val = note.strip() if isinstance(note, str) and note.strip() else f"parked:{reason}"
        default_normal_cap = self._cfg.routing.default_approval_max_parked_seconds
        default_high_cap = self._cfg.routing.default_high_risk_max_parked_seconds
        if request_id:
            rows = await self._db.pool.fetch(
                """
                UPDATE principal_approvals
                SET status = 'parked',
                    ttl_remaining_seconds = GREATEST(
                        $3,
                        COALESCE(EXTRACT(EPOCH FROM (expires_at - now())), $3)
                    ),
                    parked_at = now(),
                    parked_expires_at = now() + make_interval(
                        secs => COALESCE(
                            max_parked_seconds,
                            CASE WHEN risk = 'high' THEN $4::int ELSE $5::int END
                        )::double precision
                    ),
                    expires_at = NULL,
                    routing_target = 'parked',
                    note = COALESCE($2, note),
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE id = $1
                  AND status = 'pending'
                  AND NOT (COALESCE(metadata, '{}'::jsonb) ? 'system_op')
                RETURNING *
                """,
                request_id,
                note_val,
                float(DEFAULT_PARKED_FLOOR_SECONDS),
                default_high_cap,
                default_normal_cap,
            )
        else:
            rows = await self._db.pool.fetch(
                """
                UPDATE principal_approvals
                SET status = 'parked',
                    ttl_remaining_seconds = GREATEST(
                        $2,
                        COALESCE(EXTRACT(EPOCH FROM (expires_at - now())), $2)
                    ),
                    parked_at = now(),
                    parked_expires_at = now() + make_interval(
                        secs => COALESCE(
                            max_parked_seconds,
                            CASE WHEN risk = 'high' THEN $3::int ELSE $4::int END
                        )::double precision
                    ),
                    expires_at = NULL,
                    routing_target = 'parked',
                    note = COALESCE(note, $1),
                    metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
                WHERE status = 'pending'
                  AND expires_at > now()
                  AND NOT (COALESCE(metadata, '{}'::jsonb) ? 'system_op')
                RETURNING *
                """,
                note_val,
                float(DEFAULT_PARKED_FLOOR_SECONDS),
                default_high_cap,
                default_normal_cap,
            )
        parked = [_row_to_dict(r) for r in rows]
        for item in parked:
            await self._db.notify_request_resolved("approval", str(item["id"]))
        return parked

    async def unpark_all(self, *, routing_target: str | None = None) -> list[dict[str, Any]]:
        """Resume all parked approvals with fresh expires_at derived from ttl_remaining_seconds."""
        default_ttl = float(self._cfg.routing.default_approval_ttl_seconds)
        target = routing_target or "messenger"
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_approvals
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
        if row is not None:
            return _row_to_dict(row)
        if hasattr(self._db, "lookup_message_ref"):
            ref = await self._db.lookup_message_ref("messenger", str(sent_ts))
            if ref is not None and ref.get("target_kind") == "approval":
                item = await self.get_approval(str(ref["target_id"]))
                if item is not None and item.get("status") == "pending":
                    return item
        return None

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

    async def _lookup_messenger_sent_ts(self, approval: dict[str, Any]) -> int | None:
        raw_ts = approval.get("sent_ts")
        if raw_ts is not None:
            return int(raw_ts)
        if hasattr(self._db, "list_message_refs"):
            approval_id = str(approval.get("id") or "")
            if approval_id:
                for chan in ("messenger", "signal"):
                    refs = await self._db.list_message_refs("approval", approval_id, channel=chan)
                    if refs:
                        ext = str(refs[0].get("external_id") or "")
                        if ext.isdigit():
                            return int(ext)
        return None

    async def _sync_signal_resolution(
        self,
        approval: dict[str, Any],
        *,
        idempotency_key: str | None = None,
    ) -> bool:
        """Edit the original Signal approval message in place when resolved outside Signal or expired."""
        resolved_by = str(approval.get("resolved_by") or "")
        if resolved_by.startswith(("messenger:", "signal:")):
            return False
        sent_ts = await self._lookup_messenger_sent_ts(approval)
        if sent_ts is None:
            return False
        edited_text = format_approval_edit_text(
            approval,
            dagu_base_url=self._cfg.dagu_base_url,
        )
        try:
            await self._channel.send_message(
                edited_text,
                edit_timestamp=sent_ts,
                idempotency_key=idempotency_key,
                text_mode="styled",
            )
            return True
        except Exception:
            log.warning(
                "Failed to edit Signal approval %s (ts=%s) in place",
                approval.get("id"),
                sent_ts,
                exc_info=True,
            )
            return False

    async def resolve_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        """Atomically transition pending/parked -> approved|denied|cancelled."""
        if decision not in ("approved", "denied", "cancelled"):
            raise ValueError(f"Unsupported approval decision: {decision}")

        row = await self._db.pool.fetchrow(
            """
            UPDATE principal_approvals
            SET status = $2,
                note = $3,
                resolved_by = $4,
                resolved_at = now(),
                parked_at = NULL,
                parked_expires_at = NULL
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
        await self._db.notify_request_resolved("approval", approval_id)
        await self._sync_signal_resolution(resolved)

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
        """Block until approval leaves 'pending' (via Postgres LISTEN) or hits soft timeout."""
        event = self._db.register_request_waiter("approval", approval_id)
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
                    raw_meta = current.get("metadata")
                    is_sys = isinstance(raw_meta, dict) and isinstance(
                        raw_meta.get("system_op"), dict
                    )
                    if str(current.get("on_timeout") or "expire") == "park" and not is_sys:
                        parked = await self.park_pending(
                            reason="soft_timeout", request_id=approval_id
                        )
                        if parked:
                            return parked[0]
                    expired = await self._expire_single(approval_id)
                    return expired or current

                event.clear()
                try:
                    await asyncio.wait_for(event.wait(), timeout=min(remaining, 1.0))
                except TimeoutError:
                    continue
        finally:
            self._db.unregister_request_waiter("approval", approval_id, event)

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
        await self._db.notify_request_resolved("approval", approval_id)
        await self._sync_signal_resolution(resolved, idempotency_key=f"expired:{approval_id}")
        if self._on_resolved is not None:
            self._spawn_bg(self._on_resolved(resolved))
        if resolved.get("mode") == "async" and resolved.get("callback_url"):
            self._spawn_bg(self._deliver_callback(resolved))
        return resolved

    async def _finalize_expired_items(self, items: list[dict[str, Any]]) -> None:
        for item in items:
            await self._db.notify_request_resolved("approval", str(item["id"]))
            if self._on_resolved is not None:
                self._spawn_bg(self._on_resolved(item))
            if item.get("callback_url"):
                self._spawn_bg(self._deliver_callback(item))
            edited = await self._sync_signal_resolution(
                item, idempotency_key=f"expired:{item['id']}"
            )
            if not edited and str(item.get("routing_target") or "") in ("messenger", "cc_both"):
                try:
                    await self._channel.send_message(
                        format_approval_outcome(
                            item, "expired", dagu_base_url=self._cfg.dagu_base_url
                        ),
                        idempotency_key=f"expired:{item['id']}",
                        text_mode="styled",
                    )
                except Exception:
                    log.warning("Failed to send expiry notice for %s", item["id"], exc_info=True)

    async def reap_overdue(self) -> dict[str, list[dict[str, Any]]]:
        """Auto-park overdue park-policy approvals and expire overdue expire-policy & parked-ceiling approvals."""
        default_ttl = float(self._cfg.routing.default_approval_ttl_seconds)
        default_normal_cap = self._cfg.routing.default_approval_max_parked_seconds
        default_high_cap = self._cfg.routing.default_high_risk_max_parked_seconds

        # 1. Soft-wait expiry -> auto-park (for on_timeout='park' and non-system_op)
        parked_rows = await self._db.pool.fetch(
            """
            UPDATE principal_approvals
            SET status = 'parked',
                ttl_remaining_seconds = GREATEST($1, COALESCE(ttl_remaining_seconds, $2)),
                parked_at = now(),
                parked_expires_at = now() + make_interval(
                    secs => COALESCE(
                        max_parked_seconds,
                        CASE WHEN risk = 'high' THEN $3::int ELSE $4::int END
                    )::double precision
                ),
                expires_at = NULL,
                routing_target = 'parked',
                note = COALESCE(note, 'parked:soft_timeout'),
                metadata = COALESCE(metadata, '{}'::jsonb) || '{"was_parked": true}'::jsonb
            WHERE status = 'pending'
              AND expires_at IS NOT NULL
              AND expires_at <= now()
              AND on_timeout = 'park'
              AND NOT (COALESCE(metadata, '{}'::jsonb) ? 'system_op')
            RETURNING *
            """,
            float(DEFAULT_PARKED_FLOOR_SECONDS),
            default_ttl,
            default_high_cap,
            default_normal_cap,
        )
        parked = [_row_to_dict(r) for r in parked_rows]
        for item in parked:
            await self._db.notify_request_resolved("approval", str(item["id"]))

        # 2. Soft-wait expiry -> expire (on_timeout='expire' or system_op)
        expired_pending_rows = await self._db.pool.fetch(
            """
            UPDATE principal_approvals
            SET status = 'expired',
                resolved_by = 'reaper',
                resolved_at = now()
            WHERE status = 'pending'
              AND expires_at IS NOT NULL
              AND expires_at <= now()
              AND (on_timeout = 'expire' OR (COALESCE(metadata, '{}'::jsonb) ? 'system_op'))
            RETURNING *
            """
        )
        expired_pending = [_row_to_dict(r) for r in expired_pending_rows]

        # 3. Parked ceiling expiry -> fail-closed expire
        expired_parked_rows = await self._db.pool.fetch(
            """
            UPDATE principal_approvals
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
        expired_parked = [_row_to_dict(r) for r in expired_parked_rows]

        all_expired = expired_pending + expired_parked
        await self._finalize_expired_items(all_expired)
        return {"parked": parked, "expired": all_expired}

    async def reap_expired(self) -> list[dict[str, Any]]:
        """Run one lifecycle sweep and return newly expired approvals."""
        res = await self.reap_overdue()
        return res["expired"]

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
