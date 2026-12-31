"""Offline unit & Postgres integration tests for PrincipalChatController, RRF recall, and M4 routes."""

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
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.chat import PrincipalChatController, _parse_summary_json
from mypai.gateway.chat_memory import (
    build_inform_handoff_prefix,
    resolve_summary_model,
    summarize_transcript_via_router,
)
from mypai.gateway.config import GatewayConfig, NamedSessionConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.events import UiEventBus
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.media import MediaPipeline, StagedAttachment
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.ui_auth import UiAuthManager
from mypai.mcp.peers import _query_gateway_sessions_async
from tests.unit.gateway_stubs import StubWorkflowTrigger

# Opt-in dedicated test DB only — NEVER connect unit tests to the live production
# mypai_gateway DB (where run_migrations() could alter tables under a running gateway).
TEST_DSN = os.environ.get("MYPAI_TEST_POSTGRES_DSN", "").strip()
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

print(json.dumps({"type": "ready", "protocolVersion": 1, "sessionFile": "/tmp/mock-session.jsonl"}), flush=True)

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
                "type": "tool_execution_start",
                "toolCallId": "tc-1",
                "toolName": "mcp__principal_mcp_principal_inform",
            }), flush=True)
            print(json.dumps({
                "type": "tool_execution_end",
                "toolCallId": "tc-1",
                "toolName": "mcp__principal_mcp_principal_inform",
                "isError": False,
            }), flush=True)
            print(json.dumps({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Internal DA monologue"}]},
            }), flush=True)
        elif mode == "stream":
            print(json.dumps({
                "type": "tool_execution_start",
                "toolCallId": "tc-s1",
                "toolName": "read",
                "args": {"path": "/tmp/demo.md"},
            }), flush=True)
            print(json.dumps({
                "type": "tool_execution_end",
                "toolCallId": "tc-s1",
                "toolName": "read",
                "result": {"content": [{"type": "text", "text": "demo contents"}]},
                "isError": False,
            }), flush=True)
            print(json.dumps({
                "type": "message_update",
                "messageId": "m-1",
                "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "Hello "},
            }), flush=True)
            print(json.dumps({
                "type": "message_update",
                "messageId": "m-1",
                "assistantMessageEvent": {"type": "text_delta", "contentIndex": 0, "delta": "world!"},
            }), flush=True)
            print(json.dumps({
                "type": "message_end",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Hello world!"}]},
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
    if not TEST_DSN:
        pytest.skip(
            "Set MYPAI_TEST_POSTGRES_DSN to an isolated test Postgres DB to run live_db tests"
        )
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
    (lifeos_dir / "CONSTITUTION.md").write_text(
        "---\nversion: 10\n---\nBASE_PROMPT", encoding="utf-8"
    )
    prefs_path = lifeos_dir / "USER" / "CONFIG" / "PREFERENCES.md"
    prefs_path.parent.mkdir(parents=True, exist_ok=True)
    prefs_path.write_text("PREFS_PROMPT", encoding="utf-8")
    omp_append = tmp_path / "LIFEOS_OMP_APPEND_SYSTEM.md"
    omp_append.write_text("OMP_APPEND", encoding="utf-8")
    lifeos_cfg = tmp_path / "lifeos-config.yml"
    lifeos_cfg.write_text("advisor:\n  enabled: true\n", encoding="utf-8")

    env = dict(os.environ)
    env["SANDBOX"] = "mypai"
    env["PATH"] = f"{fake_bin}:{env.get('PATH', '')}"
    env["XDG_DATA_HOME"] = str(tmp_path / "xdg_data")
    env["PYTHONPATH"] = str(REPO_ROOT / "src")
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
    assert "<!-- LIFEOS/CONSTITUTION.md -->" in cap["prompt"]
    assert "BASE_PROMPT" in cap["prompt"]
    assert "version: 10" not in cap["prompt"]
    assert "PREFS_PROMPT" in cap["prompt"]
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
    model_idx = cap2["args"].index("--model")
    assert cap2["args"][model_idx + 1] == "test"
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
    ctrl = PrincipalChatController(
        cfg,
        None,
        ch,
        session_config=spec,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "normal"],
    )

    assert ctrl.state == "idle"
    assert ctrl.status()["name"] == "principal-chat"

    # Turn 1: agent calls principal_inform -> handle_turn returns None (no duplicate)
    reply1 = await ctrl.handle_turn(
        ChatTurnInput(
            source_channel="messenger",
            text="Please check status USE_NOTIFY",
            attachments=[
                StagedAttachment(
                    id=None,
                    channel="messenger",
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

    # Turn 2: agent returns normal text -> handle_turn returns Signal-styled Markdown
    reply2 = await ctrl.handle_turn(
        ChatTurnInput(source_channel="messenger", text="Quick question", envelope_ts=1002)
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
    ctrl = PrincipalChatController(
        cfg,
        None,
        ch,
        session_config=spec,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "slow_abort"],
    )

    turn_task = asyncio.create_task(
        ctrl.handle_turn(
            ChatTurnInput(source_channel="messenger", text="Long task", envelope_ts=2001)
        )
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
        unload_on_idle=0.06,
    )
    ctrl_idle = PrincipalChatController(
        cfg_idle,
        None,
        ch,
        session_config=spec_idle,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log2), "normal"],
    )
    await ctrl_idle.handle_turn(ChatTurnInput(source_channel="messenger", text="hi USE_NOTIFY"))
    assert ctrl_idle.state == "active"
    for _ in range(30):
        if ctrl_idle.state == "idle":
            break
        await asyncio.sleep(0.015)
    assert ctrl_idle.state == "idle"
    assert ctrl_idle.status()["lifecycle"] == "idle"
    await ctrl_idle.stop()

    # Unexpected crash resets to idle and publishes chat_error on event_bus WITHOUT buzzing Signal
    rpc_log3 = tmp_path / "rpc_crash.jsonl"
    ch_crash = _FakeChannel()
    crash_bus = UiEventBus()
    ctrl_crash = PrincipalChatController(
        cfg,
        None,
        ch_crash,
        session_config=spec,
        event_bus=crash_bus,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log3), "crash"],
    )
    async with crash_bus.subscribe() as crash_q:
        await ctrl_crash.handle_turn(
            ChatTurnInput(source_channel="messenger", text="trigger crash")
        )
        crash_events = []
        for _ in range(20):
            while not crash_q.empty():
                crash_events.append(crash_q.get_nowait())
            if any(
                ev.topic == "chat" and ev.data.get("type") == "chat_error" for ev in crash_events
            ):
                break
            await asyncio.sleep(0.01)
    assert ctrl_crash.state == "idle"
    assert ctrl_crash.status()["lifecycle"] == "crashed"
    assert ch_crash.sent == []
    assert any(
        ev.topic == "chat"
        and ev.data.get("type") == "chat_error"
        and "restarted" in str(ev.data.get("error", ""))
        for ev in crash_events
    )
    await ctrl_crash.stop()


@pytest.mark.live_db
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
        source_channel="signal",
        role="principal",
        content="Let's plan the Phase 4 rollout",
    )
    await live_db.insert_chat_turn(
        session_id="test:p4-orphan",
        source_channel="signal",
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
    ctrl = PrincipalChatController(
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
        token_admin="tok-p4",
        signal_owner_uuid=OWNER,
        inbox_dir=tmp_path / "inbox",
        omp_daemon_dir=tmp_path / "no-daemon",
    )
    ch = _FakeChannel()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    ctrl = PrincipalChatController(cfg, None, ch, session_config=spec)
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
    ctrl_big = PrincipalChatController(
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
        big_reply = await ctrl_big.handle_turn(
            ChatTurnInput(source_channel="messenger", text="big")
        )
        assert big_reply is not None and len(big_reply) >= 128 * 1024
        assert ctrl_big.is_active is True
    finally:
        await ctrl_big.stop()

    # 2. PromptError dict extracts .message cleanly (P1 regression)
    ctrl_err = PrincipalChatController(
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
        err_reply = await ctrl_err.handle_turn(
            ChatTurnInput(source_channel="messenger", text="boom")
        )
        assert err_reply == "⚠️ **Chat error** · Upstream rate limit"
    finally:
        await ctrl_err.stop()

    # 3. Turn timeout delivers error instead of silently returning None (P1 regression)
    ctrl_to = PrincipalChatController(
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
        to_reply = await ctrl_to.handle_turn(ChatTurnInput(source_channel="messenger", text="slow"))
        assert to_reply is not None and "Timed out" in to_reply
    finally:
        await ctrl_to.stop()

    # 4. SignalChannel.send_typing + send_read_receipt JSON-RPC contract
    typing_reqs: list[tuple[str, str, dict[str, Any]]] = []

    def _sig_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode())
        typing_reqs.append((req.method, req.url.path, body))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": body.get("id", 1), "result": {}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_sig_handler)) as hc:
        sig = SignalChannel(cfg, None, lambda _e: asyncio.sleep(0), http_client=hc)  # type: ignore[arg-type]
        await sig.send_typing(active=True)
        await sig.send_typing(active=False)
        await sig.send_read_receipt(1700001234567)

    assert len(typing_reqs) == 3
    assert typing_reqs[0][0] == "POST" and typing_reqs[0][1] == "/api/v1/rpc"
    assert typing_reqs[0][2]["method"] == "sendTyping"
    assert typing_reqs[0][2]["params"] == {"account": "+491234", "recipient": [OWNER]}
    assert typing_reqs[1][2]["method"] == "sendTyping"
    assert typing_reqs[1][2]["params"] == {
        "account": "+491234",
        "recipient": [OWNER],
        "stop": True,
    }
    assert typing_reqs[2][2]["method"] == "sendReceipt"
    assert typing_reqs[2][2]["params"] == {
        "account": "+491234",
        "recipient": OWNER,
        "targetTimestamp": [1700001234567],
        "type": "read",
    }

    # 5. Zero-Wait typing indicator (M22 Seam 6): sends typing immediately at 0ms and stops on turn end
    ch_fast = _FakeChannel()
    ctrl_fast = PrincipalChatController(
        GatewayConfig(chat_typing_interval_seconds=1.0),
        None,
        ch_fast,
        session_config=spec,
    )
    await ctrl_fast._start_typing_loop()
    assert ch_fast.typing_events == [True]
    await ctrl_fast._stop_typing_loop()
    assert ch_fast.typing_events == [True, False]


class _InMemoryChatDb:
    """Offline fake GatewayDatabase implementing chat turns, summaries, events, and UI sessions."""

    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []
        self.summaries: list[dict[str, Any]] = []
        self.events: list[dict[str, Any]] = []
        self.embedded_turns: dict[int, list[float]] = {}
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self._turn_seq = 0
        self._ev_seq = 0

    async def ping(self) -> bool:
        return True

    async def latest_gateway_event_id(self) -> int:
        return self._ev_seq

    async def prune_expired_gateway_events(self) -> int:
        return 0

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
            "kind": kind,
            "ref_entity_id": ref_entity_id,
            "created_at": datetime.now(timezone.utc),
        }
        self.turns.append(row)
        if embedding is not None:
            self.embedded_turns[self._turn_seq] = embedding
        return self._turn_seq

    async def update_chat_turn_embedding(self, turn_id: int, embedding: list[float]) -> None:
        self.embedded_turns[turn_id] = embedding

    async def list_chat_turns(
        self,
        *,
        limit: int = 50,
        before_id: int | None = None,
        session_id: str | None = None,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        rows = [t for t in self.turns if t["role"] != "system"]
        if before_id is not None:
            rows = [t for t in rows if int(t["id"]) < before_id]
        if session_id:
            rows = [t for t in rows if t["session_id"] == session_id]
        if query and query.strip():
            q = query.strip().lower()
            rows = [t for t in rows if q in str(t["content"]).lower()]
        rows = sorted(rows, key=lambda r: int(r["id"]))
        return rows[-limit:]

    async def fetch_recent_chat_turns(self, *, limit: int = 6) -> list[dict[str, Any]]:
        return await self.list_chat_turns(limit=limit)

    async def fetch_session_turns(self, session_id: str) -> list[dict[str, Any]]:
        return [t for t in self.turns if t["session_id"] == session_id]

    async def hybrid_rrf_recall(
        self,
        query_text: str,
        query_embedding: list[float] | None,
        *,
        summary_limit: int = 3,
        turn_limit: int = 5,
        exclude_session_id: str | None = None,
        rrf_k: int = 60,
    ) -> dict[str, list[dict[str, Any]]]:
        turns = [
            t for t in self.turns if t["session_id"] != exclude_session_id and t["role"] != "system"
        ]
        return {
            "summaries": list(self.summaries[-summary_limit:]),
            "turns": list(turns[-turn_limit:]),
        }

    async def upsert_chat_summary(
        self,
        *,
        session_id: str,
        summary_text: str,
        topics: list[str],
        turn_count: int,
        started_at: Any,
        ended_at: Any,
        embedding: list[float] | None = None,
    ) -> None:
        self.summaries.append(
            {
                "session_id": session_id,
                "summary_text": summary_text,
                "topics": list(topics),
                "turn_count": turn_count,
                "started_at": started_at,
                "ended_at": ended_at,
                "embedding": embedding,
            }
        )

    async def fetch_gateway_events_since(
        self, after_id: int, *, limit: int = 30
    ) -> list[dict[str, Any]]:
        return [e for e in self.events if int(e["id"]) > after_id][:limit]

    async def fetch_gateway_events_window(
        self, *, hours: int, limit: int = 50
    ) -> list[dict[str, Any]]:
        return list(self.events[-limit:])

    async def create_ui_session(
        self,
        *,
        session_hash: str,
        csrf_token: str,
        pw_fingerprint: str,
        auth_method: str,
        expires_at: Any,
    ) -> None:
        self.ui_sessions[session_hash] = {
            "session_hash": session_hash,
            "csrf_token": csrf_token,
            "pw_fingerprint": pw_fingerprint,
            "auth_method": auth_method,
            "expires_at": expires_at,
        }

    async def get_ui_session(self, session_hash: str) -> dict[str, Any] | None:
        return self.ui_sessions.get(session_hash)


class _FakeInformsForChat:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self.items: dict[str, dict[str, Any]] = {str(i["id"]): dict(i) for i in (items or [])}
        self.marked_read: list[tuple[str, str]] = []

    async def list_informs(self, **kwargs: Any) -> list[dict[str, Any]]:
        return list(reversed(list(self.items.values())))

    async def get_inform(self, inform_id: str) -> dict[str, Any] | None:
        return self.items.get(inform_id)

    async def mark_read(
        self,
        inform_id: str,
        *,
        read_channel: str = "ui",
        actor: str | None = None,
        record_presence: bool = True,
        silent: bool = False,
    ) -> dict[str, Any] | None:
        del actor, record_presence, silent
        self.marked_read.append((inform_id, read_channel))
        item = self.items.get(inform_id)
        if item is not None:
            item["read_at"] = datetime.now(timezone.utc).isoformat()
            item["read_channel"] = read_channel
        return item


@pytest.mark.asyncio
async def test_ephemeral_gateway_context_never_persisted_embedded_or_summarized(
    tmp_path: Path,
) -> None:
    """Spec §3G invariant: <gateway-context> is strictly ephemeral across idle restarts."""
    mock_script = tmp_path / "mock_omp.py"
    mock_script.write_text(MOCK_OMP_RPC_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "rpc_ctx.jsonl"

    db = _InMemoryChatDb()
    db.summaries.append(
        {
            "session_id": "prev-seed-sess",
            "summary_text": "- Agreed on Phase 8 M4 chat architecture",
            "topics": ["phase8", "chat"],
        }
    )
    db._ev_seq = 1
    db.events.append(
        {
            "id": 1,
            "event_kind": "router",
            "source": "router",
            "channel": "messenger",
            "summary": "Principal approved AP-cafe (Restart gateway)",
            "payload": {},
            "created_at": datetime.now(timezone.utc),
        }
    )

    informs = _FakeInformsForChat(
        [
            {
                "id": "IN-01960000-0000-7000-8000-00000000aaaa",
                "source": "daily-digest",
                "tier": "info",
                "title": "Morning Digest",
                "body": "3 PRs merged overnight.",
                "delivery_status": "delivered",
                "read_at": None,
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
    )

    embedded_inputs: list[str] = []
    summary_user_inputs: list[str] = []

    def router_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content.decode("utf-8"))
        if req.url.path.endswith("/embeddings"):
            embedded_inputs.append(str(body.get("input") or ""))
            return httpx.Response(200, json={"data": [{"embedding": [0.1, 0.2, 0.3]}]})
        if req.url.path.endswith("/chat/completions"):
            msgs = body.get("messages") or []
            user_msg = next((m["content"] for m in msgs if m.get("role") == "user"), "")
            summary_user_inputs.append(str(user_msg))
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {"summary": "- Clean summary", "topics": ["clean"]}
                                )
                            }
                        }
                    ]
                },
            )
        return httpx.Response(404)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(router_handler))
    cfg = GatewayConfig()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path, unload_on_idle=60.0)
    ctrl = PrincipalChatController(
        cfg,
        cast(Any, db),
        _FakeChannel(),
        session_config=spec,
        http_client=http_client,
        informs=cast(Any, informs),
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "stream"],
    )
    try:
        # Session 1 turn -> close_session (idle unload) -> captures previous_session_id & file
        res1 = await ctrl.submit_surface_turn(text="First turn before idle", source_channel="ui")
        first_sid = res1["session_id"]
        assert first_sid is not None
        closed = await ctrl.close_session(reason="idle")
        assert closed["closed"] is True
        assert closed["summary_saved"] is True
        assert ctrl.previous_session_id == first_sid
        assert ctrl.previous_session_file == "/tmp/mock-session.jsonl"

        # Session 2 turn (idle restart) -> receives <gateway-context> with all 4 sections
        res2 = await ctrl.submit_surface_turn(
            text="Continue after restart", source_channel="terminal"
        )
        assert res2["ok"] is True
        await asyncio.sleep(0.05)

        recorded = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines()]
        prompts = [r["message"] for r in recorded if r.get("type") == "prompt"]
        assert len(prompts) == 2
        restart_prompt = prompts[1]
        assert "<gateway-context>" in restart_prompt
        assert "</gateway-context>" in restart_prompt
        assert "[Recalled past chat session summaries]" in restart_prompt
        assert "Signal session" not in restart_prompt
        assert "[Gateway informs & events (last 24h)]" in restart_prompt
        assert "Morning Digest" in restart_prompt
        assert "Principal approved AP-cafe" in restart_prompt
        assert "[Last turn pair]" in restart_prompt
        assert "First turn before idle" in restart_prompt
        assert "Hello world!" in restart_prompt
        assert f"previous_session_id: {first_sid}" in restart_prompt
        assert "previous_session_file: /tmp/mock-session.jsonl" in restart_prompt

        # Close session 2 to trigger summary of session 2 as well
        await ctrl.close_session(reason="idle")

        # STRICT INVARIANT: <gateway-context> NEVER in DB turns, embeddings, or summary inputs!
        assert len(db.turns) == 4
        for t in db.turns:
            assert "<gateway-context>" not in t["content"]
            assert "previous_session_id" not in t["content"]
        assert embedded_inputs
        for emb_in in embedded_inputs:
            assert "<gateway-context>" not in emb_in
            assert "previous_session_id" not in emb_in
        assert len(summary_user_inputs) == 2
        for sum_in in summary_user_inputs:
            assert "<gateway-context>" not in sum_in
            assert "previous_session_id" not in sum_in
            assert "Morning Digest" not in sum_in
    finally:
        await ctrl.stop()
        await http_client.aclose()


