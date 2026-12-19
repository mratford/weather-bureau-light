"""Runtime configuration from the environment and an optional .env file."""

from __future__ import annotations

import ipaddress
import os
import re
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

from . import _int
from .origins import Origin, OriginError, parse_origin, parse_trusted_origin

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def load_env(path: Path | None = None) -> None:
    """Load the project's .env into the environment without overriding real variables."""
    load_dotenv(path or PROJECT_ROOT / ".env")


load_env()

# The Met Office publishes two live versions of this service. The guide describes
# 2.0.0, while the sample client uses 1.0.0. A key may be subscribed to only one,
# so the base URL is configurable and datahub.py can try both.
BASE_URL_V2 = "https://data.hub.api.metoffice.gov.uk/mo-blended-prob-forecast-feature-svc/2.0.0"
BASE_URL_V1 = "https://data.hub.api.metoffice.gov.uk/mo-site-specific-blended-probabilistic-forecast/1.0.0"

# NSWWS is a separate Weather DataHub product. Its Atom feed identifies the current
# warnings snapshot, so callers need only this service root.
NSWWS_BASE_URL = "https://data.hub.api.metoffice.gov.uk/nswws/v1.1"

# Credentials are sent only to this origin unless WBL_TRUSTED_ORIGINS lists others. The
# forecast and warnings products share it.
DEFAULT_ORIGIN = "https://data.hub.api.metoffice.gov.uk"
DEFAULT_TRUSTED_ORIGINS: frozenset[Origin] = frozenset({parse_origin(DEFAULT_ORIGIN)})

# These ids were confirmed by scripts/discover.py. They differ from the ids in the
# Met Office sample client, which still uses improver-*-spot-uk.
PERCENTILES_COLLECTION = "uk-spot-percentiles"
PROBABILITIES_COLLECTION = "uk-spot-probabilities"

# Locations and data belong to an instance rather than directly to the collection.
# The current instance is "blended", but it is resolved at runtime.
DEFAULT_INSTANCE = "blended"

# The free UK geocoder, used because BPF locations contain coordinates but no names.
POSTCODES_IO = "https://api.postcodes.io"

UK_TZ = ZoneInfo("Europe/London")

# The default site used when no location is configured. It is the site behind the
# weather.metoffice.gov.uk/forecast/u10jxj0u7 page this project replaces.
DEFAULT_LATITUDE = 51.6214
DEFAULT_LONGITUDE = 0.3053
DEFAULT_SITE_NAME = "Brentwood"


# Host header values accepted when WBL_TRUSTED_HOSTS is unset. An IPv6 address is
# written in brackets, as it appears in a Host header.
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "[::1]")
WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]", ""})

_HOST_NAME = re.compile(r"\.?[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*")


class ConfigError(RuntimeError):
    """Raised when required configuration is not provided."""


def normalise_host(entry: str) -> str:
    """Return a host name or address in the form a Host header carries it, without a port.

    A name beginning with a dot also matches its subdomains. IPv6 addresses gain the
    brackets a browser sends. Raises ValueError for anything else.
    """
    host = entry.strip().lower()
    bare = host.removeprefix("[").removesuffix("]")
    if ":" in bare:
        try:
            address = ipaddress.IPv6Address(bare)
        except ValueError:
            raise ValueError("a port or other extra text cannot be part of a host") from None
        return f"[{address.compressed}]"
    if not _HOST_NAME.fullmatch(host):
        raise ValueError("use plain ASCII host names or addresses, such as mymac.local")
    return host


def _trusted_hosts(value: str, listen_host: str) -> tuple[str, ...]:
    """Return the Host values to accept: the comma-separated `value`, or the defaults."""
    entries = [entry for entry in value.split(",") if entry.strip()]
    if not entries:
        hosts = list(LOOPBACK_HOSTS)
        if listen_host.strip().lower() not in WILDCARD_HOSTS:
            try:
                hosts.append(normalise_host(listen_host))
            except ValueError:
                pass
        return tuple(dict.fromkeys(hosts))
    hosts = []
    for entry in entries:
        try:
            hosts.append(normalise_host(entry))
        except ValueError as exc:
            raise ConfigError(
                f"WBL_TRUSTED_HOSTS entry {entry.strip()!r} is not valid: {exc}. List "
                "comma-separated host names or addresses without ports, such as "
                "localhost,mymac.local,192.168.1.20."
            ) from exc
    return tuple(dict.fromkeys(hosts))


def _trusted_origins(value: str) -> frozenset[Origin]:
    """Return the default origin plus the comma-separated origins in `value`."""
    origins = set(DEFAULT_TRUSTED_ORIGINS)
    for entry in value.split(","):
        if not entry.strip():
            continue
        try:
            origins.add(parse_trusted_origin(entry))
        except OriginError as exc:
            raise ConfigError(
                f"WBL_TRUSTED_ORIGINS entry {entry.strip()!r} is not valid: {exc}. Use "
                "comma-separated https origins such as https://host or https://host:8443."
            ) from exc
    return frozenset(origins)


