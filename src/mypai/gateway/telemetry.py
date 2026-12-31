"""Ephemeral one-off turn telemetry service, schemas, and serialization helpers."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, Literal

from pydantic import BaseModel, Field, field_validator

from mypai.gateway.schemas import (
    TelemetrySummaryRange,
    TelemetrySummaryResponse,
    TelemetryUsageBucket,
)
from mypai.ids import new_call_id, short_handle
from mypai.iso_week import (
    ROLLUP_TIMEZONE_NAME,
    WEEKLY_ROLLUP_RETENTION_WEEKS,
    iso_week_for_date,
    iso_week_for_datetime,
    weekly_retention_cutoff_date,
)
from mypai.pricing import (
    DEFAULT_STALE_AFTER_DAYS,
    PricingConfig,
    is_pricing_stale,
    load_pricing,
    price_tokens,
)
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

TurnTelemetryLane = Literal["local", "cloud"]
TurnTelemetryStatus = Literal["running", "done", "error", "cancelled"]
RootSessionClass = Literal["interactive-terminal", "workflow", "chat", "realtime-audio"]
ROOT_SESSION_CLASSES: tuple[RootSessionClass, ...] = (
    "interactive-terminal",
    "workflow",
    "chat",
    "realtime-audio",
)
TelemetryCallerType = Literal[
    "workflow", "interactive-terminal", "headless-harness", "interactive-gui", "session", "hook"
]

UNREPORTED_MODEL_LABEL = "(unreported)"
_UNREPORTED_MODEL_SENTINELS: frozenset[str] = frozenset(
    {"", "unknown", "none", "null", "n/a", "(unreported)"}
)
_PID_AGENT_RE = re.compile(r"^\d+/(.+)$")
_HOOK_SUFFIX_RE = re.compile(r"(?:\.hook)?\.(?:ts|tsx|js|mjs|cjs|sh|py)$", re.IGNORECASE)

DEFAULT_TURN_TELEMETRY_RETENTION_DAYS: int = 30
DEFAULT_STALE_RUNNING_TELEMETRY_SECONDS: int = 900
DEFAULT_WEEKLY_ROLLUP_WEEKS: int = 12
MAX_WEEKLY_ROLLUP_WEEKS: int = WEEKLY_ROLLUP_RETENTION_WEEKS
TELEMETRY_SUMMARY_RANGES: dict[TelemetrySummaryRange, timedelta] = {
    "24h": timedelta(hours=24),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
}
STALE_RUNNING_TELEMETRY_ERROR_SUMMARY = (
    "Reaped stale running turn (process exited without finishing)"
)
CALL_ID_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_MAX_METADATA_TEXT_LEN = 256

_TURN_TELEMETRY_OPTIONAL_KEYS: tuple[str, ...] = (
    "parent_call_id",
    "root_session_class",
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
    root_session_class: RootSessionClass | None = None
    source: str = Field(min_length=1)
    caller_type: TelemetryCallerType | None = None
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
    ttl_days: int | None = Field(default=None, ge=1, le=365)

    @field_validator(
        "call_id",
        "parent_call_id",
        "root_session_class",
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


class TelemetryPricingMeta(BaseModel):
    """SSOT pricing freshness and unmapped-model diagnostics for ``GET /ui/telemetry/summary``."""

    updated_at: str | None = None
    stale: bool = False
    stale_after_days: int = DEFAULT_STALE_AFTER_DAYS
    unmapped_models: list[str] = Field(default_factory=list)


class TelemetryTotals(BaseModel):
    """Top-level aggregate totals with both actual metered spend and read-time API-equivalent USD."""

    turns: int = Field(default=0, ge=0)
    success_turns: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    api_equiv_usd: float = Field(default=0.0, ge=0.0)
    avg_duration_ms: float | None = Field(default=None, ge=0.0)
    local_turn_ratio: float = Field(default=0.0, ge=0.0, le=1.0)


class TelemetryBreakdownBucket(BaseModel):
    """Flat usage breakdown bucket (``by_lane``, ``by_harness``, ``by_model``, ``by_agent``)."""

    key: str
    label: str
    lane: Literal["local", "cloud", "mixed"] | None = None
    turns: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    api_equiv_usd: float = Field(default=0.0, ge=0.0)
    avg_duration_ms: float | None = Field(default=None, ge=0.0)


class PricedTelemetryUsageBucket(TelemetryUsageBucket):
    """Hierarchical usage bucket enriched with read-time ``api_equiv_usd``."""

    api_equiv_usd: float = Field(default=0.0, ge=0.0)
    children: list[PricedTelemetryUsageBucket] = Field(default_factory=list)  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]


class PricedTelemetrySummaryResponse(TelemetrySummaryResponse):
    """Telemetry summary enriched with ``api_equiv_usd``, flat breakdowns, and ``pricing_meta``."""

    api_equiv_usd: float = Field(default=0.0, ge=0.0)
    buckets: list[PricedTelemetryUsageBucket] = Field(default_factory=list)  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]
    totals: TelemetryTotals = Field(default_factory=TelemetryTotals)
    by_lane: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    by_harness: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    by_model: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    by_agent: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    pricing_meta: TelemetryPricingMeta = Field(default_factory=TelemetryPricingMeta)


def normalize_telemetry_model(raw: Any) -> str:
    """Normalize provider prefixes (``llama.cpp/<m>`` -> ``<m>``) and unreported placeholders."""
    cleaned = _clean_optional_str(raw)
    if cleaned is None:
        return UNREPORTED_MODEL_LABEL
    low = cleaned.lower()
    if low in _UNREPORTED_MODEL_SENTINELS:
        return UNREPORTED_MODEL_LABEL
    if low.startswith("llama.cpp/"):
        leaf = cleaned[len("llama.cpp/") :].strip()
        if not leaf or leaf.lower() in _UNREPORTED_MODEL_SENTINELS:
            return UNREPORTED_MODEL_LABEL
        return leaf
    return cleaned


def _normalize_hook_label(raw: str) -> str:
    leaf = raw.strip().rsplit("/", 1)[-1].strip()
    leaf = _HOOK_SUFFIX_RE.sub("", leaf).strip()
    leaf = re.sub(r"[^A-Za-z0-9._:-]+", "-", leaf).strip("-")
    return leaf or "hook"


def normalize_telemetry_agent(
    raw_agent: Any,
    *,
    caller_type: Any = None,
    runner: Any = None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Collapse ephemeral ``<pid>/omp`` / ``<pid>/claude-shim`` leaves into stable role/hook buckets."""
    cleaned = _clean_optional_str(raw_agent)
    ctype = (_clean_optional_str(caller_type) or "").lower()
    runner_clean = _clean_optional_str(runner)

    meta_hook = None
    if isinstance(metadata, Mapping):
        raw_mh = metadata.get("hook_name") or metadata.get("hook")
        if isinstance(raw_mh, str) and raw_mh.strip():
            meta_hook = _normalize_hook_label(raw_mh)

    if cleaned:
        low = cleaned.lower()
        if low.startswith("hook:"):
            label = _normalize_hook_label(cleaned[5:])
            return f"hook:{label}"
        pid_match = _PID_AGENT_RE.match(cleaned)
        if pid_match:
            role = pid_match.group(1).strip()
            if ctype == "hook":
                return f"hook:{meta_hook or _normalize_hook_label(role)}"
            return role or runner_clean or UNREPORTED_MODEL_LABEL
        if low in _UNREPORTED_MODEL_SENTINELS:
            if ctype == "hook":
                return f"hook:{meta_hook or _normalize_hook_label(runner_clean or 'hook')}"
            return runner_clean or UNREPORTED_MODEL_LABEL
        if ctype == "hook" and not cleaned.startswith(("session:", "workflow:")):
            return f"hook:{meta_hook or _normalize_hook_label(cleaned)}"
        return cleaned

    if ctype == "hook":
        return f"hook:{meta_hook or _normalize_hook_label(runner_clean or 'hook')}"
    return runner_clean or UNREPORTED_MODEL_LABEL


