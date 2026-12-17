"""In-process event bus for zero-polling SSE push to :22085/ui clients."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any


@dataclass(slots=True, frozen=True)
class UiEvent:
    """Single server-sent event emitted by the gateway."""

    seq: int
    topic: str
    ts: str
    data: dict[str, Any]

    def format_sse(self) -> str:
        payload = json.dumps(
            {
                "seq": self.seq,
                "topic": self.topic,
                "ts": self.ts,
                **self.data,
            },
            default=str,
            separators=(",", ":"),
        )
        return f"id: {self.seq}\nevent: {self.topic}\ndata: {payload}\n\n"


class UiEventBus:
    """Fan-out pub/sub bus pushing gateway state changes to connected SSE clients."""

    def __init__(self, *, max_queue_size: int = 64) -> None:
        self._max_queue_size = max(8, int(max_queue_size))
        self._subscribers: set[asyncio.Queue[UiEvent]] = set()
        self._listeners: list[Callable[[UiEvent], Any]] = []
        self._seq: int = 0
        self._last_ts: str | None = None

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def last_event_ts(self) -> str | None:
        return self._last_ts

    def add_listener(self, callback: Callable[[UiEvent], Any]) -> None:
        """Register an in-process synchronous callback invoked on each published event."""
        self._listeners.append(callback)

    def publish(self, topic: str, data: dict[str, Any] | None = None) -> UiEvent:
        """Publish an event to all active SSE subscribers without blocking."""
        self._seq += 1
        now_iso = datetime.now(timezone.utc).isoformat()
        self._last_ts = now_iso
        event = UiEvent(
            seq=self._seq,
            topic=topic,
            ts=now_iso,
            data=dict(data) if data else {},
        )
        for q in list(self._subscribers):
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:
                pass
        for listener in list(self._listeners):
            try:
                listener(event)
            except Exception:
                pass
        return event

    @asynccontextmanager
    async def subscribe(self) -> AsyncGenerator[asyncio.Queue[UiEvent]]:
        """Register a subscriber queue for the lifetime of an SSE connection."""
        q: asyncio.Queue[UiEvent] = asyncio.Queue(maxsize=self._max_queue_size)
        self._subscribers.add(q)
        try:
            yield q
        finally:
            self._subscribers.discard(q)
