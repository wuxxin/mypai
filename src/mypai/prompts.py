"""Fail-closed canonical prompt asset loader for ``omp/agent/prompts/``."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

from mypai.defaults import default_prompts_dir

_PLACEHOLDER_RE = re.compile(r"\{\{([a-zA-Z_][a-zA-Z0-9_]*)\}\}")


def resolve_prompt_path(relative_name: str, *, prompts_dir: Path | None = None) -> Path:
    """Resolve *relative_name* strictly inside the canonical prompts directory.

    Rejects empty paths, absolute paths, backslashes, NUL bytes, and ``..`` traversal.
    """
    cleaned = relative_name.strip()
    if not cleaned:
        raise ValueError("Prompt asset name must not be empty")
    if "\x00" in cleaned or "\\" in cleaned or cleaned.startswith("/"):
        raise ValueError(f"Invalid prompt asset path: {relative_name!r}")
    parts = Path(cleaned).parts
    if any(part in ("", "..", ".") for part in parts):
        raise ValueError(f"Invalid prompt asset path: {relative_name!r}")

    base = (prompts_dir if prompts_dir is not None else default_prompts_dir()).resolve()
    candidate = base.joinpath(*parts)
    resolved = candidate.resolve()
    if not resolved.is_relative_to(base):
        raise ValueError(f"Prompt asset escapes prompts directory: {relative_name!r}")
    return resolved


def load_prompt_asset(relative_name: str, *, prompts_dir: Path | None = None) -> str:
    """Load a canonical prompt file from ``MYPAI_PROMPTS_DIR`` (fail closed if missing or empty)."""
    path = resolve_prompt_path(relative_name, prompts_dir=prompts_dir)
    if not path.is_file():
        raise FileNotFoundError(
            f"Canonical prompt asset not found: {path} "
            "(deploy via `sandbox-ctl install mypai --new-config-from .` or set MYPAI_PROMPTS_DIR)"
        )
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        raise ValueError(f"Canonical prompt asset is empty: {path}")
    return text


def render_prompt_asset(
    relative_name: str,
    variables: Mapping[str, str] | None = None,
    *,
    prompts_dir: Path | None = None,
) -> str:
    """Load a prompt template and substitute strict ``{{name}}`` placeholders.

    Double braces keep literal JSON ``{...}`` blocks untouched. Fails closed with
    ``KeyError`` if any ``{{name}}`` placeholder in the template is missing from *variables*.
    """
    template = load_prompt_asset(relative_name, prompts_dir=prompts_dir)
    mapping = dict(variables or {})

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key not in mapping:
            raise KeyError(f"Missing template variable {key!r} for prompt asset {relative_name!r}")
        return mapping[key]

    return _PLACEHOLDER_RE.sub(_replace, template).strip()


__all__ = [
    "load_prompt_asset",
    "render_prompt_asset",
    "resolve_prompt_path",
]
