# CLAUDE.md (Pikett)

Open-source, self-hosted incident analysis, alerting and patch management for small teams on Docker servers. Public repository under the Apache License 2.0. See README.md for what it does and CONTRIBUTING.md for the rules.

## Stack

Python 3.12+, FastAPI, pydantic-settings, SQLAlchemy async on Postgres 18, Slack Bolt (Socket Mode), uv. Versions are pinned in `pyproject.toml` / `uv.lock`. Port 8030.

## Commands

- `uv sync` install
- `uv run uvicorn app.main:create_app --factory --port 8030 --reload` run
- `uv run ruff check . && uv run ruff format --check . && uv run mypy app runner && uv run pytest` gate: a task is done only when all pass; the tests start a real Postgres with Testcontainers, so Docker must run
- `docker compose up -d` local Postgres on 5436 (compose project `pikett`)
- `dev/compose.sh up -d --build` local all-in-one stack (compose project `pikett-stack`)

## Rules

- **This repository is public.** Never write secrets, tokens, keys, passwords, real hostnames, IP addresses, Tailscale names, Slack IDs, Coolify UUIDs, company or customer names, people's names or internal ticket keys into code, tests, comments, docs or commit messages. Use placeholders (`<token>`, `app-1`, `ops-server`, `acme/api`, `alice@example.com`). Before proposing a commit, search the diff for them.
- **No project-specific code.** Several teams use Pikett. What differs goes into settings (`app/config.py`) or behind a port, never into a branch on a project name.
- **English** for code, comments, docstrings, docs and commit messages. Every text a person reads (web UI, Slack, ntfy, reports, alert summaries, runbook titles) goes into `app/i18n/locales/en.json` and `de.json` and is read through `locale.t(key)`; the `Locale` (language and time zone) is passed in from `Settings`, never read from a global. English is the source text, German stays as it is. Tests fail on a German umlaut in code, on missing keys and on different placeholders.
- **Issues.** Work is tracked in GitHub Issues of this repository, grouped by milestones (Phase 0 to Phase 6). Write issues, issue comments and pull requests in English. Issues have the sections Problem, Where, Proposal and Acceptance criteria; pull requests follow the template. Reference the issue in the commit message (`Fixes #12` when it completes the issue, `Refs #12` otherwise). No Jira or other internal ticket keys. Assign the issue to yourself when you start it, comment with the commit and the tests when it is done, and close it only through the commit reaching `main` (never by hand).
- **Migrations** are numbered SQL files in `app/migrations`, applied once at startup. Never edit a released file; add the next number. From 018 on every migration has a way back in `app/migrations/down/<name>.down.sql` (it also deletes its row in `schema_migration`; the service never applies it), and a test runs up, down, up.
- **Incident logic goes through `IncidentService`**; Slack and ntfy sit behind the ports in `app/notify/base.py`, so tests use fakes. Notification steps record that they happened and are retried by the tick.
- Alerts arrive in the Alertmanager v2 format: firing alerts carry an `endsAt` in the future, resolved ones in the past, and `0001-01-01` means no end.
- The ops service runs on its own server, never on the app server. The app server only runs Alloy, the runner, the collector and patch tools.
- The AI agent is read-only. Actions run only through the signed runbook catalog in `runner/`, after a Slack approval.
- Mask PII (emails, tokens, IBANs, JWTs) before any text goes to an LLM.
- Fetch live docs before using the Anthropic API, Slack Bolt, VictoriaLogs/Traces, Alloy, Coolify or Bitbucket APIs.
- Keep modules small; maintain modularity even for small features.
- Every container setup has its own `COMPOSE_PROJECT_NAME` / compose `name:`.
- Never deploy, publish a release, merge or push `main` or tags. Commit (Conventional Commits) on a feature branch; push it and open a pull request only after the maintainer confirms each time.
- **Releases** come from release-please (`.github/workflows/release.yml`, `release-please-config.json`). Never tag by hand.
  - What releases: `feat`, `fix`, `perf`, `revert` and `deps` commits on `main` open or update the Release PR (`chore: release X.Y.Z`). Renovate writes `fix(deps)` for Python runtime dependencies; its `chore(deps)` (images, actions, dev dependencies) and the other hidden types cause no release.
  - Agent: recommend a release when changes that matter to an operator (features, fixes, migrations, settings) are on `main` since the last tag: the version, what is in it, the upgrade steps. After a yes, move the hand-written notes from "Unreleased" in `CHANGELOG.md` into the new version section on the Release PR branch (release-please inserts its entry, headed `## [X.Y.Z](compare link) (date)`, below "Unreleased") and leave "Unreleased" empty.
  - Maintainer: pushes that commit and merges the Release PR, which creates the tag `vX.Y.Z` and the GitHub release.
  - Trap: release-please rebuilds the branch with every push to `main`, which drops the moved notes; check they are still there right before the merge.
