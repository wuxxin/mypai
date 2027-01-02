"""Interactive control-plane overview collector (/v1/overview and /ui/overview)."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.backends import ChatController, WorkflowTrigger
from mypai.gateway.board_schemas import serialize_board_card
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import BoardConfig, GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.informs import InformService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.schemas import PimReader, PimSummaryResponse
from mypai.gateway.telemetry import (
    TurnTelemetryService,
    compute_finished_agents,
)
from mypai.omp_mesh import probe_mesh_peers
from mypai.privacy import contains_private_path_cue, is_private_path
from mypai.rpc.process import (
    extract_session_id_from_file,
    iso_utc,
    read_omp_session_titles,
)

if TYPE_CHECKING:
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)

_AGY_PROBE_CACHE_TTL_SECONDS = 60.0
_AGY_PROBE_TIMEOUT_SECONDS = 8.0
_agy_probe_cache: tuple[float, dict[str, Any]] | None = None

AgyProbeFn = Callable[[], Awaitable[dict[str, Any]]]


async def _run_agy_call_probe(
    *, timeout_seconds: float = _AGY_PROBE_TIMEOUT_SECONDS
) -> dict[str, Any]:
    """Run bounded ``agy-call --probe`` liveness check (never stalls caller)."""
    agy_bin = shutil.which("agy-call")
    checked_at = iso_utc(datetime.now(timezone.utc))
    if not agy_bin:
        return {
            "ok": False,
            "skipped": False,
            "detail": "agy-call binary not found on PATH",
            "checked_at": checked_at,
        }
    t0 = time.monotonic()
    try:
        from mypai.gateway.role_auth import sanitize_child_gateway_env

        probe_env = sanitize_child_gateway_env(role="limited")
        proc = await asyncio.create_subprocess_exec(
            agy_bin,
            "--probe",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=probe_env,
        )
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
        except TimeoutError:
            proc.kill()
            try:
                await proc.wait()
            except Exception:
                pass
            ms = int(round((time.monotonic() - t0) * 1000.0))
            return {
                "ok": False,
                "skipped": False,
                "latency_ms": ms,
                "detail": f"agy-call --probe timed out after {timeout_seconds:.1f}s",
                "checked_at": checked_at,
            }
        ms = int(round((time.monotonic() - t0) * 1000.0))
        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        detail = (out_text or err_text or f"rc={proc.returncode}")[:240]
        return {
            "ok": proc.returncode == 0,
            "skipped": False,
            "latency_ms": ms,
            "detail": detail,
            "checked_at": checked_at,
        }
    except Exception as exc:
        ms = int(round((time.monotonic() - t0) * 1000.0))
        return {
            "ok": False,
            "skipped": False,
            "latency_ms": ms,
            "detail": f"probe error: {exc}"[:240],
            "checked_at": checked_at,
        }


def get_cached_headless_agy_probe(
    *, max_age_seconds: float = _AGY_PROBE_CACHE_TTL_SECONDS
) -> dict[str, Any]:
    """Return the latest cached ``headless-agy`` probe result without blocking (for /health)."""
    global _agy_probe_cache
    if _agy_probe_cache is None:
        return {"ok": None, "cached": False, "skipped": True, "detail": "not probed yet"}
    ts, data = _agy_probe_cache
    age = max(0.0, time.monotonic() - ts)
    return {
        **data,
        "cached": True,
        "stale": age > max_age_seconds,
        "age_s": round(age, 1),
    }


def reset_headless_agy_probe_cache() -> None:
    """Clear the module-level ``headless-agy`` probe cache (used in tests)."""
    global _agy_probe_cache
    _agy_probe_cache = None


async def probe_headless_agy_cached(
    *,
    ttl_seconds: float = _AGY_PROBE_CACHE_TTL_SECONDS,
    probe_fn: AgyProbeFn | None = None,
) -> dict[str, Any]:
    """Return a cached or freshly bounded ``agy-call --probe`` summary."""
    global _agy_probe_cache
    now_mono = time.monotonic()
    if probe_fn is None and _agy_probe_cache is not None:
        cached_at, cached_data = _agy_probe_cache
        if (now_mono - cached_at) < ttl_seconds:
            return {**cached_data, "cached": True}

    runner = probe_fn or _run_agy_call_probe
    try:
        fresh = await asyncio.wait_for(runner(), timeout=_AGY_PROBE_TIMEOUT_SECONDS + 1.0)
        if not isinstance(fresh, dict):
            fresh = {"ok": False, "skipped": False, "detail": "invalid probe payload"}
    except Exception as exc:
        fresh = {
            "ok": False,
            "skipped": False,
            "detail": f"probe error: {exc}"[:240],
            "checked_at": iso_utc(datetime.now(timezone.utc)),
        }
    result = {**fresh, "cached": False}
    _agy_probe_cache = (time.monotonic(), dict(fresh))
    return result


async def _probe_http_placeholder() -> dict[str, Any]:
    return {"ok": False, "skipped": True}


async def _probe_http(
    client: httpx.AsyncClient,
    url: str,
    *,
    auth: httpx.Auth | None = None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        resp = await client.get(url, auth=auth)
        ms = int(round((time.monotonic() - t0) * 1000.0))
        ok = resp.status_code < 400
        body: Any = None
        try:
            body = resp.json()
        except Exception:
            body = None
        return {"ok": ok, "status_code": resp.status_code, "latency_ms": ms, "body": body}
    except Exception as exc:
        ms = int(round((time.monotonic() - t0) * 1000.0))
        return {"ok": False, "status_code": None, "latency_ms": ms, "error": str(exc)[:120]}


async def read_omp_mesh_peers(
    daemon_dir: Path, *, build_label: str = "gateway-ui"
) -> list[dict[str, Any]]:
    """0-LLM Unix-socket probe of omp daemon.sock active agents room."""
    return await probe_mesh_peers(daemon_dir, build_label=build_label)


async def _read_omp_mesh_peers(config: GatewayConfig) -> list[dict[str, Any]]:
    return await read_omp_mesh_peers(config.omp_daemon_dir, build_label="gateway-ui")


def _epoch_to_iso(val: Any) -> str | None:
    if isinstance(val, (int, float)) and val > 0:
        ts = float(val) / 1000.0 if val > 10_000_000_000 else float(val)
        return iso_utc(datetime.fromtimestamp(ts, tz=timezone.utc))
    if isinstance(val, str) and val.strip():
        return val.strip()
    return None


def _serialize_event(ev: dict[str, Any]) -> dict[str, Any]:
    out = dict(ev)
    for key in ("created_at", "expires_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    if "type" not in out:
        out["type"] = out.get("caller_type")
    if "llm" not in out:
        out["llm"] = None
    if "session_id" not in out:
        out["session_id"] = None
    if "session_title" not in out:
        out["session_title"] = None
    return out


def compute_status_summary(
    *,
    agents: list[dict[str, Any]],
    running_workflows: int,
    unread_informs: int = 0,
    open_approvals: int = 0,
    open_asks: int = 0,
) -> dict[str, int]:
    """Compute canonical status counts shared across /v1/overview, WebUI (/ui), and Signal /status."""
    running = 0
    idle = 0
    for agent in agents:
        agent_type = str(agent.get("type") or "")
        if agent_type == "workflow":
            continue
        status = str(agent.get("status") or "").lower()
        busy = bool(agent.get("busy")) or status in ("running", "busy", "working")
        if busy:
            running += 1
        elif status not in ("stopped", "offline", "dead", "error", "disabled", "asleep"):
            idle += 1
    running += int(running_workflows)
    return {
        "running": running,
        "running_workflows": int(running_workflows),
        "idle": idle,
        "unread_informs": int(unread_informs),
        "open_approvals": int(open_approvals),
        "open_asks": int(open_asks),
    }


def format_status_ribbon(summary: dict[str, int]) -> str:
    """Render the canonical compact status ribbon."""
    running = int(summary.get("running", 0))
    running_wf = int(summary.get("running_workflows", 0))
    idle = int(summary.get("idle", 0))
    unread_informs = int(summary.get("unread_informs", 0))
    open_approvals = int(summary.get("open_approvals", 0))
    open_asks = int(summary.get("open_asks", 0))
    return (
        f"🤖 {running}({running_wf})/{idle} | "
        f"🔔 {unread_informs} · 🟡 {open_approvals} · ❓ {open_asks}"
    )


def compute_board_summary(
    cards: list[dict[str, Any]],
    board_config: BoardConfig,
) -> dict[str, Any]:
    """Compute serialized Work Board cards, column counts, WIP counters, and attention count."""
    serialized = [serialize_board_card(c) for c in cards]
    board_counts: dict[str, int] = {
        "ideas": 0,
        "backlog": 0,
        "planning": 0,
        "planned": 0,
        "needs_plan_ok": 0,
        "building": 0,
        "verifying": 0,
        "review": 0,
        "approved_to_ship": 0,
        "shipping": 0,
        "done": 0,
        "parked": 0,
    }
    local_planning = 0
    local_building = 0
    cloud_planning = 0
    cloud_building = 0
    cloud_verifying = 0

    _status_stage_map = {
        "planning": "plan",
        "building": "build",
        "verifying": "verify",
    }
    for card in serialized:
        st = str(card.get("status") or "")
        if st in board_counts:
            board_counts[st] += 1
        if st == "planned" and not bool(card.get("plan_approved", False)):
            board_counts["needs_plan_ok"] += 1
        active_stage = _status_stage_map.get(st)
        if active_stage is not None:
            routes = card.get("stage_routes")
            stage_spec = routes.get(active_stage) if isinstance(routes, dict) else None
            stage_lane = (
                str(stage_spec.get("lane") or "").upper()
                if isinstance(stage_spec, dict)
                else ("LOCAL" if card.get("privacy_scope") == "private_required" else "CLOUD")
            )
            if stage_lane == "LOCAL":
                if st == "planning":
                    local_planning += 1
                elif st == "building":
                    local_building += 1
            elif stage_lane == "CLOUD":
                if st == "planning":
                    cloud_planning += 1
                elif st == "building":
                    cloud_building += 1
                elif st == "verifying":
                    cloud_verifying += 1

    wip = {
        "local_planning": local_planning,
        "local_building": local_building,
        "local_planning_cap": int(board_config.wip_local_planning),
        "local_building_cap": int(board_config.wip_local_building),
        "cloud_planning": cloud_planning,
        "cloud_building": cloud_building,
        "cloud_verifying": cloud_verifying,
        "cloud_planning_cap": int(board_config.wip_cloud_planning),
        "cloud_building_cap": int(board_config.wip_cloud_building),
        "cloud_verifying_cap": int(board_config.wip_cloud_verifying),
    }
    in_flight_count = (
        board_counts["planning"]
        + board_counts["building"]
        + board_counts["verifying"]
        + board_counts["shipping"]
    )
    attention_count = board_counts["needs_plan_ok"] + board_counts["review"]
    active_count = in_flight_count + attention_count
    return {
        "cards": serialized,
        "counts": board_counts,
        "wip": wip,
        "attention_count": attention_count,
        "in_flight_count": in_flight_count,
        "active_count": active_count,
    }


def _parse_iso_epoch(raw: Any) -> float | None:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def _dedupe_canonical_turns(db_turns: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return canonical PG turn telemetry deduplicated strictly by exact ``call_id``."""
    canonical: list[dict[str, Any]] = []
    seen_call_ids: set[str] = set()
    for row in db_turns:
        cid = str(row.get("call_id") or "").strip()
        if cid:
            if cid in seen_call_ids:
                continue
            seen_call_ids.add(cid)
        canonical.append(row)
    canonical.sort(key=lambda item: str(item.get("started_at") or ""), reverse=True)
    return canonical


