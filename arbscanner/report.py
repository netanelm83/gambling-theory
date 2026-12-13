"""``arb report``: Markdown report + PNG charts over the last N days."""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from . import quota as quota_mod
from .config import Settings
from .fmt import market_label
from .storage import Database
from .timeutil import fmt_local, parse_iso, to_iso, to_local

# Reference palette (dataviz skill, light mode): slot order is the CVD-safety mechanism.
SURFACE = "#ffffff"
TEXT = "#191919"
TEXT_2 = "#666666"
GRID = "#e6e6e6"
SERIES_1 = "#257de0"  # blue: valid
SERIES_2 = "#f47230"  # orange: suspicious / second series


@dataclass
class ArbRow:
    id: int
    provider: str
    sport: str
    league: str
    match: str
    market: str
    line: float | None
    first_seen: datetime
    last_seen: datetime
    closed_at: datetime | None
    scans_seen: int
    first_profit_pct: float
    max_profit_pct: float
    ever_suspicious: bool
    bookmakers: list[str]

    @property
    def lifetime(self) -> timedelta:
        return self.last_seen - self.first_seen


@dataclass
class ReportData:
    generated_at: datetime
    days: int
    since: datetime
    arbs: list[ArbRow]
    scans: int
    scans_by_provider: dict[str, int]
    median_scan_gap: timedelta | None
    quota: list[quota_mod.QuotaPlan] = field(default_factory=list)
    quota_used_month: dict[str, int] = field(default_factory=dict)

    @property
    def valid(self) -> list[ArbRow]:
        return [a for a in self.arbs if not a.ever_suspicious]

    @property
    def suspicious(self) -> list[ArbRow]:
        return [a for a in self.arbs if a.ever_suspicious]

    @property
    def realistic(self) -> list[ArbRow]:
        """Excludes suspicious arbs and arbs seen in only one scan."""
        return [a for a in self.arbs if not a.ever_suspicious and a.scans_seen > 1]


# --------------------------------------------------------------------- gathering


def gather(db: Database, settings: Settings, days: int, now: datetime, mock: bool = False) -> ReportData:
    since = now - timedelta(days=days)
    rows = db.conn.execute(
        """SELECT a.*, e.provider, e.sport, e.league, e.home, e.away
           FROM arbs a JOIN events e ON e.id = a.event_id
           WHERE a.first_seen >= ? ORDER BY a.first_seen""",
        (to_iso(since),),
    ).fetchall()
    arbs = [
        ArbRow(
            id=r["id"], provider=r["provider"], sport=r["sport"], league=r["league"],
            match=f"{r['home']} vs {r['away']}", market=r["market"], line=r["line"],
            first_seen=parse_iso(r["first_seen"]), last_seen=parse_iso(r["last_seen"]),
            closed_at=parse_iso(r["closed_at"]), scans_seen=r["scans_seen"],
            first_profit_pct=r["first_profit_pct"], max_profit_pct=r["max_profit_pct"],
            ever_suspicious=bool(r["ever_suspicious"]),
            bookmakers=sorted(set(r["bookmakers"].split(","))) if r["bookmakers"] else [],
        )
        for r in rows
    ]
    scan_rows = db.conn.execute(
        "SELECT provider, started_at FROM scans WHERE started_at >= ? AND status = 'ok' AND mock = ? ORDER BY started_at",
        (to_iso(since), int(mock)),
    ).fetchall()
    by_provider = Counter(r["provider"] for r in scan_rows)
    gaps = []
    last: dict[str, datetime] = {}
    for r in scan_rows:
        t = parse_iso(r["started_at"])
        if r["provider"] in last:
            gaps.append(t - last[r["provider"]])
        last[r["provider"]] = t

    data = ReportData(
        generated_at=now, days=days, since=since, arbs=arbs, scans=len(scan_rows),
        scans_by_provider=dict(by_provider),
        median_scan_gap=statistics.median(gaps) if gaps else None,
    )
    for name, pq in settings.quota.providers.items():
        start = quota_mod.period_start(now, pq.reset_day)
        used = db.requests_used_since(name, start, mock=mock)
        data.quota_used_month[name] = used
        data.quota.append(quota_mod.plan(name, pq, settings.quota.reserve_pct, settings.schedule, now, used,
                                         db.last_quota_remaining(name, start)))
    return data


# ------------------------------------------------------------------------ charts


def _style(ax, title: str) -> None:
    ax.set_title(title, loc="left", color=TEXT, fontsize=12, pad=12)
    ax.set_facecolor(SURFACE)
    for side in ("top", "right", "left"):
        ax.spines[side].set_visible(False)
    ax.spines["bottom"].set_color(GRID)
    ax.tick_params(colors=TEXT_2, labelsize=9, length=0)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)


