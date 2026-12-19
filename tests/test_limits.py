"""Tests for input bounds, throttling, the in-flight cap and single-flight coalescing."""

from __future__ import annotations

import copy
import json
import logging
import re
import threading
import time
from dataclasses import replace

import httpx
import pytest

from weather_bureau_light.datahub import DataHubClient, DataHubError, DiskCache
from weather_bureau_light.geocode import Geocoder, Place
from weather_bureau_light.limits import ProviderGate, Throttled, TokenBucket
from weather_bureau_light.logs import describe
from weather_bureau_light.warnings import WarningsClient, WarningsError

from bpf_fixtures import PLACES_RESPONSE, SITE_ID
from conftest import geocoder_handler
from real_stack import provider_ok

# Provider requests made by the first page for an uncached site: the version check, the
# site list (instances and locations), then the instance and forecast for each of the
# two collections.
PAGE_MISSES = 6
OTHER_SITE = "00000003"
# A search answers 200 with a list, or redirects when it finds one place.
SEARCHED = (200, 302)


def text(response) -> str:
    return response.get_data(as_text=True)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def wait_until(predicate, timeout: float = 10.0) -> None:
    """Poll until `predicate` holds. This waits for a state, not for a duration."""
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for the expected state"
        threading.Event().wait(0.002)


def run_in_threads(calls):
    """Start one thread per callable. Each outcome is ("ok", value) or ("error", exc)."""
    outcomes: list = [None] * len(calls)

    def worker(index, call):
        try:
            outcomes[index] = ("ok", call())
        except BaseException as exc:
            outcomes[index] = ("error", exc)

    threads = [
        threading.Thread(target=worker, args=(i, call), daemon=True)
        for i, call in enumerate(calls)
    ]
    for thread in threads:
        thread.start()
    return threads, outcomes


def join(threads) -> None:
    for thread in threads:
        thread.join(10)
        assert not thread.is_alive()


class BlockingHandler:
    """A provider that holds each request until released and records its concurrency."""

    def __init__(self, respond=None) -> None:
        self.respond = respond or (lambda request: httpx.Response(200, json={"p": request.url.path}))
        self.release = threading.Event()
        self.entered = threading.Event()
        self.lock = threading.Lock()
        self.calls = 0
        self.active = 0
        self.max_active = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        with self.lock:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
        self.entered.set()
        try:
            assert self.release.wait(10), "the test never released the handler"
            return self.respond(request)
        finally:
            with self.lock:
                self.active -= 1


def datahub(config, handler, gate=None) -> DataHubClient:
    return DataHubClient(
        config, client=httpx.Client(transport=httpx.MockTransport(handler)), gate=gate
    )


def geocoder_for(config, handler, gate=None) -> Geocoder:
    return Geocoder(
        DiskCache(config.cache_dir),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        base_url="https://api.postcodes.io",
        gate=gate,
    )


def datahub_key(client: DataHubClient, path: str) -> str:
    return f"{client.base_url}{path}?[]"


def places_key(query: str, limit: int = 10) -> str:
    params = sorted({"q": query, "limit": str(limit)}.items())
    return f"geocode:https://api.postcodes.io/places?{params}"


def age_cache(directory, hours: float = 3) -> None:
    """Make every cache entry older, so it is a miss that still serves as stale data."""
    for path in directory.glob("*.json"):
        envelope = json.loads(path.read_text())
        envelope["stored_at"] -= hours * 3600
        path.write_text(json.dumps(envelope))


# --- Token bucket and Throttled -------------------------------------------------


def test_a_bucket_allows_a_burst_of_its_rate_then_reports_the_wait():
    clock = FakeClock()
    bucket = TokenBucket(60, clock)
    assert [bucket.try_acquire() for _ in range(60)] == [0] * 60
    assert bucket.try_acquire() == 1
    clock.advance(0.5)
    assert bucket.try_acquire() == 1  # Half a token is not enough.
    clock.advance(0.5)
    assert bucket.try_acquire() == 0
    assert bucket.try_acquire() == 1


def test_a_slow_bucket_reports_whole_seconds_until_the_next_token():
    clock = FakeClock()
    bucket = TokenBucket(30, clock)  # One token every two seconds.
    for _ in range(30):
        assert bucket.try_acquire() == 0
    assert bucket.try_acquire() == 2
    clock.advance(1)
    assert bucket.try_acquire() == 1
    clock.advance(1)
    assert bucket.try_acquire() == 0


