"""Peer discovery and unified flat `agents[]` merge (mesh + gateway sessions + Dagu + workers + host services)."""

from __future__ import annotations

import asyncio
import os
import re
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from mypai.mcp.peers.policy import PeersPolicy, _is_relative_to
from mypai.mcp.peers.workers import ManagedWorker
from mypai.rpc.process import (
    extract_session_id_from_file,
    iso_utc,
    read_omp_session_titles,
)

_LLM_STEP_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("lifeos", re.compile(r"\b(?:omp-call\b[^\n]*--lifeos|lifeos)\b")),
    ("omp", re.compile(r"\b(?:omp-call|omp)\b")),
    ("agy", re.compile(r"\b(?:agy-call|agy)\b")),
    ("llm", re.compile(r"/v1/chat/completions|local-router")),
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
    """Asynchronously scan non-mesh host processes (antigravity-gui, lifeos-pulse)."""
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
        if "systemd-run" in args or "peers-mcp" in args:
            continue
        kind: str | None = None
        if "pulse.ts" in args and comm != "bash":
            kind = "pulse"
        elif "/opt/Antigravity/antigravity" in args and "--type=" not in args:
            kind = "antigravity-gui"
        if not kind:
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
        found.append({"pid": pid, "kind": kind, "rss_mib": rss_mib, "uptime": etime, "cwd": cwd})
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


def _detect_llm_harness(text: str) -> str | None:
    """Detect whether a Dagu step command/script invokes an LLM harness."""
    for harness, pattern in _LLM_STEP_PATTERNS:
        if pattern.search(text):
            return harness
    return None


