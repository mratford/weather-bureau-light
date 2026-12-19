"""Tests for environment configuration and trusted origins."""

from __future__ import annotations

import pytest

from weather_bureau_light.config import (
    BASE_URL_V1,
    BASE_URL_V2,
    DEFAULT_TRUSTED_ORIGINS,
    NSWWS_BASE_URL,
    Config,
    ConfigError,
)
from weather_bureau_light.origins import parse_origin

VARIABLES = [
    "METOFFICE_API_KEY",
    "METOFFICE_NSWWS_API_KEY",
    "WBL_BASE_URL",
    "WBL_NSWWS_BASE_URL",
    "WBL_TRUSTED_ORIGINS",
    "WBL_CACHE_DIR",
    "WBL_CACHE_TTL",
    "WBL_SITE_TTL",
    "WBL_DEFAULT_SITE",
    "WBL_WARNINGS_TTL",
    "WBL_MAX_SEARCH_LENGTH",
    "WBL_MAX_NAME_LENGTH",
    "WBL_SEARCH_RATE",
    "WBL_FORECAST_MISS_RATE",
    "WBL_MAX_IN_FLIGHT",
    "WBL_IN_FLIGHT_WAIT",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch, tmp_path):
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("METOFFICE_API_KEY", "fake-key")
    monkeypatch.setenv("WBL_CACHE_DIR", str(tmp_path / "cache"))


def test_defaults_trust_only_the_documented_origin():
    config = Config.from_env()
    assert config.trusted_origins == DEFAULT_TRUSTED_ORIGINS
    assert config.base_url == BASE_URL_V2
    assert config.nswws_base_url == NSWWS_BASE_URL


def test_both_forecast_versions_are_on_the_default_origin():
    for url in (BASE_URL_V1, BASE_URL_V2, NSWWS_BASE_URL):
        assert parse_origin(url) in DEFAULT_TRUSTED_ORIGINS


def test_direct_construction_gets_the_safe_default(tmp_path):
    config = Config(
        api_key="k",
        base_url=BASE_URL_V2,
        cache_dir=tmp_path,
        cache_ttl=1,
        site_catalogue_ttl=1,
        default_site=None,
    )
    assert config.trusted_origins == DEFAULT_TRUSTED_ORIGINS


def test_known_version_urls_need_no_trusted_origins(monkeypatch):
    monkeypatch.setenv("WBL_BASE_URL", BASE_URL_V1 + "/")
    assert Config.from_env().base_url == BASE_URL_V1


@pytest.mark.parametrize("name", ["WBL_BASE_URL", "WBL_NSWWS_BASE_URL"])
def test_override_to_another_origin_is_refused_without_a_trusted_origin(monkeypatch, name):
    monkeypatch.setenv(name, "https://proxy.example/forecast/2.0.0")
    with pytest.raises(ConfigError, match=name):
        Config.from_env()


@pytest.mark.parametrize("name", ["WBL_BASE_URL", "WBL_NSWWS_BASE_URL"])
def test_override_is_accepted_when_its_origin_is_listed(monkeypatch, name):
    monkeypatch.setenv(name, "https://proxy.example/forecast/2.0.0")
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", "https://other.example, https://PROXY.example:443")
    config = Config.from_env()
    assert parse_origin("https://proxy.example") in config.trusted_origins
    assert parse_origin("https://other.example") in config.trusted_origins
    assert DEFAULT_TRUSTED_ORIGINS <= config.trusted_origins


def test_override_on_a_different_port_needs_that_port_listed(monkeypatch):
    monkeypatch.setenv("WBL_BASE_URL", "https://proxy.example:8443/x")
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", "https://proxy.example")
    with pytest.raises(ConfigError):
        Config.from_env()
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", "https://proxy.example:8443")
    assert Config.from_env().base_url == "https://proxy.example:8443/x"


def test_http_override_is_refused_even_when_listed(monkeypatch):
    monkeypatch.setenv("WBL_BASE_URL", "http://proxy.example/x")
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", "http://proxy.example")
    with pytest.raises(ConfigError, match="WBL_TRUSTED_ORIGINS"):
        Config.from_env()


def test_http_base_url_is_refused_when_the_https_origin_is_listed(monkeypatch):
    monkeypatch.setenv("WBL_BASE_URL", "http://proxy.example/x")
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", "https://proxy.example")
    with pytest.raises(ConfigError, match="WBL_BASE_URL"):
        Config.from_env()


@pytest.mark.parametrize(
    "entry",
    ["proxy.example", "https://user@proxy.example", "https://proxy.example/path", "https://"],
)
def test_invalid_trusted_origin_entries_are_refused(monkeypatch, entry):
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", entry)
    with pytest.raises(ConfigError, match="WBL_TRUSTED_ORIGINS"):
        Config.from_env()


def test_empty_entries_in_the_list_are_ignored(monkeypatch):
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", " , ,")
    assert Config.from_env().trusted_origins == DEFAULT_TRUSTED_ORIGINS


def test_lookalike_override_is_refused(monkeypatch):
    monkeypatch.setenv("WBL_BASE_URL", "https://data.hub.api.metoffice.gov.uk.evil.example/x")
    with pytest.raises(ConfigError):
        Config.from_env()


def test_invalid_idna_host_is_a_config_error(monkeypatch):
    monkeypatch.setenv("WBL_TRUSTED_ORIGINS", "https://xn--data-hub.example")
    with pytest.raises(ConfigError, match="WBL_TRUSTED_ORIGINS"):
        Config.from_env()
    monkeypatch.delenv("WBL_TRUSTED_ORIGINS")
    monkeypatch.setenv("WBL_BASE_URL", "https://xn--data-hub.example/x")
    with pytest.raises(ConfigError, match="WBL_BASE_URL"):
        Config.from_env()


LIMITS = {
    "WBL_MAX_SEARCH_LENGTH": "max_search_length",
    "WBL_MAX_NAME_LENGTH": "max_name_length",
    "WBL_SEARCH_RATE": "search_rate",
    "WBL_FORECAST_MISS_RATE": "forecast_miss_rate",
    "WBL_MAX_IN_FLIGHT": "max_in_flight",
    "WBL_IN_FLIGHT_WAIT": "in_flight_wait",
}


def test_limits_default_to_the_documented_values():
    config = Config.from_env()
    assert (
        config.max_search_length,
        config.max_name_length,
        config.search_rate,
        config.forecast_miss_rate,
        config.max_in_flight,
        config.in_flight_wait,
    ) == (100, 80, 30, 60, 4, 5)


@pytest.mark.parametrize("name", LIMITS)
def test_limits_can_be_set_from_the_environment(monkeypatch, name):
    monkeypatch.setenv(name, "7")
    assert getattr(Config.from_env(), LIMITS[name]) == 7


@pytest.mark.parametrize("name", LIMITS)
@pytest.mark.parametrize("value", ["abc", "1.5", "0", "-1", "100000"])
def test_bad_limits_are_configuration_errors(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigError, match=name):
        Config.from_env()
