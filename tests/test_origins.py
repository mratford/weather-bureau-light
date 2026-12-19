"""Tests for the origin checks that keep credentials on trusted HTTPS origins."""

from __future__ import annotations

import httpx
import pytest

from weather_bureau_light.config import DEFAULT_ORIGIN, DEFAULT_TRUSTED_ORIGINS
from weather_bureau_light.origins import (
    RedirectLimitError,
    UntrustedOriginError,
    check_url,
    get_trusted,
    parse_origin,
    parse_trusted_origin,
)

HOST = "data.hub.api.metoffice.gov.uk"
ALLOWED = DEFAULT_TRUSTED_ORIGINS


def test_origin_is_scheme_host_and_effective_port():
    assert parse_origin(f"https://{HOST}/a/b?c=d") == ("https", HOST, 443)
    assert parse_origin(f"https://{HOST}:443/") == ("https", HOST, 443)
    assert parse_origin(f"https://{HOST}:8443/") == ("https", HOST, 8443)


def test_default_origin_matches_the_documented_host():
    assert parse_origin(DEFAULT_ORIGIN) == ("https", HOST, 443)
    assert ALLOWED == {("https", HOST, 443)}


@pytest.mark.parametrize(
    "url",
    [
        f"https://{HOST}/x",
        f"https://{HOST}:443/x",
        f"HTTPS://{HOST.upper()}/x",
        f"https://{HOST.upper()}:443/x",
    ],
)
def test_allowed_urls(url):
    assert str(check_url(url, ALLOWED)).startswith("https://")


@pytest.mark.parametrize(
    "url",
    [
        f"http://{HOST}/x",
        f"https://{HOST}:8443/x",
        f"https://{HOST}.evil.example/x",
        f"https://{HOST}@evil.example/x",
        f"https://user:pass@{HOST}/x",
        f"https://user@{HOST}/x",
        f"https://evil.example/{HOST}",
        f"https://{HOST}\\@evil.example/x",
        f"https://{HOST}./x",
        "https://evil.example/x",
        "https:///x",
        "//evil.example/x",
        "/relative/only",
        "ftp://evil.example/x",
        "",
        f"https://{HOST}\t/x",
        "https://xn--data-hub.example/x",
        "https://xn--data-hub.example:8443/x",
    ],
)
def test_rejected_urls(url):
    with pytest.raises(UntrustedOriginError):
        check_url(url, ALLOWED)


BASE = f"https://{HOST}/nswws/v1.1/objects/feed"


@pytest.mark.parametrize(
    ("link", "resolved"),
    [
        ("/nswws/v1.1/objects/issued", f"https://{HOST}/nswws/v1.1/objects/issued"),
        ("issued", f"https://{HOST}/nswws/v1.1/objects/issued"),
        (f"https://{HOST}/other", f"https://{HOST}/other"),
        (f"https://{HOST}:443/other", f"https://{HOST}/other"),
    ],
)
def test_relative_links_resolve_onto_the_base_origin(link, resolved):
    assert str(check_url(link, ALLOWED, base=BASE)) == resolved


@pytest.mark.parametrize(
    "link",
    [
        "//evil.example/x",
        "http://" + HOST + "/x",
        f"https://{HOST}:8443/x",
        f"https://{HOST}.evil.example",
        f"https://{HOST}@evil.example",
        "https://evil.example/x",
        "https://xn--data-hub.example/x",
    ],
)
def test_links_leaving_the_base_origin_are_rejected(link):
    with pytest.raises(UntrustedOriginError):
        check_url(link, ALLOWED, base=BASE)


def test_invalid_idna_host_is_a_malformed_url_not_a_unicode_error():
    for call in (
        lambda: parse_origin("https://xn--data-hub.example/"),
        lambda: parse_trusted_origin("https://xn--data-hub.example"),
        lambda: check_url("https://xn--data-hub.example/", ALLOWED),
        lambda: check_url("//xn--data-hub.example/x", ALLOWED, base=BASE),
        lambda: check_url("https://xn--data-hub.example/x", ALLOWED, base=BASE),
    ):
        with pytest.raises(UntrustedOriginError, match="Malformed"):
            call()


def test_listed_origins_are_checked_like_urls():
    assert parse_trusted_origin(" https://Proxy.Example ") == ("https", "proxy.example", 443)
    assert parse_trusted_origin("https://proxy.example:8443/") == ("https", "proxy.example", 8443)
    for entry in [
        "http://proxy.example",
        "proxy.example",
        "https://user@proxy.example",
        "https://",
        "https://proxy.example/path",
        "https://proxy.example?x=1",
        "https://xn--data-hub.example",
    ]:
        with pytest.raises(UntrustedOriginError):
            parse_trusted_origin(entry)


