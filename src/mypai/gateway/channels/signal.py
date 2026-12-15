"""Signal channel adapter (:20888 SSE inbound + :20889 Go REST outbound)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from httpx_sse import aconnect_sse

from mypai.defaults import (
    DEFAULT_HTTP_TIMEOUT_SECONDS,
    DEFAULT_OUTBOUND_CHUNK_CHARS,
    DEFAULT_RETRY_BACKOFFS,
)
from mypai.gateway.channels.base import InboundAttachment, InboundEvent, OutboundResult
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase

log = logging.getLogger(__name__)


def sanitize_signal_text(text: str) -> str:
    """Replace leading U+25C6 Black Diamond (LifeOS prefix, tofu on some Signal fonts) with 💎."""
    stripped = text.lstrip()
    if stripped.startswith("◆"):
        prefix_ws = text[: len(text) - len(stripped)]
        return prefix_ws + "💎" + stripped[1:]
    return text


def chunk_message(text: str, max_chars: int = DEFAULT_OUTBOUND_CHUNK_CHARS) -> list[str]:
    """Split text > max_chars on paragraph or code-fence boundaries with [i/n] prefix."""
    if len(text) <= max_chars:
        return [text]

    # Reserve room for prefix like "[10/10]\n"
    reserve = 12
    limit = max(100, max_chars - reserve)
    raw_chunks: list[str] = []
    remaining = text

    while remaining:
        if len(remaining) <= limit:
            raw_chunks.append(remaining)
            break

        window = remaining[:limit]
        split_idx = -1

        # Prefer paragraph boundary, then newline, then space
        para = window.rfind("\n\n")
        if para > limit // 3:
            split_idx = para + 2
        else:
            nl = window.rfind("\n")
            if nl > limit // 3:
                split_idx = nl + 1
            else:
                sp = window.rfind(" ")
                if sp > limit // 2:
                    split_idx = sp + 1
                else:
                    split_idx = limit

        piece = remaining[:split_idx].rstrip()
        remaining = remaining[split_idx:].lstrip("\n")

        # Track markdown code fences within this piece (previous chunks are already closed)
        in_fence = False
        fence_lang = ""
        for line in piece.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                if not in_fence:
                    in_fence = True
                    fence_lang = stripped[3:].strip()
                else:
                    in_fence = False
                    fence_lang = ""

        if in_fence and remaining:
            piece = piece + "\n```"
            remaining = f"```{fence_lang}\n" + remaining

        raw_chunks.append(piece)

    total = len(raw_chunks)
    if total == 1:
        return raw_chunks
    return [f"[{idx}/{total}]\n{chunk}" for idx, chunk in enumerate(raw_chunks, start=1)]


def parse_signal_envelope(
    payload: dict[str, Any],
    *,
    owner_uuid: str,
    own_sent_timestamps: set[int] | None = None,
) -> InboundEvent | None:
    """Parse a signal-cli SSE envelope into an InboundEvent, enforcing allowlist & filters."""
    envelope = payload.get("envelope") if isinstance(payload.get("envelope"), dict) else payload
    if not isinstance(envelope, dict):
        return None

    # Drop typing, receipt, story, and sync-sent self-echoes
    if (
        envelope.get("typingMessage")
        or envelope.get("receiptMessage")
        or envelope.get("storyMessage")
    ):
        return None

    source_uuid = str(envelope.get("sourceUuid") or envelope.get("source") or "").strip()
    if not owner_uuid or source_uuid.lower() != owner_uuid.lower():
        return None

    data_msg = envelope.get("dataMessage")
    if not isinstance(data_msg, dict):
        # Also allow syncMessage.sentMessage only if explicitly addressed to self (Note to Self)
        sync = envelope.get("syncMessage")
        if isinstance(sync, dict) and isinstance(sync.get("sentMessage"), dict):
            sent = sync["sentMessage"]
            ts = int(sent.get("timestamp") or envelope.get("timestamp") or 0)
            if own_sent_timestamps and ts in own_sent_timestamps:
                return None
            dest_uuid = str(sent.get("destinationUuid") or "").strip()
            if dest_uuid.lower() != owner_uuid.lower():
                return None
            data_msg = sent
        else:
            return None

    # Drop all group messages
    if data_msg.get("groupInfo") or data_msg.get("groupV2"):
        return None

    envelope_ts = int(data_msg.get("timestamp") or envelope.get("timestamp") or 0)
    if envelope_ts <= 0:
        return None

    if own_sent_timestamps and envelope_ts in own_sent_timestamps:
        return None

    # Reaction event
    reaction = data_msg.get("reaction")
    if isinstance(reaction, dict) and reaction.get("emoji"):
        target_ts = reaction.get("targetSentTimestamp")
        return InboundEvent(
            channel="signal",
            sender_id=source_uuid,
            envelope_ts=envelope_ts,
            event_kind="reaction",
            reaction_emoji=str(reaction["emoji"]),
            reaction_target_ts=int(target_ts) if target_ts is not None else None,
            reaction_is_remove=bool(reaction.get("isRemove", False)),
        )

    # Native Signal poll vote event
    poll_vote = data_msg.get("pollVote")
    if isinstance(poll_vote, dict):
        target_ts = poll_vote.get("targetSentTimestamp") or poll_vote.get("pollTimestamp")
        raw_indexes = poll_vote.get("optionIndexes") or poll_vote.get("options") or []
        option_indexes = [int(i) for i in raw_indexes if isinstance(i, int) or str(i).isdigit()]
        if target_ts is not None:
            return InboundEvent(
                channel="signal",
                sender_id=source_uuid,
                envelope_ts=envelope_ts,
                event_kind="poll_vote",
                poll_target_ts=int(target_ts),
                poll_option_indexes=option_indexes,
            )

    text = str(data_msg.get("message") or "").strip()
    quote = data_msg.get("quote") if isinstance(data_msg.get("quote"), dict) else None
    quote_target_ts = int(quote["id"]) if quote and quote.get("id") is not None else None
    quote_text = str(quote.get("text") or "") if quote else None

    attachments: list[InboundAttachment] = []
    for raw_att in data_msg.get("attachments") or []:
        if not isinstance(raw_att, dict):
            continue
        att_id = str(raw_att.get("id") or "")
        if not att_id:
            continue
        attachments.append(
            InboundAttachment(
                attachment_id=att_id,
                content_type=str(raw_att.get("contentType") or "application/octet-stream"),
                filename=str(raw_att["filename"]) if raw_att.get("filename") else None,
                size_bytes=int(raw_att["size"]) if raw_att.get("size") is not None else None,
            )
        )

    if not text and not attachments:
        return None

    event_kind = "attachment" if (attachments and not text) else "message"
    return InboundEvent(
        channel="signal",
        sender_id=source_uuid,
        envelope_ts=envelope_ts,
        event_kind=event_kind,
        text=text,
        quote_target_ts=quote_target_ts,
        quote_text=quote_text,
        attachments=attachments,
    )


@dataclass(slots=True)
class _OutboundItem:
    text: str
    attachments: list[str]
    quote_ts: int | None
    idempotency_key: str | None
    text_mode: str
    future: asyncio.Future[OutboundResult]


class SignalChannel:
    """Signal adapter: SSE :20888 inbound + serialized REST :20889 outbound."""

    name = "signal"

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase | None,
        on_event: Callable[[InboundEvent], Awaitable[None]],
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._on_event = on_event
        self._owns_client = http_client is None
        self._client = http_client or httpx.AsyncClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
        self._queue: asyncio.Queue[_OutboundItem] = asyncio.Queue()
        self._own_sent_timestamps: set[int] = set()
        self._stop_event = asyncio.Event()
        self._sse_task: asyncio.Task[None] | None = None
        self._sender_task: asyncio.Task[None] | None = None
        self._last_send_monotonic: float = 0.0
        self._sse_connected: bool = False
        self._last_sse_event_id: str | None = None
        self._on_outbound_sent: Callable[[], Awaitable[None]] | None = None

    def set_on_outbound_sent(self, callback: Callable[[], Awaitable[None]] | None) -> None:
        """Register an optional async hook fired after each real outbound Signal send."""
        self._on_outbound_sent = callback

    async def _fire_outbound_hook(self) -> None:
        if self._on_outbound_sent is None:
            return
        try:
            await self._on_outbound_sent()
        except Exception:
            log.debug("Signal outbound hook failed", exc_info=True)

    @property
    def sse_connected(self) -> bool:
        return self._sse_connected

    @property
    def last_sse_event_id(self) -> str | None:
        return self._last_sse_event_id

    async def start(self) -> None:
        self._stop_event.clear()
        await self._resolve_account_if_unset()
        self._sender_task = asyncio.create_task(self._outbound_worker(), name="signal-outbound")
        self._sse_task = asyncio.create_task(self._sse_loop(), name="signal-sse")

    async def _resolve_account_if_unset(self) -> str:
        """Auto-discover the linked Signal number from :20889/v1/accounts when SIGNAL_ACCOUNT is unset."""
        if self._cfg.signal_account:
            return self._cfg.signal_account
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v1/accounts"
        try:
            resp = await self._client.get(url, headers=self._rest_headers(), timeout=5.0)
            resp.raise_for_status()
            accounts = resp.json()
            if isinstance(accounts, list) and len(accounts) == 1:
                entry = accounts[0]
                if isinstance(entry, str) and entry.strip():
                    self._cfg.signal_account = entry.strip()
                    log.info("Auto-discovered Signal account from %s", url)
                elif (
                    isinstance(entry, dict)
                    and isinstance(entry.get("number"), str)
                    and entry["number"].strip()
                ):
                    self._cfg.signal_account = entry["number"].strip()
                    log.info("Auto-discovered Signal account from %s", url)
        except Exception:
            log.debug("Could not auto-discover Signal account from %s", url, exc_info=True)
        return self._cfg.signal_account

    async def stop(self) -> None:
        self._stop_event.set()
        for task in (self._sse_task, self._sender_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        # Fail any remaining queued outbound callers so shutdown never hangs
        while not self._queue.empty():
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if not item.future.done():
                item.future.set_exception(RuntimeError("SignalChannel stopped"))
            self._queue.task_done()
        if self._owns_client:
            await self._client.aclose()

    def _rest_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._cfg.signal_rest_token:
            headers["Authorization"] = f"Bearer {self._cfg.signal_rest_token}"
        return headers

    async def send_message(
        self,
        text: str,
        *,
        attachments: list[str] | None = None,
        quote_ts: int | None = None,
        idempotency_key: str | None = None,
        text_mode: str = "normal",
    ) -> OutboundResult:
        if idempotency_key and self._db is not None:
            existing = await self._db.check_outbound_idempotency(idempotency_key)
            if existing is not None:
                return OutboundResult(
                    channel=self.name,
                    sent_ts=existing.get("sent_ts"),
                    chunks=0,
                    deduplicated=True,
                )

        loop = asyncio.get_running_loop()
        future: asyncio.Future[OutboundResult] = loop.create_future()
        await self._queue.put(
            _OutboundItem(
                text=sanitize_signal_text(text),
                attachments=list(attachments or []),
                quote_ts=quote_ts,
                idempotency_key=idempotency_key,
                text_mode=text_mode,
                future=future,
            )
        )
        return await future

    async def send_reaction(self, emoji: str, target_ts: int) -> None:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v1/reactions/{account}"
        body = {
            "reaction": emoji,
            "recipient": self._cfg.signal_owner_uuid,
            "target_author": self._cfg.signal_owner_uuid,
            "timestamp": target_ts,
        }
        try:
            resp = await self._client.post(
                url, json=body, headers=self._rest_headers(), timeout=10.0
            )
            resp.raise_for_status()
        except Exception:
            log.warning(
                "Failed to send Signal reaction %s for ts=%s", emoji, target_ts, exc_info=True
            )

    async def remove_reaction(self, emoji: str, target_ts: int) -> None:
        """Silently remove a previously sent Signal reaction via DELETE /v1/reactions/{account}."""
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v1/reactions/{account}"
        body = {
            "reaction": emoji,
            "recipient": self._cfg.signal_owner_uuid,
            "target_author": self._cfg.signal_owner_uuid,
            "timestamp": target_ts,
        }
        try:
            resp = await self._client.request(
                "DELETE", url, json=body, headers=self._rest_headers(), timeout=10.0
            )
            resp.raise_for_status()
        except Exception:
            log.warning(
                "Failed to remove Signal reaction %s for ts=%s", emoji, target_ts, exc_info=True
            )

    async def send_typing(self, *, active: bool = True) -> None:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v1/typing-indicator/{account}"
        body = {"recipient": self._cfg.signal_owner_uuid}
        method = "PUT" if active else "DELETE"
        try:
            resp = await self._client.request(
                method,
                url,
                json=body,
                headers=self._rest_headers(),
                timeout=5.0,
            )
            resp.raise_for_status()
        except Exception:
            log.debug("Signal typing indicator (%s) failed (non-fatal)", method, exc_info=True)

    async def send_read_receipt(self, target_ts: int) -> None:
        """Send a silent Signal read receipt (double filled checkmarks) for an inbound message."""
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid or target_ts <= 0:
            return
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v1/receipts/{account}"
        body = {
            "recipient": self._cfg.signal_owner_uuid,
            "receipt_type": "read",
            "timestamp": int(target_ts),
        }
        try:
            resp = await self._client.post(
                url,
                json=body,
                headers=self._rest_headers(),
                timeout=5.0,
            )
            resp.raise_for_status()
        except Exception:
            log.debug("Signal read receipt for ts=%s failed (non-fatal)", target_ts, exc_info=True)

    async def send_poll(
        self,
        question: str,
        options: list[str],
        *,
        allow_multiple: bool = False,
    ) -> OutboundResult:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            raise RuntimeError("Signal account and owner UUID must be configured to send polls")
        rpc_body = {
            "jsonrpc": "2.0",
            "id": int(time.time() * 1000),
            "method": "sendPollCreate",
            "params": {
                "account": account,
                "recipient": [self._cfg.signal_owner_uuid],
                "question": sanitize_signal_text(question),
                "option": [sanitize_signal_text(opt) for opt in options],
                "no-multi": not allow_multiple,
            },
        }
        resp = await self._client.post(self._cfg.signal_rpc_url, json=rpc_body, timeout=15.0)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and data.get("error"):
            raise RuntimeError(f"signal-cli sendPollCreate error: {data['error']}")
        result = data.get("result") if isinstance(data, dict) else None
        sent_ts: int | None = None
        if isinstance(result, dict) and result.get("timestamp") is not None:
            sent_ts = int(result["timestamp"])
            self._remember_sent_ts(sent_ts)
        await self._fire_outbound_hook()
        return OutboundResult(channel=self.name, sent_ts=sent_ts, chunks=1)

    async def terminate_poll(self, poll_ts: int) -> None:
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return
        rpc_body = {
            "jsonrpc": "2.0",
            "id": int(time.time() * 1000),
            "method": "sendPollTerminate",
            "params": {
                "account": account,
                "recipient": [self._cfg.signal_owner_uuid],
                "poll-timestamp": poll_ts,
            },
        }
        try:
            resp = await self._client.post(self._cfg.signal_rpc_url, json=rpc_body, timeout=15.0)
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict) and data.get("error"):
                log.warning(
                    "signal-cli sendPollTerminate error for ts=%s: %s", poll_ts, data["error"]
                )
        except Exception:
            log.warning("Failed to terminate Signal poll ts=%s", poll_ts, exc_info=True)

    async def remote_delete(self, target_ts: int) -> bool:
        """Delete a previously sent Signal message/poll via REST DELETE /v1/remote-delete/{account}."""
        account = await self._resolve_account_if_unset()
        if not account or not self._cfg.signal_owner_uuid:
            return False
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v1/remote-delete/{account}"
        body = {
            "recipient": self._cfg.signal_owner_uuid,
            "timestamp": int(target_ts),
        }
        try:
            resp = await self._client.request(
                "DELETE",
                url,
                json=body,
                headers=self._rest_headers(),
                timeout=15.0,
            )
            resp.raise_for_status()
            return True
        except Exception:
            log.warning("Failed to remote-delete Signal message ts=%s", target_ts, exc_info=True)
            return False

    async def download_attachment(self, attachment: InboundAttachment) -> bytes:
        if attachment.local_path and attachment.local_path.is_file():
            return attachment.local_path.read_bytes()
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v1/attachments/{attachment.attachment_id}"
        resp = await self._client.get(url, headers=self._rest_headers(), timeout=60.0)
        resp.raise_for_status()
        return resp.content

    async def _outbound_worker(self) -> None:
        while not self._stop_event.is_set():
            item = await self._queue.get()
            try:
                result = await self._deliver_item(item)
                if not item.future.done():
                    item.future.set_result(result)
            except asyncio.CancelledError:
                if not item.future.done():
                    item.future.set_exception(RuntimeError("SignalChannel stopped"))
                raise
            except Exception as exc:
                if not item.future.done():
                    item.future.set_exception(exc)
            finally:
                self._queue.task_done()

    async def _deliver_item(self, item: _OutboundItem) -> OutboundResult:
        account = await self._resolve_account_if_unset()
        encoded_attachments: list[str] = []
        for path_str in item.attachments:
            p = Path(path_str).expanduser()
            if p.is_file():
                if p.stat().st_size > self._cfg.max_attachment_bytes:
                    log.warning(
                        "Skipping oversized outbound attachment %s (%d > %d bytes)",
                        p.name,
                        p.stat().st_size,
                        self._cfg.max_attachment_bytes,
                    )
                    continue
                mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
                b64 = base64.b64encode(p.read_bytes()).decode("ascii")
                encoded_attachments.append(f"data:{mime};filename={p.name};base64,{b64}")

        chunks = (
            chunk_message(item.text, self._cfg.outbound_chunk_chars)
            if item.text
            else ([""] if encoded_attachments else [])
        )

        last_ts: int | None = None
        for idx, chunk in enumerate(chunks):
            elapsed = time.monotonic() - self._last_send_monotonic
            if elapsed < self._cfg.outbound_pace_seconds:
                await asyncio.sleep(self._cfg.outbound_pace_seconds - elapsed)

            payload: dict[str, Any] = {
                "message": chunk,
                "number": account,
                "recipients": [self._cfg.signal_owner_uuid],
            }
            if item.text_mode == "styled":
                payload["text_mode"] = "styled"
            if idx == 0 and encoded_attachments:
                payload["base64_attachments"] = encoded_attachments
            if idx == 0 and item.quote_ts is not None:
                payload["quote_timestamp"] = item.quote_ts
                payload["quote_author"] = self._cfg.signal_owner_uuid

            sent_ts = await self._post_with_retry(payload)
            self._last_send_monotonic = time.monotonic()
            if sent_ts is not None:
                last_ts = sent_ts
                self._remember_sent_ts(sent_ts)

        if item.idempotency_key and self._db is not None:
            await self._db.save_outbound_idempotency(
                item.idempotency_key,
                self.name,
                last_ts,
                self._cfg.outbound_idempotency_ttl_seconds,
            )

        await self._fire_outbound_hook()
        return OutboundResult(channel=self.name, sent_ts=last_ts, chunks=len(chunks))

    def _remember_sent_ts(self, ts: int) -> None:
        self._own_sent_timestamps.add(ts)
        if len(self._own_sent_timestamps) > 1000:
            # Keep most recent timestamps bounded
            oldest = sorted(self._own_sent_timestamps)[:500]
            self._own_sent_timestamps.difference_update(oldest)

    async def _post_with_retry(self, payload: dict[str, Any]) -> int | None:
        url = f"{self._cfg.signal_rest_url.rstrip('/')}/v2/send"
        last_exc: Exception | None = None
        for attempt, delay in enumerate((0.0, *DEFAULT_RETRY_BACKOFFS)):
            if delay > 0:
                await asyncio.sleep(delay)
            try:
                resp = await self._client.post(url, json=payload, headers=self._rest_headers())
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                last_exc = exc
                status = exc.response.status_code
                log.warning(
                    "Signal outbound attempt %d failed (HTTP %d): %s",
                    attempt + 1,
                    status,
                    exc,
                )
                if 400 <= status < 500 and status != 429:
                    raise
                continue
            except Exception as exc:
                last_exc = exc
                log.warning(
                    "Signal outbound attempt %d failed: %s",
                    attempt + 1,
                    exc,
                )
                continue

            # Delivery succeeded (2xx) — never retry on response parsing quirks
            try:
                data: Any = resp.json() if resp.content else {}
                if isinstance(data, list) and data:
                    data = data[0]
                raw_ts = data.get("timestamp") if isinstance(data, dict) else None
                return int(raw_ts) if raw_ts is not None else None
            except Exception:
                log.debug("Could not parse timestamp from /v2/send response", exc_info=True)
                return None
        assert last_exc is not None
        raise last_exc

    async def _sse_loop(self) -> None:
        backoff = self._cfg.sse_reconnect_min_seconds
        while not self._stop_event.is_set():
            try:
                sse_headers: dict[str, str] = {}
                if self._last_sse_event_id:
                    sse_headers["Last-Event-ID"] = self._last_sse_event_id
                async with aconnect_sse(
                    self._client,
                    "GET",
                    self._cfg.signal_sse_url,
                    headers=sse_headers,
                    timeout=None,
                ) as event_source:
                    self._sse_connected = True
                    backoff = self._cfg.sse_reconnect_min_seconds
                    log.info(
                        "Connected to signal-cli SSE at %s%s",
                        self._cfg.signal_sse_url,
                        f" (Last-Event-ID={self._last_sse_event_id})"
                        if self._last_sse_event_id
                        else "",
                    )
                    async for sse in event_source.aiter_sse():
                        if self._stop_event.is_set():
                            break
                        if sse.id:
                            self._last_sse_event_id = str(sse.id)
                        if not sse.data:
                            continue
                        try:
                            raw = json.loads(sse.data)
                        except json.JSONDecodeError:
                            log.debug("Ignoring non-JSON SSE event: %s", sse.data[:120])
                            continue
                        try:
                            await self.handle_raw_envelope(raw)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.warning("Error handling inbound Signal SSE event", exc_info=True)
                self._sse_connected = False
                if not self._stop_event.is_set():
                    try:
                        await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                    except TimeoutError:
                        pass
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._sse_connected = False
                jitter = random.uniform(0.0, min(1.0, backoff * 0.25))
                sleep_s = min(self._cfg.sse_reconnect_max_seconds, backoff) + jitter
                log.warning("Signal SSE disconnected (%s); reconnecting in %.1fs", exc, sleep_s)
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=sleep_s)
                except TimeoutError:
                    pass
                backoff = min(self._cfg.sse_reconnect_max_seconds, backoff * 2.0)

    async def handle_raw_envelope(self, payload: dict[str, Any]) -> bool:
        """Parse, allowlist, dedup, and dispatch a single raw SSE JSON payload."""
        event = parse_signal_envelope(
            payload,
            owner_uuid=self._cfg.signal_owner_uuid,
            own_sent_timestamps=self._own_sent_timestamps,
        )
        if event is None:
            return False

        if self._db is not None:
            is_new = await self._db.record_inbound_dedup(
                event.channel,
                event.sender_id,
                event.envelope_ts,
                event.event_kind,
            )
            if not is_new:
                log.debug(
                    "Dropped duplicate inbound event (%s, %s, %s)",
                    event.channel,
                    event.envelope_ts,
                    event.event_kind,
                )
                return False

        await self._on_event(event)
        return True
