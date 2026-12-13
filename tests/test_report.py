from __future__ import annotations

from datetime import timedelta

import pytest

from arbscanner import engine, report
from arbscanner.config import EngineSettings
from arbscanner.lifecycle import apply_scan
from arbscanner.models import Market, Outcome
from arbscanner.storage import Database

from .helpers import NOW, make_event, q

OV, UN = Outcome.OVER, Outcome.UNDER
S = EngineSettings(min_profit_pct=0.0, max_quote_age_minutes=100_000)


def totals_arb(ev, odds, books=("a", "b")):
    quotes = [q(ev, OV, odds, books[0], Market.TOTALS, 2.5), q(ev, UN, odds, books[1], Market.TOTALS, 2.5)]
    return engine.find_arbitrage(quotes, S, NOW)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "r.db")
    e1 = make_event("e1", start=NOW + timedelta(days=3))
    e2 = make_event("e2", start=NOW + timedelta(days=3))
    e3 = make_event("e3", start=NOW + timedelta(days=3))
    plan = [
        (NOW - timedelta(hours=10), [e1, e2, e3], totals_arb(e1, 2.04) + totals_arb(e2, 2.2, ("x", "b"))),
        (NOW - timedelta(hours=5), [e1, e2, e3], totals_arb(e1, 2.04) + totals_arb(e3, 2.02)),
        (NOW - timedelta(hours=1), [e1, e2, e3], []),
    ]
    for t, evs, opps in plan:
        rec = d.start_scan("oddspapi", t, mock=False)
        apply_scan(d, rec.id, "oddspapi", t, evs, opps)
        d.finish_scan(rec.id, t, "ok", requests_used=4, quota_remaining=150)
    yield d
    d.close()


def test_gather_numbers(db, repo_settings):
    data = report.gather(db, repo_settings, 30, NOW)
    assert len(data.arbs) == 3
    assert [a.match for a in data.suspicious] == ["Home FC vs Away FC"]  # e2 at 10 % is suspicious
    assert len(data.valid) == 2
    [lived] = [a for a in data.arbs if a.scans_seen == 2]
    assert lived.lifetime == timedelta(hours=5)
    assert len(data.realistic) == 1
    assert data.scans == 3 and data.median_scan_gap == timedelta(hours=4.5)
    assert data.quota_used_month["oddspapi"] == 12


def test_write_report_files(db, repo_settings, tmp_path):
    out = tmp_path / "reports"
    path = report.generate(db, repo_settings, 30, NOW, out_dir=out)
    assert path.name == "report-2026-12-12.md"
    text = path.read_text()
    assert "Lifetime resolution" in text
    assert "Realistic (no suspicious, seen in 2+ scans) | 1 | 20.00" in text  # 2.04 both sides -> 2 % of 1000
    assert "## By league" in text and "## Quota this month" in text
    pngs = sorted(p.name for p in (out / "img").glob("*.png"))
    assert len(pngs) == 5
    for name in pngs:
        assert f"img/{name}" in text
        assert (out / "img" / name).stat().st_size > 5000


def test_empty_report(tmp_path, repo_settings):
    with Database(tmp_path / "empty.db") as d:
        path = report.generate(d, repo_settings, 7, NOW, out_dir=tmp_path / "out")
    text = path.read_text()
    assert "No opportunities were recorded" in text
    assert not list((tmp_path / "out" / "img").glob("*.png"))
