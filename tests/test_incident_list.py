import re
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.models import Incident
from app.web.incident_list import PAGE_SIZE, SERVICE_LABELS, first_label
from tests.fakes import ALICE, BOB, START, Clock, FakeChat, FakePager

NOW = datetime.now(UTC)


@pytest.fixture
def client(database_url, sessions):
    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        yield client


def add(client, count=1, **fields) -> None:
    async def run() -> None:
        async with client.app.state.sessions() as session, session.begin():
            for n in range(count):
                values = {
                    "fingerprint": f"fp-{fields.get('title', 'x')}-{n}-{id(fields)}",
                    "title": "DiskAlmostFull",
                    "severity": "P2",
                    "status": "open",
                    "labels": {"alertname": "DiskAlmostFull"},
                    "annotations": {},
                    "started_at": NOW - timedelta(hours=1, seconds=n),
                    "last_seen_at": NOW,
                    "last_notified_at": NOW,
                    **fields,
                }
                session.add(Incident(**values))

    client.portal.call(run)


def rows(page: str) -> list[str]:
    return re.findall(r'<a href="/incidents/\d+">([^<]+)</a>', page)


def test_the_list_shows_duration_host_service_and_the_acknowledge_state(client) -> None:
    add(
        client,
        title="HighErrorRate",
        fingerprint="a",
        labels={"alertname": "HighErrorRate", "host": "app-1", "service.name": "acme-api"},
        acked_by="U_ALICE",
        acked_at=NOW,
    )
    add(
        client,
        title="DiskAlmostFull",
        fingerprint="b",
        status="resolved",
        started_at=NOW - timedelta(hours=3),
        resolved_at=NOW - timedelta(hours=2, minutes=30),
    )
    add(client, title="HostDown", fingerprint="c", labels={"alertname": "HostDown"})

    page = client.get("/incidents").text

    assert "app-1 · acme-api" in page
    assert "taken over by Alice" in page and "U_ALICE" not in page
    assert "not taken over yet" in page  # HostDown is open and nobody took it
    assert "30 min 0 s" in page  # the resolved one ran for 30 minutes
    assert "(ongoing)" in page  # open incidents are still running
    assert page.count("taken over") == 2  # the resolved incident shows no acknowledge state


def test_the_open_filter_lists_only_open_incidents_and_an_unknown_filter_lists_all(client) -> None:
    add(client, title="StillOpen", fingerprint="o")
    add(client, title="Done", fingerprint="d", status="resolved", resolved_at=NOW)

    assert rows(client.get("/incidents?state=open").text) == ["StillOpen"]
    assert sorted(rows(client.get("/incidents").text)) == ["Done", "StillOpen"]
    assert sorted(rows(client.get("/incidents?state=bogus").text)) == ["Done", "StillOpen"]


def test_the_open_filter_says_so_when_nothing_is_open(client) -> None:
    add(client, title="Done", fingerprint="d", status="resolved", resolved_at=NOW)

    assert "No open alerts." in client.get("/incidents?state=open").text


def test_more_than_one_page_of_incidents_can_be_paged_through(client) -> None:
    add(client, count=PAGE_SIZE + 5, title="Many")

    first = client.get("/incidents").text
    second = client.get("/incidents?page=2").text

    assert len(rows(first)) == PAGE_SIZE and len(rows(second)) == 5
    assert 'rel="next" href="/incidents?page=2"' in first and 'rel="prev"' not in first
    assert 'rel="prev" href="/incidents?page=1"' in second and 'rel="next"' not in second
    assert set(re.findall(r'href="/incidents/(\d+)"', first)).isdisjoint(re.findall(r'href="/incidents/(\d+)"', second))


def test_the_filter_is_kept_while_paging_and_a_page_beyond_the_end_is_empty_but_works(client) -> None:
    add(client, count=PAGE_SIZE + 1, title="Many")

    assert 'href="/incidents?state=open&amp;page=2"' in client.get("/incidents?state=open").text
    beyond = client.get("/incidents?page=9")
    assert beyond.status_code == 200 and rows(beyond.text) == []


@pytest.mark.parametrize("page", ["0", "-1", "abc", "100000"])
def test_a_bad_page_number_is_refused(client, page) -> None:
    assert client.get(f"/incidents?page={page}").status_code == 422


def test_host_and_service_come_from_the_first_label_that_is_set() -> None:
    assert first_label({"instance": "node-1", "host": ""}, ("host", "instance")) == "node-1"
    assert first_label({}, ("host",)) == ""
    # A scrape job (`job="node"`) names a collector, not the service that is affected.
    assert first_label({"job": "node"}, SERVICE_LABELS) == ""
