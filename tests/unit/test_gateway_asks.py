"""Unit tests for AskService (AK-<uuidv7>, parking, form_answers, cleanup) & Signal poll parsing."""

from __future__ import annotations

import asyncio
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.asks import AskService
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.channels.signal import parse_signal_envelope
from mypai.gateway.config import GatewayConfig
from mypai.gateway.formatting import (
    format_markdown_for_signal,
    format_spoiler_block,
    format_structured_card,
)
from mypai.gateway.ids import PREFIX_ASK, is_valid_entity_id
from mypai.mcp.peers import _query_running_dagu_llm_calls_async


class _FakeChannel:
    name = "signal"

    def __init__(self, *, remote_delete_ok: bool = True) -> None:
        self.sent: list[dict[str, Any]] = []
        self.polls: list[dict[str, Any]] = []
        self.terminated: list[int] = []
        self.remote_deleted: list[int] = []
        self._remote_delete_ok = remote_delete_ok
        self._ts = 1700001000000

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        self._ts += 10
        self.sent.append({"text": text, **kwargs, "ts": self._ts})
        return OutboundResult(channel="messenger", sent_ts=self._ts)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        return None

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        self._ts += 10
        self.polls.append(
            {
                "question": question,
                "options": options,
                "allow_multiple": allow_multiple,
                "ts": self._ts,
            }
        )
        return OutboundResult(channel="messenger", sent_ts=self._ts)

    async def terminate_poll(self, poll_ts: int) -> None:
        self.terminated.append(poll_ts)

    async def remote_delete(self, target_ts: int) -> bool:
        self.remote_deleted.append(target_ts)
        return self._remote_delete_ok

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return b""


