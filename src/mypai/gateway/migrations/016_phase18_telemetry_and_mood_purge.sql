-- 016_phase18_telemetry_and_mood_purge.sql:
-- 1. Retire bespoke Phase 16 mood_reviews table (idempotent; 014 stays intact for clean replay).
-- 2. Extend principal_turn_telemetry for unified RPC session + one-off telemetry and last-5-finished queries.

DROP TABLE IF EXISTS mood_reviews CASCADE;

ALTER TABLE principal_turn_telemetry
    ADD COLUMN IF NOT EXISTS title TEXT,
    ADD COLUMN IF NOT EXISTS harness_call TEXT,
    ADD COLUMN IF NOT EXISTS session_size_bytes BIGINT,
    ADD COLUMN IF NOT EXISTS cost_usd DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS resolved_model TEXT;

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_finished
    ON principal_turn_telemetry (status, finished_at DESC)
    WHERE finished_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_session
    ON principal_turn_telemetry (session_id, started_at DESC)
    WHERE session_id IS NOT NULL;
