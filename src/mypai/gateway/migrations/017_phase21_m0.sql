-- 017_phase21_m0.sql: Phase 21 Wave 0 (M0) shared Gateway schema migrations.
-- 1. Extend principal_chat_turns surface taxonomy ('webui', 'gnome-webview', 'signal'),
--    add kind ('chat' | 'slash_command' | 'starter' | 'action_resolution' | 'inform_ack' | 'media_inbound')
--    and optional ref_entity_id.
-- 2. Add 6 Role-Bound Gateway Token registry table (principal_role_tokens) storing SHA-256 digests only.
-- 3. Add 2-year (104-week) ISO-week (Monday-Sunday, Europe/Berlin) weekly rollup tables
--    (principal_weekly_telemetry_rollups & principal_weekly_activity_rollups).

-- ---------------------------------------------------------------------------
-- 1. principal_chat_turns: surface taxonomy + kind + ref_entity_id
-- ---------------------------------------------------------------------------
ALTER TABLE principal_chat_turns
    DROP CONSTRAINT IF EXISTS principal_chat_turns_source_channel_check;

UPDATE principal_chat_turns
    SET source_channel = CASE
        WHEN source_channel IN ('ui', 'terminal', 'webui') THEN 'webui'
        WHEN source_channel = 'gnome-webview' THEN 'gnome-webview'
        WHEN source_channel IN ('messenger', 'signal') THEN 'signal'
        ELSE 'webui'
    END;

ALTER TABLE principal_chat_turns
    ADD CONSTRAINT principal_chat_turns_source_channel_check
    CHECK (source_channel IN ('webui', 'gnome-webview', 'signal'));

ALTER TABLE principal_chat_turns
    ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'chat',
    ADD COLUMN IF NOT EXISTS ref_entity_id TEXT;

ALTER TABLE principal_chat_turns
    DROP CONSTRAINT IF EXISTS principal_chat_turns_kind_check;

ALTER TABLE principal_chat_turns
    ADD CONSTRAINT principal_chat_turns_kind_check
    CHECK (kind IN (
        'chat',
        'slash_command',
        'starter',
        'action_resolution',
        'inform_ack',
        'media_inbound'
    ));

