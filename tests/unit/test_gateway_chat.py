"""Offline unit & Postgres integration tests for Phase 4 LifeOSChatController, RRF recall, and MCPs."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import pytest_asyncio

from mypai.gateway.api import create_http_app
from mypai.gateway.approvals import ApprovalService
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.chat import LifeOSChatController, _parse_summary_json
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.media import MediaPipeline, StagedAttachment
from mypai.mcp.peers import (
    ManagedPeerManager,
    OmpMeshClient,
    PeersPolicy,
    _query_gateway_sessions_async,
    create_server,
)
from tests.unit.gateway_stubs import StubWorkflowTrigger

TEST_DSN = "postgresql://mypai@127.0.0.1:5432/mypai_gateway"
REPO_ROOT = Path(__file__).resolve().parents[2]
OWNER = "11111111-2222-3333-4444-555555555555"

# Deterministic mock `omp --mode rpc` script for offline tests
MOCK_OMP_RPC_SCRIPT = """
import json, sys, time

log_path = sys.argv[1]
mode = sys.argv[2] if len(sys.argv) > 2 else "normal"

def record(obj):
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(obj) + "\\n")

print(json.dumps({"type": "ready", "protocolVersion": 1}), flush=True)

for raw in sys.stdin:
    line = raw.strip()
    if not line:
        continue
    cmd = json.loads(line)
    record(cmd)
    ctype = cmd.get("type")
    req_id = cmd.get("id")
    msg = cmd.get("message", "")

    if ctype == "prompt":
        if "Internal maintenance" in msg:
            summary = json.dumps({
                "summary": "- Discussed deployment plan\\n- Confirmed budget",
                "topics": ["deployment", "budget"],
            })
            print(json.dumps({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": summary}]},
            }), flush=True)
            print(json.dumps({"type": "prompt_result", "id": req_id, "status": "completed"}), flush=True)
            continue

        if mode == "slow_abort":
            # Wait for steer / follow_up / abort frames
            for inner in sys.stdin:
                icmd = json.loads(inner.strip())
                record(icmd)
                if icmd.get("type") == "abort":
                    print(json.dumps({"type": "prompt_result", "id": req_id, "status": "aborted"}), flush=True)
                    break
            continue

        if mode == "error_dict":
            print(
                json.dumps({
                    "type": "prompt_result",
                    "id": req_id,
                    "status": "error",
                    "error": {"message": "Upstream rate limit", "retryable": True},
                }),
                flush=True,
            )
            continue

        if mode == "large_frame":
            big = "A" * (128 * 1024)
            print(json.dumps({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": big}]},
            }), flush=True)
            print(json.dumps({"type": "prompt_result", "id": req_id, "status": "completed"}), flush=True)
            continue

        if mode == "crash":
            sys.exit(42)

        if "USE_NOTIFY" in msg:
            print(json.dumps({
                "type": "tool_execution_end",
                "toolCallId": "tc-1",
                "toolName": "mcp__principal_mcp_principal_notify",
                "isError": False,
            }), flush=True)
            print(json.dumps({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Internal DA monologue"}]},
            }), flush=True)
        else:
            print(json.dumps({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "## Fallback Reply\\n- Item 1"}]},
            }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": req_id, "status": "completed"}), flush=True)

