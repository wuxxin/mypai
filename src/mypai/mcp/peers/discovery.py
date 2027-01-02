"""Peer discovery and unified flat `agents[]` merge (live mesh + gateway named sessions + host processes)."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from mypai.http_clients import GatewayClient
from mypai.mcp.peers.policy import PeersPolicy, _is_relative_to
from mypai.omp_mesh import _ancestor_pids, _peer_owner_pid
from mypai.rpc.process import (
    extract_session_id_from_file,
    iso_utc,
    read_omp_session_titles,
)


def _epoch_to_iso(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    val = float(ts)
    if val <= 0:
        return None
    # Handle millisecond timestamps (e.g. omp daemon lastActivity)
    if val > 1e11:
        val /= 1000.0
    return iso_utc(datetime.fromtimestamp(val, tz=timezone.utc))


def _normalize_status(raw: Any, *, default: str = "idle") -> str:
    text = str(raw or "").strip().lower()
    if not text:
        return default
    mapping = {
        "ok": "active",
        "healthy": "active",
        "busy": "running",
        "working": "running",
        "streaming": "running",
        "in_progress": "running",
        "crashed": "exited",
    }
    return mapping.get(text, text)


async def _scan_host_processes_async() -> list[dict[str, Any]]:
    """Asynchronously scan non-mesh host service processes (lifeos-pulse)."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "ps",
            "-eo",
            "pid=,rss=,etime=,comm=,args=",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out_b, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
    except (OSError, TimeoutError):
        return []
    if proc.returncode != 0:
        return []

    found: list[dict[str, Any]] = []
    for line in out_b.decode("utf-8", errors="replace").splitlines():
        parts = line.strip().split(None, 4)
        if len(parts) < 5:
            continue
        pid_s, rss_s, etime, comm, args = parts
        if "systemd-run" in args or "mypai-mcp" in args:
            continue
        if "pulse.ts" not in args or comm == "bash":
            continue
        try:
            pid = int(pid_s)
            rss_mib = round(int(rss_s) / 1024.0, 1)
        except ValueError:
            continue
        try:
            cwd: str | None = os.readlink(f"/proc/{pid}/cwd")
        except OSError:
            cwd = None
        found.append({"pid": pid, "kind": "pulse", "rss_mib": rss_mib, "uptime": etime, "cwd": cwd})
    return found


async def _query_pulse_health_async(
    pulse_url: str,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, Any]:
    try:
        async with httpx.AsyncClient(timeout=2.0, transport=transport) as client:
            resp = await client.get(f"{pulse_url.rstrip('/')}/healthz")
            if resp.status_code == 200:
                try:
                    payload = resp.json()
                    if isinstance(payload, dict):
                        return {
                            "reachable": True,
                            "status": _normalize_status(payload.get("status", "active")),
                            "uptime_s": payload.get("uptime"),
                        }
                except ValueError:
                    pass
                return {"reachable": True, "status": "active"}
            return {"reachable": False, "status": "degraded", "status_code": resp.status_code}
    except Exception as exc:
        return {"reachable": False, "status": "unreachable", "error": str(exc)}


async def _query_gateway_sessions_async(
    gateway_url: str,
    *,
    gateway_token: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, list[dict[str, Any]], int | None]:
    """Asynchronously query authenticated GET /v1/sessions on mypai-gateway."""
    try:
        async with GatewayClient(
            base_url=gateway_url,
            bearer_token=gateway_token,
            timeout=2.0,
            transport=transport,
        ) as client:
            payload = await client.get_json("/v1/sessions")
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (401, 403, 503):
            return True, [], code
        return False, [], code
    except Exception:
        return False, [], None

    raw_sessions = payload.get("sessions")
    if not isinstance(raw_sessions, list):
        return True, [], None
    return True, [item for item in raw_sessions if isinstance(item, dict)], None


_GUI_IDLE_WINDOW_SECONDS = 1800.0


def _parse_iso_ts(raw: Any) -> float | None:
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


def _is_recent_gui_turn(turn: dict[str, Any], *, now_epoch: float) -> bool:
    raw_st = str(turn.get("status") or "").lower()
    if raw_st == "running":
        return True
    if raw_st not in ("done", "completed"):
        return False
    ref_epoch = _parse_iso_ts(turn.get("finished_at")) or _parse_iso_ts(turn.get("started_at"))
    return ref_epoch is not None and (now_epoch - ref_epoch) <= _GUI_IDLE_WINDOW_SECONDS


