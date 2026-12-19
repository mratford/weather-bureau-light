"""Tests for the logging setup and its redaction of request details."""

from __future__ import annotations

import logging

import pytest

from weather_bureau_light.datahub import AuthError, DataHubError
from weather_bureau_light.logs import QUIET_LOGGERS, StripQueryString, configure_logging, describe


@pytest.fixture
def restore_logging():
    """Undo the logger levels and filters that configure_logging() changes."""
    loggers = [logging.getLogger(name) for name in (*QUIET_LOGGERS, "werkzeug")]
    saved = [(logger, logger.level, list(logger.filters)) for logger in loggers]
    yield
    for logger, level, filters in saved:
        logger.setLevel(level)
        logger.filters[:] = filters


def request_line_record(request_line: str) -> logging.LogRecord:
    """Shape a record like werkzeug's access log entry."""
    return logging.LogRecord(
        name="werkzeug",
        level=logging.INFO,
        pathname=__file__,
        lineno=0,
        msg='127.0.0.1 - - [01/Jan/2026 10:00:00] "%s" %s -\n',
        args=(request_line, "200"),
        exc_info=None,
    )


@pytest.mark.parametrize(
    "request_line, expected",
    [
        ("GET /search?q=MARKERTOWN HTTP/1.1", "GET /search HTTP/1.1"),
        ("GET /search?q=a&b=c%20d HTTP/1.1", "GET /search HTTP/1.1"),
        ("GET /forecast/00350584?date=2026-08-15&name=X HTTP/1.1", "GET /forecast/00350584 HTTP/1.1"),
        ("GET /healthz HTTP/1.1", "GET /healthz HTTP/1.1"),
        # The development server wraps the request line in colour codes.
        ("\x1b[1mGET /search?q=MARKERTOWN HTTP/1.1\x1b[0m", "\x1b[1mGET /search HTTP/1.1\x1b[0m"),
    ],
)
def test_the_werkzeug_filter_strips_query_strings_from_request_lines(request_line, expected):
    record = request_line_record(request_line)
    assert StripQueryString().filter(record) is True
    message = record.getMessage()
    assert expected in message
    assert "?" not in message
    assert "MARKERTOWN" not in message


def test_the_werkzeug_filter_leaves_other_messages_alone():
    record = logging.LogRecord(
        "werkzeug", logging.INFO, __file__, 0, "Is this a question? %s", ("yes",), None
    )
    StripQueryString().filter(record)
    assert record.getMessage() == "Is this a question? yes"


def test_configure_logging_filters_the_werkzeug_logger_once(restore_logging):
    configure_logging("INFO")
    configure_logging("INFO")
    filters = [f for f in logging.getLogger("werkzeug").filters if isinstance(f, StripQueryString)]
    assert len(filters) == 1


@pytest.mark.parametrize("root_level", ["DEBUG", "INFO", "WARNING"])
def test_configure_logging_keeps_http_client_request_lines_out(restore_logging, root_level):
    """httpx logs the full URL of every request at INFO, and URLs carry postcodes."""
    configure_logging(root_level)
    for name in ("httpx", "httpcore"):
        logger = logging.getLogger(name)
        assert logger.level == logging.WARNING
        assert not logger.isEnabledFor(logging.INFO)


def test_describe_gives_type_category_and_status_but_not_the_message():
    assert describe(AuthError("SECRET url https://x", status=403)) == (
        "AuthError category=auth status=403"
    )
    assert describe(DataHubError("SECRET", category="network")) == "DataHubError category=network"
    assert describe(RuntimeError("SECRET")) == "RuntimeError"
