from __future__ import annotations

import json

import httpx
import pytest

from arbscanner import engine
from arbscanner.models import Market, Outcome
from arbscanner.providers.base import MemoryFixtureCache
from arbscanner.providers.mock import oddspapi_mock
from arbscanner.providers.oddspapi import MarketCatalog, OddsPapiProvider

from .conftest import FIXTURES
from .helpers import NOW

F1, F2, F3, F4, F5, F6 = (f"id100000000000000{i}" for i in range(1, 7))


@pytest.fixture
def settings(repo_settings, tmp_path):
    s = repo_settings.providers.oddspapi.model_copy(deep=True)
    s.markets_cache_path = tmp_path / "markets.json"
    return s


def make_provider(settings, transport=None, sleeps=None):
    server = oddspapi_mock(FIXTURES, now=lambda: NOW)
    sleeps = sleeps if sleeps is not None else []
    p = OddsPapiProvider(settings, api_key="test-key", transport=transport or server.transport(),
                         sleep=sleeps.append)
    return p, server


# ------------------------------------------------------------------ catalog


def test_market_catalog_mapping():
    raw = json.loads((FIXTURES / "oddspapi" / "markets.json").read_text())
    cat = MarketCatalog(raw, {"1x2": "fulltime", "moneyline": "result", "totals": "fulltime"})
    assert cat.get(101).market is Market.H2H_3WAY
    assert cat.get("101").outcomes == {101: Outcome.HOME, 102: Outcome.DRAW, 103: Outcome.AWAY}
    assert cat.get(1010).market is Market.TOTALS and cat.get(1010).line == 2.5
    assert cat.get(1010).outcomes == {1010: Outcome.OVER, 1011: Outcome.UNDER}
    assert cat.get(111).market is Market.H2H_2WAY
    assert cat.get(104) is None    # BTTS is typed "totals" but has Yes/No outcomes
    assert cat.get(10106) is None  # first-half result: different period
    assert cat.get(99999) is None


# --------------------------------------------------------------- per_fixture


def test_per_fixture_scan_end_to_end(settings, repo_settings):
    p, server = make_provider(settings)
    result = p.scan(budget=20, now=NOW, cache=MemoryFixtureCache())

    paths = [c.url.path for c in server.calls]
    assert paths[:2] == ["/v4/markets", "/v4/fixtures"]
    # league priority (PL first), then kickoff; F4 unconfigured, F5 beyond the 24 h horizon
    assert [c.url.params["fixtureId"] for c in server.calls[2:]] == [F1, F3, F2, F6]
    assert result.requests_used == 6
    assert {e.provider_event_id for e in result.covered_events} == {F1, F2, F3, F6}
    assert result.skipped_events == 1  # F5 (F4 never passes discovery)
    assert result.warnings == []

    # every call carries the key as a query parameter and a User-Agent
    assert all(c.url.params["apiKey"] == "test-key" for c in server.calls)
    assert all(c.headers["user-agent"].startswith("arbscanner") for c in server.calls)

    f1 = next(e for e in result.covered_events if e.provider_event_id == F1)
    assert (f1.home, f1.away, f1.league, f1.sport) == ("Arsenal FC", "Chelsea FC", "Premier League", "soccer")

    books = {q.bookmaker for q in result.quotes}
    assert "staleboy" not in books   # bookmakerIsActive false
    assert "bwin" not in books       # suspended
    assert "sbobet" not in books     # only an unmapped first-half market
    assert not any(q.bookmaker == "williamhill" and q.outcome is Outcome.AWAY for q in result.quotes)
    # usable prices are stamped with the fetch time, changedAt is kept separately
    assert all(q.last_update_utc == NOW for q in result.quotes)
    assert all(q.source_changed_at is not None and q.source_changed_at < NOW for q in result.quotes)

    opps = engine.find_arbitrage(result.quotes, repo_settings.engine, NOW)
    by_event = {o.event.provider_event_id: o for o in opps}
    assert set(by_event) == {F1, F2, F3}

    a1 = by_event[F1]
    assert a1.market is Market.H2H_3WAY and not a1.suspicious
    assert a1.profit_pct == pytest.approx(5.388, abs=1e-3)
    assert a1.bookmakers == ["bet365", "unibet", "1xbet"]

    a2 = by_event[F2]
    assert a2.market is Market.TOTALS and a2.line == 2.5 and not a2.suspicious
    assert a2.bookmakers == ["betfair-ex", "marathonbet"]
    assert a2.legs[0].effective_odds == pytest.approx(2.045)
    assert a2.profit_pct == pytest.approx((1 / (1 / 2.045 + 1 / 2.08) - 1) * 100)

    a3 = by_event[F3]
    assert a3.suspicious and a3.market is Market.H2H_3WAY  # quarter line 2.25 was rejected


def test_budget_limits_fixtures(settings):
    p, server = make_provider(settings)
    result = p.scan(budget=3, now=NOW, cache=MemoryFixtureCache())
    assert result.requests_used == 3
    assert [e.provider_event_id for e in result.covered_events] == [F1]


def test_budget_too_small_spends_nothing(settings):
    p, server = make_provider(settings)
    result = p.scan(budget=2, now=NOW, cache=MemoryFixtureCache())  # markets + fixtures, no room for odds
    assert server.calls == []
    assert result.requests_used == 0
    assert "too small" in result.warnings[0]


