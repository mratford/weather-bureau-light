"""Origin checks that keep provider credentials on trusted HTTPS origins.

An origin is the scheme, hostname and effective port of a URL. A credential is sent
only to a URL whose origin is in an allowed set, and redirects are followed by hand so
that each destination is checked before the next request carries the credential.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

import httpx

# (scheme, lowercased hostname, effective port)
Origin = tuple[str, str, int]

MAX_REDIRECTS = 3

HTTPS_PORT = 443


class OriginError(ValueError):
    """Raised when a request cannot be made safely with a credential."""


class UntrustedOriginError(OriginError):
    """Raised when a URL is malformed or its origin is not allowed."""


class RedirectLimitError(OriginError):
    """Raised when a request is redirected more times than allowed."""


def _parse(url: str | httpx.URL) -> httpx.URL:
    try:
        return httpx.URL(url)
    except (UnicodeError, httpx.InvalidURL, ValueError) as exc:
        raise UntrustedOriginError("Malformed URL") from exc


def _origin_of(parsed: httpx.URL) -> Origin:
    # Reading the host or port can fail for addresses that parse, such as an invalid
    # internationalised host name.
    try:
        scheme, userinfo, host, port = parsed.scheme, parsed.userinfo, parsed.host, parsed.port
    except (UnicodeError, httpx.InvalidURL, ValueError) as exc:
        raise UntrustedOriginError("Malformed URL") from exc
    if scheme != "https":
        raise UntrustedOriginError("Only https URLs are allowed")
    if userinfo:
        raise UntrustedOriginError("URLs with embedded credentials are not allowed")
    if not host:
        raise UntrustedOriginError("URL has no host")
    return ("https", host, port or HTTPS_PORT)


def parse_origin(url: str | httpx.URL) -> Origin:
    """Return the origin of an absolute https URL, which may include a path."""
    return _origin_of(_parse(url))


def parse_trusted_origin(entry: str) -> Origin:
    """Parse a configured origin such as ``https://host`` or ``https://host:8443``."""
    parsed = _parse(entry.strip())
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise UntrustedOriginError("A trusted origin must not include a path")
    return _origin_of(parsed)


def origin_set(urls: Iterable[str]) -> frozenset[Origin]:
    return frozenset(parse_origin(url) for url in urls)


def check_url(
    url: str | httpx.URL, allowed: Iterable[Origin], base: str | httpx.URL | None = None
) -> httpx.URL:
    """Return the absolute URL if its origin is allowed, otherwise raise.

    A relative `url` is resolved against `base` first, so the check applies to the
    address that would actually be requested.
    """
    if base is None:
        parsed = _parse(url)
    else:
        try:
            parsed = _parse(base).join(str(url))
        except (UnicodeError, httpx.InvalidURL, ValueError) as exc:
            raise UntrustedOriginError("Malformed URL") from exc
    if _origin_of(parsed) not in allowed:
        raise UntrustedOriginError("URL origin is not trusted")
    return parsed


def get_trusted(
    client: httpx.Client,
    url: str,
    allowed: Iterable[Origin],
    *,
    headers: Mapping[str, str],
    params: dict[str, str] | None = None,
    max_redirects: int = MAX_REDIRECTS,
) -> httpx.Response:
    """GET `url` with `headers`, which may carry a credential, within trusted origins.

    The URL and every redirect destination are checked before the request that would
    carry the credential is sent. Automatic redirects are turned off on each request,
    so this also holds for an injected client.
    """
    allowed = frozenset(allowed)
    current = check_url(url, allowed)
    query: Any = params or None
    for _ in range(max_redirects + 1):
        try:
            response = client.get(current, params=query, headers=headers, follow_redirects=False)
        except UnicodeError as exc:
            # HTTPX reads the redirect host while building the response, even when it
            # will not follow it, and fails on an invalid internationalised host name.
            raise UntrustedOriginError("Malformed URL") from exc
        # Only a standard redirect status with a Location header is followed.
        if not response.has_redirect_location:
            return response
        # The redirect target carries its own query string.
        query = None
        current = check_url(response.headers["location"], allowed, base=response.request.url)
    raise RedirectLimitError("Too many redirects")
