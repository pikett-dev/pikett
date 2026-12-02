# SPEC #76: Approve a pending reboot on the web pages

Status: APPROVED
Risk tier: High

## Goal
A person who may approve in Slack can also approve an open reboot question on the web, from the overview and the server page, so a pending reboot can be handled where it is seen.

## Scenarios
- WHEN a posted question is open
  - THEN the overview lists it under what needs the reader, with server, window and packages, and the server page shows the same with a button.
- WHEN a person who may act presses the button
  - THEN a confirmation page names server, window (date and relative time), packages and their login, says that the server is briefly unreachable and that an approval cannot be withdrawn, and nothing changes yet.
- WHEN they confirm
  - THEN the request is approved for that window with their Slack id, the Slack message updates as after a press in Slack, and they return to the page they came from with a notice.
- WHEN somebody else approved in the meantime, the question expired, or the confirmation page is older than 15 minutes
  - THEN the press is refused, the reason is shown (with the name of who approved) and nothing changes.
- WHEN web actions are off, the visitor is unknown or not on the allowlist, or the request comes from another origin
  - THEN there is no button, the reason is shown as on the incident page, and a direct call is refused.
- WHEN the question is not posted yet (it waits for the daytime)
  - THEN the pages say when it comes and offer no button.
- WHEN the server has no ops-runner
  - THEN the pages say that an approval would have no effect and offer no button.
- WHEN the question is approved
  - THEN the server page names who, when and the window.
- WHEN an approved window passed without a reboot, or the question expired
  - THEN the server page says so.
- WHEN a server reboots itself (`SELF_REBOOTING_HOSTS`)
  - THEN the page says when and offers no button.

## Numbers
One more query per page view. No JavaScript needed. Usable at 390 px width. The confirmation token lasts 15 minutes, as for the other web buttons; the question itself stays open until its window. No new personal data: the name shown for an approval is the one the incident page already shows.

## Contracts
No migration, no new setting. New routes: GET and POST `/servers/<name>/reboot/<id>` behind the checks of the incident buttons (`WEB_ACTIONS`, identity, allowlist, own origin, CSRF token bound to this request). The Slack token of the question stays on the server and never appears in a URL or page. The redirect after a press goes to the overview or the server page, nothing else.
New texts in `en.json` and `de.json`. README, `docs/operating.md` ("Buttons on the incident page") and CHANGELOG are updated.

## Boundaries
Always: the same approval code as the Slack button; two steps; a visible reason instead of a disabled button.
Ask first: any way to approve without a posted question, or for another time than the named window.
Never: approval by a GET request; a button for a person who would be refused; a change to what runs or when.

## Open questions
None. Decided: withdrawing an approval is not part of this change and the confirmation page says so; installations without Slack get no web button; the patch window card gets no button of its own.
