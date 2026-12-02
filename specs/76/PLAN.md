# PLAN #76

Status: APPROVED

## Files
- `app/web/reboots.py` (new): what the pages show about a server's reboot request, and the confirm routes.
- `app/web/identity.py`: `require_access` moves here from `incident_actions.py`, so both use one check.
- `app/web/templates/reboot_confirm.html` (new), `entity_server.html`, `entity.html` (notice).
- `app/web/server_facts.py`, `app/web/activity.py` (entry under what needs the reader, notice), `app/main.py` (router).
- `app/i18n/locales/en.json`, `de.json`.
- `tests/test_web_reboot.py` (new).
- `README.md`, `docs/operating.md`, `CHANGELOG.md`.

## Steps
- [x] State of the newest request of a server: waiting to be posted, open, approved, slot passed, expired, obsolete or done, self-rebooting, no runner. (test: one per state; command: `uv run pytest tests/test_web_reboot.py`)
- [x] Server page row with state, name of who approved, and the button or the reason why there is none. (test: web actions off, unknown login, not allowed, allowed)
- [x] Confirm routes: GET shows, POST approves through `ButtonActions.handle_reboot` with the stored token; redirect only to the overview or the server page. (test: success updates the Slack message; refused: GET changes nothing, wrong origin, token of another request, old token, already approved, expired, request of another server, foreign redirect target)
- [x] Overview: one entry per open posted question, linking to the confirmation page, or to the server page for a reader. (test: counted in the headline, gone after approval)
- [x] Texts, docs, CHANGELOG.
- [x] Screenshots of both pages and the confirmation at desktop width and 390 px from the local stack; UX review of them.
- [x] Added after review: no button without Slack, without the signing key or for a self-rebooting server (which `approve` now refuses too); the state stays visible when the collector failed; a quiet runner is named; the notice fades after five minutes; after a reboot an older report asks for nothing.
- [x] Gate, `/code-review`, `/simplify`, gate, `/code-review` on the changes; second-vendor review, security reviewer, `/security-review`.

## Risks
A new way to approve a reboot. It is closed unless web actions are on and goes through the same code and allowlist as Slack; the riskiest step is the POST route, so its refusals are tested first. Rejected: an approval link with the Slack token in the URL, and a button on the patch window card.

## Evidence
The gate passes; the tests cover each scenario of the spec; screenshots show the states.
