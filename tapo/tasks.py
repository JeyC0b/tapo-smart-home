"""Timers (`app_scheduled_tasks`): one-shot, repeating, on/off-for, multi-device, vacation mode.

A task that cannot reach its device is not failed outright: it stays
'pending' with a later `retry_at` (backoff 30 s, 1, 2, 5 min …) until the
attempt budget derived from the retry window is spent. A repeating task
enqueues its next occurrence exactly once, before anything else, so an
outage can never end a daily schedule. Automatic reverts ("on for N
minutes") use the much longer revert retry window.

The newest command wins. Every successful command stores when it was meant to
happen (`app_devices.last_command_at`); a retry or an overdue task that was
planned earlier leaves that device alone, so an old ON never lands after the
scheduled OFF. An automatic revert also gives way to a later revert of the same
device: overlapping "on for N minutes" windows end when the last one does. It
does not give way to commands that nobody has decided: another revert, or a
dependency. And a plain ON or OFF, by hand, by a timer or by a rule, decides
about the device from then on: what was to end later is dropped (`switch_for_good`).

Tasks that share a device run one after another in their planned order, all
others at the same time: one dead hub delays nobody else.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import random
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from . import db
from .logger import log
from .poller import command_light, command_set_state, is_permanent, last_decision, may_have_switched, poll_one
from .settings import get_number, get_setting
from .util import age_seconds, dumps, local_after, name_of, now, parse_json

TIMER_ACTIONS = ("on", "off", "toggle", "on_for", "off_for")
REPEAT_KINDS = ("once", "minutely", "hourly", "daily", "weekly", "monthly")

RETRY_BACKOFF_SECS = (30, 60, 120, 300)
DEFAULT_RETRY_MINUTES = 60
DEFAULT_REVERT_RETRY_MINUTES = 24 * 60
OVERRULED_SECS = 30      # a counter-action that a dependency or a stronger rule does not allow now is tried again after this time
JOIN_SECS = 300          # so late "on for N minutes" may come after another command that has switched the device on
WINDOW_GRACE_SECS = 120  # a vacation run may start this late after its window has closed
STAYS = "the device stays as it was before"  # see leads_nowhere

_log = logging.getLogger("tapo.tasks")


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


def task_devices(t: dict[str, Any]) -> list[int]:
    """All devices a row is about; for a retry only those that are still missing."""
    pinned = [_int_or_zero(x.get("d")) for x in _json_list(t.get("retry_targets")) if isinstance(x, dict)]
    ids = pinned or [_int_or_zero(x) for x in _json_list(t.get("device_ids"))]
    ids = [i for i in ids if i > 0]
    if not ids and t.get("device_id"):
        ids = [int(t["device_id"])]
    return list(dict.fromkeys(ids))


# ---------------------------------------------------------------- tick

_running: set[int] = set()              # rows that were started: carried out now, or waiting for their turn
_executing: set[int] = set()            # rows being carried out now
_tail: dict[int, asyncio.Task] = {}     # device → the last started run that touches it


async def run_due_scheduled_tasks(wait: bool = False) -> None:
    """Start everything that is due. The runs are detached; `wait` (tests) returns after they finished."""
    due = await db.q(
        """SELECT id, device_id, device_ids, retry_targets FROM app_scheduled_tasks
            WHERE status = 'pending' AND COALESCE(retry_at, run_at) <= NOW()
            ORDER BY run_at, id LIMIT 200"""
    )
    started = [_start(t) for t in due if t["id"] not in _running]
    if wait and started:
        await asyncio.wait(started)


def is_executing(task_id: int) -> bool:
    """The row has been read and is being carried out: too late to change it."""
    return task_id in _executing


def _start(t: dict[str, Any]) -> asyncio.Task:
    task_id, devices = t["id"], task_devices(t)
    before = {_tail[d] for d in devices if d in _tail}
    _running.add(task_id)

    async def run() -> None:
        try:
            if before:
                await asyncio.wait(before)
            await _run_due(task_id)
        finally:
            _running.discard(task_id)
            for d in devices:
                if _tail.get(d) is task:
                    del _tail[d]

    task = db.spawn(run, name=f"timer-{task_id}")
    for d in devices:
        _tail[d] = task
    return task


async def _run_due(task_id: int) -> None:
    _executing.add(task_id)
    try:
        # Read the row again: it may have been cancelled, edited or deleted while it waited for its turn.
        # FOR UPDATE waits for an edit that is just being saved.
        t = await db.q1(
            """SELECT * FROM app_scheduled_tasks
                WHERE id = %s AND status = 'pending' AND COALESCE(retry_at, run_at) <= NOW() FOR UPDATE""",
            (task_id,),
        )
        if not t:
            return
        try:
            await _run_one_task(t)
        except Exception as e:  # noqa: BLE001 - only bookkeeping can land here
            if db.is_connection_error(e) or db.error_code(e) is not None:
                raise  # says nothing about the device: the row stays due and runs again
            msg = (str(e) or type(e).__name__)[:500]
            await _finish(t, "failed", None, msg)
            await log("error", "scheduler", f"task #{task_id} failed", {"err": msg})
    except Exception as e:  # noqa: BLE001 - mostly the database is gone; the scheduler reports that
        _log.error("task #%s: %s", task_id, str(e) or type(e).__name__)
    finally:
        _executing.discard(task_id)


async def _finish(t: dict[str, Any], status: str, attempt: int | None, error: str | None) -> None:
    """Close a row, unless the user cancelled or re-scheduled it in the meantime."""
    await db.execute(
        """UPDATE app_scheduled_tasks
              SET status = %s, executed_at = NOW(), attempt_count = COALESCE(%s, attempt_count),
                  retry_at = NULL, retry_targets = NULL, error_message = %s
            WHERE id = %s AND status = 'pending' AND run_at = %s""",
        (status, attempt, error, t["id"], t["run_at"]),
    )


@dataclass
class _Outcome:
    device: int
    on: bool
    name: str
    error: Exception | None = None
    maybe: bool = False  # not confirmed, but it may have been switched (in this or an earlier attempt)
    restore: int | None = None  # brightness to give back before switching off (dimmed by a vacation run)

    def pin(self) -> dict[str, Any]:
        return {"d": self.device, "on": self.on, **({"maybe": True} if self.maybe else {}),
                **({"b": self.restore} if self.restore else {})}


async def _must_store(work: Any) -> None:
    """The next run and the automatic switch-off must not be lost: on any database error the row stays due (see _run_due)."""
    try:
        await work
    except Exception as e:  # noqa: BLE001
        if db.error_code(e) is None:
            raise
        raise ConnectionError(f"could not be stored: {e}") from e


async def _run_one_task(t: dict[str, Any]) -> None:
    attempt = int(t.get("attempt_count") or 0) + 1
    # 1) Keep a repeating chain alive FIRST so an outage never ends the schedule.
    await _must_store(_enqueue_next_occurrence(t))
    if attempt == 1:
        await _drop_older_retries(t)

    if is_vacation(t) and active_window(t, now(), WINDOW_GRACE_SECS) is None:
        # The server was down or the window was changed: no lights in the middle of the day.
        await _schedule_revert(t, await _maybe_lit(t))
        await _finish(t, "cancelled", attempt, "outside the time window")
        return
    late = bool(t.get("rule_id") and not t.get("is_revert"))  # a step "on" that a rule could not deliver
    if late and ((await get_setting("rules_enabled", "1")) != "1"
                 or not await db.q1("SELECT id FROM app_rules WHERE id = %s AND enabled = 1", (t["rule_id"],))):
        await _finish(t, "cancelled", attempt, "the rule was switched off")
        return
    if t["action"] in ("on_for", "off_for") and not (t.get("duration_minutes") or 0) > 0:
        # Rows of older versions: switching on without an end is not what "for N minutes" means.
        await _finish(t, "failed", attempt, "no duration is set")
        await log("error", "scheduler", f"task #{t['id']} ({t['action']}): no duration is set")
        return

    from .rules import belongs_to_running_chain
    targets = await _resolve_targets(t)
    if belongs_to_running_chain(t) or any(_under_way[x.device] for x in targets):
        return  # whether this row still counts depends on how that chain or command ends: asked again at the next tick
    with under_way([x.device for x in targets]):
        await _switch_targets(t, targets, attempt, late)


async def _switch_targets(t: dict[str, Any], targets: list[_Outcome], attempt: int, late: bool) -> None:
    stays = bool(t.get("is_revert")) and await leads_nowhere(t)
    wanted = await _still_wanted(t, targets) if not stays else []
    if wanted and (late or t.get("is_revert")) and not t.get("device_ids"):
        from .rules import objection
        if found := await objection(t):
            who, how = found
            await log("debug", "scheduler", f"task #{t['id']} ({t['action']}): overruled by {who}")
            # A dependency may allow a late step in a moment, when the other device was switched as well.
            waits = how != "lasting rule" and (not late or (
                how == "dependency" and age_seconds(t["run_at"]) < await _retry_window_secs(t)))
            if waits:  # until nobody objects. `run_at` stays: a command that comes meanwhile is newer than this one
                await db.execute("UPDATE app_scheduled_tasks SET retry_at = %s WHERE id = %s AND status = 'pending' AND run_at = %s",
                                 (local_after(OVERRULED_SECS), t["id"], t["run_at"]))
            else:
                await _give_brightness_back(targets)
                await _finish(t, "cancelled", attempt, "not allowed by a dependency" if how == "dependency" else "overruled by another rule")
            return
    await _give_brightness_back([x for x in targets if x not in wanted])  # the lamp stays on for a later run, but not dimmed any more
    if not wanted:
        reason = "the device no longer exists" if not targets else STAYS if stays else "superseded by a newer command"
        await _finish(t, "cancelled" if targets else "failed", attempt, reason)
        await log("info" if targets else "warn", "scheduler", f"task #{t['id']} ({t['action']}): {reason}")
        return
    if t["action"] == "toggle" and not t.get("retry_targets"):
        # Should the end of this run not be stored, the next attempt has to send the same states and not to toggle again.
        await db.execute("UPDATE app_scheduled_tasks SET retry_targets = %s WHERE id = %s AND status = 'pending' AND run_at = %s",
                         (dumps([x.pin() for x in wanted]), t["id"], t["run_at"]))

    timed = t["action"] in ("on_for", "off_for") or is_vacation(t)
    ended = {x.device: await ended_windows(x.device, "off" if x.on else "on") for x in wanted} if timed else {}
    results = await asyncio.gather(*(_switch(t, x) for x in wanted))
    await _conclude(t, attempt, results)
    # Devices that were switched, or may have been, have a counter-action of their own now or a retry that sees to it.
    await cancel_ends([row for x in results if x.maybe or x.error is None for row in ended.get(x.device, ())])


async def _conclude(t: dict[str, Any], attempt: int, results: list[_Outcome]) -> None:
    """Store what follows from an attempt: the counter-action, and a retry for what did not answer."""
    switched = [r for r in results if r.error is None]
    failed = [r for r in results if r.error is not None]
    late = bool(t.get("rule_id") and not t.get("is_revert"))

    # 2) Auto-revert for the devices that really switched in THIS attempt.
    await _must_store(_schedule_revert(t, switched))
    if not failed:
        await _finish(t, "done", attempt, None)
        await log("info", "scheduler",
                  f"task #{t['id']} executed ({t['action']})" + (f" after {attempt} attempts" if attempt > 1 else ""),
                  {"title": t["title"]} if t.get("title") else None)
        return

    # 3) Something did not answer — retry until the attempt budget is spent.
    err_text = " | ".join(f"{r.name}: {r.error or type(r.error).__name__}" for r in failed)[:500]
    again = [r for r in failed if not is_permanent(r.error)]
    max_attempts = max_attempts_for(await _retry_window_secs(t))
    names = [r.name for r in failed]
    if again and attempt < max_attempts:
        next_at = local_after(backoff_seconds(attempt))
        waits, _ = await db.execute(
            """UPDATE app_scheduled_tasks
                  SET attempt_count = %s, retry_at = %s, retry_targets = %s, error_message = %s
                WHERE id = %s AND status = 'pending' AND run_at = %s""",
            (attempt, next_at, dumps([r.pin() for r in again]), err_text, t["id"], t["run_at"]),
        )
        if not waits:
            await _schedule_revert(t, [r for r in failed if r.maybe])
            return
        # One line when it starts and one when it ends: a lamp can stay unplugged for a day. (A rule has reported its own step.)
        await log("warn" if attempt == 1 and not late else "debug", "scheduler",
                  f"task #{t['id']} ({t['action']}) attempt {attempt}/{max_attempts} failed — "
                  f"retrying at {next_at:%Y-%m-%d %H:%M:%S}", {"err": err_text, "devices": names})
        return

    # Given up. A device that may have received its ON must still get its OFF.
    await _must_store(_schedule_revert(t, [r for r in failed if r.maybe]))
    await _finish(t, "failed", attempt, err_text)
    await log("debug" if late else "error", "scheduler",
              f"task #{t['id']} ({t['action']}) gave up after {attempt} {'attempt' if attempt == 1 else 'attempts'}",
              {"err": err_text, "devices": names})


async def _drop_older_retries(t: dict[str, Any]) -> None:
    """The previous occurrence of the same timer is still chasing its device: this run takes over."""
    if t.get("is_revert"):
        return
    chain = t.get("parent_task_id") or t["id"]
    for old in await db.q(
        """SELECT * FROM app_scheduled_tasks
            WHERE status = 'pending' AND is_revert = 0 AND attempt_count > 0 AND id <> %s
              AND (id = %s OR parent_task_id = %s) AND run_at < %s""", (t["id"], chain, chain, t["run_at"]),
    ):
        await _schedule_revert(old, await _maybe_lit(old))
        await _cancel_pending("id = %s", (old["id"],), "superseded by the next run of the same timer")


async def give_up_retries(where: str, args: tuple[Any, ...]) -> None:
    """Somebody ends or re-plans runs that are being retried: what they may have switched on still gets its OFF."""
    for t in await db.q(f"SELECT * FROM app_scheduled_tasks WHERE status = 'pending' AND retry_targets IS NOT NULL AND is_revert = 0 AND {where}", args):
        await _schedule_revert(t, await _maybe_lit(t))


async def _maybe_lit(t: dict[str, Any]) -> list[_Outcome]:
    """Devices that an unfinished run may have switched on without a confirmation: whatever ends its
    retries, they still need their OFF."""
    return [x for x in await _resolve_targets(t) if x.maybe] if t.get("retry_targets") else []


async def _resolve_targets(t: dict[str, Any]) -> list[_Outcome]:
    """Existing devices to switch and their wanted state. A retry reuses the pinned list,
    so `toggle` cannot flip back and forth and vacation keeps its picked device."""
    ids = task_devices(t)
    if not ids:
        return []
    marks = ",".join(["%s"] * len(ids))

    async def load() -> dict[int, dict[str, Any]]:
        return {d["id"]: d for d in await db.q(
            f"SELECT id, hub_id, custom_name, tapo_alias, device_id, state, online FROM app_devices WHERE id IN ({marks})", ids)}

    devices = await load()
    pinned = {_int_or_zero(x.get("d")): x for x in _json_list(t.get("retry_targets")) if isinstance(x, dict)}
    if pinned:
        return [_Outcome(i, bool(pinned[i].get("on")), name_of(devices[i]), maybe=bool(pinned[i].get("maybe")),
                         restore=_int_or_zero(pinned[i].get("b")) or None) for i in ids if i in devices]

    present = [i for i in ids if i in devices]
    if is_vacation(t) and t.get("vacation_pick_one") and len(present) > 1:
        present = [random.choice(present)]
    if t["action"] == "toggle" and present:
        # Decide by the real state, not by the last poll: someone may have used the wall switch.
        await asyncio.gather(*(poll_one(h) for h in {devices[i]["hub_id"] for i in present} if h))
        devices = await load()
        present = [i for i in present if i in devices]
    lit = {i: devices[i].get("state") == 1 and bool(devices[i].get("online")) for i in present}
    out = []
    for i in present:
        if t["action"] != "toggle":
            on = t["action"] in ("on", "on_for")
        elif str(t.get("origin") or "").startswith("group:"):
            on = not any(lit.values())  # a group switches as one, like its button
        else:
            on = devices[i].get("state") != 1
        out.append(_Outcome(i, on, name_of(devices[i])))
    return out


async def _still_wanted(t: dict[str, Any], targets: list[_Outcome]) -> list[_Outcome]:
    """Without the devices for which something newer than this task was already decided."""
    if not targets:
        return []
    wants = {x.device: int(x.on) for x in targets}
    # What comes a few seconds after somebody else has switched the device on counts all the same: "for N minutes" has a time
    # of its own, and a plain "on" of a person ends the time of the others.
    by_person = not (t.get("rule_id") or t.get("is_revert") or is_vacation(t))
    joins = (t["action"] in ("on_for", "off_for") or by_person and t["action"] in ("on", "off")) and (
        not t.get("attempt_count") and age_seconds(t["run_at"]) < JOIN_SECS)
    # (A command in the future: the clock went back. It says nothing about what is newer.)
    commanded = await db.q(
        f"SELECT id, state, last_command_at FROM app_devices WHERE id IN ({','.join(['%s'] * len(wants))}) AND last_command_at > %s AND last_command_at <= %s",
        (*wants, t["run_at"], now()))
    if is_end(t) or not t.get("rule_id"):  # but a step that a rule could not deliver must not come after the end of its own time either
        commanded = [r for r in commanded if (last_decision(r["id"], r["last_command_at"]) or t["run_at"]) > t["run_at"]]
    newer = {r["id"] for r in commanded if not (joins and r["state"] == wants[r["id"]])}
    if is_end(t):
        for other in await db.q(
            """SELECT device_id, device_ids, retry_targets, base_state FROM app_scheduled_tasks
                WHERE status = 'pending' AND is_revert = 1 AND action = %s AND id <> %s AND run_at > %s""",
            (t["action"], t["id"], t["run_at"]),
        ):
            newer.update(task_devices(other) if same_group(t, other) else ())
    return [x for x in targets if x.device not in newer]


async def _switch(t: dict[str, Any], x: _Outcome) -> _Outcome:
    for_good = t["action"] in ("on", "off", "toggle") and not (t.get("rule_id") or t.get("is_revert") or is_vacation(t))
    try:
        if not x.on:
            await _give_brightness_back([x])
        if for_good:
            await _switch_for_good(x.device, x.on, at=t["run_at"])
        else:
            await command_set_state(x.device, x.on, at=t["run_at"], is_end=is_end(t))
        x.maybe = False
    except Exception as e:  # noqa: BLE001
        x.error, x.maybe = e, x.maybe or may_have_switched(e)
    if x.error is None and x.on:
        await _maybe_dim(t, x)
    try:
        await db.execute(
            "INSERT INTO app_task_runs (task_id, device_id, action, result, error_message) VALUES (%s,%s,%s,%s,%s)",
            (t["id"], x.device, t["action"], "ok" if x.error is None else "error",
             None if x.error is None else (str(x.error) or type(x.error).__name__)[:500]),
        )
    except Exception:  # noqa: BLE001 - the timer was deleted meanwhile; the switch itself still counts
        pass
    return x


async def _maybe_dim(t: dict[str, Any], x: _Outcome) -> None:
    """Vacation: optionally dim a bulb on turn-on (best effort); its switch-off gives the brightness back."""
    chance = t.get("vacation_dim_chance") or 0
    if not is_vacation(t) or not chance or random.random() * 100 >= chance:
        return
    try:
        if await db.q1("SELECT id FROM app_scheduled_tasks WHERE status = 'pending' AND is_revert = 1 AND action = 'off'"
                       " AND device_id = %s LIMIT 1", (x.device,)):
            return  # an earlier run has lit it and may have dimmed it: only that one knows how bright it was
        dev = await db.q1("SELECT capabilities, brightness FROM app_devices WHERE id = %s", (x.device,))
        if dev and (parse_json(dev.get("capabilities"), {}) or {}).get("brightness"):
            await command_light(x.device, brightness=20 + random.randrange(60))
            x.restore = dev.get("brightness")
    except Exception:  # noqa: BLE001
        pass


async def _give_brightness_back(targets: list[_Outcome]) -> None:
    """Lamps that a vacation run has dimmed: when it is over, and also when they stay on after it."""
    for x in targets:
        try:
            if x.restore:
                await command_light(x.device, brightness=x.restore, only_lit=True)
        except Exception:  # noqa: BLE001 - switching off is what matters
            pass


async def _schedule_revert(t: dict[str, Any], switched: list[_Outcome]) -> None:
    minutes = 0
    if t["action"] in ("on_for", "off_for"):
        minutes = int(t.get("duration_minutes") or 0)
    elif is_vacation(t) and t["action"] == "on":
        lo, hi = t.get("vacation_min_duration_min"), t.get("vacation_max_duration_min")
        if lo and hi and hi >= lo:
            minutes = random.randint(int(lo), int(hi))
    if not switched or minutes <= 0:
        return
    on, run_at = t["action"] == "off_for", local_after(minutes * 60)
    for x in switched:  # a row for each device: somebody may end the window of one of them, and none waits for another
        await store_end(
            x.device, "on" if on else "off", run_at, title=t.get("title"), parent_task_id=t.get("parent_task_id") or t["id"],
            rule_id=t.get("rule_id"), targets=[_Outcome(x.device, on, x.name, restore=x.restore).pin()] if x.restore else None)


_COPIED = ("device_id", "device_ids", "action", "note", "title", "repeat_kind", "repeat_interval", "repeat_day",
           "repeat_until", "days_mask", "is_random", "random_window_start", "random_window_end",
           "random_min_minutes", "random_max_minutes", "duration_minutes",
           "vacation_min_per_day", "vacation_max_per_day", "vacation_min_duration_min", "vacation_max_duration_min",
           "vacation_pick_one", "vacation_dim_chance")


async def _enqueue_next_occurrence(t: dict[str, Any]) -> None:
    if t.get("next_created") or (t.get("repeat_kind") == "once" and not is_vacation(t)):
        return
    nxt = await next_run_at(t)
    if nxt is not None and t.get("repeat_until") and nxt > t["repeat_until"]:
        nxt = None

    async def run(c: db.TxConn) -> None:
        # Claim the slot first: the UPDATE is the lock against duplicates. (Another run_at: it was skipped.)
        claimed, _ = await c.execute(
            """UPDATE app_scheduled_tasks SET next_created = 1
                WHERE id = %s AND next_created = 0 AND status = 'pending' AND run_at = %s""",
            (t["id"], t["run_at"]),
        )
        if claimed and nxt is not None:
            await c.execute(
                f"""INSERT INTO app_scheduled_tasks (run_at, parent_task_id, {', '.join(_COPIED)})
                    VALUES (%s,%s,{','.join(['%s'] * len(_COPIED))})""",
                (nxt, t.get("parent_task_id") or t["id"], *(t.get(k) for k in _COPIED)),
            )

    await db.tx(run)


# ---------------------------------------------------------------- scheduling API

async def schedule_in(device_id: int, seconds: float, action: str, note: str | None = None, **kw: Any) -> int:
    """Schedule on/off in N seconds (a countdown kept by the app, not the device)."""
    return await schedule_at(device_id, action, local_after(seconds), note, **kw)


async def schedule_at(device_id: int, action: str, run_at: dt.datetime, note: str | None = None, *,
                      parent_task_id: int | None = None, title: str | None = None, device_ids: list[int] | None = None,
                      is_revert: bool = False, base_state: int | None = None, rule_id: int | None = None, origin: str | None = None,
                      targets: list[dict[str, Any]] | None = None, retry_at: dt.datetime | None = None) -> int:
    _, task_id = await db.execute(
        """INSERT INTO app_scheduled_tasks
             (device_id, device_ids, action, run_at, note, title, parent_task_id, is_revert, base_state, rule_id, origin, retry_targets, retry_at)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
        (device_id, dumps(device_ids) if device_ids and len(device_ids) > 1 else None, action,
         run_at.replace(microsecond=0), note, title, parent_task_id, 1 if is_revert else 0, base_state, rule_id, origin,
         dumps(targets) if targets else None, retry_at),
    )
    return task_id


