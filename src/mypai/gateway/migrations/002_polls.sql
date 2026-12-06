-- 002_polls.sql: Native Signal polls with auto-close on answer or TTL default

CREATE TABLE IF NOT EXISTS principal_polls (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    question TEXT NOT NULL,
    options JSONB NOT NULL,
    allow_multiple BOOLEAN NOT NULL DEFAULT FALSE,
    default_option TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    selected_options JSONB NOT NULL DEFAULT '[]'::jsonb,
    resolved_by TEXT,
    sent_ts BIGINT,
    channel TEXT NOT NULL DEFAULT 'signal',
    idempotency_key TEXT UNIQUE,
    metadata JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    resolved_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_principal_polls_status_expires
    ON principal_polls (status, expires_at);

CREATE INDEX IF NOT EXISTS idx_principal_polls_sent_ts
    ON principal_polls (sent_ts);
