-- The on-call rotation moves from the environment into the database, so a swap or a new person needs no restart.
-- Existing installs are seeded once from ONCALL_PEOPLE and ONCALL_ANCHOR at startup (app/oncall_store.py); after that
-- the database is the truth.

-- The rotation, in order. A person who leaves is switched off, not deleted: old incidents keep their name.
CREATE TABLE IF NOT EXISTS oncall_person (
    id BIGSERIAL PRIMARY KEY,
    slack_user_id TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL UNIQUE,
    ntfy_topic TEXT NOT NULL, -- a secret: the topic is the password of that person's pushes
    position INTEGER NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE
);

-- One row: the Monday that starts rotation week 0, and the quiet hours of P2 incidents in the local time zone.
CREATE TABLE IF NOT EXISTS oncall_config (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    anchor DATE NOT NULL,
    quiet_from TIME,
    quiet_until TIME,
    CHECK ((quiet_from IS NULL) = (quiet_until IS NULL))
);

-- A person covers the first-line duty for a time range, whatever the rotation says (a swap, sick leave, a holiday).
CREATE TABLE IF NOT EXISTS oncall_override (
    id BIGSERIAL PRIMARY KEY,
    slack_user_id TEXT NOT NULL,
    starts_at TIMESTAMPTZ NOT NULL,
    ends_at TIMESTAMPTZ NOT NULL,
    author TEXT NOT NULL,
    created_at TIMESTAMPTZ NOT NULL,
    CHECK (ends_at > starts_at)
);
CREATE INDEX IF NOT EXISTS ix_oncall_override_ends ON oncall_override (ends_at);
