"""Pydantic request/response schemas and metadata helpers for the Principal Gateway HTTP API."""

from __future__ import annotations

from typing import Annotated, Any, Literal, Protocol
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator
from starlette.requests import Request

from mypai.gateway.config import DecisionConfidence, DecisionOriginType, RoutingMode

CallerType = Literal[
    "workflow", "interactive-terminal", "headless-harness", "interactive-gui", "session"
]
LlmOrigin = Literal["cloud", "local"]
TargetChannel = Literal["auto", "messenger", "desktop"]
SourceChannel = Literal[
    "messenger", "ui", "terminal", "webui", "console", "signal", "api", "syncthing"
]
ChatSourceChannel = Literal["webui", "console", "signal"]
ChatTurnKind = Literal[
    "chat",
    "slash_command",
    "starter",
    "action_resolution",
    "inform_ack",
    "media_inbound",
]
ReadChannel = Literal["desktop", "messenger", "ui", "terminal", "webui", "console", "signal"]
GatewayTokenRole = Literal[
    "admin",
    "admin-cloud",
    "coordinator",
    "peer",
    "peer-cloud",
    "limited",
    "dagu-internal",
    "desktop-bridge",
]
GatewayRoleTokenId = Literal[
    "token:admin",
    "token:admin-cloud",
    "token:coordinator",
    "token:peer",
    "token:peer-cloud",
    "token:limited",
    "token:dagu-internal",
    "token:desktop-bridge",
]
ROLE_TOKEN_IDS: tuple[GatewayRoleTokenId, ...] = (
    "token:admin",
    "token:admin-cloud",
    "token:coordinator",
    "token:peer",
    "token:peer-cloud",
    "token:limited",
    "token:dagu-internal",
    "token:desktop-bridge",
)
CLOUD_RESTRICTED_TOKEN_IDS: frozenset[GatewayRoleTokenId] = frozenset(
    {
        "token:admin-cloud",
        "token:peer-cloud",
        "token:limited",
    }
)
CLOUD_RESTRICTED_ROLES: frozenset[GatewayTokenRole] = frozenset(
    {
        "admin-cloud",
        "peer-cloud",
        "limited",
    }
)
InformTier = Literal["work_complete", "alert", "info"]
AttentionUrgency = Literal["low", "normal", "urgent"]
CallState = Literal["idle", "ringing", "talking"]
AttentionItemKind = Literal["approval", "ask", "board_plan", "board_review", "inform"]
InformInteractionMode = Literal["none", "confirm", "reactions"]
InformDeliveryStatus = Literal[
    "delivered", "queued_desktop", "queued_messenger", "suppressed", "failed"
]
OnUnreadTimeout = Literal["callback", "escalate_messenger", "noop"]
RoutingReason = Literal[
    "desktop_present",
    "sticky_messenger",
    "channel_requested",
    "dnd_deferred",
    "silent_hours_deferred",
    "call_hold_deferred",
    "in_meeting_deferred",
    "low_urgency_quiet",
    "alert_bypass",
    "work_complete_suppressed",
    "workflow_cooldown_suppressed",
    "controller_delegated",
    "decision_delegated",
]

_RESERVED_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "system_op",
        "delegation_verdict",
        "form_answers",
        "desktop_answers",
        "approver",
    }
)


def resolve_inform_urgency(
    tier: InformTier = "info",
    urgency: AttentionUrgency | None = None,
) -> AttentionUrgency:
    """Resolve effective inform urgency (work_complete->low, info->low, alert->urgent)."""
    if urgency is not None:
        return urgency
    if tier == "alert":
        return "urgent"
    return "low"


def resolve_ask_urgency(urgency: AttentionUrgency | None = None) -> AttentionUrgency:
    """Resolve effective ask urgency (defaults to normal)."""
    return urgency if urgency is not None else "normal"


def resolve_approval_urgency(
    risk: Literal["normal", "high"] = "normal",
    urgency: AttentionUrgency | None = None,
) -> AttentionUrgency:
    """Resolve effective approval urgency (risk='high' always enforces 'urgent')."""
    if risk == "high":
        return "urgent"
    return urgency if urgency is not None else "normal"


_LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_VALID_CALLER_TYPES = frozenset(
    {"workflow", "interactive-terminal", "headless-harness", "interactive-gui", "session"}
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


class InformAckAction(BaseModel):
    type: Literal["ack"] = "ack"


class InformSessionAction(BaseModel):
    type: Literal["session"] = "session"
    session: str = Field(default="principal-chat", min_length=1)
    prompt: str = Field(min_length=1)
    session_id: str | None = None
    quote_original: bool = True


class InformWorkflowAction(BaseModel):
    type: Literal["workflow"] = "workflow"
    workflow: str = Field(min_length=1)
    params: dict[str, Any] = Field(default_factory=dict)


class InformCallbackAction(BaseModel):
    type: Literal["callback"] = "callback"
    callback_url: str = Field(min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("callback_url")
    @classmethod
    def _check_callback_url(cls, v: str) -> str:
        validated = validate_callback_url(v)
        if not validated:
            raise ValueError("callback_url is required")
        return validated


InformAction = Annotated[
    InformAckAction | InformSessionAction | InformWorkflowAction | InformCallbackAction,
    Field(discriminator="type"),
]


class ConversationSeed(BaseModel):
    topic: str = Field(min_length=1)
    context_ref: dict[str, Any] = Field(default_factory=dict)
    system_hint: str | None = None


class LinkPreviewSpec(BaseModel):
    url: str = Field(min_length=1)
    title: str = Field(min_length=1)
    description: str | None = None
    thumbnail_path: str | None = None
    thumbnail_attachment_id: str | None = None


class InformCreateRequest(BaseModel):
    body: str = ""
    title: str | None = None
    fields: list[tuple[str, str]] = Field(default_factory=list)
    tier: InformTier = "info"
    urgency: AttentionUrgency | None = None
    interaction_mode: InformInteractionMode = "none"
    reaction_actions: dict[str, InformAction] = Field(default_factory=dict)
    follow_up: InformAction | None = None
    conversation_seed: ConversationSeed | None = None
    attachments: list[str] = Field(default_factory=list)
    ui_surface: dict[str, Any] | None = None
    link_preview: LinkPreviewSpec | None = None
    render_preview_card: bool = False
    voice_note: bool = False
    view_once: bool = False
    no_urgent: bool = False
    voice_text: str | None = None
    voice: str | None = None
    voice_model: str | None = None
    target_channel: TargetChannel = "auto"
    unread_timeout_seconds: int | None = Field(default=None, ge=5, le=7 * 86400)
    on_unread_timeout: OnUnreadTimeout = "noop"
    unread_timeout_action: InformAction | None = None
    source: str = "api"
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None
    session_name: str | None = None
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("fields", mode="before")
    @classmethod
    def _normalize_fields(cls, v: Any) -> list[tuple[str, str]]:
        if v is None:
            return []
        if isinstance(v, dict):
            return [(str(k), str(val)) for k, val in v.items()]
        if isinstance(v, list):
            out: list[tuple[str, str]] = []
            for item in v:
                if isinstance(item, (list, tuple)) and len(item) == 2:
                    out.append((str(item[0]), str(item[1])))
                else:
                    raise ValueError("Each field entry must be a [key, value] pair")
            return out
        raise ValueError("fields must be a list of [key, value] pairs")

    @model_validator(mode="after")
    def _validate_invariants(self) -> InformCreateRequest:
        has_content = bool(
            self.body.strip()
            or (self.voice_text and self.voice_text.strip())
            or self.attachments
            or self.ui_surface
        )
        if not has_content:
            raise ValueError("Inform must provide body, voice_text, attachments, or ui_surface")
        if self.interaction_mode == "reactions" and not self.reaction_actions:
            raise ValueError("interaction_mode='reactions' requires non-empty reaction_actions")
        if self.on_unread_timeout == "callback":
            if self.unread_timeout_seconds is None:
                raise ValueError("on_unread_timeout='callback' requires unread_timeout_seconds")
            if self.unread_timeout_action is None:
                raise ValueError("on_unread_timeout='callback' requires unread_timeout_action")
        elif self.on_unread_timeout == "escalate_messenger":
            if self.unread_timeout_seconds is None:
                raise ValueError(
                    "on_unread_timeout='escalate_messenger' requires unread_timeout_seconds"
                )
        return self


class InformReadRequest(BaseModel):
    read_channel: ReadChannel = "webui"
    actor: str | None = None
    silent: bool = False


class InformReactRequest(BaseModel):
    emoji: str = Field(min_length=1)
    channel: ReadChannel = "ui"


class AskCreateRequest(BaseModel):
    source: str = "api"
    question: str = Field(min_length=1)
    options: list[str] = Field(default_factory=list)
    allow_multiple: bool = False
    free_text: bool = False
    default_option: str | None = None
    urgency: AttentionUrgency = "normal"
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    target_channel: TargetChannel = "auto"
    idempotency_key: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    ui_surface: dict[str, Any] | None = None
    origin_type: DecisionOriginType | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None
    session_name: str | None = None


class ApprovalCreateRequest(BaseModel):
    source: str = "api"
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    risk: Literal["normal", "high"] = "normal"
    urgency: AttentionUrgency | None = None
    mode: Literal["wait", "async"] = "wait"
    ttl_seconds: int | None = Field(default=None, ge=5, le=86400)
    target_channel: TargetChannel = "auto"
    callback_url: str | None = None
    action_hash: str | None = None
    idempotency_key: str | None = None
    tool_call_id: str | None = None
    parent_tool_call_id: str | None = None
    plan_file_path: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)
    ui_surface: dict[str, Any] | None = None
    origin_type: DecisionOriginType | None = None
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None
    session_name: str | None = None

    @field_validator("callback_url")
    @classmethod
    def _check_callback_url(cls, v: str | None) -> str | None:
        return validate_callback_url(v)


class ApprovalResolveRequest(BaseModel):
    decision: Literal["approved", "denied", "cancelled"]
    resolved_by: str = "api"
    note: str | None = None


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
    session_name: str | None = None


class SystemUpgradeRequest(BaseModel):
    target: str = "mypai"
    source: str = "agent:/system"
    caller_type: CallerType | None = None
    llm: LlmOrigin | None = None
    session_id: str | None = None
    session_title: str | None = None
    session_name: str | None = None


class SessionSendRequest(BaseModel):
    message: str = Field(min_length=1)
    mode: Literal["prompt", "steer", "follow_up"] = "prompt"
    wait_reply: bool = True
    timeout_seconds: int = Field(default=120, ge=5, le=1800)
    sender: str | None = Field(default=None, max_length=160)


class SessionTurnResponse(BaseModel):
    """Tracked turn state for async/long-running named session dispatches."""

    turn_id: str
    session: str
    status: Literal["running", "completed", "error", "aborted", "exited"]
    mode: Literal["prompt", "steer", "follow_up"] = "prompt"
    sender: str | None = None
    text: str = ""
    error: str | None = None
    started_at: str
    completed_at: str | None = None


class DesktopPresenceUpdateRequest(BaseModel):
    active: bool
    idle_ms: int = Field(default=0, ge=0)
    locked: bool = False
    dnd: bool = False
    connected: bool = True
    desktop_music: dict[str, Any] | None = None
    mic_recording: dict[str, Any] | None = None


class MobilePresenceUpdateRequest(BaseModel):
    """Event-driven GSConnect mobile presence and call-state payload from desktop bridge."""

    available: bool = True
    connected_count: int = Field(default=0, ge=0)
    lan_reachable: bool = False
    device_id: str | None = Field(default=None, max_length=128)
    device_name: str | None = Field(default=None, max_length=160)
    battery_level: int | None = Field(default=None, ge=0, le=100)
    battery_charging: bool | None = None
    phone_call_active: bool = False
    call_state: CallState = "idle"
    call_id: str | None = Field(default=None, max_length=128)


class CallHoldWriter(Protocol):
    """Shared T1/T2 protocol for synchronizing GSConnect active phone calls with Pulse v10."""

    def set_call_active(self, active: bool, *, call_id: str | None = None) -> bool: ...


DeviceActionKind = Literal[
    "ping",
    "ring",
    "share_url",
    "share_text",
    "share_file",
    "media_pause",
]


class DeviceActionRequest(BaseModel):
    """Allowlisted GSConnect Quick Action request for POST /{ui,v1}/devices/{id}/action."""

    action: DeviceActionKind
    url: str | None = Field(default=None, max_length=2048)
    text: str | None = Field(default=None, max_length=4096)
    file_path: str | None = Field(default=None, max_length=1024)
    attachment_id: str | None = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _validate_action_payload(self) -> DeviceActionRequest:
        if self.action == "share_url":
            raw = (self.url or "").strip()
            parsed = urlparse(raw)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise ValueError("share_url requires a valid http:// or https:// url")
            self.url = raw
        elif self.action == "share_text":
            raw_text = (self.text or "").strip()
            if not raw_text:
                raise ValueError("share_text requires non-empty text")
            self.text = raw_text
        elif self.action == "share_file":
            has_path = bool((self.file_path or "").strip())
            has_att = bool((self.attachment_id or "").strip())
            if not has_path and not has_att:
                raise ValueError("share_file requires file_path or attachment_id")
        return self


class DeviceActionResponse(BaseModel):
    """Response payload for an allowlisted GSConnect Quick Action."""

    ok: bool = True
    device_id: str
    action: DeviceActionKind
    detail: str = ""


class UiSessionResponse(BaseModel):
    """Authenticated browser session bootstrap payload returned by GET /ui/session."""

    ok: bool = True
    username: str
    csrf_token: str
    auth_method: str
    expires_at: str


class UiCaptureResponse(BaseModel):
    """Response payload for POST /ui/capture (host interactive GNOME portal capture)."""

    ok: bool = True
    attachment_id: str
    filename: str | None = None
    mime_type: str = "image/png"
    size_bytes: int | None = None


class PimSummaryResponse(BaseModel):
    """Strictly non-PII PIM counts/status returned by Bearer GET /v1/pim/summary & /v1/overview."""

    configured: bool = False
    stale: bool = False
    degraded: bool = False
    error_sources: list[str] = Field(default_factory=list)
    generated_at: str | None = None
    today_event_count: int = 0
    upcoming_event_count: int = 0
    unread_count: int = 0
    contacts_count: int = 0
    in_meeting: bool = False
    next_event_in_minutes: int | None = None


class PimUiSnapshotResponse(BaseModel):
    """Full read-only Agenda & Inbox projection served strictly via UI-cookie GET /ui/pim."""

    configured: bool = False
    stale: bool = False
    degraded: bool = False
    generated_at: str | None = None
    in_meeting: bool = False
    active_event: dict[str, Any] | None = None
    next_event: dict[str, Any] | None = None
    next_event_in_minutes: int | None = None
    calendar: dict[str, Any] = Field(
        default_factory=lambda: {"configured": False, "today": [], "upcoming": []}
    )
    mail: dict[str, Any] = Field(
        default_factory=lambda: {"configured": False, "unread_count": 0, "envelopes": []}
    )
    contacts: dict[str, Any] = Field(default_factory=lambda: {"configured": False, "count": 0})
    errors: dict[str, str] = Field(default_factory=dict)


class PimReader(Protocol):
    """Shared protocol for mtime-cached zero-LLM PIM snapshot reading."""

    def summary(self) -> PimSummaryResponse: ...

    def ui_snapshot(self) -> PimUiSnapshotResponse: ...


class AttentionItemResponse(BaseModel):
    """Normalized item inside GET /v1/attention unified Principal Attention Queue."""

    id: str
    short_id: str
    kind: AttentionItemKind
    urgency: AttentionUrgency
    title: str
    summary: str = ""
    source: str = ""
    status: str = "pending"
    risk: Literal["normal", "high"] | None = None
    created_at: str | None = None
    expires_at: str | None = None
    tool_call_id: str | None = None
    parent_tool_call_id: str | None = None
    plan_file_path: str | None = None
    options: list[str] = Field(default_factory=list)
    allow_multiple: bool = False
    free_text: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)


