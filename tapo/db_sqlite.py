"""SQLite behind the functions of db.py: the whole database is one file, and there is nothing to install or to start.

* Rows come back as from MariaDB: DATETIME columns as naive local datetimes, TIME as 'HH:MM:SS', JSON as text.
* One connection writes, and whoever wants to write waits for it: a second writer would get "database is locked".
  A few others read at the same time (write-ahead log), so a chart of a whole year holds up no timer.
* sqlite3 blocks while it works. It does so in threads of its own; the event loop goes on.
* What was committed is on the disk (synchronous = FULL), as with MariaDB: the switch-off that is stored for a
  heater must survive a power cut.
"""

from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import decimal
import math
import re
import sqlite3
import unicodedata
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, closing
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, TypeVar

from . import util

T = TypeVar("T")

READERS = 8  # as many as the pool of MariaDB has: a few heavy charts at once must not hold up the small requests
BUSY_SECS = 20  # another program (a backup, the sqlite3 shell) may hold the file for a moment


# ---------------------------------------------------------------- statements

_EPOCH = r"CAST(strftime('%s', \1, 'utc') AS INTEGER)"
_WORDS: list[tuple[re.Pattern[str], str]] = [(re.compile(a, re.S), b) for a, b in (
    (r"%s", "?"),
    (r"\bINSERT IGNORE\b", "INSERT OR IGNORE"),
    (r"\bON DUPLICATE KEY UPDATE v = VALUES\(v\)", "ON CONFLICT (k) DO UPDATE SET v = excluded.v"),
    (r"\s+FOR UPDATE\b", ""),  # a transaction has the only connection that writes (see SQLite.run for a statement alone)
    (r"\bLEAST\(", "MIN("),
    (r"\bGREATEST\(", "MAX("),
    (r"\bFLOOR\(", "("),       # used for the division of whole numbers, which stays whole here
    # As in MariaDB, the difference of what the clock shows: a night in which it is changed has 24 hours.
    (r"\bTIMESTAMPDIFF\(SECOND, ([\w.]+), ([\w.]+(?:\(\))?)\)", r"(strftime('%s', \2) - strftime('%s', \1))"),
    (r"\bUNIX_TIMESTAMP\(\)", "CAST(strftime('%s', 'now') AS INTEGER)"),
    (r"\bUNIX_TIMESTAMP\(((?:[^()]|\([^()]*\))+)\)", _EPOCH),
    (r"\bFROM_UNIXTIME\(\?\)", "datetime(?, 'unixepoch', 'localtime')"),
    # DELETE … LIMIT is an option that many builds of SQLite do not have.
    (r"^\s*DELETE FROM (\w+) (WHERE .+ ORDER BY .+ LIMIT \d+)\s*$", r"DELETE FROM \1 WHERE rowid IN (SELECT rowid FROM \1 \2)"),
)]
# Lists of names are sorted as people expect, and as MariaDB does it: "čerpadlo" before "Dílna".
_NAMES = re.compile(r"\bCOALESCE\((?:\w+\.)?custom_name\b[^()]*\)|(?:\b\w+\.)?\b(?:name|room|custom_name|tapo_alias)\b")


@lru_cache(maxsize=2000)
def translate(sql: str) -> str:
    """A statement of the app, written for MariaDB, in the words of SQLite."""
    for pattern, words in _WORDS:
        sql = pattern.sub(words, sql)
    head, order, names = sql.rpartition("ORDER BY")
    return head + order + _NAMES.sub(r"\g<0> COLLATE TAPO_NAMES", names) if order else sql


def to_db(v: Any) -> Any:
    if isinstance(v, dt.datetime):
        return str((v + dt.timedelta(microseconds=500_000)).replace(microsecond=0) if v.microsecond else v)
    if isinstance(v, dt.timedelta):
        return util.format_time(v)
    if isinstance(v, decimal.Decimal):
        return float(v)
    return v


def _datetime(raw: bytes) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(raw.decode())
    except ValueError:  # typed into the file by hand
        return None


