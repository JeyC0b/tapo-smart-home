"""The SQLite file: created, brought up to date by a newer version, and copied while the app is running."""

import os
import re
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from dataclasses import replace

import pytest

from tapo import config, db_sqlite, migrate, sqlite_file
from tapo.__main__ import main


def rows(path, sql):
    with closing(sqlite3.connect(path)) as conn:
        return conn.execute(sql).fetchall()


def structure(path):
    return sorted((kind, name) for kind, name in rows(path, "SELECT type, name FROM sqlite_master WHERE sql IS NOT NULL"))


@pytest.fixture
def older(tmp_path):
    """A file as an older version of the app has left it: without a table, a column with a default, one without, and an index."""
    text = sqlite_file.SCHEMA.read_text(encoding="utf-8")
    text = re.sub(r"CREATE TABLE IF NOT EXISTS app_device_group_members .*?\n\);", "", text, flags=re.S)
    text = re.sub(r"\n  guest_control .*", "", text)
    text = re.sub(r"\n  last_command_at .*", "", text)
    text = re.sub(r"CREATE INDEX IF NOT EXISTS logs_created .*", "", text)
    path = tmp_path / "tapo.db"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(text)
        conn.execute("INSERT INTO app_devices (device_id, custom_name) VALUES ('a', 'Lamp')")
        conn.commit()
    return path


def test_a_new_file_is_complete_and_private(tmp_path):
    path = tmp_path / "data" / "tapo.db"
    assert len(sqlite_file.update_file(path)) > 30
    assert sqlite_file.update_file(path) == [] and not (path.parent / "backups").exists()
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600 and stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700


def test_a_newer_version_adds_what_is_missing(older, tmp_path):
    before = structure(older)
    todo = sqlite_file.update_file(older, dry_run=True)
    assert len(todo) == 4 and structure(older) == before and not (tmp_path / "backups").exists()

    assert sqlite_file.update_file(older) == todo and sqlite_file.update_file(older) == []
    new = tmp_path / "new.db"
    sqlite_file.update_file(new)
    assert structure(older) == structure(new)
    assert rows(older, "SELECT custom_name, guest_control, last_command_at FROM app_devices") == [("Lamp", 1, None)]
    copy, = (tmp_path / "backups").iterdir()
    assert structure(copy) == before and rows(copy, "SELECT custom_name FROM app_devices") == [("Lamp",)]


def test_an_update_that_fails_changes_nothing(older, monkeypatch):
    before, real = structure(older), sqlite_file.missing
    monkeypatch.setattr(sqlite_file, "missing", lambda conn: [*real(conn), "ALTER TABLE app_nothing ADD COLUMN a INTEGER"])
    with pytest.raises(sqlite3.OperationalError):
        sqlite_file.update_file(older)
    assert structure(older) == before


