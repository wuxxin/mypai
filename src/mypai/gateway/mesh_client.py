"""Lightweight Unix-socket mesh pusher for delivering unparked replies to omp peers via daemon.sock."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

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
        if to_pid <= 0 or not body.strip():
            return None
        sock_path = self._daemon_dir / "daemon.sock"
        token_path = self._daemon_dir / "token"
        if not sock_path.exists() or not token_path.is_file():
            return None

        writer: asyncio.StreamWriter | None = None
        try:
            token = token_path.read_text(encoding="utf-8").strip()
            if not token:
                return None

            deadline = time.monotonic() + max(0.5, float(timeout_s))

            def _rem(cap: float = 2.0) -> float:
                return max(0.05, min(cap, deadline - time.monotonic()))

            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(sock_path)),
                timeout=_rem(2.0),
            )

            hello = {
                "v": 1,
                "token": token,
                "client": {
                    "pid": os.getpid(),
                    "build": self._build_label,
                    "exe": [],
                    "project": self._sender_name,
                },
            }
            writer.write((json.dumps(hello) + "\n").encode("utf-8"))
            await writer.drain()
            welcome_raw = await asyncio.wait_for(reader.readline(), timeout=_rem(2.0))
            if not welcome_raw:
                return None
            welcome = json.loads(welcome_raw.decode("utf-8", errors="replace"))
            if not isinstance(welcome, dict) or "error" in welcome:
                return None

            attach = {
                "id": "1",
                "op": "attach",
                "unit": {"kind": "agents", "scope": {"kind": "global"}, "key": "room"},
            }
            writer.write((json.dumps(attach) + "\n").encode("utf-8"))
            await writer.drain()
            ack_raw = await asyncio.wait_for(reader.readline(), timeout=_rem(2.0))
            if not ack_raw:
                return None
            ack = json.loads(ack_raw.decode("utf-8", errors="replace"))
            if not isinstance(ack, dict) or not ack.get("ok"):
                return None

            req_id = str(uuid.uuid4())
            payload = {
                "t": "send",
                "id": req_id,
                "toPid": int(to_pid),
                "to": to_agent,
                "from": self._sender_name,
                "body": body,
            }
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()

            while time.monotonic() < deadline:
                raw = await asyncio.wait_for(reader.readline(), timeout=_rem(timeout_s))
                if not raw:
                    return None
                try:
                    msg = json.loads(raw.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(msg, dict)
                    and msg.get("t") == "receipt"
                    and str(msg.get("id", "")) == req_id
                ):
                    receipt = msg.get("receipt")
                    return receipt if isinstance(receipt, dict) else {"outcome": "delivered"}
            return None
        except Exception:
            log.debug(
                "Could not push follow-up to pid:%s via omp daemon.sock",
                to_pid,
                exc_info=True,
            )
            return None
        finally:
            if writer is not None:
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:
                    pass
