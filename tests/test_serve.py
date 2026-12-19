"""Tests for the production server options, development mode and the Host allowlist."""

from __future__ import annotations

import json
import logging
import socket
import threading
import urllib.error
import urllib.request

import pytest
import waitress
from flask import Flask

from weather_bureau_light import main, serve_options
from weather_bureau_light.app import create_app
from weather_bureau_light.config import LOOPBACK_HOSTS, Config, ConfigError
from weather_bureau_light.hosts import host_is_trusted


class RecordingService:
    """Stands in for ForecastService and records every use, to show no work was done."""

    def __init__(self, client) -> None:
        self._client = client
        self.calls: list[str] = []

    @property
    def client(self):
        self.calls.append("client")
        return self._client

    def default_site(self):
        self.calls.append("default_site")
        return None

    def site(self, site_id):
        self.calls.append("site")
        return None

    def search(self, query, limit=10):
        self.calls.append("search")
        return []

    def warnings(self, site):
        self.calls.append("warnings")
        return []

    def close(self) -> None:
        pass


def app_for(config, fake_client, **changes):
    service = RecordingService(fake_client)
    from dataclasses import replace

    app = create_app(config=replace(config, **changes), service=service)
    app.config["TESTING"] = True
    return app, service


# --- serve_options ---


def test_serve_options_defaults():
    options = serve_options({})
    assert options == {
        "host": "127.0.0.1",
        "port": 5000,
        "threads": 8,
        "connection_limit": 64,
        "channel_timeout": 30,
        "max_request_header_size": 32 * 1024,
        "max_request_body_size": 64 * 1024,
        "cleanup_interval": 30,
        "trusted_proxy": None,
        "clear_untrusted_proxy_headers": True,
        "ident": "weather-bureau-light",
    }


def test_serve_options_read_the_environment():
    options = serve_options(
        {
            "WBL_HOST": "192.168.1.20",
            "WBL_PORT": "8080",
            "WBL_THREADS": "4",
            "WBL_CONNECTION_LIMIT": "10",
            "WBL_CHANNEL_TIMEOUT": "5",
        }
    )
    assert options["host"] == "192.168.1.20"
    assert options["port"] == 8080
    assert options["threads"] == 4
    assert options["connection_limit"] == 10
    assert options["channel_timeout"] == 5


def test_serve_options_never_trust_forwarded_headers():
    options = serve_options({"WBL_THREADS": "2"})
    assert options["trusted_proxy"] is None
    assert options["clear_untrusted_proxy_headers"] is True


@pytest.mark.parametrize(
    "name, value",
    [
        ("WBL_THREADS", "0"),
        ("WBL_THREADS", "1000"),
        ("WBL_THREADS", "many"),
        ("WBL_CONNECTION_LIMIT", "0"),
        ("WBL_CONNECTION_LIMIT", "-5"),
        ("WBL_CHANNEL_TIMEOUT", "0"),
        ("WBL_CHANNEL_TIMEOUT", "1.5"),
        ("WBL_PORT", "0"),
        ("WBL_PORT", "70000"),
        ("WBL_PORT", "http"),
    ],
)
def test_serve_options_reject_invalid_numbers(name, value):
    with pytest.raises(ConfigError, match=name):
        serve_options({name: value})


# --- main ---