def recording_client(handler):
    seen: list[tuple[str, bool]] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        seen.append((str(request.url), "apikey" in request.headers))
        return handler(request)

    return httpx.Client(transport=httpx.MockTransport(wrapped)), seen


def test_same_origin_redirect_is_followed_with_the_key():
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(302, headers={"location": "/final"})
        return httpx.Response(200, text="done")

    client, seen = recording_client(handler)
    response = get_trusted(client, f"https://{HOST}/start", ALLOWED, headers={"apikey": "k"})
    assert response.text == "done"
    assert seen == [(f"https://{HOST}/start", True), (f"https://{HOST}/final", True)]


def test_query_is_sent_once_and_not_repeated_on_redirects():
    def handler(request):
        if request.url.path == "/start":
            return httpx.Response(307, headers={"location": "/final?x=1"})
        return httpx.Response(200)

    client, seen = recording_client(handler)
    get_trusted(client, f"https://{HOST}/start", ALLOWED, headers={"apikey": "k"}, params={"a": "b"})
    assert [url for url, _ in seen] == [f"https://{HOST}/start?a=b", f"https://{HOST}/final?x=1"]


def test_redirect_to_another_origin_is_not_requested():
    def handler(request):
        return httpx.Response(302, headers={"location": "https://evil.example/steal"})

    client, seen = recording_client(handler)
    with pytest.raises(UntrustedOriginError):
        get_trusted(client, f"https://{HOST}/start", ALLOWED, headers={"apikey": "k"})
    assert [url for url, _ in seen] == [f"https://{HOST}/start"]


def test_untrusted_start_url_makes_no_request():
    client, seen = recording_client(lambda r: httpx.Response(200))
    with pytest.raises(UntrustedOriginError):
        get_trusted(client, "https://evil.example/x", ALLOWED, headers={"apikey": "k"})
    assert seen == []


def test_redirect_loop_fails_after_the_cap():
    client, seen = recording_client(lambda r: httpx.Response(302, headers={"location": "/loop"}))
    with pytest.raises(RedirectLimitError):
        get_trusted(client, f"https://{HOST}/loop", ALLOWED, headers={"apikey": "k"})
    assert len(seen) == 4  # The first request plus three redirects.


def test_chain_at_the_cap_succeeds_and_one_longer_fails():
    def handler(request):
        step = int(request.url.path.lstrip("/") or 0)
        if step < 4:
            return httpx.Response(302, headers={"location": f"/{step + 1}"})
        return httpx.Response(200)

    client, _ = recording_client(handler)
    assert get_trusted(client, f"https://{HOST}/1", ALLOWED, headers={}).status_code == 200
    with pytest.raises(RedirectLimitError):
        get_trusted(client, f"https://{HOST}/0", ALLOWED, headers={})


def test_automatic_redirects_are_off_even_for_a_client_that_follows_them():
    def handler(request):
        if request.url.host == HOST:
            return httpx.Response(302, headers={"location": "https://evil.example/x"})
        raise AssertionError("redirect was followed")

    client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
    with pytest.raises(UntrustedOriginError):
        get_trusted(client, f"https://{HOST}/x", ALLOWED, headers={"apikey": "k"})


def test_malformed_location_is_not_followed():
    client, seen = recording_client(
        lambda r: httpx.Response(302, headers={"location": "https://exa mple.com\x7f"})
    )
    # HTTPX itself refuses to parse the location, and no second request is made.
    with pytest.raises((UntrustedOriginError, httpx.HTTPError)):
        get_trusted(client, f"https://{HOST}/x", ALLOWED, headers={"apikey": "k"})
    assert len(seen) == 1


def test_redirect_to_an_invalid_idna_host_is_not_requested():
    client, seen = recording_client(
        lambda r: httpx.Response(302, headers={"location": "https://xn--data-hub.example/x"})
    )
    with pytest.raises(UntrustedOriginError):
        get_trusted(client, f"https://{HOST}/start", ALLOWED, headers={"apikey": "k"})
    assert len(seen) == 1


@pytest.mark.parametrize("status", [300, 304])
def test_3xx_without_a_location_is_returned_and_not_followed(status):
    client, seen = recording_client(lambda r: httpx.Response(status))
    response = get_trusted(client, f"https://{HOST}/x", ALLOWED, headers={"apikey": "k"})
    assert response.status_code == status
    assert len(seen) == 1
