"""Principal Work Board SoT engine: hybrid privacy_scope routing, error routing, merge & DecisionEngine."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import mimetypes
import re
import shutil
import subprocess
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field

from mypai.gateway.board_db import (
    BoardDbProtocol,
    BoardMergeConflictError,
    validate_and_compute_board_merge,
)
from mypai.gateway.board_schemas import (
    DEFAULT_RUNNER_BY_LANE,
    ERROR_CLASSES,
    STAGE_EXPECTED_STATUS,
    ApplicabilityOutcome,
    ApplicabilityVerdict,
    BoardAuthorizeStageRequest,
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardParkRequest,
    BoardPrincipalOutcome,
    BoardPrivacyScope,
    BoardPrivacyScopeUpdateRequest,
    BoardPromoteRequest,
    BoardReplanRequest,
    BoardRequestChangesRequest,
    BoardResumeStatus,
    BoardRevisionEntry,
    BoardRiskLevel,
    BoardStage,
    BoardStageCompleteRequest,
    BoardStageRoutes,
    BoardVerifyAllRequest,
    BoardVerifyApplicableRequest,
    ErrorClass,
    ValidityCalibrationEntry,
    ValidityCalibrationLowRiskStats,
    ValidityCalibrationResponse,
    ValidityCalibrationTotals,
    ValidityConfidence,
    ValidityGateResult,
    ValidityVerdict,
    default_stage_routes,
    parse_revisions_json,
    parse_stage_routes,
    resolve_card_work_root_for_scope,
    serialize_board_card,
    serialize_board_event,
    serialize_evidence_pack,
)
from mypai.gateway.chat_memory import append_timeline_fold
from mypai.gateway.config import GatewayConfig
from mypai.gateway.decisions import derive_presence_state
from mypai.gateway.delivery import surface_from_resolved_by
from mypai.gateway.ui_surface import (
    build_board_card_evidence_surface,
    build_evidence_pack_surface,
    parse_ui_surface,
)
from mypai.gateway.work_redact import (
    redact_card_fields,
    redact_text,
    should_redact_card,
)
from mypai.ids import (
    PREFIX_EVIDENCE_PACK,
    PREFIX_WORK_CARD,
    format_ambiguous_handle_error,
    new_approval_id,
    new_evidence_pack_id,
    new_plan_id,
    new_work_card_id,
    resolve_handle,
    short_handle,
)

if TYPE_CHECKING:
    from mypai.gateway.channels.base import ChannelAdapter
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.informs import InformService

log = logging.getLogger(__name__)

_MAX_ARTIFACT_READ_BYTES = 512 * 1024
_MAX_PROVE_EXCERPT_CHARS = 3000
_ALLOWED_ARTIFACT_SUBDIRS = frozenset({"plans", "evidence"})
_ALLOWED_TOP_LEVEL_ARTIFACT_EXTS = frozenset({".json", ".txt", ".log", ".err", ".md"})


class _FallbackDecisionRequest(BaseModel):
    """Schema-identical fallback for DecisionRequest when decisions.py is not yet imported."""

    kind: str
    source: str
    origin_type: str
    risk_level: str = "normal"
    presence_state: str = "active"
    title: str = ""
    summary: str = ""
    dag_name: str | None = None
    step_name: str | None = None
    options: list[str] = Field(default_factory=list)
    form_schema: dict[str, Any] | None = None
    context_artifacts: dict[str, Any] = Field(default_factory=dict)
    deterministic_checks: dict[str, Any] = Field(default_factory=dict)
    target_entity_id: str | None = None


def build_decision_request(**kwargs: Any) -> Any:
    """Build ``mypai.gateway.decisions.DecisionRequest`` when available, else fallback model."""
    try:
        mod = importlib.import_module("mypai.gateway.decisions")
        req_cls = getattr(mod, "DecisionRequest", None)
        if req_cls is not None:
            return req_cls(**kwargs)
    except ImportError:
        pass
    return _FallbackDecisionRequest(**kwargs)


def evaluation_to_validity_dict(
    decision_engine: Any,
    evaluation: Any,
    *,
    auto_approved_override: bool | None = None,
) -> dict[str, Any]:
    """Convert a ``DecisionEvaluation`` to a ``ValidityGateResult``-compatible dict."""
    to_validity = getattr(decision_engine, "to_validity_dict", None)
    if callable(to_validity):
        raw = to_validity(evaluation)
        if isinstance(raw, dict):
            out = dict(raw)
            if auto_approved_override is not None:
                out["auto_approved"] = bool(auto_approved_override)
            return out

    verdict_obj = getattr(evaluation, "verdict", None)
    raw_dec = str(getattr(verdict_obj, "decision", "escalate_human") or "escalate_human").lower()
    if raw_dec == "approve":
        mapped_verdict = "approve"
    elif raw_dec == "revise":
        mapped_verdict = "revise"
    else:
        mapped_verdict = "needs_principal"

    raw_conf = str(getattr(verdict_obj, "confidence", "low") or "low").lower()
    conf = raw_conf if raw_conf in ("high", "medium", "low") else "low"
    policy_mode = str(getattr(evaluation, "policy_mode", "human_only") or "human_only").lower()
    auto_resolved = (
        bool(auto_approved_override)
        if auto_approved_override is not None
        else bool(getattr(evaluation, "auto_resolved", False))
    )
    return {
        "verdict": mapped_verdict,
        "confidence": conf,
        "reasoning": str(getattr(verdict_obj, "reason", "") or ""),
        "checks": [str(c) for c in (getattr(verdict_obj, "checks", None) or [])],
        "model": str(getattr(verdict_obj, "model", "") or ""),
        "duration_ms": max(0, int(getattr(verdict_obj, "duration_ms", 0) or 0)),
        "shadow_mode": policy_mode != "delegate",
        "auto_approved": auto_resolved,
    }


def _validate_no_symlinks_under(base_dir: Path, target: Path) -> Path:
    """Verify neither ``base_dir`` nor any path component down to ``target`` is a symlink."""
    if base_dir.is_symlink():
        raise BoardForbiddenError(f"Symlinked work root rejected: {base_dir}")
    resolved_base = base_dir.resolve()
    rel = target.relative_to(base_dir)
    cursor = base_dir
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise BoardForbiddenError("Path traversal rejected")
        cursor = cursor / part
        if cursor.is_symlink():
            raise BoardForbiddenError(f"Symlinked artifact path rejected: {rel.as_posix()}")
    resolved_target = target.resolve()
    if resolved_target == resolved_base or not resolved_target.is_relative_to(resolved_base):
        raise BoardForbiddenError("Artifact path escapes work root")
    return resolved_target


def _resolve_contained_relpath(base_dir: Path, rel_path: str) -> Path:
    """Resolve a relative artifact path strictly inside ``base_dir`` with zero symlink hops."""
    if "\x00" in rel_path or "\\" in rel_path:
        raise BoardForbiddenError("Invalid artifact path")
    cleaned = rel_path.strip().lstrip("/")
    if not cleaned:
        raise BoardForbiddenError("Artifact name is required")
    parts = Path(cleaned).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        raise BoardForbiddenError("Path traversal rejected")
    if parts[0] not in _ALLOWED_ARTIFACT_SUBDIRS:
        if len(parts) != 1 or Path(parts[0]).suffix.lower() not in _ALLOWED_TOP_LEVEL_ARTIFACT_EXTS:
            raise BoardForbiddenError(f"Artifact path {cleaned!r} is outside allowed directories")
    candidate = base_dir / Path(*parts)
    return _validate_no_symlinks_under(base_dir, candidate)


def _artifact_kind_for(rel_posix: str) -> str:
    lower = rel_posix.lower()
    name = Path(lower).name
    if lower.startswith("plans/"):
        return "plan"
    if name == "diff.html":
        return "diff"
    if name == "lifeos-review-prove.txt":
        return "prove_log"
    if lower.startswith("evidence/"):
        return "evidence"
    if name == "card-spec.json":
        return "spec"
    return "log"


_APPROVE_REACTIONS = frozenset({"👍", "👍🏻", "👍🏼", "👍🏽", "👍🏾", "👍🏿", "✅"})
_REJECT_REACTIONS = frozenset({"👎", "👎🏻", "👎🏼", "👎🏽", "👎🏾", "👎🏿", "❌"})

_RETRY_STATUS_BY_STAGE: dict[BoardStage, str] = {
    "intake": "ideas",
    "plan": "backlog",
    "build": "planned",
    "verify": "verifying",
    "ship": "review",
}

_RESUME_STATUS_MAP: dict[str, BoardResumeStatus] = {
    "ideas": "ideas",
    "backlog": "backlog",
    "planning": "backlog",
    "planned": "planned",
    "building": "planned",
    "verifying": "planned",
    "review": "review",
    "approved_to_ship": "approved_to_ship",
    "shipping": "review",
}

_ALL_STATUSES: tuple[str, ...] = (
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
)


class BoardError(Exception):
    """Base error raised by BoardService with an HTTP status code."""

    status_code: int = 400

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        if status_code is not None:
            self.status_code = status_code


class BoardNotFoundError(BoardError):
    """Raised when a Work Board card or evidence pack cannot be found."""

    status_code: int = 404


class BoardAmbiguousHandleError(BoardError):
    """Raised when a short handle matches multiple Work Board entities (fail closed)."""

    status_code: int = 409

    def __init__(self, message: str, *, matches: list[str] | None = None) -> None:
        super().__init__(message)
        self.matches: list[str] = list(matches or [])


class BoardConflictError(BoardError):
    """Raised on invalid state transitions, out-of-order stages, or run-ID mismatches."""

    status_code: int = 409


class BoardForbiddenError(BoardError):
    """Raised on cross-lane authorization violations or unauthorized privacy_scope downgrades."""

    status_code: int = 403


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_val(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


def _walk_no_symlinks(base_dir: Path, raw_path: Path, *, label: str) -> Path:
    """Verify *base_dir* and every path component down to *raw_path* are symlink-free."""
    if base_dir.is_symlink():
        raise ValueError(f"Symlinked work root rejected: {base_dir}")
    resolved_base = base_dir.resolve()
    rel = raw_path.relative_to(base_dir)
    cursor = base_dir
    for part in rel.parts:
        if part in ("", ".", ".."):
            raise ValueError(f"artifact_dir contains forbidden path segment: {label!r}")
        cursor = cursor / part
        if cursor.is_symlink():
            raise ValueError(f"artifact_dir contains symlink component {part!r}: {label!r}")
    resolved = raw_path.resolve()
    if resolved == resolved_base or not resolved.is_relative_to(resolved_base):
        raise ValueError(f"artifact_dir {str(resolved)!r} escapes allowed work root")
    return resolved


def validate_board_artifact_dir(
    artifact_dir: str | Path,
    *,
    local_work_root: Path,
    cloud_work_root: Path,
    privacy_scope: str | None = None,
    card_id: str | None = None,
    card_work_root: Path | None = None,
) -> Path:
    """Validate that *artifact_dir* is symlink-free and strictly inside the card's work root.

    Rejects empty strings, NUL bytes, relative paths, ``..`` segments, any symlink on the root
    or any intermediate/leaf directory component, and traversal outside ``card_work_root`` (or
    the scoped card root derived from ``card_id``, or the scoped work root when unspecified).
    """
    raw_str = str(artifact_dir)
    if "\x00" in raw_str:
        raise ValueError("artifact_dir must not contain NUL bytes")
    cleaned = raw_str.strip()
    if not cleaned:
        raise ValueError("artifact_dir must not be empty")

    raw_path = Path(cleaned)
    if not raw_path.is_absolute():
        raise ValueError(f"artifact_dir must be an absolute path: {cleaned!r}")
    if ".." in raw_path.parts:
        raise ValueError(f"artifact_dir must not contain '..' segments: {cleaned!r}")
    if raw_path.is_symlink():
        raise ValueError(f"artifact_dir must not be a symlink: {cleaned!r}")

    try:
        local_base = local_work_root.expanduser()
        cloud_base = cloud_work_root.expanduser()
        local_root = local_base.resolve()
        cloud_root = cloud_base.resolve()
    except OSError as exc:
        raise ValueError(f"Invalid artifact_dir {cleaned!r}: {exc}") from exc

    if privacy_scope == "private_required":
        scope_bases: tuple[tuple[Path, Path], ...] = ((local_base, local_root),)
    elif privacy_scope == "non_private":
        scope_bases = ((cloud_base, cloud_root),)
    elif privacy_scope is None or privacy_scope == "":
        scope_bases = ((local_base, local_root), (cloud_base, cloud_root))
    else:
        raise ValueError(f"Unsupported privacy_scope: {privacy_scope!r}")

    allowed_roots: list[tuple[Path, Path]] = []
    if card_work_root is not None:
        cwr_exp = card_work_root.expanduser()
        if cwr_exp.is_symlink():
            raise ValueError(f"Symlinked card_work_root rejected: {cwr_exp}")
        try:
            cwr_resolved = cwr_exp.resolve()
        except OSError as exc:
            raise ValueError(f"Invalid card_work_root {cwr_exp}: {exc}") from exc
        if not any(
            cwr_resolved != s_res and cwr_resolved.is_relative_to(s_res) for _, s_res in scope_bases
        ):
            raise ValueError(
                f"card_work_root {str(cwr_resolved)!r} escapes allowed work root for scope "
                f"{privacy_scope or 'local/cloud'!r}"
            )
        allowed_roots.append((cwr_exp, cwr_resolved))
    elif card_id is not None and card_id.strip():
        clean_card = card_id.strip()
        if (
            "\x00" in clean_card
            or "/" in clean_card
            or "\\" in clean_card
            or clean_card in (".", "..")
        ):
            raise ValueError(f"Invalid card_id for artifact containment: {card_id!r}")
        for s_base, s_res in scope_bases:
            card_base = s_base / clean_card
            if card_base.is_symlink():
                raise ValueError(f"Symlinked card work root rejected: {card_base}")
            allowed_roots.append((card_base, s_res / clean_card))
    else:
        allowed_roots.extend(scope_bases)

    for root_raw, root_resolved in allowed_roots:
        if raw_path.is_relative_to(root_raw):
            return _walk_no_symlinks(root_raw, raw_path, label=cleaned)
        if raw_path.is_relative_to(root_resolved):
            return _walk_no_symlinks(root_resolved, raw_path, label=cleaned)

    scope_label = privacy_scope or "local/cloud"
    raise ValueError(
        f"artifact_dir {cleaned!r} escapes allowed work root for scope {scope_label!r}"
    )


def _resume_status_for(
    current_status: str, existing_resume: str | None = None
) -> BoardResumeStatus:
    if current_status == "parked" and existing_resume in (
        "ideas",
        "backlog",
        "planned",
        "review",
        "approved_to_ship",
    ):
        return existing_resume
    return _RESUME_STATUS_MAP.get(current_status, "backlog")


_PROTECTED_GIT_BRANCHES: frozenset[str] = frozenset({"main", "master", "develop", "HEAD"})
_REF_PATH_RE = re.compile(
    r"(?:`|\b)((?:src|web|desktop|workflows|omp|config|docs|tests|bin|skills|plugins|tools|gemini|submodules)/[A-Za-z0-9._/\-]+\.[A-Za-z0-9]{1,8})(?:`|\b)"
)
_GENERIC_REL_PATH_RE = re.compile(
    r"`([A-Za-z0-9._\-]+/[A-Za-z0-9._/\-]+\.(?:py|ts|tsx|js|svelte|md|yml|yaml|sql|json|sh|css|html))`"
)
_OVERLAP_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "when",
        "only",
        "card",
        "board",
        "work",
        "add",
        "fix",
        "update",
        "make",
        "use",
        "run",
        "all",
    }
)


def _run_git_sync(repo_dir: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )


def _is_git_repo_sync(path: Path) -> bool:
    if not path.is_dir() or path.is_symlink():
        return False
    proc = _run_git_sync(path, ["rev-parse", "--is-inside-work-tree"])
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def _resolve_git_head_sha_sync(repo_path: str | None) -> str | None:
    raw = (repo_path or "").strip()
    if not raw:
        return None
    repo_dir = Path(raw).expanduser()
    if not _is_git_repo_sync(repo_dir):
        return None
    proc = _run_git_sync(repo_dir.resolve(), ["rev-parse", "HEAD"])
    if proc.returncode != 0:
        return None
    sha = proc.stdout.strip()
    return sha or None


def _is_safe_removable_dir(target: Path, allowed_bases: tuple[Path, ...]) -> bool:
    if target.is_symlink():
        return False
    try:
        resolved_target = target.resolve()
    except OSError:
        return False
    for base in allowed_bases:
        if base.is_symlink():
            continue
        try:
            resolved_base = base.expanduser().resolve()
        except OSError:
            continue
        if resolved_target != resolved_base and resolved_target.is_relative_to(resolved_base):
            return True
    return False


def cleanup_card_filesystem_resources(
    *,
    card_id: str,
    privacy_scope: BoardPrivacyScope,
    local_work_root: Path,
    cloud_work_root: Path,
    repo_path: str | None = None,
    worktree_path: str | None = None,
    branch_name: str | None = None,
    scope_override: BoardPrivacyScope | None = None,
    remove_work_root: bool = True,
    preserve_runs_subdir: bool = False,
) -> dict[str, Any]:
    """Synchronously remove git worktrees, card branches, and scoped work_root directories.

    Strictly symlink-free and contained within ``local_work_root`` / ``cloud_work_root``.
    """
    short_id = short_handle(card_id)
    allowed_bases = (local_work_root.expanduser(), cloud_work_root.expanduser())
    scopes_to_clean: tuple[BoardPrivacyScope, ...] = (
        (scope_override,) if scope_override is not None else ("private_required", "non_private")
    )
    target_roots: list[Path] = []
    for sc in scopes_to_clean:
        root = resolve_card_work_root_for_scope(
            sc,
            card_id,
            local_work_root=local_work_root,
            cloud_work_root=cloud_work_root,
        )
        if root not in target_roots:
            target_roots.append(root)

    candidate_branches: list[str] = []
    for cand in (
        (branch_name or "").strip(),
        f"mypai/board/{short_id}",
        f"board/{short_id}",
        f"board/{card_id}",
    ):
        if cand and cand not in _PROTECTED_GIT_BRANCHES and cand not in candidate_branches:
            candidate_branches.append(cand)

    removed_worktrees: list[str] = []
    removed_branches: list[str] = []
    removed_dirs: list[str] = []

    repo_raw = (repo_path or "").strip()
    repo_dir = Path(repo_raw).expanduser() if repo_raw else None
    has_git_repo = repo_dir is not None and _is_git_repo_sync(repo_dir)
    resolved_repo = repo_dir.resolve() if (has_git_repo and repo_dir is not None) else None

    if resolved_repo is not None:
        wt_candidates: list[Path] = []
        if worktree_path and worktree_path.strip():
            wt_candidates.append(Path(worktree_path.strip()).expanduser())
        for root in target_roots:
            wt_candidates.append(root / "worktree")

        wt_list_proc = _run_git_sync(resolved_repo, ["worktree", "list", "--porcelain"])
        if wt_list_proc.returncode == 0:
            cur_wt: Path | None = None
            for line in wt_list_proc.stdout.splitlines():
                if line.startswith("worktree "):
                    cur_wt = Path(line[len("worktree ") :].strip())
                elif line.startswith("branch refs/heads/") and cur_wt is not None:
                    br = line[len("branch refs/heads/") :].strip()
                    if br in candidate_branches and _is_safe_removable_dir(cur_wt, allowed_bases):
                        wt_candidates.append(cur_wt)

        seen_wt: set[str] = set()
        for wt in wt_candidates:
            if not _is_safe_removable_dir(wt, allowed_bases):
                continue
            key = str(wt.resolve())
            if key in seen_wt:
                continue
            seen_wt.add(key)
            existed_or_registered = wt.exists()
            rm_proc = _run_git_sync(resolved_repo, ["worktree", "remove", "--force", str(wt)])
            if rm_proc.returncode == 0:
                removed_worktrees.append(key)
            elif existed_or_registered and wt.is_dir() and not wt.is_symlink():
                shutil.rmtree(wt, ignore_errors=True)
                removed_worktrees.append(key)

        _run_git_sync(resolved_repo, ["worktree", "prune"])

        for br in candidate_branches:
            ref_proc = _run_git_sync(
                resolved_repo, ["show-ref", "--verify", "--quiet", f"refs/heads/{br}"]
            )
            if ref_proc.returncode == 0:
                del_proc = _run_git_sync(resolved_repo, ["branch", "-D", br])
                if del_proc.returncode == 0:
                    removed_branches.append(br)

    if remove_work_root:
        for root in target_roots:
            if not root.exists():
                continue
            if not _is_safe_removable_dir(root, allowed_bases):
                continue
            if preserve_runs_subdir:
                for child in list(root.iterdir()):
                    if child.name == ".runs":
                        continue
                    if child.is_symlink() or child.is_file():
                        child.unlink(missing_ok=True)
                    elif child.is_dir():
                        shutil.rmtree(child, ignore_errors=True)
                removed_dirs.append(f"{root} (preserved .runs)")
            else:
                shutil.rmtree(root, ignore_errors=True)
                removed_dirs.append(str(root))

    return {
        "removed_worktrees": removed_worktrees,
        "removed_branches": removed_branches,
        "removed_dirs": removed_dirs,
    }


def _extract_referenced_paths(
    title: str,
    description: str,
    plan_doc: dict[str, Any] | None = None,
) -> list[str]:
    text = f"{title}\n{description}"
    found: list[str] = []
    seen: set[str] = set()
    for pat in (_REF_PATH_RE, _GENERIC_REL_PATH_RE):
        for match in pat.findall(text):
            cleaned = str(match).strip().lstrip("./")
            if cleaned and ".." not in cleaned and cleaned not in seen:
                seen.add(cleaned)
                found.append(cleaned)
    if isinstance(plan_doc, dict):
        raw_files = plan_doc.get("files_to_touch")
        if isinstance(raw_files, list):
            for item in raw_files:
                cleaned = str(item).strip().lstrip("./")
                if cleaned and ".." not in cleaned and cleaned not in seen:
                    seen.add(cleaned)
                    found.append(cleaned)
    return found[:30]


def _tokenize_for_overlap(text: str) -> set[str]:
    tokens = re.findall(r"[a-z0-9_]{3,}", (text or "").lower())
    return {t for t in tokens if t not in _OVERLAP_STOPWORDS}


def _run_deterministic_applicability_precheck_sync(
    card: dict[str, Any],
    *,
    recent_done_cards: list[dict[str, Any]],
    plan_doc: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Step 1 (0-LLM) deterministic pre-check against target repo HEAD, paths, and done cards."""
    card_id = str(card.get("id") or "")
    title = str(card.get("title") or "")
    description = str(card.get("description") or "")
    repo_raw = str(card.get("repo_path") or "").strip()
    base_sha = (
        str(card.get("plan_base_commit_sha") or card.get("base_commit_sha") or "").strip() or None
    )
    created_at = _iso_val(card.get("created_at"))
    referenced_paths = _extract_referenced_paths(title, description, plan_doc=plan_doc)

    head_sha: str | None = None
    has_git_repo = False
    commits_since_base: int | None = None
    recent_commits: list[str] = []
    changed_files_since_base: list[str] = []
    existing_paths: list[str] = []
    missing_paths: list[str] = []
    modified_referenced_paths: list[str] = []

    if repo_raw:
        repo_dir = Path(repo_raw).expanduser()
        if _is_git_repo_sync(repo_dir):
            has_git_repo = True
            resolved_repo = repo_dir.resolve()
            head_proc = _run_git_sync(resolved_repo, ["rev-parse", "HEAD"])
            if head_proc.returncode == 0:
                head_sha = head_proc.stdout.strip() or None

            for rel in referenced_paths:
                cand = (resolved_repo / rel).resolve()
                if cand.is_relative_to(resolved_repo) and cand.exists():
                    existing_paths.append(rel)
                else:
                    missing_paths.append(rel)

            if base_sha and head_sha:
                if base_sha == head_sha:
                    commits_since_base = 0
                else:
                    cnt_proc = _run_git_sync(
                        resolved_repo, ["rev-list", "--count", f"{base_sha}..HEAD"]
                    )
                    if cnt_proc.returncode == 0 and cnt_proc.stdout.strip().isdigit():
                        commits_since_base = int(cnt_proc.stdout.strip())
                    log_proc = _run_git_sync(
                        resolved_repo, ["log", "--oneline", "-n", "20", f"{base_sha}..HEAD"]
                    )
                    if log_proc.returncode == 0:
                        recent_commits = [
                            ln.strip() for ln in log_proc.stdout.splitlines() if ln.strip()
                        ]
                    diff_proc = _run_git_sync(
                        resolved_repo, ["diff", "--name-only", f"{base_sha}..HEAD"]
                    )
                    if diff_proc.returncode == 0:
                        changed_files_since_base = [
                            ln.strip() for ln in diff_proc.stdout.splitlines() if ln.strip()
                        ][:100]
            elif created_at and head_sha:
                log_proc = _run_git_sync(
                    resolved_repo,
                    ["log", f"--since={created_at}", "--oneline", "-n", "20"],
                )
                if log_proc.returncode == 0:
                    recent_commits = [
                        ln.strip() for ln in log_proc.stdout.splitlines() if ln.strip()
                    ]
                    commits_since_base = len(recent_commits)
                files_proc = _run_git_sync(
                    resolved_repo,
                    ["log", f"--since={created_at}", "--name-only", "--pretty=format:", "-n", "20"],
                )
                if files_proc.returncode == 0:
                    changed_files_since_base = sorted(
                        {ln.strip() for ln in files_proc.stdout.splitlines() if ln.strip()}
                    )[:100]

            changed_set = set(changed_files_since_base)
            modified_referenced_paths = [p for p in referenced_paths if p in changed_set]

    card_tokens = _tokenize_for_overlap(f"{title} {description[:500]}")
    ref_set = set(referenced_paths)
    related_done: list[dict[str, Any]] = []
    for done_card in recent_done_cards:
        done_id = str(done_card.get("id") or "")
        if not done_id or done_id == card_id:
            continue
        done_repo = str(done_card.get("repo_path") or "").strip()
        if repo_raw and done_repo and done_repo != repo_raw:
            continue
        done_title = str(done_card.get("title") or "")
        done_desc = str(done_card.get("description") or "")
        done_paths = set(_extract_referenced_paths(done_title, done_desc))
        shared_paths = sorted(ref_set & done_paths)
        done_tokens = _tokenize_for_overlap(f"{done_title} {done_desc[:500]}")
        shared_tokens = sorted(card_tokens & done_tokens)
        if shared_paths or len(shared_tokens) >= 2:
            related_done.append(
                {
                    "id": done_id,
                    "short_id": short_handle(done_id),
                    "title": done_title[:160],
                    "build_commit_sha": done_card.get("build_commit_sha"),
                    "updated_at": _iso_val(done_card.get("updated_at")),
                    "shared_paths": shared_paths[:10],
                    "shared_tokens": shared_tokens[:10],
                }
            )
            if len(related_done) >= 10:
                break

    unchanged_fast_path = bool(
        has_git_repo
        and head_sha
        and commits_since_base == 0
        and not missing_paths
        and not modified_referenced_paths
        and not related_done
    )
    return {
        "has_git_repo": has_git_repo,
        "head_commit_sha": head_sha,
        "plan_base_commit_sha": base_sha,
        "commits_since_base": commits_since_base,
        "recent_commits": recent_commits[:15],
        "referenced_paths": referenced_paths,
        "existing_paths": existing_paths,
        "missing_paths": missing_paths,
        "modified_referenced_paths": modified_referenced_paths,
        "related_done_cards": related_done,
        "needs_llm_verify": not unchanged_fast_path,
    }