def _legend_row(ax) -> None:
    """Legend as one row between the title and the plot, so it never covers data."""
    ax.legend(frameon=False, labelcolor=TEXT, fontsize=9, ncol=4, loc="lower left",
              bbox_to_anchor=(0, 1.0), borderaxespad=0.2, handlelength=1.2)


def _hstyle(ax, title: str) -> None:
    _style(ax, title)
    ax.grid(axis="y", visible=False)
    ax.grid(axis="x", color=GRID, linewidth=0.8)
    ax.spines["bottom"].set_visible(False)


def _new_fig(width: float = 8, height: float = 4):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    fig, ax = plt.subplots(figsize=(width, height), dpi=120)
    fig.patch.set_facecolor(SURFACE)
    return plt, fig, ax


def _save(plt, fig, path: Path) -> None:
    fig.tight_layout()
    fig.savefig(path, facecolor=SURFACE)
    plt.close(fig)


def chart_arbs_per_day(data: ReportData, path: Path) -> None:
    days = [(data.since + timedelta(days=i)) for i in range(data.days + 1)]
    labels = [to_local(d).date() for d in days]
    labels = sorted(set(labels))
    valid = Counter(to_local(a.first_seen).date() for a in data.valid)
    susp = Counter(to_local(a.first_seen).date() for a in data.suspicious)
    v = [valid.get(d, 0) for d in labels]
    s = [susp.get(d, 0) for d in labels]
    plt, fig, ax = _new_fig()
    x = range(len(labels))
    ax.bar(x, v, width=0.7, color=SERIES_1, edgecolor=SURFACE, linewidth=1, label="Valid")
    ax.bar(x, s, width=0.7, bottom=v, color=SERIES_2, edgecolor=SURFACE, linewidth=1, label="Suspicious")
    step = max(1, len(labels) // 10)
    ax.set_xticks(list(x)[::step], [d.strftime("%d %b") for d in labels][::step])
    ax.yaxis.get_major_locator().set_params(integer=True)
    _style(ax, "New arbitrage opportunities per day (Israel time)")
    ax.set_title(ax.get_title("left"), loc="left", color=TEXT, fontsize=12, pad=26)
    _legend_row(ax)
    _save(plt, fig, path)


def chart_profit_distribution(data: ReportData, threshold: float, path: Path) -> None:
    plt, fig, ax = _new_fig()
    vals_v = [a.max_profit_pct for a in data.valid]
    vals_s = [a.max_profit_pct for a in data.suspicious]
    hi = max(vals_v + vals_s + [threshold + 1])
    bins = [i * 0.5 for i in range(int(hi / 0.5) + 2)]
    ax.hist([vals_v, vals_s], bins=bins, stacked=True, color=[SERIES_1, SERIES_2],
            edgecolor=SURFACE, linewidth=1, label=["Valid", "Suspicious"])
    ax.axvline(threshold, color=TEXT_2, linewidth=1, linestyle="--")
    ax.text(threshold, ax.get_ylim()[1] * 0.95, f"  suspicious above {threshold:g}%", color=TEXT_2,
            fontsize=9, va="top")
    ax.set_xlabel("Max profit % of each opportunity", color=TEXT_2, fontsize=9)
    ax.yaxis.get_major_locator().set_params(integer=True)
    _style(ax, "Distribution of profit %")
    ax.set_title(ax.get_title("left"), loc="left", color=TEXT, fontsize=12, pad=26)
    _legend_row(ax)
    _save(plt, fig, path)


def _hbar(items: list[tuple[str, float]], title: str, path: Path, value_fmt: str = "{:g}") -> None:
    items = items[::-1]
    plt, fig, ax = _new_fig(8, max(2.5, 0.38 * len(items) + 1))
    y = range(len(items))
    ax.barh(y, [v for _, v in items], height=0.6, color=SERIES_1, edgecolor=SURFACE, linewidth=1)
    ax.set_yticks(list(y), [k for k, _ in items], color=TEXT, fontsize=9)
    for yi, (_, v) in zip(y, items):
        ax.text(v, yi, "  " + value_fmt.format(v), va="center", color=TEXT_2, fontsize=9)
    ax.xaxis.get_major_locator().set_params(integer=True)
    _hstyle(ax, title)
    _save(plt, fig, path)


def chart_scans_seen(data: ReportData, path: Path) -> None:
    counts = Counter(min(a.scans_seen, 6) for a in data.arbs)
    items = [(f"{k}" if k < 6 else "6+", counts.get(k, 0)) for k in range(1, 7)]
    plt, fig, ax = _new_fig(8, 3.5)
    ax.bar(range(len(items)), [v for _, v in items], width=0.6, color=SERIES_1, edgecolor=SURFACE, linewidth=1)
    ax.set_xticks(range(len(items)), [k for k, _ in items])
    ax.set_xlabel("Scans in which the opportunity was seen", color=TEXT_2, fontsize=9)
    ax.yaxis.get_major_locator().set_params(integer=True)
    _style(ax, "How many scans each opportunity survived")
    _save(plt, fig, path)


def chart_cumulative_profit(data: ReportData, stake: float, path: Path) -> None:
    plt, fig, ax = _new_fig()
    for rows, color, label in ((data.arbs, SERIES_2, "Paper (all)"),
                               (data.realistic, SERIES_1, "Realistic")):
        xs, ys, total = [data.since], [0.0], 0.0
        for a in sorted(rows, key=lambda r: r.first_seen):
            total += stake * a.first_profit_pct / 100
            xs.append(a.first_seen)
            ys.append(total)
        xs.append(data.generated_at)
        ys.append(total)
        ax.step([to_local(x) for x in xs], ys, where="post", color=color, linewidth=2)
        ax.annotate(f"{label}: {total:,.0f}", (to_local(xs[-1]), total), xytext=(4, 0),
                    textcoords="offset points", color=TEXT, fontsize=9, va="center")
    ax.margins(x=0.16)
    import matplotlib.dates as mdates

    ax.xaxis.set_major_locator(mdates.AutoDateLocator(minticks=3, maxticks=7))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%d %b"))
    _style(ax, f"Cumulative theoretical profit, flat {stake:,.0f} per opportunity")
    _save(plt, fig, path)


# ------------------------------------------------------------------------ report


def _fmt_td(td: timedelta | None) -> str:
    if td is None:
        return "-"
    minutes = td.total_seconds() / 60
    if minutes < 90:
        return f"{minutes:.0f} min"
    hours = minutes / 60
    return f"{hours:.1f} h" if hours < 48 else f"{hours / 24:.1f} days"


def _table(header: list[str], rows: list[list[str]]) -> list[str]:
    out = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    out += ["| " + " | ".join(r) + " |" for r in rows]
    return out


def _breakdown(rows: list[ArbRow], key) -> list[list[str]]:
    groups: dict[str, list[ArbRow]] = defaultdict(list)
    for a in rows:
        groups[key(a)].append(a)
    out = []
    for k, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        valid = [a for a in items if not a.ever_suspicious]
        avg = statistics.mean(a.max_profit_pct for a in valid) if valid else 0
        out.append([k, str(len(items)), str(len(valid)), f"{avg:.2f}%" if valid else "-"])
    return out


def write_report(data: ReportData, settings: Settings, out_dir: Path, mock: bool = False) -> Path:
    out_dir.mkdir(parents=True, exist_ok=True)
    day = to_local(data.generated_at).date()
    img_dir = out_dir / "img"
    img_dir.mkdir(exist_ok=True)
    prefix = f"{day.isoformat()}{'-mock' if mock else ''}"
    stake = settings.report.flat_stake

    charts: list[tuple[str, str]] = []
    if data.arbs:
        specs = [
            ("arbs-per-day", "Arbs per day", lambda p: chart_arbs_per_day(data, p)),
            ("profit-distribution", "Profit distribution",
             lambda p: chart_profit_distribution(data, settings.engine.suspicious_profit_pct, p)),
            ("scans-seen", "Scans seen", lambda p: chart_scans_seen(data, p)),
            ("bookmakers", "Bookmakers", lambda p: _hbar(
                Counter(b for a in data.valid for b in a.bookmakers).most_common(15)
                or Counter(b for a in data.arbs for b in a.bookmakers).most_common(15),
                "Bookmakers most often in valid opportunities", p)),
            ("cumulative-profit", "Paper vs realistic", lambda p: chart_cumulative_profit(data, stake, p)),
        ]
        for slug, title, fn in specs:
            path = img_dir / f"{prefix}-{slug}.png"
            fn(path)
            charts.append((title, f"img/{path.name}"))

    lifetimes = [a.lifetime for a in data.arbs]
    scans_seen = [a.scans_seen for a in data.arbs]
    once = sum(1 for a in data.arbs if a.scans_seen == 1)
    paper = sum(stake * a.first_profit_pct / 100 for a in data.arbs)
    realistic = sum(stake * a.first_profit_pct / 100 for a in data.realistic)

    L: list[str] = []
    title = f"# Arbitrage report - {day:%d %b %Y}" + (" (MOCK DATA)" if mock else "")
    L += [title, ""]
    L += [f"Last {data.days} days: {fmt_local(data.since)} to {fmt_local(data.generated_at)}.",
          "Research data only. Opportunities were detected in aggregated odds; no bets were placed.", ""]

    L += ["## Summary", ""]
    L += _table(["Metric", "Value"], [
        ["Successful scans", f"{data.scans} ({', '.join(f'{k}: {v}' for k, v in data.scans_by_provider.items()) or '-'})"],
        ["Typical gap between scans", _fmt_td(data.median_scan_gap)],
        ["Opportunities found", str(len(data.arbs))],
        ["Valid / suspicious", f"{len(data.valid)} / {len(data.suspicious)}"],
        ["Seen in one scan only", f"{once} ({once / len(data.arbs):.0%})" if data.arbs else "-"],
        ["Average / median lifetime", f"{_fmt_td(sum(lifetimes, timedelta()) / len(lifetimes))} / "
                                      f"{_fmt_td(statistics.median(lifetimes))}" if lifetimes else "-"],
        ["Average / median scans seen", f"{statistics.mean(scans_seen):.1f} / {statistics.median(scans_seen):g}"
                                        if scans_seen else "-"],
        ["Median profit (valid)", f"{statistics.median(a.max_profit_pct for a in data.valid):.2f}%"
                                  if data.valid else "-"],
    ])
    L += ["", "> **Lifetime resolution.** Lifetime is `last_seen - first_seen`, so it can only be measured "
          "in steps of the scan interval. An opportunity seen in one scan has lifetime 0 whatever its real "
          "duration; real arbitrage often lasts minutes, far less than the gap between scans.", ""]

    L += ["## Theoretical profit", ""]
    L += _table(["Estimate", "Opportunities", f"Profit at flat {stake:,.0f}"], [
        ["Paper (every opportunity, profit at first sighting)", str(len(data.arbs)), f"{paper:,.2f}"],
        ["Realistic (no suspicious, seen in 2+ scans)", str(len(data.realistic)), f"{realistic:,.2f}"],
    ])
    L += ["", "Even the realistic figure is an upper bound: it ignores bookmaker stake limits, odds moving "
          "before both legs are placed, voided bets and account restrictions.", ""]

    if charts:
        L += ["## Charts", ""]
        for t, rel in charts:
            L += [f"![{t}]({rel})", ""]

    if data.arbs:
        L += ["## Bookmakers in opportunities", "",
              "How often each bookmaker supplies a leg. A book that shows up often is slow to move its prices.", ""]
        counts_all = Counter(b for a in data.arbs for b in a.bookmakers)
        counts_valid = Counter(b for a in data.valid for b in a.bookmakers)
        L += _table(["Bookmaker", "All", "Valid"],
                    [[b, str(n), str(counts_valid.get(b, 0))] for b, n in counts_all.most_common(20)])
        L += [""]
        for heading, key in (("sport", lambda a: a.sport), ("league", lambda a: a.league),
                             ("market", lambda a: market_label(a.market, None))):
            L += [f"## By {heading}", ""]
            L += _table([heading.capitalize(), "All", "Valid", "Avg max profit (valid)"], _breakdown(data.arbs, key))
            L += [""]

        L += ["## Top opportunities (valid)", ""]
        top = sorted(data.valid, key=lambda a: -a.max_profit_pct)[:15]
        L += _table(["First seen (Israel)", "Match", "League", "Market", "Max profit", "Scans", "Bookmakers"], [
            [to_local(a.first_seen).strftime("%d %b %H:%M"), a.match, a.league, market_label(a.market, a.line),
             f"{a.max_profit_pct:.2f}%", str(a.scans_seen), ", ".join(a.bookmakers)] for a in top
        ] or [["-"] * 7])
        L += [""]
    else:
        L += ["No opportunities were recorded in this period.", ""]

    L += ["## Quota this month", ""]
    L += _table(["Provider", "Budget", "Used (counted here)", "Provider says left", "Reserve", "Resets (UTC)"], [
        [p.provider, str(p.monthly_budget), str(p.used_this_period),
         "?" if p.provider_remaining is None else str(p.provider_remaining), str(p.reserve),
         f"{p.next_reset:%Y-%m-%d}"] for p in data.quota
    ])
    L += [""]

    path = out_dir / f"report-{prefix}.md"
    path.write_text("\n".join(L), encoding="utf-8")
    return path


def generate(db: Database, settings: Settings, days: int, now: datetime, out_dir: Path | None = None,
             mock: bool = False) -> Path:
    data = gather(db, settings, days, now, mock=mock)
    return write_report(data, settings, out_dir or settings.report.output_dir, mock=mock)
