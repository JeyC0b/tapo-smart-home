"""SQLite answers the statements of the app as MariaDB does, and its transactions hold what they promise."""

import asyncio
import contextlib
import contextvars
import datetime as dt
import decimal
import sqlite3
from contextlib import closing

import pytest

from tapo import db, db_sqlite, util
from tapo.db_sqlite import SQLite, translate


def run(database, scenario):
    """Carry out `scenario()` in an event loop of its own and close the file again."""
    async def main():
        try:
            return await asyncio.wait_for(scenario(), 20)
        finally:
            await database.close()

    return asyncio.run(main())


async def hub(name="hub", ip="192.0.2.1"):
    return (await db.execute("INSERT INTO app_hubs (name, ip, username, password) VALUES (%s, %s, 'u', 'p')", (name, ip)))[1]


async def names():
    return [r["name"] for r in await db.q("SELECT name FROM app_hubs ORDER BY id")]


# ---------------------------------------------------------------- statements

@pytest.mark.parametrize("mariadb,sqlite", [
    ("SELECT * FROM t WHERE a = %s AND b IN (%s,%s)", "SELECT * FROM t WHERE a = ? AND b IN (?,?)"),
    ("INSERT IGNORE INTO t (a) VALUES (%s)", "INSERT OR IGNORE INTO t (a) VALUES (?)"),
    ("INSERT INTO s (k, v) VALUES (%s, %s) ON DUPLICATE KEY UPDATE v = VALUES(v)",
     "INSERT INTO s (k, v) VALUES (?, ?) ON CONFLICT (k) DO UPDATE SET v = excluded.v"),
    ("SELECT a FROM t WHERE id = %s FOR UPDATE", "SELECT a FROM t WHERE id = ?"),
    ("DELETE FROM t WHERE c < %s ORDER BY c LIMIT 5000",
     "DELETE FROM t WHERE rowid IN (SELECT rowid FROM t WHERE c < ? ORDER BY c LIMIT 5000)"),
    ("SELECT name FROM g ORDER BY name, id", "SELECT name FROM g ORDER BY name COLLATE TAPO_NAMES, id"),
    ("SELECT x FROM d ORDER BY d.kind, COALESCE(d.custom_name, d.tapo_alias)",
     "SELECT x FROM d ORDER BY d.kind, COALESCE(d.custom_name, d.tapo_alias) COLLATE TAPO_NAMES"),
])
def test_statements_are_translated(mariadb, sqlite):
    assert translate(mariadb) == sqlite


def test_values_come_back_as_from_mariadb(database):
    async def scenario():
        h = await hub()
        _, d = await db.execute("INSERT INTO app_devices (hub_id, device_id, temperature, last_seen_at, capabilities) VALUES (%s, 'x', %s, %s, %s)",
                                (h, decimal.Decimal("21.50"), dt.datetime(2026, 12, 24, 18, 30, 5, 600_000), '{"a": 1}'))
        await db.execute("INSERT INTO app_rules (name, action, target_device_id, start_time, end_time) VALUES ('r', 'on', %s, '6:5', %s)",
                         (d, dt.timedelta(hours=22, minutes=30)))
        return (await db.q1("SELECT * FROM app_devices")), await db.q1("SELECT start_time, end_time AS until FROM app_rules")

    device, rule = run(database, scenario)
    assert device["temperature"] == 21.5 and isinstance(device["temperature"], float)
    assert device["last_seen_at"] == dt.datetime(2026, 12, 24, 18, 30, 6)  # rounded to seconds, as in a DATETIME column
    assert device["last_command_at"] is None and device["capabilities"] == '{"a": 1}' and device["online"] == 0
    assert rule == {"start_time": "06:05:00", "until": "22:30:00"}


def test_the_clock_is_the_one_of_the_app(database, monkeypatch):
    monkeypatch.setattr(util, "now", lambda: dt.datetime(2026, 7, 1, 12, 0, 0))

    async def scenario():
        h = await hub()
        await db.execute("UPDATE app_hubs SET last_polled_at = NOW() WHERE id = %s", (h,))
        monkeypatch.setattr(util, "now", lambda: dt.datetime(2026, 7, 1, 12, 1, 30))
        return await db.q1("SELECT last_polled_at, TIMESTAMPDIFF(SECOND, last_polled_at, NOW()) AS age, UNIX_TIMESTAMP(last_polled_at) AS t,"
                           " FROM_UNIXTIME(%s) AS back FROM app_hubs", (int(dt.datetime(2026, 7, 1, 12).timestamp()),))

    noon = dt.datetime(2026, 7, 1, 12)
    assert run(database, scenario) == {"last_polled_at": noon, "age": 90, "t": int(noon.timestamp()), "back": str(noon)}