def compute_active_runs_summary(
    *,
    session_statuses: list[dict[str, Any]],
    rpc_telemetry: list[dict[str, Any]] | None = None,
    oneoff_turns: list[dict[str, Any]] | None = None,
    turns: list[dict[str, Any]] | None = None,
    board_summary: dict[str, Any],
) -> dict[str, int]:
    """Compute deterministic active session, turn, and board execution telemetry counts."""
    active_sessions = 0
    busy_sessions = 0
    for st in session_statuses:
        state = str(st.get("state") or "").lower()
        is_busy = bool(st.get("busy")) or state in ("busy", "running")
        is_active = bool(st.get("active")) or state in ("active", "waking", "running", "busy")
        if is_active:
            active_sessions += 1
        if is_busy:
            busy_sessions += 1

    if turns is not None:
        running_session_turns = 0
        running_non_session_turns = 0
        for item in turns:
            if str(item.get("status") or "").lower() != "running":
                continue
            ctype = str(item.get("caller_type") or "")
            src = str(item.get("source") or "")
            if ctype == "session" or src.startswith("session:"):
                running_session_turns += 1
            else:
                running_non_session_turns += 1
        running_turns = running_session_turns + running_non_session_turns
        active_board_cards = int(board_summary.get("in_flight_count") or 0)
        total_running = (
            max(busy_sessions, running_session_turns)
            + running_non_session_turns
            + active_board_cards
        )
    else:
        running_rpc_turns = sum(
            1
            for item in (rpc_telemetry or [])
            if str(item.get("status") or "").lower() == "running"
        )
        running_oneoff_turns = sum(
            1 for item in (oneoff_turns or []) if str(item.get("status") or "").lower() == "running"
        )
        running_turns = running_rpc_turns + running_oneoff_turns
        active_board_cards = int(board_summary.get("in_flight_count") or 0)
        total_running = (
            max(busy_sessions, running_rpc_turns) + running_oneoff_turns + active_board_cards
        )

    return {
        "active_sessions": active_sessions,
        "busy_sessions": busy_sessions,
        "running_turns": running_turns,
        "active_board_cards": active_board_cards,
        "total_running": total_running,
    }


async def _bridge_optional_get(
    bridge: Any,
    method_name: str,
    fallback_path: str,
) -> dict[str, Any] | None:
    fn = getattr(bridge, method_name, None)
    if callable(fn):
        res = await fn()
        return res if isinstance(res, dict) else None
    raw_get = getattr(bridge, "_get", None)
    if callable(raw_get):
        res = await raw_get(fallback_path)
        return res if isinstance(res, dict) else None
    return None


def _parse_router_slots(status_probe: dict[str, Any]) -> dict[str, Any] | None:
    if not status_probe.get("ok"):
        return None
    body = status_probe.get("body")
    if not isinstance(body, dict):
        return None

    active: int | None = None
    total: int | None = None
    if isinstance(body.get("slots"), list):
        slots_list = body["slots"]
        total = len(slots_list)
        active = sum(
            1
            for s in slots_list
            if isinstance(s, dict)
            and (
                bool(s.get("is_processing"))
                or str(s.get("state") or "").lower() in ("busy", "active", "processing")
            )
        )
    else:
        for k in ("active_slots", "slots_busy", "busy_slots", "active", "in_flight"):
            val = body.get(k)
            if isinstance(val, int) and not isinstance(val, bool):
                active = val
                break
        for k in ("total_slots", "slots_total", "max_slots", "concurrency", "n_parallel"):
            val = body.get(k)
            if isinstance(val, int) and not isinstance(val, bool):
                total = val
                break

    return {
        "available": True,
        "active": active if active is not None else 0,
        "total": total if total is not None else 0,
        "raw": body,
    }


def _as_dict(val: Any) -> dict[str, Any]:
    return val if isinstance(val, dict) else {}


