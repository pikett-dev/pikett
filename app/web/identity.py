"""Who is at the web UI, and the checks that make a button press safe.

Identity comes from the `Tailscale-User-Login` header that `tailscale serve` adds in front of the service. The header
is only read when WEB_TRUST_TAILSCALE_HEADERS is set, because on any other path a caller can write it themselves. The
login maps to a Slack user id (WEB_USERS); that id is the person an action is recorded for, and SLACK_ALLOWED_USERS
decides what they may do, exactly as in Slack.
"""

import hashlib
import hmac
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException, Request

LOGIN_HEADER = "tailscale-user-login"
MAX_LOGIN = 200


@dataclass(frozen=True)
class WebUser:
    login: str
    slack_id: str | None  # None: the login is not in WEB_USERS, so the person may read only


@dataclass(frozen=True)
class Access:
    """What the page may offer the visitor: buttons when `can_act`, else `reason` is the i18n key that says why not."""

    user: WebUser | None
    can_act: bool
    reason: str = ""


def identify(request: Request) -> WebUser | None:
    if not request.app.state.trust_tailscale_headers:
        return None
    peer = request.client.host if request.client else ""
    if peer not in request.app.state.trusted_proxies:  # a direct caller can write the header itself
        return None
    login = request.headers.get(LOGIN_HEADER, "").strip()
    if not login or len(login) > MAX_LOGIN or not login.isprintable():
        return None
    return WebUser(login, request.app.state.web_users.get(login))


def access(request: Request) -> Access:
    state = request.app.state
    if not state.web_actions:
        return Access(None, False, "web.actions.off")
    user = identify(request)
    if user is None:
        return Access(None, False, "web.actions.no_identity")
    if user.slack_id is None:
        return Access(user, False, "web.actions.unknown_user")
    return Access(user, True)


def csrf_token(request: Request, user: WebUser, scope: str) -> str:
    """A token for one person and one thing to do (`ack:12`), valid until the service restarts."""
    message = f"{user.login}|{scope}".encode()
    return hmac.new(request.app.state.csrf_key, message, hashlib.sha256).hexdigest()


def csrf_ok(request: Request, user: WebUser, scope: str, given: str) -> bool:
    return hmac.compare_digest(given.encode(), csrf_token(request, user, scope).encode())


def same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    return bool(origin) and urlsplit(origin).netloc == request.headers.get("host")


def require_same_origin(request: Request) -> None:
    if not same_origin(request):
        raise HTTPException(status_code=403, detail="cross-site request refused")


async def read_form(request: Request, limit: int = 8 * 1024) -> dict[str, str]:
    """The fields of a small urlencoded form, first value of each."""
    body = await request.body()
    if len(body) > limit:
        raise HTTPException(status_code=413)
    return {key: values[0] for key, values in parse_qs(body.decode("utf-8", "replace")).items()}
