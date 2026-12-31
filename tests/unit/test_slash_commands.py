"""Unit & HTTP parity tests for unified Gateway slash commands (Signal, /ui/chat/turns, /v1/chat/turns)."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import pytest
from starlette.testclient import TestClient

import mypai.gateway.slash_commands as slash_mod
from mypai.gateway.api import create_http_app
from mypai.gateway.board import BoardService
from mypai.gateway.channels.base import InboundEvent, OutboundResult
from mypai.gateway.config import BoardConfig, GatewayConfig, UiConfig
from mypai.gateway.events import UiEvent, UiEventBus
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.media import MediaPipeline
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.schemas import SlashCommandSpec
from mypai.gateway.slash_commands import (
    SLASH_COMMANDS,
    match_slash_command,
    serialize_slash_commands,
)
from tests.unit.test_board import InMemoryBoardDb

OWNER = "owner-uuid-phase20"


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.reactions: list[tuple[str, int]] = []

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, text: str, **_kwargs: Any) -> OutboundResult:
        self.sent.append(text)
        return OutboundResult(channel="signal", sent_ts=1000 + len(self.sent))

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        del emoji, target_ts

    async def send_typing(self, *, active: bool = True) -> None:
        del active

    async def send_read_receipt(self, target_ts: int) -> None:
        del target_ts

    async def send_poll(
        self, question: str, options: list[str], *, allow_multiple: bool = False
    ) -> OutboundResult:
        del question, options, allow_multiple
        return OutboundResult(channel="signal", sent_ts=2000)

    async def terminate_poll(self, poll_ts: int) -> None:
        del poll_ts

    async def remote_delete(self, target_ts: int) -> bool:
        del target_ts
        return True

    async def download_attachment(self, _att: Any) -> bytes:
        return b""


class _FakeDb(InMemoryBoardDb):
    """In-memory DB supporting board cards, chat turns, and gateway audit events."""

    def __init__(self) -> None:
        super().__init__()
        self.chat_turns: list[dict[str, Any]] = []
        self.gateway_events: list[dict[str, Any]] = []
        self._turn_seq = 0
        self._event_seq = 0

    async def ping(self) -> bool:
        return True

    async def insert_chat_turn(
        self,
        *,
        session_id: str,
        source_channel: str,
        role: str,
        content: str,
        attachments: list[dict[str, Any]] | None = None,
        embedding: list[float] | None = None,
        kind: str = "chat",
        ref_entity_id: str | None = None,
    ) -> int:
        del embedding
        self._turn_seq += 1
        self.chat_turns.append(
            {
                "id": self._turn_seq,
                "session_id": session_id,
                "source_channel": source_channel,
                "role": role,
                "content": content,
                "attachments": list(attachments or []),
                "kind": kind,
                "ref_entity_id": ref_entity_id,
                "created_at": datetime.now(timezone.utc),
            }
        )
        return self._turn_seq

    async def list_chat_turns(
        self,
        *,
        limit: int = 50,
        before_id: int | None = None,
        session_id: str | None = None,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = list(self.chat_turns)
        if before_id is not None:
            rows = [r for r in rows if int(r["id"]) < before_id]
        if session_id:
            rows = [r for r in rows if r["session_id"] == session_id]
        if query:
            q = query.lower()
            rows = [r for r in rows if q in str(r["content"]).lower()]
        return rows[-limit:]

    async def insert_gateway_event(self, **kwargs: Any) -> dict[str, Any]:
        self._event_seq += 1
        row = {
            "id": self._event_seq,
            "event_kind": str(kwargs.get("event_kind") or "event"),
            "summary": str(kwargs.get("summary") or ""),
            "source": str(kwargs.get("source") or "gateway"),
            "channel": str(kwargs.get("channel") or "messenger"),
            "payload": dict(kwargs.get("payload") or {}),
            "ttl_seconds": int(kwargs.get("ttl_seconds") or 86400),
        }
        self.gateway_events.append(row)
        return row


class _FakeApprovals:
    def __init__(self) -> None:
        self.items: dict[str, dict[str, Any]] = {}

    def add(
        self, ap_id: str, *, title: str = "Restart gateway", risk: str = "normal"
    ) -> dict[str, Any]:
        row = {
            "id": ap_id,
            "title": title,
            "summary": title,
            "risk": risk,
            "status": "pending",
            "callback_url": None,
        }
        self.items[ap_id] = row
        return row

    async def list_open_approvals(self) -> list[dict[str, Any]]:
        return [r for r in self.items.values() if r["status"] == "pending"]

    async def list_active_pending(self) -> list[dict[str, Any]]:
        return await self.list_open_approvals()

    async def get_approval(self, ap_id: str) -> dict[str, Any] | None:
        return self.items.get(ap_id)

    async def resolve_approval(
        self,
        ap_id: str,
        *,
        decision: str,
        resolved_by: str,
        note: str | None = None,
    ) -> dict[str, Any] | None:
        row = self.items.get(ap_id)
        if row is None or row["status"] != "pending":
            return None
        row["status"] = decision
        row["resolved_by"] = resolved_by
        row["note"] = note
        return dict(row)


class _FakeWorkflows:
    def __init__(self) -> None:
        self.triggered: list[tuple[str, str]] = []

    async def list_workflows(self) -> str:
        return "📋 **Workflows:** `morning-brief`, `evening-review`"

    async def trigger(self, name: str, params: str = "", attachments: Any = None) -> str:
        del attachments
        self.triggered.append((name, params))
        return f"🚀 **Triggered** `{name}` ({params or 'no args'})"

    async def active_runs(self) -> list[dict[str, Any]]:
        return [{"name": "verify-local", "status": "running", "dagRunId": "run1234567890"}]


class _FakeRouting:
    def __init__(self) -> None:
        self.system_ops: list[dict[str, Any]] = []
        self.closed_requests: list[str] = []

        class _Bridge:
            def __init__(self, outer: _FakeRouting) -> None:
                self._outer = outer

            async def close_request(self, req_id: str) -> None:
                self._outer.closed_requests.append(req_id)

        self.desktop_bridge = _Bridge(self)

    async def request_system_op(
        self,
        *,
        action: str,
        target: str | None = None,
        source: str = "signal:/system",
        **_kwargs: Any,
    ) -> tuple[int, dict[str, Any]]:
        self.system_ops.append({"action": action, "target": target, "source": source})
        if target == "forbidden.service":
            return 403, {"ok": False, "error": "Unit not allowlisted"}
        ap_id = f"AP-01960000-0000-7000-8000-{len(self.system_ops):012x}"
        return 202, {
            "ok": True,
            "approval_id": ap_id,
            "approval": {"id": ap_id, "risk": "high", "title": f"System {action} {target}"},
        }


class _FakeChat:
    def __init__(self) -> None:
        self._active = False
        self._busy = False
        self.handle_turn_calls: list[str] = []
        self.steers: list[str] = []
        self.follow_ups: list[str] = []
        self.aborts = 0
        self.closes = 0
        self.resets = 0

    @property
    def state(self) -> str:
        return "active" if self._active else "idle"

    @property
    def is_active(self) -> bool:
        return self._active

    @property
    def is_busy(self) -> bool:
        return self._busy

    @property
    def last_inbound_envelope_ts(self) -> int | None:
        return None

    def status(self) -> dict[str, Any]:
        return {
            "name": "principal-chat",
            "kind": "chat",
            "enabled": True,
            "state": self.state,
            "lifecycle": self.state,
            "active": self._active,
            "busy": self._busy,
            "turn_count": len(self.handle_turn_calls),
            "pid": 1111 if self._active else None,
            "session_id": "sess-chat-1" if self._active else None,
        }

    async def handle_turn(self, turn: Any) -> str:
        self.handle_turn_calls.append(str(turn.text))
        return f"LLM:{turn.text}"

    async def steer(self, text: str, attachments: Any = None, **_kw: Any) -> bool:
        del attachments
        if not (self._active and self._busy):
            return False
        self.steers.append(text)
        return True

    async def follow_up(self, text: str, attachments: Any = None, **_kw: Any) -> bool:
        del attachments
        if not (self._active and self._busy):
            return False
        self.follow_ups.append(text)
        return True

    async def abort(self) -> bool:
        self.aborts += 1
        was_busy = self._busy
        self._busy = False
        return was_busy

    async def close_session(self, reason: str = "manual") -> dict[str, Any]:
        del reason
        self.closes += 1
        was_active = self._active
        self._active = False
        self._busy = False
        return {"closed": was_active, "state": "idle"}

    async def reset_session(self) -> dict[str, Any]:
        self.resets += 1
        self._active = False
        self._busy = False
        return {"reset": True, "state": "idle"}


class _FakeSession:
    def __init__(self, name: str, *, enabled: bool = True, pid: int | None = 2222) -> None:
        self.name = name
        self._enabled = enabled
        self._pid = pid

    def status(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": "agent",
            "enabled": self._enabled,
            "start": "always",
            "state": "active" if self._enabled else "disabled",
            "busy": False,
            "pid": self._pid if self._enabled else None,
            "turn_count": 3,
        }


class _FakeSessionManager:
    def __init__(self, chat: _FakeChat) -> None:
        self._chat = chat
        self._items: dict[str, Any] = {
            "principal-chat": chat,
            "lifeos-ops": _FakeSession("lifeos-ops", enabled=True, pid=2222),
            "disabled-ops": _FakeSession("disabled-ops", enabled=False, pid=None),
        }
        self.sent: list[dict[str, Any]] = []

    def get(self, name: str) -> Any:
        return self._items.get(name)

    def status(self) -> list[dict[str, Any]]:
        return [s.status() for s in self._items.values()]

    async def send_session(
        self,
        name: str,
        *,
        message: str,
        mode: str = "prompt",
        wait_reply: bool = True,
        sender: str | None = None,
        **_kw: Any,
    ) -> dict[str, Any]:
        if name not in self._items:
            raise KeyError(name)
        self.sent.append(
            {
                "name": name,
                "message": message,
                "mode": mode,
                "wait_reply": wait_reply,
                "sender": sender,
            }
        )
        return {"turn_id": f"TR-{len(self.sent)}", "dispatched": mode, "status": "running"}


def _build_fixture(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        token_admin="tok-phase20",
        token_desktop_bridge="bridge-tok-phase20",
        ui_password="ui-password-phase20",
        ui=UiConfig(enabled=True, dist_dir=tmp_path / "web-dist"),
        board=BoardConfig(
            local_work_root=tmp_path / "local-work",
            cloud_work_root=tmp_path / "cloud-work",
        ),
        inbox_dir=tmp_path / "inbox",
        attachments_dir=tmp_path / "attachments",
    )
    db = _FakeDb()
    ch = _FakeChannel()
    approvals = _FakeApprovals()
    workflows = _FakeWorkflows()
    routing = _FakeRouting()
    presence = PrincipalPresenceState(cfg.presence, db=db)
    chat = _FakeChat()
    sessions = _FakeSessionManager(chat)
    bus = UiEventBus()
    board = BoardService(cfg, cast(Any, db), event_bus=bus)

    mesh_peers = [
        {"pid": 2222, "title": "lifeos-ops", "status": "idle"},
        {"pid": 4242, "title": "omp-dev", "status": "running"},
    ]
    pushed_mesh: list[dict[str, Any]] = []

    async def _fake_probe(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return list(mesh_peers)

    class _FakeMeshPusher:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        async def send_to_pid(self, to_pid: int, *, body: str, **_kwargs: Any) -> dict[str, Any]:
            pushed_mesh.append({"pid": to_pid, "body": body})
            return {"outcome": "delivered"}

    monkeypatch.setattr(slash_mod, "probe_mesh_peers", _fake_probe)
    monkeypatch.setattr(slash_mod, "OmpMeshPusher", _FakeMeshPusher)

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, ch),
        approvals=cast(Any, approvals),
        chat=cast(Any, chat),
        sessions=cast(Any, sessions),
        presence=presence,
        routing=cast(Any, routing),
        workflows=cast(Any, workflows),
        board=board,
        event_bus=bus,
        probe_external_overview=False,
    )
    client = TestClient(app)
    r_login = client.post(
        "/ui/login", json={"username": "mypai", "password": "ui-password-phase20"}
    )
    assert r_login.status_code == 200
    csrf = r_login.json()["csrf_token"]
    ui_hdrs = {
        "X-CSRF-Token": csrf,
        "Origin": "http://testserver",
        "Sec-Fetch-Site": "same-origin",
    }
    v1_hdrs = {"Authorization": "Bearer tok-phase20"}
    tty_hdrs = {"Authorization": "Bearer bridge-tok-phase20"}

    router = InboundRouter(
        cfg,
        cast(Any, db),
        cast(Any, ch),
        cast(Any, approvals),
        MediaPipeline(cfg, None),
        cast(Any, workflows),
        cast(Any, chat),
        sessions=cast(Any, sessions),
        presence=presence,
        routing=cast(Any, routing),
    )
    setattr(router, "_board", board)
    setattr(router, "_read_live_mesh_peers", _fake_probe)

    return {
        "cfg": cfg,
        "db": db,
        "ch": ch,
        "approvals": approvals,
        "workflows": workflows,
        "routing": routing,
        "presence": presence,
        "chat": chat,
        "sessions": sessions,
        "bus": bus,
        "board": board,
        "client": client,
        "ui_hdrs": ui_hdrs,
        "v1_hdrs": v1_hdrs,
        "tty_hdrs": tty_hdrs,
        "router": router,
        "pushed_mesh": pushed_mesh,
    }


def test_slash_command_registry_contract_and_security_hygiene() -> None:
    """Registry covers every canonical Phase 20 command and contains zero subprocess/shell calls."""
    names = {spec.name for spec in SLASH_COMMANDS}
    expected = {
        "/help",
        "/status",
        "/mode",
        "/new",
        "/close",
        "/abort",
        "/queue",
        "/approvals",
        "/ok",
        "/no",
        "/board",
        "/ps",
        "/steer",
        "/run",
        "/system",
    }
    assert expected.issubset(names)

    for alias, target in (
        ("/dnd", "/mode"),
        ("/stop", "/abort"),
        ("/approve", "/ok"),
        ("/deny", "/no"),
        ("/workflow", "/run"),
        ("/workflows", "/run"),
    ):
        matched = match_slash_command(f"{alias} arg")
        assert matched is not None and matched.name == target

    assert match_slash_command("/etc/hosts") is None
    assert match_slash_command("hello world") is None

    serialized = serialize_slash_commands()
    assert len(serialized) == len(SLASH_COMMANDS)
    for row in serialized:
        SlashCommandSpec.model_validate(row)

    # Security invariant: ZERO subprocess / shell=True in slash_commands.py
    src_text = Path(slash_mod.__file__).read_text(encoding="utf-8")
    assert "shell=True" not in src_text
    assert "subprocess" not in src_text
    # Legacy duplicate dispatch file deleted cleanly
    assert not (Path(slash_mod.__file__).parent / "inbound_commands.py").exists()


def test_commands_metadata_endpoints_auth_and_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /v1/chat/commands (Bearer) and GET /ui/chat/commands (cookie) return identical registry JSON."""
    fx = _build_fixture(tmp_path, monkeypatch)
    client: TestClient = fx["client"]

    # Fresh unauthenticated client
    anon = TestClient(client.app)
    assert anon.get("/v1/chat/commands").status_code == 401
    assert anon.get("/ui/chat/commands").status_code == 401
    assert anon.get("/ui/chat/commands", headers=fx["v1_hdrs"]).status_code == 401

    r_v1 = client.get("/v1/chat/commands", headers=fx["v1_hdrs"])
    r_tty = client.get("/v1/chat/commands", headers=fx["tty_hdrs"])
    r_ui = client.get("/ui/chat/commands")
    assert r_v1.status_code == 200
    assert r_tty.status_code == 200
    assert r_ui.status_code == 200
    assert r_v1.json() == r_ui.json() == r_tty.json()
    cmds = r_ui.json()["commands"]
    assert any(c["name"] == "/steer" for c in cmds)
    assert any(c["name"] == "/mode" and "/dnd" in c["aliases"] for c in cmds)


