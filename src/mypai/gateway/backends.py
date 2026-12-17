"""Pluggable backend protocols for Dagu workflows and multi-surface principal chat."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from mypai.gateway.media import StagedAttachment


@dataclass(slots=True)
class ChatTurnInput:
    """Coalesced principal turn delivered to PrincipalChatController."""

    text: str
    source_channel: str = "messenger"
    attachments: list[StagedAttachment] = field(default_factory=list)
    inform_id: str | None = None
    approval_context: dict[str, Any] | None = None
    envelope_ts: int | None = None


class WorkflowTrigger(Protocol):
    """Protocol for /workflow <name> and bidirectional approval gates (Dagu)."""

    async def list_workflows(self) -> str: ...

    async def trigger(
        self,
        name: str,
        params: str = "",
        attachments: list[StagedAttachment] | None = None,
    ) -> str: ...

    async def active_runs(self) -> list[dict[str, Any]]: ...

    async def resolve_step(
        self,
        dag_name: str,
        dag_run_id: str,
        step_name: str,
        *,
        decision: str,
        note: str | None = None,
    ) -> bool: ...

    async def close(self) -> None: ...


class ChatController(Protocol):
    """Protocol for multi-surface principal chat lifecycle."""

    @property
    def state(self) -> str: ...  # idle | waking | active | retaining

    @property
    def is_active(self) -> bool: ...

    @property
    def is_busy(self) -> bool: ...

    @property
    def last_inbound_envelope_ts(self) -> int | None: ...

    def status(self) -> dict[str, Any]: ...

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    def note_outbound_reply(self, text: str, *, source: str = "principal-mcp") -> bool: ...

    async def handle_turn(self, turn: ChatTurnInput) -> str | None: ...

    async def steer(self, text: str, attachments: list[StagedAttachment] | None = None) -> bool: ...

    async def follow_up(
        self, text: str, attachments: list[StagedAttachment] | None = None
    ) -> bool: ...

    async def abort(self) -> bool: ...

    async def close_session(self, reason: str = "manual") -> dict[str, Any]: ...

    async def reset_session(self) -> dict[str, Any]: ...
