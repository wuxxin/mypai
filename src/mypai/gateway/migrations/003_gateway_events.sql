-- 003_gateway_events.sql: Split operational gateway events out of principal_chat_turns with TTL pruning.

CREATE TABLE IF NOT EXISTS principal_gateway_events (
    id          BIGSERIAL PRIMARY KEY,
    event_kind  TEXT NOT NULL,
    source      TEXT NOT NULL DEFAULT 'gateway',
    channel     TEXT NOT NULL DEFAULT 'signal',
    summary     TEXT NOT NULL,
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ NOT NULL DEFAULT (now() + INTERVAL '14 days')
);

CREATE INDEX IF NOT EXISTS idx_gateway_events_expires
    ON principal_gateway_events (expires_at);
