from __future__ import annotations

from datetime import timedelta

import pytest

from arbscanner import engine
from arbscanner.config import EngineSettings
from arbscanner.models import Classification, Market, OddsQuote, Outcome

from .helpers import NOW, make_event, q

H, D, A = Outcome.HOME, Outcome.DRAW, Outcome.AWAY
OV, UN = Outcome.OVER, Outcome.UNDER


def settings(**kw) -> EngineSettings:
    base = dict(min_profit_pct=0.0, suspicious_profit_pct=6.0, max_quote_age_minutes=10)
    base.update(kw)
    return EngineSettings(**base)


# ---------------------------------------------------------------- required numbers


def test_required_example_exact_numbers():
    odds = [3.5, 3.8, 2.5]
    s = engine.implied_sum(odds)
    assert s == pytest.approx(0.94887, abs=1e-5)
    assert engine.profit_pct(s) == pytest.approx(5.388, abs=1e-3)

    stakes = engine.stake_split(odds, 1000)
    assert stakes == pytest.approx([301.11, 277.33, 421.55], abs=0.01)
    for stake, o in zip(stakes, odds):
        assert stake * o == pytest.approx(1053.88, abs=0.01)
    assert sum(stakes) == pytest.approx(1000)


def test_required_example_through_pipeline():
    ev = make_event()
    quotes = [q(ev, H, 3.5, "bookA"), q(ev, D, 3.8, "bookB"), q(ev, A, 2.5, "bookC")]
    [opp] = engine.find_arbitrage(quotes, settings(), NOW)
    assert opp.implied_sum == pytest.approx(0.94887, abs=1e-5)
    assert opp.profit_pct == pytest.approx(5.388, abs=1e-3)
    assert [leg.stake for leg in opp.legs] == pytest.approx([301.11, 277.33, 421.55], abs=0.01)
    assert [leg.bookmaker for leg in opp.legs] == ["bookA", "bookB", "bookC"]
    assert opp.classification is Classification.VALID


def test_no_arb_case():
    odds = [2.8, 3.35, 2.2]
    assert engine.implied_sum(odds) == pytest.approx(1.1102, abs=1e-4)
    ev = make_event()
    quotes = [q(ev, o, x, "bookA") for o, x in zip((H, D, A), odds)]
    assert engine.find_arbitrage(quotes, settings(), NOW) == []


# ------------------------------------------------------------------- rules


def test_best_odds_picked_per_outcome():
    ev = make_event()
    quotes = [
        q(ev, H, 3.0, "bookA"), q(ev, H, 3.5, "bookB"),
        q(ev, D, 3.8, "bookA"), q(ev, D, 3.2, "bookC"),
        q(ev, A, 2.5, "bookC"), q(ev, A, 2.1, "bookB"),
    ]
    [opp] = engine.find_arbitrage(quotes, settings(), NOW)
    assert [(l.outcome, l.bookmaker, l.decimal_odds) for l in opp.legs] == [
        (H, "bookB", 3.5), (D, "bookA", 3.8), (A, "bookC", 2.5),
    ]


def test_all_outcomes_must_be_covered():
    ev = make_event()
    quotes = [q(ev, H, 10.0, "bookA"), q(ev, A, 10.0, "bookB")]  # no draw
    assert engine.find_arbitrage(quotes, settings(), NOW) == []


def test_totals_with_mismatched_lines_are_rejected():
    ev = make_event()
    quotes = [
        q(ev, OV, 2.3, "bookA", Market.TOTALS, 2.5),
        q(ev, UN, 2.3, "bookB", Market.TOTALS, 3.5),  # would be an "arb" if lines were mixed
    ]
    assert engine.find_arbitrage(quotes, settings(), NOW) == []


def test_totals_same_line_is_found():
    ev = make_event()
    quotes = [
        q(ev, OV, 2.1, "bookA", Market.TOTALS, 2.5),
        q(ev, UN, 2.1, "bookB", Market.TOTALS, 2.5),
    ]
    [opp] = engine.find_arbitrage(quotes, settings(), NOW)
    assert opp.market is Market.TOTALS and opp.line == 2.5
    assert opp.profit_pct == pytest.approx(5.0)


def test_pick_best_rejects_mixed_lines_directly():
    ev = make_event()
    with pytest.raises(ValueError):
        engine.pick_best(
            [q(ev, OV, 2.1, "a", Market.TOTALS, 2.5), q(ev, UN, 2.1, "b", Market.TOTALS, 3.0)],
            settings(),
        )


