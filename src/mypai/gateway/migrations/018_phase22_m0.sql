-- 018_phase22_m0.sql: Milestone 22 Wave 0 (M0) shared Gateway schema foundations.
-- 1. Recursive Call-Tree Telemetry: root_session_class taxonomy + tree/root indexes on principal_turn_telemetry.
-- 2. Durable Signal UX State: principal_signal_ux_state table (stepper, deny_note, edit_window, pending_notice)
--    + allow 'board_card' in principal_message_refs.target_kind + created_at retention index.
-- 3. Auto-Decision Work Board: applicability_json, applicability_checked_at, plan_base_commit_sha on board_cards
--    + allow 'obsolete' park_reason and 'approved_to_ship' resume_status.
-- 4. Retention TTL Indexes: principal_inbound_dedup.received_at, principal_outbound_dedup.expires_at,
--    and principal_informs.expires_at.

-- 1. Recursive Call-Tree Telemetry (principal_turn_telemetry)
ALTER TABLE principal_turn_telemetry
    ADD COLUMN IF NOT EXISTS root_session_class TEXT;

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
            'realtime-audio'
        )
    );

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_parent_started
    ON principal_turn_telemetry (parent_call_id, started_at ASC)
    WHERE parent_call_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_roots
    ON principal_turn_telemetry (started_at DESC)
    WHERE parent_call_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_turn_telemetry_root_class
    ON principal_turn_telemetry (root_session_class, started_at DESC)
    WHERE root_session_class IS NOT NULL;

-- 2. Durable Signal UX State & board_card message_refs alignment
CREATE TABLE IF NOT EXISTS principal_signal_ux_state (
    state_key   TEXT PRIMARY KEY,
    kind        TEXT NOT NULL
                CHECK (kind IN ('stepper', 'deny_note', 'edit_window', 'pending_notice')),
    payload     JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at  TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_signal_ux_state_kind
    ON principal_signal_ux_state (kind, updated_at DESC);

CREATE INDEX IF NOT EXISTS idx_signal_ux_state_expires
    ON principal_signal_ux_state (expires_at)
    WHERE expires_at IS NOT NULL;

ALTER TABLE principal_message_refs
    DROP CONSTRAINT IF EXISTS principal_message_refs_target_kind_check;

ALTER TABLE principal_message_refs
    ADD CONSTRAINT principal_message_refs_target_kind_check
    CHECK (target_kind IN ('inform', 'ask', 'approval', 'chat_turn', 'board_card'));

CREATE INDEX IF NOT EXISTS idx_message_refs_created
    ON principal_message_refs (created_at);

-- 3. Auto-Decision Work Board applicability & plan-base tracking
ALTER TABLE board_cards
    ADD COLUMN IF NOT EXISTS applicability_json JSONB,
    ADD COLUMN IF NOT EXISTS applicability_checked_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS plan_base_commit_sha TEXT;

CREATE INDEX IF NOT EXISTS idx_board_cards_applicability_checked
    ON board_cards (applicability_checked_at DESC)
    WHERE applicability_checked_at IS NOT NULL;

ALTER TABLE board_cards
    DROP CONSTRAINT IF EXISTS board_cards_park_reason_check;

ALTER TABLE board_cards
    ADD CONSTRAINT board_cards_park_reason_check
    CHECK (
        park_reason IS NULL
        OR park_reason IN ('someday', 'blocked', 'paused-in-review', 'obsolete')
    );

ALTER TABLE board_cards
    DROP CONSTRAINT IF EXISTS board_cards_resume_status_check;

ALTER TABLE board_cards
    ADD CONSTRAINT board_cards_resume_status_check
    CHECK (
        resume_status IS NULL
        OR resume_status IN ('ideas', 'backlog', 'planned', 'review', 'approved_to_ship')
    );

-- 4. Retention TTL indexes for bounded dedup & informs tables
CREATE INDEX IF NOT EXISTS idx_inbound_dedup_received_at
    ON principal_inbound_dedup (received_at);

CREATE INDEX IF NOT EXISTS idx_outbound_dedup_expires
    ON principal_outbound_dedup (expires_at);

CREATE INDEX IF NOT EXISTS idx_informs_expires
    ON principal_informs (expires_at)
    WHERE expires_at IS NOT NULL;
