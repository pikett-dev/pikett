# REPORT #77: Reboot questions: retries, no duplicates, App Home, one set of rules

Risk tier: High

## Deviations from the plan
| | Plan said | Implemented | Reason | Source | Risk |
| --- | --- | --- | --- | --- | --- |
| **DEVIATION** | Migration 022 adds three columns | A fourth one, `retired_for_self_reboot` | Without it a later change of `SELF_REBOOTING_HOSTS` rewrote the text of old messages | reviewer | Low: the migration is not released; the way back drops it |
| **DEVIATION** | A finished question is given up 14 days after it was asked | 14 days after the window it named (after the report, if never posted) | A question posted late could lose every update of its final state | reviewer | Low: retries last up to a week longer |
| **DEVIATION** | Reachable means runner token and signing key | The catalog must also allow `reboot_scheduled` on the server | With a limited custom catalog an approval was accepted and no job could be created | reviewer | Medium: such a server loses its button; texts and docs name the runbook |
| **DEVIATION** | At most 4 copies on the first day, none of the older ones approves | Holds per posting attempt. The Slack client may repeat a call once after a dropped connection; that copy carries the same token and window | Changing the client's retries would affect every Slack call | reviewer | Low: up to two identical copies per attempt; not tried against a real workspace |
| **DEVIATION** | The server page shows no output of the failed job | The new reboot line shows none; the existing runbook list further down shows it, as for every job | Existing behaviour of the page | agent | Low |
| **DEVIATION** | A late success marks an `expired` approved request done | Any approved request that is not done yet, also `obsolete` | A newer report can retire the request before a lost job reports | agent | Low: only the runner of that server can report its job |
| **DEVIATION** | A patch report runs the periodic step | It updates and posts only the question of its own server | A slow Slack held up a report with the work for every other server | reviewer | Low: other servers wait for the next step (5 minutes) |
| **DEVIATION** | Update a stale message, then remember it | Forget the remembered state first (own commit), then send and remember | Slack can apply an edit although the call fails; going back to the earlier state then sent nothing | reviewer | Low: one more short transaction per update |
| **DEVIATION** | Reviews as step 9, one commit per step before it | Done as planned, but the maintainer's usual rule is a review before every commit that changes code. Steps were committed after their affected tests only; one older test failed in the first full run after step 8 | The plan did not point this out | maintainer | Medium for the history: some commits do not pass the full gate; the head is what counts |
| **DEVIATION** | (not planned) | Server name and package names are escaped in the Slack question | Report values could add Slack markup; the gap existed before | reviewer | Low |

## Verdict
SAFE TO MERGE

## Summary
A reboot question that Slack did not update is retried until it is current, and a failing post pauses 15 minutes, 1 hour, 4 hours and then 24 hours. Slack, the web pages and the App Home use one set of rules, so a server that nothing can reboot gets no button anywhere. Questions of newly self-rebooting servers are retired, and the server page shows a failed reboot job. One gap found by the second-vendor review exists on `main` already and is not changed here: a reboot job created shortly before the end of its window can still be started up to 15 minutes later.

## Scenario check
| Scenario | Met | Where in the diff |
| --- | --- | --- |
| Failed update is retried (approved, expired, obsolete, done, packages) | yes | `RebootQuestions._sync`, `_refresh`, `_mark_stale` |
| Current message is not sent again | yes | fingerprint check in `_sync` |
| Finished question given up after 14 days | yes, counted from the window (deviation) | `REFRESH_FOR` |
| Upgrade: finished messages left alone, open ones updated once | yes | migration 022, `UPGRADED` |
| Posting pauses, daytime only | yes | `_claim_attempt`, `POST_PAUSES` |
| Copies per day, older copies approve nothing | partly (deviation) | new token per attempt in `_post` |
| Posted after an outage without a manual step | yes | pauses repeat without a stop |
| No runner or key: no button, press refused | yes, plus the catalog (deviation) | `RebootRules`, `question`, `approve` |
| Runner added later: button appears | yes | `_sync` |
| Newly self-rebooting server: retired, reason, retried | yes | `_closes_as`, `retired_for_self_reboot` |
| App Home lists, links and counts open questions | yes | `app/notify/home.py` |
| Server page shows failed, rejected, expired job | yes | `_with_failed_job`, `entity_server.html` |
| Late success shows done | yes | `ActionService.finished` |
| Job on its way: approval shown as before | yes | `FAILED_JOB` |