async def _query_gateway_active_gui_turns_async(
    gateway_url: str,
    *,
    gateway_token: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Query running or recently-active (<= 30m idle) ``agy:interactive`` GUI sessions (fail-soft)."""
    try:
        async with GatewayClient(
            base_url=gateway_url,
            bearer_token=gateway_token,
            timeout=2.0,
            transport=transport,
        ) as client:
            payload = await client.get_json(
                "/v1/telemetry/turns",
                params={"source": "agy:interactive", "limit": "20"},
            )
    except Exception:
        return []

    raw_turns = payload.get("turns") if isinstance(payload, dict) else None
    if not isinstance(raw_turns, list):
        return []
    now_epoch = datetime.now(timezone.utc).timestamp()
    return [
        item
        for item in raw_turns
        if isinstance(item, dict) and _is_recent_gui_turn(item, now_epoch=now_epoch)
    ]


def _read_proc_environ_map(pid: int, *, proc_root: Path = Path("/proc")) -> dict[str, str]:
    """Read key=value environment entries from ``/proc/<pid>/environ`` (fail-soft to empty dict)."""
    if pid <= 0:
        return {}
    try:
        raw = (proc_root / str(pid) / "environ").read_bytes()
    except OSError:
        return {}
    env_map: dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if not entry or b"=" not in entry:
            continue
        key_b, val_b = entry.split(b"=", 1)
        key = key_b.decode("utf-8", errors="ignore").strip()
        if key:
            env_map[key] = val_b.decode("utf-8", errors="ignore").strip()
    return env_map


def _normalize_cwd(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        return str(Path(raw).expanduser().resolve())
    except OSError:
        return raw.strip().rstrip("/") or None


def _build_unified_agents(
    *,
    policy: PeersPolicy,
    mesh_peers: list[dict[str, Any]],
    gateway_reachable: bool,
    gateway_sessions: list[dict[str, Any]],
    gateway_auth_error: int | None,
    host_processes: list[dict[str, Any]],
    pulse_health: dict[str, Any],
    active_gui_turns: list[dict[str, Any]] | None = None,
    ancestor_pids_fn: Callable[[int], set[int]] | None = None,
    proc_env_fn: Callable[[int], dict[str, str]] | None = None,
) -> list[dict[str, Any]]:
    """Assemble the flat `ps`-like `agents[]` list of live conversational peers and host services."""
    agents: list[dict[str, Any]] = []
    mesh_by_pid: dict[int, dict[str, Any]] = {}
    for p in mesh_peers:
        pid = p.get("pid")
        if isinstance(pid, int):
            mesh_by_pid[pid] = p
    claimed_pids: set[int] = set()
    session_agent_by_pid: dict[int, dict[str, Any]] = {}
    session_agent_by_sid: dict[str, dict[str, Any]] = {}
    session_agent_by_name: dict[str, dict[str, Any]] = {}
    active_session_agents_by_cwd: dict[str, list[dict[str, Any]]] = {}

    # 1. Gateway named sessions (`session:<name>`)
    for sess in gateway_sessions:
        name = str(sess.get("name") or "unnamed")
        enabled = bool(sess.get("enabled", True))
        raw_state = _normalize_status(sess.get("state"), default="idle")
        busy = bool(sess.get("busy", False))
        if not enabled:
            status = "disabled"
        elif busy:
            status = "running"
        else:
            status = raw_state
        pid = sess.get("pid") if isinstance(sess.get("pid"), int) else None
        mesh_registered = False
        if pid is not None:
            claimed_pids.add(pid)
            mesh_registered = pid in mesh_by_pid

        actions = policy.actions_for_gateway_session(enabled=enabled)
        sess_sid = str(sess.get("session_id") or "").strip() or None
        raw_lane = str(sess.get("lane") or "").strip().lower()
        sess_backend = str(sess.get("backend") or "").strip().lower()
        if raw_lane in ("local", "cloud"):
            sess_lane = raw_lane
        elif sess_backend == "headless-agy" or "agy" in name.lower():
            sess_lane = "cloud"
        else:
            sess_lane = "local"
        sess_source = (
            f"{pid}/agy"
            if pid is not None and sess_lane == "cloud"
            else (f"{pid}/omp" if pid is not None else f"session/{name}")
        )

        agent_entry: dict[str, Any] = {
            "id": f"session:{name}",
            "pid": pid,
            "source": sess_source,
            "type": "headless-harness",
            "llm": sess_lane,
            "lane": sess_lane,
            "created_at": sess.get("started_at"),
            "title": name,
            "status": status,
            "cwd": sess.get("cwd"),
            "owner": "gateway",
            "started_at": sess.get("started_at"),
            "actions": actions,
            "meta": {
                "kind": str(sess.get("kind") or "agent"),
                "lane": sess_lane,
                "backend": sess_backend or ("headless-agy" if sess_lane == "cloud" else "omp-rpc"),
                "enabled": enabled,
                "start": str(sess.get("start") or "on_demand"),
                "peers_role": str(sess.get("peers_role") or "peer"),
                "session_id": sess_sid,
                "turn_count": int(sess.get("turn_count") or 0),
                "idle_remaining_s": sess.get("idle_remaining_s"),
                "mesh_registered": mesh_registered,
                "gateway_reachable": gateway_reachable,
            },
        }
        agents.append(agent_entry)
        session_agent_by_name[name] = agent_entry
        if pid is not None:
            session_agent_by_pid[pid] = agent_entry
            norm_cwd = _normalize_cwd(sess.get("cwd"))
            if norm_cwd:
                active_session_agents_by_cwd.setdefault(norm_cwd, []).append(agent_entry)
        if sess_sid:
            session_agent_by_sid[sess_sid] = agent_entry

    if not gateway_reachable or gateway_auth_error is not None:
        agents.append(
            {
                "id": "session:gateway",
                "pid": None,
                "source": "session/gateway",
                "type": "headless-harness",
                "llm": "local",
                "created_at": None,
                "title": "mypai-gateway",
                "status": "degraded" if gateway_auth_error is not None else "unreachable",
                "cwd": None,
                "owner": "gateway",
                "started_at": None,
                "actions": [],
                "meta": {
                    "gateway_reachable": gateway_reachable,
                    "auth_error": gateway_auth_error,
                },
            }
        )

    # 2. Live external omp / lifeos terminals on daemon.sock mesh
    #    Deduplicate direct gateway session PIDs AND child omp / omp-peers MCP processes
    #    belonging to gateway-managed `session:*` instances.
    resolve_ancestors = ancestor_pids_fn or _ancestor_pids
    resolve_proc_env = proc_env_fn or _read_proc_environ_map
    omp_session_titles = read_omp_session_titles()

    def _matched_gateway_session(
        pid: int,
        peer: dict[str, Any],
        peer_sid: str | None,
        raw_title: str,
        cwd: Any,
    ) -> dict[str, Any] | None:
        if pid in session_agent_by_pid:
            return session_agent_by_pid[pid]
        if peer_sid and peer_sid in session_agent_by_sid:
            return session_agent_by_sid[peer_sid]
        owner_pid = _peer_owner_pid(peer)
        if owner_pid is not None and owner_pid in session_agent_by_pid:
            return session_agent_by_pid[owner_pid]
        ancestors = resolve_ancestors(pid)
        for anc in ancestors:
            if anc in session_agent_by_pid:
                return session_agent_by_pid[anc]
        proc_env = resolve_proc_env(pid)
        if proc_env:
            env_sid = proc_env.get("MYPAI_SESSION_ID", "").strip()
            if env_sid and env_sid in session_agent_by_sid:
                return session_agent_by_sid[env_sid]
            is_headless_child = (
                proc_env.get("MYPAI_CALLER_TYPE") == "headless-harness"
                or proc_env.get("MYPAI_PRINCIPAL_MODE") == "headless"
            )
            if is_headless_child:
                env_name = proc_env.get("MYPAI_SESSION_NAME", "").strip()
                if env_name and env_name in session_agent_by_name:
                    return session_agent_by_name[env_name]
        # Cross-sandbox / reparented-MCP fallback: an `omp-peers` MCP stdio sidecar
        # (no sessionFile/sessionId) running in the exact CWD of an active gateway session
        # is that session's child bridge, not an interactive terminal — even when reparented
        # under `systemd --user` (non-empty `ancestors`) or unable to read `/proc/<pid>/environ`.
        if (
            raw_title.lower() == "omp-peers"
            and not peer_sid
            and not peer.get("sessionFile")
            and owner_pid is None
        ):
            norm_cwd = _normalize_cwd(cwd)
            if norm_cwd and norm_cwd in active_session_agents_by_cwd:
                return active_session_agents_by_cwd[norm_cwd][0]
        return None

    for peer in mesh_peers:
        pid = peer.get("pid")
        if not isinstance(pid, int):
            continue
        cwd = peer.get("cwd") or peer.get("project")
        peer_sid = str(peer.get("sessionId") or "").strip() or extract_session_id_from_file(
            peer.get("sessionFile")
        )
        raw_title = str(peer.get("title") or peer.get("name") or "").strip()
        matched_session = _matched_gateway_session(pid, peer, peer_sid, raw_title, cwd)
        if matched_session is not None:
            matched_session["meta"]["mesh_registered"] = True
            continue
        db_title = omp_session_titles.get(peer_sid) if peer_sid else None
        title = db_title or raw_title or f"pid:{pid}"
        is_gui = "antigravity" in raw_title.lower()
        is_lifeos = (
            isinstance(cwd, str)
            and _is_relative_to(Path(cwd).expanduser().resolve(), policy.private_root)
        ) or ("lifeos" in raw_title.lower())
        harness = "antigravity" if is_gui else "omp"
        created_iso = _epoch_to_iso(peer.get("lastActivity"))

        actions = policy.actions_for_mesh_peer(peer)

        agents.append(
            {
                "id": f"pid:{pid}",
                "pid": pid,
                "source": f"{pid}/{harness}",
                "type": "interactive-gui" if is_gui else "interactive-terminal",
                "llm": "cloud" if is_gui else "local",
                "created_at": created_iso,
                "title": title,
                "status": _normalize_status(peer.get("status"), default="idle"),
                "cwd": cwd,
                "owner": "external",
                "started_at": created_iso,
                "actions": actions,
                "meta": {
                    "is_lifeos": is_lifeos,
                    "project": peer.get("project"),
                    "session_id": peer_sid,
                    "session_title": db_title or (raw_title if raw_title else None),
                    "session_file": peer.get("sessionFile"),
                    "subagents": peer.get("agents") or [],
                },
            }
        )

    # 2b. Running or recently-active (<= 30m idle) Antigravity GUI conversations via Gateway telemetry
    now_epoch = datetime.now(timezone.utc).timestamp()
    seen_gui_ids: set[str] = set()
    for turn in active_gui_turns or []:
        if not _is_recent_gui_turn(turn, now_epoch=now_epoch):
            continue
        is_running = str(turn.get("status") or "").lower() == "running"
        sid = str(turn.get("session_id") or "").strip()
        cid = str(turn.get("call_id") or "").strip()
        short_id = (sid[:8] if sid else cid[-8:]) or "agy"
        agent_id = f"agy:{short_id}"
        if agent_id in seen_gui_ids:
            continue
        seen_gui_ids.add(agent_id)
        model_name = str(turn.get("resolved_model") or turn.get("model") or "").strip() or None
        raw_meta = turn.get("metadata")
        meta_dict = raw_meta if isinstance(raw_meta, dict) else {}
        raw_pt = meta_dict.get("planner_turns")
        planner_turns = (
            int(raw_pt) if isinstance(raw_pt, int) and not isinstance(raw_pt, bool) else None
        )
        raw_title = str(turn.get("title") or "").strip()
        display_title = raw_title or f"Antigravity ({short_id})"
        agents.append(
            {
                "id": agent_id,
                "pid": None,
                "source": str(turn.get("source") or "agy:interactive"),
                "type": "interactive-gui",
                "llm": "cloud",
                "created_at": turn.get("started_at"),
                "title": display_title,
                "status": "running" if is_running else "idle",
                "cwd": None,
                "owner": "external",
                "started_at": turn.get("started_at"),
                "actions": [],
                "meta": {
                    "session_id": sid or None,
                    "call_id": cid or None,
                    "model": model_name,
                    "planner_turns": planner_turns,
                    "harness_call": turn.get("harness_call") or "agy:interactive",
                },
            }
        )

    # 3. Host service processes: merge lifeos-pulse with /healthz (Antigravity registers natively via daemon.sock)
    pulse_proc = next((p for p in host_processes if p.get("kind") == "pulse"), None)
    pulse_pid = pulse_proc["pid"] if pulse_proc is not None else None
    pulse_reachable = bool(pulse_health.get("reachable", False))
    if pulse_proc is not None or pulse_reachable:
        pulse_status = (
            _normalize_status(pulse_health.get("status"), default="active")
            if pulse_reachable
            else "degraded"
        )
        pulse_actions = policy.actions_for_external_process(has_pid=pulse_pid is not None)
        agents.append(
            {
                "id": "pulse",
                "pid": pulse_pid,
                "source": f"{pulse_pid}/pulse" if pulse_pid is not None else "service/pulse",
                "type": "headless-harness",
                "llm": None,
                "created_at": None,
                "title": "lifeos-pulse",
                "status": pulse_status,
                "cwd": pulse_proc.get("cwd") if pulse_proc else None,
                "owner": "service",
                "started_at": None,
                "actions": pulse_actions,
                "meta": {
                    "reachable": pulse_reachable,
                    "uptime_s": pulse_health.get("uptime_s"),
                    "uptime": pulse_proc.get("uptime") if pulse_proc else None,
                    "rss_mib": pulse_proc.get("rss_mib") if pulse_proc else None,
                    "error": pulse_health.get("error"),
                },
            }
        )

    return agents