def _build_inference_router_snapshot(
    *,
    router_probe: dict[str, Any],
    router_health_probe: dict[str, Any],
    router_usage_probe: dict[str, Any],
    router_status_probe: dict[str, Any],
    inference_models: list[dict[str, Any]],
    router_ui_url: str,
    router_base_url: str,
) -> dict[str, Any]:
    health_body = _as_dict(router_health_probe.get("body"))
    usage_body = _as_dict(router_usage_probe.get("body"))
    usage_services = _as_dict(usage_body.get("services"))
    usage_totals = _as_dict(usage_body.get("totals"))

    ok = bool(router_probe.get("ok") or router_health_probe.get("ok"))
    skipped = bool(router_probe.get("skipped") and router_health_probe.get("skipped"))
    services_health = _as_dict(health_body.get("services"))
    degraded = bool(services_health.get("degraded")) or health_body.get("status") == "degraded"
    status = "offline" if not ok else ("degraded" if degraded else "ok")

    backends: list[dict[str, Any]] = []
    backend_details = health_body.get("backend_details")
    if isinstance(backend_details, dict) and backend_details:
        for role, info in backend_details.items():
            if not isinstance(info, dict):
                continue
            svc_u = _as_dict(usage_services.get(role))
            backends.append(
                {
                    "role": str(info.get("role") or role),
                    "status": str(
                        info.get("status") or ("online" if info.get("online") else "offline")
                    ),
                    "enabled": bool(info.get("enabled", True)),
                    "online": bool(info.get("online", False)),
                    "port": info.get("port"),
                    "alias": info.get("alias"),
                    "active_calls": int(svc_u.get("calls_active") or 0),
                    "calls_24h": int(svc_u.get("calls") or 0),
                    "tokens_24h": int(svc_u.get("total_tokens") or 0),
                }
            )
    elif isinstance(health_body.get("backends"), dict):
        raw_backends: dict[str, Any] = health_body["backends"]
        expected_set = set(services_health.get("expected") or [])
        for role, state in raw_backends.items():
            if role.endswith("_path"):
                continue
            state_str = str(state or "unknown")
            enabled = state_str != "disabled" and (not expected_set or role in expected_set)
            svc_u = _as_dict(usage_services.get(role))
            backends.append(
                {
                    "role": str(role),
                    "status": state_str,
                    "enabled": enabled,
                    "online": state_str == "online",
                    "port": None,
                    "alias": None,
                    "active_calls": int(svc_u.get("calls_active") or 0),
                    "calls_24h": int(svc_u.get("calls") or 0),
                    "tokens_24h": int(svc_u.get("total_tokens") or 0),
                }
            )

    err_count = 0
    for err_map_key in ("errors_post", "errors_streaming"):
        err_map = usage_totals.get(err_map_key)
        if isinstance(err_map, dict):
            for v in err_map.values():
                if isinstance(v, (int, float)):
                    err_count += int(v)

    costs_map = _as_dict(usage_totals.get("costs"))
    usage_24h = {
        "calls": int(usage_totals.get("calls") or 0),
        "calls_active": int(usage_totals.get("calls_active") or 0),
        "input_tokens": int(usage_totals.get("input") or 0),
        "cached_input_tokens": int(usage_totals.get("cached_input") or 0),
        "output_tokens": int(usage_totals.get("output") or 0),
        "total_tokens": int(usage_totals.get("total_tokens") or 0),
        "cache_pct": round(float(usage_totals.get("cache_pct") or 0.0), 2),
        "total_duration_s": round(float(usage_totals.get("total_duration") or 0.0), 2),
        "estimated_cost_usd": round(
            float(costs_map.get("total_cost", usage_totals.get("total_cost", 0.0)) or 0.0),
            6,
        ),
        "errors": err_count,
    }

    raw_hierarchy = usage_body.get("models_hierarchy")
    models_hierarchy: list[dict[str, Any]] = (
        [item for item in raw_hierarchy if isinstance(item, dict)]
        if isinstance(raw_hierarchy, list)
        else []
    )

    return {
        "ok": ok,
        "skipped": skipped,
        "status": status,
        "degraded": degraded,
        "latency_ms": router_probe.get("latency_ms"),
        "ui_url": router_ui_url.rstrip("/") + "/ui",
        "base_url": router_base_url,
        "backends": backends,
        "slots": _parse_router_slots(router_status_probe),
        "models": inference_models,
        "usage_24h": usage_24h,
        "models_hierarchy": models_hierarchy,
    }


_PRIVATE_OVERVIEW_SOURCES: frozenset[str] = frozenset(
    {
        "pim",
        "biofeedback",
        "lifeos",
        "lifeos-ops",
        "session:lifeos-ops",
        "principal-chat",
        "session:principal-chat",
        "signal",
        "syncthing",
        "voice-notes",
        "voice_notes",
    }
)

_PRIVATE_SOURCE_PREFIXES: tuple[str, ...] = (
    "pim",
    "biofeedback",
    "lifeos",
    "session:lifeos",
    "session:principal-chat",
    "principal-chat",
    "signal",
    "syncthing",
    "voice-notes",
    "voice_notes",
    "personal-",
)

_PRIVATE_PROC_MARKERS: tuple[str, ...] = (
    "agent-private",
    "lifeos",
    "principal-chat",
    "signal-cli",
    "syncthing",
    "biofeedback",
    "mypai-pim",
)

_CHAT_PREVIEW_KEYS: frozenset[str] = frozenset(
    {
        "last_message",
        "last_reply",
        "last_user_message",
        "last_assistant_message",
        "preview",
        "last_preview",
        "recent_messages",
        "session_title",
        "cwd",
    }
)


def _is_private_source_str(raw: Any) -> bool:
    if not isinstance(raw, str):
        return False
    src = raw.strip().lower()
    if not src:
        return False
    if src in _PRIVATE_OVERVIEW_SOURCES or src.startswith(_PRIVATE_SOURCE_PREFIXES):
        return True
    if any(
        token in src for token in ("lifeos-ops", "principal-chat", ":lifeos", "/lifeos", "pim-sync")
    ):
        return True
    return False


def _is_private_overview_item(item: dict[str, Any]) -> bool:
    """Return True if an overview item belongs to a private source or references private paths."""
    if str(item.get("privacy_scope") or "").strip().lower() == "private_required":
        return True
    for src_key in ("source", "agent_id", "session_id", "harness_call"):
        if _is_private_source_str(item.get(src_key)):
            return True
    for chan_key in ("channel", "source_channel", "target_channel", "routing_target"):
        chan = str(item.get(chan_key) or "").strip().lower()
        if chan in ("signal", "messenger", "syncthing"):
            return True
    meta = item.get("metadata")
    if isinstance(meta, dict):
        if str(meta.get("privacy_scope") or "").strip().lower() == "private_required":
            return True
        if meta.get("private") is True:
            return True
        if _is_private_source_str(meta.get("session")):
            return True
        if str(meta.get("source_channel") or "").strip().lower() in (
            "signal",
            "messenger",
            "syncthing",
        ):
            return True
        meta_plan = meta.get("plan_file_path")
        if isinstance(meta_plan, str) and (
            is_private_path(meta_plan) or contains_private_path_cue(meta_plan) is not None
        ):
            return True
    for path_key in ("plan_file_path", "cwd"):
        pval = item.get(path_key)
        if isinstance(pval, str) and is_private_path(pval):
            return True
    for key in (
        "title",
        "body",
        "summary",
        "question",
        "note",
        "session_title",
        "plan_file_path",
        "error_summary",
        "harness_call",
        "cwd",
    ):
        val = item.get(key)
        if isinstance(val, str) and contains_private_path_cue(val) is not None:
            return True
    return False


