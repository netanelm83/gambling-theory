"""The Odds API v4 adapter (https://the-odds-api.com/liveapi/guides/v4/).

* ``GET /sports/{sport}/odds?regions=eu,uk&markets=h2h,totals&oddsFormat=decimal``
  returns every upcoming event of one league with every bookmaker in those regions.
* Cost = markets x regions credits per call (``x-requests-last``); the remaining quota is in
  ``x-requests-remaining``. ``GET /sports`` is free and returns the same headers.
"""

from __future__ import annotations

import logging
from datetime import datetime

import httpx

from ..config import HttpSettings, TheOddsApiLeague, TheOddsApiSettings
from ..http import HttpClient, ProviderError, QuotaExhausted, RateLimit
from ..models import Event, Market, OddsQuote, Outcome
from ..timeutil import parse_iso
from .base import FixtureCache, Provider, ProviderResult, QuotaStatus

log = logging.getLogger(__name__)

NAME = "theoddsapi"


def _int_header(headers: httpx.Headers | None, name: str) -> int | None:
    if headers is None or headers.get(name) is None:
        return None
    try:
        return int(float(headers[name]))
    except ValueError:
        return None


def _on_429(resp: httpx.Response) -> RateLimit:
    remaining = _int_header(resp.headers, "x-requests-remaining")
    if remaining is not None and remaining <= 0:
        raise QuotaExhausted("The Odds API usage quota has been reached")
    try:
        message = str(resp.json().get("message", ""))
    except ValueError:
        message = resp.text
    if "quota" in message.lower():
        raise QuotaExhausted(message or "The Odds API usage quota has been reached")
    return RateLimit(retry_ms=1500)  # request frequency limit


def parse_events(
    data: list[dict], league: TheOddsApiLeague, aliases: dict[str, str], now: datetime
) -> tuple[list[Event], list[OddsQuote]]:
    events: list[Event] = []
    quotes: list[OddsQuote] = []
    h2h_market = Market.H2H_3WAY if league.three_way else Market.H2H_2WAY
    for ev in data or []:
        start = parse_iso(ev.get("commence_time"))
        if start is None or start <= now:
            continue
        home, away = ev.get("home_team", ""), ev.get("away_team", "")
        event = Event(
            provider=NAME, provider_event_id=str(ev["id"]), sport=league.sport, league=league.name,
            home=home, away=away, start_time_utc=start,
        )
        events.append(event)
        for bk in ev.get("bookmakers") or []:
            slug = aliases.get(bk.get("key", ""), bk.get("key", ""))
            for mk in bk.get("markets") or []:
                updated = parse_iso(mk.get("last_update") or bk.get("last_update")) or now
                key = mk.get("key")
                for oc in mk.get("outcomes") or []:
                    price = oc.get("price")
                    if not isinstance(price, (int, float)) or price <= 1:
                        continue
                    name = oc.get("name", "")
                    if key == "h2h":
                        if name == home:
                            outcome = Outcome.HOME
                        elif name == away:
                            outcome = Outcome.AWAY
                        elif name.lower() == "draw" and league.three_way:
                            outcome = Outcome.DRAW
                        else:
                            continue
                        market, line = h2h_market, None
                    elif key == "totals" and oc.get("point") is not None:
                        lname = name.lower()
                        if lname not in ("over", "under"):
                            continue
                        outcome = Outcome.OVER if lname == "over" else Outcome.UNDER
                        market, line = Market.TOTALS, float(oc["point"])
                    else:
                        continue
                    quotes.append(OddsQuote(
                        event=event, market=market, line=line, outcome=outcome, bookmaker=slug,
                        decimal_odds=float(price), last_update_utc=updated, source_changed_at=updated,
                    ))
    return events, quotes


class TheOddsApiProvider(Provider):
    name = NAME

    def __init__(self, settings: TheOddsApiSettings, api_key: str, http: HttpSettings | None = None,
                 transport: httpx.BaseTransport | None = None, sleep=None):
        http = http or HttpSettings()
        self.settings = settings
        self.api_key = api_key
        kwargs = {"sleep": sleep} if sleep is not None else {}
        self.client = HttpClient(
            base_url=settings.base_url, timeout=http.timeout_seconds, max_retries=http.max_retries,
            user_agent=http.user_agent, default_interval=1.0, free_paths=frozenset({"/sports"}),
            transport=transport, on_429=_on_429, **kwargs,
        )
        self.credits_used = 0

    def close(self) -> None:
        self.client.close()

    def _get(self, path: str, **params) -> object:
        return self.client.get_json(path, params={**params, "apiKey": self.api_key})

    def quota_status(self) -> QuotaStatus | None:
        try:
            self._get("/sports")
        except ProviderError as exc:
            log.warning("could not read The Odds API quota", extra={"error": str(exc)})
            return None
        remaining = _int_header(self.client.last_headers, "x-requests-remaining")
        used = _int_header(self.client.last_headers, "x-requests-used")
        if remaining is None:
            return None
        limit = remaining + used if used is not None else None
        return QuotaStatus(limit=limit, used=used, remaining=remaining, source="header")

    def scan(self, budget: int, now: datetime, cache: FixtureCache) -> ProviderResult:
        cost = self.settings.cost_per_call
        spent = 0
        remaining_header: int | None = None
        events: list[Event] = []
        quotes: list[OddsQuote] = []
        warnings: list[str] = []
        skipped = 0
        for league in self.settings.leagues:  # priority order
            if budget - spent < cost:
                skipped += 1
                continue
            try:
                data = self._get(
                    f"/sports/{league.sport_key}/odds",
                    regions=",".join(self.settings.regions),
                    markets=",".join(self.settings.markets),
                    oddsFormat="decimal",
                    dateFormat="iso",
                    commenceTimeFrom=now.strftime("%Y-%m-%dT%H:%M:%SZ"),
                )
            except QuotaExhausted as exc:
                warnings.append(f"quota exhausted: {exc}")
                break
            except ProviderError as exc:
                warnings.append(f"{league.sport_key}: {exc}")
                spent += cost  # a failed call may still have been charged; stay on the safe side
                continue
            last = _int_header(self.client.last_headers, "x-requests-last")
            spent += last if last is not None else cost
            remaining_header = _int_header(self.client.last_headers, "x-requests-remaining")
            evs, qs = parse_events(data, league, self.settings.bookmaker_aliases, now)
            events.extend(evs)
            quotes.extend(qs)
        if skipped:
            warnings.append(f"{skipped} league(s) skipped: budget {budget} credits, {cost} per league")
        log.info("theoddsapi scan done", extra={"events": len(events), "quotes": len(quotes), "credits": spent})
        return ProviderResult(provider=NAME, covered_events=events, quotes=quotes, requests_used=spent,
                              quota_remaining=remaining_header, warnings=warnings)
