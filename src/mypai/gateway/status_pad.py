"""Native GNOME resident status pad controller with 1.5s debounce, replaces_id, and dismissal memory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.card_renderer import render_status_pad_png
from mypai.gateway.config import GatewayConfig
from mypai.gateway.desktop_client import DesktopBridgeClient

if TYPE_CHECKING:
    from mypai.gateway.mood import MoodReviewEngine

log = logging.getLogger(__name__)

DEFAULT_STATUS_PAD_DEBOUNCE_SECONDS: float = 1.5
STATUS_PAD_REQUEST_ID: str = "status_pad"
STATE_KEY_STATUS_PAD_ENABLED: str = "status_pad_enabled"
STATE_KEY_STATUS_PAD_NID: str = "status_pad_nid"
STATUS_PAD_CARD_TTL_SECONDS: int = 3600

STATUS_PAD_ACTIONS: list[tuple[str, str]] = [
    ("status_pad:open_ui", "Open UI"),
    ("attention:open", "Attention"),
    ("status_pad:toggle_dnd", "DND Toggle"),
]
STATUS_PAD_MOOD_ACTION: tuple[str, str] = ("status_pad:open_mood", "Mood Check-In")

_ALLOWED_MOOD_KINDS: tuple[str, ...] = ("evening", "morning")

StatusPadStateTuple = tuple[int, int, int, int, str, bool, int, tuple[str, ...]]


def _sanitize_mood_kinds(raw_kinds: Iterable[object] | None) -> tuple[str, ...]:
    """Keep only canonical non-PII mood review kind labels in stable order."""
    if not raw_kinds:
        return ()
    seen = {str(item).strip().lower() for item in raw_kinds}
    return tuple(kind for kind in _ALLOWED_MOOD_KINDS if kind in seen)


def format_mood_indicator(active_mood_count: int, active_mood_kinds: tuple[str, ...]) -> str:
    """Format a strictly non-PII Mood status line (empty string when no reviews are active)."""
    count = max(0, int(active_mood_count))
    clean_kinds = _sanitize_mood_kinds(active_mood_kinds)
    effective_count = max(count, len(clean_kinds))
    if effective_count <= 0:
        return ""
    if clean_kinds:
        return f"Mood: {effective_count} active ({', '.join(clean_kinds)})"
    return f"Mood: {effective_count} active"


@dataclass(frozen=True, slots=True)
class StatusPadState:
    """Compact state tuple rendered into the resident GNOME status pad."""

    open_approvals: int = 0
    open_asks: int = 0
    unread_informs: int = 0
    active_sessions: int = 0
    inference_label: str = "local"
    dnd_active: bool = False
    active_mood_count: int = 0
    active_mood_kinds: tuple[str, ...] = ()

    def as_tuple(self) -> StatusPadStateTuple:
        clean_kinds = _sanitize_mood_kinds(self.active_mood_kinds)
        clean_count = max(0, int(self.active_mood_count), len(clean_kinds))
        return (
            self.open_approvals,
            self.open_asks,
            self.unread_informs,
            self.active_sessions,
            self.inference_label,
            self.dnd_active,
            clean_count,
            clean_kinds,
        )


def _actions_for_state(state: StatusPadState) -> list[tuple[str, str]]:
    if state.active_mood_count > 0 or state.active_mood_kinds:
        return [
            STATUS_PAD_ACTIONS[0],
            STATUS_PAD_ACTIONS[1],
            STATUS_PAD_MOOD_ACTION,
            STATUS_PAD_ACTIONS[2],
        ]
    return list(STATUS_PAD_ACTIONS)


def _format_status_pad_text(state: StatusPadState) -> tuple[str, str]:
    dnd_tag = " [DND]" if state.dnd_active else ""
    title = f"MyPAI Status{dnd_tag}"
    parts = [
        f"Approvals: {state.open_approvals}",
        f"Asks: {state.open_asks}",
        f"Informs: {state.unread_informs}",
        f"Sessions: {state.active_sessions}",
    ]
    lines = [" · ".join(parts)]
    mood_line = format_mood_indicator(state.active_mood_count, state.active_mood_kinds)
    if mood_line:
        lines.append(mood_line)
    lines.append(f"Inference: {state.inference_label}")
    body = "\n".join(lines)
    return title, body


class StatusPadController:
    """Manages the native GNOME resident status pad notification.

    - Persists ``status_pad_enabled`` and ``status_pad_nid`` in ``principal_gateway_state``.
    - Debounces updates by ``DEFAULT_STATUS_PAD_DEBOUNCE_SECONDS`` (1.5 s) and pushes ONLY when
      the computed state tuple actually changes.
    - Stores rendered Pillow PNG cards via ``AttachmentStore(owner_kind="surface_card")`` so the
      host desktop bridge downloads and renders them via ``image-path`` without new sandbox mounts.
    - If the user explicitly dismisses the notification (``reason == 2``), stays dismissed until
      the next meaningful state-tuple change or an explicit UI toggle.
    """

    def __init__(
        self,
        config: GatewayConfig,
        db: Any,
        desktop_bridge: DesktopBridgeClient,
        *,
        attachments: AttachmentStore | None = None,
        approvals: Any = None,
        asks: Any = None,
        informs: Any = None,
        presence: Any = None,
        sessions: Any = None,
        mood: MoodReviewEngine | None = None,
        state_provider: Callable[[], Awaitable[StatusPadState]] | None = None,
        debounce_seconds: float = DEFAULT_STATUS_PAD_DEBOUNCE_SECONDS,
        card_width: int = 540,
    ) -> None:
        self._cfg = config
        self._db = db
        self._desktop = desktop_bridge
        self._attachments = attachments
        self._approvals = approvals
        self._asks = asks
        self._informs = informs
        self._presence = presence
        self._sessions = sessions
        self._mood = mood
        self._state_provider = state_provider
        self._debounce_seconds = max(0.0, float(debounce_seconds))
        self._card_width = max(360, int(card_width))

        self._cached_enabled: bool = bool(config.presence.status_pad_enabled)
        self._cached_nid: int = 0
        self._last_pushed_tuple: StatusPadStateTuple | None = None
        self._dismissed: bool = False
        self._dismissed_tuple: StatusPadStateTuple | None = None
        self._last_attachment_id: str | None = None
        self._debounce_task: asyncio.Task[None] | None = None
        self._pending_force: bool = False
        self._push_lock = asyncio.Lock()

    @property
    def is_dismissed(self) -> bool:
        return self._dismissed

    @property
    def last_pushed_tuple(self) -> StatusPadStateTuple | None:
        return self._last_pushed_tuple

    @property
    def last_attachment_id(self) -> str | None:
        return self._last_attachment_id

    async def is_enabled(self) -> bool:
        if self._db is not None and hasattr(self._db, "get_state"):
            try:
                val = await self._db.get_state(
                    STATE_KEY_STATUS_PAD_ENABLED, self._cfg.presence.status_pad_enabled
                )
                if isinstance(val, bool):
                    self._cached_enabled = val
                    return val
            except Exception:
                log.debug("Failed to read status_pad_enabled state", exc_info=True)
        return self._cached_enabled

    async def get_nid(self) -> int:
        if self._db is not None and hasattr(self._db, "get_state"):
            try:
                val = await self._db.get_state(STATE_KEY_STATUS_PAD_NID, 0)
                if isinstance(val, int) and not isinstance(val, bool) and val > 0:
                    self._cached_nid = val
                    return val
                if val is None or val == 0:
                    self._cached_nid = 0
                    return 0
            except Exception:
                log.debug("Failed to read status_pad_nid state", exc_info=True)
        return self._cached_nid

    async def _set_nid(self, nid: int | None) -> None:
        clean = int(nid) if isinstance(nid, int) and not isinstance(nid, bool) and nid > 0 else 0
        self._cached_nid = clean
        if self._db is not None and hasattr(self._db, "set_state"):
            try:
                await self._db.set_state(STATE_KEY_STATUS_PAD_NID, clean)
            except Exception:
                log.debug("Failed to persist status_pad_nid state", exc_info=True)

    async def set_enabled(self, enabled: bool) -> bool:
        """Enable or disable the resident status pad, persisting the toggle cleanly."""
        desired = bool(enabled)
        self._cached_enabled = desired
        if self._db is not None and hasattr(self._db, "set_state"):
            try:
                await self._db.set_state(STATE_KEY_STATUS_PAD_ENABLED, desired)
            except Exception:
                log.debug("Failed to persist status_pad_enabled state", exc_info=True)

        if not desired:
            self._cancel_debounce()
            nid = await self.get_nid()
            if nid > 0:
                with contextlib.suppress(Exception):
                    await self._desktop.close_notification(nid)
                await self._set_nid(0)
            self._last_pushed_tuple = None
            self._dismissed = False
            self._dismissed_tuple = None
            return False

        # Explicit UI toggle ON clears dismissal suppression and pushes immediately
        self._dismissed = False
        self._dismissed_tuple = None
        await self.refresh(force=True)
        return True

    def _cancel_debounce(self) -> None:
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()
        self._debounce_task = None
        self._pending_force = False

    async def stop(self) -> None:
        """Cancel any pending debounced refresh task."""
        task = self._debounce_task
        self._debounce_task = None
        self._pending_force = False
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def compute_state(self) -> StatusPadState:
        """Compute the compact status pad state tuple from live gateway services."""
        if self._state_provider is not None:
            return await self._state_provider()

        open_approvals = 0
        open_asks = 0
        unread_informs = 0
        active_sessions = 0
        dnd_active = False
        active_mood_count = 0
        active_mood_kinds: tuple[str, ...] = ()
        inference_label = (self._cfg.chat_summary_model or "local").strip() or "local"

        if self._approvals is not None and hasattr(self._approvals, "list_open_approvals"):
            try:
                ap_list = await self._approvals.list_open_approvals()
                open_approvals = len(ap_list)
            except Exception:
                log.debug("StatusPad failed to list open approvals", exc_info=True)

        if self._asks is not None and hasattr(self._asks, "list_open_asks"):
            try:
                ask_list = await self._asks.list_open_asks()
                open_asks = len(ask_list)
            except Exception:
                log.debug("StatusPad failed to list open asks", exc_info=True)

        if self._informs is not None and hasattr(self._informs, "list_informs"):
            try:
                inf_list = await self._informs.list_informs(unread_only=True, limit=200)
                unread_informs = len(inf_list)
            except Exception:
                log.debug("StatusPad failed to list unread informs", exc_info=True)

        if self._sessions is not None and hasattr(self._sessions, "list_status"):
            try:
                sess_list = self._sessions.list_status()
                active_sessions = sum(
                    1
                    for s in sess_list
                    if isinstance(s, dict)
                    and (s.get("running") is True or s.get("status") in ("running", "busy"))
                )
            except Exception:
                log.debug("StatusPad failed to inspect named sessions", exc_info=True)

        if self._presence is not None and hasattr(self._presence, "snapshot"):
            try:
                snap = self._presence.snapshot()
                dnd_active = bool(
                    snap.get("manual_dnd") or snap.get("desktop_dnd") or snap.get("burst_dnd")
                )
            except Exception:
                log.debug("StatusPad failed to read presence snapshot", exc_info=True)

        if self._mood is not None and hasattr(self._mood, "get_overview_summary"):
            try:
                summary = await self._mood.get_overview_summary()
                if isinstance(summary, dict):
                    enabled = bool(summary.get("enabled", True))
                    raw_kinds = summary.get("active_kinds") or ()
                    raw_count = summary.get("active_count", 0)
                else:
                    enabled = bool(getattr(summary, "enabled", True))
                    raw_kinds = getattr(summary, "active_kinds", ()) or ()
                    raw_count = getattr(summary, "active_count", 0)
                if enabled:
                    clean_kinds = _sanitize_mood_kinds(raw_kinds)
                    parsed_count = max(0, int(raw_count or 0))
                    active_mood_kinds = clean_kinds
                    active_mood_count = max(parsed_count, len(clean_kinds))
            except Exception:
                log.debug("StatusPad failed to read mood overview summary", exc_info=True)

        return StatusPadState(
            open_approvals=open_approvals,
            open_asks=open_asks,
            unread_informs=unread_informs,
            active_sessions=active_sessions,
            inference_label=inference_label,
            dnd_active=dnd_active,
            active_mood_count=active_mood_count,
            active_mood_kinds=active_mood_kinds,
        )

    def schedule_refresh(self, *, force: bool = False) -> None:
        """Schedule a debounced status pad refresh (coalescing bursts over debounce_seconds)."""
        self._pending_force = self._pending_force or force
        if self._debounce_task is not None and not self._debounce_task.done():
            self._debounce_task.cancel()

        async def _debounced() -> None:
            try:
                if self._debounce_seconds > 0:
                    await asyncio.sleep(self._debounce_seconds)
                eff_force = self._pending_force
                self._pending_force = False
                await self.refresh(force=eff_force)
            except asyncio.CancelledError:
                return
            except Exception:
                log.warning("Debounced status pad refresh failed", exc_info=True)

        self._debounce_task = asyncio.create_task(_debounced(), name="status-pad-debounce")

    async def refresh(self, *, force: bool = False) -> bool:
        """Recompute state and push a GNOME resident status pad update only if changed."""
        async with self._push_lock:
            if not await self.is_enabled():
                return False

            state = await self.compute_state()
            state_tuple = state.as_tuple()

            if self._dismissed:
                if not force and state_tuple == self._dismissed_tuple:
                    return False
                self._dismissed = False
                self._dismissed_tuple = None

            if not force and state_tuple == self._last_pushed_tuple:
                return False

            png_bytes = render_status_pad_png(
                open_approvals=state.open_approvals,
                open_asks=state.open_asks,
                unread_informs=state.unread_informs,
                active_sessions=state.active_sessions,
                inference_label=state.inference_label,
                dnd_active=state.dnd_active,
                active_mood_count=state.active_mood_count,
                active_mood_kinds=state.active_mood_kinds,
                width=self._card_width,
            )

            preview_att_id: str | None = None
            if self._attachments is not None:
                try:
                    rec = await self._attachments.store_bytes(
                        png_bytes,
                        owner_kind="surface_card",
                        owner_id=STATUS_PAD_REQUEST_ID,
                        source_channel="gateway",
                        filename="status-pad.png",
                        mime_type="image/png",
                        ttl_seconds=STATUS_PAD_CARD_TTL_SECONDS,
                    )
                    preview_att_id = rec.id
                except Exception:
                    log.warning("Failed to store status pad surface_card PNG", exc_info=True)

            replaces_id = await self.get_nid()
            title, body = _format_status_pad_text(state)
            nid = await self._desktop.send_notification(
                title=title,
                body=body,
                urgency="low",
                app_icon="mypai",
                actions=_actions_for_state(state),
                request_id=STATUS_PAD_REQUEST_ID,
                kind="status_pad",
                preview_attachment_id=preview_att_id,
                replaces_id=replaces_id,
                resident=True,
                expire_timeout=0,
            )
            if nid is None:
                if preview_att_id is not None and self._attachments is not None:
                    with contextlib.suppress(Exception):
                        await self._attachments.delete(preview_att_id)
                return False

            old_att_id = self._last_attachment_id
            self._last_attachment_id = preview_att_id
            self._last_pushed_tuple = state_tuple
            await self._set_nid(nid)

            if (
                old_att_id is not None
                and old_att_id != preview_att_id
                and self._attachments is not None
            ):
                with contextlib.suppress(Exception):
                    await self._attachments.delete(old_att_id)

            return True

    async def handle_dismissed(
        self,
        *,
        reason: int | None = None,
        notification_id: int | None = None,
    ) -> dict[str, Any]:
        """Handle GNOME NotificationClosed callback for the status pad.

        When ``reason == 2`` (explicit user dismissal), marks the pad dismissed and suppresses
        re-showing until the state tuple changes or the principal toggles it back on.
        """
        async with self._push_lock:
            current_nid = await self.get_nid()
            if notification_id is not None and current_nid > 0 and notification_id == current_nid:
                await self._set_nid(0)

            if reason == 2:
                self._dismissed = True
                if self._last_pushed_tuple is not None:
                    self._dismissed_tuple = self._last_pushed_tuple
                else:
                    state = await self.compute_state()
                    self._dismissed_tuple = state.as_tuple()
                await self._set_nid(0)
                return {
                    "ok": True,
                    "status_pad": "dismissed",
                    "reason": 2,
                }

            return {
                "ok": True,
                "status_pad": "closed",
                "reason": reason,
            }
