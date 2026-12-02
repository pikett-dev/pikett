# Specs and plans

The GitHub issue says what is wanted and why. For changes of risk tier Medium or High (see `CLAUDE.md`), a spec and a plan live in `specs/<issue number>/` and stay there after the merge. Low changes and clear bugs need neither. Keep them short, and change `PLAN.md` in the same commit when the work deviates from it.

This repository is public: use placeholders, never real hosts, IDs or customer data.

## SPEC.md

```markdown
# SPEC #<issue>: <title>

Status: DRAFT | APPROVED (only a person sets APPROVED)
Risk tier: Medium | High

## Goal
What, why, for whom. One to three sentences.

## Scenarios
- WHEN <situation>
  - THEN <result>

One list item per scenario with THEN indented below it, so that the preview breaks the lines. At least one failure case per requirement.

## Numbers
Response times, data volumes, limits, privacy.

## Contracts
API, settings, database schema, ports.

## Boundaries
Always: ...
Ask first: ...
Never: ...

## Open questions
```

## PLAN.md

```markdown
# PLAN #<issue>

Status: DRAFT | APPROVED (only a person sets APPROVED)

## Files

## Steps
- [ ] Step 1 (test: ..., command: ...)

## Risks
What can break? Which step is the riskiest? What was rejected?

## Evidence
Which tests and proofs show that it is done?
```
