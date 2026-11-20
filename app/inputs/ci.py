"""Failed CI runs: GitHub Actions and Bitbucket build statuses.

GitHub sends `workflow_run` with `action: completed` and signs the body with `X-Hub-Signature-256`
(docs.github.com, 2026-11-20). Bitbucket sends `repo:commit_status_updated` with a `commit_status` of state
INPROGRESS, SUCCESSFUL or FAILED and signs the body with `X-Hub-Signature`, both as `sha256=<hex>`
(support.atlassian.com, 2026-11-20). A failed run opens an alert (P2) per repository and workflow, a successful run
of the same workflow closes it. GitHub names the branch, so only the branches in INPUT_CI_BRANCHES count; a Bitbucket
status does not, so every failed status counts.
"""

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any

from pydantic import SecretStr

from app.i18n import Locale
from app.incidents.schemas import AlertIn
from app.inputs import INPUT_LABEL, InputError, alert, clip, english, signature_ok

FAILED = {"failure", "timed_out", "startup_failure"}


def _labels(source: str, repo: str, workflow: str, branch: str = "") -> dict[str, str]:
    return {
        "alertname": "CiRunFailed",
        "severity": "P2",
        INPUT_LABEL: source,
        "repo": repo,
        "workflow": workflow,
        "branch": branch,
    }


class GitHubInput:
    name = "github"

    def __init__(self, secret: SecretStr, branches: Sequence[str] = (), locale: Locale | None = None) -> None:
        self._secret = secret
        self._branches = set(branches)
        self._locale = locale or english()

    def verify(self, body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> bool:
        return signature_ok(self._secret.get_secret_value(), body, headers.get("x-hub-signature-256", ""))

    def parse(self, payload: dict[str, Any], headers: Mapping[str, str], now: datetime) -> list[AlertIn]:
        if headers.get("x-github-event") != "workflow_run" or payload.get("action") != "completed":
            return []  # ping, push, a run that only started ...
        run, repository = payload.get("workflow_run"), payload.get("repository")
        if not isinstance(run, dict) or not isinstance(repository, dict):
            raise InputError("no workflow_run in the payload")
        repo, workflow, branch = clip(repository.get("full_name")), clip(run.get("name")), clip(run.get("head_branch"))
        if not repo or not workflow:
            raise InputError("the run has no repository or workflow name")
        if self._branches and branch not in self._branches:
            return []
        conclusion = clip(run.get("conclusion")).lower()
        if conclusion not in FAILED | {"success"}:
            return []  # cancelled, skipped ...: neither a failure nor a fix
        link = clip(run.get("html_url"), 500)
        summary = self._locale.t(
            "input.ci.github_summary",
            workflow=workflow,
            branch=branch or self._locale.t("input.ci.a_branch"),
            repo=repo,
        )
        annotations = {"summary": summary, "link": link}
        return [
            alert(
                _labels(self.name, repo, workflow, branch),
                annotations,
                now=now,
                firing=conclusion != "success",
                link=link,
            )
        ]


class BitbucketInput:
    name = "bitbucket"

    def __init__(self, secret: SecretStr, locale: Locale | None = None) -> None:
        self._secret = secret
        self._locale = locale or english()

    def verify(self, body: bytes, headers: Mapping[str, str], query: Mapping[str, str]) -> bool:
        return signature_ok(self._secret.get_secret_value(), body, headers.get("x-hub-signature", ""))

    def parse(self, payload: dict[str, Any], headers: Mapping[str, str], now: datetime) -> list[AlertIn]:
        if headers.get("x-event-key") not in ("repo:commit_status_updated", "repo:commit_status_created"):
            return []
        status, repository = payload.get("commit_status"), payload.get("repository")
        if not isinstance(status, dict) or not isinstance(repository, dict):
            raise InputError("no commit_status in the payload")
        state = clip(status.get("state")).upper()
        if state not in ("FAILED", "SUCCESSFUL"):
            return []  # in progress
        repo = clip(repository.get("full_name"))
        workflow = clip(status.get("name")) or clip(status.get("key"))
        if not repo or not workflow:
            raise InputError("the status has no repository or name")
        link = clip(status.get("url"), 500)
        annotations = {
            "summary": self._locale.t("input.ci.bitbucket_summary", workflow=workflow, repo=repo),
            "detail": clip(status.get("description")),
            "link": link,
        }
        return [alert(_labels(self.name, repo, workflow), annotations, now=now, firing=state == "FAILED", link=link)]
