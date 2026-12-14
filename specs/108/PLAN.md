# PLAN #108

Status: APPROVED (maintainer, 2026-12-14)

## Files
- `renovate.json`
- `release-please-config.json`, `.release-please-manifest.json` (new)
- `.github/workflows/release.yml` (new), `.github/workflows/ci.yml` (`workflow_dispatch` trigger)
- `CLAUDE.md` (release rule), `CONTRIBUTING.md` (how releases follow commits), `CHANGELOG.md`
- Repository settings through `gh api` (no file)

## Steps
- [x] Branch protection and "Allow auto-merge" through `gh api` (evidence: the protection read back, in the report)
- [x] Renovate: schedule, timezone, `platformAutomerge`, automerge rule, VictoriaMetrics group, custom manager for vmalert-tool (test: `renovate-config-validator`, the regex run against `tests/test_config_files.py`)
- [x] release-please config, manifest and workflow (test: JSON schema check; the `uv.lock`, `pyproject.toml` and changelog updaters from release-please 17 run locally against our files)
- [x] Docs: release rule in `CLAUDE.md`, `CONTRIBUTING.md`, `CHANGELOG.md`
- [ ] Gate, reviews, PR (after the maintainer confirms the push)
- [ ] After the merge: "Allow GitHub Actions to create and approve pull requests" (only after the maintainer says yes), then check the first Release PR

## Risks
- Riskiest: GitHub auto-merge with too few required checks. Mitigated by the three checks bound to the GitHub Actions app (no other app can satisfy them) and strict mode.
- Release PR has no CI runs (GITHUB_TOKEN). Solved by `release.yml` dispatching `ci.yml` on the Release PR branch (`actions: write`).
- A compromised update of the release action would run with write access: `googleapis/release-please-action` is excluded from automerge.
- release-please regenerates the Release PR on every push to `main` (`always-update`, so it never falls behind under strict protection); hand-moved changelog notes on that branch are lost then and must be moved again right before the merge.
- `config:recommended` ignores `**/tests/**`; `ignorePaths` repeats the preset list without it, so the vmalert-tool pin is found (checked with a Renovate 45.35 extract and lookup run: one `renovate/victoriametrics` branch with all five images).
- Rejected: `automergeType: branch` (no PR record); a Renovate `automergeSchedule` (ignored with platform automerge); publishing images on tags (none today).

## Evidence
- `gh api .../branches/main/protection` output.
- Validator output, regex match, updater dry runs.
- Gate on the branch; CI green on the PR.
- After the merge: Renovate replaces #107 with the grouped VictoriaMetrics PR that also changes `tests/test_config_files.py`.

## Run time (estimated)
Agent: 1 h · Maintainer: 15 min (approve, push, merge, one setting)
