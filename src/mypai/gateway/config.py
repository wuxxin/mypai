"""Configuration for mypai-principal-gateway and its managed named sessions."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)

_DURATION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([smhd]?)\s*$", re.IGNORECASE)
_DURATION_MULTIPLIERS = {"": 1.0, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}


def _default_inbox_dir() -> Path:
    return Path.home() / "agent-shared" / "inbox" / "signal"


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


class NamedSessionConfig(BaseModel):
    """Declarative configuration for one gateway-managed named RPC session (from mypai.yml)."""

    name: str = Field(min_length=1)
    kind: Literal["chat", "agent"] = "agent"
    enabled: bool = True
    start: Literal["on_demand", "always"] = "on_demand"
    unload_on_idle: float | None = 3600.0
    bin: str = "lifeos"
    cwd: Path = Field(
        default_factory=lambda: _expand_path(
            os.environ.get("LIFEOS_CWD", str(Path.home() / "agent-private" / "lifeos"))
        ),
    )
    peers_role: Literal["limited", "normal", "coordinator", "admin"] = "normal"
    quiet: bool = True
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

    @field_validator("preamble_file", mode="before")
    @classmethod
    def _validate_preamble_file(cls, v: Any) -> Path | None:
        if v is None or (isinstance(v, str) and not v.strip()):
            return None
        return _expand_path(v)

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

    # Phase 4: Chat recall & runtime defaults (named sessions themselves live in mypai.yml gateway.sessions)
    chat_turn_timeout_seconds: float = 300.0  # 5 min max wait per RPC turn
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


def resolve_config_file(explicit: Path | None = None) -> Path | None:
    """Find the active mypai.yml in standard priority order."""
    if explicit is not None:
        return _expand_path(explicit)
    env_path = _env_optional_path("MYPAI_GATEWAY_CONFIG_FILE")
    if env_path is not None:
        return env_path
    candidates: list[Path] = [
        Path.home() / ".config" / "mypai" / "mypai.yml",
    ]
    install_src = os.environ.get("LAUNCHER_INSTALL_SOURCE", "").strip()
    if install_src:
        candidates.append(_expand_path(install_src) / "mypai.yml")
    candidates.append(Path.home() / "agent-shared" / "code" / "mypai" / "mypai.yml")
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def load_named_sessions(config_file: Path | None) -> list[NamedSessionConfig]:
    """Load gateway.sessions from mypai.yml explicitly (no silent defaults or hidden fallbacks)."""
    if config_file is None:
        return []

    resolved = _expand_path(config_file)
    if not resolved.is_file():
        raise FileNotFoundError(f"Gateway config_file not found: {resolved}")

    raw = yaml.safe_load(resolved.read_text(encoding="utf-8"))
    if raw is None:
        return []
    if not isinstance(raw, dict):
        raise ValueError(f"{resolved}: top-level YAML document must be a mapping")

    gw_section = raw.get("gateway")
    if gw_section is None:
        return []
    if not isinstance(gw_section, dict):
        raise ValueError(f"{resolved}: gateway section must be a mapping")

    raw_sessions = gw_section.get("sessions")
    if raw_sessions is None:
        return []
    if not isinstance(raw_sessions, list):
        raise ValueError(f"{resolved}: gateway.sessions must be a list")

    sessions: list[NamedSessionConfig] = []
    seen: set[str] = set()
    for entry in raw_sessions:
        if not isinstance(entry, dict):
            raise ValueError(f"{resolved}: each gateway.sessions item must be a mapping")
        spec = NamedSessionConfig.model_validate(entry)
        if spec.name in seen:
            raise ValueError(f"{resolved}: duplicate gateway session name {spec.name!r}")
        seen.add(spec.name)
        sessions.append(spec)
    return sessions