def _card_privacy_scope(row: dict[str, Any]) -> BoardPrivacyScope:
    raw = str(row.get("privacy_scope") or "private_required").strip()
    return "non_private" if raw == "non_private" else "private_required"


def _card_stage_routes(
    row: dict[str, Any],
    *,
    default_cloud_runner: Literal["agy", "omp-cloud"] = "agy",
) -> BoardStageRoutes:
    scope = _card_privacy_scope(row)
    return parse_stage_routes(
        row.get("stage_routes"),
        scope,
        default_cloud_runner=default_cloud_runner,
    )


def _build_plan_approval_surface_dict(card: dict[str, Any]) -> dict[str, Any]:
    card_id = str(card["id"])
    card_short = short_handle(card_id)
    plan_id = str(card.get("plan_id") or "")
    scope = _card_privacy_scope(card)
    routes = _card_stage_routes(card)
    meta = dict(card.get("metadata") or {})
    plan_summary = str(meta.get("plan_summary") or card.get("description") or "").strip()
    scope_label = "PRIVATE (LOCAL)" if scope == "private_required" else "NON-PRIVATE"

    metadata_rows: list[tuple[str, str]] = [
        ("Card", card_short),
        ("Privacy", scope),
        ("Plan", short_handle(plan_id) if plan_id else "none"),
        ("Build Route", f"{routes.build.lane}/{routes.build.runner}"),
        ("Priority", str(card.get("priority", 100))),
    ]
    plan_path = str(meta.get("plan_path") or "").strip()
    if plan_path:
        metadata_rows.append(("Plan File", plan_path))

    surface = build_evidence_pack_surface(
        surface_id=f"board-plan-{card_short}",
        title=f"{card_short} · {str(card.get('title') or 'Work Card')[:80]}",
        summary=plan_summary[:500] or "Plan ready for Principal approval.",
        subtitle=f"Needs Plan OK · {scope_label}",
        status="NEEDS PLAN OK",
        status_tone="warn",
        badges=[
            (f"RISK: {str(card.get('risk_level') or 'high').upper()}", "bad"),
            (scope_label, "ok" if scope == "private_required" else "accent"),
        ],
        metadata=metadata_rows,
    )
    return surface.model_dump(mode="json")


def _evaluate_plan_completeness(
    plan_doc: dict[str, Any] | None,
    *,
    has_repo_path: bool,
    max_plan_chars: int = 14_000,
) -> dict[str, Any]:
    """Compute deterministic structural completeness checks for a Work Board plan."""
    if not isinstance(plan_doc, dict):
        return {
            "plan_loaded": False,
            "has_goal": False,
            "has_acceptance_criteria": False,
            "has_files_to_touch": not has_repo_path,
            "has_verification_commands": False,
            "plan_truncated": True,
            "criteria_complete": False,
        }
    goal = str(plan_doc.get("goal") or plan_doc.get("summary") or "").strip()
    criteria = plan_doc.get("acceptance_criteria")
    has_criteria = isinstance(criteria, list) and any(str(c).strip() for c in criteria)
    files = plan_doc.get("files_to_touch")
    has_files = (not has_repo_path) or (
        isinstance(files, list) and any(str(f).strip() for f in files)
    )
    cmds = plan_doc.get("test_commands") or plan_doc.get("verification_commands")
    has_cmds = isinstance(cmds, list) and any(str(c).strip() for c in cmds)
    serialized_len = len(json.dumps(plan_doc, ensure_ascii=False, default=str))
    plan_truncated = serialized_len > max_plan_chars
    criteria_complete = bool(goal and has_criteria and has_files and not plan_truncated)
    return {
        "plan_loaded": True,
        "has_goal": bool(goal),
        "has_acceptance_criteria": has_criteria,
        "has_files_to_touch": has_files,
        "has_verification_commands": has_cmds,
        "plan_truncated": plan_truncated,
        "criteria_complete": criteria_complete,
    }


