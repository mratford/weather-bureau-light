"""Smoke-test the production entry point over real HTTP, using fake data only.

Run it with:

    uv run python scripts/smoke.py [--show-log]

It seeds a temporary cache by running the real clients against mock transports, starts
the installed `weather-bureau-light` console script (waitress) on a free loopback port,
and checks the pages it serves. A line is printed per check, and the exit status is
non-zero if any check fails.

No request leaves this machine. The server runs with a clean environment, fake keys and
a dead proxy for every outgoing connection, so anything not in the cache fails at once.
Searches, the stale banner and the missing-precipitation fallback depend on the cache
holding exactly what the server reads, which is why the seeding uses the real clients.
"""

from __future__ import annotations

import http.client
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import httpx

ROOT = Path(__file__).resolve().parents[1]
# The synthetic provider documents are shared with the test suite.
sys.path.insert(0, str(ROOT / "tests"))

from bpf_fixtures import (  # noqa: E402
    COLLECTIONS,
    INSTANCES,
    LOCATIONS,
    PROBABILITY_PARAM,
    SITE_ID,
    build_percentile_doc,
    build_probability_doc,
    geocoder_handler,
)
from warning_fixtures import feed_with, warning_document  # noqa: E402

API_KEY = "smoke-test-key"
NSWWS_KEY = "smoke-nswws-key"
# A name that no resolver knows, so it is accepted only because it is listed.
FAKE_NAME = "weather.smoke.test"
TRUSTED_HOSTS = ("localhost", "127.0.0.1", FAKE_NAME)
# Every outgoing connection goes here and is refused, since nothing listens on port 9.
DEAD_PROXY_PORT = 9
DEAD_PROXY = f"http://127.0.0.1:{DEAD_PROXY_PORT}"

DEFAULT_SITE = SITE_ID
STALE_SITE = "00000003"
NO_PRECIP_SITE = "00000009"

# Searches that the fake geocoder answers.
PLACE_QUERY = "London"
POSTCODE_QUERY = "CM14 4BX"

FORECAST_HOURS = 72
STALE_AGE_HOURS = 5
STARTUP_TIMEOUT = 15.0
REQUEST_TIMEOUT = 20.0
# Forecast entries younger than this survive the hour turning, as in datahub.DiskCache.
HOUR_FLOOR_SECONDS = 300


class SmokeError(Exception):
    """A precondition failed, so the checks cannot be trusted."""


