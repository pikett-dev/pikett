# ruff: noqa: S105, S106  (the tokens here are made up)
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.fakes import ALICE, BOB, START, Clock, FakeChat, FakePager
from tests.test_api import ALERT

PLACED = {**ALERT, "labels": {**ALERT["labels"], "host": "app-1", "service.name": "core"}}


@pytest.fixture
def client(database_url, sessions):
    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        assert client.post("/api/v2/alerts", json=[PLACED]).status_code in (200, 202)
        yield client


def test_a_server_page_lists_its_open_incident_and_an_unknown_server_is_empty(client) -> None:
    page = client.get("/servers/app-1").text
    empty = client.get("/servers/never-seen").text

    assert 'href="/incidents/1"' in page and "Urgent incident open" in page
    assert "No open incidents" in empty and "Nothing is open." in empty


def test_a_service_page_reads_the_service_labels(client) -> None:
    assert 'href="/incidents/1"' in client.get("/services/core").text
    assert 'href="/incidents/1"' not in client.get("/services/other").text


def test_the_incident_page_links_to_the_server_and_service_pages(client) -> None:
    page = client.get("/incidents/1").text

    assert 'href="/servers/app-1"' in page and 'href="/services/core"' in page


def test_the_setup_page_lists_the_steps_and_never_a_secret(database_url, sessions) -> None:
    settings = Settings(
        database_url=database_url, oncall_people=[ALICE], alert_token="a-secret-token-that-is-long-enough-123"
    )
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        page = client.get("/setup").text

    assert "app_mentions:read" in page and "app_mention" in page
    assert "a-secret-token" not in page
    assert page.count("Done") >= 2  # the alert token and the on-call people


def test_a_service_name_with_a_slash_has_a_page(database_url, sessions) -> None:
    alert = {**PLACED, "labels": {**PLACED["labels"], "service.name": "acme/api"}}
    settings = Settings(database_url=database_url, oncall_people=[ALICE, BOB])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        client.post("/api/v2/alerts", json=[alert])
        assert 'href="/incidents/1"' in client.get("/services/acme/api").text