def test_stale_quotes_are_dropped():
    ev = make_event()
    quotes = [
        q(ev, H, 3.5, "bookA"),
        q(ev, D, 3.8, "bookB", age_min=11),  # older than 10 minutes
        q(ev, A, 2.5, "bookC"),
    ]
    assert engine.filter_quotes(quotes, settings(), NOW) == [quotes[0], quotes[2]]
    assert engine.find_arbitrage(quotes, settings(), NOW) == []


def test_started_events_are_ignored():
    ev = make_event(start=NOW - timedelta(minutes=1))
    quotes = [q(ev, H, 3.5, "a"), q(ev, D, 3.8, "b"), q(ev, A, 2.5, "c")]
    assert engine.find_arbitrage(quotes, settings(), NOW) == []


def test_commission_is_applied():
    assert engine.effective_odds(3.0, 0.05) == pytest.approx(2.9)
    assert engine.effective_odds(3.0, 0.0) == 3.0

    ev = make_event()
    quotes = [
        q(ev, OV, 2.1, "betfair-ex", Market.TOTALS, 2.5),
        q(ev, UN, 2.1, "bookB", Market.TOTALS, 2.5),
    ]
    [opp] = engine.find_arbitrage(quotes, settings(commissions={"betfair-ex": 0.05}), NOW)
    over_leg = opp.legs[0]
    assert over_leg.decimal_odds == 2.1
    assert over_leg.effective_odds == pytest.approx(2.045)
    assert opp.implied_sum == pytest.approx(1 / 2.045 + 1 / 2.1)


def test_commission_can_remove_an_arb():
    ev = make_event()
    quotes = [
        q(ev, OV, 2.02, "betfair-ex", Market.TOTALS, 2.5),  # 1.969 after 5 %
        q(ev, UN, 2.02, "bookB", Market.TOTALS, 2.5),
    ]
    assert engine.find_arbitrage(quotes, settings(), NOW)
    assert engine.find_arbitrage(quotes, settings(commissions={"betfair-ex": 0.05}), NOW) == []


def test_commission_changes_which_bookmaker_is_best():
    ev = make_event()
    quotes = [
        q(ev, OV, 2.10, "betfair-ex", Market.TOTALS, 2.5),  # 2.045 after 5 %
        q(ev, OV, 2.06, "bookA", Market.TOTALS, 2.5),
        q(ev, UN, 2.10, "bookB", Market.TOTALS, 2.5),
    ]
    [opp] = engine.find_arbitrage(quotes, settings(commissions={"betfair-ex": 0.05}), NOW)
    assert opp.legs[0].bookmaker == "bookA"


def test_distinct_bookmakers_rule():
    ev = make_event()
    quotes = [
        q(ev, H, 3.5, "bookA"), q(ev, D, 3.8, "bookA"), q(ev, A, 2.5, "bookA"),
        q(ev, H, 3.3, "bookB"), q(ev, D, 3.6, "bookC"),
    ]
    [allowed] = engine.find_arbitrage(quotes, settings(), NOW)
    assert allowed.bookmakers == ["bookA", "bookA", "bookA"]

    [distinct] = engine.find_arbitrage(quotes, settings(require_distinct_bookmakers=True), NOW)
    assert len(set(distinct.bookmakers)) == 3
    assert distinct.legs[2].bookmaker == "bookA"  # the only away price
    # best distinct combo: B home 3.3, C draw 3.6, A away 2.5
    assert distinct.implied_sum == pytest.approx(1 / 3.3 + 1 / 3.6 + 1 / 2.5)


def test_distinct_bookmakers_impossible_returns_nothing():
    ev = make_event()
    quotes = [q(ev, OV, 2.2, "bookA", Market.TOTALS, 2.5), q(ev, UN, 2.2, "bookA", Market.TOTALS, 2.5)]
    assert engine.find_arbitrage(quotes, settings(require_distinct_bookmakers=True), NOW) == []


def test_classification_thresholds():
    s = settings(min_profit_pct=0.5, suspicious_profit_pct=6.0)
    assert engine.classify(0.4, s) is None
    assert engine.classify(0.5, s) is Classification.VALID
    assert engine.classify(6.0, s) is Classification.VALID
    assert engine.classify(6.1, s) is Classification.SUSPICIOUS


