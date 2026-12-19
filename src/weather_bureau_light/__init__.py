"""A local version of the former Met Office forecast page."""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from typing import Any

from .logs import configure_logging

log = logging.getLogger(__name__)

# The Flask development server runs the debugger, which executes code for anyone who can
# reach it, so it is limited to this machine.
LOOPBACK_LISTEN_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})

MAX_HEADER_BYTES = 32 * 1024
# The app only answers GET requests, so request bodies can be tiny.
MAX_BODY_BYTES = 64 * 1024
CLEANUP_INTERVAL_SECONDS = 30


def _int(env: Mapping[str, str], name: str, default: int, low: int, high: int) -> int:
    from .config import ConfigError

    raw = env.get(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError(f"{name} must be a whole number, not {raw!r}.") from None
    if not low <= value <= high:
        raise ConfigError(f"{name} must be between {low} and {high}, not {value}.")
    return value


def listen_address(env: Mapping[str, str]) -> tuple[str, int]:
    """Return the host and port to listen on."""
    return env.get("WBL_HOST", "").strip() or "127.0.0.1", _int(env, "WBL_PORT", 5000, 1, 65535)


def serve_options(env: Mapping[str, str]) -> dict[str, Any]:
    """Return the keyword arguments for waitress.serve in service mode.

    The service is one process with a bounded thread pool, because the provider health
    state lives in memory. Forwarded headers are discarded rather than trusted.
    """
    host, port = listen_address(env)
    return {
        "host": host,
        "port": port,
        "threads": _int(env, "WBL_THREADS", 8, 1, 64),
        "connection_limit": _int(env, "WBL_CONNECTION_LIMIT", 64, 1, 1000),
        "channel_timeout": _int(env, "WBL_CHANNEL_TIMEOUT", 30, 1, 3600),
        "max_request_header_size": MAX_HEADER_BYTES,
        "max_request_body_size": MAX_BODY_BYTES,
        "cleanup_interval": CLEANUP_INTERVAL_SECONDS,
        "trusted_proxy": None,
        "clear_untrusted_proxy_headers": True,
        "ident": "weather-bureau-light",
    }


def main() -> None:
    # The log level may come from .env, so load it before reading the level.
    from .config import load_env

    load_env()
    configure_logging(os.environ.get("WBL_LOG_LEVEL", "INFO"))

    from .app import create_app
    from .config import WILDCARD_HOSTS, ConfigError

    try:
        app = create_app()
        host, port = listen_address(os.environ)
        options = serve_options(os.environ)
    except ConfigError as exc:
        raise SystemExit(f"ERROR: {exc}")

    debug = os.environ.get("WBL_DEBUG") == "1"
    if debug and host.lower() not in LOOPBACK_LISTEN_HOSTS:
        raise SystemExit(
            "ERROR: WBL_DEBUG=1 runs the development server with the Werkzeug debugger, which "
            "allows remote code execution, so it needs WBL_HOST to be 127.0.0.1, ::1 or "
            "localhost. Unset WBL_DEBUG to run the service."
        )

    if not os.environ.get("WBL_TRUSTED_HOSTS", "").strip() and host.lower() in WILDCARD_HOSTS:
        log.warning(
            "Listening on all addresses but WBL_TRUSTED_HOSTS is not set, so requests that "
            "use a LAN name or address are rejected. List those names in WBL_TRUSTED_HOSTS."
        )

    print(f"Weather Bureau Light: http://{host}:{port}/")
    if debug:
        app.run(host=host, port=port, debug=True)
    else:
        import waitress

        waitress.serve(app, **options)
