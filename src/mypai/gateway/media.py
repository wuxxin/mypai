"""Attachment staging (~/agent-shared/inbox/signal) and Whisper STT (:21080)."""

from __future__ import annotations

import logging
import mimetypes
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx

from mypai.defaults import DEFAULT_TTS_MODEL, DEFAULT_TTS_VOICE
from mypai.gateway.channels.base import ChannelAdapter, InboundAttachment
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase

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


@dataclass(slots=True)
class StagedAttachment:
    """Metadata of a staged inbound attachment on disk (and in Postgres)."""

    id: int | None
    channel: str
    envelope_ts: int
    file_path: Path
    mime_type: str
    size_bytes: int


@dataclass(slots=True)
class TranscriptionResult:
    """Result of Whisper voice note transcription."""

    ok: bool
    formatted_text: str
    raw_text: str
    duration_seconds: float | None
    file_path: Path
    error: str | None = None


class MediaPipeline:
    """Downloads, validates, stages attachments and transcribes voice notes via Whisper."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=config.whisper_timeout_seconds)

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    async def stage_attachment(
        self,
        channel: ChannelAdapter,
        attachment: InboundAttachment,
        *,
        envelope_ts: int,
        persist_pending: bool = True,
    ) -> StagedAttachment:
        """Download attachment, enforce 50 MiB cap, write to inbox_dir, record in Postgres."""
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

        self._cfg.inbox_dir.mkdir(parents=True, exist_ok=True)
        safe_name = sanitize_filename(attachment.filename, attachment.content_type)
        target = (self._cfg.inbox_dir / f"{envelope_ts}_{safe_name}").resolve()
        target.write_bytes(data)

        row_id: int | None = None
        if persist_pending and self._db is not None:
            row_id = await self._db.pool.fetchval(
                """
                INSERT INTO principal_pending_attachments
                    (channel, envelope_ts, file_path, mime_type, size_bytes, expires_at)
                VALUES ($1, $2, $3, $4, $5, now() + make_interval(secs => $6))
                RETURNING id
                """,
                channel.name,
                envelope_ts,
                str(target),
                attachment.content_type,
                len(data),
                float(self._cfg.attachment_ttl_seconds),
            )

        return StagedAttachment(
            id=row_id,
            channel=channel.name,
            envelope_ts=envelope_ts,
            file_path=target,
            mime_type=attachment.content_type,
            size_bytes=len(data),
        )

    async def consume_pending_attachments(self, channel: str) -> list[StagedAttachment]:
        """Atomically claim all unexpired, unconsumed pending attachments for a channel."""
        if self._db is None:
            return []
        rows = await self._db.pool.fetch(
            """
            UPDATE principal_pending_attachments
            SET consumed_at = now()
            WHERE channel = $1 AND consumed_at IS NULL AND expires_at > now()
            RETURNING id, channel, envelope_ts, file_path, mime_type, size_bytes
            """,
            channel,
        )
        return [
            StagedAttachment(
                id=row["id"],
                channel=row["channel"],
                envelope_ts=row["envelope_ts"],
                file_path=Path(row["file_path"]),
                mime_type=row["mime_type"],
                size_bytes=row["size_bytes"],
            )
            for row in rows
        ]

    async def transcribe_voice_note(
        self,
        channel: ChannelAdapter,
        attachment: InboundAttachment,
        *,
        envelope_ts: int,
    ) -> TranscriptionResult:
        """Stage voice note and transcribe via local-router Whisper (:21080/v1/audio/transcriptions)."""
        staged = await self.stage_attachment(
            channel,
            attachment,
            envelope_ts=envelope_ts,
            persist_pending=False,
        )
        url = f"{self._cfg.router_base_url.rstrip('/')}/audio/transcriptions"
        try:
            audio_bytes = staged.file_path.read_bytes()
            files = {
                "file": (staged.file_path.name, audio_bytes, staged.mime_type),
            }
            data = {
                "model": self._cfg.whisper_model,
                "response_format": "verbose_json",
            }
            resp = await self._client.post(
                url,
                files=files,
                data=data,
                timeout=self._cfg.whisper_timeout_seconds,
            )
            resp.raise_for_status()
            body = resp.json()
            transcript = str(body.get("text") or "").strip()
            duration = body.get("duration")
            dur_float = float(duration) if duration is not None else None
            header = f"[Dictated via Signal voice note ({format_duration_mmss(dur_float)}, Whisper transcript)]"
            return TranscriptionResult(
                ok=True,
                formatted_text=f"{header}\n{transcript}",
                raw_text=transcript,
                duration_seconds=dur_float,
                file_path=staged.file_path,
            )
        except Exception as exc:
            log.warning("Whisper transcription failed for %s: %s", staged.file_path, exc)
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
    ) -> Path:
        """Synthesize *text* via local-router (:21080/v1/audio/speech) into a temp audio file.

        Caller is responsible for unlinking the returned file once delivery completes.
        Defaults to ``mp3`` (``audio/mpeg``) for broad Signal Mobile/Desktop inline playback.
        """
        clean_text = text.strip()
        if not clean_text:
            raise ValueError("voice_text must not be empty")
        fmt = response_format.lower().strip().lstrip(".") or "mp3"
        url = f"{self._cfg.router_base_url.rstrip('/')}/audio/speech"
        payload = {
            "model": (model or DEFAULT_TTS_MODEL).strip() or DEFAULT_TTS_MODEL,
            "input": clean_text,
            "voice": (voice or DEFAULT_TTS_VOICE).strip() or DEFAULT_TTS_VOICE,
            "response_format": fmt,
        }
        resp = await self._client.post(
            url,
            json=payload,
            timeout=self._cfg.whisper_timeout_seconds,
        )
        resp.raise_for_status()
        tmp_dir = self._cfg.inbox_dir / ".tts-tmp"
        tmp_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix="voice-note-",
            suffix=f".{fmt}",
            dir=tmp_dir,
            delete=False,
        ) as fh:
            fh.write(resp.content)
            return Path(fh.name)
