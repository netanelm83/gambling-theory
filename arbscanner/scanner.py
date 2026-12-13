"""One scan: plan quota -> fetch odds -> find arbitrage -> update lifecycle -> (alerts)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from . import engine, quota
from .config import Secrets, Settings
from .lifecycle import LifecycleResult, apply_scan
from .models import Opportunity
from .providers.base import Provider, ProviderResult
from .storage import Database
from .timeutil import utcnow

log = logging.getLogger(__name__)

MOCK_DATA_DIR = Path("data/mock")


class ConfigError(Exception):
    pass


@dataclass
class ScanSummary:
    provider: str
    status: str  # ok | skipped | error
    plan: quota.QuotaPlan | None = None
    requests_used: int = 0
    quota_remaining: int | None = None
    events: int = 0
    quotes: int = 0
    opportunities: list[Opportunity] = field(default_factory=list)
    lifecycle: LifecycleResult | None = None
    warnings: list[str] = field(default_factory=list)
    alerts_sent: int = 0


# --------------------------------------------------------------------- providers


def enabled_providers(settings: Settings) -> list[str]:
    return [name for name in ("oddspapi", "theoddsapi") if getattr(settings.providers, name).enabled]


def build_provider(name: str, settings: Settings, secrets: Secrets, mock: bool,
                   now: Callable[[], datetime] = utcnow) -> Provider:
    """Create an adapter. In mock mode it talks to the fixture server instead of the network."""
    if name == "oddspapi":
        from .providers.mock import oddspapi_mock
        from .providers.oddspapi import OddsPapiProvider

        cfg = settings.providers.oddspapi
        if mock:
            server = oddspapi_mock(now=now)
            return OddsPapiProvider(cfg, api_key="mock", http=settings.http, transport=server.transport(),
                                    sleep=lambda s: None,
                                    markets_cache_path=MOCK_DATA_DIR / "oddspapi_markets.json")
        if not secrets.oddspapi_key:
            raise ConfigError("ODDSPAPI_KEY is not set (env or .env)")
        return OddsPapiProvider(cfg, api_key=secrets.oddspapi_key, http=settings.http)
    if name == "theoddsapi":
        from .providers.mock import theoddsapi_mock
        from .providers.theoddsapi import TheOddsApiProvider

        cfg = settings.providers.theoddsapi
        if mock:
            server = theoddsapi_mock(now=now)
            return TheOddsApiProvider(cfg, api_key="mock", http=settings.http, transport=server.transport(),
                                      sleep=lambda s: None)
        if not secrets.the_odds_api_key:
            raise ConfigError("THE_ODDS_API_KEY is not set (env or .env)")
        return TheOddsApiProvider(cfg, api_key=secrets.the_odds_api_key, http=settings.http)
    raise ConfigError(f"unknown provider {name!r}")


def unit_cost(name: str, settings: Settings) -> int:
    return settings.providers.theoddsapi.cost_per_call if name == "theoddsapi" else 1


def make_plan(name: str, provider: Provider, settings: Settings, db: Database, now: datetime,
              mock: bool) -> quota.QuotaPlan:
    pq = settings.quota.providers.get(name)
    if pq is None:
        raise ConfigError(f"no quota.providers.{name} in config")
    start = quota.period_start(now, pq.reset_day)
    used = db.requests_used_since(name, start, mock=mock)
    status = provider.quota_status()
    remaining = status.remaining if status else None
    if remaining is None and not mock:
        remaining = db.last_quota_remaining(name, start)
    return quota.plan(name, pq, settings.quota.reserve_pct, settings.schedule, now, used,
                      remaining, unit_cost(name, settings))


# --------------------------------------------------------------------------- scan

AlertHook = Callable[[Database, LifecycleResult, datetime], int]


def scan_provider(name: str, provider: Provider, settings: Settings, db: Database, now: datetime,
                  mock: bool, alert_hook: AlertHook | None = None) -> ScanSummary:
    plan = make_plan(name, provider, settings, db, now, mock)
    log.info("quota plan", extra={"provider": name, "allowance": plan.allowance,
                                  "remaining": plan.remaining, "reserve": plan.reserve,
                                  "slots_left": plan.slots_left})
    rec = db.start_scan(name, now, mock=mock, budget=plan.allowance)
    summary = ScanSummary(provider=name, status="ok", plan=plan)

    if plan.allowance < unit_cost(name, settings):
        msg = (f"budget does not allow a {name} scan now: {plan.spendable} spendable over "
               f"{plan.slots_left} remaining runs (reserve {plan.reserve} kept)")
        log.warning(msg)
        summary.status, summary.warnings = "skipped", [msg]
        db.finish_scan(rec.id, now, "skipped", quota_remaining=plan.remaining, notes=msg)
        return summary

    try:
        result: ProviderResult = provider.scan(plan.allowance, now, db)
    except Exception as exc:  # recorded, then re-raised for the CLI to report
        db.finish_scan(rec.id, utcnow(), "error", notes=f"{type(exc).__name__}: {exc}")
        raise

    opps = engine.find_arbitrage(result.quotes, settings.engine, now)
    lc = apply_scan(db, rec.id, name, now, result.covered_events, opps)
    if settings.storage.store_odds_snapshots:
        db.save_snapshots(rec.id, result.quotes, lc.event_ids)

    remaining = result.quota_remaining
    if remaining is None:
        status = provider.quota_status()  # free for OddsPapi
        remaining = status.remaining if status else max(plan.remaining - result.requests_used, 0)

    if alert_hook is not None:
        summary.alerts_sent = alert_hook(db, lc, now)

    summary.requests_used = result.requests_used
    summary.quota_remaining = remaining
    summary.events = len(result.covered_events)
    summary.quotes = len(result.quotes)
    summary.opportunities = opps
    summary.lifecycle = lc
    summary.warnings = result.warnings
    if result.requests_used == 0 and not result.covered_events:
        summary.status = "skipped"
    notes = "; ".join(result.warnings)[:2000] or None
    db.finish_scan(rec.id, utcnow() if not mock else now, summary.status,
                   requests_used=result.requests_used, quota_remaining=remaining,
                   events_count=summary.events, quotes_count=summary.quotes,
                   arbs_found=len(opps), notes=notes)
    log.info("scan finished", extra={"provider": name, "requests": result.requests_used,
                                     "events": summary.events, "quotes": summary.quotes,
                                     "arbs": len(opps), "new": len(lc.new),
                                     "closed": len(lc.closed_not_found) + len(lc.closed_started)})
    return summary