async def _query_running_dagu_llm_calls_async(
    dagu_url: str,
    *,
    username: str = "",
    password: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[dict[str, Any]]:
    """Asynchronously query Dagu for currently running LLM workflow steps."""
    base = dagu_url.rstrip("/")
    auth = httpx.BasicAuth(username, password) if username and password else None
    try:
        async with httpx.AsyncClient(timeout=2.0, auth=auth, transport=transport) as client:
            resp = await client.get(f"{base}/api/v1/dag-runs", params={"status": 1})
            if resp.status_code != 200:
                return []
            payload = resp.json()
            runs = payload.get("dagRuns", []) if isinstance(payload, dict) else []
            run_targets: list[tuple[str, str, dict[str, Any]]] = []
            for run in runs:
                if not isinstance(run, dict):
                    continue
                dag_name = str(run.get("name") or "")
                run_id = str(run.get("dagRunId") or "")
                if dag_name and run_id:
                    run_targets.append((dag_name, run_id, run))
            if not run_targets:
                return []

            detail_resps = await asyncio.gather(
                *(
                    client.get(
                        f"{base}/api/v1/dag-runs/{urllib.parse.quote(dag_name, safe='')}/{urllib.parse.quote(run_id, safe='')}"
                    )
                    for dag_name, run_id, _ in run_targets
                ),
                return_exceptions=True,
            )
            llm_calls: list[dict[str, Any]] = []
            for (dag_name, run_id, run), detail_resp in zip(run_targets, detail_resps, strict=True):
                if isinstance(detail_resp, BaseException) or detail_resp.status_code != 200:
                    continue
                detail = detail_resp.json()
                run_detail = (
                    detail.get("dagRunDetails")
                    if isinstance(detail, dict) and isinstance(detail.get("dagRunDetails"), dict)
                    else detail
                )
                nodes = run_detail.get("nodes", []) if isinstance(run_detail, dict) else []
                for node in nodes:
                    if not isinstance(node, dict):
                        continue
                    status_label = str(node.get("statusLabel") or "").lower()
                    if status_label != "running" and node.get("status") != 1:
                        continue
                    step = node.get("step") if isinstance(node.get("step"), dict) else {}
                    step_name = str(step.get("id") or step.get("name") or "step")
                    cmd_blob = " ".join(
                        str(step.get(k) or "") for k in ("command", "cmdWithArgs", "script", "run")
                    )
                    harness = _detect_llm_harness(cmd_blob)
                    if not harness:
                        continue
                    started_at = str(node.get("startedAt") or run.get("startedAt") or "") or None
                    llm_calls.append(
                        {
                            "id": f"dagu:{dag_name}/{run_id}/{step_name}",
                            "dag": dag_name,
                            "run_id": run_id,
                            "step": step_name,
                            "harness": harness,
                            "started_at": started_at,
                        }
                    )
            return llm_calls
    except Exception:
        return []


async def _query_gateway_sessions_async(
    gateway_url: str,
    *,
    gateway_token: str = "",
    transport: httpx.AsyncBaseTransport | None = None,
) -> tuple[bool, list[dict[str, Any]], int | None]:
    """Asynchronously query authenticated GET /v1/sessions on mypai-principal-gateway."""
    base = gateway_url.rstrip("/")
    headers: dict[str, str] = {}
    if gateway_token:
        headers["Authorization"] = f"Bearer {gateway_token}"
    try:
        async with httpx.AsyncClient(timeout=2.0, transport=transport) as client:
            resp = await client.get(f"{base}/v1/sessions", headers=headers)
            if resp.status_code in (401, 403, 503):
                return True, [], resp.status_code
            if resp.status_code != 200:
                return False, [], resp.status_code
            payload = resp.json()
            if not isinstance(payload, dict):
                return True, [], None
            raw_sessions = payload.get("sessions")
            if not isinstance(raw_sessions, list):
                return True, [], None
            return True, [item for item in raw_sessions if isinstance(item, dict)], None
    except Exception:
        return False, [], None


def _build_unified_agents(
    *,
    policy: PeersPolicy,
    mesh_peers: list[dict[str, Any]],
    managed_workers: list[ManagedWorker],
    gateway_reachable: bool,
    gateway_sessions: list[dict[str, Any]],
    gateway_auth_error: int | None,
    workflow_llm_calls: list[dict[str, Any]],
    host_processes: list[dict[str, Any]],
    pulse_health: dict[str, Any],
) -> list[dict[str, Any]]:
    """Assemble the single flat `ps`-like `agents[]` execution list with role-computed actions."""
    agents: list[dict[str, Any]] = []
    mesh_by_pid: dict[int, dict[str, Any]] = {}
    for p in mesh_peers:
        pid = p.get("pid")
        if isinstance(pid, int):
            mesh_by_pid[pid] = p
    claimed_pids: set[int] = set()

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

        agents.append(
            {
                "id": f"session:{name}",
                "pid": pid,
                "source": f"{pid}/omp" if pid is not None else f"session/{name}",
                "type": "headless-harness",
                "llm": "local",
                "created_at": sess.get("started_at"),
                "title": name,
                "status": status,
                "cwd": sess.get("cwd"),
                "owner": "gateway",
                "started_at": sess.get("started_at"),
                "actions": actions,
                "meta": {
                    "kind": str(sess.get("kind") or "agent"),
                    "legacy_type": "gateway-session",
                    "enabled": enabled,
                    "start": str(sess.get("start") or "on_demand"),
                    "peers_role": str(sess.get("peers_role") or "peer"),
                    "session_id": sess.get("session_id"),
                    "turn_count": int(sess.get("turn_count") or 0),
                    "idle_remaining_s": sess.get("idle_remaining_s"),
                    "mesh_registered": mesh_registered,
                    "gateway_reachable": gateway_reachable,
                },
            }
        )

    if not gateway_reachable or gateway_auth_error is not None:
        agents.append(
            {
                "id": "session:gateway",
                "pid": None,
                "source": "session/gateway",
                "type": "headless-harness",
                "llm": "local",
                "created_at": None,
                "title": "principal-gateway",
                "status": "degraded" if gateway_auth_error is not None else "unreachable",
                "cwd": None,
                "owner": "gateway",
                "started_at": None,
                "actions": [],
                "meta": {
                    "legacy_type": "gateway-session",
                    "gateway_reachable": gateway_reachable,
                    "auth_error": gateway_auth_error,
                },
            }
        )

    # 2. Managed workers spawned by this peers-mcp (`omp-rpc`, `lifeos-rpc`, `agy-acp`)
    for worker in managed_workers:
        snap = worker.snapshot()
        pid = snap.get("pid") if isinstance(snap.get("pid"), int) else None
        mesh_registered = False
        if pid is not None:
            claimed_pids.add(pid)
            mesh_registered = pid in mesh_by_pid
        actions = policy.actions_for_managed_worker(status=str(snap["status"]))
        worker_harness = "agy" if worker.harness == "agy-acp" else "omp"
        worker_llm = "cloud" if worker.harness == "agy-acp" else "local"
        agents.append(
            {
                "id": worker.peer_id,
                "pid": pid,
                "source": f"{pid}/{worker_harness}"
                if pid is not None
                else f"worker/{worker.peer_id}",
                "type": "headless-harness",
                "llm": worker_llm,
                "created_at": snap.get("started_at"),
                "title": worker.title,
                "status": _normalize_status(snap["status"]),
                "cwd": worker.cwd,
                "owner": "self",
                "started_at": snap.get("started_at"),
                "actions": actions,
                "meta": {
                    "harness": worker.harness,
                    "session_id": worker.session_id,
                    "acp_session_id": worker.acp_session_id,
                    "returncode": snap.get("returncode"),
                    "uptime_s": snap.get("uptime_s"),
                    "last_text_preview": snap.get("last_text_preview", ""),
                    "last_error": snap.get("last_error"),
                    "mesh_registered": mesh_registered,
                },
            }
        )

    # 3. Live external omp / lifeos terminals on daemon.sock mesh (deduped against owned/gateway PIDs)
    omp_session_titles = read_omp_session_titles()
    for peer in mesh_peers:
        pid = peer.get("pid")
        if not isinstance(pid, int) or pid in claimed_pids:
            continue
        cwd = peer.get("cwd") or peer.get("project")
        peer_sid = str(peer.get("sessionId") or "").strip() or extract_session_id_from_file(
            peer.get("sessionFile")
        )
        db_title = omp_session_titles.get(peer_sid) if peer_sid else None
        raw_title = str(peer.get("title") or peer.get("name") or "").strip()
        title = db_title or raw_title or f"pid:{pid}"
        is_gui = "antigravity" in raw_title.lower()
        is_lifeos = (
            isinstance(cwd, str)
            and _is_relative_to(Path(cwd).expanduser().resolve(), policy.private_root)
        ) or ("lifeos" in raw_title.lower())
        legacy_type = (
            "antigravity-gui" if is_gui else ("lifeos-terminal" if is_lifeos else "omp-terminal")
        )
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
                    "legacy_type": legacy_type,
                    "is_lifeos": is_lifeos,
                    "project": peer.get("project"),
                    "session_id": peer_sid,
                    "session_title": db_title or (raw_title if raw_title else None),
                    "session_file": peer.get("sessionFile"),
                    "subagents": peer.get("agents") or [],
                },
            }
        )

    # 4. Running Dagu workflow LLM calls
    for call in workflow_llm_calls:
        actions = policy.actions_for_workflow()
        wf_llm = "cloud" if call["harness"] == "agy" else "local"
        agents.append(
            {
                "id": call["id"],
                "pid": None,
                "source": f"{str(call['run_id'])[:8]}/dagu",
                "type": "workflow",
                "llm": wf_llm,
                "created_at": call.get("started_at"),
                "title": f"{call['dag']}:{call['step']} ({call['harness']})",
                "status": "running",
                "cwd": None,
                "owner": "dagu",
                "started_at": call.get("started_at"),
                "actions": actions,
                "meta": {
                    "legacy_type": "workflow-llm",
                    "dag": call["dag"],
                    "run_id": call["run_id"],
                    "step": call["step"],
                    "harness": call["harness"],
                },
            }
        )

    # 5. Host processes: merge lifeos-pulse with /healthz; list antigravity-gui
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
                    "legacy_type": "pulse",
                    "reachable": pulse_reachable,
                    "uptime_s": pulse_health.get("uptime_s"),
                    "uptime": pulse_proc.get("uptime") if pulse_proc else None,
                    "rss_mib": pulse_proc.get("rss_mib") if pulse_proc else None,
                    "error": pulse_health.get("error"),
                },
            }
        )

    for proc in host_processes:
        if proc.get("kind") != "antigravity-gui":
            continue
        pid = int(proc["pid"])
        gui_actions = policy.actions_for_external_process(has_pid=True)
        agents.append(
            {
                "id": f"pid:{pid}",
                "pid": pid,
                "source": f"{pid}/antigravity",
                "type": "interactive-gui",
                "llm": "cloud",
                "created_at": None,
                "title": "antigravity-gui",
                "status": "active",
                "cwd": proc.get("cwd"),
                "owner": "external",
                "started_at": None,
                "actions": gui_actions,
                "meta": {
                    "legacy_type": "antigravity-gui",
                    "rss_mib": proc.get("rss_mib"),
                    "uptime": proc.get("uptime"),
                },
            }
        )

    return agents
