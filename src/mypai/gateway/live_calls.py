"""Strictly RAM-only ring buffer for ephemeral live LLM/harness call traces.

HARD INVARIANT:
- Never persists prompt text, thinking, assistant text previews, or tool payloads
  to PostgreSQL. Postgres ``principal_turn_telemetry`` remains strictly numeric
  and metadata-only.
- Every text/thinking/tool preview stored in RAM is secret-scrubbed via
  ``redact_trace_preview()`` and bounded in length, with TTL eviction and ring
  capacity bounds.
- Changes fan out onto ``UiEventBus`` SSE so ``#/sessions`` renders both
  ``mypai-gateway`` internal calls and Dagu ``omp-call`` / ``agy-call`` /
  ``llm-call`` runs with unified live visibility and abort support.
"""

from __future__ import annotations

import inspect
import logging
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from mypai.gateway.rpc_session_base import redact_trace_preview
from mypai.gateway.telemetry import sanitize_call_id
from mypai.rpc.process import iso_utc

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

DEFAULT_LIVE_CALL_MAX_ENTRIES = 200
DEFAULT_LIVE_CALL_TTL_SECONDS = 3600.0
MAX_LIVE_THINKING_CHARS = 8_192
MAX_LIVE_TEXT_PREVIEW_CHARS = 4_096
MAX_LIVE_TOOLS = 50
MAX_LIVE_TOOL_PREVIEW_CHARS = 400
MAX_LIVE_ERROR_CHARS = 500
VALID_LIVE_STATUSES: frozenset[str] = frozenset({"running", "done", "error", "cancelled"})

AbortCallback = Callable[[], Any | Awaitable[Any]]


def _utc_now_iso() -> str:
    return iso_utc(datetime.now(timezone.utc)) or ""


def _bounded_scrub(raw: Any, max_chars: int) -> str:
    if raw is None:
        return ""
    text = raw if isinstance(raw, str) else str(raw)
    if not text:
        return ""
    scrubbed = redact_trace_preview(text[: max_chars * 2])
    if len(scrubbed) <= max_chars:
        return scrubbed
    if max_chars <= 1:
        return "…"
    return scrubbed[: max_chars - 1].rstrip() + "…"