@pytest.fixture
def launched(monkeypatch, tmp_path):
    """Run main() with a fake key and record how the server was started."""
    calls: dict[str, list] = {"serve": [], "run": []}
    monkeypatch.setenv("METOFFICE_API_KEY", "fake-key")
    monkeypatch.setenv("WBL_CACHE_DIR", str(tmp_path))
    for name in ("WBL_HOST", "WBL_PORT", "WBL_DEBUG", "WBL_TRUSTED_HOSTS", "WBL_THREADS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(waitress, "serve", lambda app, **kw: calls["serve"].append((app, kw)))
    monkeypatch.setattr(Flask, "run", lambda self, **kw: calls["run"].append(kw))
    monkeypatch.setattr("weather_bureau_light.configure_logging", lambda level: None)
    return calls


def test_main_serves_with_waitress_and_not_the_development_server(launched, monkeypatch):
    monkeypatch.setenv("WBL_THREADS", "3")
    main()
    assert launched["run"] == []
    [(app, options)] = launched["serve"]
    assert isinstance(app, Flask)
    assert options == serve_options({"WBL_THREADS": "3"})


def test_main_reads_the_log_level_from_dotenv(launched, monkeypatch, tmp_path):
    from weather_bureau_light import config as config_module

    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text("WBL_LOG_LEVEL=DEBUG\n")
    monkeypatch.setattr(config_module, "PROJECT_ROOT", root)
    # load_dotenv writes to os.environ, so let monkeypatch put it back afterwards.
    monkeypatch.setenv("WBL_LOG_LEVEL", "placeholder")
    monkeypatch.delenv("WBL_LOG_LEVEL")
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    levels = []
    monkeypatch.setattr("weather_bureau_light.configure_logging", levels.append)

    main()
    assert levels == ["DEBUG"]


def test_a_real_log_level_beats_dotenv(launched, monkeypatch, tmp_path):
    from weather_bureau_light import config as config_module

    (tmp_path / ".env").write_text("WBL_LOG_LEVEL=DEBUG\n")
    monkeypatch.setattr(config_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setenv("WBL_LOG_LEVEL", "WARNING")
    monkeypatch.delenv("PYTHON_DOTENV_DISABLED", raising=False)
    levels = []
    monkeypatch.setattr("weather_bureau_light.configure_logging", levels.append)

    main()
    assert levels == ["WARNING"]


def test_main_ignores_debug_in_service_mode(launched):
    main()
    [(_, options)] = launched["serve"]
    assert "debug" not in options and "use_reloader" not in options


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_debug_mode_uses_the_development_server_on_loopback(launched, monkeypatch, host):
    monkeypatch.setenv("WBL_DEBUG", "1")
    monkeypatch.setenv("WBL_HOST", host)
    main()
    assert launched["serve"] == []
    assert launched["run"] == [{"host": host, "port": 5000, "debug": True}]


@pytest.mark.parametrize("host", ["0.0.0.0", "::", "192.168.1.20", "mymac.local"])
def test_debug_mode_is_refused_off_loopback(launched, monkeypatch, host):
    monkeypatch.setenv("WBL_DEBUG", "1")
    monkeypatch.setenv("WBL_HOST", host)
    with pytest.raises(SystemExit, match="WBL_DEBUG=1"):
        main()
    assert launched["serve"] == [] and launched["run"] == []


def test_main_reports_invalid_settings_as_an_operator_error(launched, monkeypatch):
    monkeypatch.setenv("WBL_THREADS", "zero")
    with pytest.raises(SystemExit, match="ERROR: WBL_THREADS"):
        main()
    assert launched["serve"] == []


def test_main_warns_when_listening_widely_without_a_host_list(launched, monkeypatch, caplog):
    monkeypatch.setenv("WBL_HOST", "0.0.0.0")
    with caplog.at_level(logging.WARNING, logger="weather_bureau_light"):
        main()
    assert "WBL_TRUSTED_HOSTS" in caplog.text
    assert len(launched["serve"]) == 1


def test_main_does_not_warn_with_a_host_list_or_a_loopback_listener(launched, monkeypatch, caplog):
    monkeypatch.setenv("WBL_HOST", "0.0.0.0")
    monkeypatch.setenv("WBL_TRUSTED_HOSTS", "mymac.local")
    with caplog.at_level(logging.WARNING, logger="weather_bureau_light"):
        main()
        monkeypatch.setenv("WBL_HOST", "127.0.0.1")
        monkeypatch.delenv("WBL_TRUSTED_HOSTS")
        main()
    assert caplog.text == ""


# --- WBL_TRUSTED_HOSTS ---


def hosts_from(monkeypatch, listed: str | None, listen: str | None = None) -> tuple[str, ...]:
    monkeypatch.setenv("METOFFICE_API_KEY", "fake-key")
    for name, value in (("WBL_TRUSTED_HOSTS", listed), ("WBL_HOST", listen)):
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)
    return Config.from_env().trusted_hosts


def test_trusted_hosts_default_to_loopback(monkeypatch):
    assert hosts_from(monkeypatch, None) == ("localhost", "127.0.0.1", "[::1]")


def test_trusted_hosts_default_adds_a_specific_listen_address(monkeypatch):
    assert hosts_from(monkeypatch, None, "192.168.1.20") == (
        "localhost",
        "127.0.0.1",
        "[::1]",
        "192.168.1.20",
    )


@pytest.mark.parametrize("listen", ["0.0.0.0", "::", "127.0.0.1"])
def test_trusted_hosts_default_ignores_wildcard_and_loopback_listeners(monkeypatch, listen):
    assert hosts_from(monkeypatch, None, listen) == ("localhost", "127.0.0.1", "[::1]")


def test_trusted_hosts_list_replaces_the_defaults(monkeypatch):
    assert hosts_from(monkeypatch, " MyMac.local, 192.168.1.20 ,::1,[::1],.example.lan,") == (
        "mymac.local",
        "192.168.1.20",
        "[::1]",
        ".example.lan",
    )


@pytest.mark.parametrize(
    "entry", ["mymac.local:5000", "http://mymac.local", "*", "*.lan", "my mac", "mymac.local/x"]
)
def test_trusted_hosts_reject_malformed_entries(monkeypatch, entry):
    with pytest.raises(ConfigError, match="WBL_TRUSTED_HOSTS"):
        hosts_from(monkeypatch, f"localhost,{entry}")


# --- Host checks in the app ---


@pytest.fixture
def lan_app(config, fake_client):
    return app_for(
        config, fake_client, trusted_hosts=("localhost", "127.0.0.1", "[::1]", "mymac.local", ".example.lan")
    )


@pytest.mark.parametrize(
    "host",
    [
        "localhost",
        "localhost:5000",
        "127.0.0.1:5000",
        "[::1]:5000",
        "mymac.local",
        "mymac.local:8080",
        "nas.example.lan",
        "example.lan",
    ],
)
@pytest.mark.parametrize("path", ["/healthz", "/static/metoffice.css", "/"])
def test_listed_hosts_are_served(lan_app, host, path):
    app, _ = lan_app
    response = app.test_client().get(path, headers={"Host": host})
    assert response.status_code in (200, 302, 503), response.status_code


@pytest.mark.parametrize(
    "host",
    [
        "evil.example",
        "localhost.evil.example",
        "mymac.local.evil.example",
        "evilmymac.local",
        "example.lan.evil.example",
        "192.168.1.99",
        "192.168.1.99:5000",
        "[2001:db8::1]:5000",
        "localhost:",
        "local host",
    ],
)
@pytest.mark.parametrize("path", ["/", "/healthz", "/static/metoffice.css", "/search?q=x", "/forecast/1"])
def test_unlisted_hosts_are_rejected_before_any_work(lan_app, host, path):
    app, service = lan_app
    response = app.test_client().get(path, headers={"Host": host})
    assert response.status_code == 400
    assert service.calls == []
    # The page does not echo back the Host the client chose.
    assert "evil" not in response.get_data(as_text=True)


def test_default_config_rejects_lan_names(config, fake_client):
    app, service = app_for(config, fake_client)
    assert app.test_client().get("/healthz", headers={"Host": "mymac.local"}).status_code == 400
    assert app.test_client().get("/healthz", headers={"Host": "localhost"}).status_code == 200
    assert service.calls == ["client"]


def test_forwarded_host_cannot_make_an_untrusted_host_pass(lan_app):
    app, service = lan_app
    response = app.test_client().get(
        "/", headers={"Host": "evil.example", "X-Forwarded-Host": "localhost"}
    )
    assert response.status_code == 400
    assert service.calls == []


def test_forwarded_headers_do_not_change_the_redirect(config, fake_client):
    from weather_bureau_light.sites import Site

    app, service = app_for(config, fake_client)
    service.default_site = lambda: Site(
        id="00350584", name="Brentwood", latitude=51.6, longitude=0.3
    )
    response = app.test_client().get(
        "/",
        headers={
            "Host": "localhost",
            "X-Forwarded-Host": "evil.example",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-For": "203.0.113.9",
            "X-Forwarded-Prefix": "/evil",
            "Forwarded": "host=evil.example;proto=https",
        },
    )
    assert response.status_code == 302
    location = response.headers["Location"]
    assert location == "/forecast/00350584"
    assert "evil" not in location and "https" not in location


# --- Exact Host matching ---


@pytest.mark.parametrize(
    "header",
    ["localhost", "LOCALHOST:5000", "127.0.0.1:5000", "[::1]", "[::1]:5000", "[0:0:0:0:0:0:0:1]:80"],
)
def test_default_hosts_accept(header):
    assert host_is_trusted(header, LOOPBACK_HOSTS)


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "[::2]:5000",
        "[::ffff:127.0.0.1]",
        "[2001:db8::1]:5000",
        "localhost.",
        "localhost:abc",
        "localhost:5000:1",
        "localhost:",
        "localhost:123456",
        ":5000",
        "[::1",
        "::1",
        "[::1]x",
        "[::1]:",
        "[::1]:abc",
        "[::g]",
        "[]",
        "localhost.evil.example",
        "local host",
        "localhost\r\nX: y",
    ],
)
def test_default_hosts_reject(header):
    assert not host_is_trusted(header, LOOPBACK_HOSTS)


