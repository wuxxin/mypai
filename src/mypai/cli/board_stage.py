"""Uniform typed CLI (`board-stage`) for all 8 Principal Work Board stage DAGs.

Eliminates raw HTTP/curl/jq glue in Dagu YAML by providing typed subcommands:
- ``authorize``: fail-closed Postgres proof-of-dispatch check (<= 5s)
- ``complete``: report stage outcome + typed artifacts back to Gateway
- ``intake``: local LLM classification of raw idea cards
- ``plan``: structured plan generation -> ``<work_root>/plans/<PL-uuidv7>.json``
- ``build``: isolated git worktree (or non-coding deliverable) execution
- ``verify-deterministic``: Step 1 tests + ``git diff`` -> ``changes.patch`` + ``diff.html``
- ``verify-audit``: Step 2 fresh-context criterion audit -> ``goal-evidence.{json,md}``
- ``ship``: 0-LLM deterministic merge, worktree cleanup, and LOCAL LifeOS memory note
- ``list-ideas``: fail-open formatter for pending batched LOCAL Ideas (used by daily-digest)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

import httpx

from mypai.defaults import DEFAULT_GATEWAY_URL, default_lifeos_cwd, default_xdg_state_home
from mypai.gateway.board_schemas import (
    BoardAuthorizeStageRequest,
    BoardLane,
    BoardStage,
    BoardStageCompleteRequest,
    GoalCriterionResult,
    GoalEvidencePayload,
    GoalStatus,
    TestCommandResult,
    TestEvidencePayload,
    TestStatus,
    resolve_card_work_root,
    validate_lane_runner,
)
from mypai.gateway.ids import new_plan_id, short_handle

AUTHORIZE_TIMEOUT_SECONDS = 5.0
COMPLETE_TIMEOUT_SECONDS = 15.0
DEFAULT_TEST_CMD_TIMEOUT_SECONDS = 300.0
MAX_PATCH_AUDIT_CHARS = 24_000
MAX_RESULT_AUDIT_CHARS = 16_000
MAX_CMD_OUTPUT_EXCERPT_CHARS = 4_000

INTAKE_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string", "minLength": 1, "maxLength": 240},
        "lane": {"type": "string", "enum": ["LOCAL", "CLOUD"]},
        "priority": {"type": "integer", "minimum": 0, "maximum": 10000},
        "risk_level": {"type": "string", "enum": ["low", "high"]},
        "summary": {"type": "string", "minLength": 1, "maxLength": 2000},
    },
    "required": ["title", "lane", "priority", "risk_level", "summary"],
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


def _iso_utc_now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _resolve_gateway_url(explicit: str | None, env: Mapping[str, str]) -> str:
    raw = (explicit or env.get("PRINCIPAL_GATEWAY_URL") or DEFAULT_GATEWAY_URL).strip()
    return raw.rstrip("/")


def _require_gateway_token(env: Mapping[str, str]) -> str:
    token = (env.get("PRINCIPAL_GATEWAY_TOKEN") or "").strip()
    if not token:
        raise BoardStageError("PRINCIPAL_GATEWAY_TOKEN is not set")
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


def _normalize_lane(raw: str, *, allow_auto: bool = False) -> str:
    cleaned = raw.strip().upper()
    if allow_auto and cleaned in ("", "AUTO"):
        return "AUTO"
    if cleaned not in ("LOCAL", "CLOUD"):
        raise BoardStageError(f"Invalid lane {raw!r}; expected LOCAL or CLOUD")
    return cleaned


def _resolve_stage_llm_lane(card_lane: BoardLane, requested_llm_lane: str | None) -> BoardLane:
    """Resolve the LLM execution lane for plan/verify stages (fail-closed for LOCAL cards)."""
    requested = _normalize_lane(requested_llm_lane or "AUTO", allow_auto=True)
    if card_lane == "LOCAL":
        if requested == "CLOUD":
            raise BoardStageError(
                "Refusing --llm-lane CLOUD for a LOCAL card "
                "(private data must never leave local inference)"
            )
        return "LOCAL"
    if requested == "LOCAL":
        return "LOCAL"
    return "CLOUD"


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
    lifeos_raw = (env.get("LIFEOS_CWD") or "").strip()
    local_base = (Path(lifeos_raw).expanduser() if lifeos_raw else default_lifeos_cwd()) / "WORK"
    state_raw = (env.get("XDG_STATE_HOME") or "").strip()
    cloud_base = (
        (Path(state_raw).expanduser() if state_raw else default_xdg_state_home()) / "mypai" / "work"
    )
    return local_base, cloud_base


def _fetch_card_lane(
    client: httpx.Client,
    gateway_url: str,
    token: str,
    card_id: str,
) -> BoardLane:
    try:
        resp = client.get(
            f"{gateway_url}/v1/board/cards/{card_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=AUTHORIZE_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError as exc:
        raise BoardStageError(f"Failed to resolve lane for {card_id}: {exc}") from exc
    if resp.status_code != 200:
        raise BoardStageError(
            f"Failed to resolve lane for {card_id}: HTTP {resp.status_code} {resp.text[:300]}"
        )
    try:
        body = resp.json()
    except ValueError as exc:
        raise BoardStageError(f"Invalid JSON from GET /v1/board/cards/{card_id}") from exc
    card_obj = (
        body.get("card") if isinstance(body, dict) and isinstance(body.get("card"), dict) else body
    )
    if not isinstance(card_obj, dict):
        raise BoardStageError(f"Unexpected response resolving lane for {card_id}")
    lane = str(card_obj.get("lane") or "").strip().upper()
    if lane not in ("LOCAL", "CLOUD"):
        raise BoardStageError(f"Card {card_id} has invalid lane: {lane!r}")
    return lane


def _run_llm_json(
    *,
    lane: BoardLane,
    runner: str | None,
    schema: dict[str, Any],
    system_prompt: str,
    user_prompt: str,
    source: str,
    timeout: float,
    env: Mapping[str, str],
    cwd: Path | None = None,
) -> dict[str, Any]:
    llm_bin = _resolve_bin("llm-call", env, env_override="MYPAI_LLM_CALL_BIN")
    cmd: list[str] = [llm_bin]
    if lane == "LOCAL":
        cmd.extend(["--local", "--role", "chat"])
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
    proc = subprocess.run(
        cmd,
        input=user_prompt,
        capture_output=True,
        text=True,
        cwd=str(cwd) if cwd is not None and cwd.is_dir() else None,
        env=dict(env),
        timeout=timeout + 30.0,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:500]
        raise BoardStageError(f"llm-call failed (rc={proc.returncode}): {detail}")
    raw = proc.stdout.strip()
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


def cmd_authorize(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    stage = cast(BoardStage, args.stage)
    lane_raw = _normalize_lane(args.lane, allow_auto=(stage == "ship"))
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = _require_gateway_token(env)

    owned_client = client is None
    http_client = client or httpx.Client(timeout=AUTHORIZE_TIMEOUT_SECONDS)
    try:
        resolved_lane: BoardLane
        if lane_raw == "AUTO":
            resolved_lane = _fetch_card_lane(http_client, gateway_url, token, args.card_id)
        else:
            resolved_lane = cast(BoardLane, lane_raw)

        req_model = BoardAuthorizeStageRequest(
            stage=stage,
            lane=resolved_lane,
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

        card_lane = str(card.get("lane") or "").strip().upper()
        if card_lane != resolved_lane:
            raise BoardStageError(
                f"Cross-lane guard violation: expected {resolved_lane}, card has {card_lane!r}"
            )

        work_root_raw = str(body.get("work_root") or "").strip()
        if not work_root_raw:
            local_root, cloud_root = _default_work_roots(env)
            work_root_raw = str(
                resolve_card_work_root(
                    resolved_lane,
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
            "lane": resolved_lane,
            "work_root": work_root_raw,
        }
    finally:
        if owned_client:
            http_client.close()


def cmd_complete(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    stage = cast(BoardStage, args.stage)
    lane_raw = _normalize_lane(args.lane, allow_auto=(stage == "ship" or args.outcome == "fail"))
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

    owned_client = client is None
    http_client = client or httpx.Client(timeout=COMPLETE_TIMEOUT_SECONDS)
    try:
        resolved_lane: BoardLane
        if lane_raw == "AUTO":
            if args.card_json and Path(args.card_json).is_file():
                card_data = _read_json_file(Path(args.card_json))
                resolved_lane = cast(BoardLane, _normalize_lane(str(card_data.get("lane") or "")))
            else:
                resolved_lane = _fetch_card_lane(http_client, gateway_url, token, args.card_id)
        else:
            resolved_lane = cast(BoardLane, lane_raw)

        req_model = BoardStageCompleteRequest(
            stage=stage,
            lane=resolved_lane,
            dagu_run_id=args.run_id,
            outcome=args.outcome,
            artifacts=artifacts,
            error=(args.error or "").strip() or None,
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
    card = _read_json_file(Path(args.card_json))
    prompt = (
        f"Classify and normalize this raw Principal Work Board idea card.\n\n"
        f"Card ID: {args.card_id}\n"
        f"Original Title: {card.get('title', '')}\n"
        f"Source: {card.get('source', 'principal')}\n"
        f"Current Lane: {card.get('lane', 'LOCAL')}\n"
        f"Repo Path: {card.get('repo_path') or 'none'}\n"
        f"Description:\n{card.get('description', '')}\n\n"
        f"Rules:\n"
        f"- Keep private/LifeOS tasks strictly in lane LOCAL.\n"
        f"- Only assign lane CLOUD if the task is explicitly non-private coding/research.\n"
        f"- Mark risk_level 'high' if destructive, security-sensitive, or modifying core infra.\n"
        f"- Priority is 0..10000 (default 100; >=200 is high urgency)."
    )
    parsed = _run_llm_json(
        lane="LOCAL",
        runner="lifeos-local",
        schema=INTAKE_JSON_SCHEMA,
        system_prompt="You are a strict Work Board intake classifier. Return only JSON matching the schema.",
        user_prompt=prompt,
        source="workflow:intake-local",
        timeout=180.0,
        env=env,
    )

    orig_lane = str(card.get("lane") or "LOCAL").upper()
    orig_source = str(card.get("source") or "principal").lower()
    proposed_lane = str(parsed.get("lane") or orig_lane).upper()
    # Automated intake must never downgrade a LOCAL or LifeOS card to CLOUD.
    if orig_lane == "LOCAL" or orig_source == "lifeos":
        proposed_lane = "LOCAL"
    elif proposed_lane not in ("LOCAL", "CLOUD"):
        proposed_lane = "LOCAL"

    risk_level = str(parsed.get("risk_level") or card.get("risk_level") or "low").lower()
    if risk_level not in ("low", "high"):
        risk_level = "low"
    if str(card.get("risk_level") or "").lower() == "high":
        risk_level = "high"

    priority_raw = parsed.get("priority", card.get("priority", 100))
    priority = max(0, min(10000, int(priority_raw)))
    title = str(parsed.get("title") or card.get("title") or args.card_id).strip()[:240]
    summary = str(parsed.get("summary") or card.get("description") or title).strip()[:2000]

    payload = {
        "title": title,
        "lane": proposed_lane,
        "priority": priority,
        "risk_level": risk_level,
        "summary": summary,
    }
    if args.output_payload:
        _write_json_file(Path(args.output_payload), payload)
    return payload


def cmd_plan(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    lane = cast(BoardLane, _normalize_lane(args.lane))
    card = _read_json_file(Path(args.card_json))
    runner = validate_lane_runner(lane, args.runner or card.get("runner"))
    effective_llm_lane = _resolve_stage_llm_lane(lane, getattr(args, "llm_lane", None))
    effective_llm_runner = "lifeos-local" if effective_llm_lane == "LOCAL" else runner
    work_root = Path(args.work_root)

    feedback = ""
    meta = card.get("metadata")
    if isinstance(meta, dict) and meta.get("latest_feedback"):
        feedback = f"\nPrincipal Feedback from Previous Attempt:\n{meta['latest_feedback']}\n"

    prompt = (
        f"Create a concise, concrete execution plan for this Work Board card.\n\n"
        f"Card ID: {args.card_id}\n"
        f"Lane: {lane} (runner: {runner})\n"
        f"Title: {card.get('title', '')}\n"
        f"Repo Path: {card.get('repo_path') or 'none (non-coding deliverable)'}\n"
        f"Current Risk Level: {card.get('risk_level', 'low')}\n"
        f"Description:\n{card.get('description', '')}\n"
        f"{feedback}\n"
        f"Requirements:\n"
        f"- Define a clear goal and verifiable acceptance_criteria (at least 1).\n"
        f"- Include deterministic test_commands (relative shell commands run directly inside the isolated worktree root; NEVER 'cd' to an absolute repo_path; empty list for non-coding cards).\n"
        f"- List expected files_to_touch.\n"
        f"- Set risk_level to 'high' if changes affect security, auth, data migrations, system services, or external side effects."
    )

    repo_path_str = str(card.get("repo_path") or "").strip()
    plan_cwd = Path(repo_path_str).expanduser() if repo_path_str else None
    source = f"workflow:plan-{'local' if lane == 'LOCAL' else 'cloud'}"
    parsed = _run_llm_json(
        lane=effective_llm_lane,
        runner=effective_llm_runner,
        schema=PLAN_JSON_SCHEMA,
        system_prompt="You are a Principal Work Board planner. Return only strict JSON matching the schema. Do not modify files or run shell commands.",
        user_prompt=prompt,
        source=source,
        timeout=240.0,
        env=env,
        cwd=plan_cwd,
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

    plan_id = new_plan_id()
    plan_doc = {
        "plan_id": plan_id,
        "card_id": args.card_id,
        "lane": lane,
        "runner": runner,
        "plan_llm_lane": effective_llm_lane,
        "goal": goal,
        "acceptance_criteria": criteria,
        "test_commands": test_commands,
        "risk_level": risk_level,
        "files_to_touch": files_to_touch,
        "created_at": _iso_utc_now(),
    }
    plan_path = work_root / "plans" / f"{plan_id}.json"
    _write_json_file(plan_path, plan_doc)

    payload = {
        "plan_id": plan_id,
        "risk_level": risk_level,
        "plan_path": str(plan_path),
    }
    if args.output_payload:
        _write_json_file(Path(args.output_payload), payload)
    return payload


def _invoke_build_runner(
    *,
    lane: BoardLane,
    runner: str,
    worktree_dir: Path,
    prompt: str,
    env: Mapping[str, str],
) -> str:
    source = f"workflow:build-{'local' if lane == 'LOCAL' else 'cloud'}"
    if lane == "LOCAL":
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
        cmd = [
            agy_bin,
            "--workflow",
            "--dangerously-skip-permissions",
            "--source",
            source,
            prompt,
        ]

    proc = subprocess.run(
        cmd,
        cwd=str(worktree_dir),
        capture_output=True,
        text=True,
        env=dict(env),
        timeout=1800.0,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()[:600]
        raise BoardStageError(f"Build runner ({runner}) failed (rc={proc.returncode}): {detail}")
    return proc.stdout


def cmd_build(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    lane = cast(BoardLane, _normalize_lane(args.lane))
    card = _read_json_file(Path(args.card_json))
    runner = validate_lane_runner(lane, args.runner or card.get("runner"))
    work_root = Path(args.work_root)
    plan_path = work_root / "plans" / f"{args.plan_id}.json"
    plan = _read_json_file(plan_path)

    worktree_dir = work_root / "worktree"
    short_id = short_handle(args.card_id)
    repo_raw = str(card.get("repo_path") or "").strip()

    feedback_block = ""
    meta = card.get("metadata")
    if isinstance(meta, dict) and meta.get("latest_feedback"):
        feedback_block = f"\nPrincipal Requested Changes:\n{meta['latest_feedback']}\n"

    criteria_lines = "\n".join(f"- {c}" for c in (plan.get("acceptance_criteria") or []))
    test_lines = "\n".join(f"- {c}" for c in (plan.get("test_commands") or [])) or "- (none)"
    files_lines = "\n".join(f"- {f}" for f in (plan.get("files_to_touch") or [])) or "- (as needed)"

    if repo_raw:
        repo_dir = Path(repo_raw).expanduser().resolve()
        if not _is_git_dir(repo_dir, env):
            raise BoardStageError(f"repo_path is not a valid git repository: {repo_dir}")

        branch_name = str(card.get("branch_name") or f"mypai/board/{short_id}")
        base_commit_sha = str(card.get("base_commit_sha") or "").strip()

        if not _is_git_dir(worktree_dir, env):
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
        elif not base_commit_sha:
            base_commit_sha = _run_git(worktree_dir, ["rev-parse", "HEAD"], env=env).stdout.strip()

        prompt = (
            f"Implement the approved plan for Work Board card {short_id} ({args.card_id}) in {worktree_dir}.\n\n"
            f"Title: {card.get('title', '')}\n"
            f"Goal: {plan.get('goal', '')}\n"
            f"Acceptance Criteria:\n{criteria_lines}\n\n"
            f"Planned Files:\n{files_lines}\n\n"
            f"Verification Commands:\n{test_lines}\n"
            f"{feedback_block}\n"
            f"Make all required edits cleanly inside the current worktree and run relevant tests."
        )
        _invoke_build_runner(
            lane=lane,
            runner=runner,
            worktree_dir=worktree_dir,
            prompt=prompt,
            env=env,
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
        }
    else:
        worktree_dir.mkdir(parents=True, exist_ok=True)
        prompt = (
            f"Complete this non-coding Work Board card {short_id} ({args.card_id}) in {worktree_dir}.\n\n"
            f"Title: {card.get('title', '')}\n"
            f"Goal: {plan.get('goal', '')}\n"
            f"Description:\n{card.get('description', '')}\n\n"
            f"Acceptance Criteria:\n{criteria_lines}\n"
            f"{feedback_block}\n"
            f"Write the complete deliverable to result.md (or emit it in your final response)."
        )
        runner_out = _invoke_build_runner(
            lane=lane,
            runner=runner,
            worktree_dir=worktree_dir,
            prompt=prompt,
            env=env,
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
        "",
        payload.summary.strip() or "_No summary provided._",
        "",
        "## Acceptance Criteria",
        "",
        "| Verdict | Criterion | Evidence |",
        "| :--- | :--- | :--- |",
    ]
    for item in payload.criteria:
        crit = item.criterion.replace("|", "\\|").replace("\n", " ")
        ev = item.evidence.replace("|", "\\|").replace("\n", " ")
        lines.append(f"| **{item.verdict}** | {crit} | {ev} |")
    if payload.notes:
        lines.extend(["", "## Notes", ""])
        for note in payload.notes:
            lines.append(f"- {note}")
    return "\n".join(lines).rstrip() + "\n"


def cmd_verify_deterministic(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    _normalize_lane(args.lane)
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

    for command in raw_commands:
        t0 = time.monotonic()
        try:
            proc = subprocess.run(
                ["bash", "-lc", command],
                cwd=str(cwd_for_tests),
                capture_output=True,
                text=True,
                env=dict(env),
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


def cmd_verify_audit(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    lane = cast(BoardLane, _normalize_lane(args.lane))
    work_root = Path(args.work_root)
    evidence_dir = Path(args.evidence_dir)
    card = (
        _read_json_file(Path(args.card_json))
        if args.card_json and Path(args.card_json).is_file()
        else None
    )
    runner = validate_lane_runner(lane, args.runner or (card or {}).get("runner"))
    effective_llm_lane = _resolve_stage_llm_lane(lane, getattr(args, "llm_lane", None))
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

    source = f"workflow:verify-{'local' if lane == 'LOCAL' else 'cloud'}"
    parsed = _run_llm_json(
        lane=effective_llm_lane,
        runner=effective_llm_runner,
        schema=GOAL_AUDIT_JSON_SCHEMA,
        system_prompt=(
            "You are a strict, independent Evidence Pack verifier. "
            "Return only JSON matching the schema with truthful PASS/FAIL/UNVERIFIED verdicts. "
            "Do not modify files or run shell commands."
        ),
        user_prompt=prompt,
        source=source,
        timeout=240.0,
        env=env,
        cwd=work_root / "worktree",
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
    }
    complete_payload: dict[str, Any] = {
        "attempt_no": attempt_no,
        "plan_id": args.plan_id,
        "build_commit_sha": build_sha,
        "goal_status": goal_payload.goal_status,
        "test_status": test_payload.test_status,
        "artifact_dir": str(evidence_dir.resolve()),
        "summary_json": summary_json,
    }
    if args.output_payload:
        _write_json_file(Path(args.output_payload), complete_payload)
    return complete_payload


def cmd_ship(args: argparse.Namespace, *, env: Mapping[str, str]) -> dict[str, Any]:
    card = _read_json_file(Path(args.card_json))
    lane_arg = _normalize_lane(args.lane, allow_auto=True)
    lane = cast(
        BoardLane,
        _normalize_lane(str(card.get("lane") or "")) if lane_arg == "AUTO" else lane_arg,
    )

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

        wt_path = Path(worktree_raw)
        if wt_path.exists():
            _run_git(repo_dir, ["worktree", "remove", "--force", str(wt_path)], env=env)
        _run_git(repo_dir, ["branch", "-d", branch_name], env=env, check=False)

    memory_note_path: str | None = None
    if lane == "LOCAL":
        lifeos_raw = (env.get("LIFEOS_CWD") or "").strip()
        lifeos_cwd = Path(lifeos_raw).expanduser() if lifeos_raw else default_lifeos_cwd()
        note_path = lifeos_cwd / "MEMORY" / "WORK" / f"{args.card_id}.md"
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
            f"- **Lane:** `{lane}`",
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

    payload: dict[str, Any] = {
        "merged": merged,
        "branch_name": branch_name,
        "build_commit_sha": build_sha,
        "memory_note_path": memory_note_path,
    }
    if args.output_payload:
        _write_json_file(Path(args.output_payload), payload)
    return payload


def cmd_list_ideas(
    args: argparse.Namespace,
    *,
    env: Mapping[str, str],
    client: httpx.Client | None = None,
) -> str:
    """Fail-open helper for daily-digest to surface pending batched LOCAL Ideas."""
    gateway_url = _resolve_gateway_url(args.gateway_url, env)
    token = (env.get("PRINCIPAL_GATEWAY_TOKEN") or "").strip()
    if not token:
        return ""
    lane = _normalize_lane(args.lane)
    owned_client = client is None
    http_client = client or httpx.Client(timeout=AUTHORIZE_TIMEOUT_SECONDS)
    try:
        try:
            resp = http_client.get(
                f"{gateway_url}/v1/board/cards",
                params={"status": "ideas", "lane": lane, "limit": str(args.limit)},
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
        lines = [f"### Pending Work Board Ideas ({len(cards)} {lane})", ""]
        for item in cards[: args.limit]:
            if not isinstance(item, dict):
                continue
            cid = str(item.get("short_id") or short_handle(str(item.get("id") or "")))
            title = str(item.get("title") or "").strip()
            prio = item.get("priority", 100)
            lines.append(f"- `{cid}` (p{prio}): {title}")
        lines.append("")
        lines.append("Reply `/board promote <WK-xxxx>` to move an idea to Backlog.")
        return "\n".join(lines)
    finally:
        if owned_client:
            http_client.close()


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
    p_auth.add_argument("--lane", required=True)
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
    p_comp.add_argument("--lane", required=True)
    p_comp.add_argument("--run-id", required=True)
    p_comp.add_argument("--outcome", required=True, choices=["ok", "fail"])
    p_comp.add_argument("--payload-file", default=None)
    p_comp.add_argument("--payload-json", default=None)
    p_comp.add_argument("--card-json", default=None)
    p_comp.add_argument("--error", default=None)
    p_comp.add_argument("--gateway-url", default=None)
    p_comp.add_argument("--json", action="store_true")

    p_intake = sub.add_parser("intake", help="Classify raw idea card via local LLM")
    p_intake.add_argument("--card-id", required=True)
    p_intake.add_argument("--work-root", required=True)
    p_intake.add_argument("--card-json", required=True)
    p_intake.add_argument("--output-payload", default=None)

    p_plan = sub.add_parser("plan", help="Generate structured plan JSON in work_root/plans/")
    p_plan.add_argument("--card-id", required=True)
    p_plan.add_argument("--lane", required=True)
    p_plan.add_argument("--work-root", required=True)
    p_plan.add_argument("--card-json", required=True)
    p_plan.add_argument("--runner", default=None)
    p_plan.add_argument("--llm-lane", default="AUTO")
    p_plan.add_argument("--output-payload", default=None)

    p_build = sub.add_parser("build", help="Execute approved plan in isolated worktree")
    p_build.add_argument("--card-id", required=True)
    p_build.add_argument("--lane", required=True)
    p_build.add_argument("--work-root", required=True)
    p_build.add_argument("--card-json", required=True)
    p_build.add_argument("--plan-id", required=True)
    p_build.add_argument("--runner", default=None)
    p_build.add_argument("--output-payload", default=None)

    p_vdet = sub.add_parser(
        "verify-deterministic", help="Step 1 deterministic tests, git diff, and diff.html render"
    )
    p_vdet.add_argument("--card-id", required=True)
    p_vdet.add_argument("--lane", required=True)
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
    p_vaud.add_argument("--lane", required=True)
    p_vaud.add_argument("--work-root", required=True)
    p_vaud.add_argument("--plan-id", required=True)
    p_vaud.add_argument("--attempt-no", required=True)
    p_vaud.add_argument("--evidence-dir", required=True)
    p_vaud.add_argument("--build-sha", default=None)
    p_vaud.add_argument("--runner", default=None)
    p_vaud.add_argument("--llm-lane", default="AUTO")
    p_vaud.add_argument("--card-json", default=None)
    p_vaud.add_argument("--output-payload", default=None)

    p_ship = sub.add_parser("ship", help="0-LLM deterministic merge, worktree cleanup, and note")
    p_ship.add_argument("--card-id", required=True)
    p_ship.add_argument("--lane", required=True)
    p_ship.add_argument("--work-root", required=True)
    p_ship.add_argument("--card-json", required=True)
    p_ship.add_argument("--approval-id", required=True)
    p_ship.add_argument("--build-sha", default=None)
    p_ship.add_argument("--output-payload", default=None)

    p_ideas = sub.add_parser("list-ideas", help="List pending batched Ideas for daily-digest")
    p_ideas.add_argument("--lane", default="LOCAL")
    p_ideas.add_argument("--limit", type=int, default=10)
    p_ideas.add_argument("--gateway-url", default=None)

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
        else:
            raise BoardStageError(f"Unknown subcommand: {args.subcommand}")
    except (BoardStageError, ValueError) as exc:
        print(f"board-stage error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
