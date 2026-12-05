"""Configuration for mypai-principal-gateway."""

from __future__ import annotations

import os
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _default_inbox_dir() -> Path:
    return Path.home() / "agent-shared" / "inbox" / "signal"


class GatewayConfig(BaseSettings):
    """Runtime settings for mypai-principal-gateway (:22085)."""

    model_config = SettingsConfigDict(
        env_prefix="MYPAI_GATEWAY_",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 22085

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
    sse_reconnect_min_seconds: float = 1.0
    sse_reconnect_max_seconds: float = 30.0
    allow_bare_single_approval: bool = True
