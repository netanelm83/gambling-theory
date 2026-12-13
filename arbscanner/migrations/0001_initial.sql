-- Initial schema. All times are ISO 8601 UTC strings ("2026-12-13T18:00:00.000000Z"),
-- so string comparison is time comparison.

CREATE TABLE scans (
    id              INTEGER PRIMARY KEY,
    provider        TEXT    NOT NULL,
    started_at      TEXT    NOT NULL,
    finished_at     TEXT,
    mock            INTEGER NOT NULL DEFAULT 0,
    status          TEXT    NOT NULL DEFAULT 'running',  -- running | ok | skipped | error
    requests_used   INTEGER NOT NULL DEFAULT 0,
    quota_remaining INTEGER,
    budget          INTEGER,
    events_count    INTEGER NOT NULL DEFAULT 0,
    quotes_count    INTEGER NOT NULL DEFAULT 0,
    arbs_found      INTEGER NOT NULL DEFAULT 0,
    notes           TEXT
);
CREATE INDEX scans_provider_time ON scans(provider, started_at);

CREATE TABLE events (
    id                INTEGER PRIMARY KEY,
    provider          TEXT NOT NULL,
    provider_event_id TEXT NOT NULL,
    sport             TEXT NOT NULL,
    league            TEXT NOT NULL,
    home              TEXT NOT NULL,
    away              TEXT NOT NULL,
    start_time_utc    TEXT NOT NULL,
    first_seen_at     TEXT NOT NULL,
    updated_at        TEXT NOT NULL,
    UNIQUE (provider, provider_event_id)
);

-- The fixture list a provider discovered last, reused until it is older than the cache TTL.
CREATE TABLE fixture_cache (
    provider  TEXT PRIMARY KEY,
    saved_at  TEXT NOT NULL,
    event_ids TEXT NOT NULL  -- JSON array of events.id
);

-- Which events a scan fetched completely. Needed to close opportunities correctly.
CREATE TABLE scan_events (
    scan_id  INTEGER NOT NULL REFERENCES scans(id),
    event_id INTEGER NOT NULL REFERENCES events(id),
    PRIMARY KEY (scan_id, event_id)
);

-- Optional (storage.store_odds_snapshots): every usable quote of every scan.
CREATE TABLE odds_snapshots (
    id                INTEGER PRIMARY KEY,
    scan_id           INTEGER NOT NULL REFERENCES scans(id),
    event_id          INTEGER NOT NULL REFERENCES events(id),
    market            TEXT    NOT NULL,
    line              REAL,
    outcome           TEXT    NOT NULL,
    bookmaker         TEXT    NOT NULL,
    decimal_odds      REAL    NOT NULL,
    last_update_utc   TEXT    NOT NULL,
    source_changed_at TEXT
);
CREATE INDEX odds_snapshots_scan ON odds_snapshots(scan_id);

-- One row per opportunity lifetime, identified by event + market + line.
CREATE TABLE arbs (
    id               INTEGER PRIMARY KEY,
    event_id         INTEGER NOT NULL REFERENCES events(id),
    market           TEXT    NOT NULL,
    line             REAL,
    line_key         TEXT    NOT NULL,  -- '' for h2h; lets the unique index below work
    first_seen       TEXT    NOT NULL,
    last_seen        TEXT    NOT NULL,
    closed_at        TEXT,
    close_reason     TEXT,              -- not_found | event_started
    scans_seen       INTEGER NOT NULL DEFAULT 1,
    first_profit_pct REAL    NOT NULL,
    max_profit_pct   REAL    NOT NULL,
    last_profit_pct  REAL    NOT NULL,
    suspicious       INTEGER NOT NULL,  -- classification at the last sighting
    ever_suspicious  INTEGER NOT NULL,
    current_legs     TEXT    NOT NULL,  -- JSON: outcome, bookmaker, odds, effective odds, stakes
    bookmakers       TEXT    NOT NULL,  -- comma-separated, for reporting
    alerted_at       TEXT
);
CREATE UNIQUE INDEX arbs_one_open ON arbs(event_id, market, line_key) WHERE closed_at IS NULL;
CREATE INDEX arbs_first_seen ON arbs(first_seen);

-- Every sighting of every opportunity.
CREATE TABLE arb_observations (
    id                 INTEGER PRIMARY KEY,
    arb_id             INTEGER NOT NULL REFERENCES arbs(id),
    scan_id            INTEGER NOT NULL REFERENCES scans(id),
    observed_at        TEXT    NOT NULL,
    profit_pct         REAL    NOT NULL,
    rounded_profit_pct REAL    NOT NULL,
    implied_sum        REAL    NOT NULL,
    suspicious         INTEGER NOT NULL,
    legs               TEXT    NOT NULL
);
CREATE INDEX arb_observations_arb ON arb_observations(arb_id);
