"""Shared typed GatewayContext passed to modular route builders."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

from starlette.requests import Request
from starlette.responses import JSONResponse, RedirectResponse, Response

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.backends import ChatController, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.dagu_proxy import DaguReverseProxy
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.events import UiEventBus
from mypai.gateway.informs import InformService
from mypai.gateway.lifecycle import LifecycleEngine
from mypai.gateway.media import MediaPipeline
from mypai.gateway.overview import build_overview
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.sessions import NamedSessionManager
from mypai.gateway.ui_auth import UiAuthManager, UiSession, sanitize_next_path

if TYPE_CHECKING:
    from mypai.gateway.biofeedback import BioFeedbackSnapshotReader
    from mypai.gateway.board import BoardService
    from mypai.gateway.board_dispatcher import BoardDispatcher
    from mypai.gateway.decisions import DecisionEngine
    from mypai.gateway.gateway_llm import GatewayLlmRunner
    from mypai.gateway.inference_bridge import InferenceEventBridge
    from mypai.gateway.live_calls import LiveCallRegistry
    from mypai.gateway.mesh_client import GatewayMeshHub
    from mypai.gateway.pulse_proxy import PulseReverseProxy
    from mypai.gateway.role_auth import RoleTokenRegistry
    from mypai.gateway.voice_notes import VoiceNoteRouter
    from mypai.gateway.watchdog import SessionStallWatchdog

log = logging.getLogger(__name__)

UI_SPA_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'; "
    "img-src 'self' data: blob:; "
    "media-src 'self' blob:; "
    "frame-src 'self'; "
    "frame-ancestors 'none'"
)

UI_LOGIN_CSP = (
    "default-src 'self'; "
    "script-src 'none'; "
    "style-src 'self' 'unsafe-inline'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)

UI_SECURITY_HEADERS: dict[str, str] = {
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


@dataclass(slots=True)
class GatewayContext:
    """Shared dependencies and UI auth/overview helpers for all gateway route modules."""

    config: GatewayConfig
    db: GatewayDatabase
    channel: ChannelAdapter
    approvals: ApprovalService
    chat: ChatController | None
    asks: AskService | None
    informs: InformService | None
    attachments: AttachmentStore | None
    lifecycle: LifecycleEngine | None
    sessions: NamedSessionManager | None
    presence: PrincipalPresenceState | None
    routing: PrincipalRoutingEngine | None
    workflows: WorkflowTrigger | None
    media: MediaPipeline | None
    event_bus: UiEventBus
    ui_auth: UiAuthManager
    dagu_proxy: DaguReverseProxy
    started_at: datetime
    decision_engine: DecisionEngine | None = None
    hitl_bridge: Any | None = None
    board: BoardService | None = None
    board_dispatcher: BoardDispatcher | None = None
    inference_bridge: InferenceEventBridge | None = None
    pim: Any = None
    biofeedback: BioFeedbackSnapshotReader | Any | None = None
    voice_notes: VoiceNoteRouter | Any | None = None
    pulse_proxy: PulseReverseProxy | None = None
    role_tokens: RoleTokenRegistry | None = None
    mesh_hub: GatewayMeshHub | None = None
    desktop_bridge: Any | None = None
    watchdog: SessionStallWatchdog | None = None
    live_calls: LiveCallRegistry | None = None
    gateway_llm: GatewayLlmRunner | None = None
    probe_external_overview: bool = True
    ui_sec_headers: dict[str, str] = field(default_factory=lambda: dict(UI_SECURITY_HEADERS))

    def get_live_calls(self) -> LiveCallRegistry:
        """Return configured LiveCallRegistry, instantiating lazily from event_bus if unset."""
        if self.live_calls is None:
            from mypai.gateway.live_calls import LiveCallRegistry

            self.live_calls = LiveCallRegistry(event_bus=self.event_bus)
        return self.live_calls

    def get_gateway_llm(self) -> GatewayLlmRunner:
        """Return configured GatewayLlmRunner, instantiating lazily from context if unset."""
        if self.gateway_llm is None:
            from mypai.gateway.gateway_llm import GatewayLlmRunner

            self.gateway_llm = GatewayLlmRunner(
                self.config,
                db=self.db,
                live_calls=self.get_live_calls(),
                event_bus=self.event_bus,
            )
        return self.gateway_llm

    def get_biofeedback_reader(self) -> Any:
        """Return configured BioFeedbackSnapshotReader, instantiating lazily from config if unset."""
        if self.biofeedback is None:
            from mypai.gateway.biofeedback import BioFeedbackSnapshotReader

            self.biofeedback = BioFeedbackSnapshotReader(self.config.biofeedback)
        return self.biofeedback

    def get_voice_note_router(self) -> Any:
        """Return configured VoiceNoteRouter, instantiating lazily from context if unset."""
        if self.voice_notes is None:
            from mypai.gateway.voice_notes import VoiceNoteRouter

            self.voice_notes = VoiceNoteRouter(
                self.config,
                board=self.board,
                informs=self.informs,
                sessions=self.sessions,
                chat=self.chat,
                attachments=self.attachments,
                db=self.db,
                event_bus=self.event_bus,
            )
        return self.voice_notes

    async def require_ui_session(
        self,
        request: Request,
        *,
        allow_html_redirect: bool = False,
    ) -> tuple[UiSession | None, Response | None]:
        if not self.config.ui.enabled:
            return None, JSONResponse({"error": "Control-plane UI is disabled"}, status_code=404)
        if not self.ui_auth.configured:
            return None, JSONResponse(
                {"error": "Gateway UI password is not configured (fail closed)"},
                status_code=503,
            )
        session = await self.ui_auth.validate_request_cookie(request)
        if session is not None:
            return session, None
        accept = request.headers.get("accept", "")
        has_auth = bool(request.headers.get("authorization", "").strip())
        if allow_html_redirect and "text/html" in accept and not has_auth:
            next_q = sanitize_next_path(request.url.path)
            return None, RedirectResponse(
                url=f"/ui/login?{urlencode({'next': next_q})}",
                status_code=303,
                headers={"Cache-Control": "no-store"},
            )
        return None, JSONResponse({"error": "UI authentication required"}, status_code=401)

    async def require_ui_mutation(
        self, request: Request
    ) -> tuple[UiSession | None, Response | None]:
        session, err = await self.require_ui_session(request, allow_html_redirect=False)
        if err is not None or session is None:
            return None, err
        ok, reason = UiAuthManager.verify_mutation_guards(request, session)
        if not ok:
            return None, JSONResponse({"error": reason}, status_code=403)
        return session, None

    async def log_ui_mutation(
        self,
        action: str,
        summary: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if self.db is None or not hasattr(self.db, "insert_gateway_event"):
            return
        try:
            await self.db.insert_gateway_event(
                event_kind="ui_action",
                source="ui",
                channel="ui",
                summary=f"[ui:{action}] {summary}",
                payload={"action": action, **(payload or {})},
                ttl_seconds=self.config.gateway_event_ttl_seconds,
            )
        except Exception:
            log.debug("Could not log UI mutation event", exc_info=True)

    async def overview_response(self, *, include_host: bool = True) -> JSONResponse:
        payload = await build_overview(
            config=self.config,
            db=self.db,
            channel=self.channel,
            approvals=self.approvals,
            asks=self.asks,
            informs=self.informs,
            chat=self.chat,
            sessions=self.sessions,
            presence=self.presence,
            routing=self.routing,
            workflows=self.workflows,
            started_at=self.started_at,
            pim=self.pim,
            probe_external=self.probe_external_overview,
            include_host=include_host,
            last_event_ts=self.event_bus.last_event_ts,
        )
        return JSONResponse(payload, headers={"Cache-Control": "no-store"})
