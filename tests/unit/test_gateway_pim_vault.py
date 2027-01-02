"""Hermetic unit tests for Milestone 23 Gateway sole PIM vault, /v1/pim/*, /ui/preferences & MCP pim_*."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.config import GatewayConfig, PimConfig, load_gateway_file
from mypai.gateway.pim import PimPolicyError, PimService
from mypai.gateway.pim_backend import (
    CalDavBackend,
    CalDavSettings,
    CardDavBackend,
    CardDavSettings,
    ImapBackend,
    ImapSettings,
    build_icalendar_event,
    build_vcard_contact,
    parse_icalendar_events,
    parse_vcard_contacts,
)
from mypai.gateway.presence import PrincipalPresenceState
from mypai.mcp.unified import UnifiedGatewayClient, build_server
from tests.unit.gateway_stubs import StubChatController

REPO_ROOT = Path(__file__).resolve().parents[2]


class _FakeImapConn:
    """In-memory fake IMAP4_SSL connection for hermetic ImapBackend tests."""

    def __init__(self, *, supports_move: bool = True) -> None:
        self.capabilities = ("IMAP4REV1", "MOVE") if supports_move else ("IMAP4REV1",)
        self.logged_in = False
        self.logged_out = False
        self.selected_folder = ""
        self.selected_readonly = False
        self.appended: list[tuple[str, str, bytes]] = []
        self.moves: list[tuple[str, str]] = []
        self.copies: list[tuple[str, str]] = []
        self.store_calls: list[tuple[str, str, str]] = []
        self.messages: dict[str, dict[str, Any]] = {
            "101": {
                "flags": [],
                "headers": (
                    b"From: Alice Example <alice@example.org>\r\n"
                    b"To: me@example.org\r\n"
                    b"Subject: Quarterly Tax Review\r\n"
                    b"Date: Sat, 02 Jan 2027 08:30:00 +0000\r\n"
                    b"Message-ID: <msg-101@example.org>\r\n\r\n"
                ),
                "raw": (
                    b"From: Alice Example <alice@example.org>\r\n"
                    b"To: me@example.org\r\n"
                    b"Subject: Quarterly Tax Review\r\n"
                    b"Date: Sat, 02 Jan 2027 08:30:00 +0000\r\n"
                    b"Message-ID: <msg-101@example.org>\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
                    b"Please review the attached figures.\r\n"
                ),
            },
            "102": {
                "flags": ["Seen"],
                "headers": (
                    b"From: Bob <bob@example.org>\r\n"
                    b"To: me@example.org\r\n"
                    b"Subject: Lunch Plan\r\n"
                    b"Date: Sat, 02 Jan 2027 09:00:00 +0000\r\n"
                    b"Message-ID: <msg-102@example.org>\r\n\r\n"
                ),
                "raw": (
                    b"From: Bob <bob@example.org>\r\n"
                    b"To: me@example.org\r\n"
                    b"Subject: Lunch Plan\r\n"
                    b"Content-Type: text/plain; charset=utf-8\r\n\r\n"
                    b"See you at noon.\r\n"
                ),
            },
        }

    def login(self, user: str, password: str) -> tuple[str, list[bytes]]:
        if password != "imap-secret":
            return "NO", [b"invalid"]
        self.logged_in = True
        return "OK", [b"logged in"]

    def logout(self) -> tuple[str, list[bytes]]:
        self.logged_out = True
        return "BYE", [b"bye"]

    def select(self, folder: str = "INBOX", readonly: bool = False) -> tuple[str, list[bytes]]:
        self.selected_folder = folder
        self.selected_readonly = readonly
        return "OK", [b"2"]

    def append(
        self, mailbox: str, flags: str, _date_time: Any, message: bytes
    ) -> tuple[str, list[bytes]]:
        self.appended.append((mailbox, flags, message))
        return "OK", [b"[APPENDUID 1 777] APPEND completed"]

    def uid(self, command: str, *args: Any) -> tuple[str, list[Any]]:
        cmd = command.lower()
        if cmd == "search":
            criteria = [str(a) for a in args[1:]]
            if "UNSEEN" in criteria:
                uids = [u for u, m in self.messages.items() if "Seen" not in m["flags"]]
            elif "TEXT" in criteria:
                needle = criteria[-1].strip('"').lower()
                uids = [
                    u
                    for u, m in self.messages.items()
                    if needle in m["raw"].decode("utf-8", errors="ignore").lower()
                ]
            else:
                uids = list(self.messages.keys())
            return "OK", [" ".join(uids).encode("ascii")]

        if cmd == "fetch":
            uid_set = str(args[0]).split(",")
            spec = str(args[1])
            out: list[Any] = []
            for uid in uid_set:
                msg = self.messages.get(uid)
                if not msg:
                    continue
                flags_str = " ".join(f"\\{f}" for f in msg["flags"])
                meta = f"1 (UID {uid} FLAGS ({flags_str}) BODY[] {{10}})".encode("ascii")
                if "HEADER.FIELDS" in spec:
                    out.append((meta, msg["headers"]))
                elif "BODY.PEEK[]" in spec:
                    out.append((meta, msg["raw"]))
                else:
                    out.append(meta)
            return "OK", out

        if cmd == "move":
            uid, dest = str(args[0]), str(args[1])
            self.moves.append((uid, dest))
            return "OK", [b"moved"]

        if cmd == "copy":
            uid, dest = str(args[0]), str(args[1])
            self.copies.append((uid, dest))
            return "OK", [b"copied"]

        if cmd == "store":
            uid, op, flag_expr = str(args[0]), str(args[1]), str(args[2])
            self.store_calls.append((uid, op, flag_expr))
            msg = self.messages.get(uid)
            if msg is not None:
                tokens = [t.lstrip("\\") for t in flag_expr.strip("()").split() if t.strip()]
                if op.startswith("+"):
                    for tok in tokens:
                        if tok not in msg["flags"]:
                            msg["flags"].append(tok)
                elif op.startswith("-"):
                    msg["flags"] = [f for f in msg["flags"] if f not in tokens]
            return "OK", [b"stored"]

        return "BAD", [b"unknown"]


def _caldav_transport(
    *,
    fail_report: bool = False,
    seen_puts: list[httpx.Request] | None = None,
) -> httpx.MockTransport:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.method == "REPORT":
            if fail_report:
                return httpx.Response(500, text="upstream caldav error with caldav-secret")
            xml_body = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:c="urn:ietf:params:xml:ns:caldav">
  <d:response>
    <d:href>/cal/ev-1.ics</d:href>
    <d:propstat>
      <d:prop>
        <d:getetag>"etag-ev-1"</d:getetag>
        <c:calendar-data>BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:ev-1
DTSTART:20270102T100000Z
DTEND:20270102T110000Z
SUMMARY:Architecture Sync
LOCATION:Room 4B
DESCRIPTION:Private notes
BEGIN:VALARM
TRIGGER:-PT15M
SUMMARY:Ignored Alarm Summary
END:VALARM
END:VEVENT
END:VCALENDAR</c:calendar-data>
      </d:prop>
    </d:propstat>
  </d:response>
</d:multistatus>"""
            return httpx.Response(207, text=xml_body)
        if req.method == "PUT":
            if seen_puts is not None:
                seen_puts.append(req)
            return httpx.Response(201, headers={"ETag": '"etag-ev-new"'})
        return httpx.Response(405)

    return httpx.MockTransport(_handler)


