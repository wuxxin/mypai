"""Single canonical source of truth for private-path & cloud-privacy guards across MyPAI.

Centralizes private LifeOS/PIM path patterns and resolved-path containment checks so
workflow proxies, media clients, Work Board intake, RPC trace redaction, and system
operations never drift on what constitutes private host/LifeOS data.
"""

from __future__ import annotations

import re
from pathlib import Path

from mypai.defaults import default_lifeos_cwd

PRIVATE_PATH_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "references private agent-private path",
        re.compile(r"(?i)agent-private"),
    ),
    (
        "references private LIFEOS_* environment path",
        re.compile(r"\bLIFEOS_(?:CWD|CONFIG_DIR|DIR)\b"),
    ),
    (
        "references private USER/ path",
        re.compile(r"(?:^|[\s\"'$~:/])USER/"),
    ),
    (
        "references private MEMORY/ path",
        re.compile(r"(?:^|[\s\"'$~:/])MEMORY/"),
    ),
    (
        "references private PIM/ path",
        re.compile(r"(?:^|[\s\"'$~:/])PIM/"),
    ),
    (
        "references private RELAY/ path",
        re.compile(r"(?:^|[\s\"'$~:/])RELAY/"),
    ),
    (
        "references private MoodProtocol.md",
        re.compile(r"(?i)MoodProtocol\.md"),
    ),
)

CLOUD_WORKFLOW_PRIVACY_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "targets lifeos=true worker",
        re.compile(r"""(?i)["']?lifeos["']?\s*[:=]\s*["']?(?:true|1|yes)["']?"""),
    ),
    (
        "invokes private omp-call --lifeos runner",
        re.compile(r"(?i)\bomp-call\b[^\n]*--lifeos\b"),
    ),
    (
        "invokes private lifeos runner",
        re.compile(
            r"(?m)(?:(?:^|[;&|:(\"'=\n])\s*(?:[\w./~$-]*/)?lifeos(?:\s|$)|\blifeos\s+(?:--[a-z]|-[a-z]|run\b|rpc\b))"
        ),
    ),
    (
        "invokes private lifeos/pim helper CLI",
        re.compile(
            r"(?i)\b(?:local-pim|mypai\s+(?:pim|lifeos)|lifeos-(?:signal-harvest|state-prune|overlay|diff|rpc))\b"
        ),
    ),
    *PRIVATE_PATH_PATTERNS,
)


def contains_private_path_cue(text: str | None) -> str | None:
    """Return the first matched private-path violation reason, or ``None`` if clean."""
    if not text:
        return None
    for reason, pattern in PRIVATE_PATH_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def is_private_path(path: Path | str) -> bool:
    """Return True if *path* resides inside ``~/agent-private`` or ``$LIFEOS_CWD``."""
    raw = str(path).strip()
    if not raw:
        return False
    p = Path(raw).expanduser()
    if any(part.lower() == "agent-private" for part in p.parts):
        return True
    try:
        resolved = p.resolve()
    except OSError:
        return False
    if any(part.lower() == "agent-private" for part in resolved.parts):
        return True
    private_root = (Path.home() / "agent-private").resolve()
    if resolved == private_root or private_root in resolved.parents:
        return True
    try:
        lifeos_root = default_lifeos_cwd().expanduser().resolve()
        if resolved == lifeos_root or lifeos_root in resolved.parents:
            return True
    except OSError:
        pass
    return False


__all__ = [
    "CLOUD_WORKFLOW_PRIVACY_PATTERNS",
    "PRIVATE_PATH_PATTERNS",
    "contains_private_path_cue",
    "is_private_path",
]