def test_only_the_last_automatic_copies_are_kept(older, tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    mine = [f"tapo-2026-01-0{day}-120000.db" for day in range(1, 6)]  # made by `python -m tapo backup`
    for name in (*mine, *(f"tapo-before-update-2026-01-0{day}-120000.db" for day in range(1, 6))):
        (folder / name).touch()
    sqlite_file.update_file(older)
    names = sorted(p.name for p in folder.iterdir())
    assert names[:5] == mine and len(names) == 5 + sqlite_file.KEEP_BACKUPS and names[5] == "tapo-before-update-2026-01-04-120000.db"


def test_half_a_copy_is_not_left_behind(older, tmp_path, monkeypatch):
    """The disk is full, and systemd starts the app again and again: empty copies must not push out the good ones."""
    folder = tmp_path / "backups"
    folder.mkdir()
    good = [f"tapo-before-update-2026-01-0{day}-120000.db" for day in (1, 2, 3)]
    for name in good:
        (folder / name).touch()

    class FullDisk(sqlite3.Connection):
        def backup(self, *_, **__):
            raise sqlite3.OperationalError("database or disk is full")

    real = sqlite3.connect
    monkeypatch.setattr(db_sqlite.sqlite3, "connect", lambda *a, **k: real(*a, **{**k, "factory": FullDisk}))
    before = structure(older)
    for _ in range(4):
        with pytest.raises(sqlite3.OperationalError):
            sqlite_file.update_file(older)
    with pytest.raises(sqlite3.OperationalError):
        sqlite_file.back_up(older, tmp_path / "copy.db")
    monkeypatch.undo()
    assert sorted(p.name for p in folder.iterdir()) == good and not (tmp_path / "copy.db").exists() and structure(older) == before


def test_a_copy_contains_what_was_saved_last(database, tmp_path):
    """What the running app has just saved is still in the -wal file next to the database."""
    with closing(db_sqlite.connect(database.path)) as app:
        app.execute("PRAGMA wal_autocheckpoint = 0")
        app.execute("INSERT INTO app_logs (source, message) VALUES ('test', 'just now')")
        copy = sqlite_file.back_up(database.path, tmp_path / "somewhere" / "copy.db")
        assert rows(copy, "SELECT message FROM app_logs") == [("just now",)]
        assert not list(copy.parent.glob("copy.db-*"))


@pytest.fixture
def settings(tmp_path, monkeypatch):
    """An installation without a database file."""
    settings = replace(config.config, db_path=tmp_path / "data" / "tapo.db")
    monkeypatch.setattr(config, "config", settings)
    monkeypatch.setattr(migrate, "config", settings)
    return settings


def test_the_file_is_ready_before_the_server_starts(settings, monkeypatch, capsys):
    import uvicorn

    seen = []
    monkeypatch.setattr(uvicorn, "run", lambda *_, **__: seen.append((settings.db_path.exists(), sys.stdout is not None)))
    assert main(["serve", "--port", "3998"]) == 0 and "created." in capsys.readouterr().out
    monkeypatch.setattr(sys, "stdout", None)  # pythonw.exe on Windows
    monkeypatch.setattr(sys, "stderr", None)
    assert main(["serve", "--port", "3998"]) == 0
    assert seen == [(True, True)] * 2


COMMANDS = (["serve"], ["migrate"], ["backup"], ["set-password"], ["set-password", "--clear"], ["check-hub", "1"])


@pytest.mark.parametrize("command", COMMANDS)
def test_nothing_is_created_before_a_database_was_chosen(settings, monkeypatch, capsys, command):
    """On a server with MariaDB, somebody forgets to load tapo.env: "Password set." of an empty new file would be a lie."""
    for module in (config, migrate):
        monkeypatch.setattr(module, "config", replace(settings, db_engine=""))
    assert main(command) == 1 and "No database has been chosen" in capsys.readouterr().err and not settings.db_path.exists()


@pytest.mark.parametrize("command", COMMANDS[2:])
def test_only_the_server_and_migrate_create_the_file(settings, capsys, command):
    assert main(command) == 1 and "no database yet" in capsys.readouterr().err and not settings.db_path.exists()


def test_a_dry_run_does_not_create_the_file(settings, monkeypatch, capsys):
    monkeypatch.setattr(config, "config", replace(settings, dry_run=True))
    assert main(["serve"]) == 1 and "no database yet" in capsys.readouterr().err and not settings.db_path.exists()


def test_a_file_that_is_no_database_is_reported(settings, capsys):
    settings.db_path.parent.mkdir()
    settings.db_path.write_text("something else " * 100, encoding="utf-8")
    assert main(["serve"]) == 1 and "cannot be used" in capsys.readouterr().err
    assert main(["migrate"]) == 1 and "cannot be used" in capsys.readouterr().out
    assert settings.db_path.read_text(encoding="utf-8").startswith("something else")


def test_the_password_command_names_the_database(settings, monkeypatch, capsys):
    from tapo import db
    from tapo.db_sqlite import SQLite

    assert main(["migrate"]) == 0
    monkeypatch.setattr(db, "backend", SQLite(settings.db_path))
    monkeypatch.setattr("getpass.getpass", lambda _: "only-for-this-test")
    assert main(["set-password"]) == 0 and f"(SQLite {settings.db_path})" in capsys.readouterr().out
    assert len(rows(settings.db_path, "SELECT v FROM app_settings WHERE k LIKE 'admin_password%'")) == 2


def test_mariadb_does_not_need_the_sqlite_module(tmp_path):
    """Some builds of Python lack it."""
    code = "import sys; sys.modules['_sqlite3'] = None; from tapo import db, migrate, setup; print(db.describe())"
    env = {**os.environ, "DB_ENGINE": "mariadb", "DB_HOST": "db.example.com", "PYTHONPATH": str(config.ROOT)}
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, cwd=tmp_path)
    assert out.returncode == 0 and "db.example.com" in out.stdout, out.stderr


def test_commands_create_and_copy_the_file(settings, tmp_path, monkeypatch, capsys):
    assert main(["backup"]) == 1  # nothing to copy yet
    assert main(["migrate", "--dry-run"]) == 0 and not settings.db_path.exists()
    assert "CREATE TABLE app_hubs" in capsys.readouterr().out
    assert main(["migrate"]) == 0 and "tapo.db: created." in capsys.readouterr().out
    assert main(["migrate"]) == 0 and "tapo.db: up to date." in capsys.readouterr().out
    assert main(["backup", str(tmp_path / "copy.db")]) == 0
    assert structure(tmp_path / "copy.db") == structure(settings.db_path)
    for name in ("copy.db", str(settings.db_path)):  # neither an older copy nor the database itself is overwritten
        assert main(["backup", str(tmp_path / name)]) == 1 and "exists already" in capsys.readouterr().err
    monkeypatch.setattr(config, "config", replace(settings, db_engine="mariadb"))
    assert main(["backup"]) == 2 and "mariadb-dump" in capsys.readouterr().err
