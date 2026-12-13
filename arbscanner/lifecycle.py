"""Opportunity lifecycle across scans.

An opportunity is identified by event + market + line.

* first detected                         -> new ``arbs`` row with ``first_seen``
* seen again                             -> ``last_seen``, ``scans_seen``, ``max_profit_pct``,
                                            current legs updated; every sighting also goes to
                                            ``arb_observations``
* not found in a scan that covered its event -> ``closed_at`` = that scan's time
* its event kicked off (pre-match only)  -> ``closed_at`` = kickoff time

``lifetime = last_seen - first_seen``. Its resolution is limited by how often we scan: an
opportunity seen in a single scan has lifetime 0, whatever its real duration was.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from .models import Event, Opportunity
from .storage import Database, legs_json, line_key
from .timeutil import to_iso


@dataclass
class LifecycleResult:
    #: (arb id, opportunity) for opportunities seen for the first time.
    new: list[tuple[int, Opportunity]] = field(default_factory=list)
    #: (arb id, opportunity) for opportunities that were already open.
    updated: list[tuple[int, Opportunity]] = field(default_factory=list)
    closed_not_found: list[int] = field(default_factory=list)
    closed_started: list[int] = field(default_factory=list)
    #: provider event key -> events.id, for every event touched by the scan.
    event_ids: dict[tuple[str, str], int] = field(default_factory=dict)

    @property
    def open_now(self) -> list[tuple[int, Opportunity]]:
        return self.new + self.updated


def apply_scan(
    db: Database,
    scan_id: int,
    provider: str,
    now: datetime,
    covered_events: list[Event],
    opportunities: list[Opportunity],
) -> LifecycleResult:
    res = LifecycleResult()
    conn = db.conn

    for ev in [*covered_events, *(o.event for o in opportunities)]:
        if ev.key not in res.event_ids:
            res.event_ids[ev.key] = db.upsert_event(ev, now)

    covered_ids = {res.event_ids[e.key] for e in covered_events}
    now_s = to_iso(now)
    seen_arb_ids: set[int] = set()

    with conn:
        conn.executemany(
            "INSERT OR IGNORE INTO scan_events (scan_id, event_id) VALUES (?, ?)",
            [(scan_id, eid) for eid in covered_ids],
        )

        for opp in opportunities:
            event_id = res.event_ids[opp.event.key]
            lk = line_key(opp.line)
            legs = legs_json(opp)
            books = ",".join(opp.bookmakers)
            row = conn.execute(
                "SELECT * FROM arbs WHERE event_id = ? AND market = ? AND line_key = ? AND closed_at IS NULL",
                (event_id, opp.market.value, lk),
            ).fetchone()
            if row is None:
                cur = conn.execute(
                    """INSERT INTO arbs (event_id, market, line, line_key, first_seen, last_seen, scans_seen,
                           first_profit_pct, max_profit_pct, last_profit_pct, suspicious, ever_suspicious,
                           current_legs, bookmakers)
                       VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?)""",
                    (event_id, opp.market.value, opp.line, lk, now_s, now_s, opp.profit_pct,
                     opp.profit_pct, opp.profit_pct, int(opp.suspicious), int(opp.suspicious), legs, books),
                )
                arb_id = cur.lastrowid
                res.new.append((arb_id, opp))
            else:
                arb_id = row["id"]
                conn.execute(
                    """UPDATE arbs SET last_seen = ?, scans_seen = scans_seen + 1,
                           max_profit_pct = MAX(max_profit_pct, ?), last_profit_pct = ?,
                           suspicious = ?, ever_suspicious = MAX(ever_suspicious, ?),
                           current_legs = ?, bookmakers = ?
                       WHERE id = ?""",
                    (now_s, opp.profit_pct, opp.profit_pct, int(opp.suspicious), int(opp.suspicious),
                     legs, books, arb_id),
                )
                res.updated.append((arb_id, opp))
            seen_arb_ids.add(arb_id)
            conn.execute(
                """INSERT INTO arb_observations (arb_id, scan_id, observed_at, profit_pct, rounded_profit_pct,
                       implied_sum, suspicious, legs) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (arb_id, scan_id, now_s, opp.profit_pct, opp.rounded_profit_pct, opp.implied_sum,
                 int(opp.suspicious), legs),
            )

        # Open opportunities of this provider: close what this scan should have seen but didn't,
        # and anything whose event has kicked off.
        for row in conn.execute(
            """SELECT a.id, a.event_id, e.start_time_utc FROM arbs a JOIN events e ON e.id = a.event_id
               WHERE a.closed_at IS NULL AND e.provider = ?""",
            (provider,),
        ).fetchall():
            if row["id"] in seen_arb_ids:
                continue
            if row["start_time_utc"] <= now_s:
                conn.execute(
                    "UPDATE arbs SET closed_at = ?, close_reason = 'event_started' WHERE id = ?",
                    (row["start_time_utc"], row["id"]),
                )
                res.closed_started.append(row["id"])
            elif row["event_id"] in covered_ids:
                conn.execute(
                    "UPDATE arbs SET closed_at = ?, close_reason = 'not_found' WHERE id = ?",
                    (now_s, row["id"]),
                )
                res.closed_not_found.append(row["id"])

    return res
