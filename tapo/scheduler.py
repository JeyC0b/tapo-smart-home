"""Background loops of the (single) server process.

* master tick (10 s, first after 3 s): polls the hubs whose interval has
  elapsed, in parallel, then evaluates the rules. Effective interval per hub =
  MIN(hub override, child overrides, global), floored at 30 s; global = DB
  setting > POLL_INTERVAL_SECONDS env > 180 s. A hub that has been offline
  for a while is polled less often (at most every 5 minutes).
* task tick (10 s): due timers.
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
from .logger import log
from .rules import evaluate_rules
from .settings import get_setting
from .tasks import run_due_scheduled_tasks
from .widget_cache import refresh_due_widgets

GLOBAL_FLOOR_SECS = 30
DEFAULT_POLL_SECS = 180
OFFLINE_BACKOFF_CAP = 300
MAX_PARALLEL_TICKS = 3

_log = logging.getLogger("tapo.scheduler")


async def global_poll_interval() -> tuple[int, str]:
    raw = await get_setting("poll_interval_seconds", "")
    try:
        db_secs = int(float(raw)) if raw else 0
    except ValueError:
        db_secs = 0
    if db_secs > 0:
        return max(GLOBAL_FLOOR_SECS, db_secs), "settings"
    if config.poll_interval_env:
        return max(GLOBAL_FLOOR_SECS, config.poll_interval_env), "POLL_INTERVAL_SECONDS"
    return DEFAULT_POLL_SECS, "default"


def effective_interval(global_secs: int, hub_override: int | None, child_override: int | None,
                       fail_streak: int = 0, offline_after: int = 3) -> int:
    overrides = [x for x in (hub_override, child_override) if x is not None and x > 0]
    eff = max(GLOBAL_FLOOR_SECS, min([*overrides, global_secs]) if overrides else global_secs)
    if fail_streak >= offline_after:
        k = fail_streak - offline_after + 1
        eff = min(eff * 2 ** min(k, 10), max(eff, OFFLINE_BACKOFF_CAP))
    return eff


async def _prune(table: str, column: str, days: float, extra_where: str = "") -> None:
    """Delete rows older than `days` in batches; `days <= 0` keeps everything.
    Table/column/extra_where are literals from this module — never user input."""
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
        self._task_tick_running = False
        self._rules_running = False
        self._rules_pending = False
        self.started = False
        self.last_poll: dt.datetime | None = None
        self.last_task_tick: dt.datetime | None = None

    # ---- lifecycle

    async def start(self) -> None:
        if self.started:
            return
        self.started = True
        try:
            secs, source = await global_poll_interval()
            rules_on = (await get_setting("rules_enabled", "1")) == "1"
            await log("info", "scheduler",
                      f"started — poll interval {secs} s ({source}), minimum {GLOBAL_FLOOR_SECS} s, "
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
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - a loop must never die
                await log("error", "scheduler", f"{getattr(fn, '__name__', 'tick')} failed", {"err": str(e)})
            await asyncio.sleep(max(0.5, interval - (time.monotonic() - started)))

    async def _check_clock(self) -> None:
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
                await log("error", "scheduler", "master tick failed", {"err": str(e)})
            finally:
                self._ticks_in_flight -= 1

        db.spawn(run, name="tapo-master-tick")

    async def _master_tick(self) -> None:
        global_secs, _ = await global_poll_interval()
        try:
            offline_after = max(1, int(float(await get_setting("offline_after_failures", "3") or 3)))
        except ValueError:
            offline_after = 3
        rows = await db.q(
            """SELECT h.id, h.poll_interval_seconds AS hub_pi, MIN(d.poll_interval_seconds) AS child_pi,
                      h.last_polled_at
                 FROM app_hubs h
                 LEFT JOIN app_devices d ON d.hub_id = h.id AND d.poll_interval_seconds IS NOT NULL
                WHERE h.enabled = 1
                GROUP BY h.id, h.poll_interval_seconds, h.last_polled_at"""
        )
        current = dt.datetime.now()
        due: list[int] = []
        for r in rows:
            eff = effective_interval(global_secs, r.get("hub_pi"), r.get("child_pi"),
                                     poller.hub_fail_streak(r["id"]), offline_after)
            last = r.get("last_polled_at")
            if (last is None or (current - last).total_seconds() >= eff) and r["id"] not in self._polling:
                due.append(r["id"])
        if not due:
            return

        async def poll(hub_id: int) -> None:
            self._polling.add(hub_id)
            try:
                await poller.poll_one(hub_id)
                await db.execute("UPDATE app_hubs SET last_polled_at = NOW() WHERE id = %s", (hub_id,))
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
                try:
                    await evaluate_rules()
                except Exception as e:  # noqa: BLE001
                    await log("error", "scheduler", "rules eval failed", {"err": str(e)})
                if not self._rules_pending:
                    break
        finally:
            self._rules_running = False

    # ---- other loops

    async def _task_tick(self) -> None:
        if self._task_tick_running:
            return
        self._task_tick_running = True
        try:
            await run_due_scheduled_tasks()
            self.last_task_tick = dt.datetime.now()
        finally:
            self._task_tick_running = False

    async def _widget_tick(self) -> None:
        await refresh_due_widgets()

    async def _retention_tick(self) -> None:
        async def days(key: str, default: float) -> float:
            raw = await get_setting(key, "")
            try:
                return float(raw) if raw != "" else default
            except ValueError:
                return default

        log_days = await days("log_retention_days", 30)
        read_days = await days("readings_retention_days", 30)
        history_days = await days("history_retention_days", 365)
        run_days = await days("task_runs_retention_days", 30)
        await _prune("app_logs", "created_at", log_days)
        await _prune("app_readings", "created_at", read_days)
        try:
            await _prune("app_history", "recorded_at", history_days)
        except Exception as e:  # table missing until `migrate` has run
            if db.error_code(e) != 1146:
                raise
        await _prune("app_task_runs", "ran_at", run_days)
        await _prune("app_scheduled_tasks", "created_at", run_days, "status IN ('done','failed','cancelled')")
        await purge_expired_sessions()

    def status(self) -> dict[str, Any]:
        return {"started": self.started, "pollRunning": sorted(self._polling),
                "lastPoll": self.last_poll, "lastTaskTick": self.last_task_tick}


scheduler = Scheduler()
