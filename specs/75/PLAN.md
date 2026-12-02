# PLAN #75

Status: APPROVED

## Files
- `app/security/reboot.py`: validity, expiry, update of the open message, module docstring.
- `app/i18n/locales/en.json`, `de.json`: `security.reboot.asked`.
- `tests/test_security_reboot.py`
- `README.md` (patch window, approvals), `CHANGELOG.md` (Unreleased).
- `docs/operating.md` has no text about the reboot validity, so it stays (the spec named it).

## Steps
- [x] Posting sets `expires_at` to the named window; `VALID_FOR` goes. The text says that approval is open until then. (test: button works hours and days later, until the window; command: `uv run pytest tests/test_security_reboot.py`)
- [x] A question expires when its window starts; the next patch report asks for the following one. (test: press at and after the window is refused, nothing is due)
- [x] A report with other packages updates the reason of an open question and its Slack message, without a new post. (test: one message, new packages, same button value; failure case: Slack update fails, the question stays usable)
- [x] Added after review: the report locks the open row; message updates run under that lock and new packages are stored only when Slack took them; each posting attempt gets a new token and a row without a message cannot be approved; a failed posting attempt is rolled back as a whole.
- [x] Tests for the old 15 minutes are replaced by the ones above, because the spec changes that behaviour.
- [x] README and CHANGELOG.
- [x] Gate, `/code-review`, `/simplify`, gate, `/code-review` on the changes; second-vendor review, security reviewer, `/security-review`.

## Risks
A button stays usable for up to 7 days. It is limited by the allowlist, one use, the token and the fixed window. The riskiest step is the expiry: a question that never expires would block later ones, so the expiry at the window gets its own test. Rejected: a setting for the validity (nobody asked for another value) and re-posting the question daily (noise).

## Evidence
The gate passes on the head of the branch; the new tests cover each scenario of the spec.
