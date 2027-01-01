"""Uniform typed CLI (`board-stage`) for all 8 Principal Work Board stage DAGs.

Eliminates raw HTTP/curl/jq glue in Dagu YAML by providing typed subcommands:
- ``authorize``: fail-closed Postgres proof-of-dispatch check (<= 5s)
- ``complete``: report stage outcome + typed artifacts (and ``DAG_FAILED_STEPS``) back to Gateway
- ``intake``: fail-closed ``tiny`` privacy pre-classification + sanitized spec staging
- ``plan``: structured plan generation -> ``<work_root>/plans/<PL-uuidv7>.json``
- ``build``: isolated git worktree (or non-coding deliverable) execution with revision context
- ``verify-deterministic``: Step 1 tests (with empty-suite guard) + ``git diff`` -> ``changes.patch`` + ``diff.html``
- ``verify-audit``: Step 2 fresh-context criterion audit -> ``goal-evidence.{json,md}``
- ``ship``: 0-LLM deterministic merge, worktree cleanup, and LOCAL LifeOS memory note
- ``list-ideas``: fail-open formatter for pending batched Ideas (used by morning-brief)
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal, cast

import httpx

from mypai.defaults import (
    DEFAULT_BUILD_PRINT_TIMEOUT,
    DEFAULT_EMBED_MODEL,
    default_cloud_work_root,
    default_lifeos_cwd,
    default_local_work_root,
    normalize_router_base_url,
    resolve_gateway_url,
)
from mypai.gateway.board_schemas import (
    ERROR_CLASSES,
    VERIFY_STOP_REASONS,
    BoardAuthorizeStageRequest,
    BoardLane,
    BoardPrivacyScope,
    BoardStage,
    BoardStageCompleteRequest,
    ErrorClass,
    GoalCriterionResult,
    GoalEvidencePayload,
    GoalStatus,
    TestCommandResult,
    TestEvidencePayload,
    TestStatus,
    VerifyStopReason,
    parse_revisions_json,
    parse_stage_routes,
    resolve_card_work_root_for_scope,
    validate_lane_runner,
)
from mypai.gateway.config import DecisionConfidence
from mypai.gateway.schemas import BoardDedupProposal
from mypai.http_clients import extract_openai_choice_text, strip_code_fence
from mypai.ids import new_plan_id, short_handle
from mypai.prompts import load_prompt_asset

AUTHORIZE_TIMEOUT_SECONDS = 5.0
COMPLETE_TIMEOUT_SECONDS = 45.0
DEFAULT_TEST_CMD_TIMEOUT_SECONDS = 300.0
DEFAULT_BUILD_HEARTBEAT_SECONDS = 60.0
AGY_PROBE_TIMEOUT_SECONDS = 20.0
MAX_PATCH_AUDIT_CHARS = 24_000
MAX_RESULT_AUDIT_CHARS = 16_000
MAX_PROVE_AUDIT_CHARS = 8_000
MAX_CMD_OUTPUT_EXCERPT_CHARS = 4_000
MAX_ERROR_DETAIL_CHARS = 7_500

_EMPTY_TEST_SUITE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bcollected 0 items\b", re.IGNORECASE),
    re.compile(r"\bno tests ran\b", re.IGNORECASE),
    re.compile(r"\b0 tests ran\b", re.IGNORECASE),
    re.compile(r"\b0 passed,\s*\d+\s+skipped\b", re.IGNORECASE),
)

_PRIVATE_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:~|/home/[^/\s]+)/agent-private/lifeos[^\s\"')]*", re.IGNORECASE),
    re.compile(r"\$\{?LIFEOS_(?:CWD|CONFIG_DIR|DIR)\}?[^\s\"')]*", re.IGNORECASE),
    re.compile(r"(?:^|\s)(?:LIFEOS/)?(?:USER|PIM|MEMORY|RELAY)/[^\s\"')]*", re.IGNORECASE),
)

INTAKE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 240},
        "privacy_scope": {"type": "string", "enum": ["private_required", "non_private"]},
        "priority": {"type": "integer", "minimum": 0, "maximum": 10000},
        "risk_level": {"type": "string", "enum": ["low", "high"]},
        "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
        "sanitized_description": {"type": "string", "maxLength": 10000},
    },
    "required": ["title", "privacy_scope", "priority", "risk_level", "summary"],
    "additionalProperties": False,
}

PLAN_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "goal": {"type": "string", "minLength": 1},
        "acceptance_criteria": {
            "type": "array",
            "items": {"type": "string", "minLength": 1},
            "minItems": 1,
        },
        "test_commands": {
            "type": "array",
            "items": {"type": "string"},
        },
        "risk_level": {"type": "string", "enum": ["low", "high"]},
        "files_to_touch": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["goal", "acceptance_criteria", "test_commands", "risk_level", "files_to_touch"],
    "additionalProperties": False,
}

DEDUP_DEFAULT_THRESHOLD = 0.84
DEDUP_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "is_duplicate": {"type": "boolean"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "recommended_target_id": {"type": "string", "minLength": 1},
        "reason": {"type": "string", "minLength": 1},
    },
    "required": ["is_duplicate", "confidence", "recommended_target_id", "reason"],
    "additionalProperties": False,
}

GOAL_AUDIT_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "goal_status": {"type": "string", "enum": ["pass", "partial", "fail"]},
        "summary": {"type": "string"},
        "criteria": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "criterion": {"type": "string"},
                    "verdict": {"type": "string", "enum": ["PASS", "FAIL", "UNVERIFIED"]},
                    "evidence": {"type": "string"},
                },
                "required": ["criterion", "verdict", "evidence"],
                "additionalProperties": False,
            },
        },
        "notes": {
            "type": "array",
            "items": {"type": "string"},
        },
    },
    "required": ["goal_status", "summary", "criteria", "notes"],
    "additionalProperties": False,
}


class BoardStageError(RuntimeError):
    """Fail-closed operational error raised by board-stage subcommands."""

    def __init__(self, message: str, *, error_class: ErrorClass | None = None) -> None:
        super().__init__(message)
        self.error_class: ErrorClass | None = error_class


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_gateway_url(explicit: str | None, env: Mapping[str, str]) -> str:
    return resolve_gateway_url(explicit, env=env)


def _require_gateway_token(env: Mapping[str, str]) -> str:
    token = (env.get("MYPAI_GATEWAY_TOKEN") or "").strip()
    if not token:
        raise BoardStageError("MYPAI_GATEWAY_TOKEN is not set")
    return token


def _resolve_bin(name: str, env: Mapping[str, str], env_override: str | None = None) -> str:
    if env_override:
        override = (env.get(env_override) or "").strip()
        if override:
            return override
    found = shutil.which(name, path=env.get("PATH"))
    if found:
        return found
    repo_bin = Path(__file__).resolve().parents[3] / "bin" / name
    if repo_bin.is_file() and os.access(repo_bin, os.X_OK):
        return str(repo_bin)
    return name


def _normalize_stage_lane(raw: str, *, allow_auto: bool = False) -> str:
    cleaned = raw.strip().upper()
    if allow_auto and cleaned in ("", "AUTO"):
        return "AUTO"
    if cleaned not in ("LOCAL", "CLOUD"):
        raise BoardStageError(f"Invalid stage lane {raw!r}; expected LOCAL or CLOUD")
    return cleaned


def _card_privacy_scope(card: Mapping[str, Any] | None) -> BoardPrivacyScope:
    raw = str((card or {}).get("privacy_scope") or "private_required").strip().lower()
    return "non_private" if raw == "non_private" else "private_required"


def _card_stage_runner(
    card: Mapping[str, Any] | None,
    stage: BoardStage,
    stage_lane: BoardLane,
    explicit_runner: str | None = None,
) -> str:
    if explicit_runner and explicit_runner.strip():
        return validate_lane_runner(stage_lane, explicit_runner)
    if card is not None and isinstance(card.get("stage_routes"), dict):
        scope = _card_privacy_scope(card)
        routes = parse_stage_routes(card.get("stage_routes"), scope)
        route = routes.for_stage(stage)
        if route.lane == stage_lane:
            return route.runner
    return validate_lane_runner(stage_lane, None)


def _resolve_stage_llm_lane(
    privacy_scope: BoardPrivacyScope,
    stage_lane: BoardLane,
    requested_llm_lane: str | None,
) -> BoardLane:
    """Resolve LLM execution lane for plan/verify stages (strictly fail-closed for private/LOCAL)."""
    requested = _normalize_stage_lane(requested_llm_lane or "AUTO", allow_auto=True)
    if privacy_scope == "private_required" or stage_lane == "LOCAL":
        if requested == "CLOUD":
            raise BoardStageError(
                "Refusing --llm-lane CLOUD for a private_required or LOCAL-routed stage "
                "(private data must never leave local inference)"
            )
        return "LOCAL"
    if requested == "LOCAL":
        return "LOCAL"
    return "CLOUD"


def _sanitize_non_private_text(text: str) -> str:
    """Strip any private LifeOS/PIM paths from text before staging into non_private work root."""
    cleaned = text
    for pattern in _PRIVATE_PATH_PATTERNS:
        cleaned = pattern.sub("[REDACTED_LOCAL_PATH]", cleaned)
    return cleaned.strip()


def _format_revision_context(card: Mapping[str, Any], *, for_stage: BoardStage) -> str:
    """Format structured Principal revision feedback from revisions_json for plan/build prompts."""
    revisions = parse_revisions_json(card.get("revisions_json"))
    lines: list[str] = []
    if revisions:
        latest = revisions[-1]
        rev_no = latest.get("revision_no", len(revisions))
        kind = str(latest.get("kind") or "adjust")
        fb = str(latest.get("feedback") or "").strip()
        base_sha = str(latest.get("base_commit_sha") or "").strip()
        lines.append(f"Principal Revision #{rev_no} (kind={kind}):")
        if fb:
            lines.append(fb)
        if base_sha:
            lines.append(f"Previous Build Commit SHA: {base_sha}")
        if for_stage == "plan" and kind == "extend":
            branch = str(card.get("branch_name") or "").strip()
            wt = str(card.get("worktree_path") or "").strip()
            lines.append(
                f"Extension Context: preserve existing branch ({branch or 'none'}) "
                f"and worktree ({wt or 'none'}) as the baseline."
            )
        elif for_stage == "build" and kind in ("adjust", "extend"):
            lines.append(
                "Build Instruction: apply this incremental revision directly on top of the "
                "existing worktree commits without discarding prior verified work."
            )
        return "\n" + "\n".join(lines) + "\n"

    meta = card.get("metadata")
    if isinstance(meta, dict) and meta.get("latest_feedback"):
        return f"\nPrincipal Feedback from Previous Attempt:\n{meta['latest_feedback']}\n"
    return ""


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        raise BoardStageError(f"JSON file not found: {path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BoardStageError(f"Invalid JSON in {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise BoardStageError(f"Expected JSON object in {path}")
    return data


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def _default_work_roots(env: Mapping[str, str]) -> tuple[Path, Path]:
    return default_local_work_root(env=env), default_cloud_work_root(env=env)


def _board_stage_telemetry_env(
    env: Mapping[str, str],
    *,
    source: str,
    card_id: str | None = None,
) -> dict[str, str]:
    """Enrich child runner env with Dagu session_id and card-scoped title for live Sessions telemetry."""
    child_env = dict(env)
    dag_name = (child_env.get("DAG_NAME") or "").strip()
    if not dag_name and source.startswith("workflow:"):
        dag_name = source.split(":", 1)[1].strip()
    dag_run_id = (child_env.get("DAG_RUN_ID") or "").strip()
    if dag_name and dag_run_id and not (child_env.get("MYPAI_SESSION_ID") or "").strip():
        child_env["MYPAI_SESSION_ID"] = f"dagu:{dag_name}:{dag_run_id}"
    if not (child_env.get("MYPAI_SESSION_TITLE") or "").strip():
        parts: list[str] = []
        if card_id:
            parts.append(short_handle(card_id))
        if dag_name:
            parts.append(dag_name)
        if parts:
            child_env["MYPAI_SESSION_TITLE"] = " · ".join(parts)
    return child_env


_ORIG_SUBPROCESS_RUN = subprocess.run


def _terminate_process_group(proc: subprocess.Popen[Any], *, grace_seconds: float = 5.0) -> None:
    """Terminate an entire process group cleanly (SIGTERM -> SIGKILL) so child tools are never orphaned."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=grace_seconds)
    except subprocess.TimeoutExpired:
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
            proc.wait(timeout=2.0)
        except Exception:
            pass


