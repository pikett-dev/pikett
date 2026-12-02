import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text

from app.config import Settings
from app.db import migrate
from app.models import RebootRequest
from app.notify.slack import ButtonActions
from app.security.reboot import GRACE, RebootQuestions, RebootRules, next_window
from app.security.service import SecurityService
from app.security.signals import Signals
from app.security.wiring import reboot_rules
from runner.catalog import load_catalog
from tests.conftest import run_script
from tests.fakes import EN, TZ
from tests.security_helpers import report

HOST = "app-1"
RULES = RebootRules(runners=frozenset({HOST, "ops-server"}), self_rebooting=frozenset({"ops-server"}))
MIGRATIONS = Path(__file__).resolve().parent.parent / "app" / "migrations"
# Saturday 2026-11-14, 09:00 Vienna: daytime, so a question goes out right away.
SATURDAY = datetime(2026, 11, 14, 8, 0, tzinfo=UTC)
SUNDAY_FOUR = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)  # the window that follows it
MONDAY = datetime(2026, 11, 16, 8, 0, tzinfo=UTC)


@pytest.fixture
def reboots(sessions, chat, clock):
    clock.now = SATURDAY
    return RebootQuestions(sessions, chat, clock, rules=RULES, locale=EN)


@pytest.fixture
def buttons(reboots):
    buttons = ButtonActions(["U_ALICE"], EN)
    buttons.reboots = reboots
    return buttons


async def patches(reboots, clock, host=HOST, needed=True, packages=None):
    row = await _stored(reboots, host, needed, clock.now, packages or ["linux-image-6.8.0-49-generic"])
    await reboots.on_patch_report(row)


async def _stored(reboots, host, needed, at, packages):
    from app.security import hostreports

    async with reboots._sessions() as session, session.begin():
        data = {"reboot_required": needed, "reboot_packages": packages if needed else []}
        return await hostreports.store(session, report(host, "patches", at, **data), at)


def button_value(chat) -> str:
    text, blocks = chat.messages[-1]
    return blocks[1]["elements"][0]["value"]


async def requests(sessions) -> list[RebootRequest]:
    async with sessions() as session:
        return list((await session.scalars(select(RebootRequest).order_by(RebootRequest.id))).all())


def test_the_next_window_is_the_coming_sunday_at_four():
    assert next_window(SATURDAY, TZ) == datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
    assert next_window(datetime(2026, 11, 15, 2, 0, tzinfo=UTC), TZ) == datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
    sunday_five = datetime(2026, 11, 15, 4, 0, tzinfo=UTC)
    assert next_window(sunday_five, TZ) == datetime(2026, 11, 22, 3, 0, tzinfo=UTC)


async def test_reboot_required_asks_in_slack_with_an_approval_button(reboots, chat, clock):
    await patches(reboots, clock)

    [(text, blocks)] = chat.messages
    assert "app-1* needs a reboot (linux-image-6.8.0-49-generic)" in text
    assert "Reboot Sunday Nov 15 04:00?" in text
    assert "You can approve until then." in text
    assert blocks[1]["elements"][0]["action_id"] == "reboot_approve"


async def test_the_approval_records_person_and_time_and_works_once(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock)
    value = button_value(chat)
    clock.advance(timedelta(minutes=5))

    assert await buttons.handle_reboot("U_ALICE", value) is None
    assert await buttons.handle_reboot("U_ALICE", value) == "The reboot is already approved."

    [request] = await requests(sessions)
    assert (request.status, request.approved_by, request.approved_at) == ("approved", "U_ALICE", clock.now)
    assert request.scheduled_for == datetime(2026, 11, 15, 3, 0, tzinfo=UTC)
    assert "Approved by <@U_ALICE> at 09:05" in chat.messages[0][0]
    assert len(chat.messages[0][1]) == 1  # the button is gone


