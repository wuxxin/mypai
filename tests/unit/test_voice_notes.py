"""Hermetic unit tests for Milestone 23 6-Channel AudioIntentRouter, GatewayLlmRunner
multi-intent routing, 0-LLM fast-path, CHANNEL_POLICY invariants, HTTP endpoints,
and Signal Channel 5 / Device Channel 4 InboundRouter integration.
"""

from __future__ import annotations

import asyncio
import json
from datetime import timezone
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.biofeedback import BioFeedbackSnapshotReader
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.config import BioFeedbackConfig, GatewayConfig
from mypai.gateway.gateway_llm import GatewayLlmRunner
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.live_calls import LiveCallRegistry
from mypai.gateway.media import MediaPipeline
from mypai.gateway.schemas import VoiceNoteIngestRequest
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.voice_notes import (
    CHANNEL_POLICY,
    AudioIntentRouter,
    VoiceNoteRouter,
    match_deterministic_fast_path,
    parse_audio_intents,
    parse_voice_note_classification,
    resolve_channel_hint,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


def _intent_json(*intents: dict[str, Any]) -> str:
    normalized = []
    for item in intents:
        normalized.append(
            {
                "project_hint": None,
                "biofeedback": None,
                **item,
            }
        )
    return json.dumps({"intents": normalized})


class _StubBoard:
    def __init__(self) -> None:
        self.created: list[tuple[Any, str]] = []

    async def create_card(self, req: Any, *, actor: str = "principal") -> dict[str, Any]:
        self.created.append((req, actor))
        return {
            "id": f"WK-0194f000-0000-7000-8000-00000000000{len(self.created)}",
            "title": req.title,
            "privacy_scope": req.privacy_scope,
            "status": req.status,
            "source": req.source,
            "metadata": dict(req.metadata),
        }


class _StubInforms:
    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []

    async def create_inform(self, **kwargs: Any) -> dict[str, Any]:
        inf_id = f"IN-0194f000-0000-7000-8000-00000000000{len(self.items) + 1}"
        self.items.append({"inform_id": inf_id, **kwargs})
        return {"inform_id": inf_id}


class _StubSessions:
    def __init__(self, *, available: tuple[str, ...] = ("lifeos-ops", "principal-chat")) -> None:
        self._available = set(available)
        self.sent: list[dict[str, Any]] = []

    def get(self, name: str) -> object | None:
        return object() if name in self._available else None

    async def send_session(
        self,
        name: str,
        *,
        message: str,
        mode: str = "prompt",
        wait_reply: bool = True,
    ) -> dict[str, Any]:
        self.sent.append({"name": name, "message": message, "mode": mode, "wait_reply": wait_reply})
        return {"ok": True}


class _StubChat:
    def __init__(self) -> None:
        self.is_active = False
        self.is_busy = False
        self.turns: list[ChatTurnInput] = []
        self.follow_ups: list[str] = []

    def status(self) -> dict[str, Any]:
        return {"name": "principal-chat", "state": "idle", "active": self.is_active}

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        self.turns.append(turn)
        return None

    async def follow_up(self, text: str, attachments: Any = None) -> bool:
        del attachments
        self.follow_ups.append(text)
        return True

    async def steer(self, text: str, attachments: Any = None) -> bool:
        del text, attachments
        return False


class _StubDesktopBridge:
    def __init__(self) -> None:
        self.banners: list[dict[str, Any]] = []

    async def show_banner(
        self,
        text: str,
        *,
        title: str = "",
        level: str = "info",
        duration_ms: int = 4000,
        source: str = "voice_note",
    ) -> dict[str, Any]:
        entry = {
            "text": text,
            "title": title,
            "level": level,
            "duration_ms": duration_ms,
            "source": source,
        }
        self.banners.append(entry)
        return {"ok": True}


class _StubDb:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.ui_sessions: dict[str, dict[str, Any]] = {}
        self.telemetry_rows: list[dict[str, Any]] = []

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        self.events.append(kwargs)
        return len(self.events)

    async def upsert_turn_telemetry(self, **kwargs: Any) -> dict[str, Any]:
        self.telemetry_rows.append(dict(kwargs))
        return dict(kwargs)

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

    async def delete_ui_session(self, session_hash: str) -> None:
        self.ui_sessions.pop(session_hash, None)


class _StubChannel:
    name = "signal"

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.reactions: list[tuple[str, int]] = []

    async def send_message(self, text: str, **_kwargs: Any) -> OutboundResult:
        self.sent.append(text)
        return OutboundResult(channel="signal", sent_ts=1700000001000)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions.append((emoji, target_ts))

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        if attachment.local_path and attachment.local_path.is_file():
            return attachment.local_path.read_bytes()
        return b"RIFF-mock-audio"


class _StubApprovals:
    async def get_pending_by_sent_ts(self, _ts: int) -> dict[str, Any] | None:
        return None

    async def list_active_pending(self) -> list[dict[str, Any]]:
        return []


class _StubWorkflows:
    async def list_workflows(self) -> str:
        return ""


def _mock_router(payload_fn: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        base_url="http://127.0.0.1:21080/v1/",
        transport=httpx.MockTransport(payload_fn),
    )


def test_channel_policy_declarative_table_and_resolution_invariants() -> None:
    """Assert exact 6-channel policy flags and strict validation on unknown channel_hint."""
    assert set(CHANNEL_POLICY.keys()) == {
        "desktop_dictate",
        "desktop_voice_note",
        "desktop_live_voice",
        "device_audionotes",
        "signal_voice_note",
        "passive_coach",
    }

    # Ch. 1: paste-only, zero side-effects, zero LLM routing
    p1 = CHANNEL_POLICY["desktop_dictate"]
    assert p1.allow_side_effects is False
    assert p1.allow_llm_routing is False
    assert p1.emit_bauchbinde is False
    assert p1.emit_signal_reply is False
    assert p1.pop_console_on_chat is False

    # Ch. 2: desktop voice note
    p2 = CHANNEL_POLICY["desktop_voice_note"]
    assert p2.allow_side_effects is True
    assert p2.emit_bauchbinde is True
    assert p2.emit_signal_reply is False
    assert p2.pop_console_on_chat is True
    assert p2.quiet_ledger_only is False
    assert p2.allow_llm_routing is True

    # Ch. 3: desktop live voice (M24 seam)
    p3 = CHANNEL_POLICY["desktop_live_voice"]
    assert p3.allow_side_effects is True
    assert p3.emit_bauchbinde is True
    assert p3.pop_console_on_chat is True
    assert p3.emit_signal_reply is False

    # Ch. 4: device audionotes -> structurally impossible to emit Bauchbinde or Signal spam
    p4 = CHANNEL_POLICY["device_audionotes"]
    assert p4.allow_side_effects is True
    assert p4.quiet_ledger_only is True
    assert p4.emit_bauchbinde is False
    assert p4.emit_signal_reply is False
    assert p4.pop_console_on_chat is False

    # Ch. 5: signal voice note
    p5 = CHANNEL_POLICY["signal_voice_note"]
    assert p5.allow_side_effects is True
    assert p5.emit_bauchbinde is False
    assert p5.emit_signal_reply is True
    assert p5.pop_console_on_chat is False
    assert p5.require_explicit_cue_for_filing is True

    # Ch. 6: passive coach -> NEVER silent writes
    p6 = CHANNEL_POLICY["passive_coach"]
    assert p6.allow_side_effects is False
    assert p6.emit_bauchbinde is True
    assert p6.emit_signal_reply is False
    assert p6.pop_console_on_chat is False

    # Resolution & strict validation
    assert resolve_channel_hint("desktop") == "desktop_voice_note"
    assert resolve_channel_hint("signal") == "signal_voice_note"
    assert resolve_channel_hint("syncthing") == "device_audionotes"
    assert (
        resolve_channel_hint("api", metadata={"channel_hint": "passive_coach"}) == "passive_coach"
    )
    with pytest.raises(ValueError, match="Unknown audio channel_hint"):
        resolve_channel_hint("api", channel_hint="nonexistent_channel")


def test_parse_audio_intents_and_classification_fail_closed_on_defects() -> None:
    multi_raw = (
        "```json\n"
        + _intent_json(
            {
                "route": "biofeedback",
                "confidence": "high",
                "title": "Headache",
                "cleaned_body": "Mild headache on forehead",
                "biofeedback": {
                    "mind": None,
                    "body": 2,
                    "regions": ["head"],
                    "note": "headache on forehead",
                    "weight_kg": None,
                    "body_fat_pct": None,
                    "muscle_mass_kg": None,
                },
            },
            {
                "route": "board",
                "confidence": "high",
                "title": "Add dark theme",
                "cleaned_body": "Implement dark theme",
                "project_hint": "mypai",
            },
        )
        + "\n```"
    )
    multi = parse_audio_intents(multi_raw, fallback_transcript="headache and dark theme")
    assert multi.parse_error is None
    assert len(multi.intents) == 2
    assert multi.intents[0].route == "biofeedback"
    assert multi.intents[0].biofeedback is not None and multi.intents[0].biofeedback["body"] == 2
    assert multi.intents[1].route == "board"
    assert multi.intents[1].project_hint == "mypai"

    ok = parse_voice_note_classification(
        '```json\n{"intents":[{"route":"board","confidence":"high","title":"Add dark theme","cleaned_body":"Implement dark theme","project_hint":"mypai","biofeedback":null}]}\n```',
        fallback_transcript="add to work board implement dark theme",
    )
    assert ok.route == "board"
    assert ok.confidence == "high"
    assert ok.title == "Add dark theme"
    assert ok.cleaned_body == "Implement dark theme"
    assert ok.project_hint == "mypai"
    assert ok.parse_error is None

    for raw in (
        "",
        "not json",
        "[1, 2, 3]",
        '{"intents":[]}',
        '{"route":"board","confidence":"high","title":"legacy","cleaned_body":"legacy","project_hint":null}',
        '{"intents":[{"route":"delete_all","confidence":"high","title":"x","cleaned_body":"y","project_hint":null,"biofeedback":null}]}',
        '{"intents":[{"route":"board","confidence":"certain","title":"x","cleaned_body":"y","project_hint":null,"biofeedback":null}]}',
    ):
        parsed = parse_voice_note_classification(raw, fallback_transcript="original text")
        assert parsed.route == "chat"
        assert parsed.confidence == "low"
        assert parsed.cleaned_body == "original text"
        assert parsed.parse_error is not None


@pytest.mark.asyncio
async def test_stage1_zero_llm_fast_path_bodyscale_bio_wish_and_board(tmp_path: Path) -> None:
    """Stage 1 handles bodyscale, /bio, /wish, and /board with strictly ZERO LLM calls."""
    llm_calls = 0

    def _fail_if_llm_called(_req: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        llm_calls += 1
        raise AssertionError("Stage 1 fast-path must NEVER invoke GatewayLlmRunner!")

    state_dir = tmp_path / "STATE"
    cfg = GatewayConfig(
        token_admin="tok",
        biofeedback=BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00"),
    )
    board = _StubBoard()
    informs = _StubInforms()
    bridge = _StubDesktopBridge()
    chat = _StubChat()
    db = _StubDb()
    bio_reader = BioFeedbackSnapshotReader(cfg.biofeedback, tz=timezone.utc)

    # Pure unit check of match_deterministic_fast_path
    assert match_deterministic_fast_path("How is the weather today?") is None

    async with _mock_router(_fail_if_llm_called) as http_client:
        vn = AudioIntentRouter(
            cfg,
            board=cast(Any, board),
            informs=cast(Any, informs),
            chat=cast(Any, chat),
            db=cast(Any, db),
            biofeedback=bio_reader,
            desktop_bridge=bridge,
            http_client=http_client,
            prompts_dir=PROMPTS_ROOT,
        )

        # 1. Natural bodyscale reading -> body.jsonl + Bauchbinde, 0 LLM calls
        r_scale = await vn.route_transcript(
            "weight 78.4 fat 14.2 muscle 61.5",
            channel_hint="desktop_voice_note",
        )
        assert r_scale.ok is True
        assert r_scale.fast_path is True
        assert r_scale.route == "biofeedback"
        assert r_scale.auto_filed is True
        assert r_scale.banner_emitted is True
        assert bridge.banners[-1]["source"] == "voice_note"
        assert "78.4 kg" in bridge.banners[-1]["text"]

        # 2. Explicit /bio shorthand -> body.jsonl + Bauchbinde, 0 LLM calls
        r_bio = await vn.route_transcript(
            "/bio +2 b1 neck slept great",
            channel_hint="desktop_voice_note",
        )
        assert r_bio.fast_path is True
        assert r_bio.route == "biofeedback"
        assert r_bio.auto_filed is True

        # 3. Explicit /wish -> non_private Work Board idea + Bauchbinde, 0 LLM calls
        r_wish = await vn.route_transcript(
            "/wish Tighten the Sessions header spacing",
            channel_hint="desktop_voice_note",
        )
        assert r_wish.fast_path is True
        assert r_wish.route == "wish"
        assert r_wish.auto_filed is True
        assert board.created[-1][0].privacy_scope == "non_private"
        assert board.created[-1][0].metadata["origin"] == "ui_wish"

        # 4. Explicit /wish with private path cue -> STILL refused & falls back to chat (0 LLM)
        r_wish_priv = await vn.route_transcript(
            "/wish Fix USER/STATE/current.json parser",
            channel_hint="desktop_voice_note",
        )
        assert r_wish_priv.fast_path is True
        assert r_wish_priv.route == "chat"
        assert r_wish_priv.auto_filed is False
        assert r_wish_priv.pop_console is True
        assert any(ev["event_kind"] == "voice_note_wish_refused" for ev in db.events)

        # 5. Explicit /board -> Work Board idea + Bauchbinde, 0 LLM calls
        r_board = await vn.route_transcript(
            "/board Extract shared audio capture controller",
            channel_hint="desktop_voice_note",
        )
        assert r_board.fast_path is True
        assert r_board.route == "board"
        assert r_board.auto_filed is True
        assert board.created[-1][0].privacy_scope == "private_required"

        assert llm_calls == 0
        lines = (state_dir / "body.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(lines) == 2
        assert json.loads(lines[0])["weight_kg"] == 78.4
        assert json.loads(lines[1])["mind"] == 2 and json.loads(lines[1])["body"] == 1

        await vn.stop()


@pytest.mark.asyncio
async def test_stage2_multi_intent_gateway_llm_runner_telemetry_and_bauchbinde(
    tmp_path: Path,
) -> None:
    """Stage 2 routes via GatewayLlmRunner (CL-* + LiveCallRegistry + numeric DB telemetry)
    and executes multi-intent biofeedback + board + chat cleanly.
    """
    seen_headers: list[dict[str, str]] = []
    seen_bodies: list[dict[str, Any]] = []
    responses = [
        _intent_json(
            {
                "route": "biofeedback",
                "confidence": "high",
                "title": "Forehead headache",
                "cleaned_body": "Pounding headache on forehead",
                "biofeedback": {
                    "mind": None,
                    "body": 3,
                    "regions": ["head"],
                    "note": "pounding headache on forehead",
                    "weight_kg": None,
                    "body_fat_pct": None,
                    "muscle_mass_kg": None,
                },
            },
            {
                "route": "board",
                "confidence": "high",
                "title": "Fix OAuth login timeout",
                "cleaned_body": "Investigate and fix OAuth login timeout on retry.",
                "project_hint": "mypai",
            },
        ),
        _intent_json(
            {
                "route": "biofeedback",
                "confidence": "high",
                "title": "Neck tension",
                "cleaned_body": "Mild neck tension",
                "biofeedback": {
                    "mind": 1,
                    "body": 1,
                    "regions": ["neck"],
                    "note": "mild neck tension",
                    "weight_kg": None,
                    "body_fat_pct": None,
                    "muscle_mass_kg": None,
                },
            },
            {
                "route": "chat",
                "confidence": "high",
                "title": "Check afternoon schedule",
                "cleaned_body": "What meetings do I have this afternoon?",
            },
        ),
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        seen_bodies.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "model": "nanbeige4.3-3b",
                "choices": [{"message": {"content": responses.pop(0)}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 48},
            },
        )

    state_dir = tmp_path / "STATE"
    cfg = GatewayConfig(
        token_admin="tok",
        biofeedback=BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00"),
    )
    board = _StubBoard()
    informs = _StubInforms()
    chat = _StubChat()
    bridge = _StubDesktopBridge()
    db = _StubDb()
    live_calls = LiveCallRegistry()
    gateway_llm = GatewayLlmRunner(cfg, db=cast(Any, db), live_calls=live_calls)
    bio_reader = BioFeedbackSnapshotReader(cfg.biofeedback, tz=timezone.utc)

    async with _mock_router(_handler) as http_client:
        vn = AudioIntentRouter(
            cfg,
            board=cast(Any, board),
            informs=cast(Any, informs),
            chat=cast(Any, chat),
            db=cast(Any, db),
            biofeedback=bio_reader,
            gateway_llm=gateway_llm,
            desktop_bridge=bridge,
            http_client=http_client,
            prompts_dir=PROMPTS_ROOT,
        )

        # 1. Multi-intent: headache (biofeedback) + board card
        r1 = await vn.route_transcript(
            "I have a pounding headache on my forehead, also add a board card to fix OAuth login timeout.",
            channel_hint="desktop_voice_note",
        )
        assert r1.ok is True
        assert r1.fast_path is False
        assert r1.auto_filed is True
        assert r1.call_id is not None and r1.call_id.startswith("CL-")
        assert len(r1.intents) == 2
        assert [i.route for i in r1.intents] == ["biofeedback", "board"]
        assert all(i.auto_filed for i in r1.intents)
        assert len(board.created) == 1
        assert r1.banner_emitted is True
        assert r1.pop_console is False
        assert bridge.banners[-1]["title"] == "Voice Note (2 actions)"
        assert bridge.banners[-1]["source"] == "voice_note"
        assert "Fix OAuth login timeout" in bridge.banners[-1]["text"]

        # Verify llguidance strict json_schema & X-MyPAI-Call-Id propagation + LiveCallRegistry
        assert seen_bodies[0]["response_format"]["type"] == "json_schema"
        assert seen_bodies[0]["response_format"]["json_schema"]["strict"] is True
        assert seen_headers[0]["x-mypai-call-id"] == r1.call_id
        live_entry = live_calls.get(r1.call_id)
        assert live_entry is not None
        assert live_entry["root_session_class"] == "gateway"
        assert live_entry["runner"] == "mypai-gateway"
        assert live_entry["status"] == "done"
        assert live_entry["tokens"]["input"] == 120
        assert live_entry["tokens"]["output"] == 48
        # Verify Postgres telemetry rows are strictly numeric/metadata (no prompt text leaked)
        assert any(
            row["call_id"] == r1.call_id and row["status"] == "done" for row in db.telemetry_rows
        )
        for row in db.telemetry_rows:
            meta = row.get("metadata") or {}
            assert "prompt" not in meta and "text_preview" not in meta

        # 2. Multi-intent: neck tension (biofeedback) + conversational question (chat)
        r2 = await vn.route_transcript(
            "My neck is slightly tense, also what meetings do I have this afternoon?",
            channel_hint="desktop_voice_note",
        )
        await asyncio.sleep(0)
        assert r2.auto_filed is True
        assert r2.banner_emitted is True
        assert r2.pop_console is True
        assert r2.chat_remainder == "What meetings do I have this afternoon?"
        assert len(chat.turns) == 1
        assert chat.turns[0].text == "What meetings do I have this afternoon?"

        # Verify both biofeedback records written to body.jsonl
        bio_lines = (state_dir / "body.jsonl").read_text(encoding="utf-8").strip().splitlines()
        assert len(bio_lines) == 2

        await vn.stop()


@pytest.mark.asyncio
async def test_channel_policy_structural_guards_ch1_ch4_and_ch6(tmp_path: Path) -> None:
    """Explicitly assert Ch. 1 paste-only, Ch. 4 zero Bauchbinde/Signal spam, and Ch. 6 zero silent writes."""
    llm_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal llm_calls
        if request.url.path.endswith("/audio/dictations"):
            return httpx.Response(200, json={"text": "Log board idea: optimize batch sync"})
        llm_calls += 1
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": _intent_json(
                                {
                                    "route": "board",
                                    "confidence": "high",
                                    "title": "Optimize batch sync",
                                    "cleaned_body": "Optimize Syncthing batch sync cadence.",
                                    "project_hint": "mypai",
                                }
                            )
                        }
                    }
                ]
            },
        )

    state_dir = tmp_path / "STATE"
    audio_dir = tmp_path / "audionotes"
    audio_dir.mkdir()
    watch_clip = audio_dir / "watch_memo.wav"
    watch_clip.write_bytes(b"RIFF\x24\x00\x00\x00WAVEfmt ")

    cfg = GatewayConfig(
        token_admin="tok",
        biofeedback=BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00"),
    )
    board = _StubBoard()
    informs = _StubInforms()
    sessions = _StubSessions()
    chat = _StubChat()
    bridge = _StubDesktopBridge()
    channel = _StubChannel()
    bio_reader = BioFeedbackSnapshotReader(cfg.biofeedback, tz=timezone.utc)

    async with _mock_router(_handler) as http_client:
        vn = AudioIntentRouter(
            cfg,
            board=cast(Any, board),
            informs=cast(Any, informs),
            sessions=cast(Any, sessions),
            chat=cast(Any, chat),
            biofeedback=bio_reader,
            desktop_bridge=bridge,
            channel=channel,
            http_client=http_client,
            prompts_dir=PROMPTS_ROOT,
            allowed_audio_roots=[audio_dir],
        )

        # Ch. 1 (desktop_dictate): zero LLM, zero writes, zero banners, zero Signal replies
        r_ch1 = await vn.route_transcript(
            "/bio +2 b1 neck weight 78.4",
            channel_hint="desktop_dictate",
        )
        assert r_ch1.auto_filed is False
        assert r_ch1.banner_emitted is False
        assert r_ch1.signal_reply is None
        assert r_ch1.pop_console is False
        assert llm_calls == 0
        assert not (state_dir / "body.jsonl").exists()
        assert board.created == []
        assert bridge.banners == []
        assert channel.sent == []

        # Ch. 4 (device_audionotes) via process_audio_file: files quietly, ZERO Bauchbinde/Signal/inform spam!
        r_ch4 = await vn.process_audio_file(watch_clip, channel_hint="device_audionotes")
        assert r_ch4.ok is True
        assert r_ch4.channel_hint == "device_audionotes"
        assert r_ch4.route == "board"
        assert r_ch4.auto_filed is True
        assert len(board.created) == 1
        assert r_ch4.banner_emitted is False
        assert r_ch4.signal_reply is None
        assert r_ch4.signal_reply_sent is False
        assert r_ch4.pop_console is False
        assert r_ch4.inform_id is None
        assert bridge.banners == [], "Ch. 4 device_audionotes MUST NEVER trigger show_banner!"
        assert channel.sent == [], "Ch. 4 device_audionotes MUST NEVER emit Signal replies!"
        assert informs.items == [], "Ch. 4 device_audionotes MUST NEVER spam per-item informs!"

        # Ch. 4 fast-path bodyscale also stays 100% quiet (writes body.jsonl only, zero banners/Signal/informs)
        r_ch4_bio = await vn.route_transcript(
            "weight 79.1 fat 14.5",
            channel_hint="device_audionotes",
        )
        assert r_ch4_bio.auto_filed is True
        assert r_ch4_bio.route == "biofeedback"
        assert r_ch4_bio.banner_emitted is False
        assert r_ch4_bio.signal_reply is None
        assert bridge.banners == []
        assert channel.sent == []
        assert informs.items == []

        # Ch. 6 (passive_coach): NEVER writes to body.jsonl, Work Board, lifeos-ops, or chat!
        board_before = len(board.created)
        bio_lines_before = len(
            (state_dir / "body.jsonl").read_text(encoding="utf-8").strip().splitlines()
        )
        # Stage 1 fast-path input under Ch. 6 MUST NOT write
        r_ch6_fast = await vn.route_transcript(
            "/bio +2 b1 neck",
            channel_hint="passive_coach",
        )
        assert r_ch6_fast.auto_filed is False
        assert r_ch6_fast.banner_emitted is True
        assert bridge.banners[-1]["source"] == "voice_note"
        assert bridge.banners[-1]["title"] == "Passive Coach"

        # Stage 2 LLM input under Ch. 6 MUST NOT write to Work Board or chat
        r_ch6_llm = await vn.route_transcript(
            "Maybe optimize the sync pipeline later",
            channel_hint="passive_coach",
        )
        await asyncio.sleep(0)
        assert r_ch6_llm.auto_filed is False
        assert r_ch6_llm.banner_emitted is True
        assert r_ch6_llm.signal_reply is None
        assert r_ch6_llm.pop_console is False
        assert len(board.created) == board_before, (
            "Ch. 6 passive_coach MUST NEVER create board cards!"
        )
        bio_lines_after = len(
            (state_dir / "body.jsonl").read_text(encoding="utf-8").strip().splitlines()
        )
        assert bio_lines_after == bio_lines_before, (
            "Ch. 6 passive_coach MUST NEVER write body.jsonl!"
        )
        assert sessions.sent == [], "Ch. 6 passive_coach MUST NEVER dispatch lifeos-ops!"
        assert chat.turns == [], "Ch. 6 passive_coach MUST NEVER write chat turns!"
        assert channel.sent == [], "Ch. 6 passive_coach MUST NEVER send Signal messages!"

        await vn.stop()


