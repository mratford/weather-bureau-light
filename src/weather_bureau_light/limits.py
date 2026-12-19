"""Limits on the work done for upstream providers.

A `ProviderGate` sits in front of every request that would go upstream. It coalesces
simultaneous misses for one cache entry, caps how many provider requests are in flight
and spends tokens from rate buckets. Limits are global rather than per client: behind a
proxy every client has the same address, and this is a personal service.

Cache hits never reach the gate. Nothing here is keyed by anything that outlives a
request: the single-flight map holds only the keys being fetched right now, and the
buckets and semaphore are created once.
"""

from __future__ import annotations

import copy
import math
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TypeVar

T = TypeVar("T")


class Throttled(RuntimeError):
    """Raised when a request is refused to protect the provider.

    `retry_after` is a whole number of seconds, at least one. This is not a provider
    failure, so it is never recorded as one.
    """

    status = 429
    category = "throttled"

    def __init__(self, retry_after: int = 1) -> None:
        # The argument is the exception's only arg, so copies can be rebuilt from it.
        retry_after = max(1, int(retry_after))
        super().__init__(retry_after)
        self.retry_after = retry_after

    def __str__(self) -> str:
        return f"Too many requests; retry in {self.retry_after}s"


class TokenBucket:
    """A thread-safe token bucket that holds `per_minute` tokens and refills steadily."""

    def __init__(
        self, per_minute: int, clock: Callable[[], float] = time.monotonic
    ) -> None:
        if per_minute < 1:
            raise ValueError("per_minute must be at least 1")
        self.capacity = float(per_minute)
        self._per_second = per_minute / 60.0
        self._clock = clock
        self._tokens = self.capacity
        self._updated = clock()
        self._lock = threading.Lock()

    def try_acquire(self) -> int:
        """Take a token and return 0, or return the seconds until one is available."""
        with self._lock:
            now = self._clock()
            elapsed = max(0.0, now - self._updated)
            self._updated = now
            self._tokens = min(self.capacity, self._tokens + elapsed * self._per_second)
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return 0
            # The small allowance keeps float error from adding a whole extra second.
            return max(1, math.ceil((1.0 - self._tokens) / self._per_second - 1e-9))


class _Flight:
    """A fetch in progress for one key."""

    def __init__(self) -> None:
        self.done = threading.Event()
        self.error: BaseException | None = None
        self.waiters = 0


def _copy_of(exc: Exception) -> Exception:
    """Return a copy for another thread to raise, so tracebacks are not shared."""
    try:
        clone = copy.copy(exc)
    except Exception:
        return exc
    return clone if isinstance(clone, type(exc)) else exc


class ProviderGate:
    """Coalesce, cap and rate-limit requests to upstream providers.

    With no arguments nothing is capped or rate-limited, although simultaneous misses
    for one key are still coalesced.
    """

    def __init__(
        self,
        search_rate: int | None = None,
        forecast_rate: int | None = None,
        max_in_flight: int | None = None,
        wait: float = 5.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.search = None if search_rate is None else TokenBucket(search_rate, clock)
        self.forecast = None if forecast_rate is None else TokenBucket(forecast_rate, clock)
        self._slots = None if max_in_flight is None else threading.BoundedSemaphore(max_in_flight)
        self.wait = wait
        self._lock = threading.Lock()
        self._flights: dict[str, _Flight] = {}

    @classmethod
    def from_config(cls, config) -> ProviderGate:
        return cls(
            search_rate=config.search_rate,
            forecast_rate=config.forecast_miss_rate,
            max_in_flight=config.max_in_flight,
            wait=config.in_flight_wait,
        )

    @contextmanager
    def upstream(self, bucket: TokenBucket | None = None) -> Iterator[None]:
        """Hold an in-flight slot, and spend a token from `bucket`, around one request.

        The slot comes first so a token is only spent on a request that will be made.
        Raises Throttled when no slot frees up within the wait or the bucket is empty.
        """
        if self._slots is not None and not self._slots.acquire(timeout=self.wait):
            raise Throttled(math.ceil(self.wait))
        try:
            if bucket is not None:
                retry_after = bucket.try_acquire()
                if retry_after:
                    raise Throttled(retry_after)
            yield
        finally:
            if self._slots is not None:
                self._slots.release()

    def coalesce(self, key: str, lookup: Callable[[], T | None], produce: Callable[[], T]) -> T:
        """Return `lookup()` if it finds the entry, else the result of `produce()`.

        Of the callers that miss on one key at once, the first (the leader) runs
        `produce`, which should store its result where `lookup` finds it. The others wait
        for it, up to the in-flight wait, then look again. A waiter whose wait runs out
        raises Throttled rather than taking over. If they still find nothing and the
        leader failed, they raise a copy of its exception rather than each going
        upstream. The key is removed when the leader finishes, so no per-key state
        outlives the request.
        """
        while True:
            with self._lock:
                flight = self._flights.get(key)
                leader = flight is None
                if leader:
                    flight = self._flights[key] = _Flight()
                else:
                    flight.waiters += 1

            if leader:
                try:
                    # An earlier leader may have stored the entry since this caller missed.
                    hit = lookup()
                    return hit if hit is not None else produce()
                except BaseException as exc:
                    flight.error = exc
                    raise
                finally:
                    with self._lock:
                        del self._flights[key]
                    flight.done.set()

            finished = flight.done.wait(self.wait)
            with self._lock:
                flight.waiters -= 1
            if not finished:
                # A slow leader must not tie up every worker thread. Waiting is bounded
                # like waiting for an in-flight slot, and the caller does not take over.
                raise Throttled(math.ceil(self.wait))
            hit = lookup()
            if hit is not None:
                return hit
            if isinstance(flight.error, Exception):
                raise _copy_of(flight.error)

    def in_progress(self) -> int:
        """Return how many keys are being fetched now."""
        with self._lock:
            return len(self._flights)

    def waiting(self, key: str) -> int:
        """Return how many callers have joined the fetch of `key`."""
        with self._lock:
            flight = self._flights.get(key)
            return 0 if flight is None else flight.waiters
