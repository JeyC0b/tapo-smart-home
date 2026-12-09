"""Timers (`app_scheduled_tasks`): one-shot, repeating, on/off-for, multi-device, vacation mode.

A task that cannot reach its device is not failed outright: it stays
'pending' with a later `retry_at` (backoff 30 s, 1, 2, 5 min …) until the
attempt budget derived from the retry window is spent. A repeating task
enqueues its next occurrence exactly once, before anything else, so an
outage can never end a daily schedule. Automatic reverts ("on for N
minutes") use the much longer revert retry window.
"""

from __future__ import annotations

import datetime as dt
import random
import time
from typing import Any

from . import db
from .logger import log
from .poller import command_light, command_set_state
from .settings import get_number
from .util import dumps, now, parse_json

TIMER_ACTIONS = ("on", "off", "toggle", "on_for", "off_for")
REPEAT_KINDS = ("once", "minutely", "hourly", "daily", "weekly", "monthly")

RETRY_BACKOFF_SECS = (30, 60, 120, 300)
DEFAULT_RETRY_MINUTES = 60
DEFAULT_REVERT_RETRY_MINUTES = 24 * 60
TICK_BUDGET_SECS = 5 * 60


def backoff_seconds(attempt: int) -> int:
    return RETRY_BACKOFF_SECS[min(max(attempt, 1), len(RETRY_BACKOFF_SECS)) - 1]


def max_attempts_for(window_secs: float) -> int:
    """How many attempts fit into the retry window (counted in attempts, not as a deadline)."""
    if window_secs <= 0:
        return 1
    elapsed = 0
    n = 1
    while n < 5000:
        wait = backoff_seconds(n)
        if elapsed + wait > window_secs:
            break
        elapsed += wait
        n += 1
    return n


async def _retry_window_secs(t: dict[str, Any]) -> float:
    if t.get("is_revert"):
        minutes = await get_number("task_revert_retry_minutes", DEFAULT_REVERT_RETRY_MINUTES)
    else:
        minutes = await get_number("task_retry_minutes", DEFAULT_RETRY_MINUTES)
    return minutes * 60


def _json_list(v: Any) -> list[Any]:
    parsed = parse_json(v, [])
    return parsed if isinstance(parsed, list) else []


def _int_or_zero(v: Any) -> int:
    try:
        return int(float(v))
    except (TypeError, ValueError):
        return 0


# ---------------------------------------------------------------- tick

async def run_due_scheduled_tasks() -> None:
    due = await db.q(
        """SELECT * FROM app_scheduled_tasks
            WHERE status = 'pending' AND COALESCE(retry_at, run_at) <= NOW()
            ORDER BY COALESCE(retry_at, run_at) LIMIT 50"""
    )
    # Cap one pass so a batch of dead devices cannot hold the tick for an unbounded time.
    deadline = time.monotonic() + TICK_BUDGET_SECS
    for t in due:
        if time.monotonic() > deadline:
            await log("warn", "scheduler", "task tick hit its time budget — remaining tasks continue on the next tick")
            break
        try:
            await _run_one_task(t)
        except Exception as e:  # noqa: BLE001 - only bookkeeping can land here
            msg = str(e)[:500]
            await db.execute(
                "UPDATE app_scheduled_tasks SET status='failed', executed_at=NOW(), error_message=%s WHERE id = %s",
                (msg, t["id"]),
            )
            await log("error", "scheduler", f"task #{t['id']} failed", {"err": msg})


