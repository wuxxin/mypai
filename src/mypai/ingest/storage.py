"""Declarative personal signal ingestion storage configuration (``storage.yml``).

Loads all ingestion roots strictly from ``$LIFEOS_CWD/USER/CONFIG/storage.yml``
with zero hardcoded host paths in Python. Provides Pydantic schema validation,
safe glob/path expansion, and explicit unconfigured defaults when the YAML file
has not yet been created.
"""

from __future__ import annotations

import glob
import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, Field, field_validator

from mypai.defaults import default_lifeos_cwd, expand_env_path

InitialScanMode = Literal["baseline_only", "gradual_backfill"]

DEFAULT_STORAGE_CONFIG_RELPATH = Path("USER/CONFIG/storage.yml")
DEFAULT_LEDGER_RELPATH = Path("USER/STATE/signal-ingest-ledger.db")
DEFAULT_YOUTUBE_TRACKS_RELPATH = Path("USER/CONFIG/youtube-tracks.yml")
DEFAULT_KNOWLEDGE_RELPATH = Path("USER/MEMORY/KNOWLEDGE")
DEFAULT_DOCS_ARCHIVE_RELPATH = Path("USER/ARCHIVE/documents")
DEFAULT_SCREENSHOTS_ARCHIVE_RELPATH = Path("USER/ARCHIVE/screenshots")

DEFAULT_SETTLE_SECONDS = 4.0
DEFAULT_BATCH_SIZE = 20
DEFAULT_SCREENSHOT_JUNK_TTL_DAYS = 14
DEFAULT_CAMERA_PRUNE_DAYS = 180


class StorageConfigError(ValueError):
    """Raised when ``storage.yml`` contains invalid YAML or fails schema validation."""


def expand_storage_path(raw: str | Path, *, env: Mapping[str, str] | None = None) -> Path:
    """Expand ``~`` and environment variables in *raw* into a resolved ``Path``."""
    if env is None:
        return expand_env_path(raw)
    text = str(raw).strip()
    for key, value in env.items():
        text = text.replace(f"${{{key}}}", value).replace(f"${key}", value)
    if text.startswith("~") and "HOME" in env:
        home = env["HOME"].rstrip("/")
        if text == "~":
            text = home
        elif text.startswith("~/"):
            text = f"{home}/{text[2:]}"
    return Path(os.path.expandvars(text)).expanduser()


def expand_glob_roots(
    patterns: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
    dirs_only: bool = True,
) -> list[Path]:
    """Expand declarative glob patterns into sorted, deduplicated existing paths."""
    resolved: list[Path] = []
    seen: set[Path] = set()
    for raw_pattern in patterns:
        cleaned = str(raw_pattern or "").strip()
        if not cleaned:
            continue
        expanded = str(expand_storage_path(cleaned, env=env))
        matches = glob.glob(expanded, recursive=False)
        if not matches and not any(ch in expanded for ch in ("*", "?", "[")):
            candidate = Path(expanded)
            if candidate.exists():
                matches = [str(candidate)]
        for match in sorted(matches):
            p = Path(match).expanduser()
            try:
                real = p.resolve()
            except OSError:
                continue
            if dirs_only and not real.is_dir():
                continue
            if not dirs_only and not real.exists():
                continue
            if real not in seen:
                seen.add(real)
                resolved.append(real)
    return resolved


def _optional_path(value: Any) -> Path | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return expand_env_path(text)


def _path_list(value: Any) -> list[Path]:
    if value is None:
        return []
    if isinstance(value, (str, Path)):
        p = _optional_path(value)
        return [p] if p is not None else []
    if not isinstance(value, list):
        raise ValueError("Expected a list of directory paths")
    out: list[Path] = []
    for item in value:
        p = _optional_path(item)
        if p is not None:
            out.append(p)
    return out


def _glob_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if not isinstance(value, list):
        raise ValueError("Expected a list of glob pattern strings")
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            out.append(text)
    return out


