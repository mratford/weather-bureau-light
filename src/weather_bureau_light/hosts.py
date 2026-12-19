"""Exact matching of the Host header against the trusted host list."""

from __future__ import annotations

import ipaddress
import re
from collections.abc import Collection

_NAME = r"[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*"
_PORT = r"(?::[0-9]{1,5})?"
_NAME_HOST = re.compile(rf"(?P<host>{_NAME}){_PORT}")
_IPV6_HOST = re.compile(rf"\[(?P<address>[0-9a-f:.]+)\]{_PORT}")


def host_of(header: str | None) -> str | None:
    """Return the host in a Host header without its port, or None if it is malformed.

    The result is lower case. An IPv6 address is returned in brackets and compressed
    form, which is how the trusted list stores it.
    """
    if not header:
        return None
    value = header.lower()
    if match := _IPV6_HOST.fullmatch(value):
        try:
            return f"[{ipaddress.IPv6Address(match['address']).compressed}]"
        except ValueError:
            return None
    if match := _NAME_HOST.fullmatch(value):
        return match["host"]
    return None


def host_is_trusted(header: str | None, trusted: Collection[str]) -> bool:
    """Return whether a Host header names one of the trusted hosts.

    A trusted entry with a leading dot matches that name and its subdomains.
    """
    host = host_of(header)
    if host is None:
        return False
    for entry in trusted:
        if entry.startswith("."):
            if host == entry[1:] or host.endswith(entry):
                return True
        elif host == entry:
            return True
    return False
