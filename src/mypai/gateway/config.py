"""Configuration for mypai-gateway (config/gateway.yml) and its managed named sessions."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml
from pydantic import BaseModel, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mypai.defaults import (
    DEFAULT_APPROVAL_TTL_SECONDS,
    DEFAULT_ATTACHMENT_RETENTION_SECONDS,
    DEFAULT_ATTACHMENT_UPLOAD_TTL_SECONDS,
    DEFAULT_BUILD_PRINT_TIMEOUT,
    DEFAULT_CHAT_RECALL_SUMMARY_LIMIT,
    DEFAULT_CHAT_RECALL_TURN_LIMIT,
    DEFAULT_CHAT_RECENT_TURN_LIMIT,
    DEFAULT_CHAT_RESTART_CONTEXT_HOURS,
    DEFAULT_CONTROLLER_SLA_SECONDS,
    DEFAULT_DAGU_AUTH_USER,
    DEFAULT_DAGU_BASE_URL,
    DEFAULT_DESKTOP_IDLE_AFK_SECONDS,
    DEFAULT_EMBED_MODEL,
    DEFAULT_GATEWAY_EVENT_TTL_SECONDS,
    DEFAULT_GATEWAY_HOST,
    DEFAULT_GATEWAY_PORT,
    DEFAULT_LIFECYCLE_REAPER_INTERVAL_SECONDS,
    DEFAULT_LOCAL_CHAT_MODEL,
    DEFAULT_MESSENGER_STICKY_TTL_SECONDS,
    DEFAULT_OUTBOUND_CHUNK_CHARS,
    DEFAULT_POSTGRES_DSN,
    DEFAULT_PULSE_BASE_URL,
    DEFAULT_SESSION_TURN_TIMEOUT_SECONDS,
    DEFAULT_SESSION_UNLOAD_IDLE_SECONDS,
    DEFAULT_SIGNAL_RPC_URL,
    DEFAULT_STAGE_GRACE_SECONDS,
    DEFAULT_STT_MODEL,
    DEFAULT_SYNCTHING_DEBOUNCE_SECONDS,
    DEFAULT_SYNCTHING_STORM_THRESHOLD_FILES,
    DEFAULT_SYNCTHING_URL,
    DEFAULT_UI_COOKIE_NAME,
    DEFAULT_UI_SESSION_TTL_SECONDS,
    DEFAULT_UI_TICKET_TTL_SECONDS,
    DEFAULT_UI_USERNAME,
    default_attachments_dir,
    default_cloud_work_root,
    default_desktop_bridge_socket,
    default_gateway_config_path,
    default_lifeos_cwd,
    default_omp_daemon_dir,
    default_signal_inbox_dir,
    default_syncthing_inbox_dir,
    default_web_dist_dir,
    env_optional_path,
    expand_env_path,
    normalize_router_base_url,
)

# Shared Phase 17 DecisionEngine contract literals (SSOT for config.py & decisions.py)
DecisionKind = Literal["approval", "ask", "workflow_human_gate", "board_triage"]
DecisionOriginType = Literal["session", "terminal_escalate", "mcp", "workflow", "board"]
DecisionRiskLevel = Literal["low", "normal", "high"]
DecisionPolicyMode = Literal["human_only", "advisory", "delegate"]
DecisionAction = Literal["approve", "revise", "deny", "escalate_human", "escalate_high_risk"]
DecisionConfidence = Literal["high", "medium", "low"]
DecisionPresenceState = Literal["active", "afk", "dnd", "mobile"]
DecisionRunnerKind = Literal["direct_llm", "tool_agent"]
RoutingMode = Literal["auto", "desktop", "mobile", "dnd"]

DECISION_ACTIONS: frozenset[str] = frozenset(
    {"approve", "revise", "deny", "escalate_human", "escalate_high_risk"}
)
DECISION_CONFIDENCES: frozenset[str] = frozenset({"high", "medium", "low"})

log = logging.getLogger(__name__)

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_DURATION_MULTIPLIERS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _default_inbox_dir() -> Path:
    return default_signal_inbox_dir()


def _default_syncthing_inbox_dir() -> Path:
    return default_syncthing_inbox_dir()


def _default_desktop_bridge_socket() -> Path:
    return default_desktop_bridge_socket()


def _default_attachments_dir() -> Path:
    return default_attachments_dir()


def _expand_path(value: str | Path) -> Path:
    return expand_env_path(value)


def _env_optional_path(name: str) -> Path | None:
    return env_optional_path(name)


def parse_idle_duration(value: Any) -> float | None:
    """Parse unload_on_idle values ('never'/'none'/null/0 -> None, or seconds / '60m' / '1h')."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("unload_on_idle must be 'never', null, or a duration (not bool)")
    if isinstance(value, (int, float)):
        secs = float(value)
        return None if secs <= 0 else secs
    if isinstance(value, str):
        cleaned = value.strip().lower()
        if cleaned in ("", "never", "none", "null", "off", "false"):
            return None
        match = _DURATION_RE.match(cleaned)
        if not match:
            raise ValueError(
                f"Invalid unload_on_idle duration {value!r}; use 'never', seconds, or e.g. '60m'/'1h'"
            )
        amount = float(match.group(1))
        unit = match.group(2).lower()
        secs = amount * _DURATION_MULTIPLIERS[unit]
        return None if secs <= 0 else secs
    raise ValueError(f"Unsupported unload_on_idle value: {value!r}")


