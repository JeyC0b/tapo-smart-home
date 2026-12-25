"""Time series for charts (the `chart` widget).

A chart widget stores a list of *series specs* in its config:

    {"source": "widget", "widget_id": 16}                              # values of an HTTP/API widget
    {"source": "device", "device_id": 26, "metric": "temperature"}    # device readings (app_readings)

Each source is a provider registered in ``SOURCES``: to chart a new kind of
data, add a provider (``describe`` + ``points``) and, if the data is not stored
yet, record it into ``app_history`` with :func:`record`.

HTTP widget values are recorded by the widget cache whenever a fetch returns a
number (:func:`record_widget_value`), at most one point a minute per series.
Device readings are already appended to ``app_readings`` by every poll.

Points are averaged into time buckets in SQL, so a year of data still comes
back as a few hundred points; each point carries the bucket min/max as well.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any

from . import db
from .logger import log_throttled
from .util import name_of, number_from_text, parse_json, to_int, to_number

RANGES: dict[str, int] = {
    "6h": 6 * 3600,
    "24h": 24 * 3600,
    "48h": 48 * 3600,
    "7d": 7 * 86400,
    "30d": 30 * 86400,
    "365d": 365 * 86400,
}
DEFAULT_RANGE = "24h"
MAX_POINTS = 400
BUCKETS = (60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400)
MAX_SERIES = 6
RECORD_MIN_GAP = 55.0  # seconds between two recorded points of one series

# metric -> (app_readings column, unit, decimals, scale). `state` becomes the
# share of time the device was on (0–100 %) within each bucket.
DEVICE_METRICS: dict[str, tuple[str, str, int, float]] = {
    "temperature": ("temperature", "°C", 1, 1.0),
    "humidity": ("humidity", "%", 0, 1.0),
    "energy_w": ("energy_w", "W", 1, 1.0),
    "state": ("state", "%", 0, 100.0),
}

_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_last_recorded: dict[str, float] = {}


def _known(word: Any, words: dict[str, Any]) -> bool:
    """A list or an object sent instead of a word is just not among them (a dict cannot be asked for it)."""
    return isinstance(word, str) and word in words


def bucket_for(range_secs: int) -> int:
    """The smallest 'nice' bucket that keeps a range under MAX_POINTS points."""
    want = range_secs / MAX_POINTS
    return next((b for b in BUCKETS if b >= want), BUCKETS[-1])


# ---------------------------------------------------------------- recording
async def record(series_key: str, value: float) -> bool:
    """Append one point (DB time) unless the series got one less than a minute ago."""
    t = time.monotonic()
    last = _last_recorded.get(series_key)
    if last is not None and t - last < RECORD_MIN_GAP:
        return False
    try:
        await db.execute(
            "INSERT IGNORE INTO app_history (series_key, recorded_at, value) VALUES (%s, NOW(), %s)",
            (series_key, value),
        )
    except Exception as e:
        if db.error_code(e) == db.ER_NO_SUCH_TABLE:
            await log_throttled("history-table-missing", 3600, "warn", "history",
                                "Table app_history is missing; run `python -m tapo migrate`.")
            return False
        raise
    _last_recorded[series_key] = t
    return True


async def record_widget_value(widget_id: int, value: Any, cfg: dict[str, Any]) -> bool:
    """Record an HTTP widget's freshly fetched value if it is a number."""
    if cfg.get("record_history") is False:
        return False
    n = number_from_text(value)
    if n is None:
        return False
    return await record(f"widget:{widget_id}", n)


async def delete_series(series_key: str) -> None:
    try:
        await db.execute("DELETE FROM app_history WHERE series_key = %s", (series_key,))
    except Exception as e:
        if db.error_code(e) != db.ER_NO_SUCH_TABLE:
            raise


# ---------------------------------------------------------------- sources
@dataclass
class SeriesMeta:
    key: str
    name: str            # widget title / device name (the client adds the metric label)
    unit: str = ""
    decimals: int = 1
    metric: str | None = None
    recording: bool = True  # False: nothing new arrives (the source is disabled or does not record)