@pytest.mark.asyncio
async def test_voice_note_router_routes_board_wish_note_and_chat_fallback(tmp_path: Path) -> None:
    responses: list[str] = [
        _intent_json(
            {
                "route": "board",
                "confidence": "high",
                "title": "Add column collapse toggle",
                "cleaned_body": "Add independent collapse/expand toggle to Work Board columns.",
                "project_hint": "mypai",
            }
        ),
        _intent_json(
            {
                "route": "wish",
                "confidence": "high",
                "title": "Tighten Sessions usage header",
                "cleaned_body": "Reduce top margin on Sessions usage strip.",
            }
        ),
        _intent_json(
            {
                "route": "wish",
                "confidence": "high",
                "title": "Check ~/agent-private/lifeos/USER/STATE notes",
                "cleaned_body": "Fix reading USER/STATE/current.json",
            }
        ),
        _intent_json(
            {
                "route": "note",
                "confidence": "high",
                "title": "Dentist appointment follow-up",
                "cleaned_body": "Remember to call dentist next Tuesday morning.",
                "project_hint": "personal",
            }
        ),
        _intent_json(
            {
                "route": "board",
                "confidence": "medium",
                "title": "Maybe build something",
                "cleaned_body": "Maybe we could refactor that later.",
            }
        ),
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        assert body["model"] == "tiny"
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": responses.pop(0)}}]},
        )

    cfg = GatewayConfig(token_admin="tok")
    board = _StubBoard()
    informs = _StubInforms()
    sessions = _StubSessions()
    chat = _StubChat()
    db = _StubDb()
    bridge = _StubDesktopBridge()

    async with _mock_router(_handler) as http_client:
        vn = VoiceNoteRouter(
            cfg,
            board=cast(Any, board),
            informs=cast(Any, informs),
            sessions=cast(Any, sessions),
            chat=cast(Any, chat),
            db=cast(Any, db),
            desktop_bridge=bridge,
            http_client=http_client,
            prompts_dir=PROMPTS_ROOT,
        )

        # 1. board -> private_required idea + quiet low inform + Bauchbinde
        res_board = await vn.route_transcript(
            "Add to work board: column collapse", source="desktop"
        )
        assert res_board.route == "board"
        assert res_board.auto_filed is True
        assert res_board.banner_emitted is True
        assert res_board.target_entity_id is not None and res_board.target_entity_id.startswith(
            "WK-"
        )
        assert len(board.created) == 1
        card_req, actor = board.created[0]
        assert actor == "voice-note"
        assert card_req.status == "ideas"
        assert card_req.privacy_scope == "private_required"
        assert informs.items[-1]["urgency"] == "low"
        assert informs.items[-1]["source"] == "voice-note"

        # 2. wish -> Work Board ideas WK-* (privacy_scope="non_private", source="voice") + quiet low inform
        res_wish = await vn.route_transcript(
            "Add to wish queue: tighten header",
            source="desktop",
            metadata={"screenshot_attachment_id": "AT-shot-1"},
        )
        assert res_wish.route == "wish"
        assert res_wish.auto_filed is True
        assert res_wish.target_entity_id is not None and res_wish.target_entity_id.startswith("WK-")
        assert len(board.created) == 2
        wish_req, wish_actor = board.created[1]
        assert wish_actor == "voice-note"
        assert wish_req.status == "ideas"
        assert wish_req.privacy_scope == "non_private"
        assert wish_req.metadata["origin"] == "ui_wish"
        assert wish_req.metadata["source"] == "voice"
        assert wish_req.metadata["attachment_ids"] == ["AT-shot-1"]
        assert informs.items[-1]["urgency"] == "low"

        # 3. wish containing private path cue -> REFUSED, audited, safely falls back to chat
        res_refused = await vn.route_transcript("Add wish for USER/STATE", source="desktop")
        assert res_refused.route == "chat"
        assert res_refused.auto_filed is False
        assert res_refused.pop_console is True
        assert len(board.created) == 2
        assert any(ev["event_kind"] == "voice_note_wish_refused" for ev in db.events)
        await asyncio.sleep(0)
        assert len(chat.turns) == 1

        # 4. note via syncthing (Ch. 4 device_audionotes) -> async lifeos-ops, quiet ledger (NO inform/banner spam!)
        informs_before = len(informs.items)
        banners_before = len(bridge.banners)
        res_note = await vn.route_transcript("Save note: call dentist", source="syncthing")
        assert res_note.route == "note"
        assert res_note.auto_filed is True
        assert res_note.target_entity_id == "session:lifeos-ops"
        assert res_note.channel_hint == "device_audionotes"
        assert res_note.banner_emitted is False
        assert res_note.inform_id is None
        await asyncio.sleep(0)
        assert len(sessions.sent) == 1
        assert sessions.sent[0]["name"] == "lifeos-ops"
        assert sessions.sent[0]["wait_reply"] is False
        assert len(informs.items) == informs_before
        assert len(bridge.banners) == banners_before

        # 5. medium confidence -> falls back safely to chat (never auto-files)
        res_med = await vn.route_transcript("Maybe refactor later", source="syncthing")
        assert res_med.route == "chat"
        assert res_med.auto_filed is False
        await asyncio.sleep(0)
        assert len(chat.turns) == 2

        await vn.stop()


