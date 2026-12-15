"""Read-only control-plane overview collector and zero-build-step HTML status dashboard (:22085/ui)."""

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
from mypai.rpc.process import (
    extract_session_id_from_file,
    iso_utc,
    read_omp_session_titles,
)

if TYPE_CHECKING:
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)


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
    chat: ChatController,
    sessions: NamedSessionManager | None,
    presence: PrincipalPresenceState | None,
    routing: PrincipalRoutingEngine | None,
    workflows: WorkflowTrigger | None,
    started_at: datetime,
    probe_external: bool = True,
) -> dict[str, Any]:
    """Assemble the complete read-only control-plane snapshot for GET /v1/overview and GET /ui."""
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
            if routing is not None and hasattr(routing, "desktop_bridge")
            else _empty_none()
        )
        procs_coro = (
            routing.desktop_bridge.get_mypai_procs()
            if routing is not None and hasattr(routing, "desktop_bridge")
            else _empty_none()
        )

        async with httpx.AsyncClient(timeout=httpx.Timeout(1.5, connect=0.8)) as client:
            probes = await asyncio.gather(
                _probe_http(client, router_url),
                _probe_http(client, pulse_url),
                _probe_http(client, dagu_url, auth=dagu_auth),
                _probe_http(client, syncthing_url),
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
    session_statuses = sessions.status() if sessions is not None else [chat.status()]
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
                "session_id": pl.get("session_id"),
                "session_title": pl.get("session_title"),
                "routing_target": pl.get("routing_target") or pl.get("channel"),
                "delegated_to": pl.get("delegated_to"),
                "expires_at": pl.get("expires_at"),
                "ttl_remaining_seconds": pl.get("ttl_remaining_seconds"),
                "created_at": pl.get("created_at"),
            }
        )

    telemetry = sessions.telemetry(limit=25) if sessions is not None else []
    model_count = None
    if isinstance(router_probe.get("body"), dict) and isinstance(
        router_probe["body"].get("data"), list
    ):
        model_count = len(router_probe["body"]["data"])

    router_ui_url = config.router_base_url.rstrip("/").removesuffix("/v1") + "/"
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
            "models": model_count,
            "latency_ms": router_probe.get("latency_ms"),
            "url": router_ui_url,
        },
        "dagu": {
            "ok": bool(dagu_probe.get("ok")),
            "active_runs": len(active_runs),
            "latency_ms": dagu_probe.get("latency_ms"),
            "url": f"{config.dagu_base_url.rstrip('/')}/",
        },
        "pulse": {
            "ok": bool(pulse_probe.get("ok")),
            "latency_ms": pulse_probe.get("latency_ms"),
            "url": f"{config.ui.pulse_url.rstrip('/')}/",
        },
        "syncthing": {
            "ok": bool(syncthing_probe.get("ok")),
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
        "status_summary": status_summary,
        "status_ribbon": status_ribbon,
        "daemons": daemons,
        "presence": presence.snapshot(now) if presence is not None else {},
        "agents": agents,
        "open_requests": open_requests,
        "open_conversations": open_conversations,
        "deferred_notifications": deferred_notifications,
        "events": recent_events,
        "telemetry": telemetry,
        "mypai_units": mypai_units,
        "mypai_procs": mypai_procs,
    }


