"""Phase 21 Wave 2 Track 1 comprehensive offline unit tests.

Covers:
1. Unified Chat timeline fold-in (`action_resolution`, `inform_ack`, canonical `source_channel`, SSE `chat` delta).
2. Passive `<gateway-context>` injection & auto-marking explicitly referenced `IN-` read.
3. Exact surface presence tracking (`webui` | `console` | `signal`).
4. First-class `ConversationStarter` (`POST /v1/chat/starters`) 2h routing, DND/silent hours, and DAG migration.
5. Switchable Friction & Issue capture (`GET/POST /ui/chat/settings`, `/friction [on|off]`, `chat_memory.py`).
6. All 6 new canonical slash commands (`/update`, `/approve` 0-arg stepper, `/askme`, `/wish`, `/bio`, `/friction`).
7. Core Signal companion upgrades: `✓✓` read receipts & unread-timeout cancellation, all-message reactions
   (`👍`, `👎` 1-line note prompt, `🔍`, `⏸️`, `⏭️`, `❓`, `📌`, `👀`, `✅`, `1️⃣`–`4️⃣`, `↩️`),
   deterministic `1,2,4 <optional note>` parser, direct `adjust: ...` swipe-reply, Priority-0 `xxx` / `/stop`
   purge-stop, and `<5s` typing + single editable `⏳ Working…` progress banner.
8. Legacy `principal-chat` CLI deletion check.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import yaml
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.asks import AskService
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.board import BoardService
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.channels.signal import SignalChannel, parse_signal_envelope
from mypai.gateway.chat import PrincipalChatController, resolve_starter_surface
from mypai.gateway.chat_memory import (
    build_passive_gateway_context,
    distill_session_friction_and_issues,
    extract_referenced_inform_ids,
    summarize_session_from_db,
)
from mypai.gateway.config import (
    BoardConfig,
    GatewayConfig,
    NamedSessionConfig,
    PresenceConfig,
    SilentHoursConfig,
    UiConfig,
)
from mypai.gateway.events import UiEvent, UiEventBus
from mypai.gateway.inbound import (
    DENY_NOTE_PROMPT,
    EMERGENCY_STOP_REPLY,
    InboundRouter,
    parse_revision_reply,
    parse_selection_reply,
)
from mypai.gateway.informs import InformService
from mypai.gateway.media import MediaPipeline
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.slash_commands import (
    SLASH_COMMANDS,
    SlashCommandEnv,
    execute_slash_command,
    match_slash_command,
)
from tests.unit.gateway_stubs import StubWorkflowTrigger
from tests.unit.test_board import InMemoryBoardDb
from tests.unit.test_gateway_chat import MOCK_OMP_RPC_SCRIPT
from tests.unit.test_gateway_informs import _FakeDesktopBridge, _InMemoryInformDb

REPO_ROOT = Path(__file__).resolve().parents[2]
OWNER = "11111111-2222-3333-4444-555555555555"


class _SignalStubChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.reactions: list[tuple[str, int]] = []
        self.deleted: list[int] = []
        self.typing_calls: list[bool] = []
        self.purged_count: int = 0
        self._ts = 5000

    async def start(self) -> None:
        return None

    async def stop(self) -> None:
        return None

    def purge_queue(self, *, reason: str = "emergency_stop") -> int:
        del reason
        self.purged_count += 1
        return 3

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        self._ts += 1
        ts = kwargs.get("edit_timestamp") or self._ts
        self.sent.append({"text": text, "ts": ts, **kwargs})
        return OutboundResult(channel="signal", sent_ts=int(ts), chunks=1)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        del emoji, target_ts

    async def send_typing(self, *, active: bool = True) -> None:
        self.typing_calls.append(active)

    async def send_read_receipt(self, target_ts: int) -> None:
        del target_ts

    async def send_poll(
        self, question: str, options: list[str], *, allow_multiple: bool = False
    ) -> OutboundResult:
        self._ts += 1
        self.sent.append(
            {
                "poll_question": question,
                "options": options,
                "allow_multiple": allow_multiple,
                "ts": self._ts,
            }
        )
        return OutboundResult(channel="signal", sent_ts=self._ts, chunks=1)

    async def terminate_poll(self, poll_ts: int) -> None:
        del poll_ts

    async def remote_delete(self, target_ts: int) -> bool:
        self.deleted.append(target_ts)
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        del attachment
        return b""


class _UnifiedInMemoryDb(InMemoryBoardDb):
    """Unified fake DB supporting approvals, asks, informs, board cards, chat turns, refs & state."""

    def __init__(self) -> None:
        super().__init__()
        self.inform_db = _InMemoryInformDb()
        self.approvals: dict[str, dict[str, Any]] = {}
        self.asks: dict[str, dict[str, Any]] = {}
        self.chat_turns: list[dict[str, Any]] = []
        self.summaries: dict[str, dict[str, Any]] = {}
        self.gateway_events: list[dict[str, Any]] = []
        self.state: dict[str, Any] = {}
        self.message_refs: dict[tuple[str, str], dict[str, Any]] = {}
        self._turn_seq = 0
        self._event_seq = 0
        self.pool = self

    async def ping(self) -> bool:
        return True

    async def get_state(self, key: str) -> Any:
        return self.state.get(key)

    async def set_state(self, key: str, value: Any) -> None:
        self.state[key] = value

    async def notify_request_resolved(self, kind: str, entity_id: str) -> None:
        del kind, entity_id

    async def save_message_ref(
        self,
        *,
        channel: str,
        external_id: str,
        target_kind: str,
        target_id: str,
        is_primary: bool = True,
    ) -> None:
        rec = {
            "channel": channel,
            "external_id": str(external_id),
            "target_kind": target_kind,
            "target_id": target_id,
            "is_primary": is_primary,
        }
        self.message_refs[(channel, str(external_id))] = rec
        await self.inform_db.save_message_ref(
            channel=channel,
            external_id=str(external_id),
            target_kind=target_kind,
            target_id=target_id,
            is_primary=is_primary,
        )

    async def lookup_message_ref(self, channel: str, external_id: str) -> dict[str, Any] | None:
        return self.message_refs.get((channel, str(external_id)))

    async def list_message_refs(
        self, target_kind: str, target_id: str, *, channel: str | None = None
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for rec in self.message_refs.values():
            if rec["target_kind"] == target_kind and rec["target_id"] == target_id:
                if channel is None or rec["channel"] == channel:
                    out.append(rec)
        return out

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
        self._turn_seq += 1
        row = {
            "id": self._turn_seq,
            "session_id": session_id,
            "source_channel": source_channel,
            "role": role,
            "content": content,
            "attachments": list(attachments or []),
            "embedding": embedding,
            "kind": kind,
            "ref_entity_id": ref_entity_id,
            "created_at": datetime.now(timezone.utc),
        }
        self.chat_turns.append(row)
        return self._turn_seq

    async def get_chat_turn(self, turn_id: int) -> dict[str, Any] | None:
        for row in self.chat_turns:
            if row["id"] == int(turn_id):
                return dict(row)
        return None

    async def list_chat_turns(
        self,
        *,
        limit: int = 50,
        before_id: int | None = None,
        session_id: str | None = None,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = [r for r in self.chat_turns if r["role"] != "system"]
        if before_id is not None:
            rows = [r for r in rows if r["id"] < before_id]
        if session_id:
            rows = [r for r in rows if r["session_id"] == session_id]
        if query:
            q = query.lower()
            rows = [r for r in rows if q in r["content"].lower()]
        return [dict(r) for r in rows[-limit:]]

    async def fetch_session_turns(self, session_id: str) -> list[dict[str, Any]]:
        return [dict(r) for r in self.chat_turns if r["session_id"] == session_id]

    async def fetch_recent_chat_turns(self, *, limit: int = 12) -> list[dict[str, Any]]:
        return [dict(r) for r in self.chat_turns[-limit:]]

    async def fetch_recent_timeline_resolutions(
        self, *, after_id: int = 0, limit: int = 12
    ) -> list[dict[str, Any]]:
        rows = [
            r
            for r in self.chat_turns
            if r["id"] > after_id and r["kind"] in ("action_resolution", "inform_ack")
        ]
        return [dict(r) for r in rows[-limit:]]

    async def upsert_chat_summary(
        self,
        *,
        session_id: str,
        summary_text: str,
        topics: list[str],
        turn_count: int,
        started_at: datetime,
        ended_at: datetime,
        embedding: list[float] | None = None,
    ) -> None:
        self.summaries[session_id] = {
            "session_id": session_id,
            "summary_text": summary_text,
            "topics": list(topics),
            "turn_count": turn_count,
            "started_at": started_at,
            "ended_at": ended_at,
            "embedding": embedding,
        }

    async def update_chat_turn_embedding(self, turn_id: int, embedding: list[float]) -> None:
        for r in self.chat_turns:
            if r["id"] == turn_id:
                r["embedding"] = embedding

    async def insert_gateway_event(self, **kwargs: Any) -> dict[str, Any]:
        self._event_seq += 1
        row: dict[str, Any] = {
            "id": self._event_seq,
            "event_kind": str(kwargs.get("event_kind") or "event"),
            "source": str(kwargs.get("source") or "gateway"),
            "channel": str(kwargs.get("channel") or "messenger"),
            "summary": str(kwargs.get("summary") or ""),
            "payload": dict(kwargs.get("payload") or {}),
            "created_at": datetime.now(timezone.utc),
        }
        self.gateway_events.append(row)
        return row

    async def latest_gateway_event_id(self) -> int:
        return self._event_seq

    async def fetch_gateway_events_since(
        self, after_id: int, *, limit: int = 30
    ) -> list[dict[str, Any]]:
        return [dict(e) for e in self.gateway_events if e["id"] > after_id][:limit]

    async def fetch_gateway_events_window(
        self, *, hours: int = 24, limit: int = 50
    ) -> list[dict[str, Any]]:
        del hours
        return [dict(e) for e in self.gateway_events[-limit:]]

    async def prune_expired_gateway_events(self) -> int:
        return 0

    async def fetch_orphaned_sessions(self) -> list[dict[str, Any]]:
        return []

    async def hybrid_rrf_recall(self, **_kwargs: Any) -> dict[str, list[dict[str, Any]]]:
        return {"summaries": [], "turns": []}

    # SQL pool shims for ApprovalService, AskService, and InformService
    async def fetchrow(self, sql: str, *args: Any) -> dict[str, Any] | None:
        s = " ".join(sql.split())
        if "principal_informs" in s or "principal_attachments" in s:
            return await self.inform_db.fetchrow(sql, *args)
        if s.startswith("INSERT INTO principal_approvals"):
            row = {
                "id": args[0],
                "idempotency_key": args[1],
                "channel": args[2],
                "source": args[3],
                "risk": args[4],
                "urgency": args[5],
                "title": args[6],
                "summary": args[7],
                "action_hash": args[8],
                "mode": args[9],
                "callback_url": args[10],
                "tool_call_id": args[11],
                "parent_tool_call_id": args[12],
                "plan_file_path": args[13],
                "metadata": dict(args[14] or {}),
                "ui_surface": args[15],
                "status": "pending",
                "sent_ts": None,
                "note": None,
                "resolved_by": None,
                "resolved_at": None,
                "created_at": datetime.now(timezone.utc),
                "expires_at": datetime.now(timezone.utc) + timedelta(seconds=float(args[16])),
            }
            self.approvals[row["id"]] = row
            return dict(row)
        if s.startswith("UPDATE principal_approvals SET status = $2"):
            r = self.approvals.get(args[0])
            if r is None or r["status"] != "pending":
                return None
            r["status"] = args[1]
            r["note"] = args[2]
            r["resolved_by"] = args[3]
            r["resolved_at"] = datetime.now(timezone.utc)
            return dict(r)
        if s.startswith("SELECT * FROM principal_approvals WHERE id = $1"):
            r = self.approvals.get(args[0])
            return dict(r) if r else None
        if s.startswith("SELECT * FROM principal_approvals WHERE sent_ts = $1"):
            for r in self.approvals.values():
                if r.get("sent_ts") == args[0] and r["status"] == "pending":
                    return dict(r)
            return None
        if s.startswith("INSERT INTO principal_asks"):
            row = {
                "id": args[0],
                "kind": "ask",
                "source": args[1],
                "question": args[2],
                "options": list(args[3] or []),
                "allow_multiple": bool(args[4]),
                "default_option": args[5],
                "urgency": args[6],
                "status": "pending",
                "sent_ts": args[7],
                "channel": args[8],
                "idempotency_key": args[9],
                "metadata": dict(args[10] or {}),
                "ui_surface": args[11],
                "selected_options": [],
                "answer": None,
                "form_answers": None,
                "resolved_by": None,
                "resolved_at": None,
                "created_at": datetime.now(timezone.utc),
                "expires_at": datetime.now(timezone.utc) + timedelta(seconds=float(args[20])),
            }
            self.asks[row["id"]] = row
            return dict(row)
        if s.startswith("UPDATE principal_asks SET status = 'answered'"):
            r = self.asks.get(args[0])
            if r is None or r["status"] != "pending":
                return None
            r["status"] = "answered"
            if args[1] is not None:
                r["selected_options"] = list(args[1])
            if args[2] is not None:
                r["answer"] = args[2]
            if args[3] is not None:
                r["form_answers"] = args[3]
            r["resolved_by"] = args[4]
            r["resolved_at"] = datetime.now(timezone.utc)
            return dict(r)
        if s.startswith("UPDATE principal_asks SET status = $2"):
            r = self.asks.get(args[0])
            if r is None or r["status"] != "pending":
                return None
            r["status"] = args[1]
            if args[2] is not None:
                r["selected_options"] = list(args[2])
            r["resolved_by"] = args[3]
            r["resolved_at"] = datetime.now(timezone.utc)
            return dict(r)
        if s.startswith("SELECT * FROM principal_asks WHERE id = $1"):
            r = self.asks.get(args[0])
            return dict(r) if r else None
        if s.startswith("SELECT * FROM principal_asks WHERE sent_ts = $1"):
            for r in self.asks.values():
                if r.get("sent_ts") == args[0] and r["status"] == "pending":
                    return dict(r)
            return None
        return None

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        s = " ".join(sql.split())
        if "principal_informs" in s or "principal_attachments" in s:
            return await self.inform_db.fetch(sql, *args)
        if "FROM principal_approvals" in s and "status = 'pending'" in s:
            return [dict(r) for r in self.approvals.values() if r["status"] == "pending"]
        if "FROM principal_asks" in s and "status = 'pending'" in s:
            return [dict(r) for r in self.asks.values() if r["status"] == "pending"]
        return []

    async def execute(self, sql: str, *args: Any) -> str:
        s = " ".join(sql.split())
        if "principal_informs" in s or "principal_attachments" in s:
            return await self.inform_db.execute(sql, *args)
        if s.startswith("UPDATE principal_approvals SET sent_ts = $2"):
            r = self.approvals.get(args[0])
            if r is not None:
                r["sent_ts"] = args[1]
        elif s.startswith("UPDATE principal_asks SET sent_ts = $2"):
            r = self.asks.get(args[0])
            if r is not None:
                r["sent_ts"] = args[1]
        return "OK"


@pytest.mark.asyncio
async def test_timeline_fold_in_for_approvals_asks_board_and_informs(tmp_path: Path) -> None:
    """Resolving AP-, AK-, board_plan, board_review, and non-silent IN- folds 0-LLM turns & publishes SSE."""
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        attachments_dir=tmp_path / "att",
        board=BoardConfig(
            local_work_root=tmp_path / "local_w", cloud_work_root=tmp_path / "cloud_w"
        ),
    )
    db = _UnifiedInMemoryDb()
    ch = _SignalStubChannel()
    bus = UiEventBus()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    att = AttachmentStore(cfg, cast(Any, db))
    desktop = _FakeDesktopBridge()

    approvals = ApprovalService(cfg, cast(Any, db), ch, event_bus=bus)
    asks = AskService(cfg, cast(Any, db), ch, event_bus=bus)
    informs = InformService(
        cfg, cast(Any, db), ch, att, pres, desktop_bridge=cast(Any, desktop), event_bus=bus
    )
    board = BoardService(cfg, cast(Any, db), informs=informs, channel=ch, event_bus=bus)

    sse_chat_events: list[dict[str, Any]] = []
    bus.add_listener(
        lambda ev: (
            sse_chat_events.append(ev.data)
            if isinstance(ev, UiEvent) and ev.topic == "chat"
            else None
        )
    )

    # 1. Approval resolution -> action_resolution turn + SSE chat delta
    ap = await approvals.create_approval(
        source="omp", title="Run migration", summary="Apply 017", deliver=False
    )
    await approvals.resolve_approval(ap["id"], decision="approved", resolved_by="console:ui")
    ap_turns = [t for t in db.chat_turns if t["ref_entity_id"] == ap["id"]]
    assert len(ap_turns) == 1
    assert ap_turns[0]["kind"] == "action_resolution"
    assert ap_turns[0]["source_channel"] == "console"
    assert "APPROVED" in ap_turns[0]["content"]

    # 2. Ask resolution -> action_resolution turn + SSE chat delta
    ask = await asks.create_ask(
        source="omp", question="Deploy target?", options=["staging", "prod"], deliver=False
    )
    await asks.answer_ask(ask["id"], selected_options=["staging"], resolved_by="signal:reaction")
    ask_turns = [t for t in db.chat_turns if t["ref_entity_id"] == ask["id"]]
    assert len(ask_turns) == 1
    assert ask_turns[0]["kind"] == "action_resolution"
    assert ask_turns[0]["source_channel"] == "signal"
    assert "staging" in ask_turns[0]["content"]

    # 3. Board plan approval & ship review -> action_resolution turns (no duplicate inform_ack!)
    card = await board.create_card(
        BoardCardCreateRequest(
            title="Refactor router", description="Clean up routing", status="backlog"
        ),
        actor="principal",
    )
    await db.update_board_card(
        card["id"], {"status": "planned", "plan_id": "PL-1", "plan_approved": False}
    )
    await board.approve_plan(card["id"], actor="webui")
    await db.update_board_card(card["id"], {"status": "review"})
    await board.ship_card(card["id"], actor="signal:reaction")
    board_turns = [t for t in db.chat_turns if t["ref_entity_id"] == card["id"]]
    assert len(board_turns) == 2
    assert [t["kind"] for t in board_turns] == ["action_resolution", "action_resolution"]
    assert "PLAN APPROVED" in board_turns[0]["content"]
    assert "SHIP APPROVED" in board_turns[1]["content"]
    assert board_turns[1]["source_channel"] == "signal"

    # 4. Non-silent inform mark_read -> inform_ack pill; repeated call idempotent; silent=True skips fold
    inf1 = await informs.create_inform(title="PIM Digest", body="3 events today", source="pim")
    await informs.mark_read(inf1["inform_id"], read_channel="webui", actor="ui", silent=False)
    await informs.mark_read(inf1["inform_id"], read_channel="webui", actor="ui", silent=False)
    inf1_turns = [t for t in db.chat_turns if t["ref_entity_id"] == inf1["inform_id"]]
    assert len(inf1_turns) == 1
    assert inf1_turns[0]["kind"] == "inform_ack"
    assert inf1_turns[0]["source_channel"] == "webui"

    inf2 = await informs.create_inform(title="Silent Notice", body="Noise", source="cron")
    await informs.mark_read(
        inf2["inform_id"], read_channel="signal", actor="signal:eyes", silent=True
    )
    inf2_turns = [t for t in db.chat_turns if t["ref_entity_id"] == inf2["inform_id"]]
    assert inf2_turns == []

    # Verify every folded entry published an SSE `chat` delta
    folded_sse = [
        e for e in sse_chat_events if e.get("kind") in ("action_resolution", "inform_ack")
    ]
    assert len(folded_sse) == 5

    await approvals.stop()
    await informs.stop()


@pytest.mark.asyncio
async def test_passive_gateway_context_and_auto_mark_referenced_inform_read(tmp_path: Path) -> None:
    """Warm turns inject recent resolutions & unread IN- handles and auto-mark explicitly referenced IN- read."""
    mock_script = tmp_path / "mock_omp.py"
    mock_script.write_text(MOCK_OMP_RPC_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "rpc.jsonl"

    cfg = GatewayConfig(attachments_dir=tmp_path / "att")
    db = _UnifiedInMemoryDb()
    ch = _SignalStubChannel()
    bus = UiEventBus()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    att = AttachmentStore(cfg, cast(Any, db))
    informs = InformService(
        cfg,
        cast(Any, db),
        ch,
        att,
        pres,
        desktop_bridge=cast(Any, _FakeDesktopBridge()),
        event_bus=bus,
    )
    inf = await informs.create_inform(
        title="Calendar Alert", body="Dentist moved to 15:00", source="pim"
    )
    inf_id = inf["inform_id"]
    inf_short = f"IN-{inf_id[-4:]}"

    # Verify extraction helper
    unread = await informs.list_informs(unread_only=True)
    assert extract_referenced_inform_ids(f"What is in {inf_short}?", unread) == [inf_id]

    # Seed an action_resolution turn so passive context picks it up
    await db.insert_chat_turn(
        session_id="gateway",
        source_channel="webui",
        role="assistant",
        content="✓ APPROVED AP-4f12 · Deploy",
        kind="action_resolution",
        ref_entity_id="AP-4f12",
    )
    ctx_xml, _ewm, rwm, unread_list = await build_passive_gateway_context(
        db=cast(Any, db), informs=informs, last_seen_event_id=0, last_seen_resolution_turn_id=0
    )
    assert "<gateway-context>" in ctx_xml
    assert "AP-4f12" in ctx_xml
    assert inf_short in ctx_xml
    assert rwm > 0 and len(unread_list) == 1

    # Run two turns through PrincipalChatController: second warm turn references inf_short -> auto-marks read!
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    offline_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(503, json={"error": "offline"}))
    )
    ctrl = PrincipalChatController(
        cfg,
        cast(Any, db),
        ch,
        session_config=spec,
        http_client=offline_http,
        event_bus=bus,
        informs=informs,
        presence=pres,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "normal"],
    )
    try:
        await ctrl.submit_surface_turn(text="Hello", source_channel="console")
        assert pres.last_interaction_surface == "console"
        still_unread = await informs.get_inform(inf_id)
        assert still_unread is not None and still_unread["read_at"] is None

        await ctrl.submit_surface_turn(text=f"Explain {inf_short} please", source_channel="console")
        now_read = await informs.get_inform(inf_id)
        assert now_read is not None and now_read["read_at"] is not None

        # Verify warm RPC prompt contained passive <gateway-context> AND <inform-handoff>
        rpc_frames = [
            json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines() if ln.strip()
        ]
        prompt_msgs = [f["message"] for f in rpc_frames if f.get("type") == "prompt"]
        assert len(prompt_msgs) >= 2
        assert "<gateway-context>" in prompt_msgs[-1]
        assert "<inform-handoff" in prompt_msgs[-1]
        assert "Dentist moved to 15:00" in prompt_msgs[-1]
    finally:
        await ctrl.stop()
        await offline_http.aclose()
        await informs.stop()


@pytest.mark.asyncio
async def test_conversation_starter_2h_routing_dnd_and_http_route(tmp_path: Path) -> None:
    """POST /v1/chat/starters routes by 2h threshold, respects DND unless urgent, persists kind=starter + SSE."""
    base_now = datetime(2026, 12, 28, 8, 30, tzinfo=timezone.utc)
    pres = PrincipalPresenceState(
        PresenceConfig(
            messenger_silent_hours=SilentHoursConfig(
                enabled=True, timezone="UTC", start="01:00", end="09:30"
            )
        ),
        now=base_now,
    )

    # 1. Active within 2h on console -> routes to console
    pres.record_interaction("console", now=base_now - timedelta(minutes=20))
    surf, reason, notify = resolve_starter_surface(
        pres,
        preferred_if_unsure="signal",
        inactivity_threshold_seconds=7200,
        urgency="normal",
        now=base_now,
    )
    assert (surf, reason, notify) == ("console", "active_surface", True)

    # 2. Inactive >2h -> falls back to preferred_if_unsure="signal", muted by silent hours for normal urgency
    pres.record_interaction("console", now=base_now - timedelta(hours=3))
    surf2, reason2, notify2 = resolve_starter_surface(
        pres,
        preferred_if_unsure="signal",
        inactivity_threshold_seconds=7200,
        urgency="normal",
        now=base_now,
    )
    assert (surf2, reason2, notify2) == ("signal", "preferred_if_unsure", False)

    # 3. Urgent bypasses silent hours
    surf3, reason3, notify3 = resolve_starter_surface(
        pres,
        preferred_if_unsure="signal",
        inactivity_threshold_seconds=7200,
        urgency="urgent",
        now=base_now,
    )
    assert (surf3, reason3, notify3) == ("signal", "preferred_if_unsure", True)

    # 4. End-to-end HTTP POST /v1/chat/starters
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        ui_password="secret-password",
        ui=UiConfig(enabled=True),
        attachments_dir=tmp_path / "att",
    )
    reg = cfg.build_role_token_registry()
    reg.seed_token("token:dagu-internal", "dagu-tok-123")
    db = _UnifiedInMemoryDb()
    ch = _SignalStubChannel()
    bus = UiEventBus()
    desktop = _FakeDesktopBridge()
    pres_http = PrincipalPresenceState(cfg.presence, db=db)
    # Recent desktop interaction (<2h) -> routes to console, sends desktop toast only (no Signal)
    pres_http.record_interaction("console")

    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=ch,
        approvals=ApprovalService(cfg, cast(Any, db), ch, event_bus=bus),
        presence=pres_http,
        event_bus=bus,
        role_tokens=reg,
        desktop_bridge=cast(Any, desktop),
        probe_external_overview=False,
    )
    sse_events: list[dict[str, Any]] = []
    bus.add_listener(
        lambda ev: (
            sse_events.append(ev.data) if isinstance(ev, UiEvent) and ev.topic == "chat" else None
        )
    )

    client = TestClient(app)
    resp = client.post(
        "/v1/chat/starters",
        headers={"Authorization": "Bearer dagu-tok-123"},
        json={
            "topic": "morning-brief",
            "opening_message": "Good morning! 2 calendar events and 1 idea ready.",
            "preferred_if_unsure": "signal",
            "inactivity_threshold_seconds": 7200,
            "urgency": "normal",
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["ok"] is True
    assert body["kind"] == "starter"
    assert body["source_channel"] == "console"
    assert body["delivered_desktop_toast"] is True
    assert body["delivered_signal"] is False
    assert len(ch.sent) == 0
    assert len(desktop.notifications) == 1
    assert any(
        t["kind"] == "starter" and t["ref_entity_id"] == "starter:morning-brief"
        for t in db.chat_turns
    )
    assert any(e.get("kind") == "starter" for e in sse_events)

    # Now make presence stale (>2h) -> falls back to signal and delivers over Signal!
    pres_http.last_interaction_at = datetime.now(timezone.utc) - timedelta(hours=4)
    resp2 = client.post(
        "/v1/chat/starters",
        headers={"Authorization": "Bearer dagu-tok-123"},
        json={
            "topic": "evening-review",
            "opening_message": "Evening check-in: ready to wrap up?",
            "preferred_if_unsure": "signal",
            "inactivity_threshold_seconds": 7200,
        },
    )
    assert resp2.status_code == 200
    body2 = resp2.json()
    assert body2["source_channel"] == "signal"
    assert body2["delivered_signal"] is True
    assert len(ch.sent) == 1


@pytest.mark.asyncio
async def test_friction_capture_settings_route_and_distillation_into_ideas_only(
    tmp_path: Path,
) -> None:
    """GET/POST /ui/chat/settings toggles friction_capture_enabled; distillation deduplicates & files ONLY to ideas."""
    cfg = GatewayConfig(
        ui_password="pw-1",
        ui=UiConfig(enabled=True),
        board=BoardConfig(local_work_root=tmp_path / "lw", cloud_work_root=tmp_path / "cw"),
    )
    assert cfg.chat.friction_capture_enabled is False

    db = _UnifiedInMemoryDb()
    ch = _SignalStubChannel()
    bus = UiEventBus()
    board = BoardService(cfg, cast(Any, db), channel=ch, event_bus=bus)

    # Existing idea for dedup verification
    await board.create_card(
        BoardCardCreateRequest(
            title="[Friction] Missing schema example for board_plan",
            description="Existing card",
            status="ideas",
        ),
        actor="principal",
    )

    # Seed a chat session transcript
    await db.insert_chat_turn(
        session_id="sess-f1",
        source_channel="webui",
        role="principal",
        content="Why did board_plan fail twice?",
    )
    await db.insert_chat_turn(
        session_id="sess-f1",
        source_channel="webui",
        role="assistant",
        content="The schema omitted an example and /v1/foo threw 500.",
    )

    router_calls: list[str] = []
    router_payloads: list[dict[str, Any]] = []

    def _router_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2]}]})
        payload = json.loads(req.content.decode("utf-8"))
        router_payloads.append(payload)
        sys_prompt = payload["messages"][0]["content"]
        router_calls.append(sys_prompt)
        if "FRICTION" in sys_prompt:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "items": [
                                            {
                                                "kind": "friction",
                                                "title": "Missing schema example for board_plan",
                                                "description": "Duplicate should be skipped.",
                                                "evidence": "failed twice",
                                            },
                                            {
                                                "kind": "issue",
                                                "title": "Endpoint /v1/foo returns HTTP 500 on empty body",
                                                "description": "Validate JSON body and return 422.",
                                                "evidence": "threw 500",
                                            },
                                        ]
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps({"summary": "- Debugged API", "topics": ["api"]})
                        }
                    }
                ]
            },
        )

    client_http = httpx.AsyncClient(transport=httpx.MockTransport(_router_handler))
    try:
        # 1. Default OFF: summarize_session_from_db does NOT run friction distillation
        ok = await summarize_session_from_db(
            cfg,
            cast(Any, db),
            client_http,
            session_id="sess-f1",
            turn_count=2,
            started_at=datetime.now(timezone.utc),
            ended_at=datetime.now(timezone.utc),
            board=board,
        )
        assert ok is True
        assert len(await board.list_cards()) == 1

        # 2. Retired /ui/chat/settings returns 404; toggle ON strictly via PATCH /ui/preferences
        from mypai.gateway.ui_auth import UiAuthManager

        auth_mgr = UiAuthManager(db=None, ui_password="pw-1", username=cfg.ui.username)
        app = create_http_app(
            config=cfg,
            db=cast(Any, db),
            channel=ch,
            approvals=ApprovalService(cfg, cast(Any, db), ch, event_bus=bus),
            board=board,
            event_bus=bus,
            ui_auth=auth_mgr,
            probe_external_overview=False,
        )
        tc = TestClient(app)
        assert tc.get("/ui/chat/settings").status_code == 404
        assert tc.get("/ui/preferences").status_code == 401
        login = tc.post(
            "/ui/login",
            data={"username": cfg.ui.username, "password": "pw-1"},
            follow_redirects=False,
        )
        assert login.status_code == 303
        csrf = tc.get("/ui/session").json()["csrf_token"]

        st0 = tc.get("/ui/preferences", headers={"Origin": "http://testserver"})
        assert (
            st0.status_code == 200
            and st0.json()["preferences"]["friction_capture_enabled"] is False
        )

        # Missing CSRF rejected with 403
        assert (
            tc.patch("/ui/preferences", json={"friction_capture_enabled": True}).status_code == 403
        )

        upd = tc.patch(
            "/ui/preferences",
            headers={"X-CSRF-Token": csrf, "Origin": "http://testserver"},
            json={"friction_capture_enabled": True},
        )
        assert (
            upd.status_code == 200 and upd.json()["preferences"]["friction_capture_enabled"] is True
        )
        assert cfg.chat.friction_capture_enabled is True
        assert db.state["chat_friction_capture_enabled"] is True

        # 3. Distillation runs, deduplicates existing friction, files ONLY new item strictly to `ideas`
        filed = await distill_session_friction_and_issues(
            cfg,
            client_http,
            "principal: Why?\nassistant: /v1/foo 500",
            board=board,
            session_id="sess-f1",
        )
        assert len(filed) == 1
        assert filed[0]["status"] == "ideas"
        assert filed[0]["privacy_scope"] == "private_required"
        assert "Endpoint /v1/foo" in filed[0]["title"]
        assert router_payloads[-1]["max_tokens"] == 2048
    finally:
        await client_http.aclose()


@pytest.mark.asyncio
async def test_all_six_new_slash_commands_and_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Verify /update, /approve (0-arg stepper + direct), /askme, /wish, /bio, and /friction."""
    monkeypatch.setenv("MYPAI_FEEDBACK_DIR", str(tmp_path / "feedback"))
    # Force /bio fallback to direct AK- A2UI form in offline tests
    monkeypatch.setattr("mypai.gateway.slash_commands.resolve_biofeedback_tool_path", lambda: None)

    names = {s.name for s in SLASH_COMMANDS}
    assert {"/askme", "/wish", "/bio", "/friction"}.issubset(names)
    m_update = match_slash_command("/update")
    assert m_update is not None and m_update.name == "/status"
    m_approve = match_slash_command("/approve")
    assert m_approve is not None and m_approve.name == "/ok"

    cfg = GatewayConfig(
        attachments_dir=tmp_path / "att",
        board=BoardConfig(local_work_root=tmp_path / "lw", cloud_work_root=tmp_path / "cw"),
    )
    db = _UnifiedInMemoryDb()
    ch = _SignalStubChannel()
    bus = UiEventBus()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    att = AttachmentStore(cfg, cast(Any, db))
    approvals = ApprovalService(cfg, cast(Any, db), ch, event_bus=bus)
    asks = AskService(cfg, cast(Any, db), ch, event_bus=bus)
    informs = InformService(
        cfg,
        cast(Any, db),
        ch,
        att,
        pres,
        desktop_bridge=cast(Any, _FakeDesktopBridge()),
        event_bus=bus,
    )
    board = BoardService(cfg, cast(Any, db), informs=informs, channel=ch, event_bus=bus)

    ap = await approvals.create_approval(
        source="omp", title="Restart router", summary="Need reload", deliver=False
    )
    await asks.create_ask(
        source="omp", question="Choose mode?", options=["Fast", "Thorough"], deliver=False
    )
    card = await board.create_card(
        BoardCardCreateRequest(title="Upgrade UI", description="50/50 split", status="backlog"),
        actor="principal",
    )
    await db.update_board_card(card["id"], {"status": "review"})
    await informs.create_inform(title="Sync Complete", body="All synced", source="pim")

    env = SlashCommandEnv(
        config=cfg,
        db=db,
        approvals=approvals,
        asks=asks,
        informs=informs,
        presence=pres,
        board=board,
        event_bus=bus,
        surface="ui",
        source_channel="webui",
        principal_verified=True,
    )

    # 1. /update digest
    r_upd = await execute_slash_command(env, "/update")
    assert r_upd is not None and r_upd.ok
    assert "Board Gates" in r_upd.reply
    assert "Questions" in r_upd.reply
    assert "Unread Notices" in r_upd.reply
    assert r_upd.data["board_gates_count"] == 1
    assert r_upd.data["asks_count"] == 1
    assert r_upd.data["unread_informs_count"] == 1

    # 2. /approve (0 args -> interactive stepper over AP- + Board gate)
    r_app_step = await execute_slash_command(env, "/approve")
    assert r_app_step is not None and r_app_step.ok
    assert r_app_step.data["stepper"] == "approve"
    assert r_app_step.data["count"] == 2
    assert "[1/2]" in r_app_step.reply

    # Preserve /approve <id> [note]
    r_app_direct = await execute_slash_command(env, f"/approve {ap['id'][-4:]} looks good")
    assert r_app_direct is not None and r_app_direct.ok
    ap_approved = await approvals.get_approval(ap["id"])
    assert ap_approved is not None and ap_approved["status"] == "approved"

    # 3. /askme stepper
    r_askme = await execute_slash_command(env, "/askme")
    assert r_askme is not None and r_askme.ok
    assert r_askme.data["stepper"] == "askme"
    assert "1️⃣ Fast" in r_askme.reply
    assert "2️⃣ Thorough" in r_askme.reply

    # 4. /wish <note> (files WK- Work Board idea with source="ui_wish"; blocks private LifeOS path cues)
    r_wish_priv = await execute_slash_command(env, "/wish check agent-private/lifeos/USER/STATE")
    assert r_wish_priv is not None and not r_wish_priv.ok
    r_wish = await execute_slash_command(env, "/wish Make bottom dock 2px slimmer")
    assert r_wish is not None and r_wish.ok
    assert str(r_wish.data["card_id"]).startswith("WK-")
    assert r_wish.data["source"] == "ui_wish"
    wish_card = await board.get_card(r_wish.data["card_id"])
    assert wish_card["status"] == "ideas"
    assert wish_card["privacy_scope"] == "non_private"
    assert wish_card["metadata"]["origin"] == "ui_wish"
    assert wish_card["metadata"]["source"] == "ui_wish"

    # 5. /bio triggers on-demand (Bio)-Feedback check-in AK- A2UI form
    r_bio = await execute_slash_command(env, "/bio")
    assert r_bio is not None and r_bio.ok
    assert str(r_bio.data["ask_id"]).startswith("AK-")
    bio_ask = await asks.get_ask(r_bio.data["ask_id"])
    assert bio_ask is not None and bio_ask["ui_surface"]["surface_id"] == "biofeedback-checkin"

    # 6. /friction [on|off]
    r_fr0 = await execute_slash_command(env, "/friction")
    assert r_fr0 is not None and r_fr0.ok and "`OFF`" in r_fr0.reply
    r_fr_on = await execute_slash_command(env, "/friction on")
    assert r_fr_on is not None and r_fr_on.ok and cfg.chat.friction_capture_enabled is True
    r_fr_off = await execute_slash_command(env, "/friction off")
    assert r_fr_off is not None and r_fr_off.ok and cfg.chat.friction_capture_enabled is False

    # Unverified agent caller gets forbidden on /friction on and /wish
    env_unverified = SlashCommandEnv(
        config=cfg, db=db, approvals=approvals, asks=asks, surface="tty", principal_verified=False
    )
    r_forbid_fr = await execute_slash_command(env_unverified, "/friction on")
    assert r_forbid_fr is not None and r_forbid_fr.forbidden is True
    r_forbid_wish = await execute_slash_command(env_unverified, "/wish test")
    assert r_forbid_wish is not None and r_forbid_wish.forbidden is True

    await approvals.stop()
    await informs.stop()


