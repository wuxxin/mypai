"""Phase 6 M4 unit & regression tests: GNOME formatter, gateway TTS, inline vision/reactions, and /system ops."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from starlette.testclient import TestClient

from mypai.desktop.bridge import DesktopBridgeService, create_bridge_app
from mypai.desktop.system_ops import (
    ALLOWED_RESTART_UNITS,
    ALLOWED_UPGRADE_TARGETS,
    SystemOpsManager,
    highlight_sensitive_git_edits,
    normalize_restart_unit,
    normalize_upgrade_target,
)
from mypai.gateway.api import create_http_app
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.channels.signal import SignalChannel
from mypai.gateway.chat import ChatTurnInput, PrincipalChatController
from mypai.gateway.config import GatewayConfig, NamedSessionConfig, SystemOpsConfig
from mypai.gateway.formatting import (
    DESKTOP_BODY_MAX_CHARS,
    DESKTOP_PUNCHLINE_MAX_CHARS,
    DESKTOP_TITLE_MAX_CHARS,
    format_for_desktop,
    resolve_desktop_icon,
    strip_markdown_for_plain,
)
from mypai.gateway.inbound import InboundRouter
from mypai.gateway.informs import InformService
from mypai.gateway.media import MediaPipeline, StagedAttachment
from mypai.gateway.presence import PrincipalPresenceState
from mypai.gateway.routing import DesktopBridgeClient, PrincipalRoutingEngine

# ---------------------------------------------------------------------------
# 1. GNOME two-state notification formatter (format_for_gnome)
# ---------------------------------------------------------------------------


def test_format_for_gnome_strips_markdown_and_escapes_body_only() -> None:
    title, body = format_for_desktop(
        title="**Build & Deploy** <prod>",
        body="## Summary\n**All 42 checks** passed with `0` errors & <no> warnings.\n- Host: arch\n||secret detail||",
        source="dagu:nightly",
    )
    # Title: plain text (no giant Noto Color Emoji), <= 40 chars, NOT XML-escaped
    assert title == "Build & Deploy <prod>"
    assert len(title) <= DESKTOP_TITLE_MAX_CHARS
    assert "&amp;" not in title
    assert "&" in title
    assert "**" not in title
    assert resolve_desktop_icon(icon="✅") == "emblem-ok-symbolic"
    assert resolve_desktop_icon(kind="ask") == "dialog-question-symbolic"
    assert resolve_desktop_icon(high_risk=True) == "dialog-error-symbolic"

    # Body: line 1 <= 60 chars, Markdown stripped, XML-escaped (&, <, >)
    lines = body.splitlines()
    assert len(lines) >= 2
    assert len(lines[0]) <= DESKTOP_PUNCHLINE_MAX_CHARS
    assert "**" not in body
    assert "`" not in body
    assert "||" not in body
    assert "&amp;" in body
    assert "&lt;no&gt;" in body
    assert len(body) <= DESKTOP_BODY_MAX_CHARS + 40  # allow entity expansion


def test_format_for_gnome_single_emoji_and_structured_fields() -> None:
    title, body = format_for_desktop(
        title="🚀 Release v2.0 shipped cleanly to production cluster",
        body="Deployment succeeded in 18s.",
        icon="✅",
        fields={"Env": "prod", "Commit": "abc1234"},
        footer="dagu:deploy",
        high_risk=False,
    )
    assert not title.startswith("✅")
    assert "🚀" not in title
    assert title.startswith("Release v2.0")
    assert len(title) <= DESKTOP_TITLE_MAX_CHARS
    lines = body.splitlines()
    assert lines[0] == "Deployment succeeded in 18s."
    assert "• Env: prod" in lines
    assert "• Commit: abc1234" in lines
    assert "• dagu:deploy" in lines


def test_format_for_gnome_high_risk_and_long_punchline_split() -> None:
    long_line = (
        "This is a very long first sentence that definitely exceeds sixty characters "
        "and should split cleanly onto the details section below."
    )
    title, body = format_for_desktop(
        title="System upgrade: mypai",
        body=long_line,
        kind="approval",
        high_risk=True,
    )
    assert title.startswith("[HIGH] ")
    lines = body.splitlines()
    assert len(lines[0]) <= DESKTOP_PUNCHLINE_MAX_CHARS
    assert len(lines) >= 2
    assert lines[1].startswith("• ")


def test_strip_markdown_for_plain_handles_links_and_details() -> None:
    plain = strip_markdown_for_plain(
        "See [Control Plane](http://127.0.0.1:22085/ui)\n<details><summary>Logs</summary>ok</details>"
    )
    assert "Control Plane (http://127.0.0.1:22085/ui)" in plain
    assert "<details>" not in plain
    assert "Logs" in plain and "ok" in plain


# ---------------------------------------------------------------------------
# 2. Gateway-native TTS (voice_text) & SILENT: ANSWERED INLINE safety net
# ---------------------------------------------------------------------------


class _FakeChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.reactions_added: list[tuple[str, int]] = []
        self.reactions_removed: list[tuple[str, int]] = []
        self._ts = 1000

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
        # Verify attachment files exist at delivery time
        existing = [Path(a).is_file() for a in (attachments or [])]
        self.sent.append(
            {
                "text": text,
                "attachments": list(attachments or []),
                "attachments_exist": existing,
                "text_mode": text_mode,
                "sent_ts": self._ts,
                "edit_timestamp": edit_timestamp,
                "link_preview": link_preview,
                "voice_note": voice_note,
                "view_once": view_once,
                "no_urgent": no_urgent,
            }
        )
        return OutboundResult(channel="signal", sent_ts=self._ts, chunks=1, deduplicated=False)

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions_added.append((emoji, target_ts))

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        self.reactions_removed.append((emoji, target_ts))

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
        self._ts += 1
        return OutboundResult(channel="signal", sent_ts=self._ts, chunks=1, deduplicated=False)

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        if attachment.local_path and attachment.local_path.is_file():
            return attachment.local_path.read_bytes()
        return b"\x89PNG\r\n\x1a\nfakepng"


class _FakeChat:
    state = "idle"
    is_active = False
    is_busy = False
    last_inbound_envelope_ts: int | None = 555

    def __init__(self) -> None:
        self.turns: list[ChatTurnInput] = []
        self.reply_text: str | None = "Looks like a clean diagram."

    def note_outbound_reply(self, text: str, *, source: str = "principal-mcp") -> bool:
        return False

    def status(self) -> dict[str, Any]:
        return {"name": "principal-chat", "state": self.state, "busy": self.is_busy}

    async def handle_turn(self, turn: ChatTurnInput) -> str | None:
        self.turns.append(turn)
        return self.reply_text

    async def steer(self, text: str, *, attachments: list[StagedAttachment] | None = None) -> bool:
        return False


class _FakeDb:
    async def ping(self) -> bool:
        return True

    async def insert_gateway_event(self, **kwargs: Any) -> int:
        return 1


def _build_test_gateway(
    tmp_path: Path,
    *,
    allow_agent_system_ops: bool = False,
    routing: PrincipalRoutingEngine | None = None,
    media: MediaPipeline | None = None,
) -> tuple[TestClient, _FakeChannel, _FakeChat]:
    cfg = GatewayConfig()
    cfg.token_admin = "test-tok"
    cfg.token_coordinator = "coord-tok"
    cfg.inbox_dir = tmp_path / "inbox"
    cfg.attachments_dir = tmp_path / "attachments"
    cfg.system_ops = SystemOpsConfig(allow_agent_requests=allow_agent_system_ops)
    ch = _FakeChannel()
    chat = _FakeChat()
    db = _FakeDb()
    pres = PrincipalPresenceState(cfg.presence)
    store = AttachmentStore(cfg, None)
    informs = InformService(cfg, None, ch, store, pres, media=media)
    app = create_http_app(
        config=cfg,
        db=cast(Any, db),
        channel=ch,
        approvals=AsyncMock(),
        informs=informs,
        attachments=store,
        presence=pres,
        chat=cast(Any, chat),
        routing=routing,
        media=media,
        probe_external_overview=False,
    )
    return TestClient(app), ch, chat


def test_post_informs_voice_only_and_audio_plus_text_with_attachment_store(tmp_path: Path) -> None:
    cfg = GatewayConfig()
    cfg.inbox_dir = tmp_path / "inbox"
    cfg.attachments_dir = tmp_path / "attachments"
    tts_calls: list[dict[str, Any]] = []

    def _tts_handler(request: httpx.Request) -> httpx.Response:
        tts_calls.append({"url": str(request.url), "body": request.read().decode("utf-8")})
        return httpx.Response(200, content=b"ID3fake-mp3-bytes")

    async_http = httpx.AsyncClient(transport=httpx.MockTransport(_tts_handler))
    media = MediaPipeline(cfg, None, http_client=async_http)

    client, ch, _ = _build_test_gateway(tmp_path, media=media)
    headers = {"Authorization": "Bearer test-tok"}

    # 1. Audio-only inform via POST /v1/informs (urgency=normal triggers Signal delivery)
    r1 = client.post(
        "/v1/informs",
        json={"voice_text": "Hello from audio only", "urgency": "normal"},
        headers=headers,
    )
    assert r1.status_code == 201
    assert len(r1.json()["attachment_ids"]) == 1
    assert len(ch.sent) == 1
    assert ch.sent[0]["attachments_exist"] == [True]
    # TTS temp dir cleaned up after ingesting into AttachmentStore
    tts_tmp = cfg.inbox_dir / ".tts-tmp"
    assert not tts_tmp.exists() or list(tts_tmp.iterdir()) == []

    # 2. Atomic audio + text inform
    r2 = client.post(
        "/v1/informs",
        json={
            "body": "Summary caption",
            "voice_text": "Spoken summary",
            "voice": "af_sky",
            "urgency": "normal",
        },
        headers=headers,
    )
    assert r2.status_code == 201
    assert len(ch.sent) == 2
    assert "Summary caption" in ch.sent[1]["text"]
    assert len(ch.sent[1]["attachments"]) == 1
    assert len(tts_calls) == 2


@pytest.mark.asyncio
async def test_chat_controller_silent_answered_inline_safety_net(tmp_path: Path) -> None:
    cfg = GatewayConfig()
    spec = NamedSessionConfig(
        name="principal-chat",
        kind="chat",
        cwd=tmp_path,
    )
    ctrl = PrincipalChatController(cfg, None, _FakeChannel(), session_config=spec)

    async def _fake_dispatch(
        message: str,
        *,
        images: list[dict[str, Any]] | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, Any]:
        return {"status": "ok", "text": "Already delivered via voice.\nSILENT: ANSWERED INLINE"}

    ctrl._rpc.session_id = "test-session"
    ctrl._rpc.ensure_awake = AsyncMock(return_value=False)  # type: ignore[method-assign]
    ctrl._dispatch_prompt_and_wait = _fake_dispatch  # type: ignore[method-assign]

    reply = await ctrl.handle_turn(ChatTurnInput(source_channel="messenger", text="say hi"))
    assert reply is None


# ---------------------------------------------------------------------------
# 3. Inline vision (Signal + Syncthing) & removable 👀 reaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_signal_channel_remove_reaction_uses_jsonrpc() -> None:
    captured: list[tuple[str, str, bytes]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        captured.append((request.method, str(request.url), request.read()))
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": {}})

    cfg = GatewayConfig()
    cfg.signal_account = "+49123456789"
    cfg.signal_owner_uuid = "owner-uuid-1"

    async def _noop_event(_ev: InboundEvent) -> None:
        return None

    ch = SignalChannel(
        cfg,
        None,
        _noop_event,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_handler)),
    )

    await ch.remove_reaction("👀", 999888)
    assert len(captured) == 1
    method, url, body = captured[0]
    assert method == "POST"
    assert url.endswith("/api/v1/rpc")
    rpc = json.loads(body.decode("utf-8"))
    assert rpc["method"] == "sendReaction"
    assert rpc["params"]["account"] == "+49123456789"
    assert rpc["params"]["recipient"] == ["owner-uuid-1"]
    assert rpc["params"]["emoji"] == "👀"
    assert rpc["params"]["targetAuthor"] == "owner-uuid-1"
    assert rpc["params"]["targetTimestamp"] == 999888
    assert rpc["params"]["remove"] is True


def test_post_reactions_remove_true_calls_remove_reaction(tmp_path: Path) -> None:
    client, ch, _ = _build_test_gateway(tmp_path)
    headers = {"Authorization": "Bearer test-tok"}

    r_add = client.post("/v1/reactions", json={"emoji": "👀", "target_ts": 777}, headers=headers)
    assert r_add.status_code == 200
    assert r_add.json() == {"ok": True, "emoji": "👀", "target_ts": 777}
    assert ch.reactions_added == [("👀", 777)]

    r_rm = client.post(
        "/v1/reactions",
        json={"emoji": "👀", "target_ts": 777, "remove": True},
        headers=headers,
    )
    assert r_rm.status_code == 200
    assert r_rm.json()["removed"] is True
    assert ch.reactions_removed == [("👀", 777)]


@pytest.mark.asyncio
async def test_router_vision_adds_and_removes_eyes_for_signal_and_syncthing(tmp_path: Path) -> None:
    cfg = GatewayConfig()
    cfg.inbox_dir = tmp_path / "inbox"
    cfg.coalesce_window_seconds = 0.01
    cfg.coalesce_max_seconds = 0.05

    ch = _FakeChannel()
    chat = _FakeChat()
    media = MediaPipeline(cfg, None)
    router = InboundRouter(
        cfg,
        cast(Any, _FakeDb()),
        ch,
        AsyncMock(),
        media,
        AsyncMock(),
        cast(Any, chat),
    )

    # 1. Signal image turn
    img_path = tmp_path / "photo.png"
    img_path.write_bytes(b"\x89PNG\r\n\x1a\nfake")
    staged = StagedAttachment(
        id=None,
        channel="signal",
        envelope_ts=4200,
        file_path=img_path,
        mime_type="image/png",
        size_bytes=12,
    )
    await router._run_turn_safe(
        ChatTurnInput(
            source_channel="messenger", text="what is this?", attachments=[staged], envelope_ts=4200
        )
    )
    assert ch.reactions_added == [("👀", 4200)]
    assert ch.reactions_removed == [("👀", 4200)]
    assert len(chat.turns) == 1
    assert chat.turns[0].attachments == [staged]

    # 2. Syncthing image drop -> inline vision + removable 👀 on ack bubble
    sync_img = tmp_path / "scan.jpg"
    sync_img.write_bytes(b"\xff\xd8\xff\xe0fakejpeg")
    ev = InboundEvent(
        channel="syncthing",
        sender_id="syncthing:scan.jpg",
        envelope_ts=5000,
        event_kind="file",
        attachments=[
            InboundAttachment(
                attachment_id="syncthing:scan.jpg",
                content_type="image/jpeg",
                filename="scan.jpg",
                size_bytes=sync_img.stat().st_size,
                local_path=sync_img,
            )
        ],
    )
    await router._handle_syncthing_files(ev)
    # Wait for spawned syncthing-vision background task
    for t in list(router._bg_tasks):
        await t

    ack_ts = ch.sent[1]["sent_ts"]  # sent[0] was signal reply, sent[1] is syncthing ack bubble
    assert ("👀", ack_ts) in ch.reactions_added
    assert ("👀", ack_ts) in ch.reactions_removed
    assert len(chat.turns) == 2
    assert chat.turns[1].attachments[0].mime_type == "image/jpeg"


# ---------------------------------------------------------------------------
# 4. Gateway-triggered /system restart & /system upgrade
# ---------------------------------------------------------------------------


def test_system_ops_allowlists_and_git_highlighting() -> None:
    from mypai.desktop.system_ops import UPGRADE_TARGET_PLAN

    assert normalize_restart_unit("mypai-gateway") == "mypai-gateway.service"
    assert normalize_restart_unit("mypai.target") == "mypai.target"
    assert normalize_restart_unit("local-inference.target") == "local-inference.target"
    assert normalize_restart_unit("local-chat-strata") == "local-chat-strata.service"
    assert normalize_restart_unit("local-router") == "local-router.service"
    for unit in (
        "mypai-gateway.service",
        "local-inference.target",
        "local-router.service",
        "local-chat-strata.service",
        "local-embedding.service",
        "local-stt.service",
        "local-tts.service",
        "local-rerank.service",
        "local-image.service",
    ):
        assert unit in ALLOWED_RESTART_UNITS
    with pytest.raises(ValueError):
        normalize_restart_unit("sshd.service")

    assert normalize_upgrade_target(None) == "mypai"
    assert normalize_upgrade_target("local-inference") == "local-inference"
    assert normalize_upgrade_target("ALL") == "all"
    assert "mypai" in ALLOWED_UPGRADE_TARGETS
    assert "local-inference" in ALLOWED_UPGRADE_TARGETS
    assert "local-inference" in UPGRADE_TARGET_PLAN["all"][0]
    assert "local-inference.target" in UPGRADE_TARGET_PLAN["all"][1]
    with pytest.raises(ValueError):
        normalize_upgrade_target("../../etc")

    edits = highlight_sensitive_git_edits(
        [
            " M mypai.yml",
            " M src/mypai/gateway/api.py",
            " M bin/sandbox-ctl",
            "?? config/gateway.yml",
        ]
    )
    assert len(edits) == 3
    assert any("mypai.yml" in e for e in edits)
    assert any("sandbox-ctl" in e for e in edits)
    assert any("gateway.yml" in e for e in edits)


def test_desktop_bridge_system_ops_disabled_by_default() -> None:
    svc = DesktopBridgeService()
    assert svc.system_ops.enabled is False
    client = TestClient(create_bridge_app(svc))

    r1 = client.post("/v1/system/preflight", json={"action": "restart", "target": "mypai-gateway"})
    assert r1.status_code == 403
    r2 = client.post("/v1/system/restart", json={"unit": "mypai-gateway"})
    assert r2.status_code == 403
    r3 = client.post("/v1/system/upgrade", json={"target": "mypai"})
    assert r3.status_code == 403


def test_gateway_agent_system_ops_gating_and_high_risk_approval(tmp_path: Path) -> None:
    # Disabled by default -> 403
    client_off, _, _ = _build_test_gateway(tmp_path, allow_agent_system_ops=False)
    headers = {"Authorization": "Bearer test-tok"}
    r_off = client_off.post("/v1/system/upgrade", json={"target": "mypai"}, headers=headers)
    assert r_off.status_code == 403

    # Enabled, but non-admin role token (even with spoofed X-MyPAI-Peers-Role) -> 403
    client_on, _, _ = _build_test_gateway(tmp_path, allow_agent_system_ops=True)
    r_nonadmin = client_on.post(
        "/v1/system/upgrade",
        json={"target": "mypai"},
        headers={"Authorization": "Bearer coord-tok", "X-MyPAI-Peers-Role": "admin"},
    )
    assert r_nonadmin.status_code == 403


@pytest.mark.asyncio
async def test_routing_request_system_op_creates_high_risk_and_executes_on_approve(
    tmp_path: Path,
) -> None:
    cfg = GatewayConfig()
    presence = PrincipalPresenceState(cfg.presence)
    ch = _FakeChannel()
    approvals = AsyncMock()
    approvals.set_on_resolved = MagicMock()
    approvals.create_approval = AsyncMock(
        return_value={
            "id": "AP-SYS1",
            "title": "System upgrade: mypai",
            "risk": "high",
            "status": "pending",
            "metadata": {
                "system_op": {"action": "upgrade", "target": "mypai"},
            },
        }
    )

    desktop = DesktopBridgeClient(tmp_path / "missing.sock")
    desktop.system_preflight = AsyncMock(  # type: ignore[method-assign]
        return_value=(
            200,
            {
                "ok": True,
                "action": "upgrade",
                "target": "mypai",
                "valid": True,
                "summary": "Upgrade target: mypai\nManifest validation: PASS",
            },
        )
    )
    desktop.system_upgrade = AsyncMock(  # type: ignore[method-assign]
        return_value=(202, {"ok": True, "transient_unit": "mypai-sysop-upgrade-1.service"})
    )
    desktop.send_notification = AsyncMock(return_value=42)  # type: ignore[method-assign]
    desktop.close_notification = AsyncMock(return_value=True)  # type: ignore[method-assign]
    desktop.close_request = AsyncMock(return_value=True)  # type: ignore[method-assign]

    routing = PrincipalRoutingEngine(
        cfg,
        None,
        ch,
        approvals,
        None,
        presence,
        desktop_bridge=desktop,
    )

    rc, res = await routing.request_system_op(
        action="upgrade",
        target="mypai",
        source="signal:/system",
    )
    assert rc == 202
    assert res["ok"] is True
    # Must be HIGH-RISK
    create_kwargs = approvals.create_approval.call_args.kwargs
    assert create_kwargs["risk"] == "high"
    assert create_kwargs["metadata"]["system_op"]["action"] == "upgrade"

    # Denied approval -> does NOT execute upgrade
    await routing._on_item_resolved(
        {
            "id": "AP-SYS1",
            "status": "denied",
            "metadata": {"system_op": {"action": "upgrade", "target": "mypai"}},
        }
    )
    desktop.system_upgrade.assert_not_awaited()

    # Approved approval -> dispatches detached upgrade on bridge (forwarding preflight_digest)
    await routing._on_item_resolved(
        {
            "id": "AP-SYS1",
            "status": "approved",
            "desktop_notification_id": 42,
            "metadata": {
                "system_op": {
                    "action": "upgrade",
                    "target": "mypai",
                    "preflight_digest": "deadbeef1234",
                }
            },
        }
    )
    desktop.system_upgrade.assert_awaited_once_with(
        "mypai", approval_id="AP-SYS1", expected_digest="deadbeef1234"
    )
    assert desktop.close_request.await_count == 2
    desktop.close_request.assert_awaited_with("AP-SYS1")


@pytest.mark.asyncio
async def test_system_ops_manager_preflight_validates_repo_manifests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mypai.desktop import system_ops as sysops_mod

    repo_root = Path(__file__).resolve().parent.parent.parent
    repo_sctl = repo_root / "bin" / "sandbox-ctl"
    assert repo_sctl.is_file()
    monkeypatch.setattr(sysops_mod, "_find_host_sandbox_ctl", lambda _source_dir=None: repo_sctl)
    mgr = SystemOpsManager(enabled=True, upgrade_source=repo_root)
    pf = await mgr.preflight("upgrade", "mypai")
    assert pf["ok"] is True
    assert pf["target"] == "mypai"
    assert pf["valid"] is True
    assert "mypai.yml: OK" in pf["validate_output"]

    pf_inf = await mgr.preflight("upgrade", "local-inference")
    assert pf_inf["ok"] is True
    assert pf_inf["target"] == "local-inference"
    assert pf_inf["valid"] is True
    assert "local-inference.yml: OK" in pf_inf["validate_output"]

    script = mgr._build_detached_upgrade_script(
        target="local-inference",
        source_dir=repo_root,
        approval_id="AP-INF",
    )
    assert f"{repo_sctl} scriptcopy" in script
    assert "install local-inference" in script
    assert "systemctl --user restart local-inference.target" in script
