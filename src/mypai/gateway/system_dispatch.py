"""Atomic system_ops preflight and approval-gated dispatch to mypai-desktop-bridge."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal

from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.desktop_client import DesktopBridgeClient

log = logging.getLogger(__name__)


async def request_system_op(
    *,
    desktop: DesktopBridgeClient,
    config: GatewayConfig,
    route_approval_fn: Callable[..., Awaitable[dict[str, Any]]],
    action: Literal["restart", "upgrade"],
    target: str | None = None,
    source: str = "signal:/system",
    caller_type: str | None = None,
    llm: str | None = None,
) -> tuple[int, dict[str, Any]]:
    """Run host preflight on mypai-desktop-bridge and create a mandatory HIGH-RISK approval."""
    status_code, preflight = await desktop.system_preflight(action, target)
    if status_code >= 400 or not preflight.get("ok"):
        return status_code if status_code >= 400 else 400, {
            "ok": False,
            "error": str(preflight.get("error") or "Host preflight failed"),
            "preflight": preflight,
        }

    norm_target = str(preflight.get("target") or target or "mypai")
    summary = str(preflight.get("summary") or f"System {action}: {norm_target}")
    if not preflight.get("valid", True):
        summary = f"⚠️ PREFLIGHT VALIDATION FAILED\n{summary}"

    meta: dict[str, Any] = {
        "system_op": {
            "action": action,
            "target": norm_target,
            "preflight": preflight,
            "preflight_digest": preflight.get("preflight_digest"),
        }
    }
    if caller_type:
        meta["caller_type"] = caller_type
    if llm:
        meta["llm"] = llm

    approval = await route_approval_fn(
        source=source,
        title=f"System {action}: {norm_target}",
        summary=summary,
        risk="high",
        mode="async",
        ttl_seconds=config.routing.default_approval_ttl_seconds,
        on_timeout="expire",
        metadata=meta,
    )
    return 202, {
        "ok": True,
        "action": action,
        "target": norm_target,
        "approval": approval,
        "preflight": preflight,
    }


async def dispatch_system_op_if_present(
    *,
    desktop: DesktopBridgeClient,
    channel: ChannelAdapter,
    log_event_fn: Callable[..., Awaitable[None]],
    dispatched_ids: set[str],
    approval: dict[str, Any],
) -> None:
    """Idempotently execute an approved system_op via mypai-desktop-bridge."""
    raw_meta = approval.get("metadata")
    meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
    sys_op = meta.get("system_op")
    if not isinstance(sys_op, dict):
        return

    action = str(sys_op.get("action") or "").strip().lower()
    target = str(sys_op.get("target") or "").strip()
    ap_id = str(approval.get("id") or "")
    if ap_id and ap_id in dispatched_ids:
        return
    if ap_id:
        dispatched_ids.add(ap_id)
        if len(dispatched_ids) > 500:
            dispatched_ids.clear()

    if action == "restart":
        rc, res = await desktop.system_restart(target, approval_id=ap_id)
    elif action == "upgrade":
        expected_digest = str(sys_op.get("preflight_digest") or "").strip() or None
        rc, res = await desktop.system_upgrade(
            target,
            approval_id=ap_id,
            expected_digest=expected_digest,
        )
    else:
        log.warning("Ignoring unknown system_op action %r on approval %s", action, ap_id)
        return

    await log_event_fn(
        "system_op_dispatched" if rc < 400 else "system_op_failed",
        source=str(approval.get("source") or "system-ops"),
        channel="desktop-bridge",
        summary=f"[system:{action}:{target}] approval={ap_id} http={rc}",
        payload={"action": action, "target": target, "approval_id": ap_id, "result": res},
    )
    if rc >= 400:
        err = res.get("error") or f"HTTP {rc}"
        await channel.send_message(
            f"❌ **System {action} failed to dispatch** · `{target}` ({err})",
            text_mode="styled",
        )
