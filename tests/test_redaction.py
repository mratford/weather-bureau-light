"""Fake sensitive values must not reach any response body or log record."""

from __future__ import annotations

import dataclasses
import logging
import threading
import time
import urllib.request

import httpx
import pytest
from werkzeug.serving import make_server

from weather_bureau_light.config import DEFAULT_TRUSTED_ORIGINS, Config
from weather_bureau_light.logs import QUIET_LOGGERS, configure_logging
from weather_bureau_light.origins import origin_set

from bpf_fixtures import PLACES_RESPONSE
from conftest import geocoder_handler
from real_stack import provider_ok

KEY = "SECRET-KEY-MARKER"
PROVIDER_URL = "PROVIDER-URL-MARKER"
UPSTREAM_TEXT = "EXCEPTION-TEXT-MARKER"
SEARCH = "MARKERTOWN"
POSTCODE = "ZZ9 9ZZ"
CONFIGURED_SITE = "CONFIGURED-SITE-MARKER"

MARKERS = (KEY, PROVIDER_URL, UPSTREAM_TEXT, SEARCH, POSTCODE, POSTCODE.replace(" ", ""), CONFIGURED_SITE)
# A results page repeats what the user searched for, so only these may appear in one.
ECHOED_BY_SEARCH = (SEARCH, POSTCODE)


@pytest.fixture
def capture(caplog):
    """Capture every logger at DEBUG, then apply the application's logging setup."""
    loggers = [logging.getLogger(name) for name in (*QUIET_LOGGERS, "werkzeug")]
    saved = [(logger, logger.level, list(logger.filters)) for logger in loggers]
    caplog.set_level(logging.DEBUG)
    for logger in loggers:
        caplog.set_level(logging.DEBUG, logger=logger.name)
    # Run as the service does with WBL_LOG_LEVEL=DEBUG. This lowers httpx and httpcore
    # back to WARNING, so their request lines stay out.
    configure_logging("DEBUG")
    yield caplog
    for logger, level, filters in saved:
        logger.setLevel(level)
        logger.filters[:] = filters


def marker_config(config: Config, tmp_path, name: str, default_site: str | None) -> Config:
    return dataclasses.replace(
        config,
        api_key=KEY,
        base_url=f"https://example.invalid/{PROVIDER_URL}",
        cache_dir=tmp_path / name,
        default_site=default_site,
        trusted_origins=DEFAULT_TRUSTED_ORIGINS | origin_set(["https://example.invalid"]),
    )


def marker_geocoder(resolve_default: bool):
    """A geocoder that fails with the markers in its errors when they are searched for."""

    def handler(request: httpx.Request) -> httpx.Response:
        query = (request.url.params.get("q") or "").lower()
        if "markertown-503" in query:
            return httpx.Response(503, text=UPSTREAM_TEXT)
        if "markertown" in query or request.url.path.endswith("ZZ99ZZ"):
            raise httpx.ConnectError(f"{UPSTREAM_TEXT} {request.url}", request=request)
        if "configured-site-marker" in query:
            matches = PLACES_RESPONSE["result"][:1] if resolve_default else []
            return httpx.Response(200, json={"status": 200, "result": matches})
        return geocoder_handler(request)

    return handler


def provider_failing(status: int):
    return lambda request: httpx.Response(status, text=UPSTREAM_TEXT)


def scan(label: str, text: str, allowed: tuple[str, ...] = ()) -> None:
    for marker in MARKERS:
        if marker not in allowed:
            assert marker not in text, f"{marker} leaked into {label}"