def test_the_age_of_a_reading_is_what_the_clock_shows(database, monkeypatch):
    """TIMESTAMPDIFF of MariaDB knows no summer time. The scheduler counts on that (scheduler._due_hubs)."""
    monkeypatch.setattr(util, "now", lambda: dt.datetime(2026, 10, 25, 2, 5))

    async def scenario():
        for i, last in enumerate((dt.datetime(2026, 10, 25, 2, 55), dt.datetime(2026, 10, 24, 2, 5), None)):
            await db.execute("INSERT INTO app_hubs (name, ip, username, password, last_polled_at) VALUES ('h', %s, '', '', %s)", (str(i), last))
        return [r["age"] for r in await db.q("SELECT TIMESTAMPDIFF(SECOND, last_polled_at, NOW()) AS age FROM app_hubs ORDER BY id")]

    assert run(database, scenario) == [-3000, 86400, None]


def test_accents_and_case_do_not_count_in_searches_and_lists(database):
    async def scenario():
        for i, name in enumerate(("Zahrada", "dílna", "Čerpadlo", "auto", "cihla", "100 % vlhkosti", "Ďábel")):
            await hub(name, f"192.0.2.{i}")
        found = {}
        for text in ("cerp", "ČERP", "DILN", "100 !%", "!_", "%a"):
            found[text] = [r["name"] for r in await db.q("SELECT name FROM app_hubs WHERE name LIKE %s ESCAPE '!'", (f"%{text}%",))]
        return [r["name"] for r in await db.q("SELECT name FROM app_hubs ORDER BY name")], found

    in_order, found = run(database, scenario)
    assert in_order == ["100 % vlhkosti", "auto", "Čerpadlo", "cihla", "Ďábel", "dílna", "Zahrada"]
    assert found == {"cerp": ["Čerpadlo"], "ČERP": ["Čerpadlo"], "DILN": ["dílna"], "100 !%": ["100 % vlhkosti"], "!_": [],
                     "%a": ["Zahrada", "dílna", "Čerpadlo", "auto", "cihla", "Ďábel"]}


@pytest.mark.parametrize("pattern,text,like", [
    ("%čerp%", "Čerpadlo", True), ("%čerp%", "CERPADLO neběží", True), ("%%", "", True), ("%", "", True), ("", "", True), ("", "a", False),
    ("čerp%", "Čerpadlo", True), ("čerp%", "nové čerpadlo", False), ("%adlo", "čerpadlo", True), ("č_rp%", "CARPE", True),
    ("%a%b%", "xaxbx", True), ("%a%b%", "xbxax", False), ("%!%%", "100 %", True), ("%!%%", "100", False), ("%!_%", "a_b", True),
    ("%!!%", "stop!", True), ("%!", "x", True), ("%.%", "abc", False), ("%\n%", "a\nb", True), ("%b%", "a\nb", True), ("%ß%", "strasse", True),
])
def test_like(pattern, text, like):
    assert db_sqlite._like(pattern, text, "!") is like and db_sqlite._like(pattern, None, "!") is None


def test_old_rows_are_deleted_in_portions(database):
    async def scenario():
        for i in range(5):
            await db.execute("INSERT INTO app_logs (source, message, created_at) VALUES ('x', %s, %s)", (str(i), dt.datetime(2026, 1, 5 - i)))
        n, _ = await db.execute("DELETE FROM app_logs WHERE created_at < %s ORDER BY created_at LIMIT 2", (dt.datetime(2026, 1, 5),))
        return n, [r["message"] for r in await db.q("SELECT message FROM app_logs ORDER BY id")]

    assert run(database, scenario) == (2, ["0", "1", "2"])


def test_errors_have_the_numbers_that_callers_look_for(database):
    async def number(sql, params=None):
        with pytest.raises(sqlite3.Error) as e:
            await db.execute(sql, params)
        assert not db.is_connection_error(e.value) and not db.is_conflict(e.value)
        return db.error_code(e.value)

    async def scenario():
        await hub()
        assert await number("INSERT INTO app_readings (device_id) VALUES (99)") == db.ER_NO_REFERENCED_ROW
        assert await number("INSERT INTO app_hubs (name, ip, username, password) VALUES ('b', '192.0.2.1', '', '')") == db.ER_DUP_ENTRY
        assert await number("INSERT INTO app_settings (k, v) VALUES ('a', '1'), ('a', '2')") == db.ER_DUP_ENTRY
        assert await number("INSERT INTO app_nothing VALUES (1)") == db.ER_NO_SUCH_TABLE
        assert await number("UPDATE app_hubs SET enabled = %s", (2**70,)) is not None  # out of range
        assert await db.q("SELECT id FROM app_hubs WHERE id IN (%s, %s)", (2**70, -2**70)) == []  # just not found
        assert db.error_code(ValueError("not the database")) is None

    run(database, scenario)


