"""OddsPapi v4 adapter (https://oddspapi.io/docs).

Quota facts that shape this adapter (free plan: 250 requests/month, reset 00:00 UTC on the 1st):

* ``GET /odds?fixtureId=`` -> one fixture, every bookmaker on the plan, every market: 1 request.
* ``GET /odds-by-tournaments`` -> up to 5 leagues (3 for exchanges), exactly one bookmaker: 1 request.
* ``GET /fixtures`` -> fixture list for a sport and time window: 1 request.
* ``GET /markets`` -> market catalogue (marketId -> type, period, line, outcomes): 1 request, cached.
* ``GET /account`` -> quota used / limit: free, works even when the quota is exhausted.
* Every endpoint has a minimum interval; a call rejected with 429 RATE_LIMITED is still billed.

Strategies:

* ``per_fixture``  (default): discovery (cached) + one /odds call per fixture.
* ``per_bookmaker``: one /odds-by-tournaments call per bookmaker per chunk of leagues.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import httpx

from ..config import HttpSettings, OddsPapiLeague, OddsPapiSettings
from ..http import HttpClient, ProviderError, QuotaExhausted, RateLimit
from ..models import Event, Market, OddsQuote, Outcome
from ..timeutil import parse_iso
from .base import FixtureCache, Provider, ProviderResult, QuotaStatus

log = logging.getLogger(__name__)

NAME = "oddspapi"

MIN_INTERVAL = {
    "/odds": 0.25,
    "/fixture": 0.25,
    "/historical-odds": 3.0,
}
DEFAULT_INTERVAL = 0.5
FREE_PATHS = frozenset({"/account", "/historical-odds"})
EXCHANGES = frozenset({"betfair-ex", "polymarket", "kalshi"})

OUTCOME_NAMES = {
    "1": Outcome.HOME,
    "x": Outcome.DRAW,
    "2": Outcome.AWAY,
    "over": Outcome.OVER,
    "under": Outcome.UNDER,
}


# --------------------------------------------------------------------- market map


@dataclass(frozen=True)
class MarketMeta:
    market: Market
    line: float | None
    outcomes: dict[int, Outcome]


class MarketCatalog:
    """Maps OddsPapi marketIds to the internal (market, line, outcome) model.

    Only full markets we can arbitrage are mapped:

    * ``1x2`` with outcomes 1/X/2           -> h2h_3way
    * ``moneyline`` with outcomes 1/2       -> h2h_2way
    * ``totals`` with outcomes Over/Under   -> totals at ``handicap``
      ("Both Teams To Score" is also typed ``totals`` but has Yes/No outcomes: skipped)

    One period per market type (``market_periods``) so that, for example, regular-time
    and including-overtime prices never end up in the same comparison.
    """

    def __init__(self, raw: list[dict], market_periods: dict[str, str]):
        self.by_id: dict[int, MarketMeta] = {}
        for m in raw:
            meta = self._map(m, market_periods)
            if meta is not None:
                self.by_id[int(m["marketId"])] = meta

    @staticmethod
    def _map(m: dict, market_periods: dict[str, str]) -> MarketMeta | None:
        if m.get("playerProp"):
            return None
        mtype = m.get("marketType")
        if mtype not in market_periods or m.get("period") != market_periods[mtype]:
            return None
        outcomes: dict[int, Outcome] = {}
        for o in m.get("outcomes", []):
            mapped = OUTCOME_NAMES.get(str(o.get("outcomeName", "")).strip().lower())
            if mapped is None:
                return None
            outcomes[int(o["outcomeId"])] = mapped
        names = set(outcomes.values())
        if mtype == "1x2" and names == {Outcome.HOME, Outcome.DRAW, Outcome.AWAY}:
            return MarketMeta(Market.H2H_3WAY, None, outcomes)
        if mtype == "moneyline" and names == {Outcome.HOME, Outcome.AWAY}:
            return MarketMeta(Market.H2H_2WAY, None, outcomes)
        if mtype == "totals" and names == {Outcome.OVER, Outcome.UNDER}:
            return MarketMeta(Market.TOTALS, float(m.get("handicap", 0)), outcomes)
        return None

    def get(self, market_id: str | int) -> MarketMeta | None:
        try:
            return self.by_id.get(int(market_id))
        except (TypeError, ValueError):
            return None

    def __len__(self) -> int:
        return len(self.by_id)


# ------------------------------------------------------------------------ parsing


def parse_event(fx: dict, sport: str, league: str | None = None) -> Event:
    """``league`` overrides the API's tournament name (we use the names from config.yaml)."""
    return Event(
        provider=NAME,
        provider_event_id=str(fx["fixtureId"]),
        sport=sport,
        league=league or fx.get("tournamentName") or str(fx.get("tournamentId", "")),
        home=fx.get("participant1Name") or str(fx.get("participant1Id", "home")),
        away=fx.get("participant2Name") or str(fx.get("participant2Id", "away")),
        start_time_utc=parse_iso(fx.get("trueStartTime") or fx["startTime"]),
    )