@pytest.mark.asyncio
async def test_multi_surface_routing_sse_events_and_inform_handoff(tmp_path: Path) -> None:
    """UI & terminal turns never buzz Signal; all surfaces stream SSE; inform_id injects & marks read."""
    mock_script = tmp_path / "mock_omp.py"
    mock_script.write_text(MOCK_OMP_RPC_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "rpc_multi.jsonl"

    db = _InMemoryChatDb()
    ch = _FakeChannel()
    bus = UiEventBus()
    presence = PrincipalPresenceState(GatewayConfig().presence)
    inform_id = "IN-01960000-0000-7000-8000-00000000bbbb"
    informs = _FakeInformsForChat(
        [
            {
                "id": inform_id,
                "source": "hybrid-coding",
                "tier": "work_complete",
                "title": "PR #42 Ready",
                "body": "All tests passed on branch feat/m4.",
                "fields": [["Branch", "feat/m4"], ["Tests", "42 passed"]],
                "conversation_seed": {
                    "topic": "PR #42 review",
                    "context_ref": {"pr": 42},
                    "system_hint": "Focus on edge cases.",
                },
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
        ]
    )
    prefix = build_inform_handoff_prefix(informs.items[inform_id])
    assert "<inform-handoff" in prefix
    assert "PR #42 Ready" in prefix
    assert "Focus on edge cases." in prefix

    cfg = GatewayConfig()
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
        informs=cast(Any, informs),
        presence=presence,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "stream"],
    )
    try:
        async with bus.subscribe() as q:
            # 1. UI turn with inform_id handoff -> NEVER sends to Signal, marks inform read, emits SSE
            res_ui = await ctrl.submit_surface_turn(
                text="Walk me through the diff",
                source_channel="ui",
                inform_id=inform_id,
            )
            assert res_ui["ok"] is True
            assert res_ui["source_channel"] == "webui"
            assert res_ui["reply"] == "Hello world!"
            assert ch.sent == []
            assert presence.last_interaction_channel == "desktop"
            assert (inform_id, "webui") in informs.marked_read

            # 2. Quake dropdown / legacy terminal turn -> NEVER sends to Signal
            res_term = await ctrl.submit_surface_turn(
                text="Check status from dropdown",
                source_channel="gnome-webview",
            )
            assert res_term["ok"] is True
            assert res_term["source_channel"] == "gnome-webview"
            assert ch.sent == []
            assert presence.last_interaction_channel == "desktop"

            # 3. Signal (legacy messenger) turn -> DOES send reply over Signal AND publishes SSE
            res_msg = await ctrl.submit_surface_turn(
                text="Reply on Signal please",
                source_channel="messenger",
            )
            assert res_msg["ok"] is True
            assert res_msg["source_channel"] == "signal"
            assert len(ch.sent) == 1
            assert "Hello world!" in ch.sent[0][0]
            assert presence.last_interaction_channel == "messenger"

            events = []
            while not q.empty():
                events.append(q.get_nowait())

        chat_types = [e.data.get("type") for e in events if e.topic == "chat"]
        assert "chat_turn_start" in chat_types
        assert "chat_delta" in chat_types
        assert "chat_tool_status" in chat_types
        assert "chat_turn_done" in chat_types

        deltas = [e.data.get("delta") for e in events if e.data.get("type") == "chat_delta"]
        assert deltas[:2] == ["Hello ", "world!"]

        tool_events = [e.data for e in events if e.data.get("type") == "chat_tool_status"]
        assert tool_events[0]["tool_call_id"] == "tc-s1"
        assert tool_events[0]["status"] == "running"
        assert "/tmp/demo.md" in tool_events[0]["args_preview"]
        assert tool_events[1]["tool_call_id"] == "tc-s1"
        assert tool_events[1]["status"] == "done"
        assert tool_events[1]["result_preview"] == "demo contents"
        assert isinstance(tool_events[1]["duration_ms"], int) and tool_events[1]["duration_ms"] >= 0

        # Verify source_channel tags on persisted DB turns & clean content (no <inform-handoff>)
        channels = [(t["role"], t["source_channel"]) for t in db.turns]
        assert channels == [
            ("principal", "webui"),
            ("assistant", "webui"),
            ("principal", "gnome-webview"),
            ("assistant", "gnome-webview"),
            ("principal", "signal"),
            ("assistant", "signal"),
        ]
        assert all("<inform-handoff" not in t["content"] for t in db.turns)

        recorded = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines()]
        first_prompt = next(r["message"] for r in recorded if r.get("type") == "prompt")
        assert "<inform-handoff" in first_prompt
        assert "All tests passed on branch feat/m4." in first_prompt
    finally:
        await ctrl.stop()
        await offline_http.aclose()


