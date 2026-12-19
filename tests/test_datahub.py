"""Tests for the HTTP client, including authentication, caching, retries, and fallback."""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import threading
import time

import httpx
import pytest

from weather_bureau_light.config import BASE_URL_V1, BASE_URL_V2, DEFAULT_TRUSTED_ORIGINS
from weather_bureau_light.datahub import (
    AuthError,
    DataHubClient,
    DataHubError,
    DiskCache,
    _local,
)
from weather_bureau_light.origins import origin_set

from http_recorder import Recorder


def make_client(config, handler) -> DataHubClient:
    transport = httpx.MockTransport(handler)
    http = httpx.Client(transport=transport, headers={"accept": "application/json"})
    return DataHubClient(config, client=http)


def test_sends_apikey_header(config):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["apikey"] = request.headers.get("apikey")
        return httpx.Response(200, json={"ok": True})

    make_client(config, handler).get("/collections")
    assert seen["apikey"] == "test-key"


def test_response_is_cached_so_quota_is_not_burned(config):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(200, json={"n": len(calls)})

    client = make_client(config, handler)
    first = client.get("/collections")
    second = client.get("/collections")
    assert first == second
    assert len(calls) == 1, "second request should have been served from cache"


def test_different_params_cache_separately(config):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={"n": len(calls)})

    client = make_client(config, handler)
    client.get("/x", {"parameter-name": "a"})
    client.get("/x", {"parameter-name": "b"})
    assert len(calls) == 2


def test_expired_cache_refetches(config):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"n": len(calls)})

    client = make_client(config, handler)
    client.get("/x")
    client.get("/x", ttl=0)  # Treat this entry as immediately stale.
    assert len(calls) == 2


def test_401_raises_auth_error_with_guidance(config):
    client = make_client(config, lambda r: httpx.Response(401, text="denied"))
    with pytest.raises(AuthError, match="METOFFICE_API_KEY"):
        client.get("/collections")


def test_403_raises_auth_error(config):
    client = make_client(config, lambda r: httpx.Response(403))
    with pytest.raises(AuthError):
        client.get("/collections")


def test_429_mentions_the_daily_cap(config):
    client = make_client(config, lambda r: httpx.Response(429))
    with pytest.raises(DataHubError, match="Rate limit"):
        client.get("/collections")


def test_404_raises(config):
    client = make_client(config, lambda r: httpx.Response(404))
    with pytest.raises(DataHubError, match="Not found"):
        client.get("/collections")