async def test_the_button_works_until_the_window_it_names(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock)
    value = button_value(chat)
    clock.now = SUNDAY_FOUR - timedelta(seconds=1)
    await reboots.periodic(clock.now)

    assert await buttons.handle_reboot("U_ALICE", value) is None
    [request] = await requests(sessions)
    assert (request.status, request.scheduled_for) == ("approved", SUNDAY_FOUR)


@pytest.mark.parametrize("late", [timedelta(0), timedelta(hours=1)])
async def test_a_question_nobody_approved_expires_when_its_window_starts(reboots, buttons, sessions, chat, clock, late):
    await patches(reboots, clock)
    value = button_value(chat)
    clock.now = SUNDAY_FOUR + late

    assert "has expired" in await buttons.handle_reboot("U_ALICE", value)
    assert (await requests(sessions))[0].status == "asked"
    assert await reboots.approved_reboot(HOST, clock.now) is None

    await reboots.periodic(clock.now)
    assert (await requests(sessions))[0].status == "expired"
    assert "expired" in chat.messages[0][0] and len(chat.messages[0][1]) == 1
    assert await reboots.approved_reboot(HOST, clock.now) is None


async def test_the_report_after_the_window_asks_for_the_following_one(reboots, sessions, chat, clock):
    await patches(reboots, clock)
    clock.now = MONDAY
    await patches(reboots, clock)

    assert [r.status for r in await requests(sessions)] == ["expired", "asked"]
    assert "Reboot Sunday Nov 22 04:00?" in chat.messages[1][0]


async def test_reports_while_the_question_is_open_post_nothing_new(reboots, sessions, chat, clock):
    await patches(reboots, clock)
    sent = list(chat.messages)
    clock.advance(timedelta(hours=18))
    await patches(reboots, clock)

    assert [r.status for r in await requests(sessions)] == ["asked"]
    assert chat.messages == sent


async def test_other_packages_update_the_open_question(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock)
    value = button_value(chat)
    clock.advance(timedelta(hours=18))
    await patches(reboots, clock, packages=["libc6"])

    [(text, _)] = chat.messages
    assert "needs a reboot (libc6)" in text and button_value(chat) == value
    assert await buttons.handle_reboot("U_ALICE", value) is None


async def test_a_failed_update_of_the_message_leaves_the_question_usable(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock)
    value = button_value(chat)
    chat.fail_update = True
    await patches(reboots, clock, packages=["libc6"])

    assert "linux-image" in chat.messages[0][0]
    chat.fail_update = False
    await reboots.periodic(clock.now)  # no further report needed
    assert "needs a reboot (libc6)" in chat.messages[0][0]
    assert await buttons.handle_reboot("U_ALICE", value) is None


@pytest.mark.parametrize(
    ("change", "shown"),
    [
        ("approve", "Approved by <@U_ALICE>"),
        ("expire", "The question expired"),
        ("obsolete", "No longer needed"),
        ("done", "Rebooted."),
    ],
)
async def test_a_failed_update_is_retried_until_the_message_is_current(
    reboots, buttons, sessions, chat, clock, change, shown
):
    await patches(reboots, clock)
    chat.fail_update = True
    if change == "approve":
        await buttons.handle_reboot("U_ALICE", button_value(chat))
    elif change == "expire":
        clock.now = SUNDAY_FOUR
    elif change == "obsolete":
        await patches(reboots, clock, needed=False)
    else:
        async with sessions() as session, session.begin():
            (await session.scalar(select(RebootRequest))).status = "done"
    await reboots.periodic(clock.now)
    assert shown not in chat.messages[0][0]

    chat.fail_update = False
    await reboots.periodic(clock.now)

    assert shown in chat.messages[0][0] and len(chat.messages[0][1]) == 1


