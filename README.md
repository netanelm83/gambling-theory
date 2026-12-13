# gambling-theory: sports betting arbitrage scanner

> **Research and data analysis only.** This tool reads odds from licensed odds-aggregator
> APIs and analyses them. It **never places bets**, never logs into bookmaker sites and
> never scrapes bookmaker websites.

It scans pre-match odds from many bookmakers, finds arbitrage opportunities ("sure bets"),
records them, tracks how long they stay open from scan to scan, and writes statistical
reports with charts.

## How it works

```
provider API ──> adapter ──> common model (Event, OddsQuote)
                                   │
                         arbitrage engine (pure functions)
                                   │
                 lifecycle tracking ──> SQLite ──> reports / alerts
```

1. **Quota plan.** Before each scan the quota manager works out how many API requests
   this run may spend (see [Quota](#quota-and-schedule)).
2. **Fetch.** A provider adapter fetches odds within that budget and converts them to
   the common model.
3. **Detect.** For each event + market + line the engine takes the best odds per outcome
   (after exchange commission). If `Σ 1/odds < 1`, it is an arbitrage:
   `profit % = 1/Σ - 1`, stakes `B · (1/odds_i) / Σ`, plus a version rounded to a stake
   unit with the worst-case return after rounding.
4. **Track.** Each opportunity gets a row with `first_seen`, `last_seen`, `scans_seen`,
   `max_profit_pct`. It is closed when a scan that covered its event no longer finds it,
   or when the match kicks off.
5. **Report.** `arb report` summarises the period in Markdown with PNG charts.

Engine rules (all in `config.yaml`): every outcome must be covered (3 for 1X2, 2 for
two-way and totals), totals only compare the exact same line (and quarter lines like 2.25
are rejected, since they settle half-win/half-refund), started matches and quotes older than
`max_quote_age_minutes` are ignored, optional distinct bookmakers per leg, allow/deny lists,
and classification: below `min_profit_pct` ignored, above `suspicious_profit_pct` (6 %)
stored as **suspicious** (usually stale odds or a bookmaker error).

## Providers

| | OddsPapi (primary) | The Odds API (secondary) |
|---|---|---|
| Free tier | 250 requests/month | 500 credits/month |
| Resets | 00:00 UTC on the 1st | monthly |
| Bookmakers | 300+ (Pinnacle as `pinnacle+30`, bet365, Betfair Exchange, …) | ~40–50 in `eu,uk` |
| One request returns | `/odds`: **one fixture, every bookmaker, every market** | one league, every bookmaker in the regions |
| Cost | 1 per call, no multipliers | regions × markets per call (`eu,uk` × `h2h,totals` = 4) |
| Remaining quota | `GET /v4/account` (free) | `x-requests-remaining` header (`/sports` is free) |

OddsPapi strategies (`providers.oddspapi.strategy`):

- **`per_fixture`** (default): one cached `/fixtures` discovery call, then one `/odds` call
  per fixture. Fixtures are picked inside a 24 h horizon, by league priority and then kickoff.
  This is the only way to see every bookmaker on an event.
- **`per_bookmaker`**: one `/odds-by-tournaments` call per bookmaker in a fixed list,
  covering several leagues per call. More fixtures per request, far fewer bookmakers.

OddsPapi's freshness flags are respected: a price is used only if the bookmaker is active
and not suspended, the market is active and the price is active. An old `changedAt` alone
does not make a price stale (it only moves when the price changes), so usable prices are
stamped with the fetch time and `changedAt` is kept separately.

Each provider finds arbitrage within its own data. Matching the same match across providers
(team names + kickoff) is not done in v1.

## Setup

Python 3.12+.

```bash
git clone https://github.com/netanelm83/gambling-theory.git
```

```bash
cd gambling-theory && python3 -m venv .venv && source .venv/bin/activate
```

```bash
pip install -r requirements-dev.txt && pip install -e . --no-deps
```

```bash
cp .env.example .env
```

### Free API keys

- **OddsPapi:** sign up at <https://oddspapi.io/pricing> (free plan, no card). The key is in
  your account settings. Put it in `.env` as `ODDSPAPI_KEY=...`.
- **The Odds API:** sign up at <https://the-odds-api.com> (free plan). Put it in `.env` as
  `THE_ODDS_API_KEY=...` and set `providers.theoddsapi.enabled: true` in `config.yaml`.

Secrets are read only from the environment or `.env` (git-ignored), never from `config.yaml`.

## Running locally

**Mock mode** uses recorded responses in `tests/fixtures/`: no network, no quota, and a
separate database (`data/mock/arbs.db`). The fixtures contain three planted arbitrages and
several traps (inactive bookmaker, suspended prices, BTTS, a quarter line).

```bash
arb scan --mock
```

```bash
arb list-open --mock
```

```bash
arb report --mock --days 7
```

**Live mode** spends real quota, within the plan described below:

```bash
arb quota
```

```bash
arb scan --provider oddspapi
```

```bash
arb report --days 30
```

The first live OddsPapi scan also fetches the market catalogue once (1 request) and caches
it in `data/oddspapi_markets.json`.

### CLI

| Command | What it does |
|---|---|
| `arb scan [--provider oddspapi\|theoddsapi\|all] [--mock] [--db PATH]` | Scan within the budget, detect, record, alert |
| `arb report [--days N] [--mock] [--out DIR]` | Write `reports/report-YYYY-MM-DD.md` + charts |
| `arb quota [--provider ...] [--mock]` | Budget, use this period, what the next scan may spend |
| `arb list-open [--mock]` | Opportunities that are still open |

Global options: `--config PATH`, `--log-level DEBUG|INFO|WARNING`. Logs are one line per
event with `key=value` fields, timestamps in UTC; times shown to people are Israel time.

## Quota and schedule

Before each scan, per provider:

```
remaining  = min(monthly budget − requests counted this period, provider's own figure)
reserve    = reserve_pct (10 %) of the monthly budget, never spent
slots_left = this run + scheduled runs still to come before the reset
allowance  = floor((remaining − reserve) / slots_left)
```

The budget is spread evenly over the schedule, a manual run takes its share from future
runs, and the reserve is never touched. If the allowance is too small for a useful scan,
it is skipped with a warning.

Default schedule (Israel winter time; one hour later in summer), about 22 runs a month:

| UTC | Israel (winter) | Days |
|---|---|---|
| 10:30, 15:30 | 12:30, 17:30 | Saturday, Sunday |
| 17:00 | 19:00 | Wednesday (Champions League nights) |

With 225 usable OddsPapi requests that is about 10 requests a run: discovery (when the
cached fixture list is older than 12 h) plus about 9–13 fixtures. The schedule lives in two
places that must agree: `schedule:` in `config.yaml` and the cron lines in
`.github/workflows/scan.yml` (a test checks this).

## GitHub Actions

- **`scan.yml`**: runs on the schedule above and on demand (`workflow_dispatch`, optionally
  with `mock`). It restores the database from the `data` branch, scans, writes the report,
  and commits `data/` and `reports/` back to `data`. `main` only ever holds code. The first
  run creates the `data` branch.
- **`tests.yml`**: runs the tests and a mock scan + report on every push.

### Secrets

In the repository: **Settings → Secrets and variables → Actions → New repository secret**:

| Secret | Needed for |
|---|---|
| `ODDSPAPI_KEY` | OddsPapi scans |
| `THE_ODDS_API_KEY` | The Odds API scans (when enabled) |
| `TELEGRAM_BOT_TOKEN` | Telegram alerts (optional) |
| `TELEGRAM_CHAT_ID` | Telegram alerts (optional) |

The workflow needs write access to push the `data` branch: **Settings → Actions → General →
Workflow permissions → Read and write permissions**.

## Alerts (optional)

Off by default. With `alerts.telegram_enabled: true` and the two Telegram secrets, a
message is sent for each new non-suspicious opportunity at or above `alert_min_profit_pct`:
match, kickoff in Israel time, market, each leg (bookmaker, odds, stake for a 1000 bankroll)
and profit. An open opportunity is alerted once. In `--mock` mode alerts are only logged.

## Reading the report

`reports/report-YYYY-MM-DD.md` (on the `data` branch when run by Actions) contains:

- **Summary:** scans, typical gap between scans, opportunities (valid/suspicious), share
  seen in one scan only, average/median lifetime and scans seen, median profit.
- **Theoretical profit:** a flat stake (1000) on every opportunity at its first-seen profit
  ("paper"), against a "realistic" figure that drops suspicious opportunities and those seen
  in one scan only. Both are upper bounds: they ignore stake limits, prices moving before
  every leg is placed, voids and account restrictions.
- **Charts:** opportunities per day, profit distribution, scans survived, bookmakers most
  often involved, cumulative paper vs realistic profit.
- **Bookmakers:** how often each bookmaker supplies a leg. Books that appear often are slow
  to move their prices.
- **Breakdowns** by sport, league and market, the top opportunities, and quota this month.

**Lifetime resolution.** Lifetime is `last_seen − first_seen`, so it is measured in steps
of the scan interval (hours here). An opportunity seen in a single scan has lifetime 0
whatever its real duration, and real arbitrage often lasts minutes. On the free tiers, read
lifetimes as "survived N scans", not as durations.

## Project layout

```
arbscanner/
  models.py          Event, OddsQuote, Opportunity (pydantic)
  engine.py          arbitrage maths and rules (pure, fully tested)
  config.py          config.yaml + secrets from env/.env
  http.py            httpx client: timeouts, retries, per-endpoint pacing, request counting
  providers/         base.py, oddspapi.py, theoddsapi.py, mock.py
  quota.py           budget pacing
  storage.py         SQLite + migrations/ (numbered .sql files)
  lifecycle.py       open / update / close opportunities
  scanner.py         one scan: plan, fetch, detect, record, alert
  report.py          Markdown + matplotlib charts
  alerts.py          Telegram
  cli.py             typer CLI (`arb`)
scripts/gen_mock_fixtures.py   regenerates tests/fixtures/oddspapi/
tests/                          pytest, no network
```

## Tests

```bash
pytest
```

The tests never touch the network (a fixture blocks real HTTP). The required engine example
is tested exactly: odds 3.5 / 3.8 / 2.5 give an implied sum of 0.94887, a profit of 5.388 %
and stakes 301.11 / 277.33 / 421.55 for 1000, each returning 1053.88.

## Limitations

- Free tiers allow a few scans a week, so lifetimes are coarse and most opportunities are
  seen once.
- The mock fixtures were built from the documented response shapes, not recorded from the
  live API. The first live scans are the real test of the parser.
- OddsPapi tournament IDs other than Premier League (17), LaLiga (8) and Champions League (7)
  are assumed to follow the same numbering. Check them with `GET /v4/tournaments?sportId=10`
  (1 request).
- Pre-match only. No cross-provider event matching.
