"""ChannelAdapter protocol and normalized event/message types."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol


@dataclass(slots=True)
class InboundAttachment:
    """Normalized attachment descriptor from an inbound channel event."""

    attachment_id: str
    content_type: str
    filename: str | None = None
    size_bytes: int | None = None
    local_path: Path | None = None


@dataclass(slots=True)
class InboundEvent:
    """Normalized inbound principal event (channel-agnostic)."""

    channel: str  # 'signal' | 'syncthing'
    sender_id: str
    envelope_ts: int
    event_kind: str  # 'message' | 'reaction' | 'poll_vote' | 'attachment' | 'file' | 'read_receipt' | 'edit_message' | 'remote_delete'
    text: str = ""
    reaction_emoji: str | None = None
    reaction_target_ts: int | None = None
    reaction_is_remove: bool = False
    poll_target_ts: int | None = None
    poll_option_indexes: list[int] = field(default_factory=list)
    quote_target_ts: int | None = None
    quote_text: str | None = None
    edit_target_ts: int | None = None
    delete_target_ts: int | None = None
    attachments: list[InboundAttachment] = field(default_factory=list)
    read_timestamps: list[int] = field(default_factory=list)
    previews: list[dict[str, Any]] = field(default_factory=list)
    mentions: list[dict[str, Any]] = field(default_factory=list)
    is_unidentified_sender: bool | None = None


@dataclass(slots=True)
class OutboundResult:
    """Result of sending an outbound message to the principal."""

    channel: str
    sent_ts: int | None
    chunks: int = 1
    deduplicated: bool = False


class ChannelAdapter(Protocol):
    """Transport contract implemented by SignalChannel and SyncthingChannel."""

    name: str

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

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
    ) -> OutboundResult: ...

    async def send_reaction(self, emoji: str, target_ts: int) -> None: ...

    async def remove_reaction(self, emoji: str, target_ts: int) -> None: ...

    async def send_typing(self, *, active: bool = True) -> None: ...

    async def send_read_receipt(self, target_ts: int) -> None: ...

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult: ...

    async def terminate_poll(self, poll_ts: int) -> None: ...

    async def remote_delete(self, target_ts: int) -> bool: ...

    async def download_attachment(self, attachment: InboundAttachment) -> bytes: ...
