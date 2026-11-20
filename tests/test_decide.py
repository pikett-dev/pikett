from datetime import UTC, datetime, timedelta

import pytest

from app.incidents import decide

NOW = datetime(2026, 10, 19, 12, 0, tzinfo=UTC)


AFTER = [timedelta(0), timedelta(minutes=10)]


def escalation(**overrides):
    args = {
        "severity": "P1",
        "started_at": NOW - timedelta(minutes=11),
        "acked_at": None,
        "silenced_until": None,
        "steps_done": 1,
        "after": AFTER,
        "now": NOW,
    }
    return decide.escalation_step_due(**{**args, **overrides})


def reminder(**overrides):
    args = {
        "severity": "P2",
        "reminder_count": 0,
        "last_notified_at": NOW - timedelta(hours=5),
        "silenced_until": None,
        "now": NOW,
    }
    return decide.reminder_due(**{**args, **overrides})


def test_unacked_p1_escalates_after_ten_minutes():
    assert escalation()
    assert not escalation(started_at=NOW - timedelta(minutes=9))
    assert escalation(started_at=NOW - timedelta(minutes=10))  # the step is due exactly after its wait


@pytest.mark.parametrize(
    "overrides",
    [
        {"severity": "P2"},
        {"acked_at": NOW},
        {"steps_done": 2},  # the last step of the chain has run
        {"steps_done": 0},  # the first page has not gone out yet: that is not an escalation
        {"silenced_until": NOW + timedelta(hours=1)},
    ],
)
def test_no_escalation_when(overrides):
    assert not escalation(**overrides)


def test_expired_silence_does_not_block_escalation():
    assert escalation(silenced_until=NOW - timedelta(minutes=1))


def test_p2_reminder_every_four_hours_up_to_three_times():
    assert reminder()
    assert not reminder(last_notified_at=NOW - timedelta(hours=3))
    assert not reminder(reminder_count=3)


def test_p3_never_reminds_and_silence_blocks_reminders():
    assert not reminder(severity="P3")
    assert not reminder(silenced_until=NOW + timedelta(minutes=5))


def test_only_p1_pages():
    assert decide.should_page("P1")
    assert not decide.should_page("P2")


def page(**overrides):
    args = {
        "severity": "P1",
        "paged_at": NOW - timedelta(minutes=5),
        "acked_at": None,
        "silenced_until": None,
        "repeat_every": timedelta(minutes=5),
        "now": NOW,
    }
    return decide.page_due(**{**args, **overrides})


def test_a_p1_that_was_never_paged_is_paged_now():
    assert page(paged_at=None)


def test_an_unacked_p1_is_paged_again_after_the_interval():
    assert page()
    assert not page(paged_at=NOW - timedelta(minutes=4))


@pytest.mark.parametrize(
    "overrides",
    [
        {"severity": "P2"},
        {"acked_at": NOW},
        {"silenced_until": NOW + timedelta(hours=1)},
        {"repeat_every": timedelta(0)},
    ],
)
def test_no_repeat_page_when(overrides):
    assert not page(**overrides)


def test_a_zero_interval_still_pages_the_first_time():
    assert page(paged_at=None, repeat_every=timedelta(0))


def test_a_negative_interval_pages_only_once_and_the_exact_interval_is_due():
    assert not page(repeat_every=timedelta(minutes=-5))
    assert page(paged_at=NOW - timedelta(minutes=5), repeat_every=timedelta(minutes=5))
