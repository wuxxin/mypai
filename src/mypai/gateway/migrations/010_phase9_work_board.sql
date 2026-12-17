-- Phase 9 M2: Principal Work Board SoT (cards, evidence packs, append-only audit events).

CREATE TABLE IF NOT EXISTS board_cards (
    id                 TEXT PRIMARY KEY,
    idempotency_key    TEXT UNIQUE,
    title              TEXT NOT NULL,
    description        TEXT NOT NULL,
    source             TEXT NOT NULL CHECK (source IN ('lifeos', 'principal')),
    lane               TEXT NOT NULL DEFAULT 'LOCAL',
    runner             TEXT NOT NULL DEFAULT 'lifeos-local',
    status             TEXT NOT NULL DEFAULT 'ideas'
                       CHECK (status IN (
                           'ideas', 'backlog', 'planning', 'planned',
                           'building', 'verifying', 'review',
                           'approved_to_ship', 'shipping', 'done', 'parked'
                       )),
    park_reason        TEXT
                       CHECK (park_reason IS NULL OR park_reason IN ('someday', 'blocked', 'paused-in-review')),
    resume_status      TEXT
                       CHECK (resume_status IS NULL OR resume_status IN ('ideas', 'backlog', 'planned', 'review')),
    priority           INT NOT NULL DEFAULT 100,
    risk_level         TEXT NOT NULL DEFAULT 'low'
                       CHECK (risk_level IN ('low', 'high')),
    repo_path          TEXT,
    plan_id            TEXT,
    plan_approved      BOOLEAN NOT NULL DEFAULT FALSE,
    worktree_path      TEXT,
    branch_name        TEXT,
    base_commit_sha    TEXT,
    build_commit_sha   TEXT,
    latest_evidence_id TEXT,
    approval_id        TEXT,
    active_dagu_run_id TEXT,
    active_dagu_dag    TEXT,
    attempt_count      INT NOT NULL DEFAULT 0,
    last_error         TEXT,
    metadata           JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    CONSTRAINT chk_lane CHECK (lane IN ('LOCAL', 'CLOUD')),
    CONSTRAINT chk_runner_lane CHECK (
        (lane = 'LOCAL' AND runner = 'lifeos-local')
        OR (lane = 'CLOUD' AND runner IN ('omp-cloud', 'agy'))
    )
);

CREATE INDEX IF NOT EXISTS idx_board_cards_dispatch
    ON board_cards (status, lane, priority DESC, created_at ASC)
    WHERE active_dagu_run_id IS NULL;

CREATE INDEX IF NOT EXISTS idx_board_cards_active
    ON board_cards (active_dagu_run_id)
    WHERE active_dagu_run_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS board_evidence_packs (
    id               TEXT PRIMARY KEY,
    card_id          TEXT NOT NULL REFERENCES board_cards(id) ON DELETE CASCADE,
    attempt_no       INT NOT NULL,
    dagu_run_id      TEXT NOT NULL,
    plan_id          TEXT NOT NULL,
    build_commit_sha TEXT,
    goal_status      TEXT NOT NULL CHECK (goal_status IN ('pass', 'partial', 'fail')),
    test_status      TEXT NOT NULL CHECK (test_status IN ('pass', 'fail', 'none')),
    artifact_dir     TEXT NOT NULL,
    summary_json     JSONB NOT NULL,
    ui_surface       JSONB,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_board_evidence_card
    ON board_evidence_packs (card_id, attempt_no DESC);

CREATE TABLE IF NOT EXISTS board_events (
    id         BIGSERIAL PRIMARY KEY,
    card_id    TEXT NOT NULL REFERENCES board_cards(id) ON DELETE CASCADE,
    actor      TEXT NOT NULL,
    event_type TEXT NOT NULL,
    payload    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_board_events_card
    ON board_events (card_id, id DESC);
