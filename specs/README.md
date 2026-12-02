# Specs and plans

The GitHub issue says what is wanted and why. For changes of risk tier Medium or High (see `CLAUDE.md`), a spec and a plan live in `specs/<issue number>/`, together with the completion report, and stay there after the merge. Low changes and clear bugs need neither. Keep them short, and change `PLAN.md` in the same commit when the work deviates from it; the completion report still compares with the approved version.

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

## Run time (estimated)
Agent: ... · Maintainer: ...
```

## REPORT.md

Written after the review, see "Completion report" in `CLAUDE.md`. Medium needs every section up to and including "Run time", High also "Flow as built" and "Further evidence". The estimate comes from `PLAN.md`.

```markdown
# REPORT #<issue>: <title>

Risk tier: Medium | High

## Deviations from the plan
| | Plan said | Implemented | Reason | Source | Risk |
| --- | --- | --- | --- | --- | --- |
| **DEVIATION** | ... | ... | ... | agent, reviewer or maintainer | ... |

Or the one sentence: No deviations from the plan.

## Verdict
SAFE TO MERGE | NEEDS WORK | HIGH RISK

## Summary
Three to five sentences: what works now and what does not.

## Scenario check
| Scenario | Met | Where in the diff |
| --- | --- | --- |

## Evidence
Commands, output, number of tests, known gaps.

## Changes
Changed files; dependencies added, removed or with a new version.

## Review results
| Step | Findings | Fixed | Rejected, with reason |
| --- | --- | --- | --- |

## Learnings
What was corrected in this run, and where is it kept now?

## Run time
| | Estimated | Measured |
| --- | --- | --- |
| Agent | | |
| Maintainer | | |

## Flow as built (High)
A diagram, changed nodes marked.

## Further evidence (High)
Logs, screenshots, results of AI evals compared with the last run.
```
