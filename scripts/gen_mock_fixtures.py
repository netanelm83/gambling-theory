"""Generate the OddsPapi mock fixtures in tests/fixtures/oddspapi/.

The shapes follow the documented v4 responses. Times use {{now±...}} placeholders that
the mock server fills in when serving, so the fixtures never go stale.

What the data contains, on purpose:
  F1 Arsenal v Chelsea     1X2 arbitrage ~5.39 % (3.5 / 3.8 / 2.5), plus traps: an inactive
                           bookmaker with a huge price, a suspended price, BTTS (typed "totals").
  F2 Real Betis v Sevilla  totals 2.5 arbitrage with betfair-ex (5 % commission) ~3.1 %.
  F3 Brighton v Fulham     suspicious 1X2 (obscurebet home 6.0) ~32 %, and a quarter line 2.25
                           with arbitrage-looking prices that the engine must reject.
  F4                       unconfigured tournament (filtered out at discovery).
  F5 Serie A               kicks off in 30 h: outside the 24 h scan horizon.
  F6 Bundesliga            hasOdds false, no bookmakers.

Run:  python scripts/gen_mock_fixtures.py
"""

from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "oddspapi"

MARKETS = [
    {"marketId": 101, "marketLength": 3, "marketName": "Full Time Result", "playerProp": False, "sportId": 10,
     "handicap": 0, "period": "fulltime", "marketType": "1x2",
     "outcomes": [{"outcomeId": 101, "outcomeName": "1"}, {"outcomeId": 102, "outcomeName": "X"}, {"outcomeId": 103, "outcomeName": "2"}]},
    {"marketId": 10106, "marketLength": 3, "marketName": "1st Half Result", "playerProp": False, "sportId": 10,
     "handicap": 0, "period": "p1", "marketType": "1x2",
     "outcomes": [{"outcomeId": 10106, "outcomeName": "1"}, {"outcomeId": 10107, "outcomeName": "X"}, {"outcomeId": 10108, "outcomeName": "2"}]},
    {"marketId": 104, "marketLength": 2, "marketName": "Both Teams To Score", "playerProp": False, "sportId": 10,
     "handicap": 0, "period": "fulltime", "marketType": "totals",
     "outcomes": [{"outcomeId": 104, "outcomeName": "Yes"}, {"outcomeId": 105, "outcomeName": "No"}]},
]
for mid, line in [(106, 0.5), (108, 1.5), (1010, 2.5), (1012, 3.5)]:
    MARKETS.append({"marketId": mid, "marketLength": 2, "marketName": "Over Under Full Time", "playerProp": False,
                    "sportId": 10, "handicap": line, "period": "fulltime", "marketType": "totals",
                    "outcomes": [{"outcomeId": mid, "outcomeName": "Over"}, {"outcomeId": mid + 1, "outcomeName": "Under"}]})
MARKETS.append({"marketId": 1088, "marketLength": 2, "marketName": "Over Under Full Time", "playerProp": False,
                "sportId": 10, "handicap": 2.25, "period": "fulltime", "marketType": "totals",
                "outcomes": [{"outcomeId": 1088, "outcomeName": "Over"}, {"outcomeId": 1089, "outcomeName": "Under"}]})
MARKETS.append({"marketId": 111, "marketLength": 2, "marketName": "Moneyline", "playerProp": False, "sportId": 11,
                "handicap": 0, "period": "result", "marketType": "moneyline",
                "outcomes": [{"outcomeId": 111, "outcomeName": "1"}, {"outcomeId": 112, "outcomeName": "2"}]})

FIXTURES = [
    ("id1000000000000001", 17, "Premier League", "england", "England", "Arsenal FC", "Chelsea FC", "{{now+3h}}"),
    ("id1000000000000002", 8, "LaLiga", "spain", "Spain", "Real Betis", "Sevilla FC", "{{now+5h}}"),
    ("id1000000000000003", 17, "Premier League", "england", "England", "Brighton & Hove Albion", "Fulham FC", "{{now+20h}}"),
    ("id1000000000000004", 999, "Some Cup", "world", "World", "Team X", "Team Y", "{{now+4h}}"),
    ("id1000000000000005", 23, "Serie A", "italy", "Italy", "AC Milan", "Inter", "{{now+30h}}"),
    ("id1000000000000006", 35, "Bundesliga", "germany", "Germany", "FC Augsburg", "VfL Bochum", "{{now+2h}}"),
]


def fixture_record(fid, tid, tname, cslug, cname, home, away, start):
    return {
        "fixtureId": fid, "participant1Id": sum(map(ord, home)), "participant2Id": sum(map(ord, away)),
        "sportId": 10, "tournamentId": tid, "seasonId": 130281, "statusId": 0, "hasOdds": fid != "id1000000000000006",
        "startTime": start, "trueStartTime": None, "trueEndTime": None, "updatedAt": "{{now-2d}}",
        "statusName": "Pre-Game", "participant1Name": home, "participant1ShortName": home.split()[0],
        "participant1Abbr": home[:3].upper(), "participant2Name": away, "participant2ShortName": away.split()[0],
        "participant2Abbr": away[:3].upper(), "sportName": "Soccer",
        "tournamentSlug": tname.lower().replace(" ", "-"), "categorySlug": cslug, "categoryName": cname,
        "tournamentName": tname,
    }