@pytest.mark.parametrize("header", ["[2001:db8::1]:5000", "[2001:0db8:0:0:0:0:0:1]", "[2001:DB8::1]"])
def test_listed_ipv6_address_matches_however_it_is_spelled(header):
    assert host_is_trusted(header, ["[2001:db8::1]"])
    assert not host_is_trusted("[2001:db8::2]", ["[2001:db8::1]"])


def test_leading_dot_matches_the_name_and_its_subdomains_only():
    trusted = [".example.lan"]
    assert host_is_trusted("example.lan", trusted)
    assert host_is_trusted("a.b.Example.lan:8080", trusted)
    for header in ("badexample.lan", "example.lan.evil.example", "lan", "example.lan."):
        assert not host_is_trusted(header, trusted)


def test_a_missing_host_is_rejected_before_routing(config, fake_client):
    app, service = app_for(config, fake_client)
    seen = []

    def start_response(status, headers):
        seen.append((status, dict(headers)))

    from wsgiref.util import setup_testing_defaults

    for host in (None, ""):
        environ = {"REQUEST_METHOD": "GET", "PATH_INFO": "/healthz", "SERVER_NAME": "localhost"}
        setup_testing_defaults(environ)
        environ.pop("HTTP_HOST", None)
        if host is not None:
            environ["HTTP_HOST"] = host
        body = b"".join(app.wsgi_app(environ, start_response))
        status, headers = seen[-1]
        assert status.startswith("400")
        assert headers["Content-Type"] == "text/plain; charset=utf-8"
        assert headers["Content-Length"] == str(len(body))
    assert service.calls == []


