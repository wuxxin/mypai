"""Attachment staging (AttachmentStore / principal_attachments) and STT/TTS via shared LocalMediaClient."""

from __future__ import annotations

import logging
import mimetypes
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from mypai.defaults import DEFAULT_TTS_MODEL, DEFAULT_TTS_VOICE
from mypai.gateway.attachments import AttachmentStore
from mypai.gateway.channels.base import ChannelAdapter, InboundAttachment
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.media_client import LocalMediaClient

log = logging.getLogger(__name__)

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_filename(filename: str | None, content_type: str) -> str:
    """Produce a safe single-segment filename with an extension."""
    if filename:
        base = Path(filename).name
        clean = _SAFE_NAME_RE.sub("_", base).strip("._")
        if clean:
            return clean[:120]
    ext = mimetypes.guess_extension(content_type.split(";")[0].strip()) or ".bin"
    return f"attachment{ext}"


def format_duration_mmss(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "00:00"
    total = int(round(seconds))
    mins, secs = divmod(total, 60)
    return f"{mins:02d}:{secs:02d}"


def _normalize_source_channel(channel: str) -> str:
    clean = channel.strip().lower()
    if clean == "signal":
        return "messenger"
    return clean or "messenger"


@dataclass(slots=True)
class StagedAttachment:
    """Metadata of a staged inbound attachment on disk (and in principal_attachments)."""

    id: str | None
    channel: str
    envelope_ts: int
    file_path: Path
    mime_type: str
    size_bytes: int


@dataclass(slots=True)
class TranscriptionResult:
    """Result of voice note dictation/transcription."""

    ok: bool
    formatted_text: str
    raw_text: str
    duration_seconds: float | None
    file_path: Path
    error: str | None = None
    stt_raw_text: str | None = None
    cleanup_fallback: bool = False


class MediaPipeline:
    """Downloads, validates, stages attachments via AttachmentStore, and delegates STT/TTS to LocalMediaClient."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        *,
        attachments: AttachmentStore | None = None,
        http_client: httpx.AsyncClient | None = None,
        media_client: LocalMediaClient | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._attachments = attachments or (AttachmentStore(config, db) if db is not None else None)
        self._owns_client = http_client is None and media_client is None
        self._client = (
            http_client
            if http_client is not None
            else (
                None
                if media_client is not None
                else httpx.AsyncClient(timeout=config.whisper_timeout_seconds)
            )
        )
        self._media_client = media_client or LocalMediaClient(
            base_url=config.router_base_url,
            http_client=self._client,
            timeout_seconds=config.whisper_timeout_seconds,
            client_id="mypai",
        )

    @property
    def media_client(self) -> LocalMediaClient:
        return self._media_client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()

    async def stage_attachment(
        self,
        channel: ChannelAdapter,
        attachment: InboundAttachment,
        *,
        envelope_ts: int,
        persist_pending: bool = True,
    ) -> StagedAttachment:
        """Download attachment, enforce 50 MiB cap, and persist in AttachmentStore or inbox_dir."""
        if (
            attachment.size_bytes is not None
            and attachment.size_bytes > self._cfg.max_attachment_bytes
        ):
            raise ValueError(
                f"Attachment exceeds max size ({attachment.size_bytes} > {self._cfg.max_attachment_bytes} bytes)"
            )

        data = await channel.download_attachment(attachment)
        if len(data) > self._cfg.max_attachment_bytes:
            raise ValueError(
                f"Attachment exceeds max size ({len(data)} > {self._cfg.max_attachment_bytes} bytes)"
            )

        safe_name = sanitize_filename(attachment.filename, attachment.content_type)
        norm_channel = _normalize_source_channel(channel.name)

        if persist_pending and self._attachments is not None and self._db is not None:
            rec = await self._attachments.store_bytes(
                data,
                owner_kind="inbound",
                owner_id=str(envelope_ts),
                source_channel=norm_channel,
                filename=safe_name,
                mime_type=attachment.content_type,
            )
            return StagedAttachment(
                id=rec.id,
                channel=norm_channel,
                envelope_ts=envelope_ts,
                file_path=self._attachments.file_path(rec),
                mime_type=rec.mime_type,
                size_bytes=rec.size_bytes,
            )

        self._cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
        target = (self._cfg.inbox_dir / f"{envelope_ts}_{safe_name}").resolve()
        target.write_bytes(data)
        return StagedAttachment(
            id=None,
            channel=norm_channel,
            envelope_ts=envelope_ts,
            file_path=target,
            mime_type=attachment.content_type,
            size_bytes=len(data),
        )

    async def consume_pending_attachments(self, channel: str) -> list[StagedAttachment]:
        """Atomically claim all unexpired, unconsumed inbound attachments for a channel."""
        if self._attachments is None or self._db is None:
            return []
        norm_channel = _normalize_source_channel(channel)
        records = await self._attachments.consume_unconsumed_inbound(norm_channel)
        out: list[StagedAttachment] = []
        for rec in records:
            env_ts = int(rec.owner_id) if (rec.owner_id and rec.owner_id.isdigit()) else 0
            out.append(
                StagedAttachment(
                    id=rec.id,
                    channel=rec.source_channel,
                    envelope_ts=env_ts,
                    file_path=self._attachments.file_path(rec),
                    mime_type=rec.mime_type,
                    size_bytes=rec.size_bytes,
                )
            )
        return out

    async def transcribe_voice_note(
        self,
        channel: ChannelAdapter,
        attachment: InboundAttachment,
        *,
        envelope_ts: int,
        call_id: str | None = None,
    ) -> TranscriptionResult:
        """Stage voice note and transcribe via shared ``LocalMediaClient.dictate_audio``."""
        staged = await self.stage_attachment(
            channel,
            attachment,
            envelope_ts=envelope_ts,
            persist_pending=False,
        )
        try:
            body = await self._media_client.dictate_audio(
                audio_path=staged.file_path,
                filename=staged.file_path.name,
                mime_type=staged.mime_type,
                model=self._cfg.whisper_model,
                language="auto",
                style="clean",
                call_id=call_id,
            )
            transcript = str(body.get("text") or "").strip()
            stt_raw = str(body.get("raw_text") or transcript).strip()
            cleanup_fallback = bool(body.get("cleanup_fallback", False))
            duration = body.get("duration")
            dur_float = float(duration) if duration is not None else None
            if stt_raw and stt_raw != transcript:
                log.info(
                    "Voice note %s cleaned via /v1/audio/dictations (raw=%r -> clean=%r)",
                    staged.file_path.name,
                    stt_raw[:200],
                    transcript[:200],
                )
            elif cleanup_fallback:
                log.info(
                    "Voice note %s used raw STT transcript (cleanup_fallback=true): %r",
                    staged.file_path.name,
                    stt_raw[:200],
                )
            header = f"[Dictated via Signal voice note ({format_duration_mmss(dur_float)}, Whisper transcript)]"
            return TranscriptionResult(
                ok=True,
                formatted_text=f"{header}\n{transcript}",
                raw_text=transcript,
                duration_seconds=dur_float,
                file_path=staged.file_path,
                stt_raw_text=stt_raw,
                cleanup_fallback=cleanup_fallback,
            )
        except Exception as exc:
            log.warning("Voice note transcription failed for %s: %s", staged.file_path, exc)
            return TranscriptionResult(
                ok=False,
                formatted_text="",
                raw_text="",
                duration_seconds=None,
                file_path=staged.file_path,
                error=str(exc),
            )

    async def synthesize_tts(
        self,
        text: str,
        *,
        voice: str | None = None,
        model: str | None = None,
        response_format: str = "mp3",
        call_id: str | None = None,
    ) -> Path:
        """Synthesize *text* via shared ``LocalMediaClient.synthesize_speech_bytes`` into a temp file.

        Caller is responsible for unlinking the returned file once delivery completes.
        Defaults to ``mp3`` (``audio/mpeg``) for broad Signal Mobile/Desktop inline playback.
        """
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("voice_text must not be empty")
        fmt = response_format.lower().strip().lstrip(".") or "mp3"
        audio_bytes = await self._media_client.synthesize_speech_bytes(
            clean_text,
            voice=(voice or DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE,
            model=(model or DEFAULT_TTS_MODEL).strip() or DEFAULT_TTS_MODEL,
            response_format=fmt,
            call_id=call_id,
        )
        tmp_dir = self._cfg.inbox_dir / ".tts-tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix="voice-note-",
            suffix=f".{fmt}",
            dir=tmp_dir,
            delete=False,
        ) as fh:
            fh.write(audio_bytes)
            return Path(fh.name)