def _carddav_transport(seen_puts: list[httpx.Request] | None = None) -> httpx.MockTransport:
    def _handler(req: httpx.Request) -> httpx.Response:
        if req.method == "REPORT":
            xml_body = """<?xml version="1.0" encoding="utf-8"?>
<d:multistatus xmlns:d="DAV:" xmlns:card="urn:ietf:params:xml:ns:carddav">
  <d:response>
    <d:href>/contacts/c-1.vcf</d:href>
    <d:propstat>
      <d:prop>
        <d:getetag>"etag-c-1"</d:getetag>
        <card:address-data>BEGIN:VCARD
VERSION:3.0
UID:c-1
FN:Alice Example
EMAIL;TYPE=INTERNET:alice@example.org
TEL;TYPE=CELL:+43123456
ORG:Acme Corp
END:VCARD</card:address-data>
      </d:prop>
    </d:propstat>
  </d:response>
</d:multistatus>"""
            return httpx.Response(207, text=xml_body)
        if req.method == "PUT":
            if seen_puts is not None:
                seen_puts.append(req)
            return httpx.Response(201, headers={"ETag": '"etag-c-new"'})
        return httpx.Response(405)

    return httpx.MockTransport(_handler)


class _RecordingDb:
    def __init__(self) -> None:
        self.audits: list[dict[str, Any]] = []
        self.cache_states: dict[str, dict[str, Any]] = {}
        self.kv: dict[str, Any] = {}

    async def ping(self) -> bool:
        return True

    async def get_state(self, key: str, default: Any = None) -> Any:
        return self.kv.get(key, default)

    async def set_state(self, key: str, value: Any) -> None:
        self.kv[key] = value

    async def record_pim_audit(self, **kwargs: Any) -> None:
        self.audits.append(kwargs)

    async def upsert_pim_cache_state(self, **kwargs: Any) -> None:
        self.cache_states[str(kwargs["cache_key"])] = kwargs


