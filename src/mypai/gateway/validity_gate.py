"""Synchronous Local LifeOS Validity Gate evaluator for Work-Board review.

Runs inside ``mypai-principal-gateway`` immediately after ``verify`` persists
``board_evidence_packs``. Calls ``local-router`` (Strata ``qwen3.8-flash-next``,
``reasoning_effort="medium"``) with bounded timeout and fail-closed semantics:
any timeout, HTTP error, or malformed JSON records ``verdict="needs_principal"``
with ``confidence="low"`` and leaves the card safely in ``review``.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any, cast

import httpx

from mypai.cli.common import normalize_router_base_url
from mypai.cli.llm_call import _extract_choice_text, _strip_code_fence
from mypai.defaults import default_lifeos_cwd
from mypai.gateway.board_schemas import (
    ValidityConfidence,
    ValidityGateResult,
    ValidityVerdict,
)
from mypai.gateway.config import GatewayConfig, ValidityGateConfig

log = logging.getLogger(__name__)

MAX_PATCH_EXCERPT_CHARS = 14_000
MAX_PREFERENCES_CHARS = 4_000
MAX_GOALS_CHARS = 3_000
MAX_DELIVERABLE_EXCERPT_CHARS = 6_000

VALIDITY_GATE_RESPONSE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": ["approve", "needs_principal", "revise"]},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "reasoning": {"type": "string", "minLength": 1},
        "checks": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["verdict", "confidence", "reasoning", "checks"],
    "additionalProperties": False,
}

VALIDITY_GATE_SYSTEM_PROMPT = (
    "You are the Local LifeOS Validity Gate reviewer for MyPAI "
    "(a public-pushable repository with strict kernel-isolated private LifeOS/PIM boundaries). "
    "Inspect the submitted Work-Board change skeptically — even when unit tests, linters, and "
    "goal_status='pass' report green or the card is labeled risk_level='low'. "
    "Check for security bypasses, path-prefix/symlink bugs, indirect PII or private LifeOS leakage "
    "into public/non_private artifacts, stale-state or cache bugs across revision loops, "
    "risk-level scope smuggling, missing acceptance criteria, and alignment with Principal preferences and goals. "
    "Return 'approve' ONLY when zero flaws exist; "
    "return 'revise' when there is a concrete bug, policy violation, or security flaw; "
    "return 'needs_principal' when security/boundary escalation, high-risk impact, or ambiguity requires human review. "
    "Respond ONLY with a single JSON object matching the required schema."
)

_VALID_VERDICTS: frozenset[str] = frozenset({"approve", "needs_principal", "revise"})
_VALID_CONFIDENCES: frozenset[str] = frozenset({"high", "medium", "low"})


def can_auto_approve(
    *,
    config: ValidityGateConfig,
    risk_level: str,
    goal_status: str,
    test_status: str,
    result: ValidityGateResult,
) -> bool:
    """Enforce the strict 6-condition invariant for Validity Gate auto-approval."""
    return (
        bool(config.enabled)
        and bool(config.auto_approve_low_risk)
        and str(risk_level).strip().lower() == "low"
        and str(goal_status).strip().lower() == "pass"
        and str(test_status).strip().lower() in ("pass", "none")
        and result.verdict == "approve"
        and result.confidence == "high"
    )


def _read_bounded_text(path: Path, max_chars: int) -> str:
    try:
        if not path.is_file():
            return ""
        return path.read_text(encoding="utf-8", errors="replace").strip()[:max_chars]
    except OSError:
        return ""


def _read_lifeos_context(lifeos_cwd: Path) -> tuple[str, str]:
    """Best-effort read of local LifeOS USER/CONFIG/PREFERENCES.md and active goals."""
    prefs = _read_bounded_text(
        lifeos_cwd / "USER" / "CONFIG" / "PREFERENCES.md", MAX_PREFERENCES_CHARS
    )
    goals = ""
    for candidate in (
        lifeos_cwd / "USER" / "GOALS.md",
        lifeos_cwd / "USER" / "TELOS" / "GOALS.md",
        lifeos_cwd / "USER" / "CONFIG" / "GOALS.md",
    ):
        goals = _read_bounded_text(candidate, MAX_GOALS_CHARS)
        if goals:
            break
    return prefs, goals


def _extract_criteria(
    evidence_pack: dict[str, Any],
    work_root: Path | None,
) -> list[str]:
    summary_json = evidence_pack.get("summary_json")
    summary = summary_json if isinstance(summary_json, dict) else {}
    goal_obj = summary.get("goal") if isinstance(summary.get("goal"), dict) else summary
    raw_criteria = goal_obj.get("criteria") if isinstance(goal_obj, dict) else None
    lines: list[str] = []
    if isinstance(raw_criteria, list):
        for item in raw_criteria[:15]:
            if isinstance(item, dict):
                verdict = str(item.get("verdict") or "UNVERIFIED").upper()
                crit = str(item.get("criterion") or "").strip()
                ev = str(item.get("evidence") or "").strip()
                if crit:
                    lines.append(f"- [{verdict}] {crit}" + (f" ({ev[:160]})" if ev else ""))
            elif isinstance(item, str) and item.strip():
                lines.append(f"- {item.strip()}")

    if not lines and work_root is not None:
        plan_id = str(evidence_pack.get("plan_id") or "").strip()
        if (
            plan_id
            and "/" not in plan_id
            and "\\" not in plan_id
            and ".." not in plan_id
            and "\x00" not in plan_id
        ):
            plans_dir = (work_root / "plans").resolve()
            raw_plan_file = plans_dir / f"{plan_id}.json"
            plan_file = raw_plan_file.resolve()
            if (
                not raw_plan_file.is_symlink()
                and plan_file.is_relative_to(plans_dir)
                and plan_file.is_file()
            ):
                try:
                    plan_doc = json.loads(plan_file.read_text(encoding="utf-8"))
                    if isinstance(plan_doc, dict):
                        for crit in plan_doc.get("acceptance_criteria") or []:
                            text = str(crit).strip()
                            if text:
                                lines.append(f"- {text}")
                except (OSError, json.JSONDecodeError):
                    pass
    return lines


def _extract_diff_stats(evidence_pack: dict[str, Any]) -> str:
    summary_json = evidence_pack.get("summary_json")
    summary = summary_json if isinstance(summary_json, dict) else {}
    raw_tests = summary.get("tests")
    if not isinstance(raw_tests, dict):
        raw_tests = summary.get("test")
    test_obj: dict[str, Any] = raw_tests if isinstance(raw_tests, dict) else summary
    files_changed = test_obj.get("files_changed", summary.get("files_changed"))
    insertions = test_obj.get("insertions", summary.get("insertions", 0))
    deletions = test_obj.get("deletions", summary.get("deletions", 0))
    if isinstance(files_changed, int):
        return f"{files_changed} file(s) changed (+{int(insertions or 0)}/-{int(deletions or 0)})"
    return "unknown"


def _read_contained_text(base_dir: Path, filename: str, max_chars: int) -> str:
    """Read ``base_dir / filename`` only if neither is a symlink and target stays inside ``base_dir``."""
    try:
        if base_dir.is_symlink():
            return ""
        resolved_base = base_dir.resolve()
        candidate = base_dir / filename
        if candidate.is_symlink():
            return ""
        resolved_candidate = candidate.resolve()
        if not resolved_candidate.is_relative_to(resolved_base):
            return ""
        return _read_bounded_text(resolved_candidate, max_chars)
    except OSError:
        return ""


def _read_patch_or_deliverable(
    evidence_pack: dict[str, Any],
    work_root: Path | None,
) -> tuple[str, str]:
    artifact_dir_raw = str(evidence_pack.get("artifact_dir") or "").strip()
    patch_excerpt = ""
    if artifact_dir_raw and "\x00" not in artifact_dir_raw:
        artifact_dir = Path(artifact_dir_raw)
        if work_root is not None:
            try:
                if not artifact_dir.is_symlink() and artifact_dir.resolve().is_relative_to(
                    work_root.resolve()
                ):
                    patch_excerpt = _read_contained_text(
                        artifact_dir,
                        "changes.patch",
                        MAX_PATCH_EXCERPT_CHARS,
                    )
            except OSError:
                patch_excerpt = ""
        else:
            patch_excerpt = _read_contained_text(
                artifact_dir,
                "changes.patch",
                MAX_PATCH_EXCERPT_CHARS,
            )
    deliverable_excerpt = ""
    if not patch_excerpt and work_root is not None:
        worktree_dir = work_root / "worktree"
        try:
            if not worktree_dir.is_symlink() and worktree_dir.resolve().is_relative_to(
                work_root.resolve()
            ):
                deliverable_excerpt = _read_contained_text(
                    worktree_dir,
                    "result.md",
                    MAX_DELIVERABLE_EXCERPT_CHARS,
                )
        except OSError:
            deliverable_excerpt = ""
    return patch_excerpt, deliverable_excerpt


def _parse_validity_payload(
    raw_text: str,
    *,
    model: str,
    duration_ms: int,
    shadow_mode: bool,
) -> ValidityGateResult:
    candidate = _strip_code_fence(raw_text)
    if not candidate:
        raise ValueError("Validity Gate model returned empty content")
    parsed = json.loads(candidate)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")

    raw_verdict = parsed.get("verdict")
    if not isinstance(raw_verdict, str) or raw_verdict.strip().lower() not in _VALID_VERDICTS:
        raise ValueError(f"Invalid verdict: {raw_verdict!r}")
    verdict = cast(ValidityVerdict, raw_verdict.strip().lower())

    raw_conf = parsed.get("confidence")
    if not isinstance(raw_conf, str) or raw_conf.strip().lower() not in _VALID_CONFIDENCES:
        raise ValueError(f"Invalid confidence: {raw_conf!r}")
    confidence = cast(ValidityConfidence, raw_conf.strip().lower())

    raw_reasoning = parsed.get("reasoning")
    if not isinstance(raw_reasoning, str) or not raw_reasoning.strip():
        raise ValueError("Missing non-empty 'reasoning'")
    reasoning = raw_reasoning.strip()[:2000]

    raw_checks = parsed.get("checks")
    checks: list[str] = []
    if isinstance(raw_checks, list):
        for item in raw_checks[:20]:
            text = str(item).strip()
            if text:
                checks.append(text[:200])
    elif raw_checks is not None:
        raise ValueError("'checks' must be a list of strings")

    return ValidityGateResult(
        verdict=verdict,
        confidence=confidence,
        reasoning=reasoning,
        checks=checks,
        model=model,
        duration_ms=max(0, int(duration_ms)),
        shadow_mode=shadow_mode,
        auto_approved=False,
    )


class ValidityGateEvaluator:
    """Synchronous bounded Local LifeOS Validity Gate evaluator against local-router."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        lifeos_cwd: Path | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._cfg = config
        self._vg_cfg = config.board.validity_gate
        self._lifeos_cwd = lifeos_cwd or default_lifeos_cwd()
        self._http_client = http_client

    def _fail_closed(self, reason: str, *, duration_ms: int) -> ValidityGateResult:
        return ValidityGateResult(
            verdict="needs_principal",
            confidence="low",
            reasoning=f"Validity Gate fail-closed: {reason[:500]}",
            checks=["fail_closed"],
            model=self._vg_cfg.model,
            duration_ms=max(0, int(duration_ms)),
            shadow_mode=not self._vg_cfg.auto_approve_low_risk,
            auto_approved=False,
        )

    def build_user_prompt(
        self,
        *,
        card: dict[str, Any],
        evidence_pack: dict[str, Any],
        work_root: Path | None = None,
    ) -> str:
        criteria_lines = _extract_criteria(evidence_pack, work_root)
        diff_stats = _extract_diff_stats(evidence_pack)
        patch_excerpt, deliverable_excerpt = _read_patch_or_deliverable(evidence_pack, work_root)
        prefs_text, goals_text = _read_lifeos_context(self._lifeos_cwd)

        summary_json = evidence_pack.get("summary_json")
        summary = summary_json if isinstance(summary_json, dict) else {}
        goal_summary = str(
            (summary.get("goal") or {}).get("summary")
            if isinstance(summary.get("goal"), dict)
            else summary.get("summary") or ""
        ).strip()

        sections = [
            f"Card ID: {card.get('id', '')}",
            f"Title: {card.get('title', '')}",
            f"Privacy Scope: {card.get('privacy_scope', 'private_required')}",
            f"Risk Level: {card.get('risk_level', 'low')}",
            f"Revision Count: {int(card.get('revision_count') or 0)}",
            f"Description:\n{str(card.get('description') or '')[:3000]}",
            (
                f"Verification Verdicts:\n"
                f"- goal_status: {evidence_pack.get('goal_status', 'fail')}\n"
                f"- test_status: {evidence_pack.get('test_status', 'none')}\n"
                f"- diff_stats: {diff_stats}\n"
                f"- summary: {goal_summary or '(none)'}"
            ),
            "Acceptance Criteria:\n"
            + ("\n".join(criteria_lines) if criteria_lines else "- (none recorded)"),
        ]

        revisions = card.get("revisions_json")
        if isinstance(revisions, list) and revisions:
            latest_rev = revisions[-1]
            if isinstance(latest_rev, dict):
                sections.append(
                    f"Latest Principal Revision (#{latest_rev.get('revision_no')}, kind={latest_rev.get('kind')}):\n"
                    f"{str(latest_rev.get('feedback') or '')[:1500]}"
                )

        if patch_excerpt:
            sections.append(f"Patch Excerpt (changes.patch):\n```diff\n{patch_excerpt}\n```")
        elif deliverable_excerpt:
            sections.append(
                f"Deliverable Excerpt (result.md):\n```markdown\n{deliverable_excerpt}\n```"
            )

        if prefs_text:
            sections.append(f"Local LifeOS Principal Preferences:\n{prefs_text}")
        if goals_text:
            sections.append(f"Local LifeOS Active Goals:\n{goals_text}")

        return "\n\n".join(sections)

    async def evaluate(
        self,
        *,
        card: dict[str, Any],
        evidence_pack: dict[str, Any],
        work_root: Path | None = None,
    ) -> ValidityGateResult:
        """Evaluate an evidence pack synchronously with bounded timeout and fail-closed fallback."""
        vg_cfg = self._vg_cfg
        shadow_mode = not vg_cfg.auto_approve_low_risk
        timeout_s = float(vg_cfg.timeout_seconds)
        t0 = time.monotonic()

        base_url = normalize_router_base_url(self._cfg.router_base_url)
        url = f"{base_url}/chat/completions"
        user_prompt = self.build_user_prompt(
            card=card,
            evidence_pack=evidence_pack,
            work_root=work_root,
        )

        body: dict[str, Any] = {
            "model": vg_cfg.model,
            "messages": [
                {"role": "system", "content": VALIDITY_GATE_SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
            "temperature": 0.1,
            "max_tokens": int(vg_cfg.max_tokens),
            "reasoning_effort": vg_cfg.reasoning_effort,
            "response_format": {
                "type": "json_schema",
                "json_schema": {
                    "name": "ValidityGateResult",
                    "strict": True,
                    "schema": VALIDITY_GATE_RESPONSE_SCHEMA,
                },
            },
        }
        headers = {
            "Content-Type": "application/json",
            "X-Client-Id": "gateway-validity-gate",
        }

        async def _do_post() -> httpx.Response:
            if self._http_client is not None:
                return await self._http_client.post(
                    url,
                    json=body,
                    headers=headers,
                    timeout=timeout_s,
                )
            async with httpx.AsyncClient(timeout=timeout_s) as client:
                return await client.post(url, json=body, headers=headers)

        try:
            resp = await asyncio.wait_for(_do_post(), timeout=timeout_s)
            resp.raise_for_status()
            payload = resp.json()
            if not isinstance(payload, dict):
                raise ValueError("Router returned non-object JSON payload")
            raw_text = _extract_choice_text(payload)
            resolved_model = str(payload.get("model") or vg_cfg.model).strip() or vg_cfg.model
            duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            return _parse_validity_payload(
                raw_text,
                model=resolved_model,
                duration_ms=duration_ms,
                shadow_mode=shadow_mode,
            )
        except (asyncio.TimeoutError, httpx.TimeoutException):
            duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            log.warning(
                "Validity Gate timed out after %.1fs for card %s",
                timeout_s,
                card.get("id"),
            )
            return self._fail_closed(
                f"timed out after {timeout_s:.1f}s",
                duration_ms=duration_ms,
            )
        except httpx.HTTPStatusError as exc:
            duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            detail = exc.response.text.strip()[:200]
            log.warning(
                "Validity Gate HTTP %d for card %s: %s",
                exc.response.status_code,
                card.get("id"),
                detail,
            )
            return self._fail_closed(
                f"router returned HTTP {exc.response.status_code}: {detail}",
                duration_ms=duration_ms,
            )
        except httpx.HTTPError as exc:
            duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            log.warning("Validity Gate request error for card %s: %s", card.get("id"), exc)
            return self._fail_closed(f"router unreachable: {exc}", duration_ms=duration_ms)
        except (ValueError, json.JSONDecodeError) as exc:
            duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            log.warning("Validity Gate invalid response for card %s: %s", card.get("id"), exc)
            return self._fail_closed(f"invalid model JSON: {exc}", duration_ms=duration_ms)
        except Exception as exc:
            duration_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))
            log.warning("Validity Gate unexpected error for card %s", card.get("id"), exc_info=True)
            return self._fail_closed(f"unexpected error: {exc}", duration_ms=duration_ms)


__all__ = [
    "VALIDITY_GATE_RESPONSE_SCHEMA",
    "VALIDITY_GATE_SYSTEM_PROMPT",
    "ValidityGateEvaluator",
    "can_auto_approve",
]
