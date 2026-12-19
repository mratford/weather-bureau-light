"""A service wired to a real DataHubClient and Geocoder over recording mock transports."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import httpx
from flask import Flask

from weather_bureau_light.config import Config
from weather_bureau_light.datahub import DataHubClient, DiskCache
from weather_bureau_light.geocode import Geocoder
from weather_bureau_light.limits import ProviderGate
from weather_bureau_light.service import ForecastService

from bpf_fixtures import (
    COLLECTIONS,
    INSTANCES,
    LOCATIONS,
    build_percentile_doc,
    build_probability_doc,
)
from http_recorder import Recorder

Handler = Callable[[httpx.Request], httpx.Response]


def provider_ok(request: httpx.Request) -> httpx.Response:
    """Answer the provider's endpoints with the synthetic BPF documents."""
    path = request.url.path
    if path.endswith("/collections"):
        return httpx.Response(200, json=COLLECTIONS)
    if path.endswith("/instances"):
        return httpx.Response(200, json=INSTANCES)
    if path.endswith("/locations"):
        return httpx.Response(200, json=LOCATIONS)
    if "/locations/" in path:
        names = request.url.params.get("parameter-name")
        wanted = names.split(",") if names else None
        build = build_probability_doc if "probabilities" in path else build_percentile_doc
        return httpx.Response(200, json=build(wanted))
    return httpx.Response(404)


@dataclass
class Stack:
    app: Flask
    client: object
    service: ForecastService
    provider: Recorder
    geocoder: Recorder
    config: Config
    gate: ProviderGate


def build_stack(
    config: Config, provider: Handler, geocoder: Handler, gate: ProviderGate | None = None
) -> Stack:
    """Build the stack. Without a `gate`, nothing is rate-limited or capped."""
    from weather_bureau_light.app import create_app

    gate = gate or ProviderGate()

    provider_rec, geocoder_rec = Recorder(provider), Recorder(geocoder)
    datahub = DataHubClient(
        config, client=httpx.Client(transport=httpx.MockTransport(provider_rec)), gate=gate
    )
    service = ForecastService(
        config,
        client=datahub,
        geocoder=Geocoder(
            DiskCache(config.cache_dir),
            client=httpx.Client(transport=httpx.MockTransport(geocoder_rec)),
            base_url="https://api.postcodes.io",
            gate=gate,
        ),
        gate=gate,
    )
    app = create_app(config=config, service=service)
    app.config["TESTING"] = True
    return Stack(app, app.test_client(), service, provider_rec, geocoder_rec, config, gate)
