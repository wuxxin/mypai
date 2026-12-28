"""Deterministic write-boundary PII, secret, and private-path redactor for Work Board cards.

Adapted from LifeOS ``WorkRedact.ts`` for MyPAI's Work Board write boundary. Applied to all
non-private / cloud-capable / hybrid cards on create, patch, merge, revision feedback, and
privacy-scope downgrade so credentials, PII, and private LifeOS paths never cross into
cloud-accessible card payloads.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

NON_PRIVATE_SCOPES: frozenset[str] = frozenset({"non_private", "cloud_allowed", "hybrid"})


@dataclass(frozen=True)
class RedactionRule:
    """Single ordered deterministic redaction rule."""

    category: str
    pattern: re.Pattern[str]
    replacement: str
    needs: str | None = None


# Order matters: credentials and private paths run before emails/phones/home-paths so
# secrets or private paths embedded inside wider strings take the more specific marker.
_RULES: tuple[RedactionRule, ...] = (
    RedactionRule(
        category="credential",
        pattern=re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        replacement="[REDACTED:credential]",
        needs="PRIVATE KEY",
    ),
    RedactionRule(
        category="credential",
        pattern=re.compile(
            r"\b(?:"
            r"sk-(?:ant-|proj-)?[A-Za-z0-9_-]{16,}"
            r"|gh[pousr]_[A-Za-z0-9]{20,}"
            r"|github_pat_[A-Za-z0-9_]{20,}"
            r"|xox[baprs]-[A-Za-z0-9-]{10,}"
            r"|AKIA[0-9A-Z]{16}"
            r"|glpat-[A-Za-z0-9_-]{20,}"
            r"|AIza[0-9A-Za-z_-]{30,}"
            r")\b"
        ),
        replacement="[REDACTED:credential]",
    ),
    RedactionRule(
        category="credential",
        pattern=re.compile(
            r"\bBearer\s+(?!\[REDACTED(?::credential)?\])[A-Za-z0-9._~+/=-]{16,}\b",
            re.IGNORECASE,
        ),
        replacement="Bearer [REDACTED:credential]",
        needs="earer",
    ),
    RedactionRule(
        category="credential",
        pattern=re.compile(
            r"(?<![A-Za-z0-9_-])[A-Za-z0-9_-]*?"
            r"(?:api[_-]?key|apikey|(?:private|access|secret|session|signing|auth)[_-]?key"
            r"|(?:auth|access|refresh|gateway|bearer)[_-]?token|secret|password|passwd|passphrase)"
            r"\s*[:=]\s*"
            r"(?!(?P<q>[\"']?)\[REDACTED(?::credential)?\](?P=q)(?=$|\s))"
            r"(?:\"[^\"\r\n]*\"\S*|'[^'\r\n]*'\S*|[\"']?\S{8,}[\"']?)",
            re.IGNORECASE,
        ),
        replacement="[REDACTED:credential]",
    ),
    RedactionRule(
        category="private_path",
        pattern=re.compile(
            r"(?:~|/(?:home|Users)/[A-Za-z0-9._-]+)?/?agent-private(?:/[^\s\"'`),;]*)?",
            re.IGNORECASE,
        ),
        replacement="[REDACTED:private-path]",
        needs="agent-private",
    ),
    RedactionRule(
        category="private_path",
        pattern=re.compile(
            r"\$\{?LIFEOS_(?:CWD|CONFIG_DIR|DIR)\}?[^\s\"'`),;]*",
            re.IGNORECASE,
        ),
        replacement="[REDACTED:private-path]",
        needs="LIFEOS_",
    ),
    RedactionRule(
        category="private_path",
        pattern=re.compile(
            r"(?:^|(?<=[\s\"'`(\[]))(?:LIFEOS/)?(?:USER|MEMORY|PIM|RELAY)/[^\s\"'`),;]*"
        ),
        replacement="[REDACTED:private-path]",
    ),
    RedactionRule(
        category="private_path",
        pattern=re.compile(r"(?:[^\s\"'`),;]*[/\\])?MoodProtocol\.md\b", re.IGNORECASE),
        replacement="[REDACTED:private-path]",
        needs="MoodProtocol.md",
    ),
    RedactionRule(
        category="email",
        pattern=re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
        replacement="[REDACTED:email]",
        needs="@",
    ),
    RedactionRule(
        category="phone",
        pattern=re.compile(
            r"(?:\+\d{1,3}[ .-]?)?(?:\(\d{3}\)[ .-]?|\b\d{3}[ .-])\d{3}[ .-]\d{4}\b"
        ),
        replacement="[REDACTED:phone]",
    ),
    RedactionRule(
        category="phone",
        pattern=re.compile(r"\+\d{10,15}\b"),
        replacement="[REDACTED:phone]",
        needs="+",
    ),
    RedactionRule(
        category="phone",
        pattern=re.compile(r"\+(?=[1-9]\d{0,2}[ -])[1-9](?:[ -]?\d){9,14}\b(?![ -]\d)"),
        replacement="[REDACTED:phone]",
        needs="+",
    ),
    RedactionRule(
        category="gov_id",
        pattern=re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
        replacement="[REDACTED:gov-id]",
        needs="-",
    ),
    RedactionRule(
        category="card",
        pattern=re.compile(r"\b\d{4}[ -]\d{4}[ -]\d{4}[ -]\d{4}\b"),
        replacement="[REDACTED:card]",
    ),
    RedactionRule(
        category="home_path",
        pattern=re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+"),
        replacement="~",
    ),
)

_PRIVATE_REPO_PATH_RE = re.compile(
    r"(?:agent-private|MoodProtocol\.md|\$\{?LIFEOS_(?:CWD|CONFIG_DIR|DIR)\}?|"
    r"(?:^|[/\\])(?:USER|MEMORY|PIM|RELAY)(?:[/\\]|$))",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class TextRedactionResult:
    """Result of running deterministic PII/secret/private-path redaction on one string."""

    text: str
    redacted: bool
    categories: tuple[str, ...]
    count: int


@dataclass(frozen=True)
class CardRedactionResult:
    """Result of running write-boundary redaction over a Work Board card payload."""

    applied: bool
    redacted: bool
    categories: tuple[str, ...]
    count: int
    title: str | None = None
    description: str | None = None
    repo_path: str | None = None
    metadata: dict[str, Any] | None = None


def should_redact_scope(privacy_scope: str | None) -> bool:
    """Return True when *privacy_scope* allows cloud/hybrid visibility."""
    normalized = str(privacy_scope or "").strip().lower()
    return normalized in NON_PRIVATE_SCOPES


def _stage_routes_include_cloud(stage_routes: Any) -> bool:
    if stage_routes is None:
        return False
    if hasattr(stage_routes, "model_dump"):
        stage_routes = stage_routes.model_dump(mode="json")
    elif isinstance(stage_routes, str) and stage_routes.strip():
        try:
            stage_routes = json.loads(stage_routes)
        except json.JSONDecodeError:
            return False
    if not isinstance(stage_routes, dict):
        return False
    for spec in stage_routes.values():
        if isinstance(spec, dict) and str(spec.get("lane") or "").strip().upper() == "CLOUD":
            return True
    return False


def should_redact_card(privacy_scope: str | None, stage_routes: Any = None) -> bool:
    """Return True for any non-private, cloud-allowed, or hybrid-routed Work Board card."""
    return should_redact_scope(privacy_scope) or _stage_routes_include_cloud(stage_routes)


def contains_private_lifeos_path(path_value: str | None) -> bool:
    """Return True when a repo/file path points at private LifeOS storage."""
    if not path_value:
        return False
    return bool(_PRIVATE_REPO_PATH_RE.search(path_value))


def redact_text(text: str) -> TextRedactionResult:
    """Deterministically redact credentials, private LifeOS paths, PII, and home paths.

    Idempotent: redacting an already-redacted string leaves it unchanged.
    """
    if not text:
        return TextRedactionResult(text=text, redacted=False, categories=(), count=0)

    current = text
    categories: list[str] = []
    seen: set[str] = set()
    total_hits = 0

    for rule in _RULES:
        if rule.needs is not None and rule.needs.lower() not in current.lower():
            continue
        updated, hits = rule.pattern.subn(rule.replacement, current)
        if hits > 0 and updated != current:
            current = updated
            total_hits += hits
            if rule.category not in seen:
                seen.add(rule.category)
                categories.append(rule.category)

    return TextRedactionResult(
        text=current,
        redacted=total_hits > 0,
        categories=tuple(categories),
        count=total_hits,
    )


def redact_value(value: Any) -> tuple[Any, set[str], int]:
    """Recursively redact strings inside JSON-like structures (dicts, lists, tuples)."""
    if isinstance(value, str):
        res = redact_text(value)
        return res.text, set(res.categories), res.count
    if isinstance(value, list):
        cats: set[str] = set()
        total = 0
        out_list: list[Any] = []
        for item in value:
            new_item, item_cats, item_hits = redact_value(item)
            out_list.append(new_item)
            cats.update(item_cats)
            total += item_hits
        return out_list, cats, total
    if isinstance(value, tuple):
        cats_t: set[str] = set()
        total_t = 0
        out_tuple: list[Any] = []
        for item in value:
            new_item, item_cats, item_hits = redact_value(item)
            out_tuple.append(new_item)
            cats_t.update(item_cats)
            total_t += item_hits
        return tuple(out_tuple), cats_t, total_t
    if isinstance(value, dict):
        cats_d: set[str] = set()
        total_d = 0
        out_dict: dict[Any, Any] = {}
        for k, v in value.items():
            new_v, v_cats, v_hits = redact_value(v)
            out_dict[k] = new_v
            cats_d.update(v_cats)
            total_d += v_hits
        return out_dict, cats_d, total_d
    return value, set(), 0


def redact_card_fields(
    *,
    privacy_scope: str | None,
    stage_routes: Any = None,
    title: str | None = None,
    description: str | None = None,
    repo_path: str | None = None,
    metadata: dict[str, Any] | None = None,
) -> CardRedactionResult:
    """Apply write-boundary redaction to Work Board card fields on non-private/hybrid scopes.

    ``private_required`` cards without CLOUD stage routes pass through untouched so local
    LifeOS workflows keep full private fidelity. On non-private / hybrid cards, free-text
    ``title``, ``description``, and ``metadata`` are deterministically scrubbed, and any
    private LifeOS ``repo_path`` is stripped to ``None``.
    """
    if not should_redact_card(privacy_scope, stage_routes):
        return CardRedactionResult(
            applied=False,
            redacted=False,
            categories=(),
            count=0,
            title=title,
            description=description,
            repo_path=repo_path,
            metadata=dict(metadata) if metadata is not None else None,
        )

    categories: set[str] = set()
    total_hits = 0

    new_title = title
    if title is not None:
        t_res = redact_text(title)
        new_title = t_res.text[:240]
        categories.update(t_res.categories)
        total_hits += t_res.count

    new_description = description
    if description is not None:
        d_res = redact_text(description)
        new_description = d_res.text
        categories.update(d_res.categories)
        total_hits += d_res.count

    new_repo_path = repo_path
    if repo_path is not None and contains_private_lifeos_path(repo_path):
        new_repo_path = None
        categories.add("private_path")
        total_hits += 1

    new_metadata: dict[str, Any] | None = None
    if metadata is not None:
        redacted_meta, m_cats, m_hits = redact_value(dict(metadata))
        new_metadata = redacted_meta if isinstance(redacted_meta, dict) else {}
        categories.update(m_cats)
        total_hits += m_hits

    return CardRedactionResult(
        applied=True,
        redacted=total_hits > 0,
        categories=tuple(sorted(categories)),
        count=total_hits,
        title=new_title,
        description=new_description,
        repo_path=new_repo_path,
        metadata=new_metadata,
    )
