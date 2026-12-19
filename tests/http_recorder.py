"""A mock transport that records every request and whether it carried a credential."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from weather_bureau_light.origins import Origin, OriginError, parse_origin


@dataclass(frozen=True)
class Seen:
    url: str
    # None when the URL cannot be parsed into an origin.
    origin: Origin | None
    has_key: bool


class Recorder:
    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.seen: list[Seen] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        try:
            origin = parse_origin(url)
        except OriginError:
            origin = None
        self.seen.append(Seen(url, origin, "apikey" in request.headers))
        return self.handler(request)

    def client(self, **kwargs) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self), **kwargs)

    @property
    def urls(self) -> list[str]:
        return [s.url for s in self.seen]

    def assert_keys_stay_on(self, allowed) -> None:
        keyed = [s for s in self.seen if s.has_key]
        assert keyed, "no authenticated request was made"
        assert all(s.origin in allowed for s in keyed), [s.url for s in keyed]

    def assert_never_requested(self, needle: str) -> None:
        assert not any(needle in url for url in self.urls), self.urls
