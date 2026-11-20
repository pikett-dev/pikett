-- Maintenance windows: while one is active, alerts whose labels match all of its matchers are held back (no thread, no
-- page, no reminder). `source` says who made it: 'user', or 'auto:<what>' for the windows Pikett opens itself while it
-- reboots or patches a server or while Coolify deploys (app/incidents/silences.py).
CREATE TABLE IF NOT EXISTS silence (
    id BIGSERIAL PRIMARY KEY,
    matchers JSONB NOT NULL,
    starts_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ NOT NULL,
    author TEXT NOT NULL,
    comment TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'user',
    created_at TIMESTAMPTZ NOT NULL,
    CHECK (ends_at >= starts_at)
);
CREATE INDEX IF NOT EXISTS ix_silence_ends_at ON silence (ends_at DESC);
CREATE INDEX IF NOT EXISTS ix_silence_source ON silence (source);
