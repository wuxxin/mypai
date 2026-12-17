"""Pydantic request/response schemas and metadata helpers for the Principal Gateway HTTP API."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator
from starlette.requests import Request

from mypai.gateway.config import GatewayConfig

CallerType = Literal["workflow", "interactive-terminal", "headless-harness", "interactive-gui"]
LlmOrigin = Literal["cloud", "local"]

_RESERVED_METADATA_KEYS: frozenset[str] = frozenset(
    {"system_op", "delegation_verdict", "was_parked", "desktop_answers", "approver"}
)
_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_VALID_CALLER_TYPES = frozenset(
    {"workflow", "interactive-terminal", "headless-harness", "interactive-gui"}
)
_VALID_LLM_ORIGINS = frozenset({"cloud", "local"})


def strip_reserved_metadata(metadata: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in metadata.items() if k not in _RESERVED_METADATA_KEYS}


def validate_callback_url(url: str | None) -> str | None:
    if url is None:
        return None
    cleaned = url.strip()
    if not cleaned:
        return None
    parsed = urlparse(cleaned)
    if parsed.scheme == "dagu":
        parts = [p for p in (parsed.netloc, *parsed.path.split("/")) if p]
        if len(parts) < 3 or any(p in (".", "..") for p in parts):
            raise ValueError("Invalid dagu:// callback_url (expected dagu://<dag>/<run>/<step>)")
        return cleaned
    if parsed.scheme == "http" and (parsed.hostname or "").lower() in _LOOPBACK_HOSTS:
        return cleaned
    raise ValueError("callback_url must use dagu:// or loopback http:// (127.0.0.1/localhost/::1)")


def validate_notification_attachment(raw_path: str, *, config: GatewayConfig) -> str:
    try:
        resolved = Path(raw_path).expanduser().resolve(strict=True)
    except OSError as exc:
        raise ValueError(f"Attachment not found or unreadable: {raw_path}") from exc
    if not resolved.is_file():
        raise ValueError(f"Attachment is not a regular file: {raw_path}")
    allowed_roots = (
        (Path.home() / "agent-shared").resolve(),
        config.inbox_dir.expanduser().resolve(),
        config.syncthing.inbox_dir.expanduser().resolve(),
    )
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise ValueError(
            "Attachment path must reside under ~/agent-shared, gateway inbox_dir, or syncthing inbox_dir"
        )
    size = resolved.stat().st_size
    if size > config.max_attachment_bytes:
        raise ValueError(
            f"Attachment exceeds max_attachment_bytes ({size} > {config.max_attachment_bytes})"
        )
    return str(resolved)


class NotificationRequest(BaseModel):
    text: str = ""
    mode: Literal["text", "markdown", "structured"] = "text"
    title: str | None = None
    description: str = ""
    icon: str = ""
    fields: dict[str, str] = Field(default_factory=dict)
    footer: str = ""
    spoiler: str = ""
    markdown: bool = False
    attachments: list[str] = Field(default_factory=list)
    voice_text: str = ""
    voice: str | None = None
    voice_model: str | None = None
    idempotency_key: str | None = None
    source: str = "api"
    priority: Literal["normal", "high"] = "normal"
    ui_surface: dict[str, Any] | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class AskCreateRequest(BaseModel):
    source: str = "api"
    question: str = Field(min_length=1)
    options: list[str] = Field(default_factory=list)
    allow_multiple: bool = False
    free_text: bool = False
    default_option: str | None = None
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    ui_surface: dict[str, Any] | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class ApprovalCreateRequest(BaseModel):
    source: str = "api"
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    risk: Literal["normal", "high"] = "normal"
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    callback_url: str | None = None
    action_hash: str | None = None
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None

    @field_validator("callback_url")
    @classmethod
    def _check_callback_url(cls, v: str | None) -> str | None:
        return validate_callback_url(v)


class ApprovalResolveRequest(BaseModel):
    decision: Literal["approved", "denied", "cancelled"]
    resolved_by: str = "api"
    note: str | None = None


class ConversationStartRequest(BaseModel):
    source: str = "lifeos"
    topic: str = Field(min_length=1)
    message: str = Field(min_length=1)
    markdown: bool = True
    context_ref: dict[str, Any] = Field(default_factory=dict)
    ttl_seconds: int | None = Field(default=None, ge=60, le=604800)
    idempotency_key: str | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class ReactionRequest(BaseModel):
    emoji: str = Field(min_length=1)
    target_ts: int | None = None
    remove: bool = False


class SystemRestartRequest(BaseModel):
    unit: str = Field(min_length=1)
    source: str = "agent:/system"
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class SystemUpgradeRequest(BaseModel):
    target: str = "mypai"
    source: str = "agent:/system"
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None


class SessionSendRequest(BaseModel):
    message: str = Field(min_length=1)
    mode: Literal["prompt", "steer", "follow_up"] = "prompt"
    wait_reply: bool = True
    timeout_s: int = Field(default=120, ge=5, le=1800)


class DesktopPresenceUpdateRequest(BaseModel):
    active: bool
    idle_ms: int = Field(default=0, ge=0)
    locked: bool = False
    dnd: bool = False
    connected: bool = True


class ManualDndRequest(BaseModel):
    enabled: bool
    duration_seconds: float | None = Field(default=None, ge=1.0, le=86400.0)


class AskAnswerRequest(BaseModel):
    selected_options: list[str] = Field(default_factory=list)
    answer: str | None = None
    answers: dict[str, Any] = Field(default_factory=dict)
    resolved_by: str = "desktop"


class DesktopDismissedRequest(BaseModel):
    request_id: str = Field(min_length=1)
    kind: Literal["approval", "ask"] = "approval"
    notification_id: int | None = None


def resolve_caller_meta(
    request: Request,
    *,
    source: str,
    caller_type: str | None,
    llm: str | None,
    default_source: str = "api",
) -> tuple[str, str | None, str | None]:
    eff_source = source
    hdr_source = request.headers.get("x-mypai-caller-source", "").strip()
    if hdr_source and (not eff_source or eff_source == default_source):
        eff_source = hdr_source
    eff_type = caller_type
    if not eff_type:
        hdr_type = request.headers.get("x-mypai-caller-type", "").strip()
        if hdr_type in _VALID_CALLER_TYPES:
            eff_type = hdr_type
    eff_llm = llm
    if not eff_llm:
        hdr_llm = request.headers.get("x-mypai-caller-llm", "").strip()
        if hdr_llm in _VALID_LLM_ORIGINS:
            eff_llm = hdr_llm
    return eff_source, eff_type, eff_llm


def resolve_session_meta(
    request: Request,
    *,
    session_id: str | None = None,
    session_title: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    raw_sid = session_id or request.headers.get("x-mypai-session-id")
    if not raw_sid and isinstance(metadata, dict):
        meta_sid = metadata.get("session_id")
        if isinstance(meta_sid, str):
            raw_sid = meta_sid
    eff_sid = raw_sid.strip()[:128] if isinstance(raw_sid, str) and raw_sid.strip() else None

    raw_title = session_title or request.headers.get("x-mypai-session-title")
    if not raw_title and isinstance(metadata, dict):
        meta_title = metadata.get("session_title")
        if isinstance(meta_title, str):
            raw_title = meta_title
    eff_title = (
        " ".join(raw_title.split())[:200]
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )
    return eff_sid, eff_title
