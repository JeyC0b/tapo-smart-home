"""Timers: first run, months, vacation windows, countdown intervals."""

import asyncio
import datetime as dt

import pytest

from tapo import tasks
from tapo.device_refs import _timer_devices
from tapo.tasks import active_window, compute_next_run, next_vacation_run, plan_first_run, task_devices
from tapo.web.api.timers_api import _rows

D = dt.datetime
THU = 0b0001000


def first(t, current):
    return asyncio.run(plan_first_run(t, current))


def test_monthly_timer_returns_to_the_31st():
    t = {"repeat_kind": "monthly", "repeat_day": 31, "run_at": D(2027, 1, 31, 7, 0)}
    seen = []
    for _ in range(4):
        t["run_at"] = compute_next_run(t, t["run_at"])
        seen.append(t["run_at"].day)
    assert seen == [28, 31, 30, 31]


def test_first_run_is_on_a_selected_day_and_not_in_the_past():
    now = D(2026, 12, 7, 12, 0)  # Monday
    weekly = {"repeat_kind": "weekly", "days_mask": THU, "run_at": D(2026, 12, 7, 18, 0)}
    assert first(weekly, now) == D(2026, 12, 10, 18, 0)
    daily = {"repeat_kind": "daily", "days_mask": 127, "run_at": D(2026, 12, 7, 6, 0)}
    assert first(daily, now) == D(2026, 12, 8, 6, 0)
    once = {"repeat_kind": "once", "run_at": D(2026, 12, 7, 6, 0)}
    assert first(once, now) == once["run_at"]  # the API refuses it; nothing is moved silently


VACATION = {"is_random": 1, "random_window_start": "22:00", "random_window_end": "01:00", "days_mask": THU}


@pytest.mark.parametrize("when,active", [
    (D(2026, 12, 10, 21, 59), False),
    (D(2026, 12, 10, 23, 0), True),
    (D(2026, 12, 11, 0, 30), True),   # Thursday's window goes on after midnight
    (D(2026, 12, 11, 1, 0), False),
    (D(2026, 12, 11, 23, 0), False),  # Friday
])
def test_vacation_window_across_midnight(when, active):
    assert (active_window(VACATION, when) is not None) is active


def test_vacation_run_outside_the_window_waits_for_the_next_one():
    for _ in range(20):
        run = asyncio.run(next_vacation_run(VACATION, D(2026, 12, 7, 12, 0)))
        assert D(2026, 12, 10, 22, 0) <= run < D(2026, 12, 11, 1, 0)


def test_vacation_never_runs_without_an_allowed_day_in_reach(monkeypatch):
    async def none_yet(*_):
        return 0
    monkeypatch.setattr(tasks, "_runs_in_window", none_yet)
    inside = D(2026, 12, 10, 23, 0)
    run = asyncio.run(next_vacation_run({**VACATION, "id": 5, "random_min_minutes": 5, "random_max_minutes": 30}, inside))
    assert inside + dt.timedelta(minutes=5) <= run <= inside + dt.timedelta(minutes=30)


def test_a_retry_concerns_only_the_devices_that_are_missing():
    row = {"device_id": 1, "device_ids": "[1,2,3]", "retry_targets": '[{"d":2,"on":true}]'}
    assert task_devices(row) == [2]
    assert task_devices({**row, "retry_targets": None}) == [1, 2, 3]
    assert task_devices({"device_id": 4, "device_ids": "nonsense", "retry_targets": None}) == [4]


def test_ending_a_repetition_includes_the_run_that_is_queued_next():
    where, args = _rows({"id": 9, "parent_task_id": 4}, whole=True)
    assert args == (9, 4, 4) and "is_revert = 0" in where  # a lamp that is on for N minutes is still switched off
    assert _rows({"id": 9, "parent_task_id": 4}, whole=False) == ("id = %s", (9,))


def test_devices_of_a_timer_with_a_damaged_list():
    assert _timer_devices({"device_id": 3, "device_ids": "[3, \"6\", null]"}) == [3, 6]
    assert _timer_devices({"device_id": 3, "device_ids": "{}"}) == [3]
