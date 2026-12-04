"""Pluggable backend protocols for Phase 3 (Dagu) and Phase 4 (LifeOS RPC chat)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from mypai.gateway.media import StagedAttachment


@dataclass(slots=True)
class ChatTurnInput:
    """Coalesced principal turn delivered to the Phase 4 chat controller."""

    channel: str
    text: str
    attachments: list[StagedAttachment] = field(default_factory=list)
    seed: dict[str, Any] | None = None
    approval_context: dict[str, Any] | None = None


class WorkflowTrigger(Protocol):
    """Protocol for /workflow <name> (Phase 3 Dagu integration)."""

    async def trigger(self, name: str, params: str = "") -> str: ...


class ChatController(Protocol):
    """Protocol for Phase 4 continuous LifeOS RPC chat lifecycle."""

    @property
    def state(self) -> str: ...  # IDLE | WAKING | ACTIVE | RETAINING

    @property
    def is_active(self) -> bool: ...

    @property
    def is_busy(self) -> bool: ...

    def status(self) -> dict[str, Any]: ...

    async def handle_turn(self, turn: ChatTurnInput) -> str | None: ...

    async def steer(self, text: str, attachments: list[StagedAttachment] | None = None) -> None: ...

    async def follow_up(
        self, text: str, attachments: list[StagedAttachment] | None = None
    ) -> None: ...

    async def abort(self) -> bool: ...

    async def close_session(self, reason: str = "manual") -> dict[str, Any]: ...

    async def reset_session(self) -> dict[str, Any]: ...


class StubWorkflowTrigger:
    """Phase 2 placeholder until Phase 3 wires Dagu (:22080)."""

    async def trigger(self, name: str, params: str = "") -> str:
        suffix = f" ({params})" if params else ""
        return f"⚙️ Workflow engine (Dagu, Phase 3) is not enabled yet; cannot run '{name}'{suffix}."


class StubChatController:
    """Phase 2 placeholder until Phase 4 wires on-demand LifeOS omp --mode rpc chat."""

    def __init__(self) -> None:
        self._state = "IDLE"

    @property
    def state(self) -> str:
        return self._state

    @property
    def is_active(self) -> bool:
        return False

    @property
    def is_busy(self) -> bool:
        return False

    def status(self) -> dict[str, Any]:
        return {
            "state": self._state,
            "active": False,
            "busy": False,
            "phase": "phase2-stub",
        }

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        if turn.approval_context:
            ap = turn.approval_context
            return (
                f"ℹ️ [{ap['id']}] remains pending ({ap['title']}). "
                "Interactive LifeOS chat wakes in Phase 4; react 👍/👎 or reply /approve / /deny."
            )
        return (
            "💬 Gateway received your message (Phase 2 deterministic mode; "
            "continuous LifeOS chat wakes in Phase 4). Use /status or /approve."
        )

    async def steer(self, text: str, attachments: list[StagedAttachment] | None = None) -> None:
        return None

    async def follow_up(self, text: str, attachments: list[StagedAttachment] | None = None) -> None:
        return None

    async def abort(self) -> bool:
        return False

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        return {"closed": False, "state": self._state, "reason": reason}

    async def reset_session(self) -> dict[str, Any]:
        return {"reset": True, "state": self._state}
