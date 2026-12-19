"""Flask application for the forecast page."""

from __future__ import annotations

import logging
import re
from collections.abc import Collection
from datetime import datetime

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for
from werkzeug.exceptions import HTTPException

from .config import LOOPBACK_HOSTS, UK_TZ, Config, ConfigError
from .datahub import DataHubError
from .hosts import host_is_trusted
from .limits import Throttled
from .logs import describe
from .season import palette_for
from .service import ForecastService

log = logging.getLogger(__name__)

# Shown to users in place of exception text, which can name URLs or quote the provider.
FORECAST_UNAVAILABLE = "The forecast is unavailable right now. Please try again in a few minutes."
NOT_SET_UP = "The service is not set up correctly."
UNEXPECTED = "Something went wrong. Please try again in a few minutes."
UNKNOWN_HOST = "This service does not answer to that address."
SEARCH_TOO_LONG = "That search is too long. Please use a shorter place name or postcode."
NAME_TOO_LONG = "That place name is too long."

# Spot-site ids are short and alphanumeric. Anything else cannot be in the catalogue.
SITE_ID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")


def _stamp(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat(timespec="seconds")


def _require_trusted_host(wsgi_app, trusted: Collection[str]):
    """Wrap `wsgi_app` so a request whose Host is not listed gets a 400 before routing.

    Only the Host header the server received counts. Forwarded headers are not read, and
    the rejected value is neither echoed nor logged.
    """
    body = UNKNOWN_HOST.encode()
    headers = [
        ("Content-Type", "text/plain; charset=utf-8"),
        ("Content-Length", str(len(body))),
    ]

    def check(environ, start_response):
        if not host_is_trusted(environ.get("HTTP_HOST"), trusted):
            start_response("400 Bad Request", headers)
            return [body]
        return wsgi_app(environ, start_response)

    return check


def create_app(config: Config | None = None, service: ForecastService | None = None) -> Flask:
    app = Flask(__name__)
    app.config["WBL"] = config or Config.from_env()
    app.config["SERVICE"] = service or ForecastService(app.config["WBL"])
    app.wsgi_app = _require_trusted_host(
        app.wsgi_app, app.config["WBL"].trusted_hosts or LOOPBACK_HOSTS
    )

    def svc() -> ForecastService:
        return app.config["SERVICE"]

    @app.context_processor
    def season() -> dict[str, str]:
        """Return the masthead palette name for the current date."""
        return {"season": palette_for(datetime.now(UK_TZ).date())}

    @app.route("/")
    def index():
        site = svc().default_site()
        if site is None:
            abort(503, "No forecast sites available.")
        return redirect(url_for("forecast", site_id=site.id))

    def link_name(place_name: str) -> str | None:
        """Return the display name to pass to a forecast link, or None if it is too long."""
        return place_name if len(place_name) <= app.config["WBL"].max_name_length else None

    @app.route("/search")
    def search():
        query = (request.args.get("q") or "").strip()
        # Checked before any geocoder or catalogue work. The text is not echoed back.
        if len(query) > app.config["WBL"].max_search_length:
            page = render_template("search.html", query="", results=[], message=SEARCH_TOO_LONG)
            return page, 400
        results = svc().search(query) if query else []
        if len(results) == 1:
            # Name the page with the place found rather than the text typed, which may be
            # longer than a display name is allowed to be.
            name = link_name(results[0].place.name)
            return redirect(url_for("forecast", site_id=results[0].site.id, name=name))
        return render_template("search.html", query=query, results=results, link_name=link_name)

    @app.route("/forecast/<site_id>")
    def forecast(site_id: str):
        # Both are checked before the catalogue is loaded or a provider is asked.
        if not SITE_ID_RE.fullmatch(site_id):
            abort(404, "Unknown location.")
        name = request.args.get("name")
        if name and len(name) > app.config["WBL"].max_name_length:
            abort(400, NAME_TOO_LONG)

        service = svc()
        site = service.site(site_id)
        if site is None:
            abort(404, "Unknown location.")
        # Keep the name supplied by the search when one is available.
        if name:
            site = site.named(name)

        data = service.forecast(site)
        selected = data.day(request.args.get("date"))
        warnings = service.warnings(site)
        return render_template(
            "forecast.html", forecast=data, day=selected, site=site, warnings=warnings
        )

    @app.route("/healthz")
    def healthz():
        """Report the outcome of recent provider requests, for monitoring.

        This reads only the client's in-memory health state. It does not contact the
        provider, load the site catalogue or write to disk, even on the first request,
        so a 200 straight after a start or a long idle period does not show that the
        provider is reachable. A 503 means the most recent provider request failed,
        possibly while stale data is still being served.
        """
        client = svc().client
        healthy = client.last_failure_at is None or (
            client.last_success_at is not None
            and client.last_success_at >= client.last_failure_at
        )
        body = {
            "status": "ok" if healthy else "degraded",
            "last_success": _stamp(client.last_success_at),
            "last_failure": _stamp(client.last_failure_at),
        }
        return jsonify(body), (200 if healthy else 503)

    # These log the exception type and safe category only: exception messages and
    # tracebacks can contain URLs, keys and search terms.
    @app.errorhandler(DataHubError)
    def datahub_error(exc: DataHubError):
        log.error("DataHub error: %s", describe(exc))
        return render_template("error.html", message=FORECAST_UNAVAILABLE), 502

    @app.errorhandler(Throttled)
    def throttled(exc: Throttled):
        log.warning("Request throttled: %s", describe(exc))
        message = (
            "Too many requests right now. Please try again in "
            f"{exc.retry_after} second{'' if exc.retry_after == 1 else 's'}."
        )
        response = app.make_response(
            (render_template("error.html", heading="Too many requests", message=message), 429)
        )
        response.headers["Retry-After"] = str(exc.retry_after)
        return response

    @app.errorhandler(ConfigError)
    def config_error(exc: ConfigError):
        log.error("Configuration error: %s", describe(exc))
        return render_template("error.html", message=NOT_SET_UP), 500

    @app.errorhandler(Exception)
    def unexpected_error(exc: Exception):
        # Flask routes its own HTTP errors through this handler too; let it render them.
        if isinstance(exc, HTTPException):
            return exc
        log.error("Unexpected error: %s", describe(exc))
        return render_template("error.html", message=UNEXPECTED), 500

    return app
