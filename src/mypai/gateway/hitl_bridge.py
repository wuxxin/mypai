"""Bidirectional Dagu v2.31.1 HITL Bridge for general ``human.task`` & approval workflows.

Event-driven bridge woken by Dagu ``handler_on.{success,failure,exit}`` and pre-gate
callbacks (``POST /internal/workflows/hitl/wake``) plus per-step ``loop.call_at``
expiry timers (zero steady-state polling). Routes newly detected waiting steps
(status ``7`` / ``Waiting``) through ``DecisionEngine`` (``kind="workflow_human_gate"``),
auto-resolves eligible ``delegate`` verdicts via Dagu REST API with optimistic
concurrency, surfaces ``human_only`` / ``advisory`` / ``escalate_human`` steps via
``PrincipalRoutingEngine.route_approval(...)`` (falling back to
``ApprovalService.create_approval``), forwards Principal resolutions back to Dagu
with HTTP 409 handling, and reconciles direct Dagu UI resolutions back into pending
Gateway approvals.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal

from mypai.gateway.board import build_decision_request
from mypai.gateway.config import GatewayConfig
from mypai.gateway.decisions import derive_presence_state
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

# Work Board stage DAGs are orchestrated exclusively by BoardDispatcher + BoardService.
_WORK_BOARD_STAGE_DAGS: frozenset[str] = frozenset(
    {
        "intake-local",
        "plan-local",
        "plan-cloud",
        "build-local",
        "build-cloud",
        "verify-local",
        "verify-cloud",
        "ship-serial",
    }
)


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
    risk_level: Literal["low", "normal", "high"] = "normal"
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


def _detect_step_risk(
    human_meta: dict[str, Any],
    step_meta: dict[str, Any],
    run_params: dict[str, str],
) -> Literal["low", "normal", "high"]:
    for raw in (
        human_meta.get("risk_level"),
        human_meta.get("risk"),
        step_meta.get("risk_level"),
        step_meta.get("risk"),
        run_params.get("RISK_LEVEL"),
        run_params.get("risk_level"),
    ):
        val = str(raw or "").strip().lower()
        if val == "high":
            return "high"
        if val == "low":
            return "low"
        if val == "normal":
            return "normal"
    return "normal"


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
        risk_level = _detect_step_risk(human_meta, step_meta, run_params)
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
                risk_level=risk_level,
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
        approvals: Any | None = None,
        routing: Any | None = None,
        decision_engine: Any | None = None,
        presence: Any | None = None,
        event_bus: UiEventBus | None = None,
    ) -> None:
        self._cfg = config
        self._workflows = workflows
        self._approvals = approvals
        self._routing = routing
        self._decision_engine = decision_engine
        self._presence = presence
        self._event_bus = event_bus
        self._wake_event = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        # Track surfaced waiting steps by (dag_name, dag_run_id, step_id, attempt_id)
        self._seen_steps: dict[tuple[str, str, str, str], dict[str, Any]] = {}
        self._step_timers: dict[tuple[str, str, str, str], asyncio.TimerHandle] = {}
        self._delayed_wakes: set[asyncio.TimerHandle] = set()

    @property
    def pending_steps(self) -> list[dict[str, Any]]:
        """Snapshot of currently tracked waiting HITL steps."""
        return [dict(v) for v in self._seen_steps.values()]

    def wake(self, *, delay_seconds: float = 0.0) -> None:
        """Immediately wake the HITL bridge (with optional one-shot follow-up timer for pre-gate)."""
        self._wake_event.set()
        if delay_seconds > 0.0 and not self._stopping:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                return
            handle_box: list[asyncio.TimerHandle] = []

            def _fire() -> None:
                if handle_box:
                    self._delayed_wakes.discard(handle_box[0])
                if not self._stopping:
                    self._wake_event.set()

            handle = loop.call_later(float(delay_seconds), _fire)
            handle_box.append(handle)
            self._delayed_wakes.add(handle)

    def _schedule_step_deadline(
        self,
        step_key: tuple[str, str, str, str],
        *,
        expires_at: Any | None = None,
    ) -> None:
        """Arm a per-step ``loop.call_at`` TimerHandle so expiry reconciles without polling."""
        old = self._step_timers.pop(step_key, None)
        if old is not None:
            old.cancel()
        if self._stopping:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        delay_s: float | None = None
        if isinstance(expires_at, str) and expires_at.strip():
            raw = expires_at.strip()
            if raw.endswith(("Z", "z")):
                raw = raw[:-1] + "+00:00"
            try:
                dt = datetime.fromisoformat(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=timezone.utc)
                delay_s = max(
                    0.05, (dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
                )
            except ValueError:
                delay_s = None
        elif isinstance(expires_at, datetime):
            dt = (
                expires_at
                if expires_at.tzinfo is not None
                else expires_at.replace(tzinfo=timezone.utc)
            )
            delay_s = max(
                0.05, (dt.astimezone(timezone.utc) - datetime.now(timezone.utc)).total_seconds()
            )

        if delay_s is None:
            ttl = getattr(getattr(self._cfg, "routing", None), "default_approval_ttl_seconds", None)
            if isinstance(ttl, (int, float)) and ttl > 0:
                delay_s = float(ttl)

        if delay_s is None:
            return

        def _on_deadline() -> None:
            self._step_timers.pop(step_key, None)
            if not self._stopping:
                self._wake_event.set()

        self._step_timers[step_key] = loop.call_at(loop.time() + delay_s, _on_deadline)

    def _cancel_all_timers(self) -> None:
        for handle in list(self._step_timers.values()):
            handle.cancel()
        self._step_timers.clear()
        for handle in list(self._delayed_wakes):
            handle.cancel()
        self._delayed_wakes.clear()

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
        self._cancel_all_timers()
        self._wake_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def _run_loop(self) -> None:
        """Pure event-driven loop: one startup reconciliation tick, then wait for wake callbacks."""
        while not self._stopping:
            self._wake_event.clear()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("HitlBridge tick failed", exc_info=True)
            if self._stopping:
                break
            try:
                await self._wake_event.wait()
            except asyncio.CancelledError:
                raise

    def _current_presence_state(self) -> str:
        return derive_presence_state(self._presence)

    async def tick(self) -> dict[str, Any]:
        """Poll Dagu for waiting runs, route new HITL steps, and reconcile external UI decisions."""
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
                if not dag_name or not dag_run_id or dag_name in _WORK_BOARD_STAGE_DAGS:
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

            # Reconcile surfaced steps that disappeared (resolved directly in Dagu Web UI)
            gone_entries: list[dict[str, Any]] = []
            for old_key in list(self._seen_steps.keys()):
                if old_key not in active_keys:
                    entry = self._seen_steps.pop(old_key, None)
                    timer = self._step_timers.pop(old_key, None)
                    if timer is not None:
                        timer.cancel()
                    if entry is not None:
                        gone_entries.append(entry)

            reconciled = await self._reconcile_external_resolutions(gone_entries)
            return {
                "processed": processed,
                "auto_resolved": auto_resolved,
                "surfaced": surfaced,
                "reconciled": reconciled,
            }

    async def _handle_waiting_step(self, step: WaitingHitlStep) -> str:
        risk_level = step.risk_level
        req = build_decision_request(
            kind="workflow_human_gate",
            source=f"dagu:{step.dag_name}",
            origin_type="workflow",
            risk_level=risk_level,
            presence_state=self._current_presence_state(),
            title=f"{step.dag_name}: {step.step_name}",
            summary=step.prompt,
            dag_name=step.dag_name,
            step_name=step.step_id,
            form_schema=step.form_schema,
            context_artifacts={
                "dag_run_id": step.dag_run_id,
                "step_kind": step.step_kind,
                "artifacts": step.artifacts,
            },
            target_entity_id=f"{step.dag_name}:{step.dag_run_id}:{step.step_id}",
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

        if can_auto:
            res = await self._auto_resolve_step(step, verdict=verdict)
            if res.get("ok"):
                return "auto_resolved"
            if res.get("conflict"):
                return "conflict"

        await self._surface_to_human(step, evaluation=evaluation)
        return "surfaced"

    async def _auto_resolve_step(
        self,
        step: WaitingHitlStep,
        *,
        verdict: Any,
    ) -> dict[str, Any]:
        decision = str(getattr(verdict, "decision", "")).lower()
        reason = str(getattr(verdict, "reason", "") or "").strip()
        raw_inputs = getattr(verdict, "inputs", None)
        base_inputs: dict[str, Any] = dict(raw_inputs) if isinstance(raw_inputs, dict) else {}

        if decision == "approve":
            inputs = {"approved": True, **base_inputs}
            if reason and "note" not in inputs:
                inputs["note"] = reason[:500]
            return await self.resolve_hitl_step(
                dag_name=step.dag_name,
                dag_run_id=step.dag_run_id,
                step_id=step.step_id,
                action="complete" if step.step_kind == "human_task" else "approve",
                inputs=inputs,
                step_kind=step.step_kind,
                expected_iteration=step.iteration,
                actor="gateway:decision-engine",
            )

        if decision == "revise":
            feedback = str(base_inputs.get("feedback") or reason or "Revision requested by judge")
            inputs = {**base_inputs, "feedback": feedback}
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
            return await self.resolve_hitl_step(
                dag_name=step.dag_name,
                dag_run_id=step.dag_run_id,
                step_id=step.step_id,
                action="reject",
                reason=reason or "Denied by DecisionEngine",
                step_kind="approval",
                actor="gateway:decision-engine",
            )

        feedback = reason or "Denied by DecisionEngine"
        inputs = {**base_inputs, "feedback": feedback}
        return await self.resolve_hitl_step(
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

    async def _surface_to_human(
        self,
        step: WaitingHitlStep,
        *,
        evaluation: Any,
    ) -> None:
        verdict = getattr(evaluation, "verdict", None) if evaluation is not None else None
        advisory_note: dict[str, Any] | None = None
        decision_str = ""
        if verdict is not None:
            decision_str = str(getattr(verdict, "decision", "escalate_human")).lower()
            advisory_note = {
                "policy_mode": str(getattr(evaluation, "policy_mode", "advisory")),
                "judge_name": getattr(evaluation, "judge_name", None),
                "decision": decision_str,
                "confidence": str(getattr(verdict, "confidence", "low")),
                "reason": str(getattr(verdict, "reason", ""))[:500],
                "checks": [str(c) for c in (getattr(verdict, "checks", None) or [])],
            }

        approval_risk: Literal["normal", "high"] = (
            "high"
            if (step.risk_level == "high" or decision_str == "escalate_high_risk")
            else "normal"
        )
        summary_lines = [step.prompt]
        if advisory_note is not None and advisory_note.get("reason"):
            summary_lines.append(
                f"Advisory ({advisory_note['decision']}, {advisory_note['confidence']}): "
                f"{advisory_note['reason']}"
            )

        callback_url = f"dagu://{step.dag_name}/{step.dag_run_id}/{step.step_id}"
        idem_key = f"dagu-hitl:{step.dag_name}:{step.dag_run_id}:{step.step_id}:{step.attempt_id}"
        meta: dict[str, Any] = {
            "dagu_dag": step.dag_name,
            "dagu_run_id": step.dag_run_id,
            "dagu_step_id": step.step_id,
            "dagu_step_kind": step.step_kind,
            "dagu_attempt_id": step.attempt_id,
            "dagu_iteration": step.iteration,
            "form_schema": step.form_schema,
            **({"advisory": advisory_note} if advisory_note else {}),
        }

        created_approval: dict[str, Any] | None = None
        route_fn = (
            getattr(self._routing, "route_approval", None) if self._routing is not None else None
        )
        if callable(route_fn):
            try:
                created_approval = await route_fn(
                    source=f"workflow:{step.dag_name}",
                    title=f"Workflow HITL · {step.dag_name} / {step.step_name}",
                    summary="\n".join(summary_lines),
                    risk=approval_risk,
                    mode="async",
                    callback_url=callback_url,
                    idempotency_key=idem_key,
                    metadata=meta,
                    origin_type="workflow",
                    caller_type="workflow",
                )
            except Exception:
                log.warning(
                    "HitlBridge failed to route approval for %s/%s/%s",
                    step.dag_name,
                    step.dag_run_id,
                    step.step_id,
                    exc_info=True,
                )
        elif self._approvals is not None and callable(
            getattr(self._approvals, "create_approval", None)
        ):
            try:
                created_approval = await self._approvals.create_approval(
                    title=f"Workflow HITL · {step.dag_name} / {step.step_name}",
                    summary="\n".join(summary_lines),
                    risk=approval_risk,
                    mode="async",
                    source=f"workflow:{step.dag_name}",
                    callback_url=callback_url,
                    idempotency_key=idem_key,
                    metadata=meta,
                )
            except Exception:
                log.warning(
                    "HitlBridge failed to create approval for %s/%s/%s",
                    step.dag_name,
                    step.dag_run_id,
                    step.step_id,
                    exc_info=True,
                )

        approval_id = (
            str(created_approval.get("id") or "").strip() or None
            if isinstance(created_approval, dict)
            else None
        )
        self._seen_steps[step.key] = {
            "dag_name": step.dag_name,
            "dag_run_id": step.dag_run_id,
            "step_id": step.step_id,
            "step_name": step.step_name,
            "step_kind": step.step_kind,
            "attempt_id": step.attempt_id,
            "iteration": step.iteration,
            "approval_id": approval_id,
            "advisory": advisory_note,
        }
        self._schedule_step_deadline(
            step.key,
            expires_at=created_approval.get("expires_at")
            if isinstance(created_approval, dict)
            else None,
        )

        if self._event_bus is not None:
            self._event_bus.publish(
                "approvals",
                {
                    "action": "workflow_human_gate_waiting",
                    "dag_name": step.dag_name,
                    "dag_run_id": step.dag_run_id,
                    "step_id": step.step_id,
                    "approval_id": approval_id,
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
                timer = self._step_timers.pop(key, None)
                if timer is not None:
                    timer.cancel()

    async def _reconcile_external_resolutions(self, gone_entries: list[dict[str, Any]]) -> int:
        """Reconcile general DAG HITL steps resolved directly in Dagu UI into Gateway approvals."""
        if not gone_entries or self._approvals is None:
            return 0
        get_run = getattr(self._workflows, "get_dag_run", None)
        resolve_approval = getattr(self._approvals, "resolve_approval", None)
        get_approval = getattr(self._approvals, "get_approval", None)
        if not callable(get_run) or not callable(resolve_approval):
            return 0

        reconciled = 0
        for entry in gone_entries:
            approval_id = str(entry.get("approval_id") or "").strip()
            dag_name = str(entry.get("dag_name") or "").strip()
            dag_run_id = str(entry.get("dag_run_id") or "").strip()
            step_id = str(entry.get("step_id") or "").strip()
            if not approval_id or not dag_name or not dag_run_id or not step_id:
                continue

            if callable(get_approval):
                try:
                    existing = await get_approval(approval_id)
                except Exception:
                    continue
                if isinstance(existing, dict) and existing.get("status") != "pending":
                    continue

            try:
                run_info = await get_run(dag_name, dag_run_id)
            except Exception:
                continue
            if not isinstance(run_info, dict):
                continue

            node = self._find_node(run_info, step_id)
            if node is None:
                continue
            code = node.get("status")
            label = str(node.get("statusLabel") or node.get("status_label") or "").strip().lower()

            if (isinstance(code, int) and code in _SUCCESS_CODES) or label in (
                "succeeded",
                "success",
                "finished",
                "partial_success",
            ):
                decision = "approved"
                note = f"Resolved in Dagu UI ({dag_name}/{step_id}: {label or code})"
            elif (isinstance(code, int) and code in _FAIL_OR_ABORT_CODES) or label in (
                "failed",
                "aborted",
                "rejected",
            ):
                decision = "denied"
                note = f"Rejected/failed in Dagu UI ({dag_name}/{step_id}: {label or code})"
            else:
                decision = "cancelled"
                note = f"Pushed back or rewound in Dagu UI ({dag_name}/{step_id}: {label or code})"

            try:
                res = await resolve_approval(
                    approval_id,
                    decision=decision,
                    resolved_by="dagu:ui",
                    note=note,
                )
                if res is not None:
                    reconciled += 1
            except Exception:
                log.debug(
                    "HitlBridge failed to reconcile external approval %s",
                    approval_id,
                    exc_info=True,
                )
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
