"""SQLite storage (plain ``sqlite3``) with numbered SQL migrations in ``arbscanner/migrations``."""

from __future__ import annotations

import json
import logging
import re
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from importlib import resources
from pathlib import Path

from .models import Event, OddsQuote, Opportunity
from .timeutil import parse_iso, to_iso

log = logging.getLogger(__name__)

MIGRATION_RE = re.compile(r"^(\d{4})_.+\.sql$")


def line_key(line: float | None) -> str:
    return "" if line is None else f"{line:g}"


def legs_json(opp: Opportunity) -> str:
    return json.dumps(
        [
            {
                "outcome": leg.outcome.value,
                "bookmaker": leg.bookmaker,
                "odds": leg.decimal_odds,
                "effective_odds": round(leg.effective_odds, 6),
                "stake": round(leg.stake, 2),
                "rounded_stake": leg.rounded_stake,
                "last_update_utc": to_iso(leg.last_update_utc),
            }
            for leg in opp.legs
        ]
    )


@dataclass
class ScanRecord:
    id: int
    provider: str
    started_at: datetime


class Database:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.migrate()

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "Database":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --------------------------------------------------------------- migrations

    def schema_version(self) -> int:
        self.conn.execute("CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)")
        row = self.conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
        return row["v"] or 0

    def migrate(self) -> None:
        current = self.schema_version()
        files = sorted(
            (int(m.group(1)), f)
            for f in resources.files("arbscanner.migrations").iterdir()
            if (m := MIGRATION_RE.match(f.name))
        )
        for version, f in files:
            if version <= current:
                continue
            log.info("applying migration", extra={"version": version, "file": f.name})
            with self.conn:
                self.conn.executescript(f.read_text(encoding="utf-8"))
                self.conn.execute("INSERT INTO schema_version (version) VALUES (?)", (version,))

    # -------------------------------------------------------------------- scans

    def start_scan(self, provider: str, now: datetime, mock: bool, budget: int | None = None) -> ScanRecord:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO scans (provider, started_at, mock, budget) VALUES (?, ?, ?, ?)",
                (provider, to_iso(now), int(mock), budget),
            )
        return ScanRecord(id=cur.lastrowid, provider=provider, started_at=now)

    def finish_scan(
        self,
        scan_id: int,
        now: datetime,
        status: str,
        requests_used: int = 0,
        quota_remaining: int | None = None,
        events_count: int = 0,
        quotes_count: int = 0,
        arbs_found: int = 0,
        notes: str | None = None,
    ) -> None:
        with self.conn:
            self.conn.execute(
                """UPDATE scans SET finished_at = ?, status = ?, requests_used = ?, quota_remaining = ?,
                       events_count = ?, quotes_count = ?, arbs_found = ?, notes = ?
                   WHERE id = ?""",
                (to_iso(now), status, requests_used, quota_remaining, events_count, quotes_count,
                 arbs_found, notes, scan_id),
            )

    def requests_used_since(self, provider: str, since: datetime, mock: bool = False) -> int:
        """Quota requests counted locally since ``since``. Mock and live scans are kept apart."""
        sql = """SELECT COALESCE(SUM(requests_used), 0) AS n FROM scans
                 WHERE provider = ? AND started_at >= ? AND mock = ?"""
        return self.conn.execute(sql, (provider, to_iso(since), int(mock))).fetchone()["n"]

    def last_quota_remaining(self, provider: str, since: datetime) -> int | None:
        row = self.conn.execute(
            """SELECT quota_remaining FROM scans WHERE provider = ? AND mock = 0 AND started_at >= ?
               AND quota_remaining IS NOT NULL ORDER BY started_at DESC LIMIT 1""",
            (provider, to_iso(since)),
        ).fetchone()
        return row["quota_remaining"] if row else None

    # ------------------------------------------------------------------- events

    def upsert_event(self, event: Event, now: datetime) -> int:
        with self.conn:
            self.conn.execute(
                """INSERT INTO events (provider, provider_event_id, sport, league, home, away,
                                       start_time_utc, first_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT (provider, provider_event_id) DO UPDATE SET
                       sport = excluded.sport, league = excluded.league, home = excluded.home,
                       away = excluded.away, start_time_utc = excluded.start_time_utc,
                       updated_at = excluded.updated_at""",
                (event.provider, event.provider_event_id, event.sport, event.league, event.home,
                 event.away, to_iso(event.start_time_utc), to_iso(now), to_iso(now)),
            )
        row = self.conn.execute(
            "SELECT id FROM events WHERE provider = ? AND provider_event_id = ?", event.key
        ).fetchone()
        return row["id"]

    @staticmethod
    def row_to_event(row: sqlite3.Row) -> Event:
        return Event(
            provider=row["provider"],
            provider_event_id=row["provider_event_id"],
            sport=row["sport"],
            league=row["league"],
            home=row["home"],
            away=row["away"],
            start_time_utc=parse_iso(row["start_time_utc"]),
        )

    # ---------------------------------------------- FixtureCache implementation

    def load_fixtures(self, provider: str, max_age: timedelta, now: datetime) -> list[Event] | None:
        row = self.conn.execute(
            "SELECT saved_at, event_ids FROM fixture_cache WHERE provider = ?", (provider,)
        ).fetchone()
        if row is None or now - parse_iso(row["saved_at"]) > max_age:
            return None
        ids = json.loads(row["event_ids"])
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        rows = self.conn.execute(f"SELECT * FROM events WHERE id IN ({marks})", ids).fetchall()
        return [self.row_to_event(r) for r in rows]

    def save_fixtures(self, provider: str, events: list[Event], now: datetime) -> None:
        ids = [self.upsert_event(e, now) for e in events]
        with self.conn:
            self.conn.execute(
                """INSERT INTO fixture_cache (provider, saved_at, event_ids) VALUES (?, ?, ?)
                   ON CONFLICT (provider) DO UPDATE SET saved_at = excluded.saved_at,
                                                        event_ids = excluded.event_ids""",
                (provider, to_iso(now), json.dumps(ids)),
            )

    # ---------------------------------------------------------------- snapshots

    def save_snapshots(self, scan_id: int, quotes: Iterable[OddsQuote], event_ids: dict) -> int:
        rows = [
            (scan_id, event_ids[q.event.key], q.market.value, q.line, q.outcome.value, q.bookmaker,
             q.decimal_odds, to_iso(q.last_update_utc), to_iso(q.source_changed_at))
            for q in quotes
            if q.event.key in event_ids
        ]
        with self.conn:
            self.conn.executemany(
                """INSERT INTO odds_snapshots (scan_id, event_id, market, line, outcome, bookmaker,
                       decimal_odds, last_update_utc, source_changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                rows,
            )
        return len(rows)

    # --------------------------------------------------------------------- arbs

    def open_arbs(self, provider: str | None = None) -> list[sqlite3.Row]:
        sql = """SELECT a.*, e.provider, e.provider_event_id, e.sport, e.league, e.home, e.away,
                        e.start_time_utc
                 FROM arbs a JOIN events e ON e.id = a.event_id
                 WHERE a.closed_at IS NULL"""
        params: tuple = ()
        if provider:
            sql += " AND e.provider = ?"
            params = (provider,)
        return self.conn.execute(sql + " ORDER BY a.last_profit_pct DESC", params).fetchall()

    def mark_alerted(self, arb_id: int, now: datetime) -> None:
        with self.conn:
            self.conn.execute("UPDATE arbs SET alerted_at = ? WHERE id = ?", (to_iso(now), arb_id))
