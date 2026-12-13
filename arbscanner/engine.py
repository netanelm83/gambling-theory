"""Arbitrage engine. Pure functions only: no I/O, no clock reads (``now`` is passed in).

Maths, for a market with outcomes i = 1..n and the best decimal odds o_i:

    implied_sum = sum(1 / o_i)              arbitrage when implied_sum < 1
    profit_pct  = (1 / implied_sum - 1) * 100
    stake_i     = B * (1 / o_i) / implied_sum   every outcome then returns B / implied_sum

Exchange commission is applied first: effective = 1 + (odds - 1) * (1 - commission).
"""

from __future__ import annotations

import itertools
import math
from collections import defaultdict
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from .config import EngineSettings
from .models import (
    MARKET_OUTCOMES,
    Classification,
    Leg,
    Market,
    OddsQuote,
    Opportunity,
    Outcome,
)

GroupKey = tuple[tuple[str, str], Market, float | None]


# --------------------------------------------------------------------------- maths


def effective_odds(decimal_odds: float, commission: float = 0.0) -> float:
    """Odds after commission on net winnings."""
    return 1 + (decimal_odds - 1) * (1 - commission)


def implied_sum(odds: Iterable[float]) -> float:
    return sum(1 / o for o in odds)


def profit_pct(implied: float) -> float:
    """Guaranteed profit in percent of the total stake."""
    return (1 / implied - 1) * 100


def stake_split(odds: Sequence[float], bankroll: float) -> list[float]:
    """Stakes that return the same amount whichever outcome wins."""
    s = implied_sum(odds)
    return [bankroll * (1 / o) / s for o in odds]


def round_to_unit(value: float, unit: float) -> float:
    """Round half up to the nearest multiple of ``unit`` (unit <= 0 means no rounding)."""
    if unit <= 0:
        return value
    return math.floor(value / unit + 0.5) * unit


def round_stakes(stakes: Sequence[float], unit: float) -> list[float]:
    return [round_to_unit(s, unit) for s in stakes]


def worst_case_return(stakes: Sequence[float], odds: Sequence[float]) -> float:
    """The smallest payout over all outcomes."""
    return min(s * o for s, o in zip(stakes, odds, strict=True))


def classify(profit: float, settings: EngineSettings) -> Classification | None:
    """None means ignore (below the minimum profit)."""
    if profit < settings.min_profit_pct:
        return None
    if profit > settings.suspicious_profit_pct:
        return Classification.SUSPICIOUS
    return Classification.VALID


# ----------------------------------------------------------------------- filtering


def bookmaker_allowed(bookmaker: str, settings: EngineSettings) -> bool:
    if settings.bookmaker_allow and bookmaker not in settings.bookmaker_allow:
        return False
    return bookmaker not in settings.bookmaker_deny


def line_allowed(q: OddsQuote, settings: EngineSettings) -> bool:
    """Totals: half lines always; whole lines only if allowed; quarter lines never."""
    if q.market is not Market.TOTALS or q.line is None:
        return True
    quarters = round(q.line * 4)
    if abs(q.line * 4 - quarters) > 1e-9 or quarters % 2 == 1:
        return False  # x.25 / x.75 (or not a multiple of 0.25 at all)
    if quarters % 4 == 0:
        return settings.allow_whole_lines
    return True


def filter_quotes(
    quotes: Iterable[OddsQuote], settings: EngineSettings, now: datetime
) -> list[OddsQuote]:
    """Drop quotes the engine must not use.

    * events that already started (pre-match only in v1)
    * quotes older than ``max_quote_age_minutes``
    * bookmakers outside the allow list or on the deny list
    * totals lines that do not settle as a plain two-way bet (see ``line_allowed``)
    """
    max_age = timedelta(minutes=settings.max_quote_age_minutes)
    kept = []
    for q in quotes:
        if q.event.start_time_utc <= now:
            continue
        if now - q.last_update_utc > max_age:
            continue
        if not bookmaker_allowed(q.bookmaker, settings):
            continue
        if not line_allowed(q, settings):
            continue
        kept.append(q)
    return kept


def group_quotes(quotes: Iterable[OddsQuote]) -> dict[GroupKey, list[OddsQuote]]:
    """Group by event + market + line. Totals at different lines never mix."""
    groups: dict[GroupKey, list[OddsQuote]] = defaultdict(list)
    for q in quotes:
        groups[(q.event.key, q.market, q.line)].append(q)
    return groups


