"""Configuration: ``config.yaml`` for settings, environment / ``.env`` for secrets only."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, field_validator

DEFAULT_CONFIG_PATH = Path("config.yaml")

WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


class EngineSettings(BaseModel):
    """Rules for the arbitrage engine. All ``*_pct`` values are percents (1.5 = 1.5 %)."""

    min_profit_pct: float = 0.2
    suspicious_profit_pct: float = 6.0
    max_quote_age_minutes: float = 10
    require_distinct_bookmakers: bool = False
    bankroll: float = 1000
    stake_rounding_unit: float = 1
    #: Commission on net winnings per bookmaker slug, as a fraction (0.05 = 5 %).
    commissions: dict[str, float] = Field(default_factory=dict)
    #: If non-empty, only these bookmakers are used.
    bookmaker_allow: list[str] = Field(default_factory=list)
    bookmaker_deny: list[str] = Field(default_factory=list)
    #: Totals at whole lines (2.0) refund both legs on a push: risk-free but not a sure profit.
    #: Quarter lines (2.25, 2.75) settle half-win/half-refund and are always rejected.
    allow_whole_lines: bool = False

    @field_validator("commissions")
    @classmethod
    def _check_commissions(cls, v: dict[str, float]) -> dict[str, float]:
        for book, c in v.items():
            if not 0 <= c < 1:
                raise ValueError(f"commission for {book} must be in [0, 1), got {c}")
        return v


class ProviderQuota(BaseModel):
    monthly_budget: int
    #: Day of month the provider resets the quota (00:00 UTC).
    reset_day: int = 1


class QuotaSettings(BaseModel):
    #: Percent of the monthly budget never to spend.
    reserve_pct: float = 10
    providers: dict[str, ProviderQuota] = Field(default_factory=dict)


class ScheduleSlot(BaseModel):
    """One recurring scan slot. Must mirror the cron lines in .github/workflows/scan.yml."""

    days: list[str]
    time_utc: str  # "HH:MM"

    @field_validator("days")
    @classmethod
    def _check_days(cls, v: list[str]) -> list[str]:
        v = [d.lower()[:3] for d in v]
        for d in v:
            if d not in WEEKDAYS:
                raise ValueError(f"unknown weekday {d!r}")
        return v


class OddsPapiLeague(BaseModel):
    name: str
    sport: str = "soccer"
    sport_id: int = 10
    tournament_id: int


class OddsPapiSettings(BaseModel):
    enabled: bool = True
    base_url: str = "https://api.oddspapi.io/v4"
    strategy: Literal["per_fixture", "per_bookmaker"] = "per_fixture"
    #: Leagues in priority order: when the budget is short, the first ones win.
    leagues: list[OddsPapiLeague] = Field(default_factory=list)
    #: Look-ahead window for fixture discovery. The API allows < 48 h per call.
    fixtures_window_hours: int = 47
    #: Reuse the stored fixture list if it is younger than this.
    fixture_cache_hours: float = 12
    #: Only fetch odds for fixtures that kick off within this many hours.
    scan_horizon_hours: float = 24
    #: Where the /v4/markets catalogue is cached (fetched once, 1 request).
    markets_cache_path: Path = Path("data/oddspapi_markets.json")
    #: Which period to use per market type, so different periods never mix.
    market_periods: dict[str, str] = Field(
        default_factory=lambda: {"1x2": "fulltime", "moneyline": "result", "totals": "fulltime"}
    )
    #: Hard cap on /odds calls per scan (null = budget decides).
    max_fixtures_per_scan: int | None = None
    #: Only used by the per_bookmaker strategy: one call per bookmaker.
    bookmakers: list[str] = Field(default_factory=list)


class TheOddsApiLeague(BaseModel):
    name: str
    sport: str = "soccer"
    sport_key: str
    #: True for sports where h2h has a draw (soccer). False -> h2h_2way.
    three_way: bool = True


class TheOddsApiSettings(BaseModel):
    enabled: bool = False
    base_url: str = "https://api.the-odds-api.com/v4"
    regions: list[str] = Field(default_factory=lambda: ["eu", "uk"])
    markets: list[str] = Field(default_factory=lambda: ["h2h", "totals"])
    leagues: list[TheOddsApiLeague] = Field(default_factory=list)
    #: Provider bookmaker key -> our slug, so commissions and reports line up with OddsPapi.
    bookmaker_aliases: dict[str, str] = Field(default_factory=dict)

    @property
    def cost_per_call(self) -> int:
        return len(self.regions) * len(self.markets)


class ProvidersSettings(BaseModel):
    oddspapi: OddsPapiSettings = Field(default_factory=OddsPapiSettings)
    theoddsapi: TheOddsApiSettings = Field(default_factory=TheOddsApiSettings)


class StorageSettings(BaseModel):
    db_path: Path = Path("data/arbs.db")
    store_odds_snapshots: bool = False


class AlertSettings(BaseModel):
    telegram_enabled: bool = False
    alert_min_profit_pct: float = 1.0
    alert_bankroll: float = 1000


class ReportSettings(BaseModel):
    output_dir: Path = Path("reports")
    flat_stake: float = 1000


class HttpSettings(BaseModel):
    timeout_seconds: float = 20
    max_retries: int = 3
    user_agent: str = "arbscanner-research/0.1"


class Settings(BaseModel):
    engine: EngineSettings = Field(default_factory=EngineSettings)
    quota: QuotaSettings = Field(default_factory=QuotaSettings)
    schedule: list[ScheduleSlot] = Field(default_factory=list)
    providers: ProvidersSettings = Field(default_factory=ProvidersSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    alerts: AlertSettings = Field(default_factory=AlertSettings)
    report: ReportSettings = Field(default_factory=ReportSettings)
    http: HttpSettings = Field(default_factory=HttpSettings)


def load_settings(path: Path | str | None = None) -> Settings:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    if not path.exists():
        return Settings()
    with path.open(encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    return Settings.model_validate(data)


class Secrets(BaseModel):
    oddspapi_key: str | None = None
    the_odds_api_key: str | None = None
    telegram_bot_token: str | None = None
    telegram_chat_id: str | None = None


def load_secrets(dotenv: bool = True) -> Secrets:
    """Secrets come only from the environment (optionally filled from ``.env``)."""
    if dotenv:
        from dotenv import load_dotenv

        load_dotenv(override=False)
    return Secrets(
        oddspapi_key=os.environ.get("ODDSPAPI_KEY") or None,
        the_odds_api_key=os.environ.get("THE_ODDS_API_KEY") or None,
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
        telegram_chat_id=os.environ.get("TELEGRAM_CHAT_ID") or None,
    )
