"""Keeps secrets out of the access log: a webhook token in a query string (`?token=...`)."""

import logging
import re

_TOKEN = re.compile(r"([?&]token=)[^\s&\"']+")


class MaskTokens(logging.Filter):
    """uvicorn logs `POST /path?token=<secret> HTTP/1.1`; the secret becomes `***`."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_TOKEN.sub(r"\1***", a) if isinstance(a, str) else a for a in record.args)
        if isinstance(record.msg, str):
            record.msg = _TOKEN.sub(r"\1***", record.msg)
        return True


def mask_tokens_in_access_logs() -> None:
    for name in ("uvicorn.access", "uvicorn"):
        logging.getLogger(name).addFilter(MaskTokens())
