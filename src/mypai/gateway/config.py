"""Configuration for mypai-principal-gateway (config/gateway.yml) and its managed named sessions."""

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

log = logging.getLogger(__name__)

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_DURATION_MULTIPLIERS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _default_inbox_dir() -> Path:
    return Path.home() / "agent-shared" / "inbox" / "signal"


def _default_syncthing_inbox_dir() -> Path:
    return Path.home() / "device" / "inbox"


def _default_desktop_bridge_socket() -> Path:
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime:
        return Path(runtime) / "mypai" / "desktop-bridge" / "desktop-bridge.sock"
    return Path(f"/run/user/{os.getuid()}/mypai/desktop-bridge/desktop-bridge.sock")


def _expand_path(value: str | Path) -> Path:
    return Path(os.path.expandvars(str(value))).expanduser()


def _env_optional_path(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return _expand_path(raw) if raw else None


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
    """Quiet-hours window for mobile notifications and interactive approvals."""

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


class MobileBurstDndConfig(BaseModel):
    """Auto-engage Signal DND for z minutes if > x outbound Signal messages occur in y minutes.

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
    """Presence resolution thresholds and desktop bridge settings."""

    desktop_idle_afk_seconds: int = Field(default=300, ge=10, le=86400)
    desktop_return_debounce_seconds: float = Field(default=5.0, ge=0.0, le=300.0)
    desktop_bridge_socket: Path = Field(default_factory=_default_desktop_bridge_socket)
    mobile_silent_hours: SilentHoursConfig = Field(default_factory=SilentHoursConfig)
    mobile_burst_dnd: MobileBurstDndConfig = Field(default_factory=MobileBurstDndConfig)
    high_risk_bypass_silent_hours: bool = True

    @field_validator("desktop_bridge_socket", mode="before")
    @classmethod
    def _validate_socket(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_desktop_bridge_socket()
        return _expand_path(v)


class RoutingConfig(BaseModel):
    """Track 2 unified approval/ask/notification routing knobs."""

    controller_sla_seconds: float = Field(default=30.0, ge=1.0, le=300.0)
    default_approval_ttl_seconds: int = Field(default=300, ge=5, le=86400)
    deferred_digest_max_items: int = Field(default=25, ge=1, le=200)
    parked_return_banner: bool = True


class SignalSectionConfig(BaseModel):
    """Signal transport and UX knobs from gateway.yml."""

    poll_cleanup: Literal["terminate", "remote_delete", "none"] = "remote_delete"


class SyncthingConfig(BaseModel):
    """Syncthing drop-folder watcher knobs (activated in M5)."""

    enabled: bool = False
    inbox_dir: Path = Field(default_factory=_default_syncthing_inbox_dir)
    debounce_seconds: float = Field(default=4.0, ge=0.5, le=60.0)
    storm_threshold_files: int = Field(default=5, ge=2, le=100)

    @field_validator("inbox_dir", mode="before")
    @classmethod
    def _validate_inbox_dir(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _default_syncthing_inbox_dir()
        return _expand_path(v)


class UiConfig(BaseModel):
    """Read-only control-plane Web UI settings (:22085/ui)."""

    enabled: bool = True
    pulse_url: str = "http://127.0.0.1:31337"
    syncthing_url: str = "http://127.0.0.1:8384"


class NamedSessionConfig(BaseModel):
    """Declarative configuration for one gateway-managed named RPC session (from gateway.yml)."""

    name: str = Field(min_length=1)
    kind: Literal["chat", "agent"] = "agent"
    enabled: bool = True
    start: Literal["on_demand", "always"] = "on_demand"
    unload_on_idle: float | None = 3600.0
    bin: str = "lifeos"
    config_overlay: Path | None = None
    cwd: Path = Field(
        default_factory=lambda: _expand_path(
            os.environ.get("LIFEOS_CWD", str(Path.home() / "agent-private" / "lifeos"))
        ),
    )
    peers_role: Literal["limited", "normal", "coordinator", "admin"] = "normal"
    approver: str | None = None
    quiet: bool = True
    skip_default_lifeos_prompt: bool = False
    tools: str | None = None
    extra_args: list[str] = Field(default_factory=list)
    preamble: str | None = None
    preamble_file: Path | None = None
    restart_on_crash: bool | None = None
    turn_timeout_seconds: float | None = None

    @field_validator("unload_on_idle", mode="before")
    @classmethod
    def _validate_unload_on_idle(cls, v: Any) -> float | None:
        return parse_idle_duration(v)

    @field_validator("cwd", mode="before")
    @classmethod
    def _validate_cwd(cls, v: Any) -> Path:
        if v is None or (isinstance(v, str) and not v.strip()):
            return _expand_path(
                os.environ.get("LIFEOS_CWD", str(Path.home() / "agent-private" / "lifeos"))
            )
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
        """Return explicit inline preamble, preamble_file contents, or fallback default."""
        if self.preamble is not None:
            return self.preamble
        if self.preamble_file is not None:
            try:
                return self.preamble_file.read_text(encoding="utf-8")
            except OSError:
                log.warning(
                    "Session %s: could not read preamble_file %s", self.name, self.preamble_file
                )
        return default


class GatewayFileConfig(BaseModel):
    """Top-level schema for config/gateway.yml (deployed to ~/.config/mypai/gateway.yml)."""

    schema_version: int = 1
    presence: PresenceConfig = Field(default_factory=PresenceConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    signal: SignalSectionConfig = Field(default_factory=SignalSectionConfig)
    syncthing: SyncthingConfig = Field(default_factory=SyncthingConfig)
    ui: UiConfig = Field(default_factory=UiConfig)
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
        # Safety invariant: no self-approver, target must exist, and approvers must have approver=null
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
    """Runtime settings for mypai-principal-gateway (:22085)."""

    model_config = SettingsConfigDict(
        env_prefix="MYPAI_GATEWAY_",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 22085
    config_file: Path | None = Field(
        default_factory=lambda: _env_optional_path("MYPAI_GATEWAY_CONFIG_FILE"),
    )
    session_supervisor_interval_seconds: float = 30.0

    # Auth & principal allowlist (read from unprefixed canonical env vars as fallback)
    bearer_token: str = Field(
        default_factory=lambda: os.environ.get("PRINCIPAL_GATEWAY_TOKEN", ""),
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
            "postgresql://mypai@127.0.0.1:5432/mypai_gateway",
        ),
    )
    signal_sse_url: str = "http://127.0.0.1:20888/api/v1/events"
    signal_rpc_url: str = "http://127.0.0.1:20888/api/v1/rpc"
    signal_rest_url: str = "http://127.0.0.1:20889"
    signal_rest_token: str = Field(
        default_factory=lambda: os.environ.get("SIGNAL_REST_TOKEN", ""),
    )
    router_base_url: str = Field(
        default_factory=lambda: os.environ.get("OPENAI_BASE_URL", "http://127.0.0.1:21080/v1"),
    )
    dagu_base_url: str = "http://127.0.0.1:22080"
    dagu_auth_user: str = Field(
        default_factory=lambda: os.environ.get("DAGU_AUTH_BASIC_USERNAME", "mypai"),
    )
    dagu_auth_password: str = Field(
        default_factory=lambda: os.environ.get("DAGU_AUTH_BASIC_PASSWORD", ""),
    )

    # Media & attachment staging
    inbox_dir: Path = Field(default_factory=_default_inbox_dir)
    max_attachment_bytes: int = 50 * 1024 * 1024  # 50 MiB
    attachment_ttl_seconds: int = 900  # 15 min
    whisper_model: str = "whisper-1"
    whisper_timeout_seconds: float = 60.0

    # Timing & pacing
    outbound_pace_seconds: float = 0.25
    outbound_chunk_chars: int = 3500
    outbound_idempotency_ttl_seconds: int = 600  # 10 min
    attachment_grace_seconds: float = 5.0
    coalesce_window_seconds: float = 2.5
    coalesce_max_seconds: float = 8.0
    approval_default_ttl_seconds: int = 300
    approval_reaper_interval_seconds: float = 10.0
    bare_approval_max_age_seconds: int = 300
    seed_default_ttl_seconds: int = 86400  # 24 h
    gateway_event_ttl_seconds: int = 14 * 86400  # 14 d
    sse_reconnect_min_seconds: float = 1.0
    sse_reconnect_max_seconds: float = 30.0
    allow_bare_single_approval: bool = True

    # Phase 4/5: Chat recall & runtime defaults (named sessions live in config/gateway.yml)
    chat_turn_timeout_seconds: float = 300.0  # 5 min max wait per RPC turn
    chat_typing_delay_seconds: float = 5.0
    chat_typing_interval_seconds: float = 10.0
    chat_embedding_model: str = "qwen3-embedding"
    chat_summary_model: str = Field(
        default_factory=lambda: os.environ.get(
            "LIFEOS_TOOLS_MODEL_NAME",
            "qwen3.8-flash-next",
        ),
    )
    chat_recall_summary_limit: int = 4
    chat_recall_turn_limit: int = 4
    chat_recent_turn_limit: int = 10
    omp_daemon_dir: Path = Field(
        default_factory=lambda: Path(
            os.environ.get("OMP_DAEMON_DIR", str(Path.home() / ".omp" / "run" / "daemon"))
        ),
    )

    # Phase 5: Structured sections loaded from config/gateway.yml
    presence: PresenceConfig = Field(default_factory=PresenceConfig)
    routing: RoutingConfig = Field(default_factory=RoutingConfig)
    signal: SignalSectionConfig = Field(default_factory=SignalSectionConfig)
    syncthing: SyncthingConfig = Field(default_factory=SyncthingConfig)
    ui: UiConfig = Field(default_factory=UiConfig)

    def apply_file_config(self, file_cfg: GatewayFileConfig) -> None:
        """Hydrate presence, routing, signal, syncthing, and UI sections from gateway.yml."""
        self.presence = file_cfg.presence
        self.routing = file_cfg.routing
        self.signal = file_cfg.signal
        self.syncthing = file_cfg.syncthing
        self.ui = file_cfg.ui
        self.approval_default_ttl_seconds = file_cfg.routing.default_approval_ttl_seconds


def resolve_config_file(explicit: Path | None = None) -> Path | None:
    """Find the active gateway.yml in standard priority order (never falls back to mypai.yml)."""
    if explicit is not None:
        return _expand_path(explicit)
    env_path = _env_optional_path("MYPAI_GATEWAY_CONFIG_FILE")
    if env_path is not None:
        return env_path
    candidates: list[Path] = [
        Path.home() / ".config" / "mypai" / "gateway.yml",
    ]
    install_src = os.environ.get("LAUNCHER_INSTALL_SOURCE", "").strip()
    if install_src:
        candidates.append(_expand_path(install_src) / "config" / "gateway.yml")
    candidates.append(Path.home() / "agent-shared" / "code" / "mypai" / "config" / "gateway.yml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def load_gateway_file(config_file: Path | None) -> GatewayFileConfig:
    """Load config/gateway.yml explicitly (no silent fallbacks or legacy mypai.yml guessing)."""
    if config_file is None:
        return GatewayFileConfig()

    resolved = _expand_path(config_file)
    if not resolved.is_file():
        raise FileNotFoundError(f"Gateway config file not found: {resolved}")

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if raw is None:
        return GatewayFileConfig()
    if not isinstance(raw, dict):
        raise ValueError(f"{resolved}: top-level YAML document must be a mapping")
    if "gateway" in raw and "sessions" not in raw:
        raise ValueError(
            f"{resolved}: legacy embedded 'gateway:' block is no longer supported; "
            "pass config/gateway.yml (~/.config/mypai/gateway.yml) with top-level 'sessions:'."
        )
    return GatewayFileConfig.model_validate(raw)


def load_named_sessions(config_file: Path | None) -> list[NamedSessionConfig]:
    """Load top-level sessions[] from gateway.yml explicitly."""
    return load_gateway_file(config_file).sessions