def _is_private_proc_entry(proc: Any) -> bool:
    if not isinstance(proc, dict):
        return False
    for key in ("unit", "name", "comm", "exe", "cwd", "cmd", "cmdline"):
        val = proc.get(key)
        if isinstance(val, str):
            low = val.lower()
            if (
                any(marker in low for marker in _PRIVATE_PROC_MARKERS)
                or contains_private_path_cue(val) is not None
                or (key in ("cwd", "exe") and is_private_path(val))
            ):
                return True
        elif isinstance(val, list):
            joined = " ".join(str(x) for x in val)
            low = joined.lower()
            if (
                any(marker in low for marker in _PRIVATE_PROC_MARKERS)
                or contains_private_path_cue(joined) is not None
            ):
                return True
    args = proc.get("args")
    if isinstance(args, list):
        joined = " ".join(str(x) for x in args)
        low = joined.lower()
        if (
            any(marker in low for marker in _PRIVATE_PROC_MARKERS)
            or contains_private_path_cue(joined) is not None
        ):
            return True
    return False


def _filter_proc_tree_for_cloud(nodes: list[Any]) -> list[Any]:
    out: list[Any] = []
    for node in nodes:
        if _is_private_proc_entry(node):
            continue
        if isinstance(node, dict) and isinstance(node.get("children"), list):
            copy = dict(node)
            copy["children"] = _filter_proc_tree_for_cloud(node["children"])
            out.append(copy)
        else:
            out.append(node)
    return out


