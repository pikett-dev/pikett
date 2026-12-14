# REPORT #108: Automatic dependency updates and releases

Risk tier: High

## Deviations from the plan
The spec and plan were approved after the build (same day), so this compares with the issue.

| | Issue said | Implemented | Reason | Source | Risk |
| --- | --- | --- | --- | --- | --- |
| **DEVIATION** | Automerge minor, patch, digest and pin | The same, but `googleapis/release-please-action` is excluded | It is the only action with write access (tags, releases); a compromised update would run unreviewed with it | reviewer (security) | Low: one manual PR now and then |
| **DEVIATION** | Renovate config only | `ignorePaths` repeats the `config:recommended` list without `**/tests/**` | The preset ignores `tests/`, so the vmalert-tool manager never matched (shown with a Renovate 45.35 extract run) | reviewer (second opinion) | Low: a later change of the preset list is not inherited |
| **DEVIATION** | New release workflow | `ci.yml` also runs on `workflow_dispatch`, started by `release.yml` on the Release PR; `concurrency` added to `ci.yml` | Pushes with `GITHUB_TOKEN` start no workflow, so the required checks would never run on the Release PR | agent, reviewer | Low |
| **DEVIATION** | `chore(deps)` causes no release | As stated, but Renovate writes `fix(deps)` for the Python runtime dependencies in `pyproject.toml`, and those do open a Release PR | Renovate preset `:semanticPrefixFixDepsChoreOthers` (in Renovate 45.35: `matchDepTypes: [project.dependencies, project.optional-dependencies]`, `matchManagers: [pep621, poetry]` → `fix`); runtime libraries ship in the image | reviewer (second opinion) | Low: a Release PR only collects, the maintainer decides when to merge |
| **DEVIATION** | Branch protection | `enforce_admins` is off | The maintainer can still merge as admin if a check is stuck | agent | Low |

## Verdict
NEEDS WORK: release-please cannot open its Release PR until "Allow GitHub Actions to create and approve pull requests" is switched on (waiting for the maintainer). Everything else is ready.

## Summary
`main` is protected: the three CI checks of GitHub Actions must pass on an up-to-date branch, with no force pushes and no deletion. Renovate automerges green minor, patch, digest and pin updates on Monday mornings (Europe/Vienna) after 3 days, groups the five VictoriaMetrics images (vmalert-tool included) and leaves majors manual. release-please keeps a Release PR from v0.9.3 on. PR #107 failed for a real reason: vmalert moved without vmalert-tool; after the merge Renovate replaces it with the grouped PR.

## Scenario check
| Scenario | Met | Where in the diff |
| --- | --- | --- |
| Green minor/patch/digest/pin PR merges by itself | yes (config; live after merge) | `renovate.json` automerge rule, branch protection |
| Red or missing check blocks the merge | yes | branch protection, strict, app-bound checks |
| Majors and release action stay manual | yes | `renovate.json` (no automerge rule for major; release action rule) |
| VictoriaMetrics in one PR incl. vmalert-tool | yes (Renovate lookup: one `renovate/victoriametrics` branch with 5 images, vmalert-tool v1.154.0 → v1.158.0) | `renovate.json` group, custom manager, `ignorePaths` |
| vmalert without matching vmalert-tool fails | yes (unchanged test) | `tests/test_config_files.py` |
| Schedule Monday 00:00-06:00 Vienna | yes | `renovate.json` |
| `feat`/`fix` opens the Release PR with version bumps | yes (updaters run locally) | `release-please-config.json`, `release.yml` |
| Only hidden types: no Release PR | yes (release-please skips an empty changelog) | `changelog-sections` |
| Merge of Release PR tags `vX.Y.Z` | yes (config; live after merge) | `include-component-in-tag: false` |
| Force push / delete of `main` refused | yes | branch protection |

## Evidence
- Branch protection read back with `gh api repos/<owner>/<repo>/branches/main/protection`: checks `lint, types, tests`, `docker build`, `secret scan (gitleaks)` (GitHub Actions app), `strict: true`, `allow_force_pushes: false`, `allow_deletions: false`, no required reviews, `enforce_admins: false`. Repository `allow_auto_merge: true`.
- `renovate-config-validator`: valid. Renovate 45.35.0 `--dry-run=extract` before the fix: no `tests/test_config_files.py`; after: one regex dependency `victoriametrics/vmalert-tool v1.154.0`. `--dry-run=lookup`: one branch `renovate/victoriametrics` with victoria-logs, victoria-metrics, victoria-traces, vmalert and vmalert-tool.
- release-please 17.12 updaters run locally against our files: `pyproject.toml` and `uv.lock` change exactly one line each (0.9.3 → 0.9.4); the changelog entry lands below "Unreleased". Config checked against the release-please JSON schema. Workflows checked with actionlint.
- New `tests/test_release_config.py` (no Docker): Renovate finds exactly one vmalert-tool pin and `ignorePaths` does not drop `tests/`; the release-please manifest, `pyproject.toml` and `uv.lock` have the same version. Fails when `**/tests/**` is put back into `ignorePaths` (checked).
- Gate: ruff, ruff format, mypy, pytest (1900 passed before the new test; the full gate runs once more before the PR).
- Not proven before the merge: the first Release PR and its dispatched CI run, and the first automerge. Check them after the merge.

