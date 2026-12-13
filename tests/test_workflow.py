"""The quota manager trusts config.yaml's schedule; it must match the workflow's cron lines."""

from __future__ import annotations

import yaml

from arbscanner.config import WEEKDAYS

from .conftest import ROOT

CRON_DOW = {0: "sun", 1: "mon", 2: "tue", 3: "wed", 4: "thu", 5: "fri", 6: "sat", 7: "sun"}


def cron_slots() -> set[tuple[str, str]]:
    wf = yaml.safe_load((ROOT / ".github/workflows/scan.yml").read_text())
    on = wf.get("on") or wf.get(True)  # YAML 1.1 reads a bare `on` as True
    slots = set()
    for entry in on["schedule"]:
        minute, hour, dom, month, dow = entry["cron"].split()
        assert dom == "*" and month == "*", "only weekly schedules are supported"
        for d in dow.split(","):
            slots.add((CRON_DOW[int(d)], f"{int(hour):02d}:{int(minute):02d}"))
    return slots


def test_config_schedule_matches_workflow_cron(repo_settings):
    config_slots = {(d, s.time_utc) for s in repo_settings.schedule for d in s.days}
    assert all(d in WEEKDAYS for d, _ in config_slots)
    assert config_slots == cron_slots()