@pytest.mark.asyncio
async def test_voice_note_audio_path_containment_and_dictation(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "inbox"
    allowed_dir.mkdir()
    audio_file = allowed_dir / "memo.wav"
    audio_file.write_bytes(b"RIFF\x00\x00\x00\x00WAVE")

    outside = tmp_path / "secret.wav"
    outside.write_bytes(b"SECRET")
    symlink_in = allowed_dir / "link.wav"
    symlink_in.symlink_to(outside)

    seen_paths: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        if request.url.path.endswith("/audio/dictations"):
            return httpx.Response(200, json={"text": "Add to wish queue: bigger sidebar icons"})
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": _intent_json(
                                {
                                    "route": "wish",
                                    "confidence": "high",
                                    "title": "Bigger sidebar icons",
                                    "cleaned_body": "Make sidebar icons slightly larger.",
                                }
                            )
                        }
                    }
                ]
            },
        )

    cfg = GatewayConfig(token_admin="tok", inbox_dir=allowed_dir)
    board = _StubBoard()
    async with _mock_router(_handler) as http_client:
        vn = VoiceNoteRouter(
            cfg,
            board=cast(Any, board),
            http_client=http_client,
            prompts_dir=PROMPTS_ROOT,
            allowed_audio_roots=[allowed_dir],
        )

        # Outside root and symlink MUST be rejected
        with pytest.raises(PermissionError):
            await vn.ingest(VoiceNoteIngestRequest(audio_path=str(outside), source="api"))
        with pytest.raises(PermissionError):
            await vn.ingest(VoiceNoteIngestRequest(audio_path=str(symlink_in), source="api"))

        # Valid file inside allowed root -> dictates via /v1/audio/dictations -> routes to wish
        res = await vn.ingest(VoiceNoteIngestRequest(audio_path=str(audio_file), source="desktop"))
        assert res.route == "wish"
        assert res.auto_filed is True
        assert any(p.endswith("/audio/dictations") for p in seen_paths)
        assert any(p.endswith("/chat/completions") for p in seen_paths)