def test_deterministic_selection_and_revision_parsers() -> None:
    """Verify 0-LLM `1,2,4 <optional note>` and `adjust|extend|replan: <feedback>` grammars."""
    opts = ["Alpha", "Beta", "Gamma", "Delta"]

    assert parse_selection_reply(
        "1,2,4 keep backhatch strictly loopback-only", opts, allow_multiple=True
    ) == (
        [0, 1, 3],
        ["Alpha", "Beta", "Delta"],
        "keep backhatch strictly loopback-only",
    )
    assert parse_selection_reply("2 3 also verify mobile", opts, allow_multiple=True) == (
        [1, 2],
        ["Beta", "Gamma"],
        "also verify mobile",
    )
    assert parse_selection_reply("1", opts, allow_multiple=False) == ([0], ["Alpha"], None)
    assert parse_selection_reply("1,2", opts, allow_multiple=False) is None
    assert parse_selection_reply("9 out of range", opts, allow_multiple=True) is None
    assert parse_selection_reply("just chatting normally", opts, allow_multiple=True) is None

    assert parse_revision_reply("adjust: also assert local-inference health") == (
        "adjust",
        "also assert local-inference health",
    )
    assert parse_revision_reply("REPLAN: split into two phases") == (
        "replan",
        "split into two phases",
    )
    assert parse_revision_reply("not a revision") is None