record({"event": "eof_clean_exit"})
"""


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.reactions: list[tuple[str, int]] = []
        self.typing_events: list[bool] = []
        self._ts = 7000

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
        idempotency_key: str | None = None,
        text_mode: str = "normal",
    ) -> OutboundResult:
        self._ts += 1
        self.sent.append((text, text_mode))
        return OutboundResult(channel=self.name, sent_ts=self._ts)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        return None

    async def send_typing(self, *, active: bool = True) -> None:
        self.typing_events.append(active)

    async def send_read_receipt(self, target_ts: int) -> None:
        return None

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        self._ts += 1
        return OutboundResult(channel=self.name, sent_ts=self._ts)

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return b""


def _unit_vec(index: int, dims: int = 1024) -> list[float]:
    v = [0.0] * dims
    v[index] = 1.0
    return v


@pytest_asyncio.fixture
async def live_db() -> Any:
    db = GatewayDatabase(TEST_DSN, min_size=1, max_size=4)
    try:
        await db.connect()
    except Exception as exc:
        pytest.skip(f"PostgreSQL mypai_gateway unavailable: {exc}")

    async def _cleanup() -> None:
        await db.pool.execute("DELETE FROM principal_chat_turns WHERE session_id LIKE 'test:p4-%'")
        await db.pool.execute(
            "DELETE FROM principal_chat_summaries WHERE session_id LIKE 'test:p4-%'"
        )
        await db.pool.execute(
            "DELETE FROM principal_chat_turns WHERE session_id = 'gateway' AND content LIKE 'test:p4%'"
        )

    await _cleanup()
    yield db
    await _cleanup()
    await db.close()


def test_lifeos_bin_entrypoint_flags_and_backwards_compat(tmp_path: Path) -> None:
    """Verify bin/lifeos forwards RPC/named-session/quiet/peers-role/prompt flags cleanly."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    capture_file = tmp_path / "omp_capture.json"
    fake_omp = fake_bin / "omp"
    fake_omp.write_text(
        f"""#!{sys.executable}
import json, os, sys
args = sys.argv[1:]
prompt_content = ""
for i, a in enumerate(args):
    if a == "--append-system-prompt" and i + 1 < len(args):
        with open(args[i + 1], encoding="utf-8") as f:
            prompt_content = f.read()
with open({str(capture_file)!r}, "w", encoding="utf-8") as out:
    json.dump({{
        "args": args,
        "OMP_VOICE": os.environ.get("OMP_VOICE"),
        "PEERS_ROLE": os.environ.get("PEERS_ROLE"),
        "prompt": prompt_content,
    }}, out)
""",
        encoding="utf-8",
    )
    fake_omp.chmod(fake_omp.stat().st_mode | stat.S_IEXEC)

    lifeos_dir = tmp_path / "lifeos_dir"
    lifeos_cwd = tmp_path / "lifeos_cwd"
    caller_cwd = tmp_path / "arbitrary_project"
    explicit_cwd = tmp_path / "explicit_project"
    for d in (lifeos_dir, lifeos_cwd, caller_cwd, explicit_cwd):
        d.mkdir()
    (lifeos_cwd / ".mounted").write_text("ok", encoding="utf-8")
    (lifeos_dir / "LIFEOS_SYSTEM_PROMPT.md").write_text("BASE_PROMPT", encoding="utf-8")
    omp_append = tmp_path / "LIFEOS_OMP_APPEND_SYSTEM.md"
    omp_append.write_text("OMP_APPEND", encoding="utf-8")
    lifeos_cfg = tmp_path / "lifeos-config.yml"
    lifeos_cfg.write_text("advisor:\n  enabled: true\n", encoding="utf-8")

    env = dict(os.environ)
    env["SANDBOX"] = "mypai"
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["LIFEOS_DIR"] = str(lifeos_dir)
    env["LIFEOS_CWD"] = str(lifeos_cwd)
    env["LIFEOS_CONFIG_DIR"] = str(lifeos_cwd)
    env["LIFEOS_OMP_APPEND_SYSTEM"] = str(omp_append)
    env["LIFEOS_OMP_CONFIG"] = str(lifeos_cfg)
    env.pop("OMP_VOICE", None)
    env.pop("PEERS_ROLE", None)

    res = subprocess.run(
        [
            str(REPO_ROOT / "bin" / "lifeos"),
            "--rpc",
            "--cwd",
            str(explicit_cwd),
            "--name",
            "principal-chat",
            "--session-id",
            "11111111-2222-3333-4444-555555555555",
            "--quiet",
            "--peers-role",
            "coordinator",
            "--append-prompt-text",
            "SIGNAL_PREAMBLE",
            "--no-title",
        ],
        cwd=str(caller_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert res.returncode == 0
    cap = json.loads(capture_file.read_text(encoding="utf-8"))
    assert cap["args"][:4] == ["--cwd", str(explicit_cwd), "--config", str(lifeos_cfg)]
    assert "--mode=rpc" in cap["args"]
    assert "--agent-name=principal-chat" in cap["args"]
    assert "--session-id=11111111-2222-3333-4444-555555555555" in cap["args"]
    assert "--no-title" in cap["args"]
    assert cap["OMP_VOICE"] == "0"
    assert cap["PEERS_ROLE"] == "coordinator"
    assert "BASE_PROMPT" in cap["prompt"]
    assert "OMP_APPEND" in cap["prompt"]
    assert "SIGNAL_PREAMBLE" in cap["prompt"]

    # Arbitrary caller CWD: defaults --cwd to $PWD while anchoring LifeOS config via --config
    subprocess.run(
        [str(REPO_ROOT / "bin" / "lifeos"), "--model=test"],
        cwd=str(caller_cwd),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    cap2 = json.loads(capture_file.read_text(encoding="utf-8"))
    assert cap2["args"][:4] == ["--cwd", str(caller_cwd), "--config", str(lifeos_cfg)]
    assert "--mode=rpc" not in cap2["args"]
    assert "--model=test" in cap2["args"]
    assert cap2["OMP_VOICE"] is None

    # Missing lifeos-config.yml fails clearly (no silent fallback)
    bad_env = dict(env)
    bad_env["LIFEOS_OMP_CONFIG"] = str(tmp_path / "missing-lifeos-config.yml")
    failed = subprocess.run(
        [str(REPO_ROOT / "bin" / "lifeos")],
        cwd=str(caller_cwd),
        env=bad_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert failed.returncode != 0
    assert "lifeos-config" in failed.stderr.lower() or "config not found" in failed.stderr.lower()


def test_parse_summary_json_handles_fences_and_plaintext() -> None:
    s1, t1 = _parse_summary_json('```json\n{"summary": "- A\\n- B", "topics": ["a", "b"]}\n```')
    assert s1 == "- A\n- B"
    assert t1 == ["a", "b"]

    s2, t2 = _parse_summary_json("- Plain bullet fallback")
    assert s2 == "- Plain bullet fallback"
    assert t2 == []


@pytest.mark.asyncio
async def test_chat_controller_lifecycle_notify_first_fallback_and_images(tmp_path: Path) -> None:
    mock_script = tmp_path / "mock_omp.py"
    mock_script.write_text(MOCK_OMP_RPC_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "rpc.jsonl"

    img_file = tmp_path / "sample.png"
    img_file.write_bytes(b"\x89PNG\r\n\x1a\nfakepng")

    cfg = GatewayConfig(chat_typing_delay_seconds=0.0, chat_typing_interval_seconds=1.0)
    spec = NamedSessionConfig(
        name="principal-chat",
        kind="chat",
        cwd=tmp_path,
        unload_on_idle=60.0,
    )
    ch = _FakeChannel()
    ctrl = LifeOSChatController(
        cfg,
        None,
        ch,
        session_config=spec,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "normal"],
    )

    assert ctrl.state == "idle"
    assert ctrl.status()["name"] == "principal-chat"

    # Turn 1: agent calls principal_notify -> handle_turn returns None (no duplicate)
    reply1 = await ctrl.handle_turn(
        ChatTurnInput(
            channel="signal",
            text="Please check status USE_NOTIFY",
            attachments=[
                StagedAttachment(
                    id=None,
                    channel="signal",
                    envelope_ts=1001,
                    file_path=img_file,
                    mime_type="image/png",
                    size_bytes=img_file.stat().st_size,
                )
            ],
            envelope_ts=1001,
        )
    )
    assert reply1 is None
    assert ctrl.state == "active"
    assert ctrl.status()["turn_count"] == 1
    assert ctrl.last_inbound_envelope_ts == 1001
    assert True in ch.typing_events and ch.typing_events[-1] is False

    # Turn 2: agent forgets principal_notify -> fallback returns Signal-styled Markdown
    reply2 = await ctrl.handle_turn(
        ChatTurnInput(channel="signal", text="Quick question", envelope_ts=1002)
    )
    assert reply2 is not None
    assert "**Fallback Reply**" in reply2
    assert "• Item 1" in reply2

    # Close session -> EOF clean exit back to idle
    closed = await ctrl.close_session(reason="slash-close")
    assert closed["closed"] is True
    assert ctrl.state == "idle"
    assert ctrl.status()["lifecycle"] == "stopped"
    assert ctrl.status()["pid"] is None

    recorded = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines()]
    assert recorded[0]["type"] == "prompt"
    assert len(recorded[0]["images"]) == 1
    assert recorded[0]["images"][0]["mimeType"] == "image/png"
    assert recorded[-1] == {"event": "eof_clean_exit"}
    await ctrl.stop()


@pytest.mark.asyncio
async def test_chat_controller_steer_follow_up_abort_idle_and_crash(tmp_path: Path) -> None:
    mock_script = tmp_path / "mock_omp.py"
    mock_script.write_text(MOCK_OMP_RPC_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "rpc_slow.jsonl"

    cfg = GatewayConfig()
    spec = NamedSessionConfig(
        name="principal-chat",
        kind="chat",
        cwd=tmp_path,
        unload_on_idle=60.0,
    )
    ch = _FakeChannel()
    ctrl = LifeOSChatController(
        cfg,
        None,
        ch,
        session_config=spec,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "slow_abort"],
    )

    turn_task = asyncio.create_task(
        ctrl.handle_turn(ChatTurnInput(channel="signal", text="Long task", envelope_ts=2001))
    )
    for _ in range(50):
        if ctrl.is_busy:
            break
        await asyncio.sleep(0.02)
    assert ctrl.is_busy

    await ctrl.steer("Actually focus on X")
    await ctrl.follow_up("Then summarize")
    assert await ctrl.abort() is True

    reply = await turn_task
    assert reply is None
    assert ctrl.status()["lifecycle"] == "aborted"

    recorded = [json.loads(line) for line in rpc_log.read_text(encoding="utf-8").splitlines()]
    types = [r.get("type") for r in recorded]
    assert "steer" in types
    assert "follow_up" in types
    assert "abort" in types
    await ctrl.stop()

    # Sliding idle timeout closes session automatically
    rpc_log2 = tmp_path / "rpc_idle.jsonl"
    cfg_idle = GatewayConfig()
    spec_idle = NamedSessionConfig(
        name="principal-chat",
        kind="chat",
        cwd=tmp_path,
        unload_on_idle=0.15,
    )
    ctrl_idle = LifeOSChatController(
        cfg_idle,
        None,
        ch,
        session_config=spec_idle,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log2), "normal"],
    )
    await ctrl_idle.handle_turn(ChatTurnInput(channel="signal", text="hi USE_NOTIFY"))
    assert ctrl_idle.state == "active"
    await asyncio.sleep(0.35)
    assert ctrl_idle.state == "idle"
    assert ctrl_idle.status()["lifecycle"] == "idle"
    await ctrl_idle.stop()

    # Unexpected crash resets to idle and notifies Signal
    rpc_log3 = tmp_path / "rpc_crash.jsonl"
    ch_crash = _FakeChannel()
    ctrl_crash = LifeOSChatController(
        cfg,
        None,
        ch_crash,
        session_config=spec,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log3), "crash"],
    )
    await ctrl_crash.handle_turn(ChatTurnInput(channel="signal", text="trigger crash"))
    await asyncio.sleep(0.1)
    assert ctrl_crash.state == "idle"
    assert ctrl_crash.status()["lifecycle"] == "crashed"
    assert any("restarted" in msg for msg, _ in ch_crash.sent)
    await ctrl_crash.stop()