def test_server_error_is_retried(config, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(200, json={"ok": True}) if len(calls) >= 3 else httpx.Response(503)

    assert make_client(config, handler).get("/collections") == {"ok": True}
    assert len(calls) == 3


def test_stale_cache_is_served_when_the_api_fails(config, monkeypatch):
    """A forecast a few hours old is preferable to an error page."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            return httpx.Response(500)
        return httpx.Response(200, json={"good": True})

    client = make_client(config, handler)
    client.get("/x")
    state["fail"] = True
    assert client.get("/x", ttl=0) == {"good": True}


def test_error_raised_when_nothing_cached(config, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    client = make_client(config, lambda r: httpx.Response(500))
    with pytest.raises(DataHubError):
        client.get("/never-fetched")


def test_ensure_base_url_falls_back_to_a_version_the_key_accepts(config):
    """A key may be subscribed to only one live service version."""
    config = dataclasses.replace(config, base_url=BASE_URL_V2)

    def handler(request: httpx.Request) -> httpx.Response:
        if "mo-blended-prob-forecast-feature-svc" in str(request.url):
            return httpx.Response(403)
        return httpx.Response(200, json={"collections": []})

    client = make_client(config, handler)
    assert client.ensure_base_url() == BASE_URL_V1


def test_ensure_base_url_raises_when_no_version_works(config):
    client = make_client(config, lambda r: httpx.Response(401))
    with pytest.raises(AuthError, match="No API version"):
        client.ensure_base_url()


def test_disk_cache_survives_corrupt_file(tmp_path):
    cache = DiskCache(tmp_path)
    cache.set("k", {"a": 1})
    corrupt = next(tmp_path.glob("*.json"))
    corrupt.write_text("{not json")
    assert cache.get("k", ttl=999) is None


def test_disk_cache_miss_returns_none(tmp_path):
    assert DiskCache(tmp_path).get("absent", ttl=999) is None


def test_concurrent_writers_for_one_key_leave_a_valid_entry(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path)
    writers = 8
    # Hold every writer after its temp file is written so all of them are in flight
    # before any of them replaces the entry.
    barrier = threading.Barrier(writers, timeout=10)
    real_fsync = os.fsync

    def synchronised_fsync(fd: int) -> None:
        real_fsync(fd)
        barrier.wait()

    monkeypatch.setattr("weather_bureau_light.datahub.os.fsync", synchronised_fsync)
    errors: list[BaseException] = []

    def write(n: int) -> None:
        try:
            cache.set("shared", {"writer": n})
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(writers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=15)

    assert not any(thread.is_alive() for thread in threads)
    assert errors == []
    files = list(tmp_path.iterdir())
    assert [f.suffix for f in files] == [".json"]
    envelope = json.loads(files[0].read_text())
    assert set(envelope) == {"stored_at", "payload"}
    assert envelope["payload"]["writer"] in range(writers)
    assert cache.get("shared", ttl=999) == envelope["payload"]


@pytest.mark.parametrize("failing_step", ["dumps", "fsync", "replace"])
def test_failed_write_keeps_the_previous_entry(tmp_path, monkeypatch, failing_step):
    cache = DiskCache(tmp_path)
    cache.set("k", {"version": 1})
    original = cache.get_entry("k", ttl=999)

    def boom(*args, **kwargs):
        raise OSError("disk full")

    target = {"dumps": "json.dumps", "fsync": "os.fsync", "replace": "os.replace"}[failing_step]
    monkeypatch.setattr(f"weather_bureau_light.datahub.{target}", boom)
    with pytest.raises(OSError, match="disk full"):
        cache.set("k", {"version": 2})
    monkeypatch.undo()

    assert cache.get_entry("k", ttl=999) == original
    assert [f.suffix for f in tmp_path.iterdir()] == [".json"]


def test_temp_files_are_not_read_as_cache_entries(tmp_path):
    cache = DiskCache(tmp_path)
    path = cache._path("k")
    envelope = {"stored_at": time.time(), "payload": {"a": 1}}
    (tmp_path / f".{path.stem}.partial.tmp").write_text(json.dumps(envelope))
    assert cache.get("k", ttl=999) is None


def test_forecast_passes_parameter_name_filter(config):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["query"] = str(request.url.query)
        return httpx.Response(200, json={})

    make_client(config, handler).forecast("coll", "0000046", ["airTemperature", "uvIndex"])
    assert "parameter-name" in seen["query"]
    assert "airTemperature" in seen["query"]


# --- Hour-aligned cache expiry --------------------------------------------------
#
# The forecast advances on the hour and its leading columns then disappear. Forecast
# and instance responses therefore expire at that boundary rather than after a fixed
# interval.


def at(hour: float) -> float:
    """Return an epoch timestamp at a given offset from an hour boundary."""
    base = 1_786_752_000.0  # An exact hour boundary.
    return base + hour * 3600


def write_at(cache: DiskCache, key: str, value, when: float) -> None:
    """Seed the cache with a specified write time."""
    import weather_bureau_light.datahub as dh

    real = dh.time.time
    dh.time.time = lambda: when
    try:
        cache.set(key, value)
    finally:
        dh.time.time = real


def test_cache_is_fresh_within_the_same_hour(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path)
    # Written at 09:06 and read at 09:50: same hour, still fresh.
    write_at(cache, "k", {"v": 1}, at(9.10))
    monkeypatch.setattr(time, "time", lambda: at(9.83))
    assert cache.get("k", ttl=0, hour_aligned=True) == {"v": 1}


def test_cache_expires_once_the_hour_turns(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path)
    # 09:06 to 10:01 crosses the boundary.
    write_at(cache, "k", {"v": 1}, at(9.10))
    monkeypatch.setattr(time, "time", lambda: at(10.02))
    assert cache.get("k", ttl=10**9, hour_aligned=True) is None


def test_floor_prevents_thrash_at_the_boundary(tmp_path, monkeypatch):
    """A fetch at 09:59 remains valid one minute later."""
    cache = DiskCache(tmp_path)
    write_at(cache, "k", {"v": 1}, at(9.99))
    monkeypatch.setattr(time, "time", lambda: at(10.01))
    assert cache.get("k", ttl=0, hour_aligned=True) == {"v": 1}


def test_floor_does_not_hold_data_past_its_hour(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path)
    write_at(cache, "k", {"v": 1}, at(9.99))
    # After the five-minute minimum age, the boundary determines expiry.
    monkeypatch.setattr(time, "time", lambda: at(10.20))
    assert cache.get("k", ttl=10**9, hour_aligned=True) is None


def test_fixed_ttl_still_applies_when_not_hour_aligned(tmp_path, monkeypatch):
    cache = DiskCache(tmp_path)
    write_at(cache, "k", {"v": 1}, at(9.0))
    monkeypatch.setattr(time, "time", lambda: at(9.5))
    assert cache.get("k", ttl=900) is None
    assert cache.get("k", ttl=10**9) == {"v": 1}


def test_forecast_requests_are_hour_aligned(config, monkeypatch):
    """Two fetches in the same hour use one API request."""
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "/instances" in str(request.url) and "/locations" not in str(request.url):
            return httpx.Response(200, json={"instances": [{"id": "blended"}]})
        return httpx.Response(200, json={"type": "CoverageCollection", "coverages": []})

    client = make_client(config, handler)
    monkeypatch.setattr(time, "time", lambda: at(9.10))
    client.forecast("uk-spot-percentiles", "00350584")
    monkeypatch.setattr(time, "time", lambda: at(9.90))
    client.forecast("uk-spot-percentiles", "00350584")

    forecasts = [u for u in calls if "/locations/" in u]
    assert len(forecasts) == 1, "second call in the same hour should be cached"


def test_forecast_refetches_after_the_hour_turns(config, monkeypatch):
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if "/instances" in str(request.url) and "/locations" not in str(request.url):
            return httpx.Response(200, json={"instances": [{"id": "blended"}]})
        return httpx.Response(200, json={"type": "CoverageCollection", "coverages": []})

    client = make_client(config, handler)
    monkeypatch.setattr(time, "time", lambda: at(9.10))
    client.forecast("uk-spot-percentiles", "00350584")
    monkeypatch.setattr(time, "time", lambda: at(10.30))
    client.forecast("uk-spot-percentiles", "00350584")

    forecasts = [u for u in calls if "/locations/" in u]
    assert len(forecasts) == 2, "a new hour should refetch"


# --- Cached data provenance -----------------------------------------------------
#
# The stale fallback keeps the page useful during an outage. These tests also check
# that callers can identify when it was used.


def test_fresh_fetch_is_not_marked_stale(config):
    client = make_client(config, lambda r: httpx.Response(200, json={"good": True}))
    fetched = client.fetch("/x")
    assert fetched.payload == {"good": True}
    assert fetched.stale is False


def test_stale_fallback_is_marked_and_keeps_the_original_time(config, monkeypatch):
    """Reported age comes from the cached data, not the failed retry."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        if state["fail"]:
            return httpx.Response(500)
        return httpx.Response(200, json={"good": True})

    client = make_client(config, handler)
    monkeypatch.setattr(time, "time", lambda: at(9.0))
    client.fetch("/x")

    state["fail"] = True
    monkeypatch.setattr(time, "time", lambda: at(12.0))
    fetched = client.fetch("/x", ttl=0)

    assert fetched.payload == {"good": True}
    assert fetched.stale is True
    assert fetched.retrieved_at.hour == _local(at(9.0)).hour, "reported the retry, not the data"


def test_cache_hit_reports_when_the_data_was_stored(config, monkeypatch):
    """A cache hit is current for the request but older than the current time."""
    client = make_client(config, lambda r: httpx.Response(200, json={"good": True}))
    monkeypatch.setattr(time, "time", lambda: at(9.0))
    client.fetch("/x")
    monkeypatch.setattr(time, "time", lambda: at(9.2))
    fetched = client.fetch("/x", ttl=10**9)
    assert fetched.stale is False
    assert fetched.retrieved_at == _local(at(9.0))


def test_health_state_records_success(config):
    client = make_client(config, lambda r: httpx.Response(200, json={}))
    client.fetch("/x")
    assert client.last_success_at is not None
    assert client.last_failure_at is None


def test_health_state_records_failure(config, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    client = make_client(config, lambda r: httpx.Response(403))
    with pytest.raises(AuthError):
        client.fetch("/x")
    assert client.last_failure_at is not None
    assert client.last_failure == "auth"


def test_health_state_records_failure_even_when_stale_data_rescues_the_page(config, monkeypatch):
    """The page recovers while recording that the API refused the request."""
    monkeypatch.setattr(time, "sleep", lambda s: None)
    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403) if state["fail"] else httpx.Response(200, json={"good": True})

    client = make_client(config, handler)
    client.fetch("/x")
    state["fail"] = True
    assert client.fetch("/x", ttl=0).stale is True
    assert client.last_failure_at is not None
    assert client.last_success_at < client.last_failure_at


HOST = "data.hub.api.metoffice.gov.uk"


@pytest.fixture
def live_config(config):
    """A config that points at the documented origin, as a real deployment does."""
    return dataclasses.replace(
        config, base_url=BASE_URL_V2, trusted_origins=DEFAULT_TRUSTED_ORIGINS
    )


def recorded_client(config, handler) -> tuple[DataHubClient, Recorder]:
    recorder = Recorder(handler)
    return DataHubClient(config, client=recorder.client()), recorder


def test_default_client_keeps_the_key_out_of_its_default_headers_and_does_not_redirect(config):
    client = DataHubClient(config)
    assert "apikey" not in client._client.headers
    assert client._client.follow_redirects is False


@pytest.mark.parametrize("base", [BASE_URL_V2, BASE_URL_V1])
def test_both_forecast_versions_send_the_key_only_to_the_provider_origin(live_config, base):
    config = dataclasses.replace(live_config, base_url=base)
    client, recorder = recorded_client(config, lambda r: httpx.Response(200, json={"collections": []}))
    assert client.ensure_base_url() == base
    assert recorder.urls == [f"{base}/collections"]
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_fallback_from_v2_to_v1_keeps_the_key_on_the_provider_origin(live_config):
    def handler(request):
        if "mo-blended-prob-forecast-feature-svc" in str(request.url):
            return httpx.Response(403)
        return httpx.Response(200, json={"collections": []})

    client, recorder = recorded_client(live_config, handler)
    assert client.ensure_base_url() == BASE_URL_V1
    assert recorder.urls == [f"{BASE_URL_V2}/collections", f"{BASE_URL_V1}/collections"]
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_base_url_on_an_untrusted_origin_is_never_requested_and_the_fallback_works(live_config):
    config = dataclasses.replace(live_config, base_url="https://evil.example/forecast/2.0.0")
    client, recorder = recorded_client(config, lambda r: httpx.Response(200, json={"collections": []}))
    assert client.ensure_base_url() == BASE_URL_V2
    recorder.assert_never_requested("evil.example")
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_listed_origin_receives_the_key(live_config):
    config = dataclasses.replace(
        live_config,
        base_url="https://proxy.example:8443/forecast",
        trusted_origins=DEFAULT_TRUSTED_ORIGINS | origin_set(["https://proxy.example:8443"]),
    )
    client, recorder = recorded_client(config, lambda r: httpx.Response(200, json={"collections": []}))
    assert client.ensure_base_url() == "https://proxy.example:8443/forecast"
    assert recorder.seen[0].has_key
    assert recorder.seen[0].origin == ("https", "proxy.example", 8443)


def test_same_origin_redirect_is_followed_with_the_key(live_config):
    def handler(request):
        if request.url.path.endswith("/collections"):
            return httpx.Response(301, headers={"location": f"{BASE_URL_V2}/moved"})
        return httpx.Response(200, json={"moved": True})

    client, recorder = recorded_client(live_config, handler)
    assert client.get("/collections") == {"moved": True}
    assert [s.has_key for s in recorder.seen] == [True, True]
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_redirect_to_another_origin_is_not_requested(live_config):
    def handler(request):
        return httpx.Response(302, headers={"location": "https://evil.example/collections"})

    client, recorder = recorded_client(live_config, handler)
    with pytest.raises(DataHubError, match="Refusing"):
        client.get("/collections")
    assert len(recorder.seen) == 1
    recorder.assert_never_requested("evil.example")
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_redirect_to_an_untrusted_origin_is_not_retried(live_config, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: pytest.fail("a refused redirect was retried"))
    client, recorder = recorded_client(
        live_config, lambda r: httpx.Response(302, headers={"location": "http://evil.example/x"})
    )
    with pytest.raises(DataHubError):
        client.get("/collections")
    assert len(recorder.seen) == 1


def test_redirect_loop_fails(live_config):
    client, recorder = recorded_client(
        live_config, lambda r: httpx.Response(302, headers={"location": r.url.path})
    )
    with pytest.raises(DataHubError, match="redirects"):
        client.get("/collections")
    assert len(recorder.seen) == 4
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_refused_redirect_still_serves_the_stale_cache(live_config, monkeypatch):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    client, recorder = recorded_client(live_config, lambda r: httpx.Response(200, json={"n": 1}))
    client.get("/collections", ttl=60)

    monkeypatch.setattr(time, "time", lambda: now + 3600)
    client._client = Recorder(
        lambda r: httpx.Response(302, headers={"location": "https://evil.example/x"})
    ).client()
    fetched = client.fetch("/collections", ttl=60)
    assert fetched.stale
    assert fetched.payload == {"n": 1}


def test_no_authenticated_request_leaves_the_allowed_origin_across_a_session(live_config):
    def handler(request):
        path = request.url.path
        if path.endswith("/instances"):
            return httpx.Response(200, json={"instances": [{"id": "blended"}]})
        if path.endswith("/collections"):
            return httpx.Response(302, headers={"location": f"https://{HOST}{path}/"})
        if path.endswith("/collections/"):
            return httpx.Response(200, json={"collections": []})
        return httpx.Response(200, json={})

    client, recorder = recorded_client(live_config, handler)
    client.ensure_base_url()
    client.instance("uk-spot-percentiles")
    client.forecast("uk-spot-percentiles", "00350584", ["screenTemperature"])
    assert len(recorder.seen) >= 4
    assert all(s.has_key for s in recorder.seen)
    recorder.assert_keys_stay_on(DEFAULT_TRUSTED_ORIGINS)


def test_redirect_to_an_invalid_idna_host_fails_cleanly_and_serves_the_stale_cache(
    live_config, monkeypatch
):
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    client, _ = recorded_client(live_config, lambda r: httpx.Response(200, json={"n": 1}))
    client.get("/collections", ttl=60)

    monkeypatch.setattr(time, "time", lambda: now + 3600)
    recorder = Recorder(
        lambda r: httpx.Response(302, headers={"location": "https://xn--data-hub.example/x"})
    )
    client._client = recorder.client()
    fetched = client.fetch("/collections", ttl=60)
    assert fetched.stale
    assert fetched.payload == {"n": 1}
    assert client.last_failure_at is not None
    assert len(recorder.seen) == 1


def test_redirect_to_an_invalid_idna_host_raises_a_datahub_error(live_config):
    client, recorder = recorded_client(
        live_config,
        lambda r: httpx.Response(302, headers={"location": "https://xn--data-hub.example/x"}),
    )
    with pytest.raises(DataHubError, match="Refusing"):
        client.get("/collections")
    assert len(recorder.seen) == 1
    assert client.last_failure_at is not None


# --- Failure categories ---------------------------------------------------------


@pytest.mark.parametrize(
    "handler, category, status",
    [
        (lambda r: httpx.Response(401), "auth", 401),
        (lambda r: httpx.Response(403), "auth", 403),
        (lambda r: httpx.Response(404), "not_found", 404),
        (lambda r: httpx.Response(429), "rate_limited", 429),
        (lambda r: httpx.Response(500, text="EXCEPTION-TEXT-MARKER"), "server_error", 500),
        (lambda r: httpx.Response(418), "bad_response", 418),
        (lambda r: httpx.Response(200, text="not json"), "bad_response", 200),
    ],
)
def test_failures_carry_a_safe_category_and_status(config, monkeypatch, handler, category, status):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    client = make_client(config, handler)
    with pytest.raises(DataHubError) as raised:
        client.get("/collections")
    assert raised.value.category == category
    assert raised.value.status == status
    assert client.last_failure == category


def test_an_unreachable_provider_is_a_network_failure(config, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda s: None)

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("EXCEPTION-TEXT-MARKER", request=request)

    with pytest.raises(DataHubError) as raised:
        make_client(config, handler).get("/collections")
    assert raised.value.category == "network"
    assert raised.value.status is None


def test_an_untrusted_origin_is_its_own_category(config):
    config = dataclasses.replace(config, base_url="https://untrusted.example/v1")
    client = make_client(config, lambda r: httpx.Response(200, json={}))
    with pytest.raises(DataHubError) as raised:
        client.get("/collections")
    assert raised.value.category == "untrusted_origin"


def test_cache_logs_name_an_entry_by_digest_not_by_key(config, caplog):
    client = make_client(config, lambda r: httpx.Response(200, json={"ok": True}))
    client.get("/collections/SECRET-PATH-MARKER", {"q": "SECRET-QUERY-MARKER"})
    with caplog.at_level(logging.DEBUG, logger="weather_bureau_light.datahub"):
        client.get("/collections/SECRET-PATH-MARKER", {"q": "SECRET-QUERY-MARKER"})
        client.get("/collections/SECRET-PATH-MARKER", {"q": "SECRET-QUERY-MARKER"}, ttl=0)
    assert "cache hit" in caplog.text
    assert "SECRET" not in caplog.text
    assert config.base_url not in caplog.text


def test_base_url_log_names_the_version_not_the_url(config, caplog):
    config = dataclasses.replace(config, base_url=BASE_URL_V2)
    client = make_client(config, lambda r: httpx.Response(200, json={"collections": []}))
    with caplog.at_level(logging.INFO, logger="weather_bureau_light.datahub"):
        client.ensure_base_url()
    assert "version v2" in caplog.text
    assert "data.hub" not in caplog.text


def test_serving_stale_logs_the_category_but_not_the_path(config, monkeypatch, caplog):
    monkeypatch.setattr(time, "sleep", lambda s: None)
    state = {"fail": False}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if state["fail"] else httpx.Response(200, json={"good": 1})

    client = make_client(config, handler)
    client.get("/collections/SECRET-LOCATION-MARKER/x")
    state["fail"] = True
    with caplog.at_level(logging.DEBUG, logger="weather_bureau_light"):
        client.get("/collections/SECRET-LOCATION-MARKER/x", ttl=0)
    assert "server_error" in caplog.text
    assert "SECRET" not in caplog.text