# ------------------------------------------------------------------ best-odds pick


def _best_per_bookmaker(
    quotes: Iterable[OddsQuote], settings: EngineSettings
) -> dict[Outcome, list[tuple[float, OddsQuote]]]:
    """For each outcome, (effective odds, quote) sorted best first, one entry per bookmaker."""
    best: dict[Outcome, dict[str, tuple[float, OddsQuote]]] = defaultdict(dict)
    for q in quotes:
        eff = effective_odds(q.decimal_odds, settings.commissions.get(q.bookmaker, 0.0))
        current = best[q.outcome].get(q.bookmaker)
        if current is None or eff > current[0]:
            best[q.outcome][q.bookmaker] = (eff, q)
    return {
        outcome: sorted(by_book.values(), key=lambda t: t[0], reverse=True)
        for outcome, by_book in best.items()
    }


def pick_best(
    quotes: Sequence[OddsQuote], settings: EngineSettings
) -> list[tuple[float, OddsQuote]] | None:
    """Best effective odds for every outcome of the market, or None if not covered.

    All quotes must belong to one event + market + line. With
    ``require_distinct_bookmakers`` the combination with the lowest implied sum
    using a different bookmaker per outcome is returned. Searching the top n
    entries per outcome (n = number of outcomes) is exact, because at most
    n - 1 bookmakers can be taken by the other outcomes.
    """
    if not quotes:
        return None
    market = quotes[0].market
    line = quotes[0].line
    if any(q.market is not market or q.line != line for q in quotes):
        raise ValueError("pick_best expects quotes of a single market and line")

    outcomes = MARKET_OUTCOMES[market]
    ranked = _best_per_bookmaker(quotes, settings)
    if any(not ranked.get(o) for o in outcomes):
        return None

    if not settings.require_distinct_bookmakers:
        return [ranked[o][0] for o in outcomes]

    n = len(outcomes)
    best_combo: list[tuple[float, OddsQuote]] | None = None
    best_sum = math.inf
    for combo in itertools.product(*(ranked[o][:n] for o in outcomes)):
        books = {q.bookmaker for _, q in combo}
        if len(books) < n:
            continue
        s = implied_sum(eff for eff, _ in combo)
        if s < best_sum:
            best_sum, best_combo = s, list(combo)
    return best_combo


# -------------------------------------------------------------------- opportunity


def evaluate_group(
    quotes: Sequence[OddsQuote], settings: EngineSettings
) -> Opportunity | None:
    """Return an Opportunity if this event + market + line is an arbitrage worth keeping."""
    picked = pick_best(quotes, settings)
    if picked is None:
        return None

    eff = [e for e, _ in picked]
    s = implied_sum(eff)
    if s >= 1:
        return None
    profit = profit_pct(s)
    classification = classify(profit, settings)
    if classification is None:
        return None

    bankroll = settings.bankroll
    unit = settings.stake_rounding_unit
    stakes = stake_split(eff, bankroll)
    rounded = round_stakes(stakes, unit)
    rounded_total = sum(rounded)
    worst = worst_case_return(rounded, eff)
    rounded_profit = (worst / rounded_total - 1) * 100 if rounded_total > 0 else 0.0

    first = picked[0][1]
    legs = [
        Leg(
            outcome=q.outcome,
            bookmaker=q.bookmaker,
            decimal_odds=q.decimal_odds,
            effective_odds=e,
            last_update_utc=q.last_update_utc,
            stake=st,
            rounded_stake=rst,
        )
        for (e, q), st, rst in zip(picked, stakes, rounded, strict=True)
    ]
    return Opportunity(
        event=first.event,
        market=first.market,
        line=first.line,
        legs=legs,
        implied_sum=s,
        profit_pct=profit,
        bankroll=bankroll,
        stake_rounding_unit=unit,
        rounded_total_stake=rounded_total,
        rounded_worst_return=worst,
        rounded_profit_pct=rounded_profit,
        classification=classification,
    )


def find_arbitrage(
    quotes: Iterable[OddsQuote], settings: EngineSettings, now: datetime
) -> list[Opportunity]:
    """Full pipeline: filter, group, evaluate. Sorted by profit, best first."""
    usable = filter_quotes(quotes, settings, now)
    found = []
    for group in group_quotes(usable).values():
        opp = evaluate_group(group, settings)
        if opp is not None:
            found.append(opp)
    found.sort(key=lambda o: o.profit_pct, reverse=True)
    return found
