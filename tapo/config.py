"""Runtime configuration, read once from the environment (and an optional `.env`).

Everything that lives in the database (poll interval, retry windows, log level,
credentials …) is NOT here — it is edited in the UI and read through
`tapo.settings`. This module only holds what the server needs before it can
reach the database, plus a few deployment switches.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

#: Repository / installation root (the directory that holds `tapo/`, `db/`, `.env`).
ROOT = Path(__file__).resolve().parent.parent
PACKAGE_DIR = Path(__file__).resolve().parent


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _int(name: str, default: int | None) -> int | None:
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


NO_DATABASE = ("No database has been chosen yet: run `python -m tapo setup`. "
               "(If the settings of this installation are kept somewhere else than in .env, load them first.)")


def _db_engine() -> str:
    """Installations from before there was a choice have no DB_ENGINE, but DB_HOST and the others: they stay with MariaDB.

    With none of them there is no default. Commands that are run without the settings of the server would
    otherwise create an empty SQLite file next to the real database, and say that all went well.
    """
    raw = (os.environ.get("DB_ENGINE") or "").strip().lower()
    if not raw:
        return "mariadb" if any(os.environ.get(k) for k in ("DB_HOST", "DB_USER", "DB_PASSWORD", "DB_NAME")) else ""
    if raw not in ("sqlite", "mariadb"):
        raise SystemExit(f"DB_ENGINE={raw} is not known. Choose sqlite or mariadb.")
    return raw


@dataclass(frozen=True)
class Config:
    #: "sqlite" (one file, nothing to install), "mariadb" (a server) or "" (nothing has been chosen yet).
    db_engine: str
    #: The file of SQLite.
    db_path: Path
    #: The server of MariaDB.
    db_host: str
    db_port: int
    db_user: str
    db_password: str
    db_name: str
    db_pool_size: int

    host: str
    port: int
    #: Comma separated proxy IPs whose X-Forwarded-For / -Proto headers are trusted.
    forwarded_allow_ips: str
    #: Mark the admin cookie `Secure` (set when the app is served over HTTPS only).
    cookie_secure: bool

    #: Run the background scheduler (polling, rules, timers, widget refresh).
    scheduler_enabled: bool

    #: Development safety switches — never enable in production.
    #: Every HTTP request runs inside a DB transaction that is rolled back.
    dry_run: bool
    #: Device *commands* are simulated (status reads still reach the devices).
    simulate_devices: bool

    #: Console log level for the Python `logging` output (the DB log level is a setting).
    console_log_level: str


def load_config() -> Config:
    # A real environment variable always wins over the .env file.
    load_dotenv(ROOT / ".env", override=False)

    dry_run = _bool("TAPO_DRY_RUN", False)
    return Config(
        db_engine=_db_engine(),
        db_path=ROOT / Path(os.environ.get("DB_PATH") or "data/tapo.db").expanduser(),
        db_host=os.environ.get("DB_HOST", "localhost"),
        db_port=_int("DB_PORT", 3306) or 3306,
        db_user=os.environ.get("DB_USER", "tapo"),
        db_password=os.environ.get("DB_PASSWORD", ""),
        db_name=os.environ.get("DB_NAME", "tapo"),
        db_pool_size=max(2, _int("DB_POOL_SIZE", 8) or 8),
        host=os.environ.get("HOST", "0.0.0.0"),
        port=_int("PORT", 3000) or 3000,
        forwarded_allow_ips=os.environ.get("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        cookie_secure=_bool("COOKIE_SECURE", False),
        # A dry run must never start the scheduler: it would poll and switch for real.
        scheduler_enabled=_bool("SCHEDULER_ENABLED", True) and not dry_run,
        dry_run=dry_run,
        simulate_devices=_bool("TAPO_SIMULATE_DEVICES", False) or dry_run,
        console_log_level=(os.environ.get("CONSOLE_LOG_LEVEL") or "info").lower(),
    )


config = load_config()
