"""Unit tests for Phase 20 BaseRpcSession per-turn MYPAI_PARENT_CALL_ID & MYPAI_CALL_TITLE propagation."""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from typing import Any

import pytest

from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.rpc_session_base import (
    MYPAI_TURN_CONTEXT_FILE_ENV,
    BaseRpcSession,
    sanitize_call_title,
)


class _DummyRpcSession(BaseRpcSession):
    def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
        return None

    def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
        return None

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        await self._abort_active_turn_before_close(reason=reason, current_text="")
        return {"closed": True}


def test_sanitize_call_title_enforces_ascii_and_length_cap() -> None:
    assert sanitize_call_title("  Hello\n\tWorld 🚀  ") == "Hello World"
    assert sanitize_call_title("   \n\t  ") is None
    long_title = "A" * 200
    sanitized = sanitize_call_title(long_title)
    assert sanitized is not None and len(sanitized) == 128


@pytest.mark.asyncio
async def test_base_rpc_session_propagates_parent_call_id_and_title_across_turns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    # Fake RPC subprocess that echoes MYPAI_TURN_CONTEXT_FILE contents when prompted
    rpc_script = tmp_path / "fake_rpc.py"
    rpc_script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "print(json.dumps({'type': 'ready'}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('type') == 'prompt':\n"
        "        ctx_path = os.environ.get('MYPAI_TURN_CONTEXT_FILE', '')\n"
        "        with open(ctx_path, 'r', encoding='utf-8') as fh:\n"
        "            ctx = json.load(fh)\n"
        "        print(json.dumps({'type': 'ctx_echo', 'ctx': ctx, 'env_title': os.environ.get('MYPAI_CALL_TITLE')}), flush=True)\n",
        encoding="utf-8",
    )
    rpc_script.chmod(0o755)

    seen_frames: list[dict[str, Any]] = []
    frame_ev = asyncio.Event()

    class _EchoRpcSession(_DummyRpcSession):
        def _handle_rpc_frame(self, frame: dict[str, Any]) -> None:
            if frame.get("type") == "ctx_echo":
                seen_frames.append(frame)
                frame_ev.set()

    cfg = GatewayConfig()
    spec = NamedSessionConfig(
        name="principal-chat",
        kind="chat",
        enabled=True,
        start="on_demand",
        unload_on_idle=None,
        cwd=tmp_path,
    )
    session = _EchoRpcSession(
        cfg,
        spec,
        cmd_override=[sys.executable, "-u", str(rpc_script)],
        bind_client_id=True,
    )

    try:
        await session.ensure_running()
        assert session.is_active

        # Turn 1
        session._rpc.session_title = "Principal Chat: Phase 20 🚀"
        cid1 = await session._begin_durable_turn_telemetry(turn_id="TN-1")
        assert cid1.startswith("CL-")
        assert session._active_turn_env["MYPAI_PARENT_CALL_ID"] == cid1
        assert session._active_turn_env["MYPAI_CALL_TITLE"] == "Principal Chat: Phase 20"

        ctx_file = Path(getattr(session._rpc, "turn_context_file"))
        assert ctx_file.is_file()
        assert stat.S_IMODE(ctx_file.stat().st_mode) == 0o600
        assert MYPAI_TURN_CONTEXT_FILE_ENV == "MYPAI_TURN_CONTEXT_FILE"

        frame_ev.clear()
        await session._rpc.send_rpc({"type": "prompt", "message": "turn 1"})
        await asyncio.wait_for(frame_ev.wait(), timeout=5.0)
        assert seen_frames[-1]["ctx"]["parent_call_id"] == cid1
        assert seen_frames[-1]["ctx"]["call_title"] == "Principal Chat: Phase 20"

        await session._finish_durable_turn_telemetry(status="completed")
        after_finish = json.loads(ctx_file.read_text(encoding="utf-8"))
        assert after_finish["parent_call_id"] is None

        # Turn 2 on the SAME long-lived RPC process gets a fresh CL-* parent ID
        session._rpc.session_title = "Second Turn Title"
        cid2 = await session._begin_durable_turn_telemetry(turn_id="TN-2")
        assert cid2 != cid1
        frame_ev.clear()
        await session._rpc.send_rpc({"type": "prompt", "message": "turn 2"})
        await asyncio.wait_for(frame_ev.wait(), timeout=5.0)
        assert seen_frames[-1]["ctx"]["parent_call_id"] == cid2
        assert seen_frames[-1]["ctx"]["call_title"] == "Second Turn Title"

        await session._finish_durable_turn_telemetry(status="completed")
    finally:
        await session.close_session(reason="test")
        await session._rpc.shutdown_eof()

    assert not Path(getattr(session._rpc, "turn_context_file")).exists()


@pytest.mark.asyncio
async def test_unexpected_exit_removes_turn_context_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P3-3: Unexpected RPC subprocess exit must clean up the turn context file immediately."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    crash_script = tmp_path / "crash_rpc.py"
    crash_script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        "print(json.dumps({'type': 'ready'}), flush=True)\n"
        "for line in sys.stdin:\n"
        "    req = json.loads(line)\n"
        "    if req.get('type') == 'crash':\n"
        "        os._exit(2)\n",
        encoding="utf-8",
    )
    crash_script.chmod(0o755)

    exited_ev = asyncio.Event()

    class _CrashRpcSession(_DummyRpcSession):
        def _on_unexpected_exit(self, rc: int | None, prev_state: str) -> None:
            del rc, prev_state
            exited_ev.set()

    cfg = GatewayConfig()
    spec = NamedSessionConfig(
        name="crash-test",
        kind="agent",
        enabled=True,
        start="on_demand",
        unload_on_idle=None,
        cwd=tmp_path,
    )
    session = _CrashRpcSession(
        cfg,
        spec,
        cmd_override=[sys.executable, "-u", str(crash_script)],
    )
    try:
        await session.ensure_running()
        await session._begin_durable_turn_telemetry(turn_id="TN-CRASH")
        ctx_file = Path(getattr(session._rpc, "turn_context_file"))
        assert ctx_file.is_file()

        await session._rpc.send_rpc({"type": "crash"})
        await asyncio.wait_for(exited_ev.wait(), timeout=5.0)
        assert not ctx_file.exists()
    finally:
        await session._rpc.shutdown_eof()
