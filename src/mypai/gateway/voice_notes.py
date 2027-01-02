"""Unified 6-Channel ``AudioIntentRouter`` (3-stage audio intent & policy pipeline).

3-Stage Pipeline:
1. **Stage 1 — 0-LLM Deterministic Fast-Path:** Immediately handles deterministic
   patterns (``bodyscale`` weight/fat/muscle readings, explicit ``/bio``, ``/wish``,
   ``/board`` prefixes) with zero LLM latency.
2. **Stage 2 — ``GatewayLlmRunner`` + ``llguidance`` Multi-Intent JSON:** Routes
   ambiguous/natural transcripts through ``GatewayLlmRunner`` (propagating canonical
   ``CL-*`` call IDs into RAM-only ``LiveCallRegistry`` + numeric Postgres telemetry)
   using ``omp/agent/prompts/voice-note-router.md`` as sole prompt SSOT and strict
   multi-intent JSON schema (``biofeedback | board | wish | note | chat``).
3. **Stage 3 — Declarative ``CHANNEL_POLICY[channel_hint]``:** Enforces structural
   per-channel guarantees across all 6 canonical channels:
   - Ch. 1 ``desktop_dictate``: paste-only (zero Gateway side-effects, zero LLM).
   - Ch. 2 ``desktop_voice_note``: multi-intent allowed, ``Bauchbinde`` confirm via
     duck-typed ``DesktopBridgeClient.show_banner(...)`` on side-effects, Console
     pop on ``chat`` intent.
   - Ch. 3 ``desktop_live_voice`` (M24 seam): registered for M24 ``ChatAudioDock``.
   - Ch. 4 ``device_audionotes``: ``quiet_ledger_only=True``, ``emit_bauchbinde=False``,
     ``emit_signal_reply=False``, ``pop_console_on_chat=False`` — structurally
     impossible to emit per-item ``Bauchbinde`` or Signal spam.
   - Ch. 5 ``signal_voice_note``: pure biofeedback/scale -> ``body.jsonl`` + concise
     ``✅`` confirm; mixed prompt -> log side-effect + forward conversational remainder.
   - Ch. 6 ``passive_coach`` (M24 seam): ``allow_side_effects=False``,
     ``emit_bauchbinde=True`` — subtle coaching hints only, never silent writes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast

import httpx
from pydantic import BaseModel, Field

from mypai.gateway.backends import ChatController, ChatTurnInput
from mypai.gateway.biofeedback import (
    BioFeedbackSnapshotReader,
    build_biofeedback_request_from_intent,
    format_bio_log_confirmation,
    parse_bio_shorthand,
    parse_bodyscale_transcript,
)
from mypai.gateway.board_schemas import BoardCardCreateRequest
from mypai.gateway.config import DecisionConfidence, GatewayConfig
from mypai.gateway.decisions import build_llguidance_response_format
from mypai.gateway.gateway_llm import GatewayLlmRunner
from mypai.gateway.schemas import (
    BioFeedbackLogRequest,
    VoiceNoteIngestRequest,
    VoiceNoteSource,
)
from mypai.http_clients import strip_code_fence
from mypai.ids import PREFIX_CALL, new_entity_id, short_handle
from mypai.ingest.storage import load_storage_config
from mypai.media_client import LocalMediaClient
from mypai.privacy import contains_private_path_cue
from mypai.prompts import load_prompt_asset

if TYPE_CHECKING:
    from mypai.gateway.attachments import AttachmentStore
    from mypai.gateway.board import BoardService
    from mypai.gateway.channels.base import ChannelAdapter
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.informs import InformService
    from mypai.gateway.live_calls import LiveCallRegistry
    from mypai.gateway.sessions import NamedSessionManager

log = logging.getLogger(__name__)

AudioIntentRoute = Literal["biofeedback", "board", "wish", "note", "chat"]
AudioChannelHint = Literal[
    "desktop_dictate",
    "desktop_voice_note",
    "desktop_live_voice",
    "device_audionotes",
    "signal_voice_note",
    "passive_coach",
]

_VALID_ROUTES: frozenset[str] = frozenset({"biofeedback", "board", "wish", "note", "chat"})
_CONFIDENCE_RANK: dict[str, int] = {"low": 1, "medium": 2, "high": 3}
_VALID_FEEDBACK_SURFACES: frozenset[str] = frozenset(
    {"webui", "router-ui", "gtk4", "tray", "desktop", "console", "other"}
)

_PREFIX_BIO_RE = re.compile(r"^/bio(?:\s+(.+))?$", re.IGNORECASE | re.DOTALL)
_PREFIX_WISH_RE = re.compile(r"^/wish\s+(.+)$", re.IGNORECASE | re.DOTALL)
_PREFIX_BOARD_RE = re.compile(r"^/board\s+(.+)$", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True, slots=True)
class ChannelPolicy:
    """Declarative per-channel policy governing Stage 1-3 side-effects and notifications."""

    channel_hint: AudioChannelHint
    allow_side_effects: bool
    emit_bauchbinde: bool
    emit_signal_reply: bool
    pop_console_on_chat: bool
    quiet_ledger_only: bool
    allow_llm_routing: bool
    require_explicit_cue_for_filing: bool = False


CHANNEL_POLICY: dict[AudioChannelHint, ChannelPolicy] = {
    "desktop_dictate": ChannelPolicy(
        channel_hint="desktop_dictate",
        allow_side_effects=False,
        emit_bauchbinde=False,
        emit_signal_reply=False,
        pop_console_on_chat=False,
        quiet_ledger_only=False,
        allow_llm_routing=False,
    ),
    "desktop_voice_note": ChannelPolicy(
        channel_hint="desktop_voice_note",
        allow_side_effects=True,
        emit_bauchbinde=True,
        emit_signal_reply=False,
        pop_console_on_chat=True,
        quiet_ledger_only=False,
        allow_llm_routing=True,
    ),
    "desktop_live_voice": ChannelPolicy(
        channel_hint="desktop_live_voice",
        allow_side_effects=True,
        emit_bauchbinde=True,
        emit_signal_reply=False,
        pop_console_on_chat=True,
        quiet_ledger_only=False,
        allow_llm_routing=True,
    ),
    "device_audionotes": ChannelPolicy(
        channel_hint="device_audionotes",
        allow_side_effects=True,
        emit_bauchbinde=False,
        emit_signal_reply=False,
        pop_console_on_chat=False,
        quiet_ledger_only=True,
        allow_llm_routing=True,
    ),
    "signal_voice_note": ChannelPolicy(
        channel_hint="signal_voice_note",
        allow_side_effects=True,
        emit_bauchbinde=False,
        emit_signal_reply=True,
        pop_console_on_chat=False,
        quiet_ledger_only=False,
        allow_llm_routing=True,
        require_explicit_cue_for_filing=True,
    ),
    "passive_coach": ChannelPolicy(
        channel_hint="passive_coach",
        allow_side_effects=False,
        emit_bauchbinde=True,
        emit_signal_reply=False,
        pop_console_on_chat=False,
        quiet_ledger_only=False,
        allow_llm_routing=True,
    ),
}

_SOURCE_TO_CHANNEL_HINT: dict[str, AudioChannelHint] = {
    "desktop": "desktop_voice_note",
    "ui": "desktop_voice_note",
    "api": "desktop_voice_note",
    "syncthing": "device_audionotes",
    "signal": "signal_voice_note",
}

_CHANNEL_TO_SOURCE: dict[AudioChannelHint, VoiceNoteSource] = {
    "desktop_dictate": "desktop",
    "desktop_voice_note": "desktop",
    "desktop_live_voice": "desktop",
    "device_audionotes": "syncthing",
    "signal_voice_note": "signal",
    "passive_coach": "desktop",
}


def resolve_channel_hint(
    source: VoiceNoteSource = "api",
    *,
    channel_hint: AudioChannelHint | str | None = None,
    metadata: dict[str, Any] | None = None,
) -> AudioChannelHint:
    """Resolve and validate the canonical 6-channel ``AudioChannelHint``."""
    candidate = channel_hint
    if candidate is None and isinstance(metadata, dict):
        raw_meta = metadata.get("channel_hint")
        if isinstance(raw_meta, str) and raw_meta.strip():
            candidate = raw_meta.strip()
    if candidate is not None:
        cleaned = str(candidate).strip().lower()
        if cleaned not in CHANNEL_POLICY:
            raise ValueError(
                f"Unknown audio channel_hint {candidate!r}; expected one of {sorted(CHANNEL_POLICY)}"
            )
        return cleaned
    return _SOURCE_TO_CHANNEL_HINT.get(source, "desktop_voice_note")


_BIOFEEDBACK_INTENT_SCHEMA: dict[str, Any] = {
    "type": ["object", "null"],
    "properties": {
        "mind": {"type": ["integer", "null"], "minimum": -3, "maximum": 3},
        "body": {"type": ["integer", "null"], "minimum": 0, "maximum": 5},
        "regions": {"type": "array", "items": {"type": "string"}},
        "note": {"type": "string"},
        "weight_kg": {"type": ["number", "null"]},
        "body_fat_pct": {"type": ["number", "null"]},
        "muscle_mass_kg": {"type": ["number", "null"]},
    },
    "required": [
        "mind",
        "body",
        "regions",
        "note",
        "weight_kg",
        "body_fat_pct",
        "muscle_mass_kg",
    ],
    "additionalProperties": False,
}

_INTENT_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "route": {
            "type": "string",
            "enum": ["biofeedback", "board", "wish", "note", "chat"],
        },
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "title": {"type": "string"},
        "cleaned_body": {"type": "string"},
        "project_hint": {"type": ["string", "null"]},
        "biofeedback": _BIOFEEDBACK_INTENT_SCHEMA,
    },
    "required": [
        "route",
        "confidence",
        "title",
        "cleaned_body",
        "project_hint",
        "biofeedback",
    ],
    "additionalProperties": False,
}

VOICE_NOTE_CLASSIFICATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "intents": {
            "type": "array",
            "minItems": 1,
            "maxItems": 4,
            "items": _INTENT_ITEM_SCHEMA,
        }
    },
    "required": ["intents"],
    "additionalProperties": False,
}


@dataclass(frozen=True, slots=True)
class VoiceNoteClassification:
    """Validated structured intent from Stage 1 fast-path or Stage 2 multi-intent LLM."""

    route: AudioIntentRoute
    confidence: DecisionConfidence
    title: str
    cleaned_body: str
    project_hint: str | None = None
    biofeedback: dict[str, Any] | None = None
    biofeedback_req: BioFeedbackLogRequest | None = None
    parse_error: str | None = None


@dataclass(frozen=True, slots=True)
class MultiIntentClassification:
    """Validated multi-intent Stage 1/2 classification result."""

    intents: tuple[VoiceNoteClassification, ...]
    fast_path: bool = False
    call_id: str | None = None
    parse_error: str | None = None


class DispatchedAudioIntent(BaseModel):
    """Execution record for one intent processed through Stage 3."""

    route: AudioIntentRoute
    confidence: DecisionConfidence
    auto_filed: bool = False
    title: str = ""
    cleaned_body: str = ""
    project_hint: str | None = None
    target_entity_id: str | None = None
    inform_id: str | None = None
    detail: str = ""
    confirmation: str | None = None


class AudioIntentResponse(BaseModel):
    """Multi-intent Stage 3 outcome returned by ``AudioIntentRouter`` and ``POST /{v1,ui}/voice-notes``."""

    ok: bool = True
    route: AudioIntentRoute
    confidence: DecisionConfidence
    auto_filed: bool = False
    title: str = ""
    cleaned_body: str = ""
    project_hint: str | None = None
    target_entity_id: str | None = None
    inform_id: str | None = None
    detail: str = ""
    channel_hint: AudioChannelHint = "desktop_voice_note"
    intents: list[DispatchedAudioIntent] = Field(default_factory=list)
    fast_path: bool = False
    banner_emitted: bool = False
    pop_console: bool = False
    signal_reply: str | None = None
    signal_reply_sent: bool = False
    chat_remainder: str | None = None
    call_id: str | None = None


def _derive_fallback_title(text: str) -> str:
    compact = " ".join(text.split())
    if not compact:
        return "Voice note"
    if len(compact) <= 80:
        return compact
    return compact[:77].rstrip() + "..."


def _parse_single_intent_dict(
    parsed: Any,
    *,
    fallback_body: str,
    fallback_title: str,
) -> VoiceNoteClassification | None:
    if not isinstance(parsed, dict):
        return None
    raw_route = str(parsed.get("route") or "").strip().lower()
    raw_conf = str(parsed.get("confidence") or "").strip().lower()
    if raw_route not in _VALID_ROUTES or raw_conf not in _CONFIDENCE_RANK:
        return None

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
    raw_bio = parsed.get("biofeedback")
    bio_dict = dict(raw_bio) if isinstance(raw_bio, dict) else None

    return VoiceNoteClassification(
        route=cast(AudioIntentRoute, raw_route),
        confidence=cast(DecisionConfidence, raw_conf),
        title=title_str or fallback_title,
        cleaned_body=body_str,
        project_hint=hint_str,
        biofeedback=bio_dict,
    )


def parse_audio_intents(
    raw: str,
    *,
    fallback_transcript: str,
) -> MultiIntentClassification:
    """Strictly parse multi-intent JSON ``{"intents": [...]}``; any defect fails closed to ``chat``."""
    fallback_body = fallback_transcript.strip()
    fallback_title = _derive_fallback_title(fallback_body)

    def _fail(msg: str) -> MultiIntentClassification:
        return MultiIntentClassification(
            intents=(
                VoiceNoteClassification(
                    route="chat",
                    confidence="low",
                    title=fallback_title,
                    cleaned_body=fallback_body,
                    parse_error=msg,
                ),
            ),
            parse_error=msg,
        )

    cleaned = strip_code_fence(raw)
    if not cleaned:
        return _fail("Classifier returned empty output")
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return _fail(f"Classifier returned invalid JSON: {exc.msg}")

    if not isinstance(parsed, dict):
        return _fail("Classifier returned non-object JSON")

    raw_intents = parsed.get("intents")
    if not isinstance(raw_intents, list) or not raw_intents:
        return _fail("Classifier JSON missing non-empty 'intents' array")

    validated: list[VoiceNoteClassification] = []
    for item in raw_intents[:4]:
        entry = _parse_single_intent_dict(
            item,
            fallback_body=fallback_body,
            fallback_title=fallback_title,
        )
        if entry is None:
            return _fail(f"Invalid intent entry in classifier output: {item!r}")
        validated.append(entry)

    return MultiIntentClassification(intents=tuple(validated))


def parse_voice_note_classification(
    raw: str,
    *,
    fallback_transcript: str,
) -> VoiceNoteClassification:
    """Parse canonical multi-intent JSON and return the primary ``VoiceNoteClassification``."""
    multi = parse_audio_intents(raw, fallback_transcript=fallback_transcript)
    return multi.intents[0]


def match_deterministic_fast_path(
    transcript: str,
    *,
    bio_source: str = "voice",
) -> MultiIntentClassification | None:
    """Stage 1 — 0-LLM deterministic fast-path for ``/bio``, ``bodyscale``, ``/wish``, ``/board``."""
    clean = transcript.strip()
    if not clean:
        return None

    # 1. Explicit /bio prefix
    m_bio = _PREFIX_BIO_RE.match(clean)
    if m_bio:
        args = (m_bio.group(1) or "").strip()
        if args:
            try:
                bio_req = parse_bio_shorthand(clean, source=bio_source)
            except ValueError:
                return None
            return MultiIntentClassification(
                intents=(
                    VoiceNoteClassification(
                        route="biofeedback",
                        confidence="high",
                        title="BioFeedback log",
                        cleaned_body=args,
                        biofeedback_req=bio_req,
                    ),
                ),
                fast_path=True,
            )
        return None

    # 2. Explicit /wish prefix
    m_wish = _PREFIX_WISH_RE.match(clean)
    if m_wish:
        body = m_wish.group(1).strip()
        if body:
            return MultiIntentClassification(
                intents=(
                    VoiceNoteClassification(
                        route="wish",
                        confidence="high",
                        title=_derive_fallback_title(body),
                        cleaned_body=body,
                    ),
                ),
                fast_path=True,
            )

    # 3. Explicit /board prefix
    m_board = _PREFIX_BOARD_RE.match(clean)
    if m_board:
        body = m_board.group(1).strip()
        if body:
            return MultiIntentClassification(
                intents=(
                    VoiceNoteClassification(
                        route="board",
                        confidence="high",
                        title=_derive_fallback_title(body),
                        cleaned_body=body,
                    ),
                ),
                fast_path=True,
            )

    # 4. Natural 0-LLM bodyscale reading ("weight 78.4 fat 14.2 muscle 61.5")
    scale_req = parse_bodyscale_transcript(clean, source=bio_source)
    if scale_req is not None:
        return MultiIntentClassification(
            intents=(
                VoiceNoteClassification(
                    route="biofeedback",
                    confidence="high",
                    title="Bodyscale reading",
                    cleaned_body=clean,
                    biofeedback_req=scale_req,
                ),
            ),
            fast_path=True,
        )

    return None


@dataclass(slots=True)
class _DispatchState:
    dispatched: list[DispatchedAudioIntent] = field(default_factory=list)
    chat_parts: list[str] = field(default_factory=list)
    banner_snippets: list[str] = field(default_factory=list)
    signal_confirmations: list[str] = field(default_factory=list)


class AudioIntentRouter:
    """Unified 6-channel audio intent transcription, classification, and policy router."""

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
        biofeedback: BioFeedbackSnapshotReader | Any | None = None,
        gateway_llm: GatewayLlmRunner | None = None,
        live_calls: LiveCallRegistry | None = None,
        desktop_bridge: Any | None = None,
        channel: ChannelAdapter | Any | None = None,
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
        self._biofeedback = biofeedback
        self._gateway_llm = gateway_llm
        self._live_calls = live_calls
        self._desktop_bridge = desktop_bridge
        self._channel = channel
        self._http_client = http_client
        self._prompts_dir = prompts_dir
        self._allowed_audio_roots = allowed_audio_roots
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _get_gateway_llm(self) -> GatewayLlmRunner:
        if self._gateway_llm is None:
            self._gateway_llm = GatewayLlmRunner(
                self._cfg,
                db=self._db,
                live_calls=self._live_calls,
                event_bus=self._event_bus,
            )
        return self._gateway_llm

    @property
    def gateway_llm(self) -> GatewayLlmRunner:
        return self._get_gateway_llm()

    def _get_biofeedback_reader(self) -> Any:
        if self._biofeedback is None:
            self._biofeedback = BioFeedbackSnapshotReader(self._cfg.biofeedback)
        return self._biofeedback

    def _effective_audio_roots(self) -> list[Path]:
        if self._allowed_audio_roots is not None:
            raw_roots = list(self._allowed_audio_roots)
        else:
            raw_roots = [
                self._cfg.inbox_dir,
                self._cfg.syncthing.inbox_dir,
                self._cfg.attachments_dir,
            ]
            try:
                raw_roots.extend(load_storage_config().resolve_audionote_roots())
            except Exception:
                log.debug("Could not load storage.yml audionote roots", exc_info=True)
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

    def _resolve_safe_audio_path(self, raw_path: str, *, enforce_roots: bool = True) -> Path:
        """Resolve *raw_path* safely (rejects symlinks, empty/oversized files, and outside-root paths)."""
        cleaned = raw_path.strip()
        if not cleaned or "\x00" in cleaned:
            raise ValueError("Invalid audio_path")
        candidate = Path(cleaned).expanduser()
        if candidate.is_symlink():
            raise PermissionError("Symlinked audio_path is not allowed")
        resolved = Path(os.path.realpath(str(candidate)))
        if enforce_roots:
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
                    log.warning("AudioIntentRouter background task %s failed: %s", name, exc)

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
        call_id: str | None = None,
    ) -> str:
        """Transcribe raw audio bytes via ``LocalMediaClient.dictate_audio()``."""
        if not audio_bytes:
            raise ValueError("Audio payload is empty")
        if len(audio_bytes) > self._cfg.max_attachment_bytes:
            raise ValueError(
                f"Audio payload exceeds max size ({len(audio_bytes)} > {self._cfg.max_attachment_bytes} bytes)"
            )
        eff_mime = mime_type or mimetypes.guess_type(filename)[0] or "audio/wav"
        eff_call_id = (call_id or "").strip() or new_entity_id(PREFIX_CALL)
        media_client = LocalMediaClient(
            base_url=self._cfg.router_base_url,
            http_client=self._http_client,
            timeout_seconds=self._cfg.whisper_timeout_seconds,
            client_id="mypai",
            call_id=eff_call_id,
        )
        body = await media_client.dictate_audio(
            audio_bytes=audio_bytes,
            filename=filename,
            mime_type=eff_mime,
            model=self._cfg.whisper_model,
            language=(language or "auto").strip() or "auto",
            style="clean",
            call_id=eff_call_id,
        )
        transcript = str(body.get("text") or body.get("raw_text") or "").strip()
        if not transcript:
            raise ValueError("Dictation returned an empty transcript")
        return transcript

    async def classify_intents(
        self,
        transcript: str,
        *,
        source: VoiceNoteSource = "api",
        channel_hint: AudioChannelHint = "desktop_voice_note",
        signal_explicit_cue_only: bool = False,
    ) -> MultiIntentClassification:
        """Stage 2: Classify *transcript* via ``GatewayLlmRunner`` + ``llguidance`` multi-intent JSON."""
        clean_transcript = transcript.strip()
        if not clean_transcript:
            return MultiIntentClassification(
                intents=(
                    VoiceNoteClassification(
                        route="chat",
                        confidence="low",
                        title="Voice note",
                        cleaned_body="",
                        parse_error="Empty transcript",
                    ),
                ),
                parse_error="Empty transcript",
            )

        try:
            system_prompt = load_prompt_asset("voice-note-router.md", prompts_dir=self._prompts_dir)
        except Exception as exc:
            log.warning("Failed to load voice-note-router.md prompt: %s", exc)
            return MultiIntentClassification(
                intents=(
                    VoiceNoteClassification(
                        route="chat",
                        confidence="low",
                        title=_derive_fallback_title(clean_transcript),
                        cleaned_body=clean_transcript,
                        parse_error=f"Prompt load failed: {exc}",
                    ),
                ),
                parse_error=f"Prompt load failed: {exc}",
            )

        user_prompt = (
            f"source: {source}\n"
            f"channel_hint: {channel_hint}\n"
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
            "max_tokens": 640,
            "response_format": build_llguidance_response_format(
                "AudioIntentClassification",
                VOICE_NOTE_CLASSIFICATION_SCHEMA,
                strict=True,
            ),
        }
        try:
            runner = self._get_gateway_llm()
            llm_res = await runner.chat_completions(
                body,
                actor="voice_notes:classify",
                client_id="gateway-voice-notes",
                title=f"Audio intent ({channel_hint})",
                timeout=20.0,
                http_client=self._http_client,
                metadata={
                    "channel_hint": channel_hint,
                    "source": source,
                    "signal_explicit_cue_only": signal_explicit_cue_only,
                },
            )
            parsed = parse_audio_intents(llm_res.text, fallback_transcript=clean_transcript)
            return MultiIntentClassification(
                intents=parsed.intents,
                fast_path=False,
                call_id=llm_res.call_id,
                parse_error=parsed.parse_error,
            )
        except Exception as exc:
            log.warning(
                "AudioIntentRouter tiny classification failed (falling back to chat): %s", exc
            )
            return MultiIntentClassification(
                intents=(
                    VoiceNoteClassification(
                        route="chat",
                        confidence="low",
                        title=_derive_fallback_title(clean_transcript),
                        cleaned_body=clean_transcript,
                        parse_error=f"Classifier error: {exc}",
                    ),
                ),
                parse_error=f"Classifier error: {exc}",
            )

    async def classify(
        self,
        transcript: str,
        *,
        source: VoiceNoteSource = "api",
        channel_hint: AudioChannelHint | None = None,
        signal_explicit_cue_only: bool = False,
    ) -> VoiceNoteClassification:
        """Classify *transcript* and return the primary intent."""
        resolved_hint = resolve_channel_hint(source, channel_hint=channel_hint)
        multi = await self.classify_intents(
            transcript,
            source=source,
            channel_hint=resolved_hint,
            signal_explicit_cue_only=signal_explicit_cue_only,
        )
        return multi.intents[0]

    async def _send_quiet_inform(
        self,
        *,
        title: str,
        body: str,
        policy: ChannelPolicy,
        metadata: dict[str, Any] | None = None,
    ) -> str | None:
        if policy.quiet_ledger_only:
            return None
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

    async def _emit_bauchbinde(
        self,
        *,
        policy: ChannelPolicy,
        text: str,
        title: str = "Voice Note",
        level: str = "info",
        duration_ms: int = 4000,
    ) -> bool:
        """Emit sleek Bauchbinde insert strictly when allowed by ``ChannelPolicy``."""
        if not policy.emit_bauchbinde or policy.quiet_ledger_only:
            return False
        if not text.strip():
            return False
        show_banner = getattr(self._desktop_bridge, "show_banner", None)
        if not callable(show_banner):
            return False
        try:
            await show_banner(
                text.strip(),
                title=title,
                level=level,
                duration_ms=duration_ms,
                source="voice_note",
            )
            return True
        except Exception:
            log.debug("DesktopBridgeClient.show_banner failed for voice_note", exc_info=True)
            return False

    async def _emit_signal_confirmation(
        self,
        *,
        policy: ChannelPolicy,
        text: str,
        direct_send: bool,
    ) -> bool:
        """Send concise Signal confirmation strictly when allowed by ``ChannelPolicy``."""
        if not policy.emit_signal_reply or policy.quiet_ledger_only:
            return False
        if not direct_send or not text.strip():
            return False
        send_fn = getattr(self._channel, "send_message", None)
        if not callable(send_fn):
            return False
        try:
            await send_fn(text.strip(), text_mode="styled", no_urgent=True)
            return True
        except Exception:
            log.debug("Signal confirmation send failed for audio intent", exc_info=True)
            return False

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

    async def _dispatch_single_intent(
        self,
        item: VoiceNoteClassification,
        *,
        policy: ChannelPolicy,
        source: VoiceNoteSource,
        eff_signal_cue: bool,
        meta: dict[str, Any],
        state: _DispatchState,
    ) -> None:
        can_auto_file = (
            item.route != "chat"
            and item.parse_error is None
            and self._meets_auto_file_threshold(
                item.confidence,
                signal_explicit_cue_only=eff_signal_cue,
            )
        )
        if not can_auto_file:
            detail = item.parse_error or (
                f"Confidence {item.confidence!r} below auto-file threshold; "
                "forwarded to principal-chat."
                if item.route != "chat"
                else "Routed to principal-chat."
            )
            state.chat_parts.append(item.cleaned_body)
            state.dispatched.append(
                DispatchedAudioIntent(
                    route="chat",
                    confidence=item.confidence,
                    auto_filed=False,
                    title=item.title,
                    cleaned_body=item.cleaned_body,
                    project_hint=item.project_hint,
                    detail=detail,
                )
            )
            return

        if item.route == "biofeedback":
            bio_source = f"voice:{policy.channel_hint}"
            bio_req = item.biofeedback_req
            if bio_req is None:
                bio_req = build_biofeedback_request_from_intent(
                    item.biofeedback,
                    fallback_note=item.cleaned_body,
                    source=bio_source,
                )
            if not self._cfg.biofeedback.enabled or bio_req is None:
                state.chat_parts.append(item.cleaned_body)
                state.dispatched.append(
                    DispatchedAudioIntent(
                        route="chat",
                        confidence=item.confidence,
                        auto_filed=False,
                        title=item.title,
                        cleaned_body=item.cleaned_body,
                        project_hint=item.project_hint,
                        detail="BioFeedback disabled or unparseable; routed to principal-chat.",
                    )
                )
                return

            reader = self._get_biofeedback_reader()
            entry, _snap = reader.log_entry(bio_req)
            if self._event_bus is not None and hasattr(self._event_bus, "publish"):
                try:
                    self._event_bus.publish(
                        "biofeedback",
                        {
                            "action": "logged",
                            "date": entry.get("date"),
                            "kind": entry.get("kind"),
                            "channel_hint": policy.channel_hint,
                        },
                    )
                except Exception:
                    pass
            confirm_text = format_bio_log_confirmation(entry)
            entity_id = f"bio:{entry.get('date') or 'today'}:{entry.get('kind') or 'bio'}"
            inform_id = await self._send_quiet_inform(
                title="Voice note → BioFeedback",
                body=confirm_text,
                policy=policy,
                metadata={
                    "route": "biofeedback",
                    "channel_hint": policy.channel_hint,
                    "voice_note_source": source,
                },
            )
            await self._log_audit_event(
                "voice_note_routed",
                f"Audio ({policy.channel_hint}) logged biofeedback ({entry.get('kind')}) -> body.jsonl",
                {
                    "route": "biofeedback",
                    "target_entity_id": entity_id,
                    "channel_hint": policy.channel_hint,
                    "source": source,
                },
            )
            state.banner_snippets.append(confirm_text.replace("**", "").replace("`", ""))
            state.signal_confirmations.append(confirm_text)
            state.dispatched.append(
                DispatchedAudioIntent(
                    route="biofeedback",
                    confidence=item.confidence,
                    auto_filed=True,
                    title=item.title,
                    cleaned_body=item.cleaned_body,
                    project_hint=item.project_hint,
                    target_entity_id=entity_id,
                    inform_id=inform_id,
                    detail="Logged to USER/STATE/body.jsonl.",
                    confirmation=confirm_text,
                )
            )
            return

        if item.route == "board":
            if self._board is None:
                state.chat_parts.append(item.cleaned_body)
                state.dispatched.append(
                    DispatchedAudioIntent(
                        route="chat",
                        confidence=item.confidence,
                        auto_filed=False,
                        title=item.title,
                        cleaned_body=item.cleaned_body,
                        project_hint=item.project_hint,
                        detail="Work Board service unavailable; fell back to principal-chat.",
                    )
                )
                return

            card_meta: dict[str, Any] = {
                "origin": "voice-note",
                "voice_note_source": source,
                "channel_hint": policy.channel_hint,
                **meta,
            }
            if item.project_hint:
                card_meta["project_hint"] = item.project_hint
            card_req = BoardCardCreateRequest(
                title=item.title,
                description=item.cleaned_body,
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
                body=f"🎙️ Voice note → Work Board ({card_short}): {item.title}",
                policy=policy,
                metadata={
                    "route": "board",
                    "board_card_id": card_id,
                    "voice_note_source": source,
                    "channel_hint": policy.channel_hint,
                },
            )
            await self._log_audit_event(
                "voice_note_routed",
                f"Voice note ({policy.channel_hint}) filed to Work Board {card_short}: {item.title}",
                {
                    "route": "board",
                    "target_entity_id": card_id,
                    "channel_hint": policy.channel_hint,
                    "source": source,
                },
            )
            confirm = f"✅ Work Board ({card_short}): {item.title}"
            state.banner_snippets.append(f"Work Board ({card_short}): {item.title}")
            state.signal_confirmations.append(confirm)
            state.dispatched.append(
                DispatchedAudioIntent(
                    route="board",
                    confidence=item.confidence,
                    auto_filed=True,
                    title=item.title,
                    cleaned_body=item.cleaned_body,
                    project_hint=item.project_hint,
                    target_entity_id=card_id or None,
                    inform_id=inform_id,
                    detail=f"Filed Work Board idea {card_short} ({self._cfg.voice_notes.default_board_privacy}).",
                    confirmation=confirm,
                )
            )
            return

        if item.route == "wish":
            raw_route = str(meta["route"]) if isinstance(meta.get("route"), str) else None
            if (
                contains_private_path_cue(item.title)
                or contains_private_path_cue(item.cleaned_body)
                or contains_private_path_cue(item.project_hint)
                or contains_private_path_cue(raw_route)
            ):
                await self._log_audit_event(
                    "voice_note_wish_refused",
                    f"Refused wish-queue write from voice note ({policy.channel_hint}) due to private LifeOS path cue",
                    {
                        "source": source,
                        "channel_hint": policy.channel_hint,
                        "route_requested": "wish",
                    },
                )
                state.chat_parts.append(item.cleaned_body)
                state.dispatched.append(
                    DispatchedAudioIntent(
                        route="chat",
                        confidence=item.confidence,
                        auto_filed=False,
                        title=item.title,
                        cleaned_body=item.cleaned_body,
                        project_hint=item.project_hint,
                        detail="Refused wish queue write containing private LifeOS path cue; routed to principal-chat.",
                    )
                )
                return

            if self._board is None:
                state.chat_parts.append(item.cleaned_body)
                state.dispatched.append(
                    DispatchedAudioIntent(
                        route="chat",
                        confidence=item.confidence,
                        auto_filed=False,
                        title=item.title,
                        cleaned_body=item.cleaned_body,
                        project_hint=item.project_hint,
                        detail="Work Board service unavailable; fell back to principal-chat.",
                    )
                )
                return

            raw_surface = str(meta.get("surface") or "webui").strip().lower()
            eff_surface = raw_surface if raw_surface in _VALID_FEEDBACK_SURFACES else "other"
            wish_meta: dict[str, Any] = {
                "origin": "ui_wish",
                "source": "voice",
                "wish_source": "voice",
                "voice_note_source": source,
                "channel_hint": policy.channel_hint,
                "surface": eff_surface,
                **meta,
            }
            if raw_route:
                wish_meta["route"] = raw_route
            if item.project_hint:
                wish_meta["project_hint"] = item.project_hint
            att_ids: list[str] = []
            for key in ("attachment_ids", "screenshot_attachment_ids"):
                raw_list = meta.get(key)
                if isinstance(raw_list, list):
                    att_ids.extend(str(val).strip() for val in raw_list if str(val).strip())
            for key in ("attachment_id", "screenshot_attachment_id"):
                raw_single = meta.get(key)
                if isinstance(raw_single, str) and raw_single.strip():
                    att_ids.append(raw_single.strip())
            if att_ids:
                wish_meta["attachment_ids"] = list(dict.fromkeys(att_ids))

            wish_card_req = BoardCardCreateRequest(
                title=item.title,
                description=item.cleaned_body,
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
                body=f"🎙️ Voice note → Work Board UI Wish ({card_short}): {item.title}",
                policy=policy,
                metadata={
                    "route": "wish",
                    "board_card_id": card_id,
                    "wish_source": "voice",
                    "voice_note_source": source,
                    "channel_hint": policy.channel_hint,
                },
            )
            await self._log_audit_event(
                "voice_note_routed",
                f"Voice note ({policy.channel_hint}) filed UI wish to Work Board {card_short}: {item.title}",
                {
                    "route": "wish",
                    "target_entity_id": card_id,
                    "wish_source": "voice",
                    "channel_hint": policy.channel_hint,
                    "source": source,
                },
            )
            confirm = f"✅ UI Wish ({card_short}): {item.title}"
            state.banner_snippets.append(f"UI Wish ({card_short}): {item.title}")
            state.signal_confirmations.append(confirm)
            state.dispatched.append(
                DispatchedAudioIntent(
                    route="wish",
                    confidence=item.confidence,
                    auto_filed=True,
                    title=item.title,
                    cleaned_body=item.cleaned_body,
                    project_hint=item.project_hint,
                    target_entity_id=card_id or None,
                    inform_id=inform_id,
                    detail=f"Filed UI wish {card_short} to Work Board ideas.",
                    confirmation=confirm,
                )
            )
            return

        # route == "note": local async dispatch to session:lifeos-ops
        if self._sessions is None or self._sessions.get("lifeos-ops") is None:
            state.chat_parts.append(item.cleaned_body)
            state.dispatched.append(
                DispatchedAudioIntent(
                    route="chat",
                    confidence=item.confidence,
                    auto_filed=False,
                    title=item.title,
                    cleaned_body=item.cleaned_body,
                    project_hint=item.project_hint,
                    detail="session:lifeos-ops unavailable; fell back to principal-chat.",
                )
            )
            return

        hint_line = f"\nProject hint: {item.project_hint}" if item.project_hint else ""
        ops_message = (
            f"[Voice Note -> Local LifeOS Filing | source={source} | channel={policy.channel_hint}]\n"
            f"Title: {item.title}{hint_line}\n\n"
            f"{item.cleaned_body}\n\n"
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
            body=f"🎙️ Voice note → LifeOS Note (`session:lifeos-ops`): {item.title}",
            policy=policy,
            metadata={
                "route": "note",
                "target_session": "session:lifeos-ops",
                "project_hint": item.project_hint,
                "voice_note_source": source,
                "channel_hint": policy.channel_hint,
            },
        )
        await self._log_audit_event(
            "voice_note_routed",
            f"Voice note ({policy.channel_hint}) dispatched locally to session:lifeos-ops: {item.title}",
            {
                "route": "note",
                "target_entity_id": "session:lifeos-ops",
                "project_hint": item.project_hint,
                "channel_hint": policy.channel_hint,
                "source": source,
            },
        )
        confirm = f"✅ LifeOS Note: {item.title}"
        state.banner_snippets.append(f"LifeOS Note: {item.title}")
        state.signal_confirmations.append(confirm)
        state.dispatched.append(
            DispatchedAudioIntent(
                route="note",
                confidence=item.confidence,
                auto_filed=True,
                title=item.title,
                cleaned_body=item.cleaned_body,
                project_hint=item.project_hint,
                target_entity_id="session:lifeos-ops",
                inform_id=inform_id,
                detail="Dispatched asynchronously to local session:lifeos-ops.",
                confirmation=confirm,
            )
        )

    async def route_transcript(
        self,
        transcript: str,
        *,
        source: VoiceNoteSource = "api",
        channel_hint: AudioChannelHint | str | None = None,
        signal_explicit_cue_only: bool | None = None,
        forward_chat: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> AudioIntentResponse:
        """Run the 3-stage AudioIntentRouter pipeline and enforce ``CHANNEL_POLICY``."""
        clean_input = transcript.strip()
        if not clean_input:
            raise ValueError("Transcript must not be empty")

        meta = dict(metadata or {})
        resolved_hint = resolve_channel_hint(source, channel_hint=channel_hint, metadata=meta)
        policy = CHANNEL_POLICY[resolved_hint]

        # Ch. 1 (desktop_dictate): strictly paste-only, zero Gateway LLM or side-effects.
        if not policy.allow_llm_routing and not policy.allow_side_effects:
            return AudioIntentResponse(
                ok=True,
                route="chat",
                confidence="low",
                auto_filed=False,
                channel_hint=policy.channel_hint,
                title=_derive_fallback_title(clean_input),
                cleaned_body=clean_input,
                detail=(
                    f"Channel {policy.channel_hint!r} is paste-only; "
                    "zero LLM routing and zero side-effects."
                ),
            )

        if not self._cfg.voice_notes.enabled:
            if policy.allow_side_effects and forward_chat:
                await self._forward_to_chat(clean_input, source=source)
            return AudioIntentResponse(
                ok=True,
                route="chat",
                confidence="low",
                auto_filed=False,
                channel_hint=policy.channel_hint,
                title=_derive_fallback_title(clean_input),
                cleaned_body=clean_input,
                pop_console=policy.pop_console_on_chat,
                chat_remainder=clean_input if policy.allow_side_effects else None,
                detail="Voice-note router disabled; forwarded to principal-chat.",
            )

        eff_signal_cue = (
            bool(signal_explicit_cue_only)
            if signal_explicit_cue_only is not None
            else (
                policy.require_explicit_cue_for_filing
                and self._cfg.voice_notes.signal_explicit_cue_only
            )
        )

        # Stage 1: 0-LLM deterministic fast-path (bodyscale, /bio, /wish, /board)
        multi = match_deterministic_fast_path(
            clean_input,
            bio_source=f"voice:{policy.channel_hint}",
        )

        # Stage 2: GatewayLlmRunner + llguidance multi-intent JSON
        if multi is None and policy.allow_llm_routing:
            multi = await self.classify_intents(
                clean_input,
                source=source,
                channel_hint=policy.channel_hint,
                signal_explicit_cue_only=eff_signal_cue,
            )
        elif multi is None:
            multi = MultiIntentClassification(
                intents=(
                    VoiceNoteClassification(
                        route="chat",
                        confidence="low",
                        title=_derive_fallback_title(clean_input),
                        cleaned_body=clean_input,
                    ),
                ),
            )

        # Stage 3: Ch. 6 (passive_coach) or any no-side-effects policy -> NEVER silent writes.
        if not policy.allow_side_effects:
            primary = multi.intents[0]
            advisory_intents = [
                DispatchedAudioIntent(
                    route=item.route,
                    confidence=item.confidence,
                    auto_filed=False,
                    title=item.title,
                    cleaned_body=item.cleaned_body,
                    project_hint=item.project_hint,
                    detail=f"Advisory only ({policy.channel_hint} forbids side-effects).",
                )
                for item in multi.intents
            ]
            banner_emitted = False
            if policy.emit_bauchbinde and primary.title:
                banner_emitted = await self._emit_bauchbinde(
                    policy=policy,
                    text=primary.title,
                    title="Passive Coach",
                    level="info",
                    duration_ms=4000,
                )
            return AudioIntentResponse(
                ok=True,
                route=primary.route,
                confidence=primary.confidence,
                auto_filed=False,
                channel_hint=policy.channel_hint,
                title=primary.title,
                cleaned_body=primary.cleaned_body,
                project_hint=primary.project_hint,
                intents=advisory_intents,
                fast_path=multi.fast_path,
                banner_emitted=banner_emitted,
                pop_console=False,
                signal_reply=None,
                signal_reply_sent=False,
                chat_remainder=None,
                call_id=multi.call_id,
                detail=f"Channel {policy.channel_hint!r} forbids side-effects; zero writes performed.",
            )

        # Stage 3: Side-effect-capable channels dispatch each intent independently
        state = _DispatchState()
        for item in multi.intents:
            await self._dispatch_single_intent(
                item,
                policy=policy,
                source=source,
                eff_signal_cue=eff_signal_cue,
                meta=meta,
                state=state,
            )

        chat_remainder = "\n".join(p.strip() for p in state.chat_parts if p.strip()).strip() or None
        if chat_remainder and forward_chat:
            await self._forward_to_chat(chat_remainder, source=source)

        filed = [d for d in state.dispatched if d.auto_filed]
        primary_dispatch = filed[0] if filed else state.dispatched[0]

        banner_emitted = False
        if filed and policy.emit_bauchbinde and state.banner_snippets:
            banner_text = " · ".join(state.banner_snippets)
            banner_title = "Voice Note" if len(filed) == 1 else f"Voice Note ({len(filed)} actions)"
            banner_emitted = await self._emit_bauchbinde(
                policy=policy,
                text=banner_text,
                title=banner_title,
                level="info",
                duration_ms=4000,
            )

        signal_reply: str | None = None
        signal_reply_sent = False
        if filed and policy.emit_signal_reply and state.signal_confirmations:
            signal_reply = "\n".join(state.signal_confirmations)
            signal_reply_sent = await self._emit_signal_confirmation(
                policy=policy,
                text=signal_reply,
                direct_send=forward_chat,
            )

        pop_console = bool(policy.pop_console_on_chat and chat_remainder is not None)
        detail = (
            " | ".join(d.detail for d in state.dispatched if d.detail)
            if len(state.dispatched) > 1
            else primary_dispatch.detail
        )

        return AudioIntentResponse(
            ok=True,
            route=primary_dispatch.route,
            confidence=primary_dispatch.confidence,
            auto_filed=bool(filed),
            channel_hint=policy.channel_hint,
            title=primary_dispatch.title,
            cleaned_body=primary_dispatch.cleaned_body,
            project_hint=primary_dispatch.project_hint,
            target_entity_id=primary_dispatch.target_entity_id,
            inform_id=primary_dispatch.inform_id,
            detail=detail,
            intents=state.dispatched,
            fast_path=multi.fast_path,
            banner_emitted=banner_emitted,
            pop_console=pop_console,
            signal_reply=signal_reply,
            signal_reply_sent=signal_reply_sent,
            chat_remainder=chat_remainder,
            call_id=multi.call_id,
        )

    async def ingest_audio_bytes(
        self,
        audio_bytes: bytes,
        *,
        filename: str = "voice-note.wav",
        mime_type: str | None = None,
        source: VoiceNoteSource = "api",
        channel_hint: AudioChannelHint | str | None = None,
        language: str | None = None,
        signal_explicit_cue_only: bool | None = None,
        forward_chat: bool = True,
        metadata: dict[str, Any] | None = None,
    ) -> AudioIntentResponse:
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
            channel_hint=channel_hint,
            signal_explicit_cue_only=signal_explicit_cue_only,
            forward_chat=forward_chat,
            metadata=metadata,
        )

    async def process_audio_file(
        self,
        audio_path: str | Path,
        *,
        channel_hint: AudioChannelHint = "device_audionotes",
        source: VoiceNoteSource | None = None,
        language: str | None = None,
        signal_explicit_cue_only: bool | None = None,
        forward_chat: bool = False,
        metadata: dict[str, Any] | None = None,
        validate_root: bool = True,
    ) -> AudioIntentResponse:
        """Transcribe and route a local audio file with an explicit ``channel_hint`` (W2-C seam)."""
        resolved_hint = resolve_channel_hint(
            source or _CHANNEL_TO_SOURCE[channel_hint],
            channel_hint=channel_hint,
            metadata=metadata,
        )
        eff_source: VoiceNoteSource = source or _CHANNEL_TO_SOURCE[resolved_hint]
        safe_path = self._resolve_safe_audio_path(str(audio_path), enforce_roots=validate_root)
        audio_bytes = safe_path.read_bytes()
        mime_type = mimetypes.guess_type(safe_path.name)[0] or "audio/wav"
        eff_meta = {**(metadata or {}), "filename": safe_path.name, "channel_hint": resolved_hint}
        return await self.ingest_audio_bytes(
            audio_bytes,
            filename=safe_path.name,
            mime_type=mime_type,
            source=eff_source,
            channel_hint=resolved_hint,
            language=language,
            signal_explicit_cue_only=signal_explicit_cue_only,
            forward_chat=forward_chat,
            metadata=eff_meta,
        )

    async def ingest(
        self,
        req: VoiceNoteIngestRequest,
        *,
        forward_chat: bool = True,
        channel_hint: AudioChannelHint | str | None = None,
    ) -> AudioIntentResponse:
        """Ingest a ``VoiceNoteIngestRequest`` (cleaned transcript, attachment_id, or audio_path)."""
        eff_hint = resolve_channel_hint(
            req.source,
            channel_hint=channel_hint,
            metadata=req.metadata,
        )
        if req.transcript and req.transcript.strip():
            return await self.route_transcript(
                req.transcript,
                source=req.source,
                channel_hint=eff_hint,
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
                channel_hint=eff_hint,
                language=req.language,
                signal_explicit_cue_only=req.signal_explicit_cue_only,
                forward_chat=forward_chat,
                metadata={**req.metadata, "attachment_id": rec.id},
            )

        assert req.audio_path is not None
        return await self.process_audio_file(
            req.audio_path,
            channel_hint=eff_hint,
            source=req.source,
            language=req.language,
            signal_explicit_cue_only=req.signal_explicit_cue_only,
            forward_chat=forward_chat,
            metadata=req.metadata,
            validate_root=True,
        )


VoiceNoteRouter = AudioIntentRouter

__all__ = [
    "AudioChannelHint",
    "AudioIntentResponse",
    "AudioIntentRoute",
    "AudioIntentRouter",
    "CHANNEL_POLICY",
    "ChannelPolicy",
    "DispatchedAudioIntent",
    "MultiIntentClassification",
    "VOICE_NOTE_CLASSIFICATION_SCHEMA",
    "VoiceNoteClassification",
    "VoiceNoteRouter",
    "match_deterministic_fast_path",
    "parse_audio_intents",
    "parse_voice_note_classification",
    "resolve_channel_hint",
]
