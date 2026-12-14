# SPEC #108: Automatic dependency updates and releases

Status: APPROVED (maintainer, 2026-12-14)
Risk tier: High (`.github/workflows/`, branch protection)

## Goal
Green minor, patch, digest and pin updates from Renovate merge without the maintainer. Releases come from a Release PR that release-please keeps up to date. A merge into `main` needs the three CI checks to pass. The maintainer keeps only the major updates and the release merges.

## Scenarios
- WHEN Renovate opens a minor, patch, digest or pin PR and the three required checks pass
  - THEN GitHub auto-merge merges it, once the 3-day `minimumReleaseAge` is over (where the registry gives a release date)
- WHEN a required check of such a PR fails or has not run yet
  - THEN nothing merges, and the PR stays open for the maintainer
- WHEN Renovate finds a major update (other than the ones disabled today), or any update of `googleapis/release-please-action` (the only action with write access)
  - THEN it opens a PR without automerge
- WHEN VictoriaMetrics publishes new versions of several of its images
  - THEN one PR moves all of them, including the vmalert-tool pin in `tests/test_config_files.py`
- WHEN vmalert moves but vmalert-tool has no matching release yet
  - THEN `test_vmalert_tool_has_the_version_of_vmalert` fails, and the PR does not merge
- WHEN it is not Monday between 00:00 and 06:00 Europe/Vienna
  - THEN Renovate opens no new update branches (the dependency dashboard and vulnerability alerts still work)
- WHEN a `feat` or `fix` commit lands on `main`
  - THEN release-please opens or updates the Release PR `chore: release X.Y.Z` with the changelog entry and the version in `pyproject.toml` and `uv.lock`, and starts `ci.yml` on it (`workflow_dispatch`), so the required checks run
- WHEN only `chore(deps)` (images, actions, dev dependencies), `docs`, `test`, `ci` or `refactor` commits landed since the last release
  - THEN no Release PR is opened
- WHEN the maintainer merges the Release PR
  - THEN the tag `vX.Y.Z` and a GitHub release are created
- WHEN someone pushes a branch with red checks, force-pushes `main` or tries to delete it
  - THEN GitHub refuses

## Numbers
- Release cadence: driven by commits, at most one open Release PR.
- Renovate: one schedule window per week (6 h), `minimumReleaseAge` 3 days (unchanged).
- CI: every push to `main` also runs `ci.yml` once on the open Release PR (about 3 minutes; `concurrency` cancels a superseded run). On a Monday with five automerges that is five extra runs.

## Contracts
- `renovate.json`: `timezone`, `schedule`, `platformAutomerge`, one custom manager, two new package rules. The existing rules stay unchanged.
- `release-please-config.json`, `.release-please-manifest.json` (`0.9.3`), `.github/workflows/release.yml`.
- Repository settings: branch protection on `main` (required checks `lint, types, tests`, `docker build`, `secret scan (gitleaks)` from GitHub Actions; strict; no force pushes; no deletions; no required reviews; admins may bypass), "Allow auto-merge" on.
- Tags stay `vX.Y.Z`, release commits stay `chore: release X.Y.Z`.

## Boundaries
Always: actions pinned by commit SHA; least workflow permissions.
Ask first: anything that loosens repository permissions (for example letting GitHub Actions create pull requests), image publishing, a token with write access stored as a secret.
Never: publish a container image, merge Renovate PRs by hand from an agent, push `main` or tags.

## Open questions
- release-please needs "Allow GitHub Actions to create and approve pull requests" (now off). The setting also lets a workflow approve pull requests; harmless while no review is required, but it would matter if required reviews come later. A GitHub App token instead would avoid it (needs a secret).
- Pushes made with `GITHUB_TOKEN` start no workflow. `release.yml` therefore starts `ci.yml` through `workflow_dispatch` (the documented exception) on the Release PR branch.
