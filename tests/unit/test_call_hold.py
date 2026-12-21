"""Offline unit tests for Pulse v10 CallHoldWriter (src/mypai/gateway/call_hold.py)."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

from mypai.gateway.call_hold import (
    CALL_ACTIVE_REL_PATH,
    PulseCallHoldWriter,
    default_pulse_call_flag_path,
)
from mypai.gateway.schemas import CallHoldWriter


def test_default_pulse_call_flag_path_uses_lifeos_cwd(tmp_path: Path, monkeypatch: object) -> None:
    explicit = default_pulse_call_flag_path(tmp_path)
    assert explicit == tmp_path / CALL_ACTIVE_REL_PATH
    assert explicit == tmp_path / "RELAY" / "bridge" / "call-active"


def test_pulse_call_hold_writer_conforms_to_protocol_and_writes_atomically(
    tmp_path: Path,
) -> None:
    flag_path = tmp_path / "RELAY" / "bridge" / "call-active"
    writer: CallHoldWriter = PulseCallHoldWriter(flag_path)
    concrete = PulseCallHoldWriter(flag_path)

    assert concrete.flag_path == flag_path
    assert concrete.is_call_active() is False

    # Activate call with explicit call_id
    ok = writer.set_call_active(True, call_id="call-99")
    assert ok is True
    assert flag_path.is_file()
    assert concrete.is_call_active() is True
    # No leftover atomic temp files
    assert list(flag_path.parent.iterdir()) == [flag_path]
    # File permissions restricted to 0600
    assert (os.stat(flag_path).st_mode & 0o777) == 0o600

    data = json.loads(flag_path.read_text(encoding="utf-8"))
    assert data["call_id"] == "call-99"
    assert data["active"] is True
    assert data["source"] == "gsconnect"
    assert isinstance(data["epoch_ms"], int) and data["epoch_ms"] > 0
    assert isinstance(data["ts"], str) and data["ts"].endswith("Z")
    # Valid ISO-8601 timestamp
    datetime.fromisoformat(data["ts"].replace("Z", "+00:00"))

    # Update call with call_id=None
    assert writer.set_call_active(True) is True
    data2 = json.loads(flag_path.read_text(encoding="utf-8"))
    assert data2["call_id"] is None
    assert data2["active"] is True

    # Deactivate call -> unlinks cleanly
    assert writer.set_call_active(False) is True
    assert not flag_path.exists()
    assert concrete.is_call_active() is False

    # Repeated deactivate when already absent is a clean no-op returning True
    assert writer.set_call_active(False) is True


def test_pulse_call_hold_writer_handles_unavailable_parent_safely(tmp_path: Path) -> None:
    # Block parent creation with a regular file where RELAY directory would live
    blocker = tmp_path / "blocked-root"
    blocker.write_text("not a directory", encoding="utf-8")
    impossible_flag = blocker / "RELAY" / "bridge" / "call-active"

    writer = PulseCallHoldWriter(impossible_flag)
    assert writer.set_call_active(True, call_id="c-1") is False
    assert writer.is_call_active() is False
    # Unlinking under a non-directory raises NotADirectoryError -> handled safely as False
    assert writer.set_call_active(False) is False
