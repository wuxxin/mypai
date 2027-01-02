"""Hermetic unit tests for Phase 19 VoiceNoteRouter, POST /{v1,ui}/voice-notes, and InboundRouter."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.backends import ChatTurnInput
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.media import MediaPipeline
from mypai.gateway.schemas import VoiceNoteIngestRequest
from mypai.gateway.ui_auth import UiAuthManager
from mypai.gateway.voice_notes import VoiceNoteRouter, parse_voice_note_classification

REPO_ROOT = Path(__file__).resolve().parents[2]
PROMPTS_ROOT = REPO_ROOT / "omp" / "agent" / "prompts"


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


class _StubDb:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.ui_sessions: dict[str, dict[str, Any]] = {}

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        self.events.append(kwargs)
        return len(self.events)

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


def test_parse_voice_note_classification_fails_closed_on_defects() -> None:
    ok = parse_voice_note_classification(
        '```json\n{"route":"board","confidence":"high","title":"Add dark theme","cleaned_body":"Implement dark theme","project_hint":"mypai"}\n```',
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
        '{"route":"delete_all","confidence":"high","title":"x","cleaned_body":"y","project_hint":null}',
        '{"route":"board","confidence":"certain","title":"x","cleaned_body":"y","project_hint":null}',
    ):
        parsed = parse_voice_note_classification(raw, fallback_transcript="original text")
        assert parsed.route == "chat"
        assert parsed.confidence == "low"
        assert parsed.cleaned_body == "original text"
        assert parsed.parse_error is not None


@pytest.mark.asyncio
async def test_voice_note_router_routes_board_wish_note_and_chat_fallback(tmp_path: Path) -> None:
    responses: list[dict[str, Any]] = [
        {
            "route": "board",
            "confidence": "high",
            "title": "Add column collapse toggle",
            "cleaned_body": "Add independent collapse/expand toggle to Work Board columns.",
            "project_hint": "mypai",
        },
        {
            "route": "wish",
            "confidence": "high",
            "title": "Tighten Sessions usage header",
            "cleaned_body": "Reduce top margin on Sessions usage strip.",
            "project_hint": None,
        },
        {
            "route": "wish",
            "confidence": "high",
            "title": "Check ~/agent-private/lifeos/USER/STATE notes",
            "cleaned_body": "Fix reading USER/STATE/current.json",
            "project_hint": None,
        },
        {
            "route": "note",
            "confidence": "high",
            "title": "Dentist appointment follow-up",
            "cleaned_body": "Remember to call dentist next Tuesday morning.",
            "project_hint": "personal",
        },
        {
            "route": "board",
            "confidence": "medium",
            "title": "Maybe build something",
            "cleaned_body": "Maybe we could refactor that later.",
            "project_hint": None,
        },
    ]

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        assert body["model"] == "tiny"
        next_obj = responses.pop(0)
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": json.dumps(next_obj)}}]},
        )

    cfg = GatewayConfig(token_admin="tok")
    board = _StubBoard()
    informs = _StubInforms()
    sessions = _StubSessions()
    chat = _StubChat()
    db = _StubDb()

    async with _mock_router(_handler) as http_client:
        vn = VoiceNoteRouter(
            cfg,
            board=cast(Any, board),
            informs=cast(Any, informs),
            sessions=cast(Any, sessions),
            chat=cast(Any, chat),
            db=cast(Any, db),
            http_client=http_client,
            prompts_dir=PROMPTS_ROOT,
        )

        # 1. board -> private_required idea + quiet low inform
        res_board = await vn.route_transcript(
            "Add to work board: column collapse", source="desktop"
        )
        assert res_board.route == "board"
        assert res_board.auto_filed is True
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
        assert len(board.created) == 2  # untouched
        assert any(ev["event_kind"] == "voice_note_wish_refused" for ev in db.events)
        await asyncio.sleep(0)
        assert len(chat.turns) == 1

        # 4. note -> async dispatch to session:lifeos-ops + quiet low inform
        res_note = await vn.route_transcript("Save note: call dentist", source="syncthing")
        assert res_note.route == "note"
        assert res_note.auto_filed is True
        assert res_note.target_entity_id == "session:lifeos-ops"
        await asyncio.sleep(0)
        assert len(sessions.sent) == 1
        assert sessions.sent[0]["name"] == "lifeos-ops"
        assert sessions.sent[0]["wait_reply"] is False
        assert informs.items[-1]["urgency"] == "low"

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
                            "content": json.dumps(
                                {
                                    "route": "wish",
                                    "confidence": "high",
                                    "title": "Bigger sidebar icons",
                                    "cleaned_body": "Make sidebar icons slightly larger.",
                                    "project_hint": None,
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
                            "content": json.dumps(
                                {
                                    "route": "wish",
                                    "confidence": "high",
                                    "title": "Align tab padding",
                                    "cleaned_body": "Align tab padding in PIM view.",
                                    "project_hint": None,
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
        json={"transcript": "Add to wish queue: align tab padding", "source": "desktop"},
    )
    assert r_v1.status_code == 201
    assert r_v1.json()["route"] == "wish"
    assert r_v1.json()["auto_filed"] is True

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
async def test_inbound_syncthing_processes_all_voice_attachments_and_signal_cue_gating(
    tmp_path: Path,
) -> None:
    sub_dir = tmp_path / "inbox" / "voice"
    sub_dir.mkdir(parents=True)
    clips: list[Path] = []
    for idx in range(3):
        p = sub_dir / f"clip_{idx}.ogg"
        p.write_bytes(f"audio-{idx}".encode())
        clips.append(p)

    seen_cue_flags: list[tuple[str, bool]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/audio/dictations"):
            raw_body = request.content.decode("latin-1", errors="ignore")
            for idx in range(3):
                if f"clip_{idx}.ogg" in raw_body:
                    return httpx.Response(200, json={"text": f"Add to work board: task {idx}"})
            return httpx.Response(200, json={"text": "Hey how is the weather today?"})

        body = json.loads(request.content)
        user_msg = body["messages"][1]["content"]
        is_signal = "source: signal" in user_msg
        cue_only = "signal_explicit_cue_only: true" in user_msg
        seen_cue_flags.append(("signal" if is_signal else "syncthing", cue_only))
        if is_signal:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "route": "chat",
                                        "confidence": "high",
                                        "title": "Weather question",
                                        "cleaned_body": "Hey how is the weather today?",
                                        "project_hint": None,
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
                            "content": json.dumps(
                                {
                                    "route": "board",
                                    "confidence": "high",
                                    "title": "Synced task",
                                    "cleaned_body": "Task from mobile Syncthing drop",
                                    "project_hint": None,
                                }
                            )
                        }
                    }
                ]
            },
        )

    cfg = GatewayConfig(token_admin="tok", inbox_dir=tmp_path / "staged")
    board = _StubBoard()
    informs = _StubInforms()
    chat = _StubChat()
    channel = _StubChannel()
    db = _StubDb()

    async with _mock_router(_handler) as http_client:
        media = MediaPipeline(cfg, None, http_client=http_client)
        vn = VoiceNoteRouter(
            cfg,
            board=cast(Any, board),
            informs=cast(Any, informs),
            chat=cast(Any, chat),
            db=cast(Any, db),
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
        )

        # 1. Syncthing event with 3 audio attachments in nested subfolder -> ALL 3 filed to Work Board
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
        assert seen_cue_flags == [("syncthing", False)] * 3

        # 2. Signal voice note -> uses signal_explicit_cue_only=True, normal chat reaches principal-chat
        sig_clip = tmp_path / "sig.ogg"
        sig_clip.write_bytes(b"signal-audio")
        sig_event = InboundEvent(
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
        await router.handle_event(sig_event)
        await asyncio.sleep(0.05)

        assert seen_cue_flags[-1] == ("signal", True)
        assert ("🎵", 1700002222000) in channel.reactions
        assert len(board.created) == 3  # Signal conversational note did NOT create a board card
        assert len(chat.turns) == 1
        assert "weather" in chat.turns[0].text.lower()

        await router.stop()
        await vn.stop()


def test_http_voice_notes_rejects_audio_path_and_restricts_runtime_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """P1 regression: HTTP POST /v1/voice-notes refuses audio_path and never exposes desktop-bridge or /tmp."""
    from starlette.testclient import TestClient

    from mypai.gateway.api import create_http_app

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
        prompts_dir=Path(__file__).resolve().parents[2] / "omp" / "agent" / "prompts",
    )
    # desktop-bridge/callback.token MUST NOT be inside allowed audio roots
    roots = vn._effective_audio_roots()
    assert not any(secret_tok.resolve().is_relative_to(r) for r in roots)
    with pytest.raises(PermissionError):
        vn._resolve_safe_audio_path(str(secret_tok))

    # When XDG_RUNTIME_DIR is unset, /tmp/mypai MUST NOT be added
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    roots_unset = vn._effective_audio_roots()
    assert Path("/tmp/mypai") not in roots_unset
    assert Path("/tmp/mypai/dictation") not in roots_unset

    # HTTP POST /v1/voice-notes MUST reject audio_path with 400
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
