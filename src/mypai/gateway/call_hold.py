"""Pulse v10 phone-call hold writer for synchronizing GSConnect active calls.

Writes and removes Pulse v10's native ``phoneCallFlagPath``
(``$LIFEOS_CWD/RELAY/bridge/call-active``) so LifeOS Pulse suppresses spoken TTS
during active phone calls. Pulse v10's built-in 45-minute staleness guard
ensures unexpected crashes never leave TTS permanently muted.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

from mypai.defaults import default_lifeos_cwd

log = logging.getLogger("mypai.gateway.call_hold")

CALL_ACTIVE_REL_PATH = Path("RELAY") / "bridge" / "call-active"


def default_pulse_call_flag_path(lifeos_cwd: Path | None = None) -> Path:
    """Return Pulse v10's default ``phoneCallFlagPath`` under ``$LIFEOS_CWD``."""
    base = (lifeos_cwd or default_lifeos_cwd()).expanduser()
    return base / CALL_ACTIVE_REL_PATH


class PulseCallHoldWriter:
    """Atomic file writer conforming to ``CallHoldWriter`` for Pulse v10 ``phoneCallFlagPath``."""

    def __init__(
        self,
        flag_path: Path | None = None,
        *,
        lifeos_cwd: Path | None = None,
        source: str = "gsconnect",
    ) -> None:
        if flag_path is not None:
            self._flag_path = Path(flag_path).expanduser()
        else:
            self._flag_path = default_pulse_call_flag_path(lifeos_cwd)
        self._source = source.strip() or "gsconnect"

    @property
    def flag_path(self) -> Path:
        return self._flag_path

    def is_call_active(self) -> bool:
        try:
            return self._flag_path.is_file()
        except OSError:
            return False

    def set_call_active(self, active: bool, *, call_id: str | None = None) -> bool:
        """Write or unlink Pulse v10's ``call-active`` flag file atomically.

        Returns ``True`` on success and ``False`` if the target directory/mount
        is unavailable or unwritable (fail-safe; never raises ``OSError``).
        """
        if not active:
            try:
                self._flag_path.unlink(missing_ok=True)
                return True
            except OSError as exc:
                log.warning(
                    "Failed to remove Pulse call-active flag %s: %s",
                    self._flag_path,
                    exc,
                )
                return False

        now_dt = datetime.now(timezone.utc)
        epoch_ms = int(time.time() * 1000)
        clean_call_id = call_id.strip() if isinstance(call_id, str) and call_id.strip() else None
        payload = {
            "call_id": clean_call_id,
            "active": True,
            "ts": now_dt.isoformat().replace("+00:00", "Z"),
            "epoch_ms": epoch_ms,
            "source": self._source,
        }
        serialized = json.dumps(payload, separators=(",", ":")) + "\n"

        parent = self._flag_path.parent
        tmp_name: str | None = None
        try:
            parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(prefix=".call-active.", dir=str(parent))
            fd_owned = True
            try:
                with contextlib.suppress(OSError):
                    os.fchmod(fd, 0o600)
                fd_owned = False
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    fh.write(serialized)
                    fh.flush()
                    os.fsync(fh.fileno())
            except Exception:
                if fd_owned:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                raise
            os.replace(tmp_name, self._flag_path)
            tmp_name = None
            return True
        except OSError as exc:
            log.warning(
                "Failed to write Pulse call-active flag %s: %s",
                self._flag_path,
                exc,
            )
            return False
        finally:
            if tmp_name is not None:
                with contextlib.suppress(OSError):
                    os.unlink(tmp_name)


__all__ = [
    "CALL_ACTIVE_REL_PATH",
    "PulseCallHoldWriter",
    "default_pulse_call_flag_path",
]