async def _run_one_task(t: dict[str, Any]) -> None:
    attempt = int(t.get("attempt_count") or 0) + 1
    targets = await _resolve_targets(t)
    switched, failed, errors = await _execute_targets(t, targets)

    # 1) Keep a repeating chain alive FIRST so an outage never ends the schedule.
    await _enqueue_next_occurrence(t)

    # 2) Auto-revert for the devices that really switched in THIS attempt.
    if switched:
        await _supersede_stale_reverts(t)
        await _schedule_revert(t, switched)

    if not failed:
        await db.execute(
            """UPDATE app_scheduled_tasks
                  SET status='done', executed_at=NOW(), attempt_count=%s,
                      retry_at=NULL, retry_targets=NULL, error_message=NULL
                WHERE id = %s""",
            (attempt, t["id"]),
        )
        await log("info", "scheduler",
                  f"task #{t['id']} executed ({t['action']})" + (f" after {attempt} attempts" if attempt > 1 else ""),
                  {"note": t.get("note")})
        return

    # 3) Something did not answer — retry until the attempt budget is spent.
    err_text = " | ".join(errors)[:500]
    max_attempts = max_attempts_for(await _retry_window_secs(t))
    next_at = now() + dt.timedelta(seconds=backoff_seconds(attempt))
    if attempt < max_attempts:
        await db.execute(
            """UPDATE app_scheduled_tasks
                  SET attempt_count=%s, retry_at=%s, retry_targets=%s, error_message=%s
                WHERE id = %s""",
            (attempt, next_at, dumps(failed), err_text, t["id"]),
        )
        await log("warn", "scheduler",
                  f"task #{t['id']} ({t['action']}) attempt {attempt}/{max_attempts} failed — "
                  f"retrying at {next_at:%Y-%m-%d %H:%M:%S}",
                  {"err": err_text, "devices": [f["d"] for f in failed]})
        return

    await db.execute(
        """UPDATE app_scheduled_tasks
              SET status='failed', executed_at=NOW(), attempt_count=%s, retry_at=NULL, error_message=%s
            WHERE id = %s""",
        (attempt, err_text, t["id"]),
    )
    await log("error", "scheduler",
              f"task #{t['id']} ({t['action']}) gave up after {attempt} {'attempt' if attempt == 1 else 'attempts'}",
              {"err": err_text, "devices": [f["d"] for f in failed]})


async def _resolve_targets(t: dict[str, Any]) -> list[dict[str, Any]]:
    """Devices to switch and their wanted state. A retry reuses the pinned list,
    so `toggle` cannot flip back and forth and vacation keeps its picked device."""
    pinned = []
    for x in _json_list(t.get("retry_targets")):
        if isinstance(x, dict):
            d = _int_or_zero(x.get("d"))
            if d > 0:
                pinned.append({"d": d, "on": bool(x.get("on"))})
    if pinned:
        return pinned

    device_ids = [i for i in (_int_or_zero(x) for x in _json_list(t.get("device_ids"))) if i]
    if not device_ids and t.get("device_id"):
        device_ids = [int(t["device_id"])]
    if t.get("is_random") and t.get("vacation_pick_one") and len(device_ids) > 1:
        device_ids = [random.choice(device_ids)]

    targets = []
    for d in device_ids:
        if t["action"] == "toggle":
            cur = await db.q1("SELECT state FROM app_devices WHERE id = %s", (d,))
            on = not (cur or {}).get("state")
        else:
            on = t["action"] in ("on", "on_for")
        targets.append({"d": d, "on": on})
    return targets


async def _execute_targets(t: dict[str, Any], targets: list[dict[str, Any]]):
    switched: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    errors: list[str] = []
    for target in targets:
        try:
            await command_set_state(target["d"], target["on"])
            # Vacation: optionally dim bulbs on turn-on (best effort).
            chance = t.get("vacation_dim_chance") or 0
            if target["on"] and t.get("is_random") and chance and random.random() * 100 < chance:
                try:
                    dev = await db.q1("SELECT kind FROM app_devices WHERE id = %s", (target["d"],))
                    if (dev or {}).get("kind") in ("bulb", "strip"):
                        await command_light(target["d"], brightness=20 + random.randrange(60))
                except Exception:  # noqa: BLE001
                    pass
            switched.append(target)
            await db.execute(
                "INSERT INTO app_task_runs (task_id, device_id, action, result) VALUES (%s,%s,%s,'ok')",
                (t["id"], target["d"], t["action"]),
            )
        except Exception as e:  # noqa: BLE001
            msg = (str(e) or type(e).__name__)[:500]
            failed.append(target)
            errors.append(f"{target['d']}: {msg}")
            await db.execute(
                "INSERT INTO app_task_runs (task_id, device_id, action, result, error_message) VALUES (%s,%s,%s,'error',%s)",
                (t["id"], target["d"], t["action"], msg),
            )
    return switched, failed, errors


