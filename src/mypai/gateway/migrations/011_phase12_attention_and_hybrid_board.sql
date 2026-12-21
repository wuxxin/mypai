-- 011_phase12_attention_and_hybrid_board.sql: Phase 12 decoupled Principal Attention Contract
-- (urgency + approval plan/toolCallId columns) and Hybrid Idea-to-Delivery Work-Board
-- (privacy_scope + per-stage stage_routes + revision history + Validity Gate results).
-- Note: Legacy parked/on_timeout/lane/runner column drops are finalized in this migration by
-- the Coordinator at Step 3 merge once Tracks T1 & T3 complete their SQL rewrites, before any
-- live database applies 011.

-- 1. Principal Informs: add urgency column & backfill from tier
ALTER TABLE principal_informs
    ADD COLUMN IF NOT EXISTS urgency TEXT NOT NULL DEFAULT 'low'
        CHECK (urgency IN ('low', 'normal', 'urgent'));

UPDATE principal_informs
   SET urgency = CASE
       WHEN tier = 'alert' THEN 'urgent'
       WHEN tier = 'work_complete' THEN 'low'
       ELSE 'low'
   END
 WHERE urgency = 'low' AND tier = 'alert';

-- 2. Principal Approvals: add urgency + first-class tool_call_id / parent_tool_call_id / plan_file_path
ALTER TABLE principal_approvals
    ADD COLUMN IF NOT EXISTS urgency TEXT NOT NULL DEFAULT 'normal'
        CHECK (urgency IN ('low', 'normal', 'urgent')),
    ADD COLUMN IF NOT EXISTS tool_call_id TEXT,
    ADD COLUMN IF NOT EXISTS parent_tool_call_id TEXT,
    ADD COLUMN IF NOT EXISTS plan_file_path TEXT;

UPDATE principal_approvals
   SET urgency = 'urgent'
 WHERE risk = 'high' AND urgency <> 'urgent';

UPDATE principal_approvals
   SET tool_call_id = COALESCE(tool_call_id, NULLIF(metadata->>'tool_call_id', '')),
       parent_tool_call_id = COALESCE(parent_tool_call_id, NULLIF(metadata->>'parent_tool_call_id', '')),
       plan_file_path = COALESCE(plan_file_path, NULLIF(metadata->>'plan_file_path', ''));

UPDATE principal_approvals
   SET status = 'pending',
       metadata = metadata - 'was_parked'
 WHERE status = 'parked';

CREATE INDEX IF NOT EXISTS idx_approvals_attention_open
    ON principal_approvals (urgency, created_at ASC)
    WHERE status = 'pending';

-- 3. Principal Asks: add urgency & unpark any legacy 'parked' rows
ALTER TABLE principal_asks
    ADD COLUMN IF NOT EXISTS urgency TEXT NOT NULL DEFAULT 'normal'
        CHECK (urgency IN ('low', 'normal', 'urgent'));

UPDATE principal_asks
   SET status = 'pending',
       metadata = metadata - 'was_parked'
 WHERE status = 'parked';

CREATE INDEX IF NOT EXISTS idx_asks_attention_open
    ON principal_asks (urgency, created_at ASC)
    WHERE status = 'pending';

-- 4. Hybrid Work-Board: add privacy_scope + stage_routes JSONB + revision history + validity_json
ALTER TABLE board_cards
    ADD COLUMN IF NOT EXISTS privacy_scope TEXT NOT NULL DEFAULT 'private_required'
        CHECK (privacy_scope IN ('non_private', 'private_required')),
    ADD COLUMN IF NOT EXISTS stage_routes JSONB NOT NULL DEFAULT '{
        "intake": {"lane": "LOCAL", "runner": "lifeos-local"},
        "plan":   {"lane": "LOCAL", "runner": "lifeos-local"},
        "build":  {"lane": "LOCAL", "runner": "lifeos-local"},
        "verify": {"lane": "LOCAL", "runner": "lifeos-local"},
        "ship":   {"lane": "LOCAL", "runner": "lifeos-local"}
    }'::jsonb,
    ADD COLUMN IF NOT EXISTS revision_count INT NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS revisions_json JSONB NOT NULL DEFAULT '[]'::jsonb;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'board_cards'
          AND column_name = 'lane'
    ) THEN
        UPDATE board_cards
           SET privacy_scope = CASE WHEN lane = 'CLOUD' THEN 'non_private' ELSE 'private_required' END,
               stage_routes = CASE
                   WHEN lane = 'CLOUD' THEN jsonb_build_object(
                       'intake', jsonb_build_object('lane', 'LOCAL', 'runner', 'lifeos-local'),
                       'plan',   jsonb_build_object('lane', 'CLOUD', 'runner', COALESCE(NULLIF(runner, 'lifeos-local'), 'agy')),
                       'build',  jsonb_build_object('lane', 'CLOUD', 'runner', COALESCE(NULLIF(runner, 'lifeos-local'), 'agy')),
                       'verify', jsonb_build_object('lane', 'CLOUD', 'runner', COALESCE(NULLIF(runner, 'lifeos-local'), 'agy')),
                       'ship',   jsonb_build_object('lane', 'LOCAL', 'runner', 'lifeos-local')
                   )
                   ELSE jsonb_build_object(
                       'intake', jsonb_build_object('lane', 'LOCAL', 'runner', 'lifeos-local'),
                       'plan',   jsonb_build_object('lane', 'LOCAL', 'runner', 'lifeos-local'),
                       'build',  jsonb_build_object('lane', 'LOCAL', 'runner', 'lifeos-local'),
                       'verify', jsonb_build_object('lane', 'LOCAL', 'runner', 'lifeos-local'),
                       'ship',   jsonb_build_object('lane', 'LOCAL', 'runner', 'lifeos-local')
                   )
               END;
    END IF;
END
$$;

ALTER TABLE board_cards
    DROP CONSTRAINT IF EXISTS chk_private_local_only;

ALTER TABLE board_cards
    ADD CONSTRAINT chk_private_local_only CHECK (
        privacy_scope <> 'private_required'
        OR (
            stage_routes->'intake'->>'lane' = 'LOCAL'
            AND stage_routes->'plan'->>'lane' = 'LOCAL'
            AND stage_routes->'build'->>'lane' = 'LOCAL'
            AND stage_routes->'verify'->>'lane' = 'LOCAL'
            AND stage_routes->'ship'->>'lane' = 'LOCAL'
            AND stage_routes->'intake'->>'runner' = 'lifeos-local'
            AND stage_routes->'plan'->>'runner' = 'lifeos-local'
            AND stage_routes->'build'->>'runner' = 'lifeos-local'
            AND stage_routes->'verify'->>'runner' = 'lifeos-local'
            AND stage_routes->'ship'->>'runner' = 'lifeos-local'
        )
    );

CREATE INDEX IF NOT EXISTS idx_board_cards_dispatch_v2
    ON board_cards (status, privacy_scope, priority DESC, created_at ASC)
    WHERE active_dagu_run_id IS NULL;

ALTER TABLE board_evidence_packs
    ADD COLUMN IF NOT EXISTS validity_json JSONB;
