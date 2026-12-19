"""Logging setup that keeps request details out of the logs.

Logs carry exception types, failure categories and status codes. Location searches,
postcodes, headers, full URLs and provider response text stay out of them.
"""

from __future__ import annotations

import logging
import re

LOG_FORMAT = "%(levelname)s %(name)s: %(message)s"

# Libraries that log full request URLs at INFO, which include postcodes and searches.
QUIET_LOGGERS = ("httpx", "httpcore")

# A query string, which ends at whitespace or at the escape code that closes werkzeug's
# colouring of the request line.
_QUERY = re.compile(r"\?[^\s\x1b]*")


def describe(exc: BaseException) -> str:
    """Return the exception type with its safe category and status, never its message."""
    parts = [type(exc).__name__]
    category = getattr(exc, "category", None)
    if category:
        parts.append(f"category={category}")
    status = getattr(exc, "status", None)
    if status is not None:
        parts.append(f"status={status}")
    return " ".join(parts)


class StripQueryString(logging.Filter):
    """Remove query strings from the request lines in the development server's log."""

    @staticmethod
    def _strip(value: object) -> object:
        if isinstance(value, str) and " HTTP/" in value:
            return _QUERY.sub("", value)
        return value

    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = self._strip(record.msg)
        if isinstance(record.args, tuple):
            record.args = tuple(self._strip(arg) for arg in record.args)
        return True


def configure_logging(level: str | int = "INFO") -> None:
    """Configure the root logger and silence the loggers that record request URLs."""
    logging.basicConfig(level=level, format=LOG_FORMAT)
    # Set these explicitly so the root level does not switch them back to INFO.
    for name in QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    werkzeug = logging.getLogger("werkzeug")
    if not any(isinstance(f, StripQueryString) for f in werkzeug.filters):
        werkzeug.addFilter(StripQueryString())