@pytest.mark.asyncio
async def test_signal_companion_reactions_read_receipts_selection_and_xxx_stop(
    tmp_path: Path,
) -> None:
    """End-to-end Signal companion: ✓✓ read receipts, reactions, 1,2,4 parser, adjust:, and xxx purge-stop."""
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        attachments_dir=tmp_path / "att",
        board=BoardConfig(local_work_root=tmp_path / "lw", cloud_work_root=tmp_path / "cw"),
    )
    db = _UnifiedInMemoryDb()
    ch = _SignalStubChannel()
    bus = UiEventBus()
    pres = PrincipalPresenceState(cfg.presence, db=db)
    att = AttachmentStore(cfg, cast(Any, db))
    desktop = _FakeDesktopBridge()

    approvals = ApprovalService(cfg, cast(Any, db), ch, event_bus=bus)
    asks = AskService(cfg, cast(Any, db), ch, event_bus=bus)
    informs = InformService(
        cfg, cast(Any, db), ch, att, pres, desktop_bridge=cast(Any, desktop), event_bus=bus
    )
    board = BoardService(cfg, cast(Any, db), informs=informs, channel=ch, event_bus=bus)
    media = MediaPipeline(cfg, None)

    class _ChatStub:
        state = "active"
        is_active = True
        is_busy = False
        last_inbound_envelope_ts = None
        last_assistant_turn_id = None

        def __init__(self) -> None:
            self.turns: list[str] = []
            self.aborted = False

        def status(self) -> dict[str, Any]:
            return {"name": "principal-chat", "state": "active", "active": True, "busy": False}

        async def handle_turn(self, turn: Any) -> str:
            self.turns.append(turn.text)
            return f"Reply to {turn.text[:20]}"

        async def abort(self) -> bool:
            self.aborted = True
            return True

        async def steer(self, text: str, attachments: Any = None) -> bool:
            del text, attachments
            return False

        async def follow_up(self, text: str, attachments: Any = None) -> bool:
            del text, attachments
            return False

        async def start(self) -> None:
            return None

        async def stop(self) -> None:
            return None

        async def close_session(self, reason: str = "manual") -> dict[str, Any]:
            return {"closed": True, "reason": reason}

        async def reset_session(self) -> dict[str, Any]:
            return {"reset": True}

        def note_outbound_reply(self, text: str, *, source: str = "mypai-mcp") -> bool:
            del text, source
            return False

    chat_stub = _ChatStub()
    router = InboundRouter(
        cfg,
        cast(Any, db),
        ch,
        approvals,
        media,
        StubWorkflowTrigger(),
        cast(Any, chat_stub),
        asks=asks,
        informs=informs,
        presence=pres,
        board=board,
        event_bus=bus,
    )

    try:
        # 1. ✓✓ Read receipt (type="READ") marks inform read & cancels unread_timeout escalation
        ev_rr = parse_signal_envelope(
            {
                "envelope": {
                    "sourceUuid": OWNER,
                    "timestamp": 7000,
                    "receiptMessage": {"type": "READ", "timestamps": [6001]},
                }
            },
            owner_uuid=OWNER,
        )
        assert (
            ev_rr is not None
            and ev_rr.event_kind == "read_receipt"
            and ev_rr.read_timestamps == [6001]
        )

        inf_timeout = await informs.create_inform(
            title="Timeout Notice",
            body="Escalate if unread",
            urgency="normal",
            target_channel="messenger",
            unread_timeout_seconds=60,
            on_unread_timeout="escalate_messenger",
            source="omp",
        )
        inf_refs = await db.list_message_refs(
            "inform", inf_timeout["inform_id"], channel="messenger"
        )
        inf_ts = int(inf_refs[0]["external_id"])
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=inf_ts + 5,
                event_kind="read_receipt",
                read_timestamps=[inf_ts],
            )
        )
        inf_after = await informs.get_inform(inf_timeout["inform_id"])
        assert inf_after is not None and inf_after["read_at"] is not None
        assert await informs.reap_unread_timeouts() == []

        # 2. 👀 silent mark-read on IN- (no inform_ack fold pill)
        inf_eyes = await informs.create_inform(
            title="Quiet Notice",
            body="FYI",
            urgency="normal",
            target_channel="messenger",
            source="omp",
        )
        eyes_ts = int(
            (await db.list_message_refs("inform", inf_eyes["inform_id"], channel="messenger"))[0][
                "external_id"
            ]
        )
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=eyes_ts + 1,
                event_kind="reaction",
                reaction_emoji="👀",
                reaction_target_ts=eyes_ts,
            )
        )
        inf_eyes_after = await informs.get_inform(inf_eyes["inform_id"])
        assert inf_eyes_after is not None and inf_eyes_after["read_at"] is not None
        assert not any(t["ref_entity_id"] == inf_eyes["inform_id"] for t in db.chat_turns)

        # 3. 👎 on AP- sends 1-line note prompt; text reply resolves as denied with note
        ap_deny = await approvals.create_approval(
            source="omp", title="Drop cache", summary="Purge all", deliver=True
        )
        ap_deny_ts = int(ap_deny["sent_ts"])
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=ap_deny_ts + 1,
                event_kind="reaction",
                reaction_emoji="👎",
                reaction_target_ts=ap_deny_ts,
            )
        )
        assert ch.sent[-1]["text"] == DENY_NOTE_PROMPT
        ap_deny_pending = await approvals.get_approval(ap_deny["id"])
        assert ap_deny_pending is not None and ap_deny_pending["status"] == "pending"

        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=ap_deny_ts + 2,
                event_kind="message",
                text="Keep hot KV entries",
            )
        )
        denied_row = await approvals.get_approval(ap_deny["id"])
        assert denied_row is not None and denied_row["status"] == "denied"
        assert denied_row["note"] == "Keep hot KV entries"

        # 4. 1️⃣–4️⃣ single-select reaction on AK- -> resolves immediately + ✅ reaction-ack
        ask_single = await asks.create_ask(
            source="omp",
            question="Pick lane?",
            options=["Local", "Cloud"],
            allow_multiple=False,
            deliver=True,
        )
        ask_single_ts = int(ask_single["sent_ts"])
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=ask_single_ts + 1,
                event_kind="reaction",
                reaction_emoji="2️⃣",
                reaction_target_ts=ask_single_ts,
            )
        )
        ans_single = await asks.get_ask(ask_single["id"])
        assert ans_single is not None and ans_single["status"] == "answered"
        assert ans_single["selected_options"] == ["Cloud"]
        assert ("✅", ask_single_ts) in ch.reactions

        # 5. Deterministic multi-select `1,2,4 <note>` swipe-reply -> ✅ ack + 2-line confirmation + ↩️ edit
        ask_multi = await asks.create_ask(
            source="omp",
            question="Select checks?",
            options=["Lint", "Types", "Docs", "Loopback"],
            allow_multiple=True,
            deliver=True,
        )
        ask_multi_ts = int(ask_multi["sent_ts"])
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=ask_multi_ts + 2,
                event_kind="message",
                text="1,2,4 keep backhatch strictly loopback-only",
                quote_target_ts=ask_multi_ts,
            )
        )
        ans_multi = await asks.get_ask(ask_multi["id"])
        assert ans_multi is not None and ans_multi["status"] == "answered"
        assert ans_multi["selected_options"] == ["Lint", "Types", "Loopback"]
        assert "React ↩️ within 2m to edit" in ch.sent[-1]["text"]
        confirm_ts = ch.sent[-1]["ts"]
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=confirm_ts + 1,
                event_kind="reaction",
                reaction_emoji="↩️",
                reaction_target_ts=confirm_ts,
            )
        )
        assert "Editing" in ch.sent[-1]["text"]

        # 6. Board card reactions: 🔍 attaches plan/diff, ⏸️ parks, direct `adjust:` swipe-reply revises in 1 step
        card = await board.create_card(
            BoardCardCreateRequest(
                title="Harden proxy", description="Check loopback", status="backlog"
            ),
            actor="principal",
        )
        work_root = board.resolve_work_root("private_required", card["id"])
        (work_root / "plans").mkdir(parents=True, exist_ok=True)
        (work_root / "evidence").mkdir(parents=True, exist_ok=True)
        plan_file = work_root / "plans" / "PL-test.json"
        plan_file.write_text(json.dumps({"summary": "Plan details here"}), encoding="utf-8")
        diff_png = work_root / "evidence" / "diff.png"
        diff_png.write_bytes(b"\x89PNG\r\n\x1a\n")
        diff_html = work_root / "evidence" / "diff.html"
        diff_html.write_text("<html>diff</html>", encoding="utf-8")
        await db.update_board_card(
            card["id"],
            {"status": "review", "plan_id": "PL-test", "metadata": {"plan_path": str(plan_file)}},
        )
        await db.save_message_ref(
            channel="messenger", external_id="8800", target_kind="board_card", target_id=card["id"]
        )

        # 🔍 attaches plan + diff.png + diff.html
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=8801,
                event_kind="reaction",
                reaction_emoji="🔍",
                reaction_target_ts=8800,
            )
        )
        inspect_atts = ch.sent[-1].get("attachments") or []
        assert str(plan_file) in inspect_atts
        assert str(diff_png) in inspect_atts
        assert str(diff_html) in inspect_atts

        # Direct swipe-reply `adjust: ...` files revision in 1 step
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=8802,
                event_kind="message",
                text="adjust: also assert local-inference health",
                quote_target_ts=8800,
            )
        )
        revised_card = await board.get_card(card["id"])
        assert revised_card is not None and revised_card["revision_count"] == 1
        assert revised_card["status"] == "planned"

        # ⏸️ parks card
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=8803,
                event_kind="reaction",
                reaction_emoji="⏸️",
                reaction_target_ts=8800,
            )
        )
        assert (await board.get_card(card["id"]))["status"] == "parked"

        # 7. 📌 on chat_turn saves to Work Board ideas; ❓ elaborates; 👍 approves attached draft
        turn_id = await db.insert_chat_turn(
            session_id="s1",
            source_channel="signal",
            role="assistant",
            content="Draft proposal: add automated retry metrics to router.",
        )
        await db.save_message_ref(
            channel="messenger", external_id="8900", target_kind="chat_turn", target_id=str(turn_id)
        )
        cards_before = len(await board.list_cards())
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=8901,
                event_kind="reaction",
                reaction_emoji="📌",
                reaction_target_ts=8900,
            )
        )
        cards_after = await board.list_cards()
        assert len(cards_after) == cards_before + 1
        pinned = [c for c in cards_after if (c.get("metadata") or {}).get("origin") == "signal:pin"]
        assert len(pinned) == 1
        assert pinned[0]["status"] == "ideas"

        # 8. Priority-0 `xxx` aborts chat, cancels attachment grace, purges queue, replies exact phrase
        assert not hasattr(router, "_coalesce_texts")
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id=OWNER,
                envelope_ts=9001,
                event_kind="message",
                text="xxx",
            )
        )
        assert chat_stub.aborted is True
        assert ch.purged_count == 1
        assert ch.sent[-1]["text"] == EMERGENCY_STOP_REPLY
    finally:
        await router.stop()
        await approvals.stop()
        await informs.stop()


