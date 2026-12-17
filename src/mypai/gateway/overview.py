"""Interactive control-plane overview collector and HTML dashboard re-exports (:22085/ui)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from mypai.defaults import DEFAULT_DEFERRED_DIGEST_MAX_ITEMS
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.backends import ChatController, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.polls import PollService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.gateway.ui_assets import (
    render_control_plane_html as render_control_plane_html,
)
from mypai.gateway.ui_assets import (
    render_login_html as render_login_html,
)
from mypai.rpc.process import (
    extract_session_id_from_file,
    iso_utc,
    read_omp_session_titles,
)

if TYPE_CHECKING:
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)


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
    sock_path = daemon_dir / "daemon.sock"
    token_path = daemon_dir / "token"
    if not sock_path.exists() or not token_path.is_file():
        return []
    writer: asyncio.StreamWriter | None = None
    try:
        token = token_path.read_text(encoding="utf-8").strip()
        reader, writer = await asyncio.wait_for(
            asyncio.open_unix_connection(str(sock_path)),
            timeout=0.5,
        )
        hello = {
            "v": 1,
            "token": token,
            "client": {
                "pid": os.getpid(),
                "build": build_label,
                "exe": [],
                "project": os.getcwd(),
            },
        }
        writer.write((json.dumps(hello) + "\n").encode("utf-8"))
        await writer.drain()
        await asyncio.wait_for(reader.readline(), timeout=0.5)

        attach = {
            "id": "1",
            "op": "attach",
            "unit": {"kind": "agents", "scope": {"kind": "global"}, "key": "room"},
        }
        writer.write((json.dumps(attach) + "\n").encode("utf-8"))
        await writer.drain()
        ack_raw = await asyncio.wait_for(reader.readline(), timeout=0.5)
        ack = json.loads(ack_raw.decode("utf-8", errors="replace"))
        if not ack.get("ok"):
            return []
        try:
            roster_raw = await asyncio.wait_for(reader.readline(), timeout=0.15)
            msg = json.loads(roster_raw.decode("utf-8", errors="replace"))
            if isinstance(msg, dict) and msg.get("t") == "roster":
                peers = msg.get("peers")
                if isinstance(peers, list):
                    return [p for p in peers if isinstance(p, dict) and p.get("pid") != os.getpid()]
        except TimeoutError:
            pass
        return []
    except Exception:
        return []
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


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
    unread_notifications: int,
    open_approvals: int,
    open_asks: int,
    open_conversations: int,
) -> dict[str, int]:
    """Compute the canonical 4-bucket status counts shared across /v1/overview, :22085/ui, and Signal /status."""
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
        "unread_notifications": int(unread_notifications),
        "open_approvals": int(open_approvals),
        "open_asks": int(open_asks),
        "open_conversations": int(open_conversations),
    }


def format_status_ribbon(summary: dict[str, int]) -> str:
    """Render the canonical 4-bucket compact status ribbon."""
    running = int(summary.get("running", 0))
    running_wf = int(summary.get("running_workflows", 0))
    idle = int(summary.get("idle", 0))
    unread_notif = int(summary.get("unread_notifications", 0))
    open_approvals = int(summary.get("open_approvals", 0))
    open_asks = int(summary.get("open_asks", 0))
    open_convs = int(summary.get("open_conversations", 0))
    return (
        f"🤖 {running}({running_wf})/{idle} | "
        f"🔔 {unread_notif} · 🟡 {open_approvals} · ❓ {open_asks} · 💬 {open_convs}"
    )


async def build_overview(
    *,
    config: GatewayConfig,
    db: GatewayDatabase | None,
    channel: ChannelAdapter,
    approvals: ApprovalService,
    polls: PollService | None,
    chat: ChatController | None,
    sessions: NamedSessionManager | None,
    presence: PrincipalPresenceState | None,
    routing: PrincipalRoutingEngine | None,
    workflows: WorkflowTrigger | None,
    started_at: datetime,
    probe_external: bool = True,
    include_host: bool = True,
    last_event_ts: str | None = None,
) -> dict[str, Any]:
    """Assemble the control-plane snapshot for GET /v1/overview and GET /ui/overview."""
    now = datetime.now(timezone.utc)
    uptime_s = round((now - started_at).total_seconds(), 1)

    db_ok = await db.ping() if db is not None and hasattr(db, "ping") else False
    sse_ok = bool(getattr(channel, "sse_connected", True))

    router_probe: dict[str, Any] = {"ok": False, "skipped": True}
    pulse_probe: dict[str, Any] = {"ok": False, "skipped": True}
    dagu_probe: dict[str, Any] = {"ok": False, "skipped": True}
    syncthing_probe: dict[str, Any] = {"ok": False, "skipped": True}
    mesh_peers: list[dict[str, Any]] = []
    active_runs: list[dict[str, Any]] = []
    mypai_units: dict[str, Any] | None = None
    mypai_procs: dict[str, Any] | None = None

    if probe_external:
        dagu_auth = (
            httpx.BasicAuth(config.dagu_auth_user, config.dagu_auth_password)
            if config.dagu_auth_password
            else None
        )
        router_url = f"{config.router_base_url.rstrip('/')}/models"
        pulse_url = f"{config.ui.pulse_url.rstrip('/')}/healthz"
        dagu_url = f"{config.dagu_base_url.rstrip('/')}/api/v1/health"
        syncthing_url = f"{config.ui.syncthing_url.rstrip('/')}/rest/noauth/health"

        async def _empty_none() -> None:
            return None

        units_coro = (
            routing.desktop_bridge.get_mypai_units()
            if include_host and routing is not None and hasattr(routing, "desktop_bridge")
            else _empty_none()
        )
        procs_coro = (
            routing.desktop_bridge.get_mypai_procs()
            if include_host and routing is not None and hasattr(routing, "desktop_bridge")
            else _empty_none()
        )
        router_coro = _probe_http_placeholder() if not include_host else None

        async with httpx.AsyncClient(timeout=httpx.Timeout(1.5, connect=0.8)) as client:
            probes = await asyncio.gather(
                router_coro if router_coro is not None else _probe_http(client, router_url),
                _probe_http(client, pulse_url) if include_host else _probe_http_placeholder(),
                _probe_http(client, dagu_url, auth=dagu_auth)
                if include_host
                else _probe_http_placeholder(),
                _probe_http(client, syncthing_url) if include_host else _probe_http_placeholder(),
                _read_omp_mesh_peers(config),
                workflows.active_runs() if workflows is not None else asyncio.sleep(0, result=[]),
                units_coro,
                procs_coro,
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
            active_runs = probes[5]
        if isinstance(probes[6], dict):
            mypai_units = probes[6]
        if isinstance(probes[7], dict):
            mypai_procs = probes[7]

    # Collect open approvals, polls/asks, deferred digest, and recent routing events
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

    open_polls: list[dict[str, Any]] = []
    if polls is not None and hasattr(polls, "list_open_polls"):
        try:
            open_polls = await polls.list_open_polls()
        except Exception:
            open_polls = []

    deferred_notifications: list[dict[str, Any]] = []
    if routing is not None:
        try:
            deferred_notifications = await routing.list_deferred_notifications(
                include_delivered=False, limit=DEFAULT_DEFERRED_DIGEST_MAX_ITEMS
            )
        except Exception:
            deferred_notifications = []

    recent_events: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "fetch_recent_gateway_events"):
        try:
            rows = await db.fetch_recent_gateway_events(limit=30)
            recent_events = [_serialize_event(r) for r in rows]
        except Exception:
            recent_events = []

    open_conversations: list[dict[str, Any]] = []
    if db is not None and hasattr(db, "list_open_conversation_seeds"):
        try:
            conv_rows = await db.list_open_conversation_seeds(limit=50)
            open_conversations = [_serialize_event(r) for r in conv_rows]
        except Exception:
            open_conversations = []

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
        agents.append(
            {
                "id": f"session:{sess_name}",
                "pid": pid,
                "source": f"{pid}/omp" if isinstance(pid, int) else f"session/{sess_name}",
                "type": "headless-harness",
                "llm": "local",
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

    for run in active_runs:
        full_run_id = str(run.get("dagRunId", "") or "")
        short_id = full_run_id[:8]
        wf_name = str(run.get("name") or "workflow")
        worker_hint = f"{wf_name} {run.get('workerId') or ''}".lower()
        agents.append(
            {
                "id": f"dagu:{wf_name}/{short_id}",
                "pid": None,
                "source": f"{short_id or wf_name}/dagu",
                "type": "workflow",
                "llm": "cloud" if "cloud" in worker_hint else "local",
                "created_at": run.get("startedAt"),
                "title": wf_name,
                "session_id": f"dagu:{wf_name}:{full_run_id}" if full_run_id else None,
                "session_title": wf_name,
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

    # Combine pending & parked approvals + asks/polls into one clean view
    open_requests: list[dict[str, Any]] = []
    for ap in open_approvals:
        open_requests.append(
            {
                "id": ap["id"],
                "kind": "approval",
                "status": ap.get("status", "pending"),
                "risk": ap.get("risk", "normal"),
                "source": ap.get("source", ""),
                "title": ap.get("title", ""),
                "summary": ap.get("summary", ""),
                "llm": (ap.get("metadata") or {}).get("llm")
                if isinstance(ap.get("metadata"), dict)
                else None,
                "session_id": ap.get("session_id"),
                "session_title": ap.get("session_title"),
                "routing_target": ap.get("routing_target") or ap.get("channel"),
                "delegated_to": ap.get("delegated_to"),
                "expires_at": ap.get("expires_at"),
                "ttl_remaining_seconds": ap.get("ttl_remaining_seconds"),
                "created_at": ap.get("created_at"),
            }
        )
    for pl in open_polls:
        open_requests.append(
            {
                "id": pl["id"],
                "kind": pl.get("kind") or "ask",
                "status": pl.get("status", "pending"),
                "risk": "normal",
                "source": pl.get("source", ""),
                "title": pl.get("question", ""),
                "summary": pl.get("summary", ""),
                "options": pl.get("options") or [],
                "allow_multiple": bool(pl.get("allow_multiple", False)),
                "llm": (pl.get("metadata") or {}).get("llm")
                if isinstance(pl.get("metadata"), dict)
                else None,
                "session_id": pl.get("session_id"),
                "session_title": pl.get("session_title"),
                "routing_target": pl.get("routing_target") or pl.get("channel"),
                "delegated_to": pl.get("delegated_to"),
                "expires_at": pl.get("expires_at"),
                "ttl_remaining_seconds": pl.get("ttl_remaining_seconds"),
                "created_at": pl.get("created_at"),
            }
        )

    # Collect last 15 resolved approvals & asks for Tab 1 Recent History
    recent_history: list[dict[str, Any]] = []
    _open_statuses = {"pending", "parked"}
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
                            "session_id": ap.get("session_id"),
                            "session_title": ap.get("session_title"),
                        }
                    )
        except Exception:
            pass
    if polls is not None and hasattr(polls, "list_polls"):
        try:
            all_pls = await polls.list_polls()
            for pl in all_pls:
                if str(pl.get("status") or "") not in _open_statuses:
                    ans = pl.get("answer")
                    if not ans and pl.get("selected_options"):
                        ans = ", ".join(str(x) for x in pl["selected_options"])
                    recent_history.append(
                        {
                            "id": pl["id"],
                            "kind": pl.get("kind") or "ask",
                            "status": pl.get("status", ""),
                            "risk": "normal",
                            "source": pl.get("source", ""),
                            "title": pl.get("question", ""),
                            "resolved_by": pl.get("resolved_by"),
                            "resolved_at": pl.get("resolved_at") or pl.get("created_at"),
                            "note": ans,
                            "session_id": pl.get("session_id"),
                            "session_title": pl.get("session_title"),
                        }
                    )
        except Exception:
            pass
    recent_history.sort(key=lambda item: str(item.get("resolved_at") or ""), reverse=True)
    recent_history = recent_history[:15]

    telemetry = sessions.telemetry(limit=25) if sessions is not None else []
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
            "active_runs": len(active_runs),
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
    }

    status_summary = compute_status_summary(
        agents=agents,
        running_workflows=len(active_runs),
        unread_notifications=len(deferred_notifications),
        open_approvals=len(open_approvals),
        open_asks=len(open_polls),
        open_conversations=len(open_conversations),
    )
    status_ribbon = format_status_ribbon(status_summary)

    return {
        "generated_at": iso_utc(now),
        "last_event_ts": last_event_ts,
        "include_host": include_host,
        "status_summary": status_summary,
        "status_ribbon": status_ribbon,
        "daemons": daemons,
        "inference": inference,
        "presence": presence.snapshot(now) if presence is not None else {},
        "agents": agents,
        "open_requests": open_requests,
        "recent_history": recent_history,
        "open_conversations": open_conversations,
        "deferred_notifications": deferred_notifications,
        "events": recent_events,
        "telemetry": telemetry,
        "mypai_units": mypai_units,
        "mypai_procs": mypai_procs,
    }
