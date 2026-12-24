"""Bidirectional Dagu v2.31.1 HITL Bridge (``action: human.task`` & approval steps).

Polls Dagu for runs in numeric status ``7`` (``Waiting``) across both
``work-board-pipeline`` and general DAGs (e.g. ``hitl-smoke``), routes each newly
detected waiting step through the unified ``DecisionEngine``, auto-resolves eligible
``delegate`` verdicts directly via Dagu REST API with optimistic concurrency, surfaces
``human_only`` / ``advisory`` / ``escalate_human`` steps in the Board UI & Principal
Attention Queue, forwards Principal resolutions back to Dagu with HTTP 409 handling,
and reconciles direct Dagu UI resolutions back into ``board_cards``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from mypai.gateway.board import (
    BoardError,
    BoardService,
    build_decision_request,
    evaluation_to_validity_dict,
)
from mypai.gateway.board_db import BoardDbProtocol
from mypai.gateway.board_schemas import BoardParkRequest
from mypai.gateway.config import GatewayConfig
from mypai.gateway.ids import short_handle
from mypai.http_clients import (
    DAGU_STATUS_ABORTED,
    DAGU_STATUS_FAILED,
    DAGU_STATUS_PARTIAL_SUCCESS,
    DAGU_STATUS_REJECTED,
    DAGU_STATUS_SUCCESS,
    DAGU_STATUS_WAITING,
)

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

HitlStepKind = Literal["human_task", "approval"]
HitlResolveAction = Literal["complete", "approve", "push_back", "reject"]

_SUCCESS_CODES = frozenset({DAGU_STATUS_SUCCESS, DAGU_STATUS_PARTIAL_SUCCESS})
_FAIL_OR_ABORT_CODES = frozenset({DAGU_STATUS_FAILED, DAGU_STATUS_ABORTED, DAGU_STATUS_REJECTED})


@dataclass(slots=True)
class WaitingHitlStep:
    """Normalized metadata for one Dagu step currently in status 7 (Waiting)."""

    dag_name: str
    dag_run_id: str
    step_id: str
    step_name: str
    step_kind: HitlStepKind
    attempt_id: str
    iteration: int | None = None
    prompt: str = ""
    form_schema: dict[str, Any] | None = None
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    params: dict[str, str] = field(default_factory=dict)

    @property
    def key(self) -> tuple[str, str, str, str]:
        return (self.dag_name, self.dag_run_id, self.step_id, self.attempt_id)


def _parse_params_map(raw_params: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    if isinstance(raw_params, dict):
        for k, v in raw_params.items():
            key = str(k).strip()
            if key:
                out[key] = str(v)
        return out
    if isinstance(raw_params, list):
        for item in raw_params:
            text = str(item).strip()
            if "=" in text:
                k, v = text.split("=", 1)
                if k.strip():
                    out[k.strip()] = v.strip().strip("'\"")
        return out
    if isinstance(raw_params, str):
        for token in raw_params.split():
            if "=" in token:
                k, v = token.split("=", 1)
                if k.strip():
                    out[k.strip()] = v.strip().strip("'\"")
    return out


def _detect_step_kind(node: dict[str, Any], step_meta: dict[str, Any]) -> HitlStepKind:
    action = str(step_meta.get("action") or node.get("action") or "").strip().lower()
    if action == "human.task":
        return "human_task"
    if (
        isinstance(node.get("humanTask"), dict)
        or isinstance(step_meta.get("humanTask"), dict)
        or isinstance(step_meta.get("form"), (dict, list))
        or step_meta.get("pushBack") is not None
        or step_meta.get("push_back") is not None
    ):
        return "human_task"
    return "approval"


def _extract_waiting_steps(
    dag_name: str,
    dag_run_id: str,
    run_info: dict[str, Any],
) -> list[WaitingHitlStep]:
    """Extract all currently waiting (status=7 / 'waiting') nodes from a Dagu run detail payload."""
    raw_nodes = run_info.get("nodes")
    if not isinstance(raw_nodes, list):
        return []
    run_params = _parse_params_map(run_info.get("params") or run_info.get("paramsList"))
    run_attempt = str(run_info.get("attemptId") or "").strip()

    steps: list[WaitingHitlStep] = []
    for node in raw_nodes:
        if not isinstance(node, dict):
            continue
        code = node.get("status")
        label = str(node.get("statusLabel") or node.get("status_label") or "").strip().lower()
        is_waiting = (
            isinstance(code, int) and not isinstance(code, bool) and code == DAGU_STATUS_WAITING
        ) or label == "waiting"
        if not is_waiting:
            continue

        step_meta = node.get("step") if isinstance(node.get("step"), dict) else {}
        step_id = str(
            step_meta.get("id") or step_meta.get("name") or node.get("id") or node.get("name") or ""
        ).strip()
        step_name = str(step_meta.get("name") or step_id).strip()
        if not step_id:
            continue

        step_kind = _detect_step_kind(node, step_meta)
        human_meta = node.get("humanTask") if isinstance(node.get("humanTask"), dict) else {}
        raw_iter = (
            human_meta.get("iteration")
            if "iteration" in human_meta
            else node.get("iteration", node.get("pushBackIteration"))
        )
        iteration = (
            int(raw_iter) if isinstance(raw_iter, int) and not isinstance(raw_iter, bool) else None
        )
        raw_attempt = str(
            node.get("attemptId") or human_meta.get("attemptId") or run_attempt or ""
        ).strip()
        attempt_id = (
            raw_attempt or f"{dag_run_id}:{step_id}:{iteration if iteration is not None else 0}"
        )

        prompt = str(
            human_meta.get("prompt")
            or step_meta.get("description")
            or step_meta.get("prompt")
            or f"Waiting on {dag_name}/{step_name}"
        ).strip()
        raw_form = human_meta.get("form") or step_meta.get("form")
        form_schema = (
            dict(raw_form)
            if isinstance(raw_form, dict)
            else ({"fields": raw_form} if isinstance(raw_form, list) else None)
        )
        raw_artifacts = human_meta.get("artifacts") or step_meta.get("artifacts")
        artifacts = (
            [dict(a) for a in raw_artifacts if isinstance(a, dict)]
            if isinstance(raw_artifacts, list)
            else []
        )

        steps.append(
            WaitingHitlStep(
                dag_name=dag_name,
                dag_run_id=dag_run_id,
                step_id=step_id,
                step_name=step_name,
                step_kind=step_kind,
                attempt_id=attempt_id,
                iteration=iteration,
                prompt=prompt,
                form_schema=form_schema,
                artifacts=artifacts,
                params=run_params,
            )
        )
    return steps


class HitlBridge:
    """Bidirectional Dagu v2.31.1 HITL poller, DecisionEngine router & resolution bridge."""

    def __init__(
        self,
        config: GatewayConfig,
        *,
        workflows: Any,
        db: BoardDbProtocol | None = None,
        board: BoardService | None = None,
        approvals: Any | None = None,
        decision_engine: Any | None = None,
        presence: Any | None = None,
        event_bus: UiEventBus | None = None,
    ) -> None:
        self._cfg = config
        self._workflows = workflows
        self._db = db
        self._board = board
        self._approvals = approvals
        self._decision_engine = decision_engine
        self._presence = presence
        self._event_bus = event_bus
        self._wake_event = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        # Track surfaced waiting steps by (dag_name, dag_run_id, step_id, attempt_id)
        self._seen_steps: dict[tuple[str, str, str, str], dict[str, Any]] = {}

    @property
    def pending_steps(self) -> list[dict[str, Any]]:
        """Snapshot of currently tracked waiting HITL steps."""
        return [dict(v) for v in self._seen_steps.values()]

    def wake(self) -> None:
        self._wake_event.set()

    async def start(self) -> None:
        if not self._cfg.board.enabled:
            return
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run_loop(), name="dagu-hitl-bridge")
        self._wake_event.set()

    async def stop(self) -> None:
        self._stopping = True
        self._wake_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def _run_loop(self) -> None:
        poll_s = float(self._cfg.board.hitl_poll_seconds)
        while not self._stopping:
            self._wake_event.clear()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("HitlBridge tick failed", exc_info=True)
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=poll_s)
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise

    def _current_presence_state(self) -> str:
        if self._presence is not None:
            snap_fn = getattr(self._presence, "snapshot", None)
            if callable(snap_fn):
                try:
                    snap = snap_fn()
                    if isinstance(snap, dict):
                        if snap.get("manual_dnd") or snap.get("burst_dnd"):
                            return "dnd"
                        if snap.get("desktop_afk") or snap.get("state") == "afk":
                            return "afk"
                except Exception:
                    pass
        return "active"

    async def tick(self) -> dict[str, Any]:
        """Poll Dagu for waiting runs, route new HITL steps, and reconcile external Dagu UI resolutions."""
        if self._workflows is None:
            return {"processed": 0, "auto_resolved": 0, "surfaced": 0, "reconciled": 0}

        async with self._tick_lock:
            list_runs = getattr(self._workflows, "list_dag_runs", None)
            get_run = getattr(self._workflows, "get_dag_run", None)
            if not callable(list_runs) or not callable(get_run):
                return {"processed": 0, "auto_resolved": 0, "surfaced": 0, "reconciled": 0}

            try:
                waiting_runs = await list_runs(status=DAGU_STATUS_WAITING, limit=50)
            except Exception as exc:
                log.debug("HitlBridge list_dag_runs(status=7) failed: %s", exc)
                return {"processed": 0, "auto_resolved": 0, "surfaced": 0, "reconciled": 0}

            active_keys: set[tuple[str, str, str, str]] = set()
            processed = 0
            auto_resolved = 0
            surfaced = 0

            for run_summary in waiting_runs:
                if not isinstance(run_summary, dict):
                    continue
                dag_name = str(run_summary.get("name") or "").strip()
                dag_run_id = str(run_summary.get("dagRunId") or "").strip()
                if not dag_name or not dag_run_id:
                    continue

                try:
                    run_info = await get_run(dag_name, dag_run_id)
                except Exception as exc:
                    log.debug(
                        "HitlBridge get_dag_run(%s, %s) failed: %s", dag_name, dag_run_id, exc
                    )
                    continue
                if not isinstance(run_info, dict):
                    continue

                for step in _extract_waiting_steps(dag_name, dag_run_id, run_info):
                    active_keys.add(step.key)
                    if step.key in self._seen_steps:
                        continue
                    processed += 1
                    outcome = await self._handle_waiting_step(step)
                    if outcome == "auto_resolved":
                        auto_resolved += 1
                    elif outcome == "surfaced":
                        surfaced += 1

            # Drop resolved entries from seen cache
            for old_key in list(self._seen_steps.keys()):
                if old_key not in active_keys:
                    self._seen_steps.pop(old_key, None)

            # Reconcile board cards whose HITL step disappeared (resolved directly in Dagu UI)
            reconciled = await self._reconcile_external_board_resolutions(active_keys)
            return {
                "processed": processed,
                "auto_resolved": auto_resolved,
                "surfaced": surfaced,
                "reconciled": reconciled,
            }

    async def _find_board_card(self, step: WaitingHitlStep) -> dict[str, Any] | None:
        if self._db is None:
            return None
        lookup_pipeline = getattr(self._db, "get_board_card_by_pipeline_run_id", None)
        if callable(lookup_pipeline):
            card = await lookup_pipeline(step.dag_run_id)
            if card is not None:
                return card
        card_id = step.params.get("CARD_ID", "").strip()
        if card_id:
            return await self._db.get_board_card(card_id)
        return None

    async def _handle_waiting_step(self, step: WaitingHitlStep) -> str:
        card = await self._find_board_card(step)
        is_board = card is not None or step.dag_name == "work-board-pipeline"
        risk_level = (
            str(card.get("risk_level") or "low").strip().lower() if card is not None else "normal"
        )
        if risk_level not in ("low", "normal", "high"):
            risk_level = "normal"

        deterministic_checks: dict[str, Any] = {}
        latest_pack: dict[str, Any] | None = None
        if card is not None and self._db is not None and step.step_id == "ship_review":
            latest_ev_id = str(card.get("latest_evidence_id") or "").strip()
            if latest_ev_id:
                latest_pack = await self._db.get_board_evidence_pack(latest_ev_id)
                if latest_pack is not None:
                    deterministic_checks = {
                        "goal_status": latest_pack.get("goal_status"),
                        "test_status": latest_pack.get("test_status"),
                    }

        req = build_decision_request(
            kind="dagu_hitl",
            source=f"dagu:{step.dag_name}",
            origin_type="board" if is_board else "workflow",
            risk_level=risk_level,
            presence_state=self._current_presence_state(),
            title=str(card.get("title") or step.step_name)
            if card
            else f"{step.dag_name}: {step.step_name}",
            summary=step.prompt,
            dag_name=step.dag_name,
            step_name=step.step_id,
            form_schema=step.form_schema,
            context_artifacts={
                "dag_run_id": step.dag_run_id,
                "step_kind": step.step_kind,
                "artifacts": step.artifacts,
                **({"card": dict(card)} if card is not None else {}),
                **({"evidence_pack": dict(latest_pack)} if latest_pack is not None else {}),
            },
            deterministic_checks=deterministic_checks,
            target_entity_id=(
                str(card["id"])
                if card is not None
                else f"{step.dag_name}:{step.dag_run_id}:{step.step_id}"
            ),
        )

        evaluation: Any = None
        if self._decision_engine is not None:
            try:
                evaluation = await self._decision_engine.evaluate(req)
            except Exception:
                log.warning(
                    "DecisionEngine failed on HITL step %s/%s/%s; failing closed to human",
                    step.dag_name,
                    step.dag_run_id,
                    step.step_id,
                    exc_info=True,
                )
                evaluation = None

        policy_mode = str(getattr(evaluation, "policy_mode", "human_only") or "human_only").lower()
        verdict = getattr(evaluation, "verdict", None)
        auto_resolved_flag = bool(getattr(evaluation, "auto_resolved", False))
        decision_str = str(
            getattr(verdict, "decision", "escalate_human") or "escalate_human"
        ).lower()

        # Hard non-overridable Python safety floor: high risk NEVER auto-resolves
        can_auto = (
            evaluation is not None
            and verdict is not None
            and risk_level != "high"
            and policy_mode == "delegate"
            and auto_resolved_flag
            and decision_str in ("approve", "revise", "deny")
        )
        # Additional 6-condition invariant for work-board ship_review auto-approval
        if (
            can_auto
            and step.dag_name == "work-board-pipeline"
            and step.step_id == "ship_review"
            and decision_str == "approve"
        ):
            conf_str = str(getattr(verdict, "confidence", "low") or "low").lower()
            goal_st = str(deterministic_checks.get("goal_status") or "").lower()
            test_st = str(deterministic_checks.get("test_status") or "").lower()
            if not (
                risk_level == "low"
                and conf_str == "high"
                and goal_st == "pass"
                and test_st in ("pass", "none")
            ):
                can_auto = False

        if can_auto:
            res = await self._auto_resolve_step(
                step, card=card, verdict=verdict, evaluation=evaluation
            )
            if res.get("ok"):
                return "auto_resolved"
            # On 409 conflict (already resolved externally) skip surfacing
            if res.get("conflict"):
                return "conflict"

        await self._surface_to_human(step, card=card, evaluation=evaluation)
        return "surfaced"

    async def _auto_resolve_step(
        self,
        step: WaitingHitlStep,
        *,
        card: dict[str, Any] | None,
        verdict: Any,
        evaluation: Any,
    ) -> dict[str, Any]:
        decision = str(getattr(verdict, "decision", "")).lower()
        reason = str(getattr(verdict, "reason", "") or "").strip()
        raw_inputs = getattr(verdict, "inputs", None)
        base_inputs: dict[str, Any] = dict(raw_inputs) if isinstance(raw_inputs, dict) else {}

        if decision == "approve":
            inputs = {"approved": True, **base_inputs}
            if reason and "note" not in inputs:
                inputs["note"] = reason[:500]
            res = await self.resolve_hitl_step(
                dag_name=step.dag_name,
                dag_run_id=step.dag_run_id,
                step_id=step.step_id,
                action="complete" if step.step_kind == "human_task" else "approve",
                inputs=inputs,
                step_kind=step.step_kind,
                expected_iteration=step.iteration,
                actor="gateway:decision-engine",
            )
            if res.get("ok") and card is not None and self._board is not None:
                await self._sync_board_card_after_auto_approve(card, step, evaluation)
            return res

        if decision == "revise":
            feedback = str(base_inputs.get("feedback") or reason or "Revision requested by judge")
            inputs = {**base_inputs, "feedback": feedback}
            if step.step_id == "plan_review":
                inputs.setdefault("PLAN_FEEDBACK", feedback)
            elif step.step_id == "ship_review":
                inputs.setdefault("REVIEW_FEEDBACK", feedback)
            return await self.resolve_hitl_step(
                dag_name=step.dag_name,
                dag_run_id=step.dag_run_id,
                step_id=step.step_id,
                action="push_back",
                inputs=inputs,
                feedback=feedback,
                step_kind=step.step_kind,
                expected_iteration=step.iteration,
                actor="gateway:decision-engine",
            )

        # decision == "deny"
        if step.step_kind == "approval":
            res = await self.resolve_hitl_step(
                dag_name=step.dag_name,
                dag_run_id=step.dag_run_id,
                step_id=step.step_id,
                action="reject",
                reason=reason or "Denied by DecisionEngine",
                step_kind="approval",
                actor="gateway:decision-engine",
            )
        else:
            feedback = reason or "Denied by DecisionEngine"
            inputs = {**base_inputs, "feedback": feedback}
            if step.step_id == "plan_review":
                inputs.setdefault("PLAN_FEEDBACK", feedback)
            elif step.step_id == "ship_review":
                inputs.setdefault("REVIEW_FEEDBACK", feedback)
            res = await self.resolve_hitl_step(
                dag_name=step.dag_name,
                dag_run_id=step.dag_run_id,
                step_id=step.step_id,
                action="push_back",
                inputs=inputs,
                feedback=feedback,
                step_kind="human_task",
                expected_iteration=step.iteration,
                actor="gateway:decision-engine",
            )
        if res.get("ok") and card is not None and self._board is not None:
            try:
                await self._board.park_card(
                    str(card["id"]),
                    BoardParkRequest(
                        reason="paused-in-review", note=reason[:500] or "Judge denied"
                    ),
                    actor="gateway:decision-engine",
                    stop_active_run=False,
                )
            except BoardError:
                pass
        return res

    async def _sync_board_card_after_auto_approve(
        self,
        card: dict[str, Any],
        step: WaitingHitlStep,
        evaluation: Any,
    ) -> None:
        assert self._board is not None
        card_id = str(card["id"])
        if step.step_id == "plan_review" and card.get("status") == "planned":
            try:
                await self._board.approve_plan(
                    card_id, actor="gateway:decision-engine", skip_dagu_callback=True
                )
            except BoardError:
                pass
        elif step.step_id == "ship_review" and card.get("status") == "review":
            latest_ev = str(card.get("latest_evidence_id") or "").strip()
            if latest_ev and self._db is not None:
                val_dict = evaluation_to_validity_dict(
                    self._decision_engine, evaluation, auto_approved_override=True
                )
                await self._db.update_board_evidence_pack_validity(
                    latest_ev, validity_json=val_dict
                )
            try:
                await self._board.ship_card(
                    card_id, actor="gateway:decision-engine", skip_dagu_callback=True
                )
            except BoardError:
                pass

    async def _surface_to_human(
        self,
        step: WaitingHitlStep,
        *,
        card: dict[str, Any] | None,
        evaluation: Any,
    ) -> None:
        verdict = getattr(evaluation, "verdict", None) if evaluation is not None else None
        advisory_note: dict[str, Any] | None = None
        if verdict is not None:
            advisory_note = {
                "policy_mode": str(getattr(evaluation, "policy_mode", "advisory")),
                "judge_name": getattr(evaluation, "judge_name", None),
                "decision": str(getattr(verdict, "decision", "escalate_human")),
                "confidence": str(getattr(verdict, "confidence", "low")),
                "reason": str(getattr(verdict, "reason", ""))[:500],
                "checks": [str(c) for c in (getattr(verdict, "checks", None) or [])],
            }

        self._seen_steps[step.key] = {
            "dag_name": step.dag_name,
            "dag_run_id": step.dag_run_id,
            "step_id": step.step_id,
            "step_name": step.step_name,
            "step_kind": step.step_kind,
            "attempt_id": step.attempt_id,
            "iteration": step.iteration,
            "card_id": str(card["id"]) if card is not None else None,
            "advisory": advisory_note,
        }

        if card is not None and self._db is not None:
            card_id = str(card["id"])
            meta = dict(card.get("metadata") or {})
            meta["dagu_hitl_kind"] = step.step_kind
            if step.iteration is not None:
                meta["dagu_hitl_iteration"] = step.iteration
            if advisory_note is not None:
                meta["hitl_advisory"] = advisory_note
            updates: dict[str, Any] = {
                "dagu_pipeline_run_id": step.dag_run_id,
                "dagu_hitl_step": step.step_id,
                "dagu_hitl_attempt_id": step.attempt_id,
                "metadata": meta,
            }
            if step.step_id == "plan_review" and card.get("status") not in ("planned", "parked"):
                updates["status"] = "planned"
                updates["plan_approved"] = False
            elif step.step_id == "ship_review" and card.get("status") not in ("review", "parked"):
                updates["status"] = "review"
            await self._db.update_board_card(card_id, updates)
            await self._db.insert_board_event(
                card_id=card_id,
                actor="gateway:hitl-bridge",
                event_type="hitl_waiting",
                stage="plan" if step.step_id == "plan_review" else "ship",
                payload={
                    "dag_name": step.dag_name,
                    "dag_run_id": step.dag_run_id,
                    "step_id": step.step_id,
                    "attempt_id": step.attempt_id,
                    "iteration": step.iteration,
                    **({"advisory": advisory_note} if advisory_note else {}),
                },
            )
            if self._event_bus is not None:
                self._event_bus.publish(
                    "board",
                    {
                        "action": "hitl_waiting",
                        "card_id": card_id,
                        "step_id": step.step_id,
                        "dagu_pipeline_run_id": step.dag_run_id,
                    },
                )
            return

        # General DAG (e.g. hitl-smoke) -> surface in Principal Attention Queue via ApprovalService
        if self._approvals is not None and callable(
            getattr(self._approvals, "create_approval", None)
        ):
            summary_lines = [step.prompt]
            if advisory_note is not None and advisory_note.get("reason"):
                summary_lines.append(
                    f"Advisory ({advisory_note['decision']}, {advisory_note['confidence']}): "
                    f"{advisory_note['reason']}"
                )
            callback_url = f"dagu://{step.dag_name}/{step.dag_run_id}/{step.step_id}"
            idem_key = (
                f"dagu-hitl:{step.dag_name}:{step.dag_run_id}:{step.step_id}:{step.attempt_id}"
            )
            try:
                await self._approvals.create_approval(
                    title=f"Workflow HITL · {step.dag_name} / {step.step_name}",
                    summary="\n".join(summary_lines),
                    risk="normal",
                    source=f"workflow:{step.dag_name}",
                    callback_url=callback_url,
                    idempotency_key=idem_key,
                    metadata={
                        "dagu_dag": step.dag_name,
                        "dagu_run_id": step.dag_run_id,
                        "dagu_step_id": step.step_id,
                        "dagu_step_kind": step.step_kind,
                        "dagu_attempt_id": step.attempt_id,
                        "dagu_iteration": step.iteration,
                        "form_schema": step.form_schema,
                        **({"advisory": advisory_note} if advisory_note else {}),
                    },
                )
            except Exception:
                log.warning(
                    "HitlBridge failed to create approval for %s/%s/%s",
                    step.dag_name,
                    step.dag_run_id,
                    step.step_id,
                    exc_info=True,
                )
        if self._event_bus is not None:
            self._event_bus.publish(
                "approvals",
                {
                    "action": "dagu_hitl_waiting",
                    "dag_name": step.dag_name,
                    "dag_run_id": step.dag_run_id,
                    "step_id": step.step_id,
                },
            )

    async def resolve_hitl_step(
        self,
        *,
        dag_name: str,
        dag_run_id: str,
        step_id: str,
        action: HitlResolveAction,
        inputs: dict[str, Any] | None = None,
        feedback: str | None = None,
        reason: str | None = None,
        step_kind: HitlStepKind = "human_task",
        expected_iteration: int | None = None,
        actor: str = "principal",
    ) -> dict[str, Any]:
        """Forward a Principal or DecisionEngine HITL resolution back to Dagu with 409 handling."""
        if self._workflows is None:
            return {
                "ok": False,
                "conflict": False,
                "status_code": 503,
                "error": "Dagu client unavailable",
            }

        payload_inputs = dict(inputs or {})
        if feedback and "feedback" not in payload_inputs:
            payload_inputs["feedback"] = feedback

        if step_kind == "human_task":
            if action in ("complete", "approve"):
                resp = await self._workflows.complete_human_task(
                    dag_name,
                    dag_run_id,
                    step_id,
                    inputs=payload_inputs or {"approved": True},
                )
            elif action == "push_back":
                resp = await self._workflows.push_back_human_task(
                    dag_name,
                    dag_run_id,
                    step_id,
                    inputs=payload_inputs,
                    expected_iteration=expected_iteration,
                )
            else:
                # reject on human_task -> stop run or reject_step fallback
                stop_fn = getattr(self._workflows, "stop_dag_run", None)
                if callable(stop_fn):
                    stopped = bool(await stop_fn(dag_name, dag_run_id))
                    self._clear_seen(dag_name, dag_run_id, step_id)
                    return {
                        "ok": stopped,
                        "conflict": not stopped,
                        "status_code": 200 if stopped else 409,
                    }
                return {
                    "ok": False,
                    "conflict": False,
                    "status_code": 400,
                    "error": "Unsupported reject on human_task",
                }
        else:
            if action in ("complete", "approve"):
                resp = await self._workflows.approve_step(
                    dag_name,
                    dag_run_id,
                    step_id,
                    inputs=payload_inputs or None,
                )
            elif action == "push_back":
                resp = await self._workflows.push_back_step(
                    dag_name,
                    dag_run_id,
                    step_id,
                    feedback=feedback or str(payload_inputs.get("feedback") or ""),
                    inputs=payload_inputs or None,
                )
            else:
                resp = await self._workflows.reject_step(
                    dag_name,
                    dag_run_id,
                    step_id,
                    reason=reason or feedback or f"Rejected by {actor}",
                )

        status_code = int(getattr(resp, "status_code", 200))
        if status_code == 409:
            detail = str(getattr(resp, "text", "") or "Conflict / stale iteration").strip()[:300]
            log.info(
                "Dagu HITL %s on %s/%s/%s returned 409 Conflict: %s",
                action,
                dag_name,
                dag_run_id,
                step_id,
                detail,
            )
            return {
                "ok": False,
                "conflict": True,
                "status_code": 409,
                "error": detail,
            }

        if status_code >= 400:
            detail = str(getattr(resp, "text", "") or f"HTTP {status_code}").strip()[:300]
            return {
                "ok": False,
                "conflict": False,
                "status_code": status_code,
                "error": detail,
            }

        self._clear_seen(dag_name, dag_run_id, step_id)
        return {"ok": True, "conflict": False, "status_code": status_code, "actor": actor}

    def _clear_seen(self, dag_name: str, dag_run_id: str, step_id: str) -> None:
        for key in list(self._seen_steps.keys()):
            if key[0] == dag_name and key[1] == dag_run_id and key[2] == step_id:
                self._seen_steps.pop(key, None)

    async def _reconcile_external_board_resolutions(
        self,
        active_keys: set[tuple[str, str, str, str]],
    ) -> int:
        """Reconcile direct Dagu UI completions back into ``board_cards``."""
        if self._db is None or self._board is None:
            return 0
        get_run = getattr(self._workflows, "get_dag_run", None)
        if not callable(get_run):
            return 0

        cards = await self._db.list_board_cards(limit=200)
        reconciled = 0
        for card in cards:
            pipeline_run_id = str(card.get("dagu_pipeline_run_id") or "").strip()
            hitl_step = str(card.get("dagu_hitl_step") or "").strip()
            if not pipeline_run_id or not hitl_step:
                continue

            # Still waiting in Dagu? Keep waiting.
            still_waiting = any(
                k[0] == "work-board-pipeline" and k[1] == pipeline_run_id and k[2] == hitl_step
                for k in active_keys
            )
            if still_waiting:
                continue

            try:
                run_info = await get_run("work-board-pipeline", pipeline_run_id)
            except Exception:
                continue
            if not isinstance(run_info, dict):
                continue

            node = self._find_node(run_info, hitl_step)
            if node is None:
                continue
            code = node.get("status")
            label = str(node.get("statusLabel") or node.get("status_label") or "").strip().lower()
            card_id = str(card["id"])

            if (isinstance(code, int) and code in _SUCCESS_CODES) or label in (
                "succeeded",
                "success",
                "finished",
                "partial_success",
            ):
                if (
                    hitl_step == "plan_review"
                    and card.get("status") == "planned"
                    and not card.get("plan_approved")
                ):
                    await self._board.approve_plan(
                        card_id, actor="dagu:ui", skip_dagu_callback=True
                    )
                elif hitl_step == "ship_review" and card.get("status") == "review":
                    await self._board.ship_card(card_id, actor="dagu:ui", skip_dagu_callback=True)
                else:
                    await self._db.update_board_card(
                        card_id,
                        {"dagu_hitl_step": None, "dagu_hitl_attempt_id": None},
                    )
                reconciled += 1
            elif (isinstance(code, int) and code in _FAIL_OR_ABORT_CODES) or label in (
                "failed",
                "aborted",
                "rejected",
            ):
                await self._db.update_board_card(
                    card_id,
                    {"dagu_hitl_step": None, "dagu_hitl_attempt_id": None},
                )
                if card.get("status") in ("planned", "review"):
                    try:
                        await self._board.park_card(
                            card_id,
                            BoardParkRequest(
                                reason="paused-in-review",
                                note=f"Dagu UI resolved {hitl_step} with status {label or code}",
                            ),
                            actor="dagu:ui",
                            stop_active_run=False,
                        )
                    except BoardError:
                        pass
                reconciled += 1
            else:
                # Step rewound / pushed back in Dagu UI (e.g. status reset to not_started/running earlier step)
                next_status = "backlog" if hitl_step == "plan_review" else "planned"
                await self._db.update_board_card(
                    card_id,
                    {
                        "status": next_status,
                        "plan_approved": False if hitl_step == "plan_review" else True,
                        "dagu_hitl_step": None,
                        "dagu_hitl_attempt_id": None,
                    },
                )
                await self._db.insert_board_event(
                    card_id=card_id,
                    actor="dagu:ui",
                    event_type="hitl_pushed_back_external",
                    stage="plan" if hitl_step == "plan_review" else "build",
                    payload={
                        "step_id": hitl_step,
                        "dagu_pipeline_run_id": pipeline_run_id,
                        "to_status": next_status,
                        "card_short_id": short_handle(card_id),
                    },
                )
                reconciled += 1
        return reconciled

    @staticmethod
    def _find_node(run_info: dict[str, Any], step_id: str) -> dict[str, Any] | None:
        raw_nodes = run_info.get("nodes")
        if not isinstance(raw_nodes, list):
            return None
        for node in raw_nodes:
            if not isinstance(node, dict):
                continue
            step_meta = node.get("step") if isinstance(node.get("step"), dict) else {}
            cid = str(
                step_meta.get("id")
                or step_meta.get("name")
                or node.get("id")
                or node.get("name")
                or ""
            ).strip()
            if cid == step_id:
                return node
        return None


__all__ = ["HitlBridge", "HitlResolveAction", "HitlStepKind", "WaitingHitlStep"]