def _time(raw: bytes) -> str:
    h, m, s = (raw.decode().split(":") + ["0", "0"])[:3]
    return f"{h:0>2}:{m:0>2}:{s:0>2}"


# By the type a column is declared with. (No other module of the app or of its packages uses sqlite3.)
sqlite3.register_converter("DATETIME", _datetime)
sqlite3.register_converter("TIME", _time)


# ---------------------------------------------------------------- text

_MARKS = re.compile("[\u0300-\u036f\u1ab0-\u1aff\u1dc0-\u1dff\u20d0-\u20ff\ufe20-\ufe2f]+")  # accents, once they stand on their own


def _plain(s: str) -> str:
    """Without accents and in lower case: neither counts when names are sorted or searched for."""
    return s.lower() if s.isascii() else _MARKS.sub("", unicodedata.normalize("NFKD", s)).casefold()


_sort_key = lru_cache(maxsize=2000)(_plain)


def _compare_names(a: str, b: str) -> int:
    x, y = (_sort_key(a), a), (_sort_key(b), b)
    return (x > y) - (x < y)


@lru_cache(maxsize=50)
def _matcher(pattern: str, escape: str) -> Callable[[str], bool]:
    """Says of a text (as _plain() returns it) whether it is LIKE the pattern."""
    parts, chars = [], iter(pattern)
    for c in chars:
        parts.append((next(chars, ""), False) if c == escape else (c, c in "%_"))  # (character, is it a wildcard?)
    if parts[:1] == parts[-1:] == [("%", True)] and len(parts) > 1 and not any(wild for _, wild in parts[1:-1]):
        needle = _plain("".join(c for c, _ in parts[1:-1]))
        return lambda text: needle in text  # "%text%", which the Logs page asks for: ten times as fast as the expression
    expression = re.compile("".join({"%": ".*", "_": "."}[c] if wild else re.escape(_plain(c)) for c, wild in parts), re.S)
    return lambda text: expression.fullmatch(text) is not None


def _like(pattern: str, text: Any, escape: str) -> bool | None:
    return None if text is None else _matcher(pattern, escape)(_plain(str(text)))


# ---------------------------------------------------------------- connections

def connect(path: Path | str, *, read_only: bool = False) -> sqlite3.Connection:
    """`path` must exist: a mistyped one must not look like an empty installation. (":memory:" is for tests.)"""
    name = path if path == ":memory:" else f"{Path(path).resolve().as_uri()}?mode=rw"
    conn = sqlite3.connect(name, uri=True, timeout=BUSY_SECS, isolation_level=None, check_same_thread=False,
                           detect_types=sqlite3.PARSE_DECLTYPES)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")
        conn.execute("PRAGMA fullfsync = ON")  # macOS: until it is on the disk, and not only in its cache
        conn.execute("PRAGMA temp_store = MEMORY")
        if read_only:
            conn.execute("PRAGMA query_only = ON")
        else:
            conn.execute("PRAGMA journal_mode = WAL")
        # `util.now` is looked up at every call: tests put a clock of their own there.
        conn.create_function("NOW", 0, lambda: str(util.now()), deterministic=True)
        conn.create_function("LIKE", 3, _like, deterministic=True)
        conn.create_collation("TAPO_NAMES", _compare_names)
    except BaseException:
        conn.close()
        raise
    return conn


def error_code(exc: BaseException) -> int | None:
    """The number of MariaDB for the errors that callers look for (db.ER_…), otherwise the one of SQLite."""
    if not isinstance(exc, sqlite3.Error):
        return None
    code = getattr(exc, "sqlite_errorcode", sqlite3.SQLITE_ERROR)
    if code == sqlite3.SQLITE_CONSTRAINT_FOREIGNKEY:
        return 1452
    if code in (sqlite3.SQLITE_CONSTRAINT_UNIQUE, sqlite3.SQLITE_CONSTRAINT_PRIMARYKEY):
        return 1062
    return 1146 if str(exc).startswith("no such table") else code