@pytest.mark.asyncio
async def test_signal_channel_purge_queue_drains_pending_items() -> None:
    """SignalChannel.purge_queue() immediately drains queued sends without hanging callers."""
    cfg = GatewayConfig(signal_owner_uuid=OWNER, signal_account="+43123456789")
    ch = SignalChannel(cfg, None, lambda _ev: asyncio.sleep(0))
    # Enqueue 2 items WITHOUT starting outbound worker so they stay pending in _queue
    t1 = asyncio.create_task(ch.send_message("pending 1"))
    t2 = asyncio.create_task(ch.send_message("pending 2"))
    await asyncio.sleep(0.01)
    assert ch._queue.qsize() == 2

    purged = ch.purge_queue()
    assert purged == 2
    assert ch._queue.empty()
    r1, r2 = await asyncio.gather(t1, t2)
    assert r1.deduplicated is True and r1.sent_ts is None
    assert r2.deduplicated is True and r2.sent_ts is None
    await ch.stop()


@pytest.mark.asyncio
async def test_signal_editable_working_progress_banner_for_long_turns(tmp_path: Path) -> None:
    """M22 Zero-Wait Choreography: 0ms typing, minimal ⏳ at 3s, ⏳ Thinking… at 8s (no 'Working…')."""
    cfg = GatewayConfig(
        signal_owner_uuid=OWNER, chat_typing_delay_seconds=0.0, chat_typing_interval_seconds=1.0
    )
    ch = _SignalStubChannel()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    ctrl = PrincipalChatController(cfg, None, ch, session_config=spec)
    ctrl._signal_progress_delay_seconds = 0.04
    ctrl._signal_thinking_delay_seconds = 0.09
    try:
        await ctrl._start_typing_loop()
        assert ch.typing_calls == [True]
        await asyncio.sleep(0.01)
        # < 3s delay: typing sent, zero progress messages
        assert ch.sent == []
        # >= 3s delay: single minimal editable ⏳ bubble (no "Working…" text)
        await asyncio.sleep(0.05)
        assert len(ch.sent) == 1
        assert ch.sent[0]["text"] == "⏳"
        assert ch.sent[0]["no_urgent"] is True
        # >= 8s delay (extended reasoning without tool call): in-place edit -> ⏳ Thinking…
        await asyncio.sleep(0.06)
        assert len(ch.sent) == 2
        assert ch.sent[1]["text"] == "⏳ Thinking…"
        assert ch.sent[1]["edit_timestamp"] == ch.sent[0]["ts"]
        prog_ts = ctrl.pop_signal_progress_ts()
        assert prog_ts == ch.sent[0]["ts"]
        await ctrl._stop_typing_loop()
    finally:
        await ctrl.stop()


def test_morning_evening_dags_and_principal_chat_legacy_deletion() -> None:
    """Validate migrated morning-brief/evening-review DAGs and mandatory principal-chat deletion."""
    for dag_name, expected_topic in (
        ("morning-brief.yaml", "morning-brief"),
        ("evening-review.yaml", "evening-review"),
    ):
        dag_path = REPO_ROOT / "config" / "workflows" / "dags" / dag_name
        raw = dag_path.read_text(encoding="utf-8")
        doc = yaml.safe_load(raw)
        assert isinstance(doc, dict)
        assert "mypai chat starter" in raw
        assert f"--topic {expected_topic}" in raw
        assert "--preferred-if-unsure signal" in raw
        assert "--inactivity-threshold 7200" in raw
        assert "urllib.request" not in raw
        assert "/v1/chat/turns" not in raw

    # Mandatory legacy deletion of principal-chat CLI
    assert not (REPO_ROOT / "bin" / "principal-chat").exists()
    assert not (REPO_ROOT / "src" / "mypai" / "cli" / "principal_chat.py").exists()
    assert not (REPO_ROOT / "tests" / "unit" / "test_principal_chat_cli.py").exists()
