"""peers-mcp: live cross-harness conversational peer visibility and steering MCP server.

Public package entrypoint re-exporting policy, mesh adapter, discovery helpers,
and MCP server builders so ``bin/peers-mcp`` and callers importing ``mypai.mcp.peers``
remain seamless.
"""

from __future__ import annotations

import os as os
import signal as signal

from mypai.mcp.peers.discovery import (
    _build_unified_agents as _build_unified_agents,
)
from mypai.mcp.peers.discovery import (
    _epoch_to_iso as _epoch_to_iso,
)
from mypai.mcp.peers.discovery import (
    _normalize_status as _normalize_status,
)
from mypai.mcp.peers.discovery import (
    _query_gateway_sessions_async as _query_gateway_sessions_async,
)
from mypai.mcp.peers.discovery import (
    _query_pulse_health_async as _query_pulse_health_async,
)
from mypai.mcp.peers.discovery import (
    _scan_host_processes_async as _scan_host_processes_async,
)
from mypai.mcp.peers.mesh import (
    DEFAULT_OMP_DAEMON_DIR as DEFAULT_OMP_DAEMON_DIR,
)
from mypai.mcp.peers.mesh import (
    OmpMeshClient as OmpMeshClient,
)
from mypai.mcp.peers.policy import (
    PEER_ADDR_RE as PEER_ADDR_RE,
)
from mypai.mcp.peers.policy import (
    SESSION_ADDR_RE as SESSION_ADDR_RE,
)
from mypai.mcp.peers.policy import (
    VALID_ROLES as VALID_ROLES,
)
from mypai.mcp.peers.policy import (
    PeersPolicy as PeersPolicy,
)
from mypai.mcp.peers.policy import (
    Role as Role,
)
from mypai.mcp.peers.server import (
    create_server as create_server,
)
from mypai.mcp.peers.server import (
    main as main,
)
from mypai.mcp.peers.server import (
    parse_args as parse_args,
)

__all__ = [
    "DEFAULT_OMP_DAEMON_DIR",
    "PEER_ADDR_RE",
    "SESSION_ADDR_RE",
    "VALID_ROLES",
    "OmpMeshClient",
    "PeersPolicy",
    "Role",
    "create_server",
    "main",
    "parse_args",
]
