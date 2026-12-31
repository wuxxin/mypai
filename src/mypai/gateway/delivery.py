"""Unified delivery fallback, callback retry, desktop-close, SSE publish & resolved-via helpers."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import httpx

from mypai.defaults import DEFAULT_RETRY_BACKOFFS
from mypai.gateway.backends import WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter, OutboundResult
from mypai.gateway.channels.signal import SIGNAL_EDIT_MAX_CHARS, chunk_message
from mypai.gateway.config import GatewayConfig
from mypai.gateway.desktop_client import DesktopBridgeClient
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.workflow import parse_dagu_callback_url

if TYPE_CHECKING:
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)


def format_resolved_via(resolved_by: str | None) -> str:
    """Format a compact ``via <surface>`` attribution suffix for edited Signal cards."""
    raw = str(resolved_by or "").strip()
    if not raw:
        return ""
    lower = raw.lower()
    if lower in ("ui", "webui") or lower.startswith(("ui:", "webui:")):
        return "via UI"
    if lower in ("gnome-webview", "dropdown") or lower.startswith("gnome-webview:"):
        return "via Dropdown"
    if lower == "desktop" or lower.startswith("desktop:"):
        return "via Desktop"
    if lower in ("signal", "messenger") or lower.startswith(("signal:", "messenger:")):
        return "via Signal"
    if lower.startswith(("controller:", "decision:")):
        judge_name = raw.split(":", 1)[1].strip() or "judge"
        return f"via {judge_name}"
    if lower == "dagu" or lower.startswith("dagu:"):
        return "via Dagu"
    if lower == "terminal" or lower.startswith("terminal:"):
        return "via Terminal"
    if lower == "api" or lower.startswith("api:"):
        return "via API"
    return ""


def surface_from_resolved_by(resolved_by: str | None) -> str:
    """Map a ``resolved_by`` or ``read_channel`` string to canonical ``webui|gnome-webview|signal``."""
    lower = str(resolved_by or "").strip().lower()
    if lower in ("signal", "messenger") or lower.startswith(("signal:", "messenger:")):
        return "signal"
    if lower in ("gnome-webview", "dropdown", "quake") or lower.startswith("gnome-webview:"):
        return "gnome-webview"
    return "webui"


def should_fallback_to_messenger(
    presence: PrincipalPresenceState,
    config: GatewayConfig,
    *,
    is_urgent: bool,
) -> bool:
    """Return True if messenger fallback is permitted when desktop delivery fails or is dismissed."""
    return (not presence.is_messenger_silent()) or (
        is_urgent and config.presence.high_risk_bypass_silent_hours
    )


async def deliver_with_desktop_fallback(
    *,
    routing_target: str,
    presence: PrincipalPresenceState,
    config: GatewayConfig,
    is_urgent: bool,
    send_desktop: Callable[[], Awaitable[bool]],
    send_messenger: Callable[[], Awaitable[bool]],
) -> tuple[str, bool, bool]:
    """Unified desktop -> quiet-check -> messenger-fallback -> attention_queue delivery flow.

    Returns ``(final_routing_target, desktop_ok, messenger_ok)``.
    """
    desktop_ok = False
    messenger_ok = False
    eff_target = routing_target

    if eff_target in ("desktop", "cc_both"):
        try:
            desktop_ok = bool(await send_desktop())
        except Exception:
            log.warning("Desktop delivery failed during unified dispatch", exc_info=True)
            desktop_ok = False

        if eff_target == "desktop" and not desktop_ok:
            if should_fallback_to_messenger(presence, config, is_urgent=is_urgent):
                eff_target = "messenger"
            else:
                return "attention_queue", False, False

    if eff_target in ("messenger", "cc_both"):
        try:
            messenger_ok = bool(await send_messenger())
        except Exception:
            log.warning("Messenger delivery failed during unified dispatch", exc_info=True)
            messenger_ok = False

    return eff_target, desktop_ok, messenger_ok


async def deliver_callback_with_retry(
    *,
    url: str,
    payload: dict[str, Any],
    http_client: httpx.AsyncClient,
    workflows: WorkflowTrigger | None = None,
    dagu_decision: str = "approved",
    dagu_note: str | None = None,
    log_label: str = "callback",
    backoffs: tuple[float, ...] = DEFAULT_RETRY_BACKOFFS,
) -> tuple[bool, str | None]:
    """Deliver a ``dagu://`` or loopback HTTP POST callback with exponential backoff retries.

    Returns ``(delivered, last_error)``.
    """
    dagu_target = parse_dagu_callback_url(url)
    last_err: str | None = None
    for attempt, delay in enumerate((0.0, *backoffs)):
        if delay > 0:
            await asyncio.sleep(delay)
        try:
            if dagu_target is not None:
                if str(payload.get("resolved_by") or "").startswith("dagu:"):
                    log.debug(
                        "%s skipped dagu:// echo for external Dagu resolution (%s)",
                        log_label,
                        payload.get("resolved_by"),
                    )
                    return True, None
                if workflows is None:
                    raise RuntimeError("Dagu workflow backend not configured for dagu:// callback")
                dag_name, dag_run_id, step_name = dagu_target
                raw_meta = payload.get("metadata")
                meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
                step_kind = str(meta.get("dagu_step_kind") or "").strip().lower()
                complete_fn = getattr(workflows, "complete_human_task", None)
                push_back_fn = getattr(workflows, "push_back_human_task", None)
                stop_fn = getattr(workflows, "stop_dag_run", None)
                if step_kind == "human_task" and callable(complete_fn):
                    if dagu_decision == "approved":
                        inputs: dict[str, Any] = {"approved": True}
                        if dagu_note:
                            inputs["note"] = dagu_note
                        resp = await complete_fn(
                            dag_name,
                            dag_run_id,
                            step_name,
                            inputs=inputs,
                        )
                        if resp.status_code not in (400, 409):
                            resp.raise_for_status()
                    elif dagu_decision == "denied" and dagu_note and callable(push_back_fn):
                        raw_iter = meta.get("dagu_iteration")
                        expected_iter = int(raw_iter) if isinstance(raw_iter, int) else None
                        resp = await push_back_fn(
                            dag_name,
                            dag_run_id,
                            step_name,
                            inputs={"feedback": dagu_note},
                            expected_iteration=expected_iter,
                        )
                        if resp.status_code == 400 and callable(stop_fn):
                            await stop_fn(dag_name, dag_run_id)
                        elif resp.status_code not in (400, 409):
                            resp.raise_for_status()
                    elif callable(stop_fn):
                        await stop_fn(dag_name, dag_run_id)
                else:
                    await workflows.resolve_step(
                        dag_name,
                        dag_run_id,
                        step_name,
                        decision=dagu_decision,
                        note=dagu_note,
                    )
            else:
                resp = await http_client.post(url, json=payload)
                resp.raise_for_status()
            return True, None
        except Exception as exc:
            last_err = str(exc)
            log.warning("%s attempt %d failed: %s", log_label, attempt + 1, exc)
    return False, last_err


async def close_desktop_for_entity(
    desktop: DesktopBridgeClient,
    db: GatewayDatabase | None,
    *,
    kind: str,
    entity_id: str,
    desktop_notification_id: int | None = None,
) -> None:
    """Close GNOME desktop notification(s) and request dialog associated with an entity."""
    clean_id = entity_id.strip()
    if clean_id:
        if db is not None and hasattr(db, "list_message_refs"):
            try:
                refs = await db.list_message_refs(kind, clean_id, channel="desktop")
                for ref in refs:
                    ext = str(ref.get("external_id") or "")
                    if ext.isdigit():
                        await desktop.close_notification(int(ext))
            except Exception:
                log.debug(
                    "Failed to close desktop notification refs for %s %s",
                    kind,
                    clean_id,
                    exc_info=True,
                )
        try:
            await desktop.close_request(clean_id)
        except Exception:
            log.debug("Failed to close desktop request %s", clean_id, exc_info=True)
    elif isinstance(desktop_notification_id, int):
        try:
            await desktop.close_notification(desktop_notification_id)
        except Exception:
            log.debug(
                "Failed to close desktop notification %s",
                desktop_notification_id,
                exc_info=True,
            )


async def promote_signal_progress_bubble(
    channel: ChannelAdapter,
    text: str,
    *,
    progress_ts: int | None = None,
    text_mode: str = "styled",
    no_urgent: bool = False,
    max_edit_chars: int = SIGNAL_EDIT_MAX_CHARS,
) -> OutboundResult:
    """Single gateway helper to promote a Signal ``⏳`` progress bubble into the final reply.

    Delegates to ``SignalChannel.promote_progress_bubble`` when implemented on *channel*, and
    runs identical 0-delete in-place edit / 3500-char chunked follow-up logic for stub channels.
    """
    promote_fn = getattr(channel, "promote_progress_bubble", None)
    if callable(promote_fn):
        return await promote_fn(
            text,
            progress_ts=progress_ts,
            text_mode=text_mode,
            no_urgent=no_urgent,
            max_edit_chars=max_edit_chars,
        )

    clean_text = text.strip()
    if not clean_text:
        if progress_ts is not None:
            rm_fn = getattr(channel, "remote_delete", None)
            if callable(rm_fn):
                try:
                    await rm_fn(progress_ts)
                except Exception:
                    pass
        return OutboundResult(channel=getattr(channel, "name", "signal"), sent_ts=None, chunks=0)

    if progress_ts is None:
        return await channel.send_message(
            clean_text,
            text_mode=text_mode,
            no_urgent=no_urgent,
        )

    eff_limit = max(200, min(int(max_edit_chars), SIGNAL_EDIT_MAX_CHARS))
    if len(clean_text) <= eff_limit:
        return await channel.send_message(
            clean_text,
            edit_timestamp=progress_ts,
            text_mode=text_mode,
            no_urgent=no_urgent,
        )

    parts = chunk_message(clean_text, eff_limit)
    first_res = await channel.send_message(
        parts[0],
        edit_timestamp=progress_ts,
        text_mode=text_mode,
        no_urgent=no_urgent,
    )
    last_ts = first_res.sent_ts
    for extra in parts[1:]:
        extra_res = await channel.send_message(
            extra,
            text_mode=text_mode,
            no_urgent=no_urgent,
        )
        if extra_res.sent_ts is not None:
            last_ts = extra_res.sent_ts
    return OutboundResult(
        channel=getattr(channel, "name", "signal"),
        sent_ts=first_res.sent_ts if first_res.sent_ts is not None else last_ts,
        chunks=len(parts),
    )


def publish_event_safe(
    event_bus: UiEventBus | None,
    topic: str,
    data: dict[str, Any],
) -> None:
    """Best-effort SSE publication helper owned by gateway services."""
    if event_bus is None:
        return
    try:
        event_bus.publish(topic, data)
    except Exception:
        log.debug("Failed to publish SSE event on topic %s", topic, exc_info=True)


__all__ = [
    "close_desktop_for_entity",
    "deliver_callback_with_retry",
    "deliver_with_desktop_fallback",
    "format_resolved_via",
    "promote_signal_progress_bubble",
    "publish_event_safe",
    "should_fallback_to_messenger",
    "surface_from_resolved_by",
]
