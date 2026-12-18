"""4-tier monotonic role policy and per-agent actions[] calculation for peers-mcp."""

from __future__ import annotations

import os
import re
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from mcp.server.mcpserver.exceptions import ToolError

Role = Literal["limited", "peer", "coordinator", "admin"]
VALID_ROLES: tuple[Role, ...] = ("limited", "peer", "coordinator", "admin")

_SAFE_PATH_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
PEER_ADDR_RE = re.compile(r"^(?:pid:)?(\d+)(?:/([A-Za-z0-9_.-]+))?$")
SESSION_ADDR_RE = re.compile(r"^session:([A-Za-z0-9_.-]+)$")
DAGU_ADDR_RE = re.compile(r"^dagu:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/(.+))?$")


def _is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _validate_path_segment(value: str, label: str) -> str:
    """Validate and URL-encode a single path segment, rejecting traversal or special chars."""
    if not _SAFE_PATH_SEGMENT_RE.match(value) or value in (".", ".."):
        raise ToolError(f"Invalid {label}: {value!r}")
    return urllib.parse.quote(value, safe="")


@dataclass(frozen=True)
class PeersPolicy:
    """Explicit 4-tier monotonic role policy for peers-mcp (limited < peer < coordinator < admin)."""

    allowed_cwds: tuple[Path, ...]
    private_root: Path
    home_dir: Path
    role: Role = "limited"

    def is_lifeos_allowed(self) -> bool:
        """Return whether talking to LifeOS / gateway sessions and arbitrary mounted cwds is permitted."""
        return self.role in ("peer", "coordinator", "admin")

    def can_manage_gateway_sessions(self) -> bool:
        """Return whether this caller may gracefully start/stop/abort gateway sessions & Dagu runs."""
        return self.role in ("coordinator", "admin")

    def can_signal_external(self) -> bool:
        """Return whether this caller may send SIGINT/SIGTERM to external OS processes."""
        return self.role == "admin"

    def can_message_cwd(self, peer_cwd: str | None) -> bool:
        """Return whether messaging a peer working in peer_cwd is permitted."""
        if self.is_lifeos_allowed() or not peer_cwd:
            return True
        resolved = Path(peer_cwd).expanduser().resolve()
        return not _is_relative_to(resolved, self.private_root)

    def can_message_peer(self, peer_info: dict[str, Any] | None) -> bool:
        """Fail-closed check for whether messaging a live mesh peer is permitted."""
        if self.is_lifeos_allowed():
            return True
        if peer_info is None:
            return False
        raw_cwd = peer_info.get("cwd") or peer_info.get("project")
        if not isinstance(raw_cwd, str) or not raw_cwd.strip():
            return False
        title = str(peer_info.get("title") or peer_info.get("name") or "")
        resolved = Path(raw_cwd).expanduser().resolve()
        is_lifeos = _is_relative_to(resolved, self.private_root) or ("lifeos" in title.lower())
        if is_lifeos:
            return False
        return any(_is_relative_to(resolved, root) for root in self.allowed_cwds)

    def actions_for_gateway_session(self, *, enabled: bool) -> list[str]:
        """Compute permitted actions[] for a gateway named session (`session:<name>`)."""
        if not enabled:
            return []
        actions: list[str] = []
        if self.can_manage_gateway_sessions():
            actions.extend(["start", "stop", "abort"])
        if self.is_lifeos_allowed():
            actions.append("send")
        return actions

    def actions_for_managed_worker(self, *, status: str) -> list[str]:
        """Compute permitted actions[] for a managed worker owned by this peers-mcp."""
        return (
            ["send", "read_inbox", "abort", "stop"]
            if status != "exited"
            else ["read_inbox", "stop"]
        )

    def actions_for_mesh_peer(self, peer_info: dict[str, Any]) -> list[str]:
        """Compute permitted actions[] for an external live daemon.sock mesh peer."""
        actions: list[str] = []
        if self.can_message_peer(peer_info):
            actions.append("send")
        if self.can_signal_external():
            actions.extend(["abort", "stop"])
        return actions

    def actions_for_workflow(self) -> list[str]:
        """Compute permitted actions[] for a running Dagu workflow LLM step."""
        return ["stop"] if self.can_manage_gateway_sessions() else []

    def actions_for_external_process(self, *, has_pid: bool = True) -> list[str]:
        """Compute permitted actions[] for a non-mesh host process (pulse, antigravity-gui)."""
        return ["stop"] if (has_pid and self.can_signal_external()) else []

    @classmethod
    def load(
        cls,
        *,
        role: Role | None = None,
        home_dir: Path | None = None,
        environ: dict[str, str] | os._Environ[str] | None = None,
    ) -> PeersPolicy:
        env = os.environ if environ is None else environ
        home = (home_dir or Path.home()).resolve()
        private_root = (home / "agent-private").resolve()

        raw_role = (role or env.get("PEERS_ROLE", "")).strip().lower()
        if raw_role in VALID_ROLES:
            resolved_role: Role = raw_role  # type: ignore[assignment]
        else:
            resolved_role = "limited"

        allowed_cwds = ((home / "agent-shared").resolve(),)

        return cls(
            allowed_cwds=allowed_cwds,
            private_root=private_root,
            home_dir=home,
            role=resolved_role,
        )

    def check_cwd(self, raw_cwd: str, *, require_exists: bool = True) -> Path:
        """Validate target cwd against the monotonic role ladder."""
        if not raw_cwd or not raw_cwd.strip():
            raise ToolError("cwd is required")
        resolved = Path(raw_cwd).expanduser().resolve()
        if require_exists and not resolved.is_dir():
            raise ToolError(f"Target cwd does not exist or is not a directory: {resolved}")

        if self.is_lifeos_allowed():
            return resolved

        if _is_relative_to(resolved, self.private_root):
            raise ToolError(
                f"Access denied for role '{self.role}': {resolved} is under {self.private_root}. "
                "Requires --role=peer, coordinator, or admin."
            )

        if any(_is_relative_to(resolved, root) for root in self.allowed_cwds):
            return resolved

        allowed_str = ", ".join(str(r) for r in self.allowed_cwds)
        raise ToolError(
            f"Access denied for role '{self.role}': {resolved} is outside allowed_cwds ({allowed_str})."
        )

    def check_peer_target_cwd(self, peer_cwd: str | None) -> None:
        """Gate messaging an external mesh peer whose cwd is under ~/agent-private."""
        if self.can_message_cwd(peer_cwd):
            return
        resolved = Path(str(peer_cwd)).expanduser().resolve()
        raise ToolError(
            f"Messaging private peer ({resolved}) is blocked for role '{self.role}'. "
            "Requires --role=peer, coordinator, or admin."
        )

    def check_peer_target(self, peer_info: dict[str, Any] | None, *, target: str = "") -> None:
        """Fail-closed gate for messaging an external mesh peer."""
        if self.can_message_peer(peer_info):
            return
        label = target or "peer"
        if peer_info is None:
            raise ToolError(
                f"Messaging unknown peer ({label}) is blocked for role '{self.role}'. "
                "Requires --role=peer, coordinator, or admin."
            )
        raise ToolError(
            f"Messaging peer ({label}) is blocked for role '{self.role}'. "
            "Requires --role=peer, coordinator, or admin."
        )
