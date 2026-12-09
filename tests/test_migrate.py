"""Migration runner: statement splitting and the "never drop an ENUM value" guard."""

from tapo.migrate import _enum_values, never_narrow_enum, statements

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
