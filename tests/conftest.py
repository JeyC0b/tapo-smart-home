"""The tests never touch the database of an installation in this folder, and never read a device."""

import os
import tempfile

_folder = tempfile.TemporaryDirectory(prefix="tapo-tests-", ignore_cleanup_errors=True)
os.environ.update(DB_ENGINE="sqlite", DB_PATH=os.path.join(_folder.name, "tapo.db"), SCHEDULER_ENABLED="0", TAPO_DRY_RUN="0")

import pytest  # noqa: E402

from tapo import db, sqlite_file  # noqa: E402
from tapo.db_sqlite import SQLite  # noqa: E402


@pytest.fixture
def database(tmp_path, monkeypatch):
    """A new and empty SQLite file behind the functions of tapo.db."""
    path = tmp_path / "data" / "tapo.db"
    sqlite_file.update_file(path)
    backend = SQLite(path)
    monkeypatch.setattr(db, "backend", backend)
    return backend
