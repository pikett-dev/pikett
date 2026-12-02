## Purpose and risk tier

<!-- What does this change for someone who runs Pikett? New settings, migrations, alerts, UI?
     Link the issue. Risk tier: Low, Medium or High (see "Risk tiers" in CLAUDE.md); if unsure, pick the higher one. -->

## Deviations from spec or plan

<!-- Compared with the approved plan, or with the issue or diagnosis when there is no plan.
     "none" if there are none. -->

## Verdict and report

<!-- Maintainers and their agents (see "Completion report" in CLAUDE.md); contributors leave this empty.
     SAFE TO MERGE, NEEDS WORK or HIGH RISK. Medium and High: link specs/<issue>/REPORT.md.
     Low and clear bugs: add the run time (estimated and measured) here. -->

## Test evidence

<!-- Command, output, number of tests. With a REPORT.md, one line and the link are enough, also under review findings. -->

## Decisions

<!-- What you chose, what you rejected, and why. -->

## Review findings

<!-- Findings of your own or an AI review, if you ran one. Severity: important or minor (see REVIEW.md). -->

| Severity | Finding | Fixed or rejected | Reason |
| --- | --- | --- | --- |

## Reading order

<!-- Which files to read first. Changed tests come first. -->

## Checklist

- [ ] `ruff check`, `ruff format --check`, `mypy app runner` and `pytest` pass locally
- [ ] Tests cover the new behaviour
- [ ] No secrets, real hostnames, IP addresses, Slack IDs or customer data, also not in tests
- [ ] No project-specific code (settings or ports instead)
- [ ] New migration is a new numbered file, no released migration edited
- [ ] `CHANGELOG.md` has a line under "Unreleased"