def _run_llm_json(
    *,
    stage_lane: BoardLane,
    runner: str | None,
    schema: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    source: str,
    timeout: float,
    env: Mapping[str, str],
    cwd: Path | None = None,
    local_role: str = "chat",
    local_model: str | None = None,
    card_id: str | None = None,
) -> dict[str, Any]:
    llm_bin = _resolve_bin("llm-call", env, env_override="MYPAI_LLM_CALL_BIN")
    cmd: list[str] = [llm_bin]
    if stage_lane == "LOCAL":
        cmd.extend(["--local", "--role", local_role])
        if local_model:
            cmd.extend(["--model", local_model])
    else:
        resolved_runner = validate_lane_runner("CLOUD", runner)
        llm_runner = "omp" if resolved_runner == "omp-cloud" else "agy"
        cmd.extend(["--cloud", "--runner", llm_runner])
    cmd.extend(
        [
            "--json-schema",
            json.dumps(schema, separators=(",", ":"), ensure_ascii=False),
            "--system",
            system_prompt,
            "--timeout",
            str(int(timeout)),
            "--source",
            source,
            "--json",
            "-",
        ]
    )
    llm_cwd = str(cwd) if cwd is not None and cwd.is_dir() else None
    llm_env = _board_stage_telemetry_env(env, source=source, card_id=card_id)
    llm_timeout = timeout + 30.0
    if subprocess.run is not _ORIG_SUBPROCESS_RUN:
        proc = subprocess.run(
            cmd,
            input=user_prompt,
            capture_output=True,
            text=True,
            cwd=llm_cwd,
            env=llm_env,
            timeout=llm_timeout,
        )
        rc = proc.returncode
        stdout_text = proc.stdout
        stderr_text = proc.stderr
    else:
        llm_proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=llm_cwd,
            env=llm_env,
            start_new_session=True,
        )
        try:
            stdout_text, stderr_text = llm_proc.communicate(input=user_prompt, timeout=llm_timeout)
            rc = llm_proc.returncode
        except subprocess.TimeoutExpired:
            _terminate_process_group(llm_proc, grace_seconds=2.0)
            raise BoardStageError(
                f"llm-call timed out after {llm_timeout:.0f}s",
                error_class="timeout",
            ) from None
    if rc != 0:
        detail = (stderr_text or stdout_text).strip()[:500]
        raise BoardStageError(f"llm-call failed (rc={rc}): {detail}")
    raw = stdout_text.strip()
    if not raw:
        raise BoardStageError("llm-call returned empty output")
    try:
        envelope = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise BoardStageError(f"llm-call returned non-JSON output: {raw[:300]}") from exc
    if isinstance(envelope, dict) and isinstance(envelope.get("parsed"), dict):
        return cast(dict[str, Any], envelope["parsed"])
    if isinstance(envelope, dict) and isinstance(envelope.get("text"), str):
        try:
            parsed = json.loads(envelope["text"])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as exc:
            raise BoardStageError(f"llm-call text is not valid JSON: {exc}") from exc
    if isinstance(envelope, dict):
        return envelope
    raise BoardStageError("llm-call output did not contain a JSON object")


def _run_git(
    repo_or_wt: Path,
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_or_wt), *args],
        capture_output=True,
        text=True,
        env=dict(env),
    )
    if check and proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:500]
        raise BoardStageError(f"git {' '.join(args)} failed (rc={proc.returncode}): {detail}")
    return proc


def _is_git_dir(path: Path, env: Mapping[str, str]) -> bool:
    if not path.is_dir():
        return False
    proc = _run_git(path, ["rev-parse", "--is-inside-work-tree"], env=env, check=False)
    return proc.returncode == 0 and proc.stdout.strip().lower() == "true"


def _registered_worktree_for_branch(
    repo_dir: Path, branch_name: str, env: Mapping[str, str]
) -> Path | None:
    """Path of the worktree that has *branch_name* checked out in *repo_dir*, if any."""
    proc = _run_git(repo_dir, ["worktree", "list", "--porcelain"], env=env, check=False)
    if proc.returncode != 0:
        return None
    current: Path | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            current = Path(line[len("worktree ") :].strip())
        elif line == f"branch refs/heads/{branch_name}" and current is not None:
            return current
    return None


def _is_within_work_board_roots(path: Path, env: Mapping[str, str]) -> bool:
    local_base, cloud_base = _default_work_roots(env)
    allowed = tuple(root.expanduser().resolve() for root in (local_base, cloud_base))
    resolved = path.expanduser().resolve()
    return any(resolved == root or resolved.is_relative_to(root) for root in allowed)


def _adopt_existing_worktree(
    repo_dir: Path, branch_name: str, target: Path, env: Mapping[str, str]
) -> Path | None:
    """Return the card's existing checkout of *branch_name* when one is registered.

    A git branch can only be checked out in one worktree at a time. The Work Board work root
    is derived from ``privacy_scope``, so moving a card between lanes (LOCAL <-> CLOUD) points
    ``build`` at a second base directory; creating a worktree there for the branch an earlier
    lane already checked out fails with rc=128, and every re-trigger stalls identically. The
    card's own checkout is adopted instead — same card, same branch, prior verified commits kept.
    A registration whose directory is gone or corrupted is pruned/cleaned so a fresh worktree
    can be created cleanly on retry.
    """
    _run_git(repo_dir, ["worktree", "prune"], env=env, check=False)
    registered = _registered_worktree_for_branch(repo_dir, branch_name, env)
    if registered is None or registered.resolve() == target.resolve():
        return None
    if not _is_git_dir(registered, env):
        if registered.exists() and _is_within_work_board_roots(registered, env):
            shutil.rmtree(registered, ignore_errors=True)
        _run_git(repo_dir, ["worktree", "prune"], env=env, check=False)
        return None
    if not _is_within_work_board_roots(registered, env):
        local_base, cloud_base = _default_work_roots(env)
        allowed = tuple(root.expanduser().resolve() for root in (local_base, cloud_base))
        raise BoardStageError(
            f"branch {branch_name!r} is checked out at {registered.resolve()}, which sits outside the "
            f"Work Board roots ({', '.join(str(root) for root in allowed)})"
        )
    return registered.resolve()


def _ensure_build_worktree(
    *,
    repo_dir: Path,
    work_root: Path,
    worktree_dir: Path,
    branch_name: str,
    base_commit_sha: str,
    env: Mapping[str, str],
) -> tuple[Path, str, bool]:
    """Idempotently prepare or reuse the card's build worktree without retry collisions.

    Returns ``(effective_worktree_dir, effective_base_commit_sha, adopted)``.
    """
    _run_git(repo_dir, ["worktree", "prune"], env=env, check=False)

    adopted_worktree = _adopt_existing_worktree(repo_dir, branch_name, worktree_dir, env)
    if adopted_worktree is not None:
        worktree_dir = adopted_worktree

    resolved_work_root = work_root.expanduser().resolve()
    if _is_git_dir(worktree_dir, env):
        current_branch = _run_git(
            worktree_dir, ["rev-parse", "--abbrev-ref", "HEAD"], env=env, check=False
        ).stdout.strip()
        if current_branch and current_branch != branch_name:
            branch_exists = (
                _run_git(
                    repo_dir,
                    ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
                    env=env,
                    check=False,
                ).returncode
                == 0
            )
            if branch_exists:
                _run_git(worktree_dir, ["checkout", branch_name], env=env)
            else:
                target_sha = (
                    base_commit_sha
                    or _run_git(worktree_dir, ["rev-parse", "HEAD"], env=env).stdout.strip()
                )
                _run_git(worktree_dir, ["checkout", "-b", branch_name, target_sha], env=env)
        if not base_commit_sha:
            base_commit_sha = _run_git(worktree_dir, ["rev-parse", "HEAD"], env=env).stdout.strip()
        return worktree_dir, base_commit_sha, adopted_worktree is not None

    # Clean up stale/partial non-git directory at worktree_dir left behind by an interrupted attempt
    if worktree_dir.exists() or worktree_dir.is_symlink():
        resolved_wt = worktree_dir.expanduser().resolve()
        if resolved_wt == resolved_work_root or not resolved_wt.is_relative_to(resolved_work_root):
            raise BoardStageError(
                f"Refusing to clean stale worktree path outside work_root: {worktree_dir}"
            )
        _run_git(
            repo_dir, ["worktree", "remove", "--force", str(worktree_dir)], env=env, check=False
        )
        if worktree_dir.is_symlink() or worktree_dir.is_file():
            worktree_dir.unlink(missing_ok=True)
        elif worktree_dir.is_dir():
            shutil.rmtree(worktree_dir)
        _run_git(repo_dir, ["worktree", "prune"], env=env, check=False)

    if not base_commit_sha:
        base_commit_sha = _run_git(repo_dir, ["rev-parse", "HEAD"], env=env).stdout.strip()
    worktree_dir.parent.mkdir(parents=True, exist_ok=True)
    branch_check = _run_git(
        repo_dir,
        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch_name}"],
        env=env,
        check=False,
    )
    if branch_check.returncode == 0:
        _run_git(repo_dir, ["worktree", "add", str(worktree_dir), branch_name], env=env)
    else:
        _run_git(
            repo_dir,
            ["worktree", "add", "-b", branch_name, str(worktree_dir), base_commit_sha],
            env=env,
        )
    return worktree_dir, base_commit_sha, False


