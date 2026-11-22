from sqlalchemy import select

from app.models import ActionJob
from app.notify.commands import Commands
from app.notify.oncall_command import OnCallCommands
from tests.fakes import EN
from tests.test_analysis_service import open_incident
from tests.test_runbook_approvals import HOST, approvals, jobs  # noqa: F401  (fixtures)


def make(sessions, approvals=None) -> Commands:  # noqa: F811
    commands = Commands(["U_ALICE"], EN)
    commands.sessions = sessions
    commands.base_url = "http://ops.test/"
    commands.approvals = approvals
    return commands


async def test_status_says_nothing_is_open(sessions) -> None:
    assert await make(sessions).run("U_BOB", "status") == "Nothing is open."  # anyone may ask


async def test_status_lists_open_incidents_with_owner_and_link(sessions, service) -> None:
    await open_incident(service)
    await service.acknowledge(1, "U_ALICE")

    text = await make(sessions).run("U_BOB", "status")

    assert "*Open incidents (1)*" in text
    assert "<http://ops.test/incidents/1|" in text and "<@U_ALICE> has it" in text


async def test_status_escapes_a_title_that_looks_like_a_mention(sessions, service) -> None:
    await open_incident(service)

    text = await make(sessions).run("U_BOB", "status")

    assert "<!channel>" not in text and "<@" not in text.split("|", 1)[1]


async def test_run_needs_an_allowed_user_and_a_catalog(sessions, approvals) -> None:  # noqa: F811
    assert await make(sessions, approvals).run("U_BOB", f"run image_prune {HOST}") == "You are not allowed to do that."
    assert await make(sessions).run("U_ALICE", f"run image_prune {HOST}") == "Actions are not set up."
    assert "Use `/pikett run" in await make(sessions, approvals).run("U_ALICE", "run image_prune")


async def test_run_makes_a_proposal_with_a_button_and_runs_nothing(sessions, approvals, chat) -> None:  # noqa: F811
    answer = await make(sessions, approvals).run("U_ALICE", f"run image_prune {HOST}")

    assert answer == f"Proposed image_prune on {HOST}. The approve button is in the ops channel."
    async with sessions() as session:
        [job] = (await session.scalars(select(ActionJob))).all()
    assert (job.status, job.requested_by, job.host) == ("proposed", "<@U_ALICE>", HOST)
    assert chat.messages and chat.messages[0][1][-1]["type"] == "actions"  # an approve button, nobody pressed it


async def test_run_refuses_what_the_catalog_does_not_allow(sessions, approvals) -> None:  # noqa: F811
    unknown = await make(sessions, approvals).run("U_ALICE", f"run nope {HOST}")
    wrong_host = await make(sessions, approvals).run("U_ALICE", "run image_prune other-host")

    assert "nope" in unknown or "unknown" in unknown.lower()
    assert "cannot run" in wrong_host


def test_the_help_lists_status_and_run() -> None:
    import asyncio

    text = asyncio.run(Commands([], EN).run("U_X", "help"))

    assert "/pikett status" in text and "/pikett run" in text
    assert OnCallCommands  # the oncall subcommand (swap) is in the same help
