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
