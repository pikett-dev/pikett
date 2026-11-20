-- The escalation chain (ESCALATION): how many of its steps an incident has run, when the first page went out (the
-- chain counts from there, not from the start of the incident: a P1 that waited in a maintenance window must not be
-- escalated the moment it is first paged), and a phone number for the call channel. A person without a number is
-- paged by push instead.
ALTER TABLE incident ADD COLUMN IF NOT EXISTS escalation_step INTEGER NOT NULL DEFAULT 0;
ALTER TABLE incident ADD COLUMN IF NOT EXISTS escalation_from TIMESTAMPTZ;
-- Step 1 is the first page, step 2 the old second-person escalation. Incidents that were paged or escalated before
-- the upgrade are where the chain would have them.
UPDATE incident SET escalation_step = CASE WHEN escalated_at IS NOT NULL THEN 2 WHEN paged_at IS NOT NULL THEN 1 ELSE 0 END
WHERE escalation_step = 0;
ALTER TABLE oncall_person ADD COLUMN IF NOT EXISTS phone TEXT NOT NULL DEFAULT '';
