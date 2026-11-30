from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.agent.errors import SourceError
from app.agent.ports import Deployment
from app.config import Settings
from app.main import create_app
from app.models import IncidentAnalysis
from app.rules import RuleInfo
from app.web.curve import CurveSource, build, deploys_of, pick_series, split_threshold
from app.web.deploys import DeployFeed
from tests.fakes import ALICE, BOB, START, Clock, FakeChat, FakePager
from tests.test_api import ALERT
from tests.test_rules import FakeRules

NOW = datetime(2026, 11, 22, 12, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("node_load1 > 4", ("node_load1", 4.0)),
        ("100 - avg(rate(x[5m])) * 100 >= 90.5", ("100 - avg(rate(x[5m])) * 100", 90.5)),
        ("up == 0", ("up", 0.0)),
        ("a > on() b", ("a > on() b", None)),  # not a number: left alone
        ("rate(x[5m])", ("rate(x[5m])", None)),
    ],
)
def test_the_threshold_is_split_from_the_expression(expression, expected) -> None:
    assert split_threshold(expression) == expected


def series(host: str, values: list[float]) -> dict:
    base = NOW.timestamp() - 3600
    return {"metric": {"host": host}, "values": [[base + i * 60, str(v)] for i, v in enumerate(values)]}


def test_the_series_of_the_incident_come_first_and_broken_points_are_dropped() -> None:
    result = [series("other", [1, 2]), series("app-1", [1, 2]), {"metric": {"host": "x"}, "values": [[1, "NaN"]]}]

    picked = pick_series(result, {"host": "app-1"})

    assert [p["metric"]["host"] for p in picked] == ["app-1"]  # another server's series is not this incident's


def test_the_curve_has_a_path_a_threshold_and_only_the_deploys_inside_the_window() -> None:
    first, last = NOW - timedelta(hours=1), NOW
    curve = build(
        [series("app-1", [1, 5, 9])],
        first=first,
        last=last,
        started=NOW - timedelta(minutes=30),
        resolved=None,
        threshold=8,
        deploys=[(NOW - timedelta(minutes=40), "core abc1234"), (NOW - timedelta(days=3), "too old")],
    )

    assert curve is not None
    assert curve.series[0].path.startswith("M") and curve.threshold_y is not None
    assert [m.label for m in curve.markers] == ["core abc1234"]
    assert curve.start_x > 44


def test_nothing_to_draw_gives_none() -> None:
    kwargs = {"first": NOW - timedelta(hours=1), "last": NOW, "started": NOW, "resolved": None, "threshold": None}
    assert build([], deploys=[], **kwargs) is None
    assert build([{"metric": {}, "values": []}], deploys=[], **kwargs) is None


class Metrics:
    def __init__(self, result=None, fail=False) -> None:
        self.result, self.fail, self.queries = result or [], fail, []

    async def instant(self, query, at):
        return {"result": []}

    async def range(self, query, start, end, step_seconds):
        self.queries.append(query)
        if self.fail:
            raise SourceError("down")
        return {"resultType": "matrix", "result": self.result}


class Changes:
    async def deployments(self):
        done = Deployment(
            "core",
            None,
            "abcdef123456",
            "m",
            "finished",
            NOW - timedelta(minutes=40),
            NOW - timedelta(minutes=39),
            0,
            False,
        )
        preview = Deployment("core", None, "ffffff", "m", "finished", NOW - timedelta(minutes=20), None, 7, False)
        return [done, preview], []


async def test_the_source_queries_without_the_comparison_and_reads_deploys_of_the_service() -> None:
    metrics = Metrics([series("app-1", [1, 2, 3, 4])])

    labels = {"host": "app-1", "service.name": "core"}
    deploys = deploys_of(await DeployFeed(Changes()).read(), labels)

    curve = await CurveSource(metrics).for_incident("load > 4", labels, NOW - timedelta(minutes=30), None, NOW, deploys)

    assert metrics.queries == ["load"]
    assert curve is not None and curve.threshold == 4.0
    assert [m.label for m in curve.markers] == ["core abcdef1"]  # the preview deploy is left out


async def test_a_broken_metric_source_leaves_the_curve_out_without_an_error() -> None:
    assert await CurveSource(Metrics(fail=True)).for_incident("x > 1", {}, NOW - timedelta(hours=1), None, NOW) is None


@pytest.fixture
def client(database_url, sessions):
    settings = Settings(database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB])
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        assert client.post("/api/v2/alerts", json=[ALERT]).status_code in (200, 202)
        yield client


def add_analysis(client, **values) -> None:
    async def add() -> None:
        async with client.app.state.sessions() as session, session.begin():
            session.add(IncidentAnalysis(incident_id=1, requested_by="auto", started_at=START, **values))

    client.portal.call(add)


def test_the_top_of_the_page_says_state_owner_on_call_and_the_next_step(client) -> None:
    add_analysis(
        client,
        status="done",
        finished_at=START + timedelta(minutes=1),
        analysis={
            "summary": "s",
            "cause": "c",
            "confidence": "high",
            "evidence": [],
            "affected": "a",
            "immediate_action": "Restart the app container",
            "fix_suggestion": "f",
            "risk": "r",
        },
    )

    page = client.get("/incidents/1").text

    assert "Open, nobody has taken it" in page and "Nobody has taken it over yet" in page
    assert "Restart the app container" in page.split('id="next-step"')[1].split("</div>")[0]
    assert "Analysis finished" in page  # the analysis is on the timeline as well


def test_without_an_analysis_the_next_step_says_so_and_the_live_part_is_a_fragment(client) -> None:
    page = client.get("/incidents/1").text
    live = client.get("/incidents/1/live")

    assert "No analysis yet" in page and 'id="live"' in page and "/static/live.js" in page
    assert live.headers["cache-control"] == "no-store"
    assert "<html" not in live.text and 'id="incident-title"' in live.text


def test_the_page_shows_the_curve_with_a_table_fallback_when_the_rule_and_metric_are_known(client) -> None:
    client.app.state.rules = FakeRules(RuleInfo("AppServerSilent", "hosts", "load > 4"))
    base = datetime(2026, 10, 19, 9, 30, tzinfo=UTC).timestamp()  # inside the hour around the start of ALERT
    metrics = Metrics([{"metric": {"host": "app-1"}, "values": [[base + i * 60, str(i)] for i in range(40)]}])
    client.app.state.curve = CurveSource(metrics)

    page = client.get("/incidents/1").text
    assert 'class="curve-svg"' in page and "Values as a table" in page and "Threshold 4</text>" in page