class AttentionQueueResponse(BaseModel):
    """Response payload for GET /v1/attention."""

    count: int
    urgent_count: int
    normal_count: int
    low_count: int
    items: list[AttentionItemResponse] = Field(default_factory=list)


class ApprovalPlanResponse(BaseModel):
    """Safe read-only response payload for GET /v1/approvals/{id}/plan."""

    id: str
    short_id: str
    plan_file_path: str
    content: str
    truncated: bool = False
    content_type: str = "text/markdown; charset=utf-8"


class ManualDndRequest(BaseModel):
    enabled: bool
    duration_seconds: float | None = Field(default=None, ge=1.0, le=86400.0)


class RoutingModeUpdateRequest(BaseModel):
    """Explicit 4-mode routing override for POST /{v1,ui}/presence/routing."""

    mode: RoutingMode
    duration_seconds: float | None = Field(default=None, ge=1.0, le=86400.0)


class AskAnswerRequest(BaseModel):
    selected_options: list[str] = Field(default_factory=list)
    answer: str | None = None
    form_answers: dict[str, Any] = Field(default_factory=dict)
    resolved_by: str = "desktop"


class DesktopDismissedRequest(BaseModel):
    request_id: str = Field(min_length=1)
    kind: Literal["approval", "ask", "inform"] = "approval"
    notification_id: int | None = None
    reason: int | None = None


