"""Principal Work Board SoT engine, internal stage guardrails, lane transitions & triage."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from mypai.gateway.board_schemas import (
    DEFAULT_RUNNER_BY_LANE,
    STAGE_EXPECTED_STATUS,
    BoardAuthorizeStageRequest,
    BoardCardCreateRequest,
    BoardCardPatchRequest,
    BoardLane,
    BoardLaneChangeRequest,
    BoardParkRequest,
    BoardPromoteRequest,
    BoardRequestChangesRequest,
    BoardResumeStatus,
    BoardStage,
    BoardStageCompleteRequest,
    resolve_card_work_root,
    serialize_board_card,
    serialize_board_event,
    serialize_evidence_pack,
    validate_lane_runner,
)
from mypai.gateway.config import GatewayConfig
from mypai.gateway.db import GatewayDatabase
from mypai.gateway.ids import (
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
from mypai.gateway.ui_surface import BadgeTone, build_evidence_pack_surface, parse_ui_surface

if TYPE_CHECKING:
    from mypai.gateway.channels.base import ChannelAdapter
    from mypai.gateway.events import UiEventBus
    from mypai.gateway.informs import InformService

log = logging.getLogger(__name__)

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
    "approved_to_ship": "review",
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
    """Raised on cross-lane authorization violations or unauthorized LOCAL -> CLOUD downgrades."""

    status_code: int = 403


def _resume_status_for(
    current_status: str, existing_resume: str | None = None
) -> BoardResumeStatus:
    if current_status == "parked" and existing_resume in ("ideas", "backlog", "planned", "review"):
        return existing_resume
    return _RESUME_STATUS_MAP.get(current_status, "backlog")


def _goal_badge_tone(goal_status: str) -> BadgeTone:
    if goal_status == "pass":
        return "ok"
    if goal_status == "partial":
        return "warn"
    return "bad"


def _test_badge_tone(test_status: str) -> BadgeTone:
    if test_status == "pass":
        return "ok"
    if test_status == "none":
        return "default"
    return "bad"


def _build_evidence_surface_dict(
    *,
    card: dict[str, Any],
    pack_id: str,
    attempt_no: int,
    plan_id: str,
    build_commit_sha: str | None,
    goal_status: str,
    test_status: str,
    summary_json: dict[str, Any],
) -> dict[str, Any]:
    card_id = str(card["id"])
    card_short = short_handle(card_id)
    pack_short = short_handle(pack_id)
    lane = str(card.get("lane") or "LOCAL")

    goal_block = summary_json.get("goal")
    goal_dict = goal_block if isinstance(goal_block, dict) else summary_json
    summary_text = str(goal_dict.get("summary") or summary_json.get("summary") or "").strip()
    if not summary_text:
        summary_text = (
            f"Verification attempt #{attempt_no}: goal={goal_status}, tests={test_status}."
        )

    evidence_items: list[str] = []
    raw_criteria = goal_dict.get("criteria")
    if isinstance(raw_criteria, list):
        for item in raw_criteria[:6]:
            if not isinstance(item, dict):
                continue
            verdict = str(item.get("verdict") or "UNVERIFIED").upper()
            criterion = str(item.get("criterion") or "").strip()
            ev = str(item.get("evidence") or "").strip()
            if criterion:
                suffix = f" — {ev[:100]}" if ev else ""
                evidence_items.append(f"[{verdict}] {criterion[:120]}{suffix}")

    meta_rows: list[tuple[str, str]] = [
        ("Card", card_short),
        ("Pack", pack_short),
        ("Lane", lane),
        ("Plan", short_handle(plan_id) if plan_id else "none"),
        ("Commit", build_commit_sha[:12] if build_commit_sha else "none"),
        ("Attempt", f"#{attempt_no}"),
    ]

    surface = build_evidence_pack_surface(
        surface_id=f"board-evidence-{pack_short}",
        title=f"{card_short} · {str(card.get('title') or 'Work Card')[:80]}",
        summary=summary_text[:600],
        subtitle=f"{lane} · Attempt #{attempt_no}",
        status=f"GOAL: {goal_status.upper()}",
        status_tone=_goal_badge_tone(goal_status),
        badges=[
            (f"TESTS: {test_status.upper()}", _test_badge_tone(test_status)),
            (lane, "ok" if lane == "LOCAL" else "accent"),
        ],
        metadata=meta_rows,
        evidence_items=evidence_items or None,
    )
    return surface.model_dump(mode="json")


def _build_plan_approval_surface_dict(card: dict[str, Any]) -> dict[str, Any]:
    card_id = str(card["id"])
    card_short = short_handle(card_id)
    plan_id = str(card.get("plan_id") or "")
    lane = str(card.get("lane") or "LOCAL")
    meta = dict(card.get("metadata") or {})
    plan_summary = str(meta.get("plan_summary") or card.get("description") or "").strip()

    surface = build_evidence_pack_surface(
        surface_id=f"board-plan-{card_short}",
        title=f"{card_short} · {str(card.get('title') or 'Work Card')[:80]}",
        summary=plan_summary[:500] or "Plan ready for Principal approval.",
        subtitle=f"Needs Plan OK · {lane}",
        status="NEEDS PLAN OK",
        status_tone="warn",
        badges=[
            (f"RISK: {str(card.get('risk_level') or 'high').upper()}", "bad"),
            (lane, "ok" if lane == "LOCAL" else "accent"),
        ],
        metadata=[
            ("Card", card_short),
            ("Plan", short_handle(plan_id) if plan_id else "none"),
            ("Runner", str(card.get("runner") or "")),
            ("Priority", str(card.get("priority", 100))),
        ],
    )
    return surface.model_dump(mode="json")


class BoardService:
    """Principal Work Board state engine, internal stage guardrails & triage actions."""

    def __init__(
        self,
        config: GatewayConfig,
        db: GatewayDatabase,
        *,
        informs: InformService | None = None,
        channel: ChannelAdapter | None = None,
        workflows: Any = None,
        event_bus: UiEventBus | None = None,
        on_wake_dispatcher: Callable[[], Any] | None = None,
    ) -> None:
        self._cfg = config
        self._db = db
        self._informs = informs
        self._channel = channel
        self._workflows = workflows
        self._event_bus = event_bus
        self._on_wake_dispatcher = on_wake_dispatcher
        self._bg_tasks: set[asyncio.Task[Any]] = set()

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

    def resolve_work_root(self, lane: BoardLane, card_id: str) -> Path:
        """Resolve the kernel-isolated artifact & worktree directory for a card."""
        return resolve_card_work_root(
            lane,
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
    ) -> None:
        try:
            await self._db.insert_board_event(
                card_id=card_id,
                actor=actor,
                event_type=event_type,
                payload=payload or {},
            )
        except Exception:
            log.debug("Could not insert board event %s for %s", event_type, card_id, exc_info=True)

    def _copy_card_spec_for_lane_change(
        self,
        card: dict[str, Any],
        *,
        from_lane: BoardLane,
        to_lane: BoardLane,
        new_runner: str,
    ) -> None:
        """Copy ONLY approved card spec/plan JSON cleanly to destination lane root (never symlinks)."""
        card_id = str(card["id"])
        src_root = self.resolve_work_root(from_lane, card_id)
        dst_root = self.resolve_work_root(to_lane, card_id)

        try:
            dst_root.mkdir(parents=True, exist_ok=True)
            approved_spec = {
                "id": card_id,
                "title": card["title"],
                "description": card["description"],
                "lane": to_lane,
                "runner": new_runner,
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
            if isinstance(plan_id, str) and plan_id.strip():
                src_plan = src_root / "plans" / f"{plan_id.strip()}.json"
                if src_plan.is_file() and not src_plan.is_symlink():
                    dst_plans = dst_root / "plans"
                    dst_plans.mkdir(parents=True, exist_ok=True)
                    dst_plan = dst_plans / f"{plan_id.strip()}.json"
                    dst_plan.write_bytes(src_plan.read_bytes())
        except OSError as exc:
            log.warning(
                "Could not sync card spec for %s (%s -> %s): %s",
                card_id,
                from_lane,
                to_lane,
                exc,
            )

    async def _send_board_gate_inform(
        self,
        card: dict[str, Any],
        *,
        gate: str,
        ui_surface: dict[str, Any] | None = None,
        extra_fields: list[tuple[str, str]] | None = None,
    ) -> dict[str, Any] | None:
        if self._informs is None:
            return None

        card_id = str(card["id"])
        card_short = short_handle(card_id)
        lane = str(card.get("lane") or "LOCAL")
        title_text = str(card.get("title") or "").strip()

        if gate == "plan_approval":
            inform_title = f"Needs Plan OK · {card_short}"
            body = (
                f"**{title_text}**\n"
                f"High-risk plan `{short_handle(str(card.get('plan_id') or ''))}` is ready.\n"
                f"React 👍 to approve build, 👎 to park, or run `/board ok {card_short}`."
            )
            surface = ui_surface or _build_plan_approval_surface_dict(card)
            fields = [
                ("Card", card_short),
                ("Lane", lane),
                ("Risk", str(card.get("risk_level") or "high")),
                *(extra_fields or []),
            ]
            render_preview = True
            idem_key = f"board:plan_approval:{card_id}:{card.get('plan_id') or 'plan'}"
        elif gate == "review_ship":
            inform_title = f"Review Ready · {card_short}"
            body = (
                f"**{title_text}**\n"
                f"Verification completed. React 👍 to ship, 👎 to park, "
                f"or reply `/board changes {card_short} <feedback>`."
            )
            surface = ui_surface
            fields = [
                ("Card", card_short),
                ("Lane", lane),
                ("Evidence", short_handle(str(card.get("latest_evidence_id") or ""))),
                *(extra_fields or []),
            ]
            render_preview = True
            idem_key = f"board:review_ship:{card_id}:{card.get('latest_evidence_id') or 'rev'}"
        elif gate == "idea_promote":
            inform_title = f"High-Priority Idea · {card_short}"
            body = (
                f"**{title_text}**\n"
                f"{str(card.get('description') or '')[:320]}\n"
                f"React 👍 to promote to Backlog (`LOCAL`) or 👎 to dismiss."
            )
            surface = None
            fields = [
                ("Card", card_short),
                ("Lane", lane),
                ("Priority", str(card.get("priority", 100))),
                *(extra_fields or []),
            ]
            render_preview = False
            idem_key = f"board:idea_promote:{card_id}"
        else:
            return None

        try:
            return await self._informs.create_inform(
                title=inform_title,
                body=body,
                fields=fields,
                tier="info",
                interaction_mode="confirm",
                ui_surface=surface,
                render_preview_card=render_preview,
                source="board",
                idempotency_key=idem_key,
                metadata={
                    "board_card_id": card_id,
                    "board_gate": gate,
                    "board_lane": lane,
                },
            )
        except Exception:
            log.warning(
                "Failed to send interactive board inform (%s) for %s",
                gate,
                card_id,
                exc_info=True,
            )
            return None

    async def list_cards(
        self,
        *,
        status: str | None = None,
        lane: str | None = None,
        since: datetime | str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        rows = await self._db.list_board_cards(
            status=status,
            lane=lane,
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

        default_runner = (
            self._cfg.board.default_cloud_runner if req.lane == "CLOUD" else "lifeos-local"
        )
        try:
            runner = validate_lane_runner(req.lane, req.runner or default_runner)
        except ValueError as exc:
            raise BoardError(str(exc), status_code=422) from exc

        card_id = new_work_card_id()
        row = await self._db.create_board_card(
            card_id=card_id,
            title=req.title,
            description=req.description,
            source=req.source,
            lane=req.lane,
            runner=runner,
            status=req.status,
            priority=req.priority,
            risk_level=req.risk_level,
            repo_path=req.repo_path,
            idempotency_key=req.idempotency_key,
            metadata=dict(req.metadata),
        )
        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_created",
            payload={
                "source": req.source,
                "lane": req.lane,
                "runner": runner,
                "status": req.status,
                "priority": req.priority,
                "risk_level": req.risk_level,
            },
        )
        self._publish(
            {
                "action": "created",
                "card_id": card_id,
                "status": row["status"],
                "lane": row["lane"],
            }
        )

        # LifeOS LOCAL ideas stay batched in morning digest UNLESS priority >= high_priority_threshold
        if (
            req.source == "lifeos"
            and req.lane == "LOCAL"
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

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_patched",
            payload={"fields": sorted(updates.keys())},
        )
        self._publish(
            {
                "action": "patched",
                "card_id": card_id,
                "status": updated["status"],
                "lane": updated["lane"],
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

        old_lane = cast(BoardLane, row["lane"])
        target_lane = req.lane or old_lane

        if old_lane == "LOCAL" and target_lane == "CLOUD":
            if actor != "principal" or not req.confirm_downgrade:
                raise BoardForbiddenError(
                    f"Downgrading {card_short} from LOCAL to CLOUD requires Principal confirmation "
                    "(actor='principal' and confirm_downgrade=true)"
                )

        if target_lane != old_lane:
            default_runner = (
                self._cfg.board.default_cloud_runner if target_lane == "CLOUD" else "lifeos-local"
            )
            desired_runner = req.runner or default_runner
        else:
            desired_runner = req.runner or str(row["runner"])

        try:
            target_runner = validate_lane_runner(target_lane, desired_runner)
        except ValueError as exc:
            raise BoardError(str(exc), status_code=422) from exc

        updates: dict[str, Any] = {
            "status": "backlog",
            "lane": target_lane,
            "runner": target_runner,
            "last_error": None,
        }
        if req.priority is not None:
            updates["priority"] = int(req.priority)

        if target_lane != old_lane:
            self._copy_card_spec_for_lane_change(
                row,
                from_lane=old_lane,
                to_lane=target_lane,
                new_runner=target_runner,
            )

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="card_promoted",
            payload={
                "from_lane": old_lane,
                "to_lane": target_lane,
                "runner": target_runner,
                "priority": updated["priority"],
            },
        )
        self._publish(
            {
                "action": "promoted",
                "card_id": card_id,
                "status": "backlog",
                "lane": target_lane,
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
            {"plan_approved": True, "last_error": None},
        )
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="plan_approved",
            payload={"plan_id": updated.get("plan_id")},
        )
        self._publish(
            {
                "action": "plan_approved",
                "card_id": card_id,
                "status": updated["status"],
                "lane": updated["lane"],
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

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

        await self._record_event(
            card_id,
            actor=actor,
            event_type="approved_to_ship",
            payload={
                "approval_id": approval_id,
                "build_commit_sha": updated.get("build_commit_sha"),
            },
        )
        self._publish(
            {
                "action": "approved_to_ship",
                "card_id": card_id,
                "status": "approved_to_ship",
                "lane": updated["lane"],
                "approval_id": approval_id,
            }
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
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row["status"] != "review":
            raise BoardConflictError(
                f"Card {card_short} must be in 'review' to request changes (currently {row['status']!r})"
            )

        meta = dict(row.get("metadata") or {})
        history = list(meta.get("feedback_history") or [])
        history.append({"actor": actor, "feedback": req.feedback})
        meta["latest_feedback"] = req.feedback
        meta["feedback_history"] = history[-20:]

        updated = await self._db.update_board_card(
            card_id,
            {
                "status": "planned",
                "plan_approved": True,
                "approval_id": None,
                "last_error": None,
                "metadata": meta,
            },
        )
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="changes_requested",
            payload={"feedback": req.feedback},
        )
        self._publish(
            {
                "action": "changes_requested",
                "card_id": card_id,
                "status": "planned",
                "lane": updated["lane"],
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def replan_card(
        self,
        handle_or_id: str,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row["status"] not in ("review", "planned"):
            raise BoardConflictError(
                f"Card {card_short} must be in 'review' or 'planned' to replan "
                f"(currently {row['status']!r})"
            )

        updated = await self._db.update_board_card(
            card_id,
            {
                "status": "backlog",
                "plan_approved": False,
                "approval_id": None,
                "last_error": None,
            },
        )
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="replan_requested",
            payload={"from_status": row["status"]},
        )
        self._publish(
            {
                "action": "replan",
                "card_id": card_id,
                "status": "backlog",
                "lane": updated["lane"],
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
        self._publish(
            {
                "action": "parked",
                "card_id": card_id,
                "status": "parked",
                "park_reason": req.reason,
                "lane": updated["lane"],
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
                "attempt_count": 0,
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
        self._publish(
            {
                "action": "resumed",
                "card_id": card_id,
                "status": target_status,
                "lane": updated["lane"],
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

    async def change_lane(
        self,
        handle_or_id: str,
        req: BoardLaneChangeRequest,
        *,
        actor: str = "principal",
    ) -> dict[str, Any]:
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        if row.get("active_dagu_run_id"):
            raise BoardConflictError(
                f"Cannot change lane on {card_short} while stage run "
                f"{row['active_dagu_run_id']} is active"
            )

        old_lane = cast(BoardLane, row["lane"])
        new_lane = req.lane
        default_runner = (
            self._cfg.board.default_cloud_runner if new_lane == "CLOUD" else "lifeos-local"
        )
        try:
            new_runner = validate_lane_runner(new_lane, req.runner or default_runner)
        except ValueError as exc:
            raise BoardError(str(exc), status_code=422) from exc

        if old_lane == "LOCAL" and new_lane == "CLOUD":
            if actor != "principal" or not req.confirm_downgrade:
                raise BoardForbiddenError(
                    f"Downgrading {card_short} from LOCAL to CLOUD requires Principal confirmation "
                    "(actor='principal' and confirm_downgrade=true)"
                )

        updates: dict[str, Any] = {
            "lane": new_lane,
            "runner": new_runner,
        }
        if new_lane != old_lane:
            self._copy_card_spec_for_lane_change(
                row,
                from_lane=old_lane,
                to_lane=new_lane,
                new_runner=new_runner,
            )
            # Clear worktree path tied to the previous sandbox mount namespace
            updates["worktree_path"] = None

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type="lane_changed",
            payload={
                "from_lane": old_lane,
                "to_lane": new_lane,
                "runner": new_runner,
                "confirm_downgrade": bool(req.confirm_downgrade),
            },
        )
        self._publish(
            {
                "action": "lane_changed",
                "card_id": card_id,
                "status": updated["status"],
                "lane": new_lane,
            }
        )
        self._wake_dispatcher()
        return serialize_board_card(updated)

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
            lane = str(card["lane"])
            counts[st] = counts.get(st, 0) + 1
            if card.get("needs_plan_approval"):
                counts["needs_plan_approval"] += 1
            if st == "parked" and card.get("park_reason") == "blocked":
                blocked_count += 1

            if lane == "LOCAL":
                if st == "planning":
                    local_planning += 1
                elif st == "building":
                    local_building += 1
                elif st == "verifying":
                    local_verifying += 1
            elif lane == "CLOUD":
                if st == "planning":
                    cloud_planning += 1
                elif st == "building":
                    cloud_building += 1
                elif st == "verifying":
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
        card_lane = cast(BoardLane, row["lane"])

        if card_lane != req.lane:
            await self._record_event(
                card_id,
                actor=f"dagu:{req.stage}",
                event_type="stage_auth_denied",
                payload={
                    "reason": "cross_lane",
                    "card_lane": card_lane,
                    "requested_lane": req.lane,
                    "dagu_run_id": req.dagu_run_id,
                },
            )
            raise BoardForbiddenError(
                f"Cross-lane authorization denied for {card_short}: "
                f"card lane is {card_lane}, requested lane is {req.lane}"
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
                    payload={"reason": "verify_token_mismatch", "dagu_run_id": req.dagu_run_id},
                )
                raise BoardConflictError(
                    f"Verify stage token mismatch for {card_short}: expected build_commit_sha or plan_id"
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

        work_root = self.resolve_work_root(card_lane, card_id)
        await self._record_event(
            card_id,
            actor=f"dagu:{req.stage}",
            event_type="stage_authorized",
            payload={
                "stage": req.stage,
                "lane": card_lane,
                "dagu_run_id": req.dagu_run_id,
                "work_root": str(work_root),
            },
        )
        return {
            "ok": True,
            "card": serialize_board_card(row),
            "work_root": str(work_root),
        }

    async def fail_active_stage(
        self,
        card: dict[str, Any],
        *,
        stage: BoardStage,
        dagu_run_id: str,
        error: str | None,
        actor: str,
        event_type: str = "stage_failed",
    ) -> dict[str, Any]:
        """Record a stage failure or reconciled crash, parking as blocked at max_attempts."""
        card_id = str(card["id"])
        attempts = int(card.get("attempt_count") or 0) + 1
        err_msg = (error or f"Stage {stage} failed").strip()[:4000]
        parked_blocked = attempts >= self._cfg.board.max_attempts

        if parked_blocked:
            resume_st = _resume_status_for(str(card["status"]), card.get("resume_status"))
            updates: dict[str, Any] = {
                "status": "parked",
                "park_reason": "blocked",
                "resume_status": resume_st,
                "active_dagu_run_id": None,
                "active_dagu_dag": None,
                "attempt_count": attempts,
                "last_error": err_msg,
            }
        else:
            retry_st = _RETRY_STATUS_BY_STAGE[stage]
            updates = {
                "status": retry_st,
                "active_dagu_run_id": None,
                "active_dagu_dag": None,
                "attempt_count": attempts,
                "last_error": err_msg,
            }

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=actor,
            event_type=event_type,
            payload={
                "stage": stage,
                "dagu_run_id": dagu_run_id,
                "attempt_count": attempts,
                "parked_blocked": parked_blocked,
                "to_status": updated["status"],
                "error": err_msg,
            },
        )
        self._publish(
            {
                "action": event_type,
                "card_id": card_id,
                "status": updated["status"],
                "lane": updated["lane"],
                "parked_blocked": parked_blocked,
            }
        )
        self._wake_dispatcher()
        return updated

    async def complete_stage(
        self,
        handle_or_id: str,
        req: BoardStageCompleteRequest,
    ) -> dict[str, Any]:
        """Atomically advance or fail a card upon stage DAG completion."""
        row = await self._resolve_card_row(handle_or_id)
        card_id = str(row["id"])
        card_short = short_handle(card_id)
        card_lane = cast(BoardLane, row["lane"])

        if card_lane != req.lane:
            raise BoardForbiddenError(
                f"Cross-lane stage-complete denied for {card_short}: "
                f"card lane={card_lane}, requested lane={req.lane}"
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
            "last_error": None,
        }
        created_pack: dict[str, Any] | None = None
        review_surface: dict[str, Any] | None = None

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
            # Automated intake may only escalate CLOUD -> LOCAL, never downgrade LOCAL -> CLOUD
            if card_lane == "CLOUD" and artifacts.get("lane") == "LOCAL":
                updates["lane"] = "LOCAL"
                updates["runner"] = "lifeos-local"
            if artifacts.get("summary"):
                meta["intake_summary"] = str(artifacts["summary"])
            updates["metadata"] = meta

        elif req.stage == "plan":
            plan_id = str(artifacts.get("plan_id") or "").strip() or new_plan_id()
            raw_risk = str(artifacts.get("risk_level") or row.get("risk_level") or "low").strip()
            risk_level = (
                raw_risk if raw_risk in ("low", "high") else str(row.get("risk_level") or "low")
            )
            auto_approve = risk_level == "low"
            updates["status"] = "planned"
            updates["plan_id"] = plan_id
            updates["risk_level"] = risk_level
            updates["plan_approved"] = auto_approve
            if artifacts.get("plan_path"):
                meta["plan_path"] = str(artifacts["plan_path"])
            plan_summary = artifacts.get("summary") or artifacts.get("goal")
            if plan_summary:
                meta["plan_summary"] = str(plan_summary)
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

            work_root = self.resolve_work_root(card_lane, card_id)
            artifact_dir = str(
                artifacts.get("artifact_dir") or (work_root / "evidence" / str(attempt_no))
            )
            raw_summary = artifacts.get("summary_json")
            summary_json = dict(raw_summary) if isinstance(raw_summary, dict) else {}

            raw_surface = artifacts.get("ui_surface")
            if isinstance(raw_surface, dict) and raw_surface:
                try:
                    review_surface = parse_ui_surface(raw_surface).model_dump(mode="json")
                except Exception:
                    review_surface = None
            if review_surface is None:
                review_surface = _build_evidence_surface_dict(
                    card=row,
                    pack_id=pack_id,
                    attempt_no=attempt_no,
                    plan_id=plan_id,
                    build_commit_sha=build_commit_sha,
                    goal_status=goal_status,
                    test_status=test_status,
                    summary_json=summary_json,
                )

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
            )
            updates["status"] = "review"
            updates["latest_evidence_id"] = pack_id
            updates["attempt_count"] = max(int(row.get("attempt_count") or 0), attempt_no)
            if build_commit_sha:
                updates["build_commit_sha"] = build_commit_sha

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

        updated = await self._db.update_board_card(card_id, updates)
        if updated is None:
            raise BoardNotFoundError(f"Work Board card not found: {card_id}")

        await self._record_event(
            card_id,
            actor=f"dagu:{req.stage}",
            event_type="stage_completed",
            payload={
                "stage": req.stage,
                "lane": updated["lane"],
                "dagu_run_id": req.dagu_run_id,
                "to_status": updated["status"],
                **({"evidence_pack_id": created_pack["id"]} if created_pack else {}),
            },
        )
        self._publish(
            {
                "action": "stage_completed",
                "stage": req.stage,
                "card_id": card_id,
                "status": updated["status"],
                "lane": updated["lane"],
            }
        )

        # Fire interactive Signal/Desktop informs on Principal decision gates
        if req.stage == "plan" and updated["status"] == "planned" and not updated["plan_approved"]:
            await self._send_board_gate_inform(updated, gate="plan_approval")
        elif req.stage == "verify" and updated["status"] == "review" and created_pack is not None:
            await self._send_board_gate_inform(
                updated,
                gate="review_ship",
                ui_surface=review_surface,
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
                    f"→ `backlog` (`{card['lane']}`)."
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
]