def test_listed_ipv6_host_reaches_the_app(config, fake_client):
    app, service = app_for(config, fake_client, trusted_hosts=("[2001:db8::1]",))
    client = app.test_client()
    assert client.get("/healthz", headers={"Host": "[2001:0db8::1]:5000"}).status_code == 200
    assert client.get("/healthz", headers={"Host": "[2001:db8::2]:5000"}).status_code == 400
    assert client.get("/healthz", headers={"Host": "localhost"}).status_code == 400


# --- A real waitress server ---


@pytest.fixture
def live_server(config, fake_client):
    """Serve the app with the production options on a free loopback port."""
    app, _ = app_for(config, fake_client)
    options = serve_options({"WBL_THREADS": "2", "WBL_CHANNEL_TIMEOUT": "5"})
    options.update(host="127.0.0.1", port=0)
    server = waitress.create_server(app, **options)
    closing = threading.Event()

    def run() -> None:
        try:
            server.run()
        except OSError:
            # Closing the listening socket can interrupt the loop's select call.
            if not closing.is_set():
                raise

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.effective_port}"
    finally:
        closing.set()
        server.close()
        thread.join(timeout=10)
        assert not thread.is_alive()


def fetch(url: str, host: str | None = None, path: str = "/healthz"):
    request = urllib.request.Request(url + path, headers={"Host": host} if host else {})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, response.headers, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.headers, exc.read()


def test_real_server_enforces_the_host_allowlist(live_server):
    status, headers, body = fetch(live_server, host="localhost")
    assert status == 200
    assert json.loads(body)["status"] == "ok"
    assert fetch(live_server, host="evil.example")[0] == 400
    assert fetch(live_server, host="evil.example", path="/static/metoffice.css")[0] == 400
    # The Host the client sent counts, whatever address it connected to.
    assert fetch(live_server)[0] == 200


def test_real_server_ignores_forwarded_headers_and_hides_its_version(live_server):
    request = urllib.request.Request(
        live_server + "/healthz",
        headers={"Host": "evil.example", "X-Forwarded-Host": "localhost"},
    )
    with pytest.raises(urllib.error.HTTPError) as rejected:
        urllib.request.urlopen(request, timeout=5)
    assert rejected.value.code == 400
    status, headers, _ = fetch(live_server, host="localhost")
    assert headers["Server"] == "weather-bureau-light"
    assert "waitress" not in str(headers).lower()


def test_real_server_logs_no_request_lines_or_query_strings(live_server, caplog):
    with caplog.at_level(logging.DEBUG):
        fetch(live_server, host="localhost", path="/healthz?q=MARKERTOWN")
        fetch(live_server, host="localhost", path="/search?q=MARKERTOWN")
    assert "MARKERTOWN" not in caplog.text
    assert "GET /" not in caplog.text


def test_real_server_rejects_a_request_without_a_host(live_server):
    port = int(live_server.rsplit(":", 1)[1])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.sendall(b"GET /healthz HTTP/1.0\r\n\r\n")
        chunks = []
        while chunk := sock.recv(4096):
            chunks.append(chunk)
    response = b"".join(chunks)
    assert response.startswith(b"HTTP/1.0 400") or response.startswith(b"HTTP/1.1 400")
    assert b"does not answer to that address" in response
