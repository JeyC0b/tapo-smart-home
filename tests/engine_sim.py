"""A home on a virtual clock, for tests of the automation as a whole.

Real are the rules, the timers, the poller and the loops of the scheduler. Simulated are the clock (the event loop jumps to
the next timer: a day takes about a second), the database (SQLite in memory, with the tables of db/schema.sql) and the
devices. Those have a state of their own, can be out of reach, and a command can stay without confirmation.
"""

import asyncio
import contextvars
import datetime as dt
import random
import re
import selectors
import sqlite3
import types

import pymysql

from tapo import db, logger, poller, rules, scheduler, tasks, util
from tapo.config import ROOT
from tapo.migrate import statements

START = dt.datetime(2026, 12, 24, 8, 0)
clock = types.SimpleNamespace(now=0.0, wrong=0.0)  # seconds since START, and by how much the clock on the wall was corrected


# ---------------------------------------------------------------- time

class _NoWaiting(selectors.SelectSelector):
    def select(self, timeout=None):
        if timeout is None:
            raise RuntimeError("nothing is scheduled any more")
        clock.now += max(0.0, timeout)
        return []


class _Loop(asyncio.SelectorEventLoop):
    def __init__(self):
        super().__init__(_NoWaiting())
        self._clock_resolution = 1e-6

    def time(self):
        return clock.now


class _DateTime(dt.datetime):
    @classmethod
    def now(cls, tz=None):
        return dt.datetime.fromtimestamp(_seconds(), tz)


def _seconds():
    return START.timestamp() + clock.now + clock.wrong


_dt = types.SimpleNamespace(datetime=_DateTime, timedelta=dt.timedelta, date=dt.date, UTC=dt.UTC)
_time = types.SimpleNamespace(time=_seconds, monotonic=lambda: clock.now + 1000)


# ---------------------------------------------------------------- database

DATETIMES: set[str] = set()  # columns


def _tables():
    """The tables of db/schema.sql for SQLite: names and defaults of the columns."""
    for stmt in statements((ROOT / "db/schema.sql").read_text(encoding="utf-8")):
        table = re.match(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*)\) ENGINE", stmt, re.S)
        columns = []
        for line in re.split(r",\s*\n", table[2]) if table else ():
            column = re.match(r"\s*([a-z]\w*)\s+(.*)", line, re.S)
            if not column:
                continue  # an index, a constraint or the rest of an ENUM
            name, spec = column.groups()
            if spec.startswith("DATETIME"):
                DATETIMES.add(name)
            default = re.search(r"DEFAULT ('[^']*'|\d+|CURRENT_TIMESTAMP)", spec)
            columns.append(f"{name} INTEGER PRIMARY KEY" if "AUTO_INCREMENT" in spec else
                           f"{name} DEFAULT {default[1].replace('CURRENT_TIMESTAMP', '(NOW())') if default else 'NULL'}")
        if table:
            yield f"CREATE TABLE {table[1]} ({', '.join(columns)})"


class _Gone(asyncio.CancelledError):
    """The process that this coroutine belongs to has crashed."""


_process = contextvars.ContextVar("process", default=0)
_in_transaction = contextvars.ContextVar("in_transaction", default=False)


