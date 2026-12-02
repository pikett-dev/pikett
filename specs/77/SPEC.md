# SPEC #77: Reboot questions: retries, no duplicates, App Home, one set of rules

Status: APPROVED
Risk tier: High

## Goal
A reboot question stays open for days, so what Slack, the App Home tab and the web pages show about it has to stay true. People who approve reboots should not see stale buttons or piles of copies, and no channel should accept an approval that cannot lead to a reboot.

## Scenarios

Message updates

- WHEN Slack refuses or drops the update of a question that was approved, expired, became obsolete, was done or names other packages
  - THEN the periodic step tries again until the message shows the current state.
- WHEN the message already shows the current state
  - THEN the periodic step does not call Slack for it.
- WHEN an update of a finished question still fails 14 days after the question was asked (message or channel deleted)
  - THEN it is given up and the failure stays in the log.
- WHEN the release is installed
  - THEN messages of finished questions are left alone, and messages of open questions are brought up to date once.

Posting

- WHEN posting a question fails
  - THEN the next try comes no sooner than 15 minutes later, then 1 hour, 4 hours and from then on 24 hours, always between 08:00 and 21:00.
- WHEN Slack keeps delivering the message although every call fails
  - THEN the channel gets at most 4 copies on the first day and at most one per day after that, and none of the older copies approves anything.
- WHEN Slack works again after an outage
  - THEN the question is posted with the next try, without a manual step.

Who can be approved

- WHEN a server has no ops-runner token, or no signing key is configured
  - THEN its question is posted without a button and says that it has to be rebooted by hand.
- WHEN somebody presses an older button of such a server, in Slack or on the web
  - THEN the press is refused with that reason and nothing changes.
- WHEN the runner token and the signing key are added while the question is open
  - THEN the message gets its button with the next periodic step.
- WHEN a server with an unapproved question is newly listed in `SELF_REBOOTING_HOSTS`
  - THEN the question is retired, its message says that the server reboots itself on Sunday at 05:00, and a press is refused with the same reason.
- WHEN the update of that message fails
  - THEN it is retried like any other update.

App Home

- WHEN a posted question is open and can be approved
  - THEN the App Home tab lists it under what waits for an approval, with server, window and a link to the server page, and counts it.
- WHEN a question is not posted yet, expired, approved, or cannot be approved
  - THEN it is not listed.
- WHEN more approvals wait than the tab shows
  - THEN the existing "and n more" line includes the reboot questions.

Server page

- WHEN the job of an approved reboot failed, was rejected by the runner or expired before it ran
  - THEN the server page says so, with the time and a link to the action, instead of saying that the reboot is approved.
- WHEN a job that was counted as lost reports success later
  - THEN the page shows the reboot as done.
- WHEN the job is waiting, delivered or running
  - THEN the page shows the approval as before.

## Numbers
- Retries happen in the existing periodic step; no new timer.
- One Slack call per stale message and step.
- The App Home tab keeps its limit of 10 entries per kind.
- No new personal data and nothing new goes to a model. The server page shows no output of the failed job; that stays on the action page.

## Contracts
- Migration `022_reboot_message.sql` with its way back: on `reboot_request` a column for what the message shows and columns for the posting attempts (count, time of the next try). The migration marks finished questions as up to date.
- The rules for the state of a request (open, expired, no runner, self-rebooting, approved, slot passed) live in `app/security/reboot.py` and are used by the Slack button, the message, the App Home tab and the web pages.
- No new setting, no new route, no change to the Slack app manifest.
- New texts in `en.json` and `de.json`. README, `docs/operating.md` and CHANGELOG are updated.

## Boundaries
Always: the same approval code for Slack and web; a new token for each posting attempt; a visible reason when there is no button.
Ask first: a new way to approve; a change to what runs or when; a second job for the same approval.
Never: a button for a server that nothing can reboot; an approval carried over to another window; runbook or fix pull request approvals changed by this work.

## Open questions
None. Decided: a server without a runner gets its question without a button; an approval of a server newly listed as self-rebooting stays; a failing post is tried again after 15 minutes, 1 hour, 4 hours and then every 24 hours, without a final stop.