async def _supersede_stale_reverts(t: dict[str, Any]) -> None:
    """Cancel an OVERDUE auto-revert of the same timer that is still chasing its device —
    the run that just succeeded re-established the state the stale revert would undo."""
    if t.get("is_revert"):
        return
    chain = t.get("parent_task_id") or t["id"]
    n, _ = await db.execute(
        """UPDATE app_scheduled_tasks
              SET status='cancelled', executed_at=NOW(), retry_at=NULL, retry_targets=NULL,
                  error_message='superseded by a newer run of the same timer'
            WHERE status='pending' AND is_revert = 1 AND id <> %s
              AND (id = %s OR parent_task_id = %s)
              AND run_at <= NOW()""",
        (t["id"], chain, chain),
    )
    if n:
        await log("info", "scheduler", f"task #{t['id']}: superseded {n} overdue auto-revert(s) of the same timer")


async def _schedule_revert(t: dict[str, Any], switched: list[dict[str, Any]]) -> None:
    revert_min: int | None = None
    duration = t.get("duration_minutes")
    if t["action"] in ("on_for", "off_for") and duration and duration > 0:
        revert_min = int(duration)
    vmin, vmax = t.get("vacation_min_duration_min"), t.get("vacation_max_duration_min")
    if t.get("is_random") and t["action"] == "on" and vmin and vmax and vmax >= vmin:
        revert_min = int(vmin) + random.randrange(int(vmax) - int(vmin) + 1)
    if not revert_min or revert_min <= 0:
        return
    ids = [s["d"] for s in switched]
    reverse = "on" if t["action"] in ("off", "off_for") else "off"
    await schedule_at(
        ids[0], reverse, now() + dt.timedelta(minutes=revert_min), f"auto-revert ({reverse})",
        parent_task_id=t.get("parent_task_id") or t["id"],
        device_ids=dumps(ids) if len(ids) > 1 else None,
        is_revert=True,
    )


async def _enqueue_next_occurrence(t: dict[str, Any]) -> None:
    if t.get("next_created"):
        return
    if t.get("repeat_kind") == "once" and not t.get("is_random"):
        return
    # Claim the slot first: the UPDATE is the lock against duplicates.
    claimed, _ = await db.execute(
        "UPDATE app_scheduled_tasks SET next_created = 1 WHERE id = %s AND next_created = 0", (t["id"],)
    )
    if not claimed:
        return
    nxt = await next_run_at(t)
    if nxt is None:
        return
    if t.get("repeat_until") and nxt > t["repeat_until"]:
        return
    await db.execute(
        """INSERT INTO app_scheduled_tasks
             (device_id, device_ids, action, run_at, note, title,
              repeat_kind, repeat_interval, repeat_until, days_mask,
              is_random, random_window_start, random_window_end,
              random_min_minutes, random_max_minutes,
              duration_minutes, parent_task_id,
              vacation_min_per_day, vacation_max_per_day,
              vacation_min_duration_min, vacation_max_duration_min,
              vacation_pick_one, vacation_dim_chance)
           VALUES (%s,%s,%s,%s,%s,%s, %s,%s,%s,%s, %s,%s,%s, %s,%s, %s,%s, %s,%s, %s,%s, %s,%s)""",
        (
            t["device_id"], t.get("device_ids"), t["action"], nxt, t.get("note"), t.get("title"),
            t["repeat_kind"], t.get("repeat_interval"), t.get("repeat_until"), t.get("days_mask"),
            t.get("is_random"), t.get("random_window_start"), t.get("random_window_end"),
            t.get("random_min_minutes"), t.get("random_max_minutes"),
            t.get("duration_minutes"), t.get("parent_task_id") or t["id"],
            t.get("vacation_min_per_day"), t.get("vacation_max_per_day"),
            t.get("vacation_min_duration_min"), t.get("vacation_max_duration_min"),
            t.get("vacation_pick_one"), t.get("vacation_dim_chance"),
        ),
    )


