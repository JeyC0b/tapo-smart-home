"""Creates and upgrades the tables (`python -m tapo migrate`).

SQLite: see sqlite_file.py. The app does that by itself whenever it starts.

MariaDB: `run()` applies `db/schema.sql` (CREATE TABLE IF NOT EXISTS / INSERT IGNORE — safe to
re-run) and then every `db/migrations/v*.sql` in version order. The migration
files are idempotent, so no bookkeeping table is needed.

Because every file runs again on each `migrate`, an ENUM redefinition from an old
migration (v9: widget kinds without 'line') would drop values added later, and
MariaDB outside strict SQL mode silently rewrites every row holding a dropped value
to ''. ENUM changes therefore never remove a value the column has now
(see `never_narrow_enum`).
"""

from __future__ import annotations

import re
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any, TextIO

import pymysql

from .config import ROOT, config

# Duplicates are expected when re-running against an up-to-date database.
IGNORED_ERRORS = {1050, 1060, 1061}  # table exists, duplicate column, duplicate key

# `-- text` and a bare `--` (MariaDB ends a comment line at the newline as well). A bare one that is
# left in place would hide the statement behind it from `never_narrow_enum`.
_COMMENT = re.compile(r"(^|\s)--(?:\s.*)?$")
# ALTER TABLE t MODIFY [COLUMN] c ENUM('a','b',...) ...
_ENUM_MODIFY = re.compile(
    r"^ALTER\s+TABLE\s+`?(?P<table>\w+)`?\s+MODIFY\s+(?:COLUMN\s+)?`?(?P<column>\w+)`?\s+ENUM\s*\((?P<values>[^)]*)\)",
    re.IGNORECASE,
)
_ENUM_VALUE = re.compile(r"'((?:[^']|'')*)'")


def statements(sql: str) -> list[str]:
    """Split a script into statements; `-- ` comments are removed first (they appear inside ALTERs)."""
    sql = sql.lstrip("﻿").replace("\r\n", "\n").replace("\r", "\n")
    sql = "\n".join(_COMMENT.sub("", line) for line in sql.split("\n"))
    return [s.strip() for s in sql.split(";") if s.strip()]


def _enum_values(spec: str) -> list[str]:
    return [v.replace("''", "'") for v in _ENUM_VALUE.findall(spec)]


def never_narrow_enum(cur: Any, stmt: str) -> tuple[str, list[str]]:
    """Rewrite `ALTER TABLE … MODIFY … ENUM(…)` so it keeps every value the column has now.

    Returns the (possibly rewritten) statement and the current values that were kept.
    """
    m = _ENUM_MODIFY.match(stmt)
    if not m:
        return stmt, []
    cur.execute(
        "SELECT COLUMN_TYPE FROM information_schema.COLUMNS"
        " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s",
        (m["table"], m["column"]),
    )
    row = cur.fetchone()
    current = str(row[0]) if row else ""
    if not current.lower().startswith("enum("):
        return stmt, []
    wanted = _enum_values(m["values"])
    kept = [v for v in _enum_values(current) if v not in wanted]
    if not kept:
        return stmt, []
    values = ",".join("'" + v.replace("'", "''") + "'" for v in wanted + kept)
    return stmt[: m.start("values")] + values + stmt[m.end("values"):], kept


def _version(name: str) -> int:
    m = re.match(r"^v(\d+)", name)
    return int(m.group(1)) if m else sys.maxsize


def migration_files(only: str | None = None) -> list[Path]:
    files: list[Path] = []
    if not only:
        files.append(ROOT / "db" / "schema.sql")
    mig = ROOT / "db" / "migrations"
    if mig.is_dir():
        names = [p for p in mig.iterdir() if p.suffix == ".sql" and (not only or p.name.startswith(only))]
        files += sorted(names, key=lambda p: (_version(p.name), p.name))
    return files


def _say(text: str, stream: TextIO | None = None) -> None:
    """Print a line. Output that nobody takes any more (a closed pipe, a full disk) must not end a migration halfway."""
    with suppress(OSError):
        print(text, file=stream)


def _run_sqlite(dry_run: bool) -> int:
    from . import sqlite_file  # only here: MariaDB works without the sqlite module of Python, which some builds lack

    try:
        if dry_run:
            todo = sqlite_file.update_file(config.db_path, dry_run=True)
            for sql in todo:
                _say(f"{sql};\n")
            _say(f"{config.db_path}: {len(todo)} statement(s) to execute. Nothing was changed.")
        else:
            _say(sqlite_file.prepare_file(config.db_path) or f"{config.db_path}: up to date.")
        return 0
    except sqlite_file.PROBLEMS as e:
        _say(f"The database {config.db_path} cannot be used: {e}")
        return 1


def run(only: str | None = None, dry_run: bool = False) -> int:
    """Create or upgrade the tables; with dry_run only print what would be executed."""
    if config.db_engine == "sqlite":
        return _run_sqlite(dry_run)
    conn = pymysql.connect(
        host=config.db_host, port=config.db_port, user=config.db_user, password=config.db_password,
        database=config.db_name, charset="utf8mb4", autocommit=True,
    )
    failed = 0
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT VERSION()")
            version = str(cur.fetchone()[0])
        if "mariadb" not in version.lower():
            _say(f"Warning: this is not MariaDB ({version}). The migrations use MariaDB syntax "
                 "(ADD COLUMN IF NOT EXISTS) and will partly fail.", sys.stderr)
        for file in migration_files(only):
            rel = file.relative_to(ROOT)
            stmts = statements(file.read_text(encoding="utf-8"))
            ok = 0
            with conn.cursor() as cur:
                for stmt in stmts:
                    try:
                        stmt, kept = never_narrow_enum(cur, stmt)
                        if kept:
                            _say(f"  {rel}: keeping the existing ENUM value(s) {kept}")
                        if dry_run:
                            _say(f"-- {rel}\n{stmt};\n")
                        else:
                            cur.execute(stmt)
                        ok += 1
                    except pymysql.MySQLError as e:
                        code = e.args[0] if e.args else None
                        if code in IGNORED_ERRORS:
                            ok += 1
                            continue
                        failed += 1
                        _say(f"FAILED {rel}: {code} {e.args[1] if len(e.args) > 1 else e}\n  {stmt[:160]}", sys.stderr)
            # Words instead of a check mark, which most encodings of a redirected output on Windows do not have.
            _say(f"{'ok' if ok == len(stmts) else 'FAILED'} {rel}: {ok}/{len(stmts)} statements")
    finally:
        conn.close()
    if failed:
        _say(f"\n{failed} statement(s) failed.", sys.stderr)
        return 1
    _say("\nDry run: nothing was executed." if dry_run else "\nDatabase is up to date.")
    return 0