async def _bucketed(sql_from: str, args: tuple, column: str, start: int, end: int, bucket: int,
                    time_col: str, scale: float = 1.0) -> list[list[float]]:
    # Whole days are local days (00:00–24:00 here, not in UTC).
    t_sql = (f"UNIX_TIMESTAMP(DATE({time_col}))" if bucket == 86400
             else f"FLOOR(UNIX_TIMESTAMP({time_col}) / {int(bucket)}) * {int(bucket)}")
    rows = await db.q(
        f"""SELECT {t_sql} AS t,
                   AVG({column}) AS v, MIN({column}) AS lo, MAX({column}) AS hi
              FROM {sql_from}
               AND {time_col} >= FROM_UNIXTIME(%s) AND {time_col} <= FROM_UNIXTIME(%s)
               AND {column} IS NOT NULL
             GROUP BY t ORDER BY t""",
        (*args, start, end),
    )
    half = bucket / 2
    return [
        [int((float(r["t"]) + half) * 1000),
         round(float(r["v"]) * scale, 6), round(float(r["lo"]) * scale, 6), round(float(r["hi"]) * scale, 6)]
        for r in rows if r.get("v") is not None
    ]


async def _latest(sql_from: str, args: tuple, column: str, start: int, end: int, time_col: str,
                  scale: float = 1.0) -> list[float] | None:
    """The newest raw value in [start, end] as [time_ms, value] (the "now" figure of a chart)."""
    r = await db.q1(
        f"""SELECT UNIX_TIMESTAMP({time_col}) AS t, {column} AS v
              FROM {sql_from}
               AND {time_col} >= FROM_UNIXTIME(%s) AND {time_col} <= FROM_UNIXTIME(%s)
               AND {column} IS NOT NULL
             ORDER BY {time_col} DESC LIMIT 1""",
        (*args, start, end),
    )
    if not r or r.get("v") is None:
        return None
    return [int(float(r["t"]) * 1000), round(float(r["v"]) * scale, 6)]


class WidgetSource:
    """Values recorded from an HTTP/API widget (app_history, key 'widget:<id>')."""

    async def describe(self, spec: dict[str, Any]) -> SeriesMeta | None:
        wid = to_int(spec.get("widget_id"))
        if not wid:
            return None
        w = await db.q1("SELECT id, title, config, enabled FROM app_widgets WHERE id = %s AND kind = 'http'", (wid,))
        if not w:
            return None
        cfg = parse_json(w.get("config"), {}) or {}
        decimals = to_int(cfg.get("decimals"), 1)
        return SeriesMeta(key=f"widget:{wid}", name=w.get("title") or f"#{wid}",
                          unit=str(cfg.get("suffix") or "").strip(),
                          decimals=max(0, min(6, decimals if decimals is not None else 1)),
                          recording=bool(w.get("enabled")) and cfg.get("record_history") is not False)

    async def points(self, spec: dict[str, Any], meta: SeriesMeta, start: int, end: int,
                     bucket: int) -> list[list[float]]:
        try:
            return await _bucketed("app_history WHERE series_key = %s", (meta.key,), "value",
                                   start, end, bucket, "recorded_at")
        except Exception as e:
            if db.error_code(e) == db.ER_NO_SUCH_TABLE:
                return []
            raise

    async def latest(self, spec: dict[str, Any], meta: SeriesMeta, start: int, end: int) -> list[float] | None:
        try:
            return await _latest("app_history WHERE series_key = %s", (meta.key,), "value", start, end, "recorded_at")
        except Exception as e:
            if db.error_code(e) == db.ER_NO_SUCH_TABLE:
                return None
            raise