def test_a_bucket_never_holds_more_than_its_capacity():
    clock = FakeClock()
    bucket = TokenBucket(5, clock)
    clock.advance(10_000)
    assert [bucket.try_acquire() for _ in range(6)] == [0, 0, 0, 0, 0, 12]


def test_a_bucket_needs_a_positive_rate():
    with pytest.raises(ValueError):
        TokenBucket(0)


def test_concurrent_callers_cannot_take_more_tokens_than_exist():
    bucket = TokenBucket(50, FakeClock())
    threads, outcomes = run_in_threads([bucket.try_acquire] * 200)
    join(threads)
    assert sum(1 for _, value in outcomes if value == 0) == 50


def test_throttled_carries_a_whole_second_retry_after_and_survives_copying():
    assert Throttled(0).retry_after == 1
    assert Throttled(7).retry_after == 7
    clone = copy.copy(Throttled(7))
    assert isinstance(clone, Throttled) and clone.retry_after == 7
    assert describe(Throttled(3)) == "Throttled category=throttled status=429"


# --- Input bounds -----------------------------------------------------------------


def assert_no_provider_work(stack) -> None:
    assert stack.provider.seen == []
    assert stack.geocoder.seen == []
    assert stack.service._catalogue is None


def test_an_over_long_search_is_rejected_without_provider_work(make_stack):
    stack = make_stack()
    query = "a" * 101
    response = stack.client.get(f"/search?q={query}")
    assert response.status_code == 400
    assert "That search is too long" in text(response)
    assert query not in text(response)
    assert_no_provider_work(stack)


def test_a_search_at_the_limit_is_accepted(make_stack):
    stack = make_stack()
    assert stack.client.get(f"/search?q={'a' * 100}").status_code == 200
    assert stack.geocoder.seen


def test_search_length_is_measured_after_trimming(make_stack):
    stack = make_stack()
    padded = f"%20%20{'a' * 100}%20%20"
    assert stack.client.get(f"/search?q={padded}").status_code == 200
    assert len(stack.geocoder.seen) == 1


def test_the_search_limit_follows_the_configuration(make_stack, config):
    stack = make_stack(config=replace(config, max_search_length=5))
    assert stack.client.get("/search?q=abcdef").status_code == 400
    assert_no_provider_work(stack)
    assert stack.client.get("/search?q=abcde").status_code == 200


def test_an_over_long_display_name_is_rejected_without_provider_work(make_stack):
    stack = make_stack()
    response = stack.client.get(f"/forecast/{SITE_ID}?name={'n' * 81}")
    assert response.status_code == 400
    assert_no_provider_work(stack)


def test_a_display_name_at_the_limit_is_accepted(make_stack):
    stack = make_stack()
    response = stack.client.get(f"/forecast/{SITE_ID}?name={'n' * 80}")
    assert response.status_code == 200
    assert "n" * 80 in text(response)


@pytest.mark.parametrize("site_id", ["a" * 33, "bad.id", "bad%20id", "a%24b", "%E2%98%83"])
def test_a_malformed_site_id_is_unknown_without_loading_the_catalogue(make_stack, site_id):
    stack = make_stack()
    response = stack.client.get(f"/forecast/{site_id}")
    assert response.status_code == 404
    assert "Unknown location." in text(response)
    assert_no_provider_work(stack)


def test_a_site_id_at_the_limit_reaches_the_catalogue(make_stack):
    stack = make_stack()
    assert stack.client.get(f"/forecast/{'a' * 32}").status_code == 404
    assert stack.service._catalogue is not None


# --- Coalescing ---------------------------------------------------------------------


def test_simultaneous_datahub_misses_make_one_upstream_call(config):
    handler = BlockingHandler()
    gate = ProviderGate()
    client = datahub(config, handler, gate)
    key = datahub_key(client, "/collections")
    waiters = 5

    threads, outcomes = run_in_threads([lambda: client.fetch("/collections")] * (waiters + 1))
    wait_until(lambda: handler.entered.is_set() and gate.waiting(key) == waiters)
    assert handler.calls == 1
    handler.release.set()
    join(threads)

    assert [kind for kind, _ in outcomes] == ["ok"] * (waiters + 1)
    assert len({json.dumps(value.payload) for _, value in outcomes}) == 1
    assert handler.calls == 1
    assert gate.in_progress() == 0


