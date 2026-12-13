"""Command line interface: ``arb scan | report | quota | list-open``.

Research tool: it reads odds from aggregator APIs and never places bets.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated, Optional

import typer

from . import scanner
from .config import Settings, load_secrets, load_settings
from .fmt import market_label, opportunity_lines
from .logging_setup import setup_logging
from .storage import Database
from .timeutil import fmt_local, parse_iso, utcnow

app = typer.Typer(add_completion=False, no_args_is_help=True,
                  help="Sports betting arbitrage scanner (research only: never places bets).")
log = logging.getLogger("arbscanner.cli")

STATE: dict = {}


@app.callback()
def main(
    config: Annotated[Path, typer.Option(help="Path to config.yaml")] = Path("config.yaml"),
    log_level: Annotated[str, typer.Option(help="DEBUG, INFO, WARNING")] = "INFO",
) -> None:
    setup_logging(log_level)
    STATE["config_path"] = config


def _settings() -> Settings:
    return load_settings(STATE.get("config_path"))


def _db_path(settings: Settings, mock: bool, db: Path | None) -> Path:
    if db:
        return db
    return scanner.MOCK_DATA_DIR / "arbs.db" if mock else settings.storage.db_path


def _names(settings: Settings, provider: str) -> list[str]:
    if provider == "all":
        names = scanner.enabled_providers(settings)
        if not names:
            raise typer.BadParameter("no provider is enabled in config.yaml")
        return names
    if provider not in ("oddspapi", "theoddsapi"):
        raise typer.BadParameter(f"unknown provider {provider!r}")
    return [provider]


# --------------------------------------------------------------------------- scan


@app.command()
def scan(
    provider: Annotated[str, typer.Option(help="oddspapi, theoddsapi or all (enabled ones)")] = "all",
    mock: Annotated[bool, typer.Option("--mock", help="Use recorded fixtures: no network, no quota")] = False,
    db: Annotated[Optional[Path], typer.Option(help="SQLite file (default from config)")] = None,
) -> None:
    """Fetch odds within the quota budget, detect arbitrage and record it."""
    settings = _settings()
    secrets = load_secrets()
    now = utcnow()
    failed = False
    with Database(_db_path(settings, mock, db)) as database:
        for name in _names(settings, provider):
            try:
                prov = scanner.build_provider(name, settings, secrets, mock)
            except scanner.ConfigError as exc:
                typer.secho(f"{name}: {exc}", fg="red", err=True)
                failed = True
                continue
            hook = _alert_hook(settings, secrets, mock)
            try:
                summary = scanner.scan_provider(name, prov, settings, database, now, mock, hook)
            except Exception as exc:  # noqa: BLE001 - report and keep going with other providers
                log.exception("scan failed", extra={"provider": name})
                typer.secho(f"{name}: scan failed: {exc}", fg="red", err=True)
                failed = True
                continue
            finally:
                prov.close()
            _print_summary(summary, mock)
    if failed:
        raise typer.Exit(1)


def _alert_hook(settings: Settings, secrets, mock: bool):
    if not settings.alerts.telegram_enabled:
        return None
    from .alerts import make_alert_hook

    return make_alert_hook(settings, secrets, dry_run=mock)


def _print_summary(s: scanner.ScanSummary, mock: bool) -> None:
    tag = " [MOCK]" if mock else ""
    typer.secho(f"\n== {s.provider}{tag}: {s.status} ==", bold=True)
    if s.plan:
        typer.echo(f"budget this run: {s.plan.allowance}  |  used: {s.requests_used}  |  "
                   f"quota left: {s.quota_remaining if s.quota_remaining is not None else '?'}")
    typer.echo(f"events covered: {s.events}  |  quotes: {s.quotes}  |  arbs: {len(s.opportunities)}")
    if s.lifecycle:
        lc = s.lifecycle
        typer.echo(f"new: {len(lc.new)}  |  still open: {len(lc.updated)}  |  "
                   f"closed: {len(lc.closed_not_found)} not found, {len(lc.closed_started)} kicked off")
    if s.alerts_sent:
        typer.echo(f"alerts sent: {s.alerts_sent}")
    for w in s.warnings:
        typer.secho(f"warning: {w}", fg="yellow")
    for opp in s.opportunities:
        typer.echo("")
        for line in opportunity_lines(opp):
            typer.secho(line, fg="red" if opp.suspicious else None)


# ------------------------------------------------------------------------- report


@app.command()
def report(
    days: Annotated[int, typer.Option(help="Look back this many days")] = 30,
    mock: Annotated[bool, typer.Option("--mock", help="Report on the mock database")] = False,
    db: Annotated[Optional[Path], typer.Option()] = None,
    out: Annotated[Optional[Path], typer.Option(help="Output folder (default from config)")] = None,
) -> None:
    """Write reports/report-YYYY-MM-DD.md with PNG charts."""
    from .report import generate

    settings = _settings()
    with Database(_db_path(settings, mock, db)) as database:
        path = generate(database, settings, days, utcnow(), out_dir=out, mock=mock)
    typer.echo(f"report written: {path}")


# -------------------------------------------------------------------------- quota


@app.command("quota")
def quota_cmd(
    provider: Annotated[str, typer.Option(help="oddspapi, theoddsapi or all")] = "all",
    mock: Annotated[bool, typer.Option("--mock")] = False,
    db: Annotated[Optional[Path], typer.Option()] = None,
) -> None:
    """Show quota used this period and what the next scan may spend (asks providers for free)."""
    from . import quota as q

    settings = _settings()
    secrets = load_secrets()
    now = utcnow()
    with Database(_db_path(settings, mock, db)) as database:
        for name in _names(settings, provider):
            pq = settings.quota.providers.get(name)
            if pq is None:
                typer.echo(f"{name}: no quota settings")
                continue
            try:
                prov = scanner.build_provider(name, settings, secrets, mock)
                plan = scanner.make_plan(name, prov, settings, database, now, mock)
                prov.close()
            except scanner.ConfigError as exc:
                start = q.period_start(now, pq.reset_day)
                used = database.requests_used_since(name, start, mock=mock)
                plan = q.plan(name, pq, settings.quota.reserve_pct, settings.schedule, now, used,
                              database.last_quota_remaining(name, start), scanner.unit_cost(name, settings))
                typer.secho(f"({exc}; using local counts only)", fg="yellow")
            typer.secho(f"\n{name}", bold=True)
            typer.echo(f"  monthly budget      {plan.monthly_budget}")
            typer.echo(f"  period              {plan.period_start:%Y-%m-%d} -> {plan.next_reset:%Y-%m-%d} (UTC)")
            typer.echo(f"  used (counted here) {plan.used_this_period}")
            typer.echo(f"  provider says left  {plan.provider_remaining if plan.provider_remaining is not None else '?'}")
            typer.echo(f"  reserve kept        {plan.reserve}")
            typer.echo(f"  runs left           {plan.slots_left} (this one + scheduled)")
            typer.echo(f"  next scan may spend {plan.allowance}")


# ---------------------------------------------------------------------- list-open


@app.command("list-open")
def list_open(
    mock: Annotated[bool, typer.Option("--mock", help="Read the mock database")] = False,
    db: Annotated[Optional[Path], typer.Option()] = None,
) -> None:
    """List opportunities that are still open."""
    settings = _settings()
    with Database(_db_path(settings, mock, db)) as database:
        rows = database.open_arbs()
    if not rows:
        typer.echo("no open opportunities")
        return
    import json

    for r in rows:
        flag = "  [SUSPICIOUS]" if r["suspicious"] else ""
        typer.secho(f"\n#{r['id']} {r['home']} vs {r['away']} ({r['league']}, {r['provider']}){flag}", bold=True)
        typer.echo(f"  kickoff {fmt_local(parse_iso(r['start_time_utc']))}  |  "
                   f"{market_label(r['market'], r['line'])}  |  profit now {r['last_profit_pct']:.2f}% "
                   f"(max {r['max_profit_pct']:.2f}%)")
        typer.echo(f"  first seen {fmt_local(parse_iso(r['first_seen']))}  |  "
                   f"last seen {fmt_local(parse_iso(r['last_seen']))}  |  scans {r['scans_seen']}")
        for leg in json.loads(r["current_legs"]):
            typer.echo(f"    {leg['outcome']:<5} {leg['bookmaker']:<16} @ {leg['odds']:<6g} stake {leg['stake']:.2f}")


if __name__ == "__main__":  # pragma: no cover
    app()
