"""Provider abstraction. An adapter fetches odds within a request budget and returns the
common model; it knows nothing about storage, lifecycle or alerts."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Protocol

from ..models import Event, OddsQuote


@dataclass
class QuotaStatus:
    limit: int | None
    used: int | None
    remaining: int | None
    source: str  # "api" (asked the provider) or "header"


@dataclass
class ProviderResult:
    provider: str
    #: Events whose odds were fetched completely in this scan. An open opportunity on
    #: one of these events that is not found again gets closed.
    covered_events: list[Event] = field(default_factory=list)
    quotes: list[OddsQuote] = field(default_factory=list)
    requests_used: int = 0
    quota_remaining: int | None = None
    warnings: list[str] = field(default_factory=list)
    #: Fixtures that were known but not fetched (budget, horizon).
    skipped_events: int = 0


class FixtureCache(Protocol):
    """Somewhere to keep the list of upcoming fixtures between scans (the DB)."""

    def load_fixtures(self, provider: str, max_age: timedelta, now: datetime) -> list[Event] | None: ...

    def save_fixtures(self, provider: str, events: list[Event], now: datetime) -> None: ...


class MemoryFixtureCache:
    def __init__(self) -> None:
        self._data: dict[str, tuple[datetime, list[Event]]] = {}

    def load_fixtures(self, provider: str, max_age: timedelta, now: datetime) -> list[Event] | None:
        item = self._data.get(provider)
        if item is None or now - item[0] > max_age:
            return None
        return list(item[1])

    def save_fixtures(self, provider: str, events: list[Event], now: datetime) -> None:
        self._data[provider] = (now, list(events))


class Provider(ABC):
    name: str

    @abstractmethod
    def scan(self, budget: int, now: datetime, cache: FixtureCache) -> ProviderResult:
        """Fetch odds using at most ``budget`` quota requests."""

    @abstractmethod
    def quota_status(self) -> QuotaStatus | None:
        """Ask the provider how much quota is left, without spending any. None if unknown."""

    def close(self) -> None:  # pragma: no cover - default no-op
        pass