def _normalize_harness(
    harness_call: Any,
    runner: Any,
    caller_type: Any,
) -> tuple[str, str]:
    raw = (
        _clean_optional_str(harness_call)
        or _clean_optional_str(runner)
        or _clean_optional_str(caller_type)
        or UNREPORTED_MODEL_LABEL
    )
    first_tok = raw.split()[0]
    prefix = first_tok.split(":", 1)[0].strip().lower() or UNREPORTED_MODEL_LABEL
    if prefix in ("agy", "antigravity", "agy-call"):
        return "agy", "Antigravity (agy)"
    if prefix == "lifeos":
        return "lifeos", "LifeOS (omp)"
    if prefix in ("omp", "omp-call", "omp-rpc"):
        return "omp", "Oh-My-Pi (omp)"
    if prefix == "claude-shim":
        return "claude-shim", "claude-shim"
    if prefix == "llm-call":
        return "llm-call", "llm-call"
    if prefix in _UNREPORTED_MODEL_SENTINELS:
        return UNREPORTED_MODEL_LABEL, UNREPORTED_MODEL_LABEL
    return prefix, prefix


def _merge_lane(
    existing: Literal["local", "cloud", "mixed"] | None,
    raw_lane: Any,
) -> Literal["local", "cloud", "mixed"] | None:
    cleaned = (_clean_optional_str(raw_lane) or "").lower()
    if cleaned not in ("local", "cloud"):
        return existing
    if existing is None:
        return cleaned
    if existing == cleaned or existing == "mixed":
        return existing
    return "mixed"


def _nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return max(0, int(value))


def _nonneg_float(value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0.0
    return max(0.0, float(value))


def _new_acc(key: str, label: str) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "lane": None,
        "turns": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "api_equiv_usd": 0.0,
        "duration_ms_sum": 0,
        "duration_count": 0,
    }


def _add_to_acc(
    acc: dict[str, Any],
    *,
    lane: Any,
    turns: int,
    in_tok: int,
    cached_tok: int,
    out_tok: int,
    cost_usd: float,
    api_equiv_usd: float,
    dur_sum: int,
    dur_count: int,
) -> None:
    acc["lane"] = _merge_lane(acc["lane"], lane)
    acc["turns"] += turns
    acc["input_tokens"] += in_tok
    acc["cached_input_tokens"] += cached_tok
    acc["output_tokens"] += out_tok
    acc["cost_usd"] += cost_usd
    acc["api_equiv_usd"] += api_equiv_usd
    acc["duration_ms_sum"] += dur_sum
    acc["duration_count"] += dur_count


def _bucket_from_acc(
    acc: dict[str, Any],
    *,
    level: Literal["harness", "model", "agent"],
    children: list[PricedTelemetryUsageBucket] | None = None,
) -> PricedTelemetryUsageBucket:
    total_tokens = int(acc["input_tokens"]) + int(acc["output_tokens"])
    avg_dur = (
        round(float(acc["duration_ms_sum"]) / float(acc["duration_count"]), 2)
        if acc["duration_count"] > 0
        else None
    )
    return PricedTelemetryUsageBucket(
        key=str(acc["key"]),
        label=str(acc["label"]),
        level=level,
        lane=acc["lane"],
        turns=int(acc["turns"]),
        input_tokens=int(acc["input_tokens"]),
        cached_input_tokens=int(acc["cached_input_tokens"]),
        output_tokens=int(acc["output_tokens"]),
        total_tokens=total_tokens,
        cost_usd=round(float(acc["cost_usd"]), 6),
        api_equiv_usd=round(float(acc["api_equiv_usd"]), 6),
        avg_duration_ms=avg_dur,
        children=list(children or []),
    )


def _breakdown_from_acc(acc: dict[str, Any]) -> TelemetryBreakdownBucket:
    total_tokens = int(acc["input_tokens"]) + int(acc["output_tokens"])
    avg_dur = (
        round(float(acc["duration_ms_sum"]) / float(acc["duration_count"]), 2)
        if acc["duration_count"] > 0
        else None
    )
    return TelemetryBreakdownBucket(
        key=str(acc["key"]),
        label=str(acc["label"]),
        lane=acc["lane"],
        turns=int(acc["turns"]),
        input_tokens=int(acc["input_tokens"]),
        cached_input_tokens=int(acc["cached_input_tokens"]),
        output_tokens=int(acc["output_tokens"]),
        total_tokens=total_tokens,
        cost_usd=round(float(acc["cost_usd"]), 6),
        api_equiv_usd=round(float(acc["api_equiv_usd"]), 6),
        avg_duration_ms=avg_dur,
    )


