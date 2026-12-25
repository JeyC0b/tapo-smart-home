"""The SQLite file: created, brought up to date and copied. (For MariaDB, migrate.py does the first two.)

An update adds what `db/sqlite/schema.sql` has and the file does not. The app does that whenever it starts.
"""

from __future__ import annotations

import datetime as dt
import os
import sqlite3
from contextlib import closing
from pathlib import Path

from . import db_sqlite
from .config import ROOT

SCHEMA = ROOT / "db" / "sqlite" / "schema.sql"
KEEP_BACKUPS = 3
#: What can go wrong with a file, for a message instead of a traceback.
PROBLEMS = (OSError, sqlite3.Error)


def _contents(conn: sqlite3.Connection) -> dict[str, tuple[str, str]]:
    """name → (type, statement) of the tables and indexes that were created by a statement."""
    return {name: (kind, sql) for kind, name, sql in conn.execute(
        "SELECT type, name, sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite!_%' ESCAPE '!'")}


def missing(conn: sqlite3.Connection) -> list[str]:
    """The statements that bring a file up to date with the schema."""
    with closing(sqlite3.connect(":memory:")) as wanted:
        wanted.executescript(SCHEMA.read_text(encoding="utf-8"))
        have, out = _contents(conn), []
        for name, (kind, sql) in _contents(wanted).items():
            if name not in have:
                out.append(sql)
            elif kind == "table":
                columns = {r[1] for r in conn.execute(f"PRAGMA table_info({name})")}
                for _, column, type_, notnull, default, _ in wanted.execute(f"PRAGMA table_info({name})"):
                    if column not in columns:
                        out.append(f"ALTER TABLE {name} ADD COLUMN {column} {type_}" + (" NOT NULL" if notnull else "")
                                   + (f" DEFAULT {default}" if default is not None else ""))
        return out


def back_up(path: Path, target: Path | None = None, note: str = "") -> Path:
    """A complete copy of the file, also while the app is running. (Copying it by hand could miss what is still in
    the -wal file next to it.) By default into `backups/` next to the file."""
    target = target or path.parent / "backups" / f"{path.stem}-{note}{dt.datetime.now():%Y-%m-%d-%H%M%S}{path.suffix}"
    _private_file(target)
    try:
        with closing(db_sqlite.connect(path)) as source, closing(sqlite3.connect(target)) as copy:
            source.backup(copy)
    except BaseException:  # the disk is full, for example: half a copy must not take the place of a good one
        target.unlink(missing_ok=True)
        raise
    return target


def _private_file(path: Path) -> None:
    """The database holds the password of the Tapo account: only its owner may read it."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))


def update_file(path: Path, dry_run: bool = False) -> list[str]:
    """Create the file, or add what a newer version of the app needs. Returns the statements ([]: up to date)."""
    if dry_run and not path.exists():
        with closing(sqlite3.connect(":memory:")) as empty:
            return missing(empty)
    if not path.exists():
        _private_file(path)
    with closing(db_sqlite.connect(path)) as conn:
        todo = missing(conn)
        if dry_run or not todo:
            return todo
        if _contents(conn):
            back_up(path, note="before-update-")
            # Only these: the copies that `python -m tapo backup` makes belong to the user.
            for old in sorted((path.parent / "backups").glob(f"{path.stem}-before-update-*{path.suffix}"))[:-KEEP_BACKUPS]:
                old.unlink()
        conn.execute("BEGIN IMMEDIATE")
        try:
            for sql in todo:
                conn.execute(sql)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:  # after some errors SQLite has already undone it
                conn.execute("ROLLBACK")
            raise
    return todo


def prepare_file(path: Path) -> str | None:
    """update_file(), and what it did in words; None: nothing."""
    new, todo = not path.exists(), update_file(path)
    return f"{path}: " + ("created." if new else f"updated, {len(todo)} change(s).") if todo else None