def _hour(stamp: float) -> int:
    return int(stamp // 3600)


# --- Environment ---


def server_env(cache_dir: Path, port: int) -> dict[str, str]:
    """Return the complete environment for the server: nothing is inherited but PATH."""
    proxy = {name: DEAD_PROXY for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY")}
    return {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONUNBUFFERED": "1",
        # The checkout's own .env, if it has one, must not add settings.
        "PYTHON_DOTENV_DISABLED": "1",
        "METOFFICE_API_KEY": API_KEY,
        "METOFFICE_NSWWS_API_KEY": NSWWS_KEY,
        "WBL_CACHE_DIR": str(cache_dir),
        "WBL_HOST": "127.0.0.1",
        "WBL_PORT": str(port),
        "WBL_TRUSTED_HOSTS": ",".join(TRUSTED_HOSTS),
        # Long enough that the warnings cache does not expire during a slow run.
        "WBL_WARNINGS_TTL": "600",
        **proxy,
        "NO_PROXY": "",
    }


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def console_script() -> Path:
    """Return the installed entry point, not a stand-in built from create_app."""
    name = "weather-bureau-light"
    for directory in (Path(sys.prefix) / "bin", ROOT / ".venv" / "bin"):
        script = directory / name
        if script.is_file() and os.access(script, os.X_OK):
            return script
    raise SmokeError(f"{name} is not installed in this environment; run `uv sync`.")


def assert_dotenv_not_loaded(extra_env: dict[str, str] | None = None) -> None:
    """Check that importing the package under the server's settings reads no .env.

    A .env in the checkout would otherwise add settings the smoke test did not choose.
    Loading is switched off for the server, and this proves it from a fresh process.
    """
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHON_DOTENV_DISABLED": "1",
        **(extra_env or {}),
    }
    probe = (
        "import os, weather_bureau_light.config; "
        "print(*sorted(k for k in os.environ if k.startswith(('WBL_', 'METOFFICE_'))))"
    )
    run = subprocess.run(
        [sys.executable, "-c", probe],
        env=env,
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if run.returncode:
        raise SmokeError("The package could not be imported to check for a .env.")
    if run.stdout.strip():
        raise SmokeError(f"A .env was loaded and set: {run.stdout.strip()}")


def assert_requests_go_nowhere(env: dict[str, str], cache_dir: Path) -> None:
    """Check the clients the server builds route every request to the dead proxy."""
    try:
        with socket.create_connection(("127.0.0.1", DEAD_PROXY_PORT), timeout=1):
            raise SmokeError(f"Something is listening on {DEAD_PROXY}, so it is not a dead proxy.")
    except OSError:
        pass

    with mock.patch.dict(os.environ, env, clear=True):
        from weather_bureau_light.config import POSTCODES_IO, Config
        from weather_bureau_light.datahub import DataHubClient, DiskCache
        from weather_bureau_light.geocode import Geocoder
        from weather_bureau_light.warnings import WarningsClient

        config = Config.from_env()
        owners = {
            "datahub": DataHubClient(config),
            "warnings": WarningsClient(config),
            "geocoder": Geocoder(DiskCache(cache_dir)),
        }
    urls = (config.base_url, config.nswws_base_url, POSTCODES_IO)
    try:
        for name, owner in owners.items():
            for url in urls:
                # These are httpx internals, which is acceptable for a guard: if they
                # change, this fails instead of letting a request through unchecked.
                transport = owner._client._transport_for_url(httpx.URL(url))
                proxy = getattr(getattr(transport, "_pool", None), "_proxy_url", None)
                if proxy is None or proxy.host != b"127.0.0.1" or proxy.port != DEAD_PROXY_PORT:
                    raise SmokeError(f"The {name} client would not use the dead proxy for {url}.")
    finally:
        for owner in owners.values():
            owner.close()


# --- Seeding ---


def _mock_client(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


class Seeder:
    """Fills the cache by running the real clients against mock providers."""

    def __init__(
        self, env: dict[str, str], cache_dir: Path, clock: Callable[[], float] = time.time
    ) -> None:
        self.env = env
        self.cache_dir = cache_dir
        self.clock = clock
        self.seeded_hour = _hour(clock())
        self.seeds = 0
        # Forecast entries for the stale site that should be backdated, as paths.
        self.stale_entries: list[Path] = []

    def _entries(self) -> dict[str, int]:
        return {p.name: p.stat().st_mtime_ns for p in self.cache_dir.glob("*.json")}

    def _provider(self, start: datetime) -> Callable[[httpx.Request], httpx.Response]:
        def handler(request: httpx.Request) -> httpx.Response:
            if request.headers.get("apikey") != API_KEY:
                return httpx.Response(401)
            path = request.url.path
            if path.endswith("/collections"):
                return httpx.Response(200, json=COLLECTIONS)
            if path.endswith("/instances"):
                return httpx.Response(200, json=INSTANCES)
            if path.endswith("/locations"):
                return httpx.Response(200, json=LOCATIONS)
            if "/locations/" in path:
                probabilities = "probabilities" in path
                if probabilities and path.endswith(NO_PRECIP_SITE):
                    return httpx.Response(404)
                names = request.url.params.get("parameter-name")
                wanted = names.split(",") if names else None
                build = build_probability_doc if probabilities else build_percentile_doc
                return httpx.Response(200, json=build(wanted, hours=FORECAST_HOURS, start=start))
            return httpx.Response(404)

        return handler

    @staticmethod
    def _warnings(request: httpx.Request) -> httpx.Response:
        from weather_bureau_light.config import DEFAULT_ORIGIN, NSWWS_BASE_URL

        if request.headers.get("apikey") != NSWWS_KEY:
            return httpx.Response(401)
        if request.url.path.endswith("/objects/feed"):
            return httpx.Response(200, text=feed_with(f"{NSWWS_BASE_URL}/objects/issued/current"))
        if request.url.path.endswith("/objects/issued/current"):
            assert str(request.url).startswith(DEFAULT_ORIGIN)
            return httpx.Response(200, json=warning_document())
        return httpx.Response(404)

    def seed(self) -> None:
        """Fetch everything the checks read, through the real service."""
        self.seeded_hour = _hour(self.clock())
        self.seeds += 1
        start = datetime.fromtimestamp(self.seeded_hour * 3600, timezone.utc)

        # The seeding expects the site without probabilities to log a warning.
        logging.disable(logging.WARNING)
        try:
            self._seed(start)
        finally:
            logging.disable(logging.NOTSET)

    def _seed(self, start: datetime) -> None:
        with mock.patch.dict(os.environ, self.env, clear=True):
            from weather_bureau_light.config import Config
            from weather_bureau_light.datahub import DataHubClient, DiskCache
            from weather_bureau_light.geocode import Geocoder
            from weather_bureau_light.service import ForecastService
            from weather_bureau_light.warnings import WarningsClient

            config = Config.from_env()
            service = ForecastService(
                config,
                client=DataHubClient(config, client=_mock_client(self._provider(start))),
                geocoder=Geocoder(DiskCache(config.cache_dir), client=_mock_client(geocoder_handler)),
                warnings_client=WarningsClient(config, client=_mock_client(self._warnings)),
            )
        try:
            default = service.default_site()
            if default is None or default.id != DEFAULT_SITE:
                raise SmokeError(f"The default site is {default and default.id}, not {DEFAULT_SITE}.")
            for query in (PLACE_QUERY, POSTCODE_QUERY):
                if not service.search(query):
                    raise SmokeError("A seeded search found nothing.")

            for site_id in (DEFAULT_SITE, NO_PRECIP_SITE, STALE_SITE):
                site = service.site(site_id)
                before = self._entries()
                forecast = service.forecast(site)
                if forecast.stale or len(forecast.days) < 3:
                    raise SmokeError(f"The seeded forecast for {site_id} is unusable.")
                service.warnings(site)
                if site_id == STALE_SITE:
                    after = self._entries()
                    written = [self.cache_dir / n for n, m in after.items() if before.get(n) != m]
                    if written:
                        # Only the percentile entry is aged, so one miss is made, not two.
                        self.stale_entries = [p for p in written if self._is_percentiles(p)]
        finally:
            service.close()

    @staticmethod
    def _is_percentiles(path: Path) -> bool:
        coverages = json.loads(path.read_text())["payload"]["coverages"]
        return all(c["id"] != PROBABILITY_PARAM for c in coverages)

    def reseed_if_hour_changed(self) -> bool:
        """Seed again if the clock hour has turned since the last seeding.

        Forecast entries are hour-aligned, so an entry older than the floor stops being
        fresh once the hour turns, and a page checked as not stale would be stale.
        """
        if _hour(self.clock()) == self.seeded_hour:
            return False
        print("note  the hour changed since seeding; seeding again so pages are not stale")
        self.seed()
        return True

    def backdate_stale_site(self) -> None:
        """Age the stale site's forecast entries, so the server must refetch and fails."""
        if not self.stale_entries:
            raise SmokeError("No forecast entry was recorded for the stale site.")
        for path in self.stale_entries:
            envelope = json.loads(path.read_text())
            envelope["stored_at"] = time.time() - STALE_AGE_HOURS * 3600
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(envelope))
            os.replace(tmp, path)


# --- The server ---


class Server:
    """The console script on a loopback port, with its output captured to a file."""

    def __init__(self, env: dict[str, str], port: int, log_path: Path) -> None:
        self.env = env
        self.port = port
        self.log_path = log_path
        self.proc: subprocess.Popen | None = None

    def __enter__(self) -> Server:
        with self.log_path.open("wb") as log:
            self.proc = subprocess.Popen(
                [str(console_script())],
                env=self.env,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=log,
                stderr=subprocess.STDOUT,
            )
        try:
            self._wait_until_ready()
        except BaseException:
            self.__exit__()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        proc = self.proc
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()

    def _wait_until_ready(self) -> None:
        assert self.proc is not None
        deadline = time.monotonic() + STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                raise SmokeError(f"The server exited with status {self.proc.returncode}.")
            try:
                if self.get("/healthz").status == 200:
                    return
            except OSError:
                time.sleep(0.1)
        raise SmokeError(f"The server was not ready after {STARTUP_TIMEOUT:.0f} s.")

    def output(self) -> str:
        return self.log_path.read_text(errors="replace")

    def get(self, path: str, host: str | None = None) -> Response:
        """GET over real HTTP without following redirects or using any proxy."""
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=REQUEST_TIMEOUT)
        try:
            conn.request("GET", path, headers={"Host": host or f"127.0.0.1:{self.port}"})
            reply = conn.getresponse()
            body = reply.read().decode("utf-8", errors="replace")
            headers = {k.lower(): v for k, v in reply.getheaders()}
            return Response(reply.status, headers, body)
        finally:
            conn.close()


@dataclass
class Response:
    status: int
    headers: dict[str, str]
    body: str


# --- Checks ---


@dataclass
class Report:
    passed: int = 0
    failures: list[str] = field(default_factory=list)

    def run(self, name: str, check: Callable[[], str | None]) -> None:
        try:
            detail = check()
        except Exception as exc:
            self.failures.append(name)
            print(f"FAIL  {name}: {exc or type(exc).__name__}")
        else:
            self.passed += 1
            print(f"ok    {name}" + (f" ({detail})" if detail else ""))


def expect(response: Response, status: int) -> Response:
    assert response.status == status, f"expected HTTP {status}, got {response.status}"
    return response


def selected_day(body: str) -> str | None:
    match = re.search(r'class="day-tab is-selected"\s+data-date="([\d-]+)"', body)
    return match[1] if match else None


def health(server: Server, status: int, state: str) -> str:
    reply = expect(server.get("/healthz"), status)
    document = json.loads(reply.body)
    assert set(document) == {"status", "last_success", "last_failure"}, sorted(document)
    assert document["status"] == state, document
    return f"{status} {state}"


def run_checks(server: Server, seeder: Seeder, report: Report) -> None:
    port = server.port
    # The checks that follow expect fresh pages, so the seeding must still be current.
    seeder.reseed_if_hour_changed()

    def accepted_hosts() -> str:
        hosts = (f"127.0.0.1:{port}", f"localhost:{port}", FAKE_NAME)
        for host in hosts:
            expect(server.get("/healthz", host), 200)
        return ", ".join(hosts)

    def rejected_hosts() -> str:
        hosts = ("evil.example", f"127.0.0.2:{port}")
        for host in hosts:
            reply = expect(server.get("/", host), 400)
            assert host.split(":")[0] not in reply.body, "the rejected host was echoed"
        return "400 for " + ", ".join(hosts)

    def default_redirect() -> str:
        reply = expect(server.get("/"), 302)
        assert reply.headers["location"] == f"/forecast/{DEFAULT_SITE}", reply.headers["location"]
        return reply.headers["location"]

    def forecast_page() -> str:
        body = expect(server.get(f"/forecast/{DEFAULT_SITE}"), 200).body
        assert "Brentwood" in body, "the site is not named"
        row = precipitation_row(body)
        assert "%" in row, "no chance of precipitation is shown"
        assert "Live update failed" not in body, "fresh data is labelled stale"
        return "Brentwood"

    def place_search() -> str:
        body = expect(server.get(f"/search?q={PLACE_QUERY}"), 200).body
        assert "2 places matching" in body and "Londonderry" in body, "results not rendered"
        return "2 results"

    def postcode_search() -> str:
        reply = expect(server.get("/search?q=CM14+4BX"), 302)
        target = reply.headers["location"]
        assert target.startswith(f"/forecast/{DEFAULT_SITE}"), target
        expect(server.get(target), 200)
        return "redirects to " + target.split("?")[0]

    def day_navigation() -> str:
        today = selected_day(server.get(f"/forecast/{DEFAULT_SITE}").body)
        other = (datetime.fromisoformat(today) + timedelta(days=1)).date().isoformat()
        body = expect(server.get(f"/forecast/{DEFAULT_SITE}?date={other}"), 200).body
        assert selected_day(body) == other, f"selected {selected_day(body)}, not {other}"
        return f"{today} -> {other}"

    def warnings_section() -> str:
        body = expect(server.get(f"/forecast/{DEFAULT_SITE}"), 200).body
        assert 'class="weather-warnings"' in body, "no warnings section"
        assert "Heavy rain may cause disruption" in body
        return "1 warning"

    def static_icon() -> str:
        reply = expect(server.get("/static/icon-192.png"), 200)
        assert reply.headers["content-type"].startswith("image/"), reply.headers["content-type"]
        return reply.headers["content-type"]

    report.run("accepted hosts", accepted_hosts)
    report.run("rejected hosts", rejected_hosts)
    report.run("health before any provider failure", lambda: health(server, 200, "ok"))
    report.run("default redirect", default_redirect)
    report.run("forecast page", forecast_page)
    report.run("place search", place_search)
    report.run("postcode search", postcode_search)
    report.run("day navigation", day_navigation)
    report.run("warnings section", warnings_section)
    report.run("static icon", static_icon)

    def missing_precipitation() -> str:
        # The probabilities are not cached for this site, so the server asks the dead
        # proxy and gives up, and the precipitation row is left blank.
        body = expect(server.get(f"/forecast/{NO_PRECIP_SITE}"), 200).body
        row = precipitation_row(body)
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        assert cells and all('class="na"' in cell for cell in cells), "the row is not blank"
        assert "Live update failed" not in body
        return f"{len(cells)} blank cells"

    def stale_banner() -> str:
        seeder.backdate_stale_site()
        body = expect(server.get(f"/forecast/{STALE_SITE}"), 200).body
        assert "Live update failed" in body, "no stale banner"
        assert f"{STALE_AGE_HOURS} hours ago" in body, "the banner does not give the age"
        return f"{STALE_AGE_HOURS} hours ago"

    # These make deliberate cache misses, which fail and mark the provider degraded.
    seeder.reseed_if_hour_changed()
    report.run("stale banner", stale_banner)
    report.run("health after the stale fallback", lambda: health(server, 503, "degraded"))
    report.run("missing-precipitation fallback", missing_precipitation)


def precipitation_row(body: str) -> str:
    match = re.search(r'<tr class="row-precip">(.*?)</tr>', body, re.S)
    assert match, "no precipitation row"
    return match[1]


def check_logs(output: str, report: Report) -> None:
    def log_is_clean() -> str:
        assert "Weather Bureau Light: http://127.0.0.1:" in output, "no startup line was captured"
        # The categories show that the misses failed at the dead proxy, not elsewhere.
        assert "serving stale cache after a network failure" in output, "no stale fallback"
        assert "probabilities unavailable" in output and "category=network" in output
        forbidden = (
            API_KEY,
            NSWWS_KEY,
            PLACE_QUERY,
            "CM14",
            "CM144BX",
            "?q=",
            "evil.example",
            "127.0.0.2",
        )
        found = [term for term in forbidden if term.lower() in output.lower()]
        assert not found, f"the log contains {found}"
        return f"{len(output.splitlines())} lines"

    report.run("logs hold no keys, searches or postcodes", log_is_clean)


def main(argv: list[str]) -> int:
    started = time.monotonic()
    report = Report()
    output = ""
    with tempfile.TemporaryDirectory(prefix="wbl-smoke-") as tmp:
        root = Path(tmp)
        cache_dir = root / "cache"
        cache_dir.mkdir()
        port = free_port()
        env = server_env(cache_dir, port)
        try:
            assert_dotenv_not_loaded()
            assert_requests_go_nowhere(env, cache_dir)
            print(f"ok    network isolated (every client uses {DEAD_PROXY})")
            seeder = Seeder(env, cache_dir)
            seeder.seed()
            print(f"ok    cache seeded ({len(list(cache_dir.glob('*.json')))} entries)")
            with Server(env, port, root / "server.log") as server:
                print(f"ok    server started on 127.0.0.1:{port} ({console_script().name})")
                run_checks(server, seeder, report)
            output = server.output()
            check_logs(output, report)
        except SmokeError as exc:
            report.failures.append("setup")
            print(f"FAIL  setup: {exc}")
            log = root / "server.log"
            if log.exists():
                output = log.read_text(errors="replace")
        if output and (report.failures or "--show-log" in argv):
            print("--- server output ---")
            print("\n".join(output.splitlines()[-60:]))

    elapsed = time.monotonic() - started
    summary = f"{report.passed} checks passed, {len(report.failures)} failed in {elapsed:.1f} s"
    print(summary)
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