async def _cancel_pending(where: str, args: tuple[Any, ...], reason: str) -> int:
    n, _ = await db.execute(
        f"""UPDATE app_scheduled_tasks SET status = 'cancelled', executed_at = NOW(), retry_at = NULL,
                   retry_targets = NULL, error_message = %s
             WHERE status = 'pending' AND {where}""",
        (reason, *args),
    )
    return n


async def start_countdown(origin: str, device_ids: list[int], seconds: float, action: str,
                          title: str | None = None) -> tuple[int, dt.datetime]:
    """Countdown of a card (origin 'device:<id>' / 'group:<id>').

    It replaces a pending one with the same action; "on in 15 minutes" and "off in 60" go together.
    """
    run_at = local_after(seconds)
    task_id = await schedule_at(device_ids[0], action, run_at, title=title, device_ids=device_ids, origin=origin)
    await _cancel_pending("origin = %s AND action = %s AND id < %s", (origin, action, task_id), "replaced by a newer countdown")
    return task_id, run_at


async def cancel_countdown(origin: str, task_id: int | None = None) -> int:
    """Cancel one countdown of a card, or all of them."""
    if task_id:
        return await _cancel_pending("origin = %s AND id = %s", (origin, task_id), "cancelled on the card")
    return await _cancel_pending("origin = %s", (origin,), "cancelled on the card")


