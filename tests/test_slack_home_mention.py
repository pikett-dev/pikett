from dataclasses import dataclass, field
from datetime import timedelta

import pytest

from app.incidents.schemas import AlertIn
from app.models import ActionJob, FixPr, Incident, IncidentAnalysis, RebootRequest
from app.notify.home import HomeView
from app.security.reboot import RebootRules, window_text
from tests.fakes import DE, EN, START
from tests.test_analysis_service import open_incident


@dataclass
class FakeAnalysis:
    error: str | None = None
    calls: list[tuple[int, str, str]] = field(default_factory=list)

    async def request(self, incident_id: int, user: str, *, deep: bool = False, question: str = "") -> str | None:
        self.calls.append((incident_id, user, question))
        return self.error


async def with_thread(service, sessions):
    """The incident gets a Slack message the way `deliver` records it."""
    from app.models import Incident

    async with sessions() as session, session.begin():
        row = await session.get(Incident, 1)
        row.slack_channel, row.slack_ts = "C1", "111.1"


async def test_a_question_in_the_thread_starts_an_analysis_with_that_question(actions, service, sessions) -> None:
    await open_incident(service)
    await with_thread(service, sessions)
    actions.analysis = analysis = FakeAnalysis()

    reply = await actions.handle_mention("U_ALICE", "C1", "111.1", "<@UBOT>  did the last deploy change anything? ")

    assert analysis.calls == [(1, "U_ALICE", "did the last deploy change anything?")]
    assert reply.startswith("I am looking into it")


async def test_a_mention_outside_an_incident_thread_or_without_a_question_gets_a_hint(
    actions, service, sessions
) -> None:
    await open_incident(service)
    await with_thread(service, sessions)
    actions.analysis = analysis = FakeAnalysis()

    assert "inside the thread" in await actions.handle_mention("U_ALICE", "C1", "", "<@UBOT> hi")
    assert "inside the thread" in await actions.handle_mention("U_ALICE", "C1", "999.9", "<@UBOT> hi")
    assert "Write your question" in await actions.handle_mention("U_ALICE", "C1", "111.1", "<@UBOT> ")
    assert analysis.calls == []


async def test_a_stranger_or_a_missing_agent_changes_nothing(actions, service, sessions) -> None:
    await open_incident(service)
    await with_thread(service, sessions)
    actions.analysis = analysis = FakeAnalysis()

    assert (
        await actions.handle_mention("U_STRANGER", "C1", "111.1", "<@UBOT> why?") == "You are not allowed to do that."
    )
    actions.analysis = None
    assert await actions.handle_mention("U_ALICE", "C1", "111.1", "<@UBOT> why?") == "The AI analysis is not set up."
    assert analysis.calls == []


async def test_the_reason_an_analysis_did_not_start_is_the_reply(actions, service, sessions) -> None:
    await open_incident(service)
    await with_thread(service, sessions)
    actions.analysis = FakeAnalysis(error="The daily budget for the AI analysis is used up.")

    assert "budget" in await actions.handle_mention("U_ALICE", "C1", "111.1", "<@UBOT> why?")


async def test_the_home_tab_lists_open_incidents_with_a_link_and_escapes_the_title(sessions, service) -> None:
    home = HomeView(sessions, lambda: "On call: Alice", EN, "http://ops.test/", reboot_rules=RebootRules())
    empty = await home.build()
    assert empty["type"] == "home" and "Nothing is open." in str(empty)

    await service.handle_alerts([AlertIn(labels={"alertname": "<!channel> X", "severity": "P1"})])
    view = await home.build()

    text = str(view)
    assert "On call: Alice" in text and "Open incidents (1)" in text
    assert "http://ops.test/incidents/1" in text and "<!channel>" not in text
    assert len(view["blocks"]) < 100


@pytest.mark.parametrize("mention", ["<@UBOT|pikett>", "<@UBOT|>", "<@UBOT|Pikett Bot>"])
async def test_the_mention_form_with_a_name_is_stripped_from_the_question(actions, service, sessions, mention) -> None:
    await open_incident(service)
    await with_thread(service, sessions)
    actions.analysis = analysis = FakeAnalysis()

    await actions.handle_mention("U_ALICE", "C1", "111.1", f"{mention} why is it slow, J\u00fcrgen?")

    assert analysis.calls == [(1, "U_ALICE", "why is it slow, J\u00fcrgen?")]


def job(number: int, **values) -> ActionJob:
    fields = {
        "action_id": f"job-{number}",
        "runbook": "image_prune",
        "params": {},
        "host": f"app-{number}",
        "status": "proposed",
        "requested_by": "x",
        "created_at": START,
        "expires_at": START + timedelta(minutes=15),
    }
    return ActionJob(**{**fields, **values})


def home_view(sessions, locale=EN) -> HomeView:
    return HomeView(
        sessions, lambda: "On call: Alice", locale, "http://ops.test", lambda: START, reboot_rules=RebootRules()
    )


def texts(view) -> list[str]:
    return [block["text"]["text"] for block in view["blocks"] if block["type"] == "section"]


async def add(sessions, *rows) -> None:
    async with sessions() as session, session.begin():
        for row in rows:
            session.add(row)
            await session.flush()