def aggregate_telemetry_summary(
    rows: list[dict[str, Any]],
    *,
    range_key: TelemetrySummaryRange,
    retention_days: int,
    since: datetime,
    is_pre_aggregated: bool = False,
    pricing_config: PricingConfig | None = None,
    today: date | None = None,
) -> PricedTelemetrySummaryResponse:
    """Aggregate raw or SQL-grouped telemetry rows into a priced ``TelemetrySummaryResponse``."""
    cfg = pricing_config if pricing_config is not None else load_pricing()
    stale, _age_days = is_pricing_stale(cfg, today=today)
    unmapped_models_set: set[str] = set()

    total_turns = 0
    success_turns = 0
    local_turns = 0
    total_in = 0
    total_cached = 0
    total_out = 0
    total_cost = 0.0
    total_api_equiv = 0.0
    total_dur_sum = 0
    total_dur_count = 0

    harnesses: dict[str, dict[str, Any]] = {}
    models_by_harness: dict[str, dict[str, dict[str, Any]]] = {}
    agents_by_hm: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    lanes_flat: dict[str, dict[str, Any]] = {}
    models_flat: dict[str, dict[str, Any]] = {}
    agents_flat: dict[str, dict[str, Any]] = {}

    for row in rows:
        if is_pre_aggregated:
            h_key, h_label = _normalize_harness(
                row.get("harness"),
                row.get("runner"),
                row.get("caller_type"),
            )
            model_name = normalize_telemetry_model(row.get("model"))
            agent_name = normalize_telemetry_agent(
                row.get("agent"),
                caller_type=row.get("caller_type"),
                runner=row.get("runner"),
            )
            lane_raw = _clean_optional_str(row.get("lane"))
            turns = _nonneg_int(row.get("turns"))
            succ = _nonneg_int(row.get("success_turns"))
            in_tok = _nonneg_int(row.get("input_tokens"))
            cached_tok = _nonneg_int(row.get("cached_input_tokens"))
            out_tok = _nonneg_int(row.get("output_tokens"))
            cost = _nonneg_float(row.get("cost_usd"))
            dur_sum = _nonneg_int(row.get("duration_ms_sum"))
            dur_count = _nonneg_int(row.get("duration_count"))
        else:
            h_key, h_label = _normalize_harness(
                row.get("harness_call"),
                row.get("runner"),
                row.get("caller_type"),
            )
            raw_model = _clean_optional_str(row.get("resolved_model")) or _clean_optional_str(
                row.get("model")
            )
            model_name = normalize_telemetry_model(raw_model)
            row_meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else None
            agent_name = normalize_telemetry_agent(
                row.get("source"),
                caller_type=row.get("caller_type"),
                runner=row.get("runner"),
                metadata=row_meta,
            )
            lane_raw = _clean_optional_str(row.get("lane"))
            turns = 1
            st_lower = str(row.get("status") or "").strip().lower()
            succ = 1 if st_lower in ("done", "completed") else 0
            in_tok = _nonneg_int(row.get("input_tokens"))
            cached_tok = _nonneg_int(row.get("cached_input_tokens"))
            out_tok = _nonneg_int(row.get("output_tokens"))
            cost = _nonneg_float(row.get("cost_usd"))
            raw_dur = row.get("duration_ms")
            if raw_dur is not None and not isinstance(raw_dur, bool):
                dur_sum = _nonneg_int(raw_dur)
                dur_count = 1
            else:
                dur_sum = 0
                dur_count = 0

        if turns <= 0:
            continue

        lane_low = (lane_raw or "").lower()
        # Local hardware & Antigravity Abo subscription plan have $0.00 actual metered spend;
        # their estimated API equivalent is computed read-time from SSOT config/pricing.yml.
        if lane_low == "local" or h_key == "agy":
            cost = 0.0

        if model_name == UNREPORTED_MODEL_LABEL:
            api_equiv = 0.0
        else:
            valuation = price_tokens(
                lane=lane_low if lane_low in ("local", "cloud") else None,
                model=model_name,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                config=cfg,
            )
            api_equiv = valuation.api_equiv_usd
            if valuation.unmapped:
                unmapped_models_set.add(model_name)

        total_turns += turns
        success_turns += succ
        if lane_low == "local":
            local_turns += turns
        total_in += in_tok
        total_cached += cached_tok
        total_out += out_tok
        total_cost += cost
        total_api_equiv += api_equiv
        total_dur_sum += dur_sum
        total_dur_count += dur_count

        acc_kwargs = {
            "lane": lane_raw,
            "turns": turns,
            "in_tok": in_tok,
            "cached_tok": cached_tok,
            "out_tok": out_tok,
            "cost_usd": cost,
            "api_equiv_usd": api_equiv,
            "dur_sum": dur_sum,
            "dur_count": dur_count,
        }

        h_acc = harnesses.setdefault(h_key, _new_acc(h_key, h_label))
        _add_to_acc(h_acc, **acc_kwargs)

        m_map = models_by_harness.setdefault(h_key, {})
        m_acc = m_map.setdefault(model_name, _new_acc(model_name, model_name))
        _add_to_acc(m_acc, **acc_kwargs)

        a_map = agents_by_hm.setdefault((h_key, model_name), {})
        a_acc = a_map.setdefault(agent_name, _new_acc(agent_name, agent_name))
        _add_to_acc(a_acc, **acc_kwargs)

        lane_bucket_key = lane_low if lane_low in ("local", "cloud") else UNREPORTED_MODEL_LABEL
        l_acc = lanes_flat.setdefault(lane_bucket_key, _new_acc(lane_bucket_key, lane_bucket_key))
        _add_to_acc(l_acc, **acc_kwargs)

        mf_acc = models_flat.setdefault(model_name, _new_acc(model_name, model_name))
        _add_to_acc(mf_acc, **acc_kwargs)

        af_acc = agents_flat.setdefault(agent_name, _new_acc(agent_name, agent_name))
        _add_to_acc(af_acc, **acc_kwargs)

    def _sort_key(bucket: TelemetryUsageBucket | TelemetryBreakdownBucket) -> tuple[int, int, str]:
        return (-bucket.total_tokens, -bucket.turns, bucket.key)

    harness_buckets: list[PricedTelemetryUsageBucket] = []
    for h_key, h_acc in harnesses.items():
        model_buckets: list[PricedTelemetryUsageBucket] = []
        for m_key, m_acc in models_by_harness.get(h_key, {}).items():
            agent_buckets = [
                _bucket_from_acc(a_acc, level="agent")
                for a_acc in agents_by_hm.get((h_key, m_key), {}).values()
            ]
            agent_buckets.sort(key=_sort_key)
            model_buckets.append(_bucket_from_acc(m_acc, level="model", children=agent_buckets))
        model_buckets.sort(key=_sort_key)
        harness_buckets.append(_bucket_from_acc(h_acc, level="harness", children=model_buckets))
    harness_buckets.sort(key=_sort_key)

    by_lane = sorted((_breakdown_from_acc(acc) for acc in lanes_flat.values()), key=_sort_key)
    by_harness = sorted((_breakdown_from_acc(acc) for acc in harnesses.values()), key=_sort_key)
    by_model = sorted((_breakdown_from_acc(acc) for acc in models_flat.values()), key=_sort_key)
    by_agent = sorted((_breakdown_from_acc(acc) for acc in agents_flat.values()), key=_sort_key)

    avg_duration_ms = (
        round(float(total_dur_sum) / float(total_dur_count), 2) if total_dur_count > 0 else None
    )
    local_ratio = round(float(local_turns) / float(total_turns), 4) if total_turns > 0 else 0.0
    rounded_cost = round(total_cost, 6)
    rounded_api_equiv = round(total_api_equiv, 6)

    totals = TelemetryTotals(
        turns=total_turns,
        success_turns=success_turns,
        input_tokens=total_in,
        cached_input_tokens=total_cached,
        output_tokens=total_out,
        total_tokens=total_in + total_out,
        cost_usd=rounded_cost,
        api_equiv_usd=rounded_api_equiv,
        avg_duration_ms=avg_duration_ms,
        local_turn_ratio=local_ratio,
    )
    pricing_meta = TelemetryPricingMeta(
        updated_at=cfg.updated_at,
        stale=stale,
        stale_after_days=cfg.stale_after_days,
        unmapped_models=sorted(unmapped_models_set),
    )

    return PricedTelemetrySummaryResponse(
        range=range_key,
        retention_days=max(1, min(int(retention_days), 365)),
        since=iso_utc(since),
        turns=total_turns,
        success_turns=success_turns,
        input_tokens=total_in,
        cached_input_tokens=total_cached,
        output_tokens=total_out,
        total_tokens=total_in + total_out,
        cost_usd=rounded_cost,
        api_equiv_usd=rounded_api_equiv,
        avg_duration_ms=avg_duration_ms,
        local_turn_ratio=local_ratio,
        buckets=harness_buckets,
        totals=totals,
        by_lane=by_lane,
        by_harness=by_harness,
        by_model=by_model,
        by_agent=by_agent,
        pricing_meta=pricing_meta,
    )