def render_control_plane_html(ui_token: str) -> str:
    """Render the zero-build-step read-only control-plane status dashboard (GET /ui)."""
    safe_token = json.dumps(ui_token)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>🏠 MyPAI Control Plane (:22085)</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #0f1117;
      --bg-subtle: #131722;
      --card: #171b24;
      --border: #262d3d;
      --text: #e6edf3;
      --muted: #8b949e;
      --code-bg: #1f2533;
      --code-text: #c9d1d9;
      --ok: #2ea043;
      --ok-text: #7ee787;
      --warn: #d29922;
      --warn-text: #e3b341;
      --err: #f85149;
      --err-text: #ff7b72;
      --info: #58a6ff;
      --parked: #a371f7;
      --parked-text: #d2a8ff;
      --shadow: 0 1px 2px rgba(0, 0, 0, 0.25);
    }}
    @media (prefers-color-scheme: light) {{
      :root:not([data-theme="dark"]) {{
        --bg: #f6f8fa;
        --bg-subtle: #eef2f6;
        --card: #ffffff;
        --border: #d0d7de;
        --text: #1f2328;
        --muted: #59636e;
        --code-bg: #eff2f5;
        --code-text: #24292f;
        --ok: #1a7f37;
        --ok-text: #116329;
        --warn: #9a6700;
        --warn-text: #7d4e00;
        --err: #cf222e;
        --err-text: #a40e26;
        --info: #0969da;
        --parked: #8250df;
        --parked-text: #6639ba;
        --shadow: 0 1px 3px rgba(31, 35, 40, 0.06);
      }}
    }}
    :root[data-theme="light"] {{
      color-scheme: light;
      --bg: #f6f8fa;
      --bg-subtle: #eef2f6;
      --card: #ffffff;
      --border: #d0d7de;
      --text: #1f2328;
      --muted: #59636e;
      --code-bg: #eff2f5;
      --code-text: #24292f;
      --ok: #1a7f37;
      --ok-text: #116329;
      --warn: #9a6700;
      --warn-text: #7d4e00;
      --err: #cf222e;
      --err-text: #a40e26;
      --info: #0969da;
      --parked: #8250df;
      --parked-text: #6639ba;
      --shadow: 0 1px 3px rgba(31, 35, 40, 0.06);
    }}
    :root[data-theme="dark"] {{
      color-scheme: dark;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; padding: 20px 24px; background: var(--bg); color: var(--text);
      font: 13.5px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }}
    header {{
      display: flex; flex-wrap: wrap; align-items: flex-start; justify-content: space-between;
      gap: 12px; margin-bottom: 18px; border-bottom: 1px solid var(--border); padding-bottom: 14px;
    }}
    h1 {{ margin: 0; font-size: 18px; font-weight: 650; letter-spacing: 0.1px; display: flex; align-items: center; gap: 8px; }}
    h2 {{
      margin: 0 0 12px 0; font-size: 12px; font-weight: 700; text-transform: uppercase;
      letter-spacing: 0.7px; color: var(--muted); display: flex; align-items: center; justify-content: space-between;
    }}
    .pills {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-top: 10px; }}
    .pill {{
      display: inline-flex; align-items: center; gap: 6px; padding: 5px 11px;
      border-radius: 999px; border: 1px solid var(--border); background: var(--card);
      color: var(--text); text-decoration: none; font-size: 12px; box-shadow: var(--shadow);
      transition: border-color 0.15s ease;
    }}
    .pill:hover {{ border-color: var(--info); }}
    .dot {{ width: 8px; height: 8px; border-radius: 50%; display: inline-block; flex-shrink: 0; }}
    .dot.ok {{ background: var(--ok); }}
    .dot.err {{ background: var(--err); }}
    .dot.warn {{ background: var(--warn); }}
    .dot.parked {{ background: var(--parked); }}
    .controls {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; color: var(--muted); font-size: 12px; }}
    button {{
      background: var(--card); color: var(--text); border: 1px solid var(--border);
      border-radius: 7px; padding: 5px 11px; cursor: pointer; font-size: 12px;
      box-shadow: var(--shadow);
    }}
    button:hover {{ border-color: var(--info); }}
    .grid {{ display: grid; grid-template-columns: 1fr; gap: 16px; max-width: 1520px; margin: 0 auto; }}
    .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(460px, 1fr)); gap: 16px; }}
    .card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 10px;
      padding: 14px 16px; overflow-x: auto; box-shadow: var(--shadow);
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
    th, td {{ text-align: left; padding: 7px 9px; border-bottom: 1px solid var(--border); vertical-align: middle; }}
    th {{ color: var(--muted); font-weight: 600; font-size: 11.5px; white-space: nowrap; }}
    tr:last-child td {{ border-bottom: none; }}
    tbody tr:hover {{ background: var(--bg-subtle); }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px;
      color: var(--code-text); background: var(--code-bg); padding: 1px 5px; border-radius: 4px;
    }}
    .badge {{
      display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px;
      font-weight: 600; border: 1px solid var(--border); white-space: nowrap;
    }}
    .badge.active, .badge.running, .badge.ok, .badge.waiting {{ color: var(--ok-text); border-color: var(--ok); }}
    .badge.idle, .badge.inactive, .badge.dead {{ color: var(--muted); }}
    .badge.pending, .badge.waking, .badge.activating {{ color: var(--warn-text); border-color: var(--warn); }}
    .badge.parked, .badge.deferred {{ color: var(--parked-text); border-color: var(--parked); }}
    .badge.high, .badge.error, .badge.exited, .badge.failed {{ color: var(--err-text); border-color: var(--err); }}
    .muted {{ color: var(--muted); }}
    .empty {{ color: var(--muted); font-style: italic; padding: 8px 0; }}
    .summary-bar {{
      display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; font-size: 12px;
      padding: 8px 10px; border-radius: 7px; background: var(--bg-subtle); border: 1px solid var(--border);
    }}
    .ev-item {{
      display: grid; grid-template-columns: 70px auto 1fr; gap: 8px; align-items: baseline;
      padding: 7px 6px; border-bottom: 1px solid var(--border); font-size: 12.5px;
    }}
    .ev-item:last-child {{ border-bottom: none; }}
    .ev-item:hover {{ background: var(--bg-subtle); border-radius: 6px; }}
    .ev-body {{ display: flex; flex-wrap: wrap; gap: 6px; align-items: baseline; line-height: 1.45; }}
    .proc-unit {{ margin-bottom: 10px; border: 1px solid var(--border); border-radius: 8px; overflow: hidden; }}
    .proc-unit:last-child {{ margin-bottom: 0; }}
    .proc-unit-hdr {{
      display: flex; justify-content: space-between; align-items: center;
      padding: 6px 10px; background: var(--bg-subtle); font-size: 12px; font-weight: 600;
    }}
    .proc-row {{
      display: flex; justify-content: space-between; align-items: baseline; gap: 10px;
      padding: 4px 10px; border-top: 1px solid var(--border); font-size: 12px;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }}
    .proc-cmd {{ overflow: hidden; text-overflow: ellipsis; white-space: nowrap; flex: 1; }}
    .proc-meta {{ color: var(--muted); white-space: nowrap; font-size: 11.5px; }}
    details > summary {{ cursor: pointer; font-weight: 600; color: var(--muted); font-size: 12px; padding: 4px 0; }}
  </style>
