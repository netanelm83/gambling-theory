from __future__ import annotations

import json
from datetime import timedelta

import httpx
import pytest

from arbscanner import engine
from arbscanner.alerts import TelegramSender, format_message, make_alert_hook, send_alerts
from arbscanner.config import EngineSettings, Secrets
from arbscanner.lifecycle import apply_scan
from arbscanner.models import Market, Outcome
from arbscanner.storage import Database

from .helpers import NOW, make_event, q

H, D, A = Outcome.HOME, Outcome.DRAW, Outcome.AWAY
OV, UN = Outcome.OVER, Outcome.UNDER
S = EngineSettings(min_profit_pct=0.0, max_quote_age_minutes=100_000)


def opps_for(ev, over, under):
    quotes = [q(ev, OV, over, "bet365", Market.TOTALS, 2.5), q(ev, UN, under, "unibet", Market.TOTALS, 2.5)]
    return engine.find_arbitrage(quotes, S, NOW)


@pytest.fixture
def db(tmp_path):
    d = Database(tmp_path / "a.db")
    yield d
    d.close()


class FakeTelegram:
    def __init__(self, status=200):
        self.sent = []
        self.status = status

    def transport(self):
        def handler(request):
            self.sent.append((request.url.path, json.loads(request.content)))
            return httpx.Response(self.status, json={"ok": self.status == 200})
        return httpx.MockTransport(handler)


def test_message_content():
    ev = make_event()
    [opp] = engine.find_arbitrage([q(ev, H, 3.5, "bet365"), q(ev, D, 3.8, "unibet"), q(ev, A, 2.5, "1xbet")], S, NOW)
    text = format_message(opp, 1000)
    assert "Arbitrage 5.39%" in text
    assert "Home FC vs Away FC" in text
    assert "Sat 12 Dec 2026 17:00 (Israel)" in text  # 15:00 UTC kickoff -> 17:00 Israel (winter)
    assert "Market: 1X2" in text
    assert "<b>bet365</b> @ 3.5 → stake 301.11" in text
    assert "every outcome returns 1,053.88" in text


def test_alert_once_per_open_opportunity(db, repo_settings):
    repo_settings.alerts.telegram_enabled = True
    repo_settings.alerts.alert_min_profit_pct = 1.0
    tg = FakeTelegram()
    hook = make_alert_hook(repo_settings, Secrets(telegram_bot_token="T0K", telegram_chat_id="42"),
                           transport=tg.transport())
    e1, e2, e3 = (make_event(f"e{i}", start=NOW + timedelta(hours=5)) for i in (1, 2, 3))

    def run(at, opps, events=(e1, e2, e3)):
        rec = db.start_scan("test", at, mock=False)
        lc = apply_scan(db, rec.id, "test", at, list(events), opps)
        return hook(db, lc, at)

    # e1: 3 % valid -> alert; e2: 0.5 % below threshold; e3: 25 % suspicious
    first = opps_for(e1, 2.06, 2.06) + opps_for(e2, 2.01, 2.01) + opps_for(e3, 2.5, 2.5)
    assert run(NOW, first) == 1
    assert len(tg.sent) == 1
    path, body = tg.sent[0]
    assert path == "/botT0K/sendMessage" and body["chat_id"] == "42" and body["parse_mode"] == "HTML"

    assert run(NOW + timedelta(hours=1), opps_for(e1, 2.07, 2.07)) == 0  # still open: no second alert
    assert run(NOW + timedelta(hours=2), opps_for(e2, 2.05, 2.05)) == 1  # e2 now above threshold
    assert run(NOW + timedelta(hours=3), []) == 0                        # all closed
    assert run(NOW + timedelta(hours=4), opps_for(e1, 2.06, 2.06)) == 1  # reopened: new opportunity
    assert len(tg.sent) == 3


def test_failed_send_is_retried_next_scan(db, repo_settings):
    repo_settings.alerts.alert_min_profit_pct = 1.0
    ev = make_event(start=NOW + timedelta(hours=5))
    rec = db.start_scan("test", NOW, mock=False)
    lc = apply_scan(db, rec.id, "test", NOW, [ev], opps_for(ev, 2.06, 2.06))
    bad = TelegramSender("t", "c", transport=FakeTelegram(status=500).transport())
    assert send_alerts(db, lc, NOW, repo_settings, bad) == 0
    good = TelegramSender("t", "c", transport=FakeTelegram().transport())
    assert send_alerts(db, lc, NOW, repo_settings, good) == 1


def test_hook_needs_secrets(repo_settings):
    assert make_alert_hook(repo_settings, Secrets()) is None
    assert make_alert_hook(repo_settings, Secrets(), dry_run=True) is not None


def test_dry_run_sends_nothing(db, repo_settings):
    repo_settings.alerts.alert_min_profit_pct = 1.0
    ev = make_event(start=NOW + timedelta(hours=5))
    rec = db.start_scan("test", NOW, mock=True)
    lc = apply_scan(db, rec.id, "test", NOW, [ev], opps_for(ev, 2.06, 2.06))
    hook = make_alert_hook(repo_settings, Secrets(), dry_run=True)
    assert hook(db, lc, NOW) == 1  # counted and marked, but only logged