# ---------------------------------------------------------------- scheduling API

async def schedule_in(device_id: int, seconds: float, action: str, note: str | None = None, *,
                      is_revert: bool = False, parent_task_id: int | None = None) -> int:
    """Schedule on/off in N seconds (a countdown kept by the app, not the device)."""
    return await schedule_at(device_id, action, now() + dt.timedelta(seconds=seconds), note,
                             is_revert=is_revert, parent_task_id=parent_task_id)


async def schedule_at(device_id: int, action: str, run_at: dt.datetime, note: str | None = None, *,
                      parent_task_id: int | None = None, title: str | None = None,
                      device_ids: str | None = None, is_revert: bool = False) -> int:
    _, task_id = await db.execute(
        """INSERT INTO app_scheduled_tasks
             (device_id, device_ids, action, run_at, note, title, parent_task_id, is_revert)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
        (device_id, device_ids, action, run_at.replace(microsecond=0), note, title, parent_task_id,
         1 if is_revert else 0),
    )
    return task_id


# ---------------------------------------------------------------- next occurrence

def _add_months(d: dt.datetime, n: int) -> dt.datetime:
    """Add months, clamping to the last day of the target month (31 Jan + 1 → 28/29 Feb)."""
    month_index = d.month - 1 + n
    year, month = d.year + month_index // 12, month_index % 12 + 1
    if month == 12:
        last_day = 31
    else:
        last_day = (dt.date(year, month + 1, 1) - dt.timedelta(days=1)).day
    return d.replace(year=year, month=month, day=min(d.day, last_day))


def _week_start(d: dt.datetime) -> dt.datetime:
    """Monday 00:00 of the week containing `d`."""
    day = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - dt.timedelta(days=day.weekday())


def is_allowed_day(d: dt.datetime | dt.date, mask: int | None) -> bool:
    if not mask or mask == 127:
        return True
    return bool(mask & (1 << d.weekday()))  # Monday = bit 0


async def next_run_at(t: dict[str, Any], *, _now: dt.datetime | None = None) -> dt.datetime | None:
    if t.get("is_random") and t.get("random_window_start") and t.get("random_window_end"):
        return await _next_random_fire(t, _now=_now)
    return compute_next_run(t, _now or now())


def compute_next_run(t: dict[str, Any], current: dt.datetime) -> dt.datetime | None:
    """Next FUTURE slot of a repeating task (missed slots are skipped, not replayed)."""
    kind = t.get("repeat_kind") or "once"
    if kind == "once":
        return None
    base: dt.datetime = t["run_at"]
    interval = max(1, int(t.get("repeat_interval") or 1))
    mask = (127 if t.get("days_mask") is None else int(t["days_mask"])) & 127

    if kind == "weekly" and mask != 127:
        # "Each selected weekday", `interval` counting whole weeks between blocks.
        cursor = base
        block = dt.timedelta(days=7 * interval)
        # Jump whole blocks (keeps weekday and week parity) when the base is long past.
        while cursor < current - block:
            cursor += block
        anchor = _week_start(cursor)
        for _ in range(7 * interval * 4):
            cursor = cursor + dt.timedelta(days=1)
            weeks_away = round((_week_start(cursor) - anchor).days / 7)
            if weeks_away % interval != 0:
                continue
            if not is_allowed_day(cursor, mask):
                continue
            if cursor <= current:
                continue
            return cursor
        return None

    if kind in ("minutely", "hourly"):
        step = dt.timedelta(minutes=interval) if kind == "minutely" else dt.timedelta(hours=interval)
        behind = current - base
        jumps = behind // step + 1 if behind > dt.timedelta(0) else 1
        nxt = base + jumps * step
    else:
        def step_once(d: dt.datetime) -> dt.datetime:
            if kind == "daily":
                return d + dt.timedelta(days=interval)
            if kind == "weekly":
                return d + dt.timedelta(days=7 * interval)
            if kind == "monthly":
                return _add_months(d, interval)
            return d

        nxt = step_once(base)
        i = 0
        while nxt <= current and i < 2000:
            nxt = step_once(nxt)
            i += 1

    if kind == "daily" and mask != 127:
        for _ in range(14):
            if is_allowed_day(nxt, mask):
                break
            nxt = nxt + dt.timedelta(days=1)
    return nxt


def _parse_hhmm(day: dt.datetime, hhmm: str) -> dt.datetime:
    parts = str(hhmm).split(":")
    h = int(parts[0]) if parts and parts[0].isdigit() else 0
    m = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def day_target_hash(parent_id: int, day: dt.date) -> int:
    """Stable non-negative pseudo-random value for a (chain, calendar day) — bit-exact port of the JS version."""
    key = parent_id * 100000 + day.year * 10000 + day.month * 100 + day.day
    h = (key & 0xFFFFFFFF) ^ 0x9E3779B1
    h = ((h ^ (h >> 15)) * 0x85EBCA6B) & 0xFFFFFFFF
    h = ((h ^ (h >> 13)) * 0xC2B2AE35) & 0xFFFFFFFF
    return (h ^ (h >> 16)) & 0xFFFFFFFF


async def _fires_today(parent_id: int, action: str, start: dt.datetime, end: dt.datetime) -> int:
    row = await db.q1(
        """SELECT COUNT(*) AS c FROM app_scheduled_tasks
            WHERE (id = %s OR parent_task_id = %s) AND action = %s AND status = 'done'
              AND executed_at >= %s AND executed_at <= %s""",
        (parent_id, parent_id, action, start, end),
    )
    return int((row or {}).get("c") or 0)


def _random_within_window(day: dt.datetime, start_hhmm: str, end_hhmm: str) -> dt.datetime:
    start = _parse_hhmm(day, start_hhmm)
    end = _parse_hhmm(day, end_hhmm)
    if end <= start:
        end += dt.timedelta(days=1)  # window crossing midnight
    span = int((end - start).total_seconds())
    return start + dt.timedelta(seconds=random.randrange(max(1, span)))


async def _next_random_fire(t: dict[str, Any], *, _now: dt.datetime | None = None) -> dt.datetime | None:
    """Vacation / presence simulation: `target` fires per window-day (deterministic per chain+day),
    spaced by a random gap; afterwards jump to a random time in the next allowed day's window."""
    gap_min = max(1, int(t["random_min_minutes"] if t.get("random_min_minutes") is not None else 8))
    gap_max = max(gap_min, int(t["random_max_minutes"] if t.get("random_max_minutes") is not None else max(gap_min, 30)))
    lo = max(1, int(t["vacation_min_per_day"] if t.get("vacation_min_per_day") is not None else 1))
    hi = max(lo, int(t["vacation_max_per_day"] if t.get("vacation_max_per_day") is not None else lo))

    current = _now or now()
    today = current.replace(hour=0, minute=0, second=0, microsecond=0)
    w_start = _parse_hhmm(today, t["random_window_start"])
    end_today = _parse_hhmm(today, t["random_window_end"])
    if end_today <= w_start:
        end_today += dt.timedelta(days=1)
        # After midnight but before today's start we are still in yesterday's window.
        if current < w_start:
            w_start -= dt.timedelta(days=1)
            end_today -= dt.timedelta(days=1)

    parent_id = t.get("parent_task_id") or t["id"]
    target = lo + day_target_hash(parent_id, w_start.date()) % (hi - lo + 1)
    fired = await _fires_today(parent_id, t["action"], w_start, end_today)

    minutes_remaining = (end_today - current).total_seconds() / 60
    if fired < target and minutes_remaining >= gap_min + 1 and is_allowed_day(current, t.get("days_mask")):
        gap = gap_min + random.randrange(gap_max - gap_min + 1)
        fire = current + dt.timedelta(minutes=gap)
        return end_today if fire > end_today else fire

    tomorrow = today + dt.timedelta(days=1)
    for i in range(14):
        day = tomorrow + dt.timedelta(days=i)
        if is_allowed_day(day, t.get("days_mask")):
            return _random_within_window(day, t["random_window_start"], t["random_window_end"])
    return None
