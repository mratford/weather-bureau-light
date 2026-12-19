"""Flask application for the forecast page."""

from __future__ import annotations

import logging
from datetime import datetime

from flask import Flask, abort, jsonify, redirect, render_template, request, url_for
from werkzeug.exceptions import HTTPException

from .config import UK_TZ, Config, ConfigError
from .datahub import DataHubError
from .logs import describe
from .season import palette_for
from .service import ForecastService

log = logging.getLogger(__name__)

# Shown to users in place of exception text, which can name URLs or quote the provider.
FORECAST_UNAVAILABLE = "The forecast is unavailable right now. Please try again in a few minutes."
NOT_SET_UP = "The service is not set up correctly."
UNEXPECTED = "Something went wrong. Please try again in a few minutes."


def _stamp(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat(timespec="seconds")


def create_app(config: Config | None = None, service: ForecastService | None = None) -> Flask:
    app = Flask(__name__)
    app.config["WBL"] = config or Config.from_env()
    app.config["SERVICE"] = service or ForecastService(app.config["WBL"])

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

    @app.route("/search")
    def search():
        query = (request.args.get("q") or "").strip()
        results = svc().search(query) if query else []
        if len(results) == 1:
            return redirect(url_for("forecast", site_id=results[0].site.id, name=query))
        return render_template("search.html", query=query, results=results)

    @app.route("/forecast/<site_id>")
    def forecast(site_id: str):
        service = svc()
        site = service.site(site_id)
        if site is None:
            abort(404, "Unknown location.")
        # Keep the name supplied by the search when one is available.
        if request.args.get("name"):
            site = site.named(request.args["name"])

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