def test_canonical_gateway_yml_pim_and_workboard_roots(tmp_path: Path) -> None:
    file_cfg = load_gateway_file(REPO_ROOT / "config" / "gateway.yml")
    assert file_cfg.pim.root_dir == Path.home() / "agent-private" / "pim"
    assert (
        file_cfg.pim.snapshot_path
        == Path.home() / "agent-private" / "pim" / "state" / "latest.json"
    )
    assert file_cfg.board.local_work_root == Path.home() / "agent-private" / "workboard"

    derived = PimConfig(root_dir=tmp_path / "pim")
    assert derived.snapshot_path == tmp_path / "pim" / "state" / "latest.json"
    explicit = PimConfig(root_dir=tmp_path / "pim", snapshot_path=tmp_path / "custom.json")
    assert explicit.snapshot_path == tmp_path / "custom.json"


def test_ical_and_vcard_roundtrip() -> None:
    ics = build_icalendar_event(
        uid="ev-roundtrip",
        title="Team Sync, Q1",
        start="2027-01-05T10:00:00Z",
        end="2027-01-05T11:30:00Z",
        location="Vienna; HQ",
        description="Agenda:\nItem 1",
    )
    events = parse_icalendar_events(ics, calendar_name="work")
    assert len(events) == 1
    assert events[0]["uid"] == "ev-roundtrip"
    assert events[0]["title"] == "Team Sync, Q1"
    assert events[0]["location"] == "Vienna; HQ"
    assert events[0]["description"] == "Agenda:\nItem 1"

    vcf = build_vcard_contact(
        uid="c-roundtrip",
        name="Dr. Jane Doe",
        emails=["jane@example.org", "j.doe@work.example"],
        phone_numbers=["+43111222"],
        org="Research Lab",
        note="VIP contact",
    )
    contacts = parse_vcard_contacts(vcf)
    assert len(contacts) == 1
    assert contacts[0]["uid"] == "c-roundtrip"
    assert contacts[0]["name"] == "Dr. Jane Doe"
    assert contacts[0]["emails"] == ["jane@example.org", "j.doe@work.example"]
    assert contacts[0]["phone_numbers"] == ["+43111222"]
    assert contacts[0]["org"] == "Research Lab"


