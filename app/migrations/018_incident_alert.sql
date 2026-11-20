-- An incident holds several alerts: the alert that opened it (the lead, still copied into `incident` so every
-- reader of that table keeps working) and the related alerts that joined it (app/incidents/grouping.py).
CREATE TABLE IF NOT EXISTS incident_alert (
    id BIGSERIAL PRIMARY KEY,
    incident_id BIGINT NOT NULL REFERENCES incident (id) ON DELETE CASCADE,
    fingerprint TEXT NOT NULL,
    alertname TEXT NOT NULL,
    severity TEXT NOT NULL CHECK (severity IN ('P1', 'P2', 'P3')),
    status TEXT NOT NULL CHECK (status IN ('open', 'resolved')),
    labels JSONB NOT NULL,
    annotations JSONB NOT NULL,
    absorbed BOOLEAN NOT NULL DEFAULT FALSE, -- joined because a suppression rule says the lead absorbs it
    started_at TIMESTAMPTZ NOT NULL,
    last_seen_at TIMESTAMPTZ NOT NULL,
    resolved_at TIMESTAMPTZ,
    UNIQUE (incident_id, fingerprint)
);

-- One open alert per fingerprint, like the open incident before it.
CREATE UNIQUE INDEX IF NOT EXISTS ux_incident_alert_open_fingerprint ON incident_alert (fingerprint) WHERE status = 'open';
CREATE INDEX IF NOT EXISTS ix_incident_alert_incident ON incident_alert (incident_id);

-- Every existing incident has exactly one alert: its own.
INSERT INTO incident_alert (
    incident_id, fingerprint, alertname, severity, status, labels, annotations, started_at, last_seen_at, resolved_at
)
SELECT id, fingerprint, COALESCE(NULLIF(labels ->> 'alertname', ''), title), severity, status, labels, annotations,
       started_at, last_seen_at, resolved_at
FROM incident
ON CONFLICT DO NOTHING;