async def pending_countdowns() -> dict[str, list[dict[str, Any]]]:
    """origin → [{id, action, run_at}] of the countdowns that are still running."""
    out: dict[str, list[dict[str, Any]]] = {}
    for r in await db.q("SELECT id, origin, action, run_at FROM app_scheduled_tasks"
                        " WHERE status = 'pending' AND origin IS NOT NULL ORDER BY run_at, id"):
        out.setdefault(r.pop("origin"), []).append(r)
    return out


async def cancel_rule_tasks(rule_id: int, device_id: int, keep: int = 0) -> int:
    """Drop what a rule still has queued for a device (counter-actions, retries): its newest step replaces it."""
    return await _cancel_pending("rule_id = %s AND device_id = %s AND id <> %s", (rule_id, device_id, keep),
                                 "replaced by the same rule")


async def pending_of_device(device_id: int) -> list[dict[str, Any]]:
    """What is stored for a device by rules (all of it) and by timers (their counter-actions)."""
    return await db.q("SELECT id, rule_id, device_id, action, is_revert, base_state, run_at FROM app_scheduled_tasks WHERE status = 'pending'"
                      " AND device_id = %s AND device_ids IS NULL AND action IN ('on', 'off') AND (is_revert = 1 OR rule_id IS NOT NULL)", (device_id,))


