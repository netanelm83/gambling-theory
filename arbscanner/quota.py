"""Quota pacing.

Before each scan:

    remaining  = min(monthly budget - requests counted this period,  provider's own figure)
    reserve    = reserve_pct of the monthly budget (never spent)
    slots_left = this run + scheduled slots still to come before the reset
    allowance  = floor((remaining - reserve) / slots_left)

So the budget is spread evenly over the schedule, a manual run takes its share from the
future slots, and the reserve is never touched. If the allowance is too small to do
anything useful, the scan is skipped with a warning instead of overspending.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from .config import WEEKDAYS, ProviderQuota, ScheduleSlot
from .timeutil import UTC, ensure_utc

#: A slot within this many minutes after "now" is taken to be the current run.
CURRENT_RUN_GRACE = timedelta(minutes=45)


def period_start(now: datetime, reset_day: int = 1) -> datetime:
    """Start of the current quota period: 00:00 UTC on ``reset_day`` of this or last month."""
    now = ensure_utc(now)
    day = min(reset_day, 28)
    start = datetime(now.year, now.month, day, tzinfo=UTC)
    if start > now:
        year, month = (now.year, now.month - 1) if now.month > 1 else (now.year - 1, 12)
        start = datetime(year, month, day, tzinfo=UTC)
    return start


def next_reset(now: datetime, reset_day: int = 1) -> datetime:
    start = period_start(now, reset_day)
    year, month = (start.year, start.month + 1) if start.month < 12 else (start.year + 1, 1)
    return datetime(year, month, start.day, tzinfo=UTC)


def slot_times(schedule: list[ScheduleSlot], start: datetime, end: datetime) -> list[datetime]:
    """Every scheduled slot time in [start, end)."""
    times = []
    day = datetime(start.year, start.month, start.day, tzinfo=UTC)
    while day < end:
        wd = WEEKDAYS[day.weekday()]
        for slot in schedule:
            if wd in slot.days:
                hh, mm = (int(x) for x in slot.time_utc.split(":"))
                t = day.replace(hour=hh, minute=mm)
                if start <= t < end:
                    times.append(t)
        day += timedelta(days=1)
    return sorted(times)


def slots_left(schedule: list[ScheduleSlot], now: datetime, reset: datetime) -> int:
    """This run plus the scheduled runs still to come before ``reset``."""
    return 1 + len(slot_times(schedule, now + CURRENT_RUN_GRACE, reset))


@dataclass
class QuotaPlan:
    provider: str
    monthly_budget: int
    used_this_period: int
    provider_remaining: int | None
    remaining: int
    reserve: int
    slots_left: int
    allowance: int
    period_start: datetime
    next_reset: datetime

    @property
    def spendable(self) -> int:
        return max(self.remaining - self.reserve, 0)

    def describe(self) -> str:
        api = "?" if self.provider_remaining is None else str(self.provider_remaining)
        return (
            f"{self.provider}: budget {self.monthly_budget}, used {self.used_this_period} this period "
            f"(provider says {api} left), remaining {self.remaining}, reserve {self.reserve}, "
            f"{self.slots_left} runs left before {self.next_reset:%Y-%m-%d} -> allowance {self.allowance}"
        )


def plan(
    provider: str,
    quota: ProviderQuota,
    reserve_pct: float,
    schedule: list[ScheduleSlot],
    now: datetime,
    used_this_period: int,
    provider_remaining: int | None = None,
    unit_cost: int = 1,
) -> QuotaPlan:
    """``unit_cost`` rounds the allowance down to whole calls (The Odds API: credits per call)."""
    start = period_start(now, quota.reset_day)
    reset = next_reset(now, quota.reset_day)
    remaining = max(quota.monthly_budget - used_this_period, 0)
    if provider_remaining is not None:
        remaining = min(remaining, max(provider_remaining, 0))
    reserve = math.ceil(quota.monthly_budget * reserve_pct / 100)
    left = slots_left(schedule, now, reset)
    allowance = max(remaining - reserve, 0) // left
    allowance -= allowance % max(unit_cost, 1)
    return QuotaPlan(
        provider=provider,
        monthly_budget=quota.monthly_budget,
        used_this_period=used_this_period,
        provider_remaining=provider_remaining,
        remaining=remaining,
        reserve=reserve,
        slots_left=left,
        allowance=allowance,
        period_start=start,
        next_reset=reset,
    )
