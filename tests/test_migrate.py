"""Migration runner: statement splitting, the "never drop an ENUM value" guard, output that cannot be written."""

import io
import re
import sys
from contextlib import nullcontext
from dataclasses import replace

import pytest

from tapo import migrate
from tapo.__main__ import main
from tapo.migrate import _ENUM_MODIFY, _enum_values, migration_files, never_narrow_enum, statements

WIDGET_KINDS_NOW = "enum('device','sensor','http','label','spacer','group','line','chart')"


class FakeCursor:
    """Answers the information_schema lookup with a fixed column type."""

    def __init__(self, column_type):
        self.column_type = column_type
        self.queries = []

    def execute(self, sql, args=None):
        self.queries.append((sql, args))

    def fetchone(self):
        return None if self.column_type is None else (self.column_type,)


def test_statements_strip_comments_and_split():
    sql = "-- header\nALTER TABLE t\n  ADD COLUMN a INT, -- inline\n  ADD COLUMN b INT;\n\n;UPDATE t SET a = 1;"
    assert statements(sql) == ["ALTER TABLE t\n  ADD COLUMN a INT,\n  ADD COLUMN b INT", "UPDATE t SET a = 1"]


def test_enum_values_handle_quotes():
    assert _enum_values("'a','it''s','c'") == ["a", "it's", "c"]


def test_old_enum_migration_keeps_newer_values():
    old = "ALTER TABLE app_widgets\n  MODIFY COLUMN kind ENUM('device','sensor','http','label','spacer','group') NOT NULL"
    cur = FakeCursor(WIDGET_KINDS_NOW)
    stmt, kept = never_narrow_enum(cur, old)
    assert kept == ["line", "chart"]
    assert stmt == (
        "ALTER TABLE app_widgets\n  MODIFY COLUMN kind "
        "ENUM('device','sensor','http','label','spacer','group','line','chart') NOT NULL"
    )
    assert cur.queries[0][1] == ("app_widgets", "kind")


def test_extending_enum_is_left_alone():
    new = "ALTER TABLE app_widgets MODIFY COLUMN kind ENUM('device','sensor','http','label','spacer','group','line','chart','x') NOT NULL"
    assert never_narrow_enum(FakeCursor(WIDGET_KINDS_NOW), new) == (new, [])


def test_other_statements_are_not_touched():
    cur = FakeCursor(WIDGET_KINDS_NOW)
    for sql in ("CREATE TABLE IF NOT EXISTS x (id INT)", "ALTER TABLE t ADD COLUMN c INT",
                "ALTER TABLE t MODIFY COLUMN c VARCHAR(10)"):
        assert never_narrow_enum(cur, sql) == (sql, [])
    assert cur.queries == []


def test_missing_or_non_enum_column_is_left_alone():
    sql = "ALTER TABLE t MODIFY COLUMN c ENUM('a') NOT NULL"
    assert never_narrow_enum(FakeCursor(None), sql) == (sql, [])
    assert never_narrow_enum(FakeCursor("varchar(16)"), sql) == (sql, [])


def _schema_enums(file):
    """(table, column) → values, from the CREATE TABLE statements."""
    out = {}
    for stmt in statements(file.read_text(encoding="utf-8")):
        if t := re.match(r"CREATE TABLE IF NOT EXISTS `?(\w+)`?", stmt):
            for column, values in re.findall(r"^\s*`?(\w+)`?\s+ENUM\s*\(([^)]*)\)", stmt, re.MULTILINE | re.IGNORECASE):
                out[t[1], column] = _enum_values(values)
    return out


def test_no_migration_file_drops_an_enum_value_of_the_schema():
    """Every file runs again on each `migrate`. A bare `--` line in v10 once hid its ALTER from the guard,
    and every chart widget lost its kind."""
    schema, *migrations = migration_files()
    current = _schema_enums(schema)
    assert "chart" in current["app_widgets", "kind"]
    seen = 0
    for file in migrations:
        for stmt in statements(file.read_text(encoding="utf-8")):
            assert not stmt.startswith("--"), file.name
            if "ENUM" not in stmt.upper() or "MODIFY" not in stmt.upper():
                continue
            for (table, column), values in current.items():
                column_type = "enum(" + ",".join(f"'{v}'" for v in values) + ")"
                guarded, _ = never_narrow_enum(FakeCursor(column_type), stmt)
                m = _ENUM_MODIFY.match(stmt)
                assert m, f"{file.name}: the guard does not recognise {stmt[:80]!r}"
                if (m["table"], m["column"]) == (table, column):
                    seen += 1
                    assert set(values) <= set(_enum_values(_ENUM_MODIFY.match(guarded)["values"])), file.name
    assert seen, "the migrations have ENUM changes to check"


def test_bare_comment_line_does_not_hide_the_statement():
    assert statements("--\n-- text\nALTER TABLE t ADD COLUMN a INT;\n--") == ["ALTER TABLE t ADD COLUMN a INT"]


# ---------------------------------------------------------------- the command and its output
SCHEMA = "CREATE TABLE a (name TEXT)"
MIGRATIONS = {"v2_mark.sql": "INSERT INTO a VALUES ('✓ done')", "v10_last.sql": "INSERT INTO a VALUES ('last')"}


@pytest.fixture
def executed(tmp_path, monkeypatch):
    """Three small files to migrate. Returns the statements that have reached the database."""
    (tmp_path / "db" / "migrations").mkdir(parents=True)
    (tmp_path / "db" / "schema.sql").write_text(SCHEMA + ";", encoding="utf-8")
    for name, sql in MIGRATIONS.items():
        (tmp_path / "db" / "migrations" / name).write_text(sql + ";", encoding="utf-8")
    done = []

    class Database:
        def cursor(self):
            return nullcontext(self)

        def execute(self, sql, args=None):
            done.append(sql)

        def fetchone(self):
            return ("11.8.3-MariaDB",)

        def close(self):
            pass

    monkeypatch.setattr(migrate, "ROOT", tmp_path)
    monkeypatch.setattr(migrate, "config", replace(migrate.config, db_engine="mariadb"))
    monkeypatch.setattr(migrate.pymysql, "connect", lambda **_: Database())
    return done


class ClosedPipe(io.StringIO):
    def write(self, s):
        raise BrokenPipeError(32, "Broken pipe")


def test_migrate_finishes_when_its_output_has_no_check_mark(executed, monkeypatch):
    """Output redirected on Windows is cp1250: the command ended after the first file, with the rest undone."""
    out = io.BytesIO()
    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(out, encoding="cp1250", write_through=True))
    assert main(["migrate"]) == 0
    assert executed[1:] == [SCHEMA, *MIGRATIONS.values()]
    assert re.findall(r"^ok .*?(\w+\.sql): 1/1 statements\r?$", out.getvalue().decode("cp1250"), re.MULTILINE) == ["schema.sql", *MIGRATIONS]

    # A dry run prints the statements themselves, with whatever is in them.
    assert main(["migrate", "--dry-run"]) == 0
    assert "INSERT INTO a VALUES ('\\u2713 done');" in out.getvalue().decode("cp1250")
    assert "INSERT INTO a VALUES ('last');" in out.getvalue().decode("cp1250")


def test_migrate_finishes_when_nobody_takes_its_output(executed, monkeypatch):
    """`migrate | head -1`, or a connection that is lost during an update."""
    monkeypatch.setattr(sys, "stdout", ClosedPipe())
    monkeypatch.setattr(sys, "stderr", ClosedPipe())
    assert main(["migrate"]) == 0
    assert executed[1:] == [SCHEMA, *MIGRATIONS.values()]