@pytest.mark.asyncio
async def test_all_slash_commands_parity_across_signal_ui_and_v1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every canonical slash command runs deterministically (0 LLM turns) on Signal, /ui/chat/turns & /v1/chat/turns."""
    fx = _build_fixture(tmp_path, monkeypatch)
    client: TestClient = fx["client"]
    ui_hdrs = fx["ui_hdrs"]
    tty_hdrs = fx["tty_hdrs"]
    router: InboundRouter = fx["router"]
    ch: _FakeChannel = fx["ch"]
    chat: _FakeChat = fx["chat"]
    db: _FakeDb = fx["db"]
    bus: UiEventBus = fx["bus"]

    seen_sse: list[UiEvent] = []
    bus.add_listener(seen_sse.append)

    def _post_ui(text: str) -> dict[str, Any]:
        r = client.post("/ui/chat/turns", json={"text": text}, headers=ui_hdrs)
        assert r.status_code == 200, r.text
        return r.json()

    def _post_v1(text: str) -> dict[str, Any]:
        r = client.post(
            "/v1/chat/turns",
            json={"text": text, "source_channel": "terminal"},
            headers=tty_hdrs,
        )
        assert r.status_code == 200, r.text
        return r.json()

    async def _send_signal(text: str, ts: int) -> str:
        ch.sent.clear()
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=ts,
                event_kind="message",
                text=text,
            )
        )
        return "\n".join(ch.sent)

    # 1. /help & /help mode (including WebUI default mode='steer' & 'follow_up')
    res_help_ui = _post_ui("/help")
    assert res_help_ui["ok"] is True
    assert res_help_ui["kind"] == "slash_command"
    assert res_help_ui["slash_command"]["command"] == "/help"
    assert res_help_ui["meta"]["kind"] == "slash_command"
    assert "/steer" in res_help_ui["reply"]

    for dispatch_mode in ("steer", "follow_up"):
        r_mode = client.post(
            "/ui/chat/turns",
            json={"text": "/status", "mode": dispatch_mode},
            headers=ui_hdrs,
        )
        assert r_mode.status_code == 200, r_mode.text
        mode_payload = r_mode.json()
        assert mode_payload["kind"] == "slash_command"
        assert mode_payload["slash_command"]["command"] == "/status"
        assert "`idle`" in mode_payload["reply"]
    assert chat.handle_turn_calls == []
    assert chat.steers == []
    assert chat.follow_ups == []

    res_help_v1 = _post_v1("/help mode")
    assert res_help_v1["ok"] is True
    assert "/dnd" in res_help_v1["reply"]
    sig_help = await _send_signal("/help", 101)
    assert "MyPAI Slash Commands" in sig_help

    # Verify SSE events + persisted history reload annotation
    assert any(
        ev.topic == "chat"
        and ev.data.get("type") == "chat_turn_done"
        and ev.data.get("kind") == "slash_command"
        for ev in seen_sse
    )
    r_hist = client.get("/ui/chat/turns")
    assert r_hist.status_code == 200
    slash_hist = [t for t in r_hist.json()["turns"] if t.get("kind") == "slash_command"]
    assert len(slash_hist) >= 2
    assert all(t["session_id"] == "gateway" for t in slash_hist)

    # 2. /status
    assert "`idle`" in _post_ui("/status")["reply"]
    assert "`idle`" in _post_v1("/status")["reply"]
    sig_status = await _send_signal("/status", 102)
    assert "`idle`" in sig_status and "`idle` (idle)" not in sig_status

    # 3. /mode & /dnd
    assert "desktop" in _post_ui("/mode desktop")["reply"]
    assert fx["presence"].routing_mode == "desktop"
    assert "mobile" in _post_v1("/mode mobile")["reply"]
    assert fx["presence"].routing_mode == "mobile"
    sig_dnd = await _send_signal("/dnd 30m", 103)
    assert "DND enabled" in sig_dnd
    assert fx["presence"].manual_dnd is True
    assert "DND disabled" in _post_ui("/dnd off")["reply"]
    assert fx["presence"].routing_mode == "auto"

    # 4. /ps (deduplicates pid:2222 already owned by session:lifeos-ops, keeps omp pid:4242)
    ps_reply = _post_ui("/ps")["reply"]
    assert "session:lifeos-ops" in ps_reply
    assert "pid:4242" in ps_reply
    assert "pid:2222" not in ps_reply
    assert "dagu:verify-local/" in ps_reply

    # 5. /approvals, /ok, /approve, /no, /deny
    ap1 = fx["approvals"].add("AP-01960000-0000-7000-8000-000000001111", title="Deploy alpha")
    ap2 = fx["approvals"].add("AP-01960000-0000-7000-8000-000000002222", title="Deploy beta")
    assert "Open Approvals" in _post_ui("/approvals")["reply"]
    ok_res = _post_ui("/ok 1111 ship it")
    assert ok_res["ok"] is True
    assert ap1["status"] == "approved"
    assert ap1["note"] == "ship it"
    no_res = _post_v1("/deny 2222 wait")
    assert no_res["ok"] is True
    assert ap2["status"] == "denied"

    # 6. /board add, list, promote, ok, ship, changes, merge, park, resume
    add_res = _post_ui("/board add Fix login spinner | Remove double flash --non-private")
    assert add_res["ok"] is True
    assert "Created" in add_res["reply"]
    short_id = add_res["reply"].split("`")[1]
    assert "Work Board" in _post_v1("/board list")["reply"]
    prom_res = _post_v1(f"/board promote {short_id}")
    assert prom_res["ok"] is True and "Promoted" in prom_res["reply"]
    park_res = _post_ui(f"/board park {short_id} blocked")
    assert park_res["ok"] is True and "Parked" in park_res["reply"]
    resume_res = await _send_signal(f"/board resume {short_id}", 104)
    assert "Resumed" in resume_res

    # 7. /steer (session:lifeos-ops, self when busy, pid:4242, reject agy:* & pulse)
    steer_ops = _post_ui("/steer session:lifeos-ops check PIM sync")
    assert steer_ops["ok"] is True
    assert fx["sessions"].sent[-1]["name"] == "lifeos-ops"
    assert fx["sessions"].sent[-1]["mode"] == "steer"

    chat._active = True
    chat._busy = True
    steer_self = _post_v1("/steer self focus on tests")
    assert steer_self["ok"] is True
    assert chat.steers[-1] == "focus on tests"

    steer_pid = await _send_signal("/steer pid:4242 run ruff next", 105)
    assert "Steered" in steer_pid
    assert fx["pushed_mesh"][-1]["pid"] == 4242

    bad_agy = _post_ui("/steer agy:abc123 hello")
    assert bad_agy["ok"] is False
    assert "not steerable" in bad_agy["reply"]

    # Audit events logged to principal_gateway_events
    steer_audits = [e for e in db.gateway_events if e["event_kind"] == "session_steer"]
    assert len(steer_audits) == 3

    # 8. /queue (busy -> follow_up), /abort & /stop, /close, /new
    q_busy = _post_ui("/queue summarize diff after")
    assert q_busy["ok"] is True and "Queued" in q_busy["reply"]
    assert chat.follow_ups[-1] == "summarize diff after"

    ab_res = _post_v1("/stop")
    assert ab_res["ok"] is True and "Aborted" in ab_res["reply"]
    assert chat.aborts == 1

    cl_res = _post_ui("/close")
    assert cl_res["ok"] is True and "Closed" in cl_res["reply"]
    new_res = _post_v1("/new")
    assert new_res["ok"] is True and "fresh" in new_res["reply"].lower()

    # 9. /run, /workflow, /workflows
    assert "morning-brief" in _post_ui("/run")["reply"]
    trig = _post_v1("/workflow morning-brief dry=1")
    assert trig["ok"] is True and "Triggered" in trig["reply"]
    assert fx["workflows"].triggered[-1] == ("morning-brief", "dry=1")

    # 10. /system upgrade & restart strictly HIGH-RISK approval-gated across ALL 3 surfaces
    sys_ui = _post_ui("/system upgrade mypai")
    assert sys_ui["ok"] is True and "HIGH-RISK" in sys_ui["reply"]
    sys_v1 = _post_v1("/system restart mypai-gateway.service")
    assert sys_v1["ok"] is True and "HIGH-RISK" in sys_v1["reply"]
    await _send_signal("/system upgrade local-inference", 106)
    assert [op["source"] for op in fx["routing"].system_ops] == [
        "ui:/system",
        "tty:/system",
        "signal:/system",
    ]
    assert len(chat.handle_turn_calls) == 0

    # 11. /queue while idle falls through to normal chat turn; unknown Unix path /etc/hosts passes to LLM
    chat._active = False
    chat._busy = False
    q_idle = _post_ui("/queue run this normally")
    assert q_idle["reply"] == "LLM:run this normally"
    unix_path = _post_v1("/etc/hosts")
    assert unix_path["reply"] == "LLM:/etc/hosts"
    assert chat.handle_turn_calls == ["run this normally", "/etc/hosts"]

    # Signal unknown command returns helpful error without waking LLM
    sig_unk = await _send_signal("/nonexistent", 107)
    assert "Unknown command" in sig_unk
    assert len(chat.handle_turn_calls) == 2

    await router.stop()


@pytest.mark.asyncio
async def test_v1_chat_turns_rejects_privileged_slash_commands_for_shared_agent_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P0-1 & P0-2: Shared agent token gets HTTP 403 on all Principal slash commands; callback.token & UI succeed."""
    fx = _build_fixture(tmp_path, monkeypatch)
    client: TestClient = fx["client"]
    agent_hdrs = fx["v1_hdrs"]
    tty_hdrs = fx["tty_hdrs"]
    ui_hdrs = fx["ui_hdrs"]
    board: BoardService = fx["board"]
    chat: _FakeChat = fx["chat"]
    chat._active = True
    chat._busy = True

    ap1 = fx["approvals"].add("AP-01960000-0000-7000-8000-00000000aaaa", title="Upgrade host")
    # Seed two private cards via verified UI surface
    r_add1 = client.post(
        "/ui/chat/turns",
        json={"text": "/board add Private card 1 | Sensitive local task"},
        headers=ui_hdrs,
    )
    assert r_add1.status_code == 200
    card1_short = r_add1.json()["reply"].split("`")[1]
    r_add2 = client.post(
        "/ui/chat/turns",
        json={"text": "/board add Private card 2 | Another local task"},
        headers=ui_hdrs,
    )
    assert r_add2.status_code == 200
    card2_short = r_add2.json()["reply"].split("`")[1]

    # 1. Read-only slash commands MUST still work cleanly with shared agent token
    for readonly_cmd in (
        "/help",
        "/help mode",
        "/status",
        "/ps",
        "/approvals",
        "/board",
        "/board list",
    ):
        r = client.post(
            "/v1/chat/turns",
            json={"text": readonly_cmd, "source_channel": "terminal"},
            headers=agent_hdrs,
        )
        assert r.status_code == 200, f"{readonly_cmd} failed: {r.status_code} {r.text}"
        assert r.json()["ok"] is True

    # 2. EVERY Principal-privileged command MUST fail closed with HTTP 403 for shared agent token
    privileged_cmds = [
        "/ok aaaa",
        "/approve aaaa",
        "/no aaaa",
        "/deny aaaa",
        "/system upgrade mypai",
        "/system restart mypai-gateway.service",
        "/steer session:lifeos-ops hijack",
        "/steer pid:4242 hijack",
        "/steer self hijack",
        "/run",
        "/run morning-brief",
        "/workflow morning-brief",
        "/workflows",
        "/mode desktop",
        "/mode mobile",
        "/dnd on",
        "/dnd 30m",
        "/new",
        "/close",
        "/abort",
        "/stop",
        "/queue inject follow-up",
        "/board add Agent forged card --non-private",
        f"/board promote {card1_short} non_private",
        f"/board promote {card1_short}",
        f"/board ok {card1_short}",
        f"/board ship {card1_short}",
        f"/board changes {card1_short} spoofed feedback",
        f"/board merge {card1_short} {card2_short}",
        f"/board park {card1_short} blocked",
        f"/board resume {card1_short}",
        "/board bogus-mutation",
    ]
    for cmd in privileged_cmds:
        r = client.post(
            "/v1/chat/turns",
            json={"text": cmd, "source_channel": "terminal"},
            headers=agent_hdrs,
        )
        assert r.status_code == 403, f"Expected 403 for {cmd!r}, got {r.status_code}: {r.text}"
        body = r.json()
        assert body["ok"] is False
        assert "Principal verification" in body["error"]

    # Verify ZERO side effects occurred from any rejected agent-token request
    assert ap1["status"] == "pending"
    assert fx["routing"].system_ops == []
    assert fx["sessions"].sent == []
    assert fx["pushed_mesh"] == []
    assert fx["workflows"].triggered == []
    assert fx["presence"].routing_mode == "auto"
    assert chat.aborts == 0
    assert chat.closes == 0
    assert chat.resets == 0
    assert chat.steers == []
    assert chat.follow_ups == []
    summary = await board.board_summary()
    cards_by_short = {c["short_id"]: c for c in summary["cards"]}
    assert len(cards_by_short) == 2
    assert cards_by_short[card1_short]["privacy_scope"] == "private_required"
    assert cards_by_short[card1_short]["status"] == "ideas"

    # 3. Host-only callback.token on POST /v1/chat/turns HAS principal_verified=True and executes cleanly
    r_ok_tty = client.post(
        "/v1/chat/turns",
        json={"text": "/ok aaaa verified-tty", "source_channel": "terminal"},
        headers=tty_hdrs,
    )
    assert r_ok_tty.status_code == 200, r_ok_tty.text
    assert ap1["status"] == "approved"

    r_prom_tty = client.post(
        "/v1/chat/turns",
        json={"text": f"/board promote {card1_short} non_private", "source_channel": "terminal"},
        headers=tty_hdrs,
    )
    assert r_prom_tty.status_code == 200, r_prom_tty.text
    assert r_prom_tty.json()["ok"] is True

    # 4. WebUI cookie+CSRF on POST /ui/chat/turns ALSO has principal_verified=True
    r_prom_ui = client.post(
        "/ui/chat/turns",
        json={"text": f"/board promote {card2_short} non_private"},
        headers=ui_hdrs,
    )
    assert r_prom_ui.status_code == 200, r_prom_ui.text
    assert r_prom_ui.json()["ok"] is True

    # 5. Direct SlashCommandEnv fails closed by default (principal_verified=False)
    default_env = slash_mod.SlashCommandEnv(
        config=fx["cfg"],
        db=fx["db"],
        approvals=fx["approvals"],
        board=board,
        sessions=fx["sessions"],
        surface="tty",
        source_channel="terminal",
    )
    assert default_env.principal_verified is False
    steer_denied = await slash_mod.dispatch_session_steer(
        default_env, target="session:lifeos-ops", message="should fail"
    )
    assert steer_denied.ok is False and steer_denied.status_code == 403

    await fx["router"].stop()
