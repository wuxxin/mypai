-- 013_phase13_validity_calibration.sql: Track Principal review outcomes on
-- board_evidence_packs for Work-Board Validity Gate shadow calibration metrics.

ALTER TABLE board_evidence_packs
    ADD COLUMN IF NOT EXISTS principal_outcome TEXT
        CHECK (principal_outcome IN ('shipped', 'adjusted', 'extended', 'replanned', 'parked')),
    ADD COLUMN IF NOT EXISTS principal_decided_at TIMESTAMPTZ;

CREATE INDEX IF NOT EXISTS idx_board_evidence_packs_calibration
    ON board_evidence_packs (created_at DESC)
    WHERE validity_json IS NOT NULL;