def test_http_voice_notes_v1_and_ui_auth_contracts(tmp_path: Path) -> None:
    cfg = GatewayConfig(token_admin="vn-secret", ui_password="ui-secret-password")
    db = _StubDb()
    board = _StubBoard()
    informs = _StubInforms()

    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": _intent_json(
                                {
                                    "route": "wish",
                                    "confidence": "high",
                                    "title": "Align tab padding",
                                    "cleaned_body": "Align tab padding in PIM view.",
                                }
                            )
                        }
                    }
                ]
            },
        )

    http_client = _mock_router(_handler)
    vn_router = VoiceNoteRouter(
        cfg,
        board=cast(Any, board),
        informs=cast(Any, informs),
        http_client=http_client,
        prompts_dir=PROMPTS_ROOT,
    )
    ui_auth = UiAuthManager(db=cast(Any, db), ui_password=cfg.ui_password)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        informs=cast(Any, informs),
        ui_auth=ui_auth,
        probe_external_overview=False,
    )
    app.state.voice_notes = vn_router

    client = TestClient(app)

    # /v1/voice-notes requires Bearer token
    assert client.post("/v1/voice-notes", json={"transcript": "hello"}).status_code == 401
    r_v1 = client.post(
        "/v1/voice-notes",
        headers={"Authorization": "Bearer vn-secret"},
        json={
            "transcript": "Add to wish queue: align tab padding",
            "source": "desktop",
            "metadata": {"channel_hint": "desktop_voice_note"},
        },
    )
    assert r_v1.status_code == 201
    assert r_v1.json()["route"] == "wish"
    assert r_v1.json()["auto_filed"] is True
    assert r_v1.json()["channel_hint"] == "desktop_voice_note"

    # /ui/voice-notes rejects Bearer token (401) and missing CSRF (403)
    assert (
        client.post(
            "/ui/voice-notes",
            headers={"Authorization": "Bearer vn-secret"},
            json={"transcript": "hi"},
        ).status_code
        == 401
    )

    cookie_val, session = asyncio.run(ui_auth.create_session(auth_method="password"))
    client.cookies.set(cfg.ui.cookie_name, cookie_val)
    assert (
        client.post(
            "/ui/voice-notes",
            headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"},
            json={"transcript": "hi"},
        ).status_code
        == 403
    )

    r_ui = client.post(
        "/ui/voice-notes",
        headers={
            "Origin": "http://testserver",
            "Sec-Fetch-Site": "same-origin",
            "X-CSRF-Token": session.csrf_token,
        },
        json={"transcript": "Add to wish queue: align tab padding"},
    )
    assert r_ui.status_code == 201
    assert r_ui.json()["route"] == "wish"