def test_suspicious_arb_is_kept_and_flagged():
    ev = make_event()
    quotes = [q(ev, OV, 2.5, "a", Market.TOTALS, 2.5), q(ev, UN, 2.5, "b", Market.TOTALS, 2.5)]
    [opp] = engine.find_arbitrage(quotes, settings(), NOW)
    assert opp.profit_pct == pytest.approx(25.0)
    assert opp.suspicious


def test_below_min_profit_is_ignored():
    ev = make_event()
    quotes = [q(ev, OV, 2.01, "a", Market.TOTALS, 2.5), q(ev, UN, 2.01, "b", Market.TOTALS, 2.5)]
    assert engine.find_arbitrage(quotes, settings(min_profit_pct=1.0), NOW) == []
    assert engine.find_arbitrage(quotes, settings(min_profit_pct=0.1), NOW)


def test_allow_and_deny_lists():
    ev = make_event()
    quotes = [q(ev, H, 3.5, "a"), q(ev, D, 3.8, "b"), q(ev, A, 2.5, "c"), q(ev, A, 2.2, "d")]
    assert engine.find_arbitrage(quotes, settings(bookmaker_deny=["c"]), NOW) == []  # 2.2 away: no arb
    assert engine.find_arbitrage(quotes, settings(bookmaker_allow=["a", "b"]), NOW) == []
    assert engine.find_arbitrage(quotes, settings(bookmaker_allow=["a", "b", "c"]), NOW)


def test_rounded_stakes_and_worst_case():
    ev = make_event()
    quotes = [q(ev, H, 3.5, "a"), q(ev, D, 3.8, "b"), q(ev, A, 2.5, "c")]
    [opp] = engine.find_arbitrage(quotes, settings(stake_rounding_unit=5), NOW)
    assert [l.rounded_stake for l in opp.legs] == [300, 275, 420]
    assert opp.rounded_total_stake == 995
    # payouts 1050, 1045, 1050 -> worst 1045
    assert opp.rounded_worst_return == pytest.approx(1045.0)
    assert opp.rounded_profit_pct == pytest.approx((1045 / 995 - 1) * 100)


def test_round_to_unit():
    assert engine.round_to_unit(301.11, 1) == 301
    assert engine.round_to_unit(277.5, 1) == 278
    assert engine.round_to_unit(421.55, 5) == 420
    assert engine.round_to_unit(12.34, 0) == 12.34


def test_events_are_evaluated_separately():
    e1, e2 = make_event("e1"), make_event("e2")
    quotes = [q(e1, H, 3.5, "a"), q(e1, D, 3.8, "b"), q(e2, A, 2.5, "c")]
    assert engine.find_arbitrage(quotes, settings(), NOW) == []


def test_results_sorted_by_profit():
    e1, e2 = make_event("e1"), make_event("e2")
    quotes = [
        q(e1, OV, 2.05, "a", Market.TOTALS, 2.5), q(e1, UN, 2.05, "b", Market.TOTALS, 2.5),
        q(e2, OV, 2.10, "a", Market.TOTALS, 2.5), q(e2, UN, 2.10, "b", Market.TOTALS, 2.5),
    ]
    opps = engine.find_arbitrage(quotes, settings(), NOW)
    assert [o.event.provider_event_id for o in opps] == ["e2", "e1"]


def test_quote_model_validation():
    ev = make_event()
    with pytest.raises(ValueError):
        q(ev, OV, 2.0, "a", Market.H2H_3WAY)  # over is not an h2h outcome
    with pytest.raises(ValueError):
        q(ev, OV, 2.0, "a", Market.TOTALS, None)  # totals need a line
    with pytest.raises(ValueError):
        q(ev, H, 1.0, "a")  # odds must be > 1
    assert isinstance(q(ev, H, 2.0, "a"), OddsQuote)


def test_totals_line_rules():
    ev = make_event()

    def arb_at(line, **kw):
        quotes = [q(ev, OV, 2.1, "a", Market.TOTALS, line), q(ev, UN, 2.1, "b", Market.TOTALS, line)]
        return engine.find_arbitrage(quotes, settings(**kw), NOW)

    assert arb_at(2.5)
    assert arb_at(2.25) == []          # quarter line
    assert arb_at(2.75) == []
    assert arb_at(2.0) == []           # whole line off by default
    assert arb_at(2.0, allow_whole_lines=True)
    assert arb_at(2.75, allow_whole_lines=True) == []
