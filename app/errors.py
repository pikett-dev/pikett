"""Errors whose message a person reads (Slack answer, web form): a code and values, translated when shown."""

from typing import Any
from zoneinfo import ZoneInfo

from app.i18n import Locale

_ENGLISH = Locale("en", ZoneInfo("UTC"))


class UserError(ValueError):
    """`code` names a text `error.<code>` in en.json and de.json; `str(error)` is the English text (for logs and tests),
    `error.text(locale)` the text in the language of the installation."""

    def __init__(self, code: str, **params: Any) -> None:
        self.code = code
        self.params = params
        super().__init__(self.text(_ENGLISH))

    def text(self, locale: Locale) -> str:
        return locale.t(f"error.{self.code}", **self.params)