@pytest.mark.asyncio
async def test_inbound_ch4_syncthing_and_ch5_signal_biofeedback_and_mixed_prompt(
    tmp_path: Path,
) -> None:
    """Verify InboundRouter passes channel_hint='device_audionotes' (Ch. 4) and
    channel_hint='signal_voice_note' (Ch. 5), including pure biofeedback fast-path
    and mixed biofeedback + conversational remainder forwarding.
    """
    sub_dir = tmp_path / "inbox" / "voice"
    sub_dir.mkdir(parents=True)
    clips: list[Path] = []
    for idx in range(3):
        p = sub_dir / f"clip_{idx}.ogg"
        p.write_bytes(f"audio-{idx}".encode())
        clips.append(p)

    seen_hints: list[tuple[str, bool]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/audio/dictations"):
            raw_body = request.content.decode("latin-1", errors="ignore")
            for idx in range(3):
                if f"clip_{idx}.ogg" in raw_body:
                    return httpx.Response(200, json={"text": f"Add to work board: task {idx}"})
            if "scale.ogg" in raw_body:
                return httpx.Response(200, json={"text": "weight 78.4 fat 14.2"})
            if "mixed.ogg" in raw_body:
                return httpx.Response(
                    200,
                    json={"text": "My neck hurts level 2, also check my meetings tomorrow"},
                )
            return httpx.Response(200, json={"text": "Hey how is the weather today?"})

        body = json.loads(request.content)
        user_msg = body["messages"][1]["content"]
        cue_only = "signal_explicit_cue_only: true" in user_msg
        if "channel_hint: signal_voice_note" in user_msg:
            seen_hints.append(("signal_voice_note", cue_only))
            if "neck hurts" in user_msg:
                return httpx.Response(
                    200,
                    json={
                        "choices": [
                            {
                                "message": {
                                    "content": _intent_json(
                                        {
                                            "route": "biofeedback",
                                            "confidence": "high",
                                            "title": "Neck pain",
                                            "cleaned_body": "Neck pain level 2",
                                            "biofeedback": {
                                                "mind": None,
                                                "body": 2,
                                                "regions": ["neck"],
                                                "note": "neck hurts",
                                                "weight_kg": None,
                                                "body_fat_pct": None,
                                                "muscle_mass_kg": None,
                                            },
                                        },
                                        {
                                            "route": "chat",
                                            "confidence": "high",
                                            "title": "Tomorrow meetings",
                                            "cleaned_body": "Check my meetings tomorrow",
                                        },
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
                                "content": _intent_json(
                                    {
                                        "route": "chat",
                                        "confidence": "high",
                                        "title": "Weather question",
                                        "cleaned_body": "Hey how is the weather today?",
                                    }
                                )
                            }
                        }
                    ]
                },
            )

        assert "channel_hint: device_audionotes" in user_msg
        seen_hints.append(("device_audionotes", cue_only))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": _intent_json(
                                {
                                    "route": "board",
                                    "confidence": "high",
                                    "title": "Synced task",
                                    "cleaned_body": "Task from mobile Syncthing drop",
                                }
                            )
                        }
                    }
                ]
            },
        )

    state_dir = tmp_path / "STATE"
    cfg = GatewayConfig(
        token_admin="tok",
        inbox_dir=tmp_path / "staged",
        biofeedback=BioFeedbackConfig(enabled=True, state_dir=state_dir, day_start="05:00"),
    )
    board = _StubBoard()
    informs = _StubInforms()
    chat = _StubChat()
    channel = _StubChannel()
    bridge = _StubDesktopBridge()
    db = _StubDb()
    bio_reader = BioFeedbackSnapshotReader(cfg.biofeedback, tz=timezone.utc)

    async with _mock_router(_handler) as http_client:
        media = MediaPipeline(cfg, None, http_client=http_client)
        vn = AudioIntentRouter(
            cfg,
            board=cast(Any, board),
            informs=cast(Any, informs),
            chat=cast(Any, chat),
            db=cast(Any, db),
            biofeedback=bio_reader,
            desktop_bridge=bridge,
            channel=channel,
            http_client=http_client,
            prompts_dir=PROMPTS_ROOT,
        )
        router = InboundRouter(
            cfg,
            cast(Any, db),
            cast(Any, channel),
            cast(Any, _StubApprovals()),
            media,
            cast(Any, _StubWorkflows()),
            cast(Any, chat),
            informs=cast(Any, informs),
            voice_notes=vn,
            biofeedback=bio_reader,
        )

        # 1. Ch. 4 Syncthing 3 audio attachments -> ALL 3 filed quietly (zero Signal/banner/inform spam)
        st_event = InboundEvent(
            channel="syncthing",
            sender_id="syncthing:batch",
            envelope_ts=1700001111000,
            event_kind="file",
            attachments=[
                InboundAttachment(
                    attachment_id=f"st-{idx}",
                    content_type="audio/ogg",
                    filename=clip.name,
                    size_bytes=clip.stat().st_size,
                    local_path=clip,
                )
                for idx, clip in enumerate(clips)
            ],
        )
        await router.handle_event(st_event)
        assert len(board.created) == 3
        assert seen_hints == [("device_audionotes", False)] * 3
        assert channel.sent == []
        assert bridge.banners == []
        assert informs.items == []

        # 2. Ch. 5 Signal pure bodyscale fast-path -> body.jsonl + ✅ confirm, 0 LLM, 0 chat turns
        scale_clip = tmp_path / "scale.ogg"
        scale_clip.write_bytes(b"scale-audio")
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id="owner",
                envelope_ts=1700002000000,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="sig-scale",
                        content_type="audio/ogg",
                        filename="scale.ogg",
                        size_bytes=scale_clip.stat().st_size,
                        local_path=scale_clip,
                    )
                ],
            )
        )
        assert len(seen_hints) == 3  # 0-LLM fast-path did NOT call LLM!
        assert ("✅", 1700002000000) in channel.reactions
        assert any("Scale logged" in msg and msg.startswith("✅") for msg in channel.sent)
        assert len(chat.turns) == 0
        assert bridge.banners == []

        # 3. Ch. 5 Signal mixed prompt -> logs neck pain + ✅ confirm + forwards chat remainder!
        mixed_clip = tmp_path / "mixed.ogg"
        mixed_clip.write_bytes(b"mixed-audio")
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id="owner",
                envelope_ts=1700002100000,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="sig-mixed",
                        content_type="audio/ogg",
                        filename="mixed.ogg",
                        size_bytes=mixed_clip.stat().st_size,
                        local_path=mixed_clip,
                    )
                ],
            )
        )
        await asyncio.sleep(0.05)
        assert seen_hints[-1] == ("signal_voice_note", True)
        assert ("✅", 1700002100000) in channel.reactions
        assert any("Body 2 (neck)" in msg and msg.startswith("✅") for msg in channel.sent)
        assert len(chat.turns) == 1
        assert "check my meetings tomorrow" in chat.turns[0].text.lower()
        assert bridge.banners == []

        # 4. Ch. 5 Signal conversational voice note -> cue-gated to chat
        sig_clip = tmp_path / "sig.ogg"
        sig_clip.write_bytes(b"signal-audio")
        await router.handle_event(
            InboundEvent(
                channel="signal",
                sender_id="owner",
                envelope_ts=1700002222000,
                event_kind="attachment",
                attachments=[
                    InboundAttachment(
                        attachment_id="sig-1",
                        content_type="audio/ogg",
                        filename="sig.ogg",
                        size_bytes=sig_clip.stat().st_size,
                        local_path=sig_clip,
                    )
                ],
            )
        )
        await asyncio.sleep(0.05)

        assert seen_hints[-1] == ("signal_voice_note", True)
        assert ("🎵", 1700002222000) in channel.reactions
        assert len(board.created) == 3
        assert len(chat.turns) == 2
        assert "weather" in chat.turns[1].text.lower()

        bio_records = [
            json.loads(line)
            for line in (state_dir / "body.jsonl").read_text(encoding="utf-8").strip().splitlines()
        ]
        assert len(bio_records) == 2
        assert bio_records[0]["weight_kg"] == 78.4
        assert bio_records[1]["body"] == 2 and bio_records[1]["regions"] == ["neck"]

        await router.stop()
        await vn.stop()


