"""JIT Work Board Dispatcher: stuck-card/staleness reconciliation + per-stage dispatch."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any, cast

from mypai.gateway.board import BoardService
from mypai.gateway.board_db import BoardDbProtocol
from mypai.gateway.board_schemas import (
    STAGE_QUEUE_BY_DAG,
    BoardLane,
    BoardParkRequest,
    BoardPrivacyScope,
    BoardStage,
    StageRouteSpec,
    parse_stage_routes,
)
from mypai.gateway.config import GatewayConfig
from mypai.http_clients import (
    DAGU_STATUS_ABORTED,
    DAGU_STATUS_FAILED,
    DAGU_STATUS_NOT_STARTED,
    DAGU_STATUS_PARTIAL_SUCCESS,
    DAGU_STATUS_QUEUED,
    DAGU_STATUS_REJECTED,
    DAGU_STATUS_RUNNING,
    DAGU_STATUS_SUCCESS,
    DAGU_STATUS_WAITING,
)
from mypai.ids import generate_uuidv7

if TYPE_CHECKING:
    from mypai.gateway.events import UiEventBus

log = logging.getLogger(__name__)

_LOCAL_EXEC_DAGS = frozenset({"verify-local", "build-local", "plan-local"})
_ACTIVE_CARD_STATUSES = frozenset({"planning", "building", "verifying", "shipping"})
_ORPHAN_IMMEDIATE_STATUSES = frozenset({"planning", "building", "shipping"})
_ACTIVE_DAGU_STATUS_LABELS = frozenset({"running", "queued", "waiting", "not_started"})
_WAITING_DAGU_STATUS_LABELS = frozenset({"waiting"})
_TERMINAL_ABORT_STATUS_LABELS = frozenset({"aborted", "cancelled", "canceled"})
_TERMINAL_FAIL_STATUS_LABELS = frozenset({"failed", "error", "rejected"})
_TERMINAL_SUCCEED_STATUS_LABELS = frozenset({"succeeded", "success", "finished", "partial_success"})

# Verified Dagu v2.31.1 numeric status codes:
# 0=NotStarted, 1=Running, 2=Failed, 3=Aborted, 4=Success, 5=Queued, 6=PartialSuccess, 7=Waiting, 8=Rejected
_ACTIVE_DAGU_STATUS_CODES = frozenset(
    {
        DAGU_STATUS_NOT_STARTED,
        DAGU_STATUS_RUNNING,
        DAGU_STATUS_QUEUED,
        DAGU_STATUS_WAITING,
    }
)
_ABORT_DAGU_STATUS_CODES = frozenset({DAGU_STATUS_ABORTED})
_FAIL_DAGU_STATUS_CODES = frozenset({DAGU_STATUS_FAILED, DAGU_STATUS_REJECTED})
_SUCCEED_DAGU_STATUS_CODES = frozenset({DAGU_STATUS_SUCCESS, DAGU_STATUS_PARTIAL_SUCCESS})


def _parse_utc_dt(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo is not None else raw.replace(tzinfo=timezone.utc)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return (
            dt.astimezone(timezone.utc)
            if dt.tzinfo is not None
            else dt.replace(tzinfo=timezone.utc)
        )
    return None


def _is_waiting_run(run_info: dict[str, Any] | None) -> bool:
    if not isinstance(run_info, dict):
        return False
    label = str(run_info.get("statusLabel") or run_info.get("status_label") or "").strip().lower()
    if label in _WAITING_DAGU_STATUS_LABELS:
        return True
    raw_code = run_info.get("status")
    return (
        isinstance(raw_code, int)
        and not isinstance(raw_code, bool)
        and raw_code == DAGU_STATUS_WAITING
    )


def _infer_stage_from_card(card: dict[str, Any]) -> BoardStage:
    status = str(card.get("status") or "")
    if status == "planning":
        return "plan"
    if status == "building":
        return "build"
    if status == "verifying":
        return "verify"
    if status == "shipping":
        return "ship"
    if status == "ideas":
        return "intake"

    dag = str(card.get("active_dagu_dag") or "").strip().lower()
    if dag.startswith("plan-"):
        return "plan"
    if dag.startswith("build-"):
        return "build"
    if dag.startswith("verify-"):
        return "verify"
    if dag.startswith("ship"):
        return "ship"
    return "intake"


def _classify_dagu_run_state(run_info: dict[str, Any] | None) -> tuple[str, str]:
    """Return ('active'|'aborted'|'failed', reason) for a Dagu GET /api/v1/dag-runs/{name}/{id} response."""
    if run_info is None:
        return "failed", "Dagu run not found (HTTP 404)"

    label = str(run_info.get("statusLabel") or run_info.get("status_label") or "").strip().lower()
    raw_code = run_info.get("status")
    code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None

    if label in _ACTIVE_DAGU_STATUS_LABELS:
        return "active", ""
    if label in _TERMINAL_ABORT_STATUS_LABELS:
        return "aborted", f"Dagu run aborted ('{label}')"
    if label in _TERMINAL_FAIL_STATUS_LABELS:
        return "failed", f"Dagu run ended with status '{label}'"
    if label in _TERMINAL_SUCCEED_STATUS_LABELS:
        return "failed", f"Dagu run finished ('{label}') without reporting stage-complete"

    if code in _ACTIVE_DAGU_STATUS_CODES:
        return "active", ""
    if code in _ABORT_DAGU_STATUS_CODES:
        return "aborted", f"Dagu run aborted (status code {code})"
    if code in _FAIL_DAGU_STATUS_CODES:
        return "failed", f"Dagu run ended with status code {code}"
    if code in _SUCCEED_DAGU_STATUS_CODES:
        return "failed", f"Dagu run finished (code {code}) without reporting stage-complete"

    # Unknown shape -> keep active rather than prematurely killing a live run
    return "active", ""


def _resolve_card_stage_route(
    card: dict[str, Any], stage: BoardStage
) -> tuple[BoardPrivacyScope, StageRouteSpec]:
    raw_scope = str(card.get("privacy_scope") or "private_required").strip()
    scope: BoardPrivacyScope = "non_private" if raw_scope == "non_private" else "private_required"
    routes = parse_stage_routes(card.get("stage_routes"), scope)
    return scope, routes.for_stage(stage)


def _build_stage_params(
    card: dict[str, Any],
    stage: BoardStage,
    *,
    privacy_scope: BoardPrivacyScope,
    stage_route: StageRouteSpec,
) -> dict[str, str]:
    params: dict[str, str] = {
        "CARD_ID": str(card["id"]),
        "PRIVACY_SCOPE": privacy_scope,
        "STAGE_LANE": stage_route.lane,
    }
    if stage != "ship":
        params["RUNNER"] = stage_route.runner
    if stage in ("build", "verify"):
        if card.get("plan_id"):
            params["PLAN_ID"] = str(card["plan_id"])
    if stage in ("verify", "ship"):
        if card.get("build_commit_sha"):
            params["BUILD_COMMIT_SHA"] = str(card["build_commit_sha"])
    if stage == "ship":
        if card.get("approval_id"):
            params["APPROVAL_ID"] = str(card["approval_id"])
    return params


class BoardDispatcher:
    """Background JIT controller reconciling Dagu runs and dispatching hybrid Work Board DAGs."""

    def __init__(
        self,
        config: GatewayConfig,
        db: BoardDbProtocol,
        board: BoardService,
        workflows: Any,
        *,
        event_bus: UiEventBus | None = None,
    ) -> None:
        self._cfg = config
        self._db: BoardDbProtocol = db
        self._board = board
        self._workflows = workflows
        self._event_bus = event_bus
        self._wake_event = asyncio.Event()
        self._tick_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stopping = False
        self._deadline_handles: dict[str, asyncio.TimerHandle] = {}
        self._delayed_wake_handle: asyncio.TimerHandle | None = None
        self._drain_retry_counts: dict[str, int] = {}

    _DRAIN_RETRY_DELAYS: tuple[float, ...] = (2.5, 5.0)

    def _schedule_bounded_drain_wake(self, queue_name: str) -> bool:
        """Arm at most len(_DRAIN_RETRY_DELAYS) post-exit re-checks per queue (zero unbounded polling)."""
        attempt = self._drain_retry_counts.get(queue_name, 0)
        if attempt >= len(self._DRAIN_RETRY_DELAYS):
            return False
        delay = self._DRAIN_RETRY_DELAYS[attempt]
        self._drain_retry_counts[queue_name] = attempt + 1
        self.wake(delay_seconds=delay, _internal_drain=True)
        return True

    def wake(self, *, delay_seconds: float = 0.0, _internal_drain: bool = False) -> None:
        """Immediately wake the dispatcher loop, or arm a single coalesced delayed wake."""
        if self._stopping:
            return
        if not _internal_drain:
            self._drain_retry_counts.clear()
        if delay_seconds <= 0.0:
            self._wake_event.set()
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            self._wake_event.set()
            return
        if self._delayed_wake_handle is not None:
            self._delayed_wake_handle.cancel()

        def _fire_delayed() -> None:
            self._delayed_wake_handle = None
            if not self._stopping:
                self._wake_event.set()

        self._delayed_wake_handle = loop.call_at(
            loop.time() + float(delay_seconds),
            _fire_delayed,
        )

    def _schedule_deadline(self, key: str, fire_at: datetime, *, now: datetime) -> None:
        """Arm a per-run ``loop.call_at`` TimerHandle for stage timeouts or backoff expiry."""
        old = self._deadline_handles.pop(key, None)
        if old is not None:
            old.cancel()
        if self._stopping:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        delay_s = max(0.01, (fire_at - now).total_seconds())

        def _on_deadline() -> None:
            self._deadline_handles.pop(key, None)
            if not self._stopping:
                self._wake_event.set()

        self._deadline_handles[key] = loop.call_at(loop.time() + delay_s, _on_deadline)

    def _prune_deadlines(self, active_keys: set[str]) -> None:
        for key in list(self._deadline_handles.keys()):
            if key not in active_keys:
                handle = self._deadline_handles.pop(key, None)
                if handle is not None:
                    handle.cancel()

    def _cancel_all_deadlines(self) -> None:
        for handle in list(self._deadline_handles.values()):
            handle.cancel()
        self._deadline_handles.clear()
        if self._delayed_wake_handle is not None:
            self._delayed_wake_handle.cancel()
            self._delayed_wake_handle = None

    async def start(self) -> None:
        if not self._cfg.board.enabled:
            log.info("BoardDispatcher disabled via config.board.enabled=false")
            return
        if self._task is not None and not self._task.done():
            return
        self._stopping = False
        self._task = asyncio.create_task(self._run_loop(), name="board-dispatcher")
        self._wake_event.set()

    async def stop(self) -> None:
        self._stopping = True
        self._cancel_all_deadlines()
        self._wake_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._task = None

    async def _run_loop(self) -> None:
        """Pure event-driven loop: startup catch-up tick, then wait for wakes / TimerHandles."""
        while not self._stopping:
            self._wake_event.clear()
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("BoardDispatcher tick failed", exc_info=True)
            if self._stopping:
                break
            try:
                await self._wake_event.wait()
            except asyncio.CancelledError:
                raise

    async def tick(self) -> dict[str, Any]:
        """Run one crash/staleness-reconciliation + JIT dispatch pass (serialized by _tick_lock)."""
        if not self._cfg.board.enabled or self._workflows is None:
            return {"reconciled": 0, "dispatched": []}

        async with self._tick_lock:
            reconciled = await self._reconcile_active_runs()
            dispatched = await self._dispatch_pending()
            return {"reconciled": reconciled, "dispatched": dispatched}

    def _stage_wall_limit_seconds(self, stage: BoardStage) -> float:
        base_timeout = int(self._cfg.board.stage_timeouts.for_stage(stage))
        grace = int(self._cfg.board.stage_grace_seconds)
        return float(base_timeout + grace)

    async def _reconcile_active_runs(self) -> int:
        get_dag_run = getattr(self._workflows, "get_dag_run", None)
        stop_dag_run = getattr(self._workflows, "stop_dag_run", None)
        now = datetime.now(timezone.utc)

        active_cards = await self._db.list_active_board_cards()
        reconciled = 0
        scheduled_keys: set[str] = set()
        for card in active_cards:
            card_id = str(card["id"])
            status = str(card.get("status") or "")
            run_id = str(card.get("active_dagu_run_id") or "").strip()
            dag_name = str(card.get("active_dagu_dag") or "").strip()
            stage = _infer_stage_from_card(card)

            # Respect active exponential backoff window before touching card
            backoff_dt = _parse_utc_dt(card.get("backoff_until"))
            if backoff_dt is not None and backoff_dt > now:
                bkey = f"{card_id}:backoff"
                scheduled_keys.add(bkey)
                self._schedule_deadline(bkey, backoff_dt, now=now)
                continue

            # Case 1: Active status with NULL active_dagu_run_id (orphaned / stuck card)
            if not run_id or not dag_name:
                if status in _ORPHAN_IMMEDIATE_STATUSES:
                    await self._board.fail_active_stage(
                        card,
                        stage=stage,
                        dagu_run_id=run_id,
                        error=f"Card stuck in {status!r} with missing active_dagu_run_id",
                        error_class="unknown",
                        actor="dispatcher",
                        event_type="run_reconciled_orphaned",
                    )
                    reconciled += 1
                elif status == "verifying":
                    # Freshly built cards intentionally wait in 'verifying' with NULL run_id
                    # until _dispatch_pending claims them; only reconcile if stage_started_at is stale.
                    started_dt = _parse_utc_dt(card.get("stage_started_at"))
                    if started_dt is not None:
                        limit_s = self._stage_wall_limit_seconds("verify")
                        if (now - started_dt).total_seconds() > limit_s:
                            await self._board.fail_active_stage(
                                card,
                                stage="verify",
                                dagu_run_id="",
                                error=(
                                    f"Card stuck in 'verifying' with no active run for "
                                    f">{int(limit_s)}s"
                                ),
                                error_class="timeout",
                                actor="dispatcher",
                                event_type="run_reconciled_timeout",
                            )
                            reconciled += 1
                        else:
                            tkey = f"{card_id}:timeout"
                            scheduled_keys.add(tkey)
                            self._schedule_deadline(
                                tkey,
                                started_dt + timedelta(seconds=limit_s),
                                now=now,
                            )
                continue

            if not callable(get_dag_run):
                continue

            try:
                run_info = await get_dag_run(dag_name, run_id)
            except Exception as exc:
                log.debug(
                    "Skipping reconciliation for %s (%s/%s): Dagu query failed: %s",
                    card_id,
                    dag_name,
                    run_id,
                    exc,
                )
                continue

            state, reason = _classify_dagu_run_state(run_info)
            if state == "active":
                # Wall-clock staleness guard (skip while paused on human.task / waiting step)
                if not _is_waiting_run(run_info):
                    dagu_started = (
                        _parse_utc_dt(run_info.get("startedAt") or run_info.get("started_at"))
                        if isinstance(run_info, dict)
                        else None
                    )
                    card_started = _parse_utc_dt(card.get("stage_started_at"))
                    started_ref = dagu_started or card_started
                    if started_ref is not None:
                        limit_s = self._stage_wall_limit_seconds(stage)
                        elapsed_s = (now - started_ref).total_seconds()
                        if elapsed_s > limit_s:
                            if callable(stop_dag_run):
                                try:
                                    await stop_dag_run(dag_name, run_id)
                                except Exception as exc:
                                    log.warning(
                                        "Could not stop stale Dagu run %s/%s for %s: %s",
                                        dag_name,
                                        run_id,
                                        card_id,
                                        exc,
                                    )
                            await self._board.fail_active_stage(
                                card,
                                stage=stage,
                                dagu_run_id=run_id,
                                error=(
                                    f"Stage {stage} exceeded wall-clock timeout "
                                    f"({int(elapsed_s)}s > {int(limit_s)}s)"
                                ),
                                error_class="timeout",
                                actor="dispatcher",
                                event_type="run_reconciled_timeout",
                            )
                            reconciled += 1
                        else:
                            tkey = f"{card_id}:timeout"
                            scheduled_keys.add(tkey)
                            self._schedule_deadline(
                                tkey,
                                started_ref + timedelta(seconds=limit_s),
                                now=now,
                            )
            elif state == "aborted":
                await self._board.park_card(
                    card_id,
                    BoardParkRequest(reason="someday", note=reason),
                    actor="dispatcher",
                    stop_active_run=False,
                )
                reconciled += 1
            elif state == "failed":
                await self._board.fail_active_stage(
                    card,
                    stage=stage,
                    dagu_run_id=run_id,
                    error=reason,
                    error_class="unknown",
                    actor="dispatcher",
                    event_type="run_reconciled_failed",
                )
                reconciled += 1
        self._prune_deadlines(scheduled_keys)
        return reconciled

    async def _fetch_queue_totals(self) -> dict[str, int] | None:
        list_queues = getattr(self._workflows, "list_queues", None)
        if callable(list_queues):
            try:
                raw = await list_queues()
                if isinstance(raw, dict):
                    return {
                        str(k): int(
                            v.get("total", int(v.get("running", 0)) + int(v.get("queued", 0)))
                        )
                        for k, v in raw.items()
                        if isinstance(v, dict)
                    }
            except Exception as exc:
                log.debug("Dagu list_queues failed (fail closed): %s", exc)
                return None

        queue_counts = getattr(self._workflows, "queue_counts", None)
        if callable(queue_counts):
            totals: dict[str, int] = {}
            for qname in ("ship-serial", "exec-local", "plan-cloud", "build-cloud", "verify-cloud"):
                try:
                    info = await queue_counts(qname)
                    if isinstance(info, dict):
                        totals[qname] = int(
                            info.get(
                                "total", int(info.get("running", 0)) + int(info.get("queued", 0))
                            )
                        )
                except Exception as exc:
                    log.debug("Dagu queue_counts(%s) failed (fail closed): %s", qname, exc)
                    return None
            return totals
        return None

    async def _claim_and_enqueue(
        self,
        *,
        stage: BoardStage,
        from_status: str,
        to_status: str,
        expected_lane: BoardLane,
        dag_name: str,
        require_plan_approved: bool = False,
    ) -> dict[str, Any] | None:
        enqueue_dag = getattr(self._workflows, "enqueue_dag", None)
        if not callable(enqueue_dag):
            return None

        pre_run_id = f"wb-{generate_uuidv7()}"
        claimed = await self._db.claim_next_dispatchable_card(
            stage=stage,
            from_status=from_status,
            to_status=to_status,
            stage_lane=expected_lane,
            dagu_dag=dag_name,
            dagu_run_id=pre_run_id,
            require_plan_approved=require_plan_approved,
        )
        if claimed is None:
            return None

        card_id = str(claimed["id"])
        try:
            privacy_scope, stage_route = _resolve_card_stage_route(claimed, stage)
        except ValueError as exc:
            err = f"Hard stage_routes refusal on {card_id} ({stage}): {exc}"
            log.error(err)
            await self._rollback_claim(card_id, from_status=from_status, error=err)
            return None

        # Hard privacy & stage-lane isolation assertion before touching Dagu
        if stage_route.lane != expected_lane or (
            privacy_scope == "private_required" and expected_lane != "LOCAL"
        ):
            err = (
                f"Hard lane refusal: DAG {dag_name} requires stage_lane={expected_lane}, "
                f"but claimed card {card_id} has privacy_scope={privacy_scope} "
                f"and stage_route={stage_route.lane}/{stage_route.runner}"
            )
            log.error(err)
            await self._rollback_claim(card_id, from_status=from_status, error=err)
            return None

        if stage == "ship" and not str(claimed.get("approval_id") or "").strip():
            err = f"Hard approval refusal: card {card_id} missing approval_id for ship-serial"
            log.error(err)
            await self._rollback_claim(card_id, from_status=from_status, error=err)
            return None

        queue_name = STAGE_QUEUE_BY_DAG[dag_name]
        params = _build_stage_params(
            claimed,
            stage,
            privacy_scope=privacy_scope,
            stage_route=stage_route,
        )
        labels = [
            f"card_id={card_id}",
            f"privacy_scope={privacy_scope}",
            f"stage_lane={stage_route.lane}",
            f"stage={stage}",
        ]

        try:
            enqueued = await enqueue_dag(
                dag_name,
                queue=queue_name,
                params=params,
                labels=labels,
                dag_run_id=pre_run_id,
            )
        except Exception as exc:
            log.warning(
                "Failed to enqueue %s for %s; rolling back claim: %s", dag_name, card_id, exc
            )
            await self._rollback_claim(
                card_id,
                from_status=from_status,
                error=f"Dagu enqueue failed ({dag_name}): {exc}",
            )
            return None

        actual_run_id = (
            str(enqueued.get("dagRunId") or pre_run_id)
            if isinstance(enqueued, dict)
            else pre_run_id
        )
        if actual_run_id != pre_run_id:
            await self._db.update_board_card(card_id, {"active_dagu_run_id": actual_run_id})

        await self._db.insert_board_event(
            card_id=card_id,
            actor="dispatcher",
            event_type="stage_dispatched",
            stage=stage,
            payload={
                "stage": stage,
                "dag": dag_name,
                "queue": queue_name,
                "privacy_scope": privacy_scope,
                "stage_lane": stage_route.lane,
                "stage_runner": stage_route.runner,
                "dagu_run_id": actual_run_id,
            },
        )
        if self._event_bus is not None:
            self._event_bus.publish(
                "board",
                {
                    "action": "dispatched",
                    "card_id": card_id,
                    "stage": stage,
                    "dag": dag_name,
                    "status": to_status,
                    "privacy_scope": privacy_scope,
                    "stage_lane": stage_route.lane,
                },
            )
        now_utc = datetime.now(timezone.utc)
        self._schedule_deadline(
            f"{card_id}:timeout",
            now_utc + timedelta(seconds=self._stage_wall_limit_seconds(stage)),
            now=now_utc,
        )
        return {
            "card_id": card_id,
            "stage": stage,
            "dag": dag_name,
            "queue": queue_name,
            "privacy_scope": privacy_scope,
            "stage_lane": stage_route.lane,
            "stage_runner": stage_route.runner,
            "dagu_run_id": actual_run_id,
        }

    async def _rollback_claim(self, card_id: str, *, from_status: str, error: str) -> None:
        await self._db.update_board_card(
            card_id,
            {
                "status": from_status,
                "active_dagu_run_id": None,
                "active_dagu_dag": None,
                "stage_started_at": None,
                "last_error": error[:4000],
            },
        )
        await self._db.insert_board_event(
            card_id=card_id,
            actor="dispatcher",
            event_type="dispatch_rollback",
            payload={"restored_status": from_status, "error": error[:1000]},
        )

    async def _dispatch_pending(self) -> list[dict[str, Any]]:
        queue_totals = await self._fetch_queue_totals()
        if queue_totals is None:
            # Fail closed when Dagu queues API is unreachable
            return []

        bcfg = self._cfg.board
        counts_rows = await self._db.count_board_cards_by_status_stage_lane()
        active_cards = await self._db.list_active_board_cards()

        def _status_stage_lane_count(status: str, stage_lane: BoardLane) -> int:
            total = 0
            for row in counts_rows:
                if row.get("status") == status and row.get("stage_lane") == stage_lane:
                    total += int(row.get("cnt", 0))
            return total

        wip_local_planning = _status_stage_lane_count("planning", "LOCAL")
        wip_local_building = _status_stage_lane_count("building", "LOCAL")
        wip_cloud_planning = _status_stage_lane_count("planning", "CLOUD")
        wip_cloud_building = _status_stage_lane_count("building", "CLOUD")

        active_local_exec = sum(
            1
            for c in active_cards
            if c.get("active_dagu_run_id")
            and str(c.get("active_dagu_dag") or "") in _LOCAL_EXEC_DAGS
        )
        active_cloud_verifying = sum(
            1
            for c in active_cards
            if c.get("active_dagu_run_id")
            and c.get("status") == "verifying"
            and str(c.get("active_dagu_dag") or "") == "verify-cloud"
        )
        active_shipping = sum(
            1 for c in active_cards if c.get("active_dagu_run_id") and c.get("status") == "shipping"
        )

        dispatched: list[dict[str, Any]] = []

        # 1. ship-serial (serial deterministic merge/apply; ship stage is always LOCAL/lifeos-local)
        if queue_totals.get("ship-serial", 0) == 0 and active_shipping == 0:
            self._drain_retry_counts.pop("ship-serial", None)
            item = await self._claim_and_enqueue(
                stage="ship",
                from_status="approved_to_ship",
                to_status="shipping",
                expected_lane=cast(BoardLane, "LOCAL"),
                dag_name="ship-serial",
            )
            if item is not None:
                dispatched.append(item)
                queue_totals["ship-serial"] = queue_totals.get("ship-serial", 0) + 1
        elif queue_totals.get("ship-serial", 0) > 0 and active_shipping == 0:
            if _status_stage_lane_count("approved_to_ship", "LOCAL") > 0:
                self._schedule_bounded_drain_wake("ship-serial")

        # 2. LOCAL stage lane (single-GPU JIT via exec-local; strict priority verify > build > plan)
        if queue_totals.get("exec-local", 0) == 0 and active_local_exec == 0:
            self._drain_retry_counts.pop("exec-local", None)
            local_item: dict[str, Any] | None = None
            local_item = await self._claim_and_enqueue(
                stage="verify",
                from_status="verifying",
                to_status="verifying",
                expected_lane=cast(BoardLane, "LOCAL"),
                dag_name="verify-local",
            )
            if local_item is None and wip_local_building < bcfg.wip_local_building:
                local_item = await self._claim_and_enqueue(
                    stage="build",
                    from_status="planned",
                    to_status="building",
                    expected_lane=cast(BoardLane, "LOCAL"),
                    dag_name="build-local",
                    require_plan_approved=True,
                )
            if local_item is None and wip_local_planning < bcfg.wip_local_planning:
                local_item = await self._claim_and_enqueue(
                    stage="plan",
                    from_status="backlog",
                    to_status="planning",
                    expected_lane=cast(BoardLane, "LOCAL"),
                    dag_name="plan-local",
                )
            if local_item is not None:
                dispatched.append(local_item)
                queue_totals["exec-local"] = queue_totals.get("exec-local", 0) + 1
        elif queue_totals.get("exec-local", 0) > 0 and active_local_exec == 0:
            # A finishing stage's handler_on.exit callback calls /internal/board/wake while Dagu
            # still counts that run in exec-local. Re-check with a strict retry cap (2.5s -> 5s)
            # only for truly dispatchable local work (excluding unapproved planned cards).
            approved_planned_local = sum(
                1
                for c in active_cards
                if c.get("status") == "planned"
                and bool(c.get("plan_approved"))
                and not c.get("active_dagu_run_id")
                and _resolve_card_stage_route(c, "build")[1].lane == "LOCAL"
            )
            waiting_local = (
                _status_stage_lane_count("backlog", "LOCAL")
                + approved_planned_local
                + _status_stage_lane_count("verifying", "LOCAL")
            )
            if waiting_local > 0:
                self._schedule_bounded_drain_wake("exec-local")

        # 3. CLOUD stage lane (parallel queues with independent WIP caps: verify > build > plan)
        while (
            queue_totals.get("verify-cloud", 0) < bcfg.wip_cloud_verifying
            and active_cloud_verifying < bcfg.wip_cloud_verifying
        ):
            item = await self._claim_and_enqueue(
                stage="verify",
                from_status="verifying",
                to_status="verifying",
                expected_lane=cast(BoardLane, "CLOUD"),
                dag_name="verify-cloud",
            )
            if item is None:
                break
            dispatched.append(item)
            queue_totals["verify-cloud"] = queue_totals.get("verify-cloud", 0) + 1
            active_cloud_verifying += 1

        while (
            queue_totals.get("build-cloud", 0) < bcfg.wip_cloud_building
            and wip_cloud_building < bcfg.wip_cloud_building
        ):
            item = await self._claim_and_enqueue(
                stage="build",
                from_status="planned",
                to_status="building",
                expected_lane=cast(BoardLane, "CLOUD"),
                dag_name="build-cloud",
                require_plan_approved=True,
            )
            if item is None:
                break
            dispatched.append(item)
            queue_totals["build-cloud"] = queue_totals.get("build-cloud", 0) + 1
            wip_cloud_building += 1

        while (
            queue_totals.get("plan-cloud", 0) < bcfg.wip_cloud_planning
            and wip_cloud_planning < bcfg.wip_cloud_planning
        ):
            item = await self._claim_and_enqueue(
                stage="plan",
                from_status="backlog",
                to_status="planning",
                expected_lane=cast(BoardLane, "CLOUD"),
                dag_name="plan-cloud",
            )
            if item is None:
                break
            dispatched.append(item)
            queue_totals["plan-cloud"] = queue_totals.get("plan-cloud", 0) + 1
            wip_cloud_planning += 1

        return dispatched