async def test_the_home_tab_lists_pending_runbook_and_fix_approvals(service, sessions) -> None:
    await open_incident(service)
    run = IncidentAnalysis(incident_id=1, requested_by="auto", status="done", started_at=START)
    await add(sessions, run)
    fix = FixPr(
        token="t", analysis_id=run.id, incident_id=1, repo="acme/api", title="<!channel> fix", diff="d",  # noqa: S106
        branch="ops-fix/x", status="proposed", created_at=START, expires_at=START + timedelta(minutes=15),
    )  # fmt: skip
    await add(
        sessions,
        fix,
        job(1, incident_id=1),
        job(2),  # asked for with /pikett run: no incident to link to
        job(3, status="approved"),
        job(4, expires_at=START - timedelta(minutes=1)),
    )

    view = await home_view(sessions).build()

    assert f"*{EN.t('home.approvals', n=3)}*" in texts(view)
    blocks = {block["text"]["text"]: block for block in view["blocks"] if block["type"] == "section"}
    first = blocks[EN.t("home.approval.runbook", runbook="image_prune", host="app-1")]
    second = blocks[EN.t("home.approval.runbook", runbook="image_prune", host="app-2")]
    assert first["accessory"]["url"] == "http://ops.test/incidents/1" and "accessory" not in second
    [fix_text] = [text for text in blocks if "acme/api" in text]
    assert "<!channel>" not in fix_text and "&lt;!channel&gt;" in fix_text
    assert "app-3" not in str(view) and "app-4" not in str(view)


@pytest.mark.parametrize("locale", [EN, DE], ids=["en", "de"])
async def test_an_empty_home_tab_says_that_nothing_is_open_or_waiting(sessions, locale) -> None:
    view = await home_view(sessions, locale).build()

    assert locale.t("home.none") in texts(view) and locale.t("home.no_approvals") in texts(view)
    assert f"*{locale.t('home.open', n=0)}*" in texts(view)


async def test_the_home_tab_counts_all_open_incidents_and_shows_the_most_severe_first(service, sessions) -> None:
    for number in range(13):
        severity = "P1" if number == 0 else "P2"
        labels = {"alertname": f"Alert{number:02d}", "severity": severity, "host": f"app-{number}"}
        await service.handle_alerts([AlertIn(labels=labels)])
    async with sessions() as session, session.begin():
        for number in range(13):
            row = await session.get(Incident, number + 1)
            row.started_at = START + timedelta(minutes=number)

    view = await home_view(sessions).build()

    shown = [text for text in texts(view) if "Alert" in text]
    assert f"*{EN.t('home.open', n=13)}*" in texts(view) and EN.t("home.more", n=3) in texts(view)
    assert len(shown) == 10 and "Alert00" in shown[0]  # P1 first although it is the oldest
    assert "Alert12" in shown[1] and "Alert04" in shown[-1]  # then newest first
    assert len(view["blocks"]) < 100


async def test_a_very_long_title_keeps_every_block_within_the_limit_of_slack(service, sessions) -> None:
    await service.handle_alerts([AlertIn(labels={"alertname": "X" * 5000, "severity": "P2"})])

    view = await home_view(sessions).build()

    assert max(len(text) for text in texts(view)) <= 3000


async def test_more_approvals_than_the_tab_shows_are_still_counted(sessions) -> None:
    await add(sessions, *(job(number) for number in range(1, 13)))

    view = await home_view(sessions).build()

    assert f"*{EN.t('home.approvals', n=12)}*" in texts(view)


async def test_a_database_failure_reaches_the_caller_of_the_view() -> None:
    def broken():
        raise OSError("database down")

    with pytest.raises(OSError, match="database down"):
        await home_view(broken).build()


def reboot(host: str, **values) -> RebootRequest:
    fields = {
        "host": host,
        "requested_at": START,
        "status": "asked",
        "token": "t",
        "slack_channel": "C_OPS",
        "slack_ts": "m-1",
        "expires_at": START + timedelta(days=3),
        "scheduled_for": START + timedelta(days=3),
    }
    return RebootRequest(**{**fields, **values})


def reboot_home(sessions, *hosts: str) -> HomeView:
    rules = RebootRules(runners=frozenset(hosts), self_rebooting=frozenset({"ops-server"}))
    return HomeView(sessions, lambda: "On call: Alice", EN, "http://ops.test", lambda: START, reboot_rules=rules)


async def test_the_home_tab_lists_the_reboot_questions_that_can_be_approved(sessions) -> None:
    await add(
        sessions,
        reboot("app-1"),
        reboot("app-2", slack_ts=None, expires_at=None, scheduled_for=None),  # not posted yet
        reboot("app-3", expires_at=START),
        reboot("app-4", status="approved", approved_by="U_ALICE", approved_at=START),
        reboot("app-5"),  # no runner
        reboot("ops-server"),
        reboot("app-6", slack_channel="log"),
    )

    view = await reboot_home(sessions, "app-1", "app-2", "app-3", "app-4", "app-6", "ops-server").build()

    assert f"*{EN.t('home.approvals', n=1)}*" in texts(view)
    [block] = [b for b in view["blocks"] if b["type"] == "section" and "Reboot of" in b["text"]["text"]]
    when = window_text(EN, START + timedelta(days=3))
    assert block["text"]["text"] == EN.t("home.approval.reboot", host="app-1", when=when)
    assert block["accessory"]["url"] == "http://ops.test/servers/app-1"


async def test_reboot_questions_over_the_limit_are_counted(sessions) -> None:
    hosts = [f"app-{n:02d}" for n in range(12)]
    await add(sessions, *(reboot(host) for host in hosts))

    view = await reboot_home(sessions, *hosts).build()

    assert f"*{EN.t('home.approvals', n=12)}*" in texts(view) and EN.t("home.more", n=2) in texts(view)