def test_simultaneous_geocoder_misses_make_one_upstream_call(config):
    handler = BlockingHandler(lambda request: httpx.Response(200, json=PLACES_RESPONSE))
    gate = ProviderGate()
    geocoder = geocoder_for(config, handler, gate)
    key = places_key("Brentwood")
    waiters = 5

    threads, outcomes = run_in_threads([lambda: geocoder.search("Brentwood")] * (waiters + 1))
    wait_until(lambda: handler.entered.is_set() and gate.waiting(key) == waiters)
    assert handler.calls == 1
    handler.release.set()
    join(threads)

    assert [kind for kind, _ in outcomes] == ["ok"] * (waiters + 1)
    first = outcomes[0][1]
    assert first and all(isinstance(place, Place) for place in first)
    assert all(value == first for _, value in outcomes)
    assert handler.calls == 1
    assert gate.in_progress() == 0


def test_simultaneous_warnings_misses_make_one_upstream_call(config):
    config = replace(config, nswws_api_key="test-nswws-key")
    handler = BlockingHandler(lambda request: httpx.Response(200, text="<feed/>"))
    gate = ProviderGate()
    warnings = WarningsClient(
        config, client=httpx.Client(transport=httpx.MockTransport(handler)), gate=gate
    )
    url = f"{config.nswws_base_url}/objects/feed"
    waiters = 3

    threads, outcomes = run_in_threads([lambda: warnings._get(url, "application/xml")] * 4)
    wait_until(lambda: handler.entered.is_set() and gate.waiting(f"nswws:{url}") == waiters)
    handler.release.set()
    join(threads)

    assert outcomes == [("ok", "<feed/>")] * 4
    assert handler.calls == 1


def test_a_failed_leader_fails_every_waiter_with_one_upstream_call(config):
    handler = BlockingHandler(lambda request: httpx.Response(404))
    gate = ProviderGate()
    client = datahub(config, handler, gate)
    key = datahub_key(client, "/collections")

    threads, outcomes = run_in_threads([lambda: client.fetch("/collections")] * 4)
    wait_until(lambda: handler.entered.is_set() and gate.waiting(key) == 3)
    handler.release.set()
    join(threads)

    assert [kind for kind, _ in outcomes] == ["error"] * 4
    assert all(isinstance(exc, DataHubError) and exc.category == "not_found" for _, exc in outcomes)
    assert handler.calls == 1
    assert gate.in_progress() == 0

    with pytest.raises(DataHubError):
        client.fetch("/collections")
    assert handler.calls == 2  # The failure was not remembered.


def test_a_failed_geocoder_leader_gives_every_waiter_no_result_and_the_next_call_retries(config):
    handler = BlockingHandler(lambda request: httpx.Response(500))
    gate = ProviderGate()
    geocoder = geocoder_for(config, handler, gate)
    key = places_key("Brentwood")

    threads, outcomes = run_in_threads([lambda: geocoder.search("Brentwood")] * 4)
    wait_until(lambda: handler.entered.is_set() and gate.waiting(key) == 3)
    handler.release.set()
    join(threads)

    assert outcomes == [("ok", [])] * 4
    assert handler.calls == 1
    geocoder.search("Brentwood")
    assert handler.calls == 2


def test_different_keys_are_not_coalesced(config):
    barrier = threading.Barrier(2, timeout=10)

    def respond(request):
        barrier.wait()  # Both requests must be upstream at once.
        return httpx.Response(200, json={"p": request.url.path})

    handler = BlockingHandler(respond)
    handler.release.set()
    client = datahub(config, handler, ProviderGate())

    threads, outcomes = run_in_threads(
        [lambda: client.fetch("/collections"), lambda: client.fetch("/other")]
    )
    join(threads)
    assert [kind for kind, _ in outcomes] == ["ok", "ok"]
    assert handler.calls == 2


# --- In-flight cap ----------------------------------------------------------------


def test_upstream_requests_never_exceed_the_cap(config):
    handler = BlockingHandler()
    gate = ProviderGate(max_in_flight=2, wait=30)
    client = datahub(config, handler, gate)

    threads, outcomes = run_in_threads(
        [lambda i=i: client.fetch(f"/path/{i}") for i in range(5)]
    )
    wait_until(lambda: handler.active == 2)
    handler.release.set()
    join(threads)

    assert [kind for kind, _ in outcomes] == ["ok"] * 5
    assert handler.calls == 5
    assert handler.max_active == 2