class Database:
    """The functions of tapo.db. `down`: the server does not answer. `refuses(sql, params)`: it does not take this value."""

    def __init__(self):
        self.con = sqlite3.connect(":memory:", isolation_level=None)
        self.con.row_factory = sqlite3.Row
        for name, args, fn in (("NOW", 0, lambda: str(util.now())), ("LEAST", 2, min), ("GREATEST", 2, max)):
            self.con.create_function(name, args, fn)
        for table in _tables():
            self.con.execute(table)
        self.down, self.process, self._translated = False, 0, {}
        self.refuses = lambda sql, params: False
        self.nested = []  # statements that needed a second connection while their task held one: enough of them block the pool

    def run(self, sql, params=None):
        if self.refuses(sql, params or ()):
            raise pymysql.err.DataError(1264, "Out of range value")
        text = self._translated.get(sql)
        if text is None:
            text = sql.replace(" FOR UPDATE", "").replace("%s", "?")
            text = self._translated[sql] = re.sub(r"TIMESTAMPDIFF\(SECOND, ([\w.]+), NOW\(\)\)",
                                                  r"(strftime('%s', NOW()) - strftime('%s', \1))", text)
        return self.con.execute(text, [str(p) if isinstance(p, dt.datetime) else p for p in params or ()])

    async def _answer(self, sql, params):
        if _in_transaction.get():
            self.nested.append(sql)
        await asyncio.sleep(0)
        if _process.get() != self.process:
            raise _Gone
        if self.down:
            raise pymysql.err.OperationalError(2003, "Can't connect to the server")
        return self.run(sql, params)

    async def q(self, sql, params=None):
        rows = [dict(r) for r in (await self._answer(sql, params)).fetchall()]
        for r in rows:
            for k in r.keys() & DATETIMES:
                r[k] = r[k] and dt.datetime.fromisoformat(r[k])
        return rows

    async def q1(self, sql, params=None):
        return next(iter(await self.q(sql, params)), None)

    async def execute(self, sql, params=None):
        cur = await self._answer(sql, params)
        return cur.rowcount, cur.lastrowid

    async def tx(self, fn):
        await self._answer("SELECT 1", None)

        class Connection:  # what has begun is finished: SQLite is not undone here
            async def execute(_, sql, params=None):
                cur = self.run(sql, params)
                return cur.rowcount, cur.lastrowid

            async def q(_, sql, params=None):
                return [dict(r) for r in self.run(sql, params).fetchall()]

        token = _in_transaction.set(True)
        try:
            return await fn(Connection())
        finally:
            _in_transaction.reset(token)


# ---------------------------------------------------------------- devices

class Device:
    def __init__(self, name, ip, state, lamp, temperature):
        self.name, self.ip, self.state, self.lamp, self.temperature = name, ip, state, lamp, temperature
        self.brightness, self.effect = (50, "Off") if lamp else (None, None)
        self.reachable = True
        self.faults = []   # of the next commands: "unconfirmed" (but done), "lost" (neither), or seconds it takes longer
        self.changes = []  # (seconds, state)

    def turn(self, on):
        if self.state != int(on):
            self.state = int(on)
            self.changes.append((clock.now, self.state))


class Devices:
    """Stands for KasaService: the commands of one hub are carried out one after another."""

    def __init__(self, database, rnd):
        self.db, self.rnd, self.all, self.hubs, self.hubs_down, self.sent = database, rnd, {}, {}, set(), 0

    async def _talk(self, ip, act):
        async with self.hubs[ip]:
            if _process.get() != self.db.process:
                raise _Gone
            if ip in self.hubs_down:
                await asyncio.sleep(2.5)
                e = ConnectionError(f"{ip} is not reachable")
                e.sent = False
                raise e
            return await act()

    async def status(self, ip, *_):
        async def read():
            await asyncio.sleep(0.3)
            return [{"device_id": d.name, "tapo_alias": d.name, "kind": "switch" if d.temperature is None else "sensor",
                     "state": d.state, "temperature": d.temperature, "brightness": d.brightness, "available": d.reachable,
                     "capabilities": {"brightness": True, "light_effect": {"current": d.effect}} if d.lamp else {}}
                    for d in self.all.values() if d.ip == ip]
        return await self._talk(ip, read)

    async def _command(self, ip, name, do):
        """do() → is the lamp or relay to be switched, and its answer when all went well."""
        async def act():
            d = self.all[name]
            await asyncio.sleep(0.2)
            self.sent += 1
            if not d.reachable:
                await asyncio.sleep(self.rnd.uniform(1, 6))
                raise ConnectionResetError(f"{name} does not answer")
            fault = d.faults.pop(0) if d.faults else ""
            if not isinstance(fault, str):
                await asyncio.sleep(fault)
            answer = do(d, fault != "lost")
            await asyncio.sleep(self.rnd.uniform(0.8, 1.5))
            return answer, fault in ("unconfirmed", "lost")
        return await self._talk(ip, act)

    async def set_state(self, ip, _user, _password, name, on, **_):
        def do(d, works):
            if works:
                d.turn(on)
        _, failed = await self._command(ip, name, do)
        return {"ok": True, "verified": not failed, "actual": int(on != failed)}

    async def set_light(self, ip, _user, _password, name, *, brightness=None, effect=None, only_lit=False, **_):
        lit = unlit = False

        def do(d, works):
            nonlocal lit, unlit
            unlit = only_lit and not d.state
            if works and not unlit:
                lit = not d.state
                d.turn(True)
                d.brightness, d.effect = brightness or d.brightness, effect or d.effect
        _, failed = await self._command(ip, name, do)
        if failed:
            e = ConnectionResetError("lost the connection")
            e.auto_on = lit
            raise e
        applied = {"brightness": brightness, "effect": effect, "auto_on": lit}
        return {"ok": True, "applied": {k: v for k, v in applied.items() if v}, "unlit": unlit}


