"""/api/widgets — dashboard widgets, HTTP widget values and chart data."""

from __future__ import annotations

import re
from typing import Any

from fastapi import APIRouter
from starlette.requests import Request

from ... import db, history, layout, widget_cache
from ...errors import fail, invalid
from ...util import dumps, parse_json, to_number
from ..common import AppJSON, is_admin, ok, path_id, read_obj, text_or_none
from .devices_api import GRID, grid_value

router = APIRouter()

KINDS = ("device", "sensor", "http", "label", "spacer", "group", "line", "chart")
# Kinds the app_widgets.kind ENUM accepts (read from the database, refreshed on a miss).
_db_kinds: frozenset[str] = frozenset()


async def _require_db_kind(kind: str) -> None:
    """Refuse a kind the database column does not know yet (migration not run): MariaDB
    outside strict SQL mode would silently store it as '' and the widget would break."""
    global _db_kinds
    if kind in _db_kinds:
        return
    row = await db.q1(
        "SELECT COLUMN_TYPE AS t FROM information_schema.COLUMNS"
        " WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'app_widgets' AND COLUMN_NAME = 'kind'"
    )
    _db_kinds = frozenset(v.replace("''", "'") for v in re.findall(r"'((?:[^']|'')*)'", str((row or {}).get("t") or "")))
    if kind not in _db_kinds:
        fail(409, "migration_required",
             "The database schema is out of date: run `python -m tapo migrate` on the server.")


@router.get("/api/widgets")
async def widgets_list():
    rows = await db.q(
        """SELECT id, kind, title, config, on_home, home_x, home_y, home_width, home_height, enabled, created_at
             FROM app_widgets ORDER BY id DESC"""
    )
    return AppJSON({"widgets": [{**r, "config": parse_json(r.get("config"), None)} for r in rows]})


async def _values(b: dict[str, Any], kind: str) -> dict[str, Any]:
    v: dict[str, Any] = {}
    if "kind" in b:
        if kind not in KINDS:
            invalid("kind")
        await _require_db_kind(kind)
        v["kind"] = kind
    if "title" in b:
        v["title"] = text_or_none(b["title"], 128)
    if "config" in b:
        cfg = b["config"] if isinstance(b["config"], dict) else {}
        if kind != "http":  # typed before another kind was chosen; it may contain an API key
            cfg = {k: x for k, x in cfg.items() if k not in widget_cache.SOURCE_KEYS}
        v["config"] = dumps(history.sanitize_chart_config(cfg) if kind == "chart" else cfg)
    for k in ("on_home", "enabled"):
        if k in b:
            v[k] = 1 if b[k] else 0
    for k in GRID:
        if k in b:
            v[k] = grid_value(k, b[k])
    return v


@router.post("/api/widgets")
async def widgets_create(request: Request):
    b = await read_obj(request)
    values = await _values({"kind": "", **b}, str(b.get("kind") or ""))

    async def run(c: db.TxConn) -> int:
        _, wid = await c.execute(
            f"INSERT INTO app_widgets ({', '.join(values)}) VALUES ({', '.join(['%s'] * len(values))})",
            tuple(values.values()))
        if values.get("on_home") and not values.keys() & GRID.keys():
            await layout.settle(c, "app_widgets", wid)
        return wid

    return ok({"ok": True, "id": await db.tx(run)})


@router.patch("/api/widgets/{widget_id}")
async def widgets_update(widget_id: str, request: Request):
    """Besides the columns: {reset_history: true} deletes the recorded values of an HTTP widget."""
    wid = path_id(widget_id)
    b = await read_obj(request)
    old = await db.q1("SELECT * FROM app_widgets WHERE id = %s", (wid,))
    if not old:
        fail(404, "not_found", "Widget not found.")
    values = await _values(b, str(b.get("kind") or old["kind"]))
    if not values:
        fail(400, "no_changes", "No changes provided.")
    new_source = False
    if old["kind"] == "http" and "config" in values:
        before, after = parse_json(old["config"], {}) or {}, parse_json(values["config"], {}) or {}
        if any((before.get(k) or None) != (after.get(k) or None) for k in widget_cache.SOURCE_KEYS):
            # Another source: its predecessor's value must not be shown under the new unit.
            values.update(cached_value=None, cached_at=None, cache_error=None)
            new_source = True

    async def run(c: db.TxConn) -> None:
        await c.execute(f"UPDATE app_widgets SET {', '.join(f'{k} = %s' for k in values)} WHERE id = %s",
                        (*values.values(), wid))
        appears = (values.get("on_home") and not old["on_home"]) or (values.get("enabled") and not old["enabled"])
        if appears and not values.keys() & GRID.keys():
            await layout.settle(c, "app_widgets", wid)

    await db.tx(run)
    if new_source:
        widget_cache.forget(wid)
    if b.get("reset_history"):
        await history.delete_series(f"widget:{wid}")
    return ok()


@router.delete("/api/widgets/{widget_id}")
async def widgets_delete(widget_id: str):
    wid = path_id(widget_id)
    await db.execute("DELETE FROM app_widgets WHERE id = %s", (wid,))
    widget_cache.forget(wid)
    await history.delete_series(f"widget:{wid}")
    return ok()


@router.post("/api/widgets/test")
async def widgets_test(request: Request):
    """Try the source of an HTTP widget that has not been saved yet: {config}."""
    b = await read_obj(request)
    good, result = await widget_cache.fetch_widget(b["config"] if isinstance(b.get("config"), dict) else {})
    return AppJSON({"ok": good, "value": result if good else None, "error": None if good else result})


@router.get("/api/widgets/{widget_id}/value")
async def widgets_value(widget_id: str, request: Request):
    """Stored value of an HTTP widget. ?force=1 (admin) waits for a fresh one."""
    admin = is_admin(request)
    r = await widget_cache.get_widget_value(path_id(widget_id), admin and request.query_params.get("force") == "1")
    if r is None or not (admin or (r["enabled"] and r["on_home"])):
        fail(404, "not_found", "Widget not found.")
    return AppJSON({"ok": not r["error"], "value": r["value"], "cached_at": r["cached_at"],
                    "error": r["error"], "refreshed": r["refreshed"]})


@router.get("/api/widgets/{widget_id}/history")
async def widgets_history(widget_id: str, request: Request):
    """Chart data of a saved chart widget: ?range=24h|…&end=<epoch ms> (default now)."""
    wid = path_id(widget_id)
    w = await db.q1("SELECT id, config, enabled, on_home FROM app_widgets WHERE id = %s AND kind = 'chart'", (wid,))
    if not w or not (is_admin(request) or (w["enabled"] and w["on_home"])):
        fail(404, "not_found", "Chart not found.")
    cfg = history.sanitize_chart_config(parse_json(w.get("config"), {}))
    qp = request.query_params
    return AppJSON(await history.query(cfg["series"], qp.get("range") or cfg.get("range"), to_number(qp.get("end"))))


@router.post("/api/history/query")
async def history_query(request: Request):
    """Chart data for an unsaved configuration (widget editor preview; admin only)."""
    b = await read_obj(request)
    return AppJSON(await history.query(b.get("series") or [], b.get("range"), b.get("end")))
