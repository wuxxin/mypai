-- 015_phase17_board_reliability_and_hitl.sql: Phase 17 Work Board reliability,
-- 6-class error taxonomy, ticket merge lineage, Dagu HITL bridge metadata,
-- workflow failure cooldown deduplication, and unified DecisionEngine audit log.

-- 1. Work Board cards: failure taxonomy, backoff/staleness, HITL linkage & merge lineage
ALTER TABLE board_cards
    ADD COLUMN IF NOT EXISTS error_class TEXT
        CHECK (error_class IS NULL OR error_class IN (
            'infra_unavailable', 'timeout', 'build_error',
            'verify_error', 'policy_violation', 'unknown'
        )),
    ADD COLUMN IF NOT EXISTS error_detail TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS infra_retry_count INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS backoff_until TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS stage_started_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS dagu_pipeline_run_id TEXT,
    ADD COLUMN IF NOT EXISTS dagu_hitl_step TEXT,
    ADD COLUMN IF NOT EXISTS dagu_hitl_attempt_id TEXT,
    ADD COLUMN IF NOT EXISTS merged_from_ids JSONB NOT NULL DEFAULT '[]'::jsonb;

CREATE INDEX IF NOT EXISTS idx_board_cards_backoff
    ON board_cards (backoff_until)
    WHERE backoff_until IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_board_cards_pipeline_run
    ON board_cards (dagu_pipeline_run_id)
    WHERE dagu_pipeline_run_id IS NOT NULL;

-- 2. Work Board events: structured error_class, stage, and actor columns
ALTER TABLE board_events
    ADD COLUMN IF NOT EXISTS error_class TEXT
        CHECK (error_class IS NULL OR error_class IN (
            'infra_unavailable', 'timeout', 'build_error',
            'verify_error', 'policy_violation', 'unknown'
        )),
    ADD COLUMN IF NOT EXISTS stage TEXT,
    ADD COLUMN IF NOT EXISTS actor TEXT;

-- 3. General Dagu workflow failure cooldown deduplication
CREATE TABLE IF NOT EXISTS workflow_failure_cooldowns (
    dag_name         TEXT PRIMARY KEY,
    last_error_hash  TEXT NOT NULL,
    last_notified_at TIMESTAMPTZ NOT NULL,
    suppressed_count INTEGER NOT NULL DEFAULT 0
);

-- 4. Unified DecisionEngine audit & calibration log
CREATE TABLE IF NOT EXISTS decision_audit (
    id               TEXT PRIMARY KEY,
    kind             TEXT NOT NULL
        CHECK (kind IN ('approval', 'ask', 'dagu_hitl', 'board_triage')),
    origin_type      TEXT NOT NULL
        CHECK (origin_type IN ('session', 'terminal_escalate', 'mcp', 'workflow', 'board')),
    source           TEXT NOT NULL,
    risk_level       TEXT NOT NULL
        CHECK (risk_level IN ('low', 'normal', 'high')),
    policy_mode      TEXT NOT NULL
        CHECK (policy_mode IN ('human_only', 'advisory', 'delegate')),
    judge_name       TEXT,
    decision         TEXT NOT NULL
        CHECK (decision IN ('approve', 'revise', 'deny', 'escalate_human', 'escalate_high_risk')),
    confidence       TEXT
        CHECK (confidence IS NULL OR confidence IN ('high', 'medium', 'low')),
    reason           TEXT NOT NULL,
    cited_rule       TEXT,
    checks_json      JSONB NOT NULL DEFAULT '[]'::jsonb,
    auto_resolved    BOOLEAN NOT NULL DEFAULT FALSE,
    target_entity_id TEXT,
    duration_ms      INTEGER,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_decision_audit_created
    ON decision_audit (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_decision_audit_target
    ON decision_audit (target_entity_id)
    WHERE target_entity_id IS NOT NULL;
