import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.rules import RuleInfo, VmalertRules
from tests.fakes import ALICE, BOB, START, Clock, FakeChat, FakePager
from tests.test_api import ALERT

QUERY = 'up{job="app"} == 0\nand on() vector(1)\n'
GROUPS = {
    "status": "success",
    "data": {
        "groups": [
            {
                "name": "recording",
                "rules": [{"name": "AppServerSilent", "query": "x", "type": "recording"}],  # not an alert
            },
            {"name": "hosts", "rules": [{"name": "AppServerSilent", "query": QUERY, "type": "alerting"}]},
        ]
    },
}


def source(handler) -> VmalertRules:
    return VmalertRules(httpx.AsyncClient(transport=httpx.MockTransport(handler)), "http://vmalert:8880/")


async def test_the_rule_is_found_by_name_with_its_group_and_expression() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(200, json=GROUPS)

    rule = await source(handler).find("AppServerSilent")

    assert rule == RuleInfo("AppServerSilent", "hosts", QUERY.strip())  # the recording rule of that name is skipped
    assert seen == ["http://vmalert:8880/api/v1/rules"]


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(200, json=GROUPS),  # no rule of this name: see the test body
        httpx.Response(500, text="boom"),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json={"status": "error"}),
        httpx.Response(200, json={"data": {"groups": "nope"}}),
    ],
)
async def test_an_unknown_rule_or_a_broken_vmalert_gives_none_instead_of_an_error(answer) -> None:
    assert await source(lambda request: answer).find("NoSuchRule") is None


async def test_an_unreachable_vmalert_gives_none() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    assert await source(handler).find("AppServerSilent") is None


class FakeRules:
    def __init__(self, rule: RuleInfo | None) -> None:
        self.rule = rule

    async def find(self, name: str) -> RuleInfo | None:
        return self.rule


@pytest.fixture
def client(database_url, sessions):
    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        assert client.post("/api/v2/alerts", json=[ALERT]).status_code in (200, 202)
        yield client


def test_the_incident_page_shows_rule_name_and_expression_and_no_dead_link(client) -> None:
    client.app.state.rules = FakeRules(RuleInfo("AppServerSilent", "hosts", 'up{job="app"} == 0'))

    page = client.get("/incidents/1").text

    assert "<strong>AppServerSilent</strong>" in page and "(group hosts)" in page
    assert "up{job=&#34;app&#34;} == 0" in page
    assert "http://vmalert/rule" not in page  # the generatorURL of vmalert is not linked any more


def test_without_a_rule_source_or_when_it_knows_nothing_the_page_names_the_alert_only(client) -> None:
    client.app.state.rules = None
    without = client.get("/incidents/1").text
    client.app.state.rules = FakeRules(None)
    unknown = client.get("/incidents/1").text

    for page in (without, unknown):
        assert "<th>Rule</th><td>AppServerSilent</td>" in page
        assert "http://vmalert/rule" not in page and 'class="expr"' not in page


# --- names instead of Slack user ids on the incident page ---------------------------------------------------------


def test_the_incident_page_shows_names_for_acknowledge_and_timeline_and_the_id_for_an_unknown_user(client) -> None:
    from datetime import timedelta

    service = client.app.state.service
    assert client.portal.call(service.acknowledge, 1, "U_ALICE")
    assert client.portal.call(service.silence, 1, "U_STRANGER", timedelta(hours=1))

    page = client.get("/incidents/1").text

    assert "<th>Taken over by</th><td>Alice</td>" in page  # known user: the name
    assert "U_ALICE" not in page
    assert "U_STRANGER for 60 min" in page  # unknown user: the id stays, nothing breaks


def test_an_unknown_user_who_acknowledged_is_shown_by_id(client) -> None:
    assert client.portal.call(client.app.state.service.acknowledge, 1, "U_STRANGER")

    assert "<th>Taken over by</th><td>U_STRANGER</td>" in client.get("/incidents/1").text


def test_an_action_approval_on_the_incident_page_shows_the_approvers_name(client) -> None:
    from datetime import UTC, datetime, timedelta

    from app.models import ActionJob

    async def add() -> None:
        now = datetime.now(UTC)
        async with client.app.state.sessions() as session, session.begin():
            session.add(
                ActionJob(
                    action_id="a1",
                    runbook="image_prune",
                    params={},
                    host="app-1",
                    status="succeeded",
                    requested_by="analysis",
                    created_at=now,
                    expires_at=now + timedelta(minutes=15),
                    approved_by="U_BOB",
                    approved_at=now,
                    incident_id=1,
                )  # fmt: skip
            )

    client.portal.call(add)

    page = client.get("/incidents/1").text

    assert "approved by Bob" in page and "U_BOB" not in page


def test_the_timeline_shows_translated_event_names_and_an_unknown_one_as_it_is(client) -> None:
    from datetime import UTC, datetime

    from app.models import IncidentEvent

    async def add() -> None:
        async with client.app.state.sessions() as session, session.begin():
            session.add(IncidentEvent(incident_id=1, at=datetime.now(UTC), kind="invented_kind", detail=""))

    client.portal.call(add)

    page = client.get("/incidents/1").text

    assert "<td>Alert opened</td>" in page and "<td>Paged <span" in page  # opened and paged by the alert
    assert "<td>opened" not in page
    assert "<td>invented_kind</td>" in page  # no text for it: the raw name, nothing breaks


# --- robustness and the cache of the rules source ------------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        {"data": {"groups": [{"name": "g", "rules": None}]}},  # a group without a list of rules
        {"data": {"groups": [{"name": "g", "rules": ["x", 5, None]}]}},  # rules that are not objects
        {"data": {"groups": [None, 3, "g"]}},  # groups that are not objects
    ],
)
async def test_a_strange_answer_from_vmalert_never_raises(body) -> None:
    assert await source(lambda request: httpx.Response(200, json=body)).find("AppServerSilent") is None


class Ticking:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def test_the_rules_are_read_once_a_minute_not_on_every_page_view() -> None:
    calls: list[int] = []
    clock = Ticking()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json=GROUPS)

    rules = VmalertRules(httpx.AsyncClient(transport=httpx.MockTransport(handler)), "http://vmalert:8880", now=clock)
    for _ in range(3):
        assert await rules.find("AppServerSilent") is not None
    assert len(calls) == 1

    clock.now += 61
    assert await rules.find("AppServerSilent") is not None
    assert len(calls) == 2


async def test_an_unreachable_vmalert_is_asked_once_a_minute_too() -> None:
    calls: list[int] = []
    clock = Ticking()

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        raise httpx.ConnectError("down")

    rules = VmalertRules(httpx.AsyncClient(transport=httpx.MockTransport(handler)), "http://vmalert:8880", now=clock)
    assert [await rules.find("AppServerSilent") for _ in range(3)] == [None, None, None]
    assert len(calls) == 1  # the page does not wait for a dead vmalert on every view

    clock.now += 61
    await rules.find("AppServerSilent")
    assert len(calls) == 2


def test_a_user_id_is_replaced_only_as_a_whole_word() -> None:
    from app.web.pages import named

    people = {"U_AL": "Al", "U_ALICE": "Alice"}

    assert named("U_ALICE for 30 min", people) == "Alice for 30 min"
    assert (
        named("U_AL asked, XU_ALICE did not, U_ALICE2 neither", people)
        == "Al asked, XU_ALICE did not, U_ALICE2 neither"
    )
    assert named("nobody", {}) == "nobody"