class ChatTurnCreateRequest(BaseModel):
    text: str = ""
    attachment_ids: list[str] = Field(default_factory=list)
    source_channel: ChatSourceChannel = "webui"
    inform_id: str | None = None
    mode: Literal["prompt", "steer", "follow_up"] = "prompt"

    @field_validator("source_channel", mode="before")
    @classmethod
    def _normalize_chat_source_channel(cls, v: Any) -> str:
        clean = str(v or "").strip().lower()
        if clean == "console":
            return "console"
        if clean in ("webui", "ui", "terminal", ""):
            return "webui"
        if clean in ("signal", "messenger"):
            return "signal"
        return clean

    @model_validator(mode="after")
    def _require_input(self) -> ChatTurnCreateRequest:
        if not self.text.strip() and not self.attachment_ids and not self.inform_id:
            raise ValueError("Chat turn requires text, attachment_ids, or inform_id")
        return self


class ChatStarterCreateRequest(BaseModel):
    """First-class proactive ConversationStarter payload for ``POST /v1/chat/starters``."""

    topic: str = Field(min_length=1, max_length=160)
    precomputed_context: dict[str, Any] | str | None = None
    opening_message: str | None = Field(default=None, max_length=16000)
    preferred_if_unsure: ChatSourceChannel | None = None
    inactivity_threshold_seconds: int = Field(default=7200, ge=60, le=7 * 86400)
    urgency: AttentionUrgency = "normal"
    source: str = Field(default="workflow", min_length=1, max_length=160)

    @field_validator("preferred_if_unsure", mode="before")
    @classmethod
    def _normalize_preferred_surface(cls, v: Any) -> str | None:
        if v is None:
            return None
        clean = str(v).strip().lower()
        if not clean:
            return None
        if clean in ("console", "dropdown", "console"):
            return "console"
        if clean in ("webui", "ui", "desktop"):
            return "webui"
        if clean in ("signal", "messenger"):
            return "signal"
        return clean


