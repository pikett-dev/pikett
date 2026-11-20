"""The commit a `redeploy_previous` job goes back to, decided when the job is proposed.

The person who approves sees the current and the target commit, and the signed job carries both: the runner
looks them up again when it runs and refuses if they differ (someone deployed in between).
"""

import logging
from typing import Protocol

from app.agent.errors import SourceError
from app.agent.ports import Deployment
from runner.runbooks import previous_commit

log = logging.getLogger(__name__)


class DeploymentSource(Protocol):
    async def application_deployments(self, uuid: str) -> list[Deployment]:
        """The latest deployments of one application, newest first."""
        ...


async def redeploy_target(source: DeploymentSource | None, application: str) -> tuple[str, str] | None:
    """(current, previous) commits of an application, or None when they cannot be told."""
    if source is None or not application:
        return None
    try:
        deployments = await source.application_deployments(application)
    except SourceError as error:
        log.info("could not read the deployments of %s: %s", application, error)
        return None
    # The same rule as the runner's: finished, real, production deployments with a commit.
    rows = [{"commit": d.commit, "status": d.status, "pull_request_id": d.pull_request_id} for d in deployments]
    return previous_commit(rows)
