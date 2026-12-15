-- Phase 7 M2: Persistent Postgres-backed UI sessions for :22085/ui control plane.
-- Enables immediate Sign-Out revocation that survives gateway restarts, plus
-- automatic invalidation when PRINCIPAL_GATEWAY_UI_PASSWORD is rotated.

CREATE TABLE IF NOT EXISTS principal_ui_sessions (
    session_hash TEXT PRIMARY KEY,
    csrf_token TEXT NOT NULL,
    pw_fingerprint TEXT NOT NULL,
    auth_method TEXT NOT NULL CHECK (auth_method IN ('password', 'ticket')),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_seen_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_principal_ui_sessions_expires
    ON principal_ui_sessions (expires_at);
