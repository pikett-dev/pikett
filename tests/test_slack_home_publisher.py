"""The App Home is published to the people who opened it, once for several changes."""

import asyncio

from app.notify.home_publisher import MAX_VIEWERS, HomePublisher


class View:
    def __init__(self) -> None:
        self.builds, self.error = 0, None

    async def build(self):
        self.builds += 1
        if self.error:
            raise self.error
        return {"type": "home"}


class Client:
    def __init__(self, fail_for: str = "") -> None:
        self.fail_for = fail_for
        self.published: list[str] = []

    async def views_publish(self, *, user_id, view):
        if user_id == self.fail_for:
            raise TimeoutError
        self.published.append(user_id)


async def settled(publisher: HomePublisher) -> None:
    while publisher._worker is not None and not publisher._worker.done():
        await asyncio.wait([publisher._worker])


async def test_opening_publishes_to_that_person_only() -> None:
    client = Client()
    publisher = HomePublisher(View(), client, settle=0)

    await publisher.opened("U_ALICE")
    await publisher.opened("U_BOB")

    assert client.published == ["U_ALICE", "U_BOB"]


async def test_several_changes_are_one_publish_to_every_viewer() -> None:
    view, client = View(), Client()
    publisher = HomePublisher(view, client, settle=0)
    await publisher.opened("U_ALICE")
    await publisher.opened("U_BOB")
    client.published.clear()

    for _ in range(20):
        publisher.changed()
    await settled(publisher)

    assert client.published == ["U_ALICE", "U_BOB"] and view.builds == 3

    publisher.changed()  # a later change is a new publish
    await settled(publisher)
    assert view.builds == 4 and len(client.published) == 4


async def test_a_change_without_viewers_does_nothing() -> None:
    view = View()
    publisher = HomePublisher(view, Client(), settle=0)

    publisher.changed()
    await settled(publisher)

    assert view.builds == 0


async def test_a_failing_database_or_slack_call_does_not_stop_the_publisher() -> None:
    view, client = View(), Client(fail_for="U_ALICE")
    publisher = HomePublisher(view, client, settle=0)
    view.error = OSError("database down")
    await publisher.opened("U_ALICE")
    await publisher.opened("U_BOB")
    assert client.published == []

    view.error = None
    publisher.changed()
    await settled(publisher)

    assert client.published == ["U_BOB"]  # the timeout for the first viewer does not reach the second


async def test_the_oldest_viewer_drops_out() -> None:
    client = Client()
    publisher = HomePublisher(View(), client, settle=0)
    for number in range(MAX_VIEWERS):
        await publisher.opened(f"U{number}")
    await publisher.opened("U0")  # opened again: not the oldest any more
    await publisher.opened("U_NEW")
    client.published.clear()

    publisher.changed()
    await settled(publisher)

    assert len(client.published) == MAX_VIEWERS
    assert "U0" in client.published and "U_NEW" in client.published and "U1" not in client.published
