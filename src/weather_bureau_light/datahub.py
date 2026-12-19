"""HTTP client for the Met Office Blended Probabilistic Forecast API.

Authentication is an `apikey` request header (not Bearer, not a query parameter).

The free tier has a daily limit, so responses are stored in a disk cache.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

from .config import BASE_URL_V1, BASE_URL_V2, DEFAULT_INSTANCE, UK_TZ, Config
from .limits import ProviderGate, Throttled
from .logs import describe
from .origins import OriginError, get_trusted

log = logging.getLogger(__name__)


class DataHubError(RuntimeError):
    """Raised when an API request fails.

    The message is for developers and may name URLs or quote the provider, so it is
    never logged or shown to users. The category and status are safe to do both: the
    category is one of auth, not_found, rate_limited, server_error, network,
    untrusted_origin, bad_response or error.
    """

    def __init__(self, message: str, category: str = "error", status: int | None = None) -> None:
        super().__init__(message)
        self.category = category
        self.status = status


class AuthError(DataHubError):
    """Raised when the key is rejected or lacks the required subscription."""

    def __init__(self, message: str, status: int | None = None, category: str = "auth") -> None:
        super().__init__(message, category=category, status=status)


def _version_label(base_url: str) -> str:
    """Name a base URL by service version, which is safe to log where the URL is not."""
    if base_url == BASE_URL_V2:
        return "v2"
    if base_url == BASE_URL_V1:
        return "v1"
    return "custom"


def _local(stamp: float) -> datetime:
    """Convert an epoch timestamp to an aware UK-local datetime."""
    return datetime.fromtimestamp(stamp, timezone.utc).astimezone(UK_TZ)


@dataclass(frozen=True)
class CacheEntry:
    """A cached payload and its write time."""

    payload: Any
    stored_at: float


@dataclass(frozen=True)
class Fetched:
    """A payload with its retrieval time and fallback status.

    The retrieval time is kept with the payload so the page can distinguish live data
    from a stale fallback and report when the data was obtained.
    """

    payload: Any
    retrieved_at: datetime
    stale: bool = False


class DiskCache:
    def __init__(self, directory: Path) -> None:
        self.directory = directory

    @staticmethod
    def _digest(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()

    def _path(self, key: str) -> Path:
        return self.directory / f"{self._digest(key)[:32]}.json"

    def get(
        self, key: str, ttl: int, hour_aligned: bool = False, floor: int = 300
    ) -> Any | None:
        """Return the cached payload, or None if it is unavailable."""
        entry = self.get_entry(key, ttl, hour_aligned=hour_aligned, floor=floor)
        return None if entry is None else entry.payload

    def get_entry(
        self, key: str, ttl: int, hour_aligned: bool = False, floor: int = 300
    ) -> CacheEntry | None:
        path = self._path(key)
        if not path.is_file():
            return None
        try:
            envelope = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            return None
        if not isinstance(envelope, dict) or "stored_at" not in envelope:
            return None  # Older cache format; treat it as a miss.

        stored_at = envelope["stored_at"]
        # Keys contain URLs and search terms, so the logs identify an entry by digest.
        entry_id = self._digest(key)[:8]
        now = time.time()
        age = now - stored_at

        if hour_aligned:
            # The forecast advances on the hour. Expire the cache at that boundary so
            # the table does not retain hours that have already passed.
            crossed_hour = int(now // 3600) != int(stored_at // 3600)
            # Keep a small minimum age so a fetch just before the boundary is not
            # immediately replaced.
            if crossed_hour and age >= floor:
                log.debug("cache %s crossed the hour boundary (%.0fs old)", entry_id, age)
                return None
        elif age > ttl:
            log.debug("cache %s stale (%.0fs > %ds)", entry_id, age, ttl)
            return None

        log.info("cache hit %s (%.0fs old)", entry_id, age)
        return CacheEntry(payload=envelope["payload"], stored_at=stored_at)

    def set(self, key: str, value: Any) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self._path(key)
        # Store the write time in the file so copying or restoring it does not change it.
        envelope = {"stored_at": time.time(), "payload": value}
        # Each writer uses its own temporary file in the destination directory, so
        # concurrent writers never share a file and the final replace is atomic. The
        # ".tmp" suffix keeps it from ever matching a cache entry (".json").
        fd, tmp_name = tempfile.mkstemp(
            dir=self.directory, prefix=f".{path.stem}.", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w") as handle:
                handle.write(json.dumps(envelope))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise


class DataHubClient:
    def __init__(
        self,
        config: Config,
        client: httpx.Client | None = None,
        gate: ProviderGate | None = None,
    ) -> None:
        self.config = config
        self.base_url = config.base_url
        self.cache = DiskCache(config.cache_dir)
        self.gate = gate or ProviderGate()
        # The key is added per request, once the destination has been checked.
        self._client = client or httpx.Client(
            headers={"accept": "application/json"},
            timeout=30.0,
            follow_redirects=False,
        )
        self._base_url_checked = False
        self._instances: dict[str, str] = {}
        # These values let /healthz report API status without making another request.
        self.last_success_at: datetime | None = None
        self.last_failure_at: datetime | None = None
        # The category of the last failure, never its message.
        self.last_failure: str | None = None

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> DataHubClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _request(self, path: str, params: dict[str, str] | None) -> Any:
        url = f"{self.base_url}{path}"
        # What the last retryable failure was, for the error raised when attempts end.
        last_category, last_status = "error", None
        attempts = 0

        for attempt in range(3):
            if attempt:
                # Back off between attempts, holding no in-flight slot.
                time.sleep(2 ** (attempt - 1))
            try:
                # Each attempt takes a slot and a token, so the limits count the requests
                # the provider sees, and a slot is held only while one is in progress.
                with self.gate.upstream(self.gate.forecast):
                    attempts += 1
                    response = get_trusted(
                        self._client,
                        url,
                        self.config.trusted_origins,
                        headers={"apikey": self.config.api_key},
                        params=params,
                    )
            except Throttled:
                if attempt == 0:
                    raise
                # The provider did fail, so report that rather than the local limit.
                log.warning("not retrying: throttled locally after %d attempt(s)", attempts)
                break
            except OriginError as exc:
                raise DataHubError(
                    f"Refusing to send the API key: {exc}", category="untrusted_origin"
                ) from exc
            except httpx.HTTPError as exc:
                last_category, last_status = "network", None
                log.warning("request failed (attempt %d): %s", attempt + 1, describe(exc))
                continue

            status = response.status_code
            if status == 200:
                try:
                    return response.json()
                except ValueError as exc:
                    raise DataHubError(
                        "Response was not valid JSON", category="bad_response", status=status
                    ) from exc
            if status in (401, 403):
                raise AuthError(
                    f"HTTP {status} from {url}. Check METOFFICE_API_KEY is "
                    "correct and subscribed to the Blended Probabilistic Forecast product.",
                    status=status,
                )
            if status == 404:
                raise DataHubError(f"Not found: {url}", category="not_found", status=status)
            if status == 429:
                raise DataHubError(
                    "Rate limit reached (HTTP 429). The free tier has a daily call cap; "
                    "cached data will still render.",
                    category="rate_limited",
                    status=status,
                )
            if 500 <= status < 600:
                last_category, last_status = "server_error", status
                continue
            raise DataHubError(
                f"HTTP {status} from {url}: {response.text[:200]}",
                category="bad_response",
                status=status,
            )

        raise DataHubError(
            f"Request to {url} failed after {attempts} attempt(s) ({last_category})",
            category=last_category,
            status=last_status,
        )

    def get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        ttl: int | None = None,
        hour_aligned: bool = False,
    ) -> Any:
        """Return only the payload; use fetch() when its age is needed."""
        return self.fetch(path, params, ttl=ttl, hour_aligned=hour_aligned).payload

    def fetch(
        self,
        path: str,
        params: dict[str, str] | None = None,
        ttl: int | None = None,
        hour_aligned: bool = False,
    ) -> Fetched:
        ttl = self.config.cache_ttl if ttl is None else ttl
        cache_key = f"{self.base_url}{path}?{sorted((params or {}).items())}"

        cached = self.cache.get_entry(cache_key, ttl, hour_aligned=hour_aligned)
        if cached is not None:
            return Fetched(cached.payload, retrieved_at=_local(cached.stored_at))

        def lookup() -> Fetched | None:
            entry = self.cache.get_entry(cache_key, ttl, hour_aligned=hour_aligned)
            return None if entry is None else Fetched(entry.payload, _local(entry.stored_at))

        def produce() -> Fetched:
            # _request takes an in-flight slot and a token for each attempt.
            try:
                payload = self._request(path, params)
            except DataHubError as exc:
                self.last_failure_at = _local(time.time())
                self.last_failure = exc.category
                raise
            now = time.time()
            self.last_success_at = _local(now)
            self.cache.set(cache_key, payload)
            return Fetched(payload, retrieved_at=_local(now))

        try:
            return self.gate.coalesce(cache_key, lookup, produce)
        except (DataHubError, Throttled) as exc:
            # A stale forecast is still useful during an outage or when local limits
            # apply, provided the page identifies it as stale. Throttling is not a
            # provider failure, so it is not recorded as one above.
            stale = self.cache.get_entry(cache_key, ttl=10**9)
            if stale is not None:
                log.warning("serving stale cache after a %s failure", exc.category)
                return Fetched(stale.payload, retrieved_at=_local(stale.stored_at), stale=True)
            raise

    def ensure_base_url(self) -> str:
        """Choose a service version accepted by this key.

        Two versions are live, and a key may be valid for only one of them.
        """
        if self._base_url_checked:
            return self.base_url
        candidates = list(dict.fromkeys([self.config.base_url, BASE_URL_V2, BASE_URL_V1]))
        errors = []
        last: DataHubError | None = None
        for base in candidates:
            self.base_url = base
            try:
                self.get("/collections", ttl=self.config.site_catalogue_ttl)
                self._base_url_checked = True
                log.info("using base URL version %s", _version_label(base))
                return base
            except DataHubError as exc:
                # Only provider errors move on to the next version. Throttled is not
                # one, so it propagates and the check is retried on the next request.
                last = exc
                errors.append(f"{base}: {exc}")
        # Report why the last version failed, which may be an outage rather than the key.
        raise AuthError(
            "No API version accepted this key.\n" + "\n".join(errors),
            status=last.status if last else None,
            category=last.category if last else "auth",
        )

    def collections(self) -> dict[str, Any]:
        return self.get("/collections", ttl=self.config.site_catalogue_ttl)

    def collection(self, collection_id: str) -> dict[str, Any] | None:
        for entry in self.collections().get("collections", []):
            if isinstance(entry, dict) and entry.get("id") == collection_id:
                return entry
        return None

    def instance(self, collection_id: str) -> str:
        """Return the data instance, resolving its id from the collection."""
        if collection_id in self._instances:
            return self._instances[collection_id]
        # The instance changes with the forecast, so use the same hour-aligned cache.
        doc = self.get(f"/collections/{collection_id}/instances", hour_aligned=True)
        ids = [i["id"] for i in doc.get("instances", []) if isinstance(i, dict) and "id" in i]
        instance = ids[-1] if ids else DEFAULT_INSTANCE
        self._instances[collection_id] = instance
        return instance

    def locations(self, collection_id: str) -> dict[str, Any]:
        instance = self.instance(collection_id)
        return self.get(
            f"/collections/{collection_id}/instances/{instance}/locations",
            ttl=self.config.site_catalogue_ttl,
        )

    def forecast(
        self, collection_id: str, location_id: str, parameters: list[str] | None = None
    ) -> Fetched:
        """Return the forecast document together with its retrieval time."""
        instance = self.instance(collection_id)
        params: dict[str, str] = {}
        if parameters:
            params["parameter-name"] = ",".join(parameters)
        return self.fetch(
            f"/collections/{collection_id}/instances/{instance}/locations/{location_id}",
            params,
            hour_aligned=True,
        )
