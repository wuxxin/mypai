"""Ephemeral one-off turn telemetry service, schemas, and serialization helpers."""

from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, field_validator

from mypai.gateway.ids import new_call_id, short_handle
from mypai.gateway.schemas import CallerType
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

TurnTelemetryLane = Literal["local", "cloud"]
TurnTelemetryStatus = Literal["running", "done", "error", "cancelled"]

DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS: int = 900
STALE_RUNNING_TELEMETRY_ERROR_SUMMARY = (
    "Reaped stale running turn (process exited without finishing)"
)
CALL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_METADATA_TEXT_LEN = 256

_TURN_TELEMETRY_OPTIONAL_KEYS: tuple[str, ...] = (
    "parent_call_id",
    "caller_type",
    "client_id",
    "lane",
    "runner",
    "model",
    "resolved_model",
    "session_id",
    "title",
    "harness_call",
    "session_size_bytes",
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "cost_usd",
    "duration_ms",
    "error_summary",
    "started_at",
    "finished_at",
)


def _ensure_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _clean_optional_str(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def sanitize_call_id(raw: Any) -> str | None:
    """Validate and return a strict ASCII call_id matching ``^[A-Za-z0-9._:-]{1,128}$``."""
    cleaned = _clean_optional_str(raw)
    if cleaned is None:
        return None
    if not CALL_ID_RE.match(cleaned):
        return None
    return cleaned


class TurnTelemetryUpsertRequest(BaseModel):
    """Payload accepted by ``POST /v1/telemetry/turns``."""

    call_id: str | None = None
    parent_call_id: str | None = None
    source: str = Field(min_length=1)
    caller_type: CallerType | None = None
    client_id: str | None = None
    lane: TurnTelemetryLane | None = None
    runner: str | None = None
    model: str | None = None
    resolved_model: str | None = None
    session_id: str | None = None
    title: str | None = None
    harness_call: str | None = None
    session_size_bytes: int | None = Field(default=None, ge=0)
    status: TurnTelemetryStatus = "running"
    input_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0.0)
    duration_ms: int | None = Field(default=None, ge=0)
    error_summary: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    ttl_days: int = Field(default=7, ge=1, le=90)

    @field_validator(
        "call_id",
        "parent_call_id",
        "caller_type",
        "client_id",
        "runner",
        "model",
        "resolved_model",
        "session_id",
        "title",
        "harness_call",
        "error_summary",
        mode="before",
    )
    @classmethod
    def _strip_optional(cls, v: Any) -> str | None:
        return _clean_optional_str(v)

    @field_validator("source", mode="before")
    @classmethod
    def _check_source(cls, v: Any) -> str:
        if v is None:
            raise ValueError("source is required")
        cleaned = str(v).strip()
        if not cleaned:
            raise ValueError("source must not be empty")
        return cleaned

    @field_validator("metadata", mode="before")
    @classmethod
    def _normalize_metadata(cls, v: Any) -> dict[str, Any]:
        if v is None:
            return {}
        if isinstance(v, dict):
            return dict(v)
        raise ValueError("metadata must be a JSON object")

    @field_validator("call_id", "parent_call_id", mode="after")
    @classmethod
    def _validate_call_ids(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not CALL_ID_RE.match(v):
            raise ValueError("call_id must match ^[A-Za-z0-9._:-]{1,128}$")
        return v

    @field_validator("title", "harness_call", mode="after")
    @classmethod
    def _cap_short_metadata(cls, v: str | None) -> str | None:
        if v is None:
            return None
        return " ".join(v.split())[:_MAX_METADATA_TEXT_LEN] or None

    @field_validator("started_at", "finished_at", mode="after")
    @classmethod
    def _normalize_timestamps(cls, v: datetime | None) -> datetime | None:
        return _ensure_utc(v)


def serialize_turn_telemetry(row: dict[str, Any]) -> dict[str, Any]:
    """Normalize a ``principal_turn_telemetry`` row for JSON/overview responses."""
    out = dict(row)
    call_id = str(out.get("call_id") or "")
    out["call_id"] = call_id
    out["short_id"] = short_handle(call_id) if call_id else ""
    out["source"] = str(out.get("source") or "")
    out["status"] = str(out.get("status") or "running")

    for key in ("started_at", "finished_at", "expires_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)

    meta = out.get("metadata")
    if isinstance(meta, str):
        try:
            parsed = json.loads(meta)
            out["metadata"] = parsed if isinstance(parsed, dict) else {}
        except Exception:
            out["metadata"] = {}
    elif isinstance(meta, dict):
        out["metadata"] = dict(meta)
    else:
        out["metadata"] = {}

    for key in _TURN_TELEMETRY_OPTIONAL_KEYS:
        out.setdefault(key, None)

    return out


def compute_finished_agents(
    turns: list[dict[str, Any]],
    *,
    active_agents: list[dict[str, Any]] | None = None,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Return the most recent *limit* distinct completed/errored sessions/agents, excluding running ones."""
    capped_limit = max(1, min(int(limit), 50))
    running_session_ids: set[str] = set()
    running_sources: set[str] = set()
    running_call_ids: set[str] = set()

    for turn in turns:
        if str(turn.get("status") or "").lower() != "running":
            continue
        cid = _clean_optional_str(turn.get("call_id"))
        if cid:
            running_call_ids.add(cid)
        sid = _clean_optional_str(turn.get("session_id"))
        if sid:
            running_session_ids.add(sid)
        src = _clean_optional_str(turn.get("source"))
        ctype = _clean_optional_str(turn.get("caller_type"))
        if src and (ctype == "session" or src.startswith("session:")):
            running_sources.add(src)

    for agent in active_agents or []:
        st = str(agent.get("status") or "").lower()
        is_running = bool(agent.get("busy")) or st in ("running", "busy", "working")
        if not is_running:
            continue
        sid = _clean_optional_str(agent.get("session_id"))
        if sid:
            running_session_ids.add(sid)
        aid = _clean_optional_str(agent.get("id"))
        if aid:
            running_sources.add(aid)
        src = _clean_optional_str(agent.get("source"))
        if src:
            running_sources.add(src)

    terminal_turns = [
        t for t in turns if str(t.get("status") or "").lower() in ("done", "completed", "error")
    ]
    terminal_turns.sort(
        key=lambda t: str(t.get("finished_at") or t.get("started_at") or ""),
        reverse=True,
    )

    finished: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    for turn in terminal_turns:
        call_id = str(turn.get("call_id") or "")
        source = str(turn.get("source") or "")
        session_id = _clean_optional_str(turn.get("session_id"))
        parent_call_id = _clean_optional_str(turn.get("parent_call_id"))
        caller_type = _clean_optional_str(turn.get("caller_type"))
        is_session = caller_type == "session" or source.startswith("session:")

        if call_id and call_id in running_call_ids:
            continue
        if session_id and session_id in running_session_ids:
            continue
        if is_session and source in running_sources:
            continue

        if session_id:
            dedupe_key = f"session:{session_id}"
            agent_id = session_id
        elif is_session and source:
            dedupe_key = f"src:{source}"
            agent_id = source
        else:
            root_id = parent_call_id or call_id or source
            dedupe_key = f"call:{root_id}"
            agent_id = call_id or source

        if dedupe_key in seen_keys:
            continue
        seen_keys.add(dedupe_key)

        raw_in = turn.get("input_tokens")
        raw_out = turn.get("output_tokens")
        in_tok = int(raw_in) if isinstance(raw_in, (int, float)) else 0
        out_tok = int(raw_out) if isinstance(raw_out, (int, float)) else 0
        raw_status = str(turn.get("status") or "done").lower()
        norm_status = "done" if raw_status == "completed" else raw_status

        finished.append(
            {
                "agent_id": agent_id,
                "source": source,
                "harness_call": turn.get("harness_call"),
                "title": turn.get("title"),
                "session_size_bytes": turn.get("session_size_bytes"),
                "model": turn.get("model"),
                "resolved_model": turn.get("resolved_model"),
                "status": norm_status,
                "duration_ms": turn.get("duration_ms"),
                "finished_at": turn.get("finished_at") or turn.get("started_at"),
                "total_tokens": max(0, in_tok) + max(0, out_tok),
                "cost_usd": turn.get("cost_usd"),
                "call_id": call_id,
            }
        )
        if len(finished) >= capped_limit:
            break

    return finished


class TurnTelemetryService:
    """Service wrapper over ``principal_turn_telemetry`` DB queries and SSE publishing."""

    def __init__(
        self,
        db: GatewayDatabase | None,
        *,
        event_bus: UiEventBus | None = None,
    ) -> None:
        self._db = db
        self._event_bus = event_bus

    async def upsert_turn(self, req: TurnTelemetryUpsertRequest) -> dict[str, Any]:
        if self._db is None or not hasattr(self._db, "upsert_turn_telemetry"):
            raise RuntimeError("Telemetry database not configured")

        call_id = req.call_id or new_call_id()
        row = await self._db.upsert_turn_telemetry(
            call_id=call_id,
            parent_call_id=req.parent_call_id,
            source=req.source,
            caller_type=req.caller_type,
            client_id=req.client_id,
            lane=req.lane,
            runner=req.runner,
            model=req.model,
            resolved_model=req.resolved_model,
            session_id=req.session_id,
            title=req.title,
            harness_call=req.harness_call,
            session_size_bytes=req.session_size_bytes,
            status=req.status,
            input_tokens=req.input_tokens,
            cached_input_tokens=req.cached_input_tokens,
            output_tokens=req.output_tokens,
            cost_usd=req.cost_usd,
            duration_ms=req.duration_ms,
            error_summary=req.error_summary,
            metadata=req.metadata,
            started_at=req.started_at,
            finished_at=req.finished_at,
            ttl_days=req.ttl_days,
        )
        serialized = serialize_turn_telemetry(row)
        if self._event_bus is not None:
            try:
                self._event_bus.publish(
                    "telemetry",
                    {
                        "call_id": serialized["call_id"],
                        "status": serialized["status"],
                        "source": serialized["source"],
                    },
                )
            except Exception:
                log.debug("Failed to publish telemetry SSE event", exc_info=True)
        return serialized

    async def list_turns(
        self,
        *,
        limit: int = 50,
        source: str | None = None,
        parent_call_id: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if self._db is None or not hasattr(self._db, "list_turn_telemetry"):
            return []
        bounded_limit = max(1, min(int(limit), 500))
        rows = await self._db.list_turn_telemetry(
            limit=bounded_limit,
            source=_clean_optional_str(source),
            parent_call_id=_clean_optional_str(parent_call_id),
            since=_ensure_utc(since),
        )
        return [serialize_turn_telemetry(r) for r in rows]

    async def reap_stale_running(
        self,
        *,
        max_age_seconds: int = DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS,
    ) -> int:
        if self._db is None or not hasattr(self._db, "reap_stale_running_turn_telemetry"):
            return 0
        reaped = await self._db.reap_stale_running_turn_telemetry(
            max_age_seconds=max_age_seconds,
        )
        if reaped > 0 and self._event_bus is not None:
            try:
                self._event_bus.publish(
                    "telemetry",
                    {"action": "stale_reap", "reaped": reaped},
                )
            except Exception:
                log.debug("Failed to publish telemetry stale-reap SSE event", exc_info=True)
        return reaped
