"""Single unified Gateway LLM & embedding runner (`GatewayLlmRunner`).

Wraps ``RouterClient`` so every Gateway-originated LLM or embedding call
(``decisions.py`` judges, ``chat_memory.py`` summaries/embeddings/friction,
``AudioIntentRouter``, ingestion classifiers, etc.):
1. Mints a canonical RFC 9562 ``CL-<uuidv7>`` ``call_id`` and inherits any ambient
   ``parent_call_id`` from ``get_current_parent_call_id()``.
2. Sets ``root_session_class = "gateway"``.
3. Propagates ``X-MyPAI-Call-Id`` and ``X-MyPAI-Parent-Call-Id`` to ``local-router``.
4. Writes strictly numeric/metadata rows to Postgres ``principal_turn_telemetry``
   on start, coarse heartbeat (``>= 15s``), and terminal finish — NEVER persisting
   prompt text, thinking, assistant text, or tool payloads to Postgres.
5. Updates the strictly RAM-only ``LiveCallRegistry`` with scrubbed live trace
   previews and registers a real ``asyncio.Task`` abort callback.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import httpx

from mypai.gateway.config import GatewayConfig
from mypai.gateway.live_calls import LiveCallRegistry
from mypai.gateway.rpc_session_base import get_current_parent_call_id
from mypai.gateway.telemetry import (
    TurnTelemetryService,
    TurnTelemetryStatus,
    TurnTelemetryUpsertRequest,
    sanitize_call_id,
)
from mypai.http_clients import (
    RouterClient,
    extract_openai_choice_text,
    extract_openai_usage,
)
from mypai.ids import new_call_id
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

MIN_DB_HEARTBEAT_SECONDS = 15.0


@dataclass(slots=True)
class GatewayLlmResult:
    """Structured result from ``GatewayLlmRunner.chat_completions``."""

    call_id: str
    payload: dict[str, Any]
    text: str
    resolved_model: str
    usage: dict[str, int]
    duration_ms: int


@dataclass(slots=True)
class GatewayEmbeddingResult:
    """Structured result from ``GatewayLlmRunner.embeddings``."""

    call_id: str
    embedding: list[float] | None
    payload: dict[str, Any]
    resolved_model: str
    usage: dict[str, int]
    duration_ms: int


def _extract_reasoning_preview(payload: Mapping[str, Any]) -> str:
    choices = payload.get("choices")
    if not isinstance(choices, list) or not choices:
        return ""
    first = choices[0]
    msg = first.get("message") if isinstance(first, dict) else None
    if not isinstance(msg, dict):
        return ""
    for key in ("reasoning_content", "reasoning", "thinking"):
        val = msg.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return ""


def _safe_numeric_metadata(
    actor: str,
    kind: str,
    extra: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build strictly non-text/metadata dict safe for Postgres ``principal_turn_telemetry``."""
    meta: dict[str, Any] = {
        "actor": actor,
        "kind": kind,
        "last_heartbeat_at": iso_utc(datetime.now(timezone.utc)),
    }
    if extra:
        for k, v in extra.items():
            key = str(k).strip()
            if not key or key in ("thinking", "text_preview", "tools", "live_trace", "prompt"):
                continue
            if isinstance(v, (bool, int, float)) or v is None:
                meta[key] = v
            elif isinstance(v, str):
                meta[key] = v[:128]
    return meta


