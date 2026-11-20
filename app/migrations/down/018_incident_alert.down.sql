-- Way back for 018_incident_alert.sql: the incidents keep their lead alert in their own row, so only the grouping is
-- lost. Run it by hand (psql) and restart; the service never applies this folder.
DROP TABLE IF EXISTS incident_alert;
DELETE FROM schema_migration WHERE version = '018_incident_alert.sql';