async def test_a_current_message_is_not_sent_again(reboots, buttons, chat, clock, monkeypatch):
    await patches(reboots, clock)
    sent = []

    async def count(*args):
        sent.append(args)

    monkeypatch.setattr(chat, "update_message", count)
    await reboots.periodic(clock.now)
    assert sent == []

    await buttons.handle_reboot("U_ALICE", button_value(chat))
    await reboots.periodic(clock.now)
    await reboots.periodic(clock.now)
    assert len(sent) == 1


@pytest.mark.parametrize(("age", "tried"), [(timedelta(days=14), 1), (timedelta(days=15), 0)])  # window: day 1
async def test_a_finished_question_is_given_up_after_two_weeks(reboots, sessions, chat, clock, monkeypatch, age, tried):
    await patches(reboots, clock)
    sent = []

    async def gone(*args):
        sent.append(args)
        raise RuntimeError("message_not_found")

    monkeypatch.setattr(chat, "update_message", gone)
    async with sessions() as session, session.begin():
        (await session.scalar(select(RebootRequest))).status = "obsolete"
    await reboots.periodic(clock.now + age)

    assert len(sent) == tried


@pytest.mark.parametrize(
    "values", [{"status": "done", "slack_state": "before-022"}, {"status": "obsolete", "slack_channel": "log"}]
)
async def test_old_and_log_only_messages_are_left_alone(reboots, sessions, chat, clock, values):
    await patches(reboots, clock)
    sent = list(chat.messages)
    async with sessions() as session, session.begin():
        stored = await session.scalar(select(RebootRequest))
        for name, value in values.items():
            setattr(stored, name, value)

    await reboots.periodic(clock.now)

    assert chat.messages == sent


async def test_an_open_question_from_before_the_upgrade_is_updated_once(reboots, sessions, chat, clock):
    await patches(reboots, clock)
    async with sessions() as session, session.begin():
        (await session.scalar(select(RebootRequest))).slack_state = None
    chat.messages[0] = ("old text", [])

    await reboots.periodic(clock.now)

    assert "needs a reboot" in chat.messages[0][0]
    assert (await requests(sessions))[0].slack_state


async def test_a_runner_set_up_later_gives_the_question_its_button(sessions, chat, clock):
    clock.now = SATURDAY
    without = RebootQuestions(sessions, chat, clock, rules=RebootRules(), locale=EN)
    await patches(without, clock)
    assert len(chat.messages[0][1]) == 1

    await RebootQuestions(sessions, chat, clock, rules=RULES, locale=EN).periodic(clock.now)

    assert chat.messages[0][1][1]["elements"][0]["action_id"] == "reboot_approve"


async def test_a_slow_edit_cannot_put_the_button_back_after_the_approval(reboots, buttons, chat, clock, monkeypatch):
    await patches(reboots, clock)
    value = button_value(chat)
    send = chat.update_message
    editing, release = asyncio.Event(), asyncio.Event()

    async def slow_first_edit(*args):
        if not editing.is_set():
            editing.set()
            await release.wait()
        await send(*args)

    monkeypatch.setattr(chat, "update_message", slow_first_edit)
    report_task = asyncio.create_task(patches(reboots, clock, packages=["libc6"]))
    await editing.wait()
    press = asyncio.create_task(buttons.handle_reboot("U_ALICE", value))
    await asyncio.sleep(0.2)
    release.set()
    await report_task

    assert await press is None
    [(text, blocks)] = chat.messages
    assert "Approved by <@U_ALICE>" in text and len(blocks) == 1


@pytest.mark.parametrize("retried", [False, True])
async def test_a_message_slack_took_although_the_call_failed_approves_nothing(
    reboots, buttons, sessions, chat, clock, monkeypatch, retried
):
    send = chat.post_ops_message

    async def delivered_but_timed_out(*args):
        await send(*args)
        raise TimeoutError

    monkeypatch.setattr(chat, "post_ops_message", delivered_but_timed_out)
    await patches(reboots, clock)
    orphan = button_value(chat)
    monkeypatch.undo()
    if retried:
        clock.now = MONDAY  # the retry names the following Sunday
        await reboots.periodic(clock.now)

    assert await buttons.handle_reboot("U_ALICE", orphan) == "Unknown approval."
    assert (await requests(sessions))[0].status == "asked"


