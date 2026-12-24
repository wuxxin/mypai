"""Clean-split Postgres Work-Board persistence mixin and protocol (Phase 12 hybrid schema).

Uses ``privacy_scope``, ``stage_routes`` JSONB, ``revision_count``, ``revisions_json``,
and ``board_evidence_packs.validity_json`` with zero legacy static card-level ``lane``
or ``runner`` columns.
"""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable

_BOARD_CARD_COLS = (
    "id, idempotency_key, title, description, source, privacy_scope, stage_routes, status, "
    "park_reason, resume_status, priority, risk_level, repo_path, plan_id, "
    "plan_approved, worktree_path, branch_name, base_commit_sha, build_commit_sha, "
    "latest_evidence_id, approval_id, active_dagu_run_id, active_dagu_dag, "
    "attempt_count, infra_retry_count, backoff_until, stage_started_at, "
    "dagu_pipeline_run_id, dagu_hitl_step, dagu_hitl_attempt_id, merged_from_ids, "
    "revision_count, revisions_json, last_error, error_class, error_detail, metadata, "
    "created_at, updated_at"
)

_BOARD_CARD_UPDATABLE_COLS: frozenset[str] = frozenset(
    {
        "title",
        "description",
        "privacy_scope",
        "stage_routes",
        "status",
        "park_reason",
        "resume_status",
        "priority",
        "risk_level",
        "repo_path",
        "plan_id",
        "plan_approved",
        "worktree_path",
        "branch_name",
        "base_commit_sha",
        "build_commit_sha",
        "latest_evidence_id",
        "approval_id",
        "active_dagu_run_id",
        "active_dagu_dag",
        "attempt_count",
        "infra_retry_count",
        "backoff_until",
        "stage_started_at",
        "dagu_pipeline_run_id",
        "dagu_hitl_step",
        "dagu_hitl_attempt_id",
        "merged_from_ids",
        "revision_count",
        "revisions_json",
        "last_error",
        "error_class",
        "error_detail",
        "metadata",
    }
)

_BOARD_CARD_JSONB_COLS: frozenset[str] = frozenset(
    {
        "stage_routes",
        "revisions_json",
        "merged_from_ids",
        "metadata",
    }
)

_BOARD_EVIDENCE_COLS = (
    "id, card_id, attempt_no, dagu_run_id, plan_id, build_commit_sha, "
    "goal_status, test_status, artifact_dir, summary_json, ui_surface, "
    "validity_json, principal_outcome, principal_decided_at, created_at"
)


