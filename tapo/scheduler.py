"""Background loops of the (single) server process.

* master tick (10 s, first after 3 s): polls the hubs whose interval has
  elapsed, in parallel, then evaluates the rules. Interval of a hub = the shortest
  one its devices ask for (device override, else hub override, else global),
  floored at 30 s. A hub that has been offline for a while is polled less often
  (at most every 5 minutes).
  Rules that depend on the time of day are also evaluated once a minute without a poll.
* task tick (10 s): starts due timers.
* widget tick (15 s): HTTP widget cache refresh.
* retention (1 min after start, then hourly): prunes logs, readings, task
  runs, finished timers and expired admin sessions.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from . import db, poller
from .auth import purge_expired_sessions
from .config import config
from .logger import log, log_throttled, reset_throttle
from .rules import evaluate_rules, needs_clock
from .settings import DEFAULTS, get_number, get_setting
from .tasks import run_due_scheduled_tasks
from .widget_cache import refresh_due_widgets

GLOBAL_FLOOR_SECS = 30
DEFAULT_POLL_SECS = 180
OFFLINE_BACKOFF_CAP = 300
MAX_PARALLEL_TICKS = 3
TICK_SECS = 10
RULES_CLOCK_SECS = 40  # checked every 10 s, and a poll may come in between: at least once in every minute

_log = logging.getLogger("tapo.scheduler")


async def global_poll_interval() -> int:
    return max(GLOBAL_FLOOR_SECS, int(await get_number("poll_interval_seconds", DEFAULT_POLL_SECS)))


def effective_interval(wanted_secs: float, fail_streak: int = 0, offline_after: int = 3) -> int:
    eff = max(GLOBAL_FLOOR_SECS, int(wanted_secs))
    if fail_streak >= offline_after:
        k = fail_streak - offline_after + 1
        eff = min(eff * 2 ** min(k, 10), max(eff, OFFLINE_BACKOFF_CAP))
    return eff


async def _prune(table: str, column: str, days: float, extra_where: str = "") -> None:
    """Delete rows older than `days` in batches; `days <= 0` keeps everything.
    Table/column (or expression)/extra_where are literals from this module — never user input."""
    if days <= 0:
        return
    cutoff = dt.datetime.now().replace(microsecond=0) - dt.timedelta(days=days)
    total = 0
    where = f"{column} < %s" + (f" AND {extra_where}" if extra_where else "")
    for _ in range(50):
        n, _ = await db.execute(f"DELETE FROM {table} WHERE {where} ORDER BY {column} LIMIT 5000", (cutoff,))
        total += n
        if n < 5000:
            break
    if total:
        await log("debug", "scheduler", f"retention: pruned {total} rows from {table}")


class Scheduler:
    def __init__(self) -> None:
        self._tasks: list[asyncio.Task] = []
        self._polling: set[int] = set()
        self._ticks_in_flight = 0
        self._rules_running = False
        self._rules_pending = False
        self._rules_at = 0.0
        self._db_down = False
        self.started = False
        self.last_poll: dt.datetime | None = None
        self.last_task_tick: dt.datetime | None = None

    # ---- lifecycle

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        try:
            secs = await global_poll_interval()
            rules_on = (await get_setting("rules_enabled", "1")) == "1"
            await log("info", "scheduler",
                      f"started — poll interval {secs} s, minimum {GLOBAL_FLOOR_SECS} s, "
                      f"rules {'enabled' if rules_on else 'disabled'}")
            await self._check_clock()
        except Exception as e:  # noqa: BLE001 - the loops below retry on their own
            _log.error("scheduler start: database not available (%s) — will keep retrying", e)
        self._tasks = [
            asyncio.create_task(self._every(10, self._spawn_master_tick, first_delay=3), name="tapo-master"),
            asyncio.create_task(self._every(10, self._task_tick), name="tapo-tasks"),
            asyncio.create_task(self._every(15, self._widget_tick), name="tapo-widgets"),
            asyncio.create_task(self._every(3600, self._retention_tick, first_delay=60), name="tapo-retention"),
        ]

    async def stop(self) -> None:
        for t in self._tasks:
            t.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        self.started = False

    async def _every(self, interval: float, fn: Callable[[], Awaitable[Any]], first_delay: float | None = None) -> None:
        await asyncio.sleep(interval if first_delay is None else first_delay)
        while True:
            started = time.monotonic()
            try:
                await fn()
                await self._db_ok()
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - a loop must never die
                await self._report(getattr(fn, "__name__", "tick"), e)
            await asyncio.sleep(max(0.5, interval - (time.monotonic() - started)))

    async def _report(self, what: str, e: Exception) -> None:
        if db.is_connection_error(e):
            # All loops fail at once and every few seconds: one line is enough.
            self._db_down = True
            await log_throttled("db-down", 600, "error", "scheduler", "the database is not reachable — trying again",
                                {"err": str(e) or type(e).__name__})
        else:
            await log("error", "scheduler", f"{what} failed", {"err": str(e) or type(e).__name__})

    async def _db_ok(self) -> None:
        if self._db_down:
            self._db_down = False
            reset_throttle("db-down")
            await log("info", "scheduler", "the database is reachable again")

    async def _check_clock(self) -> None:
        if config.db_engine == "sqlite":
            return  # a file has no clock of its own
        try:
            row = await db.q1("SELECT NOW() AS n")
            skew = abs((row["n"] - dt.datetime.now()).total_seconds())
            if skew > 120:
                await log("warn", "scheduler",
                          f"database clock differs from this server by {skew:.0f} s — timers and rule "
                          "windows use the database time; check the time zone / NTP of both machines")
        except Exception as e:  # noqa: BLE001
            await log("warn", "scheduler", "could not compare database time", {"err": str(e)})

    # ---- polling

    async def _spawn_master_tick(self) -> None:
        # A tick runs detached (like setInterval) so one slow hub never delays the others;
        # each hub is single-flight and the number of overlapping ticks is capped.
        if self._ticks_in_flight >= MAX_PARALLEL_TICKS:
            return
        self._ticks_in_flight += 1

        async def run() -> None:
            try:
                await self._master_tick()
            except Exception as e:  # noqa: BLE001
                await self._report("master tick", e)
            finally:
                self._ticks_in_flight -= 1

        db.spawn(run, name="tapo-master-tick")

    async def _master_tick(self) -> None:
        global_secs = await global_poll_interval()
        offline_after = max(1, int(await get_number("offline_after_failures", 3)))
        # The age comes from the database clock alone. It is negative after the clock went back (end
        # of summer time): then the hub is due as well, not in an hour.
        rows = await db.q(
            """SELECT h.id, MIN(COALESCE(d.poll_interval_seconds, h.poll_interval_seconds, %s)) AS wanted,
                      TIMESTAMPDIFF(SECOND, h.last_polled_at, NOW()) AS age
                 FROM app_hubs h LEFT JOIN app_devices d ON d.hub_id = h.id
                WHERE h.enabled = 1
                GROUP BY h.id, h.last_polled_at""",
            (global_secs,),
        )
        due: list[int] = []
        for r in rows:
            eff = effective_interval(r["wanted"], poller.hub_fail_streak(r["id"]), offline_after)
            age = r.get("age")
            # Half a tick early: otherwise each poll slips to the next tick (610 s instead of 600 s), and "on for 10
            # minutes" of a rule that stays true ends a few seconds before the evaluation that would extend it.
            if (age is None or age < -120 or age >= eff - TICK_SECS / 2) and r["id"] not in self._polling:
                due.append(r["id"])
        if not due:
            if time.monotonic() - self._rules_at >= RULES_CLOCK_SECS:
                self._rules_at = time.monotonic()
                if await needs_clock():
                    await self.request_rules_eval()
            return

        async def poll(hub_id: int) -> None:
            self._polling.add(hub_id)
            try:
                await poller.poll_one(hub_id)
            except Exception as e:  # noqa: BLE001
                await log("error", "scheduler", f"poll hub {hub_id} failed", {"err": str(e)})
            finally:
                self._polling.discard(hub_id)

        await asyncio.gather(*(poll(h) for h in due))
        self.last_poll = dt.datetime.now()
        await self.request_rules_eval()

    async def request_rules_eval(self) -> None:
        """Evaluate rules now; if an evaluation is already running, run once more after it."""
        if self._rules_running:
            self._rules_pending = True
            return
        self._rules_running = True
        try:
            while True:
                self._rules_pending = False
                self._rules_at = time.monotonic()
                try:
                    await evaluate_rules()
                except Exception as e:  # noqa: BLE001
                    await self._report("rules eval", e)
                if not self._rules_pending:
                    break
        finally:
            self._rules_running = False

    # ---- other loops

    async def _task_tick(self) -> None:
        await run_due_scheduled_tasks()
        self.last_task_tick = dt.datetime.now()

    async def _widget_tick(self) -> None:
        await refresh_due_widgets()

    async def _retention_tick(self) -> None:
        log_days, read_days, history_days, run_days = [
            await get_number(k, DEFAULTS[k])
            for k in ("log_retention_days", "readings_retention_days", "history_retention_days", "task_runs_retention_days")]
        await _prune("app_logs", "created_at", log_days)
        await _prune("app_readings", "created_at", read_days)
        try:
            await _prune("app_history", "recorded_at", history_days)
        except Exception as e:  # table missing until `migrate` has run
            if db.error_code(e) != db.ER_NO_SUCH_TABLE:
                raise
        await _prune("app_task_runs", "ran_at", run_days)
        # By the time it finished: a monthly timer's row is a month old when it runs.
        await _prune("app_scheduled_tasks", "COALESCE(executed_at, created_at)", run_days,
                     "status IN ('done','failed','cancelled')")
        await purge_expired_sessions()

    def status(self) -> dict[str, Any]:
        return {"started": self.started, "pollRunning": sorted(self._polling),
                "lastPoll": self.last_poll, "lastTaskTick": self.last_task_tick}


scheduler = Scheduler()