## Evidence
- `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy app runner`: pass.
- `uv run pytest`: 1818 passed with a real Postgres on the last code commit of the review rounds.
- One other full run on the same commit stopped making progress and was cancelled after 11 minutes. No database session was waiting for a lock. The next full run passed, and the reboot, web, action and Slack test files passed 8 times in a row (155 tests each). The cause and the test are not known.
- Added afterwards: a test for the installed catalog (two cases) and the CHANGELOG wording; the web reboot tests passed again.
- Migration 022 runs up, down, up in a test.
- Known gaps: nothing was tried against a real Slack workspace, and the server page was checked through tests, not in a browser.

## Changes
`app/security/reboot.py`, `app/security/wiring.py`, `app/main.py`, `app/web/reboots.py`, `app/web/entities.py`, `app/web/templates/entity_server.html`, `app/notify/home.py`, `app/actions/service.py`, `app/models.py`, migration `022_reboot_message.sql` with its way back, `en.json`, `de.json`, README, `docs/operating.md`, CHANGELOG and tests. No dependency added, removed or updated.

Changed existing tests, each because behaviour or wiring changed:
- Reboot fixtures name which servers have a runner.
- The failed-update test now expects the periodic step to send new packages; before, the next report had to.
- The web test for a self-rebooting server stops the periodic step, which would now retire the question first.
- The web test for a runner that went away replaces the rules instead of the token map.
- Home tab tests pass the rules.
- A take-back test counted every migration starting with `02`; it now names the two it means.

## Review results
| Step | Findings | Fixed | Rejected, with reason |
| --- | --- | --- | --- |
| `/code-review` (first) | 8 | 8 | none |
| `/simplify` | 21 in four reports, overlapping | shared query for posted questions, shared path and time text, one rules instance, merged wrapper, a template condition, narrower posting query | `job_failed` as a state of the rules, one helper for job expiry, one state ladder for message and rules, retirement as its own status, template flags moved to Python: larger changes beyond this issue. Stop retrying on "message not found": the 14-day limit covers it. Other efficiency points: no effect at this size |
| `/code-review` (after) | 2 | 2 | none |
| Second vendor | 8 | catalog rule, lost edit answer | Job start after the window: exists on `main`, changes what runs, needs its own issue. Client retry duplicates: see deviations. A worker stalled for longer than a pause between claim and send: not realistic. App Home late after a failed edit: the retry within 5 minutes publishes it. Page shows only the newest request: a newer open question is what needs attention. Way back without an explicit transaction: as the other files, and safe to run again |
| Security reviewer | 3 notes, no vulnerability | none | Host unescaped in the daily line: comes from configuration. Lock held while Slack answers: intended, availability only. Late success by a runner: intended |
| `/security-review` | 0 | | |
| `/code-review` (last fix commit) | 4, no new correctness bug | upgrade notes name the catalog; app-level test for the catalog rule | Both exist before this branch: a catalog whose `reboot_scheduled` lacks the expected parameter, and a lapsed question of an unreachable server on its own page until the next step (at most 5 minutes) |

The test added after the last review round was not reviewed again.

## Learnings
- A test that counts migrations by prefix breaks with every new one; it now names them.

## Run time
| | Estimated | Measured |
| --- | --- | --- |
| Agent | 1.5 to 2 h | about 30 min from plan approval to this report |
| Maintainer | about 45 min | not measured yet |

## Flow as built (High)
Changed or new steps are marked with `*`.

```mermaid
flowchart TD
  R[patch report] --> P["periodic step, own server only *"]
  T[tick every 5 min] --> S[periodic step]
  P --> S
  S --> C["close: expired, or retired for self reboot *"]
  C --> Y["update every message that differs: forget state, send, remember *"]
  Y --> Q["post waiting questions by day: count attempt, pause, send *"]
  B[button in Slack or on the web] --> U["RebootRules.state must be open *"]
  U --> A[approved] --> Y
  A --> J[job for the runner at the window]
  J -->|success, also late *| D[done] --> Y
  J -->|failed, rejected, expired| W["server page says so *"]
```

## Further evidence (High)
```
$ uv run pytest -q
1818 passed in 152.53s (0:02:32)
```
No screenshots and no AI evaluation: the change does not touch the analyst.
