"""Server-side cache of HTTP widget values (`app_widgets.cached_value/cached_at/cache_error`).

The value is re-fetched when `cached_at + refresh_seconds` has passed (or on
force). Used by `/api/widgets/:id/value` and by the scheduler's background
refresh, so the browser never waits for a slow third-party API.
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from . import db, history
from .logger import log
from .net_guard import pick_json, safe_fetch
from .util import dumps, now, parse_json, to_number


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


async def fetch_widget(cfg: dict[str, Any]) -> tuple[bool, Any]:
    """(True, value) or (False, error message)."""
    target = str(cfg.get("url") or "").strip()
    if not target:
        return False, "URL is not set."
    method = "POST" if cfg.get("method") == "POST" else "GET"
    headers: dict[str, str] = {}
    data: str | None = None
    if method == "POST":
        body = str(cfg.get("post_body") or "").strip()
        ctype = str(cfg.get("post_content_type") or "").strip()
        if body:
            headers["content-type"] = ctype or ("application/json" if body.startswith("{") else "text/plain")
            data = body
    try:
        r = await safe_fetch(target, method=method, headers=headers, data=data)
    except Exception as e:  # noqa: BLE001
        return False, (str(e) or type(e).__name__)[:400]
    if not r.ok:
        return False, f"HTTP {r.status} {r.reason}".strip()
    if "application/json" in r.content_type or cfg.get("json_path"):
        try:
            payload = r.json()
        except ValueError:
            return False, "Response is not valid JSON."
        return True, pick_json(payload, cfg.get("json_path"))
    return True, r.text().strip()[:500]


async def get_widget_value(widget_id: int, force: bool = False) -> dict[str, Any]:
    w = await db.q1(
        "SELECT id, config, cached_value, cached_at, cache_error FROM app_widgets WHERE id = %s AND kind = 'http'",
        (widget_id,),
    )
    if not w:
        return {"value": None, "cached_at": None, "error": "Widget not found.", "refreshed": False}
    cfg = _config(w.get("config"))
    last: dt.datetime | None = w.get("cached_at")
    if not force and last and (now() - last).total_seconds() < _refresh_secs(cfg):
        return {"value": _cached(w.get("cached_value")), "cached_at": last, "error": w.get("cache_error"),
                "refreshed": False}

    ok, result = await fetch_widget(cfg)
    if ok:
        await db.execute(
            "UPDATE app_widgets SET cached_value = %s, cached_at = NOW(), cache_error = NULL WHERE id = %s",
            (dumps(result), widget_id),
        )
        try:
            await history.record_widget_value(widget_id, result, cfg)
        except Exception as e:  # noqa: BLE001 - charts must never break the value path
            await log("warn", "history", f"recording widget {widget_id} failed", {"err": str(e)[:300]})
        return {"value": result, "cached_at": now(), "error": None, "refreshed": True}
    await db.execute("UPDATE app_widgets SET cached_at = NOW(), cache_error = %s WHERE id = %s",
                     (str(result)[:500], widget_id))
    return {"value": _cached(w.get("cached_value")), "cached_at": now(), "error": result, "refreshed": True}


async def refresh_due_widgets() -> None:
    rows = await db.q("SELECT id, config, cached_at FROM app_widgets WHERE kind = 'http' AND enabled = 1")
    current = now()
    for r in rows:
        last = r.get("cached_at")
        if not last or (current - last).total_seconds() >= _refresh_secs(_config(r.get("config"))):
            try:
                await get_widget_value(r["id"], force=True)
            except Exception as e:  # noqa: BLE001
                await log("error", "widget_cache", f"refresh {r['id']}", {"err": str(e)})
