"""Contextual Voice-Note Inbound Router (`VoiceNoteRouter`).

Reuses Phase 18's ``local-router`` dictation pipeline (``POST /v1/audio/dictations``)
and classifies cleaned transcripts via ``tiny`` strict JSON using the canonical
``omp/agent/prompts/voice-note-router.md`` prompt asset.

Target routes:
- ``board``: Work Board ``ideas`` card (``privacy_scope = config.voice_notes.default_board_privacy``)
  + quiet ``low``-urgency inform receipt.
- ``wish``: Work Board ``ideas`` card (``WK-<uuidv7>``, ``privacy_scope="non_private"``,
  ``metadata.source="voice"`` / ``origin="ui_wish"`` + optional screenshot attachments), strictly
  refusing private LifeOS path cues (logging an audit event and falling back safely to ``chat``)
  + quiet ``low``-urgency inform receipt.
- ``note``: Local async dispatch to ``session:lifeos-ops`` + quiet ``low``-urgency inform receipt.
- ``chat``: Default fail-closed fallback (on parse error, non-high confidence, or missing cue),
  forwarding cleanly to ``principal-chat``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import httpx

from mypai.gateway.backends import ChatController, ChatTurnInput
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.gateway.config import DecisionConfidence, GatewayConfig
from mypai.gateway.schemas import (
    VoiceNoteIngestRequest,
    VoiceNoteIngestResponse,
    VoiceNoteRoute,
    VoiceNoteSource,
)
from mypai.http_clients import (
    RouterClient,
    extract_openai_choice_text,
    strip_code_fence,
)
from mypai.ids import short_handle
from mypai.privacy import contains_private_path_cue
from mypai.prompts import load_prompt_asset

if TYPE_CHECKING:
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.board import BoardService
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.informs import InformService
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)

_VALID_ROUTES: frozenset[str] = frozenset({"board", "wish", "note", "chat"})
_CONFIDENCE_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3}
_VALID_FEEDBACK_SURFACES: frozenset[str] = frozenset(
    {"webui", "router-ui", "gtk4", "tray", "desktop", "other"}
)

VOICE_NOTE_CLASSIFICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "route": {"type": "string", "enum": ["board", "wish", "note", "chat"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "title": {"type": "string"},
        "cleaned_body": {"type": "string"},
        "project_hint": {"type": ["string", "null"]},
    },
    "required": ["route", "confidence", "title", "cleaned_body", "project_hint"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class VoiceNoteClassification:
    """Validated strict-JSON classification output from ``tiny``."""

    route: VoiceNoteRoute
    confidence: DecisionConfidence
    title: str
    cleaned_body: str
    project_hint: str | None = None
    parse_error: str | None = None


def _derive_fallback_title(text: str) -> str:
    compact = " ".join(text.split())
    if not compact:
        return "Voice note"
    if len(compact) <= 80:
        return compact
    return compact[:77].rstrip() + "..."


def parse_voice_note_classification(
    raw: str,
    *,
    fallback_transcript: str,
) -> VoiceNoteClassification:
    """Strictly parse classifier JSON; any defect fails closed to ``route='chat', confidence='low'``."""
    fallback_body = fallback_transcript.strip()
    fallback_title = _derive_fallback_title(fallback_body)

    cleaned = strip_code_fence(raw)
    if not cleaned:
        return VoiceNoteClassification(
            route="chat",
            confidence="low",
            title=fallback_title,
            cleaned_body=fallback_body,
            parse_error="Classifier returned empty output",
        )
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return VoiceNoteClassification(
            route="chat",
            confidence="low",
            title=fallback_title,
            cleaned_body=fallback_body,
            parse_error=f"Classifier returned invalid JSON: {exc.msg}",
        )

    if not isinstance(parsed, dict):
        return VoiceNoteClassification(
            route="chat",
            confidence="low",
            title=fallback_title,
            cleaned_body=fallback_body,
            parse_error="Classifier returned non-object JSON",
        )

    raw_route = str(parsed.get("route") or "").strip().lower()
    raw_conf = str(parsed.get("confidence") or "").strip().lower()
    if raw_route not in _VALID_ROUTES or raw_conf not in _CONFIDENCE_RANK:
        return VoiceNoteClassification(
            route="chat",
            confidence="low",
            title=fallback_title,
            cleaned_body=fallback_body,
            parse_error=f"Invalid classifier enum values (route={raw_route!r}, confidence={raw_conf!r})",
        )

    raw_body = parsed.get("cleaned_body")
    body_str = raw_body.strip() if isinstance(raw_body, str) and raw_body.strip() else fallback_body
    raw_title = parsed.get("title")
    title_str = (
        " ".join(raw_title.split())[:200]
        if isinstance(raw_title, str) and raw_title.strip()
        else _derive_fallback_title(body_str)
    )
    raw_hint = parsed.get("project_hint")
    hint_str = (
        " ".join(raw_hint.split())[:120] if isinstance(raw_hint, str) and raw_hint.strip() else None
    )

    return VoiceNoteClassification(
        route=cast(VoiceNoteRoute, raw_route),
        confidence=cast(DecisionConfidence, raw_conf),
        title=title_str,
        cleaned_body=body_str,
        project_hint=hint_str,
    )


class VoiceNoteRouter:
    """Unified contextual voice-note transcription, classification, and dispatch router."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        board: BoardService | None = None,
        informs: InformService | None = None,
        sessions: NamedSessionManager | None = None,
        chat: ChatController | None = None,
        attachments: AttachmentStore | None = None,
        db: GatewayDatabase | None = None,
        event_bus: UiEventBus | None = None,
        http_client: httpx.AsyncClient | None = None,
        prompts_dir: Path | None = None,
        allowed_audio_roots: list[Path] | None = None,
    ) -> None:
        self._cfg = config
        self._board = board
        self._informs = informs
        self._sessions = sessions
        self._chat = chat
        self._attachments = attachments
        self._db = db
        self._event_bus = event_bus
        self._http_client = http_client
        self._prompts_dir = prompts_dir
        self._allowed_audio_roots = allowed_audio_roots
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _effective_audio_roots(self) -> list[Path]:
        if self._allowed_audio_roots is not None:
            raw_roots = list(self._allowed_audio_roots)
        else:
            raw_roots = [
                self._cfg.inbox_dir,
                self._cfg.syncthing.inbox_dir,
                self._cfg.attachments_dir,
            ]
            xdg_runtime_raw = (os.environ.get("XDG_RUNTIME_DIR") or "").strip()
            if xdg_runtime_raw:
                raw_roots.append(Path(xdg_runtime_raw) / "mypai" / "dictation")
        resolved: list[Path] = []
        seen: set[Path] = set()
        for root in raw_roots:
            real = Path(os.path.realpath(str(root.expanduser())))
            if real not in seen:
                seen.add(real)
                resolved.append(real)
        return resolved

    def _resolve_safe_audio_path(self, raw_path: str) -> Path:
        """Resolve *raw_path* strictly inside allowed voice-note audio roots (rejects symlinks)."""
        cleaned = raw_path.strip()
        if not cleaned or "\x00" in cleaned:
            raise ValueError("Invalid audio_path")
        candidate = Path(cleaned).expanduser()
        if candidate.is_symlink():
            raise PermissionError("Symlinked audio_path is not allowed")
        resolved = Path(os.path.realpath(str(candidate)))
        allowed = self._effective_audio_roots()
        if not any(resolved != root and resolved.is_relative_to(root) for root in allowed):
            raise PermissionError("audio_path is outside allowed voice-note roots")
        if not resolved.is_file():
            raise FileNotFoundError(f"Audio file not found: {resolved.name}")
        size = resolved.stat().st_size
        if size <= 0:
            raise ValueError("Audio file is empty")
        if size > self._cfg.max_attachment_bytes:
            raise ValueError(
                f"Audio file exceeds max size ({size} > {self._cfg.max_attachment_bytes} bytes)"
            )
        return resolved

    def _spawn_bg(self, coro: Any, *, name: str) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro, name=name)
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.warning("VoiceNoteRouter background task %s failed: %s", name, exc)

        task.add_done_callback(_done)
        return task

    async def stop(self) -> None:
        tasks = [t for t in list(self._bg_tasks) if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()

    async def _log_audit_event(
        self,
        event_kind: str,
        summary: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        if self._db is None or not hasattr(self._db, "insert_gateway_event"):
            return
        try:
            await self._db.insert_gateway_event(
                event_kind=event_kind,
                source="voice-note",
                channel="voice",
                summary=summary[:600],
                payload=payload or {},
                ttl_seconds=self._cfg.gateway_event_ttl_seconds,
            )
        except Exception:
            log.debug("Could not persist voice-note audit event %s", event_kind, exc_info=True)

    async def transcribe_audio_bytes(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice-note.wav",
        mime_type: str | None = None,
        language: str | None = None,
    ) -> str:
        """Transcribe raw audio bytes via ``local-router`` ``POST /v1/audio/dictations``."""
        if not audio_bytes:
            raise ValueError("Audio payload is empty")
        if len(audio_bytes) > self._cfg.max_attachment_bytes:
            raise ValueError(
                f"Audio payload exceeds max size ({len(audio_bytes)} > {self._cfg.max_attachment_bytes} bytes)"
            )
        eff_mime = mime_type or mimetypes.guess_type(filename)[0] or "audio/wav"
        url = f"{self._cfg.router_base_url.rstrip('/')}/audio/dictations"
        files = {"file": (filename, audio_bytes, eff_mime)}
        data = {
            "model": self._cfg.whisper_model,
            "language": (language or "auto").strip() or "auto",
            "style": "clean",
        }
        headers = {"X-Client-Id": "mypai"}

        if self._http_client is not None:
            resp = await self._http_client.post(
                url,
                files=files,
                data=data,
                headers=headers,
                timeout=self._cfg.whisper_timeout_seconds,
            )
        else:
            async with httpx.AsyncClient(timeout=self._cfg.whisper_timeout_seconds) as client:
                resp = await client.post(url, files=files, data=data, headers=headers)
        resp.raise_for_status()
        body = resp.json()
        transcript = str(body.get("text") or body.get("raw_text") or "").strip()
        if not transcript:
            raise ValueError("Dictation returned an empty transcript")
        return transcript

    async def classify(
        self,
        transcript: str,
        *,
        source: VoiceNoteSource = "api",
        signal_explicit_cue_only: bool = False,
    ) -> VoiceNoteClassification:
        """Classify *transcript* with ``local-router`` ``tiny`` strict JSON (fail-closed to ``chat``)."""
        clean_transcript = transcript.strip()
        if not clean_transcript:
            return VoiceNoteClassification(
                route="chat",
                confidence="low",
                title="Voice note",
                cleaned_body="",
                parse_error="Empty transcript",
            )

        try:
            system_prompt = load_prompt_asset("voice-note-router.md", prompts_dir=self._prompts_dir)
        except Exception as exc:
            log.warning("Failed to load voice-note-router.md prompt: %s", exc)
            return VoiceNoteClassification(
                route="chat",
                confidence="low",
                title=_derive_fallback_title(clean_transcript),
                cleaned_body=clean_transcript,
                parse_error=f"Prompt load failed: {exc}",
            )

        user_prompt = (
            f"source: {source}\n"
            f"signal_explicit_cue_only: {'true' if signal_explicit_cue_only else 'false'}\n\n"
            f"Transcript:\n{clean_transcript}"
        )
        body: dict[str, Any] = {
            "model": "tiny",
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.0,
            "max_tokens": 512,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "VoiceNoteClassification",
                    "strict": False,
                    "schema": VOICE_NOTE_CLASSIFICATION_SCHEMA,
                },
            },
        }
        try:
            async with RouterClient(
                base_url=self._cfg.router_base_url,
                client_id="gateway-voice-notes",
                timeout=20.0,
                client=self._http_client,
            ) as router:
                payload, _resolved = await router.chat_completions(body, timeout=20.0)
            raw_text = extract_openai_choice_text(payload)
            return parse_voice_note_classification(raw_text, fallback_transcript=clean_transcript)
        except Exception as exc:
            log.warning(
                "VoiceNoteRouter tiny classification failed (falling back to chat): %s", exc
            )
            return VoiceNoteClassification(
                route="chat",
                confidence="low",
                title=_derive_fallback_title(clean_transcript),
                cleaned_body=clean_transcript,
                parse_error=f"Classifier error: {exc}",
            )

    async def _send_quiet_inform(
        self,
        *,
        title: str,
        body: str,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        if self._informs is None or not hasattr(self._informs, "create_inform"):
            return None
        try:
            res = await self._informs.create_inform(
                title=title,
                body=body,
                tier="info",
                urgency="low",
                source="voice-note",
                metadata=metadata or {},
            )
            if isinstance(res, dict) and res.get("inform_id"):
                return str(res["inform_id"])
        except Exception:
            log.warning("Failed to emit quiet voice-note inform receipt", exc_info=True)
        return None

    async def _forward_to_chat(
        self,
        text: str,
        *,
        source: VoiceNoteSource,
    ) -> None:
        if not text.strip():
            return
        if self._chat is not None:
            if self._chat.is_active and self._chat.is_busy:
                if await self._chat.follow_up(text):
                    return
            source_channel = (
                "messenger"
                if source == "signal"
                else ("ui" if source in ("ui", "desktop", "api") else "messenger")
            )
            turn = ChatTurnInput(source_channel=source_channel, text=text)
            self._spawn_bg(self._chat.handle_turn(turn), name=f"voice-note-chat-{source}")
            return
        if self._sessions is not None and self._sessions.get("principal-chat") is not None:
            self._spawn_bg(
                self._sessions.send_session(
                    "principal-chat",
                    message=text,
                    mode="follow_up",
                    wait_reply=False,
                ),
                name=f"voice-note-session-chat-{source}",
            )

    def _meets_auto_file_threshold(
        self,
        confidence: DecisionConfidence,
        *,
        signal_explicit_cue_only: bool,
    ) -> bool:
        if signal_explicit_cue_only:
            return confidence == "high"
        min_conf = self._cfg.voice_notes.auto_file_min_confidence
        return _CONFIDENCE_RANK.get(confidence, 0) >= _CONFIDENCE_RANK.get(min_conf, 3)

    async def route_transcript(
        self,
        transcript: str,
        *,
        source: VoiceNoteSource = "api",
        signal_explicit_cue_only: bool | None = None,
        forward_chat: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> VoiceNoteIngestResponse:
        """Classify *transcript* and dispatch to ``board | wish | note | chat``."""
        clean_input = transcript.strip()
        if not clean_input:
            raise ValueError("Transcript must not be empty")

        meta = dict(metadata or {})
        eff_signal_cue = (
            bool(signal_explicit_cue_only)
            if signal_explicit_cue_only is not None
            else (source == "signal" and self._cfg.voice_notes.signal_explicit_cue_only)
        )

        if not self._cfg.voice_notes.enabled:
            if forward_chat:
                await self._forward_to_chat(clean_input, source=source)
            return VoiceNoteIngestResponse(
                ok=True,
                route="chat",
                confidence="low",
                auto_filed=False,
                title=_derive_fallback_title(clean_input),
                cleaned_body=clean_input,
                detail="Voice-note router disabled; forwarded to principal-chat.",
            )

        classification = await self.classify(
            clean_input,
            source=source,
            signal_explicit_cue_only=eff_signal_cue,
        )

        can_auto_file = (
            classification.route != "chat"
            and classification.parse_error is None
            and self._meets_auto_file_threshold(
                classification.confidence,
                signal_explicit_cue_only=eff_signal_cue,
            )
        )

        if not can_auto_file:
            if forward_chat:
                await self._forward_to_chat(classification.cleaned_body, source=source)
            detail = classification.parse_error or (
                f"Confidence {classification.confidence!r} below auto-file threshold; "
                "forwarded to principal-chat."
                if classification.route != "chat"
                else "Routed to principal-chat."
            )
            return VoiceNoteIngestResponse(
                ok=True,
                route="chat",
                confidence=classification.confidence,
                auto_filed=False,
                title=classification.title,
                cleaned_body=classification.cleaned_body,
                project_hint=classification.project_hint,
                detail=detail,
            )

        if classification.route == "board":
            if self._board is None:
                if forward_chat:
                    await self._forward_to_chat(classification.cleaned_body, source=source)
                return VoiceNoteIngestResponse(
                    ok=True,
                    route="chat",
                    confidence=classification.confidence,
                    auto_filed=False,
                    title=classification.title,
                    cleaned_body=classification.cleaned_body,
                    project_hint=classification.project_hint,
                    detail="Work Board service unavailable; fell back to principal-chat.",
                )

            card_meta: dict[str, Any] = {
                "origin": "voice-note",
                "voice_note_source": source,
                **meta,
            }
            if classification.project_hint:
                card_meta["project_hint"] = classification.project_hint
            card_req = BoardCardCreateRequest(
                title=classification.title,
                description=classification.cleaned_body,
                source="principal",
                privacy_scope=self._cfg.voice_notes.default_board_privacy,
                status="ideas",
                metadata=card_meta,
            )
            card = await self._board.create_card(card_req, actor="voice-note")
            card_id = str(card.get("id") or "")
            card_short = short_handle(card_id) if card_id else "WK"
            inform_id = await self._send_quiet_inform(
                title=f"Voice note → Work Board ({card_short})",
                body=f"🎙️ Voice note → Work Board ({card_short}): {classification.title}",
                metadata={"route": "board", "board_card_id": card_id, "voice_note_source": source},
            )
            await self._log_audit_event(
                "voice_note_routed",
                f"Voice note ({source}) filed to Work Board {card_short}: {classification.title}",
                {"route": "board", "target_entity_id": card_id, "source": source},
            )
            return VoiceNoteIngestResponse(
                ok=True,
                route="board",
                confidence=classification.confidence,
                auto_filed=True,
                title=classification.title,
                cleaned_body=classification.cleaned_body,
                project_hint=classification.project_hint,
                target_entity_id=card_id or None,
                inform_id=inform_id,
                detail=f"Filed Work Board idea {card_short} ({self._cfg.voice_notes.default_board_privacy}).",
            )

        if classification.route == "wish":
            raw_route = str(meta["route"]) if isinstance(meta.get("route"), str) else None
            if (
                contains_private_path_cue(classification.title)
                or contains_private_path_cue(classification.cleaned_body)
                or contains_private_path_cue(classification.project_hint)
                or contains_private_path_cue(raw_route)
            ):
                await self._log_audit_event(
                    "voice_note_wish_refused",
                    f"Refused wish-queue write from voice note ({source}) due to private LifeOS path cue",
                    {"source": source, "route_requested": "wish"},
                )
                if forward_chat:
                    await self._forward_to_chat(classification.cleaned_body, source=source)
                return VoiceNoteIngestResponse(
                    ok=True,
                    route="chat",
                    confidence=classification.confidence,
                    auto_filed=False,
                    title=classification.title,
                    cleaned_body=classification.cleaned_body,
                    project_hint=classification.project_hint,
                    detail="Refused wish queue write containing private LifeOS path cue; routed to principal-chat.",
                )

            if self._board is None:
                if forward_chat:
                    await self._forward_to_chat(classification.cleaned_body, source=source)
                return VoiceNoteIngestResponse(
                    ok=True,
                    route="chat",
                    confidence=classification.confidence,
                    auto_filed=False,
                    title=classification.title,
                    cleaned_body=classification.cleaned_body,
                    project_hint=classification.project_hint,
                    detail="Work Board service unavailable; fell back to principal-chat.",
                )

            raw_surface = str(meta.get("surface") or "webui").strip().lower()
            eff_surface = raw_surface if raw_surface in _VALID_FEEDBACK_SURFACES else "other"
            wish_meta: dict[str, Any] = {
                "origin": "ui_wish",
                "source": "voice",
                "wish_source": "voice",
                "voice_note_source": source,
                "surface": eff_surface,
                **meta,
            }
            if raw_route:
                wish_meta["route"] = raw_route
            if classification.project_hint:
                wish_meta["project_hint"] = classification.project_hint
            att_ids: list[str] = []
            for key in ("attachment_ids", "screenshot_attachment_ids"):
                raw_list = meta.get(key)
                if isinstance(raw_list, list):
                    att_ids.extend(str(item).strip() for item in raw_list if str(item).strip())
            for key in ("attachment_id", "screenshot_attachment_id"):
                raw_single = meta.get(key)
                if isinstance(raw_single, str) and raw_single.strip():
                    att_ids.append(raw_single.strip())
            if att_ids:
                wish_meta["attachment_ids"] = list(dict.fromkeys(att_ids))

            wish_card_req = BoardCardCreateRequest(
                title=classification.title,
                description=classification.cleaned_body,
                source="principal",
                privacy_scope="non_private",
                status="ideas",
                metadata=wish_meta,
            )
            card = await self._board.create_card(wish_card_req, actor="voice-note")
            card_id = str(card.get("id") or "")
            card_short = short_handle(card_id) if card_id else "WK"
            inform_id = await self._send_quiet_inform(
                title=f"Voice note → UI Wish ({card_short})",
                body=f"🎙️ Voice note → Work Board UI Wish ({card_short}): {classification.title}",
                metadata={
                    "route": "wish",
                    "board_card_id": card_id,
                    "wish_source": "voice",
                    "voice_note_source": source,
                },
            )
            await self._log_audit_event(
                "voice_note_routed",
                f"Voice note ({source}) filed UI wish to Work Board {card_short}: {classification.title}",
                {
                    "route": "wish",
                    "target_entity_id": card_id,
                    "wish_source": "voice",
                    "source": source,
                },
            )
            return VoiceNoteIngestResponse(
                ok=True,
                route="wish",
                confidence=classification.confidence,
                auto_filed=True,
                title=classification.title,
                cleaned_body=classification.cleaned_body,
                project_hint=classification.project_hint,
                target_entity_id=card_id or None,
                inform_id=inform_id,
                detail=f"Filed UI wish {card_short} to Work Board ideas.",
            )

        # route == "note": local async dispatch to session:lifeos-ops
        if self._sessions is None or self._sessions.get("lifeos-ops") is None:
            if forward_chat:
                await self._forward_to_chat(classification.cleaned_body, source=source)
            return VoiceNoteIngestResponse(
                ok=True,
                route="chat",
                confidence=classification.confidence,
                auto_filed=False,
                title=classification.title,
                cleaned_body=classification.cleaned_body,
                project_hint=classification.project_hint,
                detail="session:lifeos-ops unavailable; fell back to principal-chat.",
            )

        hint_line = (
            f"\nProject hint: {classification.project_hint}" if classification.project_hint else ""
        )
        ops_message = (
            f"[Voice Note -> Local LifeOS Filing | source={source}]\n"
            f"Title: {classification.title}{hint_line}\n\n"
            f"{classification.cleaned_body}\n\n"
            "File this note locally under the appropriate LifeOS USER/ or MEMORY/ location."
        )
        self._spawn_bg(
            self._sessions.send_session(
                "lifeos-ops",
                message=ops_message,
                mode="follow_up",
                wait_reply=False,
            ),
            name=f"voice-note-lifeos-ops-{source}",
        )
        inform_id = await self._send_quiet_inform(
            title="Voice note → LifeOS Note (lifeos-ops)",
            body=f"🎙️ Voice note → LifeOS Note (`session:lifeos-ops`): {classification.title}",
            metadata={
                "route": "note",
                "target_session": "session:lifeos-ops",
                "project_hint": classification.project_hint,
                "voice_note_source": source,
            },
        )
        await self._log_audit_event(
            "voice_note_routed",
            f"Voice note ({source}) dispatched locally to session:lifeos-ops: {classification.title}",
            {
                "route": "note",
                "target_entity_id": "session:lifeos-ops",
                "project_hint": classification.project_hint,
                "source": source,
            },
        )
        return VoiceNoteIngestResponse(
            ok=True,
            route="note",
            confidence=classification.confidence,
            auto_filed=True,
            title=classification.title,
            cleaned_body=classification.cleaned_body,
            project_hint=classification.project_hint,
            target_entity_id="session:lifeos-ops",
            inform_id=inform_id,
            detail="Dispatched asynchronously to local session:lifeos-ops.",
        )

    async def ingest_audio_bytes(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice-note.wav",
        mime_type: str | None = None,
        source: VoiceNoteSource = "api",
        language: str | None = None,
        signal_explicit_cue_only: bool | None = None,
        forward_chat: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> VoiceNoteIngestResponse:
        """Transcribe raw audio bytes via ``/v1/audio/dictations`` and route the cleaned transcript."""
        transcript = await self.transcribe_audio_bytes(
            audio_bytes,
            filename=filename,
            mime_type=mime_type,
            language=language,
        )
        return await self.route_transcript(
            transcript,
            source=source,
            signal_explicit_cue_only=signal_explicit_cue_only,
            forward_chat=forward_chat,
            metadata=metadata,
        )

    async def ingest(
        self,
        req: VoiceNoteIngestRequest,
        *,
        forward_chat: bool = True,
    ) -> VoiceNoteIngestResponse:
        """Ingest a ``VoiceNoteIngestRequest`` (cleaned transcript, attachment_id, or audio_path)."""
        if req.transcript and req.transcript.strip():
            return await self.route_transcript(
                req.transcript,
                source=req.source,
                signal_explicit_cue_only=req.signal_explicit_cue_only,
                forward_chat=forward_chat,
                metadata=req.metadata,
            )

        if req.attachment_id and req.attachment_id.strip():
            if self._attachments is None:
                raise RuntimeError("Attachment store not configured")
            rec = await self._attachments.get(req.attachment_id.strip())
            if rec is None:
                raise FileNotFoundError(f"Attachment not found: {req.attachment_id}")
            audio_bytes = self._attachments.read_bytes(rec)
            return await self.ingest_audio_bytes(
                audio_bytes,
                filename=rec.filename,
                mime_type=rec.mime_type,
                source=req.source,
                language=req.language,
                signal_explicit_cue_only=req.signal_explicit_cue_only,
                forward_chat=forward_chat,
                metadata={**req.metadata, "attachment_id": rec.id},
            )

        assert req.audio_path is not None
        safe_path = self._resolve_safe_audio_path(req.audio_path)
        audio_bytes = safe_path.read_bytes()
        mime_type = mimetypes.guess_type(safe_path.name)[0] or "audio/wav"
        return await self.ingest_audio_bytes(
            audio_bytes,
            filename=safe_path.name,
            mime_type=mime_type,
            source=req.source,
            language=req.language,
            signal_explicit_cue_only=req.signal_explicit_cue_only,
            forward_chat=forward_chat,
            metadata={**req.metadata, "filename": safe_path.name},
        )


__all__ = [
    "VOICE_NOTE_CLASSIFICATION_SCHEMA",
    "VoiceNoteClassification",
    "VoiceNoteRouter",
    "parse_voice_note_classification",
]