_TELEMETRY_SUMMARY_SQL = """
SELECT
    COALESCE(NULLIF(TRIM(harness_call), ''), NULLIF(TRIM(runner), ''), NULLIF(TRIM(caller_type), ''), '(unreported)') AS harness,
    COALESCE(NULLIF(TRIM(resolved_model), ''), NULLIF(TRIM(model), ''), '(unreported)') AS model,
    COALESCE(NULLIF(TRIM(source), ''), '(unreported)') AS agent,
    COALESCE(NULLIF(TRIM(lane), ''), '(unreported)') AS lane,
    COALESCE(NULLIF(TRIM(caller_type), ''), '') AS caller_type,
    COUNT(*)::bigint AS turns,
    COUNT(*) FILTER (WHERE status IN ('done', 'completed'))::bigint AS success_turns,
    COALESCE(SUM(GREATEST(COALESCE(input_tokens, 0), 0)), 0)::bigint AS input_tokens,
    COALESCE(SUM(GREATEST(COALESCE(cached_input_tokens, 0), 0)), 0)::bigint AS cached_input_tokens,
    COALESCE(SUM(GREATEST(COALESCE(output_tokens, 0), 0)), 0)::bigint AS output_tokens,
    COALESCE(SUM(CASE WHEN LOWER(COALESCE(lane, '')) = 'local' THEN 0 ELSE GREATEST(COALESCE(cost_usd, 0), 0) END), 0)::double precision AS cost_usd,
    COALESCE(SUM(GREATEST(COALESCE(duration_ms, 0), 0)) FILTER (WHERE duration_ms IS NOT NULL), 0)::bigint AS duration_ms_sum,
    COUNT(*) FILTER (WHERE duration_ms IS NOT NULL)::bigint AS duration_count
FROM principal_turn_telemetry
WHERE expires_at > now()
  AND started_at >= $1::timestamptz
GROUP BY 1, 2, 3, 4, 5
"""

_WEEKLY_RAW_TURNS_SQL = """
SELECT
    started_at,
    lane,
    harness_call,
    runner,
    caller_type,
    model,
    resolved_model,
    source,
    status,
    input_tokens,
    cached_input_tokens,
    output_tokens,
    cost_usd,
    duration_ms,
    error_summary,
    metadata
FROM principal_turn_telemetry
WHERE started_at >= $1::timestamptz
"""

_WEEKLY_ACTIVITY_APPROVALS_SQL = """
SELECT created_at, resolved_at
FROM principal_approvals
WHERE created_at >= $1::timestamptz
   OR (resolved_at IS NOT NULL AND resolved_at >= $1::timestamptz)
"""

_WEEKLY_ACTIVITY_ASKS_SQL = """
SELECT created_at, resolved_at
FROM principal_asks
WHERE created_at >= $1::timestamptz
   OR (resolved_at IS NOT NULL AND resolved_at >= $1::timestamptz)
"""

_WEEKLY_ACTIVITY_INFORMS_SQL = """
SELECT created_at
FROM principal_informs
WHERE created_at >= $1::timestamptz
"""

_WEEKLY_ACTIVITY_BOARD_SQL = """
SELECT created_at, updated_at, status
FROM board_cards
WHERE created_at >= $1::timestamptz
   OR (status = 'done' AND updated_at >= $1::timestamptz)
"""

_WEEKLY_ACTIVITY_CHAT_TURNS_SQL = """
SELECT created_at, source_channel
FROM principal_chat_turns
WHERE created_at >= $1::timestamptz
"""

_WEEKLY_ACTIVITY_SIGNAL_IN_SQL = """
SELECT received_at
FROM principal_inbound_dedup
WHERE channel IN ('signal', 'messenger')
  AND received_at >= $1::timestamptz
"""

_WEEKLY_ACTIVITY_SIGNAL_OUT_SQL = """
SELECT created_at
FROM principal_outbound_dedup
WHERE channel IN ('signal', 'messenger')
  AND created_at >= $1::timestamptz
"""


def _coerce_datetime_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return _ensure_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
            return _ensure_utc(parsed)
        except ValueError:
            try:
                parsed_date = date.fromisoformat(text[:10])
                return datetime(
                    parsed_date.year, parsed_date.month, parsed_date.day, tzinfo=timezone.utc
                )
            except ValueError:
                return None
    return None


def _coerce_iso_date(value: Any) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None
    return None


def _is_timeout_turn(row: Mapping[str, Any]) -> bool:
    status = str(row.get("status") or "").strip().lower()
    if status == "timeout":
        return True
    err_text = str(row.get("error_summary") or "").strip().lower()
    if any(tok in err_text for tok in ("timeout", "timed out", "504", "stalled")):
        return True
    meta = row.get("metadata")
    if isinstance(meta, str):
        try:
            parsed = json.loads(meta)
            meta = parsed if isinstance(parsed, Mapping) else None
        except Exception:
            meta = None
    if isinstance(meta, Mapping):
        if bool(meta.get("timeout")):
            return True
        reason = str(meta.get("reason") or meta.get("stop_reason") or "").strip().lower()
        if "timeout" in reason or "stall" in reason:
            return True
    return False


def _normalize_rollup_lane(raw: Any) -> Literal["local", "cloud", "unknown"]:
    cleaned = (_clean_optional_str(raw) or "").lower()
    if cleaned == "local":
        return "local"
    if cleaned == "cloud":
        return "cloud"
    return "unknown"


def _normalize_rollup_chat_surface(raw: Any) -> Literal["webui", "gnome-webview", "signal"]:
    cleaned = (_clean_optional_str(raw) or "").lower()
    if cleaned in ("gnome-webview", "gnome_webview", "dropdown"):
        return "gnome-webview"
    if cleaned in ("signal", "messenger"):
        return "signal"
    return "webui"


def _compute_cache_hit_pct(input_tokens: int, cached_input_tokens: int) -> float:
    if input_tokens <= 0:
        return 0.0
    bounded_cached = min(max(0, cached_input_tokens), input_tokens)
    return round((float(bounded_cached) / float(input_tokens)) * 100.0, 2)


