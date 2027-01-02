"""Unified fail-closed human-escalation & decision engine (DecisionEngine).

Replaces the fragmented delegation, validity-gate, terminal-escalation, and ad-hoc
Dagu gate flows with one policy table (`config/gateway.yml` -> `decisions`),
one verdict schema (`DecisionVerdict`), two runner profiles (`direct_llm` and
read-only `tool_agent`), and a hard non-overridable Python safety floor for
`risk_level == "high"`.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import logging
import os
import re
import signal
import time
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import urlparse

import httpx
from pydantic import BaseModel, Field

from mypai.defaults import default_lifeos_cwd, default_prompts_dir
from mypai.gateway.config import (
    DECISION_ACTIONS,
    DECISION_CONFIDENCES,
    DecisionAction,
    DecisionConfidence,
    DecisionJudgeConfig,
    DecisionKind,
    DecisionOriginType,
    DecisionPolicyMode,
    DecisionPolicyRule,
    DecisionPresenceState,
    DecisionRiskLevel,
    GatewayConfig,
)
from mypai.http_clients import (
    strip_code_fence,
)
from mypai.ids import generate_uuidv7, short_handle
from mypai.prompts import load_prompt_asset, resolve_prompt_path

if TYPE_CHECKING:
    from mypai.gateway.db import GatewayDatabase
    from mypai.gateway.gateway_llm import GatewayLlmRunner

log = logging.getLogger(__name__)

MAX_PREFERENCES_CHARS = 4_000
MAX_GOALS_CHARS = 3_000
MAX_ARTIFACT_EXCERPT_CHARS = 16_000
MAX_REASON_CHARS = 2_000
MAX_JUDGE_OUTPUT_TOKENS = 32_768

_VERDICT_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"decision", "confidence", "reason", "cited_rule", "answer", "inputs", "checks"}
)
_FENCED_BLOCK_RE = re.compile(r"```(?:json)?\s*\n(.*?)\n```", re.DOTALL | re.IGNORECASE)

REVIEW_JUDGE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "decision": {
            "type": "string",
            "enum": [
                "approve",
                "revise",
                "deny",
                "escalate_human",
                "escalate_high_risk",
            ],
        },
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reason": {"type": "string", "minLength": 1},
        "cited_rule": {"type": ["string", "null"]},
        "answer": {"type": ["string", "null"]},
        "inputs": {"type": ["object", "null"]},
        "checks": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["decision", "confidence", "reason"],
}

# Default structured schema for review-judge drops additionalProperties: False so Strata
# never fails constrained decoding on benign extra keys (e.g. checks_note).
DECISION_VERDICT_JSON_SCHEMA: dict[str, Any] = REVIEW_JUDGE_JSON_SCHEMA

# Strict closed schema enforced for policy-judge tool_agent runs and strict validation.
POLICY_JUDGE_JSON_SCHEMA: dict[str, Any] = {
    **REVIEW_JUDGE_JSON_SCHEMA,
    "additionalProperties": False,
}

# Strict closed schema for Work Board Verify Still Applicable verifier (Seam 3).
APPLICABILITY_STATUSES: frozenset[str] = frozenset({"valid", "partially_valid", "obsolete"})
_APPLICABILITY_ALLOWED_KEYS: frozenset[str] = frozenset(
    {"status", "confidence", "still_valid_summary", "evidence_refs"}
)
APPLICABILITY_VERDICT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "status": {
            "type": "string",
            "enum": ["valid", "partially_valid", "obsolete"],
        },
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "still_valid_summary": {"type": "string"},
        "evidence_refs": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["status", "confidence", "still_valid_summary", "evidence_refs"],
    "additionalProperties": False,
}

_LOCAL_STRATA_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
_READ_ONLY_VERIFIER_TOOLS: tuple[str, ...] = ("read", "grep", "glob")
_FORBIDDEN_VERIFIER_TOOLS: frozenset[str] = frozenset(
    {"bash", "write", "edit", "delete", "exec", "shell", "rm"}
)


def is_local_strata_route(router_base_url: str, model: str) -> bool:
    """Return True when routing to local Strata/local-router eligible for llguidance JSON schemas."""
    parsed = urlparse((router_base_url or "").strip())
    host = (parsed.hostname or "").lower()
    if host not in _LOCAL_STRATA_HOSTS:
        return False
    clean_model = (model or "").strip().lower()
    if not clean_model:
        return True
    cloud_prefixes = ("gemini", "claude", "gpt-", "o1", "o3", "o4", "anthropic/", "openai/")
    return not clean_model.startswith(cloud_prefixes)


def build_llguidance_response_format(
    name: str,
    schema: dict[str, Any],
    *,
    strict: bool = True,
) -> dict[str, Any]:
    """Build OpenAI/Strata llguidance-compatible ``response_format`` JSON schema payload."""
    return {
        "type": "json_schema",
        "json_schema": {
            "name": name,
            "strict": bool(strict),
            "schema": schema,
        },
    }


def _assert_read_only_tool_agent_command(cmd: list[str]) -> None:
    """Fail-closed guard ensuring tool_agent applicability checks allow ONLY read/grep/glob
    and disable MCP/extensions/custom tools via ``--no-tools``.
    """
    has_tools = False
    has_no_tools = False
    for idx, arg in enumerate(cmd):
        lower = arg.strip().lower()
        if lower == "--no-tools":
            has_no_tools = True
        elif lower == "--tools" and idx + 1 < len(cmd):
            tools = {t.strip().lower() for t in cmd[idx + 1].split(",") if t.strip()}
            if not tools:
                raise ValueError("Applicability verifier requires non-empty --tools allowlist")
            has_tools = True
            disallowed = sorted(tools - set(_READ_ONLY_VERIFIER_TOOLS))
            if disallowed:
                raise ValueError(
                    f"Applicability verifier forbids non-read-only tools: {disallowed!r}"
                )
        elif lower.startswith("--tools="):
            tools = {t.strip().lower() for t in lower.split("=", 1)[1].split(",") if t.strip()}
            if not tools:
                raise ValueError("Applicability verifier requires non-empty --tools allowlist")
            has_tools = True
            disallowed = sorted(tools - set(_READ_ONLY_VERIFIER_TOOLS))
            if disallowed:
                raise ValueError(
                    f"Applicability verifier forbids non-read-only tools: {disallowed!r}"
                )
        elif lower in ("--dangerously-skip-permissions", "--allow-write"):
            raise ValueError(f"Applicability verifier forbids flag: {arg!r}")
        elif lower in _FORBIDDEN_VERIFIER_TOOLS:
            raise ValueError(f"Applicability verifier forbids tool argument: {arg!r}")
    if not has_tools:
        raise ValueError("Applicability verifier requires explicit read-only --tools allowlist")
    if not has_no_tools:
        raise ValueError(
            "Applicability verifier requires --no-tools to disable MCP/extensions/custom tools"
        )


ToolAgentRunner = Callable[[list[str], float], Awaitable[str]]


DecisionPresenceValue = DecisionPresenceState | Literal["unknown"]


class DecisionRequest(BaseModel):
    """Normalized escalation or review gate request evaluated by ``DecisionEngine``."""

    kind: DecisionKind
    source: str
    origin_type: DecisionOriginType
    risk_level: DecisionRiskLevel = "normal"
    presence_state: DecisionPresenceValue | None = "unknown"
    presence_stale: bool = False
    title: str = ""
    summary: str = ""
    dag_name: str | None = None
    step_name: str | None = None
    options: list[str] = Field(default_factory=list)
    form_schema: dict[str, Any] | None = None
    context_artifacts: dict[str, Any] = Field(default_factory=dict)
    deterministic_checks: dict[str, Any] = Field(default_factory=dict)
    target_entity_id: str | None = None


class DecisionVerdict(BaseModel):
    """Strict structured verdict returned by a ``DecisionEngine`` judge runner."""

    decision: DecisionAction
    confidence: DecisionConfidence = "low"
    reason: str
    cited_rule: str | None = None
    answer: str | None = None
    inputs: dict[str, Any] | None = None
    checks: list[str] = Field(default_factory=list)
    model: str = ""
    duration_ms: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        """Serialized verdict safe for HTTP responses and metadata."""
        return self.model_dump(mode="json")


class DecisionEvaluation(BaseModel):
    """Full outcome of evaluating a ``DecisionRequest`` against gateway policy."""

    policy_mode: DecisionPolicyMode
    judge_name: str | None = None
    verdict: DecisionVerdict | None = None
    auto_resolved: bool = False
    audit_id: str | None = None


class ApplicabilityVerdictResult(BaseModel):
    """Strict parsed verdict emitted by the Work Board applicability verifier."""

    status: Literal["valid", "partially_valid", "obsolete"]
    confidence: DecisionConfidence = "low"
    still_valid_summary: str = ""
    evidence_refs: list[str] = Field(default_factory=list)
    reasoning: str = ""
    model: str = ""
    duration_ms: int = 0

    def to_public_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")


def _fail_closed_applicability_verdict(
    reason: str,
    *,
    model: str = "",
    duration_ms: int = 0,
) -> ApplicabilityVerdictResult:
    return ApplicabilityVerdictResult(
        status="valid",
        confidence="low",
        still_valid_summary="",
        evidence_refs=[],
        reasoning=reason[:MAX_REASON_CHARS],
        model=model,
        duration_ms=max(0, int(duration_ms)),
    )


def parse_applicability_verdict(
    raw: str,
    *,
    strict_schema: bool = False,
    model: str = "",
    duration_ms: int = 0,
) -> ApplicabilityVerdictResult:
    """Parse strict applicability JSON verdict; fails closed to low-confidence on any defect."""
    cleaned = _extract_verdict_json_candidate(raw)
    if not cleaned:
        return _fail_closed_applicability_verdict(
            "Applicability verifier returned empty output (fail-closed).",
            model=model,
            duration_ms=duration_ms,
        )
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return _fail_closed_applicability_verdict(
            f"Applicability verifier returned non-JSON output ({exc.msg}; fail-closed).",
            model=model,
            duration_ms=duration_ms,
        )
    if not isinstance(parsed, dict):
        return _fail_closed_applicability_verdict(
            f"Applicability verifier returned non-object JSON ({type(parsed).__name__}).",
            model=model,
            duration_ms=duration_ms,
        )
    if strict_schema:
        extra_keys = sorted(set(parsed.keys()) - _APPLICABILITY_ALLOWED_KEYS)
        if extra_keys:
            return _fail_closed_applicability_verdict(
                f"Applicability verdict contained unexpected key(s): {extra_keys!r}.",
                model=model,
                duration_ms=duration_ms,
            )

    raw_status = parsed.get("status")
    status_str = raw_status.strip().lower() if isinstance(raw_status, str) else ""
    if status_str not in APPLICABILITY_STATUSES:
        return _fail_closed_applicability_verdict(
            f"Applicability verdict missing valid status ({raw_status!r}).",
            model=model,
            duration_ms=duration_ms,
        )

    raw_conf = parsed.get("confidence")
    conf_str = raw_conf.strip().lower() if isinstance(raw_conf, str) else ""
    if conf_str not in DECISION_CONFIDENCES:
        return _fail_closed_applicability_verdict(
            f"Applicability verdict missing valid confidence ({raw_conf!r}).",
            model=model,
            duration_ms=duration_ms,
        )

    raw_summary = parsed.get("still_valid_summary")
    if raw_summary is None:
        summary_str = ""
    elif isinstance(raw_summary, str):
        summary_str = raw_summary.strip()[:8000]
    else:
        return _fail_closed_applicability_verdict(
            "Applicability verdict 'still_valid_summary' must be a string.",
            model=model,
            duration_ms=duration_ms,
        )

    raw_refs = parsed.get("evidence_refs")
    if not isinstance(raw_refs, list):
        return _fail_closed_applicability_verdict(
            "Applicability verdict 'evidence_refs' must be a list of strings.",
            model=model,
            duration_ms=duration_ms,
        )
    refs: list[str] = []
    for item in raw_refs[:30]:
        if strict_schema and not isinstance(item, str):
            return _fail_closed_applicability_verdict(
                "Applicability verdict 'evidence_refs' items must be strings.",
                model=model,
                duration_ms=duration_ms,
            )
        text = str(item).strip()
        if text:
            refs.append(text[:300])

    # Fail closed if claiming high-confidence obsolete without any concrete evidence_refs.
    if status_str == "obsolete" and conf_str == "high" and not refs:
        return ApplicabilityVerdictResult(
            status="obsolete",
            confidence="low",
            still_valid_summary="",
            evidence_refs=[],
            reasoning="Verifier marked obsolete with high confidence but omitted evidence_refs (downgraded to low).",
            model=model,
            duration_ms=max(0, int(duration_ms)),
        )

    return ApplicabilityVerdictResult(
        status=cast(Literal["valid", "partially_valid", "obsolete"], status_str),
        confidence=cast(DecisionConfidence, conf_str),
        still_valid_summary=summary_str,
        evidence_refs=refs,
        reasoning=summary_str or f"Verified as {status_str} ({conf_str} confidence).",
        model=model,
        duration_ms=max(0, int(duration_ms)),
    )


def derive_presence_state(presence: Any | None) -> DecisionPresenceValue:
    """Map ``PrincipalPresenceState`` or snapshot dict to ``'active' | 'afk' | 'dnd' | 'mobile' | 'unknown'``.

    Fails closed to ``'unknown'`` whenever presence is missing, marked stale, or when the
    desktop bridge is disconnected with no explicit DND/mobile mode — ensuring ``when_presence``
    policy rules never match stale or unknown presence.
    """
    if presence is None:
        return "unknown"
    try:
        if isinstance(presence, dict):
            if presence.get("stale") is True:
                return "unknown"
            if (
                presence.get("manual_dnd")
                or presence.get("burst_dnd")
                or presence.get("desktop_dnd")
                or presence.get("in_silent_hours")
                or presence.get("routing_mode") == "dnd"
            ):
                return "dnd"
            if presence.get("routing_mode") == "mobile":
                return "mobile"
            if presence.get("desktop_bridge_connected") is False:
                return "unknown"
            if "desktop_available" in presence:
                return "active" if bool(presence["desktop_available"]) else "afk"
            if "desktop_active" in presence:
                return (
                    "active"
                    if (
                        bool(presence.get("desktop_active"))
                        and not bool(presence.get("desktop_locked", False))
                    )
                    else "afk"
                )
            return "unknown"

        if bool(getattr(presence, "stale", False)):
            return "unknown"
        is_dnd = bool(
            getattr(presence, "manual_dnd", False)
            or getattr(presence, "burst_dnd", False)
            or getattr(presence, "desktop_dnd", False)
            or getattr(presence, "routing_mode", None) == "dnd"
            or (
                callable(getattr(presence, "is_in_silent_hours", None))
                and presence.is_in_silent_hours()
            )
        )
        if is_dnd:
            return "dnd"
        if getattr(presence, "routing_mode", None) == "mobile":
            return "mobile"
        if not bool(getattr(presence, "desktop_bridge_connected", False)):
            return "unknown"
        desktop_avail_fn = getattr(presence, "is_desktop_available", None)
        if callable(desktop_avail_fn):
            return "active" if desktop_avail_fn() else "afk"
        if getattr(presence, "desktop_active", False) and not getattr(
            presence, "desktop_locked", False
        ):
            return "active"
        return "afk"
    except Exception:
        return "unknown"


def _fail_closed_verdict(
    reason: str,
    *,
    model: str = "",
    duration_ms: int = 0,
    checks: list[str] | None = None,
) -> DecisionVerdict:
    return DecisionVerdict(
        decision="escalate_human",
        confidence="low",
        reason=reason[:MAX_REASON_CHARS],
        checks=list(checks or ["fail_closed"]),
        model=model,
        duration_ms=max(0, int(duration_ms)),
    )


def _extract_verdict_json_candidate(raw: str) -> str:
    """Extract a single unambiguous JSON verdict string, tolerating one fenced block or wrapper prose."""
    cleaned = strip_code_fence(raw)
    if not cleaned:
        return ""
    if cleaned.startswith("{") or cleaned.startswith("["):
        return cleaned

    fenced_blocks = [
        blk.strip() for blk in _FENCED_BLOCK_RE.findall(raw) if blk.strip().startswith("{")
    ]
    if len(fenced_blocks) == 1:
        return fenced_blocks[0]
    if len(fenced_blocks) > 1:
        return cleaned

    # Fallback: scan for a single unambiguous top-level JSON object embedded in prose.
    decoder = json.JSONDecoder()
    found: list[str] = []
    idx = 0
    n = len(cleaned)
    while idx < n:
        brace = cleaned.find("{", idx)
        if brace < 0:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
        except json.JSONDecodeError:
            idx = brace + 1
            continue
        if isinstance(obj, dict):
            found.append(cleaned[brace:end])
            if len(found) > 1:
                return cleaned
        idx = max(end, brace + 1)
    if len(found) == 1:
        return found[0]
    return cleaned


def _extract_finish_reason(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        reason = choices[0].get("finish_reason")
        if isinstance(reason, str):
            return reason.strip().lower()
    return ""


def _is_schema_relax_retryable_http_error(exc: httpx.HTTPStatusError) -> bool:
    status = exc.response.status_code
    body_low = (exc.response.text or "").lower()
    if status == 502:
        return True
    if "structured_output_failed" in body_low:
        return True
    if status in (400, 422) and any(
        tok in body_low
        for tok in ("structured_output", "json_schema", "grammar", "additionalproperties")
    ):
        return True
    return False


def parse_decision_verdict(
    raw: str,
    *,
    is_ask: bool = False,
    require_cited_rule_for_ask: bool = True,
    strict_schema: bool = False,
    model: str = "",
    duration_ms: int = 0,
) -> DecisionVerdict:
    """Parse strict JSON verdict from a judge; fails closed to ``escalate_human`` on any defect."""
    cleaned = _extract_verdict_json_candidate(raw)
    if not cleaned:
        return _fail_closed_verdict(
            "Judge returned empty output (fail-closed escalation).",
            model=model,
            duration_ms=duration_ms,
        )
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        return _fail_closed_verdict(
            f"Judge returned non-JSON output ({exc.msg}; fail-closed escalation).",
            model=model,
            duration_ms=duration_ms,
        )

    if not isinstance(parsed, dict):
        return _fail_closed_verdict(
            f"Judge returned non-object JSON ({type(parsed).__name__}; fail-closed escalation).",
            model=model,
            duration_ms=duration_ms,
        )

    if strict_schema:
        extra_keys = sorted(set(parsed.keys()) - _VERDICT_ALLOWED_KEYS)
        if extra_keys:
            return _fail_closed_verdict(
                f"Judge verdict contained unexpected key(s) {extra_keys!r} (fail-closed escalation).",
                model=model,
                duration_ms=duration_ms,
                checks=["fail_closed", "strict_schema_extra_keys"],
            )

    raw_decision = parsed.get("decision")
    decision_str = str(raw_decision).strip().lower() if isinstance(raw_decision, str) else ""
    raw_conf = parsed.get("confidence")
    conf_str = str(raw_conf).strip().lower() if isinstance(raw_conf, str) else ""
    raw_reason = parsed.get("reason")
    reason_str = raw_reason.strip() if isinstance(raw_reason, str) else ""

    if decision_str not in DECISION_ACTIONS or not reason_str:
        return _fail_closed_verdict(
            "Judge verdict missing valid decision or non-empty reason (fail-closed escalation).",
            model=model,
            duration_ms=duration_ms,
        )

    if conf_str not in DECISION_CONFIDENCES:
        return _fail_closed_verdict(
            f"Judge verdict missing valid confidence ({raw_conf!r}; fail-closed escalation).",
            model=model,
            duration_ms=duration_ms,
        )

    cited_raw = parsed.get("cited_rule")
    if cited_raw is not None and not isinstance(cited_raw, str):
        if strict_schema:
            return _fail_closed_verdict(
                "Judge verdict 'cited_rule' must be a string or null (fail-closed escalation).",
                model=model,
                duration_ms=duration_ms,
                checks=["fail_closed", "strict_schema_type_error"],
            )
    cited_rule = (
        str(cited_raw).strip()[:400] if isinstance(cited_raw, str) and cited_raw.strip() else None
    )

    ans_raw = parsed.get("answer")
    if ans_raw is not None and not isinstance(ans_raw, str):
        if strict_schema:
            return _fail_closed_verdict(
                "Judge verdict 'answer' must be a string or null (fail-closed escalation).",
                model=model,
                duration_ms=duration_ms,
                checks=["fail_closed", "strict_schema_type_error"],
            )
    answer = str(ans_raw).strip()[:2000] if isinstance(ans_raw, str) and ans_raw.strip() else None

    inputs_raw = parsed.get("inputs")
    inputs: dict[str, Any] | None = None
    if isinstance(inputs_raw, dict):
        inputs = dict(inputs_raw)
    elif inputs_raw is not None:
        return _fail_closed_verdict(
            "Judge verdict 'inputs' must be an object or null (fail-closed escalation).",
            model=model,
            duration_ms=duration_ms,
        )

    checks_raw = parsed.get("checks")
    checks: list[str] = []
    if isinstance(checks_raw, list):
        for item in checks_raw[:20]:
            if strict_schema and not isinstance(item, str):
                return _fail_closed_verdict(
                    "Judge verdict 'checks' items must be strings (fail-closed escalation).",
                    model=model,
                    duration_ms=duration_ms,
                    checks=["fail_closed", "strict_schema_type_error"],
                )
            text = str(item).strip()
            if text:
                checks.append(text[:200])
    elif checks_raw is not None:
        return _fail_closed_verdict(
            "Judge verdict 'checks' must be a list of strings (fail-closed escalation).",
            model=model,
            duration_ms=duration_ms,
        )

    decision = cast(DecisionAction, decision_str)
    confidence = cast(DecisionConfidence, conf_str)

    if is_ask and decision == "approve" and require_cited_rule_for_ask:
        if not cited_rule or not answer:
            return DecisionVerdict(
                decision="escalate_human",
                confidence="low",
                reason=(
                    "Judge approved ask without an explicit cited_rule and concrete answer "
                    "(fail-closed escalation)."
                ),
                cited_rule=cited_rule,
                answer=answer,
                inputs=inputs,
                checks=[*checks, "missing_cited_rule_or_answer"],
                model=model,
                duration_ms=max(0, int(duration_ms)),
            )

    return DecisionVerdict(
        decision=decision,
        confidence=confidence,
        reason=reason_str[:MAX_REASON_CHARS],
        cited_rule=cited_rule,
        answer=answer,
        inputs=inputs,
        checks=checks,
        model=model,
        duration_ms=max(0, int(duration_ms)),
    )


def _read_bounded_text(root: Path, rel_parts: tuple[str, ...], max_chars: int) -> str:
    """Read a text file under *root* rejecting symlinks on *root*, every parent dir, and leaf."""
    try:
        if root.is_symlink() or not root.is_dir():
            return ""
        resolved_root = root.resolve()
        cursor = root
        for part in rel_parts:
            if part in ("", ".", ".."):
                return ""
            cursor = cursor / part
            if cursor.is_symlink():
                return ""
        if not cursor.is_file():
            return ""
        resolved = cursor.resolve()
        if not resolved.is_relative_to(resolved_root):
            return ""
        return resolved.read_text(encoding="utf-8", errors="replace").strip()[:max_chars]
    except OSError:
        return ""


def _read_lifeos_context(lifeos_cwd: Path) -> tuple[str, str]:
    """Best-effort symlink-safe read of local LifeOS PREFERENCES.md and active GOALS.md."""
    prefs = _read_bounded_text(
        lifeos_cwd,
        ("USER", "CONFIG", "PREFERENCES.md"),
        MAX_PREFERENCES_CHARS,
    )
    goals = ""
    for rel_parts in (
        ("USER", "GOALS.md"),
        ("USER", "TELOS", "GOALS.md"),
        ("USER", "CONFIG", "GOALS.md"),
    ):
        goals = _read_bounded_text(lifeos_cwd, rel_parts, MAX_GOALS_CHARS)
        if goals:
            break
    return prefs, goals


def _extract_relative_prompt_name(prompt_file: Path) -> str | None:
    """If *prompt_file* ends in ``.../prompts/<rel>``, return ``<rel>``."""
    parts = prompt_file.parts
    for idx in range(len(parts) - 1, -1, -1):
        if parts[idx] == "prompts" and idx + 1 < len(parts):
            return "/".join(parts[idx + 1 :])
    return None


def _resolve_judge_prompt_path(
    prompt_file: Path,
    *,
    prompts_dir: Path | None = None,
) -> Path:
    """Resolve judge prompt path preferring canonical ``MYPAI_PROMPTS_DIR`` when overridden."""
    rel = _extract_relative_prompt_name(prompt_file)
    if prompts_dir is not None and rel is not None:
        return resolve_prompt_path(rel, prompts_dir=prompts_dir)
    if (os.environ.get("MYPAI_PROMPTS_DIR") or "").strip() and rel is not None:
        return resolve_prompt_path(rel)
    if prompt_file.is_file():
        return prompt_file
    if rel is not None:
        candidate = resolve_prompt_path(rel, prompts_dir=prompts_dir or default_prompts_dir())
        if candidate.is_file():
            return candidate
    return prompt_file


def _load_judge_prompt(
    prompt_file: Path,
    *,
    prompts_dir: Path | None = None,
) -> str:
    """Load judge system prompt fail-closed via ``mypai.prompts`` or explicit path."""
    rel = _extract_relative_prompt_name(prompt_file)
    if prompts_dir is not None and rel is not None:
        return load_prompt_asset(rel, prompts_dir=prompts_dir)
    if (os.environ.get("MYPAI_PROMPTS_DIR") or "").strip() and rel is not None:
        return load_prompt_asset(rel)
    if prompt_file.is_file():
        text = prompt_file.read_text(encoding="utf-8").strip()
        if not text:
            raise ValueError(f"Judge prompt file is empty: {prompt_file}")
        return text
    if rel is not None:
        return load_prompt_asset(rel, prompts_dir=prompts_dir)
    raise FileNotFoundError(f"Judge prompt file not found: {prompt_file}")


def _matches_pattern(value: str | None, pattern: str | None) -> bool:
    if pattern is None or pattern == "*":
        return True
    if value is None:
        return False
    return fnmatch.fnmatchcase(value, pattern)


def _passes_plan_review_invariant(
    *,
    req: DecisionRequest,
    policy_mode: DecisionPolicyMode,
    verdict: DecisionVerdict,
) -> bool:
    """Enforce structural plan completeness + low-risk invariant for ``plan_review`` auto-approval."""
    if "criteria_complete" in req.deterministic_checks and not bool(
        req.deterministic_checks.get("criteria_complete")
    ):
        return False
    return (
        policy_mode == "delegate"
        and req.risk_level == "low"
        and verdict.decision == "approve"
        and verdict.confidence == "high"
    )


def _passes_ship_review_invariant(
    *,
    req: DecisionRequest,
    policy_mode: DecisionPolicyMode,
    verdict: DecisionVerdict,
) -> bool:
    """Enforce the strict 6-condition invariant for ``ship_review`` auto-approval."""
    test_status = str(req.deterministic_checks.get("test_status") or "").strip().lower()
    goal_status = str(req.deterministic_checks.get("goal_status") or "").strip().lower()
    return (
        policy_mode == "delegate"
        and req.risk_level == "low"
        and test_status in ("pass", "none")
        and goal_status == "pass"
        and verdict.decision == "approve"
        and verdict.confidence == "high"
    )


class DecisionEngine:
    """Single configurable, fail-closed policy & judge engine for all human escalations."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        db: GatewayDatabase | None = None,
        http_client: httpx.AsyncClient | None = None,
        tool_runner: ToolAgentRunner | None = None,
        lifeos_cwd: Path | None = None,
        prompts_dir: Path | None = None,
        gateway_llm: GatewayLlmRunner | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._http_client = http_client
        self._tool_runner = tool_runner
        self._lifeos_cwd = lifeos_cwd or default_lifeos_cwd()
        self._prompts_dir = prompts_dir
        self._gateway_llm = gateway_llm

    def _get_gateway_llm(self) -> GatewayLlmRunner:
        if self._gateway_llm is not None:
            return self._gateway_llm
        from mypai.gateway.gateway_llm import GatewayLlmRunner

        self._gateway_llm = GatewayLlmRunner(self._cfg, db=self._db)
        return self._gateway_llm

    def match_policy(
        self,
        req: DecisionRequest,
        *,
        presence: Any | None = None,
    ) -> tuple[DecisionPolicyMode, DecisionPolicyRule | None]:
        """Return first-matching ``(effective_mode, rule)`` with hard high-risk safety floor."""
        decisions_cfg = self._cfg.decisions
        if not decisions_cfg.enabled:
            return "human_only", None

        eff_presence: DecisionPresenceValue | None = (
            derive_presence_state(presence) if presence is not None else req.presence_state
        )

        for rule in decisions_cfg.policies:
            if rule.kind != "*" and rule.kind != req.kind:
                continue
            if rule.origin_type is not None and rule.origin_type != "*":
                if rule.origin_type != req.origin_type:
                    continue
            if not _matches_pattern(req.source, rule.source):
                continue
            if not _matches_pattern(req.dag_name, rule.dag_name):
                continue
            if not _matches_pattern(req.step_name, rule.step_name):
                continue
            if req.risk_level not in rule.risk_levels:
                continue
            if rule.when_presence is not None:
                # Fail closed: unknown, missing, or stale presence NEVER matches when_presence.
                if (
                    req.presence_stale
                    or eff_presence is None
                    or eff_presence == "unknown"
                    or eff_presence not in rule.when_presence
                ):
                    continue

            mode: DecisionPolicyMode = rule.mode
            # Hard non-overridable Python safety floor: high-risk NEVER runs in delegate mode.
            if req.risk_level == "high" and mode == "delegate":
                if rule.judge and rule.judge in decisions_cfg.judges:
                    log.warning(
                        "DecisionEngine safety floor downgraded high-risk delegate rule "
                        "(kind=%s source=%s judge=%s) to advisory",
                        req.kind,
                        req.source,
                        rule.judge,
                    )
                    mode = "advisory"
                else:
                    log.warning(
                        "DecisionEngine safety floor downgraded high-risk delegate rule "
                        "(kind=%s source=%s) to human_only",
                        req.kind,
                        req.source,
                    )
                    mode = "human_only"
            return mode, rule

        return "human_only", None

    def build_user_prompt(self, req: DecisionRequest, *, include_lifeos_context: bool) -> str:
        """Build a bounded, structured review prompt for the judge."""
        sections: list[str] = [
            f"Kind: {req.kind}",
            f"Origin: {req.origin_type}",
            f"Source: {req.source}",
            f"Risk Level: {req.risk_level}",
            f"Presence: {req.presence_state}",
        ]
        if req.dag_name:
            sections.append(f"DAG: {req.dag_name}")
        if req.step_name:
            sections.append(f"Step: {req.step_name}")
        if req.target_entity_id:
            sections.append(f"Target Entity: {req.target_entity_id}")
        if req.title:
            sections.append(f"Title: {req.title[:300]}")
        if req.summary:
            sections.append(f"Summary:\n{req.summary[:4000]}")
        if req.options:
            sections.append("Options:\n" + "\n".join(f"- {opt}" for opt in req.options[:20]))
        if req.form_schema:
            sections.append(
                "Form Schema:\n" + json.dumps(req.form_schema, ensure_ascii=False)[:3000]
            )
        if req.deterministic_checks:
            checks_lines = [f"- {k}: {v}" for k, v in req.deterministic_checks.items()]
            sections.append("Deterministic Checks:\n" + "\n".join(checks_lines))
        if req.context_artifacts:
            artifact_parts: list[str] = []
            budget = MAX_ARTIFACT_EXCERPT_CHARS
            for key, value in req.context_artifacts.items():
                if budget <= 0:
                    break
                text = (
                    value
                    if isinstance(value, str)
                    else json.dumps(value, ensure_ascii=False, default=str)
                )
                clipped = text[:budget]
                budget -= len(clipped)
                artifact_parts.append(f"### {key}\n{clipped}")
            if artifact_parts:
                sections.append("Context Artifacts:\n" + "\n\n".join(artifact_parts))

        if include_lifeos_context:
            prefs_text, goals_text = _read_lifeos_context(self._lifeos_cwd)
            if prefs_text:
                sections.append(f"Local LifeOS Principal Preferences:\n{prefs_text}")
            if goals_text:
                sections.append(f"Local LifeOS Active Goals:\n{goals_text}")

        return "\n\n".join(sections)

    async def _run_direct_llm(
        self,
        judge_name: str,
        judge_cfg: DecisionJudgeConfig,
        req: DecisionRequest,
        *,
        require_cited_rule_for_ask: bool,
    ) -> DecisionVerdict:
        t0 = time.monotonic()
        timeout_s = float(judge_cfg.timeout_seconds)
        model_name = judge_cfg.model or "chat"
        try:
            system_prompt = _load_judge_prompt(
                judge_cfg.prompt_file,
                prompts_dir=self._prompts_dir,
            )
        except Exception as exc:
            ms = int(round((time.monotonic() - t0) * 1000.0))
            log.warning("DecisionEngine judge %s prompt load failed: %s", judge_name, exc)
            return _fail_closed_verdict(
                f"Judge prompt load failed: {exc}",
                model=model_name,
                duration_ms=ms,
            )

        user_prompt = self.build_user_prompt(
            req,
            include_lifeos_context=(
                req.kind in ("workflow_human_gate", "board_triage") or req.origin_type == "board"
            ),
        )
        base_max_tokens = min(int(judge_cfg.max_tokens), MAX_JUDGE_OUTPUT_TOKENS)
        use_llguidance_strict = is_local_strata_route(self._cfg.router_base_url, model_name)
        body: dict[str, Any] = {
            "model": model_name,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": base_max_tokens,
            "response_format": build_llguidance_response_format(
                "DecisionVerdict",
                REVIEW_JUDGE_JSON_SCHEMA,
                strict=use_llguidance_strict,
            ),
        }
        if judge_cfg.reasoning_effort is not None:
            body["reasoning_effort"] = judge_cfg.reasoning_effort

        runner = self._get_gateway_llm()
        step_label = (req.step_name or req.kind or "decision").strip()
        call_actor = f"decision:{judge_name}"
        call_client_id = f"gateway-decision-{judge_name}"
        call_title = f"{judge_name} · {step_label}"

        async def _call_relaxed(
            *,
            trigger_reason: str,
            bump_budget: bool,
        ) -> DecisionVerdict:
            relaxed_body: dict[str, Any] = {
                "model": model_name,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": 0.1,
                "max_tokens": (
                    min(MAX_JUDGE_OUTPUT_TOKENS, max(base_max_tokens * 2, 8192))
                    if bump_budget
                    else base_max_tokens
                ),
            }
            if judge_cfg.reasoning_effort is not None:
                relaxed_body["reasoning_effort"] = (
                    "low"
                    if (bump_budget and judge_cfg.reasoning_effort in ("medium", "high"))
                    else judge_cfg.reasoning_effort
                )
            remaining = max(0.5, timeout_s - (time.monotonic() - t0))
            log.warning(
                "DecisionEngine direct_llm judge %s retrying with relaxed schema (%s; max_tokens=%d)",
                judge_name,
                trigger_reason,
                relaxed_body["max_tokens"],
            )
            retry_res = await runner.chat_completions(
                relaxed_body,
                actor=call_actor,
                client_id=call_client_id,
                title=call_title,
                timeout=remaining,
                http_client=self._http_client,
                metadata={"judge": judge_name, "retry": trigger_reason},
            )
            ms_retry = int(round((time.monotonic() - t0) * 1000.0))
            verdict = parse_decision_verdict(
                retry_res.text,
                is_ask=(req.kind == "ask"),
                require_cited_rule_for_ask=require_cited_rule_for_ask,
                model=retry_res.resolved_model,
                duration_ms=ms_retry,
            )
            retry_tag = (
                "schema_relax_retry"
                if "fail_closed" not in verdict.checks
                else "schema_relax_retry_failed"
            )
            if retry_tag not in verdict.checks:
                verdict = verdict.model_copy(update={"checks": [*verdict.checks, retry_tag]})
            return verdict

        try:
            try:
                res = await runner.chat_completions(
                    body,
                    actor=call_actor,
                    client_id=call_client_id,
                    title=call_title,
                    timeout=timeout_s,
                    http_client=self._http_client,
                    metadata={"judge": judge_name, "kind": req.kind},
                )
            except httpx.HTTPStatusError as exc:
                if _is_schema_relax_retryable_http_error(exc):
                    return await _call_relaxed(
                        trigger_reason=f"http_{exc.response.status_code}",
                        bump_budget=False,
                    )
                raise

            raw_text = res.text
            finish_reason = _extract_finish_reason(res.payload)
            if not raw_text.strip() and finish_reason == "length":
                return await _call_relaxed(
                    trigger_reason="empty_finish_reason_length",
                    bump_budget=True,
                )

            ms = int(round((time.monotonic() - t0) * 1000.0))
            return parse_decision_verdict(
                raw_text,
                is_ask=(req.kind == "ask"),
                require_cited_rule_for_ask=require_cited_rule_for_ask,
                model=res.resolved_model,
                duration_ms=ms,
            )
        except (TimeoutError, httpx.TimeoutException):
            ms = int(round((time.monotonic() - t0) * 1000.0))
            log.warning(
                "DecisionEngine direct_llm judge %s timed out after %.1fs", judge_name, timeout_s
            )
            return _fail_closed_verdict(
                f"Judge {judge_name} timed out after {timeout_s:.1f}s.",
                model=model_name,
                duration_ms=ms,
            )
        except httpx.HTTPStatusError as exc:
            ms = int(round((time.monotonic() - t0) * 1000.0))
            detail = exc.response.text.strip()[:200]
            log.warning(
                "DecisionEngine direct_llm judge %s HTTP %d: %s",
                judge_name,
                exc.response.status_code,
                detail,
            )
            return _fail_closed_verdict(
                f"Router returned HTTP {exc.response.status_code}: {detail}",
                model=model_name,
                duration_ms=ms,
            )
        except Exception as exc:
            ms = int(round((time.monotonic() - t0) * 1000.0))
            log.warning("DecisionEngine direct_llm judge %s failed: %s", judge_name, exc)
            return _fail_closed_verdict(
                f"Judge {judge_name} error ({type(exc).__name__}): {exc}",
                model=model_name,
                duration_ms=ms,
            )

    async def _run_tool_agent_subprocess(
        self,
        cmd: list[str],
        *,
        cwd: Path | None,
        sla: float,
        source: str,
        title: str,
        judge_name: str,
    ) -> str:
        from datetime import datetime, timezone

        from mypai.cli.telemetry import (
            CALL_ID_ENV,
            CALL_SOURCE_ENV,
            CALLER_TYPE_ENV,
            mint_call_id,
        )
        from mypai.gateway.role_auth import sanitize_child_gateway_env

        call_id = mint_call_id()
        child_env = sanitize_child_gateway_env(os.environ, role="limited")
        child_env["MYPAI_ROUTER_CLIENT_ID"] = "mypai"
        child_env[CALL_ID_ENV] = call_id
        child_env[CALLER_TYPE_ENV] = "workflow"
        child_env[CALL_SOURCE_ENV] = source
        child_env["MYPAI_CALLER_SOURCE"] = source
        child_env["MYPAI_SESSION_TITLE"] = title

        cwd_str = str(cwd) if (cwd is not None and cwd.is_dir()) else None
        started_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        t0 = time.monotonic()
        live_calls = self._gateway_llm.live_calls if self._gateway_llm is not None else None
        if live_calls is not None:
            live_calls.upsert(
                call_id=call_id,
                root_session_class="gateway",
                actor=source,
                source=source,
                title=title,
                model=judge_name,
                lane="local",
                runner="omp-call",
                status="running",
                started_at=started_iso,
            )
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd_str,
            env=child_env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )

        def _abort_proc() -> None:
            try:
                os.killpg(proc.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass

        if live_calls is not None:
            live_calls.register_abort(call_id, _abort_proc)
        try:
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=sla)
        except TimeoutError:
            # Signal entire process group so child `omp` process cannot remain orphaned on Strata GPU
            _abort_proc()
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.5)
            except Exception:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                try:
                    await proc.wait()
                except Exception:
                    pass
            dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            if live_calls is not None:
                live_calls.unregister_abort(call_id)
                live_calls.upsert(
                    call_id=call_id,
                    status="error",
                    duration_ms=dur_ms,
                    error_summary=f"{judge_name} timed out after {sla:.1f}s",
                )
            # Ensure timed-out/killed tool_agent never leaves a zombie `running` turn in Postgres
            if self._db is not None and hasattr(self._db, "upsert_turn_telemetry"):
                try:
                    from mypai.gateway.telemetry import (
                        TurnTelemetryService,
                        TurnTelemetryUpsertRequest,
                    )

                    now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                    await TurnTelemetryService(self._db).upsert_turn(
                        TurnTelemetryUpsertRequest(
                            call_id=call_id,
                            root_session_class="gateway",
                            source=source,
                            caller_type="workflow",
                            client_id="mypai",
                            lane="local",
                            runner="omp-call",
                            title=title,
                            status="error",
                            duration_ms=dur_ms,
                            error_summary=f"{judge_name} timed out after {sla:.1f}s",
                            started_at=started_iso,
                            finished_at=now_iso,
                        )
                    )
                except Exception:
                    log.debug("Failed to mark timed-out judge turn %s", call_id, exc_info=True)
            raise
        finally:
            if live_calls is not None:
                live_calls.unregister_abort(call_id)
        dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
        if proc.returncode != 0:
            err_tail = stderr.decode("utf-8", errors="replace").strip()[-300:]
            if live_calls is not None:
                live_calls.upsert(
                    call_id=call_id,
                    status="error",
                    duration_ms=dur_ms,
                    error_summary=f"{judge_name} exited with code {proc.returncode}: {err_tail}",
                )
            raise RuntimeError(f"{judge_name} exited with code {proc.returncode}: {err_tail}")
        out_text = stdout.decode("utf-8", errors="replace")
        if live_calls is not None:
            live_calls.upsert(
                call_id=call_id,
                status="done",
                duration_ms=dur_ms,
                text_preview=out_text[:2000],
            )
        return out_text

    async def _run_tool_agent(
        self,
        judge_name: str,
        judge_cfg: DecisionJudgeConfig,
        req: DecisionRequest,
        *,
        require_cited_rule_for_ask: bool,
    ) -> DecisionVerdict:
        t0 = time.monotonic()
        sla = float(judge_cfg.timeout_seconds)
        try:
            prompt_path = _resolve_judge_prompt_path(
                judge_cfg.prompt_file,
                prompts_dir=self._prompts_dir,
            )
            if not prompt_path.is_file():
                raise FileNotFoundError(f"Judge prompt file not found: {prompt_path}")
        except Exception as exc:
            ms = int(round((time.monotonic() - t0) * 1000.0))
            log.warning("DecisionEngine tool_agent %s prompt missing: %s", judge_name, exc)
            return _fail_closed_verdict(
                f"Judge prompt file missing: {exc}",
                model=judge_name,
                duration_ms=ms,
            )

        user_prompt = (
            f"Review this {req.kind} request and return ONLY the strict JSON DecisionVerdict:\n\n"
            + self.build_user_prompt(req, include_lifeos_context=False)
        )
        cmd: list[str] = list(judge_cfg.command)
        cmd.extend(["--append-prompt-file", str(prompt_path)])
        if judge_cfg.cwd is not None:
            cmd.extend(["--cwd", str(judge_cfg.cwd)])
        cmd.extend(
            [
                "--output-schema",
                json.dumps(POLICY_JUDGE_JSON_SCHEMA, separators=(",", ":")),
            ]
        )
        cmd.extend(judge_cfg.extra_args)
        cmd.extend(["-p", user_prompt])

        try:
            if self._tool_runner is not None:
                raw_text = str(
                    await asyncio.wait_for(self._tool_runner(cmd, sla), timeout=sla + 1.0)
                )
            else:
                step_label = (req.step_name or req.kind or "decision").strip()
                raw_text = await self._run_tool_agent_subprocess(
                    cmd,
                    cwd=judge_cfg.cwd,
                    sla=sla,
                    source=f"decision:{judge_name}",
                    title=f"{judge_name} · {step_label}",
                    judge_name=judge_name,
                )
        except TimeoutError:
            ms = int(round((time.monotonic() - t0) * 1000.0))
            log.warning("DecisionEngine tool_agent %s timed out after %.1fs", judge_name, sla)
            return _fail_closed_verdict(
                f"Judge {judge_name} timed out after {sla:.1f}s.",
                model=judge_name,
                duration_ms=ms,
            )
        except Exception as exc:
            ms = int(round((time.monotonic() - t0) * 1000.0))
            log.warning("DecisionEngine tool_agent %s failed: %s", judge_name, exc)
            return _fail_closed_verdict(
                f"Judge {judge_name} failed ({type(exc).__name__}): {exc}",
                model=judge_name,
                duration_ms=ms,
            )

        ms = int(round((time.monotonic() - t0) * 1000.0))
        return parse_decision_verdict(
            raw_text,
            is_ask=(req.kind == "ask"),
            require_cited_rule_for_ask=require_cited_rule_for_ask,
            strict_schema=True,
            model=judge_name,
            duration_ms=ms,
        )

    async def _persist_audit(
        self,
        req: DecisionRequest,
        *,
        policy_mode: DecisionPolicyMode,
        judge_name: str | None,
        verdict: DecisionVerdict | None,
        auto_resolved: bool,
    ) -> str | None:
        if self._db is None or not hasattr(self._db, "insert_decision_audit"):
            return None
        audit_id = f"DA-{generate_uuidv7()}"
        try:
            await self._db.insert_decision_audit(
                audit_id=audit_id,
                kind=req.kind,
                origin_type=req.origin_type,
                source=req.source,
                risk_level=req.risk_level,
                policy_mode=policy_mode,
                judge_name=judge_name,
                decision=verdict.decision if verdict is not None else "escalate_human",
                confidence=verdict.confidence if verdict is not None else None,
                reason=(
                    verdict.reason
                    if verdict is not None
                    else f"Policy mode {policy_mode}; routed directly to human principal."
                ),
                cited_rule=verdict.cited_rule if verdict is not None else None,
                checks=verdict.checks if verdict is not None else [],
                auto_resolved=auto_resolved,
                target_entity_id=req.target_entity_id,
                duration_ms=verdict.duration_ms if verdict is not None else 0,
            )
            return audit_id
        except Exception:
            log.warning("Failed to persist decision_audit row %s", audit_id, exc_info=True)
            return None

    async def evaluate(
        self,
        req: DecisionRequest,
        *,
        presence: Any | None = None,
    ) -> DecisionEvaluation:
        """Evaluate *req* against policy, invoke configured judge if applicable, and audit."""
        policy_mode, rule = self.match_policy(req, presence=presence)

        # Defense-in-depth hard Python safety floor
        if req.risk_level == "high" and policy_mode == "delegate":
            policy_mode = (
                "advisory"
                if (rule is not None and rule.judge and rule.judge in self._cfg.decisions.judges)
                else "human_only"
            )

        if policy_mode == "human_only" or rule is None or not rule.judge:
            audit_id = await self._persist_audit(
                req,
                policy_mode="human_only",
                judge_name=None,
                verdict=None,
                auto_resolved=False,
            )
            return DecisionEvaluation(
                policy_mode="human_only",
                judge_name=None,
                verdict=None,
                auto_resolved=False,
                audit_id=audit_id,
            )

        judge_name = rule.judge
        judge_cfg = self._cfg.decisions.judges.get(judge_name)
        if judge_cfg is None:
            verdict = _fail_closed_verdict(f"Unknown judge profile {judge_name!r} (fail-closed).")
            audit_id = await self._persist_audit(
                req,
                policy_mode=policy_mode,
                judge_name=judge_name,
                verdict=verdict,
                auto_resolved=False,
            )
            return DecisionEvaluation(
                policy_mode=policy_mode,
                judge_name=judge_name,
                verdict=verdict,
                auto_resolved=False,
                audit_id=audit_id,
            )

        if judge_cfg.runner == "direct_llm":
            verdict = await self._run_direct_llm(
                judge_name,
                judge_cfg,
                req,
                require_cited_rule_for_ask=rule.require_cited_rule_for_ask,
            )
        else:
            verdict = await self._run_tool_agent(
                judge_name,
                judge_cfg,
                req,
                require_cited_rule_for_ask=rule.require_cited_rule_for_ask,
            )

        auto_resolved = False
        if policy_mode == "delegate" and req.risk_level != "high":
            if verdict.decision in ("approve", "revise", "deny"):
                if rule.require_high_confidence and verdict.confidence != "high":
                    verdict = verdict.model_copy(
                        update={
                            "decision": "escalate_human",
                            "reason": (
                                f"Confidence {verdict.confidence!r} below required 'high' "
                                f"(fail-closed escalation; original: {verdict.reason})"
                            )[:MAX_REASON_CHARS],
                            "checks": [*verdict.checks, "confidence_below_high"],
                        }
                    )
                elif (
                    req.kind == "ask"
                    and verdict.decision == "approve"
                    and rule.require_cited_rule_for_ask
                    and (not verdict.cited_rule or not verdict.answer)
                ):
                    verdict = verdict.model_copy(
                        update={
                            "decision": "escalate_human",
                            "confidence": "low",
                            "reason": (
                                "Ask approval missing cited_rule or concrete answer "
                                "(fail-closed escalation)."
                            ),
                            "checks": [*verdict.checks, "missing_cited_rule_or_answer"],
                        }
                    )
                elif (
                    req.kind in ("workflow_human_gate", "approval")
                    and req.step_name == "plan_review"
                    and verdict.decision == "approve"
                    and not _passes_plan_review_invariant(
                        req=req,
                        policy_mode=policy_mode,
                        verdict=verdict,
                    )
                ):
                    verdict = verdict.model_copy(
                        update={
                            "decision": "escalate_human",
                            "reason": (
                                "plan_review failed structural completeness invariant "
                                f"(risk={req.risk_level}, checks={req.deterministic_checks}; "
                                f"original: {verdict.reason})"
                            )[:MAX_REASON_CHARS],
                            "checks": [*verdict.checks, "plan_review_invariant_failed"],
                        }
                    )
                elif (
                    req.kind in ("workflow_human_gate", "approval")
                    and req.step_name == "ship_review"
                    and verdict.decision == "approve"
                    and not _passes_ship_review_invariant(
                        req=req,
                        policy_mode=policy_mode,
                        verdict=verdict,
                    )
                ):
                    verdict = verdict.model_copy(
                        update={
                            "decision": "escalate_human",
                            "reason": (
                                "ship_review failed 6-condition auto-approve invariant "
                                f"(risk={req.risk_level}, checks={req.deterministic_checks}; "
                                f"original: {verdict.reason})"
                            )[:MAX_REASON_CHARS],
                            "checks": [*verdict.checks, "ship_review_invariant_failed"],
                        }
                    )
                else:
                    auto_resolved = True

        # Final invariant assertion: high-risk can NEVER auto-resolve
        if req.risk_level == "high":
            auto_resolved = False

        audit_id = await self._persist_audit(
            req,
            policy_mode=policy_mode,
            judge_name=judge_name,
            verdict=verdict,
            auto_resolved=auto_resolved,
        )
        return DecisionEvaluation(
            policy_mode=policy_mode,
            judge_name=judge_name,
            verdict=verdict,
            auto_resolved=auto_resolved,
            audit_id=audit_id,
        )

    async def evaluate_applicability(
        self,
        card: Mapping[str, Any],
        *,
        precheck: Mapping[str, Any],
        repo_path: Path | None = None,
        judge_name: str = "policy-judge",
    ) -> ApplicabilityVerdictResult:
        """Run read-only Work Board applicability verification (policy-judge or local Strata llguidance).

        Hard Python safety floor: ``risk_level == "high"`` is never auto-delegated or auto-archived;
        callers still inspect the returned verdict & confidence and park high-risk findings for the
        Principal.
        """
        t0 = time.monotonic()
        prompt_rel = "board-verify-applicable.md"
        card_id = str(card.get("id") or "")
        risk_raw = str(card.get("risk_level") or "low").strip().lower()
        risk_level: DecisionRiskLevel = "high" if risk_raw == "high" else "low"

        user_prompt = (
            "Verify whether this Work Board card is still applicable against the current repository.\n"
            "Return ONLY the strict JSON verdict matching the schema.\n\n"
            f"Card ID: {card_id}\n"
            f"Status: {card.get('status', '')}\n"
            f"Risk Level: {risk_level}\n"
            f"Repo Path: {str(repo_path) if repo_path else (card.get('repo_path') or 'none')}\n"
            f"Title: {str(card.get('title') or '')[:300]}\n"
            f"Description:\n{str(card.get('description') or '')[:4000]}\n\n"
            f"Deterministic Pre-Check Summary:\n"
            f"{json.dumps(dict(precheck), indent=2, ensure_ascii=False, default=str)[:8000]}"
        )

        judge_cfg = self._cfg.decisions.judges.get(judge_name)
        verdict: ApplicabilityVerdictResult

        if judge_cfg is not None and judge_cfg.runner == "tool_agent":
            sla = float(judge_cfg.timeout_seconds)
            try:
                prompt_path = resolve_prompt_path(prompt_rel, prompts_dir=self._prompts_dir)
                if not prompt_path.is_file():
                    raise FileNotFoundError(f"Applicability prompt file not found: {prompt_path}")
                cmd = list(judge_cfg.command)
                cmd.extend(["--append-prompt-file", str(prompt_path)])
                effective_cwd = (
                    repo_path if (repo_path is not None and repo_path.is_dir()) else judge_cfg.cwd
                )
                if effective_cwd is not None:
                    cmd.extend(["--cwd", str(effective_cwd)])
                cmd.extend(
                    [
                        "--output-schema",
                        json.dumps(APPLICABILITY_VERDICT_JSON_SCHEMA, separators=(",", ":")),
                    ]
                )
                cmd.extend(judge_cfg.extra_args)
                _assert_read_only_tool_agent_command(cmd)
                cmd.extend(["-p", user_prompt])

                if self._tool_runner is not None:
                    raw_text = str(
                        await asyncio.wait_for(self._tool_runner(cmd, sla), timeout=sla + 1.0)
                    )
                else:
                    card_short = short_handle(card_id) if card_id else "board"
                    raw_text = await self._run_tool_agent_subprocess(
                        cmd,
                        cwd=effective_cwd,
                        sla=sla,
                        source="board:verify-applicable",
                        title=f"{card_short} · verify-applicable",
                        judge_name=judge_name,
                    )
                ms = int(round((time.monotonic() - t0) * 1000.0))
                verdict = parse_applicability_verdict(
                    raw_text,
                    strict_schema=True,
                    model=judge_name,
                    duration_ms=ms,
                )
            except TimeoutError:
                ms = int(round((time.monotonic() - t0) * 1000.0))
                verdict = _fail_closed_applicability_verdict(
                    f"Applicability verifier {judge_name} timed out after {sla:.1f}s.",
                    model=judge_name,
                    duration_ms=ms,
                )
            except Exception as exc:
                ms = int(round((time.monotonic() - t0) * 1000.0))
                log.warning("Applicability tool_agent %s failed: %s", judge_name, exc)
                verdict = _fail_closed_applicability_verdict(
                    f"Applicability verifier failed ({type(exc).__name__}): {exc}",
                    model=judge_name,
                    duration_ms=ms,
                )
        else:
            # Direct LLM path via local Strata with llguidance strict JSON schema response_format
            fallback_cfg = judge_cfg or self._cfg.decisions.judges.get("review-judge")
            model_name = (fallback_cfg.model if fallback_cfg is not None else None) or "chat"
            timeout_s = float(fallback_cfg.timeout_seconds) if fallback_cfg is not None else 60.0
            max_tokens = (
                min(int(fallback_cfg.max_tokens), MAX_JUDGE_OUTPUT_TOKENS)
                if fallback_cfg is not None
                else 2048
            )
            try:
                system_prompt = load_prompt_asset(prompt_rel, prompts_dir=self._prompts_dir)
                use_strict = is_local_strata_route(self._cfg.router_base_url, model_name)
                body: dict[str, Any] = {
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    "temperature": 0.1,
                    "max_tokens": max_tokens,
                    "response_format": build_llguidance_response_format(
                        "BoardApplicabilityVerdict",
                        APPLICABILITY_VERDICT_JSON_SCHEMA,
                        strict=use_strict,
                    ),
                }
                runner = self._get_gateway_llm()
                card_short = short_handle(card_id) if card_id else "board"
                try:
                    res = await runner.chat_completions(
                        body,
                        actor="board:verify-applicable",
                        client_id="gateway-decision-board-applicability",
                        title=f"{card_short} · verify-applicable",
                        timeout=timeout_s,
                        http_client=self._http_client,
                        metadata={"card_id": card_id, "step": "verify_applicable"},
                    )
                except httpx.HTTPStatusError as exc:
                    if _is_schema_relax_retryable_http_error(exc):
                        relaxed = {k: v for k, v in body.items() if k != "response_format"}
                        remaining = max(0.5, timeout_s - (time.monotonic() - t0))
                        res = await runner.chat_completions(
                            relaxed,
                            actor="board:verify-applicable",
                            client_id="gateway-decision-board-applicability",
                            title=f"{card_short} · verify-applicable",
                            timeout=remaining,
                            http_client=self._http_client,
                            metadata={
                                "card_id": card_id,
                                "retry": f"http_{exc.response.status_code}",
                            },
                        )
                    else:
                        raise
                ms = int(round((time.monotonic() - t0) * 1000.0))
                verdict = parse_applicability_verdict(
                    res.text,
                    strict_schema=False,
                    model=res.resolved_model,
                    duration_ms=ms,
                )
            except (TimeoutError, httpx.TimeoutException):
                ms = int(round((time.monotonic() - t0) * 1000.0))
                verdict = _fail_closed_applicability_verdict(
                    f"Applicability verifier timed out after {timeout_s:.1f}s.",
                    model=model_name,
                    duration_ms=ms,
                )
            except Exception as exc:
                ms = int(round((time.monotonic() - t0) * 1000.0))
                log.warning("Applicability direct_llm verifier failed: %s", exc)
                verdict = _fail_closed_applicability_verdict(
                    f"Applicability verifier error ({type(exc).__name__}): {exc}",
                    model=model_name,
                    duration_ms=ms,
                )

        # Audit into decision_audit with hard high-risk safety floor preserved
        auto_eligible = (
            risk_level != "high"
            and verdict.confidence == "high"
            and verdict.status in ("obsolete", "partially_valid")
        )
        audit_req = DecisionRequest(
            kind="board_triage",
            source="board:verify-applicable",
            origin_type="board",
            risk_level=risk_level,
            title=str(card.get("title") or card_id),
            summary=verdict.reasoning[:500],
            step_name="verify_applicable",
            target_entity_id=card_id or None,
        )
        audit_action: DecisionAction = (
            "approve"
            if auto_eligible
            else ("escalate_high_risk" if risk_level == "high" else "escalate_human")
        )
        await self._persist_audit(
            audit_req,
            policy_mode="advisory" if risk_level == "high" else "delegate",
            judge_name=judge_name if judge_cfg is not None else "direct_llm",
            verdict=DecisionVerdict(
                decision=audit_action,
                confidence=verdict.confidence,
                reason=verdict.reasoning or f"status={verdict.status}",
                checks=[f"status:{verdict.status}", *verdict.evidence_refs[:5]],
                model=verdict.model,
                duration_ms=verdict.duration_ms,
            ),
            auto_resolved=auto_eligible,
        )
        return verdict

    def to_validity_dict(self, evaluation: DecisionEvaluation) -> dict[str, Any]:
        """Map a ``DecisionEvaluation`` to a ``ValidityGateResult``-compatible dict."""
        v = evaluation.verdict
        if v is None:
            return {
                "verdict": "needs_principal",
                "confidence": "low",
                "reasoning": "Escalated to human principal (human_only policy).",
                "checks": [],
                "model": "",
                "duration_ms": 0,
                "shadow_mode": True,
                "auto_approved": False,
            }

        if v.decision == "approve":
            mapped_verdict = "approve"
        elif v.decision in ("revise", "deny"):
            mapped_verdict = "revise"
        else:
            mapped_verdict = "needs_principal"

        return {
            "verdict": mapped_verdict,
            "confidence": v.confidence,
            "reasoning": v.reason,
            "checks": list(v.checks),
            "model": v.model,
            "duration_ms": int(v.duration_ms),
            "shadow_mode": evaluation.policy_mode != "delegate",
            "auto_approved": bool(evaluation.auto_resolved and v.decision == "approve"),
        }


__all__ = [
    "APPLICABILITY_STATUSES",
    "APPLICABILITY_VERDICT_JSON_SCHEMA",
    "ApplicabilityVerdictResult",
    "DECISION_VERDICT_JSON_SCHEMA",
    "DecisionEngine",
    "DecisionEvaluation",
    "DecisionRequest",
    "DecisionVerdict",
    "MAX_JUDGE_OUTPUT_TOKENS",
    "POLICY_JUDGE_JSON_SCHEMA",
    "REVIEW_JUDGE_JSON_SCHEMA",
    "build_llguidance_response_format",
    "derive_presence_state",
    "is_local_strata_route",
    "parse_applicability_verdict",
    "parse_decision_verdict",
]
