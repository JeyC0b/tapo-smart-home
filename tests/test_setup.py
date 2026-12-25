"""`python -m tapo setup` and install.py: the choice of the database, and the settings it leaves in .env."""

import ast
import io
import os
import re
from dataclasses import replace
from pathlib import Path

import pymysql
import pytest
from dotenv import dotenv_values

from tapo import config, setup
from tapo.config import ROOT


class Installation:
    """A folder with nothing but .env.example. `answers` are typed in; `calls` are the commands that were started."""

    def __init__(self, folder):
        self.env, self.answers, self.calls = folder / ".env", [], []

    def answer(self, _question=""):
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def call(self, command, env, **_):
        self.calls.append(command[1:])
        self.engine = env.get("DB_ENGINE")  # the one that gets the tables
        return 0

    def values(self):
        return dotenv_values(self.env)


@pytest.fixture
def new(tmp_path, monkeypatch):
    installation = Installation(tmp_path)
    monkeypatch.setattr(setup, "ENV", installation.env)
    monkeypatch.setattr(setup, "config", replace(config.config, db_engine=""))
    monkeypatch.setattr(setup, "_somebody_answers", lambda: True)
    monkeypatch.setattr("builtins.input", installation.answer)
    monkeypatch.setattr(setup.getpass, "getpass", installation.answer)
    monkeypatch.setattr(setup.subprocess, "call", installation.call)
    monkeypatch.setattr(setup, "server_problem", lambda v: None)
    return installation


def test_sqlite_needs_one_key(new):
    new.answers = [""]
    assert setup.run() == 0
    assert new.values()["DB_ENGINE"] == "sqlite" and new.calls == [["-m", "tapo", "migrate"]]
    if os.name != "nt":
        assert new.env.stat().st_mode & 0o777 == 0o600


@pytest.mark.skipif(os.name == "nt", reason="Windows has no such permissions")
def test_the_password_is_for_the_owner_only(new):
    """Also in an .env that was copied from .env.example by hand, for everybody to read."""
    new.env.write_text("PORT=3005\n", encoding="utf-8")
    new.env.chmod(0o644)
    new.answers = ["2", "", "", "", "", "secret"]
    assert setup.run(keep=True) == 0 and new.values()["DB_PASSWORD"] == "secret" and new.values()["PORT"] == "3005"
    assert new.env.stat().st_mode & 0o777 == 0o600


def test_mariadb_asks_for_the_server(new, capsys):
    new.answers = ["3", "2", "db.lan", "3307", "home", "me", "it's #1 \"\\$x"]
    assert setup.run() == 0
    v = new.values()
    assert (v["DB_ENGINE"], v["DB_HOST"], v["DB_PORT"], v["DB_NAME"], v["DB_USER"], v["DB_PASSWORD"]) == (
        "mariadb", "db.lan", "3307", "home", "me", "it's #1 \"\\$x")
    assert "Please enter 1 or 2." in capsys.readouterr().out and new.calls


def test_a_server_that_does_not_answer_can_be_tried_again(new, monkeypatch, capsys):
    problems = ["No connection: refused", None]
    monkeypatch.setattr(setup, "server_problem", lambda v: problems.pop(0))
    new.answers = ["", "", "", "", "wrong", "", "", "", "", "", "right"]
    assert setup.run("mariadb") == 0
    out = capsys.readouterr().out
    assert "refused" in out and "CREATE USER 'tapo'@'localhost'" in out and "wrong" not in out
    assert new.values()["DB_PASSWORD"] == "right"


def test_a_password_that_env_files_cannot_hold(new, capsys):
    new.answers = ["", "", "", "", "a${HOME}b"]
    assert setup.run("mariadb") == 1 and not new.env.exists() and not new.calls
    out = capsys.readouterr().out
    assert "DB_PASSWORD" in out and "a${HOME}b" not in out


@pytest.mark.parametrize("answers", [[], ["2"], ["2", "h"]])
def test_leaving_the_questions_changes_nothing(new, answers):
    new.answers = answers
    assert setup.run() == 1 and not new.env.exists() and not new.calls


def test_an_installation_keeps_its_choice(new, monkeypatch):
    """install.py after an update: no question, and .env stays as it is."""
    text = "# mine\nDB_HOST=localhost\nDB_PASSWORD='s p'\nPORT=3005\n"
    new.env.write_text(text, encoding="utf-8")
    monkeypatch.setattr(setup, "config", replace(config.config, db_engine="mariadb"))
    assert setup.run(keep=True) == 0
    assert new.env.read_text(encoding="utf-8") == text and new.calls == [["-m", "tapo", "migrate"]]


def test_changing_to_the_other_database(new, monkeypatch, capsys):
    new.env.write_text("DB_HOST=localhost\nDB_PASSWORD=x\nPORT=3005\n", encoding="utf-8")
    monkeypatch.setattr(setup, "config", replace(config.config, db_engine="mariadb"))
    monkeypatch.setenv("DB_ENGINE", "mariadb")  # this process has read .env, and passes on what it has read
    assert setup.run("sqlite") == 0 and new.engine == "sqlite"
    assert new.values() == {"DB_HOST": "localhost", "DB_PASSWORD": "x", "PORT": "3005", "DB_ENGINE": "sqlite"}
    assert "not taken over" in capsys.readouterr().out


