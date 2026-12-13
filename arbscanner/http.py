"""HTTP client shared by provider adapters.

* timeouts and retries (5xx and network errors, exponential backoff)
* per-endpoint pacing (OddsPapi rejects calls that come too fast, and still bills them)
* request counting, so quota use is known even without a quota header
* a provider-specific hook decides whether a 429 is "slow down" or "quota exhausted"
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

log = logging.getLogger(__name__)


class ProviderError(Exception):
    """A request failed and should be skipped (not retried)."""


class QuotaExhausted(ProviderError):
    """The provider says the quota for the period is used up. Stop the scan."""


@dataclass
class RateLimit:
    """Server asked us to wait ``retry_ms`` before calling the endpoint again."""

    retry_ms: int


@dataclass
class HttpClient:
    base_url: str
    timeout: float = 20
    max_retries: int = 3
    user_agent: str = "arbscanner-research/0.1"
    #: Minimum seconds between two calls to the same path.
    min_interval: dict[str, float] = field(default_factory=dict)
    default_interval: float = 0.0
    #: Paths that do not use quota.
    free_paths: frozenset[str] = frozenset()
    transport: httpx.BaseTransport | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    #: Inspect a 429 response: return RateLimit to wait and retry, or raise QuotaExhausted.
    on_429: Callable[[httpx.Response], RateLimit] | None = None
    #: Status codes that mean the request was rejected before reaching the endpoint (not billed).
    unbilled_statuses: frozenset[int] = frozenset({401})

    requests_used: int = 0
    last_headers: httpx.Headers | None = None
    _last_call: dict[str, float] = field(default_factory=dict)
    _client: httpx.Client | None = None

    def __post_init__(self) -> None:
        self._client = httpx.Client(
            base_url=self.base_url,
            timeout=self.timeout,
            headers={"User-Agent": self.user_agent, "Accept": "application/json"},
            transport=self.transport,
        )

    def close(self) -> None:
        if self._client is not None:
            self._client.close()

    def __enter__(self) -> "HttpClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ------------------------------------------------------------------ internals

    def _pace(self, path: str) -> None:
        interval = self.min_interval.get(path, self.default_interval)
        last = self._last_call.get(path)
        if last is not None and interval > 0:
            wait = interval - (self.clock() - last)
            if wait > 0:
                self.sleep(wait)
        self._last_call[path] = self.clock()

    def _count(self, path: str, status: int | None) -> None:
        if path in self.free_paths:
            return
        if status is not None and status in self.unbilled_statuses:
            return
        self.requests_used += 1

    # --------------------------------------------------------------------- public

    def get_json(self, path: str, params: dict | None = None) -> object:
        """GET ``path`` and return parsed JSON. Raises ProviderError / QuotaExhausted."""
        assert self._client is not None
        attempt = 0
        rate_limit_retries = 0
        while True:
            self._pace(path)
            try:
                resp = self._client.get(path, params=params)
            except httpx.TransportError as exc:
                # The request may have reached the server: count it to stay on the safe side.
                self._count(path, None)
                attempt += 1
                if attempt > self.max_retries:
                    raise ProviderError(f"GET {path}: network error: {exc}") from exc
                backoff = 2 ** (attempt - 1)
                log.warning("network error, retrying", extra={"path": path, "attempt": attempt})
                self.sleep(backoff)
                continue

            self.last_headers = resp.headers
            if resp.status_code == 429 and self.on_429 is not None:
                rl = self.on_429(resp)  # raises QuotaExhausted when the quota is gone
                self._count(path, resp.status_code)  # a rate-limited call is still billed
                rate_limit_retries += 1
                if rate_limit_retries > 2:
                    raise ProviderError(f"GET {path}: still rate limited after retries")
                log.warning("rate limited", extra={"path": path, "retry_ms": rl.retry_ms})
                self.sleep(rl.retry_ms / 1000 + 0.05)
                continue

            self._count(path, resp.status_code)

            if resp.status_code >= 500:
                attempt += 1
                if attempt > self.max_retries:
                    raise ProviderError(f"GET {path}: HTTP {resp.status_code}")
                self.sleep(2 ** (attempt - 1))
                continue
            if resp.status_code >= 400:
                raise ProviderError(f"GET {path}: HTTP {resp.status_code}: {resp.text[:300]}")
            try:
                return resp.json()
            except ValueError as exc:
                raise ProviderError(f"GET {path}: invalid JSON") from exc
