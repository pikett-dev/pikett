# Review rules

For people and agents who review a change.

## Passes

- **Bugs:** logic, edge cases, concurrency, regressions.
- **Security:** injection, missing authorization, secrets, personal data in logs or in text sent to a model.
- **Conformance:** matches `specs/<issue>/SPEC.md` and `PLAN.md` when they exist, and the rules in `CLAUDE.md`. When reviewing a pull request with a `REPORT.md`, a deviation from the approved plan that it does not list is a finding.
- **Tests:** read changed tests first. A test that was weakened to pass is a finding.

## What counts as important

It breaks behaviour, exposes data, lets something act without approval, or breaks a rule in `CLAUDE.md`.

## Severity

**Important** as above, everything else is **minor**. Report at most five minor findings per review.

## Do not report

- The content of generated files such as `uv.lock`. Dependency changes in `pyproject.toml` are reviewed.
- Anything CI already checks (lint, format, types, tests, secret scan, image build).
- Findings that were already rejected with a reason.

## After the review

Every finding is either fixed or rejected with a reason.