class _InMemoryAskDb:
    """In-memory DB double supporting AskService SQL operations and LISTEN/NOTIFY waiters."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.refs: list[dict[str, Any]] = []
        self.waiters: dict[str, list[asyncio.Event]] = {}
        self.notified: list[tuple[str, str]] = []
        self.pool = self

    def register_request_waiter(self, kind: str, item_id: str) -> asyncio.Event:
        ev = asyncio.Event()
        self.waiters.setdefault(f"{kind}:{item_id}", []).append(ev)
        return ev

    def unregister_request_waiter(self, kind: str, item_id: str, event: asyncio.Event) -> None:
        key = f"{kind}:{item_id}"
        lst = self.waiters.get(key)
        if lst and event in lst:
            lst.remove(event)

    async def notify_request_resolved(self, kind: str, item_id: str) -> None:
        self.notified.append((kind, item_id))
        for ev in self.waiters.get(f"{kind}:{item_id}", ()):
            ev.set()

    async def save_message_ref(self, **kwargs: Any) -> None:
        self.refs.append(kwargs)

    async def lookup_message_ref(self, channel: str, external_id: str) -> dict[str, Any] | None:
        for r in reversed(self.refs):
            if r["channel"] == channel and str(r["external_id"]) == str(external_id):
                return r
        return None

    async def execute(self, sql: str, *args: Any) -> str:
        if "SET desktop_notification_id" in sql:
            self.rows[args[0]]["desktop_notification_id"] = args[1]
        elif "SET sent_ts" in sql:
            self.rows[args[0]]["sent_ts"] = args[1]
            if len(args) > 2:
                self.rows[args[0]]["routing_target"] = args[2]
        return "UPDATE 1"

    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        s = " ".join(sql.split())
        if s.startswith("SELECT * FROM principal_asks WHERE idempotency_key"):
            for r in self.rows.values():
                if r.get("idempotency_key") == args[0]:
                    return dict(r)
            return None
        if s.startswith("SELECT * FROM principal_asks WHERE id ="):
            r = self.rows.get(args[0])
            return dict(r) if r else None
        if s.startswith("SELECT * FROM principal_asks WHERE sent_ts ="):
            for r in self.rows.values():
                if r.get("sent_ts") == args[0] and r.get("status") == "pending":
                    return dict(r)
            return None
        if s.startswith("INSERT INTO principal_asks"):
            if "'parked'" in s and "VALUES ($1, 'ask'" in s:
                row = {
                    "id": args[0],
                    "kind": "ask",
                    "source": args[1],
                    "question": args[2],
                    "options": list(args[3]),
                    "allow_multiple": args[4],
                    "default_option": args[5],
                    "status": "parked",
                    "selected_options": [],
                    "answer": None,
                    "form_answers": None,
                    "sent_ts": None,
                    "channel": "parked",
                    "idempotency_key": args[6],
                    "metadata": dict(args[7]),
                    "ui_surface": args[8],
                    "ttl_remaining_seconds": args[9],
                    "delegated_to": args[10],
                    "delegation_verdict": args[11],
                    "target_channel": args[12],
                    "routing_target": "parked",
                    "routing_reason": args[13],
                    "on_timeout": args[14],
                    "max_parked_seconds": args[15],
                    "parked_expires_at": "2026-12-18T00:00:00Z" if args[15] is not None else None,
                    "session_id": args[16],
                    "session_title": args[17],
                }
            else:
                row = {
                    "id": args[0],
                    "kind": "ask",
                    "source": args[1],
                    "question": args[2],
                    "options": list(args[3]),
                    "allow_multiple": args[4],
                    "default_option": args[5],
                    "status": "pending",
                    "selected_options": [],
                    "answer": None,
                    "form_answers": None,
                    "sent_ts": args[6],
                    "channel": args[7],
                    "idempotency_key": args[8],
                    "metadata": dict(args[9]),
                    "ui_surface": args[10],
                    "delegated_to": args[11],
                    "delegation_verdict": args[12],
                    "target_channel": args[13],
                    "routing_target": args[14],
                    "routing_reason": args[15],
                    "on_timeout": args[16],
                    "max_parked_seconds": args[17],
                    "desktop_notification_id": args[18],
                    "session_id": args[19],
                    "session_title": args[20],
                    "parked_expires_at": None,
                }
            self.rows[row["id"]] = row
            return dict(row)
        if "SET status = 'answered'" in s and "form_answers" in s:
            r = self.rows.get(args[0])
            if not r or r["status"] not in ("pending", "parked"):
                return None
            r["status"] = "answered"
            if args[1] is not None:
                r["selected_options"] = list(args[1])
            if args[2] is not None:
                r["answer"] = args[2]
            if args[3] is not None:
                r["form_answers"] = dict(args[3])
            r["resolved_by"] = args[4]
            return dict(r)
        if "SET status = CASE WHEN $2 THEN status ELSE 'answered' END" in s:
            r = self.rows.get(args[0])
            if not r or r["status"] != "pending":
                return None
            if not args[1]:
                r["status"] = "answered"
            r["selected_options"] = list(args[2])
            r["resolved_by"] = args[3]
            return dict(r)
        if "SET status = $2," in s:
            r = self.rows.get(args[0])
            if not r or r["status"] not in ("pending", "parked"):
                return None
            r["status"] = args[1]
            if args[2] is not None:
                r["selected_options"] = list(args[2])
            r["resolved_by"] = args[3]
            return dict(r)
        return None

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        s = " ".join(sql.split())
        if "SET status = 'parked'" in s and "WHERE id = $1" in s:
            r = self.rows.get(args[0])
            if r and r["status"] == "pending":
                r["status"] = "parked"
                r["routing_target"] = "parked"
                r["metadata"] = {**r.get("metadata", {}), "was_parked": True}
                return [dict(r)]
            return []
        if "SET status = 'parked'" in s:
            out = []
            for r in self.rows.values():
                if r["status"] == "pending":
                    r["status"] = "parked"
                    r["routing_target"] = "parked"
                    r["metadata"] = {**r.get("metadata", {}), "was_parked": True}
                    out.append(dict(r))
            return out
        if "SET status = 'pending'" in s and "WHERE status = 'parked'" in s:
            out = []
            for r in self.rows.values():
                if r["status"] == "parked":
                    r["status"] = "pending"
                    r["routing_target"] = args[1]
                    out.append(dict(r))
            return out
        return [dict(r) for r in self.rows.values()]


def test_parse_signal_envelope_poll_vote() -> None:
    owner = "11111111-2222-3333-4444-555555555555"
    payload = {
        "envelope": {
            "sourceUuid": owner,
            "timestamp": 1796500001000,
            "dataMessage": {
                "timestamp": 1796500001000,
                "pollVote": {
                    "targetSentTimestamp": 1796500000000,
                    "optionIndexes": [1],
                },
            },
        }
    }
    ev = parse_signal_envelope(payload, owner_uuid=owner)
    assert ev is not None
    assert ev.event_kind == "poll_vote"
    assert ev.poll_target_ts == 1796500000000
    assert ev.poll_option_indexes == [1]


def test_spoiler_formatting_and_details_conversion() -> None:
    assert format_spoiler_block("secret || detail") == "||secret ¦¦ detail||"
    assert format_spoiler_block("   ") == ""

    md = "Summary line.\n\n<details><summary>Details</summary>Hidden body</details>"
    rendered = format_markdown_for_signal(md)
    assert "**Details**" in rendered
    assert "||Hidden body||" in rendered

    card = format_structured_card(
        title="Digest",
        description="Executive abstract",
        spoiler="Verbose trace here",
        footer="Run 123",
    )
    assert "**Digest**" in card
    assert "||Verbose trace here||" in card
    assert "*Run 123*" in card


@pytest.mark.asyncio
async def test_ask_service_uuidv7_message_refs_form_answers_and_wait_auto_park() -> None:
    cfg = GatewayConfig(bearer_token="tok")
    ch = _FakeChannel()
    db = _InMemoryAskDb()
    resolved_events: list[dict[str, Any]] = []

    svc = AskService(cfg, cast(Any, db), ch)
    svc.set_on_resolved(lambda item: asyncio.sleep(0, result=resolved_events.append(item)))

    ask = await svc.create_ask(
        source="omp",
        question="Pick deployment mode?",
        options=["Fast", "Thorough"],
        target_channel="messenger",
        routing_reason="channel_requested",
        on_timeout="park",
        max_parked_seconds=None,
    )
    assert is_valid_entity_id(ask["id"], prefix=PREFIX_ASK)
    assert ask["target_channel"] == "messenger"
    assert ask["routing_reason"] == "channel_requested"
    assert ask["on_timeout"] == "park"
    assert ask["max_parked_seconds"] is None
    assert any(r["target_id"] == ask["id"] and r["channel"] == "messenger" for r in db.refs)

    # Answering with form_answers stores directly in form_answers column & cleans up poll
    answered = await svc.answer_ask(
        ask["id"],
        selected_options=["Fast"],
        form_answers={"mode": "fast", "confirm": True},
        resolved_by="desktop",
    )
    assert answered is not None
    assert answered["status"] == "answered"
    assert answered["form_answers"] == {"mode": "fast", "confirm": True}
    assert len(ch.remote_deleted) == 1
    assert ("ask", ask["id"]) in db.notified

    # Soft timeout on on_timeout="park" returns status="parked" to mode="wait" callers
    ask2 = await svc.create_ask(
        source="omp",
        question="Auto park check?",
        options=["A", "B"],
        on_timeout="park",
    )
    waited = await svc.wait_for_resolution(ask2["id"], timeout_seconds=0.1)
    assert waited["status"] == "parked"

    # Soft timeout on on_timeout="expire" expires with default_option
    ask3 = await svc.create_ask(
        source="omp",
        question="Expire check?",
        options=["Keep", "Drop"],
        default_option="Keep",
        on_timeout="expire",
    )
    waited3 = await svc.wait_for_resolution(ask3["id"], timeout_seconds=0.1)
    assert waited3["status"] == "expired"
    assert waited3["selected_options"] == ["Keep"]

    # Free-text ask resolved via UI or expired edits the original Signal message in place (edit_timestamp)
    text_ask = await svc.create_ask(
        source="omp",
        question="What commit message should we use?",
        free_text=True,
        target_channel="messenger",
    )
    assert text_ask["sent_ts"] is not None
    text_ts = text_ask["sent_ts"]
    rem_before = len(ch.remote_deleted)
    ans_ui = await svc.answer_ask(
        text_ask["id"],
        answer="feat: pure json-rpc signal",
        resolved_by="ui",
    )
    assert ans_ui is not None and ans_ui["status"] == "answered"
    assert len(ch.remote_deleted) == rem_before  # non-destructive edit, not remote_delete
    assert any(
        m.get("edit_timestamp") == text_ts
        and "✅ Answered via UI" in m["text"]
        and "feat: pure json-rpc signal" in m["text"]
        for m in ch.sent
    )

    text_ask_exp = await svc.create_ask(
        source="omp",
        question="Any extra notes?",
        free_text=True,
        on_timeout="expire",
        target_channel="messenger",
    )
    exp_ts = text_ask_exp["sent_ts"]
    waited_exp = await svc.wait_for_resolution(text_ask_exp["id"], timeout_seconds=0.1)
    assert waited_exp["status"] == "expired"
    assert any(m.get("edit_timestamp") == exp_ts and "⏱ Expired" in m["text"] for m in ch.sent)


@pytest.mark.asyncio
async def test_query_running_dagu_llm_calls_formats_uniform_ids() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v1/dag-runs":
            return httpx.Response(
                200,
                json={
                    "dagRuns": [
                        {
                            "name": "hybrid-coding",
                            "dagRunId": "run-abc",
                            "statusLabel": "running",
                            "startedAt": "2026-12-06T12:00:00Z",
                        }
                    ]
                },
            )
        if request.url.path == "/api/v1/dag-runs/hybrid-coding/run-abc":
            return httpx.Response(
                200,
                json={
                    "dagRunDetails": {
                        "nodes": [
                            {
                                "statusLabel": "running",
                                "startedAt": "2026-12-06T12:00:05Z",
                                "step": {
                                    "name": "implement_agy",
                                    "script": "ephemeral-agy --mode accept-edits -p hello",
                                },
                            },
                            {
                                "statusLabel": "running",
                                "step": {
                                    "name": "plain_shell",
                                    "script": "echo hi",
                                },
                            },
                        ]
                    }
                },
            )
        return httpx.Response(404)

    calls = await _query_running_dagu_llm_calls_async(
        "http://127.0.0.1:22080",
        username="mypai",
        password="pw",
        transport=httpx.MockTransport(handler),
    )
    assert len(calls) == 1
    item: dict[str, Any] = calls[0]
    assert item["id"] == "dagu:hybrid-coding/run-abc/implement_agy"
    assert item["dag"] == "hybrid-coding"
    assert item["run_id"] == "run-abc"
    assert item["step"] == "implement_agy"
    assert item["harness"] == "agy"
