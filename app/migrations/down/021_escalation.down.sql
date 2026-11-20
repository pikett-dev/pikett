-- Way back for 021_escalation.sql: the chain steps an incident has run and the phone numbers are lost; escalated_at
-- still says whether an incident was escalated. Run it by hand (psql) and restart; the service never applies this folder.
-- It may run before or after 020_oncall.down.sql.
ALTER TABLE incident DROP COLUMN IF EXISTS escalation_step;
ALTER TABLE incident DROP COLUMN IF EXISTS escalation_from;
ALTER TABLE IF EXISTS oncall_person DROP COLUMN IF EXISTS phone;
DELETE FROM schema_migration WHERE version = '021_escalation.sql';
