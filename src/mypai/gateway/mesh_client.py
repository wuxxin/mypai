"""Lightweight Unix-socket mesh pusher for delivering async follow-up replies to omp peers via daemon.sock."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from mypai.omp_mesh import push_mesh_message

_CALLER_PID_RE = re.compile(r"^(?:pid:)?(\d+)(?:/|$)")


def parse_caller_pid(source: Any, metadata: dict[str, Any] | None = None) -> int | None:
    """Extract an originating omp peer PID from metadata.caller_pid or source ('<pid>/omp')."""
    if isinstance(metadata, dict):
        raw_pid = metadata.get("caller_pid")
        if isinstance(raw_pid, int) and not isinstance(raw_pid, bool) and raw_pid > 0:
            return raw_pid
        if isinstance(raw_pid, str) and raw_pid.strip().isdigit():
            val = int(raw_pid.strip())
            if val > 0:
                return val
    if isinstance(source, str):
        m = _CALLER_PID_RE.match(source.strip())
        if m:
            val = int(m.group(1))
            if val > 0:
                return val
    return None


class OmpMeshPusher:
    """Short-lived omp daemon.sock client for one-way follow-up pushes to pid:<N> peers."""

    def __init__(
        self,
        daemon_dir: Path,
        *,
        sender_name: str = "mypai-gateway",
        build_label: str = "mypai-gateway",
    ) -> None:
        self._daemon_dir = daemon_dir
        self._sender_name = sender_name
        self._build_label = build_label

    async def send_to_pid(
        self,
        to_pid: int,
        *,
        body: str,
        to_agent: str = "Main",
        timeout_s: float = 5.0,
    ) -> dict[str, Any] | None:
        """Push a message to pid:<to_pid> over omp daemon.sock and await its delivery receipt."""
        return await push_mesh_message(
            self._daemon_dir,
            to_pid=to_pid,
            body=body,
            to_agent=to_agent,
            sender_name=self._sender_name,
            build_label=self._build_label,
            timeout_s=timeout_s,
        )
