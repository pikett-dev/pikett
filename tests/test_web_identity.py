"""Who may press: only a visitor under BASE_URL's own name, with a form from its own origin and a fresh, bound token."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.web import identity
from app.web.identity import TOKEN_LIFETIME, WebUser, csrf_ok, csrf_token, web_origin
from tests.fakes import EN
from tests.test_api import ALERT
from tests.test_web_actions import LOGIN, ORIGIN, client, incident, make, token_of  # noqa: F401  (fixture)


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("http://ops.example.com", ("http", "ops.example.com")),
        ("http://ops.example.com:80/", ("http", "ops.example.com")),
        ("https://ops.example.com:443/path?q=1", ("https", "ops.example.com")),
        ("HTTPS://OPS.Example.COM", ("https", "ops.example.com")),
        ("https://ops.example.com:80", ("https", "ops.example.com:80")),  # not the default of https
        ("http://ops.example.com:443", ("http", "ops.example.com:443")),
        ("http://ops.example.com:8030", ("http", "ops.example.com:8030")),
        ("https://user:secret@ops.example.com", ("https", "ops.example.com")),
        ("http://[::1]:80", ("http", "[::1]")),
        ("", ("", "")),
    ],
)
def test_the_origin_of_base_url_is_written_as_a_browser_writes_it(base_url, expected) -> None:
    assert web_origin(base_url) == expected


@pytest.mark.parametrize("base_url", ["http://testserver:80", "http://TestServer/", "http://testserver/ops"])
def test_a_base_url_with_a_default_port_a_path_or_capitals_still_matches(database_url, sessions, base_url) -> None:
    with TestClient(make(database_url, base_url=base_url)) as browser:
        browser.post("/api/v2/alerts", json=[ALERT])
        token = token_of(browser.get("/incidents/1/do/ack", headers=LOGIN).text)
        response = browser.post(
            "/incidents/1/do/ack", data={"token": token}, headers={**LOGIN, **ORIGIN}, follow_redirects=False
        )

    assert response.status_code == 303


@pytest.mark.parametrize("host", ["evil.example", "testserver.evil.example", "testserver:8030"])
def test_a_foreign_host_gets_no_buttons_and_no_press(client, host) -> None:  # noqa: F811
    token = token_of(client.get("/incidents/1/do/ack", headers=LOGIN).text)
    rebound = {**LOGIN, "Host": host, "Origin": f"http://{host}"}  # DNS rebinding: Origin and Host agree

    page = client.get("/incidents/1", headers=rebound).text
    confirm = client.get("/incidents/1/do/ack", headers=rebound)
    send = client.post("/incidents/1/do/ack", data={"token": token}, headers=rebound)

    assert "/do/ack" not in page and EN.t("web.actions.wrong_host") in page
    assert confirm.status_code == 403 and confirm.json()["detail"] == EN.t("web.actions.wrong_host")
    assert send.status_code == 403
    assert incident(client).acked_by is None


def test_the_host_is_compared_without_case(client) -> None:  # noqa: F811
    assert client.get("/incidents/1/do/ack", headers={**LOGIN, "Host": "TestServer"}).status_code == 200


@pytest.mark.parametrize(
    "origin",
    [
        "https://testserver",  # another scheme
        "http://testserver:8030",
        "http://testserver/",
        "http://testserver.evil.example",
        "null",
        "",
    ],
)
def test_the_origin_must_be_the_origin_of_base_url(client, origin) -> None:  # noqa: F811
    token = token_of(client.get("/incidents/1/do/ack", headers=LOGIN).text)

    response = client.post("/incidents/1/do/ack", data={"token": token}, headers={**LOGIN, "Origin": origin})

    assert response.status_code == 403 and incident(client).acked_by is None


@pytest.mark.parametrize("login", ["", "   ", "a" * 201, "alice@example.com\tx"])
def test_an_empty_oversized_or_unprintable_login_is_no_identity(client, login) -> None:  # noqa: F811
    response = client.get("/incidents/1/do/ack", headers={"Tailscale-User-Login": login})

    assert response.status_code == 403 and response.json()["detail"] == EN.t("web.actions.no_identity")


def test_a_login_with_an_umlaut_that_is_not_listed_only_reads(client) -> None:  # noqa: F811
    headers = {"Tailscale-User-Login": "jürgen@example.com".encode("latin-1")}

    response = client.get("/incidents/1/do/ack", headers=headers)

    assert response.status_code == 403 and response.json()["detail"] == EN.t("web.actions.unknown_user")


# ---- the token ---------------------------------------------------------------------------------


class Time:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def time(self) -> float:
        return self.now


@pytest.fixture
def ticking(monkeypatch) -> Time:
    fake = Time()
    monkeypatch.setattr(identity, "time", fake)
    return fake


def request_with(key: bytes = b"k" * 32):
    return SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(csrf_key=key)))


ALICE_WEB = WebUser("alice@example.com", "U_ALICE")
SCOPE = "1/do/ack"


def test_a_token_lives_for_its_lifetime_and_no_longer(ticking) -> None:
    request = request_with()
    token = csrf_token(request, ALICE_WEB, SCOPE)

    assert csrf_ok(request, ALICE_WEB, SCOPE, token)
    ticking.now += TOKEN_LIFETIME
    assert csrf_ok(request, ALICE_WEB, SCOPE, token)
    ticking.now += 1
    assert not csrf_ok(request, ALICE_WEB, SCOPE, token)


def test_a_token_from_the_future_or_from_before_a_restart_is_refused(ticking) -> None:
    token = csrf_token(request_with(), ALICE_WEB, SCOPE)

    assert not csrf_ok(request_with(b"n" * 32), ALICE_WEB, SCOPE, token)
    ticking.now -= 5
    assert not csrf_ok(request_with(), ALICE_WEB, SCOPE, token)


@pytest.mark.parametrize(
    ("user", "scope"),
    [
        (WebUser("bob@example.com", "U_BOB"), SCOPE),
        (ALICE_WEB, "2/do/ack"),
        (ALICE_WEB, "1/do/silence_1h"),
        (ALICE_WEB, "1/approve/job-two"),
    ],
)
def test_a_token_is_bound_to_person_incident_and_action(ticking, user, scope) -> None:
    request = request_with()

    assert not csrf_ok(request, user, scope, csrf_token(request, ALICE_WEB, SCOPE))


def test_a_changed_or_malformed_token_is_refused(ticking) -> None:
    request = request_with()
    made, _, signature = csrf_token(request, ALICE_WEB, SCOPE).partition(".")
    ticking.now += 2
    broken = [
        "",
        ".",
        "x",
        signature,
        f"{made}.",
        f".{signature}",
        f"{int(made) + 1}.{signature}",  # a later time with the old signature
        "١٢.x",  # digits that are not ASCII
        "9" * 5000 + ".x",  # too long to be turned into a number
        f"-{made}.{signature}",
        f"{made}.{signature}ä",
    ]

    for given in broken:
        assert not csrf_ok(request, ALICE_WEB, SCOPE, given), given[:60]


def test_an_old_confirmation_page_cannot_be_sent(client, ticking) -> None:  # noqa: F811
    token = token_of(client.get("/incidents/1/do/ack", headers=LOGIN).text)
    ticking.now += TOKEN_LIFETIME + 1

    response = client.post("/incidents/1/do/ack", data={"token": token}, headers={**LOGIN, **ORIGIN})

    assert response.status_code == 403 and response.json()["detail"] == EN.t("web.actions.bad_token")
    assert incident(client).acked_by is None


def test_the_image_does_not_let_a_proxy_header_rewrite_the_peer() -> None:
    dockerfile = (Path(__file__).parent.parent / "Dockerfile").read_text(encoding="utf-8")
    [command] = re.findall(r"^CMD (\[.*\])$", dockerfile, re.MULTILINE)

    assert "--no-proxy-headers" in json.loads(command)