def _harness_label_for_key(key: str) -> str:
    low = key.strip().lower()
    if low == "agy":
        return "Antigravity (agy)"
    if low == "lifeos":
        return "LifeOS (omp)"
    if low == "omp":
        return "Oh-My-Pi (omp)"
    return key


def build_weekly_telemetry_rollup_rows(
    turns: Sequence[Mapping[str, Any]],
    *,
    now: datetime | None = None,
    retention_weeks: int = WEEKLY_ROLLUP_RETENTION_WEEKS,
    pricing_config: PricingConfig | None = None,
) -> list[dict[str, Any]]:
    """Aggregate raw turn telemetry rows into ISO-week (Mo-So, Europe/Berlin) rollup upsert payloads."""
    cfg = pricing_config if pricing_config is not None else load_pricing()
    cutoff = weekly_retention_cutoff_date(now, retention_weeks=retention_weeks)

    buckets: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    for row in turns:
        started = _coerce_datetime_utc(row.get("started_at") or row.get("finished_at"))
        if started is None:
            continue
        win = iso_week_for_datetime(started)
        if win.week_start < cutoff:
            continue

        lane = _normalize_rollup_lane(row.get("lane"))
        h_key, _h_label = _normalize_harness(
            row.get("harness_call") or row.get("harness"),
            row.get("runner"),
            row.get("caller_type"),
        )
        harness = "unknown" if h_key == UNREPORTED_MODEL_LABEL else h_key

        raw_model = _clean_optional_str(row.get("resolved_model")) or _clean_optional_str(
            row.get("model")
        )
        model_name = normalize_telemetry_model(raw_model)

        raw_meta = row.get("metadata")
        row_meta: Mapping[str, Any] | None = None
        if isinstance(raw_meta, Mapping):
            row_meta = raw_meta
        elif isinstance(raw_meta, str):
            try:
                parsed_meta = json.loads(raw_meta)
                if isinstance(parsed_meta, Mapping):
                    row_meta = parsed_meta
            except Exception:
                row_meta = None
        agent_name = normalize_telemetry_agent(
            row.get("source") or row.get("agent"),
            caller_type=row.get("caller_type"),
            runner=row.get("runner"),
            metadata=row_meta,
        )
        if agent_name == UNREPORTED_MODEL_LABEL:
            agent_name = "unknown"

        in_tok = _nonneg_int(row.get("input_tokens"))
        cached_tok = _nonneg_int(row.get("cached_input_tokens"))
        out_tok = _nonneg_int(row.get("output_tokens"))
        cost = _nonneg_float(row.get("cost_usd"))
        if lane == "local" or harness == "agy":
            cost = 0.0

        if model_name == UNREPORTED_MODEL_LABEL:
            api_equiv = 0.0
        else:
            valuation = price_tokens(
                lane=lane if lane in ("local", "cloud") else None,
                model=model_name,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                config=cfg,
            )
            api_equiv = valuation.api_equiv_usd

        dur_ms = _nonneg_int(row.get("duration_ms"))
        st = str(row.get("status") or "").strip().lower()
        done_inc = 1 if st in ("done", "completed") else 0
        cancelled_inc = 1 if st in ("cancelled", "canceled") else 0
        timeout_inc = 1 if (st == "timeout" or (st == "error" and _is_timeout_turn(row))) else 0
        error_inc = 1 if (st == "error" and timeout_inc == 0) else 0

        key = (win.iso_week, lane, harness, model_name, agent_name)
        acc: dict[str, Any] | None = buckets.get(key)
        if acc is None:
            new_acc: dict[str, Any] = {
                "iso_week": win.iso_week,
                "week_start": win.week_start,
                "week_end": win.week_end,
                "timezone_name": ROLLUP_TIMEZONE_NAME,
                "lane": lane,
                "harness": harness,
                "model": model_name,
                "agent": agent_name,
                "turns": 0,
                "done_turns": 0,
                "error_turns": 0,
                "timeout_turns": 0,
                "cancelled_turns": 0,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "api_equiv_usd": 0.0,
                "total_duration_ms": 0,
            }
            buckets[key] = new_acc
            acc = new_acc

        acc["turns"] += 1
        acc["done_turns"] += done_inc
        acc["error_turns"] += error_inc
        acc["timeout_turns"] += timeout_inc
        acc["cancelled_turns"] += cancelled_inc
        acc["input_tokens"] += in_tok
        acc["cached_input_tokens"] += cached_tok
        acc["output_tokens"] += out_tok
        acc["cost_usd"] += cost
        acc["api_equiv_usd"] += api_equiv
        acc["total_duration_ms"] += dur_ms

    rows_out = list(buckets.values())
    for item in rows_out:
        item["cost_usd"] = round(float(item["cost_usd"]), 6)
        item["api_equiv_usd"] = round(float(item["api_equiv_usd"]), 6)
    rows_out.sort(key=lambda r: (r["week_start"], r["lane"], r["harness"], r["model"], r["agent"]))
    return rows_out


def build_weekly_activity_rollup_rows(
    *,
    approvals: Sequence[Mapping[str, Any]] = (),
    asks: Sequence[Mapping[str, Any]] = (),
    informs: Sequence[Mapping[str, Any]] = (),
    board_cards: Sequence[Mapping[str, Any]] = (),
    chat_turns: Sequence[Mapping[str, Any]] = (),
    signal_in: Sequence[Mapping[str, Any]] = (),
    signal_out: Sequence[Mapping[str, Any]] = (),
    now: datetime | None = None,
    retention_weeks: int = WEEKLY_ROLLUP_RETENTION_WEEKS,
) -> list[dict[str, Any]]:
    """Aggregate gateway operational events into ISO-week (Mo-So, Europe/Berlin) activity rows."""
    cutoff = weekly_retention_cutoff_date(now, retention_weeks=retention_weeks)
    by_week: dict[str, dict[str, Any]] = {}

    def _bucket_for_ts(ts_val: Any) -> dict[str, Any] | None:
        dt_val = _coerce_datetime_utc(ts_val)
        if dt_val is None:
            return None
        win = iso_week_for_datetime(dt_val)
        if win.week_start < cutoff:
            return None
        acc = by_week.get(win.iso_week)
        if acc is None:
            acc = {
                "iso_week": win.iso_week,
                "week_start": win.week_start,
                "week_end": win.week_end,
                "timezone_name": ROLLUP_TIMEZONE_NAME,
                "approvals_created": 0,
                "approvals_resolved": 0,
                "asks_created": 0,
                "asks_resolved": 0,
                "informs_created": 0,
                "board_cards_created": 0,
                "board_cards_shipped": 0,
                "chat_turns_webui": 0,
                "chat_turns_gnome_webview": 0,
                "chat_turns_signal": 0,
                "signal_messages_in": 0,
                "signal_messages_out": 0,
            }
            by_week[win.iso_week] = acc
        return acc

    for item in approvals:
        b_created = _bucket_for_ts(item.get("created_at"))
        if b_created is not None:
            b_created["approvals_created"] += 1
        b_resolved = _bucket_for_ts(item.get("resolved_at"))
        if b_resolved is not None:
            b_resolved["approvals_resolved"] += 1

    for item in asks:
        b_created = _bucket_for_ts(item.get("created_at"))
        if b_created is not None:
            b_created["asks_created"] += 1
        b_resolved = _bucket_for_ts(item.get("resolved_at"))
        if b_resolved is not None:
            b_resolved["asks_resolved"] += 1

    for item in informs:
        b_created = _bucket_for_ts(item.get("created_at"))
        if b_created is not None:
            b_created["informs_created"] += 1

    for item in board_cards:
        b_created = _bucket_for_ts(item.get("created_at"))
        if b_created is not None:
            b_created["board_cards_created"] += 1
        status = str(item.get("status") or "").strip().lower()
        if status == "done":
            b_shipped = _bucket_for_ts(item.get("updated_at") or item.get("created_at"))
            if b_shipped is not None:
                b_shipped["board_cards_shipped"] += 1

    for item in chat_turns:
        b_turn = _bucket_for_ts(item.get("created_at"))
        if b_turn is None:
            continue
        surface = _normalize_rollup_chat_surface(item.get("source_channel") or item.get("channel"))
        if surface == "gnome-webview":
            b_turn["chat_turns_gnome_webview"] += 1
        elif surface == "signal":
            b_turn["chat_turns_signal"] += 1
        else:
            b_turn["chat_turns_webui"] += 1

    for item in signal_in:
        b_in = _bucket_for_ts(item.get("received_at") or item.get("created_at"))
        if b_in is not None:
            b_in["signal_messages_in"] += 1

    for item in signal_out:
        b_out = _bucket_for_ts(item.get("created_at"))
        if b_out is not None:
            b_out["signal_messages_out"] += 1

    rows_out = list(by_week.values())
    rows_out.sort(key=lambda r: r["week_start"])
    return rows_out


