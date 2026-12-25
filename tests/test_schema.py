"""db/schema.sql (MariaDB) and db/sqlite/schema.sql describe the same tables."""

import re
import sqlite3

import pytest

from tapo import rule_validation, settings
from tapo.config import ROOT
from tapo.migrate import _enum_values, statements
from tapo.sqlite_file import SCHEMA

MARIADB = (ROOT / "db" / "schema.sql").read_text(encoding="utf-8")
ONLY_MARIADB = {"updated_at"}  # for people who look into the database; the app does not use it


def split(body):
    """The definitions of a CREATE TABLE, one per column or key."""
    parts, depth, quoted = [""], 0, False
    for ch in body:
        quoted ^= ch == "'"
        depth += 0 if quoted else (ch == "(") - (ch == ")")
        if ch == "," and depth == 0 and not quoted:
            parts.append("")
        else:
            parts[-1] += ch
    return [" ".join(p.split()) for p in parts]


def mariadb_tables():
    """table → (columns, keys): column → (kind, may it be NULL, default, values of an ENUM)."""
    out = {}
    for sql in statements(MARIADB):
        m = re.match(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*)\) ENGINE", sql, re.S)
        if not m:
            continue
        columns, keys = {}, set()
        for part in split(m[2]):
            if key := re.search(r"FOREIGN KEY \((\w+)\) REFERENCES (\w+) ?\((\w+)\) ON DELETE (\w+)", part):
                keys.add(key.groups())
            elif key := re.match(r"PRIMARY KEY \((.+)\)", part):
                keys.add(("PRIMARY", key[1].replace(" ", "")))
            elif not part.startswith("INDEX "):
                name, type_, values, rest = re.match(r"(\w+) (\w+)(?:\((.*?)\))?(?=\s|$)(.*)", part).groups()
                kind = {"VARCHAR": "TEXT", "CHAR": "TEXT", "JSON": "TEXT", "ENUM": "TEXT", "DECIMAL": "REAL", "DOUBLE": "REAL"}.get(type_, type_)
                kind = "INTEGER" if kind.endswith("INT") else kind
                default = re.search(r"DEFAULT ('[^']*'|[\w.]+)", rest)
                if "UNIQUE" in rest:
                    keys.add(("UNIQUE", name))
                if "PRIMARY KEY" in rest:
                    keys.add(("PRIMARY", name))
                columns[name] = (kind, "NOT NULL" not in rest and "PRIMARY KEY" not in rest,
                                 None if default is None or default[1] == "NULL" else default[1], _enum_values(values) if type_ == "ENUM" else None)
        out[m[1]] = {c: v for c, v in columns.items() if c not in ONLY_MARIADB}, keys
    return out


def sqlite_tables():
    text = SCHEMA.read_text(encoding="utf-8")
    conn = sqlite3.connect(":memory:")
    conn.executescript(text)
    out = {}
    for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'").fetchall():
        block = text[text.index(f"CREATE TABLE IF NOT EXISTS {table} ("):]
        columns, keys, primary = {}, set(), {}
        for _, name, kind, notnull, default, pk in conn.execute(f"PRAGMA table_info({table})"):
            comment = re.search(rf"^  {name} .*?--(.*)$", block[:block.index("\n);")], re.M)
            columns[name] = (kind, not notnull and not pk, "CURRENT_TIMESTAMP" if default == "datetime('now', 'localtime')" else default,
                             comment[1].strip() if comment else None)
            if pk:
                primary[pk] = name
        keys.add(("PRIMARY", ",".join(primary[i] for i in sorted(primary))))
        for _, name, unique, origin, _ in conn.execute(f"PRAGMA index_list({table})").fetchall():
            if unique and origin == "u":
                keys.add(("UNIQUE", conn.execute(f"PRAGMA index_info({name})").fetchone()[2]))
        for row in conn.execute(f"PRAGMA foreign_key_list({table})"):
            keys.add((row[3], row[2], row[4], row[6]))
        out[table] = columns, keys
    return out


def test_both_databases_have_the_same_tables():
    maria, lite = mariadb_tables(), sqlite_tables()
    assert len(maria) == 16 and list(maria) == list(lite)
    for table, (columns, keys) in maria.items():
        assert list(columns) == list(lite[table][0]), table
        assert keys == lite[table][1], table
        for name, (kind, null, default, values) in columns.items():
            has = lite[table][0][name]
            assert (kind, null, default) == has[:3], f"{table}.{name}"
            if values:  # an ENUM: the words that are allowed stand in the comment
                assert has[3] == ", ".join(values), f"{table}.{name}"


def test_ids_are_never_given_out_twice():
    text = SCHEMA.read_text(encoding="utf-8")
    auto = re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \(\s+id\s+INTEGER PRIMARY KEY AUTOINCREMENT", text)
    assert auto == [t for t, sql in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+) \((.*?)\) ENGINE", MARIADB, re.S) if "AUTO_INCREMENT" in sql]


def test_the_settings_that_mariadb_starts_with_are_those_of_the_code():
    """SQLite has no rows for them: a setting that is missing has the value from settings.DEFAULTS."""
    insert = next(s for s in statements(MARIADB) if s.startswith("INSERT IGNORE INTO app_settings (k,v) VALUES"))
    written = dict(re.findall(r"\('(\w+)','([^']*)'\)", insert))
    assert len(written) == 15
    for key, value in written.items():
        default = settings.DEFAULTS.get(key, "")
        assert value == str(int(default) if isinstance(default, bool) else default), key


@pytest.mark.parametrize("table,column,words", [
    ("app_rule_conditions", "metric", rule_validation.VALID_METRICS),
    ("app_rule_conditions", "operator", rule_validation.VALID_OPS),
    ("app_rule_conditions", "source_type", rule_validation.VALID_SOURCES),
    ("app_rule_conditions", "http_method", rule_validation.VALID_HTTP_METHODS),
    ("app_rules", "trigger_type", rule_validation.VALID_TRIGGERS),
    ("app_rules", "action", rule_validation.VALID_RULE_ACTIONS),
    ("app_rule_actions", "kind", rule_validation.VALID_ACTION_KINDS),
])
def test_the_app_itself_refuses_other_words(table, column, words):
    """SQLite would store any text: what MariaDB lists in an ENUM must be checked before."""
    assert set(words) == set(mariadb_tables()[table][0][column][3])
