"""Passive asyncio SSE bridge forwarding :21080/v1/events onto Gateway UiEventBus."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Callable
from typing import Any

import httpx

from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

_ALLOWED_EVENT_TYPES = frozenset({"request_done", "health_change"})
_SAFE_META_KEYS = frozenset(
    {
        "seq",
        "event",
        "ts",
        "service",
        "model",
        "agent",
        "status_code",
        "streaming",
        "duration_ms",
        "input_tokens",
        "cached_input_tokens",
        "output_tokens",
        "active_calls",
        "coalesced_count",
        "online",
        "status",
        "expected",
        "online_services",
        "missing",
        "degraded",
    }
)


def router_events_url(router_base_url: str) -> str:
    """Derive `http://127.0.0.1:21080/v1/events` from `config.router_base_url`."""
    root = router_base_url.rstrip("/").removesuffix("/v1")
    return f"{root}/v1/events"


def _sanitize_router_event(event_type: str, raw_data: dict[str, Any]) -> dict[str, Any]:
    """Allowlist metadata-only fields when publishing onto UiEventBus."""
    clean: dict[str, Any] = {"router_event": event_type}
    for key, val in raw_data.items():
        if key in _SAFE_META_KEYS:
            clean[key] = val
    return clean


class InferenceEventBridge:
    """Single passive asyncio SSE subscriber for local-router (:21080/v1/events).

    Sleeps directly on the persistent HTTP SSE stream (zero polling timers when idle)
    and reconnects with bounded exponential backoff on disconnect or router restart.
    """

    def __init__(
        self,
        *,
        router_base_url: str,
        event_bus: UiEventBus,
        initial_backoff_s: float = 1.0,
        max_backoff_s: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
        client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self._events_url = router_events_url(router_base_url)
        self._event_bus = event_bus
        self._initial_backoff_s = max(0.01, float(initial_backoff_s))
        self._max_backoff_s = max(self._initial_backoff_s, float(max_backoff_s))
        self._transport = transport
        self._client_factory = client_factory
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._connected = False
        self._events_forwarded = 0

    @property
    def events_url(self) -> str:
        return self._events_url

    @property
    def connected(self) -> bool:
        return self._connected

    @property
    def events_forwarded(self) -> int:
        return self._events_forwarded

    def _build_client(self) -> httpx.AsyncClient:
        if self._client_factory is not None:
            return self._client_factory()
        timeout = httpx.Timeout(timeout=None, connect=5.0)
        if self._transport is not None:
            return httpx.AsyncClient(transport=self._transport, timeout=timeout)
        return httpx.AsyncClient(timeout=timeout)

    async def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="inference-sse-bridge")

    async def stop(self) -> None:
        self._stop_event.set()
        self._connected = False
        task = self._task
        self._task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _consume_once(self) -> None:
        async with self._build_client() as client:
            async with client.stream(
                "GET",
                self._events_url,
                headers={"Accept": "text/event-stream"},
            ) as resp:
                resp.raise_for_status()
                self._connected = True
                event_name = "message"
                data_lines: list[str] = []

                async for raw_line in resp.aiter_lines():
                    if self._stop_event.is_set():
                        return
                    line = raw_line.rstrip("\r")
                    if line == "":
                        if data_lines:
                            self._dispatch_frame(event_name, "\n".join(data_lines))
                        event_name = "message"
                        data_lines = []
                        continue
                    if line.startswith(":"):
                        continue
                    if line.startswith("event:"):
                        event_name = line[6:].strip() or "message"
                    elif line.startswith("data:"):
                        data_lines.append(line[5:].lstrip())
                if data_lines:
                    self._dispatch_frame(event_name, "\n".join(data_lines))

    def _dispatch_frame(self, event_name: str, data_text: str) -> None:
        try:
            parsed = json.loads(data_text)
        except Exception:
            return
        if not isinstance(parsed, dict):
            return
        eff_event = (
            event_name if event_name != "message" else str(parsed.get("event") or "message").strip()
        )
        if eff_event not in _ALLOWED_EVENT_TYPES:
            return
        clean = _sanitize_router_event(eff_event, parsed)
        self._event_bus.publish("inference", clean)
        self._events_forwarded += 1

    async def _run_loop(self) -> None:
        backoff = self._initial_backoff_s
        while not self._stop_event.is_set():
            try:
                await self._consume_once()
                backoff = self._initial_backoff_s
            except asyncio.CancelledError:
                self._connected = False
                raise
            except Exception as exc:
                self._connected = False
                log.debug(
                    "Inference SSE bridge (%s) disconnected (%s); retrying in %.1fs",
                    self._events_url,
                    exc,
                    backoff,
                )
            else:
                self._connected = False

            if self._stop_event.is_set():
                break
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                break
            except TimeoutError:
                backoff = min(self._max_backoff_s, backoff * 2.0)