def parse_quotes(
    fx: dict, event: Event, catalog: MarketCatalog, fetched_at: datetime
) -> list[OddsQuote]:
    """Turn one fixture's ``bookmakerOdds`` into quotes.

    A price is used only when the bookmaker is active and not suspended, the market is
    active and the price is active (OddsPapi's own freshness rules). An old ``changedAt``
    alone does not make a price stale - it only moves when the price changes - so a usable
    price is stamped with the fetch time; ``changedAt`` is kept as ``source_changed_at``.
    """
    quotes: list[OddsQuote] = []
    for slug, bk in (fx.get("bookmakerOdds") or {}).items():
        if not bk.get("bookmakerIsActive", True) or bk.get("suspended", False):
            continue
        for market_id, mk in (bk.get("markets") or {}).items():
            meta = catalog.get(market_id)
            if meta is None or not mk.get("marketActive", True):
                continue
            for outcome_id, oc in (mk.get("outcomes") or {}).items():
                try:
                    outcome = meta.outcomes.get(int(outcome_id))
                except ValueError:
                    continue
                if outcome is None:
                    continue
                price = (oc.get("players") or {}).get("0")
                if not price or not price.get("active", False):
                    continue
                odds = price.get("price")
                if not isinstance(odds, (int, float)) or odds <= 1:
                    continue
                quotes.append(
                    OddsQuote(
                        event=event,
                        market=meta.market,
                        line=meta.line,
                        outcome=outcome,
                        bookmaker=slug,
                        decimal_odds=float(odds),
                        last_update_utc=fetched_at,
                        source_changed_at=parse_iso(price.get("changedAt")),
                    )
                )
    return quotes


def _rate_limit_or_quota(resp: httpx.Response) -> RateLimit:
    try:
        err = resp.json().get("error", {})
    except ValueError:
        err = {}
    if err.get("code") == "REQUEST_LIMIT_EXCEEDED":
        raise QuotaExhausted(err.get("details") or "OddsPapi request limit exceeded")
    return RateLimit(retry_ms=int(err.get("retryMs") or 1000))


# ------------------------------------------------------------------------ adapter