def test_the_id_of_a_deleted_row_is_not_given_out_again(database):
    async def scenario():
        first = await hub()
        await db.execute("DELETE FROM app_hubs")
        return first, await hub()

    assert run(database, scenario) == (1, 2)


# ---------------------------------------------------------------- a file that cannot be used

def test_a_missing_file_is_reported_and_not_created(tmp_path):
    database = SQLite(tmp_path / "typo.db")

    async def scenario():
        with pytest.raises(sqlite3.OperationalError) as e:
            await database.run("SELECT 1", None, True)
        return database.is_connection_error(e.value)

    assert run(database, scenario) and not (tmp_path / "typo.db").exists()
    with pytest.raises(sqlite3.OperationalError):
        asyncio.run(database.check())


def test_the_app_goes_on_when_another_program_gives_the_file_back(database, monkeypatch):
    monkeypatch.setattr(db_sqlite, "BUSY_SECS", 0.2)

    async def scenario():
        with closing(sqlite3.connect(database.path, isolation_level=None)) as other:
            other.execute("BEGIN IMMEDIATE")
            other.execute("INSERT INTO app_settings (k, v) VALUES ('other', '1')")
            assert await db.q("SELECT k FROM app_settings") == []  # reading is possible all the time
            with pytest.raises(sqlite3.OperationalError) as e:
                await hub()
            assert db.is_connection_error(e.value)
            with pytest.raises(sqlite3.OperationalError):
                await db.tx(lambda c: c.execute("DELETE FROM app_hubs"))
            other.execute("COMMIT")
        await hub()
        return await names()

    assert run(database, scenario) == ["hub"]


# ---------------------------------------------------------------- transactions

def test_a_transaction_counts_as_a_whole(database):
    async def scenario():
        async def rename(c):
            await c.execute("UPDATE app_hubs SET name = 'new'")
            assert await names() == ["new"]  # its own statements see it, also those without `c`
            outside.set_result(await asyncio.get_running_loop().create_task(names(), context=nobody))
            raise RuntimeError("changed my mind")

        nobody, outside = contextvars.copy_context(), asyncio.get_running_loop().create_future()
        await hub("old")
        with pytest.raises(RuntimeError):
            await db.tx(rename)
        assert await outside == ["old"] and await names() == ["old"]
        assert await db.tx(lambda c: c.execute("UPDATE app_hubs SET name = 'new'")) == (1, 1)
        return await names()

    assert run(database, scenario) == ["new"]


def test_writers_take_turns(database):
    """Twenty transactions that read a number and write it back increased by one: none may be lost."""
    async def scenario():
        await db.execute("INSERT INTO app_settings (k, v) VALUES ('n', '0')")

        async def increase(c):
            n = int((await c.q("SELECT v FROM app_settings WHERE k = 'n' FOR UPDATE"))[0]["v"])
            await asyncio.sleep(0)
            await c.execute("UPDATE app_settings SET v = %s WHERE k = 'n'", (str(n + 1),))

        await asyncio.gather(*(db.tx(increase) for _ in range(20)), *(db.q("SELECT * FROM app_settings") for _ in range(20)))
        return (await db.q1("SELECT v FROM app_settings WHERE k = 'n'"))["v"]

    assert run(database, scenario) == "20"


def test_a_select_for_update_waits_for_the_change_that_is_being_saved(database):
    """tasks._run_due: whether a timer is still due is asked while somebody moves it."""
    async def scenario():
        await hub("old")
        started = asyncio.Event()

        async def slow(c):
            await c.execute("UPDATE app_hubs SET name = 'new'")
            started.set()
            await asyncio.sleep(0.1)

        change = asyncio.create_task(db.tx(slow))
        await started.wait()
        plain = await db.q("SELECT name FROM app_hubs")
        locked = await db.q("SELECT name FROM app_hubs FOR UPDATE")
        await change
        return plain[0]["name"], locked[0]["name"]

    assert run(database, scenario) == ("old", "new")