async def test_a_question_posted_by_an_older_release_keeps_its_validity(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock)
    value = button_value(chat)
    async with sessions() as session, session.begin():
        row = await session.scalar(select(RebootRequest))
        row.expires_at = clock.now + timedelta(minutes=15)
    clock.advance(timedelta(minutes=16))

    assert "has expired" in await buttons.handle_reboot("U_ALICE", value)


async def test_strangers_and_forged_values_change_nothing(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock)
    value = button_value(chat)
    request_id = value.split(":")[0]

    assert await buttons.handle_reboot("U_STRANGER", value) == "You are not allowed to do that."
    assert await buttons.handle_reboot("U_ALICE", f"{request_id}:guessed") == "Unknown approval."
    assert await buttons.handle_reboot("U_ALICE", "nonsense") == "Unknown approval."
    assert (await requests(sessions))[0].status == "asked"


async def test_without_approval_nothing_is_due(reboots, chat, clock):
    await patches(reboots, clock)

    assert await reboots.approved_reboot(HOST, clock.now + timedelta(days=2)) is None


async def test_an_approved_reboot_is_due_for_the_runner_only_from_its_time(reboots, buttons, chat, clock):
    await patches(reboots, clock)
    await buttons.handle_reboot("U_ALICE", button_value(chat))

    assert await reboots.approved_reboot(HOST, clock.now) is None
    due = await reboots.approved_reboot(HOST, datetime(2026, 11, 15, 3, 0, tzinfo=UTC))
    assert due is not None and due.approved_by == "U_ALICE"


async def test_the_question_retires_when_no_reboot_is_needed_any_more(reboots, sessions, chat, clock):
    await patches(reboots, clock)
    await patches(reboots, clock, needed=False)

    assert (await requests(sessions))[0].status == "obsolete"
    assert "No longer needed" in chat.messages[0][0]


async def test_a_self_rebooting_server_is_not_asked(reboots, chat, clock):
    await patches(reboots, clock, host="ops-server")

    assert chat.messages == []


async def test_a_question_slack_did_not_take_is_posted_by_the_next_periodic_step(reboots, sessions, chat, clock):
    chat.fail_next_post = True
    await patches(reboots, clock)
    assert chat.messages == [] and (await requests(sessions))[0].expires_at is None

    clock.advance(timedelta(minutes=30))
    await reboots.periodic(clock.now)

    [(text, _)] = chat.messages
    assert "Reboot Sunday Nov 15 04:00?" in text
    [request] = await requests(sessions)
    assert request.expires_at == request.scheduled_for == SUNDAY_FOUR


async def test_the_patch_check_hands_its_reports_to_the_questions(sessions, service, chat, clock):
    from app.security.patches import PatchCheck

    clock.now = SATURDAY
    signals = Signals(sessions, service, clock)
    patches_check = PatchCheck(sessions, signals, clock, [HOST], self_rebooting=[], locale=EN)
    reboots = RebootQuestions(sessions, chat, clock, rules=RULES, locale=EN)
    patches_check.on_reboot_state(reboots.on_patch_report)
    security = SecurityService(sessions, signals, clock, [patches_check, reboots], locale=EN)

    await security.ingest(report(HOST, "patches", clock.now, log="", reboot_required=True, reboot_packages=[]))

    assert len(chat.messages) == 1


async def test_a_report_at_night_waits_for_the_morning_before_it_asks(reboots, sessions, chat, clock):
    clock.now = datetime(2026, 11, 14, 2, 40, tzinfo=UTC)  # 03:40 Vienna, when the patch report arrives
    await patches(reboots, clock)
    assert chat.messages == []

    clock.now = datetime(2026, 11, 14, 6, 59, tzinfo=UTC)  # 07:59
    await reboots.periodic(clock.now)
    assert chat.messages == []

    clock.now = datetime(2026, 11, 14, 7, 0, tzinfo=UTC)  # 08:00
    await reboots.periodic(clock.now)
    [(text, _)] = chat.messages
    assert "Reboot Sunday Nov 15 04:00? You can approve until then." in text