class SilentHoursConfig(BaseModel):
    """Quiet-hours window for messenger notifications and interactive requests."""

    enabled: bool = False
    timezone: str = "Europe/Berlin"
    start: str = "23:00"
    end: str = "07:30"

    @field_validator("start", "end")
    @classmethod
    def _validate_hhmm(cls, v: str) -> str:
        text = v.strip()
        if not _HHMM_RE.match(text):
            raise ValueError(f"Time must be HH:MM (24h), got {v!r}")
        return text

    @field_validator("timezone")
    @classmethod
    def _validate_timezone(cls, v: str) -> str:
        text = v.strip()
        try:
            ZoneInfo(text)
        except ZoneInfoNotFoundError as exc:
            raise ValueError(f"Unknown IANA timezone {v!r}") from exc
        return text


class MessengerBurstDndConfig(BaseModel):
    """Auto-engage messenger DND for z minutes if > x outbound messages occur in y minutes.

    Explicitly disabled unless all three knobs (`max_messages`, `window_minutes`, `dnd_minutes`)
    are set (no implicit magic defaults).
    """

    max_messages: int | None = Field(default=None, ge=1, le=1000)
    window_minutes: float | None = Field(default=None, gt=0.0, le=1440.0)
    dnd_minutes: float | None = Field(default=None, gt=0.0, le=1440.0)

    @property
    def active(self) -> bool:
        return (
            self.max_messages is not None
            and self.window_minutes is not None
            and self.dnd_minutes is not None
        )