def _load_plan_artifact(
    work_root: Path,
    *,
    raw_plan_path: str | None,
    plan_id: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """Read a structured ``PL-*.json`` plan artifact with strict symlink-free containment."""
    candidate: Path | None = None
    if raw_plan_path:
        raw_p = Path(raw_plan_path)
        if raw_p.is_absolute():
            if not raw_p.is_relative_to(work_root):
                raise BoardForbiddenError("Registered plan_path escapes card work_root")
            candidate = _validate_no_symlinks_under(work_root, raw_p)
        else:
            candidate = _resolve_contained_relpath(work_root, raw_plan_path)
    elif plan_id:
        candidate = _resolve_contained_relpath(work_root, f"plans/{plan_id}.json")

    plan_doc: dict[str, Any] | None = None
    resolved_path_str: str | None = raw_plan_path
    if candidate is not None and candidate.is_file():
        resolved_path_str = str(candidate)
        try:
            parsed = json.loads(candidate.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                plan_doc = parsed
        except (OSError, json.JSONDecodeError) as exc:
            raise BoardError(f"Unable to read plan JSON: {exc}", status_code=500) from exc
    return resolved_path_str, plan_doc


class BoardService:
    """Principal Work Board state engine, error router, merge, artifact/run readers & DecisionEngine."""

    def __init__(
        self,
        config: GatewayConfig,
        db: BoardDbProtocol,
        *,
        informs: InformService | None = None,
        channel: ChannelAdapter | None = None,
        workflows: Any = None,
        event_bus: UiEventBus | None = None,
        on_wake_dispatcher: Callable[[], Any] | None = None,
        decision_engine: Any | None = None,
        presence: Any | None = None,
        asks: Any | None = None,
    ) -> None:
        self._cfg = config
        self._db: BoardDbProtocol = db
        self._informs = informs
        self._channel = channel
        self._workflows = workflows
        self._on_wake_dispatcher = on_wake_dispatcher
        self._decision_engine = decision_engine
        self._presence = presence
        self._asks = asks
        self._bg_tasks: set[asyncio.Task[Any]] = set()
        self._handled_dedup_asks: set[str] = set()
        self._subscribed_bus_ids: set[int] = set()
        self._event_bus_ref: UiEventBus | None = None
        self._event_bus = event_bus

    @property
    def _event_bus(self) -> UiEventBus | None:
        return self._event_bus_ref

    @_event_bus.setter
    def _event_bus(self, bus: UiEventBus | None) -> None:
        self._event_bus_ref = bus
        if bus is not None and id(bus) not in self._subscribed_bus_ids:
            add_listener = getattr(bus, "add_listener", None)
            if callable(add_listener):
                add_listener(self._on_event_bus_event)
                self._subscribed_bus_ids.add(id(bus))

    def _on_event_bus_event(self, ev: object) -> None:
        topic = getattr(ev, "topic", "")
        data = getattr(ev, "data", None)
        if not isinstance(data, dict):
            return
        ask_id: str | None = None
        if topic == "asks" and data.get("status") == "answered" and data.get("request_id"):
            ask_id = str(data["request_id"]).strip()
        elif (
            topic == "chat"
            and data.get("kind") == "action_resolution"
            and isinstance(data.get("meta"), dict)
            and data["meta"].get("entity_kind") == "ask"
            and data["meta"].get("status") == "answered"
            and data.get("ref_entity_id")
        ):
            ask_id = str(data["ref_entity_id"]).strip()
        if ask_id and ask_id.startswith("AK-"):
            self.schedule_dedup_ask_resolution(ask_id)

    async def _cleanup_card_resources(
        self,
        card: dict[str, Any],
        *,
        scope_override: BoardPrivacyScope | None = None,
        remove_work_root: bool = True,
        purge_message_refs: bool = True,
    ) -> dict[str, Any]:
        """Synchronously clean up git worktrees, card branches, work_root dirs, and message_refs."""
        card_id = str(card["id"])
        scope = _card_privacy_scope(card)
        fs_result = await asyncio.to_thread(
            cleanup_card_filesystem_resources,
            card_id=card_id,
            privacy_scope=scope,
            local_work_root=self._cfg.board.local_work_root,
            cloud_work_root=self._cfg.board.cloud_work_root,
            repo_path=card.get("repo_path"),
            worktree_path=card.get("worktree_path"),
            branch_name=card.get("branch_name"),
            scope_override=scope_override,
            remove_work_root=remove_work_root,
        )
        purged_refs = 0
        if purge_message_refs:
            del_refs = getattr(self._db, "delete_message_refs", None)
            if callable(del_refs):
                try:
                    res = await del_refs("board_card", card_id)
                    if isinstance(res, int):
                        purged_refs = res
                except Exception:
                    log.warning(
                        "Failed to purge principal_message_refs for board card %s",
                        card_id,
                        exc_info=True,
                    )
        return {**fs_result, "purged_message_refs": purged_refs}

    async def _stop_active_dagu_run(
        self,
        row: dict[str, Any],
        *,
        card_short: str,
        context_label: str,
    ) -> tuple[str | None, str | None, bool, str | None]:
        prev_dag = str(row.get("active_dagu_dag") or "").strip() or None
        prev_run_id = str(row.get("active_dagu_run_id") or "").strip() or None
        aborted = False
        abort_error: str | None = None
        if prev_dag and prev_run_id and self._workflows is not None:
            stop_fn = getattr(self._workflows, "stop_dag_run", None)
            if callable(stop_fn):
                try:
                    aborted = bool(await stop_fn(prev_dag, prev_run_id))
                except Exception as exc:
                    abort_error = str(exc)[:300]
                    log.warning(
                        "Failed to stop active Dagu run %s/%s during %s on %s: %s",
                        prev_dag,
                        prev_run_id,
                        context_label,
                        card_short,
                        exc,
                    )
        return prev_dag, prev_run_id, aborted, abort_error

    def _current_presence_state(self) -> str:
        return derive_presence_state(self._presence)

    def set_wake_dispatcher(self, callback: Callable[[], Any] | None) -> None:
        """Register the JIT BoardDispatcher wake hook."""
        self._on_wake_dispatcher = callback

    async def stop(self) -> None:
        tasks = [t for t in list(self._bg_tasks) if not t.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._bg_tasks.clear()

    def _wake_dispatcher(self) -> None:
        if self._on_wake_dispatcher is not None:
            try:
                self._on_wake_dispatcher()
            except Exception:
                log.debug("Failed to wake BoardDispatcher", exc_info=True)

    def _publish(self, payload: dict[str, Any]) -> None:
        if self._event_bus is not None:
            try:
                self._event_bus.publish("board", payload)
            except Exception:
                log.debug("Failed to publish board SSE event", exc_info=True)

    def resolve_work_root(self, privacy_scope: BoardPrivacyScope, card_id: str) -> Path:
        """Resolve the kernel-isolated artifact & worktree directory strictly from privacy_scope."""
        return resolve_card_work_root_for_scope(
            privacy_scope,
            card_id,
            local_work_root=self._cfg.board.local_work_root,
            cloud_work_root=self._cfg.board.cloud_work_root,
        )

    async def _resolve_card_row(self, handle_or_id: str) -> dict[str, Any]:
        raw = handle_or_id.strip()
        if not raw:
            raise BoardNotFoundError("Card handle or ID is required")

        direct = await self._db.get_board_card(raw)
        if direct is not None:
            return direct

        candidates = await self._db.list_board_card_ids()
        resolved_id, matches = resolve_handle(raw, candidates, prefix=PREFIX_WORK_CARD)
        if resolved_id is None and len(matches) > 1:
            raise BoardAmbiguousHandleError(
                format_ambiguous_handle_error(raw, matches),
                matches=matches,
            )
        if resolved_id is None:
            raise BoardNotFoundError(f"Work Board card not found: {raw}")

        row = await self._db.get_board_card(resolved_id)
        if row is None:
            raise BoardNotFoundError(f"Work Board card not found: {raw}")
        return row

    async def _record_event(
        self,
        card_id: str,
        *,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        stage: str | None = None,
        error_class: str | None = None,
    ) -> None:
        try:
            await self._db.insert_board_event(
                card_id=card_id,
                actor=actor,
                event_type=event_type,
                payload=payload or {},
                stage=stage,
                error_class=error_class,
            )
        except TypeError:
            try:
                await self._db.insert_board_event(
                    card_id=card_id,
                    actor=actor,
                    event_type=event_type,
                    payload=payload or {},
                )
            except Exception:
                log.debug(
                    "Could not insert board event %s for %s", event_type, card_id, exc_info=True
                )
        except Exception:
            log.debug("Could not insert board event %s for %s", event_type, card_id, exc_info=True)

    def _copy_card_spec_for_scope_change(
        self,
        card: dict[str, Any],
        *,
        from_scope: BoardPrivacyScope,
        to_scope: BoardPrivacyScope,
        stage_routes: BoardStageRoutes,
    ) -> None:
        """Copy ONLY approved card spec/plan JSON cleanly to destination scope root (never symlinks)."""
        card_id = str(card["id"])
        src_root = self.resolve_work_root(from_scope, card_id)
        dst_root = self.resolve_work_root(to_scope, card_id)

        try:
            dst_root.mkdir(parents=True, exist_ok=True)
            approved_spec = {
                "id": card_id,
                "title": card["title"],
                "description": card["description"],
                "privacy_scope": to_scope,
                "stage_routes": stage_routes.model_dump(mode="json"),
                "priority": int(card.get("priority", 100)),
                "risk_level": card.get("risk_level", "low"),
                "repo_path": card.get("repo_path"),
                "plan_id": card.get("plan_id"),
            }
            (dst_root / "card-spec.json").write_text(
                json.dumps(approved_spec, indent=2, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            plan_id = card.get("plan_id")
            if isinstance(plan_id, str):
                clean_plan_id = plan_id.strip()
                if (
                    clean_plan_id
                    and "/" not in clean_plan_id
                    and "\\" not in clean_plan_id
                    and ".." not in clean_plan_id
                    and "\x00" not in clean_plan_id
                ):
                    src_plan = src_root / "plans" / f"{clean_plan_id}.json"
                    if src_plan.is_file() and not src_plan.is_symlink():
                        dst_plans = dst_root / "plans"
                        dst_plans.mkdir(parents=True, exist_ok=True)
                        dst_plan = dst_plans / f"{clean_plan_id}.json"
                        dst_plan.write_bytes(src_plan.read_bytes())
        except OSError as exc:
            log.warning(
                "Could not sync card spec for %s (%s -> %s): %s",
                card_id,
                from_scope,
                to_scope,
                exc,
            )

    async def _send_board_gate_inform(
        self,
        card: dict[str, Any],
        *,
        gate: str,
        ui_surface: dict[str, Any] | None = None,
        extra_fields: list[tuple[str, str]] | None = None,
        validity_result: ValidityGateResult | None = None,
        error_class: str | None = None,
        error_detail: str | None = None,
        stage: str | None = None,
    ) -> dict[str, Any] | None:
        if self._informs is None:
            return None

        card_id = str(card["id"])
        card_short = short_handle(card_id)
        scope = _card_privacy_scope(card)
        title_text = str(card.get("title") or "").strip()
        meta = dict(card.get("metadata") or {})
        plan_path = str(meta.get("plan_path") or "").strip()

        inform_tier: Literal["info", "work_complete", "alert"] = "info"
        inform_urgency: Literal["low", "normal", "urgent"] = "normal"
        interaction_mode: Literal["none", "confirm"] = "confirm"
        inform_meta: dict[str, Any] = {
            "board_card_id": card_id,
            "board_gate": gate,
            "privacy_scope": scope,
        }
        if plan_path:
            inform_meta["plan_file_path"] = plan_path

        if gate == "plan_approval":
            inform_title = f"Needs Plan OK · {card_short}"
            advisory = meta.get("plan_review_advisory")
            advisory_line = ""
            if isinstance(advisory, dict) and advisory.get("reason"):
                advisory_line = (
                    f"\nReview Judge ({advisory.get('decision', 'escalate_human')}): "
                    f"{str(advisory.get('reason'))[:220]}"
                )
            body = (
                f"**{title_text}**\n"
                f"Plan `{short_handle(str(card.get('plan_id') or ''))}` is ready for review.\n"
                f"React 👍 to approve build, 👎 to park, or run `/board ok {card_short}`.{advisory_line}"
            )
            surface = ui_surface or _build_plan_approval_surface_dict(card)
            fields = [
                ("Card", card_short),
                ("Privacy", scope),
                ("Risk", str(card.get("risk_level") or "high")),
                *(extra_fields or []),
            ]
            if plan_path:
                fields.append(("Plan File", plan_path))
            render_preview = True
            idem_key = f"board:plan_approval:{card_id}:{card.get('plan_id') or 'plan'}"
        elif gate == "review_ship":
            inform_title = f"Review Ready · {card_short}"
            validity_line = ""
            if validity_result is not None:
                mode_tag = "advisory" if validity_result.shadow_mode else "delegate"
                validity_line = (
                    f"\nReview Judge ({mode_tag}): `{validity_result.verdict}` "
                    f"({validity_result.confidence}) — {validity_result.reasoning[:200]}"
                )
            body = (
                f"**{title_text}**\n"
                f"Verification completed. React 👍 to ship, 👎 to park, "
                f"or reply `/board changes {card_short} <feedback>`.{validity_line}"
            )
            surface = ui_surface
            fields = [
                ("Card", card_short),
                ("Privacy", scope),
                ("Evidence", short_handle(str(card.get("latest_evidence_id") or ""))),
                *(extra_fields or []),
            ]
            if validity_result is not None:
                fields.append(
                    ("Validity", f"{validity_result.verdict} ({validity_result.confidence})")
                )
            render_preview = True
            idem_key = f"board:review_ship:{card_id}:{card.get('latest_evidence_id') or 'rev'}"
        elif gate == "validity_auto_approved":
            inform_title = f"Auto-Approved to Ship · {card_short}"
            reason = (
                validity_result.reasoning[:240] if validity_result else "Low-risk checks passed"
            )
            body = (
                f"**{title_text}**\n"
                f"DecisionEngine auto-approved low-risk card (`{card_short}`) "
                f"for `ship-serial`.\n{reason}"
            )
            surface = ui_surface
            fields = [
                ("Card", card_short),
                ("Privacy", scope),
                ("Approval", short_handle(str(card.get("approval_id") or ""))),
                *(extra_fields or []),
            ]
            render_preview = False
            inform_tier = "work_complete"
            inform_urgency = "low"
            interaction_mode = "none"
            idem_key = (
                f"board:validity_auto_approved:{card_id}:{card.get('latest_evidence_id') or 'rev'}"
            )
        elif gate == "card_blocked":
            inform_title = f"Blocked · {card_short}"
            err_cls = str(error_class or card.get("error_class") or "unknown")
            detail_snippet = str(
                error_detail or card.get("error_detail") or card.get("last_error") or ""
            ).strip()[:400]
            stage_lbl = stage or "stage"
            body = (
                f"**{title_text}**\n"
                f"Card parked `blocked` during `{stage_lbl}` (`{err_cls}`).\n"
                f"{detail_snippet or 'Inspect run logs and resume when resolved.'}"
            )
            surface = None
            fields = [
                ("Card", card_short),
                ("Stage", stage_lbl),
                ("Error Class", err_cls),
                ("Attempts", str(card.get("attempt_count", 0))),
                *(extra_fields or []),
            ]
            render_preview = False
            inform_tier = "info"
            inform_urgency = "normal"
            interaction_mode = "none"
            inform_meta["error_class"] = err_cls
            idem_key = (
                f"board:blocked:{card_id}:{stage_lbl}:{card.get('attempt_count', 0)}:"
                f"{card.get('infra_retry_count', 0)}:{err_cls}"
            )
        elif gate == "idea_promote":
            inform_title = f"High-Priority Idea · {card_short}"
            body = (
                f"**{title_text}**\n"
                f"{str(card.get('description') or '')[:320]}\n"
                f"React 👍 to promote to Backlog (`{scope}`) or 👎 to dismiss."
            )
            surface = None
            fields = [
                ("Card", card_short),
                ("Privacy", scope),
                ("Priority", str(card.get("priority", 100))),
                *(extra_fields or []),
            ]
            render_preview = False
            idem_key = f"board:idea_promote:{card_id}"
        else:
            return None

        if gate in ("plan_approval", "review_ship"):
            await self._settle_board_gate_informs(card_id, gates=(gate,), actor="board")

        try:
            return await self._informs.create_inform(
                title=inform_title,
                body=body,
                fields=fields,
                tier=inform_tier,
                urgency=inform_urgency,
                interaction_mode=interaction_mode,
                ui_surface=surface,
                render_preview_card=render_preview,
                source="board",
                idempotency_key=idem_key,
                metadata=inform_meta,
            )
        except Exception:
            log.warning(
                "Failed to send board inform (%s) for %s",
                gate,
                card_id,
                exc_info=True,
            )
            return None

    async def _settle_board_gate_informs(
        self,
        card_id: str,
        *,
        gates: tuple[str, ...] | None = None,
        actor: str = "principal",
    ) -> int:
        """Mark unread gate informs for *card_id* settled/read once acted upon via any route."""
        if self._informs is None or not card_id:
            return 0
        mark_fn = getattr(self._informs, "mark_read_for_board_card", None)
        if not callable(mark_fn):
            return 0
        lower_actor = str(actor or "").strip().lower()
        read_channel: Literal["desktop", "messenger", "ui", "terminal"] = "ui"
        if lower_actor.startswith(("signal", "messenger")):
            read_channel = "messenger"
        elif lower_actor.startswith("desktop"):
            read_channel = "desktop"
        elif lower_actor.startswith("terminal"):
            read_channel = "terminal"
        try:
            return int(
                await mark_fn(
                    card_id,
                    gates=gates,
                    read_channel=read_channel,
                    actor=actor,
                )
            )
        except Exception:
            log.warning(
                "Failed to settle board gate informs for %s (gates=%s)",
                card_id,
                gates,
                exc_info=True,
            )
            return 0

    async def list_cards(
        self,
        *,
        status: str | None = None,
        privacy_scope: str | None = None,
        since: datetime | str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        rows = await self._db.list_board_cards(
            status=status,
            privacy_scope=privacy_scope,
            since=since,
            limit=limit,
        )
        return [serialize_board_card(r) for r in rows]

    async def create_card(
        self,
        req: BoardCardCreateRequest,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        if req.idempotency_key:
            existing = await self._db.get_board_card_by_idempotency_key(req.idempotency_key)
            if existing is not None:
                return serialize_board_card(existing)

        try:
            routes = (
                req.stage_routes.enforce_privacy_scope(req.privacy_scope)
                if req.stage_routes is not None
                else default_stage_routes(
                    req.privacy_scope,
                    cloud_runner=self._cfg.board.default_cloud_runner,
                )
            )
        except ValueError as exc:
            raise BoardError(str(exc), status_code=422) from exc

        redacted = redact_card_fields(
            privacy_scope=req.privacy_scope,
            stage_routes=routes,
            title=req.title,
            description=req.description,
            repo_path=req.repo_path,
            metadata=dict(req.metadata),
        )
        effective_title = (redacted.title or req.title).strip()
        effective_description = (redacted.description or req.description).strip()
        effective_repo_path = redacted.repo_path
        effective_metadata = (
            dict(redacted.metadata) if redacted.metadata is not None else dict(req.metadata)
        )
        redacted_categories = sorted(set(req.redacted_categories) | set(redacted.categories))

        card_id = new_work_card_id()
        row = await self._db.create_board_card(
            card_id=card_id,
            title=effective_title,
            description=effective_description,
            source=req.source,
            privacy_scope=req.privacy_scope,
            stage_routes=routes.model_dump(mode="json"),
            status=req.status,
            priority=req.priority,
            risk_level=req.risk_level,
            repo_path=effective_repo_path,
            idempotency_key=req.idempotency_key,
            metadata=effective_metadata,
        )
        created_event_payload: dict[str, Any] = {
            "source": req.source,
            "privacy_scope": req.privacy_scope,
            "stage_routes": routes.model_dump(mode="json"),
            "status": req.status,
            "priority": req.priority,
            "risk_level": req.risk_level,
        }
        if redacted_categories:
            created_event_payload["redacted_categories"] = redacted_categories
        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_created",
            payload=created_event_payload,
        )
        self._publish(
            {
                "action": "created",
                "card_id": card_id,
                "status": row["status"],
                "privacy_scope": row["privacy_scope"],
            }
        )

        # LifeOS private ideas stay batched in morning digest UNLESS priority >= high_priority_threshold
        if (
            req.source == "lifeos"
            and req.privacy_scope == "private_required"
            and req.status == "ideas"
            and req.priority >= self._cfg.board.high_priority_threshold
        ):
            await self._send_board_gate_inform(row, gate="idea_promote")

        if row["status"] == "backlog":
            self._wake_dispatcher()

        return serialize_board_card(row)

    async def get_card(self, handle_or_id: str) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        return serialize_board_card(row)

    async def patch_card(
        self,
        handle_or_id: str,
        req: BoardCardPatchRequest,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        updates: dict[str, Any] = {}

        if req.title is not None:
            cleaned_title = req.title.strip()
            if not cleaned_title:
                raise BoardError("title must not be blank", status_code=422)
            updates["title"] = cleaned_title
        if req.description is not None:
            cleaned_desc = req.description.strip()
            if not cleaned_desc:
                raise BoardError("description must not be blank", status_code=422)
            updates["description"] = cleaned_desc
        if req.priority is not None:
            updates["priority"] = int(req.priority)
        if req.risk_level is not None:
            updates["risk_level"] = req.risk_level
        if req.repo_path is not None:
            updates["repo_path"] = req.repo_path.strip() or None
        if req.metadata is not None:
            merged_meta = dict(row.get("metadata") or {})
            merged_meta.update(req.metadata)
            updates["metadata"] = merged_meta

        scope = _card_privacy_scope(row)
        routes = _card_stage_routes(row, default_cloud_runner=self._cfg.board.default_cloud_runner)
        redacted_categories: list[str] = []
        if should_redact_card(scope, routes):
            redacted = redact_card_fields(
                privacy_scope=scope,
                stage_routes=routes,
                title=updates.get("title"),
                description=updates.get("description"),
                repo_path=updates.get("repo_path"),
                metadata=updates.get("metadata"),
            )
            if "title" in updates and redacted.title is not None:
                updates["title"] = redacted.title.strip()
            if "description" in updates and redacted.description is not None:
                updates["description"] = redacted.description.strip()
            if "repo_path" in updates:
                updates["repo_path"] = redacted.repo_path
            if "metadata" in updates and redacted.metadata is not None:
                updates["metadata"] = redacted.metadata
            if redacted.categories:
                redacted_categories = list(redacted.categories)

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        patch_event_payload: dict[str, Any] = {"fields": sorted(updates.keys())}
        if redacted_categories:
            patch_event_payload["redacted_categories"] = redacted_categories
        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_patched",
            payload=patch_event_payload,
        )
        self._publish(
            {
                "action": "patched",
                "card_id": card_id,
                "status": updated["status"],
                "privacy_scope": updated["privacy_scope"],
            }
        )
        return serialize_board_card(updated)

    async def delete_card(self, handle_or_id: str, *, actor: str = "principal") -> bool:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        if row.get("active_dagu_run_id"):
            raise BoardConflictError(
                f"Cannot delete card {short_handle(card_id)} while run "
                f"{row['active_dagu_run_id']} is active; park it first."
            )
        deleted = await self._db.delete_board_card(card_id)
        if deleted:
            await self._cleanup_card_resources(row)
            await self._settle_board_gate_informs(card_id, actor=actor)
            self._publish({"action": "deleted", "card_id": card_id, "actor": actor})
        return deleted

    async def promote_card(
        self,
        handle_or_id: str,
        req: BoardPromoteRequest,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row["status"] != "ideas":
            raise BoardConflictError(
                f"Card {card_short} must be in 'ideas' to promote (currently {row['status']!r})"
            )

        old_scope = _card_privacy_scope(row)
        target_scope = req.privacy_scope or old_scope

        if old_scope == "private_required" and target_scope == "non_private":
            if actor != "principal" or not req.confirm_downgrade:
                raise BoardForbiddenError(
                    f"Downgrading {card_short} from private_required to non_private requires "
                    "Principal confirmation (actor='principal' and confirm_downgrade=true)"
                )

        try:
            if req.stage_routes is not None:
                target_routes = req.stage_routes.enforce_privacy_scope(target_scope)
            elif target_scope != old_scope:
                target_routes = default_stage_routes(
                    target_scope,
                    cloud_runner=self._cfg.board.default_cloud_runner,
                )
            else:
                target_routes = _card_stage_routes(
                    row,
                    default_cloud_runner=self._cfg.board.default_cloud_runner,
                ).enforce_privacy_scope(target_scope)
        except ValueError as exc:
            raise BoardError(str(exc), status_code=422) from exc

        updates: dict[str, Any] = {
            "status": "backlog",
            "privacy_scope": target_scope,
            "stage_routes": target_routes.model_dump(mode="json"),
            "last_error": None,
        }
        if req.priority is not None:
            updates["priority"] = int(req.priority)

        spec_row = dict(row)
        promote_redacted_categories: list[str] = []
        if should_redact_card(target_scope, target_routes):
            redacted = redact_card_fields(
                privacy_scope=target_scope,
                stage_routes=target_routes,
                title=str(row.get("title") or ""),
                description=str(row.get("description") or ""),
                repo_path=row.get("repo_path"),
                metadata=dict(row.get("metadata") or {}),
            )
            if redacted.redacted:
                if redacted.title is not None:
                    updates["title"] = redacted.title.strip()
                    spec_row["title"] = updates["title"]
                if redacted.description is not None:
                    updates["description"] = redacted.description.strip()
                    spec_row["description"] = updates["description"]
                if redacted.repo_path != row.get("repo_path"):
                    updates["repo_path"] = redacted.repo_path
                    spec_row["repo_path"] = redacted.repo_path
                if redacted.metadata is not None:
                    updates["metadata"] = redacted.metadata
                    spec_row["metadata"] = redacted.metadata
                promote_redacted_categories = list(redacted.categories)

        if target_scope != old_scope:
            self._copy_card_spec_for_scope_change(
                spec_row,
                from_scope=old_scope,
                to_scope=target_scope,
                stage_routes=target_routes,
            )

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        promote_payload: dict[str, Any] = {
            "from_privacy_scope": old_scope,
            "to_privacy_scope": target_scope,
            "stage_routes": target_routes.model_dump(mode="json"),
            "priority": updated["priority"],
        }
        if promote_redacted_categories:
            promote_payload["redacted_categories"] = promote_redacted_categories
        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_promoted",
            payload=promote_payload,
        )
        await self._settle_board_gate_informs(card_id, gates=("idea_promote",), actor=actor)
        self._publish(
            {
                "action": "promoted",
                "card_id": card_id,
                "status": "backlog",
                "privacy_scope": target_scope,
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def approve_plan(
        self,
        handle_or_id: str,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row["status"] != "planned":
            raise BoardConflictError(
                f"Card {card_short} must be in 'planned' to approve plan (currently {row['status']!r})"
            )
        if not row.get("plan_id"):
            raise BoardConflictError(f"Card {card_short} has no plan_id to approve")

        if bool(row.get("plan_approved")):
            return serialize_board_card(row)

        updated = await self._db.update_board_card(
            card_id,
            {
                "plan_approved": True,
                "last_error": None,
            },
        )
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="plan_approved",
            stage="plan",
            payload={"plan_id": updated.get("plan_id")},
        )
        await self._settle_board_gate_informs(card_id, gates=("plan_approval",), actor=actor)
        self._publish(
            {
                "action": "plan_approved",
                "card_id": card_id,
                "status": updated["status"],
                "privacy_scope": updated["privacy_scope"],
            }
        )
        await append_timeline_fold(
            self._db,
            self._event_bus,
            kind="action_resolution",
            content=f"✓ PLAN APPROVED {card_short} · {updated.get('title', '')} — queued for build",
            source_channel=surface_from_resolved_by(actor),
            ref_entity_id=card_id,
            meta={
                "entity_kind": "board_plan",
                "action": "approve_plan",
                "card_id": card_id,
                "short_id": card_short,
                "title": updated.get("title", ""),
                "actor": actor,
            },
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def _stamp_review_outcome(
        self,
        row: dict[str, Any],
        outcome: BoardPrincipalOutcome,
    ) -> None:
        """Stamp principal_outcome on the card's latest evidence pack when leaving 'review'."""
        if str(row.get("status") or "") != "review":
            return
        stamp_fn = getattr(self._db, "stamp_board_evidence_pack_outcome", None)
        if not callable(stamp_fn):
            return
        card_id = str(row["id"])
        pack_id = str(row.get("latest_evidence_id") or "").strip() or None
        try:
            await stamp_fn(card_id, principal_outcome=outcome, pack_id=pack_id)
        except Exception:
            log.warning(
                "Could not stamp principal_outcome=%s for card %s",
                outcome,
                card_id,
                exc_info=True,
            )

    async def ship_card(
        self,
        handle_or_id: str,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row["status"] != "review":
            raise BoardConflictError(
                f"Card {card_short} must be in 'review' to ship (currently {row['status']!r})"
            )

        approval_id = new_approval_id()
        updated = await self._db.update_board_card(
            card_id,
            {
                "status": "approved_to_ship",
                "approval_id": approval_id,
                "last_error": None,
            },
        )
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._stamp_review_outcome(row, "shipped")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="approved_to_ship",
            stage="ship",
            payload={
                "approval_id": approval_id,
                "build_commit_sha": updated.get("build_commit_sha"),
            },
        )
        await self._settle_board_gate_informs(
            card_id, gates=("review_ship", "plan_approval"), actor=actor
        )
        self._publish(
            {
                "action": "approved_to_ship",
                "card_id": card_id,
                "status": "approved_to_ship",
                "privacy_scope": updated["privacy_scope"],
                "approval_id": approval_id,
            }
        )
        await append_timeline_fold(
            self._db,
            self._event_bus,
            kind="action_resolution",
            content=f"🚀 SHIP APPROVED {card_short} · {updated.get('title', '')}",
            source_channel=surface_from_resolved_by(actor),
            ref_entity_id=card_id,
            meta={
                "entity_kind": "board_review",
                "action": "ship_card",
                "card_id": card_id,
                "short_id": card_short,
                "title": updated.get("title", ""),
                "approval_id": approval_id,
                "actor": actor,
            },
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def request_changes(
        self,
        handle_or_id: str,
        req: BoardRequestChangesRequest,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        """Structured Principal revision/extension/rewind loop on ``planned``, ``review``, or ``approved_to_ship``."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        current_status = str(row["status"])
        if current_status not in ("review", "planned", "approved_to_ship"):
            raise BoardConflictError(
                f"Card {card_short} must be in 'planned', 'review', or 'approved_to_ship' "
                f"to request changes (currently {current_status!r})"
            )

        prev_dag, prev_run_id, aborted_run, abort_err = await self._stop_active_dagu_run(
            row,
            card_short=card_short,
            context_label="request_changes",
        )

        revisions = parse_revisions_json(row.get("revisions_json"))
        next_revision_no = max(int(row.get("revision_count") or 0), len(revisions)) + 1

        target_stage: Literal["plan", "build"]
        next_status: str
        next_plan_approved: bool
        replan_mode: Literal["fresh", "extend"] | None = None

        if current_status == "planned":
            target_stage = "plan"
            next_status = "backlog"
            next_plan_approved = False
            if req.kind == "replan":
                replan_mode = req.mode or "fresh"
        elif req.kind == "adjust":
            target_stage = "build"
            next_status = "planned"
            next_plan_approved = True
        elif req.kind == "extend":
            replan_mode = "extend"
            if req.skip_replan:
                target_stage = "build"
                next_status = "planned"
                next_plan_approved = True
            else:
                target_stage = "plan"
                next_status = "backlog"
                next_plan_approved = False
        else:
            # req.kind == "replan"
            target_stage = "plan"
            next_status = "backlog"
            next_plan_approved = False
            replan_mode = req.mode or "fresh"

        cleanup_info: dict[str, Any] | None = None
        if replan_mode == "fresh":
            cleanup_info = await self._cleanup_card_resources(
                row,
                remove_work_root=True,
                purge_message_refs=False,
            )

        effective_feedback = req.feedback
        card_scope = _card_privacy_scope(row)
        card_routes = _card_stage_routes(
            row, default_cloud_runner=self._cfg.board.default_cloud_runner
        )
        if should_redact_card(card_scope, card_routes):
            effective_feedback = redact_text(req.feedback).text

        entry = BoardRevisionEntry(
            revision_no=next_revision_no,
            kind=req.kind,
            feedback=effective_feedback,
            target_stage=target_stage,
            requested_by=actor,
            base_commit_sha=(
                None
                if replan_mode == "fresh"
                else (row.get("build_commit_sha") or row.get("base_commit_sha"))
            ),
            created_at=_iso_utc_now(),
        )
        entry_dict = entry.model_dump(mode="json")
        revisions.append(entry_dict)

        meta = dict(row.get("metadata") or {})
        history = list(meta.get("feedback_history") or [])
        history.append(
            {
                "actor": actor,
                "kind": req.kind,
                "mode": replan_mode,
                "revision_no": next_revision_no,
                "feedback": effective_feedback,
                "from_status": current_status,
            }
        )
        meta["latest_feedback"] = effective_feedback
        meta["latest_revision"] = entry_dict
        meta["feedback_history"] = history[-20:]
        if replan_mode is not None:
            meta["replan_mode"] = replan_mode

        updates: dict[str, Any] = {
            "status": next_status,
            "plan_approved": next_plan_approved,
            "approval_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "stage_started_at": None,
            "attempt_count": 0,
            "infra_retry_count": 0,
            "backoff_until": None,
            "revision_count": next_revision_no,
            "revisions_json": revisions,
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": meta,
        }
        if replan_mode == "fresh":
            updates.update(
                {
                    "plan_id": None,
                    "worktree_path": None,
                    "branch_name": None,
                    "base_commit_sha": None,
                    "plan_base_commit_sha": None,
                    "build_commit_sha": None,
                    "latest_evidence_id": None,
                }
            )

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        if current_status == "review":
            outcome_map: dict[str, BoardPrincipalOutcome] = {
                "adjust": "adjusted",
                "extend": "extended",
                "replan": "replanned",
            }
            await self._stamp_review_outcome(row, outcome_map[req.kind])

        event_payload: dict[str, Any] = {
            "kind": req.kind,
            "mode": replan_mode,
            "from_status": current_status,
            "revision_no": next_revision_no,
            "target_stage": target_stage,
            "skip_replan": bool(req.skip_replan),
            "to_status": next_status,
            "feedback": effective_feedback,
        }
        if prev_dag and prev_run_id:
            event_payload["cancelled_dagu_dag"] = prev_dag
            event_payload["cancelled_dagu_run_id"] = prev_run_id
            event_payload["aborted_dagu_run"] = aborted_run
            if abort_err:
                event_payload["abort_error"] = abort_err
        if cleanup_info is not None:
            event_payload["cleanup"] = cleanup_info

        await self._record_event(
            card_id,
            actor=actor,
            event_type="changes_requested",
            stage=target_stage,
            payload=event_payload,
        )
        await self._settle_board_gate_informs(
            card_id, gates=("plan_approval", "review_ship"), actor=actor
        )
        self._publish(
            {
                "action": "changes_requested",
                "card_id": card_id,
                "kind": req.kind,
                "mode": replan_mode,
                "revision_count": next_revision_no,
                "status": next_status,
                "privacy_scope": updated["privacy_scope"],
            }
        )
        entity_kind = "board_plan" if current_status == "planned" else "board_review"
        await append_timeline_fold(
            self._db,
            self._event_bus,
            kind="action_resolution",
            content=(
                f"🔁 CHANGES REQUESTED {card_short} ({req.kind}) · "
                f"{updated.get('title', '')} — {req.feedback[:120]}"
            ),
            source_channel=surface_from_resolved_by(actor),
            ref_entity_id=card_id,
            meta={
                "entity_kind": entity_kind,
                "action": "request_changes",
                "revision_kind": req.kind,
                "replan_mode": replan_mode,
                "card_id": card_id,
                "short_id": card_short,
                "title": updated.get("title", ""),
                "feedback": req.feedback,
                "actor": actor,
            },
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def replan_card(
        self,
        handle_or_id: str,
        req: BoardReplanRequest | None = None,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        """Rewind a ``planned``, ``review``, or ``approved_to_ship`` card back to planning.

        Supports explicit ``mode="fresh"`` (synchronously runs ``_cleanup_card_resources()``,
        deleting old worktree & ``board/<id>`` branch and restarting cleanly from ``main``)
        vs. ``mode="extend"`` (preserves existing diff/worktree as base and plans additions on top)
        plus an optional ``note``.
        """
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        current_status = str(row["status"])
        if current_status not in ("review", "planned", "approved_to_ship"):
            raise BoardConflictError(
                f"Card {card_short} must be in 'review', 'planned', or 'approved_to_ship' "
                f"to replan (currently {current_status!r})"
            )

        eff_req = req or BoardReplanRequest(mode="fresh")
        mode = eff_req.mode
        prev_dag, prev_run_id, aborted_run, abort_err = await self._stop_active_dagu_run(
            row,
            card_short=card_short,
            context_label=f"replan:{mode}",
        )

        cleanup_info: dict[str, Any] | None = None
        if mode == "fresh":
            cleanup_info = await self._cleanup_card_resources(
                row,
                remove_work_root=True,
                purge_message_refs=False,
            )

        card_scope = _card_privacy_scope(row)
        card_routes = _card_stage_routes(
            row, default_cloud_runner=self._cfg.board.default_cloud_runner
        )
        effective_note = eff_req.note
        if effective_note and should_redact_card(card_scope, card_routes):
            effective_note = redact_text(effective_note).text

        meta = dict(row.get("metadata") or {})
        meta["replan_mode"] = mode
        revisions = parse_revisions_json(row.get("revisions_json"))
        next_revision_no = max(int(row.get("revision_count") or 0), len(revisions))
        rev_updates: dict[str, Any] = {}

        if effective_note or mode == "extend":
            next_revision_no += 1
            rev_kind: Literal["extend", "replan"] = "extend" if mode == "extend" else "replan"
            rev_feedback = effective_note or "Extend on existing branch"
            entry = BoardRevisionEntry(
                revision_no=next_revision_no,
                kind=rev_kind,
                feedback=rev_feedback,
                target_stage="plan",
                requested_by=actor,
                base_commit_sha=(
                    None
                    if mode == "fresh"
                    else (row.get("build_commit_sha") or row.get("base_commit_sha"))
                ),
                created_at=_iso_utc_now(),
            )
            entry_dict = entry.model_dump(mode="json")
            revisions.append(entry_dict)
            history = list(meta.get("feedback_history") or [])
            history.append(
                {
                    "actor": actor,
                    "kind": rev_kind,
                    "mode": mode,
                    "revision_no": next_revision_no,
                    "feedback": rev_feedback,
                    "from_status": current_status,
                }
            )
            meta["latest_feedback"] = rev_feedback
            meta["latest_revision"] = entry_dict
            meta["feedback_history"] = history[-20:]
            rev_updates["revision_count"] = next_revision_no
            rev_updates["revisions_json"] = revisions

        updates: dict[str, Any] = {
            "status": "backlog",
            "plan_approved": False,
            "approval_id": None,
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "stage_started_at": None,
            "attempt_count": 0,
            "infra_retry_count": 0,
            "backoff_until": None,
            "last_error": None,
            "error_class": None,
            "error_detail": "",
            "metadata": meta,
            **rev_updates,
        }
        if mode == "fresh":
            updates.update(
                {
                    "plan_id": None,
                    "worktree_path": None,
                    "branch_name": None,
                    "base_commit_sha": None,
                    "plan_base_commit_sha": None,
                    "build_commit_sha": None,
                    "latest_evidence_id": None,
                }
            )

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._stamp_review_outcome(row, "extended" if mode == "extend" else "replanned")

        event_payload: dict[str, Any] = {
            "from_status": current_status,
            "mode": mode,
        }
        if effective_note:
            event_payload["note"] = effective_note
        if prev_dag and prev_run_id:
            event_payload["cancelled_dagu_dag"] = prev_dag
            event_payload["cancelled_dagu_run_id"] = prev_run_id
            event_payload["aborted_dagu_run"] = aborted_run
            if abort_err:
                event_payload["abort_error"] = abort_err
        if cleanup_info is not None:
            event_payload["cleanup"] = cleanup_info

        await self._record_event(
            card_id,
            actor=actor,
            event_type="replan_requested",
            stage="plan",
            payload=event_payload,
        )
        await self._settle_board_gate_informs(
            card_id, gates=("plan_approval", "review_ship", "blocked"), actor=actor
        )
        self._publish(
            {
                "action": "replan",
                "mode": mode,
                "card_id": card_id,
                "status": "backlog",
                "privacy_scope": updated["privacy_scope"],
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def park_card(
        self,
        handle_or_id: str,
        req: BoardParkRequest,
        *,
        actor: str = "principal",
        stop_active_run: bool = True,
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row["status"] == "done":
            raise BoardConflictError(f"Card {card_short} is already 'done' and cannot be parked")

        prev_dag = str(row.get("active_dagu_dag") or "").strip()
        prev_run_id = str(row.get("active_dagu_run_id") or "").strip()

        resume_status = _resume_status_for(str(row["status"]), row.get("resume_status"))
        updated = await self._db.update_board_card(
            card_id,
            {
                "status": "parked",
                "park_reason": req.reason,
                "resume_status": resume_status,
                "active_dagu_run_id": None,
                "active_dagu_dag": None,
            },
        )
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._stamp_review_outcome(row, "parked")

        aborted_dagu_run = False
        abort_error: str | None = None
        if stop_active_run and prev_dag and prev_run_id and self._workflows is not None:
            stop_fn = getattr(self._workflows, "stop_dag_run", None)
            if callable(stop_fn):
                try:
                    aborted_dagu_run = bool(await stop_fn(prev_dag, prev_run_id))
                except Exception as exc:
                    abort_error = str(exc)[:300]
                    log.warning(
                        "Failed to stop active Dagu run %s/%s while parking %s: %s",
                        prev_dag,
                        prev_run_id,
                        card_short,
                        exc,
                    )

        event_payload: dict[str, Any] = {
            "from_status": row["status"],
            "reason": req.reason,
            "resume_status": resume_status,
        }
        if req.note:
            event_payload["note"] = req.note
        if prev_dag and prev_run_id:
            event_payload["previous_dagu_dag"] = prev_dag
            event_payload["previous_dagu_run_id"] = prev_run_id
            event_payload["aborted_dagu_run"] = aborted_dagu_run
            if abort_error:
                event_payload["abort_error"] = abort_error

        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_parked",
            payload=event_payload,
        )
        await self._settle_board_gate_informs(card_id, actor=actor)
        self._publish(
            {
                "action": "parked",
                "card_id": card_id,
                "status": "parked",
                "park_reason": req.reason,
                "privacy_scope": updated["privacy_scope"],
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def resume_card(
        self,
        handle_or_id: str,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row["status"] != "parked":
            raise BoardConflictError(
                f"Card {card_short} is not parked (currently {row['status']!r})"
            )

        target_status = row.get("resume_status") or "backlog"
        updated = await self._db.update_board_card(
            card_id,
            {
                "status": target_status,
                "park_reason": None,
                "resume_status": None,
                "last_error": None,
                "error_class": None,
                "error_detail": "",
                "attempt_count": 0,
                "infra_retry_count": 0,
                "backoff_until": None,
                "stage_started_at": None,
            },
        )
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_resumed",
            payload={"to_status": target_status},
        )
        await self._settle_board_gate_informs(card_id, gates=("blocked",), actor=actor)
        self._publish(
            {
                "action": "resumed",
                "card_id": card_id,
                "status": target_status,
                "privacy_scope": updated["privacy_scope"],
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def update_privacy_scope(
        self,
        handle_or_id: str,
        req: BoardPrivacyScopeUpdateRequest,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        """Update card privacy_scope and per-stage routing with downgrade confirmation guard."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row.get("active_dagu_run_id"):
            raise BoardConflictError(
                f"Cannot change privacy_scope on {card_short} while stage run "
                f"{row['active_dagu_run_id']} is active"
            )

        old_scope = _card_privacy_scope(row)
        new_scope = req.privacy_scope

        if old_scope == "private_required" and new_scope == "non_private":
            if actor != "principal" or not req.confirm_downgrade:
                raise BoardForbiddenError(
                    f"Downgrading {card_short} from private_required to non_private requires "
                    "Principal confirmation (actor='principal' and confirm_downgrade=true)"
                )

        try:
            if req.stage_routes is not None:
                new_routes = req.stage_routes.enforce_privacy_scope(new_scope)
            elif new_scope != old_scope:
                new_routes = default_stage_routes(
                    new_scope,
                    cloud_runner=self._cfg.board.default_cloud_runner,
                )
            else:
                new_routes = _card_stage_routes(
                    row,
                    default_cloud_runner=self._cfg.board.default_cloud_runner,
                ).enforce_privacy_scope(new_scope)
        except ValueError as exc:
            raise BoardError(str(exc), status_code=422) from exc

        updates: dict[str, Any] = {
            "privacy_scope": new_scope,
            "stage_routes": new_routes.model_dump(mode="json"),
        }
        spec_row = dict(row)
        scope_redacted_categories: list[str] = []
        if should_redact_card(new_scope, new_routes):
            redacted = redact_card_fields(
                privacy_scope=new_scope,
                stage_routes=new_routes,
                title=str(row.get("title") or ""),
                description=str(row.get("description") or ""),
                repo_path=row.get("repo_path"),
                metadata=dict(row.get("metadata") or {}),
            )
            if redacted.redacted:
                if redacted.title is not None:
                    updates["title"] = redacted.title.strip()
                    spec_row["title"] = updates["title"]
                if redacted.description is not None:
                    updates["description"] = redacted.description.strip()
                    spec_row["description"] = updates["description"]
                if redacted.repo_path != row.get("repo_path"):
                    updates["repo_path"] = redacted.repo_path
                    spec_row["repo_path"] = redacted.repo_path
                if redacted.metadata is not None:
                    updates["metadata"] = redacted.metadata
                    spec_row["metadata"] = redacted.metadata
                scope_redacted_categories = list(redacted.categories)

        if new_scope != old_scope:
            self._copy_card_spec_for_scope_change(
                spec_row,
                from_scope=old_scope,
                to_scope=new_scope,
                stage_routes=new_routes,
            )
            await self._cleanup_card_resources(
                row,
                scope_override=old_scope,
                remove_work_root=True,
                purge_message_refs=False,
            )
            # Clear worktree/branch tied to the previous sandbox mount namespace
            updates["worktree_path"] = None
            updates["branch_name"] = None

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        scope_event_payload: dict[str, Any] = {
            "from_privacy_scope": old_scope,
            "to_privacy_scope": new_scope,
            "stage_routes": new_routes.model_dump(mode="json"),
            "confirm_downgrade": bool(req.confirm_downgrade),
        }
        if scope_redacted_categories:
            scope_event_payload["redacted_categories"] = scope_redacted_categories
        await self._record_event(
            card_id,
            actor=actor,
            event_type="privacy_scope_changed",
            payload=scope_event_payload,
        )
        self._publish(
            {
                "action": "privacy_scope_changed",
                "card_id": card_id,
                "status": updated["status"],
                "privacy_scope": new_scope,
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def merge_cards(
        self,
        source_handle_or_id: str,
        target_handle_or_id: str,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        """Atomically merge ``source`` into ``target`` within the same non-active lane.

        Hard-refuses ``private_required -> non_private`` merges, cross-lane merges,
        non-mergeable statuses, self-merges, and active Dagu runs with HTTP 409 Conflict.
        All invariants are re-validated under deterministic ``FOR UPDATE`` row locks.
        """
        source = await self._resolve_card_row(source_handle_or_id)
        target = await self._resolve_card_row(target_handle_or_id)
        source_id = str(source["id"])
        target_id = str(target["id"])

        atomic_fn = getattr(self._db, "merge_board_cards_atomic", None)
        if callable(atomic_fn):
            try:
                updated = await atomic_fn(
                    source_id=source_id,
                    target_id=target_id,
                    actor=actor,
                )
            except BoardMergeConflictError as exc:
                raise BoardConflictError(str(exc)) from exc
            if updated is None:
                raise BoardNotFoundError(f"Work Board card not found: {target_id}")
        else:
            try:
                target_updates, event_payload = validate_and_compute_board_merge(source, target)
            except BoardMergeConflictError as exc:
                raise BoardConflictError(str(exc)) from exc
            merged_scope = _card_privacy_scope(target)
            merged_routes = _card_stage_routes(
                target, default_cloud_runner=self._cfg.board.default_cloud_runner
            )
            if should_redact_card(merged_scope, merged_routes):
                redacted_merge = redact_card_fields(
                    privacy_scope=merged_scope,
                    stage_routes=merged_routes,
                    description=str(target_updates.get("description") or ""),
                )
                if redacted_merge.redacted and redacted_merge.description is not None:
                    target_updates["description"] = redacted_merge.description.strip()
                    event_payload["redacted_categories"] = list(redacted_merge.categories)
            updated = await self._db.update_board_card(target_id, target_updates)
            if updated is None:
                raise BoardNotFoundError(f"Work Board card not found: {target_id}")
            await self._record_event(
                target_id,
                actor=actor,
                event_type="card_merged",
                payload=event_payload,
            )
            await self._db.delete_board_card(source_id)

        # Ensure write-boundary redaction also covers atomic DB merges on non-private/hybrid cards.
        post_scope = _card_privacy_scope(updated)
        post_routes = _card_stage_routes(
            updated, default_cloud_runner=self._cfg.board.default_cloud_runner
        )
        if should_redact_card(post_scope, post_routes):
            post_redacted = redact_card_fields(
                privacy_scope=post_scope,
                stage_routes=post_routes,
                title=str(updated.get("title") or ""),
                description=str(updated.get("description") or ""),
                repo_path=updated.get("repo_path"),
                metadata=dict(updated.get("metadata") or {}),
            )
            if post_redacted.redacted:
                redacted_updates: dict[str, Any] = {}
                if post_redacted.title is not None and post_redacted.title.strip() != updated.get(
                    "title"
                ):
                    redacted_updates["title"] = post_redacted.title.strip()
                if (
                    post_redacted.description is not None
                    and post_redacted.description.strip() != updated.get("description")
                ):
                    redacted_updates["description"] = post_redacted.description.strip()
                if post_redacted.repo_path != updated.get("repo_path"):
                    redacted_updates["repo_path"] = post_redacted.repo_path
                if post_redacted.metadata is not None and post_redacted.metadata != dict(
                    updated.get("metadata") or {}
                ):
                    redacted_updates["metadata"] = post_redacted.metadata
                if redacted_updates:
                    scrubbed = await self._db.update_board_card(target_id, redacted_updates)
                    if scrubbed is not None:
                        updated = scrubbed
                    await self._record_event(
                        target_id,
                        actor=actor,
                        event_type="work_redacted",
                        payload={
                            "source_id": source_id,
                            "redacted_categories": list(post_redacted.categories),
                        },
                    )

        await self._cleanup_card_resources(source)
        await self._settle_board_gate_informs(source_id, actor=actor)
        self._publish(
            {
                "action": "merged",
                "card_id": target_id,
                "source_id": source_id,
                "status": updated["status"],
                "privacy_scope": updated["privacy_scope"],
            }
        )
        return serialize_board_card(updated)

    async def verify_card_applicable(
        self,
        handle_or_id: str,
        req: BoardVerifyApplicableRequest | None = None,
        *,
        actor: str = "principal",
        recent_done_cards: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Run Seam 3 Verify Still Applicable gate (0-LLM pre-check -> read-only verifier -> locked auto-decision)."""
        eff_req = req or BoardVerifyApplicableRequest()
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        current_status = str(row["status"])
        if row.get("active_dagu_run_id"):
            raise BoardConflictError(
                f"Cannot verify applicability of {card_short} while run "
                f"{row['active_dagu_run_id']} is active"
            )
        if current_status in ("done", "shipping"):
            raise BoardConflictError(
                f"Card {card_short} is in terminal/shipping status {current_status!r}"
            )

        scope = _card_privacy_scope(row)
        routes = _card_stage_routes(row, default_cloud_runner=self._cfg.board.default_cloud_runner)
        work_root = self.resolve_work_root(scope, card_id)
        meta = dict(row.get("metadata") or {})

        plan_doc: dict[str, Any] | None = None
        if row.get("plan_id") or meta.get("plan_path"):
            try:
                _, plan_doc = _load_plan_artifact(
                    work_root,
                    raw_plan_path=str(meta.get("plan_path") or "").strip() or None,
                    plan_id=str(row.get("plan_id") or "").strip() or None,
                )
            except BoardError:
                plan_doc = None

        done_cards = (
            recent_done_cards
            if recent_done_cards is not None
            else await self._db.list_board_cards(status="done", limit=50)
        )

        # Step 1: Deterministic 0-LLM pre-check
        precheck = await asyncio.to_thread(
            _run_deterministic_applicability_precheck_sync,
            row,
            recent_done_cards=done_cards,
            plan_doc=plan_doc,
        )
        head_sha = precheck.get("head_commit_sha")
        checked_at_dt = datetime.now(timezone.utc)
        checked_at_iso = checked_at_dt.isoformat().replace("+00:00", "Z")

        # Step 2: Read-only verifier (skipped on 0-LLM unchanged fast-path unless force_llm=True)
        llm_invoked = False
        if not eff_req.force_llm and not precheck.get("needs_llm_verify", True):
            verdict_status: Literal["valid", "partially_valid", "obsolete"] = "valid"
            verdict_conf: ValidityConfidence = "high"
            still_valid_summary = ""
            evidence_refs = (
                [f"HEAD:{head_sha[:12]}"] if isinstance(head_sha, str) and head_sha else []
            )
            reasoning = "Deterministic 0-LLM pre-check: repository HEAD unchanged, referenced paths intact, no overlapping done cards."
            verdict_model = "deterministic-precheck"
            verdict_duration_ms = 0
            outcome: ApplicabilityOutcome = "skipped_precheck_unchanged"
        else:
            llm_invoked = True
            repo_raw = str(row.get("repo_path") or "").strip()
            repo_dir = Path(repo_raw).expanduser() if repo_raw else None
            if self._decision_engine is not None and callable(
                getattr(self._decision_engine, "evaluate_applicability", None)
            ):
                eval_res = await self._decision_engine.evaluate_applicability(
                    row,
                    precheck=precheck,
                    repo_path=repo_dir,
                )
                verdict_status = eval_res.status
                verdict_conf = eval_res.confidence
                still_valid_summary = str(eval_res.still_valid_summary or "").strip()
                evidence_refs = [str(r) for r in (eval_res.evidence_refs or [])]
                reasoning = str(eval_res.reasoning or "").strip()
                verdict_model = str(eval_res.model or "")
                verdict_duration_ms = int(eval_res.duration_ms or 0)
            else:
                verdict_status = "valid"
                verdict_conf = "low"
                still_valid_summary = ""
                evidence_refs = []
                reasoning = (
                    "DecisionEngine not configured for applicability verification (fail-closed)."
                )
                verdict_model = "unconfigured"
                verdict_duration_ms = 0

            # Step 3: Locked auto-decision outcomes with hard high-risk safety floor
            risk_level = str(row.get("risk_level") or "low").strip().lower()
            if verdict_status == "valid" and verdict_conf == "high":
                outcome = "kept_valid"
            elif verdict_status == "obsolete" and verdict_conf == "high" and risk_level != "high":
                outcome = "auto_archived_obsolete"
            elif (
                verdict_status == "partially_valid"
                and verdict_conf == "high"
                and risk_level != "high"
                and bool(still_valid_summary)
            ):
                outcome = "auto_rewritten_partial"
            else:
                outcome = "parked_needs_principal"

        applicability_model = ApplicabilityVerdict(
            status=verdict_status,
            confidence=verdict_conf,
            still_valid_summary=still_valid_summary,
            evidence_refs=evidence_refs,
            reasoning=reasoning,
            model=verdict_model,
            duration_ms=verdict_duration_ms,
            checked_at=checked_at_iso,
            head_commit_sha=str(head_sha) if head_sha else None,
            precheck=precheck,
            outcome=outcome,
        )
        applicability_dict = applicability_model.model_dump(mode="json")

        if eff_req.dry_run:
            return {
                "ok": True,
                "dry_run": True,
                "llm_invoked": llm_invoked,
                "outcome": outcome,
                "applicability": applicability_dict,
                "card": serialize_board_card(row),
            }

        evidence_summary = ", ".join(evidence_refs[:8]) if evidence_refs else "none cited"
        updates: dict[str, Any] = {
            "applicability_json": applicability_dict,
            "applicability_checked_at": checked_at_dt,
        }
        if head_sha and not row.get("plan_base_commit_sha"):
            updates["plan_base_commit_sha"] = str(head_sha)

        if outcome == "auto_archived_obsolete":
            resume_st = _resume_status_for(current_status, row.get("resume_status"))
            meta["applicability_note"] = (
                f"Auto-archived obsolete ({checked_at_iso}, high confidence): "
                f"{reasoning or 'Superseded by current codebase.'} [evidence: {evidence_summary}]"
            )
            updates["status"] = "parked"
            updates["park_reason"] = "obsolete"
            updates["resume_status"] = resume_st
            updates["metadata"] = meta
        elif outcome == "auto_rewritten_partial":
            meta["previous_description"] = str(row.get("description") or "")
            verification_note = (
                f"\n\n### Applicability Verification ({checked_at_iso})\n"
                f"- Status: `partially_valid` (`high` confidence)\n"
                f"- Evidence: {evidence_summary}"
            )
            rewritten_desc = f"{still_valid_summary}{verification_note}".strip()
            if should_redact_card(scope, routes):
                rewritten_desc = redact_text(rewritten_desc).text.strip()
            meta["applicability_note"] = (
                f"Auto-rewritten partial scope ({checked_at_iso}): evidence={evidence_summary}"
            )
            updates["description"] = rewritten_desc
            updates["metadata"] = meta
        elif outcome == "parked_needs_principal":
            resume_st = _resume_status_for(current_status, row.get("resume_status"))
            risk_note = (
                " (high-risk safety floor)"
                if str(row.get("risk_level") or "low").strip().lower() == "high"
                else ""
            )
            meta["applicability_note"] = (
                f"Applicability check requires Principal decision ({checked_at_iso}{risk_note}): "
                f"status={verdict_status}, confidence={verdict_conf}. "
                f"{reasoning} [evidence: {evidence_summary}]"
            ).strip()
            updates["status"] = "parked"
            updates["park_reason"] = "paused-in-review"
            updates["resume_status"] = resume_st
            updates["metadata"] = meta
        else:
            meta["applicability_note"] = (
                f"Verified still valid ({checked_at_iso}, {outcome}): {reasoning}"
            )
            updates["metadata"] = meta

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_applicability_verified",
            payload={
                "status": verdict_status,
                "confidence": verdict_conf,
                "outcome": outcome,
                "llm_invoked": llm_invoked,
                "evidence_refs": evidence_refs[:10],
                "head_commit_sha": head_sha,
            },
        )
        self._publish(
            {
                "action": "applicability_verified",
                "card_id": card_id,
                "status": updated["status"],
                "park_reason": updated.get("park_reason"),
                "outcome": outcome,
                "applicability_status": verdict_status,
            }
        )
        return {
            "ok": True,
            "dry_run": False,
            "llm_invoked": llm_invoked,
            "outcome": outcome,
            "applicability": applicability_dict,
            "card": serialize_board_card(updated),
        }

    async def verify_all_cards(
        self,
        req: BoardVerifyAllRequest | None = None,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        """Run Verify Still Applicable across open cards (default: ideas & backlog)."""
        eff_req = req or BoardVerifyAllRequest()
        done_cards = await self._db.list_board_cards(status="done", limit=50)
        targets: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for status_name in eff_req.statuses:
            rows = await self._db.list_board_cards(
                status=status_name,
                privacy_scope=eff_req.privacy_scope,
                limit=eff_req.limit,
            )
            for r in rows:
                cid = str(r["id"])
                if cid in seen_ids or r.get("active_dagu_run_id") is not None:
                    continue
                seen_ids.add(cid)
                targets.append(r)
                if len(targets) >= eff_req.limit:
                    break
            if len(targets) >= eff_req.limit:
                break

        counts: dict[str, int] = {
            "kept_valid": 0,
            "skipped_precheck_unchanged": 0,
            "auto_rewritten_partial": 0,
            "auto_archived_obsolete": 0,
            "parked_needs_principal": 0,
        }
        surviving_ids: list[str] = []
        archived_ids: list[str] = []
        parked_ids: list[str] = []
        results: list[dict[str, Any]] = []

        single_req = BoardVerifyApplicableRequest(
            force_llm=eff_req.force_llm,
            dry_run=eff_req.dry_run,
        )
        for card_row in targets:
            cid = str(card_row["id"])
            res = await self.verify_card_applicable(
                cid,
                single_req,
                actor=actor,
                recent_done_cards=done_cards,
            )
            outcome = str(res["outcome"])
            counts[outcome] = counts.get(outcome, 0) + 1
            if outcome == "auto_archived_obsolete":
                archived_ids.append(cid)
            elif outcome == "parked_needs_principal":
                parked_ids.append(cid)
            else:
                surviving_ids.append(cid)
            results.append(
                {
                    "card_id": cid,
                    "short_id": short_handle(cid),
                    "outcome": outcome,
                    "llm_invoked": res["llm_invoked"],
                    "applicability": res["applicability"],
                    "status": res["card"]["status"],
                    "park_reason": res["card"].get("park_reason"),
                }
            )

        return {
            "ok": True,
            "dry_run": eff_req.dry_run,
            "checked": len(results),
            "counts": counts,
            "surviving_card_ids": surviving_ids,
            "archived_card_ids": archived_ids,
            "parked_card_ids": parked_ids,
            "results": results,
        }

    async def handle_dedup_ask_resolved(
        self,
        ask: dict[str, Any],
        *,
        actor: str = "principal",
    ) -> dict[str, Any] | None:
        """Execute atomic board merge when a ``source == 'board:dedup'`` ask is answered."""
        if str(ask.get("source") or "").strip() != "board:dedup":
            return None
        if str(ask.get("status") or "").strip().lower() != "answered":
            return None

        ask_id = str(ask.get("id") or "").strip()
        raw_meta = ask.get("metadata")
        if isinstance(raw_meta, str) and raw_meta.strip():
            try:
                raw_meta = json.loads(raw_meta)
            except json.JSONDecodeError:
                raw_meta = {}
        meta: dict[str, Any] = raw_meta if isinstance(raw_meta, dict) else {}
        source_id = str(meta.get("source_id") or "").strip()
        target_id = str(meta.get("target_id") or "").strip()
        if not source_id or not target_id:
            return {
                "ok": False,
                "action": "skipped",
                "ask_id": ask_id,
                "error": "Missing source_id/target_id",
            }

        raw_sel = ask.get("selected_options")
        if isinstance(raw_sel, str) and raw_sel.strip():
            try:
                raw_sel = json.loads(raw_sel)
            except json.JSONDecodeError:
                raw_sel = []
        selected = [
            str(o).strip().lower()
            for o in (raw_sel if isinstance(raw_sel, list) else [])
            if str(o).strip()
        ]
        answer_str = str(ask.get("answer") or "").strip().lower()
        raw_form = ask.get("form_answers")
        if isinstance(raw_form, str) and raw_form.strip():
            try:
                raw_form = json.loads(raw_form)
            except json.JSONDecodeError:
                raw_form = {}
        form_answers: dict[str, Any] = raw_form if isinstance(raw_form, dict) else {}
        combined = " ".join([*selected, answer_str]).strip()

        if any(tok in combined for tok in ("dismiss", "keep both", "cancel", "reject", "no")):
            return {
                "ok": True,
                "action": "dismissed",
                "ask_id": ask_id,
                "source_id": source_id,
                "target_id": target_id,
            }

        swapped = bool(form_answers.get("swap")) or ("swap" in combined)
        approved = swapped or any(tok in combined for tok in ("approve", "merge", "yes"))
        if not approved:
            return {
                "ok": True,
                "action": "ignored",
                "ask_id": ask_id,
                "source_id": source_id,
                "target_id": target_id,
            }

        effective_source = target_id if swapped else source_id
        effective_target = source_id if swapped else target_id

        try:
            merged_card = await self.merge_cards(
                effective_source,
                effective_target,
                actor=actor,
            )
        except BoardError as exc:
            log.warning(
                "board:dedup merge callback skipped for ask %s (%s -> %s, swap=%s): %s",
                ask_id,
                effective_source,
                effective_target,
                swapped,
                exc,
            )
            return {
                "ok": False,
                "action": "skipped",
                "ask_id": ask_id,
                "swapped": swapped,
                "source_id": effective_source,
                "target_id": effective_target,
                "error": str(exc),
            }

        await self._record_event(
            str(merged_card["id"]),
            actor=actor,
            event_type="dedup_ask_merged",
            payload={
                "ask_id": ask_id,
                "source_id": effective_source,
                "target_id": effective_target,
                "swapped": swapped,
            },
        )
        return {
            "ok": True,
            "action": "merged",
            "ask_id": ask_id,
            "swapped": swapped,
            "source_id": effective_source,
            "target_id": effective_target,
            "card": merged_card,
        }

    async def _load_ask_row(self, ask_id: str) -> dict[str, Any] | None:
        if self._asks is not None and callable(getattr(self._asks, "get_ask", None)):
            row = await self._asks.get_ask(ask_id)
            if isinstance(row, dict):
                return row
        get_ask_fn = getattr(self._db, "get_ask", None)
        if callable(get_ask_fn):
            row = await get_ask_fn(ask_id)
            if isinstance(row, dict):
                return row
        pool = getattr(self._db, "pool", None)
        if pool is not None and callable(getattr(pool, "fetchrow", None)):
            row = await pool.fetchrow("SELECT * FROM principal_asks WHERE id = $1", ask_id)
            if row is not None:
                return dict(row)
        return None

    def schedule_dedup_ask_resolution(self, ask_id: str) -> None:
        """Schedule background execution of a resolved ``board:dedup`` ask (idempotent per ask_id)."""
        clean_id = ask_id.strip()
        if not clean_id or clean_id in self._handled_dedup_asks:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._handled_dedup_asks.add(clean_id)
        if len(self._handled_dedup_asks) > 512:
            self._handled_dedup_asks.clear()
            self._handled_dedup_asks.add(clean_id)

        async def _run() -> None:
            ask = await self._load_ask_row(clean_id)
            if ask is None or str(ask.get("source") or "").strip() != "board:dedup":
                return
            resolved_by = str(ask.get("resolved_by") or "principal").strip()
            actor = "principal" if resolved_by else "principal"
            res = await self.handle_dedup_ask_resolved(ask, actor=actor)
            if (
                isinstance(res, dict)
                and res.get("action") == "merged"
                and resolved_by.lower().startswith(("messenger", "signal"))
                and self._channel is not None
            ):
                src_short = short_handle(str(res["source_id"]))
                tgt_short = short_handle(str(res["target_id"]))
                swap_tag = " (swapped)" if res.get("swapped") else ""
                try:
                    await self._channel.send_message(
                        f"🔀 **Merged**{swap_tag} · `{src_short}` → `{tgt_short}`",
                        text_mode="styled",
                    )
                except Exception:
                    log.debug("Failed to send Signal confirmation for dedup merge", exc_info=True)

        task = loop.create_task(_run(), name=f"board-dedup-{clean_id[:12]}")
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.warning("Board dedup ask callback task failed: %s", exc)

        task.add_done_callback(_done)

    async def get_card_plan(self, handle_or_id: str) -> dict[str, Any]:
        """Read the structured ``PL-*.json`` plan artifact with strict symlink-free containment."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        scope = _card_privacy_scope(row)
        work_root = self.resolve_work_root(scope, card_id)
        meta = dict(row.get("metadata") or {})
        plan_id = str(row.get("plan_id") or "").strip() or None
        plan_summary = str(meta.get("plan_summary") or "").strip()
        raw_plan_path = str(meta.get("plan_path") or "").strip() or None

        resolved_path_str, plan_doc = _load_plan_artifact(
            work_root,
            raw_plan_path=raw_plan_path,
            plan_id=plan_id,
        )
        if plan_doc is not None and not plan_summary:
            plan_summary = str(plan_doc.get("summary") or plan_doc.get("goal") or "").strip()

        return {
            "card_id": card_id,
            "plan_id": plan_id,
            "plan_path": resolved_path_str,
            "plan_summary": plan_summary,
            "plan": plan_doc,
        }

    async def list_card_artifacts(self, handle_or_id: str) -> list[dict[str, Any]]:
        """List validated, symlink-free artifacts under the card's work_root."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        scope = _card_privacy_scope(row)
        work_root = self.resolve_work_root(scope, card_id)
        if not work_root.exists() or work_root.is_symlink() or not work_root.is_dir():
            return []

        resolved_root = work_root.resolve()
        items: list[dict[str, Any]] = []

        def _collect_file(path: Path) -> None:
            if path.is_symlink() or not path.is_file():
                return
            try:
                resolved = path.resolve()
                if not resolved.is_relative_to(resolved_root):
                    return
                rel_posix = path.relative_to(work_root).as_posix()
                st = path.stat()
            except OSError:
                return
            mime, _ = mimetypes.guess_type(path.name)
            items.append(
                {
                    "name": rel_posix,
                    "kind": _artifact_kind_for(rel_posix),
                    "size_bytes": int(st.st_size),
                    "content_type": mime or "text/plain; charset=utf-8",
                    "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
                }
            )

        for entry in sorted(work_root.iterdir(), key=lambda p: p.name):
            if entry.is_symlink():
                continue
            if entry.is_file() and entry.suffix.lower() in _ALLOWED_TOP_LEVEL_ARTIFACT_EXTS:
                _collect_file(entry)
            elif entry.is_dir() and entry.name in _ALLOWED_ARTIFACT_SUBDIRS:
                stack = [entry]
                while stack:
                    cur = stack.pop()
                    for child in sorted(cur.iterdir(), key=lambda p: p.name):
                        if child.is_symlink():
                            continue
                        if child.is_dir():
                            stack.append(child)
                        elif child.is_file():
                            _collect_file(child)

        items.sort(key=lambda item: (str(item["kind"]), str(item["name"])))
        return items

    async def read_card_artifact(self, handle_or_id: str, name: str) -> dict[str, Any]:
        """Read a single artifact strictly contained inside the card's work_root (no symlinks)."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        scope = _card_privacy_scope(row)
        work_root = self.resolve_work_root(scope, card_id)
        clean_name = name.strip().lstrip("/")
        if not clean_name or "\x00" in clean_name or "\\" in clean_name:
            raise BoardForbiddenError("Invalid artifact name")

        if "/" in clean_name or Path(clean_name).suffix.lower() in _ALLOWED_TOP_LEVEL_ARTIFACT_EXTS:
            target = _resolve_contained_relpath(work_root, clean_name)
            rel_name = clean_name
            if not target.is_file() and "/" not in clean_name:
                # Allow bare filename lookup inside plans/ or latest evidence/<n>/
                fallback: Path | None = None
                for candidate_rel in self._bare_artifact_candidates(work_root, clean_name):
                    cand_path = _resolve_contained_relpath(work_root, candidate_rel)
                    if cand_path.is_file():
                        fallback = cand_path
                        rel_name = candidate_rel
                        break
                if fallback is not None:
                    target = fallback
        else:
            raise BoardForbiddenError(f"Artifact path {clean_name!r} is not allowed")

        if not target.is_file():
            raise BoardNotFoundError(f"Artifact not found: {clean_name}")

        try:
            st = target.stat()
            with target.open("rb") as fh:
                raw_bytes = fh.read(_MAX_ARTIFACT_READ_BYTES + 1)
        except OSError as exc:
            raise BoardNotFoundError(f"Unable to read artifact {clean_name}: {exc}") from exc

        truncated = len(raw_bytes) > _MAX_ARTIFACT_READ_BYTES
        content_bytes = raw_bytes[:_MAX_ARTIFACT_READ_BYTES]
        content = content_bytes.decode("utf-8", errors="replace")
        mime, _ = mimetypes.guess_type(target.name)
        return {
            "card_id": card_id,
            "name": rel_name,
            "kind": _artifact_kind_for(rel_name),
            "content_type": mime or "text/plain; charset=utf-8",
            "size_bytes": int(st.st_size),
            "truncated": truncated,
            "content": content,
        }

    def _bare_artifact_candidates(self, work_root: Path, filename: str) -> list[str]:
        candidates = [f"plans/{filename}"]
        ev_root = work_root / "evidence"
        if ev_root.is_dir() and not ev_root.is_symlink():
            subdirs = [
                d
                for d in ev_root.iterdir()
                if not d.is_symlink() and d.is_dir() and d.name.isdigit()
            ]
            subdirs.sort(key=lambda d: int(d.name), reverse=True)
            for d in subdirs:
                candidates.append(f"evidence/{d.name}/{filename}")
        return candidates

    async def get_card_run(
        self,
        handle_or_id: str,
        *,
        tail: int = 80,
    ) -> dict[str, Any]:
        """Strictly read-only live Dagu run status, step list, and bounded stdout/stderr tails."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        dag_name = str(row.get("active_dagu_dag") or "").strip()
        run_id = str(row.get("active_dagu_run_id") or "").strip()

        if not dag_name or not run_id:
            return {
                "card_id": card_id,
                "active": False,
                "dag_name": None,
                "run_id": None,
                "status": "idle",
                "started_at": None,
                "finished_at": None,
                "dagu_url": None,
                "steps": [],
            }

        base_url = self._cfg.dagu_base_url.rstrip("/")
        dagu_url = f"{base_url}/dag-runs/{quote(dag_name, safe='')}/{quote(run_id, safe='')}"
        bounded_tail = max(1, min(int(tail), 500))

        if self._workflows is None or not callable(getattr(self._workflows, "get_dag_run", None)):
            return {
                "card_id": card_id,
                "active": bool(row.get("active_dagu_run_id")),
                "dag_name": dag_name,
                "run_id": run_id,
                "status": "unknown",
                "started_at": row.get("stage_started_at"),
                "finished_at": None,
                "dagu_url": dagu_url,
                "steps": [],
            }

        try:
            run_info = await self._workflows.get_dag_run(dag_name, run_id)
        except Exception as exc:
            log.debug("get_card_run failed for %s (%s/%s): %s", card_id, dag_name, run_id, exc)
            return {
                "card_id": card_id,
                "active": bool(row.get("active_dagu_run_id")),
                "dag_name": dag_name,
                "run_id": run_id,
                "status": "unreachable",
                "started_at": None,
                "finished_at": None,
                "dagu_url": dagu_url,
                "steps": [],
            }

        if not isinstance(run_info, dict):
            return {
                "card_id": card_id,
                "active": False,
                "dag_name": dag_name,
                "run_id": run_id,
                "status": "not_found",
                "started_at": None,
                "finished_at": None,
                "dagu_url": dagu_url,
                "steps": [],
            }

        raw_nodes = run_info.get("nodes")
        nodes = raw_nodes if isinstance(raw_nodes, list) else []
        get_step_log = getattr(self._workflows, "get_step_log", None)
        steps: list[dict[str, Any]] = []
        for node in nodes[:20]:
            if not isinstance(node, dict):
                continue
            step_meta = node.get("step") if isinstance(node.get("step"), dict) else {}
            step_name = str(step_meta.get("name") or node.get("name") or "").strip()
            if not step_name:
                continue
            step_status = str(
                node.get("statusLabel") or node.get("status_label") or node.get("status") or ""
            ).lower()
            stdout_tail = ""
            stderr_tail = ""
            if callable(get_step_log):
                try:
                    out_doc = await get_step_log(
                        dag_name, run_id, step_name, tail=bounded_tail, stream="stdout"
                    )
                    if isinstance(out_doc, dict):
                        stdout_tail = str(out_doc.get("content") or out_doc.get("log") or "")
                except Exception:
                    pass
                try:
                    err_doc = await get_step_log(
                        dag_name, run_id, step_name, tail=bounded_tail, stream="stderr"
                    )
                    if isinstance(err_doc, dict):
                        stderr_tail = str(err_doc.get("content") or err_doc.get("log") or "")
                except Exception:
                    pass
            steps.append(
                {
                    "name": step_name,
                    "status": step_status,
                    "started_at": node.get("startedAt") or node.get("started_at"),
                    "finished_at": node.get("finishedAt") or node.get("finished_at"),
                    "stdout_tail": stdout_tail,
                    "stderr_tail": stderr_tail,
                }
            )

        status_label = str(
            run_info.get("statusLabel")
            or run_info.get("status_label")
            or run_info.get("status")
            or "unknown"
        ).lower()
        return {
            "card_id": card_id,
            "active": status_label in ("running", "queued", "waiting", "not_started"),
            "dag_name": dag_name,
            "run_id": run_id,
            "status": status_label,
            "started_at": run_info.get("startedAt") or run_info.get("started_at"),
            "finished_at": run_info.get("finishedAt") or run_info.get("finished_at"),
            "dagu_url": dagu_url,
            "steps": steps,
        }

    def _decisions_ship_delegate_enabled(self) -> bool:
        """Return True if DecisionEngine delegates low-risk work-board ship_review."""
        dec_cfg = getattr(self._cfg, "decisions", None)
        if dec_cfg is not None and getattr(dec_cfg, "enabled", False):
            for rule in getattr(dec_cfg, "policies", None) or []:
                if (
                    getattr(rule, "kind", None) == "approval"
                    and getattr(rule, "origin_type", None) in ("board", None, "*")
                    and getattr(rule, "step_name", None) in ("ship_review", None, "*")
                    and "low" in (getattr(rule, "risk_levels", None) or [])
                ):
                    return getattr(rule, "mode", "human_only") == "delegate"
        return False

    async def reorder_backlog(
        self,
        ordered_ids: list[str],
        *,
        actor: str = "principal",
    ) -> list[dict[str, Any]]:
        if not ordered_ids:
            raise BoardError("ordered_ids must not be empty", status_code=422)

        resolved_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in ordered_ids:
            row = await self._resolve_card_row(raw_id)
            cid = str(row["id"])
            if cid not in seen:
                seen.add(cid)
                resolved_ids.append(cid)

        updated_rows = await self._db.reorder_board_cards(resolved_ids)
        for idx, urow in enumerate(updated_rows):
            await self._record_event(
                str(urow["id"]),
                actor=actor,
                event_type="backlog_reordered",
                payload={"rank": idx + 1, "priority": int(urow["priority"])},
            )
        self._publish({"action": "reordered", "card_ids": resolved_ids})
        return [serialize_board_card(r) for r in updated_rows]

    async def list_evidence_packs(self, handle_or_id: str) -> list[dict[str, Any]]:
        row = await self._resolve_card_row(handle_or_id)
        packs = await self._db.list_board_evidence_packs(str(row["id"]))
        return [serialize_evidence_pack(p) for p in packs]

    async def get_evidence_pack(self, handle_or_id: str, pack_id: str) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        clean_pack = pack_id.strip()
        if not clean_pack:
            raise BoardNotFoundError("Evidence pack ID is required")

        direct = await self._db.get_board_evidence_pack(clean_pack)
        if direct is not None:
            if str(direct["card_id"]) != card_id:
                raise BoardNotFoundError(
                    f"Evidence pack {clean_pack} does not belong to card {short_handle(card_id)}"
                )
            return serialize_evidence_pack(direct)

        packs = await self._db.list_board_evidence_packs(card_id)
        resolved_pack_id, matches = resolve_handle(
            clean_pack,
            [str(p["id"]) for p in packs],
            prefix=PREFIX_EVIDENCE_PACK,
        )
        if resolved_pack_id is None and len(matches) > 1:
            raise BoardAmbiguousHandleError(
                format_ambiguous_handle_error(clean_pack, matches),
                matches=matches,
            )
        if resolved_pack_id is None:
            raise BoardNotFoundError(f"Evidence pack not found: {clean_pack}")

        for pack in packs:
            if str(pack["id"]) == resolved_pack_id:
                return serialize_evidence_pack(pack)
        raise BoardNotFoundError(f"Evidence pack not found: {clean_pack}")

    async def list_events(self, handle_or_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        row = await self._resolve_card_row(handle_or_id)
        events = await self._db.list_board_events(str(row["id"]), limit=limit)
        return [serialize_board_event(e) for e in events]

    async def get_validity_calibration(self) -> ValidityCalibrationResponse:
        """Compute Validity Gate shadow calibration matrix, low-risk precision, and recent history."""
        verdicts: tuple[ValidityVerdict, ...] = ("approve", "needs_principal", "revise")
        outcomes: tuple[BoardPrincipalOutcome, ...] = (
            "shipped",
            "adjusted",
            "extended",
            "replanned",
            "parked",
        )
        matrix: dict[str, dict[str, int]] = {v: {o: 0 for o in outcomes} for v in verdicts}

        list_fn = getattr(self._db, "list_validity_evaluated_packs", None)
        raw_rows: list[dict[str, Any]] = []
        if callable(list_fn):
            raw_rows = list(await list_fn())
        else:
            # Fallback for minimal test doubles implementing only BoardDbProtocol
            cards = await self._db.list_board_cards(limit=500)
            for card in cards:
                cid = str(card["id"])
                packs = await self._db.list_board_evidence_packs(cid)
                for pack in packs:
                    if pack.get("validity_json") is not None:
                        raw_rows.append(
                            {
                                "id": pack["id"],
                                "card_id": cid,
                                "title": card.get("title") or "",
                                "risk_level": card.get("risk_level") or "low",
                                "validity_json": pack.get("validity_json"),
                                "principal_outcome": pack.get("principal_outcome"),
                                "principal_decided_at": pack.get("principal_decided_at"),
                                "created_at": pack.get("created_at"),
                            }
                        )
            raw_rows.sort(
                key=lambda r: str(r.get("created_at") or ""),
                reverse=True,
            )

        evaluated = 0
        decided = 0
        undecided = 0
        auto_approved = 0
        low_shipped = 0
        low_overridden = 0
        recent: list[ValidityCalibrationEntry] = []

        for row in raw_rows:
            raw_validity = row.get("validity_json")
            if isinstance(raw_validity, str) and raw_validity.strip():
                try:
                    raw_validity = json.loads(raw_validity)
                except json.JSONDecodeError:
                    continue
            if not isinstance(raw_validity, dict):
                continue

            verdict_raw = str(raw_validity.get("verdict") or "").strip()
            if verdict_raw not in verdicts:
                continue
            verdict: ValidityVerdict = verdict_raw  # type: ignore[assignment]

            conf_raw = str(raw_validity.get("confidence") or "low").strip()
            confidence: ValidityConfidence = (
                conf_raw if conf_raw in ("high", "medium", "low") else "low"  # type: ignore[assignment]
            )
            shadow_mode = bool(raw_validity.get("shadow_mode", True))
            is_auto_approved = bool(raw_validity.get("auto_approved", False))
            risk_raw = str(row.get("risk_level") or "low").strip()
            risk_level: BoardRiskLevel = "high" if risk_raw == "high" else "low"

            raw_outcome = row.get("principal_outcome")
            outcome: BoardPrincipalOutcome | None = (
                raw_outcome if isinstance(raw_outcome, str) and raw_outcome in outcomes else None  # type: ignore[assignment]
            )

            evaluated += 1
            if is_auto_approved:
                auto_approved += 1
            if outcome is not None:
                decided += 1
                matrix[verdict][outcome] += 1
                if risk_level == "low" and verdict == "approve":
                    if outcome == "shipped":
                        low_shipped += 1
                    else:
                        low_overridden += 1
            else:
                undecided += 1

            if len(recent) < 25:
                pack_id = str(row["id"])
                card_id = str(row["card_id"])
                created_val = row.get("created_at")
                decided_val = row.get("principal_decided_at")
                recent.append(
                    ValidityCalibrationEntry(
                        pack_id=pack_id,
                        pack_short_id=short_handle(pack_id),
                        card_id=card_id,
                        card_short_id=short_handle(card_id),
                        title=str(row.get("title") or ""),
                        risk_level=risk_level,
                        verdict=verdict,
                        confidence=confidence,
                        shadow_mode=shadow_mode,
                        auto_approved=is_auto_approved,
                        principal_outcome=outcome,
                        created_at=created_val.isoformat()
                        if isinstance(created_val, datetime)
                        else (str(created_val) if created_val is not None else None),
                        decided_at=decided_val.isoformat()
                        if isinstance(decided_val, datetime)
                        else (str(decided_val) if decided_val is not None else None),
                    )
                )

        low_total = low_shipped + low_overridden
        precision = round(low_shipped / low_total, 4) if low_total > 0 else None

        return ValidityCalibrationResponse(
            auto_approve_low_risk=self._decisions_ship_delegate_enabled(),
            totals=ValidityCalibrationTotals(
                evaluated=evaluated,
                decided=decided,
                undecided=undecided,
                auto_approved=auto_approved,
            ),
            matrix=matrix,
            low_risk_approve=ValidityCalibrationLowRiskStats(
                total=low_total,
                shipped=low_shipped,
                overridden=low_overridden,
                precision=precision,
            ),
            recent=recent,
        )

    async def board_summary(self) -> dict[str, Any]:
        cards = await self.list_cards(limit=500)
        counts: dict[str, int] = {st: 0 for st in _ALL_STATUSES}
        counts["needs_plan_approval"] = 0
        local_planning = 0
        local_building = 0
        local_verifying = 0
        cloud_planning = 0
        cloud_building = 0
        cloud_verifying = 0
        blocked_count = 0

        for card in cards:
            st = str(card["status"])
            routes = _card_stage_routes(
                card,
                default_cloud_runner=self._cfg.board.default_cloud_runner,
            )
            counts[st] = counts.get(st, 0) + 1
            if card.get("needs_plan_approval"):
                counts["needs_plan_approval"] += 1
            if st == "parked" and card.get("park_reason") == "blocked":
                blocked_count += 1

            if st == "planning":
                if routes.plan.lane == "LOCAL":
                    local_planning += 1
                else:
                    cloud_planning += 1
            elif st == "building":
                if routes.build.lane == "LOCAL":
                    local_building += 1
                else:
                    cloud_building += 1
            elif st == "verifying":
                if routes.verify.lane == "LOCAL":
                    local_verifying += 1
                else:
                    cloud_verifying += 1

        wip = {
            "local": {
                "planning": local_planning,
                "planning_cap": self._cfg.board.wip_local_planning,
                "building": local_building,
                "building_cap": self._cfg.board.wip_local_building,
                "verifying": local_verifying,
            },
            "cloud": {
                "planning": cloud_planning,
                "planning_cap": self._cfg.board.wip_cloud_planning,
                "building": cloud_building,
                "building_cap": self._cfg.board.wip_cloud_building,
                "verifying": cloud_verifying,
                "verifying_cap": self._cfg.board.wip_cloud_verifying,
            },
        }
        attention_count = counts["needs_plan_approval"] + counts["review"] + blocked_count
        return {
            "cards": cards,
            "counts": counts,
            "wip": wip,
            "attention_count": attention_count,
        }

    async def authorize_stage(
        self,
        handle_or_id: str,
        req: BoardAuthorizeStageRequest,
    ) -> dict[str, Any]:
        """Step-1 fail-fast Postgres proof-of-dispatch guard for all 8 stage DAGs."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        scope = _card_privacy_scope(row)
        try:
            routes = _card_stage_routes(
                row,
                default_cloud_runner=self._cfg.board.default_cloud_runner,
            )
        except ValueError as exc:
            raise BoardForbiddenError(
                f"Invalid stage_routes on {card_short} for privacy_scope={scope!r}: {exc}"
            ) from exc

        stage_route = routes.for_stage(req.stage)
        if (scope == "private_required" and req.lane != "LOCAL") or stage_route.lane != req.lane:
            await self._record_event(
                card_id,
                actor=f"dagu:{req.stage}",
                event_type="stage_auth_denied",
                payload={
                    "reason": "cross_lane",
                    "privacy_scope": scope,
                    "expected_stage_lane": stage_route.lane,
                    "requested_lane": req.lane,
                    "dagu_run_id": req.dagu_run_id,
                },
            )
            raise BoardForbiddenError(
                f"Cross-lane authorization denied for {card_short} stage {req.stage!r}: "
                f"privacy_scope={scope}, stage route lane is {stage_route.lane}, "
                f"requested lane is {req.lane}"
            )

        active_run_id = row.get("active_dagu_run_id")
        if not active_run_id or str(active_run_id) != req.dagu_run_id:
            await self._record_event(
                card_id,
                actor=f"dagu:{req.stage}",
                event_type="stage_auth_denied",
                payload={
                    "reason": "run_id_mismatch",
                    "active_dagu_run_id": active_run_id,
                    "requested_dagu_run_id": req.dagu_run_id,
                },
            )
            raise BoardConflictError(
                f"Run ID mismatch for {card_short}: active={active_run_id!r}, "
                f"requested={req.dagu_run_id!r}"
            )

        expected_status = STAGE_EXPECTED_STATUS[req.stage]
        if row["status"] != expected_status:
            await self._record_event(
                card_id,
                actor=f"dagu:{req.stage}",
                event_type="stage_auth_denied",
                payload={
                    "reason": "wrong_status",
                    "expected_status": expected_status,
                    "actual_status": row["status"],
                    "dagu_run_id": req.dagu_run_id,
                },
            )
            raise BoardConflictError(
                f"Out-of-order stage {req.stage!r} for {card_short}: "
                f"expected status={expected_status!r}, actual={row['status']!r}"
            )

        supplied_token = (req.token or "").strip()
        if req.stage == "build":
            if not bool(row.get("plan_approved")):
                await self._record_event(
                    card_id,
                    actor="dagu:build",
                    event_type="stage_auth_denied",
                    payload={"reason": "plan_not_approved", "dagu_run_id": req.dagu_run_id},
                )
                raise BoardConflictError(f"Card {card_short} plan is not approved for build")
            expected_plan = str(row.get("plan_id") or "").strip()
            if not expected_plan or supplied_token != expected_plan:
                await self._record_event(
                    card_id,
                    actor="dagu:build",
                    event_type="stage_auth_denied",
                    payload={"reason": "plan_token_mismatch", "dagu_run_id": req.dagu_run_id},
                )
                raise BoardConflictError(
                    f"Build stage token mismatch for {card_short}: expected valid plan_id"
                )
        elif req.stage == "verify":
            allowed_tokens = {
                str(t).strip()
                for t in (row.get("build_commit_sha"), row.get("plan_id"))
                if t and str(t).strip()
            }
            if not supplied_token or supplied_token not in allowed_tokens:
                await self._record_event(
                    card_id,
                    actor="dagu:verify",
                    event_type="stage_auth_denied",
                    stage="verify",
                    payload={"reason": "verify_token_mismatch", "dagu_run_id": req.dagu_run_id},
                )
                raise BoardConflictError(
                    f"Verify stage token mismatch for {card_short}: expected build_commit_sha or plan_id"
                )
            card_meta = dict(row.get("metadata") or {})
            failed_sha = str(card_meta.get("last_failed_verify_commit_sha") or "").strip()
            current_sha = str(row.get("build_commit_sha") or "").strip()
            if failed_sha and current_sha and failed_sha == current_sha:
                await self._record_event(
                    card_id,
                    actor="dagu:verify",
                    event_type="stage_auth_denied",
                    stage="verify",
                    error_class="verify_error",
                    payload={
                        "reason": "unchanged_build_commit_sha",
                        "build_commit_sha": current_sha,
                        "dagu_run_id": req.dagu_run_id,
                    },
                )
                raise BoardConflictError(
                    f"Refusing to re-run verify on unchanged build_commit_sha {current_sha[:12]} "
                    f"for {card_short}; rebuild required first"
                )
        elif req.stage == "ship":
            expected_approval = str(row.get("approval_id") or "").strip()
            if not expected_approval or supplied_token != expected_approval:
                await self._record_event(
                    card_id,
                    actor="dagu:ship",
                    event_type="stage_auth_denied",
                    payload={"reason": "approval_token_mismatch", "dagu_run_id": req.dagu_run_id},
                )
                raise BoardForbiddenError(
                    f"Ship stage requires valid Principal approval_id token for {card_short}"
                )

        work_root = self.resolve_work_root(scope, card_id)
        await self._record_event(
            card_id,
            actor=f"dagu:{req.stage}",
            event_type="stage_authorized",
            payload={
                "stage": req.stage,
                "privacy_scope": scope,
                "stage_lane": stage_route.lane,
                "stage_runner": stage_route.runner,
                "dagu_run_id": req.dagu_run_id,
                "work_root": str(work_root),
            },
        )
        return {
            "ok": True,
            "card": serialize_board_card(row),
            "work_root": str(work_root),
            "stage_route": stage_route.model_dump(mode="json"),
        }

    def _read_latest_prove_excerpt(
        self,
        scope: BoardPrivacyScope,
        card_id: str,
    ) -> str:
        """Best-effort symlink-free read of the latest ``lifeos-review-prove.txt`` excerpt."""
        work_root = self.resolve_work_root(scope, card_id)
        ev_root = work_root / "evidence"
        if not ev_root.is_dir() or ev_root.is_symlink():
            return ""
        subdirs = [
            d for d in ev_root.iterdir() if not d.is_symlink() and d.is_dir() and d.name.isdigit()
        ]
        subdirs.sort(key=lambda d: int(d.name), reverse=True)
        for sub in subdirs:
            prove_file = sub / "lifeos-review-prove.txt"
            if prove_file.is_symlink() or not prove_file.is_file():
                continue
            try:
                resolved = _validate_no_symlinks_under(work_root, prove_file)
                text = resolved.read_text(encoding="utf-8", errors="replace").strip()
                if text:
                    return text[-_MAX_PROVE_EXCERPT_CHARS:]
            except (BoardError, OSError):
                continue
        return ""

    async def fail_active_stage(
        self,
        card: dict[str, Any],
        *,
        stage: BoardStage,
        dagu_run_id: str,
        error: str | None,
        actor: str,
        event_type: str = "stage_failed",
        error_class: ErrorClass | str | None = None,
        error_detail: str | None = None,
    ) -> dict[str, Any]:
        """6-class deterministic error router on stage failure with quiet-by-default notifications."""
        card_id = str(card["id"])
        scope = _card_privacy_scope(card)
        err_msg = (error or f"Stage {stage} failed").strip()[:4000]
        raw_cls = str(error_class or "").strip().lower()
        resolved_cls: ErrorClass = (
            cast(ErrorClass, raw_cls) if raw_cls in ERROR_CLASSES else "unknown"
        )
        detail_text = (error_detail or err_msg).strip()[:8000]
        meta = dict(card.get("metadata") or {})

        attempts = int(card.get("attempt_count") or 0)
        infra_retries = int(card.get("infra_retry_count") or 0)
        backoff_until: datetime | None = None
        parked_blocked = False
        rewind_to_stage: str | None = None
        next_status: str = _RETRY_STATUS_BY_STAGE[stage]
        next_plan_approved: bool | None = None
        triage_summary: str | None = None

        # Optional bounded DecisionEngine triage for error_class == "unknown"
        if resolved_cls == "unknown" and self._decision_engine is not None:
            try:
                triage_req = build_decision_request(
                    kind="board_triage",
                    source=f"board:{stage}",
                    origin_type="board",
                    risk_level=str(card.get("risk_level") or "low"),
                    presence_state=self._current_presence_state(),
                    title=str(card.get("title") or card_id),
                    summary=err_msg,
                    dag_name=str(card.get("active_dagu_dag") or "").strip() or None,
                    step_name=stage,
                    context_artifacts={
                        "card_id": card_id,
                        "stage": stage,
                        "error": err_msg,
                        "error_detail": detail_text[:2000],
                    },
                    target_entity_id=card_id,
                )
                triage_eval = await self._decision_engine.evaluate(triage_req)
                verdict_obj = getattr(triage_eval, "verdict", None)
                if verdict_obj is not None:
                    triage_summary = str(getattr(verdict_obj, "reason", "") or "").strip()[:500]
                    v_inputs = getattr(verdict_obj, "inputs", None)
                    if isinstance(v_inputs, dict):
                        suggested = str(v_inputs.get("error_class") or "").strip().lower()
                        if suggested in ERROR_CLASSES and suggested != "unknown":
                            resolved_cls = cast(ErrorClass, suggested)
                    meta["last_triage"] = {
                        "decision": str(getattr(verdict_obj, "decision", "")),
                        "reason": triage_summary,
                        "classified_as": resolved_cls,
                        "recorded_at": _iso_utc_now(),
                    }
                    if triage_summary and triage_summary not in detail_text:
                        detail_text = f"{detail_text}\n[triage] {triage_summary}"[:8000]
            except Exception:
                log.debug("Optional board_triage evaluation failed for %s", card_id, exc_info=True)

        if resolved_cls == "infra_unavailable":
            infra_max = int(self._cfg.board.infra_retry_max)
            schedule = list(self._cfg.board.infra_backoff_seconds or [60, 180, 600])
            if infra_retries >= infra_max:
                parked_blocked = True
            else:
                backoff_idx = min(infra_retries, len(schedule) - 1)
                backoff_secs = max(1, int(schedule[backoff_idx]))
                infra_retries += 1
                backoff_until = datetime.now(timezone.utc) + timedelta(seconds=backoff_secs)
                next_status = _RETRY_STATUS_BY_STAGE[stage]

        elif resolved_cls == "verify_error":
            attempts += 1
            prove_excerpt = self._read_latest_prove_excerpt(scope, card_id)
            if prove_excerpt and prove_excerpt not in detail_text:
                detail_text = f"{detail_text}\n\n[lifeos-review-prove.txt]\n{prove_excerpt}"[:8000]
            failed_sha = str(card.get("build_commit_sha") or "").strip()
            if failed_sha:
                meta["last_failed_verify_commit_sha"] = failed_sha
            meta["verify_fix_context"] = {
                "error_class": "verify_error",
                "failed_commit_sha": failed_sha or None,
                "error": err_msg,
                "error_detail": detail_text[:4000],
                "prove_excerpt": prove_excerpt,
                "attempt_count": attempts,
                "recorded_at": _iso_utc_now(),
            }
            if attempts >= self._cfg.board.max_attempts:
                parked_blocked = True
            else:
                # Rewind back to build (queued via planned + plan_approved=True), NEVER re-running verify on unchanged SHA
                rewind_to_stage = "build"
                next_status = "planned"
                next_plan_approved = True

        elif resolved_cls == "policy_violation":
            # Immediate terminal block with zero retries
            parked_blocked = True

        else:
            # build_error, timeout, unknown -> retry up to max_attempts then block
            attempts += 1
            if attempts >= self._cfg.board.max_attempts:
                parked_blocked = True
            else:
                next_status = _RETRY_STATUS_BY_STAGE[stage]

        if parked_blocked:
            resume_st = _resume_status_for(str(card["status"]), card.get("resume_status"))
            updates: dict[str, Any] = {
                "status": "parked",
                "park_reason": "blocked",
                "resume_status": resume_st,
                "active_dagu_run_id": None,
                "active_dagu_dag": None,
                "stage_started_at": None,
                "backoff_until": None,
                "attempt_count": attempts,
                "infra_retry_count": infra_retries,
                "last_error": err_msg,
                "error_class": resolved_cls,
                "error_detail": detail_text,
                "metadata": meta,
            }
        else:
            updates = {
                "status": next_status,
                "active_dagu_run_id": None,
                "active_dagu_dag": None,
                "stage_started_at": None,
                "backoff_until": backoff_until,
                "attempt_count": attempts,
                "infra_retry_count": infra_retries,
                "last_error": err_msg,
                "error_class": resolved_cls,
                "error_detail": detail_text,
                "metadata": meta,
            }
            if next_plan_approved is not None:
                updates["plan_approved"] = next_plan_approved

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        event_payload: dict[str, Any] = {
            "stage": stage,
            "error_class": resolved_cls,
            "dagu_run_id": dagu_run_id,
            "attempt_count": attempts,
            "infra_retry_count": infra_retries,
            "parked_blocked": parked_blocked,
            "to_status": updated["status"],
            "error": err_msg,
        }
        if backoff_until is not None:
            event_payload["backoff_until"] = backoff_until.isoformat()
        if rewind_to_stage is not None:
            event_payload["rewind_to_stage"] = rewind_to_stage
        if triage_summary:
            event_payload["triage_summary"] = triage_summary

        await self._record_event(
            card_id,
            actor=actor,
            event_type=event_type,
            stage=stage,
            error_class=resolved_cls,
            payload=event_payload,
        )
        self._publish(
            {
                "action": event_type,
                "card_id": card_id,
                "status": updated["status"],
                "privacy_scope": updated["privacy_scope"],
                "error_class": resolved_cls,
                "parked_blocked": parked_blocked,
            }
        )

        # Quiet-by-default: ZERO informs on retries/rewinds/backoffs; ONE info/normal inform ONLY on terminal blocked
        if parked_blocked:
            await self._send_board_gate_inform(
                updated,
                gate="card_blocked",
                error_class=resolved_cls,
                error_detail=detail_text,
                stage=stage,
            )

        self._wake_dispatcher()
        return updated

    async def complete_stage(
        self,
        handle_or_id: str,
        req: BoardStageCompleteRequest,
    ) -> dict[str, Any]:
        """Atomically advance or fail a card upon stage DAG completion (with DecisionEngine gates)."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        scope = _card_privacy_scope(row)
        routes = _card_stage_routes(
            row,
            default_cloud_runner=self._cfg.board.default_cloud_runner,
        )
        stage_route = routes.for_stage(req.stage)

        if (scope == "private_required" and req.lane != "LOCAL") or stage_route.lane != req.lane:
            raise BoardForbiddenError(
                f"Cross-lane stage-complete denied for {card_short} stage {req.stage!r}: "
                f"privacy_scope={scope}, stage route lane={stage_route.lane}, "
                f"requested lane={req.lane}"
            )

        active_run_id = row.get("active_dagu_run_id")
        if not active_run_id or str(active_run_id) != req.dagu_run_id:
            raise BoardConflictError(
                f"Run ID mismatch on stage-complete for {card_short}: "
                f"active={active_run_id!r}, requested={req.dagu_run_id!r}"
            )

        expected_status = STAGE_EXPECTED_STATUS[req.stage]
        if row["status"] != expected_status:
            raise BoardConflictError(
                f"Status mismatch on stage-complete ({req.stage}) for {card_short}: "
                f"expected={expected_status!r}, actual={row['status']!r}"
            )

        if req.outcome == "fail":
            failed_row = await self.fail_active_stage(
                row,
                stage=req.stage,
                dagu_run_id=req.dagu_run_id,
                error=req.error,
                actor=f"dagu:{req.stage}",
                event_type="stage_failed",
                error_class=req.error_class,
                error_detail=req.error_detail,
            )
            return {
                "ok": True,
                "outcome": "fail",
                "card": serialize_board_card(failed_row),
            }

        artifacts = dict(req.artifacts or {})
        meta = dict(row.get("metadata") or {})
        updates: dict[str, Any] = {
            "active_dagu_run_id": None,
            "active_dagu_dag": None,
            "stage_started_at": None,
            "backoff_until": None,
            "infra_retry_count": 0,
            "last_error": None,
            "error_class": None,
            "error_detail": "",
        }
        created_pack: dict[str, Any] | None = None
        review_surface: dict[str, Any] | None = None
        validity_result: ValidityGateResult | None = None
        auto_approved_by_gate = False

        if req.stage == "intake":
            updates["status"] = "ideas"
            raw_title = artifacts.get("title")
            if isinstance(raw_title, str) and raw_title.strip():
                updates["title"] = raw_title.strip()[:240]
            raw_prio = artifacts.get("priority")
            if isinstance(raw_prio, int) and not isinstance(raw_prio, bool):
                updates["priority"] = max(0, min(raw_prio, 10000))
            raw_risk = artifacts.get("risk_level")
            if raw_risk in ("low", "high"):
                updates["risk_level"] = raw_risk
            # Automated intake may ONLY escalate non_private -> private_required, NEVER downgrade!
            if scope == "non_private" and artifacts.get("privacy_scope") == "private_required":
                updates["privacy_scope"] = "private_required"
                updates["stage_routes"] = default_stage_routes("private_required").model_dump(
                    mode="json"
                )
            if artifacts.get("summary"):
                meta["intake_summary"] = str(artifacts["summary"])
            if artifacts.get("sanitized_spec_path"):
                meta["sanitized_spec_path"] = str(artifacts["sanitized_spec_path"])
            updates["metadata"] = meta

        elif req.stage == "plan":
            raw_plan_id = str(artifacts.get("plan_id") or "").strip()
            if (
                not raw_plan_id
                or "/" in raw_plan_id
                or "\\" in raw_plan_id
                or ".." in raw_plan_id
                or "\x00" in raw_plan_id
            ):
                plan_id = new_plan_id()
            else:
                plan_id = raw_plan_id
            raw_risk = str(artifacts.get("risk_level") or row.get("risk_level") or "low").strip()
            risk_level = (
                raw_risk if raw_risk in ("low", "high") else str(row.get("risk_level") or "low")
            )
            if artifacts.get("plan_path"):
                meta["plan_path"] = str(artifacts["plan_path"])

            work_root = self.resolve_work_root(scope, card_id)
            plan_doc: dict[str, Any] | None = None
            raw_plan_artifact = artifacts.get("plan")
            if isinstance(raw_plan_artifact, dict):
                plan_doc = raw_plan_artifact
            else:
                try:
                    resolved_plan_path, plan_doc = _load_plan_artifact(
                        work_root,
                        raw_plan_path=str(meta.get("plan_path") or "").strip() or None,
                        plan_id=plan_id,
                    )
                    if resolved_plan_path:
                        meta["plan_path"] = resolved_plan_path
                except BoardError:
                    log.warning(
                        "Failed to load plan artifact for %s (%s) during plan_review",
                        card_short,
                        plan_id,
                    )
                    plan_doc = None

            plan_summary = (
                artifacts.get("summary")
                or artifacts.get("goal")
                or (
                    str(plan_doc.get("summary") or plan_doc.get("goal") or "").strip()
                    if isinstance(plan_doc, dict)
                    else ""
                )
            )
            if plan_summary:
                meta["plan_summary"] = str(plan_summary)

            plan_checks = _evaluate_plan_completeness(
                plan_doc,
                has_repo_path=bool(str(row.get("repo_path") or "").strip()),
            )

            if self._decision_engine is not None:
                plan_context_artifacts: dict[str, Any] = {
                    "card_id": card_id,
                    "plan_id": plan_id,
                    "plan_path": meta.get("plan_path"),
                    "privacy_scope": scope,
                }
                if plan_doc is not None:
                    plan_context_artifacts["plan"] = plan_doc
                plan_req = build_decision_request(
                    kind="approval",
                    source="board:plan",
                    origin_type="board",
                    risk_level=risk_level,
                    presence_state=self._current_presence_state(),
                    title=str(row.get("title") or card_short),
                    summary=str(meta.get("plan_summary") or row.get("description") or "")[:4000],
                    step_name="plan_review",
                    context_artifacts=plan_context_artifacts,
                    deterministic_checks=plan_checks,
                    target_entity_id=card_id,
                )
                plan_eval = await self._decision_engine.evaluate(plan_req)
                plan_verdict = getattr(plan_eval, "verdict", None)
                # Hard safety floor: high risk or incomplete plan NEVER auto-approves
                auto_approve = (
                    risk_level != "high"
                    and bool(plan_checks["criteria_complete"])
                    and bool(getattr(plan_eval, "auto_resolved", False))
                    and str(getattr(plan_eval, "policy_mode", "")) == "delegate"
                    and plan_verdict is not None
                    and str(getattr(plan_verdict, "decision", "")) == "approve"
                )
                if plan_verdict is not None:
                    meta["plan_review_advisory"] = {
                        "policy_mode": str(getattr(plan_eval, "policy_mode", "human_only")),
                        "decision": str(getattr(plan_verdict, "decision", "escalate_human")),
                        "confidence": str(getattr(plan_verdict, "confidence", "low")),
                        "reason": str(getattr(plan_verdict, "reason", ""))[:500],
                        "checks": [str(c) for c in (getattr(plan_verdict, "checks", None) or [])],
                        "deterministic_checks": plan_checks,
                        "auto_resolved": auto_approve,
                    }
            else:
                auto_approve = risk_level == "low" and bool(plan_checks["criteria_complete"])

            updates["status"] = "planned"
            updates["plan_id"] = plan_id
            updates["risk_level"] = risk_level
            updates["plan_approved"] = auto_approve
            raw_plan_base_sha = str(artifacts.get("plan_base_commit_sha") or "").strip()
            if not raw_plan_base_sha:
                resolved_head = await asyncio.to_thread(
                    _resolve_git_head_sha_sync, row.get("repo_path")
                )
                raw_plan_base_sha = resolved_head or ""
            if raw_plan_base_sha:
                updates["plan_base_commit_sha"] = raw_plan_base_sha
            updates["metadata"] = meta

        elif req.stage == "build":
            updates["status"] = "verifying"
            for field_name in (
                "worktree_path",
                "branch_name",
                "base_commit_sha",
                "build_commit_sha",
            ):
                if field_name in artifacts and artifacts[field_name] is not None:
                    val = str(artifacts[field_name]).strip()
                    updates[field_name] = val or None
            # Clear stale verify_error fix context once a fresh build commit is produced
            new_sha = updates.get("build_commit_sha")
            if new_sha and new_sha != meta.get("last_failed_verify_commit_sha"):
                meta.pop("last_failed_verify_commit_sha", None)
                meta.pop("verify_fix_context", None)
                updates["metadata"] = meta

        elif req.stage == "verify":
            pack_id = new_evidence_pack_id()
            raw_attempt = artifacts.get("attempt_no")
            if isinstance(raw_attempt, int) and raw_attempt > 0:
                attempt_no = raw_attempt
            else:
                attempt_no = int(row.get("attempt_count") or 0) + 1
            plan_id = str(artifacts.get("plan_id") or row.get("plan_id") or "")
            if not plan_id:
                plan_id = new_plan_id()
            build_sha_raw = artifacts.get("build_commit_sha") or row.get("build_commit_sha")
            build_commit_sha = str(build_sha_raw).strip() if build_sha_raw else None

            goal_status = str(artifacts.get("goal_status") or "partial").strip().lower()
            if goal_status not in ("pass", "partial", "fail"):
                goal_status = "fail"
            test_status = str(artifacts.get("test_status") or "none").strip().lower()
            if test_status not in ("pass", "fail", "none"):
                test_status = "fail"

            work_root = self.resolve_work_root(scope, card_id)
            if "artifact_dir" in artifacts and artifacts["artifact_dir"] is not None:
                raw_artifact_dir: str | Path = str(artifacts["artifact_dir"])
            else:
                raw_artifact_dir = work_root / "evidence" / str(attempt_no)
            try:
                validated_artifact_dir = validate_board_artifact_dir(
                    raw_artifact_dir,
                    local_work_root=self._cfg.board.local_work_root,
                    cloud_work_root=self._cfg.board.cloud_work_root,
                    privacy_scope=scope,
                    card_work_root=work_root,
                )
            except ValueError as exc:
                raise BoardError(str(exc), status_code=400) from exc
            artifact_dir = str(validated_artifact_dir)
            raw_summary = artifacts.get("summary_json")
            summary_json = dict(raw_summary) if isinstance(raw_summary, dict) else {}

            raw_surface = artifacts.get("ui_surface")
            custom_surface_provided = False
            if isinstance(raw_surface, dict) and raw_surface:
                try:
                    review_surface = parse_ui_surface(raw_surface).model_dump(mode="json")
                    custom_surface_provided = True
                except Exception:
                    review_surface = None

            pack_preview_row: dict[str, Any] = {
                "id": pack_id,
                "card_id": card_id,
                "attempt_no": attempt_no,
                "plan_id": plan_id,
                "build_commit_sha": build_commit_sha,
                "goal_status": goal_status,
                "test_status": test_status,
                "artifact_dir": artifact_dir,
                "summary_json": summary_json,
                "validity_json": None,
            }
            if review_surface is None:
                review_surface = build_board_card_evidence_surface(
                    row, pack_preview_row
                ).model_dump(mode="json")

            # 1. Persist board_evidence_packs FIRST before running DecisionEngine ship_review
            created_pack = await self._db.create_board_evidence_pack(
                pack_id=pack_id,
                card_id=card_id,
                attempt_no=attempt_no,
                dagu_run_id=req.dagu_run_id,
                plan_id=plan_id,
                build_commit_sha=build_commit_sha,
                goal_status=goal_status,
                test_status=test_status,
                artifact_dir=artifact_dir,
                summary_json=summary_json,
                ui_surface=review_surface,
                validity_json=None,
            )

            # 2. Evaluate via unified DecisionEngine (kind="approval", origin_type="board", step_name="ship_review")
            if self._decision_engine is not None:
                risk_lvl = str(row.get("risk_level") or "low").strip().lower()
                ship_req = build_decision_request(
                    kind="approval",
                    source="board:verify",
                    origin_type="board",
                    risk_level="high" if risk_lvl == "high" else "low",
                    presence_state=self._current_presence_state(),
                    title=str(row.get("title") or card_short),
                    summary=str(row.get("description") or "")[:2000],
                    step_name="ship_review",
                    context_artifacts={
                        "card": dict(row),
                        "evidence_pack": dict(created_pack),
                        "work_root": str(work_root),
                    },
                    deterministic_checks={
                        "goal_status": goal_status,
                        "test_status": test_status,
                    },
                    target_entity_id=card_id,
                )
                evaluation = await self._decision_engine.evaluate(ship_req)
                verdict_obj = getattr(evaluation, "verdict", None)
                # Enforce the strict 6-condition auto-approve safety floor
                auto_approved_by_gate = (
                    bool(getattr(evaluation, "auto_resolved", False))
                    and str(getattr(evaluation, "policy_mode", "")) == "delegate"
                    and risk_lvl == "low"
                    and goal_status == "pass"
                    and test_status in ("pass", "none")
                    and verdict_obj is not None
                    and str(getattr(verdict_obj, "decision", "")) == "approve"
                    and str(getattr(verdict_obj, "confidence", "")) == "high"
                )
                validity_dict = evaluation_to_validity_dict(
                    self._decision_engine,
                    evaluation,
                    auto_approved_override=auto_approved_by_gate,
                )
                validity_result = ValidityGateResult.model_validate(validity_dict)

                if not custom_surface_provided:
                    pack_with_validity = {**created_pack, "validity_json": validity_dict}
                    review_surface = build_board_card_evidence_surface(
                        row, pack_with_validity
                    ).model_dump(mode="json")

                updated_pack = await self._db.update_board_evidence_pack_validity(
                    pack_id,
                    validity_json=validity_dict,
                    ui_surface=review_surface,
                )
                if updated_pack is not None:
                    created_pack = updated_pack
                else:
                    created_pack = {
                        **created_pack,
                        "validity_json": validity_dict,
                        "ui_surface": review_surface,
                    }

                await self._record_event(
                    card_id,
                    actor="gateway:decision-engine",
                    event_type="decision_evaluated",
                    stage="verify",
                    payload={
                        "evidence_pack_id": pack_id,
                        "policy_mode": str(getattr(evaluation, "policy_mode", "human_only")),
                        "judge_name": getattr(evaluation, "judge_name", None),
                        "verdict": validity_result.verdict,
                        "confidence": validity_result.confidence,
                        "shadow_mode": validity_result.shadow_mode,
                        "auto_approved": auto_approved_by_gate,
                        "model": validity_result.model,
                        "duration_ms": validity_result.duration_ms,
                    },
                )

            updates["latest_evidence_id"] = pack_id
            updates["attempt_count"] = max(int(row.get("attempt_count") or 0), attempt_no)
            if build_commit_sha:
                updates["build_commit_sha"] = build_commit_sha

            if auto_approved_by_gate:
                approval_id = new_approval_id()
                updates["status"] = "approved_to_ship"
                updates["approval_id"] = approval_id
            else:
                updates["status"] = "review"

        elif req.stage == "ship":
            updates["status"] = "done"
            updates["worktree_path"] = None
            updates["branch_name"] = None
            ship_meta = {
                k: artifacts[k]
                for k in ("merged", "branch_name", "build_commit_sha", "memory_note_path")
                if k in artifacts
            }
            if ship_meta:
                meta["ship_result"] = ship_meta
            updates["metadata"] = meta
            await self._cleanup_card_resources(row)

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=f"dagu:{req.stage}",
            event_type="stage_completed",
            stage=req.stage,
            payload={
                "stage": req.stage,
                "privacy_scope": updated["privacy_scope"],
                "stage_lane": stage_route.lane,
                "dagu_run_id": req.dagu_run_id,
                "to_status": updated["status"],
                **({"evidence_pack_id": created_pack["id"]} if created_pack else {}),
            },
        )
        if auto_approved_by_gate and created_pack is not None and validity_result is not None:
            await self._record_event(
                card_id,
                actor="gateway:decision-engine",
                event_type="decision_auto_approved",
                stage="verify",
                payload={
                    "evidence_pack_id": created_pack["id"],
                    "approval_id": updated.get("approval_id"),
                    "verdict": validity_result.verdict,
                    "confidence": validity_result.confidence,
                    "model": validity_result.model,
                },
            )

        self._publish(
            {
                "action": "stage_completed",
                "stage": req.stage,
                "card_id": card_id,
                "status": updated["status"],
                "privacy_scope": updated["privacy_scope"],
                **({"auto_approved": True} if auto_approved_by_gate else {}),
            }
        )

        # Fire interactive Signal/Desktop informs on Principal decision gates (or low-urgency auto-approve inform)
        if req.stage == "plan" and updated["status"] == "planned" and not updated["plan_approved"]:
            await self._send_board_gate_inform(updated, gate="plan_approval")
        elif req.stage == "verify" and created_pack is not None:
            if auto_approved_by_gate and updated["status"] == "approved_to_ship":
                await self._send_board_gate_inform(
                    updated,
                    gate="validity_auto_approved",
                    ui_surface=review_surface,
                    validity_result=validity_result,
                    extra_fields=[
                        ("Goal", str(created_pack["goal_status"]).upper()),
                        ("Tests", str(created_pack["test_status"]).upper()),
                    ],
                )
            elif updated["status"] == "review":
                await self._send_board_gate_inform(
                    updated,
                    gate="review_ship",
                    ui_surface=review_surface,
                    validity_result=validity_result,
                    extra_fields=[
                        ("Goal", str(created_pack["goal_status"]).upper()),
                        ("Tests", str(created_pack["test_status"]).upper()),
                    ],
                )

        self._wake_dispatcher()
        result: dict[str, Any] = {
            "ok": True,
            "outcome": "ok",
            "card": serialize_board_card(updated),
        }
        if created_pack is not None:
            result["evidence_pack"] = serialize_evidence_pack(created_pack)
        if validity_result is not None:
            result["validity_gate"] = validity_result.model_dump(mode="json")
        return result

    async def handle_inform_reaction(
        self,
        inform_row: dict[str, Any],
        reaction: str,
        *,
        actor: str = "principal",
    ) -> str | None:
        """Handle 👍/👎 reactions on board interactive informs (plan_approval, review_ship, idea_promote)."""
        emoji = reaction.strip()
        if emoji in _APPROVE_REACTIONS:
            verdict = "approve"
        elif emoji in _REJECT_REACTIONS:
            verdict = "reject"
        else:
            return None

        raw_meta = inform_row.get("metadata")
        meta = raw_meta if isinstance(raw_meta, dict) else {}
        card_id = str(meta.get("board_card_id") or "").strip()
        gate = str(meta.get("board_gate") or "").strip()
        if not card_id or gate not in ("plan_approval", "review_ship", "idea_promote"):
            return None

        try:
            if gate == "plan_approval":
                if verdict == "approve":
                    card = await self.approve_plan(card_id, actor=actor)
                    return (
                        f"✅ **Plan approved** · `{card['short_id']}` {card['title']} "
                        "— queued for build."
                    )
                card = await self.park_card(
                    card_id,
                    BoardParkRequest(
                        reason="paused-in-review",
                        note="Parked plan via interactive inform reaction",
                    ),
                    actor=actor,
                )
                return f"🅿️ **Parked** · `{card['short_id']}` {card['title']} (`paused-in-review`)."

            if gate == "review_ship":
                if verdict == "approve":
                    card = await self.ship_card(card_id, actor=actor)
                    ap_badge = card.get("approval_short_id") or "AP"
                    return (
                        f"🚀 **Approved to ship** · `{card['short_id']}` {card['title']} "
                        f"(`{ap_badge}`)"
                    )
                card = await self.park_card(
                    card_id,
                    BoardParkRequest(
                        reason="paused-in-review",
                        note="Parked from review via interactive inform reaction",
                    ),
                    actor=actor,
                )
                return (
                    f"🅿️ **Parked** · `{card['short_id']}` {card['title']} (`paused-in-review`) "
                    f"— run `/board changes {card['short_id']} <feedback>` when ready."
                )

            # gate == "idea_promote"
            if verdict == "approve":
                card = await self.promote_card(card_id, BoardPromoteRequest(), actor=actor)
                return (
                    f"⬆️ **Promoted** · `{card['short_id']}` {card['title']} "
                    f"→ `backlog` (`{card['privacy_scope']}`)."
                )
            card = await self.park_card(
                card_id,
                BoardParkRequest(
                    reason="someday",
                    note="Dismissed high-priority idea via interactive inform reaction",
                ),
                actor=actor,
            )
            return f"🅿️ **Dismissed** · `{card['short_id']}` {card['title']} (`someday`)."
        except BoardError as exc:
            return f"ℹ️ **Board triage skipped** · {exc}"

    def schedule_inform_reaction(
        self,
        inform_id: str,
        emoji: str,
        *,
        channel: str = "ui",
    ) -> None:
        """Schedule asynchronous board gate triage when an inform receives a reaction."""
        if self._informs is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _run() -> None:
            assert self._informs is not None
            inform = await self._informs.get_inform(inform_id)
            if inform is None:
                return
            reply = await self.handle_inform_reaction(inform, emoji, actor="principal")
            if reply and channel == "messenger" and self._channel is not None:
                try:
                    await self._channel.send_message(reply, text_mode="styled")
                except Exception:
                    log.debug(
                        "Failed to send Signal confirmation for board reaction", exc_info=True
                    )

        task = loop.create_task(_run(), name=f"board-react-{inform_id[:12]}")
        self._bg_tasks.add(task)

        def _done(t: asyncio.Task[Any]) -> None:
            self._bg_tasks.discard(t)
            if not t.cancelled():
                exc = t.exception()
                if exc is not None:
                    log.warning("Board inform reaction task failed: %s", exc)

        task.add_done_callback(_done)


__all__ = [
    "BoardAmbiguousHandleError",
    "BoardConflictError",
    "BoardError",
    "BoardForbiddenError",
    "BoardNotFoundError",
    "BoardService",
    "DEFAULT_RUNNER_BY_LANE",
    "build_decision_request",
    "cleanup_card_filesystem_resources",
    "evaluation_to_validity_dict",
    "validate_board_artifact_dir",
]