- Reuse what exists first. Touch only what was asked for. Never weaken a test to make it pass.

## Workflow

### Risk tiers

- **High:**
  - migrations, deployment and the secret scan: `app/migrations/`, `deploy/`, `.github/workflows/`, `Dockerfile`, `.gitleaks.toml`, `.gitleaksignore`, `.pre-commit-config.yaml`
  - authentication, signatures and web security: `app/api/`, `app/inputs/`, `app/main.py`, `app/web/identity.py`, security settings in `app/config.py`
  - actions and approvals: `runner/`, `app/actions/`, `app/notify/slack.py`, `app/notify/commands.py`, `app/security/reboot.py`, `app/web/incident_actions.py`, `app/web/silences.py`
  - masking and the agent's read-only boundary: `app/agent/llm.py`, `app/agent/masking.py`, `app/agent/tools/`, `app/logmask.py`
  - any other change to authentication, authorization, signatures, masking of secrets or personal data, approvals, or what the agent can do
- **Medium:** every other change, including refactoring. A dependency change is at least Medium.
- **Low:** documentation and internal tooling. Tests take the tier of the code they cover.

An agent may raise a tier, never lower it. If in doubt, the higher tier applies.

What the maintainer reads: Low the pull request text and the test evidence; Medium also the changed tests, the deviations, the scenario check and samples of the diff; High the whole diff, changed tests first.

### Stops

The issue states the intent.

- **Low:** one stop. Say in the issue what you will change and how, and wait for approval. No files.
- **Medium and High:** write `specs/<issue>/SPEC.md`, wait for approval, then `PLAN.md`, wait again (templates in `specs/README.md`).
- **Clear bug** (cause shown, no change to API or schema): no spec and no plan. For a High bug, write the diagnosis in the issue and wait for approval before the fix.

### Review

1. The gate.
2. `/code-review`, then `/simplify`.
3. The gate again, and `/code-review` on what step 2 changed.
4. From Medium on: a review by a model from another vendor, and a separate reviewer that looks only at security.
5. High: also run `/security-review`.

Fix every finding or reject it with a reason. Rules for reviewers: `REVIEW.md`. Documentation-only changes need no `/code-review` or `/simplify`.

Add a line to `CHANGELOG.md` under "Unreleased".

### Completion report

The last phase, after the review and before the pull request.

- **Medium and High:** write `specs/<issue>/REPORT.md` (template in `specs/README.md`) and commit it on the branch.
- **Low and clear bugs** (also High bugs): no file. Deviations, verdict, test evidence and run time go into the pull request text.

Deviations from the plan come first. A deviation is a different dependency or version, data model or interface, a missing or extra function, a changed flow, or an unmet non-functional requirement, also when a reviewer caused it. Compare with the plan as approved (the commit where its status became APPROVED), not with later updates of `PLAN.md`. Without a plan, compare with the issue or the diagnosis.

Then the verdict: **SAFE TO MERGE** (the reading the tier asks for is enough), **NEEDS WORK** (open points before the merge) or **HIGH RISK** (the maintainer reads everything). It approves nothing and can only widen the reading.

When the pull request is open, the issue comment also names the verdict, the number of deviations and where the report is (Low and clear bugs: the pull request). Accepting deviations and merging stay with the maintainer.

This repository is public: evidence uses placeholders, and logs and screenshots are checked for everything the first rule under "Rules" lists before they are committed.

### Bugs

First a test that fails because of the bug, committed on its own. Then the fix, without changing that test. The gate applies to the head of the branch. Pull requests are squash-merged, so the failing-test commit is visible in the pull request, not on `main`. If no test can show the bug (documentation, deploy scripts), say so in the pull request and give other evidence.

### Learning

What a machine can check becomes a test or a hook at once. A written rule comes when the same mistake happens a second time.
