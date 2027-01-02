"""Single canonical source of scalar operational defaults for MyPAI Python components.

All Python modules under ``src/mypai/`` and CLI launchers under ``bin/`` import
shared service URLs, ports, timeouts, limits, and runtime paths from here
instead of duplicating literals across modules.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Mapping
from pathlib import Path
from typing import Literal

# Service hosts, ports, and URLs
DEFAULT_GATEWAY_HOST = "127.0.0.1"
DEFAULT_GATEWAY_PORT = 22085
DEFAULT_GATEWAY_URL = f"http://{DEFAULT_GATEWAY_HOST}:{DEFAULT_GATEWAY_PORT}"

DEFAULT_ROUTER_BASE_URL = "http://127.0.0.1:21080/v1"

DEFAULT_DAGU_BASE_URL = "http://127.0.0.1:22080/dagu"
DEFAULT_DAGU_MCP_URL = f"{DEFAULT_DAGU_BASE_URL}/mcp"
DEFAULT_DAGU_AUTH_USER = "mypai"

DEFAULT_UI_USERNAME = "mypai"
DEFAULT_UI_COOKIE_NAME = "mypai_ui_session"
DEFAULT_UI_SESSION_TTL_SECONDS = 86400
DEFAULT_UI_TICKET_TTL_SECONDS = 30

DEFAULT_PULSE_BASE_URL = "http://127.0.0.1:31337"
DEFAULT_SYNCTHING_URL = "http://127.0.0.1:8384"

DEFAULT_SIGNAL_RPC_URL = "http://127.0.0.1:20888"

DEFAULT_POSTGRES_DSN = "postgresql://mypai@127.0.0.1:5432/mypai_gateway"

# Default logical model-class aliases (physical bindings live in config/inference/router.yml)
LOGICAL_MODEL_ALIASES: tuple[str, ...] = (
    "chat",
    "tiny",
    "embedding",
    "fim",
    "stt",
    "tts",
    "image",
    "rerank",
)

# Default local models (logical model-class aliases; physical bindings live in config/inference/router.yml)
DEFAULT_LOCAL_CHAT_MODEL = "llama.cpp/chat"
DEFAULT_TINY_MODEL = "tiny"
DEFAULT_STT_MODEL = "stt"
DEFAULT_TTS_MODEL = "tts"
DEFAULT_TTS_VOICE = "af_heart"
DEFAULT_EMBED_MODEL = "embedding"
DEFAULT_FIM_MODEL = "fim"
DEFAULT_IMAGE_MODEL = "image"

# Work Board stage defaults & canonical status / MPRIS literals (zero heavy imports for mypai-mcp)
DEFAULT_BUILD_PRINT_TIMEOUT = "20m"
DEFAULT_STAGE_GRACE_SECONDS = 120
BoardStatus = Literal[
    "ideas",
    "backlog",
    "planning",
    "planned",
    "building",
    "verifying",
    "review",
    "approved_to_ship",
    "shipping",
    "done",
    "parked",
]
ALLOWED_MPRIS_ACTIONS: tuple[str, ...] = (
    "play_pause",
    "play",
    "pause",
    "next",
    "previous",
    "status",
    "rescan",
    "players",
    "select_player",
    "launch_default",
)
MprisAction = Literal[
    "play_pause",
    "play",
    "pause",
    "next",
    "previous",
    "status",
    "rescan",
    "players",
    "select_player",
    "launch_default",
]
ALLOWED_BANNER_LEVELS: tuple[str, ...] = ("info", "success", "warning", "urgent")
BannerLevel = Literal["info", "success", "warning", "urgent"]

# Default cloud models
DEFAULT_OMP_CLOUD_MODEL = "deepseek/deepseek-flash"

# Operational timeouts, TTLs, and retry backoffs
DEFAULT_HTTP_TIMEOUT_SECONDS = 30.0
DEFAULT_APPROVAL_TTL_SECONDS = 300
DEFAULT_LIFECYCLE_REAPER_INTERVAL_SECONDS = 10.0
DEFAULT_CONTROLLER_SLA_SECONDS = 30.0
DEFAULT_DESKTOP_IDLE_AFK_SECONDS = 300
DEFAULT_MESSENGER_STICKY_TTL_SECONDS = 1800
DEFAULT_SESSION_UNLOAD_IDLE_SECONDS = 3600.0
DEFAULT_SESSION_TURN_TIMEOUT_SECONDS = 300.0
DEFAULT_RPC_REQUEST_TIMEOUT_SECONDS = 120.0
DEFAULT_RETRY_BACKOFFS: tuple[float, ...] = (1.0, 3.0, 9.0)

# Gateway retention, chunking, attachments, and recall limits
DEFAULT_OUTBOUND_CHUNK_CHARS = 3500
DEFAULT_GATEWAY_EVENT_TTL_SECONDS = 14 * 86400
DEFAULT_ATTACHMENT_RETENTION_SECONDS = 14 * 86400
DEFAULT_ATTACHMENT_UPLOAD_TTL_SECONDS = 900
DEFAULT_CHAT_RESTART_CONTEXT_HOURS = 24
DEFAULT_CHAT_RECALL_SUMMARY_LIMIT = 4
DEFAULT_CHAT_RECALL_TURN_LIMIT = 4
DEFAULT_CHAT_RECENT_TURN_LIMIT = 10

# Syncthing drop-folder watcher defaults
DEFAULT_SYNCTHING_DEBOUNCE_SECONDS = 4.0
DEFAULT_SYNCTHING_STORM_THRESHOLD_FILES = 5

# LifeOS state pruner caps
DEFAULT_PRUNE_MAX_FILE_BYTES = 2 * 1024 * 1024
DEFAULT_PRUNE_MAX_ARTIFACT_BYTES = 4 * 1024 * 1024
DEFAULT_PRUNE_MAX_AGE_DAYS = 14.0
DEFAULT_PRUNE_MAX_JSONL_LINES = 500


# System package data root (Arch/AUR FHS install)
SYSTEM_MYPAI_SHARE_DIR = Path("/usr/share/mypai")


def expand_env_path(value: str | Path, *, env: Mapping[str, str] | None = None) -> Path:
    """Expand ``$XDG_RUNTIME_DIR`` (with UID fallback), environment variables, and ``~``."""
    source = os.environ if env is None else env
    text = str(value)
    if "XDG_RUNTIME_DIR" in text and not (source.get("XDG_RUNTIME_DIR") or "").strip():
        fallback_xdg = f"/run/user/{os.getuid()}"
        text = text.replace("${XDG_RUNTIME_DIR}", fallback_xdg).replace(
            "$XDG_RUNTIME_DIR", fallback_xdg
        )
    if env is not None:
        # Honor caller-supplied mapping deterministically without mutating os.environ.
        for key, val in env.items():
            text = text.replace(f"${{{key}}}", val).replace(f"${key}", val)
        return Path(os.path.expandvars(text)).expanduser()
    return Path(os.path.expandvars(text)).expanduser()


def env_optional_path(name: str, *, env: Mapping[str, str] | None = None) -> Path | None:
    """Return an expanded Path from env var *name*, or None when unset or blank."""
    source = os.environ if env is None else env
    raw = (source.get(name) or "").strip()
    return expand_env_path(raw, env=source) if raw else None


def normalize_router_base_url(
    raw: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve and normalize the local-router base URL so it always ends with ``/v1``.

    Precedence: explicit *raw* -> ``LOCAL_ROUTER_BASE_URL`` -> ``OPENAI_BASE_URL`` ->
    ``DEFAULT_ROUTER_BASE_URL``.
    """
    source = os.environ if env is None else env
    candidate = (
        (raw or "").strip()
        or (source.get("LOCAL_ROUTER_BASE_URL") or "").strip()
        or (source.get("OPENAI_BASE_URL") or "").strip()
        or DEFAULT_ROUTER_BASE_URL
    ).rstrip("/")
    if not candidate.endswith("/v1"):
        candidate = f"{candidate}/v1"
    return candidate


