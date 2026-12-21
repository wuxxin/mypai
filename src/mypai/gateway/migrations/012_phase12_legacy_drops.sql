-- 012_phase12_legacy_drops.sql: Phase 12 legacy column, constraint & index drops.
-- Idempotent cleanup after 011_phase12_attention_and_hybrid_board.sql backfilled
-- urgency, privacy_scope, and stage_routes and unparked any legacy rows.

-- 1. Principal Approvals: enforce pending-only open lifecycle & drop parked/on_timeout columns
UPDATE principal_approvals
   SET status = 'pending',
       metadata = metadata - 'was_parked'
 WHERE status = 'parked';

ALTER TABLE principal_approvals
    DROP CONSTRAINT IF EXISTS principal_approvals_status_check;

ALTER TABLE principal_approvals
    ADD CONSTRAINT principal_approvals_status_check
    CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'cancelled'));

DROP INDEX IF EXISTS idx_approvals_parked;
DROP INDEX IF EXISTS idx_approvals_parked_expires;

ALTER TABLE principal_approvals
    DROP COLUMN IF EXISTS parked_at,
    DROP COLUMN IF EXISTS on_timeout,
    DROP COLUMN IF EXISTS max_parked_seconds,
    DROP COLUMN IF EXISTS parked_expires_at;

-- 2. Principal Asks: enforce pending-only open lifecycle & drop parked/on_timeout columns
UPDATE principal_asks
   SET status = 'pending',
       metadata = metadata - 'was_parked'
 WHERE status = 'parked';

DROP INDEX IF EXISTS idx_polls_parked;
DROP INDEX IF EXISTS idx_principal_asks_parked;
DROP INDEX IF EXISTS idx_asks_parked_expires;

ALTER TABLE principal_asks
    DROP COLUMN IF EXISTS parked_at,
    DROP COLUMN IF EXISTS on_timeout,
    DROP COLUMN IF EXISTS max_parked_seconds,
    DROP COLUMN IF EXISTS parked_expires_at;

-- 3. Work-Board: drop static card-level lane & runner columns, constraints & dispatch index
DROP INDEX IF EXISTS idx_board_cards_dispatch;

ALTER TABLE board_cards
    DROP CONSTRAINT IF EXISTS chk_lane,
    DROP CONSTRAINT IF EXISTS chk_runner_lane,
    DROP COLUMN IF EXISTS lane,
    DROP COLUMN IF EXISTS runner;