async def test_an_approval_is_good_for_its_own_window_only(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock)
    await buttons.handle_reboot("U_ALICE", button_value(chat))
    sunday_four = datetime(2026, 11, 15, 3, 0, tzinfo=UTC)

    assert await reboots.approved_reboot(HOST, sunday_four + timedelta(hours=1)) is not None
    late = sunday_four + timedelta(hours=3)  # the runner was down; Tuesday afternoon would be worse
    assert await reboots.approved_reboot(HOST, late) is None

    await reboots.periodic(late)
    [request] = await requests(sessions)
    assert request.status == "expired"
    assert "The approved slot passed without a reboot" in chat.messages[0][0]
    assert await reboots.daily_lines(late) == []


async def test_the_approved_time_is_the_time_the_button_named(reboots, buttons, sessions, chat, clock):
    clock.now = datetime(2026, 11, 15, 2, 50, tzinfo=UTC)  # Sunday 03:50: the button says "today 04:00"
    await patches(reboots, clock)
    clock.now = datetime(2026, 11, 15, 7, 0, tzinfo=UTC)  # posted at 08:00, so it names next Sunday
    await reboots.periodic(clock.now)
    clock.advance(timedelta(minutes=5))
    await buttons.handle_reboot("U_ALICE", button_value(chat))

    [request] = await requests(sessions)
    assert request.scheduled_for == datetime(2026, 11, 22, 3, 0, tzinfo=UTC)
    assert "Sunday Nov 22 04:00" in chat.messages[0][0]


async def test_migration_022_goes_down_and_up_again_and_leaves_old_messages_alone(own_database):
    engine = own_database
    await migrate(engine)
    columns = text(
        "SELECT count(*) FROM information_schema.columns WHERE table_name = 'reboot_request' "
        "AND column_name IN ('slack_state', 'post_attempts', 'next_post_at', 'retired_for_self_reboot')"
    )

    await run_script(engine, MIGRATIONS / "down" / "022_reboot_message.down.sql")
    async with engine.begin() as conn:
        assert await conn.scalar(columns) == 0
        for host, status in [("app-1", "asked"), ("app-2", "approved"), ("app-3", "done"), ("app-4", "obsolete")]:
            await conn.execute(
                text("INSERT INTO reboot_request (host, requested_at, status, token) VALUES (:h, now(), :s, 't')"),
                {"h": host, "s": status},
            )

    await migrate(engine)
    async with engine.connect() as conn:
        assert await conn.scalar(columns) == 4
        marked = await conn.execute(text("SELECT host, slack_state, post_attempts FROM reboot_request ORDER BY host"))
        assert [tuple(row) for row in marked] == [
            ("app-1", None, 0),
            ("app-2", None, 0),
            ("app-3", "before-022", 0),
            ("app-4", "before-022", 0),
        ]


def row(**values) -> RebootRequest:
    fields = {
        "host": HOST,
        "status": "asked",
        "slack_ts": "m-1",
        "expires_at": SUNDAY_FOUR,
        "scheduled_for": SUNDAY_FOUR,
    }
    return RebootRequest(**{**fields, **values})


