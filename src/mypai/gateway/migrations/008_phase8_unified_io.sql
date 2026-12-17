-- 008_phase8_unified_io.sql: Phase 8 unified informs, attachments, message refs,
-- durable gateway state, lifecycle timeouts/ceilings, and channel taxonomy alignment.

-- 1. First-class principal_informs (replaces principal_deferred_notifications and principal_conversation_seeds)
CREATE TABLE IF NOT EXISTS principal_informs (
    id                      TEXT PRIMARY KEY,
    idempotency_key         TEXT UNIQUE,
    source                  TEXT NOT NULL,
    caller_type             TEXT,
    llm                     TEXT,
    session_id              TEXT,
    session_title           TEXT,
    tier                    TEXT NOT NULL DEFAULT 'info'
                            CHECK (tier IN ('work_complete', 'alert', 'info')),
    title                   TEXT,
    body                    TEXT NOT NULL,
    fields                  JSONB NOT NULL DEFAULT '[]'::jsonb,
    ui_surface              JSONB,
    interaction_mode        TEXT NOT NULL DEFAULT 'none'
                            CHECK (interaction_mode IN ('none', 'confirm', 'reactions')),
    reaction_actions        JSONB NOT NULL DEFAULT '{}'::jsonb,
    follow_up               JSONB,
    conversation_seed       JSONB,
    attachments             JSONB NOT NULL DEFAULT '[]'::jsonb,
    link_preview            JSONB,
    render_preview_card     BOOLEAN NOT NULL DEFAULT FALSE,
    voice_note              BOOLEAN NOT NULL DEFAULT FALSE,
    view_once               BOOLEAN NOT NULL DEFAULT FALSE,
    no_urgent               BOOLEAN NOT NULL DEFAULT FALSE,
    target_channel          TEXT NOT NULL DEFAULT 'auto'
                            CHECK (target_channel IN ('auto', 'messenger', 'desktop')),
    routing_target          TEXT NOT NULL,
    routing_reason          TEXT NOT NULL,
    delivery_status         TEXT NOT NULL DEFAULT 'delivered'
                            CHECK (delivery_status IN (
                                'delivered', 'queued_desktop', 'queued_messenger', 'suppressed', 'failed'
                            )),
    read_at                 TIMESTAMPTZ,
    read_channel            TEXT CHECK (read_channel IN ('desktop', 'messenger', 'ui', 'terminal')),
    reacted_emoji           TEXT,
    reacted_at              TIMESTAMPTZ,
    reacted_channel         TEXT,
    unread_timeout_seconds  INT,
    unread_expires_at       TIMESTAMPTZ,
    on_unread_timeout       TEXT NOT NULL DEFAULT 'noop'
                            CHECK (on_unread_timeout IN ('callback', 'escalate_messenger', 'noop')),
    unread_timeout_action   JSONB,
    unread_timeout_fired_at TIMESTAMPTZ,
    metadata                JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at              TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_informs_unread_timeout
    ON principal_informs (unread_expires_at)
    WHERE read_at IS NULL
      AND unread_timeout_fired_at IS NULL
      AND unread_expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_informs_queued
    ON principal_informs (delivery_status, created_at)
    WHERE delivery_status IN ('queued_desktop', 'queued_messenger');

CREATE INDEX IF NOT EXISTS idx_informs_created
    ON principal_informs (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_informs_session_id
    ON principal_informs (session_id)
    WHERE session_id IS NOT NULL;

-- Migrate any open deferred notifications & open conversation seeds before dropping legacy tables
DO $$
BEGIN
    IF to_regclass('public.principal_deferred_notifications') IS NOT NULL THEN
        INSERT INTO principal_informs (
            id, source, session_id, session_title, tier, title, body,
            target_channel, routing_target, routing_reason, delivery_status,
            metadata, created_at
        )
        SELECT
            'IN-migrated-def-' || id::text,
            source,
            session_id,
            session_title,
            CASE WHEN priority = 'high' THEN 'alert' ELSE 'info' END,
            title,
            body,
            'auto',
            'deferred',
            'dnd_deferred',
            'queued_desktop',
            COALESCE(payload, '{}'::jsonb),
            created_at
        FROM principal_deferred_notifications
        WHERE delivered_at IS NULL
        ON CONFLICT (id) DO NOTHING;

        DROP TABLE principal_deferred_notifications;
    END IF;

    IF to_regclass('public.principal_conversation_seeds') IS NOT NULL THEN
        INSERT INTO principal_informs (
            id, source, tier, title, body, conversation_seed,
            target_channel, routing_target, routing_reason, delivery_status,
            created_at, expires_at
        )
        SELECT
            'IN-migrated-seed-' || id::text,
            source,
            'info',
            topic,
            message,
            jsonb_build_object(
                'topic', topic,
                'context_ref', COALESCE(context_ref, '{}'::jsonb)
            ),
            'auto',
            'messenger',
            'channel_requested',
            'delivered',
            created_at,
            expires_at
        FROM principal_conversation_seeds
        WHERE consumed_at IS NULL AND expires_at > now()
        ON CONFLICT (id) DO NOTHING;

        DROP TABLE principal_conversation_seeds;
    END IF;
END
$$;

-- 2. Unified attachment store (replaces principal_pending_attachments)
CREATE TABLE IF NOT EXISTS principal_attachments (
    id              TEXT PRIMARY KEY,
    owner_kind      TEXT NOT NULL
                    CHECK (owner_kind IN ('inform', 'chat_turn', 'inbound', 'surface_card', 'upload')),
    owner_id        TEXT,
    source_channel  TEXT NOT NULL,
    filename        TEXT NOT NULL,
    mime_type       TEXT NOT NULL,
    size_bytes      BIGINT NOT NULL,
    sha256          TEXT NOT NULL,
    storage_path    TEXT NOT NULL,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at      TIMESTAMPTZ,
    consumed_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_attachments_owner
    ON principal_attachments (owner_kind, owner_id);

CREATE INDEX IF NOT EXISTS idx_attachments_expires
    ON principal_attachments (expires_at)
    WHERE expires_at IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_attachments_unconsumed_inbound
    ON principal_attachments (source_channel, created_at)
    WHERE owner_kind = 'inbound' AND consumed_at IS NULL;

DROP TABLE IF EXISTS principal_pending_attachments;

-- 3. Cross-channel message references (Signal sent_ts & GNOME notification_id -> entity)
CREATE TABLE IF NOT EXISTS principal_message_refs (
    channel      TEXT NOT NULL,
    external_id  TEXT NOT NULL,
    target_kind  TEXT NOT NULL CHECK (target_kind IN ('inform', 'ask', 'approval', 'chat_turn')),
    target_id    TEXT NOT NULL,
    is_primary   BOOLEAN NOT NULL DEFAULT TRUE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (channel, external_id)
);

CREATE INDEX IF NOT EXISTS idx_message_refs_target
    ON principal_message_refs (target_kind, target_id);

-- 4. Durable gateway runtime state
CREATE TABLE IF NOT EXISTS principal_gateway_state (
    key         TEXT PRIMARY KEY,
    value       JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 5. Alter principal_approvals (drop legacy sequence, add lifecycle & channel columns)
DROP SEQUENCE IF EXISTS principal_approval_seq;

ALTER TABLE principal_approvals
    ADD COLUMN IF NOT EXISTS target_channel TEXT NOT NULL DEFAULT 'auto'
        CHECK (target_channel IN ('auto', 'messenger', 'desktop')),
    ADD COLUMN IF NOT EXISTS routing_reason TEXT,
    ADD COLUMN IF NOT EXISTS on_timeout TEXT NOT NULL DEFAULT 'park'
        CHECK (on_timeout IN ('park', 'expire')),
    ADD COLUMN IF NOT EXISTS max_parked_seconds INT,
    ADD COLUMN IF NOT EXISTS parked_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS ui_surface JSONB;

ALTER TABLE principal_approvals
    ALTER COLUMN channel SET DEFAULT 'messenger';

UPDATE principal_approvals SET channel = 'messenger' WHERE channel = 'signal';
UPDATE principal_approvals SET routing_target = 'messenger' WHERE routing_target = 'signal';

CREATE INDEX IF NOT EXISTS idx_approvals_parked_expires
    ON principal_approvals (parked_expires_at)
    WHERE status = 'parked' AND parked_expires_at IS NOT NULL;

-- 6. Alter principal_asks (add lifecycle, channel, and form_answers columns)
ALTER TABLE principal_asks
    ADD COLUMN IF NOT EXISTS target_channel TEXT NOT NULL DEFAULT 'auto'
        CHECK (target_channel IN ('auto', 'messenger', 'desktop')),
    ADD COLUMN IF NOT EXISTS routing_reason TEXT,
    ADD COLUMN IF NOT EXISTS on_timeout TEXT NOT NULL DEFAULT 'park'
        CHECK (on_timeout IN ('park', 'expire')),
    ADD COLUMN IF NOT EXISTS max_parked_seconds INT,
    ADD COLUMN IF NOT EXISTS parked_expires_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS form_answers JSONB;

ALTER TABLE principal_asks
    ALTER COLUMN channel SET DEFAULT 'messenger';

UPDATE principal_asks SET channel = 'messenger' WHERE channel = 'signal';
UPDATE principal_asks SET routing_target = 'messenger' WHERE routing_target = 'signal';
UPDATE principal_asks
    SET form_answers = metadata->'desktop_answers'
    WHERE form_answers IS NULL AND metadata ? 'desktop_answers';

CREATE INDEX IF NOT EXISTS idx_asks_parked_expires
    ON principal_asks (parked_expires_at)
    WHERE status = 'parked' AND parked_expires_at IS NOT NULL;

-- 7. Alter principal_chat_turns (rename channel -> source_channel, enforce taxonomy)
DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = 'public'
          AND table_name = 'principal_chat_turns'
          AND column_name = 'channel'
    ) THEN
        ALTER TABLE principal_chat_turns RENAME COLUMN channel TO source_channel;
    END IF;
END
$$;

UPDATE principal_chat_turns
    SET source_channel = 'messenger'
    WHERE source_channel IS NULL
       OR source_channel NOT IN ('messenger', 'ui', 'terminal');

ALTER TABLE principal_chat_turns
    ALTER COLUMN source_channel DROP DEFAULT;

ALTER TABLE principal_chat_turns
    DROP CONSTRAINT IF EXISTS principal_chat_turns_source_channel_check;

ALTER TABLE principal_chat_turns
    ADD CONSTRAINT principal_chat_turns_source_channel_check
    CHECK (source_channel IN ('messenger', 'ui', 'terminal'));

-- 8. Align principal_gateway_events channel taxonomy
ALTER TABLE principal_gateway_events
    ALTER COLUMN channel SET DEFAULT 'messenger';

UPDATE principal_gateway_events SET channel = 'messenger' WHERE channel = 'signal';
