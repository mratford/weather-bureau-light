"""Run scripts/smoke.py, which checks the production entry point over real HTTP."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import time
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "smoke.py"


@pytest.fixture(scope="module")
def smoke():
    spec = importlib.util.spec_from_file_location("smoke", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["smoke"] = module
    spec.loader.exec_module(module)
    yield module
    del sys.modules["smoke"]


def test_the_console_script_passes_every_smoke_check():
    started = time.monotonic()
    run = subprocess.run(
        [sys.executable, str(SCRIPT)], capture_output=True, text=True, timeout=120, check=False
    )
    elapsed = time.monotonic() - started

    assert run.returncode == 0, run.stdout + run.stderr
    assert "FAIL" not in run.stdout
    assert " failed in " in run.stdout and ", 0 failed" in run.stdout, run.stdout
    # Each check named in the issue is reported.
    for name in (
        "accepted hosts",
        "rejected hosts",
        "default redirect",
        "place search",
        "postcode search",
        "day navigation",
        "warnings section",
        "stale banner",
        "missing-precipitation fallback",
        "static icon",
        "health before any provider failure",
        "health after the stale fallback",
        "logs hold no keys",
    ):
        assert f"ok    {name}" in run.stdout, name
    # Each deliberate cache miss waits through the retry backoff, so keep the run short.
    assert elapsed < 30, f"the smoke test took {elapsed:.0f} s"


def test_the_server_environment_inherits_nothing(smoke, monkeypatch, tmp_path):
    monkeypatch.setenv("METOFFICE_API_KEY", "a-real-looking-key")
    monkeypatch.setenv("WBL_BASE_URL", "https://elsewhere.example")
    monkeypatch.setenv("WBL_DEFAULT_SITE", "Nowhere")
    monkeypatch.setenv("no_proxy", "api.postcodes.io")

    env = smoke.server_env(tmp_path, 4321)

    assert env["METOFFICE_API_KEY"] == "smoke-test-key"
    assert env["METOFFICE_NSWWS_API_KEY"] == "smoke-nswws-key"
    assert env["PYTHON_DOTENV_DISABLED"] == "1"
    assert set(env) - {"PATH", "PYTHONUNBUFFERED", "PYTHON_DOTENV_DISABLED"} == {
        "METOFFICE_API_KEY",
        "METOFFICE_NSWWS_API_KEY",
        "WBL_CACHE_DIR",
        "WBL_HOST",
        "WBL_PORT",
        "WBL_TRUSTED_HOSTS",
        "WBL_WARNINGS_TTL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
    }
    assert env["HTTPS_PROXY"] == env["HTTP_PROXY"] == env["ALL_PROXY"] == "http://127.0.0.1:9"
    assert env["NO_PROXY"] == ""
    assert env["WBL_HOST"] == "127.0.0.1" and env["WBL_PORT"] == "4321"
    assert env["WBL_CACHE_DIR"] == str(tmp_path)


def test_no_dotenv_is_read_by_the_server_or_the_probe(smoke, tmp_path):
    smoke.assert_dotenv_not_loaded()

    # A package that sets a variable on import stands in for a loaded .env.
    package = tmp_path / "weather_bureau_light"
    package.mkdir()
    (package / "__init__.py").write_text("")
    (package / "config.py").write_text("import os\nos.environ['METOFFICE_API_KEY'] = 'x'\n")
    with pytest.raises(smoke.SmokeError, match="METOFFICE_API_KEY"):
        smoke.assert_dotenv_not_loaded({"PYTHONPATH": str(tmp_path)})


def test_every_client_the_server_builds_uses_the_dead_proxy(smoke, tmp_path):
    env = smoke.server_env(tmp_path, 4321)
    smoke.assert_requests_go_nowhere(env, tmp_path)

    # Without proxy settings the same check refuses, so it is not vacuous.
    for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
        del env[name]
    with pytest.raises(smoke.SmokeError, match="dead proxy"):
        smoke.assert_requests_go_nowhere(env, tmp_path)


def test_seeding_is_repeated_only_when_the_hour_turns(smoke, tmp_path, capsys):
    # Ten seconds into an hour, so adding a minute stays inside it.
    now = [int(time.time() // 3600) * 3600 + 10]
    seeder = smoke.Seeder(smoke.server_env(tmp_path, 4321), tmp_path, clock=lambda: now[0])

    seeder.seed()
    assert seeder.seeds == 1
    assert seeder.stale_entries, "the stale site's forecast entry was not recorded"

    now[0] += 60
    assert seeder.reseed_if_hour_changed() is False
    assert seeder.seeds == 1

    now[0] = (seeder.seeded_hour + 1) * 3600 + 5
    assert seeder.reseed_if_hour_changed() is True
    assert seeder.seeds == 2
    assert "the hour changed" in capsys.readouterr().out
    assert seeder.reseed_if_hour_changed() is False