@pytest.mark.asyncio
async def test_postgres_hybrid_rrf_recall_ledger_and_orphan_recovery(
    live_db: GatewayDatabase,
    tmp_path: Path,
) -> None:
    now = datetime.now(timezone.utc)
    # Seed 2 summaries with distinct vectors + German compound words
    await live_db.upsert_chat_summary(
        session_id="test:p4-tax",
        summary_text="- Reviewed Steuererklärung and Krankenversicherung receipts for 2026",
        topics=["tax", "insurance"],
        turn_count=4,
        started_at=now,
        ended_at=now,
        embedding=_unit_vec(10),
    )
    await live_db.upsert_chat_summary(
        session_id="test:p4-gpu",
        summary_text="- Tuned Radeon 7900 XTX VRAM allocation for Strata qwen3.8",
        topics=["gpu", "strata"],
        turn_count=6,
        started_at=now,
        ended_at=now,
        embedding=_unit_vec(20),
    )

    # Hybrid RRF recall (vector + pgroonga)
    res_hybrid = await live_db.hybrid_rrf_recall("Steuererklärung", _unit_vec(10), summary_limit=2)
    assert res_hybrid["summaries"]
    assert res_hybrid["summaries"][0]["session_id"] == "test:p4-tax"

    # Graceful pgroonga-only fallback when query_embedding is None
    res_fts = await live_db.hybrid_rrf_recall("Krankenversicherung", None, summary_limit=2)
    assert res_fts["summaries"]
    assert res_fts["summaries"][0]["session_id"] == "test:p4-tax"

    # Operational gateway events live in dedicated principal_gateway_events with TTL pruning
    wm = await live_db.latest_gateway_event_id()
    ev_id = await live_db.insert_gateway_event(
        event_kind="router",
        source="router",
        channel="signal",
        summary="test:p5 Principal ran `/workflow hybrid-coding` -> Started run",
        payload={"workflow": "hybrid-coding"},
        ttl_seconds=3600,
    )
    unseen = await live_db.fetch_gateway_events_since(wm)
    assert any(e["id"] == ev_id and "hybrid-coding" in e["summary"] for e in unseen)
    assert await live_db.fetch_gateway_events_since(ev_id) == []

    # Expired gateway event is filtered out and pruned cleanly
    exp_id = await live_db.pool.fetchval(
        """
        INSERT INTO principal_gateway_events (event_kind, source, channel, summary, expires_at)
        VALUES ('notify', 'test', 'signal', 'expired-test-event', now() - INTERVAL '1 minute')
        RETURNING id
        """
    )
    assert all(e["id"] != exp_id for e in await live_db.fetch_gateway_events_since(wm))
    pruned = await live_db.prune_expired_gateway_events()
    assert pruned >= 1
    await live_db.pool.execute("DELETE FROM principal_gateway_events WHERE id = $1", ev_id)

    # Orphan crash-recovery reconciliation via mock local-router
    await live_db.insert_chat_turn(
        session_id="test:p4-orphan",
        source_channel="messenger",
        role="principal",
        content="Let's plan the Phase 4 rollout",
    )
    await live_db.insert_chat_turn(
        session_id="test:p4-orphan",
        source_channel="messenger",
        role="assistant",
        content="Sounds good, starting with LifeOSChatController.",
    )

    def router_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/chat/completions"):
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "summary": "- Planned Phase 4 rollout",
                                        "topics": ["phase4"],
                                    }
                                )
                            }
                        }
                    ]
                },
            )
        if req.url.path.endswith("/embeddings"):
            return httpx.Response(200, json={"data": [{"embedding": _unit_vec(30)}]})
        return httpx.Response(404)

    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(router_handler))
    cfg = GatewayConfig()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    ctrl = LifeOSChatController(
        cfg, live_db, _FakeChannel(), session_config=spec, http_client=mock_client
    )
    try:
        # Verify recent turns filter excludes role='system' gateway ledger events
        recent = await live_db.fetch_recent_chat_turns(limit=10)
        assert all(r["role"] != "system" for r in recent)

        # Verify PGroonga query escaping handles unmatched quotes/parens without crashing RRF
        escaped_rrf = await live_db.hybrid_rrf_recall(
            query_text='Krankenkasse "unmatched (paren',
            query_embedding=_unit_vec(10),
        )
        assert isinstance(escaped_rrf["summaries"], list)
        assert isinstance(escaped_rrf["turns"], list)

        recovered = await ctrl.reconcile_orphaned_sessions()
        assert recovered >= 1
        row = await live_db.pool.fetchrow(
            "SELECT summary_text, topics FROM principal_chat_summaries WHERE session_id = $1",
            "test:p4-orphan",
        )
        assert row is not None
        assert "Phase 4 rollout" in row["summary_text"]
        assert "phase4" in row["topics"]
    finally:
        await ctrl.stop()
        await mock_client.aclose()