def _new_weekly_breakdown_acc(key: str, label: str) -> dict[str, Any]:
    return {
        "key": key,
        "label": label,
        "lane": None,
        "turns": 0,
        "done_turns": 0,
        "error_turns": 0,
        "timeout_turns": 0,
        "cancelled_turns": 0,
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "api_equiv_usd": 0.0,
        "total_duration_ms": 0,
    }


def _add_weekly_row_to_acc(acc: dict[str, Any], row: Mapping[str, Any]) -> None:
    acc["lane"] = _merge_lane(acc["lane"], row.get("lane"))
    acc["turns"] += _nonneg_int(row.get("turns"))
    acc["done_turns"] += _nonneg_int(row.get("done_turns"))
    acc["error_turns"] += _nonneg_int(row.get("error_turns"))
    acc["timeout_turns"] += _nonneg_int(row.get("timeout_turns"))
    acc["cancelled_turns"] += _nonneg_int(row.get("cancelled_turns"))
    acc["input_tokens"] += _nonneg_int(row.get("input_tokens"))
    acc["cached_input_tokens"] += _nonneg_int(row.get("cached_input_tokens"))
    acc["output_tokens"] += _nonneg_int(row.get("output_tokens"))
    acc["cost_usd"] += _nonneg_float(row.get("cost_usd"))
    acc["api_equiv_usd"] += _nonneg_float(row.get("api_equiv_usd"))
    acc["total_duration_ms"] += _nonneg_int(row.get("total_duration_ms"))


def _finalize_weekly_breakdown_acc(
    acc: dict[str, Any], *, include_identity: bool = True
) -> dict[str, Any]:
    turns = int(acc["turns"])
    in_tok = int(acc["input_tokens"])
    cached_tok = int(acc["cached_input_tokens"])
    out_tok = int(acc["output_tokens"])
    total_dur = int(acc["total_duration_ms"])
    avg_dur = round(float(total_dur) / float(turns), 2) if turns > 0 and total_dur > 0 else None
    payload: dict[str, Any] = {
        "turns": turns,
        "done_turns": int(acc["done_turns"]),
        "error_turns": int(acc["error_turns"]),
        "timeout_turns": int(acc["timeout_turns"]),
        "cancelled_turns": int(acc["cancelled_turns"]),
        "input_tokens": in_tok,
        "cached_input_tokens": cached_tok,
        "output_tokens": out_tok,
        "total_tokens": in_tok + out_tok,
        "cache_hit_pct": _compute_cache_hit_pct(in_tok, cached_tok),
        "cost_usd": round(float(acc["cost_usd"]), 6),
        "api_equiv_usd": round(float(acc["api_equiv_usd"]), 6),
        "total_duration_ms": total_dur,
        "avg_duration_ms": avg_dur,
    }
    if include_identity:
        return {
            "key": str(acc["key"]),
            "label": str(acc["label"]),
            "lane": acc["lane"],
            **payload,
        }
    return payload


def _empty_weekly_activity() -> dict[str, int]:
    return {
        "approvals_created": 0,
        "approvals_resolved": 0,
        "asks_created": 0,
        "asks_resolved": 0,
        "informs_created": 0,
        "board_cards_created": 0,
        "board_cards_shipped": 0,
        "chat_turns_webui": 0,
        "chat_turns_gnome_webview": 0,
        "chat_turns_signal": 0,
        "signal_messages_in": 0,
        "signal_messages_out": 0,
    }


