"""Telegram alerts for new, non-suspicious opportunities (off by default).

An opportunity is alerted at most once while it stays open (``arbs.alerted_at``).
"""

from __future__ import annotations

import html
import logging
from datetime import datetime

import httpx

from . import engine
from .config import Secrets, Settings
from .fmt import market_label
from .lifecycle import LifecycleResult
from .models import Opportunity
from .storage import Database
from .timeutil import fmt_local

log = logging.getLogger(__name__)

TELEGRAM_API = "https://api.telegram.org"


def format_message(opp: Opportunity, bankroll: float) -> str:
    stakes = engine.stake_split([leg.effective_odds for leg in opp.legs], bankroll)
    ret = bankroll / opp.implied_sum
    e = html.escape
    lines = [
        f"<b>Arbitrage {opp.profit_pct:.2f}%</b>",
        f"{e(opp.event.home)} vs {e(opp.event.away)}",
        f"{e(opp.event.league)} · kickoff {e(fmt_local(opp.event.start_time_utc))}",
        f"Market: {e(market_label(opp.market.value, opp.line))}",
        "",
    ]
    for leg, stake in zip(opp.legs, stakes, strict=True):
        lines.append(f"• {leg.outcome.value}: <b>{e(leg.bookmaker)}</b> @ {leg.decimal_odds:g} → stake {stake:.2f}")
    lines += ["", f"Stakes for {bankroll:,.0f}; every outcome returns {ret:,.2f}.",
              "<i>Research alert: detected in aggregated odds, not verified at the bookmaker.</i>"]
    return "\n".join(lines)


class TelegramSender:
    def __init__(self, token: str, chat_id: str, transport: httpx.BaseTransport | None = None, timeout: float = 15):
        self.chat_id = chat_id
        self.client = httpx.Client(base_url=f"{TELEGRAM_API}/bot{token}", timeout=timeout, transport=transport)

    def send(self, text: str) -> bool:
        try:
            resp = self.client.post("/sendMessage", json={
                "chat_id": self.chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True,
            })
        except httpx.HTTPError as exc:
            log.warning("telegram send failed", extra={"error": type(exc).__name__})
            return False
        if resp.status_code != 200:
            log.warning("telegram send failed", extra={"status": resp.status_code})
            return False
        return True

    def close(self) -> None:
        self.client.close()


def should_alert(opp: Opportunity, min_profit: float) -> bool:
    return not opp.suspicious and opp.profit_pct >= min_profit


def send_alerts(db: Database, lc: LifecycleResult, now: datetime, settings: Settings,
                sender: TelegramSender | None, dry_run: bool = False) -> int:
    """Alert every open, non-suspicious opportunity above the threshold not yet alerted."""
    cfg = settings.alerts
    sent = 0
    for arb_id, opp in lc.open_now:
        if not should_alert(opp, cfg.alert_min_profit_pct):
            continue
        row = db.conn.execute("SELECT alerted_at FROM arbs WHERE id = ?", (arb_id,)).fetchone()
        if row is None or row["alerted_at"] is not None:
            continue
        text = format_message(opp, cfg.alert_bankroll)
        if dry_run or sender is None:
            log.info("alert (dry run, not sent)", extra={"arb_id": arb_id, "profit_pct": round(opp.profit_pct, 3)})
            ok = dry_run
        else:
            ok = sender.send(text)
        if ok:
            db.mark_alerted(arb_id, now)
            sent += 1
    return sent


def make_alert_hook(settings: Settings, secrets: Secrets, dry_run: bool = False,
                    transport: httpx.BaseTransport | None = None):
    """Return the hook the scanner calls after each scan, or a no-op if not configured."""
    sender = None
    if not dry_run:
        if not (secrets.telegram_bot_token and secrets.telegram_chat_id):
            log.warning("telegram alerts enabled but TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID are not set")
            return None
        sender = TelegramSender(secrets.telegram_bot_token, secrets.telegram_chat_id, transport=transport)

    def hook(db: Database, lc: LifecycleResult, now: datetime) -> int:
        return send_alerts(db, lc, now, settings, sender, dry_run=dry_run)

    return hook
