"""Unit tests for M4 mypai-desktop-bridge and GTK4/Libadwaita dialog spec parsing."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from mypai.desktop.bridge import DesktopBridgeService, DesktopDbusBackend, create_bridge_app
from mypai.desktop.dialog import parse_dialog_spec


class FakeDbusBackend(DesktopDbusBackend):
    """In-memory stub replacing python-dbus-fast for offline unit testing."""

    def __init__(self) -> None:
        super().__init__()
        self._connected = True
        self.idle_ms = 12_000
        self.locked = False
        self.dnd = False
        self.next_nid = 100
        self.sent: list[dict[str, Any]] = []
        self.closed_nids: list[int] = []

    async def connect(self) -> bool:
        self._connected = True
        return True

    async def disconnect(self) -> None:
        self._connected = False

    async def get_idle_ms(self) -> int:
        return self.idle_ms

    async def is_locked(self) -> bool:
        return self.locked

    async def is_dnd(self) -> bool:
        return self.dnd

    async def notify(
        self,
        *,
        title: str,
        body: str,
        urgency: str = "normal",
        app_icon: str = "dialog-information",
        actions: list[tuple[str, str]] | None = None,
        replaces_id: int = 0,
    ) -> int:
        nid = self.next_nid
        self.next_nid += 1
        self.sent.append(
            {
                "nid": nid,
                "title": title,
                "body": body,
                "urgency": urgency,
                "actions": list(actions or []),
            }
        )
        return nid

    async def close_notification(self, notification_id: int) -> None:
        self.closed_nids.append(notification_id)


def _mock_gateway_client(recorded: list[tuple[str, dict[str, Any], str]]) -> httpx.AsyncClient:
    def _handler(request: httpx.Request) -> httpx.Response:
        import json

        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        auth = request.headers.get("authorization", "")
        recorded.append((request.url.path, body, auth))
        return httpx.Response(200, json={"ok": True})

    return httpx.AsyncClient(transport=httpx.MockTransport(_handler), base_url="http://gateway")


def test_parse_dialog_spec_variants() -> None:
    ap = parse_dialog_spec(
        {
            "kind": "approval",
            "request_id": "AP-07",
            "title": "Run deployment",
            "summary": "kubectl apply -f prod.yaml",
            "source": "dagu",
            "risk": "high",
        }
    )
    assert ap.kind == "approval"
    assert ap.risk == "high"
    assert ap.request_id == "AP-07"

    ask_single = parse_dialog_spec(
        {
            "kind": "ask",
            "request_id": "AK-01",
            "question": "Pick DB",
            "options": ["PostgreSQL", "SQLite"],
            "default_option": "PostgreSQL",
        }
    )
    assert len(ask_single.questions) == 1
    assert ask_single.questions[0].options == ["PostgreSQL", "SQLite"]
    assert ask_single.questions[0].allow_multiple is False

    ask_multi = parse_dialog_spec(
        {
            "kind": "ask",
            "request_id": "AK-02",
            "questions": [
                {
                    "id": "langs",
                    "question": "Languages",
                    "options": ["Py", "Go"],
                    "allow_multiple": True,
                },
                {"id": "notes", "question": "Extra notes", "free_text": True},
            ],
        }
    )
    assert len(ask_multi.questions) == 2
    assert ask_multi.questions[0].allow_multiple is True
    assert ask_multi.questions[1].free_text is True


@pytest.mark.asyncio
async def test_desktop_bridge_presence_actions_dismiss_and_opt_in_dialog() -> None:
    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    client = _mock_gateway_client(recorded)

    dialog_calls: list[dict[str, Any]] = []

    async def fake_dialog(spec: dict[str, Any]) -> dict[str, Any]:
        dialog_calls.append(spec)
        if spec["kind"] == "approval":
            return {
                "submitted": True,
                "kind": "approval",
                "request_id": spec["request_id"],
                "decision": "approved",
                "note": "verified diff",
            }
        return {
            "submitted": True,
            "kind": "ask",
            "request_id": spec["request_id"],
            "selected_options": ["Option B"],
            "answer": "Option B",
            "answers": {"q1": "Option B"},
        }

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        gateway_token="tok-123",
        afk_threshold_ms=300_000,
        dbus_backend=dbus,
        dialog_launcher=fake_dialog,
        http_client=client,
    )

    # 1. Presence push (active -> locked)
    snap = await svc.poll_presence_once(force_push=True)
    assert snap.active is True
    assert recorded[-1][0] == "/v1/presence/desktop"
    assert recorded[-1][1]["active"] is True
    assert recorded[-1][2] == "Bearer tok-123"

    dbus.locked = True
    snap2 = await svc.poll_presence_once()
    assert snap2.active is False
    assert recorded[-1][1]["locked"] is True

    # 2. Direct Approve action button
    nid1 = await svc.send_notification(
        title="AP-01 — test",
        body="summary",
        urgency="critical",
        actions=[("approve:AP-01", "Approve"), ("deny:AP-01", "Deny")],
        request_id="AP-01",
        kind="approval",
    )
    await svc.handle_action_invoked(nid1, "approve:AP-01")
    assert (
        "/v1/approvals/AP-01/resolve",
        {"decision": "approved", "resolved_by": "desktop"},
        "Bearer tok-123",
    ) in recorded
    assert nid1 in dbus.closed_nids

    # 3. Quick-pick Ask action button
    nid2 = await svc.send_notification(
        title="AK-01",
        body="Choose",
        urgency="critical",
        actions=[("pick:AK-01:0", "Fast"), ("pick:AK-01:1", "Safe")],
        request_id="AK-01",
        kind="ask",
        options=["Fast", "Safe"],
    )
    await svc.handle_action_invoked(nid2, "pick:AK-01:1")
    assert (
        "/v1/asks/AK-01/answer",
        {"selected_options": ["Safe"], "answer": "Safe", "resolved_by": "desktop"},
        "Bearer tok-123",
    ) in recorded

    # 4. Opt-in [Details…] dialog (NEVER opened unsolicited)
    nid3 = await svc.send_notification(
        title="AP-02",
        body="big diff",
        urgency="critical",
        actions=[("details:AP-02", "Details…")],
        request_id="AP-02",
        kind="approval",
        dialog={
            "kind": "approval",
            "request_id": "AP-02",
            "title": "Review",
            "summary": "big diff",
        },
    )
    assert dialog_calls == []
    await svc.handle_action_invoked(nid3, "details:AP-02")
    await asyncio.sleep(0.05)
    assert len(dialog_calls) == 1
    assert any(
        p == "/v1/approvals/AP-02/resolve" and body.get("note") == "verified diff"
        for p, body, _ in recorded
    )

    # 5. User dismiss (reason=2) without acting -> Signal fallback callback
    nid4 = await svc.send_notification(
        title="AP-03",
        body="dismissed",
        urgency="critical",
        request_id="AP-03",
        kind="approval",
    )
    await svc.handle_notification_closed(nid4, 2)
    assert any(
        p == "/v1/desktop/dismissed" and body.get("request_id") == "AP-03"
        for p, body, _ in recorded
    )

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_http_routes() -> None:
    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    client = _mock_gateway_client(recorded)
    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        gateway_token="tok",
        dbus_backend=dbus,
        http_client=client,
    )
    app = create_bridge_app(svc)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bridge"
    ) as api:
        r_health = await api.get("/health")
        assert r_health.status_code == 200
        assert r_health.json()["ok"] is True

        r_notify = await api.post(
            "/v1/notifications",
            json={
                "title": "Hello",
                "body": "World",
                "urgency": "critical",
                "request_id": "AP-99",
                "kind": "approval",
                "actions": [{"id": "approve:AP-99", "label": "Approve"}],
            },
        )
        assert r_notify.status_code == 200
        nid = r_notify.json()["notification_id"]
        assert isinstance(nid, int)

        r_close = await api.post("/v1/requests/AP-99/close")
        assert r_close.status_code == 200
        assert r_close.json()["closed"] is True
        assert nid in dbus.closed_nids

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_bridge_defer_actions() -> None:
    dbus = FakeDbusBackend()
    recorded: list[tuple[str, dict[str, Any], str]] = []
    client = _mock_gateway_client(recorded)

    async def _defer_dialog(spec: dict[str, Any]) -> dict[str, Any]:
        return {
            "submitted": True,
            "action": "defer",
            "kind": spec["kind"],
            "request_id": spec["request_id"],
            "note": "after lunch" if spec["kind"] == "approval" else None,
        }

    svc = DesktopBridgeService(
        gateway_url="http://gateway",
        gateway_token="tok",
        dbus_backend=dbus,
        dialog_launcher=_defer_dialog,
        http_client=client,
    )

    nid1 = await svc.send_notification(
        title="AP-20",
        body="summary",
        urgency="critical",
        request_id="AP-20",
        kind="approval",
        dialog={"kind": "approval", "request_id": "AP-20", "title": "AP-20", "summary": "summary"},
    )
    await svc.handle_action_invoked(nid1, "details:AP-20")
    await asyncio.sleep(0.05)
    assert any(
        p == "/v1/park"
        and body.get("request_id") == "AP-20"
        and body.get("reason") == "desktop_defer"
        and body.get("note") == "after lunch"
        for p, body, _ in recorded
    )
    assert nid1 in dbus.closed_nids

    nid2 = await svc.send_notification(
        title="AK-21",
        body="Pick one",
        urgency="critical",
        request_id="AK-21",
        kind="ask",
        dialog={"kind": "ask", "request_id": "AK-21", "title": "Pick one", "options": ["A", "B"]},
    )
    await svc.handle_action_invoked(nid2, "answer:AK-21")
    await asyncio.sleep(0.05)
    assert any(
        p == "/v1/park"
        and body.get("request_id") == "AK-21"
        and body.get("reason") == "desktop_defer"
        for p, body, _ in recorded
    )
    assert nid2 in dbus.closed_nids

    nid3 = await svc.send_notification(
        title="AP-22",
        body="inline defer",
        urgency="critical",
        request_id="AP-22",
        kind="approval",
    )
    await svc.handle_action_invoked(nid3, "defer:AP-22")
    assert any(p == "/v1/park" and body.get("request_id") == "AP-22" for p, body, _ in recorded)
    assert nid3 in dbus.closed_nids

    await client.aclose()


@pytest.mark.asyncio
async def test_desktop_inspector_units_and_proc_tree(tmp_path: Any) -> None:
    from pathlib import Path

    from mypai.desktop.inspector import collect_mypai_procs, collect_mypai_units

    async def fake_runner(*args: str) -> tuple[int, str, str]:
        if args[0] == "list-dependencies":
            return (
                0,
                "mypai.target\n  mypai-io.target\n    mypai-desktop-bridge.service\n"
                "  mypai-core.target\n    mypai-gateway.service\n",
                "",
            )
        if args[0] == "show":
            return (
                0,
                "Id=mypai.target\nDescription=MyPAI Root\nLoadState=loaded\nActiveState=active\nSubState=active\n\n"
                "Id=mypai.timer\nDescription=MyPAI Delay\nLoadState=loaded\nActiveState=active\nSubState=waiting\n"
                "NextElapseUSecRealtime=Tue 2026-12-08 17:00:00 CET\nLastTriggerUSec=Tue 2026-12-08 15:00:00 CET\n"
                "Triggers=mypai.target\n\n"
                "Id=mypai-gateway.service\nDescription=MyPAI Gateway\nLoadState=loaded\nActiveState=active\n"
                "SubState=running\nMainPID=4242\nMemoryCurrent=104857600\nCPUUsageNSec=2500000000\n"
                "Slice=mypai-core.slice\n\n"
                "Id=mypai.slice\nDescription=MyPAI Slice\nLoadState=loaded\nActiveState=active\nSubState=active\n",
                "",
            )
        return 1, "", "unknown"

    units = await collect_mypai_units(runner=fake_runner)
    assert units["ok"] is True
    assert units["summary"]["active_services"] == 1
    assert units["summary"]["timers"] == 1
    assert units["services"][0]["id"] == "mypai-gateway.service"
    assert units["services"][0]["memory_mib"] == 100.0
    assert units["timers"][0]["triggers"] == ["mypai.target"]

    # Synthetic /proc and /sys/fs/cgroup tree
    root = Path(tmp_path)
    cg_root = root / "cgroup"
    proc_root = root / "proc"
    slice_dir = cg_root / "user.slice" / "user-1000.slice" / "user@1000.service" / "mypai.slice"
    gw_cg = slice_dir / "mypai-core.slice" / "mypai-gateway.service"
    gw_cg.mkdir(parents=True)
    (gw_cg / "cgroup.procs").write_text("100\n101\n", encoding="utf-8")

    (proc_root / "self").mkdir(parents=True)
    (proc_root / "self" / "cgroup").write_text(
        "0::/user.slice/user-1000.slice/user@1000.service/mypai.slice/mypai-io.slice/mypai-desktop-bridge.service\n",
        encoding="utf-8",
    )
    for pid, ppid, comm, cmd, rss_kb in (
        (100, 1, "python3", "python3\x00mypai-principal-gateway\x00", 51200),
        (101, 100, "omp", "omp\x00--mode=rpc-ui\x00", 20480),
    ):
        pdir = proc_root / str(pid)
        pdir.mkdir(parents=True)
        (pdir / "stat").write_text(
            f"{pid} ({comm}) S {ppid} 100 100 0 -1 0 0 0 0 0 50 10 0 0 20 0 2 0 100\n",
            encoding="utf-8",
        )
        (pdir / "status").write_text(
            f"Name:\t{comm}\nVmRSS:\t{rss_kb} kB\nThreads:\t2\n", encoding="utf-8"
        )
        (pdir / "cmdline").write_bytes(cmd.encode("utf-8"))
        (pdir / "cgroup").write_text(
            "0::/user.slice/user-1000.slice/user@1000.service/mypai.slice/mypai-core.slice/mypai-gateway.service\n",
            encoding="utf-8",
        )

    procs = collect_mypai_procs(proc_root=proc_root, cgroup_root=cg_root)
    assert procs["ok"] is True
    assert procs["summary"]["total_processes"] == 2
    assert procs["summary"]["total_rss_mib"] == 70.0
    assert len(procs["tree"]) == 1
    assert procs["tree"][0]["pid"] == 100
    assert procs["tree"][0]["children"][0]["pid"] == 101
