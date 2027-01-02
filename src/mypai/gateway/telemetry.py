"""Ephemeral one-off turn telemetry service, schemas, and serialization helpers."""

from __future__ import annotations

import json
import logging
import math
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
from mypai.http_clients import _UNSET_CALL_ID_PLACEHOLDERS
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
RootSessionClass = Literal["interactive-terminal", "workflow", "chat", "realtime-audio", "gateway"]
ROOT_SESSION_CLASSES: tuple[RootSessionClass, ...] = (
    "interactive-terminal",
    "workflow",
    "chat",
    "realtime-audio",
    "gateway",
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
    if cleaned is None or cleaned in _UNSET_CALL_ID_PLACEHOLDERS:
        return None
    if not CALL_ID_RE.match(cleaned):
        return None
    return cleaned


def infer_root_session_class(
    *,
    root_session_class: str | None = None,
    caller_type: str | None = None,
    source: str | None = None,
    harness_call: str | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> RootSessionClass:
    """Resolve one of the 4 canonical root session classes cleanly with zero ambiguity."""
    explicit = (_clean_optional_str(root_session_class) or "").lower()
    if explicit in ROOT_SESSION_CLASSES:
        return explicit  # type: ignore[return-value]

    src_low = (_clean_optional_str(source) or "").lower()
    ctype_low = (_clean_optional_str(caller_type) or "").lower()
    harness_low = (_clean_optional_str(harness_call) or "").lower()
    meta_map = metadata if isinstance(metadata, Mapping) else {}
    meta_class = (_clean_optional_str(meta_map.get("root_session_class")) or "").lower()
    if meta_class in ROOT_SESSION_CLASSES:
        return meta_class  # type: ignore[return-value]

    if (
        src_low.startswith(("voice:", "realtime-audio:", "audio:"))
        or src_low.endswith(".talk")
        or ".talk" in src_low
        or "realtime-audio" in src_low
        or "realtime_audio" in src_low
        or bool(meta_map.get("realtime_audio"))
    ):
        return "realtime-audio"

    if (
        src_low.startswith(("gateway:", "decision:", "chat_memory:", "voice_notes:"))
        or src_low in ("mypai-gateway", "gateway")
        or bool(meta_map.get("gateway_internal"))
    ):
        return "gateway"

    if (
        ctype_low == "workflow"
        or src_low.startswith(("workflow:", "dagu:", "board:"))
        or "--workflow" in harness_low
    ):
        return "workflow"

    if ctype_low == "session" or src_low.startswith(("session:", "chat:")):
        return "chat"

    return "interactive-terminal"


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

        if is_session and source:
            # Collapse multiple /new UUID resets of the same named session (e.g. session:principal-chat)
            # into at most one Recent Finished entry so real workflow runs are not crowded out.
            dedupe_key = f"src:{source}"
            agent_id = session_id or source
        elif session_id:
            dedupe_key = f"session:{session_id}"
            agent_id = session_id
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
                "session_id": session_id,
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


class WeeklyAnomalyAlert(BaseModel):
    """Deterministic weekly anomaly alert derived from 2-year ISO-week rollups."""

    iso_week: str
    metric: Literal[
        "total_tokens",
        "api_equiv_usd",
        "error_rate_pct",
        "avg_duration_ms",
        "cache_hit_pct",
    ]
    severity: Literal["warn", "alert"]
    current_value: float
    baseline_mean: float
    baseline_std: float | None = None
    z_score: float | None = None
    ratio: float | None = None
    message: str


class HookGuardRoiEntry(BaseModel):
    """Per-hook / guard Cost-vs-Catch ROI metrics derived from Call-Tree telemetry."""

    key: str
    label: str
    invocations: int = Field(default=0, ge=0)
    catches: int = Field(default=0, ge=0)
    catch_rate_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    total_duration_ms: int = Field(default=0, ge=0)
    avg_duration_ms: float | None = Field(default=None, ge=0.0)
    p95_duration_ms: float | None = Field(default=None, ge=0.0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    api_equiv_usd: float = Field(default=0.0, ge=0.0)
    ms_per_catch: float | None = Field(default=None, ge=0.0)
    tokens_per_catch: float | None = Field(default=None, ge=0.0)
    api_equiv_usd_per_catch: float | None = Field(default=None, ge=0.0)
    roi_grade: Literal["high", "medium", "zero_catch_costly", "idle"] = "idle"


class ContextBreakdownCategoryAvg(BaseModel):
    """Average token usage for one omp v19.9.1 ``get_context_breakdown`` category."""

    id: str
    label: str
    avg_tokens: float = Field(default=0.0, ge=0.0)
    share_pct: float = Field(default=0.0, ge=0.0, le=100.0)


class ContextBreakdownSummary(BaseModel):
    """Aggregated omp v19.9.1 ``get_context_breakdown`` averages across sampled turns."""

    samples: int = Field(default=0, ge=0)
    avg_context_window: float | None = Field(default=None, ge=0.0)
    avg_used_tokens: float | None = Field(default=None, ge=0.0)
    avg_free_tokens: float | None = Field(default=None, ge=0.0)
    avg_occupancy_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    categories: list[ContextBreakdownCategoryAvg] = Field(default_factory=list)


class TelemetryRoiResponse(BaseModel):
    """Hook & Guard Cost-vs-Catch ROI breakdown plus context breakdown averages."""

    range: TelemetrySummaryRange
    retention_days: int = Field(default=DEFAULT_TURN_TELEMETRY_RETENTION_DAYS, ge=1, le=365)
    since: str | None = None
    total_turns: int = Field(default=0, ge=0)
    hook_turns: int = Field(default=0, ge=0)
    subcall_turns: int = Field(default=0, ge=0)
    total_catches: int = Field(default=0, ge=0)
    total_duration_ms: int = Field(default=0, ge=0)
    hook_duration_ms: int = Field(default=0, ge=0)
    subcall_duration_ms: int = Field(default=0, ge=0)
    hook_overhead_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    total_tokens: int = Field(default=0, ge=0)
    hook_tokens: int = Field(default=0, ge=0)
    subcall_tokens: int = Field(default=0, ge=0)
    hook_token_share_pct: float = Field(default=0.0, ge=0.0, le=100.0)
    total_api_equiv_usd: float = Field(default=0.0, ge=0.0)
    hook_api_equiv_usd: float = Field(default=0.0, ge=0.0)
    hooks: list[HookGuardRoiEntry] = Field(default_factory=list)
    context_breakdown: ContextBreakdownSummary = Field(default_factory=ContextBreakdownSummary)


class PricedTelemetrySummaryResponse(TelemetrySummaryResponse):
    """Telemetry summary enriched with ``api_equiv_usd``, flat breakdowns, and ``pricing_meta``."""

    api_equiv_usd: float = Field(default=0.0, ge=0.0)
    buckets: list[PricedTelemetryUsageBucket] = Field(default_factory=list)  # type: ignore[assignment]  # ty: ignore[incompatible-attribute-override]
    totals: TelemetryTotals = Field(default_factory=TelemetryTotals)
    by_lane: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    by_harness: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    by_model: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    by_agent: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    by_root_session_class: list[TelemetryBreakdownBucket] = Field(default_factory=list)
    weekly_anomalies: list[WeeklyAnomalyAlert] = Field(default_factory=list)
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
    root_classes_flat: dict[str, dict[str, Any]] = {}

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
            root_class = infer_root_session_class(
                root_session_class=_clean_optional_str(row.get("root_session_class")),
                caller_type=_clean_optional_str(row.get("caller_type")),
                source=_clean_optional_str(row.get("agent")),
                harness_call=_clean_optional_str(row.get("harness")),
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
            root_class = infer_root_session_class(
                root_session_class=_clean_optional_str(row.get("root_session_class")),
                caller_type=_clean_optional_str(row.get("caller_type")),
                source=_clean_optional_str(row.get("source")),
                harness_call=_clean_optional_str(row.get("harness_call")),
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

        rc_acc = root_classes_flat.setdefault(root_class, _new_acc(root_class, root_class))
        _add_to_acc(rc_acc, **acc_kwargs)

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
    by_root_session_class = sorted(
        (_breakdown_from_acc(acc) for acc in root_classes_flat.values()), key=_sort_key
    )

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
        by_root_session_class=by_root_session_class,
        pricing_meta=pricing_meta,
    )


_TELEMETRY_SUMMARY_SQL = """
SELECT
    COALESCE(NULLIF(TRIM(harness_call), ''), NULLIF(TRIM(runner), ''), NULLIF(TRIM(caller_type), ''), '(unreported)') AS harness,
    COALESCE(NULLIF(TRIM(resolved_model), ''), NULLIF(TRIM(model), ''), '(unreported)') AS model,
    COALESCE(NULLIF(TRIM(source), ''), '(unreported)') AS agent,
    COALESCE(NULLIF(TRIM(lane), ''), '(unreported)') AS lane,
    COALESCE(NULLIF(TRIM(caller_type), ''), '') AS caller_type,
    COALESCE(NULLIF(TRIM(root_session_class), ''), '') AS root_session_class,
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
GROUP BY 1, 2, 3, 4, 5, 6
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


def _normalize_rollup_chat_surface(raw: Any) -> Literal["webui", "console", "signal"]:
    cleaned = (_clean_optional_str(raw) or "").lower()
    if cleaned in ("console", "console", "dropdown"):
        return "console"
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
                "chat_turns_console": 0,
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
        if surface == "console":
            b_turn["chat_turns_console"] += 1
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
        "chat_turns_console": 0,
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


def _percentile_ms(values: Sequence[int], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return float(ordered[0])
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(ordered) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return round(float(ordered[lo]), 2)
    frac = rank - lo
    return round(float(ordered[lo]) + (float(ordered[hi]) - float(ordered[lo])) * frac, 2)


def _is_hook_or_guard_turn(row: Mapping[str, Any]) -> bool:
    ctype = (_clean_optional_str(row.get("caller_type")) or "").lower()
    if ctype == "hook":
        return True
    src = (_clean_optional_str(row.get("source")) or "").lower()
    if src.startswith(("hook:", "guard:")):
        return True
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        if _clean_optional_str(meta.get("hook_name")) or _clean_optional_str(meta.get("guard")):
            return True
    return False


def _count_turn_catches(row: Mapping[str, Any]) -> int:
    meta = row.get("metadata")
    if isinstance(meta, Mapping):
        raw_catches = meta.get("catches")
        if isinstance(raw_catches, int) and not isinstance(raw_catches, bool) and raw_catches >= 0:
            return raw_catches
        raw_blocked = meta.get("blocked")
        if isinstance(raw_blocked, int) and not isinstance(raw_blocked, bool) and raw_blocked > 0:
            return raw_blocked
        if raw_blocked is True or meta.get("vetoed") is True or meta.get("caught") is True:
            return 1
        decision = (_clean_optional_str(meta.get("decision")) or "").lower()
        if decision in ("deny", "block", "veto", "refuse"):
            return 1
        failure_kind = (_clean_optional_str(meta.get("failure_kind")) or "").lower()
        if failure_kind == "policy_refusal":
            return 1
    err = (_clean_optional_str(row.get("error_summary")) or "").lower()
    if "[policy-refusal]" in err or "blocked by" in err or "veto" in err:
        return 1
    return 0


def _extract_context_breakdown(row: Mapping[str, Any]) -> dict[str, Any] | None:
    meta = row.get("metadata")
    if not isinstance(meta, Mapping):
        return None
    raw = meta.get("context_breakdown")
    if not isinstance(raw, Mapping):
        return None
    window = _nonneg_int(raw.get("contextWindow") or raw.get("context_window"))
    used = _nonneg_int(raw.get("usedTokens") or raw.get("used_tokens"))
    free = _nonneg_int(raw.get("freeTokens") or raw.get("free_tokens"))
    buf = _nonneg_int(raw.get("autoCompactBufferTokens") or raw.get("auto_compact_buffer_tokens"))
    cats_raw = raw.get("categories")
    categories: list[dict[str, Any]] = []
    if isinstance(cats_raw, Sequence) and not isinstance(cats_raw, (str, bytes)):
        for item in cats_raw:
            if not isinstance(item, Mapping):
                continue
            cid = _clean_optional_str(item.get("id"))
            if not cid:
                continue
            categories.append(
                {
                    "id": cid,
                    "label": _clean_optional_str(item.get("label")) or cid,
                    "tokens": _nonneg_int(item.get("tokens")),
                }
            )
    if window <= 0 and used <= 0 and not categories:
        return None
    out: dict[str, Any] = {
        "contextWindow": window,
        "usedTokens": used,
        "autoCompactBufferTokens": buf,
        "freeTokens": free,
        "categories": categories,
    }
    raw_threshold = raw.get("thresholdTokens") or raw.get("threshold_tokens")
    if isinstance(raw_threshold, (int, float)) and not isinstance(raw_threshold, bool):
        out["thresholdTokens"] = max(0, int(raw_threshold))
    return out


def compute_hook_guard_roi(
    rows: Sequence[Mapping[str, Any]],
    *,
    range_key: TelemetrySummaryRange = "7d",
    retention_days: int = DEFAULT_TURN_TELEMETRY_RETENTION_DAYS,
    since: datetime | None = None,
    pricing_config: PricingConfig | None = None,
) -> TelemetryRoiResponse:
    """Compute Hook & Guard Cost-vs-Catch ROI and aggregated omp v19.9.1 context breakdown."""
    cfg = pricing_config if pricing_config is not None else load_pricing()

    total_turns = 0
    hook_turns = 0
    subcall_turns = 0
    total_catches = 0
    total_dur = 0
    hook_dur = 0
    subcall_dur = 0
    total_tokens = 0
    hook_tokens = 0
    subcall_tokens = 0
    total_api_equiv = 0.0
    hook_api_equiv = 0.0

    hook_buckets: dict[str, dict[str, Any]] = {}

    ctx_samples = 0
    ctx_window_sum = 0
    ctx_used_sum = 0
    ctx_free_sum = 0
    ctx_cat_sums: dict[str, tuple[str, int]] = {}

    for row in rows:
        total_turns += 1
        in_tok = _nonneg_int(row.get("input_tokens"))
        cached_tok = _nonneg_int(row.get("cached_input_tokens"))
        out_tok = _nonneg_int(row.get("output_tokens"))
        tok = in_tok + out_tok
        dur = _nonneg_int(row.get("duration_ms"))
        lane_raw = (_clean_optional_str(row.get("lane")) or "").lower()
        model_name = normalize_telemetry_model(row.get("resolved_model") or row.get("model"))
        h_key, _ = _normalize_harness(
            row.get("harness_call"), row.get("runner"), row.get("caller_type")
        )
        cost = _nonneg_float(row.get("cost_usd"))
        if lane_raw == "local" or h_key == "agy":
            cost = 0.0
        api_equiv = (
            0.0
            if model_name == UNREPORTED_MODEL_LABEL
            else price_tokens(
                lane=lane_raw if lane_raw in ("local", "cloud") else None,
                model=model_name,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                config=cfg,
            ).api_equiv_usd
        )

        total_dur += dur
        total_tokens += tok
        total_api_equiv += api_equiv

        cb = _extract_context_breakdown(row)
        if cb is not None:
            ctx_samples += 1
            ctx_window_sum += int(cb["contextWindow"])
            ctx_used_sum += int(cb["usedTokens"])
            ctx_free_sum += int(cb["freeTokens"])
            for cat in cb["categories"]:
                cid = str(cat["id"])
                clabel = str(cat["label"])
                prev_label, prev_tok = ctx_cat_sums.get(cid, (clabel, 0))
                ctx_cat_sums[cid] = (prev_label or clabel, prev_tok + int(cat["tokens"]))

        is_hook = _is_hook_or_guard_turn(row)
        has_parent = bool(_clean_optional_str(row.get("parent_call_id")))
        if is_hook:
            hook_turns += 1
            hook_dur += dur
            hook_tokens += tok
            hook_api_equiv += api_equiv
            catches = _count_turn_catches(row)
            total_catches += catches

            row_meta = row.get("metadata") if isinstance(row.get("metadata"), Mapping) else None
            key = normalize_telemetry_agent(
                row.get("source"),
                caller_type="hook",
                runner=row.get("runner"),
                metadata=row_meta,
            )
            acc = hook_buckets.setdefault(
                key,
                {
                    "key": key,
                    "label": key,
                    "invocations": 0,
                    "catches": 0,
                    "durations": [],
                    "total_duration_ms": 0,
                    "input_tokens": 0,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "cost_usd": 0.0,
                    "api_equiv_usd": 0.0,
                },
            )
            acc["invocations"] += 1
            acc["catches"] += catches
            if row.get("duration_ms") is not None and not isinstance(row.get("duration_ms"), bool):
                acc["durations"].append(dur)
            acc["total_duration_ms"] += dur
            acc["input_tokens"] += in_tok
            acc["cached_input_tokens"] += cached_tok
            acc["output_tokens"] += out_tok
            acc["cost_usd"] += cost
            acc["api_equiv_usd"] += api_equiv
        elif has_parent:
            subcall_turns += 1
            subcall_dur += dur
            subcall_tokens += tok

    entries: list[HookGuardRoiEntry] = []
    for acc in hook_buckets.values():
        inv = int(acc["invocations"])
        catches = int(acc["catches"])
        tot_dur = int(acc["total_duration_ms"])
        durs: list[int] = acc["durations"]
        in_tok = int(acc["input_tokens"])
        cached_tok = int(acc["cached_input_tokens"])
        out_tok = int(acc["output_tokens"])
        tot_tok = in_tok + out_tok
        api_usd = round(float(acc["api_equiv_usd"]), 6)
        catch_rate = round((float(catches) / float(inv)) * 100.0, 2) if inv > 0 else 0.0
        avg_dur = round(float(sum(durs)) / float(len(durs)), 2) if durs else None
        p95_dur = _percentile_ms(durs, 95.0)
        if catches > 0:
            grade: Literal["high", "medium", "zero_catch_costly", "idle"] = (
                "high" if catch_rate >= 5.0 else "medium"
            )
        elif tot_dur >= 5000 or tot_tok >= 5000:
            grade = "zero_catch_costly"
        else:
            grade = "idle"
        entries.append(
            HookGuardRoiEntry(
                key=str(acc["key"]),
                label=str(acc["label"]),
                invocations=inv,
                catches=catches,
                catch_rate_pct=catch_rate,
                total_duration_ms=tot_dur,
                avg_duration_ms=avg_dur,
                p95_duration_ms=p95_dur,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                total_tokens=tot_tok,
                cost_usd=round(float(acc["cost_usd"]), 6),
                api_equiv_usd=api_usd,
                ms_per_catch=(round(float(tot_dur) / float(catches), 2) if catches > 0 else None),
                tokens_per_catch=(
                    round(float(tot_tok) / float(catches), 2) if catches > 0 else None
                ),
                api_equiv_usd_per_catch=(
                    round(api_usd / float(catches), 6) if catches > 0 else None
                ),
                roi_grade=grade,
            )
        )
    entries.sort(key=lambda e: (-e.total_tokens, -e.total_duration_ms, e.key))

    ctx_summary = ContextBreakdownSummary()
    if ctx_samples > 0:
        avg_win = round(float(ctx_window_sum) / float(ctx_samples), 1)
        avg_used = round(float(ctx_used_sum) / float(ctx_samples), 1)
        avg_free = round(float(ctx_free_sum) / float(ctx_samples), 1)
        avg_occ = round(min(100.0, (avg_used / avg_win) * 100.0), 2) if avg_win > 0.0 else None
        cat_avgs: list[ContextBreakdownCategoryAvg] = []
        for cid, (clabel, csum) in ctx_cat_sums.items():
            c_avg = round(float(csum) / float(ctx_samples), 1)
            share = round(min(100.0, (c_avg / avg_used) * 100.0), 2) if avg_used > 0.0 else 0.0
            cat_avgs.append(
                ContextBreakdownCategoryAvg(
                    id=cid,
                    label=clabel,
                    avg_tokens=c_avg,
                    share_pct=share,
                )
            )
        cat_avgs.sort(key=lambda c: (-c.avg_tokens, c.id))
        ctx_summary = ContextBreakdownSummary(
            samples=ctx_samples,
            avg_context_window=avg_win,
            avg_used_tokens=avg_used,
            avg_free_tokens=avg_free,
            avg_occupancy_pct=avg_occ,
            categories=cat_avgs,
        )

    hook_overhead_pct = (
        round(min(100.0, (float(hook_dur) / float(total_dur)) * 100.0), 2) if total_dur > 0 else 0.0
    )
    hook_token_share_pct = (
        round(min(100.0, (float(hook_tokens) / float(total_tokens)) * 100.0), 2)
        if total_tokens > 0
        else 0.0
    )

    return TelemetryRoiResponse(
        range=range_key,
        retention_days=max(1, min(int(retention_days), 365)),
        since=iso_utc(since),
        total_turns=total_turns,
        hook_turns=hook_turns,
        subcall_turns=subcall_turns,
        total_catches=total_catches,
        total_duration_ms=total_dur,
        hook_duration_ms=hook_dur,
        subcall_duration_ms=subcall_dur,
        hook_overhead_pct=hook_overhead_pct,
        total_tokens=total_tokens,
        hook_tokens=hook_tokens,
        subcall_tokens=subcall_tokens,
        hook_token_share_pct=hook_token_share_pct,
        total_api_equiv_usd=round(total_api_equiv, 6),
        hook_api_equiv_usd=round(hook_api_equiv, 6),
        hooks=entries,
        context_breakdown=ctx_summary,
    )


def detect_weekly_anomalies(
    weekly_buckets: Sequence[Mapping[str, Any]],
    *,
    min_baseline_weeks: int = 3,
) -> list[dict[str, Any]]:
    """Detect statistically notable spikes/drops in the latest ISO-week against 2-year baseline."""
    if len(weekly_buckets) < max(2, min_baseline_weeks + 1):
        return []

    baseline = list(weekly_buckets[:-1])
    latest = weekly_buckets[-1]
    iso_week = str(latest.get("iso_week") or "")
    latest_totals = latest.get("totals")
    if not iso_week or not isinstance(latest_totals, Mapping):
        return []

    def _stats(vals: list[float]) -> tuple[float, float]:
        mean = sum(vals) / float(len(vals))
        var = sum((v - mean) ** 2 for v in vals) / float(len(vals))
        return mean, math.sqrt(max(0.0, var))

    alerts: list[WeeklyAnomalyAlert] = []

    # 1. Total tokens spike
    base_tokens = [
        float(_nonneg_int((w.get("totals") or {}).get("total_tokens")))
        for w in baseline
        if isinstance(w.get("totals"), Mapping)
    ]
    cur_tokens = float(_nonneg_int(latest_totals.get("total_tokens")))
    if len(base_tokens) >= min_baseline_weeks and cur_tokens >= 1000.0:
        mean_t, std_t = _stats(base_tokens)
        if mean_t > 0.0:
            ratio = cur_tokens / mean_t
            z = ((cur_tokens - mean_t) / std_t) if std_t > 0.0 else None
            if ratio >= 2.5 or (z is not None and z >= 3.0 and ratio >= 1.5):
                alerts.append(
                    WeeklyAnomalyAlert(
                        iso_week=iso_week,
                        metric="total_tokens",
                        severity="alert",
                        current_value=round(cur_tokens, 1),
                        baseline_mean=round(mean_t, 1),
                        baseline_std=round(std_t, 1),
                        z_score=(round(z, 2) if z is not None else None),
                        ratio=round(ratio, 2),
                        message=f"Weekly tokens {int(cur_tokens):,} is {ratio:.2f}x baseline ({int(mean_t):,})",
                    )
                )
            elif ratio >= 1.75 or (z is not None and z >= 2.0 and ratio >= 1.3):
                alerts.append(
                    WeeklyAnomalyAlert(
                        iso_week=iso_week,
                        metric="total_tokens",
                        severity="warn",
                        current_value=round(cur_tokens, 1),
                        baseline_mean=round(mean_t, 1),
                        baseline_std=round(std_t, 1),
                        z_score=(round(z, 2) if z is not None else None),
                        ratio=round(ratio, 2),
                        message=f"Weekly tokens {int(cur_tokens):,} is {ratio:.2f}x baseline ({int(mean_t):,})",
                    )
                )

    # 2. API-equivalent USD spend spike
    base_usd = [
        _nonneg_float((w.get("totals") or {}).get("api_equiv_usd"))
        for w in baseline
        if isinstance(w.get("totals"), Mapping)
    ]
    cur_usd = _nonneg_float(latest_totals.get("api_equiv_usd"))
    if len(base_usd) >= min_baseline_weeks and cur_usd >= 0.05:
        mean_u, std_u = _stats(base_usd)
        if mean_u > 0.0:
            ratio = cur_usd / mean_u
            z = ((cur_usd - mean_u) / std_u) if std_u > 0.0 else None
            if ratio >= 2.5 or (z is not None and z >= 3.0 and ratio >= 1.5):
                alerts.append(
                    WeeklyAnomalyAlert(
                        iso_week=iso_week,
                        metric="api_equiv_usd",
                        severity="alert",
                        current_value=round(cur_usd, 4),
                        baseline_mean=round(mean_u, 4),
                        baseline_std=round(std_u, 4),
                        z_score=(round(z, 2) if z is not None else None),
                        ratio=round(ratio, 2),
                        message=f"Weekly API-equiv ${cur_usd:.2f} is {ratio:.2f}x baseline (${mean_u:.2f})",
                    )
                )
            elif ratio >= 1.75 or (z is not None and z >= 2.0 and ratio >= 1.3):
                alerts.append(
                    WeeklyAnomalyAlert(
                        iso_week=iso_week,
                        metric="api_equiv_usd",
                        severity="warn",
                        current_value=round(cur_usd, 4),
                        baseline_mean=round(mean_u, 4),
                        baseline_std=round(std_u, 4),
                        z_score=(round(z, 2) if z is not None else None),
                        ratio=round(ratio, 2),
                        message=f"Weekly API-equiv ${cur_usd:.2f} is {ratio:.2f}x baseline (${mean_u:.2f})",
                    )
                )

    # 3. Error/timeout rate spike
    def _err_rate(totals: Mapping[str, Any]) -> float | None:
        turns = _nonneg_int(totals.get("turns"))
        if turns <= 0:
            return None
        errs = _nonneg_int(totals.get("error_turns")) + _nonneg_int(totals.get("timeout_turns"))
        return (float(errs) / float(turns)) * 100.0

    cur_turns = _nonneg_int(latest_totals.get("turns"))
    cur_err_rate = _err_rate(latest_totals)
    base_err_rates = [
        r
        for w in baseline
        if isinstance(w.get("totals"), Mapping) and (r := _err_rate(w["totals"])) is not None
    ]
    if cur_turns >= 5 and cur_err_rate is not None and len(base_err_rates) >= min_baseline_weeks:
        mean_e, std_e = _stats(base_err_rates)
        delta_e = cur_err_rate - mean_e
        ratio_e = (cur_err_rate / mean_e) if mean_e > 0.0 else None
        if delta_e >= 20.0 or (cur_err_rate >= 30.0 and (ratio_e is None or ratio_e >= 2.0)):
            alerts.append(
                WeeklyAnomalyAlert(
                    iso_week=iso_week,
                    metric="error_rate_pct",
                    severity="alert",
                    current_value=round(cur_err_rate, 2),
                    baseline_mean=round(mean_e, 2),
                    baseline_std=round(std_e, 2),
                    z_score=(round(delta_e / std_e, 2) if std_e > 0.0 else None),
                    ratio=(round(ratio_e, 2) if ratio_e is not None else None),
                    message=f"Weekly error/timeout rate {cur_err_rate:.1f}% vs baseline {mean_e:.1f}%",
                )
            )
        elif delta_e >= 10.0 or (cur_err_rate >= 15.0 and (ratio_e is None or ratio_e >= 1.5)):
            alerts.append(
                WeeklyAnomalyAlert(
                    iso_week=iso_week,
                    metric="error_rate_pct",
                    severity="warn",
                    current_value=round(cur_err_rate, 2),
                    baseline_mean=round(mean_e, 2),
                    baseline_std=round(std_e, 2),
                    z_score=(round(delta_e / std_e, 2) if std_e > 0.0 else None),
                    ratio=(round(ratio_e, 2) if ratio_e is not None else None),
                    message=f"Weekly error/timeout rate {cur_err_rate:.1f}% vs baseline {mean_e:.1f}%",
                )
            )

    # 4. Average duration spike
    raw_cur_dur = latest_totals.get("avg_duration_ms")
    cur_dur = (
        float(raw_cur_dur)
        if isinstance(raw_cur_dur, (int, float)) and not isinstance(raw_cur_dur, bool)
        else 0.0
    )
    base_durs = [
        float(w["totals"]["avg_duration_ms"])
        for w in baseline
        if isinstance(w.get("totals"), Mapping)
        and isinstance(w["totals"].get("avg_duration_ms"), (int, float))
        and not isinstance(w["totals"].get("avg_duration_ms"), bool)
        and float(w["totals"]["avg_duration_ms"]) > 0.0
    ]
    if cur_dur >= 500.0 and len(base_durs) >= min_baseline_weeks:
        mean_d, std_d = _stats(base_durs)
        if mean_d > 0.0:
            ratio_d = cur_dur / mean_d
            z_d = ((cur_dur - mean_d) / std_d) if std_d > 0.0 else None
            if ratio_d >= 2.5 or (z_d is not None and z_d >= 3.0 and ratio_d >= 1.5):
                alerts.append(
                    WeeklyAnomalyAlert(
                        iso_week=iso_week,
                        metric="avg_duration_ms",
                        severity="alert",
                        current_value=round(cur_dur, 1),
                        baseline_mean=round(mean_d, 1),
                        baseline_std=round(std_d, 1),
                        z_score=(round(z_d, 2) if z_d is not None else None),
                        ratio=round(ratio_d, 2),
                        message=f"Weekly avg latency {cur_dur:.0f}ms is {ratio_d:.2f}x baseline ({mean_d:.0f}ms)",
                    )
                )
            elif ratio_d >= 1.75 or (z_d is not None and z_d >= 2.0 and ratio_d >= 1.3):
                alerts.append(
                    WeeklyAnomalyAlert(
                        iso_week=iso_week,
                        metric="avg_duration_ms",
                        severity="warn",
                        current_value=round(cur_dur, 1),
                        baseline_mean=round(mean_d, 1),
                        baseline_std=round(std_d, 1),
                        z_score=(round(z_d, 2) if z_d is not None else None),
                        ratio=round(ratio_d, 2),
                        message=f"Weekly avg latency {cur_dur:.0f}ms is {ratio_d:.2f}x baseline ({mean_d:.0f}ms)",
                    )
                )

    # 5. Cache-hit drop
    cur_in = _nonneg_int(latest_totals.get("input_tokens"))
    cur_cache = _nonneg_float(latest_totals.get("cache_hit_pct"))
    base_caches = [
        _nonneg_float(w["totals"].get("cache_hit_pct"))
        for w in baseline
        if isinstance(w.get("totals"), Mapping)
        and _nonneg_int(w["totals"].get("input_tokens")) >= 1000
    ]
    if cur_in >= 1000 and len(base_caches) >= min_baseline_weeks:
        mean_c, std_c = _stats(base_caches)
        drop_c = mean_c - cur_cache
        if mean_c >= 30.0 and drop_c >= 25.0:
            alerts.append(
                WeeklyAnomalyAlert(
                    iso_week=iso_week,
                    metric="cache_hit_pct",
                    severity="alert",
                    current_value=round(cur_cache, 2),
                    baseline_mean=round(mean_c, 2),
                    baseline_std=round(std_c, 2),
                    z_score=(round(-drop_c / std_c, 2) if std_c > 0.0 else None),
                    ratio=(round(cur_cache / mean_c, 2) if mean_c > 0.0 else None),
                    message=f"Weekly cache hit dropped to {cur_cache:.1f}% (baseline {mean_c:.1f}%)",
                )
            )
        elif mean_c >= 30.0 and drop_c >= 15.0:
            alerts.append(
                WeeklyAnomalyAlert(
                    iso_week=iso_week,
                    metric="cache_hit_pct",
                    severity="warn",
                    current_value=round(cur_cache, 2),
                    baseline_mean=round(mean_c, 2),
                    baseline_std=round(std_c, 2),
                    z_score=(round(-drop_c / std_c, 2) if std_c > 0.0 else None),
                    ratio=(round(cur_cache / mean_c, 2) if mean_c > 0.0 else None),
                    message=f"Weekly cache hit dropped to {cur_cache:.1f}% (baseline {mean_c:.1f}%)",
                )
            )

    alerts.sort(key=lambda a: (0 if a.severity == "alert" else 1, a.metric))
    return [a.model_dump(mode="json") for a in alerts]


def build_call_tree_payload(
    rows: Sequence[Mapping[str, Any]],
    *,
    router_requests_by_call_id: Mapping[str, list[dict[str, Any]]] | None = None,
    router_available: bool = True,
    router_error: str | None = None,
    pricing_config: PricingConfig | None = None,
) -> dict[str, Any] | None:
    """Assemble a recursive Call-Tree response joined fail-soft with local-router requests."""
    if not rows:
        return None

    cfg = pricing_config if pricing_config is not None else load_pricing()
    req_map = router_requests_by_call_id or {}

    serialized_nodes: list[dict[str, Any]] = []
    nodes_by_id: dict[str, dict[str, Any]] = {}
    requests_total = 0

    for raw in rows:
        item = serialize_turn_telemetry(dict(raw))
        cid = item["call_id"]
        if not cid or cid in nodes_by_id:
            continue
        depth = _nonneg_int(raw.get("depth"))
        root_class = infer_root_session_class(
            root_session_class=_clean_optional_str(item.get("root_session_class")),
            caller_type=_clean_optional_str(item.get("caller_type")),
            source=_clean_optional_str(item.get("source")),
            harness_call=_clean_optional_str(item.get("harness_call")),
            metadata=item.get("metadata") if isinstance(item.get("metadata"), Mapping) else None,
        )
        item["root_session_class"] = root_class
        item["depth"] = depth

        in_tok = _nonneg_int(item.get("input_tokens"))
        cached_tok = _nonneg_int(item.get("cached_input_tokens"))
        out_tok = _nonneg_int(item.get("output_tokens"))
        lane_raw = (_clean_optional_str(item.get("lane")) or "").lower()
        model_name = normalize_telemetry_model(item.get("resolved_model") or item.get("model"))
        h_key, _ = _normalize_harness(
            item.get("harness_call"), item.get("runner"), item.get("caller_type")
        )
        cost = _nonneg_float(item.get("cost_usd"))
        if lane_raw == "local" or h_key == "agy":
            cost = 0.0
        api_equiv = (
            0.0
            if model_name == UNREPORTED_MODEL_LABEL
            else price_tokens(
                lane=lane_raw if lane_raw in ("local", "cloud") else None,
                model=model_name,
                input_tokens=in_tok,
                cached_input_tokens=cached_tok,
                output_tokens=out_tok,
                config=cfg,
            ).api_equiv_usd
        )
        router_reqs = list(req_map.get(cid, []))
        requests_total += len(router_reqs)

        node: dict[str, Any] = {
            **item,
            "is_hook": _is_hook_or_guard_turn(item),
            "catches": _count_turn_catches(item),
            "total_tokens": in_tok + out_tok,
            "cost_usd": round(cost, 6),
            "api_equiv_usd": round(api_equiv, 6),
            "context_breakdown": _extract_context_breakdown(item),
            "router_requests": router_reqs,
            "children": [],
        }
        nodes_by_id[cid] = node
        serialized_nodes.append(node)

    if not serialized_nodes:
        return None

    root_node = serialized_nodes[0]
    for node in serialized_nodes[1:]:
        parent_id = _clean_optional_str(node.get("parent_call_id"))
        parent = nodes_by_id.get(parent_id) if parent_id else None
        if parent is not None and parent is not node:
            parent["children"].append(node)
        else:
            root_node["children"].append(node)

    def _compute_subtree(node: dict[str, Any]) -> dict[str, Any]:
        in_tok = _nonneg_int(node.get("input_tokens"))
        cached_tok = _nonneg_int(node.get("cached_input_tokens"))
        out_tok = _nonneg_int(node.get("output_tokens"))
        dur_ms = _nonneg_int(node.get("duration_ms"))
        cost = _nonneg_float(node.get("cost_usd"))
        api_equiv = _nonneg_float(node.get("api_equiv_usd"))
        is_hook = bool(node.get("is_hook"))
        is_subcall = node is not root_node and not is_hook
        catches = _nonneg_int(node.get("catches"))

        totals = {
            "nodes": 1,
            "input_tokens": in_tok,
            "cached_input_tokens": cached_tok,
            "output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "cost_usd": cost,
            "api_equiv_usd": api_equiv,
            "duration_ms": dur_ms,
            "hook_nodes": 1 if is_hook else 0,
            "hook_duration_ms": dur_ms if is_hook else 0,
            "hook_tokens": (in_tok + out_tok) if is_hook else 0,
            "hook_catches": catches if is_hook else 0,
            "subcall_nodes": 1 if is_subcall else 0,
            "subcall_duration_ms": dur_ms if is_subcall else 0,
            "subcall_tokens": (in_tok + out_tok) if is_subcall else 0,
        }
        for child in node["children"]:
            ct = _compute_subtree(child)
            totals["nodes"] += ct["nodes"]
            totals["input_tokens"] += ct["input_tokens"]
            totals["cached_input_tokens"] += ct["cached_input_tokens"]
            totals["output_tokens"] += ct["output_tokens"]
            totals["total_tokens"] += ct["total_tokens"]
            totals["cost_usd"] += ct["cost_usd"]
            totals["api_equiv_usd"] += ct["api_equiv_usd"]
            totals["duration_ms"] += ct["duration_ms"]
            totals["hook_nodes"] += ct["hook_nodes"]
            totals["hook_duration_ms"] += ct["hook_duration_ms"]
            totals["hook_tokens"] += ct["hook_tokens"]
            totals["hook_catches"] += ct["hook_catches"]
            totals["subcall_nodes"] += ct["subcall_nodes"]
            totals["subcall_duration_ms"] += ct["subcall_duration_ms"]
            totals["subcall_tokens"] += ct["subcall_tokens"]

        totals["cost_usd"] = round(float(totals["cost_usd"]), 6)
        totals["api_equiv_usd"] = round(float(totals["api_equiv_usd"]), 6)
        node["subtree_totals"] = totals
        return totals

    tree_totals = _compute_subtree(root_node)
    flat_nodes = [{k: v for k, v in node.items() if k != "children"} for node in serialized_nodes]
    max_depth = max(int(n.get("depth") or 0) for n in serialized_nodes)

    return {
        "root_call_id": root_node["call_id"],
        "root_session_class": root_node["root_session_class"],
        "node_count": len(serialized_nodes),
        "max_depth": max_depth,
        "totals": tree_totals,
        "router": {
            "available": bool(router_available),
            "requests_total": requests_total,
            "error": router_error,
        },
        "root": root_node,
        "nodes": flat_nodes,
    }


_EPHEMERAL_LIVE_TRACE_KEYS: frozenset[str] = frozenset(
    {
        "thinking",
        "text_preview",
        "tools",
        "live_trace",
        "prompt",
        "assistant_text",
        "system_prompt",
        "messages",
        "raw_response",
    }
)


def _strip_ephemeral_trace_value(value: Any, *, _depth: int = 0) -> Any:
    if _depth > 16:
        return None
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.strip().lower() in _EPHEMERAL_LIVE_TRACE_KEYS:
                continue
            out[key_str] = _strip_ephemeral_trace_value(v, _depth=_depth + 1)
        return out
    if isinstance(value, list):
        return [_strip_ephemeral_trace_value(item, _depth=_depth + 1) for item in value]
    if isinstance(value, tuple):
        return [_strip_ephemeral_trace_value(item, _depth=_depth + 1) for item in value]
    return value


def _strip_ephemeral_trace_metadata(meta: Mapping[str, Any] | None) -> dict[str, Any]:
    """Recursively ensure Postgres ``principal_turn_telemetry.metadata`` never stores traces."""
    if not isinstance(meta, Mapping):
        return {}
    cleaned = _strip_ephemeral_trace_value(meta, _depth=0)
    return cleaned if isinstance(cleaned, dict) else {}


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
        clean_meta = _strip_ephemeral_trace_metadata(req.metadata)
        if req.status == "running" and req.call_id is not None and req.started_at is None:
            clean_meta["last_heartbeat_at"] = iso_utc(datetime.now(timezone.utc))
        eff_root_class = infer_root_session_class(
            root_session_class=req.root_session_class,
            caller_type=req.caller_type,
            source=req.source,
            harness_call=req.harness_call,
            metadata=clean_meta,
        )
        row = await self._db.upsert_turn_telemetry(
            call_id=call_id,
            parent_call_id=req.parent_call_id,
            root_session_class=eff_root_class,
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
            metadata=clean_meta,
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
        root_session_class: str | None = None,
        since: datetime | None = None,
    ) -> list[dict[str, Any]]:
        if self._db is None or not hasattr(self._db, "list_turn_telemetry"):
            return []
        bounded_limit = max(1, min(int(limit), 500))
        cleaned_class = _clean_optional_str(root_session_class)
        kwargs: dict[str, Any] = {
            "limit": bounded_limit,
            "source": _clean_optional_str(source),
            "parent_call_id": _clean_optional_str(parent_call_id),
            "since": _ensure_utc(since),
        }
        if cleaned_class is not None:
            kwargs["root_session_class"] = cleaned_class
        try:
            rows = await self._db.list_turn_telemetry(**kwargs)
        except TypeError:
            kwargs.pop("root_session_class", None)
            rows = await self._db.list_turn_telemetry(**kwargs)
            if cleaned_class is not None:
                rows = [
                    r
                    for r in rows
                    if infer_root_session_class(
                        root_session_class=_clean_optional_str(r.get("root_session_class")),
                        caller_type=_clean_optional_str(r.get("caller_type")),
                        source=_clean_optional_str(r.get("source")),
                        harness_call=_clean_optional_str(r.get("harness_call")),
                        metadata=(
                            r.get("metadata") if isinstance(r.get("metadata"), Mapping) else None
                        ),
                    )
                    == cleaned_class
                ]
        return [serialize_turn_telemetry(r) for r in rows]

    async def get_call_tree_rows(
        self,
        call_id: str,
        *,
        max_depth: int = 16,
    ) -> list[dict[str, Any]]:
        """Fetch raw recursive Call-Tree rows via PG ``WITH RECURSIVE`` (or in-memory BFS fallback)."""
        clean_id = sanitize_call_id(call_id)
        if clean_id is None or self._db is None:
            return []
        bounded_depth = max(1, min(int(max_depth), 64))
        if hasattr(self._db, "get_turn_telemetry_tree"):
            rows = await self._db.get_turn_telemetry_tree(clean_id, max_depth=bounded_depth)
            return [dict(r) for r in rows]

        # In-memory BFS fallback for stub DBs in unit tests lacking get_turn_telemetry_tree
        if not hasattr(self._db, "list_turn_telemetry"):
            return []
        all_rows = [dict(r) for r in await self._db.list_turn_telemetry(limit=500)]
        by_id: dict[str, dict[str, Any]] = {}
        by_parent: dict[str, list[dict[str, Any]]] = {}
        for r in all_rows:
            cid = _clean_optional_str(r.get("call_id"))
            if not cid:
                continue
            by_id[cid] = r
            pid = _clean_optional_str(r.get("parent_call_id"))
            if pid:
                by_parent.setdefault(pid, []).append(r)
        root = by_id.get(clean_id)
        if root is None:
            return []
        out: list[dict[str, Any]] = []
        visited: set[str] = {clean_id}
        queue: list[tuple[dict[str, Any], int]] = [(root, 0)]
        while queue:
            cur, depth = queue.pop(0)
            out.append({**cur, "depth": depth})
            if depth >= bounded_depth:
                continue
            cur_id = str(cur.get("call_id") or "")
            children = sorted(
                by_parent.get(cur_id, []),
                key=lambda c: (str(c.get("started_at") or ""), str(c.get("call_id") or "")),
            )
            for child in children:
                child_id = _clean_optional_str(child.get("call_id"))
                if child_id and child_id not in visited:
                    visited.add(child_id)
                    queue.append((child, depth + 1))
        return out

    async def get_call_tree(
        self,
        call_id: str,
        *,
        max_depth: int = 16,
        router_requests_by_call_id: Mapping[str, list[dict[str, Any]]] | None = None,
        router_available: bool = True,
        router_error: str | None = None,
        pricing_config: PricingConfig | None = None,
    ) -> dict[str, Any] | None:
        rows = await self.get_call_tree_rows(call_id, max_depth=max_depth)
        if not rows:
            return None
        eff_pricing = pricing_config if pricing_config is not None else self._pricing_config
        return build_call_tree_payload(
            rows,
            router_requests_by_call_id=router_requests_by_call_id,
            router_available=router_available,
            router_error=router_error,
            pricing_config=eff_pricing,
        )

    async def compute_roi(
        self,
        *,
        range_key: str = "7d",
        now: datetime | None = None,
        pricing_config: PricingConfig | None = None,
    ) -> TelemetryRoiResponse:
        """Compute Hook & Guard Cost-vs-Catch ROI and context breakdown for an allowlisted range."""
        cleaned_range = range_key.strip().lower()
        if cleaned_range not in TELEMETRY_SUMMARY_RANGES:
            raise ValueError(
                f"Invalid telemetry ROI range {range_key!r}; expected one of: 24h, 7d, 30d"
            )
        typed_range: TelemetrySummaryRange = (
            "24h" if cleaned_range == "24h" else ("30d" if cleaned_range == "30d" else "7d")
        )
        cur = _ensure_utc(now) or datetime.now(timezone.utc)
        since = cur - TELEMETRY_SUMMARY_RANGES[typed_range]
        eff_pricing = pricing_config if pricing_config is not None else self._pricing_config
        rows: list[dict[str, Any]] = []
        if self._db is not None and hasattr(self._db, "list_turn_telemetry"):
            rows = await self.list_turns(limit=500, since=since)
        return compute_hook_guard_roi(
            rows,
            range_key=typed_range,
            retention_days=self._retention_days,
            since=since,
            pricing_config=eff_pricing,
        )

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
            summary = aggregate_telemetry_summary(
                [dict(r) for r in sql_rows],
                range_key=typed_range,
                retention_days=self._retention_days,
                since=since,
                is_pre_aggregated=True,
                pricing_config=eff_pricing,
                today=today_ref,
            )
        elif hasattr(self._db, "list_turn_telemetry"):
            raw_rows = await self._db.list_turn_telemetry(limit=500, since=since)
            summary = aggregate_telemetry_summary(
                [dict(r) for r in raw_rows],
                range_key=typed_range,
                retention_days=self._retention_days,
                since=since,
                is_pre_aggregated=False,
                pricing_config=eff_pricing,
                today=today_ref,
            )
        else:
            summary = aggregate_telemetry_summary(
                [],
                range_key=typed_range,
                retention_days=self._retention_days,
                since=since,
                pricing_config=eff_pricing,
                today=today_ref,
            )

        # Attach 2-year weekly anomaly alerts fail-soft from persisted rollups (no heavy refresh)
        try:
            weekly_buckets = await self.get_weekly_rollups(
                weeks=MAX_WEEKLY_ROLLUP_WEEKS,
                refresh=False,
                now=cur,
                pricing_config=eff_pricing,
            )
            raw_alerts = detect_weekly_anomalies(weekly_buckets)
            summary.weekly_anomalies = [WeeklyAnomalyAlert.model_validate(a) for a in raw_alerts]
        except Exception:
            log.debug("Weekly anomaly alert enrichment skipped", exc_info=True)
        return summary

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