async def cancel_rows(ids: list[int], reason: str) -> None:
    if ids := [i for i in ids if i]:
        await _cancel_pending(f"id IN ({','.join(['%s'] * len(ids))})", tuple(ids), reason)


async def cancel_ends(rows: list[dict[str, Any]], restore: bool = True) -> None:
    """Stored counter-actions that do not count any more, because the device was switched for good or for another time.
    `restore`: a lamp that is on gets back the brightness that a vacation run has changed."""
    from .rules import end_cancelled
    if not rows:
        return
    dimmed = await _dimmed(f"id IN ({','.join(['%s'] * len(rows))})", [r["id"] for r in rows]) if restore else []
    await cancel_rows([r["id"] for r in rows], "superseded by a newer command")
    for r in rows:
        if r["rule_id"]:
            end_cancelled(r["rule_id"], r["device_id"])
    await _give_brightness_back(dimmed)


async def _dimmed(where: str, args: Any) -> list[_Outcome]:
    """The lamps that one of these counter-actions is to give their brightness back."""
    rows = await db.q(f"SELECT device_id, retry_targets FROM app_scheduled_tasks WHERE status = 'pending' AND retry_targets IS NOT NULL AND {where}", args)
    return [_Outcome(r["device_id"], True, "", restore=_int_or_zero(x.get("b")))
            for r in rows for x in _json_list(r["retry_targets"]) if isinstance(x, dict) and x.get("b")]