class OddsPapiProvider(Provider):
    name = NAME

    def __init__(
        self,
        settings: OddsPapiSettings,
        api_key: str,
        http: HttpSettings | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep=None,
        markets_cache_path: Path | None = None,
    ):
        http = http or HttpSettings()
        self.settings = settings
        self.api_key = api_key
        self.markets_cache_path = markets_cache_path or settings.markets_cache_path
        kwargs = {"sleep": sleep} if sleep is not None else {}
        self.client = HttpClient(
            base_url=settings.base_url,
            timeout=http.timeout_seconds,
            max_retries=http.max_retries,
            user_agent=http.user_agent,
            min_interval=MIN_INTERVAL,
            default_interval=DEFAULT_INTERVAL,
            free_paths=FREE_PATHS,
            transport=transport,
            on_429=_rate_limit_or_quota,
            **kwargs,
        )
        self._catalog: MarketCatalog | None = None

    def close(self) -> None:
        self.client.close()

    def _get(self, path: str, **params) -> object:
        return self.client.get_json(path, params={**params, "apiKey": self.api_key})

    # -------------------------------------------------------------------- quota

    def quota_status(self) -> QuotaStatus | None:
        try:
            acct = self._get("/account")
        except ProviderError as exc:
            log.warning("could not read OddsPapi account", extra={"error": str(exc)})
            return None
        subs = acct.get("subscriptions") or []
        current = acct.get("current_subscription_id")
        sub = next((s for s in subs if s.get("subscription_id") == current), None)
        sub = sub or next((s for s in subs if s.get("is_active")), None)
        if not sub:
            return None
        limit, used = sub.get("request_limit"), sub.get("request_count")
        remaining = limit - used if limit is not None and used is not None else None
        return QuotaStatus(limit=limit, used=used, remaining=remaining, source="api")

    # ------------------------------------------------------------------ catalog

    def catalog_cost(self) -> int:
        """Requests needed before odds can be parsed (0 if the catalogue is cached)."""
        return 0 if self._catalog is not None or self.markets_cache_path.exists() else 1

    def catalog(self) -> MarketCatalog:
        if self._catalog is None:
            if self.markets_cache_path.exists():
                raw = json.loads(self.markets_cache_path.read_text(encoding="utf-8"))
            else:
                raw = self._get("/markets")
                self.markets_cache_path.parent.mkdir(parents=True, exist_ok=True)
                self.markets_cache_path.write_text(json.dumps(raw), encoding="utf-8")
                log.info("saved OddsPapi market catalogue", extra={"markets": len(raw)})
            self._catalog = MarketCatalog(raw, self.settings.market_periods)
        return self._catalog

    # --------------------------------------------------------------- discovery

    def _league_by_tournament(self) -> dict[int, tuple[int, OddsPapiLeague]]:
        return {lg.tournament_id: (i, lg) for i, lg in enumerate(self.settings.leagues)}

    def discover(self, now: datetime) -> list[Event]:
        """One /fixtures call per sport: upcoming fixtures with odds in the window."""
        leagues = self._league_by_tournament()
        events: list[Event] = []
        frm = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        to = (now + timedelta(hours=self.settings.fixtures_window_hours)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for sport_id in sorted({lg.sport_id for lg in self.settings.leagues}):
            data = self._get("/fixtures", sportId=sport_id, **{"from": frm, "to": to}, statusId=0, hasOdds="true")
            for fx in data or []:
                entry = leagues.get(fx.get("tournamentId"))
                if entry is None:
                    continue
                events.append(parse_event(fx, entry[1].sport, entry[1].name))
        return events

    def discovery_cost(self) -> int:
        return len({lg.sport_id for lg in self.settings.leagues})

    def select_fixtures(self, events: list[Event], now: datetime, budget: int) -> tuple[list[Event], int]:
        """Fixtures to fetch this scan: not started, inside the horizon, by league priority
        then kickoff, capped by budget and ``max_fixtures_per_scan``."""
        priority = {lg.name: i for i, lg in enumerate(self.settings.leagues)}
        horizon = now + timedelta(hours=self.settings.scan_horizon_hours)
        eligible = [e for e in events if now < e.start_time_utc <= horizon]
        eligible.sort(key=lambda e: (priority.get(e.league, len(priority)), e.start_time_utc))
        cap = budget
        if self.settings.max_fixtures_per_scan is not None:
            cap = min(cap, self.settings.max_fixtures_per_scan)
        chosen = eligible[: max(cap, 0)]
        return chosen, len(events) - len(chosen)

    # -------------------------------------------------------------------- scan

    def scan(self, budget: int, now: datetime, cache: FixtureCache) -> ProviderResult:
        if self.settings.strategy == "per_bookmaker":
            return self._scan_per_bookmaker(budget, now)
        return self._scan_per_fixture(budget, now, cache)

    def _scan_per_fixture(self, budget: int, now: datetime, cache: FixtureCache) -> ProviderResult:
        start_used = self.client.requests_used
        warnings: list[str] = []

        def left() -> int:
            return budget - (self.client.requests_used - start_used)

        cached = cache.load_fixtures(NAME, timedelta(hours=self.settings.fixture_cache_hours), now)
        setup_cost = self.catalog_cost() + (0 if cached is not None else self.discovery_cost())
        if left() < setup_cost + 1:
            msg = f"budget {budget} too small for a scan (needs {setup_cost} setup + 1 per fixture)"
            log.warning(msg)
            return ProviderResult(provider=NAME, warnings=[msg])

        try:
            catalog = self.catalog()
            if cached is None:
                events = self.discover(now)
                cache.save_fixtures(NAME, events, now)
                log.info("discovered fixtures", extra={"fixtures": len(events)})
            else:
                events = cached
                log.info("using cached fixtures", extra={"fixtures": len(events)})
        except QuotaExhausted as exc:
            return ProviderResult(provider=NAME, requests_used=self.client.requests_used - start_used,
                                  warnings=[f"quota exhausted: {exc}"])

        chosen, skipped = self.select_fixtures(events, now, left())
        covered: list[Event] = []
        quotes: list[OddsQuote] = []
        for event in chosen:
            if left() < 1:
                break
            try:
                fx = self._get("/odds", fixtureId=event.provider_event_id)
            except QuotaExhausted as exc:
                warnings.append(f"quota exhausted: {exc}")
                break
            except ProviderError as exc:
                warnings.append(f"{event.provider_event_id}: {exc}")
                continue
            # Re-read the event from the odds response: kickoff may have moved since discovery.
            fresh_event = parse_event(fx, event.sport, event.league) if fx.get("startTime") else event
            covered.append(fresh_event)
            quotes.extend(parse_quotes(fx, fresh_event, catalog, fetched_at=now))

        log.info("oddspapi scan done", extra={"fixtures": len(covered), "quotes": len(quotes)})
        return ProviderResult(
            provider=NAME,
            covered_events=covered,
            quotes=quotes,
            requests_used=self.client.requests_used - start_used,
            warnings=warnings,
            skipped_events=skipped + (len(chosen) - len(covered)),
        )

    def _scan_per_bookmaker(self, budget: int, now: datetime) -> ProviderResult:
        start_used = self.client.requests_used
        warnings: list[str] = []

        def left() -> int:
            return budget - (self.client.requests_used - start_used)

        if left() < self.catalog_cost() + 1:
            return ProviderResult(provider=NAME, warnings=[f"budget {budget} too small for a scan"])
        try:
            catalog = self.catalog()
        except QuotaExhausted as exc:
            return ProviderResult(provider=NAME, warnings=[f"quota exhausted: {exc}"])

        leagues = self._league_by_tournament()
        ids = [lg.tournament_id for lg in self.settings.leagues]
        books = self.settings.bookmakers
        events: dict[tuple[str, str], Event] = {}
        quotes: list[OddsQuote] = []
        covered_keys: set[tuple[str, str]] = set()
        stop = False
        # Leagues in priority order; a chunk is only "covered" when every bookmaker was fetched.
        for chunk_start in range(0, len(ids), 3):
            if stop:
                break
            chunk = ids[chunk_start: chunk_start + 3]  # 3 keeps exchanges valid too
            chunk_events: set[tuple[str, str]] = set()
            complete = True
            for book in books:
                if left() < 1:
                    complete, stop = False, True
                    warnings.append("budget used up before all bookmakers were fetched")
                    break
                try:
                    data = self._get("/odds-by-tournaments", bookmaker=book,
                                     tournamentIds=",".join(map(str, chunk)))
                except QuotaExhausted as exc:
                    warnings.append(f"quota exhausted: {exc}")
                    complete, stop = False, True
                    break
                except ProviderError as exc:
                    warnings.append(f"{book}: {exc}")
                    complete = False
                    continue
                for fx in data or []:
                    entry = leagues.get(fx.get("tournamentId"))
                    if entry is None or fx.get("statusId", 0) != 0:
                        continue
                    ev = parse_event(fx, entry[1].sport, entry[1].name)
                    ev = events.setdefault(ev.key, ev)
                    chunk_events.add(ev.key)
                    quotes.extend(parse_quotes(fx, ev, catalog, now))
            if complete:
                covered_keys |= chunk_events

        return ProviderResult(
            provider=NAME,
            covered_events=[events[k] for k in covered_keys],
            quotes=quotes,
            requests_used=self.client.requests_used - start_used,
            warnings=warnings,
        )