@pytest.mark.asyncio
async def test_imap_caldav_carddav_backends_and_security_invariants() -> None:
    fake_conn = _FakeImapConn(supports_move=True)
    imap = ImapBackend(
        ImapSettings(host="imap.example.org", username="me@example.org", password="imap-secret"),
        imap_factory=lambda _s: fake_conn,
    )

    listed = await imap.list_messages(limit=10)
    assert listed["unread_count"] == 1
    assert len(listed["envelopes"]) == 2
    assert fake_conn.selected_readonly is True

    # Read must be readonly and never flip \Seen
    msg = await imap.read_message("101")
    assert fake_conn.selected_readonly is True
    assert msg["unread"] is True
    assert "attached figures" in msg["text_body"]

    # Draft creation appends with (\Draft \Seen) and never sends
    draft = await imap.create_draft(
        to="alice@example.org",
        subject="Re: Quarterly Tax Review",
        body="Looks good.",
        reply_to_message_id="<msg-101@example.org>",
    )
    assert draft["draft"] is True
    assert draft["sent"] is False
    assert draft["uid"] == "777"
    assert fake_conn.appended[0][0] == "Drafts"

    # Move uses UID MOVE when supported
    moved = await imap.move_message("101", dest_folder="Archive")
    assert moved["method"] == "uid_move"
    assert fake_conn.moves == [("101", "Archive")]

    # Flag allows reversible flags and rejects Deleted
    flagged = await imap.flag_message("101", add_flags=["Flagged", "Seen"])
    assert "Flagged" in flagged["flags"]
    assert "Seen" in flagged["flags"]
    with pytest.raises(PimPolicyError):
        await imap.flag_message("101", add_flags=["Deleted"])

    # Fallback move without MOVE capability uses copy + mark (never expunge)
    fake_no_move = _FakeImapConn(supports_move=False)
    imap_fallback = ImapBackend(
        ImapSettings(host="imap.example.org", username="me@example.org", password="imap-secret"),
        imap_factory=lambda _s: fake_no_move,
    )
    moved_fb = await imap_fallback.move_message("101", dest_folder="Archive")
    assert moved_fb["method"] == "uid_copy_mark"
    assert fake_no_move.copies == [("101", "Archive")]

    # CalDAV & CardDAV read + upsert
    cal_puts: list[httpx.Request] = []
    caldav = CalDavBackend(
        CalDavSettings(url="https://dav.example.org/cal", bearer_token="tok-cal"),
        transport=_caldav_transport(seen_puts=cal_puts),
    )
    cal_list = await caldav.list_events(days=7)
    assert len(cal_list["events"]) == 1
    assert cal_list["events"][0]["title"] == "Architecture Sync"
    cal_up = await caldav.upsert_event(
        uid="ev-custom",
        title="Dentist",
        start="2027-01-04T09:00:00Z",
        etag="etag-ev-1",
    )
    assert cal_up["ok"] is True
    assert cal_up["etag"] == "etag-ev-new"
    assert cal_puts[0].headers.get("if-match") == '"etag-ev-1"'

    card_puts: list[httpx.Request] = []
    carddav = CardDavBackend(
        CardDavSettings(url="https://dav.example.org/card", username="u", password="p"),
        transport=_carddav_transport(seen_puts=card_puts),
    )
    c_list = await carddav.list_contacts(query="alice")
    assert c_list["count"] == 1
    assert c_list["contacts"][0]["name"] == "Alice Example"
    c_up = await carddav.upsert_contact(uid="c-custom", name="Bob New", emails=["bob@example.org"])
    assert c_up["ok"] is True
    assert c_up["etag"] == "etag-c-new"


