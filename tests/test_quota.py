from __future__ import annotations

from datetime import datetime, timezone

from arbscanner import quota
from arbscanner.config import ProviderQuota, ScheduleSlot

UTC = timezone.utc
SCHEDULE = [
    ScheduleSlot(days=["sat", "sun"], time_utc="10:30"),
    ScheduleSlot(days=["sat", "sun"], time_utc="15:30"),
    ScheduleSlot(days=["wed"], time_utc="17:00"),
]


def test_period_boundaries():
    now = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    assert quota.period_start(now) == datetime(2026, 12, 1, tzinfo=UTC)
    assert quota.next_reset(now) == datetime(2027, 1, 1, tzinfo=UTC)
    jan = datetime(2027, 1, 3, tzinfo=UTC)
    assert quota.period_start(jan, reset_day=15) == datetime(2026, 12, 15, tzinfo=UTC)
    assert quota.next_reset(jan, reset_day=15) == datetime(2027, 1, 15, tzinfo=UTC)


def test_slot_times_and_slots_left():
    start = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)  # Sunday evening
    end = datetime(2027, 1, 1, tzinfo=UTC)
    times = quota.slot_times(SCHEDULE, start, end)
    # Wed 16, Sat 19 x2, Sun 20 x2, Wed 23, Sat 26 x2, Sun 27 x2, Wed 30
    assert len(times) == 11
    assert times[0] == datetime(2026, 12, 16, 17, 0, tzinfo=UTC)
    assert quota.slots_left(SCHEDULE, start, end) == 12


def test_current_slot_is_not_counted_twice():
    # cron fired a few minutes late for the Saturday 10:30 slot
    now = datetime(2026, 12, 19, 10, 40, tzinfo=UTC)
    end = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    assert quota.slots_left(SCHEDULE, now, end) == 2  # this run + 15:30
    early = datetime(2026, 12, 19, 10, 0, tzinfo=UTC)  # manual run 30 min before the slot
    assert quota.slots_left(SCHEDULE, early, end) == 2  # 10:30 is inside the grace window


def test_plan_spreads_budget_and_keeps_reserve():
    now = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    p = quota.plan("oddspapi", ProviderQuota(monthly_budget=250), 10, SCHEDULE, now, used_this_period=40)
    assert p.remaining == 210 and p.reserve == 25 and p.slots_left == 12
    assert p.allowance == (210 - 25) // 12 == 15


def test_plan_uses_lower_of_local_and_provider_figure():
    now = datetime(2026, 12, 13, 20, 0, tzinfo=UTC)
    p = quota.plan("oddspapi", ProviderQuota(monthly_budget=250), 10, SCHEDULE, now, 40, provider_remaining=100)
    assert p.remaining == 100
    p = quota.plan("oddspapi", ProviderQuota(monthly_budget=250), 10, SCHEDULE, now, 40, provider_remaining=5000)
    assert p.remaining == 210  # a bigger plan upstream does not raise our own budget


def test_plan_never_spends_reserve():
    now = datetime(2026, 12, 30, 20, 0, tzinfo=UTC)
    p = quota.plan("oddspapi", ProviderQuota(monthly_budget=250), 10, SCHEDULE, now, used_this_period=226)
    assert p.remaining == 24 and p.reserve == 25 and p.allowance == 0


def test_last_run_of_period_gets_everything_but_the_reserve():
    now = datetime(2026, 12, 30, 17, 5, tzinfo=UTC)  # last Wednesday slot of December
    p = quota.plan("oddspapi", ProviderQuota(monthly_budget=250), 10, SCHEDULE, now, used_this_period=150)
    assert p.slots_left == 1 and p.allowance == 75


def test_unit_cost_rounds_down_to_whole_calls():
    now = datetime(2026, 12, 30, 17, 5, tzinfo=UTC)
    p = quota.plan("theoddsapi", ProviderQuota(monthly_budget=500), 10, SCHEDULE, now, 437, unit_cost=4)
    assert p.allowance == 12  # 13 spendable -> 3 calls of 4