@pytest.mark.asyncio
async def test_api_reactions_status_zero_llm_and_peers_visibility(tmp_path: Path) -> None:
    cfg = GatewayConfig(
        bearer_token="tok-p4",
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        omp_daemon_dir=tmp_path / "no-daemon",
    )
    ch = _FakeChannel()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    ctrl = LifeOSChatController(cfg, None, ch, session_config=spec)
    ctrl._last_inbound_envelope_ts = 8888

    # Verify strict source attribution + typing keepalive cancellation on own outbound reply
    ctrl._rpc.busy = True
    ctrl._turn_notified = False
    ctrl._turn_notified_texts.clear()
    await ctrl._start_typing_loop()
    assert ctrl._typing_task is not None
    ctrl.note_outbound_reply("Background Dagu alert", source="dagu")
    ctrl.note_outbound_reply("CLI notify", source="principal-mcp")
    assert ctrl._turn_notified is False
    assert ctrl._turn_notified_texts == []
    assert ctrl._typing_task is not None
    ctrl.note_outbound_reply("Actual chat answer", source="principal-chat")
    assert ctrl._turn_notified is True
    assert ctrl._turn_notified_texts == ["Actual chat answer"]
    assert ctrl._typing_task is None
    # Agent-suffixed source (e.g. "principal-chat self-test") is also attributed to this session
    ctrl._turn_notified = False
    ctrl._turn_notified_texts.clear()
    assert ctrl.note_outbound_reply("Tagged reply", source="principal-chat self-test") is True
    assert ctrl._turn_notified is True
    ctrl._rpc.busy = False
    app = create_http_app(
        config=cfg,
        db=cast(Any, None),
        channel=ch,
        approvals=cast(Any, ApprovalService(cfg, cast(Any, None), ch)),
        chat=ctrl,
    )

    headers = {"Authorization": "Bearer tok-p4"}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r1 = await client.post("/v1/reactions", json={"emoji": "⏳"}, headers=headers)
        assert r1.status_code == 200
        assert r1.json() == {"ok": True, "emoji": "⏳", "target_ts": 8888}
        assert ("⏳", 8888) in ch.reactions

        r2 = await client.post(
            "/v1/reactions", json={"emoji": "🔍", "target_ts": 9999}, headers=headers
        )
        assert r2.status_code == 200
        assert ("🔍", 9999) in ch.reactions

    # /status stays 100% 0-LLM (does not wake LifeOSChatController)
    class _EmptyApprovals:
        async def list_active_pending(self) -> list[dict[str, Any]]:
            return []

    router = InboundRouter(
        cfg,
        cast(Any, None),
        ch,
        cast(Any, _EmptyApprovals()),
        MediaPipeline(cfg, None),
        StubWorkflowTrigger(),
        ctrl,
    )
    await router.handle_event(
        InboundEvent(
            channel="signal",
            sender_id=OWNER,
            envelope_ts=9000,
            event_kind="message",
            text="/status",
        )
    )
    assert ctrl.state == "idle"
    assert any("🤖 0(0)/1 | 🔔 0 · 🟡 0 · ❓ 0" in msg for msg, _ in ch.sent)
    await router.stop()

    # peers-mcp:list_peers queries authenticated GET /v1/sessions
    def gw_sessions_handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/v1/sessions"
        assert req.headers.get("authorization") == "Bearer tok-p4"
        return httpx.Response(
            200,
            json={
                "sessions": [
                    {
                        "name": "principal-chat",
                        "kind": "chat",
                        "state": "idle",
                        "lifecycle": "stopped",
                        "active": False,
                        "busy": False,
                        "pid": None,
                        "session_id": None,
                        "turn_count": 0,
                        "idle_remaining_s": None,
                    }
                ],
            },
        )

    reachable, named, auth_err = await _query_gateway_sessions_async(
        "http://127.0.0.1:22085",
        gateway_token="tok-p4",
        transport=httpx.MockTransport(gw_sessions_handler),
    )
    assert reachable is True
    assert auth_err is None
    assert len(named) == 1 and named[0]["name"] == "principal-chat"

    # Full peers-mcp server list_peers exposes unified flat agents[] table
    policy = PeersPolicy.load(role="peer")
    mesh = OmpMeshClient(daemon_dir=tmp_path / "no-daemon")
    server = create_server(
        policy=policy,
        mesh=mesh,
        manager=ManagedPeerManager(),
        gateway_token="tok-p4",
        gateway_transport=httpx.MockTransport(gw_sessions_handler),
        dagu_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"dagRuns": []})),
        pulse_transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"status": "ok"})),
    )
    tools = await server.list_tools()
    assert any(t.name == "list_peers" for t in tools)
    raw_res = await server.call_tool("list_peers", {})
    payload = (
        dict(raw_res.structured_content)
        if getattr(raw_res, "structured_content", None) is not None
        else json.loads(raw_res.content[0].text)
    )
    assert payload["caller"]["role"] == "peer"
    pc_agent = next(a for a in payload["agents"] if a["id"] == "session:principal-chat")
    assert pc_agent["type"] == "headless-harness"
    assert pc_agent["llm"] == "local"
    assert pc_agent["source"] == "session/principal-chat"
    assert pc_agent["status"] == "idle"
    assert pc_agent["actions"] == ["send"]

    # Empty sessions -> [] (no fabricated default); 401 -> auth_error
    ok_empty, empty_named, err_empty = await _query_gateway_sessions_async(
        "http://127.0.0.1:22085",
        gateway_token="tok-p4",
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"sessions": []})),
    )
    assert ok_empty is True and empty_named == [] and err_empty is None

    ok_unauth, unauth_named, err_unauth = await _query_gateway_sessions_async(
        "http://127.0.0.1:22085",
        gateway_token="bad",
        transport=httpx.MockTransport(lambda _r: httpx.Response(401, json={"error": "nope"})),
    )
    assert ok_unauth is True and unauth_named == [] and err_unauth == 401
    await ctrl.stop()


