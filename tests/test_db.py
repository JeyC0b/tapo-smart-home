"""Transactions that the database undoes because of a concurrent one."""

import asyncio

import pymysql
import pytest

from tapo import db


def run_tx(monkeypatch, *errors):
    """db.tx with a transaction that fails with `errors` first → (result, number of attempts)."""
    left, attempts = list(errors), []

    async def once(fn):
        attempts.append(1)
        if left:
            raise left.pop(0)
        return await fn(None)

    async def no_wait(_):
        pass

    async def fn(_):
        return "done"

    monkeypatch.setattr(db, "_tx_once", once)
    monkeypatch.setattr(db.asyncio, "sleep", no_wait)
    return asyncio.run(db.tx(fn)), len(attempts)


def test_a_conflict_is_repeated(monkeypatch):
    # 1020: MariaDB 11.6+ with its default innodb_snapshot_isolation = ON
    errors = pymysql.err.OperationalError(1020, "Record has changed since last read"), pymysql.err.OperationalError(1213, "Deadlock")
    assert run_tx(monkeypatch, *errors) == ("done", 3)


def test_other_errors_are_not(monkeypatch):
    with pytest.raises(pymysql.err.IntegrityError):
        run_tx(monkeypatch, pymysql.err.IntegrityError(1062, "Duplicate entry"))


def test_it_gives_up_in_the_end(monkeypatch):
    with pytest.raises(pymysql.err.OperationalError):
        run_tx(monkeypatch, *[pymysql.err.OperationalError(1213, "Deadlock")] * 20)
