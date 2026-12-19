"""Tests for fetching and filtering NSWWS warnings."""

from __future__ import annotations

from dataclasses import replace

import httpx
import pytest

from weather_bureau_light.config import DEFAULT_TRUSTED_ORIGINS, NSWWS_BASE_URL
from weather_bureau_light.service import ForecastService
from weather_bureau_light.sites import Site
from weather_bureau_light.warnings import WarningsClient, WarningsError, _point_in_geometry

from http_recorder import Recorder


ISSUED_URL = "https://example.invalid/nswws/v1.1/objects/issued/current"
FEED = f'''<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <link rel="related" href="{ISSUED_URL}" />
</feed>'''


def warning_document():
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "MultiPolygon",
                    "coordinates": [[[
                        [-1, 51], [1, 51], [1, 52], [-1, 52], [-1, 51]
                    ]]],
                },
                "properties": {
                    "warningStatus": "ISSUED",
                    "warningLevel": "YELLOW",
                    "weatherType": ["RAIN"],
                    "warningHeadline": "Heavy rain may cause disruption",
                    "validFromDate": "2026-09-09T12:00:00Z",
                    "validToDate": "2026-09-09T20:00:00Z",
                    "warningFurtherDetails": "Persistent rain is expected.",
                    "whatToExpect": ["Some surface water."],
                    "whatShouldIDo": "Take care when travelling.",
                },
            }
        ],
    }