def resolve_gateway_url(
    raw: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the Principal Gateway base URL (no trailing slash)."""
    source = os.environ if env is None else env
    return (
        (raw or "").strip()
        or (source.get("PRINCIPAL_GATEWAY_URL") or "").strip()
        or DEFAULT_GATEWAY_URL
    ).rstrip("/")


def resolve_dagu_base_url(
    raw: str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> str:
    """Resolve the Dagu HTTP base URL (no trailing slash)."""
    source = os.environ if env is None else env
    return (
        (raw or "").strip() or (source.get("DAGU_BASE_URL") or "").strip() or DEFAULT_DAGU_BASE_URL
    ).rstrip("/")


def resolve_dagu_auth(*, env: Mapping[str, str] | None = None) -> tuple[str, str]:
    """Return ``(username, password)`` for Dagu loopback HTTP Basic Auth."""
    source = os.environ if env is None else env
    username = (source.get("DAGU_AUTH_BASIC_USERNAME") or "").strip() or DEFAULT_DAGU_AUTH_USER
    password = source.get("DAGU_AUTH_BASIC_PASSWORD") or ""
    return username, password


def default_xdg_config_home(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = (source.get("XDG_CONFIG_HOME") or "").strip()
    return expand_env_path(raw, env=source) if raw else Path.home() / ".config"


def default_xdg_data_home(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = (source.get("XDG_DATA_HOME") or "").strip()
    return expand_env_path(raw, env=source) if raw else Path.home() / ".local" / "share"


def default_xdg_state_home(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = (source.get("XDG_STATE_HOME") or "").strip()
    return expand_env_path(raw, env=source) if raw else Path.home() / ".local" / "state"


def default_gateway_config_path(*, env: Mapping[str, str] | None = None) -> Path:
    return default_xdg_config_home(env=env) / "mypai" / "gateway.yml"


def default_pricing_config_path(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    override = (source.get("MYPAI_PRICING_CONFIG") or "").strip()
    if override:
        return expand_env_path(override, env=source)
    return default_xdg_config_home(env=source) / "mypai" / "pricing.yml"


def default_attachments_dir(*, env: Mapping[str, str] | None = None) -> Path:
    return default_xdg_state_home(env=env) / "mypai" / "attachments"


def default_mypai_src_dir(*, env: Mapping[str, str] | None = None) -> Path:
    return default_xdg_data_home(env=env) / "mypai" / "src"


def default_web_dist_dir(
    configured: Path | str | None = None,
    *,
    env: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the WebUI ``web-dist`` directory deterministically.

    Precedence:
    1. ``MYPAI_UI_DIST_DIR`` environment variable (if non-empty)
    2. Explicit ``configured`` path (e.g. ``config.ui.dist_dir`` when set)
    3. ``${XDG_DATA_HOME:-~/.local/share}/mypai/web-dist`` if ``index.html`` exists (dev-repo mode)
    4. ``/usr/share/mypai/web-dist`` if ``index.html`` exists (system-package mode)
    5. Fallback ``${XDG_DATA_HOME:-~/.local/share}/mypai/web-dist`` (causes ``/ui`` to return HTTP 503)
    """
    source = os.environ if env is None else env
    override = (source.get("MYPAI_UI_DIST_DIR") or "").strip()
    if override:
        return expand_env_path(override, env=source)
    if configured is not None:
        text = str(configured).strip()
        if text:
            return expand_env_path(text, env=source)
    local_dist = default_xdg_data_home(env=source) / "mypai" / "web-dist"
    if (local_dist / "index.html").is_file():
        return local_dist
    system_dist = SYSTEM_MYPAI_SHARE_DIR / "web-dist"
    if (system_dist / "index.html").is_file():
        return system_dist
    return local_dist


def default_prompts_dir(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    override = (source.get("MYPAI_PROMPTS_DIR") or "").strip()
    if override:
        return expand_env_path(override, env=source)
    return Path.home() / ".omp" / "agent" / "prompts"


def default_desktop_bridge_socket(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    xdg = (source.get("XDG_RUNTIME_DIR") or "").strip() or f"/run/user/{os.getuid()}"
    return Path(xdg) / "mypai" / "desktop-bridge" / "desktop-bridge.sock"


def default_omp_daemon_dir() -> Path:
    return Path.home() / ".omp" / "run" / "daemon"


def default_lifeos_dir(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = (source.get("LIFEOS_DIR") or "").strip()
    return expand_env_path(raw, env=source) if raw else Path.home() / ".claude" / "LIFEOS"


def default_lifeos_cwd(*, env: Mapping[str, str] | None = None) -> Path:
    source = os.environ if env is None else env
    raw = (source.get("LIFEOS_CWD") or "").strip()
    return expand_env_path(raw, env=source) if raw else Path.home() / "agent-private" / "lifeos"


def default_local_work_root(*, env: Mapping[str, str] | None = None) -> Path:
    return default_lifeos_cwd(env=env) / "WORK"


def default_cloud_work_root(*, env: Mapping[str, str] | None = None) -> Path:
    return default_xdg_state_home(env=env) / "mypai" / "work"


def default_pim_snapshot_path(*, env: Mapping[str, str] | None = None) -> Path:
    return default_lifeos_cwd(env=env) / "PIM" / "state" / "latest.json"


def default_signal_inbox_dir() -> Path:
    return Path.home() / "agent-shared" / "inbox" / "signal"


def default_syncthing_inbox_dir() -> Path:
    return Path.home() / "device" / "inbox"


DEFAULT_GATEWAY_TOKEN_KPXC_URI = "kpxc://mypai/mypai@gateway-token-admin.localhost"
DEFAULT_DESKTOP_BRIDGE_TOKEN_KPXC_URI = "kpxc://mypai/mypai@gateway-token-desktop-bridge.localhost"


def resolve_gateway_token(*, env: Mapping[str, str] | None = None) -> str:
    """Return role-bound ``MYPAI_GATEWAY_TOKEN`` from env, or host admin token via ``sandbox-ctl`` outside a sandbox."""
    source = os.environ if env is None else env
    for key in ("MYPAI_GATEWAY_TOKEN", "MYPAI_TOKEN_DESKTOP_BRIDGE"):
        env_tok = (source.get(key) or "").strip()
        if env_tok:
            return env_tok
    if source.get("SANDBOX") or source.get("SANDBOX_NAME"):
        return ""
    sctl = shutil.which("sandbox-ctl")
    if not sctl:
        return ""
    try:
        proc = subprocess.run(
            [sctl, "secret", "get", DEFAULT_GATEWAY_TOKEN_KPXC_URI],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


DESKTOP_BRIDGE_TOKEN_ENV_KEYS: tuple[str, ...] = (
    "MYPAI_TOKEN_DESKTOP_BRIDGE",
    "MYPAI_GATEWAY_TOKEN",
)


def resolve_desktop_bridge_token(
    explicit_token: str = "",
    *,
    env: Mapping[str, str] | None = None,
    allow_kpxc_fallback: bool = False,
) -> str:
    """Resolve role-bound desktop-bridge token cleanly (zero legacy fallback).

    Precedence: explicit arg -> ``MYPAI_TOKEN_DESKTOP_BRIDGE`` -> ``MYPAI_GATEWAY_TOKEN``
    -> optional host KeePassXC lookup outside a sandbox.
    """
    cleaned = explicit_token.strip()
    if cleaned:
        return cleaned
    source = os.environ if env is None else env
    for key in DESKTOP_BRIDGE_TOKEN_ENV_KEYS:
        val = (source.get(key) or "").strip()
        if val:
            return val
    if allow_kpxc_fallback:
        return resolve_desktop_bridge_host_token(env=source)
    return ""


def resolve_desktop_bridge_host_token(*, env: Mapping[str, str] | None = None) -> str:
    """Return ``MYPAI_TOKEN_DESKTOP_BRIDGE`` (or host KeePassXC lookup outside a sandbox)."""
    source = os.environ if env is None else env
    env_tok = (source.get("MYPAI_TOKEN_DESKTOP_BRIDGE") or "").strip()
    if env_tok:
        return env_tok
    if source.get("SANDBOX") or source.get("SANDBOX_NAME"):
        return ""
    sctl = shutil.which("sandbox-ctl")
    if not sctl:
        return ""
    try:
        proc = subprocess.run(
            [sctl, "secret", "get", DEFAULT_DESKTOP_BRIDGE_TOKEN_KPXC_URI],
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""
