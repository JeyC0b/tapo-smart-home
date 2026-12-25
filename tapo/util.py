"""Small helpers shared by the server modules."""

from __future__ import annotations

import datetime as dt
import json
import math
import re
from typing import Any


def now() -> dt.datetime:
    """Current local wall-clock time, naive — the same convention the DB uses (DATETIME, local)."""
    return dt.datetime.now().replace(microsecond=0)


def local_after(seconds: float) -> dt.datetime:
    """Wall-clock time `seconds` from now (naive local, whole seconds).

    Counted in UTC, so a clock change in between does not make an interval an hour longer or
    shorter. The hour repeated in autumn exists twice but the DATETIME columns cannot tell the
    passes apart: a result in the second pass moves to the end of that hour (rather late than early).
    """
    t = dt.datetime.fromtimestamp(dt.datetime.now().timestamp() + seconds)  # sets `fold`, astimezone() does not
    if t.fold:
        t = t.replace(minute=0, second=0, fold=0) + dt.timedelta(hours=1)
    return t.replace(microsecond=0)


def age_seconds(then: dt.datetime | None, current: dt.datetime | None = None) -> float:
    """Seconds since `then`; infinite when it is unknown or lies in the future.

    A time in the future means that the clock went back (end of summer time, a correction):
    whatever waits for an interval must then act now and not wait for the clock to catch up.
    """
    if then is None:
        return math.inf
    age = ((current or dt.datetime.now()) - then).total_seconds()
    return age if age > -120 else math.inf


def to_local_naive(value: dt.datetime) -> dt.datetime:
    """Convert an aware datetime to naive local time; naive input is assumed local already."""
    if value.tzinfo is not None:
        value = value.astimezone().replace(tzinfo=None)
    return value


def parse_client_datetime(raw: Any) -> dt.datetime | None:
    """Parse a datetime sent by the browser.

    Accepts ISO 8601 with an offset (`Date.toISOString()` → `...Z`) and naive
    `datetime-local` values (`2026-12-09T18:30`, interpreted as local time).
    Returns a naive local datetime, or None when the value is unusable.
    """
    if raw is None or raw == "":
        return None
    if isinstance(raw, dt.datetime):
        return to_local_naive(raw)
    s = str(raw).strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        value = to_local_naive(dt.datetime.fromisoformat(s)).replace(microsecond=0)
    except (ValueError, OverflowError, OSError):
        return None
    return value if value.year >= 2000 else None  # "26" typed into the field of the year is the year 26


def iso(value: Any) -> Any:
    """Serialise DB datetimes for the browser: local time with its UTC offset."""
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            value = value.astimezone()  # naive local → aware local
        return value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    return value


def json_default(value: Any) -> Any:
    if isinstance(value, (dt.datetime, dt.date)):
        return iso(value)
    if isinstance(value, dt.timedelta):
        return format_time(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode("utf-8", "replace")
    if isinstance(value, set):
        return sorted(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def dumps(value: Any) -> str:
    return json.dumps(value, default=json_default, ensure_ascii=False, separators=(",", ":"))


def format_time(value: dt.timedelta) -> str:
    """MySQL TIME → 'HH:MM:SS' (the format mysql2 used to hand to the UI)."""
    total = int(value.total_seconds())
    sign = "-" if total < 0 else ""
    total = abs(total)
    return f"{sign}{total // 3600:02d}:{total % 3600 // 60:02d}:{total % 60:02d}"


def parse_json(value: Any, default: Any = None) -> Any:
    """Decode a JSON column (MariaDB returns JSON as text); objects pass through."""
    if value is None or value == "":
        return default
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, (bytes, bytearray)):
        value = value.decode("utf-8", "replace")
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def to_number(value: Any) -> float | None:
    """JS-like `Number(x)` for finite numbers; None for anything unusable."""
    if value is None:
        return None
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    try:
        f = float(value if isinstance(value, (int, float)) else str(value).strip() or "nan")
    except (ValueError, OverflowError):  # not a number, or an integer with hundreds of digits
        return None
    return f if math.isfinite(f) else None


# A number written as text, with an optional unit: "21.5", "21,5", "1 234,5", "-3.4 °C", "55%". Times
# ("16:05"), dates and lists are not numbers. static/js/app.js has the same definition (numberFromText).
_NUMBER_TEXT = re.compile(r"^([+-]?\d[\d\s]*(?:[.,]\d+)?(?:[eE][+-]?\d+)?)\s*(?:[^\W\d_°%]|[°%])?[^\d:;,\-]{0,10}$")


def number_from_text(value: Any) -> float | None:
    """The number an API answered with, also when it came as text; None when it is not a number as a whole."""
    if not isinstance(value, str):
        return to_number(value) if not isinstance(value, (list, dict)) else None
    if len(value) > 64:
        return None
    m = _NUMBER_TEXT.match(value.strip())
    return to_number(re.sub(r"\s", "", m.group(1)).replace(",", ".")) if m else None


def to_int(value: Any, default: int | None = None) -> int | None:
    n = to_number(value)
    return default if n is None else int(n)


def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def js_round(value: float) -> int:
    """`Math.round` semantics (halves round up), unlike Python's banker's rounding."""
    return int(math.floor(value + 0.5))


def name_of(d: dict[str, Any]) -> str:
    return d.get("custom_name") or d.get("tapo_alias") or str(d.get("device_id") or f"#{d.get('id')}")


def truthy(value: Any) -> bool:
    """JS truthiness for values coming out of JSON bodies."""
    if isinstance(value, str):
        return value != ""
    return bool(value)