def test_fixture_list_and_catalog_are_cached(settings):
    cache = MemoryFixtureCache()
    p, server = make_provider(settings)
    p.scan(budget=20, now=NOW, cache=cache)

    p2, server2 = make_provider(settings)  # new process: catalogue from file, fixtures from cache
    result = p2.scan(budget=20, now=NOW, cache=cache)
    assert {c.url.path for c in server2.calls} == {"/v4/odds"}
    assert result.requests_used == 4


def test_max_fixtures_per_scan(settings):
    settings.max_fixtures_per_scan = 2
    p, server = make_provider(settings)
    result = p.scan(budget=20, now=NOW, cache=MemoryFixtureCache())
    assert [e.provider_event_id for e in result.covered_events] == [F1, F3]


def test_quota_exhausted_mid_scan_stops(settings):
    server = oddspapi_mock(FIXTURES, now=lambda: NOW)
    odds_calls = []

    def handler(request):
        if request.url.path == "/v4/odds":
            odds_calls.append(request)
            if len(odds_calls) >= 2:
                return httpx.Response(429, json={"error": {"code": "REQUEST_LIMIT_EXCEEDED",
                                                           "details": "You have exceeded your request limit of 250 requests."}})
        return server.handle(request)

    p, _ = make_provider(settings, transport=httpx.MockTransport(handler))
    result = p.scan(budget=20, now=NOW, cache=MemoryFixtureCache())
    assert [e.provider_event_id for e in result.covered_events] == [F1]
    assert len(odds_calls) == 2  # no retry after REQUEST_LIMIT_EXCEEDED
    assert any("quota exhausted" in w for w in result.warnings)


def test_rate_limited_call_waits_and_is_billed(settings):
    server = oddspapi_mock(FIXTURES, now=lambda: NOW)
    state = {"limited": False}

    def handler(request):
        if request.url.path == "/v4/odds" and not state["limited"]:
            state["limited"] = True
            return httpx.Response(429, json={"error": {"code": "RATE_LIMITED", "retryMs": 180}})
        return server.handle(request)

    sleeps: list[float] = []
    p, _ = make_provider(settings, transport=httpx.MockTransport(handler), sleeps=sleeps)
    result = p.scan(budget=20, now=NOW, cache=MemoryFixtureCache())
    assert len(result.covered_events) == 4
    assert result.requests_used == 7  # the rate-limited call counts too
    assert any(s == pytest.approx(0.23) for s in sleeps)


def test_failed_fixture_is_skipped_not_covered(settings):
    server = oddspapi_mock(FIXTURES, now=lambda: NOW)

    def handler(request):
        if request.url.params.get("fixtureId") == F3:
            return httpx.Response(403, json={"error": {"code": "RESTRICTED_ACCESS"}})
        return server.handle(request)

    p, _ = make_provider(settings, transport=httpx.MockTransport(handler))
    result = p.scan(budget=20, now=NOW, cache=MemoryFixtureCache())
    assert F3 not in {e.provider_event_id for e in result.covered_events}
    assert any(F3 in w for w in result.warnings)


def test_server_errors_are_retried(settings):
    server = oddspapi_mock(FIXTURES, now=lambda: NOW)
    fails = {"n": 0}

    def handler(request):
        if request.url.path == "/v4/fixtures" and fails["n"] < 2:
            fails["n"] += 1
            return httpx.Response(502, text="bad gateway")
        return server.handle(request)

    p, _ = make_provider(settings, transport=httpx.MockTransport(handler))
    result = p.scan(budget=20, now=NOW, cache=MemoryFixtureCache())
    assert len(result.covered_events) == 4
    assert result.requests_used == 8  # 2 failed attempts are billed too


def test_quota_status_from_account(settings):
    p, server = make_provider(settings)
    status = p.quota_status()
    assert (status.limit, status.used, status.remaining) == (250, 40, 210)
    assert p.client.requests_used == 0  # /account is free


# ------------------------------------------------------------- per_bookmaker


def test_per_bookmaker_scan(settings, repo_settings):
    settings.strategy = "per_bookmaker"
    p, server = make_provider(settings)
    result = p.scan(budget=50, now=NOW, cache=MemoryFixtureCache())
    books = repo_settings.providers.oddspapi.bookmakers
    obt = [c for c in server.calls if c.url.path == "/v4/odds-by-tournaments"]
    assert len(obt) == 2 * len(books)  # 6 leagues in chunks of 3
    assert result.requests_used == 1 + 2 * len(books)  # + market catalogue
    covered = {e.provider_event_id for e in result.covered_events}
    assert {F1, F2, F3, F5}.issubset(covered) and F4 not in covered

    opps = engine.find_arbitrage(result.quotes, repo_settings.engine, NOW)
    assert any(o.event.provider_event_id == F1 and o.profit_pct == pytest.approx(5.388, abs=1e-3) for o in opps)
    assert not any(o.event.provider_event_id == F3 for o in opps)  # obscurebet is not in the list


def test_per_bookmaker_partial_chunk_not_covered(settings):
    settings.strategy = "per_bookmaker"
    p, server = make_provider(settings)
    result = p.scan(budget=5, now=NOW, cache=MemoryFixtureCache())  # catalogue + 4 of 10 books
    assert result.requests_used == 5
    assert result.covered_events == []
    assert any("budget" in w for w in result.warnings)