@pytest.mark.asyncio
async def test_pim_service_sync_audit_cache_and_partial_degradation(tmp_path: Path) -> None:
    db = _RecordingDb()
    published: list[tuple[str, dict[str, Any]]] = []

    class _FakeBus:
        def publish(self, topic: str, data: dict[str, Any]) -> None:
            published.append((topic, data))

    fake_conn = _FakeImapConn()
    pim = PimService(
        PimConfig(root_dir=tmp_path / "pim"),
        db=db,
        event_bus=_FakeBus(),
        tz=timezone.utc,
        env={"PIM_CALDAV_PASSWORD": "caldav-secret"},
        imap_backend=ImapBackend(
            ImapSettings(
                host="imap.example.org", username="me@example.org", password="imap-secret"
            ),
            imap_factory=lambda _s: fake_conn,
        ),
        caldav_backend=CalDavBackend(
            CalDavSettings(
                url="https://dav.example.org/cal", username="u", password="caldav-secret"
            ),
            transport=_caldav_transport(fail_report=False),
        ),
        carddav_backend=CardDavBackend(
            CardDavSettings(url="https://dav.example.org/card", username="u", password="p"),
            transport=_carddav_transport(),
        ),
    )

    now = datetime(2027, 1, 2, 10, 15, tzinfo=timezone.utc)
    res = await pim.sync(now=now, caller_token_id="token:admin", caller_role="admin")
    assert res["ok"] is True
    assert res["degraded"] is False
    assert pim.snapshot_path.is_file()
    assert res["summary"]["configured"] is True
    assert res["summary"]["in_meeting"] is True
    assert res["summary"]["unread_count"] == 1
    assert res["summary"]["contacts_count"] == 1
    assert set(db.cache_states.keys()) == {
        "calendar:default",
        "mail:default:INBOX",
        "contacts:default",
        "snapshot:latest",
    }
    assert db.audits[-1]["action"] == "snapshot_refresh"
    assert db.audits[-1]["status"] == "ok"
    assert published and published[-1][0] == "pim"

    # Partial failure scrubs secret and keeps snapshot valid
    pim_degraded = PimService(
        PimConfig(root_dir=tmp_path / "pim2"),
        db=db,
        tz=timezone.utc,
        env={"PIM_CALDAV_PASSWORD": "caldav-secret"},
        imap_backend=ImapBackend(
            ImapSettings(
                host="imap.example.org", username="me@example.org", password="imap-secret"
            ),
            imap_factory=lambda _s: fake_conn,
        ),
        caldav_backend=CalDavBackend(
            CalDavSettings(
                url="https://dav.example.org/cal", username="u", password="caldav-secret"
            ),
            transport=_caldav_transport(fail_report=True),
        ),
    )
    res_deg = await pim_degraded.sync(now=now, caller_token_id="token:admin", caller_role="admin")
    assert res_deg["degraded"] is True
    assert "calendar" in res_deg["errors"]
    assert "caldav-secret" not in json.dumps(res_deg)
    assert res_deg["summary"]["error_sources"] == ["calendar"]


