-- Way back for 022_reboot_message.sql: what the messages show and the count of posting attempts are lost; the requests
-- and approvals stay. Run it by hand (psql) and restart; the service never applies this folder.
ALTER TABLE reboot_request
    DROP COLUMN IF EXISTS slack_state,
    DROP COLUMN IF EXISTS retired_for_self_reboot,
    DROP COLUMN IF EXISTS post_attempts,
    DROP COLUMN IF EXISTS next_post_at;
DELETE FROM schema_migration WHERE version = '022_reboot_message.sql';
