from __future__ import annotations

import httpx
import pytest

from arbscanner import engine
from arbscanner.models import Market, Outcome
from arbscanner.providers.base import MemoryFixtureCache
from arbscanner.providers.mock import theoddsapi_mock
from arbscanner.providers.theoddsapi import TheOddsApiProvider

from .conftest import FIXTURES
from .helpers import NOW


@pytest.fixture
def cfg(repo_settings):
    c = repo_settings.providers.theoddsapi.model_copy(deep=True)
    c.enabled = True
    return c


def provider(cfg, server=None, transport=None):
    server = server or theoddsapi_mock(FIXTURES, now=lambda: NOW)
    return TheOddsApiProvider(cfg, "k", transport=transport or server.transport(), sleep=lambda s: None), server


def test_scan_parses_and_counts_credits(cfg, repo_settings):
    p, server = provider(cfg)
    res = p.scan(budget=8, now=NOW, cache=MemoryFixtureCache())
    # 4 credits per league; budget 8 -> the two top-priority leagues (EPL, then UCL)
    called = [c.url.path for c in server.calls]
    assert called == ["/v4/sports/soccer_epl/odds", "/v4/sports/soccer_uefa_champs_league/odds"]
    assert res.requests_used == 8 and res.quota_remaining == 492
    assert any("skipped" in w for w in res.warnings)
    params = server.calls[0].url.params
    assert (params["regions"], params["markets"], params["oddsFormat"]) == ("eu,uk", "h2h,totals", "decimal")

    # the started Spurs match is ignored
    assert [e.provider_event_id for e in res.covered_events] == ["toa-epl-1"]
    ev = res.covered_events[0]
    assert (ev.home, ev.away, ev.league) == ("Liverpool", "Everton", "Premier League")
    books = {q.bookmaker for q in res.quotes}
    assert "betfair-ex" in books and "betfair_ex_eu" not in books  # aliased

    [opp] = engine.find_arbitrage(res.quotes, repo_settings.engine, NOW)
    assert opp.market is Market.TOTALS and opp.line == 2.5
    assert opp.bookmakers == ["betfair-ex", "marathonbet"]
    assert opp.legs[0].effective_odds == pytest.approx(1 + 1.12 * 0.95)  # commission applied via alias
    assert opp.profit_pct == pytest.approx((1 / (1 / 2.064 + 1 / 2.06) - 1) * 100)


def test_missing_draw_leaves_market_incomplete(cfg, repo_settings):
    cfg.leagues = [l for l in cfg.leagues if l.sport_key == "soccer_spain_la_liga"]
    p, _ = provider(cfg)
    res = p.scan(budget=4, now=NOW, cache=MemoryFixtureCache())
    onex = [q for q in res.quotes if q.bookmaker == "1xbet"]
    assert {q.outcome for q in onex} == {Outcome.HOME, Outcome.AWAY}
    assert all(q.market is Market.H2H_3WAY for q in onex)
    assert engine.find_arbitrage(res.quotes, repo_settings.engine, NOW) == []


def test_two_way_league_drops_draw(cfg):
    cfg.leagues = [l.model_copy(update={"three_way": False}) for l in cfg.leagues[:1]]
    p, _ = provider(cfg)
    res = p.scan(budget=4, now=NOW, cache=MemoryFixtureCache())
    h2h = [q for q in res.quotes if q.market is not Market.TOTALS]
    assert h2h and all(q.market is Market.H2H_2WAY for q in h2h)
    assert Outcome.DRAW not in {q.outcome for q in h2h}


def test_budget_below_one_call_spends_nothing(cfg):
    p, server = provider(cfg)
    res = p.scan(budget=3, now=NOW, cache=MemoryFixtureCache())
    assert server.calls == [] and res.requests_used == 0


def test_quota_status_is_free(cfg):
    p, server = provider(cfg)
    status = p.quota_status()
    assert (status.remaining, status.used, status.limit) == (500, 0, 500)
    assert p.client.requests_used == 0 and server.used == 0


def test_quota_exhausted_stops(cfg):
    server = theoddsapi_mock(FIXTURES, now=lambda: NOW, remaining=4)
    p, _ = provider(cfg, server=server)
    res = p.scan(budget=20, now=NOW, cache=MemoryFixtureCache())
    assert res.requests_used == 4
    assert any("quota exhausted" in w for w in res.warnings)
    assert len([c for c in server.calls if "/odds" in c.url.path]) == 2  # second call hit 429, no retry