def _require_trusted(name: str, url: str, trusted: frozenset[Origin]) -> None:
    try:
        origin = parse_origin(url)
    except OriginError as exc:
        raise ConfigError(f"{name} is not an acceptable https URL: {exc}.") from exc
    if origin not in trusted:
        raise ConfigError(
            f"{name} points at an origin that is not trusted. Add its origin (for "
            "example https://host) to WBL_TRUSTED_ORIGINS to send the API key there."
        )


@dataclass(frozen=True)
class Config:
    api_key: str
    base_url: str
    cache_dir: Path
    cache_ttl: int
    """Fallback cache lifetime, in seconds, for responses not tied to the forecast clock.

    Forecast and instance requests ignore this and expire when the wall-clock hour
    turns instead: the data rolls hourly, its time axis advancing a step, so refetching
    on that boundary keeps the table current at 24 calls a day per site rather than the
    96 a 15-minute TTL would cost. Hours that have already passed are dropped when the
    table is built, in model.py, rather than being left to the cache to expire.
    """
    site_catalogue_ttl: int
    default_site: str | None
    # The warnings subscription is optional. Without it, the forecast still works and
    # the page simply omits warnings.
    nswws_api_key: str = ""
    nswws_base_url: str = NSWWS_BASE_URL
    warnings_cache_ttl: int = 60
    # Origins that may receive a provider credential, including redirect destinations.
    trusted_origins: frozenset[Origin] = DEFAULT_TRUSTED_ORIGINS
    # Host header values the app answers to, without ports. A leading dot also matches
    # subdomains.
    trusted_hosts: tuple[str, ...] = LOOPBACK_HOSTS
    # Longest accepted search text, after trimming, and display name, in characters.
    max_search_length: int = 100
    max_name_length: int = 80
    # Global limits on work that goes upstream, per minute: geocoder searches and
    # DataHub requests that missed the cache.
    search_rate: int = 30
    forecast_miss_rate: int = 60
    # Provider requests allowed at once, across all providers, and how many seconds a
    # request waits for a place before it is throttled.
    max_in_flight: int = 4
    in_flight_wait: int = 5

    @classmethod
    def from_env(cls) -> Config:
        api_key = os.environ.get("METOFFICE_API_KEY", "").strip()
        if not api_key:
            raise ConfigError(
                "METOFFICE_API_KEY is not set. Copy .env.example to .env and add your "
                "Met Office DataHub API key."
            )
        trusted = _trusted_origins(os.environ.get("WBL_TRUSTED_ORIGINS", ""))
        base_url = os.environ.get("WBL_BASE_URL", BASE_URL_V2).rstrip("/")
        nswws_base_url = os.environ.get("WBL_NSWWS_BASE_URL", NSWWS_BASE_URL).rstrip("/")
        _require_trusted("WBL_BASE_URL", base_url, trusted)
        _require_trusted("WBL_NSWWS_BASE_URL", nswws_base_url, trusted)
        return cls(
            api_key=api_key,
            base_url=base_url,
            cache_dir=Path(os.environ.get("WBL_CACHE_DIR", PROJECT_ROOT / ".cache")),
            cache_ttl=int(os.environ.get("WBL_CACHE_TTL", "900")),
            site_catalogue_ttl=int(os.environ.get("WBL_SITE_TTL", str(7 * 24 * 3600))),
            default_site=os.environ.get("WBL_DEFAULT_SITE") or None,
            nswws_api_key=os.environ.get("METOFFICE_NSWWS_API_KEY", "").strip(),
            nswws_base_url=nswws_base_url,
            warnings_cache_ttl=int(os.environ.get("WBL_WARNINGS_TTL", "60")),
            trusted_origins=trusted,
            trusted_hosts=_trusted_hosts(
                os.environ.get("WBL_TRUSTED_HOSTS", ""), os.environ.get("WBL_HOST", "127.0.0.1")
            ),
            max_search_length=_int(os.environ, "WBL_MAX_SEARCH_LENGTH", 100, 1, 1000),
            max_name_length=_int(os.environ, "WBL_MAX_NAME_LENGTH", 80, 1, 1000),
            search_rate=_int(os.environ, "WBL_SEARCH_RATE", 30, 1, 6000),
            forecast_miss_rate=_int(os.environ, "WBL_FORECAST_MISS_RATE", 60, 1, 6000),
            max_in_flight=_int(os.environ, "WBL_MAX_IN_FLIGHT", 4, 1, 64),
            in_flight_wait=_int(os.environ, "WBL_IN_FLIGHT_WAIT", 5, 1, 60),
        )
