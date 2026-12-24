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
