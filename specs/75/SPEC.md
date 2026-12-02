# SPEC #75: Keep the reboot question open until its window

Status: APPROVED
Risk tier: High

## Goal
A reboot question can be approved until the window its button names, so a team does not have to answer within 15 minutes of 08:00.

## Scenarios
- WHEN a question is posted
  - THEN its button works until the named window (the coming Sunday 04:00), and the text says so with day and time.
- WHEN an allowed user presses it before the window
  - THEN the reboot is approved for that window, as today.
- WHEN a user who is not on the allowlist presses it
  - THEN nothing changes and they are told why.
- WHEN it is pressed a second time
  - THEN they are told the reboot is already approved.
- WHEN patch reports arrive while the question is open
  - THEN no second question is posted.
- WHEN such a report names other packages
  - THEN the open message is updated with them.
- WHEN such a report says no reboot is needed
  - THEN the question is retired as obsolete.
- WHEN the window starts without an approval
  - THEN the question expires, a press is refused, nothing reboots, and the next patch report asks again for the following window.
- WHEN posting to Slack fails
  - THEN no validity starts and the tick posts it later, as today.
- WHEN a question is already open during the upgrade
  - THEN it keeps the validity it was posted with.

## Numbers
Longest validity: just under 7 days (posted on a Sunday after 04:00). One open question per server, as today. No personal data is added.

## Contracts
No new setting, no schema change, no API change. `reboot_request.expires_at` holds the named window instead of posting time plus 15 minutes.
Texts `security.reboot.asked` (en, de) change. README, `docs/operating.md` and the module docstring say that runbook and fix pull request approvals last 15 minutes and reboot questions last until their window.

## Boundaries
Always: allowlist, confirmation dialog, one use, a random token per question, nothing runs without approval.
Ask first: any way to approve a reboot outside the named window.
Never: change the 15 minutes of runbook and fix pull request approvals, or the signed job lifetime of the runner.

## Open questions
None. A reminder shortly before the window is not part of this change.