@runtime_checkable
class BoardDbProtocol(Protocol):
    """Typed Postgres interface required by BoardService and BoardDispatcher."""

    async def create_board_card(
        self,
        *,
        card_id: str,
        title: str,
        description: str,
        source: str,
        privacy_scope: str,
        stage_routes: dict[str, Any],
        status: str = "ideas",
        priority: int = 100,
        risk_level: str = "low",
        repo_path: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    async def get_board_card(self, card_id: str) -> dict[str, Any] | None: ...

    async def get_board_card_by_idempotency_key(
        self, idempotency_key: str
    ) -> dict[str, Any] | None: ...

    async def list_board_card_ids(self) -> list[str]: ...

    async def list_board_cards(
        self,
        *,
        status: str | None = None,
        privacy_scope: str | None = None,
        since: Any | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]: ...

    async def update_board_card(
        self,
        card_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any] | None: ...

    async def delete_board_card(self, card_id: str) -> bool: ...

    async def reorder_board_cards(self, ordered_ids: list[str]) -> list[dict[str, Any]]: ...

    async def claim_next_dispatchable_card(
        self,
        *,
        stage: str,
        from_status: str,
        to_status: str,
        stage_lane: str | None,
        dagu_dag: str,
        dagu_run_id: str,
        require_plan_approved: bool = False,
    ) -> dict[str, Any] | None: ...

    async def list_active_board_cards(self) -> list[dict[str, Any]]: ...

    async def count_board_cards_by_status_stage_lane(self) -> list[dict[str, Any]]: ...

    async def create_board_evidence_pack(
        self,
        *,
        pack_id: str,
        card_id: str,
        attempt_no: int,
        dagu_run_id: str,
        plan_id: str,
        build_commit_sha: str | None,
        goal_status: str,
        test_status: str,
        artifact_dir: str,
        summary_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
        validity_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    async def update_board_evidence_pack_validity(
        self,
        pack_id: str,
        *,
        validity_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None: ...

    async def get_board_evidence_pack(self, pack_id: str) -> dict[str, Any] | None: ...

    async def list_board_evidence_packs(self, card_id: str) -> list[dict[str, Any]]: ...

    async def insert_board_event(
        self,
        *,
        card_id: str,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        stage: str | None = None,
        error_class: str | None = None,
    ) -> dict[str, Any]: ...

    async def list_board_events(
        self, card_id: str, *, limit: int = 100
    ) -> list[dict[str, Any]]: ...


class BoardDatabaseMixin:
    """Asyncpg Work-Board queries mixed into GatewayDatabase."""

    @property
    def pool(self) -> Any:
        raise NotImplementedError

    async def create_board_card(
        self,
        *,
        card_id: str,
        title: str,
        description: str,
        source: str,
        privacy_scope: str,
        stage_routes: dict[str, Any],
        status: str = "ideas",
        priority: int = 100,
        risk_level: str = "low",
        repo_path: str | None = None,
        idempotency_key: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Insert a hybrid Work-Board card (returning existing card if idempotency_key matches)."""
        if idempotency_key:
            existing = await self.get_board_card_by_idempotency_key(idempotency_key)
            if existing is not None:
                return existing
        row = await self.pool.fetchrow(
            f"""
            INSERT INTO board_cards (
                id, idempotency_key, title, description, source, privacy_scope, stage_routes,
                status, priority, risk_level, repo_path, metadata
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11, $12::jsonb)
            RETURNING {_BOARD_CARD_COLS}
            """,
            card_id,
            idempotency_key,
            title,
            description,
            source,
            privacy_scope,
            stage_routes,
            status,
            int(priority),
            risk_level,
            repo_path,
            metadata or {},
        )
        assert row is not None
        return dict(row)

    async def get_board_card(self, card_id: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            f"SELECT {_BOARD_CARD_COLS} FROM board_cards WHERE id = $1",
            card_id,
        )
        return dict(row) if row is not None else None

    async def get_board_card_by_idempotency_key(
        self, idempotency_key: str
    ) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            f"SELECT {_BOARD_CARD_COLS} FROM board_cards WHERE idempotency_key = $1",
            idempotency_key,
        )
        return dict(row) if row is not None else None

    async def list_board_card_ids(self) -> list[str]:
        rows = await self.pool.fetch("SELECT id FROM board_cards ORDER BY created_at DESC")
        return [str(r["id"]) for r in rows]

    async def list_board_cards(
        self,
        *,
        status: str | None = None,
        privacy_scope: str | None = None,
        since: Any | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            params.append(status)
            clauses.append(f"status = ${len(params)}")
        if privacy_scope:
            params.append(privacy_scope)
            clauses.append(f"privacy_scope = ${len(params)}")
        if since is not None:
            params.append(since)
            clauses.append(f"updated_at >= ${len(params)}::timestamptz")
        params.append(max(1, min(int(limit), 500)))
        limit_param = f"${len(params)}"
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = await self.pool.fetch(
            f"""
            SELECT {_BOARD_CARD_COLS}
            FROM board_cards
            {where}
            ORDER BY priority DESC, created_at ASC
            LIMIT {limit_param}
            """,
            *params,
        )
        return [dict(r) for r in rows]

    async def update_board_card(
        self,
        card_id: str,
        fields: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Update whitelisted columns on a board_cards row and bump updated_at."""
        if not fields:
            return await self.get_board_card(card_id)
        sets: list[str] = []
        params: list[Any] = [card_id]
        for key, value in fields.items():
            if key not in _BOARD_CARD_UPDATABLE_COLS:
                raise ValueError(f"Column {key!r} is not updatable on board_cards")
            params.append(value)
            cast = "::jsonb" if key in _BOARD_CARD_JSONB_COLS else ""
            sets.append(f"{key} = ${len(params)}{cast}")
        sets.append("updated_at = now()")
        row = await self.pool.fetchrow(
            f"""
            UPDATE board_cards
            SET {", ".join(sets)}
            WHERE id = $1
            RETURNING {_BOARD_CARD_COLS}
            """,
            *params,
        )
        return dict(row) if row is not None else None

    async def delete_board_card(self, card_id: str) -> bool:
        res = await self.pool.execute("DELETE FROM board_cards WHERE id = $1", card_id)
        try:
            return int(res.split()[-1]) > 0
        except Exception:
            return False

    async def reorder_board_cards(self, ordered_ids: list[str]) -> list[dict[str, Any]]:
        """Assign descending priorities to backlog cards in one transaction."""
        updated: list[dict[str, Any]] = []
        base_priority = max(1000, len(ordered_ids) * 10 + 100)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                for idx, card_id in enumerate(ordered_ids):
                    prio = base_priority - idx * 10
                    row = await conn.fetchrow(
                        f"""
                        UPDATE board_cards
                        SET priority = $2, updated_at = now()
                        WHERE id = $1
                        RETURNING {_BOARD_CARD_COLS}
                        """,
                        card_id,
                        prio,
                    )
                    if row is not None:
                        updated.append(dict(row))
        return updated

    async def get_board_card_by_pipeline_run_id(
        self, pipeline_run_id: str
    ) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            f"SELECT {_BOARD_CARD_COLS} FROM board_cards WHERE dagu_pipeline_run_id = $1",
            pipeline_run_id,
        )
        return dict(row) if row is not None else None

    async def merge_board_cards_atomic(
        self,
        *,
        source_id: str,
        target_id: str,
        target_updates: dict[str, Any],
        actor: str,
        event_payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Atomically update target card, insert card_merged event, and hard-delete source card."""
        sets: list[str] = []
        params: list[Any] = [target_id]
        for key, value in target_updates.items():
            if key not in _BOARD_CARD_UPDATABLE_COLS:
                raise ValueError(f"Column {key!r} is not updatable on board_cards")
            params.append(value)
            cast = "::jsonb" if key in _BOARD_CARD_JSONB_COLS else ""
            sets.append(f"{key} = ${len(params)}{cast}")
        sets.append("updated_at = now()")
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    f"""
                    UPDATE board_cards
                    SET {", ".join(sets)}
                    WHERE id = $1
                    RETURNING {_BOARD_CARD_COLS}
                    """,
                    *params,
                )
                if row is None:
                    return None
                await conn.fetchrow(
                    """
                    INSERT INTO board_events (card_id, actor, event_type, stage, error_class, payload)
                    VALUES ($1, $2, 'card_merged', NULL, NULL, $3::jsonb)
                    RETURNING id
                    """,
                    target_id,
                    actor,
                    event_payload,
                )
                await conn.execute("DELETE FROM board_cards WHERE id = $1", source_id)
                return dict(row)

    async def claim_next_dispatchable_card(
        self,
        *,
        stage: str,
        from_status: str,
        to_status: str,
        stage_lane: str | None,
        dagu_dag: str,
        dagu_run_id: str,
        require_plan_approved: bool = False,
    ) -> dict[str, Any] | None:
        """Atomically claim the highest-priority idle card for a stage lane via FOR UPDATE SKIP LOCKED."""
        clauses = [
            "status = $1",
            "active_dagu_run_id IS NULL",
            "(backoff_until IS NULL OR backoff_until <= now())",
        ]
        params: list[Any] = [from_status]
        if stage_lane is not None:
            params.append(stage)
            stage_idx = len(params)
            params.append(stage_lane)
            lane_idx = len(params)
            clauses.append(f"(stage_routes -> ${stage_idx}::text) ->> 'lane' = ${lane_idx}::text")
            if stage_lane == "CLOUD":
                clauses.append("privacy_scope = 'non_private'")
        if require_plan_approved:
            clauses.append("plan_approved = TRUE")
        where = " AND ".join(clauses)
        async with self.pool.acquire() as conn:
            async with conn.transaction():
                candidate = await conn.fetchrow(
                    f"""
                    SELECT id
                    FROM board_cards
                    WHERE {where}
                    ORDER BY priority DESC, created_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                    """,
                    *params,
                )
                if candidate is None:
                    return None
                row = await conn.fetchrow(
                    f"""
                    UPDATE board_cards
                    SET status = $2,
                        active_dagu_dag = $3,
                        active_dagu_run_id = $4,
                        stage_started_at = now(),
                        backoff_until = NULL,
                        last_error = NULL,
                        updated_at = now()
                    WHERE id = $1
                    RETURNING {_BOARD_CARD_COLS}
                    """,
                    candidate["id"],
                    to_status,
                    dagu_dag,
                    dagu_run_id,
                )
                return dict(row) if row is not None else None

    async def list_active_board_cards(self) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            f"""
            SELECT {_BOARD_CARD_COLS}
            FROM board_cards
            WHERE active_dagu_run_id IS NOT NULL
               OR status IN ('planning', 'building', 'verifying', 'shipping')
            ORDER BY updated_at ASC
            """
        )
        return [dict(r) for r in rows]

    async def count_board_cards_by_status_stage_lane(self) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT status,
                   CASE status
                       WHEN 'ideas'            THEN stage_routes->'intake'->>'lane'
                       WHEN 'backlog'          THEN stage_routes->'plan'->>'lane'
                       WHEN 'planning'         THEN stage_routes->'plan'->>'lane'
                       WHEN 'planned'          THEN stage_routes->'build'->>'lane'
                       WHEN 'building'         THEN stage_routes->'build'->>'lane'
                       WHEN 'verifying'        THEN stage_routes->'verify'->>'lane'
                       WHEN 'approved_to_ship' THEN stage_routes->'ship'->>'lane'
                       WHEN 'shipping'         THEN stage_routes->'ship'->>'lane'
                       ELSE stage_routes->'plan'->>'lane'
                   END AS stage_lane,
                   plan_approved,
                   COUNT(*)::int AS cnt
            FROM board_cards
            GROUP BY status, stage_lane, plan_approved
            """
        )
        return [dict(r) for r in rows]

    async def create_board_evidence_pack(
        self,
        *,
        pack_id: str,
        card_id: str,
        attempt_no: int,
        dagu_run_id: str,
        plan_id: str,
        build_commit_sha: str | None,
        goal_status: str,
        test_status: str,
        artifact_dir: str,
        summary_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
        validity_json: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        row = await self.pool.fetchrow(
            f"""
            INSERT INTO board_evidence_packs (
                id, card_id, attempt_no, dagu_run_id, plan_id, build_commit_sha,
                goal_status, test_status, artifact_dir, summary_json, ui_surface, validity_json
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10::jsonb, $11::jsonb, $12::jsonb)
            RETURNING {_BOARD_EVIDENCE_COLS}
            """,
            pack_id,
            card_id,
            int(attempt_no),
            dagu_run_id,
            plan_id,
            build_commit_sha,
            goal_status,
            test_status,
            artifact_dir,
            summary_json,
            ui_surface,
            validity_json,
        )
        assert row is not None
        return dict(row)

    async def update_board_evidence_pack_validity(
        self,
        pack_id: str,
        *,
        validity_json: dict[str, Any],
        ui_surface: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if ui_surface is not None:
            row = await self.pool.fetchrow(
                f"""
                UPDATE board_evidence_packs
                SET validity_json = $2::jsonb,
                    ui_surface = $3::jsonb
                WHERE id = $1
                RETURNING {_BOARD_EVIDENCE_COLS}
                """,
                pack_id,
                validity_json,
                ui_surface,
            )
        else:
            row = await self.pool.fetchrow(
                f"""
                UPDATE board_evidence_packs
                SET validity_json = $2::jsonb
                WHERE id = $1
                RETURNING {_BOARD_EVIDENCE_COLS}
                """,
                pack_id,
                validity_json,
            )
        return dict(row) if row is not None else None

    async def get_board_evidence_pack(self, pack_id: str) -> dict[str, Any] | None:
        row = await self.pool.fetchrow(
            f"""
            SELECT {_BOARD_EVIDENCE_COLS}
            FROM board_evidence_packs
            WHERE id = $1
            """,
            pack_id,
        )
        return dict(row) if row is not None else None

    async def list_board_evidence_packs(self, card_id: str) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            f"""
            SELECT {_BOARD_EVIDENCE_COLS}
            FROM board_evidence_packs
            WHERE card_id = $1
            ORDER BY attempt_no DESC, created_at DESC
            """,
            card_id,
        )
        return [dict(r) for r in rows]

    async def stamp_board_evidence_pack_outcome(
        self,
        card_id: str,
        *,
        principal_outcome: str,
        pack_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Stamp principal_outcome & principal_decided_at on the card's latest pack if NULL."""
        if pack_id:
            row = await self.pool.fetchrow(
                f"""
                UPDATE board_evidence_packs
                SET principal_outcome = $2,
                    principal_decided_at = now()
                WHERE id = $1
                  AND card_id = $3
                  AND principal_outcome IS NULL
                RETURNING {_BOARD_EVIDENCE_COLS}
                """,
                pack_id,
                principal_outcome,
                card_id,
            )
            if row is not None:
                return dict(row)
        row = await self.pool.fetchrow(
            f"""
            UPDATE board_evidence_packs
            SET principal_outcome = $2,
                principal_decided_at = now()
            WHERE id = (
                SELECT id
                FROM board_evidence_packs
                WHERE card_id = $1
                ORDER BY attempt_no DESC, created_at DESC
                LIMIT 1
            )
              AND principal_outcome IS NULL
            RETURNING {_BOARD_EVIDENCE_COLS}
            """,
            card_id,
            principal_outcome,
        )
        return dict(row) if row is not None else None

    async def list_validity_evaluated_packs(
        self,
        *,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """List board_evidence_packs with non-null validity_json joined with card metadata."""
        if limit is not None:
            rows = await self.pool.fetch(
                """
                SELECT p.id, p.card_id, c.title, c.risk_level, p.validity_json,
                       p.principal_outcome, p.principal_decided_at, p.created_at
                FROM board_evidence_packs p
                JOIN board_cards c ON c.id = p.card_id
                WHERE p.validity_json IS NOT NULL
                ORDER BY p.created_at DESC
                LIMIT $1
                """,
                max(1, int(limit)),
            )
        else:
            rows = await self.pool.fetch(
                """
                SELECT p.id, p.card_id, c.title, c.risk_level, p.validity_json,
                       p.principal_outcome, p.principal_decided_at, p.created_at
                FROM board_evidence_packs p
                JOIN board_cards c ON c.id = p.card_id
                WHERE p.validity_json IS NOT NULL
                ORDER BY p.created_at DESC
                """
            )
        return [dict(r) for r in rows]

    async def insert_board_event(
        self,
        *,
        card_id: str,
        actor: str,
        event_type: str,
        payload: dict[str, Any] | None = None,
        stage: str | None = None,
        error_class: str | None = None,
    ) -> dict[str, Any]:
        row = await self.pool.fetchrow(
            """
            INSERT INTO board_events (card_id, actor, event_type, stage, error_class, payload)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb)
            RETURNING id, card_id, actor, event_type, stage, error_class, payload, created_at
            """,
            card_id,
            actor,
            event_type,
            stage,
            error_class,
            payload or {},
        )
        assert row is not None
        return dict(row)

    async def list_board_events(self, card_id: str, *, limit: int = 100) -> list[dict[str, Any]]:
        rows = await self.pool.fetch(
            """
            SELECT id, card_id, actor, event_type, stage, error_class, payload, created_at
            FROM board_events
            WHERE card_id = $1
            ORDER BY id DESC
            LIMIT $2
            """,
            card_id,
            max(1, min(int(limit), 500)),
        )
        return [dict(r) for r in rows]


__all__ = [
    "BoardDatabaseMixin",
    "BoardDbProtocol",
    "_BOARD_CARD_COLS",
    "_BOARD_CARD_UPDATABLE_COLS",
    "_BOARD_EVIDENCE_COLS",
]
