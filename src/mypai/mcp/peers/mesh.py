"""Thin peers-mcp adapter over the shared ``mypai.omp_mesh`` Unix-socket client."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from mcp.server.mcpserver.exceptions import ToolError

from mypai.omp_mesh import (
    DEFAULT_OMP_DAEMON_DIR as DEFAULT_OMP_DAEMON_DIR,
)
from mypai.omp_mesh import (
    OmpMeshClient as _BaseOmpMeshClient,
)
from mypai.omp_mesh import (
    OmpMeshConnectionError,
    OmpMeshTimeoutError,
)


class OmpMeshClient(_BaseOmpMeshClient):
    """MCP-facing adapter over ``mypai.omp_mesh.OmpMeshClient`` that maps connect/timeout errors to ``ToolError``."""

    def __init__(
        self,
        *,
        daemon_dir: Path | None = None,
        title: str = "peers-mcp",
        project: str | None = None,
        my_pid: int | None = None,
        ancestor_pids_fn: Callable[[int], set[int]] | None = None,
    ) -> None:
        super().__init__(
            daemon_dir=daemon_dir,
            title=title,
            build_label="peers-mcp",
            project=project,
            my_pid=my_pid,
            ancestor_pids_fn=ancestor_pids_fn,
        )

    async def send(
        self,
        *,
        to_pid: int,
        body: str,
        subagent: str | None = None,
        wait_reply: bool = True,
        timeout_s: float = 60.0,
    ) -> dict[str, Any]:
        try:
            return await super().send(
                to_pid=to_pid,
                body=body,
                subagent=subagent,
                wait_reply=wait_reply,
                timeout_s=timeout_s,
            )
        except (OmpMeshConnectionError, OmpMeshTimeoutError) as exc:
            raise ToolError(str(exc)) from exc
