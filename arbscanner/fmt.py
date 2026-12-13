"""Human-readable formatting shared by the CLI, reports and alerts."""

from __future__ import annotations

from .models import Market, Opportunity
from .timeutil import fmt_local

MARKET_LABELS = {
    Market.H2H_3WAY.value: "1X2",
    Market.H2H_2WAY.value: "Moneyline",
    Market.TOTALS.value: "Over/Under",
}


def market_label(market: str, line: float | None) -> str:
    label = MARKET_LABELS.get(market, market)
    return f"{label} {line:g}" if line is not None else label


def opportunity_lines(opp: Opportunity) -> list[str]:
    flag = "  [SUSPICIOUS]" if opp.suspicious else ""
    lines = [
        f"{opp.event.name}  ({opp.event.league})",
        f"  kickoff {fmt_local(opp.event.start_time_utc)}  |  {market_label(opp.market.value, opp.line)}"
        f"  |  profit {opp.profit_pct:.2f}%{flag}",
    ]
    for leg in opp.legs:
        eff = f" (eff {leg.effective_odds:.3f})" if abs(leg.effective_odds - leg.decimal_odds) > 1e-9 else ""
        lines.append(
            f"    {leg.outcome.value:<5} {leg.bookmaker:<16} @ {leg.decimal_odds:<6g}{eff}"
            f"  stake {leg.stake:8.2f}  (rounded {leg.rounded_stake:g})"
        )
    lines.append(
        f"    rounded: total {opp.rounded_total_stake:g}, worst return {opp.rounded_worst_return:.2f},"
        f" profit {opp.rounded_profit_pct:.2f}%"
    )
    return lines