class ChatSettingsUpdateRequest(BaseModel):
    """Runtime chat settings update payload for ``POST /ui/chat/settings``."""

    friction_capture_enabled: bool


class RoleTokenRecord(BaseModel):
    """Metadata for one of the 8 cryptographically role-bound Gateway tokens (never holds plaintext)."""

    token_id: GatewayRoleTokenId
    role: GatewayTokenRole
    token_sha256: str = Field(min_length=64, max_length=64)
    principal_verified: bool = False
    cloud_restricted: bool = False
    capabilities: list[str] = Field(default_factory=list)
    assigned_to: str = ""

    @model_validator(mode="before")
    @classmethod
    def _default_cloud_restricted(cls, data: Any) -> Any:
        if isinstance(data, dict) and "cloud_restricted" not in data:
            tid = str(data.get("token_id") or "").strip().lower()
            data = dict(data)
            data["cloud_restricted"] = tid in CLOUD_RESTRICTED_TOKEN_IDS
        return data

    @model_validator(mode="after")
    def _enforce_role_token_invariants(self) -> RoleTokenRecord:
        if self.token_id != f"token:{self.role}":
            raise ValueError(f"token_id {self.token_id!r} does not match role {self.role!r}")
        expected_verified = self.token_id == "token:desktop-bridge"
        if self.principal_verified != expected_verified:
            raise ValueError(
                "principal_verified must be True strictly for token:desktop-bridge and False otherwise"
            )
        expected_cloud = self.token_id in CLOUD_RESTRICTED_TOKEN_IDS
        if self.cloud_restricted != expected_cloud:
            raise ValueError(
                "cloud_restricted must be True strictly for cloud-scoped tokens "
                "(token:admin-cloud, token:peer-cloud, token:limited) and False otherwise"
            )
        return self


