"""Who is at the web UI, and the checks that make a button press safe.

Identity comes from the `Tailscale-User-Login` header that `tailscale serve` adds in front of the service. The header
is only read when WEB_TRUST_TAILSCALE_HEADERS is set, because on any other path a caller can write it themselves. The
login maps to a Slack user id (WEB_USERS); that id is the person an action is recorded for, and SLACK_ALLOWED_USERS
decides what they may do, exactly as in Slack.
"""

import hashlib
import hmac
import time
from dataclasses import dataclass
from urllib.parse import parse_qs, urlsplit

from fastapi import HTTPException, Request

LOGIN_HEADER = "tailscale-user-login"
MAX_LOGIN = 200
TOKEN_LIFETIME = 15 * 60  # seconds a confirmation page stays usable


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
    if not request.app.state.trust_tailscale_headers or not own_host(request):
        return None
    peer = request.client.host if request.client else ""
    if peer not in request.app.state.trusted_proxies:  # a direct caller can write the header itself
        return None
    login = request.headers.get(LOGIN_HEADER, "").strip()
    if not login or len(login) > MAX_LOGIN or not login.isprintable():
        return None
    return WebUser(login, request.app.state.web_users.get(login))


def web_origin(base_url: str) -> tuple[str, str]:
    """(scheme, host[:port]) of BASE_URL the way a browser writes it: lower case, without a default port."""
    parts = urlsplit(base_url)
    netloc = parts.netloc.rpartition("@")[2].lower()
    default = {"https": ":443", "http": ":80"}.get(parts.scheme, "")
    return parts.scheme, netloc.removesuffix(default) if default else netloc


def own_host(request: Request) -> bool:
    """Whether the visitor asked for the name of BASE_URL. A page of another site that points its own name at this
    service (DNS rebinding) arrives with its own name here, and gets no identity."""
    host: str = request.headers.get("host", "").lower()
    return host == str(request.app.state.web_origin[1])


def access(request: Request) -> Access:
    state = request.app.state
    if not state.web_actions:
        return Access(None, False, "web.actions.off")
    user = identify(request)
    if user is None:
        wrong_host = state.trust_tailscale_headers and not own_host(request)
        return Access(None, False, "web.actions.wrong_host" if wrong_host else "web.actions.no_identity")
    if user.slack_id is None:
        return Access(user, False, "web.actions.unknown_user")
    if user.slack_id not in state.settings.slack_allowed_users:  # no buttons that would only be refused
        return Access(user, False, "web.actions.not_allowed")
    return Access(user, True)


def require_access(request: Request) -> tuple[WebUser, str]:
    """The visitor who may press, with their Slack id; else 403."""
    granted = access(request)
    if not granted.can_act or granted.user is None or granted.user.slack_id is None:
        raise HTTPException(status_code=403, detail=request.app.state.locale.t(granted.reason))
    return granted.user, granted.user.slack_id


def _signature(request: Request, user: WebUser, scope: str, made: int) -> str:
    message = f"{user.login}|{scope}|{made}".encode()
    return hmac.new(request.app.state.csrf_key, message, hashlib.sha256).hexdigest()


def csrf_token(request: Request, user: WebUser, scope: str) -> str:
    """A token for one person and one thing to do, valid for TOKEN_LIFETIME and until a restart."""
    made = int(time.time())
    return f"{made}.{_signature(request, user, scope, made)}"


def csrf_ok(request: Request, user: WebUser, scope: str, given: str) -> bool:
    made_text, _, signature = given.partition(".")
    if not (made_text.isascii() and made_text.isdecimal() and len(made_text) <= 12):
        return False
    made = int(made_text)
    expected = _signature(request, user, scope, made)
    return hmac.compare_digest(signature.encode(), expected.encode()) and 0 <= time.time() - made <= TOKEN_LIFETIME


def same_origin(request: Request) -> bool:
    origin = request.headers.get("origin")
    return bool(origin) and urlsplit(origin).netloc == request.headers.get("host")


def require_own_origin(request: Request) -> None:
    """A press must come from a page of BASE_URL: Origin and Host alone would also agree under DNS rebinding."""
    scheme, netloc = request.app.state.web_origin
    if request.headers.get("origin", "").lower() != f"{scheme}://{netloc}" or not own_host(request):
        raise HTTPException(status_code=403, detail="cross-site request refused")


async def read_form(request: Request, limit: int = 8 * 1024) -> dict[str, str]:
    """The fields of a small urlencoded form, first value of each."""
    body = await request.body()
    if len(body) > limit:
        raise HTTPException(status_code=413)
    return {key: values[0] for key, values in parse_qs(body.decode("utf-8", "replace")).items()}
