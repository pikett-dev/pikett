from dataclasses import dataclass, field

from app.incidents.schemas import AlertIn
from app.notify.home import HomeView
from tests.fakes import EN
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
    home = HomeView(sessions, lambda: "On call: Alice", EN, "http://ops.test/")
    empty = await home.build()
    assert empty["type"] == "home" and "Nothing is open." in str(empty)

    await service.handle_alerts([AlertIn(labels={"alertname": "<!channel> X", "severity": "P1"})])
    view = await home.build()

    text = str(view)
    assert "On call: Alice" in text and "Open incidents (1)" in text
    assert "http://ops.test/incidents/1" in text and "<!channel>" not in text
    assert len(view["blocks"]) < 100
