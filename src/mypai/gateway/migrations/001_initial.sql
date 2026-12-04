-- 001_initial.sql: Core schema for mypai-principal-gateway (Phases 2, 3 & 4)

CREATE SEQUENCE IF NOT EXISTS principal_approval_seq START WITH 1 INCREMENT BY 1;

CREATE TABLE IF NOT EXISTS principal_inbound_dedup (
    channel      TEXT NOT NULL,
    sender_id    TEXT NOT NULL,
    envelope_ts  BIGINT NOT NULL,
    event_kind   TEXT NOT NULL,
    received_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel, sender_id, envelope_ts, event_kind)
);

CREATE TABLE IF NOT EXISTS principal_outbound_dedup (
    idempotency_key  TEXT PRIMARY KEY,
    channel          TEXT NOT NULL,
    sent_ts          BIGINT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at       TIMESTAMPTZ NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outbound_dedup_expires
    ON principal_outbound_dedup (expires_at);

CREATE TABLE IF NOT EXISTS principal_approvals (
    id               TEXT PRIMARY KEY,
    idempotency_key  TEXT UNIQUE,
    channel          TEXT NOT NULL DEFAULT 'signal',
    source           TEXT NOT NULL,
    risk             TEXT NOT NULL DEFAULT 'normal' CHECK (risk IN ('normal', 'high')),
    title            TEXT NOT NULL,
    summary          TEXT NOT NULL,
    action_hash      TEXT,
    sent_ts          BIGINT,
    mode             TEXT NOT NULL DEFAULT 'wait' CHECK (mode IN ('wait', 'async')),
    callback_url     TEXT,
    callback_status  TEXT,
    status           TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'approved', 'denied', 'expired', 'cancelled')),
    note             TEXT,
    resolved_by      TEXT,
    metadata         JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at       TIMESTAMPTZ NOT NULL,
    resolved_at      TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_approvals_pending
    ON principal_approvals (status, expires_at)
    WHERE status = 'pending';
CREATE INDEX IF NOT EXISTS idx_approvals_sent_ts
    ON principal_approvals (sent_ts)
    WHERE sent_ts IS NOT NULL;

CREATE TABLE IF NOT EXISTS principal_conversation_seeds (
    id           BIGSERIAL PRIMARY KEY,
    sent_ts      BIGINT NOT NULL UNIQUE,
    channel      TEXT NOT NULL DEFAULT 'signal',
    source       TEXT NOT NULL,
    topic        TEXT NOT NULL,
    message      TEXT NOT NULL,
    context_ref  JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    consumed_at  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS principal_pending_attachments (
    id           BIGSERIAL PRIMARY KEY,
    channel      TEXT NOT NULL DEFAULT 'signal',
    envelope_ts  BIGINT NOT NULL,
    file_path    TEXT NOT NULL,
    mime_type    TEXT NOT NULL,
    size_bytes   BIGINT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at   TIMESTAMPTZ NOT NULL,
    consumed_at  TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_attachments_open
    ON principal_pending_attachments (expires_at)
    WHERE consumed_at IS NULL;

CREATE TABLE IF NOT EXISTS principal_chat_turns (
    id           BIGSERIAL PRIMARY KEY,
    session_id   TEXT NOT NULL,
    channel      TEXT NOT NULL DEFAULT 'signal',
    role         TEXT NOT NULL CHECK (role IN ('principal', 'assistant', 'system')),
    content      TEXT NOT NULL,
    attachments  JSONB NOT NULL DEFAULT '[]'::jsonb,
    embedding    vector(1024),
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_chat_turns_session
    ON principal_chat_turns (session_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_chat_turns_vec
    ON principal_chat_turns USING hnsw (embedding vector_cosine_ops);

CREATE TABLE IF NOT EXISTS principal_chat_summaries (
    id            BIGSERIAL PRIMARY KEY,
    session_id    TEXT NOT NULL UNIQUE,
    summary_text  TEXT NOT NULL,
    topics        TEXT[] NOT NULL DEFAULT '{}',
    turn_count    INT NOT NULL DEFAULT 0,
    started_at    TIMESTAMPTZ NOT NULL,
    ended_at      TIMESTAMPTZ NOT NULL,
    embedding     vector(1024)
);
CREATE INDEX IF NOT EXISTS idx_chat_summaries_vec
    ON principal_chat_summaries USING hnsw (embedding vector_cosine_ops);

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_extension WHERE extname = 'pgroonga') THEN
        EXECUTE 'CREATE INDEX IF NOT EXISTS idx_chat_turns_pgroonga ON principal_chat_turns USING pgroonga (content)';
        EXECUTE 'CREATE INDEX IF NOT EXISTS idx_chat_summaries_pgroonga ON principal_chat_summaries USING pgroonga (summary_text)';
    END IF;
END
$$;
