"""`python -m tapo setup`: choose the database and prepare it. `install.py` runs it after it has installed the packages.

`python -m tapo service` prints a systemd unit for this folder.
"""

from __future__ import annotations

import getpass
import io
import os
import re
import subprocess
import sys
from pathlib import Path

import pymysql
from dotenv import dotenv_values

from .config import ROOT, config

ENV = ROOT / ".env"
EXAMPLE = ROOT / ".env.example"
OLDEST_MARIADB = (10, 6)

CREATE = """
If the database does not exist yet, create it on the server, for example in `sudo mariadb`:

  CREATE DATABASE {DB_NAME} CHARACTER SET utf8mb4;
  CREATE USER '{DB_USER}'@'{client}' IDENTIFIED BY 'the password';
  GRANT ALL PRIVILEGES ON {DB_NAME}.* TO '{DB_USER}'@'{client}';
"""


# ---------------------------------------------------------------- .env

def _quoted(value: str) -> str:
    return value if re.fullmatch(r"[\w.@:/+\\-]*", value) else "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def with_values(text: str, values: dict[str, str]) -> str:
    """The text of an .env file with these values: in place of the line that sets them (the last one counts), or of the
    comment that suggests them, otherwise at the end."""
    for key, value in values.items():
        line = f"{key}={_quoted(value)}"
        found = [*re.finditer(rf"^[ \t]*(?:export[ \t]+)?{key}[ \t]*=.*$", text, re.M)] or [*re.finditer(rf"^#[ \t]*{key}=.*$", text, re.M)]
        if found:
            text = text[:found[-1].start()] + line + text[found[-1].end():]
        else:
            text = text.rstrip("\n") + f"\n{line}\n"
    return text


def write_env(values: dict[str, str]) -> str | None:
    """Returns what is wrong when the app would read something else than what was typed in."""
    text = with_values((ENV if ENV.exists() else EXAMPLE).read_text(encoding="utf-8"), values)
    stored = dotenv_values(stream=io.StringIO(text))
    if wrong := [k for k, v in values.items() if stored.get(k) != v]:
        return f"{', '.join(wrong)} cannot be written to .env in this form. Please choose a value without ${{...}}, or edit the file yourself."
    # It may hold the password of the database: for its owner only, also when it has been there before.
    file = os.open(ENV, os.O_CREAT | os.O_WRONLY, 0o600)
    os.chmod(ENV, 0o600)
    with os.fdopen(file, "w", encoding="utf-8", newline="\n") as f:
        f.truncate()
        f.write(text)
    return None


# ---------------------------------------------------------------- questions

def _somebody_answers() -> bool:
    """Both: on Windows the null device says that it is a terminal."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _ask(question: str, default: str) -> str:
    return input(f"{question} [{default}]: ").strip() or default


def _choose(default: str) -> str:
    print("\nWhich database should the app use?\n\n"
          "  1  SQLite    everything is in one file, there is nothing else to install (recommended)\n"
          "  2  MariaDB   a database server that you already run\n")
    names = {"1": "sqlite", "2": "mariadb", "sqlite": "sqlite", "mariadb": "mariadb"}
    while True:
        answer = names.get(_ask("Your choice", "1" if default == "sqlite" else "2").lower())
        if answer:
            return answer
        print("Please enter 1 or 2.")


def server_problem(v: dict[str, str]) -> str | None:
    """Why the app cannot work with this server; None: it can."""
    try:
        conn = pymysql.connect(host=v["DB_HOST"], port=int(v["DB_PORT"]), user=v["DB_USER"], password=v["DB_PASSWORD"],
                               database=v["DB_NAME"], charset="utf8mb4", connect_timeout=10)
    except (pymysql.MySQLError, OSError, ValueError, RuntimeError) as e:
        return f"No connection: {e.args[-1] if e.args else type(e).__name__}"
    with conn, conn.cursor() as cur:
        cur.execute("SELECT VERSION()")
        version = str(cur.fetchone()[0])
    if "mariadb" not in version.lower():
        return f"This server is MySQL {version}. The app needs MariaDB, or SQLite, for which no server is needed."
    if tuple(int(n) for n in re.findall(r"\d+", version)[:2]) < OLDEST_MARIADB:
        return f"MariaDB {version} is too old: {'.'.join(map(str, OLDEST_MARIADB))} or newer is needed."
    return None


def _ask_for_server() -> dict[str, str] | None:
    v = {"DB_HOST": config.db_host, "DB_PORT": str(config.db_port), "DB_NAME": config.db_name, "DB_USER": config.db_user}
    while True:
        print()
        for key, question in (("DB_HOST", "Address of the server"), ("DB_PORT", "Port"), ("DB_NAME", "Name of the database"), ("DB_USER", "User")):
            v[key] = _ask(question, v[key])
        v["DB_PASSWORD"] = getpass.getpass("Password: ")
        problem = server_problem(v)
        if problem is None:
            return v
        print(f"\n{problem}")
        if problem.startswith("No connection"):
            print(CREATE.format(**v, client="localhost" if v["DB_HOST"] in ("localhost", "127.0.0.1", "::1") else "%"))
        if _ask("Try again?", "yes").lower()[:1] != "y":
            return None


# ---------------------------------------------------------------- commands

def _python() -> str:
    """How to call the Python of this installation from its folder."""
    exe = Path(sys.executable)
    return str(exe.relative_to(ROOT)) if exe.is_relative_to(ROOT) else str(exe)


def run(database: str | None = None, keep: bool = False) -> int:
    configured, before = bool(config.db_engine), config.db_engine or "sqlite"
    try:
        if database is None and keep and configured:
            database = before
        elif database is None:
            database = _choose(before) if _somebody_answers() else before
        if database == "sqlite":
            values: dict[str, str] | None = {}
        elif keep and config.db_engine == "mariadb":
            values = {}
        else:
            values = _ask_for_server()
    except (EOFError, KeyboardInterrupt):
        values = None
    if values is None:
        print("\nNothing was changed.")
        return 1

    if not configured or database != config.db_engine or values:
        if configured and database != config.db_engine:
            print("\nThe data is not taken over: it stays in the other database.")
        values = {"DB_ENGINE": database, **values}
        if problem := write_env(values):
            print(f"\n{problem}")
            return 1
    print(flush=True)
    # In a process of its own: this one has read the previous settings. It has them in its environment as well, and
    # that would win over the new .env.
    if code := subprocess.call([sys.executable, "-m", "tapo", "migrate"], cwd=ROOT, env={**os.environ, **values}):
        return code
    print(f"\nReady. Start the app with\n\n    {_python()} -m tapo serve\n\nand open http://localhost:{config.port} in the browser.")
    return 0


def _owner() -> str:
    """Who has installed the app: .env and the SQLite file can be read by nobody else."""
    try:
        return ENV.owner()
    except (OSError, KeyError, NotImplementedError):
        return getpass.getuser()


def service() -> int:
    """A systemd unit that starts the app from this folder with the computer."""
    def path(p: object) -> str:
        return f'"{p}"' if " " in str(p) else str(p)

    print(f"""[Unit]
Description=Tapo Smart Home
After=network-online.target mariadb.service
Wants=network-online.target

[Service]
User={_owner()}
WorkingDirectory={ROOT}
ExecStart={path(sys.executable)} -m tapo serve
Environment=PYTHONUNBUFFERED=1
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
PrivateTmp=yes

[Install]
WantedBy=multi-user.target""")
    return 0
