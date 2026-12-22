-- 014_phase16_mood_reviews.sql: Gateway-owned zero-LLM Hybrid Mood Review state
-- supporting concurrent active Morning and Evening reviews with cross-surface sync.

CREATE TABLE IF NOT EXISTS mood_reviews (
    id               TEXT PRIMARY KEY,
    kind             TEXT NOT NULL CHECK (kind IN ('evening', 'morning')),
    status           TEXT NOT NULL DEFAULT 'active'
                         CHECK (status IN ('active', 'completed', 'cancelled', 'expired')),
    journal_day      TEXT NOT NULL,
    answers_json     JSONB NOT NULL DEFAULT '{}'::jsonb,
    notes_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
    session_note     TEXT NOT NULL DEFAULT '',
    habits_json      JSONB NOT NULL DEFAULT '[]'::jsonb,
    signal_poll_ts   BIGINT,
    signal_header_ts BIGINT,
    signal_step      TEXT,
    recap_markdown   TEXT NOT NULL DEFAULT '',
    mood_md_row      TEXT NOT NULL DEFAULT '',
    source           TEXT NOT NULL DEFAULT 'manual',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    completed_at     TIMESTAMPTZ,
    expires_at       TIMESTAMPTZ NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_mood_reviews_active_kind
    ON mood_reviews (kind)
    WHERE status = 'active';

CREATE INDEX IF NOT EXISTS idx_mood_reviews_signal_poll_ts
    ON mood_reviews (signal_poll_ts)
    WHERE status = 'active' AND signal_poll_ts IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_mood_reviews_recent
    ON mood_reviews (created_at DESC);