class WeeklyTelemetryRollupRow(BaseModel):
    """One 2-year ISO-week (Mo-So, Europe/Berlin) Gateway turn/token rollup row."""

    iso_week: str = Field(pattern=r"^[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3])$")
    week_start: str
    week_end: str
    timezone: str = "Europe/Berlin"
    lane: Literal["local", "cloud", "unknown"] = "unknown"
    harness: str = "unknown"
    model: str = "(unreported)"
    agent: str = "unknown"
    turns: int = Field(default=0, ge=0)
    done_turns: int = Field(default=0, ge=0)
    error_turns: int = Field(default=0, ge=0)
    timeout_turns: int = Field(default=0, ge=0)
    cancelled_turns: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    api_equiv_usd: float = Field(default=0.0, ge=0.0)
    total_duration_ms: int = Field(default=0, ge=0)


class WeeklyActivityRollupRow(BaseModel):
    """One 2-year ISO-week (Mo-So, Europe/Berlin) Gateway operational activity rollup row."""

    iso_week: str = Field(pattern=r"^[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3])$")
    week_start: str
    week_end: str
    timezone: str = "Europe/Berlin"
    approvals_created: int = Field(default=0, ge=0)
    approvals_resolved: int = Field(default=0, ge=0)
    asks_created: int = Field(default=0, ge=0)
    asks_resolved: int = Field(default=0, ge=0)
    informs_created: int = Field(default=0, ge=0)
    board_cards_created: int = Field(default=0, ge=0)
    board_cards_shipped: int = Field(default=0, ge=0)
    chat_turns_webui: int = Field(default=0, ge=0)
    chat_turns_console: int = Field(default=0, ge=0)
    chat_turns_signal: int = Field(default=0, ge=0)
    signal_messages_in: int = Field(default=0, ge=0)
    signal_messages_out: int = Field(default=0, ge=0)


VoiceNoteRoute = Literal["board", "wish", "note", "chat"]
VoiceNoteSource = Literal["syncthing", "desktop", "signal", "ui", "api"]
TelemetrySummaryRange = Literal["24h", "7d", "30d"]
TelemetryBucketLevel = Literal["harness", "model", "agent"]


class VoiceNoteIngestRequest(BaseModel):
    """Payload accepted by ``POST /{v1,ui}/voice-notes`` for contextual voice-note routing."""

    transcript: str | None = Field(default=None, max_length=16000)
    attachment_id: str | None = Field(default=None, max_length=128)
    audio_path: str | None = Field(default=None, max_length=1024)
    source: VoiceNoteSource = "api"
    language: str | None = Field(default=None, max_length=16)
    signal_explicit_cue_only: bool | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _require_voice_input(self) -> VoiceNoteIngestRequest:
        has_transcript = bool(self.transcript and self.transcript.strip())
        has_attachment = bool(self.attachment_id and self.attachment_id.strip())
        has_audio = bool(self.audio_path and self.audio_path.strip())
        if not (has_transcript or has_attachment or has_audio):
            raise ValueError("Voice note requires transcript, attachment_id, or audio_path")
        return self


class VoiceNoteIngestResponse(BaseModel):
    """Structured routing outcome returned by ``POST /{v1,ui}/voice-notes``."""

    ok: bool = True
    route: VoiceNoteRoute
    confidence: DecisionConfidence
    auto_filed: bool = False
    title: str = ""
    cleaned_body: str = ""
    project_hint: str | None = None
    target_entity_id: str | None = None
    inform_id: str | None = None
    detail: str = ""


class BioFeedbackMindDimension(BaseModel):
    """One Mind/Mood dimension entry from ``State.ts`` (``-3..+3``, zero excluded)."""

    key: str
    label: str
    code: str
    value: int | None = Field(default=None, ge=-3, le=3)
    updated_at: str | None = None
    stale: bool = False

    @field_validator("value")
    @classmethod
    def _reject_zero(cls, v: int | None) -> int | None:
        if v == 0:
            raise ValueError("Mind/Mood dimension value uses -3..+3 with zero excluded")
        return v


