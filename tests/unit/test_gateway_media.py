"""Unit tests for MediaPipeline post-cutover dictation hygiene (Phase 14 T1)."""

from __future__ import annotations

import io
import wave
from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from mypai.gateway.channels.base import InboundAttachment, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.media import MediaPipeline

REPO_ROOT = Path(__file__).resolve().parent.parent.parent


def _make_wav_bytes() -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(b"\x00\x00" * 1600)
    return buf.getvalue()


class _FakeChannel:
    name = "signal"

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        return _make_wav_bytes()

    async def send_message(self, text: str, **kwargs: Any) -> OutboundResult:
        return OutboundResult(sent_ts=1, channel="signal")


def test_media_source_has_no_legacy_stt_fallback() -> None:
    """Confirm temporary /audio/transcriptions fallback and used_legacy_stt flag are purged."""
    media_src = (REPO_ROOT / "src" / "mypai" / "gateway" / "media.py").read_text(encoding="utf-8")
    assert "used_legacy_stt" not in media_src
    assert "/audio/transcriptions" not in media_src


@pytest.mark.asyncio
@pytest.mark.parametrize("status_code", [404, 405, 501])
async def test_transcribe_voice_note_does_not_fallback_on_http_error(
    tmp_path: Path, status_code: int
) -> None:
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(status_code)

    cfg = GatewayConfig(inbox_dir=tmp_path / "inbox", router_base_url="http://mock:21080/v1")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        pipeline = MediaPipeline(cfg, None, http_client=client)
        res = await pipeline.transcribe_voice_note(
            cast(Any, _FakeChannel()),
            InboundAttachment(attachment_id="a1", content_type="audio/wav", filename="note.wav"),
            envelope_ts=42,
        )
    finally:
        await client.aclose()

    assert res.ok is False
    assert res.error is not None and str(status_code) in res.error
    assert seen_paths == ["/v1/audio/dictations"]


@pytest.mark.asyncio
async def test_transcribe_voice_note_preserves_router_cleanup_fallback_flag(
    tmp_path: Path,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/audio/dictations"
        return httpx.Response(
            200,
            json={
                "raw_text": "raw transcript",
                "text": "raw transcript",
                "cleanup_fallback": True,
                "duration_s": 3.5,
            },
        )

    cfg = GatewayConfig(inbox_dir=tmp_path / "inbox", router_base_url="http://mock:21080/v1")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        pipeline = MediaPipeline(cfg, None, http_client=client)
        res = await pipeline.transcribe_voice_note(
            cast(Any, _FakeChannel()),
            InboundAttachment(attachment_id="a2", content_type="audio/wav", filename="note.wav"),
            envelope_ts=43,
        )
    finally:
        await client.aclose()

    assert res.ok is True
    assert res.cleanup_fallback is True
    assert res.raw_text == "raw transcript"
    assert res.stt_raw_text == "raw transcript"
    assert res.duration_seconds == pytest.approx(3.5)