def test_requests_that_cannot_get_a_slot_are_throttled(config):
    handler = BlockingHandler()
    gate = ProviderGate(max_in_flight=2, wait=0.05)
    client = datahub(config, handler, gate)

    threads, outcomes = run_in_threads(
        [lambda i=i: client.fetch(f"/path/{i}") for i in range(5)]
    )
    wait_until(lambda: sum(1 for o in outcomes if o and o[0] == "error") == 3)
    assert handler.active == 2
    handler.release.set()
    join(threads)

    failures = [exc for kind, exc in outcomes if kind == "error"]
    assert all(isinstance(exc, Throttled) and exc.retry_after == 1 for exc in failures)
    assert sum(1 for kind, _ in outcomes if kind == "ok") == 2
    assert handler.calls == 2
    assert handler.max_active == 2
    # Throttling is not a provider failure.
    assert client.last_failure_at is None

    # Every slot was given back.
    again, results = run_in_threads([lambda i=i: client.fetch(f"/again/{i}") for i in range(2)])
    join(again)
    assert [kind for kind, _ in results] == ["ok", "ok"]


def test_the_cap_is_shared_across_providers(config):
    handler = BlockingHandler()
    gate = ProviderGate(max_in_flight=1, wait=0.05)
    client = datahub(config, handler, gate)
    geocoder = geocoder_for(config, lambda request: httpx.Response(200, json=PLACES_RESPONSE), gate)

    threads, outcomes = run_in_threads([lambda: client.fetch("/slow")])
    wait_until(lambda: handler.active == 1)
    with pytest.raises(Throttled):
        geocoder._get("/places", {"q": "x"})
    handler.release.set()
    join(threads)


# --- Retries ------------------------------------------------------------------------


def sequence(*statuses):
    """A provider answering with each status in turn, then repeating the last one."""
    calls = []

    def handler(request):
        calls.append(request)
        status = statuses[min(len(calls), len(statuses)) - 1]
        return httpx.Response(status, json={"ok": True})

    handler.calls = calls
    return handler


def remaining(bucket: TokenBucket) -> int:
    return sum(1 for _ in range(int(bucket.capacity)) if bucket.try_acquire() == 0)


