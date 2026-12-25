"""Unit tests for peers-mcp discovery & policy after retiring ps-based antigravity-gui scraping."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from mypai.mcp.peers import discovery
from mypai.mcp.peers.policy import PeersPolicy


class _FakePsProcess:
    def __init__(self, stdout: bytes, returncode: int = 0) -> None:
        self._stdout = stdout
        self.returncode = returncode

    async def communicate(self) -> tuple[bytes, bytes]:
        return self._stdout, b""


@pytest.mark.asyncio
async def test_scan_host_processes_keeps_pulse_and_ignores_antigravity_gui(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ps_lines = "\n".join(
        [
            "  1234  40960 01:23:45 bun bun run /home/wuxxin/agent-private/lifeos/pulse.ts",
            "  1235   8192 00:01:00 bash bash -c bun run pulse.ts",
            "  2001 524288 02:10:00 antigravity /opt/Antigravity/antigravity --enable-features=UseOzonePlatform",
            "  2002 102400 02:10:00 antigravity /opt/Antigravity/antigravity --type=renderer",
            "  2003  20480 00:05:00 python3 python3 -m mypai.mcp.peers --title=antigravity-bridge",
            "  2004  12288 00:10:00 systemd-run systemd-run --user pulse.ts",
        ]
    ).encode("utf-8")

    async def _fake_exec(*_args: Any, **_kwargs: Any) -> _FakePsProcess:
        return _FakePsProcess(ps_lines, returncode=0)

    monkeypatch.setattr(discovery.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(
        discovery.os,
        "readlink",
        lambda path: "/home/wuxxin/agent-private/lifeos" if path == "/proc/1234/cwd" else "",
    )

    procs = await discovery._scan_host_processes_async()
    assert len(procs) == 1
    assert procs[0] == {
        "pid": 1234,
        "kind": "pulse",
        "rss_mib": 40.0,
        "uptime": "01:23:45",
        "cwd": "/home/wuxxin/agent-private/lifeos",
    }
    assert all(p.get("kind") != "antigravity-gui" for p in procs)


def test_build_unified_agents_no_synthetic_antigravity_gui_and_preserves_native_bridge(
    tmp_path: Path,
) -> None:
    shared_dir = tmp_path / "agent-shared" / "code" / "mypai"
    shared_dir.mkdir(parents=True)
    policy = PeersPolicy.load(role="admin", home_dir=tmp_path, environ={})

    mesh_peers = [
        {
            "pid": 77001,
            "project": str(shared_dir),
            "cwd": str(shared_dir),
            "status": "idle",
            "lastActivity": 1798100000000,
            "agents": [],
            "title": "antigravity-bridge",
        }
    ]
    # Even if a caller passes a legacy host_process record with kind="antigravity-gui",
    # _build_unified_agents must ignore it so zero duplicate synthetic GUI entries appear.
    host_processes = [
        {
            "pid": 54321,
            "kind": "pulse",
            "rss_mib": 32.5,
            "uptime": "03:00",
            "cwd": str(tmp_path / "agent-private" / "lifeos"),
        },
        {
            "pid": 99999,
            "kind": "antigravity-gui",
            "rss_mib": 512.0,
            "uptime": "01:00",
            "cwd": str(shared_dir),
        },
    ]

    agents = discovery._build_unified_agents(
        policy=policy,
        mesh_peers=mesh_peers,
        gateway_reachable=True,
        gateway_sessions=[],
        gateway_auth_error=None,
        host_processes=host_processes,
        pulse_health={"reachable": True, "status": "active", "uptime_s": 180},
    )

    by_id = {a["id"]: a for a in agents}
    assert set(by_id.keys()) == {"pid:77001", "pulse"}

    # Native daemon.sock antigravity-bridge appears exactly once
    gui_agents = [a for a in agents if a["type"] == "interactive-gui"]
    assert len(gui_agents) == 1
    assert gui_agents[0]["id"] == "pid:77001"
    assert gui_agents[0]["source"] == "77001/antigravity"
    assert gui_agents[0]["title"] == "antigravity-bridge"
    assert gui_agents[0]["llm"] == "cloud"
    assert not any(a.get("title") == "antigravity-gui" for a in agents)

    # Pulse health probe + PID merge remains intact
    pulse = by_id["pulse"]
    assert pulse["pid"] == 54321
    assert pulse["status"] == "active"
    assert pulse["actions"] == ["stop"]
    assert pulse["meta"]["reachable"] is True
    assert pulse["meta"]["uptime_s"] == 180


def test_policy_actions_for_external_process_by_role(tmp_path: Path) -> None:
    for role, expected in (
        ("limited", []),
        ("peer", []),
        ("coordinator", []),
        ("admin", ["stop"]),
    ):
        pol = PeersPolicy.load(role=role, home_dir=tmp_path, environ={})
        assert pol.actions_for_external_process(has_pid=True) == expected
        assert pol.actions_for_external_process(has_pid=False) == []


def test_build_unified_agents_surfaces_active_agy_gui_turns(tmp_path: Path) -> None:
    from datetime import datetime, timedelta, timezone

    now = datetime.now(timezone.utc)
    recent_iso = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    stale_iso = (now - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")

    policy = PeersPolicy.load(role="coordinator", home_dir=tmp_path, environ={})
    agents = discovery._build_unified_agents(
        policy=policy,
        mesh_peers=[],
        gateway_reachable=True,
        gateway_sessions=[],
        gateway_auth_error=None,
        host_processes=[],
        pulse_health={"reachable": False, "status": "unreachable"},
        active_gui_turns=[
            {
                "call_id": "CL-2bfbcc6a-30f2-44b5-8426-48035901d027",
                "source": "agy:interactive",
                "caller_type": "interactive-gui",
                "session_id": "2bfbcc6a-30f2-44b5-8426-48035901d027",
                "model": "gemini-4-neon-high",
                "resolved_model": "gemini-4-neon-high",
                "title": "Phase 19 Wave 1",
                "status": "running",
                "started_at": recent_iso,
                "metadata": {"hook": "PreInvocation", "planner_turns": 42},
            },
            {
                "call_id": "CL-11111111-1111-1111-1111-111111111111",
                "source": "agy:interactive",
                "caller_type": "interactive-gui",
                "session_id": "11111111-1111-1111-1111-111111111111",
                "model": "gemini-4-neon-high",
                "status": "done",
                "started_at": recent_iso,
                "finished_at": recent_iso,
            },
            {
                "call_id": "CL-00000000-0000-0000-0000-000000000000",
                "source": "agy:interactive",
                "caller_type": "interactive-gui",
                "session_id": "00000000-0000-0000-0000-000000000000",
                "status": "done",
                "started_at": stale_iso,
                "finished_at": stale_iso,
            },
        ],
    )
    by_id = {a["id"]: a for a in agents}
    assert set(by_id.keys()) == {"agy:2bfbcc6a", "agy:11111111"}
    ag = by_id["agy:2bfbcc6a"]
    assert ag["type"] == "interactive-gui"
    assert ag["llm"] == "cloud"
    assert ag["status"] == "running"
    assert ag["title"] == "Phase 19 Wave 1"
    assert ag["meta"]["model"] == "gemini-4-neon-high"
    assert ag["meta"]["planner_turns"] == 42
    assert by_id["agy:11111111"]["status"] == "idle"


def test_build_unified_agents_deduplicates_gateway_session_child_omp_peers(
    tmp_path: Path,
) -> None:
    """Gateway-managed session:* child omp/omp-peers processes never emit phantom pid:<N> duplicates."""
    lifeos_dir = tmp_path / "agent-private" / "lifeos"
    lifeos_dir.mkdir(parents=True)
    policy = PeersPolicy.load(role="admin", home_dir=tmp_path, environ={})

    gateway_sessions = [
        {
            "name": "lifeos-ops",
            "kind": "agent",
            "enabled": True,
            "state": "active",
            "busy": False,
            "pid": 50100,
            "session_id": "sid-lifeos-ops-1",
            "cwd": str(lifeos_dir),
            "peers_role": "coordinator",
        },
        {
            "name": "principal-chat",
            "kind": "chat",
            "enabled": True,
            "state": "active",
            "busy": False,
            "pid": 50200,
            "session_id": "sid-principal-chat-1",
            "cwd": str(lifeos_dir),
            "peers_role": "coordinator",
        },
    ]

    mesh_peers = [
        # 1. Child omp-peers advertising ownerPid == lifeos-ops PID
        {
            "pid": 50101,
            "ownerPid": 50100,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "title": "omp-peers",
            "sessionFile": None,
        },
        # 2. Child process linked via /proc PPid / ancestor lineage to principal-chat PID
        {
            "pid": 50201,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "title": "omp-peers",
            "sessionFile": None,
        },
        # 3. Child process linked via matching sessionId
        {
            "pid": 50102,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "sessionId": "sid-lifeos-ops-1",
            "status": "idle",
            "title": "lifeos-rpc-child",
        },
        # 4. Child process linked via /proc/<pid>/environ headless session env
        {
            "pid": 50103,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "title": "omp-peers",
            "sessionFile": None,
        },
        # 5. Cross-sandbox fallback: omp-peers sidecar with no /proc access in active gateway session CWD
        {
            "pid": 50104,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "title": "omp-peers",
            "sessionFile": None,
        },
        # 5b. Reparented omp-peers sidecar (non-empty systemd --user ancestors, unreadable /proc environ)
        {
            "pid": 50105,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "title": "omp-peers",
            "sessionFile": None,
        },
        # 6. Genuine separate interactive terminal in the same CWD MUST remain visible!
        {
            "pid": 50999,
            "project": str(lifeos_dir),
            "cwd": str(lifeos_dir),
            "status": "idle",
            "title": "lifeos-interactive-terminal",
            "sessionFile": "/tmp/sessions/2026-12-25_aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee.jsonl",
        },
    ]

    def _fake_ancestors(pid: int) -> set[int]:
        if pid == 50201:
            return {50200, 1}
        if pid == 50105:
            return {4006, 1}
        return set()

    def _fake_proc_env(pid: int) -> dict[str, str]:
        if pid == 50103:
            return {
                "MYPAI_CALLER_TYPE": "headless-harness",
                "MYPAI_SESSION_NAME": "lifeos-ops",
            }
        return {}

    agents = discovery._build_unified_agents(
        policy=policy,
        mesh_peers=mesh_peers,
        gateway_reachable=True,
        gateway_sessions=gateway_sessions,
        gateway_auth_error=None,
        host_processes=[],
        pulse_health={"reachable": False, "status": "unreachable"},
        ancestor_pids_fn=_fake_ancestors,
        proc_env_fn=_fake_proc_env,
    )

    by_id = {a["id"]: a for a in agents}
    assert set(by_id.keys()) == {"session:lifeos-ops", "session:principal-chat", "pid:50999"}
    assert by_id["session:lifeos-ops"]["meta"]["mesh_registered"] is True
    assert by_id["session:principal-chat"]["meta"]["mesh_registered"] is True
    assert by_id["pid:50999"]["type"] == "interactive-terminal"
    assert by_id["pid:50999"]["title"] == "lifeos-interactive-terminal"