@pytest.mark.asyncio
async def test_chat_http_and_ui_routes_pagination_upload_and_sse_stream(tmp_path: Path) -> None:
    """Verify /v1/chat/{turns,stream} and /ui/chat/{turns,attachments} auth, pagination & uploads."""
    mock_script = tmp_path / "mock_omp.py"
    mock_script.write_text(MOCK_OMP_RPC_SCRIPT, encoding="utf-8")
    rpc_log = tmp_path / "rpc_http.jsonl"

    db = _InMemoryChatDb()
    ch = _FakeChannel()
    bus = UiEventBus()
    cfg = GatewayConfig(
        token_admin="chat-tok",
        ui_password="ui-secret-password",
        attachments_dir=tmp_path / "attachments",
    )
    att_store = AttachmentStore(cfg, None)
    # In-memory index for AttachmentStore.get() when db is None
    stored_records: dict[str, Any] = {}
    orig_store_bytes = att_store.store_bytes

    async def _store_bytes_mem(*args: Any, **kwargs: Any) -> Any:
        rec = await orig_store_bytes(*args, **kwargs)
        stored_records[rec.id] = rec
        return rec

    async def _get_mem(attachment_id: str) -> Any:
        return stored_records.get(attachment_id)

    att_store.store_bytes = _store_bytes_mem  # type: ignore[method-assign]
    att_store.get = _get_mem  # type: ignore[method-assign]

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
        attachments=att_store,
        lifeos_cmd_override=[sys.executable, str(mock_script), str(rpc_log), "stream"],
    )
    ui_auth = UiAuthManager(
        db=cast(Any, db),
        ui_password=cfg.ui_password,
        username=cfg.ui.username,
        session_ttl_seconds=cfg.ui.session_ttl_seconds,
        ticket_ttl_seconds=cfg.ui.ticket_ttl_seconds,
        cookie_name=cfg.ui.cookie_name,
    )
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=ch,
        approvals=cast(Any, ApprovalService(cfg, cast(Any, None), ch)),
        chat=ctrl,
        attachments=att_store,
        event_bus=bus,
        ui_auth=ui_auth,
    )

    bearer = {"Authorization": "Bearer chat-tok"}
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. Bearer auth enforced on /v1/chat/turns
            assert (await client.get("/v1/chat/turns")).status_code == 401

            # 2. POST /v1/chat/turns (terminal) -> persists turns, never buzzes Signal
            r_post = await client.post(
                "/v1/chat/turns",
                headers=bearer,
                json={"text": "Terminal hello", "source_channel": "terminal"},
            )
            assert r_post.status_code == 200
            p_body = r_post.json()
            assert p_body["ok"] is True
            assert p_body["reply"] == "Hello world!"
            assert p_body["source_channel"] == "webui"
            assert p_body["turn_id"] == 1
            assert p_body["assistant_turn_id"] == 2
            assert ch.sent == []

            # 3. GET /v1/chat/turns with pagination & query filter
            r_list = await client.get("/v1/chat/turns?limit=1", headers=bearer)
            assert r_list.status_code == 200
            l_body = r_list.json()
            assert len(l_body["turns"]) == 1
            assert l_body["has_more"] is True
            assert l_body["next_before_id"] == 2

            r_prev = await client.get(
                f"/v1/chat/turns?limit=10&before_id={l_body['next_before_id']}",
                headers=bearer,
            )
            assert len(r_prev.json()["turns"]) == 1
            assert r_prev.json()["turns"][0]["content"] == "Terminal hello"
            assert r_prev.json()["has_more"] is False

            r_q = await client.get("/v1/chat/turns?q=Terminal", headers=bearer)
            assert len(r_q.json()["turns"]) == 1

            # 4. UI cookie auth + CSRF guards on /ui/chat/*
            assert (await client.get("/ui/chat/turns")).status_code == 401

            raw_tok, ui_sess = await ui_auth.create_session(auth_method="password")
            csrf_headers = {
                "X-CSRF-Token": ui_sess.csrf_token,
                "Sec-Fetch-Site": "same-origin",
            }
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
                cookies={cfg.ui.cookie_name: raw_tok},
            ) as ui_client:
                r_ui_list = await ui_client.get("/ui/chat/turns?limit=10")
                assert r_ui_list.status_code == 200
                assert len(r_ui_list.json()["turns"]) == 2

                # Missing CSRF -> 403
                r_no_csrf = await ui_client.post(
                    "/ui/chat/turns",
                    headers={"Sec-Fetch-Site": "same-origin"},
                    json={"text": "No csrf"},
                )
                assert r_no_csrf.status_code == 403

                # Upload attachment via POST /ui/chat/attachments
                r_up = await ui_client.post(
                    "/ui/chat/attachments",
                    headers=csrf_headers,
                    files={"file": ("note.txt", b"hello attachment", "text/plain")},
                )
                assert r_up.status_code == 201
                att_obj = r_up.json()["attachment"]
                assert att_obj["id"].startswith("AT-")
                assert att_obj["owner_kind"] == "upload"
                assert att_obj["source_channel"] == "ui"

                # POST /ui/chat/turns forces source_channel="webui" even if caller tries "messenger"
                r_ui_turn = await ui_client.post(
                    "/ui/chat/turns",
                    headers=csrf_headers,
                    json={
                        "text": "Review uploaded note",
                        "source_channel": "messenger",
                        "attachment_ids": [att_obj["id"]],
                    },
                )
                assert r_ui_turn.status_code == 200
                assert r_ui_turn.json()["source_channel"] == "webui"
                assert ch.sent == []

            # 5. GET /v1/chat/stream filters to "chat" events only (direct ASGI stream check)
            disconnect_ev = asyncio.Event()
            sent_chunks: list[bytes] = []
            response_status: list[int] = []

            async def _asgi_receive() -> dict[str, Any]:
                await disconnect_ev.wait()
                return {"type": "http.disconnect"}

            async def _asgi_send(message: Any) -> None:
                if message["type"] == "http.response.start":
                    response_status.append(int(message["status"]))
                elif message["type"] == "http.response.body":
                    chunk = bytes(message.get("body") or b"")
                    if chunk:
                        sent_chunks.append(chunk)
                        if b"stream-ok" in chunk:
                            disconnect_ev.set()

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": "GET",
                "scheme": "http",
                "path": "/v1/chat/stream",
                "raw_path": b"/v1/chat/stream",
                "query_string": b"",
                "headers": [(b"authorization", b"Bearer chat-tok")],
                "client": ("127.0.0.1", 12345),
                "server": ("127.0.0.1", 22085),
            }

            async def _publish_soon() -> None:
                await asyncio.sleep(0.03)
                bus.publish("presence", {"ignored": True})
                bus.publish(
                    "chat", {"type": "chat_delta", "delta": "stream-ok", "source_channel": "ui"}
                )

            pub_task = asyncio.create_task(_publish_soon())
            await asyncio.wait_for(app(scope, _asgi_receive, _asgi_send), timeout=5.0)
            await pub_task
            joined = b"".join(sent_chunks).decode("utf-8")
            assert response_status == [200]
            assert "event: connected" in joined
            assert "event: chat" in joined
            assert "stream-ok" in joined
            assert "event: presence" not in joined
    finally:
        await ctrl.stop()
        await offline_http.aclose()