class StorageConfig(BaseModel):
    """Validated declarative storage configuration loaded from ``storage.yml``."""

    screenshots_dir: Path | None = None
    screenshots_archive_dir: Path | None = None
    bibliothek_dirs: list[Path] = Field(default_factory=list)
    private_pics_archive: Path | None = None
    private_docs_archive: Path | None = None
    public_fun_pics_dir: Path | None = None
    device_camera_globs: list[str] = Field(default_factory=list)
    device_documents_globs: list[str] = Field(default_factory=list)
    device_audionotes_globs: list[str] = Field(default_factory=list)
    bodyscale_globs: list[str] = Field(default_factory=list)

    settle_seconds: float = Field(default=DEFAULT_SETTLE_SECONDS, ge=0.0, le=300.0)
    batch_size: int = Field(default=DEFAULT_BATCH_SIZE, ge=1, le=200)
    initial_scan: InitialScanMode = "baseline_only"
    screenshot_junk_ttl_days: int = Field(default=DEFAULT_SCREENSHOT_JUNK_TTL_DAYS, ge=1, le=365)
    camera_prune_days: int = Field(default=DEFAULT_CAMERA_PRUNE_DAYS, ge=1, le=3650)

    ledger_path: Path | None = None
    knowledge_index_dir: Path | None = None
    youtube_tracks_config: Path | None = None
    github_stars_username: str | None = None

    configured: bool = False
    config_path: Path | None = None
    lifeos_cwd: Path | None = None

    @field_validator(
        "screenshots_dir",
        "screenshots_archive_dir",
        "private_pics_archive",
        "private_docs_archive",
        "public_fun_pics_dir",
        "ledger_path",
        "knowledge_index_dir",
        "youtube_tracks_config",
        "config_path",
        "lifeos_cwd",
        mode="before",
    )
    @classmethod
    def _validate_opt_path(cls, value: Any) -> Path | None:
        return _optional_path(value)

    @field_validator("bibliothek_dirs", mode="before")
    @classmethod
    def _validate_bibliothek_dirs(cls, value: Any) -> list[Path]:
        return _path_list(value)

    @field_validator(
        "device_camera_globs",
        "device_documents_globs",
        "device_audionotes_globs",
        "bodyscale_globs",
        mode="before",
    )
    @classmethod
    def _validate_globs(cls, value: Any) -> list[str]:
        return _glob_list(value)

    @field_validator("github_stars_username", mode="before")
    @classmethod
    def _validate_github_user(cls, value: Any) -> str | None:
        if value is None:
            return None
        cleaned = str(value).strip()
        return cleaned or None

    def effective_lifeos_cwd(self) -> Path:
        return self.lifeos_cwd or default_lifeos_cwd()

    def effective_ledger_path(self) -> Path:
        return self.ledger_path or (self.effective_lifeos_cwd() / DEFAULT_LEDGER_RELPATH)

    def effective_knowledge_dir(self) -> Path:
        return self.knowledge_index_dir or (self.effective_lifeos_cwd() / DEFAULT_KNOWLEDGE_RELPATH)

    def effective_docs_archive_dir(self) -> Path:
        return self.private_docs_archive or (
            self.effective_lifeos_cwd() / DEFAULT_DOCS_ARCHIVE_RELPATH
        )

    def effective_screenshots_archive_dir(self) -> Path:
        return self.screenshots_archive_dir or (
            self.effective_lifeos_cwd() / DEFAULT_SCREENSHOTS_ARCHIVE_RELPATH
        )

    def effective_youtube_tracks_path(self) -> Path:
        return self.youtube_tracks_config or (
            self.effective_lifeos_cwd() / DEFAULT_YOUTUBE_TRACKS_RELPATH
        )

    def resolve_camera_roots(self) -> list[Path]:
        return expand_glob_roots(self.device_camera_globs, dirs_only=True)

    def resolve_document_roots(self) -> list[Path]:
        return expand_glob_roots(self.device_documents_globs, dirs_only=True)

    def resolve_audionote_roots(self) -> list[Path]:
        return expand_glob_roots(self.device_audionotes_globs, dirs_only=True)

    def resolve_bodyscale_paths(self) -> list[Path]:
        return expand_glob_roots(self.bodyscale_globs, dirs_only=False)


