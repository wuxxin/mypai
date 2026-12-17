-- Phase 9 M1: Ephemeral one-off turn telemetry with 7-day TTL and parent call-tree linkage.

CREATE TABLE IF NOT EXISTS principal_turn_telemetry (
    call_id             TEXT PRIMARY KEY,
    parent_call_id      TEXT,
    source              TEXT NOT NULL,
    caller_type         TEXT,
    client_id           TEXT,
    lane                TEXT CHECK (lane IN ('local', 'cloud')),
    runner              TEXT,
    model               TEXT,
    session_id          TEXT,
    status              TEXT NOT NULL DEFAULT 'running'
                        CHECK (status IN ('running', 'done', 'error', 'cancelled')),
    input_tokens        INT,
    cached_input_tokens INT,
    output_tokens       INT,
    duration_ms         INT,
    error_summary       TEXT,
    metadata            JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at         TIMESTAMPTZ,
    expires_at          TIMESTAMPTZ NOT NULL DEFAULT (now() + interval '7 days')
);

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_started
    ON principal_turn_telemetry (started_at DESC);

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_parent
    ON principal_turn_telemetry (parent_call_id)
    WHERE parent_call_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_expires
    ON principal_turn_telemetry (expires_at);