@pytest.mark.asyncio
async def test_principal_chat_send_message_non_wedging_and_peer_envelope(tmp_path: Path) -> None:
    """Phase 12 T5: send_message timeout keeps busy=True, injects [peer:<caller>], never wedges."""
    slow_script = tmp_path / "slow_chat_omp.py"
    slow_script.write_text(
        """#!/usr/bin/env python3
import json, sys, time

log_path = sys.argv[1]
print(json.dumps({"type": "ready", "protocolVersion": 1}), flush=True)
for line in sys.stdin:
    if not line.strip():
        continue
    cmd = json.loads(line)
    with open(log_path, "a", encoding="utf-8") as f:
        f.write(json.dumps(cmd) + "\\n")
    if cmd.get("type") == "prompt":
        msg = cmd.get("message", "")
        print(json.dumps({
            "type": "message_update",
            "assistantMessageEvent": {"type": "text_delta", "delta": "thinking..."},
        }), flush=True)
        if "SLOW" in msg:
            time.sleep(0.3)
        print(json.dumps({
            "type": "message_end",
            "message": {"role": "assistant", "content": [{"type": "text", "text": f"chat:{msg}"}]},
        }), flush=True)
        print(json.dumps({"type": "prompt_result", "id": cmd.get("id"), "status": "completed"}), flush=True)
""",
        encoding="utf-8",
    )
    rpc_log = tmp_path / "chat_peer.jsonl"
    presence = PrincipalPresenceState(GatewayConfig().presence)
    presence.record_interaction("messenger")
    cfg = GatewayConfig()
    spec = NamedSessionConfig(name="principal-chat", kind="chat", cwd=tmp_path)
    ctrl = PrincipalChatController(
        cfg,
        None,
        _FakeChannel(),
        session_config=spec,
        presence=presence,
        lifeos_cmd_override=[sys.executable, "-u", str(slow_script), str(rpc_log)],
    )
    try:
        res = await ctrl.send_message(
            "SLOW peer status",
            mode="prompt",
            wait_reply=True,
            timeout_s=0.08,
            sender="9001/antigravity-bridge",
        )
        assert res["status"] == "running"
        assert res["turn_id"].startswith("TN-")
        assert ctrl.is_busy is True
        # Peer dispatch must not overwrite Principal sticky messenger channel with desktop
        assert presence.last_interaction_channel == "messenger"

        turn_id = res["turn_id"]
        done: dict[str, Any] | None = None
        for _ in range(40):
            done = ctrl.get_turn(turn_id)
            if done is not None and done["status"] == "completed":
                break
            await asyncio.sleep(0.03)
        assert done is not None
        assert done["status"] == "completed"
        assert done["text"] == "chat:[peer:9001/antigravity-bridge] SLOW peer status"
        assert ctrl.is_busy is False

        # Subsequent send works cleanly (zero wedge) and never wraps peer prompt in [Principal message]
        res2 = await ctrl.send_message(
            "FAST ping",
            mode="prompt",
            wait_reply=True,
            timeout_s=5.0,
            sender="9001/antigravity-bridge",
        )
        assert res2["status"] == "completed"
        assert res2["text"] == "chat:[peer:9001/antigravity-bridge] FAST ping"

        recorded = [json.loads(ln) for ln in rpc_log.read_text(encoding="utf-8").splitlines()]
        for frame in recorded:
            if frame.get("type") == "prompt":
                assert "[peer:9001/antigravity-bridge]" in frame["message"]
                assert "[Principal message]" not in frame["message"]
    finally:
        await ctrl.stop()