def test_no_marker_reaches_a_response_or_a_log(make_stack, config, tmp_path, monkeypatch, capture):
    from weather_bureau_light.config import ConfigError

    monkeypatch.setattr(time, "sleep", lambda s: None)
    responses: list[tuple[str, httpx.Response | object, tuple[str, ...]]] = []

    def visit(stack, label, path, allowed=()):
        response = stack.client.get(path)
        responses.append((label, response, allowed))
        return response

    # A working provider, with a default location that resolves by search.
    working = make_stack(
        provider=provider_ok,
        geocoder=marker_geocoder(resolve_default=True),
        config=marker_config(config, tmp_path, "working", CONFIGURED_SITE),
    )
    visit(working, "search", f"/search?q={SEARCH}", ECHOED_BY_SEARCH)
    visit(working, "search upstream error", f"/search?q={SEARCH}-503", ECHOED_BY_SEARCH)
    visit(working, "postcode search", f"/search?q={POSTCODE.replace(' ', '+')}", ECHOED_BY_SEARCH)
    assert visit(working, "default site", "/").status_code == 302
    assert visit(working, "forecast", "/forecast/00350584").status_code == 200

    # The configured location matches nothing, so the default is used.
    unresolved = make_stack(
        provider=provider_ok,
        geocoder=marker_geocoder(resolve_default=False),
        config=marker_config(config, tmp_path, "unresolved", CONFIGURED_SITE),
    )
    assert visit(unresolved, "unresolved default site", "/").status_code == 302

    # Failures in routes that have already worked.
    def config_failure(site_id):
        raise ConfigError(f"{KEY} {CONFIGURED_SITE} {UPSTREAM_TEXT}")

    def unexpected_failure(site):
        raise RuntimeError(f"{KEY} {PROVIDER_URL} {UPSTREAM_TEXT} {SEARCH}")

    with monkeypatch.context() as patch:
        patch.setattr(working.service, "site", config_failure)
        assert visit(working, "config error", "/forecast/00350584").status_code == 500
    with monkeypatch.context() as patch:
        patch.setattr(working.service, "forecast", unexpected_failure)
        assert visit(working, "unexpected error", "/forecast/00350584").status_code == 500
    visit(working, "healthz after success", "/healthz")

    # A provider that rejects the key, and one that is failing.
    for status in (403, 500):
        failing = make_stack(
            provider=provider_failing(status),
            geocoder=marker_geocoder(resolve_default=True),
            config=marker_config(config, tmp_path, f"failing-{status}", CONFIGURED_SITE),
        )
        assert visit(failing, f"forecast {status}", "/forecast/00350584").status_code == 502
        assert visit(failing, f"default site {status}", "/").status_code == 502
        assert visit(failing, f"healthz {status}", "/healthz").status_code == 503

    for label, response, allowed in responses:
        scan(f"{label} body", response.get_data(as_text=True), allowed)
        scan(f"{label} headers", str(response.headers), allowed)
    scan("the logs", capture.text)

    # The logs still say what kind of failure it was.
    assert "category=auth status=403" in capture.text
    assert "category=server_error status=500" in capture.text
    assert "category=network" in capture.text or "ConnectError" in capture.text
    assert "geocoder returned HTTP 503" in capture.text
    assert "WBL_DEFAULT_SITE matched no site" in capture.text
    assert "WBL_DEFAULT_SITE resolved" in capture.text
    assert "RuntimeError" in capture.text


def test_the_development_server_access_log_has_no_query_strings(
    make_stack, config, tmp_path, capture
):
    stack = make_stack(
        geocoder=marker_geocoder(resolve_default=True),
        config=marker_config(config, tmp_path, "served", None),
    )
    server = make_server("127.0.0.1", 0, stack.app, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        base = f"http://127.0.0.1:{server.server_port}"
        for path in (f"/search?q={SEARCH}", "/search?q=ZZ9+9ZZ", "/healthz"):
            urllib.request.urlopen(base + path).read()
    finally:
        server.shutdown()
        thread.join()
        server.server_close()

    access = [r.getMessage() for r in capture.records if r.name == "werkzeug"]
    assert any("GET /search HTTP/1.1" in line for line in access), access
    scan("the access log", "\n".join(access))


def test_the_unconfigured_http_client_would_log_the_search(make_stack, config, tmp_path, caplog):
    """A control: without the logging setup, httpx records the postcode in a URL."""
    stack = make_stack(
        geocoder=marker_geocoder(resolve_default=True),
        config=marker_config(config, tmp_path, "control", None),
    )
    httpx_logger = logging.getLogger("httpx")
    saved = httpx_logger.level
    httpx_logger.setLevel(logging.INFO)
    try:
        with caplog.at_level(logging.INFO, logger="httpx"):
            stack.client.get("/search?q=CM14+4BX")
    finally:
        httpx_logger.setLevel(saved)
    assert "HTTP Request" in caplog.text and "CM144BX" in caplog.text