def _redact_procs_for_cloud(procs_data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Filter private host processes and command lines from mypai_procs for cloud callers."""
    if not isinstance(procs_data, dict):
        return procs_data
    out = dict(procs_data)
    out["redacted"] = True
    if isinstance(out.get("processes"), list):
        filtered = [p for p in out["processes"] if not _is_private_proc_entry(p)]
        out["processes"] = filtered
        if isinstance(out.get("summary"), dict):
            summary = dict(out["summary"])
            summary["total_processes"] = len(filtered)
            out["summary"] = summary
    if isinstance(out.get("procs"), list):
        out["procs"] = [p for p in out["procs"] if not _is_private_proc_entry(p)]
    if isinstance(out.get("tree"), list):
        out["tree"] = _filter_proc_tree_for_cloud(out["tree"])
    if isinstance(out.get("by_unit"), dict):
        clean_units: dict[str, Any] = {}
        for unit_name, unit_val in out["by_unit"].items():
            unit_low = str(unit_name).lower()
            if any(marker in unit_low for marker in _PRIVATE_PROC_MARKERS):
                continue
            if isinstance(unit_val, list):
                kept = [p for p in unit_val if not _is_private_proc_entry(p)]
                if kept:
                    clean_units[unit_name] = kept
            elif isinstance(unit_val, dict):
                if _is_private_proc_entry(unit_val):
                    continue
                unit_copy = dict(unit_val)
                if isinstance(unit_copy.get("processes"), list):
                    unit_copy["processes"] = [
                        p for p in unit_copy["processes"] if not _is_private_proc_entry(p)
                    ]
                clean_units[unit_name] = unit_copy
            else:
                clean_units[unit_name] = unit_val
        out["by_unit"] = clean_units
    if isinstance(out.get("mypai"), dict):
        out["mypai"] = _redact_procs_for_cloud(out["mypai"])
    return out


def _redact_chat_summary_for_cloud(chat_summary: dict[str, Any]) -> dict[str, Any]:
    """Strip private chat previews, titles, and private paths from chat overview for cloud callers."""
    redacted = {k: v for k, v in chat_summary.items() if k not in _CHAT_PREVIEW_KEYS}
    redacted["redacted"] = True
    return redacted


def _redact_agent_for_cloud(agent: dict[str, Any]) -> dict[str, Any]:
    """Strip private CWD and session titles from private agents for cloud callers."""
    out = dict(agent)
    cwd = out.get("cwd")
    aid = str(out.get("id") or "").lower()
    is_priv = (
        aid in ("session:principal-chat", "session:lifeos-ops")
        or _is_private_source_str(aid)
        or _is_private_source_str(out.get("source"))
        or (isinstance(cwd, str) and is_private_path(cwd))
        or contains_private_path_cue(str(out.get("title") or "")) is not None
        or contains_private_path_cue(str(out.get("session_title") or "")) is not None
    )
    if is_priv:
        out["cwd"] = None
        if aid.startswith("session:"):
            out["title"] = aid.split(":", 1)[1]
            out["session_title"] = None
        else:
            out["title"] = str(out.get("id") or "local-agent")
            out["session_title"] = None
    return out


async def build_overview(
    *,
    config: GatewayConfig,
    db: GatewayDatabase | None,
    channel: ChannelAdapter,
    approvals: ApprovalService,
    asks: AskService | None = None,
    informs: InformService | None = None,
    chat: ChatController | None = None,
    sessions: NamedSessionManager | None = None,
    presence: PrincipalPresenceState | None = None,
    routing: PrincipalRoutingEngine | None = None,
    workflows: WorkflowTrigger | None = None,
    pim: PimReader | None = None,
    started_at: datetime,
    probe_external: bool = True,
    include_host: bool = True,
    cloud_restricted: bool = False,
    last_event_ts: str | None = None,
    agy_probe_fn: AgyProbeFn | None = None,
) -> dict[str, Any]:
    """Assemble the unified control-plane snapshot for GET /v1/overview and GET /ui/overview."""
    now = datetime.now(timezone.utc)
    uptime_s = round((now - started_at).total_seconds(), 1)

    db_ok = await db.ping() if db is not None and hasattr(db, "ping") else False
    sse_ok = bool(getattr(channel, "sse_connected", True))

    router_probe: dict[str, Any] = {"ok": False, "skipped": True}
    router_health_probe: dict[str, Any] = {"ok": False, "skipped": True}
    router_usage_probe: dict[str, Any] = {"ok": False, "skipped": True}
    router_status_probe: dict[str, Any] = {"ok": False, "skipped": True}
    pulse_probe: dict[str, Any] = {"ok": False, "skipped": True}
    dagu_probe: dict[str, Any] = {"ok": False, "skipped": True}
    syncthing_probe: dict[str, Any] = {"ok": False, "skipped": True}
    headless_agy_probe: dict[str, Any] = {"ok": None, "skipped": True, "cached": False}
    mesh_peers: list[dict[str, Any]] = []
    active_workflow_runs: list[dict[str, Any]] = []
    mypai_units: dict[str, Any] | None = None
    local_inference_units: dict[str, Any] | None = None
    mypai_procs: dict[str, Any] | None = None
    local_inference_procs: dict[str, Any] | None = None
    inference_host: dict[str, Any] | None = None
    mobile_devices: dict[str, Any] | None = None

    if probe_external:
        dagu_auth = (
            httpx.BasicAuth(config.dagu_auth_user, config.dagu_auth_password)
            if config.dagu_auth_password
            else None
        )
        router_root = config.router_base_url.rstrip("/").removesuffix("/v1")
        router_url = f"{config.router_base_url.rstrip('/')}/models"
        router_health_url = f"{router_root}/health"
        router_usage_url = f"{router_root}/v1/usage?range=1d"
        router_status_url = f"{router_root}/v1/status"
        pulse_url = f"{config.ui.pulse_url.rstrip('/')}/healthz"
        dagu_url = f"{config.dagu_base_url.rstrip('/')}/api/v1/health"
        syncthing_url = f"{config.ui.syncthing_url.rstrip('/')}/rest/noauth/health"

        async def _empty_none() -> None:
            return None

        has_bridge = include_host and routing is not None and hasattr(routing, "desktop_bridge")
        bridge = routing.desktop_bridge if has_bridge and routing is not None else None
        units_coro = bridge.get_mypai_units() if bridge is not None else _empty_none()
        inf_units_coro = (
            _bridge_optional_get(
                bridge, "get_local_inference_units", "/v1/mypai?target=local-inference"
            )
            if bridge is not None
            else _empty_none()
        )
        procs_coro = bridge.get_mypai_procs() if bridge is not None else _empty_none()
        inf_procs_coro = (
            _bridge_optional_get(
                bridge, "get_local_inference_procs", "/v1/proc?slice=local-inference"
            )
            if bridge is not None
            else _empty_none()
        )
        inf_host_coro = (
            _bridge_optional_get(bridge, "get_inference_host", "/v1/inference-host")
            if bridge is not None
            else _empty_none()
        )
        devices_coro = (
            _bridge_optional_get(bridge, "get_devices", "/v1/devices")
            if bridge is not None
            else _empty_none()
        )

        async with httpx.AsyncClient(timeout=httpx.Timeout(1.5, connect=0.8)) as client:
            probes = await asyncio.gather(
                _probe_http(client, router_url) if include_host else _probe_http_placeholder(),
                _probe_http(client, pulse_url) if include_host else _probe_http_placeholder(),
                _probe_http(client, dagu_url, auth=dagu_auth)
                if include_host
                else _probe_http_placeholder(),
                _probe_http(client, syncthing_url) if include_host else _probe_http_placeholder(),
                _read_omp_mesh_peers(config),
                workflows.active_runs() if workflows is not None else asyncio.sleep(0, result=[]),
                units_coro,
                procs_coro,
                inf_units_coro,
                inf_procs_coro,
                inf_host_coro,
                _probe_http(client, router_health_url)
                if include_host
                else _probe_http_placeholder(),
                _probe_http(client, router_usage_url)
                if include_host
                else _probe_http_placeholder(),
                _probe_http(client, router_status_url)
                if include_host
                else _probe_http_placeholder(),
                devices_coro,
                probe_headless_agy_cached(probe_fn=agy_probe_fn)
                if include_host
                else _probe_http_placeholder(),
                return_exceptions=True,
            )
        if isinstance(probes[0], dict):
            router_probe = probes[0]
        if isinstance(probes[1], dict):
            pulse_probe = probes[1]
        if isinstance(probes[2], dict):
            dagu_probe = probes[2]
        if isinstance(probes[3], dict):
            syncthing_probe = probes[3]
        if isinstance(probes[4], list):
            mesh_peers = probes[4]
        if isinstance(probes[5], list):
            active_workflow_runs = probes[5]
        if isinstance(probes[6], dict):
            mypai_units = probes[6]
        if isinstance(probes[7], dict):
            mypai_procs = probes[7]
        if isinstance(probes[8], dict):
            local_inference_units = probes[8]
        if isinstance(probes[9], dict):
            local_inference_procs = probes[9]
        if isinstance(probes[10], dict):
            inference_host = probes[10]
        if isinstance(probes[11], dict):
            router_health_probe = probes[11]
        if isinstance(probes[12], dict):
            router_usage_probe = probes[12]
        if isinstance(probes[13], dict):
            router_status_probe = probes[13]
        if isinstance(probes[14], dict):
            mobile_devices = probes[14]
        if isinstance(probes[15], dict):
            headless_agy_probe = probes[15]

    # Collect open approvals, asks, informs, and recent gateway events
    open_approvals: list[dict[str, Any]] = []
    if hasattr(approvals, "list_open_approvals"):
        try:
            open_approvals = await approvals.list_open_approvals()
        except Exception:
            open_approvals = []
    elif hasattr(approvals, "list_active_pending"):
        try:
            open_approvals = await approvals.list_active_pending()
        except Exception:
            open_approvals = []

    open_asks: list[dict[str, Any]] = []
    if asks is not None and hasattr(asks, "list_open_asks"):
        try:
            open_asks = await asks.list_open_asks()
        except Exception:
            open_asks = []

    recent_informs: list[dict[str, Any]] = []
    work_complete_enabled = bool(config.routing.work_complete_enabled)
    if informs is not None:
        try:
            recent_informs = await informs.list_informs(limit=50)
        except Exception:
            recent_informs = []
        try:
            work_complete_enabled = await informs.is_work_complete_enabled()
        except Exception:
            pass
    unread_informs = [
        it
        for it in recent_informs
        if it.get("read_at") is None and it.get("delivery_status") != "suppressed"
    ]

    recent_events: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "fetch_recent_gateway_events"):
        try:
            rows = await db.fetch_recent_gateway_events(limit=30)
            recent_events = [_serialize_event(r) for r in rows]
        except Exception:
            recent_events = []

    # Build unified flat `ps`-like agents & sessions table
    agents: list[dict[str, Any]] = []
    session_statuses = (
        sessions.status() if sessions is not None else ([chat.status()] if chat is not None else [])
    )
    omp_session_titles = read_omp_session_titles()
    seen_pids: set[int] = set()
    for st in session_statuses:
        pid = st.get("pid")
        if isinstance(pid, int):
            seen_pids.add(pid)
        sess_name = str(st.get("name") or "chat")
        sid = st.get("session_id")
        sid_str = str(sid).strip() if isinstance(sid, str) and sid.strip() else None
        raw_stitle = st.get("session_title")
        stitle = (
            str(raw_stitle).strip()
            if isinstance(raw_stitle, str) and raw_stitle.strip()
            else (omp_session_titles.get(sid_str) if sid_str else None)
        )
        raw_lane = str(st.get("lane") or "").strip().lower()
        sess_backend = str(st.get("backend") or "").strip().lower()
        if raw_lane in ("cloud", "local"):
            sess_llm = raw_lane
        elif sess_backend == "headless-agy" or "agy" in sess_name.lower():
            sess_llm = "cloud"
        else:
            sess_llm = "local"
        sess_source = (
            f"{pid}/agy"
            if isinstance(pid, int) and sess_llm == "cloud"
            else (f"{pid}/omp" if isinstance(pid, int) else f"session/{sess_name}")
        )
        agents.append(
            {
                "id": f"session:{sess_name}",
                "pid": pid,
                "source": sess_source,
                "type": "headless-harness",
                "llm": sess_llm,
                "lane": sess_llm,
                "created_at": st.get("started_at"),
                "kind": str(st.get("kind") or "session"),
                "title": stitle or sess_name,
                "session_id": sid_str,
                "session_title": stitle,
                "status": str(st.get("state") or "idle").lower(),
                "busy": bool(st.get("busy")),
                "cwd": st.get("cwd"),
                "owner": "gateway",
                "peers_role": st.get("peers_role"),
                "approver": st.get("approver"),
                "turn_count": st.get("turn_count", 0),
                "idle_remaining_s": st.get("idle_remaining_s"),
                "start": st.get("start"),
            }
        )

    for peer in mesh_peers:
        pid = peer.get("pid")
        if isinstance(pid, int) and pid in seen_pids:
            continue
        raw_state = peer.get("state")
        state_obj: dict[str, Any] = raw_state if isinstance(raw_state, dict) else {}
        peer_sid = str(
            state_obj.get("sessionId") or peer.get("sessionId") or ""
        ).strip() or extract_session_id_from_file(
            state_obj.get("sessionFile") or peer.get("sessionFile")
        )
        db_title = omp_session_titles.get(peer_sid) if peer_sid else None
        raw_title = str(state_obj.get("title") or peer.get("title") or "").strip()
        is_gui = "antigravity" in raw_title.lower()
        harness = "antigravity" if is_gui else "omp"
        session_title = db_title or (raw_title if raw_title and raw_title != f"pid:{pid}" else None)
        display_title = session_title or raw_title or f"pid:{pid}"
        agents.append(
            {
                "id": f"pid:{pid}",
                "pid": pid,
                "source": f"{pid}/{harness}" if pid is not None else harness,
                "type": "interactive-gui" if is_gui else "interactive-terminal",
                "llm": "cloud" if is_gui else "local",
                "created_at": _epoch_to_iso(
                    state_obj.get("createdAt") or state_obj.get("lastActivity")
                ),
                "title": display_title,
                "session_id": peer_sid,
                "session_title": session_title,
                "status": str(state_obj.get("status") or "active").lower(),
                "busy": str(state_obj.get("status") or "").lower()
                in ("running", "busy", "working"),
                "cwd": state_obj.get("cwd") or state_obj.get("project"),
                "owner": "external",
                "peers_role": None,
                "approver": None,
                "turn_count": None,
                "idle_remaining_s": None,
                "start": "interactive",
            }
        )

    for run in active_workflow_runs:
        full_run_id = str(run.get("dagRunId", "") or "")
        short_id = full_run_id[:8]
        wf_name = str(run.get("name") or "workflow")
        worker_hint = f"{wf_name} {run.get('workerId') or ''}".lower()
        display_title = wf_name
        raw_labels = run.get("labels")
        if isinstance(raw_labels, list):
            for lbl in raw_labels:
                if isinstance(lbl, str) and lbl.lower().startswith("card_id="):
                    card_val = lbl.split("=", 1)[1].strip()
                    if card_val:
                        short_card = (
                            f"WK-{card_val[-4:]}" if len(card_val) >= 4 else card_val.upper()
                        )
                        display_title = f"{short_card} · {wf_name}"
                    break
        agents.append(
            {
                "id": f"dagu:{wf_name}/{short_id}",
                "pid": None,
                "source": f"{short_id or wf_name}/dagu",
                "type": "workflow",
                "llm": "cloud" if "cloud" in worker_hint else "local",
                "created_at": run.get("startedAt"),
                "title": display_title,
                "session_id": f"dagu:{wf_name}:{full_run_id}" if full_run_id else None,
                "session_title": display_title,
                "status": str(run.get("status") or "running").lower(),
                "busy": str(run.get("status") or "").lower() == "running",
                "cwd": None,
                "owner": "dagu",
                "peers_role": None,
                "approver": None,
                "turn_count": None,
                "idle_remaining_s": None,
                "start": "dagu",
            }
        )

    # Combine open pending approvals + asks into one clean view
    open_requests: list[dict[str, Any]] = []
    for ap in open_approvals:
        open_requests.append(
            {
                "id": ap["id"],
                "kind": "approval",
                "status": ap.get("status", "pending"),
                "risk": ap.get("risk", "normal"),
                "urgency": ap.get("urgency")
                or ("urgent" if ap.get("risk") == "high" else "normal"),
                "source": ap.get("source", ""),
                "title": ap.get("title", ""),
                "summary": ap.get("summary", ""),
                "tool_call_id": ap.get("tool_call_id"),
                "parent_tool_call_id": ap.get("parent_tool_call_id"),
                "plan_file_path": ap.get("plan_file_path"),
                "ui_surface": ap.get("ui_surface"),
                "llm": (ap.get("metadata") or {}).get("llm")
                if isinstance(ap.get("metadata"), dict)
                else None,
                "session_id": ap.get("session_id"),
                "session_title": ap.get("session_title"),
                "target_channel": ap.get("target_channel"),
                "routing_target": ap.get("routing_target") or ap.get("channel"),
                "routing_reason": ap.get("routing_reason"),
                "delegated_to": ap.get("delegated_to"),
                "expires_at": ap.get("expires_at"),
                "created_at": ap.get("created_at"),
            }
        )
    for ak in open_asks:
        open_requests.append(
            {
                "id": ak["id"],
                "kind": ak.get("kind") or "ask",
                "status": ak.get("status", "pending"),
                "risk": "normal",
                "urgency": ak.get("urgency") or "normal",
                "source": ak.get("source", ""),
                "title": ak.get("question", ""),
                "summary": ak.get("summary", ""),
                "options": ak.get("options") or [],
                "allow_multiple": bool(ak.get("allow_multiple", False)),
                "ui_surface": ak.get("ui_surface"),
                "llm": (ak.get("metadata") or {}).get("llm")
                if isinstance(ak.get("metadata"), dict)
                else None,
                "session_id": ak.get("session_id"),
                "session_title": ak.get("session_title"),
                "target_channel": ak.get("target_channel"),
                "routing_target": ak.get("routing_target") or ak.get("channel"),
                "routing_reason": ak.get("routing_reason"),
                "delegated_to": ak.get("delegated_to"),
                "expires_at": ak.get("expires_at"),
                "created_at": ak.get("created_at"),
            }
        )

    # Collect last 15 resolved approvals & asks for Recent History
    recent_history: list[dict[str, Any]] = []
    _open_statuses = {"pending"}
    if hasattr(approvals, "list_approvals"):
        try:
            all_aps = await approvals.list_approvals()
            for ap in all_aps:
                if str(ap.get("status") or "") not in _open_statuses:
                    recent_history.append(
                        {
                            "id": ap["id"],
                            "kind": "approval",
                            "status": ap.get("status", ""),
                            "risk": ap.get("risk", "normal"),
                            "source": ap.get("source", ""),
                            "title": ap.get("title", ""),
                            "resolved_by": ap.get("resolved_by"),
                            "resolved_at": ap.get("resolved_at") or ap.get("created_at"),
                            "note": ap.get("note"),
                            "delegated_to": ap.get("delegated_to"),
                            "delegation_verdict": ap.get("delegation_verdict"),
                            "session_id": ap.get("session_id"),
                            "session_title": ap.get("session_title"),
                        }
                    )
        except Exception:
            pass
    if asks is not None and hasattr(asks, "list_asks"):
        try:
            all_asks = await asks.list_asks()
            for ak in all_asks:
                if str(ak.get("status") or "") not in _open_statuses:
                    ans = ak.get("answer")
                    if not ans and ak.get("selected_options"):
                        ans = ", ".join(str(x) for x in ak["selected_options"])
                    recent_history.append(
                        {
                            "id": ak["id"],
                            "kind": ak.get("kind") or "ask",
                            "status": ak.get("status", ""),
                            "risk": "normal",
                            "source": ak.get("source", ""),
                            "title": ak.get("question", ""),
                            "resolved_by": ak.get("resolved_by"),
                            "resolved_at": ak.get("resolved_at") or ak.get("created_at"),
                            "note": ans,
                            "delegated_to": ak.get("delegated_to"),
                            "delegation_verdict": ak.get("delegation_verdict"),
                            "session_id": ak.get("session_id"),
                            "session_title": ak.get("session_title"),
                        }
                    )
        except Exception:
            pass
    recent_history.sort(key=lambda item: str(item.get("resolved_at") or ""), reverse=True)
    recent_history = recent_history[:15]

    db_turns: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "list_turn_telemetry"):
        try:
            db_turns = await TurnTelemetryService(db).list_turns(limit=100)
        except Exception:
            db_turns = []

    # Surface running or recently-active (<= 30m idle) interactive-gui conversations
    # (e.g., Antigravity GUI between turns) in agents[] right alongside idle gateway sessions.
    now_epoch = now.timestamp()
    gui_idle_window_s = 1800.0
    seen_gui_ids: set[str] = set()
    for t in db_turns:
        ctype = str(t.get("caller_type") or "").lower()
        src = str(t.get("source") or "").strip()
        if ctype != "interactive-gui" and src != "agy:interactive":
            continue
        raw_st = str(t.get("status") or "").lower()
        is_running = raw_st == "running"
        if not is_running:
            if raw_st not in ("done", "completed"):
                continue
            ref_epoch = _parse_iso_epoch(t.get("finished_at")) or _parse_iso_epoch(
                t.get("started_at")
            )
            if ref_epoch is None or (now_epoch - ref_epoch) > gui_idle_window_s:
                continue
        sid = str(t.get("session_id") or "").strip()
        cid = str(t.get("call_id") or "").strip()
        short_id = (sid[:8] if sid else cid[-8:]) or "agy"
        agent_id = f"agy:{short_id}"
        if agent_id in seen_gui_ids:
            continue
        seen_gui_ids.add(agent_id)
        model_name = str(t.get("resolved_model") or t.get("model") or "").strip() or None
        raw_meta = t.get("metadata")
        meta_dict = raw_meta if isinstance(raw_meta, dict) else {}
        raw_pt = meta_dict.get("planner_turns")
        planner_turns = (
            int(raw_pt) if isinstance(raw_pt, int) and not isinstance(raw_pt, bool) else None
        )
        raw_title = str(t.get("title") or "").strip()
        display_title = raw_title or f"Antigravity ({short_id})"
        agents.append(
            {
                "id": agent_id,
                "pid": None,
                "source": src or "agy:interactive",
                "type": "interactive-gui",
                "llm": model_name or "cloud",
                "created_at": t.get("started_at"),
                "kind": "interactive-gui",
                "title": display_title,
                "session_id": sid or cid or None,
                "session_title": display_title,
                "status": "running" if is_running else "idle",
                "busy": is_running,
                "cwd": None,
                "owner": "external",
                "peers_role": None,
                "approver": None,
                "turn_count": planner_turns,
                "idle_remaining_s": None,
                "start": "interactive",
            }
        )

    # Surface running workflow turns from db_turns when Dagu active_runs() missed/timed out
    # or when a workflow ran directly; enrich matching active Dagu roster rows instead of duplicating.
    seen_workflow_keys: set[str] = set()
    for ag in agents:
        if ag.get("type") != "workflow":
            continue
        ag_sid = str(ag.get("session_id") or "").strip()
        if ag_sid:
            seen_workflow_keys.add(ag_sid)
        ag_id = str(ag.get("id") or "").strip()
        if ag_id:
            seen_workflow_keys.add(ag_id)

    for t in db_turns:
        if str(t.get("status") or "").lower() != "running":
            continue
        ctype = str(t.get("caller_type") or "").lower()
        src = str(t.get("source") or "").strip()
        sid = str(t.get("session_id") or "").strip()
        if (
            ctype != "workflow"
            and not src.lower().startswith(("workflow:", "dagu:", "board:", "decision:"))
            and not sid.startswith("dagu:")
        ):
            continue

        cid = str(t.get("call_id") or "").strip()
        wf_name = ""
        full_run_id = ""
        if sid.startswith("dagu:"):
            rest = sid[len("dagu:") :]
            if ":" in rest:
                wf_name, full_run_id = rest.split(":", 1)
            elif "/" in rest:
                wf_name, full_run_id = rest.split("/", 1)
        if not wf_name and src.lower().startswith(("workflow:", "board:", "decision:")):
            wf_name = src.split(":", 1)[1].strip()
        if not wf_name and src.lower().startswith("dagu:"):
            wf_name = src.split(":", 1)[1].strip().split("/", 1)[0]
        wf_name = wf_name.strip() or "workflow"

        model_name = str(t.get("resolved_model") or t.get("model") or "").strip() or None
        raw_title = str(t.get("title") or "").strip()

        matched_agent: dict[str, Any] | None = None
        for ag in agents:
            if ag.get("type") != "workflow":
                continue
            if sid and ag.get("session_id") == sid:
                matched_agent = ag
                break
            if not sid and str(ag.get("id") or "").startswith(f"dagu:{wf_name}/"):
                matched_agent = ag
                break

        if matched_agent is not None:
            if raw_title:
                matched_agent["title"] = raw_title
                matched_agent["session_title"] = raw_title
            if model_name:
                matched_agent["llm"] = model_name
            continue

        if full_run_id:
            short_id = full_run_id[:8]
            agent_id = f"dagu:{wf_name}/{short_id}"
            session_key = f"dagu:{wf_name}:{full_run_id}"
            owner = "dagu"
            start_kind = "dagu"
            row_source = f"{short_id}/dagu"
        else:
            short_id = (cid[-8:] if cid else wf_name) or "run"
            agent_id = f"workflow:{wf_name}/{short_id}"
            session_key = sid or cid or src
            owner = "workflow"
            start_kind = "workflow"
            row_source = src or f"workflow:{wf_name}"

        dedupe_key = session_key or agent_id
        if dedupe_key in seen_workflow_keys or agent_id in seen_workflow_keys:
            continue
        seen_workflow_keys.add(dedupe_key)
        seen_workflow_keys.add(agent_id)

        display_title = raw_title or wf_name
        agents.append(
            {
                "id": agent_id,
                "pid": None,
                "source": row_source,
                "type": "workflow",
                "llm": model_name or str(t.get("lane") or "local"),
                "created_at": t.get("started_at"),
                "title": display_title,
                "session_id": session_key or None,
                "session_title": display_title,
                "status": "running",
                "busy": True,
                "cwd": None,
                "owner": owner,
                "peers_role": None,
                "approver": None,
                "turn_count": None,
                "idle_remaining_s": None,
                "start": start_kind,
            }
        )

    unified_turns = _dedupe_canonical_turns(db_turns)
    finished_agents = compute_finished_agents(db_turns, active_agents=agents, limit=5)
    oneoffs = [
        t
        for t in db_turns
        if str(t.get("caller_type") or "") != "session"
        and not str(t.get("source") or "").startswith("session:")
    ]

    decision_audit: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "list_decision_audit"):
        try:
            raw_audits = await db.list_decision_audit(limit=30)
            for row in raw_audits:
                if not isinstance(row, dict):
                    continue
                created = row.get("created_at")
                created_iso = (
                    iso_utc(created)
                    if isinstance(created, datetime)
                    else (str(created) if created else None)
                )
                raw_checks = row.get("checks_json")
                if isinstance(raw_checks, str):
                    try:
                        parsed_checks = json.loads(raw_checks)
                        checks = (
                            [str(c) for c in parsed_checks]
                            if isinstance(parsed_checks, list)
                            else []
                        )
                    except Exception:
                        checks = []
                elif isinstance(raw_checks, list):
                    checks = [str(c) for c in raw_checks]
                else:
                    checks = []
                decision_audit.append(
                    {
                        "id": str(row.get("id") or ""),
                        "kind": str(row.get("kind") or ""),
                        "origin_type": str(row.get("origin_type") or ""),
                        "source": str(row.get("source") or ""),
                        "risk_level": str(row.get("risk_level") or "normal"),
                        "policy_mode": str(row.get("policy_mode") or "human_only"),
                        "judge_name": row.get("judge_name"),
                        "decision": str(row.get("decision") or ""),
                        "confidence": row.get("confidence"),
                        "reason": str(row.get("reason") or ""),
                        "cited_rule": row.get("cited_rule"),
                        "checks": checks,
                        "auto_resolved": bool(row.get("auto_resolved")),
                        "target_entity_id": row.get("target_entity_id"),
                        "duration_ms": row.get("duration_ms"),
                        "created_at": created_iso,
                    }
                )
        except Exception:
            decision_audit = []

    chat_turns_count: int | None = None
    if db is not None:
        count_fn = getattr(db, "count_chat_turns", None)
        if callable(count_fn):
            try:
                raw_count = await count_fn()
                chat_turns_count = int(raw_count)  # type: ignore[arg-type]
            except Exception:
                chat_turns_count = None
        elif getattr(db, "_pool", None) is not None:
            try:
                val = await db.pool.fetchval(
                    "SELECT COUNT(*) FROM principal_chat_turns WHERE role <> 'system'"
                )
                chat_turns_count = int(val or 0)
            except Exception:
                chat_turns_count = None

    chat_status: dict[str, Any] = {}
    if chat is not None:
        try:
            chat_status = dict(chat.status())
        except Exception:
            chat_status = {}
    else:
        for st in session_statuses:
            if st.get("name") == "principal-chat":
                chat_status = dict(st)
                break
    if chat_turns_count is None:
        raw_tc = chat_status.get("turn_count")
        chat_turns_count = int(raw_tc) if isinstance(raw_tc, int) else 0
    chat_summary = {**chat_status, "turn_count": chat_turns_count}
    model_count = None
    inference_models: list[dict[str, Any]] = []
    if isinstance(router_probe.get("body"), dict) and isinstance(
        router_probe["body"].get("data"), list
    ):
        raw_models = router_probe["body"]["data"]
        model_count = len(raw_models)
        for m in raw_models:
            if isinstance(m, dict):
                inference_models.append(
                    {
                        "id": str(m.get("id") or ""),
                        "owned_by": str(m.get("owned_by") or ""),
                        "object": str(m.get("object") or "model"),
                    }
                )

    router_ui_url = config.router_base_url.rstrip("/").removesuffix("/v1") + "/"
    inference_router = (
        _build_inference_router_snapshot(
            router_probe=router_probe,
            router_health_probe=router_health_probe,
            router_usage_probe=router_usage_probe,
            router_status_probe=router_status_probe,
            inference_models=inference_models,
            router_ui_url=router_ui_url,
            router_base_url=config.router_base_url,
        )
        if include_host
        else None
    )
    inference = {
        "ok": bool(router_probe.get("ok")),
        "skipped": bool(router_probe.get("skipped")),
        "latency_ms": router_probe.get("latency_ms"),
        "count": model_count,
        "models": inference_models,
        "ui_url": router_ui_url.rstrip("/") + "/ui",
        "base_url": config.router_base_url,
    }
    daemons = {
        "gateway": {
            "ok": db_ok,
            "db": db_ok,
            "sse_connected": sse_ok,
            "uptime_s": uptime_s,
            "url": f"http://{config.host}:{config.port}/ui",
        },
        "local_router": {
            "ok": bool(router_probe.get("ok")),
            "skipped": bool(router_probe.get("skipped")),
            "models": model_count,
            "latency_ms": router_probe.get("latency_ms"),
            "url": router_ui_url.rstrip("/") + "/ui",
        },
        "dagu": {
            "ok": bool(dagu_probe.get("ok")),
            "skipped": bool(dagu_probe.get("skipped")),
            "active_runs": len(active_workflow_runs),
            "latency_ms": dagu_probe.get("latency_ms"),
            "url": config.dagu_base_url.rstrip("/"),
            "proxy_url": "/dagu",
        },
        "pulse": {
            "ok": bool(pulse_probe.get("ok")),
            "skipped": bool(pulse_probe.get("skipped")),
            "latency_ms": pulse_probe.get("latency_ms"),
            "url": f"{config.ui.pulse_url.rstrip('/')}/",
        },
        "syncthing": {
            "ok": bool(syncthing_probe.get("ok")),
            "skipped": bool(syncthing_probe.get("skipped")),
            "latency_ms": syncthing_probe.get("latency_ms"),
            "url": f"{config.ui.syncthing_url.rstrip('/')}/",
        },
        "headless_agy": headless_agy_probe,
    }

    running_workflows_count = sum(
        1
        for a in agents
        if a.get("type") == "workflow"
        and str(a.get("status") or "").lower() in ("running", "waiting", "queued")
    )
    status_summary = compute_status_summary(
        agents=agents,
        running_workflows=running_workflows_count,
        unread_informs=len(unread_informs),
        open_approvals=len(open_approvals),
        open_asks=len(open_asks),
    )
    status_ribbon = format_status_ribbon(status_summary)
    presence_snap = presence.snapshot(now) if presence is not None else {}
    mobile_presence = (
        presence.mobile_snapshot()
        if presence is not None and hasattr(presence, "mobile_snapshot")
        else {}
    )

    raw_board_cards: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "list_board_cards"):
        try:
            raw_board_cards = await db.list_board_cards(limit=200)
        except Exception:
            raw_board_cards = []
    if cloud_restricted:
        raw_board_cards = [
            c
            for c in raw_board_cards
            if str(c.get("privacy_scope") or "private_required").strip().lower() == "non_private"
        ]
        chat_summary = _redact_chat_summary_for_cloud(chat_summary)
        agents = [_redact_agent_for_cloud(a) for a in agents]
        recent_informs = [it for it in recent_informs if not _is_private_overview_item(it)]
        unread_informs = [it for it in unread_informs if not _is_private_overview_item(it)]
        open_asks = [ak for ak in open_asks if not _is_private_overview_item(ak)]
        open_approvals = [ap for ap in open_approvals if not _is_private_overview_item(ap)]
        open_requests = [req for req in open_requests if not _is_private_overview_item(req)]
        recent_history = [h for h in recent_history if not _is_private_overview_item(h)]
        decision_audit = [d for d in decision_audit if not _is_private_overview_item(d)]
        recent_events = [ev for ev in recent_events if not _is_private_overview_item(ev)]
        unified_turns = [t for t in unified_turns if not _is_private_overview_item(t)]
        finished_agents = [fa for fa in finished_agents if not _is_private_overview_item(fa)]
        oneoffs = [t for t in oneoffs if not _is_private_overview_item(t)]
        mypai_procs = _redact_procs_for_cloud(mypai_procs)
        status_summary = compute_status_summary(
            agents=agents,
            running_workflows=running_workflows_count,
            unread_informs=len(unread_informs),
            open_approvals=len(open_approvals),
            open_asks=len(open_asks),
        )
        status_ribbon = format_status_ribbon(status_summary)

    board_summary = compute_board_summary(raw_board_cards, config.board)
    active_runs_summary = compute_active_runs_summary(
        session_statuses=session_statuses,
        turns=unified_turns,
        board_summary=board_summary,
    )

    # Strictly non-PII PIM counts/status only (validated via PimSummaryResponse; suppressed for cloud)
    if (not cloud_restricted) and pim is not None and hasattr(pim, "summary"):
        try:
            raw_pim = pim.summary()
            pim_summary = (
                raw_pim.model_dump(mode="json")
                if isinstance(raw_pim, PimSummaryResponse)
                else PimSummaryResponse.model_validate(raw_pim).model_dump(mode="json")
            )
        except Exception:
            pim_summary = PimSummaryResponse().model_dump(mode="json")
    else:
        pim_summary = PimSummaryResponse().model_dump(mode="json")

    counts = {
        **status_summary,
        "unread_informs": len(unread_informs),
        "turns": len(unified_turns),
        "oneoffs": len(oneoffs),
        "chat_turns": chat_turns_count,
        "board_attention": board_summary["attention_count"],
        "board_in_flight": board_summary["in_flight_count"],
        "board_active": board_summary["active_count"],
        "board_badge_count": board_summary["active_count"],
        "board_ideas": board_summary["counts"]["ideas"],
    }

    router_usage = (
        {
            **inference_router["usage_24h"],
            "models_hierarchy": inference_router["models_hierarchy"],
        }
        if inference_router is not None
        else None
    )

    host_payload = {
        "mypai": mypai_units,
        "local_inference": local_inference_units,
        "procs": mypai_procs,
        "local_inference_procs": local_inference_procs,
        "inference_host": inference_host,
        "inference_router": inference_router,
        "mobile_devices": mobile_devices,
        "mobile_presence": mobile_presence,
    }

    return {
        "generated_at": iso_utc(now),
        "last_event_ts": last_event_ts,
        "include_host": include_host,
        "cloud_restricted": cloud_restricted,
        "status_summary": status_summary,
        "status_ribbon": status_ribbon,
        "active_runs": active_runs_summary,
        "counts": counts,
        "board": board_summary,
        "chat": chat_summary,
        "daemons": daemons,
        "inference": inference,
        "router_usage": router_usage,
        "host": host_payload,
        "pim": pim_summary,
        "presence": presence_snap,
        "mobile_presence": mobile_presence,
        "last_interaction_channel": presence.last_interaction_channel
        if presence is not None
        else "desktop",
        "work_complete_enabled": work_complete_enabled,
        "agents": agents,
        "finished_agents": finished_agents,
        "informs": recent_informs,
        "asks": open_asks,
        "approvals": open_approvals,
        "open_requests": open_requests,
        "recent_history": recent_history,
        "decision_audit": decision_audit,
        "events": recent_events,
        "turns": unified_turns,
        "telemetry": unified_turns,
        "oneoffs": oneoffs,
        "mypai_units": mypai_units,
        "mypai_procs": mypai_procs,
    }