def test_warning_client_uses_apikey_and_selects_site(config):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["apikey"] = request.headers.get("apikey")
        if request.url.path.endswith("/objects/feed"):
            return httpx.Response(200, text=FEED)
        return httpx.Response(200, json=warning_document())

    config = replace(
        config, nswws_api_key="test-key", nswws_base_url="https://example.invalid/nswws/v1.1"
    )
    client = WarningsClient(
        config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    warnings = client.for_site(51.62, 0.3088)
    assert seen["apikey"] == "test-key"
    assert len(warnings) == 1
    assert warnings[0].headline == "Heavy rain may cause disruption"
    assert warnings[0].weather_label == "Rain"


def test_warning_outside_current_site_is_not_rendered(config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/feed"):
            return httpx.Response(200, text=FEED)
        return httpx.Response(200, json=warning_document())

    config = replace(
        config, nswws_api_key="test-key", nswws_base_url="https://example.invalid/nswws/v1.1"
    )
    client = WarningsClient(
        config,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert client.for_site(55.0, 0.0) == []


def test_no_key_makes_no_network_request(config):
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("warnings API should be disabled without its key")

    client = WarningsClient(config, client=httpx.Client(transport=httpx.MockTransport(handler)))
    assert client.for_site(51.62, 0.3088) == []


HOST = "data.hub.api.metoffice.gov.uk"
ISSUED_PATH = "/nswws/v1.1/objects/issued/current"


def feed_with(href: str) -> str:
    return f'''<?xml version="1.0"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <link rel="related" href="{href}" />
</feed>'''


@pytest.fixture
def live_config(config):
    return replace(
        config,
        nswws_api_key="test-nswws-key",
        nswws_base_url=NSWWS_BASE_URL,
        trusted_origins=DEFAULT_TRUSTED_ORIGINS,
    )


def warnings_recorder(href: str) -> Recorder:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/objects/feed"):
            return httpx.Response(200, text=feed_with(href))
        if request.url.host == HOST:
            return httpx.Response(200, json=warning_document())
        return httpx.Response(200, json={"type": "FeatureCollection", "features": []})

    return Recorder(handler)


@pytest.mark.parametrize(
    "href",
    [
        f"https://{HOST}{ISSUED_PATH}",
        f"https://{HOST.upper()}:443{ISSUED_PATH}",
        ISSUED_PATH,
        "issued/current",
    ],
)
def test_allowed_related_links_are_requested_with_the_key(live_config, href):
    recorder = warnings_recorder(href)
    client = WarningsClient(live_config, client=recorder.client())
    assert len(client.for_site(51.62, 0.3088)) == 1
    assert len(recorder.seen) == 2
    assert recorder.seen[1].origin == ("https", HOST, 443)
    assert all(s.has_key for s in recorder.seen)
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


@pytest.mark.parametrize(
    "href",
    [
        f"http://{HOST}{ISSUED_PATH}",
        f"https://{HOST}:8443{ISSUED_PATH}",
        "https://evil.example/issued",
        f"https://{HOST}.evil.example/issued",
        f"https://{HOST}@evil.example/issued",
        f"https://user:pass@{HOST}{ISSUED_PATH}",
        "//evil.example/issued",
        "ftp://evil.example/issued",
        "https://xn--data-hub.example/issued",
    ],
)
def test_rejected_related_links_are_never_requested(live_config, href):
    recorder = warnings_recorder(href)
    client = WarningsClient(live_config, client=recorder.client())
    with pytest.raises(WarningsError, match="rejected"):
        client.for_site(51.62, 0.3088)
    assert len(recorder.seen) == 1, "only the feed itself may be requested"
    recorder.assert_never_requested("evil.example")
    recorder.assert_never_requested("xn--data-hub")
    recorder.assert_never_requested(":8443")
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_rejected_link_leaves_the_forecast_without_warnings(live_config, fake_client):
    recorder = warnings_recorder("https://evil.example/issued")
    service = ForecastService(
        live_config, client=fake_client, warnings_client=WarningsClient(live_config, recorder.client())
    )
    site = Site(id="1", latitude=51.62, longitude=0.3088, name="x")
    assert service.warnings(site) == []
    recorder.assert_never_requested("evil.example")


def test_forecast_page_renders_when_the_warning_link_is_rejected(
    live_config, fake_client, geocoder, monkeypatch
):
    from conftest import TEST_NOW
    from weather_bureau_light import model
    from weather_bureau_light.app import create_app

    recorder = warnings_recorder("https://evil.example/issued")
    service = ForecastService(
        live_config,
        client=fake_client,
        geocoder=geocoder,
        warnings_client=WarningsClient(live_config, recorder.client()),
    )
    monkeypatch.setattr(model, "_now", lambda tz: TEST_NOW.astimezone(tz))
    app = create_app(config=live_config, service=service)
    app.config["TESTING"] = True
    response = app.test_client().get("/forecast/00350584")
    assert response.status_code == 200
    assert "Met Office Weather Warnings" not in response.get_data(as_text=True)
    assert len(recorder.seen) == 1
    recorder.assert_never_requested("evil.example")


def test_feed_redirect_to_another_origin_is_not_followed(live_config):
    recorder = Recorder(
        lambda r: httpx.Response(302, headers={"location": "https://evil.example/feed"})
    )
    client = WarningsClient(live_config, client=recorder.client())
    with pytest.raises(WarningsError, match="Refusing"):
        client.for_site(51.62, 0.3088)
    assert len(recorder.seen) == 1
    recorder.assert_never_requested("evil.example")


def test_same_origin_redirect_for_the_snapshot_is_followed_with_the_key(live_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/objects/feed"):
            return httpx.Response(200, text=feed_with(ISSUED_PATH))
        if request.url.path == ISSUED_PATH:
            return httpx.Response(307, headers={"location": "/nswws/v1.1/objects/issued/v2"})
        return httpx.Response(200, json=warning_document())

    recorder = Recorder(handler)
    client = WarningsClient(live_config, client=recorder.client())
    assert len(client.for_site(51.62, 0.3088)) == 1
    assert len(recorder.seen) == 3
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)
    assert all(s.has_key for s in recorder.seen)


def test_redirect_loop_for_the_snapshot_fails(live_config):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/objects/feed"):
            return httpx.Response(200, text=feed_with(ISSUED_PATH))
        return httpx.Response(302, headers={"location": ISSUED_PATH})

    recorder = Recorder(handler)
    client = WarningsClient(live_config, client=recorder.client())
    with pytest.raises(WarningsError, match="redirects"):
        client.for_site(51.62, 0.3088)
    assert len(recorder.seen) == 5


def test_untrusted_base_url_makes_no_request(live_config):
    config = replace(live_config, nswws_base_url="https://evil.example/nswws/v1.1")
    recorder = warnings_recorder(ISSUED_PATH)
    client = WarningsClient(config, client=recorder.client())
    with pytest.raises(WarningsError):
        client.for_site(51.62, 0.3088)
    assert recorder.seen == []


def test_listed_origin_receives_the_warnings_key(live_config):
    from weather_bureau_light.origins import origin_set

    config = replace(
        live_config,
        nswws_base_url="https://proxy.example:8443/nswws/v1.1",
        trusted_origins=DEFAULT_TRUSTED_ORIGINS | origin_set(["https://proxy.example:8443"]),
    )
    recorder = warnings_recorder("/nswws/v1.1/objects/issued/current")
    client = WarningsClient(config, client=recorder.client())
    client.for_site(51.62, 0.3088)
    assert {s.origin for s in recorder.seen} == {("https", "proxy.example", 8443)}
    assert all(s.has_key for s in recorder.seen)


def test_default_client_keeps_the_key_out_of_its_default_headers_and_does_not_redirect(live_config):
    client = WarningsClient(live_config)
    assert "apikey" not in client._client.headers
    assert client._client.follow_redirects is False


def test_disabled_warnings_make_no_warning_requests(live_config):
    recorder = warnings_recorder(ISSUED_PATH)
    config = replace(live_config, nswws_api_key="")
    client = WarningsClient(config, client=recorder.client())
    assert client.for_site(51.62, 0.3088) == []
    assert recorder.seen == []


def test_point_in_multipolygon_respects_holes():
    geometry = {
        "type": "MultiPolygon",
        "coordinates": [[
            [[0, 0], [10, 0], [10, 10], [0, 10], [0, 0]],
            [[4, 4], [6, 4], [6, 6], [4, 6], [4, 4]],
        ]],
    }
    assert _point_in_geometry(2, 2, geometry)
    assert not _point_in_geometry(5, 5, geometry)


@pytest.mark.parametrize(
    "response, category, status",
    [
        (httpx.Response(401, text="EXCEPTION-TEXT-MARKER"), "auth", 401),
        (httpx.Response(429), "rate_limited", 429),
        (httpx.Response(503, text="EXCEPTION-TEXT-MARKER"), "server_error", 503),
        (httpx.Response(418), "bad_response", 418),
    ],
)
def test_warning_failures_carry_a_safe_category_and_status(
    live_config, response, category, status
):
    client = WarningsClient(live_config, Recorder(lambda r: response).client())
    with pytest.raises(WarningsError) as raised:
        client.for_site(51.62, 0.3088)
    assert raised.value.category == category
    assert raised.value.status == status


def test_unreachable_warnings_service_is_a_network_failure(live_config):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("EXCEPTION-TEXT-MARKER", request=request)

    client = WarningsClient(live_config, Recorder(handler).client())
    with pytest.raises(WarningsError) as raised:
        client.for_site(51.62, 0.3088)
    assert raised.value.category == "network"


def test_warning_outage_logs_the_category_not_the_message(live_config, fake_client, caplog):
    import logging

    recorder = Recorder(lambda r: httpx.Response(403, text="EXCEPTION-TEXT-MARKER"))
    service = ForecastService(
        live_config, client=fake_client, warnings_client=WarningsClient(live_config, recorder.client())
    )
    site = Site(id="1", latitude=51.62, longitude=0.3088, name="x")
    with caplog.at_level(logging.DEBUG, logger="weather_bureau_light"):
        assert service.warnings(site) == []
    assert "category=auth status=403" in caplog.text
    assert "MARKER" not in caplog.text
    assert "nswws" not in caplog.text.lower()