def test_pim_http_routes_and_role_isolation(tmp_path: Path) -> None:
    db = _RecordingDb()
    fake_conn = _FakeImapConn()
    pim = PimService(
        PimConfig(root_dir=tmp_path / "pim"),
        db=db,
        tz=timezone.utc,
        imap_backend=ImapBackend(
            ImapSettings(
                host="imap.example.org", username="me@example.org", password="imap-secret"
            ),
            imap_factory=lambda _s: fake_conn,
        ),
        caldav_backend=CalDavBackend(
            CalDavSettings(url="https://dav.example.org/cal", bearer_token="tok-cal"),
            transport=_caldav_transport(),
        ),
        carddav_backend=CardDavBackend(
            CardDavSettings(url="https://dav.example.org/card", bearer_token="tok-card"),
            transport=_carddav_transport(),
        ),
    )

    cfg = GatewayConfig(
        token_admin="tok-admin",
        token_peer="tok-peer",
        token_limited="tok-limited",
        ui_password="ui-password",
    )

    class _FakeCh:
        name = "signal"
        sse_connected = True

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

        async def list_approvals(self) -> list[dict[str, Any]]:
            return []

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeCh()),
        approvals=cast(Any, _FakeApprovals()),
        chat=StubChatController(),
        pim=pim,
        probe_external_overview=False,
    )
    client = TestClient(app)
    hdr_admin = {"Authorization": "Bearer tok-admin"}
    hdr_limited = {"Authorization": "Bearer tok-limited"}

    # Limited token denied on all /v1/pim/*
    assert client.get("/v1/pim/summary", headers=hdr_limited).status_code == 403
    assert client.post("/v1/pim/sync", headers=hdr_limited).status_code == 403

    # Local admin can sync, read, draft, move, flag, calendar, contacts
    assert client.post("/v1/pim/sync", headers=hdr_admin).status_code == 200
    r_sum = client.get("/v1/pim/summary", headers=hdr_admin)
    assert r_sum.status_code == 200
    assert r_sum.json()["unread_count"] == 1
    assert "Quarterly Tax Review" not in r_sum.text

    r_status = client.get("/v1/pim/status", headers=hdr_admin)
    assert r_status.status_code == 200
    assert "imap-secret" not in r_status.text
    assert r_status.json()["domains"]["mail"]["password_set"] is True

    assert client.get("/v1/pim/mail", headers=hdr_admin).status_code == 200
    assert client.get("/v1/pim/mail/101", headers=hdr_admin).status_code == 200
    assert (
        client.post(
            "/v1/pim/mail/drafts",
            headers=hdr_admin,
            json={"to": "alice@example.org", "subject": "Draft", "body": "Hi"},
        ).status_code
        == 201
    )
    assert (
        client.post(
            "/v1/pim/mail/101/move",
            headers=hdr_admin,
            json={"dest_folder": "Archive"},
        ).status_code
        == 200
    )
    assert (
        client.post(
            "/v1/pim/mail/101/flag",
            headers=hdr_admin,
            json={"add_flags": ["Flagged"]},
        ).status_code
        == 200
    )
    # Deleted flag forbidden -> 403
    assert (
        client.post(
            "/v1/pim/mail/101/flag",
            headers=hdr_admin,
            json={"add_flags": ["Deleted"]},
        ).status_code
        == 403
    )

    assert client.get("/v1/pim/calendar", headers=hdr_admin).status_code == 200
    assert (
        client.post(
            "/v1/pim/calendar/events",
            headers=hdr_admin,
            json={"title": "Review", "start": "2027-01-05T14:00:00Z"},
        ).status_code
        == 200
    )
    assert client.get("/v1/pim/contacts", headers=hdr_admin).status_code == 200
    assert (
        client.post(
            "/v1/pim/contacts",
            headers=hdr_admin,
            json={"name": "Carol", "emails": ["carol@example.org"]},
        ).status_code
        == 200
    )

    # Zero send or delete routes exist
    assert client.post("/v1/pim/mail/send", headers=hdr_admin, json={}).status_code in (404, 405)
    assert client.delete("/v1/pim/mail/101", headers=hdr_admin).status_code in (404, 405)