@pytest.mark.asyncio
async def test_chat_memory_summary_uses_tiny_zero_thinking_and_strips_think() -> None:
    """chat_memory.py defaults to cfg.chat.summary_model (tiny) with zero-thinking."""
    seen_payloads: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        payload = json.loads(req.content.decode("utf-8"))
        seen_payloads.append(payload)
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": '<think>internal</think>{"summary": "- Synced", "topics": ["sync"]}'
                        }
                    }
                ]
            },
        )

    cfg = GatewayConfig()
    assert resolve_summary_model(cfg) == "tiny"
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        raw = await summarize_transcript_via_router(cfg, client, "principal: hello\nassistant: hi")
    assert raw is not None
    assert len(seen_payloads) == 1
    assert seen_payloads[0]["model"] == "tiny"
    assert seen_payloads[0]["max_tokens"] == 1024
    assert seen_payloads[0]["reasoning_effort"] == "none"
    assert seen_payloads[0]["reasoning_budget"] == 0
    assert seen_payloads[0]["chat_template_kwargs"] == {"enable_thinking": False}

    summary, topics = _parse_summary_json(raw)
    assert summary == "- Synced"
    assert topics == ["sync"]


@pytest.mark.asyncio
async def test_chat_turn_timeout_surfaces_actionable_delegation_message(tmp_path: Path) -> None:
    """Hitting the interactive chat turn timeout cap surfaces explicit delegation guidance."""
    hanging_script = tmp_path / "hanging_chat_rpc.py"
    hanging_script.write_text(
        """#!/usr/bin/env python3
import json, select, sys
print(json.dumps({"type": "ready", "protocolVersion": 1}), flush=True)
for line in sys.stdin:
    if not line.strip():
        continue
    req = json.loads(line)
    if req.get("type") == "abort":
        print(json.dumps({"type": "aborted"}), flush=True)
        print(json.dumps({"type": "agent_end"}), flush=True)
    elif req.get("type") == "prompt":
        # Stay silent until abort/EOF arrives on stdin instead of blocking stop() for 10s
        select.select([sys.stdin], [], [], 10.0)
""",
        encoding="utf-8",
    )
    hanging_script.chmod(0o755)

    cfg = GatewayConfig(chat_turn_timeout_seconds=0.2)
    spec = NamedSessionConfig(
        name="principal-chat",
        kind="chat",
        enabled=True,
        start="on_demand",
        cwd=tmp_path,
        preamble="test preamble",
        turn_timeout_seconds=0.2,
    )
    ctrl = PrincipalChatController(
        cfg,
        None,
        cast(Any, _FakeChannel()),
        session_config=spec,
        lifeos_cmd_override=[sys.executable, "-u", str(hanging_script)],
    )
    try:
        res = await ctrl.submit_surface_turn(text="run massive job", source_channel="ui")
        assert res["ok"] is False
        assert "dagu_execute" in str(res.get("error") or "")
        assert "board_create" in str(res.get("error") or "")
    finally:
        await ctrl.stop()