class DeviceSource:
    """A metric of a device from the poller's readings (app_readings)."""

    async def describe(self, spec: dict[str, Any]) -> SeriesMeta | None:
        did = to_int(spec.get("device_id"))
        metric = str(spec.get("metric") or "temperature")
        if not did or metric not in DEVICE_METRICS:
            return None
        d = await db.q1("SELECT id, custom_name, tapo_alias, device_id FROM app_devices WHERE id = %s", (did,))
        if not d:
            return None
        _, unit, decimals, _ = DEVICE_METRICS[metric]
        return SeriesMeta(key=f"device:{did}:{metric}", name=name_of(d), unit=unit, decimals=decimals,
                          metric=metric)

    async def points(self, spec: dict[str, Any], meta: SeriesMeta, start: int, end: int,
                     bucket: int) -> list[list[float]]:
        column, _, _, scale = DEVICE_METRICS[meta.metric or "temperature"]
        return await _bucketed("app_readings WHERE device_id = %s", (to_int(spec.get("device_id")),), column,
                               start, end, bucket, "created_at", scale)

    async def latest(self, spec: dict[str, Any], meta: SeriesMeta, start: int, end: int) -> list[float] | None:
        column, _, _, scale = DEVICE_METRICS[meta.metric or "temperature"]
        return await _latest("app_readings WHERE device_id = %s", (to_int(spec.get("device_id")),), column,
                             start, end, "created_at", scale)


SOURCES: dict[str, Any] = {"widget": WidgetSource(), "device": DeviceSource()}


# ---------------------------------------------------------------- config + query
def sanitize_series(raw: Any) -> list[dict[str, Any]]:
    """Keep only well-formed series specs (used when a chart widget is saved)."""
    out: list[dict[str, Any]] = []
    for s in raw if isinstance(raw, list) else []:
        if not isinstance(s, dict) or not _known(s.get("source"), SOURCES):
            continue
        spec: dict[str, Any] = {"source": s["source"]}
        if s["source"] == "widget":
            spec["widget_id"] = to_int(s.get("widget_id"))
            if not spec["widget_id"]:
                continue
        elif s["source"] == "device":
            spec["device_id"] = to_int(s.get("device_id"))
            spec["metric"] = s["metric"] if _known(s.get("metric"), DEVICE_METRICS) else "temperature"
            if not spec["device_id"]:
                continue
        label = str(s.get("label") or "").strip()[:64]
        if label:
            spec["label"] = label
        if isinstance(s.get("color"), str) and _COLOR_RE.match(s["color"]):
            spec["color"] = s["color"].lower()
        out.append(spec)
        if len(out) >= MAX_SERIES:
            break
    return out


def sanitize_chart_config(cfg: Any) -> dict[str, Any]:
    cfg = dict(cfg) if isinstance(cfg, dict) else {}
    cfg["series"] = sanitize_series(cfg.get("series"))
    if not _known(cfg.get("range"), RANGES):
        cfg["range"] = DEFAULT_RANGE
    for k in ("night_from", "night_to"):
        if k in cfg:
            n = to_int(cfg.get(k))
            cfg[k] = None if n is None else max(0, min(23, n))
    for k in ("y_min", "y_max"):
        if k in cfg:
            cfg[k] = to_number(cfg.get(k))
    return cfg


async def query(specs: list[dict[str, Any]], range_key: str | None, end_ms: Any = None) -> dict[str, Any]:
    """Bucketed points for each series over [end - range, end] (end defaults to now, DB clock)."""
    key = range_key if _known(range_key, RANGES) else DEFAULT_RANGE
    span = RANGES[key]
    now_s = int(float((await db.q1("SELECT UNIX_TIMESTAMP() AS now") or {}).get("now") or time.time()))
    end_n = to_number(end_ms)
    end = now_s if end_n is None else max(span, min(int(end_n // 1000), now_s))
    start = end - span
    bucket = bucket_for(span)
    series: list[dict[str, Any]] = []
    for spec in sanitize_series(specs):
        src = SOURCES[spec["source"]]
        meta = await src.describe(spec)
        if meta is None:
            series.append({"key": None, "missing": True, "label": spec.get("label"), "color": spec.get("color"),
                           "points": []})
            continue
        series.append({
            "key": meta.key, "name": meta.name, "metric": meta.metric, "label": spec.get("label"),
            "unit": meta.unit, "decimals": meta.decimals, "color": spec.get("color"), "recording": meta.recording,
            "points": await src.points(spec, meta, start, end, bucket),
            # The newest raw value, only for a window that ends now (the chart's "now" figure).
            "last": await src.latest(spec, meta, start, end) if end == now_s else None,
        })
    return {"range": key, "from": start * 1000, "to": end * 1000, "now": now_s * 1000,
            "bucket": bucket, "series": series}
