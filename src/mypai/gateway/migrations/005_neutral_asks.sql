-- 005_neutral_asks.sql: Rename principal_polls -> principal_asks, reserve ui_surface,
-- and add unified caller_type / llm columns to principal_gateway_events.

DO $$
BEGIN
    IF to_regclass('public.principal_asks') IS NULL
       AND to_regclass('public.principal_polls') IS NOT NULL THEN
        ALTER TABLE principal_polls RENAME TO principal_asks;
    END IF;
END
$$;

ALTER INDEX IF EXISTS idx_principal_polls_status_expires
    RENAME TO idx_principal_asks_status_expires;

ALTER INDEX IF EXISTS idx_principal_polls_sent_ts
    RENAME TO idx_principal_asks_sent_ts;

ALTER INDEX IF EXISTS idx_polls_parked
    RENAME TO idx_principal_asks_parked;

ALTER TABLE IF EXISTS principal_asks
    ALTER COLUMN kind SET DEFAULT 'ask',
    ADD COLUMN IF NOT EXISTS ui_surface JSONB;

ALTER TABLE IF EXISTS principal_gateway_events
    ADD COLUMN IF NOT EXISTS caller_type TEXT,
    ADD COLUMN IF NOT EXISTS llm TEXT;