CREATE INDEX IF NOT EXISTS idx_chat_turns_kind_created
    ON principal_chat_turns (kind, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_chat_turns_ref_entity
    ON principal_chat_turns (ref_entity_id)
    WHERE ref_entity_id IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 2. Six Cryptographically Role-Bound Gateway Tokens (hashes only, zero plaintext)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS principal_role_tokens (
    token_id           TEXT PRIMARY KEY
                       CHECK (token_id IN (
                           'token:admin',
                           'token:coordinator',
                           'token:peer',
                           'token:limited',
                           'token:dagu-internal',
                           'token:desktop-bridge'
                       )),
    role               TEXT NOT NULL
                       CHECK (role IN (
                           'admin',
                           'coordinator',
                           'peer',
                           'limited',
                           'dagu-internal',
                           'desktop-bridge'
                       )),
    token_sha256       TEXT NOT NULL UNIQUE,
    principal_verified BOOLEAN NOT NULL DEFAULT FALSE,
    capabilities       JSONB NOT NULL DEFAULT '[]'::jsonb,
    assigned_to        TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    rotated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used_at       TIMESTAMPTZ,
    revoked_at         TIMESTAMPTZ,
    CONSTRAINT principal_role_tokens_verified_bridge_only
        CHECK (principal_verified = (token_id = 'token:desktop-bridge')),
    CONSTRAINT principal_role_tokens_id_matches_role
        CHECK (token_id = ('token:' || role))
);

CREATE INDEX IF NOT EXISTS idx_principal_role_tokens_active_hash
    ON principal_role_tokens (token_sha256)
    WHERE revoked_at IS NULL;

-- ---------------------------------------------------------------------------
-- 3. 2-Year (104-Week) ISO-Week (Mo-So, Europe/Berlin) Weekly Rollup Tables
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS principal_weekly_telemetry_rollups (
    iso_week            TEXT NOT NULL
                        CHECK (iso_week ~ '^[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3])$'),
    week_start          DATE NOT NULL,
    week_end            DATE NOT NULL,
    timezone            TEXT NOT NULL DEFAULT 'Europe/Berlin',
    lane                TEXT NOT NULL DEFAULT 'unknown'
                        CHECK (lane IN ('local', 'cloud', 'unknown')),
    harness             TEXT NOT NULL DEFAULT 'unknown',
    model               TEXT NOT NULL DEFAULT '(unreported)',
    agent               TEXT NOT NULL DEFAULT 'unknown',
    turns               BIGINT NOT NULL DEFAULT 0 CHECK (turns >= 0),
    done_turns          BIGINT NOT NULL DEFAULT 0 CHECK (done_turns >= 0),
    error_turns         BIGINT NOT NULL DEFAULT 0 CHECK (error_turns >= 0),
    timeout_turns       BIGINT NOT NULL DEFAULT 0 CHECK (timeout_turns >= 0),
    cancelled_turns     BIGINT NOT NULL DEFAULT 0 CHECK (cancelled_turns >= 0),
    input_tokens        BIGINT NOT NULL DEFAULT 0 CHECK (input_tokens >= 0),
    cached_input_tokens BIGINT NOT NULL DEFAULT 0 CHECK (cached_input_tokens >= 0),
    output_tokens       BIGINT NOT NULL DEFAULT 0 CHECK (output_tokens >= 0),
    cost_usd            DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (cost_usd >= 0.0),
    api_equiv_usd       DOUBLE PRECISION NOT NULL DEFAULT 0.0 CHECK (api_equiv_usd >= 0.0),
    total_duration_ms   BIGINT NOT NULL DEFAULT 0 CHECK (total_duration_ms >= 0),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (iso_week, lane, harness, model, agent),
    CONSTRAINT principal_weekly_telemetry_rollups_week_span
        CHECK (week_end = week_start + 6)
);

CREATE INDEX IF NOT EXISTS idx_weekly_telemetry_rollups_week_start
    ON principal_weekly_telemetry_rollups (week_start DESC);

CREATE TABLE IF NOT EXISTS principal_weekly_activity_rollups (
    iso_week                 TEXT PRIMARY KEY
                             CHECK (iso_week ~ '^[0-9]{4}-W(0[1-9]|[1-4][0-9]|5[0-3])$'),
    week_start               DATE NOT NULL,
    week_end                 DATE NOT NULL,
    timezone                 TEXT NOT NULL DEFAULT 'Europe/Berlin',
    approvals_created        INT NOT NULL DEFAULT 0 CHECK (approvals_created >= 0),
    approvals_resolved       INT NOT NULL DEFAULT 0 CHECK (approvals_resolved >= 0),
    asks_created             INT NOT NULL DEFAULT 0 CHECK (asks_created >= 0),
    asks_resolved            INT NOT NULL DEFAULT 0 CHECK (asks_resolved >= 0),
    informs_created          INT NOT NULL DEFAULT 0 CHECK (informs_created >= 0),
    board_cards_created      INT NOT NULL DEFAULT 0 CHECK (board_cards_created >= 0),
    board_cards_shipped      INT NOT NULL DEFAULT 0 CHECK (board_cards_shipped >= 0),
    chat_turns_webui         INT NOT NULL DEFAULT 0 CHECK (chat_turns_webui >= 0),
    chat_turns_gnome_webview INT NOT NULL DEFAULT 0 CHECK (chat_turns_gnome_webview >= 0),
    chat_turns_signal        INT NOT NULL DEFAULT 0 CHECK (chat_turns_signal >= 0),
    signal_messages_in       INT NOT NULL DEFAULT 0 CHECK (signal_messages_in >= 0),
    signal_messages_out      INT NOT NULL DEFAULT 0 CHECK (signal_messages_out >= 0),
    updated_at               TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT principal_weekly_activity_rollups_week_span
        CHECK (week_end = week_start + 6)
);

CREATE INDEX IF NOT EXISTS idx_weekly_activity_rollups_week_start
    ON principal_weekly_activity_rollups (week_start DESC);
