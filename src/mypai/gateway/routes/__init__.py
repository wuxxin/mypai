"""Modular HTTP route builders for mypai-gateway."""

from __future__ import annotations

from typing import TYPE_CHECKING

from starlette.routing import Route

from mypai.gateway.routes.auth import build_auth_routes
from mypai.gateway.routes.board import build_board_routes
from mypai.gateway.routes.chat import build_chat_routes
from mypai.gateway.routes.mcp_bridge import build_mcp_bridge_routes
from mypai.gateway.routes.pim import build_pim_routes
from mypai.gateway.routes.principal_io import build_principal_io_routes
from mypai.gateway.routes.sessions import build_session_routes
from mypai.gateway.routes.system import build_system_routes
from mypai.gateway.routes.telemetry import build_telemetry_routes
from mypai.gateway.routes.ui_board import build_ui_board_routes
from mypai.gateway.routes.ui_host import build_ui_host_routes
from mypai.gateway.routes.ui_sessions import build_ui_sessions_routes
from mypai.gateway.routes.ui_shell import build_ui_shell_routes
from mypai.gateway.routes.voice import build_voice_routes, voice_routes
from mypai.gateway.routes.workflows import build_workflow_proxy_routes

if TYPE_CHECKING:
    from mypai.gateway.context import GatewayContext


def build_ui_routes(ctx: GatewayContext) -> list[Route]:
    """Assemble all UI-cookie-gated Control Plane routes from focused ui_* modules."""
    return [
        *build_ui_shell_routes(ctx),
        *build_ui_host_routes(ctx),
        *build_ui_sessions_routes(ctx),
        *build_ui_board_routes(ctx),
    ]


__all__ = [
    "build_auth_routes",
    "build_board_routes",
    "build_chat_routes",
    "build_mcp_bridge_routes",
    "build_pim_routes",
    "build_principal_io_routes",
    "build_session_routes",
    "build_system_routes",
    "build_telemetry_routes",
    "build_ui_board_routes",
    "build_ui_shell_routes",
    "build_ui_host_routes",
    "build_ui_routes",
    "build_ui_sessions_routes",
    "build_voice_routes",
    "build_workflow_proxy_routes",
    "voice_routes",
]