def test_each_retry_attempt_spends_a_token(config, monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    gate = ProviderGate(forecast_rate=10, clock=FakeClock())
    provider = sequence(500, 200)
    client = datahub(config, provider, gate)

    assert client.fetch("/flaky").payload == {"ok": True}
    assert len(provider.calls) == 2
    assert remaining(gate.forecast) == 8
    assert sleeps == [1]


def test_no_backoff_follows_the_final_attempt(config, monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    provider = sequence(500)
    client = datahub(config, provider, ProviderGate(forecast_rate=10, clock=FakeClock()))

    with pytest.raises(DataHubError) as caught:
        client.fetch("/down")
    assert caught.value.category == "server_error"
    assert len(provider.calls) == 3
    assert sleeps == [1, 2]


def test_another_key_can_use_the_only_slot_while_one_is_backing_off(config, monkeypatch):
    gate = ProviderGate(max_in_flight=1, wait=0.05)
    provider = sequence(500, 200)
    client = datahub(config, provider, gate)
    during_backoff = []

    def sleep(seconds):
        during_backoff.append(client.fetch("/other"))  # Throttled if the slot were held.

    monkeypatch.setattr(time, "sleep", sleep)
    assert client.fetch("/flaky").payload == {"ok": True}
    assert len(during_backoff) == 1
    assert len(provider.calls) == 3  # Two for the first key and one for the other.


def test_a_retry_that_cannot_get_a_token_reports_the_provider_failure(config, monkeypatch):
    sleeps = []
    monkeypatch.setattr(time, "sleep", sleeps.append)
    provider = sequence(500)
    gate = ProviderGate(forecast_rate=1, clock=FakeClock())  # One token: the first attempt.
    client = datahub(config, provider, gate)

    with pytest.raises(DataHubError) as caught:
        client.fetch("/down")
    assert caught.value.category == "server_error"
    assert caught.value.status == 500
    assert len(provider.calls) == 1
    assert sleeps == [1]  # The one backoff, before the retry that was refused.
    assert client.last_failure == "server_error"
    assert client.last_failure_at is not None


def test_a_retry_that_cannot_get_a_token_serves_stale_data(config, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    clock = FakeClock()
    gate = ProviderGate(forecast_rate=2, clock=clock)
    provider = sequence(200, 500)
    client = datahub(config, provider, gate)
    client.fetch("/data")
    age_cache(config.cache_dir)

    fetched = client.fetch("/data")  # Spends the second token, fails, cannot retry.
    assert fetched.stale is True
    assert len(provider.calls) == 2
    assert client.last_failure == "server_error"


def test_a_throttled_first_attempt_is_not_a_provider_failure(config, monkeypatch):
    monkeypatch.setattr(time, "sleep", lambda seconds: pytest.fail("slept without an attempt"))
    gate = ProviderGate(forecast_rate=1, clock=FakeClock())
    gate.forecast.try_acquire()
    provider = sequence(200)
    client = datahub(config, provider, gate)

    with pytest.raises(Throttled):
        client.fetch("/data")
    assert provider.calls == []
    assert client.last_failure_at is None


# --- Rate limits through the app ----------------------------------------------------


def test_the_first_page_costs_the_expected_number_of_provider_requests(make_stack):
    stack = make_stack()
    assert stack.client.get(f"/forecast/{SITE_ID}").status_code == 200
    assert len(stack.provider.seen) == PAGE_MISSES


def test_forecast_misses_over_the_rate_get_429_with_retry_after_and_then_recover(
    make_stack, caplog
):
    clock = FakeClock()
    stack = make_stack(gate=ProviderGate(forecast_rate=PAGE_MISSES, clock=clock))
    assert stack.client.get(f"/forecast/{SITE_ID}").status_code == 200

    with caplog.at_level(logging.WARNING):
        page = stack.client.get(f"/forecast/{OTHER_SITE}")
    assert page.status_code == 429
    assert page.headers["Retry-After"] == "10"  # Six a minute is one token every ten seconds.
    assert "Too many requests right now. Please try again in 10 seconds." in text(page)
    assert "Throttled category=throttled status=429" in caplog.text
    assert len(stack.provider.seen) == PAGE_MISSES

    clock.advance(9)
    soon = stack.client.get(f"/forecast/{OTHER_SITE}")
    assert soon.status_code == 429
    assert soon.headers["Retry-After"] == "1"
    assert "try again in 1 second." in text(soon)

    clock.advance(60)
    assert stack.client.get(f"/forecast/{OTHER_SITE}").status_code == 200


def test_searches_over_the_rate_get_429_and_then_recover(make_stack):
    clock = FakeClock()
    stack = make_stack(gate=ProviderGate(search_rate=1, clock=clock))
    assert stack.client.get("/search?q=Brent").status_code in SEARCHED
    seen = len(stack.geocoder.seen)

    refused = stack.client.get("/search?q=Bren")
    assert refused.status_code == 429
    assert refused.headers["Retry-After"] == "60"
    assert "Too many requests right now" in text(refused)
    assert len(stack.geocoder.seen) == seen

    # A search already cached does not need a token.
    assert stack.client.get("/search?q=Brent").status_code in SEARCHED
    assert len(stack.geocoder.seen) == seen

    clock.advance(60)
    assert stack.client.get("/search?q=Bren").status_code in SEARCHED


def test_the_search_and_forecast_buckets_are_independent(make_stack):
    clock = FakeClock()
    stack = make_stack(gate=ProviderGate(search_rate=60, forecast_rate=PAGE_MISSES, clock=clock))
    assert stack.client.get(f"/forecast/{SITE_ID}").status_code == 200
    # The forecast bucket is empty, but searching still works.
    assert stack.client.get("/search?q=Brent").status_code in SEARCHED
    assert stack.client.get(f"/forecast/{OTHER_SITE}").status_code == 429

    other = make_stack(
        gate=ProviderGate(search_rate=1, forecast_rate=100, clock=clock),
        config=replace(stack.config, cache_dir=stack.config.cache_dir / "other"),
    )
    assert other.client.get("/search?q=Brent").status_code in SEARCHED
    assert other.client.get("/search?q=Bren").status_code == 429
    # The search bucket is empty, but forecasts still work, unnamed.
    assert other.client.get(f"/forecast/{SITE_ID}").status_code == 200


def test_cache_hits_static_files_and_health_keep_working_while_limits_are_exhausted(make_stack):
    clock = FakeClock()
    stack = make_stack(gate=ProviderGate(search_rate=1, forecast_rate=PAGE_MISSES, clock=clock))
    assert stack.client.get(f"/forecast/{SITE_ID}").status_code == 200
    assert stack.gate.search.try_acquire() > 0 and stack.gate.forecast.try_acquire() > 0
    provider_calls, geocoder_calls = len(stack.provider.seen), len(stack.geocoder.seen)

    assert stack.client.get(f"/forecast/{OTHER_SITE}").status_code == 429
    assert stack.client.get("/search?q=Bren").status_code == 429

    cached = stack.client.get(f"/forecast/{SITE_ID}")
    assert cached.status_code == 200
    assert "forecast-table" in text(cached)
    assert stack.client.get("/static/metoffice.css").status_code == 200
    assert stack.client.get("/static/favicon-32.png").status_code == 200
    health = stack.client.get("/healthz")
    assert health.status_code == 200
    assert health.get_json()["status"] == "ok"
    assert health.get_json()["last_failure"] is None

    assert len(stack.provider.seen) == provider_calls
    assert len(stack.geocoder.seen) == geocoder_calls


def test_health_and_cached_pages_work_while_every_slot_is_taken(make_stack):
    stack = make_stack(gate=ProviderGate(max_in_flight=1, wait=0.01))
    assert stack.client.get(f"/forecast/{SITE_ID}").status_code == 200
    with stack.gate.upstream():
        assert stack.client.get("/healthz").status_code == 200
        assert stack.client.get(f"/forecast/{SITE_ID}").status_code == 200
        refused = stack.client.get(f"/forecast/{OTHER_SITE}")
        assert refused.status_code == 429
        assert refused.headers["Retry-After"] == "1"
    assert stack.client.get(f"/forecast/{OTHER_SITE}").status_code == 200


def test_a_throttled_page_with_a_stale_entry_serves_the_stale_data(make_stack):
    clock = FakeClock()
    stack = make_stack(gate=ProviderGate(forecast_rate=PAGE_MISSES, clock=clock))
    assert stack.client.get(f"/forecast/{SITE_ID}").status_code == 200
    age_cache(stack.config.cache_dir)
    provider_calls = len(stack.provider.seen)

    page = stack.client.get(f"/forecast/{SITE_ID}")
    assert page.status_code == 200
    assert "Live update failed" in text(page)
    assert "3 hours ago" in text(page)
    assert "forecast-table" in text(page)
    assert len(stack.provider.seen) == provider_calls
    health = stack.client.get("/healthz")
    assert health.status_code == 200
    assert health.get_json()["last_failure"] is None


def test_throttling_is_not_recorded_as_a_provider_failure(config):
    clock = FakeClock()
    gate = ProviderGate(forecast_rate=1, clock=clock)
    client = datahub(config, lambda request: httpx.Response(200, json={}), gate)
    client.fetch("/one")
    failure_before = client.last_failure_at

    with pytest.raises(Throttled):
        client.fetch("/two")
    assert client.last_failure_at is failure_before is None
    assert client.last_failure is None


def test_the_version_check_does_not_swallow_throttling(config):
    seen = []

    def provider(request):
        seen.append(str(request.url))
        return httpx.Response(404)

    gate = ProviderGate(forecast_rate=1, clock=FakeClock())
    client = datahub(config, provider, gate)
    # The first version is refused, then there is no token left for the next.
    with pytest.raises(Throttled):
        client.ensure_base_url()
    assert len(seen) == 1
    assert client.last_failure == "not_found"
    assert client._base_url_checked is False


def test_a_throttled_reverse_lookup_leaves_the_page_unnamed(make_stack):
    clock = FakeClock()
    stack = make_stack(gate=ProviderGate(search_rate=1, clock=clock))
    assert stack.gate.search.try_acquire() == 0

    page = stack.client.get(f"/forecast/{SITE_ID}")
    assert page.status_code == 200
    assert "forecast-table" in text(page)
    assert "Brentwood" not in text(page)
    assert stack.geocoder.seen == []

    clock.advance(60)
    assert "Brentwood" in text(stack.client.get(f"/forecast/{SITE_ID}"))


def test_a_throttled_default_site_search_falls_back_to_the_nearest_site(make_stack, config, caplog):
    stack = make_stack(
        config=replace(config, default_site="Chelmsford"),
        gate=ProviderGate(search_rate=1, clock=FakeClock()),
    )
    assert stack.gate.search.try_acquire() == 0
    with caplog.at_level(logging.WARNING):
        response = stack.client.get("/")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/forecast/{SITE_ID}")
    assert "category=throttled" in caplog.text
    assert "Chelmsford" not in caplog.text
    assert stack.geocoder.seen == []


def test_the_home_page_is_throttled_only_when_the_catalogue_is_unavailable(make_stack, config):
    stack = make_stack(
        config=replace(config, default_site="Chelmsford"),
        gate=ProviderGate(forecast_rate=1, clock=FakeClock()),
    )
    assert stack.gate.forecast.try_acquire() == 0
    assert stack.client.get("/").status_code == 429
    assert stack.provider.seen == []


def test_throttled_warnings_are_omitted_and_logged_by_category(service, config, caplog):
    config = replace(config, nswws_api_key="test-nswws-key")
    requests = []

    def handler(request):
        requests.append(request)
        return httpx.Response(200, text="<feed/>")

    gate = ProviderGate(max_in_flight=1, wait=0.01)
    service.warnings_client = WarningsClient(
        config, client=httpx.Client(transport=httpx.MockTransport(handler)), gate=gate
    )
    site = service.site(SITE_ID)

    with gate.upstream(), caplog.at_level(logging.WARNING):
        assert service.warnings(site) == []
        with pytest.raises(WarningsError) as caught:
            service.warnings_client.for_site(site.latitude, site.longitude)
    assert caught.value.category == "throttled"
    assert "category=throttled" in caplog.text
    assert requests == []


def test_invalid_json_from_the_geocoder_is_unavailable_and_not_cached(config, caplog):
    handler = BlockingHandler(lambda request: httpx.Response(200, content=b"<html>oops"))
    handler.release.set()
    geocoder = geocoder_for(config, handler)

    with caplog.at_level(logging.WARNING):
        assert geocoder.search("Brentwood") == []
    assert "invalid JSON" in caplog.text
    assert "oops" not in caplog.text
    assert geocoder.search("Brentwood") == []
    assert handler.calls == 2  # The bad answer was not cached.


def test_invalid_json_from_the_geocoder_does_not_break_the_search_page(make_stack):
    stack = make_stack(geocoder=lambda request: httpx.Response(200, content=b"not json"))
    response = stack.client.get("/search?q=Brent")
    assert response.status_code == 200
    assert "No sites matched" in text(response)


# --- Single-hit search redirects --------------------------------------------------


def one_place_geocoder(name: str):
    row = {**PLACES_RESPONSE["result"][0], "name_1": name}

    def handler(request):
        if request.url.path == "/places":
            return httpx.Response(200, json={"status": 200, "result": [row]})
        return geocoder_handler(request)

    return handler


def test_a_long_search_with_one_result_redirects_with_the_place_name(make_stack):
    stack = make_stack(geocoder=one_place_geocoder("Brentwood"))
    query = "a" * 90
    response = stack.client.get(f"/search?q={query}")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/forecast/{SITE_ID}?name=Brentwood")
    assert query not in response.headers["Location"]
    assert stack.client.get(f"/search?q={query}", follow_redirects=True).status_code == 200


def test_a_single_result_with_an_over_long_place_name_redirects_without_a_name(make_stack):
    stack = make_stack(geocoder=one_place_geocoder("B" * 100))
    response = stack.client.get("/search?q=Brent")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/forecast/{SITE_ID}")
    assert stack.client.get("/search?q=Brent", follow_redirects=True).status_code == 200


def several_places_geocoder(*rows):
    def handler(request):
        if request.url.path == "/places":
            return httpx.Response(200, json={"status": 200, "result": list(rows)})
        return geocoder_handler(request)

    return handler


def place_row(name, latitude=51.6214, longitude=0.3053):
    row = {"county_unitary": "Essex", "local_type": "Town"}
    if name is not None:
        row["name_1"] = name
    return {**row, "latitude": latitude, "longitude": longitude}


def result_links(page) -> list[str]:
    return re.findall(r'<a href="(/forecast/[^"]*)"', text(page))


def test_result_links_omit_a_name_over_the_limit_and_keep_one_within_it(make_stack, config):
    rows = (
        place_row("Short"),
        place_row("N" * 20, latitude=55.0, longitude=-7.3),
    )
    stack = make_stack(
        config=replace(config, max_name_length=10), geocoder=several_places_geocoder(*rows)
    )
    page = stack.client.get("/search?q=any")
    assert page.status_code == 200
    links = result_links(page)
    assert len(links) == 2
    assert any(link.endswith("?name=Short") for link in links)
    long_link = next(link for link in links if "name=" not in link)
    assert stack.client.get(long_link).status_code == 200


def test_a_result_without_a_name_falls_back_to_the_query_and_links_without_it(make_stack):
    rows = (place_row(None), place_row("Other", latitude=55.0, longitude=-7.3))
    stack = make_stack(geocoder=several_places_geocoder(*rows))
    query = "q" * 90
    page = stack.client.get(f"/search?q={query}")
    assert page.status_code == 200
    links = result_links(page)
    assert len(links) == 2
    nameless = next(link for link in links if query not in link and "name=Other" not in link)
    assert "name=" not in nameless
    assert stack.client.get(nameless).status_code == 200


# --- Waiting for a leader -----------------------------------------------------------


def test_a_waiter_is_throttled_when_the_leader_takes_too_long(config):
    handler = BlockingHandler()
    gate = ProviderGate(wait=0.05)
    client = datahub(config, handler, gate)
    key = datahub_key(client, "/slow")

    leader, outcomes = run_in_threads([lambda: client.fetch("/slow")])
    wait_until(handler.entered.is_set)
    with pytest.raises(Throttled) as caught:
        client.fetch("/slow")
    assert caught.value.retry_after == 1
    assert handler.calls == 1
    assert client.last_failure_at is None
    # The timed-out waiter has left, and the leader's key is still the only state.
    assert gate.waiting(key) == 0
    assert gate.in_progress() == 1

    handler.release.set()
    join(leader)
    assert outcomes[0][0] == "ok"
    assert gate.in_progress() == 0
    assert handler.calls == 1


def test_a_timed_out_waiter_is_served_stale_data_when_there_is_some(config):
    handler = BlockingHandler()
    handler.release.set()
    gate = ProviderGate(wait=0.05)
    client = datahub(config, handler, gate)
    client.fetch("/data")
    age_cache(config.cache_dir)
    handler.release.clear()
    handler.entered.clear()

    leader, _ = run_in_threads([lambda: client.fetch("/data")])
    wait_until(handler.entered.is_set)
    fetched = client.fetch("/data")
    assert fetched.stale is True
    assert handler.calls == 2
    assert client.last_failure_at is None
    handler.release.set()
    join(leader)
    assert gate.in_progress() == 0


# --- Bounded memory ---------------------------------------------------------------


def test_the_gate_holds_no_per_key_state_after_many_distinct_keys():
    gate = ProviderGate(search_rate=60, forecast_rate=60, max_in_flight=2)
    shape = (set(vars(gate)), id(gate.search), id(gate.forecast), id(gate._slots))

    for index in range(1000):
        assert gate.coalesce(f"key-{index}", lambda: None, lambda i=index: i) == index
    assert gate.in_progress() == 0

    for batch in range(20):
        keys = [f"batch-{batch}-{n}" for n in range(50)]
        threads, outcomes = run_in_threads(
            [lambda k=k: gate.coalesce(k, lambda: None, lambda: k) for k in keys]
        )
        join(threads)
        assert [value for _, value in outcomes] == keys
    assert gate.in_progress() == 0

    assert (set(vars(gate)), id(gate.search), id(gate.forecast), id(gate._slots)) == shape
    assert len(gate._flights) == 0


def test_failures_leave_nothing_behind():
    gate = ProviderGate()

    def fail():
        raise RuntimeError("boom")

    for index in range(100):
        with pytest.raises(RuntimeError):
            gate.coalesce(f"key-{index}", lambda: None, fail)
    assert gate.in_progress() == 0


def test_slots_are_returned_after_failures_and_throttling():
    gate = ProviderGate(forecast_rate=1, max_in_flight=2, wait=0.01, clock=FakeClock())
    with pytest.raises(RuntimeError):
        with gate.upstream(gate.forecast):
            raise RuntimeError("boom")
    with pytest.raises(Throttled):
        with gate.upstream(gate.forecast):
            pass
    # Both slots are free, so two can be held together, and a third is refused.
    with gate.upstream(), gate.upstream():
        with pytest.raises(Throttled):
            with gate.upstream():
                pass


def test_many_distinct_datahub_keys_leave_the_gate_empty(config):
    gate = ProviderGate(max_in_flight=4)
    client = datahub(config, lambda request: httpx.Response(200, json={}), gate)
    for index in range(1000):
        client.fetch(f"/path/{index}")
    assert gate.in_progress() == 0
