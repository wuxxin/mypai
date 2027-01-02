"""Hermetic tests for Milestone 22 W1-D: isolated session:agy-ops sandbox, UDS daemon, config & DAG."""

from __future__ import annotations

import asyncio
import importlib.machinery
import importlib.util
import os
import stat
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, cast

import pytest
import yaml

from mypai.gateway.config import GatewayConfig, NamedSessionConfig, load_gateway_file
from mypai.gateway.remote_session import RemoteSocketSession
from mypai.rpc.agy_ops_daemon import AgyOpsDaemon

REPO_ROOT = Path(__file__).resolve().parents[2]
SANDBOX_CTL_PATH = REPO_ROOT / "bin" / "sandbox-ctl"


def _load_sandbox_ctl() -> ModuleType:
    name = "mypai_test_w1d_sandbox_ctl"
    if name in sys.modules:
        return sys.modules[name]
    loader = importlib.machinery.SourceFileLoader(name, str(SANDBOX_CTL_PATH))
    spec = importlib.util.spec_from_loader(name, loader)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_mock_agy_script(tmp_path: Path) -> Path:
    script = tmp_path / "mock_headless_agy.py"
    script.write_text(
        """#!/usr/bin/env python3
import json
import os
import sys
import threading
import time

print(json.dumps({"type": "ready"}), flush=True)

steers = []
follow_ups = []
aborted = threading.Event()
turn_lock = threading.Lock()
in_slow_turn = threading.Event()


def handle_prompt(req):
    aborted.clear()
    steers.clear()
    follow_ups.clear()
    msg = str(req.get("message") or "")
    parent_id = req.get("parent_call_id") or os.environ.get("MYPAI_PARENT_CALL_ID") or ""
    has_lifeos = "LIFEOS_CWD" in os.environ
    llm = os.environ.get("MYPAI_CALLER_LLM", "")
    sid = os.environ.get("MYPAI_SESSION_ID", "")

    if "CRASH_NOW" in msg:
        os._exit(42)

    if "WAIT_FOR_CONTROL" in msg:
        in_slow_turn.set()
        print(json.dumps({"type": "agent_start"}), flush=True)
        print(
            json.dumps(
                {
                    "type": "message_update",
                    "assistantMessageEvent": {"type": "text_delta", "delta": "working..."},
                }
            ),
            flush=True,
        )
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if aborted.is_set():
                in_slow_turn.clear()
                print(json.dumps({"type": "aborted"}), flush=True)
                return
            if steers or follow_ups:
                break
            time.sleep(0.02)
        in_slow_turn.clear()

    reply = (
        f"ok|msg={msg}|llm={llm}|lifeos={has_lifeos}|parent={parent_id}"
        f"|sid={sid}|steers={len(steers)}|follow_ups={len(follow_ups)}"
    )
    print(
        json.dumps(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "model": "gemini-cloud-test",
                    "content": [{"type": "text", "text": reply}],
                    "usage": {"input_tokens": 600, "cachedInputTokens": 100, "output_tokens": 150},
                },
            }
        ),
        flush=True,
    )
    print(json.dumps({"type": "result", "result": reply}), flush=True)


for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    req = json.loads(line)
    rtype = req.get("type")
    if rtype == "prompt":
        t = threading.Thread(target=handle_prompt, args=(req,), daemon=True)
        t.start()
    elif rtype == "steer":
        steers.append(req.get("message", ""))
    elif rtype == "follow_up":
        follow_ups.append(req.get("message", ""))
    elif rtype == "abort":
        aborted.set()
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_mypai_yml_agy_ops_service_zero_private_mounts_and_isolation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """mypai-agy-ops runs under mypai-core.target with ZERO mounts.private and strict socket isolation."""
    sctl = _load_sandbox_ctl()
    home = tmp_path / "home"
    xdg_cfg = home / ".config"
    xdg_run = tmp_path / "run"
    home.mkdir()
    xdg_cfg.mkdir()
    xdg_run.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_cfg))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_run))
    monkeypatch.setenv("PATH", "/usr/local/bin:/usr/bin")

    raw = sctl._yaml_load((REPO_ROOT / "mypai.yml").read_text(encoding="utf-8"))
    raw["install_source"] = str(REPO_ROOT)
    cfg = sctl.parse_yaml_config(raw, "mypai")

    assert "mypai-agy-ops" in cfg.services
    svc = cfg.services["mypai-agy-ops"]
    assert svc.enabled is True
    assert svc.mounts.private == []
    assert svc.slice == "mypai-core.slice"
    assert "mypai-core.target" in svc.unit.wanted_by
    assert "mypai-core.target" in svc.unit.part_of
    assert svc.helpers == ["mypai-dbus-secrets-proxy"]
    assert "gateway-token-peer-cloud.localhost" in str(svc.secrets.get("MYPAI_GATEWAY_TOKEN", ""))
    assert svc.secrets.get("GH_TOKEN") is None
    assert svc.secrets.get("HF_TOKEN") is None
    assert "mypai-agy-ops" in svc.cmd

    # Effective profile has ZERO private mounts and deny-by-default capabilities
    prof = sctl.build_effective_profile(cfg, service_name="mypai-agy-ops")
    assert prof.mounts.private == []
    assert prof.capabilities["network"] is True
    for cap_name, cap_val in prof.capabilities.items():
        if cap_name != "network":
            assert cap_val is False, f"mypai-agy-ops capability {cap_name} must be False"
    for lifeos_key in ("LIFEOS_CWD", "LIFEOS_DIR", "LIFEOS_CONFIG_DIR", "LIFEOS_EVIDENCE_ROOTS"):
        assert lifeos_key not in prof.env

    # Generated systemd unit enforces kernel isolation & per-service socket directories
    units = set(sctl.write_units_and_desktops(cfg))
    assert "mypai-agy-ops.service" in units
    assert "mypai-agy-ops-secrets.service" in units

    u_dir = xdg_cfg / "systemd" / "user"
    agy_unit = (u_dir / "mypai-agy-ops.service").read_text(encoding="utf-8")
    gw_unit = (u_dir / "mypai-gateway.service").read_text(encoding="utf-8")

    assert "agent-private/lifeos" not in agy_unit
    fake_home = tmp_path / "home"
    assert f"TemporaryFileSystem={fake_home / 'agent-private'}" in agy_unit
    assert agy_unit.index(f"TemporaryFileSystem={fake_home / 'agent-private'}") < agy_unit.index(
        f"BindPaths={fake_home / 'agent-private' / 'mypai'}:"
    )
    assert "LIFEOS_CWD=" not in agy_unit
    assert "mypai/dbus-secrets" in agy_unit
    assert "mypai/agy-ops" in agy_unit
    assert "mypai/desktop-bridge" not in agy_unit
    assert "RuntimeDirectory=mypai/agy-ops" in agy_unit
    assert "ProtectProc=invisible" in agy_unit
    assert "RestrictNamespaces=yes" in agy_unit
    assert "RestrictSUIDSGID=yes" in agy_unit
    assert "SystemCallArchitectures=native" in agy_unit
    assert "UnsetEnvironment=XDG_RUNTIME_DIR" in agy_unit
    assert "InaccessiblePaths=-/run/dbus/system_bus_socket" in agy_unit

    # Gateway gets mypai/agy-ops socket dir, but STILL zero dbus-secrets
    assert "mypai/agy-ops" in gw_unit
    assert "mypai/dbus-secrets" not in gw_unit

    # 1:1 executable launcher exists in bin/
    launcher = REPO_ROOT / "bin" / "mypai-agy-ops"
    assert launcher.is_file()
    assert os.access(launcher, os.X_OK)


def test_gateway_yml_models_yml_and_cost_aggregation_dag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify gateway.yml socket_path, models.yml llguidance compat, and nightly cost-aggregation DAG."""
    # NamedSessionConfig.socket_path expands $XDG_RUNTIME_DIR even when unset (UID fallback)
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    agy_cfg = next(s for s in file_cfg.sessions if s.name == "agy-ops")
    assert agy_cfg.enabled is True
    assert agy_cfg.socket_path == f"/run/user/{os.getuid()}/mypai/agy-ops/agy-ops.sock"
    assert "agent-private" not in str(agy_cfg.cwd)

    empty_spec = NamedSessionConfig(name="local-only", socket_path="")
    assert empty_spec.socket_path == ""
    none_spec = NamedSessionConfig.model_validate({"name": "local-none", "socket_path": None})
    assert none_spec.socket_path == ""

    # omp/agent/models.yml enables compat.supportsArgumentGrammars on local Strata chat
    models_doc = yaml.safe_load((REPO_ROOT / "omp" / "agent" / "models.yml").read_text("utf-8"))
    llama_models = {m["id"]: m for m in models_doc["providers"]["llama.cpp"]["models"]}
    assert llama_models["chat"]["compat"]["alwaysSendMaxTokens"] is True
    assert llama_models["chat"]["compat"]["supportsArgumentGrammars"] is True
    assert llama_models["chat"]["thinking"]["mode"] == "effort"
    assert llama_models["tiny"]["compat"]["alwaysSendMaxTokens"] is True

    # lifeos-cost-aggregation.yaml moved off */15 polling to nightly + on-demand params
    dag_doc = yaml.safe_load(
        (REPO_ROOT / "config" / "workflows" / "dags" / "lifeos-cost-aggregation.yaml").read_text(
            "utf-8"
        )
    )
    assert dag_doc["schedule"] == "15 3 * * *"
    assert "*/15" not in str(dag_doc["schedule"])
    assert dag_doc["queue"] == "cron-local"
    assert dag_doc["worker_selector"] == {"lane": "local", "lifeos": "true", "tier": "cron"}
    param_keys = {k for entry in (dag_doc.get("params") or []) for k in entry}
    assert {"TRIGGER", "SESSION_ID"}.issubset(param_keys)


@pytest.mark.asyncio
async def test_agy_ops_daemon_and_remote_session_uds_round_trip(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hermetic UDS round-trip verifying 0600 socket, send_turn, steer, abort, reset, idle unload, telemetry."""
    isolated_home = tmp_path / "isolated-home"
    isolated_home.mkdir()
    monkeypatch.setenv("HOME", str(isolated_home))
    monkeypatch.setenv("LIFEOS_CWD", str(tmp_path / "should-be-stripped"))

    mock_script = _write_mock_agy_script(tmp_path)
    sock_path = tmp_path / "run" / "agy-ops.sock"
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()

    daemon = AgyOpsDaemon(
        sock_path,
        cwd=work_dir,
        unload_on_idle=1800.0,
        cmd_override=[sys.executable, "-u", str(mock_script)],
    )
    await daemon.start()

    telemetry_rows: list[dict[str, Any]] = []

    class _FakeDb:
        async def upsert_turn_telemetry(self, **kwargs: Any) -> dict[str, Any]:
            telemetry_rows.append(kwargs)
            return kwargs

    spec = NamedSessionConfig(
        name="agy-ops",
        kind="agent",
        enabled=True,
        start="on_demand",
        unload_on_idle=1800.0,
        bin="headless-agy",
        lane="cloud",
        socket_path=str(sock_path),
        cwd=work_dir,
        peers_role="peer",
        max_context_tokens=32000,
        auto_reset_on_caller_change=True,
    )
    session = RemoteSocketSession(
        GatewayConfig(),
        spec,
        db=cast(Any, _FakeDb()),
    )

    try:
        # 1. Pre-bound socket permissions are strictly 0600
        mode = stat.S_IMODE(os.lstat(sock_path).st_mode)
        assert mode == 0o600

        # 2. Health + start + ensure_running
        await session.start()
        health = await session.health()
        assert health["ok"] is True
        assert health["service"] == "mypai-agy-ops"
        assert health["lifeos_mounted"] is False

        st0 = await session.ensure_running()
        assert st0["active"] is True
        assert session.is_active is True
        assert session.is_running is True
        assert st0["backend"] == "headless-agy"
        assert st0["lane"] == "cloud"
        first_sid = st0["session_id"]
        assert first_sid

        # 3. send_turn with parent_call_id propagation & telemetry persistence
        res = await session.send_turn(
            "hello cloud",
            sender="worker-alpha",
            parent_call_id="CL-parent-99",
        )
        assert res["status"] == "completed"
        assert "llm=cloud" in res["text"]
        assert "lifeos=False" in res["text"]
        assert "parent=CL-parent-99" in res["text"]
        assert f"sid={first_sid}" in res["text"]
        assert session.context_tokens == 850
        assert session.get_turn(res["turn_id"]) is not None
        assert len(session.list_turns(limit=5)) == 1
        assert any(
            row.get("parent_call_id") == "CL-parent-99" and row.get("status") == "done"
            for row in telemetry_rows
        )

        # 4. Mid-turn steer + unauthorized caller rejection
        turn_task = asyncio.create_task(
            session.send_message(
                "WAIT_FOR_CONTROL",
                sender="worker-alpha",
                wait_reply=True,
                timeout_s=10.0,
            )
        )
        for _ in range(50):
            if daemon.is_busy:
                break
            await asyncio.sleep(0.02)
        assert daemon.is_busy is True

        with pytest.raises(PermissionError, match="cannot steer"):
            await session.steer("hijack", sender="worker-intruder")

        steer_res = await session.steer("adjust course", sender="worker-alpha")
        assert steer_res["dispatched"] == "steer"
        slow_done = await turn_task
        assert slow_done["status"] == "completed"
        assert "steers=1" in slow_done["text"]

        # 5. Mid-turn abort
        abort_task = asyncio.create_task(
            session.send_message(
                "WAIT_FOR_CONTROL",
                sender="worker-alpha",
                wait_reply=True,
                timeout_s=10.0,
            )
        )
        for _ in range(50):
            if daemon.is_busy:
                break
            await asyncio.sleep(0.02)
        assert await session.abort() is True
        aborted_done = await abort_task
        assert aborted_done["status"] == "aborted"

        # 6. Auto-reset on caller switch creates a fresh session_id
        res_b = await session.send_turn("second caller", sender="worker-beta")
        assert res_b["status"] == "completed"
        second_sid = session.status()["session_id"]
        assert second_sid and second_sid != first_sid
        assert session.status()["context_reset_count"] >= 1

        # 7. Explicit reset & close_session
        reset_res = await session.reset(reason="manual_test")
        assert reset_res["reset"] is True
        assert session.is_active is False
        assert session.status()["state"] == "idle"

        # 8. Unexpected child crash settles cleanly as exited
        crash_res = await session.send_turn("CRASH_NOW", sender="worker-beta")
        assert crash_res["status"] == "exited"
        assert session.is_active is False
    finally:
        await session.stop()
        await daemon.stop()
        assert not sock_path.exists()


@pytest.mark.asyncio
async def test_agy_ops_daemon_refuses_lifeos_namespace_and_unloads_on_idle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Daemon fails closed if ~/agent-private/lifeos exists and unloads idle child via TimerHandle."""
    # 1. Fail-closed namespace check
    mounted_home = tmp_path / "mounted-home"
    (mounted_home / "agent-private" / "lifeos").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(mounted_home))

    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    with pytest.raises(ValueError, match="private LifeOS"):
        AgyOpsDaemon(tmp_path / "bad.sock", cwd=mounted_home / "agent-private" / "lifeos")

    sock_fail = tmp_path / "run-fail" / "agy-ops.sock"
    daemon_fail = AgyOpsDaemon(
        sock_fail,
        cwd=work_dir,
        cmd_override=[sys.executable, "-c", "print('should never run')"],
    )
    await daemon_fail.start()
    spec_fail = NamedSessionConfig(
        name="agy-ops",
        kind="agent",
        enabled=True,
        bin="headless-agy",
        lane="cloud",
        socket_path=str(sock_fail),
        cwd=work_dir,
    )
    client_fail = RemoteSocketSession(GatewayConfig(), spec_fail)
    try:
        with pytest.raises(PermissionError, match="agent-private/lifeos"):
            await client_fail.ensure_running()
        with pytest.raises(PermissionError, match="agent-private/lifeos"):
            await client_fail.send_turn("hello")
    finally:
        await client_fail.stop()
        await daemon_fail.stop()

    # 2. Resettable idle-unload timer cleanly shuts down warm child via EOF
    clean_home = tmp_path / "clean-home"
    clean_home.mkdir()
    monkeypatch.setenv("HOME", str(clean_home))
    mock_script = _write_mock_agy_script(tmp_path)
    sock_idle = tmp_path / "run-idle" / "agy-ops.sock"
    daemon_idle = AgyOpsDaemon(
        sock_idle,
        cwd=work_dir,
        unload_on_idle=0.15,
        cmd_override=[sys.executable, "-u", str(mock_script)],
    )
    await daemon_idle.start()
    try:
        st = await daemon_idle.ensure_running()
        assert st["active"] is True
        await asyncio.sleep(0.35)
        assert daemon_idle.is_active is False
        assert daemon_idle.status()["state"] == "idle"
    finally:
        await daemon_idle.stop()


def test_is_private_lifeos_path_resolves_symlinks_when_lifeos_cwd_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P2-2: symlinks resolving into agent-private/ are blocked even when LIFEOS_CWD is unset."""
    from mypai.gateway.rpc_session_base import is_private_lifeos_path

    monkeypatch.delenv("LIFEOS_CWD", raising=False)
    private_dir = tmp_path / "agent-private" / "lifeos"
    private_dir.mkdir(parents=True)
    alias_link = tmp_path / "benign-link"
    alias_link.symlink_to(private_dir)
    assert is_private_lifeos_path(alias_link) is True
    assert is_private_lifeos_path(tmp_path / "benign-dir") is False