@pytest.mark.parametrize(
    ("values", "now", "state"),
    [
        ({}, SATURDAY, "open"),
        ({}, SUNDAY_FOUR, "expired"),
        ({"slack_ts": None, "expires_at": None}, SATURDAY, "waiting"),
        ({"host": "app-9"}, SATURDAY, "no_runner"),
        ({"host": "ops-server"}, SATURDAY, "self"),
        ({"host": "ops-server", "status": "obsolete"}, SATURDAY, "self"),
        ({"status": "obsolete"}, SATURDAY, "obsolete"),
        ({"status": "expired"}, SATURDAY, "expired"),
        ({"status": "expired", "approved_at": SATURDAY}, SATURDAY, "slot_passed"),
        ({"status": "approved"}, SUNDAY_FOUR + GRACE, "approved"),
        ({"status": "approved"}, SUNDAY_FOUR + GRACE + timedelta(seconds=1), "slot_passed"),
        ({"status": "approved", "host": "ops-server"}, SATURDAY, "approved"),
        ({"status": "done", "host": "app-9"}, SATURDAY, "done"),
    ],
)
def test_the_state_of_a_request(values, now, state):
    assert RULES.state(row(**values), now) == state


async def test_a_server_without_a_runner_is_asked_without_a_button(reboots, buttons, sessions, chat, clock):
    await patches(reboots, clock, host="app-9")

    [(text, blocks)] = chat.messages
    assert "app-9* needs a reboot" in text and "reboot it by hand" in text and len(blocks) == 1
    [request] = await requests(sessions)
    pressed = await buttons.handle_reboot("U_ALICE", f"{request.id}:{request.token}")
    assert pressed == EN.t("errors.reboot_no_runner")
    assert (await requests(sessions))[0].status == "asked"


async def test_a_failing_post_is_tried_again_after_growing_pauses(reboots, sessions, chat, clock, monkeypatch):
    attempts = []
    send = chat.post_ops_message

    async def delivered_but_timed_out(*args):
        attempts.append(clock.now)
        await send(*args)
        raise TimeoutError

    monkeypatch.setattr(chat, "post_ops_message", delivered_but_timed_out)
    await patches(reboots, clock)
    for _ in range(3 * 24 * 12):  # three days of periodic steps, every five minutes
        clock.advance(timedelta(minutes=5))
        await reboots.periodic(clock.now)

    pauses = [later - earlier for earlier, later in zip(attempts, attempts[1:], strict=False)]
    assert pauses[:3] == [timedelta(minutes=15), timedelta(hours=1), timedelta(hours=4)]
    assert all(pause >= timedelta(hours=24) for pause in pauses[3:])
    assert len([a for a in attempts if a < SATURDAY + timedelta(hours=24)]) == 4
    assert all(8 <= attempt.astimezone(TZ).hour < 21 for attempt in attempts)
    assert (await requests(sessions))[0].post_attempts == len(attempts)

    monkeypatch.undo()  # Slack works again: no manual step
    clock.advance(timedelta(days=2))
    await reboots.periodic(clock.now)
    delivered = button_value(chat)
    assert (await requests(sessions))[0].slack_ts == f"m-{len(chat.messages)}"
    orphans = [blocks[1]["elements"][0]["value"] for _, blocks in chat.messages[:-1]]
    assert delivered not in orphans
    for orphan in orphans:
        assert await reboots.approve(orphan, "U_ALICE") == EN.t("errors.approval_unknown")


@pytest.fixture
def now_self_rebooting(sessions, chat, clock):
    """The service after the server was added to `self_rebooting_hosts`."""
    rules = RebootRules(runners=RULES.runners, self_rebooting=frozenset({HOST}))
    return RebootQuestions(sessions, chat, clock, rules=rules, locale=EN)


async def test_the_question_of_a_newly_self_rebooting_server_is_retired(
    reboots, now_self_rebooting, sessions, chat, clock
):
    await patches(reboots, clock)
    value = button_value(chat)
    reason = EN.t("errors.reboot_self", own="05:00")
    assert await now_self_rebooting.approve(value, "U_ALICE") == reason  # before the periodic step ran

    chat.fail_update = True
    await now_self_rebooting.periodic(clock.now)
    chat.fail_update = False
    await now_self_rebooting.periodic(clock.now)

    assert (await requests(sessions))[0].status == "obsolete"
    [(text, blocks)] = chat.messages
    assert "reboots itself on Sunday at 05:00" in text and len(blocks) == 1
    assert await now_self_rebooting.approve(value, "U_ALICE") == reason


