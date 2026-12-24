"""MariaDB access — one aiomysql pool for the whole process.

* `q()` returns rows as dicts with DECIMAL → float and TIME → 'HH:MM:SS'
  (the shapes the rest of the app and the browser expect).
* `execute()` returns `(rowcount, lastrowid)`.
* Both transparently retry ONCE when the pooled connection turned out to be
  dead (DB restart, idle timeout) — the statement had not reached the server,
  so a retry cannot apply it twice — or when the statement lost against a
  concurrent transaction and was undone.
* `tx()` runs several statements atomically on one connection.

Placeholders are `%s` (PyMySQL style). Always pass values as parameters.

Dry-run mode (`TAPO_DRY_RUN=1`, development only): every HTTP request is
pinned to its own connection inside a transaction that is rolled back when
the request ends, so the app can be exercised against a live database
without persisting anything.
"""

from __future__ import annotations

import asyncio
import contextvars
import datetime as dt
import decimal
import logging
import random
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any, TypeVar

import aiomysql
import pymysql

from .config import config
from .util import format_time

T = TypeVar("T")
_log = logging.getLogger("tapo.db")

_pool: aiomysql.Pool | None = None
_pool_lock = asyncio.Lock()

# Errors raised when the connection was already dead before the statement was
# sent. 2013 ("lost connection DURING query") is deliberately absent: the
# statement may have been applied.
_RECONNECT_ERRNOS = {2003, 2006, 2055}

# MariaDB error codes callers sometimes care about.
ER_CHECKREAD = 1020
ER_DUP_ENTRY = 1062
ER_LOCK_WAIT_TIMEOUT = 1205
ER_LOCK_DEADLOCK = 1213
ER_NO_REFERENCED_ROW = 1452

# The server rolled everything back because of a concurrent transaction: run it again. Besides a deadlock
# this is "record has changed since last read" of MariaDB 11.6+ (innodb_snapshot_isolation is on there):
# a transaction may not write to a row that somebody else has changed since its first SELECT.
_CONFLICTS = {ER_LOCK_DEADLOCK, ER_CHECKREAD}
_TX_ATTEMPTS = 5


@dataclass
class _Pinned:
    conn: aiomysql.Connection
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


_pinned: contextvars.ContextVar[_Pinned | None] = contextvars.ContextVar("tapo_db_pinned", default=None)


async def init_pool() -> aiomysql.Pool:
    global _pool
    async with _pool_lock:
        if _pool is None:
            _pool = await aiomysql.create_pool(
                host=config.db_host,
                port=config.db_port,
                user=config.db_user,
                password=config.db_password,
                db=config.db_name,
                minsize=1,
                maxsize=config.db_pool_size,
                autocommit=True,
                charset="utf8mb4",
                connect_timeout=10,
                pool_recycle=1800,
                cursorclass=aiomysql.DictCursor,
            )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        await _pool.wait_closed()
        _pool = None


async def _get_pool() -> aiomysql.Pool:
    return _pool if _pool is not None else await init_pool()


def error_code(exc: BaseException) -> int | None:
    if isinstance(exc, pymysql.err.MySQLError) and exc.args and isinstance(exc.args[0], int):
        return exc.args[0]
    return None


def is_conflict(exc: BaseException) -> bool:
    return error_code(exc) in _CONFLICTS


def is_connection_error(exc: BaseException) -> bool:
    """True for "the database is not reachable" failures (used to quiet log spam)."""
    if isinstance(exc, (ConnectionError, OSError, asyncio.TimeoutError)):
        return True
    code = error_code(exc)
    return code is not None and (code in _RECONNECT_ERRNOS or code == 2013 or 2000 <= code < 2100)


def _norm_value(v: Any) -> Any:
    if isinstance(v, decimal.Decimal):
        return float(v)
    if isinstance(v, dt.timedelta):
        return format_time(v)
    if isinstance(v, (bytes, bytearray)):
        return v.decode("utf-8", "replace")
    return v


def _norm_row(row: dict[str, Any]) -> dict[str, Any]:
    return {k: _norm_value(v) for k, v in row.items()}


