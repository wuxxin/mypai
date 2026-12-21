"""Unit tests for 3-mode Signal outbound notification formatting (plain, markdown, structured)."""

from __future__ import annotations

from typing import Any, cast

from starlette.testclient import TestClient

from mypai.gateway.api import create_http_app
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.formatting import format_markdown_for_signal, format_structured_card
from mypai.gateway.informs import InformService
from mypai.gateway.presence import PrincipalPresenceState
from tests.unit.gateway_stubs import StubChatController


def test_format_markdown_for_signal() -> None:
    md = (
        "## Build Summary\n"
        "- **Status**: ~~failed~~ passed\n"
        "- See [Dagu UI](http://localhost:22080) and `__keep__` in code vs __bold__\n"
        "---\n"
        "```bash\n"
        "echo hi\n"
        "```"
    )
    out = format_markdown_for_signal(md)
    assert out.splitlines()[0] == "**Build Summary**"
    assert "• **Status**: ~failed~ passed" in out
    assert "Dagu UI (http://localhost:22080)" in out
    assert "`__keep__`" in out
    assert "**bold**" in out
    assert "───" in out
    assert "`echo hi`" in out


def test_format_structured_card() -> None:
    card = format_structured_card(
        title="Hybrid Coding Complete",
        icon="🚀",
        description="- **Tests:** passed",
        fields={"Task": "Add farewell", "Run": "run-42"},
        footer="dagu:hybrid-coding",
        render_markdown=True,
    )
    assert card.startswith("🚀 **Hybrid Coding Complete**")
    assert "• **Tests:** passed" in card
    assert "• **Task:** Add farewell" in card
    assert "• **Run:** run-42" in card
    assert card.endswith("*dagu:hybrid-coding*")


class _RecordingChannel:
    name = "signal"
    sse_connected = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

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
        self.sent.append((text, text_mode))
        return OutboundResult(channel="signal", sent_ts=12345, chunks=1)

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
        return OutboundResult(channel="signal", sent_ts=12346, chunks=1)

    async def terminate_poll(self, poll_ts: int) -> None:
        return None

    async def remote_delete(self, target_ts: int) -> bool:
        return True

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return b""


class _DummyDB:
    async def ping(self) -> bool:
        return True


def test_http_informs_formatting_modes() -> None:
    cfg = GatewayConfig(bearer_token="tok-123")
    chan = _RecordingChannel()
    pres = PrincipalPresenceState(cfg.presence)
    store = AttachmentStore(cfg, None)
    informs = InformService(cfg, None, chan, store, pres)
    app = create_http_app(
        config=cfg,
        db=cast(Any, _DummyDB()),
        channel=chan,
        approvals=cast(Any, None),
        informs=informs,
        attachments=store,
        presence=pres,
        chat=StubChatController(),
    )
    client = TestClient(app)
    headers = {"Authorization": "Bearer tok-123"}

    # 1. Markdown body (normal urgency delivers to Signal)
    r1 = client.post(
        "/v1/informs",
        headers=headers,
        json={"body": "# Heading\n- item", "urgency": "normal"},
    )
    assert r1.status_code == 201
    text1, mode1 = chan.sent[-1]
    assert mode1 == "styled"
    assert "**Heading**\n• item" in text1

    # 2. Structured inform with title, tier, and fields
    r2 = client.post(
        "/v1/informs",
        headers=headers,
        json={
            "title": "Deploy OK",
            "tier": "work_complete",
            "urgency": "normal",
            "body": "All checks green",
            "fields": [["Env", "local"]],
        },
    )
    assert r2.status_code == 201
    text2, mode2 = chan.sent[-1]
    assert mode2 == "styled"
    assert "✅ **Deploy OK**" in text2
    assert "• **Env:** local" in text2
