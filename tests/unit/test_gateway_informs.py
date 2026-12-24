"""Unit tests for InformService, /v1/informs, typed actions, attachments, work_complete & flush."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.config import GatewayConfig, PresenceConfig, SilentHoursConfig
from mypai.gateway.ids import PREFIX_ATTACHMENT, PREFIX_INFORM, is_valid_entity_id
from mypai.gateway.informs import InformService
from mypai.gateway.media import MediaPipeline
from mypai.gateway.presence import PrincipalPresenceState
from tests.unit.gateway_stubs import StubChatController


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []
        self.reactions: list[tuple[str, int]] = []
        self.edited: list[tuple[int, str]] = []
        self._ts = 1700002000000

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(
        self,
        text: str,
        *,
        attachments: list[str] | None = None,
        quote_ts: int | None = None,
        quote_author: str | None = None,
        quote_message: str | None = None,
        idempotency_key: str | None = None,
        text_mode: str = "normal",
        edit_timestamp: int | None = None,
        link_preview: dict[str, Any] | None = None,
        voice_note: bool = False,
        view_once: bool = False,
        no_urgent: bool = False,
        attachment_dimensions: list[str] | None = None,
    ) -> OutboundResult:
        self._ts += 10
        entry = {
            "text": text,
            "attachments": list(attachments or []),
            "quote_ts": quote_ts,
            "idempotency_key": idempotency_key,
            "text_mode": text_mode,
            "edit_timestamp": edit_timestamp,
            "link_preview": link_preview,
            "voice_note": voice_note,
            "view_once": view_once,
            "no_urgent": no_urgent,
            "ts": self._ts,
        }
        if edit_timestamp is not None:
            self.edited.append((edit_timestamp, text))
        else:
            self.messages.append(entry)
        return OutboundResult(channel="messenger", sent_ts=self._ts)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        return None

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(
        self, question: str, options: list[str], *, allow_multiple: bool = False
    ) -> OutboundResult:
        self._ts += 10
        return OutboundResult(channel="messenger", sent_ts=self._ts)

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return b""


class _FakeDesktopBridge:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.notifications: list[dict[str, Any]] = []
        self.closed_nids: list[int] = []
        self.closed_requests: list[str] = []

    async def send_notification(self, **kwargs: Any) -> int | None:
        if self.fail:
            return None
        nid = 500 + len(self.notifications)
        self.notifications.append({"nid": nid, **kwargs})
        return nid

    async def close_notification(self, nid: int) -> bool:
        self.closed_nids.append(nid)
        return True

    async def close_request(self, request_id: str) -> bool:
        self.closed_requests.append(request_id)
        return True


class _InMemoryInformDb:
    """In-memory Postgres double for InformService + AttachmentStore + gateway state/refs."""

    def __init__(self) -> None:
        self.informs: dict[str, dict[str, Any]] = {}
        self.attachments: dict[str, dict[str, Any]] = {}
        self.refs: dict[tuple[str, str], dict[str, Any]] = {}
        self.state: dict[str, Any] = {}
        self.events: list[dict[str, Any]] = []
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.notified: list[tuple[str, str]] = []
        self.pool = self

    async def ping(self) -> bool:
        return True

    async def get_state(self, key: str, default: Any = None) -> Any:
        return self.state.get(key, default)

    async def set_state(self, key: str, value: Any) -> None:
        self.state[key] = value

    async def save_message_ref(
        self,
        *,
        channel: str,
        external_id: str,
        target_kind: str,
        target_id: str,
        is_primary: bool = True,
    ) -> None:
        self.refs[(channel, str(external_id))] = {
            "channel": channel,
            "external_id": str(external_id),
            "target_kind": target_kind,
            "target_id": target_id,
            "is_primary": is_primary,
        }

    async def lookup_message_ref(self, channel: str, external_id: str) -> dict[str, Any] | None:
        return self.refs.get((channel, str(external_id)))

    async def list_message_refs(
        self, target_kind: str, target_id: str, *, channel: str | None = None
    ) -> list[dict[str, Any]]:
        out = [
            r
            for r in self.refs.values()
            if r["target_kind"] == target_kind
            and r["target_id"] == target_id
            and (channel is None or r["channel"] == channel)
        ]
        return out

    async def delete_message_refs(
        self, target_kind: str, target_id: str, *, channel: str | None = None
    ) -> int:
        keys = [
            k
            for k, r in self.refs.items()
            if r["target_kind"] == target_kind
            and r["target_id"] == target_id
            and (channel is None or r["channel"] == channel)
        ]
        for k in keys:
            del self.refs[k]
        return len(keys)

    async def notify_request_resolved(self, kind: str, item_id: str) -> None:
        self.notified.append((kind, item_id))

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        self.events.append(kwargs)
        return len(self.events)

    async def create_ui_session(self, **kwargs: Any) -> None:
        self.ui_sessions[kwargs["session_hash"]] = dict(kwargs)

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        return self.ui_sessions.get(session_hash)

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)

    async def execute(self, sql: str, *args: Any) -> str:
        s = " ".join(sql.split())
        if s.startswith("DELETE FROM principal_informs WHERE id ="):
            self.informs.pop(args[0], None)
        elif s.startswith("UPDATE principal_informs SET routing_target ="):
            r = self.informs.get(args[0])
            if r:
                r["routing_target"] = args[1]
                r["delivery_status"] = args[2]
        elif s.startswith("UPDATE principal_attachments SET owner_kind"):
            r = self.attachments.get(args[0])
            if r:
                r["owner_kind"] = args[1]
                r["owner_id"] = args[2]
        return "OK"

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        s = " ".join(sql.split())
        if s.startswith("SELECT * FROM principal_informs WHERE idempotency_key"):
            for r in self.informs.values():
                if r.get("idempotency_key") == args[0]:
                    return dict(r)
            return None
        if s.startswith("SELECT * FROM principal_informs WHERE id ="):
            r = self.informs.get(args[0])
            return dict(r) if r else None
        if s.startswith("INSERT INTO principal_informs"):
            row = {
                "id": args[0],
                "idempotency_key": args[1],
                "source": args[2],
                "caller_type": args[3],
                "llm": args[4],
                "session_id": args[5],
                "session_title": args[6],
                "tier": args[7],
                "urgency": args[8],
                "title": args[9],
                "body": args[10],
                "fields": args[11],
                "ui_surface": args[12],
                "interaction_mode": args[13],
                "reaction_actions": dict(args[14]),
                "follow_up": args[15],
                "conversation_seed": args[16],
                "attachments": list(args[17]),
                "link_preview": args[18],
                "render_preview_card": args[19],
                "voice_note": args[20],
                "view_once": args[21],
                "no_urgent": args[22],
                "target_channel": args[23],
                "routing_target": args[24],
                "routing_reason": args[25],
                "delivery_status": args[26],
                "read_at": None,
                "read_channel": None,
                "reacted_emoji": None,
                "reacted_at": None,
                "reacted_channel": None,
                "unread_timeout_seconds": args[27],
                "unread_expires_at": "2026-12-17T20:00:00Z" if args[27] is not None else None,
                "on_unread_timeout": args[28],
                "unread_timeout_action": args[29],
                "unread_timeout_fired_at": None,
                "metadata": dict(args[30]),
                "created_at": datetime.now(timezone.utc),
            }
            self.informs[row["id"]] = row
            return dict(row)
        if s.startswith("UPDATE principal_informs SET read_at ="):
            r = self.informs.get(args[0])
            if not r:
                return None
            if r["read_at"] is None:
                r["read_at"] = datetime.now(timezone.utc)
                r["read_channel"] = args[1]
            return dict(r)
        if s.startswith("UPDATE principal_informs SET reacted_emoji ="):
            r = self.informs.get(args[0])
            if not r:
                return None
            r["reacted_emoji"] = args[1]
            r["reacted_at"] = datetime.now(timezone.utc)
            r["reacted_channel"] = args[2]
            if r["read_at"] is None:
                r["read_at"] = datetime.now(timezone.utc)
                r["read_channel"] = args[2]
            return dict(r)
        if s.startswith("INSERT INTO principal_attachments"):
            row = {
                "id": args[0],
                "owner_kind": args[1],
                "owner_id": args[2],
                "source_channel": args[3],
                "filename": args[4],
                "mime_type": args[5],
                "size_bytes": args[6],
                "sha256": args[7],
                "storage_path": args[8],
                "created_at": datetime.now(timezone.utc),
                "expires_at": None,
                "consumed_at": None,
            }
            self.attachments[row["id"]] = row
            return dict(row)
        if s.startswith("SELECT * FROM principal_attachments WHERE id ="):
            r = self.attachments.get(args[0])
            return dict(r) if r else None
        return None

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        s = " ".join(sql.split())
        if s.startswith("SELECT * FROM principal_attachments WHERE id = ANY"):
            ids = set(args[0])
            return [dict(r) for aid, r in self.attachments.items() if aid in ids]
        if s.startswith("DELETE FROM principal_attachments WHERE owner_kind"):
            removed = [
                dict(r)
                for r in list(self.attachments.values())
                if r["owner_kind"] == args[0] and r["owner_id"] == args[1]
            ]
            for r in removed:
                self.attachments.pop(r["id"], None)
            return removed
        if s.startswith("UPDATE principal_informs SET delivery_status = 'delivered'"):
            target_status, channel = args[0], args[1]
            out = []
            for r in self.informs.values():
                if r["delivery_status"] == target_status and r["read_at"] is None:
                    r["delivery_status"] = "delivered"
                    r["routing_target"] = channel
                    out.append(dict(r))
            return out
        if s.startswith("UPDATE principal_informs SET unread_timeout_fired_at = now()"):
            out = []
            for r in self.informs.values():
                if (
                    r["read_at"] is None
                    and r["unread_timeout_fired_at"] is None
                    and r["unread_expires_at"] is not None
                ):
                    r["unread_timeout_fired_at"] = datetime.now(timezone.utc)
                    out.append(dict(r))
            return out
        if s.startswith("SELECT * FROM principal_informs"):
            rows = list(self.informs.values())
            if "read_at IS NULL" in s:
                rows = [r for r in rows if r["read_at"] is None]
            return [dict(r) for r in reversed(rows)]
        return []


class _FakeSessions:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_session(self, name: str, **kwargs: Any) -> dict[str, Any]:
        self.sent.append({"name": name, **kwargs})
        return {"ok": True, "name": name}


class _FakeWorkflows:
    def __init__(self) -> None:
        self.triggered: list[tuple[str, str]] = []
        self.resolved_steps: list[tuple[str, str, str, str]] = []

    async def trigger(self, name: str, params: str = "", attachments: Any = None) -> str:
        self.triggered.append((name, params))
        return f"Started {name}"

    async def resolve_step(
        self,
        dag_name: str,
        dag_run_id: str,
        step_name: str,
        *,
        decision: str,
        note: str | None = None,
    ) -> bool:
        self.resolved_steps.append((dag_name, dag_run_id, step_name, decision))
        return True


class _FakeMesh:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_to_pid(self, pid: int, *, body: str, **_kw: Any) -> dict[str, Any]:
        self.sent.append((pid, body))
        return {"outcome": "delivered"}


@pytest.mark.asyncio
async def test_inform_work_complete_switch_four_actions_read_clearing_and_delete(
    tmp_path: Path,
) -> None:
    callbacks_hit: list[dict[str, Any]] = []

    def _cb_handler(req: httpx.Request) -> httpx.Response:
        callbacks_hit.append(json.loads(req.content.decode()))
        return httpx.Response(200, json={"ok": True})

    cfg = GatewayConfig(
        bearer_token="tok",
        attachments_dir=tmp_path / "attachments",
        inbox_dir=tmp_path / "inbox",
    )
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    db = _InMemoryInformDb()
    ch = _FakeChannel()
    desktop = _FakeDesktopBridge()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    pres.update_desktop_state(active=True, idle_ms=0, locked=False, dnd=False, connected=True)
    store = AttachmentStore(cfg, cast(Any, db))
    sessions = _FakeSessions()
    workflows = _FakeWorkflows()
    mesh = _FakeMesh()
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_cb_handler))

    svc = InformService(
        cfg,
        cast(Any, db),
        ch,
        store,
        pres,
        desktop_bridge=cast(Any, desktop),
        sessions=cast(Any, sessions),
        workflows=cast(Any, workflows),
        mesh_pusher=cast(Any, mesh),
        http_client=http_client,
    )

    try:
        # 1. work_complete switch OFF suppresses push but still persists inform
        assert await svc.is_work_complete_enabled() is True
        await svc.set_work_complete_enabled(False)
        assert db.state["work_complete_enabled"] is False

        sup = await svc.create_inform(
            body="Finished build",
            title="Build done",
            tier="work_complete",
            source="omp",
        )
        assert is_valid_entity_id(sup["inform_id"], prefix=PREFIX_INFORM)
        assert sup["delivery_status"] == "suppressed"
        assert sup["routing_target"] == "suppressed"
        assert sup["routing_reason"] == "work_complete_suppressed"
        assert len(desktop.notifications) == 0
        assert len(ch.messages) == 0

        # Switch back ON -> delivers to active desktop + passes attachment preview
        await svc.set_work_complete_enabled(True)
        img_file = cfg.inbox_dir / "shot.png"
        img_file.write_bytes(b"\x89PNG\r\n\x1a\nfake")
        res = await svc.create_inform(
            body="Tests green",
            title="CI passed",
            tier="work_complete",
            urgency="normal",
            source="omp",
            attachments=[str(img_file)],
            interaction_mode="reactions",
            reaction_actions={
                "👍": {"type": "ack"},
                "💬": {"type": "session", "session": "principal-chat", "prompt": "Explain diff"},
                "⚡": {"type": "workflow", "workflow": "deploy-prod", "params": {"env": "prod"}},
                "🔗": {
                    "type": "callback",
                    "callback_url": "http://127.0.0.1:9999/hook",
                    "payload": {"step": 1},
                },
            },
            idempotency_key="idem-inform-1",
        )
        assert res["delivery_status"] == "delivered"
        assert res["routing_target"] == "desktop"
        assert res["routing_reason"] == "desktop_present"
        assert len(res["attachment_ids"]) == 1
        assert is_valid_entity_id(res["attachment_ids"][0], prefix=PREFIX_ATTACHMENT)
        assert desktop.notifications[-1]["preview_attachment_id"] == res["attachment_ids"][0]
        assert desktop.notifications[-1]["attachment_ids"] == res["attachment_ids"]

        # Duplicate idempotency_key deduplicates cleanly
        dup = await svc.create_inform(body="Tests green", idempotency_key="idem-inform-1")
        assert dup["deduplicated"] is True
        assert dup["inform_id"] == res["inform_id"]

        # 2. Dispatch all 4 typed InformActions
        r_ack = await svc.react(res["inform_id"], emoji="👍🏻", channel="ui")
        assert r_ack is not None and r_ack["action"]["type"] == "ack"
        assert r_ack["action"]["dispatched"] is True
        # Cross-channel read clearing closed desktop notification!
        assert 500 in desktop.closed_nids
        assert res["inform_id"] in desktop.closed_requests

        r_sess = await svc.react(res["inform_id"], emoji="💬", channel="ui")
        assert r_sess is not None and r_sess["action"]["dispatched"] is True
        assert len(sessions.sent) == 1
        assert sessions.sent[0]["name"] == "principal-chat"
        assert "Explain diff" in sessions.sent[0]["message"]

        r_wf = await svc.react(res["inform_id"], emoji="⚡", channel="ui")
        assert r_wf is not None and r_wf["action"]["dispatched"] is True
        assert workflows.triggered == [("deploy-prod", "env=prod")]

        r_cb = await svc.react(res["inform_id"], emoji="🔗", channel="ui")
        assert r_cb is not None and r_cb["action"]["dispatched"] is True
        assert len(callbacks_hit) == 1
        assert callbacks_hit[0]["inform_id"] == res["inform_id"]

        # 3. Cross-channel mark_read on messenger-delivered inform triggers Signal edit sync
        m_inf = await svc.create_inform(
            body="Alert details",
            title="Disk high",
            tier="alert",
            target_channel="messenger",
            source="pulse",
        )
        assert m_inf["routing_target"] == "messenger"
        assert len(ch.messages) == 1
        read_res = await svc.mark_read(m_inf["inform_id"], read_channel="ui")
        assert read_res is not None and read_res["read_channel"] == "ui"
        assert len(ch.edited) == 1
        assert "✓ Read" in ch.edited[0][1]

        # 4. delete_inform removes row, message refs, and owned attachments
        att_id = res["attachment_ids"][0]
        assert await store.get(att_id) is not None
        deleted = await svc.delete_inform(res["inform_id"])
        assert deleted is True
        assert await svc.get_inform(res["inform_id"]) is None
        assert await store.get(att_id) is None
    finally:
        await svc.stop()
        await http_client.aclose()


@pytest.mark.asyncio
async def test_inform_silent_hours_quiet_queue_and_tts_voice_note(
    tmp_path: Path,
) -> None:
    def _tts_handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"ID3-fake-mp3-audio")

    cfg = GatewayConfig(
        bearer_token="tok",
        attachments_dir=tmp_path / "attachments",
        inbox_dir=tmp_path / "inbox",
        presence=PresenceConfig(
            messenger_silent_hours=SilentHoursConfig(
                enabled=True, timezone="UTC", start="00:00", end="23:59"
            )
        ),
    )
    db = _InMemoryInformDb()
    ch = _FakeChannel()
    desktop = _FakeDesktopBridge()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    store = AttachmentStore(cfg, cast(Any, db))
    tts_client = httpx.AsyncClient(transport=httpx.MockTransport(_tts_handler))
    media = MediaPipeline(cfg, None, http_client=tts_client)

    svc = InformService(
        cfg,
        cast(Any, db),
        ch,
        store,
        pres,
        desktop_bridge=cast(Any, desktop),
        media=media,
    )
    try:
        # Silent hours active & desktop offline -> quiet Attention Queue (no auto-flush!)
        for i in range(4):
            r = await svc.create_inform(
                body=f"Update {i}", title=f"Item {i}", urgency="normal", source="dagu"
            )
            assert r["routing_target"] == "attention_queue"
            assert r["delivery_status"] == "queued_messenger"
            assert r["routing_reason"] == "silent_hours_deferred"
        assert len(ch.messages) == 0
        assert not hasattr(svc, "deliver_queued")

        # Disable silent hours and verify TTS voice_text synthesizes & stores in AttachmentStore
        cfg.presence.messenger_silent_hours.enabled = False
        r_tts = await svc.create_inform(
            voice_text="Good morning principal",
            voice="af_heart",
            urgency="normal",
            source="lifeos",
        )
        assert r_tts["delivery_status"] == "delivered"
        assert r_tts["routing_target"] == "messenger"
        assert len(r_tts["attachment_ids"]) == 1
        rec = await store.get(r_tts["attachment_ids"][0])
        assert rec is not None and rec.mime_type == "audio/mpeg"
        assert len(ch.messages) == 1
        assert len(ch.messages[0]["attachments"]) == 1
    finally:
        await svc.stop()
        await media.close()
        await tts_client.aclose()


def test_http_informs_and_attachment_security_headers(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        bearer_token="agent-tok",
        ui_password="ui-pw",
        attachments_dir=tmp_path / "attachments",
        inbox_dir=tmp_path / "inbox",
    )
    cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
    db = _InMemoryInformDb()
    ch = _FakeChannel()
    desktop = _FakeDesktopBridge()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    store = AttachmentStore(cfg, cast(Any, db))
    informs = InformService(
        cfg,
        cast(Any, db),
        ch,
        store,
        pres,
        desktop_bridge=cast(Any, desktop),
    )

    class _EmptyApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

        async def list_approvals(self, *, status: str | None = None) -> list[dict[str, Any]]:
            return []

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=ch,
        approvals=cast(Any, _EmptyApprovals()),
        informs=informs,
        attachments=store,
        chat=StubChatController(),
        presence=pres,
        probe_external_overview=False,
        bridge_callback_token="bridge-tok",
    )
    client = TestClient(app)
    agent_hdr = {"Authorization": "Bearer agent-tok"}
    bridge_hdr = {"Authorization": "Bearer bridge-tok"}

    # Retired endpoints return 404
    assert (
        client.post("/v1/notifications", json={"text": "x"}, headers=agent_hdr).status_code == 404
    )
    assert client.get("/v1/deferred", headers=agent_hdr).status_code == 404
    assert client.get("/v1/conversations", headers=agent_hdr).status_code == 404
    assert (
        client.post(
            "/v1/conversations/start", json={"topic": "t", "message": "m"}, headers=agent_hdr
        ).status_code
        == 404
    )

    # Create inform with PNG + SVG attachments
    png = cfg.inbox_dir / "chart.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n1234")
    svg = cfg.inbox_dir / "diagram.svg"
    svg.write_text("<svg><script>alert(1)</script></svg>", encoding="utf-8")

    r_create = client.post(
        "/v1/informs",
        headers=agent_hdr,
        json={
            "title": "Report",
            "body": "Attached chart & svg",
            "attachments": [str(png), str(svg)],
            "interaction_mode": "confirm",
        },
    )
    assert r_create.status_code == 201
    created = r_create.json()
    inform_id = created["inform_id"]
    png_id, svg_id = created["attachment_ids"]

    # GET /v1/attachments/{id} accepts BOTH bearer token and bridge callback token
    assert client.get(f"/v1/attachments/{png_id}").status_code == 401
    r_att_agent = client.get(f"/v1/attachments/{png_id}", headers=agent_hdr)
    assert r_att_agent.status_code == 200
    assert r_att_agent.content.startswith(b"\x89PNG")
    r_att_bridge = client.get(f"/v1/attachments/{png_id}", headers=bridge_hdr)
    assert r_att_bridge.status_code == 200

    # POST /v1/informs/{id}/read & /react accept bridge callback token as well
    r_read_bridge = client.post(
        f"/v1/informs/{inform_id}/read",
        headers=bridge_hdr,
        json={"read_channel": "desktop"},
    )
    assert r_read_bridge.status_code == 200
    assert r_read_bridge.json()["inform"]["read_channel"] == "desktop"

    r_react_bridge = client.post(
        f"/v1/informs/{inform_id}/react",
        headers=bridge_hdr,
        json={"emoji": "👍", "channel": "desktop"},
    )
    assert r_react_bridge.status_code == 200
    assert r_react_bridge.json()["matched"] is True

    # GET /ui/attachments/{id} requires UI cookie auth & enforces nosniff + CSP: sandbox + SVG as attachment
    assert client.get(f"/ui/attachments/{png_id}").status_code == 401
    r_login = client.post("/ui/login", json={"username": "mypai", "password": "ui-pw"})
    assert r_login.status_code == 200
    csrf = r_login.json()["csrf_token"]

    r_ui_png = client.get(f"/ui/attachments/{png_id}")
    assert r_ui_png.status_code == 200
    assert r_ui_png.headers["x-content-type-options"] == "nosniff"
    assert r_ui_png.headers["content-security-policy"] == "sandbox"
    assert r_ui_png.headers["content-disposition"].startswith("inline;")

    r_ui_svg = client.get(f"/ui/attachments/{svg_id}")
    assert r_ui_svg.status_code == 200
    assert r_ui_svg.headers["x-content-type-options"] == "nosniff"
    assert r_ui_svg.headers["content-security-policy"] == "sandbox"
    assert r_ui_svg.headers["content-disposition"].startswith("attachment;")

    # UI actions: toggle_work_complete, mark_inform_read, react_inform; purged digest routes 404
    ui_hdrs = {
        "X-CSRF-Token": csrf,
        "Origin": "http://testserver",
        "Sec-Fetch-Site": "same-origin",
    }
    assert client.post("/ui/digest/deliver", headers=ui_hdrs).status_code == 404
    r_tog = client.post(
        "/ui/actions",
        headers=ui_hdrs,
        json={"action": "toggle_work_complete", "enabled": False},
    )
    assert r_tog.status_code == 200
    assert r_tog.json()["work_complete_enabled"] is False


@pytest.mark.asyncio
async def test_inform_m3_rich_previews_native_flags_read_modes_and_quote_subquest(
    tmp_path: Path,
) -> None:
    cfg = GatewayConfig(
        bearer_token="tok",
        attachments_dir=tmp_path / "attachments",
        inbox_dir=tmp_path / "inbox",
    )
    db = _InMemoryInformDb()
    ch = _FakeChannel()
    desktop = _FakeDesktopBridge()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    store = AttachmentStore(cfg, cast(Any, db))

    class _ReplyingSessions(_FakeSessions):
        async def send_session(self, name: str, **kwargs: Any) -> dict[str, Any]:
            self.sent.append({"name": name, **kwargs})
            return {"ok": True, "name": name, "text": "Here is the diff explanation."}

    sessions = _ReplyingSessions()
    svc = InformService(
        cfg,
        cast(Any, db),
        ch,
        store,
        pres,
        desktop_bridge=cast(Any, desktop),
        sessions=cast(Any, sessions),
    )
    try:
        # 1. link_preview without thumbnail auto-generates Pillow PNG + render_preview_card + native flags
        rich = await svc.create_inform(
            title="Release Notes",
            body="Check out the new dashboard.",
            fields=[("Env", "prod"), ("Version", "8.3")],
            tier="info",
            urgency="normal",
            target_channel="messenger",
            link_preview={
                "url": "https://example.org/release",
                "title": "MyPAI v8.3",
                "description": "Pure JSON-RPC Signal transport",
            },
            render_preview_card=True,
            voice_note=False,
            view_once=True,
            no_urgent=True,
            interaction_mode="reactions",
            reaction_actions={
                "💬": {
                    "type": "session",
                    "session": "principal-chat",
                    "prompt": "Summarize changes",
                    "quote_original": True,
                }
            },
            source="dagu",
        )
        assert rich["delivery_status"] == "delivered"
        assert len(ch.messages) == 1
        sent = ch.messages[0]
        assert sent["view_once"] is True
        assert sent["no_urgent"] is True
        assert sent["voice_note"] is False
        assert sent["link_preview"] is not None
        assert sent["link_preview"]["url"] == "https://example.org/release"
        assert sent["link_preview"]["title"] == "MyPAI v8.3"
        assert Path(sent["link_preview"]["image"]).is_file()
        assert Path(sent["link_preview"]["image"]).read_bytes().startswith(b"\x89PNG")
        # render_preview_card attached a rendered summary PNG card
        assert len(sent["attachments"]) == 1
        assert Path(sent["attachments"][0]).read_bytes().startswith(b"\x89PNG")
        orig_ts = sent["ts"]

        # 2. Signal reaction -> session action with quote_original=True replies on Signal quoting orig_ts
        r_sess = await svc.react(
            rich["inform_id"], emoji="💬", channel="messenger", original_ts=orig_ts
        )
        assert r_sess is not None
        assert r_sess["action"]["dispatched"] is True
        assert r_sess["action"]["quote_ts"] == orig_ts
        assert r_sess["action"]["reply_sent"] is True
        assert len(ch.messages) == 2
        assert ch.messages[1]["quote_ts"] == orig_ts
        assert "diff explanation" in ch.messages[1]["text"]

        # 3. inform_read_action='react' sends ✅ reaction on Desktop/UI mark_read
        cfg.signal.inform_read_action = "react"
        inf_react = await svc.create_inform(
            body="React read mode", urgency="normal", target_channel="messenger", source="omp"
        )
        react_ts = ch.messages[-1]["ts"]
        await svc.mark_read(inf_react["inform_id"], read_channel="desktop")
        assert ("✅", react_ts) in ch.reactions

        # 4. inform_read_action='none' skips Signal sync completely
        cfg.signal.inform_read_action = "none"
        inf_none = await svc.create_inform(
            body="No read sync", urgency="normal", target_channel="messenger", source="omp"
        )
        edits_before = len(ch.edited)
        reacts_before = len(ch.reactions)
        await svc.mark_read(inf_none["inform_id"], read_channel="ui")
        assert len(ch.edited) == edits_before
        assert len(ch.reactions) == reacts_before
    finally:
        await svc.stop()


@pytest.mark.asyncio
async def test_workflow_failure_quietness_and_cooldown_deduplication(tmp_path: Path) -> None:
    """General Dagu failures default to normal urgency (urgent_dags stay urgent) and honor cooldown."""
    cfg = GatewayConfig(attachments_dir=tmp_path / "att", inbox_dir=tmp_path / "inbox")
    cfg.notifications.workflows.default_failure_urgency = "normal"
    cfg.notifications.workflows.urgent_dags = ["lifeos-security-hygiene"]
    cfg.notifications.workflows.failure_cooldown_seconds = 3600

    ch = _FakeChannel()
    pres = PrincipalPresenceState(cfg.presence)
    pres.update_desktop_state(active=False, locked=True)
    svc = InformService(cfg, None, cast(Any, ch), AttachmentStore(cfg, None), pres)
    try:
        # 1. Routine DAG failure (even with tier="alert") downgrades urgency to default_failure_urgency="normal"
        r1 = await svc.create_inform(
            title="DAG daily-digest failed",
            body="Step fetch returned rc=1",
            tier="alert",
            source="workflow:daily-digest",
            caller_type="workflow",
            idempotency_key="workflow:daily-digest:run-1:failure",
        )
        assert r1["urgency"] == "normal"
        assert r1["delivery_status"] == "delivered"
        assert len(ch.messages) == 1

        # 2. Identical failure on a later run within cooldown is suppressed cleanly
        r2 = await svc.create_inform(
            title="DAG daily-digest failed",
            body="Step fetch returned rc=1",
            tier="alert",
            source="workflow:daily-digest",
            caller_type="workflow",
            idempotency_key="workflow:daily-digest:run-2:failure",
        )
        assert r2["delivery_status"] == "suppressed"
        assert r2["routing_reason"] == "workflow_cooldown_suppressed"
        assert len(ch.messages) == 1

        # 3. Different error body for same DAG bypasses identical-error cooldown
        r3 = await svc.create_inform(
            title="DAG daily-digest failed",
            body="Step render returned rc=2",
            tier="alert",
            source="workflow:daily-digest",
            caller_type="workflow",
            idempotency_key="workflow:daily-digest:run-3:failure",
        )
        assert r3["delivery_status"] == "delivered"
        assert len(ch.messages) == 2

        # 4. Urgent DAG (lifeos-security-hygiene) remains urgency="urgent"
        r4 = await svc.create_inform(
            title="DAG lifeos-security-hygiene failed",
            body="Audit check failed",
            tier="alert",
            source="workflow:lifeos-security-hygiene",
            caller_type="workflow",
            idempotency_key="workflow:lifeos-security-hygiene:run-1:failure",
        )
        assert r4["urgency"] == "urgent"
        assert r4["delivery_status"] == "delivered"
    finally:
        await svc.stop()
