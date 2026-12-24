"""Installation settings stored in `app_settings` (key/value)."""

from __future__ import annotations

import math
from typing import Any

from . import db

DEFAULTS: dict[str, Any] = {
    "poll_interval_seconds": 180,
    "rules_enabled": True,
    "offline_after_failures": 3,
    "verify_actions": True,
    "default_username": "",
    "default_password": "",
    "log_level": "info",
    "default_language": "en",
    # Roughly how long a task keeps retrying a device that does not answer.
    # Converted into an attempt budget; 0 disables retrying. Automatic reverts of
    # "on/off for N minutes" timers use their own, much longer window.
    "task_retry_minutes": 60,
    "task_revert_retry_minutes": 1440,
    # How long chart data is kept (0 = forever): device readings and recorded API values.
    "readings_retention_days": 30,
    "history_retention_days": 365,
    "log_retention_days": 30,
    "task_runs_retention_days": 30,
}

LOG_LEVELS = ("debug", "info", "warn", "error")
LANGUAGES = ("en", "cs")


def _num(v: str | None, fallback: float) -> float:
    try:
        n = float(v) if v is not None else math.nan
    except ValueError:
        return fallback
    return n if math.isfinite(n) and n >= 0 else fallback


def _plain(n: float) -> int | float:
    return int(n) if float(n).is_integer() else n


async def get_all_settings() -> dict[str, Any]:
    rows = await db.q("SELECT k, v FROM app_settings")
    m = {r["k"]: r["v"] for r in rows}
    level = m.get("log_level", DEFAULTS["log_level"])
    lang = m.get("default_language", DEFAULTS["default_language"])

    def as_int(key: str) -> int:
        return int(_num(m.get(key), DEFAULTS[key]))

    return {
        "poll_interval_seconds": as_int("poll_interval_seconds"),
        "rules_enabled": m.get("rules_enabled", "1") == "1",
        "offline_after_failures": as_int("offline_after_failures"),
        "verify_actions": m.get("verify_actions", "1") == "1",
        "default_username": m.get("default_username", ""),
        "default_password": m.get("default_password", ""),
        "log_level": level if level in LOG_LEVELS else "info",
        "default_language": lang if lang in LANGUAGES else "en",
        "task_retry_minutes": _plain(_num(m.get("task_retry_minutes"), DEFAULTS["task_retry_minutes"])),
        "task_revert_retry_minutes": _plain(_num(m.get("task_revert_retry_minutes"),
                                                 DEFAULTS["task_revert_retry_minutes"])),
        "readings_retention_days": as_int("readings_retention_days"),
        "history_retention_days": as_int("history_retention_days"),
        "log_retention_days": as_int("log_retention_days"),
        "task_runs_retention_days": as_int("task_runs_retention_days"),
    }


async def get_setting(key: str, fallback: str = "") -> str:
    row = await db.q1("SELECT v FROM app_settings WHERE k = %s", (key,))
    return row["v"] if row and row.get("v") is not None else fallback


async def get_number(key: str, fallback: float) -> float:
    return _num(await get_setting(key, ""), fallback)


async def set_setting(key: str, value: str) -> None:
    await db.execute(
        "INSERT INTO app_settings (k, v) VALUES (%s, %s) ON DUPLICATE KEY UPDATE v = VALUES(v)",
        (key, value),
    )


async def get_default_credentials() -> tuple[str, str] | None:
    user = await get_setting("default_username")
    password = await get_setting("default_password")
    if user and password:
        return user, password
    return None
