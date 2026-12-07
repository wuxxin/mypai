"""Read-only control-plane overview collector and zero-build-step HTML status dashboard (:22085/ui)."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

import httpx

from mypai.gateway.approvals import ApprovalService
from mypai.gateway.backends import ChatController, WorkflowTrigger
from mypai.gateway.channels.base import ChannelAdapter
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.polls import PollService
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import PrincipalRoutingEngine
from mypai.rpc.process import iso_utc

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


async def _read_omp_mesh_peers(config: GatewayConfig) -> list[dict[str, Any]]:
    """0-LLM Unix-socket probe of omp daemon.sock active agents room."""
    sock_path = config.omp_daemon_dir / "daemon.sock"
    token_path = config.omp_daemon_dir / "token"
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
                "build": "gateway-ui",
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


def _serialize_event(ev: dict[str, Any]) -> dict[str, Any]:
    out = dict(ev)
    for key in ("created_at", "expires_at"):
        val = out.get(key)
        if isinstance(val, datetime):
            out[key] = iso_utc(val)
    return out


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

    if probe_external:
        dagu_auth = (
            httpx.BasicAuth(config.dagu_auth_user, config.dagu_auth_password)
            if config.dagu_auth_password
            else None
        )
        router_url = f"{config.router_base_url.rstrip('/')}/models"
        pulse_url = f"{config.ui.pulse_url.rstrip('/')}/api/health"
        dagu_url = f"{config.dagu_base_url.rstrip('/')}/api/v1/health"
        syncthing_url = f"{config.ui.syncthing_url.rstrip('/')}/rest/noauth/health"

        async with httpx.AsyncClient(timeout=httpx.Timeout(1.5, connect=0.8)) as client:
            probes = await asyncio.gather(
                _probe_http(client, router_url),
                _probe_http(client, pulse_url),
                _probe_http(client, dagu_url, auth=dagu_auth),
                _probe_http(client, syncthing_url),
                _read_omp_mesh_peers(config),
                workflows.active_runs() if workflows is not None else asyncio.sleep(0, result=[]),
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
                include_delivered=False, limit=25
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

    # Build unified flat `ps`-like agents & sessions table
    agents: list[dict[str, Any]] = []
    session_statuses = sessions.status() if sessions is not None else [chat.status()]
    seen_pids: set[int] = set()
    for st in session_statuses:
        pid = st.get("pid")
        if isinstance(pid, int):
            seen_pids.add(pid)
        agents.append(
            {
                "id": f"session:{st.get('name', 'chat')}",
                "pid": pid,
                "type": f"gateway-{st.get('kind', 'session')}",
                "title": str(st.get("name") or "chat"),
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
        agents.append(
            {
                "id": f"pid:{pid}",
                "pid": pid,
                "type": "omp-mesh",
                "title": str(state_obj.get("title") or peer.get("title") or f"pid:{pid}"),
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
        agents.append(
            {
                "id": f"dagu:{run.get('name', '?')}/{str(run.get('dagRunId', ''))[:8]}",
                "pid": None,
                "type": "workflow-run",
                "title": str(run.get("name") or "workflow"),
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
                "kind": pl.get("kind") or "poll",
                "status": pl.get("status", "pending"),
                "risk": "normal",
                "source": pl.get("source", ""),
                "title": pl.get("question", ""),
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
            "url": config.router_base_url,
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

    return {
        "generated_at": iso_utc(now),
        "daemons": daemons,
        "presence": presence.snapshot(now) if presence is not None else {},
        "agents": agents,
        "open_requests": open_requests,
        "deferred_notifications": deferred_notifications,
        "events": recent_events,
        "telemetry": telemetry,
    }


def render_control_plane_html(ui_token: str) -> str:
    """Render the zero-build-step read-only control-plane status dashboard (GET /ui)."""
    safe_token = json.dumps(ui_token)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>MyPAI Control Plane (:22085)</title>
  <style>
    :root {{
      color-scheme: dark;
      --bg: #0f1117;
      --card: #171b24;
      --border: #262d3d;
      --text: #e6edf3;
      --muted: #8b949e;
      --ok: #2ea043;
      --warn: #d29922;
      --err: #f85149;
      --info: #58a6ff;
      --parked: #a371f7;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0; padding: 18px 22px; background: var(--bg); color: var(--text);
      font: 13px/1.45 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }}
    header {{
      display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between;
      gap: 12px; margin-bottom: 16px; border-bottom: 1px solid var(--border); padding-bottom: 12px;
    }}
    h1 {{ margin: 0; font-size: 17px; font-weight: 600; letter-spacing: 0.2px; }}
    h2 {{ margin: 0 0 10px 0; font-size: 13px; text-transform: uppercase; letter-spacing: 0.6px; color: var(--muted); }}
    .pills {{ display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }}
    .pill {{
      display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
      border-radius: 999px; border: 1px solid var(--border); background: var(--card);
      color: var(--text); text-decoration: none; font-size: 12px;
    }}
    .pill:hover {{ border-color: var(--info); }}
    .dot {{ width: 8px; height: 8px; border-radius: 50%; display: inline-block; }}
    .dot.ok {{ background: var(--ok); }}
    .dot.err {{ background: var(--err); }}
    .dot.warn {{ background: var(--warn); }}
    .dot.parked {{ background: var(--parked); }}
    .controls {{ display: flex; gap: 8px; align-items: center; color: var(--muted); font-size: 12px; }}
    button {{
      background: var(--card); color: var(--text); border: 1px solid var(--border);
      border-radius: 6px; padding: 4px 10px; cursor: pointer; font-size: 12px;
    }}
    button:hover {{ border-color: var(--info); }}
    .grid {{ display: grid; grid-template-columns: 1fr; gap: 14px; }}
    .grid-2 {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(440px, 1fr)); gap: 14px; }}
    .card {{
      background: var(--card); border: 1px solid var(--border); border-radius: 8px;
      padding: 12px 14px; overflow-x: auto;
    }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }}
    th {{ color: var(--muted); font-weight: 600; white-space: nowrap; }}
    tr:last-child td {{ border-bottom: none; }}
    code {{ font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11.5px; color: #c9d1d9; }}
    .badge {{
      display: inline-block; padding: 1px 7px; border-radius: 999px; font-size: 11px;
      font-weight: 600; border: 1px solid var(--border);
    }}
    .badge.active, .badge.running, .badge.ok {{ color: #7ee787; border-color: #2ea04366; }}
    .badge.idle {{ color: var(--muted); }}
    .badge.pending, .badge.waking {{ color: #e3b341; border-color: #d2992266; }}
    .badge.parked {{ color: #d2a8ff; border-color: #a371f766; }}
    .badge.high, .badge.error, .badge.exited {{ color: #ff7b72; border-color: #f8514966; }}
    .muted {{ color: var(--muted); }}
    .empty {{ color: var(--muted); font-style: italic; padding: 8px 0; }}
    .ev-line {{ padding: 4px 0; border-bottom: 1px solid var(--border); font-size: 12px; }}
    .ev-line:last-child {{ border-bottom: none; }}
  </style>
</head>
<body>
  <header>
    <div>
      <h1>MyPAI Control Plane <span class="muted">(:22085 · read-only)</span></h1>
      <div class="pills" id="daemon-pills" style="margin-top:8px;"></div>
    </div>
    <div class="controls">
      <span id="updated-at">Loading…</span>
      <button id="refresh-btn" type="button">Refresh</button>
      <button id="pause-btn" type="button">Pause (5s)</button>
    </div>
  </header>

  <div class="grid">
    <section class="card">
      <h2>Unified Agents &amp; Sessions (ps)</h2>
      <div id="agents-box"></div>
    </section>

    <section class="card">
      <h2>Pending &amp; PARKED Approvals / Asks / Polls</h2>
      <div id="requests-box"></div>
    </section>

    <div class="grid-2">
      <section class="card">
        <h2>Deferred Digest &amp; Routing Tail</h2>
        <div id="deferred-box" style="margin-bottom:10px;"></div>
        <div id="events-box"></div>
      </section>

      <section class="card">
        <h2>Recent RPC Turn Telemetry</h2>
        <div id="telemetry-box"></div>
      </section>
    </div>
  </div>

  <script>
    const UI_TOKEN = {safe_token};
    let paused = false;

    function esc(s) {{
      return String(s ?? "").replace(/[&<>"]/g, c => ({{"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;"}}[c]));
    }}

    function badge(val) {{
      const v = String(val ?? "idle").toLowerCase();
      return `<span class="badge ${{esc(v)}}">${{esc(v)}}</span>`;
    }}

    function render(data) {{
      document.getElementById("updated-at").textContent = "Updated " + (data.generated_at || "");

      const d = data.daemons || {{}};
      const p = data.presence || {{}};
      const pills = [
        {{ label: "Gateway :22085", ok: d.gateway?.ok, sub: d.gateway?.sse_connected ? "SSE ok" : "SSE down", href: null }},
        {{ label: "Router :21080", ok: d.local_router?.ok, sub: d.local_router?.models != null ? d.local_router.models + " models" : "", href: null }},
        {{ label: "Dagu :22080", ok: d.dagu?.ok, sub: (d.dagu?.active_runs || 0) + " active", href: d.dagu?.url }},
        {{ label: "Pulse :31337", ok: d.pulse?.ok, sub: "", href: d.pulse?.url }},
        {{ label: "Syncthing :8384", ok: d.syncthing?.ok, sub: "", href: d.syncthing?.url }},
      ];
      let pillsHtml = pills.map(item => {{
        const dot = `<span class="dot ${{item.ok ? "ok" : "err"}}"></span>`;
        const sub = item.sub ? ` <span class="muted">· ${{esc(item.sub)}}</span>` : "";
        if (item.href) {{
          return `<a class="pill" href="${{esc(item.href)}}" target="_blank" rel="noopener">${{dot}}${{esc(item.label)}}${{sub}}</a>`;
        }}
        return `<span class="pill">${{dot}}${{esc(item.label)}}${{sub}}</span>`;
      }}).join("");

      const presState = p.manual_dnd ? "DND" : (p.desktop_available ? "Desktop Active" : (p.mobile_silent ? "Silent Hours" : "Mobile"));
      const presDot = p.manual_dnd || p.mobile_silent ? "parked" : (p.desktop_available ? "ok" : "warn");
      pillsHtml += `<span class="pill"><span class="dot ${{presDot}}"></span>Presence: ${{esc(presState)}} <span class="muted">→ ${{esc(p.interactive_target || "signal")}}</span></span>`;
      document.getElementById("daemon-pills").innerHTML = pillsHtml;

      const agents = data.agents || [];
      if (!agents.length) {{
        document.getElementById("agents-box").innerHTML = `<div class="empty">No active agents or sessions.</div>`;
      }} else {{
        document.getElementById("agents-box").innerHTML = `<table>
          <thead><tr><th>ID</th><th>Type</th><th>Title</th><th>Status</th><th>PID</th><th>Role / Approver</th><th>Turns</th><th>Idle Left</th><th>CWD</th></tr></thead>
          <tbody>${{agents.map(a => `<tr>
            <td><code>${{esc(a.id)}}</code></td>
            <td>${{esc(a.type)}}</td>
            <td>${{esc(a.title)}}</td>
            <td>${{badge(a.busy ? "running" : a.status)}}</td>
            <td><code>${{esc(a.pid ?? "-")}}</code></td>
            <td>${{esc(a.peers_role || "-")}}${{a.approver ? " → " + esc(a.approver) : ""}}</td>
            <td>${{esc(a.turn_count ?? "-")}}</td>
            <td>${{a.idle_remaining_s != null ? Math.round(a.idle_remaining_s / 60) + "m" : "-"}}</td>
            <td><code>${{esc(a.cwd || "-")}}</code></td>
          </tr>`).join("")}}</tbody>
        </table>`;
      }}

      const reqs = data.open_requests || [];
      if (!reqs.length) {{
        document.getElementById("requests-box").innerHTML = `<div class="empty">No pending or parked approvals, asks, or polls.</div>`;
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

      const def = data.deferred_notifications || [];
      document.getElementById("deferred-box").innerHTML = def.length
        ? `<div><strong>Deferred digest (${{def.length}}):</strong> ` +
          def.slice(0, 5).map(n => `<code>${{esc(n.source)}}</code>: ${{esc((n.title || n.body || "").slice(0, 80))}}`).join(" · ") +
          `</div>`
        : `<div class="muted">Deferred digest: 0 waiting</div>`;

      const evs = data.events || [];
      document.getElementById("events-box").innerHTML = evs.length
        ? evs.slice(0, 20).map(ev => `<div class="ev-line">
            <span class="muted">${{esc((ev.created_at || "").slice(11, 19))}}</span>
            ${{badge(ev.event_kind)}}
            <code>${{esc(ev.source)}}</code>
            <span>${{esc(ev.summary)}}</span>
          </div>`).join("")
        : `<div class="empty">No recent gateway routing events.</div>`;

      const tel = data.telemetry || [];
      if (!tel.length) {{
        document.getElementById("telemetry-box").innerHTML = `<div class="empty">No RPC turns recorded since gateway start.</div>`;
      }} else {{
        document.getElementById("telemetry-box").innerHTML = `<table>
          <thead><tr><th>Session</th><th>Status</th><th>TTFT</th><th>Dur</th><th>Uncached / Cached</th><th>MCP / Bash</th><th>Adv</th></tr></thead>
          <tbody>${{tel.map(t => `<tr>
            <td><code>${{esc(t.session)}}</code></td>
            <td>${{badge(t.status)}}</td>
            <td>${{t.ttft_ms != null ? (t.ttft_ms / 1000).toFixed(1) + "s" : "-"}}</td>
            <td>${{t.duration_ms != null ? (t.duration_ms / 1000).toFixed(1) + "s" : "-"}}</td>
            <td>${{esc(t.uncached_tokens)}} / ${{esc(t.cached_tokens)}}</td>
            <td>${{esc(t.native_mcp_calls)}} / ${{esc(t.bash_calls)}}</td>
            <td>${{esc(t.advisor_yielded)}}</td>
          </tr>`).join("")}}</tbody>
        </table>`;
      }}
    }}

    async function load() {{
      try {{
        const resp = await fetch("/ui/overview", {{ headers: {{ "X-UI-Token": UI_TOKEN }} }});
        if (!resp.ok) throw new Error("HTTP " + resp.status);
        render(await resp.json());
      }} catch (err) {{
        document.getElementById("updated-at").textContent = "Error: " + err.message;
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
