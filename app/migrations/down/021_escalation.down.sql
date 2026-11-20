-- Way back for 021_escalation.sql: the chain steps an incident has run and the phone numbers are lost; escalated_at
-- still says whether an incident was escalated. Run it by hand (psql) and restart; the service never applies this folder.
ALTER TABLE incident DROP COLUMN IF EXISTS escalation_step;
ALTER TABLE oncall_person DROP COLUMN IF EXISTS phone;
DELETE FROM schema_migration WHERE version = '021_escalation.sql';