</head>
<body>
  <div class="grid">
    <header>
      <div>
        <h1>🏠 MyPAI Control Plane <span class="muted">(:22085)</span></h1>
        <div class="pills" id="daemon-pills"></div>
      </div>
      <div class="controls">
        <span id="updated-at">Loading…</span>
        <button id="theme-btn" type="button" title="Switch Light / Dark / System theme">Theme: System</button>
        <button id="refresh-btn" type="button">Refresh</button>
        <button id="pause-btn" type="button">Pause (5s)</button>
      </div>
    </header>

    <section class="card">
      <h2>Unified Agents &amp; Sessions <span class="muted" id="agents-count"></span></h2>
      <div id="agents-box"></div>
    </section>

    <section class="card">
      <h2>Pending &amp; Parked Approvals / Questions <span class="muted" id="requests-count"></span></h2>
      <div id="requests-box"></div>
    </section>

    <div class="grid-2">
      <section class="card">
        <h2>mypai.target Services &amp; Timers <span class="muted" id="units-count"></span></h2>
        <div id="units-box"></div>
      </section>

      <section class="card">
        <h2>mypai.slice Process Tree <span class="muted" id="procs-count"></span></h2>
        <div id="procs-box"></div>
      </section>
    </div>

    <div class="grid-2">
      <section class="card">
        <h2>Deferred Digest &amp; Routing Activity <span class="muted" id="events-count"></span></h2>
        <div id="deferred-box" style="margin-bottom:10px;"></div>
        <div id="events-box"></div>
      </section>

      <section class="card">
        <h2>Recent RPC Turn Telemetry <span class="muted" id="telemetry-count"></span></h2>
        <div id="telemetry-box"></div>
      </section>
    </div>
  </div>

  <script>
    const UI_TOKEN = {safe_token};
    let paused = false;

    const THEME_ORDER = ["system", "light", "dark"];
    function applyTheme(mode) {{
      const root = document.documentElement;
      if (mode === "light" || mode === "dark") {{
        root.setAttribute("data-theme", mode);
      }} else {{
        root.removeAttribute("data-theme");
        mode = "system";
      }}
      try {{ localStorage.setItem("mypai-theme", mode); }} catch (_e) {{}}
      const label = mode === "light" ? "☀️ Light" : (mode === "dark" ? "🌙 Dark" : "💻 System");
      document.getElementById("theme-btn").textContent = "Theme: " + label;
    }}
    let currentTheme = "system";
    try {{ currentTheme = localStorage.getItem("mypai-theme") || "system"; }} catch (_e) {{}}
    if (!THEME_ORDER.includes(currentTheme)) currentTheme = "system";
    applyTheme(currentTheme);

    document.getElementById("theme-btn").addEventListener("click", () => {{
      currentTheme = THEME_ORDER[(THEME_ORDER.indexOf(currentTheme) + 1) % THEME_ORDER.length];
      applyTheme(currentTheme);
    }});

    function esc(s) {{
      return String(s ?? "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}}[c]));
    }}

    function badge(val, label) {{
      const v = String(val ?? "idle").toLowerCase();
      return `<span class="badge ${{esc(v)}}">${{esc(label ?? v)}}</span>`;
    }}

    function fmtTime(iso) {{
      if (!iso) return "-";
      const d = new Date(iso);
      if (isNaN(d.getTime())) return String(iso).slice(11, 19);
      return d.toLocaleTimeString([], {{ hour: "2-digit", minute: "2-digit", second: "2-digit" }});
    }}

    function shortPath(p) {{
      if (!p) return "-";
      const parts = String(p).split("/").filter(Boolean);
      return parts.length > 2 ? "…/" + parts.slice(-2).join("/") : p;
    }}

    function renderProcNodes(nodes, prefix) {{
      let html = "";
      nodes.forEach((n, idx) => {{
        const isLast = idx === nodes.length - 1;
        const branch = prefix ? (isLast ? "└─ " : "├─ ") : "";
        const nextPrefix = prefix + (prefix ? (isLast ? "   " : "│  ") : " ");
        html += `<div class="proc-row">
          <span class="proc-cmd" title="${{esc(n.cmdline)}}">${{esc(prefix + branch)}}<strong>${{esc(n.comm)}}</strong> <span class="muted">${{esc(n.cmdline !== n.comm ? n.cmdline : "")}}</span></span>
          <span class="proc-meta">pid ${{esc(n.pid)}} · ${{esc(n.rss_mib)}} MiB · ${{esc(n.threads)}} thr</span>
        </div>`;
        if (n.children && n.children.length) {{
          html += renderProcNodes(n.children, nextPrefix);
        }}
      }});
      return html;
    }}

    function render(data) {{
      document.getElementById("updated-at").textContent = "Updated " + fmtTime(data.generated_at);

      const d = data.daemons || {{}};
      const p = data.presence || {{}};
      const pills = [
        {{ label: "Local Inference :21080", ok: d.local_router?.ok, sub: d.local_router?.models != null ? d.local_router.models + " models" : "offline", href: d.local_router?.url }},
        {{ label: "Principal Gateway :22085", ok: d.gateway?.ok, sub: d.gateway?.sse_connected ? "SSE ok" : "SSE down", href: null }},
        {{ label: "Files Sync :8384", ok: d.syncthing?.ok, sub: "", href: d.syncthing?.url }},
        {{ label: "Workflows :22080", ok: d.dagu?.ok, sub: (d.dagu?.active_runs || 0) + " active", href: d.dagu?.url }},
        {{ label: "LifeOS-Pulse :31337", ok: d.pulse?.ok, sub: "", href: d.pulse?.url }},
      ];
      let pillsHtml = pills.map(item => {{
        const dot = `<span class="dot ${{item.ok ? "ok" : "err"}}"></span>`;
        const sub = item.sub ? ` <span class="muted">· ${{esc(item.sub)}}</span>` : "";
        if (item.href) {{
          return `<a class="pill" href="${{esc(item.href)}}" target="_blank" rel="noopener">${{dot}}${{esc(item.label)}}${{sub}}</a>`;
        }}
        return `<span class="pill">${{dot}}${{esc(item.label)}}${{sub}}</span>`;
      }}).join("");

      const presLabel = p.manual_dnd
        ? "DND (Paused)"
        : (p.desktop_available ? "Active on Desktop" : (p.mobile_silent ? "Silent Hours" : "Active on Mobile"));
      const presDot = p.manual_dnd || p.mobile_silent ? "parked" : (p.desktop_available ? "ok" : "warn");
      pillsHtml += `<span class="pill"><span class="dot ${{presDot}}"></span>Presence: <strong>${{esc(presLabel)}}</strong></span>`;
      if (data.status_ribbon) {{
        pillsHtml += `<span class="pill" id="status-ribbon"><strong>${{esc(data.status_ribbon)}}</strong></span>`;
      }}
      document.getElementById("daemon-pills").innerHTML = pillsHtml;

      const agents = data.agents || [];
      document.getElementById("agents-count").textContent = agents.length + " total";
      if (!agents.length) {{
        document.getElementById("agents-box").innerHTML = `<div class="empty">No active agents or sessions.</div>`;
      }} else {{
        document.getElementById("agents-box").innerHTML = `<table>
          <thead><tr><th>ID / Source</th><th>Type</th><th>LLM</th><th>Status</th><th>PID</th><th>Role / Approver</th><th>Turns</th><th>Idle Left</th><th>Workspace</th></tr></thead>
          <tbody>${{agents.map(a => `<tr>
            <td><code>${{esc(a.id)}}</code><div class="muted" style="font-size:11px;">${{esc(a.source || (a.title !== a.id ? a.title : ""))}}</div></td>
            <td>${{esc(a.type)}}</td>
            <td>${{esc(a.llm || "-")}}</td>
            <td>${{badge(a.busy ? "running" : a.status)}}</td>
            <td><code>${{esc(a.pid ?? "-")}}</code></td>
            <td>${{esc(a.peers_role || "-")}}${{a.approver ? " → " + esc(a.approver) : ""}}</td>
            <td>${{esc(a.turn_count ?? "-")}}</td>
            <td>${{a.idle_remaining_s != null ? Math.round(a.idle_remaining_s / 60) + "m" : "-"}}</td>
            <td title="${{esc(a.cwd || "")}}"><code>${{esc(shortPath(a.cwd))}}</code></td>
          </tr>`).join("")}}</tbody>
        </table>`;
      }}

      const reqs = data.open_requests || [];
      document.getElementById("requests-count").textContent = reqs.length + " open";
      if (!reqs.length) {{
        document.getElementById("requests-box").innerHTML = `<div class="empty">All clear — no pending or parked approvals or questions.</div>`;
      }} else {{
        document.getElementById("requests-box").innerHTML = `<table>
          <thead><tr><th>ID</th><th>Kind</th><th>Status</th><th>Risk</th><th>Source</th><th>Title / Question</th><th>Route</th><th>Delegated</th></tr></thead>
          <tbody>${{reqs.map(r => `<tr>
            <td><code>${{esc(r.id)}}</code></td>
            <td>${{esc(r.kind)}}</td>
            <td>${{badge(r.status)}}</td>
            <td>${{badge(r.risk)}}</td>
            <td><code>${{esc(r.source)}}</code></td>
            <td>${{esc(r.title)}}</td>
            <td>${{esc(r.routing_target || "-")}}</td>
            <td>${{esc(r.delegated_to || "-")}}</td>
          </tr>`).join("")}}</tbody>
        </table>`;
      }}

      // mypai.target services & timers
      const u = data.mypai_units;
      if (!u || !u.ok) {{
        document.getElementById("units-count").textContent = "bridge offline";
        document.getElementById("units-box").innerHTML = `<div class="empty">${{esc(u?.error || "Waiting for mypai-desktop-bridge (/v1/mypai)…")}}</div>`;
      }} else {{
        const sm = u.summary || {{}};
        document.getElementById("units-count").textContent = `${{sm.active_services ?? 0}}/${{sm.total_services ?? 0}} services · ${{sm.total_memory_mib ?? 0}} MiB`;
        let html = `<div class="summary-bar">
          <span><strong>Active:</strong> ${{esc(sm.active_services ?? 0)}}/${{esc(sm.total_services ?? 0)}}</span>
          <span><strong>Failed:</strong> ${{esc(sm.failed_services ?? 0)}}</span>
          <span><strong>Timers:</strong> ${{esc(sm.timers ?? 0)}}</span>
          <span><strong>RAM:</strong> ${{esc(sm.total_memory_mib ?? 0)}} MiB</span>
        </div>`;
        const timers = u.timers || [];
        if (timers.length) {{
          html += `<table style="margin-bottom:10px;">
            <thead><tr><th>Timer</th><th>State</th><th>Next Trigger</th><th>Last Trigger</th></tr></thead>
            <tbody>${{timers.map(t => `<tr>
              <td><code>${{esc(t.id)}}</code></td>
              <td>${{badge(t.active_state, t.active_state + "/" + t.sub_state)}}</td>
              <td>${{esc(t.next_elapse || "-")}}</td>
              <td>${{esc(t.last_trigger || "-")}}</td>
            </tr>`).join("")}}</tbody>
          </table>`;
        }}
        const svcs = u.services || [];
        html += `<table>
          <thead><tr><th>Service</th><th>State</th><th>PID</th><th>RAM</th><th>Slice</th></tr></thead>
          <tbody>${{svcs.map(s => `<tr>
            <td><code>${{esc(s.id)}}</code><div class="muted" style="font-size:11px;">${{esc(s.description !== s.id ? s.description : "")}}</div></td>
            <td>${{badge(s.active_state, s.active_state + "/" + s.sub_state)}}</td>
            <td><code>${{esc(s.main_pid ?? "-")}}</code></td>
            <td>${{s.memory_mib != null ? esc(s.memory_mib) + " MiB" : "-"}}</td>
            <td><span class="muted">${{esc(s.slice || "-")}}</span></td>
          </tr>`).join("")}}</tbody>
        </table>`;
        const targets = u.targets || [];
        if (targets.length) {{
          html += `<details style="margin-top:8px;"><summary>Targets &amp; Slices (${{targets.length + (u.slices || []).length}})</summary>
            <div style="padding-top:6px;display:flex;flex-wrap:wrap;gap:6px;">
              ${{[...targets, ...(u.slices || [])].map(x => `<span class="pill" style="padding:3px 8px;"><code>${{esc(x.id)}}</code> ${{badge(x.active_state)}}</span>`).join("")}}
            </div>
          </details>`;
        }}
        document.getElementById("units-box").innerHTML = html;
      }}

      // mypai.slice process tree
      const pr = data.mypai_procs;
      if (!pr || !pr.ok) {{
        document.getElementById("procs-count").textContent = "bridge offline";
        document.getElementById("procs-box").innerHTML = `<div class="empty">${{esc(pr?.error || "Waiting for mypai-desktop-bridge (/v1/proc)…")}}</div>`;
      }} else {{
        const ps = pr.summary || {{}};
        document.getElementById("procs-count").textContent = `${{ps.total_processes ?? 0}} procs · ${{ps.total_rss_mib ?? 0}} MiB RSS`;
        const grouped = {{}};
        (pr.tree || []).forEach(node => {{
          const uName = node.unit || "unknown";
          if (!grouped[uName]) grouped[uName] = [];
          grouped[uName].push(node);
        }});
        const unitNames = Object.keys(grouped).sort();
        if (!unitNames.length) {{
          document.getElementById("procs-box").innerHTML = `<div class="empty">No processes currently running under mypai.slice.</div>`;
        }} else {{
          document.getElementById("procs-box").innerHTML = unitNames.map(uName => {{
            const meta = (pr.by_unit || {{}})[uName] || {{}};
            return `<div class="proc-unit">
              <div class="proc-unit-hdr">
                <span><code>${{esc(uName)}}</code></span>
                <span class="muted">${{esc(meta.count ?? grouped[uName].length)}} proc(s) · ${{esc(meta.rss_mib ?? 0)}} MiB</span>
              </div>
              ${{renderProcNodes(grouped[uName], "")}}
            </div>`;
          }}).join("");
        }}
      }}

      // Deferred digest & routing events
      const def = data.deferred_notifications || [];
      document.getElementById("deferred-box").innerHTML = def.length
        ? `<div class="summary-bar"><strong>Deferred digest (${{def.length}}):</strong> ` +
          def.slice(0, 5).map(n => `<code>${{esc(n.source)}}</code>: ${{esc((n.title || n.body || "").slice(0, 90))}}`).join(" · ") +
          `</div>`
        : `<div class="muted" style="font-size:12px;">Deferred digest: 0 waiting</div>`;

      const evs = data.events || [];
      document.getElementById("events-count").textContent = evs.length + " recent";
      document.getElementById("events-box").innerHTML = evs.length
        ? evs.slice(0, 20).map(ev => `<div class="ev-item">
            <span class="muted" title="${{esc(ev.created_at || "")}}">${{esc(fmtTime(ev.created_at))}}</span>
            <span>${{badge(ev.event_kind || "event")}}</span>
            <div class="ev-body">
              <code>${{esc(ev.source || "router")}}</code>
              ${{ev.type ? `<span class="muted">[${{esc(ev.type)}}${{ev.llm ? "/" + esc(ev.llm) : ""}}]</span>` : ""}}
              <span>${{esc(ev.summary)}}</span>
            </div>
          </div>`).join("")
        : `<div class="empty">No recent gateway routing events.</div>`;

      // Telemetry
      const tel = data.telemetry || [];
      document.getElementById("telemetry-count").textContent = tel.length + " turns";
      if (!tel.length) {{
        document.getElementById("telemetry-box").innerHTML = `<div class="empty">No RPC turns recorded since gateway start.</div>`;
      }} else {{
        document.getElementById("telemetry-box").innerHTML = `<table>
          <thead><tr><th>Session</th><th>Status</th><th>TTFT</th><th>Dur</th><th>Tokens (Cache Hit)</th><th>MCP / Bash</th><th>Adv</th></tr></thead>
          <tbody>${{tel.map(t => {{
            const uncached = Number(t.uncached_tokens || 0);
            const cached = Number(t.cached_tokens || 0);
            const tot = uncached + cached;
            const pct = tot > 0 ? Math.round((cached / tot) * 100) + "%" : "-";
            return `<tr>
              <td><code>${{esc(t.session)}}</code></td>
              <td>${{badge(t.status)}}</td>
              <td>${{t.ttft_ms != null ? (t.ttft_ms / 1000).toFixed(1) + "s" : "-"}}</td>
              <td>${{t.duration_ms != null ? (t.duration_ms / 1000).toFixed(1) + "s" : "-"}}</td>
              <td>${{esc(uncached)}} / ${{esc(cached)}} <span class="muted">(${{pct}})</span></td>
              <td>${{esc(t.native_mcp_calls)}} / ${{esc(t.bash_calls)}}</td>
              <td>${{esc(t.advisor_yielded)}}</td>
            </tr>`;
          }}).join("")}}</tbody>
        </table>`;
      }}
    }}

    let inFlight = false;
    async function load() {{
      if (inFlight) return;
      inFlight = true;
      try {{
        const resp = await fetch("/ui/overview", {{ headers: {{ "X-UI-Token": UI_TOKEN }} }});
        if (resp.status === 403) {{
          paused = true;
          document.getElementById("pause-btn").textContent = "Reload Page";
          document.getElementById("updated-at").textContent = "Gateway restarted — reload page";
          return;
        }}
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        render(await resp.json());
      }} catch (err) {{
        document.getElementById("updated-at").textContent = "Error: " + err.message;
      }} finally {{
        inFlight = false;
      }}
    }}

    document.getElementById("refresh-btn").addEventListener("click", load);
    document.getElementById("pause-btn").addEventListener("click", (ev) => {{
      paused = !paused;
      ev.target.textContent = paused ? "Resume (5s)" : "Pause (5s)";
    }});

    load();
    setInterval(() => {{ if (!paused) load(); }}, 5000);
  </script>
</body>
</html>
"""
