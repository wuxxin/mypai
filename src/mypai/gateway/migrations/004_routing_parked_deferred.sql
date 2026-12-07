-- 004_routing_parked_deferred.sql: Phase 5 M3 Track 2 routing (PARKED TTL pause, delegation audit, deferred notification digest, structured asks).

ALTER TABLE principal_approvals
    DROP CONSTRAINT IF EXISTS principal_approvals_status_check;

ALTER TABLE principal_approvals
    ADD CONSTRAINT principal_approvals_status_check
    CHECK (status IN ('pending', 'parked', 'approved', 'denied', 'expired', 'cancelled'));

ALTER TABLE principal_approvals
    ALTER COLUMN expires_at DROP NOT NULL;

ALTER TABLE principal_approvals
    ADD COLUMN IF NOT EXISTS ttl_remaining_seconds DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS parked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS delegated_to TEXT,
    ADD COLUMN IF NOT EXISTS delegation_verdict JSONB,
    ADD COLUMN IF NOT EXISTS desktop_notification_id BIGINT,
    ADD COLUMN IF NOT EXISTS routing_target TEXT;

CREATE INDEX IF NOT EXISTS idx_approvals_parked
    ON principal_approvals (status, parked_at)
    WHERE status = 'parked';

ALTER TABLE principal_polls
    ALTER COLUMN expires_at DROP NOT NULL;

ALTER TABLE principal_polls
    ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'poll',
    ADD COLUMN IF NOT EXISTS ttl_remaining_seconds DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS parked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS delegated_to TEXT,
    ADD COLUMN IF NOT EXISTS delegation_verdict JSONB,
    ADD COLUMN IF NOT EXISTS desktop_notification_id BIGINT,
    ADD COLUMN IF NOT EXISTS routing_target TEXT,
    ADD COLUMN IF NOT EXISTS answer TEXT;

CREATE INDEX IF NOT EXISTS idx_polls_parked
    ON principal_polls (status, parked_at)
    WHERE status = 'parked';

CREATE TABLE IF NOT EXISTS principal_deferred_notifications (
    id            BIGSERIAL PRIMARY KEY,
    source        TEXT NOT NULL DEFAULT 'api',
    title         TEXT,
    body          TEXT NOT NULL,
    priority      TEXT NOT NULL DEFAULT 'normal',
    payload       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    delivered_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_deferred_notifications_open
    ON principal_deferred_notifications (created_at ASC)
    WHERE delivered_at IS NULL;
