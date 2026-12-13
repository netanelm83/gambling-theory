from __future__ import annotations

from datetime import timedelta

import pytest
from typer.testing import CliRunner

from arbscanner import scanner
from arbscanner.cli import app
from arbscanner.config import Secrets
from arbscanner.providers.mock import oddspapi_mock
from arbscanner.providers.oddspapi import OddsPapiProvider
from arbscanner.storage import Database

from .conftest import FIXTURES, ROOT
from .helpers import NOW


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "s.db")
    yield d
    d.close()


def mock_provider(settings, tmp_path, now=NOW):
    server = oddspapi_mock(FIXTURES, now=lambda: now)
    return OddsPapiProvider(settings.providers.oddspapi, "k", transport=server.transport(),
                            sleep=lambda s: None, markets_cache_path=tmp_path / "m.json")


def test_scan_provider_records_everything(repo_settings, db, tmp_path):
    s = scanner.scan_provider("oddspapi", mock_provider(repo_settings, tmp_path), repo_settings, db, NOW, mock=True)
    assert s.status == "ok"
    assert s.requests_used == 6 and s.events == 4 and len(s.opportunities) == 3
    assert len(s.lifecycle.new) == 3
    scan = db.conn.execute("SELECT * FROM scans").fetchone()
    assert (scan["status"], scan["requests_used"], scan["arbs_found"], scan["mock"]) == ("ok", 6, 3, 1)
    assert scan["quota_remaining"] == 210  # re-read from /account after the scan
    assert db.conn.execute("SELECT COUNT(*) n FROM scan_events").fetchone()["n"] == 4
    assert db.conn.execute("SELECT COUNT(*) n FROM odds_snapshots").fetchone()["n"] == 0


def test_snapshots_when_enabled(repo_settings, db, tmp_path):
    repo_settings.storage.store_odds_snapshots = True
    s = scanner.scan_provider("oddspapi", mock_provider(repo_settings, tmp_path), repo_settings, db, NOW, mock=True)
    assert db.conn.execute("SELECT COUNT(*) n FROM odds_snapshots").fetchone()["n"] == s.quotes


def test_scan_skipped_when_budget_is_spent(repo_settings, db, tmp_path):
    rec = db.start_scan("oddspapi", NOW - timedelta(hours=1), mock=True)
    db.finish_scan(rec.id, NOW, "ok", requests_used=230)  # 20 left, reserve is 25
    s = scanner.scan_provider("oddspapi", mock_provider(repo_settings, tmp_path), repo_settings, db, NOW, mock=True)
    assert s.status == "skipped" and s.requests_used == 0
    assert "budget does not allow" in s.warnings[0]
    last = db.conn.execute("SELECT status FROM scans ORDER BY id DESC").fetchone()
    assert last["status"] == "skipped"


def test_scan_skipped_when_allowance_too_small_for_setup(repo_settings, db, tmp_path):
    rec = db.start_scan("oddspapi", NOW - timedelta(hours=1), mock=True)
    db.finish_scan(rec.id, NOW, "ok", requests_used=200)  # allowance 1: less than discovery needs
    s = scanner.scan_provider("oddspapi", mock_provider(repo_settings, tmp_path), repo_settings, db, NOW, mock=True)
    assert s.status == "skipped" and s.requests_used == 0
    assert "too small" in s.warnings[0]


def test_missing_key_is_a_config_error(repo_settings):
    with pytest.raises(scanner.ConfigError):
        scanner.build_provider("oddspapi", repo_settings, Secrets(), mock=False)


def test_cli_mock_scan_quota_and_list_open(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for var in ("ODDSPAPI_KEY", "THE_ODDS_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
        monkeypatch.delenv(var, raising=False)
    runner = CliRunner()
    cfg = ["--config", str(ROOT / "config.yaml"), "--log-level", "WARNING"]

    r = runner.invoke(app, [*cfg, "scan", "--mock", "--provider", "oddspapi"])
    assert r.exit_code == 0, r.output
    assert "arbs: 3" in r.output and "5.39%" in r.output and "SUSPICIOUS" in r.output
    assert (tmp_path / "data" / "mock" / "arbs.db").exists()

    r = runner.invoke(app, [*cfg, "list-open", "--mock"])
    assert r.exit_code == 0 and "Arsenal FC vs Chelsea FC" in r.output

    r = runner.invoke(app, [*cfg, "quota", "--mock", "--provider", "oddspapi"])
    assert r.exit_code == 0 and "next scan may spend" in r.output

    r = runner.invoke(app, [*cfg, "scan", "--provider", "oddspapi"])  # live without a key
    assert r.exit_code == 1
