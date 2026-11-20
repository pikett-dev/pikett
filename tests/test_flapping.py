from datetime import timedelta

from sqlalchemy import select

from app.incidents.flapping import REOPEN_WINDOW, SUGGEST_AFTER, for_minutes, runs
from app.models import IncidentEvent
from tests.fakes import START
from tests.test_service import firing, incidents, resolved, tick

P2 = "P2"


async def flap(service, clock, *, up=timedelta(minutes=2), down=timedelta(minutes=3), name="DiskAlmostFull") -> None:
    """The alert ends and fires again: `up` is how long it fired, `down` how long it was away."""
    clock.advance(up)
    await service.handle_alerts([resolved(clock, name, P2)])
    clock.advance(down)
    await service.handle_alerts([firing(name, P2)])


def suggestions(chat) -> list[str]:
    return [reply for reply in chat.replies if "longer `for:`" in reply]


async def kinds(sessions) -> list[str]:
    async with sessions() as session:
        return list(await session.scalars(select(IncidentEvent.kind).order_by(IncidentEvent.id)))


async def test_a_refire_within_30_minutes_reopens_the_old_incident_in_the_same_thread(service, sessions, clock, chat):
    await service.handle_alerts([firing()])
    await flap(service, clock)

    [incident] = await incidents(sessions)
    assert incident.status == "open" and incident.resolved_at is None
    assert len(chat.posted) == 1  # no second thread
    assert chat.updates[-1].status == "open"  # the message of the thread shows it is open again
    assert await kinds(sessions) == ["opened", "posted", "resolved", "reopened"]


async def test_a_refire_after_the_window_opens_a_new_incident(service, sessions, clock, chat):
    await service.handle_alerts([firing()])
    clock.advance(timedelta(minutes=1))
    await service.handle_alerts([resolved(clock)])
    clock.advance(REOPEN_WINDOW + timedelta(seconds=1))
    await service.handle_alerts([firing()])

    assert [i.status for i in await incidents(sessions)] == ["resolved", "open"]
    assert len(chat.posted) == 2


async def test_a_refire_exactly_at_the_end_of_the_window_still_reopens(service, sessions, clock):
    await service.handle_alerts([firing()])
    clock.advance(timedelta(minutes=1))
    await service.handle_alerts([resolved(clock)])
    clock.advance(REOPEN_WINDOW)
    await service.handle_alerts([firing()])

    assert len(await incidents(sessions)) == 1


async def test_the_third_refire_posts_a_longer_for_once(service, sessions, clock, chat):
    await service.handle_alerts([firing()])
    for _ in range(SUGGEST_AFTER - 1):
        await flap(service, clock)
    assert suggestions(chat) == []  # two refires are not a pattern yet

    await flap(service, clock)  # the third

    [text] = suggestions(chat)
    assert "4 times" in text and "at least 5 min" in text  # four firings, the longest lasted 2 minutes
    await flap(service, clock)
    await tick(service, firing())
    assert len(suggestions(chat)) == 1  # said once, not at every refire


async def test_the_suggestion_follows_the_longest_blip_but_not_beyond_ten_minutes(service, sessions, clock, chat):
    await service.handle_alerts([firing()])
    await flap(service, clock, up=timedelta(minutes=8))
    await flap(service, clock, up=timedelta(minutes=40))  # one long run among the blips
    await flap(service, clock, up=timedelta(minutes=2))

    [text] = suggestions(chat)
    assert "at least 11 min" in text  # capped at the ten minutes of a blip, plus one


async def test_a_failed_suggestion_is_retried_on_the_next_tick(service, sessions, clock, chat):
    await service.handle_alerts([firing()])
    await flap(service, clock)
    await flap(service, clock)
    chat.fail_reply = True
    await flap(service, clock)
    assert suggestions(chat) == []

    chat.fail_reply = False
    await tick(service, firing())

    assert len(suggestions(chat)) == 1
    assert "flap_suggested" in await kinds(sessions)


async def test_a_reopened_incident_that_resolves_is_announced_again(service, sessions, clock, chat):
    await service.handle_alerts([firing()])
    await flap(service, clock)
    chat.replies.clear()
    clock.advance(timedelta(minutes=4))
    await service.handle_alerts([resolved(clock)])

    assert chat.replies == ["Resolved after 9 min."]  # counted from the start of the incident


async def test_a_reopened_unacknowledged_p1_is_paged_again(service, sessions, clock, pager):
    await service.handle_alerts([firing("AppServerSilent", "P1")])
    clock.advance(timedelta(minutes=6))
    await service.handle_alerts([resolved(clock, "AppServerSilent", "P1")])
    await service.handle_alerts([firing("AppServerSilent", "P1")])

    assert len(pager.pages) == 2


async def test_a_different_alert_on_another_label_set_does_not_reopen_it(service, sessions, clock):
    await service.handle_alerts([firing(mountpoint="/")])
    clock.advance(timedelta(minutes=1))
    await service.handle_alerts([resolved(clock, mountpoint="/")])
    await service.handle_alerts([firing(mountpoint="/data")])

    assert [i.status for i in await incidents(sessions)] == ["resolved", "open"]


async def test_the_old_incident_stays_closed_when_its_lead_opened_a_new_one_meanwhile(service, sessions, clock):
    # One open incident per lead alert: reopening the old one would make two incidents with one lead.
    lead = ("AppHostSilent", "P1")
    await service.handle_alerts([firing(*lead, host="app-1"), firing("LowMemory", P2, host="app-1")])
    clock.advance(timedelta(minutes=1))
    await service.handle_alerts([resolved(clock, *lead, host="app-1")])
    clock.advance(timedelta(minutes=24))
    await service.handle_alerts([resolved(clock, "LowMemory", P2, host="app-1")])  # the incident ends now
    clock.advance(timedelta(minutes=7))
    await service.handle_alerts([firing(*lead, host="app-1")])  # more than 30 minutes after its own end: a new one
    clock.advance(timedelta(minutes=9))
    await service.handle_alerts([firing("LowMemory", P2, host="app-1")])  # inside its window, but the lead is taken

    found = await incidents(sessions)
    assert [i.status for i in found] == ["resolved", "open", "open"]
    assert [i.title for i in found] == ["AppHostSilent", "AppHostSilent", "LowMemory"]


def test_the_runs_of_an_incident_come_from_its_events():
    events = [("opened", START), ("resolved", START + timedelta(minutes=2)), ("reopened", START + timedelta(minutes=5))]

    assert runs(events, START, None) == [(START, START + timedelta(minutes=2)), (START + timedelta(minutes=5), None)]
    assert runs([], START, START + timedelta(minutes=9)) == [(START, START + timedelta(minutes=9))]


def test_the_for_suggestion_is_the_longest_blip_plus_a_minute_between_five_and_eleven_minutes():
    assert for_minutes(timedelta(minutes=1)) == 5
    assert for_minutes(timedelta(minutes=7)) == 8
    assert for_minutes(timedelta(hours=2)) == 11
