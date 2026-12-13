from __future__ import annotations

from datetime import datetime, timedelta, timezone

from arbscanner.models import Event, Market, OddsQuote, Outcome

NOW = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)


def make_event(event_id: str = "e1", start: datetime | None = None, provider: str = "test") -> Event:
    return Event(
        provider=provider,
        provider_event_id=event_id,
        sport="soccer",
        league="Premier League",
        home="Home FC",
        away="Away FC",
        start_time_utc=start or NOW + timedelta(hours=3),
    )


def q(
    event: Event,
    outcome: Outcome,
    odds: float,
    book: str,
    market: Market = Market.H2H_3WAY,
    line: float | None = None,
    age_min: float = 1,
) -> OddsQuote:
    return OddsQuote(
        event=event,
        market=market,
        line=line,
        outcome=outcome,
        bookmaker=book,
        decimal_odds=odds,
        last_update_utc=NOW - timedelta(minutes=age_min),
    )
