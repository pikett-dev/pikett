"""The curve and the timeline of the incident page: window, threshold, series, deploys, health checks, statuses."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app.agent.errors import SourceError
from app.agent.ports import Deployment
from app.config import Settings
from app.main import create_app
from app.models import ActionAudit, ActionJob
from app.rules import RuleInfo
from app.web import curve as curve_module
from app.web import deploys as deploys_module
from app.web.curve import CurveSource, deploys_of, number_text, pick_series, split_threshold
from app.web.deploys import DeployFeed
from app.web.incident_timeline import build as build_timeline
from tests.fakes import ALICE, BOB, DE, EN, START, TZ, Clock, FakeChat, FakePager
from tests.test_api import ALERT
from tests.test_rules import FakeRules

STARTED = datetime(2026, 10, 19, 9, 55, tzinfo=UTC)  # startsAt of ALERT, 11:55 in Vienna
HOUR = timedelta(hours=1)
PLACED = {**ALERT, "labels": {**ALERT["labels"], "host": "app-1", "service.name": "core"}}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("a > 0.05 and b > 0.05", ("a", 0.05)),
        ("a > 0.05 unless b > 0", ("a", 0.05)),
        ("a >= 2 and on(host) b > 1 and c > 3", ("a", 2.0)),
        ("a > 0.05\nand b > 0.05", ("a", 0.05)),
        ('x{m="salt and pepper"} > 1', ('x{m="salt and pepper"}', 1.0)),
        ('x{m="this or that"} > 1', ('x{m="this or that"}', 1.0)),
        ('x{m="a\\"b) and"} > 3', ('x{m="a\\"b) and"}', 3.0)),
        ("sum by (le) (a and b) > 2", ("sum by (le) (a and b)", 2.0)),
        ("(a > 1 or b > 2) > 0", ("(a > 1 or b > 2)", 0.0)),
        ("android_count > 1", ("android_count", 1.0)),
        ("a > 0.05 or b > 0.05", ("a > 0.05 or b > 0.05", None)),
        ("a > 1 and b > 0 or c > 2", ("a > 1 and b > 0 or c > 2", None)),
        ("a and b > 0", ("a and b > 0", None)),
        ("(a > 5) and on(host) (b > 0)", ("a", 5.0)),
        ("a > 5 and(b > 0)", ("a", 5.0)),
        ("(a) / (b) > 5", ("(a) / (b)", 5.0)),
        ("", ("", None)),
    ],
)
def test_only_the_first_condition_gives_the_threshold(expression, expected) -> None:
    assert split_threshold(expression) == expected


def test_a_string_that_ends_in_a_backslash_is_closed() -> None:
    assert split_threshold('x{path="c:\\\\"} > 5 and b > 0') == ('x{path="c:\\\\"}', 5.0)


def test_keywords_in_capitals_split_as_well() -> None:
    assert split_threshold("a > 1 AND b > 0") == ("a", 1.0)


def series(metric: dict[str, str], values=(1, 2, 3)) -> dict:
    base = STARTED.timestamp()
    return {"metric": metric, "values": [[base + i * 60, str(v)] for i, v in enumerate(values)]}


def test_series_of_another_host_or_service_are_dropped() -> None:
    result = [
        series({"host": "app-2"}),
        series({"host": "app-1", "service.name": "admin"}),
        series({"host": "app-1"}),
        series({"quantile": "0.95"}),  # names neither: it cannot be called foreign
        series({"host": "app-1"}, values=("NaN", "+Inf")),
    ]

    picked = pick_series(result, {"host": "app-1", "service.name": "core"})

    assert [item["metric"] for item in picked] == [{"host": "app-1"}, {"quantile": "0.95"}]


def test_only_foreign_series_leave_nothing_and_many_series_are_capped() -> None:
    labels = {"host": "app-1"}

    assert pick_series([series({"host": "app-2"})], labels) == []
    assert len(pick_series([series({"host": "app-1", "cpu": str(i)}) for i in range(500)], labels)) == 3


def deploy(minutes: int, *, service="core", commit="abcdef123456", status="finished", pr=0, finished=True, msg="m"):
    at = STARTED + timedelta(minutes=minutes)
    return Deployment(service, None, commit, msg, status, at, at if finished else None, pr, False)


class Changes:
    def __init__(self, found=(), error: Exception | None = None, delay: float = 0) -> None:
        self.found, self.error, self.delay, self.calls = list(found), error, delay, 0

    async def deployments(self):
        self.calls += 1
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.found, []


@pytest.mark.parametrize("label", ["service.name", "service", "application", "app"])
async def test_only_finished_deploys_of_the_service_count(label) -> None:
    changes = Changes([deploy(-5), deploy(-4, pr=7), deploy(-3, status="failed"), deploy(-2, service="admin")])

    found = deploys_of(await DeployFeed(changes).read(), {label: "core"})

    assert [d.created_at for d in found] == [STARTED - timedelta(minutes=5)]


def test_no_deploys_without_a_list_or_a_service_name() -> None:
    assert deploys_of(None, {"service": "core"}) == []
    assert deploys_of([deploy(-5)], {"host": "app-1", "service": ""}) == []


async def test_a_broken_or_slow_source_gives_none_and_is_not_asked_again_at_once(monkeypatch) -> None:
    monkeypatch.setattr(deploys_module, "TIMEOUT_SECONDS", 0.01)
    broken = Changes(error=SourceError("down"))
    feed = DeployFeed(broken)

    assert await feed.read() is None and await feed.read() is None and broken.calls == 1
    assert await DeployFeed(Changes(error=ValueError("odd answer"))).read() is None
    assert await DeployFeed(Changes([deploy(-5)], delay=1)).read() is None


async def test_pages_that_miss_together_read_the_source_once() -> None:
    changes = Changes([deploy(-5)], delay=0.01)
    feed = DeployFeed(changes)

    first, second = await asyncio.gather(feed.read(), feed.read())

    assert first == second and changes.calls == 1


class Metrics:
    def __init__(self, result=None, error: Exception | None = None, delay: float = 0) -> None:
        self.result, self.error, self.delay = result or [], error, delay
        self.windows: list[tuple[datetime, datetime]] = []

    async def instant(self, query, at):
        return {"result": []}

    async def range(self, query, start, end, step_seconds):
        self.windows.append((start, end))
        await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return {"resultType": "matrix", "result": self.result}


@pytest.mark.parametrize(
    ("resolved_after", "now_after", "end_after"),
    [
        (None, timedelta(days=3), HOUR),  # one hour after the start, however long it stays open
        (timedelta(hours=5), timedelta(days=3), HOUR),  # a late resolve does not widen the window
        (timedelta(minutes=2), timedelta(days=3), HOUR),
        (None, timedelta(minutes=10), timedelta(minutes=10)),  # nothing from the future
        (None, timedelta(0), timedelta(0)),
    ],
)
async def test_the_window_is_one_hour_around_the_start(resolved_after, now_after, end_after) -> None:
    metrics = Metrics([series({})])
    resolved = STARTED + resolved_after if resolved_after is not None else None

    await CurveSource(metrics).for_incident("x > 1", {}, STARTED, resolved, STARTED + now_after)

    assert metrics.windows == [(STARTED - HOUR, STARTED + end_after)]


@pytest.mark.parametrize(
    "metrics",
    [Metrics(error=SourceError("down")), Metrics(error=OSError("refused")), Metrics(delay=1), Metrics([])],
    ids=["source-error", "network", "timeout", "empty"],
)
async def test_a_source_without_an_answer_gives_no_curve(monkeypatch, metrics) -> None:
    monkeypatch.setattr(curve_module, "TIMEOUT_SECONDS", 0.01)

    assert await CurveSource(metrics).for_incident("x > 1", {}, STARTED, None, STARTED + HOUR) is None


async def test_the_deploys_that_are_passed_in_become_markers() -> None:
    deploys = [deploy(-30), deploy(20, commit="1234567890", finished=False), deploy(-600)]

    curve = await CurveSource(Metrics([series({})])).for_incident(
        "x > 1", {}, STARTED, None, STARTED + 2 * HOUR, deploys
    )

    assert curve is not None
    assert [m.label for m in curve.markers] == ["core abcdef1", "core 1234567"]


@pytest.mark.parametrize(
    ("value", "english", "german"),
    [
        (4.0, "4", "4"),
        (0.05, "0.05", "0,05"),
        (1234.5678, "1235", "1235"),
        (0.0, "0", "0"),
        (-2.5, "-2.5", "-2,5"),
    ],
)
def test_numbers_are_written_as_the_language_writes_them(value, english, german) -> None:
    assert (EN.mark(number_text(value)), DE.mark(number_text(value))) == (english, german)


def test_the_timeline_shows_deploys_and_health_checks_and_translated_statuses() -> None:
    def job(number: int, status: str) -> ActionJob:
        return ActionJob(
            id=number, runbook="image_prune", host="app-1", status=status, created_at=START, finished_at=START,
            summary="",
        )  # fmt: skip

    jobs = [job(1, "succeeded"), job(2, "rejected")]
    results = ("ok", "recovered", "red", "skipped")
    checks = [ActionAudit(job_id=1, at=START, event=f"verify_{r}", actor="system", detail=f"d-{r}") for r in results]

    for locale in (EN, DE):
        entries = build_timeline(locale, [], {}, [], jobs, [], {}, [deploy(-5, msg="m" * 5000)], checks)

        titles = [e.title for e in entries]
        for status, tone in (("succeeded", "ok"), ("rejected", "bad")):
            shown = locale.label("web.action_status", status)
            title = locale.t("web.timeline.action_finished", what="image_prune / app-1", status=shown)
            assert shown != status and [e.tone for e in entries if e.title == title] == [tone]
        for result, tone in zip(results, ("ok", "ok", "bad", "warn"), strict=True):
            [entry] = [e for e in entries if e.detail == f"d-{result}"]
            assert (entry.kind, entry.tone, entry.href) == ("health", tone, "#action-1")
            assert entry.title == f"{locale.label('web.verify', result)}: image_prune / app-1"
        assert locale.t("web.timeline.deploy", what="core abcdef1") in titles
        assert [len(e.detail) for e in entries if e.kind == "deploy"] == [200]
        assert [e.at for e in entries] == sorted(e.at for e in entries)


@pytest.fixture
def client(database_url, sessions):
    settings = Settings(
        database_url=database_url, base_url="http://ops.test", oncall_people=[ALICE, BOB], timezone="Europe/Vienna"
    )
    with TestClient(create_app(settings, chat=FakeChat(), pager=FakePager(), clock=Clock(START))) as client:
        assert client.post("/api/v2/alerts", json=[PLACED]).status_code in (200, 202)
        client.app.state.rules = FakeRules(RuleInfo("AppServerSilent", "hosts", "load > 4 and up > 0"))
        yield client


def add(client, *rows) -> None:
    async def work() -> None:
        async with client.app.state.sessions() as session, session.begin():
            for row in rows:
                session.add(row)
                await session.flush()

    client.portal.call(work)


def curve_with_data() -> CurveSource:
    base = (STARTED - timedelta(minutes=50)).timestamp()
    values = [[base + i * 60, str(i)] for i in range(100)]
    return CurveSource(Metrics([{"metric": {"host": "app-1"}, "values": values}]))


def test_the_page_shows_the_deploys_near_the_incident_on_the_timeline_and_in_the_curve(client) -> None:
    client.app.state.curve = curve_with_data()
    changes = Changes([deploy(-40, msg="Fix the pool"), deploy(-60 * 48, commit="0ldc0mm1t000")])
    client.app.state.deploys = DeployFeed(changes)

    page = client.get("/incidents/1").text
    client.get("/incidents/1/live")

    assert EN.t("web.timeline.deploy", what="core abcdef1") in page and "Fix the pool" in page
    assert 'class="curve-svg"' in page and 'class="deploy"' in page and "Threshold 4</text>" in page
    assert "0ldc0mm" not in page  # two days before: neither on the timeline nor in the curve
    assert EN.clock(STARTED - timedelta(minutes=40)) == "11:15" and "11:15" in page  # Vienna, summer time
    assert STARTED.astimezone(TZ).hour == 11
    assert changes.calls == 1  # cached: the live part does not ask Coolify again


def test_the_page_renders_when_the_deploy_and_metric_sources_are_broken(client) -> None:
    client.app.state.deploys = DeployFeed(Changes(error=SourceError("down")))
    client.app.state.curve = CurveSource(Metrics(error=SourceError("down")))

    response = client.get("/incidents/1")

    assert response.status_code == 200 and 'class="curve-svg"' not in response.text


def test_health_check_rows_of_the_incidents_jobs_are_on_the_timeline(client) -> None:
    job = ActionJob(
        action_id="job-1", runbook="image_prune", params={}, host="app-1", status="succeeded",
        requested_by="analysis", created_at=START, expires_at=START, finished_at=START, incident_id=1,
    )  # fmt: skip
    add(client, job)
    add(
        client,
        *(
            ActionAudit(job_id=job.id, at=START, event=event, actor="system", detail=detail)
            for event, detail in (
                ("verify_ok", "all 2 answers 2xx"),
                ("verify_red", "answer 503"),
                ("note", "no-health-row"),
            )
        ),
    )

    page = client.get("/incidents/1").text

    assert "health green: image_prune / app-1" in page and "all 2 answers 2xx" in page
    assert "health red: image_prune / app-1" in page and "answer 503" in page
    assert "no-health-row" not in page
    assert "Runbook image_prune / app-1: done" in page