# ---------------------------------------------------------------- the home

class Home:
    """Set it up, then `run()` it once. Devices and rules are called by their names."""

    def __init__(self, monkeypatch, seed=0, poll=600):
        clock.now = clock.wrong = 0.0
        self.db, self.names, self._tasks = Database(), {}, set()
        self.devices = Devices(self.db, random.Random(seed))
        for name in ("q", "q1", "execute", "tx"):
            monkeypatch.setattr(db, name, getattr(self.db, name))
        monkeypatch.setattr(poller, "service", self.devices)
        for module in (util, scheduler):
            monkeypatch.setattr(module, "dt", _dt)
        for module in (logger, poller, rules, scheduler):
            monkeypatch.setattr(module, "time", _time)
        for k, v in (("poll_interval_seconds", str(poll)), ("rules_enabled", "1"), ("verify_actions", "1"), ("log_level", "info")):
            self.db.run("INSERT INTO app_settings (k, v) VALUES (%s, %s)", (k, v))

    # ---- setting it up

    def hub(self):
        ip = f"192.0.2.{len(self.devices.hubs) + 1}"
        self.devices.hubs[ip] = asyncio.Lock()
        self.db.run("INSERT INTO app_hubs (id, name, ip, username, password, enabled) VALUES (%s, %s, %s, 'u', 'p', 1)",
                    (len(self.devices.hubs), ip, ip))
        return ip

    def device(self, name, state=0, *, lamp=False, temperature=None, hub=None):
        ip = hub or self.hub()
        d = self.devices.all[name] = Device(name, ip, state, lamp, temperature)
        _, self.names[name] = self._insert("app_devices", hub_id=int(ip.rsplit(".", 1)[1]), device_id=name, custom_name=name, kind="switch",
                                           state=state, temperature=temperature, brightness=d.brightness, online=1, capabilities="{}")
        return d

    def _insert(self, table, **values):
        cur = self.db.run(f"INSERT INTO {table} ({','.join(values)}) VALUES ({','.join(['%s'] * len(values))})", list(values.values()))
        return cur.rowcount, cur.lastrowid

    def rule(self, name, *steps, when=None, **columns):
        """Steps: ("on", device), ("on_for", device, seconds), ("wait", seconds), ("set_brightness", device, percent), ("set_effect", device, name).
        `when`: (device, metric, operator, number); a room of its own that is cold from the start if omitted."""
        first = next(s for s in steps if s[0] != "wait")
        if when is None:
            self.device(f"room of {name}", None, temperature=15.0)
            when = (f"room of {name}", "temperature", "lt", 20)
        _, self.names[name] = self._insert("app_rules", name=name, action=first[0], target_device_id=self.names[first[1]], **columns)
        self._insert("app_rule_conditions", rule_id=self.names[name], device_id=self.names[when[0]], metric=when[1], operator=when[2], threshold=when[3])
        self.save_steps(name, *steps)

    def save_steps(self, name, *steps):
        """What saving a rule does: its steps get new ids."""
        self.db.run("DELETE FROM app_rule_actions WHERE rule_id = %s", (self.names[name],))
        for i, (kind, *args) in enumerate(steps):
            value = args[-1] if kind == "wait" or len(args) > 1 else None
            light = kind.startswith("set_")
            self._insert("app_rule_actions", rule_id=self.names[name], position=i, kind=kind,
                         target_device_id=None if kind == "wait" else self.names[args[0]],
                         duration_seconds=None if light else value, action_value=util.dumps({kind[4:]: value}) if light else None)

    def depends(self, source, source_state, target, required_state):
        self._insert("app_dependencies", name="", source_device_id=self.names[source], source_state=source_state,
                     target_device_id=self.names[target], required_state=required_state)

    # ---- what happens meanwhile

    def room(self, rule, temperature):
        self.devices.all[f"room of {rule}"].temperature = temperature

    def enable(self, rule, on=True):
        self.db.run("UPDATE app_rules SET enabled = %s WHERE id = %s", (int(on), self.names[rule]))

    def timer(self, device, action, minutes=None, **columns):
        """Now, for one device or a list of them."""
        ids = [self.names[d] for d in ([device] if isinstance(device, str) else device)]
        self._insert("app_scheduled_tasks", **{
            "device_id": ids[0], "device_ids": util.dumps(ids) if len(ids) > 1 else None, "action": action, "run_at": util.now(),
            "duration_minutes": minutes, **columns})

    async def cancel_timer(self, device, action):
        """What the button of the timers page does."""
        where, args = "device_id = %s AND action = %s", (self.names[device], action)
        await tasks.give_up_retries(where, args)
        rows = [r for r in self.timers() if r["device_id"] == self.names[device] and r["action"] == action]
        self.db.run(f"UPDATE app_scheduled_tasks SET status = 'cancelled' WHERE status = 'pending' AND {where}", args)
        for r in rows:
            if r["is_revert"]:
                await tasks.end_dropped(r)

    def move_timer(self, device, action, minutes):
        """The same for its edit button: the planned time becomes `minutes` from now."""
        for r in self.timers():
            if r["device_id"] == self.names[device] and r["action"] == action:
                self.db.run("UPDATE app_scheduled_tasks SET run_at = %s WHERE id = %s", (util.local_after(minutes * 60), r["id"]))
                if r["rule_id"] and r["is_revert"]:
                    rules.end_replanned(r["rule_id"], r["device_id"])

    def by_hand(self, device, on):
        """Somebody taps the card on the dashboard."""
        async def command():
            try:
                await tasks.switch_for_good(self.names[device], bool(on))
            except Exception:  # noqa: BLE001 - shown on the page
                pass
        self._spawn(command)

    def _spawn(self, coro_fn):
        context = contextvars.copy_context()
        context.run(_process.set, self.db.process)
        task = asyncio.get_running_loop().create_task(coro_fn(), context=context)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @staticmethod
    def later(seconds, do):
        asyncio.get_running_loop().call_later(seconds, do)

    def start(self):
        s = scheduler.Scheduler()
        self._spawn(lambda: s._every(10, s._spawn_master_tick, first_delay=3))
        self._spawn(lambda: s._every(10, s._task_tick))

    def crash(self):
        """Nothing more is written or sent by this process, and the next one remembers nothing."""
        self.db.process += 1
        for t in [*self._tasks, *db._background]:
            t.cancel()

    async def restart(self, seconds=5):
        self.crash()
        await asyncio.sleep(1)
        self.forget()
        await asyncio.sleep(seconds)
        self.start()

    @staticmethod
    def forget():
        for name in ("_claims", "_chains", "_lights", "_forced"):
            setattr(rules, name, {})
        for memory in (rules._was_true, rules._running, rules._turns, rules._http_cache, tasks._running, tasks._executing, tasks._tail, tasks._under_way, tasks._on_its_way,
                       poller._health, poller._unavailable_children, poller._commanded_at, poller._ends, poller._rechecks, logger._throttle):
            memory.clear()
        logger._cached_at = float("-inf")

    # ---- running it

    def run(self, hours=1.0, *events, until=None):
        """Events: (minute, function). `until`: ends the run early once it returns true (asked every 5 minutes)."""
        async def main():
            self.forget()
            self.start()
            for minute, do in sorted(events, key=lambda e: e[0]):
                await asyncio.sleep(max(0.0, minute * 60 - clock.now))
                result = do()
                if asyncio.iscoroutine(result):
                    await result
            while clock.now < hours * 3600 and not (until and until()):
                await asyncio.sleep(min(300.0, hours * 3600 - clock.now))
            self.crash()
            await asyncio.sleep(1)

        loop = _Loop()
        try:
            loop.run_until_complete(main())
        finally:
            db._background.clear()
            self.forget()
            loop.close()
        assert self.db.nested == []

    def timers(self):
        return [dict(r) for r in self.db.run("SELECT * FROM app_scheduled_tasks WHERE status = 'pending' ORDER BY run_at, id")]

    def history(self, device):
        """The changes of a device as "on 0, off 10": what it was switched to, and in which minute."""
        return ", ".join(f"{'on' if state else 'off'} {seconds / 60:.0f}" for seconds, state in self.devices.all[device].changes)
