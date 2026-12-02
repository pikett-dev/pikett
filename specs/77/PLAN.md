# PLAN #77

Status: APPROVED

## Design

- **Rules in one place.** A small frozen class `RebootRules(runners, self_rebooting)` in `app/security/reboot.py` with `state(row, now)`, returning `waiting`, `open`, `no_runner`, `self`, `approved`, `slot_passed`, `expired`, `done` or `obsolete`. `runners` is empty without a signing key. A function in `app/security/wiring.py` builds it from the settings; the questions, the App Home and the web pages (`app.state.reboot_rules`) use it. `app/web/reboots.py` keeps only what is about pages (no Slack configured, texts, links).
- **What the message shows.** `reboot_request.slack_state` holds a hash of the rendered text and blocks. The periodic step renders every posted request that is open, or finished and asked less than 14 days ago, and updates the message when the hash differs. Rows on the log stand-in and rows the migration marked `before-022` are skipped. This covers state changes, other packages, a runner added or removed and a newly self-rebooting server without a rule per case. Other packages are now stored at once, because the retry brings the message up to date.
- **Posting attempts.** `post_attempts` and `next_post_at` are committed before the call to Slack, so a failure (or a crash) that rolls the post back still counts. Delays: 15 min, 1 h, 4 h, then 24 h.
- **Retiring.** The periodic step sets unapproved questions of self-rebooting servers to `obsolete`; the message then names the self reboot. Approved requests stay.
- **Failed job.** The server page looks up the job of the request (`action_job.reboot_request_id`) and shows `failed`, `rejected` or `expired` with its time and a link to `/ops/actions/<id>`. A success that arrives after the window still marks the request done (`app/actions/service.py` accepts an `expired` request that was approved).

## Files

- `app/migrations/022_reboot_message.sql`, `app/migrations/down/022_reboot_message.down.sql`, `app/models.py`
- `app/security/reboot.py`, `app/security/wiring.py`, `app/main.py`
- `app/notify/home.py`
- `app/web/reboots.py`, `app/web/entities.py` (only if the context needs it), `app/web/templates/entity_server.html`
- `app/actions/service.py` (late success)
- `app/i18n/locales/en.json`, `de.json`
- `tests/test_security_reboot.py`, `tests/test_web_reboot.py`, `tests/test_slack_home_mention.py`, `tests/test_action_verify.py`
- `README.md`, `docs/operating.md`, `CHANGELOG.md`

## Steps
- [x] 1. Migration with way back: three columns, finished rows marked `before-022`. (test: up, down, up; finished rows marked, open rows not; `uv run pytest tests/test_security_reboot.py`)
- [x] 2. `RebootRules`; Slack approval, message and web use it; no button and a reason for a server without runner or key. (test: press refused in Slack for such a server; button appears once the runner is configured; web tests unchanged)
- [x] 3. Remember and retry updates. (test: failed update after approval, expiry, obsolete and other packages is retried; no call when current; given up after 14 days; `before-022` rows untouched)
- [x] 4. Posting delays. (test: tries at 0, +15 min, +1 h, +4 h, +24 h only; at night nothing; older copies approve nothing; posted after an outage)
- [x] 5. Retire questions of self-rebooting servers. (test: retired with message and press text; failed update retried; approved request stays)
- [x] 6. App Home lists approvable open questions. (test: listed, linked and counted; waiting, expired, approved and no-runner ones are not; over the limit)
- [x] 7. Server page shows a failed job; late success marks done. (test: failed, rejected, expired job; running job unchanged; late success after the window)
- [x] 8. README, `docs/operating.md`, CHANGELOG.
- [x] 9. Gate, `/code-review`, `/simplify`, gate, `/code-review` on the changes, second-vendor review, security reviewer, `/security-review`, `REPORT.md`.

One commit per step 1 to 8.

## Risks
- The riskiest step is 2 with 3: a wrong rule removes the button from a server that can be rebooted, or keeps it where it must not be. The rules get a table test over all states.
- Open questions are re-rendered once after the upgrade; on a server without a runner that removes the button.
- Existing tests that expect other packages to be stored only after Slack took them, or a button for a server without a runner, change because the spec changes that behaviour. Test fixtures get a runner for their hosts; no assertion is weakened.
- Rejected: a column per rendered property (needs a new migration for the next text change) and telling Slack errors apart from timeouts (a limit that holds for both is enough).

## Evidence
The gate passes on the head of the branch; each scenario of the spec has a test; the migration runs up, down, up.

## Run time (estimated)
Agent: 1.5 to 2 h · Maintainer: about 45 min (this plan, then the whole diff)
