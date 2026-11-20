-- The escalation chain (ESCALATION): how many of its steps an incident has run, and a phone number for the call
-- channel. A person without a number is paged by push instead.
ALTER TABLE incident ADD COLUMN IF NOT EXISTS escalation_step INTEGER NOT NULL DEFAULT 0;
-- The old chain had one escalation; an incident that went through it has run step 1.
UPDATE incident SET escalation_step = 1 WHERE escalated_at IS NOT NULL AND escalation_step = 0;
ALTER TABLE oncall_person ADD COLUMN IF NOT EXISTS phone TEXT NOT NULL DEFAULT '';
