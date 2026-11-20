from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import HostReport
from tests.fakes import ALICE, BOB, Clock, FakeChat, FakePager

START_OF_SERVICE = datetime(2026, 11, 1, 8, 0, tzinfo=UTC)


@pytest.fixture
def clock() -> Clock:
    return Clock(START_OF_SERVICE)


@pytest.fixture
def client(database_url, sessions, clock):
    """A fresh install: servers are configured, but no collector has reported yet."""
    settings = Settings(
        database_url=database_url,
        base_url="http://ops.test",
        oncall_people=[ALICE, BOB],
        security_hosts=["app-1", "app-2"],
        timezone="UTC",
    )
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=clock)) as client:
        client.clock = clock
        yield client


def section(page: str, heading: str) -> str:
    """The list under a heading of the start page, empty when the heading is missing."""
    start = page.find(f"<h2>{heading}</h2>")
    if start < 0:
        return ""
    end = page.find("<h2>", start + 1)
    return page[start : end if end > 0 else len(page)]


def test_a_fresh_install_lists_its_missing_reports_under_setup_and_not_under_needs_you(client) -> None:
    client.clock.advance(timedelta(days=2))  # long past the first report is due: the checks are overdue, never ran

    page = client.get("/ops").text

    setup = section(page, "Setup incomplete")
    assert "Trivy (running images)" in setup and "Patch window" in setup and "Nothing has arrived yet." in setup
    assert "Needs you" not in page  # nothing is wrong that a person has to act on
    assert "All in order." in page and "Nothing needs you now. 7 steps of the setup are still open." in page
    assert "things need you now" not in page and "One thing needs" not in page


def test_a_check_that_ran_before_and_stopped_needs_you_and_is_not_listed_as_setup(client) -> None:
    async def report() -> None:
        async with client.app.state.sessions() as session, session.begin():
            for host in ("app-1", "app-2"):
                session.add(
                    HostReport(
                        host=host, kind="patches", collected_at=START_OF_SERVICE, received_at=START_OF_SERVICE, data={}
                    )
                )

    client.portal.call(report)
    client.clock.advance(timedelta(days=2))  # the patch reports were here once and stopped

    page = client.get("/ops").text

    assert "Patch window" in section(page, "Needs you")
    assert "Patch window" not in section(page, "Setup incomplete")
    assert "Trivy (running images)" in section(page, "Setup incomplete")  # it never ran at all
    assert "One thing needs a look." in page


def test_a_real_open_alert_still_needs_you_on_a_fresh_install(client) -> None:
    alert = {"labels": {"alertname": "HostDown", "severity": "P1"}, "annotations": {"summary": "app-1 is down"}}
    assert client.post("/api/v2/alerts", json=[alert]).status_code in (200, 202)

    page = client.get("/ops").text

    assert "HostDown" in section(page, "Needs you") and "One thing needs you now." in page


def test_a_check_whose_job_ran_but_whose_server_reports_never_came_is_still_setup(client) -> None:
    from app.models import OpsRun

    async def ran() -> None:
        async with client.app.state.sessions() as session, session.begin():
            session.add(
                OpsRun(
                    name="image_updates", kind="check", started_at=START_OF_SERVICE,
                    finished_at=START_OF_SERVICE, status="ok", summary="",
                )
            )  # fmt: skip

    client.portal.call(ran)
    client.clock.advance(timedelta(days=2))

    page = client.get("/ops").text

    assert "Image updates and Coolify" in section(page, "Setup incomplete")
    assert "Image updates and Coolify" not in section(page, "Needs you")