class GatewayLlmRunner:
    """Unified Gateway-side wrapper over ``RouterClient`` with telemetry + RAM live visibility."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        db: GatewayDatabase | None = None,
        live_calls: LiveCallRegistry | None = None,
        event_bus: UiEventBus | None = None,
        heartbeat_interval_seconds: float = MIN_DB_HEARTBEAT_SECONDS,
    ) -> None:
        self._cfg = config
        self._db = db
        self._event_bus = event_bus
        self._live_calls = live_calls or LiveCallRegistry(event_bus=event_bus)
        self._heartbeat_interval_s = max(
            MIN_DB_HEARTBEAT_SECONDS, float(heartbeat_interval_seconds)
        )

    @property
    def live_calls(self) -> LiveCallRegistry:
        return self._live_calls

    def _telemetry_service(self) -> TurnTelemetryService | None:
        if self._db is None or not hasattr(self._db, "upsert_turn_telemetry"):
            return None
        retention_days = getattr(getattr(self._cfg, "telemetry", None), "retention_days", 30)
        return TurnTelemetryService(
            self._db,
            event_bus=self._event_bus,
            retention_days=retention_days,
        )

    async def _persist_db_turn(
        self,
        *,
        call_id: str,
        parent_call_id: str | None,
        source: str,
        client_id: str,
        model: str,
        resolved_model: str | None,
        title: str | None,
        harness_call: str,
        status: TurnTelemetryStatus,
        started_at: datetime,
        finished_at: datetime | None = None,
        duration_ms: int | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        error_summary: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> None:
        svc = self._telemetry_service()
        if svc is None:
            return
        try:
            await svc.upsert_turn(
                TurnTelemetryUpsertRequest(
                    call_id=call_id,
                    parent_call_id=parent_call_id,
                    root_session_class="gateway",
                    source=source,
                    caller_type="session",
                    client_id=client_id,
                    lane="local",
                    runner="mypai-gateway",
                    model=model,
                    resolved_model=resolved_model or model,
                    title=title,
                    harness_call=harness_call,
                    status=status,
                    input_tokens=input_tokens,
                    cached_input_tokens=cached_input_tokens,
                    output_tokens=output_tokens,
                    duration_ms=duration_ms,
                    error_summary=error_summary[:500] if error_summary else None,
                    metadata=dict(metadata or {}),
                    started_at=started_at,
                    finished_at=finished_at,
                )
            )
        except Exception:
            log.debug("GatewayLlmRunner DB telemetry upsert skipped for %s", call_id, exc_info=True)

    async def _heartbeat_loop(
        self,
        *,
        call_id: str,
        parent_call_id: str | None,
        source: str,
        client_id: str,
        model: str,
        title: str | None,
        harness_call: str,
        started_at: datetime,
        started_mono: float,
        actor: str,
        kind: str,
        extra_meta: Mapping[str, Any] | None,
    ) -> None:
        try:
            while True:
                await asyncio.sleep(self._heartbeat_interval_s)
                dur_ms = max(0, int(round((time.monotonic() - started_mono) * 1000.0)))
                meta = _safe_numeric_metadata(actor, kind, extra_meta)
                await self._persist_db_turn(
                    call_id=call_id,
                    parent_call_id=parent_call_id,
                    source=source,
                    client_id=client_id,
                    model=model,
                    resolved_model=model,
                    title=title,
                    harness_call=harness_call,
                    status="running",
                    started_at=started_at,
                    duration_ms=dur_ms,
                    metadata=meta,
                )
                self._live_calls.upsert(
                    call_id=call_id,
                    status="running",
                    duration_ms=dur_ms,
                )
        except asyncio.CancelledError:
            return

    async def chat_completions(
        self,
        body: Mapping[str, Any],
        *,
        actor: str,
        client_id: str | None = None,
        title: str | None = None,
        parent_call_id: str | None = None,
        call_id: str | None = None,
        timeout: float | None = None,
        http_client: httpx.AsyncClient | None = None,
        headers: Mapping[str, str] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> GatewayLlmResult:
        """Execute ``POST /v1/chat/completions`` via ``RouterClient`` with full telemetry & RAM trace."""
        clean_actor = actor.strip() or "gateway-llm"
        eff_call_id = sanitize_call_id(call_id) or new_call_id()
        eff_parent_id = sanitize_call_id(parent_call_id) or get_current_parent_call_id()
        eff_client_id = (client_id or f"gateway-{clean_actor}").strip() or "mypai"
        source = clean_actor if ":" in clean_actor else f"gateway:{clean_actor}"
        model_req = str(body.get("model") or "chat").strip() or "chat"
        eff_title = (title or clean_actor).strip()[:160]
        harness_call = f"gateway:{clean_actor}"

        started_at = datetime.now(timezone.utc)
        started_iso = iso_utc(started_at) or ""
        t0 = time.monotonic()
        db_meta = _safe_numeric_metadata(clean_actor, "chat_completions", metadata)

        self._live_calls.upsert(
            call_id=eff_call_id,
            parent_call_id=eff_parent_id,
            root_session_class="gateway",
            actor=clean_actor,
            source=source,
            title=eff_title,
            model=model_req,
            lane="local",
            runner="mypai-gateway",
            status="running",
            started_at=started_iso,
        )
        await self._persist_db_turn(
            call_id=eff_call_id,
            parent_call_id=eff_parent_id,
            source=source,
            client_id=eff_client_id,
            model=model_req,
            resolved_model=model_req,
            title=eff_title,
            harness_call=harness_call,
            status="running",
            started_at=started_at,
            metadata=db_meta,
        )

        hb_task = asyncio.create_task(
            self._heartbeat_loop(
                call_id=eff_call_id,
                parent_call_id=eff_parent_id,
                source=source,
                client_id=eff_client_id,
                model=model_req,
                title=eff_title,
                harness_call=harness_call,
                started_at=started_at,
                started_mono=t0,
                actor=clean_actor,
                kind="chat_completions",
                extra_meta=metadata,
            )
        )

        async def _do_call() -> tuple[dict[str, Any], str | None]:
            async with RouterClient(
                base_url=self._cfg.router_base_url,
                client_id=eff_client_id,
                call_id=eff_call_id,
                parent_call_id=eff_parent_id,
                timeout=float(timeout) if timeout is not None else 60.0,
                client=http_client,
            ) as router:
                return await router.chat_completions(
                    body,
                    headers=headers,
                    call_id=eff_call_id,
                    parent_call_id=eff_parent_id,
                    timeout=timeout,
                )

        call_task: asyncio.Task[tuple[dict[str, Any], str | None]] = asyncio.create_task(_do_call())
        self._live_calls.register_abort(eff_call_id, call_task.cancel)

        try:
            if timeout is not None:
                payload, resolved_header = await asyncio.wait_for(call_task, timeout=float(timeout))
            else:
                payload, resolved_header = await call_task
        except asyncio.CancelledError:
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            now_end = datetime.now(timezone.utc)
            self._live_calls.upsert(
                call_id=eff_call_id,
                status="cancelled",
                duration_ms=dur_ms,
                error_summary="Cancelled",
                finished_at=iso_utc(now_end),
            )
            await self._persist_db_turn(
                call_id=eff_call_id,
                parent_call_id=eff_parent_id,
                source=source,
                client_id=eff_client_id,
                model=model_req,
                resolved_model=model_req,
                title=eff_title,
                harness_call=harness_call,
                status="cancelled",
                started_at=started_at,
                finished_at=now_end,
                duration_ms=dur_ms,
                error_summary="Cancelled",
                metadata=db_meta,
            )
            raise
        except Exception as exc:
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            now_end = datetime.now(timezone.utc)
            err_msg = f"{type(exc).__name__}: {exc}"[:500]
            self._live_calls.upsert(
                call_id=eff_call_id,
                status="error",
                duration_ms=dur_ms,
                error_summary=err_msg,
                finished_at=iso_utc(now_end),
            )
            await self._persist_db_turn(
                call_id=eff_call_id,
                parent_call_id=eff_parent_id,
                source=source,
                client_id=eff_client_id,
                model=model_req,
                resolved_model=model_req,
                title=eff_title,
                harness_call=harness_call,
                status="error",
                started_at=started_at,
                finished_at=now_end,
                duration_ms=dur_ms,
                error_summary=err_msg,
                metadata=db_meta,
            )
            raise
        finally:
            self._live_calls.unregister_abort(eff_call_id)
            hb_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await hb_task

        dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        now_end = datetime.now(timezone.utc)
        text = extract_openai_choice_text(payload)
        thinking = _extract_reasoning_preview(payload)
        usage = extract_openai_usage(payload)
        resolved_model = (
            resolved_header or str(payload.get("model") or model_req).strip() or model_req
        )

        self._live_calls.upsert(
            call_id=eff_call_id,
            model=model_req,
            resolved_model=resolved_model,
            thinking=thinking,
            text_preview=text,
            input_tokens=usage["input_tokens"],
            cached_input_tokens=usage["cached_input_tokens"],
            output_tokens=usage["output_tokens"],
            status="done",
            duration_ms=dur_ms,
            finished_at=iso_utc(now_end),
        )
        await self._persist_db_turn(
            call_id=eff_call_id,
            parent_call_id=eff_parent_id,
            source=source,
            client_id=eff_client_id,
            model=model_req,
            resolved_model=resolved_model,
            title=eff_title,
            harness_call=harness_call,
            status="done",
            started_at=started_at,
            finished_at=now_end,
            duration_ms=dur_ms,
            input_tokens=usage["input_tokens"],
            cached_input_tokens=usage["cached_input_tokens"],
            output_tokens=usage["output_tokens"],
            metadata=db_meta,
        )
        return GatewayLlmResult(
            call_id=eff_call_id,
            payload=payload,
            text=text,
            resolved_model=resolved_model,
            usage=usage,
            duration_ms=dur_ms,
        )

    async def embeddings(
        self,
        *,
        text: str,
        model: str | None = None,
        actor: str = "chat_memory:embed",
        client_id: str | None = None,
        title: str | None = None,
        parent_call_id: str | None = None,
        call_id: str | None = None,
        timeout: float = 10.0,
        http_client: httpx.AsyncClient | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> GatewayEmbeddingResult:
        """Execute ``POST /v1/embeddings`` via ``RouterClient`` with telemetry & RAM live trace."""
        clean_actor = actor.strip() or "chat_memory:embed"
        eff_call_id = sanitize_call_id(call_id) or new_call_id()
        eff_parent_id = sanitize_call_id(parent_call_id) or get_current_parent_call_id()
        eff_client_id = (client_id or "mypai").strip() or "mypai"
        source = clean_actor if ":" in clean_actor else f"gateway:{clean_actor}"
        model_req = (model or self._cfg.chat_embedding_model or "embedding").strip()
        eff_title = (title or clean_actor).strip()[:160]
        harness_call = f"gateway:{clean_actor}"

        started_at = datetime.now(timezone.utc)
        started_iso = iso_utc(started_at) or ""
        t0 = time.monotonic()
        db_meta = _safe_numeric_metadata(clean_actor, "embeddings", metadata)

        self._live_calls.upsert(
            call_id=eff_call_id,
            parent_call_id=eff_parent_id,
            root_session_class="gateway",
            actor=clean_actor,
            source=source,
            title=eff_title,
            model=model_req,
            lane="local",
            runner="mypai-gateway",
            status="running",
            started_at=started_iso,
        )
        await self._persist_db_turn(
            call_id=eff_call_id,
            parent_call_id=eff_parent_id,
            source=source,
            client_id=eff_client_id,
            model=model_req,
            resolved_model=model_req,
            title=eff_title,
            harness_call=harness_call,
            status="running",
            started_at=started_at,
            metadata=db_meta,
        )

        async def _do_embed() -> tuple[dict[str, Any], str | None]:
            async with RouterClient(
                base_url=self._cfg.router_base_url,
                client_id=eff_client_id,
                call_id=eff_call_id,
                parent_call_id=eff_parent_id,
                timeout=timeout,
                client=http_client,
            ) as router:
                return await router.embeddings(
                    {"model": model_req, "input": text},
                    call_id=eff_call_id,
                    parent_call_id=eff_parent_id,
                    timeout=timeout,
                )

        embed_task: asyncio.Task[tuple[dict[str, Any], str | None]] = asyncio.create_task(
            _do_embed()
        )
        self._live_calls.register_abort(eff_call_id, embed_task.cancel)
        try:
            payload, resolved_header = await asyncio.wait_for(embed_task, timeout=timeout)
        except asyncio.CancelledError:
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            now_end = datetime.now(timezone.utc)
            self._live_calls.upsert(
                call_id=eff_call_id,
                status="cancelled",
                duration_ms=dur_ms,
                error_summary="Cancelled",
                finished_at=iso_utc(now_end),
            )
            await self._persist_db_turn(
                call_id=eff_call_id,
                parent_call_id=eff_parent_id,
                source=source,
                client_id=eff_client_id,
                model=model_req,
                resolved_model=model_req,
                title=eff_title,
                harness_call=harness_call,
                status="cancelled",
                started_at=started_at,
                finished_at=now_end,
                duration_ms=dur_ms,
                error_summary="Cancelled",
                metadata=db_meta,
            )
            raise
        except Exception as exc:
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            now_end = datetime.now(timezone.utc)
            err_msg = f"{type(exc).__name__}: {exc}"[:500]
            self._live_calls.upsert(
                call_id=eff_call_id,
                status="error",
                duration_ms=dur_ms,
                error_summary=err_msg,
                finished_at=iso_utc(now_end),
            )
            await self._persist_db_turn(
                call_id=eff_call_id,
                parent_call_id=eff_parent_id,
                source=source,
                client_id=eff_client_id,
                model=model_req,
                resolved_model=model_req,
                title=eff_title,
                harness_call=harness_call,
                status="error",
                started_at=started_at,
                finished_at=now_end,
                duration_ms=dur_ms,
                error_summary=err_msg,
                metadata=db_meta,
            )
            raise
        finally:
            self._live_calls.unregister_abort(eff_call_id)

        dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        now_end = datetime.now(timezone.utc)
        usage = extract_openai_usage(payload)
        resolved_model = (
            resolved_header or str(payload.get("model") or model_req).strip() or model_req
        )
        embedding: list[float] | None = None
        data = payload.get("data")
        if isinstance(data, list) and data and isinstance(data[0], dict):
            vec = data[0].get("embedding")
            if isinstance(vec, list) and vec:
                embedding = [float(x) for x in vec]

        self._live_calls.upsert(
            call_id=eff_call_id,
            model=model_req,
            resolved_model=resolved_model,
            input_tokens=usage["input_tokens"],
            cached_input_tokens=usage["cached_input_tokens"],
            output_tokens=usage["output_tokens"],
            status="done",
            duration_ms=dur_ms,
            finished_at=iso_utc(now_end),
        )
        await self._persist_db_turn(
            call_id=eff_call_id,
            parent_call_id=eff_parent_id,
            source=source,
            client_id=eff_client_id,
            model=model_req,
            resolved_model=resolved_model,
            title=eff_title,
            harness_call=harness_call,
            status="done",
            started_at=started_at,
            finished_at=now_end,
            duration_ms=dur_ms,
            input_tokens=usage["input_tokens"],
            cached_input_tokens=usage["cached_input_tokens"],
            output_tokens=usage["output_tokens"],
            metadata=db_meta,
        )
        return GatewayEmbeddingResult(
            call_id=eff_call_id,
            embedding=embedding,
            payload=payload,
            resolved_model=resolved_model,
            usage=usage,
            duration_ms=dur_ms,
        )


__all__ = [
    "MIN_DB_HEARTBEAT_SECONDS",
    "GatewayEmbeddingResult",
    "GatewayLlmResult",
    "GatewayLlmRunner",
]