def aggregate_weekly_gateway_buckets(
    telemetry_rows: Sequence[Mapping[str, Any]],
    activity_rows: Sequence[Mapping[str, Any]],
    *,
    weeks: int = DEFAULT_WEEKLY_ROLLUP_WEEKS,
) -> list[dict[str, Any]]:
    """Combine persisted weekly telemetry & activity rollup rows into structured ISO-week buckets."""
    clamped = max(1, min(int(weeks), MAX_WEEKLY_ROLLUP_WEEKS))

    week_meta: dict[str, tuple[date, date, str]] = {}
    telemetry_by_week: dict[str, list[Mapping[str, Any]]] = {}
    activity_by_week: dict[str, dict[str, int]] = {}

    def _register_week(row: Mapping[str, Any]) -> str | None:
        wk = _clean_optional_str(row.get("iso_week"))
        if not wk:
            return None
        ws = _coerce_iso_date(row.get("week_start"))
        we = _coerce_iso_date(row.get("week_end"))
        if ws is None:
            return None
        if we is None:
            win = iso_week_for_date(ws)
            ws, we = win.week_start, win.week_end
        tz_name = _clean_optional_str(row.get("timezone")) or ROLLUP_TIMEZONE_NAME
        week_meta.setdefault(wk, (ws, we, tz_name))
        return wk

    for row in telemetry_rows:
        wk = _register_week(row)
        if wk is None:
            continue
        telemetry_by_week.setdefault(wk, []).append(row)

    for row in activity_rows:
        wk = _register_week(row)
        if wk is None:
            continue
        act = _empty_weekly_activity()
        for field_name in act:
            act[field_name] = _nonneg_int(row.get(field_name))
        activity_by_week[wk] = act

    # Keep the latest `clamped` ISO weeks, returned chronologically (oldest -> newest)
    ordered_weeks = sorted(week_meta.items(), key=lambda kv: (kv[1][0], kv[0]))
    if len(ordered_weeks) > clamped:
        ordered_weeks = ordered_weeks[-clamped:]

    def _sort_breakdown(item: dict[str, Any]) -> tuple[int, int, str]:
        return (-int(item["total_tokens"]), -int(item["turns"]), str(item["key"]))

    result: list[dict[str, Any]] = []
    for wk, (ws, we, tz_name) in ordered_weeks:
        rows_for_wk = telemetry_by_week.get(wk, [])
        totals_acc = _new_weekly_breakdown_acc("totals", "Totals")
        lanes_acc: dict[str, dict[str, Any]] = {}
        harnesses_acc: dict[str, dict[str, Any]] = {}
        models_acc: dict[str, dict[str, Any]] = {}
        agents_acc: dict[str, dict[str, Any]] = {}

        for r in rows_for_wk:
            _add_weekly_row_to_acc(totals_acc, r)

            lane_key = _normalize_rollup_lane(r.get("lane"))
            l_acc = lanes_acc.setdefault(lane_key, _new_weekly_breakdown_acc(lane_key, lane_key))
            _add_weekly_row_to_acc(l_acc, r)

            h_key = _clean_optional_str(r.get("harness")) or "unknown"
            h_acc = harnesses_acc.setdefault(
                h_key, _new_weekly_breakdown_acc(h_key, _harness_label_for_key(h_key))
            )
            _add_weekly_row_to_acc(h_acc, r)

            m_key = _clean_optional_str(r.get("model")) or UNREPORTED_MODEL_LABEL
            m_acc = models_acc.setdefault(m_key, _new_weekly_breakdown_acc(m_key, m_key))
            _add_weekly_row_to_acc(m_acc, r)

            a_key = _clean_optional_str(r.get("agent")) or "unknown"
            a_acc = agents_acc.setdefault(a_key, _new_weekly_breakdown_acc(a_key, a_key))
            _add_weekly_row_to_acc(a_acc, r)

        result.append(
            {
                "iso_week": wk,
                "week_start": ws.isoformat(),
                "week_end": we.isoformat(),
                "timezone": tz_name,
                "totals": _finalize_weekly_breakdown_acc(totals_acc, include_identity=False),
                "by_lane": sorted(
                    (_finalize_weekly_breakdown_acc(a) for a in lanes_acc.values()),
                    key=_sort_breakdown,
                ),
                "by_harness": sorted(
                    (_finalize_weekly_breakdown_acc(a) for a in harnesses_acc.values()),
                    key=_sort_breakdown,
                ),
                "by_model": sorted(
                    (_finalize_weekly_breakdown_acc(a) for a in models_acc.values()),
                    key=_sort_breakdown,
                ),
                "by_agent": sorted(
                    (_finalize_weekly_breakdown_acc(a) for a in agents_acc.values()),
                    key=_sort_breakdown,
                ),
                "activity": activity_by_week.get(wk, _empty_weekly_activity()),
            }
        )

    return result