async def test_an_approval_of_a_newly_self_rebooting_server_stays(
    reboots, now_self_rebooting, buttons, sessions, chat, clock
):
    await patches(reboots, clock)
    await buttons.handle_reboot("U_ALICE", button_value(chat))

    await now_self_rebooting.periodic(clock.now)

    assert (await requests(sessions))[0].status == "approved"
    assert "Approved by <@U_ALICE>" in chat.messages[0][0]


async def test_a_question_posted_late_still_gets_its_updates(reboots, sessions, chat, clock):
    await patches(reboots, clock)
    async with sessions() as session, session.begin():
        stored = await session.scalar(select(RebootRequest))
        stored.requested_at = clock.now - timedelta(days=20)  # posting failed for weeks before it worked
    clock.now = SUNDAY_FOUR

    await reboots.periodic(clock.now)

    assert "The question expired" in chat.messages[0][0]


async def test_the_message_keeps_why_it_was_retired_when_the_setting_changes(
    reboots, now_self_rebooting, sessions, chat, clock
):
    await patches(reboots, clock)
    await now_self_rebooting.periodic(clock.now)

    await reboots.periodic(clock.now)  # the server was taken off the list again

    assert "reboots itself" in chat.messages[0][0]


async def test_an_obsolete_message_does_not_turn_into_a_self_reboot(reboots, now_self_rebooting, sessions, chat, clock):
    await patches(reboots, clock)
    await patches(reboots, clock, needed=False)

    await now_self_rebooting.periodic(clock.now)

    assert "No longer needed" in chat.messages[0][0]


async def test_a_report_retries_only_the_message_of_its_own_server(reboots, chat, clock):
    await patches(reboots, clock)
    chat.fail_update = True
    await patches(reboots, clock, packages=["libc6"])
    chat.fail_update = False

    await patches(reboots, clock, host="ops-server")  # self-rebooting: nothing of its own
    await patches(reboots, clock, host="app-9")

    assert "linux-image" in chat.messages[0][0]


async def test_package_names_cannot_add_slack_markup(reboots, chat, clock):
    await patches(reboots, clock, packages=["<!channel>"])

    assert "<!channel>" not in str(chat.messages) and "&lt;!channel&gt;" in chat.messages[0][0]


async def test_an_edit_slack_applied_although_it_failed_is_corrected(reboots, chat, clock, monkeypatch):
    await patches(reboots, clock, packages=["libc6"])
    send = chat.update_message

    async def applied_but_timed_out(*args):
        await send(*args)
        raise TimeoutError

    monkeypatch.setattr(chat, "update_message", applied_but_timed_out)
    await patches(reboots, clock, packages=["openssl"])
    monkeypatch.undo()

    await patches(reboots, clock, packages=["libc6"])  # back to what was recorded before the lost answer

    assert "libc6" in chat.messages[0][0]


async def test_a_report_posts_only_the_question_of_its_own_server(reboots, sessions, chat, clock):
    chat.fail_next_post = True
    await patches(reboots, clock)
    clock.advance(timedelta(hours=1))

    await patches(reboots, clock, host="app-9")

    assert ["app-9" in text for text, _ in chat.messages] == [True]


@pytest.mark.parametrize(("hosts", "reachable"), [(("*",), {HOST}), (("app-2",), set())])
def test_a_server_the_reboot_runbook_leaves_out_cannot_be_approved(hosts, reachable):
    shipped = load_catalog()
    book = replace(shipped.runbooks["reboot_scheduled"], hosts=hosts)
    catalog = replace(shipped, runbooks={**shipped.runbooks, "reboot_scheduled": book})
    settings = Settings(runner_tokens={HOST: "r" * 40}, runner_signing_key="made-up")  # noqa: S106

    assert reboot_rules(settings, catalog).runners == reachable