def cmd_authorize(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    stage = cast(BoardStage, args.stage)
    stage_lane = cast(BoardLane, _normalize_stage_lane(args.stage_lane))
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = _require_gateway_token(env)

    owned_client = client is None
    http_client = client or httpx.Client(timeout=AUTHORIZE_TIMEOUT_SECONDS)
    try:
        req_model = BoardAuthorizeStageRequest(
            stage=stage,
            lane=stage_lane,
            dagu_run_id=args.run_id,
            token=(args.token or "").strip() or None,
        )
        try:
            resp = http_client.post(
                f"{gateway_url}/internal/board/cards/{args.card_id}/authorize-stage",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=req_model.model_dump(exclude_none=True),
                timeout=AUTHORIZE_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise BoardStageError(f"authorize-stage request failed: {exc}") from exc

        if resp.status_code != 200:
            raise BoardStageError(
                f"authorize-stage rejected (HTTP {resp.status_code}): {resp.text[:400]}"
            )
        try:
            body = resp.json()
        except ValueError as exc:
            raise BoardStageError("authorize-stage returned invalid JSON") from exc

        if not isinstance(body, dict) or body.get("ok") is not True:
            raise BoardStageError(f"authorize-stage denied: {body}")

        card = body.get("card")
        if not isinstance(card, dict):
            raise BoardStageError("authorize-stage response missing card payload")

        scope = _card_privacy_scope(card)
        routes = parse_stage_routes(card.get("stage_routes"), scope)
        expected_route = routes.for_stage(stage)
        if (scope == "private_required" and stage_lane != "LOCAL") or (
            expected_route.lane != stage_lane
        ):
            raise BoardStageError(
                f"Cross-lane guard violation for stage {stage!r}: "
                f"privacy_scope={scope}, expected {expected_route.lane}, requested {stage_lane!r}"
            )

        work_root_raw = str(body.get("work_root") or "").strip()
        if not work_root_raw:
            local_root, cloud_root = _default_work_roots(env)
            work_root_raw = str(
                resolve_card_work_root_for_scope(
                    scope,
                    str(card.get("id") or args.card_id),
                    local_work_root=local_root,
                    cloud_work_root=cloud_root,
                )
            )

        if args.output_card:
            _write_json_file(Path(args.output_card), card)
        if args.write_run_card:
            run_card_path = Path(work_root_raw) / ".runs" / args.run_id / "card.json"
            _write_json_file(run_card_path, card)

        return {
            "ok": True,
            "card": card,
            "privacy_scope": scope,
            "stage_lane": stage_lane,
            "stage_runner": expected_route.runner,
            "work_root": work_root_raw,
        }
    finally:
        if owned_client:
            http_client.close()


def _format_failure_error(
    raw_error: str | None,
    failed_steps: str | None,
    *,
    env: Mapping[str, str],
) -> str | None:
    err_text = (raw_error or "").strip()
    steps = (
        failed_steps if failed_steps is not None else env.get("DAG_FAILED_STEPS") or ""
    ).strip()
    if steps and steps.lower() != "unknown" and steps not in err_text:
        if err_text:
            err_text = f"{err_text} [failed_steps={steps}]"
        else:
            err_text = f"Stage failed (failed_steps={steps})"
    return err_text or None


def _read_bounded_error_tail(path: Path, *, max_chars: int = MAX_ERROR_DETAIL_CHARS) -> str:
    """Read the bounded UTF-8 tail of a stage error log file (returns '' if missing/unreadable)."""
    if not path.is_file():
        return ""
    try:
        raw = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if not raw:
        return ""
    if len(raw) <= max_chars:
        return raw
    return raw[-max_chars:]


def _infer_error_class(
    explicit: str | None,
    *,
    error_msg: str | None,
    error_detail: str | None,
) -> ErrorClass | None:
    if explicit and explicit.strip():
        cleaned = explicit.strip()
        if cleaned not in ERROR_CLASSES:
            raise BoardStageError(
                f"Invalid --error-class {cleaned!r}; expected one of: {', '.join(sorted(ERROR_CLASSES))}"
            )
        return cast(ErrorClass, cleaned)
    combined = f"{error_msg or ''}\n{error_detail or ''}".lower()
    if "runner unavailable: headless-agy probe failed" in combined:
        return "infra_unavailable"
    return None


def cmd_complete(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    stage = cast(BoardStage, args.stage)
    stage_lane = cast(BoardLane, _normalize_stage_lane(args.stage_lane))
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = _require_gateway_token(env)

    artifacts: dict[str, Any] = {}
    if args.payload_file:
        pfile = Path(args.payload_file)
        if pfile.is_file():
            artifacts.update(_read_json_file(pfile))
        elif args.outcome == "ok":
            raise BoardStageError(f"Payload file not found: {pfile}")
    if args.payload_json:
        try:
            parsed_inline = json.loads(args.payload_json)
        except json.JSONDecodeError as exc:
            raise BoardStageError(f"Invalid --payload-json: {exc}") from exc
        if not isinstance(parsed_inline, dict):
            raise BoardStageError("--payload-json must decode to a JSON object")
        artifacts.update(parsed_inline)

    error_msg: str | None = None
    if args.outcome == "fail":
        error_msg = _format_failure_error(
            args.error,
            getattr(args, "failed_steps", None),
            env=env,
        )
    elif args.error:
        error_msg = args.error.strip() or None

    detail_parts: list[str] = []
    raw_error_detail = getattr(args, "error_detail", None)
    if isinstance(raw_error_detail, str) and raw_error_detail.strip():
        detail_parts.append(raw_error_detail.strip())
    raw_error_file = getattr(args, "error_file", None)
    if isinstance(raw_error_file, str) and raw_error_file.strip():
        tail = _read_bounded_error_tail(Path(raw_error_file).expanduser())
        if tail:
            detail_parts.append(tail)
    error_detail: str | None = (
        "\n\n".join(detail_parts)[-MAX_ERROR_DETAIL_CHARS:] if detail_parts else None
    )

    error_class = _infer_error_class(
        getattr(args, "error_class", None),
        error_msg=error_msg,
        error_detail=error_detail,
    )

    owned_client = client is None
    http_client = client or httpx.Client(timeout=COMPLETE_TIMEOUT_SECONDS)
    try:
        req_model = BoardStageCompleteRequest(
            stage=stage,
            lane=stage_lane,
            dagu_run_id=args.run_id,
            outcome=args.outcome,
            artifacts=artifacts,
            error=error_msg,
            error_class=error_class,
            error_detail=error_detail,
        )
        try:
            resp = http_client.post(
                f"{gateway_url}/internal/board/cards/{args.card_id}/stage-complete",
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": "application/json",
                },
                json=req_model.model_dump(exclude_none=True),
                timeout=COMPLETE_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError as exc:
            raise BoardStageError(f"stage-complete request failed: {exc}") from exc

        if resp.status_code != 200:
            raise BoardStageError(
                f"stage-complete rejected (HTTP {resp.status_code}): {resp.text[:400]}"
            )
        try:
            body = resp.json()
        except ValueError as exc:
            raise BoardStageError("stage-complete returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise BoardStageError("stage-complete returned non-object JSON")
        return body
    finally:
        if owned_client:
            http_client.close()


def cmd_intake(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    """Fail-closed ``tiny`` privacy pre-classification & sanitized spec staging."""
    card = _read_json_file(Path(args.card_json))
    orig_scope = _card_privacy_scope(card)
    orig_source = str(card.get("source") or "principal").strip().lower()
    orig_risk = str(card.get("risk_level") or "low").strip().lower()
    orig_priority = int(card.get("priority", 100))
    orig_title = str(card.get("title") or args.card_id).strip()[:240]
    orig_desc = str(card.get("description") or "").strip()

    prompt = (
        f"Classify the privacy scope, risk level, and priority of this Principal Work Board idea.\n\n"
        f"Card ID: {args.card_id}\n"
        f"Original Title: {orig_title}\n"
        f"Source: {orig_source}\n"
        f"Current Privacy Scope: {orig_scope}\n"
        f"Repo Path: {card.get('repo_path') or 'none'}\n"
        f"Description:\n{orig_desc}\n\n"
        f"Rules (FAIL CLOSED):\n"
        f"- Return privacy_scope='private_required' if the task mentions personal/LifeOS/PIM data, "
        f"emails, calendars, contacts, health, finances, private files, credentials, or is ambiguous.\n"
        f"- Return privacy_scope='non_private' ONLY if the task is strictly public/generic coding or "
        f"research with zero private LifeOS/PIM content.\n"
        f"- When privacy_scope='non_private', also provide sanitized_description stripped of any private paths.\n"
        f"- Mark risk_level='high' if destructive, security-sensitive, or modifying core infra.\n"
        f"- Priority is 0..10000 (default 100; >=200 is high urgency)."
    )

    parsed: dict[str, Any] = {}
    classifier_error: str | None = None
    try:
        system_prompt = load_prompt_asset("board-privacy-classifier.md")
        parsed = _run_llm_json(
            stage_lane="LOCAL",
            runner="lifeos-local",
            schema=INTAKE_JSON_SCHEMA,
            system_prompt=system_prompt,
            user_prompt=prompt,
            source="workflow:intake-local",
            timeout=90.0,
            env=env,
            local_role="tiny",
            local_model="tiny",
            card_id=args.card_id,
        )
    except (BoardStageError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
        classifier_error = str(exc)[:300]

    raw_proposed = str(parsed.get("privacy_scope") or "").strip().lower()
    raw_repo_path = str(card.get("repo_path") or "").strip()
    repo_is_private = bool(
        raw_repo_path
        and (
            _sanitize_non_private_text(raw_repo_path) != raw_repo_path
            or "agent-private" in raw_repo_path.lower()
        )
    )
    # Fail closed: error, ambiguous output, LifeOS source, private repo_path, or already private_required
    if (
        classifier_error is not None
        or orig_scope == "private_required"
        or orig_source == "lifeos"
        or repo_is_private
        or raw_proposed != "non_private"
    ):
        proposed_scope: BoardPrivacyScope = "private_required"
    else:
        proposed_scope = "non_private"

    risk_level = str(parsed.get("risk_level") or orig_risk or "low").strip().lower()
    if risk_level not in ("low", "high"):
        risk_level = "low"
    if orig_risk == "high":
        risk_level = "high"

    try:
        priority = max(0, min(10000, int(parsed.get("priority", orig_priority))))
    except (TypeError, ValueError):
        priority = max(0, min(10000, orig_priority))

    title = str(parsed.get("title") or orig_title).strip()[:240]
    if classifier_error is not None:
        summary = f"Fail-closed private_required (classifier fallback: {classifier_error})"[:2000]
    else:
        summary = str(parsed.get("summary") or orig_desc or title).strip()[:2000]

    sanitized_spec_path: str | None = None
    if proposed_scope == "non_private":
        sanitized_title = _sanitize_non_private_text(title) or args.card_id
        raw_san_desc = str(parsed.get("sanitized_description") or orig_desc)
        sanitized_desc = _sanitize_non_private_text(raw_san_desc)
        sanitized_summary = _sanitize_non_private_text(summary)
        _, cloud_root_base = _default_work_roots(env)
        non_priv_root = cloud_root_base.expanduser().resolve() / args.card_id
        spec_path = non_priv_root / "card-spec.json"
        _write_json_file(
            spec_path,
            {
                "id": args.card_id,
                "title": sanitized_title,
                "description": sanitized_desc,
                "summary": sanitized_summary,
                "privacy_scope": "non_private",
                "priority": priority,
                "risk_level": risk_level,
                "repo_path": card.get("repo_path"),
                "sanitized_at": _iso_utc_now(),
            },
        )
        sanitized_spec_path = str(spec_path)
        title = sanitized_title
        summary = sanitized_summary

    payload: dict[str, Any] = {
        "title": title,
        "privacy_scope": proposed_scope,
        "priority": priority,
        "risk_level": risk_level,
        "summary": summary,
    }
    if sanitized_spec_path is not None:
        payload["sanitized_spec_path"] = sanitized_spec_path
    if classifier_error is not None:
        payload["classifier_fallback"] = True
    if args.output_payload:
        _write_json_file(Path(args.output_payload), payload)
    return payload


def cmd_plan(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    stage_lane = cast(BoardLane, _normalize_stage_lane(args.stage_lane))
    card = _read_json_file(Path(args.card_json))
    privacy_scope = _card_privacy_scope(card)
    runner = _card_stage_runner(card, "plan", stage_lane, args.runner)
    effective_llm_lane = _resolve_stage_llm_lane(
        privacy_scope,
        stage_lane,
        getattr(args, "llm_lane", None),
    )
    effective_llm_runner = "lifeos-local" if effective_llm_lane == "LOCAL" else runner
    work_root = Path(args.work_root)

    revision_block = _format_revision_context(card, for_stage="plan")

    prompt = (
        f"Create a concise, concrete execution plan for this Work Board card.\n\n"
        f"Card ID: {args.card_id}\n"
        f"Privacy Scope: {privacy_scope}\n"
        f"Stage Lane: {stage_lane} (runner: {runner})\n"
        f"Title: {card.get('title', '')}\n"
        f"Repo Path: {card.get('repo_path') or 'none (non-coding deliverable)'}\n"
        f"Current Risk Level: {card.get('risk_level', 'low')}\n"
        f"Description:\n{card.get('description', '')}\n"
        f"{revision_block}\n"
        f"Requirements:\n"
        f"- Define a clear goal and verifiable acceptance_criteria (at least 1).\n"
        f"- Include deterministic test_commands (relative shell commands run directly inside the isolated worktree root; NEVER 'cd' to an absolute repo_path; empty list for non-coding cards).\n"
        f"- List expected files_to_touch.\n"
        f"- Set risk_level to 'high' if changes affect security, auth, data migrations, system services, or external side effects."
    )

    repo_path_str = str(card.get("repo_path") or "").strip()
    plan_cwd = Path(repo_path_str).expanduser() if repo_path_str else None
    source = f"workflow:plan-{'local' if stage_lane == 'LOCAL' else 'cloud'}"
    parsed = _run_llm_json(
        stage_lane=effective_llm_lane,
        runner=effective_llm_runner,
        schema=PLAN_JSON_SCHEMA,
        system_prompt=load_prompt_asset("board-planner.md"),
        user_prompt=prompt,
        source=source,
        timeout=240.0,
        env=env,
        cwd=plan_cwd,
        card_id=args.card_id,
    )

    goal = str(parsed.get("goal") or "").strip()
    criteria = [str(c).strip() for c in (parsed.get("acceptance_criteria") or []) if str(c).strip()]
    if not goal or not criteria:
        raise BoardStageError("Planner returned empty goal or acceptance_criteria")
    test_commands = [str(c).strip() for c in (parsed.get("test_commands") or []) if str(c).strip()]
    files_to_touch = [
        str(f).strip() for f in (parsed.get("files_to_touch") or []) if str(f).strip()
    ]
    risk_level = str(parsed.get("risk_level") or "low").strip().lower()
    if risk_level not in ("low", "high"):
        risk_level = "low"
    if str(card.get("risk_level") or "").lower() == "high":
        risk_level = "high"

    plan_base_commit_sha: str | None = None
    if plan_cwd is not None and _is_git_dir(plan_cwd, env):
        head_proc = _run_git(plan_cwd, ["rev-parse", "HEAD"], env=env, check=False)
        if head_proc.returncode == 0 and head_proc.stdout.strip():
            plan_base_commit_sha = head_proc.stdout.strip()

    plan_id = new_plan_id()
    plan_doc = {
        "plan_id": plan_id,
        "card_id": args.card_id,
        "privacy_scope": privacy_scope,
        "stage_lane": stage_lane,
        "runner": runner,
        "plan_llm_lane": effective_llm_lane,
        "plan_base_commit_sha": plan_base_commit_sha,
        "goal": goal,
        "acceptance_criteria": criteria,
        "test_commands": test_commands,
        "risk_level": risk_level,
        "files_to_touch": files_to_touch,
        "created_at": _iso_utc_now(),
    }
    plan_path = work_root / "plans" / f"{plan_id}.json"
    _write_json_file(plan_path, plan_doc)

    payload: dict[str, Any] = {
        "plan_id": plan_id,
        "risk_level": risk_level,
        "plan_path": str(plan_path),
    }
    if plan_base_commit_sha:
        payload["plan_base_commit_sha"] = plan_base_commit_sha
    if args.output_payload:
        _write_json_file(Path(args.output_payload), payload)
    return payload


def _parse_duration_seconds(raw: str, *, default_seconds: float = 1200.0) -> float:
    cleaned = raw.strip().lower()
    m = re.fullmatch(r"(\d+(?:\.\d+)?)\s*(s|m|h)?", cleaned)
    if not m:
        return default_seconds
    val = float(m.group(1))
    unit = m.group(2) or "s"
    if unit == "h":
        return val * 3600.0
    if unit == "m":
        return val * 60.0
    return val


def _probe_agy_runner(agy_bin: str, *, env: Mapping[str, str]) -> None:
    """Run ``agy-call --probe`` before dispatching a CLOUD agy build; fail fast with infra_unavailable."""
    try:
        proc = subprocess.run(
            [agy_bin, "--probe"],
            capture_output=True,
            text=True,
            env=dict(env),
            timeout=AGY_PROBE_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise BoardStageError(
            f"runner unavailable: headless-agy probe failed (timed out after {AGY_PROBE_TIMEOUT_SECONDS:g}s)",
            error_class="infra_unavailable",
        ) from exc
    except OSError as exc:
        raise BoardStageError(
            f"runner unavailable: headless-agy probe failed ({exc})",
            error_class="infra_unavailable",
        ) from exc

    if proc.returncode != 0:
        detail = ""
        raw_out = proc.stdout.strip()
        if raw_out.startswith("{"):
            try:
                parsed = json.loads(raw_out)
                if isinstance(parsed, dict) and isinstance(parsed.get("error"), str):
                    detail = parsed["error"].strip()
            except json.JSONDecodeError:
                pass
        if not detail:
            detail = (proc.stderr or proc.stdout).strip()[:300] or f"rc={proc.returncode}"
        raise BoardStageError(
            f"runner unavailable: headless-agy probe failed ({detail})",
            error_class="infra_unavailable",
        )


def _resolve_heartbeat_seconds(
    explicit: float | None,
    env: Mapping[str, str],
) -> float:
    if explicit is not None:
        return max(0.0, float(explicit))
    raw = (env.get("MYPAI_BOARD_BUILD_HEARTBEAT_SECONDS") or "").strip()
    if raw:
        try:
            return max(0.0, float(raw))
        except ValueError:
            return DEFAULT_BUILD_HEARTBEAT_SECONDS
    return DEFAULT_BUILD_HEARTBEAT_SECONDS


def _classify_build_runner_error(returncode: int, detail: str) -> ErrorClass:
    low = detail.lower()
    if any(
        tok in low
        for tok in (
            "infra_unavailable",
            "runner unavailable",
            "headless-agy probe failed",
            "connection refused",
            "econnrefused",
            "service unavailable",
            "auth expired",
        )
    ):
        return "infra_unavailable"
    if returncode == 124 or any(
        tok in low
        for tok in (
            "deadline_exceeded",
            "timed out",
            "timeout",
            "print-timeout",
            "context deadline exceeded",
        )
    ):
        return "timeout"
    if any(
        tok in low
        for tok in (
            "policy_violation",
            "refusing",
            "hard lane refusal",
            "privacy_scope",
            "not authorized",
        )
    ):
        return "policy_violation"
    return "build_error"


def _invoke_build_runner(
    *,
    stage_lane: BoardLane,
    runner: str,
    worktree_dir: Path,
    prompt: str,
    env: Mapping[str, str],
    print_timeout: str | None = None,
    heartbeat_seconds: float | None = None,
    card_id: str | None = None,
) -> str:
    source = f"workflow:build-{'local' if stage_lane == 'LOCAL' else 'cloud'}"
    resolved_print_timeout = (
        (print_timeout or "").strip()
        or (env.get("MYPAI_BOARD_BUILD_PRINT_TIMEOUT") or "").strip()
        or DEFAULT_BUILD_PRINT_TIMEOUT
    )
    print_timeout_sec = _parse_duration_seconds(resolved_print_timeout)
    proc_timeout = max(1800.0, print_timeout_sec + 120.0)
    hb_interval = _resolve_heartbeat_seconds(heartbeat_seconds, env)

    if stage_lane == "LOCAL":
        omp_bin = _resolve_bin("omp-call", env, env_override="MYPAI_OMP_CALL_BIN")
        cmd = [
            omp_bin,
            "--local",
            "--lifeos",
            "--workflow",
            "--cwd",
            str(worktree_dir),
            "--source",
            source,
            prompt,
        ]
    elif runner == "omp-cloud":
        omp_bin = _resolve_bin("omp-call", env, env_override="MYPAI_OMP_CALL_BIN")
        cmd = [
            omp_bin,
            "--cloud",
            "--workflow",
            "--cwd",
            str(worktree_dir),
            "--source",
            source,
            prompt,
        ]
    else:
        agy_bin = _resolve_bin("agy-call", env, env_override="MYPAI_AGY_CALL_BIN")
        _probe_agy_runner(agy_bin, env=env)
        cmd = [
            agy_bin,
            "--workflow",
            "--dangerously-skip-permissions",
            "--print-timeout",
            resolved_print_timeout,
            "--source",
            source,
            prompt,
        ]

    child_env = _board_stage_telemetry_env(env, source=source, card_id=card_id)
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(worktree_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=child_env,
            start_new_session=True,
        )
    except OSError as exc:
        raise BoardStageError(
            f"Build runner ({runner}) failed to start: {exc}",
            error_class="infra_unavailable",
        ) from exc

    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []

    def _drain(stream: Any, sink: list[str]) -> None:
        if stream is None:
            return
        try:
            for chunk in iter(lambda: stream.read(4096), ""):
                sink.append(chunk)
        finally:
            try:
                stream.close()
            except OSError:
                pass

    t_out = threading.Thread(target=_drain, args=(proc.stdout, stdout_chunks), daemon=True)
    t_err = threading.Thread(target=_drain, args=(proc.stderr, stderr_chunks), daemon=True)
    t_out.start()
    t_err.start()

    started = time.monotonic()
    deadline = started + proc_timeout
    next_heartbeat = started + hb_interval if hb_interval > 0 else float("inf")
    timed_out = False

    while True:
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0:
            timed_out = True
            _terminate_process_group(proc, grace_seconds=5.0)
            break

        wait_slice = remaining
        if hb_interval > 0:
            wait_slice = min(wait_slice, max(0.01, next_heartbeat - now))
        try:
            proc.wait(timeout=wait_slice)
            break
        except subprocess.TimeoutExpired:
            now_after = time.monotonic()
            if hb_interval > 0 and now_after >= next_heartbeat and now_after < deadline:
                elapsed = int(round(now_after - started))
                print(
                    f"[board-stage] build runner ({runner}) heartbeat: "
                    f"elapsed={elapsed}s print_timeout={resolved_print_timeout} pid={proc.pid}",
                    file=sys.stderr,
                    flush=True,
                )
                next_heartbeat = now_after + hb_interval

    t_out.join(timeout=5.0)
    t_err.join(timeout=5.0)
    stdout_text = "".join(stdout_chunks)
    stderr_text = "".join(stderr_chunks)

    if timed_out:
        tail = (stderr_text or stdout_text).strip()[-400:]
        suffix = f" (tail: {tail})" if tail else ""
        raise BoardStageError(
            f"Build runner ({runner}) timed out after {proc_timeout:g}s "
            f"(print_timeout={resolved_print_timeout}){suffix}",
            error_class="timeout",
        )

    rc = proc.returncode if proc.returncode is not None else 1
    if rc != 0:
        detail = (stderr_text or stdout_text).strip()[:600]
        err_cls = _classify_build_runner_error(rc, detail)
        raise BoardStageError(
            f"Build runner ({runner}) failed (rc={rc}): {detail}",
            error_class=err_cls,
        )
    return stdout_text


def cmd_build(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    stage_lane = cast(BoardLane, _normalize_stage_lane(args.stage_lane))
    card = _read_json_file(Path(args.card_json))
    privacy_scope = _card_privacy_scope(card)
    if privacy_scope == "private_required" and stage_lane != "LOCAL":
        raise BoardStageError("Refusing CLOUD build for a private_required card")
    runner = _card_stage_runner(card, "build", stage_lane, args.runner)
    work_root = Path(args.work_root)
    plan_path = work_root / "plans" / f"{args.plan_id}.json"
    plan = _read_json_file(plan_path)

    worktree_dir = work_root / "worktree"
    short_id = short_handle(args.card_id)
    repo_raw = str(card.get("repo_path") or "").strip()

    revision_block = _format_revision_context(card, for_stage="build")

    criteria_lines = "\n".join(f"- {c}" for c in (plan.get("acceptance_criteria") or []))
    test_lines = "\n".join(f"- {c}" for c in (plan.get("test_commands") or [])) or "- (none)"
    files_lines = "\n".join(f"- {f}" for f in (plan.get("files_to_touch") or [])) or "- (as needed)"

    if repo_raw:
        repo_dir = Path(repo_raw).expanduser().resolve()
        if not _is_git_dir(repo_dir, env):
            raise BoardStageError(f"repo_path is not a valid git repository: {repo_dir}")

        branch_name = str(card.get("branch_name") or f"mypai/board/{short_id}")
        base_commit_sha = str(card.get("base_commit_sha") or "").strip()

        worktree_dir, base_commit_sha, worktree_adopted = _ensure_build_worktree(
            repo_dir=repo_dir,
            work_root=work_root,
            worktree_dir=worktree_dir,
            branch_name=branch_name,
            base_commit_sha=base_commit_sha,
            env=env,
        )

        prompt = (
            f"Implement the approved plan for Work Board card {short_id} ({args.card_id}) in {worktree_dir}.\n\n"
            f"Title: {card.get('title', '')}\n"
            f"Goal: {plan.get('goal', '')}\n"
            f"Acceptance Criteria:\n{criteria_lines}\n\n"
            f"Planned Files:\n{files_lines}\n\n"
            f"Verification Commands:\n{test_lines}\n"
            f"{revision_block}\n"
            f"Make all required edits cleanly inside the current worktree and run relevant tests."
        )
        _invoke_build_runner(
            stage_lane=stage_lane,
            runner=runner,
            worktree_dir=worktree_dir,
            prompt=prompt,
            env=env,
            print_timeout=getattr(args, "print_timeout", None),
            heartbeat_seconds=getattr(args, "heartbeat_seconds", None),
            card_id=args.card_id,
        )

        status_out = _run_git(worktree_dir, ["status", "--porcelain"], env=env).stdout.strip()
        if status_out:
            _run_git(worktree_dir, ["add", "-A"], env=env)
            commit_msg = f"board({short_id}): {str(card.get('title') or 'work item')[:60]}"
            git_commit_args: list[str] = []
            if (
                _run_git(worktree_dir, ["config", "user.name"], env=env, check=False).returncode
                != 0
            ):
                git_commit_args.extend(["-c", "user.name=MyPAI Board"])
            if (
                _run_git(worktree_dir, ["config", "user.email"], env=env, check=False).returncode
                != 0
            ):
                git_commit_args.extend(["-c", "user.email=board@mypai.local"])
            git_commit_args.extend(["commit", "-m", commit_msg])
            _run_git(worktree_dir, git_commit_args, env=env)

        build_commit_sha = _run_git(worktree_dir, ["rev-parse", "HEAD"], env=env).stdout.strip()
        payload: dict[str, Any] = {
            "worktree_path": str(worktree_dir),
            "branch_name": branch_name,
            "base_commit_sha": base_commit_sha,
            "build_commit_sha": build_commit_sha,
            "worktree_adopted": worktree_adopted,
        }
    else:
        worktree_dir.mkdir(parents=True, exist_ok=True)
        prompt = (
            f"Complete this non-coding Work Board card {short_id} ({args.card_id}) in {worktree_dir}.\n\n"
            f"Title: {card.get('title', '')}\n"
            f"Goal: {plan.get('goal', '')}\n"
            f"Description:\n{card.get('description', '')}\n\n"
            f"Acceptance Criteria:\n{criteria_lines}\n"
            f"{revision_block}\n"
            f"Write the complete deliverable to result.md (or emit it in your final response)."
        )
        runner_out = _invoke_build_runner(
            stage_lane=stage_lane,
            runner=runner,
            worktree_dir=worktree_dir,
            prompt=prompt,
            env=env,
            print_timeout=getattr(args, "print_timeout", None),
            heartbeat_seconds=getattr(args, "heartbeat_seconds", None),
            card_id=args.card_id,
        )
        result_file = worktree_dir / "result.md"
        if not result_file.is_file() or not result_file.read_text(encoding="utf-8").strip():
            content = (
                runner_out.strip() or f"# {card.get('title', short_id)}\n\n(No output produced.)"
            )
            result_file.write_text(content + "\n", encoding="utf-8")
        payload = {
            "worktree_path": str(worktree_dir),
            "branch_name": None,
            "base_commit_sha": None,
            "build_commit_sha": None,
        }

    if args.output_payload:
        _write_json_file(Path(args.output_payload), payload)
    return payload


def _resolve_attempt_no(raw: str, work_root: Path, card: dict[str, Any] | None) -> int:
    cleaned = raw.strip().lower()
    if cleaned and cleaned != "auto":
        val = int(cleaned)
        if val < 1:
            raise BoardStageError("--attempt-no must be >= 1")
        return val
    max_existing = 0
    ev_root = work_root / "evidence"
    if ev_root.is_dir():
        for child in ev_root.iterdir():
            if child.is_dir() and child.name.isdigit():
                max_existing = max(max_existing, int(child.name))
    from_card = int((card or {}).get("attempt_count", 0)) + 1
    return max(1, max_existing + 1, from_card)


def _parse_numstat(numstat_output: str) -> tuple[int, int, int]:
    files_changed = 0
    insertions = 0
    deletions = 0
    for line in numstat_output.splitlines():
        parts = line.split("\t")
        if len(parts) < 3:
            continue
        files_changed += 1
        if parts[0].isdigit():
            insertions += int(parts[0])
        if parts[1].isdigit():
            deletions += int(parts[1])
    return files_changed, insertions, deletions


def _detect_empty_test_suite(output: str) -> str | None:
    for pat in _EMPTY_TEST_SUITE_PATTERNS:
        m = pat.search(output)
        if m:
            return m.group(0)
    return None


def _render_test_evidence_md(card_id: str, attempt_no: int, payload: TestEvidencePayload) -> str:
    lines = [
        f"# Test Evidence — {short_handle(card_id)} (Attempt {attempt_no})",
        "",
        f"- **Test Status:** `{payload.test_status}`",
        f"- **Files Changed:** {payload.files_changed} (`+{payload.insertions}` / `-{payload.deletions}`)",
        "",
    ]
    if not payload.commands:
        lines.append("_No deterministic test commands configured in plan._")
    else:
        lines.append("## Commands")
        lines.append("")
        for cmd in payload.commands:
            badge = "PASS" if cmd.exit_code == 0 else f"FAIL (exit {cmd.exit_code})"
            dur = f" ({cmd.duration_ms}ms)" if cmd.duration_ms is not None else ""
            lines.append(f"### `{cmd.command}` — {badge}{dur}")
            lines.append("")
            if cmd.output_excerpt.strip():
                lines.append("```text")
                lines.append(cmd.output_excerpt.rstrip())
                lines.append("```")
                lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_goal_evidence_md(card_id: str, attempt_no: int, payload: GoalEvidencePayload) -> str:
    lines = [
        f"# Goal Evidence — {short_handle(card_id)} (Attempt {attempt_no})",
        "",
        f"- **Goal Status:** `{payload.goal_status}`",
    ]
    if payload.stop_reason is not None:
        lines.append(f"- **Stop Reason:** `{payload.stop_reason}`")
    if payload.measured_keep is not None:
        lines.append(f"- **Measured Keep:** `{str(payload.measured_keep).lower()}`")
    lines.extend(
        [
            "",
            payload.summary.strip() or "_No summary provided._",
            "",
            "## Acceptance Criteria",
            "",
            "| Verdict | Criterion | Evidence |",
            "| :--- | :--- | :--- |",
        ]
    )
    for item in payload.criteria:
        crit = item.criterion.replace("|", "\\|").replace("\n", " ")
        ev = item.evidence.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| **{item.verdict}** | {crit} | {ev} |")
    if payload.notes:
        lines.extend(["", "## Notes", ""])
        for note in payload.notes:
            lines.append(f"- {note}")
    return "\n".join(lines).rstrip() + "\n"


def _worktree_command_env(env: Mapping[str, str], cwd: Path) -> dict[str, str]:
    """Isolate PYTHONPATH for verification commands run inside a worktree.

    Strips inherited ``PYTHONPATH`` entries pointing outside ``cwd`` (such as
    ``~/.local/share/mypai/src`` inherited from Dagu/systemd) so ``pytest`` and
    ``ty`` always resolve modules from the worktree's own ``src/`` tree.
    """
    isolated = dict(env)
    cwd_resolved = cwd.resolve()
    raw_pp = isolated.get("PYTHONPATH", "")
    kept: list[str] = []
    if raw_pp:
        for entry in raw_pp.split(os.pathsep):
            entry_s = entry.strip()
            if not entry_s:
                continue
            try:
                p = Path(entry_s).expanduser().resolve()
                if p == cwd_resolved or p.is_relative_to(cwd_resolved):
                    kept.append(str(p))
            except OSError:
                continue
    worktree_src = cwd_resolved / "src"
    if worktree_src.is_dir():
        src_str = str(worktree_src)
        if src_str not in kept:
            kept.insert(0, src_str)
    if kept:
        isolated["PYTHONPATH"] = os.pathsep.join(kept)
    else:
        isolated.pop("PYTHONPATH", None)
    return isolated


def cmd_verify_deterministic(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    _normalize_stage_lane(args.stage_lane)
    work_root = Path(args.work_root)
    card = (
        _read_json_file(Path(args.card_json))
        if args.card_json and Path(args.card_json).is_file()
        else None
    )
    plan = _read_json_file(work_root / "plans" / f"{args.plan_id}.json")

    attempt_no = _resolve_attempt_no(str(args.attempt_no), work_root, card)
    evidence_dir = (
        Path(args.output_dir) if args.output_dir else work_root / "evidence" / str(attempt_no)
    )
    evidence_dir.mkdir(parents=True, exist_ok=True)
    worktree_dir = work_root / "worktree"

    command_results: list[TestCommandResult] = []
    raw_commands = [str(c).strip() for c in (plan.get("test_commands") or []) if str(c).strip()]
    cwd_for_tests = worktree_dir if worktree_dir.is_dir() else work_root
    test_env = _worktree_command_env(env, cwd_for_tests)

    for command in raw_commands:
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                ["bash", "-lc", command],
                cwd=str(cwd_for_tests),
                capture_output=True,
                text=True,
                env=test_env,
                timeout=DEFAULT_TEST_CMD_TIMEOUT_SECONDS,
            )
            exit_code = proc.returncode
            combined = (
                proc.stdout + ("\n" if proc.stdout and proc.stderr else "") + proc.stderr
            ).strip()
        except subprocess.TimeoutExpired as exc:
            exit_code = 124
            out_s = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes)
                else (exc.stdout or "")
            )
            err_s = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes)
                else (exc.stderr or "")
            )
            combined = f"Command timed out after {int(DEFAULT_TEST_CMD_TIMEOUT_SECONDS)}s.\n{out_s}\n{err_s}".strip()
        dur_ms = max(0, int(round((time.monotonic() - t0) * 1000.0)))

        # Catch silent exit-0 empty/skipped suites
        if exit_code == 0:
            empty_hit = _detect_empty_test_suite(combined)
            if empty_hit is not None:
                exit_code = 1
                combined = (
                    f"EMPTY_TEST_SUITE_DETECTED ({empty_hit}): command exited 0 without running tests.\n"
                    f"{combined}"
                ).strip()
                print(
                    f"EMPTY_TEST_SUITE_DETECTED in command {command!r}: {empty_hit}",
                    file=sys.stderr,
                )

        command_results.append(
            TestCommandResult(
                command=command,
                exit_code=exit_code,
                duration_ms=dur_ms,
                output_excerpt=combined[:MAX_CMD_OUTPUT_EXCERPT_CHARS],
            )
        )

    patch_text = ""
    files_changed = 0
    insertions = 0
    deletions = 0

    base_sha = (args.base_sha or (card or {}).get("base_commit_sha") or "").strip()
    build_sha = (args.build_sha or (card or {}).get("build_commit_sha") or "").strip()
    worktree_is_git = _is_git_dir(worktree_dir, env)

    if worktree_is_git:
        if base_sha and build_sha:
            diff_range = f"{base_sha}..{build_sha}"
            patch_text = _run_git(worktree_dir, ["diff", diff_range], env=env).stdout
            numstat = _run_git(worktree_dir, ["diff", "--numstat", diff_range], env=env).stdout
            files_changed, insertions, deletions = _parse_numstat(numstat)
        elif build_sha:
            patch_text = _run_git(worktree_dir, ["show", "--format=", build_sha], env=env).stdout
            numstat = _run_git(
                worktree_dir, ["show", "--format=", "--numstat", build_sha], env=env
            ).stdout
            files_changed, insertions, deletions = _parse_numstat(numstat)

    is_coding_card = bool(str((card or {}).get("repo_path") or "").strip()) or worktree_is_git
    if is_coding_card and (not patch_text.strip() or files_changed == 0):
        detail = (
            "No code changes found in worktree diff "
            f"(base_sha={base_sha or 'none'}, build_sha={build_sha or 'none'}, "
            f"files_changed={files_changed})."
        )
        command_results.append(
            TestCommandResult(
                command="git diff (non-empty diff check)",
                exit_code=1,
                duration_ms=0,
                output_excerpt=detail,
            )
        )

    if not command_results:
        test_status: TestStatus = "none"
    elif all(r.exit_code == 0 for r in command_results):
        test_status = "pass"
    else:
        test_status = "fail"

    patch_path = evidence_dir / "changes.patch"
    patch_path.write_text(patch_text, encoding="utf-8")

    diff_html_path = evidence_dir / "diff.html"
    render_bin = _resolve_bin("render-diff-html", env, env_override="MYPAI_RENDER_DIFF_BIN")
    title = f"{short_handle(args.card_id)} Attempt {attempt_no}"
    render_proc = subprocess.run(
        [render_bin, "--title", title, "-o", str(diff_html_path), str(patch_path)],
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=60.0,
    )
    if render_proc.returncode != 0 or not diff_html_path.is_file():
        detail = (render_proc.stderr or render_proc.stdout).strip()[:500]
        raise BoardStageError(f"render-diff-html failed (rc={render_proc.returncode}): {detail}")

    evidence_payload = TestEvidencePayload(
        test_status=test_status,
        commands=command_results,
        files_changed=files_changed,
        insertions=insertions,
        deletions=deletions,
        diff_html_path=str(diff_html_path.resolve()),
        patch_path=str(patch_path.resolve()),
    )
    _write_json_file(evidence_dir / "test-evidence.json", evidence_payload.model_dump())
    (evidence_dir / "test-evidence.md").write_text(
        _render_test_evidence_md(args.card_id, attempt_no, evidence_payload),
        encoding="utf-8",
    )

    out = evidence_payload.model_dump()
    out["attempt_no"] = attempt_no
    out["evidence_dir"] = str(evidence_dir.resolve())
    return out


def _reconcile_goal_status(
    raw_status: GoalStatus,
    criteria: list[GoalCriterionResult],
) -> GoalStatus:
    if not criteria:
        return raw_status
    verdicts = {c.verdict for c in criteria}
    if verdicts == {"PASS"}:
        return "pass"
    if "PASS" not in verdicts:
        return "fail" if "FAIL" in verdicts else "partial"
    if raw_status == "pass":
        return "partial"
    return raw_status


def _load_previous_attempt_metrics(work_root: Path, attempt_no: int) -> dict[str, Any] | None:
    """Read the immediately preceding verification attempt's measured metrics, if present."""
    if attempt_no <= 1:
        return None
    prev_dir = work_root / "evidence" / str(attempt_no - 1)
    prev_goal_path = prev_dir / "goal-evidence.json"
    if not prev_goal_path.is_file():
        return None
    try:
        prev_goal = json.loads(prev_goal_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(prev_goal, dict):
        return None
    prev_criteria = prev_goal.get("criteria") if isinstance(prev_goal.get("criteria"), list) else []
    prev_passed = sum(
        1 for c in prev_criteria if isinstance(c, dict) and str(c.get("verdict") or "") == "PASS"
    )
    prev_test_status: str | None = None
    prev_test_path = prev_dir / "test-evidence.json"
    if prev_test_path.is_file():
        try:
            prev_test = json.loads(prev_test_path.read_text(encoding="utf-8"))
            if isinstance(prev_test, dict) and isinstance(prev_test.get("test_status"), str):
                prev_test_status = prev_test["test_status"]
        except (OSError, json.JSONDecodeError):
            pass
    return {
        "attempt_no": attempt_no - 1,
        "goal_status": str(prev_goal.get("goal_status") or ""),
        "passed_criteria": prev_passed,
        "total_criteria": len(prev_criteria),
        "test_status": prev_test_status,
    }


def resolve_verify_stop_reason(
    *,
    goal_status: GoalStatus,
    test_status: TestStatus,
    criteria: Sequence[GoalCriterionResult],
    commands: Sequence[TestCommandResult],
    attempt_no: int,
    max_attempts: int = 2,
    previous_metrics: Mapping[str, Any] | None = None,
    explicit_stop_reason: str | None = None,
) -> tuple[VerifyStopReason, bool, bool | None]:
    """Resolve measured-keep discipline and explicit ``STOP_REASONS`` for verify stages.

    Returns ``(stop_reason, measured_keep, improved_over_previous)`` using the canonical
    ``plateau | target | budget | abort | reviewed`` vocabulary without coupling standard
    Work Board cards to Assay.
    """
    passed_count = sum(1 for c in criteria if c.verdict == "PASS")
    improved_over_previous: bool | None = None
    if previous_metrics is not None:
        prev_passed = int(previous_metrics.get("passed_criteria") or 0)
        prev_test = str(previous_metrics.get("test_status") or "")
        test_improved = prev_test == "fail" and test_status in ("pass", "none")
        improved_over_previous = (passed_count > prev_passed) or test_improved

    measured_keep = goal_status == "pass" and test_status in ("pass", "none")

    cleaned_explicit = (explicit_stop_reason or "").strip().lower()
    if cleaned_explicit:
        if cleaned_explicit not in VERIFY_STOP_REASONS:
            raise BoardStageError(
                f"Invalid --stop-reason {cleaned_explicit!r}; expected one of: "
                f"{', '.join(VERIFY_STOP_REASONS)}"
            )
        resolved: VerifyStopReason = cleaned_explicit
        if resolved == "abort":
            measured_keep = False
        return resolved, measured_keep, improved_over_previous

    if measured_keep:
        return "target", True, improved_over_previous

    invalid_measurement = test_status == "fail" and any(
        "non-empty diff check" in c.command or "EMPTY_TEST_SUITE_DETECTED" in c.output_excerpt
        for c in commands
    )
    if invalid_measurement:
        return "abort", False, improved_over_previous

    if improved_over_previous is False:
        return "plateau", False, improved_over_previous

    if attempt_no >= max(1, int(max_attempts)):
        return "budget", False, improved_over_previous

    return "reviewed", False, improved_over_previous


def cmd_verify_audit(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    stage_lane = cast(BoardLane, _normalize_stage_lane(args.stage_lane))
    work_root = Path(args.work_root)
    evidence_dir = Path(args.evidence_dir)
    card = (
        _read_json_file(Path(args.card_json))
        if args.card_json and Path(args.card_json).is_file()
        else None
    )
    privacy_scope = _card_privacy_scope(card)
    runner = _card_stage_runner(card, "verify", stage_lane, args.runner)
    effective_llm_lane = _resolve_stage_llm_lane(
        privacy_scope,
        stage_lane,
        getattr(args, "llm_lane", None),
    )
    effective_llm_runner = "lifeos-local" if effective_llm_lane == "LOCAL" else runner

    plan = _read_json_file(work_root / "plans" / f"{args.plan_id}.json")
    test_raw = _read_json_file(evidence_dir / "test-evidence.json")
    test_payload = TestEvidencePayload.model_validate(test_raw)

    attempt_raw = str(args.attempt_no).strip().lower()
    if attempt_raw == "auto":
        attempt_no = int(evidence_dir.name) if evidence_dir.name.isdigit() else 1
    else:
        attempt_no = int(attempt_raw)

    patch_path = evidence_dir / "changes.patch"
    patch_excerpt = (
        patch_path.read_text(encoding="utf-8", errors="replace")[:MAX_PATCH_AUDIT_CHARS]
        if patch_path.is_file()
        else ""
    )

    deliverable_excerpt = ""
    result_md = work_root / "worktree" / "result.md"
    if not patch_excerpt.strip() and result_md.is_file():
        deliverable_excerpt = result_md.read_text(encoding="utf-8", errors="replace")[
            :MAX_RESULT_AUDIT_CHARS
        ]

    prove_path = evidence_dir / "lifeos-review-prove.txt"
    prove_excerpt = ""
    if prove_path.is_file():
        prove_excerpt = prove_path.read_text(encoding="utf-8", errors="replace").strip()[
            :MAX_PROVE_AUDIT_CHARS
        ]

    criteria_list = "\n".join(f"- {c}" for c in (plan.get("acceptance_criteria") or []))
    prompt = (
        f"You are an independent fresh-context verifier auditing Work Board card {short_handle(args.card_id)}.\n"
        f"Evaluate EVERY acceptance criterion strictly against the deterministic test evidence and diff/deliverable.\n"
        f"NEVER mark PASS without direct supporting evidence; use UNVERIFIED when evidence is missing or inconclusive.\n"
        f"If test_status is 'fail' or a coding card has an empty diff (files_changed == 0), goal_status MUST be 'fail'.\n\n"
        f"Goal:\n{plan.get('goal', '')}\n\n"
        f"Acceptance Criteria:\n{criteria_list}\n\n"
        f"Deterministic Test Evidence JSON:\n{json.dumps(test_payload.model_dump(), indent=2)}\n\n"
        f"Unified Diff Excerpt (changes.patch):\n```diff\n{patch_excerpt or '(empty diff)'}\n```\n"
    )
    if deliverable_excerpt:
        prompt += f"\nDeliverable Excerpt (result.md):\n```markdown\n{deliverable_excerpt}\n```\n"
    if prove_excerpt:
        prompt += (
            f"\nLifeOS Review Prove Output (lifeos-review-prove.txt):\n"
            f"```text\n{prove_excerpt}\n```\n"
        )

    source = f"workflow:verify-{'local' if stage_lane == 'LOCAL' else 'cloud'}"
    parsed = _run_llm_json(
        stage_lane=effective_llm_lane,
        runner=effective_llm_runner,
        schema=GOAL_AUDIT_JSON_SCHEMA,
        system_prompt=load_prompt_asset("board-verifier.md"),
        user_prompt=prompt,
        source=source,
        timeout=240.0,
        env=env,
        cwd=work_root / "worktree",
        card_id=args.card_id,
    )
    goal_payload = GoalEvidencePayload.model_validate(parsed)
    goal_payload.goal_status = _reconcile_goal_status(
        goal_payload.goal_status,
        goal_payload.criteria,
    )

    expected_criteria = [
        str(c).strip() for c in (plan.get("acceptance_criteria") or []) if str(c).strip()
    ]
    if expected_criteria and not goal_payload.criteria:
        goal_payload.goal_status = "fail"
        empty_note = (
            "Audit returned zero criteria verdicts despite plan acceptance_criteria; "
            "goal_status hard-capped to 'fail'."
        )
        if empty_note not in goal_payload.notes:
            goal_payload.notes.append(empty_note)
    if test_payload.test_status == "fail":
        goal_payload.goal_status = "fail"
        fail_note = (
            "Deterministic verification failed (test_status='fail'); "
            "goal_status hard-capped to 'fail'."
        )
        if fail_note not in goal_payload.notes:
            goal_payload.notes.append(fail_note)

    max_attempts = max(1, int(getattr(args, "max_attempts", 2) or 2))
    explicit_stop_reason = getattr(args, "stop_reason", None)
    previous_metrics = _load_previous_attempt_metrics(work_root, attempt_no)
    stop_reason, measured_keep, improved_over_previous = resolve_verify_stop_reason(
        goal_status=goal_payload.goal_status,
        test_status=test_payload.test_status,
        criteria=goal_payload.criteria,
        commands=test_payload.commands,
        attempt_no=attempt_no,
        max_attempts=max_attempts,
        previous_metrics=previous_metrics,
        explicit_stop_reason=explicit_stop_reason,
    )
    goal_payload.stop_reason = stop_reason
    goal_payload.measured_keep = measured_keep

    _write_json_file(evidence_dir / "goal-evidence.json", goal_payload.model_dump())
    (evidence_dir / "goal-evidence.md").write_text(
        _render_goal_evidence_md(args.card_id, attempt_no, goal_payload),
        encoding="utf-8",
    )

    build_sha = (args.build_sha or (card or {}).get("build_commit_sha") or "").strip() or None
    summary_json: dict[str, Any] = {
        "goal": goal_payload.model_dump(),
        "tests": test_payload.model_dump(),
        "audit_llm_lane": effective_llm_lane,
        "summary": goal_payload.summary,
        "criteria": [c.model_dump() for c in goal_payload.criteria],
        "notes": list(goal_payload.notes),
        "commands": [c.model_dump() for c in test_payload.commands],
        "files_changed": test_payload.files_changed,
        "insertions": test_payload.insertions,
        "deletions": test_payload.deletions,
        "diff_html_path": test_payload.diff_html_path,
        "patch_path": test_payload.patch_path,
        "stop_reason": stop_reason,
        "measured_keep": measured_keep,
        "attempt_no": attempt_no,
        "max_attempts": max_attempts,
        "improved_over_previous": improved_over_previous,
    }
    if prove_excerpt:
        summary_json["lifeos_review_prove_path"] = str(prove_path.resolve())
        summary_json["lifeos_review_prove_excerpt"] = prove_excerpt
    complete_payload: dict[str, Any] = {
        "attempt_no": attempt_no,
        "plan_id": args.plan_id,
        "build_commit_sha": build_sha,
        "goal_status": goal_payload.goal_status,
        "test_status": test_payload.test_status,
        "stop_reason": stop_reason,
        "measured_keep": measured_keep,
        "artifact_dir": str(evidence_dir.resolve()),
        "summary_json": summary_json,
    }
    if args.output_payload:
        _write_json_file(Path(args.output_payload), complete_payload)
    return complete_payload


def cmd_ship(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    stage_lane = _normalize_stage_lane(args.stage_lane)
    if stage_lane != "LOCAL":
        raise BoardStageError("ship stage must always execute on stage_lane=LOCAL")
    card = _read_json_file(Path(args.card_json))
    privacy_scope = _card_privacy_scope(card)

    card_approval = str(card.get("approval_id") or "").strip()
    if card_approval and card_approval != args.approval_id.strip():
        raise BoardStageError(
            f"Approval ID mismatch: expected {card_approval!r}, got {args.approval_id!r}"
        )

    work_root = Path(args.work_root)
    repo_raw = str(card.get("repo_path") or "").strip()
    worktree_raw = str(card.get("worktree_path") or (work_root / "worktree")).strip()
    branch_name = str(card.get("branch_name") or "").strip() or None
    build_sha = (args.build_sha or str(card.get("build_commit_sha") or "")).strip() or None

    merged = False
    if repo_raw and branch_name:
        repo_dir = Path(repo_raw).expanduser().resolve()
        if not _is_git_dir(repo_dir, env):
            raise BoardStageError(f"repo_path is not a valid git repository: {repo_dir}")

        dirty = _run_git(repo_dir, ["status", "--porcelain"], env=env).stdout.strip()
        if dirty:
            raise BoardStageError(
                f"Target repository {repo_dir} has uncommitted changes; refusing unsafe ship merge"
            )

        if build_sha:
            branch_tip = _run_git(repo_dir, ["rev-parse", branch_name], env=env).stdout.strip()
            if branch_tip != build_sha:
                raise BoardStageError(
                    f"Branch {branch_name} tip ({branch_tip}) does not match approved build_commit_sha ({build_sha})"
                )

        ff_proc = _run_git(repo_dir, ["merge", "--ff-only", branch_name], env=env, check=False)
        if ff_proc.returncode != 0:
            merge_proc = _run_git(
                repo_dir, ["merge", "--no-edit", branch_name], env=env, check=False
            )
            if merge_proc.returncode != 0:
                _run_git(repo_dir, ["merge", "--abort"], env=env, check=False)
                detail = (merge_proc.stderr or merge_proc.stdout).strip()[:400]
                raise BoardStageError(
                    f"Non-fast-forward merge conflict shipping {branch_name}; merge aborted cleanly: {detail}"
                )
        merged = True

    memory_note_path: str | None = None
    lifeos_raw = (env.get("LIFEOS_CWD") or "").strip()
    if privacy_scope == "private_required" or lifeos_raw:
        lifeos_cwd = Path(lifeos_raw).expanduser() if lifeos_raw else default_lifeos_cwd()
        note_path = lifeos_cwd / "USER" / "MEMORY" / "WORK" / f"{args.card_id}.md"
        note_path.parent.mkdir(parents=True, exist_ok=True)
        result_excerpt = ""
        result_md = work_root / "worktree" / "result.md"
        if result_md.is_file():
            result_excerpt = result_md.read_text(encoding="utf-8", errors="replace").strip()[:2000]
        note_lines = [
            f"# Completed Work Card — {short_handle(args.card_id)}",
            "",
            f"- **Card ID:** `{args.card_id}`",
            f"- **Title:** {card.get('title', '')}",
            f"- **Privacy Scope:** `{privacy_scope}`",
            f"- **Approval ID:** `{args.approval_id}`",
            f"- **Shipped At:** `{_iso_utc_now()}`",
        ]
        if build_sha:
            note_lines.append(f"- **Commit SHA:** `{build_sha}`")
        if branch_name:
            note_lines.append(f"- **Branch:** `{branch_name}` (merged={merged})")
        if result_excerpt:
            note_lines.extend(["", "## Deliverable Excerpt", "", result_excerpt])
        note_path.write_text("\n".join(note_lines).rstrip() + "\n", encoding="utf-8")
        memory_note_path = str(note_path)

    # Inline Seam 1 resource cleanup after merge & memory note: remove worktree, force-delete
    # card branch (-D), and purge work_root (preserving .runs/ only if output_payload lives there).
    from mypai.gateway.board import cleanup_card_filesystem_resources

    local_root_base, cloud_root_base = _default_work_roots(env)
    preserve_runs = False
    if args.output_payload:
        try:
            out_resolved = Path(args.output_payload).expanduser().resolve()
            wr_resolved = work_root.expanduser().resolve()
            if out_resolved.is_relative_to(wr_resolved / ".runs"):
                preserve_runs = True
        except OSError:
            pass
    cleanup_summary = cleanup_card_filesystem_resources(
        card_id=args.card_id,
        privacy_scope=privacy_scope,
        local_work_root=local_root_base,
        cloud_work_root=cloud_root_base,
        repo_path=repo_raw or None,
        worktree_path=worktree_raw or None,
        branch_name=branch_name,
        remove_work_root=True,
        preserve_runs_subdir=preserve_runs,
    )
    # Also ensure explicit work_root passed via CLI is cleaned if outside default roots (e.g. tmp_path in tests)
    if work_root.exists() and not work_root.is_symlink():
        if repo_raw:
            wt_explicit = Path(worktree_raw)
            if wt_explicit.exists():
                _run_git(
                    Path(repo_raw).expanduser().resolve(),
                    ["worktree", "remove", "--force", str(wt_explicit)],
                    env=env,
                    check=False,
                )
                if wt_explicit.is_dir() and not wt_explicit.is_symlink():
                    shutil.rmtree(wt_explicit, ignore_errors=True)
            _run_git(
                Path(repo_raw).expanduser().resolve(),
                ["worktree", "prune"],
                env=env,
                check=False,
            )
            if branch_name:
                _run_git(
                    Path(repo_raw).expanduser().resolve(),
                    ["branch", "-D", branch_name],
                    env=env,
                    check=False,
                )
        if preserve_runs:
            for child in list(work_root.iterdir()):
                if child.name == ".runs":
                    continue
                if child.is_symlink() or child.is_file():
                    child.unlink(missing_ok=True)
                elif child.is_dir():
                    shutil.rmtree(child, ignore_errors=True)
        else:
            shutil.rmtree(work_root, ignore_errors=True)

    payload: dict[str, Any] = {
        "merged": merged,
        "branch_name": branch_name,
        "build_commit_sha": build_sha,
        "memory_note_path": memory_note_path,
        "cleanup": cleanup_summary,
    }
    if args.output_payload:
        _write_json_file(Path(args.output_payload), payload)
    return payload


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = sum(float(a) * float(b) for a, b in zip(vec_a, vec_b, strict=True))
    norm_a = math.sqrt(sum(float(a) * float(a) for a in vec_a))
    norm_b = math.sqrt(sum(float(b) * float(b) for b in vec_b))
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return max(0.0, min(1.0, dot / (norm_a * norm_b)))


def _fetch_card_embeddings(
    texts: Sequence[str],
    *,
    router_base_url: str,
    http_client: httpx.Client,
    model: str = DEFAULT_EMBED_MODEL,
) -> list[list[float]]:
    if not texts:
        return []
    resp = http_client.post(
        f"{router_base_url.rstrip('/')}/embeddings",
        json={"model": model, "input": list(texts)},
        headers={"X-Client-Id": "mypai"},
        timeout=30.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    raw_data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(raw_data, list) or len(raw_data) != len(texts):
        raise BoardStageError("local-router /v1/embeddings returned unexpected vector count")
    indexed: dict[int, list[float]] = {}
    for pos, item in enumerate(raw_data):
        if not isinstance(item, dict) or not isinstance(item.get("embedding"), list):
            raise BoardStageError("local-router /v1/embeddings returned malformed embedding item")
        idx = int(item.get("index", pos))
        indexed[idx] = [float(x) for x in item["embedding"]]
    return [indexed[i] for i in range(len(texts))]


def _verify_dedup_pair_with_tiny(
    card_a: Mapping[str, Any],
    card_b: Mapping[str, Any],
    *,
    similarity: float,
    router_base_url: str,
    http_client: httpx.Client,
    system_prompt: str,
) -> dict[str, Any] | None:
    """Confirm whether two candidate cards are duplicates via local-router ``tiny`` strict JSON."""
    id_a = str(card_a.get("id") or "")
    id_b = str(card_b.get("id") or "")
    user_prompt = (
        f"Embedding cosine similarity: {similarity:.4f}\n\n"
        f"card_a:\n"
        f"- id: {id_a}\n"
        f"- short_id: {short_handle(id_a)}\n"
        f"- priority: {card_a.get('priority', 100)}\n"
        f"- title: {str(card_a.get('title') or '').strip()}\n"
        f"- description: {str(card_a.get('description') or '').strip()[:1500]}\n\n"
        f"card_b:\n"
        f"- id: {id_b}\n"
        f"- short_id: {short_handle(id_b)}\n"
        f"- priority: {card_b.get('priority', 100)}\n"
        f"- title: {str(card_b.get('title') or '').strip()}\n"
        f"- description: {str(card_b.get('description') or '').strip()[:1500]}\n"
    )
    body: dict[str, Any] = {
        "model": "tiny",
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.0,
        "max_tokens": 512,
        "response_format": {
            "type": "json_schema",
            "json_schema": {
                "name": "BoardDedupVerdict",
                "strict": False,
                "schema": DEDUP_JSON_SCHEMA,
            },
        },
    }
    resp = http_client.post(
        f"{router_base_url.rstrip('/')}/chat/completions",
        json=body,
        headers={"X-Client-Id": "mypai"},
        timeout=30.0,
    )
    resp.raise_for_status()
    payload = resp.json()
    raw_text = extract_openai_choice_text(payload) if isinstance(payload, dict) else ""
    cleaned = strip_code_fence(raw_text)
    if not cleaned:
        return None
    try:
        parsed = json.loads(cleaned)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    return parsed


def _resolve_recommended_target(
    raw_rec: Any,
    card_a: Mapping[str, Any],
    card_b: Mapping[str, Any],
) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    """Resolve ``(source_card, target_card)`` from ``recommended_target_id``."""
    id_a = str(card_a.get("id") or "")
    id_b = str(card_b.get("id") or "")
    short_a = short_handle(id_a)
    short_b = short_handle(id_b)
    rec = str(raw_rec or "").strip()
    if rec in (id_b, short_b):
        return card_a, card_b
    if rec in (id_a, short_a):
        return card_b, card_a
    # Fallback: prefer higher priority card as target
    prio_a = int(card_a.get("priority", 100))
    prio_b = int(card_b.get("priority", 100))
    if prio_b > prio_a:
        return card_a, card_b
    return card_b, card_a


def cmd_dedup_ideas(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
    router_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Advisory duplicate-idea detector using ``embedding`` cosine similarity + ``tiny`` verifier.

    Posts ``principal-ask`` (``source="board:dedup"``) proposals for Principal 1-click approval in
    ``#/attention``. NEVER executes ``board_merge`` automatically.
    """
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = _require_gateway_token(env)
    router_base_url = normalize_router_base_url(getattr(args, "router_url", None), env=env)
    threshold = float(getattr(args, "threshold", DEDUP_DEFAULT_THRESHOLD))
    max_proposals = max(1, int(getattr(args, "max_proposals", 5)))
    dry_run = bool(getattr(args, "dry_run", False))
    scope_filter = (getattr(args, "privacy_scope", None) or "").strip().lower() or None
    if scope_filter and scope_filter not in ("private_required", "non_private"):
        raise BoardStageError(
            f"Invalid --privacy-scope {scope_filter!r}; expected private_required or non_private"
        )

    params: dict[str, str] = {"status": "ideas", "limit": str(int(args.limit))}
    if scope_filter:
        params["privacy_scope"] = scope_filter

    owned_gw = client is None
    gw_client = client or httpx.Client(timeout=30.0)
    owned_rt = router_client is None
    rt_client = router_client or (gw_client if not owned_gw else httpx.Client(timeout=30.0))

    try:
        try:
            resp = gw_client.get(
                f"{gateway_url}/v1/board/cards",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=15.0,
            )
            resp.raise_for_status()
            body = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BoardStageError(f"Failed to list open ideas for dedup: {exc}") from exc

        raw_cards = body.get("cards") if isinstance(body, dict) else body
        cards = [
            c
            for c in (raw_cards if isinstance(raw_cards, list) else [])
            if isinstance(c, dict)
            and str(c.get("status") or "").strip().lower() == "ideas"
            and c.get("active_dagu_run_id") is None
            and str(c.get("id") or "").strip()
        ]

        # Group strictly by privacy_scope so proposals stay same-lane & privacy-safe
        groups: dict[str, list[dict[str, Any]]] = {}
        for card in cards:
            scope = _card_privacy_scope(card)
            groups.setdefault(scope, []).append(card)

        system_prompt: str | None = None
        proposals: list[BoardDedupProposal] = []
        proposed_sources: set[str] = set()
        candidate_pairs_checked = 0

        for scope, group_cards in groups.items():
            if len(group_cards) < 2 or len(proposals) >= max_proposals:
                continue
            lane: Literal["local", "cloud"] = "local" if scope == "private_required" else "cloud"
            texts = [
                f"{str(c.get('title') or '').strip()}\n{str(c.get('description') or '').strip()}"[
                    :2000
                ]
                for c in group_cards
            ]
            try:
                vectors = _fetch_card_embeddings(
                    texts,
                    router_base_url=router_base_url,
                    http_client=rt_client,
                )
            except (httpx.HTTPError, ValueError, BoardStageError) as exc:
                raise BoardStageError(f"Embedding request failed for {scope} ideas: {exc}") from exc

            candidates: list[tuple[float, int, int]] = []
            for i in range(len(group_cards)):
                for j in range(i + 1, len(group_cards)):
                    sim = _cosine_similarity(vectors[i], vectors[j])
                    if sim >= threshold:
                        candidates.append((sim, i, j))
            candidates.sort(key=lambda item: item[0], reverse=True)

            if candidates and system_prompt is None:
                system_prompt = load_prompt_asset("board-dedup.md")

            for sim, idx_a, idx_b in candidates:
                if len(proposals) >= max_proposals:
                    break
                card_a = group_cards[idx_a]
                card_b = group_cards[idx_b]
                id_a = str(card_a["id"])
                id_b = str(card_b["id"])
                if id_a in proposed_sources or id_b in proposed_sources:
                    continue

                candidate_pairs_checked += 1
                assert system_prompt is not None
                try:
                    verdict = _verify_dedup_pair_with_tiny(
                        card_a,
                        card_b,
                        similarity=sim,
                        router_base_url=router_base_url,
                        http_client=rt_client,
                        system_prompt=system_prompt,
                    )
                except (httpx.HTTPError, ValueError):
                    continue
                if not isinstance(verdict, dict):
                    continue
                if verdict.get("is_duplicate") is not True:
                    continue
                raw_conf = str(verdict.get("confidence") or "").strip().lower()
                if raw_conf not in ("high", "medium", "low"):
                    continue
                if raw_conf != "high":
                    continue
                reason = str(verdict.get("reason") or "").strip()
                if not reason:
                    continue

                source_card, target_card = _resolve_recommended_target(
                    verdict.get("recommended_target_id"),
                    card_a,
                    card_b,
                )
                source_id = str(source_card["id"])
                target_id = str(target_card["id"])
                source_short = short_handle(source_id)
                target_short = short_handle(target_id)
                typed_conf = cast(DecisionConfidence, raw_conf)

                proposal = BoardDedupProposal(
                    source_id=source_id,
                    target_id=target_id,
                    similarity=round(sim, 4),
                    is_duplicate=True,
                    confidence=typed_conf,
                    recommended_target_id=target_id,
                    reason=reason[:500],
                    lane=lane,
                )

                if not dry_run:
                    pair_lo, pair_hi = sorted((source_id, target_id))
                    src_scope = _card_privacy_scope(source_card)
                    tgt_scope = _card_privacy_scope(target_card)
                    src_title = str(source_card.get("title") or "").strip()
                    tgt_title = str(target_card.get("title") or "").strip()
                    src_desc = str(source_card.get("description") or "").strip()[:1000]
                    tgt_desc = str(target_card.get("description") or "").strip()[:1000]
                    src_prio = int(source_card.get("priority", 100))
                    tgt_prio = int(target_card.get("priority", 100))
                    swappable = src_scope == tgt_scope
                    ask_options = (
                        ["Approve Merge", "Swap & Merge", "Dismiss / Keep Both"]
                        if swappable
                        else ["Approve Merge", "Dismiss / Keep Both"]
                    )
                    ask_payload: dict[str, Any] = {
                        "source": "board:dedup",
                        "question": (
                            f"Merge duplicate idea {source_short} into {target_short}? "
                            f"({int(round(sim * 100))}% match)"
                        ),
                        "options": ask_options,
                        "urgency": "low",
                        "mode": "async",
                        "idempotency_key": f"board:dedup:{pair_lo}:{pair_hi}",
                        "metadata": {
                            "source_id": proposal.source_id,
                            "target_id": proposal.target_id,
                            "source_short_id": source_short,
                            "target_short_id": target_short,
                            "source_title": src_title,
                            "target_title": tgt_title,
                            "source_description": src_desc,
                            "target_description": tgt_desc,
                            "source_priority": src_prio,
                            "target_priority": tgt_prio,
                            "source_privacy_scope": src_scope,
                            "target_privacy_scope": tgt_scope,
                            "similarity": proposal.similarity,
                            "reason": proposal.reason,
                            "lane": proposal.lane,
                            "confidence": proposal.confidence,
                            "recommended_target_id": proposal.recommended_target_id,
                            "merge_rationale": {
                                "recommendation": (
                                    f"Keep {target_short} as Target and merge {source_short} into it"
                                ),
                                "reason": proposal.reason,
                                "similarity": proposal.similarity,
                                "confidence": proposal.confidence,
                                "swappable": swappable,
                                "target": {
                                    "id": target_id,
                                    "short_id": target_short,
                                    "title": tgt_title,
                                    "description": tgt_desc,
                                    "priority": tgt_prio,
                                    "privacy_scope": tgt_scope,
                                },
                                "source": {
                                    "id": source_id,
                                    "short_id": source_short,
                                    "title": src_title,
                                    "description": src_desc,
                                    "priority": src_prio,
                                    "privacy_scope": src_scope,
                                },
                            },
                        },
                    }
                    try:
                        ask_resp = gw_client.post(
                            f"{gateway_url}/v1/asks",
                            headers={
                                "Authorization": f"Bearer {token}",
                                "Content-Type": "application/json",
                            },
                            json=ask_payload,
                            timeout=15.0,
                        )
                        ask_resp.raise_for_status()
                        ask_data = ask_resp.json()
                        if isinstance(ask_data, dict) and ask_data.get("id"):
                            proposal.ask_id = str(ask_data["id"])
                    except (httpx.HTTPError, ValueError) as exc:
                        raise BoardStageError(
                            f"Failed to post advisory board:dedup ask for {source_short}->{target_short}: {exc}"
                        ) from exc

                proposed_sources.add(source_id)
                proposals.append(proposal)

        return {
            "ok": True,
            "checked_ideas": len(cards),
            "candidate_pairs_checked": candidate_pairs_checked,
            "dry_run": dry_run,
            "proposals": [p.model_dump(mode="json") for p in proposals],
            "count": len(proposals),
        }
    finally:
        if owned_rt and rt_client is not gw_client:
            rt_client.close()
        if owned_gw:
            gw_client.close()


def cmd_list_ideas(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> str:
    """Fail-open helper for morning-brief to surface pending batched Ideas."""
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = (env.get("MYPAI_GATEWAY_TOKEN") or "").strip()
    if not token:
        return ""
    params: dict[str, str] = {"status": "ideas", "limit": str(args.limit)}
    scope_filter = (args.privacy_scope or "").strip().lower() or None
    if scope_filter:
        if scope_filter not in ("private_required", "non_private"):
            raise BoardStageError(
                f"Invalid --privacy-scope {scope_filter!r}; expected private_required or non_private"
            )
        params["privacy_scope"] = scope_filter

    owned_client = client is None
    http_client = client or httpx.Client(timeout=AUTHORIZE_TIMEOUT_SECONDS)
    try:
        try:
            resp = http_client.get(
                f"{gateway_url}/v1/board/cards",
                params=params,
                headers={"Authorization": f"Bearer {token}"},
                timeout=AUTHORIZE_TIMEOUT_SECONDS,
            )
        except httpx.HTTPError:
            return ""
        if resp.status_code != 200:
            return ""
        try:
            body = resp.json()
        except ValueError:
            return ""
        cards = body.get("cards") if isinstance(body, dict) else body
        if not isinstance(cards, list) or not cards:
            return ""
        scope_heading = f" {scope_filter}" if scope_filter else ""
        lines = [f"### Pending Work Board Ideas ({len(cards)}{scope_heading})", ""]
        for item in cards[: args.limit]:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("short_id") or short_handle(str(item.get("id") or "")))
            title = str(item.get("title") or "").strip()
            prio = item.get("priority", 100)
            card_scope = str(item.get("privacy_scope") or "private_required")
            lines.append(f"- `{cid}` [{card_scope}] (p{prio}): {title}")
        lines.append("")
        lines.append("Reply `/board promote <WK-xxxx>` to move an idea to Backlog.")
        return "\n".join(lines)
    finally:
        if owned_client:
            http_client.close()


def cmd_verify_all(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Call ``POST /v1/board/verify-all`` on Principal Gateway."""
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = _require_gateway_token(env)
    statuses = [s.strip() for s in str(args.statuses or "").split(",") if s.strip()]
    payload: dict[str, Any] = {
        "statuses": statuses or ["ideas", "backlog"],
        "limit": max(1, int(args.limit)),
        "dry_run": bool(args.dry_run),
    }
    owned = client is None
    http = client or httpx.Client(timeout=180.0)
    try:
        try:
            resp = http.post(
                f"{gateway_url}/v1/board/verify-all",
                json=payload,
                headers={"Authorization": f"Bearer {token}"},
                timeout=180.0,
            )
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise BoardStageError(f"Failed to verify open cards: {exc}") from exc
        return data if isinstance(data, dict) else {"ok": True, "result": data}
    finally:
        if owned:
            http.close()


def cmd_wake(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send a fail-soft internal wake callback to Gateway (never fails a Dagu step)."""
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = (env.get("MYPAI_GATEWAY_TOKEN") or "").strip()
    if not token:
        return {"ok": False, "skipped": True, "reason": "missing MYPAI_GATEWAY_TOKEN"}
    path = "/internal/board/wake" if args.target == "board" else "/internal/workflows/hitl/wake"
    payload: dict[str, Any] = {"event": str(args.event or "exit")}
    if args.dag:
        payload["dag_name"] = str(args.dag)
    if args.run_id:
        payload["dag_run_id"] = str(args.run_id)
    if args.card_id:
        payload["card_id"] = str(args.card_id)
    if args.step_id:
        payload["step_id"] = str(args.step_id)
    timeout = max(0.5, float(getattr(args, "timeout", 3.0) or 3.0))
    owned = client is None
    http = client or httpx.Client(timeout=timeout)
    try:
        resp = http.post(
            f"{gateway_url}{path}",
            json=payload,
            headers={"Authorization": f"Bearer {token}"},
            timeout=timeout,
        )
        return {"ok": 200 <= resp.status_code < 300, "status_code": resp.status_code}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        if owned:
            http.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="board-stage",
        description="Typed stage helper CLI for Principal Work Board Dagu DAGs.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_auth = sub.add_parser("authorize", help="Authorize stage execution against Gateway Postgres")
    p_auth.add_argument("--card-id", required=True)
    p_auth.add_argument(
        "--stage", required=True, choices=["intake", "plan", "build", "verify", "ship"]
    )
    p_auth.add_argument("--stage-lane", required=True, choices=["LOCAL", "CLOUD"])
    p_auth.add_argument("--run-id", required=True)
    p_auth.add_argument("--token", default=None)
    p_auth.add_argument("--gateway-url", default=None)
    p_auth.add_argument("--output-card", default=None)
    p_auth.add_argument("--write-run-card", action="store_true")
    p_auth.add_argument("--print-work-root", action="store_true")
    p_auth.add_argument("--json", action="store_true")

    p_comp = sub.add_parser("complete", help="Report stage completion to Gateway")
    p_comp.add_argument("--card-id", required=True)
    p_comp.add_argument(
        "--stage", required=True, choices=["intake", "plan", "build", "verify", "ship"]
    )
    p_comp.add_argument("--stage-lane", required=True, choices=["LOCAL", "CLOUD"])
    p_comp.add_argument("--run-id", required=True)
    p_comp.add_argument("--outcome", required=True, choices=["ok", "fail"])
    p_comp.add_argument("--payload-file", default=None)
    p_comp.add_argument("--payload-json", default=None)
    p_comp.add_argument("--card-json", default=None)
    p_comp.add_argument("--error", default=None)
    p_comp.add_argument(
        "--error-class",
        default=None,
        choices=sorted(ERROR_CLASSES),
        help="Structured failure taxonomy class for deterministic Gateway routing",
    )
    p_comp.add_argument(
        "--error-file",
        default=None,
        help="Read bounded tail from PATH into error_detail",
    )
    p_comp.add_argument(
        "--error-detail",
        default=None,
        help="Optional structured error detail string",
    )
    p_comp.add_argument("--failed-steps", default=None)
    p_comp.add_argument("--gateway-url", default=None)
    p_comp.add_argument("--json", action="store_true")

    p_intake = sub.add_parser(
        "intake",
        help="Fail-closed privacy pre-classification via logical tiny model and sanitized spec staging",
    )
    p_intake.add_argument("--card-id", required=True)
    p_intake.add_argument("--work-root", required=True)
    p_intake.add_argument("--card-json", required=True)
    p_intake.add_argument("--output-payload", default=None)

    p_plan = sub.add_parser("plan", help="Generate structured plan JSON in work_root/plans/")
    p_plan.add_argument("--card-id", required=True)
    p_plan.add_argument("--stage-lane", required=True, choices=["LOCAL", "CLOUD"])
    p_plan.add_argument("--work-root", required=True)
    p_plan.add_argument("--card-json", required=True)
    p_plan.add_argument("--runner", default=None)
    p_plan.add_argument("--llm-lane", default="AUTO")
    p_plan.add_argument("--output-payload", default=None)

    p_build = sub.add_parser("build", help="Execute approved plan in isolated worktree")
    p_build.add_argument("--card-id", required=True)
    p_build.add_argument("--stage-lane", required=True, choices=["LOCAL", "CLOUD"])
    p_build.add_argument("--work-root", required=True)
    p_build.add_argument("--card-json", required=True)
    p_build.add_argument("--plan-id", required=True)
    p_build.add_argument("--runner", default=None)
    p_build.add_argument(
        "--print-timeout",
        default=None,
        help=(
            f"Explicit --print-timeout passed to agy-call during build "
            f"(default: $MYPAI_BOARD_BUILD_PRINT_TIMEOUT or {DEFAULT_BUILD_PRINT_TIMEOUT})"
        ),
    )
    p_build.add_argument(
        "--heartbeat-seconds",
        type=float,
        default=None,
        help=(
            f"Emit periodic stderr heartbeat every N seconds while build runner runs "
            f"(0 disables; default: $MYPAI_BOARD_BUILD_HEARTBEAT_SECONDS or {DEFAULT_BUILD_HEARTBEAT_SECONDS:g})"
        ),
    )
    p_build.add_argument("--output-payload", default=None)

    p_vdet = sub.add_parser(
        "verify-deterministic", help="Step 1 deterministic tests, git diff, and diff.html render"
    )
    p_vdet.add_argument("--card-id", required=True)
    p_vdet.add_argument("--stage-lane", required=True, choices=["LOCAL", "CLOUD"])
    p_vdet.add_argument("--work-root", required=True)
    p_vdet.add_argument("--plan-id", required=True)
    p_vdet.add_argument("--attempt-no", required=True)
    p_vdet.add_argument("--base-sha", default=None)
    p_vdet.add_argument("--build-sha", default=None)
    p_vdet.add_argument("--card-json", default=None)
    p_vdet.add_argument("--output-dir", default=None)
    p_vdet.add_argument("--print-evidence-dir", action="store_true")

    p_vaud = sub.add_parser("verify-audit", help="Step 2 fresh-context criterion verification")
    p_vaud.add_argument("--card-id", required=True)
    p_vaud.add_argument("--stage-lane", required=True, choices=["LOCAL", "CLOUD"])
    p_vaud.add_argument("--work-root", required=True)
    p_vaud.add_argument("--plan-id", required=True)
    p_vaud.add_argument("--attempt-no", required=True)
    p_vaud.add_argument("--evidence-dir", required=True)
    p_vaud.add_argument("--build-sha", default=None)
    p_vaud.add_argument("--runner", default=None)
    p_vaud.add_argument("--llm-lane", default="AUTO")
    p_vaud.add_argument("--card-json", default=None)
    p_vaud.add_argument("--max-attempts", type=int, default=2)
    p_vaud.add_argument(
        "--stop-reason",
        default=None,
        choices=list(VERIFY_STOP_REASONS),
        help="Explicit STOP_REASON override (plateau|target|budget|abort|reviewed)",
    )
    p_vaud.add_argument("--output-payload", default=None)

    p_ship = sub.add_parser("ship", help="0-LLM deterministic merge, worktree cleanup, and note")
    p_ship.add_argument("--card-id", required=True)
    p_ship.add_argument("--stage-lane", default="LOCAL", choices=["LOCAL"])
    p_ship.add_argument("--work-root", required=True)
    p_ship.add_argument("--card-json", required=True)
    p_ship.add_argument("--approval-id", required=True)
    p_ship.add_argument("--build-sha", default=None)
    p_ship.add_argument("--output-payload", default=None)

    p_ideas = sub.add_parser("list-ideas", help="List pending batched Ideas for morning-brief")
    p_ideas.add_argument(
        "--privacy-scope",
        default=None,
        choices=["private_required", "non_private"],
    )
    p_ideas.add_argument("--limit", type=int, default=10)
    p_ideas.add_argument("--gateway-url", default=None)

    p_dedup = sub.add_parser(
        "dedup-ideas",
        help="Advisory duplicate-idea detection (embedding cosine + tiny verifier -> principal-ask)",
    )
    p_dedup.add_argument(
        "--privacy-scope",
        default=None,
        choices=["private_required", "non_private"],
    )
    p_dedup.add_argument("--threshold", type=float, default=DEDUP_DEFAULT_THRESHOLD)
    p_dedup.add_argument("--limit", type=int, default=100)
    p_dedup.add_argument("--max-proposals", type=int, default=5)
    p_dedup.add_argument("--dry-run", action="store_true")
    p_dedup.add_argument("--gateway-url", default=None)
    p_dedup.add_argument("--router-url", default=None)
    p_dedup.add_argument("--json", action="store_true")

    p_vall = sub.add_parser(
        "verify-all",
        help="Invoke POST /v1/board/verify-all on Principal Gateway and print JSON report",
    )
    p_vall.add_argument("--statuses", default="ideas,backlog")
    p_vall.add_argument("--limit", type=int, default=100)
    p_vall.add_argument("--dry-run", action="store_true")
    p_vall.add_argument("--gateway-url", default=None)

    p_wake = sub.add_parser(
        "wake",
        help="Send fail-soft internal wake callback to Principal Gateway (HITL or Work Board)",
    )
    p_wake.add_argument("--target", required=True, choices=["board", "hitl"])
    p_wake.add_argument("--event", default="exit")
    p_wake.add_argument("--dag", default="")
    p_wake.add_argument("--run-id", default="")
    p_wake.add_argument("--card-id", default="")
    p_wake.add_argument("--step-id", default="")
    p_wake.add_argument("--gateway-url", default=None)
    p_wake.add_argument("--timeout", type=float, default=3.0)

    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    client: httpx.Client | None = None,
) -> int:
    effective_env = os.environ if env is None else env
    parser = build_parser()
    try:
        args = parser.parse_args(list(argv) if argv is not None else None)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else 2

    try:
        if args.subcommand == "authorize":
            res = cmd_authorize(args, env=effective_env, client=client)
            if args.print_work_root:
                print(res["work_root"])
            else:
                print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "complete":
            res = cmd_complete(args, env=effective_env, client=client)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "intake":
            res = cmd_intake(args, env=effective_env)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "plan":
            res = cmd_plan(args, env=effective_env)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "build":
            res = cmd_build(args, env=effective_env)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "verify-deterministic":
            res = cmd_verify_deterministic(args, env=effective_env)
            if args.print_evidence_dir:
                print(res["evidence_dir"])
            else:
                print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "verify-audit":
            res = cmd_verify_audit(args, env=effective_env)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "ship":
            res = cmd_ship(args, env=effective_env)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "list-ideas":
            text = cmd_list_ideas(args, env=effective_env, client=client)
            if text:
                print(text)
        elif args.subcommand == "dedup-ideas":
            res = cmd_dedup_ideas(args, env=effective_env, client=client)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "verify-all":
            res = cmd_verify_all(args, env=effective_env, client=client)
            print(json.dumps(res, ensure_ascii=False))
        elif args.subcommand == "wake":
            res = cmd_wake(args, env=effective_env, client=client)
            if res.get("ok"):
                print(json.dumps(res, ensure_ascii=False))
        else:
            raise BoardStageError(f"Unknown subcommand: {args.subcommand}")
    except BoardStageError as exc:
        if exc.error_class:
            print(f"board-stage error ({exc.error_class}): {exc}", file=sys.stderr)
        else:
            print(f"board-stage error: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"board-stage error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
