"""Application log: console (journald) + the `app_logs` table shown on /logs.

`await log(level, source, message, meta)` respects the DB-configured
`log_level` (cached for 5 s). Writing to the DB never raises — when the
database is down the line still reaches the console, and repeated failures
are reported only once a minute instead of flooding the journal.
"""

from __future__ import annotations

import logging
import sys
import time
from typing import Any

from . import db
from .config import config
from .util import dumps

LEVEL_RANK = {"debug": 10, "info": 20, "warn": 30, "error": 40}
_PY_LEVEL = {"debug": logging.DEBUG, "info": logging.INFO, "warn": logging.WARNING, "error": logging.ERROR}

_console = logging.getLogger("tapo")

_cached_level = "info"
_cached_at = 0.0
_LEVEL_TTL = 5.0

_db_fail_reported_at = 0.0
_throttle: dict[str, float] = {}


class _HandledByLibrary(logging.Filter):
    """Drops what python-kasa reports as an error and then solves itself.

    Many devices end an encrypted session earlier than they announce. The next request gets a 403,
    the library logs an ERROR with the whole request, logs in again and repeats it. When that fails
    as well it raises, and the poller reports the device.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        return not (message.startswith("Query failed after successful authentication") and "status is 403" in message)


def setup_console_logging() -> None:
    level = _PY_LEVEL.get(config.console_log_level, logging.INFO)
    root = logging.getLogger()
    if not any(getattr(h, "_tapo", False) for h in root.handlers):
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s"))
        handler._tapo = True  # type: ignore[attr-defined]
        root.addHandler(handler)
    root.setLevel(level)
    _console.setLevel(level)
    # python-kasa is chatty at INFO/WARNING about transient device hiccups we already report.
    logging.getLogger("kasa").setLevel(logging.ERROR)
    transport = logging.getLogger("kasa.transports.klaptransport")
    if not any(isinstance(f, _HandledByLibrary) for f in transport.filters):
        transport.addFilter(_HandledByLibrary())
    logging.getLogger("aiomysql").setLevel(logging.WARNING)


async def _current_level() -> str:
    global _cached_level, _cached_at
    now = time.monotonic()
    if now - _cached_at < _LEVEL_TTL:
        return _cached_level
    try:
        row = await db.q1("SELECT v FROM app_settings WHERE k = 'log_level'")
        v = (row or {}).get("v") or "info"
        _cached_level = v if v in LEVEL_RANK else "info"
    except Exception:  # noqa: BLE001 - DB down: keep the previous level
        pass
    _cached_at = now
    return _cached_level


def invalidate_log_level_cache() -> None:
    global _cached_at
    _cached_at = 0.0


async def log(level: str, source: str, message: str, meta: Any = None) -> None:
    if level not in LEVEL_RANK:
        level = "info"
    # The console has its own level (CONSOLE_LOG_LEVEL), the setting is about the Logs page.
    if _console.isEnabledFor(_PY_LEVEL[level]):
        suffix = f" {dumps(meta)}" if meta not in (None, {}, []) else ""
        _console.log(_PY_LEVEL[level], "%s: %s%s", source, message, suffix)
    minimum = await _current_level()
    if LEVEL_RANK[level] < LEVEL_RANK[minimum]:
        return

    if config.dry_run and not db.in_dry_run_scope():
        return  # dry run: never persist anything outside a rolled-back request scope
    try:
        await db.execute(
            "INSERT INTO app_logs (level, source, message, meta) VALUES (%s, %s, %s, %s)",
            (level, source[:64], message, dumps(meta) if meta is not None else None),
        )
    except Exception as e:  # noqa: BLE001
        global _db_fail_reported_at
        now = time.monotonic()
        if now - _db_fail_reported_at > 60:
            _db_fail_reported_at = now
            _console.error("cannot write to app_logs (%s) — logging to console only", e)


async def log_throttled(key: str, every_seconds: float, level: str, source: str, message: str, meta: Any = None) -> bool:
    """Like `log`, but at most once per `every_seconds` for the same key. Returns True if logged."""
    now = time.monotonic()
    last = _throttle.get(key)
    if last is not None and now - last < every_seconds:
        return False
    _throttle[key] = now
    if len(_throttle) > 2000:  # keep the map bounded
        cutoff = now - 86400
        for k in [k for k, t in _throttle.items() if t < cutoff]:
            _throttle.pop(k, None)
    await log(level, source, message, meta)
    return True


def reset_throttle(key: str) -> None:
    _throttle.pop(key, None)
