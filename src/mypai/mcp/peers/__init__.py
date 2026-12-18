"""peers-mcp: unified cross-harness agent-to-agent visibility, steering & worker MCP server.

Public package entrypoint re-exporting policy, mesh adapter, managed worker lifecycle,
discovery helpers, and MCP server builders so ``bin/peers-mcp`` and callers importing
``mypai.mcp.peers`` remain seamless.
"""

from __future__ import annotations

import os as os
import signal as signal

from mypai.mcp.peers.discovery import (
    _build_unified_agents as _build_unified_agents,
)
from mypai.mcp.peers.discovery import (
    _detect_llm_harness as _detect_llm_harness,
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
    _query_running_dagu_llm_calls_async as _query_running_dagu_llm_calls_async,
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
    DAGU_ADDR_RE as DAGU_ADDR_RE,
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
from mypai.mcp.peers.workers import (
    ManagedPeerManager as ManagedPeerManager,
)
from mypai.mcp.peers.workers import (
    ManagedWorker as ManagedWorker,
)
from mypai.mcp.peers.workers import (
    parse_agy_stream_json_stdout as parse_agy_stream_json_stdout,
)
from mypai.mcp.peers.workers import (
    parse_omp_json_stdout as parse_omp_json_stdout,
)

__all__ = [
    "DAGU_ADDR_RE",
    "DEFAULT_OMP_DAEMON_DIR",
    "PEER_ADDR_RE",
    "SESSION_ADDR_RE",
    "VALID_ROLES",
    "ManagedPeerManager",
    "ManagedWorker",
    "OmpMeshClient",
    "PeersPolicy",
    "Role",
    "create_server",
    "main",
    "parse_agy_stream_json_stdout",
    "parse_args",
    "parse_omp_json_stdout",
]
