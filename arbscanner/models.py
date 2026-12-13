"""Common internal model. Every provider adapter converts its response into these types."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .timeutil import ensure_utc


class Market(StrEnum):
    H2H_3WAY = "h2h_3way"
    H2H_2WAY = "h2h_2way"
    TOTALS = "totals"


class Outcome(StrEnum):
    HOME = "home"
    DRAW = "draw"
    AWAY = "away"
    OVER = "over"
    UNDER = "under"


#: The outcomes that must all be covered for a market to be a complete book.
MARKET_OUTCOMES: dict[Market, tuple[Outcome, ...]] = {
    Market.H2H_3WAY: (Outcome.HOME, Outcome.DRAW, Outcome.AWAY),
    Market.H2H_2WAY: (Outcome.HOME, Outcome.AWAY),
    Market.TOTALS: (Outcome.OVER, Outcome.UNDER),
}


class Event(BaseModel):
    model_config = ConfigDict(frozen=True)

    provider: str
    provider_event_id: str
    sport: str
    league: str
    home: str
    away: str
    start_time_utc: datetime

    @field_validator("start_time_utc")
    @classmethod
    def _start_utc(cls, v: datetime) -> datetime:
        return ensure_utc(v)

    @property
    def key(self) -> tuple[str, str]:
        return (self.provider, self.provider_event_id)

    @property
    def name(self) -> str:
        return f"{self.home} vs {self.away}"


class OddsQuote(BaseModel):
    model_config = ConfigDict(frozen=True)

    event: Event
    market: Market
    line: float | None = None
    outcome: Outcome
    bookmaker: str
    decimal_odds: float = Field(gt=1.0)
    last_update_utc: datetime
    #: Provider's own "price changed at" timestamp, kept for research even when
    #: ``last_update_utc`` is derived differently (see the OddsPapi adapter).
    source_changed_at: datetime | None = None

    @field_validator("last_update_utc", "source_changed_at")
    @classmethod
    def _times_utc(cls, v: datetime | None) -> datetime | None:
        return ensure_utc(v) if v is not None else None

    @model_validator(mode="after")
    def _check_outcome(self) -> "OddsQuote":
        if self.outcome not in MARKET_OUTCOMES[self.market]:
            raise ValueError(f"outcome {self.outcome} is not valid for market {self.market}")
        if self.market is Market.TOTALS and self.line is None:
            raise ValueError("totals quotes need a line")
        if self.market is not Market.TOTALS and self.line is not None:
            raise ValueError("h2h quotes must not have a line")
        return self


class Leg(BaseModel):
    outcome: Outcome
    bookmaker: str
    decimal_odds: float
    #: Odds after the bookmaker's commission, used for all arbitrage maths.
    effective_odds: float
    last_update_utc: datetime
    stake: float
    rounded_stake: float


class Classification(StrEnum):
    VALID = "valid"
    SUSPICIOUS = "suspicious"


class Opportunity(BaseModel):
    event: Event
    market: Market
    line: float | None
    legs: list[Leg]
    implied_sum: float
    #: Percent, e.g. 5.388 means 5.388 %.
    profit_pct: float
    bankroll: float
    stake_rounding_unit: float
    rounded_total_stake: float
    rounded_worst_return: float
    rounded_profit_pct: float
    classification: Classification

    @property
    def suspicious(self) -> bool:
        return self.classification is Classification.SUSPICIOUS

    @property
    def key(self) -> tuple[str, str, str, float | None]:
        """Identity of an opportunity across scans: event + market + line."""
        return (*self.event.key, self.market.value, self.line)

    @property
    def bookmakers(self) -> list[str]:
        return [leg.bookmaker for leg in self.legs]