def price(p, active=True, changed="{{now-25m}}"):
    return {"players": {"0": {"active": active, "betslip": None, "bookmakerOutcomeId": "x", "bookmakerChangedAt": changed,
                              "changedAt": changed, "limit": 500, "playerName": None, "price": p,
                              "priceAmerican": "0", "priceFractional": "0", "mainLine": False, "exchangeMeta": None}}}


def market(outcomes: dict[int, float], active=True, inactive_outcomes=()):
    return {"bookmakerMarketId": "m", "marketActive": active,
            "outcomes": {str(oid): price(p, active=oid not in inactive_outcomes) for oid, p in outcomes.items()}}


def book(markets: dict[int, dict], is_active=True, suspended=False):
    return {"bookmakerIsActive": is_active, "bookmakerFixtureId": "b", "fixturePath": None,
            "suspended": suspended, "markets": {str(k): v for k, v in markets.items()}}


def x12(h, d, a, **kw):
    return market({101: h, 102: d, 103: a}, **kw)


def ou(mid, over, under):
    return market({mid: over, mid + 1: under})


ODDS = {
    "id1000000000000001": {  # 1X2 arb: bet365 home 3.5, unibet draw 3.8, 1xbet away 2.5
        "pinnacle+30": book({101: x12(3.20, 3.50, 2.30), 1010: ou(1010, 1.95, 1.92), 104: market({104: 1.80, 105: 2.00})}),
        "bet365": book({101: x12(3.50, 3.40, 2.20), 1010: ou(1010, 1.90, 1.90)}),
        "unibet": book({101: x12(3.10, 3.80, 2.25), 1010: ou(1010, 1.93, 1.87)}),
        "1xbet": book({101: x12(3.25, 3.45, 2.50)}),
        "williamhill": book({101: x12(3.40, 3.60, 2.40, inactive_outcomes=(103,))}),  # suspended away price
        "staleboy": book({101: x12(3.00, 3.30, 9.00)}, is_active=False),  # not collected right now
        "bwin": book({101: x12(3.60, 3.30, 2.10)}, suspended=True),  # everything suspended
        "sbobet": book({10106: market({10106: 9.0, 10107: 9.0, 10108: 9.0})}),  # first-half: other period
    },
    "id1000000000000002": {  # totals 2.5 arb across an exchange
        "pinnacle+30": book({101: x12(2.60, 3.30, 2.80), 1010: ou(1010, 1.98, 1.90), 1012: ou(1012, 3.10, 1.38)}),
        "betfair-ex": book({101: x12(2.66, 3.35, 2.86), 1010: ou(1010, 2.10, 1.86)}),
        "marathonbet": book({101: x12(2.55, 3.25, 2.75), 1010: ou(1010, 1.90, 2.08), 1012: ou(1012, 3.00, 1.40)}),
        "betway": book({101: x12(2.50, 3.20, 2.70), 1010: ou(1010, 1.95, 1.85)}),
    },
    "id1000000000000003": {  # suspicious 1X2, plus a quarter line that must be rejected
        "pinnacle+30": book({101: x12(2.40, 3.40, 3.10), 1088: ou(1088, 2.10, 1.75)}),
        "bet365": book({101: x12(2.35, 3.50, 3.00), 1088: ou(1088, 1.80, 2.10)}),
        "obscurebet": book({101: x12(6.00, 3.60, 3.20)}),
    },
    "id1000000000000005": {
        "pinnacle+30": book({101: x12(2.10, 3.40, 3.60)}),
    },
    "id1000000000000006": {},
}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    records = {f[0]: fixture_record(*f) for f in FIXTURES}

    def write(name, data):
        (OUT / name).write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")

    write("markets.json", MARKETS)
    write("fixtures.json", list(records.values()))
    write("account.json", {
        "api_key": "00000000-0000-0000-0000-000000000000", "created_at": "2026-11-01T10:00:00.000Z",
        "language_code": "en", "language_name": "English", "current_subscription_id": "sub-free",
        "subscriptions": [{"subscription_id": "sub-free", "currency": "USD", "price": None,
                           "valid_from": "2026-11-01T10:00:00.000Z", "valid_until": None, "auto_renew": False,
                           "is_active": True, "created_at": "2026-11-01T10:00:00.000Z",
                           "bookmakers": {"pinnacle+30": {"has_live_odds": False, "has_player_props": False}},
                           "sport_ids": [10, 11, 12, 13, 14, 15], "websocket_access": 0,
                           "request_limit": 250, "rate_limit": None, "request_count": 40,
                           "last_request": "{{now-1h}}"}],
    })
    by_book: dict[str, list] = {}
    for fid, books in ODDS.items():
        write(f"odds_{fid}.json", {**records[fid], "bookmakerOdds": books})
        for slug, data in books.items():
            by_book.setdefault(slug, []).append({**records[fid], "bookmakerOdds": {slug: data}})
    for slug, fixtures in by_book.items():
        safe = "".join(c if c.isalnum() or c in "_.-" else "_" for c in slug)
        write(f"obt_{safe}.json", fixtures)
    print(f"wrote fixtures to {OUT}")


if __name__ == "__main__":
    main()
