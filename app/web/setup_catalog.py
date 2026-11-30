"""The runbook catalog as the setup page shows it: what exists, how risky it is and where it may run."""

from dataclasses import dataclass

from app.config import Settings
from runner.catalog import Catalog


@dataclass(frozen=True)
class RunbookRow:
    id: str
    title: str
    risk: str
    servers: list[str]  # the servers with a runner on which it may run
    # None: the runbook takes no application. Else the allowed ones, "name (server)".
    applications: list[str] | None


def runbooks(catalog: Catalog | None, settings: Settings, language: str) -> list[RunbookRow]:
    if catalog is None:
        return []
    rows = []
    for book in catalog.runbooks.values():
        servers = sorted(host for host in settings.runner_tokens if book.allows_host(host))
        applications = (
            sorted(
                f"{name} ({host})" for host in servers for name in settings.runner_applications.get(host, {}).values()
            )
            if "application" in book.params
            else None
        )
        rows.append(RunbookRow(book.id, book.text("title", language), book.risk, servers, applications))
    return rows