async def _run(sql: str, params: Sequence[Any] | None, fetch: bool) -> Any:
    pinned = _pinned.get()
    if pinned is not None:
        async with pinned.lock:
            async with pinned.conn.cursor() as cur:
                await cur.execute(sql, params)
                if fetch:
                    return [_norm_row(r) for r in await cur.fetchall()]
                return cur.rowcount, cur.lastrowid

    pool = await _get_pool()
    for attempt in (1, 2):
        conn = await pool.acquire()
        broken = False
        try:
            async with conn.cursor() as cur:
                await cur.execute(sql, params)
                if fetch:
                    return [_norm_row(r) for r in await cur.fetchall()]
                return cur.rowcount, cur.lastrowid
        except pymysql.err.OperationalError as e:
            if error_code(e) in _RECONNECT_ERRNOS or error_code(e) == 2013:
                broken = True
            if attempt == 1 and (error_code(e) in _RECONNECT_ERRNOS or is_conflict(e)):
                _log.debug("retrying once: %s", e)
                continue
            raise
        except (ConnectionError, asyncio.IncompleteReadError):
            broken = True
            if attempt == 1:
                continue
            raise
        finally:
            if broken:
                conn.close()
            pool.release(conn)
    raise RuntimeError("unreachable")  # pragma: no cover


async def q(sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
    """SELECT → list of row dicts."""
    return await _run(sql, params, fetch=True)


async def q1(sql: str, params: Sequence[Any] | None = None) -> dict[str, Any] | None:
    rows = await q(sql, params)
    return rows[0] if rows else None


async def execute(sql: str, params: Sequence[Any] | None = None) -> tuple[int, int]:
    """INSERT/UPDATE/DELETE → (affected rows, last insert id)."""
    return await _run(sql, params, fetch=False)


class TxConn:
    """Statement runner bound to the connection of a `tx()` block."""

    def __init__(self, conn: aiomysql.Connection, lock: asyncio.Lock | None = None):
        self._conn = conn
        self._lock = lock

    async def execute(self, sql: str, params: Sequence[Any] | None = None) -> tuple[int, int]:
        async def run() -> tuple[int, int]:
            async with self._conn.cursor() as cur:
                await cur.execute(sql, params)
                return cur.rowcount, cur.lastrowid

        if self._lock is None:
            return await run()
        async with self._lock:
            return await run()

    async def q(self, sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
        async def run() -> list[dict[str, Any]]:
            async with self._conn.cursor() as cur:
                await cur.execute(sql, params)
                return [_norm_row(r) for r in await cur.fetchall()]

        if self._lock is None:
            return await run()
        async with self._lock:
            return await run()


async def tx(fn: Callable[[TxConn], Awaitable[T]]) -> T:
    """Run `fn` in one transaction: commit on success, roll back on any exception.

    After a conflict with a concurrent transaction `fn` runs again from the start, so it must not
    do anything outside the database that adds up.
    """
    pinned = _pinned.get()
    if pinned is not None:
        # Dry run: we are already inside a transaction that will be rolled back.
        return await fn(TxConn(pinned.conn, pinned.lock))
    for attempt in range(1, _TX_ATTEMPTS):
        try:
            return await _tx_once(fn)
        except pymysql.err.MySQLError as e:
            if not is_conflict(e):
                raise
            _log.debug("transaction conflict (%s), attempt %s", e, attempt)
            await asyncio.sleep(random.uniform(0.01, 0.04) * attempt)
    return await _tx_once(fn)


async def _tx_once(fn: Callable[[TxConn], Awaitable[T]]) -> T:
    pool = await _get_pool()
    conn = await pool.acquire()
    try:
        await conn.begin()
        try:
            result = await fn(TxConn(conn))
            await conn.commit()
            return result
        except BaseException:
            try:
                await conn.rollback()
            except Exception:  # noqa: BLE001 - rollback on a broken connection
                conn.close()
            raise
    finally:
        pool.release(conn)


def in_dry_run_scope() -> bool:
    return _pinned.get() is not None


@asynccontextmanager
async def dry_run_scope() -> AsyncIterator[None]:
    """Pin the current task (and its children) to one rolled-back transaction."""
    if not config.dry_run or _pinned.get() is not None:
        yield
        return
    pool = await _get_pool()
    conn = await pool.acquire()
    pinned = _Pinned(conn)
    token = _pinned.set(pinned)
    try:
        await conn.autocommit(False)
        yield
    finally:
        _pinned.reset(token)
        async with pinned.lock:
            try:
                await conn.rollback()
                await conn.autocommit(True)
            except Exception:  # noqa: BLE001
                conn.close()
        pool.release(conn)


def spawn(coro_fn: Callable[[], Awaitable[Any]], name: str | None = None) -> asyncio.Task:
    """Start a detached background coroutine.

    The task never inherits a dry-run connection pinned by the request that
    spawned it (that connection is rolled back and returned to the pool when
    the request ends); in dry-run mode it gets its own rolled-back scope.
    """

    async def runner() -> Any:
        _pinned.set(None)
        async with dry_run_scope():
            return await coro_fn()

    ctx = contextvars.copy_context()
    task = asyncio.get_running_loop().create_task(runner(), name=name, context=ctx)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


_background: set[asyncio.Task] = set()