def test_ui_preferences_facade_online_and_offline_bridge_and_shared_handlers() -> None:
    db = _RecordingDb()
    cfg = GatewayConfig(token_admin="tok-admin", ui_password="ui-password")
    presence = PrincipalPresenceState(cfg.presence)

    class _FakeBridge:
        def __init__(self, online: bool = True) -> None:
            self.online = online
            self.host_prefs: dict[str, Any] = {
                "half-console-position": "center",
                "show-myinfo": False,
                "myinfo-refresh-seconds": 5,
            }
            self.received_patches: list[dict[str, Any]] = []

        async def get_preferences(self) -> tuple[int, dict[str, Any]]:
            if not self.online:
                return 503, {"ok": False, "error": "bridge offline"}
            return 200, {"ok": True, "preferences": dict(self.host_prefs)}

        async def patch_preferences(self, updates: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            self.received_patches.append(dict(updates))
            if not self.online:
                return 503, {"ok": False, "error": "bridge offline"}
            if "half_console_position" in updates:
                self.host_prefs["half-console-position"] = updates["half_console_position"]
            if "show_myinfo" in updates:
                self.host_prefs["show-myinfo"] = updates["show_myinfo"]
            return 200, {"ok": True, "preferences": dict(self.host_prefs)}

    bridge = _FakeBridge(online=True)

    class _FakeCh:
        name = "signal"
        sse_connected = True

    class _FakeApprovals:
        async def list_open_approvals(self) -> list[dict[str, Any]]:
            return []

        async def list_approvals(self) -> list[dict[str, Any]]:
            return []

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _FakeCh()),
        approvals=cast(Any, _FakeApprovals()),
        chat=StubChatController(),
        presence=presence,
        desktop_bridge=bridge,
        probe_external_overview=False,
    )
    client = TestClient(app)

    # Strictly UI-cookie gated (Bearer rejected with 401)
    assert client.get("/ui/preferences").status_code == 401
    assert (
        client.get("/ui/preferences", headers={"Authorization": "Bearer tok-admin"}).status_code
        == 401
    )

    login = client.post("/ui/login", json={"username": "mypai", "password": "ui-password"})
    assert login.status_code == 200
    csrf = login.json()["csrf_token"]
    ui_hdrs = {"X-CSRF-Token": csrf, "Origin": "http://testserver"}

    # GET aggregates Gateway defaults + live host GSettings (normalized from kebab-case)
    r_get = client.get("/ui/preferences", headers={"Origin": "http://testserver"})
    assert r_get.status_code == 200
    body = r_get.json()
    assert body["partial"] is False
    assert body["host_bridge_online"] is True
    assert body["preferences"]["half_console_position"] == "center"
    assert body["preferences"]["show_myinfo"] is False
    assert body["preferences"]["myinfo_refresh_seconds"] == 5

    # PATCH updates Gateway DB + friction_capture_enabled + host bridge
    r_patch = client.patch(
        "/ui/preferences",
        headers=ui_hdrs,
        json={
            "theme": "dark",
            "font_scale": 115,
            "focus_halo": False,
            "friction_capture_enabled": True,
            "bauchbinde_source": "~/private/stichworte.txt",
            "half_console_position": "left",
        },
    )
    assert r_patch.status_code == 200
    p_data = r_patch.json()
    assert p_data["ok"] is True
    assert p_data["partial"] is False
    assert p_data["host_synced"] is True
    assert p_data["preferences"]["theme"] == "dark"
    assert p_data["preferences"]["font_scale"] == 115
    assert p_data["preferences"]["friction_capture_enabled"] is True
    assert p_data["preferences"]["half_console_position"] == "left"
    assert cfg.chat.friction_capture_enabled is True
    assert db.kv["ui_preferences"]["theme"] == "dark"
    assert bridge.received_patches[-1]["half_console_position"] == "left"
    assert bridge.received_patches[-1]["theme"] == "dark"
    assert "color_scheme" not in bridge.received_patches[-1]
    assert "color_scheme" not in p_data["preferences"]

    # Unknown preference field fails clearly (422)
    assert (
        client.patch("/ui/preferences", headers=ui_hdrs, json={"unknown_key": 123}).status_code
        == 422
    )

    # Graceful partial degradation when host bridge goes offline
    bridge.online = False
    r_off_get = client.get("/ui/preferences", headers={"Origin": "http://testserver"})
    assert r_off_get.status_code == 200
    assert r_off_get.json()["partial"] is True
    assert r_off_get.json()["host_bridge_online"] is False
    assert r_off_get.json()["preferences"]["theme"] == "dark"

    r_off_patch = client.patch(
        "/ui/preferences",
        headers=ui_hdrs,
        json={"theme": "light", "show_myinfo": True},
    )
    assert r_off_patch.status_code == 200
    off_data = r_off_patch.json()
    assert off_data["ok"] is True
    assert off_data["partial"] is True
    assert off_data["host_synced"] is False
    assert off_data["preferences"]["theme"] == "light"
    assert db.kv["ui_preferences"]["theme"] == "light"

    # Shared /ui/pim/summary & /ui/presence/routing handlers
    assert client.get("/ui/pim/summary", headers={"Origin": "http://testserver"}).status_code == 200
    r_route = client.post("/ui/presence/routing", headers=ui_hdrs, json={"mode": "dnd"})
    assert r_route.status_code == 200
    assert r_route.json()["routing_mode"] == "dnd"