def test_http_voice_notes_rejects_audio_path_and_restricts_runtime_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: HTTP POST /v1/voice-notes refuses audio_path and never exposes desktop-bridge or /tmp."""
    xdg_dir = tmp_path / "xdg"
    bridge_dir = xdg_dir / "mypai" / "desktop-bridge"
    bridge_dir.mkdir(parents=True)
    secret_tok = bridge_dir / "callback.token"
    secret_tok.write_text("bridge-secret-token", encoding="utf-8")

    monkeypatch.setenv("XDG_RUNTIME_DIR", str(xdg_dir))
    cfg = GatewayConfig(
        token_admin="vn-bearer-tok",
        inbox_dir=tmp_path / "sig-inbox",
        attachments_dir=tmp_path / "attachments",
    )
    cfg.syncthing.inbox_dir = tmp_path / "sync-inbox"
    vn = VoiceNoteRouter(
        cfg,
        prompts_dir=PROMPTS_ROOT,
    )
    roots = vn._effective_audio_roots()
    assert not any(secret_tok.resolve().is_relative_to(r) for r in roots)
    with pytest.raises(PermissionError):
        vn._resolve_safe_audio_path(str(secret_tok))

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    roots_unset = vn._effective_audio_roots()
    assert Path("/tmp/mypai") not in roots_unset
    assert Path("/tmp/mypai/dictation") not in roots_unset

    app = create_http_app(
        config=cfg,
        db=cast(Any, _StubDb()),
        channel=cast(Any, _StubChannel()),
        approvals=cast(Any, _StubApprovals()),
        informs=cast(Any, _StubInforms()),
        probe_external_overview=False,
    )
    app.state.voice_notes = vn
    client = TestClient(app)
    resp = client.post(
        "/v1/voice-notes",
        json={"audio_path": str(secret_tok), "source": "api"},
        headers={"Authorization": "Bearer vn-bearer-tok"},
    )
    assert resp.status_code == 400
    assert "audio_path" in resp.json()["error"]
