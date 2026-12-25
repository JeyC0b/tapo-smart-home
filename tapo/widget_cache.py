"""Server-side cache of HTTP widget values (`app_widgets.cached_value/cached_at/cache_error`).

`cached_at` is the time of the last GOOD value; a failing source keeps it, so the page can say
how old the shown value is. The scheduler refreshes a value when `refresh_seconds` have passed since
the last attempt. A page always gets the stored value at once and never waits for a slow third-party
API; it waits only for the very first value. Each source is fetched once at a time, however many
pages ask, and a dead one delays nobody else.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from . import db, history
from .logger import log, log_throttled
from .net_guard import fetch_error_code, pick_json, safe_fetch
from .util import age_seconds, dumps, now, parse_json, to_number

_refreshing: dict[int, asyncio.Task] = {}
_tried_at: dict[int, float] = {}   # widget → monotonic time of the last attempt
_failing: set[int] = set()

# Config keys that say where the value comes from. Admin-only: a URL may contain an API key.
SOURCE_KEYS = ("url", "method", "post_body", "post_content_type", "json_path")


def _config(raw: Any) -> dict[str, Any]:
    cfg = parse_json(raw, {})
    return cfg if isinstance(cfg, dict) else {}


def _refresh_secs(cfg: dict[str, Any]) -> float:
    n = to_number(cfg.get("refresh_seconds"))
    return max(5.0, n if n is not None else 60.0)


def _cached(v: Any) -> Any:
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def stored_value(w: dict[str, Any]) -> dict[str, Any]:
    """What the pages show for a widget row (cached_value, cached_at, cache_error)."""
    return {"value": _cached(w.get("cached_value")), "cached_at": w.get("cached_at"), "error": w.get("cache_error")}


async def fetch_widget(cfg: dict[str, Any]) -> tuple[bool, Any]:
    """(True, value) or (False, error code). Codes are translated in the UI (widget_tile.err_*)."""
    target = str(cfg.get("url") or "").strip()
    if not target:
        return False, "no_url"
    method = "POST" if cfg.get("method") == "POST" else "GET"
    headers: dict[str, str] = {}
    data: str | None = None
    if method == "POST":
        body = str(cfg.get("post_body") or "").strip()
        ctype = str(cfg.get("post_content_type") or "").strip()
        if body:
            headers["content-type"] = ctype or ("application/json" if body.startswith(("{", "[")) else "text/plain")
            data = body
    try:
        r = await safe_fetch(target, method=method, headers=headers, data=data)
    except Exception as e:  # noqa: BLE001
        return False, fetch_error_code(e)
    if not r.ok:
        return False, f"http:{r.status}"
    path = cfg.get("json_path")
    if path or "json" in r.content_type:
        try:
            payload = r.json()
        except ValueError:
            return False, "not_json"
        value = pick_json(payload, path)
        # An API that reports its own error with status 200, or a typo in the path.
        return (False, "no_path") if value is None else (True, value)
    return True, r.text().strip()[:500]


async def _refresh(widget_id: int) -> dict[str, Any]:
    w = await db.q1("SELECT id, title, config FROM app_widgets WHERE id = %s AND kind = 'http'", (widget_id,))
    if not w:
        return {"value": None, "cached_at": None, "error": "not_found"}
    cfg = _config(w.get("config"))
    _tried_at[widget_id] = time.monotonic()
    good, result = await fetch_widget(cfg)
    row = await db.q1("SELECT config, cached_value, cached_at, cache_error FROM app_widgets WHERE id = %s", (widget_id,))
    if not row or any((_config(row["config"]).get(k) or None) != (cfg.get(k) or None) for k in SOURCE_KEYS):
        return stored_value(row or {})  # deleted, or changed meanwhile: this answer belongs to the old source
    label = f"widget #{widget_id} {w.get('title') or ''}".strip()
    if good:
        await db.execute(
            "UPDATE app_widgets SET cached_value = %s, cached_at = NOW(), cache_error = NULL WHERE id = %s AND config = %s",
            (dumps(result), widget_id, row["config"]),
        )
        try:
            await history.record_widget_value(widget_id, result, cfg)
        except Exception as e:  # noqa: BLE001 - charts must never break the value path
            await log("warn", "history", f"recording widget {widget_id} failed", {"err": str(e)[:300]})
        if widget_id in _failing:
            _failing.discard(widget_id)
            await log("info", "widgets", f"{label}: the source answers again")
        return {"value": result, "cached_at": now(), "error": None}
    await db.execute("UPDATE app_widgets SET cache_error = %s WHERE id = %s AND config = %s",
                     (str(result)[:500], widget_id, row["config"]))
    if widget_id not in _failing:
        _failing.add(widget_id)
        await log("warn", "widgets", f"{label}: no new value ({result}); the last one stays")
    return {**stored_value(row), "error": str(result)[:500]}


def refresh(widget_id: int) -> asyncio.Task:
    """Start a refresh, or join the one that is running."""
    task = _refreshing.get(widget_id)
    if task is None:
        task = db.spawn(lambda: _refresh(widget_id), name=f"widget-{widget_id}")
        _refreshing[widget_id] = task

        def done(t: asyncio.Task) -> None:
            if _refreshing.get(widget_id) is t:
                del _refreshing[widget_id]
            if not t.cancelled():
                t.exception()  # a waiting request re-raises it; without one it must not be reported as lost

        task.add_done_callback(done)
    return task


def forget(widget_id: int) -> None:
    """The widget was deleted, or its source changed: nothing that is known about it applies any more."""
    _tried_at.pop(widget_id, None)
    _failing.discard(widget_id)
    _refreshing.pop(widget_id, None)  # a request that is still running reads the old source


def _due(w: dict[str, Any]) -> bool:
    tried = _tried_at.get(w["id"])
    age = age_seconds(w.get("cached_at")) if tried is None else time.monotonic() - tried
    return age >= _refresh_secs(_config(w.get("config")))


async def get_widget_value(widget_id: int, force: bool = False) -> dict[str, Any] | None:
    """The stored value (None: no such widget). `force` waits for a fresh one."""
    w = await db.q1(
        """SELECT id, config, enabled, on_home, cached_value, cached_at, cache_error
             FROM app_widgets WHERE id = %s AND kind = 'http'""", (widget_id,),
    )
    if not w:
        return None
    visible = {"enabled": w["enabled"], "on_home": w["on_home"]}
    never_read = w.get("cached_at") is None and widget_id not in _tried_at
    if force or (never_read and w["enabled"]):
        # A dry run keeps a connection for the whole request: the task would need a second one and might never get it.
        value = await (_refresh(widget_id) if db.in_dry_run_scope() else asyncio.shield(refresh(widget_id)))
        return {**value, "refreshed": True, **visible}
    if w["enabled"] and _due(w):
        refresh(widget_id)
    return {**stored_value(w), "refreshed": False, **visible}


async def refresh_due_widgets() -> None:
    """Scheduler tick: start what is due; the fetches run on their own."""
    for w in await db.q("SELECT id, config, cached_at FROM app_widgets WHERE kind = 'http' AND enabled = 1"):
        if not _due(w):
            continue

        def report(t: asyncio.Task, wid: int = w["id"]) -> None:
            e = None if t.cancelled() else t.exception()
            if e is not None:
                db.spawn(lambda: log_throttled(f"widget-refresh:{wid}", 3600, "error", "widgets",
                                               f"refreshing widget #{wid} failed", {"err": str(e) or type(e).__name__}))

        if w["id"] not in _refreshing:
            refresh(w["id"]).add_done_callback(report)
