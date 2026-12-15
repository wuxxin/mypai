-- Phase 7 M1: First-class session attribution & session titles across gateway records.

ALTER TABLE principal_approvals
    ADD COLUMN IF NOT EXISTS session_id TEXT,
    ADD COLUMN IF NOT EXISTS session_title TEXT;

ALTER TABLE principal_asks
    ADD COLUMN IF NOT EXISTS session_id TEXT,
    ADD COLUMN IF NOT EXISTS session_title TEXT;

ALTER TABLE principal_gateway_events
    ADD COLUMN IF NOT EXISTS session_id TEXT,
    ADD COLUMN IF NOT EXISTS session_title TEXT;

ALTER TABLE principal_deferred_notifications
    ADD COLUMN IF NOT EXISTS session_id TEXT,
    ADD COLUMN IF NOT EXISTS session_title TEXT;

CREATE INDEX IF NOT EXISTS idx_principal_approvals_session_id
    ON principal_approvals (session_id)
    WHERE session_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_principal_asks_session_id
    ON principal_asks (session_id)
    WHERE session_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_principal_gateway_events_session_id
    ON principal_gateway_events (session_id)
    WHERE session_id IS NOT NULL;