class BioFeedbackBodyEntry(BaseModel):
    """One WellTrack-compatible Body/Pain reading (``0 = Pain-Free``, ``1..5`` pain levels)."""

    body_part: str
    label: str
    level: int = Field(ge=0, le=5)
    level_label: str = ""
    updated_at: str | None = None


class BioFeedbackHistoryEntry(BaseModel):
    """Unified chronological history item spanning Mind (``log.jsonl``) and Body/Scale (``body.jsonl``)."""

    ts: str
    day: str
    kind: Literal["mind", "pain_free", "pain", "bio", "scale"]
    summary: dict[str, Any] = Field(default_factory=dict)
    entries: list[BioFeedbackBodyEntry] = Field(default_factory=list)
    note: str = ""
    source: str = ""


class BioFeedbackTrendPoint(BaseModel):
    """One daily point in the 14-day Mind / Body / Bodyscale trend strip."""

    date: str
    mind: float | None = None
    body: int | None = None
    weight_kg: float | None = None
    body_fat_pct: float | None = None
    muscle_mass_kg: float | None = None
    regions: list[str] = Field(default_factory=list)
    note: str = ""


class BioFeedbackLogRequest(BaseModel):
    """Zero-LLM BioFeedback & Bodyscale write payload for ``POST /{ui,v1}/biofeedback/log``."""

    mind: int | None = Field(default=None, ge=-3, le=3)
    body: int | None = Field(default=None, ge=0, le=5)
    regions: list[str] = Field(default_factory=list)
    note: str = Field(default="", max_length=1000)
    weight_kg: float | None = Field(default=None, gt=20.0, lt=400.0)
    body_fat_pct: float | None = Field(default=None, ge=1.0, le=75.0)
    muscle_mass_kg: float | None = Field(default=None, gt=5.0, lt=200.0)
    source: str = Field(default="ui", max_length=64)

    @field_validator("mind")
    @classmethod
    def _reject_zero_mind(cls, v: int | None) -> int | None:
        if v == 0:
            raise ValueError("mind uses -3..+3 with zero excluded")
        return v

    @field_validator("regions")
    @classmethod
    def _clean_regions(cls, v: list[str]) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for item in v:
            cleaned = str(item).strip().lower()
            if cleaned and cleaned not in seen:
                seen.add(cleaned)
                out.append(cleaned)
        return out

    @field_validator("note")
    @classmethod
    def _clean_note(cls, v: str) -> str:
        return v.strip()

    @field_validator("source")
    @classmethod
    def _clean_source(cls, v: str) -> str:
        cleaned = v.strip().lower()
        return cleaned or "ui"

    @model_validator(mode="after")
    def _require_metric(self) -> BioFeedbackLogRequest:
        if (
            self.mind is None
            and self.body is None
            and self.weight_kg is None
            and self.body_fat_pct is None
            and self.muscle_mass_kg is None
        ):
            raise ValueError(
                "Provide at least one metric: mind, body, weight_kg, body_fat_pct, or muscle_mass_kg"
            )
        return self


class BioFeedbackSummaryResponse(BaseModel):
    """Strictly non-PII staleness/timestamp summary returned by Bearer ``GET /v1/biofeedback/summary``."""

    configured: bool = False
    available: bool = False
    last_mind_at: str | None = None
    last_body_at: str | None = None
    stale_dimensions_count: int = 0


class BioFeedbackUiSnapshotResponse(BaseModel):
    """Full read-only (Bio)-Feedback projection served strictly via UI-cookie ``GET /ui/biofeedback``."""

    configured: bool = False
    available: bool = False
    day_start: str = "05:00"
    current_day: str | None = None
    generated_at: str | None = None
    last_mind_at: str | None = None
    last_body_at: str | None = None
    stale_dimensions_count: int = 0
    mind_dimensions: list[BioFeedbackMindDimension] = Field(default_factory=list)
    latest_mind_note: str | None = None
    body_active_regions: list[BioFeedbackBodyEntry] = Field(default_factory=list)
    body_pain_free_today: bool | None = None
    body_pain_free_days_14d: int = 0
    body_logged_days_14d: int = 0
    history_14d: list[BioFeedbackHistoryEntry] = Field(default_factory=list)
    trend_14d: list[BioFeedbackTrendPoint] = Field(default_factory=list)
    latest_scale: dict[str, Any] | None = None
    errors: dict[str, str] = Field(default_factory=dict)