def resolve_storage_config_path(
    *,
    lifeos_cwd: Path | str | None = None,
    config_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
) -> tuple[Path, Path]:
    """Return ``(resolved_lifeos_cwd, resolved_storage_yml_path)``."""
    effective_env = os.environ if env is None else env
    if lifeos_cwd is not None and str(lifeos_cwd).strip():
        resolved_lifeos = expand_storage_path(lifeos_cwd, env=effective_env)
    else:
        env_lifeos = (effective_env.get("LIFEOS_CWD") or "").strip()
        resolved_lifeos = (
            expand_storage_path(env_lifeos, env=effective_env)
            if env_lifeos
            else default_lifeos_cwd()
        )
    if config_path is not None and str(config_path).strip():
        resolved_cfg = expand_storage_path(config_path, env=effective_env)
    else:
        resolved_cfg = resolved_lifeos / DEFAULT_STORAGE_CONFIG_RELPATH
    return resolved_lifeos, resolved_cfg


def load_storage_config(
    *,
    lifeos_cwd: Path | str | None = None,
    config_path: Path | str | None = None,
    env: Mapping[str, str] | None = None,
    require_exists: bool = False,
) -> StorageConfig:
    """Load and validate ``$LIFEOS_CWD/USER/CONFIG/storage.yml``.

    When ``storage.yml`` does not exist and ``require_exists`` is False, returns an
    explicitly unconfigured ``StorageConfig(configured=False)`` with zero hidden
    hardcoded ingestion paths.
    """
    resolved_lifeos, resolved_cfg = resolve_storage_config_path(
        lifeos_cwd=lifeos_cwd,
        config_path=config_path,
        env=env,
    )
    if not resolved_cfg.is_file():
        if require_exists:
            raise StorageConfigError(f"Storage config not found: {resolved_cfg}")
        return StorageConfig(
            configured=False,
            config_path=resolved_cfg,
            lifeos_cwd=resolved_lifeos,
        )

    try:
        raw_text = resolved_cfg.read_text(encoding="utf-8")
        raw_data = yaml.safe_load(raw_text)
    except (OSError, yaml.YAMLError) as exc:
        raise StorageConfigError(f"Failed to read {resolved_cfg}: {exc}") from exc

    if raw_data is None:
        raw_data = {}
    if not isinstance(raw_data, dict):
        raise StorageConfigError(f"{resolved_cfg} must contain a top-level YAML mapping")

    # Support optional nested `storage:` wrapper if present while favoring flat keys.
    payload: dict[str, Any] = (
        dict(raw_data["storage"])
        if isinstance(raw_data.get("storage"), dict) and len(raw_data) == 1
        else dict(raw_data)
    )
    payload["configured"] = True
    payload["config_path"] = resolved_cfg
    payload["lifeos_cwd"] = resolved_lifeos

    try:
        return StorageConfig.model_validate(payload)
    except Exception as exc:
        raise StorageConfigError(f"Invalid storage config {resolved_cfg}: {exc}") from exc


__all__ = [
    "DEFAULT_BATCH_SIZE",
    "DEFAULT_CAMERA_PRUNE_DAYS",
    "DEFAULT_DOCS_ARCHIVE_RELPATH",
    "DEFAULT_KNOWLEDGE_RELPATH",
    "DEFAULT_LEDGER_RELPATH",
    "DEFAULT_SCREENSHOTS_ARCHIVE_RELPATH",
    "DEFAULT_SCREENSHOT_JUNK_TTL_DAYS",
    "DEFAULT_SETTLE_SECONDS",
    "DEFAULT_STORAGE_CONFIG_RELPATH",
    "DEFAULT_YOUTUBE_TRACKS_RELPATH",
    "InitialScanMode",
    "StorageConfig",
    "StorageConfigError",
    "expand_glob_roots",
    "expand_storage_path",
    "load_storage_config",
    "resolve_storage_config_path",
]
