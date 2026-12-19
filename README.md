**WARNING** This is completely AI generated, with all that that implies.

# weather-bureau-light

The new Met Office website is very pretty but light text on a dark background
is difficult to read for some of us with astigmatism and there's less
information on a single page. This repo creates a local website that uses the Met
Office API to display dense forecast data on a light background.

There is a bonus "likely range" row which is the 10th–90th percentile spread
for the temperature.

Please note that the [Met Office terms of service][terms] prohibit this being run as a
public instance.

![The forecast page for Brentwood: a Met Office yellow warning for fog, marked by a yellow stripe and badge with its headline and times and the full text folded away, above a scrollable strip of day tabs, each with a weather symbol, max and min temperature and sunrise and sunset times, above an hourly table whose rows are weather symbol, chance of precipitation, temperature, feels like, likely range, wind speed and direction, wind gust, visibility, humidity, UV index and pressure.](docs/screenshot.jpg)

## Setup

Open a [Met Office data account](https://datahub.metoffice.gov.uk/) and subscribe to
the Site-Specific Blended Probabilistic Forecast API. This is free for up
to 55 calls per day, which should be fine for personal use.

[Install uv](https://docs.astral.sh/uv/getting-started/installation/).

Create a `.env` file from the example
```sh
cp .env.example .env
```
and edit it to include your API key.

To show Met Office Weather Warnings for the selected site, also set
`METOFFICE_NSWWS_API_KEY` with a key for the NSWWS Public API. The warnings feed is
optional; without it the forecast page is unchanged.

API keys are sent only to `https://data.hub.api.metoffice.gov.uk`, the origin for both
the forecast and warnings products, and redirects are followed only within that origin.
To use another HTTPS origin, such as a private proxy, set `WBL_BASE_URL` (forecast) or
`WBL_NSWWS_BASE_URL` (warnings) and list its origin in `WBL_TRUSTED_ORIGINS`, a
comma-separated list such as `https://proxy.example,https://other.example:8443`. Each
entry is a scheme and host with an optional port and no path; only `https` is accepted.
Without the listing, the service refuses to start. Links in the warnings feed are
checked against the same list, and a warning link that points elsewhere is ignored.

Install the necessary Python packages with
```sh
uv sync
```

Then to run
```sh
uv run weather-bureau-light
```
and open <http://127.0.0.1:5000/>.

This runs a single [waitress](https://docs.pylonsproject.org/projects/waitress/) process
with a bounded thread pool, which keeps the provider health state in one place. Tune it
with `WBL_THREADS` (default 8), `WBL_CONNECTION_LIMIT` (64) and `WBL_CHANNEL_TIMEOUT`
(30 seconds before an idle connection is dropped). Request headers and bodies are capped
at small sizes, since the page only answers `GET` requests.

### Network access

By default the service listens on `127.0.0.1`, so only this machine can connect, and it
answers only to the `Host` names `localhost`, `127.0.0.1` and `[::1]`, plus `WBL_HOST`
when that is a specific address. Anything else, such as a request made through a name
that points at the machine from elsewhere, gets a plain `400`. List the names you use in
`WBL_TRUSTED_HOSTS`, comma-separated, as names or addresses without ports:

```
WBL_TRUSTED_HOSTS=localhost,127.0.0.1,mymac.local,192.168.1.20
```

The list replaces the defaults, so include `localhost` and `127.0.0.1` if you still
use them (`curl` checks in particular). Matching is exact and case-insensitive,
and a request with no `Host` header is refused. A name with a leading dot, such as
`.example.lan`, matches that name and all its subdomains. IPv6 addresses are written
as you would in a URL, with or without brackets, and match however the browser spells them.

- **Keeping existing bookmarks working.** Before upgrading an instance that listens on
  `0.0.0.0`, list every name or address your bookmarks use (for example `mymac.local`
  and `192.168.1.20`) in `WBL_TRUSTED_HOSTS`. Until you do, the service still starts,
  logs a warning, and answers those names with `400`.
- **A loopback listener behind a private proxy.** Keep `WBL_HOST=127.0.0.1`, have the
  proxy forward to it, and list the `Host` the proxy sends. `X-Forwarded-*` and
  `Forwarded` headers are ignored, so the client address and scheme the app sees are the
  proxy's.
- **Host checks are not access control.** They decide which names the app answers to,
  not which devices may connect. Restrict that with the listener address, a firewall or
  the proxy.

`WBL_DEBUG=1` runs Flask's development server with its debugger and reloader. It is for
development only and the service refuses to start with it unless `WBL_HOST` is
`127.0.0.1`, `::1` or `localhost`, because the debugger lets anyone who can reach it run
code.

### Limits

The service protects the provider quotas and its own threads by bounding input and the
work done on a cache miss. Everything is configurable in `.env`:

| Setting | Default | Limits |
| --- | --- | --- |
| `WBL_MAX_SEARCH_LENGTH` | 100 | Characters in a search, after trimming. |
| `WBL_MAX_NAME_LENGTH` | 80 | Characters in the `name` display name on a forecast URL. |
| `WBL_SEARCH_RATE` | 30 | Geocoder requests per minute. |
| `WBL_FORECAST_MISS_RATE` | 60 | DataHub requests per minute, made when the cache has no usable entry. Each retry counts. |
| `WBL_MAX_IN_FLIGHT` | 4 | Provider requests at once, shared by DataHub, the geocoder and warnings. |
| `WBL_IN_FLIGHT_WAIT` | 5 | Seconds a request waits for one of those places before it is throttled. |

When a limit is hit:

- **Too long.** An over-long search gets a `400` page without any provider request. So
  does an over-long `name`. A forecast URL whose site id is not up to 32 letters, digits,
  `-` or `_` is "Unknown location" (`404`) without loading the site list.
- **Rate or in-flight limit.** The page is a `429` with a `Retry-After` header (whole
  seconds) and the message "Too many requests right now". Limits recover as the buckets
  refill, at the rate shown above.
- **Stale data.** If a forecast request is throttled but an older copy is cached, the
  page shows that copy with the usual "Live update failed" banner instead of a `429`.
- **Warnings.** A throttled warnings request leaves the warnings off the page.
- **Site names.** A throttled place-name lookup leaves the site unnamed on the forecast
  page, rather than refusing the page.

Pages, static files and `/healthz` that need no provider request are never throttled.
Throttling is local, so it is not recorded as a provider failure and does not make
`/healthz` report `degraded`.

Simultaneous requests for the same missing cache entry share one provider request. The
others wait for it, then read the result from the cache. If it failed, they fail too,
without each trying again.

The limits are global, not per client. Behind a proxy every client looks like the
proxy's address, so a per-client limit would not distinguish them, and this is a
personal or household service. Raise the limits if several people use one instance.

### Run as a macOS service

For a per-user background service, macOS uses `launchd`. Create a LaunchAgent at
`~/Library/LaunchAgents/local.weather-bureau-light.plist`. Use absolute paths in the
plist; replace `/Users/you/src/weather-bureau-light` below with the location of this
checkout:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>local.weather-bureau-light</string>
  <key>ProgramArguments</key>
  <array>
    <string>/Users/you/src/weather-bureau-light/.venv/bin/weather-bureau-light</string>
  </array>
  <key>WorkingDirectory</key>
  <string>/Users/you/src/weather-bureau-light</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PYTHONUNBUFFERED</key>
    <string>1</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>ThrottleInterval</key>
  <integer>10</integer>
  <key>StandardOutPath</key>
  <string>/Users/you/Library/Logs/weather-bureau-light.log</string>
  <key>StandardErrorPath</key>
  <string>/Users/you/Library/Logs/weather-bureau-light.log</string>
</dict>
</plist>
```

Create the directories, then load and start it:

```sh
mkdir -p "$HOME/Library/LaunchAgents" "$HOME/Library/Logs"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/local.weather-bureau-light.plist"
launchctl kickstart -k "gui/$(id -u)/local.weather-bureau-light"
```

Useful service commands:

```sh
# Restart after changing code or .env
launchctl kickstart -k "gui/$(id -u)/local.weather-bureau-light"

# Check status and recent output
launchctl print "gui/$(id -u)/local.weather-bureau-light"
tail -f "$HOME/Library/Logs/weather-bureau-light.log"

# Stop and unload the service
launchctl bootout "gui/$(id -u)/local.weather-bureau-light"
```

The plist keeps running the same console script. After pulling a change that adds
dependencies, run `uv sync` in the checkout so they are installed into its `.venv`
before restarting, or the service will fail to start.

After editing the plist itself, unload and bootstrap it again. The service reads
the repository's `.env`, including `WBL_HOST` and `WBL_PORT`; check the configured
port with `/healthz` after starting:

```sh
curl -sf http://127.0.0.1:5000/healthz
```

Set a default location with
`WBL_DEFAULT_SITE` in `.env`, which takes either a
place name or postcode
```
WBL_DEFAULT_SITE=Chelmsford
```
You can also use a spot-site id, which is the Met Office's own identifier for one of the fixed points
it forecasts for.

### When something goes wrong

The page shows cached data rather than erroring if data could not be fetched for
whatever reason, with a banner saying that the live update failed.

Errors shown in the browser are deliberately plain. Details such as the failure
category and HTTP status are written to the log, which leaves out searches, postcodes,
configured locations, headers, full URLs and keys. See [Monitoring](#monitoring) to check
on an unattended instance.

### Monitoring

`/healthz` returns a small JSON body and an HTTP status you can poll, e.g.
```sh
curl -sf http://127.0.0.1:5000/healthz || echo "forecast data is going stale"
```
```json
{"status": "ok", "last_success": "2026-08-15T17:49:00+01:00", "last_failure": null}
```

It reports the outcome of recent provider requests and does not itself contact the
provider, load the site catalogue or write to disk, so polling it costs no API calls.
Because of that:

- `200` (`"status": "ok"`) means no provider request has failed since the last success.
  Straight after a start, or after a long idle period, it does not prove the provider
  is reachable: nothing has been tried yet.
- `503` (`"status": "degraded"`) means the most recent provider request failed. The page
  may still be showing stale cached data, which it labels as such.
- It returns to `200` after the next successful provider request, which happens when a
  page needs fresh data. `last_success` and `last_failure` give the times, or `null`.

## Development notes

The live forecast API currently uses these collections:

- `uk-spot-percentiles` for temperature, wind, humidity, visibility, UV, pressure and weather symbols.
- `uk-spot-probabilities` for the chance of precipitation.

Both collections are queried through an instance, for example:
`/collections/{id}/instances/blended/locations/{siteId}`.

The API key is sent in an `apikey` request header. The response is a
`CoverageCollection` containing a separate time axis for each parameter, so the
application merges values by timestamp.

The service declares its CoverageJSON axes in an order that does not match the order
used in its values. `covjson.choose_order` detects the actual layout from the data:
percentiles increase, while exceedance probabilities decrease.

The location catalogue contains IDs and coordinates but no names. Place searches use
[postcodes.io](https://postcodes.io), and the site name shown on the page comes from
reverse geocoding.

Parameter names are matched by pattern in `parameters.py` because the public glossary is
JavaScript-rendered and the API does not expose its definitions without authentication.
This lets an API rename affect one row rather than breaking the whole page.

Some fields are hourly (`Pt01h`) for the first part of the forecast and three-hourly
(`Pt03h`) later on. The finer resolution is used when both are available. The page
shows the first seven days because weather symbols stop being published after roughly
eight days even though some other fields continue for longer.

## Development commands

Run the test suite:

```sh
uv run pytest
```

Inspect the current API shape and save the responses under `scratch/discovery/`:

```sh
uv run python scripts/discover.py
```

Forecast and instance caches expire when the forecast rolls to a new hour. A five-minute
floor prevents a request made just before the hour from expiring immediately afterwards.
The site catalogue is cached for one week. Cache files record their own write time so a
copy or restored backup does not reset their age.

## Attribution

Forecast and warning data are © Crown copyright, Met Office. The page includes the
“Data supplied by the Met Office” acknowledgement required by the DataHub terms. The
weather symbols were created for this project and do not use the Met Office's artwork.

[terms]: https://www.metoffice.gov.uk/binaries/content/assets/metofficegovuk/pdf/data/met-office-weatherdatahub-terms-and-conditions.pdf
