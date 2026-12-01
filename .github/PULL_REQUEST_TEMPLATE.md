## Purpose and risk tier

<!-- What does this change for someone who runs Pikett? New settings, migrations, alerts, UI?
     Link the issue. Risk tier: Low, Medium or High (see "Risk tiers" in CLAUDE.md); if unsure, pick the higher one. -->

## Test evidence

<!-- Command, output, number of tests. -->

## Decisions

<!-- What you chose, what you rejected, and why. -->

## Deviations from spec or plan

<!-- "none" if there are none or there is no spec. -->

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