async def drop_steps(device_id: int, rule_id: int | None = None) -> None:
    """"Off" was decided: an "on" that a rule (this one, or any) could not deliver before must not arrive any more."""
    await _cancel_pending("device_id = %s AND is_revert = 0 AND rule_id IS NOT NULL AND rule_id = COALESCE(%s, rule_id)",
                          (device_id, rule_id), "superseded by a newer command")


async def make_due(rule_id: int, device_id: int, action: str) -> None:
    """A stored counter-action whose time has come, but which is overruled at the moment (see _run_one_task)."""
    due = now() + dt.timedelta(seconds=1)  # after a step that was handed over in the same second
    await db.execute("UPDATE app_scheduled_tasks SET run_at = %s WHERE status = 'pending' AND is_revert = 1 AND run_at > %s"
                     " AND rule_id = %s AND device_id = %s AND action = %s", (due, due, rule_id, device_id, action))


async def end_rule_chain(rule_id: int, counter_actions: list[int]) -> None:
    """A chain was stopped early: carry out its stored counter-actions now and give up its undelivered steps."""
    await _cancel_pending("rule_id = %s AND is_revert = 0", (rule_id,), "the rule was switched off")
    if counter_actions:
        await db.execute(
            f"""UPDATE app_scheduled_tasks SET run_at = %s
                 WHERE status = 'pending' AND id IN ({','.join(['%s'] * len(counter_actions))})""",
            (now(), *counter_actions))