class TelemetryUsageBucket(BaseModel):
    """Hierarchical usage aggregation node (``harness -> model -> agent``)."""

    key: str
    label: str
    level: TelemetryBucketLevel
    lane: Literal["local", "cloud", "mixed"] | None = None
    turns: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    avg_duration_ms: float | None = Field(default=None, ge=0.0)
    children: list[TelemetryUsageBucket] = Field(default_factory=list)


class TelemetrySummaryResponse(BaseModel):
    """Cookie-only Total MyPAI Usage summary returned by ``GET /ui/telemetry/summary``."""

    range: TelemetrySummaryRange = "7d"
    retention_days: int = Field(default=30, ge=1, le=365)
    since: str | None = None
    turns: int = Field(default=0, ge=0)
    success_turns: int = Field(default=0, ge=0)
    input_tokens: int = Field(default=0, ge=0)
    cached_input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    total_tokens: int = Field(default=0, ge=0)
    cost_usd: float = Field(default=0.0, ge=0.0)
    avg_duration_ms: float | None = Field(default=None, ge=0.0)
    local_turn_ratio: float = Field(default=0.0, ge=0.0, le=1.0)
    buckets: list[TelemetryUsageBucket] = Field(default_factory=list)


class BoardDedupProposal(BaseModel):
    """Advisory duplicate-idea merge proposal emitted by ``board-stage dedup-ideas``."""

    source_id: str = Field(min_length=1)
    target_id: str = Field(min_length=1)
    similarity: float = Field(ge=0.0, le=1.0)
    is_duplicate: bool = True
    confidence: DecisionConfidence = "medium"
    recommended_target_id: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    lane: Literal["local", "cloud"] | None = None
    ask_id: str | None = None


SlashCommandSurface = Literal["signal", "ui", "tty"]


def _default_slash_surfaces() -> list[SlashCommandSurface]:
    return ["signal", "ui", "tty"]


class SlashCommandSpec(BaseModel):
    """Metadata descriptor for one unified Gateway slash command."""

    name: str = Field(min_length=2, max_length=64)
    aliases: list[str] = Field(default_factory=list)
    usage: str = Field(min_length=2, max_length=200)
    summary: str = Field(min_length=1, max_length=300)
    category: str = Field(min_length=1, max_length=64)
    surfaces: list[SlashCommandSurface] = Field(default_factory=_default_slash_surfaces)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned.startswith("/") or len(cleaned) < 2:
            raise ValueError("SlashCommandSpec.name must start with '/'")
        return cleaned

    @field_validator("aliases")
    @classmethod
    def _validate_aliases(cls, v: list[str]) -> list[str]:
        out: list[str] = []
        for alias in v:
            cleaned = str(alias).strip()
            if not cleaned.startswith("/") or len(cleaned) < 2:
                raise ValueError("Each slash command alias must start with '/'")
            out.append(cleaned)
        return out


class SessionSteerRequest(BaseModel):
    """Explicit one-shot Principal steering payload for ``POST /ui/sessions/steer``."""

    target: str = Field(min_length=1, max_length=128)
    message: str = Field(min_length=1, max_length=4000)
    mode: Literal["steer", "follow_up"] = "steer"

    @field_validator("target")
    @classmethod
    def _normalize_target(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("target must not be blank")
        return cleaned

    @field_validator("message")
    @classmethod
    def _normalize_message(cls, v: str) -> str:
        cleaned = v.strip()
        if not cleaned:
            raise ValueError("message must not be blank")
        return cleaned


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
    session_name: str | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Resolve top-level session attribution (body fields first, headers as fallback only)."""
    raw_sid = session_id or request.headers.get("x-mypai-session-id")
    eff_sid = raw_sid.strip()[:128] if isinstance(raw_sid, str) and raw_sid.strip() else None

    raw_title = session_title or request.headers.get("x-mypai-session-title")
    eff_title = (
        " ".join(raw_title.split())[:200]
        if isinstance(raw_title, str) and raw_title.strip()
        else None
    )

    raw_name = session_name or request.headers.get("x-mypai-session-name")
    eff_name = raw_name.strip()[:128] if isinstance(raw_name, str) and raw_name.strip() else None
    return eff_sid, eff_title, eff_name