class TurnTelemetryService:
    """Service wrapper over ``principal_turn_telemetry`` DB queries and SSE publishing."""

    def __init__(
        self,
        db: GatewayDatabase | None,
        *,
        event_bus: UiEventBus | None = None,
        retention_days: int = DEFAULT_TURN_TELEMETRY_RETENTION_DAYS,
        pricing_config: PricingConfig | None = None,
    ) -> None:
        self._db = db
        self._event_bus = event_bus
        self._retention_days = max(1, min(int(retention_days), 365))
        self._pricing_config = pricing_config

    @property
    def retention_days(self) -> int:
        return self._retention_days

    async def upsert_turn(self, req: TurnTelemetryUpsertRequest) -> dict[str, Any]:
        if self._db is None or not hasattr(self._db, "upsert_turn_telemetry"):
            raise RuntimeError("Telemetry database not configured")

        call_id = req.call_id or new_call_id()
        eff_ttl_days = req.ttl_days if req.ttl_days is not None else self._retention_days
        row = await self._db.upsert_turn_telemetry(
            call_id=call_id,
            parent_call_id=req.parent_call_id,
            root_session_class=req.root_session_class,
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
            ttl_days=eff_ttl_days,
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

    async def summarize_turns(
        self,
        *,
        range_key: str = "7d",
        now: datetime | None = None,
        pricing_config: PricingConfig | None = None,
    ) -> PricedTelemetrySummaryResponse:
        """Aggregate turn telemetry into priced buckets & breakdowns for an allowlisted range."""
        cleaned_range = range_key.strip().lower()
        if cleaned_range not in TELEMETRY_SUMMARY_RANGES:
            raise ValueError(
                f"Invalid telemetry summary range {range_key!r}; expected one of: 24h, 7d, 30d"
            )
        typed_range: TelemetrySummaryRange = (
            "24h" if cleaned_range == "24h" else ("30d" if cleaned_range == "30d" else "7d")
        )
        cur = _ensure_utc(now) or datetime.now(timezone.utc)
        since = cur - TELEMETRY_SUMMARY_RANGES[typed_range]
        eff_pricing = pricing_config if pricing_config is not None else self._pricing_config
        today_ref = cur.date()

        if self._db is None:
            return aggregate_telemetry_summary(
                [],
                range_key=typed_range,
                retention_days=self._retention_days,
                since=since,
                pricing_config=eff_pricing,
                today=today_ref,
            )

        # Prefer parameterized SQL aggregation directly over Postgres pool when available
        pool = getattr(self._db, "pool", None)
        fetch_fn = getattr(pool, "fetch", None)
        if callable(fetch_fn):
            sql_rows = await fetch_fn(_TELEMETRY_SUMMARY_SQL, since)
            return aggregate_telemetry_summary(
                [dict(r) for r in sql_rows],
                range_key=typed_range,
                retention_days=self._retention_days,
                since=since,
                is_pre_aggregated=True,
                pricing_config=eff_pricing,
                today=today_ref,
            )

        # Fallback for in-memory stub DBs in unit tests implementing list_turn_telemetry
        if hasattr(self._db, "list_turn_telemetry"):
            raw_rows = await self._db.list_turn_telemetry(limit=500, since=since)
            return aggregate_telemetry_summary(
                [dict(r) for r in raw_rows],
                range_key=typed_range,
                retention_days=self._retention_days,
                since=since,
                is_pre_aggregated=False,
                pricing_config=eff_pricing,
                today=today_ref,
            )

        return aggregate_telemetry_summary(
            [],
            range_key=typed_range,
            retention_days=self._retention_days,
            since=since,
            pricing_config=eff_pricing,
            today=today_ref,
        )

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

    async def refresh_weekly_rollups(
        self,
        *,
        now: datetime | None = None,
        retention_weeks: int = WEEKLY_ROLLUP_RETENTION_WEEKS,
        pricing_config: PricingConfig | None = None,
    ) -> dict[str, int]:
        """Recompute ISO-week (Mo-So, Europe/Berlin) telemetry & activity rollups and prune >104w."""
        counts = {
            "telemetry_upserted": 0,
            "telemetry_pruned": 0,
            "activity_upserted": 0,
            "activity_pruned": 0,
        }
        if self._db is None:
            return counts

        cur = _ensure_utc(now) or datetime.now(timezone.utc)
        cutoff = weekly_retention_cutoff_date(cur, retention_weeks=retention_weeks)
        cutoff_dt = datetime(cutoff.year, cutoff.month, cutoff.day, tzinfo=timezone.utc)
        # Only overwrite weeks fully inside the raw turn-telemetry retention window unless absent
        # from persisted rollups, so 30d raw TTL pruning never shrinks older boundary weeks.
        full_raw_week_floor = (cur - timedelta(days=max(1, self._retention_days - 1))).date()
        eff_pricing = pricing_config if pricing_config is not None else self._pricing_config

        pool = getattr(self._db, "pool", None)
        fetch_fn = getattr(pool, "fetch", None)

        # 1. Weekly telemetry rollups
        if hasattr(self._db, "upsert_weekly_telemetry_rollup"):
            raw_turns: list[dict[str, Any]] = []
            if callable(fetch_fn):
                try:
                    sql_rows = await fetch_fn(_WEEKLY_RAW_TURNS_SQL, cutoff_dt)
                    raw_turns = [dict(r) for r in sql_rows]
                except Exception:
                    log.debug("Weekly raw turns SQL fetch skipped", exc_info=True)
            elif hasattr(self._db, "list_turn_telemetry"):
                try:
                    listed = await self._db.list_turn_telemetry(limit=500, since=cutoff_dt)
                    raw_turns = [dict(r) for r in listed]
                except Exception:
                    log.debug("Weekly raw turns fallback fetch skipped", exc_info=True)

            existing_by_key: dict[tuple[str, str, str, str, str], int] = {}
            if hasattr(self._db, "list_weekly_telemetry_rollups"):
                try:
                    for er in await self._db.list_weekly_telemetry_rollups(weeks=retention_weeks):
                        ek = (
                            str(er.get("iso_week") or ""),
                            str(er.get("lane") or "unknown"),
                            str(er.get("harness") or "unknown"),
                            str(er.get("model") or UNREPORTED_MODEL_LABEL),
                            str(er.get("agent") or "unknown"),
                        )
                        existing_by_key[ek] = _nonneg_int(er.get("turns"))
                except Exception:
                    log.debug("Could not pre-read existing weekly telemetry rollups", exc_info=True)

            rollup_rows = build_weekly_telemetry_rollup_rows(
                raw_turns,
                now=cur,
                retention_weeks=retention_weeks,
                pricing_config=eff_pricing,
            )
            for item in rollup_rows:
                ek = (
                    item["iso_week"],
                    item["lane"],
                    item["harness"],
                    item["model"],
                    item["agent"],
                )
                if (
                    item["week_start"] < full_raw_week_floor
                    and existing_by_key.get(ek, 0) > item["turns"]
                ):
                    continue
                await self._db.upsert_weekly_telemetry_rollup(**item)
                counts["telemetry_upserted"] += 1

        if hasattr(self._db, "prune_weekly_telemetry_rollups"):
            counts["telemetry_pruned"] = int(
                await self._db.prune_weekly_telemetry_rollups(cutoff_week_start=cutoff) or 0
            )

        # 2. Weekly operational activity rollups (when PG pool is available)
        if hasattr(self._db, "upsert_weekly_activity_rollup") and callable(fetch_fn):

            async def _safe_fetch(sql: str) -> list[dict[str, Any]]:
                try:
                    rows = await fetch_fn(sql, cutoff_dt)
                    return [dict(r) for r in rows]
                except Exception:
                    log.debug("Weekly activity source query skipped", exc_info=True)
                    return []

            approvals_rows = await _safe_fetch(_WEEKLY_ACTIVITY_APPROVALS_SQL)
            asks_rows = await _safe_fetch(_WEEKLY_ACTIVITY_ASKS_SQL)
            informs_rows = await _safe_fetch(_WEEKLY_ACTIVITY_INFORMS_SQL)
            board_rows = await _safe_fetch(_WEEKLY_ACTIVITY_BOARD_SQL)
            chat_rows = await _safe_fetch(_WEEKLY_ACTIVITY_CHAT_TURNS_SQL)
            sig_in_rows = await _safe_fetch(_WEEKLY_ACTIVITY_SIGNAL_IN_SQL)
            sig_out_rows = await _safe_fetch(_WEEKLY_ACTIVITY_SIGNAL_OUT_SQL)

            activity_rows = build_weekly_activity_rollup_rows(
                approvals=approvals_rows,
                asks=asks_rows,
                informs=informs_rows,
                board_cards=board_rows,
                chat_turns=chat_rows,
                signal_in=sig_in_rows,
                signal_out=sig_out_rows,
                now=cur,
                retention_weeks=retention_weeks,
            )
            for item in activity_rows:
                await self._db.upsert_weekly_activity_rollup(**item)
                counts["activity_upserted"] += 1

        if hasattr(self._db, "prune_weekly_activity_rollups"):
            counts["activity_pruned"] = int(
                await self._db.prune_weekly_activity_rollups(cutoff_week_start=cutoff) or 0
            )

        return counts

    async def get_weekly_rollups(
        self,
        *,
        weeks: int = DEFAULT_WEEKLY_ROLLUP_WEEKS,
        refresh: bool = True,
        now: datetime | None = None,
        pricing_config: PricingConfig | None = None,
    ) -> list[dict[str, Any]]:
        """Return up to 104 ISO-week (Mo-So, Europe/Berlin) Gateway telemetry & activity buckets."""
        clamped = max(1, min(int(weeks), MAX_WEEKLY_ROLLUP_WEEKS))
        if self._db is None:
            return []

        if refresh:
            try:
                await self.refresh_weekly_rollups(
                    now=now,
                    retention_weeks=WEEKLY_ROLLUP_RETENTION_WEEKS,
                    pricing_config=pricing_config,
                )
            except Exception:
                log.debug("Weekly rollup refresh skipped during read", exc_info=True)

        telemetry_rows: list[Mapping[str, Any]] = []
        if hasattr(self._db, "list_weekly_telemetry_rollups"):
            telemetry_rows = list(await self._db.list_weekly_telemetry_rollups(weeks=clamped))

        activity_rows: list[Mapping[str, Any]] = []
        if hasattr(self._db, "list_weekly_activity_rollups"):
            activity_rows = list(await self._db.list_weekly_activity_rollups(weeks=clamped))

        return aggregate_weekly_gateway_buckets(telemetry_rows, activity_rows, weeks=clamped)
