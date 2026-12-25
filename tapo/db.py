"""The database, behind the same few functions whether it is a file (SQLite) or a server (MariaDB).

* `q()` returns rows as dicts: DATETIME as naive local datetimes, TIME as 'HH:MM:SS', decimals as
  float, JSON as text. `q1()` returns the first row or None.
* `execute()` returns `(rowcount, lastrowid)`.
* `tx()` runs several statements atomically.

Statements are written for MariaDB, with `%s` for the values; db_sqlite.translate() puts what SQLite
spells differently into its words. Always pass values as parameters.

Dry-run mode (`TAPO_DRY_RUN=1`, development only): every HTTP request runs inside a transaction that is
rolled back when the request ends, so the app can be exercised against a live database without
persisting anything.
"""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any, Protocol, TypeVar

from .config import NO_DATABASE, config

T = TypeVar("T")

# Errors that callers look for, by the number MariaDB gives them. db_sqlite reports its own ones by the same number.
ER_DUP_ENTRY = 1062
ER_NO_SUCH_TABLE = 1146
ER_LOCK_WAIT_TIMEOUT = 1205
ER_NO_REFERENCED_ROW = 1452


class TxConn(Protocol):
    """What the function of a `tx()` gets: statements inside that transaction."""

    async def execute(self, sql: str, params: Sequence[Any] | None = None) -> tuple[int, int]: ...

    async def q(self, sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]: ...


def _choose() -> Any:
    if config.db_engine == "sqlite":
        from .db_sqlite import SQLite

        return SQLite(config.db_path)
    if config.db_engine == "mariadb":
        from . import db_mariadb

        return db_mariadb
    raise SystemExit(NO_DATABASE)


backend: Any = _choose()


async def check() -> None:
    """Raises an error when the database cannot be used (for monitoring)."""
    await backend.check()


def describe() -> str:
    """Which database is used, for people."""
    return backend.describe()


async def init_pool() -> None:
    await backend.connect()


async def close_pool() -> None:
    await backend.close()


def error_code(exc: BaseException) -> int | None:
    """The number of an error of the database; None when it was not the database."""
    return backend.error_code(exc)


def is_conflict(exc: BaseException) -> bool:
    return backend.is_conflict(exc)


def is_connection_error(exc: BaseException) -> bool:
    """The database cannot be used at the moment (used to quiet log spam, and to try again)."""
    return backend.is_connection_error(exc)


async def q(sql: str, params: Sequence[Any] | None = None) -> list[dict[str, Any]]:
    """SELECT → list of row dicts."""
    return await backend.run(sql, params, True)


async def q1(sql: str, params: Sequence[Any] | None = None) -> dict[str, Any] | None:
    rows = await q(sql, params)
    return rows[0] if rows else None


async def execute(sql: str, params: Sequence[Any] | None = None) -> tuple[int, int]:
    """INSERT/UPDATE/DELETE → (affected rows, last insert id)."""
    return await backend.run(sql, params, False)


async def enum_values(table: str, column: str) -> frozenset[str] | None:
    """The values that a column accepts; None: any text."""
    return await backend.enum_values(table, column)


async def tx(fn: Callable[[TxConn], Awaitable[T]]) -> T:
    """Run `fn` in one transaction: commit on success, roll back on any exception.

    After a conflict with a concurrent transaction `fn` runs again from the start, so it must not
    do anything outside the database that adds up.
    """
    return await backend.tx(fn)


def in_dry_run_scope() -> bool:
    return backend.pinned_var.get() is not None


@asynccontextmanager
async def dry_run_scope() -> AsyncIterator[None]:
    """Pin the current task (and its children) to one rolled-back transaction."""
    if not config.dry_run or in_dry_run_scope():
        yield
        return
    async with backend.dry_run_scope():
        yield


def spawn(coro_fn: Callable[[], Awaitable[Any]], name: str | None = None) -> asyncio.Task:
    """Start a detached background coroutine.

    The task never inherits a connection pinned by whoever spawned it (that one is given
    back when the request or the transaction ends); in dry-run mode it gets its own
    rolled-back scope.
    """

    async def runner() -> Any:
        backend.pinned_var.set(None)
        async with dry_run_scope():
            return await coro_fn()

    ctx = contextvars.copy_context()
    task = asyncio.get_running_loop().create_task(runner(), name=name, context=ctx)
    _background.add(task)
    task.add_done_callback(_background.discard)
    return task


_background: set[asyncio.Task] = set()