@pytest.mark.asyncio
async def test_unified_mcp_pim_tools_gating_and_dispatch() -> None:
    pim_tools = [
        "pim_summary",
        "pim_sync",
        "pim_mail_list",
        "pim_mail_read",
        "pim_mail_draft",
        "pim_mail_move",
        "pim_mail_flag",
        "pim_cal_list",
        "pim_cal_upsert",
        "pim_contacts_list",
        "pim_contacts_upsert",
    ]
    calls: list[tuple[str, str]] = []

    def _local_handler(req: httpx.Request) -> httpx.Response:
        calls.append((req.method, req.url.path))
        if req.url.path == "/v1/mcp/capabilities":
            return httpx.Response(200, json={"role": "admin", "tools": pim_tools})
        return httpx.Response(200, json={"ok": True, "path": req.url.path})

    local_client = UnifiedGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-local",
        transport=httpx.MockTransport(_local_handler),
    )
    local_server = build_server(local_client)
    advertised = await local_server.list_tools()
    advertised_names = {t.name for t in advertised}
    assert advertised_names == set(pim_tools)
    for t in advertised:
        assert t.description and "Example:" in t.description

    await local_server.call_tool("pim_summary", {})
    await local_server.call_tool("pim_sync", {"days": 7, "mail_limit": 20})
    await local_server.call_tool("pim_mail_list", {"folder": "INBOX", "unread_only": True})
    await local_server.call_tool("pim_mail_read", {"message_id": "101"})
    await local_server.call_tool(
        "pim_mail_draft", {"to": "a@b.test", "subject": "Hi", "body": "Body"}
    )
    await local_server.call_tool("pim_mail_move", {"message_id": "101", "dest_folder": "Archive"})
    await local_server.call_tool("pim_mail_flag", {"message_id": "101", "add_flags": ["Flagged"]})
    await local_server.call_tool("pim_cal_list", {"days": 7})
    await local_server.call_tool(
        "pim_cal_upsert", {"title": "Sync", "start": "2027-01-05T10:00:00Z"}
    )
    await local_server.call_tool("pim_contacts_list", {"query": "Alice"})
    await local_server.call_tool("pim_contacts_upsert", {"name": "Bob", "emails": ["bob@b.test"]})

    dispatched_paths = [p for _, p in calls if p != "/v1/mcp/capabilities"]
    assert dispatched_paths == [
        "/v1/pim/summary",
        "/v1/pim/sync",
        "/v1/pim/mail",
        "/v1/pim/mail/101",
        "/v1/pim/mail/drafts",
        "/v1/pim/mail/101/move",
        "/v1/pim/mail/101/flag",
        "/v1/pim/calendar",
        "/v1/pim/calendar/events",
        "/v1/pim/contacts",
        "/v1/pim/contacts",
    ]

    # Cloud/limited capabilities exclude pim_* -> hidden & rejected locally
    cloud_client = UnifiedGatewayClient(
        base_url="http://127.0.0.1:22085",
        bearer_token="tok-cloud",
        transport=httpx.MockTransport(
            lambda req: httpx.Response(
                200, json={"role": "admin-cloud", "tools": ["principal_gateway_health"]}
            )
        ),
    )
    cloud_server = build_server(cloud_client)
    cloud_tools = {t.name for t in await cloud_server.list_tools()}
    assert cloud_tools.isdisjoint(pim_tools)
    with pytest.raises(ToolError, match="not permitted"):
        await cloud_server.call_tool("pim_mail_list", {})
