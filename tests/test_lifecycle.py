from __future__ import annotations

import json
from datetime import timedelta

import pytest

from arbscanner import engine
from arbscanner.config import EngineSettings
from arbscanner.lifecycle import apply_scan
from arbscanner.models import Market, Outcome
from arbscanner.storage import Database

from .helpers import NOW, make_event, q

H, D, A = Outcome.HOME, Outcome.DRAW, Outcome.AWAY
OV, UN = Outcome.OVER, Outcome.UNDER
S = EngineSettings(min_profit_pct=0.0, max_quote_age_minutes=10_000)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "t.db")
    yield d
    d.close()


def arb_1x2(ev, home=3.5, draw=3.8, away=2.5):
    [opp] = engine.find_arbitrage([q(ev, H, home, "a"), q(ev, D, draw, "b"), q(ev, A, away, "c")], S, NOW)
    return opp


def arb_totals(ev, line=2.5, over=2.1, under=2.1):
    quotes = [q(ev, OV, over, "a", Market.TOTALS, line), q(ev, UN, under, "b", Market.TOTALS, line)]
    [opp] = engine.find_arbitrage(quotes, S, NOW)
    return opp


def scan(db, events, opps, at):
    rec = db.start_scan("test", at, mock=False)
    res = apply_scan(db, rec.id, "test", at, events, opps)
    db.finish_scan(rec.id, at, "ok")
    return res


def arbs(db):
    return db.conn.execute("SELECT * FROM arbs ORDER BY id").fetchall()


def test_migrations_are_idempotent(tmp_path):
    path = tmp_path / "m.db"
    Database(path).close()
    d = Database(path)
    assert d.schema_version() == 1
    d.close()


def test_new_then_seen_again_then_closed(db):
    ev = make_event(start=NOW + timedelta(hours=5))
    t0, t1, t2 = NOW, NOW + timedelta(hours=1), NOW + timedelta(hours=2)

    r0 = scan(db, [ev], [arb_1x2(ev)], t0)
    assert len(r0.new) == 1 and r0.updated == []
    [row] = arbs(db)
    assert row["scans_seen"] == 1 and row["closed_at"] is None
    assert row["first_seen"] == row["last_seen"]

    r1 = scan(db, [ev], [arb_1x2(ev, home=3.7)], t1)  # bigger profit now
    assert r1.new == [] and len(r1.updated) == 1
    [row] = arbs(db)
    assert row["scans_seen"] == 2
    assert row["max_profit_pct"] > row["first_profit_pct"]
    assert row["last_profit_pct"] == row["max_profit_pct"]
    assert json.loads(row["current_legs"])[0]["odds"] == 3.7

    r2 = scan(db, [ev], [], t2)  # covered, not found -> closed
    assert r2.closed_not_found == [row["id"]]
    [row] = arbs(db)
    assert row["closed_at"] is not None and row["close_reason"] == "not_found"
    assert row["last_seen"] < row["closed_at"]

    obs = db.conn.execute("SELECT COUNT(*) AS n FROM arb_observations").fetchone()["n"]
    assert obs == 2


def test_not_closed_when_event_not_covered(db):
    ev, other = make_event("e1"), make_event("e2")
    scan(db, [ev], [arb_1x2(ev)], NOW)
    r = scan(db, [other], [], NOW + timedelta(hours=1))  # scan did not look at e1
    assert r.closed_not_found == []
    assert arbs(db)[0]["closed_at"] is None


def test_closed_when_event_started(db):
    ev = make_event(start=NOW + timedelta(minutes=30))
    scan(db, [ev], [arb_1x2(ev)], NOW)
    r = scan(db, [], [], NOW + timedelta(hours=1))
    assert len(r.closed_started) == 1
    row = arbs(db)[0]
    assert row["close_reason"] == "event_started"
    assert row["closed_at"] == "2026-12-12T12:30:00.000000Z"  # kickoff, not scan time


def test_reopens_as_new_row_after_close(db):
    ev = make_event(start=NOW + timedelta(hours=5))
    scan(db, [ev], [arb_1x2(ev)], NOW)
    scan(db, [ev], [], NOW + timedelta(hours=1))
    r = scan(db, [ev], [arb_1x2(ev)], NOW + timedelta(hours=2))
    assert len(r.new) == 1
    rows = arbs(db)
    assert len(rows) == 2 and rows[0]["closed_at"] and rows[1]["closed_at"] is None


def test_identity_is_event_market_line(db):
    ev = make_event(start=NOW + timedelta(hours=5))
    scan(db, [ev], [arb_1x2(ev), arb_totals(ev, 2.5), arb_totals(ev, 3.5)], NOW)
    assert len(arbs(db)) == 3
    r = scan(db, [ev], [arb_totals(ev, 2.5)], NOW + timedelta(hours=1))
    assert len(r.updated) == 1 and len(r.closed_not_found) == 2


def test_suspicious_flags(db):
    ev = make_event(start=NOW + timedelta(hours=5))
    scan(db, [ev], [arb_totals(ev, over=2.5, under=2.5)], NOW)  # 25 % -> suspicious
    scan(db, [ev], [arb_totals(ev, over=2.1, under=2.1)], NOW + timedelta(hours=1))
    row = arbs(db)[0]
    assert row["suspicious"] == 0 and row["ever_suspicious"] == 1


def test_fixture_cache_roundtrip(db):
    evs = [make_event("e1"), make_event("e2")]
    db.save_fixtures("test", evs, NOW)
    assert db.load_fixtures("test", timedelta(hours=1), NOW + timedelta(minutes=30)) == evs
    assert db.load_fixtures("test", timedelta(hours=1), NOW + timedelta(hours=2)) is None
    assert db.load_fixtures("other", timedelta(hours=1), NOW) is None


def test_requests_used_since_keeps_mock_apart(db):
    for mock, used in [(False, 5), (True, 7), (False, 3)]:
        rec = db.start_scan("test", NOW, mock=mock)
        db.finish_scan(rec.id, NOW, "ok", requests_used=used)
    assert db.requests_used_since("test", NOW - timedelta(days=1)) == 8
    assert db.requests_used_since("test", NOW - timedelta(days=1), mock=True) == 7
    assert db.requests_used_since("test", NOW + timedelta(days=1)) == 0


def test_snapshots(db):
    ev = make_event()
    eid = db.upsert_event(ev, NOW)
    rec = db.start_scan("test", NOW, mock=False)
    n = db.save_snapshots(rec.id, [q(ev, H, 2.0, "a"), q(ev, A, 3.0, "b")], {ev.key: eid})
    assert n == 2