#: The file cannot be read or written right now: it is locked or missing, the disk is full or broken.
_UNUSABLE = {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_READONLY, sqlite3.SQLITE_IOERR, sqlite3.SQLITE_CORRUPT,
             sqlite3.SQLITE_FULL, sqlite3.SQLITE_CANTOPEN, sqlite3.SQLITE_NOTADB}


def _work(conn: sqlite3.Connection, sql: str, params: Sequence[Any] | None, fetch: bool) -> Any:
    values = [to_db(p) for p in params or ()]
    if fetch:  # no row has a number of more than 64 bits: it is not found, and that is no error
        values = [math.inf if isinstance(v, int) and v.bit_length() > 63 else v for v in values]
    try:
        cur = conn.execute(translate(sql), values)
    except OverflowError as e:
        raise sqlite3.DataError(str(e)) from e
    if not fetch:
        return cur.rowcount, cur.lastrowid
    names = [d[0] for d in cur.description]
    return [dict(zip(names, row, strict=True)) for row in cur]


def _roll_back(conn: sqlite3.Connection) -> None:
    if conn.in_transaction:  # after some errors SQLite has already done it
        conn.execute("ROLLBACK")


async def _to_the_end(work: asyncio.Future[T]) -> T:
    """Wait for something that has begun, also when the caller is cancelled meanwhile: that comes afterwards."""
    cancelled: asyncio.CancelledError | None = None
    while not work.done():
        try:
            await asyncio.wait([work])
        except asyncio.CancelledError as e:
            cancelled = e
    if cancelled is not None:
        work.exception()  # seen
        raise cancelled
    return work.result()