class PresenceConfig(BaseModel):
    """Presence resolution thresholds, sticky channel TTL, and desktop bridge settings."""

    desktop_idle_afk_seconds: int = Field(default=DEFAULT_DESKTOP_IDLE_AFK_SECONDS, ge=10, le=86400)
    desktop_bridge_socket: Path = Field(default_factory=_default_desktop_bridge_socket)
    messenger_silent_hours: SilentHoursConfig = Field(default_factory=SilentHoursConfig)
    messenger_burst_dnd: MessengerBurstDndConfig = Field(default_factory=MessengerBurstDndConfig)
    messenger_sticky_ttl_seconds: int | None = Field(
        default=DEFAULT_MESSENGER_STICKY_TTL_SECONDS, ge=60, le=86400
    )
    high_risk_bypass_silent_hours: bool = True
    routing_mode: RoutingMode = "auto"
    call_hold_suppress_desktop_normal: bool = True

    @field_validator("desktop_bridge_socket", mode="before")
    @classmethod
    def _validate_socket(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_desktop_bridge_socket()
        return _expand_path(v)


class RoutingConfig(BaseModel):
    """Unified inform/ask/approval routing and lifecycle knobs."""

    controller_sla_seconds: float = Field(default=DEFAULT_CONTROLLER_SLA_SECONDS, ge=1.0, le=300.0)
    default_approval_ttl_seconds: int = Field(default=DEFAULT_APPROVAL_TTL_SECONDS, ge=5, le=86400)
    work_complete_enabled: bool = True


class SignalSectionConfig(BaseModel):
    """Signal transport and UX knobs from gateway.yml."""

    ask_cleanup: Literal["terminate", "remote_delete", "none"] = "remote_delete"
    inform_read_action: Literal["edit", "react", "none"] = "edit"


class AttentionUrgencyRule(BaseModel):
    """Channel interruption behavior for one urgency tier (low | normal | urgent)."""

    interrupt_desktop: bool = True
    interrupt_messenger: bool = True
    cc_both: bool = False
    bypass_dnd_and_silent: bool = False


class AttentionPolicyConfig(BaseModel):
    """Explicit Urgency x Channel interruption policy for the Principal Attention Contract."""

    low: AttentionUrgencyRule = Field(
        default_factory=lambda: AttentionUrgencyRule(
            interrupt_desktop=False,
            interrupt_messenger=False,
            cc_both=False,
            bypass_dnd_and_silent=False,
        )
    )
    normal: AttentionUrgencyRule = Field(
        default_factory=lambda: AttentionUrgencyRule(
            interrupt_desktop=True,
            interrupt_messenger=True,
            cc_both=False,
            bypass_dnd_and_silent=False,
        )
    )
    urgent: AttentionUrgencyRule = Field(
        default_factory=lambda: AttentionUrgencyRule(
            interrupt_desktop=True,
            interrupt_messenger=True,
            cc_both=True,
            bypass_dnd_and_silent=True,
        )
    )

    def rule_for(self, urgency: Literal["low", "normal", "urgent"]) -> AttentionUrgencyRule:
        if urgency == "low":
            return self.low
        if urgency == "urgent":
            return self.urgent
        return self.normal


class ChatSectionConfig(BaseModel):
    """Multi-surface principal-chat restart continuity and summary model knobs."""

    restart_context_hours: int = Field(default=DEFAULT_CHAT_RESTART_CONTEXT_HOURS, ge=1, le=168)
    summary_model: str = Field(default="tiny", min_length=1)
    friction_capture_enabled: bool = False


class WatchdogSectionConfig(BaseModel):
    """Two-Stage Stall Watchdog timeouts and escalation cooldowns (from config/gateway.yml)."""

    default_turn_timeout_seconds: float = Field(
        default=DEFAULT_SESSION_TURN_TIMEOUT_SECONDS, ge=5.0, le=7200.0
    )
    hard_abort_ceiling_seconds: float | None = Field(default=900.0, ge=10.0, le=14400.0)
    workflow_idle_stall_seconds: float = Field(default=120.0, ge=5.0, le=3600.0)
    alert_cooldown_seconds: float = Field(default=300.0, ge=10.0, le=86400.0)


class SyncthingConfig(BaseModel):
    """Syncthing drop-folder watcher knobs."""

    enabled: bool = True
    inbox_dir: Path = Field(default_factory=_default_syncthing_inbox_dir)
    debounce_seconds: float = Field(default=DEFAULT_SYNCTHING_DEBOUNCE_SECONDS, ge=0.5, le=60.0)
    storm_threshold_files: int = Field(
        default=DEFAULT_SYNCTHING_STORM_THRESHOLD_FILES, ge=2, le=100
    )

    @field_validator("inbox_dir", mode="before")
    @classmethod
    def _validate_inbox_dir(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_syncthing_inbox_dir()
        return _expand_path(v)


class DecisionJudgeConfig(BaseModel):
    """Unified DecisionEngine judge runner profile (direct_llm or read-only tool_agent)."""

    runner: DecisionRunnerKind
    prompt_file: Path
    timeout_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    model: str | None = None
    reasoning_effort: Literal["minimal", "low", "medium", "high"] | None = None
    max_tokens: int = Field(default=2048, ge=256, le=32768)
    command: list[str] = Field(default_factory=list)
    cwd: Path | None = None
    extra_args: list[str] = Field(default_factory=list)

    @field_validator("prompt_file", mode="before")
    @classmethod
    def _validate_prompt_file(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            raise ValueError("DecisionJudgeConfig.prompt_file is required")
        return _expand_path(v)

    @field_validator("cwd", mode="before")
    @classmethod
    def _validate_cwd(cls, v: Any) -> Path | None:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return _expand_path(v)

    @model_validator(mode="after")
    def _validate_runner_fields(self) -> DecisionJudgeConfig:
        if self.runner == "direct_llm":
            if not (self.model and self.model.strip()):
                raise ValueError("direct_llm judge requires a non-empty 'model'")
            self.model = self.model.strip()
        elif not self.command:
            raise ValueError("tool_agent judge requires a non-empty 'command' list")
        return self


def _all_risk_levels() -> list[DecisionRiskLevel]:
    return ["low", "normal", "high"]


class DecisionPolicyRule(BaseModel):
    """One first-match rule in ``decisions.policies`` governing human escalation & delegation."""

    kind: DecisionKind | Literal["*"] = "*"
    origin_type: DecisionOriginType | Literal["*"] | None = None
    source: str | None = None
    dag_name: str | None = None
    step_name: str | None = None
    risk_levels: list[DecisionRiskLevel] = Field(default_factory=_all_risk_levels)
    when_presence: list[DecisionPresenceState] | None = None
    mode: DecisionPolicyMode = "human_only"
    judge: str | None = None
    require_high_confidence: bool = True
    require_cited_rule_for_ask: bool = True

    @model_validator(mode="after")
    def _validate_judge_requirement(self) -> DecisionPolicyRule:
        if self.mode in ("advisory", "delegate") and not (self.judge and self.judge.strip()):
            raise ValueError(f"Policy rule with mode={self.mode!r} requires a 'judge' name")
        return self


class DecisionsConfig(BaseModel):
    """Unified DecisionEngine configuration (judges + first-match policy rules)."""

    enabled: bool = True
    judges: dict[str, DecisionJudgeConfig] = Field(default_factory=dict)
    policies: list[DecisionPolicyRule] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_judge_refs(self) -> DecisionsConfig:
        for idx, rule in enumerate(self.policies):
            if rule.judge is not None and rule.judge not in self.judges:
                raise ValueError(
                    f"decisions.policies[{idx}] references unknown judge {rule.judge!r}"
                )
        return self


class WorkflowNotificationsConfig(BaseModel):
    """Quiet-by-default failure notification policy for general Dagu DAGs."""

    default_failure_urgency: Literal["low", "normal", "urgent"] = "normal"
    urgent_dags: list[str] = Field(default_factory=lambda: ["lifeos-security-hygiene"])
    failure_cooldown_seconds: int = Field(default=3600, ge=0, le=86400)


class NotificationsConfig(BaseModel):
    """Top-level notification policies loaded from config/gateway.yml."""

    workflows: WorkflowNotificationsConfig = Field(default_factory=WorkflowNotificationsConfig)


class BoardStageTimeoutsConfig(BaseModel):
    """Per-stage wall-clock execution timeouts (seconds) for stuck-run reconciliation."""

    intake: int = Field(default=180, ge=30, le=7200)
    plan: int = Field(default=360, ge=30, le=7200)
    build: int = Field(default=1200, ge=60, le=14400)
    verify: int = Field(default=480, ge=30, le=7200)
    ship: int = Field(default=300, ge=30, le=7200)

    def for_stage(self, stage: str) -> int:
        return int(getattr(self, stage, self.build))


def _default_pim_root() -> Path:
    override = (os.environ.get("MYPAI_PIM_ROOT") or "").strip()
    if override:
        return _expand_path(override)
    return Path.home() / "agent-private" / "pim"


def _default_pim_snapshot_path() -> Path:
    return _default_pim_root() / "state" / "latest.json"


class UiConfig(BaseModel):
    """Interactive control-plane Web UI settings (/ui)."""

    enabled: bool = True
    dist_dir: Path = Field(default_factory=default_web_dist_dir)
    pulse_url: str = DEFAULT_PULSE_BASE_URL
    syncthing_url: str = DEFAULT_SYNCTHING_URL
    username: str = DEFAULT_UI_USERNAME
    session_ttl_seconds: int = Field(default=DEFAULT_UI_SESSION_TTL_SECONDS, ge=60, le=30 * 86400)
    ticket_ttl_seconds: int = Field(default=DEFAULT_UI_TICKET_TTL_SECONDS, ge=5, le=300)
    cookie_name: str = DEFAULT_UI_COOKIE_NAME

    @field_validator("dist_dir", mode="before")
    @classmethod
    def _validate_dist_dir(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return default_web_dist_dir()
        return _expand_path(v)


class PimConfig(BaseModel):
    """Gateway sole PIM vault settings (pure-Python IMAP/CalDAV/CardDAV + snapshot)."""

    enabled: bool = True
    root_dir: Path = Field(default_factory=_default_pim_root)
    snapshot_path: Path = Field(default_factory=_default_pim_snapshot_path)
    stale_after_minutes: int = Field(default=90, ge=5, le=1440)
    reminder_enabled: bool = True
    reminder_lead_minutes: int = Field(default=15, ge=1, le=180)
    in_meeting_quiet_presence: bool = True
    sync_days: int = Field(default=7, ge=1, le=90)
    mail_limit: int = Field(default=20, ge=1, le=200)
    timeout_seconds: float = Field(default=20.0, ge=2.0, le=120.0)
    # Optional non-secret connection defaults (passwords remain strictly Gateway env-only)
    imap_host: str | None = None
    imap_port: int = Field(default=993, ge=1, le=65535)
    imap_username: str | None = None
    imap_use_ssl: bool = True
    imap_default_folder: str = "INBOX"
    imap_drafts_folder: str = "Drafts"
    caldav_url: str | None = None
    caldav_username: str | None = None
    carddav_url: str | None = None
    carddav_username: str | None = None

    @field_validator("root_dir", mode="before")
    @classmethod
    def _validate_root_dir(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_pim_root()
        return _expand_path(v)

    @field_validator("snapshot_path", mode="before")
    @classmethod
    def _validate_snapshot_path(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_pim_snapshot_path()
        return _expand_path(v)

    @model_validator(mode="after")
    def _derive_snapshot_from_root_dir(self) -> PimConfig:
        if "root_dir" in self.model_fields_set and "snapshot_path" not in self.model_fields_set:
            self.snapshot_path = self.root_dir / "state" / "latest.json"
        return self


class VoiceConfig(BaseModel):
    """WebUI Voice Mode and Gateway Realtime WS proxy settings."""

    enabled: bool = True
    auto_pause_mobile_media: bool = True
    default_voice: str = Field(default="af_heart", min_length=1)
    default_language: Literal["en", "de", "auto"] = "en"


class TelemetryConfig(BaseModel):
    """Durable principal_turn_telemetry retention and summary window settings."""

    retention_days: int = Field(default=30, ge=1, le=365)


def _default_biofeedback_state_dir() -> Path:
    return default_lifeos_cwd() / "USER" / "STATE"


class BioFeedbackConfig(BaseModel):
    """Read-only cookie-gated (Bio)-Feedback Mind/Mood + WellTrack Body/Pain settings."""

    enabled: bool = True
    state_dir: Path = Field(default_factory=_default_biofeedback_state_dir)
    day_start: str = "05:00"

    @field_validator("state_dir", mode="before")
    @classmethod
    def _validate_state_dir(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_biofeedback_state_dir()
        return _expand_path(v)

    @field_validator("day_start")
    @classmethod
    def _validate_day_start(cls, v: str) -> str:
        text = v.strip()
        if not _HHMM_RE.match(text):
            raise ValueError(f"biofeedback.day_start must be HH:MM (24h), got {v!r}")
        return text


class VoiceNotesConfig(BaseModel):
    """Contextual VoiceNoteRouter auto-filing and Signal cue-gating settings."""

    enabled: bool = True
    auto_file_min_confidence: DecisionConfidence = "high"
    signal_explicit_cue_only: bool = True
    default_board_privacy: Literal["private_required", "non_private"] = "private_required"


class NamedSessionConfig(BaseModel):
    """Declarative configuration for one gateway-managed named RPC session (from gateway.yml)."""

    name: str = Field(min_length=1)
    kind: Literal["chat", "agent"] = "agent"
    enabled: bool = True
    start: Literal["on_demand", "always"] = "on_demand"
    unload_on_idle: float | None = DEFAULT_SESSION_UNLOAD_IDLE_SECONDS
    bin: str = "lifeos"
    lane: Literal["local", "cloud"] | None = None
    socket_path: str = ""
    config_overlay: Path | None = None
    cwd: Path = Field(default_factory=default_lifeos_cwd)
    peers_role: Literal["limited", "peer", "coordinator", "admin"] = "peer"
    approver: str | None = None
    quiet: bool = True
    skip_default_lifeos_prompt: bool = False
    tools: str | None = None
    extra_args: list[str] = Field(default_factory=list)
    preamble: str | None = None
    preamble_file: Path | None = None
    restart_on_crash: bool | None = None
    turn_timeout_seconds: float | None = None
    hard_turn_timeout_seconds: float | None = None
    max_context_tokens: int | None = None
    auto_reset_on_caller_change: bool | None = None

    @field_validator("socket_path", mode="before")
    @classmethod
    def _validate_socket_path(cls, v: Any) -> str:
        if v is None:
            return ""
        text = str(v).strip()
        if not text:
            return ""
        return str(_expand_path(text))

    @field_validator("unload_on_idle", mode="before")
    @classmethod
    def _validate_unload_on_idle(cls, v: Any) -> float | None:
        return parse_idle_duration(v)

    @field_validator("cwd", mode="before")
    @classmethod
    def _validate_cwd(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return default_lifeos_cwd()
        return _expand_path(v)

    @field_validator("config_overlay", "preamble_file", mode="before")
    @classmethod
    def _validate_optional_path(cls, v: Any) -> Path | None:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return _expand_path(v)

    @field_validator("approver", mode="before")
    @classmethod
    def _validate_approver(cls, v: Any) -> str | None:
        if v is None:
            return None
        text = str(v).strip()
        return text or None

    @property
    def should_restart_on_crash(self) -> bool:
        if self.restart_on_crash is not None:
            return self.restart_on_crash
        return self.start == "always"

    def resolved_bin(self) -> str:
        """Resolve executable path, honoring MYPAI_LIFEOS_BIN when bin == 'lifeos'."""
        if self.bin == "lifeos":
            override = os.environ.get("MYPAI_LIFEOS_BIN", "").strip()
            if override:
                return str(_expand_path(override))
        return str(_expand_path(self.bin)) if ("/" in self.bin or "$" in self.bin) else self.bin

    def resolved_preamble(self, default: str = "") -> str:
        """Return explicit inline preamble, preamble_file contents (fail closed if missing), or default."""
        if self.preamble is not None:
            return self.preamble
        if self.preamble_file is not None:
            if not self.preamble_file.is_file():
                raise FileNotFoundError(
                    f"Session {self.name}: preamble_file not found: {self.preamble_file}"
                )
            text = self.preamble_file.read_text(encoding="utf-8")
            if not text.strip():
                raise ValueError(
                    f"Session {self.name}: preamble_file is empty: {self.preamble_file}"
                )
            return text
        return default


class SystemOpsConfig(BaseModel):
    """Gateway-side opt-in policy for /system restart & upgrade requests."""

    allow_agent_requests: bool = False


def _default_local_work_root() -> Path:
    override = (os.environ.get("MYPAI_WORKBOARD_ROOT") or "").strip()
    if override:
        return _expand_path(override)
    return Path.home() / "agent-private" / "workboard"


def _default_cloud_work_root() -> Path:
    return default_cloud_work_root()


class BoardConfig(BaseModel):
    """Principal Work Board storage roots, WIP caps, stage timeouts, and JIT Dispatcher knobs."""

    enabled: bool = True
    local_work_root: Path = Field(default_factory=_default_local_work_root)
    cloud_work_root: Path = Field(default_factory=_default_cloud_work_root)
    wip_local_planning: int = Field(default=1, ge=1, le=4)
    wip_local_building: int = Field(default=1, ge=1, le=4)
    wip_cloud_planning: int = Field(default=3, ge=1, le=10)
    wip_cloud_building: int = Field(default=3, ge=1, le=10)
    wip_cloud_verifying: int = Field(default=3, ge=1, le=10)
    high_priority_threshold: int = Field(default=200, ge=1, le=10000)
    default_cloud_runner: Literal["agy", "omp-cloud"] = "agy"
    max_attempts: int = Field(default=3, ge=1, le=20)
    infra_retry_max: int = Field(default=3, ge=0, le=10)
    infra_backoff_seconds: list[int] = Field(default_factory=lambda: [60, 180, 600])
    stage_timeouts: BoardStageTimeoutsConfig = Field(default_factory=BoardStageTimeoutsConfig)
    stage_grace_seconds: int = Field(default=DEFAULT_STAGE_GRACE_SECONDS, ge=10, le=1800)
    build_print_timeout: str = Field(default=DEFAULT_BUILD_PRINT_TIMEOUT, min_length=2)

    @field_validator("local_work_root", mode="before")
    @classmethod
    def _validate_local_work_root(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_local_work_root()
        return _expand_path(v)

    @field_validator("cloud_work_root", mode="before")
    @classmethod
    def _validate_cloud_work_root(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_cloud_work_root()
        return _expand_path(v)


class GatewayFileConfig(BaseModel):
    """Top-level schema for config/gateway.yml (deployed to ~/.config/mypai/gateway.yml)."""

    schema_version: int = 1
    presence: PresenceConfig = Field(default_factory=PresenceConfig)
    attention: AttentionPolicyConfig = Field(default_factory=AttentionPolicyConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    decisions: DecisionsConfig = Field(default_factory=DecisionsConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    signal: SignalSectionConfig = Field(default_factory=SignalSectionConfig)
    chat: ChatSectionConfig = Field(default_factory=ChatSectionConfig)
    syncthing: SyncthingConfig = Field(default_factory=SyncthingConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
    pim: PimConfig = Field(default_factory=PimConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    biofeedback: BioFeedbackConfig = Field(default_factory=BioFeedbackConfig)
    voice_notes: VoiceNotesConfig = Field(default_factory=VoiceNotesConfig)
    system_ops: SystemOpsConfig = Field(default_factory=SystemOpsConfig)
    board: BoardConfig = Field(default_factory=BoardConfig)
    watchdog: WatchdogSectionConfig = Field(default_factory=WatchdogSectionConfig)
    sessions: list[NamedSessionConfig] = Field(default_factory=list)

    @model_validator(mode="after")
    def _validate_sessions(self) -> GatewayFileConfig:
        by_name: dict[str, NamedSessionConfig] = {}
        enabled_chats: list[str] = []
        for spec in self.sessions:
            if spec.name in by_name:
                raise ValueError(f"Duplicate gateway session name {spec.name!r}")
            by_name[spec.name] = spec
            if spec.enabled and spec.kind == "chat":
                enabled_chats.append(spec.name)
        if len(enabled_chats) > 1:
            raise ValueError(
                f"Multiple enabled kind='chat' sessions configured ({enabled_chats}); "
                "only one primary chat session is supported."
            )
        for spec in self.sessions:
            if spec.approver is None:
                continue
            if spec.approver == spec.name:
                raise ValueError(f"Session {spec.name!r} cannot designate itself as approver")
            target = by_name.get(spec.approver)
            if target is None:
                raise ValueError(
                    f"Session {spec.name!r} references unknown approver {spec.approver!r}"
                )
            if target.approver is not None:
                raise ValueError(
                    f"Approver session {target.name!r} must have approver: null "
                    f"(delegation chains are forbidden; found {target.approver!r})"
                )
        return self


class GatewayConfig(BaseSettings):
    """Runtime settings for mypai-gateway."""

    model_config = SettingsConfigDict(
        env_prefix="MYPAI_GATEWAY_",
        extra="ignore",
    )

    host: str = DEFAULT_GATEWAY_HOST
    port: int = DEFAULT_GATEWAY_PORT
    config_file: Path | None = Field(
        default_factory=lambda: _env_optional_path("MYPAI_GATEWAY_CONFIG_FILE"),
    )
    session_supervisor_interval_seconds: float = 30.0

    # Role-bound Gateway token secrets (8 cryptographic role identities, zero shared tokens)
    token_admin: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_ADMIN", ""),
    )
    token_admin_cloud: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_ADMIN_CLOUD", ""),
    )
    token_coordinator: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_COORDINATOR", ""),
    )
    token_peer: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_PEER", ""),
    )
    token_peer_cloud: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_PEER_CLOUD", ""),
    )
    token_limited: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_LIMITED", ""),
    )
    token_dagu_internal: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_DAGU_INTERNAL", ""),
    )
    token_desktop_bridge: str = Field(
        default_factory=lambda: os.environ.get("MYPAI_TOKEN_DESKTOP_BRIDGE", ""),
    )
    pulse_token: str = Field(
        default_factory=lambda: (
            os.environ.get("MYPAI_PULSE_TOKEN") or os.environ.get("PULSE_TOKEN") or ""
        ),
    )
    ui_password: str = Field(
        default_factory=lambda: os.environ.get("PRINCIPAL_GATEWAY_UI_PASSWORD", ""),
    )
    signal_owner_uuid: str = Field(
        default_factory=lambda: os.environ.get("SIGNAL_OWNER_UUID", ""),
    )
    signal_account: str = Field(
        default_factory=lambda: os.environ.get("SIGNAL_ACCOUNT", ""),
    )

    # Downstream service endpoints
    postgres_dsn: str = Field(
        default_factory=lambda: os.environ.get(
            "MYPAI_POSTGRES_DSN",
            DEFAULT_POSTGRES_DSN,
        ),
    )
    signal_sse_url: str = f"{DEFAULT_SIGNAL_RPC_URL}/api/v1/events"
    signal_rpc_url: str = f"{DEFAULT_SIGNAL_RPC_URL}/api/v1/rpc"
    router_base_url: str = Field(
        default_factory=lambda: normalize_router_base_url(),
    )
    dagu_base_url: str = DEFAULT_DAGU_BASE_URL
    dagu_auth_user: str = Field(
        default_factory=lambda: os.environ.get("DAGU_AUTH_BASIC_USERNAME", DEFAULT_DAGU_AUTH_USER),
    )
    dagu_auth_password: str = Field(
        default_factory=lambda: os.environ.get("DAGU_AUTH_BASIC_PASSWORD", ""),
    )

    # Media & cross-sandbox attachment store
    inbox_dir: Path = Field(default_factory=_default_inbox_dir)
    attachments_dir: Path = Field(default_factory=_default_attachments_dir)
    max_attachment_bytes: int = 50 * 1024 * 1024  # 50 MiB
    attachment_ttl_seconds: int = DEFAULT_ATTACHMENT_UPLOAD_TTL_SECONDS  # 15 min (inbound/uploads)
    attachment_retention_seconds: int = DEFAULT_ATTACHMENT_RETENTION_SECONDS  # 14 d (informs/chat)
    whisper_model: str = DEFAULT_STT_MODEL
    whisper_timeout_seconds: float = 60.0

    # Timing & pacing
    outbound_pace_seconds: float = 0.25
    outbound_chunk_chars: int = DEFAULT_OUTBOUND_CHUNK_CHARS
    outbound_idempotency_ttl_seconds: int = 600  # 10 min
    attachment_grace_seconds: float = 5.0
    lifecycle_reaper_interval_seconds: float = DEFAULT_LIFECYCLE_REAPER_INTERVAL_SECONDS
    bare_approval_max_age_seconds: int = DEFAULT_APPROVAL_TTL_SECONDS
    gateway_event_ttl_seconds: int = DEFAULT_GATEWAY_EVENT_TTL_SECONDS  # 14 d
    sse_reconnect_min_seconds: float = 1.0
    sse_reconnect_max_seconds: float = 30.0
    allow_bare_single_approval: bool = True

    # Chat recall & runtime defaults (named sessions live in config/gateway.yml)
    chat_turn_timeout_seconds: float = (
        DEFAULT_SESSION_TURN_TIMEOUT_SECONDS  # 5 min max wait per RPC turn
    )
    chat_typing_delay_seconds: float = 5.0
    chat_typing_interval_seconds: float = 10.0
    chat_embedding_model: str = DEFAULT_EMBED_MODEL
    chat_summary_model: str = Field(
        default_factory=lambda: os.environ.get(
            "LIFEOS_TOOLS_MODEL_NAME",
            DEFAULT_LOCAL_CHAT_MODEL,
        ),
    )
    chat_recall_summary_limit: int = DEFAULT_CHAT_RECALL_SUMMARY_LIMIT
    chat_recall_turn_limit: int = DEFAULT_CHAT_RECALL_TURN_LIMIT
    chat_recent_turn_limit: int = DEFAULT_CHAT_RECENT_TURN_LIMIT
    omp_daemon_dir: Path = Field(
        default_factory=lambda: Path(
            os.environ.get("OMP_DAEMON_DIR", str(default_omp_daemon_dir()))
        ),
    )

    # Structured sections loaded from config/gateway.yml
    presence: PresenceConfig = Field(default_factory=PresenceConfig)
    attention: AttentionPolicyConfig = Field(default_factory=AttentionPolicyConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    decisions: DecisionsConfig = Field(default_factory=DecisionsConfig)
    notifications: NotificationsConfig = Field(default_factory=NotificationsConfig)
    signal: SignalSectionConfig = Field(default_factory=SignalSectionConfig)
    chat: ChatSectionConfig = Field(default_factory=ChatSectionConfig)
    syncthing: SyncthingConfig = Field(default_factory=SyncthingConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
    pim: PimConfig = Field(default_factory=PimConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    telemetry: TelemetryConfig = Field(default_factory=TelemetryConfig)
    biofeedback: BioFeedbackConfig = Field(default_factory=BioFeedbackConfig)
    voice_notes: VoiceNotesConfig = Field(default_factory=VoiceNotesConfig)
    system_ops: SystemOpsConfig = Field(default_factory=SystemOpsConfig)
    board: BoardConfig = Field(default_factory=BoardConfig)
    watchdog: WatchdogSectionConfig = Field(default_factory=WatchdogSectionConfig)

    def role_token_env_map(self) -> dict[str, str]:
        """Return configured MYPAI_TOKEN_* mapping derived from role_auth.ROLE_TOKEN_ENV_VARS SSOT."""
        from mypai.gateway.role_auth import ROLE_TOKEN_ENV_VARS, TOKEN_ID_TO_ROLE

        out: dict[str, str] = {}
        for token_id, env_var in ROLE_TOKEN_ENV_VARS.items():
            role = TOKEN_ID_TO_ROLE[token_id]
            attr_name = f"token_{role.replace('-', '_')}"
            val = getattr(self, attr_name, "")
            if isinstance(val, str) and val.strip():
                out[env_var] = val.strip()
        return out

    def token_for_role(self, role: str) -> str:
        """Return raw token string configured for a specific role (empty if unconfigured)."""
        from mypai.gateway.role_auth import ROLE_TO_TOKEN_ID

        norm = (role or "").strip().lower()
        if norm.startswith("token:"):
            norm = norm[len("token:") :]
        if norm not in ROLE_TO_TOKEN_ID:
            return ""
        attr_name = f"token_{norm.replace('-', '_')}"
        val = getattr(self, attr_name, "")
        return val.strip() if isinstance(val, str) else ""

    def build_role_token_registry(self, *, db: Any = None) -> Any:
        """Construct a ``RoleTokenRegistry`` seeded strictly from configured role tokens."""
        from mypai.gateway.role_auth import RoleTokenRegistry

        return RoleTokenRegistry.from_env(env=self.role_token_env_map(), db=db)

    def apply_file_config(self, file_cfg: GatewayFileConfig) -> None:
        """Hydrate structured sections from gateway.yml."""
        self.presence = file_cfg.presence
        self.attention = file_cfg.attention
        self.routing = file_cfg.routing
        self.decisions = file_cfg.decisions
        self.notifications = file_cfg.notifications
        self.signal = file_cfg.signal
        self.chat = file_cfg.chat
        if file_cfg.chat.summary_model:
            self.chat_summary_model = file_cfg.chat.summary_model
        self.syncthing = file_cfg.syncthing
        self.ui = file_cfg.ui
        self.pim = file_cfg.pim
        self.voice = file_cfg.voice
        self.telemetry = file_cfg.telemetry
        self.biofeedback = file_cfg.biofeedback
        self.voice_notes = file_cfg.voice_notes
        self.system_ops = file_cfg.system_ops
        self.board = file_cfg.board
        self.watchdog = file_cfg.watchdog
        if file_cfg.watchdog.default_turn_timeout_seconds:
            self.chat_turn_timeout_seconds = file_cfg.watchdog.default_turn_timeout_seconds


def resolve_config_file(explicit: Path | None = None) -> Path:
    """Resolve the canonical gateway.yml path (explicit -> MYPAI_GATEWAY_CONFIG_FILE -> ~/.config/mypai/gateway.yml)."""
    if explicit is not None:
        return _expand_path(explicit)
    env_path = _env_optional_path("MYPAI_GATEWAY_CONFIG_FILE")
    if env_path is not None:
        return env_path
    return default_gateway_config_path()


def load_gateway_file(config_file: Path | None) -> GatewayFileConfig:
    """Load config/gateway.yml explicitly (fail closed if missing or empty)."""
    if config_file is None:
        config_file = resolve_config_file()

    resolved = _expand_path(config_file)
    if not resolved.is_file():
        raise FileNotFoundError(
            f"Gateway config file not found: {resolved} "
            "(deploy via `sandbox-ctl install mypai --new-config-from .` or pass --config)"
        )

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if raw is None:
        raise ValueError(f"{resolved}: gateway config file is empty")
    if not isinstance(raw, dict):
        raise ValueError(f"{resolved}: top-level YAML document must be a mapping")
    return GatewayFileConfig.model_validate(raw)
