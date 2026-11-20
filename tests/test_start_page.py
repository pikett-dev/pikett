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


def _row(**fields):
    from app.security import overview

    values = {"label": "X", "state": overview.WARN, "last_run": None, "cadence": "", "lines": ["x"], "jobs": []}
    return overview.CheckRow(**{**values, **fields})


def test_only_a_check_that_waits_for_data_and_asks_for_no_action_is_a_setup_gap() -> None:
    from app.security import overview
    from app.web.activity import is_setup_gap

    assert is_setup_gap(_row(awaiting_data=True))
    assert is_setup_gap(_row(awaiting_data=True, state=overview.OVERDUE))
    # An event-driven check (nothing to wait for), like the reboot questions: a warning is a real one.
    assert not is_setup_gap(_row(last_run=None))
    # The fallback card for runners that could not be read is a warning, not a setup step.
    assert not is_setup_gap(_row(name="RunnerHeartbeat"))
    # A line that asks a person to act (a pending reboot, a newer image) is never a setup step.
    assert not is_setup_gap(_row(awaiting_data=True, action_needed=True))
    # A check that ran and has a problem is not setup either.
    assert not is_setup_gap(_row(awaiting_data=True, state=overview.PROBLEM))


def test_one_open_setup_step_reads_in_the_singular(client) -> None:
    from app.web.activity import _hero
    from tests.fakes import EN

    assert _hero(EN, [], 0, 1)[2] == "Nothing needs you now. One step of the setup is still open."
    assert _hero(EN, [], 0, 3)[2] == "Nothing needs you now. 3 steps of the setup are still open."