@dataclass
class _Pinned:
    """The connection of a transaction. What its task does goes through it, also statements that do not use the TxConn."""

    conn: sqlite3.Connection
    open: bool = True
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class _TxConn:
    def __init__(self, db: SQLite, pinned: _Pinned):
        self._db, self._pinned = db, pinned

    async def run(self, sql: str, params: Sequence[Any] | None, fetch: bool) -> Any:
        async with self._pinned.lock:
            if not self._pinned.open:  # a task that was left behind: its statement must not count on its own now
                raise sqlite3.ProgrammingError("the transaction is over")
            return await self._db.in_thread(_work, self._pinned.conn, sql, params, fetch)

    async def execute(self, sql: str, params: Sequence[Any] | None = None) -> tuple[int, int]:
        return await self.run(sql, params, False)

    async def q(self, sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
        return await self.run(sql, params, True)


class SQLite:
    """One database file. (An object and not a module like db_mariadb: every test has a file of its own.)"""

    error_code = staticmethod(error_code)

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.pinned_var: contextvars.ContextVar[_Pinned | None] = contextvars.ContextVar("tapo_sqlite_pinned", default=None)
        self._opening = asyncio.Lock()
        self._threads: ThreadPoolExecutor | None = None
        self._writer: sqlite3.Connection | None = None
        self._turn = asyncio.Lock()  # of those who write
        self._readers: asyncio.LifoQueue[sqlite3.Connection | None] = asyncio.LifoQueue()  # None: closed

    def describe(self) -> str:
        return f"SQLite {self.path}"

    @staticmethod
    def is_conflict(exc: BaseException) -> bool:
        return False  # writers wait for each other

    @staticmethod
    def is_connection_error(exc: BaseException) -> bool:
        if isinstance(exc, (OSError, TimeoutError)):
            return True
        return isinstance(exc, sqlite3.Error) and getattr(exc, "sqlite_errorcode", 0) & 0xFF in _UNUSABLE

    async def enum_values(self, table: str, column: str) -> None:
        return None

    async def check(self) -> None:
        """With a new connection: those that are open answer from memory, even if the file is broken or was deleted."""
        def look() -> None:
            with closing(connect(self.path, read_only=True)) as conn:
                conn.execute("SELECT k FROM app_settings LIMIT 1").fetchall()

        await self.in_thread(look)

    # ---- opening and closing

    async def connect(self) -> None:
        async with self._opening:
            if self._writer is not None:
                return
            if self._threads is None:
                self._threads = ThreadPoolExecutor(1 + READERS, thread_name_prefix="sqlite")

            def open_all() -> list[sqlite3.Connection]:
                done = [connect(self.path)]
                try:
                    done += [connect(self.path, read_only=True) for _ in range(READERS)]
                except BaseException:
                    for c in done:
                        c.close()
                    raise
                return done

            writer, *readers = await self.in_thread(open_all)
            self._turn, self._readers = asyncio.Lock(), asyncio.LifoQueue()
            for c in readers:
                self._readers.put_nowait(c)
            self._writer = writer

    async def close(self) -> None:
        async with self._opening:
            if self._writer is not None:
                async with self._turn:
                    writer, self._writer = self._writer, None
                for c in [await self._readers.get() for _ in range(READERS)]:
                    c.close()
                self._readers.put_nowait(None)
                await self.in_thread(writer.close)
            if self._threads is not None:
                self._threads.shutdown()
                self._threads = None

    async def in_thread(self, fn: Callable[..., T], *args: Any) -> T:
        """Until the statement has finished, nobody else may use its connection: a cancelled caller waits as well."""
        return await _to_the_end(asyncio.get_running_loop().run_in_executor(self._threads, fn, *args))

    # ---- statements

    def _current(self) -> _Pinned | None:
        pinned = self.pinned_var.get()
        return pinned if pinned is not None and pinned.open else None

    # Who waits while the file is being closed (the app stops, and something is still to be saved) opens it again.

    @asynccontextmanager
    async def _reading(self) -> AsyncIterator[sqlite3.Connection]:
        """One of the connections that only read."""
        while True:
            if self._writer is None:
                await self.connect()
            readers = self._readers
            conn = await readers.get()
            if conn is None:
                readers.put_nowait(None)  # for the next one who waits
                continue
            try:
                yield conn
            finally:
                readers.put_nowait(conn)
            return

    @asynccontextmanager
    async def _writing(self) -> AsyncIterator[sqlite3.Connection]:
        """The connection that writes, for one statement or one transaction at a time."""
        while True:
            if self._writer is None:
                await self.connect()
            turn = self._turn
            async with turn:
                if self._writer is not None and self._turn is turn:
                    yield self._writer
                    return

    async def run(self, sql: str, params: Sequence[Any] | None, fetch: bool) -> Any:
        if (pinned := self._current()) is not None:
            return await _TxConn(self, pinned).run(sql, params, fetch)
        # "FOR UPDATE" waits for a change that is just being saved, as MariaDB does: it takes its turn among the writers.
        async with (self._reading() if fetch and "FOR UPDATE" not in sql else self._writing()) as conn:
            return await self.in_thread(_work, conn, sql, params, fetch)

    async def tx(self, fn: Callable[[Any], Awaitable[T]]) -> T:
        if (pinned := self._current()) is not None:
            return await fn(_TxConn(self, pinned))  # a dry run, or part of another transaction: that one decides
        async with self._transaction("BEGIN IMMEDIATE") as pinned:
            conn = _TxConn(self, pinned)
            result = await fn(conn)
            await conn.execute("COMMIT")
            return result

    @asynccontextmanager
    async def dry_run_scope(self) -> AsyncIterator[None]:
        # Not IMMEDIATE: a request that only reads does not stop the app that really uses this file.
        async with self._transaction("BEGIN"):
            yield

    @asynccontextmanager
    async def _transaction(self, begin: str) -> AsyncIterator[_Pinned]:
        """What has not been committed at the end is undone."""
        async with self._writing() as conn:
            pinned = _Pinned(conn)
            token = self.pinned_var.set(pinned)
            try:
                await self.in_thread(conn.execute, begin)  # in here: it has begun, even if that is cancelled
                yield pinned
            finally:
                self.pinned_var.reset(token)
                await _to_the_end(asyncio.ensure_future(self._end(pinned)))

    async def _end(self, pinned: _Pinned) -> None:
        async with pinned.lock:
            pinned.open = False
            await self.in_thread(_roll_back, pinned.conn)