## Changes
`renovate.json`, `release-please-config.json` (new), `.release-please-manifest.json` (new), `.github/workflows/release.yml` (new), `.github/workflows/ci.yml`, `CLAUDE.md`, `CONTRIBUTING.md`, `CHANGELOG.md`, `specs/108/`. New action: `googleapis/release-please-action` v5.0.3, pinned by SHA. No Python dependency changes.

## Review results
| Step | Findings | Fixed | Rejected, with reason |
| --- | --- | --- | --- |
| /code-review | 8 | Release PR without CI (dispatch), notes lost on regeneration (documented) | dep updates never release (ordered so), automerge of actions (ordered; release action excluded), changelog insertion and jsonpath (verified locally), security PRs wait (Renovate's vulnerability PRs skip schedule and release age by default) |
| /simplify | 4 angles | `include-v-in-tag`, `changelog-path` and the action's default inputs removed, workflow comment shortened, `ci.yml` concurrency | `ignorePaths` "duplicate" (false: it drops `**/tests/**`), drop `always-update`, `rebaseWhen: conflicted` (breaks strict up-to-date), move the pin to a Dockerfile under `deploy/` (left as follow-up) |
| Second opinion (other vendor) | 1 blocker, 5 should-fix | blocker `ignorePaths`, dispatch on update, `always-update`, `fix(deps)` documented | separate major/minor split (vmalert and vmalert-tool always share the update type) |
| Security | 0 blockers, 5 should-fix | release action out of automerge | dep commits visible in changelog (would make them release, against the order); `minimumReleaseAgeBehaviour` (default already `timestamp-required`); Actions PR setting and App token (maintainer decision) |
| /code-review on the review fixes | 0 | | |
| review (KI-Code prüfen) | 2 blockers, 4 should-fix, 4 nits | `fix(deps)` proven from the preset source, config test added, Decisions I made, release rule split into points with the heading format, CI cost in SPEC Numbers | SPEC/PLAN not approved and live settings (waiting for the maintainer; the settings were part of the order); `Fixes #108` kept in the last commit (the order asks for it; the Actions setting is a repository setting, not code) |

## Decisions I made
- Renovate schedule as cron `* 0-5 * * 1` instead of the text form "before 6am on Monday": Renovate deprecated the text syntax.
- `platformAutomerge: true` written out although it is the default: the issue names it.
- `include-component-in-tag: false`, title pattern `chore: release ${version}`: keeps the tag `vX.Y.Z` and the release commit title of earlier releases.
- `bootstrap-sha` = the 0.9.3 release commit: there are no GitHub releases yet, only tags; release-please ignores it after the first release.
- `bump-minor-pre-major: true`: a breaking change in 0.x raises the minor version, as the changelog promises.
- `always-update: true`: the Release PR stays on the latest `main` under strict protection; the price is one CI run per push to `main`.
- `docs` hidden in `changelog-sections`: a docs-only change does not open a Release PR.
- Release action v5.0.3 (latest), pinned by commit SHA like the other actions.
- `enforce_admins: false`: the maintainer can merge as admin if a check is stuck.
- Required checks bound to the GitHub Actions app (id 15368), so no other app can report them.
- CI on the Release PR through `workflow_dispatch` instead of a token secret: no new secret.
- Tests for the config in a new file `tests/test_release_config.py`, so `test_config_files.py` keeps its Docker-based scope.

## Learnings
`config:recommended` ignores `**/tests/**`: a custom manager for a file under `tests/` needs `ignorePaths` without it. Kept in the description of the custom manager rule and in this report.

## Run time
| | Estimated | Measured |
| --- | --- | --- |
| Agent | 1 h | about 1 h (until this report) |
| Maintainer | 15 min | open |

## Flow as built (High)
```
push to main ──► ci.yml (3 required checks)
             └─► release.yml ─► release-please ─► Release PR (chore: release X.Y.Z)
                                              └─► gh workflow run ci.yml --ref <release branch>  [new]
merge Release PR ──► release.yml ─► tag vX.Y.Z + GitHub release
Renovate (Mon 00-06 Vienna) ─► PR ─► GitHub auto-merge [new] ─► waits for the 3 checks (branch protection [new])
```

## Further evidence (High)
No AI evals apply. Renovate extract and lookup logs were checked locally and are not committed (they contain no project data beyond the public dependency list).