def test_nobody_is_asked_without_a_terminal(new, monkeypatch):
    monkeypatch.setattr(setup, "_somebody_answers", lambda: False)
    assert setup.run() == 0 and new.values()["DB_ENGINE"] == "sqlite"


def test_values_go_to_the_line_that_suggests_them():
    text = (ROOT / ".env.example").read_text(encoding="utf-8")
    out = setup.with_values(text, {"DB_ENGINE": "mariadb", "DB_HOST": "db", "NEW_ONE": "1"})
    assert out.count("DB_HOST") == 1 and "\nDB_HOST=db\n" in out and "\nDB_ENGINE=mariadb\n" in out and out.endswith("\nNEW_ONE=1\n")
    changed = [a for a, b in zip(text.splitlines(), out.splitlines(), strict=False) if a != b]
    assert changed == ["DB_ENGINE=sqlite", "# DB_HOST=localhost"]


@pytest.mark.parametrize("before,after", [
    ("# DB_HOST=192.0.2.5\nDB_HOST=localhost\nPORT=1\n", "# DB_HOST=192.0.2.5\nDB_HOST=db\nPORT=1\n"),  # the old one is only a comment
    ("DB_HOST=a\nDB_HOST=b\n", "DB_HOST=a\nDB_HOST=db\n"),  # the last one counts
    ("export DB_HOST = a\n", "DB_HOST=db\n"), ("MY_DB_HOST=a\n", "MY_DB_HOST=a\nDB_HOST=db\n"), ("", "\nDB_HOST=db\n"),
])
def test_the_line_that_counts_is_replaced(before, after):
    out = setup.with_values(before, {"DB_HOST": "db"})
    assert out == after and dotenv_values(stream=io.StringIO(out))["DB_HOST"] == "db"


@pytest.mark.parametrize("version,problem", [
    ("10.11.15-MariaDB", None), ("11.8.3-MariaDB-ubu2404", None), ("10.6.1-MariaDB-log", None),
    ("10.5.9-MariaDB", "too old"), ("8.4.3", "MySQL"),
])
def test_only_a_server_that_works_is_accepted(monkeypatch, version, problem):
    class Server:
        __enter__ = cursor = lambda self: self
        __exit__ = execute = lambda self, *_: None

        def fetchone(self):
            return (version,)

    monkeypatch.setattr(setup.pymysql, "connect", lambda **_: Server())
    v = {"DB_HOST": "h", "DB_PORT": "3306", "DB_NAME": "n", "DB_USER": "u", "DB_PASSWORD": "p"}
    answer = setup.server_problem(v)
    assert answer is None if problem is None else problem in answer

    def refuse(**_):
        raise pymysql.err.OperationalError(1045, "Access denied for user 'u'")

    monkeypatch.setattr(setup.pymysql, "connect", refuse)
    assert setup.server_problem(v) == "No connection: Access denied for user 'u'"
    assert setup.server_problem({**v, "DB_PORT": "abc"}).startswith("No connection")


@pytest.mark.parametrize("env,engine", [
    ({}, ""), ({"DB_ENGINE": "SQLite "}, "sqlite"), ({"DB_ENGINE": "mariadb"}, "mariadb"),
    ({"DB_HOST": "localhost"}, "mariadb"), ({"DB_PASSWORD": "x"}, "mariadb"), ({"DB_ENGINE": "sqlite", "DB_HOST": "localhost"}, "sqlite"),
])
def test_installations_from_before_the_choice_stay_with_mariadb(monkeypatch, env, engine):
    for name in ("DB_ENGINE", "DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    assert config._db_engine() == engine


@pytest.mark.parametrize("raw,path", [
    ("~/tapo.db", Path.home() / "tapo.db"), ("mine.db", ROOT / "mine.db"), ("", ROOT / "data" / "tapo.db"),
    (str(ROOT.parent / "x.db"), ROOT.parent / "x.db"),
])
def test_where_the_file_is(monkeypatch, raw, path):
    monkeypatch.setenv("DB_PATH", raw)
    assert config.load_config().db_path == path


def test_a_mistyped_engine_is_reported(monkeypatch):
    monkeypatch.setenv("DB_ENGINE", "postgres")
    with pytest.raises(SystemExit, match="postgres"):
        config._db_engine()


def test_the_unit_starts_the_app_from_its_folder(capsys):
    assert setup.service() == 0
    unit = capsys.readouterr().out
    assert f"\nWorkingDirectory={ROOT}\n" in unit and re.search(r"^ExecStart=\S.* -m tapo serve$", unit, re.M)


def test_the_installer_can_tell_an_old_python_what_is_wrong():
    ast.parse((ROOT / "install.py").read_text(encoding="utf-8"), feature_version=(3, 6))