async def skip_next_run(t: dict[str, Any]) -> dt.datetime | bool | None:
    """Move a repeating timer past its next run. None when nothing would be left of it, False when it runs already."""
    after = max(now(), t["run_at"])
    if is_vacation(t):
        window = active_window(t, t["run_at"])
        nxt = await next_vacation_run(t, max(after, window[1]) if window else after)
    else:
        nxt = compute_next_run(t, after)
    if nxt is None or (t.get("repeat_until") and nxt > t["repeat_until"]):
        return None
    moved, _ = await db.execute(
        """UPDATE app_scheduled_tasks SET run_at = %s, attempt_count = 0, retry_at = NULL, retry_targets = NULL,
                  error_message = NULL
            WHERE id = %s AND status = 'pending' AND next_created = 0 AND run_at = %s""", (nxt, t["id"], t["run_at"]))
    return nxt if moved else False


# ---------------------------------------------------------------- windows ("on for N minutes")
#
# The counter-action of a rule is stored before its command is sent, and is deleted again when the command
# was not sent after all. In between nobody can tell which of the stored rows count: they are left alone.
# And whoever finds the device in the wanted state meanwhile must not rely on that.
#
# Overlapping windows of one device end when the last one does: a switch-off gives way to a later one
# (_still_wanted). That must not hold for a window which somebody has ended by switching the device off,
# or "on for 10 minutes" would last as long as the four hours that were cancelled by hand before.
#
# Windows in both directions: "on for an hour", and meanwhile "off for an hour". When both are over, the
# device is where it was before the first of them. Every end of such a group has that state in `base_state`,
# and one that leads away from it is only carried out while another window still wants that (leads_nowhere).
# (When only such an end is left of a group, the device is in its state for good, and a new group begins.)

_under_way: Counter[int] = Counter()  # device → commands that are not done yet
_on_its_way: set[tuple[int, int]] = set()  # rule and device whose counter-action is stored, while its command has not arrived yet


@contextmanager
def under_way(device_ids: list[int]) -> Iterator[None]:
    """Around the command of a rule or a timer, the decision that leads to it and the bookkeeping that depends on its outcome."""
    _under_way.update(device_ids)
    try:
        yield
    finally:
        _under_way.subtract(device_ids)
        for d in device_ids:
            if _under_way[d] <= 0:
                del _under_way[d]


@contextmanager
def on_its_way(rule_id: int, device_id: int) -> Iterator[None]:
    """Around a command of a rule and the storing of its counter-action."""
    _on_its_way.add((rule_id, device_id))
    try:
        yield
    finally:
        _on_its_way.discard((rule_id, device_id))


def is_under_way(device_id: int, own: int = 0) -> bool:
    """Is somebody switching the device, or about to decide about it (besides `own` commands of the caller)?"""
    return _under_way[device_id] > own


async def store_end(device_id: int, action: str, run_at: dt.datetime, *, base_state: int | None = None, rule_id: int | None = None, **kw: Any) -> int:
    """Store the counter-action of a window that begins now. Either the device goes back for good then, or this window
    interrupts one in the other direction, whose own end leads to where the device belongs (or did so when this rule began).
    `base_state`: known already, because the device is in its state for the time of other windows."""
    if base_state is None:
        back = int(action == "on")
        interrupts = await db.q1("SELECT id FROM app_scheduled_tasks WHERE status = 'pending' AND is_revert = 1 AND device_id = %s AND base_state = %s"
                                 " AND (action = %s OR rule_id = %s) LIMIT 1", (device_id, 1 - back, "off" if back else "on", rule_id))
        base_state = 1 - back if interrupts or await _is_unconfirmed(device_id, bool(back)) else back
    return await schedule_at(device_id, action, run_at, is_revert=True, base_state=base_state, rule_id=rule_id, **kw)


async def _is_unconfirmed(device_id: int, on: bool) -> bool:
    """Has a timer perhaps switched the device for some minutes, and is still trying? Then the end of its window is not stored yet."""
    return any(p.get("maybe") and p.get("d") == device_id and p.get("on") == on for t in await db.q(
        "SELECT retry_targets FROM app_scheduled_tasks WHERE status = 'pending' AND is_revert = 0 AND retry_targets IS NOT NULL"
        " AND (action IN ('on_for', 'off_for') OR is_random = 1)") for p in _json_list(t["retry_targets"]) if isinstance(p, dict))


