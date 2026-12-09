"""/api/widgets — dashboard widgets, HTTP widget values and the server-side proxy."""

from __future__ import annotations

import re

from fastapi import APIRouter
from starlette.requests import Request

from ... import db, history
from ...errors import bad_request, fail
from ...net_guard import UnsafeUrlError, assert_public_url, pick_json, safe_fetch
from ...util import dumps, parse_json, to_number
from ...widget_cache import get_widget_value
from ..common import AppJSON, is_admin, ok, path_id, read_obj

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
    t = (row or {}).get("t") or ""
    t = t.decode() if isinstance(t, bytes) else str(t)
    _db_kinds = frozenset(v.replace("''", "'") for v in re.findall(r"'((?:[^']|'')*)'", t))
    if kind not in _db_kinds:
        fail(409, "migration_required",
             "The database schema is out of date: run `python -m tapo migrate` on the server.")


PATCHABLE = ("title", "config", "kind", "pos_x", "pos_y", "width", "height",
             "on_home", "home_x", "home_y", "home_width", "home_height", "enabled")


@router.get("/api/widgets")
async def widgets_list():
    rows = await db.q(
        """SELECT id, kind, title, config, on_home, home_x, home_y, home_width, home_height,
                  pos_x, pos_y, width, height, enabled, created_at
             FROM app_widgets ORDER BY id DESC"""
    )
    return AppJSON({"widgets": [{**r, "config": parse_json(r.get("config"), None)} for r in rows]})


@router.post("/api/widgets")
async def widgets_create(request: Request):
    b = await read_obj(request)
    kind = str(b.get("kind") or "")
    if kind not in KINDS:
        fail(400, "invalid_input", "Invalid widget type.")
    await _require_db_kind(kind)
    title = str(b.get("title") or "")[:128] or None
    cfg = b.get("config")
    if kind == "chart":
        cfg = history.sanitize_chart_config(cfg)
    config = dumps(cfg) if isinstance(cfg, dict) else None
    _, wid = await db.execute(
        "INSERT INTO app_widgets (kind, title, config, on_home, enabled) VALUES (%s,%s,%s,%s,%s)",
        (kind, title, config, 1 if b.get("on_home") else 0, 0 if b.get("enabled") in (0, False) else 1),
    )
    return ok({"ok": True, "id": wid})


@router.patch("/api/widgets/positions")
async def widgets_positions(request: Request):
    b = await read_obj(request)
    if not isinstance(b.get("positions"), list):
        bad_request("positions[] required")

    def i(v, lo: int | None = None) -> int:
        n = int(to_number(v) or 0)
        return max(lo, n) if lo is not None else n

    async def run(c: db.TxConn) -> None:
        for p in b["positions"]:
            if not isinstance(p, dict) or not p.get("id"):
                continue
            await c.execute(
                "UPDATE app_widgets SET pos_x=%s, pos_y=%s, width=%s, height=%s WHERE id=%s",
                (i(p.get("pos_x")), i(p.get("pos_y")), i(p.get("width"), 1), i(p.get("height"), 1), i(p.get("id"))),
            )

    await db.tx(run)
    return ok()


@router.get("/api/widgets/proxy")
async def widgets_proxy(request: Request):
    target = request.query_params.get("url")
    json_path = request.query_params.get("json_path") or ""
    if not target:
        bad_request("url required")
    try:
        await assert_public_url(target)
    except UnsafeUrlError as e:
        bad_request(str(e))
    try:
        r = await safe_fetch(target)
    except Exception as e:  # noqa: BLE001
        return AppJSON({"ok": False, "error": str(e) or type(e).__name__})
    if not r.ok:
        return AppJSON({"ok": False, "status": r.status, "error": r.reason})
    if "application/json" in r.content_type or json_path:
        try:
            data = r.json()
        except ValueError:
            return AppJSON({"ok": False, "error": "Response is not valid JSON."})
        return AppJSON({"ok": True, "value": pick_json(data, json_path) if json_path else data, "raw": data})
    return AppJSON({"ok": True, "value": r.text().strip()[:500], "raw": None})


@router.patch("/api/widgets/{widget_id}")
async def widgets_update(widget_id: str, request: Request):
    wid = path_id(widget_id)
    b = await read_obj(request)
    if "config" in b:
        kind = b.get("kind")
        if kind is None:
            kind = ((await db.q1("SELECT kind FROM app_widgets WHERE id = %s", (wid,))) or {}).get("kind")
        if kind == "chart":
            b["config"] = history.sanitize_chart_config(b["config"])
    sets, args = [], []
    for k in PATCHABLE:
        if k not in b:
            continue
        v = b[k]
        if k == "config":
            v = dumps(v) if isinstance(v, (dict, list)) else v
        elif k == "kind":
            if v not in KINDS:
                fail(400, "invalid_input", "Invalid widget type.")
            await _require_db_kind(v)
        elif k in ("on_home", "enabled"):
            v = 1 if v else 0
        elif k == "title":
            v = str(v or "")[:128] or None
        sets.append(f"{k} = %s")
        args.append(v)
    if not sets:
        fail(400, "no_changes", "No changes provided.")
    args.append(wid)
    await db.execute(f"UPDATE app_widgets SET {', '.join(sets)} WHERE id = %s", args)
    return ok()


@router.delete("/api/widgets/{widget_id}")
async def widgets_delete(widget_id: str):
    wid = path_id(widget_id)
    await db.execute("DELETE FROM app_widgets WHERE id = %s", (wid,))
    await history.delete_series(f"widget:{wid}")
    return ok()


@router.get("/api/widgets/{widget_id}/value")
async def widgets_value(widget_id: str, request: Request):
    n = to_number(widget_id)
    if not n:
        return AppJSON({"ok": False, "error": "invalid id"}, status_code=400)
    r = await get_widget_value(int(n), request.query_params.get("force") == "1")
    return AppJSON({"ok": not r["error"], "value": r["value"], "cached_at": r["cached_at"],
                    "error": r["error"], "refreshed": r["refreshed"]})


@router.get("/api/widgets/{widget_id}/history")
async def widgets_history(widget_id: str, request: Request):
    """Chart data of a saved chart widget: ?range=24h|…&end=<epoch ms> (default now)."""
    wid = path_id(widget_id)
    w = await db.q1("SELECT id, config, enabled FROM app_widgets WHERE id = %s AND kind = 'chart'", (wid,))
    if not w or (not w.get("enabled") and not is_admin(request)):
        fail(404, "not_found", "Chart not found.")
    cfg = history.sanitize_chart_config(parse_json(w.get("config"), {}))
    qp = request.query_params
    return AppJSON(await history.query(cfg["series"], qp.get("range") or cfg.get("range"), qp.get("end")))


@router.post("/api/history/query")
async def history_query(request: Request):
    """Chart data for an unsaved configuration (widget editor preview; admin only)."""
    b = await read_obj(request)
    return AppJSON(await history.query(b.get("series") or [], b.get("range"), b.get("end")))