@pytest.mark.asyncio
async def test_rpc_large_frame_prompt_error_dict_timeout_and_typing_http(tmp_path: Path) -> None:
    from mypai.gateway.channels.signal import SignalChannel

    mock_script = tmp_path / "mock_omp.py"
    mock_script.write_text(MOCK_OMP_RPC_SCRIPT, encoding="utf-8")
    cfg = GatewayConfig(
        signal_account="+491234",
        signal_owner_uuid=OWNER,
        signal_rest_token="rest-tok",
        chat_typing_interval_seconds=1.0,
    )
    spec = NamedSessionConfig(
        name="principal-chat",
        kind="chat",
        cwd=tmp_path,
        turn_timeout_seconds=0.2,
    )
    ch = _FakeChannel()

    # 1. >128 KiB NDJSON stdout frame does not crash StreamReader (P0 regression)
    ctrl_big = LifeOSChatController(
        cfg,
        None,
        ch,
        session_config=spec,
        lifeos_cmd_override=[
            sys.executable,
            str(mock_script),
            str(tmp_path / "big.jsonl"),
            "large_frame",
        ],
    )
    try:
        big_reply = await ctrl_big.handle_turn(ChatTurnInput(channel="signal", text="big"))
        assert big_reply is not None and len(big_reply) >= 128 * 1024
        assert ctrl_big.is_active is True
    finally:
        await ctrl_big.stop()

    # 2. PromptError dict extracts .message cleanly (P1 regression)
    ctrl_err = LifeOSChatController(
        cfg,
        None,
        ch,
        session_config=spec,
        lifeos_cmd_override=[
            sys.executable,
            str(mock_script),
            str(tmp_path / "err.jsonl"),
            "error_dict",
        ],
    )
    try:
        err_reply = await ctrl_err.handle_turn(ChatTurnInput(channel="signal", text="boom"))
        assert err_reply == "⚠️ **LifeOS error** · Upstream rate limit"
    finally:
        await ctrl_err.stop()

    # 3. Turn timeout delivers error to Signal instead of silently returning None (P1 regression)
    ctrl_to = LifeOSChatController(
        cfg,
        None,
        ch,
        session_config=spec,
        lifeos_cmd_override=[
            sys.executable,
            str(mock_script),
            str(tmp_path / "to.jsonl"),
            "slow_abort",
        ],
    )
    try:
        to_reply = await ctrl_to.handle_turn(ChatTurnInput(channel="signal", text="slow"))
        assert to_reply is not None and "Timed out" in to_reply
    finally:
        await ctrl_to.stop()

    # 4. SignalChannel.send_typing PUT/DELETE + send_read_receipt POST HTTP contract
    typing_reqs: list[tuple[str, str, dict[str, Any]]] = []

    def _sig_handler(req: httpx.Request) -> httpx.Response:
        typing_reqs.append((req.method, req.url.path, json.loads(req.content.decode())))
        return httpx.Response(204)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_sig_handler)) as hc:
        sig = SignalChannel(cfg, None, lambda _e: asyncio.sleep(0), http_client=hc)  # type: ignore[arg-type]
        await sig.send_typing(active=True)
        await sig.send_typing(active=False)
        await sig.send_read_receipt(1700001234567)

    assert len(typing_reqs) == 3
    assert typing_reqs[0] == ("PUT", "/v1/typing-indicator/+491234", {"recipient": OWNER})
    assert typing_reqs[1] == ("DELETE", "/v1/typing-indicator/+491234", {"recipient": OWNER})
    assert typing_reqs[2] == (
        "POST",
        "/v1/receipts/+491234",
        {"recipient": OWNER, "receipt_type": "read", "timestamp": 1700001234567},
    )

    # 5. Delayed typing indicator: fast turns (<delay) emit no typing PUT/DELETE; slow turns emit True->False
    ch_fast = _FakeChannel()
    ctrl_delay = LifeOSChatController(
        GatewayConfig(chat_typing_delay_seconds=0.08, chat_typing_interval_seconds=1.0),
        None,
        ch_fast,
        session_config=spec,
    )
    await ctrl_delay._start_typing_loop()
    await asyncio.sleep(0.02)
    await ctrl_delay._stop_typing_loop()
    assert ch_fast.typing_events == []

    await ctrl_delay._start_typing_loop()
    await asyncio.sleep(0.12)
    await ctrl_delay._stop_typing_loop()
    assert ch_fast.typing_events == [True, False]
