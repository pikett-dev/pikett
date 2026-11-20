-- Way back for 020_oncall.sql. The rotation then lives in ONCALL_PEOPLE and ONCALL_ANCHOR again, so put the people
-- from oncall_person into that variable before you run this (psql: SELECT name, slack_user_id, ntfy_topic FROM
-- oncall_person WHERE active ORDER BY position). Run it by hand and restart; the service never applies this folder.
DROP TABLE IF EXISTS oncall_override;
DROP TABLE IF EXISTS oncall_config;
DROP TABLE IF EXISTS oncall_person;
-- 021 added a column to oncall_person: it has to run again with 020.
DELETE FROM schema_migration WHERE version IN ('020_oncall.sql', '021_escalation.sql');