def _nn_int(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return 0
    return max(0, int(val))


def extract_dagu_ids_from_session(session_id: str | None) -> tuple[str | None, str | None]:
    """Parse ``dagu:<dag_name>:<run_id>`` into ``(dag_name, run_id)`` if present."""
    if not isinstance(session_id, str):
        return None, None
    cleaned = session_id.strip()
    if not cleaned.startswith("dagu:"):
        return None, None
    parts = cleaned.split(":", 2)
    if len(parts) != 3:
        return None, None
    dag_name = parts[1].strip() or None
    run_id = parts[2].strip() or None
    return dag_name, run_id


def sanitize_live_tools(raw_tools: Sequence[Any] | None) -> list[dict[str, Any]]:
    """Return bounded, secret-scrubbed tool execution trace items."""
    if not raw_tools or isinstance(raw_tools, (str, bytes)):
        return []
    out: list[dict[str, Any]] = []
    for idx, item in enumerate(raw_tools[:MAX_LIVE_TOOLS]):
        if not isinstance(item, Mapping):
            continue
        name = str(item.get("name") or item.get("tool_name") or "").strip()[:96]
        if not name:
            continue
        tool_id = str(item.get("id") or item.get("tool_id") or f"tool-{idx}").strip()[:128]
        status = str(item.get("status") or "running").strip().lower()
        if status not in ("running", "done", "error", "cancelled"):
            status = "running"
        dur_raw = item.get("duration_ms")
        dur_ms = (
            max(0, int(dur_raw))
            if isinstance(dur_raw, (int, float)) and not isinstance(dur_raw, bool)
            else None
        )
        preview = _bounded_scrub(
            item.get("preview") or item.get("args_preview") or item.get("output_preview") or "",
            MAX_LIVE_TOOL_PREVIEW_CHARS,
        )
        out.append(
            {
                "id": tool_id,
                "name": name,
                "status": status,
                "duration_ms": dur_ms,
                "preview": preview,
            }
        )
    return out


def normalize_live_tokens(
    tokens: Mapping[str, Any] | None = None,
    *,
    input_tokens: int | None = None,
    cached_input_tokens: int | None = None,
    output_tokens: int | None = None,
) -> dict[str, int]:
    """Normalize token usage dictionary for RAM live call snapshots."""
    src = tokens if isinstance(tokens, Mapping) else {}
    inp = _nn_int(
        input_tokens if input_tokens is not None else src.get("input", src.get("input_tokens", 0))
    )
    cached = _nn_int(
        cached_input_tokens
        if cached_input_tokens is not None
        else src.get("cached_input", src.get("cached_input_tokens", 0))
    )
    out = _nn_int(
        output_tokens
        if output_tokens is not None
        else src.get("output", src.get("output_tokens", 0))
    )
    return {
        "input": inp,
        "cached_input": cached,
        "output": out,
        "total": inp + out,
    }


@dataclass(slots=True)
class LiveCallRecord:
    """In-memory ephemeral live trace snapshot for one canonical ``CL-*`` call."""

    call_id: str
    parent_call_id: str | None = None
    root_session_class: str = "gateway"
    actor: str = "mypai-gateway"
    source: str = ""
    dag_name: str | None = None
    run_id: str | None = None
    session_id: str | None = None
    title: str | None = None
    model: str | None = None
    resolved_model: str | None = None
    lane: str | None = None
    runner: str | None = None
    tools: list[dict[str, Any]] = field(default_factory=list)
    thinking: str = ""
    text_preview: str = ""
    tokens: dict[str, int] = field(
        default_factory=lambda: {"input": 0, "cached_input": 0, "output": 0, "total": 0}
    )
    status: str = "running"
    error_summary: str | None = None
    started_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)
    finished_at: str | None = None
    duration_ms: int | None = None
    updated_mono: float = field(default_factory=time.monotonic)
    finished_mono: float | None = None

    def to_dict(self, *, abortable: bool = False) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "parent_call_id": self.parent_call_id,
            "root_session_class": self.root_session_class,
            "actor": self.actor,
            "source": self.source or self.actor,
            "dag_name": self.dag_name,
            "run_id": self.run_id,
            "session_id": self.session_id,
            "title": self.title,
            "model": self.model,
            "resolved_model": self.resolved_model or self.model,
            "lane": self.lane,
            "runner": self.runner,
            "tools": [dict(t) for t in self.tools],
            "thinking": self.thinking,
            "text_preview": self.text_preview,
            "tokens": dict(self.tokens),
            "status": self.status,
            "error_summary": self.error_summary,
            "abortable": bool(abortable and self.status == "running"),
            "started_at": self.started_at,
            "updated_at": self.updated_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
        }


