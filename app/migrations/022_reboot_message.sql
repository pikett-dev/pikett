-- What the Slack message of a reboot question shows, and how often posting it was tried.
ALTER TABLE reboot_request
    ADD COLUMN IF NOT EXISTS slack_state TEXT, -- hash of the rendered message, to update it on any change
    -- Why the question became obsolete: the server reboots itself. The message must not follow a later setting.
    ADD COLUMN IF NOT EXISTS retired_for_self_reboot BOOLEAN NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS post_attempts INTEGER NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS next_post_at TIMESTAMPTZ; -- no further posting attempt before this

-- Messages of requests that were finished before this release are left alone.
UPDATE reboot_request SET slack_state = 'before-022' WHERE status IN ('expired', 'obsolete', 'done');
