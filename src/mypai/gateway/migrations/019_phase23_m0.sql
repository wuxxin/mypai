-- 019_phase23_m0.sql: Milestone 23 Wave 0 (M0) shared Gateway schema foundations.
-- 1. Surface taxonomy atomic rename: 'gnome-webview' -> 'console' (principal_chat_turns)
--    and chat_turns_gnome_webview -> chat_turns_console (principal_weekly_activity_rollups).
-- 2. Plain-English DecisionEngine kind rename: 'dagu_hitl' -> 'workflow_human_gate' (decision_audit).
-- 3. 8-Token Cryptographic Local-vs-Cloud Split: add token:admin-cloud, token:peer-cloud, and
--    cloud_restricted invariant on principal_role_tokens.
-- 4. Unified Live Visibility: add root_session_class = 'gateway' on principal_turn_telemetry.
-- 5. Gateway Sole PIM Vault metadata tables: pim_audit_log and pim_cache_state (zero raw bodies/secrets).

-- ---------------------------------------------------------------------------
-- 1. Surface taxonomy rename: gnome-webview -> console
-- ---------------------------------------------------------------------------
ALTER TABLE principal_chat_turns
    DROP CONSTRAINT IF EXISTS principal_chat_turns_source_channel_check;

UPDATE principal_chat_turns
    SET source_channel = 'console'
    WHERE source_channel = 'gnome-webview';

ALTER TABLE principal_chat_turns
    ADD CONSTRAINT principal_chat_turns_source_channel_check
    CHECK (source_channel IN ('webui', 'console', 'signal'));

DO $$
BEGIN
    IF EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'principal_weekly_activity_rollups'
          AND column_name = 'chat_turns_gnome_webview'
    ) AND NOT EXISTS (
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'principal_weekly_activity_rollups'
          AND column_name = 'chat_turns_console'
    ) THEN
        ALTER TABLE principal_weekly_activity_rollups
            RENAME COLUMN chat_turns_gnome_webview TO chat_turns_console;
    END IF;
END $$;

-- ---------------------------------------------------------------------------
-- 2. DecisionEngine kind rename: dagu_hitl -> workflow_human_gate
-- ---------------------------------------------------------------------------
ALTER TABLE decision_audit
    DROP CONSTRAINT IF EXISTS decision_audit_kind_check;

UPDATE decision_audit
    SET kind = 'workflow_human_gate'
    WHERE kind = 'dagu_hitl';

ALTER TABLE decision_audit
    ADD CONSTRAINT decision_audit_kind_check
    CHECK (kind IN ('approval', 'ask', 'workflow_human_gate', 'board_triage'));

-- ---------------------------------------------------------------------------
-- 3. 8-Token Cryptographic Local-vs-Cloud Split (principal_role_tokens)
-- ---------------------------------------------------------------------------
ALTER TABLE principal_role_tokens
    ADD COLUMN IF NOT EXISTS cloud_restricted BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE principal_role_tokens
    DROP CONSTRAINT IF EXISTS principal_role_tokens_token_id_check;

ALTER TABLE principal_role_tokens
    ADD CONSTRAINT principal_role_tokens_token_id_check
    CHECK (token_id IN (
        'token:admin',
        'token:admin-cloud',
        'token:coordinator',
        'token:peer',
        'token:peer-cloud',
        'token:limited',
        'token:dagu-internal',
        'token:desktop-bridge'
    ));

ALTER TABLE principal_role_tokens
    DROP CONSTRAINT IF EXISTS principal_role_tokens_role_check;

ALTER TABLE principal_role_tokens
    ADD CONSTRAINT principal_role_tokens_role_check
    CHECK (role IN (
        'admin',
        'admin-cloud',
        'coordinator',
        'peer',
        'peer-cloud',
        'limited',
        'dagu-internal',
        'desktop-bridge'
    ));

UPDATE principal_role_tokens
    SET cloud_restricted = (token_id IN ('token:admin-cloud', 'token:peer-cloud', 'token:limited'));

ALTER TABLE principal_role_tokens
    DROP CONSTRAINT IF EXISTS principal_role_tokens_cloud_restricted_check;

ALTER TABLE principal_role_tokens
    ADD CONSTRAINT principal_role_tokens_cloud_restricted_check
    CHECK (
        cloud_restricted = (token_id IN ('token:admin-cloud', 'token:peer-cloud', 'token:limited'))
    );

-- ---------------------------------------------------------------------------
-- 4. First-class mypai-gateway Roster entity (root_session_class = 'gateway')
-- ---------------------------------------------------------------------------
ALTER TABLE principal_turn_telemetry
    DROP CONSTRAINT IF EXISTS principal_turn_telemetry_root_session_class_check;

ALTER TABLE principal_turn_telemetry
    ADD CONSTRAINT principal_turn_telemetry_root_session_class_check
    CHECK (
        root_session_class IS NULL
        OR root_session_class IN (
            'interactive-terminal',
            'workflow',
            'chat',
            'realtime-audio',
            'gateway'
        )
    );

-- ---------------------------------------------------------------------------
-- 5. Gateway Sole PIM Vault audit & cache metadata (zero raw bodies/secrets)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS pim_audit_log (
    id            TEXT PRIMARY KEY,
    token_id      TEXT NOT NULL,
    role          TEXT NOT NULL,
    caller_source TEXT NOT NULL DEFAULT '',
    action        TEXT NOT NULL
                  CHECK (action IN (
                      'mail_list',
                      'mail_read',
                      'mail_draft',
                      'mail_move',
                      'mail_flag',
                      'calendar_list',
                      'calendar_upsert',
                      'contacts_list',
                      'contacts_upsert',
                      'snapshot_refresh'
                  )),
    account       TEXT NOT NULL DEFAULT '',
    target_ref    TEXT,
    status        TEXT NOT NULL
                  CHECK (status IN ('ok', 'error', 'denied')),
    error_summary TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_pim_audit_log_created
    ON pim_audit_log (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_pim_audit_log_action_created
    ON pim_audit_log (action, created_at DESC);

CREATE TABLE IF NOT EXISTS pim_cache_state (
    cache_key      TEXT PRIMARY KEY,
    kind           TEXT NOT NULL
                   CHECK (kind IN ('mail', 'calendar', 'contacts', 'snapshot')),
    account        TEXT NOT NULL DEFAULT '',
    etag           TEXT,
    item_count     INTEGER NOT NULL DEFAULT 0 CHECK (item_count >= 0),
    status         TEXT NOT NULL DEFAULT 'ok'
                   CHECK (status IN ('ok', 'stale', 'degraded', 'error')),
    error_summary  TEXT,
    metadata_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
    last_synced_at TIMESTAMPTZ,
    expires_at     TIMESTAMPTZ,
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_pim_cache_state_kind
    ON pim_cache_state (kind, updated_at DESC);