class LiveCallRegistry:
    """Bounded RAM-only ring buffer with TTL eviction, abort callbacks, and SSE fan-out."""

    def __init__(
        self,
        *,
        event_bus: UiEventBus | None = None,
        max_entries: int = DEFAULT_LIVE_CALL_MAX_ENTRIES,
        ttl_seconds: float = DEFAULT_LIVE_CALL_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._event_bus = event_bus
        self._max_entries = max(10, int(max_entries))
        self._ttl_seconds = max(1.0, float(ttl_seconds))
        self._clock = clock
        self._records: OrderedDict[str, LiveCallRecord] = OrderedDict()
        self._abort_callbacks: dict[str, AbortCallback] = {}

    @property
    def max_entries(self) -> int:
        return self._max_entries

    @property
    def ttl_seconds(self) -> float:
        return self._ttl_seconds

    def _evict(self) -> None:
        now_mono = self._clock()
        expired_ids = [
            cid
            for cid, rec in self._records.items()
            if rec.status != "running"
            and rec.finished_mono is not None
            and (now_mono - rec.finished_mono) >= self._ttl_seconds
        ]
        for cid in expired_ids:
            self._records.pop(cid, None)
            self._abort_callbacks.pop(cid, None)

        while len(self._records) > self._max_entries:
            evict_id: str | None = None
            for cid, rec in self._records.items():
                if rec.status != "running":
                    evict_id = cid
                    break
            if evict_id is None:
                evict_id = next(iter(self._records))
            self._records.pop(evict_id, None)
            self._abort_callbacks.pop(evict_id, None)

    def register_abort(self, call_id: str, callback: AbortCallback) -> None:
        clean_id = sanitize_call_id(call_id)
        if clean_id:
            self._abort_callbacks[clean_id] = callback

    def unregister_abort(self, call_id: str) -> None:
        clean_id = sanitize_call_id(call_id)
        if clean_id:
            self._abort_callbacks.pop(clean_id, None)

    def upsert(
        self,
        *,
        call_id: str,
        parent_call_id: str | None = None,
        root_session_class: str | None = None,
        actor: str | None = None,
        source: str | None = None,
        dag_name: str | None = None,
        run_id: str | None = None,
        session_id: str | None = None,
        title: str | None = None,
        model: str | None = None,
        resolved_model: str | None = None,
        lane: str | None = None,
        runner: str | None = None,
        tools: Sequence[Any] | None = None,
        thinking: str | None = None,
        text_preview: str | None = None,
        tokens: Mapping[str, Any] | None = None,
        input_tokens: int | None = None,
        cached_input_tokens: int | None = None,
        output_tokens: int | None = None,
        status: str | None = None,
        error_summary: str | None = None,
        started_at: str | None = None,
        finished_at: str | None = None,
        duration_ms: int | None = None,
        publish: bool = True,
    ) -> dict[str, Any]:
        """Insert or update a scrubbed live call snapshot in RAM and publish SSE delta."""
        clean_id = sanitize_call_id(call_id)
        if clean_id is None:
            raise ValueError(f"Invalid call_id: {call_id!r}")

        self._evict()
        now_iso = _utc_now_iso()
        now_mono = self._clock()

        existing = self._records.get(clean_id)
        was_running = existing.status == "running" if existing is not None else False

        eff_session_id = (
            session_id.strip()
            if isinstance(session_id, str) and session_id.strip()
            else (existing.session_id if existing is not None else None)
        )
        parsed_dag, parsed_run = extract_dagu_ids_from_session(eff_session_id)
        eff_dag = (
            dag_name.strip()
            if isinstance(dag_name, str) and dag_name.strip()
            else (existing.dag_name if existing is not None and existing.dag_name else parsed_dag)
        )
        eff_run = (
            run_id.strip()
            if isinstance(run_id, str) and run_id.strip()
            else (existing.run_id if existing is not None and existing.run_id else parsed_run)
        )

        eff_status = (status or "").strip().lower()
        if eff_status not in VALID_LIVE_STATUSES:
            eff_status = existing.status if existing is not None else "running"

        if existing is None:
            eff_actor = (actor or source or "mypai-gateway").strip() or "mypai-gateway"
            eff_source = (source or eff_actor).strip() or eff_actor
            rec = LiveCallRecord(
                call_id=clean_id,
                parent_call_id=sanitize_call_id(parent_call_id),
                root_session_class=(root_session_class or "gateway").strip() or "gateway",
                actor=eff_actor,
                source=eff_source,
                dag_name=eff_dag,
                run_id=eff_run,
                session_id=eff_session_id,
                title=_bounded_scrub(title, 160) if title else None,
                model=model.strip() if isinstance(model, str) and model.strip() else None,
                resolved_model=(
                    resolved_model.strip()
                    if isinstance(resolved_model, str) and resolved_model.strip()
                    else None
                ),
                lane=lane.strip() if isinstance(lane, str) and lane.strip() else None,
                runner=runner.strip() if isinstance(runner, str) and runner.strip() else None,
                tools=sanitize_live_tools(tools),
                thinking=_bounded_scrub(thinking, MAX_LIVE_THINKING_CHARS),
                text_preview=_bounded_scrub(text_preview, MAX_LIVE_TEXT_PREVIEW_CHARS),
                tokens=normalize_live_tokens(
                    tokens,
                    input_tokens=input_tokens,
                    cached_input_tokens=cached_input_tokens,
                    output_tokens=output_tokens,
                ),
                status=eff_status,
                error_summary=(
                    _bounded_scrub(error_summary, MAX_LIVE_ERROR_CHARS) if error_summary else None
                ),
                started_at=(
                    started_at.strip()
                    if isinstance(started_at, str) and started_at.strip()
                    else now_iso
                ),
                updated_at=now_iso,
                finished_at=(
                    finished_at.strip()
                    if isinstance(finished_at, str) and finished_at.strip()
                    else (now_iso if eff_status != "running" else None)
                ),
                duration_ms=(
                    max(0, int(duration_ms))
                    if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool)
                    else None
                ),
                updated_mono=now_mono,
                finished_mono=now_mono if eff_status != "running" else None,
            )
            self._records[clean_id] = rec
        else:
            rec = existing
            if parent_call_id is not None:
                clean_parent = sanitize_call_id(parent_call_id)
                if clean_parent:
                    rec.parent_call_id = clean_parent
            if root_session_class and root_session_class.strip():
                rec.root_session_class = root_session_class.strip()
            if actor and actor.strip():
                rec.actor = actor.strip()
            if source and source.strip():
                rec.source = source.strip()
            rec.dag_name = eff_dag
            rec.run_id = eff_run
            rec.session_id = eff_session_id
            if title is not None and title.strip():
                rec.title = _bounded_scrub(title, 160)
            if model is not None and model.strip():
                rec.model = model.strip()
            if resolved_model is not None and resolved_model.strip():
                rec.resolved_model = resolved_model.strip()
            if lane is not None and lane.strip():
                rec.lane = lane.strip()
            if runner is not None and runner.strip():
                rec.runner = runner.strip()
            if tools is not None:
                rec.tools = sanitize_live_tools(tools)
            if thinking is not None:
                rec.thinking = _bounded_scrub(thinking, MAX_LIVE_THINKING_CHARS)
            if text_preview is not None:
                rec.text_preview = _bounded_scrub(text_preview, MAX_LIVE_TEXT_PREVIEW_CHARS)
            if (
                tokens is not None
                or input_tokens is not None
                or cached_input_tokens is not None
                or output_tokens is not None
            ):
                next_tok = normalize_live_tokens(
                    tokens,
                    input_tokens=input_tokens,
                    cached_input_tokens=cached_input_tokens,
                    output_tokens=output_tokens,
                )
                # Preserve monotonically non-decreasing counters on partial updates
                rec.tokens = {
                    "input": max(rec.tokens.get("input", 0), next_tok["input"]),
                    "cached_input": max(
                        rec.tokens.get("cached_input", 0), next_tok["cached_input"]
                    ),
                    "output": max(rec.tokens.get("output", 0), next_tok["output"]),
                    "total": max(rec.tokens.get("input", 0), next_tok["input"])
                    + max(rec.tokens.get("output", 0), next_tok["output"]),
                }
            rec.status = eff_status
            if error_summary is not None:
                rec.error_summary = (
                    _bounded_scrub(error_summary, MAX_LIVE_ERROR_CHARS)
                    if error_summary.strip()
                    else None
                )
            if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
                rec.duration_ms = max(0, int(duration_ms))
            rec.updated_at = now_iso
            rec.updated_mono = now_mono
            if eff_status != "running":
                rec.finished_at = (
                    finished_at.strip()
                    if isinstance(finished_at, str) and finished_at.strip()
                    else (rec.finished_at or now_iso)
                )
                if rec.finished_mono is None:
                    rec.finished_mono = now_mono
                self._abort_callbacks.pop(clean_id, None)
            else:
                rec.finished_at = None
                rec.finished_mono = None
            self._records.move_to_end(clean_id)

        self._evict()
        snapshot = rec.to_dict(abortable=clean_id in self._abort_callbacks)
        if publish and self._event_bus is not None:
            self._publish_update(
                snapshot,
                state_changed=(existing is None or was_running != (rec.status == "running")),
            )
        return snapshot

    def _publish_update(self, snapshot: dict[str, Any], *, state_changed: bool) -> None:
        if self._event_bus is None:
            return
        try:
            self._event_bus.publish("live_calls", snapshot)
            if state_changed and snapshot.get("root_session_class") == "gateway":
                gw_snap = self.gateway_roster_snapshot()
                self._event_bus.publish(
                    "sessions",
                    {
                        "name": "mypai-gateway",
                        "kind": "gateway",
                        "state": gw_snap["state"],
                        "busy": gw_snap["busy"],
                        "in_flight_count": gw_snap["in_flight_count"],
                        "active_model": gw_snap["active_model"],
                        "call_id": snapshot["call_id"],
                    },
                )
        except Exception:
            log.debug("Failed to publish live_calls SSE event", exc_info=True)

    async def abort(self, call_id: str) -> dict[str, Any]:
        """Invoke the registered abort callback for a running call and mark it cancelled."""
        clean_id = sanitize_call_id(call_id)
        if clean_id is None:
            return {"ok": False, "call_id": call_id, "aborted": False, "error": "Invalid call_id"}

        self._evict()
        rec = self._records.get(clean_id)
        cb = self._abort_callbacks.pop(clean_id, None)
        if rec is None and cb is None:
            return {
                "ok": False,
                "call_id": clean_id,
                "aborted": False,
                "error": f"Unknown live call {clean_id!r}",
            }
        if rec is not None and rec.status != "running" and cb is None:
            return {
                "ok": False,
                "call_id": clean_id,
                "aborted": False,
                "status": rec.status,
                "error": f"Live call {clean_id!r} is already {rec.status}",
            }

        aborted = False
        if cb is not None:
            try:
                res = cb()
                if inspect.isawaitable(res):
                    await res
                aborted = True
            except Exception as exc:
                log.warning("Abort callback for %s raised: %s", clean_id, exc)
                aborted = False

        if rec is not None:
            snap = self.upsert(
                call_id=clean_id,
                status="cancelled",
                error_summary="Aborted by principal",
                publish=True,
            )
            return {
                "ok": True,
                "call_id": clean_id,
                "aborted": aborted or True,
                "status": snap["status"],
                "live": snap,
            }
        return {"ok": True, "call_id": clean_id, "aborted": aborted, "status": "cancelled"}

    def get(self, call_id: str) -> dict[str, Any] | None:
        clean_id = sanitize_call_id(call_id)
        if clean_id is None:
            return None
        self._evict()
        rec = self._records.get(clean_id)
        if rec is None:
            return None
        return rec.to_dict(abortable=clean_id in self._abort_callbacks)

    def list_calls(
        self,
        *,
        root_session_class: str | None = None,
        dag_name: str | None = None,
        run_id: str | None = None,
        active_only: bool = False,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        self._evict()
        capped = max(1, min(int(limit), self._max_entries))
        out: list[dict[str, Any]] = []
        # Iterate newest-first (running calls first, then most recently updated)
        recs = list(self._records.values())
        recs.sort(key=lambda r: (r.status == "running", r.updated_mono), reverse=True)
        for rec in recs:
            if active_only and rec.status != "running":
                continue
            if root_session_class and rec.root_session_class != root_session_class:
                continue
            if dag_name and rec.dag_name != dag_name:
                continue
            if run_id and rec.run_id != run_id:
                continue
            out.append(rec.to_dict(abortable=rec.call_id in self._abort_callbacks))
            if len(out) >= capped:
                break
        return out

    def list_for_dagu(self, dag_name: str, run_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        """Return live/recent calls associated with a Dagu ``dag_name`` + ``run_id``."""
        return self.list_calls(dag_name=dag_name, run_id=run_id, limit=limit)

    def gateway_roster_snapshot(self, *, recent_limit: int = 20) -> dict[str, Any]:
        """Build the first-class ``mypai-gateway`` Sessions Roster entity snapshot."""
        self._evict()
        all_gw = self.list_calls(root_session_class="gateway", limit=self._max_entries)
        active = [c for c in all_gw if c["status"] == "running"]
        recent = [c for c in all_gw if c["status"] != "running"][: max(1, int(recent_limit))]

        active_models: list[str] = []
        active_tokens = {"input": 0, "cached_input": 0, "output": 0, "total": 0}
        for call in active:
            m = call.get("resolved_model") or call.get("model")
            if isinstance(m, str) and m and m not in active_models:
                active_models.append(m)
            tok = call.get("tokens")
            if isinstance(tok, Mapping):
                active_tokens["input"] += _nn_int(tok.get("input"))
                active_tokens["cached_input"] += _nn_int(tok.get("cached_input"))
                active_tokens["output"] += _nn_int(tok.get("output"))
                active_tokens["total"] += _nn_int(tok.get("total"))

        active_model = (
            active_models[0]
            if active_models
            else ((recent[0].get("resolved_model") or recent[0].get("model")) if recent else None)
        )
        busy = len(active) > 0
        state = "running" if busy else "idle"
        return {
            "id": "mypai-gateway",
            "entity": "mypai-gateway",
            "name": "mypai-gateway",
            "kind": "gateway",
            "root_session_class": "gateway",
            "state": state,
            "status": state,
            "busy": busy,
            "in_flight_count": len(active),
            "active_model": active_model,
            "active_models": active_models,
            "active_tokens": active_tokens,
            "active_calls": active,
            "recent_calls": recent,
            "live_endpoint": "/ui/sessions/live/gateway",
            "abort_endpoint_template": "/ui/sessions/gateway/abort/{call_id}",
            "read_only": True,
        }


__all__ = [
    "DEFAULT_LIVE_CALL_MAX_ENTRIES",
    "DEFAULT_LIVE_CALL_TTL_SECONDS",
    "AbortCallback",
    "LiveCallRecord",
    "LiveCallRegistry",
    "extract_dagu_ids_from_session",
    "normalize_live_tokens",
    "sanitize_live_tools",
]
