-- Way back for 019_silence.sql: the windows are lost, nothing else changes. Run it by hand (psql) and restart.
DROP TABLE IF EXISTS silence;
DELETE FROM schema_migration WHERE version = '019_silence.sql';