def same_group(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """Do these counter-actions belong to windows that overlap? (Unknown for rows of an older version.)"""
    return not a or not b or None in (a.get("base_state"), b.get("base_state")) or a["base_state"] == b["base_state"]


def is_end(t: dict[str, Any]) -> bool:
    """Is this row such a counter-action? Not when it is a plain "off" that a rule could not deliver (see rules._hand_over)."""
    return t.get("base_state") is not None or bool(t.get("is_revert") and not t.get("rule_id"))


async def leads_nowhere(t: dict[str, Any], at: dt.datetime | None = None) -> bool:
    """Would this counter-action (now, or `at` that time) bring the device into a state that it only had for some minutes, and
    these are over meanwhile?"""
    from .rules import is_later
    back = int(t["action"] == "on")
    return t.get("base_state") == 1 - back and not any(is_later(other, at) for other in await db.q(
        "SELECT id, is_revert, run_at FROM app_scheduled_tasks WHERE status = 'pending' AND is_revert = 1 AND device_id = %s AND action = %s",
        (t["device_id"], "off" if back else "on")))


async def end_dropped(t: dict[str, Any]) -> None:
    """Somebody has cancelled this counter-action on the Timers page: the state that it was to end is one for good now, and
    what switches the device back to it later does so in any case."""
    from .rules import end_cancelled
    if t["rule_id"]:
        end_cancelled(t["rule_id"], t["device_id"])
    await db.execute("UPDATE app_scheduled_tasks SET base_state = %s WHERE status = 'pending' AND is_revert = 1 AND base_state IS NOT NULL"
                     " AND device_id = %s AND action = %s", (int(t["action"] == "off"), t["device_id"], "on" if t["action"] == "off" else "off"))


async def decided(device_id: int, on: bool, restore: bool = True) -> None:
    """The device was switched for good. What was to end later does not count any more, neither does what the rules wanted from
    it until now. A command that is on its way may still arrive after this one: its end stays, and ends in the new state."""
    from .rules import forget
    windows = await db.q("SELECT id, rule_id, device_id, action FROM app_scheduled_tasks WHERE status = 'pending' AND is_revert = 1"
                         " AND device_id = %s AND device_ids IS NULL", (device_id,))
    kept = [w for w in windows if (w["rule_id"], device_id) in _on_its_way]
    await cancel_ends([w for w in windows if w not in kept], restore)
    if kept:
        await db.execute(f"UPDATE app_scheduled_tasks SET base_state = %s WHERE base_state IS NOT NULL AND id IN ({','.join(['%s'] * len(kept))})",
                         (int(on), *(w["id"] for w in kept)))
    forget(device_id, int(not on))


async def switch_for_good(device_id: int, on: bool) -> None:
    """The command of a person, or of a rule that says "on" or "off" and nothing about a time."""
    with under_way([device_id]):
        await _switch_for_good(device_id, on, at=now())


async def _switch_for_good(device_id: int, on: bool, at: dt.datetime) -> None:
    if not on:
        await _give_brightness_back(await _dimmed("device_id = %s AND is_revert = 1", (device_id,)))
    await command_set_state(device_id, on, at=at)
    try:
        await decided(device_id, on)
    except Exception as e:  # noqa: BLE001 - the device was switched, that is what the caller wants to know
        _log.error("device #%s: %s", device_id, str(e) or type(e).__name__)


async def ended_windows(device_id: int, action: str) -> list[dict[str, Any]]:
    """Stored counter-actions of windows that are over: the device already is in the state they lead to.

    To be called inside `under_way()`. None are reported while another command is under way as well: the
    device may still be off because that one has not arrived yet. Nor those of a rule whose step "on" the
    timers still try to deliver.
    """
    rows = await db.q(
        """SELECT t.id, t.rule_id, t.device_id FROM app_scheduled_tasks t JOIN app_devices d ON d.id = t.device_id
             LEFT JOIN app_scheduled_tasks late ON late.status = 'pending' AND late.rule_id = t.rule_id AND late.device_id = t.device_id
                                               AND late.base_state IS NULL AND late.action <> t.action
            WHERE t.device_id = %s AND t.status = 'pending' AND t.is_revert = 1 AND t.device_ids IS NULL
              AND t.action = %s AND d.state = %s AND late.id IS NULL""", (device_id, action, int(action == "on")))
    return rows if _under_way[device_id] <= 1 else []


async def restart_window(task_id: int, seconds: float) -> None:
    """"For N minutes" begins (again) now: the command has arrived (a busy hub can take minutes), or the rule is still true."""
    await db.execute("""UPDATE app_scheduled_tasks SET run_at = %s, attempt_count = 0, retry_at = NULL, retry_targets = NULL, error_message = NULL
                         WHERE id = %s AND status = 'pending'""", (local_after(seconds), task_id))


# ---------------------------------------------------------------- next occurrence

def _add_months(d: dt.datetime, n: int, wanted_day: int | None = None) -> dt.datetime:
    """Add months, clamping to the last day of the target month (31 Jan + 1 → 28/29 Feb).

    `wanted_day` is the day the timer was created for: after a short month it returns to it.
    """
    month_index = d.month - 1 + n
    year, month = d.year + month_index // 12, month_index % 12 + 1
    if month == 12:
        last_day = 31
    else:
        last_day = (dt.date(year, month + 1, 1) - dt.timedelta(days=1)).day
    return d.replace(year=year, month=month, day=min(wanted_day or d.day, last_day))


def _week_start(d: dt.datetime) -> dt.datetime:
    """Monday 00:00 of the week containing `d`."""
    day = d.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - dt.timedelta(days=day.weekday())


def is_allowed_day(d: dt.datetime | dt.date, mask: int | None) -> bool:
    if not mask or mask == 127:
        return True
    return bool(mask & (1 << d.weekday()))  # Monday = bit 0


async def next_run_at(t: dict[str, Any], *, _now: dt.datetime | None = None) -> dt.datetime | None:
    if is_vacation(t):
        return await next_vacation_run(t, _now or now())
    return compute_next_run(t, _now or now())


async def plan_first_run(t: dict[str, Any], current: dt.datetime | None = None,
                         exclude_id: int = 0) -> dt.datetime | None:
    """When a timer that was just created or re-scheduled runs first (`t` = its column values).

    A repeating timer whose entered time has already passed starts at its next slot instead of
    right away, and never on a weekday that is not selected. A one-shot time is returned as it is.
    """
    current = current or now()
    if is_vacation(t):
        return await next_vacation_run(t, current, exclude_id=exclude_id)
    run_at: dt.datetime = t["run_at"]
    kind = t.get("repeat_kind") or "once"
    if kind == "once":
        return run_at
    if run_at < current - dt.timedelta(seconds=60):
        return compute_next_run(t, current)
    if kind in ("daily", "weekly"):
        for _ in range(7):
            if is_allowed_day(run_at, t.get("days_mask")):
                break
            run_at += dt.timedelta(days=1)
    return run_at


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
                return _add_months(d, interval, t.get("repeat_day"))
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


# ---------------------------------------------------------------- vacation / presence simulation

def is_vacation(t: dict[str, Any]) -> bool:
    return bool(t.get("is_random") and t.get("random_window_start") and t.get("random_window_end"))


def _parse_hhmm(day: dt.datetime, hhmm: str) -> dt.datetime:
    parts = str(hhmm).split(":")
    h = int(parts[0]) if parts and parts[0].isdigit() else 0
    m = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def _window_of(t: dict[str, Any], day: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    """The window that opens on `day`; one that crosses midnight belongs to the day it opens on."""
    start = _parse_hhmm(day, t["random_window_start"])
    end = _parse_hhmm(day, t["random_window_end"])
    return start, end if end > start else end + dt.timedelta(days=1)


def active_window(t: dict[str, Any], current: dt.datetime, grace: int = 0) -> tuple[dt.datetime, dt.datetime] | None:
    """The allowed window `current` falls into (up to `grace` seconds after it closed), or None."""
    midnight = current.replace(hour=0, minute=0, second=0, microsecond=0)
    for day in (midnight, midnight - dt.timedelta(days=1)):
        start, end = _window_of(t, day)
        if start <= current < end + dt.timedelta(seconds=grace) and is_allowed_day(day, t.get("days_mask")):
            return start, end
    return None


def day_target_hash(parent_id: int, day: dt.date) -> int:
    """Stable non-negative pseudo-random value for a (chain, calendar day) — bit-exact port of the JS version."""
    key = parent_id * 100000 + day.year * 10000 + day.month * 100 + day.day
    h = (key & 0xFFFFFFFF) ^ 0x9E3779B1
    h = ((h ^ (h >> 15)) * 0x85EBCA6B) & 0xFFFFFFFF
    h = ((h ^ (h >> 13)) * 0xC2B2AE35) & 0xFFFFFFFF
    return (h ^ (h >> 16)) & 0xFFFFFFFF


async def _runs_in_window(chain_id: int, start: dt.datetime, end: dt.datetime, exclude_id: int) -> int:
    """Runs of the timer that belong to this window: also failed ones and those that the next one has ended while they
    were being retried, or a dead lamp would never let it rest."""
    if not chain_id:
        return 0
    row = await db.q1(
        """SELECT COUNT(*) AS c FROM app_scheduled_tasks
            WHERE (id = %s OR parent_task_id = %s) AND is_revert = 0 AND (status <> 'cancelled' OR attempt_count > 0)
              AND id <> %s AND run_at >= %s AND run_at <= %s""",
        (chain_id, chain_id, exclude_id, start, end),
    )
    return int((row or {}).get("c") or 0)


def _int_or(value: Any, default: int) -> int:
    return default if value is None else int(value)


async def next_vacation_run(t: dict[str, Any], current: dt.datetime, *, exclude_id: int = 0) -> dt.datetime | None:
    """`target` runs per window (deterministic per timer and day), spaced by a random gap; after
    them a random time in the next allowed window."""
    gap_min = max(1, _int_or(t.get("random_min_minutes"), 8))
    gap_max = max(gap_min, _int_or(t.get("random_max_minutes"), max(gap_min, 30)))
    lo = max(1, _int_or(t.get("vacation_min_per_day"), 1))
    hi = max(lo, _int_or(t.get("vacation_max_per_day"), lo))

    window = active_window(t, current)
    if window:
        start, end = window
        chain_id = t.get("parent_task_id") or t.get("id") or 0
        target = lo + day_target_hash(chain_id, start.date()) % (hi - lo + 1)
        minutes_left = int((end - current).total_seconds() // 60)
        if minutes_left > gap_min and await _runs_in_window(chain_id, start, end, exclude_id) < target:
            return current + dt.timedelta(minutes=random.randint(gap_min, min(gap_max, minutes_left - 1)))

    day = current.replace(hour=0, minute=0, second=0, microsecond=0)
    for i in range(15):
        start, end = _window_of(t, day + dt.timedelta(days=i))
        if start > current and is_allowed_day(start, t.get("days_mask")):
            return start + dt.timedelta(seconds=random.randrange(max(1, int((end - start).total_seconds()))))
    return None