@pytest.mark.parametrize("cancels", [1, 3])
def test_a_cancelled_transaction_is_undone(database, cancels):
    """A page is closed, or the app stops, in the middle of saving."""
    async def scenario():
        await hub("old")
        halfway = asyncio.Event()

        async def save(c):
            await c.execute("UPDATE app_hubs SET name = 'half'")
            halfway.set()
            await asyncio.sleep(10)

        task = asyncio.create_task(db.tx(save))
        await halfway.wait()
        for _ in range(cancels):
            task.cancel()
            await asyncio.sleep(0)
        with pytest.raises(asyncio.CancelledError):
            await task
        assert await names() == ["old"]
        await db.execute("UPDATE app_hubs SET name = 'next'")  # and the next one is not in its way
        return await names()

    assert run(database, scenario) == ["next"]


def test_cancelling_at_any_moment_leaves_a_usable_database(database):
    """Whatever a cancelled request was doing: either all of it is saved or nothing, and what others save afterwards counts."""
    async def scenario():
        async def save(c):
            for table in ("a", "b"):
                await c.execute("INSERT INTO app_settings (k, v) VALUES (%s, '1')", (table,))

        async def in_one_go():
            await db.tx(save)

        async def single():
            await db.execute("INSERT INTO app_settings (k, v) VALUES ('a', '1'), ('b', '1')")

        async def dry_run():
            async with database.dry_run_scope():
                await db.tx(save)

        await database.check()
        await db.q("SELECT 1")
        with closing(sqlite3.connect(database.path, isolation_level=None)) as other:
            for work in (in_one_go, single, dry_run):
                for steps in range(40):
                    task = asyncio.create_task(work())
                    for _ in range(steps):
                        await asyncio.sleep(0)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    assert not database._writer.in_transaction and not database._turn.locked(), (work, steps)
                    await db.execute("INSERT INTO app_settings (k, v) VALUES ('later', '1')")
                    saved = {k for k, in other.execute("SELECT k FROM app_settings")}  # seen by another program: really in the file
                    assert saved in ({"later"}, {"a", "b", "later"}), (work, steps)
                    await db.execute("DELETE FROM app_settings")
        return database._readers.qsize()

    assert run(database, scenario) == db_sqlite.READERS


def test_closing_does_not_lose_what_is_waiting(database):
    """The app stops while a switch-off is being saved: it opens the file again instead of failing or waiting for ever."""
    async def scenario():
        await hub("first")

        async def slow(c):
            await c.execute("INSERT INTO app_hubs (name, ip, username, password) VALUES ('slow', 'slow', '', '')")
            await asyncio.sleep(0.05)

        async def with_all_readers_busy():
            async with contextlib.AsyncExitStack() as stack:
                for _ in range(db_sqlite.READERS):
                    await stack.enter_async_context(database._reading())
                await asyncio.sleep(0.05)

        tasks = [asyncio.create_task(db.tx(slow)), asyncio.create_task(with_all_readers_busy())]
        await asyncio.sleep(0.01)
        tasks += [asyncio.create_task(hub(f"waits {i}", str(i))) for i in range(3)] + [asyncio.create_task(names()) for _ in range(3)]
        await asyncio.sleep(0)
        closing_ = asyncio.create_task(database.close())
        await asyncio.sleep(0)
        tasks += [asyncio.create_task(hub(f"late {i}", f"late {i}")) for i in range(3)] + [asyncio.create_task(names()) for _ in range(3)]
        await asyncio.gather(*tasks, closing_)
        return sorted(await names())

    assert run(database, scenario) == ["first", *(f"late {i}" for i in range(3)), "slow", *(f"waits {i}" for i in range(3))]


def test_a_statement_after_the_end_of_its_transaction_is_refused(database):
    """A task that the transaction left behind must not save half a change later."""
    async def scenario():
        left_behind = []

        async def save(c):
            async def late():
                await asyncio.sleep(0.05)
                await c.execute("UPDATE app_hubs SET name = 'late'")
            left_behind.append(asyncio.create_task(late()))

        await hub("old")
        await db.tx(save)
        with pytest.raises(sqlite3.ProgrammingError):
            await left_behind[0]
        return await names()

    assert run(database, scenario) == ["old"]


def test_a_dry_run_saves_nothing(database):
    async def scenario():
        await hub("old")
        async with database.dry_run_scope():
            await db.execute("UPDATE app_hubs SET name = 'x'")
            await db.tx(lambda c: c.execute("UPDATE app_hubs SET ip = '192.0.2.9'"))
            assert await names() == ["x"]
        return await db.q1("SELECT name, ip FROM app_hubs")

    assert run(database, scenario) == {"name": "old", "ip": "192.0.2.1"}
