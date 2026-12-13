from pathlib import Path

from arbscanner.config import load_settings

ROOT = Path(__file__).resolve().parent.parent


def test_repo_config_loads():
    s = load_settings(ROOT / "config.yaml")
    assert s.providers.oddspapi.strategy == "per_fixture"
    assert s.providers.oddspapi.leagues[0].tournament_id == 17
    assert s.engine.commissions["betfair-ex"] == 0.05
    assert s.quota.providers["oddspapi"].monthly_budget == 250
    assert s.providers.theoddsapi.cost_per_call == 4


def test_missing_config_gives_defaults(tmp_path):
    s = load_settings(tmp_path / "nope.yaml")
    assert s.engine.max_quote_age_minutes == 10
